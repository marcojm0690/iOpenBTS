"""Unit tests for outside.py:  python3 -m unittest test_outside   (from this directory)

The dialplan decisions are made by FreeSWITCH from the regular expressions that
outside.py writes. These tests read them back out of the XML and apply them to
dialled numbers, so a change to a rule that lets a call through fails here.
"""

import os
import re
import stat
import tempfile
import unittest
import xml.etree.ElementTree as ET

import outside

IMSI_A, IMSI_B, IMSI_C = "001010000000001", "001010000000002", "001010000000003"
NUMBERS = {IMSI_A: "2001", IMSI_B: "2002", IMSI_C: "2003"}


def settings(**changes):
    s = dict(outside.DEFAULTS, enabled=True, server="sip.example.com", user="u100", password="pw",
             number="+50622223333", ring="2001", allowed=["2001", "2002"])
    s.update(changes)
    return s


def route(xml_text, caller_imsi, dialled):
    """First extension of the generated dialplan that matches; returns (name, actions)."""
    root = ET.fromstring("<context>%s</context>" % xml_text)
    for ext in root.iter("extension"):
        matched, bridge, actions = True, None, []
        groups = ()
        for cond in ext.iter("condition"):
            field = cond.get("field")
            value = {"${sip_from_user}": "IMSI" + caller_imsi, "destination_number": dialled}[field]
            m = re.search(cond.get("expression"), value)
            if not m:
                matched = False
                break
            groups = m.groups()
            actions = [(a.get("application"), a.get("data")) for a in cond.iter("action")]
        if matched:
            # FreeSWITCH replaces $1 with the last condition's first capture group.
            actions = [(a, d.replace("$1", groups[0]) if groups else d) for a, d in actions]
            return ext.get("name"), actions
    return None, []


def bridged(xml_text, caller_imsi, dialled):
    """The bridge target without its {variables} prefix, and the extension's name."""
    name, actions = route(xml_text, caller_imsi, dialled)
    data = next((d for a, d in actions if a == "bridge"), None)
    return (re.sub(r"^\{[^}]*\}", "", data) if data else None), name


def bridge_data(xml_text, caller_imsi, dialled):
    return next((d for a, d in route(xml_text, caller_imsi, dialled)[1] if a == "bridge"), None)


class Dialplan(unittest.TestCase):
    def setUp(self):
        self.plan = outside.outgoing_extensions(settings(), NUMBERS)

    def test_national_and_plus_numbers_go_to_the_trunk(self):
        for dialled in ("88881234", "+50688881234", "0050688881234"):
            self.assertEqual(bridged(self.plan, IMSI_A, dialled)[0],
                             "sofia/gateway/outside/+50688881234", dialled)

    def test_number_format_without_plus(self):
        plan = outside.outgoing_extensions(settings(plus=False), NUMBERS)
        self.assertEqual(bridged(plan, IMSI_A, "88881234")[0], "sofia/gateway/outside/50688881234")

    def test_a_phone_that_was_not_ticked_is_refused(self):
        for dialled in ("88881234", "+50688881234"):
            bridge, name = bridged(self.plan, IMSI_C, dialled)
            self.assertIsNone(bridge)
            self.assertEqual(name, "outside-refused")

    def test_international_is_off_by_default(self):
        bridge, name = bridged(self.plan, IMSI_A, "+14155550123")
        self.assertIsNone(bridge)
        self.assertEqual(name, "outside-refused-abroad")

    def test_international_when_enabled(self):
        plan = outside.outgoing_extensions(settings(international=True), NUMBERS)
        self.assertEqual(bridged(plan, IMSI_A, "+14155550123")[0], "sofia/gateway/outside/+14155550123")
        self.assertEqual(bridged(plan, IMSI_A, "0044207946000")[0], "sofia/gateway/outside/+44207946000")
        self.assertIsNone(bridged(plan, IMSI_C, "+14155550123")[0])      # not ticked

    def test_premium_is_blocked_even_for_ticked_phones_with_international_on(self):
        plan = outside.outgoing_extensions(settings(international=True), NUMBERS)
        for dialled in ("+19005551234", "+19765551234", "+506900123456", "0044909123456",
                        "+447012345678", "+8821234567", "+97912345678"):
            bridge, name = bridged(plan, IMSI_A, dialled)
            self.assertIsNone(bridge, dialled)
            self.assertEqual(name, "outside-premium", dialled)

    def test_short_and_local_numbers_never_reach_the_trunk(self):
        for dialled in ("911", "112", "999", "600", "2002", "411", "101", "1000", "7", "9999999",
                        "12345678", "98881234", "08881234", "88881234x", "+506", "+5068888123"):
            self.assertIsNone(bridged(self.plan, IMSI_A, dialled)[0], dialled)

    def test_caller_id_is_the_providers_number(self):
        _, actions = route(self.plan, IMSI_A, "88881234")
        sets = dict(d.split("=", 1) for a, d in actions if a == "set" and "=" in d)
        self.assertEqual(sets["effective_caller_id_number"], "+50622223333")
        self.assertEqual(sets["origination_caller_id_number"], "+50622223333")

    def test_one_call_at_a_time_and_a_time_limit(self):
        _, actions = route(self.plan, IMSI_A, "88881234")
        self.assertIn(("limit", "hash outside trunk 1 !USER_BUSY"), actions)
        self.assertIn(("sched_hangup", "+%d ALLOTTED_TIMEOUT" % outside.MAX_CALL_SECONDS), actions)

    def test_nothing_is_generated_when_the_line_is_off_or_incomplete(self):
        self.assertEqual(outside.outgoing_extensions(settings(enabled=False), NUMBERS), "")
        self.assertEqual(outside.outgoing_extensions(settings(password=""), NUMBERS), "")

    def test_the_trunk_gets_g711_not_the_phones_codec(self):
        data = bridge_data(self.plan, IMSI_A, "88881234")
        self.assertTrue(data.startswith("{absolute_codec_string='PCMU,PCMA'}sofia/gateway/outside/"), data)

    def test_nobody_ticked_means_nothing_routes(self):
        plan = outside.outgoing_extensions(settings(allowed=[]), NUMBERS)
        self.assertIsNone(bridged(plan, IMSI_A, "88881234")[0])


class Incoming(unittest.TestCase):
    def setUp(self):
        self.plan = outside.incoming_context(settings(), NUMBERS, "127.0.0.1:5062")
        self.inner = re.search(r"<context[^>]*>(.*)</context>", self.plan, re.S).group(1)

    def ring(self, dialled):
        return bridged(self.inner, IMSI_A, dialled)    # the caller field is unused here

    def test_the_providers_number_rings_the_chosen_phone(self):
        for dialled in ("+50622223333", "50622223333", "0050622223333", "22223333", "u100"):
            self.assertEqual(self.ring(dialled)[0], "sofia/openbts/IMSI%s@127.0.0.1:5062" % IMSI_A, dialled)

    def test_other_numbers_are_refused(self):
        for dialled in ("+50688881234", "2002", "600", "88881234", "u1000", "xu100", "+50622223334"):
            bridge, name = self.ring(dialled)
            self.assertIsNone(bridge, dialled)
            self.assertEqual(name, "everything-else")

    def test_the_phone_gets_gsm_or_amr_not_g711(self):
        data = bridge_data(self.inner, IMSI_A, "+50622223333")
        self.assertTrue(data.startswith("{absolute_codec_string='GSM,AMR'}sofia/openbts/"), data)

    def test_nothing_in_the_inbound_context_reaches_the_gateway(self):
        self.assertNotIn("gateway", self.plan)
        self.assertNotIn("sofia/gateway", self.plan)

    def test_no_chosen_phone_means_every_call_is_refused(self):
        plan = outside.incoming_context(settings(ring=""), NUMBERS, "127.0.0.1:5062")
        self.assertNotIn("bridge", plan)

    def test_inbound_calls_are_limited_too(self):
        self.assertIn("hash outside trunk 1", self.plan)
        self.assertIn("ALLOTTED_TIMEOUT", self.plan)


class Profile(unittest.TestCase):
    def test_gateway_registers_and_does_not_accept_registrations(self):
        xml = outside.profile_xml(settings(), "192.0.2.10", "/tls")
        root = ET.fromstring(xml)
        gw = {p.get("name"): p.get("value") for p in root.find("gateways/gateway")}
        opt = {p.get("name"): p.get("value") for p in root.find("settings")}
        self.assertEqual(gw["register"], "true")
        self.assertEqual(gw["register-transport"], "udp")
        self.assertEqual(gw["proxy"], "sip.example.com")
        self.assertEqual(opt["disable-register"], "true")
        self.assertEqual(opt["context"], "trunk")
        self.assertNotIn("tls", opt)

    def test_tls(self):
        xml = outside.profile_xml(settings(tls=True), "192.0.2.10", "/tls")
        root = ET.fromstring(xml)
        gw = {p.get("name"): p.get("value") for p in root.find("gateways/gateway")}
        opt = {p.get("name"): p.get("value") for p in root.find("settings")}
        self.assertEqual(gw["register-transport"], "tls")
        self.assertEqual(gw["proxy"], "sip.example.com:5061")
        self.assertEqual(opt["tls-verify-policy"], "out")

    def test_values_are_escaped(self):
        xml = outside.profile_xml(settings(password='a"b<c>&d\'e'), "192.0.2.10", "/tls")
        root = ET.fromstring(xml)       # parses: nothing broke out of the attribute
        gw = {p.get("name"): p.get("value") for p in root.find("gateways/gateway")}
        self.assertEqual(gw["password"], 'a"b<c>&d\'e')


class Validation(unittest.TestCase):
    def check(self, **form):
        return outside.validate(form, dict(outside.DEFAULTS))

    def test_good_form(self):
        s = self.check(server="sip.example.com:5060", user="u100", password="pw", number="+50622223333",
                       enabled=True, tls=True)
        self.assertTrue(s["enabled"] and s["tls"])

    def test_bad_values(self):
        bad = [dict(server="a b"), dict(server="x;y"), dict(server="host:99999"), dict(server="-host"),
               dict(user="a b"), dict(user="x" * 65), dict(password="pa$$"), dict(password="a\nb"),
               dict(password="x" * 129), dict(password="caf\u00e9"), dict(number="50622223333x"),
               dict(number="12"), dict(country="0"), dict(country="5061"), dict(ring="12"), dict(ring="1000"),
               dict(tls="yes"), dict(server=5)]
        for form in bad:
            with self.assertRaises(outside.SettingsError, msg=str(form)):
                self.check(**form)

    def test_cannot_enable_an_incomplete_line(self):
        with self.assertRaises(outside.SettingsError):
            self.check(enabled=True, server="sip.example.com")

    def test_blank_password_keeps_the_stored_one(self):
        old = settings()
        new = outside.validate({"server": "sip.example.com", "user": "u100", "password": "",
                                "number": "+50622223333"}, old)
        self.assertEqual(new["password"], "pw")

    def test_permissions(self):
        s = outside.set_allowed(settings(allowed=[]), "2002", True, ["2001", "2002"])
        self.assertEqual(s["allowed"], ["2002"])
        s = outside.set_allowed(s, "2002", False, ["2001", "2002"])
        self.assertEqual(s["allowed"], [])
        with self.assertRaises(outside.SettingsError):
            outside.set_allowed(s, "2009", True, ["2001", "2002"])

    def test_forget_keeps_only_permissions(self):
        s = outside.forget(settings())
        self.assertFalse(s["enabled"] or s["password"] or s["server"])
        self.assertEqual(s["allowed"], ["2001", "2002"])


class Storage(unittest.TestCase):
    def test_file_is_private_and_password_is_not_public(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "etc", "outside.json")
            outside.save(path, settings())
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(outside.load(path)["password"], "pw")
        shown = outside.public(settings())
        self.assertNotIn("password", shown)
        self.assertNotIn("pw", str(shown))
        self.assertTrue(shown["has_password"])

    def test_a_damaged_file_gives_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "outside.json")
            with open(path, "w") as f:
                f.write("{not json")
            self.assertEqual(outside.load(path), outside.DEFAULTS)

    def test_registration_state(self):
        text = "Name    \toutside\nProfile \ttrunk\nState   \tREGED\nStatus  \tUP\n"
        self.assertEqual(outside.registration_state(text), "REGED")
        self.assertIsNone(outside.registration_state("Invalid Gateway!"))


if __name__ == "__main__":
    unittest.main()
