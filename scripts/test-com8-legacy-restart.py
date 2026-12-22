#!/usr/bin/env python3
"""Exercise saved supervision and daemon restart dispatch without sockets or tmux."""
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import com8
import com8_seat


SERVER = {"pid": 100, "socket_path": "/fixture/tmux"}
OLD = {"seat": "%1", "pane_pid": 101, "tmux_server": SERVER}
NEW = {"seat": "%2", "pane_pid": 102, "tmux_server": SERVER}


def restored(coordinates):
    app = com8.Com8.__new__(com8.Com8)
    app.mu = threading.RLock()
    app.spawning, app.retiring = set(), set()
    app.identities = {"worker": {"kind": "local"}}
    app.path = Mock(return_value="/fixture/identities.json")
    app._do_claim = Mock(return_value={"ok": True})
    app._persist_identities = Mock()
    app.log = Mock()
    drv = app._seat = Mock(spec_set=com8_seat.SeatDriver)
    drv.spawn.return_value = dict(NEW, ok=True)
    drv.pane_identity.side_effect = {"%1": OLD, "%2": NEW}.get
    drv.measure.return_value = {"handle": "%1", "state": "idle"}
    drv.retire.return_value = True
    saved = {"worker": {"seat": "%1", "kind": "local",
                        "supervision": dict(coordinates, cmd="fixture", cwd="/fixture")}}
    with patch.object(com8, "_read_json", return_value=saved):
        app._load_identities()
    return app


class LegacyRestart(unittest.TestCase):
    def test_legacy_control_request_cannot_retire_by_handle(self):
        for coords in ({}, {"tmux_server": SERVER}, {"pane_pid": 101},
                       {"pane_pid": 101, "tmux_server": {"pid": 100}},
                       {"pane_pid": 101, "tmux_server": {"socket_path": "/fixture/tmux"}}):
            with self.subTest(saved=coords):
                app = restored(coords)
                result = app.op({"op": "restart", "name": "worker"})
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["previous"], "%1")
                self.assertIs(result["previous_killed"], False)
                self.assertEqual(app.identities["worker"]["seat"], "%2")
                self.assertEqual(app.identities["worker"]["supervision"]["pane_pid"], 102)
                app._seat.kill.assert_not_called()
                app._seat.retire.assert_not_called()

    def test_cli_to_current_daemon_preserves_unverified_old_pane(self):
        app = restored({"tmux_server": SERVER})
        def dispatch(req, **kwargs):
            return app.op(req)
        with patch.object(com8, "_call", side_effect=dispatch), redirect_stdout(io.StringIO()):
            self.assertEqual(com8.cli_call(["restart", "worker"]), 0)
        app._seat.spawn.assert_called_once()
        app._seat.kill.assert_not_called()
        app._seat.retire.assert_not_called()

    def test_cli_never_sends_or_retries_legacy_restart_to_old_daemon(self):
        def old_daemon(req, **kwargs):
            self.assertNotEqual(req["op"], "restart", "old daemons kill by bare pane number")
            return {"ok": False, "err": "unknown op: %r" % req["op"]}
        with patch.object(com8, "_call", side_effect=old_daemon) as request, redirect_stderr(io.StringIO()):
            self.assertNotEqual(com8.cli_call(["restart", "worker"]), 0)
        request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
