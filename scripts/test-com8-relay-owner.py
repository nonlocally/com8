#!/usr/bin/env python3
"""Check relay ownership and ordered delivery in memory, without a tmux server."""
import copy
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, call

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import com8
import com8_seat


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
        drv.send.return_value = {"ok": True}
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
                def changed_after_submit(seat, text):
                    if change == "pane":
                        self.pane["pane_pid"] += 1
                    elif change == "approval":
                        self.drv.state.return_value = "approval"
                    else:
                        self.drv.is_agent_seat.return_value = False
                    return {"ok": True}

                self.drv.send.side_effect = changed_after_submit
                self.drain()
                self.drv.send.assert_called_once()
                self.app._count_delivered.assert_called_once_with("reader", 1, 2)
                self.pane["pane_pid"] = 310
                self.drv.state.return_value = "idle"
                self.drv.is_agent_seat.return_value = True
                self.drv.send.reset_mock()
                self.app._count_delivered.reset_mock()


if __name__ == "__main__":
    unittest.main()
