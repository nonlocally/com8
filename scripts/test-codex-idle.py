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
            event("task_started", turn_id=TURN, root_turn_id=TURN, turn_attribution=dict(
                turn_id=TURN, root_turn_id=TURN, parent_turn_id=None, turn_trigger="queue")),
            dict(type="response_item", payload=dict(type="message", role="user",
                                                    content=[dict(type="input_text", text=text)])),
            item("UserMessage", id="user_1", content=[dict(type="text", text=text)]),
            item("McpToolCall", server="com8_qualification", tool="bus_reply", id="call_1",
                 arguments=self.args, status="completed", error=None, result=result),
            item("AgentMessage", id="final_1", phase="final_answer", content=[dict(type="Text", text="DONE")]),
            dict(type="response_item", payload=dict(type="message", role="assistant", id="final_1",
                 phase="final_answer", status="completed", content=[dict(type="output_text", text="DONE")])),
            event("task_complete", turn_id=TURN, root_turn_id=TURN, last_agent_message="DONE"),
        ]

    def check(self, rows, prior=PRIOR, previous=None):
        return idle["idle_receipt"](rows, THREAD, SENT, SENDER, HUB, ANSWER, idle["gate"]["completed_reply"],
                                    prior, previous)

    def test_one_new_turn_and_exact_successful_reply(self):
        self.assertEqual(self.check(self.rows()), self.receipt)
        with self.assertRaises(idle["Failure"]):
            self.check(self.rows(), prior=TURN)
        for field, value in (("in_reply_to", "m_" + uuid.uuid4().hex), ("target", SENT["target"]),
                             ("conversation_id", "c_" + uuid.uuid4().hex), ("correlation_version", True),
                             ("id", SENT["id"])):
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
        leak = dict(end, payload=dict(end["payload"], output=[dict(type="input_text", text=ANSWER)]))
        with self.assertRaises(idle["Failure"]):
            self.check(rows[:3] + [start, leak, call, rows[3], result] + rows[4:])
        split = [dict(type="input_text", text=x) for x in (SEED[:8], SEED[8:])]
        leak = dict(end, payload=dict(end["payload"], output=split))
        failed = dict(result, payload=dict(result["payload"], status="failed"))
        thought = dict(type="response_item", payload=dict(type="reasoning"))
        for invalid in ([start, leak, call, rows[3], result], [call, rows[3], failed],
                        [call, thought, rows[3], result], [call, rows[3], thought, result]):
            with self.assertRaises(idle["Failure"]):
                self.check(rows[:3] + invalid + rows[4:])
        for invalid in ([start, end, start, rows[3], end], [start, call, rows[3], result],
                        [start, rows[3], result], [call, rows[3]], [rows[3], call, result], [end, rows[3]]):
            with self.assertRaises(idle["Failure"]):
                self.check(rows[:3] + invalid + rows[4:])

    def test_missing_reordered_or_unbound_evidence(self):
        for i in range(len(self.rows())):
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

    def test_only_a_distinct_queue_triggered_root_turn(self):
        for key, value in (("turn_trigger", "user"), ("turn_trigger", None), ("parent_turn_id", PRIOR),
                           ("turn_id", PRIOR), ("root_turn_id", PRIOR)):
            rows = self.rows()
            rows[0]["payload"]["turn_attribution"][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(idle["Failure"]):
                self.check(rows)
        rows = self.rows()
        del rows[0]["payload"]["turn_attribution"]
        with self.assertRaises(idle["Failure"]):
            self.check(rows)
        for key, value in (("turn_trigger", "user"), ("parent_turn_id", PRIOR)):
            rows = self.rows()
            rows[-1]["payload"]["turn_attribution"] = {key: value}
            with self.subTest(end=key), self.assertRaises(idle["Failure"]):
                self.check(rows)
        for bad in (True, None, "", " ", "not-a-uuid"):
            rows = json.loads(json.dumps(self.rows()).replace(json.dumps(TURN), json.dumps(bad)))
            with self.subTest(turn=bad), self.assertRaises(idle["Failure"]):
                self.check(rows)

    def test_bound_unique_completed_items_and_text_types(self):
        for i in (2, 3, 4):
            for key, value in (("turn_id", PRIOR), ("root_turn_id", PRIOR), ("thread_id", TURN),
                               ("id", True), ("id", " "), ("status", "failed")):
                rows = self.rows()
                rows[i]["payload"]["item"][key] = value
                with self.subTest(index=i, key=key), self.assertRaises(idle["Failure"]):
                    self.check(rows)
        for i in (1, 2, 4, 5):
            rows = self.rows()
            p = rows[i]["payload"]
            p.get("item", p)["content"][0]["type"] = "image"
            with self.subTest(index=i), self.assertRaises(idle["Failure"]):
                self.check(rows)
        rows = self.rows()
        rows[3]["payload"]["item"]["id"] = "user_1"
        with self.assertRaises(idle["Failure"]):
            self.check(rows)

    def test_assistant_records_must_agree_in_order(self):
        for key, value in (("role", "developer"), ("id", "other"), ("phase", "commentary"),
                           ("status", "failed"), ("content", [dict(type="output_text", text="FAILED")])):
            rows = self.rows()
            rows[5]["payload"][key] = value
            with self.subTest(key=key), self.assertRaises(idle["Failure"]):
                self.check(rows)
        rows = self.rows()
        for i in range(len(rows) + 1):
            with self.subTest(extra=i), self.assertRaises(idle["Failure"]):
                self.check(rows[:i] + [rows[5]] + rows[i:])
        comment = item("AgentMessage", id="note", phase="commentary", content=[dict(type="Text", text="Checking")])
        mirror = dict(type="response_item", payload=dict(rows[5]["payload"], id="note", phase="commentary",
                      content=[dict(type="output_text", text="Checking")]))
        self.assertEqual(self.check(rows[:3] + [comment, mirror] + rows[3:]), self.receipt)
        mirror["payload"]["content"][0]["text"] = "Different"
        with self.assertRaises(idle["Failure"]):
            self.check(rows[:3] + [comment, mirror] + rows[3:])

    def test_no_extra_input_or_gaps(self):
        rows = self.rows()
        context = dict(type="response_item", payload=dict(type="message", role="developer",
                       content=[dict(type="input_text", text="client settings")]))
        self.assertEqual(self.check(rows[:1] + [context] + rows[1:]), self.receipt)
        for i in (0, 2, 3, 4, 5, 6, 7):
            with self.subTest(extra=i), self.assertRaises(idle["Failure"]):
                self.check(rows[:i] + [context] + rows[i:])
        context["payload"]["content"][0]["text"] = ANSWER
        with self.assertRaises(idle["Failure"]):
            self.check(rows[:1] + [context] + rows[1:])
        for i, row in enumerate(rows):
            row["ordinal"] = i + 15
        self.assertEqual(self.check(rows, previous={"ordinal": 14}), self.receipt)
        for previous in ({}, {"ordinal": 4}, {"ordinal": 15}):
            with self.subTest(previous=previous), self.assertRaises(idle["Failure"]):
                self.check(rows, previous=previous)
        rows[3]["ordinal"] -= 1
        with self.assertRaises(idle["Failure"]):
            self.check(rows)

    def test_observer_reports_one_user_frame_only_after_validating_context(self):
        seat = idle["IdleSeat"]({})
        seat.thread, seat.prior_turn = THREAD, PRIOR
        seat.verify = lambda: None
        seat.prefix = [dict(type="earlier")]
        rows = self.rows()

        def observe(records):
            seat.rows = lambda: seat.prefix + records
            return seat.observe(SENT, SENDER, HUB, ANSWER, idle["gate"]["completed_reply"])

        context = dict(type="response_item", payload=dict(type="message", role="developer",
                       content=[dict(type="input_text", text="Use " + ANSWER)]))
        for i in (1, 3):
            with self.subTest(position=i), self.assertRaises(idle["Failure"]):
                observe(rows[:i] + [context] + rows[i:])
        context["payload"]["content"] = [dict(type="input_text", text=x) for x in (SEED[:8], SEED[8:])]
        with self.assertRaises(idle["Failure"]):
            observe(rows[:1] + [context] + rows[1:])
        disguised = dict(type="turn_context", payload=dict(context["payload"], role="user"))
        with self.assertRaises(idle["Failure"]):
            observe(rows[:1] + [disguised] + rows[1:])
        self.assertNotIn("user_role_frames", seat.report)
        context["payload"]["content"] = [dict(type="input_text", text="client settings")]
        self.assertEqual(observe(rows[:1] + [context] + rows[1:]), self.receipt)
        self.assertEqual(seat.report["user_role_frames"], ["queued bus message"])
        self.assertNotIn("only_followup_input", seat.report)

    def test_refuse_non_null_errors_and_duplicate_receipt_fields(self):
        for error in ({}, "", False, 0, []):
            rows = self.rows()
            rows[3]["payload"]["item"]["error"] = error
            with self.subTest(error=error), self.assertRaises(idle["Failure"]):
                self.check(rows)
        rows = self.rows()
        part = rows[3]["payload"]["item"]["result"]["content"][0]
        part["text"] = '{"target":"wrong",' + part["text"][1:]
        with self.assertRaises(idle["Failure"]):
            self.check(rows)


if __name__ == "__main__":
    unittest.main()
