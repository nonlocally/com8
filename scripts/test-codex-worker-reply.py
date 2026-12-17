"""Offline worker attribution checks. No provider, MCP process or broker."""
import json
from pathlib import Path
import runpy
import time
import unittest
from unittest.mock import Mock, call, patch


ROOT = Path(__file__).resolve().parents[1]
gate = runpy.run_path(str(ROOT / "scripts/qualify-codex-run.py"))
parser = runpy.run_path(str(ROOT / "lib/codex_run.py"))
THREAD = "12345678-9abc-4def-8000-0123456789ab"
HUB = "http://127.0.0.1:1234"
SENT = {"id": "m_in", "conversation_id": "c_first"}
ANSWER = "A_seed B_queued"


class QueueReceipt(unittest.TestCase):
    def setUp(self):
        self.worker = "a_worker01"
        self.root = dict(SENT, ok=True, in_reply_to=None, correlation_version=1)
        self.sent = dict(self.root, status="accepted", target=self.worker)
        # The broker's receipt operation omits the target, even when queued.
        self.queued = dict(self.root, status="queued")

    def wait(self, bus, sent):
        with patch.object(time, "sleep"):
            gate["wait_for_queue"](bus, sent, self.worker, time.monotonic())

    def invalid(self, record, **changes):
        changes.update(in_reply_to=["m_parent"], correlation_version=[True, 1.0, 0, 2, None])
        for key, values in changes.items():
            missing = record.copy()
            del missing[key]
            yield missing
            for value in values:
                yield dict(record, **{key: value})

    def test_direct_and_interim_queue_receipts(self):
        for states in (["queued"], ["accepted", "leased", "queued"]):
            with self.subTest(states=states):
                bus = Mock(side_effect=[dict(self.root, status=s) for s in states])
                self.wait(bus, self.sent)
                self.assertEqual(bus.call_args_list, [call("receipt", self.sent["id"])] * len(states))

    def test_late_success_is_not_evidence_of_timely_delivery(self):
        for args in (("receipt", self.sent["id"]), ("inbox", "a_controller", "--json")):
            with self.subTest(args=args), patch.object(time, "monotonic", return_value=59.9) as clock:
                def delayed(*args):
                    clock.return_value = 60.1
                    return self.queued if args[0] == "receipt" else {"messages": [self.queued]}
                with self.assertRaisesRegex(gate["Failure"], "timed out"):
                    next(gate["poll_bus"](delayed, 0, "timed out", *args))

    def test_no_poll_after_deadline(self):
        bus = Mock(side_effect=[dict(self.root, status="leased"), self.queued])
        with patch.object(time, "monotonic", return_value=59.85) as clock, \
                patch.object(time, "sleep", side_effect=lambda _: setattr(clock, "return_value", 60.1)), \
                self.assertRaisesRegex(gate["Failure"], "timed out"):
            gate["wait_for_queue"](bus, self.sent, self.worker, 0)
        bus.assert_called_once_with("receipt", self.sent["id"])

    def test_send_must_identify_an_accepted_root_message(self):
        for sent in self.invalid(self.sent, id=["", 123], conversation_id=[" ", True],
                                 target=["a_other"], status=["failed"]):
            with self.subTest(sent=sent):
                bus = Mock(return_value=self.queued)
                with self.assertRaises(gate["Failure"]):
                    self.wait(bus, sent)
                bus.assert_not_called()

    def test_mismatched_interim_or_queued_receipt_fails_immediately(self):
        for status in ("accepted", "leased", "queued"):
            poll = dict(self.root, status=status)
            for receipt in self.invalid(poll, id=["m_other"], conversation_id=["c_other"]):
                with self.subTest(receipt=receipt):
                    bus = Mock(side_effect=[receipt, self.queued])
                    with self.assertRaises(gate["Failure"]):
                        self.wait(bus, self.sent)
                    bus.assert_called_once_with("receipt", self.sent["id"])


class WorkerReply(unittest.TestCase):
    def setUp(self):
        self.receipt = dict(ok=True, status="accepted", id="m_reply", in_reply_to=SENT["id"],
                            conversation_id="c_first", correlation_version=1, target="a_controller")
        self.item = dict(type="mcp_tool_call", server="com8_qualification", tool="bus_reply",
                         id="item_1", status="completed", error=None,
                         arguments={"id": "m_in", "from": "self", "hub": HUB, "message": ANSWER})

    def check(self, copies=1, thread=THREAD, phase="item.completed"):
        events = [dict(type="thread.started", thread_id=thread), dict(type="turn.started"),
                  *[dict(type=phase, item=self.item)] * copies,
                  dict(type="item.completed", item=dict(type="agent_message", text="DONE")),
                  dict(type="turn.completed")]
        return self.check_events(events)

    def check_events(self, events):
        self.item["result"] = {"content": [{"type": "text", "text": json.dumps(self.receipt)}]}
        return gate["tool_receipt"](list(map(json.dumps, events)), parser["completed_turn"],
                                    THREAD, HUB, SENT, "a_controller", ANSWER)

    def test_worker_call_must_finish_in_order_before_the_final_answer(self):
        thread = dict(type="thread.started", thread_id=THREAD)
        turn = dict(type="turn.started")
        start = dict(type="item.started", item=dict(self.item, status="in_progress"))
        update = dict(start, type="item.updated")
        done = dict(type="item.completed", item=self.item)
        final = dict(type="item.completed", item=dict(type="agent_message", phase="final_answer", text="DONE"))
        comment = dict(final, item=dict(final["item"], phase="commentary"))
        end = dict(type="turn.completed")
        for body in ([turn, done, final], [turn, comment, start, update, done, comment, final]):
            self.assertEqual(self.check_events([thread, *body, end]), self.receipt)
        with self.assertRaises(gate["Failure"]):
            self.check_events([start, thread, turn, done, final, end])
        for case, body in (
            ("before turn", [start, turn, done, final]),
            ("late start", [turn, done, start, final]),
            ("late completion", [turn, start, final, done]),
            ("after final", [turn, final, start, done]),
            ("late update", [turn, done, update, final]),
            ("duplicate start", [turn, start, start, done, final]),
            ("different id", [turn, dict(start, item=dict(start["item"], id="other")), done, final]),
        ):
            with self.subTest(case=case), self.assertRaises(gate["Failure"]):
                self.check_events([thread, *body, end])

    def test_all_supplied_arguments_match_the_same_reply(self):
        def events():
            return [dict(type="thread.started", thread_id=THREAD), dict(type="turn.started"),
                    dict(type="item.started", item=dict(self.item, status="in_progress")),
                    dict(type="item.updated", item=dict(self.item, status="in_progress")),
                    dict(type="item.completed", item=self.item),
                    dict(type="item.completed", item=dict(type="agent_message", phase="final_answer", text="DONE")),
                    dict(type="turn.completed")]

        args = self.item["arguments"]
        for phase in ("item.started", "item.updated", "item.completed"):
            stream = events()
            item = next(event["item"] for event in stream if event["type"] == phase)
            with self.subTest(event=phase):
                item["arguments"] = json.dumps(args, sort_keys=True)
                self.assertEqual(self.check_events(stream), self.receipt)
                del item["arguments"]
                if phase == "item.completed":
                    with self.assertRaises(gate["Failure"]):
                        self.check_events(stream)
                else:
                    self.assertEqual(self.check_events(stream), self.receipt)
                for bad in (None, "{", {}, dict(args, id="m_wrong"), dict(args, hub="other"),
                            dict(args, message="changed"), json.dumps({**args, "from": "other"})):
                    item["arguments"] = bad
                    with self.assertRaises(gate["Failure"]):
                        self.check_events(stream)

    def test_unambiguous_worker_evidence(self):
        for bad in ('{"target":"wrong","target":"right"}', '{"item":{"id":"x","id":"y"}}',
                    '{"value":NaN}', '[]', 'null'):
            with self.subTest(value=bad), self.assertRaises(gate["Failure"]):
                gate["evidence_json"](bad)
        self.assertEqual(self.check(), self.receipt)
        tool = self.item
        for key, value in (("isError", 0), ("isError", None), ("is_error", True), ("error", {})):
            with self.subTest(key=key, value=value), self.assertRaises(gate["Failure"]):
                gate["completed_reply"](dict(tool, result=dict(tool["result"], **{key: value})), SENT, "a_controller")
        for error in ({}, "", False, []):
            with self.subTest(error=error), self.assertRaises(gate["Failure"]):
                gate["completed_reply"](dict(tool, error=error), SENT, "a_controller")
        args = json.dumps(tool["arguments"])
        tool["arguments"] = '{"message":"wrong",' + args[1:]
        with self.assertRaises(gate["Failure"]):
            self.check()

    def test_only_one_successful_tool_event_on_the_original_thread(self):
        self.assertEqual(self.check(), self.receipt)
        for change in (dict(copies=0), dict(copies=2), dict(phase="item.started")):
            with self.assertRaises(gate["Failure"]):
                self.check(**change)
        with self.assertRaises(parser["RunError"]):
            self.check(thread="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")

    def test_no_substitute_tools_participants_or_parent(self):
        for target, bad in ((self.item, dict(tool="bus_send", server="other", status="failed", id="")),
                            (self.item["arguments"], {"message": "changed", "id": "m_other",
                                                      "hub": "other", "from": "a_other"}),
                            (self.receipt, dict(target="a_other", in_reply_to="m_other",
                                                conversation_id="c_other", correlation_version=0)),
                            (self.receipt, dict(correlation_version=True))):
            for key, value in bad.items():
                with self.subTest(key=key), self.assertRaises(gate["Failure"]):
                    old, target[key] = target[key], value
                    try:
                        self.check()
                    finally:
                        target[key] = old

    def test_scoped_explicit_server(self):
        env = {"HOME": "/fixture", "COMM_STATE": "/fixture/state", "CODEX_HOME": "/private"}
        cli = "/release/bin/com8"
        cmd = gate["worker_command"](cli, env, THREAD, "/fixture/bin/codex")
        self.assertEqual(cmd[0], "/fixture/bin/codex")
        self.assertEqual(cmd[-3:], ["resume", THREAD, "-"])
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        self.assertIn("features.shell_tool=false", cmd)
        self.assertIn("--ignore-user-config", cmd)
        self.assertIn('mcp_servers.com8_qualification.enabled_tools=["bus_reply"]', cmd)
        self.assertIn('mcp_servers.com8_qualification.command="/release/bin/com8"', cmd)
        self.assertIn('mcp_servers.com8_qualification.env.CODEX_THREAD_ID="' + THREAD + '"', cmd)
        self.assertNotIn("/private", " ".join(cmd))

    def test_mailbox_target_and_local_registration_must_both_match(self):
        sent = dict(SENT, target="a_worker01", correlation_version=1, in_reply_to=None)
        row = dict(kind="dm", msg_id="m_reply", agent_id="a_controller", target="a_controller",
                   sender={"id": "a_worker01"}, hub=HUB, bus="run-check", message=ANSWER,
                   conversation_id="c_first", in_reply_to="m_in", correlation_version=1)

        def verify():
            gate["check_mailbox_reply"](row, sent, self.receipt, HUB, "a_controller", "a_worker01", ANSWER)

        verify()
        for record in (row, sent, self.receipt):
            for key, bad in (("target", "a_other"), ("correlation_version", True),
                             ("correlation_version", 1.0), ("correlation_version", None),
                             ("in_reply_to", "m_other"), ("conversation_id", "c_other")):
                old = record[key]
                with self.subTest(key=key, bad=bad), self.assertRaises(gate["Failure"]):
                    record[key] = bad
                    verify()
                record[key] = old
        for key in ("target", "agent_id", "sender", "correlation_version", "in_reply_to"):
            old = row.pop(key)
            with self.subTest(missing=key), self.assertRaises(gate["Failure"]):
                verify()
            row[key] = old
        del sent["in_reply_to"]
        with self.subTest(missing="send receipt parent"), self.assertRaises(gate["Failure"]):
            verify()


if __name__ == "__main__":
    unittest.main()
