#!/usr/bin/env python3
"""A seat is not a verified Claude session. No tmux or provider required."""
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import com8
import com8_seat


class Adoption(unittest.TestCase):
    def setUp(self):
        self.app = com8.Com8.__new__(com8.Com8)
        self.app.identities = {}
        self.app.spawning = set()
        self.app.mu = threading.RLock()
        self.app.log = Mock()
        self.app._persist_identities = Mock()
        self.server = {"pid": 300, "socket_path": "/fixture/tmux"}
        self.spawn = dict(ok=True, seat="%7", pane_pid=310, tmux_server=self.server)
        self.rec = dict(version="2.1.300", name="reader", pid=320, sessionId="session",
                        messagingSocketPath="/fixture/reader.sock", startedAt=1000)
        drv = self.app._seat = Mock(spec=com8_seat.SeatDriver)
        drv._field.return_value = "310"
        drv.server.return_value = self.server
        drv.claude_composer.return_value = "ready"
        self.app._scan_sidecars = Mock(return_value={"reader": [self.rec]})
        self.app._claude_record = Mock(return_value=self.rec)
        self.app._same_process = Mock(return_value=True)
        self.app._do_seat = Mock(return_value=self.spawn)
        self.app._do_claim = Mock(return_value={"ok": True})
        def bind(seat, name):
            self.app.identities[name] = {"seat": seat, "kind": "local"}
            return {"ok": True}
        self.app._do_seat_bind = Mock(side_effect=bind)
        self.app._do_ask = Mock()
        probe = patch.object(com8, "probe", return_value="live")
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        ancestors = patch.object(com8, "_ancestor_pids", return_value=[320, 310, 300])
        self.ancestors = ancestors.start()
        self.addCleanup(ancestors.stop)

    def tearDown(self):
        self.app._seat.send.assert_not_called()

    def verify(self, timeout=1):
        return self.app._verify_claude_seat("reader", self.spawn, timeout)["status"]

    def test_idle_surfaces_can_still_be_blocked_or_unready(self):
        driver = com8_seat.SeatDriver()
        driver._field = Mock(return_value="0")
        for text in ("", "bash$ ", "❯", "❯ previous input\n ? for shortcuts",
                     "Claude Code\n❯ 1. Exit\n ? for shortcuts", "Choose the text style\n❯",
                     "Do you trust this folder?\n❯ 1. Yes\n 2. No, exit",
                     "Held message\n❯ Deliver\n❯\n ? for shortcuts",
                     "❯\n ? for shortcuts\nEsc to interrupt",
                     (ROOT / "scripts/fixtures/seat-claude-write-prompt.txt").read_text()):
            with self.subTest(text=text[:25]):
                driver._capture = Mock(return_value=text.splitlines())
                self.assertNotEqual(driver.claude_composer("%7"), "ready")

    def test_exact_descendant_and_live_endpoint(self):
        self.assertEqual(self.verify(), "verified")
        self.probe.assert_called_once_with(self.rec["messagingSocketPath"])
        self.ancestors.assert_called_with(320)
        self.ancestors.return_value = [320, 999]
        self.assertEqual(self.verify(), "wrong_session")

    def test_preexisting_name_never_claimed(self):
        self.assertFalse(self.app._do_spawn("reader", "claude", adopt=True)["ok"])
        self.app._do_claim.assert_not_called()
        self.app._do_seat.assert_not_called()

    def test_no_matching_live_session(self):
        self.app._scan_sidecars.return_value = {"reader": [self.rec, dict(self.rec, pid=999)]}
        self.assertEqual(self.verify(), "ambiguous")
        self.app._scan_sidecars.return_value = {"reader": [self.rec]}
        self.app._same_process.return_value = False
        self.assertEqual(self.verify(), "wrong_session")
        self.app._same_process.return_value = True
        self.probe.return_value = "dead"
        self.assertEqual(self.verify(timeout=0), "timeout")

    def test_replacements_during_probe(self):
        for change in (dict(pid=999), dict(sessionId="other"), dict(messagingSocketPath="/other")):
            self.app._claude_record.return_value = dict(self.rec, **change)
            self.assertEqual(self.verify(), "changed")
        self.app._claude_record.return_value = self.rec
        self.app._seat.server.side_effect = [self.server, dict(self.server, pid=999)]
        self.assertEqual(self.verify(), "changed")
        self.app._seat.server.side_effect = None
        self.app._seat.claude_composer.side_effect = ["ready", "blocked"]
        self.assertEqual(self.verify(), "changed")

    def test_blocked_or_timed_out_worker_gets_no_keys(self):
        self.app._scan_sidecars.return_value = {}
        for state, outcome in (("unknown", "timeout"), ("blocked", "blocked")):
            self.app.identities.clear()
            self.app._seat.claude_composer.return_value = state
            r = self.app._do_spawn("reader", "claude", adopt=True, boot_wait=0, name_arg="--name")
            self.assertTrue(r["ok"])
            self.assertFalse(r["adopted"])
            self.assertEqual(r["adoption"]["status"], outcome)
            self.assertEqual(self.app._do_seat.call_args.args[1]["cmd"], "claude --name reader")
        self.probe.assert_not_called()

    def test_consult_never_sends_on_failed_adoption_or_stale_name(self):
        self.app._scan_sidecars.return_value = {}
        self.app._seat.claude_composer.return_value = "blocked"
        self.assertFalse(self.app._do_consult("reader", "claude", "hello", 1, adopt=True)["ok"])
        self.app.identities["reader"] = {"kind": "local", "seat": "%7"}
        self.assertFalse(self.app._do_consult("reader", "claude", "hello", 1, adopt=True)["ok"])
        self.app._do_ask.assert_not_called()

    def test_same_pane_can_be_verified_after_trust_prompt_clears(self):
        self.app._scan_sidecars.return_value = {}
        self.app._seat.claude_composer.return_value = "blocked"
        self.assertFalse(self.app._do_consult("reader", "claude", "hello", 1, adopt=True, cli="claude")["ok"])
        self.app._do_ask.assert_not_called()
        self.app._scan_sidecars.return_value = {"reader": [self.rec]}
        self.app._seat.claude_composer.return_value = "ready"
        self.app._do_ask.return_value = {"ok": True, "reply": "answer"}
        self.assertTrue(self.app._do_consult("reader", "claude", "hello", 1, adopt=True, cli="claude")["ok"])
        self.assertEqual(self.app.identities["reader"]["supervision"]["adoption"]["session_id"], "session")
        self.rec["sessionId"] = "replacement"
        self.assertFalse(self.app._do_consult("reader", "claude", "hello", 1, adopt=True, cli="claude")["ok"])
        self.app._do_ask.assert_called_once()

    def test_concurrent_spawn_and_failed_binding(self):
        self.app._scan_sidecars.return_value = {}
        self.app.spawning.add("reader")
        self.assertFalse(self.app._do_spawn("reader", "claude", adopt=True)["ok"])
        self.app._do_claim.assert_not_called()
        self.app.spawning.clear()
        self.app._do_seat_bind.side_effect = None
        self.app._do_seat_bind.return_value = {"ok": False}
        self.assertFalse(self.app._do_spawn("reader", "claude", adopt=True)["ok"])
        self.assertFalse(self.app.spawning)
        self.probe.assert_not_called()

    def test_consult_refuses_a_different_model_connection(self):
        for cli in ("claude", "codex"):
            self.app.identities["reader"] = {"kind": "local", "seat": "%7",
                "supervision": {"cmd": "model A", "cli": cli}}
            r = self.app._do_consult("reader", "model B", "question", 1, adopt=cli == "claude", cli=cli)
            self.assertIn("does not match", r["err"])
        self.app._do_ask.assert_not_called()

    def test_fan_assigns_one_name_per_seat(self):
        self.app._scan_sidecars.return_value = {}
        self.app._seat.claude_composer.return_value = "blocked"
        result = self.app.op({"op": "fan-verified", "n": 2, "cmd": "model", "name_arg": "-- --name"})
        self.assertEqual(result["group"], [])
        self.assertEqual([c.args[1]["cmd"] for c in self.app._do_seat.call_args_list],
                         ["model -- --name worker-1", "model -- --name worker-2"])


if __name__ == "__main__":
    unittest.main()
