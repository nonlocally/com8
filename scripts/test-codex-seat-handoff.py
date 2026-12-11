#!/usr/bin/env python3
"""Real COM8 tmux seat and durable ask, with a deterministic stand-in for Codex.

The worker holds off until the controller observes unread mail. Only the
worker knows the answer through its own unread pull. No provider is invoked.
"""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid


SCRIPT = Path(__file__).resolve()
CLI = SCRIPT.parents[1] / "bin/com8"


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


def wait_for(check, reason, timeout=8):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(.05)
    raise AssertionError(reason)


def token(text):
    match = re.search(r"com8 reply (controller@seatfixture~[0-9a-f]{32}) ", text)
    require(match, "missing reply token")
    return match[1]


def worker():
    require(Path.home() == Path.cwd() and Path(os.environ["COMM_STATE"]) == Path.cwd() / "state",
            "wrong fixture workspace")
    Path("ready").write_text(os.environ["TMUX_PANE"])
    wait_for(Path("pull").exists, "controller never released worker", timeout=20)
    batch = json.loads(subprocess.check_output(
        [CLI, "wait", "worker", "--unread", "--timeout", "5", "--json"], timeout=10))
    require(batch["ok"] and len(batch["messages"]) == 1, "expected one unread request")
    msg = batch["messages"][0]
    require(msg["from_name"] == "controller", "unexpected sender")
    challenge = msg["text"].splitlines()[0]
    subprocess.run([CLI, "reply", token(msg["text"]), "--from", "worker", "--", challenge[::-1]],
                   check=True, timeout=5)


def compare(root):
    server = "seat-" + uuid.uuid4().hex
    (root / "sessions").mkdir()
    tools = root / "bin"
    tools.mkdir()
    for name in ("bash", "python3", "tmux"):
        path = shutil.which(name)
        require(path, "UNQUALIFIED: missing " + name)
        (tools / name).symlink_to(path)
    env = dict(HOME=str(root), PATH=str(tools) + os.pathsep + os.defpath, SHELL="/bin/sh",
               TMUX_TMPDIR=str(root), COM8_TMUX_SOCKET=server, COM8_SEAT_SESSION="fixture",
               COMM_STATE=str(root / "state"), COM8_SOCK_DIR=str(root / "socks"),
               COM8_SELF="seatfixture", COM8_SESSIONS_DIR=str(root / "sessions"),
               COM8_CODEX_CMD=shlex.join([sys.executable, "-I", "-B", str(SCRIPT), "--worker"]),
               PYTHONDONTWRITEBYTECODE="1")
    options = dict(cwd=root, env=env, stdin=subprocess.DEVNULL, text=True)

    def call(*args):
        return subprocess.check_output([CLI, *args], **options, timeout=25)

    def status():
        return json.loads(call("status", "--json"))["identities"]["worker"]

    ask = None
    try:
        call("start")
        started = time.monotonic()
        spawned = json.loads(call("spawn", "worker", "--cli", "codex", "--cwd", str(root), "--json"))
        require(spawned["ok"] and not spawned["adopted"], "expected a seat without native adoption")
        socket = Path(spawned["tmux_server"]["socket_path"])
        require(root in socket.parents and socket.name == server, "wrong tmux server")
        ready = root / "ready"
        wait_for(lambda: ready.exists() and ready.read_text(), "worker never started")
        require(ready.read_text() == spawned["seat"], "worker ran in the wrong pane")
        launched = time.monotonic()

        nonce = uuid.uuid4().hex
        ask = subprocess.Popen([CLI, "ask", "worker", "--from", "controller", "--timeout", "15",
                                "--json", "--", nonce], stdout=subprocess.PIPE, **options)
        held = wait_for(lambda: status()["inbox"]["undelivered"] == 1, "ask was not held")
        msg = json.loads(call("inbox", "worker"))
        corr = token(msg["text"]).split("~")[1]
        require(ask.poll() is None, "seat alone unexpectedly answered the ask")
        released = time.monotonic()
        (root / "pull").touch()
        answer = json.loads(ask.communicate(timeout=20)[0])
        finished = time.monotonic()
        require(ask.returncode == 0 and answer["ok"] and answer["from"] == "worker"
                and answer["corr"] == corr and answer["reply"] == nonce[::-1],
                "wrong answer, sender or correlation")
        require(status()["inbox"]["undelivered"] == 0, "worker did not consume the request")
        return {"ok": True, "provider": "fixture", "held_until_pull": held,
                "seconds": {"spawn_to_ready": round(launched - started, 3),
                            "ask_to_held": round(released - launched, 3),
                            "pull_to_reply": round(finished - released, 3),
                            "total": round(finished - started, 3)}}
    finally:
        try:
            call("stop")
        finally:
            # Both the socket directory and the -L selector are fixture-only.
            subprocess.run(["tmux", "-L", server, "kill-server"], **options,
                           capture_output=True, timeout=5)
            if ask:
                ask.wait(timeout=20)


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        worker()
    else:
        with tempfile.TemporaryDirectory(prefix="c8seat-", dir="/tmp") as directory:
            print(json.dumps(compare(Path(directory).resolve())))
