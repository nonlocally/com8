#!/usr/bin/env python3
"""One-shot reservation and recovery through the CLI, with isolated fake providers."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import runpy
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch


TASK = "private Ω\n--help\n".encode()


class SubmitChecks:
    def setUp(self):
        module = runpy.run_path(str(Path(__file__).with_name(f"test-{self.provider}-run.py")))
        self.fake = module[self.fixture]()
        self.addCleanup(self.fake.doCleanups)
        self.fake.setUp()
        self.env = dict(self.fake.env, TMPDIR=str(self.fake.root))
        self.base = [str(module["CLI"]), "native", self.provider]
        self.model = module["MODEL"]
        self.options = ["--model", self.model, "--effort", "xhigh"]
        self.release = self.fake.root / ("go" if self.provider == "codex" else "release")
        self.addCleanup(self.release.touch)

    def mode(self, mode):
        self.env["MODE"] = mode
        (self.fake.root / "mode").write_text(mode)

    def command(self, action, key, *flags):
        cmd = [*self.base, action, "--request-id", key]
        if action in ("run", "submit"):
            cmd += ["--dir", str(self.fake.work), *flags, "--stdin", "--stdin-bytes", str(len(TASK))]
        return cmd

    def call(self, action, key, *flags, rc=0, task=TASK):
        proc = subprocess.run(self.command(action, key, *flags), cwd=self.fake.work,
                              input=task, env=self.env, capture_output=True, timeout=12)
        if rc is not None:
            self.assertEqual(proc.returncode, rc, (proc.stdout, proc.stderr))
        row = json.loads(proc.stdout)
        self.assertEqual(row["request_id"], key)
        self.assertNotIn("fingerprint", row)
        if action == "submit":
            self.assertNotIn("reply", row)
            self.assertEqual(proc.returncode, int(row["status"] != "reserved"))
        return row

    def finish(self, key, rc=0):
        self.release.touch()
        # The writer releases its lock only after publishing the new head.
        with (self.fake.records / (key + ".lock")).open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
        return self.call("result", key, rc=rc)

    def test_fresh_race_and_replay(self):
        self.mode("block")
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(lambda _: self.call("submit", "first", rc=None), range(2)))
        self.assertCountEqual([r["status"] for r in rows], ["reserved", "failed"])
        receipt = dict(request_id="first", ok=True, status="reserved", dir=str(self.fake.work), resume=None)
        self.assertIn(receipt, rows)
        running = self.call("result", "first")
        self.assertEqual(running, dict(receipt, ok=False, status="running"))
        self.assertEqual(self.call("run", "first"), running)
        self.assertEqual(self.call("submit", "first", rc=1)["error"], "request ID already exists, check result")
        self.assertIn("different task", self.call("submit", "first", *self.options, rc=1)["error"])
        answer = self.finish("first")
        self.assertTrue(answer["reply"])
        self.assertEqual(self.call("run", "first"), answer)
        self.assertIn("check result", self.call("submit", "first", rc=1)["error"])
        self.assertEqual(self.call("result", "first"), answer)
        self.assertEqual(len(self.fake.calls()), 1)

    def test_follow_up_reservation_and_busy(self):
        first = self.call("run", "first")
        head = self.fake.records / ("thread." + first[self.session_key] + ".head")
        self.mode("block")
        args = ("--resume", "first", *self.options)
        receipt = dict(request_id="next", ok=True, status="reserved", dir=str(self.fake.work),
                       resume="first", requested_model=self.model, requested_effort="xhigh")
        saved_fields = dict(receipt, ok=False)
        if self.provider == "agy":  # The original Antigravity result format.
            del saved_fields["requested_model"], saved_fields["requested_effort"]
        with head.with_suffix(".lock").open("rb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            busy = self.call("submit", "next", *args, rc=1)
            self.assertEqual(busy, dict(saved_fields, status="failed", error_code="resume_busy",
                                        error="another run or handoff owns this session"))
            self.assertEqual(self.call("result", "next", rc=1)["error"], "unknown request ID")
        self.assertEqual(self.call("owner", "first")["head_request_id"], "first")
        self.assertEqual(self.call("submit", "next", *args), receipt)
        saved = json.loads(head.read_bytes())
        self.assertEqual((saved["owner"], saved["pending_request_id"]), ("uncertain", "next"))
        self.assertEqual(self.call("result", "next"), dict(saved_fields, status="running"))
        self.assertEqual(self.call("submit", "other", *args, rc=1)["error_code"], "resume_busy")
        self.call("handoff", "first", rc=1)
        answer = self.finish("next")
        self.assertEqual(answer[self.session_key], first[self.session_key])
        self.assertEqual(self.call("run", "next", *args), answer)
        self.assertIn("latest", self.call("submit", "stale", *args, rc=1)["error"])
        self.assertEqual(self.call("handoff", "next")["owner"], "terminal")
        self.assertIn("terminal", self.call("submit", "again", "--resume", "next", rc=1)["error"])
        self.assertEqual(len(self.fake.calls()), 2)

    def test_swap_after_owner_read_refuses_before_reserving(self):
        first = self.call("run", "first")
        head = self.fake.records / ("thread." + first[self.session_key] + ".head")
        before = head.read_bytes()
        args = ("--resume", "first", *self.options)
        self.assertIs(self.call("owner", "first")["workspace_current"], True)
        project = self.fake.work
        original = project.with_name("original")
        project.rename(original)
        project.mkdir()
        refused = self.call("submit", "next", *args, rc=1)
        expected = dict(request_id="next", dir=str(project), resume="first", ok=False, status="failed",
                        error_code="workspace_changed", error="workspace changed, missing or unbound")
        if self.provider == "codex":
            expected.update(requested_model=self.model, requested_effort="xhigh")
        self.assertEqual(refused, expected)
        self.assertIs(refused["ok"], False)
        self.assertEqual(self.call("result", "next", rc=1)["error"], "unknown request ID")
        self.assertEqual(head.read_bytes(), before)
        self.assertEqual(self.call("result", "first"), first)
        self.assertEqual(len(self.fake.calls()), 1)
        project.rmdir()
        original.rename(project)
        self.assertIs(self.call("owner", "first")["workspace_current"], True)
        self.assertEqual(self.call("submit", "next", *args)["status"], "reserved")
        self.assertEqual(self.finish("next")[self.session_key], first[self.session_key])
        self.assertNotIn("error_code", self.call("submit", "next", *args, rc=1))
        self.assertEqual(len(self.fake.calls()), 2)

    def test_bad_input_and_missing_provider_never_reserve(self):
        for task in (TASK[:-1], TASK + b"x"):
            self.assertEqual(self.call("submit", "new", rc=1, task=task)["error"], "incomplete task input")
        self.assertFalse((self.fake.records / "new.json").exists())
        self.fake.provider.unlink()
        missing = self.call("submit", "new", rc=1)
        self.assertIn("unavailable", missing["error"])
        self.assertEqual(self.call("result", "new", rc=1), missing)
        self.assertFalse(self.fake.calls())

    def test_failed_turn_is_recovered_only_by_result(self):
        self.call("run", "seed")
        self.mode("partial")
        args = ("--resume", "seed")
        self.assertEqual(self.call("submit", "failed", *args)["status"], "reserved")
        failed = self.finish("failed", rc=1)
        self.assertNotIn("reply", failed)
        self.assertEqual(self.call("owner", "seed")["pending_request_id"], "failed")
        self.assertIn("check result", self.call("submit", "failed", *args, rc=1)["error"])
        self.assertIn("uncertain", self.call("submit", "other", *args, rc=1)["error"])
        self.assertEqual(self.call("result", "failed", rc=1), failed)
        self.assertEqual(len(self.fake.calls()), 2)

    def test_caller_output_closed_before_reservation(self):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as gone:
            p = subprocess.run(self.command("submit", "lost"), input=TASK, env=self.env,
                               stdout=gone, stderr=subprocess.PIPE, timeout=10)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn(b"Traceback", p.stderr)
        self.assertEqual(self.finish("lost")["status"], "completed")
        self.assertEqual(len(self.fake.calls()), 1)

    def seed_executor(self):
        first = self.call("run", "seed")
        head = self.fake.records / ("thread." + first[self.session_key] + ".head")
        source = Path(__file__).resolve().parents[1] / "lib"
        adapter = runpy.run_path(str(source / (self.provider + "_run.py")))[self.adapter]()
        run = runpy.run_path(str(source / "native_run.py"))["run"]
        args = SimpleNamespace(request_id="next", resume="seed", dir=str(self.fake.work),
                               timeout=10, model=None, effort=None)
        return run, head, args, adapter

    def test_reservation_precedes_provider_and_survives_runner_loss(self):
        run, head, args, adapter = self.seed_executor()
        reader, writer = os.pipe()

        def disappear(*params):
            self.assertTrue(receipt.closed)
            self.assertEqual(json.loads(pipe.read()), dict(request_id="next", ok=True, status="reserved",
                                                         dir=args.dir, resume="seed"))
            self.assertEqual(json.loads(head.read_bytes())["pending_request_id"], "next")
            self.assertEqual(self.call("result", "next")["status"], "running")
            raise SystemExit(9)

        with os.fdopen(reader, "rb") as pipe, os.fdopen(writer, "wb") as receipt, \
                patch.dict(os.environ, self.env, clear=True), patch.object(adapter, "invoke", disappear):
            with self.assertRaises(SystemExit):
                run(self.fake.records, args, TASK, adapter, receipt)
        self.assertIn("check result", self.call("submit", "next", "--resume", "seed", rc=1)["error"])
        self.assertIn("outcome unknown", self.call("result", "next", rc=1)["error"])
        self.assertEqual(self.call("owner", "seed")["pending_request_id"], "next")
        self.call("handoff", "seed", rc=1)
        self.assertEqual(len(self.fake.calls()), 1)

    def test_executor_pipe_lost_and_failed_reservation(self):
        run, head, args, adapter = self.seed_executor()
        save = run.__globals__["save"]

        def fail_head(path, row):
            if path == head:
                raise OSError("cannot persist reservation")
            save(path, row)

        with patch.dict(os.environ, self.env, clear=True):
            reader, writer = os.pipe()
            with os.fdopen(reader, "rb") as pipe:
                with patch.dict(run.__globals__, save=fail_head), os.fdopen(writer, "wb") as receipt:
                    failed = run(self.fake.records, args, TASK, adapter, receipt)
                self.assertEqual(failed["status"], "failed")
                self.assertEqual(pipe.read(), b"")
            self.assertEqual(len(self.fake.calls()), 1)
            args.request_id = "disconnected"
            reader, writer = os.pipe()
            os.close(reader)
            with os.fdopen(writer, "wb") as receipt:
                answer = run(self.fake.records, args, TASK, adapter, receipt)
        self.assertEqual(self.call("result", args.request_id)["reply"], answer["reply"])
        self.assertEqual(len(self.fake.calls()), 2)


class CodexSubmitTest(SubmitChecks, unittest.TestCase):
    provider, fixture, adapter, session_key = "codex", "RunTest", "Codex", "thread_id"


class AgySubmitTest(SubmitChecks, unittest.TestCase):
    provider, fixture, adapter, session_key = "agy", "AgyRunTest", "Antigravity", "conversation_id"


if __name__ == "__main__":
    unittest.main()
