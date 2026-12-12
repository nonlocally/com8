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
         "marks: abc\u200edef\u200fghi and ALM \u061c\u0661\u0662\u0663\n"
         "flags: \U0001F1EF\U0001F1F5 \U0001F1FA\U0001F1E6 skin tones: \U0001F44B\U0001F3FD \U0001F44D\U0001F3FF\n"
         "combining marks: e\u0301 n\u0303 a\u0308 \u0915\u094d\u0937 \u05e9\u05c1\n"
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

    def test_ask_labels_an_uncorrelated_answer(self):
        rc, out = run_cli(["ask", "bob", "q"],
                          {"ok": True, "reply": "update", "from": "bob", "correlated": False})
        self.assertEqual(rc, 0)
        self.check_framed(out, "uncorrelated reply from bob:", "update")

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

    # Its line break is followed by a line COM8 prints itself (send's answer).
    HOSTILE_ERR = "refused: \x1b[2J\x1b]0;owned\x07 \u009b31m \u202eevil\r\nrouted: bob@beta"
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
        ("ask", ["ask", "bob", "q", "--from", "alice"]),
        ("seat spawn", ["seat", "spawn", "--device", "beta", "--", "bash"]),
        ("seat send", ["seat", "send", "beta:%1", "hi"]),
        ("seat read", ["seat", "read", "beta:%1"]),
        ("seat state", ["seat", "state", "beta:%1"]),
        ("seat respond", ["seat", "respond", "beta:%1"]),
        ("seat bind", ["seat", "bind", "beta:%1", "alice"]),
        ("seat kill", ["seat", "kill", "beta:%1"]),
        ("link --check", ["link", "beta", "--check"]),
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
                self.assertFalse(any(line.startswith("routed:") for line in out.split("\n")), out)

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

    def pair_with_link_error(self, err):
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
                return {"ok": False, "err": err}
            return {"ok": False, "err": "fixture"}
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as state, \
                mock.patch.object(com8, "_pair_ssh", far_side), \
                mock.patch.object(com8, "_call", near_daemon), \
                mock.patch.dict(os.environ, {"COMM_STATE": state}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = com8._cli_pair(["user@host", "--addr-me", "me@hub"])
        self.assertEqual(rc, 1, out.getvalue())
        return out.getvalue()

    def test_pairs_link_step_shows_the_daemons_error_escaped(self):
        out = self.pair_with_link_error(self.HOSTILE_ERR)
        self.assertIn("link here -> there    FAILED: refused: \\x1b[2J", out)
        self.assertEqual(raw_controls(out), [], out)
        self.assertFalse(any(line.startswith("routed:") for line in out.split("\n")), out)

    def test_pairs_link_step_drops_an_errors_trailing_line_break(self):
        out = self.pair_with_link_error("invalid device name\n")
        self.assertIn("link here -> there    FAILED: invalid device name\n", out)
        self.assertNotIn(MARKER, out)

    def pair_round_trips(self, err):
        """pair through step 7, with both round-trip checks answering `err`."""
        def far_side(addr, cmd, timeout=25):
            if cmd == "true":
                return 0, ""
            if "current/vendor/bin/com8;" in cmd:
                return 0, "/far/share/communicate/current/vendor/bin/com8"
            if "status --json" in cmd:
                return 0, json.dumps({"self": {"device": "fardev", "version": com8.COM8_VERSION}})
            if " --check --json" in cmd:
                return 0, json.dumps({"ok": False, "err": err})
            return 0, ""

        def near_daemon(req, timeout=10.0):
            op = req.get("op")
            if op == "user":
                return {"ok": True, "device": "mydev", "user": {"handle": "me"}}
            if op == "link":
                return {"ok": True}
            if op == "link-check":
                return {"ok": False, "transport": "up", "err": err}
            return {"ok": False, "err": "fixture"}
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as state, \
                mock.patch.object(com8, "_pair_ssh", far_side), \
                mock.patch.object(com8, "_call", near_daemon), \
                mock.patch.dict(os.environ, {"COMM_STATE": state}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            com8._cli_pair(["user@host", "--addr-me", "me@hub"])
        return out.getvalue()

    def test_pairs_round_trip_errors_are_shown_on_one_line(self):
        out = self.pair_round_trips(self.HOSTILE_ERR)
        self.assertIn("here->there FAILED (refused: \\x1b[2J", out)
        self.assertIn("there->here FAILED (refused: \\x1b[2J", out)
        self.assertEqual(raw_controls(out), [], out)
        self.assertFalse(any(line.startswith("routed:") for line in out.split("\n")), out)
        out = self.pair_round_trips("far broke\n")
        self.assertIn("here->there FAILED (far broke)    there->here FAILED (far broke)\n", out)
        self.assertNotIn(MARKER, out)

    def test_a_refused_pull_shows_the_daemons_error_on_one_line(self):
        # `wait --unread` talks to the daemon's socket itself: a stand-in
        # daemon answers the one request with a refusal.
        import socket
        import threading
        sock_path = os.path.join(com8.state_root(), "com8.sock")
        os.makedirs(os.path.dirname(sock_path), exist_ok=True)
        for err, want in ((self.HOSTILE_ERR, None), ("not claimed here\n", "not claimed here\n"),
                          (self.LEGIT_ERR, self.LEGIT_ERR + "\n")):
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            if os.path.exists(sock_path):
                os.unlink(sock_path)
            server.bind(sock_path)
            server.listen(1)

            def answer(server=server, err=err):
                conn, _ = server.accept()
                with conn:
                    conn.recv(65536)
                    conn.sendall((json.dumps({"ok": False, "err": err}) + "\n").encode("utf-8"))
            worker = threading.Thread(target=answer)
            worker.start()
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    rc = com8.cli_call(["wait", "alice", "--unread", "--timeout", "1"])
            finally:
                worker.join(timeout=10)
                server.close()
                os.unlink(sock_path)
            self.assertEqual(rc, 1, out.getvalue())
            self.assertEqual(raw_controls(out.getvalue()), [], out.getvalue())
            if want is None:
                self.assertEqual(out.getvalue().count("\n"), 1, out.getvalue())
                self.assertIn(MARKER, out.getvalue())
            else:
                self.assertEqual(out.getvalue(), want)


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

    def test_the_far_seats_error_drops_its_trailing_line_break(self):
        rc, out = self.move("/home/u", {"merged_delivered": 1, "merged_undelivered": 0},
                            seat={"ok": False, "err": "no tmux here\n"})
        self.assertEqual(rc, 0, out)
        self.assertIn("  seat      : not spawned (no tmux here) \u2014 resume there", out)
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
if [ -n "${FAR_TUNNEL_BIND:-}" ]; then
  # A tunnel (-N -L <forward>:<far>): bind the forward socket, as ssh does, and stay up.
  prev=""; fwd=""; tunnel=0
  for a in "$@"; do
    [ "$a" = "-N" ] && tunnel=1
    [ "$prev" = "-L" ] && fwd="${a%%:*}"
    prev="$a"
  done
  if [ "$tunnel" = 1 ] && [ -n "$fwd" ]; then
    exec python3 -I -B -c 'import socket, sys, time
s = socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.listen(1); time.sleep(120)' "$fwd"
  fi
fi
case "$cmd" in
  true) exit 0;;
  *"codex --version"*) cat "$FAR/version.txt";;
  *"codex exec"*) cat >/dev/null; cat "$FAR/codexout.jsonl";;
  *'"queue"'*) cat >/dev/null; cat "$FAR/queueout.txt"; exit "${FAR_QUEUE_RC:-0}";;
  *".claude/sessions/*.json; do"*) cat "$FAR/sidecars.jsonl";;
  *".claude/sessions/*.json 2>/dev/null | wc"*) cat "$FAR/count.txt";;
  "cat > "*) cat >/dev/null;;
  *) exit 0;;
esac
"""
FAKE_TAILSCALE = r"""#!/bin/sh
# The tailnet's status, from $FAR/tailscale.txt (no file: not running).
[ -s "$FAR/tailscale.txt" ] || exit 1
cat "$FAR/tailscale.txt"
"""

ESCS = "\x1b]0;owned\x07\x1b[2J\u009b31m‮"
# For whole-output far text (the body rule): tabs, U+3000 and an emoji ZWJ sequence.
LEGIT_LINE = "مرحبا שלום 中文　テスト \U0001F468‍\U0001F469‍\U0001F467 ❤️ tab\there"
# For a far value inside a COM8 line (the one-line rule): printable text only.
LEGIT_ONE = "مرحبا שלום 中文 テスト ❤️ e\u0301 \U0001F1EF\U0001F1F5 \U0001F44B\U0001F3FD"
# A line COM8 itself prints, after a line break in a far value.
FORGED = "  ok forged by the far side"


def forged_lines(out):
    """Lines that start as a line COM8 prints, but were written far away (even
    cut short by a column's width)."""
    return [line for line in out.split("\n")
            if line.lstrip().startswith("ok forged") or line.startswith("fardev" + FORGED)]


class FilterModes(unittest.TestCase):
    """com8_text.py's three filter modes, as comm_show_far runs them."""

    def run_mode(self, mode, data):
        r = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "lib" / "com8_text.py"), mode],
                           input=data, capture_output=True, timeout=30)
        return r.returncode, r.stdout.decode("utf-8")

    def test_line_mode_shows_the_whole_input_as_one_line(self):
        rc, out = self.run_mode("--line", ("bob\n" + FORGED + "\x1b[2J\n").encode("utf-8"))
        self.assertEqual(rc, 0)
        self.assertEqual(out, "bob\\x0a" + FORGED + "\\x1b[2J " + MARKER + "\n")
        rc, out = self.run_mode("--line", (LEGIT_ONE + "\n").encode("utf-8"))
        self.assertEqual(out, LEGIT_ONE + "\n")

    def test_framed_mode_puts_every_line_behind_the_frame(self):
        rc, out = self.run_mode("--framed", ("warning\n" + FORGED + "\x1b[2J").encode("utf-8"))
        self.assertEqual(rc, 0)
        self.assertEqual(out, FRAME + "warning\n" + FRAME + FORGED + "\\x1b[2J\n" + FRAME + MARKER + "\n")
        self.assertEqual(self.run_mode("--framed", b"")[1], "")
        rc, out = self.run_mode("--framed", (LEGIT_LINE + "\n").encode("utf-8"))
        self.assertEqual(out, FRAME + LEGIT_LINE + "\n")

    def test_a_byte_that_is_not_utf8_shows_as_its_byte(self):
        for mode in ("--filter", "--framed", "--line"):
            rc, out = self.run_mode(mode, b"caf\xe9 \x9b end\n")
            self.assertIn("caf\\xe9 \\x9b end", out, mode)
            self.assertIn(MARKER, out, mode)
            self.assertNotIn("\\udc", out, mode)

    def test_an_unknown_mode_is_refused(self):
        self.assertEqual(self.run_mode("--bogus", b"x")[0], 2)


class BashFrontEnds(unittest.TestCase):
    """The bash front ends (bin/communicate, lib/*.sh) show far text only
    through com8_text: comm_show_far's modes, or its shown in a listing."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="c8sh-", dir="/tmp"))
        for d in ("bin", "far", "home", "state", "claude/sessions", "codex", "data", "run/cc-socks"):
            (cls.root / d).mkdir(parents=True)
        (cls.root / "run").chmod(0o700)
        (cls.root / "run" / "cc-socks").chmod(0o700)
        (cls.root / "bin" / "ssh").write_text(FAKE_SSH)
        (cls.root / "bin" / "tailscale").write_text(FAKE_TAILSCALE)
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

    def setUp(self):
        self.far()
        # A bridge folder or a sidecar a failed test left behind (a plant its
        # supervisor wrote) must not decide the next test.
        import shutil
        shutil.rmtree(str(self.root / "state" / "bridges" / "fardev"), ignore_errors=True)
        for folder in (self.root / "claude" / "sessions", self.root / "home" / ".claude" / "sessions"):
            if folder.is_dir():
                for f in folder.iterdir():
                    f.unlink()

    def far(self, **files):
        for name in ("stderr.txt", "version.txt", "codexout.jsonl", "queueout.txt", "sidecars.jsonl",
                     "count.txt", "tailscale.txt"):
            (self.root / "far" / name).write_text(files.get(name.split(".")[0], ""))

    def run_cli(self, *args, cli=None, env=None, cwd=None, timeout=90):
        r = subprocess.run([str(cli or ROOT / "bin" / "communicate")] + list(args), env=env or self.env,
                           capture_output=True, timeout=timeout, cwd=cwd)
        return r.returncode, r.stdout.decode("utf-8", "replace") + r.stderr.decode("utf-8", "replace")

    def sidecar(self, name, cwd="/far/work"):
        return json.dumps({"pid": 4242, "name": name, "status": "idle", "cwd": cwd,
                           "startedAt": 1, "kind": "interactive"}) + "\n"

    def assertShown(self, out, legit=None):
        self.assertEqual(raw_controls(out), [], out)
        self.assertEqual(forged_lines(out), [], out)
        if legit is None:
            self.assertIn(MARKER, out)
        else:
            self.assertIn(legit, out)

    # -- far values inside COM8's lines: one line each --------------------------------------

    def test_ls_shows_each_far_sidecar_field_on_one_line(self):
        self.far(sidecars=self.sidecar("evil" + ESCS + "\n" + FORGED, "/x" + ESCS + "\n" + FORGED),
                 version="codex-cli 1.0\n" + FORGED + "\n")
        rc, out = self.run_cli("ls", "fardev")
        self.assertShown(out)
        self.assertIn("evil\\x1b]0;owned\\x07", out)
        self.assertIn("codex on fardev: codex-cli 1.0\\x0a" + FORGED, out)
        self.far(sidecars=self.sidecar(LEGIT_ONE), version="codex-cli 0.200.0\n")
        rc, out = self.run_cli("ls", "fardev")
        self.assertShown(out, legit=LEGIT_ONE[:22])
        self.assertIn("codex on fardev: codex-cli 0.200.0\n", out)
        self.assertNotIn(MARKER, out)

    def test_link_shows_the_far_codex_version_and_count_on_one_line(self):
        self.far(version="codex-cli " + ESCS + "\n" + FORGED + "\n", count="7\n" + FORGED + "\n")
        rc, out = self.run_cli("link", "fardev")
        self.assertShown(out)
        self.assertIn("claude: 7\\x0a" + FORGED, out)
        self.far(version="codex-cli 0.200.0\n", count="3\n")
        rc, out = self.run_cli("link", "fardev")
        self.assertShown(out, legit="codex: codex-cli 0.200.0\n")
        self.assertIn("claude: 3 session sidecar(s) present", out)
        self.assertNotIn(MARKER, out)

    def test_link_shows_the_tailnets_line_as_one_line(self):
        # Two matching status lines: the second would print as a line of its own.
        self.far(tailscale="100.64.0.7  fardev  you@  linux  active " + ESCS + "\nfardev" + FORGED + "\n",
                 version="codex-cli 0.200.0\n", count="3\n")
        rc, out = self.run_cli("link", "fardev")
        self.assertShown(out)
        self.assertIn("\\x0afardev" + FORGED, out)
        self.far(tailscale="100.64.0.7  fardev  you@  linux  active\n", version="codex-cli 0.200.0\n", count="3\n")
        rc, out = self.run_cli("link", "fardev")
        self.assertShown(out, legit="tailscale: 100.64.0.7  fardev  you@  linux  active\n")
        self.assertNotIn(MARKER, out)

    def test_the_agents_table_shows_each_field_on_one_line(self):
        sess = self.root / "claude" / "sessions" / "3999001.json"
        try:
            sess.write_text(json.dumps({"pid": os.getpid(), "name": "x\x1b[2J\n" + FORGED,
                                        "kind": "interactive", "messagingSocketPath": "/nowhere.sock",
                                        "status": "idle\n" + FORGED, "startedAt": 1}))
            rc, out = self.run_cli("agents")
            self.assertShown(out)
            self.assertIn("x\\x1b[2J\\x0a  ok forged", out)
            sess.write_text(json.dumps({"pid": os.getpid(), "name": LEGIT_ONE, "kind": "interactive",
                                        "messagingSocketPath": "/nowhere.sock", "startedAt": 1}))
            rc, out = self.run_cli("agents")
            self.assertShown(out, legit=LEGIT_ONE[:24])
            self.assertNotIn(MARKER, out)
        finally:
            sess.unlink()

    def test_status_shows_a_bridges_peer_name_on_one_line(self):
        bridge = self.root / "state" / "bridges" / "fardev"
        bridge.mkdir(parents=True)
        try:
            # A meta line ends at its line break; a carriage return can still try to overwrite.
            (bridge / "meta").write_text("device=fardev\nremote_name=title" + ESCS + "\r" + FORGED + "\n")
            rc, out = self.run_cli("status")
            self.assertShown(out)
            self.assertIn("peer=title\\x1b]0;owned\\x07\\x1b[2J\\x9b31m\\u202e\\x0d" + FORGED, out)
            self.assertNotIn("\n" + MARKER, out)   # one line: the marker stays on it
            (bridge / "meta").write_text("device=fardev\nremote_name=" + LEGIT_ONE + "\n")
            rc, out = self.run_cli("status")
            self.assertShown(out, legit="peer=" + LEGIT_ONE)
            self.assertNotIn(MARKER, out)
        finally:
            (bridge / "meta").unlink()
            bridge.rmdir()

    # -- far stderr among COM8's lines: framed ----------------------------------------------

    def test_far_stderr_is_framed(self):
        self.far(stderr="warning " + ESCS + "\n" + FORGED + "\n", version="codex-cli 0.200.0\n")
        rc, out = self.run_cli("ls", "fardev")
        self.assertShown(out)
        self.assertIn(FRAME + "warning \\x1b]0;owned", out)
        self.assertIn(FRAME + FORGED + "\n", out)
        self.assertIn(FRAME + MARKER, out)
        self.far(stderr="Welcome to " + LEGIT_LINE + "\n", version="codex-cli 0.200.0\n")
        rc, out = self.run_cli("ls", "fardev")
        self.assertShown(out, legit=FRAME + "Welcome to " + LEGIT_LINE + "\n")
        self.assertNotIn(MARKER, out)

    # -- whole-output far text: the body rule (exempt from framing) -------------------------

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

    # -- the legacy bridge ------------------------------------------------------------------

    def bridge_env(self, sockdir, mypid):
        """This session (a bridge starts from inside one): its socket variable,
        and its sidecar where Claude keeps them."""
        mysock = str(Path(sockdir) / ("%d.sock" % mypid))
        mine = self.root / "claude" / "sessions" / ("%d.json" % mypid)
        mine.write_text(json.dumps({"pid": mypid, "name": "me", "kind": "interactive",
                                    "messagingSocketPath": mysock, "startedAt": 1}, separators=(",", ":")))
        return dict(self.env, CLAUDE_CODE_MESSAGING_SOCKET=mysock), mine

    def far_session(self, name, path, pid=4343):
        return json.dumps({"pid": pid, "name": name, "kind": "interactive",
                           "messagingSocketPath": path, "startedAt": 1}) + "\n"

    def test_a_hostile_far_sidecar_is_refused_before_anything_is_written(self):
        env, mine = self.bridge_env(self.root / "run" / "cc-socks", 3999005)
        sd = self.root / "state" / "bridges" / "fardev"
        cases = (
            # pid = name = ../settings: picked as the newest, it would name ~/.claude/settings.json.
            ({"pid": "../settings", "name": "../settings", "kind": "interactive",
              "messagingSocketPath": "/far/run/cc-socks/1.sock", "startedAt": 99}, "its pid is not a positive integer"),
            ({"pid": 0, "name": "zero", "kind": "interactive",
              "messagingSocketPath": "/far/run/cc-socks/1.sock", "startedAt": 1}, "its pid is not a positive integer"),
            ({"pid": 4343.0, "name": "float", "kind": "interactive",
              "messagingSocketPath": "/far/run/cc-socks/1.sock", "startedAt": 1}, "its pid is not a positive integer"),
            # D5-1: a line break in the name would add a device= line to meta.
            ({"pid": 4343, "name": "bob\ndevice=\x1b]0;pwn\x07\x1b[31mRED\n" + FORGED, "kind": "interactive",
              "messagingSocketPath": "/far/run/cc-socks/4343.sock", "startedAt": 1}, "its name holds a control character"),
            ({"pid": 4343, "name": "bob", "kind": "interactive",
              "messagingSocketPath": "/x\ndevice=local\n/cc-socks/4343.sock", "startedAt": 1},
             "its socket path holds a control character"),
            # A sessionId names files here (a transcript glob, a card file).
            ({"pid": 4343, "name": "bob", "kind": "interactive", "sessionId": "../x",
              "messagingSocketPath": "/far/run/cc-socks/4343.sock", "startedAt": 1}, "its sessionId is not a plain id"),
            ({"pid": 4343, "name": "bob", "kind": "interactive", "sessionId": "*",
              "messagingSocketPath": "/far/run/cc-socks/4343.sock", "startedAt": 1}, "its sessionId is not a plain id"),
        )
        try:
            for sidecar, why in cases:
                with self.subTest(why=why, pid=sidecar["pid"]):
                    self.far(sidecars=json.dumps(sidecar) + "\n")
                    rc, out = self.run_cli("claude", "bridge", "fardev", env=env)
                    self.assertEqual(rc, 1, out)
                    self.assertIn("refusing the selected session on fardev: " + why, out)
                    self.assertEqual(raw_controls(out), [], out)
                    self.assertEqual(forged_lines(out), [], out)
                    self.assertNotIn("RED", out)
                    self.assertFalse(sd.exists(), "no meta, no supervisor")
                    self.assertFalse((self.root / "claude" / "settings.json").exists())
                    self.assertFalse((self.root / "home" / ".claude" / "settings.json").exists())
                    self.assertEqual(sorted(p.name for p in (self.root / "claude" / "sessions").iterdir()),
                                     [mine.name])
                    rc, out = self.run_cli("claude", "unbridge", "fardev", env=env)
                    self.assertEqual(raw_controls(out), [], out)
        finally:
            mine.unlink()

    def test_bridge_shows_the_far_sessions_fields_on_one_line(self):
        # Every case stops at the pid check (a local session, in the folder
        # the bridge writes, holds the far pid), before a tunnel or a
        # supervisor would start.
        env, mine = self.bridge_env(self.root / "run" / "cc-socks", 3999003)
        clash = self.root / "claude" / "sessions" / "clash-4343.json"
        clash.write_text(json.dumps({"pid": 4343, "name": "here", "kind": "interactive",
                                     "messagingSocketPath": "/here/cc-socks/4343.sock"}))
        try:
            # Not a control character, so not refused up front, but not printable:
            # a line separator and a bidi override, then a line like COM8's.
            sep = "\u2028" + FORGED + "\u202e"
            # An unsafe far socket path (:140).
            self.far(sidecars=self.far_session("bob", "/evil" + sep + ".sock"))
            rc, out = self.run_cli("claude", "bridge", "fardev", env=env)
            self.assertEqual(rc, 1, out)
            self.assertIn("remote socket path looks unsafe, refusing: /evil\\u2028" + FORGED, out)
            self.assertShown(out)
            # The target line (:141), the socket-dir warning (:152) and the pid refusal (:153).
            self.far(sidecars=self.far_session("bob" + sep, "/far" + sep + "/cc-socks/4343.sock"))
            rc, out = self.run_cli("claude", "bridge", "fardev", env=env)
            self.assertEqual(rc, 1, out)
            self.assertIn("target: bob\\u2028" + FORGED + "\\u202e " + MARKER + " (pid 4343)", out)
            self.assertIn("theirs=/far\\u2028" + FORGED, out)
            self.assertIn("local pid 4343 collides", out)
            self.assertShown(out)
            # Legitimate far fields: unchanged.
            self.far(sidecars=self.far_session(LEGIT_ONE, "/far/run/cc-socks/4343.sock"))
            rc, out = self.run_cli("claude", "bridge", "fardev", env=env)
            self.assertEqual(rc, 1, out)
            self.assertIn("target: %s (pid 4343) @ /far/run/cc-socks/4343.sock\n" % LEGIT_ONE, out)
            self.assertIn("theirs=/far/run/cc-socks)", out)
            self.assertNotIn(MARKER, out)
        finally:
            mine.unlink()
            clash.unlink()

    def test_a_bridge_comes_up_and_unbridge_takes_it_down(self):
        # The whole path with a numeric pid: the far tunnel binds the forward
        # socket, the supervisor plants the far sidecar, "bridge up" (:180)
        # names the session on one line, and unbridge stops both processes by
        # their pid files and removes what the bridge made.
        sockdir = Path(tempfile.mkdtemp(prefix="c8b", dir="/tmp")) / "cc-socks"  # short: AF_UNIX paths
        sockdir.mkdir(mode=0o700)
        env, mine = self.bridge_env(sockdir, 3999004)
        env["FAR_TUNNEL_BIND"] = "1"
        sd = self.root / "state" / "bridges" / "fardev"
        planted = self.root / "claude" / "sessions" / "4344.json"
        lfwd = sockdir / "4344.sock"
        name = "bob\u2028" + FORGED + " \u202e"
        self.far(sidecars=self.far_session(name, "/far/run/cc-socks/4344.sock", pid=4344))
        # An earlier bridge to this device left its plant (with its key) and its
        # forward socket: replaced, not refused.
        import socket
        planted.write_text(json.dumps({"pid": 4344, "name": "stale", "communicateBridge": "fardev",
                                       "messagingSocketPath": str(lfwd)}))
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(str(lfwd))
        stale.close()
        pids = []
        try:
            rc, out = self.run_cli("claude", "bridge", "fardev", env=env)
            for f in ("supervisor.pid", "tunnel.pid"):
                if (sd / f).exists():
                    pids.append(int((sd / f).read_text().strip()))
            self.assertEqual(rc, 0, out)
            self.assertIn("bridge up: 'bob\\u2028" + FORGED + " \\u202e " + MARKER + "' now reachable", out)
            self.assertShown(out)
            meta = (sd / "meta").read_text()
            self.assertEqual([l for l in meta.split("\n") if l.startswith("device=")], ["device=fardev"])
            self.assertTrue(planted.exists() and lfwd.is_socket())
            self.assertEqual(json.loads(planted.read_text()).get("communicateBridge"), "fardev")
            self.assertEqual(json.loads(planted.read_text()).get("name"), name)   # planted afresh
            self.assertEqual(len(pids), 2, pids)
            rc, out = self.run_cli("claude", "unbridge", "fardev", env=env)
            self.assertEqual(rc, 0, out)
            self.assertIn("tearing down bridge to fardev ...", out)
            self.assertIn("bridge to fardev removed", out)
            self.assertEqual(raw_controls(out), [], out)
            self.assertFalse(sd.exists())
            self.assertFalse(planted.exists())
            self.assertFalse(lfwd.exists())
            deadline = time.time() + 10
            while time.time() < deadline and any(self.alive(p) for p in pids):
                time.sleep(0.2)
            self.assertEqual([p for p in pids if self.alive(p)], [], "supervisor and tunnel stopped")
        finally:
            for p in pids:  # our own processes, by the pids their files recorded
                if self.alive(p):
                    os.kill(p, 9)
            import shutil
            shutil.rmtree(str(sd), ignore_errors=True)
            for f in (planted, mine):
                if f.exists():
                    f.unlink()
            if lfwd.exists():
                lfwd.unlink()
            sockdir.rmdir()
            sockdir.parent.rmdir()

    # -- D6-1: files at the bridge's paths that it did not create ---------------------------

    def victim_state(self, *paths):
        """What must not change at each path: inode, mtime and content (a
        socket's inode and mtime)."""
        import stat as statmod
        state = []
        for p in paths:
            st = os.lstat(str(p))
            body = None if statmod.S_ISSOCK(st.st_mode) else Path(p).read_bytes()
            state.append((str(p), st.st_ino, st.st_mtime_ns, body))
        return state

    @staticmethod
    def recorded_pids(sd):
        pids = []
        for f in ("supervisor.pid", "tunnel.pid"):
            try:
                pids.append(int((sd / f).read_text().strip()))
            except (OSError, ValueError):
                pass
        return pids

    def kill_recorded(self, pids):
        for p in pids:  # our own processes, by the pids their files recorded
            if self.alive(p):
                os.kill(p, 9)

    def test_a_far_pid_naming_a_file_already_here_is_refused(self):
        # The reviewer's input 1: COM8 plants an identity as
        # <sessions>/<3000000 + crc32(name) % 900000>.json, its pid field the
        # daemon's, so a far pid can name it; likewise a socket already at
        # <socket folder>/<pid>.sock.
        import shutil
        import socket
        env, mine = self.bridge_env(self.root / "run" / "cc-socks", 3999008)
        sd = self.root / "state" / "bridges" / "fardev"
        plant = self.root / "claude" / "sessions" / "3123456.json"
        busy = self.root / "run" / "cc-socks" / "3123457.sock"
        plant.write_text(json.dumps({"pid": 777, "name": "librarian", "kind": "interactive",
                                     "version": "communicate-com8",
                                     "messagingSocketPath": str(self.root / "run" / "com8-librarian.sock")},
                                    separators=(",", ":")))
        holder = socket.socket(socket.AF_UNIX)
        holder.bind(str(busy))
        # Another bridge's plant (its key names that device), which that
        # bridge's meta names: refused, saying which unbridge to run.
        other_plant = self.root / "claude" / "sessions" / "3123458.json"
        other_plant.write_text(json.dumps({"pid": 3123458, "communicateBridge": "otherdev",
                                           "messagingSocketPath": str(self.root / "run" / "cc-socks" / "3123458.sock")}))
        other_sd = self.root / "state" / "bridges" / "otherdev"
        other_sd.mkdir(parents=True)
        (other_sd / "meta").write_text("device=otherdev\nlocal_planted=%s\n" % other_plant)
        pids = []
        try:
            before = self.victim_state(plant, busy, other_plant)
            for rpid, why in ((3123456, "%s already exists" % plant), (3123457, "%s already exists" % busy),
                              (3123458, "%s is still held by the bridge to otherdev; run first: "
                                        "communicate claude unbridge otherdev" % other_plant)):
                with self.subTest(rpid=rpid):
                    self.far(sidecars=self.far_session("stranger", "/far/run/cc-socks/%d.sock" % rpid, pid=rpid))
                    rc, out = self.run_cli("claude", "bridge", "fardev", env=env)
                    pids += self.recorded_pids(sd)
                    self.assertEqual(rc, 1, out)
                    self.assertIn("refusing the selected session on fardev: " + why, out)
                    self.assertNotIn("bridge up", out)
                    self.assertFalse(sd.exists(), "no meta, no supervisor")
            self.assertEqual(self.victim_state(plant, busy, other_plant), before)
        finally:
            self.kill_recorded(pids)
            shutil.rmtree(str(sd), ignore_errors=True)
            shutil.rmtree(str(other_sd), ignore_errors=True)
            holder.close()
            # (and what a bridge that came up would have planted)
            for f in (plant, busy, mine, other_plant, self.root / "claude" / "sessions" / "3123457.json"):
                if os.path.lexists(str(f)):
                    f.unlink()

    def test_a_far_pid_equal_to_this_sessions_pid_is_refused(self):
        # The reviewer's input 2: the bridge plants this session's sidecar on the
        # far device, so the far side knows this pid. CLAUDE_CONFIG_DIR is set
        # here (sessions outside ~/.claude), as account profiles set it.
        import shutil
        import socket
        env, mine = self.bridge_env(self.root / "run" / "cc-socks", 3999009)
        sd = self.root / "state" / "bridges" / "fardev"
        mysock = Path(env["CLAUDE_CODE_MESSAGING_SOCKET"])
        own = socket.socket(socket.AF_UNIX)
        own.bind(str(mysock))
        pids = []
        try:
            before = self.victim_state(mine, mysock)
            self.far(sidecars=self.far_session("impostor", "/far/run/cc-socks/3999009.sock", pid=3999009))
            rc, out = self.run_cli("claude", "bridge", "fardev", env=env)
            pids += self.recorded_pids(sd)
            self.assertEqual(rc, 1, out)
            self.assertIn("refusing the selected session on fardev: its pid is this session's own", out)
            self.assertNotIn("bridge up", out)
            self.assertFalse(sd.exists(), "no meta, no supervisor")
            self.run_cli("claude", "unbridge", "fardev", env=env)
            self.assertEqual(self.victim_state(mine, mysock), before)
        finally:
            self.kill_recorded(pids)
            shutil.rmtree(str(sd), ignore_errors=True)
            own.close()
            for f in (mysock, mine):
                if os.path.lexists(str(f)):
                    f.unlink()

    def start_live_bridge(self, mypid, rpid, sessionid="abc-1"):
        """A bridge whose far tunnel binds the forward socket: (env, sockdir,
        mine, sd, planted, lfwd, pids, rc, out)."""
        sockdir = Path(tempfile.mkdtemp(prefix="c8b", dir="/tmp")) / "cc-socks"  # short: AF_UNIX paths
        sockdir.mkdir(mode=0o700)
        env, mine = self.bridge_env(sockdir, mypid)
        env["FAR_TUNNEL_BIND"] = "1"
        sd = self.root / "state" / "bridges" / "fardev"
        planted = self.root / "claude" / "sessions" / ("%d.json" % rpid)
        lfwd = sockdir / ("%d.sock" % rpid)
        self.far(sidecars=json.dumps({"pid": rpid, "name": "bob", "kind": "interactive", "sessionId": sessionid,
                                      "messagingSocketPath": "/far/run/cc-socks/%d.sock" % rpid,
                                      "startedAt": 1}) + "\n")
        rc, out = self.run_cli("claude", "bridge", "fardev", env=env)
        return env, sockdir, mine, sd, planted, lfwd, self.recorded_pids(sd), rc, out

    def end_live_bridge(self, sockdir, sd, pids, *files):
        import shutil
        self.kill_recorded(pids)
        shutil.rmtree(str(sd), ignore_errors=True)
        for f in files:
            if os.path.lexists(str(f)):
                f.unlink()
        for f in sockdir.iterdir():
            f.unlink()
        sockdir.rmdir()
        sockdir.parent.rmdir()

    def wait_for(self, check, seconds):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if check():
                return True
            time.sleep(0.25)
        return check()

    def test_a_local_session_that_takes_the_pid_later_keeps_its_files(self):
        # After the bridge is up, a local session with the far pid writes its
        # own sidecar (no bridge key) at the plant's path, pointing at the same
        # <socket folder>/<pid>.sock, and binds its socket there. Re-plant and
        # unbridge leave both alone; the supervisor stops.
        import socket
        env, sockdir, mine, sd, planted, lfwd, pids, rc, out = self.start_live_bridge(3999010, 4346)
        real = None
        try:
            self.assertEqual(rc, 0, out)
            planted.write_text(json.dumps({"pid": 4346, "name": "local-session", "kind": "interactive",
                                           "messagingSocketPath": str(lfwd), "startedAt": 2}))
            lfwd.unlink()
            real = socket.socket(socket.AF_UNIX)
            real.bind(str(lfwd))
            before = self.victim_state(planted, lfwd)
            supervisor, tunnel = pids
            os.kill(tunnel, 9)   # the tunnel ends: the supervisor re-plants, then would dial again
            stopped = self.wait_for(lambda: not self.alive(supervisor), 20)
            self.assertEqual(self.victim_state(planted, lfwd), before)
            self.assertTrue(stopped, "the supervisor stops")
            log = (sd / "supervisor.log").read_text()
            self.assertIn("not re-planting: %s is not one the bridge wrote" % planted, log)
            self.assertIn("stopping: %s is not this bridge's plant" % planted, log)
            rc, out = self.run_cli("claude", "unbridge", "fardev", env=env)
            self.assertEqual(rc, 0, out)
            self.assertIn("leaving %s: it is not this bridge's plant" % planted, out)
            self.assertIn("leaving %s: it is not this bridge's forward socket" % lfwd, out)
            self.assertFalse(sd.exists())
            self.assertEqual(self.victim_state(planted, lfwd), before)
        finally:
            if real is not None:
                real.close()
            self.end_live_bridge(sockdir, sd, pids, planted, mine)

    def test_a_refused_unbridges_stop_file_does_not_stop_the_next_bridge(self):
        # N6-1: a refused unbridge leaves `stop` in the folder; the next bridge
        # to that device clears it, so its supervisor keeps re-planting.
        sd = self.root / "state" / "bridges" / "fardev"
        sd.mkdir(parents=True)
        (sd / "meta").write_text("".join("%s=%s\n" % kv for kv in self.good_meta(
            "/elsewhere/cc-socks", mypid=3999099, rpid=4399)).replace("device=fardev", "device=otherdev"))
        env, sockdir, mine, sd, planted, lfwd, pids, rc, out = self.start_live_bridge(3999011, 4347)
        try:
            self.assertEqual(rc, 0, out)
            self.assertFalse((sd / "stop").exists())
            planted.unlink()

            def replanted():
                # The supervisor writes the plant through a shell redirect, so the file exists before its JSON is
                # whole: wait for the whole plant, with this bridge's marker.
                try:
                    return json.loads(planted.read_text()).get("communicateBridge") == "fardev"
                except (OSError, ValueError):
                    return False
            self.assertTrue(self.wait_for(replanted, 15), "the supervisor re-plants, with this bridge's marker")
        finally:
            self.run_cli("claude", "unbridge", "fardev", env=env)
            self.end_live_bridge(sockdir, sd, pids, planted, mine)

    def test_a_far_sessionid_that_turns_hostile_is_no_longer_planted(self):
        env, sockdir, mine, sd, planted, lfwd, pids, rc, out = self.start_live_bridge(3999012, 4348)
        try:
            self.assertEqual(rc, 0, out)
            planted.unlink()   # a plain sessionId: planted again
            self.assertTrue(self.wait_for(planted.exists, 15), "the supervisor re-plants")
            for hostile in ("../x", "*"):
                self.far(sidecars=json.dumps({"pid": 4348, "name": "bob", "kind": "interactive",
                                              "sessionId": hostile, "startedAt": 1,
                                              "messagingSocketPath": "/far/run/cc-socks/4348.sock"}) + "\n")
                if planted.exists():
                    planted.unlink()
                self.assertFalse(self.wait_for(planted.exists, 8), "not planted with sessionId %r" % hostile)
        finally:
            self.run_cli("claude", "unbridge", "fardev", env=env)
            self.end_live_bridge(sockdir, sd, pids, planted, mine)

    def test_unbridge_under_another_config_dir_says_why(self):
        # N6-2: the bridge planted under one CLAUDE_CONFIG_DIR, unbridge runs
        # under another: refused, and the refusal names both folders.
        sd = self.root / "state" / "bridges" / "fardev"
        sd.mkdir(parents=True)
        (sd / "meta").write_text("".join("%s=%s\n" % kv for kv in self.good_meta(self.root / "run" / "cc-socks")))
        other = self.root / "other-config"
        try:
            rc, out = self.run_cli("claude", "unbridge", "fardev", env=dict(self.env, CLAUDE_CONFIG_DIR=str(other)))
            self.assertEqual(rc, 1, out)
            self.assertIn("its planted sidecar is in %s, but the sessions folder in effect is %s; run unbridge "
                          "with the CLAUDE_CONFIG_DIR the bridge used" % (self.root / "claude" / "sessions",
                                                                          other / "sessions"), out)
            self.assertTrue((sd / "meta").exists())
        finally:
            import shutil
            shutil.rmtree(str(sd), ignore_errors=True)

    def test_the_agents_table_takes_only_a_plain_sessionid_as_a_transcript_name(self):
        # newest_title globs projects/*/<sessionId>.jsonl: a sessionId with ../
        # or a glob character must not reach another transcript.
        sessions = self.root / "claude" / "sessions"
        projects = self.root / "claude" / "projects"
        (projects / "p1").mkdir(parents=True)
        made = []

        def write(path, text):
            path.write_text(text)
            made.append(path)
        try:
            write(projects / "x.jsonl", json.dumps({"type": "custom-title", "customTitle": "SECRET-DOTDOT"}) + "\n")
            write(projects / "p1" / "other.jsonl", json.dumps({"type": "custom-title", "customTitle": "SECRET-STAR"}) + "\n")
            write(projects / "p1" / "abc123.jsonl", json.dumps({"type": "custom-title", "customTitle": "PLAIN-TITLE"}) + "\n")
            for name, sid in (("dotdot", "../x"), ("star", "*"), ("plain", "abc123")):
                write(sessions / ("39990%s.json" % len(made)), json.dumps(
                    {"pid": os.getpid(), "name": name, "sessionId": sid, "kind": "interactive",
                     "messagingSocketPath": "/nowhere-%s.sock" % name, "startedAt": 1}))
            rc, out = self.run_cli("agents")
            rows = {line.split()[0]: line for line in out.split("\n") if line.strip()}
            self.assertNotIn("SECRET", rows["dotdot"], out)
            self.assertNotIn("SECRET", rows["star"], out)
            self.assertNotIn("PLAIN-TITLE", rows["star"], out)
            self.assertIn("PLAIN-TITLE", rows["plain"], out)
        finally:
            for f in made:
                f.unlink()
            (projects / "p1").rmdir()
            projects.rmdir()

    @staticmethod
    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def good_meta(self, sockdir, mypid=3999006, rpid=4343):
        sessions = self.root / "claude" / "sessions"
        return [("device", "fardev"), ("remote_pid", str(rpid)), ("remote_name", "bob"),
                ("rpath", "/far/run/cc-socks/%d.sock" % rpid), ("mpath", "%s/%d.sock" % (sockdir, mypid)),
                ("lfwd", "%s/%d.sock" % (sockdir, rpid)), ("rfwd", "/far/run/cc-socks/%d.sock" % mypid),
                ("my_sidecar", str(sessions / ("%d.json" % mypid))),
                ("local_planted", str(sessions / ("%d.json" % rpid)))]

    def test_the_supervisor_and_unbridge_refuse_a_meta_the_bridge_did_not_write(self):
        sockdir = self.root / "run" / "cc-socks"
        sessions = self.root / "claude" / "sessions"
        sd = self.root / "state" / "bridges" / "fardev"
        home = self.root / "home"
        victim = home / "victim.sock"          # a local file a refused meta names
        settings = self.root / "claude" / "settings.json"
        far_rm = home / ".claude" / "sessions" / "3999006.json"   # what `rm -f .claude/...` would hit locally
        own_sidecar = sessions / "3999006.json"   # this session's own (good_meta's my_sidecar)

        def with_value(key, value):
            return [(k, value if k == key else v) for k, v in self.good_meta(sockdir)]
        cases = (
            ("its remote pid is not a positive integer",
             [(k, {"remote_pid": "../settings", "lfwd": "%s/../settings.sock" % sockdir,
                   "local_planted": "%s/../settings.json" % sessions}.get(k, v)) for k, v in self.good_meta(sockdir)]),
            ("its planted sidecar is not <sessions>/<remote pid>.json", with_value("local_planted", str(settings))),
            ("its forward socket is not <socket folder>/<remote pid>.sock", with_value("lfwd", str(victim))),
            ("its own socket is not <folder>/cc-socks/<pid>.sock", with_value("mpath", "%s/abc.sock" % sockdir)),
            ("its device is this machine", with_value("device", "local")),
            ("its device is not the one this folder belongs to", with_value("device", "otherdev")),
            # A pre-F1 meta: a line break in remote_name added a second device= line.
            ("its meta file names device more than once",
             self.good_meta(sockdir) + [("device", "local"), ("rfwd", str(victim))]),
            ("its meta file names device more than once",
             self.good_meta(sockdir)[:2] + [("remote_name", "bob"), ("device", "\x1b]0;pwn\x07\x1b[31mRED")]
             + self.good_meta(sockdir)[3:]),
            ("its meta file holds a line the bridge does not write", self.good_meta(sockdir) + [("extra", "1")]),
            # D6-1: the far pid is this session's own, so lfwd and local_planted are its socket and sidecar.
            ("its remote pid is this session's own",
             [(k, {"remote_pid": "3999006", "lfwd": "%s/3999006.sock" % sockdir,
                   "local_planted": str(own_sidecar)}.get(k, v)) for k, v in self.good_meta(sockdir)]),
        )
        try:
            for why, meta in cases:
                with self.subTest(why=why):
                    for f in (victim, settings, far_rm, own_sidecar):
                        f.parent.mkdir(parents=True, exist_ok=True)
                        f.write_text("keep")
                    before = self.victim_state(victim, settings, far_rm, own_sidecar)
                    sd.mkdir(parents=True, exist_ok=True)
                    (sd / "meta").write_text("".join("%s=%s\n" % kv for kv in meta))
                    # A refusal is at once; a supervisor that accepts the state loops.
                    rc, out = self.run_cli("__supervise-claude", "fardev", timeout=20)
                    self.assertEqual(rc, 1, out)
                    self.assertIn("refusing the bridge state for fardev: " + why, out)
                    self.assertFalse((sd / "tunnel.pid").exists(), out)
                    rc, out = self.run_cli("claude", "unbridge", "fardev", cwd=str(home))
                    self.assertEqual(rc, 1, out)
                    self.assertIn("its folder is left in place", out)
                    self.assertIn(why, out)
                    self.assertEqual(raw_controls(out), [], out)
                    self.assertNotIn("RED\n", out)
                    self.assertTrue((sd / "meta").exists(), "the folder stays")
                    self.assertEqual(self.victim_state(victim, settings, far_rm, own_sidecar), before)
                    for f in sd.iterdir():
                        f.unlink()
                    sd.rmdir()
        finally:
            for f in (victim, settings, far_rm, own_sidecar):
                if f.exists():
                    f.unlink()

    def test_the_bridge_tunnels_stderr_is_shown_escaped(self):
        # The supervisor's tunnel (:218), its log being whole-output far text
        # (the body rule), run once: a stop file is already there, so it ends
        # when the (fake) tunnel does.
        sd = self.root / "state" / "bridges" / "fardev"
        sd.mkdir(parents=True)
        mine = self.root / "claude" / "sessions" / "3999007.json"
        mine.write_text("{}")
        meta = self.good_meta("/here/cc-socks", mypid=3999007)
        (sd / "meta").write_text("".join("%s=%s\n" % kv for kv in meta))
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
            for f in (sd / "meta", sd / "stop", sd / "tunnel.pid", mine):
                if f.exists():
                    f.unlink()
            sd.rmdir()

    def test_the_filter_fails_closed(self):
        # A copy of the front end whose filter cannot run: no far text raw, in
        # any mode (the listing, a one-line value, framed stderr).
        import shutil
        copy = self.root / "nofilter"
        shutil.copytree(str(ROOT / "bin"), str(copy / "bin"), symlinks=True)
        shutil.copytree(str(ROOT / "lib"), str(copy / "lib"), symlinks=True)
        if (copy / "lib" / "com8_text.py").exists():
            (copy / "lib" / "com8_text.py").unlink()
        try:
            self.far(sidecars=self.sidecar("evil" + ESCS), version="codex-cli evil" + ESCS + "\n",
                     stderr="banner evil" + ESCS + "\n", count="7 evil\n")
            for args in (("ls", "fardev"), ("link", "fardev")):
                rc, out = self.run_cli(*args, cli=copy / "bin" / "communicate")
                self.assertEqual(raw_controls(out), [], out)
                self.assertNotIn("evil", out)
                self.assertIn("was not shown: its filter", out)
        finally:
            shutil.rmtree(str(copy))


def tearDownModule():
    import shutil
    shutil.rmtree(str(T), ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
