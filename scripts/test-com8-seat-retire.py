#!/usr/bin/env python3
"""Seat ownership checks using only disposable shells on a private tmux socket."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from com8_seat import SeatDriver


class Retire(unittest.TestCase):
    def setUp(self):
        tmux = shutil.which("tmux")
        self.assertIsNotNone(tmux, "fixture requires tmux")
        temp = tempfile.TemporaryDirectory(prefix="c8-retire-", dir="/tmp")
        self.addCleanup(temp.cleanup)
        root = str(Path(temp.name).resolve())
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(root)
        env = patch.dict(os.environ, {
            "PATH": str(Path(tmux).parent) + os.pathsep + os.defpath,
            "SHELL": "/bin/sh", "TERM": "xterm", "HOME": root, "TMPDIR": root, "LC_ALL": "C",
            "TMUX_TMPDIR": root, "COMM_STATE": root, "COM8_SOCK_DIR": root,
            "COM8_SESSIONS_DIR": root, "COM8_TMUX_SOCKET": "unused",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.socket = os.path.join(root, "fixture.sock")
        self.driver = SeatDriver(socket_path=self.socket)
        self.assertEqual(self.driver._base, ["tmux", "-S", self.socket])
        self.start_server()

    def start_server(self):
        run = self.driver._tmux
        record = run("-f", "/dev/null", "new-session", "-d", "-s", "fixture", "-P",
                     "-F", "#{pid}", "/bin/sh", "-i", check=True)
        self.pid = int(record.stdout)
        self.addCleanup(self.stop_server, self.pid)
        record = run("display-message", "-p", "#{pane_id}:#{pane_pid}:#{socket_path}", check=True)
        old, original, path = record.stdout.strip().split(":", 2)
        self.assertEqual(path, self.socket)
        record = run("new-window", "-d", "-t", "fixture", "-P", "-F",
                     "#{pane_id}:#{pane_pid}", "/bin/sh", "-i", check=True)
        new, replacement = record.stdout.strip().split(":")
        self.old = self.driver.pane_identity(old)
        self.new = self.driver.pane_identity(new)
        for observed, seat, process in ((self.old, old, original), (self.new, new, replacement)):
            self.assertEqual(observed["seat"], seat)
            self.assertEqual(observed["pane_pid"], int(process))
            self.assertEqual(observed["tmux_server"]["pid"], self.pid)
            self.assertEqual(observed["tmux_server"]["socket_path"], self.socket)

    def stop_server(self, pid):
        if self.pid != pid:
            return
        run = self.driver._tmux
        self.assertEqual(run("display-message", "-p", "#{pid}").stdout.strip(), str(pid))
        run("kill-server", check=True)
        for _ in range(100):
            if run("display-message", "-p", "#{pid}").returncode:
                self.pid = None
                return
            time.sleep(.01)
        self.fail("private tmux server still running")

    def assert_preserved(self, old, new):
        self.assertFalse(self.driver.retire(old, new))
        for pane in (self.old, self.new):
            self.assertEqual(self.driver.pane_identity(pane["seat"]), pane)

    def test_listing_in_a_non_utf8_locale(self):
        # The server and observer run with LC_ALL=C. A hidden reader still
        # occupies a seat even if this client has no terminal attached.
        title = "review | α β"
        self.driver._tmux("-u", "select-pane", "-t", self.new["seat"], "-T", title, check=True)
        result = self.driver.ls()
        self.assertEqual(result["tmux_server"]["pid"], self.pid)
        seats = {entry["seat"]: entry for entry in result["seats"]}
        self.assertEqual(set(seats), {self.old["seat"], self.new["seat"]})
        self.assertEqual(seats[self.new["seat"]]["title"], title)
        self.assertEqual(self.driver.pane_identity(self.old["seat"]), self.old)
        self.assertEqual(self.driver.pane_identity(self.new["seat"]), self.new)

    def test_only_observed_original_retires(self):
        for invalid in ("", "fixture", "0", "fixture:0.0", "%99999", None):
            self.assertIsNone(self.driver.pane_identity(invalid))
        self.assert_preserved(self.old, self.old)
        self.assertTrue(self.driver.retire(self.old, self.new))
        self.assertIsNone(self.driver.pane_identity(self.old["seat"]))
        self.assertEqual(self.driver.pane_identity(self.new["seat"]), self.new)
        self.assertFalse(self.driver.retire(self.old, self.new))

    def test_wrong_process_or_unavailable_replacement(self):
        self.assert_preserved(dict(self.old, pane_pid=self.new["pane_pid"]), self.new)
        self.assert_preserved(self.old, dict(self.new, pane_pid=self.old["pane_pid"]))
        self.assert_preserved(self.old, dict(self.new, seat="%99999"))
        other = dict(self.new["tmux_server"], socket_path=self.socket + ".other")
        self.assert_preserved(self.old, dict(self.new, tmux_server=other))

    def test_stale_socket_on_both_records(self):
        other = dict(self.old["tmux_server"], socket_path=self.socket + ".old")
        self.assert_preserved(dict(self.old, tmux_server=other), dict(self.new, tmux_server=other))

    def test_exited_replacement_with_retained_pane(self):
        seat, run = self.new["seat"], self.driver._tmux
        run("set-window-option", "-t", seat, "remain-on-exit", "on", check=True)
        run("send-keys", "-t", seat, "exit", "Enter", check=True)
        for _ in range(100):
            if run("display-message", "-p", "-t", seat, "#{pane_dead}").stdout.strip() == "1":
                break
            time.sleep(.01)
        else:
            self.fail("fixture shell did not exit")
        self.assertIsNone(self.driver.pane_identity(seat))
        self.assertFalse(self.driver.retire(self.old, self.new))
        self.assertEqual(self.driver.pane_identity(self.old["seat"]), self.old)

    def test_recycled_socket_and_pane_numbers(self):
        old, new, pid = self.old, self.new, self.pid
        self.stop_server(pid)
        self.start_server()
        self.assertNotEqual(pid, self.pid)
        self.assertEqual((old["seat"], new["seat"]), (self.old["seat"], self.new["seat"]))
        self.assert_preserved(old, new)
        # The server could have changed since the last check. Simulate recycled
        # pane PIDs too, isolating the server PID guard inside if-shell.
        with patch.object(self.driver, "server", return_value=old["tmux_server"]):
            self.assert_preserved(dict(self.old, tmux_server=old["tmux_server"]),
                                  dict(self.new, tmux_server=new["tmux_server"]))

    def test_missing_or_unsuccessful_retirement_receipt(self):
        run = self.driver._tmux
        for status, stdout in ((1, "retired\n"), (0, "")):
            def failed(*args, **kwargs):
                if args[0] == "if-shell":
                    return subprocess.CompletedProcess(args, status, stdout, "")
                return run(*args, **kwargs)
            with patch.object(self.driver, "_tmux", side_effect=failed) as mocked:
                self.assert_preserved(self.old, self.new)
                self.assertTrue(any(c.args[0] == "if-shell" for c in mocked.call_args_list))


if __name__ == "__main__":
    unittest.main()
