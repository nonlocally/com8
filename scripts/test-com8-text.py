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

    def test_json_output_is_unchanged(self):
        r = {"ok": True, "messages": [{"from_name": "bob", "text": HOSTILE["7-bit CSI"]}]}
        self.assertEqual(run_cli(["wait", "alice", "--timeout", "1", "--json"], r)[1], json.dumps(r) + "\n")
        r = {"ok": True, "reply": HOSTILE["7-bit CSI"], "from": "bob"}
        self.assertEqual(run_cli(["ask", "bob", "q", "--json"], r)[1], json.dumps(r) + "\n")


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


def tearDownModule():
    import shutil
    shutil.rmtree(str(T), ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
