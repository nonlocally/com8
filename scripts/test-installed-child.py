#!/usr/bin/env python3
"""Offline evidence checks. No client, server, account or executable required."""
import copy
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest


gate = runpy.run_path(str(Path(__file__).with_name("qualify-installed-child.py")))
receipt = gate["claude_receipt"]


class ReceiptTest(unittest.TestCase):
    def setUp(self):
        self.tool = gate["PREFIX"] + "codex_result"
        args = dict(request_id="example")
        self.result = dict(request_id="example", status="completed", reply="Ω")
        self.use = dict(type="tool_use", name=self.tool, id="ref", input=dict(args))
        self.got = dict(type="tool_result", tool_use_id="ref",
                        content=[dict(type="text", text=json.dumps(self.result))])
        self.init = dict(type="system", subtype="init", claude_code_version="fixture",
                         mcp_servers=[dict(name="plugin:communicate:communicate",
                                           status="connected", source="plugin")])
        self.final = dict(type="result", subtype="success", permission_denials=[], is_error=False)
        self.rows = [self.init, dict(type="assistant", message=dict(content=[self.use])),
                     dict(type="user", message=dict(content=[self.got])), self.final]
        for row in self.rows:
            row["session_id"] = "one"
        self.wire = [dict(role="assistant", content=[copy.deepcopy(self.use)]),
                     dict(role="user", content=[copy.deepcopy(self.got)])]
        self.server = SimpleNamespace(tool=self.tool, lookup=args, tool_id="ref", messages=[
            dict(tools=[dict(name=self.tool)]), dict(tools=[dict(name=self.tool)], messages=self.wire)])
        self.assertEqual(receipt(self.rows, self.server), ("fixture", self.result))

    def refuse(self):
        with self.assertRaises((RuntimeError, ValueError)):
            receipt(self.rows, self.server)

    def test_client_must_finish_successfully(self):
        self.final.update(is_error=True, subtype="error")
        self.refuse()

    def test_missing_invocation(self):
        self.rows.pop(1)
        self.refuse()

    def test_out_of_order(self):
        self.rows[1:3] = reversed(self.rows[1:3])
        self.refuse()

    def test_duplicate_tool_result(self):
        self.wire.append(self.wire[-1])
        self.refuse()

    def test_wrong_session(self):
        self.rows[1]["session_id"] = "other"
        self.refuse()

    def test_conflicting_wire_tool(self):
        self.wire[0]["content"][0]["name"] = "codex_run"
        self.refuse()

    def test_changed_request(self):
        self.use["input"]["request_id"] = "other"
        self.refuse()

    def test_foreign_receipt(self):
        self.got["tool_use_id"] = "other"
        self.refuse()

    def test_inconsistent_wire_answer(self):
        self.got["content"][0]["text"] = "{}"
        self.refuse()

    def test_additional_tool(self):
        self.server.messages[0]["tools"].append(dict(name="other"))
        self.refuse()

    def test_missing_plugin(self):
        self.init["mcp_servers"][0]["source"] = "manual"
        self.refuse()


if __name__ == "__main__":
    unittest.main()
