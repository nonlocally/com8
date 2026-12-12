#!/usr/bin/env python3
"""The communicate plugin as Antigravity CLI loads it: a manifest, the MCP server, and the mailbox skill.

Reads files only. The last case asks an installed `agy` to validate the plugin
folder the way its loader reads it, and is skipped where `agy` is not installed:
a skip is coverage that was not obtained, not a pass.
"""
import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/communicate"


def load(relative):
    return json.loads((PLUGIN / relative).read_text())


class AntigravityPluginTest(unittest.TestCase):
    def test_the_manifest_names_the_same_plugin_and_release_as_the_other_clients(self):
        manifest = load(".antigravity-plugin/plugin.json")
        claude = load(".claude-plugin/plugin.json")
        self.assertEqual(manifest["name"], "communicate")
        self.assertEqual(manifest["version"], claude["version"])
        self.assertEqual(manifest["description"], claude["description"])
        self.assertEqual(manifest["repository"], claude["repository"])
        self.assertEqual(manifest["license"], claude["license"])

    def test_the_mcp_server_is_started_by_the_launcher_the_other_clients_use(self):
        server = load("mcp_config.json")["mcpServers"]["communicate"]
        shared = load(".mcp.json")["mcpServers"]["communicate"]
        self.assertEqual(server["command"], shared["command"])
        self.assertEqual(server["args"], shared["args"])
        self.assertIn('"$PLUGIN_ROOT"', server["args"][-1])  # the variable Antigravity exports to a plugin's server

    def test_a_wait_runs_in_the_background_and_is_not_cut_short(self):
        server = load("mcp_config.json")["mcpServers"]["communicate"]
        self.assertEqual(server["tools"]["com8_wait"]["background"], "always")
        self.assertEqual(server["tools"]["bus_wait"]["background"], "always")
        self.assertIs(server["tools"]["bus_wait"]["eager"], True)
        # A negative value turns the client's own limit on a tool call off; the server bounds each call itself.
        self.assertLess(server["timeoutSeconds"], 0)

    def test_the_tools_the_mailbox_skill_names_are_offered_without_a_search(self):
        tools = load("mcp_config.json")["mcpServers"]["communicate"]["tools"]
        skill = (PLUGIN / "skills/communicate-antigravity/SKILL.md").read_text()
        named = sorted(set(re.findall(r"`((?:com8|bus|agy)_[a-z_]+)`", skill)))
        self.assertIn("agy_run", named)
        self.assertIn("agy_result", named)
        self.assertIn("com8_wait", named)
        self.assertIn("com8_reply", named)
        self.assertIn("bus_wait", named)
        self.assertIn("bus_register", named)
        self.assertIn("bus_inbox", named)
        self.assertIn("bus_ack", named)
        for tool in named:
            with self.subTest(tool=tool):
                self.assertIs(tools.get(tool, {}).get("eager"), True)

    def test_every_tool_the_config_names_exists_on_the_server(self):
        served = (ROOT / "packages/communicate/src/serve.mjs").read_text()
        for tool in load("mcp_config.json")["mcpServers"]["communicate"]["tools"]:
            with self.subTest(tool=tool):
                self.assertIn('name: "%s"' % tool, served)

    def test_the_skill_has_the_frontmatter_every_client_reads_and_teaches_the_pull(self):
        text = (PLUGIN / "skills/communicate-antigravity/SKILL.md").read_text()
        front = re.match(r"^---\n(.*?)\n---\n", text, re.S)
        self.assertIsNotNone(front)
        keys = [line.split(":")[0].strip() for line in front.group(1).splitlines() if line and not line.startswith(" ")]
        self.assertEqual(keys, ["name", "description"])
        self.assertRegex(front.group(1), r"(?m)^name:\s*communicate-antigravity$")
        description = re.search(r"(?m)^description:\s*(.+)$", front.group(1)).group(1)
        self.assertLessEqual(len(description), 1024)
        self.assertIn("unread", text)            # the wait that misses nothing between two waits
        self.assertIn("86400", text)             # a wait as long as the tool allows
        self.assertLess(len(text.encode()), 24000)

    def test_an_installed_antigravity_cli_loads_the_plugin_folder(self):
        agy = shutil.which("agy")
        if not agy:
            self.skipTest("agy is not installed: the plugin was not validated by Antigravity's own loader")
        result = subprocess.run([agy, "plugin", "validate", str(PLUGIN), "--json"],
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["manifest"], ".antigravity-plugin/plugin.json")
        self.assertEqual(report["components"]["mcpServers"], 1)
        self.assertGreaterEqual(report["components"]["skills"], 8)
        findings = [(finding["severity"], finding["file"], finding["message"]) for finding in report["findings"]]
        self.assertEqual([finding for finding in findings if finding[0] == "error"], [])
        # The folder is shared with the Claude Code plugin, so two of its files are passed over here. And the
        # launcher is a shell script that reads four variables itself; Antigravity notes that it will not.
        expected = {(".mcp.json", "never loaded"), ("commands", "never loaded")} | {
            ("mcp_config.json", "$%s is passed as is" % name)
            for name in ("CLAUDE_PLUGIN_ROOT", "PLUGIN_ROOT", "COMMUNICATE_DATA", "HOME")}
        warned = set()
        for severity, file, message in findings:
            if severity != "warning":
                continue
            match = [key for key in expected if key[0] == file and key[1] in message]
            self.assertEqual(len(match), 1, "an unexpected warning: %s: %s" % (file, message))
            warned.add(match[0])
        self.assertEqual(warned, expected)


if __name__ == "__main__":
    unittest.main()
