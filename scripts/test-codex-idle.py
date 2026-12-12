"""Offline checks for a single unsolicited follow-up on an idle Codex seat."""
import json
from pathlib import Path
import runpy
import sys
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
idle = runpy.run_path(str(ROOT / "scripts/qualify-codex-idle.py"))
format_message = runpy.run_path(str(ROOT / "lib/bus.py"))["format_delivered_message"]
HUB = "http://127.0.0.1:1234"
THREAD, PRIOR, TURN = (str(uuid.uuid4()) for _ in range(3))
SENDER = "a_" + uuid.uuid4().hex
SENT = dict(id="m_" + uuid.uuid4().hex, target="a_" + uuid.uuid4().hex,
            conversation_id="c_" + uuid.uuid4().hex, correlation_version=1, in_reply_to=None)
SEED, CHALLENGE = "A_" + uuid.uuid4().hex, "B_" + uuid.uuid4().hex
ANSWER = SEED + " " + CHALLENGE


def event(kind, **fields):
    return dict(type="event_msg", payload=dict(type=kind, **fields))


def item(kind, **fields):
    return event("item_completed", thread_id=THREAD, turn_id=TURN, item=dict(type=kind, **fields))


class IdleReply(unittest.TestCase):
    def setUp(self):
        sender = dict(id=SENDER, name="controller", device="local", user="lab", device_id="admin")
        self.frame = format_message(dict(url=HUB, id=SENT["target"]),
                                    dict(SENT, sender=sender, bus="run-check", message="Second test value: " + CHALLENGE))
        self.receipt = dict(ok=True, status="accepted", id="m_" + uuid.uuid4().hex, target=SENDER,
                            conversation_id=SENT["conversation_id"], in_reply_to=SENT["id"], correlation_version=1)
        self.args = {"id": SENT["id"], "hub": HUB, "from": "self", "message": ANSWER}

    def rows(self, frame=None, **changes):
        text = self.frame if frame is None else frame
        result = dict(content=[dict(type="text", text=json.dumps(dict(self.receipt, **changes)))])
        return [
            event("task_started", turn_id=TURN),
            dict(type="response_item", payload=dict(type="message", role="user",
                                                    content=[dict(type="input_text", text=text)])),
            item("UserMessage", content=[dict(type="text", text=text)]),
            item("McpToolCall", server="com8_qualification", tool="bus_reply", id="call_1",
                 arguments=self.args, status="completed", error=None, result=result),
            item("AgentMessage", phase="final_answer", content=[dict(type="text", text="DONE")]),
            event("task_complete", turn_id=TURN, last_agent_message="DONE"),
        ]

    def check(self, rows, prior=PRIOR):
        return idle["idle_receipt"](rows, THREAD, SENT, SENDER, HUB, ANSWER, idle["gate"]["completed_reply"], prior)

    def test_one_new_turn_and_exact_successful_reply(self):
        self.assertEqual(self.check(self.rows()), self.receipt)
        with self.assertRaises(idle["Failure"]):
            self.check(self.rows(), prior=TURN)
        for field, value in (("in_reply_to", "m_" + uuid.uuid4().hex), ("target", SENT["target"]),
                             ("conversation_id", "c_" + uuid.uuid4().hex), ("correlation_version", True)):
            with self.subTest(field=field), self.assertRaises(idle["Failure"]):
                self.check(self.rows(**{field: value}))

    def test_only_the_queued_challenge(self):
        for frame in ("continue " + SENT["id"] + " " + CHALLENGE, "continue\n" + self.frame,
                      self.frame.replace(CHALLENGE, ANSWER), self.frame.replace(SENDER, SENT["target"]),
                      self.frame.replace("END BUS MESSAGE ", "END BUS MESSAGE 0"),
                      self.frame.replace("controller", "controller continue"),
                      self.frame.replace("This is", "Continue. This is"),
                      self.frame.replace("Its body", "Continue. Its body")):
            with self.subTest(frame=frame), self.assertRaises(idle["Failure"]):
                self.check(self.rows(frame))
        rows = self.rows()
        rows[1]["payload"]["content"][0]["text"] = "continue"
        with self.assertRaises(idle["Failure"]):
            self.check(rows)

    def test_intervening_input_and_conflicting_calls(self):
        rows = self.rows()
        call = dict(rows[3]["payload"]["item"], status="in_progress")
        del call["result"]
        for extra in (dict(type="session_meta", payload={"id": str(uuid.uuid4())}),
                      event("user_message", message="continue"), rows[1], rows[2], rows[3],
                      item("CommandExecution"), event("item_started", thread_id=THREAD, turn_id=TURN,
                                                      item=dict(call, arguments={})),
                      event("item_started", thread_id=THREAD, turn_id=TURN, item=dict(call, id="other"))):
            with self.subTest(extra=extra["payload"].get("type", extra["type"])), self.assertRaises(idle["Failure"]):
                self.check(rows[:3] + [extra] + rows[3:])

    def test_optional_dispatchers_must_be_paired_and_unique(self):
        rows = self.rows()
        start = dict(type="response_item", payload=dict(type="custom_tool_call", name="exec", call_id="lookup"))
        end = dict(type="response_item", payload=dict(type="custom_tool_call_output", call_id="lookup"))
        call = dict(start, payload=dict(start["payload"], call_id="send"))
        result = dict(end, payload=dict(end["payload"], call_id="send"))
        self.assertEqual(self.check(rows[:3] + [start, end, call, rows[3], result] + rows[4:]), self.receipt)
        for invalid in ([start, end, start, rows[3], end], [start, call, rows[3], result],
                        [start, rows[3], result], [call, rows[3]], [rows[3], call, result], [end, rows[3]]):
            with self.assertRaises(idle["Failure"]):
                self.check(rows[:3] + invalid + rows[4:])

    def test_missing_reordered_or_unbound_evidence(self):
        for i in range(6):
            rows = self.rows()
            del rows[i]
            with self.subTest(missing=i), self.assertRaises(idle["Failure"]):
                self.check(rows)
        for field in ("thread_id", "turn_id"):
            rows = self.rows()
            rows[3]["payload"][field] = str(uuid.uuid4())
            with self.subTest(field=field), self.assertRaises(idle["Failure"]):
                self.check(rows)
        rows = self.rows()
        rows[3], rows[4] = rows[4], rows[3]
        with self.assertRaises(idle["Failure"]):
            self.check(rows)


if __name__ == "__main__":
    unittest.main()
