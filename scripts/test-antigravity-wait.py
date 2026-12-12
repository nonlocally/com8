#!/usr/bin/env python3
"""An already waiting Antigravity mailbox, using the plugin launcher and a deterministic MCP client.

The reader runs in this test. It exercises no Antigravity model or UI.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
import time
import uuid


ROOT = Path(__file__).resolve().parents[1]
support = runpy.run_path(str(ROOT / "scripts/qualify-installed.py"))
require = support["require"]
evidence = runpy.run_path(str(ROOT / "scripts/qualify-codex-run.py"))
check_reply = evidence["check_mailbox_reply"]


def locked(path, hub, agent):
    # wait.lock is persistent. Its mere presence (or an old PID) proves nothing.
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW)) as handle:
            record = json.load(handle)
            require(record["agent"] == agent and record["hub"] == hub and record["pid"] > 1,
                    "different wait owner")
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except (FileNotFoundError, json.JSONDecodeError):
        pass  # Owner record not yet written.
    return False


def until(check, reason, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(.05)
    raise RuntimeError(reason)


def call(client, tool, **args):
    result = evidence["evidence_json"](client.call(tool, args))
    require(result["ok"] is True, tool + " failed")
    return result


def unread(client, hub, agent):
    box = call(client, "bus_inbox", hub=hub, target=agent)
    require(box["agent_id"] == agent and box["hub"] == hub, "wrong inbox")
    if not box["unread_count"]:
        return None
    require(box["unread_count"] == len(box["messages"]) == 1, "unexpected unread mail")
    return box


def exchange(reader, controller, state):
    bus = "run-check"
    require(not call(reader, "bus_status", hub="local")["configured"], "state was not fresh")
    account = call(reader, "bus_register", kind="antigravity", name="worker", bus=bus, hub="local")
    hub, worker = account["hub"], account["id"]
    require(account["kind"] == "mailbox" and re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", hub),
            "expected a private loopback mailbox")
    sender = call(controller, "bus_register", kind="mailbox", name="controller", bus=bus, hub=hub)["id"]
    require(sender != worker, "expected distinct registrations")

    def send(value):
        return call(controller, "bus_send", hub=hub, target=worker, bus=bus, message=value, **{"from": sender})

    # With no active reader, a delivered message stays unread across peeks.
    seed = "A_" + uuid.uuid4().hex
    first = send(seed)
    box = until(lambda: unread(reader, hub, worker), "seed never arrived")
    row = box["messages"][0]
    require(row["msg_id"] == first["id"] and row["message"] == seed and row["sender"]["id"] == sender
            and row["agent_id"] == row["target"] == first["target"] == worker
            and box["acked_seq"] == 0 and unread(reader, hub, worker)["messages"] == [row], "seed did not persist")
    ack = call(reader, "bus_ack", hub=hub, target=worker, through=row["seq"])
    require(ack["unread_count"] == 0 and ack["acked_seq"] == row["seq"] and not unread(controller, hub, sender),
            "wrong cursor or unexpected initial response")
    lock = state / "bus/mailboxes" / box["hub_hash"] / worker / "wait.lock"
    require(not lock.exists(), "unexpected earlier waiter")

    def listen(remembered):
        batch = call(reader, "bus_wait", hub=hub, target=worker, timeout=12)
        require(batch["hub"] == hub and batch["previous_acked_seq"] == row["seq"] and len(batch["messages"]) == 1
                and batch["agent_id"] == worker and batch["more"] == 0, "wrong pending batch")
        message = batch["messages"][0]
        require(message["sender"]["id"] == sender and message["seq"] == batch["acked_seq"] == row["seq"] + 1
                and message["agent_id"] == message["target"] == worker and message["hub"] == hub
                and message["bus"] == bus, "wrong follow-up sender, target or cursor")
        reply = call(reader, "bus_reply", id=message["msg_id"], hub=hub, **{"from": worker},
                     message=remembered + " " + message["message"])
        return message, reply

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(listen, row["message"])
        until(lambda: future.done() or locked(lock, hub, worker), "no pending reader")
        if future.done():
            future.result()
            raise RuntimeError("reader finished before dispatch")
        # Generate B only after the exclusive lock is held on the empty mailbox.
        challenge = "B_" + uuid.uuid4().hex
        start = time.monotonic()
        sent = send(challenge)
        message, reply = future.result(timeout=20)
    require(not locked(lock, hub, worker), "reader retained the lock")
    require(message["msg_id"] == sent["id"] != first["id"] and message["message"] == challenge
            and message["conversation_id"] == sent["conversation_id"] and message["in_reply_to"] is None
            and type(message["correlation_version"]) is int and message["correlation_version"] == 1,
            "wrong follow-up message")
    answer = until(lambda: unread(controller, hub, sender), "reply never arrived")
    elapsed = time.monotonic() - start
    require(first["status"] == sent["status"] == reply["status"] == "accepted", "unexpected send receipt")
    require(all(entry["verified_device_id"] == "admin" and entry["is_event_guest"] is False
                for entry in (row, message, answer["messages"][0])), "expected the same local device")
    check_reply(answer["messages"][0], sent, reply, hub, sender, worker, seed + " " + challenge)
    require(not unread(reader, hub, worker), "consuming wait left mail unread")
    return {"ok": True, "client": "deterministic MCP reader", "model_turn": "untested",
            "held_until_ack": True, "waiting_before_send": True, "return_seconds": round(elapsed, 3)}


def run(runtime, home):
    if runtime:
        source = support["artifact"](runtime)["source"]["commit"]
    else:
        # The launchers prefer an adjacent packaged runtime if one exists.
        require(not any((ROOT.parent / "src" / name).exists() for name in ("cli.mjs", "com8.mjs")),
                "ambiguous source launch beside a packaged runtime")
        source = "checkout"
    root = runtime / "vendor" if runtime else ROOT
    plugin = root / "plugins/communicate"
    config = json.loads((plugin / "mcp_config.json").read_text())["mcpServers"]["communicate"]
    require(config["tools"]["bus_wait"]["background"] == "always", "missing background wait configuration")
    cli = (runtime or ROOT) / "bin/com8"
    state = home / "state"
    # Registration would otherwise inspect the host's Tailscale metadata.
    tools = home / "tools"
    tools.mkdir()
    (tools / "tailscale").write_text("#!/bin/sh\nexit 1\n")
    (tools / "tailscale").chmod(0o700)
    env = dict(HOME=str(home), COMM_STATE=str(state), COMM_BUS_PORT="0", PLUGIN_ROOT=str(plugin),
               COMMUNICATE_DATA=str(home / "data"), PATH=str(tools) + os.pathsep + os.environ["PATH"],
               PYTHONDONTWRITEBYTECODE="1")
    try:
        with ExitStack() as stack:
            def start(args):
                server = support["MCP"](args, env, home)
                stack.callback(server.close)
                server.initialize()
                return server
            reader = start([config["command"], *config["args"]])
            controller = start([cli, "serve"])
            return dict(exchange(reader, controller, state), source=source)
    finally:
        if (state / "bus").is_dir():
            for _ in range(5):
                result = subprocess.run([cli, "bus", "--hub", "local", "stop"], cwd=home, env=env,
                                        check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=20)
                if json.loads(result.stdout)["status"] == "stopped":
                    break
            else:
                raise RuntimeError("fixture broker did not stop")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, help="extracted release directory (default: source checkout)")
    runtime = parser.parse_args().runtime
    with tempfile.TemporaryDirectory(prefix="c8wait-", dir="/tmp") as tmp:
        print(json.dumps(run(runtime.resolve() if runtime else None, Path(tmp).resolve())))
