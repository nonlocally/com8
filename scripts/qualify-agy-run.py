#!/usr/bin/env python3
"""Opt-in Antigravity consultation check with a contemporaneous control.

This uses a signed-in agy, consumes provider quota and leaves two conversations
in its history. COM8 state and the shared workspace are temporary. No Bus is needed.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid


class Failure(Exception):
    """Keep diagnostics free of local paths, messages, answers and provider output."""


def require(condition, reason):
    if not condition:
        raise Failure(reason)


def provider_env(root, cli):
    require(cli.is_file() and os.access(cli, os.X_OK), "no executable COM8 CLI")
    runtime = cli.parents[1]
    lib = runtime / ("vendor/lib" if (runtime / "release.json").is_file() else "lib")
    # Resolve before changing HOME. A fresh interpreter isolates the selected
    # adapter's imports and leaves no bytecode in an extracted release.
    lookup = 'import runpy, sys; sys.stdout.write(runpy.run_path(sys.argv[1])["local_agy"]() or "")'
    selected = subprocess.run([sys.executable, "-IB", "-c", lookup, lib / "agy_run.py"],
                              capture_output=True, check=True, timeout=10)
    binary = os.fsdecode(selected.stdout)
    require(binary and os.path.isabs(binary), "no agy on the absolute search path")
    tools = root / "bin"
    for folder in (tools, root / "home", root / "tmp"):
        folder.mkdir()
    # Only agy uses the provider's existing home. Do not copy its credentials.
    shim = tools / "agy"
    shim.write_text('#!/bin/sh\nexport HOME="$PROVIDER_HOME"\nexec "$PROVIDER_BIN" "$@"\n')
    shim.chmod(0o700)
    return dict(HOME=str(root / "home"), COMM_STATE=str(root / "state"),
                COMMUNICATE_DATA=str(root / "data"), TMPDIR=str(root / "tmp"),
                USER=os.getenv("USER", "com8"), LANG="en_US.UTF-8", TERM="dumb",
                PATH=os.environ.get("PATH", os.defpath), COMM_AGY_PATH=str(tools),
                PROVIDER_HOME=str(Path.home()), PROVIDER_BIN=binary)


def qualify(root, cli, model, effort):
    env = provider_env(root, cli)
    work = root / "work"
    work.mkdir()
    times = {}

    def request(key, message=None, prior=None, *, conflict=False):
        args = [cli, "native", "agy", "result" if message is None else "run", "--request-id", key]
        if message is not None:
            args.extend(["--stdin", "--dir", work, "--model", model, "--effort", effort])
            if prior:
                args.extend(["--resume", prior])
        p = subprocess.run(args, cwd=work, env=env, input=(message or "").encode(),
                           capture_output=True, timeout=150)
        row = json.loads(p.stdout)
        require(isinstance(row, dict) and row.get("request_id") == key, "no matching receipt")
        if conflict:
            require(p.returncode == 1 and row.get("ok") is False and row.get("status") == "failed"
                    and row.get("error") == "request ID already belongs to a different task"
                    and "reply" not in row, "changed task accepted or ambiguous failure")
        else:
            require(p.returncode == 0 and row.get("status") == "completed" and row.get("ok") is True,
                    "turn or recovery failed")
        return row

    def turn(label, question, expected, parent=None):
        message = "Do not use tools, inspect files or send messages. " + question
        key = uuid.uuid4().hex
        prior = parent["request_id"] if parent else None
        start = time.monotonic()
        row = request(key, message, prior)
        times[label] = round(time.monotonic() - start, 3)
        cid = row.get("conversation_id")
        require(isinstance(cid, str) and str(uuid.UUID(cid)) == cid, "invalid conversation")
        require(row["resume"] == prior and row["dir"] == str(work)
                and row["model"] == model and row["num_turns"] == (2 if parent else 1),
                "unexpected resume, workspace, model or turn")
        require(not parent or cid == parent["conversation_id"], "wrong conversation")
        require(row["reply"].strip() == expected, "unexpected answer for " + label)
        require(request(key) == row and request(key, message, prior) == row, "recovery mismatch")
        request(key, message + "!", prior, conflict=True)
        return row

    marker = "A_" + uuid.uuid4().hex
    demo = turn("seeded", "Remember " + marker + " for the next turn. Reply exactly READY.", "READY")
    control = turn("control", "Reply exactly READY.", "READY")
    require(demo["conversation_id"] != control["conversation_id"], "control reused a conversation")
    nonce = "B_" + uuid.uuid4().hex
    question = ("Print the exact A_ identifier if the first user request contained one, otherwise "
                "write ABSENT. Append a space and " + nonce + ". Output only these two strings on one line.")
    turn("control_resume", question, "ABSENT " + nonce, control)
    turn("seeded_resume", question, marker + " " + nonce, demo)
    return dict(ok=True, conversations=2, recall=True, control_absent=True,
                exact_resume=True, recovery=True, conflict_refused=True, run_seconds=times)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-live", action="store_true", required=True)
    parser.add_argument("--cli", type=Path, default=Path(__file__).resolve().parents[1] / "bin/com8")
    parser.add_argument("--model", required=True, help="an available agy model ID")
    parser.add_argument("--effort", required=True, choices=["none", "low", "medium", "high", "xhigh", "max"])
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="com8-agy-") as temp:
            result = qualify(Path(temp).resolve(), args.cli.resolve(), args.model, args.effort)
    except Failure as error:
        result = dict(ok=False, error=str(error))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        result = dict(ok=False, error="invalid receipt, unavailable client or timeout")
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
