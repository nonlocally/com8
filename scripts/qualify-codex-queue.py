#!/usr/bin/env python3
"""Optional macOS qualification of Codex Bus queue delivery with synthetic Responses only.

Codex CLI 0.177.1 evidence shapes. No login, model service, interactive input or Bus reply.
"""
import argparse
from contextlib import closing
import hashlib
from http.server import HTTPServer
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid

sys.dont_write_bytecode = True
here = Path(__file__).resolve().parent
idle = runpy.run_path(str(here / "qualify-codex-idle.py"))
gate = idle["gate"]
require, Failure, read = gate["require"], gate["Failure"], gate["evidence_json"]
kit = runpy.run_path(str(here / "qualify-codex-options.py"))
SCOPE = ("--bus", "run-check")
MODEL = "gpt-5.4"
QUIET = 3


class Endpoint(kit["Responses"]):
    def respond(self, request):
        self.server.inputs.append(request["input"])
        super().respond(request)


def witness(binary, audit):
    """Pass queue argv and diagnostics through. Record no message bodies or client output."""
    args = sys.argv[1:]
    if args == ["queue", "--help"]:
        os.execv(binary[0], binary + args)
    with open(audit, "a") as out:
        print("attempt", file=out, flush=True)
        resume = args[-1:] == ["--resume"]
        require(len(args) == 3 + resume and args[0] == "queue" and args[1].startswith("--thread=")
                and args[2].startswith("--message="), "unexpected adapter command")
        thread = args[1][9:]
        p = subprocess.run(binary + args, capture_output=True, timeout=17)
        match = re.fullmatch(rb"Queued message ([\w-]+) for thread ([\w-]+)\.\s*", p.stdout)
        warning = (f"Warning: message was queued, but could not resume thread {thread}: "
                   "start a local daemon or specify a server with --remote\n").encode()
        if not p.returncode and match and match[2] == thread.encode() and p.stderr in (b"", warning):
            print(json.dumps(dict(thread=thread, key=match[1].decode(), resume=resume, warning=bool(p.stderr),
                                  digest=hashlib.sha256(args[2][10:].encode()).hexdigest())), file=out)
    sys.stdout.buffer.write(p.stdout)
    sys.stderr.buffer.write(p.stderr)
    raise SystemExit(p.returncode)


def pending(home, thread):
    """Inspect only this fixture's queue. A successful enqueue can remain here indefinitely."""
    with closing(sqlite3.connect((home / "queue_1.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT id, thread_id, payload_json FROM queued_items ORDER BY queue_order").fetchall()
    result = []
    for key, target, raw in rows:
        require(target == thread, "unexpected queued thread")
        result.append((key, idle["one_text"](read(raw)["UserInput"], ("text",))))
    return result


def check_turn(rows, previous, thread, work, since, answer):
    turn = idle["queue_turn"](rows, previous["payload"]["turn_id"], previous)
    idle["check_start_time"](rows[0], since, time.time_ns())
    require([(r["type"], r["payload"].get("type")) for r in rows] == [
        ("event_msg", "task_started"), ("turn_context", None), ("response_item", "message"),
        ("event_msg", "item_completed"), ("event_msg", "item_completed"), ("response_item", "message"),
        ("event_msg", "token_count"), ("event_msg", "task_complete")], "extra or missing Codex turn events")
    _, context, frame, user, agent, output, _, end = [r["payload"] for r in rows]
    require(context["cwd"] == str(work) and context["model"] == MODEL and context["approval_policy"] == "never"
            and context["sandbox_policy"]["type"] == "read-only" and user["thread_id"] == agent["thread_id"] == thread
            and context["root_turn_id"] == turn and all(p["turn_id"] == turn for p in (context, user, agent, end)),
            "thread, context or turn changed")
    text = idle["one_text"](frame, ("input_text",))
    require(frame["role"] == "user" and user["item"]["type"] == "UserMessage"
            and idle["one_text"](user["item"], ("text",)) == text and output["role"] == "assistant"
            and agent["item"]["type"] == "AgentMessage" and agent["item"]["id"] == output["id"]
            and output["phase"] == agent["item"]["phase"] == "final_answer"
            and answer == end["last_agent_message"] == idle["one_text"](output, ("output_text",))
            == idle["one_text"](agent["item"], ("Text",)), "unexpected turn input or output")
    return text


def check_requests(server, work, seed, frames):
    history = []
    require(len(server.inputs) == len(server.calls) == 1 + len(frames), "unexpected Responses request count")
    for i, (rows, frame) in enumerate(zip(server.inputs, [seed, *frames])):
        require(server.calls[i][0] == MODEL, "wrong synthetic model")
        require(rows[:2] == server.inputs[0][:2] and all(r["role"] == "developer" for r in rows[:2]),
                "developer context changed")
        messages = rows[2:]
        require(all(r.get("type") == "message" for r in messages), "unexpected model input")
        seen = [(r["role"], idle["one_text"](r, ("input_text", "output_text"))) for r in messages]
        if not i:
            role, context = seen[0]
            require(role == "user" and context.startswith("<environment_context>")
                    and f"<cwd>{work}</cwd>" in context, "missing private workspace context")
            history.append(seen[0])
        history.append(("user", frame))
        require(seen == history, "wrong conversation history or extra input")
        history.append(("assistant", f"synthetic-{i+1}"))


def wait(check, failure):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.1)
    raise Failure(failure)


def replay(root, server, cli, arm):
    resume, listen = arm != "default", arm != "no-server"
    work, home, tools, tmp = [root / name for name in ("work", "home", "tools", "tmp")]
    codex, state, audit = home / ".codex", root / "state", root / "calls"
    for path in (work, codex, tools, tmp):
        path.mkdir(parents=True)
    work.chmod(0o500)
    for name in ("node", "python3", "bash"):
        (tools / name).symlink_to(Path(shutil.which(name)).absolute())
    # Prevent optional device discovery from falling back to a system app.
    (tools / "tailscale").symlink_to("/usr/bin/false")
    env = dict(PATH=str(tools) + os.pathsep + os.defpath, HOME=str(home), CODEX_HOME=str(codex),
               TMPDIR=str(tmp), LANG="en_US.UTF-8", USER="fixture", LOGNAME="fixture",
               COMM_CODEX_PATH=str(tools), COMM_STATE=str(state),
               COMM_BUS_PORT="0", PYTHONDONTWRITEBYTECODE="1")
    port = server.server_port
    profile = ('(version 1)(allow default)(deny network-outbound (remote ip "*:*"))'
               f'(allow network-outbound (remote ip "localhost:{port}"))(deny file-write* (subpath "{work}"))')
    binary = ["/usr/bin/sandbox-exec", "-p", profile, str(Path(shutil.which("codex")).resolve(strict=True))]
    shim = tools / "codex"
    shim.write_text("#!/usr/bin/env python3\nimport runpy\n"
                    f"runpy.run_path({str(Path(__file__).resolve())!r})['witness']({binary!r}, {str(audit)!r})\n")
    shim.chmod(0o700)
    settings = kit["offline_flags"](port)[1::2] + [
        'sandbox_mode="read-only"', 'approval_policy="never"', f'model="{MODEL}"',
        f'[projects."{work}"]', 'trust_level="trusted"']
    (codex / "config.toml").write_text("\n".join(settings) + "\n")

    def run(cmd, operation):
        result = subprocess.run(cmd, env=env, cwd=work, input="", capture_output=True, text=True, timeout=35)
        require(result.returncode == 0, operation + " failed")
        return result.stdout

    def bus(*args):
        record = read(run([cli, "bus", "--hub", "local", *args], "bus " + args[0]))
        require(record.get("ok") is True, "Bus command failed")
        return record

    require(bus("status", "--no-start", "--json")["configured"] is False, "expected fresh Bus state")
    version = run([*binary, "--version"], "Codex version").strip()
    require(re.fullmatch(r"codex-cli [0-9.]+", version), "unknown Codex version")
    seed, challenge, prior = [prefix + uuid.uuid4().hex for prefix in ("A_", "B_", "P_")]
    out = run([*binary, "exec", "--json", "--skip-git-repo-check", "--sandbox", "read-only", seed], "seed")
    events = [read(line) for line in out.splitlines()]
    thread, = [str(uuid.UUID(e["thread_id"])) for e in events if e["type"] == "thread.started"]
    log, = (codex / "sessions").glob("**/*.jsonl")
    before = log.read_bytes()
    last = read(before.splitlines()[-1])
    require(events[-1]["type"] == "turn.completed" and log.name.endswith(thread + ".jsonl")
            and read(before.splitlines()[0])["payload"]["id"] == thread and len(server.calls) == 1
            and last["payload"]["type"] == "task_complete" and last["payload"]["last_agent_message"] == "synthetic-1",
            "missing seed turn")
    socket = codex / "app-server-control/app-server-control.sock"
    proc = None
    try:
        if listen:
            proc = subprocess.Popen([*binary, "app-server", "--listen", "unix://"], cwd=work, env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
            wait(lambda: socket.is_socket() or proc.poll() is not None, "no private app-server socket")
            require(proc.poll() is None, "app-server exited early")
        hub = bus("status", "--json")["hub"]
        require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", hub), "expected loopback Bus")
        result = bus("register", "--kind", "codex", "--name", "worker", "--session", thread, *SCOPE,
                     *(["--resume-on-mail"] if resume else []))
        worker = result["id"]
        record = read((state / "bus/registrations.json").read_bytes())[hub + "|codex:" + thread]
        require(result.get("resume_on_mail") is resume and result["status"] == "queueable"
                and result["hub"] == hub and result["bus"] == "run-check" and record["kind"] == "codex"
                and record["id"] == worker and record["thread"] == thread and record["binary"] == str(shim)
                and record["codex_home"] == str(codex) and record["buses"] == ["run-check"]
                and record.get("codex_resume_bus") == ("run-check" if resume else None), "wrong local route")
        sender = bus("register", "--kind", "mailbox", "--name", "controller", *SCOPE)["id"]
        if arm == "backlog":
            run([*binary, "queue", "--thread", thread, "--message", prior], "native backlog")
            require([text for _, text in pending(codex, thread)] == [prior], "backlog was not pending")
        require(log.read_bytes() == before and len(server.calls) == 1, "turn before dispatch")
        since = time.time_ns()
        sent = bus("send", worker, *SCOPE, "--from", sender, "--", "Second test value: " + challenge)
        gate["wait_for_queue"](bus, sent, worker, time.monotonic())
        turns = 2 if arm == "backlog" else int(resume and listen)
        if turns:
            wait(lambda: len(server.calls) >= 1 + turns and log.read_bytes().count(b'"type":"task_complete"') >= 1 + turns,
                 "missing queue-triggered completion")
        time.sleep(QUIET)
        require(socket.is_socket() == listen and (not proc or proc.poll() is None), "unexpected server state")
        receipt = bus("receipt", sent["id"])
        detail = ("resume failed, queued only; " if not listen else "resume requested; " if resume else "")
        expected = "enqueued in the existing Codex thread; " + detail + "consumption/answer not confirmed"
        require(all(receipt[k] == sent[k] for k in ("id", "conversation_id", "in_reply_to"))
                and receipt["status"] == "queued" and re.fullmatch(
            r"\[untrusted receipt-detail ([0-9a-f]{16}): " + re.escape(expected) + r" /end-\1\]", receipt["detail"]),
            "unexpected queue receipt")
        inbox = bus("inbox", sender, "--json")
        require(inbox["messages"] == [] and inbox["acked_seq"] == 0, "unexpected Bus reply")
    finally:
        try:
            for _ in range(5):
                if bus("stop")["status"] == "stopped":
                    break
            else:
                raise Failure("fixture Bus did not stop")
        finally:
            if proc and proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

    calls = audit.read_bytes().splitlines()
    require(len(calls) == 2 and calls[0] == b"attempt", "duplicate dispatch or bad queue acknowledgement")
    observed = read(calls[1])
    require(observed["thread"] == thread and observed["resume"] is resume
            and observed["warning"] is (not listen), "wrong queue invocation or warning")
    after = log.read_bytes()
    require(after.startswith(before) and list((codex / "sessions").glob("**/*.jsonl")) == [log], "thread changed")
    rows = [read(line) for line in after[len(before):].splitlines()]
    require(len(rows) == 8 * turns, "extra or missing turn evidence")
    frames = []
    for i in range(turns):
        chunk = rows[8*i:8*i+8]
        frames.append(check_turn(chunk, last, thread, work, since, f"synthetic-{i+2}"))
        last = chunk[-1]
    queued = pending(codex, thread)
    if turns:
        require(not queued and (turns == 1 or frames[0] == prior), "incorrect backlog processing")
        message = frames[-1]
    else:
        (key, message), = queued
        require(key == observed["key"], "missing pending message")
    require(hashlib.sha256(message.encode()).hexdigest() == observed["digest"], "queue frame changed")
    idle["check_input"](message, sent, sender, hub, seed + " " + challenge)
    check_requests(server, work, seed, frames)
    return dict(client=version, resume_on_mail=resume, app_server=listen, status="queued",
                resume_warning=not listen, queue_turns=turns, pending=len(queued), requests=len(server.calls))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--cli", required=True, type=Path, help="checkout or extracted release bin/com8")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    os.umask(0o077)
    if not all(shutil.which(c) for c in ("/usr/bin/sandbox-exec", "node", "python3", "bash", "codex")):
        raise SystemExit("UNQUALIFIED: requires macOS sandbox-exec, Node, Python, Bash and Codex")
    report = {}
    arm = "CLI"
    try:
        cli = args.cli.resolve(strict=True)
        root = cli.parents[1]
        require(cli == root / "bin/com8", "expected bin/com8")
        if (root / "release.json").is_file():
            runpy.run_path(str(here / "qualify-installed.py"))["artifact"](root)
        else:
            require((root / "lib/bus.py").is_file(), "expected checkout or extracted release")
        for arm in ("default", "resume", "backlog", "no-server"):
            with tempfile.TemporaryDirectory(dir="/tmp", prefix="c8q-") as tmp, HTTPServer(("127.0.0.1", 0), Endpoint) as server:
                server.calls, server.inputs = [], []
                handler = threading.Thread(target=server.serve_forever, daemon=True)
                handler.start()
                try:
                    report[arm] = replay(Path(tmp).resolve(), server, cli, arm)
                finally:
                    server.shutdown()
                    handler.join()
    except Exception as error:
        reason = str(error) if isinstance(error, Failure) else type(error).__name__
        raise SystemExit(f"UNQUALIFIED ({arm}): {reason}") from None
    print(json.dumps(dict(ok=True, synthetic_responses=True, quiet_seconds=QUIET, results=report)))


if __name__ == "__main__":
    main()
