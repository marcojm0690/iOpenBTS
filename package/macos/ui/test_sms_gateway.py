"""Tests of sms_gateway.py: a gateway on loopback ports, a fake HTTPS provider with a
self-signed certificate, and a fake smqueue. No radio, no internet, nothing installed.

    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest test_sms_gateway
"""

import base64
import email.utils
import json
import os
import shutil
import socket
import ssl
import stat
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import sms_gateway as sms

SID = "AC" + "0123456789abcdef" * 2
TOKEN = "s3cret-token-value"
OURS = "+50622223333"
NUMBERS = {"001010000000001": "2001", "001010000000002": "2002", "001010000000003": "2003"}


class FakeProvider:
    """Twilio-shaped: POST Messages.json sends, GET Messages.json?To= lists incoming texts."""

    def __init__(self, directory):
        self.sent, self.inbox, self.auth_failures, self.redirected = [], [], 0, 0
        self.mode = "ok"            # ok | bad_login | down | redirect
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, body, headers=()):
                data = json.dumps(body).encode()
                self.send_response(code)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def common(self):
                if owner.mode == "redirect":
                    owner.redirected += 1
                    self.reply(302, {}, [("Location", "https://127.0.0.1:1/elsewhere")])
                    return False
                if owner.mode == "down":
                    self.reply(503, {"message": "down"})
                    return False
                login = base64.b64encode(("%s:%s" % (SID, TOKEN)).encode()).decode()
                if owner.mode == "bad_login" or self.headers.get("Authorization") != "Basic " + login:
                    owner.auth_failures += 1
                    self.reply(401, {"message": "Authenticate", "code": 20003})
                    return False
                return True

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
                if self.common():
                    form = {k: v[0] for k, v in urllib.parse.parse_qs(body).items()}
                    owner.sent.append(form)
                    self.reply(201, {"sid": "SM%032x" % len(owner.sent), "status": "queued"})

            def do_GET(self):
                if self.common():
                    query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    mine = [m for m in owner.inbox if m["to"] == query.get("To", [""])[0]]
                    self.reply(200, {"messages": mine})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        key, cert = os.path.join(directory, "k.pem"), os.path.join(directory, "c.pem")
        subprocess.run(["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
                        "-out", cert, "-days", "1", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost"],
                       check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.cafile = cert
        self.base = "https://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def text_arrives(self, sid, sender, body, to=OURS, when=None):
        self.inbox.append({"sid": sid, "from": sender, "to": to, "body": body, "direction": "inbound",
                           "date_sent": email.utils.formatdate(when or time.time())})

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class GatewayCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="smstest")
        cls.provider = FakeProvider(cls.dir)

    @classmethod
    def tearDownClass(cls):
        cls.provider.close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        self.provider.sent.clear()
        self.provider.inbox.clear()
        self.provider.mode = "ok"
        self.provider.redirected = 0
        self.settings_path = os.path.join(self.dir, "sms.json")
        self.state_path = os.path.join(self.dir, "state.json")
        for path in (self.settings_path, self.state_path):
            if os.path.exists(path):
                os.remove(path)
        self.settings = dict(sms.DEFAULTS, enabled=True, account=SID, token=TOKEN, number=OURS,
                             allowed=["2001", "2002"], deliver_to="2001", limit=3)
        self.save()
        self.smqueue = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)    # the fake smqueue
        self.smqueue.bind(("127.0.0.1", 0))
        self.smqueue.settimeout(3)
        self.gateway = sms.Gateway(
            self.settings_path, self.state_path, lambda: dict(NUMBERS), host="127.0.0.1", port=0,
            smqueue=("127.0.0.1", self.smqueue.getsockname()[1]), poll=3600,
            adapter=lambda s: sms.Twilio(s, base=self.provider.base, cafile=self.provider.cafile))
        # let the system choose the gateway's port, then read it back
        self.gateway.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.gateway.sock.bind(("127.0.0.1", 0))
        self.gateway.port = self.gateway.sock.getsockname()[1]
        self.gateway.sock.settimeout(1)
        threading.Thread(target=self.gateway.serve, daemon=True).start()
        self.phone = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)       # stands in for smqueue sending out
        self.phone.bind(("127.0.0.1", 0))
        self.phone.settimeout(20)
        self.counter = 0

    def tearDown(self):
        self.gateway.stop()
        self.smqueue.close()
        self.phone.close()

    def save(self, **changes):
        self.settings.update(changes)
        sms.save(self.settings_path, self.settings)

    # smqueue's side of a text from a phone: returns (status code, status line)
    def text(self, from_user, to_user, body, call_id=None):
        self.counter += 1
        call_id = call_id or "c%d-%x@127.0.0.1" % (self.counter, id(self))
        message = ("MESSAGE sip:%s@127.0.0.1:%d SIP/2.0\r\nVia: SIP/2.0/UDP 127.0.0.1:%d;branch=z9hG4bKx%d\r\n"
                   "From: <sip:%s@127.0.0.1:5063>;tag=1\r\nTo: <sip:%s@127.0.0.1>\r\nCall-ID: %s\r\n"
                   "CSeq: 1 MESSAGE\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n\r\n%s"
                   % (to_user, self.gateway.port, self.phone.getsockname()[1], self.counter,
                      from_user, to_user, call_id, len(body.encode()), body)).encode()
        self.phone.sendto(message, ("127.0.0.1", self.gateway.port))
        while True:
            data, _ = self.phone.recvfrom(4000)
            line = data.decode().split("\r\n")[0]
            if not line.startswith("SIP/2.0 1"):
                return int(line.split()[1]), line

    # --------------------------------------------------------------- outgoing

    def test_ticked_phone_texts_a_national_number(self):
        code, _ = self.text("2001", "88881234", "Hola, ¿cómo estás? ñ 😀")
        self.assertEqual(code, 200)
        self.assertEqual(self.provider.sent, [{"To": "+50688881234", "From": OURS, "Body": "Hola, ¿cómo estás? ñ 😀"}])

    def test_plus_and_zero_zero_forms_of_the_home_country(self):
        for dialled in ("+50688881234", "0050688881234", "8888-1234"):
            self.assertEqual(self.text("2001", dialled, "x")[0], 200, dialled)
            self.gateway.state.release("2001")      # keep the daily limit out of this test
        self.assertEqual({m["To"] for m in self.provider.sent}, {"+50688881234"})

    def test_a_phone_that_was_not_ticked_is_refused(self):
        code, line = self.text("2003", "88881234", "x")
        self.assertEqual(code, 403, line)
        self.assertIn("may not", line)
        self.assertEqual(self.provider.sent, [])

    def test_a_number_that_is_no_phone_on_the_cell_is_refused(self):
        self.assertEqual(self.text("2004", "88881234", "x")[0], 403)
        self.assertEqual(self.text("IMSI001010000000009", "88881234", "x")[0], 403)
        self.assertEqual(self.provider.sent, [])

    def test_smqueue_may_name_the_sender_by_imsi(self):
        self.assertEqual(self.text("IMSI001010000000001", "88881234", "x")[0], 200)
        self.assertEqual(self.text("IMSI001010000000003", "88881234", "x")[0], 403)   # 2003 not ticked
        self.assertEqual(len(self.provider.sent), 1)

    def test_line_off_refuses_everyone(self):
        self.save(enabled=False)
        code, line = self.text("2001", "88881234", "x")
        self.assertEqual(code, 403, line)
        self.assertIn("off", line)
        self.assertEqual(self.provider.sent, [])

    def test_other_countries_only_when_allowed(self):
        self.assertEqual(self.text("2001", "+14155550123", "x")[0], 403)
        self.assertEqual(self.provider.sent, [])
        self.save(international=True)
        self.assertEqual(self.text("2001", "0014155550123", "x")[0], 200)
        self.assertEqual(self.provider.sent[0]["To"], "+14155550123")

    def test_numbers_that_must_never_be_texted(self):
        self.save(international=True, limit=200)
        for dialled in ("112", "911", "101", "600", "1234567", "88881234x", "+19005551234", "+19765551234",
                        "+5069005551", "+447012345678", "+8821234567", "0", "", "2001", "+0123456789", "$(id)"):
            code, line = self.text("2001", dialled, "x")
            self.assertIn(code, (403, 404), "%r: %s" % (dialled, line))
        self.assertEqual(self.provider.sent, [])

    def test_daily_limit_counts_only_what_went_out(self):
        for _ in range(3):
            self.assertEqual(self.text("2001", "88881234", "x")[0], 200)
        code, line = self.text("2001", "88881234", "x")
        self.assertEqual(code, 403, line)
        self.assertIn("limit", line)
        self.assertEqual(len(self.provider.sent), 3)
        self.assertEqual(self.text("2002", "88881234", "x")[0], 200)       # its own count
        self.assertEqual(self.gateway.state.sent_today(), {"2001": 3, "2002": 1})

    def test_failed_sends_do_not_use_up_the_limit(self):
        self.provider.mode = "down"
        for _ in range(5):
            self.assertEqual(self.text("2001", "88881234", "x")[0], 503)
        self.provider.mode = "bad_login"
        for _ in range(5):
            self.assertEqual(self.text("2001", "88881234", "x")[0], 403)
        self.provider.mode = "ok"
        self.assertEqual(self.text("2001", "88881234", "x")[0], 200)
        self.assertEqual(self.gateway.state.sent_today(), {"2001": 1})

    def test_a_request_repeated_by_smqueue_is_sent_once(self):
        first = self.text("2001", "88881234", "once", call_id="same@127.0.0.1")
        again = self.text("2001", "88881234", "once", call_id="same@127.0.0.1")
        self.assertEqual((first[0], again[0]), (200, 200))
        self.assertEqual(len(self.provider.sent), 1)

    def test_empty_and_long_texts(self):
        self.assertEqual(self.text("2001", "88881234", "   ")[0], 400)
        self.assertEqual(self.text("2001", "88881234", "a" * 481)[0], 413)
        self.assertEqual(self.text("2001", "88881234", "a" * 480)[0], 200)
        self.assertEqual(len(self.provider.sent), 1)

    def test_text_reaches_the_provider_as_text_only(self):
        marker = os.path.join(self.dir, "pwned")
        evil = "$(touch %s); `touch %s2`; \"; touch %s3 #" % (marker, marker, marker)
        self.assertEqual(self.text("2001", "88881234", evil)[0], 200)
        self.assertEqual(self.provider.sent[0]["Body"], evil)
        for suffix in ("", "2", "3"):
            self.assertFalse(os.path.exists(marker + suffix))

    def test_the_login_is_not_sent_on_a_redirect(self):
        self.provider.mode = "redirect"
        code, _ = self.text("2001", "88881234", "x")
        self.assertEqual(code, 403)
        self.assertEqual(self.provider.redirected, 1)       # asked once, never followed

    def test_provider_down_asks_smqueue_to_try_later(self):
        self.provider.mode = "down"
        self.assertEqual(self.text("2001", "88881234", "x")[0], 503)
        self.assertIn("503", self.gateway.status()["state"])

    def test_nothing_but_messages(self):
        self.phone.sendto(b"OPTIONS sip:x@127.0.0.1 SIP/2.0\r\nCall-ID: o\r\nCSeq: 1 OPTIONS\r\n\r\n",
                          ("127.0.0.1", self.gateway.port))
        self.assertTrue(self.phone.recvfrom(4000)[0].startswith(b"SIP/2.0 405"))
        self.phone.sendto(b"\x00\xff garbage", ("127.0.0.1", self.gateway.port))
        self.assertEqual(self.text("2001", "88881234", "still works")[0], 200)

    # --------------------------------------------------------------- incoming

    def poll(self, now=None):
        self.gateway.poll_once(now)

    def receive(self):
        data, addr = self.smqueue.recvfrom(4000)
        return data.decode(), addr

    def nothing_arrives(self):
        self.smqueue.settimeout(0.5)
        with self.assertRaises(socket.timeout):
            self.receive()

    def answer(self, message, code=200, reason="OK"):
        call = [l for l in message.split("\r\n") if l.lower().startswith("call-id:")][0].split(":", 1)[1].strip()
        self.smqueue.sendto(("SIP/2.0 %d %s\r\nCall-ID: %s\r\nCSeq: 1 MESSAGE\r\n\r\n" % (code, reason, call)).encode(),
                            ("127.0.0.1", self.gateway.port))
        time.sleep(0.3)

    def test_an_incoming_text_goes_to_the_chosen_phone_from_the_relay_port(self):
        self.poll(1000.0)                       # first look: the line is watched from now
        self.provider.text_arrives("SMa", "+50688881234", "Hola desde fuera ñ", when=1005.0)
        self.poll(1010.0)
        message, source = self.receive()
        self.assertTrue(message.startswith("MESSAGE sip:2001@127.0.0.1"), message[:60])
        self.assertIn("From: <sip:+50688881234@", message)
        self.assertIn("Content-Type: text/plain", message)
        self.assertTrue(message.endswith("Hola desde fuera ñ"))
        self.assertEqual(source[1], self.gateway.port)      # smqueue accepts a relay only from this port
        self.answer(message)
        self.poll(1020.0)                       # delivered once only
        self.nothing_arrives()

    def test_texts_from_before_the_line_was_watched_are_not_delivered(self):
        self.provider.text_arrives("SMold", "+50688881234", "old", when=500.0)
        self.poll(1000.0)
        self.nothing_arrives()
        self.assertTrue(self.gateway.state.seen("SMold"))

    def test_an_unanswered_text_is_offered_again_but_not_forever(self):
        self.poll(1000.0)
        self.provider.text_arrives("SMb", "+50688881234", "again", when=1005.0)
        now = 1010.0
        for _ in range(sms.INBOUND_TRIES):
            self.poll(now)
            self.receive()
            now += 61                           # smqueue never answered
        self.poll(now)
        self.nothing_arrives()

    def test_a_text_smqueue_cannot_deliver_is_dropped(self):
        self.poll(1000.0)
        self.provider.text_arrives("SMc", "+50688881234", "x", when=1005.0)
        self.poll(1010.0)
        message, _ = self.receive()
        self.answer(message, 404, "Not Found")
        self.poll(1100.0)
        self.nothing_arrives()

    def test_no_phone_chosen_or_unknown_phone_means_nothing_is_delivered(self):
        self.poll(1000.0)
        self.provider.text_arrives("SMd", "+50688881234", "x", when=1005.0)
        for chosen in ("", "2009"):
            self.save(deliver_to=chosen)
            self.poll(1010.0)
        self.nothing_arrives()

    def test_odd_senders_and_other_numbers_are_ignored(self):
        self.poll(1000.0)
        self.provider.text_arrives("SMe", "MyBank", "x", when=1005.0)
        self.provider.text_arrives("SMf", "+50688881234", "x", to="+50600000000", when=1005.0)
        self.poll(1010.0)
        self.nothing_arrives()

    def test_the_daily_inbound_cap(self):
        self.poll(1000.0)
        self.provider.text_arrives("SMg", "+50688881234", "x", when=1005.0)
        self.gateway.state.data["inbound"] = sms.MAX_INBOUND_PER_DAY
        self.gateway.state.data["day"] = time.strftime("%Y-%m-%d")
        self.poll(1010.0)
        self.nothing_arrives()

    def test_provider_down_while_polling_is_reported_not_fatal(self):
        self.provider.mode = "down"
        self.poll(1000.0)
        self.assertIn("503", self.gateway.status()["state"])
        self.provider.mode = "ok"
        self.poll(1010.0)
        self.assertEqual(self.gateway.status()["state"], "ok")

    def test_while_off_nothing_is_fetched_and_the_watch_restarts(self):
        self.poll(1000.0)
        self.save(enabled=False)
        self.poll(1010.0)
        self.assertEqual(self.gateway.state.data["since"], 0)
        self.provider.text_arrives("SMh", "+50688881234", "x", when=1500.0)     # arrives while off
        self.save(enabled=True)
        self.poll(2000.0)                       # what came meanwhile is not delivered
        self.nothing_arrives()

    # --------------------------------------------------------------- secrets

    def test_files_are_private_and_status_has_no_token(self):
        self.text("2001", "88881234", "x")
        for path in (self.settings_path, self.state_path):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, path)
        self.assertNotIn(TOKEN, json.dumps(sms.public(sms.load(self.settings_path))))
        self.assertNotIn(TOKEN, json.dumps(self.gateway.status()))
        with open(self.state_path) as f:
            self.assertNotIn(TOKEN, f.read())


class SettingsCase(unittest.TestCase):
    def test_destination(self):
        s = dict(sms.DEFAULTS)
        self.assertEqual(sms.destination("88881234", s), "+50688881234")
        self.assertEqual(sms.destination("+506 8888-1234", s), "+50688881234")
        for bad in ("12345678", "9999999", "999999999", "+1415555012", "abc", None):
            with self.assertRaises(sms.Refused, msg=repr(bad)):
                sms.destination(bad, s)
        with self.assertRaises(sms.Refused):
            sms.destination("+14155550123", s)
        self.assertEqual(sms.destination("+14155550123", dict(s, international=True)), "+14155550123")

    def test_validate(self):
        old = dict(sms.DEFAULTS)
        form = {"account": SID, "token": TOKEN, "number": OURS, "enabled": True, "limit": "5"}
        new = sms.validate(form, old)
        self.assertEqual((new["account"], new["token"], new["limit"], new["enabled"]), (SID, TOKEN, 5, True))
        again = sms.validate({"account": SID, "number": OURS, "token": ""}, new)
        self.assertEqual(again["token"], TOKEN)              # blank keeps the stored token
        for bad in ({"account": "nope"}, {"token": "short"}, {"token": "has space in it"},
                    {"number": "50622223333"}, {"number": "+0123456789"}, {"country": "0"},
                    {"enabled": "yes"}, {"limit": 0}, {"limit": 500}, {"limit": True},
                    {"deliver_to": "12"}, {"provider": "other"}, {"account": 5}):
            with self.assertRaises(sms.SettingsError, msg=repr(bad)):
                sms.validate(dict(form, **bad), old)
        with self.assertRaises(sms.SettingsError):
            sms.validate({"enabled": True}, old)             # incomplete

    def test_permissions_and_forget(self):
        known = {"2001", "2002"}
        s = sms.set_allowed(dict(sms.DEFAULTS), "2001", True, known)
        s = sms.set_allowed(s, "2002", True, known)
        self.assertEqual(s["allowed"], ["2001", "2002"])
        self.assertEqual(sms.set_allowed(s, "2001", False, known)["allowed"], ["2002"])
        with self.assertRaises(sms.SettingsError):
            sms.set_allowed(s, "2009", True, {"2001"})
        kept = sms.forget(dict(s, account=SID, token=TOKEN, number=OURS, enabled=True))
        self.assertEqual((kept["token"], kept["account"], kept["enabled"], kept["allowed"]),
                         ("", "", False, ["2001", "2002"]))

    def test_the_provider_address_must_be_https(self):
        with self.assertRaises(sms.ProviderError):
            sms.Twilio(dict(sms.DEFAULTS, account=SID, token=TOKEN, number=OURS), base="http://api.example.com")


if __name__ == "__main__":
    unittest.main()
