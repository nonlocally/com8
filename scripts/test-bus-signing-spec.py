#!/usr/bin/env python3
"""The implementation decides every case as the Lean model does.

spec/lean exports one line per combination of mode, registry state, tampering,
time and replay, each with the decision `accepts Policy.spec` reaches. This
builds the same situation with real Ed25519 keys and requires
bus_signing.decide to return the same decision and the same reason. The table
is pinned by SHA-256; spec/lean/check.sh regenerates it from the model.
"""
import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import bus_signing as signing

SPEC = ROOT / "spec" / "lean"
NOW = 1000000
WINDOW = 300
SENT_AT = {"ok": NOW, "edge_past": NOW - WINDOW, "stale": NOW - WINDOW - 1,
           "edge_future": NOW + WINDOW, "future": NOW + WINDOW + 1}
AGENT = "a_" + "1" * 32
OTHER_AGENT = "a_" + "6" * 32
RECIPIENT = "a_" + "4" * 32
BODY = "the body that was signed"
CONTEXT = {"agent": AGENT, "name": "ada", "bus": "general", "recipient": RECIPIENT,
           "conversation": "c_11", "in_reply_to": "m_12"}
TAMPERED = {"agent": {"agent": OTHER_AGENT}, "name": {"name": "eve"}, "bus": {"bus": "elsewhere"},
            "recipient": {"recipient": "a_" + "9" * 32}, "conversation": {"conversation": "c_99"},
            "in_reply_to": {"in_reply_to": None}}


class ModelAgreement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="bus-signing-spec-")
        root = Path(cls.temp.name)
        signing.generate_key(root / "agent" / "key")
        signing.generate_key(root / "forger" / "key")
        cls.public = signing.public_key(root / "agent" / "key")
        cls.key_id = signing.key_id(base64.urlsafe_b64decode(cls.public + "="))
        cls.signed, cls.forged = {}, {}
        for time, sent_at in SENT_AT.items():
            fields = signing.envelope(agent=AGENT, name="ada", bus="general", recipient=RECIPIENT, body=BODY,
                                      key=cls.key_id, sent_at=sent_at, conversation="c_11",
                                      in_reply_to="m_12", nonce="9" * 32)
            cls.signed[time] = signing.sign_envelope(fields, root / "agent" / "key")
            # The same envelope under a signature another key made.
            cls.forged[time] = dict(fields, signature=signing.sign(
                root / "forger" / "key", signing.MESSAGE_NAMESPACE, signing.canonical(fields)))

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_the_table_is_the_pinned_export_of_the_model(self):
        raw = (SPEC / "cases.jsonl").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), (SPEC / "cases.sha256").read_text().split()[0])
        self.assertEqual(len(raw.splitlines()), 1623)

    def record(self, kind, sent_at):
        if kind == "unknown":
            return None
        record = {"public_key": self.public, "revoked_at": None, "reason": None}
        if kind == "revoked":
            record.update(revoked_at=sent_at + 1, reason="revoked")
        elif kind == "rotated_after":
            record.update(revoked_at=sent_at + 1, reason="rotated")
        elif kind == "rotated_before":
            record.update(revoked_at=sent_at, reason="rotated")
        return record

    def decide(self, case):
        context = dict(CONTEXT, **TAMPERED.get(case["tamper"], {}))
        signed = None
        if case["signed"]:
            signed = (self.forged if case["tamper"] == "signature" else self.signed)[case["time"]]
        record = self.record(case["registry"], SENT_AT[case["time"]])

        def lookup(key_id):
            # One key id, registered to one agent; `shared` is a registry that
            # let a second agent enrol the same key.
            if key_id != self.key_id or (context["agent"] != AGENT and case["registry"] != "shared"):
                return None
            return record

        return signing.decide(case["mode"], signed, "another body" if case["tamper"] == "body" else BODY,
                              lookup=lookup, seen=lambda nonce: case["replay"] and nonce == "9" * 32,
                              now=NOW, past=WINDOW, future=WINDOW, **context)

    def test_every_case_is_decided_as_the_model_decides_it(self):
        cases = [json.loads(line) for line in (SPEC / "cases.jsonl").read_text().splitlines()]
        differing = []
        outcomes = set()
        for case in cases:
            expected = (case["decision"], case["detail"])
            outcomes.add(expected)
            if self.decide(case) != expected:
                differing.append((case, self.decide(case)))
        self.assertEqual(differing[:5], [])
        # Every reason the model has is reached by some case, so agreement is
        # not agreement on a few easy rows.
        self.assertEqual(outcomes, {("accept", "silent"), ("accept", "unverified"), ("accept", "verified")} | {
            ("reject", reason) for reason in (
                "unsigned", "unknown_key", "wrong_agent", "wrong_name", "wrong_bus", "wrong_recipient",
                "wrong_conversation", "wrong_body", "bad_signature", "revoked_key", "superseded_key",
                "stale", "from_the_future", "replay")})


if __name__ == "__main__":
    unittest.main()
