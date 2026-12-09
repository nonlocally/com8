#!/usr/bin/env python3
"""`bus status` reports tri-state health with reason codes.

A single failing reading must say *why*: a credential file that is missing is not
one that is unreadable or corrupt, nor a state directory that was only just
created (a restore that has not finished), nor a hub that did not answer.
The cases use an isolated state directory and a stubbed hub request; no network.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.dont_write_bytecode = True
import bus

HUB = "https://hub.example"
SNAPSHOT = {"server_id": "fixture-server", "buses": [{"name": "general"}]}


class StatusHealth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bus-status-health-")
        self.env = mock.patch.dict(os.environ, {"COMM_STATE": self.tmp.name})
        self.env.start()
        self.bus = Path(self.tmp.name) / "bus"

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def write_client(self, text=None, default=HUB):
        self.bus.mkdir(mode=0o700, parents=True, exist_ok=True)
        if text is None:
            text = json.dumps({"connections": {HUB: {"url": HUB, "token": "fixture-only-credential"}}, "default": default})
        (self.bus / "client.json").write_text(text)

    def write_worker(self, heartbeat_age=1, state="running"):
        self.bus.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.bus / "worker.json").write_text(json.dumps(
            {"state": state, "pid": os.getpid(), "heartbeat_at": time.time() - heartbeat_age}))

    def status(self, *flags, request=None):
        args = bus.parser().parse_args(["status", "--no-start", "--json", *flags])
        stub = request or mock.Mock(return_value=SNAPSHOT)
        # The worker's lock is not held by the test, so its liveness is stubbed.
        with mock.patch.object(bus, "request", stub), \
                mock.patch.object(bus, "worker_is_alive", return_value=True):
            return bus.run(args)

    def test_healthy_is_ok_with_no_reasons(self):
        self.write_client()
        self.write_worker()
        result = self.status()
        self.assertEqual((result["health"], result["reasons"]), ("ok", []))
        self.assertTrue(result["configured"] and result["reachable"] and result["worker_recent"])

    def test_fresh_state_directory_is_degraded_not_failed(self):
        # A restore that has not put the state back yet: nothing exists, so the call creates the directory.
        result = self.status()
        self.assertFalse(result["configured"])
        self.assertEqual(result["reasons"], ["credential_missing", "state_dir_new"])
        self.assertEqual(result["health"], "degraded")

    def test_missing_credential_in_existing_directory_is_degraded_missing_only(self):
        self.bus.mkdir(mode=0o700, parents=True)
        result = self.status()
        self.assertEqual(result["reasons"], ["credential_missing"])
        self.assertEqual(result["health"], "degraded")
        self.assertFalse(result["configured"])

    def test_corrupt_credential_is_failed_and_does_not_crash(self):
        self.write_client('{"connections": {"https://hub.exa')  # a half-written file
        result = self.status()
        self.assertEqual(result["reasons"], ["credential_corrupt"])
        self.assertEqual(result["health"], "failed")
        self.assertFalse(result["configured"])
        self.assertNotIn("token", json.dumps(result))

    def test_wrong_shape_is_corrupt(self):
        self.write_client("[1, 2]")
        self.assertEqual(self.status()["reasons"], ["credential_corrupt"])

    def test_unreadable_credential_is_failed(self):
        self.write_client()
        real = Path.read_text

        def deny(path, *a, **k):
            if path.name == "client.json":
                raise PermissionError(13, "denied")
            return real(path, *a, **k)
        with mock.patch.object(Path, "read_text", deny):
            result = self.status()
        self.assertEqual(result["reasons"], ["credential_unreadable"])
        self.assertEqual(result["health"], "failed")

    def test_no_default_hub_is_failed(self):
        self.write_client(default=None)
        result = self.status()
        self.assertEqual(result["reasons"], ["no_hub_selected"])
        self.assertEqual(result["health"], "failed")

    def test_unreachable_hub_is_degraded(self):
        self.write_client()
        self.write_worker()
        result = self.status(request=mock.Mock(side_effect=bus.BusError("hub unreachable: timed out")))
        self.assertEqual(result["reasons"], ["hub_unreachable"])
        self.assertEqual(result["health"], "degraded")
        self.assertFalse(result["reachable"])

    def test_server_error_is_unreachable_and_auth_refusal_is_rejected(self):
        self.write_client()
        self.write_worker()
        five = bus.BusError("hub rejected request (HTTP 503)", http_status=503)
        self.assertEqual(self.status(request=mock.Mock(side_effect=five))["reasons"], ["hub_unreachable"])
        for code in (401, 403):
            refused = bus.BusError("unauthorized", http_status=code)
            result = self.status(request=mock.Mock(side_effect=refused))
            self.assertEqual(result["reasons"], ["hub_rejected"])
            self.assertEqual(result["health"], "failed")

    def test_stale_worker_is_degraded(self):
        self.write_client()
        self.write_worker(heartbeat_age=600)
        result = self.status()
        self.assertEqual(result["reasons"], ["worker_stale"])
        self.assertEqual(result["health"], "degraded")

    def test_dead_worker_is_degraded(self):
        self.write_client()
        self.write_worker()
        args = bus.parser().parse_args(["status", "--no-start", "--json"])
        with mock.patch.object(bus, "request", mock.Mock(return_value=SNAPSHOT)), \
                mock.patch.object(bus, "worker_is_alive", return_value=False):
            result = bus.run(args)
        self.assertEqual(result["reasons"], ["worker_not_running"])
        self.assertEqual(result["health"], "degraded")

    def test_existing_fields_are_unchanged(self):
        self.write_client()
        self.write_worker()
        result = self.status()
        for key in ("ok", "configured", "hub", "worker", "worker_recent", "worker_alive", "reachable", "server_id", "buses"):
            self.assertIn(key, result)

    def test_failed_outranks_degraded(self):
        self.assertEqual(bus.classify_health(["hub_unreachable", "credential_corrupt"]), "failed")
        self.assertEqual(bus.classify_health(["worker_stale"]), "degraded")
        self.assertEqual(bus.classify_health([]), "ok")


if __name__ == "__main__":
    unittest.main()
