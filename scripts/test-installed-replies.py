"""Negative controls for the installed and live seat reply checks."""
from pathlib import Path
import runpy
import unittest


checks = runpy.run_path(str(Path(__file__).with_name("qualify-installed.py")))


class InstalledReplies(unittest.TestCase):
    def test_only_explicit_local_reply_for_the_supplied_request(self):
        def check(reply, token="asker@local~request"):
            checks["check_local_reply"](reply, "worker", token, "answer")

        result = {"ok": True, "target": "worker", "from": "worker", "via": None,
                  "strict": True, "correlated": True, "reply_mode": "explicit",
                  "corr": "request", "reply": "answer"}
        check(result)
        checks["check_local_reply"](dict(result, target="worker@local", local_device="local"), "worker",
                                    "asker@local~request", "answer", device="local")
        with self.assertRaises(RuntimeError):
            checks["check_local_reply"](dict(result, target="worker@local", local_device="remote"), "worker",
                                        "asker@local~request", "answer", device="local")
        for key in result:
            with self.subTest(missing=key), self.assertRaises(RuntimeError):
                check({k: v for k, v in result.items() if k != key})
        for key, value in [("strict", 1), ("correlated", 1), ("ok", 1), ("via", "peer"),
                           ("from", "other"), ("target", "other"), ("reply", "different"),
                           ("reply_mode", "natural"), ("corr", "previous")]:
            with self.subTest(field=key), self.assertRaises(RuntimeError):
                check(dict(result, **{key: value}))
        for token in ("request", "asker~request", "asker@local~extra~request", "asker@local~"):
            with self.subTest(token=token), self.assertRaises(RuntimeError):
                check(result, token)

    def test_recovery_preserves_the_original_envelope_including_invalid_fields(self):
        def check(row):
            checks["check_bus_delivery"](row, sent, "https://hub.invalid", "a_box")

        sent = {"id": "m_reply", "reply_to": "m_reply", "target": "a_other", "sender": {"id": "a_worker"},
                "bus": "lab", "conversation_id": "c_task", "message": "done",
                "in_reply_to": "m_request", "correlation_version": 1}
        row = dict(sent, kind="dm", hub="https://hub.invalid", agent_id="a_box", msg_id="m_reply")
        check(row)
        for key, value in [("target", "a_box"), ("sender", {"id": "a_other"}), ("hub", "https://other.invalid"),
                           ("in_reply_to", "m_reply"), ("conversation_id", "c_other"), ("agent_id", "a_other"),
                           ("correlation_version", True), ("correlation_version", 1.0)]:
            with self.subTest(field=key, value=value), self.assertRaises(RuntimeError):
                check(dict(row, **{key: value}))
        for key in ("target", "in_reply_to", "correlation_version"):
            with self.subTest(missing=key), self.assertRaises(RuntimeError):
                check({k: v for k, v in row.items() if k != key})
        for key in ("in_reply_to", "correlation_version"):
            sent[key] = None
            row[key] = None
            check(row)
            del sent[key]
            with self.assertRaises(RuntimeError):
                check(row)
            del row[key]
            check(row)


if __name__ == "__main__":
    unittest.main()
