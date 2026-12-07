#!/usr/bin/env python3
"""Agent signatures on bus messages (stdlib only). See docs/BUS-SIGNING.md.

A device credential says which installation sent a message. It cannot say
which of that installation's agents wrote it, and the hub has to be trusted
for both. Here every agent holds an Ed25519 key of its own and signs an
envelope that names the agent, the bus, the recipient, the conversation and
the body. The hub verifies it when it accepts the message; the receiving
device verifies it again against a key it pinned itself, so a hub alone
cannot write as an agent.

Nothing here opens a network connection or a database. Verification is the
repository's own RFC 8032 verifier (ed25519_verify). Making a key and signing
are OpenSSH's (`ssh-keygen`, which the durable identity already requires): no
secret scalar is ever handled by this file, and no arithmetic on one is done
in Python, where it could not run in constant time.

The signature is plain Ed25519 over an exactly defined byte string, so an
implementation that has no ssh-keygen signs and verifies the same messages
with any Ed25519 library: Ed25519(key, signing_input(namespace, canonical(e))).
"""
import base64
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import uuid

import ed25519_verify

__all__ = ["PROTOCOL", "MODES", "DEFAULT_MODE", "LEGACY_MODE", "Refused", "agent_uuid", "key_id", "file_key_id",
           "body_digest", "canonical", "envelope", "signing_input", "generate_key", "public_key",
           "sign", "sign_envelope", "verify_envelope", "check_fresh", "check_key", "mode",
           "strictest", "decide", "rotation", "sign_rotation", "verify_rotation", "resolve_pin",
           "label", "MESSAGE_NAMESPACE", "ROTATION_NAMESPACE", "INGEST_PAST", "INGEST_FUTURE"]

PROTOCOL = "agent-signature/ed25519-v1"
# One namespace per kind of statement: a signature made for one never verifies
# as the other, whatever the bytes say.
MESSAGE_NAMESPACE = "com8-bus-message-v1"
ROTATION_NAMESPACE = "com8-bus-key-rotation-v1"
MODES = ("off", "warn", "require")
# A bus made by a hub that signs requires signatures. A bus that already
# existed when its hub learned to sign is `warn` until its owner raises it.
DEFAULT_MODE = "require"
LEGACY_MODE = "warn"
# A hub accepts a message whose sent_at is within this many seconds of its own
# clock, and remembers the nonce for as long as the message could be accepted.
INGEST_PAST = 300
INGEST_FUTURE = 300
MAX_ROTATIONS = 16

ENVELOPE_FIELDS = frozenset(("v", "agent_uuid", "agent_name", "bus", "recipient", "conversation",
                             "in_reply_to", "sent_at", "nonce", "body_sha256", "key_id"))
ROTATION_FIELDS = frozenset(("v", "agent_uuid", "old_key_id", "new_key_id", "new_public_key", "rotated_at"))
_AGENT_ID = re.compile(r"a_[0-9a-f]{32}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEX32 = re.compile(r"[0-9a-f]{32}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_KEY_ID = re.compile(r"ak-[A-Za-z0-9_-]{16}")
_SIGNATURE = re.compile(r"[A-Za-z0-9_-]{86}")
_BUS = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
_MAX_INT = 2**53


class Refused(Exception):
    """A signature, key or envelope that is not accepted.

    `reason` is one stable word a caller may store or show. It never contains
    any part of the input.
    """

    def __init__(self, reason):
        self.reason = reason            # also str(self): BaseException keeps the argument


def _b64(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text, length):
    try:
        raw = base64.urlsafe_b64decode(text + "==")       # padding beyond what is needed is ignored
    except ValueError:
        raise Refused("malformed") from None
    if len(raw) != length or _b64(raw) != text:
        raise Refused("malformed")
    return raw


def agent_uuid(agent):
    """The UUID of an agent id: `a_` followed by the UUID's 32 hex digits.

    The same UUID keys the agent's record in an identity registry, so the id a
    hub issued and the registry's key are one value in two spellings.
    """
    if type(agent) is not str or not _AGENT_ID.fullmatch(agent):
        raise Refused("malformed")
    return str(uuid.UUID(agent[2:]))


def key_id(public_key_raw):
    """`ak-` and 16 characters of base64url(SHA-256(key)): fixed by the key."""
    if type(public_key_raw) is not bytes or len(public_key_raw) != 32:
        raise Refused("malformed")
    return "ak-" + _b64(hashlib.sha256(public_key_raw).digest())[:16]


def body_digest(body):
    if type(body) is not str:
        raise Refused("malformed")
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _dump(value):
    # The one serialisation: keys sorted, no spaces, non-ASCII escaped, so the
    # bytes are ASCII and identical in every implementation of JSON.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _text(value, limit, optional=False):
    if value is None and optional:
        return
    if (type(value) is not str or not value or len(value.encode("utf-8")) > limit
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise Refused("malformed")


def _instant(value):
    if type(value) is not int or not 0 <= value < _MAX_INT:
        raise Refused("malformed")


def canonical(fields):
    """The exact bytes an agent signs for one message.

    `fields` is the envelope without `signature`. It must hold every field of
    ENVELOPE_FIELDS and nothing else, each of its fixed type: no floats, no
    nested values, so no two serialisers can disagree about a byte.
    """
    if type(fields) is not dict or set(fields) != ENVELOPE_FIELDS:
        raise Refused("malformed")
    if fields["v"] != 1 or type(fields["v"]) is not int:
        raise Refused("malformed")
    if type(fields["agent_uuid"]) is not str or not _UUID.fullmatch(fields["agent_uuid"]):
        raise Refused("malformed")
    if type(fields["bus"]) is not str or not _BUS.fullmatch(fields["bus"]):
        raise Refused("malformed")
    if type(fields["nonce"]) is not str or not _HEX32.fullmatch(fields["nonce"]):
        raise Refused("malformed")
    if type(fields["body_sha256"]) is not str or not _HEX64.fullmatch(fields["body_sha256"]):
        raise Refused("malformed")
    if type(fields["key_id"]) is not str or not _KEY_ID.fullmatch(fields["key_id"]):
        raise Refused("malformed")
    _text(fields["agent_name"], 128)
    _text(fields["recipient"], 160)
    _text(fields["conversation"], 128, optional=True)
    _text(fields["in_reply_to"], 128, optional=True)
    _instant(fields["sent_at"])
    return _dump(fields)


def envelope(*, agent, name, bus, recipient, body, key, sent_at, conversation=None, in_reply_to=None, nonce=None):
    """An unsigned envelope for `body`, from agent id `agent` under key id `key`."""
    return {"v": 1, "agent_uuid": agent_uuid(agent), "agent_name": name, "bus": bus, "recipient": recipient,
            "conversation": conversation, "in_reply_to": in_reply_to, "sent_at": sent_at,
            "nonce": secrets.token_hex(16) if nonce is None else nonce,
            "body_sha256": body_digest(body), "key_id": key}


def _string(value):
    return len(value).to_bytes(4, "big") + value


def signing_input(namespace, message):
    """The bytes Ed25519 signs: OpenSSH's SSHSIG framing of `message`.

    "SSHSIG", then four length-prefixed strings: the namespace, an empty
    reserved field, "sha512", and SHA-512 of the message (PROTOCOL.sshsig).
    The namespace separates message signatures from rotation signatures.
    """
    return (b"SSHSIG" + _string(namespace.encode("ascii")) + _string(b"") + _string(b"sha512")
            + _string(hashlib.sha512(message).digest()))


def _read_string(blob, offset):
    end = offset + 4
    length = int.from_bytes(blob[offset:end], "big")
    if end + length > len(blob):        # also a prefix cut short: then end alone is past the blob
        raise Refused("signer_failed")
    return blob[end:end + length], end + length


def _private_key(key_file):
    """The path of a key this user alone can read, or Refused."""
    try:
        status = os.lstat(key_file)
    except OSError:
        raise Refused("no_key") from None
    if not stat.S_ISREG(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
        raise Refused("unsafe_key")
    return str(key_file)


def _ssh_keygen(arguments, data=None):
    try:
        result = subprocess.run(["ssh-keygen", *arguments], input=data, capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        raise Refused("signer_failed") from None
    if result.returncode:
        raise Refused("signer_failed")
    return result.stdout


def generate_key(key_file):
    """Make a new Ed25519 key at `key_file` (mode 0600, directory 0700).

    Never replaces a file: a key that exists is a different agent's or an
    earlier one of this agent's, and is kept.
    """
    directory = os.path.dirname(str(key_file))
    os.makedirs(directory, exist_ok=True)
    os.chmod(directory, 0o700)          # before the key exists, whatever the directory was
    if os.path.lexists(key_file):
        raise Refused("key_exists")
    # ssh-keygen writes the private key 0600; every later use checks that it still is.
    _ssh_keygen(["-t", "ed25519", "-N", "", "-q", "-C", "", "-f", str(key_file)])


def public_key(key_file):
    """The public half of the key in `key_file`, as 43 characters of base64url.

    Derived from the private key itself, never from the `.pub` file beside it,
    which anything could have replaced.
    """
    text = _ssh_keygen(["-y", "-f", _private_key(key_file)]).split()
    if len(text) < 2 or text[0] != b"ssh-ed25519":
        raise Refused("signer_failed")
    try:
        blob = base64.b64decode(text[1], validate=True)
    except ValueError:
        raise Refused("signer_failed") from None
    kind, offset = _read_string(blob, 0)
    raw, offset = _read_string(blob, offset)
    if kind != b"ssh-ed25519" or len(raw) != 32 or offset != len(blob):
        raise Refused("signer_failed")
    return _b64(raw)


def file_key_id(key_file):
    """The key id of the key in `key_file`."""
    return key_id(_unb64(public_key(key_file), 32))


def sign(key_file, namespace, message):
    """Ed25519 over signing_input(namespace, message): 86 characters of base64url."""
    armored = _ssh_keygen(["-Y", "sign", "-f", _private_key(key_file), "-n", namespace], message)
    lines = armored.decode("ascii", "replace").strip().splitlines()
    if len(lines) < 3 or lines[0] != "-----BEGIN SSH SIGNATURE-----" or lines[-1] != "-----END SSH SIGNATURE-----":
        raise Refused("signer_failed")
    try:
        blob = base64.b64decode("".join(lines[1:-1]), validate=True)
    except ValueError:
        raise Refused("signer_failed") from None
    if blob[:6] != b"SSHSIG" or blob[6:10] != b"\x00\x00\x00\x01":
        raise Refused("signer_failed")
    offset = 10
    fields = []
    for _ in range(5):          # public key, namespace, reserved, hash, signature
        value, offset = _read_string(blob, offset)
        fields.append(value)
    if fields[1] != namespace.encode("ascii") or fields[3] != b"sha512" or offset != len(blob):
        raise Refused("signer_failed")
    kind, inner = _read_string(fields[4], 0)
    raw, end = _read_string(fields[4], inner)
    if kind != b"ssh-ed25519" or len(raw) != 64 or end != len(fields[4]):
        raise Refused("signer_failed")
    return _b64(raw)


def sign_envelope(fields, key_file):
    """`fields` with its `signature`. The key in the file must be `key_id`."""
    message = canonical(fields)
    if file_key_id(key_file) != fields["key_id"]:
        raise Refused("wrong_key")
    return dict(fields, signature=sign(key_file, MESSAGE_NAMESPACE, message))


def _load(public):
    try:
        return ed25519_verify.load_public_key(public)
    except ValueError:
        raise Refused("malformed_key") from None


def _verify(public_raw, namespace, message, signature):
    if type(signature) is not str or not _SIGNATURE.fullmatch(signature):
        raise Refused("malformed")
    if not ed25519_verify.verify(public_raw, signing_input(namespace, message), _unb64(signature, 64)):
        raise Refused("bad_signature")


def verify_envelope(signed, body, public, *, agent, name, bus, recipient, conversation, in_reply_to):
    """Check one signed envelope against the message it arrived with.

    `public` is the registry's key for the agent. Every keyword is what the
    verifier itself knows about the message: who the hub says sent it, on
    which bus, to whom, in which conversation. The envelope must agree with
    all of them, so a signature lifted from one message is refused on another.
    Returns the envelope's fields; raises Refused with the first failure.
    """
    if type(signed) is not dict or "signature" not in signed:
        raise Refused("malformed")
    fields = {key: value for key, value in signed.items() if key != "signature"}
    message = canonical(fields)
    raw = _load(public)
    if fields["key_id"] != key_id(raw):
        raise Refused("wrong_key")
    if fields["agent_uuid"] != agent_uuid(agent):
        raise Refused("wrong_agent")
    if fields["agent_name"] != name:
        raise Refused("wrong_name")
    if fields["bus"] != bus:
        raise Refused("wrong_bus")
    if fields["recipient"] != recipient:
        raise Refused("wrong_recipient")
    if fields["conversation"] != conversation or fields["in_reply_to"] != in_reply_to:
        raise Refused("wrong_conversation")
    if fields["body_sha256"] != body_digest(body):
        raise Refused("wrong_body")
    _verify(raw, MESSAGE_NAMESPACE, message, signed["signature"])
    return fields


def check_fresh(sent_at, now, past=INGEST_PAST, future=INGEST_FUTURE):
    """Refuse a message signed more than `past` seconds ago or `future` ahead."""
    if sent_at < now - past:
        raise Refused("stale")
    if sent_at > now + future:
        raise Refused("from_the_future")


def check_key(record, sent_at):
    """Refuse a key the registry no longer accepts for a message signed at `sent_at`.

    A revoked key signs nothing more, whatever date the message claims: its
    holder may not be the agent. A key that was rotated away is still good for
    what it signed before the rotation, which may be waiting in a queue.
    """
    if record.get("revoked_at") is None:
        return
    if record.get("reason") != "rotated":
        raise Refused("revoked_key")
    if sent_at >= record["revoked_at"]:
        raise Refused("superseded_key")


def mode(value, default):
    """A configured mode, or `default` when nothing is configured."""
    if value is None:
        return default
    if value not in MODES:
        raise ValueError("signing mode must be off, warn or require")
    return value


def strictest(*modes):
    """The mode that refuses most among `modes`."""
    return MODES[max(MODES.index(item) for item in modes)]


def decide(signing_mode, signed, body, *, lookup, seen, now, agent, name, bus, recipient,
           conversation, in_reply_to, past=INGEST_PAST, future=INGEST_FUTURE):
    """What a verifier does with one message: `accepts Policy.spec` of spec/lean.

    `signed` is the envelope with its signature, or None for a message that
    has none. `lookup(key_id)` is the registry's record for this agent and
    that key id, or None; `seen(nonce)` says whether this agent's nonce was
    accepted before. The other keywords are the verifier's own knowledge of
    the message, as for verify_envelope.

    Returns ("accept", "silent" | "unverified" | "verified") or
    ("reject", reason). `off` never looks at a signature. `warn` passes an
    unsigned message as unverified and `require` refuses it. Outside `off`,
    a signature that is present must be right. The order of the checks is
    the model's, so both give the same reason for the same message.
    """
    if signing_mode not in MODES:
        raise ValueError("signing mode must be off, warn or require")
    if signing_mode == "off":
        return "accept", "silent"
    if signed is None:
        return ("accept", "unverified") if signing_mode == "warn" else ("reject", "unsigned")
    try:
        if type(signed) is not dict or "signature" not in signed:
            raise Refused("malformed")
        canonical({key: value for key, value in signed.items() if key != "signature"})
        record = lookup(signed["key_id"])
        if record is None:
            raise Refused("unknown_key")
        fields = verify_envelope(signed, body, record["public_key"], agent=agent, name=name, bus=bus,
                                 recipient=recipient, conversation=conversation, in_reply_to=in_reply_to)
        check_key(record, fields["sent_at"])
        check_fresh(fields["sent_at"], now, past, future)
        if seen(fields["nonce"]):
            raise Refused("replay")
    except Refused as refusal:
        return "reject", refusal.reason
    return "accept", "verified"


def rotation(*, agent, old_public, new_public, rotated_at):
    """The statement by which a key hands an agent over to its successor."""
    return {"v": 1, "agent_uuid": agent_uuid(agent), "old_key_id": key_id(_load(old_public)),
            "new_key_id": key_id(_load(new_public)), "new_public_key": new_public, "rotated_at": rotated_at}


def _rotation_bytes(fields):
    if type(fields) is not dict or set(fields) != ROTATION_FIELDS:
        raise Refused("malformed")
    if fields["v"] != 1 or type(fields["v"]) is not int:
        raise Refused("malformed")
    if type(fields["agent_uuid"]) is not str or not _UUID.fullmatch(fields["agent_uuid"]):
        raise Refused("malformed")
    for name in ("old_key_id", "new_key_id"):
        if type(fields[name]) is not str or not _KEY_ID.fullmatch(fields[name]):
            raise Refused("malformed")
    _instant(fields["rotated_at"])
    if key_id(_load(fields["new_public_key"])) != fields["new_key_id"] or fields["new_key_id"] == fields["old_key_id"]:
        raise Refused("malformed")
    return _dump(fields)


def sign_rotation(fields, old_key_file):
    """`fields` signed by the key being replaced."""
    message = _rotation_bytes(fields)
    if file_key_id(old_key_file) != fields["old_key_id"]:
        raise Refused("wrong_key")
    return dict(fields, signature=sign(old_key_file, ROTATION_NAMESPACE, message))


def verify_rotation(signed, old_public, *, agent):
    """Check that the holder of `old_public` handed `agent` to a new key."""
    if type(signed) is not dict or "signature" not in signed:
        raise Refused("malformed")
    fields = {key: value for key, value in signed.items() if key != "signature"}
    message = _rotation_bytes(fields)
    raw = _load(old_public)
    if fields["old_key_id"] != key_id(raw):
        raise Refused("wrong_key")
    if fields["agent_uuid"] != agent_uuid(agent):
        raise Refused("wrong_agent")
    _verify(raw, ROTATION_NAMESPACE, message, signed["signature"])
    return fields


def resolve_pin(pinned, record, rotations, *, agent):
    """How a receiver's own pin for `agent` relates to the key a hub presents.

    `pinned` is the public key this receiver recorded for the agent, or None.
    Returns "first-use" when there is none, "pinned" when the hub presents the
    same key, and "rotated" when signed rotations lead from the pinned key to
    the presented one. Anything else is Refused("key_mismatch"): the hub names
    a key this receiver has no reason to believe is the agent's.
    """
    presented = record["public_key"]
    _load(presented)
    if pinned is None:
        return "first-use"
    if pinned == presented:
        return "pinned"
    current = pinned
    links = list(rotations)[:MAX_ROTATIONS]
    for _ in range(len(links)):
        step = next((link for link in links if type(link) is dict
                     and link.get("old_key_id") == key_id(_load(current))), None)
        try:
            current = verify_rotation(step, current, agent=agent)["new_public_key"]     # refuses a missing step too
        except Refused:
            break
        if current == presented:
            return "rotated"
    raise Refused("key_mismatch")


def label(outcome, *, name=None, agent=None, key=None, pin=None, reason=None):
    """The line a delivered message carries about its signature.

    Everything shown for a verified message was signed or pinned; nothing in
    the line is the hub's word alone.
    """
    if outcome == "verified":
        first = "; first message seen under this key" if pin == "first-use" else ""
        return "Signature: VERIFIED. Signed by agent %s (uuid %s, key %s)%s." % (name, agent_uuid(agent), key, first)
    if outcome == "unsigned":
        return ("Signature: NONE. Device-only: the hub authenticated the sending device, "
                "and nothing shows which of its agents wrote this.")
    if outcome == "invalid":
        return "Signature: INVALID (%s). Not delivered." % reason
    raise ValueError("unknown signature outcome")
