#!/usr/bin/env python3
"""`com8 send --from NAME` names the sender it was given when that name is not claimed here.

A real isolated daemon (its own HOME, state, sockets and session folder); no session, no seat and no network.
"""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
COMM = str(ROOT / "bin/communicate")


class SendFromTest(unittest.TestCase):
    def setUp(self):
        # Unix socket paths are short, so the fixture sits directly under /tmp as the other durable suites do.
        self.temp = Path(tempfile.mkdtemp(prefix="com8-from-", dir="/tmp"))
        home = self.temp / "home"
        (home / ".claude/sessions").mkdir(parents=True)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("CLAUDE", "CODEX_", "COMM", "COM8", "XDG_", "TMUX"))}
        self.env.update(HOME=str(home), CLAUDE_CONFIG_DIR=str(home / ".claude"), CODEX_HOME=str(home / ".codex"),
                        COMMUNICATE_DATA=str(home / "data"), COMM_STATE=str(self.temp / "state"),
                        COM8_SOCK_DIR=str(self.temp / "socks"), COM8_SESSIONS_DIR=str(home / ".claude/sessions"),
                        XDG_RUNTIME_DIR=str(self.temp / "run"), COM8_SELF="fromhost", COM8_TICK="1",
                        COM8_TMUX_SOCKET="com8-from-" + self.temp.name, PYTHONDONTWRITEBYTECODE="1")
        # Registered before the start, and run last to first: a start that fails half way may have left a daemon.
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.addCleanup(self.stop_daemon)
        self.com8("start")
        self.com8("claim", "reader")

    def stop_daemon(self):
        """Stop this fixture's own daemon, found by the pid it wrote, and do not return while it runs."""
        try:
            daemon = int((self.temp / "state/com8/daemon.pid").read_text().strip())
        except (OSError, ValueError):
            daemon = None
        try:
            subprocess.run([COMM, "com8", "stop"], env=self.env, capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            pass
        deadline = time.monotonic() + 15
        while daemon:
            try:
                os.kill(daemon, 0)  # signal 0: is it still there?
            except OSError:
                break
            if time.monotonic() > deadline:
                try:
                    os.kill(daemon, signal.SIGKILL)  # it did not stop when asked
                except OSError:
                    pass
                break
            time.sleep(0.05)

    def run_com8(self, *args):
        return subprocess.run([COMM, "com8", *args], env=self.env, capture_output=True, text=True, timeout=30)

    def com8(self, *args):
        proc = self.run_com8(*args)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        return proc

    def stored(self):
        inbox = self.temp / "state/com8/mail/reader/inbox.jsonl"
        return [json.loads(line) for line in inbox.read_text().splitlines() if line.strip()]

    def test_unclaimed_from_is_named_with_the_command_that_claims_it(self):
        proc = self.com8("send", "reader", "--from", "writer-one", "--", "hello")
        self.assertIn("--from 'writer-one' is not claimed on this device", proc.stderr)
        self.assertIn("com8 claim writer-one", proc.stderr)
        self.assertNotIn("--from ''", proc.stderr)
        self.assertNotIn("communicate com8 claim", proc.stderr)
        last = self.stored()[-1]
        # "from" is the sender's socket address, empty until delivery resolves one from from_name; the name is
        # kept in from_name.
        self.assertEqual((last["from"], last["from_name"], last["text"]), ("", "writer-one", "hello"))

    def test_send_without_from_says_which_name_it_used(self):
        proc = self.com8("send", "reader", "--", "anonymous")
        self.assertIn("'cli'", proc.stderr)
        self.assertIn("no --from", proc.stderr)
        self.assertNotIn("--from ''", proc.stderr)

    def test_empty_from_is_sent_as_cli_and_says_so(self):
        # A script running --from "$NAME" with NAME unset: the daemon sends it as 'cli', and the warning says that.
        proc = self.com8("send", "reader", "--from", "", "--", "hello-empty")
        self.assertIn("sent as 'cli' (--from was empty)", proc.stderr)
        self.assertNotIn("--from ''", proc.stderr)
        self.assertNotIn("com8 claim \n", proc.stderr)
        self.assertEqual(self.stored()[-1]["from_name"], "cli")

    def test_claimed_from_gets_no_warning(self):
        self.com8("claim", "writer-two")
        proc = self.com8("send", "reader", "--from", "writer-two", "--", "hello again")
        self.assertNotIn("warning", proc.stderr)


if __name__ == "__main__":
    unittest.main()
