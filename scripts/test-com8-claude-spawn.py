#!/usr/bin/env python3
"""Run the real Claude spawn selector and tmux driver against a private fake client."""
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid


SCRIPT = Path(__file__).resolve()
CLI = SCRIPT.parents[1] / "bin/com8"


def fake_claude():
    """Every scenario advertises one working socket, sometimes in another pane."""
    name = sys.argv[sys.argv.index("--name") + 1]
    if name not in ("composer", "trust", "exitmenu", "busy", "wrongpane") or Path.cwd() != Path.home():
        raise RuntimeError("unexpected fixture invocation")
    other = "--other" in sys.argv
    Path(name + (".other" if other else ".pane")).write_text(os.environ["TMUX_PANE"])
    if name == "wrongpane" and not other:
        # Advertise the matching name only AFTER spawn's collision check.
        # Our own pane has an empty composer but no session of its own.
        subprocess.run(["tmux", "-L", os.environ["COM8_TMUX_SOCKET"], "new-window",
                        "-d", "-t", "private", "-c", str(Path.home()),
                        sys.executable, str(SCRIPT), "--name", name, "--other"],
                       check=True, timeout=5)
        print("❯ \n  ? for shortcuts", flush=True)
        time.sleep(90)
        return
    path = str(Path.cwd() / (name + ".sock"))
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen()
        pid = os.getpid()
        record = dict(version="2.1.345", pid=pid, startedAt=int(time.time() * 1000),
                      name=name, messagingSocketPath=path, sessionId=str(uuid.uuid4()),
                      kind="interactive", status="idle")
        if name == "trust":
            screen = ("Do you trust the files in this folder?\n"
                      "❯ 1. Yes, I trust the files\n  2. No, exit\nEnter to confirm · Esc to cancel")
        elif name == "exitmenu":
            screen = ("Accessing workspace:\n❯ No, exit\n"
                      "   Yes, I trust this folder and its repository\n"
                      "enter to confirm · esc to cancel")
        elif name == "busy":
            screen = "Working…\nEsc to interrupt"
        else:
            screen = "❯ \n  ? for shortcuts"
        sidecar = Path(os.environ["COM8_SESSIONS_DIR"]) / f"{pid}.json"
        sidecar.write_text(json.dumps(record))
        print(screen, flush=True)
        if name == "busy":
            server.settimeout(.1)
        while True:
            try:
                conn, _ = server.accept()
            except socket.timeout:
                if Path("finish-work").exists():
                    print("\033[2J\033[H❯ \n  ? for shortcuts", flush=True)
                    server.settimeout(None)
                continue
            with conn:
                Path(name + ".probed").touch()
                # An open, silent connection lets COM8 complete its liveness probe.
                data = conn.makefile("rb").readline()
                if data:
                    with Path(name + ".received").open("ab") as out:
                        out.write(data)


class ClaudeSpawn(unittest.TestCase):
    def test_named_seat_adopts_only_the_composer_without_typing(self):
        with tempfile.TemporaryDirectory(prefix="c8cc-", dir="/tmp") as tmp:
            root = Path(tmp).resolve()
            tools = root / "bin"
            tools.mkdir()
            (root / "sessions").mkdir()
            for tool in ("bash", "python3", "dirname", "mkdir", "nohup", "seq", "sleep", "ps"):
                executable = shutil.which(tool)
                self.assertIsNotNone(executable, "UNQUALIFIED: missing " + tool)
                (tools / tool).symlink_to(executable)
            # Only the spawning caller sees Claude on PATH. The daemon must
            # start the exact executable selected by that caller.
            client = root / "client"
            client.mkdir()
            shutil.copyfile(SCRIPT, client / "claude")
            (client / "claude").chmod(0o700)
            tmux = shutil.which("tmux")
            self.assertIsNotNone(tmux, "UNQUALIFIED: tmux required")
            # Record even an attempted Enter, independently of TTY echo and timing.
            wrapper = tools / "tmux"
            wrapper.write_text('#!/bin/sh\n'
                               'for arg do if [ "$arg" = send-keys ]; then echo sent >> "$HOME/keys"; fi; done\n'
                               'exec ' + shlex.quote(tmux) + ' -u -f /dev/null "$@"\n')
            wrapper.chmod(0o700)
            server = "cc-" + uuid.uuid4().hex
            env = dict(HOME=str(root), PATH=str(tools), SHELL="/bin/sh", LANG="en_US.UTF-8",
                       COMM_STATE=str(root / "state"), COM8_SOCK_DIR=str(root / "socks"),
                       COM8_SESSIONS_DIR=str(root / "sessions"), COM8_SELF="fixture",
                       COM8_TMUX_SOCKET=server, COM8_SEAT_SESSION="private", TMUX_TMPDIR=str(root),
                       PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")

            def call(*args):
                caller = dict(env, PATH=str(client) + os.pathsep + str(tools)) if args[0] == "spawn" else env
                return subprocess.check_output([CLI, *args], cwd=root, env=caller, timeout=60,
                                               stdin=subprocess.DEVNULL, text=True)

            try:
                call("start")
                call("claim", "controller")
                for name, expected in (("composer", "verified"), ("trust", "blocked"),
                                       ("exitmenu", "blocked"), ("wrongpane", "wrong_session"),
                                       ("busy", "timeout")):
                    with self.subTest(name=name):
                        call("claim", name)
                        self.assertIn("routed: inbox", call("send", name, "before", "--from", "controller"))
                        started = time.monotonic()
                        spawn = json.loads(call("spawn", name, "--cli", "claude",
                                                "--cwd", str(root), "--json"))
                        self.assertTrue(spawn["ok"])
                        address = Path(spawn["tmux_server"]["socket_path"])
                        self.assertIn(root, address.parents)
                        self.assertEqual(address.name, server)
                        self.assertEqual((root / (name + ".pane")).read_text(), spawn["seat"])
                        self.assertFalse((root / "keys").exists(), "spawn attempted to type into a pane")
                        adoption = spawn["adoption"]
                        self.assertEqual(adoption["status"], expected, spawn)
                        self.assertIs(spawn["adopted"], expected == "verified", spawn)
                        if name == "wrongpane":
                            self.assertNotEqual((root / "wrongpane.other").read_text(), spawn["seat"])
                        if name == "busy":
                            self.assertGreaterEqual(time.monotonic() - started, 25)
                        call("send", name, "after", "--from", "controller")
                        if expected == "verified":
                            self.assertTrue((root / "composer.probed").exists())
                            sidecar = root / "sessions" / (str(adoption["pid"]) + ".json")
                            record = json.loads(sidecar.read_text())
                            self.assertEqual(record["name"], name)
                            self.assertEqual(adoption["session_id"], record["sessionId"])
                # Several background reconciliations ran during the busy launch.
                # Only the verified pane should have received either message.
                self.assertEqual(list(root.glob("*.received")), [root / "composer.received"])
                messages = [json.loads(row)["message"]["content"]
                            for row in (root / "composer.received").read_text().splitlines()]
                self.assertEqual(len(messages), 2)
                self.assertIn("before", messages[0])
                self.assertIn("after", messages[1])
                state = json.loads(call("status", "--json"))["identities"]
                for name in ("trust", "exitmenu", "wrongpane", "busy"):
                    self.assertEqual(state[name]["inbox"]["undelivered"], 2)
                    self.assertEqual(state[name]["route"]["state"], "stored")
                (root / "finish-work").touch()
                checked = json.loads(call("spawn", "busy", "--recheck", "--json"))
                self.assertTrue(checked["adopted"], checked)
                self.assertEqual(checked["seat"], state["busy"]["seat"])
                self.assertEqual(checked["tmux_server"], spawn["tmux_server"])
                for _ in range(100):
                    if (root / "busy.received").exists() and len((root / "busy.received").read_text().splitlines()) == 2:
                        break
                    time.sleep(.1)
                self.assertEqual(len((root / "busy.received").read_text().splitlines()), 2)
                self.assertFalse((root / "keys").exists())
            finally:
                try:
                    call("stop")
                finally:
                    subprocess.run([tmux, "-L", server, "kill-server"], env=env, cwd=root,
                                   capture_output=True, timeout=5)


if __name__ == "__main__":
    if SCRIPT.name == "claude":
        fake_claude()
    else:
        unittest.main()
