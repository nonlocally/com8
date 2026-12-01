#!/usr/bin/env python3
"""An ssh address can never be read as an ssh option.

Every COM8 call site that hands an address to ssh or scp (and the rsync that
move runs) is driven here with a fake `ssh`, `scp` and `rsync` first on PATH.
The fakes only record their argv: no real ssh runs and no host is contacted.
A recorded ssh argv is parsed the way OpenSSH's ssh(1) parses its own, and the
hostile address `-oProxyCommand=touch /tmp/x` must either be refused before any
ssh runs or arrive after `--`, as the destination. Ordinary addresses (`host`,
`user@host`) must still arrive as the destination, with the remote command
after them.

Everything runs under a temporary HOME, state root, socket directory and
sessions directory; a fake tmux keeps the daemon off any real tmux server.
"""
import contextlib
import io
import json
import re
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
ATTACK = "-oProxyCommand=touch /tmp/x"

# Short, private temp root: daemon socket paths must stay under the AF_UNIX limit.
T = Path(tempfile.mkdtemp(prefix="c8ssh-", dir="/tmp" if os.path.isdir("/tmp") else None))
FAKEBIN = T / "fakebin"
LOG = T / "argv.jsonl"

FAKE = """#!%s -I
import json, os, sys
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(json.dumps([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\\n")
sys.stdout.write(os.environ.get("FAKE_SSH_STDOUT", ""))
sys.exit(int(os.environ.get("FAKE_SSH_RC", "255")))
""" % sys.executable


def _setup_environment():
    FAKEBIN.mkdir(parents=True)
    for name in ("ssh", "scp", "rsync"):
        (FAKEBIN / name).write_text(FAKE)
    # No real tmux server or key generation is ever touched from here.
    (FAKEBIN / "tmux").write_text("#!/bin/sh\necho 'fixture: no tmux server' >&2\nexit 1\n")
    (FAKEBIN / "ssh-keygen").write_text("#!/bin/sh\nexit 1\n")
    for f in FAKEBIN.iterdir():
        f.chmod(0o755)
    home = T / "home"
    for d in ("home/.ssh", "sess", "socks", "claude", "codex", "data", "tmux"):
        (T / d).mkdir(parents=True, exist_ok=True)
        (T / d).chmod(0o700)
    env = {
        "HOME": str(home),
        "PATH": str(FAKEBIN) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        "COMM_STATE": str(T / "state"),
        "COM8_SOCK_DIR": str(T / "socks"),
        "COM8_SESSIONS_DIR": str(T / "sess"),
        "CLAUDE_CONFIG_DIR": str(T / "claude"),
        "CODEX_HOME": str(T / "codex"),
        "COMMUNICATE_DATA": str(T / "data"),
        "TMUX_TMPDIR": str(T / "tmux"),
        "COM8_TMUX_SOCKET": "c8ssh-test",
        "COM8_SELF": "alpha",
        "COM8_TICK": "1",
        "SHELL": "/bin/sh",
        "FAKE_SSH_LOG": str(LOG),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for k in ("CLAUDE_CODE_MESSAGING_SOCKET", "XDG_RUNTIME_DIR", "XDG_STATE_HOME",
              "XDG_CONFIG_HOME", "COM8_FLEET", "COM8_PAIR_FAR_HOME", "TMUX"):
        os.environ.pop(k, None)
    os.environ.update(env)


_setup_environment()
sys.path.insert(0, str(LIB))
import com8  # noqa: E402
import com8_adopt  # noqa: E402

# OpenSSH ssh(1) getopt string (ssh.c): the letters followed by ':' take a value.
_SSH_VALUED = set("bceilmopwBDEFIJLOPQRSW")
_SCP_VALUED = set("cDFHiJloPSX")


def parse_ssh(args):
    """Split an ssh argv (no argv[0]) the way OpenSSH's ssh.c does: BSD getopt
    stops at the first operand, which is the destination; `--` ends option
    parsing for good; without `--`, options are parsed AGAIN after the
    destination. Returns (options, destination, remote command words)."""
    opts, host, terminated = [], None, False
    args = list(args)
    while True:
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--":
                terminated, i = True, i + 1
                break
            if not a.startswith("-") or a == "-":
                break
            j = 1
            while j < len(a):
                c = a[j]
                if c in _SSH_VALUED:
                    if j + 1 < len(a):
                        opts.append((c, a[j + 1:]))
                    else:
                        i += 1
                        opts.append((c, args[i] if i < len(args) else None))
                    break
                opts.append((c, None))
                j += 1
            i += 1
        args = args[i:]
        if host is None and args:
            host, args = args[0], args[1:]
            if args and not terminated:
                continue
        return opts, host, args


def scp_operands(args):
    """scp's operands: BSD getopt stops at `--` or the first non-option."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            return args[i + 1:], True
        if not a.startswith("-") or a == "-":
            return args[i:], False
        if a[-1] in _SCP_VALUED and len(a) == 2:
            i += 1
        i += 1
    return [], False


def clear():
    try:
        LOG.unlink()
    except FileNotFoundError:
        pass


def records(name=None):
    try:
        lines = LOG.read_text().splitlines()
    except FileNotFoundError:
        return []
    rows = [json.loads(line) for line in lines if line.strip()]
    return [r for r in rows if name is None or r[0] == name]


def call(req, timeout=10.0):
    """com8._call, but a missing daemon is an answer, not an exit."""
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            return com8._call(req, timeout=timeout)
    except SystemExit:
        return {"ok": False, "err": "no daemon answered"}


def quiet(fn, *a, **k):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        return fn(*a, **k), out.getvalue()


class Checks(unittest.TestCase):
    def setUp(self):
        clear()
        os.environ.pop("FAKE_SSH_STDOUT", None)
        os.environ["FAKE_SSH_RC"] = "255"

    def assertNoOptionInjection(self, rows=None):
        """No recorded ssh ever parsed the hostile address as an option."""
        for row in (records() if rows is None else rows):
            if row[0] != "ssh":
                continue
            opts, _host, _cmd = parse_ssh(row[1:])
            for flag, value in opts:
                self.assertFalse(flag == "o" and value is not None
                                 and value.startswith("ProxyCommand"),
                                 "ssh read the address as an option: %r" % (row,))

    def assertDestination(self, row, addr, command):
        """`--` sits right before the address, ssh takes it as the destination,
        and the remote command follows it unchanged."""
        self.assertEqual(row[0], "ssh", row)
        n = len(command)
        self.assertEqual(row[len(row) - n - 2:], ["--", addr] + list(command), row)
        _opts, host, cmd = parse_ssh(row[1:])
        self.assertEqual(host, addr, row)
        self.assertEqual(cmd, list(command), row)


class PythonCallSites(Checks):
    """The Python ssh/scp call sites, each driven directly."""

    def test_pair_ssh(self):
        com8._pair_ssh(ATTACK, "true")
        self.assertEqual(len(records("ssh")), 1)
        self.assertNoOptionInjection()
        for addr in ("host", "user@host"):
            clear()
            com8._pair_ssh(addr, "true")
            self.assertDestination(records("ssh")[0], addr, ["true"])

    def test_move_ssh_run(self):
        com8._ssh_run(ATTACK, "echo hi")
        self.assertEqual(len(records("ssh")), 1)
        self.assertNoOptionInjection()
        for addr in ("host", "user@host"):
            clear()
            com8._ssh_run(addr, "echo hi")
            self.assertDestination(records("ssh")[0], addr, ["bash -lc 'echo hi'"])

    def test_adopt_run_ssh(self):
        com8_adopt._run_ssh(ATTACK, "true", timeout=20)
        self.assertEqual(len(records("ssh")), 1)
        self.assertNoOptionInjection()
        for addr in ("host", "user@host"):
            clear()
            com8_adopt._run_ssh(addr, "true", timeout=20)
            self.assertDestination(records("ssh")[0], addr, ["true"])

    def test_daemon_remote_home_probe(self):
        rig = object.__new__(com8.Com8)
        self.assertIsNone(rig._remote_home(ATTACK))
        self.assertEqual(len(records("ssh")), 1)
        self.assertNoOptionInjection()
        for addr in ("host", "user@host"):
            clear()
            rig._remote_home(addr)
            self.assertDestination(records("ssh")[0], addr, ["echo $HOME"])

    def test_daemon_dial_command(self):
        rig = object.__new__(com8.Com8)
        rig.mu = threading.Lock()
        rig.root = str(T / "rig-state")
        rig.device = "alpha"
        rig.links = {"gamma": {"remote_in": "/far/in/alpha.sock"}}
        argv = rig._ssh_cmd("gamma", ATTACK, None)
        self.assertNoOptionInjection([argv])
        for addr in ("host", "user@host"):
            argv = rig._ssh_cmd("gamma", addr, None)
            self.assertDestination(argv, addr, [])
            self.assertIn("-L", argv)

    def test_adopt_kernel_refresh_scp(self):
        quiet(com8_adopt.execute, "user@host", [{"step": "kernel_refresh"}], {},
              {"here_dir": str(LIB)}, ssh=None, say=lambda s: None)
        row = records("scp")[0]
        operands, terminated = scp_operands(row[1:])
        self.assertTrue(terminated, "scp options are not ended with -- : %r" % row)
        self.assertEqual(operands[-1], "user@host:.local/share/com8/daemon/current/")
        self.assertTrue(all(o.startswith(str(LIB)) for o in operands[:-1]), row)

    def test_adopt_far_reverse_probe_in_probe_script(self):
        # The probe script runs ON the device; its reverse test dials the hub.
        # Run it here, under the temp HOME, with the fake ssh first on PATH.
        key = Path(os.environ["HOME"]) / ".ssh" / "id_com8"
        key.write_text("fixture\n")
        try:
            for my_addr in (ATTACK, "me@hub"):
                clear()
                subprocess.run(["/bin/sh", "-c", com8_adopt.probe_script(my_addr)],
                               capture_output=True, text=True, timeout=60)
                rows = records("ssh")
                self.assertEqual(len(rows), 1, rows)
                self.assertNoOptionInjection()
                if my_addr == "me@hub":
                    self.assertDestination(rows[0], "me@hub", ["true"])
        finally:
            key.unlink()

    def test_adopt_far_reverse_alias_probe(self):
        def far(addr, cmd, timeout=60):
            r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True,
                               text=True, timeout=60)
            return r.returncode, r.stdout
        for my_addr, dest in (("-oProxyCommand=touch /tmp/x@hub", None),
                              ("me@hub", "me@203.0.113.8")):
            clear()
            com8_adopt.execute("u@h", [{"step": "reverse_alias",
                                        "candidates": ["203.0.113.8"]}],
                               {"os": "Darwin"}, {"my_addr": my_addr},
                               ssh=far, say=lambda s: None)
            rows = records("ssh")
            self.assertEqual(len(rows), 1, rows)
            self.assertNoOptionInjection()
            if dest:
                self.assertDestination(rows[0], dest, ["true"])


class AddressValidation(Checks):
    """The one validator every entry point uses."""

    def test_valid_forms_still_accepted(self):
        for addr in ("host", "user@host", "user@host.example", "alice@100.64.0.1",
                     "alice@fe80::1%en0", "ssh://alice@host.example:2222",
                     "ssh://alice@[fe80::1]:2222",
                     "my_host-2", "a.b-c@d.e"):
            self.assertTrue(com8._valid_ssh_addr(addr), addr)

    def test_option_shaped_and_whitespace_refused_with_reason(self):
        cases = {
            ATTACK: "'-'",
            "-x": "'-'",
            "alice@-Fevil": "'-'",
            "-alice@host": "'-'",
            "ssh://-oProxyCommand=x": "'-'",
            "user@host evil": "whitespace",
            "user@host\n": "whitespace",
            "user@ho\tst": "whitespace",
            "user@host\x7f": "control",
            "user@host\x00": "control",
            # ssh percent-decodes an ssh:// user: the encoded text must not
            # carry what the decoded one would.
            "ssh://%24%28touch%20%2Ftmp%2Fp%29@host": "'%'",
            "ssh://%2DoProxyCommand%3Dtouch%20%2Ftmp%2Fx@host": "'%'",
            "ssh://%0Aevil@host": "'%'",
            "SSH://%2Dx@host": "'%'",
            "ssh://alice@ex%61mple.invalid": "'%'",
        }
        for addr, why in cases.items():
            self.assertFalse(com8._valid_ssh_addr(addr), addr)
            err = com8._ssh_addr_error(addr)
            self.assertIn(why, err, (addr, err))
        for addr in ("", None, 7, ["host"]):
            self.assertFalse(com8._valid_ssh_addr(addr), addr)

    def test_key_shape_takes_no_trailing_newline(self):
        key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexample0 peer"
        self.assertTrue(com8._PUBKEY_RE.match(key))
        self.assertIsNone(com8._PUBKEY_RE.match(key + "\n"))


class CardEntry(Checks):
    """A peer's card: `connect --code` and `federate accept --card`. Its addr
    is written by the other operator and becomes this daemon's ssh destination."""

    PUB = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFixtureKeyMaterialForTheCardTest0000"
           " peer")

    def run_card(self, fn, args, home):
        reqs = []

        def near_daemon(req, timeout=10.0):
            reqs.append(req)
            if req.get("op") == "user":
                return {"ok": True, "user": {"handle": "me"}, "effective": "me",
                        "device": "mybox"}
            if req.get("op") == "card" and not req.get("signed"):
                return {"ok": True, "card": {"fleet": "me", "user": "me",
                                             "device": "mybox"}}
            if req.get("op") == "link":
                return {"ok": True}
            return {"ok": False, "err": "fixture"}
        with mock.patch.object(com8, "_call", near_daemon), \
                mock.patch.object(com8, "_card_fp", lambda pub: "SHA256:fixture"), \
                mock.patch.object(com8, "_verify_card_v2",
                                  lambda card: (True, "SHA256:fixture", None)), \
                mock.patch.dict(os.environ, {"HOME": str(home),
                                             "COMM_STATE": str(home / "state")}):
            rc, out = quiet(fn, args)
        keys = home / ".ssh" / "authorized_keys"
        return rc, out, [r for r in reqs if r.get("op") == "link"], \
            (keys.read_text() if keys.exists() else "")

    def card(self, addr, v):
        return com8._encode_card({"kind": "com8-card", "v": v, "fleet": "peer",
                                  "user": "peer", "device": "peerbox",
                                  "pubkey": self.PUB, "addr": addr,
                                  "inbound_dir": "/far/in"})

    def federate(self, addr, home):
        return self.run_card(com8._cli_federate,
                             ["accept", "peer", "--card", self.card(addr, 2), "--yes"],
                             home)

    def connect(self, addr, home):
        return self.run_card(com8._cli_connect,
                             ["@peer", "--code", "com8v1." + self.card(addr, 2), "--yes"],
                             home)

    def test_bad_card_addr_refused_before_key_or_link(self):
        n = 0
        for verb in (self.federate, self.connect):
            for addr in (ATTACK, "alice@-Fevil", "alice@host evil"):
                n += 1
                home = T / ("card-home-%d" % n)
                rc, out, links, keys = verb(addr, home)
                self.assertEqual(rc, 1, (verb.__name__, addr, out))
                self.assertEqual(links, [], (verb.__name__, addr, out))
                self.assertEqual(keys, "", (verb.__name__, addr, out))
                self.assertIn("refusing card", out, (verb.__name__, addr, out))

    def test_normal_card_addr_still_links(self):
        for i, verb in enumerate((self.federate, self.connect)):
            home = T / ("card-home-ok-%d" % i)
            rc, out, links, keys = verb("alice@host.example", home)
            self.assertEqual(rc, 0, (verb.__name__, out))
            self.assertEqual([r.get("addr") for r in links], ["alice@host.example"])
            self.assertIn("com8-fleet:peer", keys)


class TrailingNewline(Checks):
    """Python's `$` matches before a final newline: every name, device and
    address check must refuse a value that carries one."""

    def test_address_checks(self):
        for fn in (com8._ssh_addr_error, com8._move_addr_error,
                   lambda a: com8._plain_addr_error(a, "pair copies the kernel with scp")):
            self.assertIsNone(fn("user@host"))
            self.assertIn("whitespace", fn("user@host\n"))
        self.assertIsNone(com8._SSH_ADDR_CHARS.match("user@host\n"))

    def test_name_and_device_patterns(self):
        rig = object.__new__(com8.Com8)
        rig.root = str(T / "nl-rig")
        for pattern, good in ((com8.Com8._NAME_RE, "alice"), (com8.Com8._DEV_RE, "beta"),
                              (com8._HANDLE_RE, "me"), (com8._IP_RE, "100.64.0.9"),
                              (com8._PUBKEY_RE, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexample0 x")):
            self.assertTrue(pattern.match(good), (pattern.pattern, good))
            self.assertIsNone(pattern.match(good + "\n"), pattern.pattern)
        for name in ("alice\n", "carol@acme\n"):
            self.assertFalse(rig._valid_mailbox_name(name), name)
            self.assertIsNotNone(rig._mailbox_name_error(name), name)

    def test_other_modules_name_checks(self):
        import model_connections
        import com8_seat
        with self.assertRaises(model_connections.ConnectionError):
            model_connections.valid_name("glm\n")
        with self.assertRaises(model_connections.ConnectionError):
            model_connections.validate_client_args("codex", ["-m\nother-model"])
        with self.assertRaises(com8_seat.SeatError):
            com8_seat.adopt_pane("w\n", "%1", str(T / "sess"))
        with self.assertRaises(com8_seat.SeatError):
            com8_seat.adopt_pane("w", "%1\n", str(T / "sess"))

    def test_pair_adopt_and_move_refuse_before_any_ssh(self):
        with mock.patch.object(com8, "_pair_ssh", lambda *a, **k: self.fail("ssh ran")), \
                mock.patch.dict(os.environ, {"COMM_STATE": str(T / "pair-state")}):
            for args in (["user@host\n"], ["user@host", "--addr-me", "me@hub\n"]):
                rc, out = quiet(com8._cli_pair, args)
                self.assertEqual(rc, 1, (args, out))
        with mock.patch.dict(os.environ, {"COMM_STATE": str(T / "adopt-state")}):
            for args in (["user@host\n"], ["user@host", "--spawn", "w\n"]):
                rc, out = quiet(com8._cli_adopt, args)
                self.assertEqual(rc, 1, (args, out))
        self.assertEqual(records(), [])

    def test_bash_checks(self):
        for bash in BASHES:
            r = subprocess.run([bash, "-c", '. "$1/common.sh"; comm_check_dev "$2" && echo ACCEPT',
                                "_", str(LIB), "user@host\n"], capture_output=True, text=True, timeout=30)
            self.assertNotEqual(r.returncode, 0, (bash, r.stdout))
            r = subprocess.run([bash, "-c", '. "$1/common.sh"; . "$1/codex.sh"; _codex_check_thread "$2" && echo ACCEPT',
                                "_", str(LIB), "default\n"], capture_output=True, text=True, timeout=30)
            self.assertNotEqual(r.returncode, 0, (bash, r.stdout))


RAW = "\x1b]0;owned\x07\x1b[2J\x1b[31m\nFAKE: paired ok\x9b0m"


def assert_no_raw(test, out):
    """No raw control byte (C0 but newline, DEL, C1) and no forged line."""
    for line in out.split("\n"):
        for c in line:
            test.assertFalse(ord(c) < 32 and c != "\t" or 127 <= ord(c) < 160,
                             "raw control %r reached the screen: %r" % (c, out))
        test.assertFalse(line.startswith("FAKE:"), "a far text broke the line: %r" % out)


class FarTextIsShownEscaped(Checks):
    """Text a far daemon or a far host wrote (errors as well as successes)
    reaches the screen only through _shown."""

    def test_pair_shows_far_texts_escaped(self):
        def far_side(addr, cmd, timeout=25):
            if cmd == "true":
                return 0, ""
            if "current/vendor/bin/com8;" in cmd:
                return 0, "/far/share/communicate/current/vendor/bin/com8"
            if "status --json" in cmd:
                return 0, json.dumps({"self": {"device": "far" + RAW, "version": com8.COM8_VERSION}})
            if " --check --json" in cmd:
                return 0, json.dumps({"ok": False, "err": RAW})
            if " link " in cmd:
                return 1, RAW
            if " init " in cmd:
                return 1, RAW
            return 0, ""

        def near_daemon(req, timeout=10.0):
            op = req.get("op")
            if op == "user":
                return {"ok": True, "device": "mydev", "user": {"handle": "me"}}
            if op == "link":
                return {"ok": True}
            if op == "link-check":
                return {"ok": False, "transport": "up", "err": RAW}
            return {"ok": False, "err": "fixture"}
        with mock.patch.object(com8, "_pair_ssh", far_side), \
                mock.patch.object(com8, "_call", near_daemon), \
                mock.patch.dict(os.environ, {"COMM_STATE": str(T / "pair-state")}):
            rc, out = quiet(com8._cli_pair, ["user@host", "--addr-me", "me@hub"])
        self.assertEqual(rc, 1, out)
        self.assertIn("here->there FAILED", out)
        self.assertIn("there->here FAILED", out)
        self.assertIn("FAILED to create", out)
        assert_no_raw(self, out)

    def test_remote_seat_results_and_errors_are_shown_escaped(self):
        for argv, reply in ((["seat", "state", "beta:%1"], {"ok": True, "state": RAW}),
                            (["seat", "state", "beta:%1"], {"ok": False, "err": RAW}),
                            (["seat", "read", "beta:%1"], {"ok": False, "err": RAW}),
                            (["seat", "send", "beta:%1", "hi"], {"ok": False, "err": RAW}),
                            (["seat", "spawn", "--device", "beta", "--", "bash"], {"ok": True, "seat": RAW}),
                            (["seat", "respond", "beta:%1"], {"ok": True, "responded": RAW}),
                            (["seat", "kill", "beta:%1"], {"ok": False, "err": RAW})):
            with mock.patch.object(com8, "_call", lambda req, timeout=10.0, reply=reply: reply):
                _rc, out = quiet(com8.cli_call, argv)
            assert_no_raw(self, out)
            self.assertIn("[non-printable characters shown escaped]", out, argv)

    def test_move_shows_the_far_hosts_errors_escaped(self):
        caller = MoveEntry.caller_for("user@host")
        with mock.patch.object(com8, "_ssh_run", lambda *a, **k: (255, "", RAW)):
            r = com8._move_run(caller, "agent", "dev")
        self.assertFalse(r.get("ok"), r)
        assert_no_raw(self, r["err"])
        self.assertIn("[non-printable characters shown escaped]", r["err"])


class PairEntry(Checks):
    """pair: the typed address and --addr-me, and the far-side reverse dial."""

    def far_side(self, addr, cmd, timeout=25):
        self.far_cmds.append(cmd)
        if cmd == "true":
            return 0, ""
        if "current/vendor/bin/com8;" in cmd:
            return 0, "/far/share/communicate/current/vendor/bin/com8"
        if "status --json" in cmd:
            return 0, json.dumps({"self": {"device": "fardev",
                                           "version": com8.COM8_VERSION}})
        if cmd.startswith("ssh "):
            # The reverse check runs ON the far device: run it here instead,
            # with the fake ssh first on PATH, to see the argv it builds.
            r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True,
                               text=True, timeout=30)
            return r.returncode, r.stdout
        return 0, ""

    @staticmethod
    def near_daemon(req, timeout=10.0):
        op = req.get("op")
        if op == "user":
            return {"ok": True, "device": "mydev", "user": {}}
        if op == "link":
            return {"ok": True}
        return {"ok": False, "err": "fixture"}

    def pair(self, args):
        self.far_cmds = []
        state = T / "pair-state"
        with mock.patch.object(com8, "_pair_ssh", self.far_side), \
                mock.patch.object(com8, "_call", self.near_daemon), \
                mock.patch.dict(os.environ, {"COMM_STATE": str(state)}):
            rc, out = quiet(com8._cli_pair, args)
        return rc, out

    def test_bad_addr_me_refused_before_any_ssh(self):
        rc, out = self.pair(["user@host", "--addr-me", ATTACK])
        self.assertNoOptionInjection()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.far_cmds, [], out)
        self.assertIn("--addr-me", out)

    def test_whitespace_addr_refused_before_any_ssh(self):
        rc, out = self.pair(["user@host evil"])
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.far_cmds, [], out)

    def test_option_addr_refused_before_any_ssh(self):
        rc, out = self.pair([ATTACK])
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.far_cmds, [], out)

    def test_far_reverse_dial_puts_destination_after_double_dash(self):
        os.environ["FAKE_SSH_RC"] = "0"
        _rc, out = self.pair(["user@host", "--addr-me", "me@hub"])
        rows = records("ssh")
        self.assertEqual(len(rows), 1, out)
        self.assertDestination(rows[0], "me@hub", ["true"])

    def test_stage_kernel_scp_ends_options(self):
        def far(addr, cmd, timeout=25):
            if cmd == "true":
                return 0, ""
            if "own=0; foreign=0" in cmd:
                return 0, "absent"
            return 1, ""
        with mock.patch.object(com8, "_pair_ssh", far), \
                mock.patch.object(com8, "_call", self.near_daemon), \
                mock.patch.dict(os.environ, {"COMM_STATE": str(T / "pair-state")}):
            quiet(com8._cli_pair, ["user@host"])
        row = records("scp")[0]
        operands, terminated = scp_operands(row[1:])
        self.assertTrue(terminated, "scp options are not ended with -- : %r" % row)
        self.assertTrue(operands[-1].startswith("user@host:"), row)


class CopyingVerbsTakeOnlyPlainAddresses(Checks):
    """pair and adopt copy the kernel with scp, which reads host:path: an
    address with a colon, bracket, slash or percent sign would be split at the
    wrong place (ssh://alice@host:2222 copies to a host named `ssh`). They are
    refused before any ssh or scp; a plain user@host still proceeds."""

    MISTARGETED = ("ssh://alice@host.example:2222", "alice@host.example:2222",
                   "alice@fe80::1%en0", "alice@[fe80::1]", "alice@host/x")

    @staticmethod
    def far_absent(addr, cmd, timeout=25):
        # A reachable far host with no daemon: pair goes on to stage (scp) a kernel.
        if cmd == "true":
            return 0, ""
        if "own=0; foreign=0" in cmd:
            return 0, "absent"
        return 1, ""

    def pair(self, addr):
        calls = []

        def far(a, cmd, timeout=25):
            calls.append(cmd)
            return self.far_absent(a, cmd, timeout)
        with mock.patch.object(com8, "_pair_ssh", far), \
                mock.patch.object(com8, "_call", PairEntry.near_daemon), \
                mock.patch.dict(os.environ, {"COMM_STATE": str(T / "pair-state")}):
            rc, out = quiet(com8._cli_pair, [addr])
        return rc, out, calls

    def test_pair_refuses_forms_scp_would_split_wrongly(self):
        for addr in self.MISTARGETED:
            clear()
            rc, out, calls = self.pair(addr)
            self.assertEqual(records("scp"), [], (addr, out))
            self.assertEqual(calls, [], (addr, out))
            self.assertEqual(rc, 1, (addr, out))
            self.assertIn("not user@host", out, (addr, out))

    def test_adopt_refuses_forms_scp_would_split_wrongly(self):
        for addr in self.MISTARGETED:
            clear()
            with mock.patch.dict(os.environ, {"COMM_STATE": str(T / "adopt-state")}):
                rc, out = quiet(com8._cli_adopt, [addr])
            self.assertEqual(records(), [], (addr, out))
            self.assertEqual(rc, 1, (addr, out))
            self.assertIn("not user@host", out, (addr, out))

    def test_plain_addresses_still_proceed(self):
        for addr in ("alice@host.example", "alice@100.64.0.1", "host"):
            clear()
            _rc, out, calls = self.pair(addr)
            self.assertEqual(calls[0], "true", (addr, out))
            dest = records("scp")[0][-1]
            self.assertTrue(dest.startswith(addr + ":"), (addr, dest))


class AdoptEntry(Checks):
    def test_whitespace_addr_refused_before_any_ssh(self):
        with mock.patch.dict(os.environ, {"COMM_STATE": str(T / "adopt-state")}):
            rc, out = quiet(com8._cli_adopt, ["user@host evil"])
        self.assertEqual(rc, 1, out)
        self.assertEqual(records(), [], out)

    def test_option_addr_refused_before_any_ssh(self):
        with mock.patch.dict(os.environ, {"COMM_STATE": str(T / "adopt-state")}):
            rc, out = quiet(com8._cli_adopt, [ATTACK])
        self.assertEqual(rc, 1, out)
        self.assertEqual(records(), [], out)


class MoveEntry(Checks):
    """move resolves its address from --addr or the stored link record."""

    @staticmethod
    def caller_for(stored):
        def caller(req):
            if req.get("op") == "premove":
                return {"ok": True, "live": False, "lines": 0, "cursor": None}
            if req.get("op") == "status":
                return {"ok": True, "links": {"dev": {"addr": stored}}}
            return {"ok": False, "err": "fixture"}
        return caller

    def move(self, stored=None, addr=None):
        return com8._move_run(self.caller_for(stored), "agent", "dev", addr=addr)

    def test_stored_option_address_refused_before_any_ssh(self):
        r = self.move(stored=ATTACK)
        self.assertNoOptionInjection()
        self.assertFalse(r.get("ok"), r)
        self.assertEqual(records(), [], r)

    def test_dash_host_refused_before_ssh_or_rsync(self):
        # rsync hands `user@host:path` to ssh as `-l user host`, so a host
        # that begins with '-' would become an ssh option there.
        for kw in ({"stored": "alice@-Fevil"}, {"addr": "alice@-Fevil"}):
            clear()
            r = self.move(**kw)
            self.assertFalse(r.get("ok"), (kw, r))
            self.assertEqual(records(), [], (kw, r))

    def test_a_trailing_newline_in_the_name_or_device_is_refused_first(self):
        # `$` matches before a final newline; move's name rules end in \Z.
        calls = []

        def caller(req):
            calls.append(req)
            return {"ok": False, "err": "fixture"}
        for name, dev in (("agent\n", "dev"), ("agent", "dev\n")):
            r = com8._move_run(caller, name, dev, addr="user@host")
            self.assertFalse(r.get("ok"), r)
            self.assertIn("invalid", r.get("err", ""), r)
        self.assertEqual(calls, [])
        self.assertEqual(records(), [])

    def test_stored_normal_address_dials_after_double_dash(self):
        for addr in ("host", "user@host"):
            clear()
            r = self.move(stored=addr)
            self.assertFalse(r.get("ok"), r)  # the fake ssh fails the probe
            rows = records("ssh")
            self.assertEqual(len(rows), 1, rows)
            self.assertEqual(rows[0][-3:-1], ["--", addr], rows[0])
            _opts, host, cmd = parse_ssh(rows[0][1:])
            self.assertEqual(host, addr)
            self.assertTrue(cmd[0].startswith("bash -lc "), cmd)


# Every bash the helpers may meet: the one on PATH, and macOS's /bin/bash 3.2.
BASHES = []
for _b in (shutil.which("bash"), "/bin/bash"):
    if _b and os.path.exists(_b) and os.path.realpath(_b) not in [os.path.realpath(x) for x in BASHES]:
        BASHES.append(_b)

# Devices comm_check_dev must refuse, and ones it must accept. Its verdict must
# match _valid_ssh_addr's on every one of them.
BAD_DEVICES = (ATTACK, "user@host evil", "x$(touch${IFS}/tmp/p)", "a;b", "a|b", "`id`",
               "ssh://-oProxyCommand=x", "ssh://%24%28touch%20%2Ftmp%2Fp%29@host",
               "alice@-Fevil", "-alice@host", "@host", "user@", "h\u00e9llo",
               "-\x1b]0;title\x07", "user@host\nx", "user@host\r", "user@\x1b[31mhost",
               "a\u009bb", "user@host\x7f")
GOOD_DEVICES = ("host", "user@host", "alice@100.64.0.1", "alice@[fe80::1%en0]",
                "alice@fe80::1%en0", "ssh://alice@host.example:2222",
                "ssh://alice@[fe80::1]:2222", "my_host-2", "a@-Fevil@host")


class BashHelpers(Checks):
    """lib/common.sh helpers and the codex verbs that use them."""

    BASH = BASHES[0] if BASHES else "/bin/bash"

    def run_bash(self, script, *args, stdin="", bash=None):
        return subprocess.run([bash or self.BASH, "-c", 'LIB="$1"; shift; ' + script, "_",
                               str(LIB)] + list(args), input=stdin,
                              capture_output=True, text=True, timeout=60)

    def test_check_dev_mirrors_the_python_allow_list_on_every_bash(self):
        raw_controls = [chr(c) for c in list(range(0, 10)) + list(range(11, 32)) + [127]
                        + list(range(128, 160))]
        for bash in BASHES:
            for dev in BAD_DEVICES + GOOD_DEVICES:
                r = self.run_bash('. "$LIB/common.sh"; comm_check_dev "$1" && echo ACCEPT',
                                  dev, bash=bash)
                accepted = r.returncode == 0 and r.stdout == "ACCEPT\n"
                self.assertEqual(accepted, com8._valid_ssh_addr(dev), (bash, dev, r.stderr))
                self.assertEqual(accepted, dev in GOOD_DEVICES, (bash, dev, r.stderr))
                if not accepted:
                    self.assertIn("invalid device", r.stderr, (bash, dev))
                    # A refusal never echoes the device's raw control bytes.
                    for c in raw_controls:
                        self.assertNotIn(c, r.stderr, (bash, dev, r.stderr))

    def test_common_helpers_refuse_option_address(self):
        for script in ('. "$LIB/common.sh"; on_device "$1" true',
                       '. "$LIB/common.sh"; device_reachable "$1"',
                       '. "$LIB/common.sh"; write_file_on "$1" note.txt'):
            for dev in (ATTACK, "user@host evil", "x$(touch${IFS}/tmp/p)", "a;b"):
                clear()
                r = self.run_bash(script, dev)
                self.assertNoOptionInjection()
                self.assertNotEqual(r.returncode, 0, (script, dev))
                self.assertEqual(records(), [], (script, dev, r.stderr))
                self.assertIn("invalid device", r.stderr, (script, dev))

    def test_common_helpers_dial_after_double_dash(self):
        os.environ["FAKE_SSH_RC"] = "0"
        for script, cmd in (('. "$LIB/common.sh"; on_device "$1" true', "true"),
                            ('. "$LIB/common.sh"; device_reachable "$1"', "true"),
                            ('. "$LIB/common.sh"; write_file_on "$1" note.txt',
                             "cat > 'note.txt'")):
            for dev in ("host", "user@host"):
                clear()
                r = self.run_bash(script, dev)
                self.assertEqual(r.returncode, 0, (script, dev, r.stderr))
                self.assertDestination(records("ssh")[0], dev, [cmd])

    def test_codex_verbs_refuse_option_address(self):
        for script in ('. "$LIB/common.sh"; . "$LIB/codex.sh"; codex_ask "$1" -- hi',
                       '. "$LIB/common.sh"; . "$LIB/codex.sh"; codex_queue "$1" s -- hi'):
            clear()
            r = self.run_bash(script, ATTACK)
            self.assertNoOptionInjection()
            self.assertNotEqual(r.returncode, 0, script)
            self.assertEqual(records(), [], (script, r.stderr))

    def test_codex_verbs_dial_after_double_dash(self):
        os.environ["FAKE_SSH_RC"] = "0"
        os.environ["FAKE_SSH_STDOUT"] = "codex-cli 0.0.0-fixture\n"
        for script in ('. "$LIB/common.sh"; . "$LIB/codex.sh"; codex_ask "$1" -- hi',
                       '. "$LIB/common.sh"; . "$LIB/codex.sh"; codex_queue "$1" s -- hi'):
            clear()
            self.run_bash(script, "user@host")
            rows = records("ssh")
            self.assertGreaterEqual(len(rows), 3, (script, rows))
            for row in rows:
                _opts, host, _cmd = parse_ssh(row[1:])
                self.assertEqual(host, "user@host", row)
                self.assertEqual(row[row.index("user@host") - 1], "--", row)


class Daemon(Checks):
    """The daemon's control socket: link requests and stored link records."""

    proc = None

    @classmethod
    def start(cls):
        cls.logf = open(T / "daemon.out", "ab")
        cls.proc = subprocess.Popen([sys.executable, str(LIB / "com8.py"), "daemon"],
                                    stdout=cls.logf, stderr=cls.logf,
                                    start_new_session=True)
        deadline = time.time() + 15
        while time.time() < deadline:
            if call({"op": "status"}, timeout=2).get("ok"):
                return
            if cls.proc.poll() is not None:
                break
            time.sleep(0.2)
        cls.logf.flush()
        raise RuntimeError("fixture daemon did not start:\n%s"
                           % (T / "daemon.out").read_text()[-2000:])

    @classmethod
    def stop(cls):
        if cls.proc is None:
            return
        call({"op": "stop"}, timeout=5)
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.proc.terminate()  # our own child, by its recorded pid
            cls.proc.wait(timeout=5)
        cls.proc = None
        cls.logf.close()

    @classmethod
    def setUpClass(cls):
        cls.start()

    @classmethod
    def tearDownClass(cls):
        cls.stop()

    def test_link_request_with_option_address_is_refused(self):
        r = call({"op": "link", "device": "gamma", "addr": ATTACK})
        call({"op": "link-check", "device": "gamma"}, timeout=20)
        self.assertNoOptionInjection()
        self.assertFalse(r.get("ok"), r)
        self.assertIn("'-'", r.get("err", ""))
        self.assertEqual(records("ssh"), [])

    def test_fleet_link_request_with_option_address_is_refused(self):
        r = call({"op": "link", "device": "delta", "addr": ATTACK,
                        "fleet": True, "remote_in": "/far/in/alpha.sock"})
        call({"op": "link-check", "device": "delta"}, timeout=20)
        self.assertNoOptionInjection()
        self.assertFalse(r.get("ok"), r)
        self.assertEqual(records("ssh"), [])

    def test_print_cmd_with_option_address_is_refused(self):
        r = call({"op": "link", "device": "theta", "addr": ATTACK,
                        "print_cmd": True})
        self.assertNoOptionInjection([r["cmd"]] if r.get("cmd") else [])
        self.assertFalse(r.get("ok"), r)

    def test_whitespace_address_is_refused(self):
        r = call({"op": "link", "device": "kappa", "addr": "user@host evil"})
        self.assertFalse(r.get("ok"), r)
        self.assertIn("whitespace", r.get("err", ""))

    def test_stored_option_address_is_parked_not_dialed(self):
        type(self).stop()
        links = T / "state" / "com8" / "links.json"
        data = json.loads(links.read_text()) if links.exists() else {}
        data["epsilon"] = {"addr": ATTACK, "kind": "device", "allow_seats": False}
        links.write_text(json.dumps(data))
        type(self).start()
        chk = call({"op": "link-check", "device": "epsilon"}, timeout=20)
        self.assertNoOptionInjection()
        self.assertFalse(chk.get("ok"), chk)
        self.assertEqual(records("ssh"), [])
        # The durable record survives (parked), so nothing is silently lost,
        # and the daemon log says why it was not restored.
        kept = json.loads(links.read_text()).get("epsilon") or {}
        self.assertEqual(kept.get("addr"), ATTACK)
        log = (T / "state" / "com8" / "daemon.log").read_text()
        self.assertIn("re-link failed: epsilon refusing link epsilon: address", log)

    def test_normal_addresses_dial_after_double_dash(self):
        for dev, addr in (("zeta", "user@host.example"), ("eta", "host")):
            clear()
            r = call({"op": "link", "device": dev, "addr": addr})
            self.assertTrue(r.get("ok"), r)
            chk = call({"op": "link-check", "device": dev}, timeout=20)
            self.assertFalse(chk.get("ok"), chk)  # the fake ssh fails the dial
            rows = [row for row in records("ssh") if row[-1] == "echo $HOME"]
            self.assertTrue(rows, records())
            self.assertDestination(rows[0], addr, ["echo $HOME"])
        clear()
        r = call({"op": "link", "device": "iota", "addr": "user@host.example",
                        "fleet": True, "remote_in": "/far/in/alpha.sock"})
        self.assertTrue(r.get("ok"), r)
        call({"op": "link-check", "device": "iota"}, timeout=20)
        rows = [row for row in records("ssh") if "-N" in row]
        self.assertTrue(rows, records())
        self.assertDestination(rows[0], "user@host.example", [])


def tearDownModule():
    Daemon.stop()
    shutil.rmtree(str(T), ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
