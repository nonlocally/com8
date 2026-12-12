"""Run offline. No provider, server, account, home or network access needed."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import codex_reader as s

THREAD = "11111111-1111-7111-8111-111111111111"
TEXT = "[communicate bus message unique]\nβ\n"
TARGET = s.Target("submission-b", s.digest(TEXT.encode()), "client-b")


def parts(text):
    return [{"type": "text", "text": text}]


class MockReader:
    def __init__(self):
        self.calls = []
        self.meta = dict(id=THREAD, status=dict(type="active", activeFlags=[]))
        self.queue = [dict(id=TARGET.submission, input=parts(TEXT), clientUserMessageId=TARGET.client)]
        self.turn = dict(id="turn-a", status="inProgress")
        self.input = dict(type="userMessage", clientId="client-a", content=parts("prior"))

    def __call__(self, method, fields):
        self.calls.append((method, fields))
        if fields["threadId"] != THREAD:
            raise AssertionError("different thread requested")
        if method == "thread/read" and fields["includeTurns"] is False:
            return dict(thread=self.meta)
        if method == "thread/queue/list" and fields["limit"] == 1:
            index = int(fields.get("cursor") or "0")
            return dict(data=self.queue[index:index+1],
                        nextCursor=str(index+1) if index+1 < len(self.queue) else None)
        if method == "thread/turns/list" and fields["limit"] == 4:
            return dict(data=[self.turn])
        if method == "thread/items/list" and fields["limit"] == 1 and fields["turnId"] == self.turn["id"]:
            return dict(data=[dict(turnId=self.turn["id"], item=self.input)])
        raise AssertionError("unexpected operation")

    def advance(self):
        self.queue.clear()
        self.input.update(content=parts(TEXT), clientId=TARGET.client)
        self.turn["id"] = "turn-b"


class Observe(unittest.TestCase):
    def test_private_link_kept_or_replaced(self):
        path = Mock()
        endpoint = path.resolve.return_value
        same = SimpleNamespace(st_dev=3, st_ino=5, st_uid=s.os.getuid())
        changed = SimpleNamespace(st_dev=3, st_ino=6, st_uid=s.os.getuid())
        path.lstat.return_value = endpoint.stat.return_value = path.stat.return_value = same
        with patch.object(s, "reader", return_value=nullcontext(MockReader())) as connect:
            self.assertEqual(s.inspect_reader(path, THREAD).state, "active")
            connect.assert_called_once_with(endpoint, None)
            path.stat.return_value = changed
            self.assertIsNone(s.inspect_reader(path, THREAD))
            path.lstat.side_effect = FileNotFoundError()
            self.assertIsNone(s.inspect_reader(path, THREAD))
            self.assertEqual(connect.call_count, 2)

    def test_pending_then_in_progress_then_finished(self):
        r = MockReader()
        r.queue.insert(0, dict(id="unrelated", input=parts("other"), clientUserMessageId="other"))
        self.assertEqual(s.observe(r, THREAD).match(TARGET), ("pending", TARGET.client, 1))
        self.assertEqual({m for m, _ in r.calls}, s.READS)
        r.advance()
        r.meta["status"]["activeFlags"] = ["waitingOnApproval"]
        active = s.observe(r, THREAD)
        self.assertEqual(active.match(TARGET), ("inProgress", TARGET.client, None))
        self.assertEqual(active.flags, ("waitingOnApproval",))
        r.turn["status"] = "completed"
        r.meta["status"] = dict(type="idle")
        self.assertEqual(s.observe(r, THREAD).match(TARGET._replace(client=None))[0], "completed")
        for status in ("interrupted", "failed"):
            r.turn["status"] = status
            self.assertEqual(s.observe(r, THREAD).match(TARGET)[0], status)

    def test_duplicate_frames_wrong_ids_and_wrong_bytes_are_inconclusive(self):
        r = MockReader()
        for wrong in (TARGET._replace(digest=s.digest(TEXT.rstrip().encode())),
                      TARGET._replace(client="other"), TARGET._replace(submission="other")):
            self.assertEqual(s.observe(r, THREAD).match(wrong)[0], "unknown")
        r.input["content"] = parts(TEXT)
        self.assertEqual(s.observe(r, THREAD).match(TARGET._replace(client=None))[0], "unknown")
        r.advance()
        r.input["content"] = parts(TEXT.rstrip())
        self.assertEqual(s.observe(r, THREAD).match(TARGET)[0], "unknown")
        r.input["clientId"] = "older"
        self.assertEqual(s.observe(r, THREAD).match(TARGET)[0], "unknown")

    def test_moving_or_conflicting_evidence(self):
        r = MockReader()

        def racing(method, fields):
            if len(r.calls) == 4:
                r.advance()
            return r(method, fields)

        self.assertIsNone(s.observe(racing, THREAD))
        r.meta["status"] = dict(type="idle")
        self.assertIsNone(s.observe(r, THREAD))
        r.turn["status"] = "completed"
        r.meta["id"] = "wrong"
        self.assertIsNone(s.observe(r, THREAD))
        r.meta["id"] = THREAD
        r.queue.append(dict(id="stale", input=parts(TEXT), clientUserMessageId=TARGET.client))
        self.assertIsNone(s.observe(r, THREAD))

    def test_missing_evidence_and_overflow(self):
        read = Mock(side_effect=TimeoutError())
        self.assertIsNone(s.observe(read, "latest"))
        read.assert_not_called()
        self.assertIsNone(s.observe(read, THREAD))
        bad = MockReader()
        bad.queue = [dict(id=str(i), input=parts("x"), clientUserMessageId=f"c{i}") for i in range(9)]
        self.assertIsNone(s.observe(bad, THREAD))
        self.assertEqual(len(bad.calls), 9)
        bad.queue.clear()
        bad.input["content"] = []
        self.assertIsNone(s.observe(bad, THREAD))
        bad.meta["status"] = dict(type="systemError")
        self.assertIsNone(s.observe(bad, THREAD))


class Correlation(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.scope = s.Scope(self.root, "local", "team", "worker", "message")
        self.record = dict(url="local", id="worker", kind="codex", codex_home=str(self.root / "provider"),
                           epoch=2, thread="thread", codex_resume_generation="first")
        self.save()
        self.row = dict(submission="submitted", digest="f"*64, at=1.0)
        self.lookup = Mock(return_value=self.row)
        self.pending = s.Sample("notLoaded", (), (("submitted", "client", self.row["digest"]),), ())
        self.watch = s.Observation()

    def save(self):
        path = self.root / "registrations.json"
        path.write_text(json.dumps({"entry": self.record}))
        path.chmod(0o600)

    def turn(self, client="client", key="turn", state="inProgress", text=None):
        return s.Sample("active" if state == "inProgress" else "idle", (), (),
                        ((key, state, client, text or self.row["digest"]),))

    def observe(self, snap):
        return self.watch.check(self.scope, self.lookup, lambda path, thread: snap)

    def test_stopped_never_proves_a_result(self):
        result = self.observe(None)
        self.assertEqual(result, dict(s.NONE, dispatch="queued"))
        self.assertEqual(self.lookup.call_count, 2)
        self.assertFalse((self.root / "provider").exists())

    def test_preserve_pending_client_and_active_turn(self):
        self.assertEqual(self.observe(self.pending)["match"], "submission")
        self.assertEqual(self.observe(self.turn())["assignment"], "inProgress")
        for snap in (self.turn("other"), self.turn(None), self.turn(key="changed"), self.turn(text="other")):
            self.assertEqual(self.observe(snap)["assignment"], "unknown")
        done = self.observe(self.turn(state="completed"))
        self.assertEqual(done["assignment"], "completed")
        self.assertEqual(done["reply"], "unchecked")
        self.assertEqual(self.observe(self.turn())["assignment"], "unknown")
        self.assertEqual(self.observe(self.pending)["assignment"], "unknown")

    def test_identical_content_does_not_confirm_identity(self):
        for client in (None, "client", "another"):
            for status in ("inProgress", "completed", "interrupted", "failed"):
                row = self.observe(self.turn(client=client, state=status))
                self.assertEqual((row["match"], row["assignment"], row["observed_turn"]),
                                 ("content_only", "unknown", status))
        amb = s.Sample("idle", (), (), (("a", "completed", "one", self.row["digest"]),
                                         ("b", "completed", "two", self.row["digest"])))
        self.assertEqual(self.observe(amb)["match"], "none")

    def test_wrong_message_target_or_unavailable_dispatch(self):
        inspect = Mock(side_effect=AssertionError("unexpected socket read"))
        none = Mock(return_value=None)
        for scope in (self.scope._replace(hub="wrong"), self.scope._replace(recipient="wrong")):
            self.assertEqual(self.watch.check(scope, self.lookup, inspect), s.NONE)
        self.lookup.assert_not_called()
        self.assertEqual(self.watch.check(self.scope, none, inspect), s.NONE)

    def test_changed_outcome_during_read(self):
        for other in (None, dict(self.row, at=4), dict(self.row, digest="a"*64),
                      dict(self.row, submission="different")):
            self.lookup.side_effect = [self.row, other]
            self.assertEqual(self.observe(self.pending), s.NONE)
            self.assertIsNone(self.watch.client)

    def test_renewed_registration_during_observation(self):
        def change(path, thread):
            self.assertEqual(path, self.root / "provider/app-server-control/app-server-control.sock")
            self.assertEqual(thread, "thread")
            self.record["codex_resume_generation"] = "second"
            self.save()
            return self.pending

        self.assertEqual(self.watch.check(self.scope, self.lookup, change), s.NONE)
        self.assertIsNone(self.watch.bound)

    def test_stale_follow_up_does_not_connect(self):
        self.observe(self.pending)
        self.record["epoch"] += 1
        self.save()
        inspect = Mock(side_effect=AssertionError("unexpected socket read"))
        self.assertEqual(self.watch.check(self.scope, self.lookup, inspect), s.NONE)
        inspect.assert_not_called()

    def test_public_or_aliased_registration_is_ignored(self):
        path = self.root / "registrations.json"
        path.chmod(0o644)
        self.assertEqual(self.observe(self.pending), s.NONE)
        path.chmod(0o600)
        other = path.rename(self.root / "other")
        path.symlink_to(other)
        self.assertEqual(self.observe(self.pending), s.NONE)
        self.lookup.assert_not_called()

    def test_wait_stops_on_unknown_complete_or_waiting(self):
        pending = dict(s.NONE, assignment="pending", waiting=[])
        for end in (s.NONE.copy(), dict(s.NONE, assignment="completed"),
                    dict(pending, waiting=["waitingOnUserInput"])):
            with patch.object(s.Observation, "check", side_effect=[pending, end]) as calls, \
                    patch.object(s.time, "sleep") as pause:
                self.assertEqual(s.status(self.scope, self.lookup, 15), end)
                self.assertEqual(calls.call_count, 2)
                pause.assert_called_once()
        with patch.object(s.Observation, "check", return_value=pending) as calls:
            self.assertEqual(s.status(self.scope, self.lookup), pending)
            calls.assert_called_once()

    def test_no_extra_observation_at_deadline(self):
        pending = dict(s.NONE, assignment="pending", waiting=[])
        with patch.object(s.Observation, "check", return_value=pending) as check, \
                patch.object(s.time, "sleep") as pause, \
                patch.object(s.time, "monotonic", side_effect=(0, 0, .01)):
            self.assertEqual(s.status(self.scope, self.lookup, .01), pending)
            check.assert_called_once()
            pause.assert_called_once_with(.01)


class Budget(unittest.TestCase):
    def test_slow_bytes_share_a_deadline(self):
        with patch.object(s.socket, "socket") as factory, \
                patch.object(s.time, "monotonic", side_effect=(0, 0, .01, .02, .06, .11)):
            sock = factory.return_value.__enter__.return_value
            sock.recv.return_value = b"a"
            with self.assertRaises(TimeoutError), s.reader("fixture", deadline=.1):
                self.fail("reader finished after expiry")
            self.assertEqual(sock.recv.call_count, 2)

    def test_large_id_from_local_reply_cannot_overflow_frame(self):
        accept = s.base64.b64encode(s.hashlib.sha1(
            s.base64.b64encode(b"x"*16) + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
        init = b'{"id":1,"result":{}}'
        with patch.object(s.socket, "socket") as factory, patch.object(s.os, "urandom", lambda n: b"x"*n):
            sock = factory.return_value.__enter__.return_value
            sock.recv.return_value = (b"HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: "
                                      + accept + b"\r\n\r\n" + bytes([129, len(init)]) + init)
            with s.reader("fixture") as read:
                with self.assertRaisesRegex(ValueError, "oversized control request"):
                    read("thread/items/list", {"turnId": "a"*65536})
                with self.assertRaisesRegex(ValueError, "read operations only"):
                    read("thread/resume", {})
            self.assertEqual(sock.sendall.call_count, 3)


class Passive(unittest.TestCase):
    def test_cli_does_not_initialize_state_or_return_identifiers(self):
        with TemporaryDirectory() as temp:
            home = Path(temp)
            env = dict(HOME=temp, COMM_STATE=str(home / "absent"), PATH=os.environ["PATH"],
                       COMMUNICATE_DATA=str(home / "none"), LANG="C")
            exe = ROOT / "bin/com8"
            hub = "https://example.invalid"
            for head in (["reader-status", "--hub", hub], ["--hub", hub, "reader-status"],
                         ["--hu", hub, "reader-status"], ["--hu=" + hub, "reader-status"],
                         ["--hub", hub, "--hub", hub, "reader-status"], ["--hub=" + hub, "reader-status"]):
                args = [exe, "bus", *head, "m_sensitive", "--bus", "private", "--target", "worker", "--json"]
                result = subprocess.run(args, env=env, cwd=temp, capture_output=True, timeout=10, check=True)
                self.assertEqual(json.loads(result.stdout), s.NONE)
                self.assertEqual(result.stderr, b"")
                self.assertFalse(list(home.iterdir()))
            for seconds in ("nan", "-1", "infinity"):
                failed = subprocess.run([*args, "--wait", seconds], env=env, cwd=temp,
                                        capture_output=True, timeout=10)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn(b"finite", failed.stderr)
                self.assertFalse(list(home.iterdir()))


if __name__ == "__main__":
    unittest.main()
