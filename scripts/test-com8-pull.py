#!/usr/bin/env python3
"""An agent that pulls its mail misses none of it, and what it pulled counts as delivered.

A real isolated daemon; no session, no seat and no network.
"""
import json
import os
from pathlib import Path
import shutil
import signal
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
                        COM8_TMUX_SOCKET="com8-pull-" + self.temp.name, PYTHONDONTWRITEBYTECODE="1")
        for key in ("CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "XDG_STATE_HOME"):
            self.env.pop(key, None)
        (self.temp / "sessions").mkdir()
        self.waiters = []
        self.com8("start")
        self.com8("claim", "reader")
        self.com8("claim", "writer")

    def tearDown(self):
        for waiter in self.waiters:
            self.end_waiter(waiter)
        self.stop_daemon()
        shutil.rmtree(self.temp, ignore_errors=True)

    def stop_daemon(self):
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

    def restart_daemon(self, change=None):
        """Stop the daemon, optionally rewrite the reader's saved identity, and start it again."""
        self.stop_daemon()
        if change:
            path = self.temp / "state/com8/identities.json"
            saved = json.loads(path.read_text())
            saved["reader"].update(change)
            path.write_text(json.dumps(saved))
        self.com8("start")

    def start_waiter(self, seconds=60):
        """A pull left waiting in its own process group, so that the test can end it as a crash would."""
        waiter = subprocess.Popen([COMM, "com8", "wait", "reader", "--unread", "--timeout", str(seconds), "--json"],
                                  env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  start_new_session=True)
        self.waiters.append(waiter)
        time.sleep(1.5)  # it is waiting in the daemon by now
        self.assertIsNone(waiter.poll(), "the pull should still be waiting")
        return waiter

    def end_waiter(self, waiter):
        if waiter.poll() is None:
            try:
                os.killpg(waiter.pid, signal.SIGKILL)  # this test's own process group
            except ProcessLookupError:
                pass
        waiter.wait(10)
        for stream in (waiter.stdout, waiter.stderr):
            if stream:
                stream.close()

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

    def test_mail_that_arrives_after_its_waiter_died_is_kept_for_the_next_pull(self):
        self.end_waiter(self.start_waiter())
        self.send("after the crash")
        time.sleep(1.0)  # whatever is left of the dead waiter in the daemon has seen the mail by now
        self.assertEqual(self.undelivered(), 1)
        self.assertEqual(self.pull(seconds=20), ["after the crash"])

    def test_a_waiter_that_died_stops_holding_the_name(self):
        self.end_waiter(self.start_waiter())
        time.sleep(8)  # longer than the daemon takes to notice that a caller is gone
        successor = self.start_waiter()
        time.sleep(14)  # longer than a second caller is kept waiting before it is refused
        self.assertIsNone(successor.poll(), "the successor should hold the name by now, not be refused")
        self.send("for the successor")
        out, _ = successor.communicate(timeout=30)
        self.assertEqual([message["text"] for message in json.loads(out)["messages"]], ["for the successor"])

    def test_a_successor_that_arrives_before_the_dead_waiter_is_noticed_takes_its_place(self):
        self.end_waiter(self.start_waiter())
        successor = self.start_waiter()  # at once: the daemon still lists the dead waiter as the holder
        time.sleep(14)  # longer than a second caller is kept waiting before it is refused
        self.assertIsNone(successor.poll(), "the successor should hold the name by now, not be refused")
        self.send("for the successor")
        out, _ = successor.communicate(timeout=30)
        self.assertEqual([message["text"] for message in json.loads(out)["messages"]], ["for the successor"])

    def test_a_duplicate_does_not_take_the_name_after_a_successor_replaced_a_dead_waiter(self):
        self.end_waiter(self.start_waiter())
        # Two callers arrive while the daemon still lists the dead waiter: one replaces it, one is a duplicate.
        callers = [self.start_waiter(), self.start_waiter()]
        time.sleep(7)  # the dead waiter has been noticed and one of the two holds the name
        self.send("for whoever holds the name")
        answers = []
        for caller in callers:
            out, _ = caller.communicate(timeout=30)
            answers.append(json.loads(out))
        handed = [answer for answer in answers if answer["ok"]]
        refused = [answer for answer in answers if not answer["ok"]]
        self.assertEqual([[message["text"] for message in answer["messages"]] for answer in handed],
                         [["for whoever holds the name"]])
        self.assertEqual(len(refused), 1)
        self.assertIn("already being waited on", refused[0]["err"])

    def test_a_waiter_that_died_just_before_its_own_timeout_is_still_replaced(self):
        self.end_waiter(self.start_waiter(seconds=4))  # its timeout comes before the next check on its caller
        successor = self.start_waiter()
        time.sleep(6)  # past the dead waiter's timeout
        self.assertIsNone(successor.poll(), "the successor should have taken the dead waiter's place")
        self.send("for the successor")
        out, _ = successor.communicate(timeout=30)
        self.assertEqual([message["text"] for message in json.loads(out)["messages"]], ["for the successor"])

    def test_a_second_waiter_for_the_same_name_is_refused_while_the_first_waits(self):
        first = self.start_waiter()
        second = self.run_com8("wait", "reader", "--unread", "--timeout", "40", "--json", timeout=60)
        answer = json.loads(second.stdout)
        self.assertFalse(answer["ok"])
        self.assertIn("already being waited on", answer["err"])
        self.send("for the first")
        out, _ = first.communicate(timeout=30)
        self.assertEqual([message["text"] for message in json.loads(out)["messages"]], ["for the first"])

    def test_a_duplicate_waiter_does_not_take_the_name_when_the_holder_is_handed_mail(self):
        holder = self.start_waiter()
        duplicate = self.start_waiter()  # inside the short wait a second caller is given
        self.send("for the holder")
        out, _ = holder.communicate(timeout=30)
        self.assertEqual([message["text"] for message in json.loads(out)["messages"]], ["for the holder"])
        # The holder's wait ended in the ordinary way, so the other caller was a duplicate: it is refused,
        # and the holder's next wait is an ordinary one.
        out, _ = duplicate.communicate(timeout=30)
        answer = json.loads(out)
        self.assertFalse(answer["ok"])
        self.assertIn("already being waited on", answer["err"])
        self.assertIsNone(self.pull(seconds=2))

    def test_a_second_waiter_with_a_short_timeout_is_told_why(self):
        self.start_waiter()
        proc = self.run_com8("wait", "reader", "--unread", "--timeout", "3", "--json")
        answer = json.loads(proc.stdout)
        self.assertFalse(answer["ok"])
        self.assertIn("already being waited on", answer["err"])

    def test_a_caller_that_stops_reading_does_not_hold_up_the_name(self):
        import socket
        self.send("x" * 400000)  # more than a socket buffer holds, so the answer cannot be written in one go
        stuck = socket.socket(socket.AF_UNIX)
        self.addCleanup(stuck.close)
        stuck.connect(str(self.temp / "state/com8/com8.sock"))
        stuck.sendall((json.dumps({"op": "wait", "name": "reader", "unread": True, "timeout": 60}) + "\n").encode())
        time.sleep(6)  # it never reads; the daemon gives up on it
        self.assertEqual(self.undelivered(), 1)
        began = time.monotonic()
        texts = self.pull(seconds=30)
        self.assertEqual([len(text) for text in texts], [400000])
        self.assertLess(time.monotonic() - began, 25)

    def test_a_pull_is_refused_for_an_identity_whose_mail_goes_elsewhere(self):
        for change, said in (({"seat": "%0", "seat_relay": True}, "typed into its seat"),
                             ({"boxed": True}, "pushed to its container"),
                             ({"kind": "proxy", "home": "elsewhere"}, "not claimed here")):
            with self.subTest(change=change):
                self.restart_daemon({"seat": None, "seat_relay": False, "boxed": False, "kind": "local",
                                     "home": None, **change})
                proc = self.run_com8("wait", "reader", "--unread", "--timeout", "1", "--json")
                answer = json.loads(proc.stdout)
                self.assertFalse(answer["ok"])
                self.assertIn(said, answer["err"])

    def test_a_session_that_takes_the_name_while_a_pull_waits_ends_that_pull(self):
        waiter = self.start_waiter()
        socket_path = self.temp / "socks" / "reader-session.sock"
        socket_path.write_text("")
        (self.temp / "sessions" / "424242.json").write_text(json.dumps({
            "name": "reader", "pid": os.getpid(), "sessionId": "fixture-session",
            "messagingSocketPath": str(socket_path), "kind": "interactive", "startedAt": int(time.time() * 1000)}))
        self.send("for the session")
        out, _ = waiter.communicate(timeout=30)
        answer = json.loads(out)
        self.assertFalse(answer["ok"])
        self.assertIn("live session", answer["err"])
        self.assertEqual(self.undelivered(), 1)

    def test_what_was_pulled_stays_pulled_across_a_restart_of_the_daemon(self):
        self.send("before")
        self.assertEqual(self.pull(), ["before"])
        self.restart_daemon()
        self.assertIsNone(self.pull(seconds=1))
        self.send("after")
        self.assertEqual(self.pull(), ["after"])

    def test_a_timeout_that_is_not_a_length_of_time_is_refused_at_once(self):
        for value in (("0",), ("-20",), ("nan",), ("inf",), ("soon",), ("90000",), ("soon", "--timeout", "5")):
            with self.subTest(value=value):
                began = time.monotonic()
                proc = self.run_com8("wait", "reader", "--unread", "--timeout", *value, "--json", timeout=60)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("usage: communicate com8 wait", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertLess(time.monotonic() - began, 10)

    def test_the_daemon_refuses_a_timeout_that_is_not_a_length_of_time(self):
        # Straight to the control socket, as a caller other than this CLI would.
        import socket
        for value in (0, -20, float("nan"), float("inf"), "soon"):
            with self.subTest(value=value), socket.socket(socket.AF_UNIX) as control:
                control.settimeout(10)
                control.connect(str(self.temp / "state/com8/com8.sock"))
                control.sendall((json.dumps({"op": "wait", "name": "reader", "unread": True, "timeout": value})
                                 + "\n").encode())
                control.shutdown(socket.SHUT_WR)
                reply = b""
                while b"\n" not in reply:
                    chunk = control.recv(4096)
                    if not chunk:
                        break
                    reply += chunk
                answer = json.loads(reply.decode())
                self.assertFalse(answer["ok"])
                self.assertIn("timeout", answer["err"])
                self.assertNotEqual(answer["err"], "timeout")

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
        for args in (("wait", "--unread"), ("wait", "--help"), ("wait", "-h"), ("wait", "reader", "--timeout")):
            with self.subTest(args=args):
                proc = self.run_com8(*args)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("usage: communicate com8 wait", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
