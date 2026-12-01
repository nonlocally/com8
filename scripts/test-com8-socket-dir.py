#!/usr/bin/env python3
"""COM8's own sockets go in a per-user folder; it never creates or takes the shared /tmp/cc-socks.

- A new installation plants its identities in ~/.local/run/cc-socks (or this account's XDG_RUNTIME_DIR), even when
  started from inside a Claude session, whose own socket stays in Claude Code's directory.
- A Claude session answers a planted name: by the reply address carried in a delivered message, and by its sidecar.
- Wake still reaches a session whose socket is in another directory, found through its sidecar.
- An upgrade keeps an existing private directory its identities already live in, so their 0.7.0 addresses work, but
  never one that is missing, another account's, or group- or world-writable.

The shared directory is never touched: a folder under this test's temporary directory stands in for it, recorded as
an earlier daemon would have recorded /tmp/cc-socks, and another account's ownership is simulated by giving the
resolver another uid. Real isolated daemons with their own HOME, state and sessions; no client, seat or network.

COM8_KERNEL_DIR (test-only) points the suite at another copy of lib/, to show it failing against a kernel without
the fix. Against such a kernel no daemon is started: each daemon test first asks the kernel where it would bind.
"""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
LIB = Path(os.environ.get("COM8_KERNEL_DIR") or ROOT / "lib")
KERNEL = str(LIB / "com8.py")
# What Claude Code accepts as a peer address (docs/MECHANISM.md, the local-only guard).
CLAUDE_ADDRESS = re.compile(r"^(?:uds|bridge|did):[A-Za-z0-9%:_/.\-]{1,200}$")
UNSET = ("COM8_SOCK_DIR", "XDG_RUNTIME_DIR", "CLAUDE_CODE_MESSAGING_SOCKET", "COM8_SELF", "XDG_STATE_HOME",
         "CODEX_THREAD_ID", "COM8_SOCK", "COMM_HOME")


def load_kernel():
    sys.path.insert(0, str(LIB))
    try:
        import com8  # noqa: E402
    finally:
        sys.path.remove(str(LIB))
    return com8


class Fixture(unittest.TestCase):
    def setUp(self):
        # Socket paths are short, so the fixture sits directly under /tmp as the other durable suites do.
        self.temp = Path(tempfile.mkdtemp(prefix="com8-sd-", dir="/tmp"))
        self.home, self.state = self.temp / "home", self.temp / "state"
        self.sessions = self.temp / "claude" / "sessions"
        self.home.mkdir()
        self.sessions.mkdir(parents=True)
        self.per_user = str(self.home / ".local" / "run" / "cc-socks")
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)

    def env(self, **extra):
        env = dict(os.environ, HOME=str(self.home), COMM_STATE=str(self.state),
                   CLAUDE_CONFIG_DIR=str(self.temp / "claude"), COM8_SESSIONS_DIR=str(self.sessions),
                   COMMUNICATE_DATA=str(self.temp / "data"), COM8_TICK="0.2",
                   COM8_TMUX_SOCKET="com8-sd-" + self.temp.name, PYTHONDONTWRITEBYTECODE="1")
        for key in UNSET:
            env.pop(key, None)
        env.update(extra)
        return env

    def upgrade_state(self, sock_dir):
        """What a 0.7.0 daemon leaves: a claimed identity and routes.json naming its socket directory."""
        (self.state / "com8").mkdir(parents=True, exist_ok=True)
        (self.state / "com8" / "identities.json").write_text(json.dumps(
            {"alice": {"claimed_at": 1, "kind": "local", "place": {"kind": "local", "device": None}}}))
        (self.state / "com8" / "routes.json").write_text(json.dumps(
            {"self": {"device": "old-device", "sock_dir": str(sock_dir)}}))


class ResolverTest(Fixture):
    """The resolver alone, in this process: no daemon, nothing created."""

    def resolve(self, uid=None, **extra):
        com8 = load_kernel()
        with mock.patch.dict(os.environ, self.env(**extra), clear=True):
            if uid is None:
                return com8.sock_dir()
            with mock.patch("os.getuid", return_value=uid):
                return com8.sock_dir()

    def test_a_new_installation_uses_the_per_user_folder(self):
        self.assertEqual(self.resolve(), self.per_user)
        # Started from inside a Claude session: still COM8's own folder, not the session's directory.
        self.assertEqual(self.resolve(CLAUDE_CODE_MESSAGING_SOCKET="/tmp/cc-socks/12345.sock"), self.per_user)
        self.assertFalse(os.path.exists(self.per_user), "resolving created a directory")

    def test_the_runtime_dir_only_when_it_is_this_accounts_own(self):
        run = self.temp / "run"
        run.mkdir(mode=0o700)
        self.assertEqual(self.resolve(XDG_RUNTIME_DIR=str(run)), str(run / "cc-socks"))
        self.assertEqual(self.resolve(uid=os.getuid() + 1, XDG_RUNTIME_DIR=str(run)), self.per_user,
                         "another account's runtime dir was used")
        shared = self.temp / "shared"
        shared.mkdir()
        shared.chmod(0o1777)  # what /tmp is
        self.assertEqual(self.resolve(XDG_RUNTIME_DIR=str(shared)), self.per_user, "a world-writable runtime dir")

    def test_an_existing_shared_dir_of_another_account_is_not_used(self):
        legacy = self.temp / "cc-socks"  # stands in for /tmp/cc-socks
        legacy.mkdir(mode=0o700)
        self.upgrade_state(legacy)
        self.assertEqual(self.resolve(), str(legacy), "an upgrade's own private directory was not kept")
        self.assertEqual(self.resolve(uid=os.getuid() + 1), self.per_user, "another account's directory was used")
        self.assertEqual(stat.S_IMODE(legacy.stat().st_mode), 0o700)

    def test_a_recorded_dir_without_identities_is_not_kept(self):
        legacy = self.temp / "cc-socks"
        legacy.mkdir(mode=0o700)
        self.upgrade_state(legacy)
        (self.state / "com8" / "identities.json").write_text("{}")
        self.assertEqual(self.resolve(), self.per_user)

    def test_an_explicit_dir_wins(self):
        legacy = self.temp / "cc-socks"
        legacy.mkdir(mode=0o700)
        self.upgrade_state(legacy)
        self.assertEqual(self.resolve(COM8_SOCK_DIR=str(self.temp / "mine")), str(self.temp / "mine"))


class ShellRuleTest(Fixture):
    """The native commands' own socket folder outside a Claude session is the daemon's, rule for rule."""

    def shell(self, **extra):
        r = subprocess.run(["bash", "-c", 'source "$COMM_HOME/lib/common.sh"; comm_socket_dir'],
                           env=self.env(COMM_HOME=str(LIB.parent), **extra), capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def kernel(self, **extra):
        r = subprocess.run([sys.executable, "-B", KERNEL, "sockdir"], env=self.env(**extra),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_the_shell_follows_the_kernels_rule(self):
        run = self.temp / "run"
        run.mkdir(mode=0o700)
        shared = self.temp / "shared"
        shared.mkdir()
        shared.chmod(0o1777)
        legacy = self.temp / "cc-socks"
        legacy.mkdir(mode=0o700)
        cases = [("nothing set", {}, self.per_user),
                 ("COM8_SOCK_DIR", {"COM8_SOCK_DIR": str(self.temp / "mine")}, str(self.temp / "mine")),
                 ("private runtime dir", {"XDG_RUNTIME_DIR": str(run)}, str(run / "cc-socks")),
                 ("world-writable runtime dir", {"XDG_RUNTIME_DIR": str(shared)}, self.per_user),
                 ("relative runtime dir", {"XDG_RUNTIME_DIR": "run"}, self.per_user)]
        for label, extra, expected in cases:
            with self.subTest(label):
                self.assertEqual(self.shell(**extra), expected)
                self.assertEqual(self.kernel(**extra), expected)
        # An upgrade whose names live in a private folder keeps it, for the native commands too.
        self.upgrade_state(legacy)
        self.assertEqual(self.shell(), str(legacy))
        self.assertEqual(self.kernel(), str(legacy))
        # Inside a Claude session: the session's own directory.
        self.assertEqual(self.shell(CLAUDE_CODE_MESSAGING_SOCKET=str(run / "4242.sock")), str(run))
        self.assertFalse(os.path.exists(self.per_user), "resolving created a directory")

    def test_a_missing_parent_is_made_private(self):
        r = subprocess.run(["bash", "-c", 'umask 022; source "$COMM_HOME/lib/common.sh"; '
                            'comm_ensure_socket_dir "$(comm_socket_dir)"'],
                           env=self.env(COMM_HOME=str(LIB.parent)), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        for d in (self.per_user, os.path.dirname(self.per_user)):
            self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700, d)


class Listener:
    """A stand-in Claude session socket: records every whole line written to it."""

    def __init__(self, path):
        self.path, self.lines, self.cv = path, [], threading.Condition()
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(path)
        self.server.listen(16)
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self.read, args=(conn,), daemon=True).start()

    def read(self, conn):
        conn.settimeout(3)
        buf = b""
        try:
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
        except OSError:
            pass
        conn.close()
        if buf.strip():
            with self.cv:
                self.lines.append(json.loads(buf.split(b"\n", 1)[0]))
                self.cv.notify_all()

    def wait(self, timeout=15):
        with self.cv:
            self.cv.wait_for(lambda: self.lines, timeout)
            return list(self.lines)

    def close(self):
        self.server.close()


def write_user_message(path, text, from_sock, from_name):
    body = '<cross-session-message from="uds:%s" from-name="%s">\n%s\n</cross-session-message>' % (
        from_sock, from_name, text)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(path)
    s.sendall((json.dumps({"type": "user", "message": {"role": "user", "content": body},
                           "from": "uds:" + from_sock}) + "\n").encode())
    s.close()


class DaemonFixture(Fixture):
    def setUp(self):
        super().setUp()
        self.daemon = None
        self.addCleanup(self.stop)
        self.daemon_env = self.env(COM8_SELF="sockhost")

    def preview(self):
        """Where this kernel would bind. A kernel without the resolver fails here, before any daemon starts."""
        r = subprocess.run([sys.executable, "-B", KERNEL, "sockdir", "--json"], env=self.daemon_env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, "the kernel cannot say where it binds: %s" % r.stderr.strip())
        return json.loads(r.stdout)

    def call(self, *args):
        return subprocess.run([sys.executable, "-B", KERNEL, "call"] + list(args), env=self.daemon_env,
                              capture_output=True, text=True, timeout=30)

    def start(self, expected):
        self.assertEqual(self.preview()["sock_dir"], expected)
        (self.state / "com8").mkdir(parents=True, exist_ok=True)
        log = open(self.state / "com8" / "test-daemon.log", "a")
        # A common login umask, so the folders the daemon makes are private because it makes them so.
        umask = os.umask(0o022)
        try:
            self.daemon = subprocess.Popen([sys.executable, "-B", KERNEL, "daemon"], env=self.daemon_env,
                                           stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd="/")
        finally:
            os.umask(umask)
        log.close()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            r = self.call("status", "--json")
            if r.returncode == 0 and r.stdout.lstrip().startswith("{"):
                status = json.loads(r.stdout)
                self.assertEqual(status["self"]["sock_dir"], expected)
                return status
            self.assertIsNone(self.daemon.poll(), (self.state / "com8" / "daemon.log").read_text()
                              if (self.state / "com8" / "daemon.log").exists() else "daemon exited")
            time.sleep(0.1)
        self.fail("daemon did not answer")

    def stop(self):
        """Stop this fixture's own daemon, by the process this test started."""
        if self.daemon is None:
            return
        self.call("stop")
        try:
            self.daemon.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.daemon.send_signal(signal.SIGKILL)
            self.daemon.wait(timeout=5)
        self.daemon = None

    def plant_of(self, name):
        for f in self.sessions.glob("*.json"):
            d = json.loads(f.read_text())
            if d.get("name") == name and d.get("version") == "communicate-com8":
                return d["messagingSocketPath"]
        return None

    def inbox(self, name):
        p = self.state / "com8" / "mail" / name / "inbox.jsonl"
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()] if p.exists() else []

    def wait_inbox(self, name, text, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(text in (m.get("text") or "") for m in self.inbox(name)):
                return True
            time.sleep(0.1)
        return False


class DaemonTest(DaemonFixture):
    def test_a_new_installation_plants_in_the_per_user_folder_and_sessions_answer(self):
        self.start(self.per_user)
        for d in (self.per_user, os.path.dirname(self.per_user)):
            self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700, d)
        self.assertEqual(self.call("claim", "alice").returncode, 0)
        plant = os.path.join(self.per_user, "com8-alice.sock")
        self.assertTrue(stat.S_ISSOCK(os.stat(plant).st_mode))
        self.assertEqual(self.plant_of("alice"), plant, "the sidecar does not point at the plant")

        # A Claude session named bob, its socket in Claude Code's own directory (a stand-in for /tmp/cc-socks).
        claude_socks = self.temp / "claude-socks"
        claude_socks.mkdir(mode=0o700)
        bob = Listener(str(claude_socks / ("%d.sock" % os.getpid())))
        self.addCleanup(bob.close)
        (self.sessions / ("%d.json" % os.getpid())).write_text(json.dumps(
            {"pid": os.getpid(), "sessionId": "fixture", "name": "bob", "kind": "interactive",
             "messagingSocketPath": bob.path, "status": "idle", "startedAt": int(time.time() * 1000)}))
        self.assertEqual(self.call("claim", "bob").returncode, 0)
        r = self.call("send", "bob", "--from", "alice", "--", "hello bob")
        self.assertEqual(r.returncode, 0, r.stderr)

        # Wake reaches the session through its sidecar, whatever directory its socket is in.
        lines = bob.wait()
        self.assertTrue(lines, "the message never reached the session")
        delivered = lines[0]
        self.assertIn("hello bob", delivered["message"]["content"])
        # The reply address it carries is the plant, and Claude Code accepts it as an address.
        self.assertEqual(delivered["from"], "uds:" + plant)
        self.assertRegex(delivered["from"], CLAUDE_ADDRESS)

        # The session answers by that address, and by the name's sidecar: both land in alice's mailbox.
        write_user_message(delivered["from"][len("uds:"):], "answer by address", bob.path, "bob")
        self.assertTrue(self.wait_inbox("alice", "answer by address"), self.inbox("alice"))
        write_user_message(self.plant_of("alice"), "answer by name", bob.path, "bob")
        self.assertTrue(self.wait_inbox("alice", "answer by name"), self.inbox("alice"))

    def test_an_upgrade_keeps_its_plants_and_their_addresses(self):
        legacy = self.temp / "cc-socks"  # stands in for this account's own /tmp/cc-socks
        legacy.mkdir(mode=0o700)
        self.upgrade_state(legacy)
        # A plant a stopped 0.7.0 daemon left behind.
        old = str(legacy / "com8-alice.sock")
        leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        leftover.bind(old)
        leftover.close()
        self.start(str(legacy))
        self.assertEqual(self.plant_of("alice"), old)
        # A message answering the address a 0.7.0 delivery carried still reaches alice.
        write_user_message(old, "answer to a 0.7.0 address", str(self.temp / "nobody.sock"), "someone")
        self.assertTrue(self.wait_inbox("alice", "answer to a 0.7.0 address"), self.inbox("alice"))
        self.assertFalse(os.path.exists(self.per_user), "an upgrade with a kept directory made another one")

    def test_an_upgrade_never_reuses_a_writable_or_missing_shared_dir(self):
        legacy = self.temp / "cc-socks"
        legacy.mkdir()
        legacy.chmod(0o777)
        self.upgrade_state(legacy)
        self.start(self.per_user)
        self.assertEqual(self.plant_of("alice"), os.path.join(self.per_user, "com8-alice.sock"))
        self.assertEqual(stat.S_IMODE(legacy.stat().st_mode), 0o777, "a directory COM8 did not use was changed")
        self.assertEqual(os.listdir(legacy), [])
        self.stop()
        # The recorded directory is gone (as /tmp/cc-socks is after a restart of the machine): never created.
        gone = self.temp / "gone" / "cc-socks"
        self.upgrade_state(gone)
        (self.state / "com8" / "routes.json").write_text(json.dumps({"self": {"sock_dir": str(gone)}}))
        self.start(self.per_user)
        self.assertFalse(os.path.exists(gone.parent), "COM8 created the missing shared directory")


class LongNameTest(DaemonFixture):
    """A folder under HOME leaves less room for a name in a socket path (the platform caps it at about 100
    bytes). A new name that does not fit is refused with a clear message; a name kept from before keeps answering
    on a short socket; one that cannot be restored at all stays on file and is reported, never dropped."""

    CAP = 103 if sys.platform == "darwin" else 107

    def room(self, folder):
        return self.CAP - len(os.path.join(folder, "com8-").encode()) - len(".sock")

    def long_state(self, sock_dir, local, proxy):
        (self.state / "com8").mkdir(parents=True, exist_ok=True)
        (self.state / "com8" / "identities.json").write_text(json.dumps({
            local: {"claimed_at": 1, "kind": "local", "place": {"kind": "local", "device": None}},
            proxy: {"claimed_at": 1, "kind": "proxy", "home": "farbox",
                    "place": {"kind": "remote", "device": "farbox"}}}))
        (self.state / "com8" / "routes.json").write_text(json.dumps(
            {"self": {"device": "old-device", "sock_dir": str(sock_dir)}}))

    def test_a_new_name_that_does_not_fit_is_refused_clearly(self):
        self.start(self.per_user)
        room = self.room(self.per_user)
        self.assertLess(room + 1, 64, "the fixture folder is too short to test this")
        r = self.call("claim", "n" * (room + 1))
        self.assertNotEqual(r.returncode, 0)
        message = r.stdout + r.stderr
        self.assertIn("too long", message)
        self.assertIn("up to %d bytes" % room, message)
        self.assertIn("COM8_SOCK_DIR", message)
        self.assertEqual(self.call("claim", "n" * room).returncode, 0)
        status = json.loads(self.call("status", "--json").stdout)
        self.assertEqual(status["self"]["name_room"], room)

    def test_names_kept_from_before_keep_answering_and_are_never_dropped(self):
        local, proxy = "l" * 60, "p" * 60 + "@farbox"
        # The earlier folder (a /tmp/cc-socks gone after a restart) fitted them; the per-user one does not.
        self.long_state(self.temp / "gone" / "cc-socks", local, proxy)
        status = self.start(self.per_user)
        for name in (local, proxy):
            sock = status["identities"][name]["sock"] if "sock" in status["identities"].get(name, {}) else None
            plant = self.plant_of(name)
            self.assertIsNotNone(plant, name)
            self.assertTrue(os.path.basename(plant).startswith("c8h-"), plant)
            self.assertLessEqual(len(plant.encode()), self.CAP)
            self.assertRegex("uds:" + plant, CLAUDE_ADDRESS)
            if sock:
                self.assertEqual(sock, plant)
        write_user_message(self.plant_of(local), "still answering", str(self.temp / "nobody.sock"), "someone")
        self.assertTrue(self.wait_inbox(local, "still answering"), self.inbox(local))
        self.assertEqual(status.get("parked"), {})

    def test_names_that_cannot_be_restored_stay_on_file_and_are_reported(self):
        local, proxy = "l" * 60, "p" * 60 + "@farbox"
        # A socket folder so long that not even a short socket fits in it.
        deep = self.temp / ("d" * (self.CAP - 20 - len(str(self.temp))))
        deep.mkdir(mode=0o700)
        self.daemon_env["COM8_SOCK_DIR"] = str(deep)
        self.long_state(deep, local, proxy)
        status = self.start(str(deep))
        self.assertEqual(set(status["parked"]), {local, proxy}, status.get("parked"))
        for entry in status["parked"].values():
            self.assertIn("too long", entry["err"])
        human = self.call("status").stdout
        self.assertIn("not answering", human)
        self.stop()
        kept = json.loads((self.state / "com8" / "identities.json").read_text())
        self.assertIn(local, kept)
        self.assertIn(proxy, kept, "a proxy that could not be restored was dropped")
        # doctor says so too (stand-ins for every client and tailscale come first on PATH).
        self.start(str(deep))
        tools = self.temp / "tools"
        tools.mkdir()
        for command in ("claude", "codex", "agy", "tailscale"):
            (tools / command).write_text("#!/bin/sh\nexit 1\n")
            (tools / command).chmod(0o755)
        doctor = subprocess.run(["node", str(ROOT / "packages/communicate/src/com8.mjs"), "doctor"],
                                env=dict(self.daemon_env, PATH=str(tools) + os.pathsep + os.environ.get("PATH", "")),
                                capture_output=True, text=True, timeout=120)
        self.assertIn("names not answering", doctor.stdout, doctor.stdout + doctor.stderr)
        self.assertIn(local, doctor.stdout)
        self.assertNotEqual(doctor.returncode, 0)


class NativeAskTest(Fixture):
    """`communicate ask` outside a Claude session: its reply listener goes in the per-user folder, made private
    on demand, and the answer comes back through it."""

    def test_ask_listens_in_the_per_user_folder(self):
        seen, r = self.ask()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("the answer", r.stdout)
        self.assertTrue(seen and os.path.dirname(seen[0]) == self.per_user, seen)
        self.assertEqual(stat.S_IMODE(os.stat(self.per_user).st_mode), 0o700)

    def test_ask_inside_a_session_uses_the_sessions_directory_as_it_is(self):
        # A session started with its socket in a folder others can write: ask answers there, as in 0.7.0, and
        # neither vets nor changes Claude Code's directory.
        session_dir = self.temp / "session-socks"
        session_dir.mkdir()
        session_dir.chmod(0o777)
        seen, r = self.ask(CLAUDE_CODE_MESSAGING_SOCKET=str(session_dir / "4242.sock"), guard=str(session_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("the answer", r.stdout)
        self.assertTrue(seen and os.path.dirname(seen[0]) == str(session_dir), seen)
        self.assertEqual(stat.S_IMODE(session_dir.stat().st_mode), 0o777)

    def ask(self, guard=None, **extra):
        target_dir = self.temp / "claude-socks"  # the target session's own directory
        target_dir.mkdir(mode=0o700)
        target = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        target_path = str(target_dir / "target.sock")
        target.bind(target_path)
        target.listen(4)
        self.addCleanup(target.close)
        seen = []

        def answer():
            conn, _ = target.accept()
            conn.settimeout(5)
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
            conn.close()
            content = json.loads(buf.split(b"\n", 1)[0])["message"]["content"]
            reply_to = re.search(r"reply-to \S+ uds:(\S+?\.sock)", content).group(1)
            seen.append(reply_to)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(reply_to)
            s.sendall((json.dumps({"type": "user", "message": {"role": "user", "content": "the answer"},
                                   "from": "uds:" + target_path}) + "\n").encode())
            s.close()
        threading.Thread(target=answer, daemon=True).start()
        (self.sessions / "3000001.json").write_text(json.dumps(
            {"pid": os.getpid(), "sessionId": "fixture", "name": "target", "kind": "interactive",
             "messagingSocketPath": target_path, "status": "idle", "startedAt": int(time.time() * 1000)}))
        # The CLI beside the kernel under test (bin/ next to lib/). A copy without the fix is never run here: it
        # would bind its listener in the shared /tmp/cc-socks.
        cli = LIB.parent / "bin" / "communicate"
        resolver = subprocess.run(["bash", "-c", 'source "$1/lib/common.sh"; comm_socket_dir', "-", str(LIB.parent)],
                                  env=self.env(**extra), capture_output=True, text=True, timeout=30)
        self.assertEqual(resolver.stdout.strip(), guard or self.per_user,
                         "refusing to run a CLI that would use another dir")
        r = subprocess.run([str(cli), "ask", "target", "--as", "asker", "--timeout", "10", "--", "a question"],
                           env=self.env(COMM_ASK_GRACE="0", **extra), capture_output=True, text=True, timeout=60)
        return seen, r


if __name__ == "__main__":
    unittest.main()
