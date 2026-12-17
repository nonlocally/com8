#!/usr/bin/env node
// MCP com8_reply: a token's asker names a mailbox, so a token whose asker is
// not an identity name ("../../x", an absolute path) is refused before the
// CLI runs, and the daemon refuses it too. A legitimate token still stores.
// codex_queue's session takes the codex thread rule. Fixture daemon under a
// temporary HOME; fake codex and ssh; no real agent, model or network.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));
const entry = process.env.COM8_MCP_TEST_ENTRY || path.join(root, "packages/communicate/src/cli.mjs");
const cli = process.env.COM8_TEST_CLI || path.join(root, "bin/communicate");
// Check the selected package's result guard independently of the daemon.
const { TOOLS } = await import(new URL("./serve.mjs", pathToFileURL(entry)));
const strictTool = TOOLS.find((t) => t.name === "com8_ask_strict");
const check = (target, from, via, changes = {}) => {
  const row = { ok: true, strict: true, correlated: true, reply_mode: "explicit",
    target, from, via, local_device: "Home", corr: "request", reply: "answer", ...changes };
  const out = JSON.stringify(row);
  assert.equal(strictTool.result(out, { target }), out);
};
check("bob@Home", "bob", null);
check("bob", "bob", "east");
check("bob@east", "bob", "east");
check("bob@lab", "bob@lab", "lab");
for (const change of [{ via: "west" }, { via: null }, { local_device: "east" }, { local_device: undefined },
  { from: "bob@west" }, { from: "alice" }, { target: "alice" }, { corr: "bad id" },
  { strict: 1 }, { correlated: false }, { reply_mode: "natural" }, { via: undefined }, { corr: "" }, { reply: " " }]) {
  assert.throws(() => check("bob@east", "bob", "east", change), /No verified strict reply/);
}
for (const via of ["@@", "east/other", " upper "]) {
  assert.throws(() => check("bob", "bob", via), /No verified strict reply/);
}
assert.equal(strictTool.argv({ target: "bob", from: "alice", message: "literal", strict: false })[1], "ask-strict");
console.log("PASS: the named tool requires the strict CLI operation and rejects unverified route or reply fields");
const temp = realpathSync(mkdtempSync(path.join("/tmp", "c8mcp-tok-")));
const bin = path.join(temp, "bin");
for (const d of ["bin", "canary", "sessions", "sockets", "claude", "codex", "data", "tmux"]) mkdirSync(path.join(temp, d));
writeFileSync(path.join(temp, "canary", "keep"), "");
writeFileSync(path.join(bin, "codex"), "#!/bin/sh\necho 'fixture: no codex' >&2\nexit 97\n");
writeFileSync(path.join(bin, "ssh"), "#!/bin/sh\necho 'fixture: no ssh' >&2\nexit 97\n");
writeFileSync(path.join(bin, "tmux"), "#!/bin/sh\necho 'fixture: no tmux server' >&2\nexit 1\n");
for (const f of ["codex", "ssh", "tmux"]) chmodSync(path.join(bin, f), 0o755);
const env = { ...process.env, HOME: temp, COMM_STATE: path.join(temp, "state"), COMMUNICATE_DATA: path.join(temp, "data"),
  COM8_SOCK_DIR: path.join(temp, "sockets"), COM8_SESSIONS_DIR: path.join(temp, "sessions"),
  CLAUDE_CONFIG_DIR: path.join(temp, "claude"), CODEX_HOME: path.join(temp, "codex"), TMUX_TMPDIR: path.join(temp, "tmux"),
  COM8_SELF: "fixture", COM8_TICK: "1", COMM_CODEX_PATH: bin, PATH: bin + path.delimiter + process.env.PATH };
for (const key of ["CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "TMUX", "TMUX_PANE", "XDG_STATE_HOME"]) delete env[key];
const state = path.join(temp, "state", "com8");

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
const tool = async (name, args) => {
  const answer = await rpc("tools/call", { name, arguments: args });
  const text = answer.error ? JSON.stringify(answer.error) : answer.result.content?.[0]?.text || "";
  return { refused: Boolean(answer.error || answer.result.isError), text };
};
const listing = () => {
  const walk = (dir) => { try { return readdirSync(dir, { withFileTypes: true }).flatMap((e) => [path.join(dir, e.name), ...(e.isDirectory() ? walk(path.join(dir, e.name)) : [])]); } catch { return []; } };
  const top = (dir) => { try { return readdirSync(dir).map((n) => path.join(dir, n)); } catch { return []; } };
  return [...top(temp), ...walk(path.join(temp, "canary")), ...top(path.join(temp, "state")), ...top(path.join(state, "mail"))].sort().join("\n");
};

try {
  await rpc("initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "token-fixture", version: "1" } });
  child.stdin.write(JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }) + "\n");
  assert.equal((await tool("com8_start", {})).refused, false);
  for (const name of ["alice", "bob"]) assert.equal((await tool("com8_claim", { name })).refused, false);

  const outside = path.join(temp, "outside-dir");
  for (const token of ["../../escaped~c1", `${outside}~c2`, "a/b@fixture~c3", "../x@beta~c4"]) {
    const before = listing();
    const { refused, text } = await tool("com8_reply", { token, from: "bob", message: "probe text" });
    assert.equal(listing(), before, `token ${JSON.stringify(token)} created something: ${text}`);
    for (const p of [path.join(temp, "state", "escaped"), outside, path.join(state, "x")]) assert(!existsSync(p), `${p} exists`);
    assert(refused, `com8_reply accepted token ${JSON.stringify(token)}: ${text}`);
    assert.match(text, /reply token/, `the refusal of ${JSON.stringify(token)} says why: ${text}`);
  }
  const ok = await tool("com8_reply", { token: "alice@fixture~0123abcd", from: "bob", message: "legit reply" });
  assert.equal(ok.refused, false, ok.text);
  const inbox = (await tool("com8_inbox", { name: "alice" })).text.trim().split("\n").map(JSON.parse);
  assert(inbox.some((m) => m.text === "legit reply"), "a legitimate token still stores");

  for (const session of ["../x", "a b", "", "a/b"]) {
    const { refused, text } = await tool("codex_queue", { device: "local", session, message: "hi" });
    assert(refused, `codex_queue accepted session ${JSON.stringify(session)}: ${text}`);
    assert.match(text, /letters, digits and \. _ -/);
  }
  const tools = (await rpc("tools/list", {})).result.tools;
  assert.equal(tools.find((t) => t.name === "com8_ask").inputSchema.properties.strict.type, "boolean");
  const named = tools.find((t) => t.name === "com8_ask_strict");
  assert(named, "strict assignments need a separate tool name");
  assert(!named.inputSchema.required.includes("strict"));
  const untouched = async () => Promise.all(["alice", "bob"].map(async (name) => (await tool("com8_inbox", { name })).text));
  const before = await untouched();
  for (const target of ["--timeout", "--from", "--", "bob@east@west"]) {
    for (const name of ["com8_ask", "com8_ask_strict"]) {
      const rejected = await tool(name, { target, from: "alice", message: "no reroute", strict: true, timeout: 1 });
      assert(rejected.refused, rejected.text);
      assert.match(rejected.text, /target/);
    }
  }
  const invalid = await tool("com8_ask_strict", { target: "bob", from: "alice", message: "no downgrade", strict: false, timeout: 1 });
  assert(invalid.refused, invalid.text);
  assert.deepEqual(await untouched(), before, "invalid strict requests must not dispatch");
  const seed = await tool("com8_send", { target: "bob", from: "alice", message: "earlier mail" });
  assert(!seed.refused, seed.text);
  const send = async (name, args) => {
    const result = await tool(name, args);
    assert(!result.refused, result.text);
  };
  for (const [name, options, message, target] of [
    ["com8_ask_strict", {}, "--strict", "bob@fixture"],
    ["com8_ask", { strict: true }, "--timeout", "bob"],
  ]) {
    const strict = tool(name, { target, from: "alice", message, timeout: 15, ...options });
    let request;
    for (let i = 0; i < 50 && !request; i++) {
      const mail = await tool("com8_inbox", { name: "bob" });
      assert(!mail.refused, mail.text);
      const question = mail.text.trim().split("\n").filter(Boolean).map(JSON.parse)
        .find((row) => row.text.startsWith(message + "\n"));
      request = question?.text.match(/com8 reply ([^\s\\]+)/)?.[1];
      if (!request) await new Promise((resolve) => setTimeout(resolve, 100));
    }
    assert(request, message + " must reach the addressed mailbox");
    await send("com8_send", { target: "alice", from: "bob", message: "unrelated plain mail" });
    await send("com8_reply", { token: request.split("~")[1], from: "bob", message: "bare ID" });
    await send("com8_reply", { token: request.replace("alice@", "bob@"), from: "bob", message: "wrong asker" });
    await send("com8_reply", { token: request, from: "alice", message: "wrong sender" });
    await send("com8_reply", { token: request, from: "bob", message: "matched" });
    const outcome = await strict;
    assert(!outcome.refused, outcome.text);
    const verified = JSON.parse(outcome.text);
    assert.equal(verified.reply, "matched");
    assert.equal(verified.from, "bob");
    assert.equal(verified.reply_mode, "explicit");
    assert.equal(verified.strict, true);
    assert.equal(verified.correlated, true);
    assert.equal(verified.target, target);
    if (target.includes("@")) assert.equal(verified.local_device, "fixture");
    assert.equal(verified.via, null);
    assert(request.endsWith("~" + verified.corr));
    console.log("PASS: " + name + " ignores plain mail, partial tokens and the wrong declared sender");
  }
  for (const options of [{}, { strict: false }]) {
    const marker = "ordinary-" + String(options.strict);
    const waiting = tool("com8_ask", { target: "bob", from: "alice", message: marker, timeout: 15, ...options });
    let arrived = false;
    for (let i = 0; i < 50 && !arrived; i++) {
      arrived = (await tool("com8_inbox", { name: "bob" })).text.includes(marker);
      if (!arrived) await new Promise((resolve) => setTimeout(resolve, 100));
    }
    assert(arrived, marker);
    await send("com8_send", { target: "alice", from: "bob", message: "plain update" });
    const result = await waiting;
    assert(!result.refused, result.text);
    const ordinary = JSON.parse(result.text);
    assert.equal(ordinary.reply, "plain update");
    assert.equal(ordinary.strict, false);
    assert.equal(ordinary.correlated, false);
    assert.equal(ordinary.reply_mode, "natural");
    assert.equal(ordinary.target, "bob");
  }
  console.log("PASS: default and explicit false retain ordinary replies and mark them uncorrelated");
  assert(tools.find((t) => t.name === "com8_reply").inputSchema.properties.token.pattern, "com8_reply publishes its token rule");
  assert.equal(tools.find((t) => t.name === "codex_queue").inputSchema.properties.session.pattern, "^[A-Za-z0-9._-]+$",
    "codex_queue publishes its session rule");
  console.log("PASS: MCP com8_reply and codex_queue refuse names that are not plain, before anything is written");
} finally {
  child.stdin.end();
  child.kill();
  for (const { timer } of pending.values()) clearTimeout(timer);
  let daemon = 0;
  try { daemon = Number(readFileSync(path.join(state, "daemon.pid"), "utf8").trim()); } catch { /* never started */ }
  spawnSync(cli, ["com8", "stop"], { env, encoding: "utf8", timeout: 15000 });
  const running = () => { try { process.kill(daemon, 0); return true; } catch { return false; } };
  for (let waited = 0; daemon > 0 && running() && waited < 15000; waited += 100) await new Promise((r) => setTimeout(r, 100));
  if (daemon > 0 && running()) { try { process.kill(daemon, "SIGKILL"); } catch { /* it has just gone */ } }
  rmSync(temp, { recursive: true, force: true });
}
