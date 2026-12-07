#!/usr/bin/env python3
"""Agent signatures: keys, canonical bytes, sign, verify, modes, the hub's
ingest check and its registry. Keys are generated here, in temporary
directories; nothing uses a real identity, hub or network.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import bus_signing as signing
from bus_broker import Broker

AGENT = "a_0123456789abcdef0123456789abcdef"
RECIPIENT = "a_" + "f" * 32
NOW = 1800000000


class Keys(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="bus-signing-")
        cls.root = Path(cls.temp.name)
        cls.key = cls.root / "one" / "key"
        cls.other = cls.root / "two" / "key"
        signing.generate_key(cls.key)
        signing.generate_key(cls.other)
        cls.public = signing.public_key(cls.key)
        cls.other_public = signing.public_key(cls.other)
        cls.key_id = signing.key_id(base64.urlsafe_b64decode(cls.public + "="))

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def fields(self, **changes):
        values = dict(agent=AGENT, name="ada", bus="general", recipient=RECIPIENT, body="hello",
                      key=self.key_id, sent_at=NOW, nonce="ab" * 16)
        values.update(changes)
        return signing.envelope(**values)

    def signed(self, **changes):
        return signing.sign_envelope(self.fields(**changes), self.key)

    def context(self, **changes):
        values = dict(agent=AGENT, name="ada", bus="general", recipient=RECIPIENT,
                      conversation=None, in_reply_to=None)
        values.update(changes)
        return values

    def refused(self, reason, call, *args, **kwargs):
        with self.assertRaises(signing.Refused) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.reason, reason)


class KeyStorage(Keys):
    def test_a_new_key_is_private_to_this_user(self):
        self.assertEqual(stat.S_IMODE(self.key.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.key.parent.stat().st_mode), 0o700)
        self.assertRegex(self.public, r"\A[A-Za-z0-9_-]{43}\Z")
        self.assertNotEqual(self.public, self.other_public)

    def test_a_directory_that_was_open_is_closed_before_the_key_is_made(self):
        directory = self.root / "was-open"
        directory.mkdir(mode=0o755)
        directory.chmod(0o755)
        signing.generate_key(directory / "key")
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

    def test_the_key_file_carries_no_user_or_host_name(self):
        shown = subprocess.run(["ssh-keygen", "-y", "-f", str(self.key)], capture_output=True, check=True).stdout
        self.assertEqual(len(shown.split()), 2)        # type and key, no comment

    def test_a_refusal_reads_as_its_reason(self):
        self.assertEqual(str(signing.Refused("wrong_body")), "wrong_body")
        self.assertEqual(signing.Refused("wrong_body").reason, "wrong_body")

    def test_a_key_is_never_replaced(self):
        before = self.key.read_bytes()
        self.refused("key_exists", signing.generate_key, self.key)
        self.assertEqual(self.key.read_bytes(), before)

    def test_a_key_others_can_read_is_not_used(self):
        loose = self.root / "loose" / "key"
        signing.generate_key(loose)
        for mode in (0o640, 0o604, 0o660):
            loose.chmod(mode)
            self.refused("unsafe_key", signing.public_key, loose)
            self.refused("unsafe_key", signing.sign, loose, signing.MESSAGE_NAMESPACE, b"x")
        loose.chmod(0o600)
        self.assertEqual(len(signing.public_key(loose)), 43)

    def test_a_missing_key_and_a_symlink_to_one_are_refused(self):
        self.refused("no_key", signing.public_key, self.root / "absent")
        link = self.root / "link"
        link.symlink_to(self.key)
        self.refused("unsafe_key", signing.public_key, link)

    def test_the_public_key_comes_from_the_private_key_not_the_pub_file(self):
        swapped = self.root / "swapped" / "key"
        signing.generate_key(swapped)
        honest = signing.public_key(swapped)
        Path(str(swapped) + ".pub").write_bytes(Path(str(self.other) + ".pub").read_bytes())
        self.assertEqual(signing.public_key(swapped), honest)

    def test_the_key_id_is_fixed_by_the_key(self):
        raw = base64.urlsafe_b64decode(self.public + "=")
        expected = "ak-" + base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode()[:16]
        self.assertEqual(self.key_id, expected)
        self.assertNotEqual(signing.key_id(base64.urlsafe_b64decode(self.other_public + "=")), self.key_id)
        for bad in (raw[:31], raw + b"\0", self.public, None):
            self.refused("malformed", signing.key_id, bad)

    def test_the_agent_uuid_is_the_agent_id_respelled(self):
        self.assertEqual(signing.agent_uuid(AGENT), "01234567-89ab-cdef-0123-456789abcdef")
        for bad in ("a_" + "0" * 31, "a_" + "G" * 32, "b_" + "0" * 32, AGENT + "\n", AGENT.upper(), None, 7):
            self.refused("malformed", signing.agent_uuid, bad)


class Canonical(Keys):
    def test_the_bytes_are_exactly_these(self):
        fields = signing.envelope(agent=AGENT, name="ada", bus="general", recipient=RECIPIENT, body="hello",
                                  key="ak-AAAAAAAAAAAAAAAA", sent_at=NOW, nonce="ab" * 16)
        self.assertEqual(signing.canonical(fields), (
            b'{"agent_name":"ada","agent_uuid":"01234567-89ab-cdef-0123-456789abcdef",'
            b'"body_sha256":"2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",'
            b'"bus":"general","conversation":null,"in_reply_to":null,"key_id":"ak-AAAAAAAAAAAAAAAA",'
            b'"nonce":"abababababababababababababababab","recipient":"a_ffffffffffffffffffffffffffffffff",'
            b'"sent_at":1800000000,"v":1}'))

    def test_field_order_does_not_change_the_bytes_and_non_ascii_is_escaped(self):
        fields = self.fields(name="Zoë 機")
        shuffled = dict(reversed(list(fields.items())))
        self.assertEqual(signing.canonical(shuffled), signing.canonical(fields))
        self.assertIn(b'"agent_name":"Zo\\u00eb \\u6a5f"', signing.canonical(fields))
        signing.canonical(fields).decode("ascii")

    def test_the_body_hash_is_over_utf8(self):
        self.assertEqual(signing.body_digest("é"), hashlib.sha256("é".encode("utf-8")).hexdigest())
        self.refused("malformed", signing.body_digest, b"bytes")

    def test_a_new_envelope_has_a_fresh_128_bit_nonce(self):
        values = dict(agent=AGENT, name="ada", bus="general", recipient=RECIPIENT, body="x", key=self.key_id, sent_at=NOW)
        first, second = signing.envelope(**values), signing.envelope(**values)
        self.assertRegex(first["nonce"], r"\A[0-9a-f]{32}\Z")
        self.assertNotEqual(first["nonce"], second["nonce"])

    def test_different_envelopes_have_different_bytes(self):
        base = self.fields(conversation="c_1", in_reply_to="m_1")
        seen = {signing.canonical(base)}
        for name, value in (("agent_name", "adb"), ("agent_uuid", "11234567-89ab-cdef-0123-456789abcdef"),
                            ("bus", "generam"), ("recipient", RECIPIENT[:-1] + "e"), ("conversation", "c_2"),
                            ("conversation", None), ("in_reply_to", "m_2"), ("in_reply_to", None),
                            ("sent_at", NOW + 1), ("nonce", "ac" * 16), ("body_sha256", "0" * 64),
                            ("key_id", "ak-BBBBBBBBBBBBBBBB")):
            seen.add(signing.canonical(dict(base, **{name: value})))
        self.assertEqual(len(seen), 13)
        # A value cannot move from one field to its neighbour and keep the bytes.
        self.assertNotEqual(signing.canonical(dict(base, conversation="m_1", in_reply_to="c_1")),
                            signing.canonical(dict(base, conversation="c_1", in_reply_to="m_1")))

    def test_anything_but_the_exact_fields_and_types_is_refused(self):
        good = self.fields()
        signing.canonical(good)
        bad = [dict(good, extra=1), {k: v for k, v in good.items() if k != "nonce"}, list(good), None,
               dict(good, signature="x")]
        for name, values in {
                "v": (2, 1.0, True, "1"), "sent_at": (1.5, float(NOW), -1, True, str(NOW), 2**53, None),
                "agent_uuid": ("0123456789abcdef0123456789abcdef", AGENT, "01234567-89AB-cdef-0123-456789abcdef", None,
                               "01234567-89ab-cdef-0123-456789abcdef\n"),
                "agent_name": ("", "a\nb", "x" * 129, None, 5, "a\x7fb"),
                "bus": ("General", "", "a b", "x" * 64, None, "general\n"),
                "recipient": ("", None, "x" * 161, "a\tb"),
                "conversation": ("", 5, "x" * 129, "c\n"), "in_reply_to": ("", 5, "x" * 129),
                "nonce": ("ab" * 15, "AB" * 16, "zz" * 16, None, "ab" * 16 + "\n"),
                "body_sha256": ("0" * 63, "G" * 64, None, "0" * 64 + "\n"),
                "key_id": ("ak-short", "xx-AAAAAAAAAAAAAAAA", None, "ak-AAAAAAAAAAAAAAAA\n")}.items():
            bad += [dict(good, **{name: value}) for value in values]
        for fields in bad:
            self.refused("malformed", signing.canonical, fields)

    def test_limits_are_inclusive(self):
        signing.canonical(self.fields(name="x" * 128, recipient="y" * 160, conversation="c" * 128,
                                      in_reply_to="m" * 128, sent_at=2**53 - 1))
        signing.canonical(self.fields(sent_at=0, bus="x" * 63))

    def test_the_protocol_names_are_these(self):
        self.assertEqual(signing.PROTOCOL, "agent-signature/ed25519-v1")
        self.assertEqual(signing.MESSAGE_NAMESPACE, "com8-bus-message-v1")
        self.assertEqual(signing.ROTATION_NAMESPACE, "com8-bus-key-rotation-v1")
        self.assertEqual((signing.INGEST_PAST, signing.INGEST_FUTURE, signing.MAX_ROTATIONS), (300, 300, 16))

    def test_base64url_is_unpadded_and_exact(self):
        self.assertEqual(signing._b64(b"\x00\x05\xd7"), "AAXX")       # a trailing X is data, not padding
        self.assertEqual(signing._b64(b"\x00"), "AA")
        self.assertEqual(signing._unb64("AAXX", 3), b"\x00\x05\xd7")
        self.assertEqual(signing._unb64("AA", 1), b"\x00")
        for text, length in (("AAXX", 2), ("AB", 1), ("A", 1), ("AA=", 1), ("A" * 5, 3)):
            self.refused("malformed", signing._unb64, text, length)

    def test_a_length_prefixed_string_must_lie_inside_its_blob(self):
        self.assertEqual(signing._read_string(b"\x00\x00\x00\x00", 0), (b"", 4))
        self.assertEqual(signing._read_string(b"\x00\x00\x00\x02ab", 0), (b"ab", 6))
        self.assertEqual(signing._read_string(b"zz\x00\x00\x00\x01a", 2), (b"a", 7))
        for blob in (b"", b"\x00\x00\x00", b"\x00\x00\x00\x02a", b"\x00\x00\x00\x01"):
            self.refused("signer_failed", signing._read_string, blob, 0)

    def test_the_signing_input_is_the_sshsig_framing(self):
        digest = hashlib.sha512(b"message").digest()
        self.assertEqual(signing.signing_input("ns", b"message"),
                         b"SSHSIG" + b"\x00\x00\x00\x02ns" + b"\x00\x00\x00\x00"
                         + b"\x00\x00\x00\x06sha512" + b"\x00\x00\x00\x40" + digest)
        self.assertNotEqual(signing.signing_input(signing.MESSAGE_NAMESPACE, b"m"),
                            signing.signing_input(signing.ROTATION_NAMESPACE, b"m"))


class SignAndVerify(Keys):
    def test_a_signed_envelope_verifies_and_returns_its_fields(self):
        signed = self.signed()
        self.assertRegex(signed["signature"], r"\A[A-Za-z0-9_-]{86}\Z")
        fields = signing.verify_envelope(signed, "hello", self.public, **self.context())
        self.assertEqual(fields, self.fields())
        self.assertNotIn("signature", fields)

    def test_openssh_itself_accepts_the_same_signature(self):
        # An independent check of the framing: rebuild OpenSSH's own signature
        # file from our 64 bytes and let `ssh-keygen -Y verify` judge it.
        fields = self.fields()
        signed = signing.sign_envelope(fields, self.key)
        raw = base64.urlsafe_b64decode(signed["signature"] + "==")
        string = lambda value: len(value).to_bytes(4, "big") + value
        key_blob = string(b"ssh-ed25519") + string(base64.urlsafe_b64decode(self.public + "="))
        blob = (b"SSHSIG" + b"\x00\x00\x00\x01" + string(key_blob) + string(signing.MESSAGE_NAMESPACE.encode())
                + string(b"") + string(b"sha512") + string(string(b"ssh-ed25519") + string(raw)))
        signature_file = self.root / "interop.sig"
        signature_file.write_text("-----BEGIN SSH SIGNATURE-----\n" + base64.b64encode(blob).decode()
                                  + "\n-----END SSH SIGNATURE-----\n")
        allowed = self.root / "allowed"
        allowed.write_text("agent ssh-ed25519 " + base64.b64encode(key_blob).decode() + "\n")
        verify = lambda message: subprocess.run(
            ["ssh-keygen", "-Y", "verify", "-f", str(allowed), "-I", "agent", "-n", signing.MESSAGE_NAMESPACE,
             "-s", str(signature_file)], input=message, capture_output=True).returncode
        self.assertEqual(signing.MESSAGE_NAMESPACE, "com8-bus-message-v1")
        self.assertEqual(verify(signing.canonical(fields)), 0)
        self.assertNotEqual(verify(signing.canonical(fields) + b" "), 0)

    def test_one_changed_byte_of_the_body_is_refused(self):
        signed = self.signed(body="pay 100 to alice")
        signing.verify_envelope(signed, "pay 100 to alice", self.public, **self.context())
        for body in ("pay 900 to alice", "pay 100 to alicf", "pay 100 to alice ", "Pay 100 to alice", ""):
            self.refused("wrong_body", signing.verify_envelope, signed, body, self.public, **self.context())

    def test_another_recipient_bus_conversation_agent_or_name_is_refused(self):
        signed = self.signed(conversation="c_1", in_reply_to="m_1")
        context = self.context(conversation="c_1", in_reply_to="m_1")
        signing.verify_envelope(signed, "hello", self.public, **context)
        for reason, change in (("wrong_recipient", {"recipient": "a_" + "e" * 32}),
                               ("wrong_bus", {"bus": "private"}),
                               ("wrong_conversation", {"conversation": "c_2"}),
                               ("wrong_conversation", {"conversation": None}),
                               ("wrong_conversation", {"in_reply_to": "m_2"}),
                               ("wrong_conversation", {"in_reply_to": None}),
                               ("wrong_agent", {"agent": "a_" + "1" * 32}),
                               ("wrong_name", {"name": "eve"})):
            self.refused(reason, signing.verify_envelope, signed, "hello", self.public, **dict(context, **change))

    def test_an_edited_envelope_no_longer_verifies(self):
        signed = self.signed()
        for name, value in (("recipient", "a_" + "e" * 32), ("bus", "private"), ("agent_name", "eve"),
                            ("sent_at", NOW + 1), ("nonce", "cd" * 16), ("conversation", "c_9"),
                            ("in_reply_to", "m_9")):
            edited = dict(signed, **{name: value})
            context = self.context(recipient=edited["recipient"], bus=edited["bus"], name=edited["agent_name"],
                                   conversation=edited["conversation"], in_reply_to=edited["in_reply_to"])
            self.refused("bad_signature", signing.verify_envelope, edited, "hello", self.public, **context)

    def test_a_flipped_signature_bit_is_refused(self):
        signed = self.signed()
        raw = bytearray(base64.urlsafe_b64decode(signed["signature"] + "=="))
        for index in (0, 31, 32, 63):
            flipped = bytearray(raw)
            flipped[index] ^= 1
            text = base64.urlsafe_b64encode(bytes(flipped)).decode().rstrip("=")
            with self.assertRaises(signing.Refused) as caught:
                signing.verify_envelope(dict(signed, signature=text), "hello", self.public, **self.context())
            self.assertIn(caught.exception.reason, ("bad_signature", "malformed"))

    def test_a_signature_that_is_not_86_canonical_characters_is_malformed(self):
        signed = self.signed()
        for bad in (signed["signature"][:-1], signed["signature"] + "A", signed["signature"] + "=", "", None, 5,
                    signed["signature"][:-1] + "*", signed["signature"][:-1] + "B"):
            self.refused("malformed", signing.verify_envelope, dict(signed, signature=bad), "hello",
                         self.public, **self.context())
        for bad in (None, [], "text", {k: v for k, v in signed.items() if k != "signature"}):
            self.refused("malformed", signing.verify_envelope, bad, "hello", self.public, **self.context())

    def test_the_wrong_key_is_refused_both_ways(self):
        signed = self.signed()
        # Verified against another agent's key: the key id does not match.
        self.refused("wrong_key", signing.verify_envelope, signed, "hello", self.other_public, **self.context())
        # Signed by another key under this key's id: the signature does not verify.
        fields = self.fields()
        forged = dict(fields, signature=signing.sign(self.other, signing.MESSAGE_NAMESPACE, signing.canonical(fields)))
        self.refused("bad_signature", signing.verify_envelope, forged, "hello", self.public, **self.context())
        # And a key file cannot sign under a key id that is not its own.
        self.refused("wrong_key", signing.sign_envelope, fields, self.other)
        for bad in ("short", self.public + "A", None, "A" * 43):
            self.refused("malformed_key", signing.verify_envelope, signed, "hello", bad, **self.context())

    def test_a_message_signature_is_not_a_rotation_signature(self):
        fields = self.fields()
        as_rotation = dict(fields, signature=signing.sign(self.key, signing.ROTATION_NAMESPACE, signing.canonical(fields)))
        self.refused("bad_signature", signing.verify_envelope, as_rotation, "hello", self.public, **self.context())


class SignerOutput(Keys):
    """Whatever ssh-keygen prints is parsed strictly: anything but the one
    expected shape is a failed signer, never a signature or a key."""

    @staticmethod
    def string(value):
        return len(value).to_bytes(4, "big") + value

    def armor(self, blob, width=70):
        text = base64.b64encode(blob).decode()
        lines = [text[i:i + width] for i in range(0, len(text), width)]
        return ("-----BEGIN SSH SIGNATURE-----\n" + "\n".join(lines) + "\n-----END SSH SIGNATURE-----\n").encode()

    def signature_parts(self):
        real = signing._ssh_keygen(["-Y", "sign", "-f", str(self.key), "-n", "ns"], b"message")
        blob = base64.b64decode("".join(real.decode().strip().splitlines()[1:-1]))
        offset, fields = 10, []
        for _ in range(5):
            value, offset = signing._read_string(blob, offset)
            fields.append(value)
        return real, blob, fields

    def build(self, fields, magic=b"SSHSIG", version=b"\x00\x00\x00\x01", tail=b""):
        return magic + version + b"".join(self.string(field) for field in fields) + tail

    def sign_with(self, output):
        with mock.patch.object(signing, "_ssh_keygen", return_value=output):
            return signing.sign(self.key, "ns", b"message")

    def test_a_well_formed_signature_is_read_however_it_is_wrapped(self):
        real, blob, fields = self.signature_parts()
        expected = signing.sign(self.key, "ns", b"message")
        self.assertEqual(self.build(fields), blob)
        self.assertEqual(self.sign_with(real), expected)
        self.assertEqual(self.sign_with(self.armor(blob, width=10 ** 6)), expected)      # three lines in all
        self.assertEqual(self.sign_with(b"\n" + self.armor(blob) + b"\n\n"), expected)

    def test_anything_else_from_the_signer_is_a_failure(self):
        real, blob, fields = self.signature_parts()
        kind, inner = signing._read_string(fields[4], 0)
        raw, _ = signing._read_string(fields[4], inner)
        replaced = lambda index, value: fields[:index] + [value] + fields[index + 1:]
        text = real.decode()
        bad = {
            "nothing": b"",
            "no armour": base64.b64encode(blob),
            "no begin line": text.replace("-----BEGIN SSH SIGNATURE-----", "-----BEGIN SIGNATURE-----").encode(),
            "no end line": text.replace("-----END SSH SIGNATURE-----", "-----END SIGNATURE-----").encode(),
            "empty armour": b"-----BEGIN SSH SIGNATURE-----\n-----END SSH SIGNATURE-----\n",
            "not base64": b"-----BEGIN SSH SIGNATURE-----\n!!!!\n-----END SSH SIGNATURE-----\n",
            "stray characters in base64": text.replace("\n", "\n!", 1).encode(),
            "not ascii": text.replace("\n", "\n\u00e9", 1).encode("utf-8"),
            "wrong magic": self.armor(self.build(fields, magic=b"SSHSIX")),
            "wrong version": self.armor(self.build(fields, version=b"\x00\x00\x00\x02")),
            "another namespace": self.armor(self.build(replaced(1, b"other"))),
            "another hash": self.armor(self.build(replaced(3, b"sha256"))),
            "trailing bytes": self.armor(self.build(fields, tail=b"\x00")),
            "truncated": self.armor(blob[:-10]),
            "cut inside a length": self.armor(blob[:12]),
            "another signature type": self.armor(self.build(replaced(4, self.string(b"ssh-rsa") + self.string(raw)))),
            "a short signature": self.armor(self.build(replaced(4, self.string(kind) + self.string(raw[:63])))),
            "a long signature": self.armor(self.build(replaced(4, self.string(kind) + self.string(raw + b"\x00")))),
            "bytes after the signature": self.armor(self.build(replaced(4, fields[4] + b"\x00"))),
        }
        for name, output in bad.items():
            with self.subTest(name):
                with self.assertRaises(signing.Refused) as caught:
                    self.sign_with(output)
                self.assertEqual(caught.exception.reason, "signer_failed")

    def test_the_signer_is_asked_for_exactly_this(self):
        with mock.patch.object(signing, "_ssh_keygen", wraps=signing._ssh_keygen) as asked:
            signing.sign(self.key, "ns", b"message")
            signing.public_key(self.key)
        self.assertEqual([call.args for call in asked.call_args_list],
                         [(["-Y", "sign", "-f", str(self.key), "-n", "ns"], b"message"), (["-y", "-f", str(self.key)],)])
        fresh = self.root / "asked" / "key"
        with mock.patch.object(signing, "_ssh_keygen", wraps=signing._ssh_keygen) as asked:
            signing.generate_key(fresh)
        self.assertEqual(asked.call_args.args, (["-t", "ed25519", "-N", "", "-q", "-C", "", "-f", str(fresh)],))

    def test_a_public_key_in_any_other_shape_is_a_failure(self):
        real = signing._ssh_keygen(["-y", "-f", str(self.key)])
        encoded = real.split()[1]
        blob = base64.b64decode(encoded)
        kind, offset = signing._read_string(blob, 0)
        raw, _ = signing._read_string(blob, offset)
        b64 = lambda value: base64.b64encode(value)
        with mock.patch.object(signing, "_ssh_keygen", return_value=real + b" a comment\n"):
            self.assertEqual(signing.public_key(self.key), self.public)
        bad = {
            "nothing": b"",
            "one field": b"ssh-ed25519",
            "another type named": b"ssh-rsa " + encoded,
            "not base64": b"ssh-ed25519 !!!!",
            "stray characters in base64": b"ssh-ed25519 " + encoded[:8] + b"!" + encoded[8:],
            "another type inside": b"ssh-ed25519 " + b64(self.string(b"ssh-rsa") + self.string(raw)),
            "a short key": b"ssh-ed25519 " + b64(self.string(kind) + self.string(raw[:31])),
            "a long key": b"ssh-ed25519 " + b64(self.string(kind) + self.string(raw + b"\x00")),
            "trailing bytes": b"ssh-ed25519 " + b64(blob + b"\x00"),
            "truncated": b"ssh-ed25519 " + b64(blob[:-4]),
        }
        for name, output in bad.items():
            with self.subTest(name), mock.patch.object(signing, "_ssh_keygen", return_value=output):
                self.refused("signer_failed", signing.public_key, self.key)

    def test_a_signer_that_fails_or_is_absent_is_a_failure(self):
        self.refused("signer_failed", signing._ssh_keygen, ["-Y", "sign", "-f", str(self.root / "absent"), "-n", "ns"], b"m")
        with mock.patch.dict(os.environ, {"PATH": str(self.root / "no-such-directory")}):
            self.refused("signer_failed", signing._ssh_keygen, ["-y", "-f", str(self.key)])
        with mock.patch.object(signing.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh-keygen", 20)):
            self.refused("signer_failed", signing._ssh_keygen, ["-y", "-f", str(self.key)])
        self.assertTrue(signing._ssh_keygen(["-y", "-f", str(self.key)]).startswith(b"ssh-ed25519 "))


class Decisions(Keys):
    def decide(self, mode, signed, *, record="active", seen=(), now=NOW, body="hello", **context):
        if record == "active":
            record = {"public_key": self.public, "revoked_at": None, "reason": None}
        looked = []
        result = signing.decide(mode, signed, body, lookup=lambda key: looked.append(key) or record,
                                seen=lambda nonce: nonce in seen, now=now, **self.context(**context))
        return result, looked

    def test_the_three_modes(self):
        signed = self.signed()
        forged = dict(signed, agent_name="eve")
        table = {("off", None): ("accept", "silent"), ("off", "good"): ("accept", "silent"),
                 ("off", "bad"): ("accept", "silent"),
                 ("warn", None): ("accept", "unverified"), ("warn", "good"): ("accept", "verified"),
                 ("warn", "bad"): ("reject", "wrong_name"),
                 ("require", None): ("reject", "unsigned"), ("require", "good"): ("accept", "verified"),
                 ("require", "bad"): ("reject", "wrong_name")}
        for (mode, kind), expected in table.items():
            message = {None: None, "good": signed, "bad": forged}[kind]
            self.assertEqual(self.decide(mode, message)[0], expected, (mode, kind))
        with self.assertRaises(ValueError):
            self.decide("strict", signed)

    def test_off_never_touches_the_registry(self):
        self.assertEqual(self.decide("off", self.signed())[1], [])
        self.assertEqual(self.decide("require", self.signed())[1], [self.key_id])

    def test_a_reused_nonce_is_a_replay(self):
        signed = self.signed()
        self.assertEqual(self.decide("require", signed, seen={"cd" * 16})[0], ("accept", "verified"))
        self.assertEqual(self.decide("require", signed, seen={"ab" * 16})[0], ("reject", "replay"))
        self.assertEqual(self.decide("warn", signed, seen={"ab" * 16})[0], ("reject", "replay"))

    def test_the_time_window_is_inclusive_on_both_sides(self):
        signed = self.signed()
        for now, expected in ((NOW + 300, ("accept", "verified")), (NOW + 301, ("reject", "stale")),
                              (NOW - 300, ("accept", "verified")), (NOW - 301, ("reject", "from_the_future"))):
            self.assertEqual(self.decide("require", signed, now=now)[0], expected, now)
        self.assertIsNone(signing.check_fresh(100, 110, past=10, future=0))
        self.refused("stale", signing.check_fresh, 99, 110, past=10, future=0)
        self.assertIsNone(signing.check_fresh(110, 110, past=0, future=0))
        self.refused("from_the_future", signing.check_fresh, 111, 110, past=0, future=0)

    def test_a_revoked_key_signs_nothing_and_a_rotated_one_only_the_past(self):
        signed = self.signed()
        revoked = {"public_key": self.public, "revoked_at": NOW + 500, "reason": "revoked"}
        self.assertEqual(self.decide("require", signed, record=revoked)[0], ("reject", "revoked_key"))
        self.assertEqual(self.decide("warn", signed, record=revoked)[0], ("reject", "revoked_key"))
        rotated = {"public_key": self.public, "revoked_at": NOW + 1, "reason": "rotated"}
        self.assertEqual(self.decide("require", signed, record=rotated)[0], ("accept", "verified"))
        rotated["revoked_at"] = NOW
        self.assertEqual(self.decide("require", signed, record=rotated)[0], ("reject", "superseded_key"))
        # A record with a withdrawal time and no reason is treated as revoked.
        self.assertEqual(self.decide("require", signed, record={"public_key": self.public, "revoked_at": NOW + 9})[0],
                         ("reject", "revoked_key"))

    def test_an_unknown_key_and_a_malformed_envelope(self):
        signed = self.signed()
        self.assertEqual(self.decide("require", signed, record=None)[0], ("reject", "unknown_key"))
        for bad in ("text", [], {}, dict(signed, extra=1), {k: v for k, v in signed.items() if k != "signature"}):
            result, looked = self.decide("require", bad)
            self.assertEqual(result, ("reject", "malformed"))
            self.assertEqual(looked, [])

    def test_modes_have_an_order_and_a_default(self):
        self.assertEqual(signing.MODES, ("off", "warn", "require"))
        self.assertEqual((signing.DEFAULT_MODE, signing.LEGACY_MODE), ("require", "warn"))
        self.assertEqual(signing.mode(None, "warn"), "warn")
        self.assertEqual(signing.mode("off", "require"), "off")
        with self.assertRaises(ValueError):
            signing.mode("on", "require")
        self.assertEqual(signing.strictest("off", "warn"), "warn")
        self.assertEqual(signing.strictest("require", "off"), "require")
        self.assertEqual(signing.strictest("warn"), "warn")
        self.assertEqual(signing.strictest("off", "off"), "off")


class RotationAndPins(Keys):
    def rotation(self):
        return signing.sign_rotation(signing.rotation(agent=AGENT, old_public=self.public,
                                                     new_public=self.other_public, rotated_at=NOW), self.key)

    def test_the_old_key_hands_over_to_the_new_one(self):
        signed = self.rotation()
        fields = signing.verify_rotation(signed, self.public, agent=AGENT)
        self.assertEqual(fields["new_public_key"], self.other_public)
        self.assertEqual(fields["old_key_id"], self.key_id)
        self.refused("wrong_key", signing.verify_rotation, signed, self.other_public, agent=AGENT)
        self.refused("wrong_agent", signing.verify_rotation, signed, self.public, agent="a_" + "1" * 32)
        self.refused("bad_signature", signing.verify_rotation, dict(signed, rotated_at=NOW + 1), self.public, agent=AGENT)
        self.refused("wrong_key", signing.sign_rotation, {k: v for k, v in signed.items() if k != "signature"}, self.other)

    def test_a_rotation_cannot_name_a_key_under_another_id_or_itself(self):
        fields = signing.rotation(agent=AGENT, old_public=self.public, new_public=self.other_public, rotated_at=NOW)
        for bad in (dict(fields, new_key_id=fields["old_key_id"]), dict(fields, new_public_key=self.public),
                    dict(fields, v=2), dict(fields, extra=1), dict(fields, rotated_at=1.5),
                    dict(fields, agent_uuid=AGENT), dict(fields, old_key_id="ak-x")):
            self.refused("malformed", signing.sign_rotation, bad, self.key)
        self.refused("malformed", signing.verify_rotation, {k: v for k, v in self.rotation().items() if k != "signature"},
                     self.public, agent=AGENT)
        # A rotation statement is not a message, even with the right key.
        as_message = dict(fields, signature=signing.sign(self.key, signing.MESSAGE_NAMESPACE,
                                                         json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()))
        self.refused("bad_signature", signing.verify_rotation, as_message, self.public, agent=AGENT)

    def test_a_receiver_follows_its_own_pin(self):
        new = {"public_key": self.other_public}
        self.assertEqual(signing.resolve_pin(None, new, [], agent=AGENT), "first-use")
        self.assertEqual(signing.resolve_pin(self.other_public, new, [], agent=AGENT), "pinned")
        self.assertEqual(signing.resolve_pin(self.public, new, [self.rotation()], agent=AGENT), "rotated")
        # A hub that presents another key without the old key's word for it:
        self.refused("key_mismatch", signing.resolve_pin, self.public, new, [], agent=AGENT)
        self.refused("key_mismatch", signing.resolve_pin, self.public, new,
                     [dict(self.rotation(), rotated_at=NOW + 5)], agent=AGENT)
        self.refused("key_mismatch", signing.resolve_pin, self.public, new, [self.rotation()], agent="a_" + "1" * 32)
        self.refused("key_mismatch", signing.resolve_pin, self.public, new, ["junk", None, {}], agent=AGENT)
        self.refused("malformed_key", signing.resolve_pin, None, {"public_key": "junk"}, [], agent=AGENT)

    def test_a_chain_of_rotations_is_followed_in_any_order_and_bounded(self):
        third = self.root / "three" / "key"
        signing.generate_key(third)
        third_public = signing.public_key(third)
        first = self.rotation()
        second = signing.sign_rotation(signing.rotation(agent=AGENT, old_public=self.other_public,
                                                       new_public=third_public, rotated_at=NOW + 1), self.other)
        self.assertEqual(signing.resolve_pin(self.public, {"public_key": third_public}, [second, first], agent=AGENT),
                         "rotated")
        self.refused("key_mismatch", signing.resolve_pin, self.public, {"public_key": third_public}, [first], agent=AGENT)
        padding = [{"old_key_id": "ak-" + "A" * 16}] * 16
        self.assertEqual(signing.resolve_pin(self.public, {"public_key": self.other_public}, padding[:15] + [first],
                                             agent=AGENT), "rotated")
        self.refused("key_mismatch", signing.resolve_pin, self.public, {"public_key": self.other_public},
                     padding + [first], agent=AGENT)


class Labels(Keys):
    def test_a_verified_message_names_the_agent_its_uuid_and_its_key(self):
        line = signing.label("verified", name="ada", agent=AGENT, key=self.key_id, pin="pinned")
        self.assertEqual(line, "Signature: VERIFIED. Signed by agent ada (uuid 01234567-89ab-cdef-0123-456789abcdef, "
                               "key %s)." % self.key_id)
        first = signing.label("verified", name="ada", agent=AGENT, key=self.key_id, pin="first-use")
        self.assertTrue(first.endswith("; first message seen under this key."))

    def test_an_unsigned_message_is_called_device_only(self):
        self.assertEqual(signing.label("unsigned"), "Signature: NONE. Device-only: the hub authenticated the sending "
                                                    "device, and nothing shows which of its agents wrote this.")

    def test_an_invalid_one_gives_its_reason_and_other_outcomes_are_errors(self):
        self.assertEqual(signing.label("invalid", reason="wrong_body"), "Signature: INVALID (wrong_body). Not delivered.")
        with self.assertRaises(ValueError):
            signing.label("silent")


class HubFixture(Keys):
    def setUp(self):
        self.state = tempfile.TemporaryDirectory(prefix="bus-signing-hub-")
        self.addCleanup(self.state.cleanup)
        self.now = [float(NOW)]
        self.hub = Broker(self.state.name, clock=lambda: self.now[0])
        self.alice = self.device("alice")
        self.bob = self.device("bob")
        self.a = self.register(self.alice, "alice")
        self.b = self.register(self.bob, "bob")
        self.enroll(self.alice, self.a, self.public)

    def call(self, op, token=None, **fields):
        result = self.hub.handle(self.hub.admin_token if token is None else token, {"op": op, **fields})
        self.assertTrue(result.get("ok"), result)
        return result

    def refuse(self, op, token=None, code=None, text=None, **fields):
        result = self.hub.handle(self.hub.admin_token if token is None else token, {"op": op, **fields})
        self.assertFalse(result.get("ok"), result)
        if code:
            self.assertEqual(result["code"], code, result)
        if text:
            self.assertIn(text, result["error"])
        return result

    def device(self, name, bus="general"):
        invite = self.call("invite", bus=bus)
        return self.call("redeem", token="", invite=invite["invite"], device=name)["token"]

    def register(self, token, name, bus="general"):
        return self.call("register", token=token, session_key=name, name=name, bus=bus)["id"]

    def enroll(self, token, agent, public, **extra):
        return self.call("key_enroll", token=token, agent=agent, public_key=public, **extra)

    def envelope(self, body="hello", **changes):
        values = dict(agent=self.a, name="alice", bus="general", recipient=self.b, body=body, key=self.key_id,
                      sent_at=int(self.now[0]), nonce=None)
        values.update(changes)
        return signing.sign_envelope(signing.envelope(**values), self.key)

    def send(self, body="hello", signed="sign", **fields):
        request = dict(token=self.alice, sender=self.a, target=self.b, bus="general", message=body)
        if signed == "sign":
            signed = self.envelope(body)
        if signed is not None:
            request["signed"] = signed
        request.update(fields)
        return request

    def poll(self, token=None, agent=None):
        return self.call("poll", token=token or self.bob, agent=agent or self.b)["messages"]


class HubIngest(HubFixture):
    def test_a_new_hub_requires_signatures_and_says_so(self):
        result = self.call("register", token=self.alice, session_key="alice", name="alice", bus="general")
        self.assertEqual(result["signing"], {"protocol": signing.PROTOCOL, "mode": "require", "key_id": self.key_id,
                                             "agent_uuid": signing.agent_uuid(self.a)})
        fresh = self.call("register", token=self.bob, session_key="bob", name="bob", bus="general")
        self.assertIsNone(fresh["signing"]["key_id"])
        general = next(bus for bus in self.call("snapshot")["buses"] if bus["name"] == "general")
        self.assertEqual(general["signing"], "require")

    def test_an_unsigned_message_is_refused_and_nothing_is_queued(self):
        self.refuse("send", code="signature_required", **self.send(signed=None))
        self.assertEqual(self.poll(), [])
        refusal = self.refuse("send", code="bad_signature", **self.send("x", signed=self.envelope("y")))
        self.assertEqual(refusal["error"], "signature refused: wrong_body")

    def test_a_signed_message_is_accepted_and_delivered_with_its_signature_and_key(self):
        request = self.send("hello bob")
        accepted = self.call("send", **request)
        (message,) = self.poll()
        self.assertEqual(message["id"], accepted["id"])
        self.assertEqual(message["signed"], request["signed"])
        self.assertEqual(message["signing"], "require")
        self.assertEqual(message["sender_key"]["public_key"], self.public)
        self.assertEqual(message["sender_key"]["key_id"], self.key_id)
        self.assertIsNone(message["sender_key"]["revoked_at"])
        self.assertEqual(message["key_rotations"], [])
        # The receiver decides for itself, from what it was handed.
        verdict = signing.decide("require", message["signed"], message["message"],
                                 lookup=lambda key: message["sender_key"], seen=lambda nonce: False,
                                 now=int(self.now[0]), agent=message["sender"]["id"], name=message["sender"]["name"],
                                 bus=message["bus"], recipient=self.b, conversation=None, in_reply_to=None)
        self.assertEqual(verdict, ("accept", "verified"))

    def test_a_changed_body_recipient_bus_name_or_agent_is_refused(self):
        signed = self.envelope("pay 100")
        self.refuse("send", code="bad_signature", text="wrong_body", **self.send("pay 900", signed=signed))
        carol = self.register(self.bob, "carol")
        self.refuse("send", code="bad_signature", text="wrong_recipient", **self.send("pay 100", signed=signed, target=carol))
        self.call("create", bus="side")
        elsewhere = self.envelope("pay 100", bus="side")
        self.refuse("send", code="bad_signature", text="wrong_bus", **self.send("pay 100", signed=elsewhere))
        self.refuse("send", code="bad_signature", text="wrong_name",
                    **self.send("pay 100", signed=self.envelope("pay 100", name="bob")))
        mallory = self.register(self.alice, "mallory")
        # Another agent of the same device cannot send under alice's signature...
        self.refuse("send", code="bad_signature", text="unknown_key", **self.send("pay 100", signed=signed, sender=mallory))
        # ...and alice's device cannot enrol alice's key for it either.
        self.refuse("key_enroll", token=self.alice, code="conflict", agent=mallory, public_key=self.public)
        self.assertEqual(self.poll() + self.poll(agent=carol), [])
        self.call("send", **self.send("pay 100", signed=signed))

    def test_a_name_the_hub_resolves_must_resolve_to_the_signed_recipient(self):
        carol = self.register(self.bob, "carol")
        self.refuse("send", code="bad_signature", text="wrong_recipient", **self.send(target="carol"))
        self.call("send", **self.send(target="bob"))
        self.assertEqual(self.poll(agent=carol), [])

    def test_a_reused_nonce_is_refused_until_it_could_no_longer_be_accepted(self):
        signed = self.envelope()
        self.call("send", **self.send(signed=signed))
        self.refuse("send", code="bad_signature", text="replay", **self.send(signed=signed))
        self.now[0] += 301
        self.refuse("send", code="bad_signature", text="stale", **self.send(signed=signed))
        self.call("send", **self.send())
        with sqlite3.connect(Path(self.state.name) / "bus.sqlite3") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM signed_nonces").fetchone()[0], 1)

    def test_a_refused_signature_does_not_use_up_its_nonce(self):
        signed = self.envelope("hello")
        self.refuse("send", code="bad_signature", text="wrong_body", **self.send("other", signed=signed))
        self.call("send", **self.send("hello", signed=signed))

    def test_a_time_outside_the_window_is_refused(self):
        self.refuse("send", code="bad_signature", text="stale", **self.send(signed=self.envelope(sent_at=NOW - 301)))
        self.refuse("send", code="bad_signature", text="from_the_future",
                    **self.send(signed=self.envelope(sent_at=NOW + 301)))
        self.call("send", **self.send(signed=self.envelope(sent_at=NOW - 300)))

    def test_a_key_the_registry_does_not_hold_is_refused(self):
        fields = signing.envelope(agent=self.a, name="alice", bus="general", recipient=self.b, body="hello",
                                  key=signing.key_id(base64.urlsafe_b64decode(self.other_public + "=")), sent_at=NOW)
        self.refuse("send", code="bad_signature", text="unknown_key",
                    **self.send(signed=signing.sign_envelope(fields, self.other)))
        forged = signing.envelope(agent=self.a, name="alice", bus="general", recipient=self.b, body="hello",
                                  key=self.key_id, sent_at=NOW)
        forged["signature"] = signing.sign(self.other, signing.MESSAGE_NAMESPACE, signing.canonical(forged))
        self.refuse("send", code="bad_signature", text="bad_signature", **self.send(signed=forged))

    def test_a_malformed_envelope_is_refused_without_an_internal_error(self):
        for bad in ("text", 5, [], {}, {"signature": "x"}, dict(self.envelope(), extra=1)):
            self.refuse("send", code="bad_signature", text="malformed", **self.send(signed=bad))

    def test_a_reply_is_bound_to_its_conversation_and_the_message_it_answers(self):
        sent = self.call("send", **self.send())
        (message,) = self.poll()
        self.call("ack", token=self.bob, agent=self.b, id=message["id"], lease=message["lease"], status="delivered")
        self.enroll(self.bob, self.b, self.other_public)
        other_id = signing.key_id(base64.urlsafe_b64decode(self.other_public + "="))

        def answer(**changes):
            values = dict(agent=self.b, name="bob", bus="general", recipient=self.a, body="hi alice", key=other_id,
                          sent_at=NOW, conversation=sent["conversation_id"], in_reply_to=sent["id"])
            values.update(changes)
            return signing.sign_envelope(signing.envelope(**values), self.other)

        reply = dict(token=self.bob, sender=self.b, id=sent["id"], message="hi alice")
        self.refuse("reply", code="signature_required", **reply)
        self.refuse("reply", code="bad_signature", text="wrong_conversation", signed=answer(conversation="c_other"), **reply)
        self.refuse("reply", code="bad_signature", text="wrong_conversation", signed=answer(conversation=None), **reply)
        self.refuse("reply", code="bad_signature", text="wrong_conversation", signed=answer(in_reply_to=None), **reply)
        self.refuse("reply", code="bad_signature", text="wrong_recipient", signed=answer(recipient=self.b), **reply)
        good = answer()
        self.call("reply", signed=good, **reply)
        (received,) = self.poll(self.alice, self.a)
        self.assertEqual(received["signed"], good)
        self.assertEqual((received["conversation_id"], received["in_reply_to"]), (sent["conversation_id"], sent["id"]))
        # A reply lifted into a new conversation is not a valid first message.
        self.refuse("send", code="bad_signature", text="wrong_conversation", token=self.bob, sender=self.b,
                    target=self.a, bus="general", message="hi alice", signed=answer(nonce="ef" * 16))

    def test_an_idempotent_reply_retry_is_answered_before_the_replay_check(self):
        sent = self.call("send", **self.send())
        (message,) = self.poll()
        self.enroll(self.bob, self.b, self.other_public)
        other_id = signing.key_id(base64.urlsafe_b64decode(self.other_public + "="))
        signed = signing.sign_envelope(signing.envelope(
            agent=self.b, name="bob", bus="general", recipient=self.a, body="hi", key=other_id, sent_at=NOW,
            conversation=sent["conversation_id"], in_reply_to=sent["id"]), self.other)
        request = dict(token=self.bob, sender=self.b, id=sent["id"], message="hi", request_id="r1", signed=signed)
        first = self.call("reply", **request)
        self.assertEqual(self.call("reply", **request)["id"], first["id"])
        self.assertEqual(len(self.poll(self.alice, self.a)), 1)


class HubModes(HubFixture):
    def test_warn_accepts_unsigned_and_still_refuses_a_wrong_signature(self):
        self.assertEqual(self.call("signing_set", bus="general", mode="warn"), {"ok": True, "bus": "general", "signing": "warn"})
        self.call("send", **self.send("plain", signed=None))
        (message,) = self.poll()
        self.assertNotIn("signed", message)
        self.assertEqual(message["signing"], "warn")
        self.call("ack", token=self.bob, agent=self.b, id=message["id"], lease=message["lease"], status="delivered")
        self.refuse("send", code="bad_signature", text="wrong_body", **self.send("x", signed=self.envelope("y")))
        self.call("send", **self.send("signed"))
        self.assertIn("signed", self.poll()[0])

    def test_off_ignores_signatures_and_does_not_pass_them_on(self):
        self.call("signing_set", bus="general", mode="off")
        self.call("send", **self.send("plain", signed=None))
        (message,) = self.poll()
        self.call("ack", token=self.bob, agent=self.b, id=message["id"], lease=message["lease"], status="delivered")
        self.call("send", **self.send("x", signed={"not": "checked"}))
        (message,) = self.poll()
        self.assertNotIn("signed", message)
        self.assertNotIn("sender_key", message)
        self.assertEqual(message["signing"], "off")

    def test_only_the_hub_or_bus_owner_sets_the_mode_and_only_to_a_mode(self):
        self.refuse("signing_set", token=self.alice, code="forbidden", bus="general", mode="off")
        for bus in (None, 5, [], {}):
            self.refuse("signing_set", code="forbidden", bus=bus, mode="warn")
        self.refuse("signing_set", bus="general", mode="strict")
        self.refuse("signing_set", code="forbidden", bus="absent", mode="warn")
        self.assertEqual(self.call("register", token=self.alice, session_key="alice", name="alice")["signing"]["mode"], "require")

    def test_a_bus_made_later_takes_the_default_and_the_owner_can_set_another(self):
        self.call("create", bus="later")
        buses = {bus["name"]: bus["signing"] for bus in self.call("snapshot")["buses"]}
        self.assertEqual(buses, {"general": "require", "later": "require"})
        with mock.patch.dict(os.environ, {"BUS_SIGNING_DEFAULT": "warn"}), tempfile.TemporaryDirectory() as state:
            hub = Broker(state)
            hub.handle(hub.admin_token, {"op": "create", "bus": "later"})
            snapshot = hub.handle(hub.admin_token, {"op": "snapshot"})
            self.assertEqual({bus["name"]: bus["signing"] for bus in snapshot["buses"]}, {"general": "warn", "later": "warn"})
        with mock.patch.dict(os.environ, {"BUS_SIGNING_DEFAULT": "sometimes"}), tempfile.TemporaryDirectory() as state:
            with self.assertRaises(ValueError):
                Broker(state)

    def test_a_bus_that_existed_before_signing_is_warn_until_raised(self):
        with tempfile.TemporaryDirectory() as state:
            Broker(state)
            with sqlite3.connect(Path(state) / "bus.sqlite3") as db:      # as an earlier release left it
                db.execute("DROP TABLE bus_signing")
                db.execute("INSERT INTO buses(name,visibility) VALUES('old','private')")
            hub = Broker(state)
            snapshot = hub.handle(hub.admin_token, {"op": "snapshot"})
            self.assertEqual({bus["name"]: bus["signing"] for bus in snapshot["buses"]}, {"general": "warn", "old": "warn"})
            hub.handle(hub.admin_token, {"op": "create", "bus": "new"})
            hub.handle(hub.admin_token, {"op": "signing_set", "bus": "old", "mode": "require"})
            snapshot = hub.handle(hub.admin_token, {"op": "snapshot"})
            self.assertEqual({bus["name"]: bus["signing"] for bus in snapshot["buses"]},
                             {"general": "warn", "new": "require", "old": "require"})


class HubChat(Keys):
    def test_a_persons_message_carries_the_bus_mode_and_the_agents_answer_must_be_signed(self):
        environment = {"BUS_GATEWAY_SHARED_SECRET": "s" * 40, "BUS_READER_USERS": json.dumps({"ada": "ada"}),
                       "BUS_CHAT_READERS": json.dumps({"ada": {"identity": "ada", "buses": ["general"]}})}
        with mock.patch.dict(os.environ, environment), tempfile.TemporaryDirectory() as state:
            hub = Broker(state, clock=lambda: float(NOW))

            def call(token, op, ok=True, **fields):
                context = {"reader": "ada", "reader_hash": "a" * 64} if token != hub.admin_token else {}
                result = hub.handle(token, {"op": op, **fields}, **context)
                self.assertEqual(result.get("ok"), ok, result)
                return result

            agent = call(hub.admin_token, "register", session_key="helper", name="helper", bus="general")["id"]
            call(hub.admin_token, "key_enroll", agent=agent, public_key=self.public)
            person = hub.browser_session("ada", "a" * 64, None)["token"]
            chat = call(person, "chat_open", bus="general", agent=agent)["chat"]["id"]
            asked = call(person, "chat_send", chat=chat, request_id="11111111-1111-4111-8111-111111111111", message="are you there?")["message"]["id"]
            (message,) = call(hub.admin_token, "poll", agent=agent)["messages"]
            self.assertEqual((message["sender_type"], message["signing"]), ("human", "require"))
            self.assertNotIn("signed", message)

            def answer(**changes):
                values = dict(agent=agent, name="helper", bus="general", recipient="human.ada", body="yes", key=self.key_id,
                              sent_at=NOW, conversation=chat, in_reply_to=asked)
                values.update(changes)
                return signing.sign_envelope(signing.envelope(**values), self.key)

            reply = dict(sender=agent, id=asked, message="yes")
            self.assertEqual(call(hub.admin_token, "reply", ok=False, **reply)["code"], "signature_required")
            self.assertIn("wrong_recipient", call(hub.admin_token, "reply", ok=False, signed=answer(recipient="human.eve"), **reply)["error"])
            self.assertIn("wrong_conversation", call(hub.admin_token, "reply", ok=False, signed=answer(conversation=None), **reply)["error"])
            self.assertEqual(call(hub.admin_token, "reply", signed=answer(), **reply)["status"], "replied")


class HubRegistry(HubFixture):
    def other_id(self):
        return signing.key_id(base64.urlsafe_b64decode(self.other_public + "="))

    def test_enrolment_is_idempotent_owned_and_validated(self):
        again = self.enroll(self.alice, self.a, self.public)
        record = {"key_id": self.key_id, "public_key": self.public, "created_at": float(NOW), "revoked_at": None,
                  "reason": None, "prev_key_id": None}
        self.assertEqual(again, {"ok": True, "agent": self.a, "agent_uuid": signing.agent_uuid(self.a),
                                 "protocol": signing.PROTOCOL, "key": record})
        first = self.enroll(self.bob, self.b, self.other_public)
        self.assertEqual(first, {"ok": True, "agent": self.b, "agent_uuid": signing.agent_uuid(self.b),
                                 "protocol": signing.PROTOCOL, "key": dict(record, key_id=self.other_id(),
                                                                         public_key=self.other_public)})
        self.call("key_revoke", token=self.bob, agent=self.b, key_id=self.other_id())
        # The hub's owner may read any agent's keys; another device may not.
        self.assertEqual(self.call("key_list", agent=self.a),
                         {"ok": True, "agent": self.a, "agent_uuid": signing.agent_uuid(self.a), "keys": [record], "rotations": []})
        self.refuse("key_enroll", token=self.bob, code="not_found", agent=self.a, public_key=self.other_public)
        for bad in ("short", None, "A" * 43, self.public + "="):
            self.refuse("key_enroll", token=self.bob, agent=self.b, public_key=bad)
        # A second key needs the first key's word, or the first key's revocation.
        self.refuse("key_enroll", token=self.alice, code="conflict", agent=self.a, public_key=self.other_public)
        listed = self.call("key_list", token=self.alice, agent=self.a)
        self.assertEqual([key["key_id"] for key in listed["keys"]], [self.key_id])
        self.refuse("key_list", token=self.bob, code="not_found", agent=self.a)

    def rotate(self):
        statement = signing.sign_rotation(signing.rotation(agent=self.a, old_public=self.public,
                                                          new_public=self.other_public, rotated_at=NOW), self.key)
        return statement, self.enroll(self.alice, self.a, self.other_public, rotation=statement)

    def test_rotation_needs_the_old_keys_signature_and_retires_it(self):
        forged = signing.rotation(agent=self.a, old_public=self.public, new_public=self.other_public, rotated_at=NOW)
        forged["signature"] = signing.sign(self.other, signing.ROTATION_NAMESPACE,
                                           json.dumps(forged, sort_keys=True, separators=(",", ":")).encode())
        refusal = self.refuse("key_enroll", token=self.alice, code="bad_signature", agent=self.a,
                              public_key=self.other_public, rotation=forged)
        self.assertEqual(refusal["error"], "rotation refused: bad_signature")
        third = self.root / "hub-third" / "key"
        if not third.exists():
            signing.generate_key(third)
        # A statement names one new key; it does not enrol a different one.
        honest = signing.sign_rotation(signing.rotation(agent=self.a, old_public=self.public,
                                                       new_public=self.other_public, rotated_at=NOW), self.key)
        self.refuse("key_enroll", token=self.alice, code="invalid_request", text="names another key", agent=self.a,
                    public_key=signing.public_key(third), rotation=honest)
        self.assertEqual(len(self.call("key_list", token=self.alice, agent=self.a)["keys"]), 1)
        statement, result = self.rotate()
        self.assertEqual(result["key"]["prev_key_id"], self.key_id)
        self.assertEqual(result["agent"], self.a)
        self.now[0] += 10
        self.refuse("send", code="bad_signature", text="superseded_key", **self.send())
        fields = signing.envelope(agent=self.a, name="alice", bus="general", recipient=self.b, body="hello",
                                  key=self.other_id(), sent_at=int(self.now[0]))
        self.call("send", **self.send(signed=signing.sign_envelope(fields, self.other)))
        (message,) = self.poll()
        self.assertEqual(message["sender_key"]["key_id"], self.other_id())
        self.assertEqual(message["key_rotations"], [statement])
        listed = self.call("key_list", token=self.alice, agent=self.a)
        self.assertEqual([(key["key_id"], key["reason"]) for key in listed["keys"]],
                         [(self.key_id, "rotated"), (self.other_id(), None)])
        self.assertEqual(listed["rotations"], [statement])
        self.refuse("key_enroll", token=self.alice, code="conflict", agent=self.a, public_key=self.public)

    def test_a_message_signed_before_a_rotation_still_reaches_its_receiver_as_valid(self):
        self.call("send", **self.send())
        self.now[0] += 5
        self.rotate()
        (message,) = self.poll()
        self.assertEqual(message["sender_key"]["key_id"], self.key_id)
        self.assertEqual(message["sender_key"]["reason"], "rotated")
        verdict = signing.decide("require", message["signed"], message["message"],
                                 lookup=lambda key: message["sender_key"], seen=lambda nonce: False,
                                 now=int(self.now[0]), agent=self.a, name="alice", bus="general",
                                 recipient=self.b, conversation=None, in_reply_to=None)
        self.assertEqual(verdict, ("accept", "verified"))

    def test_a_revoked_key_is_refused_and_a_new_one_can_then_be_enrolled(self):
        self.call("send", **self.send("before"))
        self.refuse("key_revoke", token=self.bob, code="not_found", agent=self.a, key_id=self.key_id)
        self.refuse("key_revoke", token=self.alice, code="not_found", agent=self.a, key_id=self.other_id())
        self.assertEqual(self.call("key_revoke", token=self.alice, agent=self.a, key_id=self.key_id),
                         {"ok": True, "agent": self.a, "key_id": self.key_id, "revoked": True})
        # With no active key there is nothing for a rotation to hand over from.
        orphan = signing.sign_rotation(signing.rotation(agent=self.a, old_public=self.public,
                                                       new_public=self.other_public, rotated_at=NOW), self.key)
        self.refuse("key_enroll", token=self.alice, code="conflict", text="no active key", agent=self.a,
                    public_key=self.other_public, rotation=orphan)
        self.call("key_revoke", token=self.alice, agent=self.a, key_id=self.key_id)       # idempotent
        self.refuse("send", code="bad_signature", text="revoked_key", **self.send("after"))
        (queued,) = self.poll()
        self.assertEqual(queued["sender_key"]["reason"], "revoked")
        self.assertIsNotNone(queued["sender_key"]["revoked_at"])
        self.assertIsNone(self.call("register", token=self.alice, session_key="alice", name="alice")["signing"]["key_id"])
        self.refuse("key_enroll", token=self.alice, code="conflict", agent=self.a, public_key=self.public)
        reset = self.enroll(self.alice, self.a, self.other_public)
        self.assertIsNone(reset["key"]["prev_key_id"])

    def test_an_agent_cannot_enrol_keys_without_end(self):
        import bus_broker
        with mock.patch.object(bus_broker, "MAX_AGENT_KEYS", 2):
            self.rotate()                                   # the second key
            third = self.root / "hub-limit" / "key"
            if not third.exists():
                signing.generate_key(third)
            statement = signing.sign_rotation(signing.rotation(agent=self.a, old_public=self.other_public,
                                                              new_public=signing.public_key(third), rotated_at=NOW), self.other)
            self.refuse("key_enroll", token=self.alice, code="limit", agent=self.a,
                        public_key=signing.public_key(third), rotation=statement)
        with mock.patch.object(bus_broker, "MAX_AGENT_KEYS", 3):
            self.enroll(self.alice, self.a, signing.public_key(third), rotation=statement)

    def test_the_hub_owner_can_revoke_any_agents_key(self):
        self.call("key_revoke", agent=self.a, key_id=self.key_id)
        self.refuse("send", code="bad_signature", text="revoked_key", **self.send())

    def test_a_rotated_key_can_still_be_revoked_outright(self):
        self.call("send", **self.send())
        self.now[0] += 5
        self.rotate()
        self.call("key_revoke", token=self.alice, agent=self.a, key_id=self.key_id)
        (message,) = self.poll()
        self.assertEqual(message["sender_key"]["reason"], "revoked")


if __name__ == "__main__":
    unittest.main()
