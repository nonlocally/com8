#!/usr/bin/env python3
"""End-to-end bus payload encryption (issue #114).

Starts the reference broker on loopback behind a locally generated, verified TLS
certificate, with isolated state, and captures the broker's stdout and stderr.
Plaintext must exist only on the sending and receiving devices.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "lib"))

import bus  # noqa: E402
from bus_broker import Broker, MAX_MESSAGE, handler_factory  # noqa: E402

VECTORS = Path(__file__).resolve().parent / "fixtures" / "bus-e2ee-vectors.json"
E2EE_PREFIX = "e2ee1."
SUITE = "X25519-HKDF-SHA256-CHACHA20-HMAC-SHA256"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode(text + pad)


def canary_encodings(canary: str) -> list[bytes]:
    raw = canary.encode("utf-8")
    encodings = [
        raw,
        base64.b64encode(raw),
        base64.urlsafe_b64encode(raw).rstrip(b"="),
        raw.hex().encode("ascii"),
        raw.hex().upper().encode("ascii"),
    ]
    # JSON may escape nothing in this alphabet, but still search the UTF-8 form
    # inside a JSON string.
    encodings.append(json.dumps(canary).encode("utf-8"))
    return encodings


def blob_contains_canary(blob: bytes, canary: str) -> bool:
    return any(item in blob for item in canary_encodings(canary) if item)


def walk_files(root: Path):
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in (".", "..")]
        for name in filenames:
            yield Path(dirpath) / name


class Capture:
    def __init__(self):
        self.chunks = []
        self.lock = threading.Lock()

    def add(self, data: bytes):
        if not data:
            return
        with self.lock:
            self.chunks.append(bytes(data))

    def joined(self) -> bytes:
        with self.lock:
            return b"".join(self.chunks)


class TLSProxy(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, broker_host, broker_port, capture: Capture, context: ssl.SSLContext):
        self.broker_host = broker_host
        self.broker_port = broker_port
        self.capture = capture
        self.rewrite = None
        self.fail_snapshot = 0
        super().__init__(address, TLSProxyHandler)
        self.socket = context.wrap_socket(self.socket, server_side=True)


class TLSProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length) if length else b""
        self.server.capture.add(body)
        if getattr(self.server, "fail_snapshot", 0) and b'"op": "snapshot"' in body:
            self.server.fail_snapshot -= 1
            payload = b'{"ok":false,"error":"unavailable"}'
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            return
        conn = http.client.HTTPConnection(self.server.broker_host, self.server.broker_port, timeout=15)
        headers = {key: value for key, value in self.headers.items()
                   if key.lower() not in ("host", "content-length")}
        headers["Host"] = "%s:%d" % (self.server.broker_host, self.server.broker_port)
        headers["Content-Length"] = str(len(body))
        try:
            conn.request("POST", self.path, body=body, headers=headers)
            response = conn.getresponse()
            payload = response.read()
            if self.server.rewrite:
                payload = self.server.rewrite(payload)
            self.server.capture.add(payload)
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() in ("transfer-encoding", "connection"):
                    continue
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        finally:
            conn.close()

    def do_GET(self):
        self.do_POST()


def generate_cert(temp: Path):
    cert, key = temp / "cert.pem", temp / "key.pem"
    config = temp / "openssl.cnf"
    config.write_text("""[req]
prompt = no
distinguished_name = subject
x509_extensions = extensions
[subject]
CN = localhost
[extensions]
basicConstraints = critical,CA:TRUE
keyUsage = critical,digitalSignature,keyEncipherment,keyCertSign
extendedKeyUsage = serverAuth
subjectAltName = DNS:localhost,IP:127.0.0.1
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
""")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(key), "-out", str(cert), "-days", "1",
                    "-sha256", "-config", str(config)],
                   capture_output=True, check=True)
    return cert, key


class Hub:
    """Reference broker on loopback HTTP, published through verified TLS."""

    def __init__(self, temp: Path):
        self.temp = temp
        self.state = temp / "hub-state"
        self.state.mkdir()
        self.broker_dir = self.state / "bus" / "broker"
        self.capture = Capture()
        self.stdout_path = temp / "hub.stdout"
        self.stderr_path = temp / "hub.stderr"
        self.stdout = open(self.stdout_path, "wb")
        self.stderr = open(self.stderr_path, "wb")
        self.proc = None
        self.proxy = None
        env = dict(os.environ, COMM_STATE=str(self.state), PYTHONDONTWRITEBYTECODE="1")
        self.proc = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "lib" / "bus.py"), "__serve", "--port", "0"],
            stdout=self.stdout, stderr=self.stderr, env=env)
        try:
            self.broker_url = self._wait_url()
            self.broker_port = int(self.broker_url.rsplit(":", 1)[-1])
            cert, key = generate_cert(temp)
            self.cert = cert
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            self.proxy = TLSProxy(("127.0.0.1", 0), "127.0.0.1", self.broker_port, self.capture, context)
            self.thread = threading.Thread(target=self.proxy.serve_forever, daemon=True)
            self.thread.start()
            self.url = "https://127.0.0.1:%d" % self.proxy.server_address[1]
            token_path = self.broker_dir / "admin.token"
            deadline = time.time() + 5
            while time.time() < deadline and not token_path.is_file():
                time.sleep(0.05)
            token = token_path.read_text().strip()
            self.admin = {"url": self.url, "token": token, "local": False}
            self.client_context = ssl.create_default_context(cafile=str(self.cert))
        except Exception:
            self.close()
            raise

    def _wait_url(self):
        deadline = time.time() + 10
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("broker exited: %s" % self.stderr_path.read_text(errors="replace"))
            text = self.stdout_path.read_text(errors="replace").strip()
            if text.startswith("http://"):
                return text.splitlines()[0].strip()
            time.sleep(0.05)
        raise RuntimeError("broker did not publish its URL")

    def handle(self, token, op, **fields):
        body = json.dumps(dict(fields, op=op)).encode("utf-8")
        conn = http.client.HTTPSConnection("127.0.0.1", self.proxy.server_address[1],
                                           context=self.client_context, timeout=15)
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "Content-Length": str(len(body))}
        if token:
            headers["Authorization"] = "Bearer " + token
        try:
            conn.request("POST", "/v1", body=body, headers=headers)
            response = conn.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            return payload
        finally:
            conn.close()

    def close(self):
        if self.proxy is not None:
            try:
                self.proxy.shutdown()
                self.proxy.server_close()
            except Exception:
                pass
            self.proxy = None
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.stdout and not self.stdout.closed:
            self.stdout.close()
        if self.stderr and not self.stderr.closed:
            self.stderr.close()

    def captured_hub_bytes(self) -> bytes:
        blobs = [self.capture.joined(),
                 self.stdout_path.read_bytes() if self.stdout_path.exists() else b"",
                 self.stderr_path.read_bytes() if self.stderr_path.exists() else b""]
        for path in walk_files(self.broker_dir):
            try:
                blobs.append(path.read_bytes())
            except OSError:
                pass
        return b"".join(blobs)


class Device:
    def __init__(self, hub: Hub, label: str):
        self.hub = hub
        self.home = hub.temp / ("device-" + label + "-" + uuid.uuid4().hex[:6])
        self.home.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), COMM_STATE=str(self.home / "state"),
                        CLAUDE_CONFIG_DIR=str(self.home / ".claude"),
                        CODEX_HOME=str(self.home / ".codex"),
                        SSL_CERT_FILE=str(hub.cert),
                        PYTHONDONTWRITEBYTECODE="1")
        self.worker = None

    def cli(self, *args, ok=True, timeout=20):
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "lib" / "bus.py"), *args],
            capture_output=True, text=True, env=self.env, timeout=timeout)
        if ok and result.returncode != 0:
            raise AssertionError("cli %s failed: %s%s" % (args, result.stdout, result.stderr))
        if not ok and result.returncode == 0:
            raise AssertionError("cli %s unexpectedly succeeded: %s" % (args, result.stdout))
        return result

    def connect_admin(self):
        cfg_dir = Path(self.env["COMM_STATE"]) / "bus"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        bus.write_json(cfg_dir / "client.json", {
            "default": self.hub.url,
            "connections": {self.hub.url: {"url": self.hub.url, "token": self.hub.admin["token"]}},
        })

    def redeem(self, invite, device):
        result = self.hub.handle("", "redeem", invite=invite, device=device)
        if not result.get("ok"):
            raise AssertionError(result)
        cfg_dir = Path(self.env["COMM_STATE"]) / "bus"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        bus.write_json(cfg_dir / "client.json", {
            "default": self.hub.url,
            "connections": {self.hub.url: {"url": self.hub.url, "token": result["token"]}},
        })
        return result

    def register(self, name, bus_name):
        out = self.cli("register", "--kind", "mailbox", "--name", name, "--bus", bus_name)
        return json.loads(out.stdout)

    def start_worker(self):
        self.worker_err = self.home / "worker.stderr"
        self.worker_err_file = open(self.worker_err, "wb")
        self.worker = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "lib" / "bus.py"), "__worker"],
            stdout=subprocess.DEVNULL, stderr=self.worker_err_file, env=self.env)
        return self.worker

    def stop_worker(self):
        subprocess.run([sys.executable, "-B", str(ROOT / "lib" / "bus.py"), "stop"],
                       capture_output=True, env=self.env, timeout=15)
        if self.worker and self.worker.poll() is None:
            self.worker.terminate()
            try:
                self.worker.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.worker.kill()
        self.worker = None
        err = getattr(self, "worker_err_file", None)
        if err and not err.closed:
            err.close()

    def wait_message(self, name, timeout=12):
        result = self.cli("wait", name, "--timeout", str(timeout), "--json", timeout=timeout + 5)
        data = json.loads(result.stdout)
        return data


class BusE2EETest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="com8-e2ee-"))
        self.addCleanup(lambda: shutil.rmtree(self.temp, ignore_errors=True))
        self.hub = Hub(self.temp)
        self.addCleanup(self.hub.close)
        self.devices = []

    def device(self, label):
        device = Device(self.hub, label)
        self.devices.append(device)
        self.addCleanup(device.stop_worker)
        return device

    def prepare_bus(self, mode, bus_name="sealed"):
        admin = self.device("admin")
        admin.connect_admin()
        admin.cli("create", bus_name)
        admin.cli("encryption", bus_name, mode)
        invite_a = self.hub.handle(self.hub.admin["token"], "invite", bus=bus_name)
        invite_b = self.hub.handle(self.hub.admin["token"], "invite", bus=bus_name)
        invite_c = self.hub.handle(self.hub.admin["token"], "invite", bus=bus_name)
        self.assertTrue(invite_a.get("ok"), invite_a)
        alice = self.device("alice")
        bob = self.device("bob")
        carol = self.device("carol")
        alice.redeem(invite_a["invite"], "alice")
        bob.redeem(invite_b["invite"], "bob")
        carol.redeem(invite_c["invite"], "carol")
        a = alice.register("alice", bus_name)
        b = bob.register("bob", bus_name)
        c = carol.register("carol", bus_name)
        alice.start_worker()
        bob.start_worker()
        carol.start_worker()
        return admin, alice, bob, carol, a, b, c

    def test_e1_canary_never_reaches_the_hub_and_control_detects_plaintext(self):
        canary = "canary-" + secrets.token_hex(16)
        admin, alice, bob, carol, a, b, c = self.prepare_bus("require")
        sent = json.loads(alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", canary).stdout)
        delivered = bob.wait_message("bob")
        self.assertEqual(delivered["messages"][0]["message"], canary)
        hub_blob = self.hub.captured_hub_bytes()
        self.assertFalse(blob_contains_canary(hub_blob, canary),
                         "canary leaked to hub HTTP, storage, or logs")
        reply = "canary-" + secrets.token_hex(16)
        bob.cli("reply", sent["id"], "--from", "bob", "--", reply)
        back = alice.wait_message("alice")
        self.assertEqual(back["messages"][0]["message"], reply)
        hub_blob = self.hub.captured_hub_bytes()
        self.assertFalse(blob_contains_canary(hub_blob, reply),
                         "reply canary leaked to hub HTTP, storage, or logs")

        # Control: mode off must leave the canary visible in hub storage so the
        # scanner is proven to catch plaintext.
        control = "canary-" + secrets.token_hex(16)
        admin.cli("encryption", "sealed", "off")
        alice.cli("encryption-floor", "sealed", "off")
        bob.cli("encryption-floor", "sealed", "off")
        alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", control)
        bob.wait_message("bob")
        stored = b""
        for path in walk_files(self.hub.broker_dir):
            stored += path.read_bytes()
        self.assertTrue(blob_contains_canary(stored, control),
                        "control run failed: canary scanner did not find plaintext in hub storage")

    def test_e2_wrong_key_cannot_decrypt(self):
        canary = "canary-" + secrets.token_hex(16)
        admin, alice, bob, carol, a, b, c = self.prepare_bus("require")
        alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", canary)
        delivered = bob.wait_message("bob")
        self.assertEqual(delivered["messages"][0]["message"], canary)
        # Carol is a third agent and must not obtain B's plaintext from the hub.
        poll = self.hub.handle(
            json.loads((Path(carol.env["COMM_STATE"]) / "bus" / "client.json").read_text())
            ["connections"][self.hub.url]["token"],
            "poll", agent=c["id"])
        self.assertEqual(poll.get("messages") or [], [])
        # A device that knows B's agent id but not B's private key cannot decrypt.
        import bus_e2ee
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        envelope = db.execute("SELECT message FROM messages WHERE message LIKE 'e2ee1.%' ORDER BY created_at DESC LIMIT 1").fetchone()[0]
        arow = db.execute("SELECT signing_key FROM agents WHERE id=?", (a["id"],)).fetchone()
        db.close()
        self.assertTrue(envelope.startswith(E2EE_PREFIX))
        stolen_dir = self.temp / "stolen-keys"
        stolen_dir.mkdir()
        stolen_priv = stolen_dir / "x25519.pem"
        bus_e2ee.generate_x25519(stolen_priv)
        payload = bus_e2ee.parse_envelope(envelope)
        with self.assertRaises(bus_e2ee.E2EEError) as raised:
            bus_e2ee.open_sealed(
                envelope=envelope,
                recipient_enc_priv=stolen_priv,
                sender_signing_key=arow[0],
                bus=payload["bus"],
                recipient=payload["recipient"],
                sender=payload["sender"],
                sender_kid=payload["sid"],
                conversation=payload["conversation"],
                in_reply_to=payload["in_reply_to"],
            )
        self.assertEqual(raised.exception.reason, "ciphertext")
        logs = b""
        for device in (alice, bob, carol):
            path = getattr(device, "worker_err", None)
            if path and path.exists():
                logs += path.read_bytes()
        self.assertNotIn(canary.encode(), logs)

    def test_e3_tampering_is_refused_with_distinct_reasons(self):
        import bus_e2ee
        canary = "canary-" + secrets.token_hex(16)
        admin, alice, bob, carol, a, b, c = self.prepare_bus("require")
        sent = json.loads(alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", canary).stdout)
        bob.wait_message("bob")
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        row = db.execute("SELECT message, conversation, in_reply_to FROM messages WHERE id=?",
                         (sent["id"],)).fetchone()
        db.close()
        envelope_text = row[0]
        self.assertTrue(envelope_text.startswith(E2EE_PREFIX), envelope_text[:40])
        payload = json.loads(b64url_decode(envelope_text[len(E2EE_PREFIX):]))
        os.environ["COMM_STATE"] = bob.env["COMM_STATE"]
        record = None
        regs = json.loads((Path(bob.env["COMM_STATE"]) / "bus" / "registrations.json").read_text())
        record = next(iter(regs.values()))
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        arow = db.execute("SELECT encryption_key, signing_key FROM agents WHERE id=?", (a["id"],)).fetchone()
        db.close()
        bus_e2ee.pin_recipient(self.hub.url, a["id"], arow[0], arow[1])

        def refuse(mutator, expected):
            mutated = json.loads(json.dumps(payload))
            mutator(mutated)
            text = E2EE_PREFIX + b64url(json.dumps(mutated, sort_keys=True, separators=(",", ":")).encode())
            with self.assertRaises(bus.BusError) as raised:
                bus_e2ee.open_for_record(record, {
                    "id": sent["id"], "bus": "sealed", "target": b["id"],
                    "conversation_id": row[1], "in_reply_to": row[2],
                    "message": text, "sender": {"id": a["id"]},
                })
            self.assertIn(expected, str(raised.exception))

        def flip_ct(obj):
            raw = bytearray(b64url_decode(obj["ct"]))
            raw[0] ^= 0x01
            obj["ct"] = b64url(bytes(raw))

        def flip_enc(obj):
            raw = bytearray(b64url_decode(obj["enc"]))
            raw[0] ^= 0x01
            obj["enc"] = b64url(bytes(raw))

        def flip_sig(obj):
            raw = bytearray(b64url_decode(obj["sig"]))
            # Flip a byte inside the SSHSIG blob, not a trailing armor newline.
            idx = next(i for i, byte in enumerate(raw) if byte not in (10, 13, 32))
            raw[min(len(raw) - 2, idx + 40)] ^= 0x01
            obj["sig"] = b64url(bytes(raw))

        refuse(flip_ct, "ciphertext")
        refuse(flip_enc, "ciphertext")
        refuse(flip_sig, "signature")

        with self.assertRaises(bus.BusError) as raised:
            bus_e2ee.open_for_record(record, {
                "id": sent["id"], "bus": "other", "target": b["id"],
                "conversation_id": row[1], "in_reply_to": row[2],
                "message": envelope_text, "sender": {"id": a["id"]},
            })
        self.assertIn("bus", str(raised.exception))

        with self.assertRaises(bus.BusError) as raised:
            bus_e2ee.open_for_record(record, {
                "id": sent["id"], "bus": "sealed", "target": c["id"],
                "conversation_id": row[1], "in_reply_to": row[2],
                "message": envelope_text, "sender": {"id": a["id"]},
            })
        self.assertIn("recipient", str(raised.exception))

        reply = json.loads(bob.cli("reply", sent["id"], "--from", "bob", "--", "reply-for-tamper").stdout)
        alice.wait_message("alice")
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        reply_row = db.execute("SELECT message, conversation, in_reply_to FROM messages WHERE id=?",
                               (reply["id"],)).fetchone()
        brow = db.execute("SELECT encryption_key, signing_key FROM agents WHERE id=?", (b["id"],)).fetchone()
        db.close()
        os.environ["COMM_STATE"] = alice.env["COMM_STATE"]
        alice_regs = json.loads((Path(alice.env["COMM_STATE"]) / "bus" / "registrations.json").read_text())
        alice_record = next(iter(alice_regs.values()))
        bus_e2ee.pin_recipient(self.hub.url, b["id"], brow[0], brow[1])

        with self.assertRaises(bus.BusError) as raised:
            bus_e2ee.open_for_record(alice_record, {
                "id": reply["id"], "bus": "sealed", "target": a["id"],
                "conversation_id": "c_" + "0" * 32, "in_reply_to": reply_row[2],
                "message": reply_row[0], "sender": {"id": b["id"]},
            })
        self.assertIn("conversation", str(raised.exception))

        with self.assertRaises(bus.BusError) as raised:
            bus_e2ee.open_for_record(alice_record, {
                "id": reply["id"], "bus": "sealed", "target": a["id"],
                "conversation_id": reply_row[1], "in_reply_to": "m_" + "0" * 32,
                "message": reply_row[0], "sender": {"id": b["id"]},
            })
        self.assertIn("in_reply_to", str(raised.exception))

    def test_e4_plaintext_refused_on_require_bus(self):
        admin, alice, bob, carol, a, b, c = self.prepare_bus("require")
        token = json.loads((Path(alice.env["COMM_STATE"]) / "bus" / "client.json").read_text())
        token = token["connections"][self.hub.url]["token"]
        refused = self.hub.handle(token, "send", sender=a["id"], target=b["id"], bus="sealed",
                                  message="plaintext-not-allowed")
        self.assertFalse(refused.get("ok"), refused)
        self.assertRegex(refused.get("error", ""), re.compile("e2ee|envelope|encrypt", re.I))
        # A client that is handed plaintext must not deliver it as a normal message.
        os.environ["COMM_STATE"] = bob.env["COMM_STATE"]
        regs = json.loads((Path(bob.env["COMM_STATE"]) / "bus" / "registrations.json").read_text())
        record = next(iter(regs.values()))
        outcome = bus.deliver(record, {
            "id": "m_" + "a" * 32, "target": b["id"], "bus": "sealed",
            "message": "plaintext-not-allowed",
            "sender": {"id": a["id"], "name": "alice"},
            "conversation_id": "c_" + "b" * 32, "in_reply_to": None,
        })
        self.assertEqual(outcome[0], "failed")
        self.assertEqual(outcome[1], "undeliverable")

    def test_e5_transport_refuses_remote_http_and_allows_https_and_loopback(self):
        for bad in ("http://example.com", "http://localhost:1234", "http://8.8.8.8"):
            with self.assertRaises(bus.BusError):
                bus.validate_url(bad)
        self.assertEqual(bus.validate_url("http://127.0.0.1:9"), "http://127.0.0.1:9")
        self.assertEqual(bus.validate_url("http://[::1]:9"), "http://[::1]:9")
        self.assertTrue(self.hub.url.startswith("https://"))
        admin, alice, bob, carol, a, b, c = self.prepare_bus("require")
        sent = json.loads(alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", "ok-over-tls").stdout)
        self.assertTrue(sent.get("ok"))
        # An E2EE send over a non-HTTPS remote origin is refused before any request.
        with self.assertRaises(bus.BusError):
            bus.validate_url("http://bus.example")
        os.environ["COMM_STATE"] = alice.env["COMM_STATE"]
        with self.assertRaises(bus.BusError):
            import bus_e2ee
            bus_e2ee.assert_transport_for_e2ee("http://bus.example")

    def test_e6_key_substitution_after_pin_is_detected(self):
        canary = "canary-" + secrets.token_hex(16)
        admin, alice, bob, carol, a, b, c = self.prepare_bus("require")
        alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", canary)
        self.assertEqual(bob.wait_message("bob")["messages"][0]["message"], canary)
        import bus_e2ee
        os.environ["COMM_STATE"] = alice.env["COMM_STATE"]
        pins = bus_e2ee.load_pins(self.hub.url)
        self.assertIn(b["id"], pins)
        original = pins[b["id"]]["encryption_key"]
        # First contact: a device with no pin accepts the key the hub returns.
        self.assertTrue(original)
        swapped = b64url(secrets.token_bytes(32))
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        cols = [row[1] for row in db.execute("PRAGMA table_info(agents)")]
        self.assertIn("encryption_key", cols)
        db.execute("UPDATE agents SET encryption_key=? WHERE id=?", (swapped, b["id"]))
        db.commit()
        db.close()
        failed = alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", "second", ok=False)
        self.assertRegex(failed.stderr + failed.stdout, re.compile("pin|substitut|key", re.I))

    def test_e7_reply_retry_is_idempotent_on_identical_ciphertext(self):
        admin, alice, bob, carol, a, b, c = self.prepare_bus("require")
        sent = json.loads(alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", "please-reply").stdout)
        bob.wait_message("bob")
        first = json.loads(bob.cli("reply", sent["id"], "--from", "bob", "--request-id", "retry-1", "--", "same-bytes").stdout)
        second = json.loads(bob.cli("reply", sent["id"], "--from", "bob", "--request-id", "retry-1", "--", "same-bytes").stdout)
        self.assertEqual(first["id"], second["id"])
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        rows = db.execute("SELECT message FROM messages WHERE id=?", (first["id"],)).fetchall()
        db.close()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0][0].startswith(E2EE_PREFIX))
        token = json.loads((Path(bob.env["COMM_STATE"]) / "bus" / "client.json").read_text())
        token = token["connections"][self.hub.url]["token"]
        conflict = self.hub.handle(token, "reply", sender=b["id"], id=sent["id"],
                                   request_id="retry-1", message=E2EE_PREFIX + b64url(b'{"v":1,"ct":"different"}'))
        self.assertFalse(conflict.get("ok"), conflict)
        self.assertEqual(conflict.get("code"), "conflict")

    def test_e8_off_bus_is_unchanged_and_old_client_on_require_is_refused(self):
        admin, alice, bob, carol, a, b, c = self.prepare_bus("off", bus_name="plain")
        text = "legacy-plaintext-body"
        sent = json.loads(alice.cli("send", b["id"], "--bus", "plain", "--from", "alice", "--", text).stdout)
        delivered = bob.wait_message("bob")
        self.assertEqual(delivered["messages"][0]["message"], text)
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        stored = db.execute("SELECT message FROM messages WHERE id=?", (sent["id"],)).fetchone()[0]
        db.close()
        self.assertEqual(stored, text)
        admin.cli("encryption", "plain", "require")
        token = json.loads((Path(alice.env["COMM_STATE"]) / "bus" / "client.json").read_text())
        token = token["connections"][self.hub.url]["token"]
        refused = self.hub.handle(token, "send", sender=a["id"], target=b["id"], bus="plain",
                                  message="old-client-plaintext")
        self.assertFalse(refused.get("ok"), refused)
        self.assertRegex(refused.get("error", ""), re.compile("e2ee|envelope|encrypt", re.I))

    def test_e9_oversized_plaintext_is_refused_on_the_client(self):
        admin, alice, bob, carol, a, b, c = self.prepare_bus("require")
        import bus_e2ee
        limit = bus_e2ee.max_plaintext_bytes()
        self.assertLess(limit, MAX_MESSAGE)
        too_big = "x" * (limit + 1)
        failed = alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", too_big, ok=False)
        self.assertRegex(failed.stderr + failed.stdout, re.compile("too large|limit|oversized|encrypt", re.I))
        # Hub never saw a send of that body.
        self.assertFalse(blob_contains_canary(self.hub.capture.joined(), too_big[:64]))

    def test_known_answer_vectors(self):
        import bus_e2ee
        self.assertTrue(VECTORS.is_file(), "missing %s" % VECTORS)
        data = json.loads(VECTORS.read_text())
        self.assertEqual(data["suite"], SUITE)
        for case in data["cases"]:
            opened = bus_e2ee.open_vector(case)
            self.assertEqual(opened, case["plaintext"])
            sealed = bus_e2ee.seal_vector(case)
            self.assertEqual(sealed["ct"], case["ct"])
            self.assertEqual(sealed["mac"], case["mac"])

    def test_register_capability_and_existing_bus_defaults_off(self):
        admin = self.device("admin")
        admin.connect_admin()
        admin.cli("create", "legacy")
        invite = self.hub.handle(self.hub.admin["token"], "invite", bus="legacy")
        alice = self.device("alice")
        alice.redeem(invite["invite"], "alice")
        registered = alice.register("alice", "legacy")
        self.assertIn("encryption", registered)
        self.assertEqual(registered["encryption"]["mode"], "off")
        self.assertEqual(registered["encryption"]["protocol"], "e2ee1")
        admin.cli("encryption", "legacy", "require")
        again = alice.register("alice", "legacy")
        self.assertEqual(again["encryption"]["mode"], "require")
        self.assertTrue(again["encryption"].get("key_id"))

    def test_mailbox_refuses_bad_envelope_without_wedging_the_inbox(self):
        admin, alice, bob, carol, a, b, c = self.prepare_bus("require")
        alice.cli("send", c["id"], "--bus", "sealed", "--from", "alice", "--", "for-carol")
        carol.wait_message("carol")
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        stolen = db.execute("SELECT message FROM messages WHERE target=? ORDER BY created_at DESC LIMIT 1",
                            (c["id"],)).fetchone()[0]
        db.close()
        token = json.loads((Path(carol.env["COMM_STATE"]) / "bus" / "client.json").read_text())
        token = token["connections"][self.hub.url]["token"]
        moved = self.hub.handle(token, "send", sender=c["id"], target=b["id"], bus="sealed", message=stolen)
        self.assertTrue(moved.get("ok"), moved)
        canary = "canary-" + secrets.token_hex(16)
        alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", canary)
        delivered = bob.wait_message("bob", timeout=20)
        self.assertEqual(delivered["messages"][0]["message"], canary)
        receipt = self.hub.handle(token, "receipt", id=moved["id"])
        self.assertEqual(receipt.get("status"), "failed")
        self.assertEqual(receipt.get("detail"), "undeliverable")

        carol_regs = json.loads((Path(carol.env["COMM_STATE"]) / "bus" / "registrations.json").read_text())
        carol_reg = next(iter(carol_regs.values()))
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        published = db.execute("SELECT encryption_key, signing_key FROM agents WHERE id=?", (c["id"],)).fetchone()
        db.close()
        refused_key = self.hub.handle(
            token, "register", session_key=carol_reg["session_key"], name="carol", bus="sealed",
            encryption_key=published[0], signing_key="ssh-ed25519 abc")
        self.assertFalse(refused_key.get("ok"), refused_key)
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        db.execute("UPDATE agents SET signing_key=? WHERE id=?", ("ssh-ed25519 abc", c["id"]))
        db.commit()
        db.close()
        carol.cli("send", b["id"], "--bus", "sealed", "--from", "carol", "--", "bad-signing-key")
        follow = "canary-" + secrets.token_hex(16)
        alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", follow)
        delivered = bob.wait_message("bob", timeout=20)
        self.assertEqual(delivered["messages"][0]["message"], follow)

        admin.cli("encryption", "sealed", "off")
        malformed = self.hub.handle(token, "send", sender=c["id"], target=b["id"], bus="sealed",
                                    message="e2ee1." + b64url(b"{"))
        self.assertTrue(malformed.get("ok"), malformed)
        after_off = "canary-" + secrets.token_hex(16)
        alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", after_off)
        delivered = bob.wait_message("bob", timeout=20)
        self.assertEqual(delivered["messages"][0]["message"], after_off)
        receipt = self.hub.handle(token, "receipt", id=malformed["id"])
        self.assertEqual(receipt.get("status"), "failed")
        self.assertEqual(receipt.get("detail"), "undeliverable")

    def test_off_bus_delivers_e2ee_prefixed_plaintext(self):
        admin, alice, bob, carol, a, b, c = self.prepare_bus("off", bus_name="plain")
        text = "e2ee1.hello"
        token = json.loads((Path(alice.env["COMM_STATE"]) / "bus" / "client.json").read_text())
        token = token["connections"][self.hub.url]["token"]
        sent = self.hub.handle(token, "send", sender=a["id"], target=b["id"], bus="plain", message=text)
        self.assertTrue(sent.get("ok"), sent)
        delivered = bob.wait_message("bob")
        self.assertEqual(delivered["messages"][0]["message"], text)

    def test_lying_proxy_cannot_downgrade_require_to_plaintext(self):
        admin, alice, bob, carol, a, b, c = self.prepare_bus("require")
        canary = "canary-" + secrets.token_hex(16)
        alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", canary)
        self.assertEqual(bob.wait_message("bob")["messages"][0]["message"], canary)

        def rewrite(payload: bytes) -> bytes:
            return payload.replace(b'"encryption": "require"', b'"encryption": "off"').replace(
                b'"mode": "require"', b'"mode": "off"')

        self.hub.proxy.rewrite = rewrite
        second = "canary-" + secrets.token_hex(16)
        alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", second)
        self.assertFalse(blob_contains_canary(self.hub.capture.joined(), second))
        self.assertEqual(bob.wait_message("bob")["messages"][0]["message"], second)

        def forge(payload: bytes) -> bytes:
            payload = rewrite(payload)
            if b"e2ee1." in payload and b'"messages"' in payload:
                data = json.loads(payload.decode())
                for item in data.get("messages") or []:
                    item["message"] = "FORGED-by-gateway"
                return json.dumps(data).encode()
            return payload

        self.hub.proxy.rewrite = forge
        alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", "third-secret")
        timed = bob.cli("wait", "bob", "--timeout", "8", "--json", ok=False, timeout=15)
        self.assertNotIn("FORGED-by-gateway", timed.stdout + timed.stderr)

        self.hub.proxy.rewrite = None
        opened = "canary-" + secrets.token_hex(16)
        sent = json.loads(alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", opened).stdout)
        self.assertEqual(bob.wait_message("bob")["messages"][0]["message"], opened)

        def relabel_receipt(payload: bytes) -> bytes:
            if b'"messages"' not in payload and b'"conversation_id"' in payload and b'"status"' in payload:
                return payload.replace(b'"bus": "sealed"', b'"bus": "zzzzzz"')
            return payload

        self.hub.proxy.rewrite = relabel_receipt
        reply_canary = "canary-" + secrets.token_hex(16)
        bob.cli("reply", sent["id"], "--from", "bob", "--", reply_canary)
        self.assertFalse(blob_contains_canary(self.hub.capture.joined(), reply_canary))
        self.assertEqual(alice.wait_message("alice")["messages"][0]["message"], reply_canary)

        def relabel_delivery(payload: bytes) -> bytes:
            if b'"messages"' in payload:
                data = json.loads(payload.decode())
                for item in data.get("messages") or []:
                    item["message"] = "FORGED-by-gateway: wire the money"
                    item["bus"] = "general"
                return json.dumps(data).encode()
            return payload

        self.hub.proxy.rewrite = relabel_delivery
        alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", "fourth-secret")
        timed = bob.cli("wait", "bob", "--timeout", "8", "--json", ok=False, timeout=15)
        self.assertNotIn("FORGED-by-gateway", timed.stdout + timed.stderr)
        self.hub.proxy.rewrite = None

    def test_two_bus_reply_ignores_rewritten_receipt_without_inbox(self):
        admin, alice, bob, carol, a, b, c = self.prepare_bus("require")
        admin.cli("create", "plain2")
        admin.cli("encryption", "plain2", "off")
        invite = self.hub.handle(self.hub.admin["token"], "invite", bus="plain2")
        self.assertTrue(invite.get("ok"), invite)
        bob_token = json.loads((Path(bob.env["COMM_STATE"]) / "bus" / "client.json").read_text())
        bob_token = bob_token["connections"][self.hub.url]["token"]
        joined = self.hub.handle(bob_token, "redeem", invite=invite["invite"])
        self.assertTrue(joined.get("ok"), joined)
        bob.cli("register", "--kind", "mailbox", "--name", "bob", "--bus", "plain2")
        canary = "canary-" + secrets.token_hex(16)
        sent = json.loads(alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", canary).stdout)
        self.assertEqual(bob.wait_message("bob")["messages"][0]["message"], canary)
        # Claude and Codex agents have no mailbox inbox. Remove it so the reply
        # cannot fall back to an inbox row.
        for path in Path(bob.env["COMM_STATE"]).rglob("inbox.jsonl"):
            path.unlink()

        def relabel_receipt(payload: bytes) -> bytes:
            if b'"messages"' not in payload and b'"conversation_id"' in payload and b'"status"' in payload:
                return payload.replace(b'"bus": "sealed"', b'"bus": "plain2"')
            return payload

        self.hub.proxy.rewrite = relabel_receipt
        reply_canary = "canary-" + secrets.token_hex(16)
        bob.cli("reply", sent["id"], "--from", "bob", "--", reply_canary)
        self.assertFalse(blob_contains_canary(self.hub.capture.joined(), reply_canary))
        self.assertEqual(alice.wait_message("alice")["messages"][0]["message"], reply_canary)

        journal = Path(bob.env["COMM_STATE"]) / "bus" / "e2ee" / "delivered.json"
        if journal.exists():
            journal.unlink()
        second = "canary-" + secrets.token_hex(16)
        sent2 = json.loads(alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", second).stdout)
        self.assertEqual(bob.wait_message("bob")["messages"][0]["message"], second)
        for path in Path(bob.env["COMM_STATE"]).rglob("inbox.jsonl"):
            path.unlink()
        if journal.exists():
            journal.unlink()
        missing_canary = "canary-" + secrets.token_hex(16)
        refused = bob.cli("reply", sent2["id"], "--from", "bob", "--", missing_canary, ok=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("reply bus is not known locally", refused.stdout + refused.stderr)
        self.assertFalse(blob_contains_canary(self.hub.capture.joined(), missing_canary))
        self.hub.proxy.rewrite = None

    def test_transient_snapshot_error_retries_valid_envelope(self):
        admin, alice, bob, carol, a, b, c = self.prepare_bus("require")
        bob.stop_worker()
        canary = "canary-" + secrets.token_hex(16)
        alice.cli("send", b["id"], "--bus", "sealed", "--from", "alice", "--", canary)
        self.hub.proxy.fail_snapshot = 1
        bob.start_worker()
        # Polling leases the message before delivery asks for a snapshot, so
        # wait until the injected 503 has actually been served.
        deadline = time.time() + 15
        while time.time() < deadline and self.hub.proxy.fail_snapshot:
            time.sleep(0.1)
        self.assertEqual(self.hub.proxy.fail_snapshot, 0)
        time.sleep(0.5)
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        status, detail = db.execute(
            "SELECT status, detail FROM messages WHERE target=? ORDER BY created_at DESC LIMIT 1",
            (b["id"],)).fetchone()
        db.close()
        self.assertEqual(status, "leased")
        self.assertNotEqual(detail, "undeliverable")
        # The broker reoffers a leased mailbox message only after the lease ends.
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        db.execute("UPDATE messages SET lease_until=0 WHERE target=?", (b["id"],))
        db.commit()
        db.close()
        delivered = bob.wait_message("bob", timeout=20)
        self.assertEqual(delivered["messages"][0]["message"], canary)
        db = sqlite3.connect(str(self.hub.broker_dir / "bus.sqlite3"))
        status, detail = db.execute(
            "SELECT status, detail FROM messages WHERE target=? ORDER BY created_at DESC LIMIT 1",
            (b["id"],)).fetchone()
        db.close()
        self.assertEqual(status, "delivered")
        self.assertNotEqual(detail, "undeliverable")

    def test_off_bus_register_without_x25519_or_ssh_keygen(self):
        admin = self.device("admin")
        admin.connect_admin()
        admin.cli("create", "plain")
        invite = self.hub.handle(self.hub.admin["token"], "invite", bus="plain")
        alice = self.device("alice")
        alice.redeem(invite["invite"], "alice")
        fake = self.temp / "fakebin"
        fake.mkdir()
        openssl = fake / "openssl"
        openssl.write_text("#!/bin/sh\necho 'Algorithm X25519 not found' >&2\nexit 1\n")
        openssl.chmod(0o755)
        env = dict(alice.env, PATH=str(fake) + ":/usr/bin:/bin")
        # Hide a real ssh-keygen by putting an empty directory first and a stub that fails.
        stub = fake / "ssh-keygen"
        stub.write_text("#!/bin/sh\nexit 127\n")
        stub.chmod(0o755)
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "lib" / "bus.py"),
             "register", "--kind", "mailbox", "--name", "alice", "--bus", "plain"],
            capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    missing = [name for name in ("openssl", "ssh-keygen") if shutil.which(name) is None]
    if missing:
        print("UNQUALIFIED: missing %s" % ", ".join(missing), file=sys.stderr)
        sys.exit(127)
    unittest.main(verbosity=2)
