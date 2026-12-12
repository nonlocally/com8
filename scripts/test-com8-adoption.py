#!/usr/bin/env python3
"""A seat is not a verified Claude session. No tmux or provider required."""
import json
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
        self.app.retiring = set()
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
        drv.pane_identity.side_effect = lambda seat: {
            "seat": seat, "pane_pid": int(drv._field(seat, "#{pane_pid}")), "tmux_server": drv.server()}
        drv.claude_composer.return_value = "ready"
        self.app._scan_sidecars = Mock(return_value={"reader": [self.rec]})
        self.app._claude_record = Mock(return_value=self.rec)
        self.app._same_process = Mock(return_value=True)
        self.app._do_seat = Mock(return_value=self.spawn)
        def claim(name, **kwargs):
            self.app.identities.setdefault(name, {"kind": "local"})
            return {"ok": True}
        self.app._do_claim = Mock(side_effect=claim)
        def bind(seat, name, **kwargs):
            return com8.Com8._do_seat_bind(self.app, seat, name, **kwargs)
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

    def test_idle_footer_during_animation_or_screen_change_is_not_ready(self):
        driver = com8_seat.SeatDriver()
        driver._field = Mock(return_value="0")
        idle = ["❯ ", "  ? for shortcuts"]
        driver._capture = Mock(return_value=idle)
        driver._title_animates = Mock(return_value=True)
        self.assertEqual(driver.claude_composer("%7"), "busy")
        driver._title_animates.return_value = False
        driver._capture.side_effect = [idle, ["❯ No, exit", "Enter to confirm"]]
        self.assertEqual(driver.claude_composer("%7"), "unknown")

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
        for state, outcome in (("unknown", "timeout"), ("busy", "timeout"), ("blocked", "blocked")):
            self.app.identities.clear()
            self.app._seat.claude_composer.return_value = state
            r = self.app._do_spawn("reader", "claude", adopt=True, boot_wait=0, name_arg="--name")
            self.assertTrue(r["ok"])
            self.assertFalse(r["adopted"])
            self.assertEqual(r["adoption"]["status"], outcome)
            self.assertEqual(self.app._do_seat.call_args.args[1]["cmd"], "claude --name reader")
        self.probe.assert_not_called()

    def managed_reader(self, status="verified"):
        adoption = {"status": status}
        if status == "verified":
            adoption = self.app._verify_claude_seat("reader", self.spawn, 1)
            self.assertEqual(adoption["status"], "verified")
        self.app.identities["reader"] = {
            "kind": "local", "seat": "%7",
            "supervision": {"cmd": "claude", "cli": "claude", "pane_pid": 310,
                            "tmux_server": self.server, "adoption": adoption}}
        return adoption

    def check_drain(self, supplied, *, delivered=False):
        # Reconciliation can pass a session selected before this drain began.
        app = self.app
        app.mail_mu = threading.Lock()
        app.deliver_mu = {}
        mail = {"text": "held", "from": "/fixture/controller.sock", "from_name": "controller"}
        app._inbox_lines = Mock(return_value=[json.dumps(mail)])
        app._read_cursor = Mock(return_value=0)
        app._notice_ahead = Mock(return_value=None)
        app._count_delivered = Mock()
        app._deliver_via_seat = Mock()
        with patch.object(com8.cc_peer, "deliver") as push:
            app._deliver_pending("reader", supplied)
        app._deliver_via_seat.assert_not_called()
        if delivered:
            push.assert_called_once_with(self.rec["messagingSocketPath"], mail["text"], mail["from"],
                                         from_name=mail["from_name"])
            app._count_delivered.assert_called_once_with("reader", 1, None)
        else:
            push.assert_not_called()
            app._count_delivered.assert_not_called()

    def test_held_mail_stays_unread_until_adoption_is_verified(self):
        for phase in ("spawning", "blocked", "timeout", "wrong_session"):
            if phase == "spawning":
                self.app.identities["reader"] = {"kind": "local", "seat": "%7"}
                self.app.spawning.add("reader")
            else:
                self.app.spawning.clear()
                self.managed_reader(phase)
            for supplied in (None, self.rec):
                with self.subTest(phase=phase, reconciled=supplied is not None):
                    self.check_drain(supplied)

    def test_drain_rechecks_verified_route_even_with_reconciled_session(self):
        self.managed_reader()
        for reason, records in (
                ("missing", []),
                ("different process", [dict(self.rec, pid=321)]),
                ("different conversation", [dict(self.rec, sessionId="replacement")]),
                ("different socket", [dict(self.rec, messagingSocketPath="/fixture/other.sock")]),
                ("ambiguous", [self.rec, dict(self.rec, pid=321)])):
            self.app._scan_sidecars.return_value = {"reader": records}
            self.app._claude_record.return_value = records[0] if records else None
            for supplied in (None, self.rec):
                with self.subTest(reason=reason, reconciled=supplied is not None):
                    self.check_drain(supplied)

    def test_verified_route_delivers_held_mail_once(self):
        self.managed_reader()
        for supplied in (None, self.rec):
            with self.subTest(reconciled=supplied is not None):
                self.check_drain(supplied, delivered=True)

    def test_prompt_returns_after_successful_adoption(self):
        self.managed_reader()
        self.app._seat.claude_composer.return_value = "blocked"
        self.check_drain(self.rec)

    def test_matching_consult_needs_a_reply_token_and_declared_sender(self):
        app = self.app
        self.managed_reader()
        del app._do_ask  # Exercise the real consult -> ask -> send path.
        app.device = "home"
        app.pending_mu = threading.Lock()
        app.pending, app.pending_by_asker = {}, {}
        app.mail_mu = threading.Lock()
        app._store = Mock(return_value=True)
        app._read_cursor = Mock(return_value=0)
        app._inbox_lines = Mock(return_value=["question"])

        def answer(name):
            question = app._store.call_args.args[1]
            self.assertEqual(question["consult_route"], app._adoption_for(name)["route_id"])
            token = question["text"].split("com8 reply ")[1].split()[0]
            self.assertFalse(app._resolve_ask_natural("consultant", "other mail", "reader"))
            self.assertFalse(app._do_reply(token, "wrong", "someoneelse")["resolved"])
            self.assertFalse(app._do_reply(token.split("~")[1], "bare", name)["resolved"])
            self.assertTrue(app._do_reply(token, "answer", name)["resolved"])

        app._deliver_pending = answer
        result = app._do_consult("reader", "claude", "question", .1, adopt=True, cli="claude")
        self.assertTrue(result["strict"])
        self.assertEqual((result["reply"], result["reply_mode"], result["via"]), ("answer", "explicit", None))

    def test_changed_consult_route_is_refused_before_storage(self):
        app = self.app
        app.device = "testhost"
        app._store = Mock()
        adoption = self.managed_reader()
        self.rec["sessionId"] = "another-session"
        result = app._do_send("reader", "question", "consultant", consult_route=adoption["route_id"])
        self.assertFalse(result["ok"])
        app._store.assert_not_called()

    def test_rebind_cannot_clear_a_hold_or_turn_it_into_keyboard_delivery(self):
        self.managed_reader("blocked")
        self.assertTrue(self.app._do_seat_bind("%7", "reader")["ok"])
        sup = self.app.identities["reader"]["supervision"]
        self.assertNotIn("pane_pid", sup)
        self.assertNotIn("tmux_server", sup)
        self.assertEqual(sup["cmd"], "claude")
        self.check_drain(self.rec)
        self.assertFalse(self.app.op({"op": "spawn-recheck", "name": "reader"})["ok"])

    def replacement(self):
        self.app._seat._field.return_value = "310"
        self.app._seat.server.return_value = self.server
        self.ancestors.return_value = [320, 310, 300]
        self.rec.update(pid=320, sessionId="session", messagingSocketPath="/fixture/reader.sock")
        self.managed_reader()
        new = dict(ok=True, seat="%8", pane_pid=410,
                   tmux_server={"pid": 400, "socket_path": "/fixture/new"})
        self.app._do_seat.return_value = new
        self.app._seat._field.return_value = "410"
        self.app._seat.server.return_value = new["tmux_server"]
        self.ancestors.return_value = [420, 410, 400]
        self.rec.update(pid=420, sessionId="replacement", messagingSocketPath="/fixture/new.sock")
        return new

    def test_restart_ignores_recycled_previous_pane_and_consults_replacement(self):
        new = self.replacement()
        app = self.app
        result = app._do_restart("reader")
        self.assertTrue(result["ok"])
        self.assertFalse(result["previous_killed"])
        app._seat.retire.assert_not_called()
        app._do_seat.assert_called_once()
        entry = app.identities["reader"]
        self.assertEqual(entry["seat"], new["seat"])
        sup = entry["supervision"]
        self.assertEqual((sup["pane_pid"], sup["tmux_server"]), (410, new["tmux_server"]))
        self.assertEqual(sup["adoption"], {"status": "restarted"})
        app._do_ask.return_value = {"ok": True, "reply": "answer"}
        answer = app._do_consult("reader", "claude", "question", 1, adopt=True, cli="claude")
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(sup["adoption"]["session_id"], "replacement")
        self.assertEqual(app._do_ask.call_args.kwargs["consult_route"], app._claude_route_id(self.rec))

    def test_dead_or_recycled_replacement_cannot_take_over(self):
        new = self.replacement()
        app = self.app
        for actual in (None, dict(new, pane_pid=411), dict(new, tmux_server=self.server)):
            with self.subTest(actual=actual):
                app._seat.pane_identity.side_effect = None
                app._seat.pane_identity.return_value = actual
                self.assertFalse(app._do_restart("reader")["ok"])
                self.assertEqual(app.identities["reader"]["seat"], "%7")
                self.assertFalse(app.spawning)
                app._seat.retire.assert_not_called()

    def test_restart_cannot_overwrite_a_concurrent_claim_or_binding(self):
        app = self.app
        for change in ("claim", "seat", "supervision"):
            new = self.replacement()
            def race(*args):
                self.assertFalse(app._do_restart("reader")["ok"])
                self.assertFalse(app._do_seat_bind("%9", "reader")["ok"])
                current = app.identities["reader"]
                if change == "claim":
                    app.identities["reader"] = dict(current)
                elif change == "seat":
                    current["seat"] = "%9"
                else:
                    current["supervision"]["adoption"]["status"] = "changed"
                return new
            app._do_seat.side_effect = race
            with self.subTest(change=change):
                result = app._do_restart("reader")
                self.assertFalse(result["ok"])
                self.assertEqual(result["seat"], "%8")
                self.assertNotEqual(app.identities["reader"]["seat"], "%8")
                app._seat.retire.assert_not_called()
                self.assertFalse(app.spawning)

    def test_old_pane_retirement_is_guarded_against_a_late_bind(self):
        app = self.app
        self.managed_reader()
        app.identities["other"] = {"kind": "local"}
        app._do_seat.return_value = dict(self.spawn, seat="%8", pane_pid=410)
        app._seat.pane_identity.side_effect = lambda seat: dict(
            self.spawn, seat=seat, pane_pid=410 if seat == "%8" else 310)
        app._measure_surface = Mock(return_value={"handle": "%7", "state": "idle"})
        def retire(previous, replacement):
            self.assertFalse(app._do_seat_bind("%7", "other")["ok"])
            self.assertEqual(app.identities["reader"]["supervision"]["pane_pid"], 410)
            return True
        app._seat.retire.side_effect = retire
        self.assertTrue(app._do_restart("reader")["previous_killed"])
        self.assertFalse(app.retiring)

    def test_new_coowner_or_busy_old_pane_prevents_retirement(self):
        app = self.app
        app._do_seat.return_value = dict(self.spawn, seat="%8", pane_pid=410)
        app._seat.pane_identity.side_effect = lambda seat: dict(
            self.spawn, seat=seat, pane_pid=410 if seat == "%8" else 310)
        for state in ("busy", "approval", "booting", "idle"):
            self.managed_reader()
            def measure(seat):
                if state == "idle":
                    self.assertTrue(app._do_seat_bind(seat, "other")["ok"])
                return {"handle": seat, "state": state}
            app.identities["other"] = {"kind": "local"}
            app._measure_surface = measure
            with self.subTest(state=state):
                result = app._do_restart("reader")
                self.assertTrue(result["ok"])
                self.assertFalse(result["previous_killed"])
                app._seat.retire.assert_not_called()

    def test_recheck_resumes_held_mail_only_for_the_original_pane(self):
        self.managed_reader("timeout")
        req = {"op": "spawn-recheck", "name": "reader"}
        self.app._seat._field.return_value = "519"
        self.assertFalse(self.app.op(req)["ok"])
        self.check_drain(self.rec)
        self.app._seat._field.return_value = "310"
        self.assertTrue(self.app.op(req)["adopted"])
        self.check_drain(self.rec, delivered=True)
        self.app._do_seat.assert_not_called()
        self.app._do_claim.assert_not_called()

    def test_interrupted_launch_persists_hold_before_provider_start(self):
        self.app._scan_sidecars.return_value = {}
        def interrupted(*args):
            self.app._persist_identities.assert_called()
            self.assertEqual(self.app.identities["reader"]["supervision"]["adoption"]["status"], "spawning")
            raise RuntimeError("lost tmux response")
        self.app._do_seat.side_effect = interrupted
        with self.assertRaises(RuntimeError):
            self.app._do_spawn("reader", "claude", adopt=True)
        self.assertFalse(self.app.spawning)
        self.check_drain(self.rec)

    def test_consult_rechecks_binding_even_when_verification_result_is_unchanged(self):
        original = self.managed_reader()
        def rebind(*args):
            self.app.identities["reader"] = {"kind": "local", "seat": "%9"}
            return dict(original)
        self.app._verify_claude_seat = Mock(side_effect=rebind)
        self.app._do_ask.return_value = {"ok": True}
        result = self.app._do_consult("reader", "claude", "question", 1, adopt=True, cli="claude")
        self.assertFalse(result["ok"])
        self.app._do_ask.assert_not_called()

    def test_verified_consult_ignores_unrelated_updates_and_stale_replies(self):
        app = self.app
        adoption = self.managed_reader()
        del app._do_ask  # Use the actual consult, ask, send and reply paths.
        app.device = "home"
        app.pending_mu, app.mail_mu = threading.Lock(), threading.Lock()
        app.pending, app.pending_by_asker = {}, {}
        mail = {"reader": [], "consultant": []}
        app._read_cursor = Mock(return_value=0)
        app._inbox_lines = mail.__getitem__
        app._deliver_pending = Mock()

        def store(name, row):
            mail[name].append(row)
            return True

        app._store = store

        def consult(timeout):
            return app._do_consult("reader", "claude", "question", timeout, adopt=True, cli="claude")

        def token(row):
            self.assertEqual(row["consult_route"], adoption["route_id"])
            return row["text"].split("com8 reply ")[1].split()[0]

        first = consult(.001)
        self.assertEqual(first["err"], "timeout")
        stale = token(mail["reader"][0])

        def on_delivery(name):
            if name == "reader":
                current = token(mail[name][-1])
                app._do_send("consultant", "unrelated update", "someoneelse")
                app._do_send("consultant", "still working", "reader")
                app._do_reply(stale, "previous answer", "reader")
                app._do_reply(current, "wrong sender", "someoneelse")
                app._do_reply(current, "requested answer", "reader")

        app._deliver_pending.side_effect = on_delivery
        result = consult(1)
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["from"], result["reply"]), ("reader", "requested answer"))
        self.assertNotEqual(result["corr"], first["corr"])
        self.assertEqual(token(mail["reader"][1]), "consultant@home~" + result["corr"])
        self.assertEqual([row["text"] for row in mail["consultant"]],
                         ["unrelated update", "still working", "previous answer",
                          "wrong sender", "requested answer"])

    def test_raw_consult_cannot_bypass_blocked_managed_seat(self):
        self.managed_reader("blocked")
        self.app._seat.claude_composer.return_value = "blocked"
        self.app._do_ask.return_value = {"ok": True}
        for selector in ("claude", None):
            with self.subTest(selector=selector):
                result = self.app.op({"op": "consult", "name": "reader", "cmd": "different-command",
                                      "cli": selector, "adopt": False, "text": "question", "timeout": 1})
                self.assertFalse(result["ok"])
        self.app._do_ask.assert_not_called()
        self.app._do_seat.assert_not_called()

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
