"""One local Codex turn per request ID, independent of the legacy ask cache."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from codex_path import local_codex
from native_run import Provider, RunError, main, nonempty, process, valid_thread


MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]*")
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def model_id(value):
    if not MODEL.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a Codex model ID")
    return value


def model_notice(item):
    # Codex 0.177.1 emits these informational notices as completed error
    # items before turn.started. Never accept a generic error as a notice.
    if (not isinstance(item, dict) or item.get("type") != "error"
            or not nonempty(item.get("id")) or not nonempty(item.get("message"))):
        return None
    message = item["message"]
    match = re.fullmatch(
        rf"Model metadata for `(?P<model>{MODEL.pattern})` not found\. "
        r"Defaulting to fallback metadata; this can degrade performance and cause issues\.", message)
    if not match:
        match = re.fullmatch(
            rf"This session was recorded with model `(?P<old>{MODEL.pattern})` "
            rf"but is resuming with `(?P<model>{MODEL.pattern})`\. "
            r"Consider switching back to `(?P=old)` as it may affect Codex performance\.", message)
    return match.groupdict() if match else None


def completed_turn(stream, expected, requested_model=None):
    thread = turn = answer = None
    selection = {"model": requested_model} if requested_model else {}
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
            notice = model_notice(item)
            if notice:
                if (not thread or started or ("old" in notice and not expected)
                        or any(key in selection and selection[key] != value for key, value in notice.items())):
                    raise RunError("unexpected or conflicting Codex model notice")
                selection.update(notice)
                continue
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


class Codex(Provider):
    key = "codex"
    title = "Codex"
    session_key = "thread_id"
    binary = staticmethod(local_codex)
    request_options = {"model": MODEL.fullmatch, "effort": EFFORTS.__contains__}

    def configure(self, parser):
        parser.add_argument("--model", type=model_id, help="request a Codex model for this turn")
        parser.add_argument("--effort", choices=EFFORTS, help="request a reasoning level supported by the model")

    def options(self, args):
        # Stable order for both the detached worker and the request fingerprint.
        return (["--model", args.model] if args.model else []) + (
            ["--effort", args.effort] if args.effort else [])

    def checkpoint(self, session):
        # An external terminal can append a turn without telling COM8.
        # Compare file identity and metadata without copying the transcript.
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
        paths = list((home / "sessions").glob("**/*-" + session + ".jsonl"))
        if len(paths) != 1 or paths[0].is_symlink() or not paths[0].is_file():
            return None
        info = paths[0].stat()
        stamp = [str(paths[0]), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        return hashlib.sha256(json.dumps(stamp).encode()).hexdigest()

    def terminal(self, binary, record):
        return [binary, "resume", "--no-daemon", "--include-non-interactive",
                "--sandbox", "read-only", "-C", record["dir"], record["thread_id"]]

    def invoke(self, binary, workspace, message, args, parent):
        expected = parent["thread_id"] if parent else None
        cmd = [binary, "exec", "--ignore-user-config", "--sandbox", "read-only",
               "--json", "--skip-git-repo-check"]
        if args.model:
            cmd.extend(["--model", args.model])
        if args.effort:
            cmd.extend(["-c", "model_reasoning_effort=" + json.dumps(args.effort)])
        if expected:
            cmd.extend(["resume", expected])
        thread, answer = process(cmd + ["-"], workspace, message, args.timeout, "codex exec",
                                 lambda events: completed_turn(events, expected, args.model))
        return dict(thread_id=thread, reply=answer)


if __name__ == "__main__":
    sys.exit(main(Codex()))
