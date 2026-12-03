#!/usr/bin/env python3
"""No identity name, from any caller, builds a path outside its folder.

The sink (Com8.mail_dir, _store, box_dir, identity_sock) accepts exactly the
legitimate mailbox forms: a bare identity name, and a fleet-qualified proxy
name (name@fleet). It refuses '/', '..', absolute paths and control
characters. The callers are checked too: `com8 reply` (its token's asker) and
a reply envelope ("r") arriving over a device link, which must honour a
refused auto-claim as a message ("m") does. Every legitimate form still
stores and delivers.

Everything runs under a temporary HOME, state root, sessions, socket, Claude
and Codex folders, with a fake tmux and ssh first on PATH; nothing outside
the temporary root is touched.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "lib"
CLI = ROOT / "bin" / "communicate"
T = Path(tempfile.mkdtemp(prefix="c8mbx-", dir="/tmp" if os.path.isdir("/tmp") else None))
STATE = T / "state" / "com8"
OUTSIDE = T / "outside-dir"   # an absolute target a hostile name points at


def _setup_environment():
    for d in ("fakebin", "home", "sess", "socks", "claude", "codex", "data", "tmux", "canary"):
        (T / d).mkdir(parents=True, exist_ok=True)
    (T / "canary" / "keep").write_text("")
    (T / "fakebin" / "tmux").write_text("#!/bin/sh\necho 'fixture: no tmux server' >&2\nexit 1\n")
    (T / "fakebin" / "ssh").write_text("#!/bin/sh\necho 'fixture: no ssh' >&2\nexit 255\n")
    for f in (T / "fakebin").iterdir():
        f.chmod(0o755)
    for k in ("CLAUDE_CODE_MESSAGING_SOCKET", "XDG_RUNTIME_DIR", "XDG_STATE_HOME",
              "XDG_CONFIG_HOME", "COM8_FLEET", "TMUX", "TMUX_PANE"):
        os.environ.pop(k, None)
    os.environ.update({
        "HOME": str(T / "home"),
        "PATH": str(T / "fakebin") + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        "COMM_STATE": str(T / "state"),
        "COM8_SOCK_DIR": str(T / "socks"),
        "COM8_SESSIONS_DIR": str(T / "sess"),
        "CLAUDE_CONFIG_DIR": str(T / "claude"),
        "CODEX_HOME": str(T / "codex"),
        "COMMUNICATE_DATA": str(T / "data"),
        "TMUX_TMPDIR": str(T / "tmux"),
        "COM8_TMUX_SOCKET": "c8mbx-test",
        "COM8_SELF": "alpha",
        "COM8_TICK": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })


_setup_environment()
sys.path.insert(0, str(LIB))
import com8  # noqa: E402

LEGIT = ("alice", "a", "a.b", "a-b_c", "x" * 64, "carol@acme", "bob@dev.example", "z9@k-2")
HOSTILE = ("../x", "../../escaped", str(OUTSIDE), "a/b", "", "..", ".", "a\nb", "x@../y",
           "x@/abs", "x@a/b", "/", "Alice", "a" * 65, None, 5)


def call(req, timeout=10.0):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            return com8._call(req, timeout=timeout)
    except SystemExit:
        return {"ok": False, "err": "no daemon answered"}


def snapshot():
    """Everything a hostile name could create: the temp root's top level, the
    canary, the state root's top level and the mail folder's entries."""
    def names(p, deep=False):
        if not p.exists():
            return []
        it = p.rglob("*") if deep else p.iterdir()
        return sorted(str(x.relative_to(T)) for x in it if ".tmp-" not in x.name)
    return (names(T), names(T / "canary", True), names(T / "state"),
            [n for n in names(STATE) if not n.endswith((".log", ".json", ".pid"))],
            names(STATE / "mail"))


class Sink(unittest.TestCase):
    """The path helpers themselves, without a daemon."""

    def rig(self):
        r = object.__new__(com8.Com8)
        r.root = str(T / "rig" / "com8")
        r.sockdir = str(T / "rig" / "socks")
        r.mail_mu = threading.Lock()
        r.mail_cv = threading.Condition()
        r.seen = {}
        os.makedirs(r.root, exist_ok=True)
        return r

    def test_legit_forms_resolve_inside_their_folder(self):
        r = self.rig()
        for name in LEGIT:
            self.assertEqual(os.path.dirname(r.mail_dir(name)), os.path.join(r.root, "mail"), name)
            self.assertEqual(os.path.dirname(r.identity_sock(name)), r.sockdir, name)

    def test_hostile_names_are_refused_by_the_mail_helpers(self):
        r = self.rig()
        before = sorted(str(p) for p in T.rglob("*"))
        for name in HOSTILE:
            for helper in (r.mail_dir, r.inbox_path, r.cursor_path, r.identity_sock):
                with self.assertRaises((ValueError, TypeError), msg=(helper.__name__, name)) as cm:
                    helper(name)
                self.assertIsInstance(cm.exception, ValueError, (helper.__name__, name))
            with self.assertRaises((ValueError, TypeError), msg=("_store", name)) as cm:
                r._store(name, {"msg_id": "m", "text": "x"})
            self.assertIsInstance(cm.exception, ValueError, ("_store", name))
        self.assertEqual(sorted(str(p) for p in T.rglob("*")), before)

    def test_box_folder_takes_the_same_rule(self):
        r = self.rig()
        for name in LEGIT:
            self.assertEqual(os.path.dirname(r.box_dir(name)), os.path.join(r.root, "boxes"), name)
        for name in HOSTILE:
            with self.assertRaises(ValueError, msg=name):
                r.box_dir(name)


class Daemon(unittest.TestCase):
    proc = None

    @classmethod
    def setUpClass(cls):
        cls.logf = open(T / "daemon.out", "ab")
        cls.proc = subprocess.Popen([sys.executable, str(LIB / "com8.py"), "daemon"],
                                    stdout=cls.logf, stderr=cls.logf, start_new_session=True)
        deadline = time.time() + 15
        while time.time() < deadline:
            if call({"op": "status"}, timeout=2).get("ok"):
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("fixture daemon did not start")
        # A device link to `beta`: its inbound socket is where beta's
        # envelopes arrive. Its outbound side is never dialed here.
        r = call({"op": "link", "device": "beta", "sock": str(T / "nowhere.sock")})
        assert r.get("ok"), r
        for name in ("alice", "bob"):
            assert call({"op": "claim", "name": name}).get("ok")

    @classmethod
    def tearDownClass(cls):
        call({"op": "stop"}, timeout=5)
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.proc.terminate()  # our own child, by its recorded pid
            cls.proc.wait(timeout=5)
        cls.logf.close()

    def cli(self, *args):
        return subprocess.run([str(CLI), "com8"] + list(args), capture_output=True,
                              text=True, timeout=60)

    def envelope(self, env):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10)
        s.connect(str(STATE / "in" / "beta.sock"))
        s.sendall((json.dumps(env) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            part = s.recv(65536)
            if not part:
                break
            buf += part
        s.close()
        return json.loads(buf.split(b"\n", 1)[0] or b"{}")

    def assertNothingCreated(self, before, tag):
        """The snapshot is unchanged, and none of the places this test's
        hostile names point at exists (each test has its own, so one test's
        leftovers on old code cannot fail another)."""
        self.assertEqual(snapshot(), before)
        for p in (STATE / ("x-" + tag), T / "state" / ("escaped-" + tag),
                  Path(str(OUTSIDE) + "-" + tag)):
            self.assertFalse(p.exists(), p)

    def inbox(self, name):
        r = call({"op": "inbox", "name": name, "tail": 500})
        self.assertTrue(r.get("ok"), r)
        return [m.get("text") for m in r["messages"]]

    # -- hostile names --------------------------------------------------------

    def test_cli_reply_with_a_hostile_token_stores_nothing(self):
        for token in ("../../escaped-cli~c1", "%s-cli~c2" % OUTSIDE, "a/b@alpha~c3",
                      "../x-cli@beta~c4"):
            before = snapshot()
            r = self.cli("reply", token, "probe text", "--from", "bob")
            self.assertNothingCreated(before, "cli")
            self.assertNotEqual(r.returncode, 0, (token, r.stdout))
            self.assertIn("invalid reply token", r.stderr, token)

    def test_device_link_reply_envelope_with_a_hostile_to_stores_nothing(self):
        for i, to in enumerate(("../x-r", "../../escaped-r", str(OUTSIDE) + "-r", "a/b")):
            before = snapshot()
            resp = self.envelope({"v": 1, "kind": "r", "to": to, "from": "bob",
                                  "msg_id": "hostile-r-%d" % i, "corr": "c", "text": "probe"})
            self.assertNothingCreated(before, "r")
            self.assertFalse(resp.get("ok"), (to, resp))
            self.assertIn("cannot claim", resp.get("err", ""), (to, resp))
        log = (STATE / "daemon.log").read_text()
        self.assertIn("reply refused via beta for '../x-r'", log)

    def test_device_link_message_envelope_with_a_hostile_to_stores_nothing(self):
        for i, to in enumerate(("../x-m", str(OUTSIDE) + "-m")):
            before = snapshot()
            resp = self.envelope({"v": 1, "kind": "m", "to": to, "from": "bob",
                                  "msg_id": "hostile-m-%d" % i, "text": "probe"})
            self.assertNothingCreated(before, "m")
            self.assertFalse(resp.get("ok"), (to, resp))

    def test_a_trailing_newline_is_refused_by_every_name_check(self):
        before = snapshot()
        for req in ({"op": "claim", "name": "nlname\n"},
                    {"op": "link", "device": "nldev\n", "sock": str(T / "nowhere.sock")},
                    {"op": "user-set", "handle": "nlhandle\n"},
                    {"op": "inbox", "name": "alice\n"},
                    {"op": "wait", "name": "alice\n", "timeout": 0.2},
                    {"op": "send", "to": "alice\n", "text": "x", "from": "bob"},
                    {"op": "send", "to": "alice", "text": "x", "from": "bob\n"},
                    {"op": "reply", "token": "alice\n@alpha~c", "text": "x", "from": "bob"},
                    {"op": "reply", "token": "alice@beta\n~c", "text": "x", "from": "bob"}):
            r = call(req)
            self.assertFalse(r.get("ok"), (req, r))
        resp = self.envelope({"v": 1, "kind": "r", "to": "nlr\n", "from": "bob",
                              "msg_id": "nl-r", "corr": "c", "text": "x"})
        self.assertFalse(resp.get("ok"), resp)
        self.assertEqual(snapshot(), before)

    def test_a_far_refusal_reaches_the_log_escaped(self):
        # A linked daemon that refuses an envelope chooses the refusal text,
        # which the outbound loop logs when it dead-letters the envelope.
        raw = "\x1b]0;owned\x07\x1b[2J\nFAKE: delivered\x9b0m"
        sock = T / "far-refuser.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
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
                    conn.sendall((json.dumps({"ok": False, "err": raw}) + "\n").encode())
        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            self.assertTrue(call({"op": "link", "device": "refuser", "sock": str(sock)}).get("ok"))
            self.assertTrue(call({"op": "send", "to": "x@refuser", "text": "hi", "from": "bob"}).get("ok"))
            log = STATE / "daemon.log"
            deadline = time.time() + 15
            while time.time() < deadline and "dead-lettered" not in log.read_text():
                time.sleep(0.2)
            text = log.read_text()
            self.assertIn("link refuser dead-lettered", text)
            for line in text.split("\n"):
                self.assertFalse(any(ord(c) < 32 and c != "\t" or 127 <= ord(c) < 160 for c in line),
                                 "raw control in daemon.log: %r" % line)
                self.assertFalse(line.startswith("FAKE:"), "a far text broke a log line: %r" % line)
        finally:
            stop.set()
            t.join(timeout=5)
            srv.close()
            call({"op": "unlink", "device": "refuser"})

    # -- every legitimate form still stores and delivers ----------------------

    def test_local_identity_mail_stores_and_is_delivered_to_a_pull(self):
        self.assertTrue(call({"op": "send", "to": "alice", "text": "plain mail", "from": "bob"}).get("ok"))
        self.assertIn("plain mail", self.inbox("alice"))
        r = self.cli("wait", "alice", "--unread", "--timeout", "3", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("plain mail", [m.get("text") for m in json.loads(r.stdout)["messages"]])

    def test_reply_token_to_a_local_asker_stores(self):
        r = self.cli("reply", "alice@alpha~0123abcd", "token reply", "--from", "bob")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("token reply", self.inbox("alice"))

    def test_device_link_reply_auto_claims_and_stores(self):
        resp = self.envelope({"v": 1, "kind": "r", "to": "dora", "from": "bob",
                              "msg_id": "legit-r", "corr": "c", "text": "a reply home"})
        self.assertTrue(resp.get("ok"), resp)
        self.assertIn("a reply home", self.inbox("dora"))

    def test_device_link_message_auto_claims_stores_and_makes_a_proxy(self):
        resp = self.envelope({"v": 1, "kind": "m", "to": "erin", "from": "frank",
                              "msg_id": "legit-m", "text": "linked mail"})
        self.assertTrue(resp.get("ok"), resp)
        self.assertIn("linked mail", self.inbox("erin"))
        st = call({"op": "status"})  # counts every identity's inbox, the proxy's too
        self.assertTrue(st.get("ok"), st)
        agents = {a["name"]: a for a in call({"op": "agents"}).get("agents", [])}
        self.assertEqual((agents.get("frank") or {}).get("kind"), "proxy", agents.get("frank"))

    def test_fleet_qualified_proxy_name_is_a_valid_mailbox(self):
        self.assertEqual(self.inbox("carol@acme"), [])
        r = call({"op": "wait", "name": "carol@acme", "timeout": 0.2})
        self.assertEqual(r.get("err"), "timeout", r)  # waited: the name was accepted

    def test_boxed_identity_still_claims(self):
        r = call({"op": "claim", "name": "boxy", "boxed": True})
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(r.get("publish_out"), str(STATE / "boxes" / "boxy" / "outbox.sock"))
        self.assertTrue((STATE / "mail" / "boxy").is_dir())
        self.assertTrue(call({"op": "send", "to": "boxy", "text": "to the box", "from": "bob"}).get("ok"))
        self.assertIn("to the box", self.inbox("boxy"))


def tearDownModule():
    shutil.rmtree(str(T), ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
