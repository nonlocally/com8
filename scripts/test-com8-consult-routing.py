#!/usr/bin/env python3
"""Actual inbox and cursor I/O, simulated sessions. No provider or terminal."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
import select
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import com8


class ConsultRouting(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        a = self.app = com8.Com8.__new__(com8.Com8)
        a.root, a.device = tmp.name, "lab"
        a.mu, a.mail_mu, a.pending_mu = threading.Lock(), threading.Lock(), threading.Lock()
        a.mail_cv = threading.Condition()
        a._pullers, a._pull_callers, a._pull_lost, a._pull_cursor = {}, {}, {}, {}
        a.spawning, a.retiring = set(), set()
        a.seen, a.deliver_mu, a.pending, a.pending_by_asker = {}, {}, {}, {}
        a.identities = {name: {"kind": "local", "sock": "/fixture/" + name}
                        for name in ("worker", "consultant", "other")}
        a.log = a._plant = a._persist_identities = Mock()
        a._seat = Mock()
        a._seat.claude_composer.return_value = "ready"
        a._same_process = a._runs_in_seat = a._same_spawn_pane = Mock(return_value=True)
        a._scan_sidecars = Mock(return_value={})
        self.rec = dict(version="2.1.0", name="worker", pid=400, sessionId="replacement",
                        messagingSocketPath="/fixture/new.sock", startedAt=1000)
        self.route = a._claude_route_id(self.rec)

    def activate(self):
        self.app._scan_sidecars.return_value = {"worker": [self.rec]}
        self.app.identities["worker"].update(seat="%7", supervision={
            "adoption": {"status": "verified", "route_id": self.route, "pid": 400}})

    def add(self, key, route=None):
        entry = dict(msg_id=key, text="question-" + key, from_name="consultant")
        if route:
            entry["consult_route"] = route
        self.assertTrue(self.app._store("worker", entry))

    def pull(self, *, ack=True):
        """Exercise the control socket including the acknowledgement boundary."""
        client, server = socket.socketpair()
        req = {"name": "worker", "unread": True, "timeout": 1}
        with ThreadPoolExecutor(max_workers=1) as pool, server, client:
            client.settimeout(3)
            future = pool.submit(self.app._serve_pull, server, req)
            with client.makefile("rb") as stream:
                response = json.loads(stream.readline())
            if ack and response["ok"]:
                client.sendall(b'{"ack":true}\n')
            client.shutdown(socket.SHUT_WR)
            future.result(timeout=3)
        return response

    def test_managed_session_gap_refuses_pull_until_original_route_returns(self):
        a = self.app
        self.activate()
        self.add("pinned", self.route)
        self.add("ordinary")
        a._write_cursor("worker", 0)
        before = a._inbox_lines("worker")
        a._scan_sidecars.return_value = {}
        result = self.pull()
        self.assertFalse(result["ok"], result)
        self.assertNotIn("messages", result)
        self.assertIn("managed native route", result["err"])
        self.assertEqual(a._read_cursor("worker"), 0)
        self.assertEqual(a._inbox_lines("worker"), before)
        self.activate()
        with patch.object(com8.cc_peer, "deliver") as send:
            a._deliver_pending("worker")
            a._deliver_pending("worker")
            self.assertEqual([call.args[1] for call in send.call_args_list],
                             ["question-pinned", "question-ordinary"])
        self.assertEqual(a._read_cursor("worker"), 2)

    def test_managed_claude_socket_holds_then_delivers_but_only_a_reply_resolves(self):
        # Simulate the Claude receiver, keeping the actual socket write and inbox cursor.
        a = self.app
        with tempfile.TemporaryDirectory(dir="/tmp") as root, socket.socket(socket.AF_UNIX) as listener:
            self.rec["messagingSocketPath"] = str(Path(root) / "session.sock")
            listener.bind(self.rec["messagingSocketPath"])
            listener.listen()
            listener.settimeout(5)
            self.route = a._claude_route_id(self.rec)
            self.activate()

            def receive():
                conn, _ = listener.accept()
                with conn:
                    frame = json.loads(com8.cc_peer._read_line(conn))
                self.assertEqual((frame["type"], frame["priority"]), ("user", "next"))
                header, body = frame["message"]["content"].split("\n", 1)
                self.assertIn('from-name="consultant"', header)
                return body.removesuffix("\n</cross-session-message>")

            first, second = secrets.token_hex(16), secrets.token_hex(16)
            a._seat.claude_composer.return_value = "blocked"
            self.assertEqual(a._do_send("worker@lab", first, "consultant")["routed"], "inbox")
            self.assertFalse(self.pull()["ok"])
            self.assertEqual(a._read_cursor("worker"), 0)
            self.assertFalse(select.select([listener], [], [], 0)[0])
            a._seat.claude_composer.return_value = "ready"
            a._deliver_pending("worker")
            remembered = receive()
            self.assertEqual(remembered, first)

            ask = {"op": "ask-strict", "to": "worker@lab", "from": "consultant", "text": second, "timeout": 5}
            with ThreadPoolExecutor(max_workers=1) as pool:
                waiting = pool.submit(a.op, ask)
                question = receive()
                self.assertNotIn(first, question)
                token = question.split("com8 reply ")[1].split()[0]
                self.assertFalse(a._do_reply(token, "wrong sender", "other")["resolved"])
                answer = remembered + " " + question.splitlines()[0]
                self.assertTrue(a._do_reply(token, answer, "worker")["resolved"])
                result = waiting.result(timeout=5)
            self.assertEqual(result["reply"], first + " " + second)
            self.assertEqual(token, "consultant@lab~" + result["corr"])
            self.assertTrue(result["strict"] and result["correlated"])
            self.assertEqual((result["reply_mode"], result["from"], result["via"]), ("explicit", "worker", None))

            # A successful socket write can advance the cursor without a worker turn.
            silent = a.op(dict(ask, text="silent", timeout=0.03))
            self.assertEqual(silent["err"], "timeout")
            self.assertEqual(receive().splitlines()[0], "silent")
            self.assertEqual(a._read_cursor("worker"), 3)
            a._seat.send.assert_not_called()

    def test_pull_rechecks_a_new_native_route_after_scanning_for_a_session(self):
        a = self.app
        self.add("ordinary")
        a._write_cursor("worker", 0)
        def stale_scan():
            self.activate()
            self.add("pinned", self.route)
            return {}
        a._scan_sidecars.side_effect = stale_scan
        result = self.pull()
        self.assertFalse(result["ok"], result)
        self.assertEqual(a._read_cursor("worker"), 0)
        self.assertEqual(a._inbox_entries("worker")[1]["text"], "question-pinned")
        a._scan_sidecars.side_effect = None
        with patch.object(com8.cc_peer, "deliver") as send:
            a._deliver_pending("worker")
            self.assertEqual([c.args[1] for c in send.call_args_list],
                             ["question-ordinary", "question-pinned"])

    def test_unmanaged_session_gap_allows_ordinary_mail_only_after_ack(self):
        a = self.app
        self.add("ordinary")
        a._write_cursor("worker", 0)
        first = self.pull(ack=False)
        self.assertEqual(first["messages"][0]["text"], "question-ordinary")
        self.assertEqual(a._read_cursor("worker"), 0)
        self.assertEqual(self.pull()["messages"], first["messages"])
        self.assertEqual(a._read_cursor("worker"), 1)

    def test_new_owner_does_not_lose_the_first_pull_to_a_previous_caller(self):
        a = self.app
        self.add("ordinary")
        def replace():
            a.identities["worker"] = dict(a.identities["worker"])
            return {}
        a._scan_sidecars.side_effect = replace
        result = self.pull()
        self.assertFalse(result["ok"], result)
        self.assertIn("changed ownership", result["err"])
        self.assertFalse(Path(a.cursor_path("worker")).exists())
        self.assertFalse(Path(a.earlier_path("worker")).exists())

    def test_pull_after_reclaim_only_acks_the_marker_and_following_mail(self):
        a = self.app
        self.add("stale", "old")
        self.add("ordinary")
        a._write_cursor("worker", 0)
        first = self.pull(ack=False)
        self.assertNotIn("question-stale", json.dumps(first))
        self.assertEqual(first["messages"][0]["consult_state"], "quarantined")
        self.assertEqual(first["messages"][1]["text"], "question-ordinary")
        self.assertEqual(a._read_cursor("worker"), 0)
        self.assertEqual(self.pull()["messages"], first["messages"])
        self.assertEqual(a._read_cursor("worker"), 2)

    def test_torn_native_question_is_never_replayed_as_plain_text(self):
        a = self.app
        self.add("private", self.route)
        path = Path(a.inbox_path("worker"))
        torn = path.read_text()[:-3]
        path.write_text(torn)
        self.add("ordinary")
        a._write_cursor("worker", 0)
        pulled = self.pull(ack=False)
        self.assertNotIn("question-private", json.dumps(pulled))
        self.assertEqual(pulled["messages"][1]["text"], "question-ordinary")
        self.assertEqual(a._read_cursor("worker"), 0)
        record = pulled["messages"][0]
        archive = path.parent / "quarantine" / record["archive"]
        self.assertEqual(archive.read_text(), torn + "\n")
        self.activate()
        with patch.object(com8.cc_peer, "deliver") as send:
            a._deliver_pending("worker")
            self.assertEqual([c.args[1] for c in send.call_args_list], ["question-ordinary"])
        self.assertEqual(a._read_cursor("worker"), 2)

    def test_relay_skips_a_write_cut_off_before_the_pin(self):
        a = self.app
        self.add("private", self.route)
        path = Path(a.inbox_path("worker"))
        path.write_text(path.read_text().split(', "consult_route"')[0])
        self.assertNotIn("consult_route", path.read_text())
        self.add("ordinary")
        ent = a.identities["worker"]
        ent.update(seat="%7", seat_relay=True, relay_pane={"seat": "%7"})
        a._seat.state.return_value = "idle"
        a._seat.send.return_value = {"ok": True, "sent": True, "enter_acknowledged": True,
                                     "screen_changed": True, "delivery_verified": False}
        a._deliver_via_seat("worker", ent, a._inbox_lines("worker"), 0)
        a._seat.send.assert_called_once()
        self.assertIn("question-ordinary", a._seat.send.call_args.args[1])
        self.assertNotIn("question-private", a._seat.send.call_args.args[1])
        self.assertEqual(a._read_cursor("worker"), 2)

    def test_later_verified_question_drains_once_past_stale_consult(self):
        a = self.app
        self.add("stale", "old")
        self.activate()
        self.add("current", self.route)
        with patch.object(com8.cc_peer, "deliver") as send:
            a._deliver_pending("worker")
            a._deliver_pending("worker")
            self.assertEqual([c.args[:2] for c in send.call_args_list], [("/fixture/new.sock", "question-current")])
        self.assertEqual(a._read_cursor("worker"), 2)
        entries = a._inbox_entries("worker")
        self.assertEqual([e["msg_id"] for e in entries], ["stale", "current"])
        self.assertEqual(entries[0]["consult_state"], "quarantined")
        path = Path(a.mail_dir("worker")) / "quarantine" / entries[0]["consult_archive"]
        self.assertEqual(json.loads(path.read_text())["text"], "question-stale")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("question-stale", Path(a.inbox_path("worker")).read_text())

    def test_absent_or_blocked_recipient_holds_the_original(self):
        a = self.app
        self.activate()
        self.add("stale", "old")
        self.add("current", self.route)
        with patch.object(com8.cc_peer, "deliver") as send:
            a._seat.claude_composer.return_value = "blocked"
            a._deliver_pending("worker")
            a._seat.claude_composer.return_value = "ready"
            a._scan_sidecars.return_value = {}
            a._deliver_pending("worker")
            send.assert_not_called()
            self.assertEqual(a._read_cursor("worker"), 0)
            self.assertEqual(a._inbox_entries("worker")[0]["text"], "question-stale")
            self.assertIn("managed native route", a._pull_refusal("worker"))
            self.activate()
            a._deliver_pending("worker")
            send.assert_called_once()

    def test_interrupted_archive_and_cursor_are_retryable(self):
        a = self.app
        self.activate()
        self.add("stale", "old")
        self.add("current", self.route)
        with patch.object(com8.cc_peer, "deliver") as send:
            with patch.object(com8.os, "replace", side_effect=OSError("archive unavailable")):
                a._deliver_pending("worker")
            self.assertEqual(a._read_cursor("worker"), 0)
            self.assertEqual(a._inbox_entries("worker")[0]["text"], "question-stale")
            with patch.object(a, "_write_cursor", side_effect=OSError("cursor unavailable")):
                a._deliver_pending("worker")
            self.assertEqual(a._read_cursor("worker"), 0)
            self.assertEqual(a._inbox_entries("worker")[0]["consult_state"], "quarantined")
            send.assert_not_called()
            a._deliver_pending("worker")
            send.assert_called_once()
        self.assertEqual(len(list((Path(a.mail_dir("worker")) / "quarantine").iterdir())), 1)
        self.assertEqual(a._read_cursor("worker"), 2)

    def test_socket_failure_and_concurrent_append_preserve_order(self):
        a = self.app
        self.activate()
        self.add("first")
        self.add("stale", "old")
        self.add("current", self.route)
        def ready(_):
            self.add("late")
            a._seat.claude_composer.side_effect = None
            return "ready"
        a._seat.claude_composer.side_effect = ready
        with patch.object(com8.cc_peer, "deliver", side_effect=[None, OSError("gone"), None, None]) as send:
            a._deliver_pending("worker")
            self.assertEqual(a._read_cursor("worker"), 2)
            a._deliver_pending("worker")
            self.assertEqual([c.args[1] for c in send.call_args_list],
                             ["question-first", "question-current", "question-current", "question-late"])
        self.assertEqual(a._read_cursor("worker"), 4)

    def test_changed_route_during_send_reports_quarantine_even_with_later_mail(self):
        a = self.app
        self.activate()
        drain = a._deliver_pending
        def changed(name):
            self.rec["sessionId"] = "third"
            self.route = a._claude_route_id(self.rec)
            self.activate()
            drain(name)
            self.add("late")
        with patch.object(a, "_deliver_pending", side_effect=changed), patch.object(com8.cc_peer, "deliver") as send:
            result = a._do_send("worker", "question", "consultant", consult_route=self.route)
            send.assert_not_called()
        self.assertFalse(result["ok"], result)
        self.assertIn("quarantined", result["err"])
        self.assertEqual(a._read_cursor("worker"), 1)

    def test_wait_and_pull_after_reclaim_withhold_question_and_keep_ordinary_mail(self):
        a = self.app
        self.add("anchor")
        self.add("stale", "old")
        self.add("ordinary")
        a._write_cursor("worker", 1)
        result = a._do_wait("worker", 0, after_msg_id="anchor")
        self.assertEqual([e["msg_id"] for e in result["messages"]], ["ordinary"])
        for _ in range(2):  # no ACK, then retry
            batch, upto = a._pull_batch("worker", a._inbox_lines("worker"), 1)
            self.assertEqual((batch[0]["consult_state"], batch[1]["text"], upto),
                             ("quarantined", "question-ordinary", 3))
            self.assertNotIn("question-stale", json.dumps(batch))
            self.assertNotIn("question-stale", Path(a.inbox_path("worker")).read_text())
            self.assertEqual(a._read_cursor("worker"), 1)

    def test_new_relay_cannot_type_native_question_or_obstruct_other_mail(self):
        a = self.app
        self.add("stale", "old")
        self.add("ordinary")
        ent = a.identities["worker"]
        ent.update(seat="%7", seat_relay=True, relay_pane={"seat": "%7"})
        a._seat.state.return_value = "idle"
        a._seat.send.return_value = {"ok": True, "sent": True, "enter_acknowledged": True,
                                     "screen_changed": True, "delivery_verified": False}
        a._deliver_via_seat("worker", ent, a._inbox_lines("worker"), 0)
        a._seat.send.assert_called_once()
        self.assertIn("question-ordinary", a._seat.send.call_args.args[1])
        self.assertEqual(a._read_cursor("worker"), 2)

    def test_codex_consult_requires_expected_reply_for_new_and_reused_seats(self):
        a = self.app
        seat = {"ok": True, "seat": "%2", "pane_pid": 310,
                "tmux_server": {"pid": 300, "socket_path": "/fixture/tmux"}}
        a._seat.server.return_value = seat["tmux_server"]
        a._seat._field.return_value = "310"
        def spawn(*args, **kwargs):
            a.identities["worker"] = {"kind": "local", "seat": "%2", "sock": "/fixture/worker",
                                      "supervision": dict(seat, cli="codex", cmd="codex")}
            return seat
        a._do_spawn = Mock(side_effect=spawn)
        del a.identities["worker"]
        def on_delivery(name):
            if name != "worker":
                return
            token = a._inbox_entries(name)[-1]["text"].split("com8 reply ")[1].split()[0]
            a._do_send("consultant", "unrelated update", "other")
            a._do_send("consultant", "working", "worker")
            a._do_reply(token, "other answer", "other")
            a._do_reply(token.split("~")[1], "bare correlation", "worker")
            a._do_reply(token.replace("consultant@", "other@"), "wrong asker", "worker")
            a._do_reply(token, "requested answer", "worker")
        a._deliver_pending = Mock(side_effect=on_delivery)
        natural = a._resolve_ask_natural = Mock(wraps=a._resolve_ask_natural)
        for reused in (False, True):
            with self.subTest(reused=reused):
                result = a._do_consult("worker", "codex", "question", 1, cli="codex", builtin=True)
                self.assertEqual(result.get("reply"), "requested answer", result)
                self.assertEqual((result["reused"], result["from"]), (reused, "worker"))
        self.assertEqual(len(a._inbox_entries("consultant")), 8)
        self.assertNotIn("worker", [call.args[0] for call in natural.call_args_list])
        a._do_spawn.assert_called_once()


if __name__ == "__main__":
    unittest.main()
