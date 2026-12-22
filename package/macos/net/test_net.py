#!/usr/bin/env python3
"""Tests for the openbts-net helper that need no root: what it will ask the Mac to do (--plan),
and how it answers a caller on its socket (--listen) up to the point where only root can go on.

Nothing here changes the Mac: no interface, route, forwarding or pf rule. What root does with them
is checked by running install-net.sh and turning mobile data on (see PORTING.md)."""

import os
import shutil
import socket
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = tempfile.mkdtemp(prefix="openbts-net-test-")
BINARY = os.path.join(WORK, "openbts-net")


def setUpModule():
    subprocess.run(["clang", "-Wall", "-Wextra", "-Werror", "-O2", "-o", BINARY,
                    os.path.join(HERE, "openbts-net.c")], check=True)


def tearDownModule():
    shutil.rmtree(WORK, ignore_errors=True)


def plan(egress, utun):
    return subprocess.run([BINARY, "--plan", egress, utun], capture_output=True, text=True)


class Plan(unittest.TestCase):
    def test_rules_are_fixed(self):
        out = plan("en0", "utun7").stdout
        rules = out[out.index("nat on"):]
        self.assertIn("nat on en0 inet from 192.168.99.0/24 to any -> (en0)", rules)
        # nothing may be routed or let through for any other range
        for line in rules.splitlines():
            if line.startswith(("nat", "pass")):
                self.assertIn("192.168.99.0/24", line)
        self.assertEqual(rules.count("pass"), 1)

    def test_phones_cannot_reach_the_mac_or_its_networks(self):
        out = plan("en0", "utun7").stdout
        blocked = [l for l in out.splitlines() if l.startswith("block drop in quick on utun7 inet from 192.168.99.0/24")]
        text = " ".join(blocked)
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8", "192.0.2.0/24"):
            self.assertIn(net, text)
        self.assertIn("block drop in quick on utun7 inet from ! 192.168.99.0/24 to any", out)   # no spoofed sources
        # the blocks come before the pass, because the first match wins ("quick")
        self.assertLess(out.index("block drop in quick on utun7 inet from 192.168"), out.index("pass in quick"))

    def test_the_macs_own_addresses_are_blocked_too(self):
        out = plan("en0", "utun7").stdout
        mine = subprocess.run(["ifconfig"], capture_output=True, text=True).stdout
        for line in mine.splitlines():
            parts = line.split()
            if len(parts) > 1 and parts[0] == "inet":
                self.assertIn(parts[1], out)

    def test_undoes_everything(self):
        out = plan("en0", "utun7").stdout
        for step in ("pfctl -a com.apple/openbts -F all", "pfctl -X", "route -n delete -net 192.168.99.0/24",
                     "net.inet.ip.forwarding=<previous>"):
            self.assertIn(step, out)

    def test_hostile_interface_names_are_refused(self):
        for bad in ("en0; reboot", "en0 utun1", "../x", "", "a" * 40, "EN0", "en0\nnat", "$(id)", "en0}"):
            self.assertEqual(plan(bad, "utun7").returncode, 2, bad)
            self.assertEqual(plan("en0", bad).returncode, 2, bad)

    @unittest.skipUnless(shutil.which("pfctl"), "no pfctl")
    def test_pf_accepts_the_rules(self):
        out = plan("en0", "lo0").stdout
        path = os.path.join(WORK, "rules.pf")
        with open(path, "w") as f:
            f.write(out[out.index("nat on"):])
        done = subprocess.run(["pfctl", "-n", "-f", path], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


class Listener(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(WORK, "s%d.sock" % id(self))
        self.proc = subprocess.Popen([BINARY, "--listen", self.path], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        for _ in range(50):
            if os.path.exists(self.path):
                break
            time.sleep(0.1)

    def tearDown(self):
        self.proc.terminate()
        self.proc.wait(10)

    def ask(self, text, wait=15):
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(wait)
            s.connect(self.path)
            s.sendall(text)
            data, fds, _, _ = socket.recv_fds(s, 200, 1)
            for fd in fds:
                os.close(fd)
            return data.decode(), len(fds)

    def test_socket_is_private_to_its_owner(self):
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_anything_but_the_exact_request_is_refused(self):
        for text in (b"OPEN 10.0.0.0/8\n", b"OPEN 192.168.99.0/24", b"OPEN 192.168.99.0/24\nOPEN 10.0.0.0/8\n",
                     b"open 192.168.99.0/24\n", b"CLOSE\n", b"\x00\x01\x02", b"OPEN 192.168.99.0/24; reboot\n",
                     b"A" * 60):
            reply, fds = self.ask(text)
            self.assertEqual(reply, "ERR bad request\n", text)
            self.assertEqual(fds, 0)

    def test_it_stays_up_after_a_refusal(self):
        self.ask(b"nonsense\n")
        reply, _ = self.ask(b"nonsense\n")
        self.assertEqual(reply, "ERR bad request\n")
        self.assertIsNone(self.proc.poll())

    @unittest.skipIf(os.geteuid() == 0, "as root this would really open an interface")
    def test_without_root_it_says_so_and_gives_nothing(self):
        reply, fds = self.ask(b"OPEN 192.168.99.0/24\n")
        self.assertTrue(reply.startswith("ERR "), reply)
        self.assertEqual(fds, 0)
        self.assertIsNone(self.proc.poll())


if __name__ == "__main__":
    unittest.main()
