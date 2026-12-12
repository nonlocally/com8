#!/usr/bin/env python3
"""Exercise a bounded child across fresh installed COM8 clients, without inference."""
import argparse
import contextlib
import fcntl
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import queue
import runpy
import secrets
import shlex
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time


HERE = Path(__file__).resolve().parent
installation = runpy.run_path(str(HERE / "qualify-installed.py"))
options = runpy.run_path(str(HERE / "qualify-codex-options.py"))
require = installation["require"]
artifact = installation["artifact"]
PREFIX = "mcp__plugin_communicate_communicate__"


class Loopback(ThreadingHTTPServer):
    daemon_threads = False

    def get_request(self):
        client, address = super().get_request()
        client.settimeout(15)
        return client, address

    def server_bind(self):
        # The fixture needs no DNS lookup of the machine's hostname.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


class Endpoint(options["Responses"]):
    def do_POST(self):
        if self.path.split("?")[0] != "/v1/messages":
            return super().do_POST()
        # Give Claude Code exactly one scripted tool call, then end the turn.
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        calls = self.server.messages
        use = not calls and [t["name"] for t in request.get("tools", [])] == [self.server.tool]
        calls.append(request)
        message = dict(id="msg_" + str(len(calls)), type="message", role="assistant", content=[],
                       model=request["model"], stop_reason=None, stop_sequence=None,
                       usage=dict(input_tokens=10, output_tokens=0))
        if use:
            block = dict(type="tool_use", id=self.server.tool_id, name=self.server.tool, input={})
            delta = dict(type="input_json_delta", partial_json=json.dumps(self.server.lookup))
        else:
            block = dict(type="text", text="")
            delta = dict(type="text_delta", text="END")
        rows = [dict(type="message_start", message=message),
                dict(type="content_block_start", index=0, content_block=block),
                dict(type="content_block_delta", index=0, delta=delta),
                dict(type="content_block_stop", index=0),
                dict(type="message_delta", delta=dict(stop_reason="tool_use" if use else "end_turn",
                                                     stop_sequence=None), usage=dict(output_tokens=10)),
                dict(type="message_stop")]
        data = "".join(f"event: {row['type']}\ndata: {json.dumps(row)}\n\n" for row in rows).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def respond(self, request):
        users = [row.get("content") for row in request.get("input", []) if row.get("role") == "user"]
        self.server.inputs.append(users[-1] if users else None)
        super().respond(request)

    def answer(self, index):
        self.server.pending.set()
        if not self.server.release.wait(90):
            raise TimeoutError("child response was never released")
        return self.server.answer


def fixture(root, runtime, server):
    q = installation["Qualification"](root, {})
    tools = root / "tools"
    for name in ("codex", "claude"):
        command = tools / name
        command.unlink()  # Replace the disposable install harness's two client stubs only.
        command.symlink_to(Path(shutil.which(name)).absolute())
    for path in (root / "project", q.home / ".codex", q.home / ".claude", root / "run"):
        path.mkdir(mode=0o700)
    q.env.update(CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1",
                 ENABLE_TOOL_SEARCH="false", COM8_SELF="test-parent")
    port = server.server_port
    policy = ('(version 1)(allow default)(deny network*)'
              '(deny mach-lookup (global-name "com.apple.securityd"))'
              '(deny process-exec (literal "/usr/bin/security"))'
              f'(allow network-outbound (remote ip "localhost:{port}"))')
    q.prefix = ["/usr/bin/sandbox-exec", "-p", policy]
    q.cwd = root / "project"
    q.flags = options["offline_flags"](port) + ["-c", "model_providers.offline.supports_websockets=false"]
    q.codex = str(Path(shutil.which("codex")).absolute())
    q.version = subprocess.check_output([*q.prefix, q.codex, "--version"], env=q.env, cwd=q.cwd,
                                        stderr=subprocess.DEVNULL, text=True, timeout=15).strip()
    q.child = root / "launches"
    staged = root / "candidate"
    checked = artifact(runtime)
    shutil.copytree(runtime, staged, symlinks=True)
    setup = subprocess.run([*q.prefix, staged / "bin/com8", "setup", "--codex", "--claude",
                            "--no-service", "--yes"], cwd=q.cwd, env=q.env, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=150)
    require(setup.returncode == 0, "disposable installation failed")
    staged.rename(root / "relocated")
    q.runtime = q.installed()
    q.snapshot = installation["files"](q.runtime)
    manifest = json.loads((runtime / "release.json").read_text())["files"]
    # Setup relinks dependencies in a private store. The application and
    # vendored files retain their paths. Check those and local link targets.
    for name, digest in manifest.items():
        if name.startswith(("vendor/", "src/")) or name in ("package.json", "LICENSE"):
            require(q.snapshot[name].get("sha256") == digest, "installed payload mismatch")
    for name, row in q.snapshot.items():
        if "link" in row:
            require(installation["within"](q.runtime / name, q.runtime), "link outside installation")
    # Resolve only the child's executable through this shim. It adds fixture
    # routing and counts launches, leaving request options to installed COM8.
    command = tools / "codex"
    command.unlink()
    command.write_text('#!/bin/bash\nset -euo pipefail\ntest "$1" = exec\nshift\n'
                       + "echo launched >> " + shlex.quote(str(q.child)) + "\nexec "
                       + shlex.join([q.codex, "exec", *q.flags]) + ' "$@"\n')
    command.chmod(0o700)
    q.env["COMM_CODEX_PATH"] = str(tools)
    return q, checked


class Controller:
    """Use the actual Codex app-server client API, without a parent model turn."""
    def __init__(self, q):
        self.q, self.sequence = q, 0

    def __enter__(self):
        self.p = subprocess.Popen([*self.q.prefix, self.q.codex, "app-server", "--stdio", *self.q.flags],
                                  env=self.q.env, cwd=self.q.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, start_new_session=True)
        self.rows = queue.Queue()
        def read():
            for line in self.p.stdout:
                self.rows.put(line)
            self.rows.put(None)
        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()
        return self

    def __exit__(self, *args):
        with contextlib.suppress(BrokenPipeError):
            self.p.stdin.close()
        try:
            self.p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.p.terminate()
            try:
                self.p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait(timeout=5)
        self.reader.join(timeout=2)
        if not self.reader.is_alive():
            self.p.stdout.close()

    def rpc(self, method, params, *, wait=True):
        self.sequence += 1
        row = dict(method=method, params=params)
        if method != "initialized":
            row["id"] = self.sequence
        self.p.stdin.write(json.dumps(row).encode() + b"\n")
        self.p.stdin.flush()
        if not wait:
            return
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            raw = self.rows.get(timeout=max(.01, deadline - time.monotonic()))
            require(raw, "app server stopped during " + method)
            reply = json.loads(raw)
            if "id" not in reply:
                continue
            require("method" not in reply and reply["id"] == self.sequence and "result" in reply,
                    "unexpected app-server response to " + method)
            return reply["result"]
        raise TimeoutError(method)

    def discover(self):
        self.rpc("initialize", dict(clientInfo=dict(name="installed_child", version="1"),
                                    capabilities=dict(experimentalApi=True)))
        self.rpc("initialized", {}, wait=False)
        thread = self.rpc("thread/start", dict(cwd=str(self.q.cwd), ephemeral=True, sandbox="read-only"))
        self.tid = thread["thread"]["id"]
        servers = self.rpc("mcpServerStatus/list", dict(threadId=self.tid))["data"]
        [server] = [row for row in servers if row["name"] == "communicate"]
        tools = server["tools"]
        self.tools = set(tools)
        require({"codex_run", "codex_result", "codex_submit", "agy_submit",
                 "native_owner", "native_handoff"} <= tools.keys(),
                "installed worker tools missing")
        require({"model", "effort"} <= tools["codex_run"]["inputSchema"]["properties"].keys(),
                "installed server lacks explicit Codex options")
        return len(tools)

    def call(self, name, args, *, wait=True, refusal=None):
        payload = dict(threadId=self.tid, server="communicate", tool=name, arguments=args)
        result = self.rpc("mcpServer/tool/call", payload, wait=wait)
        if not wait:
            return
        require(result.get("isError", False) is bool(refusal), "unexpected outcome of " + name)
        [part] = result["content"]
        value = json.loads(part["text"])
        require(value["request_id"] == args["request_id"], "reply for another request")
        if refusal:
            require(value.get("ok") is False and value["status"] == "failed" and refusal in value["error"],
                    "unexpected refusal of " + name)
        return value


def claude_call(q, server, tools, name, request):
    server.messages, server.tool = [], PREFIX + name
    server.lookup, server.tool_id = request, "toolu_" + secrets.token_hex(10)
    env = dict(q.env, ANTHROPIC_BASE_URL=f"http://127.0.0.1:{server.server_port}",
               ANTHROPIC_API_KEY="synthetic-loopback-only", DISABLE_TELEMETRY="1")
    disabled = ",".join(PREFIX + tool for tool in sorted(tools - {name}))
    cmd = [*q.prefix, "claude", "--setting-sources", "user", "--settings", '{"disableAllHooks":true}',
           "--tools", "", "--allowedTools", server.tool, "--disallowedTools", disabled,
           "--permission-mode", "dontAsk", "--output-format", "stream-json", "--verbose",
           "--no-session-persistence", "--model", "sonnet", "--system-prompt", "Use the local COM8 tool.",
           "-p", "Use " + name + " for " + request["request_id"]]
    result = subprocess.run(cmd, cwd=q.cwd, env=env, capture_output=True, stdin=subprocess.DEVNULL, timeout=240)
    require(result.returncode == 0, "Claude Code could not invoke " + name)
    rows = [json.loads(line) for line in result.stdout.splitlines() if line]
    return claude_receipt(rows, server)


def exchange(messages, server):
    blocks = [(role, block) for role, content in messages if isinstance(content, list)
              for block in content if block["type"] in ("tool_use", "tool_result")]
    require([(role, block["type"]) for role, block in blocks] ==
            [("assistant", "tool_use"), ("user", "tool_result")], "unexpected Claude tool order")
    (_, invoked), (_, receipt) = blocks
    require(invoked["name"] == server.tool and invoked["id"] == server.tool_id
            and invoked["input"] == server.lookup, "wrong Claude invocation")
    require(receipt["tool_use_id"] == server.tool_id and receipt.get("is_error", False) is False,
            "missing Claude tool receipt")
    [content] = receipt["content"]
    require(content["type"] == "text", "unexpected tool response type")
    return content["text"]


def claude_receipt(rows, server):
    [init] = [row for row in rows if row.get("subtype") == "init"]
    require(any(info.get("name") == "plugin:communicate:communicate" and info["status"] == "connected"
                and info.get("source") == "plugin" for info in init["mcp_servers"]), "plugin did not connect")
    [final] = [row for row in rows if row["type"] == "result"]
    require(final.get("permission_denials") == [] and final["subtype"] == "success"
            and final.get("is_error") is False, "failed Claude client turn")
    require(len(server.messages) == 2 and all([tool["name"] for tool in r["tools"]] == [server.tool]
                                              for r in server.messages), "unexpected Claude tool exposure")
    client = [row for row in rows if row["type"] in ("user", "assistant") or row in (init, final)]
    require(client[0] is init and client[-1] is final and init.get("session_id")
            and all(row["session_id"] == init["session_id"] for row in client), "wrong Claude session")
    local = exchange([(row["type"], row["message"]["content"]) for row in client[1:-1]], server)
    wire = exchange([(row["role"], row["content"]) for row in server.messages[1]["messages"]], server)
    require(local == wire, "local and outbound tool results differ")
    return init["claude_code_version"], json.loads(local)


def exercise(q, server):
    request = {"request_id": "check-" + secrets.token_hex(10)}
    task = dict(request, model="gpt-5.4", effort="high", dir=str(q.cwd), timeout=150,
                message="Read only. Reply with a short result. Ω " + secrets.token_hex(16))
    owner = dict(request, provider="codex")
    with Controller(q) as parent:
        count = parent.discover()
        parent.call("codex_run", task, wait=False)
        require(server.pending.wait(70), "no child submission")
        # End only the disposable client we launched. Its MCP process may
        # outlive it. Do not assume EOF ends outstanding tool calls.
        require(parent.p.poll() is None, "first client exited before the interruption")
        parent.p.kill()
        parent.p.wait(timeout=10)
    require(parent.p.poll() is not None and not server.release.is_set(), "controller still present")
    with Controller(q) as successor:
        require(successor.discover() == count and successor.tid != parent.tid, "no fresh controller")
        running = successor.call("codex_result", request)
        require(running["status"] == "running" and running["ok"] is False, "lost pending request")
        require(successor.call("codex_run", task) == running, "pending retry changed state")
        successor.call("codex_run", dict(task, effort="low"), refusal="different task")
        successor.call("native_handoff", owner, refusal="requires a completed request")
        server.answer = "received-" + secrets.token_hex(24)
        server.release.set()
        until = time.monotonic() + 80
        while True:
            answer = successor.call("codex_result", request)
            if answer["status"] != "running":
                break
            require(time.monotonic() < until, "child did not complete")
            time.sleep(.4)
        require(answer["ok"] is True and answer["status"] == "completed" and answer["reply"] == server.answer
                and answer["thread_id"] not in (successor.tid, parent.tid)
                and answer["requested_model"] == task["model"] and answer["requested_effort"] == task["effort"],
                "wrong saved result")
        require(successor.call("native_owner", owner)["owner"] == "native", "missing native ownership")
        transfer = successor.call("native_handoff", owner)
        require(transfer["ok"] is True and transfer["status"] == "transferred"
                and transfer["owner"] == "terminal" and transfer["thread_id"] == answer["thread_id"]
                and transfer["terminal_argv"][-1] == answer["thread_id"],
                "ownership did not change")
        check = successor.call("native_owner", owner)
        require(check["owner"] == "terminal" and check["head_request_id"] == request["request_id"]
                and check["thread_id"] == answer["thread_id"], "ownership update did not persist")
        successor.call("native_handoff", owner, refusal="owner is terminal")
        successor.call("codex_run", dict(task, request_id="after-transfer", resume=request["request_id"]),
                       refusal="owner is terminal")
        require(successor.call("codex_result", request) == answer, "transfer changed the answer")
    version, recovered = claude_call(q, server, successor.tools, "codex_result", request)
    require(recovered == answer and len(server.calls) == 1, "different result on fresh Claude client")

    # Reverse the roles. One fresh Claude client can invoke only codex_run,
    # then another app-server client must recover the same result by ID.
    second = dict(task, request_id="other-" + secrets.token_hex(10), effort="xhigh",
                  message="Independent review. Ω " + secrets.token_hex(16))
    server.answer = "second-" + secrets.token_hex(24)
    _, saved = claude_call(q, server, successor.tools, "codex_run", second)
    require(saved["ok"] is True and saved["status"] == "completed" and saved["reply"] == server.answer
            and saved["thread_id"] != answer["thread_id"] and saved["request_id"] == second["request_id"]
            and saved["requested_model"] == second["model"] and saved["requested_effort"] == second["effort"],
            "different child result on Claude launch")
    with Controller(q) as reader:
        require(reader.discover() == count and reader.tid not in (parent.tid, successor.tid), "reused reader")
        require(reader.call("codex_result", {"request_id": second["request_id"]}) == saved,
                "Codex could not recover Claude's task")
        require(reader.call("codex_run", second) == saved, "completed replay changed result")
        require(reader.call("codex_result", request) == answer, "first answer changed")
    # A caller can also exit normally. The new reply does not exist when
    # the installed Claude client exits with the reservation in hand.
    server.pending.clear()
    server.release.clear()
    follow = dict(second, request_id="submit-" + secrets.token_hex(10),
                  resume=second["request_id"], message="Continue. Ω " + secrets.token_hex(16))
    key = {"request_id": follow["request_id"]}
    _, receipt = claude_call(q, server, reader.tools, "codex_submit", follow)
    require(receipt == dict(key, status="reserved", ok=True, dir=follow["dir"], resume=follow["resume"],
                            requested_model=follow["model"], requested_effort=follow["effort"])
            and receipt["ok"] is True and server.pending.wait(70) and not server.release.is_set(),
            "expected exactly one reservation before completion")
    with Controller(q) as last:
        require(last.discover() == count and last.tid not in (parent.tid, successor.tid, reader.tid),
                "no fresh controller for the reserved turn")
        status = last.call("codex_result", key)
        require(status == dict(receipt, status="running", ok=False) and status["ok"] is False,
                "expected the unfinished continuation")
        last.call("codex_submit", follow, refusal="already exists")
        server.answer = "resumed-" + secrets.token_hex(24)
        server.release.set()
        until = time.monotonic() + 80
        while True:
            continued = last.call("codex_result", key)
            if continued["status"] != "running":
                break
            require(time.monotonic() < until, "reserved turn did not complete")
            time.sleep(.4)
        require(continued == dict(receipt, status="completed", reply=server.answer, thread_id=saved["thread_id"])
                and continued["ok"] is True, "wrong reserved answer or session")
        last.call("codex_submit", follow, refusal="already exists")
        require(last.call("codex_result", {"request_id": follow["resume"]}) == saved,
                "background turn replaced the earlier result")
    tasks = [task, second, follow]
    require(server.inputs == [[dict(type="input_text", text=t["message"])] for t in tasks],
            "child received another task")
    require(server.calls == [[t["model"], t["effort"]] for t in tasks], "unexpected wire requests")
    require(q.child.read_text().splitlines() == ["launched"] * len(tasks), "unexpected child launch count")
    return dict(tools=count, codex=q.version, claude_code=version, first_exited_before_reply=True, observed_running=True,
                answer_preserved_after_transfer=True, claude_read_codex=True, codex_read_claude=True,
                normal_exit_before_answer=True, reserved_resume=True, launches=len(tasks),
                requests=len(server.calls), synthetic_responses=True)


def drain(root):
    # A failed observer must release the synthetic reply before the private
    # home disappears. A running writer holds the request lock through save.
    records = root / "state/codex-runs"
    deadline = time.monotonic() + 165
    while time.monotonic() < deadline:
        for path in records.glob("*.lock"):
            with path.open("rb") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    break
        else:
            return
        time.sleep(.2)
    raise TimeoutError("disposable native writer still active")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path)
    args = parser.parse_args()
    require(all(shutil.which(p) for p in ("/usr/bin/sandbox-exec", "node", "codex", "claude")),
            "UNQUALIFIED: needs macOS sandbox-exec, Node, Codex and Claude Code")
    with tempfile.TemporaryDirectory(prefix="c8child-", dir="/tmp") as tmp, \
            Loopback(("127.0.0.1", 0), Endpoint) as server:
        server.calls, server.inputs, server.messages = [], [], []
        server.answer = "aborted"
        server.pending, server.release = threading.Event(), threading.Event()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            q, checked = fixture(Path(tmp).resolve(), args.runtime.resolve(strict=True), server)
            report = exercise(q, server)
            require(not q.blocked.exists(), "unexpected service or external tool invocation")
            require(installation["files"](q.runtime) == q.snapshot, "release changed")
        finally:
            server.release.set()
            try:
                drain(Path(tmp))
            finally:
                server.shutdown()
    print(json.dumps(dict(report, source=checked["source"]["commit"])))


if __name__ == "__main__":
    main()
