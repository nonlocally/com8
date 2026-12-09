#!/usr/bin/env python3
"""`bus status --no-start --track` debounces: alert only after N consecutive failing runs, clear after M ok runs.

State lives in the bus state directory (health-track.json). Each case uses an isolated state directory
and a stubbed hub request; nothing waits and nothing touches a network.
"""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.dont_write_bytecode = True
import bus

HUB = "https://hub.example"
SNAPSHOT = {"server_id": "fixture-server", "buses": []}
CLIENT = {"connections": {HUB: {"url": HUB, "token": "fixture-only-credential"}}, "default": HUB}


class Track(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bus-status-track-")
        self.env = mock.patch.dict(os.environ, {"COMM_STATE": self.tmp.name})
        self.env.start()
        self.bus = Path(self.tmp.name) / "bus"
        self.alive = mock.patch.object(bus, "worker_is_alive", return_value=True)
        self.alive.start()

    def tearDown(self):
        self.alive.stop()
        self.env.stop()
        self.tmp.cleanup()

    def good(self):
        self.bus.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.bus / "client.json").write_text(json.dumps(CLIENT))
        (self.bus / "worker.json").write_text(json.dumps({"state": "running", "pid": os.getpid(), "heartbeat_at": time.time()}))

    def bad(self):
        (self.bus / "client.json").unlink(missing_ok=True)

    def run_status(self, *flags):
        args = bus.parser().parse_args(["status", "--no-start", "--json", "--track", *flags])
        with mock.patch.object(bus, "request", mock.Mock(return_value=SNAPSHOT)):
            return bus.run(args)

    def test_alert_only_after_consecutive_failures_and_fires_once(self):
        self.good()
        self.bad()
        seen = [self.run_status("--failure-threshold", "3")["tracking"] for _ in range(5)]
        self.assertEqual([t["consecutive_failures"] for t in seen], [1, 2, 3, 4, 5])
        self.assertEqual([t["alert"] for t in seen], [False, False, True, True, True])
        self.assertEqual([t["transition"] for t in seen], [None, None, "fired", None, None])

    def test_one_ok_run_resets_the_count(self):
        self.good()
        self.bad()
        self.run_status("--failure-threshold", "3")
        self.run_status("--failure-threshold", "3")
        self.good()
        ok = self.run_status("--failure-threshold", "3")["tracking"]
        self.assertEqual((ok["consecutive_failures"], ok["consecutive_successes"], ok["alert"]), (0, 1, False))
        self.bad()
        again = self.run_status("--failure-threshold", "3")["tracking"]
        self.assertEqual((again["consecutive_failures"], again["alert"]), (1, False))

    def test_alert_clears_after_success_threshold_with_one_resolved_transition(self):
        self.good()
        self.bad()
        for _ in range(2):
            self.run_status("--failure-threshold", "2", "--success-threshold", "3")
        self.good()
        steps = [self.run_status("--failure-threshold", "2", "--success-threshold", "3")["tracking"] for _ in range(4)]
        self.assertEqual([t["alert"] for t in steps], [True, True, False, False])
        self.assertEqual([t["transition"] for t in steps], [None, None, "resolved", None])

    def test_a_flap_during_recovery_restarts_the_success_count(self):
        self.good()
        self.bad()
        self.run_status("--failure-threshold", "1", "--success-threshold", "2")
        self.good()
        self.run_status("--failure-threshold", "1", "--success-threshold", "2")
        self.bad()
        flap = self.run_status("--failure-threshold", "1", "--success-threshold", "2")["tracking"]
        self.assertEqual((flap["alert"], flap["consecutive_successes"]), (True, 0))

    def test_state_is_private_json_without_credentials(self):
        self.good()
        self.run_status()
        path = self.bus / "health-track.json"
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        data = json.loads(path.read_text())
        self.assertEqual(data["last_health"], "ok")
        self.assertNotIn("fixture-only-credential", path.read_text())

    def test_corrupt_track_file_is_treated_as_empty(self):
        self.good()
        (self.bus / "health-track.json").write_text("{not json")
        tracking = self.run_status()["tracking"]
        self.assertEqual((tracking["consecutive_failures"], tracking["alert"]), (0, False))

    def test_thresholds_are_validated_and_track_needs_no_start(self):
        self.good()
        for flags in (["--failure-threshold", "0"], ["--success-threshold", "0"]):
            with self.assertRaises(bus.BusError):
                self.run_status(*flags)
        with self.assertRaises(bus.BusError):
            bus.run(bus.parser().parse_args(["status", "--track"]))

    def exit_code(self, *flags):
        args = bus.parser().parse_args(["status", "--no-start", "--json", "--track", "--exit-code", *flags])
        with redirect_stdout(io.StringIO()), mock.patch.object(bus, "request", mock.Mock(return_value=SNAPSHOT)):
            return bus.run(args).exit_code

    def test_exit_code_is_zero_until_the_alert_fires_and_never_ok_while_latched(self):
        self.good()
        self.bad()
        self.assertEqual([self.exit_code("--failure-threshold", "2") for _ in range(3)],
                         [0, bus.STATUS_EXIT["degraded"], bus.STATUS_EXIT["degraded"]])
        self.good()
        # ok observation, but the alert is still latched until two ok runs: not reported as ok.
        self.assertEqual(self.exit_code("--failure-threshold", "2", "--success-threshold", "2"), bus.STATUS_EXIT["degraded"])
        self.assertEqual(self.exit_code("--failure-threshold", "2", "--success-threshold", "2"), 0)

    def test_failed_health_while_alerting_uses_the_failed_code(self):
        self.good()
        (self.bus / "client.json").write_text("{")
        self.assertEqual([self.exit_code("--failure-threshold", "2") for _ in range(2)], [0, bus.STATUS_EXIT["failed"]])


if __name__ == "__main__":
    unittest.main()
