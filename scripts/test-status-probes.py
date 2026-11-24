#!/usr/bin/env python3
"""`com8 status` asks about its sockets side by side: a handful of identities costs it one wait, not one each.

A socket that is live costs a probe its whole wait, a third of a second. One after another, a status with five
identities waited six times that. Side by side it is one wait for every eight sockets: at most eight are asked
side by side at the same time, however many callers there are, with the same wait on each and the answers in
the order they were asked for.

Real sockets and a real isolated daemon; no session of a client, no seat and no network.
"""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.dont_write_bytecode = True
import com8  # noqa: E402

COMM = str(ROOT / "bin/communicate")
PEER = str(ROOT / "lib/cc_peer.py")
WAIT = 0.35  # what one probe waits on a live socket


class Lines:
    """Listeners that keep every connection open until the other side closes it, or for `keep` seconds, and
    record how many were open at the same time and how long each stayed open."""

    def __init__(self, folder, count, keep=None):
        self.keep, self.lock = keep, threading.Lock()
        self.open = self.most = 0
        self.held, self.paths, self.servers = [], [], []
        for number in range(count):
            path = os.path.join(folder, "line%d.sock" % number)
            server = socket.socket(socket.AF_UNIX)
            server.bind(path)
            server.listen(64)
            self.paths.append(path)
            self.servers.append(server)
            threading.Thread(target=self.accept, args=(server,), daemon=True).start()

    def accept(self, server):
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return  # closed by the test
            threading.Thread(target=self.hold, args=(conn,), daemon=True).start()

    def hold(self, conn):
        began = time.monotonic()
        with self.lock:
            self.open += 1
            self.most = max(self.most, self.open)
        try:
            conn.settimeout(self.keep)
            try:
                conn.recv(1)  # returns when the prober hangs up
            except OSError:
                pass  # kept for `keep` seconds, then closed from this side
        finally:
            conn.close()
            with self.lock:
                self.open -= 1
                self.held.append(time.monotonic() - began)

    def close(self):
        for server in self.servers:
            server.close()


class ProbeManyTest(unittest.TestCase):
    def setUp(self):
        # Unix socket paths are short, so the fixture sits directly under /tmp as the other suites do.
        self.temp = tempfile.mkdtemp(prefix="com8-probes-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)

    def watch_probes(self):
        """Count and time the probes where they are made. A listener learns that a line was closed a moment
        after the next probe has begun, and starts its own clock late, so what it sees is neither exact."""
        single, lock = com8.probe, threading.Lock()
        seen = {"now": 0, "most": 0, "took": []}

        def watched(path, timeout=WAIT):
            with lock:
                seen["now"] += 1
                seen["most"] = max(seen["most"], seen["now"])
            began = time.monotonic()
            try:
                return single(path, timeout)
            finally:
                with lock:
                    seen["now"] -= 1
                    seen["took"].append(time.monotonic() - began)
        com8.probe = watched
        self.addCleanup(setattr, com8, "probe", single)
        return seen

    def lines(self, count, keep=None):
        lines = Lines(self.temp, count, keep)
        self.addCleanup(lines.close)
        return lines

    def test_live_sockets_are_asked_about_in_about_one_wait(self):
        lines = self.lines(6)
        began = time.monotonic()
        answers = com8.probe_many(lines.paths)
        took = time.monotonic() - began
        self.assertEqual(list(answers.values()), ["live"] * 6)
        self.assertLess(took, 3 * WAIT, "six live sockets took %.2f s; one after another is %.2f s" % (took, 6 * WAIT))

    def test_the_answers_are_in_the_order_asked_whatever_finishes_first(self):
        lines = self.lines(3)
        nothing = [os.path.join(self.temp, "nothing%d.sock" % number) for number in range(3)]
        # A dead socket answers at once and a live one after the wait, so they finish in another order than this.
        asked = [lines.paths[0], nothing[0], lines.paths[1], nothing[1], nothing[2], lines.paths[2], lines.paths[0]]
        for _ in range(3):
            answers = com8.probe_many(asked)
            self.assertEqual(list(answers), asked[:6])  # each socket once, where it was first asked for
            self.assertEqual(list(answers.values()), ["live", "dead", "live", "dead", "dead", "live"])

    def test_no_more_than_eight_sockets_are_asked_at_the_same_time(self):
        lines = self.lines(20)
        running = self.watch_probes()
        began = time.monotonic()
        answers = com8.probe_many(lines.paths)
        took = time.monotonic() - began
        self.assertEqual(list(answers.values()), ["live"] * 20)
        self.assertLessEqual(running["most"], 8)
        self.assertGreaterEqual(running["most"], 4, "the sockets were asked one after another")
        self.assertLess(took, 10 * WAIT, "twenty live sockets took %.2f s; one after another is %.2f s" % (took, 20 * WAIT))

    def test_several_callers_at_once_share_the_eight(self):
        lines = self.lines(32)
        running = self.watch_probes()
        answers = [None, None]

        def ask(which):
            answers[which] = com8.probe_many(lines.paths[which * 16:which * 16 + 16])
        callers = [threading.Thread(target=ask, args=(which,)) for which in (0, 1)]
        for caller in callers:
            caller.start()
        for caller in callers:
            caller.join(30)
        self.assertEqual([list(answer.values()) for answer in answers], [["live"] * 16] * 2)
        self.assertLessEqual(running["most"], 8)

    def test_each_socket_is_waited_on_as_long_as_by_a_single_probe(self):
        lines = self.lines(8)
        probes = self.watch_probes()
        com8.probe_many(lines.paths)
        self.assertEqual(com8.probe(lines.paths[0]), "live")
        # Eight side by side and one alone: a live socket costs each probe its whole wait. A loaded machine can
        # make a probe take longer than that, never less.
        self.assertEqual(len(probes["took"]), 9)
        for took in probes["took"]:
            self.assertGreaterEqual(took, WAIT - 0.01)

    def test_a_listener_that_keeps_an_idle_line_a_quarter_second_past_the_wait_is_still_live(self):
        # A coarse guard: it fails if asking side by side holds a prober up between its connect and its read for
        # a quarter of a second or more. A finer margin cannot be a test, since any machine can stall that long;
        # the fifty milliseconds the stand-in listeners once left were measured by hand instead.
        lines = self.lines(16, keep=WAIT + 0.25)
        for _ in range(3):
            self.assertEqual(list(com8.probe_many(lines.paths).values()), ["live"] * 16)

    def test_a_socket_asked_for_more_than_once_is_probed_once(self):
        lines = self.lines(2)
        com8.probe_many([lines.paths[0], lines.paths[1], lines.paths[0], lines.paths[0]])
        time.sleep(0.5)  # a second probe of either would have been counted by now
        self.assertEqual(len(lines.held), 2)

    def test_one_socket_or_none_needs_no_helpers(self):
        lines = self.lines(1)
        self.assertEqual(com8.probe_many([]), {})
        self.assertEqual(com8.probe_many([lines.paths[0]]), {lines.paths[0]: "live"})
        self.assertEqual(com8.probe_many([os.path.join(self.temp, "nothing.sock")]),
                         {os.path.join(self.temp, "nothing.sock"): "dead"})


class StatusTest(unittest.TestCase):
    NAMES = ("ada", "bob", "cyd", "dee", "eve", "fay")

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="com8-probes-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.env = dict(os.environ, COMM_STATE=str(self.temp / "state"), COM8_SOCK_DIR=str(self.temp / "socks"),
                        COM8_SESSIONS_DIR=str(self.temp / "sessions"), COM8_SELF="probehost", COM8_TICK="1",
                        COM8_TMUX_SOCKET="com8-probes-" + self.temp.name, PYTHONDONTWRITEBYTECODE="1")
        for key in ("CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "XDG_STATE_HOME"):
            self.env.pop(key, None)
        (self.temp / "sessions").mkdir()
        self.addCleanup(self.stop_daemon)  # before the start: a start that fails half way may have left one
        self.com8("start")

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
                    os.kill(daemon, 9)  # it did not stop when asked
                except OSError:
                    pass  # it went just now
                break
            time.sleep(0.05)

    def com8(self, *args):
        proc = subprocess.run([COMM, "com8", *args], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        return proc.stdout

    def status(self):
        """One status straight from the control socket, and how long the daemon took over it."""
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(60)
            conn.connect(str(self.temp / "state/com8/com8.sock"))
            began = time.monotonic()
            conn.sendall(b'{"op": "status"}\n')
            conn.shutdown(socket.SHUT_WR)
            parts = []
            while True:
                part = conn.recv(1 << 16)
                if not part:
                    break
                parts.append(part)
            took = time.monotonic() - began
        return json.loads(b"".join(parts).decode()), took

    def quickest(self, times=3):
        return min(self.status()[1] for _ in range(times))

    def session(self, name):
        """A stand-in session for `name`: a listener with a session record, as a client's session has."""
        path = str(self.temp / "socks" / ("session-%s.sock" % name))
        listener = subprocess.Popen([sys.executable, PEER, "mailbox", "--socket", path, "--name", name,
                                     "--sessions-dir", str(self.temp / "sessions"),
                                     "--mailbox", str(self.temp / ("box-%s.jsonl" % name))],
                                    env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.end, listener)
        deadline = time.monotonic() + 20
        while not (self.temp / "sessions" / ("%d.json" % listener.pid)).exists():
            self.assertLess(time.monotonic(), deadline, "the stand-in session did not start")
            time.sleep(0.05)
        return path

    def end(self, listener):
        listener.terminate()  # this test's own child, by its handle
        try:
            listener.wait(10)
        except subprocess.TimeoutExpired:
            listener.kill()
            listener.wait(10)

    def test_status_takes_no_longer_with_six_identities_than_with_none(self):
        alone = self.quickest()
        for name in self.NAMES:
            self.com8("claim", name)
        six = self.quickest()
        # One after another, six more live sockets are six more waits. Side by side the seven are one wait.
        self.assertLess(six, alone + 3 * WAIT,
                        "status took %.2f s with no identity and %.2f s with six" % (alone, six))

    def test_a_status_reports_each_socket_and_route_as_it_was_measured(self):
        # The status is put together from the identity table in its own order, and each measurement is looked
        # up by its socket: this guards what is reported, with some sockets live and some not measured at all.
        for name in self.NAMES:
            self.com8("claim", name)
        self.session("cyd")  # one route is measured live while the others are not measured at all
        for _ in range(3):
            status, _ = self.status()
            socks = status["self"]["socks"]
            self.assertEqual(list(socks), ["com8.sock"] + ["com8-%s.sock" % name for name in self.NAMES])
            self.assertEqual(list(status["identities"]), list(self.NAMES))
            self.assertEqual({entry["state"] for entry in socks.values()}, {"live"})
            routes = {name: (entry["route"]["state"], entry["route"]["provenance"])
                      for name, entry in status["identities"].items()}
            self.assertEqual(routes.pop("cyd"), ("live", "probed"))
            self.assertEqual(set(routes.values()), {("stored", "reported")})

    def test_of_two_sessions_under_one_name_the_one_that_answers_is_chosen(self):
        self.com8("claim", "ada")
        # An older record whose socket file exists and where nobody listens, and a newer session that answers.
        stale = self.temp / "socks" / "stale-ada.sock"
        stale.write_text("")
        (self.temp / "sessions" / "424242.json").write_text(json.dumps({
            "name": "ada", "pid": os.getpid(), "sessionId": "stale-fixture", "messagingSocketPath": str(stale),
            "kind": "interactive", "startedAt": int(time.time() * 1000) + 60000}))
        answering = self.session("ada")
        route = self.status()[0]["identities"]["ada"]["route"]
        self.assertEqual((route["state"], route["provenance"], route["ambiguous"]), ("live", "probed", True))
        self.assertEqual(route["session"]["socket"], answering)

    def test_a_session_whose_socket_does_not_answer_is_stored(self):
        self.com8("claim", "ada")
        silent = self.temp / "socks" / "silent-ada.sock"
        silent.write_text("")
        (self.temp / "sessions" / "424242.json").write_text(json.dumps({
            "name": "ada", "pid": os.getpid(), "sessionId": "silent-fixture", "messagingSocketPath": str(silent),
            "kind": "interactive", "startedAt": int(time.time() * 1000)}))
        route = self.status()[0]["identities"]["ada"]["route"]
        self.assertEqual((route["state"], route["provenance"]), ("stored", "probed"))


if __name__ == "__main__":
    unittest.main()
