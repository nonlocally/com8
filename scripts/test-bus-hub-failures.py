#!/usr/bin/env python3
"""The broker's failure log: refusals, heartbeat gaps, opt-in client uploads and the admin export.

A real in-process Broker in a temporary directory with an injected clock; no network.
"""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.dont_write_bytecode = True
from bus_broker import Broker, LIVE_TTL
from bus_failures import hash_id
import bus

SECRET_INVITE = "commbus1.eyJ1cmwiOiJodHRwczovL2h1Yi5leGFtcGxlIn0"
HOSTILE = ["laptop-7.tail1234.ts.net", "100.101.102.103", "https://hub.example.org", SECRET_INVITE]


class HubFailures(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bus-hub-failures-")
        self.now = [1800000000.0]
        self.b = Broker(self.tmp.name, clock=lambda: self.now[0])
        self.admin = self.b.admin_token

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, op, token=None, **fields):
        result = self.b.handle(self.admin if token is None else token, {"op": op, **fields})
        self.assertTrue(result.get("ok"), result)
        return result

    def handle(self, op, token=None, **fields):
        return self.b.handle(self.admin if token is None else token, {"op": op, **fields})

    def join(self, device="peer"):
        invite = self.call("invite", bus="general")
        return self.call("redeem", token="", invite=invite["invite"], device=device)

    def export(self, **fields):
        return self.call("failure_export", **fields)["events"]

    def all_files_text(self):
        return "".join(p.read_text() for p in Path(self.tmp.name).rglob("failures*.jsonl*") if p.is_file())

    def test_auth_rejection_is_logged_without_the_token(self):
        bad = "x" * 40 + "fixture-only-bad-token"
        self.assertFalse(self.handle("snapshot", token=bad)["ok"])
        (event,) = self.export()
        self.assertEqual((event["source"], event["component"], event["reason"], event["code"], event["op"]),
                         ("hub", "hub_auth", "auth_rejected", "unauthorized", "snapshot"))
        self.assertNotIn("fixture-only-bad-token", self.all_files_text())

    def test_registration_and_delivery_rejections(self):
        peer = self.join()
        self.assertFalse(self.handle("register", token=peer["token"], session_key="s", name="n", bus="private-x")["ok"])
        self.assertFalse(self.handle("send", token=peer["token"], sender="a_nope", target="b", bus="general",
                                     message="hello " + HOSTILE[0])["ok"])
        reasons = [(e["component"], e["reason"]) for e in self.export()]
        self.assertIn(("hub_register", "registration_rejected"), reasons)
        self.assertIn(("hub_delivery", "delivery_rejected"), reasons)
        text = self.all_files_text()
        for value in HOSTILE + ["hello", "a_nope"]:
            self.assertNotIn(value, text)

    def test_heartbeat_gap_is_a_closed_episode(self):
        peer = self.join()
        agent = self.call("register", token=peer["token"], session_key="s", name="worker", bus="general")["id"]
        self.call("heartbeat", token=peer["token"], agents=[{"id": agent, "status": "live"}])
        self.assertEqual(self.export(), [])  # no gap yet
        self.now[0] += LIVE_TTL + 255
        self.call("heartbeat", token=peer["token"], agents=[{"id": agent, "status": "live"}])
        failure, recovery = self.export()
        self.assertEqual((failure["event"], recovery["event"]), ("failure", "recovery"))
        self.assertEqual(recovery["reason"], "heartbeat_gap")
        self.assertEqual(recovery["duration_s"], LIVE_TTL + 255)
        self.assertEqual(recovery["agent"], hash_id(agent))
        self.assertNotIn(agent, self.all_files_text())

    def test_upload_is_redacted_on_intake_and_attributed_to_a_hashed_device(self):
        peer = self.join()
        events = [{"event": "failure", "ts": self.now[0], "component": "status", "reason": "hub_unreachable",
                   "source": "hub", "error": HOSTILE[0], "op": HOSTILE[1], "device": "spoofed"},
                  {"event": "failure", "ts": self.now[0], "component": HOSTILE[0], "reason": "x"},
                  "not an object"]
        result = self.call("failure_report", token=peer["token"], events=events)
        self.assertEqual((result["accepted"], result["dropped"]), (1, 2))
        (event,) = self.export()
        self.assertEqual(event["source"], "client")
        self.assertEqual(event["device"], hash_id(peer["principal"]))
        self.assertNotEqual(event["device"], hash_id("spoofed"))
        text = self.all_files_text()
        for value in HOSTILE:
            self.assertNotIn(value, text)

    def test_upload_is_bounded(self):
        peer = self.join()
        self.assertFalse(self.handle("failure_report", token=peer["token"], events=[{}] * 501)["ok"])
        self.assertFalse(self.handle("failure_report", token=peer["token"], events="no")["ok"])

    def test_export_is_admin_only_and_validates(self):
        peer = self.join()
        refused = self.handle("failure_export", token=peer["token"])
        self.assertEqual(refused["code"], "forbidden")
        self.assertFalse(self.handle("failure_export", since="yesterday")["ok"])
        self.assertFalse(self.handle("failure_export", limit=0)["ok"])

    def test_export_since_limit_and_retention(self):
        for _ in range(3):
            self.handle("snapshot", token="y" * 40)
            self.now[0] += 86400
        self.assertEqual(len(self.export(since=self.now[0] - 86400 * 1.5)), 1)
        self.assertEqual(len(self.export(limit=2)), 2)
        with mock.patch.dict(os.environ, {"BUS_FAILURE_RETENTION_DAYS": "2"}):
            short = Broker(self.tmp.name, clock=lambda: self.now[0])
        result = short.handle(self.admin, {"op": "failure_export"})
        self.assertEqual(result["retention_days"], 2)
        # Events older than two days are pruned from disk, not only hidden.
        self.assertEqual(len(result["events"]), 2)
        self.assertEqual(len(self.b.failures.events()), 2)

    def test_hub_files_are_private(self):
        self.handle("snapshot", token="z" * 40)
        for path in Path(self.tmp.name).rglob("failures.jsonl"):
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")


class ClientUploadAndExport(unittest.TestCase):
    """`bus failures upload` and `bus failures export`, against the in-process broker through a stubbed request."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bus-failure-upload-")
        self.env = mock.patch.dict(os.environ, {"COMM_STATE": self.tmp.name})
        self.env.start()
        self.broker = Broker(os.path.join(self.tmp.name, "hub"))
        invite = self.broker.handle(self.broker.admin_token, {"op": "invite", "bus": "general"})["invite"]
        peer = self.broker.handle("", {"op": "redeem", "invite": invite, "device": "peer"})
        self.conn = {"url": "https://hub.example", "token": peer["token"]}
        self.admin_conn = {"url": "https://hub.example", "token": self.broker.admin_token}

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def stub(self, conn):
        def request(_conn, op, **fields):
            result = self.broker.handle(conn["token"], {"op": op, **fields})
            if not result.get("ok"):
                raise bus.BusError(result["error"], result.get("code"))
            return result
        return request

    def test_upload_sends_only_new_events(self):
        for reason in ("hub_unreachable", "credential_missing"):
            bus.log_failure("status", reason=reason, dedupe=False)
        args = bus.parser().parse_args(["failures", "upload"])
        with mock.patch.object(bus, "connection", return_value=self.conn), \
                mock.patch.object(bus, "request", self.stub(self.conn)):
            first = bus.run(args)
            second = bus.run(args)
        self.assertEqual((first["sent"], first["accepted"]), (2, 2))
        self.assertEqual(second["sent"], 0)

        out = io.StringIO()
        with mock.patch.object(bus, "connection", return_value=self.admin_conn), \
                mock.patch.object(bus, "request", self.stub(self.admin_conn)), redirect_stdout(out):
            bus.run(bus.parser().parse_args(["failures", "export"]))
        lines = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(sorted(e["reason"] for e in lines if e["source"] == "client"),
                         ["credential_missing", "hub_unreachable"])


if __name__ == "__main__":
    unittest.main()
