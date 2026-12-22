"""The real smqueue, the real gateway and the UI's own smqueue setup, in a scratch directory on
loopback ports, with a fake provider and a stand-in for OpenBTS. No radio, nothing installed,
~/openbts is never touched.

    python3 test_sms_e2e.py [WORKDIR]

Needs deps/smqueue/smqueue/smqueue to be built.
"""

import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ["PREFIX"] = tempfile.mkdtemp(prefix="smse2e-prefix")      # never the real one

import openbts_ui as ui                     # noqa: E402
import sms_gateway as sms                   # noqa: E402
from test_sms_gateway import FakeProvider, SID, TOKEN, OURS   # noqa: E402

SMQUEUE = os.path.join(HERE, "..", "..", "..", "deps", "smqueue", "smqueue", "smqueue")
BTS_PORT, SMQ_PORT, RELAY_PORT = 15062, 15063, 15065
PHONES = {"001010000000001": "2001", "001010000000002": "2002"}

failures = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else "  -- %s" % (detail,)))
    if not ok:
        failures.append(name)


def wait_for(predicate, seconds=40):
    end = time.time() + seconds
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.3)
    return False


class Bts:
    """Stands in for OpenBTS: takes the texts smqueue delivers to a phone and says 200 OK."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", BTS_PORT))
        self.sock.settimeout(1)
        self.got = []       # (to user, body)
        self.stop = False
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while not self.stop:
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            head, _, body = data.decode("utf-8", "replace").partition("\r\n\r\n")
            if not head.startswith("MESSAGE"):
                continue
            lines = {l.split(":", 1)[0].lower(): l.split(":", 1)[1].strip() for l in head.split("\r\n")[1:] if ":" in l}
            to = head.split()[1].split(":")[1].split("@")[0]
            self.got.append((to, body))
            reply = ["SIP/2.0 200 OK", "Via: " + lines.get("via", ""), "From: " + lines.get("from", ""),
                     "To: " + lines.get("to", "") + ";tag=1", "Call-ID: " + lines.get("call-id", ""),
                     "CSeq: " + lines.get("cseq", ""), "Content-Length: 0", "", ""]
            self.sock.sendto("\r\n".join(reply).encode(), addr)


def bcd(digits):
    digits += "F" * (len(digits) % 2)
    return bytes(int(digits[i + 1] + digits[i], 16) for i in range(0, len(digits), 2))


def gsm7(text):
    """GSM 7-bit packing for letters, digits, space and . , ! ? (they are the same as in ASCII)."""
    bits = 0
    for i, ch in enumerate(text):
        bits |= (ord(ch) & 0x7F) << (7 * i)
    return bits.to_bytes((7 * len(text) + 7) // 8, "little")


def phone_text(imsi, to, body, ucs2=False):
    """What OpenBTS sends smqueue when a phone texts: an RP-DATA with an SMS-SUBMIT, as hex."""
    digits = to.lstrip("+")
    if ucs2:
        data, dcs, length = body.encode("utf-16-be"), 0x08, len(body.encode("utf-16-be"))
    else:
        data, dcs, length = gsm7(body), 0x00, len(body)
    tpdu = bytes([0x01, 0x00, len(digits), 0x91 if to.startswith("+") else 0x81]) + bcd(digits) \
        + bytes([0x00, dcs, length]) + data
    hexbody = (bytes([0x00, 0x01, 0x00, 0x00, len(tpdu)]) + tpdu).hex()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(10)
    ident = "IMSI" + imsi
    message = ("MESSAGE sip:smsc@127.0.0.1 SIP/2.0\r\nVia: SIP/2.0/UDP 127.0.0.1:%d;branch=z9hG4bKe2e%x\r\n"
               "Max-Forwards: 2\r\nFrom: %s <sip:%s@127.0.0.1:%d>;tag=%x\r\nTo: sip:smsc@127.0.0.1\r\n"
               "Call-ID: %x@127.0.0.1\r\nCSeq: 1 MESSAGE\r\nContent-Type: application/vnd.3gpp.sms\r\n"
               "Content-Length: %d\r\n\r\n%s"
               % (sock.getsockname()[1], time.time_ns() % (1 << 24), ident, ident, BTS_PORT,
                  time.time_ns() % (1 << 20), time.time_ns(), len(hexbody), hexbody)).encode()
    sock.sendto(message, ("127.0.0.1", SMQ_PORT))
    try:
        return sock.recvfrom(4000)[0].decode().split("\r\n")[0]
    except socket.timeout:
        return "(no answer)"
    finally:
        sock.close()


def main():
    work = sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="smse2e")
    os.makedirs(work, exist_ok=True)
    if not os.access(SMQUEUE, os.X_OK):
        sys.exit("smqueue is not built: %s" % SMQUEUE)

    # the subscriber registry with two phones, in the layout sipauthserve leaves
    registry = os.path.join(work, "sqlite3.db")
    db = sqlite3.connect(registry)
    db.executescript(open(os.path.join(HERE, "testdata", "subscriber-schema.sql")).read())
    for imsi, number in PHONES.items():
        db.execute("insert into sip_buddies (username, name, callerid, host, allow, ipaddr, port) "
                   "values (?, ?, ?, 'dynamic', 'gsm', '127.0.0.1', ?)", ("IMSI" + imsi, "IMSI" + imsi, number, BTS_PORT))
        db.execute("insert into dialdata_table (dial, exten) values (?, ?)", ("IMSI" + imsi, number))
    db.commit()
    db.close()

    # smqueue's configuration, made the way setup-db.sh makes it, then the UI's own relay setup
    smq_db = os.path.join(work, "smqueue.db")
    if os.path.exists(smq_db):
        os.remove(smq_db)
    sql = subprocess.run([SMQUEUE, "--gensql"], cwd=work, env=dict(os.environ, SMQueueConfigFile=smq_db),
                         capture_output=True, text=True, check=True).stdout
    db = sqlite3.connect(smq_db)
    db.executescript(sql)
    for key, value in {"SIP.myPort": str(SMQ_PORT), "SIP.Default.BTSPort": str(BTS_PORT),
                       "SubscriberRegistry.db": registry, "savefile": os.path.join(work, "save"),
                       "CDRFile": os.path.join(work, "smq.cdr"), "Log.Level": "NOTICE"}.items():
        db.execute("update config set valuestring=? where keystring=?", (value, key))
    db.commit()
    db.close()
    sms.RELAY_PORT = RELAY_PORT
    ui.SMQUEUE_DB = smq_db
    ui.SUBSCRIBER_DB = registry
    ui.point_smqueue_at_gateway()
    db = sqlite3.connect(smq_db)
    relay = dict(db.execute("select keystring, valuestring from config where keystring like 'SIP.GlobalRelay.%'"))
    db.close()
    check("the UI points smqueue at the gateway", (relay["SIP.GlobalRelay.IP"], relay["SIP.GlobalRelay.Port"],
          relay["SIP.GlobalRelay.ContentType"]) == ("127.0.0.1", str(RELAY_PORT), "text/plain"), relay)

    provider = FakeProvider(work)
    settings_path, state_path = os.path.join(work, "sms.json"), os.path.join(work, "sms-state.json")
    for path in (state_path,):
        if os.path.exists(path):
            os.remove(path)
    settings = dict(sms.DEFAULTS, enabled=True, account=SID, token=TOKEN, number=OURS,
                    allowed=["2001"], deliver_to="2001", limit=5)
    sms.save(settings_path, settings)
    gateway = sms.Gateway(settings_path, state_path, ui.subscribers, host="127.0.0.1", port=RELAY_PORT,
                          smqueue=("127.0.0.1", SMQ_PORT), poll=3600,
                          adapter=lambda s: sms.Twilio(s, base=provider.base, cafile=provider.cafile))
    asked = []
    original = gateway.outgoing
    gateway.outgoing = lambda *a: (asked.append(a[:2]), original(*a))[1]
    check("the gateway listens", gateway.start(), gateway.listen_error)
    bts = Bts()
    smqueue = subprocess.Popen([SMQUEUE], cwd=work, env=dict(os.environ, SMQueueConfigFile=smq_db),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        time.sleep(3)
        check("smqueue is running", smqueue.poll() is None, smqueue.poll())

        print("--- out")
        answer = phone_text("001010000000001", "88881234", "Hola, ¿cómo estás? ñ", ucs2=True)
        check("smqueue accepts the text", " 202 " in answer or " 200 " in answer, answer)
        check("the provider gets it: +50688881234 from our number",
              wait_for(lambda: provider.sent) and provider.sent[0]["To"] == "+50688881234"
              and provider.sent[0]["From"] == OURS, provider.sent)
        check("accents survive the trip",
              provider.sent and provider.sent[0]["Body"] == "Hola, ¿cómo estás? ñ", provider.sent)
        time.sleep(3)
        check("no bounce came back to the phone", not bts.got, bts.got)

        print("--- refused")
        before = len(provider.sent)
        phone_text("001010000000002", "88881234", "I was not ticked")
        check("a phone that was not ticked gets the reason as a text",
              wait_for(lambda: any(to in ("2002", "IMSI001010000000002") and "may not" in body for to, body in bts.got)),
              bts.got)
        check("and nothing reached the provider", len(provider.sent) == before, provider.sent)

        before = len(provider.sent)
        phone_text("001010000000001", "+14155550123", "abroad")
        check("another country is refused with a reason text",
              wait_for(lambda: any("Other countries are off" in body for _, body in bts.got)), bts.got)
        check("and never reached the provider", len(provider.sent) == before)

        print("--- a local number still works")
        gateway_calls = len(provider.sent)
        phone_text("001010000000001", "2002", "to the other phone")
        # a phone-to-phone text stays in OpenBTS' own binary format (hex of an RP-DATA), not plain text
        check("a text to another phone on the cell is delivered there",
              wait_for(lambda: any(to == "IMSI001010000000002" and re.fullmatch("[0-9A-F]{20,}", body)
                                   for to, body in bts.got)), bts.got)
        check("and does not go through the gateway", len(provider.sent) == gateway_calls)

        print("--- in")
        gateway.poll_once()                                 # starts watching the line
        provider.text_arrives("SMin1", "+50688881234", "Respuesta desde fuera ñ ✓", when=time.time() + 1)
        time.sleep(2)
        gateway.poll_once(time.time() + 5)
        check("a text to our number reaches the chosen phone",
              wait_for(lambda: any(body == "Respuesta desde fuera ñ ✓" for _, body in bts.got)), bts.got)
        wait_for(lambda: gateway.state.seen("SMin1"), 15)
        check("and is marked as handed over once smqueue accepted it", gateway.state.seen("SMin1"))

        print("--- the gateway off")
        sms.save(settings_path, dict(settings, enabled=False))
        phone_text("001010000000001", "88881234", "after switching off")
        check("texts are refused with a reason while the gateway is off",
              wait_for(lambda: any("Texts to other networks are off" in body for _, body in bts.got)), bts.got)
    finally:
        smqueue.terminate()
        try:
            smqueue.wait(10)
        except subprocess.TimeoutExpired:
            smqueue.kill()
        bts.stop = True
        gateway.stop()
        provider.close()
        shutil.rmtree(os.environ["PREFIX"], ignore_errors=True)
    print("the gateway was asked (from, to):", asked)
    print("\n%d failed: %s" % (len(failures), "; ".join(failures)) if failures else "\nall passed")
    print("work directory:", work)
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
