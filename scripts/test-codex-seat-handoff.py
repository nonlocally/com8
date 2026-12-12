#!/usr/bin/env python3
"""Compare a held ask with one sent while the same worker awaits unread mail.

The daemon and tmux seat are real. A deterministic stand-in retains the first
challenge in memory. This tests a running reader, without invoking a provider
or establishing that mail can wake an idle model.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid


SCRIPT = Path(__file__).resolve()
TARGET = "worker@seatfixture"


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


def request(batch):
    require(batch["ok"] and len(batch["messages"]) == 1, "expected one unread request")
    msg = batch["messages"][0]
    require(msg["from_name"] == "controller" and msg["msg_id"], "unexpected request")
    return msg


def wait_for_followup():
    # The CLI consumes the waiting heartbeat internally. Use the same daemon's
    # _serve_pull protocol for this one wait so we can prove it was pending
    # before the send. There is no competing reader, sleep or second release.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(15)
        conn.connect(str(Path(os.environ["COMM_STATE"]) / "com8/com8.sock"))
        pull = {"op": "wait", "name": "worker", "unread": True, "timeout": 12}
        conn.sendall((json.dumps(pull) + "\n").encode())
        require(conn.recv(1) == b" ", "expected a waiting heartbeat on the empty inbox")
        Path("armed").write_text(os.environ["TMUX_PANE"])
        with conn.makefile("rb") as stream:
            msg = request(json.loads(stream.readline()))
            conn.sendall(b'{"ack":true}\n')
            require(stream.read(1) == b"", "expected daemon to finish the pull")
        return msg


def worker(cli):
    require(Path.home() == Path.cwd() and Path(os.environ["COMM_STATE"]) == Path.cwd() / "state",
            "wrong fixture workspace")

    def reply(msg, answer):
        subprocess.run([cli, "reply", token(msg["text"]), "--from", "worker", "--", answer],
                       check=True, timeout=5)

    Path("ready").write_text(os.environ["TMUX_PANE"])
    wait_for(Path("pull").exists, "controller never released worker", timeout=20)
    first = request(json.loads(subprocess.check_output(
        [cli, "wait", "worker", "--unread", "--timeout", "5", "--json"], timeout=10)))
    challenge = first["text"].splitlines()[0]
    reply(first, challenge[::-1])
    second = wait_for_followup()
    require(second["msg_id"] != first["msg_id"], "first request was redelivered")
    reply(second, challenge + "/" + second["text"].splitlines()[0])


def check_reply(answer, msg, expected):
    require(answer["ok"] is True and answer["strict"] is True and answer["correlated"] is True
            and answer["reply_mode"] == "explicit" and answer["target"] == TARGET
            and answer["from"] == "worker" and answer["local_device"] == "seatfixture"
            and answer["via"] is None and answer["corr"] == token(msg["text"]).split("~")[1]
            and answer["reply"] == expected, "wrong reply, route or correlation")


def compare(root, cli):
    server = "seat-" + uuid.uuid4().hex
    (root / "sessions").mkdir()
    tools = root / "bin"
    tools.mkdir()
    for name in ("bash", "python3", "tmux"):
        path = shutil.which(name)
        require(path, "UNQUALIFIED: missing " + name)
        (tools / name).symlink_to(path)
    # The extracted package has a Node launcher. Source-only runs also work
    # when Node is absent.
    node = shutil.which("node")
    if node:
        (tools / "node").symlink_to(node)
    env = dict(HOME=str(root), PATH=str(tools) + os.pathsep + os.defpath, SHELL="/bin/sh",
               TMUX_TMPDIR=str(root), COM8_TMUX_SOCKET=server, COM8_SEAT_SESSION="fixture",
               COMM_STATE=str(root / "state"), COM8_SOCK_DIR=str(root / "socks"),
               COM8_SELF="seatfixture", COM8_SESSIONS_DIR=str(root / "sessions"),
               COM8_CODEX_CMD=shlex.join([sys.executable, "-I", "-B", str(SCRIPT), "--worker", "--cli", str(cli)]),
               PYTHONDONTWRITEBYTECODE="1")
    options = dict(cwd=root, env=env, stdin=subprocess.DEVNULL, text=True)

    def call(*args):
        return subprocess.check_output([cli, *args], **options, timeout=25)

    def status():
        return json.loads(call("status", "--json"))["identities"]["worker"]

    ask = None
    try:
        call("start")
        packaged = cli.parents[1] / "vendor/lib/com8.py"
        if packaged.is_file():
            source = json.loads(call("status", "--json"))["self"]["source_file"]
            require(Path(source).resolve() == packaged.resolve(), "daemon did not load the selected package")
        started = time.monotonic()
        spawned = json.loads(call("spawn", "worker", "--cli", "codex", "--cwd", str(root), "--json"))
        require(spawned["ok"] and not spawned["adopted"], "expected a seat without native adoption")
        tmux_socket = Path(spawned["tmux_server"]["socket_path"])
        require(root in tmux_socket.parents and tmux_socket.name == server, "wrong tmux server")
        ready = root / "ready"
        wait_for(lambda: ready.exists() and ready.read_text(), "worker never started")
        require(ready.read_text() == spawned["seat"], "worker ran in the wrong pane")
        launched = time.monotonic()

        nonce = uuid.uuid4().hex
        args = ["ask-strict", TARGET, "--from", "controller", "--timeout", "15", "--json", "--"]
        ask = subprocess.Popen([cli, *args, nonce], stdout=subprocess.PIPE, **options)
        held = wait_for(lambda: status()["inbox"]["undelivered"] == 1, "ask was not held")
        msg = json.loads(call("inbox", "worker"))
        require(msg["text"].splitlines()[0] == nonce, "wrong initial question")
        require(ask.poll() is None, "seat alone unexpectedly answered the ask")
        released = time.monotonic()
        (root / "pull").touch()
        answer = json.loads(ask.communicate(timeout=20)[0])
        finished = time.monotonic()
        require(ask.returncode == 0, "initial ask failed")
        check_reply(answer, msg, nonce[::-1])
        require(status()["inbox"]["undelivered"] == 0, "worker did not consume the request")

        armed = root / "armed"
        wait_for(lambda: armed.exists() and armed.read_text(), "worker never began its second pull")
        require(armed.read_text() == spawned["seat"], "worker changed panes")
        next_nonce = uuid.uuid4().hex
        sent = time.monotonic()
        followup = json.loads(call(*args, next_nonce))
        replied = time.monotonic()
        inbox = [json.loads(line) for line in call("inbox", "worker").splitlines()]
        require(len(inbox) == 2 and inbox[0]["msg_id"] == msg["msg_id"]
                and inbox[1]["msg_id"] != msg["msg_id"]
                and inbox[1]["text"].splitlines()[0] == next_nonce and nonce not in inbox[1]["text"],
                "second request must omit the first challenge")
        check_reply(followup, inbox[1], nonce + "/" + next_nonce)
        require(followup["corr"] != answer["corr"], "reply token was reused")
        require(status()["inbox"]["undelivered"] == 0, "worker did not consume the follow-up")
        # Preserve the original first-turn total for comparisons across releases.
        return {"ok": True, "provider": "fixture", "held_until_pull": held,
                "prearmed_reply": True, "same_pane": True, "retained_context": True,
                "seconds": {"spawn_to_ready": round(launched - started, 3),
                            "ask_to_held": round(released - launched, 3),
                            "pull_to_reply": round(finished - released, 3),
                            "prearmed_ask_to_reply": round(replied - sent, 3),
                            "both_turns": round(replied - started, 3),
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, default=SCRIPT.parents[1] / "bin/com8",
                        help="run the entire fixture with this COM8 executable")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    selected = options.cli.resolve(strict=True)
    if options.worker:
        worker(selected)
    else:
        with tempfile.TemporaryDirectory(prefix="c8seat-", dir="/tmp") as directory:
            print(json.dumps(compare(Path(directory).resolve(), selected)))
