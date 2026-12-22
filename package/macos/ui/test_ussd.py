"""Tests of ussd.py and voicemail.py's generated XML. No FreeSWITCH, no radio.

    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest test_ussd
"""

import re
import socket
import unittest
import xml.dom.minidom

import ussd
import voicemail

NUMBERS = {"001010000000001": "2001", "001010000000002": "2002"}


def invite(imsi, code, call_id="abc@127.0.0.1", body=True):
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<ussd-data>\n <language>en</language>\n'
           ' <ussd-string>%s</ussd-string>\n</ussd-data>\n' % code)
    user = code.replace("#", "%23")
    text = ("INVITE sip:%s;phone-context=irrelevant.net;user=dialstring@127.0.0.1 SIP/2.0\r\n"
            "Via: SIP/2.0/UDP 127.0.0.1:5062;branch=z9hG4bKabc\r\n"
            "From: <sip:%s@127.0.0.1:5062>;tag=11\r\nTo: <sip:%s;phone-context=irrelevant.net;user=dialstring@127.0.0.1>\r\n"
            "Call-ID: %s\r\nCSeq: 1 INVITE\r\nContact: <sip:%s@127.0.0.1:5062>\r\n"
            % (user, imsi, user, call_id, imsi))
    if body:
        text += "Content-Type: application/vnd.3gpp.ussd+xml\r\nContent-Length: %d\r\n\r\n%s" % (len(xml.encode()), xml)
    else:
        text += "Content-Length: 0\r\n\r\n"
    return text.encode()


class ResponderCase(unittest.TestCase):
    def setUp(self):
        self.openbts = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.openbts.bind(("127.0.0.1", 0))
        self.openbts.settimeout(2)
        self.responder = ussd.Responder(lambda: dict(NUMBERS), lambda: {"name": "TestCell", "phones": 2},
                                        host="127.0.0.1", port=0)
        self.responder.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.responder.sock.bind(("127.0.0.1", 0))
        self.responder.port = self.responder.sock.getsockname()[1]
        self.responder.sock.settimeout(1)
        import threading
        threading.Thread(target=self.responder.serve, daemon=True).start()

    def tearDown(self):
        self.responder.stop()
        self.openbts.close()

    def ask(self, data):
        self.openbts.sendto(data, ("127.0.0.1", self.responder.port))
        trying = self.openbts.recvfrom(4000)[0].decode()
        bye = self.openbts.recvfrom(4000)[0].decode()
        return trying, bye

    def text_of(self, bye):
        return re.search(r"<ussd-string>(.*?)</ussd-string>", bye, re.S).group(1)

    def test_100_gives_the_phones_own_number(self):
        trying, bye = self.ask(invite("IMSI001010000000001", "*100#"))
        self.assertTrue(trying.startswith("SIP/2.0 100 Trying"))
        self.assertEqual(self.text_of(bye), "Your number is 2001.")
        other = self.ask(invite("IMSI001010000000002", "*100#", call_id="two@127.0.0.1"))[1]
        self.assertEqual(self.text_of(other), "Your number is 2002.")

    def test_101_describes_the_cell(self):
        text = self.text_of(self.ask(invite("IMSI001010000000001", "*101#"))[1])
        self.assertIn("TestCell", text)
        self.assertIn("2 phones", text)
        self.assertIn("700", text)

    def test_other_codes_and_other_phones(self):
        self.assertIn("Unknown code", self.text_of(self.ask(invite("IMSI001010000000001", "*999#"))[1]))
        self.assertIn("not allowed", self.text_of(self.ask(invite("IMSI001010000000009", "*100#", "x@y"))[1]))

    def test_the_answer_is_a_bye_in_the_same_dialog(self):
        trying, bye = self.ask(invite("IMSI001010000000001", "*100#", call_id="dialog@127.0.0.1"))
        head = bye.split("\r\n\r\n")[0]
        self.assertTrue(head.startswith("BYE sip:IMSI001010000000001@127.0.0.1:5062 SIP/2.0"), head.split("\r\n")[0])
        self.assertIn("Call-ID: dialog@127.0.0.1", head)
        self.assertIn("Content-Type: application/vnd.3gpp.ussd+xml", head)
        self.assertRegex(head, r"From: <sip:\*100[^>]*>;tag=[0-9a-f]+")      # the INVITE's To, tagged
        self.assertIn("To: <sip:IMSI001010000000001@127.0.0.1:5062>;tag=11", head)   # the INVITE's From
        self.assertIn(";tag=", trying.split("To:")[1].split("\r\n")[0])
        length = int(re.search(r"Content-Length: (\d+)", head).group(1))
        self.assertEqual(length, len(bye.split("\r\n\r\n", 1)[1].encode()))
        xml.dom.minidom.parseString(bye.split("\r\n\r\n", 1)[1])                   # well-formed

    def test_the_code_can_come_from_the_request_uri(self):
        text = self.text_of(self.ask(invite("IMSI001010000000001", "*100#", call_id="uri@x", body=False))[1])
        self.assertEqual(text, "Your number is 2001.")

    def test_an_invite_sent_again_is_answered_once(self):
        data = invite("IMSI001010000000001", "*100#", call_id="again@x")
        self.ask(data)
        self.openbts.sendto(data, ("127.0.0.1", self.responder.port))
        self.assertTrue(self.openbts.recvfrom(4000)[0].decode().startswith("SIP/2.0 100"))
        self.openbts.settimeout(0.5)
        with self.assertRaises(socket.timeout):
            self.openbts.recvfrom(4000)

    def test_what_a_phone_sends_is_only_looked_up(self):
        for code in ("*100#<script>", "$(id)", "*100#\"; touch /tmp/x #", "&amp;", "A" * 150):
            text = self.text_of(self.ask(invite("IMSI001010000000001", code, call_id="e%d@x" % hash(code)))[1])
            self.assertIn("Unknown code", text)

    def test_a_request_line_far_longer_than_any_code_is_ignored(self):
        self.openbts.sendto(invite("IMSI001010000000001", "A" * 1500, "long@x"), ("127.0.0.1", self.responder.port))
        self.assertIn("Your number", self.text_of(self.ask(invite("IMSI001010000000001", "*100#", "next@x"))[1]))

    def test_garbage_does_not_stop_it(self):
        self.openbts.sendto(b"\x00\xff nonsense", ("127.0.0.1", self.responder.port))
        self.openbts.sendto(b"OPTIONS sip:x SIP/2.0\r\nCall-ID: o\r\nCSeq: 1 OPTIONS\r\n\r\n", ("127.0.0.1", self.responder.port))
        self.assertTrue(self.openbts.recvfrom(4000)[0].startswith(b"SIP/2.0 405"))
        self.assertIn("Your number", self.text_of(self.ask(invite("IMSI001010000000001", "*100#", "after@x"))[1]))

    def test_text_is_clean_and_short(self):
        self.assertEqual(ussd.clean("caf\u00e9 \u2713"), "caf? ?")
        self.assertEqual(len(ussd.clean("x" * 500)), ussd.MAX_TEXT)


class VoicemailXml(unittest.TestCase):
    def test_generated_xml_is_well_formed(self):
        for piece in (voicemail.profile_xml(), voicemail.directory_xml(NUMBERS), voicemail.languages_xml(),
                      "<a>%s</a>" % voicemail.check_extensions(NUMBERS),
                      "<a>%s</a>" % voicemail.before_bridge(), "<a>%s</a>" % voicemail.after_failed_bridge("2001")):
            xml.dom.minidom.parseString(piece)

    def test_700_opens_the_callers_own_mailbox_only(self):
        extensions = voicemail.check_extensions(NUMBERS)
        for imsi, number in NUMBERS.items():
            block = re.search(r'<extension name="voicemail-%s">.*?</extension>' % imsi, extensions, re.S).group(0)
            self.assertEqual(re.findall(r'data="check default 127.0.0.1 (\d+)"', block), [number])
            self.assertIn("^IMSI%s$" % imsi, block)
            self.assertIn("^700$", block)
        # a caller that is not a phone on the cell matches none of the rules
        callers = re.findall(r'expression="\^(IMSI\d+)\$"', extensions)
        self.assertEqual(sorted(callers), sorted("IMSI" + i for i in NUMBERS))

    def test_unanswered_calls_continue_only_for_the_listed_reasons(self):
        text = voicemail.before_bridge()
        causes = re.search(r'continue_on_fail=([A-Z_,]+)', text).group(1).split(",")
        self.assertIn("NO_ANSWER", causes)
        self.assertIn("USER_BUSY", causes)
        self.assertNotIn("ORIGINATOR_CANCEL", causes)
        self.assertNotIn("NORMAL_CLEARING", causes)
        self.assertIn('call_timeout=%d' % voicemail.RING_SECONDS, text)

    def test_the_mailbox_name_cannot_carry_markup(self):
        directory = voicemail.directory_xml({"1": '2001"/><x a="'})
        xml.dom.minidom.parseString(directory)
        self.assertNotIn('"/><x', directory)


if __name__ == "__main__":
    unittest.main()
