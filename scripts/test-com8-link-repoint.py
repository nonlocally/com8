#!/usr/bin/env python3
"""A link never re-points to another device without confirmation.

Links are filed under device names. Two devices can end up with one name (cloned machines share the identifier the
neutral name is derived from; two people can pick the same COM8_SELF), and a link pointed at the second device would
carry the first one's mail and keep its seat-control grant. So an existing link refuses a different address, socket
or key unless the caller confirms it with --repoint, and a confirmed re-point drops the seat grant unless it grants it
again. A link with no transport yet is filled in, and a fleet link whose pinned key matches is the same peer at a new
address.

A real isolated daemon with its own HOME, state, sessions and socket folder. A stand-in ssh that refuses everything is
first on PATH, so no link ever dials. COM8_KERNEL_DIR (test-only) points the suite at another copy of lib/.
"""
import base64
import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
LIB = Path(os.environ.get("COM8_KERNEL_DIR") or ROOT / "lib")
KERNEL = str(LIB / "com8.py")


class LinkRepointTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="com8-link-", dir="/tmp"))
        self.state = self.temp / "state"
        for sub in ("home", "sessions", "socks", "bin"):
            (self.temp / sub).mkdir()
        ssh = self.temp / "bin" / "ssh"
        ssh.write_text("#!/bin/sh\necho 'ssh is a stand-in in this test' >&2\nexit 255\n")
        ssh.chmod(0o755)
        self.env = dict(os.environ, HOME=str(self.temp / "home"), COMM_STATE=str(self.state),
                        COM8_SOCK_DIR=str(self.temp / "socks"), COM8_SESSIONS_DIR=str(self.temp / "sessions"),
                        CLAUDE_CONFIG_DIR=str(self.temp / "claude"), COMMUNICATE_DATA=str(self.temp / "data"),
                        COM8_SELF="linkhost", COM8_TICK="1", COM8_TMUX_SOCKET="com8-link-" + self.temp.name,
                        PATH=str(self.temp / "bin") + os.pathsep + os.environ.get("PATH", ""),
                        PYTHONDONTWRITEBYTECODE="1")
        for key in ("CLAUDE_CODE_MESSAGING_SOCKET", "XDG_RUNTIME_DIR", "XDG_STATE_HOME", "COM8_SOCK"):
            self.env.pop(key, None)
        self.daemon = None
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.addCleanup(self.stop)
        self.start()

    def call(self, *args, cwd=None):
        return subprocess.run([sys.executable, "-B", KERNEL, "call"] + list(args), env=self.env,
                              capture_output=True, text=True, timeout=30, cwd=cwd)

    def start(self):
        (self.state / "com8").mkdir(parents=True, exist_ok=True)
        log = open(self.state / "com8" / "test-daemon.log", "a")
        self.daemon = subprocess.Popen([sys.executable, "-B", KERNEL, "daemon"], env=self.env,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd="/")
        log.close()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.call("status", "--json").returncode == 0:
                return
            self.assertIsNone(self.daemon.poll(), "daemon exited")
            time.sleep(0.1)
        self.fail("daemon did not answer")

    def stop(self):
        """Stop this fixture's own daemon, by the process this test started."""
        if self.daemon is None:
            return
        self.call("stop")
        try:
            self.daemon.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.daemon.send_signal(signal.SIGKILL)
            self.daemon.wait(timeout=5)
        self.daemon = None

    def link(self, device):
        return json.loads((self.state / "com8" / "links.json").read_text()).get(device)

    def test_a_device_link_refuses_another_address_without_confirmation(self):
        r = self.call("link", "studio", "--addr", "you@host-a.invalid", "--allow-seats")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.link("studio")["allow_seats"])
        # A second device that calls itself "studio": refused, and nothing about the link changes.
        r = self.call("link", "studio", "--addr", "you@host-b.invalid")
        self.assertNotEqual(r.returncode, 0, "the link re-pointed silently: " + r.stdout)
        self.assertIn("--repoint", r.stderr + r.stdout)
        self.assertEqual(self.link("studio")["addr"], "you@host-a.invalid")
        self.assertTrue(self.link("studio")["allow_seats"])
        # The same address again is no re-point, and a change in place keeps the address.
        self.assertEqual(self.call("link", "studio", "--addr", "you@host-a.invalid").returncode, 0)
        self.assertEqual(self.call("link", "studio", "--revoke-seats").returncode, 0)
        self.assertEqual(self.link("studio")["addr"], "you@host-a.invalid", "an in-place change erased the address")
        self.assertEqual(self.call("link", "studio", "--allow-seats").returncode, 0)
        # Confirmed: it moves, and the seat grant does not follow it.
        r = self.call("link", "studio", "--addr", "you@host-b.invalid", "--repoint")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.link("studio")["addr"], "you@host-b.invalid")
        self.assertFalse(self.link("studio")["allow_seats"], "the seat grant followed a re-point")
        # Confirmed and granted again in the same request.
        r = self.call("link", "studio", "--addr", "you@host-c.invalid", "--repoint", "--allow-seats")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.link("studio")["allow_seats"])
        # From an address to a socket is a re-point too.
        r = self.call("link", "studio", "--sock", str(self.temp / "elsewhere.sock"))
        self.assertNotEqual(r.returncode, 0)

    def test_a_link_without_a_transport_is_filled_in(self):
        self.assertEqual(self.call("link", "phone").returncode, 0)
        r = self.call("link", "phone", "--addr", "you@phone.invalid")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.link("phone")["addr"], "you@phone.invalid")

    def test_a_fleet_link_moves_only_when_confirmed_and_never_changes_key(self):
        base = ["--fleet", "--remote-in", "/remote/in/linkhost.sock"]
        r = self.call("link", "alice", "--addr", "alice@a.invalid", "--key-fp", "SHA256:aaaa",
                      "--allow-seats", *base)
        self.assertEqual(r.returncode, 0, r.stderr)
        # The same key at another address is still a move: a public key proves nothing about an address.
        r = self.call("link", "alice", "--addr", "alice@b.invalid", "--key-fp", "SHA256:aaaa", *base)
        self.assertNotEqual(r.returncode, 0, "the fleet link moved without confirmation")
        self.assertIn("--repoint", r.stdout + r.stderr)
        self.assertEqual(self.link("alice")["addr"], "alice@a.invalid")
        r = self.call("link", "alice", "--addr", "alice@b.invalid", "--key-fp", "SHA256:aaaa", "--repoint", *base)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.link("alice")["addr"], "alice@b.invalid")
        self.assertFalse(self.link("alice")["allow_seats"], "the seat grant followed a move")
        # Another key is refused even when confirmed: the fleet's grants are pinned to the old key.
        self.assertEqual(self.call("grant", "alice", "worker").returncode, 0)
        for extra in ([], ["--repoint"]):
            r = self.call("link", "alice", "--addr", "alice@b.invalid", "--key-fp", "SHA256:bbbb", *extra, *base)
            self.assertNotEqual(r.returncode, 0, "the link took another key: %s" % extra)
            self.assertIn("federate revoke", r.stdout + r.stderr)
            self.assertEqual(self.link("alice")["key_fp"], "SHA256:aaaa")
            self.assertEqual(self.pin("alice"), "SHA256:aaaa")
        # The documented re-key: revoke (removes the link and the old pin), link again, grant again.
        r = self.call("federate", "revoke", "alice")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(self.link("alice"))
        r = self.call("link", "alice", "--addr", "alice@b.invalid", "--key-fp", "SHA256:bbbb", *base)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.call("grant", "alice", "worker").returncode, 0)
        self.assertEqual(self.pin("alice"), "SHA256:bbbb")

    def test_an_unsigned_card_with_the_peers_real_key_cannot_move_its_link(self):
        keys = self.temp / "keys"
        keys.mkdir()
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-q", "-f", str(keys / "alice"),
                        "-C", "alice"], check=True, capture_output=True, timeout=30)
        pub = (keys / "alice.pub").read_text().strip()

        def card(addr):
            raw = {"v": 1, "kind": "com8-card", "fleet": "alice", "user": "alice", "device": "alice-dev",
                   "addr": addr, "pubkey": pub, "inbound_dir": "/remote/in"}
            return base64.b64encode(json.dumps(raw).encode()).decode()

        # A v1 card is unsigned: accept takes one only with --allow-unsigned.
        accept = ["federate", "accept", "alice", "--yes", "--no-authkey", "--allow-unsigned", "--card"]
        r = self.call(*accept, card("alice@a.invalid"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.call("link", "alice", "--allow-seats").returncode, 0)
        genuine = self.link("alice")
        self.assertTrue(genuine["allow_seats"])
        # A forged card: the same public key (it is public), another host. Refused without the flag (it is unsigned)
        # and with it (a move needs --repoint), and neither changes the link.
        without = [a for a in accept if a != "--allow-unsigned"]
        for args in (without, accept):
            r = self.call(*args, card("mallory@evil.invalid"))
            self.assertNotEqual(r.returncode, 0, "a forged unsigned card moved the link: %s" % args)
            after = self.link("alice")
            self.assertEqual(after["addr"], "alice@a.invalid")
            self.assertTrue(after["allow_seats"])
            self.assertEqual(after["key_fp"], genuine["key_fp"])

    def pasted(self, message):
        """Paste the command a refusal prints into a shell where `com8` only records its arguments. Returns
        those arguments, and fails if pasting ran anything else."""
        found = re.search(r"`(com8 link [^`]*--repoint)`", message)
        self.assertIsNotNone(found, message)
        record = self.temp / "pasted-args"
        # failglob: an unquoted [...] that matches no file is an error, as in zsh (macOS's default shell), instead
        # of passing through as typed.
        run = subprocess.run(["bash", "-O", "failglob", "-c",
                              'com8() { printf "%s\\0" "$@" > "$RECORD"; }\n' + found.group(1)],
                             env={"PATH": "/usr/bin:/bin", "RECORD": str(record)}, cwd=str(self.temp),
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse((self.temp / "pasted").exists(), "pasting the printed command ran shell syntax")
        return record.read_text().split("\0")[:-1]

    def test_a_refused_move_prints_a_command_safe_to_paste(self):
        hostile = str(self.temp / "in; touch pasted; $(touch pasted)" / "linkhost.sock")
        self.assertEqual(self.call("link", "studio", "--addr", "you@a.invalid").returncode, 0)
        # The shape `connect --direct` sends: a socket path built from a card's inbound folder.
        r = self.call("link", "studio", "--sock", hostile)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.pasted(r.stdout + r.stderr), ["link", "studio", "--sock", hostile, "--repoint"])
        # Cards through federate accept.
        keys = self.temp / "keys"
        keys.mkdir()
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-q", "-f", str(keys / "alice"), "-C", "alice"],
                       check=True, capture_output=True, timeout=30)
        pub = (keys / "alice.pub").read_text().strip()

        def card(addr):
            raw = {"v": 1, "kind": "com8-card", "fleet": "alice", "device": "alice-dev", "addr": addr,
                   "pubkey": pub, "inbound_dir": "/remote/in"}
            return base64.b64encode(json.dumps(raw).encode()).decode()

        accept = ["federate", "accept", "alice", "--yes", "--no-authkey", "--allow-unsigned", "--card"]
        self.assertEqual(self.call(*accept, card("alice@a.invalid")).returncode, 0)
        genuine = self.link("alice")
        # Shell syntax in a card's address: accept's address check refuses the card before anything is linked or
        # printed, and nothing runs it.
        evil = "x@evil.invalid;touch pasted;$(touch pasted)"
        r = self.call(*accept, card(evil), cwd=str(self.temp))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("contains whitespace", r.stdout + r.stderr)
        self.assertFalse((self.temp / "pasted").exists(), "accepting the card ran its address")
        self.assertEqual(self.link("alice")["addr"], genuine["addr"])
        self.assertEqual(self.link("alice")["key_fp"], genuine["key_fp"])
        # An address the check takes can still hold shell syntax: [ ] are glob characters. It reaches the re-point
        # refusal, and the command printed there pastes as exactly these words.
        glob = "ssh://alice@[2001:db8::1]"
        r = self.call(*accept, card(glob))
        self.assertNotEqual(r.returncode, 0)
        message = r.stdout + r.stderr
        self.assertEqual(self.pasted(message), ["link", "alice", "--addr", glob, "--repoint"])
        # And it says how a card's new inbound folder is taken up: accept the card again afterwards.
        self.assertIn("accept the card again", message)
        # Printed whole, to its closing advice.
        self.assertIn("(COM8_SELF on that device) first.", message)
        self.assertNotIn("...(+", message)

    def test_a_refusal_with_a_long_address_is_printed_whole(self):
        far = "you@" + ".".join("host-%d-%s" % (i, "x" * 50) for i in range(4)) + ".invalid"
        self.assertGreater(len(far), 200)
        self.assertEqual(self.call("link", "studio", "--addr", "you@a.invalid").returncode, 0)
        r = self.call("link", "studio", "--addr", far)
        self.assertNotEqual(r.returncode, 0)
        message = r.stderr.rstrip("\n")
        self.assertNotIn("\n", message)
        self.assertNotIn("...(+", message)
        self.assertEqual(message.count(far), 2, message)
        self.assertTrue(message.endswith("(COM8_SELF on that device) first."), message)
        self.assertEqual(self.pasted(message), ["link", "studio", "--addr", far, "--repoint"])
        self.assertEqual(self.link("studio")["addr"], "you@a.invalid")

    def pin(self, fleet):
        try:
            return json.loads((self.state / "com8" / "grants" / (fleet + ".json")).read_text()).get("fp")
        except (OSError, ValueError):
            return None

if __name__ == "__main__":
    unittest.main()
