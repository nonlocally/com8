#!/usr/bin/env python3
"""Exercise local Codex executable selection through the real COM8 CLI, offline."""
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


CLI = Path(__file__).resolve().parents[1] / "bin/com8"
sys.path.insert(0, str(CLI.parents[1] / "lib"))
import bus
from codex_path import local_codex

THREAD = "12345678-9abc-4def-8000-0123456789ab"
FAKE = r'''
import json, sys
from pathlib import Path

op = sys.argv[1]
with (Path.home() / "calls").open("a") as f:
    print(CLIENT, file=f)
if op == "--version":
    print("codex-cli " + CLIENT)
elif op == "queue":
    if sys.argv[2:] == ["--help"]:
        sys.exit(0)
    if sys.argv[3].startswith("--message=[communicate bus message "):
        assert sys.argv[2] == "--thread=" + THREAD and "fixture-content" in sys.argv[3]
        sys.exit(0)
    assert sys.argv[2:] == ["--thread=" + THREAD, "--message=question"]
    print("queued " + CLIENT)
elif op == "exec":
    assert sys.stdin.read() == "question"
    print(json.dumps(dict(type="thread.started", thread_id=THREAD)))
    print(json.dumps(dict(type="turn.started")))
    print(json.dumps(dict(type="item.completed", item=dict(type="agent_message", text=CLIENT))))
    print(json.dumps(dict(type="turn.completed")))
else:
    sys.exit(2)
'''


class LocalCodexPath(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.work = self.home / "workspace"
        self.work.mkdir()
        self.caller = self.home / "caller"
        self.caller.mkdir()
        self.local = self.home / ".local/bin"
        self.standalone = self.home / ".codex/packages/standalone/current/bin"
        # No inherited credentials, shell setup, provider executable or SSH.
        for tool in ("bash", "python3", "dirname", "mkdir", "readlink", "tr", "cat"):
            (self.caller / tool).symlink_to(shutil.which(tool))
        self.env = dict(HOME=str(self.home), PATH=str(self.caller), COMM_STATE=str(self.home / "state"),
                        PYTHONDONTWRITEBYTECODE="1")

    def client(self, folder, label):
        folder.mkdir(parents=True, exist_ok=True)
        binary = folder / "codex"
        binary.write_text("#!/usr/bin/env python3\nCLIENT = %r\nTHREAD = %r\n" % (label, THREAD) + FAKE)
        binary.chmod(0o700)

    def check_selection(self, expected, device="local"):
        for args, output in (
                (["probe", device], "codex-cli " + expected),
                (["run", "--request-id", "task", "--dir", str(self.work), "--", "question"], expected),
                (["queue", device, THREAD, "--", "question"], "queued " + expected),
                (["ask", device, "--new", "--", "question"], expected)):
            with self.subTest(operation=args[0]):
                calls = self.home / "calls"
                calls.write_text("")
                result = subprocess.run([CLI, "native", "codex", *args], cwd=self.work, env=self.env,
                                        stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                # Include internal probes, which must use the same binary as dispatch.
                self.assertEqual(set(calls.read_text().splitlines()), {expected})
                actual = json.loads(result.stdout)["reply"] if args[0] == "run" else result.stdout.strip()
                self.assertEqual(actual, output)

    def check_qualifier(self, selected):
        # Stop at the first status check. No login, provider or bus is used.
        gate = runpy.run_path(str(CLI.parents[1] / "scripts/qualify-codex-run.py"))
        root = self.home / "disposable home"
        root.mkdir()
        with patch.dict(os.environ, {**self.env, "OPENAI_API_KEY": "must-not-pass"}, clear=True), \
                patch.object(subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, "Logged in using ChatGPT", ""),
                    subprocess.CompletedProcess([], 1, "", ""),
                ]) as run, self.assertRaisesRegex(gate["Failure"], "status failed"):
            gate["qualify"](CLI, root, {})
        login, child = run.call_args_list
        self.assertEqual(login.args[0], [str(selected / "codex"), "login", "status"])
        self.assertEqual(child.args[0][1:5], ["bus", "--hub", "local", "status"])
        for invocation in (login, child):
            env = invocation.kwargs["env"]
            self.assertEqual(env["HOME"], str(root))
            self.assertEqual(env["PATH"], self.env["PATH"])
            self.assertEqual(env["COMM_CODEX_PATH"], str(selected))
            self.assertNotIn("OPENAI_API_KEY", env)
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(local_codex(), str(selected / "codex"))

    def test_caller_path_precedes_home(self):
        self.client(self.caller, "caller")
        self.client(self.local, "home")
        self.check_selection("caller")
        self.check_qualifier(self.caller)

    def test_explicit_directory_precedes_caller_path(self):
        self.client(self.caller, "caller")
        self.client(self.local, "selected")
        self.env["COMM_CODEX_PATH"] = str(self.local)
        self.check_selection("selected")
        self.check_qualifier(self.local)

    def test_override_is_a_literal_directory(self):
        self.client(self.caller, "caller")
        custom = self.home / "client's literal $HOME directory"
        self.client(custom, "custom")
        self.env["COMM_CODEX_PATH"] = str(custom)
        self.check_selection("custom", "localhost")
        self.check_qualifier(custom)

    def test_home_fallback_prefers_local_bin_over_standalone(self):
        self.client(self.local, "home")
        self.client(self.standalone, "standalone")
        self.check_selection("home")
        self.check_qualifier(self.local)

    def test_standalone_fallback(self):
        self.client(self.standalone, "standalone")
        self.check_selection("standalone", "localhost")
        self.check_qualifier(self.standalone)

    def test_local_bus_queue_keeps_the_probed_absolute_path(self):
        custom = self.home / "configured client"
        self.client(custom, "selected")
        self.client(self.caller, "caller")
        with patch.dict(os.environ, dict(self.env, COMM_CODEX_PATH=str(custom), CODEX_THREAD_ID=THREAD),
                        clear=True):
            registered = bus.identity(kind="codex", name="worker")
            self.assertEqual(registered["binary"], str(custom / "codex"))
            # The worker delivering later may have different settings.
            del os.environ["COMM_CODEX_PATH"]
            outcome, _ = bus.deliver(dict(registered, url="http://127.0.0.1", id="a_worker"),
                                     dict(id="m_fixture", bus="local", message="fixture-content"))
            self.assertEqual(outcome, "queued")
            self.assertEqual((self.home / "calls").read_text().splitlines(), ["selected", "selected"])


if __name__ == "__main__":
    unittest.main()
