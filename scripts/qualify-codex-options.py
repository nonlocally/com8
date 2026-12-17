#!/usr/bin/env python3
"""Optional macOS replay with the real Codex CLI and a synthetic local Responses service."""
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import threading


class Responses(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.respond(request)

    def respond(self, request):
        calls = self.server.calls
        calls.append([request.get("model"), (request.get("reasoning") or {}).get("effort")])
        index = len(calls)
        # Deliberately disagree with the request. There is no actual inference.
        response = dict(id=f"resp_{index}", object="response", model="fixture-response",
                        reasoning={"effort": "low"})
        item = dict(id=f"msg_{index}", type="message", role="assistant", phase="final_answer",
                    content=[dict(type="output_text", text=self.answer(index))])
        events = [dict(type="response.created", response=dict(response, status="in_progress")),
                  dict(type="response.output_item.done", output_index=0, item=item),
                  dict(type="response.completed", response=dict(response, status="completed", output=[item]))]
        data = "".join(f"event: {row['type']}\ndata: {json.dumps(row)}\n\n" for row in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def answer(self, index):
        return f"synthetic-{index}"


def offline_flags(port):
    config = ['model_provider="offline"', 'model_providers.offline.name="Offline"',
              f'model_providers.offline.base_url="http://127.0.0.1:{port}/v1"',
              'model_providers.offline.wire_api="responses"',
              'model_providers.offline.request_max_retries=0', 'model_providers.offline.stream_max_retries=0',
              'analytics.enabled=false', 'check_for_update_on_startup=false']
    return [part for setting in config for part in ("-c", setting)]


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def replay(root, server, cli):
    project, home, tools = root / "project", root / "home", root / "bin"
    for folder in (project, home / ".codex", tools, root / "tmp"):
        folder.mkdir(parents=True)
    for name in ("node", "python3"):
        (tools / name).symlink_to(Path(shutil.which(name)).absolute())
    env = dict(HOME=str(home), CODEX_HOME=str(home / ".codex"), TMPDIR=str(root / "tmp"),
               PATH=str(tools) + os.pathsep + os.defpath, LANG="en_US.UTF-8",
               COMM_STATE=str(root / "state"), COMM_CODEX_PATH=str(tools))
    port = server.server_port
    policy = f'(version 1)(allow default)(deny network*)(allow network-outbound (remote ip "localhost:{port}"))'
    codex = ["/usr/bin/sandbox-exec", "-p", policy, str(Path(shutil.which("codex")).absolute())]
    version = subprocess.check_output([*codex, "--version"], env=env, cwd=project, text=True,
                                      stderr=subprocess.DEVNULL, timeout=15).strip()
    # Add only fixture routing. COM8 supplies all model, effort and resume options.
    prefix = shlex.join([*codex, "exec", *offline_flags(port)])
    events = root / "events"
    shim = tools / "codex"
    shim.write_text('#!/bin/bash\nset -euo pipefail\ntest "$1" = exec\nshift\n'
                    + prefix + ' "$@" | /usr/bin/tee -a ' + shlex.quote(str(events)) + "\n")
    shim.chmod(0o700)

    def run(key, model, effort, parent=None, refusal=None):
        cmd = [cli, "native", "codex", "run", "--request-id", key, "--dir", str(project),
               "--model", model, "--effort", effort, "--timeout", "90", "--stdin"]
        if parent:
            cmd.extend(["--resume", parent])
        proc = subprocess.run(cmd, cwd=project, env=env, text=True, capture_output=True,
                              input="Reply OK without tools.", timeout=105)
        record = json.loads(proc.stdout)
        if refusal:
            require(proc.returncode == 1 and refusal in record.get("error", ""), "expected " + refusal)
        else:
            require(proc.returncode == 0 and record["status"] == "completed", "turn failed: " + key)
            require(record["requested_model"] == model and record["requested_effort"] == effort
                    and "model" not in record and "effort" not in record, "incorrect request receipt")
        return record

    first = ("first", "gpt-5.4", "high")
    second = ("second", "gpt-5.3-codex", "xhigh", "first")
    start = run(*first)
    require(run(*first) == start, "changed saved answer")
    run("first", first[1], "low", refusal="different task")
    require(len(server.calls) == 1, "retry reached the endpoint")
    resumed = run(*second)
    require(start["thread_id"] == resumed["thread_id"] and start["reply"] == "synthetic-1"
            and resumed["reply"] == "synthetic-2", "missing exact continuation")
    require(run(*second) == resumed, "changed saved continuation")
    run("stale", first[1], first[2], "first", refusal="latest")
    require(server.calls == [list(first[1:]), list(second[1:3])], "unexpected request count or settings")
    # Observe normalization separately. Different clients can choose different defaults.
    trial = run("fallback", "synthetic-v1", "ultra", "second")
    require(trial["thread_id"] == start["thread_id"] and len(server.calls) == 3, "unexpected fallback turn")
    # Inspect only this disposable thread. Context records can differ from
    # what the client sends, and may be unavailable on other client builds.
    contexts = []
    for path in (home / ".codex/sessions").glob("**/*-" + start["thread_id"] + ".jsonl"):
        for line in path.read_bytes().splitlines():
            row = json.loads(line)
            if row.get("type") == "turn_context":
                contexts.append([row["payload"].get(key) for key in ("model", "effort")])
    rows = [json.loads(line) for line in events.read_bytes().splitlines() if line.strip()]
    fields = sorted({key for row in rows for key in ("model", "effort", "reasoning_effort") if key in row})
    return dict(client=version, exact_resume=True, retries_and_stale_posts=0, first_two_requests=server.calls[:2],
                fallback_requested=["synthetic-v1", "ultra"], fallback_sent=server.calls[2],
                fallback_context=contexts[-1] if len(contexts) == 3 else None,
                top_level_exec_fields=fields, response_model_visible="fixture-response" in events.read_text(),
                synthetic_responses=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, default=Path(__file__).resolve().parents[1] / "bin/com8")
    args = parser.parse_args()
    if not all(shutil.which(name) for name in ("/usr/bin/sandbox-exec", "codex", "node", "python3")):
        raise SystemExit("UNQUALIFIED: requires macOS sandbox-exec, local Codex, Node and Python")
    with tempfile.TemporaryDirectory(prefix="c8-options-") as tmp, HTTPServer(("127.0.0.1", 0), Responses) as server:
        server.calls = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            print(json.dumps(replay(Path(tmp).resolve(), server, args.cli.resolve(strict=True))))
        finally:
            server.shutdown()
