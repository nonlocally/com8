"""Read-only inspection of one opt-in Codex dispatch on the recipient's device.

Experimental Codex CLI 0.177.1 app-server protocol. Only use its existing
per-home Unix socket. Nothing here starts a service, submits a turn, contacts
a broker or returns message content, provider IDs or filesystem paths.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
from http.client import HTTPException, parse_headers
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import stat
import struct
import time
from typing import NamedTuple
import uuid


READS = {"thread/read", "thread/queue/list", "thread/turns/list", "thread/items/list"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def identifier(value):
    require(isinstance(value, str) and value.strip(), "missing ID")
    return value


def frame(parts):
    part, = parts
    require(part["type"] == "text", "expected text only")
    return digest(part["text"].encode())


class Target(NamedTuple):
    submission: str
    digest: str
    client: str | None = None


class Sample(NamedTuple):
    state: str
    flags: tuple
    pending: tuple
    recent: tuple

    def match(self, target):
        """Join the CLI submission ID to a userMessage via queue client ID or exact frame bytes."""
        hits = []
        for index, (key, client, fingerprint) in enumerate(self.pending):
            if key == target.submission or client == target.client or fingerprint == target.digest:
                if key != target.submission or fingerprint != target.digest:
                    return "unknown", None, None
                hits.append(("pending", client, index))
        for _, status, client, fingerprint in self.recent:
            if fingerprint == target.digest or (target.client and client == target.client):
                if fingerprint != target.digest:
                    return "unknown", None, None
                hits.append((status, client, None))
        if len(hits) != 1 or (target.client and hits[0][1] != target.client):
            return "unknown", None, None
        return hits[0]


def sample(read, thread):
    """A bounded local view. Fetch the first item of each recent turn, never the full history."""
    def call(method, **fields):
        return read(method, dict(threadId=thread, **fields))

    meta = call("thread/read", includeTurns=False)["thread"]
    require(meta["id"] == thread, "different thread")
    state = meta["status"]["type"]
    flags = meta["status"]["activeFlags"] if state == "active" else []
    require(state in ("notLoaded", "idle", "active") and isinstance(flags, list) and
            set(flags) <= {"waitingOnApproval", "waitingOnUserInput"}, "unsupported reader status")
    pending, cursor = [], None
    for _ in range(8):  # Bound the response size, giving up on a truncated queue.
        page = call("thread/queue/list", limit=1, cursor=cursor)
        require(isinstance(page["data"], list) and len(page["data"]) <= 1, "unexpected queue page")
        for row in page["data"]:
            pending.append((identifier(row["id"]), identifier(row["clientUserMessageId"]), frame(row["input"])))
        cursor = page.get("nextCursor")
        if cursor is None:
            break
        identifier(cursor)
    else:
        raise ValueError("incomplete queue")
    recent = []
    turns = call("thread/turns/list", limit=4)["data"]
    require(isinstance(turns, list) and 0 < len(turns) <= 4, "unavailable recent history")
    for turn in turns:
        key = identifier(turn["id"])
        status = turn["status"]
        require(status in ("completed", "inProgress", "interrupted", "failed"), "unexpected turn status")
        require(status not in ("completed", "inProgress") or turn.get("error") is None, "turn error")
        row, = call("thread/items/list", turnId=key, limit=1)["data"]
        item = row["item"]
        require(row["turnId"] == key and item["type"] == "userMessage", "unbound turn input")
        recent.append((key, status, item.get("clientId"), frame(item["content"])))
    keys = [x[0] for x in pending] + [x[0] for x in recent]
    clients = [x[1] for x in pending] + [identifier(x[2]) for x in recent if x[2] is not None]
    require(len(set(keys)) == len(keys) and len(set(clients)) == len(clients), "duplicated evidence")
    require(sum(t[1] == "inProgress" for t in recent) == int(state == "active"), "turn changed")
    return Sample(state, tuple(flags), tuple(pending), tuple(recent))


def observe(read, thread):
    """Make no inference from missing, unsupported, inconsistent or changing evidence."""
    try:
        require(str(uuid.UUID(thread)) == thread and uuid.UUID(thread).int, "invalid thread")
        a = sample(read, thread)
        return a if sample(read, thread) == a else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, EOFError):
        return None


# The 0.177.1 proxy passes raw bytes. The app server expects WebSocket frames even over AF_UNIX.
@contextmanager
def reader(path, deadline=None):
    """One private socket, one caller. Only support bounded, unfragmented local responses."""
    now = time.monotonic()
    limit = now + 5 if deadline is None else min(deadline, now + 5)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        def budget():
            left = limit - time.monotonic()
            if left <= 0:
                raise TimeoutError
            sock.settimeout(left)

        buffer = bytearray()

        def fill(size):
            budget()
            chunk = sock.recv(min(65536, size))
            require(chunk, "incomplete response")
            buffer.extend(chunk)

        def take(size):
            while len(buffer) < size:
                fill(size - len(buffer))
            data = bytes(buffer[:size])
            del buffer[:size]
            return data

        budget()
        sock.connect(str(path))
        key = base64.b64encode(os.urandom(16)).decode()
        budget()
        sock.sendall(("GET / HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        accept = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        while b"\r\n\r\n" not in buffer:
            require(len(buffer) < 16384, "oversized handshake")
            fill(16384 - len(buffer))
        header = BytesIO(take(buffer.index(b"\r\n\r\n") + 4))
        require(header.readline(200).startswith(b"HTTP/1.1 101 ") and
                parse_headers(header)["Sec-WebSocket-Accept"] == base64.b64encode(accept).decode(), "handshake")

        def send(payload, opcode=1):
            mask, n = os.urandom(4), len(payload)
            require(n < 65536, "oversized control request")
            header = bytes([128 + opcode, 128 + n]) if n < 126 else struct.pack("!BBH", 128 + opcode, 254, n)
            budget()
            sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

        seq = 0

        def read(method, params):
            nonlocal seq
            require(method in READS or (seq == 0 and method == "initialize"), "read operations only")
            seq += 1
            send(json.dumps(dict(method=method, id=seq, params=params)).encode())
            for _ in range(64):
                head, n = take(2)
                require(head in (129, 137) and n < 128, "unsupported frame")
                if n in (126, 127):
                    n = int.from_bytes(take(2 if n == 126 else 8), "big")
                require(n <= 1048576, "oversized response")
                payload = take(n)
                require(len(payload) == n and (head != 137 or n <= 125), "invalid frame")
                if head == 137:
                    send(payload, 10)
                    continue
                message = json.loads(payload)
                if "method" in message and "id" not in message:
                    continue
                require("method" not in message and type(message["id"]) is int and message["id"] == seq
                        and "error" not in message, "unavailable method or unexpected reply")
                return message["result"]
            raise ValueError("missing response")

        read("initialize", dict(clientInfo=dict(name="reader_check", version="1"),
                                capabilities=dict(experimentalApi=True)))
        send(b'{"method":"initialized","params":{}}')
        yield read


def inspect_reader(path, thread, deadline=None):
    """An absent or replaced local socket gives no information about loaded state."""
    try:
        # The private control path can be a symlink to a shorter Unix socket on macOS.
        entry, endpoint = path.lstat(), path.resolve(strict=True)
        before = endpoint.stat()
        if not endpoint.is_socket() or entry.st_uid != os.getuid() or before.st_uid != os.getuid():
            return None
        with reader(endpoint, deadline) as read:
            result = observe(read, thread)
        if os.path.samestat(entry, path.lstat()) and os.path.samestat(before, path.stat()):
            return result
    except (OSError, ValueError, KeyError, TypeError, EOFError, RuntimeError, HTTPException):
        return None


NONE = dict(dispatch="unknown", reader="unknown", assignment="unknown", match="none",
            observed_turn=None, ahead=None, waiting=None, reply="unchecked")


class Scope(NamedTuple):
    root: Path
    hub: str
    team: str
    recipient: str
    message: str


class Binding(NamedTuple):
    scope: Scope
    thread: str
    socket: Path
    epoch: int
    generation: str
    target: Target
    at: float


def bind(scope, lookup):
    # Do not initialize a Bus connection or start a local broker for a receipt.
    root = scope.root
    registry = root / "registrations.json"
    for path, kind in ((root, stat.S_ISDIR), (registry, stat.S_ISREG)):
        st = path.lstat()
        require(st.st_uid == os.getuid() and kind(st.st_mode) and not st.st_mode & 0o077, "private state")
    records = json.loads(registry.read_bytes())
    record, = (row for row in records.values() if row.get("url") == scope.hub
               and row.get("id") == scope.recipient and not row.get("retired"))
    row = lookup(root, record, scope.message, scope.team)
    require(row and record["kind"] == "codex", "unavailable dispatch")
    path = Path(record["codex_home"]) / "app-server-control/app-server-control.sock"
    return Binding(scope, record["thread"], path, record["epoch"], record["codex_resume_generation"],
                   Target(row["submission"], row["digest"]), row["at"])


class Observation:
    """Optional continuity within this process. Never save the input or client IDs."""

    def __init__(self):
        self.bound = self.client = self.turn = None
        self.terminal = None

    def measure(self, info, sample):
        require(self.bound in (None, info), "registration changed")
        self.bound = info
        result = dict(NONE, dispatch="queued")
        if sample is None:
            return result
        result.update(reader=sample.state, waiting=list(sample.flags))
        target = info.target._replace(client=self.client)
        status, client, ahead = sample.match(target)
        if status == "unknown":
            return result
        if status == "pending":
            if self.turn is not None or self.terminal is not None:
                return result
            self.client = client
            return dict(result, assignment=status, match="submission", ahead=ahead)
        # No queue observation means no link from the submission ID to the
        # userMessage client ID. Identical text alone must never promote it.
        if self.client is None:
            return dict(result, match="content_only", observed_turn=status)
        key, = (item[0] for item in sample.recent if item[2] == self.client)
        if self.turn not in (None, key) or self.terminal not in (None, status):
            return result
        self.turn = key
        if status != "inProgress":
            self.terminal = status
        return dict(result, assignment=status, match="submission_and_client", observed_turn=status)

    def check(self, scope, lookup, inspect=inspect_reader):
        try:
            before = bind(scope, lookup)
            if self.bound is not None and self.bound != before:
                return NONE.copy()
            sample = inspect(before.socket, before.thread)
            after = bind(scope, lookup)
            require(before == after, "changed local route")
            return self.measure(before, sample)
        except (OSError, LookupError, TypeError, ValueError, AttributeError, EOFError, RuntimeError):
            return NONE.copy()


def status(scope, lookup, wait=0):
    """Wait only for a previously observed pending input. Never retry delivery."""
    deadline = time.monotonic() + wait if wait else None
    observer = Observation()

    def inspect(path, thread):
        return inspect_reader(path, thread, deadline)

    while True:
        result = observer.check(scope, lookup, inspect)
        remaining = 0 if deadline is None else deadline - time.monotonic()
        if (remaining <= 0 or result["assignment"] not in ("pending", "inProgress")
                or result["waiting"]):
            return result
        time.sleep(min(remaining, 0.5))
        if time.monotonic() >= deadline:
            return result
