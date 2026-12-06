#!/usr/bin/env python3
"""Black-box conformance suite for the COM8 bus /v1 protocol (docs/BUS-PROTOCOL-V1.md).

    python3 -I scripts/bus-conformance.py --url http://127.0.0.1:PORT --admin-token=TOKEN [--clock-url URL]
        [--gateway-secret=SECRET [--gateway-required-everywhere]] [--chat-reader LOGIN=IDENTITY ...]
        [--scoped-reader LOGIN ...] [--chat-bus BUS] [--ungranted-reader LOGIN] [--users a,b] [--client-lib DIR]
        [--seed-out PATH | --seed-in PATH] [--strict] [--strict-wording]
        [--only T,E,M07] [--skip ...] [--extra FILE ...] [--json PATH] [--list] [--verbose]

Write secrets as --admin-token=VALUE and --gateway-secret=VALUE: a generated token can begin with "-", which
argparse would otherwise read as an option. The operator token can also come from --admin-token-file or
BUS_CONFORMANCE_ADMIN_TOKEN. A run needs it (only --list runs without one).

The suite speaks only HTTP to the server under test (and to its test hooks) and uses only the Python standard
library. Every check creates its own uniquely named buses, users, devices and agents and revokes the devices it
enrolled when it ends. It uses the operator token and leaves buses and principals behind: run it only against a
disposable test instance, never a production server. Only one run at a time may use a given server: two concurrent
runs share its clock and its limits, and disturb each other's checks.

Groups: T transport, E enrolment, R registration and liveness, M messaging and receipts, S service fences,
B browser and chat bridge, X persistence and migration, C client compatibility. A check's spec= names the section
of the specification it pins, and its requirement cites the subsections (section signs). Every /v1 and /_bus/*
response a check receives through ctx.post, ctx.get or ctx.check_response must also meet the global invariants: at
most 2 MiB; a 200 is a JSON object with ok true; any other status, except an empty 503, is {ok:false, error, code} of
at most 64 KiB whose code matches [a-z_]{1,40} and comes with the status the status map gives it.

Statuses: PASS, FAIL, ERROR (the check itself broke), SKIP (a test hook or configuration it needs is absent),
XFAIL/XPASS (a check marked as a known defect of some implementation failed/passed). A check that indexes a response
member the server did not send FAILs. Besides statuses, a run records NOTEs: a refusal text that differs from the
spec's table of refusal texts (a SHOULD), or another SHOULD the server does not follow. NOTEs are printed under their
check and stored in the JSON report; they never make a run RED.
  --strict           known defects count as ordinary checks, and a check that SKIPs at run time although every
                     capability it declares is configured FAILs (a hook or client release that turns out to lack
                     the feature still SKIPs, as not applicable). A claim of conformance uses --strict.
  --strict-wording   a refusal text that differs from the spec's table FAILs instead of being a NOTE.
The JSON report (--json) lists the not-applicable checks under not_applicable, and its claim_complete is false when
the persistence checks (S28, X01-X17) were not applicable and the run verified no migration (--seed-in).
Exit status: 0 green (no FAIL or ERROR), 1 red, 2 for a usage or configuration error: no operator token, an empty
selection, an --extra module that cannot be loaded, an unreadable --admin-token-file or --seed-in, an unwritable
--seed-out or --json, a server whose /health is unreachable, answers 5xx or answers 401 (check --gateway-secret), an
operator snapshot that fails or does not report is_admin true (check --admin-token), and a server that refuses a
fixture's redeem, create or invite with 429 (the server's fixture budget is exhausted; use a fresh server).

Test hooks (never enabled in production):
  --clock-url  GET /now, POST /advance {"seconds": N}, optional POST /restart (the spec's "Conformance test hooks").
               Checks that need time to pass run last, after every check that does not, so an advanced clock
               cannot disturb them, and they advance relative to the deadlines the server reports. Without the
               hook, checks that need the clock or a restart SKIP.

Gateway mode and browser readers:
  --gateway-secret  the gateway credential for the browser and chat-bridge routes; every request carries it, as a
               trusted gateway's would. Group B needs it; without it only B01 runs.
  --gateway-required-everywhere  the server is deployed so that /v1 and GET /health also require the credential
               (the reference broker is); B38 checks that boundary.
  --chat-reader LOGIN=IDENTITY  (repeatable, or BUS_CONFORMANCE_CHAT_READERS=login=identity,...) a reader the
               server grants human chat on the chat bus as that identity. Readers that share an identity share its
               inbox. The chat checks need at least one reader; a few also need readers of two identities, two
               readers of one identity, or a view-scoped reader, and SKIP without them.
  --scoped-reader LOGIN  (repeatable) a reader that receives a view assertion, minted on the server's clock. Without
               the option a login of the form owui.<uuid> is view-scoped, as in the reference.
  --chat-bus BUS  (or BUS_CONFORMANCE_CHAT_BUS) the bus those grants name; default general.
  --ungranted-reader LOGIN  (or BUS_CONFORMANCE_UNGRANTED_READER) a reader the gateway authenticates that has no
               chat grant; default conformance-nochat.
  The reference broker (scripts/bus-test-clock.py --env KEY=VALUE ...) matches the readers of
      --chat-reader owui.4f9a3c1e-0b6d-4e2a-9c7f-1d2e3f4a5b6c=conformance-chat-a
      --chat-reader conformance-web-a=conformance-chat-a
      --chat-reader owui.7c1d2e3f-4a5b-4c6d-8e9f-0a1b2c3d4e5f=conformance-chat-b
  when configured with BUS_GATEWAY_SHARED_SECRET=<the --gateway-secret value>, BUS_OPENWEBUI_READERS=1 and
      BUS_CHAT_READERS={"owui.4f9a3c1e-0b6d-4e2a-9c7f-1d2e3f4a5b6c": {"identity": "conformance-chat-a",
                         "buses": ["general"]},
                        "conformance-web-a": {"identity": "conformance-chat-a", "buses": ["general"]},
                        "owui.7c1d2e3f-4a5b-4c6d-8e9f-0a1b2c3d4e5f": {"identity": "conformance-chat-b",
                         "buses": ["general"]}}

Accounts: --users a,b (or BUS_CONFORMANCE_USERS) names the account handles a server with a configured account roster
accepts for invitations. Fixtures take them in turn; a check that pairs two different accounts SKIPs with one.
Without --users every fixture gets a handle of its own.

Released clients: --client-lib DIR, the lib/ directory of any COM8 release, lets C10-C13 drive that release's own
Python client (bus.py, and bus_service.py when the release has one); they SKIP without it.

Migration (group X):
  --seed-out PATH  X20 records what it creates in a manifest written to PATH (mode 0600): devices, registrations, a
               queued, an answered and a leased message, used and outstanding invitations, an event join and a
               service fence. The manifest holds bearer tokens and invitation secrets, so treat it as a secret.
  --seed-in PATH  X21-X29 verify that the migrated server still honours the manifest. Verification can be
               repeated. Start the migrated server with a clock no earlier than the seeding server's last reading
               (bus-test-clock.py --start), so that server time never runs backwards across the move.
  Neither a seeding nor a verifying run advances the clock: checks that need it SKIP, so nothing ages the manifest.

Fixture budget: one full run creates about 200 principals and 31 buses, which stay counted against the reference
broker's limits; use a fresh instance after a few runs. When a fixture's redeem, create or invite is refused with 429
the run stops with exit status 2.

Extra checks: --extra FILE loads a Python module and calls its register(conformance) with this module, so the module
can add checks with the same API: the check decorator, the Ctx fixtures and request helpers, expect_refused,
expect_ok, expect_one, expect_wording, note, fail, expect, Skip and the rest. The extras API that private modules use
is kept stable: Ctx.now(), ctx.configured_users(), ctx.pick_user(i), ctx._fixture_user() (the same as ctx.user()),
short() and its old name _short(), ctx.check_response() and its old name ctx._invariants(), and
ctx.gateway_headers(reader, view=..., buses=...).
"""

import argparse
import base64
import concurrent.futures
import contextlib
import gzip
import hashlib
import http.client
import importlib.util
import json
import math
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
import uuid
import zlib
from urllib.parse import urlsplit

SUITE_VERSION = "1.0.0"

# Values from docs/BUS-PROTOCOL-V1.md ("Limits" and "Time"). The lease, the liveness window and the retention
# windows are minimums there, and most limits are "at least": the checks treat them so.
MAX_BODY = 128 * 1024
MAX_MESSAGE = 32 * 1024
MAX_PENDING = 256
POLL_LIMIT = 32
LEASE_TTL = 60
LIVE_TTL = 45
DAY = 86400
MESSAGE_TTL = DAY
RECEIPT_RETENTION = 7 * DAY
CHAT_RETENTION = 30 * DAY
CLIENT_TIMEOUT = 12
CLIENT_RESPONSE_CAP = 2 * 1024 * 1024
CLIENT_ERROR_CAP = 64 * 1024
STATUS_FOR_CODE = {"unauthorized": 401, "forbidden": 403, "not_found": 404, "conflict": 409,
                   "ambiguous": 409, "limit": 429, "too_large": 413}
GROUPS = {"T": "transport", "E": "enrolment", "R": "registration", "M": "messaging",
          "S": "service fences", "B": "browser and chat bridge", "X": "persistence and migration",
          "C": "client compatibility"}

# Identifier patterns (anchored, for .match).
AGENT_ID = re.compile(r"a_[0-9a-f]{32}\Z")
MESSAGE_ID = re.compile(r"m_[0-9a-f]{32}\Z")
PRINCIPAL_ID = re.compile(r"p_[0-9a-f]{32}\Z")
CONVERSATION_ID = re.compile(r"c_[0-9a-f]{32}\Z")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}\Z")
# What clients keep as a server identity: printable ASCII, within the 1..128 bound clients enforce.
SERVER_ID = re.compile(r"[\x21-\x7e]{1,128}\Z")
# Released clients surface an error code only when it matches this pattern (the global invariant enforces it).
ERROR_CODE = re.compile(r"[a-z_]{1,40}\Z")

# The refusal texts of the spec's table of refusal texts (section 5.6), anchored by their match kind (exact, prefix or
# suffix). Error texts are for people; a server SHOULD keep these, because deployed service clients recognize those
# refusals by their text. Use them as expect_refused(..., phrase=...) or ctx.err(..., phrase=...): a mismatch is a
# NOTE, or a FAIL under --strict-wording (expect_wording). Other error texts are not checked.
AUTH_REQUIRED = re.compile(r"\Aauthentication required\Z")
MESSAGE_BOUNDS = re.compile(r"\Amessage must contain 1 to 32768 UTF-8 bytes\Z")
RECIPIENT_UNAVAILABLE = re.compile(r"\Aunknown or unavailable recipient\Z")
AGENT_UNAVAILABLE = re.compile(r"\Aunknown or unavailable agent\Z")
AMBIGUOUS = re.compile(r"\Arecipient name is ambiguous\b")
QUEUE_FULL = re.compile(r"\Arecipient queue is full\Z")
RETIRED = re.compile(r"\Aagent is retired\b")
NO_CONVERSATION = re.compile(r"\Aunknown or unavailable conversation\Z")
CONVERSATION_ENDED = re.compile(r"\Aconversation has ended or access changed\Z")
# Where the choice between the two depends on timing or retention; service clients treat both as "over".
CONVERSATION_OVER = re.compile(r"\A(?:unknown or unavailable conversation|conversation has ended or access changed)\Z")
REQUEST_REUSED = re.compile(r"request id was reused with different content\Z")
STALE_EPOCH = re.compile(r"service epoch is stale\Z")
FENCED_EXACT_ID = re.compile(r"\Afenced recipient requires its exact registration id\Z")
NOT_GRANTED = re.compile(r"\Abus membership has not been granted\Z")
# Kept the same way (section 19.3): a client treats this refusal as "not supported".
UNKNOWN_OPERATION = re.compile(r"\Aunknown operation\Z")

RECEIPT_WORDS = frozenset(("accepted", "leased", "delivered", "queued", "failed", "expired", "cancelled", "replied"))
ENVELOPE_KEYS = ("id", "sender", "target", "bus", "message", "created_at", "expires_at", "lease", "reply_to",
                 "conversation_expires_at", "correlation_version", "conversation_id", "in_reply_to")

# Gateway mode: the headers a trusted gateway adds, and its view assertions.
GATEWAY_HEADER = "X-Communicate-Bus-Gateway"
READER_HEADER = "X-Communicate-Bus-Reader"
READER_HASH_HEADER = "X-Communicate-Bus-Reader-Hash"
VIEW_HEADER = "X-Communicate-Bus-View"
VIEW_TTL = 60  # a view assertion is valid for at most 60 s
READER_LOGIN = re.compile(r"[A-Za-z0-9_.@-]{1,128}\Z")

# What each capability a check can need is configured by, for SKIP details.
NEEDS = {"admin": "--admin-token", "clock": "--clock-url", "restart": "--clock-url with /restart",
         "gateway": "--gateway-secret", "gateway-everywhere": "--gateway-required-everywhere",
         "no-gateway": "a run without --gateway-secret", "chat": "--chat-reader", "client": "--client-lib",
         "seed": "--seed-out", "seeded": "--seed-in"}


# --------------------------------------------------------------------------- outcomes and assertions

class CheckFailed(AssertionError):
    """The server under test violated the requirement the check pins."""


class MissingMember(CheckFailed):
    """A check indexed a response member the server under test did not send."""


class Fields(dict):
    """A JSON object from the server under test: indexing a member it did not send fails the check (not ERROR)."""

    def __missing__(self, key):
        raise MissingMember("the response has no %r member: %s" % (key, short(self)))


class Skip(Exception):
    """A test hook or prerequisite the check needs is unavailable."""


class NotApplicable(Skip):
    """A capability the run configured turns out to be absent (a clock hook without /restart, a client release
    without the feature): the check SKIPs even under --strict."""


class FixtureBudgetExhausted(Exception):
    """The server refused a fixture's redeem, create or invite with 429: the run stops with exit status 2."""


class _Run:
    """Run-wide state the module-level helpers read: the running context and the wording mode."""
    ctx = None
    strict_wording = False


def note(message):
    """Record a NOTE for the running check: printed under it and stored in the JSON report; never a failure."""
    ctx = _Run.ctx
    if ctx is not None:
        ctx.notes.append(message)


def should(condition, message):
    """A SHOULD of the spec: when it does not hold, record a NOTE (never a failure)."""
    if not condition:
        note(message)
    return bool(condition)


def selfcheck(condition, message):
    """An assumption of the suite itself; when it does not hold the check is broken (ERROR), not the server."""
    if not condition:
        raise RuntimeError("self-check: " + message)


def fail(message):
    raise CheckFailed(message)


def expect(condition, message):
    if not condition:
        raise CheckFailed(message)


def expect_eq(actual, expected, what):
    if actual != expected:
        raise CheckFailed("%s: expected %s, got %s" % (what, short(expected), short(actual)))


def expect_keys(obj, keys, what):
    if not isinstance(obj, dict):
        raise CheckFailed("%s: expected an object, got %s" % (what, short(obj)))
    missing = [key for key in keys if key not in obj]
    if missing:
        raise CheckFailed("%s: missing %s (has %s)" % (what, ", ".join(missing), ", ".join(sorted(obj))))


def expect_type(value, types, what):
    if isinstance(value, bool) and bool not in (types if isinstance(types, tuple) else (types,)):
        raise CheckFailed("%s: expected %s, got a boolean" % (what, types))
    if not isinstance(value, types):
        raise CheckFailed("%s: expected %s, got %s" % (what, types, short(value)))


def short(value, limit=160):
    """A one-line rendering of value for messages, cut to limit characters."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=True, default=repr)
    return text if len(text) <= limit else text[:limit] + "..."


_short = short  # the name extra modules used before short() was public


def is_number(value):
    """A finite JSON number (booleans are not numbers)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def is_int(value):
    """A JSON integer (booleans are not integers)."""
    return isinstance(value, int) and not isinstance(value, bool)


def status_for(code):
    """The HTTP status the status map gives an error code."""
    return STATUS_FOR_CODE.get(code, 500 if code == "internal_error" else 400)


def _statuses(allowed):
    if isinstance(allowed, range):
        return "%d-%d" % (allowed[0], allowed[-1])
    return " or ".join(str(status) for status in allowed)


def expect_wording(text, phrase, what):
    """A refusal text against its entry in the spec's table of refusal texts (a SHOULD): phrase is a regular
    expression (re.search, anchored as the table's match kind says). A mismatch is a NOTE, or a FAIL under
    --strict-wording. Returns whether it matched."""
    if isinstance(text, str) and re.search(phrase, text) is not None:
        return True
    message = ("%s refusal text %r differs from the spec's refusal text /%s/ (section 5.6, SHOULD)"
               % (what, text, getattr(phrase, "pattern", phrase)))
    if _Run.strict_wording:
        raise CheckFailed(message)
    note(message)
    return False


def expect_refused(resp, code=None, phrase=None, http_status=None, *, what=None):
    """Assert that resp refuses its request and return the JSON body.

    The status must be a 4xx; with code (one code or a tuple of codes) the body's code must be one of them and the
    status the one the status map gives it. http_status (a status, or a collection such as range(400, 600))
    replaces either status rule. phrase is the refusal text's regular expression, checked by expect_wording (a NOTE
    when it differs, a FAIL under --strict-wording). A refusal never reports success.
    """
    what = what or resp.op or resp.path
    codes = (code,) if isinstance(code, str) else tuple(code or ())
    if http_status is not None:
        allowed = (http_status,) if isinstance(http_status, int) else http_status
        expect(resp.status in allowed, "%s must be refused with HTTP %s, got %s"
               % (what, _statuses(allowed), resp.describe()))
    elif codes:
        expect(resp.status >= 400, "%s should fail with %s: %s" % (what, " or ".join(codes), resp.describe()))
    else:
        expect(400 <= resp.status < 500, "%s must be refused with a 4xx status, got %s" % (what, resp.describe()))
    expect(not (isinstance(resp.json, dict) and resp.json.get("ok") is True),
           "%s must not report success: %s" % (what, resp.describe()))
    if codes:
        expect(resp.code in codes, "%s should fail with code %s: %s" % (what, " or ".join(codes), resp.describe()))
        if http_status is None:
            wanted = status_for(resp.code)
            expect(resp.status == wanted, "%s failed with code %s but HTTP %d (the status map requires %d)"
                   % (what, resp.code, resp.status, wanted))
    if phrase is not None:
        expect_wording(resp.json.get("error") if isinstance(resp.json, dict) else None, phrase, what)
    return resp.json


def expect_ok(resp, what=None):
    """Assert that resp succeeded (HTTP 200 with ok: true) and return the JSON body."""
    expect(resp.ok, "%s should succeed: %s" % (what or resp.op or resp.path, resp.describe()))
    return resp.json


def expect_near(actual, expected, tolerance, what):
    """Assert a JSON number within tolerance of expected (a timestamp read back, or one derived from another)."""
    expect(is_number(actual), "%s must be a JSON number of Unix seconds, got %r" % (what, actual))
    expect(abs(actual - expected) <= tolerance, "%s: expected %r (within %s s), got %r"
           % (what, expected, tolerance, actual))


def expect_one(messages, what, mid=None):
    """Assert that a poll returned exactly one message (with id mid, when given) and return it."""
    expect(isinstance(messages, list), "%s: expected a list of messages, got %s" % (what, short(messages)))
    expect(len(messages) == 1, "%s: expected exactly one message, got %d: %s"
           % (what, len(messages), short([m.get("id") if isinstance(m, dict) else m for m in messages])))
    expect(isinstance(messages[0], dict), "%s: a message must be an object, got %s" % (what, short(messages[0])))
    if mid is not None:
        expect_eq(messages[0].get("id"), mid, "%s message id" % what)
    return messages[0]


# --------------------------------------------------------------------------- registry

class Check:
    def __init__(self, cid, title, fn, needs, known_defect, spec):
        self.id, self.title, self.fn = cid, title, fn
        self.group = cid[0]
        self.needs = tuple(needs)
        self.known_defect = known_defect
        self.spec = spec
        self.requirement = " ".join((fn.__doc__ or title).split())


class Registry:
    def __init__(self):
        self.checks = {}

    def check(self, cid, title, *, needs=(), known_defect=None, spec=None):
        if not re.fullmatch(r"[A-Z][0-9]{2,3}[a-z]?", cid):
            raise ValueError("check ids look like T01 or M12: %r" % cid)

        def register(fn):
            if cid in self.checks:
                raise ValueError("duplicate check id %s" % cid)
            self.checks[cid] = Check(cid, title, fn, needs, known_defect, spec)
            return fn
        return register


REGISTRY = Registry()
check = REGISTRY.check


# --------------------------------------------------------------------------- HTTP

class Resp:
    def __init__(self, status, headers, body, path, op=None):
        self.status, self.headers, self.body, self.path = status, headers, body, path
        self.op = op  # the operation of the request, when the suite sent a JSON object
        self.json = None
        if body:
            try:
                # Objects are Fields: indexing a member the server did not send fails the check, never ERRORs it.
                self.json = json.loads(body.decode("utf-8"), object_hook=Fields)
            except (ValueError, UnicodeError, RecursionError):
                self.json = None

    @property
    def ok(self):
        return self.status == 200 and isinstance(self.json, dict) and self.json.get("ok") is True

    @property
    def code(self):
        return self.json.get("code") if isinstance(self.json, dict) else None

    @property
    def media_type(self):
        """The Content-Type media type in lower case, without parameters, or None."""
        value = self.header("Content-Type")
        return value.split(";", 1)[0].strip().lower() if value is not None else None

    def header(self, name):
        """A response header by case-insensitive name, or None."""
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None

    def describe(self):
        return "HTTP %s %s" % (self.status, short(self.json if self.json is not None else self.body))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Released clients never follow redirects; a redirect is a failure, not a hop.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Clock:
    def __init__(self, url):
        self.url = url.rstrip("/")

    def _call(self, method, path, body=None, timeout=CLIENT_TIMEOUT):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method,
                                         headers={"Content-Type": "application/json"} if data else {})
        try:
            with _OPENER.open(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            exc.close()
            raise

    def now(self):
        return float(self._call("GET", "/now")["now"])

    def advance(self, seconds):
        return float(self._call("POST", "/advance", {"seconds": seconds})["now"])

    def advance_to(self, when):
        """Advance the clock so that it reads at least when (a server timestamp); never moves it backwards."""
        return self.advance(max(0.0, when - self.now()))

    def restart(self):
        """POST /restart: the answer, or None when the hook has no /restart (404)."""
        try:
            return self._call("POST", "/restart", {}, timeout=60)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


# --------------------------------------------------------------------------- request bodies

def utf8_text(prefix, unit, size):
    """prefix, then unit repeated, then ASCII padding: a string of exactly size UTF-8 bytes."""
    text = prefix
    while len((text + unit).encode("utf-8")) <= size:
        text += unit
    text += "a" * (size - len(text.encode("utf-8")))
    if len(text.encode("utf-8")) != size:
        raise ValueError("cannot build %d UTF-8 bytes from %r" % (size, prefix))
    return text


def padded_json(fields, size):
    """A JSON object body of exactly size bytes: fields encoded as clients do, padded with JSON whitespace."""
    head = json.dumps(fields).encode("utf-8")[:-1]
    body = head + b" " * (size - len(head) - 1) + b"}"
    if len(body) != size:
        raise ValueError("cannot pad %d bytes of JSON to %d" % (len(head) + 1, size))
    return body


def raw_json(obj):
    """Compact JSON with raw UTF-8 instead of ASCII escapes, as other integrations and the gateway send it."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def python_payload_hash(body):
    """sha256 of Python's canonical JSON (sorted keys, no spaces, ASCII escapes), as clients compute it."""
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


# --------------------------------------------------------------------------- fixtures

class Device:
    def __init__(self, token, enrollment, user, device):
        self.token = token
        self.enrollment = enrollment
        self.principal = enrollment.get("principal")
        self.user = user
        self.device = device
        self.buses = list(enrollment.get("buses") or [])

    def __repr__(self):
        return "Device(%s, user=%s)" % (self.principal, self.user)


class Agent:
    def __init__(self, reg, device, name, bus, session_key, kind):
        self.reg = reg
        self.id = reg.get("id")
        self.device = device
        self.name = name
        self.bus = bus
        self.session_key = session_key
        self.kind = kind

    def __repr__(self):
        return "Agent(%s, %s)" % (self.id, self.name)


class Reader:
    """A gateway-asserted browser reader: its login, its chat identity and a stable credential hash."""

    def __init__(self, login, identity=None, credential="current", scoped=None):
        self.login = login
        self.identity = identity
        self.hash = hashlib.sha256(("bus-conformance-reader:%s:%s" % (login, credential)).encode("utf-8")).hexdigest()
        # A view-scoped reader gets a view assertion: --scoped-reader names them, else the reference's owui. form.
        self.scoped = login.startswith("owui.") if scoped is None else bool(scoped)

    def rotated(self):
        """The same reader with a different credential hash, as after a password change."""
        return Reader(self.login, self.identity, credential="rotated", scoped=self.scoped)

    def __repr__(self):
        return "Reader(%s)" % self.login


def _chat_readers(items, scoped_logins=None):
    """login=identity entries (repeatable or comma-separated) as {identity: [Reader, ...]} in configuration order.
    scoped_logins (a set, or None to infer from the owui. prefix) names the view-scoped readers."""
    groups = {}
    for item in items:
        for entry in item.split(","):
            entry = entry.strip()
            if not entry:
                continue
            login, sep, identity = entry.partition("=")
            if not sep or not READER_LOGIN.match(login) or not NAME_RE.match(identity):
                raise ValueError("chat readers look like LOGIN=IDENTITY (an identity is a lower-case handle), got %r"
                                 % entry)
            scoped = None if scoped_logins is None else login in scoped_logins
            groups.setdefault(identity, []).append(Reader(login, identity, scoped=scoped))
    return groups


class Ctx:
    """Per-run fixture shared by every check. Methods raise CheckFailed on contract violations."""

    def __init__(self, options):
        self.url = options.url.rstrip("/")
        parsed = urlsplit(self.url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("--url must be an http(s) URL")
        self.scheme, self.host = parsed.scheme, parsed.hostname
        self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
        # Host and Origin come from the URL as written: IPv6 brackets kept, no default port added.
        self.netloc = parsed.netloc
        self.base_path = parsed.path.rstrip("/")
        self.admin_token = options.admin_token
        self.clock = Clock(options.clock_url) if options.clock_url else None
        self.restart_supported = True  # until the clock hook answers /restart with 404
        self.gateway_secret = options.gateway_secret
        self.gateway_everywhere = bool(getattr(options, "gateway_required_everywhere", False))
        self.client_lib = options.client_lib
        self.options = options
        self.run_id = secrets.token_hex(3)
        self._counter = 0
        roster = options.users or os.environ.get("BUS_CONFORMANCE_USERS", "")
        self.users = [u.strip() for u in roster.split(",") if u.strip()]
        self._next_user = 0
        scoped = list(getattr(options, "scoped_reader", None) or [])
        for login in scoped:
            if not READER_LOGIN.match(login):
                raise ValueError("--scoped-reader must be a reader login, got %r" % login)
        self.scoped_logins = set(scoped) if scoped else None
        self.chat_groups = _chat_readers(options.chat_reader or [os.environ.get("BUS_CONFORMANCE_CHAT_READERS", "")],
                                         self.scoped_logins)
        self.chat_bus = options.chat_bus or os.environ.get("BUS_CONFORMANCE_CHAT_BUS") or "general"
        if not NAME_RE.match(self.chat_bus):
            raise ValueError("--chat-bus must be a bus name, got %r" % self.chat_bus)
        ungranted = (options.ungranted_reader or os.environ.get("BUS_CONFORMANCE_UNGRANTED_READER")
                     or "conformance-nochat")
        if not READER_LOGIN.match(ungranted):
            raise ValueError("--ungranted-reader must be a reader login, got %r" % ungranted)
        self.ungranted_reader = Reader(ungranted, scoped=self._scoped(ungranted))
        self.check_id = ""   # the running check (some fixtures vary with it)
        self.violations = []
        self.notes = []      # NOTEs of the running check
        self.seed = {}       # written by --seed-out checks
        self.seeded = None   # loaded from --seed-in
        self._enrolled = []  # principals the running check enrolled; revoked when it ends
        self._keep = False

    def _scoped(self, login):
        return None if self.scoped_logins is None else login in self.scoped_logins

    # ---- capabilities
    def has(self, need):
        migrating = bool(self.options.seed_out or self.options.seed_in)
        return {"clock": self.clock is not None and not migrating,
                "restart": self.clock is not None and self.restart_supported,
                "gateway": bool(self.gateway_secret), "no-gateway": not self.gateway_secret,
                "gateway-everywhere": bool(self.gateway_secret) and self.gateway_everywhere,
                "chat": bool(self.chat_groups), "client": bool(self.client_lib), "seed": bool(self.options.seed_out),
                "seeded": self.seeded is not None, "admin": bool(self.admin_token)}.get(need, False)

    def turned_absent(self, need):
        """Whether the run configured this capability but it turned out to be absent (a clock hook that answered
        /restart with 404): a check that needs it is not applicable, which the JSON report records."""
        return need == "restart" and self.clock is not None and not self.restart_supported

    def need_hint(self, need):
        """What configures a capability, for the detail of a SKIP."""
        if need == "clock" and self.clock is not None and self.options.seed_out:
            return "a seeding run (--seed-out) never advances the clock"
        if need == "clock" and self.clock is not None and self.options.seed_in:
            return "a verifying run (--seed-in) never advances the clock"
        if need == "restart" and self.clock is not None and not self.restart_supported:
            return "the clock hook answered /restart with 404"
        return NEEDS.get(need, "an unknown capability")

    # ---- per-check state
    def begin(self, cid):
        self.check_id = cid
        self.violations = []
        self.notes = []
        self._enrolled = []
        self._keep = False

    def track(self, principal):
        """Revoke this principal when the running check ends (for a device enrolled outside ctx.call)."""
        if isinstance(principal, str):
            self._enrolled.append(principal)

    def keep_devices(self):
        """Leave the devices this check enrolled in place when it ends (a migration manifest records them)."""
        self._keep = True

    def release(self):
        """Revoke the devices the running check enrolled. Cleanup only: failures are ignored, nothing is checked."""
        enrolled, self._enrolled = list(dict.fromkeys(self._enrolled)), []
        if self._keep or not self.admin_token:
            return
        for principal in enrolled:
            try:
                self.post({"op": "revoke", "principal": principal}, self.admin_token, check_invariants=False)
            except (OSError, http.client.HTTPException):
                pass

    # ---- names
    def unique(self, prefix="x"):
        self._counter += 1
        value = re.sub(r"[^a-z0-9._-]", "-", ("%s-%s-%d" % (prefix, self.run_id, self._counter)).lower())
        value = value.lstrip("._-") or "x"
        return value[:63]

    def configured_users(self):
        """Account handles the server accepts for invitations (--users), or [] when any valid handle works."""
        return list(self.users)

    def pick_user(self, index):
        """The index-th configured account, or a handle unique to this run and index when none are configured."""
        if self.users:
            return self.users[index % len(self.users)]
        return "user%d-%s" % (index, self.run_id)

    def user(self):
        """An account handle for a new fixture: the next --users account in turn, or a handle of its own."""
        if self.users:
            user = self.users[self._next_user % len(self.users)]
            self._next_user += 1
            return user
        return self.unique("u")

    _fixture_user = user

    def reader(self, login):
        """The configured chat reader with this login, or an ungranted Reader for it."""
        for readers in self.chat_groups.values():
            for reader in readers:
                if reader.login == login:
                    return reader
        if login == self.ungranted_reader.login:
            return self.ungranted_reader
        return Reader(login, scoped=self._scoped(login))

    # ---- time
    def now(self):
        """The server's notion of now when a clock hook is present, else local time."""
        return self.clock.now() if self.clock is not None else time.time()

    def server_now(self, token=None):
        """The server's notion of now: the clock hook when present, else the ts the server reports (an empty
        heartbeat, then a snapshot, with token or the operator token), else local time. Prefer it to local time:
        an earlier run with a clock hook may have left the server's clock ahead of real time."""
        if self.clock is not None:
            try:
                return self.clock.now()
            except (OSError, ValueError, KeyError, http.client.HTTPException):
                pass
        bearer = token or self.admin_token
        if bearer:
            for body in ({"op": "heartbeat", "agents": []}, {"op": "snapshot"}):
                try:
                    resp = self.post(body, bearer, check_invariants=False)
                except (OSError, http.client.HTTPException):
                    continue
                if resp.ok and is_number(resp.json.get("ts")):
                    return float(resp.json["ts"])
        return time.time()

    # ---- gateway mode
    def reader_view(self, holder, buses, /, **overrides):
        """A view assertion for holder, a view-scoped Reader, current on the server's clock, as the gateway mints one;
        overrides (any field, reader and buses included) replace its fields."""
        now = int(self.server_now())
        view = {"v": 1, "reader": holder.login, "reader_hash": holder.hash, "iat": now, "exp": now + VIEW_TTL,
                "buses": list(buses)}
        view.update(overrides)
        return view

    def gateway_headers(self, reader, *, view=None, buses=None):
        """The headers a trusted gateway adds for an authenticated browser reader (a Reader or a login).

        The reader and its credential hash and, for a view-scoped reader, a view assertion: view as given, else a
        current one for buses (default: the chat bus). Every request method adds the gateway credential itself. An
        extra module may replace this method, for example with a gateway that signs statements.
        """
        if not self.gateway_secret:
            raise Skip("needs --gateway-secret")
        if not isinstance(reader, Reader):
            reader = self.reader(reader)
        headers = {READER_HEADER: reader.login, READER_HASH_HEADER: reader.hash}
        if reader.scoped:
            if view is None:
                view = self.reader_view(reader, [self.chat_bus] if buses is None else buses)
            headers[VIEW_HEADER] = json.dumps(view, separators=(",", ":"), sort_keys=True)
        return headers

    # ---- transport
    def _headers(self, token=None, headers=None, content_type="application/json"):
        out = {}
        if content_type is not None:
            out["Content-Type"] = content_type
        if token is not None:
            out["Authorization"] = "Bearer " + token
        if self.gateway_secret:
            out[GATEWAY_HEADER] = self.gateway_secret
        for key, value in (headers or {}).items():
            if value is None:
                out.pop(key, None)
            else:
                out[key] = value
        return out

    def post(self, body, token=None, *, path="/v1", headers=None, content_type="application/json",
             timeout=CLIENT_TIMEOUT, check_invariants=True):
        """POST body (an object sent as JSON, or bytes sent as they are) through urllib, as released clients do.

        Adds Content-Type, Authorization for token, and the gateway credential when one is configured; headers adds
        more, or removes one with the value None. urllib sends its own form type when content_type is None, so a
        body without a Content-Type needs raw(). Redirects are never followed. The response is checked against the
        global invariants unless check_invariants is false.
        """
        data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.url + path, data=data, method="POST",
                                         headers=self._headers(token, headers, content_type))
        op = body.get("op") if isinstance(body, dict) else None
        resp = self._open(request, path, timeout, op)
        if check_invariants:
            self.check_response(resp)
        return resp

    def get(self, path, *, headers=None, timeout=CLIENT_TIMEOUT, check_invariants=True):
        """GET path; a /_bus/* response is checked against the global invariants unless check_invariants is false."""
        request = urllib.request.Request(self.url + path, method="GET",
                                         headers=self._headers(None, headers, None))
        resp = self._open(request, path, timeout)
        if check_invariants and path.startswith("/_bus/"):
            self.check_response(resp)
        return resp

    def _open(self, request, path, timeout, op=None):
        try:
            with _OPENER.open(request, timeout=timeout) as response:
                body = response.read(8 * 1024 * 1024 + 1)
                return Resp(response.status, dict(response.headers.items()), body, path, op)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read(8 * 1024 * 1024 + 1) if exc.fp else b""
                return Resp(exc.code, dict(exc.headers.items()) if exc.headers else {}, body, path, op)
            finally:
                exc.close()

    def _connection(self, timeout):
        connection_class = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        return connection_class(self.host, self.port, timeout=timeout)

    def raw(self, method, path, *, headers=None, body=b"", timeout=CLIENT_TIMEOUT, gateway=True, content_length=True):
        """Send these headers (a dict, or a list of pairs that may repeat a name) and bytes through http.client.

        Besides Host (the URL's own host and port, as written), only two headers are added, each only when the caller
        did not send it: the gateway credential when one is configured (gateway=False sends none), and a
        Content-Length for a non-empty body without a Transfer-Encoding (content_length=False sends none). The
        response is not checked against the global invariants; pass it to check_response() for that.
        """
        items = list(headers.items()) if isinstance(headers, dict) else list(headers or [])
        sent = {key.lower() for key, _ in items}
        if gateway and self.gateway_secret and GATEWAY_HEADER.lower() not in sent:
            items.append((GATEWAY_HEADER, self.gateway_secret))
        if content_length and body and not sent & {"content-length", "transfer-encoding"}:
            items.append(("Content-Length", str(len(body))))
        connection = self._connection(timeout)
        try:
            connection.putrequest(method, self.base_path + path, skip_host=True, skip_accept_encoding=True)
            if "host" not in sent:
                connection.putheader("Host", self.netloc)
            for key, value in items:
                connection.putheader(key, value)
            connection.endheaders(body if body else None)
            response = connection.getresponse()
            return Resp(response.status, dict(response.getheaders()), response.read(8 * 1024 * 1024 + 1), path)
        finally:
            connection.close()

    def post_raced(self, body, token=None, *, path="/v1", headers=None, timeout=CLIENT_TIMEOUT):
        """POST as ctx.post does, for one of several requests that race each other. Returns the Resp, or None when
        the server shed the request: an empty 503, or a connection error while the request was still being sent (it
        cannot have run). An error after the request was sent is raised: the request may have run. Answers are
        checked against the global invariants; an anonymous redeem that enrols is revoked when the check ends."""
        data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
        op = body.get("op") if isinstance(body, dict) else None
        items = [("Host", self.netloc), ("Accept-Encoding", "identity"), ("Content-Length", str(len(data)))]
        items += [(key, value) for key, value in self._headers(token, headers).items() if key.lower() != "host"]
        connection = self._connection(timeout)
        try:
            sent = True
            try:
                connection.putrequest("POST", self.base_path + path, skip_host=True, skip_accept_encoding=True)
                for key, value in items:
                    connection.putheader(key, value)
                connection.endheaders(bytes(data))
            except ConnectionError:
                sent = False  # refused, reset or closed before the request was complete: shed
            try:
                response = connection.getresponse()
                resp = Resp(response.status, dict(response.getheaders()), response.read(8 * 1024 * 1024 + 1), path,
                            op)
            except (OSError, http.client.HTTPException):
                if not sent:
                    return None
                raise
        finally:
            connection.close()
        if resp.status == 503 and not resp.body:
            return None
        self.check_response(resp)
        if op == "redeem" and token is None and resp.ok:
            self.track(resp.json.get("principal"))
        return resp

    def post_oversized(self, body, token=None, *, path="/v1", timeout=CLIENT_TIMEOUT):
        """POST a body the server may refuse before reading it, and return its answer.

        A server may answer 413 and close while the body is still being sent. Its answer is already on the socket,
        so a send error is ignored and the response read anyway, where urllib would report a connection reset. The
        response is checked against the global invariants.
        """
        headers = self._headers(token)
        headers["Content-Length"] = str(len(body))
        connection = self._connection(timeout)
        try:
            connection.putrequest("POST", self.base_path + path, skip_accept_encoding=True)
            for key, value in headers.items():
                connection.putheader(key, value)
            try:
                connection.endheaders(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            try:
                response = connection.getresponse()
                resp = Resp(response.status, dict(response.getheaders()), response.read(8 * 1024 * 1024 + 1), path)
            except (ConnectionResetError, ConnectionAbortedError, http.client.HTTPException) as exc:
                fail("the server dropped the connection instead of answering an oversized body (%s: %s)"
                     % (type(exc).__name__, exc))
        finally:
            connection.close()
        self.check_response(resp)
        return resp

    def check_response(self, resp):
        """Apply the global response invariants to resp (any Resp); a violation fails the running check."""
        if resp.path != "/v1" and not resp.path.startswith("/_bus/"):
            return
        if len(resp.body) > CLIENT_RESPONSE_CAP:
            self.violations.append("%s response of %d bytes exceeds the %d-byte client cap"
                                   % (resp.path, len(resp.body), CLIENT_RESPONSE_CAP))
        if resp.status == 200:
            if not isinstance(resp.json, dict) or not isinstance(resp.json.get("ok"), bool):
                self.violations.append("%s 200 response is not a JSON object with boolean ok: %s"
                                       % (resp.path, short(resp.body)))
            elif resp.json["ok"] is not True:
                self.violations.append("%s answered 200 with ok:false; errors must be non-2xx: %s"
                                       % (resp.path, short(resp.json)))
            return
        if resp.status == 503 and not resp.body:
            return  # overload shedding may carry no body
        if len(resp.body) > CLIENT_ERROR_CAP:
            self.violations.append("%s error body of %d bytes exceeds the %d-byte client cap"
                                   % (resp.path, len(resp.body), CLIENT_ERROR_CAP))
        data = resp.json
        if (not isinstance(data, dict) or data.get("ok") is not False or not isinstance(data.get("error"), str)
                or not isinstance(data.get("code"), str)):
            self.violations.append("%s HTTP %d error is not JSON {ok:false,error,code}: %s"
                                   % (resp.path, resp.status, short(resp.body)))
            return
        if not ERROR_CODE.match(data["code"]):
            self.violations.append("%s error code %r does not match [a-z_]{1,40}, so released clients lose it"
                                   % (resp.path, data["code"]))
        wanted = status_for(data["code"])
        if resp.status != wanted:
            self.violations.append("%s code %r came with HTTP %d; the status map requires %d"
                                   % (resp.path, data["code"], resp.status, wanted))

    _invariants = check_response  # the name extra modules used before check_response() was public

    # ---- RPC helpers
    def call(self, token, op, **fields):
        resp = self.post(dict({"op": op}, **fields), token)
        if op == "redeem" and token is None and resp.ok and isinstance(resp.json.get("principal"), str):
            self._enrolled.append(resp.json["principal"])  # a new device, revoked when the check ends
        return resp

    def ok(self, token, op, **fields):
        resp = self.call(token, op, **fields)
        if not resp.ok:
            _budget_guard(resp, op)
            fail("%s should succeed: %s" % (op, resp.describe()))
        return resp.json

    def err(self, token, op, code, *, http_status=None, phrase=None, **fields):
        """Call op and assert a refusal with code (or one of a tuple of codes) and its mapped HTTP status, or
        http_status; phrase as for expect_refused. Every other keyword is a request field, status included."""
        return expect_refused(self.call(token, op, **fields), code, phrase, http_status, what=op)

    def admin(self, op, **fields):
        if not self.admin_token:
            raise Skip("needs --admin-token")
        return self.ok(self.admin_token, op, **fields)

    # ---- fixtures
    def bus(self, name=None):
        name = name or self.unique("bus")
        self.admin("create", bus=name)
        return name

    def invite(self, bus="general", user=None, ttl=3600):
        return self.admin("invite", bus=bus, user=user or self.user(), ttl=ttl)

    def device(self, bus="general", user=None, device=None, metadata=None):
        """Enrol a new device on bus with a personal invitation; it is revoked when the check ends."""
        user = user or self.user()
        invitation = self.invite(bus, user)
        fields = {"invite": invitation["invite"], "device": device or self.unique("dev")}
        if metadata is not None:
            fields["device_metadata"] = metadata
        enrollment = self.ok(None, "redeem", **fields)
        expect(isinstance(enrollment.get("token"), str) and len(enrollment["token"]) >= 32,
               "redeem must return a bearer token of at least 32 characters: %s" % short(enrollment))
        return Device(enrollment["token"], enrollment, user, fields["device"])

    def grant(self, dev, bus):
        """Admit an enrolled device to another bus: a new invitation redeemed with its own bearer."""
        invitation = self.invite(bus, dev.user)
        result = self.ok(dev.token, "redeem", invite=invitation["invite"], device=dev.device)
        dev.buses = list(result.get("buses") or dev.buses)
        return result

    def agent(self, dev, name=None, bus="general", kind="claude", session_key=None, **extra):
        name = name or self.unique("agent")
        session_key = session_key or self.unique("session")
        reg = self.ok(dev.token, "register", bus=bus, session_key=session_key, name=name, kind=kind, **extra)
        expect(isinstance(reg.get("id"), str) and AGENT_ID.match(reg["id"]),
               "register must return an id like a_<32 hex>: %s" % short(reg))
        return Agent(reg, dev, name, bus, session_key, kind)

    def identify(self, dev, name=None, session_key=None, kind="claude", **extra):
        """An unpublished registration (identify adds no bus membership)."""
        name = name or self.unique("hidden")
        session_key = session_key or self.unique("session")
        reg = self.ok(dev.token, "identify", session_key=session_key, name=name, kind=kind, **extra)
        expect(isinstance(reg.get("id"), str) and AGENT_ID.match(reg["id"]),
               "identify must return an id like a_<32 hex>: %s" % short(reg))
        return Agent(reg, dev, name, None, session_key, kind)

    def send(self, sender, target, message, bus="general", **extra):
        target_id = target.id if isinstance(target, Agent) else target
        return self.ok(sender.device.token, "send", sender=sender.id, bus=bus, target=target_id,
                       message=message, **extra)

    def poll(self, dev, agents, **extra):
        ids = [a.id if isinstance(a, Agent) else a for a in agents]
        result = self.ok(dev.token, "poll_device", agents=ids, **extra)
        expect(isinstance(result.get("messages"), list), "poll_device must return a messages list: %s"
               % short(result))
        return result["messages"]

    def ack(self, agent, msg, status="delivered", detail="", **extra):
        return self.ok(agent.device.token, "ack", agent=agent.id, id=msg["id"], lease=msg["lease"],
                       status=status, detail=detail, **extra)

    def receipt(self, holder, mid):
        """Message mid's receipt as holder (a Device or a bearer token) reads it; its status must be a receipt word."""
        data = self.ok(holder.token if isinstance(holder, Device) else holder, "receipt", id=mid)
        expect(data.get("status") in RECEIPT_WORDS, "receipt status %r is not a receipt word (%s)"
               % (data.get("status"), ", ".join(sorted(RECEIPT_WORDS))))
        return data

    def restart(self):
        """Restart the server through the clock hook (it must answer {"restarted": true}) and wait for /health."""
        if self.clock is None or not self.restart_supported:
            raise NotApplicable("needs --clock-url with /restart")
        answer = self.clock.restart()
        if answer is None:
            self.restart_supported = False
            raise NotApplicable("the clock hook does not support /restart (404)")
        expect(isinstance(answer, dict) and answer.get("restarted") is True,
               'the clock hook\'s /restart must answer {"restarted": true}, got %s' % short(answer))
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                if self.get("/health").status == 200:
                    return
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.1)
        fail("the server did not answer /health within 15 s of a restart")


# Fixture operations whose 429 means the server's fixture budget (principals, buses, invitations) is exhausted.
BUDGET_OPS = ("redeem", "create", "invite")


def _budget_guard(resp, op):
    """A fixture's redeem, create or invite refused with 429 stops the run (exit status 2): it is the server's
    fixture budget, not a requirement the running check pins."""
    if op in BUDGET_OPS and resp.status == 429:
        raise FixtureBudgetExhausted("%s answered %s" % (op, resp.describe()))


def parallel(n, fn):
    """Run fn(i) for i in range(n) on n threads at once; return results or exceptions in order."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=n) as pool:
        futures = [pool.submit(fn, i) for i in range(n)]
        out = []
        for future in futures:
            try:
                out.append(future.result())
            except Exception as exc:  # noqa: BLE001 - reported by the caller
                out.append(exc)
        return out


RACE_ATTEMPTS = 3


def race(what, n, prepare, attempts=RACE_ATTEMPTS, spill=None):
    """Run n concurrent requests and return (state, answered) for the first attempt the server answered at least two
    of. prepare() sets up fresh state and returns (state, send), where send(i) issues request i with ctx.post_raced.
    The server may shed load (an empty 503, or a connection closed before the request was sent): a shed request
    cannot have run, so the requirement under test holds over the answered set. An attempt with fewer than two
    answers is retried with fresh state, up to attempts times (its answers go to the list spill, when given); any
    other error fails the check."""
    answered_counts = []
    for _ in range(attempts):
        state, send = prepare()
        results = parallel(n, send)
        broken = [r for r in results if isinstance(r, BaseException)]
        expect(not broken, "%s: every concurrent request must be answered or shed, but %d raised: %s"
               % (what, len(broken), "; ".join("%s: %s" % (type(r).__name__, r) for r in broken[:2])))
        answered = [r for r in results if r is not None]
        if len(answered) >= 2:
            return state, answered
        if spill is not None:
            spill.extend(answered)
        answered_counts.append(len(answered))
    fail("%s: the server answered only %s of %d concurrent requests in %d attempts (the rest were shed), so the race "
         "was never observed" % (what, "/".join(str(c) for c in answered_counts), n, attempts))


# --------------------------------------------------------------------------- T: transport

UNKNOWN_PRINCIPAL = "p_" + "0" * 32
# Device bearers travel as "Authorization: Bearer <token>": printable ASCII without spaces, 32-512 characters.
TOKEN_RE = re.compile(r"[\x21-\x7e]{32,512}\Z")
MAX_ACTIVE_EVENTS_PER_BUS = 8


def _unknown_token():
    """A well-formed bearer (43 URL-safe characters, like an issued device token) that no server issued."""
    return secrets.token_urlsafe(32)


def _raw_headers(token=None, content_type="application/json", extra=()):
    """Header list for ctx.raw: the caller's Content-Type and bearer, then extra (raw adds the gateway credential
    and, for a body without one, a Content-Length)."""
    headers = []
    if content_type is not None:
        headers.append(("Content-Type", content_type))
    if token is not None:
        headers.append(("Authorization", "Bearer " + token))
    headers.extend(extra)
    return headers


def _ok_resp(ctx, token, op, **fields):
    """Call op and require HTTP 200, a JSON object with ok exactly true, and an application/json body."""
    resp = ctx.call(token, op, **fields)
    if resp.status != 200:
        _budget_guard(resp, op)
    expect(resp.status == 200, "%s must answer HTTP 200, got %s" % (op, resp.describe()))
    expect(isinstance(resp.json, dict) and resp.json.get("ok") is True,
           "%s must answer a JSON object with ok:true, got %s" % (op, resp.describe()))
    expect(resp.media_type == "application/json",
           "%s must answer with Content-Type application/json, got %r" % (op, resp.media_type))
    return resp.json


def _max_message():
    """Exactly MAX_MESSAGE UTF-8 bytes of CJK, emoji, a ZWJ sequence, a combining mark and JSON specials."""
    unit = "\u6f22\u5b57\U0001F600e\u0301\U0001F469\u200d\U0001F4BB\n\t\"\\\u00e9"
    return utf8_text("", unit, MAX_MESSAGE)


def _bus_names(ctx):
    """Every bus the operator can see (an operator snapshot lists all buses)."""
    snap = ctx.admin("snapshot")
    expect(isinstance(snap.get("buses"), list), "snapshot must list buses: %s" % short(snap))
    return {row.get("name") for row in snap["buses"] if isinstance(row, dict)}


def _snapshot_bus_names(ctx, token):
    snap = ctx.ok(token, "snapshot")
    expect(isinstance(snap.get("buses"), list), "snapshot must list buses: %s" % short(snap))
    return [row.get("name") for row in snap["buses"] if isinstance(row, dict)]


def _bus_agent_ids(ctx, token, bus):
    snap = ctx.ok(token, "snapshot")
    for row in snap.get("buses") or []:
        if isinstance(row, dict) and row.get("name") == bus:
            return {agent.get("id") for agent in row.get("agents") or [] if isinstance(agent, dict)}
    return set()


def _event_get(ctx, event_id):
    result = ctx.admin("event_get", event=event_id)
    expect(isinstance(result.get("event"), dict), "event_get must return an event object: %s" % short(result))
    return result["event"]


def _expect_deadline(ctx, value, ttl, before, after, what):
    """value must be Unix seconds equal to the server time of the call plus ttl."""
    expect_type(value, (int, float), what)
    if before is not None:
        expect(before + ttl - 2 <= value <= after + ttl + 2,
               "%s must be the server time plus %s s (expected %.0f..%.0f, got %r)"
               % (what, ttl, before + ttl, after + ttl, value))
    else:
        expect(1.5e9 < value < 1e10, "%s must be Unix seconds, got %r" % (what, value))


def _clock_now(ctx):
    return ctx.clock.now() if ctx.clock else None


def _guest(ctx, invite, label=None):
    """Anonymous redeem of an event code."""
    return ctx.ok(None, "redeem", invite=invite, device=label or ctx.unique("guest"))


def _check_enrollment(result, what):
    expect_keys(result, ("token", "principal", "buses", "server_id"), what)
    expect(isinstance(result["token"], str) and TOKEN_RE.match(result["token"]),
           "%s: token must be 32-512 printable ASCII characters, got %s" % (what, short(result["token"])))
    expect(isinstance(result["principal"], str) and PRINCIPAL_ID.match(result["principal"]),
           "%s: principal must look like p_<32 hex>, got %s" % (what, short(result["principal"])))
    expect(isinstance(result["buses"], list) and all(isinstance(b, str) for b in result["buses"])
           and len(set(result["buses"])) == len(result["buses"]),
           "%s: buses must be a list of distinct bus names, got %s" % (what, short(result["buses"])))
    expect(isinstance(result["server_id"], str) and 1 <= len(result["server_id"]) <= 128,
           "%s: server_id must be a string of 1-128 characters, got %s" % (what, short(result["server_id"])))


@check("T01", "POST /v1 is the only RPC endpoint", needs=("admin",), spec="Framing")
def t01_rpc_path(ctx):
    """The RPC endpoint is exactly POST /v1: it serves a snapshot there, while other paths and GET /v1 MUST NOT serve
    it, answering neither a 2xx nor a redirect; other paths SHOULD answer 404 (§3.1, §3.2, §3.5)."""
    body = {"op": "snapshot"}
    expect_ok(ctx.post(body, ctx.admin_token), "POST /v1 snapshot (the endpoint itself)")
    for path in ("/v1/", "/v2", "/v1/snapshot", "/V1"):
        resp = ctx.post(body, ctx.admin_token, path=path, check_invariants=False)
        expect(not 200 <= resp.status < 400, "POST %s must not serve the RPC or redirect, got %s"
               % (path, resp.describe()))
        should(resp.status == 404, "POST %s SHOULD answer 404, got HTTP %d" % (path, resp.status))
    resp = ctx.get("/v1")
    expect(not 200 <= resp.status < 400, "GET /v1 must not succeed or redirect, got %s" % resp.describe())


@check("T02", "Unknown operations fail with a JSON error and HTTP 400", needs=("admin",), spec="Errors")
def t02_unknown_op(ctx):
    """An authenticated request naming an unknown op MUST fail with HTTP 400 invalid_request and {ok:false, error,
    code}; its text SHOULD be "unknown operation" (§4.1, §5.6, §19.3)."""
    resp = ctx.call(ctx.admin_token, "no_such_operation_" + ctx.run_id)
    expect(resp.status == 400, "unknown op must be HTTP 400, got %s" % resp.describe())
    expect(isinstance(resp.json, dict) and resp.json.get("ok") is False and isinstance(resp.json.get("code"), str),
           "unknown op must return {ok:false,error,code}, got %s" % resp.describe())
    expect_refused(resp, "invalid_request", UNKNOWN_OPERATION, what="an unknown op")


@check("T03", "GET /health answers 200 {ok:true}", spec="Other routes")
def t03_health(ctx):
    """GET /health MUST return 200 with the JSON object {"ok": true} without a bearer credential (in gateway mode the
    request still carries the gateway credential, §14.1) (§3.5)."""
    resp = ctx.get("/health")
    expect(resp.status == 200 and isinstance(resp.json, dict) and resp.json.get("ok") is True,
           "GET /health must be 200 {ok:true}, got %s" % resp.describe())


@check("T04", "Missing or invalid bearer fails with 401 unauthorized", spec="Authentication")
def t04_unauthorized(ctx):
    """An op other than redeem without a valid bearer MUST fail with HTTP 401 and code unauthorized (§4.1)."""
    ctx.err(None, "snapshot", "unauthorized")
    ctx.err("x" * 43, "snapshot", "unauthorized")


@check("T05", "application/json with parameters is accepted", needs=("admin",), spec="Framing")
def t05_json_with_parameters(ctx):
    """A POST /v1 whose Content-Type media type is application/json MUST be accepted with or without parameters
    such as charset (§3.2)."""
    for ctype in ("application/json", "application/json; charset=utf-8", "application/json;charset=UTF-8"):
        resp = ctx.post({"op": "snapshot"}, ctx.admin_token, content_type=ctype)
        expect(resp.ok, "Content-Type %r must be accepted, got %s" % (ctype, resp.describe()))


@check("T06", "Other or missing Content-Type is refused 400 invalid_request", needs=("admin",), spec="Framing")
def t06_other_content_types(ctx):
    """A POST /v1 whose Content-Type is missing or is not application/json MUST be refused with HTTP 400
    invalid_request and MUST NOT be executed (§3.2)."""
    attempted = []
    for ctype in ("text/plain", "text/plain; charset=utf-8", "application/x-www-form-urlencoded",
                  "multipart/form-data; boundary=conformance"):
        bus = ctx.unique("ctype")
        attempted.append(bus)
        resp = ctx.post({"op": "create", "bus": bus}, ctx.admin_token, content_type=ctype)
        expect_refused(resp, "invalid_request", what="Content-Type %r" % ctype)
    # urllib always supplies a Content-Type for a body, so the missing case needs a raw request.
    bus = ctx.unique("ctype")
    attempted.append(bus)
    body = json.dumps({"op": "create", "bus": bus}).encode("utf-8")
    resp = ctx.raw("POST", "/v1", headers=_raw_headers(token=ctx.admin_token, content_type=None),
                   body=body)
    expect(resp.status == 400 and resp.code == "invalid_request",
           "a body without Content-Type must be refused with HTTP 400 invalid_request, got %s"
           % resp.describe())
    names = _bus_names(ctx)
    leaked = [name for name in attempted if name in names]
    expect(not leaked, "refused requests must not be executed, but these buses exist: %s" % leaked)


@check("T07", "Transfer-Encoding requests are refused", needs=("admin",), spec="Framing")
def t07_transfer_encoding(ctx):
    """A POST /v1 that carries a Transfer-Encoding header MUST be refused and MUST NOT be executed, with or
    without a Content-Length (§3.2)."""
    attempted = []
    for with_length in (False, True):
        bus = ctx.unique("chunked")
        attempted.append(bus)
        payload = json.dumps({"op": "create", "bus": bus}).encode("utf-8")
        chunked = b"%x\r\n%s\r\n0\r\n\r\n" % (len(payload), payload)
        extra = [("Transfer-Encoding", "chunked")]
        if with_length:
            extra.append(("Content-Length", str(len(payload))))
        resp = ctx.raw("POST", "/v1", headers=_raw_headers(token=ctx.admin_token, extra=extra),
                       body=chunked)
        expect_refused(resp, http_status=range(400, 600),
                       what="a chunked request%s" % (" with a Content-Length" if with_length else ""))
    names = _bus_names(ctx)
    leaked = [name for name in attempted if name in names]
    expect(not leaked, "chunked requests must not be executed, but these buses exist: %s" % leaked)


@check("T08", "An empty body is refused 413 or 400", needs=("admin",), spec="Framing")
def t08_empty_body(ctx):
    """A POST /v1 with an empty body MUST be refused with HTTP 413 too_large or 400 invalid_request (§3.2)."""
    expect_refused(ctx.post(b"", ctx.admin_token), ("too_large", "invalid_request"), what="an empty body")


@check("T09", "Bodies up to 128 KiB are accepted; a larger one refused is 413 or 400", needs=("admin",),
       spec="Limits")
def t09_body_bounds(ctx):
    """A POST /v1 body of exactly 131072 bytes MUST be accepted; a server MAY accept a larger one, and a body of
    131073 bytes that it refuses MUST be refused with HTTP 413 too_large or 400 invalid_request without being
    executed (§3.2, §15)."""
    exact = padded_json({"op": "snapshot"}, MAX_BODY)
    resp = ctx.post(exact, ctx.admin_token)
    expect(resp.ok, "a valid %d-byte body must be accepted, got %s" % (len(exact), resp.describe()))
    bus = ctx.unique("big")
    over = padded_json({"op": "create", "bus": bus}, MAX_BODY + 1)
    resp = ctx.post_oversized(over, ctx.admin_token)
    if resp.ok:
        return  # this server accepts larger bodies
    expect_refused(resp, ("too_large", "invalid_request"), what="a %d-byte body" % len(over))
    expect(bus not in _bus_names(ctx), "a refused oversized request must not be executed (bus %s exists)" % bus)


@check("T10", "Malformed JSON is refused 400 invalid_request", needs=("admin",), spec="Framing")
def t10_malformed_json(ctx):
    """A POST /v1 whose body is not well-formed JSON MUST be refused with HTTP 400 invalid_request (§3.2)."""
    for body in (b'{"op": "snapshot"', b"{op: snapshot}", b"{'op': 'snapshot'}", b"snapshot", b"{"):
        expect_refused(ctx.post(body, ctx.admin_token), "invalid_request", what="body %r" % body)


@check("T11", "Invalid UTF-8 is refused 400 invalid_request", needs=("admin",), spec="Framing")
def t11_invalid_utf8(ctx):
    """A POST /v1 whose body is not valid UTF-8 MUST be refused with HTTP 400 invalid_request, even when the
    invalid bytes sit in a field the operation ignores (§3.2)."""
    for bad in (b"\xff", b"\xc3\x28", b"\xed\xa0\x80", b"\xc0\xaf", b"\x80"):
        body = b'{"op": "snapshot", "note": "' + bad + b'"}'
        expect_refused(ctx.post(body, ctx.admin_token), "invalid_request", what="body %r" % body)


@check("T12", "Non-object JSON bodies are refused 400 invalid_request", needs=("admin",), spec="Framing")
def t12_non_object(ctx):
    """A POST /v1 whose JSON body is not an object MUST be refused with HTTP 400 invalid_request (§3.2)."""
    for body in (b'[{"op": "snapshot"}]', b'"snapshot"', b"42", b"null", b"true"):
        expect_refused(ctx.post(body, ctx.admin_token), "invalid_request", what="body %r" % body)


@check("T13", "A missing or non-string op is refused 400 invalid_request", needs=("admin",), spec="Framing")
def t13_missing_op(ctx):
    """A POST /v1 whose JSON object has no op or a non-string op MUST be refused with HTTP 400 invalid_request
    (§3.2)."""
    for body in ({}, {"bus": "general"}, {"op": None}, {"op": 1}, {"op": True}, {"op": ["snapshot"]},
                 {"op": {"op": "snapshot"}}):
        expect_refused(ctx.post(body, ctx.admin_token), "invalid_request", what="body %s" % json.dumps(body))


@check("T14", "Only an absent or same-origin Origin is accepted", needs=("admin",), spec="Framing")
def t14_origin(ctx):
    """A POST /v1 MUST be accepted without an Origin header or with Origin equal to the request's own scheme and
    Host, and MUST be refused with HTTP 403 forbidden, unexecuted, for any other Origin including null (§3.2)."""
    parsed = urlsplit(ctx.url)
    same = "%s://%s" % (ctx.scheme, parsed.netloc)
    resp = ctx.post({"op": "snapshot"}, ctx.admin_token)
    expect(resp.ok, "a request without Origin must be accepted, got %s" % resp.describe())
    resp = ctx.post({"op": "snapshot"}, ctx.admin_token, headers={"Origin": same})
    expect(resp.ok, "Origin %s (the request's own origin) must be accepted, got %s" % (same, resp.describe()))
    host = "[%s]" % ctx.host if ":" in ctx.host else ctx.host
    attempted = []
    for origin in ("https://example.com", "null", "%s://%s:%d" % (ctx.scheme, host, ctx.port % 65535 + 1)):
        bus = ctx.unique("origin")
        attempted.append(bus)
        resp = ctx.post({"op": "create", "bus": bus}, ctx.admin_token, headers={"Origin": origin})
        expect_refused(resp, "forbidden", what="Origin %s" % origin)
    names = _bus_names(ctx)
    leaked = [name for name in attempted if name in names]
    expect(not leaked, "cross-origin requests must not be executed, but these buses exist: %s" % leaked)


@check("T15", "Only the 'Bearer' scheme carries a credential", needs=("admin",), spec="Authentication")
def t15_bearer_scheme(ctx):
    """An Authorization header that carries a valid token without the Bearer scheme (the bare token, the Token or
    Basic scheme) or the scheme without a token MUST count as no credential, so an authenticated operation fails
    with HTTP 401 unauthorized, while "Bearer <token>" authenticates (§4.1)."""
    admin = ctx.admin_token
    encoded = base64.b64encode(admin.encode("utf-8")).decode("ascii")
    # Labelled cases: a failure names the case, never the token.
    for label, header in (("the bare token, no scheme", admin), ("the Token scheme", "Token " + admin),
                          ("the Basic scheme", "Basic " + encoded), ("the Bearer scheme without a token", "Bearer")):
        resp = ctx.post({"op": "snapshot"}, None, headers={"Authorization": header})
        expect_refused(resp, "unauthorized", what="Authorization with %s" % label)
    ctx.admin("snapshot")


@check("T16", "Unknown and malformed bearer tokens are refused 401", needs=("admin",), spec="Authentication")
def t16_unknown_tokens(ctx):
    """A bearer token the server did not issue, including any near miss of a valid token, MUST be refused with
    HTTP 401 unauthorized (refusal text "authentication required", §5.6), while the valid token authenticates
    (§4.1)."""
    admin = ctx.admin_token
    variants = {"unknown": _unknown_token(), "short": "short", "overlong": "x" * 600,
                "last character changed": admin[:-1] + ("A" if admin[-1] != "A" else "B"),
                "extended": admin + "x", "truncated": admin[:-1]}
    for label, token in variants.items():
        for op, fields in (("snapshot", {}), ("register", {"bus": "general", "session_key": ctx.unique("s"),
                                                           "name": ctx.unique("n")})):
            expect_refused(ctx.call(token, op, **fields), "unauthorized", AUTH_REQUIRED,
                           what="a %s token on %s" % (label, op))
    ctx.admin("snapshot")  # positive control: the valid token itself is accepted


@check("T17", "Errors use the documented code and HTTP status", needs=("admin",), spec="Errors")
def t17_error_status_map(ctx):
    """Every refused /v1 request MUST answer a non-2xx JSON object {ok:false, error, code} with Content-Type
    application/json and the status its code maps to: unauthorized 401, forbidden 403, not_found 404, conflict
    409, too_large 413, limit 429, invalid_request 400, with every code matching [a-z_]{1,40} (§5.1, §5.2)."""
    dev = ctx.device()
    triggers = [("unauthorized", ctx.call(None, "snapshot")),
                ("forbidden", ctx.call(dev.token, "create", bus=ctx.unique("bus"))),
                ("not_found", ctx.call(ctx.admin_token, "revoke", principal=UNKNOWN_PRINCIPAL)),
                ("invalid_request", ctx.call(ctx.admin_token, "receipt", id=["not", "a", "message id"]))]
    oversized = ctx.post_oversized(padded_json({"op": "snapshot"}, MAX_BODY + 1), ctx.admin_token)
    if not oversized.ok:  # a server MAY accept a larger body (§15); refused, it is 413 too_large or 400
        triggers.append((("too_large", "invalid_request"), oversized))
    bus = ctx.bus()
    event = ctx.admin("event_create", bus=bus, ttl=600, max_uses=1)
    _guest(ctx, event["invite"])
    triggers.append(("limit", ctx.call(None, "redeem", invite=event["invite"], device=ctx.unique("guest"))))
    sender, target = ctx.agent(dev), ctx.agent(dev)
    ctx.send(sender, target, "status map probe")
    envelope = expect_one(ctx.poll(dev, [target]), "the pending message")
    ctx.ack(target, envelope, "delivered")
    triggers.append(("conflict", ctx.call(dev.token, "ack", agent=target.id, id=envelope["id"],
                                          lease=envelope["lease"], status="failed", detail="")))
    for code, resp in triggers:
        label = code if isinstance(code, str) else " or ".join(code)
        body = expect_refused(resp, code, what="the %s trigger" % label)
        expect(isinstance(body, dict) and body.get("ok") is False and isinstance(body.get("error"), str),
               "the %s error must be {ok:false, error, code}, got %s" % (label, resp.describe()))
        expect(resp.media_type == "application/json",
               "the %s error must have Content-Type application/json, got %r" % (label, resp.media_type))
        expect(ERROR_CODE.match(body["code"]), "error codes must match [a-z_]{1,40}, got %r" % body["code"])


@check("T18", "Success is HTTP 200 with ok:true", needs=("admin",), spec="Errors")
def t18_success_shape(ctx):
    """Every successful /v1 operation MUST answer HTTP 200 with a JSON object whose ok is the boolean true and
    with Content-Type application/json (§2.4, §3.4)."""
    admin = ctx.admin_token
    _ok_resp(ctx, admin, "snapshot")
    bus = ctx.unique("bus")
    _ok_resp(ctx, admin, "create", bus=bus)
    user = ctx.user()
    invitation = _ok_resp(ctx, admin, "invite", bus="general", user=user, ttl=600)
    enrolled = _ok_resp(ctx, None, "redeem", invite=invitation["invite"], device=ctx.unique("dev"))
    token = enrolled["token"]
    _ok_resp(ctx, token, "snapshot")
    first = _ok_resp(ctx, token, "register", bus="general", session_key=ctx.unique("s"), name=ctx.unique("n"))
    second = _ok_resp(ctx, token, "register", bus="general", session_key=ctx.unique("s"), name=ctx.unique("n"))
    _ok_resp(ctx, token, "heartbeat", agents=[{"id": first["id"], "status": "live"}])
    sent = _ok_resp(ctx, token, "send", sender=first["id"], target=second["id"], bus="general",
                    message="success shape probe")
    polled = _ok_resp(ctx, token, "poll_device", agents=[second["id"]])
    expect(len(polled.get("messages") or []) == 1, "one message must be delivered: %s" % short(polled))
    envelope = polled["messages"][0]
    _ok_resp(ctx, token, "ack", agent=second["id"], id=envelope["id"], lease=envelope["lease"], status="delivered",
             detail="")
    _ok_resp(ctx, token, "receipt", id=sent["id"])
    _ok_resp(ctx, token, "device", device_metadata={"platform": "ConformanceOS"})
    event = _ok_resp(ctx, admin, "event_create", bus=bus, ttl=600, max_uses=1)
    _ok_resp(ctx, admin, "event_get", event=event["event"]["id"])
    _ok_resp(ctx, admin, "event_revoke", event=event["event"]["id"])
    spare = _ok_resp(ctx, admin, "invite", bus="general", user=user, ttl=600)
    _ok_resp(ctx, admin, "invite_revoke", invite=spare["invite"])


@check("T19", "A maximum-size CJK and emoji message round-trips exactly", needs=("admin",), spec="Limits")
def t19_max_unicode_message(ctx):
    """A message of exactly 32768 UTF-8 bytes of CJK, emoji, joiners and combining marks MUST be accepted and
    delivered byte-exactly through send and poll_device, and a message one byte longer MUST be refused with HTTP 400
    invalid_request (refusal text "message must contain 1 to 32768 UTF-8 bytes", §5.6) without being queued (§2.3,
    §10.3, §15)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    message = _max_message()
    selfcheck(len(message.encode("utf-8")) == MAX_MESSAGE, "the fixture must be exactly MAX_MESSAGE bytes")
    sent = ctx.send(sender, target, message)
    refused = ctx.call(dev.token, "send", sender=sender.id, target=target.id, bus="general",
                       message=message + "a")
    expect_refused(refused, "invalid_request", MESSAGE_BOUNDS, what="a message of MAX_MESSAGE + 1 bytes")
    messages = ctx.poll(dev, [target])
    expect(len(messages) == 1, "exactly the accepted message must be delivered, got %d" % len(messages))
    envelope = messages[0]
    expect_eq(envelope.get("id"), sent.get("id"), "delivered message id")
    expect(envelope.get("message") == message,
           "the message must round-trip byte-exactly (%d bytes sent, %d received)"
           % (len(message.encode("utf-8")), len(str(envelope.get("message")).encode("utf-8", "replace"))))
    ctx.ack(target, envelope, "delivered")
    expect_eq(ctx.poll(dev, [target]), [], "messages pending after the refused send")


@check("T20", "The released client's exact request headers work", needs=("admin",), spec="Framing")
def t20_urllib_headers(ctx):
    """Requests framed exactly as released Python clients send them (HTTP/1.1, the Python-urllib User-Agent of any
    3.x interpreter or none, Accept-Encoding identity, Connection close, with or without a bearer) MUST succeed
    with an uncompressed JSON body (§3.3, §3.4)."""
    def client_request(fields, token=None, agent="Python-urllib/3.9"):
        body = json.dumps(fields).encode("utf-8")
        headers = [("Accept-Encoding", "identity"), ("Content-Type", "application/json")]
        if token is not None:
            headers.append(("Authorization", "Bearer " + token))
        headers.append(("Content-Length", str(len(body))))
        if agent is not None:
            headers.append(("User-Agent", agent))
        headers.append(("Connection", "close"))
        resp = ctx.raw("POST", "/v1", headers=headers, body=body)
        _budget_guard(resp, fields["op"])
        expect(resp.status == 200 and isinstance(resp.json, dict) and resp.json.get("ok") is True,
               "%s framed like the released client must succeed with plain JSON, got %s"
               % (fields["op"], resp.describe()))
        expect((resp.header("Content-Encoding") or "identity").lower() == "identity",
               "%s offered only identity encoding, so the body must be uncompressed" % fields["op"])
        return resp.json
    client_request({"op": "snapshot"}, ctx.admin_token)
    client_request({"op": "snapshot"}, ctx.admin_token, agent="Python-urllib/3.13")
    client_request({"op": "snapshot"}, ctx.admin_token, agent=None)
    invitation = ctx.invite("general", ttl=600)
    enrolled = client_request({"invite": invitation["invite"], "device": ctx.unique("dev"),
                               "device_metadata": {"platform": "Darwin"}, "op": "redeem"})
    ctx.track(enrolled.get("principal"))
    expect(isinstance(enrolled.get("token"), str), "redeem must return a token: %s" % short(enrolled))
    client_request({"op": "snapshot"}, enrolled["token"])


@check("T21", "Conflicting duplicate Content-Length headers are refused", needs=("admin",), spec="Framing")
def t21_duplicate_length(ctx):
    """A POST /v1 with two different Content-Length values MUST be refused and MUST NOT be executed (§3.2)."""
    bus = ctx.unique("dup")
    body = json.dumps({"op": "create", "bus": bus}).encode("utf-8")
    headers = _raw_headers(token=ctx.admin_token, extra=[("Content-Length", str(len(body))),
                                                        ("Content-Length", str(len(body) + 7))])
    expect_refused(ctx.raw("POST", "/v1", headers=headers, body=body), http_status=range(400, 600),
                   what="a request with conflicting Content-Length headers")
    expect(bus not in _bus_names(ctx), "an ambiguously framed request must not be executed (bus %s exists)"
           % bus)


# --------------------------------------------------------------------------- E: enrolment


@check("E01", "invite returns the invitation, bus, user and expiry", needs=("admin",), spec="Enrolment")
def e01_invite_shape(ctx):
    """An operator invite MUST return a distinct invitation string with the bus, the user and expires_at equal to
    the server time plus ttl in Unix seconds (§7.4)."""
    user = ctx.user()
    before = _clock_now(ctx)
    first = ctx.admin("invite", bus="general", user=user, ttl=600)
    second = ctx.admin("invite", bus="general", user=user, ttl=1200)
    after = _clock_now(ctx)
    for result, ttl in ((first, 600), (second, 1200)):
        expect_keys(result, ("invite", "bus", "user", "expires_at"), "invite result")
        expect(isinstance(result["invite"], str) and result["invite"],
               "invite must be a non-empty string: %s" % short(result))
        expect_eq(result["bus"], "general", "invite bus")
        expect_eq(result["user"], user, "invite user")
        _expect_deadline(ctx, result["expires_at"], ttl, before, after, "invite expires_at")
    expect(first["invite"] != second["invite"], "every invite must be a distinct secret")
    gap = second["expires_at"] - first["expires_at"]
    expect(598 <= gap <= 602, "expires_at must be the call time plus ttl in seconds: ttl 600 and 1200 "
           "issued together gave expiries %r apart" % gap)


@check("E02", "invite accepts a ttl of 60..604800 seconds", needs=("admin",), spec="Enrolment")
def e02_invite_ttl(ctx):
    """An invite ttl MUST be accepted from 60 to 604800 seconds inclusive; a server MAY accept a ttl outside that
    range, and one it refuses MUST be refused with HTTP 400 invalid_request (§7.4, §15)."""
    user = ctx.user()
    for ttl in (59, 604801, 0, -60):
        resp = ctx.call(ctx.admin_token, "invite", bus="general", user=user, ttl=ttl)
        if not resp.ok:
            expect_refused(resp, "invalid_request", what="invite with ttl %d" % ttl)
    shortest = ctx.admin("invite", bus="general", user=user, ttl=60)
    longest = ctx.admin("invite", bus="general", user=user, ttl=604800)
    gap = longest["expires_at"] - shortest["expires_at"]
    expect(604738 <= gap <= 604742, "ttl 60 and 604800 issued together must expire 604740 s apart, got %r"
           % gap)


@check("E03", "Device tokens cannot use operator or bus-management operations", needs=("admin",),
       spec="Enrolment")
def e03_device_not_operator(ctx):
    """A device bearer, even one granted the bus, MUST be refused with HTTP 403 forbidden for create, invite,
    revoke and event_create, MUST be refused (403, or 404 hiding the record) for invite_revoke, event_get,
    event_revoke and event_remove, and none of them may take effect (§1.2, §7.4 to §7.7)."""
    bus = ctx.bus()
    dev = ctx.device()
    ctx.grant(dev, bus)
    stray = ctx.unique("bus")
    ctx.err(dev.token, "create", "forbidden", bus=stray)
    ctx.err(dev.token, "invite", "forbidden", bus="general", user=dev.user, ttl=600)
    ctx.err(dev.token, "invite", "forbidden", bus=bus, user=dev.user, ttl=600)
    ctx.err(dev.token, "revoke", "forbidden", principal=dev.principal)
    ctx.err(dev.token, "event_create", "forbidden", bus=bus, ttl=600, max_uses=5)
    event = ctx.admin("event_create", bus=bus, ttl=600, max_uses=5)
    event_id = event["event"]["id"]
    ctx.ok(dev.token, "redeem", invite=event["invite"])  # the device is now a participant
    # The reference answers 403; 404 (hiding the record) is an equally client-safe refusal here.
    hidden = ("forbidden", "not_found")
    ctx.err(dev.token, "event_get", hidden, event=event_id)
    ctx.err(dev.token, "event_revoke", hidden, event=event_id)
    ctx.err(dev.token, "event_remove", hidden, event=event_id, principal=dev.principal)
    outstanding = ctx.invite("general", ttl=600)
    ctx.err(dev.token, "invite_revoke", hidden, invite=outstanding["invite"])
    # Nothing the device attempted took effect.
    expect(stray not in _bus_names(ctx), "a device's create must not create bus %s" % stray)
    ctx.ok(dev.token, "snapshot")
    expect(bus in _snapshot_bus_names(ctx, dev.token), "a refused event_remove must not remove the device")
    detail = _event_get(ctx, event_id)
    expect(detail.get("revoked") is False and detail.get("active") is True,
           "a device's event_revoke must not close the event: %s" % short(detail))
    ctx.ok(None, "redeem", invite=outstanding["invite"], device=ctx.unique("dev"))


@check("E04", "An anonymous redeem enrolls a new device", needs=("admin",), spec="Enrolment")
def e04_redeem_fields(ctx):
    """An anonymous redeem of a personal invite MUST return a new bearer token, a p_<32 hex> principal (also its
    device_id), the granted buses, the server_id, the invited user, the device label and metadata, and the
    token MUST authenticate as that principal on a server whose server_id is the same in redeem, register and
    snapshot (§7.2)."""
    user, label, metadata = ctx.user(), ctx.unique("dev"), {"platform": "ConformanceOS"}
    invitation = ctx.invite("general", user)
    result = ctx.ok(None, "redeem", invite=invitation["invite"], device=label, device_metadata=metadata)
    _check_enrollment(result, "redeem")
    expect_keys(result, ("user", "device", "device_id", "device_metadata"), "redeem")
    expect_eq(result["buses"], ["general"], "buses granted by a general invite")
    expect_eq(result["user"], user, "enrolled user")
    expect_eq(result["device"], label, "enrolled device label")
    expect_eq(result["device_id"], result["principal"], "device_id")
    expect_eq(result["device_metadata"], metadata, "enrolled device_metadata")
    server_id = result["server_id"]
    snap = ctx.ok(result["token"], "snapshot")
    expect_eq(snap.get("principal"), result["principal"], "snapshot principal for the new token")
    expect(snap.get("device_id", result["principal"]) == result["principal"],
           "snapshot device_id must be the principal: %s" % short(snap.get("device_id")))
    expect(not snap.get("is_admin"), "a device must not be an operator: %s" % short(snap.get("is_admin")))
    expect_eq(snap.get("server_id"), server_id, "snapshot server_id")
    dev = Device(result["token"], result, user, label)
    agent = ctx.agent(dev)
    expect_eq(agent.reg.get("server_id"), server_id, "register server_id")
    other = ctx.device()
    expect_eq(other.enrollment.get("server_id"), server_id, "server_id seen by a second device")
    expect(other.token != dev.token and other.principal != dev.principal,
           "two enrollments must get distinct tokens and principals")
    expect_eq(ctx.admin("snapshot").get("server_id"), server_id, "operator snapshot server_id")


@check("E05", "Personal invites are single-use", needs=("admin",), spec="Enrolment")
def e05_single_use(ctx):
    """A personal invite MUST enroll exactly one device: a second anonymous redeem MUST fail with HTTP 403
    forbidden and leave the first enrollment intact (§7.1, §7.2)."""
    invitation = ctx.invite("general")
    first = ctx.ok(None, "redeem", invite=invitation["invite"], device=ctx.unique("dev"))
    ctx.err(None, "redeem", "forbidden", invite=invitation["invite"], device=ctx.unique("dev"))
    ctx.err(None, "redeem", "forbidden", invite=invitation["invite"], device=ctx.unique("dev"))
    snap = ctx.ok(first["token"], "snapshot")
    expect_eq(snap.get("principal"), first["principal"], "first device's principal after the replays")


@check("E06", "invite_revoke invalidates an outstanding invite", needs=("admin",), spec="Enrolment")
def e06_invite_revoke(ctx):
    """invite_revoke MUST invalidate an outstanding invite, after which redeem fails with HTTP 403 forbidden, and
    MUST answer HTTP 404 not_found for an unknown or already redeemed invite (§7.5)."""
    invitation = ctx.invite("general")
    result = ctx.admin("invite_revoke", invite=invitation["invite"])
    expect(result.get("revoked") is True, "invite_revoke must report revoked:true: %s" % short(result))
    expect_eq(result.get("bus"), "general", "invite_revoke bus")
    ctx.err(None, "redeem", "forbidden", invite=invitation["invite"], device=ctx.unique("dev"))
    ctx.err(ctx.admin_token, "invite_revoke", "not_found", invite=_unknown_token())
    used = ctx.invite("general")
    ctx.ok(None, "redeem", invite=used["invite"], device=ctx.unique("dev"))
    ctx.err(ctx.admin_token, "invite_revoke", "not_found", invite=used["invite"])


@check("E07", "An expired personal invite cannot be redeemed", needs=("clock", "admin"), spec="Time")
def e07_invite_expiry(ctx):
    """A personal invite MUST stop being redeemable once its ttl has elapsed, with HTTP 403 forbidden, while a
    longer-lived invite issued at the same time still works (§7.2, §16.3)."""
    user = ctx.user()
    brief = ctx.invite("general", user, ttl=60)
    control = ctx.invite("general", user, ttl=120)
    ctx.clock.advance_to(brief["expires_at"] + 1)
    ctx.err(None, "redeem", "forbidden", invite=brief["invite"], device=ctx.unique("dev"))
    ctx.ok(None, "redeem", invite=control["invite"], device=ctx.unique("dev"))


@check("E08", "Redeeming with an existing bearer adds the grant to the same device", needs=("admin",),
       spec="Enrolment")
def e08_existing_bearer(ctx):
    """A redeem carrying a valid device bearer MUST add the invite's bus to that device and echo the same token,
    principal, user and device label, with buses listing every grant (§7.2)."""
    bus = ctx.bus()
    dev = ctx.device()
    invitation = ctx.invite(bus, dev.user)
    result = ctx.ok(dev.token, "redeem", invite=invitation["invite"], device=ctx.unique("other-label"))
    _check_enrollment(result, "redeem with an existing bearer")
    expect_eq(result["token"], dev.token, "token echoed to an existing device")
    expect_eq(result["principal"], dev.principal, "principal of an existing device")
    expect_eq(result.get("user"), dev.user, "user of an existing device")
    expect_eq(result.get("device"), dev.device, "an existing device's label (the hub keeps it)")
    expect_eq(sorted(result["buses"]), sorted({"general", bus}), "buses after the added grant")
    expect_eq(sorted(_snapshot_bus_names(ctx, dev.token)), sorted({"general", bus}), "snapshot buses")
    dev.buses = result["buses"]
    ctx.agent(dev, bus=bus)
    ctx.err(None, "redeem", "forbidden", invite=invitation["invite"], device=ctx.unique("dev"))


# Released clients (§5.5) retry a redeem anonymously only when the hub answers 401.
@check("E09", "A personal invite with an unknown bearer fails 401 and stays redeemable", needs=("admin",),
       spec="Enrolment")
def e09_unknown_bearer(ctx):
    """A personal-invite redeem carrying an unknown bearer MUST fail with HTTP 401 unauthorized without consuming
    the invite, so the released client's anonymous retry enrolls a new device (§5.5, §7.2)."""
    invitation = ctx.invite("general")
    label = ctx.unique("dev")
    ctx.err(_unknown_token(), "redeem", "unauthorized", invite=invitation["invite"], device=label)
    result = ctx.ok(None, "redeem", invite=invitation["invite"], device=label)
    _check_enrollment(result, "the anonymous retry")
    ctx.ok(result["token"], "snapshot")


@check("E10", "A device cannot redeem another user's personal invite", needs=("admin",), spec="Enrolment")
def e10_other_user(ctx):
    """A redeem by a device whose user differs from the invite's user MUST fail with HTTP 403 forbidden, grant
    nothing and leave the invite redeemable by its own user (§7.2)."""
    bus = ctx.bus()
    dev = ctx.device()
    other_user = ctx.user()
    if other_user == dev.user:
        raise Skip("needs two accounts (--users a,b)")
    invitation = ctx.invite(bus, other_user)
    ctx.err(dev.token, "redeem", "forbidden", invite=invitation["invite"], device=dev.device)
    expect(bus not in _snapshot_bus_names(ctx, dev.token), "a refused redeem must not grant %s" % bus)
    ctx.err(dev.token, "register", "forbidden", bus=bus, session_key=ctx.unique("s"), name=ctx.unique("n"))
    result = ctx.ok(None, "redeem", invite=invitation["invite"], device=ctx.unique("dev"))
    expect_eq(result.get("user"), other_user, "user enrolled by the untouched invite")
    expect(result.get("principal") != dev.principal, "the invite's own user must get a new device")


@check("E11", "A private-bus invite grants exactly that bus", needs=("admin",), spec="Buses and membership")
def e11_private_invite_scope(ctx):
    """A device enrolled by a private bus's invite MUST be granted that bus only, not general (§7.2, §8.1)."""
    bus = ctx.bus()
    result = ctx.ok(None, "redeem", invite=ctx.invite(bus)["invite"], device=ctx.unique("dev"))
    _check_enrollment(result, "redeem of a private-bus invite")
    expect_eq(result["buses"], [bus], "buses granted by a private-bus invite")
    expect_eq(_snapshot_bus_names(ctx, result["token"]), [bus], "buses visible to the new device")
    ctx.ok(result["token"], "register", bus=bus, session_key=ctx.unique("s"), name=ctx.unique("n"))
    ctx.err(result["token"], "register", "forbidden", bus="general", session_key=ctx.unique("s"),
            name=ctx.unique("n"))


@check("E12", "Concurrent redeems of one personal invite have exactly one winner", needs=("admin",),
       spec="Enrolment")
def e12_concurrent_redeem(ctx):
    """Of many simultaneous anonymous redeems of one personal invite, exactly one of those the server answers MUST
    succeed and every other MUST fail with HTTP 403 forbidden; a server MAY shed some of them (§5.2, §5.3,
    §7.2)."""
    def prepare():
        invitation = ctx.invite("general")
        labels = [ctx.unique("racer") for _ in range(12)]
        return invitation, lambda i: ctx.post_raced({"op": "redeem", "invite": invitation["invite"],
                                                     "device": labels[i]})

    _, answered = race("concurrent redeems of one invitation", 12, prepare)
    winners = [r for r in answered if r.ok]
    expect(len(winners) == 1, "exactly one concurrent redeem may enroll, got %d of %d answered"
           % (len(winners), len(answered)))
    for resp in answered:
        if not resp.ok:
            expect_refused(resp, "forbidden", what="a losing concurrent redeem")
    ctx.ok(winners[0].json["token"], "snapshot")


@check("E13", "event_create returns a shared code and the event record", needs=("admin",), spec="Enrolment")
def e13_event_create(ctx):
    """event_create on a private bus MUST return the shared code, the bus, expires_at and an event record {id,
    bus, created_at, expires_at, max_uses, uses, revoked, active}, MUST accept a ttl of 60..86400 and max_uses of
    1..100 (a server MAY accept values outside them, and one it refuses MUST be refused with HTTP 400
    invalid_request), and MUST refuse general with HTTP 403 forbidden (§7.7, §15)."""
    bus = ctx.bus()
    valid = {"bus": bus, "ttl": 600, "max_uses": 5}
    for change in ({"ttl": 59}, {"ttl": 86401}, {"max_uses": 0}, {"max_uses": 101}):
        resp = ctx.call(ctx.admin_token, "event_create", **dict(valid, **change))
        if resp.ok:
            # Accepted beyond the bound: close it again, so it does not hold one of the bus's active-event slots.
            ctx.admin("event_revoke", event=resp.json["event"]["id"])
        else:
            expect_refused(resp, "invalid_request", what="event_create with %s" % short(change))
    for change in ({"ttl": 60, "max_uses": 1}, {"ttl": 86400, "max_uses": 100}):
        bounded = ctx.admin("event_create", **dict(valid, **change))
        ctx.admin("event_revoke", event=bounded["event"]["id"])
    ctx.err(ctx.admin_token, "event_create", "forbidden", bus="general", ttl=600, max_uses=5)
    before = _clock_now(ctx)
    first = ctx.admin("event_create", **valid)
    second = ctx.admin("event_create", **dict(valid, ttl=1200))
    after = _clock_now(ctx)
    for result, ttl in ((first, 600), (second, 1200)):
        expect_keys(result, ("event", "invite", "bus", "expires_at"), "event_create result")
        expect(isinstance(result["invite"], str) and result["invite"], "the shared code must be a string")
        expect_eq(result["bus"], bus, "event_create bus")
        _expect_deadline(ctx, result["expires_at"], ttl, before, after, "event expires_at")
        event = result["event"]
        expect_keys(event, ("id", "bus", "created_at", "expires_at", "max_uses", "uses", "revoked", "active"),
                    "event record")
        expect(isinstance(event["id"], str) and event["id"], "event id must be a string")
        expect_eq(event["bus"], bus, "event bus")
        expect_type(event["created_at"], (int, float), "event created_at")
        expect_eq(event["expires_at"], result["expires_at"], "event record expires_at")
        expect(event["max_uses"] == 5 and event["uses"] == 0, "a new event allows 5 and has used 0: %s"
               % short(event))
        expect(event["revoked"] is False and event["active"] is True, "a new event is open: %s"
               % short(event))
        expect(event.get("participants", []) == [], "a new event has no participants: %s" % short(event))
    expect(first["event"]["id"] != second["event"]["id"] and first["invite"] != second["invite"],
           "each event must get its own id and code")
    gap = second["expires_at"] - first["expires_at"]
    expect(598 <= gap <= 602, "ttl 600 and 1200 issued together must expire 600 s apart, got %r" % gap)


@check("E14", "An event code enrolls guest devices scoped to its bus", needs=("admin",), spec="Enrolment")
def e14_event_guests(ctx):
    """An anonymous redeem of an event code MUST enroll a new guest device per redeem, granted only the event's
    bus, and event_get MUST list each participant {principal, user, device, removed} and count its uses (§7.2,
    §7.7)."""
    bus = ctx.bus()
    event = ctx.admin("event_create", bus=bus, ttl=600, max_uses=5)
    labels = [ctx.unique("guest"), ctx.unique("guest")]
    guests = [_guest(ctx, event["invite"], label) for label in labels]
    for guest in guests:
        _check_enrollment(guest, "an event guest")
        expect_eq(guest["buses"], [bus], "buses granted to an event guest")
        names = _snapshot_bus_names(ctx, guest["token"])
        expect(bus in names and "general" not in names, "a guest must see the event bus and not general: %s"
               % names)
        ctx.ok(guest["token"], "register", bus=bus, session_key=ctx.unique("s"), name=ctx.unique("n"))
        ctx.err(guest["token"], "register", "forbidden", bus="general", session_key=ctx.unique("s"),
                name=ctx.unique("n"))
    expect(guests[0]["principal"] != guests[1]["principal"] and guests[0]["token"] != guests[1]["token"],
           "every guest must get its own principal and token")
    detail = _event_get(ctx, event["event"]["id"])
    expect_eq(detail.get("id"), event["event"]["id"], "event_get id")
    expect(detail.get("uses") == 2 and detail.get("active") is True, "two joins must count two uses: %s"
           % short(detail))
    participants = detail.get("participants")
    expect(isinstance(participants, list) and len(participants) == 2,
           "event_get must list both participants: %s" % short(participants))
    by_principal = {p.get("principal"): p for p in participants if isinstance(p, dict)}
    for guest, label in zip(guests, labels):
        row = by_principal.get(guest["principal"])
        expect(row is not None, "participant %s missing from event_get" % guest["principal"])
        expect_keys(row, ("principal", "user", "device", "removed"), "participant")
        expect_eq(row["device"], label, "participant device label")
        expect_eq(row["user"], guest.get("user"), "participant user")
        if "joined_at" in row:
            expect_type(row["joined_at"], (int, float), "participant joined_at")
        expect(row["removed"] is False, "a joined participant is not removed: %s" % short(row))


@check("E15", "Re-joining an event uses no extra slot", needs=("admin",), spec="Enrolment")
def e15_event_rejoin(ctx):
    """A device that already joined an event MUST be able to redeem its code again with its bearer, even when the
    event is full, getting the same token and principal without using a slot, and an enrolled device joining
    with its bearer MUST keep its token, principal, user and label (§7.2, §7.7)."""
    bus = ctx.bus()
    event = ctx.admin("event_create", bus=bus, ttl=600, max_uses=2)
    event_id = event["event"]["id"]
    guest = _guest(ctx, event["invite"])
    again = ctx.ok(guest["token"], "redeem", invite=event["invite"], device=ctx.unique("other-label"))
    expect(again.get("token") == guest["token"] and again.get("principal") == guest["principal"],
           "a re-join must return the same token and principal: %s" % short(again))
    expect_eq(_event_get(ctx, event_id).get("uses"), 1, "uses after a re-join")
    dev = ctx.device()
    joined = ctx.ok(dev.token, "redeem", invite=event["invite"], device=ctx.unique("spoofed-label"))
    expect_eq(joined.get("token"), dev.token, "token of an enrolled device joining an event")
    expect_eq(joined.get("principal"), dev.principal, "principal of an enrolled device joining an event")
    expect_eq(joined.get("user"), dev.user, "user of an enrolled device joining an event")
    expect_eq(joined.get("device"), dev.device, "label of an enrolled device joining an event")
    expect_eq(sorted(joined.get("buses") or []), sorted({"general", bus}), "buses after joining an event")
    expect_eq(_event_get(ctx, event_id).get("uses"), 2, "uses after a second device joined")
    ctx.ok(dev.token, "redeem", invite=event["invite"])
    ctx.ok(guest["token"], "redeem", invite=event["invite"])
    expect_eq(_event_get(ctx, event_id).get("uses"), 2, "uses after re-joins of a full event")
    ctx.err(None, "redeem", "limit", invite=event["invite"], device=ctx.unique("guest"))


@check("E16", "event_revoke stops new joins and keeps admitted devices", needs=("admin",), spec="Enrolment")
def e16_event_revoke(ctx):
    """event_revoke MUST close an event code to new joins (HTTP 403 forbidden) while devices that already joined
    keep their access to the bus (§7.7)."""
    bus = ctx.bus()
    event = ctx.admin("event_create", bus=bus, ttl=600, max_uses=5)
    event_id = event["event"]["id"]
    guest = _guest(ctx, event["invite"])
    ctx.admin("event_revoke", event=event_id)
    ctx.err(None, "redeem", "forbidden", invite=event["invite"], device=ctx.unique("guest"))
    detail = _event_get(ctx, event_id)
    expect(detail.get("revoked") is True and detail.get("active") is False,
           "a revoked event is closed: %s" % short(detail))
    expect(bus in _snapshot_bus_names(ctx, guest["token"]), "an admitted guest must keep the bus")
    ctx.ok(guest["token"], "register", bus=bus, session_key=ctx.unique("s"), name=ctx.unique("n"))


@check("E17", "event_remove withdraws one participant's access to the bus", needs=("admin",), spec="Enrolment")
def e17_event_remove(ctx):
    """event_remove MUST withdraw the participant's grant and memberships on the event's bus, block its re-join
    (HTTP 403 forbidden), keep its credential and the other participants intact, and leave uses unchanged (§7.7)."""
    bus = ctx.bus()
    event = ctx.admin("event_create", bus=bus, ttl=600, max_uses=5)
    event_id = event["event"]["id"]
    removed, kept = _guest(ctx, event["invite"]), _guest(ctx, event["invite"])
    agent = ctx.ok(removed["token"], "register", bus=bus, session_key=ctx.unique("s"), name=ctx.unique("n"))
    expect(agent.get("id") in _bus_agent_ids(ctx, kept["token"], bus), "the agent must first be listed")
    ctx.admin("event_remove", event=event_id, principal=removed["principal"])
    expect(bus not in _snapshot_bus_names(ctx, removed["token"]), "a removed participant must lose the bus")
    ctx.err(removed["token"], "register", "forbidden", bus=bus, session_key=ctx.unique("s"),
            name=ctx.unique("n"))
    ctx.err(removed["token"], "redeem", "forbidden", invite=event["invite"])
    expect(agent.get("id") not in _bus_agent_ids(ctx, kept["token"], bus),
           "a removed participant's agent must leave the bus directory")
    expect(bus in _snapshot_bus_names(ctx, kept["token"]), "other participants must keep the bus")
    detail = _event_get(ctx, event_id)
    expect_eq(detail.get("uses"), 2, "uses after a removal (removal never refills the event)")
    rows = {p.get("principal"): p for p in detail.get("participants") or [] if isinstance(p, dict)}
    expect(rows.get(removed["principal"], {}).get("removed") is True,
           "the removed participant must be marked removed")
    expect(rows.get(kept["principal"], {}).get("removed") is False, "the other participant is not removed")
    ctx.ok(removed["token"], "snapshot")


@check("E18", "An event redeem with an invalid bearer is refused 403", needs=("admin",), spec="Enrolment")
def e18_event_bad_bearer(ctx):
    """An event-code redeem carrying an unknown or revoked bearer MUST fail with HTTP 403 forbidden, never 401,
    so the released client cannot silently fall back to a guest enrollment, and MUST NOT use a slot (§7.2)."""
    bus = ctx.bus()
    event = ctx.admin("event_create", bus=bus, ttl=600, max_uses=1)
    event_id = event["event"]["id"]
    ctx.err(_unknown_token(), "redeem", "forbidden", invite=event["invite"], device=ctx.unique("dev"))
    revoked = ctx.device()
    ctx.admin("revoke", principal=revoked.principal)
    ctx.err(revoked.token, "redeem", "forbidden", invite=event["invite"], device=revoked.device)
    expect_eq(_event_get(ctx, event_id).get("uses"), 0, "uses after refused joins")
    _guest(ctx, event["invite"])
    expect_eq(_event_get(ctx, event_id).get("uses"), 1, "uses after the one valid join")


@check("E19", "Active event codes per bus are capped with 429 limit", needs=("admin",), spec="Limits")
def e19_event_cap(ctx):
    """A private bus MUST accept at least 8 simultaneously active event codes, a refused event_create MUST fail
    with HTTP 429 limit and create nothing, and a revoked code MUST free its slot (§7.7, §15)."""
    bus = ctx.bus()
    created, refusal = [], None
    for _ in range(2 * MAX_ACTIVE_EVENTS_PER_BUS):
        resp = ctx.call(ctx.admin_token, "event_create", bus=bus, ttl=600, max_uses=1)
        if not resp.ok:
            refusal = resp
            break
        created.append(resp.json["event"]["id"])
    expect(len(created) >= MAX_ACTIVE_EVENTS_PER_BUS,
           "a bus must accept %d active event codes; refused number %d with %s"
           % (MAX_ACTIVE_EVENTS_PER_BUS, len(created) + 1, refusal.describe() if refusal else "-"))
    if refusal is None:
        return  # this server's cap is above the tested range
    expect_refused(refusal, "limit", what="event_create beyond the per-bus cap")
    ctx.admin("event_revoke", event=created[0])
    ctx.admin("event_create", bus=bus, ttl=600, max_uses=1)
    snap = ctx.admin("snapshot")
    row = next((b for b in snap.get("buses") or [] if isinstance(b, dict) and b.get("name") == bus), None)
    if row is not None and isinstance(row.get("events"), list):
        expect_eq(len(row["events"]), len(created) + 1,
                  "events recorded on the bus (a refused create adds none)")


@check("E20", "Event max_uses holds under concurrent joins", needs=("admin",), spec="Enrolment")
def e20_event_concurrency(ctx):
    """Of many simultaneous anonymous redeems of an event code with max_uses 3, exactly 3 of those the server answers
    (all of them, when it answers fewer) MUST enroll distinct devices and every other MUST fail with HTTP 429 limit;
    a server MAY shed some of them (§5.3, §7.2, §7.7)."""
    bus = ctx.bus()

    def prepare():
        event = ctx.admin("event_create", bus=bus, ttl=600, max_uses=3)
        labels = [ctx.unique("racer") for _ in range(10)]
        return event, lambda i: ctx.post_raced({"op": "redeem", "invite": event["invite"], "device": labels[i]})

    event, answered = race("concurrent joins of one event code", 10, prepare)
    winners = [r.json for r in answered if r.ok]
    wanted = min(3, len(answered))
    expect(len(winners) == wanted, "exactly %d of %d answered concurrent joins may enroll (max_uses 3), got %d"
           % (wanted, len(answered), len(winners)))
    for resp in answered:
        if not resp.ok:
            expect_refused(resp, "limit", what="a concurrent join beyond max_uses")
    principals = {w["principal"] for w in winners}
    expect(len(principals) == len(winners), "every winner must be its own device: %s" % sorted(principals))
    detail = _event_get(ctx, event["event"]["id"])
    expect_eq(detail.get("uses"), len(winners), "uses after concurrent joins")
    expect_eq({p.get("principal") for p in detail.get("participants") or []}, principals, "participants")


@check("E21", "Concurrent re-joins by one device consume one slot", needs=("admin",), spec="Enrolment")
def e21_rejoin_concurrency(ctx):
    """Many simultaneous redeems of one event code by the same device bearer MUST all succeed, as far as the server
    answers them, with that device's token and principal, and consume exactly one slot; a server MAY shed some of
    them (§5.3, §7.2)."""
    bus = ctx.bus()

    def prepare():
        event = ctx.admin("event_create", bus=bus, ttl=600, max_uses=1)
        dev = ctx.device()
        return (event, dev), lambda i: ctx.post_raced({"op": "redeem", "invite": event["invite"]}, dev.token)

    (event, dev), answered = race("concurrent re-joins by one device", 8, prepare)
    failed = [r.describe() for r in answered if not r.ok]
    expect(not failed, "every re-join by one joined device must succeed: %s" % failed[:2])
    expect({(r.json.get("token"), r.json.get("principal")) for r in answered} == {(dev.token, dev.principal)},
           "every re-join must answer the same device")
    detail = _event_get(ctx, event["event"]["id"])
    expect_eq(detail.get("uses"), 1, "uses after concurrent re-joins by one device")


@check("E22", "An expired event code cannot be used; admitted devices keep access", needs=("clock", "admin"),
       spec="Time")
def e22_event_expiry(ctx):
    """An event code MUST stop admitting new devices (HTTP 403 forbidden) once its ttl has elapsed and report
    active false, while devices that joined keep their access and a longer-lived code still works (§7.7, §16.3)."""
    bus = ctx.bus()
    brief = ctx.admin("event_create", bus=bus, ttl=60, max_uses=5)
    control = ctx.admin("event_create", bus=bus, ttl=120, max_uses=5)
    guest = _guest(ctx, brief["invite"])
    ctx.clock.advance_to(brief["expires_at"] + 1)
    ctx.err(None, "redeem", "forbidden", invite=brief["invite"], device=ctx.unique("guest"))
    expect(_event_get(ctx, brief["event"]["id"]).get("active") is False, "an expired event is not active")
    _guest(ctx, control["invite"])
    expect(bus in _snapshot_bus_names(ctx, guest["token"]), "an admitted guest must keep the bus")
    ctx.ok(guest["token"], "register", bus=bus, session_key=ctx.unique("s"), name=ctx.unique("n"))


@check("E23", "revoke disables a device credential", needs=("admin",), spec="Enrolment")
def e23_revoke(ctx):
    """An operator revoke MUST answer {principal, revoked:true}, after which the device's token fails every
    operation with HTTP 401 unauthorized and the error "authentication required", its agents leave the
    directory and its pending messages are cancelled, and revoking an unknown principal MUST answer HTTP 404
    not_found (§7.6)."""
    target, peer = ctx.device(), ctx.device()
    target_agent, peer_agent = ctx.agent(target), ctx.agent(peer)
    pending = ctx.send(peer_agent, target_agent, "pending before revocation")
    result = ctx.admin("revoke", principal=target.principal)
    expect(result.get("principal") == target.principal and result.get("revoked") is True,
           "revoke must answer {principal, revoked:true}: %s" % short(result))
    registration = {"bus": "general", "session_key": ctx.unique("s"), "name": ctx.unique("n")}
    for op, fields in (("snapshot", {}), ("poll_device", {"agents": [target_agent.id]}),
                       ("register", registration)):
        ctx.err(target.token, op, "unauthorized", phrase=AUTH_REQUIRED, **fields)
    receipt = ctx.ok(peer.token, "receipt", id=pending["id"])
    expect_eq(receipt.get("status"), "cancelled", "status of a message pending to a revoked device")
    expect(target_agent.id not in _bus_agent_ids(ctx, peer.token, "general"),
           "a revoked device's agent must leave the directory")
    ctx.err(ctx.admin_token, "revoke", "not_found", principal=UNKNOWN_PRINCIPAL)


# Released clients (§5.5) retry anonymously on 401 and drop registrations of the old principal.
@check("E24", "A revoked device is readmitted only as a new principal", needs=("admin",), spec="Enrolment")
def e24_readmission(ctx):
    """A personal-invite redeem carrying a revoked bearer MUST fail with HTTP 401 unauthorized without consuming
    the invite, and the anonymous retry MUST enroll a new principal with a new token while the revoked token
    stays refused (§7.2, §7.6)."""
    old = ctx.device()
    ctx.admin("revoke", principal=old.principal)
    invitation = ctx.invite("general", old.user)
    ctx.err(old.token, "redeem", "unauthorized", invite=invitation["invite"], device=old.device)
    fresh = ctx.ok(None, "redeem", invite=invitation["invite"], device=old.device)
    _check_enrollment(fresh, "readmission")
    expect(fresh["principal"] != old.principal and fresh["token"] != old.token,
           "readmission must create a new principal and token")
    ctx.err(old.token, "snapshot", "unauthorized")
    expect_eq(ctx.ok(fresh["token"], "snapshot").get("principal"), fresh["principal"], "new principal")


@check("E25", "Device tokens do not expire", needs=("clock", "admin"), spec="Authentication")
def e25_token_longevity(ctx):
    """A device token MUST keep authenticating, with its grants, after 31 days without use, because clients have
    no refresh flow (§4.2)."""
    dev = ctx.device()
    ctx.clock.advance(31 * 86400)
    snap = ctx.ok(dev.token, "snapshot")
    expect_eq(snap.get("principal"), dev.principal, "principal after 31 days")
    expect("general" in [b.get("name") for b in snap.get("buses") or [] if isinstance(b, dict)],
           "the device must keep its general grant after 31 days")
    ctx.agent(dev)


# The released client truncates labels and metadata to exactly these UTF-8 byte limits (§2.3).
@check("E26", "Redeem accepts the client's device label and metadata at their byte limits", needs=("admin",),
       spec="Enrolment")
def e26_metadata_limits(ctx):
    """A redeem MUST accept and echo a device label of 128 UTF-8 bytes and device_metadata whose platform has 64
    and whose hostname, tailscale_hostname and tailscale_dns_name have 253 UTF-8 bytes, the limits the
    released client truncates to (§2.3, §7.2)."""
    label = utf8_text(ctx.unique("lbl") + "-", "\u8a2d\u5099", 128)
    metadata = {"platform": utf8_text("Conformance-", "\u00fc", 64),
                "hostname": utf8_text("host-", "\u00e9", 253),
                "tailscale_hostname": utf8_text("tail-", "\u00e5", 253),
                "tailscale_dns_name": utf8_text("node.", "x", 241) + ".example.com"}
    selfcheck(len(metadata["tailscale_dns_name"].encode("utf-8")) == 253, "the fixture must be 253 bytes")
    result = ctx.ok(None, "redeem", invite=ctx.invite("general")["invite"], device=label,
                    device_metadata=metadata)
    expect_eq(result.get("device"), label, "128-byte device label")
    expect_eq(result.get("device_metadata"), metadata, "device_metadata at its limits")
    snap = ctx.ok(result["token"], "snapshot")
    expect_eq(snap.get("device"), label, "device label in the device's snapshot")
    expect_eq(snap.get("device_metadata"), metadata, "device_metadata in the device's snapshot")


@check("E27", "The device operation updates label and metadata, never ownership", needs=("admin",),
       spec="Enrolment")
def e27_device_op(ctx):
    """The device operation MUST update the caller's label and metadata and answer {principal, user, device,
    device_id, device_metadata}, MUST keep the label when only metadata is sent, and MUST refuse a user or
    owner field with HTTP 403 forbidden (§7.3)."""
    dev = ctx.device()
    label = ctx.unique("relabelled")
    metadata = {"platform": "ConformanceOS", "hostname": "host.example.com"}
    result = ctx.ok(dev.token, "device", device=label, device_metadata=metadata)
    expect_keys(result, ("principal", "user", "device", "device_id", "device_metadata"), "device result")
    expect_eq(result["principal"], dev.principal, "device principal")
    expect_eq(result["device_id"], dev.principal, "device device_id")
    expect_eq(result["user"], dev.user, "device user")
    expect_eq(result["device"], label, "updated label")
    expect_eq(result["device_metadata"], metadata, "updated metadata")
    result = ctx.ok(dev.token, "device", device_metadata={"platform": "OtherOS"})
    expect_eq(result.get("device"), label, "label after a metadata-only update")
    expect_eq(result.get("device_metadata"), {"platform": "OtherOS"}, "metadata after a metadata-only update")
    for field in ("user", "owner"):
        ctx.err(dev.token, "device", "forbidden", **{field: ctx.unique("intruder")})
    snap = ctx.ok(dev.token, "snapshot")
    expect_eq(snap.get("user"), dev.user, "user after refused ownership changes")
    expect_eq(snap.get("device"), label, "label after refused ownership changes")


@check("E28", "Unknown or malformed invitations are refused", needs=("admin",), spec="Enrolment")
def e28_bad_invites(ctx):
    """A redeem of an invitation the server never issued MUST fail with HTTP 403 forbidden, and a missing or
    non-string invite MUST fail with HTTP 400 invalid_request (§7.2)."""
    ctx.err(None, "redeem", "forbidden", invite=_unknown_token(), device=ctx.unique("dev"))
    ctx.err(None, "redeem", "invalid_request", device=ctx.unique("dev"))
    ctx.err(None, "redeem", "invalid_request", invite=12345, device=ctx.unique("dev"))
    ctx.err(None, "redeem", "invalid_request", invite=None, device=ctx.unique("dev"))


# --------------------------------------------------------------------------- R: registration and liveness

UNKNOWN_AGENT = "a_" + "0" * 32
UNKNOWN_MESSAGE = "m_" + "0" * 32
DEFAULT_ACTIVE_PER_DEVICE = 128  # default active registrations per device (§9.1)
SEND_KEYS = ("id", "status", "target", "expires_at", "conversation_expires_at", "correlation_version",
             "conversation_id", "in_reply_to")
SENDER_KEYS = ("id", "name", "kind", "device", "user", "device_id")
RECEIPT_KEYS = ("id", "status", "detail", "created_at", "updated_at", "expires_at", "correlation_version",
                "conversation_id", "in_reply_to")


def _expect_number(value, what):
    expect(is_number(value), "%s must be a JSON number of Unix seconds, got %r" % (what, value))


def _reregister(ctx, agent, bus="general", **extra):
    fields = {"session_key": agent.session_key, "name": agent.name, "kind": agent.kind}
    fields.update(extra)
    return ctx.ok(agent.device.token, "register", bus=bus, **fields)


def _snapshot_row(ctx, dev, agent_id, bus="general"):
    """The agent's row in bus `bus` of dev's snapshot, or None when that device is not shown it there."""
    snap = ctx.ok(dev.token, "snapshot")
    for row in snap.get("buses") or []:
        if isinstance(row, dict) and row.get("name") == bus:
            for agent in row.get("agents") or []:
                if isinstance(agent, dict) and agent.get("id") == agent_id:
                    return agent
    return None


def _listed_anywhere(snap, agent_id):
    return any(isinstance(agent, dict) and agent.get("id") == agent_id
               for row in snap.get("buses") or [] if isinstance(row, dict)
               for agent in row.get("agents") or [])


def _sent_ok(sent, what):
    expect_keys(sent, SEND_KEYS, what)
    expect(isinstance(sent["id"], str) and MESSAGE_ID.match(sent["id"]),
           "%s id must look like m_<32 hex>: %r" % (what, sent["id"]))
    expect(isinstance(sent["conversation_id"], str) and CONVERSATION_ID.match(sent["conversation_id"]),
           "%s conversation_id must look like c_<32 hex>: %r" % (what, sent["conversation_id"]))
    return sent


@check("R01", "register returns the registration's identity and state", spec="Registration and liveness")
def r01_register_result(ctx):
    """register MUST return id and agent as the same a_<32 hex> id together with name, bus, buses, an integer epoch,
    principal, status, last_seen and the hub's server_id (§9.2)."""
    dev = ctx.device()
    name, session = ctx.unique("r01"), ctx.unique("session")
    reg = ctx.ok(dev.token, "register", bus="general", session_key=session, name=name, kind="claude",
                 status="live", description="")
    expect_keys(reg, ("id", "agent", "name", "bus", "buses", "epoch", "principal", "status", "last_seen",
                      "server_id"), "register result")
    expect(isinstance(reg["id"], str) and AGENT_ID.match(reg["id"]),
           "register id must look like a_<32 hex>: %r" % reg["id"])
    expect_eq(reg["agent"], reg["id"], "register agent (the same id)")
    expect_eq(reg["name"], name, "register name")
    expect_eq(reg["bus"], "general", "register bus")
    expect_type(reg["buses"], list, "register buses")
    expect(all(isinstance(b, str) for b in reg["buses"]) and "general" in reg["buses"],
           "register buses must list the bus just joined: %r" % reg["buses"])
    expect_type(reg["epoch"], int, "register epoch")
    expect(reg["epoch"] >= 0, "register epoch must be non-negative: %r" % reg["epoch"])
    expect_eq(reg["principal"], dev.principal, "register principal (the enrolled device)")
    expect_eq(reg["status"], "live", "register status")
    _expect_number(reg["last_seen"], "register last_seen")
    expect(isinstance(reg["server_id"], str) and reg["server_id"], "register server_id must be a string")
    if dev.enrollment.get("server_id") is not None:
        expect_eq(reg["server_id"], dev.enrollment["server_id"], "register server_id (as redeem reported)")


@check("R02", "Re-registering one session keeps its id and updates its fields", spec="Registration and liveness")
def r02_idempotent(ctx):
    """Registering the same session_key again from the same device MUST return the same id and epoch, apply the new
    name, kind, status and description, and report every current bus membership in buses (§9.1, §9.2)."""
    dev = ctx.device()
    session = ctx.unique("session")
    first = ctx.ok(dev.token, "register", bus="general", session_key=session, name=ctx.unique("r02a"),
                   kind="claude", status="live", description="first")
    renamed = ctx.unique("r02b")
    second = ctx.ok(dev.token, "register", bus="general", session_key=session, name=renamed, kind="codex",
                    status="queueable", description="second")
    expect_eq(second.get("id"), first["id"], "id after re-registering the same session")
    expect_eq(second.get("epoch"), first["epoch"], "epoch after re-registering an active session")
    expect_eq(second.get("name"), renamed, "name after re-registering")
    expect_eq(second.get("status"), "queueable", "status after re-registering")
    row = _snapshot_row(ctx, dev, first["id"])
    expect(row is not None, "the re-registered agent must stay listed on general")
    expect_eq((row.get("name"), row.get("kind"), row.get("status"), row.get("description")),
              (renamed, "codex", "queueable", "second"), "snapshot (name, kind, status, description)")
    private = ctx.bus()
    ctx.grant(dev, private)
    third = ctx.ok(dev.token, "register", bus=private, session_key=session, name=renamed, kind="codex",
                   status="queueable", description="second")
    expect_eq(third.get("id"), first["id"], "id after registering the same session on another bus")
    expect_eq(sorted(third.get("buses") or []), sorted(["general", private]),
              "buses after joining a second bus (every current membership)")


@check("R03", "Agent ids are per device and session", spec="Registration and liveness")
def r03_session_scope(ctx):
    """An agent id MUST be scoped to the (device, session_key) pair: the same session_key on another device and
    another session_key on the same device each get a different id (§9.1)."""
    one, two = ctx.device(), ctx.device()
    session = ctx.unique("session")
    a = ctx.agent(one, session_key=session)
    b = ctx.agent(two, session_key=session)
    other = ctx.agent(one)
    expect(a.id != b.id, "two devices registering the same session_key must get different ids")
    expect(a.id != other.id, "two sessions of one device must get different ids")
    expect_eq(ctx.agent(one, session_key=session).id, a.id, "id when the first device registers again")


@check("R04", "kind is claude, codex or service", spec="Registration and liveness")
def r04_kind(ctx):
    """register MUST accept kind claude, codex and service and MUST refuse any other kind with HTTP 400
    invalid_request (§9.2)."""
    dev = ctx.device()
    for kind in ("claude", "codex", "service"):
        session = "service:%s" % uuid.uuid4() if kind == "service" else ctx.unique("session")
        agent = ctx.agent(dev, kind=kind, session_key=session)
        row = _snapshot_row(ctx, dev, agent.id)
        expect(row is not None and row.get("kind") == kind,
               "an agent registered with kind %s must be listed with that kind: %s" % (kind, short(row)))
    for kind in ("human", "Claude", "agent", "", 7):
        ctx.err(dev.token, "register", "invalid_request", bus="general", session_key=ctx.unique("session"),
                name=ctx.unique("r04"), kind=kind)


@check("R05", "status defaults by kind and is live, queueable or offline", spec="Registration and liveness")
def r05_status(ctx):
    """Without a status, register MUST report codex agents as queueable and claude and service agents as live; it
    MUST accept live, queueable and offline and refuse any other status with HTTP 400 invalid_request (§9.2)."""
    dev = ctx.device()
    for kind, default in (("claude", "live"), ("codex", "queueable"), ("service", "live")):
        session = "service:%s" % uuid.uuid4() if kind == "service" else ctx.unique("session")
        reg = ctx.ok(dev.token, "register", bus="general", session_key=session, name=ctx.unique("r05"), kind=kind)
        expect_eq(reg.get("status"), default, "default status of a %s registration" % kind)
    for status in ("live", "queueable", "offline"):
        reg = ctx.ok(dev.token, "register", bus="general", session_key=ctx.unique("session"),
                     name=ctx.unique("r05"), kind="claude", status=status)
        expect_eq(reg.get("status"), status, "status of a registration made with status %s" % status)
    for status in ("online", "LIVE", "busy", ""):
        ctx.err(dev.token, "register", "invalid_request", bus="general", session_key=ctx.unique("session"),
                name=ctx.unique("r05"), kind="claude", status=status)


@check("R06", "Registering on a bus needs that bus's grant", spec="Buses and membership")
def r06_bus_grant(ctx):
    """register MUST refuse with HTTP 403 forbidden on a private bus the device has no grant for and, alike, on a
    well-formed bus name that does not exist (§9.2)."""
    dev = ctx.device()
    private = ctx.bus()
    for bus in (private, ctx.unique("nobus")):
        ctx.err(dev.token, "register", "forbidden", bus=bus, session_key=ctx.unique("session"), name=ctx.unique("r06"),
                kind="claude")
    ctx.agent(dev)  # the general grant still works


@check("R07", "identify needs a general grant", spec="Registration and liveness")
def r07_identify_grant(ctx):
    """identify MUST refuse with HTTP 403 forbidden for a device that has no grant for general, while that device
    can still register on the private bus it was admitted to (§9.2)."""
    private = ctx.bus()
    dev = ctx.device(bus=private)
    ctx.err(dev.token, "identify", "forbidden", session_key=ctx.unique("session"), name=ctx.unique("r07"),
            kind="claude")
    ctx.err(dev.token, "register", "forbidden", bus="general", session_key=ctx.unique("session"),
            name=ctx.unique("r07"), kind="claude")
    agent = ctx.agent(dev, bus=private)
    expect_eq(agent.reg.get("buses"), [private], "buses of an agent registered on its private bus")


@check("R08", "identify registers without publishing", spec="Registration and liveness")
def r08_identify_unpublished(ctx):
    """identify MUST return a registration whose buses list is empty and whose id no snapshot carries, in an agent
    row or a graph edge, even after it has exchanged messages on general; it MUST keep the id the same session later
    registers with, and MUST report existing memberships when identifying a published session (§9.2, §13.2)."""
    dev, observer = ctx.device(), ctx.device()
    hidden = ctx.identify(dev)
    expect_eq(hidden.reg.get("buses"), [], "identify buses for a new session (no membership)")
    expect_type(hidden.reg.get("epoch"), int, "identify epoch")
    # Traffic both ways on general, so that a graph not limited to listed agents would show the unpublished id.
    peer = ctx.agent(observer)
    sent = ctx.ok(dev.token, "send", sender=hidden.id, target=peer.id, bus="general",
                  message="from an unpublished agent")
    ctx.ack(peer, expect_one(ctx.poll(observer, [peer]), "the published peer's poll", sent["id"]))
    reply = ctx.ok(observer.token, "reply", sender=peer.id, id=sent["id"], message="to an unpublished agent")
    ctx.ack(hidden, expect_one(ctx.poll(dev, [hidden]), "the unpublished agent's poll", reply["id"]))
    for who, snap in (("its own device", ctx.ok(dev.token, "snapshot")),
                      ("its peer's device", ctx.ok(observer.token, "snapshot")),
                      ("the operator", ctx.admin("snapshot"))):
        expect(json.dumps(hidden.id) not in json.dumps(snap),
               "an identified (unpublished) agent must not appear in the snapshot of %s, in an agent row or a graph "
               "edge" % who)
    published = _reregister(ctx, hidden)
    expect_eq(published.get("id"), hidden.id, "id when the identified session registers on general")
    expect_eq(published.get("buses"), ["general"], "buses after registering on general")
    again = ctx.ok(dev.token, "identify", session_key=hidden.session_key, name=hidden.name, kind="claude")
    expect_eq(again.get("id"), hidden.id, "id when identifying a published session")
    expect_eq(again.get("buses"), ["general"], "identify must report (and keep) the existing membership")
    expect(_snapshot_row(ctx, observer, hidden.id) is not None,
           "identify must not remove the published agent from general")


@check("R09", "Concurrent registration of one session yields one agent", spec="Registration and liveness")
def r09_concurrent_register(ctx):
    """Concurrent register calls for one (device, session_key) MUST all succeed, as far as the server answers them,
    with the same id and epoch; a server MAY shed some of them (§5.3, §9.2)."""
    dev = ctx.device()

    def prepare():
        session, name = ctx.unique("session"), ctx.unique("r09")
        body = {"op": "register", "bus": "general", "session_key": session, "name": name, "kind": "claude"}
        return None, lambda i: ctx.post_raced(body, dev.token)

    _, answered = race("concurrent registrations of one session", 12, prepare)
    for result in answered:
        expect(result.ok, "every concurrent register of one session must succeed: %s" % result.describe())
    expect_eq(len({r.json.get("id") for r in answered}), 1, "distinct ids from concurrent registrations")
    expect_eq(len({r.json.get("epoch") for r in answered}), 1, "distinct epochs from concurrent registrations")


# Device metadata that a snapshot shows only to the owning device or account (and the operator).
PRIVATE_METADATA = {"platform": "ConformanceOS", "hostname": "private-host.example.com"}


@check("R10", "Heartbeats set the status other devices see; other accounts' metadata stays private",
       spec="Registration and liveness")
def r10_heartbeat_status(ctx):
    """A heartbeat MUST set each named agent's reported status (live, queueable or offline) and refresh its
    last_seen, as other devices' snapshots show, and the agent rows a device sees of another account's agents MUST
    NOT carry device_metadata or principal (§9.3, §13.3)."""
    dev = ctx.device(user=ctx.pick_user(0), metadata=PRIVATE_METADATA)
    observer = ctx.device(user=ctx.pick_user(1), metadata=PRIVATE_METADATA)
    agent = ctx.agent(dev, status="live")
    watcher = ctx.agent(observer, status="live")
    for status in ("queueable", "offline", "live"):
        ctx.ok(dev.token, "heartbeat", agents=[{"id": agent.id, "status": status}])
        row = _snapshot_row(ctx, observer, agent.id)
        expect(row is not None, "a published agent must be listed in another device's snapshot")
        expect_keys(row, ("id", "name", "kind", "status", "last_seen", "buses", "user", "device", "device_id"),
                    "snapshot agent row")
        expect_eq((row["name"], row["user"], row["device"], row["device_id"]),
                  (agent.name, dev.user, dev.device, dev.principal), "snapshot (name, user, device, device_id)")
        expect_eq(row["status"], status, "status another device sees after a %s heartbeat" % status)
        _expect_number(row["last_seen"], "snapshot last_seen")
        expect(row["last_seen"] >= agent.reg["last_seen"], "a heartbeat must not move last_seen backwards")
    if dev.user == observer.user:
        raise Skip("the cross-account privacy clause needs two accounts (--users a,b)")
    for viewer, owner, subject in ((observer, dev, agent), (dev, observer, watcher)):
        row = _snapshot_row(ctx, viewer, subject.id)
        expect(row is not None, "%s must be listed in another account's snapshot" % subject.id)
        for member in ("device_metadata", "principal"):
            expect(row.get(member) is None,
                   "a device of account %s must not see %s on an agent of account %s: %s"
                   % (viewer.user, member, owner.user, short(row)))


@check("R11", "A heartbeat naming a foreign agent changes nothing", spec="Registration and liveness")
def r11_heartbeat_foreign(ctx):
    """A heartbeat naming an agent the device does not own (or an unknown id) MUST fail with HTTP 404 not_found and
    MUST NOT apply any entry of that request (§9.3)."""
    mine, other = ctx.device(), ctx.device()
    a = ctx.agent(mine, status="live")
    b = ctx.agent(other, status="live")
    for foreign in (b.id, UNKNOWN_AGENT):
        for entries in ([{"id": a.id, "status": "offline"}, {"id": foreign, "status": "offline"}],
                        [{"id": foreign, "status": "offline"}, {"id": a.id, "status": "offline"}]):
            ctx.err(mine.token, "heartbeat", "not_found", agents=entries)
    expect_eq((_snapshot_row(ctx, mine, a.id) or {}).get("status"), "live",
              "own agent's status after refused heartbeats (no partial effect)")
    expect_eq((_snapshot_row(ctx, mine, b.id) or {}).get("status"), "live",
              "foreign agent's status after refused heartbeats")


@check("R12", "A heartbeat with an invalid status changes nothing", spec="Registration and liveness")
def r12_heartbeat_invalid(ctx):
    """A heartbeat entry whose status is not live, queueable or offline MUST fail with HTTP 400 invalid_request
    without applying the request's other entries (§9.3)."""
    dev = ctx.device()
    a, b = ctx.agent(dev, status="live"), ctx.agent(dev, status="live")
    for bad in ("online", "LIVE", "", None):
        ctx.err(dev.token, "heartbeat", "invalid_request", agents=[{"id": a.id, "status": "offline"}, {"id": b.id,
                                                                                                       "status": bad}])
    expect_eq((_snapshot_row(ctx, dev, a.id) or {}).get("status"), "live",
              "status after refused heartbeats (no partial effect)")


@check("R13", "leave removes one bus membership", spec="Buses and membership")
def r13_leave(ctx):
    """leave MUST remove the agent from that bus (unlisted there and unreachable on it), answer {agent, bus, left:
    true}, stay idempotent, and let the same session register there again with its id (§8.6)."""
    dev = ctx.device()
    agent, sender = ctx.agent(dev), ctx.agent(dev)
    for attempt in ("first", "repeated"):
        left = ctx.ok(dev.token, "leave", agent=agent.id, bus="general")
        expect_eq((left.get("agent"), left.get("bus"), left.get("left")), (agent.id, "general", True),
                  "%s leave result (agent, bus, left)" % attempt)
    expect(_snapshot_row(ctx, dev, agent.id) is None, "an agent that left general must not be listed there")
    ctx.err(dev.token, "send", "not_found", phrase=RECIPIENT_UNAVAILABLE, sender=sender.id, target=agent.id,
            bus="general", message="after leave")
    back = _reregister(ctx, agent)
    expect_eq(back.get("id"), agent.id, "id when the session registers again after leaving")
    expect_eq(back.get("buses"), ["general"], "buses after registering again")
    expect(_snapshot_row(ctx, dev, agent.id) is not None, "a re-registered agent must be listed again")
    ctx.send(sender, agent, "after rejoining")


@check("R14", "leave is the owner's, or an administrator's", spec="Buses and membership")
def r14_leave_authority(ctx):
    """leave MUST refuse with HTTP 404 not_found for an agent another device owns, and MUST let an administrator
    remove any agent from a bus (§8.6)."""
    dev, other = ctx.device(), ctx.device()
    agent = ctx.agent(dev)
    ctx.err(other.token, "leave", "not_found", agent=agent.id, bus="general")
    expect(_snapshot_row(ctx, other, agent.id) is not None, "a refused leave must not remove the agent")
    left = ctx.admin("leave", agent=agent.id, bus="general")
    expect_eq(left.get("left"), True, "administrator leave result")
    expect(_snapshot_row(ctx, other, agent.id) is None, "an administrator's leave must remove the agent")


@check("R15", "retire is owner-only and idempotent", spec="Registration and liveness")
def r15_retire_owner(ctx):
    """retire MUST refuse with HTTP 404 not_found for any caller but the owning device (another device or an
    administrator), and MUST answer {agent, retired: true, epoch} with the same epoch when repeated (§9.5)."""
    dev, other = ctx.device(), ctx.device()
    agent = ctx.agent(dev)
    ctx.err(other.token, "retire", "not_found", agent=agent.id)
    ctx.err(ctx.admin_token, "retire", "not_found", agent=agent.id)
    ctx.err(dev.token, "retire", "not_found", agent=UNKNOWN_AGENT)
    expect(_snapshot_row(ctx, other, agent.id) is not None, "a refused retire must not retire the agent")
    first = ctx.ok(dev.token, "retire", agent=agent.id)
    expect_eq((first.get("agent"), first.get("retired")), (agent.id, True), "retire result (agent, retired)")
    expect_type(first.get("epoch"), int, "retire epoch")
    expect_eq(first["epoch"], agent.reg["epoch"] + 1, "retire epoch (registration epoch + 1)")
    again = ctx.ok(dev.token, "retire", agent=agent.id)
    expect_eq((again.get("retired"), again.get("epoch")), (True, first["epoch"]),
              "repeated retire (retired, epoch)")


@check("R16", "A retired agent is withdrawn until it registers again", spec="Registration and liveness")
def r16_retired(ctx):
    """Retiring MUST cancel the agent's pending deliveries, unlist it, refuse its sends and replies with HTTP 409
    conflict, make it unreachable (404), survive its heartbeats and polls, and keep its old conversations closed
    after it registers again (§9.5)."""
    dev, peer = ctx.device(), ctx.device()
    agent, sender = ctx.agent(dev), ctx.agent(peer)
    first = ctx.send(sender, agent, "fetched before retirement")
    ctx.ack(agent, expect_one(ctx.poll(dev, [agent]), "poll before retirement"))
    pending = ctx.send(sender, agent, "pending at retirement")
    ctx.ok(dev.token, "retire", agent=agent.id)
    expect_eq(ctx.receipt(peer, pending["id"])["status"], "cancelled", "receipt of a delivery pending at retirement")
    expect_eq(ctx.receipt(peer, first["id"])["status"], "delivered", "receipt of a delivery already acknowledged")
    expect(not _listed_anywhere(ctx.ok(peer.token, "snapshot"), agent.id), "a retired agent must be unlisted")
    ctx.err(dev.token, "send", "conflict", phrase=RETIRED, sender=agent.id, target=sender.id, bus="general",
            message="from a retired agent")
    ctx.err(dev.token, "reply", "conflict", phrase=RETIRED, sender=agent.id, id=first["id"],
            message="reply from a retired agent")
    ctx.err(peer.token, "send", "not_found", phrase=RECIPIENT_UNAVAILABLE, sender=sender.id, target=agent.id,
            bus="general", message="to a retired agent")
    other = ctx.agent(dev)
    ctx.ok(dev.token, "heartbeat", agents=[{"id": agent.id, "status": "live"}, {"id": other.id, "status": "live"}])
    expect_eq(ctx.poll(dev, [agent, other]), [], "a poll naming a retired agent (nothing to deliver)")
    expect(not _listed_anywhere(ctx.ok(peer.token, "snapshot"), agent.id),
           "a heartbeat must not bring a retired agent back")
    ctx.err(dev.token, "send", "conflict", phrase=RETIRED, sender=agent.id, target=sender.id, bus="general",
            message="still retired")
    back = _reregister(ctx, agent)
    expect_eq(back.get("id"), agent.id, "id when the retired session registers again")
    ctx.err(dev.token, "reply", "not_found", phrase=CONVERSATION_OVER, sender=agent.id, id=first["id"],
            message="into a conversation closed by retirement")
    ctx.send(agent, sender, "new conversation after reactivation")


@check("R17", "Epochs rise by one at each retirement and reactivation", spec="Registration and liveness")
def r17_epochs(ctx):
    """A registration's integer epoch MUST stay unchanged on re-registration, rise by exactly one at retirement and
    again at reactivation (through register or identify), keep the same id throughout, and never decrease (§9.1)."""
    dev = ctx.device()
    session, name = ctx.unique("session"), ctx.unique("r17")
    fields = {"session_key": session, "name": name, "kind": "claude"}
    seen = []

    def note(result, what):
        expect_type(result.get("epoch"), int, what + " epoch")
        if seen:
            expect(result["epoch"] >= seen[-1], "%s epoch %d is below an earlier %d" % (what, result["epoch"],
                                                                                        seen[-1]))
        seen.append(result["epoch"])
        return result["epoch"]

    first = ctx.ok(dev.token, "register", bus="general", **fields)
    base = note(first, "first registration")
    expect_eq(note(ctx.ok(dev.token, "register", bus="general", **fields), "re-registration"), base,
              "epoch after re-registering an active session")
    expect_eq(note(ctx.ok(dev.token, "retire", agent=first["id"]), "retire"), base + 1, "epoch after retire")
    expect_eq(note(ctx.ok(dev.token, "retire", agent=first["id"]), "repeated retire"), base + 1,
              "epoch after a repeated retire")
    back = ctx.ok(dev.token, "register", bus="general", **fields)
    expect_eq((back.get("id"), note(back, "reactivation")), (first["id"], base + 2),
              "(id, epoch) after reactivating through register")
    same = ctx.ok(dev.token, "identify", **fields)
    expect_eq((same.get("id"), note(same, "identify")), (first["id"], base + 2),
              "(id, epoch) when identifying the active session")
    expect_eq(note(ctx.ok(dev.token, "retire", agent=first["id"]), "second retire"), base + 3,
              "epoch after the second retire")
    hidden = ctx.ok(dev.token, "identify", **fields)
    expect_eq((hidden.get("id"), note(hidden, "reactivation by identify")), (first["id"], base + 4),
              "(id, epoch) after reactivating through identify")
    expect_eq(hidden.get("buses"), [], "buses after reactivating through identify (retirement left every bus)")


@check("R18", "Ambiguous names refuse; ids always work", spec="Messaging")
def r18_ambiguous(ctx):
    """A send whose target names two agents on the bus MUST fail with HTTP 409 ambiguous and send nothing, while the
    same agents stay reachable by id and a unique name resolves to its agent's id (§10.3)."""
    one, two = ctx.device(), ctx.device()
    name = ctx.unique("twin")
    a, b = ctx.agent(one, name=name), ctx.agent(two, name=name)
    sender = ctx.agent(one)
    ctx.err(one.token, "send", "ambiguous", phrase=AMBIGUOUS, sender=sender.id, target=name, bus="general",
            message="to a shared name")
    expect_eq(ctx.poll(one, [a]) + ctx.poll(two, [b]), [], "deliveries after an ambiguous send")
    for agent in (a, b):
        expect_eq(ctx.send(sender, agent, "by id").get("target"), agent.id, "send target when addressed by id")
    unique = ctx.agent(two)
    by_name = ctx.ok(one.token, "send", sender=sender.id, target=unique.name, bus="general", message="by name")
    expect_eq(by_name.get("target"), unique.id, "send target when addressed by a unique name")


@check("R19", "Names and descriptions round-trip byte-exactly", spec="Registration and liveness")
def r19_unicode_names(ctx):
    """A name of up to 128 UTF-8 bytes and a description, both with CJK, emoji and combining marks, MUST be stored
    and returned exactly (register, snapshot and the envelope's sender.name), with no normalization (§9.2, §10.7)."""
    dev = ctx.device()
    name = utf8_text(ctx.unique("r19") + "-", "\u540d\U0001f98ae\u0301", 128)
    description = ("\u63cf\u8ff0 \u00b7 \u00e9moji \U0001f44d\U0001f3fd \u00b7 a\u0308o\u0302\u0323 \u00b7 "
                   "\u05e2\u05d1\u05e8\u05d9\u05ea")
    agent = ctx.agent(dev, name=name, description=description)
    expect_eq(agent.reg.get("name"), name, "register name (exact code points)")
    row = _snapshot_row(ctx, dev, agent.id)
    expect(row is not None, "the agent must be listed")
    expect_eq((row.get("name"), row.get("description")), (name, description), "snapshot (name, description)")
    target = ctx.agent(dev)
    ctx.send(agent, target, "from a non-ASCII name")
    envelope = expect_one(ctx.poll(dev, [target]), "poll")
    expect_eq(envelope.get("sender", {}).get("name"), name, "envelope sender.name")
    ctx.ack(target, envelope)


@check("R20", "A device can hold at least 128 active registrations", spec="Limits")
def r20_quota(ctx):
    """A device MUST be able to hold 128 active registrations and name all of them in one heartbeat and one
    poll_device; a server MAY allow more, and a new registration beyond its limit MUST be refused with HTTP 429 limit
    while the device's existing sessions still re-register (§9.1, §9.3, §10.5, §15)."""
    dev = ctx.device()
    published = ctx.agent(dev, kind="codex")
    agents = [published] + [ctx.identify(dev, kind="codex") for _ in range(DEFAULT_ACTIVE_PER_DEVICE - 1)]
    ids = [a.id for a in agents]
    expect_eq(len(set(ids)), DEFAULT_ACTIVE_PER_DEVICE, "distinct ids for 128 sessions")
    ctx.ok(dev.token, "heartbeat", agents=[{"id": ident, "status": "queueable"} for ident in ids])
    expect_eq(ctx.poll(dev, ids), [], "a poll_device naming all 128 registrations")
    for op, fields in (("register", {"bus": "general"}), ("identify", {})):
        resp = ctx.call(dev.token, op, session_key=ctx.unique("session"), name=ctx.unique("r20"), kind="codex",
                        **fields)
        if resp.ok:
            continue  # this server allows more than 128 active registrations per device
        expect_refused(resp, "limit", what="a %s beyond the active-registration limit" % op)
        expect_eq(_reregister(ctx, published).get("id"), published.id,
                  "an existing session re-registering at the limit")


@check("R21", "A reported status counts for at least 45 s", needs=("clock",), spec="Registration and liveness")
def r21_liveness(ctx):
    """Other devices MUST see an agent with its reported status while its last registration or heartbeat is at most
    45 s old; a server SHOULD show it offline once that report is older than 45 s, until the next heartbeat. The
    clock advances relative to the last_seen and ts the server reports (§9.4, §16.3)."""
    dev, observer = ctx.device(), ctx.device()
    agent = ctx.agent(dev, status="live")
    _expect_number(agent.reg.get("last_seen"), "register last_seen")

    def seen(what):
        row = _snapshot_row(ctx, observer, agent.id)
        expect(row is not None, "the agent must stay listed (%s)" % what)
        return row.get("status")

    def report(status):
        result = ctx.ok(dev.token, "heartbeat", agents=[{"id": agent.id, "status": status}])
        _expect_number(result.get("ts"), "heartbeat ts")
        return result["ts"]

    expect_eq(seen("just registered"), "live", "status just after registering")
    ctx.clock.advance_to(agent.reg["last_seen"] + LIVE_TTL - 2)
    expect_eq(seen("43 s"), "live", "status 43 s after registering")
    ctx.clock.advance_to(agent.reg["last_seen"] + LIVE_TTL + 1)
    should(seen("46 s") == "offline", "46 s after registering without a heartbeat the status SHOULD show offline")
    report("live")
    expect_eq(seen("after a heartbeat"), "live", "status after a heartbeat")
    for _ in range(2):
        ts = report("queueable")
        ctx.clock.advance_to(ts + 30)
        expect_eq(seen("30 s after a heartbeat"), "queueable", "status 30 s after a queueable heartbeat")
    ctx.clock.advance_to(ts + LIVE_TTL - 2)
    expect_eq(seen("43 s after the last heartbeat"), "queueable", "status 43 s after the last heartbeat")
    ctx.clock.advance_to(ts + LIVE_TTL + 1)
    should(seen("46 s after the last heartbeat") == "offline",
           "46 s after the last heartbeat the status SHOULD show offline")


@check("R22", "A second device of the same account cannot act for the first device's agents",
       spec="Registration and liveness")
def r22_device_ownership(ctx):
    """An agent belongs to the device that registered it, not to that device's account: another device of the same
    account MUST get 404 not_found when it polls, acknowledges for, replies or sends as, heartbeats, leaves or
    retires the first device's agent, and none of those attempts may take effect, while the first device still can
    (§1.2, §5.2, §9.1)."""
    account = ctx.pick_user(0)
    first, second = ctx.device(user=account), ctx.device(user=account)
    expect_eq((first.enrollment.get("user"), second.enrollment.get("user")), (account, account),
              "the account redeem reports for two devices invited for %s" % account)
    mine = ctx.agent(first, status="live")
    peer = ctx.agent(second, status="live")
    sent = ctx.send(peer, mine, "to the first device's agent")
    ctx.err(second.token, "poll_device", "not_found", phrase=AGENT_UNAVAILABLE, agents=[mine.id])
    ctx.err(second.token, "poll", "not_found", phrase=AGENT_UNAVAILABLE, agent=mine.id)
    envelope = expect_one(ctx.poll(first, [mine]), "the owning device's poll", sent["id"])
    for op, fields in (("ack", {"agent": mine.id, "id": envelope["id"], "lease": envelope["lease"],
                                "status": "delivered", "detail": ""}),
                       ("reply", {"sender": mine.id, "id": sent["id"], "message": "a reply as another device's agent"}),
                       ("send", {"sender": mine.id, "target": peer.id, "bus": "general",
                                 "message": "a send as another device's agent"}),
                       ("heartbeat", {"agents": [{"id": mine.id, "status": "offline"}]}),
                       ("leave", {"agent": mine.id, "bus": "general"}),
                       ("retire", {"agent": mine.id})):
        ctx.err(second.token, op, "not_found", phrase=AGENT_UNAVAILABLE, **fields)
    expect_eq(ctx.receipt(first, sent["id"])["status"], "leased", "the message's status after the refused attempts")
    row = _snapshot_row(ctx, first, mine.id)
    expect(row is not None, "the first device's agent must still be listed on general after the refused attempts")
    expect_eq(row.get("status"), "live", "its status after the refused heartbeat")
    expect_eq(ctx.poll(second, [peer]), [], "deliveries to the second device's agent after the refused reply and send")
    ctx.ack(mine, envelope)
    reply = ctx.ok(first.token, "reply", sender=mine.id, id=sent["id"], message="the owning device's reply")
    expect_one(ctx.poll(second, [peer]), "the owning device's reply", reply["id"])
    expect_eq(ctx.ok(first.token, "retire", agent=mine.id).get("retired"), True, "retire by the owning device")


# --------------------------------------------------------------------------- M: messaging and receipts


@check("M01", "send, poll_device, ack and receipt: the happy path", spec="Messaging")
def m01_happy_path(ctx):
    """A sent message MUST be handed to the target's device by poll_device exactly as sent, an ack MUST settle it as
    delivered with its detail, and the sender's receipt MUST follow accepted, leased, delivered
    (§10.3, §10.5, §10.8, §11)."""
    sdev, tdev = ctx.device(), ctx.device()
    sender, target = ctx.agent(sdev), ctx.agent(tdev)
    text = "hello %s" % ctx.run_id
    sent = _sent_ok(ctx.send(sender, target, text), "send result")
    expect_eq(ctx.receipt(sdev, sent["id"])["status"], "accepted", "receipt status before any poll")
    envelope = expect_one(ctx.poll(tdev, [target]), "poll_device")
    expect_eq((envelope.get("id"), envelope.get("message")), (sent["id"], text), "envelope (id, message)")
    expect_eq(ctx.receipt(sdev, sent["id"])["status"], "leased", "receipt status once handed out")
    acked = ctx.ack(target, envelope, "delivered", "written to the session")
    expect_eq((acked.get("id"), acked.get("status")), (sent["id"], "delivered"), "ack result (id, status)")
    receipt = ctx.receipt(sdev, sent["id"])
    expect_eq((receipt["status"], receipt.get("detail")), ("delivered", "written to the session"),
              "receipt (status, detail) after the ack")
    expect_eq(ctx.poll(tdev, [target]), [], "poll after the only message was acknowledged")


@check("M02", "send returns the message's receipt fields", spec="Messaging")
def m02_send_result(ctx):
    """send MUST return an m_<32 hex> id, status accepted, the resolved target id, expires_at equal to
    conversation_expires_at at the send time plus 86400 s, integer correlation_version 1, a new c_<32 hex>
    conversation_id and in_reply_to null (§10.3)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    sent = _sent_ok(ctx.send(sender, target, "m02"), "send result")
    expect_eq(sent["status"], "accepted", "send status")
    expect_eq(sent["target"], target.id, "send target")
    _expect_number(sent["expires_at"], "send expires_at")
    expect_near(sent["conversation_expires_at"], sent["expires_at"], 0.001,
                "send conversation_expires_at (= expires_at)")
    expect_type(sent["correlation_version"], int, "send correlation_version")
    expect_eq(sent["correlation_version"], 1, "send correlation_version")
    expect(sent["in_reply_to"] is None, "send in_reply_to must be null: %r" % sent["in_reply_to"])
    envelope = expect_one(ctx.poll(dev, [target]), "poll_device")
    expect_near(sent["conversation_expires_at"], envelope["created_at"] + DAY, 1.0,
                "conversation_expires_at (send time + 86400 s)")
    expect(sent["conversation_expires_at"] >= sender.reg["last_seen"] + DAY - 1.0,
           "conversation_expires_at must be at least 24 h after the sender registered")
    ctx.ack(target, envelope)
    other = _sent_ok(ctx.send(sender, target, "m02 again"), "second send result")
    expect(other["conversation_id"] != sent["conversation_id"] and other["id"] != sent["id"],
           "each send must open a new conversation with a new message id")


@check("M03", "The delivery envelope carries every field clients read", spec="Messaging")
def m03_envelope(ctx):
    """Each poll_device envelope MUST carry id (m_<32 hex>), sender {id, name, kind, device, user, device_id},
    target, bus, message, created_at, expires_at, a lease of at most 128 characters, reply_to equal to id,
    conversation_expires_at, integer correlation_version 1, conversation_id and in_reply_to, with no human or
    service-fence markers on an agent message (§10.7)."""
    sdev, tdev = ctx.device(), ctx.device()
    sender = ctx.agent(sdev, kind="codex", status="queueable")
    target = ctx.agent(tdev)
    text = "envelope %s" % ctx.run_id
    sent = _sent_ok(ctx.send(sender, target, text), "send result")
    envelope = expect_one(ctx.poll(tdev, [target]), "poll_device")
    expect_keys(envelope, ENVELOPE_KEYS, "envelope")
    expect_eq(envelope["id"], sent["id"], "envelope id")
    expect_keys(envelope["sender"], SENDER_KEYS, "envelope sender")
    expect_eq({key: envelope["sender"][key] for key in SENDER_KEYS},
              {"id": sender.id, "name": sender.name, "kind": "codex", "device": sdev.device, "user": sdev.user,
               "device_id": sdev.principal}, "envelope sender")
    expect_eq((envelope["target"], envelope["bus"], envelope["message"]), (target.id, "general", text),
              "envelope (target, bus, message)")
    _expect_number(envelope["created_at"], "envelope created_at")
    expect_near(envelope["expires_at"], sent["expires_at"], 0.001, "envelope expires_at (as the send reported)")
    expect(isinstance(envelope["lease"], str) and 0 < len(envelope["lease"]) <= 128,
           "envelope lease must be a string of 1 to 128 characters: %r" % envelope["lease"])
    expect_eq(envelope["reply_to"], envelope["id"], "envelope reply_to (= id)")
    expect_near(envelope["conversation_expires_at"], envelope["expires_at"], 0.001,
                "envelope conversation_expires_at (= expires_at for a new conversation)")
    expect_type(envelope["correlation_version"], int, "envelope correlation_version")
    expect_eq(envelope["correlation_version"], 1, "envelope correlation_version")
    expect_eq(envelope["conversation_id"], sent["conversation_id"], "envelope conversation_id")
    expect(envelope["in_reply_to"] is None, "envelope in_reply_to must be null for a new message")
    expect(envelope.get("protocol") is None and "sender_type" not in envelope and "chat" not in envelope,
           "an unfenced agent message must carry no protocol, sender_type or chat marker: %s" % short(envelope))
    ctx.ack(target, envelope)


@check("M04", "Unfenced sends are never deduplicated, whatever request_id they carry", spec="Messaging")
def m04_no_content_dedup(ctx):
    """Two identical sends MUST create two messages delivered in order, and so MUST two identical sends between
    unfenced agents that carry the same request_id: the request_id is accepted and ignored (§10.3)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    first = ctx.send(sender, target, "same words")
    second = ctx.send(sender, target, "same words")
    expect(first["id"] != second["id"], "identical sends must create distinct messages")
    key = str(uuid.uuid4())
    keyed = [_sent_ok(ctx.send(sender, target, "with a request id", request_id=key), "keyed send %d" % n)
             for n in (1, 2)]
    expect(keyed[0]["id"] != keyed[1]["id"],
           "two unfenced sends with the same request_id must be two messages, not a replay: %s" % keyed[0]["id"])
    for expected in (first["id"], second["id"], keyed[0]["id"], keyed[1]["id"]):
        envelope = expect_one(ctx.poll(dev, [target]), "poll_device")
        expect_eq(envelope["id"], expected, "delivery order of identical and keyed sends")
        ctx.ack(target, envelope)
    expect_eq(ctx.poll(dev, [target]), [], "deliveries after the four sends")


@check("M05", "Clients cannot set correlation fields on send", spec="Messaging")
def m05_correlation_fields(ctx):
    """send MUST refuse a request carrying conversation_id, in_reply_to or correlation_version with HTTP 400
    invalid_request and queue nothing (§10.3)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    for field, value in (("conversation_id", "c_" + "1" * 32), ("in_reply_to", "m_" + "1" * 32),
                         ("correlation_version", 1)):
        ctx.err(dev.token, "send", "invalid_request", sender=sender.id, target=target.id, bus="general",
                message="forged correlation", **{field: value})
    expect_eq(ctx.poll(dev, [target]), [], "deliveries after refused sends")


@check("M06", "Messages are 1 to 32768 UTF-8 bytes", spec="Limits")
def m06_message_bounds(ctx):
    """send MUST accept a message of exactly 32768 UTF-8 bytes (ASCII or multi-byte) and deliver it byte-exactly,
    and MUST refuse one byte more, an empty or blank message, or one containing NUL with HTTP 400 invalid_request
    (§2.3, §10.3)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    for text in ("a" * MAX_MESSAGE, "\u00e9" * (MAX_MESSAGE // 2), "lines\nand\r\n\ttabs"):
        sent = ctx.send(sender, target, text)
        envelope = expect_one(ctx.poll(dev, [target]), "poll_device")
        expect(envelope["id"] == sent["id"] and envelope["message"] == text,
               "a %d-byte message must be delivered byte-exactly" % len(text.encode("utf-8")))
        ctx.ack(target, envelope)
    for text in ("a" * (MAX_MESSAGE + 1), "\u00e9" * (MAX_MESSAGE // 2) + "a", "", "  \n\t ", "a\x00b"):
        ctx.err(dev.token, "send", "invalid_request", phrase=MESSAGE_BOUNDS, sender=sender.id, target=target.id,
                bus="general", message=text)
    ctx.err(dev.token, "send", "invalid_request", sender=sender.id, target=target.id, bus="general", message=["not",
                                                                                                              "text"])
    expect_eq(ctx.poll(dev, [target]), [], "deliveries after refused sends")


@check("M07", "Non-ASCII messages round-trip byte-exactly", spec="Messaging")
def m07_unicode_messages(ctx):
    """A 32 KiB CJK message and a message with emoji, ZWJ sequences, flags, combining marks and right-to-left
    scripts MUST reach the recipient byte-exactly (§10.3, §10.7)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    cjk = utf8_text("", "\u6f22\u5b57\u304b\u306a\u30ab\u30ca\ud55c\uae00\u4e2d\u6587", MAX_MESSAGE)
    mixed = ("emoji \U0001f600\U0001f44d\U0001f3fd\U0001f1fa\U0001f1f3\U0001f468\u200d\U0001f469\u200d\U0001f467 "
             "\u00b7 combining e\u0301 a\u0308 o\u0302\u0323 \u00b7 \u05e2\u05d1\u05e8\u05d9\u05ea "
             "\u0627\u0644\u0639\u0631\u0628\u064a\u0629 \u0939\u093f\u0928\u094d\u0926\u0940")
    for text in (cjk, mixed):
        sent = ctx.send(sender, target, text)
        envelope = expect_one(ctx.poll(dev, [target]), "poll_device")
        expect_eq(envelope["id"], sent["id"], "delivered message id")
        expect(envelope["message"] == text and envelope["message"].encode("utf-8") == text.encode("utf-8"),
               "a %d-byte non-ASCII message must arrive byte-exactly" % len(text.encode("utf-8")))
        ctx.ack(target, envelope)


@check("M08", "poll_device hands out at most 32 messages", spec="Messaging")
def m08_poll_limit(ctx):
    """poll_device MUST return at most 32 messages, only for the agents it names, and successive polls MUST hand out
    every pending message exactly once (§10.5)."""
    dev = ctx.device()
    sender = ctx.agent(dev)
    targets = [ctx.agent(dev) for _ in range(POLL_LIMIT + 1)]
    expected = {ctx.send(sender, t, "m08")["id"]: t.id for t in targets}
    requested = {t.id for t in targets}
    seen = {}
    for _ in range(len(targets)):
        batch = ctx.poll(dev, targets)
        expect(len(batch) <= POLL_LIMIT, "poll_device returned %d messages; the limit is %d"
               % (len(batch), POLL_LIMIT))
        for envelope in batch:
            expect(envelope.get("target") in requested, "poll_device returned an unrequested target %r"
                   % envelope.get("target"))
            expect(envelope["id"] not in seen, "message %s was handed out twice" % envelope["id"])
            expect_eq(envelope["target"], expected.get(envelope["id"]), "target of message %s" % envelope["id"])
            seen[envelope["id"]] = envelope
        if len(seen) == len(expected) or not batch:
            break
    expect_eq(sorted(seen), sorted(expected), "messages handed out by successive polls")


@check("M09", "One message per target at a time, in send order", spec="Messaging")
def m09_fifo(ctx):
    """poll_device MUST hand out at most one message per target per call and none while that target's earlier
    message is leased, so each target receives its messages one at a time in send order (§10.2)."""
    dev = ctx.device()
    sender, target, second = ctx.agent(dev), ctx.agent(dev), ctx.agent(dev)
    order = [ctx.send(sender, target, "fifo %d" % i)["id"] for i in range(3)]
    other = ctx.send(sender, second, "other target")["id"]
    batch = ctx.poll(dev, [target, second])
    expect_eq(sorted(e["id"] for e in batch), sorted([order[0], other]),
              "first poll: the head message of each target")
    heads = {e["target"]: e for e in batch}
    expect_eq(ctx.poll(dev, [target, second]), [], "poll while every head is leased")
    ctx.ack(second, heads[second.id])
    envelope = heads[target.id]
    for index in range(1, 3):
        ctx.ack(target, envelope)
        envelope = expect_one(ctx.poll(dev, [target, second]), "poll after acknowledging message %d" % index)
        expect_eq(envelope["id"], order[index], "message handed out after acknowledging message %d" % index)
    ctx.ack(target, envelope)
    expect_eq(ctx.poll(dev, [target, second]), [], "poll after the queue drained")


@check("M10", "poll hands out one message for one agent", spec="Messaging")
def m10_single_poll(ctx):
    """The single-agent poll op MUST hand out at most one message, the target's head of line, in the same envelope
    as poll_device, and MUST refuse an agent the device does not own with HTTP 404 not_found (§10.6)."""
    dev, other = ctx.device(), ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    first, second = ctx.send(sender, target, "one"), ctx.send(sender, target, "two")
    ctx.err(other.token, "poll", "not_found", agent=target.id)
    result = ctx.ok(dev.token, "poll", agent=target.id)
    expect_type(result.get("messages"), list, "poll messages")
    envelope = expect_one(result["messages"], "poll")
    expect_keys(envelope, ENVELOPE_KEYS, "poll envelope")
    expect_eq((envelope["id"], envelope["target"]), (first["id"], target.id), "poll envelope (id, target)")
    expect_eq(ctx.ok(dev.token, "poll", agent=target.id).get("messages"), [], "poll while the head is leased")
    ctx.ack(target, envelope)
    envelope = expect_one(ctx.ok(dev.token, "poll", agent=target.id).get("messages") or [], "poll after the ack")
    expect_eq(envelope["id"], second["id"], "poll after acknowledging the head")
    ctx.ack(target, envelope)


def _lease_seconds(result, what):
    """The lease length a poll reports: a number of at least 60 seconds (§10.2, §10.5)."""
    value = result.get("lease_seconds")
    expect(is_number(value) and value >= LEASE_TTL, "%s lease_seconds must be a number of at least %d, got %r"
           % (what, LEASE_TTL, value))
    return value


@check("M11", "Leases last at least 60 s and keep a message out of later polls", spec="Messaging")
def m11_lease(ctx):
    """poll_device MUST report lease_seconds of at least 60 and issue each handed-out message a fresh lease, and MUST
    NOT hand a leased message out again before its lease ends (§10.2, §10.5)."""
    dev = ctx.device()
    sender, one, two = ctx.agent(dev), ctx.agent(dev), ctx.agent(dev)
    ctx.send(sender, one, "lease one")
    ctx.send(sender, two, "lease two")
    result = ctx.ok(dev.token, "poll_device", agents=[one.id, two.id])
    lease_seconds = _lease_seconds(result, "poll_device")
    leases = [e.get("lease") for e in result.get("messages") or []]
    expect_eq(len(leases), 2, "messages handed out to two targets")
    expect(all(isinstance(lease, str) and 0 < len(lease) <= 128 for lease in leases) and leases[0] != leases[1],
           "each handed-out message needs its own lease string of 1 to 128 characters: %r" % leases)
    for _ in range(3):
        again = ctx.ok(dev.token, "poll_device", agents=[one.id, two.id])
        expect_eq(again.get("messages"), [], "poll_device while both messages are leased")
        expect_eq(again.get("lease_seconds"), lease_seconds, "lease_seconds of an empty poll")


@check("M12", "The ack matrix", spec="Messaging")
def m12_ack_matrix(ctx):
    """ack MUST accept delivered, queued and failed (receipts then show them), return 200 again for the same status,
    refuse another status with HTTP 409 conflict, an unknown status or a missing lease with 400 invalid_request, and
    a wrong lease, wrong agent, unpolled or unknown message, or another device with 404 not_found (§10.8)."""
    dev, other = ctx.device(), ctx.device()
    sender = ctx.agent(dev)
    unpolled_target = ctx.agent(dev)
    unpolled = ctx.send(sender, unpolled_target, "never polled")
    ctx.err(dev.token, "ack", "not_found", agent=unpolled_target.id, id=unpolled["id"], lease="0" * 24,
            status="delivered")
    for status, different in (("delivered", "failed"), ("queued", "delivered"), ("failed", "queued")):
        target = ctx.agent(dev)
        sent = ctx.send(sender, target, "ack %s" % status)
        envelope = expect_one(ctx.poll(dev, [target]), "poll_device")
        fields = {"agent": target.id, "id": envelope["id"], "lease": envelope["lease"]}
        for bad in ("accepted", "leased", "expired", "cancelled", "done", "DELIVERED", ""):
            ctx.err(dev.token, "ack", "invalid_request", status=bad, **fields)
        ctx.err(dev.token, "ack", "invalid_request", status=status, agent=target.id, id=envelope["id"])
        ctx.err(dev.token, "ack", "not_found", status=status, **dict(fields, lease="0" * 24))
        ctx.err(dev.token, "ack", "not_found", status=status, **dict(fields, agent=sender.id))
        ctx.err(dev.token, "ack", "not_found", status=status, **dict(fields, id=UNKNOWN_MESSAGE))
        ctx.err(other.token, "ack", "not_found", status=status, **fields)
        expect_eq(ctx.receipt(dev, sent["id"])["status"], "leased", "receipt after refused acks")
        result = ctx.ok(dev.token, "ack", status=status, detail="first", **fields)
        expect_eq((result.get("id"), result.get("status")), (sent["id"], status), "ack result (id, status)")
        ctx.ok(dev.token, "ack", status=status, detail="first", **fields)
        ctx.err(dev.token, "ack", "conflict", status=different, **fields)
        expect_eq(ctx.receipt(dev, sent["id"])["status"], status, "receipt after acknowledging %s" % status)


@check("M13", "poll_device refuses foreign agents without leasing anything", spec="Messaging")
def m13_poll_ownership(ctx):
    """poll_device naming any agent the device does not own (or an unknown id) MUST fail with HTTP 404 not_found and
    lease nothing for the agents it does own (§10.5)."""
    dev, other = ctx.device(), ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    foreign = ctx.agent(other)
    sent = ctx.send(sender, target, "m13")
    for agents in ([target.id, foreign.id], [foreign.id, target.id], [target.id, UNKNOWN_AGENT]):
        ctx.err(dev.token, "poll_device", "not_found", agents=agents)
    expect_eq(ctx.receipt(dev, sent["id"])["status"], "accepted", "receipt after refused polls (nothing leased)")
    expect_eq(expect_one(ctx.poll(dev, [target]), "poll_device")["id"], sent["id"], "the message after refused polls")


@check("M14", "Replies: recipient only, after fetch, same conversation and deadline", spec="Messaging")
def m14_reply_rules(ctx):
    """reply MUST be accepted only from the recipient's own device once it fetched the message (otherwise HTTP 404),
    MUST refuse destination or correlation fields with 400, and MUST reach the original sender in the same
    conversation with in_reply_to set and the original conversation_expires_at, also for a reply to a reply (§10.4)."""
    sdev, tdev, third = ctx.device(), ctx.device(), ctx.device()
    sender, target, neighbour = ctx.agent(sdev), ctx.agent(tdev), ctx.agent(tdev)
    stranger = ctx.agent(third)
    sent = _sent_ok(ctx.send(sender, target, "question"), "send result")
    ctx.err(tdev.token, "reply", "not_found", phrase=NO_CONVERSATION, sender=target.id, id=sent["id"],
            message="before fetching")
    envelope = expect_one(ctx.poll(tdev, [target]), "poll_device")
    for dev, agent in ((sdev, sender), (tdev, neighbour), (third, stranger)):
        ctx.err(dev.token, "reply", "not_found", phrase=NO_CONVERSATION, sender=agent.id, id=sent["id"],
                message="not the recipient")
    ctx.err(third.token, "reply", "not_found", phrase=AGENT_UNAVAILABLE, sender=target.id, id=sent["id"],
            message="from a device that does not own the recipient")
    for field, value in (("target", sender.id), ("bus", "general"), ("conversation", sent["conversation_id"]),
                         ("conversation_id", sent["conversation_id"]), ("in_reply_to", sent["id"]),
                         ("correlation_version", 1)):
        ctx.err(tdev.token, "reply", "invalid_request", sender=target.id, id=sent["id"], message="fixed fields",
                **{field: value})
    reply = _sent_ok(ctx.ok(tdev.token, "reply", sender=target.id, id=sent["id"], message="answer"), "reply result")
    expect(reply["id"] != sent["id"], "a reply must be a new message")
    expect_eq((reply["status"], reply["target"], reply["conversation_id"], reply["in_reply_to"]),
              ("accepted", sender.id, sent["conversation_id"], sent["id"]),
              "reply (status, target, conversation_id, in_reply_to)")
    expect_near(reply["conversation_expires_at"], sent["conversation_expires_at"], 0.001,
                "reply conversation_expires_at (the original deadline)")
    expect_near(reply["expires_at"], sent["conversation_expires_at"], 0.001, "reply expires_at (the original deadline)")
    expect_eq(reply["correlation_version"], 1, "reply correlation_version")
    back = expect_one(ctx.poll(sdev, [sender]), "the original sender's poll")
    expect_eq((back["id"], back["message"], back["in_reply_to"], back["conversation_id"], back["reply_to"],
               back["sender"]["id"], back["target"]),
              (reply["id"], "answer", sent["id"], sent["conversation_id"], reply["id"], target.id, sender.id),
              "reply envelope (id, message, in_reply_to, conversation_id, reply_to, sender.id, target)")
    expect_near(back["conversation_expires_at"], sent["conversation_expires_at"], 0.001,
                "reply envelope conversation_expires_at")
    ctx.ack(sender, back)
    followup = ctx.ok(sdev.token, "reply", sender=sender.id, id=reply["id"], message="follow-up")
    expect_eq((followup.get("target"), followup.get("conversation_id"), followup.get("in_reply_to")),
              (target.id, sent["conversation_id"], reply["id"]), "reply to a reply (target, conversation, parent)")
    expect_near(followup.get("conversation_expires_at"), sent["conversation_expires_at"], 0.001,
                "reply-to-reply conversation_expires_at")
    ctx.ack(target, envelope, "delivered")
    ctx.ok(tdev.token, "reply", sender=target.id, id=sent["id"], message="after acknowledging")
    failed_target = ctx.agent(tdev)
    dropped = ctx.send(sender, failed_target, "will fail")
    ctx.ack(failed_target, expect_one(ctx.poll(tdev, [failed_target]), "poll"), "failed", "not taken")
    ctx.err(tdev.token, "reply", "not_found", phrase=NO_CONVERSATION, sender=failed_target.id, id=dropped["id"],
            message="after failing it")


@check("M15", "Reply request_id makes a reply idempotent", spec="Messaging")
def m15_reply_request_id(ctx):
    """A reply repeated with the same request_id and message MUST return the stored result without sending again,
    the same request_id with a different message MUST fail with HTTP 409 conflict, and replies without a request_id
    MUST each send a new message (§10.4)."""
    sdev, tdev = ctx.device(), ctx.device()
    sender, target = ctx.agent(sdev), ctx.agent(tdev)
    sent = ctx.send(sender, target, "question")
    ctx.ack(target, expect_one(ctx.poll(tdev, [target]), "poll_device"))
    key = "service:" + hashlib.sha256(("%s|%s" % (ctx.run_id, sent["id"])).encode("ascii")).hexdigest()
    first = _sent_ok(ctx.ok(tdev.token, "reply", sender=target.id, id=sent["id"], message="answer", request_id=key),
                     "reply result")
    again = ctx.ok(tdev.token, "reply", sender=target.id, id=sent["id"], message="answer", request_id=key)
    expect_eq({k: again.get(k) for k in SEND_KEYS}, {k: first[k] for k in SEND_KEYS},
              "a replayed reply (the stored result)")
    ctx.err(tdev.token, "reply", "conflict", phrase=REQUEST_REUSED, sender=target.id, id=sent["id"],
            message="different answer", request_id=key)
    delivered = expect_one(ctx.poll(sdev, [sender]), "the original sender's poll")
    expect_eq(delivered["id"], first["id"], "the delivered reply")
    ctx.ack(sender, delivered)
    expect_eq(ctx.poll(sdev, [sender]), [], "deliveries after a replay (the reply is sent once)")
    unicode_key = "r\u00e9ponse-\u2460-\U0001f600-e\u0301"
    second = ctx.ok(tdev.token, "reply", sender=target.id, id=sent["id"], message="second", request_id=unicode_key)
    expect(second.get("id") not in (None, first["id"]), "a new request_id must send a new reply")
    expect_eq(ctx.ok(tdev.token, "reply", sender=target.id, id=sent["id"], message="second",
                     request_id=unicode_key).get("id"), second["id"], "replay of a non-ASCII request_id")
    plain = [ctx.ok(tdev.token, "reply", sender=target.id, id=sent["id"], message="same text").get("id")
             for _ in range(2)]
    expect(plain[0] != plain[1], "replies without a request_id must each send a new message")


@check("M16", "An unpublished sender can start a conversation on general", spec="Messaging")
def m16_unpublished_sender(ctx):
    """An identified but unpublished agent of a general-admitted device MUST be able to send on general and receive
    the replies, while no one can start a conversation with it (HTTP 404) (§8.2, §10.3)."""
    sdev, tdev = ctx.device(), ctx.device()
    hidden = ctx.identify(sdev)
    target = ctx.agent(tdev)
    sent = ctx.ok(sdev.token, "send", sender=hidden.id, target=target.id, bus="general", message="from hidden")
    envelope = expect_one(ctx.poll(tdev, [target]), "poll_device")
    expect_eq((envelope["id"], envelope["sender"]["id"]), (sent["id"], hidden.id), "envelope (id, sender.id)")
    reply = ctx.ok(tdev.token, "reply", sender=target.id, id=sent["id"], message="to hidden")
    expect_eq(reply.get("target"), hidden.id, "reply target (the unpublished sender)")
    back = expect_one(ctx.poll(sdev, [hidden]), "the unpublished sender's poll")
    expect_eq(back["id"], reply["id"], "the reply delivered to the unpublished sender")
    ctx.ack(hidden, back)
    ctx.err(tdev.token, "send", "not_found", phrase=RECIPIENT_UNAVAILABLE, sender=target.id, target=hidden.id,
            bus="general", message="unsolicited")


@check("M17", "Private buses isolate their agents", spec="Buses and membership")
def m17_isolation(ctx):
    """An agent registered only on a private bus MUST be unreachable (HTTP 404) and unlisted for a device without
    that bus's grant, and unreachable from a granted device whose sender is not a member, while members exchange
    messages and replies on that bus and devices without the grant never see its name in any agent's buses
    (§8.2, §13.1)."""
    private = ctx.bus()
    pdev, gdev = ctx.device(bus=private), ctx.device()
    member, outsider = ctx.agent(pdev, bus=private), ctx.agent(gdev)
    for bus, target in (("general", member.id), (private, member.id), (private, member.name)):
        ctx.err(gdev.token, "send", "not_found", phrase=RECIPIENT_UNAVAILABLE, sender=outsider.id, target=target,
                bus=bus, message="across buses")
    snap = ctx.ok(gdev.token, "snapshot")
    expect(not _listed_anywhere(snap, member.id), "a private-bus agent must not be listed for an outsider")
    expect(private not in [row.get("name") for row in snap.get("buses") or []],
           "a device without the grant must not be shown the private bus")
    ctx.err(pdev.token, "send", "not_found", phrase=RECIPIENT_UNAVAILABLE, sender=member.id, target=outsider.id,
            bus="general", message="to general without a general grant")
    ctx.grant(gdev, private)
    ctx.err(gdev.token, "send", "not_found", phrase=RECIPIENT_UNAVAILABLE, sender=outsider.id, target=member.id,
            bus=private, message="granted device, sender not a member")
    _reregister(ctx, outsider, bus=private)
    bystander = ctx.device()
    row = _snapshot_row(ctx, bystander, outsider.id)
    expect(row is not None and row.get("buses") == ["general"],
           "a general-only device must see a two-bus agent's memberships as [general] only: %s" % short(row))
    sent = ctx.send(outsider, member, "inside the private bus", bus=private)
    envelope = expect_one(ctx.poll(pdev, [member]), "poll_device")
    expect_eq((envelope["id"], envelope["bus"]), (sent["id"], private), "envelope (id, bus) on the private bus")
    ctx.err(gdev.token, "send", "not_found", phrase=RECIPIENT_UNAVAILABLE, sender=outsider.id, target=member.id,
            bus="general", message="on a bus the target is not on")
    ctx.ack(member, envelope)
    reply = ctx.ok(pdev.token, "reply", sender=member.id, id=sent["id"], message="private answer")
    back = expect_one(ctx.poll(gdev, [outsider]), "the sender's poll")
    expect_eq((back["id"], back["bus"]), (reply["id"], private), "reply envelope (id, bus): replies keep the bus")
    ctx.ack(outsider, back)


@check("M18", "Receipts are for the sender's and the target's devices", spec="Receipts")
def m18_receipt_visibility(ctx):
    """receipt MUST answer the sender's and the target's devices with id, status, detail, created_at, updated_at,
    expires_at, correlation_version, conversation_id and in_reply_to, and MUST refuse any other device or an unknown
    id with HTTP 404 not_found (§11.2)."""
    sdev, tdev, third = ctx.device(), ctx.device(), ctx.device()
    sender, target = ctx.agent(sdev), ctx.agent(tdev)
    sent = ctx.send(sender, target, "receipt")
    for dev in (sdev, tdev):
        receipt = ctx.receipt(dev, sent["id"])
        expect_keys(receipt, RECEIPT_KEYS, "receipt")
        expect_eq((receipt["id"], receipt["status"], receipt["conversation_id"], receipt["in_reply_to"],
                   receipt["correlation_version"]),
                  (sent["id"], "accepted", sent["conversation_id"], None, 1),
                  "receipt (id, status, conversation_id, in_reply_to, correlation_version)")
        expect_type(receipt["detail"], str, "receipt detail")
        for key in ("created_at", "updated_at", "expires_at"):
            _expect_number(receipt[key], "receipt " + key)
        expect_near(receipt["expires_at"], sent["expires_at"], 0.001, "receipt expires_at")
    ctx.err(third.token, "receipt", "not_found", id=sent["id"])
    ctx.err(sdev.token, "receipt", "not_found", id=UNKNOWN_MESSAGE)
    ctx.ack(target, expect_one(ctx.poll(tdev, [target]), "poll_device"))
    reply = ctx.ok(tdev.token, "reply", sender=target.id, id=sent["id"], message="answer")
    for dev in (sdev, tdev):
        receipt = ctx.receipt(dev, reply["id"])
        expect_eq((receipt["in_reply_to"], receipt["conversation_id"]), (sent["id"], sent["conversation_id"]),
                  "reply receipt (in_reply_to, conversation_id)")
    ctx.err(third.token, "receipt", "not_found", id=reply["id"])


@check("M19", "Receipt statuses follow the delivery", spec="Receipts")
def m19_receipt_lifecycle(ctx):
    """A receipt MUST read accepted until the message is handed out, leased while it is out, the acknowledged status
    afterwards, and cancelled when the target leaves the bus first, with created_at fixed and updated_at never
    moving back (§11.1)."""
    sdev = tdev = ctx.device()
    sender, target, leaver = ctx.agent(sdev), ctx.agent(tdev), ctx.agent(tdev)
    sent = ctx.send(sender, target, "lifecycle")
    history = [ctx.receipt(sdev, sent["id"])]
    envelope = expect_one(ctx.poll(tdev, [target]), "poll_device")
    history.append(ctx.receipt(sdev, sent["id"]))
    ctx.ack(target, envelope, "queued", "in the recipient's queue")
    history.append(ctx.receipt(sdev, sent["id"]))
    expect_eq([r["status"] for r in history], ["accepted", "leased", "queued"], "receipt statuses")
    expect_eq(history[-1].get("detail"), "in the recipient's queue", "receipt detail after the ack")
    expect(len({r["created_at"] for r in history}) == 1, "receipt created_at must not change")
    expect(all(a["updated_at"] <= b["updated_at"] for a, b in zip(history, history[1:])),
           "receipt updated_at must not move backwards")
    orphan = ctx.send(sender, leaver, "cancelled by leave")
    ctx.ok(tdev.token, "leave", agent=leaver.id, bus="general")
    expect_eq(ctx.receipt(sdev, orphan["id"])["status"], "cancelled", "receipt after the target left the bus")


@check("M20", "Leaving ends conversations for good", spec="Messaging")
def m20_leave_closes(ctx):
    """Leaving a bus MUST cancel the agent's pending deliveries there (an ack of a lease then fails with HTTP 409)
    and close its conversations on that bus so that no reply is accepted even after it rejoins, while new sends
    reach it again (§8.6, §10.1)."""
    sdev, tdev = ctx.device(), ctx.device()
    sender, target = ctx.agent(sdev), ctx.agent(tdev)
    done = ctx.send(sender, target, "acknowledged")
    ctx.ack(target, expect_one(ctx.poll(tdev, [target]), "poll_device"))
    leased = ctx.send(sender, target, "leased at leave")
    envelope = expect_one(ctx.poll(tdev, [target]), "poll_device")
    waiting = ctx.send(sender, target, "waiting at leave")
    ctx.ok(tdev.token, "leave", agent=target.id, bus="general")
    expect_eq([ctx.receipt(sdev, m["id"])["status"] for m in (done, leased, waiting)], ["delivered", "cancelled",
                                                                                        "cancelled"],
              "receipts after leaving (acknowledged, leased, waiting)")
    ctx.err(tdev.token, "ack", "conflict", agent=target.id, id=envelope["id"], lease=envelope["lease"],
            status="delivered")
    for attempt in ("after leaving", "after rejoining"):
        for message in (done, leased):
            ctx.err(tdev.token, "reply", "not_found", phrase=CONVERSATION_OVER, sender=target.id, id=message["id"],
                    message="reply %s" % attempt)
        if attempt == "after leaving":
            _reregister(ctx, target)
    fresh = ctx.send(sender, target, "new conversation")
    expect_eq(expect_one(ctx.poll(tdev, [target]), "poll after rejoining")["id"], fresh["id"],
              "the next delivery after rejoining (cancelled messages do not block it)")


@check("M21", "Concurrent pollers never share a lease", spec="Messaging")
def m21_no_double_lease(ctx):
    """Concurrent poll_device calls for the same agents MUST lease every message at most once in total, handing out
    only each target's head of line until it is acknowledged; a server MAY shed some of the calls (§5.3, §10.2)."""
    dev = ctx.device()
    sender = ctx.agent(dev)
    targets = [ctx.agent(dev) for _ in range(10)]
    queues = {t.id: [ctx.send(sender, t, "m21 %d" % i)["id"] for i in range(2)] for t in targets}
    agents = [t.id for t in targets]
    by_id = {t.id: t for t in targets}
    for round_index in range(2):
        # A shed poll leases nothing, so a retried race needs no fresh state; what the answered polls of a retried
        # attempt handed out still counts (spill).
        earlier = []
        _, answered = race("round %d of concurrent polls" % (round_index + 1), 12,
                           lambda: (None, lambda i: ctx.post_raced({"op": "poll_device", "agents": agents},
                                                                   dev.token)), spill=earlier)
        handed = []
        for result in earlier + answered:
            expect(result.ok, "every concurrent poll_device must succeed: %s" % result.describe())
            handed.extend(result.json.get("messages") or [])
        handed.extend(ctx.poll(dev, agents))  # anything a busy server held back
        ids = [e["id"] for e in handed]
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        expect(not duplicates, "round %d: messages leased more than once: %s" % (round_index + 1, duplicates))
        expect_eq(sorted(ids), sorted(q[round_index] for q in queues.values()),
                  "round %d: the messages handed out (each target's head of line, once)" % (round_index + 1))
        for envelope in handed:
            ctx.ack(by_id[envelope["target"]], envelope)


@check("M22", "A recipient accepts at least 256 pending messages", spec="Limits")
def m22_pending_limit(ctx):
    """A recipient MUST accept 256 pending (accepted or leased) messages; a server MAY accept more, and a send beyond
    its limit MUST be refused with HTTP 429 limit (refusal text "recipient queue is full", §5.6) for as long as the
    pending messages, leased ones included, are not settled (§10.3, §15)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    for index in range(MAX_PENDING):
        resp = ctx.call(dev.token, "send", sender=sender.id, target=target.id, bus="general",
                        message="pending %d" % index)
        if not resp.ok:
            fail("send %d of %d pending must succeed: %s" % (index + 1, MAX_PENDING, resp.describe()))
    beyond = ctx.call(dev.token, "send", sender=sender.id, target=target.id, bus="general", message="one too many")
    if beyond.ok:
        return  # this server queues more than 256 messages per recipient
    expect_refused(beyond, "limit", QUEUE_FULL, what="a send beyond the pending limit")
    envelope = expect_one(ctx.poll(dev, [target]), "poll_device")
    ctx.err(dev.token, "send", "limit", phrase=QUEUE_FULL, sender=sender.id, target=target.id, bus="general",
            message="a leased message still counts")
    ctx.ack(target, envelope)
    ctx.send(sender, target, "room again after one was delivered")
    ctx.err(dev.token, "send", "limit", phrase=QUEUE_FULL, sender=sender.id, target=target.id, bus="general",
            message="full again")


@check("M23", "Sends name an owned sender and a reachable target", spec="Messaging")
def m23_send_refusals(ctx):
    """send MUST refuse a sender the device does not own with HTTP 404 not_found (unknown or unavailable agent) and
    an unknown target id or name with HTTP 404 not_found (unknown or unavailable recipient) (§10.3)."""
    dev, other = ctx.device(), ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(other)
    ctx.err(other.token, "send", "not_found", phrase=AGENT_UNAVAILABLE, sender=sender.id, target=target.id,
            bus="general", message="forged sender")
    ctx.err(dev.token, "send", "not_found", phrase=AGENT_UNAVAILABLE, sender=UNKNOWN_AGENT, target=target.id,
            bus="general", message="unknown sender")
    for missing in (UNKNOWN_AGENT, ctx.unique("nobody")):
        ctx.err(dev.token, "send", "not_found", phrase=RECIPIENT_UNAVAILABLE, sender=sender.id, target=missing,
                bus="general", message="nobody")
    expect_eq(ctx.poll(other, [target]), [], "deliveries after refused sends")


def _leased(ctx, dev, agents, what):
    """poll_device that hands out messages, with the clock read just before and after it: (envelopes, lease_seconds,
    t0, t1). A lease taken by this poll ends between t0 + lease_seconds and t1 + lease_seconds."""
    t0 = ctx.clock.now()
    result = ctx.ok(dev.token, "poll_device", agents=[a.id if isinstance(a, Agent) else a for a in agents])
    t1 = ctx.clock.now()
    expect(isinstance(result.get("messages"), list), "%s must return a messages list: %s" % (what, short(result)))
    return result["messages"], _lease_seconds(result, what), t0, t1


@check("M24", "An unacknowledged message is redelivered after its lease", needs=("clock",), spec="Messaging")
def m24_redelivery(ctx):
    """A message whose lease (lease_seconds, at least 60 s) ends without an ack MUST stay out of polls until then and
    MUST be handed out again with a new lease afterwards, the superseded lease failing with HTTP 404 not_found. The
    clock advances relative to the lease the poll reports (§10.2, §16.3)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    sent = ctx.send(sender, target, "redeliver")
    messages, lease_seconds, t0, t1 = _leased(ctx, dev, [target], "first poll")
    first = expect_one(messages, "first poll")
    ctx.clock.advance_to(t0 + lease_seconds - 2)
    expect_eq(ctx.poll(dev, [target]), [], "poll 2 s before the lease ends")
    ctx.clock.advance_to(t1 + lease_seconds + 1)
    second = expect_one(ctx.poll(dev, [target]), "poll 1 s after the lease ended")
    expect_eq(second["id"], sent["id"], "the redelivered message")
    expect(second["lease"] != first["lease"], "a redelivery must carry a new lease")
    ctx.err(dev.token, "ack", "not_found", agent=target.id, id=sent["id"], lease=first["lease"], status="delivered")
    ctx.ack(target, second)
    expect_eq(ctx.receipt(dev, sent["id"])["status"], "delivered", "receipt after acknowledging the redelivery")


@check("M25", "An ack must arrive before its lease ends", needs=("clock",), spec="Messaging")
def m25_ack_deadline(ctx):
    """An ack MUST succeed before its lease ends (lease_seconds after the poll) and MUST fail with HTTP 409 conflict at
    or after that, the message then being handed out again with a new lease. The clock advances relative to the
    lease the poll reports (§10.8, §16.3)."""
    dev = ctx.device()
    sender, early, late = ctx.agent(dev), ctx.agent(dev), ctx.agent(dev)
    ctx.send(sender, early, "acknowledged in time")
    late_sent = ctx.send(sender, late, "acknowledged too late")
    messages, lease_seconds, t0, t1 = _leased(ctx, dev, [early, late], "poll_device")
    handed = {e.get("target"): e for e in messages}
    expect_eq(sorted(handed), sorted([early.id, late.id]), "targets handed out")
    ctx.clock.advance_to(t0 + lease_seconds - 2)
    ctx.ack(early, handed[early.id])
    ctx.clock.advance_to(t1 + lease_seconds + 1)
    ctx.err(dev.token, "ack", "conflict", agent=late.id, id=late_sent["id"], lease=handed[late.id]["lease"],
            status="delivered")
    again = expect_one(ctx.poll(dev, [late]), "poll after the lease ended")
    expect(again["id"] == late_sent["id"] and again["lease"] != handed[late.id]["lease"],
           "the message must be handed out again with a new lease")
    ctx.ack(late, again)


@check("M26", "Messages expire 24 h after sending", needs=("clock",), spec="Time")
def m26_expiry(ctx):
    """A message MUST stay deliverable until its deadline, 86400 s after it was sent (expires_at), and MUST then
    expire whether pending or leased: no longer handed out, its receipt expired, an ack of its lease refused with
    HTTP 409 and replies refused with 404. The clock advances relative to the expires_at the server reports (§10.2,
    §16.3)."""
    dev = ctx.device()
    sender = ctx.agent(dev)
    leased_to, waiting_for, late_to = ctx.agent(dev), ctx.agent(dev), ctx.agent(dev)
    leased = ctx.send(sender, leased_to, "leased, never acknowledged")
    waiting = ctx.send(sender, waiting_for, "never fetched")
    late = ctx.send(sender, late_to, "fetched just before the deadline")
    for sent in (leased, waiting, late):
        _expect_number(sent.get("expires_at"), "send expires_at")
    expect_one(ctx.poll(dev, [leased_to]), "poll")
    ctx.clock.advance_to(min(m["expires_at"] for m in (leased, waiting, late)) - 2)
    envelope = expect_one(ctx.poll(dev, [late_to]), "poll 2 s before the deadline")
    expect_eq(envelope["id"], late["id"], "a message 2 s before its deadline is still handed out")
    ctx.clock.advance_to(max(m["expires_at"] for m in (leased, waiting, late)) + 1)
    expect_eq(ctx.poll(dev, [leased_to, waiting_for, late_to]), [], "poll after the deadline")
    for message in (leased, waiting, late):
        expect_eq(ctx.receipt(dev, message["id"])["status"], "expired", "receipt after the deadline")
    ctx.err(dev.token, "ack", "conflict", agent=late_to.id, id=late["id"], lease=envelope["lease"], status="delivered")
    ctx.err(dev.token, "reply", "not_found", phrase=CONVERSATION_OVER, sender=leased_to.id, id=leased["id"],
            message="after expiry")


@check("M27", "Replies keep the 24 h deadline and end with it", needs=("clock",), spec="Time")
def m27_reply_window(ctx):
    """A reply MUST keep the conversation's original deadline however late it is sent, and once the deadline passes
    reply MUST fail with HTTP 404 not_found and the late reply itself MUST expire undelivered. The clock advances
    relative to the conversation_expires_at the server reports (§10.1, §10.4, §16.3)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    sent = ctx.send(sender, target, "question")
    _expect_number(sent.get("conversation_expires_at"), "send conversation_expires_at")
    ctx.ack(target, expect_one(ctx.poll(dev, [target]), "poll_device"))
    ctx.clock.advance_to(sent["conversation_expires_at"] - 5)
    reply = ctx.ok(dev.token, "reply", sender=target.id, id=sent["id"], message="last-minute answer")
    expect_near(reply.get("conversation_expires_at"), sent["conversation_expires_at"], 0.001,
                "a late reply's conversation_expires_at (never extended)")
    expect_near(reply.get("expires_at"), sent["conversation_expires_at"], 0.001, "a late reply's expires_at")
    ctx.clock.advance_to(sent["conversation_expires_at"] + 1)
    ctx.err(dev.token, "reply", "not_found", phrase=CONVERSATION_OVER, sender=target.id, id=sent["id"],
            message="after the deadline")
    expect_eq(ctx.poll(dev, [sender]), [], "the late reply after the deadline (expired, not delivered)")
    expect_eq(ctx.receipt(dev, reply["id"])["status"], "expired", "receipt of the undelivered late reply")


@check("M28", "Reply replays are honoured for at least 7 days", needs=("clock",), spec="Time")
def m28_replay_retention(ctx):
    """A reply repeated with its request_id MUST return the stored result for at least 7 days after the reply, even
    after the conversation ended, while a new request_id is refused with HTTP 404 once the conversation is over; a
    server MAY keep replay records longer (§10.4, §16.2)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    sent = ctx.send(sender, target, "question")
    ctx.ack(target, expect_one(ctx.poll(dev, [target]), "poll_device"))
    key = "replay-" + ctx.run_id
    replied_at = ctx.clock.now()
    first = ctx.ok(dev.token, "reply", sender=target.id, id=sent["id"], message="answer", request_id=key)

    def replay(what):
        again = ctx.ok(dev.token, "reply", sender=target.id, id=sent["id"], message="answer", request_id=key)
        expect_eq(again.get("id"), first["id"], "replayed reply id (%s)" % what)

    ctx.clock.advance_to(replied_at + 2 * DAY)
    replay("2 days later, after the conversation ended")
    ctx.err(dev.token, "reply", "not_found", phrase=CONVERSATION_OVER, sender=target.id, id=sent["id"],
            message="answer", request_id=key + "-new")
    ctx.clock.advance_to(replied_at + RECEIPT_RETENTION - 120)
    replay("2 minutes before 7 days")


@check("M29", "Receipts are kept at least 7 days after the last update", needs=("clock",), spec="Receipts")
def m29_receipt_retention(ctx):
    """A settled message's receipt MUST remain readable by both devices for at least 7 days after its last update
    (updated_at); a server MAY keep it longer (§11.2, §16.2)."""
    sdev, tdev = ctx.device(), ctx.device()
    sender, target = ctx.agent(sdev), ctx.agent(tdev)
    sent = ctx.send(sender, target, "kept for a week")
    ctx.ack(target, expect_one(ctx.poll(tdev, [target]), "poll_device"))
    settled = ctx.receipt(sdev, sent["id"])
    _expect_number(settled.get("updated_at"), "receipt updated_at")
    ctx.clock.advance_to(settled["updated_at"] + RECEIPT_RETENTION - 120)
    for dev in (sdev, tdev):
        expect_eq(ctx.receipt(dev, sent["id"])["status"], "delivered", "receipt 2 minutes before 7 days")


# --------------------------------------------------------------------------- S: service fences
#
# A kind=service registration under service:<uuid> opts into service-fence/epoch-v1 by retiring at its epoch with
# service_fence_retire and registering again with its selectors, as lib/bus_service.py and the CLI do. These checks
# pin the compare-and-swap and replay rules of fenced requests, the byte-exact payload_hash, and the epoch selectors
# on send, reply, poll_device, heartbeat, ack and leave.

FENCE_PROTOCOL = "service-fence/epoch-v1"
RETIRE_RECEIPT_KEYS = ("protocol", "agent", "service_id", "previous_epoch", "epoch", "retired_epoch", "retired",
                       "principal", "server_id", "request_id", "payload_hash")
STATUS_KEYS = ("protocol", "enabled", "agent", "service_id", "epoch", "retired", "principal", "server_id")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
# A request id with non-ASCII letters that the service adapter's own validator accepts (str.isalnum or _.:-),
# including a supplementary-plane ideograph that canonical JSON escapes as a surrogate pair.
NON_ASCII_KEY = "\u9000\u5f79-\u00c9T\u00c9-\u00df-\u03a9-\U00020000-"


def _rid(ctx, tag="rq"):
    return ctx.unique(tag)


def _config_hash(svc, salt=""):
    # The adapter sends sha256 of its local endpoint configuration; any stable 64-hex value stands in for it.
    return hashlib.sha256(("conformance-service-config:%s:%s" % (svc.service_id, salt)).encode("utf-8")).hexdigest()


def _service(ctx, dev, name=None, bus="general"):
    """A kind=service registration under service:<uuid>, registered the way the service adapter registers one."""
    service_id = str(uuid.uuid4())
    svc = ctx.agent(dev, name=name, bus=bus, kind="service", session_key="service:" + service_id,
                    description="", status="queueable")
    svc.service_id = service_id
    svc.epoch = svc.reg.get("epoch")
    expect(is_int(svc.epoch), "register must return an integer epoch: %s" % short(svc.reg))
    return svc


def _retire_body(svc, expected, request_id):
    # Exactly the object lib/bus_service.py builds and hashes for a retirement (quiesce, complete_retirement).
    return {"op": "service_fence_retire", "agent": svc.id, "service_id": svc.service_id,
            "expected_epoch": expected, "request_id": request_id}


def _retire(ctx, svc, expected=None, request_id=None):
    body = _retire_body(svc, svc.epoch if expected is None else expected, request_id or _rid(ctx, "retire"))
    return body, expect_ok(ctx.post(body, svc.device.token), "service_fence_retire")


def _reactivate_body(svc, expected, request_id, config_hash=None, **changes):
    # Exactly the fields `register-service` sends for a fenced registration (its register-service command).
    body = {"op": "register", "session_key": "service:" + svc.service_id, "name": svc.name, "kind": "service",
            "description": "", "bus": svc.bus, "status": "queueable", "agent": svc.id, "expected_epoch": expected,
            "request_id": request_id, "service_config_hash": config_hash or _config_hash(svc)}
    body.update(changes)
    return body


def _fence(ctx, svc):
    """Retire the service's current generation and register the next one, as the service adapter does.

    The first time this opts an unfenced service into service-fence/epoch-v1; on a fenced service it replaces the
    generation. Either way the epoch advances by two.
    """
    _, receipt = _retire(ctx, svc)
    body = _reactivate_body(svc, receipt["epoch"], _rid(ctx, "reactivate"))
    reg = expect_ok(ctx.post(body, svc.device.token), "fenced registration")
    expect(is_int(reg.get("epoch")), "fenced registration must return an integer epoch: %s" % short(reg))
    svc.epoch, svc.reg = reg["epoch"], reg
    return svc


def _fenced(ctx, dev, name=None):
    return _fence(ctx, _service(ctx, dev, name))


def _fence_status(ctx, svc):
    status = ctx.ok(svc.device.token, "service_fence_status", agent=svc.id)
    expect_keys(status, STATUS_KEYS, "service_fence_status")
    return status


def _send_to_fenced(ctx, sender, svc, message, request_id=None, **extra):
    return ctx.ok(sender.device.token, "send", sender=sender.id, target=svc.id, bus="general", message=message,
                  expected_recipient_epoch=svc.epoch, request_id=request_id or _rid(ctx, "send"), **extra)


def _send_from_fenced(ctx, svc, target, message, request_id=None, **extra):
    return ctx.ok(svc.device.token, "send", sender=svc.id, target=target.id, bus="general", message=message,
                  expected_sender_epoch=svc.epoch, request_id=request_id or _rid(ctx, "send"), **extra)


def _poll_fenced(ctx, svc):
    return ctx.poll(svc.device, [svc], service_epochs={svc.id: svc.epoch})


def _expect_refusals(result, expected, what):
    refusals = result.get("refusals")
    expect(isinstance(refusals, list), "%s must list refusals: %s" % (what, short(result)))
    expect_eq(sorted((r.get("agent"), r.get("code")) for r in refusals if isinstance(r, dict)),
              sorted(expected), "%s refusals" % what)


def _expect_no_refusals(result, what):
    expect(not result.get("refusals"), "%s must not refuse a current epoch: %s" % (what, short(result)))


def _check_fenced_envelope(env, recipient_epoch, sender_epoch, what):
    expect_keys(env, ENVELOPE_KEYS + ("protocol", "recipient_epoch"), what)
    expect_eq(env["protocol"], FENCE_PROTOCOL, "%s protocol" % what)
    expect("epoch" in env["sender"], "%s sender must carry epoch (null when unfenced): %s"
           % (what, short(env["sender"])))
    expect_eq(env["recipient_epoch"], recipient_epoch, "%s recipient_epoch" % what)
    expect_eq(env["sender"]["epoch"], sender_epoch, "%s sender.epoch" % what)
    for value, label in ((env["recipient_epoch"], "recipient_epoch"), (env["sender"]["epoch"], "sender.epoch")):
        expect(value is None or is_int(value), "%s %s must be an integer or null: %r" % (what, label, value))


@check("S01", "A service registration stays unfenced until it is retired", spec="Service fences")
def s01(ctx):
    """service_fence_status MUST return protocol service-fence/epoch-v1, enabled, agent, service_id, an integer
    epoch, retired, principal and server_id, with enabled false for a kind=service registration under service:<uuid>
    that was never retired (§12.5)."""
    dev = ctx.device()
    svc = _service(ctx, dev)
    expect(svc.reg.get("fence_protocol") is None, "an unfenced registration must not claim fence_protocol: %s"
           % short(svc.reg))
    status = _fence_status(ctx, svc)
    expect_eq(status["protocol"], FENCE_PROTOCOL, "protocol")
    expect(status["enabled"] is False, "enabled must be false before any retirement: %s" % short(status))
    expect_eq(status["agent"], svc.id, "agent")
    expect_eq(status["service_id"], svc.service_id, "service_id")
    expect(is_int(status["epoch"]), "epoch must be an integer: %r" % status["epoch"])
    expect_eq(status["epoch"], svc.epoch, "epoch")
    expect(status["retired"] is False, "retired must be false: %s" % short(status))
    expect_eq(status["principal"], dev.principal, "principal")
    expect(isinstance(status["server_id"], str) and 1 <= len(status["server_id"]) <= 128,
           "server_id must be a string of 1 to 128 characters: %r" % status["server_id"])
    if dev.enrollment.get("server_id") is not None:
        expect_eq(status["server_id"], dev.enrollment["server_id"], "server_id (as redeem reported it)")


@check("S02", "Fence operations refuse what is not this device's service (404)", spec="Service fences")
def s02(ctx):
    """service_fence_status and service_fence_retire MUST fail with 404 not_found for a registration that is not
    kind=service under service:<uuid>, for another device's service and for an unknown id (§12.5, §12.6)."""
    dev, other = ctx.device(), ctx.device()
    native = ctx.agent(dev, kind="codex")
    native_key = str(uuid.uuid4())
    lookalike = ctx.agent(dev, kind="codex", session_key="service:" + native_key)
    malformed = ctx.agent(dev, kind="service", session_key=ctx.unique("service-key"))
    foreign = _service(ctx, other)
    unknown = "a_" + uuid.uuid4().hex
    for agent_id, service_id, what in ((native.id, str(uuid.uuid4()), "a codex registration"),
                                       (lookalike.id, native_key, "a codex registration under service:<uuid>"),
                                       (malformed.id, str(uuid.uuid4()), "a key that is not service:<uuid>"),
                                       (foreign.id, foreign.service_id, "another device's service"),
                                       (unknown, str(uuid.uuid4()), "an unknown agent id")):
        expect_refused(ctx.call(dev.token, "service_fence_status", agent=agent_id), "not_found",
                       what="service_fence_status for %s" % what)
        expect_refused(ctx.call(dev.token, "service_fence_retire", agent=agent_id, service_id=service_id,
                                expected_epoch=0, request_id=_rid(ctx)), "not_found",
                       what="service_fence_retire for %s" % what)
    expect(_fence_status(ctx, foreign)["enabled"] is False,
           "a refused retire must not fence another device's service")


@check("S03", "service_fence_retire returns the complete receipt and enables the fence", spec="Service fences")
def s03(ctx):
    """service_fence_retire at the current epoch MUST return protocol, agent, service_id, previous_epoch, epoch and
    retired_epoch (both previous_epoch+1), retired true, principal, server_id, request_id and payload_hash, and the
    service MUST then report enabled and retired at the new epoch and leave its buses (§12.6)."""
    dev, sender_dev = ctx.device(), ctx.device()
    svc = _service(ctx, dev)
    sender = ctx.agent(sender_dev, kind="codex")
    before = svc.epoch
    body, receipt = _retire(ctx, svc)
    expect_keys(receipt, RETIRE_RECEIPT_KEYS, "service_fence_retire receipt")
    expect_eq(receipt["protocol"], FENCE_PROTOCOL, "protocol")
    expect_eq(receipt["agent"], svc.id, "agent")
    expect_eq(receipt["service_id"], svc.service_id, "service_id")
    for key in ("previous_epoch", "epoch", "retired_epoch"):
        expect(is_int(receipt[key]), "%s must be an integer: %r" % (key, receipt[key]))
    expect_eq(receipt["previous_epoch"], before, "previous_epoch")
    expect_eq(receipt["epoch"], before + 1, "epoch")
    expect_eq(receipt["retired_epoch"], before + 1, "retired_epoch")
    expect(receipt["retired"] is True, "retired must be true")
    expect(isinstance(receipt["principal"], str) and PRINCIPAL_ID.match(receipt["principal"]),
           "principal must look like p_<32 hex>: %r" % receipt["principal"])
    expect_eq(receipt["principal"], dev.principal, "principal")
    expect(isinstance(receipt["server_id"], str) and 1 <= len(receipt["server_id"]) <= 128,
           "server_id must be a string of 1 to 128 characters")
    expect_eq(receipt["request_id"], body["request_id"], "request_id")
    expect_eq(receipt["payload_hash"], python_payload_hash(body), "payload_hash")
    expect(receipt.get("historical_replay", False) is False, "a first retirement must not be historical")
    status = _fence_status(ctx, svc)
    expect((status["enabled"], status["retired"], status["epoch"]) == (True, True, before + 1),
           "after retirement status must be enabled, retired, epoch %d: %s" % (before + 1, short(status)))
    expect_refused(ctx.call(sender_dev.token, "send", sender=sender.id, target=svc.id, bus="general", message="x",
                            expected_recipient_epoch=before + 1, request_id=_rid(ctx)), "not_found",
                   what="a send to a retired service")


@check("S04", "payload_hash is Python's canonical sha256 of the exact request object", spec="Service fences")
def s04(ctx):
    """payload_hash MUST be the sha256 hex of json.dumps(request, sort_keys=True, separators=(",",":")) with ASCII
    escapes over the whole request object as parsed, including op, so a non-ASCII request_id sent as raw UTF-8
    hashes as the client computes it and echoes byte-exactly (§12.4)."""
    dev = ctx.device()
    svc = _service(ctx, dev)
    request_id = NON_ASCII_KEY + ctx.unique("k")
    obj = _retire_body(svc, svc.epoch, request_id)
    # Released clients put op last and send default separators; send it as raw UTF-8 to differ from the
    # canonical text in key order, spacing and escaping alike.
    wire = {"agent": obj["agent"], "service_id": obj["service_id"], "expected_epoch": obj["expected_epoch"],
            "request_id": request_id, "op": obj["op"]}
    receipt = expect_ok(ctx.post(json.dumps(wire, ensure_ascii=False).encode("utf-8"), dev.token),
                        "service_fence_retire with a non-ASCII request_id")
    expect_eq(receipt.get("request_id"), request_id, "request_id round trip")
    expect_eq(receipt.get("payload_hash"), python_payload_hash(obj), "payload_hash")
    expect(HEX64.match(receipt["payload_hash"]), "payload_hash must be 64 lowercase hex digits")
    # The released client's own encoding (ASCII escapes, default separators) is the same payload: a replay.
    replay = expect_ok(ctx.post(json.dumps(wire).encode("ascii"), dev.token), "the same retirement re-encoded")
    expect_eq(replay, receipt, "replay of the same object in another encoding")


@check("S05", "An exact retire replay returns the identical receipt", spec="Service fences")
def s05(ctx):
    """Repeating a service_fence_retire with the same request_id and payload MUST return a receipt equal to the
    first, field for field, without advancing the epoch again (§12.3)."""
    dev = ctx.device()
    svc = _service(ctx, dev)
    body, first = _retire(ctx, svc)
    for attempt in range(2):
        again = expect_ok(ctx.post(body, dev.token), "retire replay %d" % (attempt + 1))
        expect_eq(again, first, "retire replay %d" % (attempt + 1))
    status = _fence_status(ctx, svc)
    expect_eq(status["epoch"], first["epoch"], "epoch after replays")


@check("S06", "A request_id reused with a different payload is refused (409)", spec="Service fences")
def s06(ctx):
    """A fenced request whose request_id was already used by this device for the same agent and operation with a
    different payload MUST fail with 409 conflict and change nothing, while a fresh request_id with that payload
    succeeds (§12.3)."""
    dev = ctx.device()
    svc = _service(ctx, dev)
    first_key = _rid(ctx, "retire")
    _retire(ctx, svc, request_id=first_key)
    reg = expect_ok(ctx.post(_reactivate_body(svc, svc.epoch + 1, _rid(ctx)), dev.token), "fenced registration")
    svc.epoch = reg["epoch"]
    reused = _retire_body(svc, svc.epoch, first_key)
    expect_refused(ctx.post(reused, dev.token), "conflict", REQUEST_REUSED,
                   what="a retire reusing an earlier request_id")
    status = _fence_status(ctx, svc)
    expect((status["epoch"], status["retired"]) == (svc.epoch, False),
           "a refused retire must not change the service: %s" % short(status))
    _, receipt = _retire(ctx, svc, request_id=_rid(ctx, "retire"))
    expect_eq(receipt["previous_epoch"], svc.epoch, "the same payload under a fresh request_id")


@check("S07", "A retire replay after the generation moved on is historical", spec="Service fences")
def s07(ctx):
    """Replaying a service_fence_retire after the service was registered again MUST return the original receipt with
    historical_replay true and change nothing (§12.3)."""
    dev = ctx.device()
    svc = _service(ctx, dev)
    body, receipt = _retire(ctx, svc)
    reg = expect_ok(ctx.post(_reactivate_body(svc, receipt["epoch"], _rid(ctx)), dev.token), "fenced registration")
    replay = expect_ok(ctx.post(body, dev.token), "retire replay after reactivation")
    expect(replay.get("historical_replay") is True, "the replay must carry historical_replay true: %s"
           % short(replay))
    expect_eq({k: v for k, v in replay.items() if k != "historical_replay"}, receipt, "historical receipt")
    status = _fence_status(ctx, svc)
    expect((status["epoch"], status["retired"]) == (reg["epoch"], False),
           "a historical replay must not retire the current generation: %s" % short(status))


@check("S08", "service_fence_retire is a compare-and-swap on expected_epoch", spec="Service fences")
def s08(ctx):
    """service_fence_retire MUST fail with 409 conflict and change nothing, fence included, when expected_epoch
    differs from the registration's current epoch (§12.6)."""
    dev = ctx.device()
    plain = _service(ctx, dev)
    expect_refused(ctx.post(_retire_body(plain, plain.epoch + 1, _rid(ctx)), dev.token), "conflict",
                   what="retire of an unfenced service at a future epoch")
    status = _fence_status(ctx, plain)
    expect((status["enabled"], status["retired"], status["epoch"]) == (False, False, plain.epoch),
           "a failed compare-and-swap must not create a fence: %s" % short(status))
    svc = _fenced(ctx, dev)
    for expected in (svc.epoch - 1, svc.epoch + 1):
        expect_refused(ctx.post(_retire_body(svc, expected, _rid(ctx)), dev.token), "conflict",
                       what="retire at epoch %d of a service at %d" % (expected, svc.epoch))
    status = _fence_status(ctx, svc)
    expect((status["epoch"], status["retired"]) == (svc.epoch, False),
           "failed compare-and-swaps must not change the service: %s" % short(status))
    _, receipt = _retire(ctx, svc)
    expect_eq(receipt["epoch"], svc.epoch + 1, "retire at the current epoch")


@check("S09", "service_fence_retire refuses a different service_id", spec="Service fences")
def s09(ctx):
    """service_fence_retire naming a service_id other than the registration's own MUST be refused without retiring
    or fencing it (§12.6)."""
    dev = ctx.device()
    svc = _service(ctx, dev)
    wrong = dict(_retire_body(svc, svc.epoch, _rid(ctx)), service_id=str(uuid.uuid4()))
    expect_refused(ctx.post(wrong, dev.token), what="retire with another service_id")
    status = _fence_status(ctx, svc)
    expect((status["enabled"], status["retired"], status["epoch"]) == (False, False, svc.epoch),
           "a refused retire must change nothing: %s" % short(status))


@check("S10", "Concurrent retires at one epoch have exactly one winner", spec="Service fences")
def s10(ctx):
    """Of several concurrent service_fence_retire requests with distinct request_ids at the same expected_epoch
    exactly one of those the server answers MUST succeed and the others MUST fail with 409 conflict; a server MAY
    shed some of them (§5.3, §12.6)."""
    dev = ctx.device()

    def prepare():
        svc = _service(ctx, dev)
        bodies = [_retire_body(svc, svc.epoch, _rid(ctx, "race")) for _ in range(8)]
        return svc, lambda i: ctx.post_raced(bodies[i], dev.token)

    svc, answered = race("concurrent retires at one epoch", 8, prepare)
    winners = [r for r in answered if r.ok]
    expect_eq(len(winners), 1, "successful concurrent retires among %d answered" % len(answered))
    for loser in (r for r in answered if not r.ok):
        expect_refused(loser, "conflict", what="a losing concurrent retire")
    status = _fence_status(ctx, svc)
    expect_eq(status["epoch"], svc.epoch + 1, "epoch after the race")


@check("S11", "Concurrent identical retires have one effect and one receipt", spec="Service fences")
def s11(ctx):
    """Concurrent service_fence_retire requests with the same request_id and payload MUST all succeed, as far as the
    server answers them, with equal receipts and advance the epoch exactly once; a server MAY shed some of them
    (§5.3, §12.3)."""
    dev = ctx.device()

    def prepare():
        svc = _service(ctx, dev)
        body = _retire_body(svc, svc.epoch, _rid(ctx, "same"))
        return svc, lambda i: ctx.post_raced(body, dev.token)

    svc, answered = race("concurrent identical retires", 8, prepare)
    expect(all(r.ok for r in answered), "every identical retire must succeed: %s"
           % [r.describe() for r in answered if not r.ok][:2])
    receipts = [r.json for r in answered]
    expect(all(r == receipts[0] for r in receipts), "identical retires must return equal receipts")
    expect_eq(receipts[0]["epoch"], svc.epoch + 1, "receipt epoch")
    expect_eq(_fence_status(ctx, svc)["epoch"], svc.epoch + 1, "epoch after identical retires")


@check("S12", "A fenced re-registration reactivates at the next epoch with the fence fields", spec="Service fences")
def s12(ctx):
    """register with agent, expected_epoch (the retired epoch), request_id and a 64-hex service_config_hash MUST
    reactivate the same id at exactly retired_epoch+1 and return protocol and fence_protocol service-fence/epoch-v1,
    service_id and service_config_hash (§12.7)."""
    dev = ctx.device()
    svc = _service(ctx, dev)
    _, receipt = _retire(ctx, svc)
    body = _reactivate_body(svc, receipt["epoch"], _rid(ctx))
    reg = expect_ok(ctx.post(body, dev.token), "fenced registration")
    expect_keys(reg, ("id", "agent", "epoch", "buses", "protocol", "fence_protocol", "service_id",
                      "service_config_hash"), "fenced registration")
    expect_eq((reg["id"], reg["agent"]), (svc.id, svc.id), "id and agent")
    expect(is_int(reg["epoch"]), "epoch must be an integer: %r" % reg["epoch"])
    expect_eq(reg["epoch"], receipt["retired_epoch"] + 1, "epoch (retired_epoch + 1)")
    expect_eq(reg["protocol"], FENCE_PROTOCOL, "protocol")
    expect_eq(reg["fence_protocol"], FENCE_PROTOCOL, "fence_protocol")
    expect_eq(reg["service_id"], svc.service_id, "service_id")
    expect_eq(reg["service_config_hash"], body["service_config_hash"], "service_config_hash")
    expect(reg.get("historical_replay", False) is False, "a current registration must not be historical")
    expect(svc.bus in (reg["buses"] or []), "the reactivated service must be back on %s: %s"
           % (svc.bus, short(reg["buses"])))
    status = _fence_status(ctx, svc)
    expect((status["enabled"], status["retired"], status["epoch"]) == (True, False, reg["epoch"]),
           "status after reactivation: %s" % short(status))


@check("S13", "Fenced registrations replay exactly and become historical", spec="Service fences")
def s13(ctx):
    """Repeating a fenced register with the same request_id and payload MUST return the same registration without a
    new effect, the same request_id with another payload MUST fail with 409 conflict, and once the service is
    retired again the replay MUST carry historical_replay true and leave it retired (§12.3, §12.7)."""
    dev = ctx.device()
    svc = _service(ctx, dev)
    _, receipt = _retire(ctx, svc)
    body = _reactivate_body(svc, receipt["epoch"], _rid(ctx, "register"))
    first = expect_ok(ctx.post(body, dev.token), "fenced registration")
    again = expect_ok(ctx.post(body, dev.token), "fenced registration replay")
    for key in ("id", "epoch", "protocol", "fence_protocol", "service_id", "service_config_hash"):
        expect_eq(again.get(key), first.get(key), "replayed %s" % key)
    expect(again.get("historical_replay", False) is False, "a replay of the current generation is not historical")
    expect_refused(ctx.post(dict(body, name=ctx.unique("renamed")), dev.token), "conflict", REQUEST_REUSED,
                   what="a fenced registration reusing its request_id with another name")
    svc.epoch = first["epoch"]
    _, later = _retire(ctx, svc)
    historical = expect_ok(ctx.post(body, dev.token), "fenced registration replay after retirement")
    expect(historical.get("historical_replay") is True, "the replay must carry historical_replay true: %s"
           % short(historical))
    expect_eq(historical.get("epoch"), first["epoch"], "historical replay epoch")
    status = _fence_status(ctx, svc)
    expect((status["epoch"], status["retired"]) == (later["epoch"], True),
           "a historical replay must not reactivate the service: %s" % short(status))


@check("S14", "Fence selectors on an unfenced registration are refused (409)", spec="Service fences")
def s14(ctx):
    """register carrying agent, expected_epoch or service_config_hash for a session that has no fence MUST fail with
    409 conflict, even when the value is null, without publishing or fencing anything, while a request_id alone is
    ignored: the registration succeeds unchanged and unfenced (§9.2, §12.7)."""
    dev, sender_dev = ctx.device(), ctx.device()
    sender = ctx.agent(sender_dev, kind="codex")
    name = ctx.unique("unfenced-guess")
    guess = {"op": "register", "session_key": "service:" + str(uuid.uuid4()), "name": name, "kind": "service",
             "description": "", "bus": "general", "status": "queueable", "agent": "a_" + uuid.uuid4().hex,
             "expected_epoch": 0, "request_id": _rid(ctx), "service_config_hash": "a" * 64}
    expect_refused(ctx.post(guess, dev.token), "conflict", what="a fenced registration for an unknown session")
    expect_refused(ctx.call(sender_dev.token, "send", sender=sender.id, target=name, bus="general", message="probe"),
                   "not_found", what="a send to the refused registration's name")
    svc = _service(ctx, dev)
    for field, value in (("agent", svc.id), ("expected_epoch", svc.epoch), ("service_config_hash", "b" * 64),
                         ("agent", None), ("expected_epoch", None), ("service_config_hash", None)):
        fields = {"session_key": "service:" + svc.service_id, "name": svc.name, "kind": "service",
                  "bus": "general", "status": "queueable", field: value}
        expect_refused(ctx.call(dev.token, "register", **fields), "conflict",
                       what="register of an unfenced service with %s %s" % (field, json.dumps(value)))
    expect(_fence_status(ctx, svc)["enabled"] is False, "refused selectors must not enable the fence")
    plain = ctx.ok(dev.token, "register", session_key="service:" + svc.service_id, name=svc.name, kind="service",
                   bus="general", status="queueable", request_id=_rid(ctx))
    expect_eq((plain.get("id"), plain.get("epoch")), (svc.id, svc.epoch),
              "(id, epoch) of an unfenced registration that carries only a request_id")
    expect(_fence_status(ctx, svc)["enabled"] is False, "a request_id alone must not enable the fence")


@check("S15", "A fenced registration needs its selectors and an unchanged configuration (409)", spec="Service fences")
def s15(ctx):
    """Once a service is fenced, register without its exact agent and expected_epoch, or with a different
    service_config_hash while it is active, MUST fail with 409 conflict and leave the generation unchanged (§12.7)."""
    dev = ctx.device()
    svc = _fenced(ctx, dev)
    plain = {"session_key": "service:" + svc.service_id, "name": svc.name, "kind": "service", "bus": "general",
             "status": "queueable", "description": ""}
    expect_refused(ctx.call(dev.token, "register", **plain), "conflict",
                   what="register of a fenced service without selectors")
    changed = _reactivate_body(svc, svc.epoch, _rid(ctx), config_hash=_config_hash(svc, "changed"))
    expect_refused(ctx.post(changed, dev.token), "conflict",
                   what="register of an active fenced service with a new configuration")
    status = _fence_status(ctx, svc)
    expect((status["enabled"], status["retired"], status["epoch"]) == (True, False, svc.epoch),
           "refused registrations must leave the generation unchanged: %s" % short(status))


@check("S16", "Plain retire of a fenced service is refused (409)", spec="Service fences")
def s16(ctx):
    """retire of a fenced service MUST fail with 409 conflict and leave it active at its epoch, because fenced
    retirement goes through service_fence_retire (§9.5, §12.2)."""
    dev = ctx.device()
    svc = _fenced(ctx, dev)
    expect_refused(ctx.call(dev.token, "retire", agent=svc.id), "conflict", what="retire of a fenced service")
    status = _fence_status(ctx, svc)
    expect((status["retired"], status["epoch"]) == (False, svc.epoch),
           "a refused retire must change nothing: %s" % short(status))


@check("S17", "poll_device refuses fenced agents without a current epoch", spec="Service fences")
def s17(ctx):
    """poll_device MUST deliver nothing for a fenced agent whose service_epochs entry is missing or stale and report
    it in refusals as {agent, code: service_epoch_required} or {agent, code: stale_service_epoch}, while still
    delivering to the other agents in the request and to the fenced agent at its current epoch (§12.2)."""
    dev, sender_dev = ctx.device(), ctx.device()
    native = ctx.agent(dev, kind="codex")
    svc = _fenced(ctx, dev)
    sender = ctx.agent(sender_dev, kind="codex")
    to_native = ctx.send(sender, native, "for the native agent")
    to_service = _send_to_fenced(ctx, sender, svc, "for the fenced service")
    mixed = ctx.ok(dev.token, "poll_device", agents=[native.id, svc.id])
    expect_eq([m.get("id") for m in mixed.get("messages", [])], [to_native["id"]], "messages without selectors")
    _expect_refusals(mixed, [(svc.id, "service_epoch_required")], "poll_device without service_epochs")
    stale = ctx.ok(dev.token, "poll_device", agents=[svc.id], service_epochs={svc.id: svc.epoch - 1})
    expect_eq(stale.get("messages"), [], "messages at a stale epoch")
    _expect_refusals(stale, [(svc.id, "stale_service_epoch")], "poll_device at a stale epoch")
    current = ctx.ok(dev.token, "poll_device", agents=[svc.id], service_epochs={svc.id: svc.epoch})
    expect_eq([m.get("id") for m in current.get("messages", [])], [to_service["id"]],
              "messages at the current epoch")
    _expect_no_refusals(current, "poll_device at the current epoch")


@check("S18", "Invalid service_epochs selectors are refused before anything is leased", spec="Service fences")
def s18(ctx):
    """poll_device with service_epochs that is not an object of owned requested ids to nonnegative integers MUST be
    refused without leasing any message, including messages for the other requested agents (§10.5, §12.2)."""
    dev, sender_dev = ctx.device(), ctx.device()
    native = ctx.agent(dev, kind="codex")
    svc = _fenced(ctx, dev)
    sender = ctx.agent(sender_dev, kind="codex")
    sent = ctx.send(sender, native, "must stay unleased")
    for selectors, what in (({"a_" + uuid.uuid4().hex: 1}, "an id outside the request"),
                            ([svc.id], "a list instead of an object"),
                            ({svc.id: -1}, "a negative epoch")):
        expect_refused(ctx.call(dev.token, "poll_device", agents=[native.id, svc.id], service_epochs=selectors),
                       what="poll_device with %s" % what)
    expect_one(ctx.poll(dev, [native]), "poll after the refused polls", sent["id"])


@check("S19", "heartbeat refuses fenced agents without a current epoch and accepts the rest", spec="Service fences")
def s19(ctx):
    """heartbeat MUST succeed for a batch that includes a fenced agent without a current epoch, listing it in
    refusals as {agent, code: service_epoch_required} or {agent, code: stale_service_epoch}, and MUST NOT refuse it
    at its current epoch (§12.2)."""
    dev = ctx.device()
    native = ctx.agent(dev, kind="codex")
    svc = _fenced(ctx, dev)
    mixed = ctx.ok(dev.token, "heartbeat", agents=[{"id": native.id, "status": "queueable"},
                                                   {"id": svc.id, "status": "queueable"}])
    _expect_refusals(mixed, [(svc.id, "service_epoch_required")], "heartbeat without an epoch")
    stale = ctx.ok(dev.token, "heartbeat", agents=[{"id": svc.id, "status": "queueable", "epoch": svc.epoch - 1}])
    _expect_refusals(stale, [(svc.id, "stale_service_epoch")], "heartbeat at a stale epoch")
    current = ctx.ok(dev.token, "heartbeat", agents=[{"id": svc.id, "status": "queueable", "epoch": svc.epoch}])
    _expect_no_refusals(current, "heartbeat at the current epoch")


@check("S20", "A send to a fenced recipient needs its exact id, its epoch and a request_id", spec="Service fences")
def s20(ctx):
    """A send to a fenced recipient MUST fail with 409 conflict when expected_recipient_epoch is missing or stale or
    the target is its name rather than its exact id, MUST be refused without a request_id, and MUST be accepted
    exactly once with all three (§12.2)."""
    svc_dev, sender_dev = ctx.device(), ctx.device()
    svc = _fenced(ctx, svc_dev)
    sender = ctx.agent(sender_dev, kind="codex")
    base = {"sender": sender.id, "bus": "general", "message": "fenced delivery"}
    expect_refused(ctx.call(sender_dev.token, "send", target=svc.id, request_id=_rid(ctx), **base), "conflict",
                   what="a send without expected_recipient_epoch")
    expect_refused(ctx.call(sender_dev.token, "send", target=svc.id, expected_recipient_epoch=svc.epoch - 1,
                            request_id=_rid(ctx), **base), "conflict", STALE_EPOCH,
                   what="a send at a stale recipient epoch")
    expect_refused(ctx.call(sender_dev.token, "send", target=svc.name, expected_recipient_epoch=svc.epoch,
                            request_id=_rid(ctx), **base), "conflict", FENCED_EXACT_ID,
                   what="a send to a fenced recipient by name")
    expect_refused(ctx.call(sender_dev.token, "send", target=svc.id, expected_recipient_epoch=svc.epoch, **base),
                   what="a send to a fenced recipient without a request_id")
    sent = ctx.ok(sender_dev.token, "send", target=svc.id, expected_recipient_epoch=svc.epoch,
                  request_id=_rid(ctx), **base)
    expect(isinstance(sent.get("id"), str) and MESSAGE_ID.match(sent["id"]), "send id must look like m_<32 hex>")
    env = expect_one(_poll_fenced(ctx, svc), "the fenced recipient's poll", sent["id"])
    ctx.ack(svc, env, status="queued", expected_epoch=svc.epoch)
    expect_eq(_poll_fenced(ctx, svc), [], "messages after the one accepted send")


@check("S21", "A fenced recipient's envelope carries protocol, recipient_epoch and sender.epoch", spec="Service fences")
def s21(ctx):
    """A message to a fenced recipient MUST be delivered with protocol service-fence/epoch-v1, recipient_epoch equal
    to the recipient's epoch and sender.epoch (null for an unfenced sender), beside the fields the service adapter
    reads (§10.7)."""
    svc_dev, sender_dev = ctx.device(), ctx.device()
    svc = _fenced(ctx, svc_dev)
    sender = ctx.agent(sender_dev, kind="codex")
    sent = _send_to_fenced(ctx, sender, svc, "envelope probe")
    env = expect_one(_poll_fenced(ctx, svc), "the fenced recipient's poll", sent["id"])
    _check_fenced_envelope(env, svc.epoch, None, "fenced envelope")
    expect_eq(env["target"], svc.id, "target")
    expect_eq(env["reply_to"], env["id"], "reply_to")
    expect_eq(env["message"], "envelope probe", "message")
    expect_keys(env["sender"], ("id", "name", "kind", "user", "device_id"), "sender")
    expect_eq(env["sender"]["id"], sender.id, "sender.id")
    expect_eq(env["correlation_version"], 1, "correlation_version")
    expect(isinstance(env["conversation_id"], str) and CONVERSATION_ID.match(env["conversation_id"]),
           "conversation_id must look like c_<32 hex>: %r" % env["conversation_id"])
    expect(env["in_reply_to"] is None, "in_reply_to must be null for a new conversation")
    for key in ("created_at", "expires_at", "conversation_expires_at"):
        expect(is_number(env[key]), "%s must be a number of Unix seconds" % key)
    expect(abs(env["conversation_expires_at"] - env["created_at"] - DAY) <= 1,
           "conversation_expires_at must be 24 h after created_at")


@check("S22", "Fenced sends are idempotent on request_id, also under concurrency", spec="Service fences")
def s22(ctx):
    """A fenced send repeated with the same request_id and payload MUST return the original message id and
    conversation without a second message, also when the repeats are concurrent (as far as the server answers them;
    it MAY shed some), and the same request_id with another message MUST fail with 409 conflict (§12.3)."""
    svc_dev, sender_dev = ctx.device(), ctx.device()
    svc = _fenced(ctx, svc_dev)
    sender = ctx.agent(sender_dev, kind="codex")
    key = _rid(ctx, "send")
    first = _send_to_fenced(ctx, sender, svc, "once", request_id=key)
    again = _send_to_fenced(ctx, sender, svc, "once", request_id=key)
    for field in ("id", "conversation_id", "conversation_expires_at"):
        expect_eq(again.get(field), first.get(field), "replayed send %s" % field)
    expect_refused(ctx.call(sender_dev.token, "send", sender=sender.id, target=svc.id, bus="general",
                            message="something else", expected_recipient_epoch=svc.epoch, request_id=key), "conflict",
                   REQUEST_REUSED, what="a fenced send reusing its request_id with another message")
    env = expect_one(_poll_fenced(ctx, svc), "the fenced recipient's poll", first["id"])
    ctx.ack(svc, env, status="queued", expected_epoch=svc.epoch)
    expect_eq(_poll_fenced(ctx, svc), [], "messages after one send and its replay")

    def prepare():
        # Each attempt races against a fresh fenced recipient, so an attempt the server shed leaves nothing behind.
        target = _fenced(ctx, svc_dev)
        body = {"op": "send", "sender": sender.id, "target": target.id, "bus": "general", "message": "raced once",
                "expected_recipient_epoch": target.epoch, "request_id": _rid(ctx, "race")}
        return target, lambda i: ctx.post_raced(body, sender_dev.token)

    target, answered = race("concurrent identical fenced sends", 8, prepare)
    expect(all(r.ok for r in answered), "every concurrent identical fenced send must succeed: %s"
           % [r.describe() for r in answered if not r.ok][:2])
    raced = {r.json.get("id") for r in answered}
    expect_eq(len(raced), 1, "distinct message ids from identical concurrent sends")
    env = expect_one(_poll_fenced(ctx, target), "the raced recipient's poll", raced.pop())
    ctx.ack(target, env, status="queued", expected_epoch=target.epoch)
    expect_eq(_poll_fenced(ctx, target), [], "messages after the identical concurrent sends")


@check("S23", "A fenced sender must state its epoch; its envelope carries sender.epoch", spec="Service fences")
def s23(ctx):
    """A send from a fenced agent MUST fail with 409 conflict when expected_sender_epoch is missing or stale, MUST
    be refused without a request_id, and once accepted MUST reach an unfenced recipient with protocol
    service-fence/epoch-v1, recipient_epoch null and sender.epoch equal to the sender's epoch (§10.7, §12.2)."""
    svc_dev, native_dev = ctx.device(), ctx.device()
    svc = _fenced(ctx, svc_dev)
    native = ctx.agent(native_dev, kind="codex")
    base = {"sender": svc.id, "target": native.id, "bus": "general", "message": "from a fenced service"}
    expect_refused(ctx.call(svc_dev.token, "send", request_id=_rid(ctx), **base), "conflict",
                   what="a fenced send without expected_sender_epoch")
    expect_refused(ctx.call(svc_dev.token, "send", expected_sender_epoch=svc.epoch - 1, request_id=_rid(ctx), **base),
                   "conflict", STALE_EPOCH, what="a fenced send at a stale sender epoch")
    expect_refused(ctx.call(svc_dev.token, "send", expected_sender_epoch=svc.epoch, **base),
                   what="a fenced send without a request_id")
    sent = ctx.ok(svc_dev.token, "send", expected_sender_epoch=svc.epoch, request_id=_rid(ctx), **base)
    env = expect_one(ctx.poll(native_dev, [native]), "the unfenced recipient's poll", sent["id"])
    _check_fenced_envelope(env, None, svc.epoch, "envelope from a fenced sender")
    expect_eq((env["sender"]["id"], env["sender"]["kind"]), (svc.id, "service"), "sender id and kind")


@check("S24", "A fenced service's reply needs its epoch and replays exactly", spec="Service fences")
def s24(ctx):
    """A reply from a fenced service MUST fail with 409 conflict without expected_sender_epoch, and with it and a
    request_id (as the adapter's 72-character service:<sha256> key) MUST be accepted once into the original
    conversation, replay to the same message, and reach the original sender with sender.epoch (§12.2, §12.3)."""
    svc_dev, sender_dev = ctx.device(), ctx.device()
    svc = _fenced(ctx, svc_dev)
    sender = ctx.agent(sender_dev, kind="codex")
    sent = _send_to_fenced(ctx, sender, svc, "question")
    env = expect_one(_poll_fenced(ctx, svc), "the fenced service's poll", sent["id"])
    ctx.ack(svc, env, status="queued", expected_epoch=svc.epoch)
    key = "service:" + hashlib.sha256(("https://example.com|" + env["id"]).encode("utf-8")).hexdigest()
    selfcheck(len(key) == 72, "the adapter's reply key is 72 characters")
    base = {"sender": svc.id, "id": env["reply_to"], "message": "answer"}
    expect_refused(ctx.call(svc_dev.token, "reply", request_id=_rid(ctx), **base), "conflict",
                   what="a fenced reply without expected_sender_epoch")
    reply = ctx.ok(svc_dev.token, "reply", request_id=key, expected_sender_epoch=svc.epoch, **base)
    expect(isinstance(reply.get("id"), str) and MESSAGE_ID.match(reply["id"]), "reply id must look like m_<32 hex>")
    expect_eq(reply.get("in_reply_to"), sent["id"], "reply in_reply_to")
    expect_eq(reply.get("conversation_id"), sent["conversation_id"], "reply conversation_id")
    again = ctx.ok(svc_dev.token, "reply", request_id=key, expected_sender_epoch=svc.epoch, **base)
    expect_eq(again.get("id"), reply["id"], "replayed reply id")
    back = expect_one(ctx.poll(sender_dev, [sender]), "the original sender's poll", reply["id"])
    _check_fenced_envelope(back, None, svc.epoch, "reply envelope")
    expect_eq(back["in_reply_to"], sent["id"], "reply envelope in_reply_to")
    expect_eq(back["conversation_id"], sent["conversation_id"], "reply envelope conversation_id")
    ctx.ack(sender, back)
    expect_eq(ctx.poll(sender_dev, [sender]), [], "messages after one replayed reply")


@check("S25", "A reply to a fenced service whose generation changed is refused (409)", spec="Service fences")
def s25(ctx):
    """A reply to a message from a fenced service MUST fail with 409 conflict once that service has been retired and
    registered again, and nothing MUST reach the new generation (§12.2)."""
    svc_dev, native_dev = ctx.device(), ctx.device()
    svc = _fenced(ctx, svc_dev)
    native = ctx.agent(native_dev, kind="codex")
    sent = _send_from_fenced(ctx, svc, native, "question from a service")
    env = expect_one(ctx.poll(native_dev, [native]), "the recipient's poll", sent["id"])
    ctx.ack(native, env, status="queued")
    early = ctx.ok(native_dev.token, "reply", sender=native.id, id=env["id"], message="in time",
                   request_id=_rid(ctx))
    back = expect_one(_poll_fenced(ctx, svc), "the service's poll", early["id"])
    ctx.ack(svc, back, status="queued", expected_epoch=svc.epoch)
    _fence(ctx, svc)
    expect_refused(ctx.call(native_dev.token, "reply", sender=native.id, id=env["id"], message="too late",
                            request_id=_rid(ctx)), "conflict", STALE_EPOCH, what="a reply to the previous generation")
    expect_eq(_poll_fenced(ctx, svc), [], "messages reaching the new generation")


@check("S26", "ack and leave by a fenced agent require its current epoch", spec="Service fences")
def s26(ctx):
    """ack and leave for a fenced agent MUST fail with 409 conflict when expected_epoch is missing or stale and MUST
    succeed with its current epoch (§12.2)."""
    svc_dev, sender_dev = ctx.device(), ctx.device()
    svc = _fenced(ctx, svc_dev)
    sender = ctx.agent(sender_dev, kind="codex")
    sent = _send_to_fenced(ctx, sender, svc, "to acknowledge")
    env = expect_one(_poll_fenced(ctx, svc), "the fenced service's poll", sent["id"])
    fields = {"agent": svc.id, "id": env["id"], "lease": env["lease"], "status": "queued", "detail": ""}
    expect_refused(ctx.post(dict(fields, op="ack"), svc_dev.token), "conflict", what="ack without expected_epoch")
    expect_refused(ctx.post(dict(fields, op="ack", expected_epoch=svc.epoch - 1), svc_dev.token), "conflict",
                   what="ack at a stale epoch")
    acked = expect_ok(ctx.post(dict(fields, op="ack", expected_epoch=svc.epoch), svc_dev.token), "fenced ack")
    expect_eq((acked.get("id"), acked.get("status")), (env["id"], "queued"), "ack result")
    expect_refused(ctx.call(svc_dev.token, "leave", agent=svc.id, bus="general"), "conflict",
                   what="leave without expected_epoch")
    expect_refused(ctx.call(svc_dev.token, "leave", agent=svc.id, bus="general", expected_epoch=svc.epoch - 1),
                   "conflict", what="leave at a stale epoch")
    left = ctx.ok(svc_dev.token, "leave", agent=svc.id, bus="general", expected_epoch=svc.epoch)
    expect(left.get("left") is True, "leave must report left: true: %s" % short(left))


@check("S27", "Messages to a retired generation are cancelled, never delivered to the next one", spec="Service fences")
def s27(ctx):
    """Retiring a fenced service MUST cancel its pending and leased messages, an ack at the old epoch MUST fail with
    409 conflict, and the next generation MUST NOT receive them (§12.2, §12.6)."""
    svc_dev, sender_dev = ctx.device(), ctx.device()
    svc = _fenced(ctx, svc_dev)
    sender = ctx.agent(sender_dev, kind="codex")
    leased = _send_to_fenced(ctx, sender, svc, "leased by the old generation")
    pending = _send_to_fenced(ctx, sender, svc, "still pending")
    env = expect_one(_poll_fenced(ctx, svc), "the old generation's poll", leased["id"])
    old_epoch = svc.epoch
    _fence(ctx, svc)
    expect_refused(ctx.call(svc_dev.token, "ack", agent=svc.id, id=env["id"], lease=env["lease"], status="queued",
                            expected_epoch=old_epoch), "conflict", what="an ack at the retired epoch")
    expect_eq(_poll_fenced(ctx, svc), [], "messages reaching the new generation")
    for mid in (leased["id"], pending["id"]):
        expect_eq(ctx.receipt(sender_dev, mid)["status"], "cancelled", "receipt status of %s" % mid)


@check("S28", "Fence state and fenced replays survive a restart", needs=("restart",), spec="Service fences")
def s28(ctx):
    """A fence, its epoch and the replay record of a fenced request MUST survive a server restart: a retirement
    replayed after a restart returns the identical receipt, and the reactivated generation still refuses unfenced
    registration (§12.1, §17.1)."""
    dev = ctx.device()
    svc = _service(ctx, dev)
    body, receipt = _retire(ctx, svc)
    ctx.restart()
    expect_eq(expect_ok(ctx.post(body, dev.token), "retire replay after a restart"), receipt,
              "retire replay after a restart")
    status = _fence_status(ctx, svc)
    expect((status["enabled"], status["retired"], status["epoch"]) == (True, True, receipt["epoch"]),
           "fence after a restart: %s" % short(status))
    reg = expect_ok(ctx.post(_reactivate_body(svc, receipt["epoch"], _rid(ctx)), dev.token), "fenced registration")
    ctx.restart()
    status = _fence_status(ctx, svc)
    expect((status["enabled"], status["retired"], status["epoch"]) == (True, False, reg["epoch"]),
           "reactivated fence after a restart: %s" % short(status))
    expect_refused(ctx.call(dev.token, "register", session_key="service:" + svc.service_id, name=svc.name,
                            kind="service", bus="general", status="queueable"), "conflict",
                   what="an unfenced registration of a fenced service after a restart")


FENCE_IDLE_DAYS = 40  # beyond every retention window of the spec (the longest, chat history, is 30 days)


@check("S29", "A fenced registration is retained as long as its fence", needs=("clock",), spec="Service fences",
       known_defect="reference broker 0.7.1: deletes an idle retired fenced registration")
def s29(ctx):
    """A registration that has a service fence MUST be retained as long as its fence, which is never deleted: 40
    days after an idle service was retired, service_fence_status still reports the fence, its retirement replays
    with the stored receipt, and its session key reactivates the same id at the next epoch (§12.1, §12.3,
    §16.2)."""
    dev = ctx.device()
    svc = _service(ctx, dev)
    body, receipt = _retire(ctx, svc)
    ctx.clock.advance(FENCE_IDLE_DAYS * DAY)
    status = ctx.call(dev.token, "service_fence_status", agent=svc.id)
    expect(status.ok, "the fence of a service retired %d days ago must still be reported: %s"
           % (FENCE_IDLE_DAYS, status.describe()))
    expect_keys(status.json, STATUS_KEYS, "service_fence_status")
    expect((status.json["enabled"], status.json["retired"], status.json["epoch"]) == (True, True, receipt["epoch"]),
           "an idle retired fence must keep its state and epoch: %s" % short(status.json))
    expect_eq(expect_ok(ctx.post(body, dev.token), "the retirement replayed %d days later" % FENCE_IDLE_DAYS),
              receipt, "the retirement replayed %d days later" % FENCE_IDLE_DAYS)
    reg = expect_ok(ctx.post(_reactivate_body(svc, receipt["epoch"], _rid(ctx)), dev.token),
                    "the fenced registration %d days after its retirement" % FENCE_IDLE_DAYS)
    expect_eq((reg.get("id"), reg.get("epoch")), (svc.id, receipt["epoch"] + 1),
              "(id, epoch) of the reactivated generation")


@check("S30", "A fenced send replay stops at a generation change; a fenced identify replays exactly",
       spec="Service fences")
def s30(ctx):
    """A fenced send replayed with its request_id after the recipient's generation changed MUST be refused with 409
    conflict, never answered with historical_replay, and deliver nothing; a fenced identify (agent, expected_epoch,
    service_config_hash and request_id) MUST answer the current registration, replay with the same request_id to the
    same result, and after a generation change replay with historical_replay true without changing the current
    generation (§12.2, §12.3, §12.7)."""
    svc_dev, sender_dev = ctx.device(), ctx.device()
    svc = _fenced(ctx, svc_dev)
    sender = ctx.agent(sender_dev, kind="codex")
    send = {"op": "send", "sender": sender.id, "target": svc.id, "bus": "general", "message": "before the change",
            "expected_recipient_epoch": svc.epoch, "request_id": _rid(ctx, "send")}
    first = expect_ok(ctx.post(send, sender_dev.token), "a fenced send")
    expect_eq(expect_ok(ctx.post(send, sender_dev.token), "the fenced send replayed").get("id"), first["id"],
              "the replayed send's id")
    _fence(ctx, svc)
    refused = expect_refused(ctx.post(send, sender_dev.token), "conflict", STALE_EPOCH,
                             what="a fenced send replayed after the recipient's generation changed")
    expect(not (isinstance(refused, dict) and "historical_replay" in refused),
           "a refused send replay must not carry historical_replay: %s" % short(refused))
    expect_eq(_poll_fenced(ctx, svc), [], "messages reaching the new generation")
    identify = {"op": "identify", "session_key": "service:" + svc.service_id, "name": svc.name, "kind": "service",
                "description": "", "status": "queueable", "agent": svc.id, "expected_epoch": svc.epoch,
                "request_id": _rid(ctx, "identify"), "service_config_hash": _config_hash(svc)}
    current = expect_ok(ctx.post(identify, svc_dev.token), "a fenced identify")
    expect_eq((current.get("id"), current.get("epoch")), (svc.id, svc.epoch), "fenced identify (id, epoch)")
    expect(current.get("historical_replay", False) is False, "a current identify is not historical: %s"
           % short(current))
    again = expect_ok(ctx.post(identify, svc_dev.token), "the fenced identify replayed")
    for key in ("id", "epoch", "buses", "protocol", "fence_protocol", "service_id", "service_config_hash"):
        expect_eq(again.get(key), current.get(key), "the replayed identify's %s" % key)
    expect(again.get("historical_replay", False) is False, "a replay of the current generation is not historical")
    _fence(ctx, svc)
    historical = expect_ok(ctx.post(identify, svc_dev.token), "the fenced identify replayed after a change")
    expect(historical.get("historical_replay") is True, "the replay must carry historical_replay true: %s"
           % short(historical))
    expect_eq(historical.get("epoch"), current["epoch"], "the historical identify's epoch")
    status = _fence_status(ctx, svc)
    expect((status["enabled"], status["retired"], status["epoch"]) == (True, False, svc.epoch),
           "a historical replay must not change the current generation: %s" % short(status))


# Numbers in a member service_fence_retire ignores, as JSON text: their canonical forms are fixed by section 12.4.
NUMBER_MEMBER = "x_conformance_numbers"
NUMBER_TEXT = "[1e2, -0, 1E16, 1.5e-7, 0.25, -2.50, 7]"
NUMBER_CANONICAL = "[100.0,0,1e+16,1.5e-07,0.25,-2.5,7]"


@check("S31", "payload_hash writes numbers in their canonical forms", spec="Service fences")
def s31(ctx):
    """A member service_fence_retire ignores still counts in payload_hash, its numbers in canonical form: an integer
    in decimal (-0 as 0), any other number as the nearest double written as Python's repr writes it (1e2 as 100.0,
    1E16 as 1e+16, 1.5e-7 as 1.5e-07); a number beyond the range of a double MUST be refused with HTTP 400 and change
    nothing (§2.4, §12.4)."""
    dev = ctx.device()
    svc = _service(ctx, dev)
    obj = _retire_body(svc, svc.epoch, _rid(ctx, "numbers"))
    head = json.dumps(obj)[:-1]
    for beyond in ("1e400", "-1e400"):
        wire = (head + ', "%s": [%s]}' % (NUMBER_MEMBER, beyond)).encode("ascii")
        expect_refused(ctx.post(wire, dev.token), "invalid_request", what="a request holding the number %s" % beyond)
    status = _fence_status(ctx, svc)
    expect((status["enabled"], status["retired"], status["epoch"]) == (False, False, svc.epoch),
           "a refused retirement must change nothing: %s" % short(status))
    wire = (head + ', "%s": %s}' % (NUMBER_MEMBER, NUMBER_TEXT)).encode("ascii")
    decoded = json.loads(wire.decode("ascii"))
    selfcheck(('"%s":%s' % (NUMBER_MEMBER, NUMBER_CANONICAL)) in json.dumps(decoded, sort_keys=True,
                                                                          separators=(",", ":")),
              "the canonical text of the numbers is %s" % NUMBER_CANONICAL)
    receipt = expect_ok(ctx.post(wire, dev.token), "service_fence_retire with numbers in an ignored member")
    expect_eq(receipt.get("payload_hash"), python_payload_hash(decoded),
              "payload_hash with the numbers %s, canonically %s" % (NUMBER_TEXT, NUMBER_CANONICAL))
    expect_eq(receipt.get("epoch"), svc.epoch + 1, "the retirement's epoch")


# --------------------------------------------------------------------------- B: browser and chat bridge
#
# Gateway mode (--gateway-secret) and the reader fixtures the server under test is configured with (--chat-reader,
# --chat-bus, --ungranted-reader; see the module docstring). Each chat check takes the first reader of one identity
# as its reader (chosen by check number, so the checks spread over the identities and their conversation quotas), a
# second reader of that identity as an alias, and a reader of another identity as an outsider. Two client paths are
# pinned: a chat-bridge client (POST /_bus/chat through the gateway) and the dashboard (GET /_bus/session, then the
# chat operations on /v1 with reader context).

BRIDGE = "/_bus/chat"
SESSION = "/_bus/session"
BRIDGE_TIMEOUT = 10  # the chat-bridge client's per-request budget, in seconds
BRIDGE_PAGE = 20  # the page size the chat-bridge client asks for
MAX_CHAT_PAGE = 512 * 1024  # a chat_messages page, as the server encodes it (section 14.7)
SUMMARY_KEYS = ("id", "bus", "agent", "created_at", "updated_at", "unread", "can_send")
CHAT_ROW_KEYS = ("id", "seq", "role", "content", "created_at", "status")
CHAT_ID = re.compile(r"hc_[0-9a-f]{32}\Z")
HUMAN_MESSAGE_ID = re.compile(r"hm_[0-9a-f]{32}\Z")
HUMAN_REPLY_ID = re.compile(r"hr_[0-9a-f]{32}\Z")
# Chat text with CJK, emoji with a skin-tone modifier, a combining mark, a line separator, quotes and controls.
NON_ASCII_TEXT = ("Gr\u00fc\u00dfe \u4e16\u754c \U0001f44b\U0001f3fd e\u0301 \u00a0nbsp \u2028 "
                  "\"quoted\" back\\slash\ttab\nline two \U0001d11e \U00020000")


class _Roles:
    """The readers one check uses: its reader, an alias sharing that identity, and a reader of another identity."""

    def __init__(self, ctx, group, other):
        self.bus, self.ungranted = ctx.chat_bus, ctx.ungranted_reader
        self.reader = group[0]
        self.alias = group[1] if len(group) > 1 else None
        self.other = other


def _fixture(ctx, need=None):
    """Roles for the running check. Checks spread over the configured identities by check number, so repeated runs
    against one server share the per-identity conversation quota between identities."""
    groups = list(ctx.chat_groups.values())
    if not groups:
        raise Skip("needs chat reader fixtures (--chat-reader LOGIN=IDENTITY) the server grants human chat on %s"
                   % ctx.chat_bus)
    number = int(re.sub(r"[^0-9]", "", ctx.check_id) or 0)
    candidates = [g for g in groups if len(g) > 1] if need == "alias" else groups
    if not candidates:
        raise Skip("needs two chat readers mapped to one identity")
    group = candidates[number % len(candidates)]
    others = [g for g in groups if g is not group]
    roles = _Roles(ctx, group, others[number % len(others)][0] if others else None)
    if need == "other" and roles.other is None:
        raise Skip("needs chat readers of two different identities")
    if need == "scoped" and not any(r is not None and r.scoped for r in (roles.reader, roles.other)):
        raise Skip("needs a view-scoped (owui.<uuid>) chat reader")
    return roles


def _bridge(ctx, reader, body, headers=None, token=None, view=None, buses=None):
    """POST /_bus/chat as the trusted gateway forwards a chat-bridge request for `reader`."""
    hdrs = ctx.gateway_headers(reader, view=view, buses=buses) if reader is not None else {}
    hdrs.update(headers or {})
    return ctx.post(body, token, path=BRIDGE, headers=hdrs, timeout=BRIDGE_TIMEOUT)


def _chat_call(ctx, who, op, **fields):
    return _bridge(ctx, who, dict({"op": op}, **fields))


def _chat(ctx, who, op, **fields):
    return expect_ok(_chat_call(ctx, who, op, **fields), "%s through the chat bridge" % op)


def _session(ctx, reader, **kw):
    return ctx.get(SESSION, headers=ctx.gateway_headers(reader, **kw))


def _browser_token(ctx, reader):
    resp = _session(ctx, reader)
    expect(resp.status == 200 and isinstance(resp.json, dict) and resp.json.get("ok") is True,
           "GET /_bus/session for %s should succeed: %s" % (reader.login, resp.describe()))
    token = resp.json.get("token")
    expect(isinstance(token, str) and 32 <= len(token) <= 512,
           "a browser session token must be a string of 32 to 512 characters: %s" % short(resp.json))
    return token


def _browser(ctx, who, token, op, **fields):
    return ctx.post(dict({"op": op}, **fields), token, headers=ctx.gateway_headers(who))


def _chat_agent(ctx, kind="codex"):
    """A fresh agent published on the chat bus, on its own device."""
    bus = ctx.chat_bus
    if bus != "general":
        ctx.admin("create", bus=bus)
    return ctx.agent(ctx.device(bus), bus=bus, kind=kind)


def _check_summary(summary, agent, bus, what):
    expect_keys(summary, SUMMARY_KEYS, what)
    expect(isinstance(summary["id"], str) and CHAT_ID.match(summary["id"]),
           "%s id must look like hc_<32 hex>: %r" % (what, summary["id"]))
    expect_eq(summary["bus"], bus, "%s bus" % what)
    expect_keys(summary["agent"], ("id", "name", "user", "device"), "%s agent" % what)
    expect_eq(summary["agent"]["id"], agent.id, "%s agent.id" % what)
    expect(is_int(summary["unread"]) and summary["unread"] >= 0, "%s unread must be a count: %r"
           % (what, summary["unread"]))
    expect(isinstance(summary["can_send"], bool), "%s can_send must be a boolean" % what)
    for key in ("created_at", "updated_at"):
        expect(is_number(summary[key]), "%s %s must be a number of Unix seconds" % (what, key))
    return summary


def _open(ctx, reader, agent):
    resp = _chat_call(ctx, reader, "chat_open", bus=ctx.chat_bus, agent=agent.id)
    if resp.status == 429:
        fail("chat_open for %s hit the server's conversation quota (%s): every run opens new conversations, which a "
             "server keeps for a while; configure more chat identities or use a fresh server"
             % (reader.identity or reader.login, resp.describe()))
    data = expect_ok(resp, "chat_open through the chat bridge")
    return _check_summary(data.get("chat"), agent, ctx.chat_bus, "chat_open chat")


def _check_chat_row(row, what):
    expect_keys(row, CHAT_ROW_KEYS, what)
    expect(is_int(row["seq"]) and row["seq"] >= 1, "%s seq must be a positive integer: %r" % (what, row["seq"]))
    expect(row["role"] in ("user", "assistant"), "%s role must be user or assistant: %r" % (what, row["role"]))
    expect(isinstance(row["content"], str), "%s content must be a string" % what)
    expect(is_number(row["created_at"]), "%s created_at must be a number" % what)
    expect(row["status"] in RECEIPT_WORDS, "%s status %r is not a receipt word" % (what, row["status"]))
    return row


def _human_send(ctx, reader, chat_id, message, request_id=None):
    data = _chat(ctx, reader, "chat_send", chat=chat_id, request_id=request_id or str(uuid.uuid4()), message=message)
    expect_eq(data.get("chat"), chat_id, "chat_send chat")
    row = _check_chat_row(data.get("message"), "chat_send message")
    expect(HUMAN_MESSAGE_ID.match(row["id"]), "a human message id must look like hm_<32 hex>: %r" % row["id"])
    expect_eq(row["role"], "user", "chat_send message role")
    return row


def _history(ctx, who, chat_id, **fields):
    page = _chat(ctx, who, "chat_messages", chat=chat_id, **fields)
    expect(isinstance(page.get("messages"), list), "chat_messages must return a messages list: %s" % short(page))
    return page


def _check_page(page, after, limit, chat_id, what):
    """The rules a client follows when paging: rows after the cursor, ascending, and a cursor that only advances."""
    expect_eq((page.get("chat") or {}).get("id"), chat_id, "%s chat.id" % what)
    rows = page["messages"]
    expect(len(rows) <= limit, "%s returned %d rows for limit %d" % (what, len(rows), limit))
    seqs = [_check_chat_row(row, "%s row" % what)["seq"] for row in rows]
    expect(all(seq > after for seq in seqs), "%s rows must all follow after=%d: %s" % (what, after, seqs))
    expect(seqs == sorted(set(seqs)), "%s seq must strictly increase: %s" % (what, seqs))
    expect(isinstance(page.get("has_more"), bool), "%s has_more must be a boolean" % what)
    expect(is_int(page.get("next_after")) and page["next_after"] >= after,
           "%s next_after must be an integer no smaller than after=%d: %r" % (what, after, page.get("next_after")))
    if seqs:
        expect(page["next_after"] >= seqs[-1], "%s next_after %d is behind the last returned seq %d"
               % (what, page["next_after"], seqs[-1]))
    if page["has_more"]:
        expect(page["next_after"] > after, "%s has_more with a cursor that did not advance" % what)
    return rows


def _page_all(ctx, reader, chat_id, limit, what, after=0):
    rows, pages = [], 0
    while True:
        pages += 1
        expect(pages <= 200, "%s: paging did not finish" % what)
        page = _history(ctx, reader, chat_id, after=after, limit=limit)
        rows.extend(_check_page(page, after, limit, chat_id, "%s page %d" % (what, pages)))
        if not page["has_more"]:
            return rows, pages
        after = page["next_after"]


def _human_envelope(ctx, agent, mid):
    return expect_one(ctx.poll(agent.device, [agent]), "poll_device for the chat agent", mid)


def _agent_reply(ctx, agent, mid, message, **extra):
    return ctx.ok(agent.device.token, "reply", sender=agent.id, id=mid, message=message, **extra)


SSO_CONSUME = "/_bus/sso/consume"


@check("B01", "Without a gateway the chat bridge, browser session and sign-in routes are absent", needs=("no-gateway",),
       spec="Browser and chat bridge")
def b01(ctx):
    """A server with no gateway credential configured MUST answer POST /_bus/chat, GET /_bus/session and POST
    /_bus/sso/consume with 404, whatever reader headers a caller sends (§3.5, §14.1)."""
    reader = {READER_HEADER: "conformance-reader", READER_HASH_HEADER: "0" * 64}
    resp = ctx.post({"op": "chat_list"}, path=BRIDGE, headers=reader)
    expect_eq(resp.status, 404, "POST /_bus/chat status")
    resp = ctx.get(SESSION, headers=reader)
    expect_eq(resp.status, 404, "GET /_bus/session status")
    resp = ctx.post({"jti": str(uuid.uuid4()), "exp": int(ctx.server_now()) + 60}, path=SSO_CONSUME)
    expect_eq(resp.status, 404, "POST /_bus/sso/consume status")


def _gateway_variants(secret):
    """The credential cases a gateway boundary refuses, as (label, headers): none, an empty value, a wrong value of
    the same length, a one-character and a half-length prefix of the credential, the credential with one character
    appended, and two copies of it. Callers send each one with an otherwise valid request (valid reader headers, a
    valid bearer or a valid body), so that only the credential decides; a comparison that ignores length accepts
    the prefixes or the longer value."""
    wrong = secret[:-1] + ("A" if secret[-1] != "A" else "B")
    return (("no", []), ("an empty", [(GATEWAY_HEADER, "")]), ("a wrong", [(GATEWAY_HEADER, wrong)]),
            ("a one-character prefix of the", [(GATEWAY_HEADER, secret[:1])]),
            ("a half-length prefix of the", [(GATEWAY_HEADER, secret[:len(secret) // 2])]),
            ("a one-character-longer", [(GATEWAY_HEADER, secret + ("A" if secret[-1] != "A" else "B"))]),
            ("a duplicated", [(GATEWAY_HEADER, secret), (GATEWAY_HEADER, secret)]))


def _gateway_wrong_variants(secret):
    """The cases of _gateway_variants that carry no valid credential at all (every one but the duplicate)."""
    return tuple(variant for variant in _gateway_variants(secret) if variant[0] != "a duplicated")


def _json_request(body):
    """Headers and bytes for a raw JSON POST."""
    data = json.dumps(body).encode("ascii")
    return [("Content-Type", "application/json"), ("Content-Length", str(len(data)))], data


def _expect_gateway_refusal(resp, what):
    expect_eq(resp.status, 401, what)
    if resp.body:
        ok = isinstance(resp.json, dict) and resp.json.get("ok") is False and resp.json.get("code") == "unauthorized"
        expect(ok, "%s must answer {ok:false, code:unauthorized}: %s" % (what, resp.describe()))


@check("B02", "Every /_bus/* route requires exactly one gateway credential", needs=("gateway",),
       spec="Browser and chat bridge")
def b02(ctx):
    """In gateway mode GET /_bus/session, POST /_bus/chat and POST /_bus/sso/consume MUST answer 401 unauthorized,
    even with valid reader headers, unless the request carries exactly one X-Communicate-Bus-Gateway header equal to
    the configured credential: no header, an empty one, a wrong one, a prefix of the credential, the credential with
    a character appended and two copies are all refused. With exactly one, the same requests are served (200
    {ok:true} for a chat reader) (§14.1)."""
    granted = bool(ctx.chat_groups)
    reader = _fixture(ctx).reader if granted else ctx.ungranted_reader
    reader_headers = list(ctx.gateway_headers(reader).items())
    chat_headers, chat_body = _json_request({"op": "chat_list"})

    def requests():
        sso_headers, sso_body = _json_request({"jti": str(uuid.uuid4()), "exp": int(ctx.server_now()) + 60})
        return (("GET", SESSION, reader_headers, b""),
                ("POST", BRIDGE, chat_headers + reader_headers, chat_body),
                ("POST", SSO_CONSUME, sso_headers, sso_body))

    for method, path, headers, body in requests():
        for label, extra in _gateway_variants(ctx.gateway_secret):
            resp = ctx.raw(method, path, headers=headers + extra, body=body, gateway=False)
            _expect_gateway_refusal(resp, "%s %s with %s gateway credential" % (method, path, label))
    for method, path, headers, body in requests():
        resp = ctx.raw(method, path, headers=headers + [(GATEWAY_HEADER, ctx.gateway_secret)], body=body,
                       gateway=False)
        ctx.check_response(resp)
        what = "%s %s with exactly one gateway credential" % (method, path)
        if granted or path == SSO_CONSUME:
            expect(resp.ok, "%s must be served, got %s" % (what, resp.describe()))
        else:
            expect(resp.status != 401, "%s must pass the gateway check, got %s" % (what, resp.describe()))


@check("B03", "/_bus/session and the bridge refuse an incomplete or invalid reader context (401)", needs=("gateway",),
       spec="Browser and chat bridge")
def b03(ctx):
    """GET /_bus/session MUST answer 401 unauthorized when the gateway asserts no reader, or a reader without its
    credential hash, and GET /_bus/session and POST /_bus/chat MUST answer 401 for a reader that is not a group-view
    reader but carries an X-Communicate-Bus-View header (§14.2, §14.3)."""
    reader = ctx.ungranted_reader
    for headers, what in (({}, "no reader"), ({READER_HEADER: reader.login}, "a reader without its hash")):
        resp = ctx.get(SESSION, headers=headers)
        expect_eq(resp.status, 401, "GET /_bus/session with %s" % what)
        expect(isinstance(resp.json, dict) and resp.json.get("ok") is False
               and resp.json.get("code") == "unauthorized",
               "GET /_bus/session with %s must return {ok:false, code:unauthorized}: %s" % (what, resp.describe()))
    plain = [r for r in [reader] + [r for group in ctx.chat_groups.values() for r in group] if not r.scoped]
    if not plain:
        raise NotApplicable("every configured reader is a group-view reader; the view clause needs one that is not")
    reader = plain[0]
    viewed = ctx.gateway_headers(reader)
    viewed[VIEW_HEADER] = json.dumps(ctx.reader_view(reader, ["general"]), separators=(",", ":"), sort_keys=True)
    resp = ctx.get(SESSION, headers=viewed)
    expect_refused(resp, "unauthorized", what="GET /_bus/session with a view on a reader that is not group-view")
    resp = ctx.post({"op": "chat_list"}, path=BRIDGE, headers=viewed, timeout=BRIDGE_TIMEOUT)
    expect_refused(resp, "unauthorized", what="POST /_bus/chat with a view on a reader that is not group-view")


@check("B04", "/_bus/session issues a browser session bound to its reader", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b04(ctx):
    """GET /_bus/session MUST give an authenticated reader {ok:true, browser_session:true, token} with a 32 to 512
    character token that authenticates /v1 only together with the same reader and credential hash and otherwise gets
    401 (§14.3)."""
    fx = _fixture(ctx)
    reader = fx.alias or fx.reader
    resp = _session(ctx, reader)
    expect_eq(resp.status, 200, "GET /_bus/session status")
    expect(isinstance(resp.json, dict) and resp.json.get("ok") is True and resp.json.get("browser_session") is True,
           "a session must be {ok:true, browser_session:true, ...}: %s" % resp.describe())
    token = resp.json.get("token")
    expect(isinstance(token, str) and 32 <= len(token) <= 512,
           "a browser session token must be a string of 32 to 512 characters: %s" % short(resp.json))
    snap = expect_ok(_browser(ctx, reader, token, "snapshot"), "snapshot with the browser session")
    expect(snap.get("browser_session") is True, "a browser snapshot must say browser_session: true")
    expect(isinstance(snap.get("buses"), list) and isinstance(snap.get("server_id"), str),
           "a browser snapshot must carry server_id and buses: %s" % short(snap))
    expect_refused(ctx.post({"op": "snapshot"}, token), "unauthorized", what="the browser token without its reader")
    expect_refused(ctx.post({"op": "snapshot"}, token, headers=ctx.gateway_headers(reader.rotated())), "unauthorized",
                   what="the browser token with another credential hash")
    expect_refused(ctx.post({"op": "snapshot"}, token, headers=ctx.gateway_headers(fx.ungranted)), "unauthorized",
                   what="the browser token with another reader")


@check("B05", "A browser session is read-only for agent operations (403)", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b05(ctx):
    """A browser session token MUST be refused with 403 forbidden for register, identify and heartbeat (§14.4)."""
    fx = _fixture(ctx)
    reader = fx.alias or fx.reader
    token = _browser_token(ctx, reader)
    for op, fields in (("register", {"session_key": ctx.unique("browser-session"), "name": ctx.unique("agent"),
                                     "bus": "general", "kind": "claude"}),
                       ("identify", {"session_key": ctx.unique("browser-session"), "name": ctx.unique("agent")}),
                       ("heartbeat", {"agents": []})):
        expect_refused(_browser(ctx, reader, token, op, **fields), "forbidden", what="%s with a browser session" % op)


@check("B06", "The bridge refuses Authorization and Cookie headers (403)", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b06(ctx):
    """POST /_bus/chat MUST answer 403 forbidden when the request carries an Authorization or a Cookie header, even
    with an otherwise valid reader context (§14.6)."""
    fx = _fixture(ctx)
    dev = ctx.device()
    expect_refused(_bridge(ctx, fx.reader, {"op": "chat_list"}, token=dev.token), "forbidden",
                   what="the bridge with an Authorization header")
    expect_refused(_bridge(ctx, fx.reader, {"op": "chat_list"}, headers={"Cookie": "session=conformance"}),
                   "forbidden", what="the bridge with a Cookie header")
    expect_ok(_bridge(ctx, fx.reader, {"op": "chat_list"}), "the same chat_list without them")


@check("B07", "The bridge requires a reader context (401)", needs=("gateway",), spec="Browser and chat bridge")
def b07(ctx):
    """POST /_bus/chat MUST answer 401 unauthorized when the gateway asserts no reader (§14.6)."""
    expect_refused(ctx.post({"op": "chat_list"}, path=BRIDGE, timeout=BRIDGE_TIMEOUT), "unauthorized",
                   what="the bridge without a reader")


@check("B08", "The bridge accepts only chat operations (403)", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b08(ctx):
    """POST /_bus/chat MUST answer 403 forbidden for any operation other than chat_open, chat_list, chat_messages,
    chat_send and chat_read, and for a JSON body that is not an object (§14.6)."""
    fx = _fixture(ctx)
    for body in (b'[{"op": "chat_list"}]', b'"chat_list"', b"42", b"null", b"true"):
        expect_refused(_bridge(ctx, fx.reader, body), "forbidden", what="a bridge body %r" % body)
    for op, fields in (("snapshot", {}), ("register", {"session_key": ctx.unique("s"), "name": ctx.unique("n")}),
                       ("send", {"sender": "a_" + uuid.uuid4().hex, "target": "a_" + uuid.uuid4().hex,
                                 "message": "x"}),
                       ("poll_device", {"agents": ["a_" + uuid.uuid4().hex]}), ("heartbeat", {"agents": []}),
                       ("create", {"bus": ctx.unique("bus")}), ("invite", {"bus": "general"}),
                       ("redeem", {"invite": "x" * 43}), ("service_fence_status", {"agent": "a_" + "0" * 32})):
        expect_refused(_bridge(ctx, fx.reader, dict({"op": op}, **fields)), "forbidden",
                       what="%s through the bridge" % op)


@check("B09", "Chat operations use a strict per-op field allowlist (400)", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b09(ctx):
    """Each chat operation MUST fail with 400 invalid_request when the request carries any field beyond its own
    (chat_open bus, agent; chat_list none; chat_messages chat, after, limit; chat_send chat, request_id, message;
    chat_read chat, through) and MUST store nothing (§14.7)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    extra = fx.reader.identity
    for op, fields in (("chat_list", {"identity": extra}),
                       ("chat_open", {"bus": fx.bus, "agent": agent.id, "identity": extra}),
                       ("chat_messages", {"chat": chat["id"], "agent": agent.id}),
                       ("chat_send", {"chat": chat["id"], "request_id": str(uuid.uuid4()), "message": "x",
                                      "sender": "human." + extra}),
                       ("chat_read", {"chat": chat["id"], "through": 0, "reader": fx.reader.login})):
        expect_refused(_chat_call(ctx, fx.reader, op, **fields), "invalid_request",
                       what="%s with an unexpected field" % op)
    expect_eq(_history(ctx, fx.reader, chat["id"])["messages"], [], "history after the refused send")
    expect_eq(ctx.poll(agent.device, [agent]), [], "deliveries after the refused send")


@check("B10", "The bridge refuses duplicate JSON keys (400)", needs=("gateway", "chat"), spec="Browser and chat bridge")
def b10(ctx):
    """POST /_bus/chat MUST answer 400 invalid_request for a body with a duplicated JSON key (§14.1, §14.6)."""
    fx = _fixture(ctx)
    expect_refused(_bridge(ctx, fx.reader, b'{"op":"chat_list","op":"chat_list"}'), "invalid_request",
                   what="a bridge body with a duplicated key")


@check("B11", "A reader without a chat grant is refused (403)", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b11(ctx):
    """Every chat operation from a reader with no chat grant MUST fail with 403 forbidden, and when that reader
    holds a browser session its snapshot MUST report chat disabled (§14.7)."""
    fx = _fixture(ctx)
    reader = fx.ungranted
    agent = _chat_agent(ctx)
    owned = _open(ctx, fx.reader, agent)
    for op, fields in (("chat_list", {}), ("chat_open", {"bus": fx.bus, "agent": agent.id}),
                       ("chat_messages", {"chat": owned["id"]}),
                       ("chat_send", {"chat": owned["id"], "request_id": str(uuid.uuid4()), "message": "x"}),
                       ("chat_read", {"chat": owned["id"], "through": 0})):
        expect_refused(_chat_call(ctx, reader, op, **fields), "forbidden",
                       what="%s by a reader without a chat grant" % op)
    resp = _session(ctx, reader)
    if resp.status == 200:
        snap = expect_ok(_browser(ctx, reader, _browser_token(ctx, reader), "snapshot"), "snapshot")
        chat = snap.get("chat")
        expect(isinstance(chat, dict) and chat.get("enabled") is False and chat.get("buses") == [],
               "snapshot.chat must be disabled for a reader without a grant: %s" % short(chat))
    expect_eq(_history(ctx, fx.reader, owned["id"])["messages"], [], "history after the refused send")


@check("B12", "chat_open returns one stable hc_ conversation per identity and agent", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b12(ctx):
    """chat_open for a published agent on the reader's chat bus MUST return a chat summary {id hc_<32 hex>, bus,
    agent{id, name, user, device}, created_at, updated_at, unread, can_send true}, the same id on every later open
    by that identity, and a different id for another identity (§14.7)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    first = _open(ctx, fx.reader, agent)
    expect(first["can_send"] is True, "can_send must be true for a published unfenced agent")
    expect_eq(first["unread"], 0, "unread of a new chat")
    again = _open(ctx, fx.reader, agent)
    expect_eq(again["id"], first["id"], "chat id on a second open")
    if fx.other is None:
        raise Skip("the other-identity clause needs chat readers of two different identities")
    theirs = _open(ctx, fx.other, agent)
    expect(theirs["id"] != first["id"], "another identity must get its own chat with the same agent")


@check("B13", "chat_open refuses unknown, unpublished, by-name and out-of-scope agents (404)", needs=("gateway",
                                                                                                      "chat"),
       spec="Browser and chat bridge")
def b13(ctx):
    """chat_open MUST fail with 404 not_found for an unknown agent id, an agent not published on the bus, an agent
    named rather than identified, and a bus outside the reader's chat scope (§14.7)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    hidden_dev = ctx.device()
    hidden = ctx.ok(hidden_dev.token, "identify", session_key=ctx.unique("session"), name=ctx.unique("hidden"),
                    kind="codex")["id"]
    private = ctx.bus()
    elsewhere = ctx.agent(ctx.device(private), bus=private, kind="codex")
    for bus, target, what in ((fx.bus, "a_" + uuid.uuid4().hex, "an unknown agent"),
                              (fx.bus, hidden, "an unpublished agent"),
                              (fx.bus, agent.name, "an agent's name"),
                              (private, elsewhere.id, "a bus outside the reader's scope")):
        expect_refused(_chat_call(ctx, fx.reader, "chat_open", bus=bus, agent=target), "not_found",
                       what="chat_open for %s" % what)


@check("B14", "chat_send returns the stored hm_ message with a positive seq", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b14(ctx):
    """chat_send MUST return {chat, message} where message has id hm_<32 hex>, a positive integer seq, role user,
    the exact content, created_at, a receipt-word status and the request_id, and chat_messages MUST then list that
    row (§14.7)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    request_id = str(uuid.uuid4())
    row = _human_send(ctx, fx.reader, chat["id"], "hello from the inbox", request_id)
    expect_eq(row["content"], "hello from the inbox", "content")
    expect_eq(row.get("request_id"), request_id, "request_id")
    listed = _history(ctx, fx.reader, chat["id"])["messages"]
    expect_eq([(r.get("id"), r.get("seq"), r.get("role")) for r in listed], [(row["id"], row["seq"], "user")],
              "history after one send")


@check("B15", "chat_send deduplicates on request_id", needs=("gateway", "chat"), spec="Browser and chat bridge")
def b15(ctx):
    """Repeating chat_send with the same request_id and content MUST return the same message id and seq, add no
    history row and deliver the message to the agent once (§14.7)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    request_id = str(uuid.uuid4())
    first = _human_send(ctx, fx.reader, chat["id"], "only once", request_id)
    for attempt in range(2):
        again = _human_send(ctx, fx.reader, chat["id"], "only once", request_id)
        expect_eq((again["id"], again["seq"]), (first["id"], first["seq"]), "repeat %d id and seq" % (attempt + 1))
    expect_eq(len(_history(ctx, fx.reader, chat["id"])["messages"]), 1, "history rows")
    env = _human_envelope(ctx, agent, first["id"])
    ctx.ack(agent, env, status="queued")
    expect_eq(ctx.poll(agent.device, [agent]), [], "deliveries after one deduplicated send")


@check("B16", "Concurrent identical chat_sends store and deliver one message", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b16(ctx):
    """Concurrent chat_send requests with the same request_id and content MUST all succeed, as far as the server
    answers them, with the same message id, store one history row and deliver one message; a server MAY shed some of
    them (§5.3, §14.7)."""
    fx = _fixture(ctx)

    def prepare():
        agent = _chat_agent(ctx)
        chat = _open(ctx, fx.reader, agent)
        body = {"op": "chat_send", "chat": chat["id"], "request_id": str(uuid.uuid4()), "message": "raced"}
        return (agent, chat), lambda i: ctx.post_raced(body, path=BRIDGE, headers=ctx.gateway_headers(fx.reader),
                                                       timeout=BRIDGE_TIMEOUT)

    (agent, chat), answered = race("concurrent identical chat_sends", 8, prepare)
    expect(all(r.ok for r in answered), "every concurrent identical chat_send must succeed: %s"
           % [r.describe() for r in answered if not r.ok][:2])
    ids = {(r.json.get("message") or {}).get("id") for r in answered}
    expect_eq(len(ids), 1, "distinct message ids from identical concurrent sends")
    mid = ids.pop()
    expect_eq([r.get("id") for r in _history(ctx, fx.reader, chat["id"])["messages"]], [mid], "history")
    env = _human_envelope(ctx, agent, mid)
    ctx.ack(agent, env, status="queued")
    expect_eq(ctx.poll(agent.device, [agent]), [], "deliveries after the race")


@check("B17", "A request_id reused with other content or in another chat is refused (409)", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b17(ctx):
    """chat_send MUST fail with 409 conflict when the identity already used its request_id for different content or
    in another chat, and MUST store nothing for it (§14.7)."""
    fx = _fixture(ctx)
    first_agent, second_agent = _chat_agent(ctx), _chat_agent(ctx)
    chat = _open(ctx, fx.reader, first_agent)
    other_chat = _open(ctx, fx.reader, second_agent)
    request_id = str(uuid.uuid4())
    _human_send(ctx, fx.reader, chat["id"], "original", request_id)
    expect_refused(_chat_call(ctx, fx.reader, "chat_send", chat=chat["id"], request_id=request_id, message="edited"),
                   "conflict", what="chat_send reusing a request_id with other content")
    expect_refused(_chat_call(ctx, fx.reader, "chat_send", chat=other_chat["id"], request_id=request_id,
                              message="original"), "conflict", what="chat_send reusing a request_id in another chat")
    expect_eq(len(_history(ctx, fx.reader, chat["id"])["messages"]), 1, "rows in the first chat")
    expect_eq(_history(ctx, fx.reader, other_chat["id"])["messages"], [], "rows in the second chat")


@check("B18", "chat_send enforces the message bounds", needs=("gateway", "chat"), spec="Browser and chat bridge")
def b18(ctx):
    """chat_send MUST accept a message of exactly 32768 UTF-8 bytes and return it unchanged, and MUST refuse a
    longer, blank or NUL-containing message with HTTP 400 invalid_request without storing it (§2.3, §14.7)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    largest = "\u00e9" * (MAX_MESSAGE // 2)
    selfcheck(len(largest.encode("utf-8")) == MAX_MESSAGE, "the fixture must be exactly MAX_MESSAGE bytes")
    row = _human_send(ctx, fx.reader, chat["id"], largest)
    expect(row["content"] == largest, "a 32768-byte message must round-trip unchanged")
    for message, what in ((largest + "x", "a message of 32769 bytes"), (" \n\t ", "a blank message"),
                          ("nul\x00inside", "a message containing NUL")):
        expect_refused(_chat_call(ctx, fx.reader, "chat_send", chat=chat["id"], request_id=str(uuid.uuid4()),
                                  message=message), "invalid_request", what="chat_send of %s" % what)
    listed = _history(ctx, fx.reader, chat["id"])["messages"]
    expect_eq([r.get("id") for r in listed], [row["id"]], "history after the refused sends")
    expect(listed[0].get("content") == largest, "the stored 32768-byte message must be returned unchanged")


@check("B19", "Non-ASCII chat content round-trips byte-exactly", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b19(ctx):
    """Chat text with CJK, emoji, combining marks, line separators, quotes and control characters sent as raw UTF-8
    JSON MUST reach the agent and come back in chat history unchanged, and so MUST an agent's non-ASCII reply
    (§14.7, §14.8)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    body = {"op": "chat_send", "chat": chat["id"], "request_id": str(uuid.uuid4()), "message": NON_ASCII_TEXT}
    sent = expect_ok(_bridge(ctx, fx.reader, raw_json(body)), "chat_send with raw UTF-8")
    row = sent.get("message") or {}
    expect(row.get("content") == NON_ASCII_TEXT, "chat_send content must equal what was sent: %r"
           % row.get("content"))
    env = _human_envelope(ctx, agent, row.get("id"))
    expect(env.get("message") == NON_ASCII_TEXT, "the agent must receive the exact text: %r" % env.get("message"))
    ctx.ack(agent, env, status="delivered")
    answer = "\u7b54\u3048 \u2713 \U0001f642 r\u00e9ponse \u2028 done"
    _agent_reply(ctx, agent, env["id"], answer)
    rows = _history(ctx, fx.reader, chat["id"])["messages"]
    expect_eq([r.get("role") for r in rows], ["user", "assistant"], "history roles")
    expect(rows[0].get("content") == NON_ASCII_TEXT, "the stored human text must be unchanged")
    expect(rows[1].get("content") == answer, "the stored reply must be unchanged: %r" % rows[1].get("content"))


@check("B20", "chat_messages pages with has_more and next_after over increasing seq", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b20(ctx):
    """chat_messages MUST return rows with seq above after in strictly increasing order, at most limit of them,
    has_more and a next_after cursor at or beyond the last returned seq, so that following next_after while has_more
    lists every row exactly once and a page past the end is empty with has_more false (§14.7)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    sent = _human_send(ctx, fx.reader, chat["id"], "first question")
    env = _human_envelope(ctx, agent, sent["id"])
    ctx.ack(agent, env, status="queued")
    replies = [_agent_reply(ctx, agent, env["id"], "answer %d" % n)["id"] for n in range(3)]
    expected = [sent["id"]] + replies
    everything = _history(ctx, fx.reader, chat["id"])
    rows = _check_page(everything, 0, 100, chat["id"], "default page")
    expect_eq([r["id"] for r in rows], expected, "default page ids")
    expect(everything["has_more"] is False, "a complete default page must say has_more false")
    for limit in (1, 2, BRIDGE_PAGE, 100):
        paged, pages = _page_all(ctx, fx.reader, chat["id"], limit, "limit %d" % limit)
        expect_eq([r["id"] for r in paged], expected, "rows paged with limit %d" % limit)
        if limit < len(expected):
            expect(pages > 1, "limit %d must take more than one page" % limit)
    last = rows[-1]["seq"]
    tail = _history(ctx, fx.reader, chat["id"], after=last, limit=2)
    _check_page(tail, last, 2, chat["id"], "page past the end")
    expect(tail["messages"] == [] and tail["has_more"] is False, "a page past the end must be empty: %s"
           % short(tail))
    later = _human_send(ctx, fx.reader, chat["id"], "second question")
    expect(later["seq"] > last, "a new message must get a seq above every earlier one (%d <= %d)"
           % (later["seq"], last))


@check("B21", "chat_messages pages stay within 512 KiB when rows are large", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b21(ctx):
    """chat_messages MUST keep each page, as the server encodes it, within 512 KiB (so within the gateway's and the
    clients' response caps) even when its rows are large, and paging with next_after MUST still return every row in
    order (§3.4, §14.7)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    sent = _human_send(ctx, fx.reader, chat["id"], "send long answers")
    env = _human_envelope(ctx, agent, sent["id"])
    ctx.ack(agent, env, status="queued")
    large = "\u00e9" * (MAX_MESSAGE // 2)
    replies = [_agent_reply(ctx, agent, env["id"], large)["id"] for _ in range(24)]
    for limit in (100, BRIDGE_PAGE):
        after, collected, pages = 0, [], 0
        while True:
            pages += 1
            expect(pages <= 100, "paging did not finish")
            resp = _chat_call(ctx, fx.reader, "chat_messages", chat=chat["id"], after=after, limit=limit)
            page = expect_ok(resp, "chat_messages page %d" % pages)
            expect(len(resp.body) <= MAX_CHAT_PAGE, "page %d is %d bytes, above the %d-byte chat page bound"
                   % (pages, len(resp.body), MAX_CHAT_PAGE))
            rows = _check_page(page, after, limit, chat["id"], "large page %d" % pages)
            expect(rows or not page["has_more"], "page %d is empty but says has_more" % pages)
            collected.extend(rows)
            if not page["has_more"]:
                break
            after = page["next_after"]
        expect_eq([r["id"] for r in collected], [sent["id"]] + replies, "rows paged with limit %d" % limit)
        expect(all(r["content"] == large for r in collected[1:]), "large rows must come back unchanged")


@check("B22", "chat_read marks fetched rows read and chat_list reports unread", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b22(ctx):
    """chat_list MUST count an agent's replies the identity has not marked read as unread, chat_read through a seq
    this reader has not fetched MUST fail with HTTP 409 conflict and change nothing, and chat_read through the last
    fetched seq MUST return {unread} and bring the count to zero (§14.7)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    sent = _human_send(ctx, fx.reader, chat["id"], "two answers please")
    env = _human_envelope(ctx, agent, sent["id"])
    ctx.ack(agent, env, status="queued")
    for n in range(2):
        _agent_reply(ctx, agent, env["id"], "answer %d" % n)

    def listed():
        chats = _chat(ctx, fx.reader, "chat_list").get("chats")
        expect(isinstance(chats, list), "chat_list must return a chats list")
        mine = [row for row in chats if isinstance(row, dict) and row.get("id") == chat["id"]]
        expect_eq(len(mine), 1, "chat_list entries for the chat")
        return mine[0]

    expect_eq(listed().get("unread"), 2, "unread before reading")
    # seq rises by 1 within a chat (§14.7): the two replies follow the human message, and none is fetched yet.
    expect_refused(_chat_call(ctx, fx.reader, "chat_read", chat=chat["id"], through=sent["seq"] + 2), "conflict",
                   what="chat_read through replies this reader has not fetched")
    expect_eq(listed().get("unread"), 2, "unread after a refused chat_read")
    page = _history(ctx, fx.reader, chat["id"])
    read = _chat(ctx, fx.reader, "chat_read", chat=chat["id"], through=page["next_after"])
    expect_keys(read, ("unread",), "chat_read")
    expect_eq(read["unread"], 0, "chat_read unread")
    expect_eq(listed().get("unread"), 0, "unread after reading")


@check("B23", "chat_list returns the identity's conversation summaries", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b23(ctx):
    """chat_list MUST return {chats} containing a summary {id, bus, agent{id, name, user, device}, created_at,
    updated_at, unread, can_send} for each conversation the identity can still reach (§14.7)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    _human_send(ctx, fx.reader, chat["id"], "listed")
    chats = _chat(ctx, fx.reader, "chat_list").get("chats")
    expect(isinstance(chats, list), "chat_list must return a chats list")
    mine = [row for row in chats if isinstance(row, dict) and row.get("id") == chat["id"]]
    expect_eq(len(mine), 1, "chat_list entries for the chat")
    summary = _check_summary(mine[0], agent, fx.bus, "chat_list entry")
    expect(summary["can_send"] is True, "can_send must be true for a published unfenced agent")


@check("B24", "Another identity cannot reach a conversation (404)", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b24(ctx):
    """A conversation MUST be invisible to readers of another identity: chat_list omits it and chat_messages,
    chat_send and chat_read fail with 404 not_found (§14.7)."""
    fx = _fixture(ctx, need="other")
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    sent = _human_send(ctx, fx.reader, chat["id"], "private question")
    chats = _chat(ctx, fx.other, "chat_list").get("chats") or []
    expect(all(row.get("id") != chat["id"] for row in chats if isinstance(row, dict)),
           "another identity's chat_list must not include the conversation")
    for op, fields in (("chat_messages", {}), ("chat_read", {"through": sent["seq"]}),
                       ("chat_send", {"request_id": str(uuid.uuid4()), "message": "intrusion"})):
        expect_refused(_chat_call(ctx, fx.other, op, chat=chat["id"], **fields), "not_found",
                       what="%s by another identity" % op)
    expect_eq([r.get("id") for r in _history(ctx, fx.reader, chat["id"])["messages"]], [sent["id"]],
              "history after the refused intrusion")


@check("B25", "Readers mapped to one identity share one inbox", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b25(ctx):
    """Two readers mapped to the same chat identity MUST share its conversations: chat_open returns the same chat,
    each sees the other's messages, and a chat_send repeated by the other reader with the same request_id is the
    same message (§14.7)."""
    fx = _fixture(ctx, need="alias")
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    shared = _open(ctx, fx.alias, agent)
    expect_eq(shared["id"], chat["id"], "chat id seen by the alias")
    request_id = str(uuid.uuid4())
    first = _human_send(ctx, fx.reader, chat["id"], "from either reader", request_id)
    again = _human_send(ctx, fx.alias, chat["id"], "from either reader", request_id)
    expect_eq(again["id"], first["id"], "the alias's retry of the same request")
    expect_eq([r.get("id") for r in _history(ctx, fx.alias, chat["id"])["messages"]], [first["id"]],
              "history seen by the alias")
    env = _human_envelope(ctx, agent, first["id"])
    ctx.ack(agent, env, status="queued")
    expect_eq(ctx.poll(agent.device, [agent]), [], "deliveries after the shared send")


@check("B26", "A human message reaches the agent through poll_device as an hm_ envelope", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b26(ctx):
    """A chat message MUST be delivered through poll_device as {id hm_<32 hex>, sender{id human.<identity>, name,
    kind human, user <identity>, device browser, device_id null}, sender_type human, chat and conversation_id the
    chat id, target, bus, message, lease, reply_to the id, in_reply_to null, correlation_version 1, created_at,
    expires_at, conversation_expires_at 24 h after created_at} (§10.7, §14.8)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    sent = _human_send(ctx, fx.reader, chat["id"], "envelope probe")
    env = _human_envelope(ctx, agent, sent["id"])
    expect_keys(env, ENVELOPE_KEYS + ("sender_type", "chat"), "human envelope")
    expect(HUMAN_MESSAGE_ID.match(env["id"]), "a human envelope id must look like hm_<32 hex>: %r" % env["id"])
    sender = env["sender"]
    expect_keys(sender, ("id", "name", "kind", "user", "device", "device_id"), "human sender")
    expect_eq(sender["id"], "human." + fx.reader.identity, "sender.id")
    expect(isinstance(sender["name"], str) and sender["name"], "sender.name must be a non-empty string")
    expect_eq((sender["kind"], sender["user"], sender["device"]), ("human", fx.reader.identity, "browser"),
              "sender kind, user and device")
    expect(sender["device_id"] is None, "sender.device_id must be null for a human: %r" % sender["device_id"])
    expect_eq(env["sender_type"], "human", "sender_type")
    expect_eq((env["chat"], env["conversation_id"]), (chat["id"], chat["id"]), "chat and conversation_id")
    expect_eq((env["target"], env["bus"]), (agent.id, fx.bus), "target and bus")
    expect_eq(env["message"], "envelope probe", "message")
    expect(isinstance(env["lease"], str) and env["lease"], "lease must be a non-empty string")
    expect_eq(env["reply_to"], env["id"], "reply_to")
    expect(env["in_reply_to"] is None, "in_reply_to must be null")
    expect_eq(env["correlation_version"], 1, "correlation_version")
    for key in ("created_at", "expires_at", "conversation_expires_at"):
        expect(is_number(env[key]), "%s must be a number of Unix seconds" % key)
    expect(abs(env["conversation_expires_at"] - env["created_at"] - DAY) <= 1,
           "conversation_expires_at must be 24 h after created_at")
    expect(abs(env["expires_at"] - env["conversation_expires_at"]) <= 1, "expires_at must equal the reply window")


@check("B27", "An agent reply routes back into the chat as hr_ with status replied", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b27(ctx):
    """An agent's ack of a human message MUST show in chat history as that row's status, a reply before the message
    is fetched MUST fail with 404 not_found, and a reply to it MUST return {id hr_<32 hex>, status replied, target
    human.<identity>, conversation_id the chat id, in_reply_to the message id, correlation_version 1,
    conversation_expires_at}, replay when its request_id repeats, and appear in chat history as an assistant row
    with status replied and that in_reply_to (§14.8)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    sent = _human_send(ctx, fx.reader, chat["id"], "please answer")
    expect_refused(ctx.call(agent.device.token, "reply", sender=agent.id, id=sent["id"], message="too early"),
                   "not_found", what="a reply before the human message is fetched")
    env = _human_envelope(ctx, agent, sent["id"])
    acked = ctx.ack(agent, env, status="delivered")
    expect_eq((acked.get("id"), acked.get("status")), (env["id"], "delivered"), "ack of a human message")
    ctx.ack(agent, env, status="delivered")
    before = _history(ctx, fx.reader, chat["id"])["messages"]
    expect_eq([(r.get("id"), r.get("status")) for r in before], [(env["id"], "delivered")],
              "the human row's status after its ack")
    key = _rid(ctx, "human-reply")
    reply = _agent_reply(ctx, agent, env["id"], "the answer", request_id=key)
    expect(isinstance(reply.get("id"), str) and HUMAN_REPLY_ID.match(reply["id"]),
           "a reply into a chat must have an id like hr_<32 hex>: %s" % short(reply))
    expect_eq(reply.get("status"), "replied", "reply status")
    expect_eq(reply.get("target"), "human." + fx.reader.identity, "reply target")
    expect_eq(reply.get("conversation_id"), chat["id"], "reply conversation_id")
    expect_eq(reply.get("in_reply_to"), env["id"], "reply in_reply_to")
    expect_eq(reply.get("correlation_version"), 1, "reply correlation_version")
    expect(is_number(reply.get("conversation_expires_at")) and
           abs(reply["conversation_expires_at"] - env["conversation_expires_at"]) <= 1,
           "reply conversation_expires_at must be the human message's window")
    again = _agent_reply(ctx, agent, env["id"], "the answer", request_id=key)
    expect_eq(again.get("id"), reply["id"], "replayed reply id")
    rows = _history(ctx, fx.reader, chat["id"])["messages"]
    expect_eq([(r.get("id"), r.get("role")) for r in rows], [(env["id"], "user"), (reply["id"], "assistant")],
              "history after one replayed reply")
    expect_eq((rows[1].get("status"), rows[1].get("in_reply_to"), rows[1].get("content")),
              ("replied", env["id"], "the answer"), "the assistant row")
    expect(rows[1]["seq"] > rows[0]["seq"], "the reply must follow the message in seq order")
    receipt = ctx.ok(agent.device.token, "receipt", id=reply["id"])
    expect_eq((receipt.get("status"), receipt.get("conversation_id"), receipt.get("in_reply_to")),
              ("replied", chat["id"], env["id"]), "receipt of the reply")


@check("B28", "The chat-bridge client's sequence completes", needs=("gateway", "chat"), spec="Browser and chat bridge")
def b28(ctx):
    """The chat-bridge client's exact sequence MUST work: chat_open with can_send true, chat_send with a name-based
    (version 5) UUID request_id, chat_messages pages (limit 20) from the sent seq that surface the assistant row
    whose in_reply_to is the message id, a retried turn that returns the same message and reply without a second
    delivery, and a repeated text under a new request_id that is a new message (§14.6, §14.7)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    reader, bus = fx.reader, fx.bus
    text = "Bridge turn \u2014 \u4f60\u597d \U0001f44b"

    def post(payload):
        # The client sends compact UTF-8 JSON and treats anything but 200 {ok:true} as a failure.
        return expect_ok(_bridge(ctx, reader, raw_json(payload)), payload["op"] + " through the bridge")

    def conversation(data, what):
        chat = data.get("chat")
        expect(isinstance(chat, dict) and isinstance(chat.get("id"), str) and chat["id"], "%s chat id" % what)
        expect_eq(chat.get("bus"), bus, "%s chat.bus" % what)
        expect_eq((chat.get("agent") or {}).get("id"), agent.id, "%s chat.agent.id" % what)
        return chat

    def turn(turn_key):
        chat = conversation(post({"op": "chat_open", "bus": bus, "agent": agent.id}), "chat_open")
        expect(chat.get("can_send") is True, "chat_open can_send must be true")
        request_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "https://example.com/conformance/" + turn_key))
        sent = post({"op": "chat_send", "chat": chat["id"], "request_id": request_id, "message": text})
        message = sent.get("message")
        expect(sent.get("chat") == chat["id"] and isinstance(message, dict) and message.get("role") == "user"
               and isinstance(message.get("id"), str) and message["id"] and is_int(message.get("seq"))
               and message["seq"] >= 1, "chat_send must confirm the message: %s" % short(sent))
        return chat, message

    def find_reply(chat, message):
        after = message["seq"]
        for _ in range(10):
            page = post({"op": "chat_messages", "chat": chat["id"], "after": after, "limit": BRIDGE_PAGE})
            expect_eq(conversation(page, "chat_messages")["id"], chat["id"], "chat_messages chat.id")
            rows = _check_page(page, after, BRIDGE_PAGE, chat["id"], "bridge page")
            for row in rows:
                if row["role"] == "assistant" and row.get("in_reply_to") == message["id"]:
                    expect(isinstance(row["content"], str) and row["content"].strip(), "reply content")
                    return row
            if not page["has_more"]:
                return None
            after = page["next_after"]
        fail("the correlated reply was not found within 10 pages")

    turn_key = ctx.unique("turn")
    chat, message = turn(turn_key)
    expect(find_reply(chat, message) is None, "no reply may surface before the agent answers")
    env = _human_envelope(ctx, agent, message["id"])
    expect(env.get("message") == text, "the agent must receive the turn's exact text")
    ctx.ack(agent, env, status="queued")
    reply = _agent_reply(ctx, agent, env["id"], "bridge answer")
    found = find_reply(chat, message)
    expect(found is not None and found["id"] == reply["id"], "the correlated reply must surface: %s"
           % short(found))
    retried_chat, retried = turn(turn_key)
    expect_eq((retried_chat["id"], retried["id"]), (chat["id"], message["id"]), "a retried turn")
    again = find_reply(retried_chat, retried)
    expect(again is not None and again["id"] == reply["id"], "a retried turn must find the same reply")
    expect_eq(ctx.poll(agent.device, [agent]), [], "deliveries after a retried turn")
    second_chat, second = turn(ctx.unique("turn"))
    expect_eq(second_chat["id"], chat["id"], "the second turn's chat")
    expect(second["id"] != message["id"], "an identical text under a new request_id must be a new message")
    _human_envelope(ctx, agent, second["id"])


@check("B29", "Chat with a fenced service is refused (409)", needs=("gateway", "chat"), spec="Browser and chat bridge")
def b29(ctx):
    """chat_open and chat_send for a fenced service MUST fail with 409 conflict and its conversation summary MUST
    report can_send false (§12.2, §14.7)."""
    fx = _fixture(ctx)
    if fx.bus != "general":
        ctx.admin("create", bus=fx.bus)
    svc = _service(ctx, ctx.device(fx.bus), bus=fx.bus)
    chat = _open(ctx, fx.reader, svc)
    _fence(ctx, svc)
    expect_refused(_chat_call(ctx, fx.reader, "chat_open", bus=fx.bus, agent=svc.id), "conflict",
                   what="chat_open for a fenced service")
    expect_refused(_chat_call(ctx, fx.reader, "chat_send", chat=chat["id"], request_id=str(uuid.uuid4()),
                              message="to a fenced service"), "conflict", what="chat_send to a fenced service")
    chats = _chat(ctx, fx.reader, "chat_list").get("chats") or []
    mine = [row for row in chats if isinstance(row, dict) and row.get("id") == chat["id"]]
    expect_eq(len(mine), 1, "chat_list entries for the fenced service's chat")
    expect(mine[0].get("can_send") is False, "can_send must be false for a fenced service: %s" % short(mine[0]))
    expect_eq(_poll_fenced(ctx, svc), [], "deliveries to the fenced service")


@check("B30", "The browser snapshot reports the reader's chat scope", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b30(ctx):
    """A browser session's snapshot MUST include browser_session true and chat {enabled true, buses including the
    chat bus} for a reader with a chat grant; chat.openwebui, the configured chat-bridge targets, is optional and is
    a list when present (§13.1, §14.4)."""
    fx = _fixture(ctx)
    reader = fx.reader
    snap = expect_ok(_browser(ctx, reader, _browser_token(ctx, reader), "snapshot"), "browser snapshot")
    expect(snap.get("browser_session") is True, "browser_session must be true")
    chat = snap.get("chat")
    expect_keys(chat, ("enabled", "buses"), "snapshot.chat")
    expect(chat["enabled"] is True, "chat.enabled must be true for a granted reader")
    expect(isinstance(chat["buses"], list) and fx.bus in chat["buses"],
           "chat.buses must include %s: %s" % (fx.bus, short(chat["buses"])))
    if "openwebui" in chat:
        expect(isinstance(chat["openwebui"], list), "chat.openwebui must be a list when present")


@check("B31", "Device and operator bearers cannot use chat operations (403)", needs=("gateway",),
       spec="Browser and chat bridge")
def b31(ctx):
    """Chat operations on /v1 with a device or operator bearer and no reader MUST fail with 403 forbidden (§14.7)."""
    dev = ctx.device()
    for token, who in ((dev.token, "a device bearer"), (ctx.admin_token, "the operator bearer")):
        if token is None:
            continue
        for op, fields in (("chat_list", {}), ("chat_open", {"bus": "general", "agent": "a_" + uuid.uuid4().hex})):
            expect_refused(ctx.call(token, op, **fields), "forbidden", what="%s with %s" % (op, who))


@check("B32", "A browser session can use chat operations on /v1", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b32(ctx):
    """A browser session token with its reader context MUST be able to call chat_open, chat_send, chat_messages and
    chat_list on /v1 and see the same conversations as the chat bridge (§14.7)."""
    fx = _fixture(ctx)
    reader = fx.alias or fx.reader
    agent = _chat_agent(ctx)
    token = _browser_token(ctx, reader)
    opened = expect_ok(_browser(ctx, reader, token, "chat_open", bus=fx.bus, agent=agent.id), "chat_open on /v1")
    chat = _check_summary(opened.get("chat"), agent, fx.bus, "chat_open on /v1")
    expect_eq(_open(ctx, fx.reader, agent)["id"], chat["id"], "the bridge's chat id")
    sent = expect_ok(_browser(ctx, reader, token, "chat_send", chat=chat["id"], request_id=str(uuid.uuid4()),
                              message="from the dashboard"), "chat_send on /v1")
    expect_eq(sent.get("chat"), chat["id"], "chat_send chat")
    expect_eq((sent.get("message") or {}).get("role"), "user", "chat_send message role")
    page = expect_ok(_browser(ctx, reader, token, "chat_messages", chat=chat["id"], after=0, limit=100),
                     "chat_messages on /v1")
    expect_eq([r.get("id") for r in page.get("messages") or []], [sent["message"]["id"]], "history on /v1")
    listed = expect_ok(_browser(ctx, reader, token, "chat_list"), "chat_list on /v1").get("chats") or []
    expect(any(isinstance(r, dict) and r.get("id") == chat["id"] for r in listed), "chat_list on /v1 must list it")
    _human_envelope(ctx, agent, sent["message"]["id"])


@check("B33", "A reader's view bounds its chat scope; a view that breaks its rules is 401", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b33(ctx):
    """For a view-scoped reader, a view without the chat bus MUST make chat_open fail with 404 not_found, and a view
    that breaks a rule of §14.2 MUST be answered with 401 unauthorized: an expired view, a view for another reader, a
    view whose reader_hash differs from the request's, one whose exp - iat is outside 1 to 60 seconds, one issued
    more than 5 s ahead of the server's clock, and one naming an unknown bus (§14.2)."""
    fx = _fixture(ctx, need="scoped")
    reader = fx.reader if fx.reader.scoped else fx.other
    agent = _chat_agent(ctx)
    expect_refused(_bridge(ctx, reader, {"op": "chat_open", "bus": fx.bus, "agent": agent.id}, buses=[]), "not_found",
                   what="chat_open with a view that omits the chat bus")
    now = int(ctx.server_now())
    # Each case breaks one rule and keeps the others: a view still current on the server's clock, for this reader.
    for view, what in ((ctx.reader_view(reader, [fx.bus], iat=now - 2 * VIEW_TTL, exp=now - VIEW_TTL),
                        "an expired view"),
                       (ctx.reader_view(reader, [fx.bus], reader=fx.ungranted.login), "another reader's view"),
                       (ctx.reader_view(reader, [fx.bus], reader_hash=reader.rotated().hash),
                        "a view whose reader_hash is not the request's"),
                       (ctx.reader_view(reader, [fx.bus], iat=now + 4, exp=now + 4), "a view whose exp equals its iat"),
                       (ctx.reader_view(reader, [fx.bus], iat=now - 1, exp=now + VIEW_TTL),
                        "a view valid for %d s" % (VIEW_TTL + 1)),
                       (ctx.reader_view(reader, [fx.bus], iat=now + 30, exp=now + VIEW_TTL),
                        "a view issued 30 s ahead of the server's clock"),
                       (ctx.reader_view(reader, [fx.bus, ctx.unique("no-such-bus")]), "a view naming an unknown bus")):
        expect_refused(_bridge(ctx, reader, {"op": "chat_list"}, view=view), "unauthorized",
                       what="chat_list with %s" % what)
    expect_ok(_bridge(ctx, reader, {"op": "chat_open", "bus": fx.bus, "agent": agent.id}),
              "chat_open with a current view")


@check("B34", "A conversation follows its agent's publication", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b34(ctx):
    """Once the agent leaves the chat bus its conversation MUST drop out of chat_list, chat_send and chat_messages
    MUST fail with 404 not_found, and a pending human message MUST NOT be delivered: it ends cancelled (or expired)
    (§14.7, §14.8)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    pending = _human_send(ctx, fx.reader, chat["id"], "sent before the agent left")
    ctx.ok(agent.device.token, "leave", agent=agent.id, bus=fx.bus)
    chats = _chat(ctx, fx.reader, "chat_list").get("chats") or []
    expect(all(row.get("id") != chat["id"] for row in chats if isinstance(row, dict)),
           "chat_list must omit a conversation whose agent left the bus")
    expect_refused(_chat_call(ctx, fx.reader, "chat_send", chat=chat["id"], request_id=str(uuid.uuid4()),
                              message="after the agent left"), "not_found", what="chat_send after the agent left")
    expect_refused(_chat_call(ctx, fx.reader, "chat_messages", chat=chat["id"]), "not_found",
                   what="chat_messages after the agent left")
    expect_eq(ctx.poll(agent.device, [agent]), [], "deliveries after the agent left")
    expect(ctx.receipt(agent.device, pending["id"])["status"] in ("cancelled", "expired"),
           "the pending human message must end cancelled (or expired)")


@check("B35", "Human and agent messages share one per-recipient queue", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b35(ctx):
    """Human and agent messages to one agent MUST be delivered in the order they were sent with at most one of
    either kind leased at a time (§10.2, §14.8)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    peer = ctx.agent(ctx.device(fx.bus), bus=fx.bus, kind="codex")
    chat = _open(ctx, fx.reader, agent)
    first = ctx.send(peer, agent, "agent message first", bus=fx.bus)
    human = _human_send(ctx, fx.reader, chat["id"], "human message second")
    last = ctx.send(peer, agent, "agent message third", bus=fx.bus)
    for expected in (first["id"], human["id"], last["id"]):
        env = expect_one(ctx.poll(agent.device, [agent]), "the shared queue", expected)
        expect_eq(ctx.poll(agent.device, [agent]), [], "a second lease while %s is in flight" % expected)
        ctx.ack(agent, env, status="queued")
    expect_eq(ctx.poll(agent.device, [agent]), [], "deliveries after the three messages")


@check("B36", "A sign-in handoff is consumed once", needs=("gateway",), spec="Browser and chat bridge")
def b36(ctx):
    """POST /_bus/sso/consume with exactly {"jti": <a canonical version 4 UUID>, "exp": <an integer within now - 30
    to now + 90>} MUST answer 200 {ok:true} the first time and 409 conflict for the same jti again; a malformed body
    or a repeated member name MUST be refused with 400 invalid_request, and a request carrying a reader header,
    Authorization or Cookie with 403 forbidden, none of them consuming the jti (§14.5)."""
    now = int(ctx.server_now())

    def consume(body, headers=None):
        return ctx.post(body, path=SSO_CONSUME, headers=headers)

    def handoff():
        return {"jti": str(uuid.uuid4()), "exp": now + 60}

    first = handoff()
    expect_ok(consume(first), "the first use of a sign-in handoff")
    expect_refused(consume(first), "conflict", what="the same sign-in handoff used again")
    expect_refused(consume(dict(first, exp=now + 61)), "conflict", what="the same jti with another exp")
    pending = handoff()
    for headers, what in (({READER_HEADER: ctx.ungranted_reader.login,
                            READER_HASH_HEADER: ctx.ungranted_reader.hash}, "reader headers"),
                          ({"Authorization": "Bearer " + _unknown_token()}, "an Authorization header"),
                          ({"Cookie": "session=conformance"}, "a Cookie header")):
        expect_refused(consume(pending, headers), "forbidden", what="a sign-in handoff with %s" % what)
    for body, what in ((dict(pending, exp=now + 600), "an exp 10 minutes ahead"),
                       (dict(pending, exp=now - 600), "an exp 10 minutes past"),
                       (dict(pending, exp=float(now + 60)), "a non-integer exp"),
                       (dict(pending, jti=str(uuid.uuid1())), "a version 1 UUID"),
                       (dict(pending, jti=pending["jti"].upper()), "an upper-case UUID"),
                       (dict(pending, extra=True), "an extra member"),
                       ({"jti": pending["jti"]}, "no exp")):
        expect_refused(consume(body), "invalid_request", what="a sign-in handoff with %s" % what)
    duplicated = ('{"jti": "%s", "exp": %d, "exp": %d}' % (pending["jti"], now + 60, now + 60)).encode("ascii")
    expect_refused(consume(duplicated), "invalid_request", what="a sign-in handoff with a repeated member name")
    expect_ok(consume(pending), "a handoff whose refused attempts did not consume it")


@check("B37", "Reader headers and browser tokens count only with the gateway credential", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b37(ctx):
    """A request to /v1 carrying a reader's headers, without the gateway credential or with a wrong one, MUST NOT be
    authenticated as that reader: with no bearer it is 401, with that reader's browser token it is 401, and with a
    device bearer it is either 401 or that device's own snapshot. With the credential, the browser token and the
    reader headers authenticate as the reader (§14.1, §14.3)."""
    fx = _fixture(ctx)
    reader = fx.alias or fx.reader
    token = _browser_token(ctx, reader)
    dev = ctx.device()
    snap = expect_ok(_browser(ctx, reader, token, "snapshot"), "the reader's snapshot with the gateway credential")
    expect(snap.get("browser_session") is True, "the browser token must authenticate as the reader: %s" % short(snap))
    secret = ctx.gateway_secret
    for label, extra in _gateway_wrong_variants(secret):
        for op in ("snapshot", "chat_list"):
            headers, body = _json_request({"op": op})
            reader_headers = list(ctx.gateway_headers(reader).items())
            resp = ctx.raw("POST", "/v1", headers=headers + reader_headers + extra, body=body, gateway=False)
            ctx.check_response(resp)
            expect_refused(resp, "unauthorized", what="%s with reader headers, no bearer and %s gateway credential"
                           % (op, label))
            resp = ctx.raw("POST", "/v1", headers=headers + reader_headers + extra
                           + [("Authorization", "Bearer " + token)], body=body, gateway=False)
            ctx.check_response(resp)
            expect_refused(resp, "unauthorized", what="%s with the reader's browser token and %s gateway credential"
                           % (op, label))
        headers, body = _json_request({"op": "snapshot"})
        resp = ctx.raw("POST", "/v1", headers=headers + list(ctx.gateway_headers(reader).items()) + extra
                       + [("Authorization", "Bearer " + dev.token)], body=body, gateway=False)
        ctx.check_response(resp)
        if resp.status == 200:
            expect(resp.ok and resp.json.get("principal") == dev.principal
                   and resp.json.get("browser_session") is not True,
                   "a device bearer with reader headers and %s gateway credential must stay that device: %s"
                   % (label, resp.describe()))
        else:
            expect_refused(resp, "unauthorized", what="a device bearer with reader headers and %s gateway credential"
                           % label)


@check("B38", "In gateway-everywhere mode /v1 and /health require the gateway credential",
       needs=("gateway", "gateway-everywhere"), spec="Browser and chat bridge")
def b38(ctx):
    """Where the deployment requires the gateway credential everywhere, POST /v1 with a valid device bearer and GET
    /health MUST answer 401 unauthorized unless the request carries exactly one X-Communicate-Bus-Gateway header
    equal to the credential (an empty value, a prefix of it, the credential with a character appended and two copies
    are refused), and MUST be served with exactly one (§3.5, §14.1)."""
    dev = ctx.device()
    headers, body = _json_request({"op": "snapshot"})
    requests = (("POST", "/v1", headers + [("Authorization", "Bearer " + dev.token)], body),
                ("GET", "/health", [], b""))
    for method, path, hdrs, data in requests:
        for label, extra in _gateway_variants(ctx.gateway_secret):
            resp = ctx.raw(method, path, headers=hdrs + extra, body=data, gateway=False)
            _expect_gateway_refusal(resp, "%s %s with %s gateway credential" % (method, path, label))
        resp = ctx.raw(method, path, headers=hdrs + [(GATEWAY_HEADER, ctx.gateway_secret)], body=data, gateway=False)
        expect(resp.ok, "%s %s with exactly one gateway credential must be served: %s"
               % (method, path, resp.describe()))
        if path == "/v1":
            ctx.check_response(resp)
            expect_eq(resp.json.get("principal"), dev.principal, "the device's snapshot principal")


@check("B39", "An unanswered human message expires after 24 h", needs=("gateway", "chat", "clock"),
       spec="Browser and chat bridge")
def b39(ctx):
    """A human message MUST stop being deliverable 24 h after it was sent, showing status expired in chat history,
    and a fetched one MUST no longer accept a reply (404 not_found) (§14.8)."""
    fx = _fixture(ctx)
    agent = _chat_agent(ctx)
    chat = _open(ctx, fx.reader, agent)
    fetched = _human_send(ctx, fx.reader, chat["id"], "answer within a day")
    env = _human_envelope(ctx, agent, fetched["id"])
    ctx.ack(agent, env, status="queued")
    unfetched = _human_send(ctx, fx.reader, chat["id"], "never fetched")
    ctx.clock.advance(DAY + 2)
    expect_refused(ctx.call(agent.device.token, "reply", sender=agent.id, id=env["id"], message="a day late"),
                   "not_found", what="a reply after the 24 h window")
    expect_eq(ctx.poll(agent.device, [agent]), [], "deliveries after the window")
    rows = {r.get("id"): r for r in _history(ctx, fx.reader, chat["id"])["messages"]}
    expect_eq(rows.get(unfetched["id"], {}).get("status"), "expired", "status of the unfetched message")
    expect_eq(ctx.receipt(agent.device, unfetched["id"])["status"], "expired", "receipt of the unfetched message")


FOREIGN_ORIGIN = "https://conformance-other-origin.example"


@check("B40", "The POST gateway routes apply the framing checks of /v1", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b40(ctx):
    """POST /_bus/chat and POST /_bus/sso/consume MUST refuse a request with another site's Origin with 403
    forbidden and a request whose Content-Type is not application/json with 400 invalid_request, even when its
    gateway credential, reader context and body are valid; with a same-origin Origin and application/json the same
    requests are served, and a sign-in handoff that only refused requests carried is still unused (§3.2, §14.1)."""
    fx = _fixture(ctx)
    same_origin = "%s://%s" % (ctx.scheme, ctx.netloc)
    refused = (([("Origin", FOREIGN_ORIGIN), ("Content-Type", "application/json")], "forbidden",
                "another site's Origin"),
               ([("Content-Type", "text/plain")], "invalid_request", "Content-Type text/plain"))
    served = [("Origin", same_origin), ("Content-Type", "application/json")]
    reader_headers = list(ctx.gateway_headers(fx.reader).items())
    handoff = json.dumps({"jti": str(uuid.uuid4()), "exp": int(ctx.server_now()) + 60}).encode("ascii")
    for path, extra, body in ((BRIDGE, reader_headers, json.dumps({"op": "chat_list"}).encode("ascii")),
                              (SSO_CONSUME, [], handoff)):
        for headers, code, what in refused:
            resp = ctx.raw("POST", path, headers=headers + extra, body=body, timeout=BRIDGE_TIMEOUT)
            ctx.check_response(resp)
            expect_refused(resp, code, what="POST %s with %s" % (path, what))
        resp = ctx.raw("POST", path, headers=served + extra, body=body, timeout=BRIDGE_TIMEOUT)
        ctx.check_response(resp)
        expect(resp.ok, "POST %s with a same-origin Origin and application/json must be served, got %s"
               % (path, resp.describe()))


@check("B41", "A browser reader's snapshot shows only the buses it can see", needs=("gateway", "chat"),
       spec="Browser and chat bridge")
def b41(ctx):
    """A private bus and its agents MUST NOT appear anywhere in the snapshot of a browser reader that cannot see that
    bus, and the snapshot of a browser reader that is not an administrator reader MUST NOT carry principals; a
    group-view reader whose view names the bus sees it, with its agent (§13.1, §14.2, §14.4)."""
    private = ctx.bus()
    agent = ctx.agent(ctx.device(bus=private), bus=private)
    readers = [reader for group in ctx.chat_groups.values() for reader in group]
    checked = 0
    for reader in readers:
        snap = expect_ok(_browser(ctx, reader, _browser_token(ctx, reader), "snapshot"),
                         "the browser snapshot of %s" % reader.login)
        if snap.get("is_admin") is True:
            continue  # an administrator reader has operator authority and sees every bus
        checked += 1
        names = [row.get("name") for row in snap.get("buses") or [] if isinstance(row, dict)]
        expect(private not in names, "the browser snapshot of %s must not list the private bus %s: %s"
               % (reader.login, private, names))
        carried = json.dumps(snap)
        for value, what in ((private, "the private bus's name"), (agent.id, "the id of the private bus's agent")):
            expect(json.dumps(value) not in carried, "the browser snapshot of %s must not carry %s anywhere"
                   % (reader.login, what))
        expect("principals" not in snap, "the browser snapshot of %s must not carry principals: %s"
               % (reader.login, short(snap.get("principals"))))
    if not checked:
        raise NotApplicable("every configured chat reader is an administrator reader, which sees every bus")
    scoped = [reader for reader in readers if reader.scoped]
    if scoped:
        reader = scoped[0]
        resp = ctx.post({"op": "snapshot"}, _browser_token(ctx, reader),
                        headers=ctx.gateway_headers(reader, buses=[ctx.chat_bus, private]))
        buses = _buses_by_name(expect_ok(resp, "a snapshot whose view names %s" % private), "browser snapshot")
        expect(private in buses, "a view that names %s must show it: %s" % (private, sorted(buses)))
        listed = {row.get("id") for row in buses[private].get("agents") or [] if isinstance(row, dict)}
        expect(agent.id in listed, "a view that names %s must show its agent %s" % (private, agent.id))


# A reader login that §14.2 allows but that is not an account handle (§2.3).
UNHANDLED_READER = "conformance.reader@example.com"


@check("B42", "GET /_bus/session refuses a valid reader context only with a mapped status", needs=("gateway",),
       spec="Browser and chat bridge",
       known_defect="reference broker 0.7.1: some /_bus/session refusals carry a status their code does not map to")
def b42(ctx):
    """GET /_bus/session for a valid reader context MUST either issue a browser session or refuse with the status
    that §5.2 gives the refusal's code, and never with 401, which is for a missing or invalid gateway or reader
    context; the reader here has a login that §14.2 allows but that is not an account handle (§5.2, §14.3)."""
    reader = Reader(UNHANDLED_READER, scoped=ctx._scoped(UNHANDLED_READER))
    resp = ctx.get(SESSION, headers=ctx.gateway_headers(reader))
    if resp.ok:
        expect(resp.json.get("browser_session") is True and isinstance(resp.json.get("token"), str),
               "a session must be {ok:true, browser_session:true, token}: %s" % resp.describe())
        return
    expect(resp.status != 401, "GET /_bus/session for the valid reader context of %s must not answer 401: %s"
           % (UNHANDLED_READER, resp.describe()))
    expect_refused(resp, http_status=range(400, 500), what="GET /_bus/session for %s" % UNHANDLED_READER)


# --------------------------------------------------------------------------- X: persistence and migration
#
# What must survive a server restart or a data migration so that enrolled devices keep working without enrolling
# again: bearer tokens, server_id, agent ids and epochs, grants and memberships, queued and leased deliveries,
# receipts, reply and service-request replays, invitations and event codes. needs=("restart",) checks rebuild the
# server from durable state through the clock hook's POST /restart; X20 (--seed-out) records a manifest and X21-X29
# (--seed-in) verify a migrated server against it (see the module docstring).

VERIFIED = "verified after migration"
TIME_SLACK = 1.0  # a stored timestamp read back later may lose precision (a rewrite may keep coarser times)
RECEIPT_TIMES = ("created_at", "updated_at", "expires_at")
# Non-ASCII text that must round-trip byte-exactly: CJK, Arabic, a combining mark (never normalised),
# astral emoji (surrogate pairs when escaped), a ZWJ sequence, a line separator, newline and tab.
TEXT = ("na\u00efve caf\u00e9 \u6771\u4eac \u0645\u0631\u062d\u0628\u0627 e\u0301 \U0001F600 "
        "\U0001F469\u200d\U0001F4BB \u2028 line\nnext\ttab")


def _same_dict(actual, expected, what, times=()):
    """Equal dicts (ignoring ok), with listed timestamp fields compared within the slack."""
    expect(isinstance(actual, dict), "%s: expected an object, got %r" % (what, actual))
    left = {k: v for k, v in actual.items() if k != "ok" and k not in times}
    right = {k: v for k, v in expected.items() if k != "ok" and k not in times}
    expect_eq(left, right, what)
    for key in times:
        if expected.get(key) is None:
            expect_eq(actual.get(key), None, "%s.%s" % (what, key))
        else:
            expect_near(actual.get(key), expected[key], TIME_SLACK, "%s.%s" % (what, key))


def _same_server(result, sid, what):
    """Responses other than redeem and snapshot may omit server_id; one they carry must be the server's."""
    if result.get("server_id") is not None:
        expect_eq(result["server_id"], sid, what)


def _buses_by_name(snapshot, what):
    expect_keys(snapshot, ["buses"], what)
    expect_type(snapshot["buses"], list, what + ".buses")
    found = {}
    for index, bus in enumerate(snapshot["buses"]):
        expect(isinstance(bus, dict) and isinstance(bus.get("name"), str),
               "%s.buses[%d] must be an object with a string name: %r" % (what, index, bus))
        found[bus["name"]] = bus
    return found


def _seeded(ctx):
    data = (ctx.seeded or {}).get("migration") if isinstance(ctx.seeded, dict) else None
    if not isinstance(data, dict) or data.get("version") != 1:
        raise Skip("--seed-in has no migration manifest written by this suite (X20)")
    return data


def _token(seed, key):
    return seed["devices"][key]["token"]


@check("X01", "Device credentials survive a restart", needs=("restart",), spec="Persistence and migration")
def x01_credentials(ctx):
    """A device bearer issued before a restart MUST authenticate afterwards as the same principal with the same
    user and device label, and re-redeeming an invitation with it MUST echo that token and principal (§4.2, §17.1)."""
    dev = ctx.device()
    before = ctx.ok(dev.token, "snapshot")
    invitation = ctx.invite(user=dev.user)
    ctx.restart()
    after = ctx.ok(dev.token, "snapshot")
    expect_eq(after.get("principal"), dev.principal, "principal after a restart")
    for key in ("device_id", "user", "device"):
        if key in before:
            expect_eq(after.get(key), before[key], key + " after a restart")
    again = ctx.ok(dev.token, "redeem", invite=invitation["invite"], device=dev.device)
    expect_eq(again.get("principal"), dev.principal, "re-redeem principal after a restart")
    expect_eq(again.get("token"), dev.token, "re-redeem echoes the existing token after a restart")
    ctx.admin("snapshot")


@check("X02", "server_id survives a restart", needs=("restart",), spec="Persistence and migration")
def x02_server_id(ctx):
    """The server_id that redeem and snapshot report (and register, when it reports one) MUST be identical before
    and after a restart, since clients pin it (§6, §17.1)."""
    dev = ctx.device()
    agent = ctx.agent(dev)
    sid = dev.enrollment.get("server_id")
    expect(isinstance(sid, str) and SERVER_ID.match(sid), "redeem must report a server_id: %r" % (sid,))
    _same_server(agent.reg, sid, "register server_id")
    expect_eq(ctx.ok(dev.token, "snapshot").get("server_id"), sid, "snapshot server_id")
    ctx.restart()
    expect_eq(ctx.ok(dev.token, "snapshot").get("server_id"), sid, "snapshot server_id after a restart")
    again = ctx.ok(dev.token, "register", bus="general", session_key=agent.session_key, name=agent.name,
                   kind="claude")
    _same_server(again, sid, "register server_id after a restart")
    expect_eq(ctx.admin("snapshot").get("server_id"), sid, "administrator snapshot server_id after a restart")


@check("X03", "Registrations keep their ids, epochs and buses across a restart", needs=("restart",),
       spec="Persistence and migration")
def x03_registrations(ctx):
    """Re-registering a session key after a restart MUST return the same agent id, epoch and bus memberships, and
    a session retired before the restart MUST reactivate at its stored epoch plus one (§9.1, §17.1)."""
    bus = ctx.bus()
    dev = ctx.device()
    ctx.grant(dev, bus)
    multi = ctx.agent(dev)
    both = ctx.ok(dev.token, "register", bus=bus, session_key=multi.session_key, name=multi.name, kind="claude")
    expect_eq(sorted(both.get("buses") or []), sorted(["general", bus]), "buses of a session on two buses")
    queue = ctx.agent(dev, kind="codex", bus=bus)
    gone = ctx.agent(dev)
    retired = ctx.ok(dev.token, "retire", agent=gone.id)
    expect(is_int(retired.get("epoch")), "retire must answer an integer epoch: %r" % (retired,))
    ctx.restart()
    again = ctx.ok(dev.token, "register", bus="general", session_key=multi.session_key, name=multi.name,
                   kind="claude")
    expect_eq(again.get("id"), multi.id, "id of a re-registered session after a restart")
    expect_eq(again.get("epoch"), both.get("epoch"), "epoch of a re-registered session after a restart")
    expect_eq(sorted(again.get("buses") or []), sorted(["general", bus]), "buses after a restart")
    queue_again = ctx.ok(dev.token, "register", bus=bus, session_key=queue.session_key, name=queue.name,
                         kind="codex")
    expect_eq(queue_again.get("id"), queue.id, "codex registration id after a restart")
    expect_eq(queue_again.get("epoch"), queue.reg.get("epoch"), "codex registration epoch after a restart")
    expect_eq(queue_again.get("buses"), [bus], "codex registration buses after a restart")
    revived = ctx.ok(dev.token, "register", bus="general", session_key=gone.session_key, name=gone.name,
                     kind="claude")
    expect_eq(revived.get("id"), gone.id, "a retired session's id after a restart")
    expect_eq(revived.get("epoch"), retired["epoch"] + 1, "a retired session reactivates at its epoch plus one")


@check("X04", "A queued message is delivered after a restart", needs=("restart",), spec="Persistence and migration")
def x04_pending(ctx):
    """A message accepted before a restart MUST be delivered afterwards with the same id, byte-exact body, sender,
    conversation and deadlines (§17.1)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    sent = ctx.send(sender, target, TEXT)
    ctx.restart()
    env = expect_one(ctx.poll(dev, [target]), "the queued message after a restart")
    expect_eq(env.get("id"), sent["id"], "envelope id")
    expect_eq(env.get("message"), TEXT, "envelope body (byte-exact)")
    expect_eq((env.get("sender") or {}).get("id"), sender.id, "envelope sender")
    expect_eq(env.get("target"), target.id, "envelope target")
    expect_eq(env.get("conversation_id"), sent.get("conversation_id"), "envelope conversation_id")
    expect_near(env.get("expires_at"), sent["expires_at"], TIME_SLACK, "envelope expires_at")
    expect_near(env.get("conversation_expires_at"), sent["conversation_expires_at"], TIME_SLACK,
                "envelope conversation_expires_at")
    ctx.ack(target, env)


@check("X05", "A lease taken before a restart stays in force", needs=("restart",), spec="Persistence and migration")
def x05_lease(ctx):
    """A delivery lease taken before a restart MUST stay in force afterwards: the message is not leased again
    while it runs, another lease is refused, and an ack with the original lease succeeds (§10.2, §17.1)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    sent = ctx.send(sender, target, "leased before a restart")
    first = [expect_one(ctx.poll(dev, [target]), "the leased message", sent["id"])]
    lease = first[0]["lease"]
    ctx.restart()
    expect_eq(ctx.poll(dev, [target]), [], "a message whose lease still runs is not leased again after a restart")
    other = "A" * len(lease) if lease != "A" * len(lease) else "B" * len(lease)
    ctx.err(dev.token, "ack", "not_found", **{"agent": target.id, "id": sent["id"], "lease": other,
                                              "status": "delivered", "detail": ""})
    acked = ctx.ack(target, first[0])
    expect_eq(acked.get("status"), "delivered", "ack with the original lease after a restart")
    expect_eq(ctx.receipt(dev.token, sent["id"]).get("status"), "delivered", "receipt status")


@check("X06", "Queue order survives a restart", needs=("restart",), spec="Persistence and migration")
def x06_fifo(ctx):
    """Messages queued for one recipient before a restart MUST still be delivered one at a time in their original
    order afterwards (§10.2, §17.1)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    ids = [ctx.send(sender, target, "in order %d" % index)["id"] for index in range(3)]
    ctx.restart()
    for index, expected in enumerate(ids):
        messages = ctx.poll(dev, [target])
        expect(len(messages) == 1 and messages[0].get("id") == expected,
               "after a restart, delivery %d must be %s alone: %r" % (index, expected, messages))
        ctx.ack(target, messages[0])
    expect_eq(ctx.poll(dev, [target]), [], "nothing is left after the queued messages")


@check("X07", "Receipts survive a restart", needs=("restart",), spec="Persistence and migration")
def x07_receipts(ctx):
    """A receipt MUST read the same after a restart, for the sender's and the target's devices, keeping its
    status, detail, timestamps and correlation (§11.2, §17.1)."""
    side_a, side_b = ctx.device(), ctx.device()
    sender, target = ctx.agent(side_a), ctx.agent(side_b)
    delivered = ctx.send(sender, target, "to be delivered")
    ctx.ack(target, expect_one(ctx.poll(side_b, [target]), "poll", delivered["id"]),
            detail="delivered before a restart")
    failed = ctx.send(sender, target, "to fail")
    ctx.ack(target, expect_one(ctx.poll(side_b, [target]), "poll", failed["id"]), status="failed",
            detail="failed before a restart")
    before = {(token, mid): ctx.receipt(token, mid) for token in (side_a.token, side_b.token)
              for mid in (delivered["id"], failed["id"])}
    expect_eq(before[(side_a.token, delivered["id"])].get("status"), "delivered", "receipt before a restart")
    expect_eq(before[(side_a.token, failed["id"])].get("status"), "failed", "receipt before a restart")
    ctx.restart()
    for (token, mid), expected in before.items():
        who = "sender" if token == side_a.token else "target"
        _same_dict(ctx.receipt(token, mid), expected, "%s's receipt for %s after a restart" % (who, mid),
                   times=RECEIPT_TIMES)


@check("X08", "A used invitation stays used after a restart", needs=("restart",), spec="Persistence and migration")
def x08_used_invite(ctx):
    """A personal invitation redeemed before a restart MUST stay used afterwards (§17.1)."""
    invitation = ctx.invite()
    ctx.ok(None, "redeem", invite=invitation["invite"], device=ctx.unique("dev"))
    ctx.restart()
    ctx.err(None, "redeem", "forbidden", invite=invitation["invite"], device=ctx.unique("dev"))


@check("X09", "Outstanding and revoked invitations keep their state across a restart", needs=("restart",),
       spec="Persistence and migration")
def x09_open_invites(ctx):
    """An invitation issued before a restart MUST stay redeemable exactly once afterwards, and one revoked before
    it MUST stay refused (§17.1)."""
    keep, revoked = ctx.invite(), ctx.invite()
    ctx.admin("invite_revoke", invite=revoked["invite"])
    ctx.restart()
    enrolled = ctx.ok(None, "redeem", invite=keep["invite"], device=ctx.unique("dev"))
    expect(isinstance(enrolled.get("principal"), str) and isinstance(enrolled.get("token"), str),
           "an outstanding invitation must enrol after a restart: %r" % (enrolled,))
    ctx.err(None, "redeem", "forbidden", invite=keep["invite"], device=ctx.unique("dev"))
    ctx.err(None, "redeem", "forbidden", invite=revoked["invite"], device=ctx.unique("dev"))


@check("X10", "Reply request_id replays survive a restart", needs=("restart",), spec="Persistence and migration")
def x10_reply_replay(ctx):
    """A reply request_id recorded before a restart MUST replay the stored receipt afterwards without enqueuing a
    second reply, and MUST still refuse different content under that key (§10.4, §17.1)."""
    dev = ctx.device()
    asker, answerer = ctx.agent(dev), ctx.agent(dev)
    question = ctx.send(asker, answerer, "a question")
    ctx.ack(answerer, expect_one(ctx.poll(dev, [answerer]), "poll", question["id"]))
    key = ctx.unique("reply-key")
    first = ctx.ok(dev.token, "reply", sender=answerer.id, id=question["id"], message="the answer",
                   request_id=key)
    ctx.restart()
    again = ctx.ok(dev.token, "reply", sender=answerer.id, id=question["id"], message="the answer",
                   request_id=key)
    _same_dict(again, first, "replayed reply receipt after a restart",
               times=("expires_at", "conversation_expires_at"))
    ctx.err(dev.token, "reply", "conflict", sender=answerer.id, id=question["id"], message="another answer",
            request_id=key)
    replies = ctx.poll(dev, [asker])
    expect(len(replies) == 1 and replies[0].get("id") == first["id"],
           "the asker must receive the one reply: %r" % (replies,))
    ctx.ack(asker, replies[0])
    expect_eq(ctx.poll(dev, [asker]), [], "a replay must not enqueue a second reply")


@check("X11", "A conversation keeps its id and deadline across a restart", needs=("restart",),
       spec="Persistence and migration")
def x11_conversation(ctx):
    """A conversation opened before a restart MUST keep its id and fixed deadline afterwards, for replies in
    either direction (§10.1, §17.1)."""
    dev = ctx.device()
    opener, peer = ctx.agent(dev), ctx.agent(dev)
    sent = ctx.send(opener, peer, "opening a conversation")
    ctx.ack(peer, expect_one(ctx.poll(dev, [peer]), "poll", sent["id"]))
    ctx.restart()
    answer = ctx.ok(dev.token, "reply", sender=peer.id, id=sent["id"], message="an answer after a restart")
    expect_eq(answer.get("conversation_id"), sent["conversation_id"], "reply conversation after a restart")
    expect_eq(answer.get("in_reply_to"), sent["id"], "reply in_reply_to")
    expect_near(answer.get("conversation_expires_at"), sent["conversation_expires_at"], TIME_SLACK,
                "reply deadline (fixed)")
    back = ctx.poll(dev, [opener])
    expect(len(back) == 1 and back[0].get("id") == answer.get("id"), "the opener receives the reply: %r" % (back,))
    ctx.ack(opener, back[0])
    again = ctx.ok(dev.token, "reply", sender=opener.id, id=answer["id"], message="a reply to the reply")
    expect_eq(again.get("conversation_id"), sent["conversation_id"], "reply-to-reply conversation")
    expect_near(again.get("conversation_expires_at"), sent["conversation_expires_at"], TIME_SLACK,
                "reply-to-reply deadline")


@check("X12", "Private-bus grants and memberships survive a restart", needs=("restart",),
       spec="Persistence and migration")
def x12_private_bus(ctx):
    """Device grants and agent memberships on a private bus MUST survive a restart, so its members keep messaging
    there without re-registering while other devices stay excluded (§8.1, §17.1)."""
    bus = ctx.bus()
    side_a, side_b = ctx.device(), ctx.device()
    ctx.grant(side_a, bus)
    ctx.grant(side_b, bus)
    sender, target = ctx.agent(side_a, bus=bus), ctx.agent(side_b, bus=bus)
    ctx.restart()
    sent = ctx.send(sender, target, "still members", bus=bus)
    messages = ctx.poll(side_b, [target])
    expect(len(messages) == 1 and messages[0].get("id") == sent["id"] and messages[0].get("bus") == bus,
           "private-bus delivery after a restart: %r" % (messages,))
    ctx.ack(target, messages[0])
    buses = _buses_by_name(ctx.ok(side_a.token, "snapshot"), "snapshot after a restart")
    expect(bus in buses, "the device still sees its private bus after a restart")
    listed = {agent.get("id") for agent in buses[bus].get("agents") or []}
    expect({sender.id, target.id} <= listed, "both members are listed on the private bus after a restart")
    outsider = ctx.device()
    ctx.err(outsider.token, "register", "forbidden", bus=bus, session_key=ctx.unique("session"),
            name=ctx.unique("agent"), kind="claude")


@check("X13", "A revoked device stays revoked after a restart", needs=("restart",),
       spec="Persistence and migration")
def x13_revoked(ctx):
    """A device revoked before a restart MUST stay unauthenticated afterwards (§7.6, §17.1)."""
    dev = ctx.device()
    ctx.admin("revoke", principal=dev.principal)
    ctx.err(dev.token, "snapshot", "unauthorized")
    ctx.restart()
    ctx.err(dev.token, "snapshot", "unauthorized")


@check("X14", "Event codes keep their use count across a restart", needs=("restart",),
       spec="Persistence and migration")
def x14_event(ctx):
    """An event code issued before a restart MUST keep its expiry and use count afterwards, a device that already
    joined MUST re-join without using a slot, and its remaining slots MUST stay usable (§7.7, §17.1)."""
    bus = ctx.bus()
    created = ctx.admin("event_create", bus=bus, ttl=3600, max_uses=3)
    event_id = created["event"]["id"]
    guest = ctx.ok(None, "redeem", invite=created["invite"], device=ctx.unique("guest"))
    before = ctx.admin("event_get", event=event_id)["event"]
    expect_eq(before.get("uses"), 1, "uses after one join")
    ctx.restart()
    after = ctx.admin("event_get", event=event_id)["event"]
    for key in ("id", "bus", "max_uses", "uses", "revoked", "active"):
        expect_eq(after.get(key), before.get(key), "event %s after a restart" % key)
    expect_near(after.get("expires_at"), before["expires_at"], TIME_SLACK, "event expires_at after a restart")
    rejoin = ctx.ok(guest["token"], "redeem", invite=created["invite"], device=ctx.unique("guest"))
    expect_eq(rejoin.get("principal"), guest["principal"], "a re-join keeps the guest principal")
    expect_eq(rejoin.get("token"), guest["token"], "a re-join echoes the guest token")
    expect_eq(ctx.admin("event_get", event=event_id)["event"].get("uses"), 1, "a re-join uses no slot")
    newcomer = ctx.ok(None, "redeem", invite=created["invite"], device=ctx.unique("guest"))
    expect(newcomer.get("principal") != guest["principal"], "a new device joins as a new principal")
    expect_eq(ctx.admin("event_get", event=event_id)["event"].get("uses"), 2, "a new join uses a slot")


@check("X15", "Service fences survive a restart", needs=("restart",), spec="Persistence and migration")
def x15_fence(ctx):
    """A service fence recorded before a restart MUST survive it: its status keeps the retired epoch, and
    replaying the same retirement returns the stored receipt (§12.1, §17.1)."""
    dev = ctx.device()
    service_id = str(uuid.uuid4())
    service = ctx.agent(dev, kind="service", session_key="service:" + service_id)
    fields = {"agent": service.id, "service_id": service_id, "expected_epoch": 0,
              "request_id": ctx.unique("fence")}
    first = ctx.ok(dev.token, "service_fence_retire", **fields)
    ctx.restart()
    status = ctx.ok(dev.token, "service_fence_status", agent=service.id)
    expect(status.get("enabled") is True and status.get("retired") is True,
           "fence status after a restart must be enabled and retired: %r" % (status,))
    expect_eq(status.get("epoch"), first.get("epoch"), "fence epoch after a restart")
    expect_eq(status.get("service_id"), service_id, "fence service_id after a restart")
    replay = ctx.ok(dev.token, "service_fence_retire", **fields)
    _same_dict(replay, first, "replayed fence retirement after a restart")


@check("X16", "A lease taken before a restart still runs out on time", needs=("restart", "clock"),
       spec="Persistence and migration")
def x16_lease_expiry(ctx):
    """A delivery lease taken before a restart MUST still run out when it was due (lease_seconds after the poll),
    after which the message is leased again under a new lease and the superseded lease is refused (§10.2,
    §17.1)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    sent = ctx.send(sender, target, "leased, then left")
    messages, lease_seconds, _, t1 = _leased(ctx, dev, [target], "the first poll")
    first = [expect_one(messages, "the leased message", sent["id"])]
    ctx.restart()
    ctx.clock.advance_to(t1 + lease_seconds + 1.5)
    again = ctx.poll(dev, [target])
    expect(len(again) == 1 and again[0].get("id") == sent["id"] and again[0].get("lease") != first[0]["lease"],
           "after the lease runs out the message is leased again under a new lease: %r" % (again,))
    ctx.err(dev.token, "ack", "not_found", **{"agent": target.id, "id": sent["id"], "lease": first[0]["lease"],
                                              "status": "delivered", "detail": ""})
    expect_eq(ctx.ack(target, again[0]).get("status"), "delivered", "ack with the new lease")


@check("X17", "Device tokens never expire", needs=("restart", "clock"), spec="Persistence and migration")
def x17_tokens_never_expire(ctx):
    """A device bearer and its published registration MUST keep working after a restart and 30 days of server
    time, since clients have no refresh flow and pin agent ids (§4.2, §17.1)."""
    dev = ctx.device()
    agent = ctx.agent(dev)
    ctx.restart()
    ctx.clock.advance(30 * DAY + 1)
    expect_eq(ctx.ok(dev.token, "snapshot").get("principal"), dev.principal, "principal after 30 days")
    again = ctx.ok(dev.token, "register", bus="general", session_key=agent.session_key, name=agent.name,
                   kind="claude")
    expect_eq(again.get("id"), agent.id, "the same session keeps its id after 30 days")
    expect_eq(again.get("epoch"), agent.reg.get("epoch"), "the same session keeps its epoch after 30 days")


@check("X20", "Seed a migration manifest", needs=("seed",), spec="Persistence and migration")
def x20_seed(ctx):
    """A server MUST accept the state a migration manifest records (devices, registrations, a queued, an answered
    and a leased message, invitations, an event join and a service fence), so a migrated copy can prove it
    honours them (§17.1, §20.6)."""
    bus = ctx.bus()
    user_a, label_a = ctx.pick_user(0), ctx.unique("dev")
    used = ctx.invite(user=user_a)
    enrolled_a = ctx.ok(None, "redeem", invite=used["invite"], device=label_a)
    dev_a = Device(enrolled_a["token"], enrolled_a, user_a, label_a)
    dev_b = ctx.device()
    ctx.grant(dev_a, bus)
    ctx.grant(dev_b, bus)
    revoked = ctx.device()
    ctx.admin("revoke", principal=revoked.principal)
    outstanding_user = ctx.pick_user(1)
    outstanding = ctx.invite(user=outstanding_user, ttl=7 * DAY)
    devices = {"a": dev_a, "b": dev_b}

    def who(dev):
        return "a" if dev is dev_a else "b"

    registrations = []

    def remember(dev, agent, bus_name, kind, result, epoch=None, buses=None):
        registrations.append({"device": who(dev), "session_key": agent.session_key, "name": agent.name,
                              "kind": kind, "bus": bus_name, "id": agent.id,
                              "epoch": result.get("epoch") if epoch is None else epoch,
                              "buses": sorted(result.get("buses") or []) if buses is None else buses})

    plain = ctx.agent(dev_a)
    remember(dev_a, plain, "general", "claude", plain.reg)
    multi = ctx.agent(dev_a)
    both = ctx.ok(dev_a.token, "register", bus=bus, session_key=multi.session_key, name=multi.name, kind="claude")
    remember(dev_a, multi, "general", "claude", both)
    queue = ctx.agent(dev_b, kind="codex", bus=bus)
    remember(dev_b, queue, bus, "codex", queue.reg)
    gone = ctx.agent(dev_b)
    retired = ctx.ok(dev_b.token, "retire", agent=gone.id)
    remember(dev_b, gone, "general", "claude", retired, epoch=retired["epoch"] + 1, buses=["general"])

    p_sender, p_target = ctx.agent(dev_a), ctx.agent(dev_b)
    pending = ctx.send(p_sender, p_target, TEXT)

    r_sender, r_target = ctx.agent(dev_a), ctx.agent(dev_b)
    done = ctx.send(r_sender, r_target, "answered before the migration")
    delivered = ctx.poll(dev_b, [r_target])
    expect(len(delivered) == 1, "the answered message must be leased: %r" % (delivered,))
    ctx.ack(r_target, delivered[0], detail="seeded delivery")
    receipt = ctx.receipt(dev_a.token, done["id"])
    reply_key, reply_text = ctx.unique("reply"), "a reply recorded before the migration \u2713"
    reply = ctx.ok(dev_b.token, "reply", sender=r_target.id, id=done["id"], message=reply_text,
                   request_id=reply_key)

    l_sender, l_target = ctx.agent(dev_a), ctx.agent(dev_b)
    held = ctx.send(l_sender, l_target, "leased before the migration")
    t0 = ctx.server_now(dev_b.token)
    held_poll = ctx.ok(dev_b.token, "poll_device", agents=[l_target.id])
    t1 = ctx.server_now(dev_b.token)
    lease_seconds = _lease_seconds(held_poll, "poll_device")
    leased = [expect_one(held_poll.get("messages"), "the held message", held["id"])]

    event = ctx.admin("event_create", bus=bus, ttl=DAY, max_uses=5)
    guest = ctx.ok(None, "redeem", invite=event["invite"], device=ctx.unique("guest"))

    service_id = str(uuid.uuid4())
    service = ctx.agent(dev_b, kind="service", session_key="service:" + service_id)
    fence_request = {"agent": service.id, "service_id": service_id, "expected_epoch": 0,
                     "request_id": ctx.unique("fence")}
    fenced = ctx.ok(dev_b.token, "service_fence_retire", **fence_request)

    def agent_ref(agent, dev):
        return {"id": agent.id, "device": who(dev)}

    ctx.keep_devices()
    ctx.seed["migration"] = {
        "version": 1,
        "server_id": enrolled_a["server_id"],
        "seeded_at": ctx.server_now(dev_a.token),
        "bus": bus,
        "devices": {key: {"token": dev.token, "principal": dev.principal, "user": dev.user, "device": dev.device}
                    for key, dev in devices.items()},
        "revoked": {"token": revoked.token, "principal": revoked.principal},
        "invites": {"used": used["invite"],
                    "outstanding": {"secret": outstanding["invite"], "user": outstanding_user, "bus": "general",
                                    "device": ctx.unique("migrated-dev"),
                                    "expires_at": outstanding["expires_at"]}},
        "registrations": registrations,
        "pending": {"sender": agent_ref(p_sender, dev_a), "target": agent_ref(p_target, dev_b),
                    "id": pending["id"], "message": TEXT, "conversation_id": pending["conversation_id"],
                    "expires_at": pending["expires_at"],
                    "conversation_expires_at": pending["conversation_expires_at"]},
        "receipt": {"sender": agent_ref(r_sender, dev_a), "target": agent_ref(r_target, dev_b), "id": done["id"],
                    "receipt": {k: v for k, v in receipt.items() if k != "ok"},
                    "reply": {"request_id": reply_key, "message": reply_text,
                              "result": {k: v for k, v in reply.items() if k != "ok"}}},
        "lease": {"sender": agent_ref(l_sender, dev_a), "target": agent_ref(l_target, dev_b), "id": held["id"],
                  "lease": leased[0]["lease"], "lease_until_min": t0 + lease_seconds,
                  "lease_until_max": t1 + lease_seconds, "expires_at": held["expires_at"]},
        "event": {"id": event["event"]["id"], "bus": bus, "invite": event["invite"],
                  "expires_at": event["event"]["expires_at"], "max_uses": 5, "uses": 1,
                  "guest": {"token": guest["token"], "principal": guest["principal"]}},
        "fence": {"device": "b", "agent": service.id, "service_id": service_id, "request": fence_request,
                  "result": {k: v for k, v in fenced.items() if k != "ok"}},
    }


@check("X21", "Seeded device credentials authenticate after migration", needs=("seeded",),
       spec="Persistence and migration")
def x21_seeded_devices(ctx):
    """Every device bearer the manifest recorded MUST authenticate on the migrated server as the same principal
    with the same user and device label, with no re-enrolment, and a revoked one MUST stay refused (§17.1, §20.6)."""
    seed = _seeded(ctx)
    for key, device in sorted(seed["devices"].items()):
        snap = ctx.ok(device["token"], "snapshot")
        expect_eq(snap.get("principal"), device["principal"], "device %s principal" % key)
        if "device_id" in snap:
            expect_eq(snap["device_id"], device["principal"], "device %s device_id" % key)
        for field in ("user", "device"):
            if field in snap:
                expect_eq(snap[field], device[field], "device %s %s" % (key, field))
    guest = seed["event"]["guest"]
    expect_eq(ctx.ok(guest["token"], "snapshot").get("principal"), guest["principal"], "event guest principal")
    ctx.err(seed["revoked"]["token"], "snapshot", "unauthorized")


@check("X22", "The seeded server_id is kept after migration", needs=("seeded",), spec="Persistence and migration")
def x22_seeded_server_id(ctx):
    """The migrated server MUST report the server_id the manifest recorded, since clients pin it and refuse a
    different broker (§17.1, §20.6)."""
    seed = _seeded(ctx)
    for key in sorted(seed["devices"]):
        expect_eq(ctx.ok(_token(seed, key), "snapshot").get("server_id"), seed["server_id"],
                  "device %s snapshot server_id" % key)
    expect_eq(ctx.admin("snapshot").get("server_id"), seed["server_id"], "administrator snapshot server_id")
    status = ctx.ok(_token(seed, seed["fence"]["device"]), "service_fence_status", agent=seed["fence"]["agent"])
    _same_server(status, seed["server_id"], "service fence status server_id")


@check("X23", "Seeded invitations keep their state after migration", needs=("seeded",),
       spec="Persistence and migration")
def x23_seeded_invites(ctx):
    """An invitation the manifest recorded as used MUST stay refused on the migrated server, and one it recorded
    as outstanding MUST enrol exactly one device there (§17.1, §20.6)."""
    seed = _seeded(ctx)
    ctx.err(None, "redeem", "forbidden", invite=seed["invites"]["used"], device=ctx.unique("dev"))
    outstanding = seed["invites"]["outstanding"]
    if ctx.server_now(_token(seed, "a")) >= outstanding["expires_at"] - TIME_SLACK:
        raise Skip("the seeded outstanding invitation expired before verification")
    resp = ctx.call(None, "redeem", invite=outstanding["secret"], device=outstanding["device"])
    if resp.ok:
        expect(isinstance(resp.json.get("principal"), str) and resp.json.get("principal") not in
               {d["principal"] for d in seed["devices"].values()},
               "the outstanding invitation must enrol a new device: %s" % resp.describe())
        expect(outstanding["bus"] in (resp.json.get("buses") or []),
               "the enrolment must grant the invited bus: %s" % resp.describe())
        return
    expect(resp.code == "forbidden", "the outstanding invitation must redeem: %s" % resp.describe())
    # An earlier verification of this manifest may have redeemed it with the recorded device label.
    principals = ctx.admin("snapshot").get("principals") or []
    expect(any(p.get("user") == outstanding["user"] and p.get("device") == outstanding["device"]
               for p in principals if isinstance(p, dict)),
           "the outstanding invitation was refused and no earlier verification redeemed it: %s" % resp.describe())


@check("X24", "Seeded registrations keep their ids, epochs and buses after migration", needs=("seeded",),
       spec="Persistence and migration")
def x24_seeded_registrations(ctx):
    """Re-registering a session key the manifest recorded MUST return its recorded agent id, epoch and bus
    memberships on the migrated server, and a session recorded as retired MUST reactivate at its recorded epoch
    plus one (§17.1, §20.6)."""
    seed = _seeded(ctx)
    for record in seed["registrations"]:
        what = "%s registration %s" % (record["kind"], record["name"])
        again = ctx.ok(_token(seed, record["device"]), "register", bus=record["bus"],
                       session_key=record["session_key"], name=record["name"], kind=record["kind"])
        expect_eq(again.get("id"), record["id"], what + " id")
        expect_eq(again.get("epoch"), record["epoch"], what + " epoch")
        expect_eq(sorted(again.get("buses") or []), record["buses"], what + " buses")
        _same_server(again, seed["server_id"], what + " server_id")


@check("X25", "A seeded queued message is delivered after migration", needs=("seeded",),
       spec="Persistence and migration")
def x25_seeded_pending(ctx):
    """A message the manifest recorded as queued MUST be delivered once by the migrated server with its recorded
    id, byte-exact body, sender, conversation and deadlines (§17.1, §20.6)."""
    seed = _seeded(ctx)
    item = seed["pending"]
    sender_token, target_token = _token(seed, item["sender"]["device"]), _token(seed, item["target"]["device"])
    if ctx.server_now(target_token) >= item["expires_at"] - TIME_SLACK:
        raise Skip("the seeded message reached its 24 h expiry before verification")
    messages = ctx.ok(target_token, "poll_device", agents=[item["target"]["id"]]).get("messages")
    expect(isinstance(messages, list), "poll_device must answer a messages list")
    if messages:
        expect(len(messages) == 1, "one envelope for one target: %r" % (messages,))
        env = messages[0]
        expect_eq(env.get("id"), item["id"], "envelope id")
        expect_eq(env.get("message"), item["message"], "envelope body (byte-exact)")
        expect_eq((env.get("sender") or {}).get("id"), item["sender"]["id"], "envelope sender")
        expect_eq(env.get("conversation_id"), item["conversation_id"], "envelope conversation_id")
        expect_near(env.get("expires_at"), item["expires_at"], TIME_SLACK, "envelope expires_at")
        expect_near(env.get("conversation_expires_at"), item["conversation_expires_at"], TIME_SLACK,
                    "envelope conversation_expires_at")
        ctx.ok(target_token, "ack", agent=item["target"]["id"], id=env["id"], lease=env["lease"],
               status="delivered", detail=VERIFIED)
        return
    status = ctx.receipt(sender_token, item["id"])
    if status.get("status") == "leased":
        raise Skip("an earlier verification holds this delivery's lease; retry after it runs out")
    expect(status.get("status") == "delivered" and status.get("detail") == VERIFIED,
           "the seeded message was neither delivered now nor by an earlier verification: %r" % (status,))


@check("X26", "Seeded receipts and reply replays hold after migration", needs=("seeded",),
       spec="Persistence and migration")
def x26_seeded_receipts(ctx):
    """A receipt the manifest recorded MUST read the same on the migrated server for both devices, and its
    recorded reply request_id MUST replay the stored reply without a second delivery (§17.1, §20.6)."""
    seed = _seeded(ctx)
    item = seed["receipt"]
    sender_token, target_token = _token(seed, item["sender"]["device"]), _token(seed, item["target"]["device"])
    if ctx.server_now(sender_token) >= item["receipt"]["updated_at"] + RECEIPT_RETENTION - TIME_SLACK:
        raise Skip("the seeded receipt passed its 7-day retention before verification")
    for token, who in ((sender_token, "sender"), (target_token, "target")):
        _same_dict(ctx.receipt(token, item["id"]), item["receipt"], "%s's receipt" % who, times=RECEIPT_TIMES)
    stored = item["reply"]["result"]
    replay = ctx.ok(target_token, "reply", sender=item["target"]["id"], id=item["id"],
                    message=item["reply"]["message"], request_id=item["reply"]["request_id"])
    _same_dict(replay, stored, "replayed reply receipt", times=("expires_at", "conversation_expires_at"))
    messages = ctx.ok(sender_token, "poll_device", agents=[item["sender"]["id"]]).get("messages")
    expect(isinstance(messages, list), "poll_device must answer a messages list")
    if messages:
        expect(len(messages) == 1 and messages[0].get("id") == stored["id"],
               "the sender must receive the recorded reply alone: %r" % (messages,))
        expect_eq(messages[0].get("in_reply_to"), item["id"], "reply in_reply_to")
        expect_eq(messages[0].get("conversation_id"), stored["conversation_id"], "reply conversation_id")
        ctx.ok(sender_token, "ack", agent=item["sender"]["id"], id=messages[0]["id"], lease=messages[0]["lease"],
               status="delivered", detail=VERIFIED)
        expect_eq(ctx.ok(sender_token, "poll_device", agents=[item["sender"]["id"]]).get("messages"), [],
                  "the replay must not enqueue a second reply")
        return
    status = ctx.receipt(sender_token, stored["id"])
    if status.get("status") == "leased":
        raise Skip("an earlier verification holds the reply's lease; retry after it runs out")
    expect(status.get("status") == "delivered" and status.get("detail") == VERIFIED,
           "the recorded reply was neither delivered now nor by an earlier verification: %r" % (status,))


@check("X27", "A seeded lease keeps its semantics after migration", needs=("seeded",),
       spec="Persistence and migration")
def x27_seeded_lease(ctx):
    """A lease the manifest recorded MUST keep its meaning on the migrated server: while it runs the message is
    not leased again and an ack with it succeeds, and once it has run out the message is leased again and the
    recorded lease is refused (§17.1, §20.6)."""
    seed = _seeded(ctx)
    item = seed["lease"]
    token = _token(seed, item["target"]["device"])
    target = item["target"]["id"]
    # Manifests from before expires_at was recorded: the message was sent just before its lease began.
    expires_at = item.get("expires_at", item["lease_until_min"] - LEASE_TTL + DAY)
    if ctx.server_now(token) >= expires_at - TIME_SLACK:
        raise Skip("the seeded leased message reached its 24 h expiry before verification")
    state = ctx.receipt(token, item["id"])
    if state.get("status") == "delivered" and state.get("detail") == VERIFIED:
        return  # an earlier verification completed this check
    expect(state.get("status") == "leased", "the seeded message must still be leased: %r" % (state,))
    now = ctx.server_now(token)
    if now <= item["lease_until_min"] - TIME_SLACK:
        expect_eq(ctx.ok(token, "poll_device", agents=[target]).get("messages"), [],
                  "a message whose recorded lease still runs is not leased again")
        ctx.ok(token, "ack", agent=target, id=item["id"], lease=item["lease"], status="delivered",
               detail=VERIFIED)
    elif now >= item["lease_until_max"] + TIME_SLACK:
        recorded = {"agent": target, "id": item["id"], "lease": item["lease"], "status": "delivered",
                    "detail": VERIFIED}
        ctx.err(token, "ack", "conflict", **recorded)
        again = ctx.ok(token, "poll_device", agents=[target]).get("messages")
        expect(isinstance(again, list) and len(again) == 1 and again[0].get("id") == item["id"]
               and again[0].get("lease") != item["lease"],
               "once the recorded lease ran out the message is leased again under a new lease: %r" % (again,))
        ctx.err(token, "ack", "not_found", **recorded)
        ctx.ok(token, "ack", agent=target, id=item["id"], lease=again[0]["lease"], status="delivered",
               detail=VERIFIED)
    else:
        raise Skip("verification ran within %.0f s of the recorded lease's expiry" % TIME_SLACK)
    expect_eq(ctx.receipt(token, item["id"]).get("status"), "delivered", "receipt after the verified ack")


@check("X28", "A seeded event code keeps its joins after migration", needs=("seeded",),
       spec="Persistence and migration")
def x28_seeded_event(ctx):
    """An event code the manifest recorded MUST keep its bus, limit, expiry and use count on the migrated server,
    and its recorded guest MUST re-join without using a slot (§17.1, §20.6)."""
    seed = _seeded(ctx)
    item = seed["event"]
    if ctx.server_now(item["guest"]["token"]) >= item["expires_at"] - TIME_SLACK:
        raise Skip("the seeded event code expired before verification")
    event = ctx.admin("event_get", event=item["id"])["event"]
    expect_eq(event.get("bus"), item["bus"], "event bus")
    expect_eq(event.get("max_uses"), item["max_uses"], "event max_uses")
    expect_eq(event.get("uses"), item["uses"], "event uses")
    expect_near(event.get("expires_at"), item["expires_at"], TIME_SLACK, "event expires_at")
    rejoin = ctx.ok(item["guest"]["token"], "redeem", invite=item["invite"], device=ctx.unique("guest"))
    expect_eq(rejoin.get("principal"), item["guest"]["principal"], "re-join principal")
    expect_eq(rejoin.get("token"), item["guest"]["token"], "re-join echoes the guest token")
    expect_eq(ctx.admin("event_get", event=item["id"])["event"].get("uses"), item["uses"], "a re-join uses no slot")


@check("X29", "A seeded service fence holds after migration", needs=("seeded",), spec="Persistence and migration")
def x29_seeded_fence(ctx):
    """A service fence the manifest recorded MUST keep its epoch on the migrated server, and replaying its
    recorded retirement MUST return the stored receipt with the same payload_hash (§17.1, §20.6)."""
    seed = _seeded(ctx)
    item = seed["fence"]
    token = _token(seed, item["device"])
    status = ctx.ok(token, "service_fence_status", agent=item["agent"])
    expect(status.get("enabled") is True and status.get("retired") is True,
           "the fence must be enabled and retired: %r" % (status,))
    expect_eq(status.get("epoch"), item["result"]["epoch"], "fence epoch")
    expect_eq(status.get("service_id"), item["service_id"], "fence service_id")
    replay = ctx.ok(token, "service_fence_retire", **item["request"])
    _same_dict(replay, item["result"], "replayed fence retirement")
    expect_eq(replay.get("payload_hash"), python_payload_hash(dict(item["request"], op="service_fence_retire")),
              "payload_hash of the recorded request")


# --------------------------------------------------------------------------- C: client compatibility
#
# What released clients read or send: the snapshot keys they index, urllib's own request framing, both JSON body
# encodings, the released Python client's own request() (--client-lib DIR, the lib/ directory of any release), the
# request sequence and field reads of a deployed service client (C20-C27: it sends compact raw UTF-8 JSON with
# browser-style fetch headers, registers a service on each of its buses, polls with the poll op, acknowledges,
# heartbeats every 30 s, sends and replies with a request_id, and leaves), and the request members a newer client
# may add.

STATUSES = ("live", "queueable", "offline")
KINDS = ("claude", "codex", "service")
CAPABILITIES = ("invite", "manage_members", "leave", "event_join")
# A deployed service client: its own headers plus a fetch implementation's defaults for an http URL.
TS_USER_AGENT = "service-client/1.0"
TS_DESCRIPTION = "A service that mentions agents and keeps their replies."
TS_ROUNDS = 10
# Python clients' worker and adapter detail strings, sent verbatim.
WORKER_DETAIL = "written to Claude socket; native inbound gate may hold it"
SERVICE_DETAIL = "durably queued for service; task acceptance and answer not yet confirmed"
# A request member no version of the protocol defines, with a structured value, as a newer client might add one.
FUTURE_MEMBER = "x_conformance_future_member"
FUTURE_VALUE = {"version": 2, "hint": "an optional member from a newer client"}
_CLIENTS = {}  # realpath of a --client-lib directory -> (bus module, bus_service module or None)


def _check_graph(graph, what):
    expect_keys(graph, ["basis", "edges", "retention_seconds"], what)
    # The dashboard's graph model ignores a bus whose graph has any other basis.
    expect_eq(graph["basis"], "retained_bus_messages", what + ".basis")
    expect(is_number(graph["retention_seconds"]) and graph["retention_seconds"] > 0,
           "%s.retention_seconds must be a positive number: %r" % (what, graph["retention_seconds"]))
    expect_type(graph["edges"], list, what + ".edges")
    for index, edge in enumerate(graph["edges"]):
        label = "%s.edges[%d]" % (what, index)
        expect_keys(edge, ["source", "target", "message_count", "last_sent_at", "status_counts"], label)
        expect_type(edge["source"], str, label + ".source")
        expect_type(edge["target"], str, label + ".target")
        expect(is_int(edge["message_count"]) and edge["message_count"] >= 0,
               "%s.message_count must be a non-negative integer: %r" % (label, edge["message_count"]))
        expect(is_number(edge["last_sent_at"]), "%s.last_sent_at must be numeric: %r" % (label, edge["last_sent_at"]))
        expect_type(edge["status_counts"], dict, label + ".status_counts")
        for status, count in edge["status_counts"].items():
            expect(isinstance(status, str) and is_int(count) and count >= 0,
                   "%s.status_counts must map statuses to counts: %r" % (label, edge["status_counts"]))


def _check_event(event, what):
    expect_keys(event, ["id", "bus", "created_at", "expires_at", "max_uses", "uses", "revoked", "active"], what)
    expect_type(event["id"], str, what + ".id")
    expect_type(event["bus"], str, what + ".bus")
    for key in ("created_at", "expires_at"):
        expect(is_number(event[key]), "%s.%s must be numeric: %r" % (what, key, event[key]))
    for key in ("max_uses", "uses"):
        expect(is_int(event[key]) and event[key] >= 0, "%s.%s must be a count: %r" % (what, key, event[key]))
    for key in ("revoked", "active"):
        expect_type(event[key], bool, "%s.%s" % (what, key))


def _check_bus(bus, what):
    expect_keys(bus, ["name", "role", "capabilities", "agents", "graph"], what)
    expect_type(bus["name"], str, what + ".name")
    expect_type(bus["role"], str, what + ".role")
    caps = bus["capabilities"]
    expect_keys(caps, CAPABILITIES, what + ".capabilities")
    for key in CAPABILITIES:
        expect_type(caps[key], bool, "%s.capabilities.%s" % (what, key))
    expect_type(bus["agents"], list, what + ".agents")
    for index, agent in enumerate(bus["agents"]):
        expect(isinstance(agent, dict) and isinstance(agent.get("id"), str),
               "%s.agents[%d] must be an object with a string id: %r" % (what, index, agent))
    if "visibility" in bus:
        expect_type(bus["visibility"], str, what + ".visibility")
    if "owner_user" in bus:
        expect(bus["owner_user"] is None or isinstance(bus["owner_user"], str),
               "%s.owner_user must be a string or null: %r" % (what, bus["owner_user"]))
    _check_graph(bus["graph"], what + ".graph")
    if caps["event_join"] or "events" in bus:
        expect(isinstance(bus.get("events"), list),
               "%s grants event_join, so it must carry an events list: %r" % (what, bus.get("events"))
               if caps["event_join"] else "%s.events must be a list: %r" % (what, bus.get("events")))
        for index, event in enumerate(bus["events"]):
            _check_event(event, "%s.events[%d]" % (what, index))
    if caps["manage_members"] or "members" in bus:
        expect(isinstance(bus.get("members"), list),
               "%s grants manage_members, so it must carry a members list: %r" % (what, bus.get("members"))
               if caps["manage_members"] else "%s.members must be a list: %r" % (what, bus.get("members")))
        for index, member in enumerate(bus["members"]):
            expect_keys(member, ["user", "role"], "%s.members[%d]" % (what, index))
            expect(isinstance(member["user"], str) and isinstance(member["role"], str),
                   "%s.members[%d] must name a user and a role: %r" % (what, index, member))


def _check_agent_entry(entry, what):
    expect_keys(entry, ["id", "name", "kind", "status", "device", "user", "device_id", "description",
                        "last_seen", "buses"], what)
    expect(isinstance(entry["id"], str) and AGENT_ID.match(entry["id"]), "%s.id must be a_<32 hex>: %r"
           % (what, entry["id"]))
    expect_type(entry["name"], str, what + ".name")
    expect_type(entry["kind"], str, what + ".kind")
    expect(entry["status"] in STATUSES, "%s.status must be live, queueable or offline: %r" % (what, entry["status"]))
    expect(entry["device"] is None or isinstance(entry["device"], str), "%s.device must be a string: %r"
           % (what, entry["device"]))
    expect(entry["user"] is None or isinstance(entry["user"], str), "%s.user must be a string or null: %r"
           % (what, entry["user"]))
    expect_type(entry["device_id"], str, what + ".device_id")
    expect_type(entry["description"], str, what + ".description")
    expect(is_number(entry["last_seen"]), "%s.last_seen must be numeric: %r" % (what, entry["last_seen"]))
    expect(isinstance(entry["buses"], list) and all(isinstance(b, str) for b in entry["buses"]),
           "%s.buses must be a list of bus names: %r" % (what, entry["buses"]))
    if "device_metadata" in entry:
        expect_type(entry["device_metadata"], dict, what + ".device_metadata")


def _ts_post(ctx, token, op, payload):
    """One call as the service client makes it: the payload with op last, as compact raw UTF-8 JSON, its explicit
    headers plus a fetch implementation's defaults for an http URL, and a body that may come back compressed with an
    encoding it offered (§3.3, §3.4)."""
    body = raw_json(dict(payload, op=op))
    headers = [("Content-Type", "application/json"), ("Accept", "application/json"),
               ("User-Agent", TS_USER_AGENT), ("Accept-Encoding", "gzip, deflate"), ("Accept-Language", "*"),
               ("Sec-Fetch-Mode", "cors"), ("Connection", "keep-alive"), ("Content-Length", str(len(body)))]
    if token is not None:
        headers.append(("Authorization", "Bearer " + token))
    raw = ctx.raw("POST", "/v1", headers=headers, body=body)
    encoding = (raw.header("Content-Encoding") or "identity").strip().lower()
    data = raw.body
    try:
        if encoding == "gzip":
            data = gzip.decompress(data)
        elif encoding == "deflate":
            try:
                data = zlib.decompress(data)
            except zlib.error:
                data = zlib.decompress(data, -zlib.MAX_WBITS)
        elif encoding not in ("", "identity"):
            fail("%s answered with Content-Encoding %r, which the client did not offer" % (op, encoding))
    except (OSError, zlib.error) as exc:
        fail("%s answered a %s body that does not decode: %s" % (op, encoding, exc))
    resp = Resp(raw.status, raw.headers, data, "/v1", op)
    ctx.check_response(resp)
    return resp


def _ts_ok(ctx, token, op, payload):
    resp = _ts_post(ctx, token, op, payload)
    # The client accepts only HTTP 200 with ok === true.
    expect(resp.status == 200 and isinstance(resp.json, dict) and resp.json.get("ok") is True,
           "%s, as a service client sends it, must answer 200 {ok:true}: %s" % (op, resp.describe()))
    return resp.json


def _ts_refused(ctx, token, op, payload, status, code, phrase):
    """A refusal the service client recognises: this 4xx status, {ok:false}, a string error, a lower-case code
    (which must be code when one is given), and the refusal text of the spec's table (phrase; a NOTE when it
    differs, a FAIL under --strict-wording)."""
    resp = _ts_post(ctx, token, op, payload)
    data = resp.json
    expect(400 <= resp.status < 500 and isinstance(data, dict) and data.get("ok") is False
           and isinstance(data.get("error"), str),
           "%s must be refused with a 4xx {ok:false, error} body: %s" % (op, resp.describe()))
    expect(isinstance(data.get("code"), str) and ERROR_CODE.match(data["code"]),
           "%s refusal code must be lower-case letters and underscores: %r" % (op, data.get("code")))
    return expect_refused(resp, code, phrase, http_status=status, what=op)


def _ts_register(ctx, dev, *buses, key=None, name=None):
    """The client's registration step: one register per bus, kind service, queueable, as its device."""
    key = key or "service:" + str(uuid.uuid4())
    name = name or ctx.unique("svc")
    enrolled = dev.enrollment.get("server_id")
    agent = None
    result = None
    for bus in buses:
        result = _ts_ok(ctx, dev.token, "register", {"bus": bus, "session_key": key, "name": name, "kind": "service",
                                                     "status": "queueable", "description": TS_DESCRIPTION})
        what = "register on %s" % bus
        expect(isinstance(result.get("id"), str) and AGENT_ID.match(result["id"]),
               "%s must answer an a_<32 hex> id: %r" % (what, result.get("id")))
        if "agent" in result:
            expect_eq(result["agent"], result["id"], what + ": agent")
        if "bus" in result:
            expect_eq(result["bus"], bus, what + ": bus")
        if "buses" in result:
            expect(isinstance(result["buses"], list) and bus in result["buses"],
                   "%s: buses must list %s: %r" % (what, bus, result["buses"]))
        if isinstance(result.get("server_id"), str) and isinstance(enrolled, str):
            expect_eq(result["server_id"], enrolled, what + ": server_id vs the device's enrolment")
        if agent is not None:
            expect_eq(result["id"], agent, "%s: one session key is one registration" % what)
        agent = result["id"]
    return agent, result


def _ts_send_receipt(receipt, what):
    """How the client reads an accepted send or reply: an m_ id, a c_ conversation and a numeric deadline."""
    expect(isinstance(receipt.get("id"), str) and MESSAGE_ID.match(receipt["id"]),
           "%s receipt id must be m_<32 hex>: %r" % (what, receipt.get("id")))
    expect(isinstance(receipt.get("conversation_id"), str) and CONVERSATION_ID.match(receipt["conversation_id"]),
           "%s receipt conversation_id must be c_<32 hex>: %r" % (what, receipt.get("conversation_id")))
    deadline = receipt.get("conversation_expires_at")
    expect(is_number(deadline) and deadline > 0,
           "%s receipt conversation_expires_at must be epoch seconds: %r" % (what, deadline))


def _ts_poll(ctx, token, agent):
    """The client's poll: the poll op for its one registration, which hands out at most one message."""
    data = _ts_ok(ctx, token, "poll", {"agent": agent})
    messages = data.get("messages")
    expect(isinstance(messages, list), "poll must answer a messages list (the client reads nothing else): %r"
           % (data,))
    expect(len(messages) <= 1, "poll for one registration must hand out at most one message: %d" % len(messages))
    for env in messages:
        # An envelope without a string id and lease of at most 128 characters is never acknowledged.
        expect(isinstance(env, dict) and isinstance(env.get("id"), str) and isinstance(env.get("lease"), str)
               and len(env["id"]) <= 128 and len(env["lease"]) <= 128,
               "a polled envelope must carry a string id and lease of at most 128 characters: %r" % (env,))
    return messages


def _ts_reply_of(env, agent, buses):
    """How the client classifies an envelope: None when it keeps it as a reply, else why it drops it."""
    sender = env.get("sender") if isinstance(env.get("sender"), dict) else None
    mid = env.get("id")
    if (isinstance(mid, str) and mid.startswith("hm_")) or env.get("sender_type") == "human" or \
            (sender is not None and sender.get("kind") == "human"):
        return "a chat with a person"
    if not isinstance(mid, str) or not MESSAGE_ID.match(mid):
        return "not a message it can read"
    if env.get("target") != agent:
        return "not addressed to it"
    bus = env.get("bus")
    if not isinstance(bus, str) or not NAME_RE.match(bus) or bus not in buses:
        return "not on one of its buses"
    if env.get("in_reply_to") is None:
        return "not a reply"
    version = env.get("correlation_version")
    if (not isinstance(env["in_reply_to"], str) or not MESSAGE_ID.match(env["in_reply_to"])
            or not isinstance(env.get("conversation_id"), str) or not CONVERSATION_ID.match(env["conversation_id"])
            or not is_number(version) or version != 1):
        return "not a reply it can read"
    if sender is None or not isinstance(sender.get("id"), str) or not AGENT_ID.match(sender["id"]) \
            or sender.get("kind") not in KINDS:
        return "not from an agent"
    if sender["id"] == agent:
        return "from itself"
    text = env.get("message")
    if not isinstance(text, str) or not text.strip() or "\x00" in text or len(text.encode("utf-8")) > MAX_MESSAGE:
        return "text it cannot read"
    return None


@contextlib.contextmanager
def _client_env(ctx):
    """Point every state location a released client could read at a throwaway directory, and add the
    gateway credential as a trusted gateway would (clients never send it themselves)."""
    root = tempfile.mkdtemp(prefix="conformance-client-")
    saved = dict(os.environ)
    real_build = urllib.request.build_opener
    try:
        for key in list(os.environ):
            if key.startswith(("COMM_", "COMMUNICATE_", "COM8_", "XDG_", "CLAUDE_", "CODEX_")):
                del os.environ[key]
        places = {"HOME": "home", "COMM_STATE": "state", "COMMUNICATE_DATA": "data", "XDG_STATE_HOME": "xdg-state",
                  "XDG_CONFIG_HOME": "xdg-config", "XDG_DATA_HOME": "xdg-data", "XDG_CACHE_HOME": "xdg-cache",
                  "CLAUDE_CONFIG_DIR": "claude", "CODEX_HOME": "codex"}
        for variable, sub in places.items():
            path = os.path.join(root, sub)
            os.makedirs(path, mode=0o700, exist_ok=True)
            os.environ[variable] = path
        if ctx.gateway_secret:
            secret = ctx.gateway_secret

            def build_opener(*handlers):
                opener = real_build(*handlers)
                opener.addheaders.append((GATEWAY_HEADER, secret))
                return opener
            urllib.request.build_opener = build_opener
        yield root
    finally:
        urllib.request.build_opener = real_build
        os.environ.clear()
        os.environ.update(saved)
        shutil.rmtree(root, ignore_errors=True)


def _import_file(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot import %s" % path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _client(ctx):
    """The released client in --client-lib: its bus.py, and bus_service.py when that release has one."""
    lib = os.path.realpath(ctx.client_lib)
    if lib not in _CLIENTS:
        bus_path = os.path.join(lib, "bus.py")
        if not os.path.isfile(bus_path):
            raise RuntimeError("--client-lib %s has no bus.py" % lib)
        tag = hashlib.sha256(lib.encode("utf-8")).hexdigest()[:12]
        sys.dont_write_bytecode = True  # never write caches into a client tree
        with _client_env(ctx):
            module = _import_file("conformance_client_bus_" + tag, bus_path)
            service_path = os.path.join(lib, "bus_service.py")
            service = _import_file("conformance_client_service_" + tag, service_path) \
                if os.path.isfile(service_path) else None
        for name in ("request", "BusError", "validate_url"):
            if not hasattr(module, name):
                raise RuntimeError("--client-lib %s/bus.py has no %s()" % (lib, name))
        _CLIENTS[lib] = (module, service)
    return _CLIENTS[lib]


def _client_hub(ctx, module):
    """The hub URL as the client stores it; a server it would refuse to call cannot run these checks."""
    try:
        return module.validate_url(ctx.url)
    except module.BusError as exc:
        raise Skip("released clients refuse %s (%s); serve HTTPS or literal loopback with no path"
                   % (ctx.url, exc)) from None


def _client_call(module, connection, op, **fields):
    """The released client's own request(); its BusError is a refusal by the server under test."""
    try:
        return module.request(connection, op, **fields)
    except module.BusError as exc:
        if op in BUDGET_OPS and getattr(exc, "code", None) == "limit":
            raise FixtureBudgetExhausted("%s through the released client answered %s" % (op, exc)) from None
        fail("%s through the released client failed: %s (code %s)" % (op, exc, getattr(exc, "code", None)))


def _client_error(module, connection, op, **fields):
    try:
        module.request(connection, op, **fields)
    except module.BusError as exc:
        return exc
    fail("%s through the released client should have failed" % op)


def _client_normalized(service, envelope, version, what):
    """bus_service.normalized(): what the released service adapter keeps from an envelope."""
    try:
        return service.normalized(envelope, version)
    except (ValueError, KeyError, TypeError) as exc:
        fail("the released service adapter rejects %s as a contract-v%d envelope: %s: %s"
             % (what, version, type(exc).__name__, exc))


def _worker_envelope(env, requested, what):
    """bus.py worker(): reads target, id, lease, conversation_expires_at; deliver() reads sender, bus, message."""
    expect(isinstance(env, dict), "%s must be an object: %r" % (what, env))
    expect(env.get("target") in requested,
           "%s target %r is not one the worker asked for" % (what, env.get("target")))
    expect_keys(env, ["id", "lease", "sender", "bus", "message", "reply_to", "conversation_expires_at",
                      "created_at", "expires_at"], what)
    expect_keys(env["sender"], ["id", "name", "kind", "user", "device_id"], what + ".sender")
    expect_eq(env["reply_to"], env["id"], what + ".reply_to (the service adapter requires reply_to == id)")
    expect(is_number(env["conversation_expires_at"]), "%s.conversation_expires_at must be numeric: %r"
           % (what, env["conversation_expires_at"]))


@check("C01", "Snapshot carries the server_id, principal and buses clients index", spec="Snapshot")
def c01_snapshot_top(ctx):
    """A snapshot MUST carry the caller's principal (and a matching device_id when present), a printable server_id
    of 1 to 128 characters equal to the one redeem returned, a buses list of uniquely named objects and the boolean
    is_admin (true for the operator, false for a device), for device and administrator callers alike (§6,
    §13.1)."""
    dev = ctx.device()
    sid = dev.enrollment.get("server_id")
    expect(isinstance(sid, str) and SERVER_ID.match(sid),
           "redeem must return a printable server_id of 1 to 128 characters: %r" % (sid,))
    views = [("device", ctx.ok(dev.token, "snapshot"), dev.principal),
             ("administrator", ctx.admin("snapshot"), None)]
    for who, snap, principal in views:
        expect(snap.get("is_admin") is (principal is None), "%s snapshot is_admin must be %s, got %r"
               % (who, principal is None, snap.get("is_admin")))
        expect_keys(snap, ["server_id", "buses", "principal"], who + " snapshot")
        expect_eq(snap["server_id"], sid, who + " snapshot server_id")
        expect_type(snap["principal"], str, who + " snapshot principal")
        if principal is not None:
            expect_eq(snap["principal"], principal, who + " snapshot principal")
            if "device_id" in snap:
                expect_eq(snap["device_id"], principal, who + " snapshot device_id")
        names = [bus.get("name") for bus in snap["buses"]] if isinstance(snap["buses"], list) else None
        buses = _buses_by_name(snap, who + " snapshot")
        expect(len(buses) == len(names), "%s snapshot names each bus once: %r" % (who, names))
        expect("general" in buses, "%s snapshot must list general" % who)
        for key in ("is_admin", "can_create_bus"):
            if key in snap:
                expect_type(snap[key], bool, "%s snapshot %s" % (who, key))


@check("C02", "Snapshot buses carry role, capabilities, agents and graph", spec="Snapshot")
def c02_snapshot_buses(ctx):
    """Every snapshot bus MUST carry a string name and role, a capabilities object with boolean invite,
    manage_members, leave and event_join, an agents list and a graph object, for device and administrator
    callers alike (§13.2)."""
    bus = ctx.bus()
    dev = ctx.device()
    ctx.grant(dev, bus)
    ctx.agent(dev, bus=bus)
    for who, snap in (("device", ctx.ok(dev.token, "snapshot")), ("administrator", ctx.admin("snapshot"))):
        buses = _buses_by_name(snap, who + " snapshot")
        for name in ("general", bus):
            expect(name in buses, "%s snapshot must list %s" % (who, name))
            _check_bus(buses[name], "%s snapshot bus %s" % (who, name))


@check("C03", "Snapshot event and member lists follow their capabilities", spec="Snapshot")
def c03_snapshot_lists(ctx):
    """A snapshot bus whose capabilities grant event_join MUST carry an events list of event records (id, bus,
    created_at, expires_at, max_uses, uses, revoked, active) that includes the codes issued there, and one
    granting manage_members MUST carry a members list of user and role objects (§13.2)."""
    bus = ctx.bus()
    created = ctx.admin("event_create", bus=bus, ttl=3600, max_uses=2)
    snap = ctx.admin("snapshot")
    buses = _buses_by_name(snap, "administrator snapshot")
    expect(bus in buses, "the administrator snapshot must list %s" % bus)
    mine = buses[bus]
    _check_bus(mine, "administrator snapshot bus %s" % bus)
    expect(mine["capabilities"]["event_join"] is True,
           "the administrator just issued an event code on %s, so its capabilities must grant event_join" % bus)
    records = [event for event in mine.get("events") or [] if event.get("id") == created["event"]["id"]]
    expect(len(records) == 1, "the events list must include the issued code once: %r" % (mine.get("events"),))
    expect_eq(records[0].get("bus"), bus, "event record bus")
    for name, other in buses.items():
        granted = other.get("capabilities") if isinstance(other.get("capabilities"), dict) else {}
        if name != bus and (granted.get("manage_members") is True or granted.get("event_join") is True):
            _check_bus(other, "administrator snapshot bus %s" % name)


@check("C04", "Snapshot agents carry the fields rosters read", spec="Snapshot")
def c04_snapshot_agents(ctx):
    """Every snapshot agent MUST carry an a_<32 hex> id, its name and registered kind, a status of live, queueable
    or offline, its device label, user and the owning device_id, a description, a numeric last_seen and the
    visible buses it belongs to (§13.3)."""
    bus = ctx.bus()
    dev = ctx.device()
    ctx.grant(dev, bus)
    claude = ctx.agent(dev, bus=bus)
    ctx.ok(dev.token, "register", bus="general", session_key=claude.session_key, name=claude.name, kind="claude")
    codex = ctx.agent(dev, kind="codex", bus=bus)
    service = ctx.agent(dev, kind="service", bus=bus, session_key="service:" + str(uuid.uuid4()))
    buses = _buses_by_name(ctx.ok(dev.token, "snapshot"), "device snapshot")
    expect(bus in buses, "the device snapshot must list %s" % bus)
    listed = {entry.get("id"): entry for entry in buses[bus].get("agents") or [] if isinstance(entry, dict)}
    for agent, kind in ((claude, "claude"), (codex, "codex"), (service, "service")):
        entry = listed.get(agent.id)
        expect(entry is not None, "%s agent %s must be listed on %s" % (kind, agent.id, bus))
        what = "snapshot agent %s" % agent.name
        _check_agent_entry(entry, what)
        expect_eq(entry["name"], agent.name, what + " name")
        expect_eq(entry["kind"], kind, what + " kind")
        expect_eq(entry["device_id"], dev.principal, what + " device_id")
        expect(bus in entry["buses"], "%s buses must include %s: %r" % (what, bus, entry["buses"]))
    expect_eq(sorted(listed[claude.id]["buses"]), sorted(["general", bus]), "buses of an agent on two buses")
    general = {entry.get("id"): entry for entry in buses["general"].get("agents") or [] if isinstance(entry, dict)}
    expect(claude.id in general, "an agent registered on general is listed there")
    _check_agent_entry(general[claude.id], "general snapshot agent %s" % claude.name)


@check("C05", "Snapshot graphs carry the traffic edges the dashboard draws, never message text", spec="Snapshot")
def c05_snapshot_graph(ctx):
    """A snapshot bus graph MUST have basis "retained_bus_messages", a positive numeric retention_seconds and an
    edges list in which retained traffic between two visible agents appears with their source and target ids, a
    positive integer message_count, a numeric last_sent_at and integer counts per status; for the device and the
    operator alike, no part of the graph may carry a message's text, a receipt's detail or a lease (§13.2)."""
    bus = ctx.bus()
    dev = ctx.device()
    ctx.grant(dev, bus)
    sender, target = ctx.agent(dev, bus=bus), ctx.agent(dev, bus=bus)
    marker = "graph-sentinel-%s" % uuid.uuid4().hex
    first = ctx.send(sender, target, "an edge: %s message text" % marker, bus=bus)
    ctx.send(sender, target, "another edge: %s message text" % marker, bus=bus)
    envelope = expect_one(ctx.poll(dev, [target]), "poll", first["id"])
    ctx.ack(target, envelope, detail="%s receipt detail" % marker)
    for who, snap in (("device", ctx.ok(dev.token, "snapshot")), ("operator", ctx.admin("snapshot"))):
        buses = _buses_by_name(snap, who + " snapshot")
        expect(bus in buses, "the %s snapshot must list %s" % (who, bus))
        graph = buses[bus].get("graph")
        _check_graph(graph, "%s graph of %s" % (who, bus))
        edges = [edge for edge in graph["edges"]
                 if edge.get("source") == sender.id and edge.get("target") == target.id]
        expect(len(edges) == 1, "the retained traffic must appear as one edge: %r" % (graph["edges"],))
        expect(edges[0]["message_count"] >= 1, "the edge must count its messages: %r" % (edges[0],))
        expect(edges[0]["status_counts"], "the edge must count its messages by status: %r" % (edges[0],))
        carried = json.dumps(graph, ensure_ascii=False)
        expect(marker not in carried, "the %s graph of %s must never carry message text or receipt details: %s"
               % (who, bus, short(graph["edges"])))
        expect(envelope["lease"] not in carried, "the %s graph of %s must never carry a lease" % (who, bus))


@check("C06", "Requests with urllib's default headers are served", spec="Framing")
def c06_urllib_defaults(ctx):
    """The server MUST serve the calls released Python clients make (redeem, register, send, heartbeat,
    poll_device, ack, snapshot) when urllib's own opener sends them, with its default User-Agent,
    Accept-Encoding: identity and Connection: close, and MUST answer each with an uncompressed JSON body; T20 pins
    the same framing for other interpreter versions (§3.3, §3.4)."""
    opener = urllib.request.build_opener(_NoRedirect(), urllib.request.ProxyHandler({}))
    agent_header = dict(opener.addheaders).get("User-agent", "")
    selfcheck(agent_header.startswith("Python-urllib/3."), "urllib's default User-Agent is %r" % agent_header)

    def call(token, op, **fields):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        if ctx.gateway_secret:
            headers[GATEWAY_HEADER] = ctx.gateway_secret
        request = urllib.request.Request(ctx.url + "/v1", data=json.dumps(dict(fields, op=op)).encode(),
                                         headers=headers, method="POST")
        try:
            with opener.open(request, timeout=CLIENT_TIMEOUT) as response:
                resp = Resp(response.status, dict(response.headers.items()),
                            response.read(CLIENT_RESPONSE_CAP + 1), "/v1")
        except urllib.error.HTTPError as exc:
            try:
                resp = Resp(exc.code, dict(exc.headers.items()), exc.read(CLIENT_ERROR_CAP), "/v1")
            finally:
                exc.close()
        encoding = (resp.header("Content-Encoding") or "identity").lower()
        expect(encoding == "identity", "%s answered Content-Encoding %r to a client that offers identity only"
               % (op, encoding))
        ctx.check_response(resp)
        _budget_guard(resp, op)
        expect(resp.ok, "%s with urllib's defaults must answer 200 {ok:true} as JSON: %s" % (op, resp.describe()))
        return resp.json

    invitation = ctx.invite()
    enrolled = call(None, "redeem", invite=invitation["invite"], device=ctx.unique("dev"), device_metadata={})
    ctx.track(enrolled.get("principal"))
    token = enrolled["token"]
    regs = [call(token, "register", bus="general", session_key="claude:" + str(uuid.uuid4()),
                 name=ctx.unique("agent"), kind="claude", description="", status="live", device_metadata={})
            for _ in range(2)]
    sent = call(token, "send", sender=regs[0]["id"], target=regs[1]["id"], bus="general", message=TEXT)
    call(token, "heartbeat", agents=[{"id": regs[1]["id"], "status": "live"}])
    messages = call(token, "poll_device", agents=[regs[1]["id"]])["messages"]
    expect(len(messages) == 1 and messages[0].get("id") == sent["id"] and messages[0].get("message") == TEXT,
           "delivery with urllib's defaults: %r" % (messages,))
    call(token, "ack", agent=regs[1]["id"], id=sent["id"], status="delivered", detail=WORKER_DETAIL,
         lease=messages[0]["lease"])
    call(token, "snapshot")


@check("C07", "ASCII-escaped and raw UTF-8 request bodies carry the same text", spec="Framing")
def c07_body_encodings(ctx):
    """The server MUST decode a request body to the same text whether non-ASCII characters arrive as Python's
    default ASCII escapes, surrogate pairs included, or as compact raw UTF-8 as other integrations send it, and
    MUST deliver that text byte-exactly (§3.3)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    fields = {"sender": sender.id, "target": target.id, "bus": "general", "message": TEXT, "op": "send"}
    escaped = json.dumps(fields).encode("ascii")
    raw_utf8 = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    selfcheck(b"\\ud83d\\ude00" in escaped and "\U0001F600".encode("utf-8") in raw_utf8,
              "the two encodings differ as intended")
    ids = []
    for label, body in (("ASCII-escaped", escaped), ("raw UTF-8", raw_utf8)):
        resp = ctx.post(body, dev.token)
        expect(resp.ok, "a %s send must succeed: %s" % (label, resp.describe()))
        ids.append((label, resp.json["id"]))
    for label, mid in ids:
        messages = ctx.poll(dev, [target])
        expect(len(messages) == 1 and messages[0].get("id") == mid,
               "the %s message must be delivered next: %r" % (label, messages))
        expect_eq(messages[0].get("message"), TEXT, "%s body delivered byte-exactly" % label)
        ctx.ack(target, messages[0])


@check("C08", "Only the operator's snapshot lists principals", spec="Snapshot")
def c08_snapshot_principals(ctx):
    """The operator's snapshot MUST list each device principal under principals, and the snapshot of a device MUST
    NOT carry principals at all: that list holds every device's metadata and grants (§13.1)."""
    dev = ctx.device(metadata=PRIVATE_METADATA)
    ctx.agent(dev)
    other = ctx.device(metadata=PRIVATE_METADATA)
    for viewer in (dev, other):
        snap = ctx.ok(viewer.token, "snapshot")
        expect("principals" not in snap, "a device's snapshot must not carry principals: %s"
               % short(snap.get("principals")))
    rows = ctx.admin("snapshot").get("principals")
    expect(isinstance(rows, list), "the operator's snapshot must list principals: %s" % short(rows))
    listed = {row.get("id") for row in rows if isinstance(row, dict)}
    expect({dev.principal, other.principal} <= listed, "the operator's principals must include the devices %s and %s"
           % (dev.principal, other.principal))


@check("C10", "The released Python client enrols, registers and reads a snapshot", needs=("client",),
       spec="Versioning and compatibility")
def c10_client_enrol(ctx):
    """A released Python client's own request() MUST be able to redeem an invitation anonymously, register a
    session as its register command does, read the snapshot fields its status and agents commands index, and
    (from 0.6.1) retire and re-register at an epoch above the retirement (§9.2, §19.2)."""
    module, _ = _client(ctx)
    hub = _client_hub(ctx, module)
    with _client_env(ctx):
        invitation = ctx.invite()
        metadata = {"platform": "Linux", "hostname": "host.example.com"}
        enrolled = _client_call(module, {"url": hub}, "redeem", invite=invitation["invite"],
                                device=ctx.unique("dev"), device_metadata=metadata)
        ctx.track(enrolled.get("principal"))
        # connect() saves token, principal and server_id and prints buses.
        expect(isinstance(enrolled.get("token"), str) and len(enrolled["token"]) >= 32,
               "redeem token: %r" % (enrolled.get("token"),))
        expect(isinstance(enrolled.get("principal"), str) and PRINCIPAL_ID.match(enrolled["principal"]),
               "redeem principal must be p_<32 hex>: %r" % (enrolled.get("principal"),))
        expect(isinstance(enrolled.get("buses"), list) and "general" in enrolled["buses"],
               "redeem buses: %r" % (enrolled.get("buses"),))
        sid = enrolled.get("server_id")
        expect(isinstance(sid, str) and SERVER_ID.match(sid), "redeem server_id: %r" % (sid,))
        conn = {"url": hub, "token": enrolled["token"], "principal": enrolled["principal"], "local": False,
                "server_id": sid}
        fields = dict(session_key="claude:" + str(uuid.uuid4()), name=ctx.unique("agent"), kind="claude",
                      description="", bus="general", status="live", device_metadata=metadata)
        reg = _client_call(module, conn, "register", **fields)
        expect(isinstance(reg.get("id"), str) and AGENT_ID.match(reg["id"]),
               "register id: %r" % (reg.get("id"),))
        expect(isinstance(reg.get("buses"), list) and "general" in reg["buses"],
               "register buses are authoritative to the client: %r" % (reg.get("buses"),))
        expect(is_int(reg.get("epoch")) and reg["epoch"] >= 0, "register epoch must be an integer: %r"
               % (reg.get("epoch"),))
        snap = _client_call(module, conn, "snapshot")
        expect_eq(snap["server_id"], sid, "snapshot server_id read by status")
        expect(len(snap["buses"]) >= 1, "status counts the snapshot's buses")
        general = [bus for bus in snap["buses"] if bus["name"] == "general"]
        expect(len(general) == 1 and reg["id"] in [agent["id"] for agent in general[0]["agents"]],
               "agents --bus general must list the registration")
        if hasattr(module, "attribution"):
            expect_eq(module.attribution(snap).get("principal"), enrolled["principal"], "status attribution")
        if hasattr(module, "apply_retirement"):
            retired = _client_call(module, conn, "retire", agent=reg["id"])
            expect_eq(retired.get("agent"), reg["id"], "retire names its agent")
            expect(is_int(retired.get("epoch")) and retired["epoch"] > reg["epoch"],
                   "retire epoch must rise: %r" % (retired,))
            again = _client_call(module, conn, "register", **fields)
            expect_eq(again.get("id"), reg["id"], "the same session keeps its id")
            expect(is_int(again.get("epoch")) and again["epoch"] > retired["epoch"],
                   "a re-registration's epoch must exceed the retirement's, or the client refuses it: %r"
                   % (again,))


@check("C11", "The released Python client delivers, acknowledges and answers a message", needs=("client",),
       spec="Messaging")
def c11_client_messaging(ctx):
    """A released Python client's request() MUST carry a message from an unpublished general sender to a published
    agent and its reply back, with envelopes holding every field its worker and service adapter read and with
    acks, replies and receipts in the shapes it expects (§10.3 to §10.8)."""
    module, service = _client(ctx)
    hub = _client_hub(ctx, module)
    with _client_env(ctx):
        side_a, side_b = ctx.device(), ctx.device()
        conn_a, conn_b = {"url": hub, "token": side_a.token}, {"url": hub, "token": side_b.token}
        published = _client_call(module, conn_b, "register", session_key="claude:" + str(uuid.uuid4()),
                                 name=ctx.unique("agent"), kind="claude", description="", bus="general",
                                 status="live", device_metadata={})
        # bus send from an unregistered session identifies it first (unpublished, general only).
        hidden = _client_call(module, conn_a, "identify", session_key="claude:" + str(uuid.uuid4()),
                              name=ctx.unique("agent"), kind="claude", description="", status="live",
                              device_metadata={})
        expect(isinstance(hidden.get("id"), str) and AGENT_ID.match(hidden["id"]),
               "identify id: %r" % (hidden,))
        expect_eq(hidden.get("buses"), [], "an identified, unpublished sender belongs to no bus")
        before = ctx.server_now(side_a.token)
        sent = _client_call(module, conn_a, "send", sender=hidden["id"], target=published["id"], bus="general",
                            message=TEXT)
        after = ctx.server_now(side_a.token)
        expect(isinstance(sent.get("id"), str) and MESSAGE_ID.match(sent["id"]), "send id: %r" % (sent,))
        deadline = sent.get("conversation_expires_at")
        expect(is_number(deadline) and before + DAY - TIME_SLACK <= deadline <= after + DAY + TIME_SLACK,
               "send conversation_expires_at keeps the sender's worker polling for 24 h: %r" % (deadline,))
        _client_call(module, conn_b, "heartbeat", agents=[{"id": published["id"], "status": "live"}])
        got = _client_call(module, conn_b, "poll_device", agents=[published["id"]]).get("messages", [])
        expect(len(got) == 1, "the worker must receive the message: %r" % (got,))
        env = got[0]
        _worker_envelope(env, {published["id"]}, "delivered envelope")
        expect_eq(env["id"], sent["id"], "envelope id")
        expect_eq(env["message"], TEXT, "envelope body")
        expect_eq(env["sender"]["id"], hidden["id"], "envelope sender")
        if service is not None:
            _client_normalized(service, env, 1, "the delivered envelope")
            _client_normalized(service, env, 2, "the delivered envelope")
        _client_call(module, conn_b, "ack", agent=published["id"], id=env["id"], status="delivered",
                     detail=WORKER_DETAIL, lease=env["lease"])
        answer = _client_call(module, conn_b, "reply", sender=published["id"], id=env.get("reply_to", env["id"]),
                              message="answer: " + TEXT)
        expect(isinstance(answer.get("id"), str) and MESSAGE_ID.match(answer["id"]), "reply id: %r" % (answer,))
        expect_near(answer.get("conversation_expires_at"), deadline, TIME_SLACK, "reply deadline (the conversation's)")
        back = _client_call(module, conn_a, "poll_device", agents=[hidden["id"]]).get("messages", [])
        expect(len(back) == 1 and back[0].get("id") == answer["id"], "the sender's worker receives the reply: %r"
               % (back,))
        _worker_envelope(back[0], {hidden["id"]}, "reply envelope")
        expect_eq(back[0].get("in_reply_to"), sent["id"], "reply envelope in_reply_to")
        expect_eq(back[0].get("conversation_id"), env.get("conversation_id"), "reply envelope conversation_id")
        if service is not None:
            _client_normalized(service, back[0], 2, "the reply envelope")
        _client_call(module, conn_a, "ack", agent=hidden["id"], id=back[0]["id"], status="delivered",
                     detail=WORKER_DETAIL, lease=back[0]["lease"])
        for conn, mid in ((conn_a, sent["id"]), (conn_b, sent["id"]), (conn_a, answer["id"])):
            expect_eq(_client_call(module, conn, "receipt", id=mid).get("status"), "delivered",
                      "receipt of %s" % mid)


@check("C12", "The released service adapter's reply retries are idempotent", needs=("client",), spec="Messaging")
def c12_client_service(ctx):
    """A released service adapter's reply, keyed by "service:" and a 64-hex digest, MUST return the same receipt
    when retried without delivering twice, and a reply to an unavailable conversation MUST fail with not_found,
    a code the adapter treats as final (§5.5, §10.4)."""
    module, service = _client(ctx)
    if service is None:
        raise NotApplicable("this client release has no service adapter (bus_service.py)")
    hub = _client_hub(ctx, module)
    with _client_env(ctx):
        side_s, side_x = ctx.device(), ctx.device()
        conn_s, conn_x = {"url": hub, "token": side_s.token}, {"url": hub, "token": side_x.token}
        adapter = _client_call(module, conn_s, "register", session_key="service:" + str(uuid.uuid4()),
                               name=ctx.unique("svc"), kind="service", description="", bus="general",
                               status="queueable", device_metadata={})
        asker = _client_call(module, conn_x, "register", session_key="claude:" + str(uuid.uuid4()),
                             name=ctx.unique("agent"), kind="claude", description="", bus="general",
                             status="live", device_metadata={})
        task = _client_call(module, conn_x, "send", sender=asker["id"], target=adapter["id"], bus="general",
                            message="a task for the service")
        got = _client_call(module, conn_s, "poll_device", agents=[adapter["id"]]).get("messages", [])
        expect(len(got) == 1 and got[0].get("id") == task["id"], "the service receives the task: %r" % (got,))
        _worker_envelope(got[0], {adapter["id"]}, "service envelope")
        item = _client_normalized(service, got[0], 2, "the service envelope")
        _client_call(module, conn_s, "ack", agent=adapter["id"], id=got[0]["id"], status="queued",
                     detail=SERVICE_DETAIL, lease=got[0]["lease"])
        key = "service:" + hashlib.sha256((hub + "|" + got[0]["id"]).encode()).hexdigest()
        selfcheck(len(key) == 72, "the adapter's reply key is 72 characters")
        args = {"sender": adapter["id"], "id": item["reply_to"], "message": "the service's answer",
                "request_id": key}
        first = _client_call(module, conn_s, "reply", **args)
        retry = _client_call(module, conn_s, "reply", **args)
        expect_eq(retry.get("id"), first.get("id"), "a retried service reply returns the stored receipt")
        expect_eq(retry.get("conversation_id"), first.get("conversation_id"), "retried reply conversation")
        back = _client_call(module, conn_x, "poll_device", agents=[asker["id"]]).get("messages", [])
        expect(len(back) == 1 and back[0].get("id") == first["id"], "the asker receives one reply: %r" % (back,))
        _client_call(module, conn_x, "ack", agent=asker["id"], id=back[0]["id"], status="delivered",
                     detail=WORKER_DETAIL, lease=back[0]["lease"])
        expect_eq(_client_call(module, conn_x, "poll_device", agents=[asker["id"]]).get("messages", []), [],
                  "a retried reply is not delivered twice")
        failure = _client_error(module, conn_s, "reply", sender=adapter["id"], id="m_" + uuid.uuid4().hex,
                                message="too late", request_id="service:" + "0" * 64)
        expect_eq(failure.code, "not_found", "code of a reply to an unavailable conversation")


@check("C13", "The released Python client reads the error codes it acts on", needs=("client",), spec="Errors")
def c13_client_errors(ctx):
    """Refusals MUST carry the codes a released Python client acts on: unauthorized for a stale bearer, so connect
    retries anonymously and enrols afresh, and forbidden or not_found for refusals its service adapter stops
    retrying (§5.5)."""
    module, _ = _client(ctx)
    hub = _client_hub(ctx, module)
    with _client_env(ctx):
        stale = ctx.device()
        ctx.admin("revoke", principal=stale.principal)
        invitation = ctx.invite(user=stale.user)
        refused = _client_error(module, {"url": hub, "token": stale.token}, "redeem", invite=invitation["invite"],
                                device=stale.device, device_metadata={})
        expect_eq(refused.code, "unauthorized",
                  "code for a revoked bearer, which triggers connect's anonymous retry")
        fresh = _client_call(module, {"url": hub}, "redeem", invite=invitation["invite"], device=stale.device,
                             device_metadata={})
        ctx.track(fresh.get("principal"))
        expect(fresh.get("principal") != stale.principal and fresh.get("token") != stale.token,
               "the anonymous retry enrols a new principal: %r" % (fresh.get("principal"),))
        conn = {"url": hub, "token": fresh["token"]}
        expect_eq(_client_error(module, {"url": hub, "token": "x" * 43}, "snapshot").code, "unauthorized",
                  "code for an unknown bearer")
        expect_eq(_client_error(module, conn, "register", session_key="claude:" + str(uuid.uuid4()),
                                name=ctx.unique("agent"), kind="claude", description="",
                                bus=ctx.unique("no-such-bus"), status="live", device_metadata={}).code,
                  "forbidden", "code for a bus without a grant")
        expect_eq(_client_error(module, conn, "send", sender="a_" + uuid.uuid4().hex,
                                target="a_" + uuid.uuid4().hex, bus="general", message="x").code,
                  "not_found", "code for a sender it does not own")


@check("C20", "A service client registers on each of its buses", spec="Versioning and compatibility")
def c20_ts_register(ctx):
    """Registering one service session key on each of its buses, as a deployed service client does, MUST answer
    every call with the same a_<32 hex> id, agent and bus fields (when present) equal to that id and bus, a
    buses list containing the bus and the server_id its device enrolled with (§9.2, §19.1)."""
    bus = ctx.bus()
    dev = ctx.device()
    ctx.grant(dev, bus)
    key, name = "service:" + str(uuid.uuid4()), ctx.unique("svc")
    agent, result = _ts_register(ctx, dev, "general", bus, key=key, name=name)
    memberships = sorted(b for b in result.get("buses") or [] if isinstance(b, str) and NAME_RE.match(b))
    expect_eq(memberships, sorted(["general", bus]), "the registration's buses")
    again, _ = _ts_register(ctx, dev, "general", key=key, name=name)
    expect_eq(again, agent, "registering again with the same key is the same registration")


@check("C21", "A service client's mention, reply and follow-up round trip", spec="Messaging")
def c21_ts_round_trip(ctx):
    """A service client's send with a request_id MUST return an m_ id, a c_ conversation id and a numeric
    conversation_expires_at, the reply it then takes with the poll op MUST carry every field it reads to keep a
    reply, and its own reply MUST stay in that conversation under the same deadline (§10.3, §10.4, §10.6,
    §10.7)."""
    bus = ctx.bus()
    svc_dev, peer_dev = ctx.device(), ctx.device()
    ctx.grant(svc_dev, bus)
    ctx.grant(peer_dev, bus)
    svc, _ = _ts_register(ctx, svc_dev, bus)
    peer = ctx.agent(peer_dev, bus=bus)
    mention = _ts_ok(ctx, svc_dev.token, "send", {"sender": svc, "target": peer.id, "bus": bus,
                                                  "message": TEXT, "request_id": str(uuid.uuid4())})
    _ts_send_receipt(mention, "send")
    delivered = ctx.poll(peer_dev, [peer])
    expect(len(delivered) == 1 and delivered[0].get("id") == mention["id"], "the peer receives the mention")
    expect_eq(delivered[0].get("message"), TEXT, "the mention arrives byte-exactly")
    ctx.ack(peer, delivered[0])
    answer = ctx.ok(peer_dev.token, "reply", sender=peer.id, id=mention["id"], message="answer: " + TEXT)
    got = _ts_poll(ctx, svc_dev.token, svc)
    expect(len(got) == 1, "the service client's poll hands out the reply: %r" % (got,))
    env = got[0]
    why = _ts_reply_of(env, svc, [bus])
    expect(why is None,
           "the reply envelope must read as a reply to the client (it dropped it as %s): %r" % (why, env))
    expect_eq(env["id"], answer["id"], "reply envelope id")
    expect_eq(env["in_reply_to"], mention["id"], "reply envelope in_reply_to")
    expect_eq(env["conversation_id"], mention["conversation_id"], "reply envelope conversation_id")
    expect_eq(env["sender"]["id"], peer.id, "reply envelope sender")
    expect_eq(env["message"], "answer: " + TEXT, "reply envelope body")
    _ts_ok(ctx, svc_dev.token, "ack", {"agent": svc, "id": env["id"], "lease": env["lease"],
                                       "status": "delivered", "detail": "kept"})
    expect_eq(_ts_poll(ctx, svc_dev.token, svc), [], "an acknowledged reply is not handed out again")
    follow = _ts_ok(ctx, svc_dev.token, "reply", {"sender": svc, "id": env["id"], "message": "a follow-up",
                                                  "request_id": str(uuid.uuid4())})
    _ts_send_receipt(follow, "reply")
    expect_eq(follow["conversation_id"], mention["conversation_id"], "the follow-up stays in the conversation")
    expect_near(follow["conversation_expires_at"], mention["conversation_expires_at"], TIME_SLACK,
                "the follow-up's deadline")
    back = ctx.poll(peer_dev, [peer])
    expect(len(back) == 1 and back[0].get("id") == follow["id"] and back[0].get("in_reply_to") == env["id"],
           "the peer receives the follow-up as a reply to its answer: %r" % (back,))
    ctx.ack(peer, back[0])


@check("C22", "A service client's mailbox rounds", spec="Messaging")
def c22_ts_mailbox(ctx):
    """The heartbeat, poll and ack calls a service client makes each round MUST succeed in its shapes, poll MUST
    hand out one message at a time in queue order, and a message it drops MUST take a failed ack whose detail the
    sender's receipt then shows (§9.3, §10.6, §10.8, §11.2)."""
    dev = ctx.device()
    svc, _ = _ts_register(ctx, dev, "general")
    peer = ctx.agent(dev)
    _ts_ok(ctx, dev.token, "heartbeat", {"agents": [{"id": svc, "status": "queueable"}]})
    expect_eq(_ts_poll(ctx, dev.token, svc), [], "an empty mailbox")
    detail = "only replies to its mentions are taken"
    sent = [ctx.send(peer, svc, "not a reply %d" % index) for index in range(2)]
    # One mailbox tick: poll until a poll comes back empty, taking and acknowledging each message in turn.
    taken = []
    for _ in range(TS_ROUNDS):
        got = _ts_poll(ctx, dev.token, svc)
        if not got:
            break
        for env in got:
            expect_eq(_ts_reply_of(env, svc, ["general"]), "not a reply", "how the client reads a fresh message")
            _ts_ok(ctx, dev.token, "ack", {"agent": svc, "id": env["id"], "lease": env["lease"],
                                           "status": "failed", "detail": detail})
            taken.append(env["id"])
    expect_eq(taken, [item["id"] for item in sent], "one tick takes the queued messages one per poll, in order")
    expect_eq(_ts_poll(ctx, dev.token, svc), [], "the mailbox is empty after the tick")
    _ts_ok(ctx, dev.token, "heartbeat", {"agents": [{"id": svc, "status": "queueable"}]})
    state = ctx.receipt(dev.token, sent[0]["id"])
    expect_eq(state.get("status"), "failed", "the sender's receipt of a dropped message")
    expect_eq(state.get("detail"), detail, "the sender's receipt shows the client's detail")


@check("C23", "Refusals a service client branches on", spec="Errors")
def c23_ts_branch_phrases(ctx):
    """A reply to a message that cannot be answered MUST fail with 404 not_found, a reply in a closed conversation
    with 404 not_found, and a registration without a bus grant with 403 forbidden; a deployed service client tells
    them apart by their refusal texts, "unknown or unavailable conversation", "conversation has ended or access
    changed" and "bus membership has not been granted", which a server SHOULD keep (§5.6, §9.2, §10.4)."""
    bus = ctx.bus()
    dev = ctx.device()
    ctx.grant(dev, bus)
    svc, _ = _ts_register(ctx, dev, bus)
    peer = ctx.agent(dev, bus=bus)
    _ts_refused(ctx, dev.token, "reply", {"sender": svc, "id": "m_" + uuid.uuid4().hex, "message": "late",
                                          "request_id": str(uuid.uuid4())}, 404, "not_found", NO_CONVERSATION)
    waiting = ctx.send(peer, svc, "not fetched yet", bus=bus)
    _ts_refused(ctx, dev.token, "reply", {"sender": svc, "id": waiting["id"], "message": "too early",
                                          "request_id": str(uuid.uuid4())}, 404, "not_found", NO_CONVERSATION)
    got = _ts_poll(ctx, dev.token, svc)
    expect(len(got) == 1 and got[0].get("id") == waiting["id"],
           "the service client receives the message: %r" % (got,))
    _ts_ok(ctx, dev.token, "ack", {"agent": svc, "id": got[0]["id"], "lease": got[0]["lease"],
                                   "status": "delivered", "detail": "kept"})
    left = ctx.ok(dev.token, "leave", agent=peer.id, bus=bus)
    expect(left.get("left") is True, "the peer leaves the bus: %r" % (left,))
    _ts_refused(ctx, dev.token, "reply", {"sender": svc, "id": waiting["id"], "message": "after it ended",
                                          "request_id": str(uuid.uuid4())}, 404, "not_found", CONVERSATION_ENDED)
    ungranted = {"bus": ctx.unique("no-grant"), "session_key": "service:" + str(uuid.uuid4()),
                 "name": ctx.unique("svc"), "kind": "service", "status": "queueable", "description": TS_DESCRIPTION}
    _ts_refused(ctx, dev.token, "register", ungranted, 403, "forbidden", NOT_GRANTED)


@check("C24", "Refusals a service client maps into its receipts", spec="Errors")
def c24_ts_receipt_phrases(ctx):
    """Refusals a service client maps into receipt details MUST keep their statuses and lower-case codes: an
    unknown recipient or sender (404 not_found), a retired sender (409 conflict), a reused reply request id (409
    conflict), a missing credential (401 unauthorized) and an oversized message (400 invalid_request); their
    refusal texts SHOULD be those of the spec's table (§5.2, §5.6)."""
    dev = ctx.device()
    svc, _ = _ts_register(ctx, dev, "general")
    peer = ctx.agent(dev)

    def send(sender, target, message="hello"):
        return {"sender": sender, "target": target, "bus": "general", "message": message,
                "request_id": str(uuid.uuid4())}

    _ts_refused(ctx, dev.token, "send", send(svc, "a_" + uuid.uuid4().hex), 404, "not_found", RECIPIENT_UNAVAILABLE)
    _ts_refused(ctx, dev.token, "send", send("a_" + uuid.uuid4().hex, peer.id), 404, "not_found", AGENT_UNAVAILABLE)
    gone = ctx.agent(dev)
    ctx.ok(dev.token, "retire", agent=gone.id)
    _ts_refused(ctx, dev.token, "send", send(gone.id, peer.id), 409, "conflict", RETIRED)
    _ts_refused(ctx, dev.token, "send", send(svc, peer.id, "x" * (MAX_MESSAGE + 1)), 400, "invalid_request",
                MESSAGE_BOUNDS)
    question = ctx.send(peer, svc, "a question")
    got = _ts_poll(ctx, dev.token, svc)
    expect(len(got) == 1 and got[0].get("id") == question["id"],
           "the service client receives the question: %r" % (got,))
    _ts_ok(ctx, dev.token, "ack", {"agent": svc, "id": got[0]["id"], "lease": got[0]["lease"],
                                   "status": "delivered", "detail": "kept"})
    key = str(uuid.uuid4())
    _ts_ok(ctx, dev.token, "reply", {"sender": svc, "id": question["id"], "message": "one", "request_id": key})
    _ts_refused(ctx, dev.token, "reply", {"sender": svc, "id": question["id"], "message": "two", "request_id": key},
                409, "conflict", REQUEST_REUSED)
    _ts_refused(ctx, "x" * 43, "poll", {"agent": svc}, 401, "unauthorized", AUTH_REQUIRED)


@check("C25", "A service client leaves a bus", spec="Buses and membership")
def c25_ts_leave(ctx):
    """Leaving a bus as a service client does MUST answer left: true, again when repeated, after which the
    registration no longer lists that bus (§8.6)."""
    bus = ctx.bus()
    dev = ctx.device()
    ctx.grant(dev, bus)
    key, name = "service:" + str(uuid.uuid4()), ctx.unique("svc")
    svc, _ = _ts_register(ctx, dev, "general", bus, key=key, name=name)
    for attempt in range(2):
        left = _ts_ok(ctx, dev.token, "leave", {"agent": svc, "bus": bus})
        expect(left.get("left") is True, "leave attempt %d must answer left: true: %r" % (attempt + 1, left))
    again, result = _ts_register(ctx, dev, "general", key=key, name=name)
    expect_eq(again, svc, "the registration keeps its id")
    expect_eq(result.get("buses"), ["general"], "the registration no longer lists the bus it left")


@check("C26", "A reply after the 24 h window is refused as a finished conversation", needs=("clock",), spec="Time")
def c26_ts_expired_conversation(ctx):
    """A reply attempted after its conversation's 24 h window MUST fail with 404 not_found; its refusal text SHOULD
    be "conversation has ended or access changed", which a service client reads as a finished conversation (§5.6,
    §10.1, §16.3)."""
    dev = ctx.device()
    svc, _ = _ts_register(ctx, dev, "general")
    peer = ctx.agent(dev)
    question = ctx.send(peer, svc, "answer within a day")
    got = _ts_poll(ctx, dev.token, svc)
    expect(len(got) == 1 and got[0].get("id") == question["id"],
           "the service client receives the question: %r" % (got,))
    _ts_ok(ctx, dev.token, "ack", {"agent": svc, "id": got[0]["id"], "lease": got[0]["lease"],
                                   "status": "delivered", "detail": "kept"})
    ctx.clock.advance(DAY + 2 * TIME_SLACK)
    _ts_refused(ctx, dev.token, "reply", {"sender": svc, "id": question["id"], "message": "a day late",
                                          "request_id": str(uuid.uuid4())}, 404, "not_found", CONVERSATION_ENDED)


@check("C27", "A service client's 30 s heartbeat keeps it listed", needs=("clock",),
       spec="Registration and liveness")
def c27_ts_heartbeat_cadence(ctx):
    """A registration heartbeated as queueable MUST still be listed as queueable 31 s later, because a service
    client heartbeats only every 30 s and its polls in between do not count (§9.4, §16.1)."""
    dev = ctx.device()
    svc, _ = _ts_register(ctx, dev, "general")
    _ts_ok(ctx, dev.token, "heartbeat", {"agents": [{"id": svc, "status": "queueable"}]})
    ctx.clock.advance(31)
    expect_eq(_ts_poll(ctx, dev.token, svc), [], "a poll between heartbeats")
    buses = _buses_by_name(ctx.ok(dev.token, "snapshot"), "device snapshot")
    listed = {entry.get("id"): entry for entry in buses["general"].get("agents") or [] if isinstance(entry, dict)}
    expect(svc in listed, "the service registration must be listed on general")
    expect_eq(listed[svc].get("status"), "queueable", "status 31 s after a queueable heartbeat")


@check("C30", "register ignores an unknown request member", spec="Conventions")
def c30_register_future_member(ctx):
    """register MUST ignore a request member it does not define, so that a newer client's optional additions work:
    the registration is created and published exactly as without it, and the same session registered again
    without the member keeps its id (§2.4)."""
    dev, observer = ctx.device(), ctx.device()
    name, session = ctx.unique("agent"), ctx.unique("session")
    reg = ctx.ok(dev.token, "register", bus="general", session_key=session, name=name, kind="claude",
                 **{FUTURE_MEMBER: FUTURE_VALUE})
    expect(isinstance(reg.get("id"), str) and AGENT_ID.match(reg["id"]),
           "register with an unknown member must return an a_<32 hex> id: %s" % short(reg))
    expect_eq((reg.get("name"), reg.get("buses")), (name, ["general"]), "register (name, buses)")
    row = _snapshot_row(ctx, observer, reg["id"])
    expect(row is not None and row.get("name") == name, "the registration must be listed on general: %s" % short(row))
    again = ctx.ok(dev.token, "register", bus="general", session_key=session, name=name, kind="claude")
    expect_eq(again.get("id"), reg["id"], "id when the session registers again without the member")


@check("C31", "send ignores an unknown request member", spec="Conventions")
def c31_send_future_member(ctx):
    """send MUST ignore a request member it does not define: the message is accepted and delivered exactly as
    without it (§2.4)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    sent = ctx.ok(dev.token, "send", sender=sender.id, target=target.id, bus="general", message="from a newer client",
                  **{FUTURE_MEMBER: FUTURE_VALUE})
    _sent_ok(sent, "send with an unknown member")
    expect_eq((sent["status"], sent["target"]), ("accepted", target.id), "send (status, target)")
    envelope = expect_one(ctx.poll(dev, [target]), "poll_device", sent["id"])
    expect_eq((envelope.get("message"), (envelope.get("sender") or {}).get("id")),
              ("from a newer client", sender.id), "envelope (message, sender.id)")
    ctx.ack(target, envelope)


@check("C32", "poll_device ignores an unknown request member", spec="Conventions")
def c32_poll_device_future_member(ctx):
    """poll_device MUST ignore a request member it does not define: it hands out and leases the target's message
    exactly as without it (§2.4)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    sent = ctx.send(sender, target, "polled by a newer client")
    result = ctx.ok(dev.token, "poll_device", agents=[target.id], **{FUTURE_MEMBER: FUTURE_VALUE})
    expect(isinstance(result.get("messages"), list), "poll_device must return a messages list: %s" % short(result))
    envelope = expect_one(result["messages"], "poll_device with an unknown member", sent["id"])
    _lease_seconds(result, "poll_device with an unknown member")
    expect_eq(ctx.receipt(dev, sent["id"])["status"], "leased", "receipt once handed out")
    ctx.ack(target, envelope)


@check("C33", "ack ignores an unknown request member", spec="Conventions")
def c33_ack_future_member(ctx):
    """ack MUST ignore a request member it does not define: the delivery is settled with its status and detail
    exactly as without it (§2.4)."""
    dev = ctx.device()
    sender, target = ctx.agent(dev), ctx.agent(dev)
    sent = ctx.send(sender, target, "acknowledged by a newer client")
    envelope = expect_one(ctx.poll(dev, [target]), "poll_device", sent["id"])
    acked = ctx.ok(dev.token, "ack", agent=target.id, id=envelope["id"], lease=envelope["lease"], status="queued",
                   detail="kept by a newer client", **{FUTURE_MEMBER: FUTURE_VALUE})
    expect_eq((acked.get("id"), acked.get("status")), (sent["id"], "queued"), "ack result (id, status)")
    receipt = ctx.receipt(dev, sent["id"])
    expect_eq((receipt["status"], receipt.get("detail")), ("queued", "kept by a newer client"),
              "receipt (status, detail) after the ack")
    expect_eq(ctx.poll(dev, [target]), [], "poll after the acknowledged message")


@check("C34", "heartbeat ignores an unknown request member", spec="Conventions")
def c34_heartbeat_future_member(ctx):
    """heartbeat MUST ignore a request member it does not define: the statuses it reports are applied exactly as
    without it (§2.4)."""
    dev, observer = ctx.device(), ctx.device()
    agent = ctx.agent(dev, status="live")
    result = ctx.ok(dev.token, "heartbeat", agents=[{"id": agent.id, "status": "queueable"}],
                    **{FUTURE_MEMBER: FUTURE_VALUE})
    expect(not result.get("refusals"), "a heartbeat for an unfenced agent must not refuse it: %s" % short(result))
    row = _snapshot_row(ctx, observer, agent.id)
    expect(row is not None, "the agent must stay listed on general")
    expect_eq(row.get("status"), "queueable", "status another device sees after the heartbeat")


@check("C35", "snapshot ignores an unknown request member", spec="Conventions")
def c35_snapshot_future_member(ctx):
    """snapshot MUST ignore a request member it does not define: it answers the caller's principal, the server_id
    and its buses with their agents exactly as without it (§2.4)."""
    dev = ctx.device()
    agent = ctx.agent(dev)
    snap = ctx.ok(dev.token, "snapshot", **{FUTURE_MEMBER: FUTURE_VALUE})
    expect_eq(snap.get("principal"), dev.principal, "snapshot principal")
    if dev.enrollment.get("server_id") is not None:
        expect_eq(snap.get("server_id"), dev.enrollment["server_id"], "snapshot server_id (as redeem reported it)")
    buses = _buses_by_name(snap, "snapshot with an unknown member")
    expect("general" in buses, "the snapshot must list general")
    listed = {row.get("id") for row in buses["general"].get("agents") or [] if isinstance(row, dict)}
    expect(agent.id in listed, "the snapshot must list the device's agent on general")


# --------------------------------------------------------------------------- runner

# The checks that show persistence across a restart. A run in which they were not applicable, and which did not
# verify a migration either (--seed-in), reports claim_complete false in its JSON report.
PERSISTENCE_CHECKS = frozenset(["S28"] + ["X%02d" % number for number in range(1, 18)])


def load_extra(path):
    spec = importlib.util.spec_from_file_location("bus_conformance_extra_%d" % abs(hash(path)), path)
    if spec is None or spec.loader is None:
        raise ValueError("cannot load --extra %s" % path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not callable(getattr(module, "register", None)):
        raise ValueError("--extra %s has no register(conformance) function" % path)
    module.register(sys.modules[__name__])


def select(checks, only, skip):
    """The checks --only and --skip select (a group letter or an id prefix, in any case): every check that needs
    no clock first, by group and id, then the clock checks, by group and id."""
    only = [t.upper() for t in only]
    skip = [t.upper() for t in skip]

    def matches(c, tokens):
        return any(c.group == t if len(t) == 1 else c.id.upper().startswith(t) for t in tokens)
    chosen = [c for c in checks if (not only or matches(c, only)) and not (skip and matches(c, skip))]
    group_order = {g: i for i, g in enumerate(GROUPS)}
    return sorted(chosen, key=lambda c: ("clock" in c.needs, group_order.get(c.group, len(group_order)), c.id))


def run_check(ctx, c, strict):
    """Run one check: (status, detail, notes, not_applicable). not_applicable is true for a SKIP because a
    capability the run configured turned out to be absent. FixtureBudgetExhausted propagates and stops the run."""
    missing = [need for need in c.needs if not ctx.has(need)]
    if missing:
        absent = all(ctx.turned_absent(need) for need in missing)
        return "SKIP", "needs " + ", ".join("%s (%s)" % (need, ctx.need_hint(need)) for need in missing), [], absent
    ctx.begin(c.id)
    _Run.ctx = ctx
    absent = False
    try:
        c.fn(ctx)
        if ctx.violations:
            raise CheckFailed("; ".join(ctx.violations[:3]))
        outcome, detail = "PASS", ""
    except FixtureBudgetExhausted:
        raise
    except Skip as exc:
        outcome, detail = "SKIP", str(exc)
        absent = isinstance(exc, NotApplicable)
        # Under --strict a check that every declared capability is configured for may not skip at run time, unless
        # a capability turned out to be absent (a hook without /restart, a client release without the feature).
        still = [need for need in c.needs if not ctx.has(need)]
        if strict and not still and not absent:
            outcome, detail = "FAIL", "skipped at run time although its needs are configured (--strict): " + detail
    except CheckFailed as exc:
        outcome, detail = "FAIL", str(exc)
    except Exception as exc:  # noqa: BLE001 - a broken check or an unreachable server
        outcome = "ERROR"
        detail = "%s: %s" % (type(exc).__name__, exc)
        if ctx.options.verbose:
            detail += "\n" + traceback.format_exc()
    finally:
        _Run.ctx = None
        ctx.release()
    if c.known_defect and not strict:
        outcome = {"PASS": "XPASS", "FAIL": "XFAIL"}.get(outcome, outcome)
    return outcome, detail, list(ctx.notes), absent and outcome == "SKIP"


def _output(path, what, mode=None):
    """Open an output file before the run, so that a path that cannot be written is a usage error (exit 2)."""
    try:
        if mode is None:
            return open(path, "w")
        handle = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w")
        os.chmod(path, mode)
        return handle
    except OSError as exc:
        raise ValueError("cannot write %s %s: %s" % (what, path, exc.strerror or exc)) from None


def preflight(ctx):
    """Configuration errors to report with exit status 2 before any check runs, or None."""
    try:
        probe = ctx.get("/health")
    except (OSError, http.client.HTTPException) as exc:
        return "cannot reach %s: %s" % (ctx.url, exc)
    if probe.status >= 500:
        return "%s/health answered HTTP %d" % (ctx.url, probe.status)
    if probe.status == 401:
        return ("%s/health answered 401: the server requires the gateway credential; check --gateway-secret"
                % ctx.url)
    try:
        snap = ctx.post({"op": "snapshot"}, ctx.admin_token, check_invariants=False)
    except (OSError, http.client.HTTPException) as exc:
        return "cannot reach %s/v1: %s" % (ctx.url, exc)
    if not snap.ok or snap.json.get("is_admin") is not True:
        return ("the operator snapshot did not succeed as the operator (%s); check --admin-token"
                % ("is_admin %r" % (snap.json.get("is_admin"),) if snap.ok else snap.describe()))
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Black-box conformance suite for the COM8 bus /v1 protocol.")
    parser.add_argument("--url", help="server under test, e.g. http://127.0.0.1:7433")
    parser.add_argument("--admin-token", help="operator bearer for this server; write --admin-token=TOKEN (or set "
                        "BUS_CONFORMANCE_ADMIN_TOKEN)")
    parser.add_argument("--admin-token-file", help="read the operator bearer from this file")
    parser.add_argument("--clock-url", help="test clock hook: GET /now, POST /advance, POST /restart")
    parser.add_argument("--gateway-secret", help="gateway credential for browser and chat-bridge checks; write "
                        "--gateway-secret=SECRET")
    parser.add_argument("--gateway-required-everywhere", action="store_true",
                        help="the server is deployed so that /v1 and GET /health also require the gateway credential")
    parser.add_argument("--chat-reader", action="append", default=[], metavar="LOGIN=IDENTITY",
                        help="a reader the server grants human chat as IDENTITY (repeatable; or set "
                        "BUS_CONFORMANCE_CHAT_READERS=login=identity,...)")
    parser.add_argument("--scoped-reader", action="append", default=[], metavar="LOGIN",
                        help="a reader that receives a view assertion (repeatable; default: the logins of the form "
                        "owui.<uuid>)")
    parser.add_argument("--chat-bus", help="the bus the chat readers' grants name (default general, or "
                        "BUS_CONFORMANCE_CHAT_BUS)")
    parser.add_argument("--ungranted-reader", metavar="LOGIN", help="a reader the gateway authenticates without a "
                        "chat grant (default conformance-nochat, or BUS_CONFORMANCE_UNGRANTED_READER)")
    parser.add_argument("--client-lib", help="a com8 lib/ directory whose client the C checks drive")
    parser.add_argument("--users", default="", help="comma-separated account handles the server accepts for "
                        "invitations, when it has a configured roster (or set BUS_CONFORMANCE_USERS)")
    parser.add_argument("--seed-out", help="X group: write a migration seed manifest to this path, mode 0600 (it "
                        "holds bearer tokens; clock checks SKIP in a seeding run)")
    parser.add_argument("--seed-in", help="X group: verify the server still honours this seed manifest (clock "
                        "checks SKIP in a verifying run)")
    parser.add_argument("--strict", action="store_true", help="known defects count as ordinary checks, and a check "
                        "that SKIPs at run time although its needs are configured FAILs")
    parser.add_argument("--strict-wording", action="store_true", help="a refusal text that differs from the spec's "
                        "table of refusal texts FAILs instead of being a NOTE")
    parser.add_argument("--only", default="", help="comma-separated groups (T) or check ids/prefixes (M07), in any "
                        "case")
    parser.add_argument("--skip", default="", help="comma-separated groups or check ids/prefixes to leave out")
    parser.add_argument("--extra", action="append", default=[], help="module with register(conformance)")
    parser.add_argument("--json", dest="json_path", help="write a JSON report to this path")
    parser.add_argument("--list", action="store_true", help="list the selected checks and exit")
    parser.add_argument("--verbose", action="store_true", help="tracebacks for ERROR results")
    options = parser.parse_args(argv)

    try:
        for path in options.extra:
            load_extra(path)
    except Exception as exc:  # noqa: BLE001
        print("bus-conformance: %s" % exc, file=sys.stderr)
        return 2
    only = [t.strip() for t in options.only.split(",") if t.strip()]
    skip = [t.strip() for t in options.skip.split(",") if t.strip()]
    checks = select(list(REGISTRY.checks.values()), only, skip)
    if not checks:
        print("bus-conformance: no check matches --only %r --skip %r" % (options.only, options.skip),
              file=sys.stderr)
        return 2
    if options.list:
        for c in checks:
            flags = (" needs=" + ",".join(c.needs) if c.needs else "") + (" known-defect" if c.known_defect else "")
            print("%-5s %s%s\n      spec: %s\n      %s" % (c.id, c.title, flags, c.spec or "-", c.requirement))
        return 0
    if not options.url:
        parser.error("--url is required")
    if options.admin_token_file and not options.admin_token:
        try:
            with open(options.admin_token_file) as handle:
                options.admin_token = handle.read().strip()
        except (OSError, UnicodeError) as exc:
            parser.error("cannot read --admin-token-file %s: %s" % (options.admin_token_file, exc))
    options.admin_token = options.admin_token or os.environ.get("BUS_CONFORMANCE_ADMIN_TOKEN")
    if not options.admin_token:
        parser.error("the operator token is required: --admin-token=TOKEN, --admin-token-file or "
                     "BUS_CONFORMANCE_ADMIN_TOKEN (only --list runs without one)")
    if options.seed_in and options.seed_out:
        parser.error("--seed-in and --seed-out are separate runs")
    if options.gateway_required_everywhere and not options.gateway_secret:
        parser.error("--gateway-required-everywhere needs --gateway-secret")
    try:
        ctx = Ctx(options)
    except ValueError as exc:
        parser.error(str(exc))
    if options.seed_in:
        try:
            with open(options.seed_in) as handle:
                ctx.seeded = json.load(handle)
        except (OSError, ValueError, UnicodeError) as exc:
            parser.error("cannot read --seed-in %s: %s" % (options.seed_in, exc))
    try:
        json_out = _output(options.json_path, "--json") if options.json_path else None
        seed_out = _output(options.seed_out, "--seed-out", 0o600) if options.seed_out else None
    except ValueError as exc:
        parser.error(str(exc))

    def abandon(message):
        """Stop with exit status 2, leaving no empty report or manifest behind."""
        for handle in (json_out, seed_out):
            if handle is not None:
                handle.close()
                with contextlib.suppress(OSError):
                    os.unlink(handle.name)
        print("bus-conformance: %s" % message, file=sys.stderr)
        return 2

    _Run.strict_wording = options.strict_wording
    problem = preflight(ctx)
    if problem:
        return abandon(problem)

    started = time.time()
    results = []
    notes = []
    counts = {}
    not_applicable = []
    try:
        for c in checks:
            t0 = time.monotonic()
            outcome, detail, check_notes, absent = run_check(ctx, c, options.strict)
            elapsed = int((time.monotonic() - t0) * 1000)
            counts[outcome] = counts.get(outcome, 0) + 1
            if absent:
                not_applicable.append(c.id)
            results.append({"id": c.id, "group": c.group, "title": c.title, "status": outcome, "detail": detail,
                            "ms": elapsed, "known_defect": c.known_defect, "spec": c.spec,
                            "requirement": c.requirement, "notes": check_notes})
            notes.extend({"id": c.id, "note": text} for text in check_notes)
            line = "%-5s %-5s %s (%d ms)" % (outcome, c.id, c.title, elapsed)
            if outcome in ("FAIL", "ERROR", "XFAIL", "SKIP") and detail:
                line += "\n        " + detail.replace("\n", "\n        ")
            for text in check_notes:
                line += "\n        NOTE: " + text
            print(line, flush=True)
    except FixtureBudgetExhausted as exc:
        return abandon("the server's fixture budget is exhausted (%s); use a fresh server" % exc)
    if seed_out is not None:
        with seed_out:
            json.dump(ctx.seed, seed_out, indent=2, sort_keys=True)
    bad = counts.get("FAIL", 0) + counts.get("ERROR", 0)
    green = bad == 0
    # A run whose persistence checks were not applicable (a clock hook without /restart) has shown nothing about
    # persistence, unless it verified a migration (--seed-in): it cannot support a claim of conformance.
    unshown = [cid for cid in not_applicable if cid in PERSISTENCE_CHECKS]
    claim_complete = not (unshown and not options.seed_in)
    summary = ", ".join("%d %s" % (counts[k], k) for k in ("PASS", "FAIL", "ERROR", "XFAIL", "XPASS", "SKIP")
                        if counts.get(k))
    if not_applicable:
        summary += " (%d not applicable)" % len(not_applicable)
    if notes:
        summary += "; %d NOTE" % len(notes)
    if not claim_complete:
        print("\nThe persistence checks %s were not applicable (the clock hook has no /restart) and no migration was "
              "verified (--seed-in): this run cannot support a claim of conformance." % ", ".join(unshown))
    print("\nbus-conformance %s: %d checks: %s (clock: %s, gateway: %s%s, chat readers: %d, strict: %s%s) -> %s"
          % (SUITE_VERSION, len(results), summary or "none", "yes" if ctx.clock else "no",
             "yes" if ctx.gateway_secret else "no", " everywhere" if ctx.gateway_everywhere else "",
             sum(len(r) for r in ctx.chat_groups.values()), "yes" if options.strict else "no",
             ", wording" if options.strict_wording else "", "GREEN" if green else "RED"))
    if json_out is not None:
        with json_out:
            json.dump({"suite_version": SUITE_VERSION, "url": ctx.url, "started": started, "finished": time.time(),
                       "strict": options.strict, "strict_wording": options.strict_wording, "clock": bool(ctx.clock),
                       "gateway": bool(ctx.gateway_secret), "gateway_everywhere": ctx.gateway_everywhere,
                       "chat": bool(ctx.chat_groups), "seed_in": bool(options.seed_in), "counts": counts,
                       "green": green, "not_applicable": not_applicable, "claim_complete": claim_complete,
                       "notes": notes, "results": results}, json_out, indent=2)
    return 0 if green else 1


if __name__ == "__main__":
    sys.exit(main())
