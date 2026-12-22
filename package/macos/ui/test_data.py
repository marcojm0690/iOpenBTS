"""Tests of the Mobile data switch in the UI server: what it writes into the cell's config and when
it refuses to. No root, no radio, nothing touches the network.

    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest test_data
"""

import os
import shutil
import socket
import sqlite3
import tempfile
import unittest

WORK = tempfile.mkdtemp(prefix="openbts-data-test-")
os.environ["PREFIX"] = WORK
os.environ["OPENBTS_NET_SOCKET"] = os.path.join(WORK, "net.sock")

import openbts_ui as ui  # noqa: E402


def setUpModule():
    os.makedirs(ui.CONFIG_DIR)
    db = sqlite3.connect(os.path.join(ui.CONFIG_DIR, "OpenBTS.db"))
    db.execute("create table config (keystring text unique not null, valuestring text, static integer default 0, "
               "optional integer default 0, comments text default '')")
    for key, value in (("GPRS.Enable", "0"), ("GGSN.Firewall.Enable", "1"), ("GGSN.DNS", ""),
                       ("Control.SMSCB.Table", ""), ("SIP.Proxy.USSD", "")):
        db.execute("insert into config (keystring, valuestring) values (?, ?)", (key, value))
    db.commit()
    db.close()


def tearDownModule():
    shutil.rmtree(WORK, ignore_errors=True)


def value(key):
    db = sqlite3.connect(os.path.join(ui.CONFIG_DIR, "OpenBTS.db"))
    try:
        return db.execute("select valuestring from config where keystring = ?", (key,)).fetchone()[0]
    finally:
        db.close()


class MobileData(unittest.TestCase):
    def setUp(self):
        for path in (ui.NET_SOCKET, ui.DATA_FILE):
            if os.path.lexists(path):
                os.remove(path)
        self.listener = None

    def tearDown(self):
        if self.listener:
            self.listener.close()

    def helper(self):
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(ui.NET_SOCKET)

    def test_off_by_default_and_without_helper(self):
        self.assertEqual(ui.data_status(), {"enabled": False, "helper": False})

    def test_helper_means_a_socket_that_is_ours(self):
        self.helper()
        self.assertTrue(ui.data_status()["helper"])
        self.listener.close()
        os.remove(ui.NET_SOCKET)
        open(ui.NET_SOCKET, "w").close()            # a plain file with that name is not a helper
        self.assertFalse(ui.data_status()["helper"])

    def test_only_true_or_false_is_accepted(self):
        for bad in ({}, {"enabled": "yes"}, {"enabled": 1}, {"enabled": None}, {"enabled": ["x"]}):
            with self.assertRaises(RuntimeError):
                ui.change_data(bad)
        self.assertFalse(ui.data_status()["enabled"])

    def test_on_with_helper_sets_gprs_firewall_and_public_dns(self):
        self.helper()
        ui.change_data({"enabled": True})
        ui.prepare_cell_extras()
        self.assertEqual(value("GPRS.Enable"), "1")
        self.assertEqual(value("GGSN.Firewall.Enable"), "2")
        self.assertEqual(value("GGSN.DNS"), "1.1.1.1 8.8.8.8")

    def test_on_without_helper_leaves_gprs_off(self):
        ui.change_data({"enabled": True})
        ui.prepare_cell_extras()
        self.assertEqual(value("GPRS.Enable"), "0")        # the cell would fail to open its tunnel

    def test_off_turns_gprs_off_again(self):
        self.helper()
        ui.change_data({"enabled": True})
        ui.prepare_cell_extras()
        ui.change_data({"enabled": False})
        ui.prepare_cell_extras()
        self.assertEqual(value("GPRS.Enable"), "0")


if __name__ == "__main__":
    unittest.main()
