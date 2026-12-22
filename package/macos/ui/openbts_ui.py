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
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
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
    for imsi, number in numbers.items():
        xml.append("""      <extension name="to-%s">
        <condition field="destination_number" expression="^%s$">
          <action application="set" data="hangup_after_bridge=true"/>
          <action application="bridge" data="sofia/openbts/IMSI%s@%s"/>
        </condition>
      </extension>""" % (imsi, number, imsi, BTS_SIP))
    return "\n".join(xml)


def write_switch_config():
    """A minimal FreeSWITCH setup, on the loopback interface only."""
    for option in ("conf", "log", "db", "run", "temp", "storage"):
        os.makedirs(os.path.join(SWITCH_DIR, option), exist_ok=True)
    modules = "".join('<load module="mod_%s"/>' % m for m in (
        "console", "logfile", "event_socket", "sofia", "commands", "dptools", "dialplan_xml",
        "spandsp", "amr", "tone_stream"))
    text = """<?xml version="1.0"?>
<document type="freeswitch/xml">
  <section name="configuration">
    <configuration name="switch.conf"><settings>
      <param name="max-sessions" value="32"/>
      <param name="rtp-start-port" value="16384"/>
      <param name="rtp-end-port" value="16484"/>
    </settings></configuration>
    <configuration name="modules.conf"><modules>%s</modules></configuration>
    <configuration name="console.conf"><settings><param name="loglevel" value="info"/></settings></configuration>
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
    </settings></profile></profiles></configuration>
  </section>
  <section name="dialplan">
    <context name="openbts">
%s
    </context>
  </section>
</document>
""" % (modules, SWITCH_CONTROL_PORT, esl_password(), switch_dialplan(subscribers()))
    path = os.path.join(SWITCH_DIR, "conf", "freeswitch.xml")
    with open(path + ".new", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(path + ".new", path)


def switch_command(command):
    """One FreeSWITCH API command over its event socket. Returns the reply text,
    or None while the switch is not running or not yet listening."""
    try:
        with socket.create_connection(("127.0.0.1", SWITCH_CONTROL_PORT), timeout=2) as sock:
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


def reload_switch():
    """Tell a running FreeSWITCH to read the dialplan again. One that is not
    running reads the file when it starts."""
    switch_command("reloadxml")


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
    result = subprocess.run([os.path.join(HERE, "add-subscriber.sh")] + list(args),
                            env=dict(os.environ, SUBSCRIBER_DB=SUBSCRIBER_DB),
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Could not change the subscriber.")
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
    return {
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


def serve():
    cell = Cell()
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
                elif self.path == "/api/quit":
                    cell.stop()
                    threading.Thread(target=server.shutdown).start()
                else:
                    return self.reply(404, {"error": "not found"})
            except (RuntimeError, OSError, ValueError) as e:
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
