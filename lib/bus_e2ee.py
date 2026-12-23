#!/usr/bin/env python3
"""Bus payload E2EE: X25519 + HKDF-SHA256 + ChaCha20 + HMAC-SHA256, stdlib only.

OpenSSL's `enc` command does not support AEAD modes on OpenSSL 1.1.1 or 3.x, so
this module uses the openssl CLI for X25519 key generation and derivation and
for ChaCha20, HMAC-SHA256 for Encrypt-then-MAC integrity, and ssh-keygen for
Ed25519 sender signatures. HKDF is HMAC-SHA256 (RFC 5869). No Python package
beyond the standard library is required.

Hand-written X25519 or ChaCha20 is not used.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import time

PROTOCOL = "e2ee1"
PREFIX = PROTOCOL + "."
SUITE = "X25519-HKDF-SHA256-CHACHA20-HMAC-SHA256"
SIGN_NAMESPACE = "com8-bus-e2ee"
MAX_ENVELOPE = 32768
# Conservative plaintext ceiling after envelope overhead (keys, MAC, SSHSIG, base64).
MAX_PLAINTEXT = 20000
KEY_ID_LEN = 16
X25519_SPKI_PREFIX = bytes.fromhex("302a300506032b656e032100")
ED25519_RAW_LEN = 32

_OPENSSL = None
_KEY_TEXT = re.compile(r"^[A-Za-z0-9_-]{43}$")


class E2EEError(Exception):
    def __init__(self, message, reason="e2ee"):
        super().__init__(message)
        self.reason = reason


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or not text or re.search(r"[^A-Za-z0-9_-]", text):
        raise E2EEError("invalid envelope encoding", "malformed")
    pad = "=" * ((4 - len(text) % 4) % 4)
    try:
        raw = base64.urlsafe_b64decode(text + pad)
    except (ValueError, TypeError) as exc:
        raise E2EEError("invalid envelope encoding", "malformed") from exc
    if b64url(raw) != text:
        raise E2EEError("invalid envelope encoding", "malformed")
    return raw


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def key_id(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:KEY_ID_LEN]


def max_plaintext_bytes() -> int:
    return MAX_PLAINTEXT


def looks_like_envelope(message) -> bool:
    return isinstance(message, str) and message.startswith(PREFIX)


def find_openssl():
    global _OPENSSL
    if _OPENSSL:
        return _OPENSSL
    candidates = []
    which = shutil.which("openssl")
    if which:
        candidates.append(which)
    for extra in (
        "/opt/homebrew/opt/openssl@3/bin/openssl",
        "/usr/local/opt/openssl@3/bin/openssl",
        "/opt/homebrew/opt/openssl@1.1/bin/openssl",
        "/usr/local/opt/openssl@1.1/bin/openssl",
        "/opt/homebrew/opt/openssl/bin/openssl",
        "/usr/local/opt/openssl/bin/openssl",
        "/usr/bin/openssl",
    ):
        if extra not in candidates and os.path.isfile(extra) and os.access(extra, os.X_OK):
            candidates.append(extra)
    last_error = "openssl is required for bus E2EE"
    for path in candidates:
        try:
            probe = subprocess.run(
                [path, "genpkey", "-algorithm", "X25519", "-outform", "DER"],
                capture_output=True, timeout=10)
            derive_help = subprocess.run([path, "pkeyutl", "-help"], capture_output=True, timeout=10)
            chacha = subprocess.run([path, "enc", "-ciphers"], capture_output=True, timeout=10)
            blob = (derive_help.stdout + derive_help.stderr + chacha.stdout + chacha.stderr).decode("utf-8", "replace")
            if probe.returncode == 0 and probe.stdout and "-derive" in blob and "chacha20" in blob.lower():
                _OPENSSL = path
                return path
            last_error = "%s cannot do X25519 derive and ChaCha20" % path
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_error = str(exc)
    raise E2EEError(last_error, "openssl")


def _run(args, input_bytes=None, timeout=15):
    result = subprocess.run(args, input=input_bytes, capture_output=True, timeout=timeout)
    if result.returncode != 0:
        err = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
        raise E2EEError("openssl failed: %s" % err[:200], "openssl")
    return result.stdout


def _write_private(path: Path, data: bytes, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, staging = tempfile.mkstemp(prefix=".e2ee-", dir=str(path.parent))
    try:
        os.write(fd, data)
        os.fchmod(fd, mode)
        os.close(fd)
        fd = None
        os.replace(staging, path)
    finally:
        if fd is not None:
            os.close(fd)
        if os.path.exists(staging):
            os.unlink(staging)


def generate_x25519(path: Path):
    openssl = find_openssl()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _run([openssl, "genpkey", "-algorithm", "X25519", "-out", str(path)])
    os.chmod(path, 0o600)


def x25519_public_raw(private_pem: Path) -> bytes:
    openssl = find_openssl()
    der = _run([openssl, "pkey", "-in", str(private_pem), "-pubout", "-outform", "DER"])
    if len(der) < 32:
        raise E2EEError("invalid X25519 public key", "openssl")
    return der[-32:]


def x25519_public_pem(raw: bytes) -> bytes:
    if len(raw) != 32:
        raise E2EEError("invalid X25519 public key", "malformed")
    der = X25519_SPKI_PREFIX + raw
    b64 = base64.encodebytes(der).decode("ascii")
    return ("-----BEGIN PUBLIC KEY-----\n" + b64 + "-----END PUBLIC KEY-----\n").encode("ascii")


def x25519_derive(private_pem: Path, peer_raw: bytes) -> bytes:
    openssl = find_openssl()
    with tempfile.TemporaryDirectory(prefix="com8-e2ee-") as temp:
        peer = Path(temp) / "peer.pem"
        peer.write_bytes(x25519_public_pem(peer_raw))
        shared = _run([openssl, "pkeyutl", "-derive", "-inkey", str(private_pem),
                       "-peerkey", str(peer)])
    if len(shared) != 32 or shared == b"\x00" * 32:
        raise E2EEError("X25519 derivation failed", "decrypt")
    return shared


def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    if not salt:
        salt = b"\x00" * 32
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out = b""
    block = b""
    counter = 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


def chacha20(key: bytes, nonce: bytes, data: bytes) -> bytes:
    if len(key) != 32 or len(nonce) != 16:
        raise E2EEError("invalid ChaCha20 parameters", "openssl")
    openssl = find_openssl()
    return _run([openssl, "enc", "-chacha20", "-K", key.hex(), "-iv", nonce.hex(),
                 "-nosalt"], input_bytes=data)


def ensure_signing_key(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_file() and Path(str(path) + ".pub").is_file():
        os.chmod(path, 0o600)
        return
    if shutil.which("ssh-keygen") is None:
        raise E2EEError("ssh-keygen is required for bus E2EE signatures", "ssh-keygen")
    if path.exists():
        path.unlink()
    pub = Path(str(path) + ".pub")
    if pub.exists():
        pub.unlink()
    result = subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-N", "", "-q", "-f", str(path), "-C", "com8-bus-e2ee"],
        capture_output=True, timeout=15)
    if result.returncode != 0:
        raise E2EEError("ssh-keygen could not create an Ed25519 key", "ssh-keygen")
    os.chmod(path, 0o600)


def signing_public_openssh(path: Path) -> str:
    text = Path(str(path) + ".pub").read_text().strip()
    parts = text.split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise E2EEError("invalid Ed25519 public key", "signature")
    return parts[0] + " " + parts[1]


def signing_public_raw_from_openssh(text: str) -> bytes:
    parts = text.split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise E2EEError("invalid Ed25519 public key", "signature")
    try:
        blob = base64.b64decode(parts[1])
    except (ValueError, TypeError) as exc:
        raise E2EEError("invalid Ed25519 public key", "signature") from exc
    if len(blob) < 32:
        raise E2EEError("invalid Ed25519 public key", "signature")
    return blob[-32:]


def signing_public_raw(path: Path) -> bytes:
    return signing_public_raw_from_openssh(signing_public_openssh(path))


def ssh_sign(private_key: Path, payload: bytes) -> bytes:
    with tempfile.TemporaryDirectory(prefix="com8-e2ee-sign-") as temp:
        body = Path(temp) / "body"
        body.write_bytes(payload)
        result = subprocess.run(
            ["ssh-keygen", "-Y", "sign", "-f", str(private_key), "-n", SIGN_NAMESPACE, str(body)],
            capture_output=True, timeout=15)
        if result.returncode != 0:
            raise E2EEError("ssh-keygen sign failed", "signature")
        return Path(str(body) + ".sig").read_bytes()


def _ssh_str(blob: bytes, offset: int):
    if offset + 4 > len(blob):
        raise E2EEError("envelope signature verification failed", "signature")
    size = int.from_bytes(blob[offset:offset + 4], "big")
    offset += 4
    if offset + size > len(blob):
        raise E2EEError("envelope signature verification failed", "signature")
    return blob[offset:offset + size], offset + size


def _parse_sshsig(armored: bytes):
    text = armored.decode("ascii")
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("-----")]
    raw = base64.b64decode("".join(lines))
    if not raw.startswith(b"SSHSIG"):
        raise E2EEError("envelope signature verification failed", "signature")
    offset = 6
    if offset + 4 > len(raw):
        raise E2EEError("envelope signature verification failed", "signature")
    version = int.from_bytes(raw[offset:offset + 4], "big")
    offset += 4
    if version != 1:
        raise E2EEError("envelope signature verification failed", "signature")
    pub, offset = _ssh_str(raw, offset)
    namespace, offset = _ssh_str(raw, offset)
    reserved, offset = _ssh_str(raw, offset)
    hash_alg, offset = _ssh_str(raw, offset)
    sig, offset = _ssh_str(raw, offset)
    if offset != len(raw) or namespace.decode("ascii") != SIGN_NAMESPACE:
        raise E2EEError("envelope signature verification failed", "signature")
    if hash_alg.decode("ascii") not in ("sha256", "sha512"):
        raise E2EEError("envelope signature verification failed", "signature")
    key_type, off = _ssh_str(pub, 0)
    key_raw, off = _ssh_str(pub, off)
    if key_type != b"ssh-ed25519" or len(key_raw) != 32 or off != len(pub):
        raise E2EEError("envelope signature verification failed", "signature")
    sig_type, off = _ssh_str(sig, 0)
    sig_raw, off = _ssh_str(sig, off)
    if sig_type != b"ssh-ed25519" or len(sig_raw) != 64 or off != len(sig):
        raise E2EEError("envelope signature verification failed", "signature")
    return key_raw, hash_alg.decode("ascii"), sig_raw, namespace, reserved


def ssh_verify(public_openssh: str, payload: bytes, signature: bytes) -> bool:
    try:
        import ed25519_verify
        key_raw, hash_alg, sig_raw, namespace, reserved = _parse_sshsig(signature)
        expected = public_openssh.split()
        if len(expected) < 2:
            return False
        pub_blob = base64.b64decode(expected[1])
        pub_type, off = _ssh_str(pub_blob, 0)
        pub_raw, off = _ssh_str(pub_blob, off)
        if pub_raw != key_raw:
            return False
        digest = hashlib.sha512(payload).digest() if hash_alg == "sha512" else hashlib.sha256(payload).digest()

        def ssh_string(data: bytes) -> bytes:
            return len(data).to_bytes(4, "big") + data

        signed = (b"SSHSIG" + ssh_string(namespace) + ssh_string(reserved) +
                  ssh_string(hash_alg.encode("ascii")) + ssh_string(digest))
        loaded = ed25519_verify.load_public_key(b64url(key_raw))
        return bool(ed25519_verify.verify(loaded, signed, sig_raw))
    except Exception:
        return False


def keys_dir(state_root: Path, hub: str) -> Path:
    digest = hashlib.sha256(hub.encode("utf-8")).hexdigest()[:16]
    path = Path(state_root) / "e2ee" / digest
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def agent_key_dir(state_root: Path, hub: str, agent_id: str) -> Path:
    path = keys_dir(state_root, hub) / agent_id
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def ensure_agent_keys(state_root: Path, hub: str, agent_id: str):
    directory = agent_key_dir(state_root, hub, agent_id)
    enc = directory / "x25519.pem"
    sig = directory / "ed25519"
    if not enc.is_file():
        generate_x25519(enc)
    ensure_signing_key(sig)
    enc_pub = x25519_public_raw(enc)
    sig_pub = signing_public_raw(sig)
    return {
        "encryption_private": enc,
        "signing_private": sig,
        "encryption_key": b64url(enc_pub),
        "signing_key": signing_public_openssh(sig),
        "encryption_kid": key_id(enc_pub),
        "signing_kid": key_id(sig_pub),
    }


def _floor_path(hub: str, state_root: Path | None = None) -> Path:
    if state_root is None:
        from bus import state_dir
        state_root = state_dir()
    return keys_dir(state_root, hub) / "floors.json"


def load_floors(hub: str, state_root: Path | None = None) -> dict:
    path = _floor_path(hub, state_root)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def note_require(hub: str, bus: str, state_root: Path | None = None):
    floors = load_floors(hub, state_root)
    if floors.get(bus) == "require":
        return
    floors[bus] = "require"
    _write_private(_floor_path(hub, state_root), json.dumps(floors, sort_keys=True, indent=2).encode() + b"\n")


def floor_require(hub: str, bus: str, state_root: Path | None = None) -> bool:
    return load_floors(hub, state_root).get(bus) == "require"


def any_floor(hub: str, state_root: Path | None = None) -> bool:
    return any(mode == "require" for mode in load_floors(hub, state_root).values())


def floor_cleared(hub: str, bus: str, state_root: Path | None = None) -> bool:
    return load_floors(hub, state_root).get(bus) == "off"


def clear_floor(hub: str, bus: str, state_root: Path | None = None):
    floors = load_floors(hub, state_root)
    floors[bus] = "off"
    _write_private(_floor_path(hub, state_root), json.dumps(floors, sort_keys=True, indent=2).encode() + b"\n")


def load_pins(hub: str, state_root: Path | None = None) -> dict:
    if state_root is None:
        from bus import state_dir
        state_root = state_dir()
    path = keys_dir(state_root, hub) / "pins.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_pins(hub: str, pins: dict, state_root: Path | None = None):
    if state_root is None:
        from bus import state_dir
        state_root = state_dir()
    path = keys_dir(state_root, hub) / "pins.json"
    _write_private(path, json.dumps(pins, sort_keys=True, indent=2).encode("utf-8") + b"\n")


def pin_recipient(hub: str, agent_id: str, encryption_key: str, signing_key: str, state_root: Path | None = None):
    raw = b64url_decode(encryption_key)
    if len(raw) != 32:
        raise E2EEError("invalid encryption key", "malformed")
    signing_public_raw_from_openssh(signing_key)
    pins = load_pins(hub, state_root)
    current = pins.get(agent_id)
    incoming = {"encryption_key": encryption_key, "signing_key": signing_key}
    if current is None:
        pins[agent_id] = incoming
        save_pins(hub, pins, state_root)
        return incoming
    if current.get("encryption_key") != encryption_key or current.get("signing_key") != signing_key:
        raise E2EEError("pinned recipient key does not match; possible key substitution", "key_substitution")
    return current


def aad_object(*, bus, recipient, sender, sender_kid, conversation, in_reply_to):
    return {
        "v": 1,
        "suite": SUITE,
        "bus": bus,
        "recipient": recipient,
        "sender": sender,
        "sender_kid": sender_kid,
        "conversation": conversation,
        "in_reply_to": in_reply_to,
    }


def _mac(mac_key: bytes, aad: bytes, nonce: bytes, ciphertext: bytes) -> bytes:
    return hmac.new(mac_key, b"com8-e2ee1-mac" + aad + nonce + ciphertext, hashlib.sha256).digest()


def seal(*, plaintext: str, recipient_enc_raw: bytes, sender_enc_priv: Path, sender_sig_priv: Path,
         sender_kid: str, recipient_kid: str, bus: str, recipient: str, sender: str,
         conversation, in_reply_to, nonce: bytes | None = None, ephemeral_priv: Path | None = None):
    if not isinstance(plaintext, str) or not plaintext.strip() or "\x00" in plaintext:
        raise E2EEError("empty message", "invalid")
    raw_plain = plaintext.encode("utf-8")
    if len(raw_plain) > MAX_PLAINTEXT:
        raise E2EEError("plaintext is too large for an e2ee1 envelope (limit %d UTF-8 bytes)" % MAX_PLAINTEXT,
                        "too_large")
    aad = canonical(aad_object(bus=bus, recipient=recipient, sender=sender, sender_kid=sender_kid,
                               conversation=conversation, in_reply_to=in_reply_to))
    cleanup = None
    if ephemeral_priv is None:
        cleanup = tempfile.TemporaryDirectory(prefix="com8-e2ee-eph-")
        ephemeral_priv = Path(cleanup.name) / "eph.pem"
        generate_x25519(ephemeral_priv)
    try:
        eph_pub = x25519_public_raw(ephemeral_priv)
        shared = x25519_derive(ephemeral_priv, recipient_enc_raw)
        okm = hkdf_sha256(shared, b"com8-e2ee1-salt", aad + eph_pub, 64)
        enc_key, mac_key = okm[:32], okm[32:]
        if nonce is None:
            nonce = secrets.token_bytes(16)
        if len(nonce) != 16:
            raise E2EEError("invalid nonce", "malformed")
        ciphertext = chacha20(enc_key, nonce, raw_plain)
        mac = _mac(mac_key, aad, nonce, ciphertext)
        body = {
            "v": 1,
            "suite": SUITE,
            "enc": b64url(eph_pub),
            "kid": recipient_kid,
            "sid": sender_kid,
            "n": b64url(nonce),
            "ct": b64url(ciphertext),
            "mac": b64url(mac),
            "bus": bus,
            "recipient": recipient,
            "sender": sender,
            "conversation": conversation,
            "in_reply_to": in_reply_to,
        }
        signed = canonical(body)
        signature = ssh_sign(sender_sig_priv, signed)
        body["sig"] = b64url(signature)
        envelope = PREFIX + b64url(canonical(body))
        if len(envelope.encode("utf-8")) > MAX_ENVELOPE:
            raise E2EEError("plaintext is too large for an e2ee1 envelope (limit %d UTF-8 bytes)" % MAX_PLAINTEXT,
                            "too_large")
        return envelope
    finally:
        if cleanup is not None:
            cleanup.cleanup()


def parse_envelope(message: str) -> dict:
    if not looks_like_envelope(message):
        raise E2EEError("message is not an e2ee1 envelope", "plaintext")
    try:
        payload = json.loads(b64url_decode(message[len(PREFIX):]).decode("ascii"))
    except E2EEError:
        raise
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise E2EEError("malformed e2ee1 envelope", "malformed") from exc
    if not isinstance(payload, dict):
        raise E2EEError("malformed e2ee1 envelope", "malformed")
    required = ("v", "suite", "enc", "kid", "sid", "n", "ct", "mac", "sig",
                "bus", "recipient", "sender", "conversation", "in_reply_to")
    if any(key not in payload for key in required):
        raise E2EEError("malformed e2ee1 envelope", "malformed")
    if payload.get("v") != 1 or payload.get("suite") != SUITE:
        raise E2EEError("unsupported e2ee1 envelope", "malformed")
    return payload


def well_formed_envelope(message) -> bool:
    try:
        payload = parse_envelope(message)
        for field in ("enc", "n", "ct", "mac", "sig"):
            b64url_decode(payload[field])
        return True
    except (E2EEError, ValueError, UnicodeError, json.JSONDecodeError):
        return False


def open_sealed(*, envelope: str, recipient_enc_priv: Path, sender_signing_key: str,
                bus: str, recipient: str, sender: str, sender_kid: str,
                conversation, in_reply_to, expected_kid: str | None = None) -> str:
    payload = parse_envelope(envelope)
    if payload.get("bus") != bus:
        raise E2EEError("envelope bus mismatch", "bus")
    if payload.get("recipient") != recipient:
        raise E2EEError("envelope recipient mismatch", "recipient")
    if payload.get("conversation") != conversation:
        raise E2EEError("envelope conversation mismatch", "conversation")
    if payload.get("in_reply_to") != in_reply_to:
        raise E2EEError("envelope in_reply_to mismatch", "in_reply_to")
    if payload.get("sender") != sender:
        raise E2EEError("envelope sender mismatch", "signature")
    if expected_kid and payload.get("kid") != expected_kid:
        raise E2EEError("envelope recipient key id does not match", "recipient")
    if payload.get("sid") != sender_kid:
        raise E2EEError("envelope sender key id does not match", "signature")
    body = {key: payload[key] for key in payload if key != "sig"}
    try:
        signature = b64url_decode(payload["sig"])
    except E2EEError as exc:
        raise E2EEError("envelope signature verification failed", "signature") from exc
    try:
        eph_pub = b64url_decode(payload["enc"])
        nonce = b64url_decode(payload["n"])
        ciphertext = b64url_decode(payload["ct"])
        mac = b64url_decode(payload["mac"])
    except E2EEError as exc:
        raise E2EEError("malformed e2ee1 envelope", "malformed") from exc
    if len(eph_pub) != 32:
        raise E2EEError("envelope ephemeral key rejected", "ephemeral")
    if len(nonce) != 16 or len(mac) != 32:
        raise E2EEError("malformed e2ee1 envelope", "malformed")
    aad = canonical(aad_object(bus=bus, recipient=recipient, sender=sender, sender_kid=sender_kid,
                               conversation=conversation, in_reply_to=in_reply_to))
    try:
        shared = x25519_derive(recipient_enc_priv, eph_pub)
    except E2EEError as exc:
        raise E2EEError("envelope ephemeral key rejected", "ephemeral") from exc
    okm = hkdf_sha256(shared, b"com8-e2ee1-salt", aad + eph_pub, 64)
    enc_key, mac_key = okm[:32], okm[32:]
    expected = _mac(mac_key, aad, nonce, ciphertext)
    if not hmac.compare_digest(expected, mac):
        raise E2EEError("envelope authentication failed", "ciphertext")
    if not ssh_verify(sender_signing_key, canonical(body), signature):
        raise E2EEError("envelope signature verification failed", "signature")
    try:
        plain = chacha20(enc_key, nonce, ciphertext).decode("utf-8")
    except (E2EEError, UnicodeError) as exc:
        raise E2EEError("envelope decryption failed", "decrypt") from exc
    return plain


def open_envelope(envelope, recipient_private, recipient_id, bus, **kwargs):
    path = Path(recipient_private)
    if not path.is_file():
        raise E2EEError("recipient private key is not available", "decrypt")
    return open_sealed(envelope=envelope, recipient_enc_priv=path,
                       sender_signing_key=kwargs["sender_signing_key"],
                       bus=bus, recipient=recipient_id, sender=kwargs["sender"],
                       sender_kid=kwargs["sender_kid"],
                       conversation=kwargs.get("conversation"),
                       in_reply_to=kwargs.get("in_reply_to"))


def _record_hub(record):
    return record.get("url") or ""


def open_for_record(record, envelope):
    from bus import BusError, state_dir
    message = envelope.get("message")
    hub = _record_hub(record)
    bus_name = envelope.get("bus") or ""
    recipient = envelope.get("target") or record.get("id")
    sender = (envelope.get("sender") or {}).get("id")
    in_reply_to = envelope.get("in_reply_to")
    conversation = envelope.get("conversation_id") if in_reply_to else None
    if record.get("id") and recipient and record["id"] != recipient:
        raise BusError("e2ee recipient mismatch", "recipient")
    if not looks_like_envelope(message):
        raise BusError("encrypted bus refused a plaintext or malformed envelope", "plaintext")
    try:
        payload = parse_envelope(message)
    except E2EEError as exc:
        raise BusError("encrypted bus refused a plaintext or malformed envelope", "malformed") from exc
    pins = load_pins(hub)
    sender_pin = pins.get(sender) if sender else None
    if sender_pin is None:
        raise BusError("sender signing key is not pinned", "signature")
    try:
        pinned_raw = signing_public_raw_from_openssh(sender_pin["signing_key"])
        if payload.get("sid") != key_id(pinned_raw):
            raise E2EEError("envelope sender key id does not match", "signature")
    except E2EEError as exc:
        raise BusError("e2ee signature verification failed", "signature") from exc
    keys = ensure_agent_keys(state_dir(), hub, record["id"])
    try:
        if envelope.get("bus") != payload.get("bus"):
            raise E2EEError("envelope bus mismatch", "bus")
        if sender and payload.get("sender") != sender:
            raise E2EEError("envelope sender mismatch", "signature")
        if recipient and payload.get("recipient") != recipient:
            raise E2EEError("envelope recipient mismatch", "recipient")
        if payload.get("conversation") != conversation:
            raise E2EEError("envelope conversation mismatch", "conversation")
        if payload.get("in_reply_to") != in_reply_to:
            raise E2EEError("envelope in_reply_to mismatch", "in_reply_to")
        return open_sealed(
            envelope=message,
            recipient_enc_priv=keys["encryption_private"],
            sender_signing_key=sender_pin["signing_key"],
            bus=payload.get("bus"),
            recipient=payload.get("recipient"),
            sender=payload.get("sender"),
            sender_kid=payload.get("sid"),
            conversation=payload.get("conversation"),
            in_reply_to=payload.get("in_reply_to"),
            expected_kid=keys["encryption_kid"],
        )
    except E2EEError as exc:
        reason = exc.reason
        messages = {
            "ciphertext": "e2ee ciphertext authentication failed",
            "ephemeral": "e2ee ephemeral key rejected",
            "signature": "e2ee signature verification failed",
            "recipient": "e2ee recipient mismatch",
            "bus": "e2ee bus mismatch",
            "conversation": "e2ee conversation mismatch",
            "in_reply_to": "e2ee in_reply_to mismatch",
            "decrypt": "e2ee decryption failed",
        }
        raise BusError(messages.get(reason, "e2ee delivery refused (%s)" % reason), reason) from exc


def retry_path(state_root: Path) -> Path:
    path = Path(state_root) / "e2ee"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path / "retry.json"


def load_retry(state_root: Path, key: str):
    path = retry_path(state_root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    row = data.get(key) if isinstance(data, dict) else None
    if not isinstance(row, dict):
        return None
    if row.get("expires", 0) < time.time():
        return None
    return row


def save_retry(state_root: Path, key: str, envelope: str, plaintext: str):
    path = retry_path(state_root)
    try:
        data = json.loads(path.read_text()) if path.is_file() else {}
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data[key] = {"envelope": envelope, "plaintext": plaintext, "expires": time.time() + 3600}
    _write_private(path, json.dumps(data).encode("utf-8"))


def assert_transport_for_e2ee(url: str):
    from bus import BusError, validate_url
    try:
        validate_url(url)
    except BusError:
        raise
    if url.startswith("http://") and not (url.startswith("http://127.0.0.1") or url.startswith("http://[::1]")):
        raise BusError("E2EE send requires HTTPS for a remote hub", "forbidden")


def seal_vector(case: dict) -> dict:
    with tempfile.TemporaryDirectory(prefix="com8-e2ee-vec-") as temp:
        recip = Path(temp) / "recip.pem"
        eph = Path(temp) / "eph.pem"
        sign = Path(temp) / "sign"
        recip.write_text(case["recipient_private_pem"])
        eph.write_text(case["ephemeral_private_pem"])
        sign.write_text(case["sender_signing_private"])
        Path(str(sign) + ".pub").write_text(case["sender_signing_public"] + "\n")
        os.chmod(sign, 0o600)
        envelope = seal(
            plaintext=case["plaintext"],
            recipient_enc_raw=b64url_decode(case["recipient_public"]),
            sender_enc_priv=eph,
            sender_sig_priv=sign,
            sender_kid=case["sender_kid"],
            recipient_kid=case["recipient_kid"],
            bus=case["bus"],
            recipient=case["recipient"],
            sender=case["sender"],
            conversation=case.get("conversation"),
            in_reply_to=case.get("in_reply_to"),
            nonce=b64url_decode(case["nonce"]),
            ephemeral_priv=eph,
        )
        payload = parse_envelope(envelope)
        return {"envelope": envelope, "ct": payload["ct"], "mac": payload["mac"]}


def open_vector(case: dict) -> str:
    with tempfile.TemporaryDirectory(prefix="com8-e2ee-vec-") as temp:
        recip = Path(temp) / "recip.pem"
        recip.write_text(case["recipient_private_pem"])
        return open_sealed(
            envelope=case["envelope"],
            recipient_enc_priv=recip,
            sender_signing_key=case["sender_signing_public"],
            bus=case["bus"],
            recipient=case["recipient"],
            sender=case["sender"],
            sender_kid=case["sender_kid"],
            conversation=case.get("conversation"),
            in_reply_to=case.get("in_reply_to"),
            expected_kid=case["recipient_kid"],
        )


def _pem_private_x25519(raw: bytes) -> bytes:
    if len(raw) != 32:
        raise E2EEError("invalid X25519 private key", "malformed")
    # PKCS#8 for X25519: 302e020100300506032b656e04220420 + raw
    der = bytes.fromhex("302e020100300506032b656e04220420") + raw
    b64 = base64.encodebytes(der).decode("ascii")
    return ("-----BEGIN PRIVATE KEY-----\n" + b64 + "-----END PRIVATE KEY-----\n").encode("ascii")


def _openssh_ed25519_blob(raw_pub: bytes) -> bytes:
    def ssh_str(data: bytes) -> bytes:
        return len(data).to_bytes(4, "big") + data
    return ssh_str(b"ssh-ed25519") + ssh_str(raw_pub)


def _write_openssh_ed25519(path: Path, raw_priv: bytes, raw_pub: bytes):
    # Use ssh-keygen to create a real key, then... we cannot inject raw scalars
    # portably. Vector sealing uses the stored OpenSSH private key file instead.
    raise E2EEError("vector sealing expects OpenSSH key files", "vector")
