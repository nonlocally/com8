#!/usr/bin/env python3
"""Every argv the MCP server's bus tools send parses with bus.py's own parser, the same on every Python.

The argv shapes come from the MCP server itself: node builds each bus_* tool's argv (serve.mjs TOOLS) with only its
required arguments and with all of them. Each is parsed with bus.parser(), and the parsed fields are checked against
the arguments. Python 3.9's argparse gives a '*' positional nothing once an option follows the positional before it,
so `send T --bus B --from F -- MSG` and `reply ID --from F -- MSG` once failed there ("unrecognized arguments: --
MSG") while 3.12 and later parsed them.
"""
import io
import json
import contextlib
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import bus  # noqa: E402
sys.path.remove(str(ROOT / "lib"))

# Messages a person or an agent may send, including ones that look like options or carry their own "--".
MESSAGES = ["hello", "--help", "-x is not an option", "a -- b", "-- leading", ""]

SHAPES = r"""
import { TOOLS } from %s;
const values = { hub: "https://hub.example", target: "agent-1", bus: "fixture-bus", name: "fixture-name",
  session: "11111111-2222-3333-4444-555555555555", kind: "mailbox", description: "a description", from: "sender-1",
  id: "m_fixture", open: true, allow_from: ["alice", "team-*"], allow_untrusted: true,
  all: true, tail: 5, through: 3, timeout: 120, no_ack: true, takeover: true };
const messages = JSON.parse(process.argv[1]);
const out = [];
for (const tool of TOOLS.filter((t) => t.name.startsWith("bus_"))) {
  const keys = Object.keys(tool.schema), required = keys.filter((k) => !tool.schema[k].isOptional());
  for (const message of keys.includes("message") ? messages : [null])
    for (const chosen of [required, keys]) {
      const args = Object.fromEntries(chosen.map((k) => [k, k === "message" ? message : values[k]]));
      out.push({ tool: tool.name, args, argv: tool.argv(args) });
    }
}
console.log(JSON.stringify(out));
"""


def shapes():
    entry = (ROOT / "packages/communicate/src/serve.mjs").as_uri()
    r = subprocess.run(["node", "--input-type=module", "-e", SHAPES % json.dumps(entry), json.dumps(MESSAGES)],
                       capture_output=True, text=True, timeout=60, cwd=str(ROOT / "packages/communicate"))
    if r.returncode != 0:
        raise RuntimeError("could not read the MCP server's bus tools: " + r.stderr)
    return json.loads(r.stdout)


class BusArgvTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shapes = shapes()

    def parse(self, argv):
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                return bus.parser().parse_args(argv)
        except SystemExit:
            self.fail("%r does not parse on Python %s: %s" % (argv, sys.version.split()[0], err.getvalue().strip()))

    def test_every_mcp_bus_tool_argv_parses_to_its_arguments(self):
        tools = {shape["tool"] for shape in self.shapes}
        self.assertEqual(tools, {"bus_register", "bus_list", "bus_agents", "bus_leave", "bus_send", "bus_receipt",
                                 "bus_status", "bus_dashboard", "bus_create", "bus_device", "bus_reply",
                                 "bus_inbox", "bus_ack", "bus_wait", "bus_retire"})
        for shape in self.shapes:
            argv, args = shape["argv"], shape["args"]
            with self.subTest(tool=shape["tool"], argv=argv):
                self.assertEqual(argv[0], "bus")
                parsed = self.parse(argv[1:])
                self.assertEqual(parsed.command, shape["tool"][len("bus_"):])
                self.assertEqual(parsed.hub, args.get("hub"))
                if "message" in args:
                    self.assertEqual(parsed.message, [args["message"]])
                    self.assertEqual(parsed.sender, args.get("from", "self"))
                for key, attr in (("target", "target"), ("id", "id"), ("bus", "bus"), ("name", "name"),
                                  ("session", "session"), ("kind", "kind"), ("description", "description"),
                                  ("allow_from", "allow_from"), ("allow_untrusted", "allow_untrusted"),
                                  ("all", "all"), ("tail", "tail"), ("through", "through"),
                                  ("timeout", "timeout"), ("no_ack", "no_ack"), ("takeover", "takeover")):
                    if key in args and hasattr(parsed, attr):
                        self.assertEqual(getattr(parsed, attr), args[key], (key, parsed))

    def test_send_and_reply_take_everything_after_the_first_double_dash_as_the_message(self):
        parsed = self.parse(["send", "T", "--bus", "general", "--from", "self", "--", "a", "--", "b"])
        self.assertEqual((parsed.target, parsed.bus, parsed.sender, parsed.message), ("T", "general", "self", ["a", "--", "b"]))
        parsed = self.parse(["reply", "ID", "--from", "self", "--", "--from", "x"])
        self.assertEqual((parsed.id, parsed.sender, parsed.message), ("ID", "self", ["--from", "x"]))
        # Without "--", words after the positionals are still the message.
        parsed = self.parse(["send", "T", "hello", "world"])
        self.assertEqual((parsed.target, parsed.message), ("T", ["hello", "world"]))

    def test_mailbox_subcommands_accept_hub_before_or_after_subcommand_and_kind_aliases(self):
        for kind in ("claude", "codex", "mailbox", "antigravity"):
            parsed = self.parse(["register", "--kind", kind, "--name", "agy-1"])
            self.assertEqual(parsed.kind, kind)
        for cmd, extra in (("inbox", ["--all", "--tail", "5", "--json"]),
                           ("ack", ["--through", "3", "--json"]),
                           ("wait", ["--timeout", "30", "--ack-on-stdin", "--takeover", "--json"])):
            before = self.parse(["--hub", "https://hub.example", cmd, "agy-1", *extra])
            after = self.parse([cmd, "agy-1", "--hub", "https://hub.example", *extra])
            self.assertEqual(before.hub, "https://hub.example")
            self.assertEqual(after.hub, "https://hub.example")
            self.assertEqual(before.target, "agy-1")
            self.assertEqual(after.target, "agy-1")
        # Option-like values passed via --flag=value never inject flags.
        parsed_dash = self.parse(["register", "--kind=mailbox", "--name=-dash", "--description=--help", "--", "self"])
        self.assertEqual((parsed_dash.kind, parsed_dash.name, parsed_dash.description, parsed_dash.target),
                         ("mailbox", "-dash", "--help", "self"))
        parsed_send = self.parse(["send", "--bus=general", "--from=-weird", "a_12345678", "--", "--help"])
        self.assertEqual((parsed_send.sender, parsed_send.target, parsed_send.message), ("-weird", "a_12345678", ["--help"]))


if __name__ == "__main__":
    unittest.main()
