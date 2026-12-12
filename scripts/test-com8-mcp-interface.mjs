#!/usr/bin/env node
// Actual MCP -> existing CLI -> isolated durable daemon. No real agent/model.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, mkdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));
const entry = process.env.COM8_MCP_TEST_ENTRY || path.join(root, "packages/communicate/src/cli.mjs");
const cli = process.env.COM8_TEST_CLI || path.join(root, "bin/communicate");
const temp = realpathSync(mkdtempSync(path.join(os.tmpdir(), "com8-mcp-core-")));
const env = { ...process.env, HOME: temp, COMM_STATE: path.join(temp, "state"),
  COMM_BUS_PORT: "0",
  COMMUNICATE_DATA: path.join(temp, "data"), COM8_SOCK_DIR: path.join(temp, "sockets"),
  COM8_SESSIONS_DIR: path.join(temp, "sessions"), COM8_SELF: "fixture", COM8_TICK: "1",
  COM8_MODEL_CONFIG: path.join(temp, "models") };
env.COM8_TMUX_SOCKET = "com8-mcp-seat-" + path.basename(temp);
env.COM8_SEAT_SESSION = "owned-fixture";
for (const key of ["CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
  "CODEX_THREAD_ID", "CODEX_SESSION_ID", "COMMUNICATE_HOME", "COM8_SOCK"]) delete env[key];
mkdirSync(env.COM8_SESSIONS_DIR);
// One MCP server and this test's side of its connection; `changes` replaces some of its environment.
function open(changes = {}) {
  const child = spawn(process.execPath, [entry, "serve"], { env: { ...env, ...changes }, stdio: ["pipe", "pipe", "pipe"] });
  let buffer = "", stderr = "", next = 0;
  const pending = new Map();
  child.stdin.on("error", () => {}); // one of these servers is killed while this test still holds its input
  child.stderr.on("data", (part) => { stderr += part; });
  child.stdout.on("data", (part) => {
    buffer += part;
    let boundary;
    while ((boundary = buffer.indexOf("\n")) !== -1) {
      const line = buffer.slice(0, boundary); buffer = buffer.slice(boundary + 1);
      if (!line.trim()) continue;
      const message = JSON.parse(line), callback = pending.get(message.id);
      if (callback) { clearTimeout(callback.timer); pending.delete(message.id); callback.resolve(message); }
    }
  });
  const notify = (method, params) => child.stdin.write(JSON.stringify({ jsonrpc: "2.0", method, params }) + "\n");
  // A request and its id: the id is what a client names when it cancels the request.
  const begin = (method, params, wait = 20000) => {
    const id = ++next;
    const answer = new Promise((resolve, reject) => {
      const timer = setTimeout(() => { pending.delete(id); reject(Error(`${method} timed out: ${stderr}`)); }, wait);
      pending.set(id, { resolve, timer });
      child.stdin.write(JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\n");
    });
    return { id, answer };
  };
  // A request this test stops waiting for: its server will not answer it.
  const forget = (id) => { clearTimeout(pending.get(id)?.timer); pending.delete(id); };
  const rpc = (method, params, wait) => begin(method, params, wait).answer;
  return { child, pending, notify, begin, forget, rpc };
}
const main = open();
const { child, pending, rpc } = main;
async function call(name, args = {}, { server = main, wait } = {}) {
  const response = await server.rpc("tools/call", { name, arguments: args }, wait);
  assert(!response.error, JSON.stringify(response.error));
  const output = response.result.content?.[0]?.text || "";
  assert(!response.result.isError, `${name}: ${output}`);
  return output;
}
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// One request straight to the daemon, for a message too long for a command line.
const control = (request) => new Promise((resolve, reject) => {
  const socket = net.connect(path.join(env.COMM_STATE, "com8", "com8.sock"));
  const parts = [];
  socket.on("connect", () => socket.end(JSON.stringify(request) + "\n"));
  socket.on("data", (part) => parts.push(part));
  socket.on("error", reject);
  socket.on("close", () => resolve(JSON.parse(Buffer.concat(parts).toString("utf8"))));
});

try {
  const init = await rpc("initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "core-fixture", version: "1" } });
  assert.equal(init.result.serverInfo.name, "communicate");
  child.stdin.write(JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }) + "\n");
  const tools = (await rpc("tools/list", {})).result.tools;
  const names = tools.map((tool) => tool.name);
  for (const name of ["bus_dashboard", "bus_reply", "bus_inbox", "bus_ack", "bus_wait", "bus_retire", "route", "com8_claim", "com8_seat_bind", "com8_model_list", "com8_model_doctor"]) assert(names.includes(name));
  const busRegKind = tools.find((tool) => tool.name === "bus_register").inputSchema.properties.kind;
  assert(busRegKind.enum.includes("mailbox") && busRegKind.enum.includes("antigravity"),
    "bus_register supports mailbox and antigravity kinds");
  assert.equal(tools.find((tool) => tool.name === "bus_register").inputSchema.properties.resume_on_mail.type, "boolean");
  const busWaitInput = tools.find((tool) => tool.name === "bus_wait").inputSchema.properties;
  assert(busWaitInput.timeout.maximum >= 86400, "bus_wait may wait up to a day");
  assert(tools.find((tool) => tool.name === "com8_spawn").inputSchema.properties.model_connection);
  assert.equal(tools.find((tool) => tool.name === "com8_spawn").inputSchema.properties.recheck.type, "boolean");
  const waitInput = tools.find((tool) => tool.name === "com8_wait").inputSchema.properties;
  assert.equal(waitInput.unread?.type, "boolean", "com8_wait offers the pull of unread mail");
  assert(waitInput.timeout.maximum >= 86400, "a pull of unread mail may last a day");
  for (const name of ["com8_ask", "com8_ask_strict"]) {
    assert.equal(tools.find((tool) => tool.name === name).inputSchema.properties.timeout.maximum, 600,
      "a foreground ask keeps its bound");
  }
  assert.deepEqual(JSON.parse(await call("com8_model_list")).connections, []);
  const invalidModel = await rpc("tools/call", { name: "com8_spawn", arguments: { name: "never-created", cli: "codex", model_connection: "missing" } });
  assert(invalidModel.result.isError, "missing model connection must fail before creation");
  for (const args of [{}, { hub: "https://bus.nonlocally.org" }]) {
    const status = JSON.parse(await call("bus_status", args));
    assert.equal(status.configured, false, "fresh status must not invent enrollment");
    assert.equal(status.hub, null, "fresh status must not select a fallback hub");
  }
  for (const file of ["server.json", "worker.json"]) {
    assert(!existsSync(path.join(env.COMM_STATE, "bus", file)), "status inspection must not start bus services");
  }
  await call("com8_start");
  for (const args of [{ cli: "claude" }, { cli: "codex" }, { cli: "claude", cwd: temp }]) {
    const check = await rpc("tools/call", { name: "com8_spawn",
      arguments: { name: "never-created", recheck: true, ...args } });
    assert(check.result.isError, "recheck must not start a new client");
    assert.match(check.result.content[0].text, /recheck/i);
  }
  const seat = JSON.parse(await call("com8_seat_spawn", { command: "bash --norc --noprofile", cwd: temp }));
  assert.match(seat.seat, /^%\d+$/);
  assert(path.isAbsolute(seat.tmux_server.socket_path), "seat response identifies its exact server");
  assert(Number.isInteger(seat.tmux_server.pid) && seat.tmux_server.pid > 0);
  assert.equal((await call("com8_seat_state", { seat: seat.seat })).trim(), "idle",
    "MCP JSON option must not become a Bash flag and kill the pane");
  const seats = JSON.parse(await call("com8_seats"));
  assert.deepEqual(seats.tmux_server, seat.tmux_server);
  assert(seats.seats.some((entry) => entry.seat === seat.seat));
  await call("com8_seat_kill", { seat: seat.seat });
  assert(!JSON.parse(await call("com8_agents")).agents.some((agent) => agent.name === "never-created"));
  await call("com8_claim", { name: "alice" });
  await call("com8_claim", { name: "bob" });
  await call("com8_send", { target: "bob", from: "alice", message: "--from" });
  const inbox = (await call("com8_inbox", { name: "bob" })).trim().split("\n").map(JSON.parse);
  assert(inbox.some((item) => item.text === "--from"), "option-shaped message must stay literal");
  const pulled = JSON.parse(await call("com8_wait", { name: "bob", unread: true, timeout: 5 }));
  assert.deepEqual(pulled.messages.map((item) => item.text), ["--from"],
    "a pull hands over mail that arrived before it");
  assert.equal(JSON.parse(await call("com8_status")).identities.bob.inbox.undelivered, 0,
    "what a pull hands over counts as delivered");
  const ask = call("com8_ask", { target: "bob", from: "alice", message: "--timeout", timeout: 8 });
  let token;
  for (let i = 0; i < 40 && !token; i++) {
    const mail = await call("com8_inbox", { name: "bob" });
    token = mail.match(/com8 reply ([^\s\\]+)/)?.[1];
    if (!token) await new Promise((resolve) => setTimeout(resolve, 100));
  }
  assert(token, "pending ask must not block other MCP calls");
  await call("com8_reply", { token, from: "bob", message: "--from" });
  const reply = JSON.parse(await ask);
  assert.equal(reply.reply, "--from");
  assert.equal(reply.strict, false);
  assert.equal(reply.correlated, true);
  assert.equal(reply.target, "bob");
  assert(reply.corr, "explicit reply correlation retained");
  assert(JSON.parse(await call("com8_agents")).agents.some((agent) => agent.name === "bob"));

  // com8_claim binds the name to the Claude Code session that runs this server, so its mail is pushed there with no
  // rename. This test's process stands in for that session: a session record as Claude Code writes one, and a
  // listener on its messaging socket. The record goes before any other name is claimed.
  const sessionSocket = path.join(temp, "session.sock");
  const pushed = [];
  const session = net.createServer((socket) => {
    let said = "";
    socket.on("error", () => {});
    socket.on("data", (part) => { said += part; });
    socket.on("end", () => { if (said.trim()) pushed.push(JSON.parse(said.split("\n")[0])); });
  });
  await new Promise((resolve) => session.listen(sessionSocket, resolve));
  const record = path.join(env.COM8_SESSIONS_DIR, `${process.pid}.json`);
  writeFileSync(record, JSON.stringify({ pid: process.pid, sessionId: "mcp-fixture", startedAt: Date.now(),
    version: "2.1.0", kind: "interactive", messagingSocketPath: sessionSocket }));
  try {
    const claimed = await call("com8_claim", { name: "frank" });
    assert(claimed.includes(`pushed into this Claude Code session (pid ${process.pid})`), claimed);
    await call("com8_send", { target: "frank", from: "alice", message: "pushed through the claim" });
    for (let i = 0; i < 100 && !pushed.length; i++) await pause(100);
    assert(pushed.some((frame) => frame.message.content.includes("pushed through the claim")),
      "the name's mail is pushed into the session that claimed it");
    // A reply to an ask whose call was cancelled still reaches the asker's session: a reply is never dropped.
    const asked = main.begin("tools/call", { name: "com8_ask", arguments: { target: "bob", from: "frank", message: "an ask to cancel", timeout: 20 } }, 60000);
    let askToken;
    for (let i = 0; i < 50 && !askToken; i++) {
      askToken = (await call("com8_inbox", { name: "bob" })).match(/com8 reply (frank@[^\s\\]+)/)?.[1];
      if (!askToken) await pause(100);
    }
    assert(askToken, "the ask reached bob");
    main.forget(asked.id);
    main.notify("notifications/cancelled", { requestId: asked.id, reason: "the client stopped waiting" });
    await pause(500);
    await call("com8_reply", { token: askToken, from: "bob", message: "an answer after the cancel" });
    const answered = () => pushed.some((frame) => frame.message.content.includes("an answer after the cancel"));
    for (let i = 0; i < 100 && !answered(); i++) await pause(100);
    assert(answered(), "the reply to a cancelled ask is pushed to the asker's session");
    // A name bound to a worker's seat is not this session's: its claim is refused, and the worker's mail is neither
    // pushed here nor read or pulled through this server.
    assert((await control({ op: "claim", name: "seated" })).ok);
    const worker = JSON.parse(await call("com8_seat_spawn", { command: "bash --norc --noprofile", cwd: temp }));
    assert.match(worker.seat, /^%\d+$/);
    assert.deepEqual(worker.tmux_server, seat.tmux_server);
    await call("com8_seat_bind", { seat: worker.seat, name: "seated" });
    const seated = (await rpc("tools/call", { name: "com8_claim", arguments: { name: "seated" } })).result;
    assert(seated.isError && seated.content[0].text.includes(`bound to a worker's seat (${worker.seat})`), seated.content[0].text);
    await call("com8_send", { target: "seated", from: "alice", message: "for the seated worker" });
    for (const [tool, args] of [["com8_inbox", { name: "seated" }], ["com8_wait", { name: "seated", unread: true, timeout: 2 }],
      ["com8_wait", { name: "seated", timeout: 1 }]]) {
      const closed = (await rpc("tools/call", { name: tool, arguments: args }, 30000)).result;
      assert(closed.isError && /seated is not yours/.test(closed.content[0].text), `${tool}: ${closed.content[0].text}`);
    }
    await pause(2500);
    assert(!pushed.some((frame) => frame.message.content.includes("for the seated worker")), "a seated worker's mail reached the session");
    assert.equal(JSON.parse(await call("com8_status")).identities.seated.inbox.undelivered, 1, "the worker's mail is held for the worker");
    await call("com8_seat_kill", { seat: worker.seat });
    const notPulled = (await rpc("tools/call", { name: "com8_wait", arguments: { name: "frank", unread: true, timeout: 2 } }, 30000)).result;
    assert(notPulled.isError && /claimed it/.test(notPulled.content[0].text), "its mail is pushed, so it is not pulled");
  } finally {
    rmSync(record, { force: true });
    session.close();
  }
  await call("com8_release", { name: "frank" });

  // A pull takes mail, so these are the edges that have to hold through the tool.
  const undelivered = async (name) => JSON.parse(await call("com8_status")).identities[name].inbox.undelivered;
  const pull = async (name, options) => JSON.parse(await call("com8_wait", { name, unread: true, timeout: 30 }, { wait: 60000, ...options }));
  await pull("bob"); // whatever the ask above left unread
  const tooLong = await rpc("tools/call", { name: "com8_wait", arguments: { name: "bob", timeout: 601 } });
  assert(tooLong.result.isError && /600/.test(tooLong.result.content[0].text), "a plain wait keeps its bound");

  // A daemon started before the pull existed, as one an upgrade left running: it takes a pull for a plain wait and
  // answers with the mail that arrived meanwhile, with no `more`. This stand-in answers so at once, and any other
  // request with ok.
  // A short folder name: the socket path below must stay under the 104 bytes a Unix socket allows, also in
  // macOS's per-user temporary folder.
  const staleState = path.join(temp, "old");
  mkdirSync(path.join(staleState, "com8"), { recursive: true });
  const staleRequests = [];
  const staleDaemon = net.createServer((socket) => {
    let said = "", answered = false;
    socket.on("error", () => {});
    socket.on("data", (part) => {
      said += part;
      if (answered || !said.includes("\n")) return;
      answered = true;
      const request = JSON.parse(said.slice(0, said.indexOf("\n")));
      staleRequests.push(request);
      socket.end(JSON.stringify(request.op === "wait" ? { ok: true, name: request.name, messages: [
        { msg_id: "plain-1", from_name: "alice", text: "arrived during a plain wait" }] } : { ok: true }) + "\n");
    });
  });
  await new Promise((resolve) => staleDaemon.listen(path.join(staleState, "com8", "com8.sock"), resolve));
  const other = open(), left = open(), stale = open({ COMM_STATE: staleState });
  try {
    await other.rpc("initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "second-fixture", version: "1" } });
    other.notify("notifications/initialized");
    await call("com8_send", { target: "bob", from: "alice", message: "for bob alone" });
    const refused = await other.rpc("tools/call", { name: "com8_wait", arguments: { name: "bob", unread: true, timeout: 5 } });
    assert(refused.result.isError, "a pull for a name its server did not claim is refused");
    assert.match(refused.result.content[0].text, /com8_claim/, "the refusal says what to do");
    assert.equal(await undelivered("bob"), 1, "a refused pull takes nothing");
    assert.deepEqual((await pull("bob")).messages.map((item) => item.text), ["for bob alone"]);

    // A call the client cancels neither keeps the name nor takes the next message.
    const cancelled = main.begin("tools/call", { name: "com8_wait", arguments: { name: "bob", unread: true, timeout: 300 } });
    await pause(2500); // its command is waiting in the daemon by now
    main.forget(cancelled.id);
    main.notify("notifications/cancelled", { requestId: cancelled.id, reason: "the client stopped waiting" });
    await pause(1000);
    // Its command ended with it. So the next pull holds the name: behind a command that was still waiting it
    // would be refused as a second caller within 17 seconds.
    const next = main.begin("tools/call", { name: "com8_wait", arguments: { name: "bob", unread: true, timeout: 60 } }, 90000);
    await pause(19000);
    await call("com8_send", { target: "bob", from: "alice", message: "after the cancelled call" });
    const handed = (await next.answer).result;
    assert(!handed.isError, `the pull after a cancelled one: ${handed.content[0].text}`);
    assert.deepEqual(JSON.parse(handed.content[0].text).messages.map((item) => item.text), ["after the cancelled call"],
      "mail sent after a cancelled pull is handed to the next one");

    // Nor does a call whose server was killed under it.
    await call("com8_claim", { name: "carol" }, { server: other });
    const orphaned = other.begin("tools/call", { name: "com8_wait", arguments: { name: "carol", unread: true, timeout: 300 } });
    await pause(2500);
    other.forget(orphaned.id);
    other.child.kill("SIGKILL");
    await pause(4000); // its command has found that nobody reads what it prints
    await call("com8_send", { target: "carol", from: "alice", message: "after its server was killed" });
    await pause(1000);
    assert.equal(await undelivered("carol"), 1, "a pull whose server was killed takes no mail");
    await call("com8_claim", { name: "carol" });
    assert.deepEqual((await pull("carol")).messages.map((item) => item.text), ["after its server was killed"]);

    // Nor does a call whose client closed the server's input, as a client that exits does.
    await left.rpc("initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "third-fixture", version: "1" } });
    left.notify("notifications/initialized");
    await call("com8_claim", { name: "dave" }, { server: left });
    const abandoned = left.begin("tools/call", { name: "com8_wait", arguments: { name: "dave", unread: true, timeout: 300 } });
    await pause(2500);
    left.forget(abandoned.id);
    left.child.stdin.end();
    await pause(3000);
    await call("com8_send", { target: "dave", from: "alice", message: "after its client left" });
    await pause(1500);
    assert.equal(await undelivered("dave"), 1, "a pull whose client closed the server's input takes no mail");

    // An answer larger than the 8 MiB the other tools may print is still passed on, and only then counted.
    const long = "\u00e9".repeat(1500000); // stored and printed as six characters each
    assert((await control({ op: "send", to: "bob", from: "alice", text: long })).ok);
    const large = await pull("bob", { wait: 120000 });
    assert.equal(large.messages.length, 1);
    assert.equal(large.messages[0].text, long, "a long message arrives whole");
    assert.equal(await undelivered("bob"), 0);

    // Against a daemon from before the pull, the call fails and says what to do, and passes nothing on.
    await stale.rpc("initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "stale-fixture", version: "1" } });
    stale.notify("notifications/initialized");
    await call("com8_claim", { name: "erin" }, { server: stale });
    const plain = (await stale.rpc("tools/call", { name: "com8_wait", arguments: { name: "erin", unread: true, timeout: 5 } }, 60000)).result;
    assert(staleRequests.some((request) => request.op === "wait" && request.unread === true), "the stand-in was asked for a pull");
    assert(plain.isError, "a pull that a daemon answered as a plain wait is not passed on as mail");
    assert.match(plain.content[0].text, /predates the pull/);
    assert.match(plain.content[0].text, /restart it/);
    assert(!plain.content[0].text.includes("arrived during a plain wait"), "mail from a plain wait is passed on");

    // Bus mailbox wait cancellation through MCP never loses unread mail (at-least-once --ack-on-stdin).
    const mboxA = JSON.parse(await call("bus_register", { kind: "antigravity", name: "mcp-mbox-a", bus: "general", hub: "local" }));
    const mboxB = JSON.parse(await call("bus_register", { kind: "mailbox", name: "mcp-mbox-b", bus: "general", hub: "local" }));
    assert.equal(mboxA.kind, "mailbox");
    assert.equal(mboxB.kind, "mailbox");
    const busHub = mboxA.hub;
    const invalidWake = (await rpc("tools/call", { name: "bus_register", arguments: {
      kind: "mailbox", name: "wrong-kind", hub: "local", resume_on_mail: true,
    } })).result;
    assert(invalidWake.isError && /--resume-on-mail needs an existing Codex thread/.test(invalidWake.content[0].text));
    const cancelledBusWait = main.begin("tools/call", { name: "bus_wait", arguments: { target: "mcp-mbox-b", hub: busHub, timeout: 120 } });
    await pause(800);
    main.forget(cancelledBusWait.id);
    main.notify("notifications/cancelled", { requestId: cancelledBusWait.id, reason: "client cancelled bus_wait" });
    await pause(500);
    const busSent = JSON.parse(await call("bus_send", { target: mboxB.id, from: "mcp-mbox-a", bus: "general", hub: busHub, message: "after cancelled bus_wait" }));
    // Non-consuming bus_wait with no_ack: true must leave mail unread for a real pull.
    const peekedWait = JSON.parse(await call("bus_wait", { target: "mcp-mbox-b", hub: busHub, timeout: 15, no_ack: true }));
    assert.equal(peekedWait.messages.length, 1);
    assert.equal(peekedWait.messages[0].message, "after cancelled bus_wait");
    const stillUnread = JSON.parse(await call("bus_inbox", { target: "mcp-mbox-b", hub: busHub }));
    assert.equal(stillUnread.unread_count, 1, "no_ack bus_wait must not advance cursor");
    // B1 ownership guard: a second MCP server that did NOT register mcp-mbox-b cannot ack/takeover/consume it,
    // while read-only bus_inbox and bus_wait(no_ack: true) remain allowed.
    const busGuard = open();
    try {
      await busGuard.rpc("initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "bus-guard", version: "1" } });
      busGuard.notify("notifications/initialized");
      for (const [tool, args] of [
        ["bus_wait", { target: "mcp-mbox-b", hub: busHub, timeout: 5 }],
        ["bus_wait", { target: "mcp-mbox-b", hub: busHub, timeout: 5, no_ack: true, takeover: true }],
        ["bus_wait", { hub: busHub, timeout: 5 }],
        ["bus_ack", { target: "mcp-mbox-b", hub: busHub, all: true }],
      ]) {
        const denied = (await busGuard.rpc("tools/call", { name: tool, arguments: args })).result;
        assert(denied.isError && /bus_register/.test(denied.content[0].text), `${tool} must enforce claimedBus: ${denied.content[0].text}`);
      }
      assert.equal(JSON.parse(await call("bus_inbox", { target: "mcp-mbox-b", hub: busHub }, { server: busGuard })).unread_count, 1);
      assert.equal(JSON.parse(await call("bus_wait", { target: "mcp-mbox-b", hub: busHub, timeout: 5, no_ack: true }, { server: busGuard })).messages.length, 1);
    } finally {
      busGuard.child.stdin.end();
      busGuard.child.kill();
      for (const { timer } of busGuard.pending.values()) clearTimeout(timer);
    }
    // N2: claimedBus is strictly hub-scoped — registering mcp-mbox-b on busHub MUST NOT grant
    // acking wait, takeover, or bus_ack for the same name on a different hub!
    for (const [tool, args] of [
      ["bus_wait", { target: "mcp-mbox-b", hub: "https://other-hub.invalid", timeout: 5 }],
      ["bus_wait", { target: "mcp-mbox-b", hub: "https://other-hub.invalid", timeout: 5, no_ack: true, takeover: true }],
      ["bus_ack", { target: "mcp-mbox-b", hub: "https://other-hub.invalid", all: true }],
    ]) {
      const crossHub = (await rpc("tools/call", { name: tool, arguments: args })).result;
      assert(crossHub.isError && /bus_register/.test(crossHub.content[0].text), `${tool} must refuse cross-hub access: ${crossHub.content[0].text}`);
    }
    assert.equal(JSON.parse(await call("bus_inbox", { target: "mcp-mbox-b", hub: busHub })).unread_count, 1, "cross-hub refusals leave mail untouched");
    // Should-Fix #4: bus_ack requires explicit through or all: true (empty ack refused).
    const emptyAck = (await rpc("tools/call", { name: "bus_ack", arguments: { target: "mcp-mbox-b", hub: busHub } })).result;
    assert(emptyAck.isError && /through|all/.test(emptyAck.content[0].text), `empty bus_ack must be refused: ${emptyAck.content[0].text}`);
    // Should-Fix #3: option-like positional targets rejected; option-like --flag=value args work literally.
    for (const [tool, args] of [
      ["bus_inbox", { target: "--all", hub: busHub }],
      ["bus_wait", { target: "--takeover", hub: busHub, no_ack: true }],
      ["bus_ack", { target: "--all", hub: busHub, all: true }],
      ["bus_send", { target: "--bus", hub: busHub, message: "nope" }],
    ]) {
      const rejected = await rpc("tools/call", { name: tool, arguments: args });
      assert(rejected.error || rejected.result?.isError, `${tool} must reject option-like target ${args.target}`);
    }
    const dashName = JSON.parse(await call("bus_register", { kind: "mailbox", name: "-dashbox", description: "--help", bus: "general", hub: busHub }));
    assert.equal(dashName.name, "-dashbox");
    await call("bus_retire", { target: dashName.id, hub: busHub });
    // Real consuming bus_wait with hub omitted forwards canonical claimed (hub, agent_id) and advances cursor via --ack-on-stdin.
    const consumedWait = JSON.parse(await call("bus_wait", { target: "mcp-mbox-b", timeout: 15 }));
    assert.equal(consumedWait.messages.length, 1);
    assert.equal(consumedWait.messages[0].msg_id, busSent.id);
    assert.equal(JSON.parse(await call("bus_inbox", { target: "mcp-mbox-b", hub: busHub })).unread_count, 0);
    // Verify bus_ack with hub: "local" also matches claimedLocalHub and clears unread mail.
    await call("bus_send", { target: mboxB.id, from: "mcp-mbox-a", bus: "general", hub: busHub, message: "second for local ack" });
    const waitSecond = JSON.parse(await call("bus_wait", { target: "mcp-mbox-b", hub: "local", timeout: 15, no_ack: true }));
    assert.equal(waitSecond.messages.length, 1);
    const ackLocal = JSON.parse(await call("bus_ack", { target: "mcp-mbox-b", hub: "local", through: waitSecond.messages[0].seq }));
    assert.equal(ackLocal.unread_count, 0);
    await call("bus_retire", { target: "mcp-mbox-a", hub: busHub });
    await call("bus_retire", { target: "mcp-mbox-b", hub: busHub });
    // After bus_retire, mcp-mbox-b is removed from claimedBus and subsequent bus_ack is refused.
    const retiredAck = (await rpc("tools/call", { name: "bus_ack", arguments: { target: "mcp-mbox-b", hub: busHub, all: true } })).result;
    assert(retiredAck.isError && /bus_register/.test(retiredAck.content[0].text), `retired mailbox must be removed from claimedBus: ${retiredAck.content[0].text}`);
    spawnSync(cli, ["bus", "stop"], { env, encoding: "utf8", timeout: 15000 });
  } finally {
    staleDaemon.close();
    for (const server of [other, left, stale]) {
      server.child.stdin.end();
      server.child.kill();
      for (const { timer } of server.pending.values()) clearTimeout(timer);
    }
  }
  console.log("PASS: combined MCP namespaces, literal messages, durable inbox, concurrent correlated reply and the pull of unread mail");
} finally {
  child.stdin.end();
  child.kill();
  for (const { timer } of pending.values()) clearTimeout(timer);
  // The daemon is asked to stop, not waited for, and one on its way out still writes into its state and may run
  // tmux: both are removed only once it has gone, found by the pid it wrote.
  let daemon = 0;
  try { daemon = Number(readFileSync(path.join(env.COMM_STATE, "com8", "daemon.pid"), "utf8").trim()); } catch { /* it never started */ }
  spawnSync(cli, ["com8", "stop"], { env, encoding: "utf8", timeout: 15000 });
  const running = () => { try { process.kill(daemon, 0); return true; } catch { return false; } };
  for (let waited = 0; daemon > 0 && running() && waited < 15000; waited += 100) await pause(100);
  if (daemon > 0 && running()) { try { process.kill(daemon, "SIGKILL"); } catch { /* it has just gone */ } }
  const tmux = spawnSync("tmux", ["-L", env.COM8_TMUX_SOCKET, "kill-server"], { env, encoding: "utf8", timeout: 5000 });
  // A tmux server that has ended leaves its socket file behind; this test's own goes once its server has.
  if (tmux.status === 0 || /no server running/.test(tmux.stderr || "")) {
    rmSync(path.join(env.TMUX_TMPDIR || "/tmp", `tmux-${process.getuid()}`, env.COM8_TMUX_SOCKET), { force: true });
  }
  rmSync(temp, { recursive: true, force: true });
}
