#!/usr/bin/env python3
"""Black-box conformance suite for the COM8 bus /v1 protocol (docs/BUS-PROTOCOL-V1.md).

    python3 scripts/bus-conformance.py --url http://127.0.0.1:PORT --admin-token TOKEN
                                       [--clock-url URL] [--gateway-secret S] [--strict]
                                       [--only T,E,M07] [--skip ...] [--extra FILE ...] [--json PATH]

It speaks only HTTP to the server under test, uses the Python standard library, and creates its own
uniquely named buses, users, devices and agents, so it can run repeatedly against one server.

Statuses: PASS, FAIL, ERROR (the check itself broke), SKIP (a test hook it needs is absent),
XFAIL/XPASS (a check marked as a known defect of some implementation failed/passed; --strict turns
known defects into ordinary checks). Exit status: 0 green, 1 failures, 2 usage or connectivity.

Test hooks (never enabled in production):
  --clock-url  GET /now, POST /advance {"seconds": N}, optional POST /restart (see the spec's
               "Conformance test hooks"). Checks that need time to pass run last, after every
               check that does not, so an advanced clock cannot disturb them.
  --gateway-secret  the gateway credential for the browser and chat-bridge routes; it is sent on
               every request, as a trusted gateway would.
  --extra FILE  a Python module whose register(conformance) adds checks with the same API.
"""

import argparse
import base64
import concurrent.futures
import hashlib
import http.client
import importlib.util
import json
import os
import re
import secrets
import sys
import time
import traceback
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlsplit

SUITE_VERSION = "1.0.0"

# Contract values from docs/BUS-PROTOCOL-V1.md ("Limits" and "Time").
MAX_BODY = 128 * 1024
MAX_MESSAGE = 32 * 1024
MAX_PENDING = 256
POLL_LIMIT = 32
MAX_CHAT_PAGE_BYTES = 512 * 1024
LEASE_TTL = 60
LIVE_TTL = 45
MESSAGE_TTL = 86400
RECEIPT_RETENTION = 7 * 86400
CHAT_RETENTION = 30 * 86400
CLIENT_TIMEOUT = 12
CLIENT_RESPONSE_CAP = 2 * 1024 * 1024
CLIENT_ERROR_CAP = 64 * 1024
SERVICE_FENCE_PROTOCOL = "service-fence/epoch-v1"
STATUS_FOR_CODE = {"unauthorized": 401, "forbidden": 403, "not_found": 404, "conflict": 409,
                   "ambiguous": 409, "limit": 429, "too_large": 413}
GROUPS = {"T": "transport", "E": "enrolment", "R": "registration", "M": "messaging",
          "S": "service fences", "B": "browser and chat bridge", "X": "persistence and migration",
          "C": "client compatibility"}
AGENT_ID = re.compile(r"a_[0-9a-f]{32}\Z")
PRINCIPAL_ID = re.compile(r"p_[0-9a-f]{32}\Z")
MESSAGE_ID = re.compile(r"m_[0-9a-f]{32}\Z")
CONVERSATION_ID = re.compile(r"c_[0-9a-f]{32}\Z")
EVENT_ID = re.compile(r"e_[0-9a-f]{32}\Z")
CHAT_ID = re.compile(r"hc_[0-9a-f]{32}\Z")
CHAT_USER_MSG_ID = re.compile(r"hm_[0-9a-f]{32}\Z")
CHAT_REPLY_ID = re.compile(r"hr_[0-9a-f]{32}\Z")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}\Z")
OPENWEBUI_REQUEST_NS = uuid.UUID("e286abce-c8bd-5ce1-9bb8-9af2e03f8bad")


# --------------------------------------------------------------------------- outcomes and assertions

class CheckFailed(AssertionError):
    """The server under test violated the requirement the check pins."""


class Skip(Exception):
    """A test hook or prerequisite the check needs is unavailable."""


def fail(message):
    raise CheckFailed(message)


def expect(condition, message):
    if not condition:
        raise CheckFailed(message)


def expect_eq(actual, expected, what):
    if actual != expected:
        raise CheckFailed("%s: expected %s, got %s" % (what, _short(expected), _short(actual)))


def expect_keys(obj, keys, what):
    if not isinstance(obj, dict):
        raise CheckFailed("%s: expected an object, got %s" % (what, _short(obj)))
    missing = [key for key in keys if key not in obj]
    if missing:
        raise CheckFailed("%s: missing %s (has %s)" % (what, ", ".join(missing), ", ".join(sorted(obj))))


def expect_type(value, types, what):
    if isinstance(value, bool) and bool not in (types if isinstance(types, tuple) else (types,)):
        raise CheckFailed("%s: expected %s, got a boolean" % (what, types))
    if not isinstance(value, types):
        raise CheckFailed("%s: expected %s, got %s" % (what, types, _short(value)))


def _short(value, limit=160):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=True, default=repr)
    return text if len(text) <= limit else text[:limit] + "..."


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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
    def __init__(self, status, headers, body, path):
        self.status, self.headers, self.body, self.path = status, headers, body, path
        self.json = None
        if body:
            try:
                self.json = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeError):
                self.json = None

    def header(self, name, default=None):
        target = name.lower()
        for key, value in self.headers.items():
            if key.lower() == target:
                return value
        return default

    @property
    def ok(self):
        return self.status == 200 and isinstance(self.json, dict) and self.json.get("ok") is True

    @property
    def code(self):
        return self.json.get("code") if isinstance(self.json, dict) else None

    def describe(self):
        return "HTTP %s %s" % (self.status, _short(self.json if self.json is not None else self.body))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Released clients never follow redirects; a redirect is a failure, not a hop.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Clock:
    def __init__(self, url):
        self.url = url.rstrip("/")

    def _call(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method,
                                         headers={"Content-Type": "application/json"} if data else {})
        with _OPENER.open(request, timeout=CLIENT_TIMEOUT) as response:
            return json.loads(response.read().decode("utf-8"))

    def now(self):
        return float(self._call("GET", "/now")["now"])

    def advance(self, seconds):
        return float(self._call("POST", "/advance", {"seconds": seconds})["now"])

    def restart(self):
        try:
            return self._call("POST", "/restart", {}).get("restarted") is True
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise Skip("the clock hook does not support /restart") from None
            raise


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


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


class Ctx:
    """Per-run fixture shared by every check. Methods raise CheckFailed on contract violations."""

    def __init__(self, options):
        self.url = options.url.rstrip("/")
        parsed = urlsplit(self.url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("--url must be an http(s) URL")
        self.scheme, self.host = parsed.scheme, parsed.hostname
        self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.base_path = parsed.path.rstrip("/")
        self.admin_token = options.admin_token
        self.clock = Clock(options.clock_url) if options.clock_url else None
        self.gateway_secret = options.gateway_secret
        self.chat_reader = options.chat_reader
        self.client_lib = options.client_lib
        self.options = options
        self.run_id = secrets.token_hex(3)
        self._counter = 0
        self._configured_users = None
        self.violations = []
        self.notes = []
        self.seed = {}       # written by --seed-out checks
        self.seeded = None   # loaded from --seed-in

    # ---- capabilities
    def has(self, need):
        return {"clock": self.clock is not None, "restart": self.clock is not None,
                "gateway": bool(self.gateway_secret), "client": bool(self.client_lib),
                "seed": bool(self.options.seed_out), "seeded": self.seeded is not None,
                "admin": bool(self.admin_token)}.get(need, False)

    def now(self):
        return self.clock.now() if self.clock is not None else time.time()

    # ---- names & users
    def unique(self, prefix="x"):
        self._counter += 1
        value = re.sub(r"[^a-z0-9._-]", "-", ("%s-%s-%d" % (prefix, self.run_id, self._counter)).lower())
        value = value.lstrip("._-") or "x"
        return value[:63]

    def configured_users(self):
        """Return configured BUS_READER_USERS handles if the server enforces an explicit roster."""
        if self._configured_users is None:
            if not self.admin_token:
                self._configured_users = []
            else:
                snap = self.ok(self.admin_token, "snapshot")
                users = snap.get("users")
                if isinstance(users, list) and users:
                    self._configured_users = [u["id"] for u in users if isinstance(u, dict) and u.get("id")]
                else:
                    self._configured_users = []
        return list(self._configured_users)

    def pick_user(self, index=0):
        roster = self.configured_users()
        if roster:
            return roster[index % len(roster)]
        return self.unique("u")

    # ---- transport
    def _headers(self, token=None, headers=None, content_type="application/json"):
        out = {}
        if content_type is not None:
            out["Content-Type"] = content_type
        if token is not None:
            out["Authorization"] = "Bearer " + token
        if self.gateway_secret:
            out["X-Communicate-Bus-Gateway"] = self.gateway_secret
        for key, value in (headers or {}).items():
            if value is None:
                out.pop(key, None)
            else:
                out[key] = value
        return out

    def gateway_headers(self, reader, reader_hash=None, view=None):
        out = {"X-Communicate-Bus-Reader": reader,
               "X-Communicate-Bus-Reader-Hash": reader_hash or _sha256("pw:" + reader)}
        if view is not None:
            out["X-Communicate-Bus-View"] = view if isinstance(view, str) else json.dumps(view, separators=(",", ":"))
        return out

    def post(self, body, token=None, *, path="/v1", headers=None, content_type="application/json",
             timeout=CLIENT_TIMEOUT, check_invariants=True):
        data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.url + path, data=data, method="POST",
                                         headers=self._headers(token, headers, content_type))
        resp = self._open(request, path, timeout)
        if check_invariants:
            self._invariants(resp)
        return resp

    def get(self, path, *, headers=None, timeout=CLIENT_TIMEOUT):
        request = urllib.request.Request(self.url + path, method="GET",
                                         headers=self._headers(None, headers, None))
        return self._open(request, path, timeout)

    def _open(self, request, path, timeout):
        try:
            with _OPENER.open(request, timeout=timeout) as response:
                body = response.read(8 * 1024 * 1024 + 1)
                return Resp(response.status, dict(response.headers.items()), body, path)
        except urllib.error.HTTPError as exc:
            body = exc.read(8 * 1024 * 1024 + 1) if exc.fp else b""
            return Resp(exc.code, dict(exc.headers.items()) if exc.headers else {}, body, path)

    def raw(self, method, path, *, headers=None, body=b"", timeout=CLIENT_TIMEOUT):
        """Send exactly these headers and bytes (no defaults, no gateway header unless given)."""
        connection_class = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        connection = connection_class(self.host, self.port, timeout=timeout)
        try:
            connection.putrequest(method, self.base_path + path, skip_host=True, skip_accept_encoding=True)
            sent = {key.lower() for key, _ in (headers or [])} if isinstance(headers, list) else \
                {key.lower() for key in (headers or {})}
            if "host" not in sent:
                connection.putheader("Host", "%s:%d" % (self.host, self.port))
            items = headers if isinstance(headers, list) else list((headers or {}).items())
            for key, value in items:
                connection.putheader(key, value)
            connection.endheaders(body if body else None)
            response = connection.getresponse()
            return Resp(response.status, dict(response.getheaders()), response.read(8 * 1024 * 1024 + 1), path)
        finally:
            connection.close()

    def _invariants(self, resp):
        if resp.path != "/v1" and not resp.path.startswith("/_bus/"):
            return
        if len(resp.body) > CLIENT_RESPONSE_CAP:
            self.violations.append("%s response of %d bytes exceeds the %d-byte client cap"
                                   % (resp.path, len(resp.body), CLIENT_RESPONSE_CAP))
        if resp.status == 200:
            if not isinstance(resp.json, dict) or not isinstance(resp.json.get("ok"), bool):
                self.violations.append("%s 200 response is not a JSON object with boolean ok: %s"
                                       % (resp.path, _short(resp.body)))
            elif resp.json["ok"] is not True:
                self.violations.append("%s answered 200 with ok:false; errors must be non-2xx: %s"
                                       % (resp.path, _short(resp.json)))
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
                                   % (resp.path, resp.status, _short(resp.body)))
            return
        wanted = STATUS_FOR_CODE.get(data["code"], 500 if data["code"] == "internal_error" else 400)
        if resp.status != wanted:
            self.violations.append("%s code %r came with HTTP %d; the status map requires %d"
                                   % (resp.path, data["code"], resp.status, wanted))

    # ---- RPC helpers
    def call(self, token, op, **fields):
        return self.post(dict({"op": op}, **fields), token)

    def ok(self, token, op, **fields):
        resp = self.call(token, op, **fields)
        if not resp.ok:
            fail("%s should succeed: %s" % (op, resp.describe()))
        return resp.json

    def err(self, token, op, code, http_status=None, /, **fields):
        if http_status is None and type(fields.get("status")) is int:
            http_status = fields.pop("status")
        resp = self.call(token, op, **fields)
        if resp.status < 400:
            fail("%s should fail with %s: %s" % (op, code, resp.describe()))
        codes = code if isinstance(code, (tuple, list, set)) else (code,)
        if resp.code not in codes:
            fail("%s should fail with code %s: %s" % (op, " or ".join(codes), resp.describe()))
        wanted = http_status or STATUS_FOR_CODE.get(resp.code, 400)
        if resp.status != wanted:
            fail("%s failed with code %s but HTTP %d (expected %d)" % (op, resp.code, resp.status, wanted))
        return resp.json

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
        return self.admin("invite", bus=bus, user=user or self.pick_user(), ttl=ttl)

    def device(self, bus="general", user=None, device=None, metadata=None):
        user = user or self.pick_user()
        invitation = self.invite(bus, user)
        fields = {"invite": invitation["invite"], "device": device or self.unique("dev")}
        if metadata is not None:
            fields["device_metadata"] = metadata
        enrollment = self.ok(None, "redeem", **fields)
        expect(isinstance(enrollment.get("token"), str) and len(enrollment["token"]) >= 32,
               "redeem must return a bearer token of at least 32 characters: %s" % _short(enrollment))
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
               "register must return an id like a_<32 hex>: %s" % _short(reg))
        return Agent(reg, dev, name, bus, session_key, kind)

    def send(self, sender, target, message, bus="general", **extra):
        target_id = target.id if isinstance(target, Agent) else target
        return self.ok(sender.device.token, "send", sender=sender.id, bus=bus, target=target_id,
                       message=message, **extra)

    def poll(self, dev, agents, **extra):
        ids = [a.id if isinstance(a, Agent) else a for a in agents]
        result = self.ok(dev.token, "poll_device", agents=ids, **extra)
        expect(isinstance(result.get("messages"), list), "poll_device must return a messages list: %s"
               % _short(result))
        return result["messages"]

    def ack(self, agent, msg, status="delivered", detail="", **extra):
        return self.ok(agent.device.token, "ack", agent=agent.id, id=msg["id"], lease=msg["lease"],
                       status=status, detail=detail, **extra)

    def restart(self):
        if self.clock is None:
            raise Skip("needs --clock-url with /restart")
        self.clock.restart()
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                if self.get("/health").status == 200:
                    return
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.1)
        fail("the server did not answer /health within 15 s of a restart")

    def chat_session(self):
        """Return (reader, reader_hash, browser_token, chat_bus) or Skip if chat is not configured."""
        reader = self.chat_reader
        reader_hash = _sha256("pw:" + reader)
        hdrs = self.gateway_headers(reader, reader_hash)
        resp = self.get("/_bus/session", headers=hdrs)
        if resp.status == 403:
            raise Skip("chat reader %r is not authorized for /_bus/session (%s)" % (reader, resp.describe()))
        expect(resp.ok and isinstance(resp.json.get("token"), str),
               "GET /_bus/session failed for chat reader %r: %s" % (reader, resp.describe()))
        token = resp.json["token"]
        snap_resp = self.post({"op": "snapshot"}, token, headers=hdrs)
        expect(snap_resp.ok, "browser snapshot failed: %s" % snap_resp.describe())
        chat_cfg = snap_resp.json.get("chat") or {}
        if not chat_cfg.get("enabled") or not chat_cfg.get("buses"):
            raise Skip("chat reader %r has no chat buses enabled (configure BUS_CHAT_READERS)" % reader)
        return reader, reader_hash, token, chat_cfg["buses"][0]


def python_payload_hash(body):
    """sha256 of Python's canonical JSON (sorted keys, no spaces, ASCII escapes), as clients compute it."""
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def parallel(n, fn):
    """Run fn(i) for i in range(n) on n threads at once; return results or exceptions in order."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=n) as pool:
        futures = [pool.submit(fn, i) for i in range(n)]
        out = []
        for future in futures:
            try:
                out.append(future.result(timeout=60))
            except Exception as exc:  # noqa: BLE001 - reported by the caller
                out.append(exc)
        return out


def _bus_entry(snap, bus_name):
    for entry in snap.get("buses") or []:
        if entry.get("name") == bus_name:
            return entry
    return None


def _agent_entry(bus_entry, agent_id):
    if bus_entry is None:
        return None
    for entry in bus_entry.get("agents") or []:
        if entry.get("id") == agent_id:
            return entry
    return None


def _find_edge(bus_entry, source_id, target_id):
    if bus_entry is None:
        return None
    for edge in (bus_entry.get("graph") or {}).get("edges") or []:
        if edge.get("source") == source_id and edge.get("target") == target_id:
            return edge
    return None


# --------------------------------------------------------------------------- T: transport

@check("T01", "POST /v1 is the only RPC endpoint", spec="1.1 Framing")
def t01_rpc_path(ctx):
    """The RPC endpoint is exactly POST /v1: other paths, query strings and GET /v1 must not serve 2xx or redirect."""
    body = {"op": "snapshot"}
    for path in ("/v1/", "/v2", "/v1/snapshot", "/V1", "/v1?x=1"):
        resp = ctx.post(body, ctx.admin_token, path=path, check_invariants=False)
        expect(resp.status in (400, 404, 405), "POST %s must be refused with 404 (or 405), got %s"
               % (path, resp.describe()))
    resp = ctx.get("/v1")
    expect(resp.status in (404, 405), "GET /v1 must be refused with 404 or 405, got %s" % resp.describe())


@check("T02", "Unknown operations fail with HTTP 400 and JSON error", needs=("admin",), spec="1.3 Errors")
def t02_unknown_op(ctx):
    """An authenticated request naming an unknown op fails with HTTP 400 and {ok:false, error, code}."""
    resp = ctx.call(ctx.admin_token, "no_such_operation_" + ctx.run_id)
    expect_eq(resp.status, 400, "unknown op status")
    expect(isinstance(resp.json, dict) and resp.json.get("ok") is False and isinstance(resp.json.get("code"), str),
           "unknown op must return {ok:false,error,code}, got %s" % resp.describe())


@check("T03", "GET /health answers 200 {ok:true}", spec="1.4 Companion routes")
def t03_health(ctx):
    """GET /health returns 200 with JSON {ok:true} and requires no bearer credentials."""
    resp = ctx.get("/health")
    expect(resp.status == 200 and isinstance(resp.json, dict) and resp.json.get("ok") is True,
           "GET /health must be 200 {ok:true}, got %s" % resp.describe())


@check("T04", "Missing, malformed or invalid bearer fails with 401 unauthorized", spec="2.1 Bearer tokens")
def t04_unauthorized(ctx):
    """Any op other than redeem without a valid Bearer token fails with HTTP 401 and code unauthorized."""
    ctx.err(None, "snapshot", "unauthorized")
    ctx.err("short", "snapshot", "unauthorized")
    ctx.err("x" * 43, "snapshot", "unauthorized")
    # Case-sensitive "Bearer " prefix: lowercase "bearer " must be refused.
    resp = ctx.post({"op": "snapshot"}, headers={"Authorization": "bearer " + ("x" * 43)})
    expect_eq(resp.status, 401, "lowercase bearer status")
    expect_eq(resp.code, "unauthorized", "lowercase bearer code")


@check("T05", "Strict HTTP framing: Content-Type, Transfer-Encoding, JSON syntax", needs=("admin",), spec="1.1 Framing")
def t05_framing(ctx):
    """POST /v1 requires a single application/json Content-Type, rejects Transfer-Encoding, and rejects bad JSON."""
    gw = [("X-Communicate-Bus-Gateway", ctx.gateway_secret)] if ctx.gateway_secret else []
    auth = [("Authorization", "Bearer " + ctx.admin_token)]
    payload = b'{"op":"snapshot"}'

    # Content-Type with charset parameter succeeds.
    ok_resp = ctx.post(payload, ctx.admin_token, content_type="application/json; charset=utf-8")
    expect(ok_resp.ok, "application/json; charset=utf-8 must succeed: %s" % ok_resp.describe())

    # Wrong Content-Type -> 400.
    bad_ct = ctx.post(payload, ctx.admin_token, content_type="text/plain")
    expect_eq(bad_ct.status, 400, "text/plain Content-Type status")
    expect_eq(bad_ct.code, "invalid_request", "text/plain Content-Type code")

    # Duplicate Content-Type header -> 400.
    dup_ct = ctx.raw("POST", "/v1", headers=gw + auth + [
        ("Content-Type", "application/json"),
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(payload))),
    ], body=payload)
    expect_eq(dup_ct.status, 400, "duplicate Content-Type status")

    # Transfer-Encoding present -> 400.
    chunked = b"%x\r\n%s\r\n0\r\n\r\n" % (len(payload), payload)
    te_resp = ctx.raw("POST", "/v1", headers=gw + auth + [
        ("Content-Type", "application/json"),
        ("Transfer-Encoding", "chunked"),
    ], body=chunked)
    expect_eq(te_resp.status, 400, "Transfer-Encoding status")

    # Malformed JSON, non-object JSON, missing op -> 400.
    for raw_body, label in ((b"{not-json", "malformed JSON"), (b"[1,2,3]", "JSON array"),
                            (b'{"not_op":1}', "missing op"), (b'{"op":123}', "non-string op")):
        resp = ctx.post(raw_body, ctx.admin_token)
        expect_eq(resp.status, 400, label + " status")
        expect_eq(resp.code, "invalid_request", label + " code")


@check("T06", "Request body size limits (0 B rejected, 128 KiB boundary)", needs=("admin",), spec="1.1 Framing")
def t06_body_limits(ctx):
    """Empty bodies and bodies > MAX_BODY (128 KiB) fail with 413 too_large; exact MAX_BODY valid JSON succeeds."""
    gw = [("X-Communicate-Bus-Gateway", ctx.gateway_secret)] if ctx.gateway_secret else []
    auth = [("Authorization", "Bearer " + ctx.admin_token)]

    empty = ctx.raw("POST", "/v1", headers=gw + auth + [
        ("Content-Type", "application/json"),
        ("Content-Length", "0"),
    ], body=b"")
    expect_eq(empty.status, 413, "empty body status")
    expect_eq(empty.code, "too_large", "empty body code")

    base = b'{"op":"snapshot"}'
    exact = base + b" " * (MAX_BODY - len(base))
    exact_resp = ctx.post(exact, ctx.admin_token)
    expect(exact_resp.ok, "exact MAX_BODY valid JSON must succeed: %s" % exact_resp.describe())

    over = base + b" " * (MAX_BODY + 1 - len(base))
    over_resp = ctx.post(over, ctx.admin_token)
    expect_eq(over_resp.status, 413, "MAX_BODY+1 status")
    expect_eq(over_resp.code, "too_large", "MAX_BODY+1 code")


@check("T07", "Cross-origin Origin header rejected (403); same-host Origin accepted", needs=("admin",), spec="1.1 Framing")
def t07_origin_check(ctx):
    """POST /v1 refuses cross-origin Origin headers with 403 forbidden and accepts matching Host Origin."""
    bad = ctx.post({"op": "snapshot"}, ctx.admin_token, headers={"Origin": "https://evil.example.invalid"})
    expect_eq(bad.status, 403, "cross-origin status")
    expect_eq(bad.code, "forbidden", "cross-origin code")

    bad_path = ctx.post({"op": "snapshot"}, ctx.admin_token,
                        headers={"Origin": "%s://%s:%d/sub" % (ctx.scheme, ctx.host, ctx.port)})
    expect_eq(bad_path.status, 403, "origin with path status")

    same_origin = "%s://%s:%d" % (ctx.scheme, ctx.host, ctx.port)
    good = ctx.post({"op": "snapshot"}, ctx.admin_token, headers={"Origin": same_origin})
    expect(good.ok, "same-host Origin %s must succeed: %s" % (same_origin, good.describe()))


@check("T08", "Security response headers set on /v1 responses", needs=("admin",), spec="1.1 Framing")
def t08_security_headers(ctx):
    """POST /v1 responses carry Cache-Control: no-store, X-Content-Type-Options: nosniff, Referrer-Policy, X-Frame-Options."""
    resp = ctx.call(ctx.admin_token, "snapshot")
    expect(resp.ok, "snapshot failed: %s" % resp.describe())
    expect_eq(resp.header("Cache-Control"), "no-store", "Cache-Control")
    expect_eq(resp.header("X-Content-Type-Options"), "nosniff", "X-Content-Type-Options")
    expect_eq(resp.header("Referrer-Policy"), "no-referrer", "Referrer-Policy")
    expect_eq(resp.header("X-Frame-Options"), "DENY", "X-Frame-Options")


# --------------------------------------------------------------------------- E: enrolment

@check("E01", "Personal invite enrolment and multi-bus grant accumulation", needs=("admin",), spec="4.1 redeem")
def e01_personal_redeem(ctx):
    """Anonymous redeem enrolls a device principal; authenticated redeem adds a second bus keeping principal and token."""
    user = ctx.pick_user(0)
    bus_b = ctx.bus()
    meta = {"hostname": "test-host.local", "platform": "Darwin"}
    dev = ctx.device("general", user=user, device="laptop-1", metadata=meta)
    expect(PRINCIPAL_ID.match(dev.principal), "principal must match p_<32hex>: %r" % dev.principal)
    expect_eq(dev.enrollment.get("device_id"), dev.principal, "device_id matches principal")
    expect_eq(dev.enrollment.get("user"), user, "user matches invite")
    expect_eq(dev.enrollment.get("device"), "laptop-1", "device display name")
    expect_eq(dev.enrollment.get("device_metadata"), meta, "device_metadata preserved")
    expect("general" in dev.buses, "general must be in enrolled buses: %s" % dev.buses)
    expect(isinstance(dev.enrollment.get("server_id"), str) and len(dev.enrollment["server_id"]) >= 8,
           "redeem must return server_id")

    added = ctx.grant(dev, bus_b)
    expect_eq(added.get("principal"), dev.principal, "authenticated redeem keeps principal")
    expect_eq(added.get("token"), dev.token, "authenticated redeem keeps token")
    expect("general" in added["buses"] and bus_b in added["buses"],
           "both buses must be granted: %s" % added["buses"])


@check("E02", "Personal invite single-use replay and invite_revoke", needs=("admin",), spec="4.5 invite")
def e02_invite_replay_and_revoke(ctx):
    """Reusing a redeemed invite fails 403; invite_revoke prevents redemption and fails 404 on repeat."""
    inv1 = ctx.invite("general")
    ctx.ok(None, "redeem", invite=inv1["invite"], device=ctx.unique("dev"))
    ctx.err(None, "redeem", "forbidden", invite=inv1["invite"], device=ctx.unique("dev"))
    ctx.err(ctx.admin_token, "invite_revoke", "not_found", invite=inv1["invite"])

    inv2 = ctx.invite("general")
    rev = ctx.admin("invite_revoke", invite=inv2["invite"])
    expect_eq(rev.get("revoked"), True, "invite_revoke revoked flag")
    ctx.err(None, "redeem", "forbidden", invite=inv2["invite"], device=ctx.unique("dev"))
    ctx.err(None, "redeem", "forbidden", invite="nonexistent-" + secrets.token_urlsafe(16), device="dev")


@check("E03", "Concurrent personal invite redemption grants exactly one caller", needs=("admin",), spec="4.1 redeem")
def e03_concurrent_redeem(ctx):
    """8 parallel anonymous redeems of one single-use invite must produce exactly 1 success and 7 403s."""
    inv = ctx.invite("general")
    results = parallel(8, lambda i: ctx.call(None, "redeem", invite=inv["invite"], device="race-%d" % i))
    oks = [r for r in results if isinstance(r, Resp) and r.ok]
    forbiddens = [r for r in results if isinstance(r, Resp) and r.status == 403 and r.code == "forbidden"]
    expect_eq(len(oks), 1, "exactly one concurrent redeem succeeds")
    expect_eq(len(forbiddens), 7, "all other concurrent redeems fail 403 forbidden")


@check("E04", "Device metadata updates and user-ownership immutability", needs=("admin",), spec="4.1 device")
def e04_device_metadata(ctx):
    """device updates name and metadata, rejects user/owner override, and cross-user redeem fails 403."""
    roster = ctx.configured_users()
    user_a = ctx.pick_user(0)
    dev = ctx.device("general", user=user_a, device="old-name")

    updated = ctx.ok(dev.token, "device", device="new-name",
                     device_metadata={"hostname": "box.local", "platform": "Linux",
                                      "tailscale_hostname": "box", "tailscale_dns_name": "box.ts.example"})
    expect_eq(updated.get("principal"), dev.principal, "principal unchanged")
    expect_eq(updated.get("user"), user_a, "user unchanged")
    expect_eq(updated.get("device"), "new-name", "device renamed")
    expect_eq(updated["device_metadata"]["hostname"], "box.local", "hostname updated")

    ctx.err(dev.token, "device", "forbidden", user="other")
    ctx.err(dev.token, "device", "forbidden", owner="other")
    ctx.err(dev.token, "device", "invalid_request", device_metadata={"evil_key": "1"})

    # Cross-user redeem with existing device token must fail 403.
    if not roster or len(roster) >= 2:
        user_b = ctx.pick_user(1) if roster else ctx.unique("u")
        if user_b != user_a:
            bus_b = ctx.bus()
            inv_b = ctx.invite(bus_b, user=user_b)
            ctx.err(dev.token, "redeem", "forbidden", invite=inv_b["invite"], device=dev.device)


@check("E05", "Event join codes: create, guest redeem, max_uses, revoke, remove", needs=("admin",), spec="4.6 Events")
def e05_event_codes(ctx):
    """Event join codes work only on private buses, enforce max_uses, allow idempotent retry, and block removed guests."""
    ctx.err(ctx.admin_token, "event_create", "forbidden", bus="general", ttl=3600, max_uses=5)

    pbus = ctx.bus()
    created = ctx.admin("event_create", bus=pbus, ttl=3600, max_uses=2)
    ev = created["event"]
    secret = created["invite"]
    expect(EVENT_ID.match(ev["id"]), "event id matches e_<32hex>: %r" % ev["id"])
    expect(secret.startswith("event1."), "event secret starts with event1.")
    expect_eq(ev["active"], True, "event initially active")

    # Bad bearer with event1. code MUST fail 403 forbidden (never fall back to anonymous guest).
    ctx.err("bad-token-" + "x" * 32, "redeem", "forbidden", invite=secret, device="stolen")

    # Guest 1 joins anonymously.
    g1 = ctx.ok(None, "redeem", invite=secret, device="guest-laptop-1")
    expect(g1["user"].startswith("guest-"), "anonymous event user starts with guest-: %r" % g1["user"])
    expect_eq(g1["buses"], [pbus], "guest scoped strictly to event bus")
    # Idempotent authenticated retry uses no extra slot.
    g1_retry = ctx.ok(g1["token"], "redeem", invite=secret, device="guest-laptop-1")
    expect_eq(g1_retry["principal"], g1["principal"], "event retry keeps principal")

    # Guest 2 fills max_uses=2; Guest 3 hits 429 limit.
    g2 = ctx.ok(None, "redeem", invite=secret, device="guest-laptop-2")
    ctx.err(None, "redeem", "limit", invite=secret, device="guest-laptop-3")

    # event_get shows both participants and uses == 2.
    got = ctx.admin("event_get", event=ev["id"])["event"]
    expect_eq(got["uses"], 2, "event uses count")
    expect_eq(len(got["participants"]), 2, "event participant count")

    # event_remove strips guest 1 from pbus and blocks re-redeem on same event.
    ctx.admin("event_remove", event=ev["id"], principal=g1["principal"])
    snap_g1 = ctx.ok(g1["token"], "snapshot")
    expect(_bus_entry(snap_g1, pbus) is None, "removed guest must no longer see private bus")
    ctx.err(g1["token"], "redeem", "forbidden", invite=secret, device="guest-laptop-1")

    # event_revoke closes future admission while existing guest 2 keeps access.
    ev2 = ctx.admin("event_create", bus=pbus, ttl=3600, max_uses=5)
    ctx.admin("event_revoke", event=ev2["event"]["id"])
    ctx.err(None, "redeem", "forbidden", invite=ev2["invite"], device="late-guest")
    snap_g2 = ctx.ok(g2["token"], "snapshot")
    expect(_bus_entry(snap_g2, pbus) is not None, "revoking event must not kick already-admitted guest")


@check("E06", "Concurrent event join redemptions respect max_uses", needs=("admin",), spec="4.6 Events")
def e06_concurrent_event_redeem(ctx):
    """6 parallel anonymous redeems against max_uses=2 produce exactly 2 successes and 4 429 limits."""
    pbus = ctx.bus()
    ev = ctx.admin("event_create", bus=pbus, ttl=3600, max_uses=2)
    results = parallel(6, lambda i: ctx.call(None, "redeem", invite=ev["invite"], device="ev-race-%d" % i))
    oks = [r for r in results if isinstance(r, Resp) and r.ok]
    limits = [r for r in results if isinstance(r, Resp) and r.status == 429 and r.code == "limit"]
    expect_eq(len(oks), 2, "exactly max_uses concurrent event joins succeed")
    expect_eq(len(limits), 4, "remaining concurrent event joins fail 429 limit")


@check("E07", "Device revocation invalidates token, removes agents, and cancels pending work", needs=("admin",), spec="4.1 revoke")
def e07_revoke_device(ctx):
    """Admin revoke immediately invalidates the device bearer (401), hides its agents, and cancels pending messages."""
    dev_a = ctx.device("general")
    dev_b = ctx.device("general")
    a = ctx.agent(dev_a, name=ctx.unique("rev-a"))
    b = ctx.agent(dev_b, name=ctx.unique("rev-b"))
    sent = ctx.send(b, a, "before revoke")

    # Non-admin device cannot revoke another device.
    ctx.err(dev_b.token, "revoke", "forbidden", principal=dev_a.principal)
    # Admin principal cannot be revoked.
    ctx.err(ctx.admin_token, "revoke", "not_found", principal="admin")

    res = ctx.admin("revoke", principal=dev_a.principal)
    expect_eq(res.get("revoked"), True, "revoke flag")
    ctx.err(dev_a.token, "snapshot", "unauthorized")

    snap = ctx.ok(dev_b.token, "snapshot")
    expect(_agent_entry(_bus_entry(snap, "general"), a.id) is None, "revoked agent must vanish from snapshot")
    rcpt = ctx.ok(dev_b.token, "receipt", id=sent["id"])
    expect_eq(rcpt["status"], "cancelled", "pending message to revoked device must be cancelled")


@check("E08", "Personal and event invites fail 403 once expires_at is reached", needs=("admin", "clock"), spec="3.3 Time")
def e08_invite_expiry(ctx):
    """Advancing the clock past invite TTL refuses both personal and event redemptions with 403 forbidden."""
    pbus = ctx.bus()
    pinv = ctx.invite("general", ttl=60)
    ev = ctx.admin("event_create", bus=pbus, ttl=60, max_uses=5)
    ctx.clock.advance(61)
    ctx.err(None, "redeem", "forbidden", invite=pinv["invite"], device="late-personal")
    ctx.err(None, "redeem", "forbidden", invite=ev["invite"], device="late-event")


# --------------------------------------------------------------------------- R: registration

@check("R01", "register ID stability, multi-bus membership, and identify", needs=("admin",), spec="4.2 register")
def r01_register_and_identify(ctx):
    """Same (principal, session_key) keeps its a_ id across buses; identify stays unpublished; ungranted bus fails 403."""
    pbus = ctx.bus()
    ungranted = ctx.bus()
    dev = ctx.device("general")
    ctx.grant(dev, pbus)

    skey = "claude:" + str(uuid.uuid4())
    a1 = ctx.agent(dev, name="multi-a", bus="general", kind="claude", session_key=skey, description="desc-1")
    a2 = ctx.agent(dev, name="multi-a", bus=pbus, kind="claude", session_key=skey, description="desc-2")
    expect_eq(a1.id, a2.id, "re-registering same session_key keeps agent id")
    expect_eq(sorted(a2.reg["buses"]), sorted(["general", pbus]), "agent belongs to both buses")
    expect_eq(a2.reg["epoch"], 0, "initial epoch is 0")

    # Ungranted bus fails 403; invalid kind/status fails 400.
    ctx.err(dev.token, "register", "forbidden", bus=ungranted, session_key=ctx.unique("s"), name="x")
    ctx.err(dev.token, "register", "invalid_request", bus="general", session_key=ctx.unique("s"), name="x", kind="other")
    ctx.err(dev.token, "register", "invalid_request", bus="general", session_key=ctx.unique("s"), name="x", status="bogus")

    # identify registers without publishing in snapshot.
    ident = ctx.ok(dev.token, "identify", session_key=ctx.unique("ident"), name="hidden-sender", kind="claude")
    expect(AGENT_ID.match(ident["id"]), "identify returns a_<32hex>")
    expect_eq(ident["bus"], None, "identify bus is null")
    expect_eq(ident["buses"], [], "identify has no bus memberships")
    snap = ctx.ok(dev.token, "snapshot")
    expect(_agent_entry(_bus_entry(snap, "general"), ident["id"]) is None, "identified agent must not appear in snapshot")


@check("R02", "snapshot visibility, members admin-only, device_metadata privacy, graph scoping", needs=("admin",), spec="4.3 snapshot")
def r02_snapshot_and_privacy(ctx):
    """Devices see only granted buses; device_metadata is private to self/admin; unpublished senders stay off graph."""
    pbus = ctx.bus()
    dev_a = ctx.device("general", metadata={"hostname": "secret-a.local", "platform": "Darwin"})
    dev_b = ctx.device("general", metadata={"hostname": "secret-b.local", "platform": "Linux"})
    ctx.grant(dev_a, pbus)

    a_pub = ctx.agent(dev_a, name=ctx.unique("pub-a"), bus="general")
    ctx.agent(dev_a, name=ctx.unique("priv-a"), bus=pbus)
    b_pub = ctx.agent(dev_b, name=ctx.unique("pub-b"), bus="general")
    b_hidden = ctx.ok(dev_b.token, "identify", session_key=ctx.unique("hid"), name="hid-b", kind="claude")

    # Send both a published->published message and an unpublished->published message.
    ctx.send(a_pub, b_pub, "visible edge")
    ctx.ok(dev_b.token, "send", sender=b_hidden["id"], target=a_pub.id, bus="general", message="hidden initiator")

    # Device B cannot see private bus or Device A's device_metadata, and cannot call members.
    snap_b = ctx.ok(dev_b.token, "snapshot")
    expect(_bus_entry(snap_b, pbus) is None, "dev_b must not see ungranted private bus")
    gen_b = _bus_entry(snap_b, "general")
    expect(gen_b is not None, "dev_b must see general")
    a_seen_by_b = _agent_entry(gen_b, a_pub.id)
    b_seen_by_b = _agent_entry(gen_b, b_pub.id)
    expect(a_seen_by_b is not None and b_seen_by_b is not None, "both published agents visible on general")
    if dev_a.user != dev_b.user:
        expect("device_metadata" not in a_seen_by_b, "dev_b must not see dev_a's device_metadata")
    expect("device_metadata" in b_seen_by_b, "dev_b must see its own device_metadata")
    expect_eq(a_seen_by_b["buses"], ["general"], "dev_b must not see dev_a's ungranted private bus in buses list")

    # Graph contains published->published edge, NEVER unpublished->published edge.
    expect_eq(gen_b["graph"]["basis"], "retained_bus_messages", "graph basis")
    expect_eq(gen_b["graph"]["retention_seconds"], RECEIPT_RETENTION, "graph retention_seconds")
    expect(_find_edge(gen_b, a_pub.id, b_pub.id) is not None, "published edge must appear in graph")
    expect(_find_edge(gen_b, b_hidden["id"], a_pub.id) is None, "unpublished initiator must not leak into graph")

    # members is admin-only.
    ctx.err(dev_b.token, "members", "forbidden")
    adm = ctx.admin("members")
    expect(isinstance(adm.get("principals"), list), "admin members returns principals list")
    a_seen_by_adm = _agent_entry(_bus_entry(adm, "general"), a_pub.id)
    expect("device_metadata" in a_seen_by_adm, "admin sees device_metadata")


@check("R03", "heartbeat ownership, status updates, and retired non-revival", needs=("admin",), spec="4.2 heartbeat")
def r03_heartbeat(ctx):
    """heartbeat updates status for owned agents, refuses unowned agents (404), and never revives a retired agent."""
    dev_a = ctx.device("general")
    dev_b = ctx.device("general")
    a = ctx.agent(dev_a, name=ctx.unique("hb-a"), status="live")
    b = ctx.agent(dev_b, name=ctx.unique("hb-b"), status="live")

    hb = ctx.ok(dev_a.token, "heartbeat", agents=[{"id": a.id, "status": "queueable"}])
    expect_eq(hb["updated"], 1, "heartbeat updated count")
    expect_type(hb["ts"], (int, float), "heartbeat ts")
    snap = ctx.ok(dev_a.token, "snapshot")
    expect_eq(_agent_entry(_bus_entry(snap, "general"), a.id)["status"], "queueable", "status updated to queueable")

    # Heartbeating another device's agent or invalid status fails.
    ctx.err(dev_a.token, "heartbeat", "not_found", agents=[{"id": b.id, "status": "live"}])
    ctx.err(dev_a.token, "heartbeat", "invalid_request", agents=[{"id": a.id, "status": "sleeping"}])

    # Retiring a and sending heartbeat must NOT revive it onto general.
    ctx.ok(dev_a.token, "retire", agent=a.id)
    ctx.ok(dev_a.token, "heartbeat", agents=[{"id": a.id, "status": "live"}])
    ctx.err(dev_a.token, "send", "conflict", sender=a.id, target=b.id, bus="general", message="still retired")


@check("R04", "leave removes single-bus membership and cancels that bus's work only", needs=("admin",), spec="4.2 leave")
def r04_leave(ctx):
    """leave drops only the named bus membership and cancels pending messages on that bus, keeping other buses intact."""
    pbus = ctx.bus()
    dev_a = ctx.device("general")
    dev_b = ctx.device("general")
    ctx.grant(dev_a, pbus)
    ctx.grant(dev_b, pbus)

    skey = ctx.unique("leave-s")
    a = ctx.agent(dev_a, name=ctx.unique("lv-a"), bus="general", session_key=skey)
    ctx.agent(dev_a, name=a.name, bus=pbus, session_key=skey)
    b_gen = ctx.agent(dev_b, name=ctx.unique("lv-bg"), bus="general")
    b_priv = ctx.agent(dev_b, name=ctx.unique("lv-bp"), bus=pbus)

    m_gen = ctx.send(b_gen, a, "general msg", bus="general")
    m_priv = ctx.send(b_priv, a, "private msg", bus=pbus)

    # Non-owner cannot call leave.
    ctx.err(dev_b.token, "leave", "not_found", agent=a.id, bus=pbus)

    left = ctx.ok(dev_a.token, "leave", agent=a.id, bus=pbus)
    expect_eq(left.get("left"), True, "leave flag")
    expect_eq(ctx.ok(dev_b.token, "receipt", id=m_priv["id"])["status"], "cancelled", "left-bus msg cancelled")
    expect_eq(ctx.ok(dev_b.token, "receipt", id=m_gen["id"])["status"], "accepted", "other-bus msg still accepted")

    snap = ctx.ok(dev_a.token, "snapshot")
    expect(_agent_entry(_bus_entry(snap, pbus), a.id) is None, "agent removed from left bus")
    expect(_agent_entry(_bus_entry(snap, "general"), a.id) is not None, "agent kept on other bus")


@check("R05", "retire is owner-only, advances epoch, and reactivation preserves agent ID", needs=("admin",), spec="4.2 retire")
def r05_retire_and_reactivate(ctx):
    """retire is owner-only, advances epoch 0->1, idempotently stays 1, blocks send (409), and reactivates at epoch 2."""
    dev_a = ctx.device("general")
    dev_b = ctx.device("general")
    skey = ctx.unique("retire-s")
    a = ctx.agent(dev_a, name=ctx.unique("ret-a"), bus="general", session_key=skey)
    b = ctx.agent(dev_b, name=ctx.unique("ret-b"), bus="general")
    pending = ctx.send(b, a, "queued before retire")

    # Even admin cannot retire another principal's agent via retire.
    ctx.err(ctx.admin_token, "retire", "not_found", agent=a.id)

    r1 = ctx.ok(dev_a.token, "retire", agent=a.id)
    expect_eq(r1["retired"], True, "retired flag")
    expect_eq(r1["epoch"], 1, "first retire epoch == 1")
    r2 = ctx.ok(dev_a.token, "retire", agent=a.id)
    expect_eq(r2["epoch"], 1, "repeat retire is idempotent at epoch 1")

    expect_eq(ctx.ok(dev_b.token, "receipt", id=pending["id"])["status"], "cancelled", "pending msg cancelled on retire")
    ctx.err(dev_a.token, "send", "conflict", sender=a.id, target=b.id, bus="general", message="cannot send retired")

    # Reactivating same session_key keeps exact a_ ID and advances epoch to 2.
    re_reg = ctx.agent(dev_a, name=a.name, bus="general", session_key=skey)
    expect_eq(re_reg.id, a.id, "reactivated agent keeps exact ID")
    expect_eq(re_reg.reg["epoch"], 2, "reactivated agent epoch == 2")


@check("R06", "Liveness expires strictly after LIVE_TTL (45 s) and recovers on heartbeat", needs=("admin", "clock"), spec="3.3 Time")
def r06_liveness_ttl(ctx):
    """An agent stays live through 44 s, flips to offline past 45 s, and returns to live after heartbeat."""
    dev = ctx.device("general")
    a = ctx.agent(dev, name=ctx.unique("live-a"), bus="general", status="live")

    ctx.clock.advance(LIVE_TTL - 1)
    snap1 = ctx.ok(dev.token, "snapshot")
    expect_eq(_agent_entry(_bus_entry(snap1, "general"), a.id)["status"], "live", "live at 44 s")

    ctx.clock.advance(2)  # total 46 s > 45 s
    snap2 = ctx.ok(dev.token, "snapshot")
    expect_eq(_agent_entry(_bus_entry(snap2, "general"), a.id)["status"], "offline", "offline at 46 s")

    ctx.ok(dev.token, "heartbeat", agents=[{"id": a.id, "status": "live"}])
    snap3 = ctx.ok(dev.token, "snapshot")
    expect_eq(_agent_entry(_bus_entry(snap3, "general"), a.id)["status"], "live", "recovered after heartbeat")


# --------------------------------------------------------------------------- M: messaging

@check("M01", "Send, poll, ack, and receipt lifecycle and envelope schema", needs=("admin",), spec="4.4 Messaging")
def m01_send_poll_ack_receipt(ctx):
    """End-to-end delivery verifies send receipt, poll envelope, ack transition, and sender/target-only receipt privacy."""
    dev_s = ctx.device("general")
    dev_t = ctx.device("general")
    dev_other = ctx.device("general")
    sender = ctx.agent(dev_s, name=ctx.unique("s"))
    target = ctx.agent(dev_t, name=ctx.unique("t"))

    sent = ctx.send(sender, target, "hello bus world")
    expect(MESSAGE_ID.match(sent["id"]), "message id matches m_<32hex>")
    expect(CONVERSATION_ID.match(sent["conversation_id"]), "conversation_id matches c_<32hex>")
    expect_eq(sent["status"], "accepted", "initial send status")
    expect_eq(sent["target"], target.id, "send target")
    expect_eq(sent["correlation_version"], 1, "correlation_version")
    expect_eq(sent["in_reply_to"], None, "initial send in_reply_to is null")
    expect(sent["expires_at"] > ctx.now(), "expires_at in future")

    # Sender and target see accepted receipt; third party gets 404.
    expect_eq(ctx.ok(dev_s.token, "receipt", id=sent["id"])["status"], "accepted", "sender receipt accepted")
    expect_eq(ctx.ok(dev_t.token, "receipt", id=sent["id"])["status"], "accepted", "target receipt accepted")
    ctx.err(dev_other.token, "receipt", "not_found", id=sent["id"])

    polled = ctx.ok(dev_t.token, "poll", agent=target.id)
    expect_eq(polled["lease_seconds"], LEASE_TTL, "lease_seconds == 60")
    expect_eq(len(polled["messages"]), 1, "poll returns 1 message")
    env = polled["messages"][0]
    expect_keys(env, ("id", "sender", "target", "bus", "message", "created_at", "expires_at",
                      "lease", "reply_to", "conversation_expires_at", "correlation_version",
                      "conversation_id", "in_reply_to"), "poll envelope")
    expect_keys(env["sender"], ("id", "name", "kind", "device", "user", "device_id"), "envelope sender")
    expect_eq(env["id"], sent["id"], "envelope id")
    expect_eq(env["reply_to"], sent["id"], "envelope reply_to")
    expect_eq(env["message"], "hello bus world", "envelope message")
    expect_eq(env["conversation_id"], sent["conversation_id"], "envelope conversation_id")

    expect_eq(ctx.ok(dev_s.token, "receipt", id=sent["id"])["status"], "leased", "receipt leased after poll")
    acked = ctx.ack(target, env, status="delivered", detail="ok-delivered")
    expect_eq(acked["status"], "delivered", "ack status")

    rcpt = ctx.ok(dev_s.token, "receipt", id=sent["id"])
    expect_eq(rcpt["status"], "delivered", "receipt delivered")
    expect_eq(rcpt["detail"], "ok-delivered", "receipt detail")
    expect("message" not in rcpt, "receipt must never return message body")


@check("M02", "Bus isolation, name ambiguity, forbidden correlation fields, message bounds", needs=("admin",), spec="4.4 send")
def m02_isolation_ambiguity_bounds(ctx):
    """Cross-bus sends fail 404; duplicate names fail 409 ambiguous; forbidden fields and bad bodies fail 400; 32 KiB works."""
    pbus = ctx.bus()
    dev_a = ctx.device("general")
    dev_b = ctx.device("general")
    ctx.grant(dev_a, pbus)

    a_gen = ctx.agent(dev_a, name=ctx.unique("a-gen"), bus="general")
    a_priv = ctx.agent(dev_a, name=ctx.unique("a-priv"), bus=pbus)
    b_gen = ctx.agent(dev_b, name=ctx.unique("b-gen"), bus="general")
    b_ident = ctx.ok(dev_b.token, "identify", session_key=ctx.unique("id-only"), name="id-only")

    # Cross-bus send without grant/membership -> 404.
    ctx.err(dev_b.token, "send", "not_found", sender=b_gen.id, target=a_priv.id, bus=pbus, message="nope")
    # Unpublished identified sender CAN send on general, CANNOT send on private bus.
    m_id = ctx.ok(dev_b.token, "send", sender=b_ident["id"], target=a_gen.id, bus="general", message="from ident")
    expect(MESSAGE_ID.match(m_id["id"]), "identified sender succeeds on general")
    a_ident = ctx.ok(dev_a.token, "identify", session_key=ctx.unique("a-id"), name="a-id")
    ctx.err(dev_a.token, "send", "not_found", sender=a_ident["id"], target=a_priv.id, bus=pbus, message="unpub priv")

    # Duplicate display name on same bus -> 409 ambiguous by name, succeeds by exact ID.
    dup_name = ctx.unique("twin")
    t1 = ctx.agent(dev_b, name=dup_name, bus="general")
    ctx.agent(dev_b, name=dup_name, bus="general")
    ctx.err(dev_a.token, "send", "ambiguous", sender=a_gen.id, target=dup_name, bus="general", message="which?")
    ctx.send(a_gen, t1.id, "exact id works", bus="general")

    # Forbidden correlation fields -> 400.
    for field, val in (("conversation_id", "c_" + "0" * 32), ("in_reply_to", "m_" + "0" * 32), ("correlation_version", 1)):
        ctx.err(dev_a.token, "send", "invalid_request", sender=a_gen.id, target=b_gen.id, bus="general",
                message="forged", **{field: val})

    # Message content bounds: empty, whitespace, NUL, >32 KiB fail 400; exact 32 KiB UTF-8 succeeds.
    for bad in ("", "   \n\t ", "has\x00nul", "a" * (MAX_MESSAGE + 1)):
        ctx.err(dev_a.token, "send", "invalid_request", sender=a_gen.id, target=b_gen.id, bus="general", message=bad)
    exact_32k = "x" * MAX_MESSAGE
    sent_max = ctx.send(a_gen, b_gen, exact_32k, bus="general")
    expect(MESSAGE_ID.match(sent_max["id"]), "exact 32 KiB message succeeds")


@check("M03", "FIFO per-target leasing and head-of-line blocking", needs=("admin",), spec="4.4 poll_device")
def m03_fifo_head_of_line(ctx):
    """At most one message per target is leased at a time in strict FIFO order; multiple targets batch in one poll."""
    dev_s = ctx.device("general")
    dev_t = ctx.device("general")
    s = ctx.agent(dev_s, name=ctx.unique("fifo-s"))
    t1 = ctx.agent(dev_t, name=ctx.unique("fifo-t1"))
    t2 = ctx.agent(dev_t, name=ctx.unique("fifo-t2"))

    m1 = ctx.send(s, t1, "first")
    m2 = ctx.send(s, t1, "second")
    m3 = ctx.send(s, t1, "third")
    m_other = ctx.send(s, t2, "other-target")

    # First poll_device across [t1, t2] leases m1 for t1 and m_other for t2 (never m2!).
    batch1 = ctx.poll(dev_t, [t1, t2])
    got_ids = {m["target"]: m["id"] for m in batch1}
    expect_eq(len(batch1), 2, "one message per target in batch")
    expect_eq(got_ids.get(t1.id), m1["id"], "t1 receives head-of-line m1")
    expect_eq(got_ids.get(t2.id), m_other["id"], "t2 receives m_other")

    # Second poll while m1 is still leased MUST NOT leak m2 out of order.
    expect_eq(ctx.poll(dev_t, [t1, t2]), [], "head-of-line blocks m2 while m1 leased")

    # Ack m1 -> m2 becomes next; ack m2 -> m3 becomes next.
    msg1 = next(m for m in batch1 if m["id"] == m1["id"])
    ctx.ack(t1, msg1, status="delivered")
    batch2 = ctx.poll(dev_t, [t1])
    expect_eq([m["id"] for m in batch2], [m2["id"]], "m2 delivered after m1 ack")
    ctx.ack(t1, batch2[0], status="queued")
    batch3 = ctx.poll(dev_t, [t1])
    expect_eq([m["id"] for m in batch3], [m3["id"]], "m3 delivered after m2 ack")
    ctx.ack(t1, batch3[0], status="failed", detail="simulated failure")


@check("M04", "ack state matrix and atomic poll_device ownership validation", needs=("admin",), spec="4.4 ack")
def m04_ack_matrix(ctx):
    """ack accepts delivered/queued/failed, is idempotent on same status, rejects changed status (409) and wrong lease (404)."""
    dev_s = ctx.device("general")
    dev_t = ctx.device("general")
    s = ctx.agent(dev_s, name=ctx.unique("ack-s"))
    t = ctx.agent(dev_t, name=ctx.unique("ack-t"))
    sent = ctx.send(s, t, "ack-test")

    # poll_device with an unowned agent in list fails 404 WITHOUT leasing t's message.
    ctx.err(dev_t.token, "poll_device", "not_found", agents=[t.id, s.id])
    expect_eq(ctx.ok(dev_s.token, "receipt", id=sent["id"])["status"], "accepted",
              "failed poll_device must not partially lease")

    msgs = ctx.poll(dev_t, [t])
    expect_eq(len(msgs), 1, "message leased")
    msg = msgs[0]

    # Wrong lease -> 404; wrong agent -> 404; invalid status -> 400.
    ctx.err(dev_t.token, "ack", "not_found", agent=t.id, id=msg["id"], lease="wrong-lease", status="delivered")
    ctx.err(dev_s.token, "ack", "not_found", agent=t.id, id=msg["id"], lease=msg["lease"], status="delivered")
    ctx.err(dev_t.token, "ack", "invalid_request", agent=t.id, id=msg["id"], lease=msg["lease"], status="accepted")

    # delivered succeeds; repeating delivered is idempotent; switching to failed is 409 conflict.
    ctx.ack(t, msg, status="delivered")
    ctx.ack(t, msg, status="delivered")
    ctx.err(dev_t.token, "ack", "conflict", agent=t.id, id=msg["id"], lease=msg["lease"], status="failed")


@check("M05", "reply rules, correlation invariants, and request_id idempotency", needs=("admin",), spec="4.4 reply")
def m05_reply_and_idempotency(ctx):
    """reply requires a polled message, binds conversation/in_reply_to, forbids overrides, and deduplicates by request_id."""
    dev_a = ctx.device("general")
    dev_b = ctx.device("general")
    dev_c = ctx.device("general")
    a = ctx.agent(dev_a, name=ctx.unique("rep-a"))
    b = ctx.agent(dev_b, name=ctx.unique("rep-b"))
    c = ctx.agent(dev_c, name=ctx.unique("rep-c"))

    m1 = ctx.send(a, b, "ping")
    # Cannot reply before target has polled (status == accepted).
    ctx.err(dev_b.token, "reply", "not_found", sender=b.id, id=m1["id"], message="too early")

    # Poll m1 so it is leased; third party cannot reply.
    polled = ctx.poll(dev_b, [b])
    expect_eq(len(polled), 1, "b polled m1")
    ctx.err(dev_c.token, "reply", "not_found", sender=c.id, id=m1["id"], message="hijack")

    # Forbidden override fields fail 400.
    for field, val in (("target", c.id), ("bus", "general"), ("conversation", m1["conversation_id"]),
                       ("chat", "hc_" + "0" * 32), ("identity", "alice"),
                       ("conversation_id", m1["conversation_id"]), ("in_reply_to", m1["id"]),
                       ("correlation_version", 1)):
        ctx.err(dev_b.token, "reply", "invalid_request", sender=b.id, id=m1["id"], message="bad", **{field: val})

    # Reply with request_id succeeds, correlates back to a, and replays idempotently.
    req_id = "reply-" + str(uuid.uuid4())
    r1 = ctx.ok(dev_b.token, "reply", sender=b.id, id=m1["id"], message="pong-1", request_id=req_id)
    expect_eq(r1["target"], a.id, "reply targets original sender")
    expect_eq(r1["conversation_id"], m1["conversation_id"], "reply preserves conversation_id")
    expect_eq(r1["in_reply_to"], m1["id"], "reply sets in_reply_to")
    expect_eq(r1["correlation_version"], 1, "reply correlation_version")

    # Exact replay returns identical message ID without enqueuing a duplicate.
    r1_dup = ctx.ok(dev_b.token, "reply", sender=b.id, id=m1["id"], message="pong-1", request_id=req_id)
    expect_eq(r1_dup["id"], r1["id"], "reply request_id replay returns same message id")
    # Reusing same request_id with different body fails 409 conflict.
    ctx.err(dev_b.token, "reply", "conflict", sender=b.id, id=m1["id"], message="pong-DIFF", request_id=req_id)

    # Verify exactly one reply was enqueued for a.
    a_msgs = ctx.poll(dev_a, [a])
    expect_eq([m["id"] for m in a_msgs], [r1["id"]], "a receives exactly one reply")
    expect_eq(a_msgs[0]["in_reply_to"], m1["id"], "polled reply carries in_reply_to")
    ctx.ack(a, a_msgs[0], status="delivered")
    ctx.ack(b, polled[0], status="delivered")
    expect_eq(ctx.poll(dev_a, [a]), [], "no duplicate reply queued")

    # Stored reply_requests replay still returns cached receipt even after sender retires.
    ctx.ok(dev_b.token, "retire", agent=b.id)
    r1_after_retire = ctx.ok(dev_b.token, "reply", sender=b.id, id=m1["id"], message="pong-1", request_id=req_id)
    expect_eq(r1_after_retire["id"], r1["id"], "cached reply replay survives sender retirement")


@check("M06", "Concurrent pollers never double-lease any message", needs=("admin",), spec="4.4 poll_device")
def m06_no_double_lease(ctx):
    """8 concurrent poll_device calls racing for the same pending messages must lease each message at most once."""
    dev_s = ctx.device("general")
    dev_t = ctx.device("general")
    s = ctx.agent(dev_s, name=ctx.unique("conc-s"))
    targets = [ctx.agent(dev_t, name=ctx.unique("conc-t")) for _ in range(4)]
    expected_ids = {ctx.send(s, t, "payload-%d" % i)["id"] for i, t in enumerate(targets)}

    results = parallel(8, lambda _: ctx.call(dev_t.token, "poll_device", agents=[t.id for t in targets]))
    leased_ids = []
    for r in results:
        expect(isinstance(r, Resp) and r.ok, "concurrent poll_device failed: %r" % (r,))
        leased_ids.extend(m["id"] for m in r.json["messages"])
    expect_eq(len(leased_ids), len(set(leased_ids)), "duplicate lease detected across concurrent pollers")
    expect_eq(set(leased_ids), expected_ids, "every queued message leased exactly once")


@check("M07", "Lease expires at LEASE_TTL (60 s) and redelivers with a fresh lease token", needs=("admin", "clock"), spec="3.3 Time")
def m07_lease_expiry_redelivery(ctx):
    """An unacked lease holds for 59 s, expires past 60 s (409 on old ack), and redelivers with a new lease token."""
    dev_s = ctx.device("general")
    dev_t = ctx.device("general")
    s = ctx.agent(dev_s, name=ctx.unique("lse-s"))
    t = ctx.agent(dev_t, name=ctx.unique("lse-t"))
    m = ctx.send(s, t, "lease-test")

    first = ctx.poll(dev_t, [t])
    expect_eq(len(first), 1, "initial lease")
    lease1 = first[0]["lease"]

    ctx.clock.advance(LEASE_TTL - 1)
    expect_eq(ctx.poll(dev_t, [t]), [], "still leased at 59 s")

    ctx.clock.advance(2)  # 61 s > 60 s
    # Old lease can no longer ack (409 conflict).
    ctx.err(dev_t.token, "ack", "conflict", agent=t.id, id=m["id"], lease=lease1, status="delivered")

    # Next poll redelivers with a fresh lease token.
    second = ctx.poll(dev_t, [t])
    expect_eq(len(second), 1, "redelivered after lease expiry")
    expect_eq(second[0]["id"], m["id"], "same message redelivered")
    lease2 = second[0]["lease"]
    expect(lease2 != lease1, "redelivery must issue a new lease token")

    # Stale lease1 now mismatches stored lease (404), lease2 succeeds.
    ctx.err(dev_t.token, "ack", "not_found", agent=t.id, id=m["id"], lease=lease1, status="delivered")
    ctx.ack(t, second[0], status="delivered")


@check("M08", "Messages and conversations expire at MESSAGE_TTL (24 h)", needs=("admin", "clock"), spec="3.3 Time")
def m08_message_ttl(ctx):
    """After 86400 s, unpolled messages transition to expired and delivered conversations refuse new replies."""
    dev_s = ctx.device("general")
    dev_t = ctx.device("general")
    s = ctx.agent(dev_s, name=ctx.unique("ttl-s"))
    t = ctx.agent(dev_t, name=ctx.unique("ttl-t"))

    m_unpolled = ctx.send(s, t, "will-expire")
    m_delivered = ctx.send(s, t, "delivered-then-conv-expires")
    # Poll m_unpolled first (FIFO), let's deliver m_unpolled and leave m_delivered unpolled!
    polled = ctx.poll(dev_t, [t])
    expect_eq(polled[0]["id"], m_unpolled["id"], "first msg polled")
    ctx.ack(t, polled[0], status="delivered")

    ctx.clock.advance(MESSAGE_TTL + 1)

    # Unpolled second message is now expired and cannot be polled.
    expect_eq(ctx.poll(dev_t, [t]), [], "expired message is not polled")
    expect_eq(ctx.ok(dev_s.token, "receipt", id=m_delivered["id"])["status"], "expired",
              "unpolled message status is expired after 24 h")
    # Delivered first message's 24 h conversation expired -> reply fails 404.
    ctx.err(dev_t.token, "reply", "not_found", sender=t.id, id=m_unpolled["id"], message="late reply")


@check("M09", "Terminal receipts and graph edges retained for 7 days (RECEIPT_RETENTION)", needs=("admin", "clock"), spec="3.3 Time")
def m09_receipt_retention(ctx):
    """Delivered receipt and graph edge survive almost 7 days, and drop from the 7-day graph past RECEIPT_RETENTION."""
    dev_s = ctx.device("general")
    dev_t = ctx.device("general")
    s = ctx.agent(dev_s, name=ctx.unique("ret7-s"))
    t = ctx.agent(dev_t, name=ctx.unique("ret7-t"))
    sent = ctx.send(s, t, "seven-day-receipt")
    polled = ctx.poll(dev_t, [t])
    ctx.ack(t, polled[0], status="delivered")

    # Within 7 days: receipt and graph edge MUST both be present.
    ctx.clock.advance(RECEIPT_RETENTION - 300)
    ctx.ok(dev_s.token, "heartbeat", agents=[{"id": s.id, "status": "live"}])
    ctx.ok(dev_t.token, "heartbeat", agents=[{"id": t.id, "status": "live"}])
    expect_eq(ctx.ok(dev_s.token, "receipt", id=sent["id"])["status"], "delivered", "receipt retained inside 7 d")
    snap_in = ctx.ok(dev_s.token, "snapshot")
    expect(_find_edge(_bus_entry(snap_in, "general"), s.id, t.id) is not None, "graph edge retained inside 7 d")

    # Past 7 days (+ 30 min past any bucket boundary): edge MUST leave the 7-day graph.
    ctx.clock.advance(2100)
    ctx.ok(dev_s.token, "heartbeat", agents=[{"id": s.id, "status": "live"}])
    ctx.ok(dev_t.token, "heartbeat", agents=[{"id": t.id, "status": "live"}])
    snap_out = ctx.ok(dev_s.token, "snapshot")
    expect(_find_edge(_bus_entry(snap_out, "general"), s.id, t.id) is None,
           "graph edge must age out past 7-day retention")
    # Eager brokers return 404; async-sweeper brokers may still return 200 until next sweep.
    rcpt_after = ctx.call(dev_s.token, "receipt", id=sent["id"])
    expect(rcpt_after.status in (200, 404), "post-7d receipt must be 404 or 200: %s" % rcpt_after.describe())


# --------------------------------------------------------------------------- S: service fences

@check("S01", "service_fence_status and pre-fence registration guards", needs=("admin",), spec="4.7 Service fences")
def s01_fence_status_and_guards(ctx):
    """service_fence_status works only for owned kind=service service:<uuid>; fenced register params fail 409 before enable."""
    dev = ctx.device("general")
    dev_other = ctx.device("general")
    claude_a = ctx.agent(dev, name=ctx.unique("not-svc"), kind="claude")
    bad_svc = ctx.agent(dev, name=ctx.unique("bad-skey"), kind="service", session_key="service:not-a-uuid")
    svc_uuid = str(uuid.uuid4())
    svc = ctx.agent(dev, name=ctx.unique("svc"), kind="service", session_key="service:" + svc_uuid, status="queueable")

    ctx.err(dev.token, "service_fence_status", "not_found", agent=claude_a.id)
    ctx.err(dev.token, "service_fence_status", "not_found", agent=bad_svc.id)
    ctx.err(dev_other.token, "service_fence_status", "not_found", agent=svc.id)

    st = ctx.ok(dev.token, "service_fence_status", agent=svc.id)
    expect_eq(st["protocol"], SERVICE_FENCE_PROTOCOL, "fence protocol")
    expect_eq(st["enabled"], False, "fence initially disabled")
    expect_eq(st["service_id"], svc_uuid, "service_id")
    expect_eq(st["epoch"], 0, "initial epoch")
    expect_eq(st["retired"], False, "initially unretired")
    expect_eq(st["principal"], dev.principal, "principal")

    # Passing fenced register fields before fence exists fails 409 conflict.
    ctx.err(dev.token, "register", "conflict", bus="general", session_key=svc.session_key,
            name=svc.name, kind="service", status="queueable",
            agent=svc.id, expected_epoch=0, service_config_hash=_sha256("cfg1"), request_id="r1")


@check("S02", "service_fence_retire, exact non-ASCII payload_hash CAS, and reactivation", needs=("admin",), spec="4.7 Service fences")
def s02_fence_retire_payload_hash(ctx):
    """service_fence_retire computes exact Python ensure_ascii=True SHA-256 payload_hash and advances epochs cleanly."""
    dev = ctx.device("general")
    svc_uuid = str(uuid.uuid4())
    svc = ctx.agent(dev, name=ctx.unique("fsvc"), kind="service", session_key="service:" + svc_uuid, status="queueable")

    # Mismatched service_id or wrong expected_epoch fails 409 conflict.
    ctx.err(dev.token, "service_fence_retire", "conflict", agent=svc.id, service_id=str(uuid.uuid4()),
            expected_epoch=0, request_id="bad-sid-" + ctx.run_id)
    ctx.err(dev.token, "service_fence_retire", "conflict", agent=svc.id, service_id=svc_uuid,
            expected_epoch=5, request_id="bad-epoch-" + ctx.run_id)

    # Non-ASCII request_id pins exact Python json.dumps(..., ensure_ascii=True) hashing!
    retire_req = {
        "op": "service_fence_retire",
        "agent": svc.id,
        "service_id": svc_uuid,
        "expected_epoch": 0,
        "request_id": "retire-café-日本語-🚀-" + ctx.run_id,
    }
    expected_hash = python_payload_hash(retire_req)
    r_resp = ctx.post(retire_req, dev.token)
    expect(r_resp.ok, "service_fence_retire failed: %s" % r_resp.describe())
    r = r_resp.json
    expect_eq(r["protocol"], SERVICE_FENCE_PROTOCOL, "retire protocol")
    expect_eq(r["previous_epoch"], 0, "previous_epoch")
    expect_eq(r["epoch"], 1, "epoch == 1")
    expect_eq(r["retired_epoch"], 1, "retired_epoch == 1")
    expect_eq(r["retired"], True, "retired == True")
    expect_eq(r["payload_hash"], expected_hash, "non-ASCII payload_hash must match Python canonical ensure_ascii=True")
    expect(not r.get("historical_replay"), "initial retire is not historical_replay")

    # Plain retire on fenced service fails 409 conflict.
    ctx.err(dev.token, "retire", "conflict", agent=svc.id)

    # Exact replay at current epoch returns cached result without historical_replay.
    replay1 = ctx.post(retire_req, dev.token)
    expect(replay1.ok, "exact retire replay failed: %s" % replay1.describe())
    expect_eq(replay1.json["payload_hash"], expected_hash, "replayed payload_hash matches")
    expect(not replay1.json.get("historical_replay"), "current-epoch replay must not set historical_replay")

    # Same request_id with altered payload fails 409 conflict.
    bad_replay = dict(retire_req, expected_epoch=1)
    bad_resp = ctx.post(bad_replay, dev.token)
    expect_eq(bad_resp.status, 409, "payload mismatch status")
    expect_eq(bad_resp.code, "conflict", "payload mismatch code")

    # Reactivate via fenced register -> epoch 2.
    cfg1 = _sha256("config-v1")
    cfg2 = _sha256("config-v2")
    reg_req = {
        "op": "register", "bus": "general", "session_key": svc.session_key, "name": svc.name,
        "kind": "service", "status": "queueable", "agent": svc.id, "expected_epoch": 1,
        "service_config_hash": cfg1, "request_id": "reactivate-café-" + ctx.run_id,
    }
    act = ctx.post(reg_req, dev.token)
    expect(act.ok, "fenced reactivation failed: %s" % act.describe())
    expect_eq(act.json["id"], svc.id, "reactivated id preserved")
    expect_eq(act.json["epoch"], 2, "reactivated epoch == 2")
    expect_eq(act.json["fence_protocol"], SERVICE_FENCE_PROTOCOL, "fence_protocol set")
    expect_eq(act.json["service_config_hash"], cfg1, "service_config_hash echoed")

    # Changing config hash while active without retiring fails 409 conflict.
    ctx.err(dev.token, "register", "conflict", bus="general", session_key=svc.session_key, name=svc.name,
            kind="service", status="queueable", agent=svc.id, expected_epoch=2,
            service_config_hash=cfg2, request_id="change-cfg-" + ctx.run_id)

    # Replaying epoch-1 retire now that epoch is 2 returns cached result WITH historical_replay: True.
    hist = ctx.post(retire_req, dev.token)
    expect(hist.ok, "historical retire replay failed: %s" % hist.describe())
    expect_eq(hist.json.get("historical_replay"), True, "stale-epoch replay must set historical_replay: True")
    expect_eq(hist.json["epoch"], 1, "historical replay preserves original epoch 1")


@check("S03", "Fenced data-plane epoch enforcement and partial poll_device/heartbeat refusals", needs=("admin",), spec="4.7 Service fences")
def s03_fence_data_plane(ctx):
    """Fenced send, reply, poll, poll_device, heartbeat, ack, and leave enforce exact epochs and non-ASCII dedup."""
    dev = ctx.device("general")
    dev_peer = ctx.device("general")
    svc_uuid = str(uuid.uuid4())
    svc = ctx.agent(dev, name=ctx.unique("dsvc"), kind="service", session_key="service:" + svc_uuid, status="queueable")
    plain = ctx.agent(dev, name=ctx.unique("plain"), kind="claude")
    peer = ctx.agent(dev_peer, name=ctx.unique("peer"), kind="claude")

    # Enable fence (retire 0->1, reactivate 1->2).
    ctx.ok(dev.token, "service_fence_retire", agent=svc.id, service_id=svc_uuid,
           expected_epoch=0, request_id="en-ret-" + ctx.run_id)
    ctx.ok(dev.token, "register", bus="general", session_key=svc.session_key, name=svc.name,
           kind="service", status="queueable", agent=svc.id, expected_epoch=1,
           service_config_hash=_sha256("dp-cfg"), request_id="en-act-" + ctx.run_id)

    # Addressing fenced recipient by name (not exact ID) or missing/stale epoch fails 409.
    ctx.err(dev_peer.token, "send", "conflict", sender=peer.id, target=svc.name, bus="general",
            message="by name", expected_recipient_epoch=2, request_id="s-name-" + ctx.run_id)
    ctx.err(dev_peer.token, "send", "conflict", sender=peer.id, target=svc.id, bus="general",
            message="stale", expected_recipient_epoch=1, request_id="s-stale-" + ctx.run_id)

    # Exact fenced send with non-ASCII content succeeds and replays idempotently.
    send_req = {"op": "send", "sender": peer.id, "target": svc.id, "bus": "general",
                "message": "hello café 日本語 🚀", "expected_recipient_epoch": 2,
                "request_id": "fsend-" + ctx.run_id}
    s1 = ctx.post(send_req, dev_peer.token)
    expect(s1.ok, "fenced send failed: %s" % s1.describe())
    s1_dup = ctx.post(send_req, dev_peer.token)
    expect(s1_dup.ok and s1_dup.json["id"] == s1.json["id"], "fenced send replays idempotently")
    ctx.err(dev_peer.token, "send", "conflict", sender=peer.id, target=svc.id, bus="general",
            message="hello café 日本語 🛸", expected_recipient_epoch=2, request_id="fsend-" + ctx.run_id)

    # Also queue a message for the unfenced plain agent on the same device.
    m_plain = ctx.send(peer, plain, "for plain")

    # heartbeat with missing/stale epoch refuses svc while updating plain.
    hb_ref = ctx.ok(dev.token, "heartbeat", agents=[
        {"id": svc.id, "status": "queueable"},
        {"id": plain.id, "status": "live"},
    ])
    expect_eq(hb_ref["updated"], 1, "heartbeat updated plain only")
    expect_eq(hb_ref["refusals"], [{"agent": svc.id, "code": "service_epoch_required"}], "heartbeat refusal")

    # poll_device without svc epoch refuses svc while still delivering plain's message!
    pd_ref = ctx.ok(dev.token, "poll_device", agents=[svc.id, plain.id])
    expect_eq([m["id"] for m in pd_ref["messages"]], [m_plain["id"]], "plain still polled despite fenced refusal")
    expect_eq(pd_ref["refusals"], [{"agent": svc.id, "code": "service_epoch_required"}], "poll_device refusal")
    ctx.ack(plain, pd_ref["messages"][0], status="delivered")

    # poll_device with wrong epoch reports stale_service_epoch; exact epoch 2 delivers envelope with fence metadata.
    pd_stale = ctx.ok(dev.token, "poll_device", agents=[svc.id], service_epochs={svc.id: 1})
    expect_eq(pd_stale["messages"], [], "stale epoch leases nothing")
    expect_eq(pd_stale["refusals"], [{"agent": svc.id, "code": "stale_service_epoch"}], "stale_service_epoch refusal")

    pd_ok = ctx.ok(dev.token, "poll_device", agents=[svc.id], service_epochs={svc.id: 2})
    expect_eq(len(pd_ok["messages"]), 1, "exact epoch polls fenced message")
    env = pd_ok["messages"][0]
    expect_eq(env["protocol"], SERVICE_FENCE_PROTOCOL, "envelope protocol")
    expect_eq(env["recipient_epoch"], 2, "envelope recipient_epoch")

    # ack without/stale expected_epoch fails 409; exact epoch 2 succeeds.
    ctx.err(dev.token, "ack", "conflict", agent=svc.id, id=env["id"], lease=env["lease"], status="queued")
    ctx.ok(dev.token, "ack", agent=svc.id, id=env["id"], lease=env["lease"], status="queued", expected_epoch=2)

    # Fenced reply with exact epoch & request_id succeeds and replays idempotently.
    rep1 = ctx.ok(dev.token, "reply", sender=svc.id, id=env["id"], message="ack café",
                  expected_sender_epoch=2, request_id="frep-" + ctx.run_id)
    rep2 = ctx.ok(dev.token, "reply", sender=svc.id, id=env["id"], message="ack café",
                  expected_sender_epoch=2, request_id="frep-" + ctx.run_id)
    expect_eq(rep1["id"], rep2["id"], "fenced reply idempotent")

    # Fenced leave requires expected_epoch.
    ctx.err(dev.token, "leave", "conflict", agent=svc.id, bus="general")
    ctx.ok(dev.token, "leave", agent=svc.id, bus="general", expected_epoch=2)


# --------------------------------------------------------------------------- B: browser & chat bridge

@check("B01", "Gateway authentication boundary and /_bus/session browser credentials", needs=("gateway",), spec="2.3 Gateway")
def b01_gateway_and_browser_session(ctx):
    """Requests lacking X-Communicate-Bus-Gateway fail 401; /_bus/session issues a reader-bound web1. credential."""
    # Direct raw request without gateway secret -> 401 unauthorized.
    no_gw = ctx.raw("POST", "/v1", headers={"Content-Type": "application/json", "Content-Length": "17"},
                    body=b'{"op":"snapshot"}')
    expect_eq(no_gw.status, 401, "missing gateway secret status")
    expect_eq(no_gw.code, "unauthorized", "missing gateway secret code")

    reader = ctx.chat_reader
    rhash = _sha256("pw:" + reader)
    hdrs = ctx.gateway_headers(reader, rhash)
    sess = ctx.get("/_bus/session", headers=hdrs)
    if sess.status == 403:
        raise Skip("reader %r not permitted on /_bus/session (%s)" % (reader, sess.describe()))
    expect(sess.ok, "GET /_bus/session failed: %s" % sess.describe())
    token = sess.json["token"]
    expect(token.startswith("web1."), "browser session token starts with web1.")
    expect_eq(sess.json.get("browser_session"), True, "browser_session flag")

    # Browser token works with matching reader headers and fails 401 with mismatched hash.
    snap = ctx.post({"op": "snapshot"}, token, headers=hdrs)
    expect(snap.ok and snap.json.get("browser_session") is True, "browser snapshot succeeds")
    bad_hash = ctx.post({"op": "snapshot"}, token, headers=ctx.gateway_headers(reader, _sha256("wrong")))
    expect_eq(bad_hash.status, 401, "mismatched reader_hash fails 401")

    # Browser session cannot register agents or update device metadata (403).
    reg_fail = ctx.post({"op": "register", "bus": "general", "session_key": "s", "name": "n"}, token, headers=hdrs)
    expect_eq(reg_fail.status, 403, "browser register forbidden")
    dev_fail = ctx.post({"op": "device", "device": "x"}, token, headers=hdrs)
    expect_eq(dev_fail.status, 403, "browser device update forbidden")


@check("B02", "POST /_bus/sso/consume single-use JTI replay and header isolation", needs=("gateway",), spec="1.4 Companion routes")
def b02_sso_consume(ctx):
    """/_bus/sso/consume accepts each UUIDv4 jti once, rejects replays (409), duplicate keys (400), and user headers (403)."""
    now_i = int(ctx.now())
    jti = str(uuid.uuid4())
    ok1 = ctx.post({"jti": jti, "exp": now_i + 30}, path="/_bus/sso/consume")
    expect(ok1.ok, "first SSO consume failed: %s" % ok1.describe())

    dup = ctx.post({"jti": jti, "exp": now_i + 30}, path="/_bus/sso/consume")
    expect_eq(dup.status, 409, "SSO replay status")
    expect_eq(dup.code, "conflict", "SSO replay code")

    # Duplicate JSON key rejected with 400.
    jti2 = str(uuid.uuid4())
    dup_key = ('{"jti":"%s","jti":"%s","exp":%d}' % (jti2, jti2, now_i + 30)).encode("utf-8")
    dk_resp = ctx.post(dup_key, path="/_bus/sso/consume")
    expect_eq(dk_resp.status, 400, "SSO duplicate key status")

    # Authorization / Cookie / Reader headers rejected with 403.
    for hdr_name, hdr_val in (("Authorization", "Bearer " + "x" * 32), ("Cookie", "sid=1"),
                              ("X-Communicate-Bus-Reader", "alice")):
        bad = ctx.post({"jti": str(uuid.uuid4()), "exp": now_i + 30}, path="/_bus/sso/consume",
                       headers={hdr_name: hdr_val})
        expect_eq(bad.status, 403, "SSO consume rejects %s header" % hdr_name)
        expect_eq(bad.code, "forbidden", "SSO consume %s code" % hdr_name)


@check("B03", "OpenWebUI read-only directory view assertion scoping", needs=("admin", "gateway"), spec="2.3 Gateway")
def b03_owui_view_assertion(ctx):
    """An owui.<uuid> viewer sees only buses in its valid X-Communicate-Bus-View and has read-only access."""
    bus_a = ctx.bus()
    bus_b = ctx.bus()
    now_i = int(ctx.now())
    reader = "owui." + str(uuid.uuid4())
    rhash = _sha256("owui:" + reader)
    view = {"v": 1, "reader": reader, "reader_hash": rhash, "iat": now_i, "exp": now_i + 60,
            "buses": [bus_a], "display_name": "View Tester"}
    hdrs = ctx.gateway_headers(reader, rhash, view)

    sess = ctx.get("/_bus/session", headers=hdrs)
    if sess.status == 403 and "not enabled" in (sess.json or {}).get("error", "").lower():
        raise Skip("BUS_OPENWEBUI_READERS is not enabled on this server")
    expect(sess.ok, "OWUI /_bus/session failed: %s" % sess.describe())
    token = sess.json["token"]
    expect_eq(sess.json.get("display_name"), "View Tester", "display_name preserved")

    snap = ctx.post({"op": "snapshot"}, token, headers=hdrs)
    expect(snap.ok, "OWUI snapshot failed: %s" % snap.describe())
    names = [b["name"] for b in snap.json["buses"]]
    expect_eq(names, [bus_a], "OWUI view sees only asserted bus")
    expect_eq(snap.json.get("read_only"), True, "OWUI view is read_only")
    expect(bus_b not in names, "unlisted bus hidden")

    # Read-only view cannot create buses or invite.
    c_resp = ctx.post({"op": "create", "bus": ctx.unique("ro-bus")}, token, headers=hdrs)
    expect_eq(c_resp.status, 403, "OWUI view cannot create bus")

    # Missing, expired, or unknown-bus view fails 401.
    expect_eq(ctx.get("/_bus/session", headers=ctx.gateway_headers(reader, rhash)).status, 401, "missing view -> 401")
    expired = dict(view, iat=now_i - 120, exp=now_i - 60)
    expect_eq(ctx.get("/_bus/session", headers=ctx.gateway_headers(reader, rhash, expired)).status, 401, "expired view -> 401")
    unknown_bus = dict(view, buses=[ctx.unique("no-such-bus")])
    expect_eq(ctx.get("/_bus/session", headers=ctx.gateway_headers(reader, rhash, unknown_bus)).status, 401, "unknown bus -> 401")


@check("B04", "Chat bridge /_bus/chat, chat_open/list/send UUID dedup, agent reply, and chat_read", needs=("admin", "gateway"), spec="4.8 Human chat")
def b04_chat_bridge_lifecycle(ctx):
    """/_bus/chat enforces gateway-only framing, chat_send UUID deduplication/conflicts, agent reply, and seen-gated chat_read."""
    reader, rhash, _tok, cbus = ctx.chat_session()
    hdrs = ctx.gateway_headers(reader, rhash)

    # /_bus/chat refuses Authorization/Cookie and non-chat ops (403) and duplicate keys (400).
    expect_eq(ctx.post({"op": "chat_list"}, path="/_bus/chat",
                       headers={**hdrs, "Authorization": "Bearer " + "x" * 32}).status, 403, "/_bus/chat refuses Authorization")
    expect_eq(ctx.post({"op": "chat_list"}, path="/_bus/chat",
                       headers={**hdrs, "Cookie": "a=b"}).status, 403, "/_bus/chat refuses Cookie")
    expect_eq(ctx.post({"op": "snapshot"}, path="/_bus/chat", headers=hdrs).status, 403, "/_bus/chat refuses non-chat op")
    expect_eq(ctx.post(b'{"op":"chat_list","op":"chat_list"}', path="/_bus/chat", headers=hdrs).status, 400,
              "/_bus/chat refuses duplicate JSON keys")
    expect_eq(ctx.post({"op": "chat_list", "unexpected": 1}, path="/_bus/chat", headers=hdrs).status, 400,
              "chat op refuses unexpected fields")

    # Register an agent on the chat bus (and a fenced service to verify fenced refusal).
    dev = ctx.device(cbus)
    agent = ctx.agent(dev, name=ctx.unique("chat-a"), bus=cbus)
    svc_uuid = str(uuid.uuid4())
    fsvc = ctx.agent(dev, name=ctx.unique("chat-fsvc"), bus=cbus, kind="service",
                     session_key="service:" + svc_uuid, status="queueable")
    ctx.ok(dev.token, "service_fence_retire", agent=fsvc.id, service_id=svc_uuid,
           expected_epoch=0, request_id="cf-ret-" + ctx.run_id)
    ctx.ok(dev.token, "register", bus=cbus, session_key=fsvc.session_key, name=fsvc.name,
           kind="service", status="queueable", agent=fsvc.id, expected_epoch=1,
           service_config_hash=_sha256("cf"), request_id="cf-act-" + ctx.run_id)
    expect_eq(ctx.post({"op": "chat_open", "bus": cbus, "agent": fsvc.id}, path="/_bus/chat", headers=hdrs).status,
              409, "chat_open refuses fenced service with 409")

    # chat_open & chat_list
    opened = ctx.post({"op": "chat_open", "bus": cbus, "agent": agent.id}, path="/_bus/chat", headers=hdrs)
    expect(opened.ok, "chat_open failed: %s" % opened.describe())
    chat = opened.json["chat"]
    expect(CHAT_ID.match(chat["id"]), "chat id matches hc_<32hex>")
    expect_eq(chat["can_send"], True, "can_send is True")

    listed = ctx.post({"op": "chat_list"}, path="/_bus/chat", headers=hdrs)
    expect(listed.ok and any(c["id"] == chat["id"] for c in listed.json["chats"]), "chat_list contains opened chat")

    # chat_send: non-UUID request_id -> 400; canonical UUID succeeds, deduplicates on retry, conflicts on diff text.
    expect_eq(ctx.post({"op": "chat_send", "chat": chat["id"], "request_id": "not-a-uuid", "message": "hi"},
                       path="/_bus/chat", headers=hdrs).status, 400, "non-UUID request_id rejected")
    req_uuid = str(uuid.uuid4())
    s1 = ctx.post({"op": "chat_send", "chat": chat["id"], "request_id": req_uuid, "message": "hello agent"},
                  path="/_bus/chat", headers=hdrs)
    expect(s1.ok and s1.json["deduplicated"] is False, "first chat_send succeeds with deduplicated:False")
    hm = s1.json["message"]
    expect(CHAT_USER_MSG_ID.match(hm["id"]), "user message id matches hm_<32hex>")
    expect_eq(hm["seq"], 1, "first seq == 1")

    s1_dup = ctx.post({"op": "chat_send", "chat": chat["id"], "request_id": req_uuid, "message": "hello agent"},
                      path="/_bus/chat", headers=hdrs)
    expect(s1_dup.ok and s1_dup.json["deduplicated"] is True and s1_dup.json["message"]["id"] == hm["id"],
           "chat_send retry deduplicates")
    s1_conflict = ctx.post({"op": "chat_send", "chat": chat["id"], "request_id": req_uuid, "message": "different"},
                           path="/_bus/chat", headers=hdrs)
    expect_eq(s1_conflict.status, 409, "chat_send request_id conflict")
    expect_eq(s1_conflict.code, "conflict", "chat_send conflict code")

    # Agent polls hm_, acks delivered, and replies with hr_.
    polled = ctx.poll(dev, [agent])
    expect_eq(len(polled), 1, "agent polled human chat message")
    env = polled[0]
    expect_eq(env["id"], hm["id"], "polled id matches hm_")
    expect_eq(env["sender_type"], "human", "sender_type == human")
    expect_eq(env["chat"], chat["id"], "envelope chat id")
    ctx.ack(agent, env, status="delivered")
    rep = ctx.ok(dev.token, "reply", sender=agent.id, id=hm["id"], message="agent answer")
    expect(CHAT_REPLY_ID.match(rep["id"]), "chat reply matches hr_<32hex>")
    expect_eq(rep["status"], "replied", "chat reply status == replied")
    expect_eq(rep["in_reply_to"], hm["id"], "chat reply in_reply_to")

    # chat_read BEFORE fetching assistant reply (seq 2) MUST fail 409 conflict!
    early_read = ctx.post({"op": "chat_read", "chat": chat["id"], "through": 2}, path="/_bus/chat", headers=hdrs)
    expect_eq(early_read.status, 409, "chat_read before fetching reply must fail 409 conflict")

    # Fetch via chat_messages (marks seq 2 seen), then chat_read succeeds with unread == 0.
    page = ctx.post({"op": "chat_messages", "chat": chat["id"], "after": 0, "limit": 10}, path="/_bus/chat", headers=hdrs)
    expect(page.ok, "chat_messages failed: %s" % page.describe())
    expect_eq([m["seq"] for m in page.json["messages"]], [1, 2], "fetched seqs 1 and 2")
    expect_eq(page.json["chat"]["unread"], 1, "unread == 1 before read")

    marked = ctx.post({"op": "chat_read", "chat": chat["id"], "through": 2}, path="/_bus/chat", headers=hdrs)
    expect(marked.ok and marked.json["unread"] == 0, "chat_read marks unread == 0")


@check("B05", "chat_messages cursor pagination and 512 KiB page budget", needs=("admin", "gateway"), spec="4.8 Human chat")
def b05_chat_pagination(ctx):
    """chat_messages paginates monotonically by after/limit and splits large messages cleanly under 512 KiB."""
    reader, rhash, _tok, cbus = ctx.chat_session()
    hdrs = ctx.gateway_headers(reader, rhash)
    dev = ctx.device(cbus)
    agent = ctx.agent(dev, name=ctx.unique("chat-pg"), bus=cbus)
    chat_id = ctx.post({"op": "chat_open", "bus": cbus, "agent": agent.id}, path="/_bus/chat", headers=hdrs).json["chat"]["id"]

    # Send 5 small messages and paginate with limit=2.
    for i in range(5):
        r = ctx.post({"op": "chat_send", "chat": chat_id, "request_id": str(uuid.uuid4()),
                      "message": "msg-%d" % i}, path="/_bus/chat", headers=hdrs)
        expect(r.ok, "chat_send %d failed: %s" % (i, r.describe()))
    seen_seqs = []
    after = 0
    while True:
        pg = ctx.post({"op": "chat_messages", "chat": chat_id, "after": after, "limit": 2},
                      path="/_bus/chat", headers=hdrs)
        expect(pg.ok, "chat_messages page failed: %s" % pg.describe())
        msgs = pg.json["messages"]
        expect(len(msgs) <= 2, "limit=2 respected")
        for m in msgs:
            expect(m["seq"] > after, "seq strictly > after")
            seen_seqs.append(m["seq"])
        after = pg.json["next_after"]
        if not pg.json["has_more"]:
            break
    expect_eq(seen_seqs, [1, 2, 3, 4, 5], "paginated all 5 messages in order")

    # Add 20 x 30 KiB messages (~600 KiB > 512 KiB) and confirm page stays <= MAX_CHAT_PAGE_BYTES with has_more=True.
    big = "B" * (30 * 1024)
    for _ in range(20):
        r = ctx.post({"op": "chat_send", "chat": chat_id, "request_id": str(uuid.uuid4()), "message": big},
                     path="/_bus/chat", headers=hdrs)
        expect(r.ok, "large chat_send failed: %s" % r.describe())
    big_page = ctx.post({"op": "chat_messages", "chat": chat_id, "after": 5, "limit": 100},
                        path="/_bus/chat", headers=hdrs)
    expect(big_page.ok, "large chat_messages failed: %s" % big_page.describe())
    expect(len(big_page.body) <= MAX_CHAT_PAGE_BYTES,
           "chat_messages page of %d bytes exceeded %d-byte limit" % (len(big_page.body), MAX_CHAT_PAGE_BYTES))
    expect_eq(big_page.json["has_more"], True, "512 KiB split sets has_more=True")
    expect(len(big_page.json["messages"]) < 20, "512 KiB split caps page count")


@check("B06", "Account-owned buses: create, member_add, member_remove, and revocation cascade", needs=("admin", "gateway"), spec="4.5 Bus administration")
def b06_account_owned_buses(ctx):
    """Account-mapped browsers create private buses, add/remove collaborators, and member_remove cascades only on that bus."""
    roster = ctx.configured_users()
    if len(roster) < 2:
        raise Skip("requires at least two configured BUS_READER_USERS accounts")
    owner_u, peer_u = roster[0], roster[1]
    owner_hdrs = ctx.gateway_headers(owner_u, _sha256("pw:" + owner_u))
    peer_hdrs = ctx.gateway_headers(peer_u, _sha256("pw:" + peer_u))
    owner_sess = ctx.get("/_bus/session", headers=owner_hdrs)
    peer_sess = ctx.get("/_bus/session", headers=peer_hdrs)
    if not owner_sess.ok or not peer_sess.ok:
        raise Skip("configured accounts %r/%r not mapped as browser readers" % (owner_u, peer_u))
    owner_tok, peer_tok = owner_sess.json["token"], peer_sess.json["token"]

    # Verify owner_tok is account-mapped (can_create_bus == True).
    if not ctx.post({"op": "snapshot"}, owner_tok, headers=owner_hdrs).json.get("can_create_bus"):
        raise Skip("reader %r is not an account-mapped browser user" % owner_u)

    pbus = ctx.unique("acct-bus")
    created = ctx.post({"op": "create", "bus": pbus}, owner_tok, headers=owner_hdrs)
    expect(created.ok and created.json.get("owner_user") == owner_u, "account create sets owner_user")

    # Another user creating the same bus name fails 409 conflict.
    expect_eq(ctx.post({"op": "create", "bus": pbus}, peer_tok, headers=peer_hdrs).status, 409,
              "duplicate bus name by non-owner fails 409")

    # Before member_add, owner cannot invite peer to pbus (403).
    expect_eq(ctx.post({"op": "invite", "bus": pbus, "user": peer_u}, owner_tok, headers=owner_hdrs).status, 403,
              "inviting non-member to account bus fails 403")

    # member_add admits peer_u.
    added = ctx.post({"op": "member_add", "bus": pbus, "user": peer_u}, owner_tok, headers=owner_hdrs)
    expect(added.ok and added.json.get("role") == "member" and added.json.get("added") is True, "member_add succeeds")

    # Member can invite self on pbus, cannot invite owner, cannot remove owner.
    expect_eq(ctx.post({"op": "invite", "bus": pbus, "user": owner_u}, peer_tok, headers=peer_hdrs).status, 403,
              "member cannot invite another account")
    expect_eq(ctx.post({"op": "member_remove", "bus": pbus, "user": owner_u}, peer_tok, headers=peer_hdrs).status, 403,
              "member cannot remove bus owner")
    peer_inv = ctx.post({"op": "invite", "bus": pbus, "user": peer_u}, peer_tok, headers=peer_hdrs)
    expect(peer_inv.ok, "member self-invite succeeds: %s" % peer_inv.describe())
    peer_unredeemed = ctx.post({"op": "invite", "bus": pbus, "user": peer_u}, peer_tok, headers=peer_hdrs)
    expect(peer_unredeemed.ok, "second member self-invite succeeds")

    # Enroll peer device on general + pbus and register agents.
    peer_dev = ctx.device("general", user=peer_u)
    ctx.ok(peer_dev.token, "redeem", invite=peer_inv.json["invite"], device=peer_dev.device)
    peer_agent = ctx.agent(peer_dev, name=ctx.unique("pm-a"), bus=pbus)
    owner_dev = ctx.device("general", user=owner_u)
    owner_inv = ctx.post({"op": "invite", "bus": pbus, "user": owner_u}, owner_tok, headers=owner_hdrs)
    ctx.ok(owner_dev.token, "redeem", invite=owner_inv.json["invite"], device=owner_dev.device)
    owner_agent = ctx.agent(owner_dev, name=ctx.unique("om-a"), bus=pbus)
    pending = ctx.send(owner_agent, peer_agent, "before member_remove", bus=pbus)

    # member_remove removes peer from pbus, cancels pbus pending message, invalidates unredeemed invite, keeps general.
    removed = ctx.post({"op": "member_remove", "bus": pbus, "user": peer_u}, owner_tok, headers=owner_hdrs)
    expect(removed.ok and removed.json.get("removed") is True, "member_remove succeeds")
    expect_eq(ctx.ok(owner_dev.token, "receipt", id=pending["id"])["status"], "cancelled",
              "pending message on removed bus cancelled")
    ctx.err(None, "redeem", "forbidden", invite=peer_unredeemed.json["invite"], device="late-member")
    peer_snap = ctx.ok(peer_dev.token, "snapshot")
    expect(_bus_entry(peer_snap, pbus) is None, "removed member loses pbus visibility")
    expect(_bus_entry(peer_snap, "general") is not None, "removed member keeps general visibility")


# --------------------------------------------------------------------------- X: persistence & migration

@check("X01", "Durable state persists across broker restart", needs=("admin", "restart"), spec="7 Conformance hooks")
def x01_persistence_across_restart(ctx):
    """Device tokens, agents, receipts, pending queue, and service fences survive a full broker restart."""
    pbus = ctx.bus()
    dev_a = ctx.device("general")
    dev_b = ctx.device("general")
    ctx.grant(dev_a, pbus)
    ctx.grant(dev_b, pbus)

    a = ctx.agent(dev_a, name=ctx.unique("pers-a"), bus=pbus)
    b = ctx.agent(dev_b, name=ctx.unique("pers-b"), bus=pbus)
    svc_uuid = str(uuid.uuid4())
    svc = ctx.agent(dev_a, name=ctx.unique("pers-svc"), bus=pbus, kind="service",
                    session_key="service:" + svc_uuid, status="queueable")
    retire_req = {"op": "service_fence_retire", "agent": svc.id, "service_id": svc_uuid,
                  "expected_epoch": 0, "request_id": "pers-ret-" + ctx.run_id}
    ret_before = ctx.post(retire_req, dev_a.token).json

    m_del = ctx.send(a, b, "delivered before restart", bus=pbus)
    polled = ctx.poll(dev_b, [b])
    ctx.ack(b, polled[0], status="delivered", detail="pre-restart")
    m_pend = ctx.send(a, b, "pending across restart", bus=pbus)

    server_before = ctx.ok(dev_a.token, "snapshot")["server_id"]
    ctx.restart()

    snap_after = ctx.ok(dev_a.token, "snapshot")
    expect_eq(snap_after["server_id"], server_before, "server_id preserved across restart")
    expect(_agent_entry(_bus_entry(snap_after, pbus), a.id) is not None, "agent a survived restart")
    expect_eq(ctx.ok(dev_a.token, "receipt", id=m_del["id"])["status"], "delivered", "delivered receipt survived")

    after_msgs = ctx.poll(dev_b, [b])
    expect_eq([m["id"] for m in after_msgs], [m_pend["id"]], "pending message survived restart")
    expect_eq(after_msgs[0]["message"], "pending across restart", "pending body survived restart")
    ctx.ack(b, after_msgs[0], status="delivered")

    # Service fence epoch and replay cache survived restart.
    st = ctx.ok(dev_a.token, "service_fence_status", agent=svc.id)
    expect_eq(st["enabled"], True, "fence enabled survived restart")
    expect_eq(st["epoch"], 1, "fence epoch survived restart")
    ret_after = ctx.post(retire_req, dev_a.token)
    expect(ret_after.ok and ret_after.json["payload_hash"] == ret_before["payload_hash"],
           "service_requests replay cache survived restart")


@check("X02", "server_id is invariant across redeem, register, snapshot, fences, and restart", needs=("admin", "restart"), spec="3.1 server_id")
def x02_server_id_invariance(ctx):
    """redeem, register, snapshot, and service_fence_status all report one identical server_id before and after restart."""
    dev = ctx.device("general")
    sid_redeem = dev.enrollment["server_id"]
    svc_uuid = str(uuid.uuid4())
    svc = ctx.agent(dev, name=ctx.unique("sid-svc"), kind="service", session_key="service:" + svc_uuid)
    sid_reg = svc.reg["server_id"]
    sid_snap = ctx.ok(dev.token, "snapshot")["server_id"]
    sid_fence = ctx.ok(dev.token, "service_fence_status", agent=svc.id)["server_id"]
    expect_eq(sid_reg, sid_redeem, "register server_id")
    expect_eq(sid_snap, sid_redeem, "snapshot server_id")
    expect_eq(sid_fence, sid_redeem, "service_fence_status server_id")

    ctx.restart()
    expect_eq(ctx.ok(dev.token, "snapshot")["server_id"], sid_redeem, "server_id unchanged after restart")


@check("X03", "Write external migration seed manifest (--seed-out)", needs=("admin", "seed"), spec="7 Conformance hooks")
def x03_seed_write(ctx):
    """Seeds a device, agent, delivered receipt, pending message, and service fence into --seed-out for external migration tests."""
    pbus = ctx.bus()
    dev = ctx.device("general")
    ctx.grant(dev, pbus)
    a = ctx.agent(dev, name=ctx.unique("seed-a"), bus=pbus)
    b = ctx.agent(dev, name=ctx.unique("seed-b"), bus=pbus)
    m_del = ctx.send(a, b, "seeded delivered", bus=pbus)
    ctx.ack(b, ctx.poll(dev, [b])[0], status="delivered")
    m_pend = ctx.send(a, b, "seeded pending", bus=pbus)
    ctx.seed = {
        "server_id": dev.enrollment["server_id"],
        "bus": pbus,
        "token": dev.token,
        "principal": dev.principal,
        "agent_a": a.id,
        "agent_b": b.id,
        "delivered_id": m_del["id"],
        "pending_id": m_pend["id"],
    }


@check("X04", "Verify external migration seed manifest (--seed-in)", needs=("admin", "seeded"), spec="7 Conformance hooks")
def x04_seed_verify(ctx):
    """Verifies that state seeded before an external migration/restart is intact and server_id matches."""
    s = ctx.seeded
    snap = ctx.ok(s["token"], "snapshot")
    expect_eq(snap["server_id"], s["server_id"], "migrated server_id")
    expect_eq(snap["principal"], s["principal"], "migrated principal")
    expect(_agent_entry(_bus_entry(snap, s["bus"]), s["agent_a"]) is not None, "migrated agent_a visible")
    expect_eq(ctx.ok(s["token"], "receipt", id=s["delivered_id"])["status"], "delivered", "migrated delivered receipt")
    polled = ctx.poll(Device(s["token"], {"principal": s["principal"]}, "u", "d"), [s["agent_b"]])
    expect_eq([m["id"] for m in polled], [s["pending_id"]], "migrated pending message deliverable")


# --------------------------------------------------------------------------- C: client compatibility

@check("C01", "COM8 0.6/0.7 CLI & worker client envelope compatibility", needs=("admin",), spec="5 Client compatibility")
def c01_com8_client_compat(ctx):
    """Verifies the exact wire envelopes COM8 0.6/0.7 CLI, worker, and rehome depend on (plus live bus.request if --client-lib)."""
    inv = ctx.invite("general")
    card_raw = base64.urlsafe_b64encode(
        json.dumps({"url": ctx.url, "invite": inv["invite"]}).encode("utf-8")
    ).decode("ascii").rstrip("=")
    card = "commbus1." + card_raw
    decoded = json.loads(base64.urlsafe_b64decode(card.split(".", 1)[1] + "=" * (-len(card_raw) % 4)))
    expect_eq(decoded["invite"], inv["invite"], "commbus1 card round-trip")

    dev = ctx.device("general")
    c_agent = ctx.agent(dev, name=ctx.unique("cc"), kind="claude", status="live")
    x_agent = ctx.agent(dev, name=ctx.unique("cx"), kind="codex", status="queueable")
    expect_eq(x_agent.reg["status"], "queueable", "codex status")

    # rehome checks snapshot.principal, snapshot.device_id, snapshot.server_id.
    snap = ctx.ok(dev.token, "snapshot")
    expect_eq(snap["principal"], dev.principal, "rehome principal match")
    expect_eq(snap["device_id"], dev.principal, "rehome device_id match")
    expect_eq(snap["server_id"], dev.enrollment["server_id"], "rehome server_id match")

    # Worker heartbeat + poll_device + ack + reply loop.
    ctx.ok(dev.token, "heartbeat", agents=[{"id": c_agent.id, "status": "live"},
                                           {"id": x_agent.id, "status": "queueable"}])
    m = ctx.send(c_agent, x_agent, "cli task")
    polled = ctx.poll(dev, [c_agent, x_agent])
    expect_eq(len(polled), 1, "worker poll_device delivers message")
    ctx.ack(x_agent, polled[0], status="queued", detail="enqueued in existing Codex thread")
    rep = ctx.ok(dev.token, "reply", sender=x_agent.id, id=polled[0]["reply_to"],
                 message="done", request_id="cli-rep-" + ctx.run_id)
    expect_eq(rep["in_reply_to"], m["id"], "worker reply correlates")

    # Optionally drive real lib/bus.py request() when --client-lib is provided.
    if ctx.client_lib and not ctx.gateway_secret:
        bus_py = os.path.join(ctx.client_lib, "bus.py")
        spec = importlib.util.spec_from_file_location("com8_bus_client_probe", bus_py)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        live_snap = mod.request({"url": ctx.url, "token": dev.token}, "snapshot")
        expect_eq(live_snap["principal"], dev.principal, "lib/bus.py request() snapshot")


@check("C02", "Direct /v1 TypeScript service client (workspace-text-editor) compatibility", needs=("admin",), spec="5 Client compatibility")
def c02_wte_ts_client_compat(ctx):
    """Verifies exact headers, register, heartbeat, unfenced send with request_id, poll, reply, and ack shapes of wte-engine."""
    pbus = ctx.bus()
    dev_eng = ctx.device("general")
    dev_agent = ctx.device("general")
    ctx.grant(dev_eng, pbus)
    ctx.grant(dev_agent, pbus)

    wte_headers = {"Accept": "application/json", "User-Agent": "wte-engine"}
    skey = "service:" + str(uuid.uuid4())
    reg_resp = ctx.post({
        "op": "register", "bus": pbus, "session_key": skey, "name": ctx.unique("wte"),
        "kind": "service", "status": "queueable", "description": "wte mention test",
    }, dev_eng.token, headers=wte_headers)
    expect(reg_resp.ok, "wte register failed: %s" % reg_resp.describe())
    eng_id = reg_resp.json["id"]
    expect(AGENT_ID.match(eng_id), "wte agent id")
    expect_eq(reg_resp.json["agent"], eng_id, "wte agent echo")
    expect(pbus in reg_resp.json["buses"], "wte bus membership")
    expect_eq(reg_resp.json["server_id"], dev_eng.enrollment["server_id"], "wte server_id match")

    # Heartbeat as queueable.
    hb = ctx.post({"op": "heartbeat", "agents": [{"id": eng_id, "status": "queueable"}]},
                  dev_eng.token, headers=wte_headers)
    expect(hb.ok, "wte heartbeat failed: %s" % hb.describe())

    # Peer agent on pbus.
    peer = ctx.agent(dev_agent, name=ctx.unique("wte-peer"), bus=pbus)

    # Unfenced send carrying request_id (as hub.ts sends!) must succeed cleanly.
    send_resp = ctx.post({
        "op": "send", "sender": eng_id, "target": peer.id, "bus": pbus,
        "message": "[wte mention v1]\nPlease review section 2.", "request_id": str(uuid.uuid4()),
    }, dev_eng.token, headers=wte_headers)
    expect(send_resp.ok, "wte send with request_id failed: %s" % send_resp.describe())
    expect(MESSAGE_ID.match(send_resp.json["id"]), "wte send message id")
    expect(CONVERSATION_ID.match(send_resp.json["conversation_id"]), "wte send conversation_id")
    expect_type(send_resp.json["conversation_expires_at"], (int, float), "wte conversation_expires_at")

    # Peer polls, acks, and replies; wte polls with single-agent `poll` and acks delivered.
    peer_msgs = ctx.poll(dev_agent, [peer])
    ctx.ack(peer, peer_msgs[0], status="delivered")
    peer_reply = ctx.ok(dev_agent.token, "reply", sender=peer.id, id=peer_msgs[0]["id"], message="Looks good.")

    eng_poll = ctx.post({"op": "poll", "agent": eng_id}, dev_eng.token, headers=wte_headers)
    expect(eng_poll.ok and len(eng_poll.json["messages"]) == 1, "wte single-agent poll failed")
    env = eng_poll.json["messages"][0]
    expect_eq(env["id"], peer_reply["id"], "wte polled reply id")
    expect_eq(env["conversation_id"], send_resp.json["conversation_id"], "wte reply conversation_id")
    expect_eq(env["in_reply_to"], send_resp.json["id"], "wte reply in_reply_to")
    expect_eq(env["sender"]["id"], peer.id, "wte reply sender id")

    eng_ack = ctx.post({"op": "ack", "agent": eng_id, "id": env["id"], "lease": env["lease"],
                        "status": "delivered", "detail": "landed in thread"}, dev_eng.token, headers=wte_headers)
    expect(eng_ack.ok, "wte ack failed: %s" % eng_ack.describe())

    # Follow-up reply from wte carrying request_id in same conversation.
    fu = ctx.post({"op": "reply", "sender": eng_id, "id": env["id"], "message": "Thanks!",
                   "request_id": str(uuid.uuid4())}, dev_eng.token, headers=wte_headers)
    expect(fu.ok and fu.json["conversation_id"] == send_resp.json["conversation_id"], "wte follow-up reply")

    # Leave bus cleanly.
    lv = ctx.post({"op": "leave", "agent": eng_id, "bus": pbus}, dev_eng.token, headers=wte_headers)
    expect(lv.ok and lv.json.get("left") is True, "wte leave")


@check("C03", "OpenWebUI pipe (openwebui_pipe.py) chat-bridge turn compatibility", needs=("admin", "gateway"), spec="5 Client compatibility")
def c03_openwebui_pipe_compat(ctx):
    """Replays openwebui_pipe.py's exact chat_open -> UUIDv5 chat_send -> chat_messages cursor wait -> dedup retry."""
    reader, rhash, _tok, cbus = ctx.chat_session()
    hdrs = ctx.gateway_headers(reader, rhash)
    dev = ctx.device(cbus)
    agent = ctx.agent(dev, name=ctx.unique("owui-target"), bus=cbus)

    # 1. chat_open validation matching openwebui_pipe.py._conversation
    opened = ctx.post({"op": "chat_open", "bus": cbus, "agent": agent.id}, path="/_bus/chat", headers=hdrs)
    expect(opened.ok, "pipe chat_open failed: %s" % opened.describe())
    chat = opened.json["chat"]
    expect(isinstance(chat.get("id"), str) and chat["id"], "pipe chat.id")
    expect_eq(chat["bus"], cbus, "pipe chat.bus")
    expect_eq(chat["agent"]["id"], agent.id, "pipe chat.agent.id")
    expect_eq(chat["can_send"], True, "pipe chat.can_send")

    # 2. chat_send with deterministic UUIDv5 request_id
    turn_key = json.dumps(["communicate_bus", reader, "owui-chat-1", "owui-msg-1", cbus, agent.id], separators=(",", ":"))
    request_id = str(uuid.uuid5(OPENWEBUI_REQUEST_NS, turn_key))
    sent = ctx.post({"op": "chat_send", "chat": chat["id"], "request_id": request_id, "message": "What is 2+2?"},
                    path="/_bus/chat", headers=hdrs)
    expect(sent.ok, "pipe chat_send failed: %s" % sent.describe())
    msg = sent.json["message"]
    expect_eq(sent.json["chat"], chat["id"], "pipe send chat match")
    expect_eq(msg["role"], "user", "pipe send role == user")
    expect(isinstance(msg["id"], str) and msg["id"] and type(msg["seq"]) is int and msg["seq"] >= 1,
           "pipe send seq >= 1")
    after = msg["seq"]

    # 3. Agent polls & replies
    polled = ctx.poll(dev, [agent])
    ctx.ack(agent, polled[0], status="delivered")
    ctx.ok(dev.token, "reply", sender=agent.id, id=msg["id"], message="4")

    # 4. chat_messages polling with limit=20 as openwebui_pipe.py does
    page = ctx.post({"op": "chat_messages", "chat": chat["id"], "after": after, "limit": 20},
                    path="/_bus/chat", headers=hdrs)
    expect(page.ok, "pipe chat_messages failed: %s" % page.describe())
    expect_eq(page.json["chat"]["id"], chat["id"], "pipe page chat id")
    rows = page.json["messages"]
    next_after = page.json["next_after"]
    expect(isinstance(rows, list) and type(next_after) is int and next_after >= after, "pipe cursor valid")
    matches = [r for r in rows if r.get("role") == "assistant" and r.get("in_reply_to") == msg["id"]]
    expect_eq(len(matches), 1, "pipe finds exactly one correlated assistant reply")
    expect_eq(matches[0]["content"], "4", "pipe reply content")

    # 5. Regenerate / retry with same UUIDv5 deduplicates cleanly.
    retry = ctx.post({"op": "chat_send", "chat": chat["id"], "request_id": request_id, "message": "What is 2+2?"},
                     path="/_bus/chat", headers=hdrs)
    expect(retry.ok and retry.json["deduplicated"] is True and retry.json["message"]["id"] == msg["id"],
           "pipe UUIDv5 retry deduplicates")


# --------------------------------------------------------------------------- runner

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
    def matches(c, tokens):
        return any(c.group == t if len(t) == 1 else c.id.startswith(t) for t in tokens)
    chosen = [c for c in checks if (not only or matches(c, only)) and not (skip and matches(c, skip))]
    group_order = {g: i for i, g in enumerate(GROUPS)}
    # Every check that needs no clock runs first; clock checks run last, in id order.
    return sorted(chosen, key=lambda c: ("clock" in c.needs, group_order.get(c.group, len(group_order)), c.id))


def run_check(ctx, c, strict):
    missing = [need for need in c.needs if not ctx.has(need)]
    if missing:
        return "SKIP", "needs " + ", ".join(missing)
    ctx.violations = []
    try:
        c.fn(ctx)
        if ctx.violations:
            raise CheckFailed("; ".join(ctx.violations[:3]))
        outcome, detail = "PASS", ""
    except Skip as exc:
        return "SKIP", str(exc)
    except CheckFailed as exc:
        outcome, detail = "FAIL", str(exc)
    except Exception as exc:  # noqa: BLE001 - a broken check or an unreachable server
        outcome = "ERROR"
        detail = "%s: %s" % (type(exc).__name__, exc)
        if ctx.options.verbose:
            detail += "\n" + traceback.format_exc()
    if c.known_defect and not strict:
        outcome = {"PASS": "XPASS", "FAIL": "XFAIL", "ERROR": "XFAIL"}.get(outcome, outcome)
    return outcome, detail


def main(argv=None):
    parser = argparse.ArgumentParser(description="Black-box conformance suite for the COM8 bus /v1 protocol.")
    parser.add_argument("--url", help="server under test, e.g. http://127.0.0.1:7433")
    parser.add_argument("--admin-token", help="operator bearer for this server (or set BUS_CONFORMANCE_ADMIN_TOKEN)")
    parser.add_argument("--admin-token-file", help="read the operator bearer from this file")
    parser.add_argument("--clock-url", help="test clock hook: GET /now, POST /advance, POST /restart")
    parser.add_argument("--gateway-secret", help="gateway credential for browser and chat-bridge checks")
    parser.add_argument("--chat-reader", default=os.environ.get("BUS_CONFORMANCE_CHAT_READER", "alice"),
                        help="reader login for browser/chat checks (default: alice)")
    parser.add_argument("--client-lib", help="a com8 lib/ directory whose client the C checks drive")
    parser.add_argument("--seed-out", help="X group: write a migration seed manifest to this path")
    parser.add_argument("--seed-in", help="X group: verify the server still honours this seed manifest")
    parser.add_argument("--strict", action="store_true", help="known defects count as ordinary checks")
    parser.add_argument("--only", default="", help="comma-separated groups (T) or check ids/prefixes (M07)")
    parser.add_argument("--skip", default="", help="comma-separated groups or check ids/prefixes to leave out")
    parser.add_argument("--extra", action="append", default=[], help="module with register(conformance)")
    parser.add_argument("--json", dest="json_path", help="write a JSON report to this path")
    parser.add_argument("--list", action="store_true", help="list the checks and exit")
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
    if options.list:
        for c in checks:
            flags = (" needs=" + ",".join(c.needs) if c.needs else "") + (" known-defect" if c.known_defect else "")
            print("%-5s %s%s\n      %s" % (c.id, c.title, flags, c.requirement))
        return 0
    if not options.url:
        parser.error("--url is required")
    if options.admin_token_file and not options.admin_token:
        with open(options.admin_token_file) as handle:
            options.admin_token = handle.read().strip()
    options.admin_token = options.admin_token or os.environ.get("BUS_CONFORMANCE_ADMIN_TOKEN")
    try:
        ctx = Ctx(options)
    except ValueError as exc:
        parser.error(str(exc))
    if options.seed_in:
        with open(options.seed_in) as handle:
            ctx.seeded = json.load(handle)
    try:
        probe = ctx.get("/health")
    except (OSError, http.client.HTTPException) as exc:
        print("bus-conformance: cannot reach %s: %s" % (ctx.url, exc), file=sys.stderr)
        return 2
    if probe.status >= 500:
        print("bus-conformance: %s/health answered HTTP %d" % (ctx.url, probe.status), file=sys.stderr)
        return 2

    started = time.time()
    results = []
    counts = {}
    for c in checks:
        t0 = time.monotonic()
        outcome, detail = run_check(ctx, c, options.strict)
        elapsed = int((time.monotonic() - t0) * 1000)
        counts[outcome] = counts.get(outcome, 0) + 1
        results.append({"id": c.id, "group": c.group, "title": c.title, "status": outcome, "detail": detail,
                        "ms": elapsed, "known_defect": c.known_defect, "spec": c.spec,
                        "requirement": c.requirement})
        line = "%-5s %-5s %s (%d ms)" % (outcome, c.id, c.title, elapsed)
        if outcome in ("FAIL", "ERROR", "XFAIL", "SKIP") and detail:
            line += "\n        " + detail.replace("\n", "\n        ")
        print(line, flush=True)
    if options.seed_out:
        with open(options.seed_out, "w") as handle:
            json.dump(ctx.seed, handle, indent=2, sort_keys=True)
    bad = counts.get("FAIL", 0) + counts.get("ERROR", 0)
    green = bad == 0
    summary = ", ".join("%d %s" % (counts[k], k) for k in ("PASS", "FAIL", "ERROR", "XFAIL", "XPASS", "SKIP")
                        if counts.get(k))
    print("\nbus-conformance %s: %d checks: %s (clock: %s, gateway: %s, strict: %s) -> %s"
          % (SUITE_VERSION, len(results), summary or "none", "yes" if ctx.clock else "no",
             "yes" if ctx.gateway_secret else "no", "yes" if options.strict else "no",
             "GREEN" if green else "RED"))
    if options.json_path:
        with open(options.json_path, "w") as handle:
            json.dump({"suite_version": SUITE_VERSION, "url": ctx.url, "started": started, "finished": time.time(),
                       "strict": options.strict, "clock": bool(ctx.clock), "gateway": bool(ctx.gateway_secret),
                       "counts": counts, "green": green, "results": results}, handle, indent=2)
    return 0 if green else 1


if __name__ == "__main__":
    sys.exit(main())
