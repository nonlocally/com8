"""One local Codex turn per request ID, independent of the legacy ask cache."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from codex_path import local_codex
from native_run import Provider, RunError, main, nonempty, process, valid_thread


def completed_turn(stream, expected):
    thread = turn = answer = None
    started = finished = False
    unphased = False
    for line in stream:
        if not line.strip():
            continue
        event = json.loads(line)
        kind = event.get("type") if isinstance(event, dict) else None
        if not isinstance(kind, str) or not kind or finished or kind in ("turn.failed", "error"):
            raise RunError("invalid or failed Codex turn")
        item = event.get("item")
        # Some Codex versions omit turn IDs. The first ID supplied by an
        # event or item pins the turn even when turn.started omitted it.
        for part in (event, item):
            if not isinstance(part, dict):
                continue
            if "turn_id" in part:
                value = part["turn_id"]
                if not nonempty(value) or (turn is not None and value != turn):
                    raise RunError("invalid or conflicting Codex turn ID")
                turn = value
            if "thread_id" in part and not (part is event and kind == "thread.started"):
                if not thread or part["thread_id"] != thread:
                    raise RunError("event belongs to a different thread")
        if unphased and kind.startswith("item."):
            raise RunError("unphased Codex message followed by more work")
        if kind == "thread.started":
            value = event.get("thread_id")
            if thread or not valid_thread(value):
                raise RunError("expected one exact Codex thread UUID")
            if expected and value != expected:
                raise RunError("Codex returned a different thread")
            thread = value
        elif kind == "turn.started":
            if not thread or started:
                raise RunError("expected a single Codex turn")
            started = True
        elif kind == "item.completed":
            if not started or not isinstance(item, dict):
                raise RunError("unexpected Codex item")
            if item.get("type") == "agent_message" and item.get("phase") in (None, "final_answer"):
                if answer is not None or not nonempty(item.get("text")):
                    raise RunError("ambiguous Codex answer")
                answer = item["text"]
                unphased = item.get("phase") is None
        elif kind == "turn.completed":
            finished = True
    if not finished or answer is None:
        raise RunError("no completed Codex answer")
    return thread, answer


def invoke(workspace, message, timeout, expected):
    binary = local_codex()
    if not binary:
        raise RunError("codex is unavailable on PATH")
    cmd = [binary, "exec", "--ignore-user-config", "--sandbox", "read-only",
           "--json", "--skip-git-repo-check"]
    if expected:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        if not any(p.is_file() for p in (home / "sessions").glob("**/*-" + expected + ".jsonl")):
            raise RunError("prior Codex session is unavailable locally")
        cmd += ["resume", expected]
    return process(cmd + ["-"], workspace, message, timeout, "codex exec",
                   lambda events: completed_turn(events, expected))


class Codex(Provider):
    key = "codex"
    title = "Codex"
    session_key = "thread_id"

    def invoke(self, root, workspace, message, args, parent):
        expected = parent["thread_id"] if parent else None
        thread, answer = invoke(workspace, message, args.timeout, expected)
        return dict(thread_id=thread, reply=answer)


if __name__ == "__main__":
    sys.exit(main(Codex()))
