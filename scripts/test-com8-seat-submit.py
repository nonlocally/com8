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
PROMPT = ["› ", "  ? for shortcuts"]
ENTER = {"ok": True, "sent": True, "enter_acknowledged": True, "delivery_verified": False}
OBSERVED = dict(ENTER, screen_changed=True)


class Submit(unittest.TestCase):
    def send(self, frames, *, enter=0, staging=None, message=TASK, literal=TASK, command_name="agy",
             before=PROMPT):
        driver = com8_seat.SeatDriver()
        driver._pane_exists = Mock(return_value=True)
        fields = {"#{pane_in_mode}": "0", "#{pane_current_command}": command_name}
        driver._field = lambda seat, field: fields[field]
        keys = []
        self.elapsed, self.captures = 0, 0
        replay = None if callable(frames) else iter(frames)

        def advance(delay):
            self.elapsed = round(self.elapsed + delay, 3)

        def command(*args, **kwargs):
            if args[0] == "capture-pane":
                # Exercise the actual viewport selection in SeatDriver._capture.
                self.assertEqual(args, ("capture-pane", "-p", "-t", "%7"))
                if not keys:
                    return SimpleNamespace(returncode=0, stdout="\n".join(before) + "\n")
                self.captures += 1
                frame = frames(self.elapsed) if replay is None else next(replay)
                if isinstance(frame, Exception):
                    raise frame
                return SimpleNamespace(returncode=0, stdout="\n".join(frame) + "\n")
            self.assertEqual(args[:3], ("send-keys", "-t", "%7"))
            keys.append(args[3:])
            if staging:
                raise staging
            return SimpleNamespace(returncode=enter if args[-1] == "Enter" else 0)
        driver._tmux = command
        with patch.object(com8_seat.time, "sleep", advance), \
                patch.object(com8_seat.subprocess, "run", side_effect=AssertionError("no live tmux")):
            result = driver.send("%7", message)
        self.assertEqual(keys, [("-l", "--", literal)] + ([] if staging else [("Enter",)]))
        self.assertLessEqual(self.elapsed, 6.3)
        if not staging and not enter:
            self.assertIs(result["enter_acknowledged"], True)
            self.assertIs(result["delivery_verified"], False)
        else:
            self.assertNotIn("enter_acknowledged", result)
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

    def test_stale_prompt_cannot_supply_either_clear_sample(self):
        text = "Find a common phase threshold and include three controls."
        held = ["› " + text[:28], text[28:], "  ? for shortcuts"]
        for render in (0.95, 2.4, 5.4, 7.0):
            self.unknown(self.send(lambda t: PROMPT if t < render else held, message=text, literal=text))
            self.assertEqual(self.elapsed, 6.3)
        for frames in ([CLEAR] + [PROMPT] * 4, [DRAFT] + [PROMPT] * 4,
                       [PROMPT, CLEAR, PROMPT, CLEAR, PROMPT],
                       [["", "  ›", " ?  for shortcuts "]] * 5):
            self.unknown(self.send(frames))
        self.assertEqual(self.send(lambda t: PROMPT if t < 2.4 else CLEAR), OBSERVED)
        self.assertEqual(self.elapsed, 4.3)

    def test_footer_activity_is_not_output(self):
        rule = "─" * 22
        before = ["Earlier output", "› ", rule, "Starting workspace..."]
        for footer in (before, [*before[:-1], "Starting workspace 2/3"],
                       ["Earlier output", rule, "❯", rule, "Opus 5.5"],
                       ["Earlier output", *PROMPT], PROMPT):
            with self.subTest(footer=footer):
                self.unknown(self.send(lambda t: footer if t < 2.4 else DRAFT, before=before))
                self.assertEqual(self.elapsed, 6.3)
                self.unknown(self.send([CLEAR] + [footer] * 4, before=before))
        self.assertEqual(self.send([["New output", *before]] * 2, before=before), OBSERVED)

    def test_disappearance_of_banner_or_draft_alone_is_inconclusive(self):
        for previous in ([], ["Prior answer"]):
            for before in ([*previous, "Starting…"], [*previous, *DRAFT]):
                with self.subTest(before=before):
                    blank = [*previous, *PROMPT]
                    self.unknown(self.send([blank] * 5, before=before))
                    self.assertEqual(self.send([blank, CLEAR, CLEAR], before=before), OBSERVED)
                    self.assertEqual(self.elapsed, 2.7)

    def test_unchanged_shell_prompt_or_old_echo_stays_unknown(self):
        for before in (["bash-3.2$ "], ["dev@host % "], ["$ " + TASK, "output", "$ "]):
            self.unknown(self.send([before] * 5, before=before, command_name="bash"))

    def test_unreadable_baseline_refuses_before_staging(self):
        driver = com8_seat.SeatDriver()
        driver._pane_exists = Mock(return_value=True)
        driver._field = Mock(return_value="0")
        driver._tmux = Mock(side_effect=AssertionError("no input"))
        for before in ([], [" ", ""]):
            driver._capture = Mock(return_value=before)
            with self.assertRaisesRegex(com8_seat.SeatError, "nothing sent"):
                driver.send("%7", TASK)
        driver._tmux.assert_not_called()

    def test_full_viewport_includes_wrapped_draft_above_last_eight_rows(self):
        for repeats in (1, 6):
            text = ("Find a common phase threshold and include three controls. " * repeats).strip()
            line = "› " + text
            frame = [line[i:i + 30] for i in range(0, len(line), 30)] + ["  ? for shortcuts"]
            self.unknown(self.send([frame[-22:]] * 5, message=text, literal=text))
        text = " ".join("item-%03d" % i for i in range(72))
        for width in (18, 38, 65):
            draft = [("  " if i else "❯ ") + text[i:i + width] for i in range(0, len(text), width)]
            self.assertGreater(len(draft), 8)
            self.unknown(self.send([draft + CLEAR] * 5, message=text, literal=text))

    def test_banner_is_not_clear_even_if_draft_takes_several_seconds(self):
        for banner in (["Welcome to Antigravity", "Loading workspace…"],
                       ["Starting…"], ["Loading 80%"], ["Loading 80 %"], ["$", "Unrecognized banner"],
                       ["Loading ####"], [">", "Loading workspace…"], ["Current $"]):
            for render in (1.0, 2.0, 4.8, 7.0):
                with self.subTest(banner=banner, render=render):
                    self.unknown(self.send(lambda t: banner if t < render else DRAFT))
                    self.assertEqual(self.elapsed, 6.3)

    def test_clipped_draft_containing_shell_echo_or_stale_prompt(self):
        for marker in "$%#":
            text = TASK * 90 + "copy " + marker + " " + (TASK * 2)[:60]
            rows = ["  " + text[-80:]] + ["  continuation"] * 12
            for tail in ([], [">", "Opus 5.5"]):
                self.unknown(self.send([rows + tail] * 5, message=text, literal=text))

    def test_permission_wording_even_with_a_clear_prompt_and_wrapped_details(self):
        for details in ([], ["  arguments"] * 12):
            menu = ["Requesting permission for:", *details, "❯ 1. Allow once"]
            for rows in (menu, CLEAR + menu):
                self.unknown(self.send([rows] * 5))
                self.unknown(self.send([CLEAR] + [rows] * 4))

    def test_alternating_paste_and_prompt_never_make_one_clear_frame(self):
        self.unknown(self.send([DRAFT, PASTE, DRAFT, PASTE, DRAFT]))
        self.assertEqual(self.captures, 5)

    def test_two_consecutive_clear_observations_within_original_window(self):
        self.assertEqual(self.send([DRAFT] * 3 + [CLEAR] * 2), OBSERVED)
        self.assertEqual(self.captures, 5)
        self.unknown(self.send([CLEAR, DRAFT, CLEAR, DRAFT, CLEAR]))
        self.unknown(self.send([DRAFT] * 4 + [CLEAR]))
        self.unknown(self.send([DRAFT] * 5 + [CLEAR]))
        self.assertEqual(self.captures, 5)
        self.assertEqual(self.send([CLEAR, ["More output", *CLEAR]]), OBSERVED)
        self.assertEqual(self.elapsed, 1.5)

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
        for frame in (["shell output", "$ "], ["Welcome to shell", "host % "],
                      ["bash-3.2$ " + TASK], ["host# " + TASK, "done", "host# "]):
            self.assertEqual(self.send([frame] * 2, message=raw, command_name="bash", before=["$ "]), OBSERVED)
            self.assertEqual(self.captures, 2)
        self.unknown(self.send([["$ " + TASK, "> "]] * 5, command_name="bash"))
        self.assertFalse(com8_seat.SeatDriver._cmd_is_agent("agy"))

    def test_cli_treats_old_uncertain_receipts_as_unknown(self):
        old = {"ok": False, "sent": True, "confirmed": False, "err": "staged but not submitted"}
        for reply, code in ((old, 2), (com8_seat.submission_unknown(), 2),
                            (ENTER, 0), (OBSERVED, 0), (dict(OBSERVED, enter_acknowledged=1), 2),
                            (dict(OBSERVED, screen_changed=False), 2),
                            (dict(OBSERVED, screen_changed=1), 2),
                            ({"ok": True, "sent": True, "screen_changed": True}, 2),
                            (dict(OBSERVED, delivery_verified=True), 2),
                            (dict(OBSERVED, confirmed=True), 2),
                            (com8_seat.submission_unknown(entered=True), 2),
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
            good = "sent\n"
            if reply == OBSERVED:
                good = "sent (tmux acknowledged one Enter, screen changed, delivery unverified)\n"
            elif reply == ENTER:
                good = "sent (tmux acknowledged one Enter, delivery unverified)\n"
            self.assertEqual(out.getvalue(), "" if code else good)
            if code == 2:
                self.assertEqual(err.getvalue().strip(), com8_seat.submission_unknown()["err"])

    def test_adopt_preserves_uncertainty_after_lost_staging_ack(self):
        with patch.object(com8_seat, "adopt_pane", return_value=com8_seat.submission_unknown()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(com8.cli_call(["adopt", "reader", "--pane", "%7"]), 2)
        self.assertIn("Submission unknown", err.getvalue())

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
        for extra in ({"sent": False}, {"confirmed": False}, {"submission": "unknown"}, {"err": {}},
                      {"screen_changed": True}):
            self.unknown(send(lambda mid: {"ok": True, "ack": mid, "result": success, **extra}))
        self.assertEqual(send(lambda mid: {"ok": True, "ack": mid, "result": success}), success)
        for receipt in (OBSERVED, com8_seat.submission_unknown(entered=True)):
            self.assertEqual(send(lambda mid: {"ok": True, "ack": mid, "result": receipt}), receipt)
        self.assertEqual(send(lambda mid: refused), refused)


if __name__ == "__main__":
    unittest.main()
