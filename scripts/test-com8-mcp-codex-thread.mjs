#!/usr/bin/env node
// The MCP codex_ask `thread` names a file in the codex state folder, so the
// tool refuses anything but letters, digits and . _ - before the CLI runs.
// Exercise codex_run and codex_result through the CLI with the same fake
// provider. Exercise the Antigravity pair with a separate fixture using
// the same request IDs. No real providers, ssh or network run.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { chmodSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, renameSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));
const entry = process.env.COM8_MCP_TEST_ENTRY || path.join(root, "packages/communicate/src/cli.mjs");
const temp = realpathSync(mkdtempSync(path.join(os.tmpdir(), "com8-mcp-thread-")));
const bin = path.join(temp, "bin");
mkdirSync(bin);
mkdirSync(path.join(temp, "canary"));
writeFileSync(path.join(temp, "canary", "keep"), "");
const threadId = "11111111-1111-4111-8111-111111111111";
const selectedThread = "22222222-2222-4222-8222-222222222222";
const heldThread = "33333333-3333-4333-8333-333333333333";
const heldConversation = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
// The client cannot know the answer on submission. Only the test can
// release this provider, after verifying the receipt and running record.
const holdTurn = `
if Path.cwd().name == "background":
    import time
    end = time.monotonic() + 15
    while not Path("release").exists():
        if time.monotonic() > end:
            raise SystemExit(96)
        time.sleep(.01)
`;
writeFileSync(path.join(bin, "codex"), `#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with open(Path.home() / "launches", "a") as log:
    print("codex", file=log)
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.0.0-fixture")
    raise SystemExit(0)
assert sys.argv[1] == "exec"
with open(os.path.join(os.environ["HOME"], "calls.jsonl"), "a") as stream:
    print(json.dumps({"argv": sys.argv[1:], "message": sys.stdin.read(), "cwd": os.getcwd()}), file=stream)
sessions = Path.home() / ".codex" / "sessions"
sessions.mkdir(parents=True, exist_ok=True)
thread = "${selectedThread}" if Path.cwd().name == "selected" else "${threadId}"
${holdTurn}
if Path.cwd().name == "background":
    thread = "${heldThread}"
(sessions / ("rollout-" + thread + ".jsonl")).touch()
print(json.dumps({"type":"thread.started", "thread_id":thread}))
if (Path.home() / "wrong-turn").exists():
    print('{"type":"turn.started","turn_id":"one"}')
    print('{"type":"item.completed","turn_id":"two","item":{"type":"agent_message","text":"wrong answer"}}')
    print('{"type":"turn.completed","turn_id":"two"}')
    sys.exit(0)
print('{"type":"turn.started"}')
print('{"type":"item.completed","item":{"type":"agent_message","phase":"final_answer","text":"fixture reply"}}')
print('{"type":"turn.completed"}')
`);
writeFileSync(path.join(bin, "ssh"), "#!/bin/sh\necho 'fixture: no ssh' >&2\nexit 97\n");
chmodSync(path.join(bin, "codex"), 0o755);
chmodSync(path.join(bin, "ssh"), 0o755);
const conversationId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
writeFileSync(path.join(bin, "agy"), `#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with open(Path.home() / "launches", "a") as log:
    print("agy", file=log)
argv = sys.argv[1:]
turn = 2 if "--conversation" in argv else 1
line, = sys.stdin
with open(Path.home() / "agy.jsonl", "a") as stream:
    print(json.dumps({"argv": argv, "input": json.loads(line)}), file=stream)
cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
${holdTurn}
if Path.cwd().name == "background":
    cid = "${heldConversation}"
print(json.dumps({"event":"init", "conversation_id":cid, "init":{
    "cwd":os.getcwd(), "model":argv[argv.index("--model")+1], "permission_mode":"request-review"}}))
print(json.dumps({"event":"result", "result":{"conversation_id":cid, "num_turns":turn,
    "response":"another answer", "status":"SUCCESS"}}))
`);
chmodSync(path.join(bin, "agy"), 0o755);
const env = { ...process.env, HOME: temp, COMM_STATE: path.join(temp, "state"), COMMUNICATE_DATA: path.join(temp, "data"),
  COM8_SOCK_DIR: path.join(temp, "sockets"), COM8_SESSIONS_DIR: path.join(temp, "sessions"),
  COMM_CODEX_PATH: bin, COMM_AGY_PATH: bin, PATH: bin + path.delimiter + process.env.PATH };
for (const key of ["CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "CODEX_THREAD_ID", "TMUX", "TMUX_PANE"]) delete env[key];

const child = spawn(process.execPath, [entry, "serve"], { env, stdio: ["pipe", "pipe", "pipe"] });
let buffer = "", stderr = "", next = 0;
const pending = new Map();
child.stderr.on("data", (part) => { stderr += part; });
child.stdout.on("data", (part) => {
  buffer += part;
  let cut;
  while ((cut = buffer.indexOf("\n")) !== -1) {
    const line = buffer.slice(0, cut); buffer = buffer.slice(cut + 1);
    if (!line.trim()) continue;
    const message = JSON.parse(line), waiting = pending.get(message.id);
    if (waiting) { clearTimeout(waiting.timer); pending.delete(message.id); waiting.resolve(message); }
  }
});
const rpc = (method, params) => new Promise((resolve, reject) => {
  const id = ++next;
  const timer = setTimeout(() => { pending.delete(id); reject(Error(`${method} timed out: ${stderr}`)); }, 30000);
  pending.set(id, { resolve, timer });
  child.stdin.write(JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\n");
});
const listing = () => {
  const walk = (dir) => { try { return readdirSync(dir, { withFileTypes: true }).flatMap((e) => [path.join(dir, e.name), ...(e.isDirectory() ? walk(path.join(dir, e.name)) : [])]); } catch { return []; } };
  return [...walk(path.join(temp, "canary")), ...walk(path.join(temp, "state"))].sort().join("\n");
};

try {
  await rpc("initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "thread-fixture", version: "1" } });
  child.stdin.write(JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }) + "\n");
  for (const thread of ["/../../../canary/pwn", "../../../canary/pwn", path.join(temp, "canary", "abs"), "a/b", "", "evil\nname"]) {
    const before = listing();
    const answer = await rpc("tools/call", { name: "codex_ask", arguments: { device: "local", message: "hello", thread } });
    const shown = answer.error ? JSON.stringify(answer.error) : answer.result.content?.[0]?.text || "";
    assert(answer.error || answer.result.isError, `codex_ask accepted thread ${JSON.stringify(thread)}: ${shown}`);
    assert.match(shown, /letters, digits and \. _ -/, `the refusal of ${JSON.stringify(thread)} says why: ${shown}`);
    assert.equal(listing(), before, `thread ${JSON.stringify(thread)} wrote nothing`);
  }
  const answer = await rpc("tools/call", { name: "codex_ask", arguments: { device: "local", message: "hello", thread: "work-1" } });
  assert(!answer.result.isError, answer.result.content?.[0]?.text);
  assert.equal(answer.result.content[0].text.trim(), "fixture reply");
  assert.deepEqual(readdirSync(path.join(temp, "canary")), ["keep"]);
  assert.deepEqual(readdirSync(path.join(temp, "state", "codex")), ["local.work-1.id"]);
  const tools = (await rpc("tools/list", {})).result.tools;
  assert.equal(tools.find((tool) => tool.name === "codex_ask").inputSchema.properties.thread.pattern,
    "^[A-Za-z0-9._-]+$", "codex_ask publishes its thread rule");
  console.log("PASS: MCP codex_ask refuses a thread that is not a plain name, before anything is written");

  const project = path.join(temp, "project");
  mkdirSync(project);
  const task = { request_id: "review_1", dir: project, message: "--resume 'quotes' $(pwd)\nline two Ω 🔬\n" };
  const invoke = (name, args) => rpc("tools/call", { name, arguments: args });
  const getJSON = async (name, args) => {
    const { error, result } = await invoke(name, args);
    assert(!error, JSON.stringify(error));
    assert(!result.isError, result.content[0].text);
    return JSON.parse(result.content[0].text);
  };
  const runSchema = tools.find((tool) => tool.name === "codex_run").inputSchema;
  const runInput = runSchema.properties;
  assert.equal(runSchema.additionalProperties, false);
  assert.deepEqual(runSchema.required.toSorted(), ["dir", "message", "request_id"]);
  assert.equal(runInput.model.pattern, "^[A-Za-z0-9][A-Za-z0-9._:/-]*$");
  assert.deepEqual(runInput.effort.enum, ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]);
  assert.equal(runInput.timeout.maximum, 1800);
  assert.equal(runInput.request_id.pattern, tools.find((tool) => tool.name === "codex_result").inputSchema.properties.request_id.pattern);
  for (const name of ["native_owner", "native_handoff"]) {
    const schema = tools.find((tool) => tool.name === name).inputSchema;
    assert.deepEqual(schema.required.toSorted(), ["provider", "request_id"]);
    assert.deepEqual(schema.properties.provider.enum.toSorted(), ["agy", "codex"]);
    assert.equal(schema.properties.request_id.pattern, runInput.request_id.pattern);
    for (const args of [{ provider: "codex" }, { request_id: task.request_id },
      { provider: "other", request_id: task.request_id }, { provider: "agy", request_id: "../bad" }]) {
      const before = listing();
      const rejected = await invoke(name, args);
      assert(rejected.error || rejected.result.isError, name + " accepted invalid ownership arguments");
      assert.equal(listing(), before);
    }
  }
  for (const invalid of [{ request_id: "../file" }, { resume: "--flag" }, { dir: "." }, { timeout: 1.5 }, { timeout: 1801 },
    { model: "--flag" }, { model: "a b" }, { model: "a\n" }, { model: "a=b" }, { model: "" }, { model: null },
    { requested_model: "example" }, { requested_effort: "high" }, { model_reasoning_effort: "high" },
    { effort: "HIGH" }, { effort: "high\n" }, { effort: "" }, { effort: 1 }]) {
    const before = listing();
    const rejected = await invoke("codex_run", { ...task, ...invalid });
    assert(rejected.error || rejected.result.isError, JSON.stringify(invalid));
    assert.equal(listing(), before, "invalid task must not change state");
  }
  // UTF-8 encoding would silently turn a lone UTF-16 surrogate into U+FFFD.
  // Such a directory can really exist, so rejection must precede CLI launch.
  const replacement = path.join(temp, "replacement-\uFFFD");
  mkdirSync(replacement);
  for (const name of ["codex_run", "agy_run", "codex_submit", "agy_submit"]) {
    for (const bad of [{ message: "task\uD801" }, { model: "x\uDFFF" },
      { dir: path.join(temp, "replacement-\uD800") }]) {
      const before = listing();
      const args = { ...task, model: "fixture", request_id: "ill_formed", ...bad };
      const answer = await invoke(name, args);
      assert(answer.error || answer.result.isError, name + " accepted non-Unicode input");
      assert.equal(listing(), before, "invalid Unicode reserved a request");
    }
  }
  const first = await getJSON("codex_run", task);
  assert.equal(first.status, "completed");
  assert.equal(first.request_id, task.request_id);
  assert.equal(first.thread_id, threadId);
  assert.equal(first.reply, "fixture reply");
  const replay = await getJSON("codex_run", task);
  assert.equal(replay.reply, first.reply);
  const conflict = await invoke("codex_run", { ...task, message: "different task" });
  assert(conflict.result.isError);
  assert.equal(JSON.parse(conflict.result.content[0].text).ok, false);
  const recovered = await getJSON("codex_result", { request_id: task.request_id });
  assert.equal(recovered.reply, first.reply);
  assert.equal(recovered.thread_id, threadId);
  const nextTask = { ...task, request_id: "review_2", resume: task.request_id, message: "Follow up", timeout: 10 };
  const refused = async (name, args) => {
    const response = await invoke(name, args);
    assert(response.result.isError, name + " unexpectedly accepted " + args.request_id);
    const record = JSON.parse(response.result.content[0].text);
    assert.equal(record.status, "failed");
    assert.equal(record.request_id, args.request_id);
    assert.equal(record.ok, false);
    assert(!("reply" in record) && !("thread_id" in record) && !("conversation_id" in record));
    assert(!("terminal_argv" in record));
    return record;
  };
  const checkReplacement = async (provider, followup, prior) => {
    const launches = path.join(temp, "launches");
    const before = readFileSync(launches, "utf8");
    const original = path.join(temp, "original-project");
    // Keep the original directory alive so the replacement cannot reuse its inode.
    renameSync(project, original);
    mkdirSync(project);
    const key = { provider, request_id: prior.request_id };
    try {
      const owner = await getJSON("native_owner", key);
      assert.equal(owner.workspace_bound, true);
      assert.equal(owner.workspace_current, false);
      assert(!("error_code" in await refused("native_handoff", key)));
      for (const action of ["run", "submit"]) {
        const failure = await refused(provider + "_" + action, followup);
        assert.equal(failure.error_code, "workspace_changed");
        assert.equal(failure.resume, prior.request_id);
        assert.equal(failure.dir, project);
      }
      assert.deepEqual(await getJSON(provider + "_result", { request_id: prior.request_id }), prior);
      assert.equal(readFileSync(launches, "utf8"), before, provider + " ran in a replacement project");
    } finally {
      renameSync(project, path.join(temp, provider + "-replacement"));
      renameSync(original, project);
    }
    assert.equal((await getJSON("native_owner", key)).workspace_current, true);
  };
  await checkReplacement("codex", nextTask, first);
  const nextResult = await getJSON("codex_run", nextTask);
  assert.equal(nextResult.request_id, nextTask.request_id);
  assert.equal(nextResult.thread_id, threadId);
  const codexCalls = () => readFileSync(path.join(temp, "calls.jsonl"), "utf8").trim().split("\n").map(JSON.parse);
  const calls = codexCalls();
  assert.equal(calls.length, 3, "one legacy ask, one run and one follow-up");
  assert.equal(calls[1].message, task.message);
  assert(!calls[1].argv.includes(task.message));
  assert.equal(calls[1].cwd, project);
  const base = ["exec", "--ignore-user-config", "--sandbox", "read-only", "--json", "--skip-git-repo-check"];
  assert.deepEqual(calls[1].argv, [...base, "-"]);
  assert.deepEqual(calls[2].argv, [...base, "resume", threadId, "-"]);
  for (const record of [first, nextResult]) assert(!("requested_model" in record || "requested_effort" in record));
  const checkHandoff = async (provider, followup, prior, head, log) => {
    const before = readFileSync(path.join(temp, log), "utf8");
    const old = { provider, request_id: prior.request_id };
    const current = { provider, request_id: head.request_id };
    const session = provider === "codex" ? "thread_id" : "conversation_id";
    const check = (record, request, owner, status = "ownership") => {
      assert.equal(record.ok, true);
      assert.equal(record.status, status);
      assert.equal(record.owner, owner);
      assert.equal(record.request_id, request.request_id);
      assert.equal(record.head_request_id, head.request_id);
      assert.equal(record.dir, project);
      assert.equal(record.workspace_bound, true);
      if (status === "ownership") assert.equal(record.workspace_current, true);
      else assert(!("workspace_current" in record));
      assert.equal(record[session], head[session]);
      if (status === "ownership") assert(!("terminal_argv" in record));
    };
    check(await getJSON("native_owner", old), old, "native");
    await refused("native_handoff", old);
    await refused(provider + "_run", { ...followup, request_id: "stale_resume", resume: old.request_id });
    check(await getJSON("native_owner", current), current, "native");
    const transfer = await getJSON("native_handoff", current);
    check(transfer, current, "terminal", "transferred");
    assert.equal(transfer.terminal_argv[0], path.join(bin, provider));
    assert.equal(transfer.terminal_argv.at(-1), head[session]);
    await refused("native_handoff", current);
    await refused(provider + "_run", { ...followup, request_id: "after_transfer", resume: current.request_id });
    check(await getJSON("native_owner", old), old, "terminal");
    for (const record of [prior, head]) {
      assert.deepEqual(await getJSON(provider + "_result", { request_id: record.request_id }), record);
    }
    assert.deepEqual(await getJSON(provider + "_run", followup), head);
    assert.equal(readFileSync(path.join(temp, log), "utf8"), before, provider + " relaunched during handoff or recovery");
    console.log("PASS: MCP " + provider + " transfers the latest request once and preserves saved answers without relaunch");
  };
  await checkHandoff("codex", nextTask, first, nextResult, "calls.jsonl");

  const dir = path.join(temp, "selected");
  mkdirSync(dir);
  const selected = { ...task, dir, request_id: "selected", model: "org/test_1.0:large", effort: "xhigh" };
  const resumed = { ...selected, request_id: "selected_2", resume: selected.request_id, model: "test-2", effort: "high" };
  const turns = [
    [selected, ["--model", selected.model, "-c", 'model_reasoning_effort="xhigh"']],
    [resumed, ["--model", resumed.model, "-c", 'model_reasoning_effort="high"']],
    [{ ...task, dir, request_id: "model_only", resume: resumed.request_id, model: "test-3" }, ["--model", "test-3"]],
    [{ ...task, dir, request_id: "effort_only", resume: "model_only", effort: "minimal" }, ["-c", 'model_reasoning_effort="minimal"']],
  ];
  for (const [i, [request, args]] of turns.entries()) {
    const record = await getJSON("codex_run", request);
    assert.equal(record.thread_id, selectedThread);
    assert.equal(record.requested_model, request.model);
    assert.equal(record.requested_effort, request.effort);
    assert(!("model" in record || "effort" in record));
    assert.deepEqual(await getJSON("codex_result", { request_id: request.request_id }), record);
    assert.deepEqual(await getJSON("codex_run", request), record);
    assert.deepEqual(codexCalls()[calls.length + i], { cwd: dir, message: request.message,
      argv: [...base, ...args, ...(request.resume ? ["resume", selectedThread] : []), "-"] });
  }
  for (const change of [{ model: "new" }, { effort: "low" }, { model: undefined }, { effort: undefined }]) {
    await refused("codex_run", { ...resumed, ...change });
  }
  await refused("codex_run", { ...resumed, request_id: "stale_selection" });
  await refused("codex_run", { ...task, model: selected.model });
  const count = calls.length + turns.length;
  assert.equal(codexCalls().length, count, "no relaunch for replays, conflicting choices or stale parents");
  console.log("PASS: MCP codex_run sends optional model and effort on fresh and resumed turns and preserves them on replay");

  const saved = path.join(env.COMM_STATE, "codex-runs", task.request_id + ".json");
  const original = JSON.parse(readFileSync(saved, "utf8"));
  delete original.status;
  writeFileSync(saved, JSON.stringify(original));
  await refused("codex_result", { request_id: task.request_id });
  await refused("codex_run", task);
  await refused("codex_run", { ...nextTask, request_id: "damaged_resume" });
  writeFileSync(path.join(temp, "wrong-turn"), "");
  const mismatch = await refused("codex_run", { ...task, request_id: "mixed_turn" });
  assert.deepEqual(await refused("codex_result", { request_id: "mixed_turn" }), mismatch);
  assert.equal(codexCalls().length, count + 1,
    "only the new mismatched turn invoked the provider");
  console.log("PASS: MCP refuses malformed saved state and conflicting turn IDs without returning an answer");
  console.log("PASS: MCP codex_run preserves stdin, rejects ID conflicts, recovers replies and resumes the exact thread");

  const agy = { ...task, model: "test-model", effort: "xhigh" };
  const agyInput = tools.find((tool) => tool.name === "agy_run").inputSchema.properties;
  assert.equal(agyInput.request_id.pattern, tools.find((tool) => tool.name === "agy_result").inputSchema.properties.request_id.pattern);
  assert.equal(agyInput.timeout.maximum, 1800);
  for (const invalid of [{ request_id: "../file" }, { resume: "--flag" }, { dir: "." },
    { timeout: 1801 }, { model: "--option" }, { effort: "invalid" }, { message: "" }]) {
    const before = listing();
    const rejected = await invoke("agy_run", { ...agy, ...invalid });
    assert(rejected.error || rejected.result.isError, JSON.stringify(invalid));
    assert.equal(listing(), before);
  }
  const agyFirst = await getJSON("agy_run", agy);
  assert.equal(agyFirst.status, "completed");
  assert.equal(agyFirst.request_id, task.request_id);
  assert.equal(agyFirst.conversation_id, conversationId);
  assert.equal(agyFirst.num_turns, 1);
  assert.equal(agyFirst.model, agy.model);
  assert.equal(agyFirst.reply, "another answer");
  assert.deepEqual(await getJSON("agy_result", { request_id: task.request_id }), agyFirst);
  assert.deepEqual(await getJSON("agy_run", agy), agyFirst);
  for (const change of [{ model: "another-model" }, { effort: "low" }, { message: "edited" }]) {
    await refused("agy_run", { ...agy, ...change });
  }
  const agyFollowup = { ...agy, ...nextTask };
  await checkReplacement("agy", agyFollowup, agyFirst);
  const agyNext = await getJSON("agy_run", agyFollowup);
  assert.equal(agyNext.conversation_id, conversationId);
  assert.equal(agyNext.num_turns, 2);
  assert.equal(agyNext.resume, agy.request_id);
  const agyCalls = readFileSync(path.join(temp, "agy.jsonl"), "utf8").trim().split("\n").map(JSON.parse);
  assert.equal(agyCalls.length, 2);
  for (const [i, call] of agyCalls.entries()) {
    assert.deepEqual(call.input, { event: "user", message: { role: "user", content: i ? nextTask.message : task.message } });
    assert.deepEqual(call.argv, ["--mode", "plan", "--sandbox", "--disable-slash-commands",
      "--input-format", "stream-json", "--output-format", "stream-json",
      "--model", agy.model, "--effort", agy.effort,
      ...(i ? ["--conversation", conversationId] : []), "--print="]);
  }
  await checkHandoff("agy", agyFollowup, agyFirst, agyNext, "agy.jsonl");
  console.log("PASS: MCP agy_run isolates request IDs, preserves stdin, recovers results and resumes the exact conversation");

  rmSync(path.join(temp, "wrong-turn"));
  const background = path.join(temp, "background");
  mkdirSync(background);
  for (const provider of ["codex", "agy"]) {
    const submit = provider + "_submit", result = provider + "_result";
    const schema = tools.find((tool) => tool.name === submit).inputSchema;
    assert.equal(schema.additionalProperties, false);
    assert.deepEqual(schema.required.toSorted(), ["dir", "message", "request_id"]);
    const file = path.join(temp, provider === "codex" ? "calls.jsonl" : "agy.jsonl");
    const lines = () => readFileSync(file, "utf8").trim().split("\n").map(JSON.parse);
    const prior = lines().length;
    const key = { request_id: "background" };
    const job = { ...agy, ...key, dir: background };
    for (const invalid of [{ request_id: "../file" }, { model_reasoning_effort: "high" }, { dir: "." },
      { effort: "fake" }, { timeout: 1801 }, { message: "" }, { resume: "--flag" }]) {
      const before = listing();
      const response = await invoke(submit, { ...job, ...invalid });
      assert(response.error || response.result.isError, "accepted invalid " + submit + " options");
      assert.equal(listing(), before);
    }
    const receipt = await getJSON(submit, job);
    assert.deepEqual(receipt, { ...key, ok: true, status: "reserved", dir: background,
      resume: null, requested_model: job.model, requested_effort: job.effort });
    const pending = await getJSON(result, key);
    assert.equal(pending.status, "running");
    assert.equal(pending.ok, false);
    assert(!("reply" in pending));
    await refused(submit, job);
    await refused(submit, { ...job, message: "changed" });
    const gate = path.join(background, "release");
    writeFileSync(gate, "");
    const deadline = Date.now() + 15000;
    let answer;
    do {
      await delay(20);
      answer = await getJSON(result, key);
    } while (answer.status === "running" && Date.now() < deadline);
    assert.equal(answer.status, "completed");
    assert.equal(answer.reply, provider === "codex" ? "fixture reply" : "another answer");
    assert.equal(answer.thread_id ?? answer.conversation_id, provider === "codex" ? heldThread : heldConversation);
    await refused(submit, job);
    assert.deepEqual(await getJSON(result, key), answer);
    assert.equal(lines().length, prior + 1, "duplicate or changed request launched another turn");
    const call = lines().at(-1);
    assert.equal(call.message ?? call.input.message.content, job.message);
    assert(!call.argv.includes(job.message));
    assert(call.argv.includes(job.model));
    assert(call.argv.some((arg) => arg.includes(job.effort)));
    rmSync(gate);
    console.log("PASS: MCP " + submit + " reserves one task before completion and preserves a single answer");
  }
} finally {
  child.stdin.end();
  child.kill();
  for (const { timer } of pending.values()) clearTimeout(timer);
  rmSync(temp, { recursive: true, force: true });
}
