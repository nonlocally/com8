#!/usr/bin/env python3
"""Exercise ask/reply and link dispatch in memory. No daemon, sockets or provider."""
from collections import defaultdict
import contextlib
import io
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import com8


def fixture(device="home"):
    def store(name, row):
        app.mail[name].append(row)
        return True

    app = com8.Com8.__new__(com8.Com8)
    app.device = device
    app.mu = threading.RLock()
    app.mail_mu = threading.Lock()
    app.pending_mu = threading.Lock()
    app.pending, app.pending_by_asker = {}, {}
    app.identities = {name: {"kind": "local"} for name in ("alice", "bob", "eve")}
    app.links = {"east": {}, "west": {}, "lab": {"kind": "fleet"}}
    app.grants_mu = threading.Lock()
    app.grant_fp, app.seen_dev = {}, {}
    app._is_granted = app._human_granted = Mock(return_value=True)
    app._ensure_proxy = app._deliver_pending = Mock()
    app._remember_dev_msg = lambda via, mid: app.seen_dev[via].add(mid)
    app._queue_out = Mock(side_effect=AssertionError("unexpected outbound envelope"))
    app.mail = defaultdict(list)
    app._inbox_lines = lambda name: app.mail[name]
    app._read_cursor = lambda name: 0
    app._store = store
    return app


def token(row):
    return row["text"].split("com8 reply ")[1].split()[0]


def receive(app, via, env):
    # Link handling would start an asynchronous wake after the durable store.
    with patch.object(com8.threading, "Thread"):
        return app._recv_envelope(via, env)


def reply(app, via, corr, text, sender="bob", to="alice"):
    env = {"v": 1, "kind": "r", "msg_id": uuid.uuid4().hex, "to": to,
           "from": sender, "corr": corr, "text": text}
    return receive(app, via, env)


class StrictAsk(unittest.TestCase):
    def setUp(self):
        self.app = fixture()

    def tearDown(self):
        self.assertEqual(self.app.pending, {})
        self.assertFalse(any(self.app.pending_by_asker.values()))

    def ask(self, target="bob", *, strict=True):
        return self.app.op({"op": "ask-strict" if strict else "ask", "to": target,
                            "from": "alice", "text": "question", "timeout": .05})

    def on_question(self, answer):
        store = self.app._store

        def dispatch(name, row):
            stored = store(name, row)
            if name == "bob":
                answer(token(row))
            return stored

        self.app._store = dispatch

    def test_whole_local_token_declared_sender_and_nonblank_answer(self):
        app = self.app

        def answer(full):
            corr = full.split("~")[1]
            for bad in (corr, "alice~" + corr, "eve@home~" + corr, full + "x"):
                self.assertFalse(app._do_reply(bad, "other", "bob")["resolved"])
            for sender, body in (("", "absent"), ("eve", "different"), ("bob", " \t"), ("bob", 4)):
                self.assertFalse(app._do_reply(full, body, sender)["resolved"])
            self.assertTrue(reply(app, "east", corr, "same name on a link")["ok"])
            self.assertFalse(app._resolve_ask_natural("alice", "plain mail", "bob"))
            self.assertTrue(app._do_reply(full, "first", "bob")["resolved"])
            self.assertFalse(app._do_reply(full, "second", "bob")["resolved"])

        self.on_question(answer)
        result = self.ask("bob@home")
        self.assertEqual((result["reply"], result["from"], result["reply_mode"]), ("first", "bob", "explicit"))
        self.assertTrue(result["strict"])
        self.assertIs(result["correlated"], True)
        self.assertEqual(result["target"], "bob@home")
        self.assertIsNone(result["via"])
        self.assertEqual(app.mail["alice"][-1]["text"], "second")

    def test_interleaved_asks_isolate_the_legacy_fifo(self):
        app = self.app
        answers, tokens = {}, []

        def answer(full):
            tokens.append(full)
            if len(tokens) == 1:
                answers["second"] = self.ask()
            elif len(tokens) == 2:
                answers["legacy"] = self.ask(strict=False)
            else:
                self.assertTrue(app._do_send("alice", "natural", "eve")["ok"])
                self.assertTrue(app._do_reply(tokens[1], "second", "bob")["resolved"])
                self.assertTrue(app._do_reply(tokens[0], "first", "bob")["resolved"])

        self.on_question(answer)
        answers["first"] = self.ask()
        for i, key in enumerate(("first", "second", "legacy")):
            self.assertEqual(answers[key]["corr"], tokens[i].split("~")[1])
            self.assertIs(answers[key]["strict"], i < 2)
            self.assertIs(answers[key]["correlated"], i < 2)
            self.assertEqual(answers[key]["reply"], key if i < 2 else "natural")
            self.assertEqual(answers[key]["reply_mode"], "explicit" if i < 2 else "natural")

    def test_natural_reply_skips_finished_or_expired_slots_before_cleanup(self):
        app = self.app
        for head in ("natural", "explicit", "expired"):
            with self.subTest(head=head), patch.object(com8.time, "monotonic", return_value=100) as clock:
                first = app._register_ask("first", "alice", "bob", 101)
                strict = app._register_ask("strict", "alice", "bob", 110, explicit=True)
                second = app._register_ask("second", "alice", "bob", 110)
                third = app._register_ask("third", "alice", "bob", 110)
                try:
                    if head == "expired":
                        clock.return_value = 101
                    elif head == "explicit":
                        self.assertTrue(app._do_reply("first", "one", "bob")["resolved"])
                    else:
                        self.assertTrue(app._resolve_ask_natural("alice", "one", "bob"))
                    # No waiter has dropped its slot yet. Each message can fill only one.
                    self.assertTrue(app._resolve_ask_natural("alice", "two", "eve@east", via="east"))
                    self.assertEqual((second["reply"], second["from"], second["via"]), ("two", "eve@east", "east"))
                    self.assertEqual((second["reply_mode"], second["correlated"]), ("natural", False))
                    self.assertFalse(third["ev"].is_set())
                    self.assertTrue(app._resolve_ask_natural("alice", "three", "bob"))
                    self.assertFalse(app._resolve_ask_natural("alice", "extra", "bob"))
                    self.assertEqual(first["reply"], None if head == "expired" else "one")
                    self.assertEqual((second["reply"], third["reply"]), ("two", "three"))
                    self.assertFalse(strict["ev"].is_set())
                finally:
                    for corr in ("first", "strict", "second", "third"):
                        app._drop_ask(corr)

    def test_legacy_bare_correlation_still_resolves(self):
        self.on_question(lambda full: self.app._do_reply(full.split("~")[1], "old client", ""))
        result = self.ask(strict=False)
        self.assertEqual((result["reply"], result["reply_mode"], result["strict"]),
                         ("old client", "explicit", False))
        self.assertIs(result["correlated"], False)

    def test_ordinary_asks_report_matching_and_unmatched_declared_senders(self):
        self.on_question(lambda full: self.app._do_reply(full, "explicit answer", sender))
        for sender in ("eve", "bob"):
            result = self.ask(strict=False)
            self.assertIs(result["strict"], False)
            self.assertIs(result["correlated"], sender == "bob")
            self.assertEqual((result["reply_mode"], result["from"]), ("explicit", sender))

    def test_self_qualified_strict_target_never_follows_a_proxy(self):
        app = self.app
        app.identities["bob"] = {"kind": "proxy", "home": "east"}
        for device in ("home", "Home"):
            app.device = device
            self.assertIn("send failed", self.ask("bob@" + device)["err"])
        app._queue_out.assert_not_called()
        self.assertFalse(app.mail)

    def test_ordinary_proxy_fallback_does_not_certify_an_explicit_local_address(self):
        app = self.app
        app.identities["bob"] = {"kind": "proxy", "home": "east"}
        app._queue_out = lambda dev, env: reply(app, dev, token(env).split("~")[1], "proxy answer")
        result = self.ask("bob@home", strict=False)
        self.assertEqual((result["reply"], result["via"]), ("proxy answer", "east"))
        self.assertIs(result["correlated"], False)

    def test_actual_arrival_link_and_asker_match_dispatch_including_bare_proxy(self):
        app = self.app

        def route(device, env):
            self.assertEqual(device, "east")
            app.identities["bob"] = {"kind": "proxy", "home": "west"}
            full = token(env)
            corr = full.split("~")[1]
            self.assertFalse(app._do_reply(full, "local", "bob")["resolved"])
            self.assertTrue(reply(app, "west", corr, "different link")["ok"])
            self.assertTrue(reply(app, "east", corr, "different asker", to="eve")["ok"])
            self.assertTrue(reply(app, "east", corr, "other sender", sender="eve")["ok"])
            self.assertTrue(reply(app, "east", corr, "  ")["ok"])
            self.assertTrue(reply(app, "east", corr, "right")["ok"])

        app._queue_out = route
        for target in ("bob@east", "bob"):
            if target == "bob":
                app.identities["bob"] = {"kind": "proxy", "home": "east"}
            result = self.ask(target)
            self.assertEqual((result["reply"], result["from"], result["via"]), ("right", "bob", "east"))
            self.assertIs(result["correlated"], True)
            self.assertEqual(result["target"], target)

    def test_plain_link_mail_is_retained_and_only_resolves_legacy_asks(self):
        app = self.app

        def route(device, env):
            incoming = {"v": 1, "kind": "m", "msg_id": uuid.uuid4().hex, "to": "alice",
                        "from": "bob", "text": "ordinary mail", "corr": token(env).split("~")[1]}
            self.assertTrue(receive(app, device, incoming)["ok"])

        app._queue_out = route
        result = self.ask("bob@east")
        self.assertEqual(result["err"], "timeout")
        self.assertTrue(reply(app, "east", result["corr"], "late answer")["ok"])
        self.assertEqual([m["text"] for m in app.mail["alice"]], ["ordinary mail", "late answer"])
        self.assertEqual(app.mail["alice"][-1]["corr"], result["corr"])
        legacy = self.ask("bob@east", strict=False)
        self.assertEqual((legacy["reply"], legacy["via"], legacy["reply_mode"]),
                         ("ordinary mail", "east", "natural"))

    def test_incoming_link_question_cannot_answer_an_ordinary_ask(self):
        home, peer = self.app, fixture("east")
        peer.links["home"] = {}

        def incoming(device, env):
            self.assertEqual(device, "home")
            self.assertTrue(receive(home, "east", env)["ok"])
            self.assertTrue(home._do_reply(token(env), "peer answer", "alice")["ok"])

        def answer(_):
            other = peer.op({"op": op, "to": "alice@home", "from": "bob",
                             "text": "separate question", "timeout": .05})
            self.assertEqual(other["reply"], "peer answer")
            self.assertTrue(home._do_send("alice", "local answer", "bob")["ok"])

        home._queue_out = lambda device, env: receive(peer, "home", env)
        peer._queue_out = Mock(side_effect=incoming)
        self.on_question(answer)
        for op in ("ask", "ask-strict"):
            with self.subTest(op=op):
                result = self.ask(strict=False)
                self.assertTrue(home.mail["alice"][-2]["text"].startswith("separate question"))
                self.assertEqual((result["reply"], result["reply_mode"], result["via"]),
                                 ("local answer", "natural", None))
                self.assertIs(peer._queue_out.call_args.args[1].get("is_question"), True)

    def test_fleet_token_rewrite_and_qualified_attribution(self):
        home, peer = self.app, fixture("far")
        peer.links["origin"] = {"kind": "fleet"}

        def return_reply(device, env):
            self.assertEqual(device, "origin")
            self.assertTrue(receive(home, "lab", env)["ok"])

        def route(device, env):
            self.assertEqual(device, "lab")
            self.assertTrue(receive(peer, "origin", env)["ok"])
            full = token(peer.mail["bob"][-1])
            self.assertTrue(full.startswith("alice@origin~"))
            self.assertTrue(peer._do_reply(full, "fleet answer", "bob")["ok"])

        peer._queue_out = return_reply
        home._queue_out = route
        for device in ("home", "Home"):
            home.device = device
            result = self.ask("bob@lab")
            self.assertEqual((result["reply"], result["from"], result["via"]), ("fleet answer", "bob@lab", "lab"))
            self.assertEqual(home.mail["alice"][-1]["corr"], result["corr"])

        def plain_answer(device, env):
            self.assertEqual(device, "lab")
            self.assertTrue(receive(peer, "origin", env)["ok"])
            self.assertTrue(peer._do_send("alice@origin", "plain answer", "bob")["ok"])

        home._queue_out = plain_answer
        natural = self.ask("bob@lab", strict=False)
        self.assertEqual((natural["reply"], natural["reply_mode"], natural["via"]),
                         ("plain answer", "natural", "lab"))
        self.assertEqual(natural["from"], result["from"])
        self.assertEqual(natural["from"], home.mail["alice"][-1]["from_name"])

    def test_mixed_case_local_device_keeps_its_exact_return_token(self):
        app = self.app
        app.device = "Home"

        def answer(full):
            self.assertTrue(full.startswith("alice@Home~"))
            self.assertTrue(app._do_reply(full, "answer", "bob")["resolved"])

        self.on_question(answer)
        for target in ("bob", "bob@Home"):
            result = self.ask(target)
            self.assertEqual((result["reply"], result["via"]), ("answer", None))

    def test_strict_rejects_unaddressable_return_tokens_before_dispatch(self):
        for device, target in (("Home", "bob@east"), ("with space", "bob@lab"), ("x~y", "bob")):
            self.app.device = device
            self.assertIn("strict reply address", self.ask(target)["err"])
        self.app._queue_out.assert_not_called()
        self.assertFalse(self.app.mail)

    def test_legacy_unknown_sender_is_ambiguous_for_strict_remote_asks(self):
        app = self.app
        app.identities["unknown"] = {"kind": "proxy", "home": "east"}
        for target in ("unknown@east", "unknown@lab", "unknown"):
            self.assertIn("cannot target unknown", self.ask(target)["err"])
        app._queue_out.assert_not_called()

        def route(device, env):
            corr = token(env).split("~")[1]
            for sender in ("unknown", None, "", "invalid sender"):
                self.assertTrue(reply(app, device, corr, "substituted", sender=sender)["ok"])
            self.assertTrue(reply(app, device, corr, "declared")["ok"])

        app._queue_out = route
        self.assertEqual(self.ask("bob@east")["reply"], "declared")
        self.assertEqual(self.ask("unknown@east", strict=False)["reply"], "substituted")

    def test_reply_after_deadline_before_slot_removal_is_only_stored(self):
        app = self.app
        drop = app._drop_ask

        def reply_before_drop(corr):
            full = token(app.mail["bob"][0])
            self.assertFalse(app._do_reply(full, "last instant", "bob")["resolved"])
            return drop(corr)

        app._drop_ask = reply_before_drop
        result = self.ask()
        self.assertEqual(result["err"], "timeout")
        self.assertEqual(app.mail["alice"][-1]["corr"], result["corr"])

    def test_slow_dispatch_does_not_extend_the_reply_deadline(self):
        app = self.app
        with patch.object(com8.time, "monotonic", return_value=100) as clock:
            def answer(full):
                clock.return_value = 101
                self.assertFalse(app._do_reply(full, "too late", "bob")["resolved"])
            self.on_question(answer)
            result = self.ask()
        self.assertEqual((result["err"], result["waited"]), ("timeout", 1))
        self.assertEqual(app.mail["alice"][-1]["corr"], result["corr"])

    def test_invalid_timeout_never_dispatches_or_falls_back_to_default(self):
        for seconds in (0, -1, "NaN", "Inf", "oops", None, True, 1e20):
            for op in ("ask", "ask-strict"):
                result = self.app.op({"op": op, "to": "bob", "from": "alice",
                                      "text": "no dispatch", "timeout": seconds})
                self.assertEqual(result, {"ok": False, "err": "invalid ask timeout"})
            out = io.StringIO()
            with patch.object(com8, "_call") as request, contextlib.redirect_stdout(out):
                code = com8.cli_call(["ask", "--strict", "bob", "--timeout", str(seconds),
                                      "--json", "--", "no dispatch"])
            request.assert_not_called()
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out.getvalue()), result)
        self.assertFalse(self.app.mail)

    def test_timeout_and_send_failure_clear_slots_but_keep_late_mail(self):
        app = self.app
        self.assertIn("send failed", self.ask("unclaimed")["err"])
        failed = self.ask()
        self.assertEqual(failed["err"], "timeout")
        late = app._do_reply(token(app.mail["bob"][0]), "late", "bob")
        self.assertFalse(late["resolved"])
        self.assertEqual(app.mail["alice"][-1]["corr"], failed["corr"])
        self.assertEqual(app.mail["alice"][-1]["text"], "late")
        app._store = Mock(side_effect=OSError("write failed"))
        with self.assertRaises(OSError):
            self.ask()

    def test_cli_refuses_malformed_options_before_sending(self):
        for flags in (["--strict", "--timeout"], ["--strict", "--timeout=0"],
                      ["--strict=true"], ["--strict=false"], ["--json=1"],
                      ["--from=alice"], ["--timeout=7"],
                      ["--from"], ["--from", ""], ["--from", "--strict"],
                      ["--timeout", "--strict"], ["--timeout", "0", "--timeout", "5"]):
            out = io.StringIO()
            with self.subTest(flags=flags), patch.object(com8, "_call", return_value={"ok": True}) as request, \
                    contextlib.redirect_stdout(out):
                code = com8.cli_call(["ask", "bob", "--from", "alice", "--json", *flags, "--", "question"])
                request.assert_not_called()
                self.assertEqual(code, 1)
                self.assertFalse(json.loads(out.getvalue())["ok"])

    def test_cli_literal_options_are_question_text_even_when_target_follows_boundary(self):
        literal = ["--timeout", "--timeout=0", "--strict=true", "--from", "--json", "--"]
        for args in (["bob", "--", *literal], ["--", "bob", *literal]):
            with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()), \
                    patch.object(com8, "_call", return_value={"ok": True}) as request:
                code = com8.cli_call(["ask", "--from", "alice", "--timeout", "7", "--json", *args])
                self.assertEqual(code, 0)
                request.assert_called_once_with({"op": "ask", "to": "bob", "text": " ".join(literal),
                                                 "from": "alice", "timeout": 7}, timeout=22)

    def test_named_strict_command_checks_the_daemons_device_for_qualified_targets(self):
        for target, via, ok in (("bob@Home", None, True), ("bob@east", "east", True),
                                ("bob@Home", "east", False), ("bob@east", None, False),
                                ("bob@east", "west", False)):
            with self.subTest(target=target, via=via), contextlib.redirect_stdout(io.StringIO()) as out, \
                    patch.object(com8, "_call", side_effect=[
                        {"ok": True, "device": "Home"}, {"ok": True, "via": via}]) as send:
                status = com8.cli_call(["ask-strict", "--json", "--", target, "question"])
                self.assertEqual([c.args[0]["op"] for c in send.call_args_list], ["user", "ask-strict"])
                result = json.loads(out.getvalue())
                self.assertEqual((status, result["ok"]), (int(not ok), ok))
                if ok:
                    self.assertEqual(result["local_device"], "Home")
        for refusal in ({"ok": False}, {"ok": True, "device": ""}):
            with patch.object(com8, "_call", return_value=refusal) as call, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(com8.cli_call(["ask-strict", "bob@east", "--json", "--", "question"]), 1)
                call.assert_called_once_with({"op": "user"})

    def test_cli_does_not_retry_on_an_older_daemon_or_parse_literal_flags(self):
        for command, op in ((["ask-strict"], "ask-strict"), (["ask", "--strict"], "ask-strict"), (["ask"], "ask")):
            denied = {"ok": False, "err": "unknown op: " + op}
            out = io.StringIO()
            with patch.object(com8, "_call", return_value=denied) as request, contextlib.redirect_stdout(out):
                code = com8.cli_call([*command, "bob", "--from", "alice", "--json", "--", "--strict"])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out.getvalue()), denied)
            request.assert_called_once()
            req = request.call_args.args[0]
            self.assertEqual((req["op"], req["to"], req["text"]), (op, "bob", "--strict"))


if __name__ == "__main__":
    unittest.main()
