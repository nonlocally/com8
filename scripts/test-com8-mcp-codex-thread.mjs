#!/usr/bin/env node
// The MCP codex_ask `thread` names a file in the codex state folder, so the
// tool refuses anything but letters, digits and . _ - before the CLI runs.
// A fake codex stands in for the real one; no real codex, ssh or network runs.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { chmodSync, mkdirSync, mkdtempSync, readdirSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));
const entry = process.env.COM8_MCP_TEST_ENTRY || path.join(root, "packages/communicate/src/cli.mjs");
const temp = realpathSync(mkdtempSync(path.join(os.tmpdir(), "com8-mcp-thread-")));
const bin = path.join(temp, "bin");
mkdirSync(bin);
mkdirSync(path.join(temp, "canary"));
writeFileSync(path.join(temp, "canary", "keep"), "");
writeFileSync(path.join(bin, "codex"), [
  "#!/usr/bin/env bash",
  'if [ "${1:-}" = "--version" ]; then echo "codex-cli 0.0.0-fixture"; exit 0; fi',
  "cat >/dev/null",
  `printf '%s\\n' '{"type":"thread.started","thread_id":"FIXTURE"}'`,
  `printf '%s\\n' '{"type":"item.completed","item":{"type":"agent_message","text":"fixture reply"}}'`,
  ""].join("\n"));
writeFileSync(path.join(bin, "ssh"), "#!/bin/sh\necho 'fixture: no ssh' >&2\nexit 97\n");
chmodSync(path.join(bin, "codex"), 0o755);
chmodSync(path.join(bin, "ssh"), 0o755);
const env = { ...process.env, HOME: temp, COMM_STATE: path.join(temp, "state"), COMMUNICATE_DATA: path.join(temp, "data"),
  COM8_SOCK_DIR: path.join(temp, "sockets"), COM8_SESSIONS_DIR: path.join(temp, "sessions"),
  COMM_CODEX_PATH: bin, PATH: bin + path.delimiter + process.env.PATH };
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
} finally {
  child.stdin.end();
  child.kill();
  for (const { timer } of pending.values()) clearTimeout(timer);
  rmSync(temp, { recursive: true, force: true });
}
