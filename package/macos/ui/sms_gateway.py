"""Texts to and from other networks, through a provider's web API.

    phone -> OpenBTS -> smqueue --(SIP MESSAGE, 127.0.0.1:5065)--> this gateway
          -> HTTPS -> SMS provider -> other operators

smqueue hands this gateway every text whose number is not a phone on the cell
(SIP.GlobalRelay.* in smqueue.db). The gateway checks it, sends it with the
provider's HTTPS API, and answers smqueue: 200 when the provider took it, 403/404
(smqueue then texts the reason back to the sender) when it was refused, 503 when
the provider could not be reached (smqueue tries again later). Texts to your
provider number are fetched by polling, so no public address is needed, and
handed to smqueue from the same port, which is how smqueue knows the relay sent them.

Standard library only; no shell is ever run, whatever a phone sends. The provider
is a small class (Twilio below); another provider is another class with the same
two methods, send() and fetch_inbound().

Rules, in the order a text meets them:
  * texts to other networks are off until the line is on and the phone is ticked;
  * only 8 national digits (2-8 first) or +/00 international numbers are sent;
    emergency, short and premium-rate numbers never are; other countries only
    when "international" is on;
  * at most `limit` texts per phone per day, and MAX_PER_DAY in all;
  * the sender is always your provider number; a text is never sent twice because
    smqueue asked twice; text is limited to MAX_CHARS;
  * incoming texts go to the one phone chosen on the page, MAX_INBOUND_PER_DAY a day.
"""

import base64
import datetime
import email.utils
import json
import os
import random
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from outside import PREMIUM_PREFIXES

RELAY_HOST = "127.0.0.1"
RELAY_PORT = 5065               # smqueue's SIP.GlobalRelay.Port
SMQUEUE_PORT = 5063             # smqueue's SIP.myPort
MAX_CHARS = 480                 # three texts of 160
MAX_PER_DAY = 100               # all phones together
MAX_INBOUND_PER_DAY = 200
MAX_CONCURRENT = 4
POLL_SECONDS = 30
INBOUND_MAX_AGE = 2 * 86400     # older texts at the provider are never delivered
INBOUND_TRIES = 5
HTTP_TIMEOUT = 15

DEFAULTS = {
    "enabled": False,
    "provider": "twilio",
    "account": "",
    "token": "",
    "number": "",           # the number the provider gave you, as +country...
    "country": "506",
    "international": False,
    "deliver_to": "",       # cell number that receives texts sent to `number`
    "allowed": [],          # cell numbers that may text other networks
    "limit": 20,            # per phone per day
}
PROVIDERS = ("twilio",)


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
            if (key in stored and isinstance(stored[key], type(DEFAULTS[key]))
                    and not (isinstance(stored[key], bool) and key == "limit")):
                settings[key] = stored[key]
    return settings


def _write_private(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def save(path, settings):
    """Atomic, and readable by this user only: it holds the provider's token."""
    _write_private(path, {k: settings[k] for k in DEFAULTS})


def public(settings):
    shown = {k: v for k, v in settings.items() if k != "token"}
    shown["has_token"] = bool(settings["token"])
    return shown


def complete(settings):
    return all(settings[k] for k in ("account", "token", "number"))


def _text(form, key):
    value = form.get(key, "")
    if not isinstance(value, str):
        raise SettingsError("Invalid %s." % key)
    return value.strip()


def validate(form, old):
    """Settings from the page's form on top of the stored ones; a blank token keeps the stored one."""
    new = dict(old)
    provider = _text(form, "provider") or old["provider"]
    if provider not in PROVIDERS:
        raise SettingsError("Unknown provider.")
    new["provider"] = provider

    account = _text(form, "account")
    if account and not re.fullmatch(r"AC[0-9a-fA-F]{32}", account):
        raise SettingsError("The account SID starts with AC and has 34 characters.")
    new["account"] = account

    token = form.get("token", "")
    if not isinstance(token, str):
        raise SettingsError("Invalid token.")
    if token:
        if not 8 <= len(token) <= 128 or any(ord(c) < 33 or ord(c) > 126 for c in token):
            raise SettingsError("The token must be printable ASCII without spaces, 8 to 128 characters.")
        new["token"] = token

    number = _text(form, "number")
    if number and not re.fullmatch(r"\+[1-9][0-9]{6,14}", number):
        raise SettingsError("Your number must start with + and the country code, such as +50622223333.")
    new["number"] = number

    country = _text(form, "country") or old["country"]
    if not re.fullmatch(r"[1-9][0-9]{0,2}", country):
        raise SettingsError("The country code must be 1 to 3 digits, such as 506.")
    new["country"] = country

    for key in ("international", "enabled"):
        if key in form:
            if not isinstance(form[key], bool):
                raise SettingsError("Invalid %s." % key)
            new[key] = form[key]

    deliver = _text(form, "deliver_to") if "deliver_to" in form else old["deliver_to"]
    if deliver and not re.fullmatch(r"[2-9][0-9]{3}", deliver):
        raise SettingsError("The phone for incoming texts must be a 4-digit cell number.")
    new["deliver_to"] = deliver

    if "limit" in form:
        limit = form["limit"]
        if isinstance(limit, str) and limit.strip().isdigit():
            limit = int(limit)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise SettingsError("The daily limit per phone must be from 1 to 200.")
        new["limit"] = limit

    if new["enabled"] and not complete(new):
        raise SettingsError("Fill in the account, token and your number first.")
    return new


def set_allowed(settings, number, flag, known_numbers):
    if number not in known_numbers:
        raise SettingsError("That phone is not allowed on the cell yet.")
    allowed = [n for n in settings["allowed"] if n != number]
    if flag:
        allowed.append(number)
    return dict(settings, allowed=sorted(allowed))


def forget(settings):
    """Remove the account and token; phone permissions stay."""
    return dict(DEFAULTS, allowed=settings["allowed"], country=settings["country"],
                limit=settings["limit"])


# ---------------------------------------------------------------- what may be sent

class Refused(Exception):
    """A text that must not go out. `code` and `reason` go back to smqueue, which texts them to the sender."""

    def __init__(self, code, reason):
        super().__init__(reason)
        self.code, self.reason = code, reason


def destination(text, settings):
    """The number a phone typed, as +country digits; Refused when it must not be texted."""
    number = re.sub(r"[ \-().]", "", text or "")
    if re.fullmatch(r"[2-8][0-9]{7}", number):
        return "+" + settings["country"] + number
    match = re.fullmatch(r"(?:\+|00)([1-9][0-9]{6,14})", number)
    if not match:
        raise Refused(404, "Not a number I can text")
    digits = match.group(1)
    if any(digits.startswith(p) for p in PREMIUM_PREFIXES):
        raise Refused(403, "That number is blocked")
    if not digits.startswith(settings["country"]) and not settings["international"]:
        raise Refused(403, "Other countries are off")
    return "+" + digits


def sip_user(header):
    match = re.search(r"sip:([^@;>\s]+)", header or "", re.I)
    return match.group(1) if match else ""


def _sip_split(data):
    """(start line, {lowercase name: [values]}, body) of a SIP datagram, or None."""
    try:
        head, _, body = data.decode("utf-8", "replace").partition("\r\n\r\n")
    except Exception:
        return None
    lines = head.split("\r\n")
    if len(lines) < 2 or len(lines[0]) > 300:
        return None
    headers = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            name = {"v": "via", "f": "from", "t": "to", "i": "call-id", "l": "content-length",
                    "c": "content-type"}.get(name.strip().lower(), name.strip().lower())
            headers.setdefault(name, []).append(value.strip())
    return lines[0], headers, body


def reply_text(headers, code, reason):
    out = ["SIP/2.0 %d %s" % (code, reason)]
    out += ["Via: " + v for v in headers.get("via", [])]
    out += ["From: " + v for v in headers.get("from", [])[:1]]
    to = headers.get("to", [""])[0]
    if code >= 200 and ";tag=" not in to:
        to += ";tag=%x" % random.randrange(1 << 32)
    out += ["To: " + to]
    out += ["Call-ID: " + c for c in headers.get("call-id", [])[:1]]
    out += ["CSeq: " + c for c in headers.get("cseq", [])[:1]]
    out += ["Content-Length: 0", "", ""]
    return "\r\n".join(out).encode()


# ---------------------------------------------------------------- the provider

class ProviderError(Exception):
    def __init__(self, message, permanent):
        super().__init__(message)
        self.permanent = permanent


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The login must go only where it was sent."""

    def redirect_request(self, *args, **kwargs):
        return None


class Twilio:
    """Twilio's REST API: POST .../Messages.json to send, GET .../Messages.json?To= to read."""

    def __init__(self, settings, base=None, cafile=None):
        self.account, self.token, self.number = settings["account"], settings["token"], settings["number"]
        self.base = (base or os.environ.get("OPENBTS_SMS_BASE") or "https://api.twilio.com").rstrip("/")
        if not self.base.startswith("https://"):
            raise ProviderError("The provider address must be https.", True)
        context = ssl.create_default_context(cafile=cafile or os.environ.get("OPENBTS_SMS_CA", "/etc/ssl/cert.pem"))
        self.opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context))

    def _call(self, url, data=None):
        auth = base64.b64encode(("%s:%s" % (self.account, self.token)).encode()).decode()
        request = urllib.request.Request(
            url, data=urllib.parse.urlencode(data).encode() if data is not None else None,
            headers={"Authorization": "Basic " + auth, "Accept": "application/json"})
        try:
            with self.opener.open(request, timeout=HTTP_TIMEOUT) as response:
                return json.loads(response.read(1 << 20).decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as e:
            try:
                detail = str(json.loads(e.read(1 << 16).decode("utf-8", "replace")).get("message", ""))[:160]
            except ValueError:
                detail = ""
            # 429 and 5xx pass; a wrong login or a bad number does not get better by waiting.
            raise ProviderError("The provider answered %d%s" % (e.code, ": " + detail if detail else ""),
                                e.code < 500 and e.code != 429) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise ProviderError("The provider could not be reached (%s)" % type(e).__name__, False) from None

    def _messages(self):
        return "%s/2010-04-01/Accounts/%s/Messages.json" % (self.base, urllib.parse.quote(self.account))

    def send(self, to, body):
        answer = self._call(self._messages(), {"To": to, "From": self.number, "Body": body})
        return str(answer.get("sid", ""))

    def fetch_inbound(self):
        """[(id, sender, body, epoch)] of recent texts to our number, newest first."""
        answer = self._call(self._messages() + "?" + urllib.parse.urlencode({"To": self.number, "PageSize": 50}))
        found = []
        for item in answer.get("messages", []):
            if not isinstance(item, dict) or item.get("direction") != "inbound" or item.get("to") != self.number:
                continue
            try:
                moment = email.utils.parsedate_to_datetime(item.get("date_sent") or item.get("date_created"))
            except (TypeError, ValueError):
                continue
            if moment.tzinfo is None:       # "-0000": the date is UTC, not this Mac's local time
                moment = moment.replace(tzinfo=datetime.timezone.utc)
            when = moment.timestamp()
            if item.get("sid") and item.get("from") and isinstance(item.get("body"), str):
                found.append((item["sid"], item["from"], item["body"], when))
        return found


ADAPTERS = {"twilio": Twilio}


# ---------------------------------------------------------------- the gateway

class State:
    """Counts per day and the incoming texts already handed over; kept on disk (0600)."""

    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        self.data = {"day": "", "sent": {}, "inbound": 0, "seen": [], "since": 0}
        try:
            with open(path, encoding="utf-8") as f:
                stored = json.load(f)
            if isinstance(stored, dict):
                for key, value in self.data.items():
                    if isinstance(stored.get(key), type(value)):
                        self.data[key] = stored[key]
        except (OSError, ValueError):
            pass

    def _today(self):
        day = time.strftime("%Y-%m-%d")
        if self.data["day"] != day:
            self.data.update(day=day, sent={}, inbound=0)

    def _save(self):
        self.data["seen"] = self.data["seen"][-500:]
        try:
            _write_private(self.path, self.data)
        except OSError:
            pass

    def reserve(self, number, limit):
        """Count one text for `number`, or Refused when a limit is reached. release() gives it back."""
        with self.lock:
            self._today()
            if self.data["sent"].get(number, 0) >= limit:
                raise Refused(403, "Daily text limit reached")
            if sum(self.data["sent"].values()) >= MAX_PER_DAY:
                raise Refused(403, "Daily text limit reached")
            self.data["sent"][number] = self.data["sent"].get(number, 0) + 1
            self._save()

    def release(self, number):
        with self.lock:
            self._today()
            if self.data["sent"].get(number, 0) > 0:
                self.data["sent"][number] -= 1
                self._save()

    def sent_today(self):
        with self.lock:
            self._today()
            return dict(self.data["sent"])

    def inbound_room(self):
        with self.lock:
            self._today()
            return self.data["inbound"] < MAX_INBOUND_PER_DAY

    def seen(self, sid):
        with self.lock:
            return sid in self.data["seen"]

    def mark_seen(self, sid, delivered):
        with self.lock:
            self._today()
            if sid not in self.data["seen"]:
                self.data["seen"].append(sid)
            if delivered:
                self.data["inbound"] += 1
            self._save()

    def since(self, now):
        """When the line was first watched: texts before that are never delivered."""
        with self.lock:
            if not self.data["since"]:
                self.data["since"] = now
                self._save()
            return self.data["since"]

    def reset_since(self):
        with self.lock:
            self.data["since"] = 0
            self._save()


class Gateway:
    def __init__(self, settings_path, state_path, numbers, host=RELAY_HOST, port=RELAY_PORT,
                 smqueue=(RELAY_HOST, SMQUEUE_PORT), adapter=None, poll=POLL_SECONDS):
        """`numbers()` gives {IMSI digits: cell number}; `adapter(settings)` makes the provider (for tests)."""
        self.settings_path, self.numbers = settings_path, numbers
        self.state = State(state_path)
        self.host, self.port, self.smqueue, self.poll = host, port, smqueue, poll
        self.adapter = adapter or (lambda s: ADAPTERS[s["provider"]](s))
        self.sock = None
        self.stop_flag = threading.Event()
        self.slots = threading.BoundedSemaphore(MAX_CONCURRENT)
        self.lock = threading.Lock()
        self.done = {}              # (Call-ID, CSeq) -> (code, reason): a repeated request gets the same answer
        self.busy = set()           # requests being handled
        self.pending = {}           # Call-ID of a text handed to smqueue -> (sid, time)
        self.tries = {}             # incoming text id -> times handed over
        self.error = ""             # last problem with the provider, for the page
        self.listen_error = ""
        self.last_poll = 0

    # -- settings are read at each use, so a change on the page applies at once
    def settings(self):
        return load(self.settings_path)

    def start(self):
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.bind((self.host, self.port))
            self.sock.settimeout(1)
        except OSError as e:
            self.listen_error = "Port %d is taken (%s); texts to other networks will not work." % (self.port, e.strerror)
            self.sock = None
            return False
        threading.Thread(target=self.serve, daemon=True).start()
        threading.Thread(target=self.poll_loop, daemon=True).start()
        return True

    def stop(self):
        self.stop_flag.set()
        if self.sock:
            self.sock.close()

    def status(self):
        s = self.settings()
        if self.listen_error:
            state = self.listen_error
        elif not s["enabled"]:
            state = "off"
        elif self.error:
            state = self.error
        else:
            state = "ok"
        return {"state": state, "sent_today": self.state.sent_today(), "listening": self.sock is not None}

    # -- from smqueue
    def serve(self):
        while not self.stop_flag.is_set():
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            self.datagram(data, addr)

    def send_datagram(self, data, addr):
        try:
            self.sock.sendto(data, addr)
        except (OSError, AttributeError):
            pass

    def datagram(self, data, addr):
        parts = _sip_split(data)
        if not parts:
            return
        start, headers, body = parts
        if start.startswith("SIP/2.0"):
            self.response(start, headers)
            return
        if not start.startswith("MESSAGE "):
            self.send_datagram(reply_text(headers, 405, "Method Not Allowed"), addr)
            return
        key = (headers.get("call-id", [""])[0], headers.get("cseq", [""])[0])
        with self.lock:
            if key in self.done:
                self.send_datagram(reply_text(headers, *self.done[key]), addr)
                return
            if key in self.busy:
                self.send_datagram(reply_text(headers, 100, "Trying"), addr)
                return
            if not self.slots.acquire(blocking=False):
                self.send_datagram(reply_text(headers, 503, "Busy"), addr)
                return
            self.busy.add(key)
        threading.Thread(target=self.handle, args=(key, headers, body, addr), daemon=True).start()

    def handle(self, key, headers, body, addr):
        try:
            code, reason = self.outgoing(sip_user(headers.get("from", [""])[0]),
                                         sip_user(headers.get("to", [""])[0]), body)
        except Exception as e:      # never leave smqueue without an answer
            self.error = "Internal error (%s)" % type(e).__name__
            code, reason = 503, "Try again later"
        with self.lock:
            self.busy.discard(key)
            if code < 500:
                self.done[key] = (code, reason)
                while len(self.done) > 500:
                    self.done.pop(next(iter(self.done)))
        self.slots.release()
        self.send_datagram(reply_text(headers, code, reason), addr)

    def sender(self, user):
        """The cell number of whoever texted: smqueue gives the number, sometimes the IMSI."""
        if user.upper().startswith("IMSI"):
            return self.numbers().get(user[4:], "")
        return user

    def outgoing(self, from_user, to_user, text):
        """(code, reason) for one text from a phone."""
        s = self.settings()
        try:
            number = self.sender(from_user)
            if not s["enabled"] or not complete(s):
                raise Refused(403, "Texts to other networks are off")
            if number not in s["allowed"] or number not in self.numbers().values():
                raise Refused(403, "This phone may not text other networks")
            target = destination(to_user, s)
            text = text.strip()
            if not text:
                raise Refused(400, "Empty text")
            if len(text) > MAX_CHARS:
                raise Refused(413, "Text too long")
            self.state.reserve(number, s["limit"])
        except Refused as r:
            return r.code, r.reason
        try:
            self.adapter(s).send(target, text)
        except ProviderError as e:
            self.state.release(number)
            self.error = str(e)
            return (403, "The provider refused it") if e.permanent else (503, "Try again later")
        self.error = ""
        return 200, "OK"

    # -- to smqueue
    def response(self, start, headers):
        """smqueue's answer to a text handed over."""
        call = headers.get("call-id", [""])[0]
        with self.lock:
            entry = self.pending.get(call)
        if not entry:
            return
        match = re.match(r"SIP/2.0 (\d{3})", start)
        code = int(match.group(1)) if match else 0
        if code < 200:
            return
        with self.lock:
            self.pending.pop(call, None)
        if code < 300 or (400 <= code < 500 and code not in (480, 486)):
            # delivered, or never deliverable (a number that is no phone on the cell)
            self.state.mark_seen(entry[0], code < 300)
            self.tries.pop(entry[0], None)

    def hand_over(self, sid, sender, to, body, now):
        """One incoming text as a SIP MESSAGE to smqueue, from the relay's own port."""
        call = "%x@%s" % (random.randrange(1 << 48), self.host)
        message = ("MESSAGE sip:%s@%s SIP/2.0\r\n"
                   "Via: SIP/2.0/UDP %s:%d;branch=z9hG4bK%x\r\n"
                   "Max-Forwards: 2\r\n"
                   "From: <sip:%s@%s:%d>;tag=%x\r\n"
                   "To: <sip:%s@%s>\r\n"
                   "Call-ID: %s\r\nCSeq: 1 MESSAGE\r\n"
                   "Content-Type: text/plain\r\nContent-Length: %d\r\n\r\n"
                   % (to, self.smqueue[0], self.host, self.port, random.randrange(1 << 32),
                      sender, self.host, self.port, random.randrange(1 << 24),
                      to, self.smqueue[0], call, len(body.encode()))).encode() + body.encode()
        with self.lock:
            self.pending[call] = (sid, now)
        self.tries[sid] = self.tries.get(sid, 0) + 1
        self.send_datagram(message, self.smqueue)

    def poll_loop(self):
        while not self.stop_flag.wait(self.poll):
            try:
                self.poll_once()
            except Exception as e:
                self.error = "Internal error (%s)" % type(e).__name__

    def poll_once(self, now=None):
        now = now if now is not None else time.time()
        s = self.settings()
        with self.lock:     # texts handed over and never answered are offered again
            for call, (sid, when) in list(self.pending.items()):
                if now - when > 60:
                    del self.pending[call]
        if not s["enabled"] or not complete(s):
            self.state.reset_since()
            return
        if not s["deliver_to"] or s["deliver_to"] not in self.numbers().values():
            return
        try:
            texts = self.adapter(s).fetch_inbound()
        except ProviderError as e:
            self.error = str(e)
            return
        self.error = ""
        since = self.state.since(now)
        waiting = {sid for sid, _ in self.pending.values()}
        for sid, sender, body, when in sorted(texts, key=lambda t: t[3]):
            if self.state.seen(sid) or sid in waiting:
                continue
            if when < since - 5 or now - when > INBOUND_MAX_AGE:
                self.state.mark_seen(sid, False)    # from before the line was on
                continue
            if self.tries.get(sid, 0) >= INBOUND_TRIES:
                self.state.mark_seen(sid, False)
                continue
            if not re.fullmatch(r"\+[0-9]{4,15}", sender):
                self.state.mark_seen(sid, False)    # an alphanumeric sender cannot be answered anyway
                continue
            if not self.state.inbound_room():
                return
            self.hand_over(sid, sender, s["deliver_to"], body[:MAX_CHARS], now)
