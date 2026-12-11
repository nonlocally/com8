#!/usr/bin/env python3
"""Built-in seat selectors use the caller's executable even with a stale daemon PATH."""
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import com8
import model_connections


class ProviderPathTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory(prefix="com8-path-", dir="/tmp")
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()
        self.bin = self.root / "caller's tools $PATH"
        self.bin.mkdir()

    def call(self, *args, overrides=None, response=None):
        out, err = io.StringIO(), io.StringIO()
        env = {"PATH": os.path.relpath(self.bin), **(overrides or {})}
        with patch.dict(os.environ, env, clear=True), patch.object(
                com8, "_call", return_value=response or {"ok": True}) as send:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = com8.cli_call([args[0], "--json", *args[1:]])
        self.assertFalse(err.getvalue(), err.getvalue())
        if send.called:
            send.assert_called_once()
        return rc, json.loads(out.getvalue()), send.call_args.args[0] if send.called else None

    def test_selectors_resolve_absolute_executable_and_quote_it(self):
        for cli in ("claude", "codex"):
            exe = self.bin / cli
            exe.touch(mode=0o700)
            for op in ("spawn", "fan", "consult"):
                with self.subTest(op=op, cli=cli):
                    rc, _, req = self.call(op, "worker", "--cli", cli)
                    self.assertEqual(rc, 0)
                    argv = shlex.split(req["cmd"])
                    self.assertEqual(argv[0], str(exe))
                    self.assertEqual(req["adopt"], cli == "claude")
                    expected = "consult-" + cli if op == "consult" else op + ("-verified" if cli == "claude" else "")
                    self.assertEqual(req["op"], expected)
                    self.assertEqual(req["name_arg"], "--name" if cli == "claude" else None)
                    if cli == "claude":
                        self.assertEqual(argv[1], "--settings")
                        self.assertEqual(json.loads(argv[2]), {"crossSessionInbound": "accept"})
                    else:
                        self.assertEqual(len(argv), 1)

    def test_missing_or_nonexecutable_provider_never_spawns(self):
        (self.bin / "codex").touch(mode=0o600)
        for cli in ("claude", "codex"):
            for op in ("spawn", "fan"):
                rc, out, req = self.call(op, "worker", "--cli", cli)
                self.assertEqual(rc, 1)
                self.assertIn("COM8_%s_CMD" % cli.upper(), out["err"])
                self.assertIsNone(req)

    def test_consult_can_reuse_without_an_installed_provider(self):
        for cli in ("claude", "codex"):
            rc, _, req = self.call("consult", "question", "--cli", cli,
                                   response={"ok": True, "reused": True, "reply": "answer"})
            self.assertEqual(rc, 0)
            self.assertEqual(req["cmd"], "")
            self.assertEqual(req["name"], "consult-" + cli)
            self.assertEqual(req["op"], "consult-" + cli)
            self.assertEqual(req["adopt"], cli == "claude")
            rc, out, _ = self.call("consult", "question", "--cli", cli,
                                   response={"ok": False, "err": "spawn needs a command (--cli or a command)"})
            self.assertEqual(rc, 1)
            self.assertIn(cli + " executable not found", out["err"])

    def test_old_daemon_cannot_fall_back_to_weaker_consultation(self):
        for cli in ("claude", "codex"):
            rc, out, req = self.call("consult", "question", "--cli", cli,
                                     response={"ok": False, "err": "unknown op: 'consult-" + cli + "'"})
            self.assertEqual(rc, 1)
            self.assertIn("upgrade", out["err"])
            self.assertEqual(req["op"], "consult-" + cli)

    def test_daemon_requires_matching_provider_and_selects_adoption(self):
        app = com8.Com8.__new__(com8.Com8)
        for cli in ("claude", "codex"):
            _, _, req = self.call("consult", "question", "--cli", cli)
            with patch.object(app, "_do_consult", return_value={"ok": True}) as consult:
                self.assertFalse(app.op(dict(req, cli="other"))["ok"])
                consult.assert_not_called()
                self.assertTrue(app.op(dict(req, adopt=cli != "claude"))["ok"])
                self.assertEqual(consult.call_args.kwargs["adopt"], cli == "claude")
                self.assertEqual(consult.call_args.kwargs["cli"], cli)

    def test_raw_consult_cannot_select_a_provider_namespace(self):
        for cli in ("claude", "codex"):
            rc, out, req = self.call("consult", "question", "--cli", cli, "--", "different-command")
            self.assertEqual(rc, 1)
            self.assertIn("raw command", out["err"])
            self.assertIsNone(req)

    def test_explicit_commands_and_model_connections_keep_their_launchers(self):
        for cli in ("claude", "codex"):
            override = "wrapper --settings '{\"crossSessionInbound\": \"accept\"}'"
            _, _, req = self.call("spawn", "worker", "--cli", cli,
                                  overrides={"COM8_%s_CMD" % cli.upper(): override})
            self.assertEqual(req["cmd"], override)
            self.assertEqual(req["op"], "spawn-verified" if cli == "claude" else "spawn")
            self.assertIsNone(req["name_arg"])
            _, _, req = self.call("spawn", "worker", "--cli", cli, "--", "custom --flag")
            self.assertEqual(req["cmd"], "custom --flag")
            self.assertEqual(req["op"], "spawn")
            self.assertIsNone(req["name_arg"])
            for op in ("spawn", "fan", "consult"):
                with patch.object(model_connections, "spawn_command", return_value="model-launcher"):
                    _, _, req = self.call(op, "worker", "--cli", cli, "--model-connection", "example")
                self.assertEqual(req["cmd"], "model-launcher")
                expected = "consult-" + cli if op == "consult" else op + ("-verified" if cli == "claude" else "")
                self.assertEqual(req["op"], expected)
                self.assertEqual(req["name_arg"], "-- --name" if cli == "claude" else None)

    def test_real_tmux_uses_callers_executable(self):
        tmux = shutil.which("tmux")
        self.assertIsNotNone(tmux, "UNQUALIFIED: tmux required")
        old = self.root / "old"
        old.mkdir()
        (old / "tmux").symlink_to(tmux)
        for directory in (old, self.bin):
            exe = directory / "codex"
            exe.write_text('#!/bin/sh\nprintf "%s\\n" "$0" "$(command -v codex)" > "$HOME/ran"\nexec /bin/cat\n')
            exe.chmod(0o700)
        server = "path-" + uuid.uuid4().hex[:12]
        env = dict(HOME=str(self.root), PATH=str(old) + ":/usr/bin:/bin", SHELL="/bin/sh",
                   COMM_STATE=str(self.root / "state"), COM8_SELF="path-fixture",
                   COM8_SOCK_DIR=str(self.root / "socks"), COM8_SESSIONS_DIR=str(self.root / "sessions"),
                   COM8_TMUX_SOCKET=server, COM8_SEAT_SESSION="owned", TMUX_TMPDIR=str(self.root))
        (self.root / "sessions").mkdir()
        cli = [sys.executable, "-B", str(ROOT / "lib/com8.py")]
        daemon = subprocess.Popen([*cli, "daemon"], cwd=self.root, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if (self.root / "state/com8/com8.sock").is_socket():
                    break
                time.sleep(.05)
            caller = {**env, "PATH": str(self.bin) + ":/usr/bin:/bin"}
            launch = subprocess.run([*cli, "call", "spawn", "worker", "--cli", "codex", "--json"],
                                    cwd=self.root, env=caller, capture_output=True, text=True, timeout=15)
            self.assertEqual(launch.returncode, 0, launch.stderr + launch.stdout)
            marker = self.root / "ran"
            for _ in range(100):
                if marker.is_file() and marker.stat().st_size:
                    break
                time.sleep(.05)
            self.assertEqual(marker.read_text().splitlines(), [str(self.bin / "codex"), str(old / "codex")])
        finally:
            daemon.terminate()
            daemon.wait(timeout=10)
            subprocess.run([tmux, "-L", server, "kill-server"], env=env, capture_output=True, timeout=5)


if __name__ == "__main__":
    unittest.main()
