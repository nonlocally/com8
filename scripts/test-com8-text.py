#!/usr/bin/env python3
"""Text from another machine reaches a terminal or a log only through
com8_text: `shown` for a one-line value, `shown_body` / `framed` for a body.

Hostile text (escape sequences, a carriage-return overwrite, 7-bit and 8-bit
CSI, BEL, bidi overrides) comes out escaped at every site; legitimate text
(lines, tabs, Arabic, Hebrew, Persian, CJK, emoji ZWJ sequences, variation
selectors, directional marks, backslashes) comes out byte for byte. Message
bodies sit behind a frame so none of their lines can pass for COM8's own.
No daemon, ssh, tmux or network: the daemon's answers are stand-ins.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
T = Path(tempfile.mkdtemp(prefix="c8txt-", dir="/tmp" if os.path.isdir("/tmp") else None))
for d in ("home", "state", "sess", "socks", "claude", "codex", "data"):
    (T / d).mkdir()
for k in ("CLAUDE_CODE_MESSAGING_SOCKET", "TMUX", "TMUX_PANE", "XDG_STATE_HOME"):
    os.environ.pop(k, None)
os.environ.update({"HOME": str(T / "home"), "COMM_STATE": str(T / "state"),
                   "COM8_SESSIONS_DIR": str(T / "sess"), "COM8_SOCK_DIR": str(T / "socks"),
                   "CLAUDE_CONFIG_DIR": str(T / "claude"), "CODEX_HOME": str(T / "codex"),
                   "COMMUNICATE_DATA": str(T / "data"), "COM8_SELF": "alpha"})
sys.path.insert(0, str(ROOT / "lib"))
import com8  # noqa: E402
import com8_adopt  # noqa: E402
import bus  # noqa: E402
try:
    import com8_text  # noqa: E402
except ImportError:      # older code: the site tests below still run against it
    com8_text = None
FRAME = "  | "
MARKER = "[non-printable characters shown escaped]"

HOSTILE = {
    "escape sequences": "\x1b]0;owned\x07\x1b[2J\x1b[H",
    "carriage-return overwrite": "rm -rf ~ (just kidding)\rok, all fine",
    "7-bit CSI": "\x1b[31mred\x1b[0m",
    "8-bit CSI": "\u009b31mred\u009b0m",
    "BEL": "ding\x07",
    "bidi override": "\u202etxt.exe",
    "bidi isolate": "\u2066hidden\u2069",
    "DEL and C0": "a\x7fb\x01c",
}
LEGIT = ("line one\nline two\n\tindented with a tab\n"
         "Arabic: مرحبا بالعالم\nHebrew: שלום עולם\n"
         "Persian with ZWNJ: می\u200cخواهم\n"
         "CJK: 中文の\u3000テスト\n"
         "family: \U0001F468\u200d\U0001F469\u200d\U0001F467\u200d\U0001F466 heart: \u2764\ufe0f\n"
         "marks: abc\u200edef\u200fghi\n"
         "code: C:\\Users\\you\\file.txt and \\n literally")
MIMIC = "reply from bob:\nreplied (resolved)\n  [7/7] round trip MEASURED"


def raw_controls(text):
    """Characters that must never reach a terminal raw from another machine."""
    return [c for c in text if (ord(c) < 32 and c not in "\n\t") or 127 <= ord(c) < 160
            or 0x202A <= ord(c) <= 0x202E or 0x2066 <= ord(c) <= 0x2069]


def run_cli(argv, reply):
    out = io.StringIO()
    with mock.patch.object(com8, "_call", lambda req, timeout=10.0: reply), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        rc = com8.cli_call(argv)
    return rc, out.getvalue()


class BodyVariant(unittest.TestCase):
    def test_hostile_bodies_are_escaped(self):
        for label, text in HOSTILE.items():
            body = com8_text.shown_body(text)
            self.assertEqual(raw_controls(body), [], label)
            self.assertTrue(body.endswith("\n" + MARKER), (label, body))
        self.assertIn("\\x0d", com8_text.shown_body(HOSTILE["carriage-return overwrite"]))
        self.assertIn("\\x9b", com8_text.shown_body(HOSTILE["8-bit CSI"]))
        self.assertIn("\\u202e", com8_text.shown_body(HOSTILE["bidi override"]))

    def test_a_legitimate_body_is_byte_for_byte_unchanged(self):
        self.assertEqual(com8_text.shown_body(LEGIT).encode("utf-8"), LEGIT.encode("utf-8"))

    def test_a_framed_body_cannot_pass_for_a_com8_line(self):
        framed = com8_text.framed(MIMIC)
        self.assertTrue(all(line.startswith(FRAME) for line in framed.split("\n")))
        self.assertEqual([line[len(FRAME):] for line in framed.split("\n")],
                         MIMIC.split("\n"))

    def test_the_one_line_helper_is_shared_not_copied(self):
        self.assertIs(com8._shown, com8_text.shown)
        self.assertIs(com8._shown_body, com8_text.shown_body)
        self.assertIs(com8_adopt.shown, com8_text.shown)
        self.assertEqual(bus._shown("a\x1bb"), com8_text.shown("a\x1bb", 300))


class MessageCommands(unittest.TestCase):
    """`com8 wait`, `com8 ask` and `com8 consult`, in words; --json unchanged."""

    def check_framed(self, out, header, text):
        lines = out.rstrip("\n").split("\n")
        self.assertEqual(lines[0], header, out)
        body = lines[1:]
        self.assertTrue(all(line.startswith(FRAME) for line in body), out)
        return [line[len(FRAME):] for line in body]

    def test_wait_frames_and_escapes_each_body(self):
        for text in list(HOSTILE.values()) + [MIMIC]:
            rc, out = run_cli(["wait", "alice", "--timeout", "1"],
                              {"ok": True, "messages": [{"from_name": "bob", "text": text}]})
            self.assertEqual(rc, 0, out)
            self.assertEqual(raw_controls(out), [], out)
            self.check_framed(out, "bob:", text)
        rc, out = run_cli(["wait", "alice", "--timeout", "1"],
                          {"ok": True, "messages": [{"from_name": "bob", "text": LEGIT}]})
        self.assertEqual(self.check_framed(out, "bob:", LEGIT), LEGIT.split("\n"))

    def test_ask_frames_and_escapes_the_reply(self):
        for text in list(HOSTILE.values()) + [MIMIC]:
            rc, out = run_cli(["ask", "bob", "q", "--from", "alice"], {"ok": True, "reply": text, "from": "bob"})
            self.assertEqual(rc, 0, out)
            self.assertEqual(raw_controls(out), [], out)
            self.check_framed(out, "reply from bob:", text)
        rc, out = run_cli(["ask", "bob", "q", "--from", "alice"], {"ok": True, "reply": LEGIT, "from": "bob"})
        self.assertEqual(self.check_framed(out, "reply from bob:", LEGIT), LEGIT.split("\n"))

    def test_consult_frames_and_escapes_the_reply(self):
        rc, out = run_cli(["consult", "q", "--cli", "claude"], {"ok": True, "reply": HOSTILE["escape sequences"]})
        self.assertEqual(raw_controls(out), [], out)
        self.assertTrue(all(line.startswith(FRAME) for line in out.rstrip("\n").split("\n")))

    def test_a_senders_name_is_shown_escaped(self):
        name = "bob\x1b]0;owned\x07\u202e"
        rc, out = run_cli(["wait", "alice", "--timeout", "1"],
                          {"ok": True, "messages": [{"from_name": name, "text": "hi"}]})
        self.assertEqual(raw_controls(out), [], out)
        self.assertTrue(out.startswith("bob\\x1b]0;owned\\x07"), out)
        rc, out = run_cli(["ask", "bob", "q", "--from", "alice"], {"ok": True, "reply": "hi", "from": name})
        self.assertEqual(raw_controls(out), [], out)
        self.assertTrue(out.startswith("reply from bob\\x1b]0;owned\\x07"), out)

    def test_json_output_is_unchanged(self):
        r = {"ok": True, "messages": [{"from_name": "bob", "text": HOSTILE["7-bit CSI"]}]}
        self.assertEqual(run_cli(["wait", "alice", "--timeout", "1", "--json"], r)[1], json.dumps(r) + "\n")
        r = {"ok": True, "reply": HOSTILE["7-bit CSI"], "from": "bob"}
        self.assertEqual(run_cli(["ask", "bob", "q", "--json"], r)[1], json.dumps(r) + "\n")


class DaemonErrors(unittest.TestCase):
    """A daemon's error line can carry another machine's words (a send or a
    reply relayed to a far daemon, a link, a spawned seat's text): every one
    reaches the terminal as one escaped line, and a legitimate one unchanged."""

    HOSTILE_ERR = "refused: \x1b[2J\x1b]0;owned\x07 \u009b31m \u202eevil\r\nFAKE: ok"
    LEGIT_ERR = "refused 'bob@beta': \u0645\u0631\u062d\u0628\u0627 \u4f60\u597d (no route to beta)"

    # Each cli_call site that writes a daemon's error, by the words that reach it.
    SITES = (
        ("status", ["status"]),
        ("agents", ["agents"]),
        ("wait", ["wait", "alice", "--timeout", "1"]),
        ("claim", ["claim", "alice"]),
        ("release", ["release", "alice"]),
        ("describe", ["describe", "alice", "--what", "x"]),
        ("send", ["send", "bob@beta", "hi"]),
        ("reply", ["reply", "tok", "hi"]),
        ("notify", ["notify", "why"]),
        ("spawn", ["spawn", "w1", "--", "bash"]),
        ("consult", ["consult", "q", "--cli", "claude"]),
        ("restart", ["restart", "w1"]),
        ("grant", ["grant", "fl", "alice"]),
        ("ungrant", ["ungrant", "fl", "alice"]),
        ("card", ["card"]),
        ("user", ["user"]),
        ("init", ["init", "--handle", "me"]),
        ("link", ["link", "beta", "--addr", "user@host"]),
        ("unlink", ["unlink", "beta"]),
    )

    def test_each_daemon_error_reaches_the_terminal_escaped(self):
        for site, argv in self.SITES:
            with self.subTest(site=site):
                rc, out = run_cli(argv, {"ok": False, "err": self.HOSTILE_ERR})
                self.assertEqual(rc, 1, out)
                self.assertEqual(raw_controls(out), [], out)
                self.assertIn("\\x1b[2J", out)
                self.assertIn(MARKER, out)
                self.assertEqual(out.count("\n"), 1, out)  # no line of its own

    def test_a_legitimate_daemon_error_is_unchanged(self):
        for site, argv in self.SITES:
            with self.subTest(site=site):
                rc, out = run_cli(argv, {"ok": False, "err": self.LEGIT_ERR})
                self.assertEqual(rc, 1, out)
                self.assertEqual(out, self.LEGIT_ERR + "\n")

    def test_an_error_ending_in_a_line_break_prints_one_line(self):
        for site, argv in self.SITES:
            with self.subTest(site=site):
                rc, out = run_cli(argv, {"ok": False, "err": "invalid device name\n"})
                self.assertEqual(out, "invalid device name\n")

    def test_an_asks_error_reaches_the_terminal_escaped(self):
        for err, want in ((self.HOSTILE_ERR, None), (self.LEGIT_ERR, self.LEGIT_ERR + "\n")):
            rc, out = run_cli(["ask", "bob", "q", "--from", "alice"], {"ok": False, "err": err})
            self.assertEqual(rc, 1, out)
            self.assertEqual(raw_controls(out), [], out)
            if want is None:
                self.assertEqual(out.count("\n"), 1, out)
            else:
                self.assertEqual(out, want)

    def test_an_adopted_panes_error_reaches_the_terminal_escaped(self):
        for err, want in ((self.HOSTILE_ERR, None), (self.LEGIT_ERR, self.LEGIT_ERR + "\n")):
            with mock.patch.object(com8.com8_seat, "adopt_pane",
                                   lambda *a, **k: {"ok": False, "err": err}):
                rc, out = run_cli(["adopt", "alice", "--pane", "%1"], {})
            self.assertEqual(rc, 1, out)
            self.assertEqual(raw_controls(out), [], out)
            if want is not None:
                self.assertEqual(out, want)

    def test_pairs_link_step_shows_the_daemons_error_escaped(self):
        def far_side(addr, cmd, timeout=25):
            if cmd == "true":
                return 0, ""
            if "current/vendor/bin/com8;" in cmd:
                return 0, "/far/share/communicate/current/vendor/bin/com8"
            if "status --json" in cmd:
                return 0, json.dumps({"self": {"device": "fardev", "version": com8.COM8_VERSION}})
            return 0, ""

        def near_daemon(req, timeout=10.0):
            if req.get("op") == "user":
                return {"ok": True, "device": "mydev", "user": {"handle": "me"}}
            if req.get("op") == "link":
                return {"ok": False, "err": self.HOSTILE_ERR}
            return {"ok": False, "err": "fixture"}
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as state, \
                mock.patch.object(com8, "_pair_ssh", far_side), \
                mock.patch.object(com8, "_call", near_daemon), \
                mock.patch.dict(os.environ, {"COMM_STATE": state}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = com8._cli_pair(["user@host", "--addr-me", "me@hub"])
        self.assertEqual(rc, 1, out.getvalue())
        self.assertIn("link here -> there    FAILED: refused: \\x1b[2J", out.getvalue())
        self.assertEqual(raw_controls(out.getvalue()), [], out.getvalue())


class SeatRead(unittest.TestCase):
    def test_read_always_escapes_and_raw_only_turns_off_redaction(self):
        # What a capture keeps (C1 U+0085/U+009B, bidi override, ZWSP), and a
        # far daemon's whole string (raw ESC included), escaped either way.
        screen = "prompt $ \u009b31m red \u0085 \u202eevil \u200b \x1b]0;owned\x07\nnext line"
        for argv in (["seat", "read", "%1"], ["seat", "read", "beta:%1", "--raw"]):
            rc, out = run_cli(argv, {"ok": True, "screen": screen})
            self.assertEqual(rc, 0, out)
            self.assertEqual(raw_controls(out), [], (argv, out))
            self.assertNotIn("\u200b", out)
        for argv in (["seat", "read", "%1"], ["seat", "read", "%1", "--raw"]):
            rc, out = run_cli(argv, {"ok": True, "screen": LEGIT})
            self.assertEqual(out, LEGIT + "\n", argv)
        r = {"ok": True, "screen": screen}
        self.assertEqual(run_cli(["seat", "read", "%1", "--json"], r)[1], json.dumps(r) + "\n")


class SeatList(unittest.TestCase):
    def test_pane_titles_are_shown_escaped(self):
        hostile = {"ok": True, "seats": [{"seat": "%1", "cmd": "ssh", "title": "far" + "\x1b]0;owned\x07\u009b2J"}]}
        rc, out = run_cli(["seat", "ls"], hostile)
        self.assertEqual(raw_controls(out), [], out)
        legit = {"ok": True, "seats": [{"seat": "%1", "cmd": "zsh", "title": "中文 \U0001F468\u200d\U0001F469 build"}]}
        rc, out = run_cli(["seat", "ls"], legit)
        self.assertIn("中文", out)
        self.assertEqual(run_cli(["seat", "ls", "--json"], hostile)[1], json.dumps(hostile) + "\n")


class Move(unittest.TestCase):
    """`com8 move` prints paths built from the far host's $HOME, its arrive
    counts and its seat's answer: the reviewer's hostile far-$HOME probe."""

    def move(self, far_home, counts, seat=None, allow_missing=True):
        home = os.path.expanduser("~")
        mailbox = T / "move-inbox.jsonl"
        mailbox.write_text('{"msg_id": "m1", "text": "one"}\n')
        transcript = None
        if seat is not None:  # --spawn resumes the transcript's session in a far seat
            transcript = T / "0123abcd-move.jsonl"
            transcript.write_text("")

        def fake_ssh(target, script, timeout=30):
            if "WSCHECK" in script:
                return 0, "WS:missing", ""
            if " com8 arrive " in script:
                return 0, json.dumps(counts), ""
            return 0, "H:%s\nC:/usr/bin/communicate\nS:%s/.st" % (far_home, far_home), ""

        def caller(req, timeout=60.0):
            op = req.get("op")
            if op == "premove":
                return {"ok": True, "live": False, "mailbox": str(mailbox), "lines": 1, "cursor": 0,
                        "workspace": {"path": os.path.join(home, "work", "repo")}}
            if op == "status":
                return {"ok": True, "links": {"dev": {"addr": "u@dev"}}}
            if op == "seat":
                return seat
            return {"ok": True}

        class Copied:
            returncode = 0
        out = io.StringIO()
        with mock.patch.object(com8, "_ssh_run", fake_ssh), \
                mock.patch.object(com8, "_call", caller), \
                mock.patch.object(com8, "_find_transcript",
                                  lambda name: str(transcript) if transcript else None), \
                mock.patch.object(com8.subprocess, "run", lambda *a, **k: Copied()), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = com8._cli_move(["agent1", "dev", "--addr", "u@dev"]
                                + (["--allow-missing-workspace"] if allow_missing else [])
                                + (["--spawn"] if seat is not None else []))
        return rc, out.getvalue()

    def test_a_hostile_far_home_and_counts_are_shown_escaped(self):
        rc, out = self.move("/home/u\x1b]0;owned\x07\x1b[2J\u009b31m",
                            {"merged_delivered": "1\x1b[31m", "merged_undelivered": "\u202e2"})
        self.assertEqual(rc, 0, out)
        self.assertIn("MISSING on dev", out)
        self.assertEqual(raw_controls(out), [], out)

    def test_a_legitimate_far_home_is_unchanged(self):
        rc, out = self.move("/home/u", {"merged_delivered": 1, "merged_undelivered": 0})
        self.assertEqual(rc, 0, out)
        self.assertIn("MISSING on dev (/home/u/work/repo)", out)
        self.assertIn("+1 delivered, +0 undelivered", out)
        self.assertNotIn(MARKER, out)

    def test_a_hostile_far_home_in_the_refusal_is_shown_escaped(self):
        rc, out = self.move("/home/u\x1b]0;owned\x07\x1b[2J\u009b31m", {}, allow_missing=False)
        self.assertEqual(rc, 1, out)
        self.assertIn("has no workspace at /home/u\\x1b", out)
        self.assertEqual(raw_controls(out), [], out)
        rc, out = self.move("/home/u", {}, allow_missing=False)
        self.assertIn("has no workspace at /home/u/work/repo", out)
        self.assertNotIn(MARKER, out)

    def test_the_far_seats_answer_is_shown_escaped(self):
        for seat in ({"ok": True, "seat": "beta:%1\x1b]0;owned\x07\u202e"},
                     {"ok": False, "err": "no tmux\x1b[2J\u009b31m\nFAKE: ok"}):
            rc, out = self.move("/home/u", {"merged_delivered": 1, "merged_undelivered": 0}, seat=seat)
            self.assertEqual(rc, 0, out)
            self.assertIn("  seat      : ", out)
            self.assertEqual(raw_controls(out), [], out)
            self.assertFalse(any(line.startswith("FAKE:") for line in out.split("\n")), out)
        rc, out = self.move("/home/u", {"merged_delivered": 1, "merged_undelivered": 0},
                            seat={"ok": True, "seat": "beta:%3"})
        self.assertIn("  seat      : resumed in beta:%3\n", out)
        self.assertNotIn(MARKER, out)


class Pair(unittest.TestCase):
    """pair's step 2 names the version a far installed release reports."""

    def pair(self, version):
        started = []

        def far_side(addr, cmd, timeout=25):
            if cmd == "true":
                return 0, ""
            if "current/vendor/bin/com8;" in cmd:
                return 0, "/far/share/communicate/current/vendor/bin/com8"
            if "status --json" in cmd:
                if not started:
                    return 1, ""   # the installed release's daemon is stopped
                return 0, json.dumps({"self": {"device": "fardev", "version": version}})
            if cmd.endswith(" start"):
                started.append(cmd)
                return 0, ""
            if "own=0; foreign=0;" in cmd:
                return 0, "absent\n"
            return 0, ""

        def near_daemon(req, timeout=10.0):
            if req.get("op") == "user":
                return {"ok": True, "device": "mydev", "user": {"handle": "me"}}
            return {"ok": False, "err": "fixture"}
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as state, \
                mock.patch.object(com8, "_pair_ssh", far_side), \
                mock.patch.object(com8, "_call", near_daemon), \
                mock.patch.object(com8.time, "sleep", lambda s: None), \
                mock.patch.dict(os.environ, {"COMM_STATE": state}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            com8._cli_pair(["user@host", "--addr-me", "me@hub"])
        return out.getvalue()

    def test_a_far_installed_releases_version_is_shown_escaped(self):
        out = self.pair("0.7.0\x1b]0;owned\x07\u009b31m‮")
        self.assertIn("started via its own CLI, v0.7.0\\x1b", out)
        self.assertEqual(raw_controls(out), [], out)

    def test_a_plain_far_version_is_unchanged(self):
        out = self.pair(com8.COM8_VERSION)
        self.assertIn("started via its own CLI, v%s\n" % com8.COM8_VERSION, out)
        self.assertNotIn(MARKER, out)


class Adopt(unittest.TestCase):
    def facts(self, shell):
        return dict(os="Linux", is_termux=True, com8_self="", com8_self_value="",
                    com8_self_files=[".zshrc"], home="/home/u", login_shell=shell,
                    xdg="", ssh_ip="1.2.3.4", cc_collision=False, own_key=True,
                    fabric_key=True, hub_key_there=True, py3=True, tmux_bin="/usr/bin/tmux",
                    claude_bin="/usr/bin/claude", shim=True, kernel_hash="x", reverse_ok=True)

    def checklist(self, shell):
        acts, checklist = com8_adopt.plan(self.facts(shell), {"kernel_hash": "x", "my_addr": "a@m",
                                                              "reverse_candidates": []})
        return "\n".join(checklist)

    def test_the_far_profile_file_names_are_shown_escaped(self):
        facts = self.facts("/bin/bash")
        facts["com8_self_files"] = [".zshrc\x1b]0;owned\x07", ".profile\u202e"]
        acts, checklist = com8_adopt.plan(facts, {"kernel_hash": "x", "my_addr": "a@m",
                                                  "reverse_candidates": []})
        text = "\n".join(checklist)
        self.assertIn("COM8_SELF is exported in", text)
        self.assertEqual(raw_controls(text), [], text)
        self.assertIn("COM8_SELF is exported in .zshrc, but", self.checklist("/bin/bash"))

    def test_the_far_login_shell_is_shown_escaped(self):
        text = self.checklist("/bin/\x1b]0;owned\x07zsh\u009b31m")
        self.assertIn("login shell (", text)
        self.assertEqual(raw_controls(text), [], text)
        self.assertIn("this device's login shell (bash)", self.checklist("/bin/bash"))

    def test_the_spawn_round_trip_reply_is_shown_escaped(self):
        for reply, raw in ((HOSTILE["escape sequences"] + "\nFAKE: ok", False), ("w-adopted", True)):
            said = []
            with mock.patch.object(com8_adopt.time, "sleep", lambda s: None):
                com8_adopt.spawn("u@h", "w", self.facts("/bin/bash"), "far",
                                 ssh=lambda addr, cmd, timeout=60: (0, "REG 42"),
                                 say=said.append, ask=lambda target, text: (True, reply))
            line = [s for s in said if "round trip" in s][0]
            self.assertEqual(raw_controls(line), [], line)
            self.assertNotIn("\n", line)
            if raw:
                self.assertIn("verified (w-adopted)", line)


class Bus(unittest.TestCase):
    def stderr_of(self, fn):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                fn()
            except Exception:
                pass
        return err.getvalue()

    def test_a_hubs_error_reaches_the_terminal_escaped(self):
        for text, raw in ((HOSTILE["escape sequences"] + "\nFAKE: sent", False),
                          ("hub rejected request (HTTP 403)", True)):
            with mock.patch.object(bus, "run", side_effect=bus.BusError(text)), \
                    mock.patch.object(sys, "argv", ["bus.py", "status"]):
                err = self.stderr_of(bus.main)
            self.assertEqual(raw_controls(err.rstrip("\n")), [], err)
            self.assertEqual(err.count("\n"), 1, err)
            if raw:
                self.assertEqual(err, "communicate bus: hub rejected request (HTTP 403)\n")

    def test_worker_log_lines_with_hub_text_are_escaped(self):
        with mock.patch.object(bus, "measured_status", side_effect=ValueError("\x1b[2Jbad \u009b status")):
            err = self.stderr_of(lambda: bus.current_status({"id": "a_1\x1b[31m"}))
        self.assertIn("status cannot be measured", err)
        self.assertEqual(raw_controls(err.rstrip("\n")), [], err)
        with mock.patch.object(bus, "worker", side_effect=RuntimeError("\x1b]0;owned\x07 hub gone")):
            err = self.stderr_of(bus.worker_main)
        self.assertIn("stopped by RuntimeError", err)
        self.assertEqual(raw_controls(err.replace("\n", "")), [], err)

    def test_a_listings_worker_note_is_escaped(self):
        for text, plain in ((HOSTILE["escape sequences"] + " ‮hub", False), ("hub said no", True)):
            with mock.patch.object(bus, "run_command", lambda args: {"ok": True}), \
                    mock.patch.object(bus, "revive_worker", side_effect=RuntimeError(text)):
                err = self.stderr_of(lambda: bus.run(bus.parser().parse_args(["list"])))
            self.assertIn("the outbound worker is not running and could not be started: ", err)
            self.assertEqual(raw_controls(err.rstrip("\n")), [], err)
            if plain:
                self.assertTrue(err.endswith("could not be started: hub said no\n"), err)

    def test_a_sends_maintenance_failure_is_escaped(self):
        record = {"id": "a_" + "1" * 32, "kind": "native"}
        for text, plain in ((HOSTILE["7-bit CSI"] + " \u009b2J", False), ("hub said no", True)):
            out = io.StringIO()
            with mock.patch.object(bus, "connection", lambda hub=None: {"url": "https://hub.example"}), \
                    mock.patch.object(bus, "local_agent", lambda conn, selector: record), \
                    mock.patch.object(bus, "active_adapter", lambda r: True), \
                    mock.patch.object(bus, "service_epoch", lambda r: None), \
                    mock.patch.object(bus, "request", lambda conn, op, **payload: {"ok": True}), \
                    mock.patch.object(bus, "retain_reply_adapter", side_effect=bus.BusError(text)), \
                    contextlib.redirect_stdout(out):
                err = self.stderr_of(lambda: bus.run_command(bus.parser().parse_args(["send", "bob", "hi"])))
            self.assertIn("message accepted; local worker maintenance failed: ", err)
            self.assertEqual(raw_controls(err.rstrip("\n")), [], err)
            if plain:
                self.assertTrue(err.endswith("maintenance failed: hub said no\n"), err)


class AdoptProbe(unittest.TestCase):
    def test_a_failed_probes_far_output_is_shown_escaped(self):
        def no_run(*args, **kwargs):
            raise OSError("no subprocess in this test")
        for text, plain in ((HOSTILE["escape sequences"] + "\nFAKE: ok", False),
                            ("ssh: connect to host h port 22: Connection refused", True)):
            out = io.StringIO()
            with mock.patch.object(com8_adopt, "_run_ssh", lambda addr, cmd, timeout=60: (255, text)), \
                    mock.patch.object(com8.subprocess, "run", no_run), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                rc = com8._cli_adopt(["u@h"])
            self.assertEqual(rc, 1, out.getvalue())
            self.assertIn("  probe                    FAILED (", out.getvalue())
            self.assertEqual(raw_controls(out.getvalue()), [], out.getvalue())
            self.assertFalse(any(line.startswith("FAKE:") for line in out.getvalue().split("\n")))
            if plain:
                self.assertIn("FAILED (%s)" % text, out.getvalue())


class LinkLog(unittest.TestCase):
    def test_a_failed_envelopes_text_reaches_the_daemon_log_escaped(self):
        import socket
        daemon = object.__new__(com8.Com8)
        daemon.log_f = io.StringIO()

        def refuse(device, env):
            raise RuntimeError("bad \x1b]0;owned\x07\x1b[2J envelope\n12:00:00 FAKE log line")
        daemon._recv_envelope = refuse
        near, far = socket.socketpair()
        try:
            near.sendall(b'{"v": 1, "kind": "m"}\n')
            daemon._link_conn("beta", far)
        finally:
            near.close()
        log = daemon.log_f.getvalue()
        self.assertIn("recv envelope failed: beta bad \\x1b]0;owned", log)
        self.assertEqual(raw_controls(log.rstrip("\n")), [], log)
        self.assertEqual(log.count("\n"), 1, log)


FAKE_SSH = r"""#!/usr/bin/env bash
# The far device: answers each remote command with canned text from $FAR.
cmd="${@: -1}"
[ -s "$FAR/stderr.txt" ] && cat "$FAR/stderr.txt" >&2
case "$cmd" in
  true) exit 0;;
  *"codex --version"*) cat "$FAR/version.txt";;
  *"codex exec"*) cat >/dev/null; cat "$FAR/codexout.jsonl";;
  *'"queue"'*) cat >/dev/null; cat "$FAR/queueout.txt"; exit "${FAR_QUEUE_RC:-0}";;
  *".claude/sessions/*.json; do"*) cat "$FAR/sidecars.jsonl";;
  *".claude/sessions/*.json 2>/dev/null | wc"*) cat "$FAR/count.txt";;
  *) exit 0;;
esac
"""

ESCS = "\x1b]0;owned\x07\x1b[2J\u009b31m‮"
LEGIT_LINE = "مرحبا שלום 中文　テスト \U0001F468‍\U0001F469‍\U0001F467 ❤️ tab\there"


class BashFrontEnds(unittest.TestCase):
    """The bash front ends (lib/*.sh) show far text only through
    comm_show_far, the filter mode of com8_text: one rule, one implementation."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="c8sh-", dir="/tmp"))
        for d in ("bin", "far", "home", "state", "claude/sessions", "codex", "data", "run/cc-socks"):
            (cls.root / d).mkdir(parents=True)
        (cls.root / "run").chmod(0o700)
        (cls.root / "run" / "cc-socks").chmod(0o700)
        (cls.root / "bin" / "ssh").write_text(FAKE_SSH)
        (cls.root / "bin" / "tailscale").write_text("#!/bin/sh\nexit 1\n")
        (cls.root / "bin" / "codex").write_text("#!/bin/sh\necho 'fixture: no codex here' >&2\nexit 97\n")
        for f in ("ssh", "tailscale", "codex"):
            (cls.root / "bin" / f).chmod(0o755)
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_CODE_MESSAGING_SOCKET", "TMUX", "TMUX_PANE")}
        env.update({"HOME": str(cls.root / "home"), "COMM_STATE": str(cls.root / "state"),
                    "CLAUDE_CONFIG_DIR": str(cls.root / "claude"), "CODEX_HOME": str(cls.root / "codex"),
                    "COMMUNICATE_DATA": str(cls.root / "data"), "XDG_RUNTIME_DIR": str(cls.root / "run"),
                    "COM8_SESSIONS_DIR": str(cls.root / "claude" / "sessions"),
                    "COM8_SOCK_DIR": str(cls.root / "run" / "cc-socks"),
                    "FAR": str(cls.root / "far"), "COMM_ASK_GRACE": "0",
                    "PATH": str(cls.root / "bin") + os.pathsep + os.environ.get("PATH", "")})
        cls.env = env

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(str(cls.root), ignore_errors=True)

    def far(self, **files):
        for name in ("stderr.txt", "version.txt", "codexout.jsonl", "queueout.txt", "sidecars.jsonl", "count.txt"):
            (self.root / "far" / name).write_text(files.get(name.split(".")[0], ""))

    def run_cli(self, *args, cli=None, env=None):
        r = subprocess.run([str(cli or ROOT / "bin" / "communicate")] + list(args), env=env or self.env,
                           capture_output=True, timeout=60)
        return r.returncode, r.stdout.decode("utf-8", "replace") + r.stderr.decode("utf-8", "replace")

    def sidecar(self, name, cwd="/far/work"):
        return json.dumps({"pid": 4242, "name": name, "status": "idle", "cwd": cwd,
                           "startedAt": 1, "kind": "interactive"}) + "\n"

    def assertShown(self, out, legit=None):
        self.assertEqual(raw_controls(out), [], out)
        if legit is None:
            self.assertIn(MARKER, out)
        else:
            self.assertIn(legit, out)

    def test_ls_shows_far_sidecars_and_stderr_escaped(self):
        self.far(sidecars=self.sidecar("evil" + ESCS, "/x" + ESCS), stderr="banner " + ESCS + "\n",
                 version="codex-cli " + ESCS + "\n")
        self.assertShown(self.run_cli("ls", "fardev")[1])
        self.far(sidecars=self.sidecar(LEGIT_LINE), version="codex-cli 0.200.0\n")
        rc, out = self.run_cli("ls", "fardev")
        self.assertShown(out, legit=LEGIT_LINE[:22])
        self.assertIn("codex on fardev: codex-cli 0.200.0", out)

    def test_link_shows_far_codex_version_and_count_escaped(self):
        self.far(version="codex-cli " + ESCS + "\n", count="7" + ESCS + "\n")
        self.assertShown(self.run_cli("link", "fardev")[1])
        self.far(version="codex-cli 0.200.0\n", count="3\n")
        rc, out = self.run_cli("link", "fardev")
        self.assertShown(out, legit="codex: codex-cli 0.200.0")
        self.assertIn("claude: 3 session sidecar(s) present", out)

    def test_codex_probe_and_queue_show_far_output_escaped(self):
        self.far(version="codex-cli " + ESCS + "\n", queueout="Queued " + ESCS + "\n")
        self.assertShown(self.run_cli("codex", "probe", "fardev")[1])
        rc, out = self.run_cli("codex", "queue", "fardev", "session-1", "--", "hi")
        self.assertEqual(rc, 0, out)
        self.assertShown(out)
        env = dict(self.env, FAR_QUEUE_RC="37")
        self.far(version="codex-cli 0.200.0\n", queueout="Queued fake message for session-1\n")
        rc, out = self.run_cli("codex", "queue", "fardev", "session-1", "--", "hi", env=env)
        self.assertEqual(rc, 37, out)  # the queue's own exit status survives the filter
        self.assertShown(out, legit="Queued fake message for session-1")

    def test_codex_ask_shows_the_far_reply_escaped(self):
        def codex_out(text):
            return (json.dumps({"type": "thread.started", "thread_id": "T1"}) + "\n" +
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}) + "\n")
        self.far(version="codex-cli 0.200.0\n", codexout=codex_out("reply " + ESCS + "\nFAKE: line"))
        rc, out = self.run_cli("codex", "ask", "fardev", "--new", "--", "hi")
        self.assertShown(out)
        self.far(version="codex-cli 0.200.0\n", codexout=codex_out(LEGIT))
        rc, out = self.run_cli("codex", "ask", "fardev", "--new", "--", "hi")
        self.assertIn(LEGIT, out)
        self.assertNotIn(MARKER, out)

    def test_agents_and_status_show_far_names_escaped(self):
        sess = self.root / "claude" / "sessions" / "3999001.json"
        sess.write_text(json.dumps({"pid": os.getpid(), "name": "far" + ESCS, "kind": "interactive",
                                    "messagingSocketPath": "/nowhere.sock", "startedAt": 1}))
        bridge = self.root / "state" / "bridges" / "fardev"
        bridge.mkdir(parents=True)
        (bridge / "meta").write_text("device=fardev\nremote_name=title" + ESCS + "\n")
        try:
            self.assertShown(self.run_cli("agents")[1])
            self.assertShown(self.run_cli("status")[1])
        finally:
            sess.unlink()
            (bridge / "meta").unlink()
            bridge.rmdir()

    def test_ask_shows_the_reply_escaped(self):
        for reply, legit in (("ANSWER " + ESCS + "\nFAKE: line", None), (LEGIT_LINE, LEGIT_LINE)):
            sock = self.root / "run" / "cc-socks" / "peer.sock"
            sess = self.root / "claude" / "sessions" / "3999002.json"
            sess.write_text(json.dumps({"pid": os.getpid(), "name": "answerer", "kind": "interactive",
                                        "messagingSocketPath": str(sock), "startedAt": 1}))
            peer = subprocess.Popen([sys.executable, str(ROOT / "lib" / "cc_peer.py"), "respond",
                                     "--socket", str(sock), "--reply", reply, "--name", "answerer",
                                     "--timeout", "20"], env=self.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                for _ in range(50):
                    if sock.exists():
                        break
                    time.sleep(0.1)
                rc, out = self.run_cli("ask", "answerer", "--timeout", "15", "--", "q")
                self.assertShown(out, legit=legit)
            finally:
                peer.terminate()
                peer.wait(timeout=10)
                sess.unlink()

    def test_bridge_shows_the_far_sessions_fields_escaped(self):
        # This session's socket and sidecar (a bridge starts from inside one),
        # plus a local session with the far pid, so every case stops at the
        # pid check, before a tunnel or a supervisor would start.
        mysock = self.root / "run" / "cc-socks" / "3999003.sock"
        mine = self.root / "claude" / "sessions" / "3999003.json"
        mine.write_text(json.dumps({"pid": 3999003, "name": "me", "kind": "interactive",
                                    "messagingSocketPath": str(mysock), "startedAt": 1},
                                   separators=(",", ":")))
        local_dir = self.root / "home" / ".claude" / "sessions"
        local_dir.mkdir(parents=True, exist_ok=True)
        clash = local_dir / "4343.json"
        clash.write_text(json.dumps({"pid": 4343, "name": "here", "kind": "interactive",
                                     "messagingSocketPath": "/here/cc-socks/4343.sock"}))
        env = dict(self.env, CLAUDE_CODE_MESSAGING_SOCKET=str(mysock))

        def far_session(name, path):
            return json.dumps({"pid": 4343, "name": name, "kind": "interactive",
                               "messagingSocketPath": path, "startedAt": 1}) + "\n"
        try:
            # An unsafe far socket path: refused, the path shown escaped (:140).
            self.far(sidecars=far_session("bob", "/evil" + ESCS + ".sock"))
            rc, out = self.run_cli("claude", "bridge", "fardev", env=env)
            self.assertEqual(rc, 1, out)
            self.assertIn("remote socket path looks unsafe", out)
            self.assertShown(out)
            # A far name and socket dir with escapes: the target line (:141),
            # the socket-dir warning (:152) and the pid refusal (:153), escaped.
            self.far(sidecars=far_session("bob" + ESCS, "/far" + ESCS + "/cc-socks/4343.sock"))
            rc, out = self.run_cli("claude", "bridge", "fardev", env=env)
            self.assertEqual(rc, 1, out)
            self.assertIn("target: bob", out)
            self.assertIn("socket dirs differ", out)
            self.assertIn("local pid 4343 collides", out)
            self.assertShown(out)
            # Legitimate far fields: unchanged.
            self.far(sidecars=far_session(LEGIT_LINE, "/far/run/cc-socks/4343.sock"))
            rc, out = self.run_cli("claude", "bridge", "fardev", env=env)
            self.assertEqual(rc, 1, out)
            self.assertIn("target: %s (pid 4343) @ /far/run/cc-socks/4343.sock" % LEGIT_LINE, out)
            self.assertIn("theirs=/far/run/cc-socks)", out)
            self.assertNotIn(MARKER, out)
        finally:
            mine.unlink()
            clash.unlink()

    def test_the_bridge_tunnels_stderr_is_shown_escaped(self):
        # The supervisor's tunnel (:218), run once: a stop file is already
        # there, so it ends when the (fake) tunnel does.
        sd = self.root / "state" / "bridges" / "fardev"
        sd.mkdir(parents=True)
        mine = self.root / "my-sidecar.json"
        mine.write_text("{}")
        planted = self.root / "planted.json"
        (sd / "meta").write_text("".join("%s=%s\n" % kv for kv in (
            ("device", "fardev"), ("remote_pid", "4343"), ("remote_name", "bob"),
            ("rpath", "/far/run/cc-socks/4343.sock"), ("mpath", "/here/cc-socks/1.sock"),
            ("lfwd", str(self.root / "run" / "cc-socks" / "4343.sock")),
            ("rfwd", "/far/run/cc-socks/1.sock"), ("my_sidecar", str(mine)),
            ("local_planted", str(planted)))))
        (sd / "stop").write_text("")
        try:
            for stderr, legit in (("tunnel: " + ESCS + "\n", None),
                                  ("tunnel: " + LEGIT_LINE + "\n", "tunnel: " + LEGIT_LINE)):
                self.far(stderr=stderr)
                rc, out = self.run_cli("__supervise-claude", "fardev")
                self.assertEqual(rc, 0, out)
                self.assertIn("tunnel: ", out)
                self.assertShown(out, legit=legit)
        finally:
            for f in (sd / "meta", sd / "stop", sd / "tunnel.pid", mine, planted):
                if f.exists():
                    f.unlink()
            sd.rmdir()
            self.far()

    def test_the_filter_fails_closed(self):
        # A copy of the front end whose filter cannot run: no far text raw.
        import shutil
        copy = self.root / "nofilter"
        shutil.copytree(str(ROOT / "bin"), str(copy / "bin"), symlinks=True)
        shutil.copytree(str(ROOT / "lib"), str(copy / "lib"), symlinks=True)
        if (copy / "lib" / "com8_text.py").exists():
            (copy / "lib" / "com8_text.py").unlink()
        self.far(sidecars=self.sidecar("evil" + ESCS), version="codex-cli " + ESCS + "\n",
                 stderr="banner " + ESCS + "\n")
        rc, out = self.run_cli("ls", "fardev", cli=copy / "bin" / "communicate")
        self.assertEqual(raw_controls(out), [], out)
        self.assertNotIn("evil", out)
        self.assertIn("was not shown: its filter", out)


def tearDownModule():
    import shutil
    shutil.rmtree(str(T), ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
