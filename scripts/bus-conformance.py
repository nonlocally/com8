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
import concurrent.futures
import hashlib
import http.client
import importlib.util
import json
import os
import re
import secrets
import socket
import sys
import time
import traceback
import urllib.error
import urllib.request
from urllib.parse import urlsplit

SUITE_VERSION = "1.0.0"

# Contract values from docs/BUS-PROTOCOL-V1.md ("Limits" and "Time").
MAX_BODY = 128 * 1024
MAX_MESSAGE = 32 * 1024
MAX_PENDING = 256
POLL_LIMIT = 32
LEASE_TTL = 60
LIVE_TTL = 45
MESSAGE_TTL = 86400
RECEIPT_RETENTION = 7 * 86400
CHAT_RETENTION = 30 * 86400
CLIENT_TIMEOUT = 12
CLIENT_RESPONSE_CAP = 2 * 1024 * 1024
CLIENT_ERROR_CAP = 64 * 1024
STATUS_FOR_CODE = {"unauthorized": 401, "forbidden": 403, "not_found": 404, "conflict": 409,
                   "ambiguous": 409, "limit": 429, "too_large": 413}
GROUPS = {"T": "transport", "E": "enrolment", "R": "registration", "M": "messaging",
          "S": "service fences", "B": "browser and chat bridge", "X": "persistence and migration",
          "C": "client compatibility"}
AGENT_ID = re.compile(r"a_[0-9a-f]{32}\Z")
MESSAGE_ID = re.compile(r"m_[0-9a-f]{32}\Z")
PRINCIPAL_ID = re.compile(r"p_[0-9a-f]{32}\Z")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}\Z")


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

    @property
    def ok(self):
        return self.status == 200 and isinstance(self.json, dict) and self.json.get("ok") is True

    @property
    def code(self):
        return self.json.get("code") if isinstance(self.json, dict) else None

    def header(self, name):
        """A response header by case-insensitive name, or None."""
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None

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
        self.client_lib = options.client_lib
        self.options = options
        self.run_id = secrets.token_hex(3)
        self._counter = 0
        roster = options.users or os.environ.get("BUS_CONFORMANCE_USERS", "")
        self.users = [u.strip() for u in roster.split(",") if u.strip()]
        self._next_user = 0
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

    def _fixture_user(self):
        if self.users:
            user = self.users[self._next_user % len(self.users)]
            self._next_user += 1
            return user
        return self.unique("u")

    def now(self):
        """The server's notion of now when a clock hook is present, else local time."""
        return self.clock.now() if self.clock is not None else time.time()

    def gateway_headers(self, reader):
        """Browser-reader headers for the gateway routes; replaced by the gateway configuration when present."""
        raise Skip("no browser-reader configuration for gateway checks")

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

    def err(self, token, op, code, status=None, **fields):
        resp = self.call(token, op, **fields)
        if resp.status < 400:
            fail("%s should fail with %s: %s" % (op, code, resp.describe()))
        codes = code if isinstance(code, (tuple, list, set)) else (code,)
        if resp.code not in codes:
            fail("%s should fail with code %s: %s" % (op, " or ".join(codes), resp.describe()))
        wanted = status or STATUS_FOR_CODE.get(resp.code, 400)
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
        return self.admin("invite", bus=bus, user=user or self._fixture_user(), ttl=ttl)

    def device(self, bus="general", user=None, device=None, metadata=None):
        user = user or self._fixture_user()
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


def python_payload_hash(body):
    """sha256 of Python's canonical JSON (sorted keys, no spaces, ASCII escapes), as clients compute it."""
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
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


# --------------------------------------------------------------------------- T: transport (patterns)

@check("T01", "POST /v1 is the only RPC endpoint", spec="Framing")
def t01_rpc_path(ctx):
    """The RPC endpoint is exactly POST /v1: other paths must not serve it (no 2xx) and must not redirect."""
    body = {"op": "snapshot"}
    for path in ("/v1/", "/v2", "/v1/snapshot", "/V1"):
        resp = ctx.post(body, ctx.admin_token, path=path, check_invariants=False)
        expect(resp.status in (400, 404, 405), "POST %s must be refused with 404 (or 405), got %s"
               % (path, resp.describe()))
    resp = ctx.get("/v1")
    expect(resp.status in (404, 405), "GET /v1 must be refused with 404 or 405, got %s" % resp.describe())


@check("T02", "Unknown operations fail with a JSON error and HTTP 400", spec="Errors")
def t02_unknown_op(ctx):
    """An authenticated request naming an unknown op fails with HTTP 400 and {ok:false, error, code}."""
    resp = ctx.call(ctx.admin_token, "no_such_operation_" + ctx.run_id)
    expect(resp.status == 400, "unknown op must be HTTP 400, got %s" % resp.describe())
    expect(isinstance(resp.json, dict) and resp.json.get("ok") is False and isinstance(resp.json.get("code"), str),
           "unknown op must return {ok:false,error,code}, got %s" % resp.describe())


@check("T03", "GET /health answers 200 {ok:true}", spec="Other routes")
def t03_health(ctx):
    """GET /health returns 200 with the JSON object {"ok": true} and needs no credentials."""
    resp = ctx.get("/health")
    expect(resp.status == 200 and isinstance(resp.json, dict) and resp.json.get("ok") is True,
           "GET /health must be 200 {ok:true}, got %s" % resp.describe())


@check("T04", "Missing or invalid bearer fails with 401 unauthorized", spec="Authentication")
def t04_unauthorized(ctx):
    """An op other than redeem without a valid bearer fails with HTTP 401 and code unauthorized."""
    ctx.err(None, "snapshot", "unauthorized")
    ctx.err("x" * 43, "snapshot", "unauthorized")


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
    parser.add_argument("--client-lib", help="a com8 lib/ directory whose client the C checks drive")
    parser.add_argument("--users", default="", help="comma-separated account handles the server accepts for "
                        "invitations, when it has a configured roster (or set BUS_CONFORMANCE_USERS)")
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
