#!/usr/bin/env python3
"""The client failure log: structured JSONL events, private and rotated, redacted by construction.

Isolated state directories, a stubbed hub request and injected clocks; no network.
"""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.dont_write_bytecode = True
import bus
import bus_failures
from bus_failures import FailureLog, redact, hash_id

SECRETS = [
    "commbus1.eyJ1cmwiOiJodHRwczovL2h1Yi5leGFtcGxlIiwiaW52aXRlIjoic2VjcmV0In0",
    "fixture-only-device-credential-0123456789abcdef0123456789",
    "Bearer abcdefabcdefabcdefabcdefabcdefabcdef",
    "laptop-7.tail1234.ts.net", "hub.example.org", "100.101.102.103", "10.0.0.7", "fe80::1",
    "https://hub.example.org/v1", '{"connections": {}}', "p_principal_id_value", "a_agent_id_value",
]


class Redaction(unittest.TestCase):
    def hostile(self):
        event = {"event": "failure", "ts": 1.0, "component": "status", "reason": "hub_unreachable"}
        for i, value in enumerate(SECRETS):
            event["extra%d" % i] = value
        for key in ("op", "code", "health", "source", "version"):
            event[key] = SECRETS[len(key) % len(SECRETS)]
        event["reasons"] = SECRETS + ["hub_unreachable"]
        event["device"] = "p_principal_id_value"
        event["agent"] = "a_agent_id_value"
        event["token"] = SECRETS[1]
        event["error"] = "hub unreachable: connect to 100.101.102.103 (laptop-7.tail1234.ts.net) failed"
        return event

    def test_no_secret_hostname_ip_or_id_survives(self):
        clean = redact(self.hostile())
        text = json.dumps(clean)
        for value in SECRETS + ["tail1234", "ts.net", "100.101", "Bearer", "commbus1", "error", "token"]:
            self.assertNotIn(value, text)
        self.assertEqual(clean["reasons"], ["hub_unreachable"])
        self.assertTrue(clean["device"].startswith("h_") and len(clean["device"]) == 18)
        self.assertEqual(clean["device"], hash_id("p_principal_id_value"))
        self.assertEqual(redact(clean), clean)  # idempotent: a hash is not hashed again

    def test_closed_vocabularies(self):
        base = {"event": "failure", "ts": 1, "component": "status", "reason": "hub_unreachable"}
        self.assertIsNone(redact({**base, "reason": "p_principal_id_value"}))
        self.assertIsNone(redact({**base, "component": "a_agent_id_value"}))
        clean = redact({**base, "op": "p_principal_id_value", "code": "a_agent", "health": "fine", "source": "me"})
        for key in ("op", "code", "health"):
            self.assertNotIn(key, clean)
        self.assertNotIn("source", clean)
        self.assertEqual(redact({**base, "op": "register", "code": "unauthorized"})["op"], "register")

    def test_every_status_reason_code_is_in_the_vocabulary(self):
        import inspect
        src = inspect.getsource(bus)
        for code in ("credential_missing", "state_dir_new", "credential_unreadable", "credential_corrupt",
                     "no_hub_selected", "hub_unreachable", "hub_rejected", "worker_stale", "worker_not_running"):
            self.assertIn('"%s"' % code, src)
            self.assertIn(code, bus_failures.REASONS)

    def test_reason_and_free_text_must_be_plain_words(self):
        for bad in ("hub.example", "10.0.0.1", "a b", "x/y", "Hub", "", "k:v", "a" * 65):
            self.assertIsNone(redact({"event": "failure", "ts": 1, "component": "status", "reason": bad}))
        self.assertIsNone(redact({"event": "other", "ts": 1, "component": "status", "reason": "x"}))

    def test_numbers_must_be_finite_and_version_shape_is_strict(self):
        clean = redact({"event": "failure", "ts": 1, "component": "status", "reason": "hub_unreachable", "duration_s": float("nan"),
                        "streak": True, "version": "10.0.0.1"})
        self.assertNotIn("duration_s", clean)
        self.assertNotIn("streak", clean)
        self.assertNotIn("version", clean)
        self.assertEqual(redact({"event": "failure", "ts": 1, "component": "status", "reason": "hub_unreachable",
                                 "version": "0.7.1"})["version"], "0.7.1")

    def test_reason_for_error(self):
        E = bus.BusError
        self.assertEqual(bus_failures.reason_for_error(E("x", http_status=401)), "hub_rejected")
        self.assertEqual(bus_failures.reason_for_error(E("x", "unauthorized")), "hub_rejected")
        self.assertEqual(bus_failures.reason_for_error(E("hub unreachable: timed out")), "hub_unreachable")
        self.assertEqual(bus_failures.reason_for_error(E("x", http_status=503)), "hub_unreachable")
        self.assertEqual(bus_failures.reason_for_error(E("x", "limit")), "hub_rate_limited")
        self.assertEqual(bus_failures.reason_for_error(E("bad name"), "register"), "register_failed")
        self.assertEqual(bus_failures.reason_for_error(E("bad name"), "send"), "command_failed")


class Log(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bus-failure-log-")
        self.root = Path(self.tmp.name) / "bus"
        self.now = [1000.0]
        self.log = FailureLog(self.root, "client", clock=lambda: self.now[0])

    def tearDown(self):
        self.tmp.cleanup()

    def test_private_files(self):
        self.log.failure("status", "hub_unreachable")
        for name in ("failures.jsonl", "failures-open.json", "failures.lock"):
            self.assertEqual(oct((self.root / name).stat().st_mode & 0o777), "0o600", name)

    def test_streak_dedupe_and_recovery_duration(self):
        self.assertIsNotNone(self.log.failure("worker_poll", "hub_unreachable", dedupe=True))
        for _ in range(4):
            self.now[0] += 5
            self.assertIsNone(self.log.failure("worker_poll", "hub_unreachable", dedupe=True))
        self.now[0] += 10
        (recovery,) = self.log.recovered("worker_poll")
        self.assertEqual((recovery["streak"], recovery["duration_s"], recovery["recovered_at"]), (5, 30.0, 1030.0))
        self.assertEqual([e["event"] for e in self.log.events()], ["failure", "recovery"])
        self.assertEqual(self.log.recovered("worker_poll"), [])  # nothing open any more

    def test_without_dedupe_every_failure_is_written_with_its_streak(self):
        for _ in range(3):
            self.log.failure("status", "credential_missing")
        self.assertEqual([e["streak"] for e in self.log.events()], [1, 2, 3])

    def test_keep_leaves_current_reasons_open(self):
        self.log.failure("status", "credential_missing")
        self.log.failure("status", "hub_unreachable")
        closed = self.log.recovered("status", keep=("hub_unreachable",))
        self.assertEqual([e["reason"] for e in closed], ["credential_missing"])

    def test_size_rotation_keeps_backups_and_reads_in_order(self):
        log = FailureLog(self.root, "client", max_bytes=400, backups=2, clock=lambda: self.now[0])
        for i in range(30):
            self.now[0] += 1
            log.failure("status", "hub_unreachable")
        names = sorted(p.name for p in self.root.glob("failures.jsonl*"))
        self.assertEqual(names, ["failures.jsonl", "failures.jsonl.1", "failures.jsonl.2"])
        self.assertLess(sum(p.stat().st_size for p in self.root.glob("failures.jsonl*")), 3 * 400 + 600)
        stamps = [e["ts"] for e in log.events()]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(stamps[-1], self.now[0])

    def test_never_raises(self):
        broken = FailureLog(Path("/proc/forbidden/bus"), "client")
        self.assertIsNone(broken.failure("status", "hub_unreachable"))
        self.assertEqual(broken.recovered("status"), [])

    def test_hostile_fields_are_redacted_on_disk(self):
        self.log.failure("delivery", "delivery_failed", agent="a_agent_id_value", error=SECRETS[0], op="send")
        text = (self.root / "failures.jsonl").read_text()
        for value in SECRETS:
            self.assertNotIn(value, text)


HUB = "https://hub.example"
SNAPSHOT = {"server_id": "fixture-server", "buses": []}


class ClientIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bus-failure-int-")
        self.env = mock.patch.dict(os.environ, {"COMM_STATE": self.tmp.name})
        self.env.start()
        self.bus = Path(self.tmp.name) / "bus"
        self.alive = mock.patch.object(bus, "worker_is_alive", return_value=True)
        self.alive.start()

    def tearDown(self):
        self.alive.stop()
        self.env.stop()
        self.tmp.cleanup()

    def status(self):
        with mock.patch.object(bus, "request", mock.Mock(return_value=SNAPSHOT)):
            return bus.run(bus.parser().parse_args(["status", "--no-start", "--json"]))

    def events(self):
        return bus.failure_log().events()

    def test_status_failure_then_recovery(self):
        self.status()
        self.bus.mkdir(exist_ok=True)
        (self.bus / "client.json").write_text(json.dumps(
            {"connections": {HUB: {"url": HUB, "token": SECRETS[1]}}, "default": HUB}))
        (self.bus / "worker.json").write_text(json.dumps({"state": "running", "pid": os.getpid(), "heartbeat_at": time.time()}))
        self.assertEqual(self.status()["health"], "ok")
        events = self.events()
        failures = [e for e in events if e["event"] == "failure"]
        recoveries = [e for e in events if e["event"] == "recovery"]
        self.assertEqual({e["reason"] for e in failures}, {"credential_missing", "state_dir_new"})
        self.assertEqual({e["reason"] for e in recoveries}, {"credential_missing", "state_dir_new"})
        self.assertTrue(all(e["component"] == "status" and e["source"] == "client" for e in events))
        self.assertTrue(all("duration_s" in e and "recovered_at" in e for e in recoveries))
        log_text = "".join(p.read_text() for p in self.bus.glob("failures*"))
        self.assertNotIn(SECRETS[1], log_text)
        self.assertNotIn("hub.example", log_text)

    def test_cli_failure_is_logged_with_reason_and_status(self):
        boom = bus.BusError("unauthorized", http_status=401)
        with mock.patch.object(sys, "argv", ["bus.py", "agents", "--json"]), \
                mock.patch.object(bus, "run", side_effect=boom), redirect_stderr(io.StringIO()):
            self.assertEqual(bus.main(), 1)
        (event,) = self.events()
        self.assertEqual((event["component"], event["reason"], event["op"], event["http_status"]),
                         ("cli", "hub_rejected", "agents", 401))

    def test_register_failure_reason(self):
        with mock.patch.object(sys, "argv", ["bus.py", "register", "--name", "x"]), \
                mock.patch.object(bus, "run", side_effect=bus.BusError("name taken")), redirect_stderr(io.StringIO()):
            bus.main()
        self.assertEqual(self.events()[0]["reason"], "register_failed")

    def test_worker_style_hooks_dedupe(self):
        for _ in range(3):
            bus.log_failure("worker_heartbeat", bus.BusError("hub unreachable: timed out"))
        bus.log_recovered("worker_heartbeat")
        events = self.events()
        self.assertEqual([e["event"] for e in events], ["failure", "recovery"])
        self.assertEqual(events[1]["streak"], 3)

    def test_failures_command_prints_redacted_lines_and_summary(self):
        bus.log_failure("status", reason="hub_unreachable", dedupe=False)
        out = io.StringIO()
        with redirect_stdout(out):
            result = bus.run(bus.parser().parse_args(["failures"]))
        self.assertEqual(result.exit_code, 0)
        lines = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(lines[0]["reason"], "hub_unreachable")
        summary = bus.run(bus.parser().parse_args(["failures", "--summary"]))
        self.assertEqual(summary["counts"], {"status/hub_unreachable/failure": 1})


if __name__ == "__main__":
    unittest.main()
