"""Durable local request records and subprocess supervision for native providers."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import uuid


class RunError(Exception):
    pass


REQUEST_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
REQUEST_FIELDS = {"request_id", "status", "ok", "fingerprint", "dir", "resume"}


class Provider:
    """Each client owns its arguments, session identifier and stream validation."""

    metadata = frozenset()

    def configure(self, parser):
        pass

    def options(self, args):
        return []

    def valid_metadata(self, record):
        return True

    def invoke(self, root, workspace, message, args, parent):
        raise NotImplementedError


def unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate field")
        fields[key] = value
    return fields


def request_id(value):
    if not REQUEST_ID.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a 1-64 character request ID (letters, digits, _ or -, alphanumeric first)")
    return value


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def valid_thread(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def directory(provider):
    root = Path(os.environ["COMM_STATE"]).absolute() / (provider.key + "-runs")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RunError(provider.key + "-runs must be a private directory owned by this user")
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


def read_record(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RunError("invalid result file")
        try:
            record = json.load(f, object_pairs_hook=unique_fields)
        except (ValueError, RecursionError) as exc:
            raise RunError("invalid saved request state") from exc
    if not isinstance(record, dict):
        raise RunError("invalid saved record")
    return record


def load(path, key, provider):
    record = read_record(path)
    if record is None:
        return None
    if record.get("request_id") != key:
        raise RunError("request ID mismatch")
    # A partial record must not become a result, a resume target or a retry.
    fields = {"running": set(), "failed": {"error"},
              "completed": {provider.session_key, "reply"} | provider.metadata}
    status = record.get("status")
    resume = record.get("resume")
    if (not isinstance(status, str) or status not in fields
            or record.keys() != REQUEST_FIELDS | fields[status]
            or record["ok"] is not (status == "completed")
            or not isinstance(record["fingerprint"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", record["fingerprint"])
            or not isinstance(record["dir"], str) or not os.path.isabs(record["dir"])
            or "\x00" in record["dir"]
            or (resume is not None and (not isinstance(resume, str) or not REQUEST_ID.fullmatch(resume)))):
        raise RunError("invalid saved request state")
    if status == "completed" and (not valid_thread(record[provider.session_key])
                                  or not nonempty(record["reply"]) or not provider.valid_metadata(record)):
        raise RunError("invalid saved result")
    if status == "failed" and not nonempty(record["error"]):
        raise RunError("invalid saved failure")
    return record


def interrupted(path, record):
    # We acquired the writer lock while its record still says running.
    # The writer disappeared. Never retry an uncertain turn.
    if record is None:
        raise RunError("saved request disappeared")
    if record["status"] == "running":
        record.update(ok=False, status="failed", error="runner interrupted; outcome unknown")
        save(path, record)
    return record


def result(root, key, provider):
    path = root / (key + ".json")
    record = load(path, key, provider)
    if not record:
        raise RunError("unknown request ID")
    if record["status"] == "running":
        with lock(path.with_suffix(".lock")) as acquired:
            if acquired:
                record = interrupted(path, load(path, key, provider))
    return record


def process(command, workspace, message, timeout, title, read):
    env = os.environ.copy()
    for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_CODE_MESSAGING_SOCKET", "TMUX", "TMUX_PANE"):
        env.pop(key, None)
    # Do not persist the JSONL transcript or copy provider stderr into a result.
    with tempfile.TemporaryFile() as events:
        with subprocess.Popen(command, cwd=workspace, stdin=subprocess.PIPE, stdout=events,
                              stderr=subprocess.DEVNULL, env=env, start_new_session=True) as proc:
            try:
                proc.communicate(message, timeout=timeout)
            except subprocess.TimeoutExpired:
                # Some provider executables are launchers. Only this invocation's
                # new process group belongs to us, never an ambient session.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
            if proc.returncode:
                raise RunError("%s exited with status %d" % (title, proc.returncode))
        events.seek(0)
        return read(events)


def run(root, args, message, provider):
    path = root / (args.request_id + ".json")
    workspace = str(Path(args.dir).resolve(strict=True))
    # With no options this keeps the exact original Codex fingerprint.
    identity = [workspace, args.resume, *provider.options(args)]
    fingerprint = hashlib.sha256(json.dumps(identity).encode() + message).hexdigest()
    with lock(path.with_suffix(".lock")) as acquired:
        prior = load(path, args.request_id, provider)
        if prior:
            if prior.get("fingerprint") != fingerprint:
                raise RunError("request ID already belongs to a different task")
            return interrupted(path, prior) if acquired else prior
        if not acquired:
            raise RunError("request is being initialized")
        parent = None
        if args.resume:
            parent = result(root, args.resume, provider)
            if parent["status"] != "completed" or parent.get("dir") != workspace:
                raise RunError("resume requires a completed request in the same directory")
        record = dict(request_id=args.request_id, fingerprint=fingerprint, dir=workspace,
                      resume=args.resume, status="running", ok=False)
        save(path, record)
        try:
            with contextlib.ExitStack() as stack:
                expected = parent[provider.session_key] if parent else None
                if expected and not stack.enter_context(lock(root / ("thread." + expected + ".lock"))):
                    raise RunError("another run is resuming this thread")
                response = provider.invoke(root, workspace, message, args, parent)
                record.update(status="completed", ok=True, **response)
        except subprocess.TimeoutExpired:
            record.update(status="failed", error=provider.title + " timed out; outcome unknown")
        except RunError as exc:
            record.update(status="failed", error=str(exc))
        except (OSError, ValueError, RecursionError):
            record.update(status="failed", error="cannot execute " + provider.title + " or read its event stream")
        save(path, record)
        return record


def main(provider):
    parser = argparse.ArgumentParser(prog="communicate " + provider.key, allow_abbrev=False)
    # Python 3.9 can consume an optional positional alongside the action before
    # seeing the options and the literal message after --. Parse the action first.
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("run", "result", "_execute"):
        command = actions.add_parser(action, allow_abbrev=False)
        command.add_argument("--request-id", required=True, type=request_id)
        if action == "result":
            continue
        command.add_argument("--dir", required=True)
        command.add_argument("--resume", type=request_id)
        command.add_argument("--timeout", default=120, type=int)
        provider.configure(command)
        command.add_argument("--stdin", action="store_true")
        command.add_argument("--stdin-bytes", type=int, help=argparse.SUPPRESS)
        command.add_argument("message", nargs="?")
    args = parser.parse_args()
    try:
        if args.action == "result":
            record = result(directory(provider), args.request_id, provider)
        else:
            if not os.path.isabs(args.dir) or not 1 <= args.timeout <= 1800:
                parser.error("expected an absolute directory and timeout in 1..1800 seconds")
            if args.stdin == (args.message is not None):
                parser.error("provide exactly one message with --stdin or -- MESSAGE")
            message = sys.stdin.buffer.read() if args.stdin else args.message.encode("utf-8")
            # The MCP process can disappear mid-write. Never turn an intact
            # UTF-8 prefix into a shorter assignment or reserve its request ID.
            if args.stdin_bytes is not None and (not args.stdin or len(message) != args.stdin_bytes):
                raise RunError("incomplete task input")
            if not message.decode("utf-8").strip():
                parser.error("empty message")
            if args.action == "run":
                # A disconnect can kill this waiter without losing the bounded worker.
                cmd = [sys.executable, "-I", "-B", str(Path(sys.argv[0]).resolve()), "_execute", "--stdin",
                       "--request-id", args.request_id, "--dir", args.dir, "--timeout", str(args.timeout)]
                cmd.extend(provider.options(args))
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
            record = run(directory(provider), args, message, provider)
    except (ValueError, OSError, RunError) as exc:
        record = dict(request_id=args.request_id, ok=False, status="failed",
                      error=str(exc) if isinstance(exc, RunError) else "invalid workspace or request state")
    print(json.dumps({k: v for k, v in record.items() if k != "fingerprint"}))
    return 0 if record["status"] in ("completed", "running") else 1
