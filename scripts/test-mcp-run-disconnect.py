#!/usr/bin/env python3
"""An interrupted MCP write must not launch a native provider or reserve an ID."""
import fcntl
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
ENTRY = Path(os.getenv("COM8_MCP_TEST_ENTRY", ROOT / "packages/communicate/src/cli.mjs")).resolve()

# Delay the CLI interpreter until the transport is gone. Measure the bytes left
# in its pipe and forward them unchanged to the real adapter. Capture the CLI's
# answer here because the MCP server is no longer around to read its stdout.
GATE = r"""
import json, select, subprocess, sys, time
from pathlib import Path

root = Path.home()
if not select.select([sys.stdin], [], [], 10)[0]:
    raise SystemExit(1)
(root / "ready").touch()
end = time.monotonic() + 10
while not (root / "release").exists() and time.monotonic() < end:
    time.sleep(.01)
data = sys.stdin.buffer.read()
p = subprocess.run([sys.executable, *sys.argv[1:]], input=data, capture_output=True, timeout=10)
out = root / "pending"
out.write_text(json.dumps([len(data), p.returncode, json.loads(p.stdout)]))
out.replace(root / "done")
"""


def wait_for(path):
    end = time.monotonic() + 15
    while not path.exists():
        if time.monotonic() >= end:
            raise TimeoutError("fixture did not reach " + path.name)
        time.sleep(.01)


class DisconnectTest(unittest.TestCase):
    def test_partial_write(self):
        for provider in ("agy", "codex"):
            for action in ("run", "submit"):
                with self.subTest(provider=provider, action=action), tempfile.TemporaryDirectory() as tmp:
                    self.probe(Path(tmp).resolve(), provider, action)

    def probe(self, root, provider, action):
        tools = root / "bin"
        tools.mkdir()
        for name in ("bash", "dirname", "readlink"):
            (tools / name).symlink_to(shutil.which(name))
        (root / "gate.py").write_text(GATE)
        (tools / "python3").write_text('#!/bin/sh\nexec "$PY" -I -B "$HOME/gate.py" "$@"\n')
        (tools / provider).write_text('#!/bin/sh\n: > "$HOME/launched"\nexit 97\n')
        for name in ("python3", provider):
            (tools / name).chmod(0o700)
        env = dict(HOME=str(root), TMPDIR=str(root), PATH=str(tools), PY=sys.executable,
                   COMM_STATE=str(root / "state"), COMMUNICATE_DATA=str(root / "data"))
        message = "X" * (1 << 20) + " Ω"
        args = dict(request_id="once", dir=str(root), message=message)
        tool = provider + "_" + action
        size, code, receipt = self.transfer(root, tool, args, env, interrupted=True)
        self.assertGreater(size, 0)
        self.assertLess(size, len(message.encode()))
        self.assertFalse((root / "launched").exists())
        self.assertFalse((root / "state" / (provider + "-runs") / "once.json").exists())
        self.assertEqual(code, 1)
        self.assertEqual(receipt, dict(ok=False, status="failed", request_id="once",
                                      error="incomplete task input"))

        # Positive control. The same ID and complete Unicode task must reach
        # the deliberately failing stub, even on a brand new MCP connection.
        (root / "done").unlink()
        size, code, receipt = self.transfer(root, tool, args, env, interrupted=False)
        self.assertEqual(size, len(message.encode()))
        if action == "submit":
            self.assertEqual((code, receipt["status"]), (0, "reserved"))
        wait_for(root / "launched")
        # A submitter may exit before the failing stub does. Drain this exact
        # writer before removing its state and check the eventual outcome.
        records = root / "state" / (provider + "-runs")
        with (records / "once.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            final = json.loads((records / "once.json").read_bytes())
        self.assertEqual(final["status"], "failed")
        self.assertIn("status 97", final["error"])

    def transfer(self, root, tool, args, env, interrupted):
        with subprocess.Popen([shutil.which("node"), ENTRY, "serve"], cwd=root, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as server:
            def send(**fields):
                server.stdin.write((json.dumps(dict(jsonrpc="2.0", **fields)) + "\n").encode())
                server.stdin.flush()
            try:
                send(id=1, method="initialize", params=dict(protocolVersion="2025-06-18",
                     capabilities={}, clientInfo=dict(name="fixture", version="1")))
                self.assertTrue(select.select([server.stdout], [], [], 10)[0])
                self.assertIn("result", json.loads(server.stdout.readline()))
                send(method="notifications/initialized")
                send(id=2, method="tools/call", params=dict(name=tool, arguments=args))
                wait_for(root / ("ready" if interrupted else "done"))
            finally:
                server.terminate()
                server.wait(timeout=5)
                (root / "release").touch()
        wait_for(root / "done")
        return json.loads((root / "done").read_text())


if __name__ == "__main__":
    unittest.main()
