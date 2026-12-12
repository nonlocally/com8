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


class SessionBusy(RunError):
    """Another process holds the per-session lock."""


REQUEST_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
REQUEST_FIELDS = {"request_id", "status", "ok", "fingerprint", "dir", "resume"}


class Provider:
    """Each client owns its arguments, session identifier and stream validation."""

    metadata = frozenset()
    # Optional caller selections, separate from provider-reported answer fields.
    # Map argument names to validators for their persisted string values.
    request_options = {}

    def configure(self, parser):
        pass

    def options(self, args):
        return []

    def valid_metadata(self, record):
        return True

    def binary(self):
        raise NotImplementedError

    def checkpoint(self, session):
        # No provider exposes an atomic expected-turn operation. Bind to
        # this local scope, and use stronger local evidence when available.
        return hashlib.sha256(os.fsencode(Path.home().resolve())).hexdigest()

    def terminal(self, binary, record):
        raise NotImplementedError

    def invoke(self, binary, workspace, message, args, parent):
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
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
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
    requested = set()
    for option, validate in provider.request_options.items():
        name = "requested_" + option
        if name in record:
            if not isinstance(record[name], str) or not validate(record[name]):
                raise RunError("invalid saved request option")
            requested.add(name)
    status = record.get("status")
    resume = record.get("resume")
    if (not isinstance(status, str) or status not in fields
            or record.keys() != REQUEST_FIELDS | fields[status] | requested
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


@contextlib.contextmanager
def session_lock(root, session):
    head = root / ("thread." + session + ".head")
    with lock(head.with_suffix(".lock")) as acquired:
        if not acquired:
            raise SessionBusy("another run or handoff owns this session")
        yield head


def read_checkpoint(provider, session):
    # Missing files and resolution errors supply no evidence for continuation.
    # Only the metadata probe is optional, never a provider or state write.
    try:
        value = provider.checkpoint(session)
    except (OSError, ValueError, RuntimeError, RunError):
        return None
    return value if isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) else None


def workspace_identity(directory, prior=None):
    """Compare the canonical directory itself. Edits to its contents are fine."""
    path = Path(directory)
    try:
        if path.resolve(strict=True) != path:
            return None
        info = path.lstat()
    except (OSError, RuntimeError, ValueError):
        return None
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        return None
    identity = [info.st_dev, info.st_ino]
    if prior is not None and prior.get("workspace_id") != identity:
        return None
    return identity


def result_head(record, provider, checkpoint, workspace_id):
    head = {"request_id": record["request_id"], provider.session_key: record[provider.session_key],
            "owner": "native" if checkpoint is not None else "uncertain", "checkpoint": checkpoint,
            "result_digest": hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()}
    if workspace_id is not None:
        head["workspace_id"] = workspace_id
    return head


def current(head, record, provider, *, changing):
    # Never infer ownership from a legacy result or from the newest file.
    saved = read_record(head)
    key = saved.get("request_id") if saved else None
    if not isinstance(key, str) or not REQUEST_ID.fullmatch(key):
        raise RunError("missing or invalid session owner")
    latest = load(head.parent / (key + ".json"), key, provider)
    if (not latest or latest["status"] != "completed" or latest["dir"] != record["dir"]
            or latest[provider.session_key] != record[provider.session_key]):
        raise RunError("session owner does not match a completed result")
    checkpoint = saved.get("checkpoint")
    if checkpoint is not None and (not isinstance(checkpoint, str) or not re.fullmatch("[0-9a-f]{64}", checkpoint)):
        raise RunError("invalid session checkpoint")
    # Legacy ownership can be inspected, but never bind it to whichever
    # project happens to occupy the recorded path today.
    workspace_id = saved.get("workspace_id")
    if "workspace_id" in saved and (not isinstance(workspace_id, list) or len(workspace_id) != 2
                                    or any(type(part) is not int for part in workspace_id)
                                    or workspace_id[1] <= 0):
        raise RunError("invalid workspace identity")
    expected = result_head(latest, provider, checkpoint, workspace_id)
    owner = saved.get("owner")
    if checkpoint is not None and owner == "terminal":
        expected["owner"] = owner
    elif checkpoint is not None and owner == "uncertain":
        # This is a reserved predecessor. A completed answer without a
        # checkpoint is also uncertain but has no pending request.
        pending = saved.get("pending_request_id")
        if not isinstance(pending, str) or not REQUEST_ID.fullmatch(pending) or pending == key:
            raise RunError("invalid pending request ID")
        expected.update(owner=owner, pending_request_id=pending)
    if saved != expected:
        raise RunError("unverified session owner, recover the saved answer and start a fresh session")
    if changing:
        if latest != record:
            raise RunError("use the latest completed request for this session")
        if owner != "native":
            raise RunError("session owner is " + owner + ", use owner and result for recovery")
        if not checkpoint or read_checkpoint(provider, record[provider.session_key]) != checkpoint:
            raise RunError("local session changed or unavailable, start a fresh session")
    return saved


def ownership(root, key, provider, transfer):
    record = result(root, key, provider)
    if record["status"] != "completed":
        raise RunError("ownership requires a completed request")
    session = record[provider.session_key]
    with session_lock(root, session) as head:
        saved = current(head, record, provider, changing=transfer)
        receipt = dict(request_id=key, ok=True, status="ownership", owner=saved["owner"],
                       head_request_id=saved["request_id"], dir=record["dir"],
                       workspace_bound="workspace_id" in saved)
        receipt[provider.session_key] = session
        if "pending_request_id" in saved:
            receipt["pending_request_id"] = saved["pending_request_id"]
        if transfer:
            binary = provider.binary()
            if not binary or workspace_identity(record["dir"], saved) is None:
                raise RunError("provider unavailable or workspace changed, missing or unbound")
            # Only the winning transfer receives the launch arguments. A
            # disconnected caller can inspect ownership, never grant it twice.
            receipt.update(status="transferred", owner="terminal",
                           terminal_argv=provider.terminal(binary, record))
            save(head, dict(saved, owner="terminal"))
        else:
            # Observation only. A later resume or transfer must check the binding again.
            receipt["workspace_current"] = (receipt["workspace_bound"] and
                                            workspace_identity(record["dir"], saved) is not None)
            # Capability of the executing client, independent of the record's
            # age or whether this particular session can still be resumed.
            receipt["submit_version"] = 1
        return receipt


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


def send_receipt(stream, record):
    # Closing this private pipe releases the submitter. Losing the reader
    # after a reservation must not cancel the turn or change its outcome.
    with contextlib.suppress(OSError):
        with stream:
            stream.write(json.dumps({k: v for k, v in record.items() if k != "fingerprint"}).encode("ascii"))


def submit(command, task, key):
    # The executor keeps no client streams open. It returns exactly one
    # reservation or preflight refusal, independently of its eventual result.
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as pipe:
        with os.fdopen(writer, "wb"):
            subprocess.Popen([*command, "--receipt-fd", str(writer)], stdin=task,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, pass_fds=(writer,))
        raw = pipe.read()
    if not raw:
        raise RunError("runner interrupted, check result before retrying")
    record = json.loads(raw, object_pairs_hook=unique_fields)
    if (not isinstance(record, dict) or record.get("request_id") != key
            or record.get("status") not in ("reserved", "failed")
            or record.get("ok") is not (record["status"] == "reserved")):
        raise RunError("unconfirmed reservation, check result before retrying")
    return record


def run(root, args, message, provider, receipt=None):
    path = root / (args.request_id + ".json")
    try:
        workspace = str(Path(args.dir).resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        raise RunError("workspace unavailable") from None
    # With no options this keeps the exact original Codex fingerprint.
    identity = [workspace, args.resume, *provider.options(args)]
    fingerprint = hashlib.sha256(json.dumps(identity).encode() + message).hexdigest()
    requested = {"requested_" + name: getattr(args, name) for name in provider.request_options
                 if getattr(args, name) is not None}
    with lock(path.with_suffix(".lock")) as acquired:
        prior = load(path, args.request_id, provider)
        if prior:
            if (prior.get("fingerprint") != fingerprint
                    or any(prior.get("requested_" + name) != getattr(args, name)
                           for name in provider.request_options)):
                raise RunError("request ID already belongs to a different task")
            if receipt is not None:
                # A running record can be visible before its predecessor is
                # reserved. Only the original writer can confirm both writes.
                raise RunError("request ID already exists, check result")
            return interrupted(path, prior) if acquired else prior
        if not acquired:
            raise RunError("request is being initialized")
        parent = None
        if args.resume:
            parent = result(root, args.resume, provider)
            if parent["status"] != "completed" or parent.get("dir") != workspace:
                raise RunError("resume requires a completed request in the same directory")
        record = dict(request_id=args.request_id, fingerprint=fingerprint, dir=workspace,
                      resume=args.resume, status="running", ok=False, **requested)
        with contextlib.ExitStack() as stack:
            try:
                binary = provider.binary()
                if not binary:
                    raise RunError(provider.key + " is unavailable on PATH")
                prior_head = None
                if parent:
                    try:
                        head = stack.enter_context(session_lock(root, parent[provider.session_key]))
                    except SessionBusy as exc:
                        # The previous answer may already be readable while
                        # its runner still holds the lock. No turn has been
                        # reserved here, so leave this follow-up ID reusable.
                        return dict(record, status="failed", error_code="resume_busy", error=str(exc))
                    prior_head = current(head, parent, provider, changing=True)
                workspace_id = workspace_identity(workspace, prior_head)
                if workspace_id is None:
                    # Only a bound resume can retry after restoring the original.
                    # This refusal precedes both reservation and provider launch.
                    refusal = dict(record, status="failed", error="workspace changed, missing or unbound")
                    if prior_head and "workspace_id" in prior_head:
                        refusal["error_code"] = "workspace_changed"
                    return refusal
                save(path, record)
                if parent:
                    # A provider may advance even if its response is lost.
                    # Only a verified successor can remove this reservation.
                    save(head, dict(prior_head, owner="uncertain", pending_request_id=args.request_id))
                if receipt is not None:
                    # Both adapters accept these selections. Antigravity
                    # keeps its original saved schema and reports the
                    # provider's own model only on a completed result.
                    choices = {"requested_" + k: getattr(args, k) for k in ("model", "effort")
                               if getattr(args, k) is not None}
                    send_receipt(receipt, dict(record, status="reserved", ok=True, **choices))
                response = provider.invoke(binary, workspace, message, args, parent)
                session = response[provider.session_key]
                if not parent:
                    head = stack.enter_context(session_lock(root, session))
                    if read_record(head) is not None:
                        raise RunError(provider.title + " reused a known session")
                elif session != parent[provider.session_key]:
                    raise RunError("provider returned another session")
                record = dict(record, status="completed", ok=True, **response)
            except subprocess.TimeoutExpired:
                record.update(status="failed", error=provider.title + " timed out; outcome unknown")
            except RunError as exc:
                record.update(status="failed", error=str(exc))
            except (OSError, ValueError, RecursionError):
                record.update(status="failed", error="cannot execute " + provider.title + " or read its event stream")
            # Publish the answer first, still under the session lock. If the
            # runner disappears between writes, the answer is recoverable and
            # the previous reservation continues to block another invocation.
            save(path, record)
            if record["status"] == "completed":
                # Metadata can disappear after a verified response. Preserve
                # the answer while denying both resume and transfer.
                checkpoint = read_checkpoint(provider, session)
                if workspace_identity(workspace) != workspace_id:
                    # Never pin the replacement, even if a verified provider
                    # answer arrived while the original directory was moving.
                    checkpoint = None
                save(head, result_head(record, provider, checkpoint, workspace_id))
        return record


def main(provider):
    parser = argparse.ArgumentParser(prog="communicate " + provider.key, allow_abbrev=False)
    # Python 3.9 can consume an optional positional alongside the action before
    # seeing the options and the literal message after --. Parse the action first.
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("run", "submit", "result", "owner", "handoff", "_execute"):
        command = actions.add_parser(action, allow_abbrev=False)
        command.add_argument("--request-id", required=True, type=request_id)
        if action in ("result", "owner", "handoff"):
            continue
        command.add_argument("--dir", required=True)
        command.add_argument("--resume", type=request_id)
        command.add_argument("--timeout", default=120, type=int)
        provider.configure(command)
        command.add_argument("--stdin", action="store_true")
        command.add_argument("--stdin-bytes", type=int, help=argparse.SUPPRESS)
        if action == "_execute":
            command.add_argument("--receipt-fd", type=int, help=argparse.SUPPRESS)
        command.add_argument("message", nargs="?")
    args = parser.parse_args()
    receipt = None
    try:
        if args.action == "_execute" and args.receipt_fd is not None:
            receipt = os.fdopen(args.receipt_fd, "wb")
        if args.action == "result":
            record = result(directory(provider), args.request_id, provider)
        elif args.action in ("owner", "handoff"):
            record = ownership(directory(provider), args.request_id, provider, args.action == "handoff")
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
            if args.action in ("run", "submit"):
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
                    if args.action == "submit":
                        record = submit(cmd, task, args.request_id)
                    else:
                        worker = subprocess.run(cmd, stdin=task, stdout=subprocess.PIPE,
                                                stderr=subprocess.DEVNULL, start_new_session=True)
                        if not worker.stdout:
                            raise RunError("runner interrupted; check result before retrying")
                        sys.stdout.buffer.write(worker.stdout)
                        return worker.returncode
            else:
                record = run(directory(provider), args, message, provider, receipt)
    except (ValueError, OSError, RunError) as exc:
        record = dict(request_id=args.request_id, ok=False, status="failed",
                      error=str(exc) if isinstance(exc, RunError) else "invalid workspace or request state")
    if receipt is not None:
        if not receipt.closed:  # Refusal before any positive reservation.
            send_receipt(receipt, record)
    elif args.action == "submit":
        try:
            with os.fdopen(os.dup(1), "w") as output:
                print(json.dumps(record), file=output)
        except OSError:
            return 1
    else:
        print(json.dumps({k: v for k, v in record.items() if k != "fingerprint"}))
    return 0 if record["status"] in ("reserved", "completed", "running", "ownership", "transferred") else 1
