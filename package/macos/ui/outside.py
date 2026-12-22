"""The outside line: the pieces that connect the cell to a SIP provider.

    phone -> OpenBTS -> FreeSWITCH (profile "openbts") -> FreeSWITCH (profile "trunk")
          -> internet -> SIP provider -> other operators

This module only decides things: it validates the settings, stores them, and
writes the FreeSWITCH XML for the "trunk" profile, its registering gateway and
the dialplan rules. openbts_ui.py runs FreeSWITCH. Standard library only.

Safety rules the dialplan enforces, in the order a call meets them:
  * a phone may call out only if it was ticked (settings["allowed"]);
  * numbers that are not 8 national digits or +/00 international are never sent
    (that excludes emergency and other short numbers, and the cell's own codes);
  * premium-rate and international-network prefixes are blocked;
  * other countries only when "international" is on;
  * one outside call at a time, in either direction, and MAX_CALL_SECONDS at most;
  * the caller ID is always the number the provider gave you;
  * the trunk carries G.711 and the phone GSM/AMR, FreeSWITCH transcoding in between;
  * the inbound context can reach one phone and nothing else, never the trunk.
"""

import json
import os
import re
import socket
from xml.sax.saxutils import quoteattr

MAX_CALL_SECONDS = 1800
RING_SECONDS = 25
TRUNK_SIP_PORT = 5080
TRUNK_TLS_PORT = 5081
GATEWAY = "outside"
# Providers speak G.711. Left alone, FreeSWITCH offers the trunk the phone's own codec first
# (GSM) to avoid transcoding; OpenBTS in turn can only carry GSM/AMR, never G.711.
TRUNK_CODECS = "{absolute_codec_string='PCMU,PCMA'}"
PHONE_CODECS = "{absolute_codec_string='GSM,AMR'}"

# Best effort, digits after the + or 00: premium-rate and "international network" ranges
# that are a common way to run up a bill. A call to one is refused, whoever dials it.
PREMIUM_PREFIXES = (
    "1900", "1976",             # North America premium rate
    "506900",                   # Costa Rica 900 numbers
    "4470", "449",              # UK personal numbers and premium rate
    "881", "882", "883", "878", # satellite and international networks
    "979",                      # international premium rate
)

DEFAULTS = {
    "enabled": False,
    "server": "",           # host or host:port of the provider's SIP registrar
    "user": "",
    "password": "",
    "number": "",           # the number the provider gave you, as +country...
    "tls": False,
    "country": "506",       # numbers of 8 digits starting 2-8 are in this country
    "plus": True,           # send numbers to the provider as +506..., else 506...
    "international": False,
    "ring": "",             # cell number that rings for calls to `number`
    "allowed": [],          # cell numbers that may call outside
}


class SettingsError(ValueError):
    pass


def load(path):
    settings = dict(DEFAULTS)
    try:
        with open(path, encoding="utf-8") as f:
            stored = json.load(f)
    except (OSError, ValueError):
        return settings
    if isinstance(stored, dict):
        for key in DEFAULTS:
            if key in stored and isinstance(stored[key], type(DEFAULTS[key])):
                settings[key] = stored[key]
    return settings


def save(path, settings):
    """Atomic, and readable by this user only: it holds the provider password."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({k: settings[k] for k in DEFAULTS}, f, indent=1)
    os.replace(tmp, path)


def public(settings):
    """What the page may see: never the password."""
    shown = {k: v for k, v in settings.items() if k != "password"}
    shown["has_password"] = bool(settings["password"])
    return shown


def complete(settings):
    return all(settings[k] for k in ("server", "user", "password", "number"))


def _text(form, key):
    value = form.get(key, "")
    if not isinstance(value, str):
        raise SettingsError("Invalid %s." % key)
    return value.strip()


def validate(form, old):
    """Settings from the page's form, on top of the stored ones. A blank password
    keeps the stored one."""
    new = dict(old)

    server = _text(form, "server")
    if server and not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(:[0-9]{1,5})?", server):
        raise SettingsError("The server must be a host name or address, optionally with :port.")
    if ":" in server and not 1 <= int(server.rsplit(":", 1)[1]) <= 65535:
        raise SettingsError("The server port must be from 1 to 65535.")
    new["server"] = server

    user = _text(form, "user")
    if user and not re.fullmatch(r"[A-Za-z0-9._@+-]{1,64}", user):
        raise SettingsError("The user may have letters, digits and . _ @ + - only.")
    new["user"] = user

    password = form.get("password", "")
    if not isinstance(password, str):
        raise SettingsError("Invalid password.")
    if password:
        # "$" is expanded by FreeSWITCH when it reads its configuration.
        if (not 1 <= len(password) <= 128 or "$" in password
                or any(ord(c) < 32 or ord(c) > 126 for c in password)):
            raise SettingsError("The password must be printable ASCII without $, up to 128 characters.")
        new["password"] = password

    number = _text(form, "number")
    if number and not re.fullmatch(r"\+?[1-9][0-9]{6,14}", number):
        raise SettingsError("Your number must be digits with the country code, such as +50622223333.")
    new["number"] = number

    country = _text(form, "country") or old["country"]
    if not re.fullmatch(r"[1-9][0-9]{0,2}", country):
        raise SettingsError("The country code must be 1 to 3 digits, such as 506.")
    new["country"] = country

    for key in ("tls", "plus", "international", "enabled"):
        if key in form:
            if not isinstance(form[key], bool):
                raise SettingsError("Invalid %s." % key)
            new[key] = form[key]

    ring = _text(form, "ring") if "ring" in form else old["ring"]
    if ring and not re.fullmatch(r"[2-9][0-9]{3}", ring):
        raise SettingsError("The phone to ring must be a 4-digit cell number.")
    new["ring"] = ring

    if new["enabled"] and not complete(new):
        raise SettingsError("Fill in the server, user, password and your number first.")
    return new


def set_allowed(settings, number, flag, known_numbers):
    if number not in known_numbers:
        raise SettingsError("That phone is not allowed on the cell yet.")
    allowed = [n for n in settings["allowed"] if n != number]
    if flag:
        allowed.append(number)
    return dict(settings, allowed=sorted(allowed))


def forget(settings):
    """Remove the line: provider details and password; phone permissions stay."""
    return dict(DEFAULTS, allowed=settings["allowed"], country=settings["country"])


def local_address(server):
    """The address this Mac uses to reach the provider (nothing is sent)."""
    host, port = server, 5060
    if ":" in server:
        host, _, p = server.rpartition(":")
        port = int(p)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((host, port))
            return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def _attr(value):
    return quoteattr(str(value))


def _param(name, value):
    return "<param name=%s value=%s/>" % (_attr(name), _attr(value))


def profile_xml(settings, address, tls_dir):
    """The "trunk" sofia profile with the registering gateway."""
    server = settings["server"]
    port = ""
    if settings["tls"] and ":" not in server:
        port = ":5061"
    gateway = [
        ("username", settings["user"]), ("password", settings["password"]),
        ("proxy", server + port), ("realm", server.split(":")[0]),
        ("from-user", settings["user"]), ("from-domain", server.split(":")[0]),
        ("register", "true"),
        ("register-transport", "tls" if settings["tls"] else "udp"),
        ("caller-id-in-from", "true"),
        ("expire-seconds", "300"), ("retry-seconds", "30"),
    ]
    options = [
        ("context", "trunk"), ("dialplan", "XML"),
        ("sip-ip", address), ("rtp-ip", address), ("sip-port", TRUNK_SIP_PORT),
        # Nobody may register to this profile; it only talks to the provider.
        ("disable-register", "true"), ("accept-blind-reg", "false"),
        ("auth-calls", "false"),
        ("inbound-codec-prefs", "PCMU,PCMA,GSM"), ("outbound-codec-prefs", "PCMU,PCMA,GSM"),
        ("NDLB-force-rport", "true"), ("aggressive-nat-detection", "true"),
        ("rtp-timeout-sec", "60"), ("rtp-hold-timeout-sec", "300"),
    ]
    if settings["tls"]:
        options += [
            ("tls", "true"), ("tls-only", "false"), ("tls-bind-params", "transport=tls"),
            ("tls-sip-port", TRUNK_TLS_PORT), ("tls-cert-dir", tls_dir),
            ("tls-version", "tlsv1.2"), ("tls-verify-policy", "out"), ("tls-verify-depth", "4"),
        ]
    return ("<profile name=\"trunk\"><gateways><gateway name=%s>%s</gateway></gateways>"
            "<settings>%s</settings></profile>" % (
                _attr(GATEWAY), "".join(_param(*p) for p in gateway),
                "".join(_param(*p) for p in options)))


def _digits(number):
    return re.sub(r"[^0-9]", "", number)


def _extension(name, conditions, actions):
    """conditions: [(field, regex)]. Every one must match for the actions to run."""
    xml = ["      <extension name=%s>" % _attr(name)]
    for i, (field, expression) in enumerate(conditions):
        xml.append("        <condition field=%s expression=%s%s" % (
            _attr(field), _attr(expression), ">" if i == len(conditions) - 1 else "/>"))
    for app, data in actions:
        xml.append("          <action application=%s data=%s/>" % (_attr(app), _attr(data)))
    xml.append("        </condition>\n      </extension>")
    return "\n".join(xml)


def _guards(settings):
    """Actions common to every outside call, in either direction."""
    return [
        ("limit", "hash outside trunk 1 !USER_BUSY"),
        ("set", "hangup_after_bridge=true"),
        ("sched_hangup", "+%d ALLOTTED_TIMEOUT" % MAX_CALL_SECONDS),
    ]


def outgoing_extensions(settings, numbers):
    """Dialplan for calls that phones place; these go in the context OpenBTS uses.
    numbers: {IMSI digits: cell number}."""
    if not (settings["enabled"] and complete(settings)):
        return ""
    imsis = [i for i, n in numbers.items() if n in settings["allowed"]]
    country = settings["country"]
    prefix = ("+" if settings["plus"] else "") + country
    dial_plus = "+" if settings["plus"] else ""
    caller = [("effective_caller_id_number", settings["number"]),
              ("effective_caller_id_name", settings["number"]),
              ("origination_caller_id_number", settings["number"]),
              ("origination_caller_id_name", settings["number"])]
    caller = [("set", "%s=%s" % c) for c in caller]
    national = r"^(?:(?:\+|00)%s)?([2-8][0-9]{7})$" % country
    abroad = r"^(?:\+|00)([1-9][0-9]{6,14})$"
    premium = r"^(?:\+|00)(?:%s)" % "|".join(PREMIUM_PREFIXES)

    xml = [_extension("outside-premium", [("destination_number", premium)],
                      [("hangup", "CALL_REJECTED")])]
    if imsis:
        who = ("${sip_from_user}", "^IMSI(?:%s)$" % "|".join(sorted(imsis)))
        xml.append(_extension("outside-national", [who, ("destination_number", national)],
                              _guards(settings) + caller
                              + [("bridge", "%ssofia/gateway/%s/%s$1" % (TRUNK_CODECS, GATEWAY, prefix))]))
        if settings["international"]:
            xml.append(_extension("outside-international", [who, ("destination_number", abroad)],
                                  _guards(settings) + caller
                                  + [("bridge", "%ssofia/gateway/%s/%s$1" % (TRUNK_CODECS, GATEWAY, dial_plus))]))
    # Anything left that looks like an outside number is refused, not routed.
    xml.append(_extension("outside-refused", [("destination_number", national)],
                          [("hangup", "CALL_REJECTED")]))
    xml.append(_extension("outside-refused-abroad", [("destination_number", abroad)],
                          [("hangup", "CALL_REJECTED")]))
    return "\n".join(xml)


def incoming_context(settings, numbers, bts_sip):
    """The "trunk" context: calls from the provider. At most one extension, and it
    can only ring the chosen phone."""
    if not (settings["enabled"] and complete(settings)):
        return ""
    imsi = next((i for i, n in numbers.items() if n == settings["ring"]), None)
    xml = []
    if imsi:
        digits = _digits(settings["number"])
        forms = [digits]
        if digits.startswith(settings["country"]):
            forms.append(digits[len(settings["country"]):])
        # The provider may call the number or the user name it registered.
        expression = r"^(?:(?:\+|00)?(?:%s)|%s)$" % (
            "|".join(re.escape(f) for f in forms), re.escape(settings["user"]))
        xml.append(_extension("from-provider", [("destination_number", expression)],
                              _guards(settings) + [
                                  ("set", "call_timeout=%d" % RING_SECONDS),
                                  ("bridge", "%ssofia/openbts/IMSI%s@%s" % (PHONE_CODECS, imsi, bts_sip))]))
    xml.append(_extension("everything-else", [("destination_number", "^.*$")],
                          [("hangup", "UNALLOCATED_NUMBER")]))
    return "    <context name=\"trunk\">\n%s\n    </context>" % "\n".join(xml)


def registration_state(text):
    """REGED, UNREGED, TRYING, FAIL_WAIT, ... from `sofia status gateway outside`."""
    match = re.search(r"^State\s+(\S+)", text or "", re.M)
    return match.group(1) if match else None
