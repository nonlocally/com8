#!/usr/bin/env python3
"""Offline black-box tests of one native Antigravity turn and its saved result."""
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


CLI = Path(__file__).resolve().parents[1] / "bin/com8"
CONVERSATION = "12345678-9abc-4def-8000-0123456789ab"
OTHER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
MODEL = "gemini-4-neon-xhigh"
OPTIONS = ["--model", MODEL, "--effort", "xhigh"]
REPLY = "first line\nsecond line ✓"

# Keep the fake independent of the adapter's parser and state. Record the actual
# process boundary, including the raw stdin framing, before emitting any events.
FAKE = r'''
import json, os, sys, time
from pathlib import Path

root = Path(__file__).resolve().parents[1]
mode = (root / "mode").read_text()
args = sys.argv[1:]
raw = sys.stdin.buffer.read().decode("utf-8")
with (root / "calls").open("a") as log:
    log.write(json.dumps([args, raw, os.getcwd()]) + "\n")

if mode == "block":
    (root / "started").touch()
    deadline = time.monotonic() + 10
    while not (root / "release").exists() and time.monotonic() < deadline:
        time.sleep(.02)
if mode == "slow":
    time.sleep(3)

cid = OTHER if mode == "other" else CONVERSATION
if mode == "invalid-id":
    cid = "latest"
init = {"event": "init", "conversation_id": cid,
        "init": {"cwd": str(root) if mode == "wrong-cwd" else os.getcwd(),
                 "model": MODEL, "tools": [], "permission_mode": "request-review"}}
step = {"event": "step_update",
        "step_update": {"conversation_id": OTHER if mode == "wrong-step" else cid,
                        "step_index": 0, "step_type": "user_input", "state": "DONE"}}
resumed = any(arg.split("=")[0] == "--conversation" for arg in args)
result = {"event": "result",
          "result": {"conversation_id": OTHER if mode == "wrong-result" else cid,
                     "status": "ERROR" if mode == "failed" else "SUCCESS",
                     "response": {"empty": "", "blank": " \t\n", "null": None}.get(mode, REPLY),
                     "num_turns": 2 if resumed else 1, "usage": {}, "duration_seconds": 2}}
if mode == "third":
    result["result"]["num_turns"] = 3
if mode == "stale":
    result["result"]["num_turns"] = 1
if mode == "bad-count":
    result["result"]["num_turns"] = True
if mode == "wrong-init":
    init["init"]["conversation_id"] = OTHER
if mode == "wrong-outer":
    result["conversation_id"] = OTHER
if mode == "missing-id":
    del result["result"]["conversation_id"]
if mode == "missing-model":
    del init["init"]["model"]
if mode == "wrong-model":
    init["init"]["model"] = "other-model"
if mode == "missing-permission":
    del init["init"]["permission_mode"]
if mode == "wrong-permission":
    init["init"]["permission_mode"] = "auto"
if mode == "mixed-step":
    step["result"] = dict(result["result"], conversation_id=OTHER)
if mode == "mixed-init":
    init["step_update"] = step["step_update"]
if mode == "mixed-result":
    result["init"] = init["init"]
if mode == "outer-status":
    result["status"] = "ERROR"
if mode == "outer-error":
    step["error"] = {}
if mode == "init-error":
    init["init"]["error"] = "provider rejected"
if mode == "result-error":
    result["result"]["error"] = "provider rejected"
if mode == "result-empty-error":
    result["result"]["error"] = ""
if mode == "nan":
    result["result"]["usage"] = {"tokens": float("nan")}
if mode == "infinity":
    init["init"]["invalid"] = float("-inf")
if mode == "overflow":
    result["result"]["duration_seconds"] = "too-big"
if mode == "tool-denied":
    step["step_update"].update(step_type="tool_call", state="ERROR", error="permission denied")
if mode == "malformed":
    result["result"] = ["SUCCESS"]

def send(event):
    print(json.dumps(event))

if mode != "no-init":
    send(init)
if mode == "duplicate-init":
    send(init)
if mode == "bad-json":
    print("malformed-provider-output")
if mode == "non-object":
    send(["unexpected"])
if mode != "no-step":
    send(step)
if mode == "duplicate-key":
    print('{"event":"unrelated",' + json.dumps(result)[1:])
elif mode == "duplicate-nested-key":
    print(json.dumps(result).replace('"status":', '"status":"ERROR","status":'))
elif mode == "overflow":
    print(json.dumps(result).replace('"too-big"', "1e400"))
elif mode != "partial":
    send(result)
if mode == "duplicate-result":
    send(result)
if mode == "late-step":
    send(step)
if mode == "nonzero":
    print("synthetic-provider-stderr", file=sys.stderr)
    sys.exit(3)
'''


class AgyRunTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.work = self.root / "test project"
        self.work.mkdir()
        self.records = self.root / "state/agy-runs"
        (self.root / "mode").write_text("good")
        tools = self.root / "bin"
        tools.mkdir()
        # No installed clients, inherited configuration, sockets or credentials.
        for name in ("bash", "dirname", "readlink"):
            (tools / name).symlink_to(shutil.which(name))
        (tools / "python3").symlink_to(sys.executable)
        self.provider = tools / "agy"
        constants = f"CONVERSATION, OTHER, MODEL, REPLY = {(CONVERSATION, OTHER, MODEL, REPLY)!r}\n"
        self.provider.write_text("#!/usr/bin/env python3\n" + constants + FAKE, encoding="utf-8")
        self.provider.chmod(0o700)
        self.env = dict(HOME=str(self.root), PATH=str(tools), TMPDIR=str(self.root),
                        COMM_STATE=str(self.root / "state"))
        self.base = [str(CLI), "native", "agy"]

    def command(self, key, message, *flags, workspace=None, stdin=False):
        args = [*self.base, "run", "--request-id", key, "--dir", str(workspace or self.work),
                *OPTIONS, *flags]
        return args + (["--stdin"] if stdin else ["--", message])

    def request(self, key, message=None, *flags, mode="good", rc=0, workspace=None, stdin=False):
        (self.root / "mode").write_text(mode)
        if message is None:
            args = [*self.base, "result", "--request-id", key]
        else:
            args = self.command(key, message, *flags, workspace=workspace, stdin=stdin)
        proc = subprocess.run(args, cwd=self.work, env=self.env, input=message if stdin else "",
                              capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(proc.returncode, rc, (proc.stdout, proc.stderr))
        self.assertNotIn("synthetic-provider-stderr", proc.stdout + proc.stderr)
        record = json.loads(proc.stdout)
        self.assertEqual(record["request_id"], key)
        self.assertNotIn("fingerprint", record)
        if rc:
            self.assertIs(record["ok"], False)
            self.assertEqual(record["status"], "failed")
            self.assertNotIn("reply", record)
        return record

    def calls(self):
        log = self.root / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def check_call(self, call, message, conversation=None):
        args, raw, cwd = call
        self.assertEqual(cwd, str(self.work))
        self.assertTrue(raw.endswith("\n"))
        self.assertEqual(raw.count("\n"), 1)
        self.assertEqual(json.loads(raw), {"event": "user", "message": {"role": "user", "content": message}})
        # Allow either spelling for valued options, but require literal --print=.
        # An extra prompt, --continue or an automatic approval flag must fail.
        expected = ["--input-format=stream-json", "--output-format=stream-json",
                    "--mode=plan", "--sandbox", "--disable-slash-commands", "--print=",
                    "--model=" + MODEL, "--effort=xhigh"]
        if conversation:
            expected.append("--conversation=" + conversation)
        tokens = iter(args)
        actual = [arg if "=" in arg or arg in ("--disable-slash-commands", "--sandbox")
                  else arg + "=" + next(tokens, "<missing>") for arg in tokens]
        self.assertIn("--print=", args)
        self.assertCountEqual(actual, expected)

    def test_single_user_event_recovery_and_exact_resume(self):
        task = '--help $(false) "prompt-marker" Ω\n{"event":"user"}\n'
        first = self.request("one", task, mode="no-step")
        self.assertIs(first["ok"], True)
        self.assertEqual((first["status"], first["conversation_id"], first["model"],
                          first["num_turns"], first["reply"]),
                         ("completed", CONVERSATION, MODEL, 1, REPLY))
        self.assertEqual(self.request("one"), first)
        self.assertEqual(self.request("one", task, "--timeout", "5", stdin=True), first)
        self.request("one", "different prompt", rc=1)
        self.assertEqual(self.request("one"), first)
        self.assertEqual(self.request("two", "unrelated", mode="other")["conversation_id"], OTHER)
        next_task = "/literal text\nsecond line '✓'\n"
        resumed = self.request("three", next_task, "--resume", "one", stdin=True)
        self.assertEqual((resumed["conversation_id"], resumed["num_turns"], resumed["reply"]),
                         (CONVERSATION, 2, REPLY))
        self.assertEqual(self.request("three"), resumed)
        self.assertEqual(self.request("three", next_task, "--resume", "one"), resumed)
        self.request("three", next_task, "--resume", "two", rc=1)
        calls = self.calls()
        self.assertEqual(len(calls), 3)
        self.check_call(calls[0], task)
        self.check_call(calls[1], "unrelated")
        self.check_call(calls[2], next_task, CONVERSATION)
        self.assertEqual(self.records.stat().st_mode & 0o777, 0o700)
        saved = self.records / "one.json"
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("prompt-marker", saved.read_text())

    def test_rejected_streams_are_terminal_and_never_retried(self):
        modes = ("bad-json", "partial", "nonzero", "third")
        for mode in modes:
            with self.subTest(mode=mode), patch.dict(self.env, COMM_STATE=str(self.root / mode)):
                failure = self.request(mode, "check", mode=mode, rc=1)
                self.assertNotIn("malformed-provider-output", str(failure))
                self.assertEqual(self.request(mode, rc=1), failure)
                self.assertEqual(self.request(mode, "check", rc=1), failure)
        self.assertEqual(len(self.calls()), len(modes))

    def test_unverified_resume_blocks_new_requests_from_the_same_parent(self):
        self.request("seed", "start")
        modes = ("wrong-cwd", "wrong-step", "wrong-result", "missing-id", "invalid-id",
                 "wrong-init", "wrong-outer", "duplicate-key", "duplicate-nested-key",
                 "missing-model", "wrong-model", "missing-permission", "wrong-permission",
                 "bad-count", "empty", "blank", "null", "failed", "nonzero",
                 "bad-json", "non-object", "malformed", "partial", "no-init", "duplicate-init",
                 "duplicate-result", "late-step", "mixed-step", "mixed-init", "mixed-result",
                 "outer-status", "outer-error", "init-error", "result-error", "result-empty-error",
                 "nan", "infinity", "overflow", "other", "stale", "third")
        for mode in modes:
            # Copy one successful seed so every bad stream reaches its own provider attempt.
            state = self.root / mode
            with self.subTest(mode=mode), patch.dict(self.env, COMM_STATE=str(state)):
                shutil.copytree(self.records.parent, state)
                before = len(self.calls())
                failure = self.request("attempt", "next", "--resume", "seed", mode=mode, rc=1)
                self.assertEqual(self.request("attempt", rc=1), failure)
                calls = self.calls()
                self.assertEqual(len(calls), before + 1)
                self.check_call(calls[-1], "next", CONVERSATION)
                self.request("fresh", "retry", "--resume", "seed", rc=1)
                self.assertEqual(self.calls(), calls)

    def test_terminal_response_is_independent_of_tool_success(self):
        self.assertEqual(self.request("denied", "next", mode="tool-denied")["status"], "completed")

    def test_preflight_refusals_leave_the_latest_parent_usable(self):
        self.request("seed", "start")
        self.request("absent", "next", "--resume", "unknown", rc=1)
        self.request("moved", "next", "--resume", "seed", workspace=self.root, rc=1)
        hidden = self.provider.rename(self.root / "hidden")
        self.request("missing", "next", "--resume", "seed", rc=1)
        hidden.rename(self.provider)
        self.request("retry", "next", "--resume", "missing", rc=1)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.request("valid", "next", "--resume", "seed")["num_turns"], 2)
        self.assertEqual(len(self.calls()), 2)
        self.check_call(self.calls()[-1], "next", CONVERSATION)

    def test_resume_requires_exactly_one_new_turn_at_the_latest_head(self):
        first = self.request("one", "start")
        second = self.request("two", "next", "--resume", "one")
        self.assertEqual(second["num_turns"], 2)
        self.request("fork", "repeat", "--resume", "one", rc=1)
        self.assertEqual(len(self.calls()), 2)  # No launch from the stale ancestor.
        self.assertEqual(self.request("one", "start"), first)
        self.request("duplicate", "fresh", rc=1)  # A new run reused the same UUID.
        third = self.request("three", "again", "--resume", "two", mode="third")
        self.assertEqual(third["num_turns"], 3)
        head = self.records / ("thread." + CONVERSATION + ".head")
        self.assertEqual(head.stat().st_mode & 0o777, 0o600)
        head.unlink()
        self.request("missing", "again", "--resume", "three", rc=1)
        self.assertEqual(len(self.calls()), 4)
        self.assertEqual(self.request("three"), third)

    def test_incomplete_pipe_does_not_launch_or_reserve_an_id(self):
        message = "first line Ω\nremaining task"
        count = str(len(message.encode("utf-8")))
        self.request("retry", message[:12], "--stdin-bytes", count, stdin=True, rc=1)
        self.assertFalse((self.records / "retry.json").exists())
        self.assertFalse(self.calls())
        self.request("retry", message, "--stdin-bytes", count, stdin=True)
        self.assertEqual(len(self.calls()), 1)

    def test_cli_rejects_invalid_input_without_launch(self):
        run = ["run", "--request-id", "test", "--dir", str(self.work), *OPTIONS]
        for argv in (run, [*run, "--stdin"], [*run, "--", "  "], [*run, "--stdin", "--", "two"],
                     [*run, "--resume", "../bad", "--", "text"], [*run, "--timeout", "0", "--", "text"],
                     [*run, "--continue", "--", "text"], [*run, "--auto", "--", "text"],
                     [*run, "--model=--continue", "--", "text"], [*run, "--effort", "invalid", "--", "text"],
                     ["run", "--request-id", "id", "--dir", "relative", "--", "text"],
                     ["run", "--request-id", "../bad", "--dir", str(self.work), "--", "text"],
                     ["result", "--request-id", "../bad"], ["result", "--request-id", "id", "--stdin"]):
            with self.subTest(argv=argv):
                proc = subprocess.run([*self.base, *argv], input=b" \n", cwd=self.work, env=self.env,
                                      capture_output=True, timeout=10)
                self.assertEqual(proc.returncode, 2, (proc.stdout, proc.stderr))
        self.assertFalse(self.calls())

    def test_missing_provider_and_workspace_never_launch(self):
        self.request("no-dir", "try", workspace=self.root / "absent", rc=1)
        self.provider.unlink()
        failure = self.request("no-client", "try", rc=1)
        self.assertEqual(self.request("no-client", rc=1), failure)
        self.assertFalse(self.calls())

    def test_qualifier_pins_the_selected_client_and_restores_only_its_home(self):
        gate = runpy.run_path(str(Path(__file__).with_name("qualify-agy-run.py")))
        override = self.root / "selected client/agy"
        fallback = self.root / ".local/bin/agy"
        for binary in (override, self.provider, fallback):
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text('#!/bin/sh\nprintf "%s\\n%s\\n" "$0" "$HOME"\n')
            binary.chmod(0o700)
        self.env["COMM_AGY_PATH"] = str(override.parent)
        with patch.dict(os.environ, self.env, clear=True):
            for expected in (override, self.provider, fallback):
                with self.subTest(expected=expected), tempfile.TemporaryDirectory(dir=self.root) as tmp:
                    env = gate["provider_env"](Path(tmp), CLI)
                    self.assertEqual(env["HOME"], str(Path(tmp) / "home"))
                    shim = Path(env["COMM_AGY_PATH"]) / "agy"
                    result = subprocess.run([shim], env=env, capture_output=True, text=True,
                                            check=True, timeout=5)
                    self.assertEqual(result.stdout.splitlines(), [str(expected), str(self.root)])
                expected.unlink()
            with self.assertRaisesRegex(gate["Failure"], "no agy"):
                gate["provider_env"](self.work, CLI)

    def test_qualifier_loads_the_selected_release_without_writing_bytecode(self):
        gate = runpy.run_path(str(Path(__file__).with_name("qualify-agy-run.py")))
        runtime = self.root / "release"
        lib = runtime / "vendor/lib"
        lib.mkdir(parents=True)
        (runtime / "release.json").write_text("{}")
        cli = runtime / "bin/com8"
        cli.parent.mkdir()
        shutil.copy(CLI, cli)
        # A distinct lookup detects accidental fallback to the checkout's resolver.
        (lib / "agy_run.py").write_text(
            "import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).parent))\n"
            "from native_run import local_agy\n")
        (lib / "native_run.py").write_text(f"def local_agy(): return {str(self.provider)!r}\n")
        with patch.dict(os.environ, dict(self.env, PATH=str(self.work)), clear=True):
            env = gate["provider_env"](self.work, cli)
        self.assertEqual(env["PROVIDER_BIN"], str(self.provider))
        self.assertFalse(list(runtime.rglob("__pycache__")))

    def test_bad_saved_metadata_cannot_be_an_answer_or_resume_target(self):
        self.request("seed", "start")
        path = self.records / "seed.json"
        valid = json.loads(path.read_text())
        for changes in ({"conversation_id": "latest"}, {"reply": " "}, {"num_turns": True},
                        {"model": None}, {"ok": False}, {"status": "running"}, {"dir": "relative"}):
            with self.subTest(changes=changes):
                raw = json.dumps({**valid, **changes})
                path.write_text(raw)
                self.request("seed", rc=1)
                self.request("seed", "start", rc=1)
                self.request("next", "follow", "--resume", "seed", rc=1)
                self.assertEqual(path.read_text(), raw)
                self.assertFalse((self.records / "next.json").exists())
        path.write_text('{"status":"failed",' + json.dumps(valid)[1:])
        self.request("seed", rc=1)
        self.request("next", "follow", "--resume", "seed", rc=1)
        self.assertEqual(len(self.calls()), 1)

    def test_running_request_and_competing_resume(self):
        self.request("seed", "start")
        (self.root / "mode").write_text("block")
        task = ("next", "follow", "--resume", "seed")
        with subprocess.Popen(self.command(*task), cwd=self.work, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as waiter:
            try:
                started = self.root / "started"
                deadline = time.monotonic() + 5
                while not started.exists() and waiter.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(started.exists())
                running = self.request("next")
                self.assertEqual(running["status"], "running")
                self.assertNotIn("reply", running)
                self.assertEqual(self.request(*task), running)
                self.request("competing", "other", "--resume", "seed", rc=1)
            finally:
                (self.root / "release").touch()
                stdout, stderr = waiter.communicate(timeout=10)
        self.assertEqual(waiter.returncode, 0, (stdout, stderr))
        finished = json.loads(stdout)
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(self.request("next"), finished)
        self.assertEqual(len(self.calls()), 2)

    def test_timeout_is_terminal(self):
        first = self.request("seed", "start")
        failed = self.request("slow", "wait", "--resume", "seed", "--timeout", "1", mode="slow", rc=1)
        self.assertIn("timed out", failed["error"])
        self.assertEqual(self.request("slow", rc=1), failed)
        self.assertEqual(self.request("slow", "wait", "--resume", "seed", rc=1), failed)
        self.assertEqual(self.request("seed"), first)
        self.request("fresh", "retry", "--resume", "seed", rc=1)
        self.assertEqual(len(self.calls()), 2)
        self.check_call(self.calls()[-1], "wait", CONVERSATION)


if __name__ == "__main__":
    unittest.main()
