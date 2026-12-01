#!/usr/bin/env python3
"""Verify public dispatch preserves identity namespaces and literal arguments."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class EntrypointTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="com8-entry-")
        self.root = Path(self.temp.name) / "payload with spaces"
        (self.root / "bin").mkdir(parents=True)
        shutil.copy2(ROOT / "bin/com8", self.root / "bin/com8")
        self.cli = self.root / "bin/com8"
        self.cli.chmod(0o755)
        native = self.root / "bin/communicate"
        native.write_text("#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n")
        native.chmod(0o755)

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, *args):
        return subprocess.run([str(self.cli), *args], capture_output=True, text=True,
                              env={**os.environ, "COM8_PACKAGE_CLI": ""})

    def test_durable_target_and_message_are_literal(self):
        message = 'quotes " dollar $HOME backticks `id`\nsecond line'
        result = self.run_cli("send", "agent one", message)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["com8", "send", "agent one", message])

    def test_explicit_namespaces(self):
        for args, expected in [
            (("bus", "agents", "--json"), ["bus", "agents", "--json"]),
            (("native", "route", "worker", "hello"), ["route", "worker", "hello"]),
            (("daemon", "uninstall"), ["com8", "uninstall"]),
        ]:
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), expected)

    def test_symlink_resolves_payload(self):
        link = Path(self.temp.name) / "com8"
        link.symlink_to(self.cli)
        result = subprocess.run([str(link), "claim", "worker"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["com8", "claim", "worker"])

    def test_missing_profile_is_honest(self):
        result = self.run_cli("profile", "status")
        self.assertEqual(result.returncode, 127)
        self.assertIn("unavailable", result.stderr)

    def test_package_commands_name_a_missing_node(self):
        source = self.root / "packages/communicate/src"
        source.mkdir(parents=True)
        (source / "com8.mjs").write_text("")
        # Only what bin/com8 itself runs: an absence test builds its own PATH, so no node can be on it.
        tools = Path(self.temp.name) / "tools"
        tools.mkdir()
        for tool in ("dirname", "readlink"):
            (tools / tool).symlink_to(shutil.which(tool))
        result = subprocess.run([shutil.which("bash"), str(self.cli), "setup", "--dry-run"], capture_output=True, text=True,
                                env={"PATH": str(tools), "HOME": self.temp.name, "COM8_PACKAGE_CLI": ""})
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertIn("com8: COM8 needs Node.js 20 or later, and no node command is on PATH.", result.stderr)
        self.assertIn("https://nodejs.org/", result.stderr)
        self.assertNotIn("exec: node", result.stderr)

    def test_upgrade_goes_to_the_package_cli(self):
        # upgrade is a lifecycle command: the kernel never sees it.
        package = Path(self.temp.name) / "package.mjs"
        package.write_text("console.log(JSON.stringify(process.argv.slice(2)));\n")
        result = subprocess.run([str(self.cli), "upgrade", "--version", "0.7.1", "--dry-run"], capture_output=True,
                                text=True, env={**os.environ, "COM8_PACKAGE_CLI": str(package)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["upgrade", "--version", "0.7.1", "--dry-run"])
        self.assertIn("com8 upgrade", self.run_cli("--help").stdout)

    def test_help_needs_no_runtime(self):
        result = self.run_cli("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("com8 bus", result.stdout)


if __name__ == "__main__":
    unittest.main()
