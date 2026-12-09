#!/usr/bin/env python3
"""`bus status --no-start --wait` retries with jittered exponential backoff, and `--exit-code` maps health.

Sleeping and jitter go through two seams in lib/bus.py, so no case waits for real.
The restore case is real: a state directory with no credential, whose credential
appears while the wait loop is running, must end ok instead of reporting a lost seat.
"""
import io
import json
import os
from pathlib import Path
import subprocess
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


class WaitFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bus-status-wait-")
        self.env = mock.patch.dict(os.environ, {"COMM_STATE": self.tmp.name})
        self.env.start()
        self.bus = Path(self.tmp.name) / "bus"
        self.sleeps = []
        self.clock = [0.0]

        def sleep(seconds):
            self.sleeps.append(seconds)
            self.clock[0] += seconds
        self.patches = [
            mock.patch.object(bus, "_sleep", sleep),
            mock.patch.object(bus, "_jitter", lambda low, high: high),  # the top of the range, deterministic
            mock.patch.object(bus, "worker_is_alive", return_value=True),
            mock.patch.object(bus.time, "monotonic", lambda: self.clock[0]),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in self.patches:
            patch.stop()
        self.env.stop()
        self.tmp.cleanup()

    def install_client(self):
        self.bus.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.bus / "client.json").write_text(json.dumps(CLIENT))
        (self.bus / "worker.json").write_text(json.dumps({"state": "running", "pid": os.getpid(), "heartbeat_at": time.time()}))

    def run_status(self, *flags, request=None):
        args = bus.parser().parse_args(["status", "--no-start", "--json", *flags])
        with mock.patch.object(bus, "request", request or mock.Mock(return_value=SNAPSHOT)):
            return bus.run(args)


class WaitLoop(WaitFixture):
    def test_without_wait_is_one_observation_and_unchanged(self):
        result = self.run_status()
        self.assertEqual(result["health"], "degraded")
        self.assertNotIn("attempts", result)
        self.assertEqual(self.sleeps, [])

    def test_backoff_doubles_and_is_capped(self):
        result = self.run_status("--wait", "100", "--interval", "1", "--max-interval", "5")
        self.assertEqual(self.sleeps[:5], [1, 2, 4, 5, 5])
        self.assertEqual(result["health"], "degraded")
        self.assertEqual(result["attempts"], len(self.sleeps) + 1)

    def test_total_wait_never_exceeds_the_budget(self):
        result = self.run_status("--wait", "10", "--interval", "4", "--max-interval", "4")
        self.assertLessEqual(self.clock[0], 10)
        self.assertEqual(sum(self.sleeps), 10)
        self.assertEqual(result["waited_seconds"], 10)

    def test_credential_that_appears_during_the_wait_ends_ok(self):
        # The restore finishes between the second and third attempt.
        real_sleep = bus._sleep

        def sleep(seconds):
            real_sleep(seconds)
            if len(self.sleeps) == 2:
                self.install_client()
        with mock.patch.object(bus, "_sleep", sleep):
            result = self.run_status("--wait", "60")
        self.assertEqual(result["health"], "ok")
        self.assertEqual(result["attempts"], 3)
        self.assertEqual([h["health"] for h in result["history"]], ["degraded", "degraded", "ok"])
        self.assertEqual(result["history"][0]["reasons"], ["credential_missing", "state_dir_new"])
        self.assertEqual(result["history"][1]["reasons"], ["credential_missing"])

    def test_rejected_credential_stops_at_once(self):
        self.install_client()
        refused = bus.BusError("unauthorized", http_status=401)
        result = self.run_status("--wait", "60", request=mock.Mock(side_effect=refused))
        self.assertEqual((result["health"], result["attempts"]), ("failed", 1))
        self.assertEqual(self.sleeps, [])

    def test_ok_on_first_attempt_does_not_sleep(self):
        self.install_client()
        result = self.run_status("--wait", "60")
        self.assertEqual((result["health"], result["attempts"]), ("ok", 1))
        self.assertEqual(self.sleeps, [])

    def test_history_holds_no_credential_data(self):
        self.install_client()
        result = self.run_status("--wait", "5")
        self.assertNotIn("fixture-only-credential", json.dumps(result))

    def test_jitter_is_full_jitter_with_a_floor(self):
        with mock.patch.object(bus, "_jitter", lambda low, high: low):
            self.assertEqual(bus.status_backoff_delay(3, 1, 30), 0.1)
        calls = []
        with mock.patch.object(bus, "_jitter", lambda low, high: calls.append((low, high)) or high):
            self.assertEqual(bus.status_backoff_delay(3, 1, 30), 8)
            self.assertEqual(bus.status_backoff_delay(10, 1, 30), 30)
        self.assertEqual(calls, [(0, 8), (0, 30)])

    def test_bad_arguments_and_requires_no_start(self):
        for flags in (["--wait", "-1"], ["--wait", "5", "--interval", "0"], ["--wait", "5", "--max-interval", "0"]):
            with self.assertRaises(bus.BusError):
                self.run_status(*flags)
        args = bus.parser().parse_args(["status", "--wait", "5"])
        with self.assertRaises(bus.BusError):
            bus.run(args)


class ExitCodes(WaitFixture):
    def run_with_exit_code(self, **kwargs):
        out = io.StringIO()
        args = bus.parser().parse_args(["status", "--no-start", "--json", "--exit-code"])
        with redirect_stdout(out), mock.patch.object(bus, "request", kwargs.get("request") or mock.Mock(return_value=SNAPSHOT)):
            result = bus.run(args)
        self.assertIsInstance(result, bus._CommandResult)
        # Output is printed by run (main does not print a _CommandResult) and is valid JSON.
        self.assertEqual(json.loads(out.getvalue())["health"], result.data["health"])
        return result.exit_code

    def test_ok_degraded_failed(self):
        self.assertEqual(self.run_with_exit_code(), bus.STATUS_EXIT["degraded"])  # nothing installed yet
        self.install_client()
        self.assertEqual(self.run_with_exit_code(), 0)
        (self.bus / "client.json").write_text("{")
        self.assertEqual(self.run_with_exit_code(), bus.STATUS_EXIT["failed"])
        self.assertEqual(sorted(bus.STATUS_EXIT.values()), [0, 3, 4])


class CliProcess(unittest.TestCase):
    def test_cli_exit_code_and_wait_with_no_credential(self):
        with tempfile.TemporaryDirectory(prefix="bus-status-wait-cli-") as tmp:
            env = dict(os.environ, COMM_STATE=tmp, PYTHONDONTWRITEBYTECODE="1")
            started = time.monotonic()
            done = subprocess.run([str(ROOT / "bin/communicate"), "bus", "status", "--no-start", "--json",
                                   "--wait", "1", "--interval", "0.2", "--exit-code"],
                                  env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, bus.STATUS_EXIT["degraded"], done.stderr)
            payload = json.loads(done.stdout)
            self.assertGreaterEqual(payload["attempts"], 2)
            self.assertGreaterEqual(time.monotonic() - started, 0.9)
            self.assertEqual(payload["reasons"], ["credential_missing"])


if __name__ == "__main__":
    unittest.main()
