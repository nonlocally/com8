#!/usr/bin/env python3
"""Run offline worker checks against one unchanged, extracted release."""
import argparse
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
artifact = runpy.run_path(str(ROOT / "scripts/qualify-installed.py"))["artifact"]


def run(runtime, home):
    manifest = artifact(runtime)
    print("Checking COM8", manifest["source"]["commit"], flush=True)
    tools = home / "bin"
    tools.mkdir()
    for name in ("node", "python3", "bash", "tmux"):
        path = shutil.which(name)
        if not path:
            raise SystemExit("UNQUALIFIED: missing " + name)
        (tools / name).symlink_to(Path(path).absolute())
    # Tests that need a provider supply their own stub first on PATH.
    for name in ("tailscale", "codex", "agy", "claude", "ssh"):
        stub = tools / name
        stub.write_text("#!/bin/sh\nexit 97\n")
        stub.chmod(0o700)
    entry = str(runtime / "src/cli.mjs")
    env = dict(HOME=str(home), TMPDIR="/tmp", PATH=str(tools) + os.pathsep + os.defpath,
               LANG="en_US.UTF-8", PYTHONDONTWRITEBYTECODE="1", COMM_MCP_TEST_ENTRY=entry,
               COM8_MCP_TEST_ENTRY=entry, COM8_TEST_CLI=str(runtime / "vendor/bin/communicate"))
    python = [sys.executable, "-I", "-B"]
    for command in (
        [*python, ROOT / "scripts/test-codex-seat-handoff.py", "--cli", runtime / "bin/com8"],
        [*python, ROOT / "scripts/test-antigravity-wait.py", "--runtime", runtime],
        [*python, ROOT / "scripts/test-mcp-run-disconnect.py"],
        ["node", ROOT / "packages/communicate/test/mcp-smoke.mjs"],
        ["node", ROOT / "scripts/test-com8-mcp-codex-thread.mjs"],
        ["node", ROOT / "scripts/test-com8-mcp-reply-token.mjs"],
        ["node", ROOT / "scripts/test-com8-mcp-interface.mjs"],
    ):
        subprocess.run(command, cwd=home, env=env, stdin=subprocess.DEVNULL, check=True)
    if artifact(runtime) != manifest:
        raise RuntimeError("release changed during worker qualification")
    print("PASS: all seven packed worker checks on the same release")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path, help="extracted COM8 release directory")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="c8packed-", dir="/tmp") as directory:
        run(args.runtime.resolve(strict=True), Path(directory).resolve())
