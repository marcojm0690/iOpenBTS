"""USSD codes typed on a phone, answered by the cell itself.

OpenBTS sends a phone's USSD string (what you dial, such as *100#) to SIP.Proxy.USSD as a SIP
INVITE whose body is a 3GPP "ussd-data" XML (3GPP TS 24.390), and takes the answer from the
body of a BYE the other side sends (what SipDialog::handleUssdBye reads). This responder listens
on 127.0.0.1:5066, answers 100 Trying, then BYE with the text. OpenBTS does not pass on anything
the phone types afterwards, so each code gets one answer, not a menu.

    *100#   your own number
    *101#   the cell: its name, how many phones, the codes that do something

Standard library only; the text a phone sends is only ever looked up in a table, never run.
"""

import random
import re
import socket
import threading
from xml.sax.saxutils import escape

from sms_gateway import _sip_split, sip_user

HOST, PORT = "127.0.0.1", 5066
MAX_TEXT = 160


def ussd_string(headers, body, start):
    """What the phone dialled: from the body's <ussd-string>, else from the request URI."""
    found = re.search(r"<ussd-string>(.*?)</ussd-string>", body, re.S)
    if found:
        return found.group(1).strip()
    uri = re.match(r"INVITE sip:([^@;\s]+)", start)
    return uri.group(1).replace("%23", "#").replace("%2A", "*") if uri else ""


def answer(code, imsi, numbers, info):
    """The text for one code; `numbers` is {IMSI digits: cell number}, `info()` a dict about the cell."""
    number = numbers.get(imsi[4:] if imsi.upper().startswith("IMSI") else imsi)
    if not number:
        return "This phone is not allowed on the cell."
    if code == "*100#":
        return "Your number is %s." % number
    if code == "*101#":
        details = info()
        return ("Cell %s. %d phone%s. Dial 600 for an echo test and 700 for your voicemail. "
                "*100# shows your number." % (details.get("name", ""), details.get("phones", 0),
                                              "" if details.get("phones", 0) == 1 else "s"))
    return "Unknown code. Try *100# or *101#."


def clean(text):
    """The answer as it goes to a phone: printable ASCII, one short page."""
    return "".join(c if 32 <= ord(c) < 127 else "?" for c in text)[:MAX_TEXT]


class Responder:
    def __init__(self, numbers, info, host=HOST, port=PORT):
        self.numbers, self.info, self.host, self.port = numbers, info, host, port
        self.sock = None
        self.error = ""
        self.stop_flag = threading.Event()
        self.seen = []      # Call-IDs answered, so an INVITE sent again is not answered twice

    def start(self):
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.bind((self.host, self.port))
            self.sock.settimeout(1)
        except OSError as e:
            self.error = "Port %d is taken (%s); USSD codes will not work." % (self.port, e.strerror)
            self.sock = None
            return False
        threading.Thread(target=self.serve, daemon=True).start()
        return True

    def stop(self):
        self.stop_flag.set()
        if self.sock:
            self.sock.close()

    def serve(self):
        while not self.stop_flag.is_set():
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                self.datagram(data, addr)
            except Exception:       # a bad packet must not end the responder
                pass

    def send(self, data, addr):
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
            return                  # OpenBTS' 200 to our BYE: nothing more to do
        if not start.startswith("INVITE "):
            if start.startswith(("ACK ", "CANCEL ")):
                return
            self.send(self.reply(headers, 405, "Method Not Allowed", ""), addr)
            return
        call = headers.get("call-id", [""])[0]
        tag = "%x" % random.randrange(1 << 32)
        to = headers.get("to", [""])[0]
        to_tagged = to if ";tag=" in to else to + ";tag=" + tag
        trying = self.reply(headers, 100, "Trying", to_tagged)
        self.send(trying, addr)
        if call in self.seen:
            return
        self.seen = (self.seen + [call])[-200:]
        code = ussd_string(headers, body, start)
        sender = sip_user(headers.get("from", [""])[0])
        text = clean(answer(code, sender, self.numbers(), self.info))
        self.send(self.bye(headers, to_tagged, text), addr)

    @staticmethod
    def reply(headers, code, reason, to):
        lines = ["SIP/2.0 %d %s" % (code, reason)]
        lines += ["Via: " + v for v in headers.get("via", [])]
        lines += ["From: " + headers.get("from", [""])[0], "To: " + (to or headers.get("to", [""])[0]),
                  "Call-ID: " + headers.get("call-id", [""])[0], "CSeq: " + headers.get("cseq", [""])[0],
                  "Content-Length: 0", "", ""]
        return "\r\n".join(lines).encode()

    def bye(self, headers, to_tagged, text):
        """The answer: a BYE in the dialog the INVITE started, carrying the text."""
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<ussd-data>\n <language>en</language>\n'
               ' <ussd-string>%s</ussd-string>\n</ussd-data>\n' % escape(text))
        contact = re.search(r"<?sip:([^>;\s]+)", headers.get("contact", [""])[0])
        uri = contact.group(1) if contact else re.search(r"sip:([^>;\s]+)", headers.get("from", [""])[0]).group(1)
        lines = ["BYE sip:%s SIP/2.0" % uri,
                 "Via: SIP/2.0/UDP %s:%d;branch=z9hG4bK%x" % (self.host, self.port, random.randrange(1 << 40)),
                 "Max-Forwards: 70", "From: " + to_tagged, "To: " + headers.get("from", [""])[0],
                 "Call-ID: " + headers.get("call-id", [""])[0], "CSeq: 1 BYE",
                 "Content-Type: application/vnd.3gpp.ussd+xml", "Content-Length: %d" % len(xml.encode()), "", xml]
        return "\r\n".join(lines).encode()
