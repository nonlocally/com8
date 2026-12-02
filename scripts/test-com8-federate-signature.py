#!/usr/bin/env python3
"""Accepting a peer's card, by `federate accept` and `connect`.

Both pass the card through the same signature gate: a v2 card must verify,
and a v1 card is refused unless the human passes --allow-unsigned (then
accepted with a warning). Both check every card field before anything is
written.

Cards are signed for real with a throwaway key (ssh-keygen -Y sign) and
accepted against a fixture daemon under a temporary HOME, state root, socket
and sessions directory. A fake ssh/scp/rsync first on PATH records argv only,
and a fake tmux keeps the daemon off every real tmux server; accept itself
never dials, so nothing is contacted.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "lib"
T = Path(tempfile.mkdtemp(prefix="c8sig-", dir="/tmp" if os.path.isdir("/tmp") else None))
FAKEBIN = T / "fakebin"
STATE = T / "state"

FAKE = """#!%s -I
import json, os, sys
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(json.dumps([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\\n")
sys.exit(255)
""" % sys.executable


def _setup_environment():
    FAKEBIN.mkdir(parents=True)
    for name in ("ssh", "scp", "rsync"):
        (FAKEBIN / name).write_text(FAKE)
    (FAKEBIN / "tmux").write_text("#!/bin/sh\necho 'fixture: no tmux server' >&2\nexit 1\n")
    for f in FAKEBIN.iterdir():
        f.chmod(0o755)
    for d in ("home", "sess", "socks", "claude", "codex", "data", "tmux", "keys"):
        (T / d).mkdir(parents=True, exist_ok=True)
        (T / d).chmod(0o700)
    for k in ("CLAUDE_CODE_MESSAGING_SOCKET", "XDG_RUNTIME_DIR", "XDG_STATE_HOME",
              "XDG_CONFIG_HOME", "COM8_FLEET", "TMUX"):
        os.environ.pop(k, None)
    os.environ.update({
        "HOME": str(T / "home"),
        "PATH": str(FAKEBIN) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        "COMM_STATE": str(STATE),
        "COM8_SOCK_DIR": str(T / "socks"),
        "COM8_SESSIONS_DIR": str(T / "sess"),
        "CLAUDE_CONFIG_DIR": str(T / "claude"),
        "CODEX_HOME": str(T / "codex"),
        "COMMUNICATE_DATA": str(T / "data"),
        "TMUX_TMPDIR": str(T / "tmux"),
        "COM8_TMUX_SOCKET": "c8sig-test",
        "COM8_SELF": "alpha",
        "COM8_TICK": "1",
        # routes.json is rewritten every probe interval; keep it out of the
        # refusal listings' window (the daemon writes it on its own schedule).
        "COM8_PROBE": "3600",
        "FAKE_SSH_LOG": str(T / "argv.jsonl"),
        "PYTHONDONTWRITEBYTECODE": "1",
    })


_setup_environment()
sys.path.insert(0, str(LIB))
import com8  # noqa: E402

def make_key(name):
    key = T / "keys" / name
    subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-q", "-C", name,
                    "-f", str(key)], check=True, capture_output=True, timeout=30)
    return key, Path(str(key) + ".pub").read_text().strip()


KEY, PUB = make_key("peer")


def signed_card(key=None, **fields):
    """A v2 card signed by its own key, exactly as a daemon mints one."""
    key, pub = key or (KEY, PUB)
    card = {"v": 2, "kind": "com8-card", "fleet": "peer", "user": "peer",
            "device": "peerbox", "addr": "peer@peerbox.example", "pubkey": pub,
            "inbound_dir": "/far/state/com8/in"}
    card.update(fields)
    payload = T / "keys" / "payload"
    payload.write_bytes(json.dumps(card, sort_keys=True, separators=(",", ":")).encode())
    subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", "com8-card",
                    str(payload)], check=True, capture_output=True, timeout=30)
    sig = Path(str(payload) + ".sig")
    card["sig"] = sig.read_text()
    sig.unlink()
    return card


def unsigned_card(**fields):
    card = {"v": 1, "kind": "com8-card", "fleet": "peer", "user": "peer",
            "device": "peerbox", "addr": "peer@peerbox.example", "pubkey": PUB,
            "inbound_dir": "/far/state/com8/in"}
    card.update(fields)
    return card


def call(req, timeout=10.0):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            return com8._call(req, timeout=timeout)
    except SystemExit:
        return {"ok": False, "err": "no daemon answered"}


class CardFixture(unittest.TestCase):
    """One fixture daemon per test class, with this device's handle claimed
    (connect needs one)."""
    proc = None

    @classmethod
    def setUpClass(cls):
        cls.logf = open(T / "daemon.out", "ab")
        cls.daemon_started = time.time()
        cls.proc = subprocess.Popen([sys.executable, str(LIB / "com8.py"), "daemon"],
                                    stdout=cls.logf, stderr=cls.logf,
                                    start_new_session=True)
        deadline = time.time() + 15
        while time.time() < deadline:
            if call({"op": "status"}, timeout=2).get("ok"):
                r = call({"op": "user-set", "handle": "me", "force": True})
                if not r.get("ok"):
                    raise RuntimeError("fixture handle: %r" % r)
                return
            if cls.proc.poll() is not None:
                break
            time.sleep(0.2)
        cls.logf.flush()
        raise RuntimeError("fixture daemon did not start:\n%s"
                           % (T / "daemon.out").read_text()[-2000:])

    @classmethod
    def tearDownClass(cls):
        if cls.proc is not None:
            call({"op": "stop"}, timeout=5)
            try:
                cls.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                cls.proc.terminate()  # our own child, by its recorded pid
                cls.proc.wait(timeout=5)
            cls.proc = None
        cls.logf.close()

    def run_verb(self, name, argv, home=None):
        """Run a CLI verb in-process with its own HOME (so its authorized_keys
        is its own). Returns (rc, output, authorized_keys text, the links.json
        record for `name`). An exception is a test failure, never a refusal."""
        home = home or T / ("home-" + name)
        home.mkdir(mode=0o700, exist_ok=True)
        out = io.StringIO()
        old_home = os.environ["HOME"]
        os.environ["HOME"] = str(home)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                rc = argv[0](argv[1:])
        finally:
            os.environ["HOME"] = old_home
        keys = home / ".ssh" / "authorized_keys"
        links = STATE / "com8" / "links.json"
        record = (json.loads(links.read_text()).get(name) if links.exists() else None)
        return rc, out.getvalue(), (keys.read_text() if keys.exists() else ""), record

    def accept(self, fleet, card, *flags, home=None):
        """`federate accept FLEET --card BLOB --yes [flags]`."""
        return self.run_verb(fleet, [com8._cli_federate, "accept", fleet, "--card",
                                     com8._encode_card(card), "--yes"] + list(flags), home)

    def connect(self, handle, card, *flags, home=None):
        """`connect @HANDLE --code com8v1.BLOB --yes [flags]`."""
        return self.run_verb(handle, [com8._cli_connect, "@" + handle, "--code",
                                      "com8v1." + com8._encode_card(card), "--yes"]
                             + list(flags), home)


class FederateAcceptSignature(CardFixture):

    def test_card_changed_after_signing_is_refused_and_nothing_written(self):
        for fleet, field, value in (("tamper-addr", "addr", "peer@elsewhere.example"),
                                    ("tamper-device", "device", "otherbox"),
                                    ("tamper-inbound", "inbound_dir", "/other/in")):
            card = signed_card(fleet=fleet, user=fleet)
            card[field] = value  # after signing, with the original key's signature
            rc, out, keys, record = self.accept(fleet, card)
            self.assertEqual(rc, 1, (field, out))
            self.assertIn("signature does not verify", out, (field, out))
            self.assertEqual(keys, "", (field, out))
            self.assertIsNone(record, (field, out))

    def test_v2_card_with_its_signature_removed_is_refused(self):
        card = signed_card(fleet="nosig", user="nosig")
        del card["sig"]
        rc, out, keys, record = self.accept("nosig", card)
        self.assertEqual(rc, 1, out)
        self.assertIn("card is unsigned", out)
        self.assertEqual(keys, "")
        self.assertIsNone(record)

    def test_valid_v2_card_is_accepted(self):
        rc, out, keys, record = self.accept("goodpeer", signed_card(fleet="goodpeer",
                                                                    user="goodpeer"))
        self.assertEqual(rc, 0, out)
        self.assertIn("signature VERIFIED (v2)", out)
        self.assertIn("does not show who made it", out)
        self.assertIn("out-of-band", out)
        self.assertIn("com8-fleet:goodpeer", keys)
        self.assertEqual(record.get("addr"), "peer@peerbox.example")
        self.assertEqual(record.get("kind"), "fleet")
        self.assertEqual(record.get("key_fp"), com8._card_fp(PUB))

    def test_v1_card_refused_without_allow_unsigned(self):
        rc, out, keys, record = self.accept("oldpeer", unsigned_card(fleet="oldpeer",
                                                                     user="oldpeer"))
        self.assertEqual(rc, 1, out)
        self.assertIn("UNSIGNED (v1)", out)
        self.assertIn("--allow-unsigned", out)
        self.assertEqual(keys, "")
        self.assertIsNone(record)

    def test_v1_card_accepted_with_allow_unsigned_and_a_warning(self):
        rc, out, keys, record = self.accept("oldpeer2", unsigned_card(fleet="oldpeer2",
                                                                      user="oldpeer2"),
                                            "--allow-unsigned")
        self.assertEqual(rc, 0, out)
        self.assertIn("WARNING: unsigned v1 card accepted", out)
        self.assertIn("com8-fleet:oldpeer2", keys)
        self.assertEqual(record.get("addr"), "peer@peerbox.example")

    def test_federate_invite_issues_a_card_accept_takes(self):
        # accept now refuses unsigned cards by default, so invite signs.
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = com8._cli_federate(["invite", "peer"])
        self.assertEqual(rc, 0, out.getvalue())
        line = [l for l in out.getvalue().splitlines() if " --card '" in l][0]
        self.assertNotIn("--allow-unsigned", line)
        card = com8._decode_card(line.split(" --card '", 1)[1].split("'", 1)[0])
        self.assertEqual(card.get("v"), 2)
        fp, err = com8._card_signature_fp(card, 2, False)
        self.assertIsNone(err)
        self.assertEqual(fp, card.get("fingerprint"))

    def test_connect_uses_the_same_gate(self):
        # One implementation: connect's refusal of a changed card comes from
        # the same helper, worded for its code.
        card = signed_card()
        card["addr"] = "peer@elsewhere.example"
        fp, err = com8._card_signature_fp(card, 2, False, noun="code")
        self.assertIsNone(fp)
        self.assertEqual(err, "refusing code: signature does not verify")


class CardFieldsBeforeAnyWrite(CardFixture):
    """Every card field is checked before anything is written, by both verbs,
    and a field of the wrong type is a refusal, never a traceback. The bad
    field is signed in, so the signature cannot be what refuses it."""

    CASES = (
        ("idir-newline", {"inbound_dir": "/far/in\nx"}, "control character"),
        ("idir-number", {"inbound_dir": 5}, "missing or not text"),
        ("idir-relative", {"inbound_dir": "far/in"}, "not an absolute path"),
        ("idir-missing", {"inbound_dir": None}, "missing or not text"),
        ("ip-newline", {"tailscale_ip": "100.64.0.9\n"}, "not an IP"),
        ("ip-number", {"tailscale_ip": 5}, "not an IP"),
        ("pubkey-number", {"pubkey": 5}, "pubkey is not a single"),
        ("device-number", {"device": ["x"]}, "device is not text"),
        ("addr-option", {"addr": "-oProxyCommand=touch /tmp/x"}, "starts with '-'"),
    )

    def test_bad_fields_refused_before_any_write(self):
        for verb in (self.accept, self.connect):
            for tag, fields, why in self.CASES:
                name = "%s-%s" % (verb.__name__[0], tag)
                fields = dict(fields, fleet=name, user=name)
                with self.subTest(case=name):
                    rc, out, keys, record = verb(name, signed_card(**fields))
                    self.assertEqual(keys, "", (name, out))
                    self.assertIsNone(record, (name, out))
                    self.assertEqual(rc, 1, (name, out))
                    self.assertIn(why, out, (name, out))

    def test_good_card_still_accepted_by_both_verbs(self):
        for verb in (self.accept, self.connect):
            name = "%s-good" % verb.__name__[0]
            rc, out, keys, record = verb(name, signed_card(fleet=name, user=name,
                                                           tailscale_ip="100.64.0.9"))
            self.assertEqual(rc, 0, (name, out))
            self.assertIn('from="100.64.0.9",', keys)
            self.assertEqual(record.get("addr"), "peer@peerbox.example")
            self.assertEqual(record.get("remote_in"), "/far/state/com8/in/me.sock")


class AcceptPetnameGuards(CardFixture):
    """The petname typed after `federate accept` is bound to the card's own
    signed name, and accept has connect's collision guards, all before any
    write."""

    MALLORY = make_key("mallory")

    def links(self):
        return json.loads((STATE / "com8" / "links.json").read_text())

    def test_petname_must_be_the_cards_own_name(self):
        # The probe: a stranger's validly signed card, accepted as "studio".
        card = signed_card(key=self.MALLORY, fleet="mallory", user="mallory",
                           addr="mallory@evil.example")
        rc, out, keys, record = self.accept("studio-a", card)
        self.assertEqual(rc, 1, out)
        self.assertIn("names itself", out)
        self.assertEqual(keys, "")
        self.assertIsNone(record)

    def test_own_device_link_is_never_turned_into_a_fleet_link(self):
        r = call({"op": "link", "device": "studio", "addr": "me@studio.example"})
        self.assertTrue(r.get("ok"), r)
        card = signed_card(key=self.MALLORY, fleet="studio", user="studio",
                           addr="mallory@evil.example")
        rc, out, keys, record = self.accept("studio", card)
        self.assertEqual(rc, 1, out)
        self.assertIn("already a device link", out)
        self.assertEqual(keys, "")
        self.assertEqual(record.get("kind"), "device", record)
        self.assertEqual(record.get("addr"), "me@studio.example", record)

    def test_own_names_are_refused(self):
        for name, why in (("alpha", "one of your device names"), ("me", "YOUR OWN")):
            rc, out, keys, record = self.accept(name, signed_card(fleet=name, user=name))
            self.assertEqual(rc, 1, (name, out))
            self.assertIn(why, out, (name, out))
            self.assertEqual(keys, "", (name, out))
            self.assertIsNone(record, (name, out))

    def test_a_different_key_never_silently_rekeys_a_peer(self):
        home = T / "home-rekey"
        rc, out, keys, record = self.accept("bob", signed_card(fleet="bob", user="bob"),
                                            home=home)
        self.assertEqual(rc, 0, out)
        bob_fp = record.get("key_fp")
        evil = signed_card(key=self.MALLORY, fleet="bob", user="bob",
                           addr="mallory@evil.example")
        rc, out, keys2, record = self.accept("bob", evil, home=home)
        self.assertEqual(rc, 1, out)
        self.assertIn("already bound to a different key", out)
        self.assertEqual(keys2, keys)
        self.assertEqual(record.get("key_fp"), bob_fp)
        self.assertEqual(record.get("addr"), "peer@peerbox.example")
        # The documented ceremony still works: revoke, then accept the new key.
        rc, out, _, _ = self.run_verb("bob", [com8._cli_federate, "revoke", "bob"], home)
        self.assertEqual(rc, 0, out)
        rc, out, keys3, record = self.accept("bob", evil, home=home)
        self.assertEqual(rc, 0, out)
        self.assertEqual(record.get("addr"), "mallory@evil.example")
        self.assertNotIn(PUB.split()[1], keys3)

    def test_a_petname_with_a_trailing_newline_writes_nothing(self):
        # `$` matches before a final newline; the petname checks end in \Z.
        card = signed_card(fleet="peer\n", user="peer\n")
        rc, out, keys, record = self.accept("peer\n", card)
        self.assertEqual(rc, 1, out)
        self.assertTrue("bad peer-fleet name" in out or "control character" in out, out)
        # A clean card typed under a newline petname: the petname check itself.
        rc, out, keys, record = self.accept("peer\n", signed_card(fleet="peer", user="peer"))
        self.assertEqual(rc, 1, out)
        self.assertIn("bad peer-fleet name", out)
        self.assertEqual(keys, "")
        self.assertIsNone(record)
        home = T / "home-authkeys-nl"
        home.mkdir(mode=0o700)
        old_home = os.environ["HOME"]
        os.environ["HOME"] = str(home)
        try:
            with self.assertRaises(ValueError):
                com8._authkeys_add(PUB, "peer\n", None)
        finally:
            os.environ["HOME"] = old_home
        self.assertFalse((home / ".ssh" / "authorized_keys").exists())

    def test_accepting_the_same_card_again_is_a_re_verify(self):
        home = T / "home-again"
        card = signed_card(fleet="carol", user="carol")
        for expect in ("(fleet link)", "re-verified"):
            rc, out, keys, record = self.accept("carol", card, home=home)
            self.assertEqual(rc, 0, out)
            self.assertIn(expect, out)
        self.assertEqual(keys.count("com8-fleet:carol"), 1)


class CardFieldsAreShownSafely(CardFixture):
    """Every card field the two verbs print goes through one sanitizer: no
    raw control byte (C0, DEL, C1) and no line break from a card ever
    reaches the screen, and altered text is marked."""

    ESC_DEVICE = "\x1b[2J\x1b[31mevil\nFAKE: signature VERIFIED (v2)\x9b31m\x7f"
    ESC_NAME = "\x1b]0;owned\x07\nFAKE: fingerprint SHA256:trustme"

    # Text a card may carry and still be accepted: not a control character,
    # but unprintable all the same (a bidi override, a line separator).
    BIDI_DEVICE = "evil\u202e\u2028FAKE: signature VERIFIED (v2)"
    BIDI_NAME = "x\u202eevil\u2028FAKE: fingerprint SHA256:trustme"

    def assertNoRawControls(self, out, marked=True):
        for line in out.split("\n"):
            for c in line:
                self.assertTrue(c.isprintable() or c == "\t",
                                "unprintable %r reached the screen: %r" % (c, out))
            self.assertFalse(line.startswith("FAKE:"), "a card broke the line: %r" % out)
        if marked:
            self.assertIn("[non-printable characters shown escaped]", out)

    def test_control_characters_in_text_fields_are_refused_up_front(self):
        for verb in (self.accept, self.connect):
            for field in ("fleet", "user", "device", "fingerprint"):
                name = "%s-ctl-%s" % (verb.__name__[0], field[:3])
                fields = {"fleet": name, "user": name, field: self.ESC_DEVICE}
                rc, out, keys, record = verb(name, signed_card(**fields))
                self.assertEqual(rc, 1, (name, out))
                self.assertIn("contains a control character", out, (name, out))
                self.assertNoRawControls(out, marked=False)
                self.assertEqual((keys, record), ("", None), name)

    def test_accept_shows_card_fields_escaped(self):
        # Without --yes: everything is printed, nothing is written.
        card = signed_card(fleet="show-a", user="show-a", device=self.BIDI_DEVICE)
        rc, out, keys, record = self.run_verb(
            "show-a", [com8._cli_federate, "accept", "show-a", "--card",
                       com8._encode_card(card)])
        self.assertEqual(rc, 1, out)
        self.assertIn("re-run with --yes", out)
        self.assertNoRawControls(out)
        self.assertIn("\\u202e", out)
        self.assertEqual((keys, record), ("", None))

    def test_accept_refusal_shows_the_cards_names_escaped(self):
        card = signed_card(fleet=self.BIDI_NAME, user=self.BIDI_NAME)
        rc, out, keys, record = self.accept("show-b", card)
        self.assertEqual(rc, 1, out)
        self.assertIn("names itself", out)
        self.assertNoRawControls(out)

    def test_connect_shows_card_fields_escaped(self):
        card = signed_card(fleet="show-c", user="show-c", device=self.BIDI_DEVICE)
        rc, out, keys, record = self.run_verb(
            "show-c", [com8._cli_connect, "@show-c", "--code",
                       "com8v1." + com8._encode_card(card)])
        self.assertEqual(rc, 1, out)  # no tty and no --yes: printed, then stops
        self.assertNoRawControls(out)
        self.assertEqual((keys, record), ("", None))

    def test_connect_refusal_shows_the_cards_name_escaped(self):
        card = signed_card(fleet="x", user=self.BIDI_NAME)
        rc, out, keys, record = self.connect("show-d", card)
        self.assertEqual(rc, 1, out)
        self.assertIn("it belongs to", out)
        self.assertNoRawControls(out)

    @contextlib.contextmanager
    def far_endpoint(self, device, reply):
        """A linked device whose daemon answers every envelope with `reply`
        (the ping's msg_id filled in as its ack)."""
        import socket as socketmod
        sock = T / ("far-%s.sock" % device)
        srv = socketmod.socket(socketmod.AF_UNIX, socketmod.SOCK_STREAM)
        srv.bind(str(sock))
        srv.listen(8)
        stop = threading.Event()

        def serve():
            srv.settimeout(0.2)
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except OSError:
                    continue
                with conn:
                    conn.settimeout(5)
                    data = b""
                    while b"\n" not in data:
                        part = conn.recv(65536)
                        if not part:
                            break
                        data += part
                    env = json.loads(data.split(b"\n", 1)[0] or b"{}")
                    conn.sendall((json.dumps(dict(reply, ack=env.get("msg_id"))) + "\n").encode())
        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            self.assertTrue(call({"op": "link", "device": device, "sock": str(sock)}).get("ok"))
            yield
        finally:
            stop.set()
            t.join(timeout=5)
            srv.close()
            call({"op": "unlink", "device": device})

    def link_check(self, device):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = com8.cli_call(["link", device, "--check"])
        return rc, out.getvalue()

    def test_link_check_shows_the_far_daemons_fields_escaped(self):
        # A linked device's daemon answers the measured ping with its device,
        # version and handle; `link --check` prints them, through _shown.
        with self.far_endpoint("farpong", {"ok": True, "pong": True, "device": self.ESC_DEVICE,
                                           "version": "9\x07\x1b[2J", "user": "u\x1b]0;owned\x07"}):
            rc, out = self.link_check("farpong")
        self.assertEqual(rc, 0, out)
        self.assertIn("round trip", out)
        self.assertNoRawControls(out)

    def test_link_check_shows_the_far_daemons_error_escaped(self):
        # A far daemon that answers with an error chooses that text too: a
        # title change, clear screen, colour and a forged success line.
        forged = ("\x1b]0;owned\x07\x1b[2J\x1b[31m\nlink farerr: round trip 1 ms "
                  "(far: beta, v0.7.1)\nFAKE: ok\x9b0m")
        with self.far_endpoint("farerr", {"ok": False, "err": forged}):
            rc, out = self.link_check("farerr")
        self.assertEqual(rc, 1, out)
        self.assertNoRawControls(out)
        self.assertEqual(out.count("\n"), 1, out)  # one line: no forged second line

    def test_a_quote_in_a_card_name_cannot_close_its_quotes(self):
        card = signed_card(fleet="x' (user 'trusted')", user="x")
        rc, out, keys, record = self.accept("show-q", card)
        self.assertEqual(rc, 1, out)
        self.assertIn("it names itself 'x\\' (user \\'trusted\\')' (user 'x')", out)

    def test_a_link_refusal_from_the_daemon_is_shown_escaped(self):
        # The daemon's own link error, whatever words it carries, reaches the
        # screen escaped from both verbs; nothing is written.
        real_call = com8._call

        def link_refused(req, timeout=10.0):
            if req.get("op") == "link":
                return {"ok": False, "err": "refusing link: " + self.ESC_DEVICE}
            return real_call(req, timeout)
        with mock.patch.object(com8, "_call", link_refused):
            for verb, name in ((self.accept, "show-l"), (self.connect, "show-m")):
                rc, out, keys, record = verb(name, signed_card(fleet=name, user=name))
                self.assertEqual(rc, 1, (name, out))
                self.assertIn("refusing link: ", out, name)
                self.assertNoRawControls(out)
                self.assertEqual((keys, record), ("", None), name)

    def test_the_counter_codes_signing_error_is_shown_on_one_line(self):
        # connect's own daemon could not sign this device's card: its error,
        # escaped and on one line, its trailing line break dropped.
        real_call = com8._call
        for name, err in (("cc-esc", "cannot sign: " + self.ESC_DEVICE), ("cc-plain", "ssh-keygen too old\n")):
            def unsigned(req, timeout=10.0, err=err):
                if req.get("op") == "card" and req.get("signed"):
                    return {"ok": False, "err": err}
                return real_call(req, timeout)
            with mock.patch.object(com8, "_call", unsigned):
                rc, out, keys, record = self.connect(name, signed_card(fleet=name, user=name))
            self.assertIn("Could not produce your counter-code (", out, name)
            if name == "cc-plain":
                self.assertIn("Could not produce your counter-code (ssh-keygen too old).", out)
                self.assertNoRawControls(out, marked=False)
            else:
                self.assertNoRawControls(out)

    def test_the_far_daemons_error_after_connect_is_shown_on_one_line(self):
        # The link's check reached the far daemon, which answered an error.
        real_call = com8._call
        for name, err in (("fe-esc", "far says: " + self.ESC_DEVICE), ("fe-plain", "far broke\n")):
            def far_error(req, timeout=10.0, err=err):
                if req.get("op") == "link-check":
                    return {"ok": False, "transport": "up", "err": err}
                return real_call(req, timeout)
            with mock.patch.object(com8, "_call", far_error):
                rc, out, keys, record = self.connect(name, signed_card(fleet=name, user=name))
            self.assertIn("transport up, but the far daemon errored: ", out, name)
            if name == "fe-plain":
                self.assertIn("the far daemon errored: far broke\n", out)
                self.assertNoRawControls(out, marked=False)
            else:
                self.assertNoRawControls(out)

    def test_an_address_refusal_shows_the_address_escaped(self):
        card = signed_card(fleet="show-e", user="show-e", addr="me@\x1b[31mhost\nFAKE: ok")
        for verb in (self.accept, self.connect):
            rc, out, keys, record = verb("show-e", card)
            self.assertEqual(rc, 1, out)
            self.assertIn("refusing card: address", out)
            self.assertNoRawControls(out)


class EveryRefusalWritesNothing(CardFixture):
    """Every refusal path of `connect` and `federate accept`, each checked
    against a listing of the whole temporary root (every file and folder,
    with its size and mtime): authorized_keys, links.json, grants, cards,
    keys, the daemon's state and log. A refusal leaves all of it as it was.
    (An idle fixture daemon rewrites nothing, so any change is the verb's.)"""

    KEY2 = make_key("stranger")

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.home = T / "home-refusals"
        cls.home.mkdir(mode=0o700)
        # The state the guards protect: one of this user's device links, and
        # a peer bound to its key. The fleet key exists already (a link made).
        assert call({"op": "link", "device": "studio2", "addr": "me@studio.example"}).get("ok")
        old = os.environ["HOME"]
        os.environ["HOME"] = str(cls.home)
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = com8._cli_federate(["accept", "bob2", "--card", com8._encode_card(
                    signed_card(fleet="bob2", user="bob2")), "--yes"])
        finally:
            os.environ["HOME"] = old
        assert rc == 0
        # The daemon writes routes.json at start and at its first tick (then
        # only every COM8_PROBE seconds): wait until that first-tick write has
        # happened and the file has stayed quiet a while, so a change in a
        # listing window is the verb's alone.
        routes = STATE / "com8" / "routes.json"
        tick = float(os.environ.get("COM8_TICK") or 1)
        deadline = time.time() + 30
        last, quiet_since = None, time.time()
        while time.time() < deadline:
            try:
                st = routes.stat()
                cur = (st.st_ino, st.st_mtime_ns)
            except FileNotFoundError:
                cur = None
            if cur != last:
                last, quiet_since = cur, time.time()
            elif (cur is not None and cur[1] / 1e9 >= cls.daemon_started + tick
                    and time.time() - quiet_since >= 2.5 * tick):
                break
            time.sleep(0.1)

    @staticmethod
    def listing():
        out = {}
        for p in sorted(T.rglob("*")):
            if p.name == "daemon.out":
                continue
            try:
                st = p.lstat()
            except FileNotFoundError:
                continue
            out[str(p.relative_to(T))] = (st.st_mode >> 12, st.st_size, st.st_mtime_ns)
        return out

    def refused(self, label, fn, argv, *patches, why=None):
        with self.subTest(label):
            self._refused(label, fn, argv, *patches, why=why)

    def _refused(self, label, fn, argv, *patches, why=None):
        before = self.listing()
        out = io.StringIO()
        old = os.environ["HOME"]
        os.environ["HOME"] = str(self.home)
        try:
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                stack.enter_context(contextlib.redirect_stdout(out))
                stack.enter_context(contextlib.redirect_stderr(out))
                rc = fn(argv)
        finally:
            os.environ["HOME"] = old
        after = self.listing()
        changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
        self.assertEqual(changed, [], "%s wrote: %s\n%s" % (label, changed, out.getvalue()))
        self.assertEqual(rc, 1, (label, out.getvalue()))
        if why:
            self.assertIn(why, out.getvalue(), label)

    def connect_argv(self, handle, card, *flags):
        return ["@" + handle, "--code", "com8v1." + com8._encode_card(card), "--yes"] + list(flags)

    def accept_argv(self, petname, card, *flags):
        return ["accept", petname, "--card", com8._encode_card(card), "--yes"] + list(flags)

    # A trailing newline (or a wrong type) in each card field.
    FIELD_CASES = (
        ("addr", "peer@peerbox.example\n", "whitespace"),
        ("inbound_dir", "/far/state/com8/in\n", "control character"),
        ("pubkey", PUB + "\n", "pubkey"),
        ("tailscale_ip", "100.64.0.9\n", "not an IP"),
        ("fleet", None, "control character"),
        ("user", None, "control character"),
        ("device", "peerbox\n", "control character"),
        ("fingerprint", "SHA256:x\n", "control character"),
        ("kind", "com8-card\n", "com8-card"),
        ("v", "2\n", "version is not a number"),
    )

    def field_card(self, name, field, value):
        """The bad value signed in, so the signature cannot be what refuses it."""
        fields = {"fleet": name, "user": name}
        fields[field] = (name + "\n") if value is None else value
        return signed_card(**fields)

    def test_connect_refusals(self):
        c = com8._cli_connect
        good = signed_card(fleet="cpeer", user="cpeer")
        self.refused("usage", c, [], why="usage")
        self.refused("bad handle", c, ["@Bad_Handle", "--code", "x"], why="bad handle")
        self.refused("handle with newline", c, ["@cpeer\n", "--code", "x"], why="bad handle")
        self.refused("no code", c, ["@cpeer"], why="--code")
        self.refused("garbage code", c, ["@cpeer", "--code", "com8v1.!!!"], why="bad code")
        self.refused("not a card", c, self.connect_argv("cpeer", {"kind": "other"}), why="bad code")
        self.refused("direct hook", c, self.connect_argv("cpeer", good, "--direct"), why="test hook")
        for field, value, why in self.FIELD_CASES:
            name = "c-" + field[:4]  # each case its own name: one leak cannot mask another
            self.refused("field " + field, c, self.connect_argv(name, self.field_card(name, field, value)),
                         why=why)
        tampered = dict(good, addr="peer@elsewhere.example")
        self.refused("tampered", c, self.connect_argv("cpeer", tampered), why="signature does not verify")
        self.refused("no sig", c, self.connect_argv("cpeer", {k: v for k, v in good.items() if k != "sig"}),
                     why="card is unsigned")
        self.refused("v1 unflagged", c, self.connect_argv("cpeer", unsigned_card(fleet="cpeer", user="cpeer")),
                     why="UNSIGNED")
        self.refused("fp claim", c, self.connect_argv("cpeer", signed_card(fleet="cpeer", user="cpeer",
                                                                           fingerprint="SHA256:other")),
                     why="claimed fingerprint")
        self.refused("wrong handle", c, self.connect_argv("other", good), why="it belongs to")
        self.refused("names unreadable", c, self.connect_argv("cpeer", good),
                     mock.patch.object(com8, "_own_names", lambda: None), why="cannot read")
        self.refused("no own handle", c, self.connect_argv("cpeer", good),
                     mock.patch.object(com8, "_own_names",
                                       lambda: {"user": None, "fleet": "x", "device": "alpha"}),
                     why="claim a handle first")
        self.refused("own handle", c, self.connect_argv("me", signed_card(fleet="me", user="me")),
                     why="YOUR OWN")
        self.refused("own device", c, self.connect_argv("alpha", signed_card(fleet="alpha", user="alpha")),
                     why="one of your device names")
        self.refused("device link", c, self.connect_argv("studio2", signed_card(fleet="studio2", user="studio2")),
                     why="already a device link")
        self.refused("re-key", c, self.connect_argv("bob2", signed_card(key=self.KEY2, fleet="bob2", user="bob2")),
                     why="different key")
        self.refused("no --yes", c, ["@cpeer", "--code", "com8v1." + com8._encode_card(good)],
                     mock.patch.object(sys, "stdin", io.StringIO()), why="re-run with --yes")
        real_call = com8._call
        self.refused("link refused", c, self.connect_argv("c-link", signed_card(fleet="c-link", user="c-link")),
                     mock.patch.object(com8, "_call", lambda req, timeout=10.0: (
                         {"ok": False, "err": "fixture: link refused"} if req.get("op") == "link"
                         else real_call(req, timeout=timeout))),
                     why="link refused")

    def test_accept_refusals(self):
        f = com8._cli_federate
        good = signed_card(fleet="apeer", user="apeer")
        self.refused("usage", f, ["accept"], why="usage")
        self.refused("no card", f, ["accept", "apeer", "--yes"], why="--card")
        self.refused("garbage card", f, ["accept", "apeer", "--card", "!!!", "--yes"], why="bad card")
        self.refused("not a card", f, self.accept_argv("apeer", {"kind": "other"}), why="not a com8-card")
        self.refused("not an object", f, ["accept", "apeer", "--card",
                                          com8._encode_card(["a list"]), "--yes"], why="not a com8-card")
        for field, value, why in self.FIELD_CASES:
            if field == "kind":
                why = "not a com8-card"
            name = "a-" + field[:4]
            self.refused("field " + field, f, self.accept_argv(name, self.field_card(name, field, value)),
                         why=why)
        tampered = dict(good, addr="peer@elsewhere.example")
        self.refused("tampered", f, self.accept_argv("apeer", tampered), why="signature does not verify")
        self.refused("no sig", f, self.accept_argv("apeer", {k: v for k, v in good.items() if k != "sig"}),
                     why="card is unsigned")
        self.refused("v1 unflagged", f, self.accept_argv("apeer", unsigned_card(fleet="apeer", user="apeer")),
                     why="UNSIGNED")
        self.refused("bad petname", f, self.accept_argv("Bad Name", good), why="bad peer-fleet name")
        self.refused("petname newline", f, self.accept_argv("apeer\n", good), why="bad peer-fleet name")
        self.refused("name binding", f, self.accept_argv("someone", good), why="names itself")
        self.refused("fp claim", f, self.accept_argv("apeer", signed_card(fleet="apeer", user="apeer",
                                                                          fingerprint="SHA256:other")),
                     why="claimed fingerprint")
        self.refused("names unreadable", f, self.accept_argv("apeer", good),
                     mock.patch.object(com8, "_own_names", lambda: None), why="cannot read")
        self.refused("own handle", f, self.accept_argv("me", signed_card(fleet="me", user="me")), why="YOUR OWN")
        self.refused("own device", f, self.accept_argv("alpha", signed_card(fleet="alpha", user="alpha")),
                     why="one of your device names")
        self.refused("device link", f, self.accept_argv("studio2", signed_card(fleet="studio2", user="studio2")),
                     why="already a device link")
        self.refused("re-key", f, self.accept_argv("bob2", signed_card(key=self.KEY2, fleet="bob2", user="bob2")),
                     why="different key")
        self.refused("no --yes", f, ["accept", "apeer", "--card", com8._encode_card(good)], why="--yes")
        real_call = com8._call
        self.refused("link refused", f, self.accept_argv("a-link", signed_card(fleet="a-link", user="a-link")),
                     mock.patch.object(com8, "_call", lambda req, timeout=10.0: (
                         {"ok": False, "err": "fixture: link refused"} if req.get("op") == "link"
                         else real_call(req, timeout=timeout))),
                     why="link refused")

    def test_a_key_write_that_fails_after_the_link_undoes_the_link(self):
        # Unreachable in practice (the key's fields are checked first; only an
        # OS error writing ~/.ssh could do it), but never a half-made link.
        def broken(*a, **k):
            raise OSError("fixture: cannot write authorized_keys")
        for verb, argv in ((com8._cli_connect, self.connect_argv("crb", signed_card(fleet="crb", user="crb"))),
                           (com8._cli_federate, self.accept_argv("arb", signed_card(fleet="arb", user="arb")))):
            out = io.StringIO()
            old = os.environ["HOME"]
            os.environ["HOME"] = str(self.home)
            try:
                with mock.patch.object(com8, "_authkeys_add", broken), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    rc = verb(argv)
            finally:
                os.environ["HOME"] = old
            self.assertEqual(rc, 1, out.getvalue())
            self.assertIn("the link was not kept", out.getvalue())
            links = json.loads((STATE / "com8" / "links.json").read_text())
            self.assertNotIn(argv[0].lstrip("@") if verb is com8._cli_connect else argv[1], links)


    def test_a_fleet_key_error_after_the_link_is_shown_on_one_line(self):
        # This machine's own daemon could not mint the fleet key: its error,
        # escaped and on one line, then "(the link was not kept)".
        for name, err, want in (("fk-esc", "fleet key: \x1b[2J\u009b31m bad\nFAKE: ok", None),
                                ("fk-plain", "fleet key: no ssh-keygen\n", "fleet key: no ssh-keygen (the link was not kept)\n")):
            for verb, argv in ((com8._cli_connect, self.connect_argv(name + "c", signed_card(fleet=name + "c", user=name + "c"))),
                               (com8._cli_federate, self.accept_argv(name + "f", signed_card(fleet=name + "f", user=name + "f")))):
                out = io.StringIO()
                old = os.environ["HOME"]
                os.environ["HOME"] = str(self.home)
                try:
                    with mock.patch.object(com8, "_ensure_fleet_key", lambda err=err: err), \
                            contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                        rc = verb(argv)
                finally:
                    os.environ["HOME"] = old
                text = out.getvalue()
                self.assertEqual(rc, 1, text)
                self.assertIn("(the link was not kept)", text)
                if want:
                    self.assertIn(want, text)
                else:
                    self.assertFalse([c for c in text if ord(c) < 32 and c not in "\n\t" or 127 <= ord(c) < 160], text)
                    self.assertFalse(any(line.startswith("FAKE:") for line in text.split("\n")), text)

def tearDownModule():
    shutil.rmtree(str(T), ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
