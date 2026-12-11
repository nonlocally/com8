"""One local Codex turn per request ID, independent of the legacy ask cache."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import uuid


class RunError(Exception):
    pass


def request_id(value):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", value):
        raise argparse.ArgumentTypeError("expected a 1-64 character request ID (letters, digits, _ or -, alphanumeric first)")
    return value


def directory():
    root = Path(os.environ["COMM_STATE"]).absolute() / "codex-runs"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RunError("codex-runs must be a private directory owned by this user")
    return root


@contextlib.contextmanager
def lock(path):
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def save(path, record):
    # A new reader sees either the full running record or the full result.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(json.dumps(record).encode("ascii"))
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def load(path, key):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RunError("invalid result file")
        record = json.load(f)
    if not isinstance(record, dict) or record.get("request_id") != key:
        raise RunError("request ID mismatch")
    if (record.get("status") not in ("running", "completed", "failed")
            or record.get("ok") is not (record["status"] == "completed")
            or not isinstance(record.get("fingerprint"), str)):
        raise RunError("invalid saved request state")
    if record["ok"]:
        thread = record.get("thread_id")
        if (not isinstance(thread, str) or str(uuid.UUID(thread)) != thread
                or not isinstance(record.get("reply"), str) or not record["reply"].strip()):
            raise RunError("invalid saved result")
    return record


def interrupted(path, record):
    # We acquired the writer lock while its record still says running.
    # The writer disappeared. Never retry an uncertain turn.
    if record["status"] == "running":
        record.update(ok=False, status="failed", error="runner interrupted; outcome unknown")
        save(path, record)
    return record


def result(root, key):
    path = root / (key + ".json")
    record = load(path, key)
    if not record:
        raise RunError("unknown request ID")
    if record["status"] == "running":
        with lock(path.with_suffix(".lock")) as acquired:
            if acquired:
                record = interrupted(path, load(path, key))
    return record


def completed_turn(stream, expected):
    thread = answer = None
    started = finished = False
    for line in stream:
        if not line.strip():
            continue
        event = json.loads(line)
        kind = event.get("type") if isinstance(event, dict) else None
        if not isinstance(kind, str) or not kind or finished or kind in ("turn.failed", "error"):
            raise RunError("invalid or failed Codex turn")
        if "thread_id" in event and kind != "thread.started" and event["thread_id"] != thread:
            raise RunError("event belongs to a different thread")
        if kind == "thread.started":
            value = event.get("thread_id")
            if thread or not isinstance(value, str) or str(uuid.UUID(value)) != value:
                raise RunError("expected one exact Codex thread UUID")
            if expected and value != expected:
                raise RunError("Codex returned a different thread")
            thread = value
        elif kind == "turn.started":
            if not thread or started:
                raise RunError("expected a single Codex turn")
            started = True
        elif kind == "item.completed":
            item = event.get("item")
            if not started or not isinstance(item, dict):
                raise RunError("unexpected Codex item")
            if item.get("thread_id", thread) != thread:
                raise RunError("item belongs to a different thread")
            if item.get("type") == "agent_message" and item.get("phase") in (None, "final_answer"):
                if answer is not None:
                    raise RunError("ambiguous Codex answer")
                answer = item.get("text")
        elif kind == "turn.completed":
            finished = True
    if not finished or not isinstance(answer, str) or not answer.strip():
        raise RunError("no completed Codex answer")
    return thread, answer


def invoke(workspace, message, timeout, expected):
    binary = shutil.which("codex")
    if not binary:
        raise RunError("codex is unavailable on PATH")
    cmd = [os.path.abspath(binary), "exec", "--ignore-user-config", "--sandbox", "read-only",
           "--json", "--skip-git-repo-check"]
    if expected:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        if not any(p.is_file() for p in (home / "sessions").glob("**/*-" + expected + ".jsonl")):
            raise RunError("prior Codex session is unavailable locally")
        cmd += ["resume", expected]
    env = os.environ.copy()
    for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_CODE_MESSAGING_SOCKET", "TMUX", "TMUX_PANE"):
        env.pop(key, None)
    # Do not persist the JSONL transcript or copy provider stderr into a result.
    with tempfile.TemporaryFile() as events:
        with subprocess.Popen(cmd + ["-"], cwd=workspace, stdin=subprocess.PIPE, stdout=events,
                              stderr=subprocess.DEVNULL, env=env, start_new_session=True) as proc:
            try:
                proc.communicate(message, timeout=timeout)
            except subprocess.TimeoutExpired:
                # Some codex executables are launchers. Only this invocation's
                # new process group belongs to us, never an ambient session.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
            if proc.returncode:
                raise RunError("codex exec exited with status %d" % proc.returncode)
        events.seek(0)
        return completed_turn(events, expected)


def run(root, args, message):
    path = root / (args.request_id + ".json")
    workspace = str(Path(args.dir).resolve(strict=True))
    fingerprint = hashlib.sha256(json.dumps([workspace, args.resume]).encode() + message).hexdigest()
    with lock(path.with_suffix(".lock")) as acquired:
        prior = load(path, args.request_id)
        if prior:
            if prior.get("fingerprint") != fingerprint:
                raise RunError("request ID already belongs to a different task")
            return interrupted(path, prior) if acquired else prior
        if not acquired:
            raise RunError("request is being initialized")
        expected = None
        if args.resume:
            parent = result(root, args.resume)
            if parent["status"] != "completed" or parent.get("dir") != workspace:
                raise RunError("resume requires a completed request in the same directory")
            expected = parent["thread_id"]
        record = dict(request_id=args.request_id, fingerprint=fingerprint, dir=workspace,
                      resume=args.resume, status="running", ok=False)
        save(path, record)
        try:
            with contextlib.ExitStack() as stack:
                if expected and not stack.enter_context(lock(root / ("thread." + expected + ".lock"))):
                    raise RunError("another run is resuming this thread")
                thread, answer = invoke(workspace, message, args.timeout, expected)
                record.update(status="completed", ok=True, thread_id=thread, reply=answer)
        except subprocess.TimeoutExpired:
            record.update(status="failed", error="Codex timed out; outcome unknown")
        except RunError as exc:
            record.update(status="failed", error=str(exc))
        except (OSError, ValueError):
            record.update(status="failed", error="cannot execute Codex or read its event stream")
        save(path, record)
        return record


def main():
    parser = argparse.ArgumentParser(prog="communicate codex", allow_abbrev=False)
    parser.add_argument("action", choices=["run", "result", "_execute"])
    parser.add_argument("--request-id", required=True, type=request_id)
    if sys.argv[1:2] != ["result"]:
        parser.add_argument("--dir", required=True)
        parser.add_argument("--resume", type=request_id)
        parser.add_argument("--timeout", default=120, type=int)
        parser.add_argument("--stdin", action="store_true")
        parser.add_argument("message", nargs="?")
    args = parser.parse_args()
    try:
        if args.action == "result":
            record = result(directory(), args.request_id)
        else:
            if not os.path.isabs(args.dir) or not 1 <= args.timeout <= 1800:
                parser.error("expected an absolute directory and timeout in 1..1800 seconds")
            if args.stdin == (args.message is not None):
                parser.error("provide exactly one message with --stdin or -- MESSAGE")
            message = sys.stdin.buffer.read() if args.stdin else args.message.encode("utf-8")
            if not message.decode("utf-8").strip():
                parser.error("empty message")
            if args.action == "run":
                # A disconnect can kill this waiter without losing the bounded worker.
                cmd = [sys.executable, "-I", "-B", __file__, "_execute", "--stdin",
                       "--request-id", args.request_id, "--dir", args.dir, "--timeout", str(args.timeout)]
                if args.resume:
                    cmd.extend(["--resume", args.resume])
                # Stage the complete input before starting. EOF on a disconnected
                # waiter's pipe must never be mistaken for a shorter assignment.
                with tempfile.TemporaryFile() as task:
                    task.write(message)
                    task.seek(0)
                    worker = subprocess.run(cmd, stdin=task, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, start_new_session=True)
                if not worker.stdout:
                    raise RunError("runner interrupted; check result before retrying")
                sys.stdout.buffer.write(worker.stdout)
                return worker.returncode
            record = run(directory(), args, message)
    except (ValueError, OSError, RunError) as exc:
        record = dict(request_id=args.request_id, ok=False, status="failed",
                      error=str(exc) if isinstance(exc, RunError) else "invalid workspace or request state")
    print(json.dumps({k: v for k, v in record.items() if k != "fingerprint"}))
    return 0 if record["status"] in ("completed", "running") else 1


if __name__ == "__main__":
    sys.exit(main())
