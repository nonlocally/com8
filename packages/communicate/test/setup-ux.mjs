#!/usr/bin/env node
// What a person sees from setup, update and doctor on an ordinary or shared machine: help that answers without
// acting, plans and refusals that say what happens and what to do next, and checks that report and go on.
// Isolated homes with their own client settings, state, data and session folders; fixture clients only.
// Run: node --test --test-concurrency=4 test/setup-ux.mjs
import { test, after } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawn, spawnSync } from "node:child_process";
import net from "node:net";
import http from "node:http";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";

const pkg = path.resolve(fileURLToPath(new URL("..", import.meta.url)));
const repo = path.resolve(pkg, "../..");
const com8 = path.join(pkg, "src/com8.mjs");
const temp = fs.mkdtempSync(path.join(os.tmpdir(), "com8-setup-ux-"));
after(() => fs.rmSync(temp, { recursive: true, force: true }));

const onPath = (name, PATH = process.env.PATH) => PATH.split(path.delimiter).map((dir) => path.join(dir, name)).find((file) => {
  try { fs.accessSync(file, fs.constants.X_OK); return true; } catch { return false; }
});

// The system's tools without any client CLI and without node: a case adds what it needs. On Linux a client or node
// can live in /usr/bin, where setup would find it.
const LEFT_OUT = ["claude", "codex", "agy", "node", "nodejs"];
const systemBin = path.join(temp, "system-bin");
fs.mkdirSync(systemBin);
for (const dir of ["/usr/bin", "/bin"]) {
  for (const name of fs.readdirSync(dir)) {
    const link = path.join(systemBin, name);
    if (LEFT_OUT.includes(name) || fs.lstatSync(link, { throwIfNoEntry: false })) continue;
    fs.symlinkSync(path.join(dir, name), link);
  }
}

// A client CLI that only writes down how it was called, and fails: a dry run or doctor must never run it.
const RECORDER = "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$0.calls\"\nexit 1\n";
// Enough of Claude Code's plugin commands for registration and restoration. It edits settings.json as Claude Code
// does, through the file's path.
const FAKE_CLAUDE = `#!/usr/bin/env node
const fs=require('node:fs'),path=require('node:path'),a=process.argv.slice(2),h=process.env.HOME,id='communicate@communicate';
fs.appendFileSync(__filename+'.calls',a.join(' ')+'\\n');
const p=path.join(process.env.CLAUDE_CONFIG_DIR,'settings.json'), cache=path.join(h,'claude-cache.json');
let s=fs.existsSync(p)?JSON.parse(fs.readFileSync(p)):{}, c=fs.existsSync(cache)?JSON.parse(fs.readFileSync(cache)):null;
const save=()=>{
 if(fs.existsSync(path.join(h,'claude-replaces-link'))){fs.rmSync(p);}
 fs.writeFileSync(p,JSON.stringify(s,null,2)+'\\n');if(c)fs.writeFileSync(cache,JSON.stringify(c));else fs.rmSync(cache,{force:true});};
if(a[0]==='--version'){console.log('2.1.0 (Claude Code fixture)');process.exit(0);}
if(a[0]!=='plugin')process.exit(7);
if(a[1]==='list'){console.log(JSON.stringify(c?[{id,scope:'user',version:c.version,enabled:s.enabledPlugins?.[id]!==false}]:[]));process.exit(0);}
if(a[1]==='marketplace'){
 s.extraKnownMarketplaces??={};
 if(a[2]==='add')s.extraKnownMarketplaces.communicate={source:{source:'directory',path:a[3]}};
 else if(a[2]==='remove')delete s.extraKnownMarketplaces.communicate;
 else process.exit(8);
}else if(['install','update'].includes(a[1])){
 const root=s.extraKnownMarketplaces?.communicate?.source?.path;
 if(fs.existsSync(path.join(h,'fail-activation')))process.exit(9);
 c={version:JSON.parse(fs.readFileSync(path.join(root,'communicate/.claude-plugin/plugin.json'))).version};
 s.enabledPlugins??={};s.enabledPlugins[id]=true;
}else if(a[1]==='uninstall'){c=null;if(s.enabledPlugins)delete s.enabledPlugins[id];}
else if(['enable','disable'].includes(a[1])){s.enabledPlugins??={};s.enabledPlugins[id]=a[1]==='enable';}
else process.exit(10);
save();
`;

let boxes = 0;
// One isolated machine: its own HOME, client configuration folders, COM8 data, state, sockets and session folder.
// The environment is built from nothing, so nothing of the machine running the test reaches it.
function sandbox({ claude = "fake", codex = "recorder", node = true } = {}) {
  const home = path.join(temp, `home-${++boxes}`), bin = path.join(home, "bin");
  fs.mkdirSync(path.join(home, ".claude/sessions"), { recursive: true });
  fs.mkdirSync(bin);
  if (node) fs.symlinkSync(process.execPath, path.join(bin, "node"));
  for (const tool of ["python3", "bash"]) fs.symlinkSync(onPath(tool), path.join(bin, tool));
  if (claude === "fake") fs.writeFileSync(path.join(bin, "claude"), FAKE_CLAUDE, { mode: 0o755 });
  else if (claude === "recorder") fs.writeFileSync(path.join(bin, "claude"), RECORDER, { mode: 0o755 });
  if (codex === "recorder") fs.writeFileSync(path.join(bin, "codex"), RECORDER, { mode: 0o755 });
  fs.writeFileSync(path.join(bin, "agy"), RECORDER, { mode: 0o755 });
  fs.writeFileSync(path.join(bin, "tailscale"), "#!/bin/sh\nexit 1\n", { mode: 0o755 });
  const env = { HOME: home, PATH: [bin, systemBin].join(path.delimiter), TMPDIR: os.tmpdir(), SHELL: "/bin/sh", LANG: "C",
    COMMUNICATE_DATA: path.join(home, "data"), COMM_STATE: path.join(home, "state"),
    CLAUDE_CONFIG_DIR: path.join(home, ".claude"), CODEX_HOME: path.join(home, ".codex"),
    XDG_CONFIG_HOME: path.join(home, ".config"), XDG_RUNTIME_DIR: path.join(home, "runtime"),
    COM8_SOCK_DIR: path.join(home, "sockets"), COM8_SESSIONS_DIR: path.join(home, ".claude/sessions"), COMM_BUS_PORT: "0",
    // A daemon started here (on purpose, or by a command that should not have) uses its own tmux server and name.
    COM8_TMUX_SOCKET: `com8-setup-ux-${process.pid}-${boxes}`, COM8_SELF: "setupuxhost" };
  const run = (args, { ok = true, entry = com8, input = "" } = {}) => {
    const command = entry.endsWith(".mjs") ? [process.execPath, entry] : [entry];
    const result = spawnSync(command[0], [...command.slice(1), ...args], { env, input, encoding: "utf8", timeout: 90000 });
    if (ok !== null) assert.equal(result.status === 0, ok, `com8 ${args.join(" ")} exited ${result.status}\n${result.stdout}${result.stderr}`);
    return result;
  };
  const calls = (name) => {
    const file = path.join(bin, `${name}.calls`);
    return fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter(Boolean) : [];
  };
  return { home, bin, env, run, calls, settings: path.join(home, ".claude/settings.json"), data: env.COMMUNICATE_DATA,
    ledger: path.join(env.COMMUNICATE_DATA, "install.json") };
}

// ---- Help answers without acting ----

test("package commands answer -h and --help with their usage and change nothing", () => {
  const box = sandbox();
  for (const [args, usage] of [[["setup", "--help"], "Usage: com8 setup"], [["setup", "-h"], "Usage: com8 setup"],
    [["setup", "--guided", "--help"], "Usage: com8 setup"], [["setup", "--claude", "--dry-run", "--help"], "Usage: com8 setup"],
    [["update", "--help"], "com8 update"], [["uninstall", "--help"], "Usage: com8 uninstall"],
    [["rollback", "-h"], "Usage: com8 rollback"], [["doctor", "--help"], "Usage: com8 doctor"],
    [["serve", "--help"], "Usage: com8 serve"]]) {
    const { stdout, stderr } = box.run(args);
    assert(stdout.includes(usage), `com8 ${args.join(" ")} printed no usage\n${stdout}${stderr}`);
    assert.equal(stderr, "", `com8 ${args.join(" ")} wrote an error\n${stderr}`);
  }
  assert(!fs.existsSync(box.data), "a help request created COM8 data");
  assert.deepEqual([...box.calls("codex"), ...box.calls("claude"), ...box.calls("agy")], [], "a help request ran a client CLI");
});

test("setup's help names every flag setup and update accept, and the same --service-inherit names as the code", () => {
  const source = (file) => fs.readFileSync(path.join(pkg, "src", file), "utf8");
  const setupSource = source("setup.mjs");
  const parseFlags = setupSource.slice(setupSource.indexOf("function parseFlags("), setupSource.indexOf("\n}\n", setupSource.indexOf("function parseFlags(")));
  const help = spawnSync(process.execPath, [com8, "setup", "--help"], { encoding: "utf8", env: { ...process.env, COMMUNICATE_DATA: path.join(temp, "help-parity-data") } }).stdout;
  assert.match(help, /^Usage: com8 setup/);
  // Every flag parseFlags compares against or reads a value from. --uninstall and --purge are the uninstall
  // command's, which runs setup with --uninstall and has its own help.
  const accepted = new Set([...parseFlags.matchAll(/a === "(-[-a-z]+)"|a\.startsWith\("(--[a-z-]+=)"\)/g)].map((m) => m[1] || m[2]));
  for (const internal of ["--uninstall", "--purge"]) accepted.delete(internal);
  assert(accepted.size >= 12, "parseFlags was not read: " + [...accepted].join(" "));
  // The guard accepts --allow-downgrade for setup and update (and tells people to add it), so help names it too.
  for (const flag of [...accepted, "--allow-downgrade"]) assert(help.includes(flag), `setup's help does not name ${flag}`);
  // The --service-inherit names: four copies, all equal.
  const list = (text, start) => [...text.slice(text.indexOf(start)).match(/\[([^\]]*)\]/)[1].matchAll(/"([A-Z0-9_]+)"/g)].map((m) => m[1]);
  const copies = {
    "setup.mjs parseFlags": list(parseFlags, 'a.startsWith("--service-inherit=")'),
    "onboarding.mjs SERVICE_ENV": list(source("onboarding.mjs"), "const SERVICE_ENV ="),
    "lifecycle.mjs INHERITABLE": list(source("lifecycle.mjs"), "const INHERITABLE ="),
    "setup help": help.slice(help.indexOf("--service-inherit=NAME")).match(/\(([^)]*)\)/)[1].split(/,\s*/).map((name) => name.trim()),
  };
  assert(copies["setup.mjs parseFlags"].includes("COM8_DIAL_HOST"), JSON.stringify(copies));
  for (const [where, names] of Object.entries(copies))
    assert.deepEqual([...names].sort(), [...copies["setup.mjs parseFlags"]].sort(), `${where} lists other --service-inherit names`);
});

test("daemon commands answer -h and --help without running", () => {
  const box = sandbox();
  const entry = path.join(repo, "bin/com8");
  try {
    for (const args of [["claim", "--help"], ["send", "someone", "-h"], ["stop", "--help"], ["start", "--help"], ["daemon", "stop", "--help"]]) {
      const { stdout } = box.run(args, { entry });
      assert(stdout.includes("Nothing was run"), `com8 ${args.join(" ")} did not answer with help\n${stdout}`);
      assert(stdout.includes(`com8 ${args[0]}`), `com8 ${args.join(" ")} did not name its command\n${stdout}`);
    }
    assert(box.run(["claim", "--help"], { entry }).stdout.includes("assign a durable identity"), "claim's help line is missing");
    assert(!fs.existsSync(path.join(box.env.COMM_STATE, "com8/daemon.pid")), "a help request started a daemon");
    // After a literal --, -h is text, as it always was: the command runs (here it finds no daemon).
    const literal = box.run(["send", "someone", "--", "-h"], { entry, ok: false });
    assert(!literal.stdout.includes("Nothing was run"), "a literal -h after -- was taken as a help request");
  } finally {
    // A start that ignored --help would have left a daemon in this home: stop it by the pid it wrote.
    const pidFile = path.join(box.env.COMM_STATE, "com8/daemon.pid");
    if (fs.existsSync(pidFile)) try { process.kill(Number(fs.readFileSync(pidFile, "utf8").trim()), "SIGTERM"); } catch {}
  }
});

// ---- Doctor reports a failing check as one row and goes on ----

for (const [name, prepare] of [
  ["unparsable Claude settings", (box) => fs.writeFileSync(box.settings, "{ not json")],
  ["a Claude settings link setup refuses", (box) => fs.symlinkSync(path.join(box.home, "missing-dotfiles/settings.json"), box.settings)],
]) {
  test(`doctor reports ${name} as one failing row and prints every other row`, () => {
    const box = sandbox();
    prepare(box);
    const { status, stdout, stderr } = box.run(["doctor"], { ok: null });
    assert.equal(status, 1, `doctor should exit 1 when a check fails\n${stdout}${stderr}`);
    assert.match(stdout, /^ {2}Claude settings +FAILED: /m, `no failing Claude settings row\n${stdout}`);
    for (const label of ["invoked package", "payload", "bus connection", "running daemon", "managed service", "node", "client activation"])
      assert.match(stdout, new RegExp(`^ {2}${label} `, "m"), `doctor stopped before its ${label} row\n${stdout}`);
    assert.equal(stderr, "", `doctor printed an error instead of a row\n${stderr}`);
  });
}

// ---- After the merges: the doctor every branch added to (integration I6) ----

const runScript = (box, file, env = box.env) => new Promise((resolve) => {
  const child = spawn(process.execPath, [file], { env, stdio: ["ignore", "pipe", "pipe"] });
  let out = "", err = "";
  child.stdout.on("data", (chunk) => { out += chunk; });
  child.stderr.on("data", (chunk) => { err += chunk; });
  child.on("close", (code) => resolve({ status: code, stdout: out, stderr: err }));
});
const row = (stdout, label) => stdout.split("\n").find((line) => line.startsWith(`  ${label} `))?.slice(2 + label.length).trim();

test("guided setup's doctor step runs the real doctor", async () => {
  const box = sandbox();
  // Guided setup with no client and no service. Its steps are stand-ins except the doctor, which is the real one.
  const guide = path.join(box.home, "guide.mjs");
  fs.writeFileSync(guide, `import { runOnboarding } from ${JSON.stringify(path.join(pkg, "src/onboarding.mjs"))};
const tools = { node: { path: process.execPath, version: process.versions.node }, python3: { path: "/usr/bin/python3", version: "3.12.0" }, bash: { path: "/bin/bash", version: "5.2.0" } };
const result = await runOnboarding(["--guided", "--no-clients", "--no-service", "--yes"], { stdinTTY: false, stdoutTTY: false,
  confirm: async () => true, ask: async () => undefined, probe: () => ({ platform: process.platform, tools, home: process.env.HOME, uid: process.getuid() }),
  setup: async (args) => console.log("setup " + JSON.stringify(args)), inspectLogin: async () => true, login: async () => {} });
console.log("status=" + result.status);
`);
  const { status, stdout, stderr } = await runScript(box, guide);
  assert.equal(status, 0, stdout + stderr);
  assert.match(stdout, /status=complete/, stdout);
  for (const label of ["invoked package", "running daemon", "device name", "managed service", "client activation"])
    assert(row(stdout, label) !== undefined, `the guided doctor printed no ${label} row\n${stdout}${stderr}`);
  assert(!stderr.includes("TypeError"), stderr);
});

test("doctor's PATH launchers check, when it cannot complete, is one FAILED row and doctor exits 1", async () => {
  const box = sandbox();
  // A HOMI-era `homi` on PATH that the system cannot read the second time it is looked at (fault injected below).
  const homi = path.join(box.home, "homi-bin");
  fs.mkdirSync(homi);
  fs.writeFileSync(path.join(homi, "homi"), "#!/bin/sh\n", { mode: 0o755 });
  const script = path.join(box.home, "doctor.mjs");
  fs.writeFileSync(script, `import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
const real = fs.lstatSync, target = ${JSON.stringify(path.join(homi, "homi"))};
let seen = 0;
fs.lstatSync = function (file, ...rest) {
  if (String(file) === target && ++seen === 2) throw Object.assign(new Error("EACCES: permission denied, lstat '" + file + "'"), { code: "EACCES" });
  return real.call(this, file, ...rest);
};
syncBuiltinESMExports();
const { runDoctor } = await import(${JSON.stringify(path.join(pkg, "src/setup.mjs"))});
await runDoctor([]);
`);
  const { status, stdout, stderr } = await runScript(box, script, { ...box.env, PATH: [homi, box.env.PATH].join(path.delimiter) });
  assert.match(row(stdout, "PATH launchers") || "", /^FAILED: EACCES: permission denied/, `no FAILED PATH launchers row\n${stdout}${stderr}`);
  assert.equal(status, 1, `doctor should exit 1 when a check fails\n${stdout}${stderr}`);
  for (const label of ["invoked package", "running daemon", "device name", "managed service", "node", "client activation"])
    assert(row(stdout, label) !== undefined, `doctor stopped before its ${label} row\n${stdout}`);
});

test("doctor shows the device name and the launchd service's domain and PATH rows", () => {
  const box = sandbox();
  // A darwin service record and a launchctl that knows no such job, so the rows are the same on every platform.
  for (const name of ["launchctl", "systemctl"])
    fs.writeFileSync(path.join(box.bin, name), `#!/bin/sh\nif [ "$1" = print ]; then echo "Could not find service \\"$2\\"" >&2; exit 113; fi\nexit 1\n`, { mode: 0o755 });
  const definition = JSON.parse(spawnSync(process.execPath, ["--input-type=module", "-e",
    `import { serviceDefinition } from ${JSON.stringify(path.join(pkg, "src/lifecycle.mjs"))}; console.log(JSON.stringify(serviceDefinition("darwin", "/usr/bin/python3", "fixture")));`],
    { env: box.env, encoding: "utf8" }).stdout);
  fs.mkdirSync(box.data, { recursive: true });
  fs.writeFileSync(box.ledger, JSON.stringify({ schema: 1, releases: [], clients: {}, links: {},
    service: { ...definition, domain: "gui", environment: { PATH: "/usr/bin:/bin" } } }));
  const { stdout } = box.run(["doctor"], { ok: null });
  assert.equal(row(stdout, "device name"), "setupuxhost (set by COM8_SELF); the daemon is not running", stdout);
  assert.equal(row(stdout, "managed service"), definition.path, stdout);
  assert.match(row(stdout, "service domain") || "", /^gui\/\d+, not loaded: launchd loads it when this user logs in at the console/, stdout);
  assert.equal(row(stdout, "service PATH"), "no folder that another account could change", stdout);
});

test("doctor and setup's plan never run a python3 another account could change, and say how to accept one", () => {
  const box = sandbox();
  // A python3 in a folder every account can write, first on PATH, behind a wrapper that writes down each run.
  const open = path.join(box.home, "open"), log = path.join(box.home, "untrusted-python3.log");
  fs.mkdirSync(open); fs.chmodSync(open, 0o777);
  fs.writeFileSync(path.join(open, "python3"), `#!/bin/sh\nprintf '%s\\n' "$*" >> ${JSON.stringify(log)}\nexec ${JSON.stringify(onPath("python3"))} "$@"\n`, { mode: 0o755 });
  // With a python3 of this account's own later on PATH, that one is used and the other is never run.
  const withOwn = { ...box.env, PATH: [open, box.env.PATH].join(path.delimiter) };
  const plain = spawnSync(process.execPath, [com8, "doctor"], { env: withOwn, encoding: "utf8", timeout: 90000 });
  assert.equal(row(plain.stdout, "device name"), "setupuxhost (set by COM8_SELF); the daemon is not running", plain.stdout + plain.stderr);
  const preview = spawnSync(process.execPath, [com8, "setup", "--dry-run", "--no-clients"], { env: withOwn, encoding: "utf8", timeout: 90000 });
  assert.match(preview.stdout, /\[dry-run\] this device's COM8 name: setupuxhost/, preview.stdout + preview.stderr);
  // With only that one, the rows say why the name is not shown and how to accept a python3.
  const noPython = path.join(box.home, "no-python-bin");
  fs.mkdirSync(noPython);
  for (const name of fs.readdirSync(systemBin)) if (!/^python/.test(name)) fs.symlinkSync(path.join(systemBin, name), path.join(noPython, name));
  fs.symlinkSync(process.execPath, path.join(noPython, "node"));
  const onlyUntrusted = { ...box.env, PATH: [open, noPython].join(path.delimiter) };
  const doctor = spawnSync(process.execPath, [com8, "doctor"], { env: onlyUntrusted, encoding: "utf8", timeout: 90000 });
  for (const label of ["device name", "COM8 sockets"]) {
    const text = row(doctor.stdout, label) || "";
    assert.match(text, /^not shown: COM8 runs its kernel only with a python3 that no other account can change\./, `${label}: ${text}\n${doctor.stdout}`);
    assert(text.includes(`COM8_PYTHON=${path.join(open, "python3")}`), `${label} does not say how to accept it: ${text}`);
  }
  const plan = spawnSync(process.execPath, [com8, "setup", "--dry-run", "--no-clients"], { env: onlyUntrusted, encoding: "utf8", timeout: 90000 });
  assert.match(plan.stdout, /\[dry-run\] this device's COM8 name: not shown: COM8 runs its kernel only with a python3/, plan.stdout + plan.stderr);
  assert(!fs.existsSync(log), "a python3 another account can change was run:\n" + (fs.existsSync(log) ? fs.readFileSync(log, "utf8") : ""));
});

// ---- A dry run executes no client binary ----

test("setup and update dry runs find client CLIs on PATH without running them", () => {
  const box = sandbox({ claude: "recorder" });
  for (const args of [["setup", "--dry-run", "--codex"], ["setup", "--dry-run"], ["update", "--dry-run"], ["setup", "--dry-run", "--antigravity"]]) {
    const { stdout } = box.run(args);
    if (args.length !== 3 || args[2] === "--codex") assert(stdout.includes("would run: codex plugin marketplace add"), `com8 ${args.join(" ")} did not plan Codex\n${stdout}`);
  }
  assert.deepEqual(box.calls("codex"), [], "a dry run ran codex");
  assert.deepEqual(box.calls("claude"), [], "a dry run ran claude");
  assert.deepEqual(box.calls("agy"), [], "a dry run ran agy");
});

test("a guided dry run finds Claude Code and Codex without running them", () => {
  const box = sandbox({ claude: "recorder" });
  const { stdout } = box.run(["setup", "--install-missing", "--claude", "--codex", "--no-service", "--dry-run"]);
  assert.match(stdout, /reuse: claude \(found at .*checked when the plan is applied/, `the plan did not say how it found claude\n${stdout}`);
  assert.match(stdout, /reuse: codex \(found at /, `the plan did not say how it found codex\n${stdout}`);
  assert.deepEqual([...box.calls("claude"), ...box.calls("codex")], [], "a guided dry run ran a client CLI");
});

// ---- Doctor reads files only unless asked: no client CLI, no hub request ----

// The test's own process must keep running while doctor waits on its hub, so this run does not block.
const runAsync = (box, args) => new Promise((resolve) => {
  const child = spawn(process.execPath, [com8, ...args], { env: box.env, stdio: ["ignore", "pipe", "pipe"] });
  let stdout = "", stderr = "";
  child.stdout.on("data", (chunk) => { stdout += chunk; });
  child.stderr.on("data", (chunk) => { stderr += chunk; });
  child.on("close", (status) => resolve({ status, stdout, stderr }));
});

test("doctor contacts the saved hub only with --online and runs registered client CLIs only with --clients", async () => {
  const box = sandbox();
  // A saved local hub on loopback that counts the connections it gets and answers none.
  let contacts = 0;
  const hub = net.createServer((socket) => { contacts++; socket.destroy(); });
  await new Promise((resolve) => hub.listen(0, "127.0.0.1", resolve));
  try {
    const url = `http://127.0.0.1:${hub.address().port}`;
    fs.mkdirSync(path.join(box.env.COMM_STATE, "bus"), { recursive: true, mode: 0o700 });
    fs.writeFileSync(path.join(box.env.COMM_STATE, "bus/client.json"), JSON.stringify({ default: url,
      connections: { [url]: { url, local: true, principal: "p_fixture", token: "fixture-token" } } }), { mode: 0o600 });
    fs.mkdirSync(box.data, { recursive: true });
    fs.writeFileSync(box.ledger, JSON.stringify({ schema: 1, clients: { claude: {}, codex: {} }, links: {}, releases: [] }));

    const plain = await runAsync(box, ["doctor"]);
    assert.equal(contacts, 0, "plain doctor contacted the saved hub");
    assert.deepEqual([...box.calls("claude"), ...box.calls("codex"), ...box.calls("agy")], [], "plain doctor ran a client CLI");
    assert.match(plain.stdout, /bus connection .*not contacted \(com8 doctor --online/, plain.stdout);
    assert.match(plain.stdout, /codex plugin +registered by this installation; codex at .* not run/, plain.stdout);
    assert(!`${plain.stdout}${plain.stderr}`.includes("fixture-token"), "doctor printed the saved credential");

    await runAsync(box, ["doctor", "--online"]);
    assert(contacts > 0, "doctor --online did not ask the saved hub");
    assert.deepEqual([...box.calls("claude"), ...box.calls("codex")], [], "doctor --online ran a client CLI");

    await runAsync(box, ["doctor", "--clients"]);
    assert(box.calls("codex").includes("--version"), "doctor --clients did not ask the registered Codex");
    assert(box.calls("claude").includes("plugin list --json"), "doctor --clients did not ask the registered Claude Code");
    assert.deepEqual(box.calls("agy"), [], "doctor --clients ran agy, which this installation never registered");
  } finally { hub.close(); }

  // A client this installation did not register is not run, even with --clients.
  const fresh = sandbox();
  const shown = fresh.run(["doctor", "--clients"]).stdout;
  assert.deepEqual([...fresh.calls("claude"), ...fresh.calls("codex"), ...fresh.calls("agy")], [], "doctor ran a client CLI nobody registered");
  assert.match(shown, /codex plugin +not registered by this installation/, shown);
  assert.match(fresh.run(["doctor", "--bogus"], { ok: false }).stderr, /unknown doctor flag: --bogus/);
});

test("doctor --online shows the hub's account and device names escaped, each on its one row", async () => {
  const box = sandbox();
  // A saved local hub on loopback whose snapshot names this device's account and device as another machine chose.
  let answer;
  const hub = http.createServer((request, response) => {
    request.resume();
    request.on("end", () => {
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(JSON.stringify({ ok: true, server_id: "fixture-hub", buses: [], ...answer }));
    });
  });
  await new Promise((resolve) => hub.listen(0, "127.0.0.1", resolve));
  const row = (stdout, name) => stdout.split("\n").find((line) => new RegExp(`^ *${name} {2,}`).test(line))?.replace(new RegExp(`^ *${name} +`), "");
  try {
    const url = `http://127.0.0.1:${hub.address().port}`;
    fs.mkdirSync(path.join(box.env.COMM_STATE, "bus"), { recursive: true, mode: 0o700 });
    fs.writeFileSync(path.join(box.env.COMM_STATE, "bus/client.json"), JSON.stringify({ default: url,
      connections: { [url]: { url, local: true, principal: "p_fixture", token: "fixture-token" } } }), { mode: 0o600 });
    const marker = " [non-printable characters shown escaped]";
    answer = { user: "alice\u009b2J\u009b31mROOT\\x9b", device: "lap\u202epot\u0085next\u2028end",
      device_id: "d\u009d" + "x".repeat(200) };
    const { stdout } = await runAsync(box, ["doctor", "--online"]);
    // No raw C1 control, bidi control or line/paragraph separator reaches the screen, so every row is one line.
    assert.doesNotMatch(stdout, /[\u0080-\u009f\u202a-\u202e\u2066-\u2069\u2028\u2029]/u, JSON.stringify(stdout));
    assert.equal(row(stdout, "bus account"), "alice\\x9b2J\\x9b31mROOT\\\\x9b" + marker, stdout);
    assert.equal(row(stdout, "bus device"), "lap\\u202epot\\x85next\\u2028end" + marker, stdout);
    assert.equal(row(stdout, "bus device ID"), "d\\x9d" + "x".repeat(158) + "...(+42 more)" + marker, stdout);
    // Ordinary names, in any script and with an emoji, print as they are.
    answer = { user: "José Ñúñez", device: "東京の ノート 🎉", device_id: "device-1" };
    const plain = (await runAsync(box, ["doctor", "--online"])).stdout;
    assert.equal(row(plain, "bus account"), "José Ñúñez", plain);
    assert.equal(row(plain, "bus device"), "東京の ノート 🎉", plain);
    assert.equal(row(plain, "bus device ID"), "device-1", plain);
  } finally { hub.close(); }
});

// ---- node, python3 and tmux: where they are, who owns them, and a clear message when node is missing ----

test("a tool owned by another account is named with that account; this user's and root's are not", async () => {
  const { describeTool, accountName } = await import(path.join(pkg, "src/ownership.mjs"));
  const me = os.userInfo().username, uid = process.getuid();
  assert.equal(accountName(uid), me);
  const own = path.join(temp, "own-tool");
  fs.writeFileSync(own, "#!/bin/sh\n", { mode: 0o755 });
  assert.equal(describeTool("tool", own).warning, null, "this user's own tool was reported as another account's");
  assert.match(describeTool("tool", own).line, new RegExp(`\\(owner ${me}\\)$`));
  // Seen from another account, the same file is foreign; a root-owned one never is.
  const other = uid + 1;
  assert.match(describeTool("tool", own, { uid: other }).warning ?? "", new RegExp(`tool belongs to another account \\(${me}\\)`));
  assert.equal(describeTool("sh", "/bin/sh", { uid: other }).warning, null, "a root-owned tool was reported as another account's");
  // A link on PATH that another account owns counts, as in that account's Homebrew bin: the warning names it.
  const link = path.join(temp, "linked-sh");
  fs.symlinkSync("/bin/sh", link);
  const linked = describeTool("sh", link, { uid: other });
  assert.match(linked.line, / -> .*sh \(owner root\)$/);
  assert.match(linked.warning ?? "", new RegExp(`\\(${me}\\)`));
});

test("doctor and setup's plan show where node, python3 and tmux are and who owns them", () => {
  const box = sandbox();
  const node = path.join(box.bin, "node");
  const row = new RegExp(`node +${node.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")} -> .* \\(owner [^)]+\\)`);
  const doctor = box.run(["doctor"]).stdout;
  assert.match(doctor, row, doctor);
  assert.match(doctor, /^ {2}python3 +.*\(owner /m, doctor);
  assert.match(doctor, /^ {2}tmux +(not on PATH|.*\(owner )/m, doctor);
  assert.match(doctor, /^ {2}login shell +\/bin\/sh.* \(owner root\)/m, doctor);
  const plan = box.run(["setup", "--dry-run", "--no-clients"]).stdout;
  assert(plan.includes("Tools COM8 runs, as found on PATH:"), plan);
  assert.match(plan, row, plan);
});

test("the MCP launchers name a missing node and say how to get it", () => {
  // Only what the launchers themselves run: an absence test builds its own PATH, so no node can be on it.
  const tools = path.join(temp, "launcher-tools");
  fs.mkdirSync(tools, { recursive: true });
  for (const tool of ["dirname"]) if (!fs.existsSync(path.join(tools, tool))) fs.symlinkSync(onPath(tool), path.join(tools, tool));
  for (const launcher of [path.join(repo, "plugins/communicate/bin/communicate-mcp"), path.join(pkg, "vendor/plugins/communicate/bin/communicate-mcp")]) {
    const result = spawnSync(onPath("bash"), [launcher], { env: { PATH: tools, HOME: temp }, encoding: "utf8" });
    assert.equal(result.status, 127, `${launcher}\n${result.stderr}`);
    assert(result.stderr.includes("COM8 needs Node.js 20 or later, and no node command is on PATH."), `${launcher}\n${result.stderr}`);
    assert(result.stderr.includes("https://nodejs.org/"), result.stderr);
    assert(!result.stderr.includes("exec: node"), result.stderr);
  }
});

// ---- A symlinked client settings file: write through a safe link, refuse every other ----

const ORIGINAL = { permissions: { allow: ["Read(/fixture)"] }, enabledPlugins: { "other@fixture": true } };
const canonicalJson = (value) => JSON.stringify(value, null, 2) + "\n";
// A dotfiles folder in the case's home, and ~/.claude/settings.json linked to its file by a relative link.
function dotfiles(box, { mode = 0o644, dir = "dotfiles" } = {}) {
  const folder = path.join(box.home, dir, "claude"), target = path.join(folder, "settings.json");
  fs.mkdirSync(folder, { recursive: true });
  fs.writeFileSync(target, canonicalJson(ORIGINAL), { mode });
  fs.chmodSync(target, mode);
  const text = `../${dir}/claude/settings.json`;
  fs.symlinkSync(text, box.settings);
  return { folder, target, text };
}
const isLinkTo = (file, text) => fs.lstatSync(file).isSymbolicLink() && fs.readlinkSync(file) === text;
const json = (file) => JSON.parse(fs.readFileSync(file, "utf8"));

// The same release under another version, so that an update and a rollback change the registration. It is the next
// patch of this package's own version, as a pre-release, so it is always newer than the release under test: an
// older one would be refused as a downgrade.
const NEXT_VERSION = (() => {
  const [major, minor, patch] = json(path.join(pkg, "package.json")).version.split(/[-+]/)[0].split(".").map(Number);
  return `${major}.${minor}.${patch + 1}-fixture`;
})();
let nextEntry;
function nextArtifact() {
  if (nextEntry) return nextEntry;
  const next = path.join(temp, "next-artifact");
  fs.mkdirSync(next);
  for (const name of ["src", "vendor", "package.json", "LICENSE"]) fs.cpSync(path.join(pkg, name), path.join(next, name), { recursive: true });
  fs.symlinkSync(path.join(pkg, "node_modules"), path.join(next, "node_modules"));
  const metadata = json(path.join(next, "package.json"));
  metadata.version = NEXT_VERSION;
  fs.writeFileSync(path.join(next, "package.json"), JSON.stringify(metadata));
  const file = path.join(next, "vendor/release.json"), manifest = json(file);
  manifest.version = metadata.version;
  for (const [prefix, rows] of [["vendor", manifest.files], ["", manifest.packageFiles]])
    for (const name of Object.keys(rows)) rows[name] = createHash("sha256").update(fs.readFileSync(path.join(next, prefix, name))).digest("hex");
  fs.writeFileSync(file, JSON.stringify(manifest));
  return (nextEntry = path.join(next, "src/com8.mjs"));
}

test("setup, update, rollback and uninstall write through a dotfiles link to its file and keep the link", () => {
  const box = sandbox();
  const { folder, target, text } = dotfiles(box);
  const preview = box.run(["setup", "--claude", "--dry-run"]).stdout;
  assert(preview.includes(`${box.settings}, a symlink: setup writes ${fs.realpathSync(target)} and keeps the link`), preview);
  assert(isLinkTo(box.settings, text) && fs.readFileSync(target, "utf8") === canonicalJson(ORIGINAL), "a dry run changed the link or its file");

  box.run(["setup", "--claude"]);
  assert(isLinkTo(box.settings, text), "setup replaced the link");
  const first = json(target).extraKnownMarketplaces?.communicate?.source?.path;
  assert(first?.includes(`${path.sep}integrations${path.sep}`), "setup did not register the marketplace in the linked file");
  assert.equal(json(target).enabledPlugins["communicate@communicate"], true);
  assert.equal(json(target).enabledPlugins["other@fixture"], true, "setup lost an unrelated setting");
  assert.equal(fs.statSync(target).mode & 0o777, 0o644, "setup changed the linked file's mode");
  const listBackups = () => fs.readdirSync(path.dirname(box.settings)).filter((name) => name.startsWith("settings.json.communicate-backup-")).sort();
  const backups = listBackups();
  assert.equal(backups.length, 1, "no private backup beside the link");
  assert.equal(fs.readFileSync(path.join(path.dirname(box.settings), backups[0]), "utf8"), canonicalJson(ORIGINAL), "the backup does not hold the file's earlier content");
  assert.deepEqual(fs.readdirSync(folder), ["settings.json"], "setup left files in the dotfiles folder");

  // An update to another release rewrites the registration, and a rollback rewrites it again. Each writes the
  // linked file (a new backup of it each time) and keeps the link.
  const next = nextArtifact();
  box.run(["update", "--claude"], { entry: next });
  assert(isLinkTo(box.settings, text), "update replaced the link");
  assert.equal(listBackups().length, 2, "update did not write the linked file");
  assert.equal(json(path.join(box.data, "install.json")).current.includes(NEXT_VERSION), true, "update did not activate the other release");
  box.run(["rollback"], { entry: next });
  assert(isLinkTo(box.settings, text), "rollback replaced the link");
  assert.equal(listBackups().length, 3, "rollback did not write the linked file");
  assert.equal(json(target).extraKnownMarketplaces.communicate.source.path, first, "rollback did not restore the first registration in the linked file");

  box.run(["uninstall", "--claude"], { entry: next });
  assert(isLinkTo(box.settings, text), "uninstall replaced the link");
  // Uninstall puts back the keys setup owns, as it does for a plain file: an emptied parent object can remain.
  const restored = Object.fromEntries(Object.entries(json(target)).filter(([, value]) => JSON.stringify(value) !== "{}"));
  assert.deepEqual(restored, ORIGINAL, "uninstall did not restore the linked file's content");
  assert.deepEqual(fs.readdirSync(folder), ["settings.json"], "a step left files in the dotfiles folder");
});

test("a failed activation restores the linked file and keeps the link", () => {
  const box = sandbox();
  const { target, text } = dotfiles(box);
  fs.writeFileSync(path.join(box.home, "fail-activation"), "fixture");
  const { stderr } = box.run(["setup", "--claude"], { ok: false });
  assert.match(stderr, /Activation failed; previous payload restored/);
  assert(isLinkTo(box.settings, text), "the failed setup replaced the link");
  // Recovery puts back the keys setup owns, as it does for a plain file (it may leave an empty parent object).
  const after = json(target);
  assert.equal(after.extraKnownMarketplaces?.communicate, undefined, "the failed setup left its marketplace in the linked file");
  assert.equal(after.enabledPlugins["communicate@communicate"], undefined, "the failed setup left its plugin enabled in the linked file");
  assert.deepEqual({ permissions: after.permissions, enabledPlugins: after.enabledPlugins }, ORIGINAL, "the failed setup changed other settings");
});

test("setup says so when a client CLI replaces the link with a file, and how to put the link back", () => {
  const box = sandbox();
  const { target, text } = dotfiles(box, { dir: "dot files" });
  fs.writeFileSync(path.join(box.home, "claude-replaces-link"), "fixture");
  const { stdout } = box.run(["setup", "--claude"]);
  assert(stdout.includes(`warning: ${box.settings} was a symlink to ${target}, and a client CLI replaced it with a regular file`), stdout);
  assert(!fs.lstatSync(box.settings).isSymbolicLink(), "the fixture client did not replace the link");
  // The command is quoted for the shell and restores the link's own (relative) text: run it as printed.
  const command = stdout.match(/To keep the link, run: (.*)$/m)?.[1];
  assert(command?.includes(`ln -sfn -- '${text}' '${box.settings}'`), stdout);
  const restore = spawnSync("/bin/sh", ["-c", command], { env: box.env, encoding: "utf8" });
  assert.equal(restore.status, 0, restore.stderr);
  assert(isLinkTo(box.settings, text), "the printed command did not restore the link with its own text");
  assert.equal(json(target).enabledPlugins["communicate@communicate"], true, "the printed command lost the client's changes");
});

for (const [name, prepare, reason] of [
  ["a dangling link", (box) => fs.symlinkSync(path.join(box.home, "missing/settings.json"), box.settings), /nothing is there \(a dangling link\)/],
  ["a link to another account's file", (box) => fs.symlinkSync("/etc/hosts", box.settings), /the file belongs to another account \(root\)/],
  ["a link to a folder", (box) => { fs.mkdirSync(path.join(box.home, "dotfiles/claude"), { recursive: true }); fs.symlinkSync(path.join(box.home, "dotfiles/claude"), box.settings); }, /does not lead to a regular file/],
  ["a link in a folder anyone can write", (box) => { dotfiles(box); fs.chmodSync(path.dirname(box.settings), 0o777); }, /another account can write .*\.claude, so it could replace the link \(chmod g-w,o-w '.*\.claude' fixes that\)/],
  ["a link to a file in a folder anyone can write", (box) => { const { folder } = dotfiles(box); fs.chmodSync(folder, 0o777); }, /another account can write .*dotfiles.claude, so it could replace the file \(chmod g-w,o-w '/],
  ["a link to a file anyone can write", (box) => dotfiles(box, { mode: 0o666 }), /another account can write the file \(chmod g-w,o-w '.*settings\.json' fixes that\)/],
  ["a chain of links", (box) => { const { target } = dotfiles(box); fs.renameSync(box.settings, path.join(box.home, "middle-link")); fs.symlinkSync(path.join(box.home, "middle-link"), box.settings); assert(fs.existsSync(target)); }, /leads to another link \(a chain of links\)/],
  ["a link through a linked folder", (box) => { const { folder } = dotfiles(box); fs.rmSync(box.settings); fs.symlinkSync(folder, path.join(box.home, "linked-folder")); fs.symlinkSync(path.join(box.home, "linked-folder/settings.json"), box.settings); }, /passes through another link/],
]) {
  test(`setup shows its plan, then refuses ${name} with the link, its target and the choices`, () => {
    const box = sandbox();
    prepare(box);
    const before = fs.readlinkSync(box.settings);
    const { stdout, stderr } = box.run(["setup", "--claude"], { ok: false });
    assert(stdout.includes("Setup plan:") && stdout.includes("Claude Code: setup refuses to write"), `no plan before the refusal\n${stdout}`);
    assert.match(stderr, reason, stderr);
    assert(stderr.includes(`through the symlink ${box.settings} -> `), `the refusal did not name the link and its target\n${stderr}`);
    assert(stderr.includes("com8 setup --codex registers only Codex") && stderr.includes("com8 setup --no-clients"), `the refusal gave no choices\n${stderr}`);
    assert.equal(fs.readlinkSync(box.settings), before, "the refusal changed the link");
    assert(!fs.existsSync(box.data), "the refusal changed the installation");
  });
}

test("plain non-interactive setup and a dry run show the plan before refusing a link", () => {
  const box = sandbox({ codex: "none" });
  fs.symlinkSync(path.join(box.home, "missing/settings.json"), box.settings);
  const plain = box.run(["setup"], { ok: false });
  assert(plain.stdout.includes("No interactive terminal, so setup applies its default plan:"), plain.stdout);
  assert(plain.stdout.includes("Claude Code: setup refuses to write"), plain.stdout);
  assert.match(plain.stderr, /dangling link[\s\S]*com8 setup --codex registers only Codex; com8 setup --no-clients/, plain.stderr);
  const dry = box.run(["setup", "--dry-run", "--claude"], { ok: false });
  assert.match(dry.stdout, /payload[\s\S]*would refuse Claude Code: setup will not write/, dry.stdout);
  assert.match(dry.stderr, /dangling link/, dry.stderr);
  assert(!fs.existsSync(box.data), "a refusal changed the installation");
});

test("Codex's config.toml follows the same rule", () => {
  const box = sandbox();
  fs.mkdirSync(box.env.CODEX_HOME);
  const config = path.join(box.env.CODEX_HOME, "config.toml");
  fs.symlinkSync(path.join(box.home, "missing/config.toml"), config);
  const refused = box.run(["setup", "--codex", "--dry-run"], { ok: false });
  assert.match(refused.stderr, new RegExp(`Codex configuration through the symlink ${config.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")} -> .*dangling link`), refused.stderr);
  assert(refused.stderr.includes("com8 setup --claude registers only Claude Code"), refused.stderr);
  fs.rmSync(config);
  fs.mkdirSync(path.join(box.home, "dotfiles/codex"), { recursive: true });
  const target = path.join(box.home, "dotfiles/codex/config.toml");
  fs.writeFileSync(target, "", { mode: 0o600 });
  fs.symlinkSync(target, config);
  const planned = box.run(["setup", "--codex", "--dry-run"]).stdout;
  assert(planned.includes(`config.toml is a symlink, so Codex is given ${fs.realpathSync(target)} to write`), planned);
  assert.deepEqual(box.calls("codex"), [], "a dry run ran codex");
});

test("doctor says where setup writes a linked settings file", () => {
  const box = sandbox();
  const { target } = dotfiles(box);
  const shown = box.run(["doctor"]).stdout;
  assert(shown.includes(`Claude settings          symlink to ${fs.realpathSync(target)}; setup writes through it`), shown);
});

// ---- update keeps the clients this installation registered ----

// The clients a plan registers, from a dry run's lines.
const planned = (stdout) => ({ claude: /would run: claude plugin/.test(stdout), codex: /would run: codex plugin/.test(stdout) });

test("update after --no-clients registers no client", () => {
  const box = sandbox();
  box.run(["setup", "--no-clients"]);
  assert.deepEqual(planned(box.run(["update", "--dry-run"]).stdout), { claude: false, codex: false });
  const { stdout } = box.run(["update"]);
  assert.match(stdout, /no client registered, and update keeps it so/, stdout);
  assert.deepEqual([...box.calls("claude"), ...box.calls("codex")], [], "update ran a client CLI on an installation without clients");
  assert.deepEqual(json(box.ledger).clients, {}, "update registered a client");
  assert(!fs.existsSync(box.settings), "update wrote Claude settings");
});

test("update after one client refreshes that client only", () => {
  // Claude Code alone, for real.
  const box = sandbox();
  box.run(["setup", "--claude"]);
  assert.deepEqual(planned(box.run(["update", "--dry-run"]).stdout), { claude: true, codex: false });
  const before = box.calls("claude").length;
  box.run(["update"]);
  assert(box.calls("claude").length > before, "update did not refresh Claude Code");
  assert.deepEqual(box.calls("codex"), [], "update ran codex, which this installation never registered");
  assert.deepEqual(Object.keys(json(box.ledger).clients), ["claude"]);
  // Codex alone, as the record of an earlier `setup --codex` (registration itself needs a real Codex).
  const codex = sandbox();
  codex.run(["setup", "--no-clients"]);
  const ledger = json(codex.ledger);
  ledger.clients = { codex: { marketRoot: path.join(codex.data, "integrations/earlier") } };
  fs.writeFileSync(codex.ledger, JSON.stringify(ledger));
  assert.deepEqual(planned(codex.run(["update", "--dry-run"]).stdout), { claude: false, codex: true });
  assert.deepEqual(codex.calls("claude"), [], "a dry run ran claude");
});

test("update after both clients refreshes both, and explicit flags still choose", () => {
  const box = sandbox();
  box.run(["setup", "--claude"]);
  const ledger = json(box.ledger);
  ledger.clients.codex = { marketRoot: path.join(box.data, "integrations/earlier") };
  fs.writeFileSync(box.ledger, JSON.stringify(ledger));
  assert.deepEqual(planned(box.run(["update", "--dry-run"]).stdout), { claude: true, codex: true });
  assert.deepEqual(planned(box.run(["update", "--dry-run", "--claude"]).stdout), { claude: true, codex: false });
  assert.deepEqual(planned(box.run(["update", "--dry-run", "--no-clients"]).stdout), { claude: false, codex: false });
  // Plain setup keeps registering the default clients, and its plan says it adds one the record lacks.
  const fresh = sandbox({ codex: "none" });
  fresh.run(["setup", "--no-clients"]);
  const plain = fresh.run(["setup"]).stdout;
  // Codex's CLI is not on this case's PATH: the note names only the client setup will add.
  assert.match(plain, /note: this installation has not registered Claude Code; plain setup adds it, while com8 update keeps/, plain);
  assert.match(plain, /skip Codex: its CLI is not on PATH/, plain);
  assert.deepEqual(Object.keys(json(fresh.ledger).clients), ["claude"], "plain setup did not register its default client");
  // With no installation recorded, update registers the default clients, as setup does.
  assert.deepEqual(planned(sandbox().run(["update", "--dry-run"]).stdout), { claude: true, codex: true });
});

// ---- A registered client that a run leaves alone is named ----

test("a run that does not refresh a registered client says so, in the dry run and for real", () => {
  const box = sandbox();
  box.run(["setup", "--claude"]);
  const ledger = json(box.ledger), earlier = path.join(box.data, "integrations/earlier");
  ledger.clients.codex = { marketRoot: earlier };
  fs.writeFileSync(box.ledger, JSON.stringify(ledger));
  const line = `note: Codex stays registered to ${earlier}; this run does not refresh it (com8 update --codex does)`;
  assert(box.run(["update", "--claude", "--dry-run"]).stdout.includes(line), "the dry run did not name the Codex registration it leaves");
  assert(box.run(["update", "--claude"]).stdout.includes(line), "the update did not name the Codex registration it leaves");
  const none = box.run(["update", "--no-clients", "--dry-run"]).stdout;
  assert(none.includes("note: Claude Code stays registered to ") && none.includes(line), none);
  assert(!box.run(["update", "--dry-run"]).stdout.includes("note: "), "an update that refreshes every registered client printed a note");
});

// ---- A dry run says what the real run would do ----

test("a dry run says a staged release is verified, not copied, and a replaced marketplace is replaced", () => {
  const box = sandbox();
  const first = box.run(["setup", "--no-clients", "--dry-run"]).stdout;
  assert.match(first, /\[dry-run\] would copy payload -> /, first);
  assert.match(first, /\[dry-run\] would point symlink /, first);
  box.run(["setup", "--no-clients"]);
  const again = box.run(["setup", "--no-clients", "--dry-run"]).stdout;
  assert.match(again, /\[dry-run\] payload already staged at .*; would verify it/, again);
  assert.match(again, /\[dry-run\] .*current already points at /, again);
  assert(!again.includes("would copy payload"), again);

  const oldMarket = path.join(box.home, "old checkout/plugins");
  fs.mkdirSync(oldMarket, { recursive: true });
  fs.writeFileSync(box.settings, JSON.stringify({ extraKnownMarketplaces: { communicate: { source: { source: "directory", path: oldMarket } } } }));
  const replacing = box.run(["setup", "--claude", "--dry-run"]).stdout;
  assert(replacing.includes(`[dry-run] would replace extraKnownMarketplaces.communicate (was ${oldMarket}) + enabledPlugins`), replacing);
  fs.writeFileSync(box.settings, "{}");
  assert.match(box.run(["setup", "--claude", "--dry-run"]).stdout, /\[dry-run\] would add extraKnownMarketplaces\.communicate \+ enabledPlugins/);
});

// ---- The replaced-marketplace warning names only what this run strands ----

test("the marketplace warning names only plugins the replaced marketplace lists", () => {
  const box = sandbox();
  const oldMarket = path.join(box.home, "old release/plugins");
  fs.mkdirSync(path.join(oldMarket, ".claude-plugin"), { recursive: true });
  const listing = (names) => fs.writeFileSync(path.join(oldMarket, ".claude-plugin/marketplace.json"),
    JSON.stringify({ name: "communicate", plugins: names.map((name) => ({ name, source: `./${name}` })) }));
  fs.writeFileSync(box.settings, JSON.stringify({ extraKnownMarketplaces: { communicate: { source: { source: "directory", path: oldMarket } } },
    enabledPlugins: { "phone@communicate": true } }));
  // The old marketplace lists only communicate, as COM8's does: phone was already unresolved.
  listing(["communicate"]);
  const unlisted = box.run(["setup", "--claude", "--dry-run"]).stdout;
  assert(!unlisted.includes("phone@communicate"), `the warning blamed this run for a plugin the old marketplace does not list\n${unlisted}`);
  listing(["communicate", "phone"]);
  assert.match(box.run(["setup", "--claude", "--dry-run"]).stdout, /come from it and stop resolving while COM8 is installed: phone@communicate/);
  // A list that cannot be read: the plugin is still named, without blaming this run.
  fs.rmSync(path.join(oldMarket, ".claude-plugin/marketplace.json"));
  assert.match(box.run(["setup", "--claude", "--dry-run"]).stdout, /plugin list could not be read.*may not have resolved before either\): phone@communicate/);
});

// ---- The guided setup does not contact the saved hub either ----

test("a guided setup run makes no connection to the saved hub", async () => {
  const box = sandbox();
  let contacts = 0;
  const hub = net.createServer((socket) => { contacts++; socket.destroy(); });
  await new Promise((resolve) => hub.listen(0, "127.0.0.1", resolve));
  try {
    const url = `https://127.0.0.1:${hub.address().port}`;
    fs.mkdirSync(path.join(box.env.COMM_STATE, "bus"), { recursive: true, mode: 0o700 });
    fs.writeFileSync(path.join(box.env.COMM_STATE, "bus/client.json"), JSON.stringify({ default: url,
      connections: { [url]: { url, principal: "p_fixture", token: "fixture-token" } } }), { mode: 0o600 });
    // The interactive guide, as bare `com8 setup` in a terminal starts it, declining every question. Its bus status
    // is not injected: the guide's own is what runs.
    const guide = path.join(box.home, "guide.mjs");
    fs.writeFileSync(guide, `import { runOnboarding } from ${JSON.stringify(path.join(pkg, "src/onboarding.mjs"))};
const tools = { node: { path: process.execPath, version: process.versions.node }, python3: { path: "/usr/bin/python3", version: "3.12.0" }, bash: { path: "/bin/bash", version: "5.2.0" } };
const result = await runOnboarding([], { stdinTTY: true, stdoutTTY: true, confirm: async () => false, ask: async () => undefined,
  probe: () => ({ platform: process.platform, tools, home: process.env.HOME, uid: process.getuid() }) });
console.log("status=" + result.status);
`);
    const { status, stdout, stderr } = await new Promise((resolve) => {
      const child = spawn(process.execPath, [guide], { env: box.env, stdio: ["ignore", "pipe", "pipe"] });
      let out = "", err = "";
      child.stdout.on("data", (chunk) => { out += chunk; });
      child.stderr.on("data", (chunk) => { err += chunk; });
      child.on("close", (code) => resolve({ status: code, stdout: out, stderr: err }));
    });
    assert.equal(status, 0, stdout + stderr);
    assert.match(stdout, /status=cancelled/, stdout);
    assert.match(stdout, /^Bus: https:\/\/127\.0\.0\.1:\d+ \(remote; saved; not verified\)/m, stdout);
    assert.equal(contacts, 0, "the guided setup contacted the saved hub");
    assert(!`${stdout}${stderr}`.includes("fixture-token"), "the guide printed the saved credential");
  } finally { hub.close(); }
});

// ---- No spelling of a daemon command acts on -h or --help ----

test("com8 X, com8 daemon X, communicate com8 X and com8 native com8 X answer help and act on nothing", () => {
  const box = sandbox();
  // Unix socket paths are short: this case's daemon keeps its state and sockets directly under /tmp.
  const short = fs.mkdtempSync("/tmp/c8ux-");
  Object.assign(box.env, { COMM_STATE: path.join(short, "state"), COM8_SOCK_DIR: path.join(short, "socks") });
  const com8Bin = path.join(repo, "bin/com8"), communicate = path.join(repo, "bin/communicate");
  const pidFile = path.join(short, "state/com8/daemon.pid");
  const daemonPid = () => fs.existsSync(pidFile) ? Number(fs.readFileSync(pidFile, "utf8").trim()) : null;
  const alive = (pid) => { try { process.kill(pid, 0); return true; } catch { return false; } };
  try {
    box.run(["com8", "start"], { entry: communicate });
    const pid = daemonPid();
    assert(pid && alive(pid), "the case's daemon did not start");
    for (const [entry, args] of [
      [com8Bin, ["stop", "--help"]], [com8Bin, ["daemon", "stop", "--help"]],
      [communicate, ["com8", "stop", "--help"]], [communicate, ["com8", "stop", "-h"]],
      [communicate, ["com8", "claim", "--help"]],
      [communicate, ["com8", "send", "someone", "-h"]], [communicate, ["com8", "inbox", "--help"]],
      [com8Bin, ["native", "com8", "stop", "--help"]], [com8Bin, ["native", "com8", "claim", "--help"]],
    ]) {
      const { stdout, stderr } = box.run(args, { entry });
      const shown = `${path.basename(entry)} ${args.join(" ")}`;
      assert(stdout.includes("Nothing was run"), `${shown} did not answer with help\n${stdout}${stderr}`);
      assert(!/invalid name|stopped/.test(stdout + stderr), `${shown} acted\n${stdout}${stderr}`);
      assert(alive(pid), `${shown} stopped the daemon`);
    }
    // wait keeps its own usage: a wait only reads, and a pull refuses an option it does not know.
    const waited = box.run(["com8", "wait", "--unread", "--help"], { entry: communicate, ok: false });
    assert(waited.stderr.includes("usage: communicate com8 wait"), waited.stderr);
    assert(alive(pid), "wait --help stopped the daemon");
    // After a literal --, -h is message text, as it always was.
    assert(!box.run(["com8", "send", "someone", "--", "-h"], { entry: communicate, ok: null }).stdout.includes("Nothing was run"));
    box.run(["com8", "stop"], { entry: communicate });
    for (let i = 0; i < 100 && alive(pid); i++) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 50);
    assert(!alive(pid), "the case's daemon did not stop");
    for (const [entry, args] of [[communicate, ["com8", "start", "--help"]], [com8Bin, ["native", "com8", "start", "-h"]]]) {
      assert(box.run(args, { entry }).stdout.includes("Nothing was run"), `${args.join(" ")} did not answer with help`);
      const started = daemonPid();
      assert(!started || !alive(started), `${path.basename(entry)} ${args.join(" ")} started a daemon`);
    }
  } finally {
    // A command that ignored --help may have left a daemon: stop it by the pid it wrote.
    const pid = daemonPid();
    if (pid && alive(pid)) try { process.kill(pid, "SIGTERM"); } catch {}
    fs.rmSync(short, { recursive: true, force: true });
  }
});

test("native commands answer -h and --help and act on nothing", () => {
  const box = sandbox();
  const com8Bin = path.join(repo, "bin/com8"), communicate = path.join(repo, "bin/communicate");
  // A wake record that `down` would tear down.
  const wake = path.join(box.env.COMM_STATE, "wakes/fakewake");
  fs.mkdirSync(wake, { recursive: true });
  fs.writeFileSync(path.join(wake, "meta"), "name=fakewake\n");
  for (const [entry, args] of [[com8Bin, ["native", "down", "--help"]], [communicate, ["down", "-h"]],
    [communicate, ["send", "some-peer", "--help"]], [communicate, ["route", "some-agent", "hello", "-h"]],
    [communicate, ["wake", "fakewake", "--every", "60", "--help"]], [communicate, ["codex", "queue", "some-device", "some-session", "--help"]],
    [communicate, ["claude", "bridge", "some-device", "--help"]], [communicate, ["ask", "some-agent", "--help"]]]) {
    const { stdout, stderr } = box.run(args, { entry });
    assert(stdout.includes("Nothing was run"), `${path.basename(entry)} ${args.join(" ")} did not answer with help\n${stdout}${stderr}`);
  }
  assert(fs.existsSync(path.join(wake, "meta")), "a help request tore down a wake");
  assert.deepEqual([...box.calls("codex"), ...box.calls("claude")], [], "a help request ran a client CLI");
  // bus parses its own help.
  assert.match(box.run(["bus", "--help"], { entry: communicate }).stdout, /usage:/i);
});

// ---- Review: the link is judged by where the system follows it, not by its text ----

test("a link whose text passes through a linked folder is refused, and no other file is written", () => {
  const box = sandbox();
  // The system follows sub first: sub/../real.json is open/a/real.json, a file anyone can write in a folder anyone can
  // write. Read as text, it is ~/.claude/real.json, a private file of the user's.
  const open = path.join(box.home, "open");
  fs.mkdirSync(path.join(open, "a/b"), { recursive: true });
  fs.chmodSync(open, 0o777); fs.chmodSync(path.join(open, "a"), 0o777);
  fs.writeFileSync(path.join(open, "a/real.json"), JSON.stringify({ kernel: true }), { mode: 0o666 });
  fs.chmodSync(path.join(open, "a/real.json"), 0o666);
  const claude = path.dirname(box.settings), lexical = path.join(claude, "real.json");
  fs.writeFileSync(lexical, canonicalJson(ORIGINAL), { mode: 0o600 });
  fs.symlinkSync(path.join(open, "a/b"), path.join(claude, "sub"));
  fs.symlinkSync("sub/../real.json", box.settings);
  const { stderr } = box.run(["setup", "--claude"], { ok: false });
  assert.match(stderr, /passes through another link/, stderr);
  assert.equal(fs.readFileSync(lexical, "utf8"), canonicalJson(ORIGINAL), "setup wrote a file the link does not lead to");
  assert.deepEqual(json(path.join(open, "a/real.json")), { kernel: true }, "setup wrote the file anyone can write");
});

test("a macOS access control entry that lets another account write the dotfiles folder is refused", { skip: process.platform !== "darwin" && "macOS ACLs only" }, () => {
  const box = sandbox();
  const { folder, target } = dotfiles(box);
  try {
    const acl = spawnSync("/bin/chmod", ["+a", "group:everyone allow add_file,add_subdirectory,delete_child", folder], { encoding: "utf8" });
    assert.equal(acl.status, 0, acl.stderr);
    const { stderr } = box.run(["setup", "--claude"], { ok: false });
    assert.match(stderr, /an access control entry on .*dotfiles.claude lets another account write it, or setup cannot read it \(\d+: group:everyone allow add_file/, stderr);
    assert.equal(fs.readFileSync(target, "utf8"), canonicalJson(ORIGINAL), "setup wrote through the folder others can write");
    // A deny entry, like the one macOS puts on every home folder, is fine.
    spawnSync("/bin/chmod", ["-N", folder]);
    spawnSync("/bin/chmod", ["+a", "group:everyone deny delete", folder]);
    box.run(["setup", "--claude"]);
    assert.equal(json(target).enabledPlugins["communicate@communicate"], true);
  } finally { spawnSync("/bin/chmod", ["-N", folder]); }  // so the case's folder can be removed
});

test("a link through a regular file or into a folder setup cannot read gets the refusal with its choices", () => {
  for (const [name, prepare, code] of [
    ["through a regular file", (box) => { fs.writeFileSync(path.join(box.home, "plain"), "x"); fs.symlinkSync(path.join(box.home, "plain/settings.json"), box.settings); }, "ENOTDIR"],
    ["into an unreadable folder", (box) => { const locked = path.join(box.home, "locked"); fs.mkdirSync(locked); fs.writeFileSync(path.join(locked, "settings.json"), "{}"); fs.chmodSync(locked, 0o000); fs.symlinkSync(path.join(locked, "settings.json"), box.settings); return locked; }, "EACCES"],
  ]) {
    const box = sandbox();
    const locked = prepare(box);
    try {
      const { stdout, stderr } = box.run(["setup", "--claude"], { ok: false });
      assert(stdout.includes("Setup plan:"), `${name}: no plan before the refusal\n${stdout}`);
      assert(stderr.includes(`through the symlink ${box.settings} -> `) && stderr.includes(`setup cannot follow it to the file (${code})`), `${name}\n${stderr}`);
      assert(stderr.includes("com8 setup --codex registers only Codex") && stderr.includes("com8 setup --no-clients"), `${name}: no choices\n${stderr}`);
    } finally { if (locked) fs.chmodSync(locked, 0o755); }
  }
});

test("update's help says it keeps the clients this installation registered", () => {
  const { stdout } = sandbox().run(["update", "--help"]);
  assert.match(stdout, /update keeps the clients this installation registered/, stdout);
});

// ---- A user-private group may write; any other group may not ----

test("group write is accepted only for this user's private group", async () => {
  const { isUserPrivateGroup } = await import(path.join(pkg, "src/client-config.mjs"));
  const files = { group: "root:x:0:\nstaff:x:20:alice,bob\nalice:x:1000:\n", passwd: "root:x:0:0::/root:/bin/sh\nalice:x:1000:1000::/home/alice:/bin/bash\n" };
  const alice = { ...files, user: "alice", uid: 1000, primary: 1000, platform: "linux", nsswitch: "passwd: files\ngroup: files\nhosts: files dns\n" };
  assert.equal(isUserPrivateGroup(1000, alice), true, "alice's private group");
  assert.equal(isUserPrivateGroup(20, { ...alice, primary: 20 }), false, "a group named for nobody, with other members");
  assert.equal(isUserPrivateGroup(1000, { ...alice, group: "alice:x:1000:bob\n" }), false, "a group named for alice with another member");
  assert.equal(isUserPrivateGroup(1000, { ...alice, passwd: files.passwd + "carol:x:1001:1000::/home/carol:/bin/sh\n" }), false,
    "a group another account has as its primary group");
  assert.equal(isUserPrivateGroup(1000, { ...alice, primary: 20 }), false, "a group that is not alice's primary group");
  assert.equal(isUserPrivateGroup(1000, { ...alice, group: "" }), false, "a group the local files do not show");
  // Only where the local files are the whole account database, and only on Linux.
  assert.equal(isUserPrivateGroup(1000, { ...alice, group: files.group + "devs:x:1000:bob\n" }), false, "a second group with the same gid");
  assert.equal(isUserPrivateGroup(1000, { ...alice, group: files.group + "+:::\n" }), false, "an NIS line in /etc/group");
  assert.equal(isUserPrivateGroup(1000, { ...alice, passwd: files.passwd + "+::::::\n" }), false, "an NIS line in /etc/passwd");
  for (const nsswitch of ["passwd: files systemd\ngroup: files systemd\n", "passwd: files sss\ngroup: files sss\n", "passwd: files\ngroup: files ldap\n",
    "passwd: compat\ngroup: compat\n", "hosts: files\n", ""])
    assert.equal(isUserPrivateGroup(1000, { ...alice, nsswitch }), false, `account data from more than the local files: ${JSON.stringify(nsswitch)}`);
  assert.equal(isUserPrivateGroup(1000, { ...alice, nsswitch: "# comment\npasswd:   files   # local\ngroup: files\n" }), true, "files alone, with comments");
  // glibc versions differ on which of two lines for a database they read: every one must say files alone.
  assert.equal(isUserPrivateGroup(1000, { ...alice, nsswitch: "passwd: files\ngroup: files sss\ngroup: files\n" }), false, "a second group line naming a directory");
  assert.equal(isUserPrivateGroup(1000, { ...alice, nsswitch: "passwd: files sss\npasswd: files\ngroup: files\n" }), false, "a second passwd line naming a directory");
  // initgroups gives a user's supplementary groups when it is set.
  assert.equal(isUserPrivateGroup(1000, { ...alice, nsswitch: alice.nsswitch + "initgroups: files sss\n" }), false, "initgroups from a directory");
  assert.equal(isUserPrivateGroup(1000, { ...alice, nsswitch: alice.nsswitch + "initgroups: files\n" }), true, "initgroups from the files alone");
  // glibc also reads a line with a space before its colon.
  assert.equal(isUserPrivateGroup(1000, { ...alice, nsswitch: alice.nsswitch + "group : files sss\n" }), false, "`group : files sss`");
  assert.equal(isUserPrivateGroup(1000, { ...alice, nsswitch: alice.nsswitch + "initgroups\t: files sss\n" }), false, "`initgroups : files sss`");
  assert.equal(isUserPrivateGroup(1000, { ...alice, nsswitch: "passwd : files\ngroup : files\n" }), true, "`group : files` alone");
  assert.equal(isUserPrivateGroup(1000, { ...alice, platform: "darwin" }), false, "macOS keeps its groups in Directory Services");
  // Here (a macOS staff group, or a Linux primary group with other members), group write is refused, with the fix.
  if (!isUserPrivateGroup(process.getgid())) {
    const box = sandbox();
    const { folder } = dotfiles(box);
    fs.chmodSync(folder, 0o775);
    assert.match(box.run(["setup", "--claude"], { ok: false }).stderr, /another account can write .*dotfiles.claude, so it could replace the file \(chmod g-w,o-w '/);
  }
});

// ---- Text that is exactly -h or --help is delivered, not taken for help ----

test("a message, seat input or card text that is exactly --help or -h is delivered as it is", async () => {
  const { TOOLS } = await import(path.join(pkg, "src/serve.mjs"));
  const argv = (name, args) => TOOLS.find((tool) => tool.name === name).argv(args);
  const box = sandbox();
  // Unix socket paths are short: this case's sockets sit directly under /tmp.
  const short = fs.mkdtempSync("/tmp/c8ux-");
  Object.assign(box.env, { COMM_STATE: path.join(short, "state"), COM8_SOCK_DIR: path.join(short, "socks") });
  const communicate = path.join(repo, "bin/communicate"), com8Bin = path.join(repo, "bin/com8");
  const listen = (server, file) => new Promise((resolve) => server.listen(file, resolve));
  // A stand-in for the daemon on the kernel's socket: it records each request and answers ok.
  const requests = [];
  fs.mkdirSync(path.join(short, "state/com8"), { recursive: true, mode: 0o700 });
  const daemon = net.createServer((socket) => {
    let data = "";
    socket.on("data", (chunk) => {
      data += chunk;
      if (!data.includes("\n")) return;
      requests.push(JSON.parse(data.split("\n")[0]));
      socket.end(JSON.stringify({ ok: true, routed: "inbox", resolved: true }) + "\n");
    });
  });
  await listen(daemon, path.join(short, "state/com8/com8.sock"));
  // A stand-in Claude session for native route and card: its sidecar names its socket, which records each frame.
  const frames = [], sessionSock = path.join(short, "listener.sock");
  const session = net.createServer((socket) => { let data = ""; socket.on("data", (chunk) => { data += chunk; }); socket.on("end", () => frames.push(data)); });
  await listen(session, sessionSock);
  fs.writeFileSync(path.join(box.env.COM8_SESSIONS_DIR, "1.json"), JSON.stringify({ pid: process.pid, sessionId: "s-fixture",
    name: "listener", messagingSocketPath: sessionSock, startedAt: Date.now() }));
  const run = (entry, args) => new Promise((resolve) => {
    const child = spawn(entry, args, { env: box.env, stdio: ["ignore", "pipe", "pipe"] });
    let out = "";
    child.stdout.on("data", (chunk) => { out += chunk; });
    child.stderr.on("data", (chunk) => { out += chunk; });
    child.on("close", (status) => resolve({ status, out }));
  });
  try {
    for (const text of ["--help", "-h"]) {
      // The MCP tools' own command lines.
      for (const [name, args] of [["com8_seat_send", { seat: "%1", input: text }], ["com8_send", { target: "reader", message: text, from: "writer" }],
        ["com8_reply", { token: "corr-fixture", message: text, from: "writer" }]]) {
        const before = requests.length, result = await run(communicate, argv(name, args));
        assert(!result.out.includes("Nothing was run"), `${name} took ${text} for help\n${result.out}`);
        assert.equal(requests[before]?.text, text, `${name} did not hand the kernel ${text} as it is\n${result.out}`);
      }
      const routed = await run(communicate, argv("route", { name: "listener", message: text }));
      assert(!routed.out.includes("Nothing was run"), `route took ${text} for help\n${routed.out}`);
      assert.equal(routed.status, 0, `route failed\n${routed.out}`);
      for (let i = 0; i < 100 && !frames.length; i++) await new Promise((resolve) => setTimeout(resolve, 20));
      const frame = JSON.parse(frames.shift() || "{}");
      assert.match(frame.message?.content ?? "", new RegExp(`>\\n${text}\\n</cross-session-message>$`), `route did not deliver ${text} as it is: ${JSON.stringify(frame)}`);
      // A person's own `--` works the same, through either entry.
      for (const [entry, args] of [[com8Bin, ["seat", "send", "%1", "--", text]], [communicate, ["com8", "seat", "send", "%1", "--", text]]]) {
        const before = requests.length, result = await run(entry, args);
        assert.equal(requests[before]?.text, text, `${path.basename(entry)} ${args.join(" ")} did not type ${text} as it is\n${result.out}`);
      }
      // Card text given as an option's value is that value, never a help request.
      await run(communicate, argv("card_set", { name: "listener", what: text }));
      assert.equal(json(path.join(short, "state/cards/s-fixture.json")).what, text, `card set did not keep ${text} as its text`);
    }
    // Help asked for in the normal way still answers and sends nothing.
    const before = requests.length;
    for (const [entry, args] of [[communicate, ["com8", "seat", "send", "--help"]], [com8Bin, ["seat", "send", "%1", "-h"]], [communicate, ["route", "listener", "--help"]]])
      assert((await run(entry, args)).out.includes("Nothing was run"), `${args.join(" ")} did not answer with help`);
    assert.equal(requests.length, before, "a help request reached the kernel");
  } finally {
    daemon.close(); session.close();
    fs.rmSync(short, { recursive: true, force: true });
  }
});

test("on Linux, a private group's write is excused only when the path has no ACL", async () => {
  const { groupWriteExcused } = await import(path.join(pkg, "src/client-config.mjs"));
  const linux = { platform: "linux", nsswitch: "passwd: files\ngroup: files\n", group: "alice:x:1000:\n",
    passwd: "alice:x:1000:1000::/home/alice:/bin/bash\n", user: "alice", uid: 1000, primary: 1000 };
  const folder = { gid: 1000, mode: 0o40775 };
  // A POSIX ACL shows as the group bits: `setfacl -m u:bob:rwx` gives drwxrwxr-x+ for a folder of group alice.
  assert.equal(groupWriteExcused("/home/alice/dotfiles", folder, { ...linux, acl: () => true }), false, "a folder with an ACL was excused");
  assert.equal(groupWriteExcused("/home/alice/dotfiles", folder, { ...linux, acl: () => null }), false, "a folder whose ACL cannot be read was excused");
  assert.equal(groupWriteExcused("/home/alice/dotfiles", folder, { ...linux, acl: () => false }), true, "a plain private-group folder was refused");
  assert.equal(groupWriteExcused("/home/alice/dotfiles", { gid: 1000, mode: 0o40755 }, { ...linux, acl: () => true }), true, "no group write needs no excuse");
});

test("an access control entry with spaces in its name, or one setup cannot read, counts against the path", async () => {
  const { aclEntryUnsafe } = await import(path.join(pkg, "src/client-config.mjs"));
  const me = "user:alice";
  for (const entry of ["0: group:EXAMPLE\\Domain Users allow add_file,delete_child", "0: group:Domain Users inherited allow write",
    "0: user:Jane Doe allow write", "1: group:everyone allow add_file,file_inherit,directory_inherit", "0: user:bob allow writesecurity",
    "0: something setup cannot read", "0: group:staff allow"])
    assert.equal(aclEntryUnsafe(entry, me), true, `not refused: ${entry}`);
  for (const entry of ["0: group:everyone deny delete", "0: group:Domain Users deny add_file", "0: user:alice allow write,delete_child",
    "0: group:staff allow list,search,readattr", "2: group:Domain Users inherited allow read"])
    assert.equal(aclEntryUnsafe(entry, me), false, `refused: ${entry}`);
});

test("the chmod advice is given only for this user's own folders and files", async () => {
  const { writeAdvice } = await import(path.join(pkg, "src/client-config.mjs"));
  const own = fs.mkdtempSync(path.join(temp, "own-"));
  assert.equal(writeAdvice(own), ` (chmod g-w,o-w '${own}' fixes that)`);
  assert.equal(writeAdvice("/tmp"), " (it belongs to root: keep the file in a folder only you can write)");
});

test("the Linux ACL probe reads the ACL attributes, and cannot-tell means no excuse", async () => {
  const { posixAcl } = await import(path.join(pkg, "src/client-config.mjs"));
  // A stand-in for the commands the probe runs: python3 reading the path's attribute names, then getfacl.
  const runner = (python, getfacl = null) => (command, args) => command.endsWith("getfacl")
    ? (getfacl === null ? { error: Object.assign(new Error("absent"), { code: "ENOENT" }) } : { status: 0, stdout: getfacl })
    : python;
  assert.equal(posixAcl("/x", { run: runner({ status: 0, stdout: "1\n" }) }), true, "an ACL attribute");
  assert.equal(posixAcl("/x", { run: runner({ status: 0, stdout: "0\n" }) }), false, "no ACL attribute, no getfacl");
  assert.equal(posixAcl("/x", { run: runner({ status: 0, stdout: "0\n" }, "user:bob:rwx\n") }), true, "getfacl still shows one");
  assert.equal(posixAcl("/x", { run: runner({ status: 0, stdout: "0\n" }, "") }), false, "getfacl shows none either");
  assert.equal(posixAcl("/x", { run: runner({ status: 2, stdout: "" }) }), null, "the attributes cannot be listed");
  assert.equal(posixAcl("/x", { run: runner({ error: Object.assign(new Error("absent"), { code: "ENOENT" }) }) }), null, "no python3");
  // The real probe runs here too. On Linux a plain file of this test has no ACL attribute; elsewhere Python has no
  // os.listxattr, so it cannot tell (the excuse is Linux-only in any case).
  const plain = path.join(temp, "acl-probe-file");
  fs.writeFileSync(plain, "x");
  assert.equal(posixAcl(plain), process.platform === "linux" ? false : null);
});

test("a group-writable settings file is excused only when its folder has no ACL its new copy would inherit", async () => {
  const { targetGroupWriteSafe } = await import(path.join(pkg, "src/client-config.mjs"));
  const linux = { platform: "linux", nsswitch: "passwd: files\ngroup: files\n", group: "alice:x:1000:\n",
    passwd: "alice:x:1000:1000::/home/alice:/bin/bash\n", user: "alice", uid: 1000, primary: 1000 };
  const file = "/home/alice/dotfiles/settings.json", folder = "/home/alice/dotfiles";
  const groupWritable = { gid: 1000, mode: 0o100664 };
  // A 0755 folder with only a default ACL (user:bob:rwx) shows nothing in its mode, but the temporary file setup makes
  // there inherits it, and setup then gives it the file's group-writable mode: bob could write the new settings.
  assert.equal(targetGroupWriteSafe(file, groupWritable, { ...linux, acl: (where) => where === folder }), false, "a folder with an ACL");
  assert.equal(targetGroupWriteSafe(file, groupWritable, { ...linux, acl: (where) => (where === folder ? null : false) }), false, "a folder whose ACL cannot be read");
  assert.equal(targetGroupWriteSafe(file, groupWritable, { ...linux, acl: () => false }), true, "no ACL on the file or its folder");
  assert.equal(targetGroupWriteSafe(file, { gid: 1000, mode: 0o100644 }, { ...linux, acl: () => true }), true, "a file without group write needs no excuse");
});

// ---- A wake never starts a loop on an interval or count that is not a positive whole number ----

// A stand-in Claude session named `listener` whose socket counts the frames it gets, in a home with short paths.
async function wakeFixture() {
  const box = sandbox();
  const short = fs.mkdtempSync("/tmp/c8ux-");
  Object.assign(box.env, { COMM_STATE: path.join(short, "state"), COM8_SOCK_DIR: path.join(short, "socks") });
  const frames = [], sessionSock = path.join(short, "listener.sock");
  const session = net.createServer((socket) => { let data = ""; socket.on("data", (chunk) => { data += chunk; }); socket.on("end", () => frames.push(data)); });
  await new Promise((resolve) => session.listen(sessionSock, resolve));
  fs.writeFileSync(path.join(box.env.COM8_SESSIONS_DIR, "1.json"), JSON.stringify({ pid: process.pid, sessionId: "s-wake",
    name: "listener", messagingSocketPath: sessionSock, startedAt: Date.now() }));
  const communicate = path.join(repo, "bin/communicate");
  const run = (args) => new Promise((resolve) => {
    const child = spawn(communicate, args, { env: box.env, stdio: ["ignore", "pipe", "pipe"] });
    let out = "";
    child.stdout.on("data", (chunk) => { out += chunk; });
    child.stderr.on("data", (chunk) => { out += chunk; });
    child.on("close", (status) => resolve({ status, out }));
  });
  const wakeDir = path.join(short, "state/wakes/listener");
  const loopPid = () => { try { return Number(fs.readFileSync(path.join(wakeDir, "loop.pid"), "utf8").trim()); } catch { return null; } };
  const alive = (pid) => { if (!pid) return false; try { process.kill(pid, 0); return true; } catch { return false; } };
  const close = async () => {
    // A loop that should not have started is stopped by the pid it wrote, and its folder removed.
    await run(["wake", "stop", "all"]);
    const pid = loopPid();
    if (alive(pid)) try { process.kill(pid, "SIGKILL"); } catch {}
    session.close();
    fs.rmSync(short, { recursive: true, force: true });
  };
  return { box, frames, run, wakeDir, loopPid, alive, close, sleep: (ms) => new Promise((resolve) => setTimeout(resolve, ms)) };
}

test("wake refuses an interval or count that is not a positive whole number, and starts nothing", async () => {
  const f = await wakeFixture();
  try {
    for (const args of [["--every", "--help"], ["--every", "-h"], ["--times", "--help", "--every", "1"], ["--every", "abc"], ["--every", "0"],
      ["--every", "1", "--times", "0"], ["--every", "1.5"], ["--every", "1", "--times", "x"], ["--every", ""], ["--every"]]) {
      const { status, out } = await f.run(["wake", "listener", ...args]);
      const helped = out.includes("Nothing was run");
      assert(helped || (status !== 0 && /needs a positive whole number/.test(out)), `wake listener ${args.join(" ")} neither answered help nor refused\n${out}`);
      assert(!f.alive(f.loopPid()), `wake listener ${args.join(" ")} started a loop`);
    }
    await f.sleep(1500);
    assert.equal(f.frames.length, 0, `a refused wake reached the agent ${f.frames.length} times`);
    // A valid wake does fire, so the counting session can tell.
    assert.equal((await f.run(["wake", "listener", "--every", "1", "--times", "2"])).status, 0);
    for (let i = 0; i < 80 && f.frames.length < 2; i++) await f.sleep(100);
    assert.equal(f.frames.length, 2, "the valid wake did not fire twice");
  } finally { await f.close(); }
});

test("a wake whose deliveries fail retries, says so, then gives up and removes its pid file", async () => {
  const f = await wakeFixture();
  try {
    // A session whose socket is gone: each delivery fails.
    fs.writeFileSync(path.join(f.box.env.COM8_SESSIONS_DIR, "2.json"), JSON.stringify({ pid: process.pid, sessionId: "s-stale",
      name: "stale", messagingSocketPath: path.join(f.box.env.COMM_STATE, "gone.sock"), startedAt: Date.now() }));
    assert.equal((await f.run(["wake", "stale", "--every", "1"])).status, 0);
    const dir = path.join(f.box.env.COMM_STATE, "wakes/stale"), log = () => { try { return fs.readFileSync(path.join(dir, "wake.log"), "utf8"); } catch { return ""; } };
    const pid = Number(fs.readFileSync(path.join(dir, "loop.pid"), "utf8").trim());
    for (let i = 0; i < 60 && !log().includes("(2/10)"); i++) await f.sleep(100);
    assert(log().includes("target unreachable (1/10)") && log().includes("(2/10)"), `the loop did not retry after a failed delivery\n${log()}`);
    assert(f.alive(pid), "the loop ended at its first failed delivery");
    for (let i = 0; i < 200 && !log().includes("target gone, exiting"); i++) await f.sleep(100);
    assert(log().includes("target unreachable (10/10)") && log().includes("target gone, exiting"), `the loop did not give up after 10 failures\n${log()}`);
    for (let i = 0; i < 30 && f.alive(pid); i++) await f.sleep(100);
    assert(!f.alive(pid) && !fs.existsSync(path.join(dir, "loop.pid")), "the loop that gave up left its pid file");
  } finally { await f.close(); }
});
