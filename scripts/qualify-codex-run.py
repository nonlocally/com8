#!/usr/bin/env python3
"""Opt-in, two-turn Codex test on a disposable loopback bus.

Uses an existing ChatGPT login. The new thread stays in CODEX_HOME so Codex
can queue and resume it. COM8 state, HOME and workspace are temporary. The
controller relays the answer. Autonomous wake and model tool use are untested.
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
    """Diagnostics must never include raw CLI output, arguments or paths."""


def require(condition, reason):
    if not condition:
        raise Failure(reason)


def qualify(cli, root, seconds):
    work = root / "work"
    work.mkdir()
    state = root / "state"
    # Allowlist instead of inheriting API credentials, provider session IDs,
    # daemon selectors or the caller's bus configuration.
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    env = dict(PATH=os.environ["PATH"], HOME=str(root), CODEX_HOME=str(codex_home),
               COMM_STATE=str(state), COMM_BUS_PORT="0", PYTHONDONTWRITEBYTECODE="1")
    login = subprocess.run(["codex", "login", "status"], env=env, cwd=work,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    require(login.returncode == 0 and "Logged in using ChatGPT" in login.stdout + login.stderr,
            "requires a Codex ChatGPT login")

    def call(*args, timeout=30):
        proc = subprocess.run([cli, *args], env=env, cwd=work, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout)
        op = args[2] if args[0] == "native" else args[3]
        require(proc.returncode == 0, op + " failed")
        result = json.loads(proc.stdout)
        require(result.get("ok") is True, op + " did not succeed")
        return result

    def bus(*args):
        return call("bus", "--hub", "local", *args)

    def turn(request, prompt, resume=None):
        result = call("native", "codex", "run", "--request-id", request, "--dir", str(work),
                      *(["--resume", resume] if resume else []), "--timeout", "150", "--", prompt,
                      timeout=180)
        require(result["status"] == "completed" and result["request_id"] == request,
                "incomplete or mismatched request")
        saved = call("native", "codex", "result", "--request-id", request)
        require(all(saved[k] == result[k] for k in ("status", "request_id", "thread_id", "reply")),
                "saved result mismatch")
        return result

    def elapsed(stage, since):
        seconds[stage] = round(time.monotonic() - since, 3)

    require(not bus("status", "--no-start", "--json")["configured"], "state is not fresh")
    first, second = uuid.uuid4().hex, uuid.uuid4().hex
    seed, queued = "A_" + uuid.uuid4().hex, "B_" + uuid.uuid4().hex
    started = time.monotonic()
    initial = turn(first, f"Remember this value for the next turn: {seed}. "
                          "Use no tools and send no messages throughout this test. Reply exactly READY.")
    require(initial["reply"] == "READY", "unexpected first answer")
    thread = str(uuid.UUID(initial["thread_id"]))
    elapsed("first_turn", started)
    try:
        begin = time.monotonic()
        hub = bus("status", "--json")["hub"]
        require(hub.startswith("http://127.0.0.1:"), "expected loopback broker")
        scope = ["--bus", "run-check"]
        target = bus("register", "--kind", "codex", "--name", "worker", "--session", thread, *scope)
        worker = target["id"]
        registrations = json.loads((state / "bus" / "registrations.json").read_text())
        record = registrations[hub + "|codex:" + thread]
        require(record["id"] == worker and record["thread"] == thread and record["buses"] == ["run-check"],
                "registration does not match the launched thread and private bus")
        sender = bus("register", "--kind", "mailbox", "--name", "controller", *scope)["id"]
        elapsed("registration", begin)

        begin = time.monotonic()
        sent = bus("send", worker, *scope, "--from", sender, "--", "Second test value: " + queued)
        require(sent["target"] == worker and sent["conversation_id"], "wrong outbound route")
        while True:
            receipt = bus("receipt", sent["id"])
            if receipt["status"] == "queued":
                break
            require(receipt["status"] in ("accepted", "leased") and time.monotonic() - begin < 60,
                    "delivery failed or timed out before queue acceptance")
            time.sleep(0.25)
        elapsed("queue", begin)

        begin = time.monotonic()
        answer = turn(second, "Reply with exactly the remembered A_ value and the B_ value in the "
                              "queued bus message, in that order separated by a single space. "
                              "Use no tools. The controller handles the bus reply.", resume=first)
        require(answer["thread_id"] == thread, "resumed the wrong thread")
        require(answer["reply"] == seed + " " + queued, "failed recall or queued message consumption")
        elapsed("resume", begin)

        begin = time.monotonic()
        relay = bus("reply", sent["id"], "--from", worker, "--", answer["reply"])
        while True:
            inbox = bus("inbox", sender, "--json")
            if inbox["messages"]:
                break
            require(time.monotonic() - begin < 60, "mailbox delivery timed out")
            time.sleep(0.25)
        require(inbox["acked_seq"] == 0 and len(inbox["messages"]) == 1, "unexpected mailbox state")
        entry = inbox["messages"][0]
        require(entry["msg_id"] == relay["id"] and entry["sender"]["id"] == worker
                and entry["agent_id"] == sender and entry["bus"] == "run-check" and entry["hub"] == hub
                and entry["in_reply_to"] == sent["id"] and entry["conversation_id"] == sent["conversation_id"]
                and entry["correlation_version"] == 1 and entry["message"] == answer["reply"],
                "mailbox reply attribution or content mismatch")
        elapsed("controller_relay", begin)
        elapsed("total", started)
    finally:
        # Cooperative stop applies only to the fixture's private COMM_STATE.
        for _ in range(5):
            if bus("stop")["status"] == "stopped":
                break
        else:
            raise Failure("fixture bus did not stop")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--cli", type=Path, default=Path(__file__).resolve().parents[1] / "bin/com8")
    parser.add_argument("--run-live", action="store_true", help="authorize two real Codex invocations")
    args = parser.parse_args()
    if not args.run_live:
        parser.error("UNQUALIFIED: --run-live is required")
    report = {"ok": False, "seconds": {}, "bus_reply": "controller-mediated", "wake": "explicit resume"}
    try:
        with tempfile.TemporaryDirectory(prefix="com8-codex-run-") as directory:
            qualify(args.cli.absolute(), Path(directory).resolve(), report["seconds"])
        report["ok"] = True
    except Exception as exc:
        report["error"] = str(exc) if isinstance(exc, Failure) else type(exc).__name__
    print(json.dumps(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
