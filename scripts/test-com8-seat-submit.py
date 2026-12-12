#!/usr/bin/env python3
"""Synthetic terminal frames and control replies. No live pane or provider."""
import contextlib
import io
from pathlib import Path
import socket
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import com8
import com8_seat


TASK = "Inspect the example and report one test only."
DRAFT = ["> " + TASK, "─" * 30]
CLEAR = ["Submitted a tool call", "─" * 30, ">", "─" * 30]
PASTE = ["> [Pasted Content #1]"]


class Submit(unittest.TestCase):
    def send(self, frames, *, enter=0, staging=None, message=TASK):
        driver = com8_seat.SeatDriver()
        driver._pane_exists = Mock(return_value=True)
        driver._field = Mock(return_value="0")
        keys = []
        def command(*args, **kwargs):
            self.assertEqual(args[:3], ("send-keys", "-t", "%7"))
            keys.append(args[3:])
            if staging:
                raise staging
            return SimpleNamespace(returncode=enter if args[-1] == "Enter" else 0)
        driver._tmux = command
        driver._capture = Mock(side_effect=frames)
        with patch.object(com8_seat.time, "sleep") as sleep, \
                patch.object(com8_seat.subprocess, "run", side_effect=AssertionError("no live tmux")):
            result = driver.send("%7", message)
        self.assertEqual(keys, [("-l", "--", TASK)] + ([] if staging else [("Enter",)]))
        self.assertLessEqual(sum(call.args[0] for call in sleep.call_args_list), 6.31)
        self.captures = driver._capture.call_count
        return result

    def unknown(self, reply):
        self.assertIs(reply["ok"], False)
        self.assertIs(reply["confirmed"], False)
        self.assertEqual(reply["submission"], "unknown")
        self.assertIn("Do not resend", reply["err"])
        self.assertNotIn(TASK, reply["err"])
        self.assertNotIn("not submitted", reply["err"])

    def test_history_and_drafts_are_not_proof_of_non_submission(self):
        for rows in (DRAFT, PASTE, DRAFT + CLEAR, PASTE + CLEAR,
                     ["› " + TASK[:21], "  " + TASK[21:]],
                     ["❯", "   " + TASK, "─" * 30, "  ? for shortcuts"],
                     ["❯", "   [Pasted Content #1]", "─" * 30],
                     [">", "   " + TASK[:20], TASK[20:], "─" * 30],
                     DRAFT + ["Do you want to proceed?", "❯ 1. Yes", "  2. No"]):
            with self.subTest(frame=rows):
                reply = self.send([rows] * 5)
                self.unknown(reply)
                self.assertIs(reply["sent"], True)
                self.assertEqual(self.captures, 5)

    def test_only_observe_after_enter_even_if_approval_appears(self):
        menu = ["Do you want to proceed?", "❯ 1. Yes", "  2. No"]
        self.unknown(self.send([DRAFT] + [menu] * 4))

    def test_alternating_paste_and_prompt_never_make_one_clear_frame(self):
        self.unknown(self.send([DRAFT, PASTE, DRAFT, PASTE, DRAFT]))
        self.assertEqual(self.captures, 5)

    def test_clear_inside_window_and_just_after_deadline(self):
        self.assertTrue(self.send([DRAFT] * 4 + [CLEAR])["ok"])
        self.assertEqual(self.captures, 5)
        self.unknown(self.send([DRAFT] * 5 + [CLEAR]))
        self.assertEqual(self.captures, 5)

    def test_missing_captures_and_lost_acknowledgements(self):
        for failed in ([], com8_seat.SeatUnavailable("unavailable"),
                       UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")):
            self.unknown(self.send([failed]))
        self.unknown(self.send([], enter=1))
        self.assertEqual(self.captures, 0)
        lost = self.send([], staging=com8_seat.SeatUnavailable("no ack"))
        self.unknown(lost)
        self.assertNotIn("sent", lost)

    def test_unreadable_tmux_response_is_unavailable(self):
        failure = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
        with patch.object(com8_seat.subprocess, "run", side_effect=failure):
            with self.assertRaises(com8_seat.SeatUnavailable):
                com8_seat.SeatDriver()._capture("%7")

    def test_shell_output_and_literal_sanitization(self):
        raw = TASK.replace(" ", "\n", 1) + "\x1b"
        self.assertEqual(self.send(["shell output\n$ ".splitlines()], message=raw),
                         {"ok": True, "sent": True})
        self.assertEqual(self.captures, 1)
        self.assertFalse(com8_seat.SeatDriver._cmd_is_agent("agy"))

    def test_cli_treats_old_uncertain_receipts_as_unknown(self):
        old = {"ok": False, "sent": True, "confirmed": False, "err": "staged but not submitted"}
        for reply, code in ((old, 2), (com8_seat.submission_unknown(), 2),
                            ({"ok": True, "sent": True, "confirmed": False}, 2),
                            ({"ok": True, "sent": True, "err": {}}, 2),
                            ({"ok": True, "sent": False}, 2), ({"ok": True}, 2),
                            ({"ok": True, "sent": True, "submission": "unknown"}, 2),
                            ({"ok": False, "err": "no such seat"}, 1), ({"ok": True, "sent": True}, 0)):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(com8, "_call", return_value=reply) as call, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(com8.cli_call(["seat", "send", "%7", "--", TASK]), code)
            call.assert_called_once_with({"op": "seat", "sub": "send", "seat": "%7", "text": TASK})
            self.assertEqual(out.getvalue(), "" if code else "sent\n")
            if code == 2:
                self.assertEqual(err.getvalue().strip(), com8_seat.submission_unknown()["err"])

    def test_lost_control_reply_after_request_is_not_a_safe_retry(self):
        for response in (socket.timeout(), ConnectionResetError(), b"", b"{\n", b"[]\n", b'{"ok":1}\n',
                         b'{"ok":false,"sent":true,"ok":true}\n',
                         b'{"ok":true,"sent":true,"extra":"\xff"}\n'):
            client = Mock()
            client.recv.side_effect = [response]
            with patch.object(com8.socket, "socket", return_value=client), \
                    patch.object(com8, "state_root", return_value="/dev/null"):
                reply = com8._call({"op": "seat", "sub": "send", "text": TASK})
                self.unknown(com8_seat.submission_result(reply))
            client.sendall.assert_called_once()

    def test_no_listener_is_a_pre_dispatch_failure(self):
        client = Mock()
        client.connect.side_effect = ConnectionRefusedError()
        with patch.object(com8.socket, "socket", return_value=client), \
                patch.object(com8, "state_root", return_value="/dev/null"), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failure:
            com8._call({"op": "seat", "sub": "send", "text": TASK})
        self.assertEqual(failure.exception.code, 1)
        client.sendall.assert_not_called()

    def test_lost_remote_ack_is_unknown(self):
        app = com8.Com8.__new__(com8.Com8)
        app.mu, app.device, app.links = threading.Lock(), "local", {"other": {}}
        app._link_endpoint = Mock(return_value="fixture")
        app._send_envelope_result = Mock(side_effect=OSError("no ack"))
        self.unknown(app._do_seat("send", {"seat": "other:%7", "text": TASK}))
        app._send_envelope_result.assert_called_once()

    def test_remote_ack_requires_matching_id_and_consistent_result(self):
        app = com8.Com8.__new__(com8.Com8)
        app.mu, app.device, app.links = threading.Lock(), "local", {"other": {}}
        app._link_endpoint = Mock(return_value="fixture")
        success = {"ok": True, "sent": True}
        refused = {"ok": False, "err": "seat control not granted"}
        def send(response):
            def reply(endpoint, env, timeout):
                return response(env["msg_id"])
            app._send_envelope_result = Mock(side_effect=reply)
            result = app._do_seat("send", {"seat": "other:%7", "text": TASK})
            app._send_envelope_result.assert_called_once()
            return result
        for ack in (None, [], {}, {"ok": True, "result": success},
                    {"ok": True, "ack": "other", "result": success}):
            self.unknown(send(lambda mid: ack))
        for item in (None, {}, {"ok": 1}, dict(success, confirmed=False), dict(success, err="oops")):
            self.unknown(send(lambda mid: {"ok": True, "ack": mid, "result": item}))
        for extra in ({"sent": False}, {"confirmed": False}, {"submission": "unknown"}, {"err": {}}):
            self.unknown(send(lambda mid: {"ok": True, "ack": mid, "result": success, **extra}))
        self.assertEqual(send(lambda mid: {"ok": True, "ack": mid, "result": success}), success)
        self.assertEqual(send(lambda mid: refused), refused)


if __name__ == "__main__":
    unittest.main()
