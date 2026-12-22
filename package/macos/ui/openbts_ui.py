#!/usr/bin/env python3
"""Local web UI that starts, stops and watches an OpenBTS cell on macOS.

Installed by install-ui.sh into $PREFIX/ui and launched by OpenBTS.app.
Standard library only, so it runs on the Python that ships with the Xcode tools.

  openbts_ui.py --launch   start the server if needed, then open the browser
  openbts_ui.py --serve    run the server in the foreground

The page can key a transmitter, so the server listens on 127.0.0.1 only, checks
the Host header (DNS rebinding) and requires a per-run token on every POST.
"""

import json
import os
import re
import secrets
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import outside      # noqa: E402  the outside line (SIP provider), next to this file
import sms_gateway  # noqa: E402  texts to and from other networks, next to this file
import ussd         # noqa: E402  *100# and *101#, answered by the cell
import voicemail    # noqa: E402  mailboxes, and 700 to listen

PREFIX = os.environ.get("PREFIX") or os.path.dirname(HERE)
PORT = int(os.environ.get("OPENBTS_UI_PORT", "8765"))
URL = "http://127.0.0.1:%d/" % PORT

ROOT_DIR = os.path.join(PREFIX, "OpenBTS")
CONFIG_DIR = os.path.join(PREFIX, "etc", "OpenBTS")
LOG_DIR = os.path.join(PREFIX, "var", "log")
TMSI_DB = os.path.join(PREFIX, "var", "run", "openbts", "TMSITable.db")

# FreeSWITCH is the telephone switch that connects calls; OpenBTS only does the radio side.
SWITCH = "/opt/homebrew/opt/freeswitch/bin/freeswitch"
SWITCH_DIR = os.path.join(PREFIX, "freeswitch")
BTS_SIP = os.environ.get("OPENBTS_SIP", "127.0.0.1:5062")
SUBSCRIBER_DB = os.path.join(PREFIX, "var", "lib", "OpenBTS", "sqlite3.db")
ECHO_NUMBER = "600"
# FreeSWITCH control channel. Its default, 8021, is taken by the macOS ftp-proxy.
SWITCH_CONTROL_PORT = 8821
# The provider settings, with the password: this user only.
OUTSIDE_FILE = os.path.join(CONFIG_DIR, "outside.json")
TLS_CA = os.environ.get("OPENBTS_TLS_CA", "/etc/ssl/cert.pem")
# Texts to other networks: the provider account and token, and what the gateway counted.
SMS_FILE = os.path.join(CONFIG_DIR, "sms.json")
SMS_STATE = os.path.join(CONFIG_DIR, "sms-state.json")
SMQUEUE_DB = os.path.join(CONFIG_DIR, "smqueue.db")
gateway = None
responder = None
# Cell broadcast: a message shown on every phone that has it switched on. Needs a restart to start.
BROADCAST_FILE = os.path.join(CONFIG_DIR, "broadcast.json")
BROADCAST_DB = os.path.join(PREFIX, "var", "run", "openbts", "SMSCB.db")
DATA_FILE = os.path.join(CONFIG_DIR, "data.json")
NET_SOCKET = os.environ.get("OPENBTS_NET_SOCKET", "/var/run/org.openbts.net.sock")
DATA_DNS = "1.1.1.1 8.8.8.8"   # public resolvers: the Mac's own are on the home network, which phones may not reach

# name, binary, environment variable that selects its config database
DAEMONS = [
    ("freeswitch", SWITCH, None),
    ("sipauthserve", os.path.join(PREFIX, "sbin", "sipauthserve"), "SIPAuthServeConfigFile"),
    ("smqueue", os.path.join(PREFIX, "sbin", "smqueue"), "SMQueueConfigFile"),
    ("OpenBTS", os.path.join(ROOT_DIR, "OpenBTS"), "OpenBTSConfigFile"),
]
NAMES = [d[0] for d in DAEMONS] + ["transceiver"]
RESTART_DELAY = 10      # seconds, like ThrottleInterval in the launchd plists
RESTART_LIMIT = 5       # give up after this many unexpected exits ...
RESTART_WINDOW = 600    # ... within this many seconds


def log_path(name):
    return os.path.join(LOG_DIR, "ui-%s.log" % name)


def processes():
    """[(pid, pgid, elapsed, argv0)] for every process named like one of ours."""
    out = subprocess.run(["ps", "-axo", "pid=,pgid=,etime=,command="],
                         capture_output=True, text=True).stdout
    found = []
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        argv0 = parts[3].split()[0]
        if os.path.basename(argv0) in NAMES:
            found.append((int(parts[0]), int(parts[1]), parts[2], argv0))
    return found


def survey():
    """Split running processes into ours (from PREFIX) and foreign ones."""
    procs = processes()
    ours, foreign = {}, []
    for name, binary, _ in DAEMONS:
        for p in procs:
            if p[3] == binary:
                ours[name] = p
    # OpenBTS starts ./transceiver in its own process group.
    for p in procs:
        if os.path.basename(p[3]) == "transceiver" and "OpenBTS" in ours and p[1] == ours["OpenBTS"][1]:
            ours["transceiver"] = p
    mine = {p[0] for p in ours.values()}
    foreign = [p for p in procs if p[0] not in mine]
    return ours, foreign


def radio_connected():
    out = subprocess.run(["ioreg", "-p", "IOUSB", "-l"], capture_output=True, text=True).stdout
    return '"idVendor" = 9472' in out     # 0x2500, Ettus and compatible boards


def signal_group(pid, pgid, sig):
    try:
        if pid == pgid:
            os.killpg(pgid, sig)
        else:
            os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


class Cell:
    def __init__(self):
        self.lock = threading.RLock()
        self.wanted = False
        self.children = {}      # name -> Popen
        self.exits = []         # times of unexpected exits
        self.restart_at = {}    # name -> time
        self.message = ""
        self.awake = None       # caffeinate, while the cell is on

    def environment(self, config_var, name):
        env = dict(os.environ)
        env["PATH"] = "/opt/homebrew/bin:" + env.get("PATH", "/usr/bin:/bin")
        if config_var:
            env[config_var] = os.path.join(CONFIG_DIR, "%s.db" % name)
        # A Finder-launched app does not read the shell profile. Boards that are
        # not genuine Ettus units need their own FPGA image from ~/.uhd/images.
        custom = os.path.expanduser("~/.uhd/images")
        if "UHD_IMAGES_DIR" not in env and os.path.exists(os.path.join(custom, "usrp_b210_fpga.bin")):
            env["UHD_IMAGES_DIR"] = custom
        return env

    def spawn(self, name):
        _, binary, config_var = next(d for d in DAEMONS if d[0] == name)
        args = [binary]
        if name == "freeswitch":
            args += ["-nc", "-nf", "-nonat"]
            for option in ("conf", "log", "db", "run", "temp", "storage"):
                args += ["-" + option, os.path.join(SWITCH_DIR, option)]
        path = log_path(name)
        if os.path.exists(path) and os.path.getsize(path) > 20 * 1024 * 1024:
            os.replace(path, path + ".1")
        with open(path, "ab") as log:
            log.write(("\n=== %s started %s ===\n" % (name, time.strftime("%F %T"))).encode())
            log.flush()
            self.children[name] = subprocess.Popen(
                args, cwd=ROOT_DIR, env=self.environment(config_var, name),
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True)

    def start(self):
        with self.lock:
            ours, foreign = survey()
            if foreign:
                raise RuntimeError("Another %s is already running (pid %d). Stop it first."
                                   % (os.path.basename(foreign[0][3]), foreign[0][0]))
            if ours:
                raise RuntimeError("The cell is already running.")
            missing = [b for _, b, _ in DAEMONS if not os.access(b, os.X_OK)]
            if missing:
                raise RuntimeError("Not installed: %s (run install-ui.sh)" % missing[0])
            write_switch_config()
            point_smqueue_at_gateway()
            prepare_cell_extras()
            if not radio_connected():
                raise RuntimeError("No radio found on USB.")
            os.makedirs(LOG_DIR, exist_ok=True)
            # Fresh OpenBTS log, so the stall counters cover this run only.
            if os.path.exists(log_path("OpenBTS")):
                os.replace(log_path("OpenBTS"), log_path("OpenBTS") + ".1")
            self.exits, self.restart_at, self.message = [], {}, ""
            self.wanted = True
            for name, _, _ in DAEMONS:
                self.spawn(name)
            # A Mac that idle-sleeps takes the cell off the air. -w: never outlive this server.
            self.awake = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])

    def stop(self):
        with self.lock:
            self.wanted = False
            self.restart_at = {}
            targets = list(survey()[0].values())
            # An OpenBTS that just died can leave its transceiver in the group.
            child = self.children.get("OpenBTS")
            if child:
                targets.append((child.pid, child.pid, "", ""))
            for p in targets:
                signal_group(p[0], p[1], signal.SIGTERM)
            deadline = time.time() + 10
            while time.time() < deadline and self.alive():
                time.sleep(0.3)
            for p in list(survey()[0].values()) + targets:
                signal_group(p[0], p[1], signal.SIGKILL)
            for child in self.children.values():
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            self.children = {}
            if self.awake:
                self.awake.terminate()
                self.awake.wait()
                self.awake = None

    def alive(self):
        for child in self.children.values():
            child.poll()    # reap
        return bool(survey()[0])

    def watch(self):
        """Restart daemons that exit on their own, as launchd would."""
        while True:
            time.sleep(1)
            with self.lock:
                if not self.wanted:
                    continue
                now = time.time()
                for name, child in list(self.children.items()):
                    if child.poll() is None:
                        continue
                    if name not in self.restart_at:
                        if name == "OpenBTS":   # clear a left-over transceiver
                            signal_group(child.pid, child.pid, signal.SIGKILL)
                        self.exits = [t for t in self.exits if now - t < RESTART_WINDOW] + [now]
                        self.message = "%s exited (status %s) at %s" % (
                            name, child.returncode, time.strftime("%T"))
                        self.restart_at[name] = now + RESTART_DELAY
                    elif now >= self.restart_at[name]:
                        del self.restart_at[name]
                        self.spawn(name)
                if len(self.exits) >= RESTART_LIMIT:
                    reason = self.message
                    self.stop()
                    self.message = "Gave up after repeated failures. Last: " + reason


def cli(command):
    """One OpenBTS CLI command; the protocol is a 4-byte length then the text."""
    def read(sock, n):
        data = b""
        while len(data) < n:
            chunk = sock.recv(n - len(data))
            if not chunk:
                raise OSError("connection closed")
            data += chunk
        return data

    try:
        with socket.create_connection(("127.0.0.1", 49300), timeout=2) as sock:
            sock.sendall(struct.pack("!I", len(command)) + command.encode())
            size = struct.unpack("!I", read(sock, 4))[0]
            return read(sock, min(size, 100000)).decode(errors="replace").strip()
    except OSError:
        return None


def set_name(name):
    """The network name phones show. A running OpenBTS is told through the CLI so
    it applies at once; otherwise the config database is edited."""
    # OpenBTS' own rule is letters and digits; 16 keeps it readable on a phone.
    if not isinstance(name, str) or not re.fullmatch("[0-9A-Za-z]{1,16}", name):
        raise RuntimeError("The name must be 1 to 16 letters or digits, without spaces.")
    if "OpenBTS" in survey()[0]:
        if cli("config GSM.Identity.ShortName " + name) is None:
            raise RuntimeError("OpenBTS is still starting. Try again in a moment.")
    else:
        try:
            db = sqlite3.connect("file:%s?mode=rw" % os.path.join(CONFIG_DIR, "OpenBTS.db"),
                                 uri=True, timeout=2)
            try:
                with db:
                    db.execute("update config set valuestring=? where keystring=?",
                               (name, "GSM.Identity.ShortName"))
            finally:
                db.close()
        except sqlite3.Error as e:
            raise RuntimeError("Could not save the name: %s" % e)
    if config_values().get("GSM.Identity.ShortName") != name:
        raise RuntimeError("OpenBTS did not accept the name.")


def config_values():
    keys = ["GSM.Identity.MCC", "GSM.Identity.MNC", "GSM.Identity.ShortName",
            "GSM.Radio.Band", "GSM.Radio.C0"]
    try:
        db = sqlite3.connect("file:%s?mode=ro" % os.path.join(CONFIG_DIR, "OpenBTS.db"),
                             uri=True, timeout=1)
        try:
            rows = db.execute("select keystring, valuestring from config where keystring in (%s)"
                              % ",".join("?" * len(keys)), keys).fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return {}
    return dict(rows)


def query(path, sql, args=()):
    db = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=1)
    try:
        return db.execute(sql, args).fetchall()
    finally:
        db.close()


def subscribers():
    """{IMSI digits: phone number}"""
    try:
        rows = query(SUBSCRIBER_DB, "select username, callerid from sip_buddies")
    except sqlite3.Error:
        return {}
    return {user[4:]: number for user, number in rows
            if re.fullmatch("IMSI[0-9]{14,15}", user or "") and re.fullmatch("[0-9]+", number or "")}


def esl_password():
    path = os.path.join(SWITCH_DIR, "esl-password")
    if not os.path.exists(path):
        os.makedirs(SWITCH_DIR, exist_ok=True)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            f.write(secrets.token_hex(16))
    with open(path) as f:
        return f.read().strip()


def switch_dialplan(numbers):
    """600 echoes the caller's voice back; a subscriber's number rings that phone."""
    xml = []
    for imsi, number in numbers.items():    # show the caller's number, not the IMSI
        xml.append("""      <extension name="from-%s" continue="true">
        <condition field="${sip_from_user}" expression="^IMSI%s$">
          <action application="set" data="effective_caller_id_number=%s" inline="true"/>
          <action application="set" data="effective_caller_id_name=%s" inline="true"/>
        </condition>
      </extension>""" % (imsi, imsi, number, number))
    xml.append("""      <extension name="echo">
        <condition field="destination_number" expression="^%s$">
          <action application="answer"/>
          <action application="echo"/>
        </condition>
      </extension>""" % ECHO_NUMBER)
    if voicemail.available():
        xml.append(voicemail.check_extensions(numbers))
    for imsi, number in numbers.items():
        if voicemail.available():   # a phone that does not answer, is busy or is off takes a message
            before, after = voicemail.before_bridge(), voicemail.after_failed_bridge(number)
        else:
            before, after = '          <action application="set" data="hangup_after_bridge=true"/>', ""
        xml.append("""      <extension name="to-%s">
        <condition field="destination_number" expression="^%s$">
%s
          <action application="bridge" data="sofia/openbts/IMSI%s@%s"/>
%s
        </condition>
      </extension>""" % (imsi, number, before, imsi, BTS_SIP, after))
    # After the local numbers, so a number on the cell never goes outside.
    xml.append(outside.outgoing_extensions(outside.load(OUTSIDE_FILE), numbers))
    return "\n".join(x for x in xml if x)


def prepare_tls():
    """Certificate files for the trunk profile: an own certificate (FreeSWITCH
    insists on one) and the CA list used to check the provider's."""
    directory = os.path.join(SWITCH_DIR, "tls")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    agent = os.path.join(directory, "agent.pem")
    if not os.path.exists(agent):
        key, cert = agent + ".key", agent + ".crt"
        subprocess.run(["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-days", "3650", "-subj", "/CN=openbts", "-keyout", key, "-out", cert],
                       check=True, capture_output=True)
        with open(agent, "wb") as out:
            for part in (cert, key):
                with open(part, "rb") as f:
                    out.write(f.read())
                os.remove(part)
        os.chmod(agent, 0o600)
    with open(TLS_CA, "rb") as f:
        ca = f.read()
    with open(os.path.join(directory, "cafile.pem"), "wb") as out:
        out.write(ca)
    return directory


def write_switch_config():
    """A minimal FreeSWITCH setup. The phones' profile listens on the loopback
    interface only; the "trunk" profile exists only while an outside line is on."""
    os.makedirs(SWITCH_DIR, mode=0o700, exist_ok=True)
    os.chmod(SWITCH_DIR, 0o700)     # the configuration holds the provider password
    for option in ("conf", "log", "db", "run", "temp", "storage"):
        os.makedirs(os.path.join(SWITCH_DIR, option), exist_ok=True)
    line = outside.load(OUTSIDE_FILE)
    trunk_profile, trunk_context = "", ""
    numbers = subscribers()
    if line["enabled"] and outside.complete(line):
        trunk_profile = outside.profile_xml(line, outside.local_address(line["server"]),
                                            prepare_tls() if line["tls"] else "")
        trunk_context = outside.incoming_context(line, numbers, BTS_SIP)
    global trunk_wanted
    trunk_wanted = trunk_profile
    modules = "".join('<load module="mod_%s"/>' % m for m in (
        "console", "logfile", "event_socket", "sofia", "commands", "dptools", "dialplan_xml",
        "spandsp", "amr", "tone_stream", "hash") + (voicemail.MODULES if voicemail.available() else ()))
    mail = voicemail.available()
    # Started with -nc, FreeSWITCH prints nothing: keep a log of its own, small and rotated.
    logfile = os.path.join(SWITCH_DIR, "log", "freeswitch.log")
    text = """<?xml version="1.0"?>
<document type="freeswitch/xml">
  %s
  <section name="configuration">
    <configuration name="switch.conf"><settings>
      <param name="max-sessions" value="32"/>
      <param name="rtp-start-port" value="16384"/>
      <param name="rtp-end-port" value="16484"/>
    </settings></configuration>
    <configuration name="modules.conf"><modules>%s</modules></configuration>
    <configuration name="console.conf"><settings><param name="loglevel" value="info"/></settings></configuration>
    <configuration name="logfile.conf"><settings><param name="rotate-on-hup" value="true"/></settings>
      <profiles><profile name="default"><settings>
        <param name="logfile" value="%s"/><param name="rollover" value="5000000"/>
        <param name="maximum-rotate" value="3"/>
      </settings><mappings><map name="all" value="info,notice,warning,err,crit,alert"/></mappings></profile></profiles>
    </configuration>
    <configuration name="event_socket.conf"><settings>
      <param name="listen-ip" value="127.0.0.1"/>
      <param name="listen-port" value="%d"/>
      <param name="password" value="%s"/>
    </settings></configuration>
    <configuration name="sofia.conf"><profiles><profile name="openbts"><settings>
      <param name="context" value="openbts"/>
      <param name="dialplan" value="XML"/>
      <param name="sip-ip" value="127.0.0.1"/>
      <param name="sip-port" value="5060"/>
      <param name="rtp-ip" value="127.0.0.1"/>
      <param name="auth-calls" value="false"/>
      <param name="inbound-codec-prefs" value="GSM,AMR,PCMU"/>
      <param name="outbound-codec-prefs" value="GSM,AMR,PCMU"/>
    </settings></profile>%s</profiles></configuration>
    %s
  </section>
  <section name="dialplan">
    <context name="openbts">
%s
    </context>
%s
  </section>
  %s
  %s
</document>
""" % (voicemail.variables_xml() if mail else "", modules, logfile, SWITCH_CONTROL_PORT, esl_password(),
           trunk_profile, voicemail.profile_xml() if mail else "", switch_dialplan(numbers), trunk_context,
           voicemail.languages_xml() if mail else "", voicemail.directory_xml(numbers) if mail else "")
    if mail:
        voicemail.link_languages(os.path.join(SWITCH_DIR, "conf"))
    path = os.path.join(SWITCH_DIR, "conf", "freeswitch.xml")
    fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(path + ".new", path)


def switch_command(command, timeout=2):
    """One FreeSWITCH API command over its event socket. Returns the reply text,
    or None while the switch is not running, not yet listening, or too busy to answer."""
    try:
        with socket.create_connection(("127.0.0.1", SWITCH_CONTROL_PORT), timeout=timeout) as sock:
            stream = sock.makefile("rb")

            def reply():
                headers = {}
                while True:
                    line = stream.readline().decode(errors="replace").strip()
                    if not line:
                        break
                    name, _, value = line.partition(":")
                    headers[name] = value.strip()
                length = min(int(headers.get("Content-Length", "0")), 100000)
                return headers, stream.read(length).decode(errors="replace")

            reply()     # asks for the password
            sock.sendall(("auth %s\n\n" % esl_password()).encode())
            if not reply()[0].get("Reply-Text", "").startswith("+OK"):
                return None
            sock.sendall(("api %s\n\n" % command).encode())
            return reply()[1]
    except (OSError, ValueError):
        return None


def switch_running():
    return "freeswitch" in survey()[0]


def switch_apply(command):
    """A command that puts a saved change into effect. A FreeSWITCH that is not
    running reads its files when it starts, so that is fine. One that is running
    but does not answer (a busy Mac) must not be taken for one that is not."""
    reply = switch_command(command, timeout=30)
    if reply is None and switch_running():
        raise RuntimeError("Saved, but FreeSWITCH did not answer, so it is still using the old "
                           "settings. Try again in a moment, or restart the cell.")
    return reply


def reload_switch():
    """Tell a running FreeSWITCH to read the dialplan again."""
    if switch_running():
        switch_apply("reloadxml")


def trunk_up():
    return "BIND-URL" in (switch_command("sofia status profile trunk") or "")


def outside_state():
    """Registration of the outside line with the provider, or None when the
    switch is not running or the line is off."""
    if not outside.load(OUTSIDE_FILE)["enabled"]:
        return None
    return outside.registration_state(switch_command("sofia status gateway %s" % outside.GATEWAY))


apply_lock = threading.Lock()
trunk_wanted = ""       # the trunk profile the last written configuration holds
trunk_running = None    # the one the running trunk profile was started with, if known


def trunk_wait(up, seconds=60):
    """Start (or stop) the trunk profile and wait for it. Both take a few seconds,
    and FreeSWITCH drops a command sent meanwhile, so each is sent once and the
    caller never sends the next before this has returned."""
    switch_command("sofia profile trunk %s" % ("start" if up else "stop"), 10)
    deadline = time.time() + seconds
    while time.time() < deadline:
        if ("BIND-URL" in (switch_command("sofia status profile trunk", 10) or "")) == up:
            return
        time.sleep(0.3)
    raise RuntimeError("FreeSWITCH is slow to %s the outside line. Wait a moment, then press Save again."
                       % ("start" if up else "stop"))


def profile_part(xml):
    """The trunk profile without its gateway: what only a restart can change."""
    return re.sub(r"<gateways>.*?</gateways>", "", xml, flags=re.S)


def replace_gateway():
    """Put new provider details into a running trunk profile without stopping it,
    so a call in progress on another line of it, and the profile's port, are left
    alone: remove the gateway, then have the profile read it again."""
    switch_apply("sofia profile trunk killgw %s" % outside.GATEWAY)
    switch_apply("sofia profile trunk rescan")
    deadline = time.time() + 30
    while time.time() < deadline:
        if outside.registration_state(switch_command("sofia status gateway %s" % outside.GATEWAY, 10)):
            return
        time.sleep(0.3)
    raise RuntimeError("FreeSWITCH is slow to load the outside line. Wait a moment, then press Save again.")


def apply_outside():
    """After the provider settings changed: write them and, when FreeSWITCH is
    running, make the trunk read them. Only the gateway is replaced when only the
    provider details changed; the profile is stopped and started (ending an outside
    call in progress) only when its own settings did. A change that touches
    neither (who may call, other countries) is just a dialplan reload."""
    global trunk_running
    with apply_lock:
        write_switch_config()
        if not switch_running():
            trunk_running = None
            return      # it reads the file when it starts
        switch_apply("reloadxml")
        is_up = "BIND-URL" in (switch_apply("sofia status profile trunk") or "")
        if is_up and trunk_wanted and trunk_running is not None \
                and profile_part(trunk_wanted) == profile_part(trunk_running):
            if trunk_wanted != trunk_running:
                replace_gateway()
                trunk_running = trunk_wanted
            return
        if is_up:
            trunk_running = None
            trunk_wait(False)
        if trunk_wanted:
            trunk_wait(True)
            trunk_running = trunk_wanted


def change_outside(form):
    line = outside.validate(form, outside.load(OUTSIDE_FILE))
    outside.save(OUTSIDE_FILE, line)
    apply_outside()


def forget_outside():
    outside.save(OUTSIDE_FILE, outside.forget(outside.load(OUTSIDE_FILE)))
    apply_outside()


def outside_phone(number, flag):
    """Let one phone (by its cell number) call outside, or stop it."""
    if not isinstance(flag, bool) or not isinstance(number, str):
        raise RuntimeError("Invalid request.")
    line = outside.set_allowed(outside.load(OUTSIDE_FILE), number, flag, set(subscribers().values()))
    outside.save(OUTSIDE_FILE, line)
    write_switch_config()   # the dialplan only: the trunk keeps running
    reload_switch()


def set_cell_config(key, value):
    """A key in OpenBTS' config database. For use while OpenBTS is not running: it reads them as it starts."""
    try:
        db = sqlite3.connect("file:%s?mode=rw" % os.path.join(CONFIG_DIR, "OpenBTS.db"), uri=True, timeout=5)
        try:
            with db:
                if db.execute("update config set valuestring=? where keystring=?", (value, key)).rowcount == 0:
                    db.execute("insert into config (keystring, valuestring) values (?, ?)", (key, value))
        finally:
            db.close()
    except sqlite3.Error as e:
        raise RuntimeError("Could not set %s: %s" % (key, e))


def prepare_cell_extras():
    """Before OpenBTS starts: send USSD codes to the responder, and switch the broadcast channel on
    or off. Both are read only at start."""
    set_cell_config("SIP.Proxy.USSD", "%s:%d" % (ussd.HOST, ussd.PORT))
    os.makedirs(os.path.dirname(BROADCAST_DB), exist_ok=True)
    set_cell_config("Control.SMSCB.Table", BROADCAST_DB if load_broadcast()["enabled"] else "")
    data = data_status()
    if data["enabled"] and data["helper"]:
        # firewall level 2 keeps the phones off every private range, so off your home network
        for key, value in (("GPRS.Enable", "1"), ("GGSN.Firewall.Enable", "2"), ("GGSN.DNS", DATA_DNS)):
            set_cell_config(key, value)
    else:
        set_cell_config("GPRS.Enable", "0")


def load_broadcast():
    try:
        with open(BROADCAST_FILE, encoding="utf-8") as f:
            return {"enabled": json.load(f).get("enabled") is True}
    except (OSError, ValueError, AttributeError):
        return {"enabled": False}


def change_broadcast(form):
    """Switch the broadcast channel on or off. It takes one of the cell's signalling channels, so
    it is off unless asked for, and the cell must restart for it to change."""
    if not isinstance(form.get("enabled"), bool):
        raise RuntimeError("Invalid request.")
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(BROADCAST_FILE, "w", encoding="utf-8") as f:
        json.dump({"enabled": form["enabled"]}, f)


def helper_installed():
    """The openbts-net socket exists and is this user's: only then can the cell get a tunnel without root."""
    try:
        info = os.stat(NET_SOCKET)
    except OSError:
        return False
    return stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()


def data_status():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            enabled = json.load(f).get("enabled") is True
    except (OSError, ValueError, AttributeError):
        enabled = False
    return {"enabled": enabled, "helper": helper_installed()}


def change_data(form):
    """Mobile data on or off. It is read when the cell starts."""
    if not isinstance(form.get("enabled"), bool):
        raise RuntimeError("Invalid request.")
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump({"enabled": form["enabled"]}, f)


BROADCAST_TEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,:!?-]{0,179}")


def broadcast_active():
    """Whether the running OpenBTS has the broadcast channel (it was set when it started)."""
    reply = cli("config Control.SMSCB.Table")
    return bool(reply) and BROADCAST_DB in reply


def send_broadcast(text):
    """Show `text` on every phone that receives cell broadcast, replacing any earlier message."""
    if not isinstance(text, str) or not BROADCAST_TEXT.fullmatch(text.strip()):
        raise RuntimeError("The message may have letters, digits, spaces and . , : ! ? - only, up to 180 characters.")
    if "OpenBTS" not in survey()[0]:
        raise RuntimeError("Start the cell first.")
    if not broadcast_active():
        raise RuntimeError("Broadcast is off in the running cell. Switch it on, then stop and start the cell.")
    cli("cbs clear")
    code = int(time.time()) % 1000 + 1      # a new code makes phones show it again
    # Not more options than this: with -un and -id as well, OpenBTS' parser loses the text.
    reply = cli('cbs add -gs 1 -code %d "%s"' % (code, text.strip()))
    if not reply or "successfully" not in reply:
        raise RuntimeError("OpenBTS did not take the message: %s" % (reply or "no answer"))


def stop_broadcast():
    if cli("cbs clear") is None:
        raise RuntimeError("OpenBTS is not running.")


def broadcast_status(running):
    shown = {"enabled": load_broadcast()["enabled"], "active": False, "message": ""}
    if running:
        shown["active"] = broadcast_active()
        if shown["active"]:
            shown["message"] = (cli("cbs list") or "")[-400:]
    return shown


def point_smqueue_at_gateway():
    """smqueue gives the gateway every text whose number is not a phone on the cell. The
    gateway always listens, and refuses with a reason when the line is off, so this does not
    depend on the page's settings. smqueue reads these keys when it starts."""
    wanted = {"SIP.GlobalRelay.IP": sms_gateway.RELAY_HOST, "SIP.GlobalRelay.Port": str(sms_gateway.RELAY_PORT),
              "SIP.GlobalRelay.ContentType": "text/plain"}
    try:
        db = sqlite3.connect("file:%s?mode=rw" % SMQUEUE_DB, uri=True, timeout=5)
        try:
            with db:
                for key, value in wanted.items():
                    if db.execute("update config set valuestring=? where keystring=?", (value, key)).rowcount == 0:
                        db.execute("insert into config (keystring, valuestring) values (?, ?)", (key, value))
        finally:
            db.close()
    except sqlite3.Error as e:
        raise RuntimeError("Could not set up texts to other networks: %s" % e)


def change_sms(form):
    sms_gateway.save(SMS_FILE, sms_gateway.validate(form, sms_gateway.load(SMS_FILE)))


def forget_sms():
    sms_gateway.save(SMS_FILE, sms_gateway.forget(sms_gateway.load(SMS_FILE)))


def sms_phone(number, flag):
    """Let one phone (by its cell number) text other networks, or stop it."""
    if not isinstance(flag, bool) or not isinstance(number, str):
        raise RuntimeError("Invalid request.")
    sms_gateway.save(SMS_FILE, sms_gateway.set_allowed(sms_gateway.load(SMS_FILE), number, flag,
                                                       set(subscribers().values())))


switch_ready_pid = None


def switch_ready(pid):
    """Calls work only once the profile is up: seen 11 to 74 s after starting."""
    global switch_ready_pid
    if pid != switch_ready_pid:
        state = switch_command("sofia status profile openbts")
        if not state or "BIND-URL" not in state:
            return False
        switch_ready_pid = pid
    return True


def phone_identity(phone):
    try:
        rows = query(TMSI_DB, "select IMSI from TMSI_TABLE where TMSI = ?", (int(phone),))
    except (sqlite3.Error, TypeError, ValueError):
        rows = []
    if not rows or not re.fullmatch("[0-9]{14,15}", rows[0][0]):
        raise RuntimeError("That phone is no longer in the list.")
    return rows[0][0]


def change_subscriber(*args):
    before = subscribers()
    result = subprocess.run([os.path.join(HERE, "add-subscriber.sh")] + list(args),
                            env=dict(os.environ, SUBSCRIBER_DB=SUBSCRIBER_DB),
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Could not change the subscriber.")
    # A number never passes its outside-call permission on to the next phone that gets it.
    gone = {n for i, n in before.items() if i not in subscribers() or subscribers()[i] != n}
    line = outside.load(OUTSIDE_FILE)
    if gone & (set(line["allowed"]) | {line["ring"]}):
        line["allowed"] = [n for n in line["allowed"] if n not in gone]
        line["ring"] = "" if line["ring"] in gone else line["ring"]
        outside.save(OUTSIDE_FILE, line)
    text_line = sms_gateway.load(SMS_FILE)
    if gone & (set(text_line["allowed"]) | {text_line["deliver_to"]}):
        text_line["allowed"] = [n for n in text_line["allowed"] if n not in gone]
        text_line["deliver_to"] = "" if text_line["deliver_to"] in gone else text_line["deliver_to"]
        sms_gateway.save(SMS_FILE, text_line)
    write_switch_config()
    reload_switch()


def allow(phone, number):
    """Let a phone that tried the cell register, under a number."""
    # 4 digits keeps clear of the echo test and of smqueue's own short codes.
    if (not isinstance(number, str) or not re.fullmatch("[2-9][0-9]{3}", number)
            or number in ("2336", "2337", "2338")):
        raise RuntimeError("Choose a 4-digit number from 2000 to 9999, such as 2001.")
    imsi = phone_identity(phone)
    if any(n == number and i != imsi for i, n in subscribers().items()):
        raise RuntimeError("Another phone already has that number.")
    change_subscriber(imsi, number)


def phones(config):
    """Phones that have contacted the cell, in any run: OpenBTS does not move a
    phone's time forward when it tries again, so filtering by time would hide it.
    A phone from another network has its identity masked."""
    test_network = config.get("GSM.Identity.MCC", "001") + config.get("GSM.Identity.MNC", "01")
    try:
        db = sqlite3.connect("file:%s?mode=ro" % TMSI_DB, uri=True, timeout=1)
        try:
            rows = db.execute("select IMSI, ACCESSED, TMSI, IMEI from TMSI_TABLE "
                              "order by ACCESSED desc limit 20").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return []
    found, numbers = [], subscribers()
    for imsi, accessed, phone, imei in rows:
        number = numbers.get(imsi)
        foreign = not imsi.startswith(test_network)
        if foreign:
            imsi = imsi[:5] + "\u2026" + imsi[-4:]
        found.append({"id": phone, "imsi": imsi, "foreign": foreign, "number": number,
                      "imei": (imei or "")[-4:],
                      "last": time.strftime("%T", time.localtime(accessed))})
    return found


def read_log():
    """Stall counts for this run, whether the radio failed to power on, and the
    last lines of the OpenBTS log."""
    counts = {"rx": 0, "tx": 0}
    radio_off = False
    tail = []
    try:
        with open(log_path("OpenBTS"), errors="replace") as f:
            for line in f:
                if "=== OpenBTS started" in line:
                    radio_off = False
                if "POWERON failed with status" in line:
                    radio_off = True
                if "restarting stream" in line:
                    counts["rx"] += 1
                if "re-aligning transmitter" in line:
                    counts["tx"] += 1
                tail.append(line.rstrip()[:300])
                if len(tail) > 40:
                    tail.pop(0)
    except OSError:
        pass
    return counts, radio_off, tail


def status(cell):
    ours, foreign = survey()
    daemons = []
    for name in NAMES:
        p = ours.get(name)
        daemons.append({"name": name, "pid": p[0] if p else None, "up": p[2] if p else None,
                        "starting": bool(p and name == "freeswitch" and not switch_ready(p[0]))})
    running = "OpenBTS" in ours
    counts, radio_off, tail = read_log()
    info = {}
    if running:
        for command in ("uptime", "noise"):
            info[command] = cli(command)
    config = config_values()
    line = outside.load(OUTSIDE_FILE)
    ready = "freeswitch" in ours and switch_ready(ours["freeswitch"][0])
    return {
        "outside": dict(outside.public(line), state=outside_state() if ready else None,
                        numbers=sorted(set(subscribers().values()))),
        "broadcast": broadcast_status(running),
        "data": data_status(),
        "ussd": {"state": responder.error if responder and responder.error else "ok"},
        "voicemail": voicemail.available(),
        "sms": dict(sms_gateway.public(sms_gateway.load(SMS_FILE)),
                    **(gateway.status() if gateway else {"state": "not running", "sent_today": {}})),
        "radio": radio_connected(),
        "daemons": daemons,
        "running": bool(ours),
        "wanted": cell.wanted,
        "foreign": ["%s (pid %d)" % (os.path.basename(p[3]), p[0]) for p in foreign],
        "exits": len(cell.exits),
        "message": cell.message,
        "stalls": counts,
        "radio_off": running and radio_off,
        "config": config,
        "phones": phones(config),
        "cli": info,
        "log": tail,
    }


def cell_info():
    """What *101# says about the cell."""
    return {"name": config_values().get("GSM.Identity.ShortName", ""), "phones": len(subscribers())}


def serve():
    global gateway, responder
    cell = Cell()
    responder = ussd.Responder(subscribers, cell_info)
    if not responder.start():
        print(responder.error, flush=True)
    gateway = sms_gateway.Gateway(SMS_FILE, SMS_STATE, subscribers)
    if not gateway.start():
        print(gateway.listen_error, flush=True)
    token = secrets.token_urlsafe(24)
    hosts = {"127.0.0.1:%d" % PORT, "localhost:%d" % PORT}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, body, kind="application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.headers.get("Host") not in hosts:
                return self.reply(403, {"error": "bad host"})
            if self.path == "/":
                with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
                    return self.reply(200, f.read().replace("__TOKEN__", token), "text/html")
            if self.path == "/api/ping":
                return self.reply(200, {"app": "openbts-ui"})
            if self.path == "/api/status":
                return self.reply(200, status(cell))
            self.reply(404, {"error": "not found"})

        def do_POST(self):
            if (self.headers.get("Host") not in hosts
                    or not secrets.compare_digest(self.headers.get("X-Token", ""), token)):
                return self.reply(403, {"error": "Reload this page and try again."})
            try:
                length = min(int(self.headers.get("Content-Length", "0")), 1024)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/api/start":
                    cell.start()
                elif self.path == "/api/stop":
                    cell.stop()
                elif self.path == "/api/allow":
                    allow(body.get("phone"), body.get("number"))
                elif self.path == "/api/remove":
                    change_subscriber("--remove", phone_identity(body.get("phone")))
                elif self.path == "/api/name":
                    set_name(body.get("name"))
                elif self.path == "/api/outside":
                    change_outside(body)
                elif self.path == "/api/outside-forget":
                    forget_outside()
                elif self.path == "/api/outside-phone":
                    outside_phone(body.get("number"), body.get("allowed"))
                elif self.path == "/api/sms":
                    change_sms(body)
                elif self.path == "/api/sms-forget":
                    forget_sms()
                elif self.path == "/api/data":
                    change_data(body)
                elif self.path == "/api/broadcast":
                    change_broadcast(body)
                elif self.path == "/api/broadcast-send":
                    send_broadcast(body.get("text"))
                elif self.path == "/api/broadcast-stop":
                    stop_broadcast()
                elif self.path == "/api/sms-phone":
                    sms_phone(body.get("number"), body.get("allowed"))
                elif self.path == "/api/quit":
                    cell.stop()
                    threading.Thread(target=server.shutdown).start()
                else:
                    return self.reply(404, {"error": "not found"})
            except (RuntimeError, OSError, ValueError, subprocess.CalledProcessError) as e:
                return self.reply(409, {"error": str(e)})
            self.reply(200, {"ok": True})

    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)

    def terminate(*_):
        threading.Thread(target=server.shutdown).start()

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    threading.Thread(target=cell.watch, daemon=True).start()
    print("OpenBTS UI on %s (prefix %s)" % (URL, PREFIX), flush=True)
    try:
        server.serve_forever()
    finally:
        gateway.stop()
        responder.stop()
        if cell.wanted:
            cell.stop()


def server_up():
    try:
        with urllib.request.urlopen(URL + "api/ping", timeout=1) as r:
            return json.load(r).get("app") == "openbts-ui"
    except (OSError, ValueError):
        return False


def launch():
    if not server_up():
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "ui-server.log"), "ab") as log:
            # A new session, so the server outlives the app that launched it.
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "--serve"],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True)
        for _ in range(50):
            if server_up():
                break
            time.sleep(0.2)
        else:
            sys.exit("OpenBTS UI did not start; see %s/ui-server.log" % LOG_DIR)
    subprocess.run(["open", URL])


if __name__ == "__main__":
    if sys.argv[1:] == ["--serve"]:
        serve()
    elif sys.argv[1:] == ["--launch"]:
        launch()
    else:
        sys.exit(__doc__)
