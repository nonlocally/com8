#!/usr/bin/env python3
"""Check relay ownership and recovery with private fixtures and no tmux server."""
import copy
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import com8
import com8_seat


OBSERVED = {"ok": True, "sent": True, "enter_acknowledged": True,
            "screen_changed": True, "delivery_verified": False}


class RelayOwner(unittest.TestCase):
    def setUp(self):
        app = self.app = com8.Com8.__new__(com8.Com8)
        app.mu = threading.Lock()
        app.spawning, app.retiring = set(), set()
        app.identities = {"reader": {"kind": "local"}}
        app._persist_identities = Mock()
        app._count_delivered = Mock()
        app.log = Mock()
        self.pane = {"seat": "%7", "pane_pid": 310,
                     "tmux_server": {"pid": 300, "socket_path": "/fixture/tmux"}}
        drv = self.drv = app._seat = Mock(spec=com8_seat.SeatDriver)
        drv.pane_identity.side_effect = lambda seat: copy.deepcopy(self.pane)
        drv.is_agent_seat.return_value = True
        drv.state.return_value = "idle"
        drv.send.return_value = OBSERVED
        self.assertTrue(app._do_seat_bind("%7", "reader", relay=True)["ok"])
        self.ent = app.identities["reader"]
        self.assertEqual(self.ent["relay_pane"], self.pane)
        self.rows = [json.dumps({"from_name": "writer", "text": text}) for text in ("first", "second")]

    def drain(self):
        self.app._deliver_via_seat("reader", self.ent, self.rows, 0, notice=2)

    def assert_held(self):
        self.drain()
        self.drv.send.assert_not_called()
        self.app._count_delivered.assert_not_called()

    def test_saved_binding_delivers_in_order_to_the_same_pane(self):
        self.app.identities["reader"] = self.ent = json.loads(json.dumps(self.ent))
        self.drain()
        self.assertEqual([args.args[0] for args in self.drv.send.call_args_list], ["%7", "%7"])
        for args, text in zip(self.drv.send.call_args_list, ("first", "second")):
            self.assertIn("from @writer] " + text, args.args[1])
        self.assertEqual(self.app._count_delivered.call_args_list, [call("reader", 1, 2), call("reader", 2, None)])

    def test_uncertain_submission_disarms_only_the_current_relay_and_retains_mail(self):
        self.app._persist_identities.reset_mock()
        self.drv.send.return_value = {"ok": False, "sent": True, "confirmed": False}
        self.drain()
        self.app._persist_identities.assert_called_once_with()
        self.assertFalse(self.ent["seat_relay"])
        self.assertIsNone(self.ent["relay_pane"])
        self.assertEqual(self.ent["seat"], "%7")
        self.app.identities["reader"] = self.ent = json.loads(json.dumps(self.ent))
        self.drain()
        self.drv.send.assert_called_once()
        self.app._count_delivered.assert_not_called()

    def test_older_snapshot_cannot_restore_relay_consent(self):
        app = self.app
        app._parked_idents = {}
        self.ent["claimed_at"] = 1.0
        app.path = lambda name: name
        persist = com8.Com8._persist_identities.__get__(app)
        first, release, saving = threading.Event(), threading.Event(), threading.Event()
        writes = []

        def write(path, data):
            enabled = json.loads(data)["reader"]["seat_relay"]
            if enabled:
                first.set()
                self.assertTrue(release.wait(5))
            writes.append(enabled)

        def save_disarm():
            saving.set()
            persist()

        app._persist_identities = save_disarm
        self.drv.send.return_value = com8_seat.submission_unknown()
        with patch.object(com8, "_atomic_write", write), ThreadPoolExecutor(2) as pool:
            prior = pool.submit(persist)
            try:
                self.assertTrue(first.wait(5))
                drain = pool.submit(self.drain)
                self.assertTrue(saving.wait(5))
                self.drv.send.assert_not_called()
            finally:
                release.set()
            prior.result(timeout=5)
            drain.result(timeout=5)
        self.assertEqual(writes, [True, False])
        self.assertFalse(self.ent["seat_relay"])
        self.app._count_delivered.assert_not_called()

    def test_failure_before_staging_can_be_retried(self):
        self.drv.send.side_effect = [{"ok": False}, OBSERVED, OBSERVED]
        self.drain()
        self.assertTrue(self.ent["seat_relay"])
        self.app._count_delivered.assert_not_called()
        self.drain()
        self.assertEqual(self.drv.send.call_count, 3)
        self.assertEqual(self.app._count_delivered.call_count, 2)

    def test_overlapping_opt_in_cannot_repeat_an_uncertain_send_on_another_tick(self):
        app = self.app
        started, release = threading.Event(), threading.Event()
        self.drv.pane_identity.side_effect = lambda seat: dict(self.pane, seat=seat)

        def pending(seat, text, *, relay_guard):
            started.set()
            release.wait(5)
            return com8_seat.submission_unknown(entered=True)

        self.drv.send.side_effect = pending
        with ThreadPoolExecutor(1) as pool:
            drain = pool.submit(self.drain)
            try:
                self.assertTrue(started.wait(5))
                for target in ("%7", "%8"):
                    result = app._do_seat_bind(target, "reader", relay=True)
                    self.assertFalse(result["ok"])
                    self.assertIn("overlapped", result["err"])
                app.identities["other"] = {"kind": "local"}
                self.assertTrue(app._do_seat_bind("%9", "other", relay=True)["ok"])
            finally:
                release.set()
            drain.result(timeout=5)
        app.identities["reader"] = self.ent = json.loads(json.dumps(self.ent))
        self.assertFalse(self.ent["seat_relay"])
        self.assertEqual(self.ent["seat"], "%7")
        self.assertIsNone(app._pull_route_refusal("reader"))
        self.drain()
        self.drv.send.assert_called_once()
        app._count_delivered.assert_not_called()
        # A later explicit opt-in is a separate decision.
        self.assertTrue(app._do_seat_bind("%8", "reader", relay=True)["ok"])

    def test_disable_or_move_without_relay_during_dispatch_is_preserved(self):
        self.drv.pane_identity.side_effect = lambda seat: dict(self.pane, seat=seat)
        results = []

        def rebind(seat, text, *, relay_guard):
            results.append(self.app._do_seat_bind("%8", "reader", relay=False))
            results.append(self.app._do_seat_bind("%8", "reader", relay=True))
            return com8_seat.submission_unknown()

        self.drv.send.side_effect = rebind
        self.drain()
        self.drain()
        self.assertEqual([r["ok"] for r in results], [True, False])
        self.assertEqual(self.ent["seat"], "%8")
        self.assertFalse(self.ent["seat_relay"])
        self.drv.send.assert_called_once()
        self.app._count_delivered.assert_not_called()

    def test_pending_opt_in_expires_even_when_binding_looks_unchanged_again(self):
        app = self.app
        self.assertTrue(app._do_seat_bind("%7", "reader", relay=False)["ok"])
        original = app._binding_snapshot(self.ent)
        started, finish = threading.Event(), threading.Event()

        def measure(seat):
            if seat == "%8":
                started.set()
                finish.wait(5)
            return dict(self.pane, seat=seat)

        self.drv.pane_identity.side_effect = measure
        self.drv.send.return_value = com8_seat.submission_unknown()
        with ThreadPoolExecutor(1) as pool:
            delayed = pool.submit(app._do_seat_bind, "%8", "reader", relay=True)
            try:
                self.assertTrue(started.wait(5))
                self.assertTrue(app._do_seat_bind("%7", "reader", relay=True)["ok"])
                self.drain()
                self.assertEqual(app._binding_snapshot(self.ent), original)
            finally:
                finish.set()
            result = delayed.result(timeout=5)
        self.assertFalse(result["ok"])
        self.assertIn("overlapped", result["err"])
        self.drain()
        self.drv.send.assert_called_once()
        self.app._count_delivered.assert_not_called()

    def test_opt_in_stays_closed_through_cursor_update(self):
        results = []
        self.app._count_delivered.side_effect = lambda *args: results.append(
            self.app._do_seat_bind("%7", "reader", relay=True))
        self.drain()
        self.assertEqual([r["ok"] for r in results], [False, False])
        self.assertTrue(self.app._do_seat_bind("%7", "reader", relay=True)["ok"])

    def test_cursor_error_after_typing_pauses_the_relay(self):
        self.app._persist_identities.reset_mock()
        self.app._count_delivered.side_effect = OSError("could not save cursor")
        self.drain()
        self.drain()
        self.drv.send.assert_called_once()
        self.app._count_delivered.assert_called_once_with("reader", 1, 2)
        self.app._persist_identities.assert_called_once_with()
        self.assertFalse(self.ent["seat_relay"])
        self.assertIsNone(self.app._pull_route_refusal("reader"))

    def test_legacy_key_receipt_cannot_advance_the_cursor(self):
        for receipt in ({"ok": True, "sent": True}, dict(OBSERVED, screen_changed=False),
                        dict(OBSERVED, screen_changed=1), dict(OBSERVED, delivery_verified=True)):
            with self.subTest(receipt=receipt):
                self.assertTrue(self.app._do_seat_bind("%7", "reader", relay=True)["ok"])
                self.drv.send.reset_mock()
                self.drv.send.return_value = receipt
                self.drain()
                self.drain()
                self.drv.send.assert_called_once()
                self.app._count_delivered.assert_not_called()
                self.assertFalse(self.ent["seat_relay"])

    def test_unsaved_pause_blocks_input_until_storage_recovers(self):
        self.app._persist_identities.side_effect = OSError("no space")
        self.drain()
        self.drain()
        self.drv.send.assert_not_called()
        self.app._count_delivered.assert_not_called()
        self.assertTrue(self.ent["seat_relay"])
        self.assertTrue(any("no input sent" in str(line) for line in self.app.log.call_args_list))
        self.app._persist_identities.side_effect = None
        self.drain()
        self.assertEqual(self.drv.send.call_count, 2)

    def replay_viewport(self, text, before, after, command="codex", staged=None):
        """Use the real preflight, capture slicing, input driver and relay wrapper."""
        app = self.app
        drv = app._seat = com8_seat.SeatDriver()
        drv.pane_identity = Mock(return_value=copy.deepcopy(self.pane))
        drv.state = Mock(return_value="idle")
        drv._pane_exists = Mock(return_value=True)
        fields = {"#{pane_in_mode}": "0", "#{pane_current_command}": command}
        drv._field = lambda seat, key: fields[key]
        self.assertTrue(app._do_seat_bind("%7", "reader", relay=True)["ok"])
        app._count_delivered.reset_mock()
        self.rows = [json.dumps({"from_name": "writer", "text": text})]
        keys = []
        self.elapsed = 0
        scans = 0

        def advance(delay):
            self.elapsed = round(self.elapsed + delay, 3)

        def tmux(*args, **kwargs):
            nonlocal scans
            if args[0] == "capture-pane":
                if len(keys) == 1 and staged is not None:
                    frame = staged(keys[0][-1], fields)
                elif len(keys) == 2:
                    frame = after(keys[0][-1])
                else:
                    scans += 1
                    frame = before(scans, fields) if callable(before) else before
                return Mock(returncode=0, stdout="\n".join(frame[-22:]) + "\n")
            keys.append(args[3:])
            return Mock(returncode=0)

        drv._tmux = tmux
        with patch.object(com8_seat.time, "sleep", advance), \
                patch.object(com8_seat.subprocess, "run", side_effect=AssertionError("no live tmux")):
            self.drain()
            if not app._count_delivered.called:
                self.drain()
        return keys

    def test_no_keys_if_preflight_goes_stale_during_pane_measurement(self):
        blank = ["›", "  ? for shortcuts"]
        for changed in ([], ["› a new draft"], ["Requesting permission for:", "❯ 1. Allow once"],
                        "shell", "unbound"):
            def mutate(scan, fields):
                if scan == 1:
                    return blank
                if changed == "shell":
                    fields["#{pane_current_command}"] = "bash"
                    return blank
                if changed == "unbound":
                    self.ent.update(seat_relay=False, relay_pane=None)
                    return blank
                return changed
            with self.subTest(changed=changed):
                self.assertEqual(self.replay_viewport("new", mutate, lambda _: blank), [])
                self.app._count_delivered.assert_not_called()
                self.assertEqual(self.ent["seat_relay"], changed != "unbound")

    def test_relay_withholds_enter_if_the_target_changes_after_staging(self):
        blank = ["›", "  ? for shortcuts"]
        for changed in ("shell", "copy", "unbind", "menu", "other", "suffix", "lost", "join", "split"):
            def stage(message, fields):
                if changed == "shell":
                    fields["#{pane_current_command}"] = "bash"
                if changed == "copy":
                    fields["#{pane_in_mode}"] = "1"
                if changed == "unbind":
                    self.ent.update(seat_relay=False, relay_pane=None)
                if changed == "menu":
                    return ["Requesting permission for:", "❯ 1. Allow once"]
                if changed == "other":
                    return ["› different draft", blank[1]]
                if changed == "suffix":
                    return ["› " + message, " and some other text", blank[1]]
                if changed in ("join", "split"):
                    value = "mailfrom" if changed == "join" else "ma il from"
                    return ["› " + message.replace("mail from", value), blank[1]]
                return [] if changed == "lost" else blank
            with self.subTest(changed=changed):
                keys = self.replay_viewport("new", blank, lambda _: ["output", *blank], staged=stage)
                self.assertEqual(len(keys), 1)
                self.assertEqual(keys[0][:2], ("-l", "--"))
                self.app._count_delivered.assert_not_called()
                self.assertFalse(self.ent["seat_relay"])
        keys = self.replay_viewport("new", blank, lambda _: ["output", *blank],
                                    staged=lambda msg, _: ["› " + msg[:27], msg[27:], blank[1]])
        self.assertEqual(len(keys), 2)
        self.app._count_delivered.assert_called_once_with("reader", 1, 2)

    def test_unchanged_prompt_cannot_advance_relay_cursor(self):
        blank = ["› ", "  ? for shortcuts"]
        changed = ["Tool started", *blank]
        for response in (lambda _: blank,
                         lambda msg: blank if self.elapsed < 2.4 else ["› " + msg, *blank[1:]],
                         lambda _: changed if self.elapsed < 1 else blank):
            keys = self.replay_viewport("new", blank, response)
            self.assertEqual(len(keys), 2)
            self.assertEqual(keys[-1], ("Enter",))
            self.assertEqual(self.elapsed, 6.3)
            self.app._count_delivered.assert_not_called()
            self.assertFalse(self.ent["seat_relay"])
        keys = self.replay_viewport("new", blank, lambda _: blank if self.elapsed < 2.4 else changed)
        self.assertEqual(len(keys), 2)
        self.assertEqual(self.elapsed, 4.3)
        self.app._count_delivered.assert_called_once_with("reader", 1, 2)
        self.assertTrue(self.ent["seat_relay"])

    def test_stale_prompt_above_rule_and_banner_cannot_advance_cursor(self):
        before = ["› ", "─" * 22, "Starting workspace..."]
        for banner in (before[-1], "Starting workspace 2/3"):
            def after(msg):
                if self.elapsed < 2.4:
                    return [*before[:-1], banner]
                return ["› " + msg[:28], msg[28:], "  ? for shortcuts"]
            with self.subTest(banner=banner):
                keys = self.replay_viewport("new", before, after)
                self.assertEqual(len(keys), 2)
                self.assertEqual(keys[-1], ("Enter",))
                self.assertEqual(self.elapsed, 6.3)
                self.app._count_delivered.assert_not_called()
                self.assertFalse(self.ent["seat_relay"])
        keys = self.replay_viewport("new", before, lambda _: before if self.elapsed < 2.4
                                    else ["Task output", "›", "  ? for shortcuts"])
        self.assertEqual(len(keys), 2)
        self.assertEqual(self.elapsed, 4.3)
        self.app._count_delivered.assert_called_once_with("reader", 1, 2)
        self.assertTrue(self.ent["seat_relay"])

    def test_clipping_old_output_alone_does_not_advance_cursor(self):
        blank = ["›", "  ? for shortcuts"]
        before = ["Older line", "Prior answer", *blank]
        keys = self.replay_viewport("new", before, lambda _: before[1:])
        self.assertEqual(len(keys), 2)
        self.assertEqual(self.elapsed, 6.3)
        self.app._count_delivered.assert_not_called()
        self.assertFalse(self.ent["seat_relay"])

    def test_idle_with_existing_input_or_permission_menu_gets_no_keys(self):
        blank = ["›", "  ? for shortcuts"]
        for before in (["Requesting permission for:", "❯ 1. Allow once"], ["Starting..."],
                       ["› existing draft", "  ? for shortcuts"], ["›", "  continuation", "  ? for shortcuts"],
                       ["› unfinished"] + ["  more"] * 12 + ["  ? for shortcuts"], []):
            with self.subTest(before=before):
                self.assertEqual(self.replay_viewport("new", before, lambda _: blank), [])
                self.app._count_delivered.assert_not_called()
                self.assertTrue(self.ent["seat_relay"])
        self.assertEqual(self.replay_viewport("new", blank, lambda _: blank, "agy"), [])
        self.app._count_delivered.assert_not_called()

    def test_one_attempt_in_a_30_by_22_pane_keeps_uncertain_mail_unread(self):
        blank = ["›", "  ? for shortcuts"]

        def held(message):
            line = "› " + message
            return [line[i:i + 30] for i in range(0, len(line), 30)] + ["  ? for shortcuts"]

        for repeats in (1, 6):
            text = ("Find a common phase threshold and include three controls. " * repeats).strip()
            wrapper = self.app._seat_wrap({"from_name": "writer", "text": text}, "reader")
            for after in (held, lambda _: ["Starting..."],
                          lambda _: ["Requesting permission for:", "❯ 1. Allow once"]):
                keys = self.replay_viewport(text, blank, after)
                self.assertEqual(keys, [("-l", "--", wrapper), ("Enter",)])
                self.app._count_delivered.assert_not_called()
                self.assertFalse(self.ent["seat_relay"])
            keys = self.replay_viewport(text, blank, lambda _: ["Task output", *blank])
            self.assertEqual(keys, [("-l", "--", wrapper), ("Enter",)])
            self.app._count_delivered.assert_called_once_with("reader", 1, 2)
            self.assertTrue(self.ent["seat_relay"])

    def test_missing_or_mismatched_saved_guard_does_not_authorize_typing(self):
        for guard in (None, {}, dict(self.pane, seat="%8"), dict(self.pane, pane_pid=None)):
            with self.subTest(guard=guard):
                self.ent["relay_pane"] = guard
                self.assert_held()

    def test_same_seat_number_different_process_server_or_socket(self):
        original = self.pane
        server = original["tmux_server"]
        for pane in (None, dict(original, pane_pid=311), dict(original, tmux_server=dict(server, pid=301)),
                     dict(original, tmux_server=dict(server, socket_path="/fixture/other"))):
            with self.subTest(pane=pane):
                self.pane = pane
                self.assert_held()
        self.drv.pane_identity.side_effect = com8_seat.SeatUnavailable("cannot measure")
        self.assert_held()

    def test_rebind_to_same_coordinates_while_measuring_invalidates_the_drain(self):
        original = self.ent["relay_pane"]

        def rebind(seat):
            self.app._do_seat_bind(seat, "reader", relay=True)
            return "idle"

        self.drv.state.side_effect = rebind
        self.assert_held()
        self.assertEqual(self.ent["relay_pane"], original)
        self.assertIsNot(self.ent["relay_pane"], original)

    def test_replaced_identity_or_pending_launch_stops_delivery_after_measurement(self):
        for change in ("replace", "spawn", "retire", "disable", "move"):
            with self.subTest(change=change):
                def measure(seat):
                    if change == "replace":
                        self.app.identities["reader"] = dict(self.ent)
                    elif change == "spawn":
                        self.app.spawning.add("reader")
                    elif change == "retire":
                        self.app.retiring.add(seat)
                    elif change == "disable":
                        self.ent["seat_relay"] = False
                    else:
                        self.ent["seat"] = "%8"
                    return copy.deepcopy(self.pane)

                self.drv.pane_identity.side_effect = measure
                self.drv.pane_identity.reset_mock()
                self.assert_held()
                self.drv.pane_identity.assert_called_with("%7")
                self.app.identities["reader"] = self.ent
                self.ent.update(seat="%7", seat_relay=True)
                self.app.spawning.clear()
                self.app.retiring.clear()

    def test_each_message_requires_a_fresh_pane_and_idle_agent(self):
        for change in ("pane", "approval", "shell"):
            with self.subTest(change=change):
                def changed_after_submit(seat, text, *, relay_guard):
                    if change == "pane":
                        self.pane["pane_pid"] += 1
                    elif change == "approval":
                        self.drv.state.return_value = "approval"
                    else:
                        self.drv.is_agent_seat.return_value = False
                    return OBSERVED

                self.drv.send.side_effect = changed_after_submit
                self.drain()
                self.drv.send.assert_called_once()
                self.app._count_delivered.assert_called_once_with("reader", 1, 2)
                self.pane["pane_pid"] = 310
                self.drv.state.return_value = "idle"
                self.drv.is_agent_seat.return_value = True
                self.drv.send.reset_mock()
                self.app._count_delivered.reset_mock()


class RelayRecovery(unittest.TestCase):
    """Restart from the real identity file, inbox and cursor after simulated exits."""

    def daemon(self, folder, *, restart=False):
        with patch.object(com8, "state_root", return_value=folder), \
                patch.object(com8, "resolve_sock_dir", return_value=(folder, "fixture")), \
                patch.object(com8, "sessions_dir", return_value=folder), \
                patch.object(com8, "resolve_device", return_value=("test", "fixture")):
            app = com8.Com8()
        app.log = Mock()
        app._scan_sidecars = Mock(return_value={})
        app._seat = Mock(spec=com8_seat.SeatDriver)
        app._seat.pane_identity.side_effect = lambda seat: {
            "seat": seat, "pane_pid": 310, "tmux_server": {"pid": 300, "socket_path": "/fixture/tmux"}}
        app._seat.state.return_value = "idle"
        app._seat.is_agent_seat.return_value = True
        app._seat.send.return_value = OBSERVED

        def claim(name, boxed=False):
            app.identities[name] = dict(kind="local", sock=app.path(name), claimed_at=1.0)
            return {"ok": True}

        app._do_claim = claim
        if restart:
            app._load_identities()
        else:
            for name, seat in (("reader", "%7"), ("neighbor", "%8")):
                claim(name)
                self.assertTrue(app._do_seat_bind(seat, name, relay=True)["ok"])
            Path(app.mail_dir("reader")).mkdir(parents=True)
            Path(app.inbox_path("reader")).write_text("".join(
                json.dumps({"from_name": "writer", "text": text}) + "\n" for text in ("first", "second")))
        return app

    def test_restart_between_keys_and_cursor_does_not_type_again(self):
        class Interrupted(BaseException):
            pass

        for target in (1, 2):
            for phase in ("driver", "snapshot", "cursor", "counted"):
                with self.subTest(row=target, phase=phase), tempfile.TemporaryDirectory() as folder:
                    app = self.daemon(folder)
                    write = app._write_cursor

                    def send(seat, message, *, relay_guard):
                        if app._seat.send.call_count == target:
                            if phase == "snapshot":
                                app.identities["neighbor"]["card"] = {"note": "other change"}
                                app._persist_identities()
                            if phase in ("driver", "snapshot"):
                                raise Interrupted
                        return OBSERVED

                    def cursor(name, n):
                        if n == target and phase == "cursor":
                            raise Interrupted
                        write(name, n)
                        if n == target and phase == "counted":
                            raise Interrupted

                    app._seat.send.side_effect = send
                    app._write_cursor = cursor
                    with self.assertRaises(Interrupted):
                        app._deliver_pending("reader")
                    self.assertEqual(app._seat.send.call_count, target)

                    restored = self.daemon(folder, restart=True)
                    self.assertTrue(restored.identities["neighbor"]["seat_relay"])
                    if phase == "snapshot":
                        self.assertEqual(restored.identities["neighbor"]["card"]["note"], "other change")
                    for _ in range(2):
                        restored._deliver_pending("reader")
                    restored._seat.send.assert_not_called()
                    cur = target if phase == "counted" else target - 1
                    self.assertEqual(restored._read_cursor("reader"), cur)
                    self.assertIsNone(restored._pull_route_refusal("reader"))
                    rows, end = restored._pull_batch("reader", restored._inbox_lines("reader"), cur)
                    self.assertEqual([row["text"] for row in rows], ["first", "second"][cur:])
                    self.assertEqual(end, 2)
                    status = restored.build_status(fresh_probe=False)
                    self.assertIs(status["identities"]["reader"]["seat_relay"], False)
                    with patch.object(restored, "build_status", return_value=status):
                        agents = {a["name"]: a for a in restored._do_agents()["agents"]}
                    self.assertIs(agents["reader"]["seat_relay"], False)
                    self.assertIs(agents["neighbor"]["seat_relay"], True)

    def test_unreadable_or_invalid_cursor_cannot_replay_older_mail(self):
        with tempfile.TemporaryDirectory() as folder:
            app = self.daemon(folder)
            cursor = Path(app.cursor_path("reader"))
            cursor.mkdir()  # read raises OSError even when running as root
            app._deliver_pending("reader")
            app._seat.send.assert_not_called()
            cursor.rmdir()
            for bad in ("", "damaged", "-1", "1_0"):
                cursor.write_text(bad)
                app._deliver_pending("reader")
                app._seat.send.assert_not_called()
            app._write_cursor("reader", 1)
            app._deliver_pending("reader")
            app._seat.send.assert_called_once()
            self.assertIn("second", app._seat.send.call_args.args[1])

    def test_rearm_write_error_never_repeats_a_counted_row(self):
        with tempfile.TemporaryDirectory() as folder:
            app = self.daemon(folder)
            save = app._persist_identities

            def checkpoint():
                if app._read_cursor("reader"):
                    raise OSError("full")
                save()

            with patch.object(app, "_persist_identities", side_effect=checkpoint):
                app._deliver_pending("reader")
            self.assertEqual(app._read_cursor("reader"), 1)
            self.assertFalse(json.loads(Path(app.path("identities.json")).read_text())["reader"]["seat_relay"])
            app._deliver_pending("reader")
            self.assertEqual(app._read_cursor("reader"), 2)
            self.assertEqual(app._seat.send.call_count, 2)
            self.assertIn("second", app._seat.send.call_args.args[1])

    def test_clean_success_and_preflight_refusal_restore_opt_in(self):
        with tempfile.TemporaryDirectory() as folder:
            app = self.daemon(folder)
            app._seat.send.side_effect = [OBSERVED, com8_seat.SeatError("preflight")]
            app._deliver_pending("reader")
            restored = self.daemon(folder, restart=True)
            self.assertEqual(restored._read_cursor("reader"), 1)
            self.assertTrue(restored.identities["reader"]["seat_relay"])
            restored._deliver_pending("reader")
            restored._seat.send.assert_called_once()
            self.assertIn("second", restored._seat.send.call_args.args[1])
            again = self.daemon(folder, restart=True)
            self.assertEqual(again._read_cursor("reader"), 2)
            self.assertTrue(again.identities["reader"]["seat_relay"])


if __name__ == "__main__":
    unittest.main()
