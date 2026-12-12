#!/usr/bin/env python3
"""An agent that pulls its mail misses none of it, and what it pulled counts as delivered.

A real isolated daemon for every test; no session, no seat and no network. The tests mostly wait for the
daemon's own time limits, so they run four at a time: COM8_PULL_TEST_JOBS sets another number, and 1 runs them
one after another. Tests named on the command line (PullTest.test_...) are the only ones run.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
COMM = str(ROOT / "bin/communicate")
# For a daemon started by start_changed_daemon: every per-name delivery lock takes half a second to return
# from its release.
LAGGING_LOCKS = """
import threading
class Lagging:
    def __init__(self):
        self.lock = threading.Lock()
    def acquire(self, blocking=True, timeout=-1):
        return self.lock.acquire(blocking, timeout)
    def release(self):
        self.lock.release()
        time.sleep(0.5)
    def __enter__(self):
        self.lock.acquire()
        return self
    def __exit__(self, *exc):
        self.release()
class Locks(dict):
    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = Lagging()
        return self[key]
start = com8.Com8.__init__
def init(self, *args, **kwargs):
    start(self, *args, **kwargs)
    self.deliver_mu = Locks()
com8.Com8.__init__ = init
"""
# For a daemon started by start_changed_daemon: the reader's session takes the number of pushes given here, and
# then every push to it fails as if the session had gone away.
PUSHES_THEN_GONE = """
deliver = com8.cc_peer.deliver
pushed = []
def some(to_sock, *args, **kwargs):
    if to_sock.endswith("reader-session.sock"):
        if len(pushed) == %d:
            raise OSError("the session went away")
        pushed.append(to_sock)
    return deliver(to_sock, *args, **kwargs)
com8.cc_peer.deliver = some
"""
# For a daemon started by start_changed_daemon: every push for the reader, from a send, a tick or a link, waits at
# its start until the file named here exists. A push that a tick or a send began while the name was claimed here
# then runs after it has gone.
LATE_DRAIN = """
import os
gate = %r
drain = com8.Com8._deliver_pending
def late(self, name, sess=None):
    if name == "reader":
        while not os.path.exists(gate):
            time.sleep(0.05)
    return drain(self, name, sess)
com8.Com8._deliver_pending = late
"""
# For a daemon started by start_changed_daemon: bind an observed fixture seat through the usual --relay path.
# The keyboard writes each text it is given to the file named here, one JSON line each.
RELAY_TO = """
import json
typed = %r
class Keyboard:
    def pane_identity(self, seat):
        return {"seat": seat, "pane_pid": 310, "tmux_server": {"pid": 300, "socket_path": "/fixture/tmux"}}
    def measure(self, seat):
        return {"driver": "tmux", "handle": seat, "state": "idle", "measured_at": time.time()}
    def is_agent_seat(self, seat):
        return True
    def state(self, seat):
        return "idle"
    def send(self, seat, text, *, relay_guard):
        assert relay_guard()
        with open(typed, "a") as f:
            f.write(json.dumps(text) + "\\n")
        return {"ok": True, "sent": True, "enter_acknowledged": True,
                "screen_changed": True, "delivery_verified": False}
com8.Com8._seat_drv = lambda self: Keyboard()
"""
# For a daemon started by start_changed_daemon after RELAY_TO: the keyboard waits before it types until the file named
# second exists, and writes the file named first as it begins to wait. The name's lock is held all that while, as a
# long push holds it.
HELD_KEYBOARD = """
import os
waiting, gate = %r, %r
typing = Keyboard.send
def held(self, seat, text, *, relay_guard):
    with open(waiting, "w") as f:
        f.write("waiting")
    while not os.path.exists(gate):
        time.sleep(0.05)
    return typing(self, seat, text, relay_guard=relay_guard)
Keyboard.send = held
"""
# For a daemon started by start_changed_daemon: a message for "newcomer" is stored the moment that name is listed as
# claimed here, as a send that finds the name claimed stores it, before the claim goes any further.
SENT_AS_CLAIMED = """
class Listed(dict):
    def __setitem__(self, name, entry):
        dict.__setitem__(self, name, entry)
        if name == "newcomer" and entry.get("kind") == "local":
            daemons[0]._store(name, {"ts": time.time(), "msg_id": "sent-as-claimed", "from": "",
                                     "from_name": "writer", "text": "sent as the name was claimed"})
daemons = []
start = com8.Com8.__init__
def init(self, *args, **kwargs):
    start(self, *args, **kwargs)
    daemons.append(self)
    self.identities = Listed()
com8.Com8.__init__ = init
"""
# For a pull run by run_changed_pull: every write to its output fails with the error given here, as when the program
# reading it went away after the command last looked and before it printed (BrokenPipeError).
FAILING_OUTPUT = """
class Failing:
    encoding = "utf-8"
    def write(self, text):
        raise %s
    def flush(self):
        pass
    def fileno(self):
        return 1
sys.stdout = Failing()
"""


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
        # Registered before the start, and run last to first: a start that fails half way may have left a daemon.
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.addCleanup(self.stop_daemon)
        self.addCleanup(self.end_waiters)
        self.com8("start")
        self.com8("claim", "reader")
        self.com8("claim", "writer")

    def end_waiters(self):
        for waiter in self.waiters:
            self.end_waiter(waiter)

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
        # The stop is asked for, not waited for: a daemon still on its way out writes into the fixture.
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
                    pass  # it went just now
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

    def run_com8(self, *args, timeout=30, stdin=None):
        return subprocess.run([COMM, "com8", *args], env=self.env, capture_output=True, text=True, timeout=timeout,
                              stdin=stdin)

    def com8(self, *args, timeout=30):
        proc = self.run_com8(*args, timeout=timeout)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        return proc.stdout

    def send(self, text):
        self.com8("send", "reader", text, "--from", "writer")

    def pull_answer(self, seconds=5):
        """What `wait --unread` prints: the daemon's whole answer."""
        proc = self.run_com8("wait", "reader", "--unread", "--timeout", str(seconds), "--json", timeout=seconds + 30)
        return json.loads(proc.stdout)

    def pull(self, seconds=5):
        """The mail `wait --unread` hands over, as texts; None when it timed out."""
        answer = self.pull_answer(seconds)
        if not answer["ok"]:
            self.assertEqual(answer.get("err"), "timeout", answer)
            return None
        return [message["text"] for message in answer["messages"]]

    def read_answer(self, conn, seconds=20):
        """The one line the daemon writes to a caller; None if it closed without one.
        The spaces it writes while a pull waits are passed over."""
        conn.settimeout(seconds)
        parts = []
        while True:
            part = conn.recv(1 << 16)
            if not part:
                break
            parts.append(part)
            if b"\n" in part:
                break
        line = b"".join(parts).split(b"\n", 1)[0].strip()
        return json.loads(line.decode()) if line else None

    def control(self, request, seconds=20):
        """One request straight to the control socket, as a caller other than this CLI would make it."""
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(seconds)
            conn.connect(str(self.temp / "state/com8/com8.sock"))
            conn.sendall((json.dumps(request) + "\n").encode())
            try:
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass  # the daemon may have answered and closed already: macOS then refuses the shutdown
            return self.read_answer(conn, seconds)

    def open_pull(self, seconds=60, **more):
        """A caller of its own on the control socket that has asked for a pull and read nothing yet."""
        conn = socket.socket(socket.AF_UNIX)
        self.addCleanup(conn.close)
        conn.connect(str(self.temp / "state/com8/com8.sock"))
        request = {"op": "wait", "name": "reader", "unread": True, "timeout": seconds, **more}
        conn.sendall((json.dumps(request) + "\n").encode())
        return conn

    def acknowledge(self, conn):
        conn.sendall(b'{"ack": true}\n')
        conn.settimeout(20)
        while conn.recv(4096):  # the daemon closes once it has counted the mail as delivered
            pass

    def send_long(self, text):
        """A message too long for a command line."""
        answer = self.control({"op": "send", "to": "reader", "text": text, "from": "writer"})
        self.assertTrue(answer["ok"], answer)

    def daemon_pid(self):
        return int((self.temp / "state/com8/daemon.pid").read_text().strip())

    def start_changed_daemon(self, change):
        """Run this fixture's daemon with one of its steps changed, to hold a race open."""
        self.stop_daemon()
        wrapper = self.temp / "changed-daemon.py"
        wrapper.write_text("import sys, time\nsys.path.insert(0, %r)\nimport com8\n%s\n"
                           "sys.argv = [com8.__file__, 'daemon']\ncom8.main()\n" % (str(ROOT / "lib"), change))
        daemon = subprocess.Popen([sys.executable, str(wrapper)], env=self.env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, start_new_session=True)
        # Run before the fixture's own cleanups: stop it through its control socket, then collect it.
        self.addCleanup(daemon.wait, 20)
        self.addCleanup(self.stop_daemon)
        deadline = time.monotonic() + 20
        while self.run_com8("status").returncode != 0:
            self.assertLess(time.monotonic(), deadline, "the changed daemon did not start")
            time.sleep(0.1)

    def undelivered(self):
        return json.loads(self.com8("status", "--json"))["identities"]["reader"]["inbox"]["undelivered"]

    def start_session(self):
        """A session for the reader: a listener with a session record, as a client's session has. Returns it and
        the file in which it keeps what it is pushed, one line per message."""
        box = self.temp / "session-box.jsonl"
        session = subprocess.Popen([sys.executable, str(ROOT / "lib/cc_peer.py"), "mailbox", "--socket", str(self.temp / "socks/reader-session.sock"),
                                    "--name", "reader", "--sessions-dir", str(self.temp / "sessions"), "--mailbox", str(box)],
                                   env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(session.wait, 10)
        self.addCleanup(session.terminate)  # this test's own child, by its handle
        return session, box

    def wait_for(self, condition, failure, seconds=30):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline, failure)
            time.sleep(0.3)

    def lines_in(self, path):
        return len(path.read_text().splitlines()) if path.exists() else 0

    def pull_in_words(self):
        """What `wait --unread` does without --json: its status, what it prints and what it says on stderr. Its output
        is strict UTF-8, as a terminal's is; under the C locale Python would pass a byte that is not UTF-8 through."""
        proc = subprocess.run([COMM, "com8", "wait", "reader", "--unread", "--timeout", "5"],
                              env=dict(self.env, PYTHONIOENCODING="utf-8"), capture_output=True, text=True, timeout=40)
        return proc.returncode, proc.stdout, proc.stderr

    def run_changed_pull(self, change):
        """`wait reader --unread` without --json, run with one of its steps changed."""
        script = self.temp / "changed-pull.py"
        script.write_text("import sys\nsys.path.insert(0, %r)\nimport com8\n%s\n"
                          "sys.argv = [com8.__file__, 'call', 'wait', 'reader', '--unread', '--timeout', '5']\n"
                          "com8.main()\n" % (str(ROOT / "lib"), change))
        return subprocess.run([sys.executable, str(script)], env=self.env, capture_output=True, text=True, timeout=40)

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
        self.send_long("x" * 400000)  # more than a socket buffer holds, so the answer cannot be written in one go
        self.open_pull()
        time.sleep(6)  # it never reads; the daemon gives up on it
        self.assertEqual(self.undelivered(), 1)
        began = time.monotonic()
        texts = self.pull(seconds=30)
        self.assertEqual([len(text) for text in texts], [400000])
        self.assertLess(time.monotonic() - began, 25)

    def test_a_pull_is_refused_for_an_identity_whose_mail_goes_elsewhere(self):
        pane = {"seat": "%0", "pane_pid": 310, "tmux_server": {"pid": 300, "socket_path": "/fixture/tmux"}}
        for change, said in (({"seat": "%0", "seat_relay": True, "relay_pane": pane}, "typed into its seat"),
                             ({"boxed": True}, "pushed to its container"),
                             ({"kind": "proxy", "home": "elsewhere"}, "not claimed here")):
            with self.subTest(change=change):
                self.restart_daemon({"seat": None, "seat_relay": False, "boxed": False, "kind": "local",
                                     "relay_pane": None, "home": None, **change})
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
        for value in (0, -20, float("nan"), float("inf"), "soon"):
            with self.subTest(value=value):
                answer = self.control({"op": "wait", "name": "reader", "unread": True, "timeout": value}, seconds=10)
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


    # -- a pull is at-least-once: mail counts as delivered when its caller has acknowledged it --

    def test_mail_counts_as_delivered_only_once_its_caller_has_acknowledged_it(self):
        self.send("one")
        caller = self.open_pull()
        self.assertEqual([message["text"] for message in self.read_answer(caller)["messages"]], ["one"])
        self.assertEqual(self.undelivered(), 1)  # handed over, and not yet acknowledged
        self.acknowledge(caller)
        self.assertEqual(self.undelivered(), 0)

    def test_mail_its_caller_did_not_acknowledge_is_handed_over_again(self):
        self.send("one")
        caller = self.open_pull()
        self.assertEqual([message["text"] for message in self.read_answer(caller)["messages"]], ["one"])
        caller.close()  # it went away with the mail in its hands
        self.assertEqual(self.pull(seconds=20), ["one"])
        self.assertEqual(self.undelivered(), 0)

    def test_a_caller_that_was_handed_mail_and_then_says_nothing_loses_the_name(self):
        self.send("one")
        stopped = self.open_pull()
        self.read_answer(stopped)  # and then nothing more, as a stopped process would
        began = time.monotonic()
        self.assertEqual(self.pull(seconds=40), ["one"])
        self.assertLess(time.monotonic() - began, 30)

    def test_an_acknowledgement_sent_before_any_mail_is_refused(self):
        early = self.open_pull()
        early.sendall(b'{"ack": true}\n')
        self.send("one")
        answer = self.read_answer(early)
        self.assertFalse(answer["ok"])
        self.assertIn("acknowledge", answer["err"])
        self.assertNotIn("messages", answer)
        self.assertEqual(self.undelivered(), 1)

    def test_an_acknowledgement_sent_while_waiting_behind_the_holder_is_refused(self):
        # A second caller waits behind a holder that stays silent, and acknowledges before it was handed anything.
        # Once the holder has had PULL_ACK_S it is gone, but the second caller must not take the name on that
        # account and be handed the mail, let alone count it as delivered.
        self.send("one")
        holder = self.open_pull()
        self.read_answer(holder)  # handed over, and the holder stays silent
        queued = self.open_pull()
        time.sleep(0.5)  # it waits behind the holder by now
        queued.sendall(b'{"ack": true}\n')
        answer = self.read_answer(queued, seconds=30)
        self.assertFalse(answer and answer.get("ok"), answer)
        self.assertIn("nothing to acknowledge", answer["err"])
        self.assertEqual(self.undelivered(), 1)
        holder.close()
        self.assertEqual(self.pull(seconds=30), ["one"])
        self.assertEqual(self.undelivered(), 0)

    def test_a_caller_that_closes_its_side_while_waiting_behind_the_holder_is_refused(self):
        # A second caller waits behind a holder that stays silent, and closes its sending side: it could never
        # acknowledge. Once the holder has had PULL_ACK_S it is gone, but the second caller must not take the name
        # on that account and be handed mail it cannot acknowledge.
        self.send("one")
        holder = self.open_pull()
        self.read_answer(holder)  # handed over, and the holder stays silent
        queued = self.open_pull()
        time.sleep(0.5)  # it waits behind the holder by now
        queued.shutdown(socket.SHUT_WR)
        answer = self.read_answer(queued, seconds=30)
        self.assertFalse(answer and answer.get("ok"), answer)
        self.assertIn("closed its side", answer["err"])
        self.assertEqual(self.undelivered(), 1)
        holder.close()
        self.assertEqual(self.pull(seconds=30), ["one"])
        self.assertEqual(self.undelivered(), 0)

    def test_a_caller_that_can_no_longer_acknowledge_is_handed_nothing(self):
        mute = self.open_pull()
        mute.shutdown(socket.SHUT_WR)
        self.send("one")
        answer = self.read_answer(mute)
        self.assertFalse(answer["ok"])
        self.assertIn("acknowledged", answer["err"])
        self.assertNotIn("messages", answer)
        self.assertEqual(self.undelivered(), 1)
        self.assertEqual(self.pull(seconds=20), ["one"])

    def test_a_caller_that_waited_out_a_holder_that_did_not_acknowledge_takes_its_place(self):
        # The name's lock is slow to come back from whoever releases it, so that the caller waiting on it
        # looks at the name before the holder that has just failed has done anything more.
        self.start_changed_daemon(LAGGING_LOCKS)
        stopped = self.open_pull()
        time.sleep(0.5)  # it holds the name by now
        behind = self.open_pull()
        time.sleep(3.5)  # it has seen the holder, and will have waited longer than a duplicate is kept
        self.send_long("one")
        self.assertEqual([message["text"] for message in self.read_answer(stopped)["messages"]], ["one"])
        # The holder says nothing more, as a stopped process would; the caller behind it is handed the mail.
        answer = self.read_answer(behind, seconds=40)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual([message["text"] for message in answer["messages"]], ["one"])
        self.acknowledge(behind)
        self.assertEqual(self.undelivered(), 0)

    def test_mail_handed_over_just_before_the_daemon_was_killed_is_handed_over_again(self):
        self.send("one")
        caller = self.open_pull()
        self.assertEqual([message["text"] for message in self.read_answer(caller)["messages"]], ["one"])
        daemon = self.daemon_pid()  # this fixture's own daemon, by the pid it wrote
        os.kill(daemon, signal.SIGKILL)  # after the mail was written, before it was acknowledged
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                os.kill(daemon, 0)
            except OSError:
                break
            time.sleep(0.05)
        caller.close()
        self.com8("start")
        self.assertEqual(self.pull(seconds=20), ["one"])
        self.assertIsNone(self.pull(seconds=1))

    # -- a pull whose caller has gone neither keeps the name nor takes mail --

    def test_a_pull_ends_itself_when_nobody_is_left_to_read_what_it_prints(self):
        waiter = self.start_waiter()
        waiter.stdout.close()  # whoever started it has gone; the command itself is still running
        waiter.wait(15)
        self.send("after its reader left")
        time.sleep(1.0)
        self.assertEqual(self.undelivered(), 1)
        self.assertEqual(self.pull(seconds=20), ["after its reader left"])

    def test_a_signal_to_the_command_ends_the_whole_pull(self):
        waiter = self.start_waiter()
        os.kill(waiter.pid, signal.SIGTERM)  # the command alone, as `kill` or a supervisor would
        waiter.wait(15)
        deadline = time.monotonic() + 10
        while True:
            try:
                os.killpg(waiter.pid, 0)  # signal 0 to this test's own group: is any process of it left?
            except ProcessLookupError:
                break
            self.assertLess(time.monotonic(), deadline, "a process of the pull outlived the command")
            time.sleep(0.1)
        self.send("after the signal")
        self.assertEqual(self.pull(seconds=20), ["after the signal"])

    def test_a_program_that_passes_mail_on_acknowledges_it_once_it_has(self):
        self.send("one")
        held = subprocess.Popen([COMM, "com8", "wait", "reader", "--unread", "--timeout", "20", "--json",
                                 "--ack-on-stdin"], env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.waiters.append(held)
        self.addCleanup(held.stdin.close)
        self.assertEqual([message["text"] for message in json.loads(held.stdout.readline())["messages"]], ["one"])
        self.assertEqual(self.undelivered(), 1)  # printed, and not yet passed on
        held.stdin.write("ok\n")
        held.stdin.flush()
        self.assertEqual(held.wait(20), 0)
        self.assertEqual(self.undelivered(), 0)

    def test_mail_a_program_could_not_pass_on_is_handed_over_again(self):
        self.send("one")
        proc = self.run_com8("wait", "reader", "--unread", "--timeout", "20", "--json", "--ack-on-stdin",
                             stdin=subprocess.DEVNULL)  # nobody says that the mail was passed on
        self.assertEqual([message["text"] for message in json.loads(proc.stdout)["messages"]], ["one"])
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(self.undelivered(), 1)
        self.assertEqual(self.pull(seconds=20), ["one"])

    # -- one answer is bounded, and a reader that keeps reading is not cut off --

    def test_a_long_backlog_is_handed_over_in_parts_and_in_order(self):
        for number in range(130):
            self.send_long("message %d" % number)
        first = self.pull_answer(seconds=20)
        self.assertEqual(len(first["messages"]), 100)
        self.assertEqual(first["more"], 30)
        self.assertEqual(self.undelivered(), 30)
        second = self.pull_answer(seconds=20)
        self.assertEqual(second["more"], 0)
        texts = [message["text"] for message in first["messages"] + second["messages"]]
        self.assertEqual(texts, ["message %d" % number for number in range(130)])

    def test_one_answer_carries_about_a_megabyte_at_most_and_always_one_message(self):
        for size in (700000, 700000, 2000000):
            self.send_long("y" * size)
        handed = []
        for _ in range(3):
            answer = self.pull_answer(seconds=30)
            handed.append(([len(message["text"]) for message in answer["messages"]], answer["more"]))
        self.assertEqual(handed, [([700000], 2), ([700000], 1), ([2000000], 0)])
        self.assertEqual(self.undelivered(), 0)

    def test_a_caller_that_reads_slowly_but_keeps_reading_is_handed_its_mail(self):
        self.send_long("z" * 3000000)
        slow = self.open_pull()
        slow.settimeout(20)
        began, parts, size = time.monotonic(), [], 0
        while not parts or b"\n" not in parts[-1]:
            part = slow.recv(1 << 16)
            self.assertTrue(part, "the daemon gave up on a caller that was still reading")
            parts.append(part)
            size += len(part)
            # Six seconds for the whole answer: several times what one write was once allowed in all.
            time.sleep(max(0.0, 6.0 * min(1.0, size / 3000000) - (time.monotonic() - began)))
        answer = json.loads(b"".join(parts).decode())
        self.assertEqual([len(message["text"]) for message in answer["messages"]], [3000000])
        self.assertGreater(time.monotonic() - began, 5)
        self.acknowledge(slow)
        self.assertEqual(self.undelivered(), 0)

    def test_a_caller_too_slow_to_take_one_answer_in_the_time_allowed_is_given_up(self):
        # Here one answer has three seconds to be written, not thirty. This caller keeps reading at a pace that
        # would take nine seconds for this answer, so no single write waits on it for long.
        self.start_changed_daemon("com8.Com8.PULL_ANSWER_S = 3.0")
        self.send_long("z" * 3000000)
        slow = self.open_pull()
        slow.settimeout(20)
        began, parts, size = time.monotonic(), [], 0
        while not parts or b"\n" not in parts[-1]:
            part = slow.recv(1 << 16)
            if not part:
                break  # the daemon gave up on it
            parts.append(part)
            size += len(part)
            time.sleep(max(0.0, 9.0 * min(1.0, size / 3000000) - (time.monotonic() - began)))
        self.assertFalse(any(b"\n" in part for part in parts), "the whole answer was written after its time had run out")
        self.assertLess(size, 3000000)
        self.assertEqual(self.undelivered(), 1)
        self.assertEqual([len(text) for text in self.pull(seconds=30)], [3000000])

    # -- what a pull takes as unread --

    def test_the_first_pull_of_a_name_with_older_mail_starts_from_now_and_says_so(self):
        self.send("old one")
        self.send("old two")
        # A name that was claimed, and sent to, before it ever pulled: nothing records what it has read.
        (self.temp / "state/com8/mail/reader/.cursor").unlink(missing_ok=True)
        answer = self.pull_answer(seconds=20)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["messages"], [])
        self.assertEqual(answer["earlier"], 2)
        self.assertIn("com8 inbox reader", answer["note"])
        self.assertIn("old two", self.com8("inbox", "reader"))
        self.assertIsNone(self.pull(seconds=1))  # the older mail is said once, and not handed over later
        self.send("new")
        self.assertEqual(self.pull(), ["new"])

    def test_a_first_pull_that_is_not_acknowledged_says_the_same_again(self):
        self.send("old one")
        (self.temp / "state/com8/mail/reader/.cursor").unlink(missing_ok=True)
        caller = self.open_pull()
        self.assertEqual(self.read_answer(caller)["earlier"], 1)
        caller.close()
        self.assertEqual(self.pull_answer(seconds=20)["earlier"], 1)

    def test_the_first_pull_of_a_name_with_no_mail_misses_nothing(self):
        (self.temp / "state/com8/mail/reader/.cursor").unlink(missing_ok=True)
        self.assertIsNone(self.pull(seconds=1))
        self.send("first ever")
        self.assertEqual(self.pull(), ["first ever"])

    def test_a_name_claimed_now_is_handed_all_the_mail_sent_before_its_first_pull(self):
        self.com8("claim", "newcomer")
        self.com8("send", "newcomer", "sent before the first pull", "--from", "writer")
        proc = self.run_com8("wait", "newcomer", "--unread", "--timeout", "20", "--json")
        answer = json.loads(proc.stdout)
        self.assertEqual([message["text"] for message in answer["messages"]], ["sent before the first pull"])
        self.assertNotIn("earlier", answer)

    def test_mail_stored_as_a_name_is_claimed_is_handed_to_its_first_pull(self):
        self.start_changed_daemon(SENT_AS_CLAIMED)
        self.com8("claim", "newcomer")
        proc = self.run_com8("wait", "newcomer", "--unread", "--timeout", "20", "--json")
        answer = json.loads(proc.stdout)
        self.assertEqual([message["text"] for message in answer["messages"]], ["sent as the name was claimed"])
        self.assertNotIn("earlier", answer)

    def test_unread_is_true_or_false_and_nothing_else(self):
        self.send("one")
        for value in ("false", "true", 1, 0, "yes", [True]):
            with self.subTest(value=value):
                answer = self.control({"op": "wait", "name": "reader", "unread": value, "timeout": 2}, seconds=30)
                self.assertFalse(answer["ok"])
                self.assertIn("unread", answer["err"])
                self.assertNotIn("messages", answer)
        self.assertEqual(self.undelivered(), 1)
        # False is a plain wait: it skips earlier mail and delivers nothing.
        plain = self.control({"op": "wait", "name": "reader", "unread": False, "timeout": 1}, seconds=30)
        self.assertEqual(plain.get("err"), "timeout")
        self.assertEqual(self.undelivered(), 1)

    def test_a_line_that_is_not_json_is_handed_over_as_text(self):
        with open(self.temp / "state/com8/mail/reader/inbox.jsonl", "a") as inbox:
            inbox.write("not json at all\n")
        self.send("real")
        self.assertEqual(self.pull(seconds=20), ["not json at all", "real"])
        self.assertEqual(self.undelivered(), 0)

    def test_a_sender_is_told_inbox_for_mail_a_waiting_pull_takes(self):
        # The sender is answered late, so that the waiting pull has taken the mail by then.
        self.start_changed_daemon(
            "drain = com8.Com8._deliver_pending\n"
            "def late(self, name, sess=None):\n"
            "    time.sleep(2.0)\n"
            "    return drain(self, name, sess)\n"
            "com8.Com8._deliver_pending = late")
        waiter = self.start_waiter()
        receipt = self.com8("send", "reader", "for the waiting pull", "--from", "writer")
        out, _ = waiter.communicate(timeout=30)
        self.assertEqual([message["text"] for message in json.loads(out)["messages"]], ["for the waiting pull"])
        self.assertEqual(self.undelivered(), 0)
        self.assertIn("routed: inbox", receipt)

    def test_the_first_pull_of_a_name_whose_mail_folder_is_gone_waits_like_any_other(self):
        shutil.rmtree(self.temp / "state/com8/mail/reader")
        self.assertIsNone(self.pull(seconds=1))
        self.send("first ever")
        self.assertEqual(self.pull(), ["first ever"])

    def test_mail_that_arrives_while_a_caller_holds_its_answer_is_kept_for_the_next_pull(self):
        self.send("one")
        caller = self.open_pull()
        self.assertEqual([message["text"] for message in self.read_answer(caller)["messages"]], ["one"])
        self.send("two")  # stored after the answer was put together and before it was acknowledged
        self.acknowledge(caller)
        self.assertEqual(self.undelivered(), 1)
        self.assertEqual(self.pull(), ["two"])

    def test_a_name_released_while_a_pull_waits_ends_that_pull(self):
        waiter = self.start_waiter()
        self.com8("release", "reader")
        out, _ = waiter.communicate(timeout=30)
        answer = json.loads(out)
        self.assertFalse(answer["ok"])
        self.assertIn("not claimed here", answer["err"])

    def test_a_pull_says_in_json_that_the_daemon_went_away(self):
        waiter = self.start_waiter()
        self.stop_daemon()
        out, _ = waiter.communicate(timeout=30)
        answer = json.loads(out)
        self.assertFalse(answer["ok"])
        self.assertIn("pull again", answer["err"])
        self.assertEqual(waiter.returncode, 2)

    # -- found by the confirmation of the fix round --

    def test_a_duplicate_that_arrives_while_the_holder_is_being_handed_mail_is_refused(self):
        self.send("one")
        holder = self.open_pull()
        self.assertEqual([message["text"] for message in self.read_answer(holder)["messages"]], ["one"])
        duplicate = self.open_pull()  # it arrives between the answer and its acknowledgement
        time.sleep(1.5)
        self.acknowledge(holder)
        answer = self.read_answer(duplicate, seconds=20)
        self.assertFalse(answer["ok"], answer)
        self.assertIn("already being waited on", answer["err"])
        # The holder's next pull is an ordinary one.
        self.send("two")
        self.assertEqual(self.pull(seconds=10), ["two"])

    def test_an_acknowledgement_on_another_connection_counts_for_nothing(self):
        self.send("one")
        holder = self.open_pull()
        self.read_answer(holder)  # handed over, and the holder is silent
        for forged in ({"ack": True}, {"op": "ack", "name": "reader"},
                       {"op": "wait", "name": "reader", "unread": True, "ack": True, "timeout": 1}):
            with self.subTest(forged=forged):
                answer = self.control(forged, seconds=30)
                self.assertFalse(answer and answer.get("ok"), answer)
                self.assertEqual(self.undelivered(), 1)
        # The holder goes without acknowledging. If any of the three had been kept to stand for it, the mail
        # would count as delivered now; it is handed over again instead.
        holder.close()
        self.assertEqual(self.pull(seconds=30), ["one"])
        self.assertEqual(self.undelivered(), 0)

    def test_mail_that_arrives_after_an_unacknowledged_first_pull_is_still_handed_over(self):
        self.send("old one")
        self.send("old two")
        (self.temp / "state/com8/mail/reader/.cursor").unlink(missing_ok=True)
        first = self.open_pull()
        self.assertEqual(self.read_answer(first)["earlier"], 2)
        first.close()  # it went away with the notice, unacknowledged
        self.send("new")
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["new"])
        self.assertEqual(answer["earlier"], 2)  # said again, and not grown by the new message
        self.assertIn("com8 inbox reader", answer["note"])
        # Acknowledged now: the notice is not repeated, and later mail is handed over as usual.
        self.send("newer")
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["newer"])
        self.assertNotIn("earlier", answer)

    def test_mail_the_daemon_has_counted_is_passed_on_even_when_it_is_slow_to_say_so(self):
        # After it has counted an acknowledgement, the daemon here takes longer to close the connection than
        # the command waits for it. The mail is counted, so the command must not report it as unacknowledged:
        # a program would then withhold mail that no pull hands over again.
        self.start_changed_daemon(
            "write = com8.Com8._write_cursor\n"
            "def slow(self, name, value):\n"
            "    write(self, name, value)\n"
            "    if name == 'reader' and value > 0:\n"
            "        time.sleep(20)\n"
            "com8.Com8._write_cursor = slow")
        self.send("counted, then a slow close")
        held = self.hold_with_ack_on_stdin()
        self.assertEqual([message["text"] for message in json.loads(held.stdout.readline())["messages"]],
                         ["counted, then a slow close"])
        held.stdin.write("ok\n")
        held.stdin.flush()
        self.assertEqual(held.wait(40), 0)
        time.sleep(6)  # the daemon is past its stall by now
        self.assertEqual(self.undelivered(), 0)
        self.assertIsNone(self.pull(seconds=2))  # handed over once, and not again

    def test_a_daemon_killed_inside_a_first_look_does_not_make_later_mail_older(self):
        for text in ("old one", "old two", "old three"):
            self.send(text)
        self.stop_daemon()
        (self.temp / "state/com8/mail/reader/.cursor").unlink()
        # This daemon dies between the two things a first look writes: the count of older mail, and where
        # unread mail starts.
        self.start_changed_daemon(
            "import os\n"
            "write = com8.Com8._write_cursor\n"
            "def dying(self, name, value):\n"
            "    if name == 'reader' and os.path.isfile(self.earlier_path(name)) and not os.path.isfile(self.cursor_path(name)):\n"
            "        os._exit(9)\n"
            "    write(self, name, value)\n"
            "com8.Com8._write_cursor = dying")
        caller = self.open_pull()
        self.assertIsNone(self.read_answer(caller))  # the daemon went before it answered
        caller.close()
        mail = self.temp / "state/com8/mail/reader"
        self.assertTrue((mail / ".earlier").exists() and not (mail / ".cursor").exists(), "the fixture did not die between the writes")
        self.com8("start")
        self.send("new")
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["new"])
        self.assertEqual(answer["earlier"], 3)

    def hold_with_ack_on_stdin(self):
        held = subprocess.Popen([COMM, "com8", "wait", "reader", "--unread", "--timeout", "20", "--json",
                                 "--ack-on-stdin"], env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.waiters.append(held)
        self.addCleanup(held.stdin.close)
        return held

    def test_a_program_is_told_by_the_exit_status_whether_its_mail_was_acknowledged(self):
        for said, status, left in (("nope\n", 3, 1), (None, 3, 1), ("ok\n", 0, 0)):
            with self.subTest(said=said):
                self.send("for %r" % (said,))
                held = self.hold_with_ack_on_stdin()
                self.assertTrue(json.loads(held.stdout.readline())["messages"])
                if said is None:
                    held.stdin.close()
                else:
                    held.stdin.write(said)
                    held.stdin.flush()
                self.assertEqual(held.wait(20), status)
                self.assertEqual(self.undelivered(), left)
                if left:
                    self.assertTrue(self.pull(seconds=20))  # handed over again, and cleared for the next case

    def test_an_ok_written_before_the_mail_was_printed_acknowledges_nothing(self):
        held = self.hold_with_ack_on_stdin()
        held.stdin.write("ok\n")  # before there is anything to pass on
        held.stdin.flush()
        time.sleep(1.5)
        self.send("one")
        self.assertEqual([message["text"] for message in json.loads(held.stdout.readline())["messages"]], ["one"])
        self.assertEqual(held.wait(20), 3)
        self.assertEqual(self.undelivered(), 1)

    def test_an_ok_that_arrives_in_two_writes_is_taken(self):
        self.send("one")
        held = self.hold_with_ack_on_stdin()
        self.assertTrue(json.loads(held.stdout.readline())["messages"])
        held.stdin.write("o")
        held.stdin.flush()
        time.sleep(0.5)
        held.stdin.write("k\n")
        held.stdin.flush()
        self.assertEqual(held.wait(20), 0)
        self.assertEqual(self.undelivered(), 0)

    def test_of_two_timeouts_on_a_command_line_the_first_is_taken(self):
        for unread in ((), ("--unread",)):
            with self.subTest(unread=unread):
                began = time.monotonic()
                proc = self.run_com8("wait", "reader", *unread, "--timeout", "1", "--timeout", "30", "--json", timeout=60)
                self.assertEqual(json.loads(proc.stdout).get("err"), "timeout", proc.stdout + proc.stderr)
                self.assertLess(time.monotonic() - began, 15)

    # -- a name that is moved here from another device --

    def staged(self, count=3):
        """The inbox a name brings with it from the device it left."""
        path = self.temp / "staged-inbox.jsonl"
        path.write_text("".join(json.dumps({"ts": 1.0 + number, "msg_id": "moved-%d" % number, "from": "", "from_name": "writer",
                                            "text": "from before the move %d" % number}) + "\n" for number in range(count)))
        return str(path)

    def test_a_name_moved_here_with_no_record_of_what_it_read_starts_like_any_first_pull(self):
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": self.staged(), "cursor": None})["ok"])
        self.send("new")
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["new"])
        self.assertEqual(answer["earlier"], 3)  # announced, and not handed over as a whole history
        self.assertEqual(len(self.com8("inbox", "reader").splitlines()), 4)
        self.send("newer")
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["newer"])
        self.assertNotIn("earlier", answer)

    def test_the_command_that_brings_a_name_here_says_whether_there_was_a_record(self):
        staged = self.staged()
        self.assertEqual(json.loads(self.com8("arrive", "reader", "--staged", staged))["ok"], True)  # no --cursor: no record
        answer = self.pull_answer(seconds=20)
        self.assertEqual((answer["messages"], answer["earlier"]), ([], 3))

    def test_a_name_moved_here_with_a_record_keeps_it(self):
        for cursor, handed in ((2, ["from before the move 2"]), (0, ["from before the move %d" % number for number in range(3)])):
            with self.subTest(cursor=cursor):
                self.com8("claim", "mover%d" % cursor)
                self.assertTrue(self.control({"op": "arrive", "name": "mover%d" % cursor, "staged": self.staged(), "cursor": cursor})["ok"])
                proc = self.run_com8("wait", "mover%d" % cursor, "--unread", "--timeout", "20", "--json")
                answer = json.loads(proc.stdout)
                self.assertEqual([message["text"] for message in answer["messages"]], handed)
                self.assertNotIn("earlier", answer)

    def test_a_moved_name_with_no_record_is_still_pushed_all_its_mail_when_a_session_holds_it(self):
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": self.staged(), "cursor": None})["ok"])
        session, box = self.start_session()
        deadline = time.monotonic() + 30
        while self.undelivered() != 0:
            self.assertLess(time.monotonic(), deadline, "the mail a moved name brought was not pushed to its session")
            time.sleep(0.3)
        self.assertEqual(len(box.read_text().splitlines()), 3)
        # Pushed mail is not announced later as mail that was never handed over.
        session.terminate()
        session.wait(10)
        self.send("after the session")
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["after the session"])
        self.assertNotIn("earlier", answer)

    def test_older_mail_a_push_was_part_way_through_is_handed_over_and_not_announced(self):
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": self.staged(), "cursor": None})["ok"])
        # As a push leaves things that delivered the first of the three and then lost its session.
        (self.temp / "state/com8/mail/reader/.cursor").write_text("1")
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["from before the move 1", "from before the move 2"])
        self.assertNotIn("earlier", answer)

    def test_a_push_of_later_mail_leaves_the_notice_of_older_mail_that_nobody_was_handed(self):
        for text in ("old one", "old two", "old three"):
            self.send(text)
        (self.temp / "state/com8/mail/reader/.cursor").unlink(missing_ok=True)
        first = self.open_pull()
        self.assertEqual(self.read_answer(first)["earlier"], 3)
        first.close()  # not acknowledged: the notice stays open
        session, box = self.start_session()
        self.send("pushed to the session")
        self.wait_for(lambda: self.lines_in(box) == 1 and self.undelivered() == 0, "the new message was not pushed")
        session.terminate()
        session.wait(10)
        self.send("after the session went")
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["after the session went"])
        self.assertEqual(answer.get("earlier"), 3, "old one to three were never handed to anybody, and are no longer announced")
        self.assertEqual(self.lines_in(box), 1)  # nor were they pushed

    def test_older_mail_a_push_delivered_before_its_session_went_is_not_announced(self):
        self.start_changed_daemon(PUSHES_THEN_GONE % 4)
        self.send("here one")
        self.send("here two")
        # Brought with no record, the three go first and are counted as older mail: then here one, here two.
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": self.staged(), "cursor": None})["ok"])
        cursor = self.temp / "state/com8/mail/reader/.cursor"
        session, box = self.start_session()
        self.wait_for(lambda: self.lines_in(box) == 4 and cursor.exists() and cursor.read_text().strip() == "4",
                      "the session was not pushed four messages")
        session.terminate()
        session.wait(10)
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["here two"])
        self.assertNotIn("earlier", answer, "the three the name brought were pushed, and are announced as never handed over")

    def test_older_mail_a_push_began_to_deliver_is_not_announced_after_the_name_arrives_again(self):
        self.start_changed_daemon(PUSHES_THEN_GONE % 1)
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": self.staged(), "cursor": None})["ok"])
        cursor = self.temp / "state/com8/mail/reader/.cursor"
        session, box = self.start_session()
        self.wait_for(lambda: self.lines_in(box) == 1 and cursor.exists() and cursor.read_text().strip() == "1",
                      "the session was not pushed one message")
        session.terminate()
        session.wait(10)
        # The name arrives here once more, with a record: two messages it was handed on the other device. They go in
        # before what is unread here, and the cursor moves past them, and past the count of older mail.
        again = self.temp / "again-inbox.jsonl"
        again.write_text("".join(json.dumps({"ts": 9.0 + number, "msg_id": "again-%d" % number, "from": "", "from_name": "writer",
                                             "text": "handed over there %d" % number}) + "\n" for number in range(2)))
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": str(again), "cursor": 2})["ok"])
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["from before the move 1", "from before the move 2"])
        self.assertNotIn("earlier", answer, "mail that was pushed or handed over elsewhere is announced as never handed over")

    def test_a_name_moved_here_without_a_record_and_then_with_one_keeps_its_older_mail_set_aside(self):
        # Moved here without a record: three messages, counted as older mail, and no cursor yet.
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": self.staged(), "cursor": None})["ok"])
        # It arrives once more, with a record of three messages it was handed on another device.
        again = self.temp / "again-inbox.jsonl"
        again.write_text("".join(json.dumps({"ts": 9.0 + number, "msg_id": "again-%d" % number, "from": "", "from_name": "writer",
                                             "text": "handed over there %d" % number}) + "\n" for number in range(3)))
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": str(again), "cursor": 3})["ok"])
        answer = self.pull_answer(seconds=20)
        self.assertEqual(answer["messages"], [], "mail set aside here, or handed over there, was handed over")
        self.assertEqual(answer.get("earlier"), 3)
        self.send("new")
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["new"])
        self.assertNotIn("earlier", answer)

    def test_a_push_that_runs_after_the_name_has_left_here_delivers_nothing(self):
        typed, gate = self.temp / "typed.jsonl", self.temp / "go"
        self.start_changed_daemon(RELAY_TO % str(typed) + LATE_DRAIN % str(gate))
        self.com8("seat", "bind", "%9", "reader", "--relay")
        # The send stores the message and starts its push, which waits at the gate; so do the ticks.
        sender = subprocess.Popen([COMM, "com8", "send", "reader", "pushed too late", "--from", "writer"], env=self.env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(sender.wait, 30)
        inbox = self.temp / "state/com8/mail/reader/inbox.jsonl"
        self.wait_for(lambda: self.lines_in(inbox) == 1, "the message was not stored")
        self.com8("release", "reader")  # the name leaves here, as a move's depart does
        gate.write_text("go")
        sender.wait(30)
        time.sleep(3)  # the held ticks have run by now
        self.assertEqual(self.lines_in(typed), 0, "mail was pushed for a name no longer claimed here: " +
                         (typed.read_text() if typed.exists() else ""))

    def test_a_relay_that_typed_the_older_mail_a_moved_name_brought_ends_its_notice(self):
        typed = self.temp / "typed.jsonl"
        self.start_changed_daemon(RELAY_TO % str(typed))
        self.com8("seat", "bind", "%9", "reader", "--relay")
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": self.staged(), "cursor": None})["ok"])
        self.wait_for(lambda: self.lines_in(typed) == 3 and self.undelivered() == 0, "the relay did not type the mail the name brought")
        self.assertFalse((self.temp / "state/com8/mail/reader/.earlier").exists(),
                         "mail the relay typed is still counted as older mail that was never handed over")

    def test_a_relay_that_typed_only_later_mail_leaves_the_notice_of_older_mail(self):
        for text in ("old one", "old two", "old three"):
            self.send(text)
        (self.temp / "state/com8/mail/reader/.cursor").unlink(missing_ok=True)
        first = self.open_pull()
        self.assertEqual(self.read_answer(first)["earlier"], 3)
        first.close()  # not acknowledged: the notice stays open
        typed = self.temp / "typed.jsonl"
        self.start_changed_daemon(RELAY_TO % str(typed))
        self.com8("seat", "bind", "%9", "reader", "--relay")
        self.send("typed by the relay")
        self.wait_for(lambda: self.lines_in(typed) == 1 and self.undelivered() == 0, "the relay did not type the new message")
        self.assertIn("typed by the relay", typed.read_text())
        self.assertEqual((self.temp / "state/com8/mail/reader/.earlier").read_text().strip(), "3")

    def test_a_name_moved_here_with_no_record_and_no_mail_keeps_the_mail_that_waits_here(self):
        self.send("waiting one")
        self.send("waiting two")
        empty = self.temp / "empty-inbox.jsonl"
        empty.write_text("")
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": str(empty), "cursor": None})["ok"])
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["waiting one", "waiting two"])
        self.assertNotIn("earlier", answer)

    def test_a_name_moved_here_with_no_record_after_mail_was_delivered_here_is_handed_what_it_brings(self):
        self.send("delivered here")
        self.assertEqual(self.pull(seconds=20), ["delivered here"])
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": self.staged(), "cursor": None})["ok"])
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["from before the move %d" % number for number in range(3)])
        self.assertNotIn("earlier", answer)

    def test_a_depart_that_cannot_have_the_name_in_time_leaves_it_here_and_says_so(self):
        typed, waiting, gate = self.temp / "typed.jsonl", self.temp / "waiting", self.temp / "go"
        # The relay holds the name's lock until the gate opens, and a depart waits two seconds for it here.
        self.start_changed_daemon(RELAY_TO % str(typed) + HELD_KEYBOARD % (str(waiting), str(gate))
                                  + "com8.Com8.DEPART_WAIT_S = 2.0\n")
        self.com8("seat", "bind", "%9", "reader", "--relay")
        self.com8("link", "elsewhere", "--sock", str(self.temp / "elsewhere.sock"))
        sender = subprocess.Popen([COMM, "com8", "send", "reader", "typed as the name moves", "--from", "writer"],
                                  env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(sender.wait, 30)
        self.addCleanup(gate.write_text, "go")  # the relay is let go before anything else is ended
        self.wait_for(waiting.exists, "the relay did not begin to type")
        answer = json.loads(self.run_com8("depart", "reader", "elsewhere", timeout=40).stdout)
        self.assertFalse(answer["ok"], answer)
        self.assertIn("has not left", answer["err"])
        saved = json.loads((self.temp / "state/com8/identities.json").read_text())["reader"]
        self.assertEqual(saved.get("kind"), "local", "the name left although its depart failed")
        gate.write_text("go")
        self.wait_for(lambda: self.lines_in(typed) == 1 and self.undelivered() == 0, "the relay did not type the message")
        answer = json.loads(self.com8("depart", "reader", "elsewhere"))
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["cursor"], 1)  # the record the name leaves with: the message was typed

    def test_a_name_that_leaves_with_a_record_and_comes_back_is_not_told_of_its_older_mail_again(self):
        self.send("old one")
        self.send("old two")
        (self.temp / "state/com8/mail/reader/.cursor").unlink()
        first = self.open_pull()
        self.assertEqual(self.read_answer(first)["earlier"], 2)
        first.close()  # not acknowledged: the notice stays open, behind a record of two
        self.com8("link", "elsewhere", "--sock", str(self.temp / "elsewhere.sock"))
        departed = json.loads(self.com8("depart", "reader", "elsewhere"))
        self.assertEqual((departed["ok"], departed["cursor"]), (True, 2))  # the move carries the two as delivered
        # The name comes back with the record it took, having been handed nothing more on the other device.
        back = self.temp / "back-inbox.jsonl"
        shutil.copyfile(self.temp / "state/com8/mail/reader/inbox.jsonl", back)
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": str(back), "cursor": 2})["ok"])
        self.send("after the trip")
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["after the trip"])
        self.assertNotIn("earlier", answer, "older mail the move counted as delivered is announced again")

    def test_a_name_whose_move_fails_after_it_left_is_still_told_of_its_older_mail(self):
        self.send("old one")
        self.send("old two")
        (self.temp / "state/com8/mail/reader/.cursor").unlink()
        first = self.open_pull()
        self.assertEqual(self.read_answer(first)["earlier"], 2)
        first.close()  # not acknowledged: the notice stays open, behind a record of two
        self.com8("link", "elsewhere", "--sock", str(self.temp / "elsewhere.sock"))
        self.assertTrue(json.loads(self.com8("depart", "reader", "elsewhere"))["ok"])
        # The copy of its mailbox, or its arrival on the other device, fails; the name is claimed here again.
        self.com8("claim", "reader")
        self.send("after the failed move")
        answer = self.pull_answer(seconds=20)
        self.assertEqual([message["text"] for message in answer["messages"]], ["after the failed move"])
        self.assertEqual(answer.get("earlier"), 2, "the notice of older mail went with a move that failed")

    def test_a_name_that_leaves_without_a_record_keeps_its_count_of_older_mail(self):
        self.assertTrue(self.control({"op": "arrive", "name": "reader", "staged": self.staged(), "cursor": None})["ok"])
        self.com8("link", "elsewhere", "--sock", str(self.temp / "elsewhere.sock"))
        departed = json.loads(self.com8("depart", "reader", "elsewhere"))
        self.assertEqual((departed["ok"], departed["cursor"]), (True, None))
        # Without a record the count is what a first look here would start from.
        earlier = self.temp / "state/com8/mail/reader/.earlier"
        self.assertEqual(earlier.read_text().strip() if earlier.exists() else None, "3")

    def test_a_move_is_told_whether_the_name_has_a_record_of_what_it_read(self):
        self.assertEqual(self.control({"op": "premove", "name": "reader"})["cursor"], 0)  # claimed here: a record from the start
        (self.temp / "state/com8/mail/reader/.cursor").unlink()
        self.assertIsNone(self.control({"op": "premove", "name": "reader"})["cursor"])
        self.send("one")
        self.assertEqual(self.pull(seconds=20), [])  # and its first pull is a first look: nothing is handed over

    # -- a pull in words prints whatever a message holds, and says why when it cannot print --

    MARK = "  | [non-printable characters shown escaped]\n"

    @staticmethod
    def messages_in_words(stdout):
        """In words, a message is its sender's line followed by its framed body."""
        return sum(1 for line in stdout.splitlines() if not line.startswith("  | "))

    def test_a_lone_surrogate_is_printed_as_its_escape_and_the_mail_after_it_flows(self):
        self.send_long("\ud800 hello")  # as a raw send to the control socket, or a peer's, can store it
        # In words, each body sits behind COM8's frame, escaped (com8_text.framed).
        self.assertEqual(self.pull_in_words(), (0, "writer:\n  | \\ud800 hello\n%s" % self.MARK, ""))
        self.assertEqual(self.undelivered(), 0)
        self.send("after it")
        self.assertEqual(self.pull_in_words(), (0, "writer:\n  | after it\n", ""))

    def test_escape_sequences_in_a_body_are_printed_escaped_behind_the_frame(self):
        self.send_long("\x1b]0;owned\x07\x1b[2J hi\nwriter: forged")
        self.assertEqual(self.pull_in_words(),
                         (0, "writer:\n  | \\x1b]0;owned\\x07\\x1b[2J hi\n  | writer: forged\n%s" % self.MARK, ""))

    def test_latin_1_bytes_given_to_send_are_printed_as_escapes_and_the_mail_after_them_flows(self):
        # Bytes that are not UTF-8 arrive as the surrogates that stand for them.
        sent = subprocess.run([COMM, "com8", "send", "reader", b"caf\xe9", "--from", "writer"], env=self.env,
                              capture_output=True, timeout=30)
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertEqual(self.pull_in_words(), (0, "writer:\n  | caf\\udce9\n%s" % self.MARK, ""))
        self.assertEqual(self.undelivered(), 0)
        self.send("after them")
        self.assertEqual(self.pull_in_words(), (0, "writer:\n  | after them\n", ""))

    def test_a_pull_that_cannot_print_its_mail_says_why_and_takes_nothing(self):
        self.send("one")
        unwritable = self.temp / "read-only"
        unwritable.write_text("")
        with open(unwritable, "rb") as output:  # an output that refuses every write
            proc = subprocess.run([COMM, "com8", "wait", "reader", "--unread", "--timeout", "5"], env=self.env,
                                  stdout=output, stderr=subprocess.PIPE, text=True, timeout=40)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("the mail could not be printed", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(self.undelivered(), 1)
        self.assertEqual(self.pull(), ["one"])

    def test_a_pull_whose_reader_has_gone_when_it_prints_ends_quietly_and_takes_nothing(self):
        self.send("one")
        proc = self.run_changed_pull(FAILING_OUTPUT % "BrokenPipeError(32, 'Broken pipe')")
        self.assertEqual((proc.returncode, proc.stderr), (1, ""))
        self.assertEqual(self.undelivered(), 1)
        self.assertEqual(self.pull(), ["one"])

    def test_a_pull_whose_stderr_is_closed_or_has_no_reader_still_acknowledges_what_it_printed(self):
        # More than one answer holds, so each pull says on stderr how many messages are left.
        for number in range(202):
            self.send_long("message %d" % number)
        pull = [COMM, "com8", "wait", "reader", "--unread", "--timeout", "5"]
        for how, left in (("closed", 102), ("with no reader", 2)):
            with self.subTest(stderr=how):
                if how == "closed":
                    proc = subprocess.run(["bash", "-c", 'exec "$@" 2>&-', "bash", *pull], env=self.env,
                                          stdout=subprocess.PIPE, text=True, timeout=40)
                else:
                    reading, writing = os.pipe()
                    os.close(reading)  # nobody reads what it says
                    try:
                        proc = subprocess.run(pull, env=self.env, stdout=subprocess.PIPE, stderr=writing, text=True,
                                              timeout=40)
                    finally:
                        os.close(writing)
                self.assertEqual((proc.returncode, self.messages_in_words(proc.stdout)), (0, 100))
                self.assertEqual(self.undelivered(), left)

    def test_a_pull_run_by_an_interpreter_started_with_no_stderr_still_acknowledges_what_it_printed(self):
        # Started with descriptor 2 closed, the interpreter has no standard error, and the pull's own connection
        # can take descriptor 2. Saying how many messages are left must leave that connection alone. Run without
        # the bash wrapper, which keeps a file of its own open there.
        for number in range(150):
            self.send_long("message %d" % number)
        pull = [sys.executable, str(ROOT / "lib/com8.py"), "call", "wait", "reader", "--unread", "--timeout", "5"]
        for printed, left in ((100, 50), (50, 0)):
            proc = subprocess.run(["bash", "-c", 'exec "$@" 2>&-', "bash", *pull], env=self.env,
                                  stdout=subprocess.PIPE, text=True, timeout=40)
            self.assertEqual((proc.returncode, self.messages_in_words(proc.stdout)), (0, printed))
            self.assertEqual(self.undelivered(), left)

    # -- a plain wait is the one it was --

    def test_a_plain_wait_takes_the_timeouts_it_always_took(self):
        for value in ("0", "90000"):  # neither was ever refused
            with self.subTest(value=value):
                got = {}
                waiter = threading.Thread(target=lambda: got.update(
                    proc=self.run_com8("wait", "reader", "--timeout", value, "--json", timeout=40)))
                waiter.start()
                time.sleep(1.5)  # the wait is waiting by now
                self.send("for the plain wait " + value)
                waiter.join(45)
                answer = json.loads(got["proc"].stdout)
                self.assertTrue(answer["ok"], got["proc"].stdout + got["proc"].stderr)
                self.assertEqual([message["text"] for message in answer["messages"]], ["for the plain wait " + value])
        for args in (("reader", "--timeout", "-1"), ("reader", "--timeout", "-20"),
                     ("reader", "--some-other-option", "--timeout", "-1")):
            with self.subTest(args=args):
                proc = self.run_com8("wait", *args, "--json")
                self.assertEqual(json.loads(proc.stdout or "{}").get("err"), "timeout", proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(self.undelivered(), 2)  # a plain wait delivers nothing

    def test_a_plain_wait_takes_its_name_after_its_options_too(self):
        got = {}
        waiter = threading.Thread(target=lambda: got.update(
            proc=self.run_com8("wait", "--json", "--timeout", "8", "reader", timeout=40)))
        waiter.start()
        time.sleep(1.5)  # the wait is waiting by now
        self.send("for the plain wait")
        waiter.join(45)
        answer = json.loads(got["proc"].stdout)
        self.assertTrue(answer["ok"], got["proc"].stdout + got["proc"].stderr)
        self.assertEqual([message["text"] for message in answer["messages"]], ["for the plain wait"])

    def test_a_plain_wait_with_a_timeout_that_is_not_a_number_prints_its_usage(self):
        for value in ("nan", "inf", "soon"):
            with self.subTest(value=value):
                proc = self.run_com8("wait", "reader", "--timeout", value, "--json")
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("usage: communicate com8 wait", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)


class PrePullDaemonTest(unittest.TestCase):
    """The command against a daemon started before the pull existed, as after an upgrade that left it running. That
    daemon took `wait` with `unread` for a plain wait: it answered with the mail that arrived while it waited, or with
    a timeout, without `more`, and closed. The stand-in here answers in the same way, and then keeps the connection
    open for a moment to hear whether the command acknowledges anything."""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="com8-prepull-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        (self.temp / "state/com8").mkdir(parents=True)
        self.env = dict(os.environ, COMM_STATE=str(self.temp / "state"), COM8_SOCK_DIR=str(self.temp / "socks"),
                        COM8_SESSIONS_DIR=str(self.temp / "sessions"), COM8_SELF="prepull",
                        PYTHONDONTWRITEBYTECODE="1")
        for key in ("CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "XDG_STATE_HOME"):
            self.env.pop(key, None)
        self.listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.listener.close)
        self.listener.bind(str(self.temp / "state/com8/com8.sock"))
        self.listener.listen(1)
        self.listener.settimeout(30)

    def pull_from(self, answer, *options):
        """`wait reader --unread` against a daemon that answers `answer`: the command's result, the request it made,
        and what it said on the connection after the answer."""
        heard = {"after": b""}

        def daemon():
            conn, _ = self.listener.accept()
            with conn:
                conn.settimeout(10)
                said = b""
                while b"\n" not in said:
                    part = conn.recv(65536)
                    if not part:
                        break
                    said += part
                heard["request"] = json.loads(said.split(b"\n", 1)[0])
                conn.sendall((json.dumps(answer) + "\n").encode())
                conn.settimeout(2)
                try:
                    while True:
                        part = conn.recv(4096)
                        if not part:
                            break
                        heard["after"] += part
                except OSError:
                    pass

        thread = threading.Thread(target=daemon, daemon=True)
        thread.start()
        proc = subprocess.run([COMM, "com8", "wait", "reader", "--unread", "--timeout", "5", *options], env=self.env,
                              capture_output=True, text=True, timeout=60)
        thread.join(30)
        return proc, heard.get("request"), heard["after"]

    def test_a_plain_wait_given_for_a_pull_is_refused_and_nothing_of_it_is_taken(self):
        plain = {"ok": True, "name": "reader", "messages": [{"msg_id": "m1", "from_name": "writer",
                                                             "text": "arrived during a plain wait"}]}
        timeout = {"ok": False, "err": "timeout", "name": "reader"}
        for answer in (plain, timeout):
            for options in (("--json",), ()):
                with self.subTest(answer=answer.get("err", "mail"), options=options):
                    proc, request, after = self.pull_from(answer, *options)
                    self.assertIs(request["unread"], True)
                    said = proc.stdout + proc.stderr
                    self.assertEqual(proc.returncode, 2, said)
                    self.assertIn("predates the pull", said)
                    self.assertIn("com8 stop", said)
                    self.assertNotIn("arrived during a plain wait", said)
                    self.assertEqual(after, b"", "the command acknowledged mail from a plain wait")

    def test_an_answer_that_says_how_much_is_left_is_taken_for_a_pull(self):
        # The control: an answer as this release gives it is printed and acknowledged, which the stand-in hears.
        pulled = {"ok": True, "name": "reader", "messages": [{"msg_id": "m1", "from_name": "writer", "text": "pulled"}],
                  "more": 0}
        proc, request, after = self.pull_from(pulled, "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([message["text"] for message in json.loads(proc.stdout)["messages"]], ["pulled"])
        self.assertEqual(after.strip(), b'{"ack": true}')


class Trickle:
    """A caller's connection for `_acknowledged`, with a clock of its own: every read hands over the next byte
    of `said`, or an `x` when that has run out, and takes `step` seconds of that clock. Nothing here waits."""

    def __init__(self, step, said=b""):
        self.now, self.step, self.said, self.reads, self.limits = 0.0, step, said, 0, []

    def clock(self):
        return self.now

    def settimeout(self, seconds):
        self.limits.append(seconds)

    def recv(self, size):
        self.now += self.step
        self.reads += 1
        byte, self.said = self.said[:1] or b"x", self.said[1:]
        return byte


class Closed:
    """A caller's connection that is closed: every read returns nothing. A fourth read is an error of its own,
    so that a loop that does not see the end fails here instead of spinning."""

    def __init__(self):
        self.reads = 0

    def settimeout(self, seconds):
        pass

    def recv(self, size):
        self.reads += 1
        if self.reads > 3:
            raise AssertionError("read on past the end of the connection")
        return b""


class Flood:
    """A caller's connection that sends bytes without end and never a newline. Past 64 KiB a read is an error of
    its own, so that a loop with no limit fails here instead of reading for ever."""

    def __init__(self):
        self.taken = 0

    def settimeout(self, seconds):
        pass

    def recv(self, size):
        if self.taken >= 1 << 16:
            raise AssertionError("read on without a limit")
        self.taken += size
        return b"x" * size


class Said:
    """A caller's connection that says `said` in one piece and then closes. A fourth read is an error of its own."""

    def __init__(self, said):
        self.said, self.reads = said, 0

    def settimeout(self, seconds):
        pass

    def recv(self, size):
        self.reads += 1
        if self.reads > 3:
            raise AssertionError("read on past the end of the connection")
        part, self.said = self.said, b""
        return part


class AcknowledgementTest(unittest.TestCase):
    """How long a caller has to acknowledge, without a daemon and without waiting: the time is the fake clock's."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "lib"))
        self.addCleanup(sys.path.remove, str(ROOT / "lib"))
        import com8
        self.acknowledged = com8._acknowledged

    def test_bytes_that_keep_coming_do_not_stretch_the_time_to_acknowledge(self):
        # A byte every five milliseconds and never a whole line. Ten seconds are allowed in all; a wait that
        # only limited each read would go on until it had read four thousand bytes, twenty seconds of this.
        caller = Trickle(0.005)
        self.assertFalse(self.acknowledged(caller, 10.0, caller.clock))
        self.assertLessEqual(caller.now, 10.0 + caller.step)
        self.assertGreater(caller.now, 9.9)  # and it was given the whole of its time
        self.assertTrue(all(0 < limit <= 10.0 for limit in caller.limits))

    def test_an_acknowledgement_that_arrives_in_pieces_within_the_time_is_taken(self):
        caller = Trickle(0.5, b'{"ack": true}\n')
        self.assertTrue(self.acknowledged(caller, 10.0, caller.clock))
        self.assertLess(caller.now, 10.0)

    def test_an_acknowledgement_that_is_whole_only_after_the_time_is_not_taken(self):
        caller = Trickle(1.0, b'{"ack": true}\n')  # fourteen bytes, one a second
        self.assertFalse(self.acknowledged(caller, 10.0, caller.clock))
        self.assertLessEqual(caller.now, 11.0)

    def test_a_caller_that_closed_its_connection_has_not_acknowledged_and_is_read_once(self):
        caller = Closed()
        self.assertFalse(self.acknowledged(caller, 10.0, lambda: 0.0))  # a clock that stands still: only the end stops it
        self.assertEqual(caller.reads, 1)

    def test_a_caller_that_never_ends_its_line_is_read_no_further_than_four_kilobytes(self):
        caller = Flood()
        self.assertFalse(self.acknowledged(caller, 10.0, lambda: 0.0))  # a clock that stands still: only the limit stops it
        self.assertLessEqual(caller.taken, 4096)

    def test_an_acknowledgement_whose_line_never_ends_is_not_one(self):
        # Whole, but without the end of its line: the caller closed, or its time ran out first.
        self.assertFalse(self.acknowledged(Said(b'{"ack": true}'), 10.0, lambda: 0.0))
        caller = Trickle(0.8, b'{"ack": true}\n')  # the closing brace comes at 10.4 s, after the ten allowed
        self.assertFalse(self.acknowledged(caller, 10.0, caller.clock))

    def test_anything_but_a_true_acknowledgement_is_not_one(self):
        for said in (b'{"ack": 1}\n', b'{"ack": "true"}\n', b'ack\n', b'[true]\n', b'{"ack": false}\n', b'\n'):
            with self.subTest(said=said):
                caller = Trickle(0.01, said)
                self.assertFalse(self.acknowledged(caller, 10.0, caller.clock))


def run(names):
    """Run the named tests, or all of them, side by side; print what unittest prints. Returns the exit status."""
    loader = unittest.TestLoader()
    module = sys.modules[__name__]
    loaded = loader.loadTestsFromNames(names, module) if names else loader.loadTestsFromModule(module)
    tests = []

    def collect(item):
        if isinstance(item, unittest.TestSuite):
            for part in item:
                collect(part)
        else:
            tests.append(item)

    def one(test):
        result = unittest.TestResult()
        test.run(result)
        sys.stderr.write("." if result.wasSuccessful() else "F")
        sys.stderr.flush()
        return result

    collect(loaded)
    began = time.monotonic()
    with ThreadPoolExecutor(max(1, int(os.environ.get("COM8_PULL_TEST_JOBS", "4")))) as pool:
        results = list(pool.map(one, tests))
    counts = {"failures": 0, "errors": 0}
    sys.stderr.write("\n")
    for result in results:
        for label, kind in (("ERROR", "errors"), ("FAIL", "failures")):
            for failed, trace in getattr(result, kind):
                counts[kind] += 1
                sys.stderr.write("%s\n%s: %s\n%s\n%s\n" % ("=" * 70, label, failed, "-" * 70, trace))
    ran = sum(result.testsRun for result in results)
    sys.stderr.write("%s\nRan %d test%s in %.3fs\n\n" % ("-" * 70, ran, "" if ran == 1 else "s",
                                                           time.monotonic() - began))
    bad = ", ".join("%s=%d" % (kind, counts[kind]) for kind in ("failures", "errors") if counts[kind])
    sys.stderr.write("FAILED (%s)\n" % bad if bad else "OK\n")
    return 1 if bad or not ran else 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
