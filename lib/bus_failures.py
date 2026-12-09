"""Structured, redacted failure events for the COM8 bus client and broker.

One event is one JSON object per line in a private (0600) file that rotates by size.
The same schema is written by the client (CLI and worker) and by the broker, and is
what `scripts/bus-failure-eval.py` reads.

Redaction is enforced by construction in `redact()`: an event keeps only allow-listed
keys, every string must match a strict pattern for its key (reason codes are lowercase
words with underscores; no dots, slashes, colons or spaces, so no hostname, IP, URL,
token or invitation code can pass), numbers must be finite, and device/agent ids are
replaced by a one-way hash. Anything else is dropped, never escaped. Writing, listing,
uploading and the broker's intake all go through `redact()`.

Logging never raises into its caller: a failure log that breaks the command it is
observing would be worse than no log.
"""
import contextlib
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
import time

SCHEMA = 1
LOG_NAME = "failures.jsonl"
OPEN_NAME = "failures-open.json"
MAX_BYTES = 1 << 20          # rotate at 1 MiB
BACKUPS = 3                  # failures.jsonl.1 .. .3
HASH_PREFIX = "h_"
_HASH_SALT = b"com8-failure-v1:"

_WORD = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_HASHED = re.compile(r"h_[0-9a-f]{16}\Z")
_VERSION = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,4}(?:-[a-z0-9]{1,16})?\Z")

# Closed vocabularies. A string field that is not one of these words is dropped, so an id,
# a name or a message that happens to look like a word can never be logged by mistake.
# Add a word here (and a test) when a new code is introduced.
REASONS = frozenset({
    # bus status (lib/bus.py)
    "credential_missing", "state_dir_new", "credential_unreadable", "credential_corrupt", "no_hub_selected",
    "hub_unreachable", "hub_rejected", "worker_stale", "worker_not_running",
    # client commands, worker and delivery
    "hub_rate_limited", "register_failed", "command_failed", "delivery_failed",
    # broker side
    "auth_rejected", "heartbeat_gap", "heartbeat_refused", "registration_rejected", "delivery_rejected",
    "request_rejected", "internal_error", "other",
})
COMPONENTS = frozenset({
    "status", "worker_heartbeat", "worker_poll", "delivery", "cli",
    "hub_auth", "hub_heartbeat", "hub_register", "hub_delivery", "hub_request",
})
OPS = frozenset({
    # client commands
    "ack", "agents", "connect", "create", "dashboard", "device", "failures", "inbox", "invite", "leave", "list",
    "receipt", "register", "register_service", "rehome", "reply", "retire", "revoke", "revoke_invite", "send",
    "serve", "service_fence_retire", "service_fence_status", "status", "stop", "use", "wait", "worker",
    # broker operations
    "chat_list", "chat_messages", "chat_open", "chat_read", "chat_send", "event_create", "event_get",
    "event_remove", "event_revoke", "heartbeat", "identify", "invite_revoke", "member_add", "member_remove",
    "members", "poll", "poll_device", "redeem", "snapshot", "failure_report", "failure_export",
})
CODES = frozenset({"unauthorized", "forbidden", "not_found", "conflict", "ambiguous", "limit", "too_large",
                   "invalid_request", "internal_error"})
_VOCAB = {"reason": REASONS, "reasons": REASONS, "component": COMPONENTS, "op": OPS, "code": CODES,
          "health": frozenset({"ok", "degraded", "failed"}), "source": frozenset({"client", "hub"}),
          "event": frozenset({"failure", "recovery"})}

# key -> kind. Anything not listed is dropped.
_FIELDS = {
    "schema": "int", "ts": "num", "event": "word", "source": "word", "component": "word",
    "reason": "word", "reasons": "words", "op": "word", "code": "word", "health": "word",
    "attempts": "int", "streak": "int", "duration_s": "num", "since": "num", "recovered_at": "num",
    "http_status": "int", "version": "version", "device": "id", "agent": "id", "count": "int",
}
EVENTS = ("failure", "recovery")


def hash_id(value):
    """A stable one-way handle for a device or agent id, the same on client and broker."""
    if isinstance(value, str) and _HASHED.match(value):
        return value
    digest = hashlib.sha256(_HASH_SALT + str(value).encode("utf-8", "replace")).hexdigest()
    return HASH_PREFIX + digest[:16]


def _clean(kind, value, vocab=None):
    if kind == "word":
        return value if isinstance(value, str) and _WORD.match(value) and value in vocab else None
    if kind == "words":
        if not isinstance(value, (list, tuple)):
            return None
        kept = [v for v in value[:16] if isinstance(v, str) and v in vocab]
        return kept or None
    if kind == "int":
        return value if type(value) is int and -2**53 < value < 2**53 else None
    if kind == "num":
        if type(value) in (int, float) and math.isfinite(value) and abs(value) < 1e12:
            return round(float(value), 3)
        return None
    if kind == "version":
        return value if isinstance(value, str) and _VERSION.match(value) else None
    if kind == "id":
        return hash_id(value) if isinstance(value, str) and value else None
    return None


def redact(event):
    """Return a copy of `event` that keeps only allow-listed, validated fields, or None if it is unusable."""
    if not isinstance(event, dict):
        return None
    out = {}
    for key, kind in _FIELDS.items():
        if key in event:
            value = _clean(kind, event[key], _VOCAB.get(key))
            if value is not None:
                out[key] = value
    if out.get("event") not in EVENTS or "reason" not in out or "component" not in out or "ts" not in out:
        return None
    out["schema"] = SCHEMA
    return out


def reason_for_error(exc, command=None):
    """Map an exception to a reason code shared with `bus status` (lib/bus.py)."""
    status = getattr(exc, "http_status", None)
    text = str(exc).lower()
    if status in (401, 403) or getattr(exc, "code", None) in ("unauthorized",):
        return "hub_rejected"
    if text.startswith("hub unreachable") or "timed out" in text or (isinstance(status, int) and status >= 500):
        return "hub_unreachable"
    if getattr(exc, "code", None) == "limit" or status == 429:
        return "hub_rate_limited"
    if command == "register":
        return "register_failed"
    return "command_failed"


def _version():
    try:
        return (Path(__file__).resolve().parent.parent / "VERSION").read_text().strip()
    except OSError:
        return None


VERSION = _version()


class FailureLog:
    """Append-only JSONL failure log in `root` with episode tracking for streaks and recoveries."""

    _thread_lock = threading.Lock()

    def __init__(self, root, source, max_bytes=MAX_BYTES, backups=BACKUPS, clock=time.time):
        self.root, self.source = Path(root), source
        self.max_bytes, self.backups, self.clock = max_bytes, backups, clock
        self.path = self.root / LOG_NAME

    @contextlib.contextmanager
    def _locked(self):
        with self._thread_lock:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open(self.root / "failures.lock", "a+") as stream:
                os.chmod(stream.name, 0o600)
                fcntl.flock(stream, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(stream, fcntl.LOCK_UN)

    def _rotate(self):
        try:
            if self.path.stat().st_size < self.max_bytes:
                return
        except FileNotFoundError:
            return
        for n in range(self.backups, 0, -1):
            older = self.path.with_name("%s.%d" % (LOG_NAME, n))
            newer = self.path if n == 1 else self.path.with_name("%s.%d" % (LOG_NAME, n - 1))
            if newer.exists():
                os.replace(newer, older)

    def _append(self, event):
        clean = redact(event)
        if clean is None:
            return None
        self._rotate()
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as stream:
            stream.write(json.dumps(clean, sort_keys=True, separators=(",", ":")) + "\n")
        os.chmod(self.path, 0o600)
        return clean

    def _open_state(self):
        try:
            data = json.loads((self.root / OPEN_NAME).read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_open(self, data):
        tmp = self.root / (OPEN_NAME + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream)
        os.replace(tmp, self.root / OPEN_NAME)

    def failure(self, component, reason, dedupe=False, **fields):
        """Record a failure. With dedupe, only the first failure of an episode is written; the streak still counts.

        Returns the written event (or None). Never raises.
        """
        try:
            with self._locked():
                now = self.clock()
                state = self._open_state()
                key = "%s/%s" % (component, reason)
                episode = state.get(key) if isinstance(state.get(key), dict) else None
                if episode is None:
                    episode = {"since": now, "streak": 0}
                episode["streak"] = int(episode.get("streak", 0)) + 1
                state[key] = episode
                self._save_open(state)
                if dedupe and episode["streak"] > 1:
                    return None
                return self._append({"event": "failure", "ts": now, "source": self.source, "component": component,
                                     "reason": reason, "streak": episode["streak"], "since": episode["since"],
                                     "version": VERSION, **fields})
        except Exception:
            return None

    def recovered(self, component, keep=(), **fields):
        """Close every open episode of `component` (except reasons in `keep`), one recovery event each. Never raises."""
        try:
            with self._locked():
                state = self._open_state()
                keys = [k for k in state if k.split("/", 1)[0] == component and k.split("/", 1)[1] not in keep]
                if not keys:
                    return []
                now = self.clock()
                written = []
                for key in keys:
                    episode = state.pop(key)
                    since = episode.get("since", now) if isinstance(episode, dict) else now
                    event = self._append({"event": "recovery", "ts": now, "source": self.source,
                                          "component": component, "reason": key.split("/", 1)[1],
                                          "streak": episode.get("streak") if isinstance(episode, dict) else None,
                                          "since": since, "duration_s": max(0.0, now - since), "recovered_at": now,
                                          "version": VERSION, **fields})
                    if event:
                        written.append(event)
                self._save_open(state)
                return written
        except Exception:
            return []

    def event(self, component, reason, **fields):
        """Append one standalone failure event (no episode tracking), as the broker does. Never raises."""
        try:
            with self._locked():
                return self._append({"event": "failure", "ts": self.clock(), "source": self.source,
                                     "component": component, "reason": reason, "version": VERSION, **fields})
        except Exception:
            return None

    def episode(self, component, reason, since, until, **fields):
        """Append a closed episode: a failure at `since` and its recovery at `until`. Never raises."""
        try:
            with self._locked():
                base = {"source": self.source, "component": component, "reason": reason, "since": since,
                        "version": VERSION, **fields}
                self._append({**base, "event": "failure", "ts": since, "streak": 1})
                return self._append({**base, "event": "recovery", "ts": until, "recovered_at": until,
                                     "duration_s": max(0.0, until - since), "streak": 1})
        except Exception:
            return None

    def ingest(self, events, **override):
        """Append externally supplied events after redaction (and `override`, e.g. a hashed device). Returns the count kept."""
        kept = 0
        try:
            with self._locked():
                for raw in events:
                    if not isinstance(raw, dict):
                        continue
                    clean = redact(raw)
                    if clean is None:
                        continue
                    if self._append({**clean, **override}):
                        kept += 1
        except Exception:
            pass
        return kept

    def prune(self, max_age_s):
        """Drop events older than max_age_s from every file (retention). Never raises."""
        try:
            with self._locked():
                cutoff = self.clock() - max_age_s
                files = [self.path] + [self.path.with_name("%s.%d" % (LOG_NAME, n)) for n in range(1, self.backups + 1)]
                for path in files:
                    try:
                        lines = path.read_text().splitlines()
                    except OSError:
                        continue
                    keep = []
                    for line in lines:
                        try:
                            if json.loads(line).get("ts", 0) >= cutoff:
                                keep.append(line)
                        except (ValueError, AttributeError):
                            continue
                    if len(keep) == len(lines):
                        continue
                    if keep:
                        tmp = path.with_name(path.name + ".tmp")
                        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                        with os.fdopen(fd, "w") as stream:
                            stream.write("\n".join(keep) + "\n")
                        os.replace(tmp, path)
                    else:
                        path.unlink(missing_ok=True)
        except Exception:
            pass

    def events(self, since=None):
        """All events, oldest first, from rotated files and the live file (re-redacted on read)."""
        out = []
        files = [self.path.with_name("%s.%d" % (LOG_NAME, n)) for n in range(self.backups, 0, -1)] + [self.path]
        for path in files:
            try:
                lines = path.read_text().splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    event = redact(json.loads(line))
                except ValueError:
                    continue
                if event and (since is None or event["ts"] >= since):
                    out.append(event)
        return out
