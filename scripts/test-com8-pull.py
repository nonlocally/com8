#!/usr/bin/env python3
"""An agent that pulls its mail misses none of it, and what it pulled counts as delivered.

A real isolated daemon; no session, no seat and no network.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
COMM = str(ROOT / "bin/communicate")


class PullTest(unittest.TestCase):
    def setUp(self):
        # Unix socket paths are short, so the fixture sits directly under /tmp as the other durable suites do.
        self.temp = Path(tempfile.mkdtemp(prefix="com8-pull-", dir="/tmp"))
        self.env = dict(os.environ, COMM_STATE=str(self.temp / "state"), COM8_SOCK_DIR=str(self.temp / "socks"),
                        COM8_SESSIONS_DIR=str(self.temp / "sessions"), COM8_SELF="pullhost", COM8_TICK="1",
                        PYTHONDONTWRITEBYTECODE="1")
        for key in ("CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "XDG_STATE_HOME"):
            self.env.pop(key, None)
        (self.temp / "sessions").mkdir()
        self.com8("start")
        self.com8("claim", "reader")
        self.com8("claim", "writer")

    def tearDown(self):
        try:
            daemon = int((self.temp / "state/com8/daemon.pid").read_text().strip())
        except (OSError, ValueError):
            daemon = None
        subprocess.run([COMM, "com8", "stop"], env=self.env, capture_output=True, timeout=20)
        # The stop is asked for, not waited for: a daemon still on its way out writes into the fixture.
        deadline = time.monotonic() + 15
        while daemon and time.monotonic() < deadline:
            try:
                os.kill(daemon, 0)
            except OSError:
                break
            time.sleep(0.05)
        shutil.rmtree(self.temp, ignore_errors=True)

    def run_com8(self, *args, timeout=30):
        return subprocess.run([COMM, "com8", *args], env=self.env, capture_output=True, text=True, timeout=timeout)

    def com8(self, *args, timeout=30):
        proc = self.run_com8(*args, timeout=timeout)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        return proc.stdout

    def send(self, text):
        self.com8("send", "reader", text, "--from", "writer")

    def pull(self, seconds=5):
        """The mail `wait --unread` hands over, as texts; None when it timed out."""
        proc = self.run_com8("wait", "reader", "--unread", "--timeout", str(seconds), "--json", timeout=seconds + 30)
        answer = json.loads(proc.stdout)
        if not answer["ok"]:
            self.assertEqual(answer.get("err"), "timeout", proc.stdout)
            return None
        return [message["text"] for message in answer["messages"]]

    def undelivered(self):
        return json.loads(self.com8("status", "--json"))["identities"]["reader"]["inbox"]["undelivered"]

    def test_mail_that_arrived_before_the_pull_is_handed_over_at_once(self):
        self.send("one")
        self.send("two")
        began = time.monotonic()
        self.assertEqual(self.pull(seconds=20), ["one", "two"])
        self.assertLess(time.monotonic() - began, 10)

    def test_what_a_pull_hands_over_counts_as_delivered(self):
        self.send("one")
        self.send("two")
        self.assertEqual(self.undelivered(), 2)
        self.pull()
        self.assertEqual(self.undelivered(), 0)

    def test_the_next_pull_hands_over_only_later_mail(self):
        self.send("one")
        self.assertEqual(self.pull(), ["one"])
        self.send("two")
        self.send("three")
        self.assertEqual(self.pull(), ["two", "three"])

    def test_a_pull_with_nothing_unread_waits_for_the_next_message(self):
        self.send("old")
        self.assertEqual(self.pull(), ["old"])
        got = {}
        waiter = threading.Thread(target=lambda: got.update(texts=self.pull(seconds=20)))
        waiter.start()
        time.sleep(1.5)  # the pull is waiting by now
        self.send("late")
        waiter.join(40)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(got.get("texts"), ["late"])
        self.assertEqual(self.undelivered(), 0)

    def test_a_pull_with_nothing_unread_times_out(self):
        self.assertIsNone(self.pull(seconds=1))

    def test_a_plain_wait_still_skips_earlier_mail_and_delivers_nothing(self):
        self.send("old")
        proc = self.run_com8("wait", "reader", "--timeout", "1", "--json")
        self.assertEqual(json.loads(proc.stdout).get("err"), "timeout", proc.stdout)
        self.assertEqual(self.undelivered(), 1)

    def test_a_pull_for_a_name_not_claimed_here_is_refused_and_keeps_nothing(self):
        proc = self.run_com8("wait", "nobody", "--unread", "--timeout", "1", "--json")
        answer = json.loads(proc.stdout)
        self.assertFalse(answer["ok"])
        self.assertIn("not claimed here", answer["err"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse((self.temp / "state/com8/mail/nobody").exists())

    def test_a_pull_is_refused_while_a_live_session_holds_the_name_and_takes_none_of_its_mail(self):
        # A session record for "reader" whose socket path exists and does not answer:
        # the daemon counts it live, cannot push to it, and so holds the mail.
        socket_path = self.temp / "socks" / "reader-session.sock"
        socket_path.write_text("")
        record = self.temp / "sessions" / "424242.json"
        record.write_text(json.dumps({"name": "reader", "pid": os.getpid(), "sessionId": "fixture-session",
                                      "messagingSocketPath": str(socket_path), "kind": "interactive",
                                      "startedAt": int(time.time() * 1000)}))
        self.send("for the session")
        proc = self.run_com8("wait", "reader", "--unread", "--timeout", "1", "--json")
        answer = json.loads(proc.stdout)
        self.assertFalse(answer["ok"])
        self.assertIn("live session", answer["err"])
        self.assertNotIn("messages", answer)
        self.assertEqual(self.undelivered(), 1)
        # With the session gone the mail is still there to be pulled.
        record.unlink()
        self.assertEqual(self.pull(), ["for the session"])

    def test_a_refusal_is_said_in_words_without_json(self):
        proc = self.run_com8("wait", "nobody", "--unread", "--timeout", "1")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not claimed here", proc.stderr)

    def test_the_name_may_follow_the_options(self):
        self.send("one")
        proc = self.run_com8("wait", "--timeout", "5", "--unread", "--json", "reader")
        answer = json.loads(proc.stdout)
        self.assertTrue(answer["ok"], proc.stdout)
        self.assertEqual([message["text"] for message in answer["messages"]], ["one"])

    def test_a_wait_without_a_name_or_a_timeout_value_prints_its_usage(self):
        for args in (("wait", "--unread"), ("wait", "--help"), ("wait", "reader", "--timeout")):
            with self.subTest(args=args):
                proc = self.run_com8(*args)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("usage: communicate com8 wait", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
