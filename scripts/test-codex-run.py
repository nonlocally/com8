#!/usr/bin/env python3
"""Native read-only Codex runs with an isolated fake provider. No real credentials or services."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid


CLI = Path(__file__).resolve().parents[1] / "bin/com8"
THREAD = "12345678-9abc-4def-8000-0123456789ab"
BASE = ["exec", "--ignore-user-config", "--sandbox", "read-only", "--json", "--skip-git-repo-check"]
MODEL = "fixture/v2.1:review-fast"
FAKE = r'''
import json, os, subprocess, sys, time
from pathlib import Path

home = Path.home()
mode = os.environ.get("MODE", "good")
THREAD = os.environ.get("FAKE_THREAD_ID", THREAD)
argv = sys.argv[1:]
assert argv[0] == "exec" and argv[-1] == "-"
assert argv[argv.index("--sandbox") + 1] == "read-only"
assert "--ignore-user-config" in argv and "--json" in argv
assert not any(k in os.environ for k in ["CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_CODE_MESSAGING_SOCKET", "TMUX", "TMUX_PANE"])
assert "resume" not in argv or argv[argv.index("resume") + 1] == THREAD
text = sys.stdin.buffer.read().decode()
with (home / "calls").open("a") as f:
    print(json.dumps([argv, text, os.getcwd()]), file=f)
if mode == "block":
    for _ in range(250):
        if (home / "go").exists():
            break
        time.sleep(.02)
elif mode == "slow":
    subprocess.run([sys.executable, "-c", "import time, pathlib; time.sleep(1.5); pathlib.Path.home().joinpath('late').touch()"])
sessions = home / ".codex/sessions"
sessions.mkdir(parents=True, exist_ok=True)
(sessions / ("rollout-" + THREAD + ".jsonl")).touch()
other = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
def send(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)))
send("thread.started", thread_id=other if mode == "wrong" else THREAD)
if mode == "duplicate-thread":
    send("thread.started", thread_id=THREAD)
for row in json.loads(os.environ.get("BEFORE_TURN", "[]")):
    print(json.dumps(row))
turn = {"turn_id": "one"} if mode in ("exact-turn", "mixed-turn", "mixed-item", "mixed-end") else {}
send("turn.started", **turn)
if mode == "invalid":
    send(["error"])
if mode == "foreign":
    send("item.started", thread_id=other)
if mode == "foreign-item":
    send("item.started", item={"thread_id": other})
if mode == "mixed-turn":
    turn = {"turn_id": "two"}
if mode == "late-mismatch":
    send("item.started", turn_id="one")
    turn = {"turn_id": "two"}
if mode == "malformed-turn":
    turn = {"turn_id": False}
item = dict(type="agent_message", phase="final_answer", text="ok ✓")
if mode in ("legacy", "progress", "unfinished"):
    del item["phase"]
if mode == "null-first":
    send("item.completed", item=dict(item, text=None))
if mode == "foreign-final":
    send("item.started", turn_id="one")
    item.update(turn_id="two")
if mode == "mixed-item":
    item.update(turn_id="two")
if mode in ("exact-turn", "item-only"):
    item.update(turn_id="one")
if mode == "mixed":
    item.update(thread_id=other)
if mode == "commentary":
    item.update(phase="commentary")
send("item.completed", item=item, **turn)
if mode == "progress":
    send("item.completed", item={"type": "command_execution"})
if mode == "unfinished":
    send("item.started", item={"type": "command_execution"})
if mode == "ambiguous":
    send("item.completed", item=item)
for row in json.loads(os.environ.get("AFTER_ANSWER", "[]")):
    print(json.dumps(row))
if mode == "mixed-end":
    turn = {"turn_id": "two"}
if mode != "partial":
    send("turn.failed" if mode == "failed" else "turn.completed", **turn)
if mode == "nonzero":
    print("provider-private", file=sys.stderr)
    sys.exit(3)
'''


class RunTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.work = self.root / "test project"
        self.work.mkdir()
        self.records = self.root / "state/codex-runs"
        tools = self.root / "bin"
        tools.mkdir()
        # A minimal PATH makes a missing-tool test independent of installed clients.
        for command in ("bash", "dirname", "python3", "readlink"):
            (tools / command).symlink_to(shutil.which(command))
        self.provider = tools / "codex"
        self.provider.write_text("#!/usr/bin/env python3\nTHREAD = %r\n" % THREAD + FAKE)
        self.provider.chmod(0o700)
        self.env = dict(HOME=str(self.root), PATH=str(tools), COMM_STATE=str(self.root / "state"),
                        CODEX_THREAD_ID="parent", CODEX_SESSION_ID="parent",
                        CLAUDE_CODE_MESSAGING_SOCKET="parent", TMUX="parent", TMUX_PANE="parent")

    def cmd(self, key, msg=None, *flags):
        return [str(CLI), "native", "codex", "result" if msg is None else "run", "--request-id", key,
                *([] if msg is None else ["--dir", str(self.work), *flags, "--", msg])]

    def cli(self, key, msg=None, *flags, mode="good", rc=0):
        p = subprocess.run(self.cmd(key, msg, *flags), env=dict(self.env, MODE=mode), cwd=self.work,
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, rc, (p.stdout, p.stderr))
        return json.loads(p.stdout)

    def calls(self):
        path = self.root / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_literal_option_names_are_messages_after_separator(self):
        for index, text in enumerate(("--help", "--stdin", "--timeout=1", "--")):
            with self.subTest(text=text):
                self.env["FAKE_THREAD_ID"] = str(uuid.uuid4())
                self.assertTrue(self.cli("literal-" + str(index), text, "--timeout", "5")["ok"])
                self.assertEqual(self.calls()[-1][1], text)
        for args in (self.cmd("bad", "message", "--stdin"), self.cmd("bad", "one") + ["two"]):
            result = subprocess.run(args, env=self.env, cwd=self.work, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 2)
        self.assertEqual(len(self.calls()), 4)
        self.assertFalse((self.records / "bad.json").exists())

    def test_recover_resume_and_replay(self):
        task = "--help $(false) 'secret'\nΩ"
        first = self.cli("a", task)
        self.assertEqual((first["ok"], first["reply"], first["thread_id"]), (True, "ok ✓", THREAD))
        self.assertEqual(self.cli("a"), first)
        self.assertEqual(self.cli("a", task, "--timeout", "2"), first)
        self.assertIn("different task", self.cli("a", "other", rc=1)["error"])
        self.assertEqual(self.cli("b", "next", "--resume", "a")["thread_id"], THREAD)
        self.assertEqual(len(self.calls()), 2)
        args, message, cwd = self.calls()[0]
        self.assertEqual((message, cwd), (task, str(self.work)))
        self.assertNotIn(task, args)
        self.assertIn(THREAD, self.calls()[1][0])
        self.assertEqual(self.records.stat().st_mode & 0o777, 0o700)
        path = self.records / "a.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("secret", path.read_text())

    def test_default_invocations_and_legacy_fingerprints_are_unchanged(self):
        for key, parent in (("first", None), ("next", "first")):
            message = "original Ω " + key
            task = (key, message, *(["--resume", parent] if parent else []))
            answer = self.cli(*task)
            resume = ["resume", THREAD] if parent else []
            self.assertEqual(self.calls()[-1][0], BASE + resume + ["-"])
            self.assertNotIn("requested_model", answer)
            self.assertNotIn("requested_effort", answer)
            identity = json.dumps([str(self.work), parent]).encode()
            legacy = hashlib.sha256(identity + message.encode()).hexdigest()
            record = json.loads((self.records / (key + ".json")).read_bytes())
            self.assertEqual(record, dict(answer, fingerprint=legacy))
            self.assertEqual(self.cli(*task), answer)
            for extra in (("--model", MODEL), ("--effort", "high")):
                self.assertIn("different task", self.cli(*task, *extra, rc=1)["error"])
        self.assertEqual(len(self.calls()), 2)

    def test_requested_choices_on_fresh_turn_resume_and_replay(self):
        first = self.cli("seed", "read Ω", "--effort", "xhigh", "--model", MODEL)
        self.assertEqual(self.calls()[0][:2], [BASE + ["--model", MODEL, "-c",
                         'model_reasoning_effort="xhigh"', "-"], "read Ω"])
        self.assertEqual((first["requested_model"], first["requested_effort"]), (MODEL, "xhigh"))
        self.assertNotIn("model", first)
        self.assertNotIn("effort", first)
        self.assertEqual(self.cli("seed"), first)
        self.assertEqual(self.cli("seed", "read Ω", "--model=" + MODEL, "--effort=xhigh"), first)
        task = ("follow", "more", "--resume", "seed")
        next_turn = self.cli(*task, "--model", "other", "--effort", "high")
        self.assertEqual(self.calls()[-1][0], BASE + ["--model", "other", "-c",
                         'model_reasoning_effort="high"', "resume", THREAD, "-"])
        self.assertEqual(next_turn["thread_id"], first["thread_id"])
        self.assertEqual(self.cli(*task, "--effort", "high", "--model", "other"), next_turn)
        for options in ((), ("--model", "other"), ("--effort", "high"),
                        ("--model", MODEL, "--effort", "high"), ("--model", "other", "--effort", "low")):
            self.assertIn("different task", self.cli(*task, *options, rc=1)["error"])
        stale = self.cli("stale", "again", "--resume", "seed", "--effort", "high", rc=1)
        self.assertIn("latest", stale["error"])
        self.assertEqual(len(self.calls()), 2)
        # The prior request's flags are never copied into an omitted follow-up.
        last = self.cli("last", "finish", "--resume", "follow")
        self.assertNotIn("requested_model", last)
        self.assertNotIn("requested_effort", last)
        self.assertEqual(self.calls()[-1][0], BASE + ["resume", THREAD, "-"])

    def test_independent_overrides_and_failed_recovery(self):
        model_only = self.cli("single", "work", "--model", MODEL)
        self.assertEqual(self.calls()[0][0], BASE + ["--model", MODEL, "-"])
        self.assertEqual(model_only["requested_model"], MODEL)
        self.assertNotIn("requested_effort", model_only)
        task = ("fail", "work", "--resume", "single", "--effort", "max")
        failed = self.cli(*task, mode="nonzero", rc=1)
        self.assertEqual(self.calls()[1][0], BASE + ["-c", 'model_reasoning_effort="max"',
                                                    "resume", THREAD, "-"])
        self.assertEqual(failed["requested_effort"], "max")
        self.assertNotIn("requested_model", failed)
        self.assertEqual(self.cli("fail", rc=1), failed)
        self.assertEqual(self.cli(*task, rc=1), failed)
        self.assertEqual(len(self.calls()), 2)

    def test_invalid_choices_rejected_before_launch(self):
        for bad in ("--model=", "--model=--help", "--model=two words", "--model=m\n", "--model=m=1",
                    "--effort=", "--effort=HIGH", "--effort=high\nother=true", "--effort=unknown"):
            with self.subTest(bad=bad):
                p = subprocess.run(self.cmd("bad", "message", bad), env=self.env, capture_output=True)
                self.assertEqual(p.returncode, 2)
        self.assertFalse(self.records.exists())
        self.assertFalse(self.calls())

    def test_model_notices_before_turn_are_narrowly_recognized(self):
        def notice(message, **fields):
            item = {"id": "item_0", "type": "error", "message": message, **fields}
            return {"type": "item.completed", "item": item}

        metadata = ("Model metadata for `alpha` not found. Defaulting to fallback metadata; "
                    "this can degrade performance and cause issues.")
        switch = ("This session was recorded with model `alpha` but is resuming with `beta`. "
                  "Consider switching back to `alpha` as it may affect Codex performance.")
        for i, row in enumerate((notice("unexpected"), notice(switch), notice(metadata, id=""),
                                 notice(metadata, type="agent_message", text="too soon"),
                                 notice(metadata, thread_id="different"), notice(metadata + " extra"),
                                 notice(metadata.replace("alpha", "other")), {"type": "error"})):
            self.env["BEFORE_TURN"] = json.dumps([row])
            self.assertNotIn("reply", self.cli("bad" + str(i), "test", "--model", "alpha", rc=1))
        self.env["BEFORE_TURN"] = json.dumps([notice(metadata), notice(metadata.replace("alpha", "beta"))])
        self.assertNotIn("reply", self.cli("contradiction", "test", rc=1))
        self.env["AFTER_ANSWER"] = json.dumps([notice(metadata)])
        self.env.pop("BEFORE_TURN")
        self.assertNotIn("reply", self.cli("late", "test", rc=1))
        self.env.pop("AFTER_ANSWER")
        self.env["BEFORE_TURN"] = json.dumps([notice(metadata)])
        self.assertTrue(self.cli("seed", "test", "--model", "alpha")["ok"])
        self.env["BEFORE_TURN"] = json.dumps([notice(switch), notice(metadata.replace("alpha", "beta"),
                                                                 id="item_1")])
        changed = self.cli("changed", "next", "--model", "beta", "--resume", "seed")
        self.assertEqual(changed["requested_model"], "beta")
        self.env["BEFORE_TURN"] = json.dumps([notice(switch)])
        mismatch = self.cli("mismatch", "next", "--model", "gamma", "--resume", "changed", rc=1)
        self.assertNotIn("reply", mismatch)

    def test_short_mcp_input_leaves_request_unused(self):
        message = "prefix Ω and the rest".encode("utf-8")
        command = self.cmd("retry", "")[:-2] + ["--stdin", "--stdin-bytes", str(len(message))]
        for payload in (message[:9], message):
            p = subprocess.run(command, env=self.env, input=payload, cwd=self.work,
                               capture_output=True, timeout=10)
            if payload != message:
                self.assertNotEqual(p.returncode, 0)
                self.assertEqual(json.loads(p.stdout)["error"], "incomplete task input")
                self.assertFalse((self.records / "retry.json").exists())
                self.assertFalse(self.calls())
            else:
                self.assertEqual(p.returncode, 0)
                self.assertEqual(self.calls()[0][1], message.decode("utf-8"))

    def test_failed_or_ambiguous_is_never_an_answer(self):
        for mode in ("partial", "commentary", "nonzero", "failed", "duplicate-thread",
                     "ambiguous", "mixed", "foreign", "invalid", "foreign-item", "progress",
                     "mixed-turn", "mixed-item", "mixed-end", "late-mismatch", "malformed-turn",
                     "null-first", "foreign-final", "unfinished"):
            with self.subTest(mode=mode):
                failed = self.cli(mode, "check", mode=mode, rc=1)
                self.assertEqual(failed["status"], "failed")
                self.assertNotIn("reply", failed)
                self.assertNotIn("provider-private", str(failed))
                self.assertEqual(self.cli(mode, rc=1), failed)

    def test_consistent_or_absent_turn_ids(self):
        for mode in ("exact-turn", "legacy", "item-only"):
            with self.subTest(mode=mode):
                thread = self.env["FAKE_THREAD_ID"] = str(uuid.uuid4())
                result = self.cli(mode, "check", mode=mode)
                self.assertEqual((result["thread_id"], result["reply"]), (thread, "ok ✓"))
                self.assertEqual(self.cli(mode), result)

    def test_no_silent_fallback(self):
        self.cli("seed", "task")
        self.assertIn("different thread", self.cli("mismatch", "next", "--resume", "seed",
                                                   mode="wrong", rc=1)["error"])
        self.assertIn("completed", self.cli("retry", "next", "--resume", "mismatch", rc=1)["error"])
        self.assertIn("unknown", self.cli("x", "next", "--resume", "missing", rc=1)["error"])
        self.cli("y", "next", "--dir", str(self.root), "--resume", "seed", rc=1)
        self.assertIn("uncertain", self.cli("z", "next", "--resume", "seed", rc=1)["error"])
        self.assertEqual(len(self.calls()), 2)

    def test_external_turn_and_missing_or_ambiguous_session_block_before_launch(self):
        original = self.cli("seed", "task")
        session = next((self.root / ".codex/sessions").glob("*.jsonl"))
        duplicate = session.with_name("extra-" + THREAD + ".jsonl")
        duplicate.touch()
        self.assertIn("unavailable", self.cli("duplicate", "next", "--resume", "seed", rc=1)["error"])
        duplicate.unlink()
        session.write_text("external terminal appended a turn\n")
        self.assertIn("changed", self.cli("drift", "next", "--resume", "seed", rc=1)["error"])
        transfer = subprocess.run([CLI, "native", "codex", "handoff", "--request-id", "seed"],
                                  cwd=self.work, env=self.env, capture_output=True, timeout=5)
        self.assertEqual(transfer.returncode, 1)
        self.assertIn("changed", json.loads(transfer.stdout)["error"])
        session.unlink()
        self.assertIn("unavailable", self.cli("gone", "next", "--resume", "seed", rc=1)["error"])
        self.assertEqual(self.cli("seed"), original)
        self.assertEqual(len(self.calls()), 1)

    def test_old_record_without_guard_is_readable_only(self):
        original = self.cli("seed", "task")
        (self.records / ("thread." + THREAD + ".head")).unlink()
        self.assertIn("owner", self.cli("stale", "next", "--resume", "seed", rc=1)["error"])
        self.assertEqual(self.cli("seed"), original)
        self.assertEqual(len(self.calls()), 1)

    def test_missing_tools_and_workspace(self):
        self.provider.unlink()
        self.assertIn("unavailable", self.cli("missing", "task", rc=1)["error"])
        self.cli("absent", "task", "--dir", str(self.root / "none"), rc=1)
        self.assertFalse(self.calls())

    def test_invalid_input_and_state(self):
        for key in ("../oops", "--flag", "a" * 65):
            p = subprocess.run(self.cmd(key, "task"), env=self.env, capture_output=True)
            self.assertEqual(p.returncode, 2)
        self.assertFalse(self.records.exists())
        self.records.parent.mkdir()
        self.records.symlink_to(self.work)
        self.cli("bad", "task", rc=1)
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertFalse(self.calls())

    def test_disconnect_duplicate_and_concurrent_resume(self):
        self.cli("seed", "remember")
        task = ("a", "continue", "--resume", "seed", "--effort", "high")
        waiter = subprocess.Popen(self.cmd(*task), env=dict(self.env, MODE="block"),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(200):
                if len(self.calls()) >= 2:
                    break
                time.sleep(.02)
            self.assertEqual(len(self.calls()), 2)
            waiter.terminate()  # only the waiter we started, never the provider
            waiter.wait(timeout=5)
            running = self.cli("a")
            self.assertEqual((running["status"], running["requested_effort"]), ("running", "high"))
            self.assertEqual(self.cli(*task)["status"], "running")
            self.assertIn("another run", self.cli("b", "other", "--resume", "seed", rc=1)["error"])
        finally:
            (self.root / "go").touch()
            waiter.wait(timeout=10)
        for _ in range(30):
            if self.cli("a")["status"] == "completed":
                break
            time.sleep(.05)
        self.assertEqual(self.cli("a")["reply"], "ok ✓")
        self.assertEqual(len(self.calls()), 2)

    def test_interrupted_and_invalid_state_never_relaunch(self):
        self.cli("once", "task")
        path = self.records / "once.json"
        record = json.loads(path.read_text())
        for key in ("reply", "thread_id"):
            record.pop(key)
        record.update(ok=False, status="running")
        path.write_text(json.dumps(record))
        self.assertIn("unknown", self.cli("once", rc=1)["error"])
        self.assertEqual(self.cli("once", "task", rc=1)["status"], "failed")
        record.update(ok=True, status="completed")
        path.write_text(json.dumps(record))
        self.assertIn("invalid", self.cli("once", rc=1)["error"])
        self.assertEqual(len(self.calls()), 1)

    def test_malformed_saved_records_cannot_be_replayed_or_resumed(self):
        self.cli("once", "task")
        path = self.records / "once.json"
        valid = json.loads(path.read_text())
        for changes in ({"status": None}, {"ok": 1}, {"ok": False}, {"status": "unknown"}, {"status": []},
                        {"thread_id": "invalid"}, {"thread_id": THREAD.upper()}, {"reply": "  "},
                        {"reply": 3}, {"status": "running", "ok": False},
                        {"status": "failed", "ok": False, "error": "failed"},
                        {"error": "stale"}, {"fingerprint": "x"}, {"dir": "relative"},
                        {"requested_model": None}, {"requested_model": "-bad"}, {"model": "unverified"},
                        {"requested_effort": []}, {"requested_effort": "HIGH"},
                        {"resume": []}, {"thread_id": "not-a-uuid", "reply": ""}):
            with self.subTest(changes=changes):
                record = {**valid, **changes}
                if changes.get("status") is None:
                    del record["status"]
                raw = json.dumps(record)
                path.write_text(raw)
                for args in (("once",), ("once", "task"), ("next", "more", "--resume", "once")):
                    failed = self.cli(*args, rc=1)
                    self.assertEqual(failed["request_id"], args[0])
                    self.assertEqual(failed["status"], "failed")
                    self.assertIs(failed["ok"], False)
                    self.assertIn("invalid", failed["error"])
                    self.assertNotIn("reply", failed)
                    self.assertNotIn("thread_id", failed)
                self.assertEqual(path.read_text(), raw)
                self.assertFalse((self.records / "next.json").exists())
        self.assertEqual(len(self.calls()), 1)

    def test_launcher_timeout_is_terminal(self):
        failed = self.cli("slow", "task", "--timeout", "1", mode="slow", rc=1)
        self.assertIn("timed out", failed["error"])
        self.assertEqual(self.cli("slow", "task", rc=1), failed)
        time.sleep(.8)
        self.assertFalse((self.root / "late").exists())
        self.assertEqual(len(self.calls()), 1)


if __name__ == "__main__":
    unittest.main()
