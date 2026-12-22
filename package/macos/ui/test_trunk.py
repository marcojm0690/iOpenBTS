#!/usr/bin/env python3
"""Offline test of the outside line: no radio, no network, nothing in ~/openbts.

    python3 test_trunk.py [WORKDIR [SCENARIO ...]]   # all of them take about 5 minutes

Scenarios: outbound one-at-a-time refusals international timelimit inbound password permissions
number-reuse off

Three FreeSWITCH instances talk over the loopback interface:

  stand-in OpenBTS  127.0.0.1:5062   places calls as a phone (From user IMSI...) and answers them
  the cell          127.0.0.1:5060   the real configuration written by openbts_ui.py
                    127.0.0.1:5080   its "trunk" profile with the registering gateway
  fake provider     127.0.0.1:5090   requires digest authentication for REGISTER and INVITE

The cell's FreeSWITCH is configured through openbts_ui itself (change_outside,
outside_phone, ...), so what is tested is what the web page does.
"""

import json
import math
import os
import re
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
SWITCH = "/opt/homebrew/opt/freeswitch/bin/freeswitch"
WORK = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="trunk-test-")
ONLY = sys.argv[2:]
os.makedirs(WORK, exist_ok=True)
PREFIX = os.path.join(WORK, "prefix")
os.environ["PREFIX"] = PREFIX
os.environ["OPENBTS_SIP"] = "127.0.0.1:5062"
sys.path.insert(0, HERE)
import openbts_ui as ui          # noqa: E402  (reads PREFIX when imported)
import outside                   # noqa: E402

IMSI = {"2001": "001010000000001", "2002": "001010000000002", "2003": "001010000000003"}
DID = "+50622223333"
PROVIDER_PASSWORD = "s3cret-pw"
results = []
children = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print("%s  %s%s" % ("PASS" if ok else "FAIL", name, ("  -- " + str(detail)) if detail and not ok else ""),
          flush=True)


# ---------------------------------------------------------------- FreeSWITCH helpers

def esl(port, password, command, timeout=40):
    if command.startswith(("originate", "bgapi originate")):
        # Never sent twice: on a busy host the answer can be late while the call is already up,
        # and a second one would be refused for the one-at-a-time limit, which is not what is tested.
        return esl_once(port, password, command, 90)
    for attempt in range(3):        # a busy FreeSWITCH sometimes accepts and then stays silent
        try:
            return esl_once(port, password, command, timeout if attempt == 2 else 8)
        except (TimeoutError, socket.timeout):
            time.sleep(2)
    return esl_once(port, password, command, timeout)


def esl_once(port, password, command, timeout):
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        stream = sock.makefile("rb")

        def reply():
            headers = {}
            while True:
                line = stream.readline().decode(errors="replace").strip()
                if not line:
                    break
                name, _, value = line.partition(":")
                headers[name] = value.strip()
            return headers, stream.read(int(headers.get("Content-Length", "0"))).decode(errors="replace")

        reply()
        sock.sendall(("auth %s\n\n" % password).encode())
        reply()
        sock.sendall(("api %s\n\n" % command).encode())
        return reply()[1].strip()


def fake_config(name, esl_port, sip_port, rtp, profile, context, dialplan, directory="", auth_calls="false"):
    base = os.path.join(WORK, name)
    for d in ("conf", "log", "db", "run", "temp", "storage"):
        os.makedirs(os.path.join(base, d), exist_ok=True)
    modules = "".join('<load module="mod_%s"/>' % m for m in (
        "console", "logfile", "event_socket", "sofia", "commands", "dptools", "dialplan_xml", "spandsp",
        "tone_stream", "sndfile", "amr"))
    xml = """<?xml version="1.0"?>
<document type="freeswitch/xml">
  <section name="configuration">
    <configuration name="switch.conf"><settings>
      <param name="rtp-start-port" value="%d"/><param name="rtp-end-port" value="%d"/>
    </settings></configuration>
    <configuration name="modules.conf"><modules>%s</modules></configuration>
    <configuration name="console.conf"><settings><param name="loglevel" value="info"/></settings></configuration>
    <configuration name="logfile.conf"><settings/><profiles><profile name="default"><settings>
      <param name="logfile" value="%s"/></settings>
      <mappings><map name="all" value="info,notice,warning,err,crit,alert"/></mappings></profile></profiles></configuration>
    <configuration name="event_socket.conf"><settings>
      <param name="listen-ip" value="127.0.0.1"/><param name="listen-port" value="%d"/>
      <param name="password" value="pw"/></settings></configuration>
    <configuration name="sofia.conf"><profiles><profile name="%s"><settings>
      <param name="context" value="%s"/><param name="dialplan" value="XML"/>
      <param name="sip-ip" value="127.0.0.1"/><param name="sip-port" value="%d"/>
      <param name="rtp-ip" value="127.0.0.1"/><param name="auth-calls" value="%s"/>
      <param name="rtp-timer-name" value="soft"/>
      <param name="inbound-codec-prefs" value="PCMU,GSM"/><param name="outbound-codec-prefs" value="GSM,PCMU"/>
    </settings></profile></profiles></configuration>
  </section>
  <section name="dialplan"><context name="%s">%s</context></section>
  %s
</document>""" % (rtp[0], rtp[1], modules, os.path.join(base, "log", "freeswitch.log"), esl_port, profile, context,
                  sip_port, auth_calls, context, dialplan, directory)
    with open(os.path.join(base, "conf", "freeswitch.xml"), "w") as f:
        f.write(xml)
    return base


def start_switch(base):
    args = [SWITCH, "-nc", "-nf", "-nonat"]
    for option in ("conf", "log", "db", "run", "temp", "storage"):
        args += ["-" + option, os.path.join(base, option)]
    out = open(os.path.join(base, "stdout.log"), "ab")
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                            start_new_session=True, env=dict(os.environ, PATH="/opt/homebrew/bin:" + os.environ["PATH"]))
    children.append(proc)
    return proc


def wait_for(what, test, seconds=300):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if test():
                return True
        except OSError:
            pass
        time.sleep(1)
    print("timed out waiting for", what, flush=True)
    return False


def log_text(base):
    try:
        with open(os.path.join(base, "log", "freeswitch.log"), errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def action(app, data=""):
    return '<action application="%s" data="%s"/>' % (app, data)


def ext(name, expression, *actions):
    return ('<extension name="%s"><condition field="destination_number" expression="%s">%s</condition></extension>'
            % (name, expression, "".join(actions)))


def rms(path):
    try:
        with wave.open(path) as w:
            data = w.readframes(w.getnframes())
            samples = struct.unpack("<%dh" % (len(data) // 2), data)
            return (sum(s * s for s in samples) / max(len(samples), 1)) ** 0.5
    except (OSError, wave.Error, struct.error):
        return 0.0


# ---------------------------------------------------------------- the three instances

def build():
    # Fake provider: digest authentication for registrations and calls.
    provider_plan = "".join([
        ext("hold", r"^(\+50688881234|\+14155550123|\+50688880000)$",
            action("log", "INFO PROVIDER-CALL from=${caller_id_number} to=${destination_number} codec=${read_codec}"),
            action("answer"), action("playback", "tone_stream://%(2500,0,440);loops=1"), action("sleep", "6000"),
            action("hangup")),
        ext("else", "^.*$", action("log", "INFO PROVIDER-NOROUTE to=${destination_number}"),
            action("hangup", "UNALLOCATED_NUMBER")),
    ])
    directory = ('<section name="directory"><domain name="127.0.0.1">'
                 '<variables><variable name="user_context" value="public"/></variables>'
                 '<users><user id="trunkuser"><params><param name="password" value="%s"/></params></user></users>'
                 '</domain></section>' % PROVIDER_PASSWORD)
    provider = fake_config("provider", 8831, 5090, (17000, 17100), "provider", "public", provider_plan,
                           directory, auth_calls="true")

    # Stand-in OpenBTS: answers calls for a phone, plays a tone and records what it hears.
    # Two phones that do not take a call: 2003 is busy, 2002 rings and nobody answers.
    bts_plan = ext("busy", "^IMSI%s$" % IMSI["2003"], action("hangup", "USER_BUSY")) \
        + ext("silent", "^IMSI%s$" % IMSI["2002"], action("ring_ready"), action("sleep", "60000")) \
        + ext("phone", "^.*$",
                   action("log", "INFO BTS-INVITE from=${caller_id_number} to=${destination_number} codec=${read_codec}"),
                   action("answer"), action("playback", "tone_stream://%(2500,0,880);loops=1"),
                   action("sleep", "1000"), action("hangup"))
    bts = fake_config("bts", 8832, 5062, (18000, 18100), "bts", "bts", bts_plan)

    # The cell: the real thing, through openbts_ui.
    os.makedirs(os.path.dirname(ui.SUBSCRIBER_DB), exist_ok=True)
    os.makedirs(ui.CONFIG_DIR, exist_ok=True)
    db = sqlite3.connect(ui.SUBSCRIBER_DB)
    db.execute("create table if not exists sip_buddies (username text, callerid text)")
    for number, imsi in IMSI.items():
        db.execute("insert into sip_buddies values (?, ?)", ("IMSI" + imsi, number))
    db.commit()
    db.close()
    ui.write_switch_config()
    return provider, bts


def cell_command(command):
    """The cell's FreeSWITCH can take several seconds to answer on a busy host: the product
    code allows it 30 s for a change and 2 s for a status question; the test is not about that."""
    for attempt in range(3):
        reply = ui.switch_command(command, timeout=20)
        if reply is not None:
            return reply
    return None


def channels():
    match = re.search(r"(\d+) total", cell_command("show channels count") or "")
    return int(match.group(1)) if match else -1


def wait_idle(seconds=60):
    """Outside calls are limited to one at a time, so a scenario starts only when the
    last one is gone: no channel on the cell twice in a row, a few seconds apart (a
    scenario once began while the previous call was still up and was refused USER_BUSY)."""
    deadline = time.time() + seconds
    quiet = 0
    while time.time() < deadline:
        quiet = quiet + 1 if channels() == 0 else 0
        if quiet >= 2:
            time.sleep(1.5)
            return True
        time.sleep(2)
    # A call that never ends would make every later scenario fail with USER_BUSY and hide what
    # they test: say what was left, end it on all three instances, carry on.
    left = [line.split(",")[4] + " " + line.split(",")[10] + " " + line.split(",")[11][:40]
            for line in (cell_command("show channels") or "").splitlines()[1:] if line.count(",") > 11]
    print("   (the cell was still busy after %d s: %s; ending those calls)" % (seconds, left))
    cell_command("hupall normal_clearing")
    for port in (8831, 8832):
        esl(port, "pw", "hupall normal_clearing")
    time.sleep(3)
    return False


def place_call(number, dialled, then=None):
    """The stand-in phone dials `dialled`; returns FreeSWITCH's answer to originate and the recording."""
    record = os.path.join(WORK, "phone-heard-%s-%d.wav" % (re.sub("[^0-9]", "", dialled), time.time()))
    app = then or "record(%s 4)" % record
    return esl(8832, "pw",
               "originate {origination_caller_id_number=IMSI%s,absolute_codec_string=GSM,"
               "originate_timeout=25,ignore_early_media=true}sofia/bts/%s@127.0.0.1:5060 &%s"
               % (IMSI[number], dialled, app)), record


def provider_call(destination):
    record = os.path.join(WORK, "provider-heard-%d.wav" % time.time())
    out = esl(8831, "pw", "originate {origination_caller_id_number=+50699998888,"
              "absolute_codec_string=PCMU,originate_timeout=25,ignore_early_media=true}"
              "sofia/provider/%s@127.0.0.1:5080 &record(%s 4)" % (destination, record))
    return out, record


def gateway_state():
    return outside.registration_state(cell_command("sofia status gateway outside"))


def registered(seconds=60):
    return wait_for("REGED", lambda: gateway_state() == "REGED", seconds)


def settings_form(**changes):
    form = {"server": "127.0.0.1:5090", "user": "trunkuser", "password": PROVIDER_PASSWORD,
            "number": DID, "ring": "2001", "enabled": True, "international": False, "tls": False,
            "plus": True, "country": "506"}
    form.update(changes)
    return form


def provider_calls(provider):
    return re.findall(r"PROVIDER-CALL from=(\S+) to=(\S+)", log_text(provider))


# ---------------------------------------------------------------- scenarios

def sc_outbound(provider, bts):
    out, rec = place_call("2001", "88881234")
    check("ticked phone: 88881234 is answered", out.startswith("+OK"), out)
    time.sleep(1)
    check("the provider got +50688881234 from the provider's own number",
          ("+50622223333", "+50688881234") in provider_calls(provider), provider_calls(provider))
    check("the provider got PCMU, the phone side GSM",
          re.search(r"PROVIDER-CALL .* codec=PCMU", log_text(provider)) is not None)
    wait_idle()
    check("audio from the provider reaches the phone (PCMU -> GSM)", rms(rec) > 100, "rms %.0f" % rms(rec))


def sc_one_at_a_time(provider, bts):
    esl(8832, "pw", "bgapi originate {origination_caller_id_number=IMSI%s,absolute_codec_string=GSM,"
        "ignore_early_media=true}sofia/bts/88881234@127.0.0.1:5060 &sleep(8000)" % IMSI["2001"])
    time.sleep(3)
    check("a call is up", channels() > 0, channels())
    second, _ = place_call("2002", "88881234")
    check("one outside call at a time: the second is refused (USER_BUSY)", second.startswith("-ERR USER_BUSY"), second)
    check("an inbound call is refused while one is up too",
          provider_call(DID)[0].startswith("-ERR"))
    wait_idle()
    third, _ = place_call("2002", "88881234")
    check("allowed again once the first ended", third.startswith("+OK"), third)
    wait_idle()


def sc_refusals(provider, bts):
    before = provider_calls(provider)
    for number, dialled, why in (("2003", "88881234", "phone that was not ticked"),
                                 ("2001", "+14155550123", "international while off"),
                                 ("2001", "112", "emergency number"),
                                 ("2001", "9999999", "short number"),
                                 ("2001", "88881234x", "malformed number")):
        out, _ = place_call(number, dialled)
        check("refused: " + why, out.startswith("-ERR"), out)
    check("none of them reached the provider", provider_calls(provider) == before, provider_calls(provider))


def sc_international(provider, bts):
    ui.change_outside(settings_form(international=True))
    check("trunk stays registered after a dialplan-only change", registered(), gateway_state())
    out, _ = place_call("2001", "0014155550123")
    check("00-prefixed international call works when switched on", out.startswith("+OK"), out)
    time.sleep(1)
    check("the provider got it as +14155550123", ("+50622223333", "+14155550123") in provider_calls(provider))
    wait_idle()
    before = provider_calls(provider)
    for premium in ("+19005551234", "+19765551234", "+506900123456", "0044909123456", "+447012345678",
                    "+8821234567", "+97912345678"):
        out, _ = place_call("2001", premium)
        check("premium number %s is blocked" % premium, out.startswith("-ERR"), out)
    check("none of them reached the provider", provider_calls(provider) == before, provider_calls(provider))
    ui.change_outside(settings_form())
    check("back to national only: registered", registered(), gateway_state())


def sc_timelimit(provider, bts):
    outside.MAX_CALL_SECONDS = 4
    ui.outside_phone("2001", True)      # rewrites the dialplan with the shorter limit
    placed = time.time()
    out, _ = place_call("2001", "88881234", then="sleep(30000)")
    answered = time.time() - placed
    time.sleep(1)
    check("the call is up", channels() > 0, channels())
    while channels() > 0 and time.time() - placed < 20:
        time.sleep(0.5)
    lasted = time.time() - placed
    # 4 s limit from the start of routing; the provider alone would keep it ~8.5 s after answering
    check("hung up by the time limit (4 s), not by the provider (8.5 s)", answered + 2 < lasted < answered + 6.5,
          "answered after %.1f s, ended after %.1f s" % (answered, lasted))
    outside.MAX_CALL_SECONDS = 1800
    ui.outside_phone("2001", True)
    wait_idle()


def sc_inbound(provider, bts):
    out, rec = provider_call(DID)
    check("provider call to our number rings the chosen phone and is answered", out.startswith("+OK"), out)
    time.sleep(1)
    check("the phone sees the caller's number", "BTS-INVITE from=+50699998888" in log_text(bts), log_text(bts)[-400:])
    check("the phone side is GSM", re.search(r"BTS-INVITE .* codec=GSM", log_text(bts)) is not None)
    wait_idle()
    check("audio from the phone reaches the provider (GSM -> PCMU)", rms(rec) > 100, "rms %.0f" % rms(rec))
    out, _ = provider_call("trunkuser")
    check("a call to the registered user name rings the phone too", out.startswith("+OK"), out)
    wait_idle()
    for wrong in ("+50600000000", "88881234", "+50688881234", "2002", "600", "+50622223334"):
        out, _ = provider_call(wrong)
        check("inbound call to %s is refused" % wrong, out.startswith("-ERR"), out)
    check("the phone got exactly the two calls to our number",
          len(re.findall(r"\[INFO\] \S+ BTS-INVITE", log_text(bts))) == 2, re.findall(r"BTS-INVITE.*", log_text(bts)))
    check("nothing from the provider was relayed back out through the gateway",
          not [c for c in provider_calls(provider) if c[0] == "+50699998888"], provider_calls(provider))


def sc_password(provider, bts):
    # An unknown user: the fake provider has no registration to refresh for it.
    ui.change_outside(settings_form(user="nosuchuser"))
    check("wrong user: the gateway does not register",
          wait_for("not registered", lambda: gateway_state() not in (None, "REGED"), 40), gateway_state())
    time.sleep(3)
    check("wrong user: still not registered", gateway_state() != "REGED", gateway_state())
    out, _ = place_call("2001", "88881234")
    check("wrong user: calls out fail", out.startswith("-ERR"), out)
    started = time.time()
    ui.change_outside(settings_form())      # corrected at once: the second save must not be lost
    check("corrected details: registered", registered(), gateway_state())
    check("saving waits for the profile (no lost restart)", time.time() - started > 0.5)
    # and twice in a row, fast
    ui.change_outside(settings_form(user="nosuchuser"))
    ui.change_outside(settings_form())
    check("typo and fix saved back to back: registered", registered(), gateway_state())


def sc_permissions(provider, bts):
    ui.outside_phone("2001", False)
    out, _ = place_call("2001", "88881234")
    check("untick: the phone can no longer call out", out.startswith("-ERR"), out)
    ui.outside_phone("2001", True)
    out, _ = place_call("2001", "88881234")
    check("tick again: it can", out.startswith("+OK"), out)
    wait_idle()
    check("permission list is as set", outside.load(ui.OUTSIDE_FILE)["allowed"] == ["2001", "2002"])
    check("the settings file with the password is private (0600)",
          oct(os.stat(ui.OUTSIDE_FILE).st_mode & 0o777) == "0o600")
    check("the FreeSWITCH configuration is private",
          oct(os.stat(os.path.join(ui.SWITCH_DIR, "conf", "freeswitch.xml")).st_mode & 0o777) == "0o600"
          and oct(os.stat(ui.SWITCH_DIR).st_mode & 0o777) == "0o700")
    try:
        shown = json.dumps(ui.status(ui.Cell()))
    except Exception as e:      # the page's status call must not break
        shown = ""
        check("status() works", False, repr(e))
    check("the status the page receives never contains the password", shown and PROVIDER_PASSWORD not in shown)
    check("the status says whether the line is registered",
          json.loads(shown)["outside"]["state"] == "REGED" if shown else False)


def sc_number_reuse(provider, bts):
    """Removing a phone must take its outside-call permission with it, so the next phone
    given that cell number does not inherit calls that cost money."""
    real_run = ui.subprocess.run

    def fake_run(cmd, *args, **kwargs):     # stands in for add-subscriber.sh
        if os.path.basename(cmd[0]) != "add-subscriber.sh":
            return real_run(cmd, *args, **kwargs)
        db = sqlite3.connect(ui.SUBSCRIBER_DB)
        if cmd[1] == "--remove":
            db.execute("delete from sip_buddies where username=?", ("IMSI" + cmd[2],))
        else:
            db.execute("delete from sip_buddies where username=?", ("IMSI" + cmd[1],))
            db.execute("insert into sip_buddies values (?, ?)", ("IMSI" + cmd[1], cmd[2]))
        db.commit()
        db.close()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    ui.subprocess.run = fake_run
    try:
        ui.change_subscriber("--remove", IMSI["2002"])
        check("removing a phone removes its permission", "2002" not in outside.load(ui.OUTSIDE_FILE)["allowed"],
              outside.load(ui.OUTSIDE_FILE)["allowed"])
        ui.change_subscriber(IMSI["2003"], "2002")      # another phone takes the number 2002
        out, _ = place_call("2003", "88881234")
        check("the next phone with that number cannot call out", out.startswith("-ERR"), out)
        out, _ = place_call("2001", "88881234")
        check("a phone that kept its permission still can", out.startswith("+OK"), out)
        wait_idle()
        ui.change_subscriber("--remove", IMSI["2001"])
        check("removing the phone that rings clears the ring setting", outside.load(ui.OUTSIDE_FILE)["ring"] == "")
        ui.change_outside(settings_form(ring=""))
        check("registered with nobody to ring", registered(), gateway_state())
        check("no phone to ring: inbound calls are refused", provider_call(DID)[0].startswith("-ERR"))
    finally:
        ui.subprocess.run = real_run


def sc_off(provider, bts):
    ui.change_outside(settings_form(enabled=False))
    check("line off: the trunk profile stops", wait_for("stopped", lambda: not ui.trunk_up(), 30))
    out, _ = place_call("2001", "88881234")
    check("line off: no way out", out.startswith("-ERR"), out)
    permissions = outside.load(ui.OUTSIDE_FILE)["allowed"]
    ui.forget_outside()
    line = outside.load(ui.OUTSIDE_FILE)
    check("forget: details and password gone, permissions kept",
          line["password"] == "" and line["server"] == "" and line["allowed"] == permissions, line)
    check("forget: the password is nowhere on disk",
          PROVIDER_PASSWORD not in open(ui.OUTSIDE_FILE).read()
          and PROVIDER_PASSWORD not in open(os.path.join(ui.SWITCH_DIR, "conf", "freeswitch.xml")).read())


def messages(number):
    """How many messages wait in a mailbox, read from the mailbox database."""
    path = os.path.join(ui.SWITCH_DIR, "db", "voicemail_default.db")
    try:
        with sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5) as db:
            return db.execute("select count(*) from voicemail_msgs where username = ?", (number,)).fetchone()[0]
    except sqlite3.Error:
        return 0


def recording_started(number):
    """FreeSWITCH opens the message file once the greeting is over and the beep has sounded."""
    box = os.path.join(ui.SWITCH_DIR, "storage", "voicemail", "default", "127.0.0.1", number)
    return os.path.isdir(box) and bool(os.listdir(box))


def hang_up_after_recording(number):
    """The greeting takes about 15 s, and several times that on a busy host: wait for the beep, then speak a while."""
    wait_for("recording", lambda: recording_started(number), 600)
    time.sleep(90)                  # anything under 2 s of sound is discarded; a loaded host can run 20 times slow
    esl(8832, "pw", "hupall normal_clearing")
    wait_idle()


def tone_file():
    """Four seconds of a 440 Hz tone: what a caller says into the mailbox."""
    path = os.path.join(WORK, "vm-tone.wav")
    if not os.path.exists(path):
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * n / 8000)))
                                   for n in range(8000 * 4)))
    return path


def call_and_leave(caller, dialled):
    """The stand-in phone `caller` dials `dialled` and keeps sending a tone until it is hung up."""
    return esl(8832, "pw", "originate {origination_caller_id_number=IMSI%s,absolute_codec_string=GSM,"
               "originate_timeout=60,ignore_early_media=true}sofia/bts/%s@127.0.0.1:5060 &endless_playback(%s)"
               % (IMSI[caller], dialled, tone_file()))


def sc_voicemail(provider, bts):
    check("voicemail is available (prompts found)", ui.voicemail.available())
    check("every phone has a mailbox", "2003" in open(os.path.join(ui.SWITCH_DIR, "conf", "freeswitch.xml")).read()
          and ui.voicemail.directory_xml(ui.subscribers()).count("<user ") == 3)

    # a caller who hangs up while it rings leaves nothing
    before = messages("2002")
    esl(8832, "pw", "bgapi originate {origination_caller_id_number=IMSI%s,absolute_codec_string=GSM,"
        "originate_timeout=60,ignore_early_media=true}sofia/bts/2002@127.0.0.1:5060 &sleep(60000)" % IMSI["2001"])
    time.sleep(6)
    esl(8832, "pw", "hupall normal_clearing")
    wait_idle()
    check("hanging up while it rings leaves no message", messages("2002") == before, messages("2002"))

    # a busy phone: the caller is answered by the mailbox and a message is kept
    before = messages("2003")
    out = call_and_leave("2001", "2003")
    check("a busy phone: the caller reaches the mailbox", out.startswith("+OK"), out)
    hang_up_after_recording("2003")
    check("a message is kept for the busy phone", wait_for("message", lambda: messages("2003") == before + 1, 120),
          messages("2003"))
    files = []
    for root, _, names in os.walk(os.path.join(ui.SWITCH_DIR, "storage")):
        files += [os.path.join(root, n) for n in names if n.endswith(".wav") and "2003" in root]
    check("it holds the caller's sound", files and max(rms(f) for f in files) > 100,
          [(f, rms(f)) for f in files])
    check("and it is for 2003 only", messages("2001") == 0 and messages("2002") == 0,
          (messages("2001"), messages("2002")))

    # a phone that rings and is not answered: after 25 seconds, the mailbox
    before = messages("2002")
    started = time.time()
    out = call_and_leave("2001", "2002")
    waited = time.time() - started
    check("unanswered: the mailbox picks up after about 25 s", out.startswith("+OK") and 20 < waited < 45,
          (out, waited))
    hang_up_after_recording("2002")
    check("a message is kept for the phone that did not answer",
          wait_for("message", lambda: messages("2002") == before + 1, 120), messages("2002"))

    # 700: a phone hears its own mailbox, with no password asked
    heard = os.path.join(WORK, "vm-heard.wav")
    out = esl(8832, "pw", "originate {origination_caller_id_number=IMSI%s,absolute_codec_string=GSM,"
              "originate_timeout=30,ignore_early_media=true}sofia/bts/700@127.0.0.1:5060 &record(%s 14)"
              % (IMSI["2003"], heard))
    check("700 is answered", out.startswith("+OK"), out)
    time.sleep(16)
    esl(8832, "pw", "hupall normal_clearing")
    wait_idle()
    log = log_text(ui.SWITCH_DIR)
    check("700 from 2003 opens mailbox 2003", "voicemail check default 127.0.0.1 2003" in log.replace("(", " ").replace(")", " ")
          or "check default 127.0.0.1 2003" in log, log[-600:])
    check("it plays something", rms(heard) > 50, rms(heard))
    check("no password was asked", "vm-enter_pass" not in log and "voicemail_enter_pass" not in log)
    out = esl(8832, "pw", "originate {origination_caller_id_number=+50611112222,originate_timeout=10}"
              "sofia/bts/700@127.0.0.1:5060 &echo")
    check("700 from a number that is no phone on the cell is refused", out.startswith("-ERR"), out)


SCENARIOS = [("outbound", sc_outbound), ("one-at-a-time", sc_one_at_a_time), ("refusals", sc_refusals),
             ("international", sc_international), ("timelimit", sc_timelimit), ("inbound", sc_inbound),
             ("password", sc_password), ("permissions", sc_permissions), ("number-reuse", sc_number_reuse),
             ("off", sc_off), ("voicemail", sc_voicemail)]


def main():
    if not os.access(SWITCH, os.X_OK):
        sys.exit("FreeSWITCH is not installed: brew install freeswitch")
    for port in (5060, 5062, 5080, 5090, 8821, 8831, 8832):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                sys.exit("port %d is in use: stop the cell first" % port)
    provider, bts = build()
    # One at a time: three FreeSWITCHes starting together on a busy Mac can stall for minutes.
    start_switch(provider)
    ok = wait_for("provider", lambda: "BIND-URL" in esl(8831, "pw", "sofia status profile provider"))
    start_switch(bts)
    ok = ok and wait_for("stand-in", lambda: "BIND-URL" in esl(8832, "pw", "sofia status profile bts"))
    cell_proc = start_switch(ui.SWITCH_DIR)
    ok = ok and wait_for("cell", lambda: ui.switch_ready(cell_proc.pid))
    check("instances start", ok)
    if not ok:
        return

    # --- the line is off: nothing outside exists
    check("line off: no trunk profile", not ui.trunk_up())
    out, _ = place_call("2001", "88881234")
    check("line off: a phone cannot dial out", out.startswith("-ERR"), out)

    # --- turn it on through the same code the web page calls
    ui.outside_phone("2001", True)
    ui.outside_phone("2002", True)
    ui.change_outside(settings_form())
    check("trunk profile starts", wait_for("trunk", ui.trunk_up, 60))
    check("gateway registers with the provider (digest auth)", registered(), gateway_state())

    for name, scenario in SCENARIOS:
        if ONLY and name not in ONLY:
            continue
        print("--- %s" % name, flush=True)
        scenario(provider, bts)


def cleanup():
    with open(os.path.join(WORK, "pids"), "w") as f:
        f.write(" ".join(str(proc.pid) for proc in children))
    if os.environ.get("KEEP"):
        print("KEEP=1: instances left running, pids in %s/pids" % WORK, flush=True)
        return
    for proc in children:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    time.sleep(2)
    for proc in children:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


if __name__ == "__main__":
    try:
        main()
    finally:
        cleanup()
    failed = [n for n, ok in results if not ok]
    print("\n%d checks, %d failed%s" % (len(results), len(failed), (": " + "; ".join(failed)) if failed else ""))
    print("work directory:", WORK)
    sys.exit(1 if failed else 0)
