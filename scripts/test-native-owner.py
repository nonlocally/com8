#!/usr/bin/env python3
"""Offline CLI coverage for native to terminal ownership on both providers."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import runpy
import subprocess
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class OwnershipChecks:
    def setUp(self):
        # Reuse each adapter's isolated HOME, minimal PATH and fake executable.
        module = runpy.run_path(str(Path(__file__).with_name(f"test-{self.provider}-run.py")))
        self.fixture = module[self.fixture_class]()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.base = [str(module["CLI"]), "native", self.provider]
        self.request = self.fixture.cli if self.provider == "codex" else self.fixture.request
        self.seed = self.request("seed", "start")
        self.head = self.fixture.records / ("thread." + self.seed[self.session_key] + ".head")

    def ownership(self, action, key, *, refused=False):
        proc = subprocess.run([*self.base, action, "--request-id", key],
                              env=self.fixture.env, cwd=self.fixture.root,
                              capture_output=True, encoding="utf-8", timeout=10)
        if refused is None:  # Either caller can win a simultaneous handoff.
            refused = proc.returncode != 0
        self.assertEqual(proc.returncode, int(refused), (proc.stdout, proc.stderr))
        self.assertTrue(proc.stdout, proc.stderr)
        record = json.loads(proc.stdout)
        self.assertEqual(record["request_id"], key)
        self.assertIs(record["ok"], not refused)
        self.assertNotIn("reply", record)
        self.assertNotIn("fingerprint", record)
        if action == "owner" and not refused:
            self.assertIs(type(record["submit_version"]), int)
            self.assertEqual(record["submit_version"], 1)
            self.assertIs(type(record["workspace_current"]), bool)
        else:
            self.assertNotIn("submit_version", record)
            self.assertNotIn("workspace_current", record)
        if action == "handoff" and not refused:
            self.assertEqual(record["terminal_argv"], self.terminal_argv())
        else:
            self.assertNotIn("terminal_argv", record)
        if refused:
            self.assertEqual(record["status"], "failed")
            self.assertTrue(record["error"])
        else:
            self.assertEqual(record["status"], "ownership" if action == "owner" else "transferred")
            self.assertEqual(record[self.session_key], self.seed[self.session_key])
            self.assertEqual(record["dir"], str(self.fixture.work))
        return record

    def check_owner(self, key, owner, head):
        record = self.ownership("owner", key)
        self.assertEqual((record["owner"], record["head_request_id"]), (owner, head))
        return record

    def test_submit_capability_is_local_to_owner_response(self):
        request = self.fixture.records / "seed.json"
        before = (request.read_bytes(), self.head.read_bytes())
        self.assertNotIn("submit_version", self.seed)
        self.assertNotIn("workspace_current", self.seed)
        self.assertIs(self.check_owner("seed", "native", "seed")["workspace_current"], True)
        self.assertEqual((request.read_bytes(), self.head.read_bytes()), before)
        self.assertEqual(self.request("seed"), self.seed)
        self.assertEqual(len(self.fixture.calls()), 1)

    def test_latest_only_and_one_way_across_request_ids(self):
        self.check_owner("seed", "native", "seed")
        latest = self.request("next", "continue", "--resume", "seed")
        self.ownership("handoff", "seed", refused=True)
        self.request("stale", "work", "--resume", "seed", rc=1)
        self.check_owner("seed", "native", "next")
        transfer = self.ownership("handoff", "next")
        self.assertEqual((transfer["owner"], transfer["head_request_id"]), ("terminal", "next"))
        self.ownership("handoff", "next", refused=True)
        for key in ("seed", "next"):
            self.request("blocked-" + key, "work", "--resume", key, rc=1)
            self.check_owner(key, "terminal", "next")
        self.assertEqual(self.request("seed"), self.seed)
        self.assertEqual(self.request("next", "continue", "--resume", "seed"), latest)
        self.assertEqual(self.request("next"), latest)
        self.assertEqual(len(self.fixture.calls()), 2)

    def test_missing_binary_preserves_native_ownership(self):
        binary = self.fixture.provider
        hidden = binary.with_suffix(".missing")
        binary.rename(hidden)
        try:
            self.ownership("handoff", "seed", refused=True)
        finally:
            hidden.rename(binary)
        self.check_owner("seed", "native", "seed")
        self.assertEqual(self.ownership("handoff", "seed")["owner"], "terminal")
        self.assertEqual(len(self.fixture.calls()), 1)

    def test_two_handoffs_have_one_winner(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(self.ownership, "handoff", "seed", refused=None) for _ in range(2)]
            outcomes = [attempt.result()["status"] for attempt in attempts]
        self.assertCountEqual(outcomes, ["transferred", "failed"])
        self.check_owner("seed", "terminal", "seed")
        self.assertEqual(len(self.fixture.calls()), 1)

    def test_redirected_workspace_does_not_transfer(self):
        original = self.fixture.work
        archived = original.with_name("original")
        other = original.with_name("different")
        other.mkdir()
        original.rename(archived)
        original.symlink_to(other, target_is_directory=True)
        try:
            self.ownership("handoff", "seed", refused=True)
            self.assertIs(self.check_owner("seed", "native", "seed")["workspace_current"], False)
        finally:
            original.unlink()
            archived.rename(original)
        self.assertEqual(self.ownership("handoff", "seed")["owner"], "terminal")
        self.assertEqual(len(self.fixture.calls()), 1)

    def check_workspace_refused(self, before, key="retry", *, changed=False):
        self.assertNotIn("error_code", self.ownership("handoff", "seed", refused=True))
        self.assertEqual(self.head.read_bytes(), before)
        # Run outside the project so a regular file at its path reaches the
        # CLI's preflight instead of failing in the test's chdir.
        command = self.fixture.cmd if self.provider == "codex" else self.fixture.command
        proc = subprocess.run(command(key, "continue", "--resume", "seed"),
                              env=self.fixture.env, cwd=self.fixture.root,
                              capture_output=True, encoding="utf-8", timeout=10)
        self.assertEqual(proc.returncode, 1, (proc.stdout, proc.stderr))
        refusal = json.loads(proc.stdout)
        self.assertEqual((refusal["request_id"], refusal["status"]), (key, "failed"))
        self.assertIs(refusal["ok"], False)
        if changed:
            self.assertEqual(refusal, dict(request_id=key, status="failed", ok=False, dir=str(self.fixture.work),
                                           resume="seed", error_code="workspace_changed",
                                           error="workspace changed, missing or unbound"))
            self.assertFalse((self.fixture.records / (key + ".json")).exists())
        else:
            self.assertNotIn("error_code", refusal)
        self.assertEqual(self.head.read_bytes(), before)
        self.assertEqual(len(self.fixture.calls()), 1)

    def test_workspace_replacement_does_not_consume_a_resume(self):
        before = self.head.read_bytes()
        project = self.fixture.work
        original = project.with_name("original")

        def check_mismatch(*, changed=True):
            owner = self.check_owner("seed", "native", "seed")
            self.assertIs(owner["workspace_bound"], True)
            self.assertIs(owner["workspace_current"], False)
            self.assertEqual(self.head.read_bytes(), before)
            self.check_workspace_refused(before, changed=changed)

        project.rename(original)
        check_mismatch(changed=False)  # The initial path lookup failed before the identity check.
        project.mkdir()
        self.assertEqual(self.request("seed"), self.seed)
        check_mismatch()
        project.rmdir()
        project.write_text("no longer a directory")
        check_mismatch()
        project.unlink()
        original.rename(project)
        (project / "notes").write_text("ordinary project edits are allowed")
        self.assertIs(self.check_owner("seed", "native", "seed")["workspace_current"], True)
        self.assertEqual(self.request("retry", "continue", "--resume", "seed")["status"], "completed")
        self.assertEqual(self.ownership("handoff", "retry")["owner"], "terminal")
        self.assertEqual(len(self.fixture.calls()), 2)

    def test_legacy_head_without_workspace_identity_is_read_only(self):
        record = json.loads(self.head.read_bytes())
        info = self.fixture.work.stat()
        self.assertEqual(record.pop("workspace_id"), [info.st_dev, info.st_ino])
        self.assertIs(self.check_owner("seed", "native", "seed")["workspace_bound"], True)
        self.head.write_text(json.dumps(record))
        before = self.head.read_bytes()
        legacy = self.check_owner("seed", "native", "seed")
        self.assertIs(legacy["workspace_bound"], False)
        self.assertIs(legacy["workspace_current"], False)
        self.check_workspace_refused(before)
        self.assertEqual(self.request("seed"), self.seed)

    def test_malformed_workspace_identity_is_not_a_legacy_head(self):
        record = json.loads(self.head.read_bytes())
        dev, ino = record["workspace_id"]
        for i, value in enumerate(([True, ino], [dev, False], [float(dev), ino], [dev], None)):
            with self.subTest(workspace_id=value):
                self.head.write_text(json.dumps(dict(record, workspace_id=value)))
                before = self.head.read_bytes()
                self.ownership("owner", "seed", refused=True)
                self.check_workspace_refused(before, "bad-" + str(i))
        self.assertEqual(self.request("seed"), self.seed)

    def synthetic_resume(self):
        source = Path(__file__).resolve().parents[1] / "lib"
        impl = runpy.run_path(str(source / (self.provider + "_run.py")))
        adapter = impl["Codex" if self.provider == "codex" else "Antigravity"]()
        runner = runpy.run_path(str(source / "native_run.py"))
        args = SimpleNamespace(request_id="abandoned", resume="seed", dir=str(self.fixture.work),
                               timeout=30, model=None, effort=None)
        return runner["run"], adapter, args

    def test_failed_preflight_keeps_original_head_without_launching(self):
        run, adapter, args = self.synthetic_resume()
        before = self.head.read_bytes()
        with patch.dict(os.environ, self.fixture.env, clear=True), \
                patch.object(adapter, "checkpoint", side_effect=OSError("metadata unavailable")), \
                patch.object(adapter, "invoke") as invoke:
            failed = run(self.fixture.records, args, b"continue", adapter)
            self.assertEqual(failed["status"], "failed")
            self.assertNotIn("error_code", failed)
            with self.assertRaises(run.__globals__["RunError"]):
                run.__globals__["ownership"](self.fixture.records, "seed", adapter, True)
            invoke.assert_not_called()
        self.assertEqual(self.head.read_bytes(), before)
        self.assertEqual(self.request("valid", "next", "--resume", "seed")["status"], "completed")
        self.assertEqual(len(self.fixture.calls()), 2)

    def test_project_replaced_after_submission_cannot_become_the_next_owner(self):
        run, adapter, args = self.synthetic_resume()
        project = self.fixture.work
        original = project.with_name("before-resume")
        before = json.loads(self.head.read_bytes())["workspace_id"]
        invoke = adapter.invoke

        def replace_after_reply(*params):
            response = invoke(*params)
            project.rename(original)
            project.mkdir()
            return response

        with patch.dict(os.environ, self.fixture.env, clear=True), \
                patch.object(adapter, "invoke", side_effect=replace_after_reply):
            saved = run(self.fixture.records, args, b"continue", adapter)
        self.assertEqual(saved["status"], "completed")
        self.assertNotIn("error_code", saved)
        self.assertEqual(self.request("abandoned")["reply"], saved["reply"])
        self.assertEqual(json.loads(self.head.read_bytes())["workspace_id"], before)
        self.check_owner("abandoned", "uncertain", "abandoned")
        project.rmdir()
        original.rename(project)
        self.ownership("handoff", "abandoned", refused=True)
        self.request("blocked", "again", "--resume", "abandoned", rc=1)
        self.assertEqual(len(self.fixture.calls()), 2)

    def check_missing_checkpoint(self, *, resume, fault):
        run, adapter, args = self.synthetic_resume()
        if not resume:
            args.resume = None
            # Run the fresh request against an independent local state.
            self.fixture.records = self.fixture.root / "fresh" / (self.provider + "-runs")
            self.fixture.records.mkdir(parents=True, mode=0o700)
            self.fixture.env["COMM_STATE"] = str(self.fixture.records.parent)
        with patch.dict(os.environ, self.fixture.env, clear=True):
            stages = [adapter.checkpoint(self.seed[self.session_key])] if resume else []
            stages.append(fault)
            with patch.object(adapter, "checkpoint", side_effect=stages) as probe:
                saved = run(self.fixture.records, args, b"continue", adapter)
            self.assertEqual(probe.call_count, len(stages))
            self.assertEqual(run(self.fixture.records, args, b"continue", adapter), saved)
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(self.request("abandoned")["reply"], saved["reply"])
        for key in (("seed", "abandoned") if resume else ("abandoned",)):
            receipt = self.check_owner(key, "uncertain", "abandoned")
            self.assertNotIn("pending_request_id", receipt)
            self.ownership("handoff", key, refused=True)
            self.request("again-" + key, "retry", "--resume", key, rc=1)
        self.assertEqual(len(self.fixture.calls()), 2)

    def test_post_success_checkpoint_error_preserves_fresh_answer(self):
        self.check_missing_checkpoint(resume=False, fault=OSError("could not stat session"))

    def test_post_success_checkpoint_error_preserves_resumed_answer(self):
        self.check_missing_checkpoint(resume=True, fault=OSError("could not stat session"))

    def test_missing_checkpoint_does_not_imply_native_ownership(self):
        self.check_missing_checkpoint(resume=True, fault=None)

    def test_lost_runner_cannot_free_the_predecessor(self):
        # Simulate loss of the runner itself at the provider boundary. No
        # external process is started or killed to simulate the interruption.
        run, adapter, args = self.synthetic_resume()
        with patch.dict(os.environ, self.fixture.env, clear=True), \
                patch.object(adapter, "invoke", side_effect=SystemExit(9)) as boundary:
            with self.assertRaises(SystemExit):
                run(self.fixture.records, args, b"continue", adapter)
            boundary.assert_called_once()
        self.assertIn("interrupted", self.request("abandoned", rc=1)["error"])
        receipt = self.check_owner("seed", "uncertain", "seed")
        self.assertEqual(receipt["pending_request_id"], "abandoned")
        self.ownership("handoff", "seed", refused=True)
        self.request("new", "retry", "--resume", "seed", rc=1)
        self.assertEqual(self.request("seed"), self.seed)
        self.assertEqual(len(self.fixture.calls()), 1)

    def test_resume_while_answer_is_published_can_retry_same_id(self):
        run, adapter, args = self.synthetic_resume()
        args.request_id = "next"
        followup = ("third", "continue", "--resume", "next")
        save = run.__globals__["save"]
        attempts = []

        def publish(path, data):
            save(path, data)
            if path.name == "next.json" and data["status"] == "completed":
                # A replacement controller sees the answer before the
                # runner has published the next owner or released its lock.
                self.assertEqual(self.request("next")["reply"], data["reply"])
                attempts.append(self.request(*followup, mode="third", rc=1))

        with patch.dict(os.environ, self.fixture.env, clear=True), \
                patch.dict(run.__globals__, save=publish):
            self.assertTrue(run(self.fixture.records, args, b"continue", adapter)["ok"])
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["error_code"], "resume_busy")
        self.assertEqual(attempts[0]["error"], "another run or handoff owns this session")
        self.assertFalse((self.fixture.records / "third.json").exists())
        self.assertEqual(self.request("third", rc=1)["error"], "unknown request ID")
        self.assertEqual(len(self.fixture.calls()), 2)
        self.check_owner("next", "native", "next")
        answer = self.request(*followup, mode="third")
        self.assertEqual(answer["status"], "completed")
        self.assertEqual(self.request(*followup, mode="third"), answer)
        self.check_owner("next", "native", "third")
        self.assertEqual(len(self.fixture.calls()), 3)

    def test_fresh_session_collision_after_launch_is_not_retryable(self):
        # Both fake providers reuse the seed's UUID for a fresh run. The
        # runner can only discover this collision once it has submitted work.
        run, _, _ = self.synthetic_resume()
        with run.__globals__["session_lock"](self.fixture.records, self.seed[self.session_key]):
            failed = self.request("fresh", "start", rc=1)
            self.assertEqual(failed["error"], "another run or handoff owns this session")
            self.assertNotIn("error_code", failed)
        self.assertEqual(self.request("fresh", rc=1), failed)
        self.assertEqual(self.request("fresh", "start", rc=1), failed)
        self.assertEqual(len(self.fixture.calls()), 2)

    def test_lost_head_update_preserves_the_completed_answer(self):
        run, adapter, args = self.synthetic_resume()
        response = {self.session_key: self.seed[self.session_key], "reply": "second answer"}
        if self.provider == "agy":
            response.update(num_turns=2, model=self.seed["model"])
        save = run.__globals__["save"]

        def interrupt(path, data):
            if path.suffix == ".head" and data["owner"] == "native":
                raise SystemExit(9)
            save(path, data)

        with patch.dict(os.environ, self.fixture.env, clear=True), \
                patch.object(adapter, "invoke", return_value=response), \
                patch.dict(run.__globals__, save=interrupt), self.assertRaises(SystemExit):
            run(self.fixture.records, args, b"continue", adapter)
        self.assertEqual(self.request("abandoned")["reply"], "second answer")
        for key in ("seed", "abandoned"):
            self.assertEqual(self.check_owner(key, "uncertain", "seed")["pending_request_id"], "abandoned")
            self.ownership("handoff", key, refused=True)
            self.request("again-" + key, "retry", "--resume", key, rc=1)
        self.assertEqual(len(self.fixture.calls()), 1)

    def test_handoff_refused_while_provider_is_running(self):
        # Both fakes log entry before waiting. Release only after checking that
        # the active native turn excluded the handoff.
        release = self.fixture.root / ("go" if self.provider == "codex" else "release")
        log = self.fixture.root / "calls"
        with ThreadPoolExecutor(max_workers=1) as pool:
            active = pool.submit(self.request, "next", "work", "--resume", "seed", mode="block")
            try:
                deadline = time.monotonic() + 5
                while log.read_bytes().count(b"\n") < 2 and time.monotonic() < deadline and not active.done():
                    time.sleep(.02)
                self.assertEqual(len(self.fixture.calls()), 2)
                self.ownership("handoff", "seed", refused=True)
                self.assertFalse(active.done())
            finally:
                release.touch()
            self.assertEqual(active.result()["status"], "completed")
        self.check_owner("seed", "native", "next")
        self.assertEqual(len(self.fixture.calls()), 2)

    def test_missing_terminal_event_leaves_ownership_uncertain(self):
        failed = self.request("lost", "work", "--resume", "seed", mode="partial", rc=1)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(self.check_owner("seed", "uncertain", "seed")["pending_request_id"], "lost")
        self.ownership("handoff", "seed", refused=True)
        self.ownership("handoff", "lost", refused=True)
        self.request("again", "retry", "--resume", "seed", rc=1)
        self.assertEqual(self.request("lost", rc=1), failed)
        self.assertEqual(self.check_owner("seed", "uncertain", "seed")["pending_request_id"], "lost")
        self.assertEqual(len(self.fixture.calls()), 2)


class CodexOwnershipTest(OwnershipChecks, unittest.TestCase):
    provider = "codex"
    fixture_class = "RunTest"
    session_key = "thread_id"

    def terminal_argv(self):
        return [str(self.fixture.provider), "resume", "--no-daemon", "--include-non-interactive",
                "--sandbox", "read-only", "-C", str(self.fixture.work), self.seed["thread_id"]]


class AgyOwnershipTest(OwnershipChecks, unittest.TestCase):
    provider = "agy"
    fixture_class = "AgyRunTest"
    session_key = "conversation_id"

    def terminal_argv(self):
        return [str(self.fixture.provider), "--mode", "plan", "--sandbox",
                "--conversation", self.seed["conversation_id"]]


if __name__ == "__main__":
    unittest.main()
