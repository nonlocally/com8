#!/usr/bin/env node
// Which launchd domain the macOS service lives in. A Mac whose console is not
// logged in by this user (a shared machine whose console belongs to another
// account, or any Mac reached only over ssh) has no gui/<uid> domain, while
// user/<uid> still exists. The actual lifecycle functions run against a fake
// launchctl that keeps both domains, the session rule of each, and a fake
// daemon socket. No host launchctl, service or daemon is used, and the darwin
// branch is selected explicitly so the test also runs on Linux.
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import net from "node:net";
import { once } from "node:events";
import { spawnSync } from "node:child_process";
import * as lifecycle from "../src/lifecycle.mjs";

const { serviceDefinition, installService, uninstallService } = lifecycle;
const realPlatform = process.platform;
const uid = process.getuid();

// launchctl as these tests need it. Each domain is either present or missing
// (missing answers the error the real gui domain gives with no console login).
// A plist without LimitLoadToSessionType is an Aqua agent: launchd loads it
// into gui (Aqua) and refuses it in user (Background) with error 134, and the
// reverse for a Background-only plist (launchctl(1), legacy load -S; TN2083).
const FAKE_LAUNCHCTL = `#!/usr/bin/env node
const fs=require('node:fs');
const a=process.argv.slice(2),file=process.env.LAUNCHD_REGISTRY,reg=JSON.parse(fs.readFileSync(file));
fs.appendFileSync(process.env.LAUNCHD_CALLS,JSON.stringify(a)+'\\n');
const uid=String(process.getuid()),SESSION={gui:'Aqua',user:'Background'};
const fail=(code,msg)=>{process.stderr.write(msg+'\\n');process.exit(code);};
const save=()=>fs.writeFileSync(file,JSON.stringify(reg));
const target=(t,verb)=>{
 const [domain,id,...rest]=String(t||'').split('/');
 if(!(domain in SESSION)||id!==uid)fail(112,'Bad request.\\nCould not find domain for '+t);
 if(!reg.domains[domain])fail(125,verb+': 125: Domain does not support specified action');
 return {domain,label:rest.join('/')};
};
const sessions=(text)=>{
 const m=text.match(/<key>LimitLoadToSessionType<\\/key>\\s*(?:<string>([^<]*)<\\/string>|<array>([\\s\\S]*?)<\\/array>)/);
 if(!m)return ['Aqua'];
 return m[1]!==undefined?[m[1]]:[...m[2].matchAll(/<string>([^<]*)<\\/string>/g)].map((x)=>x[1]);
};
if(a[0]==='print'){
 const t=target(a[1],'Could not print domain');
 if(!t.label){console.log(a[1]+' = {\\n\\tsession = '+SESSION[t.domain]+'\\n}');process.exit(0);}
 const job=reg.jobs[t.domain+'/'+t.label];
 if(!job)fail(113,'Bad request.\\nCould not find service "'+t.label+'" in domain for '+(t.domain==='gui'?'user gui':'uid')+': '+uid);
 console.log(a[1]+' = {\\n\\tactive count = 1\\n\\tpath = '+job.path+'\\n\\tstate = running\\n}');process.exit(0);
}
if(a[0]==='bootstrap'){
 const t=target(a[1],'Bootstrap failed');
 const text=fs.readFileSync(a[2],'utf8');
 const label=(text.match(/<key>Label<\\/key><string>([^<]*)<\\/string>/)||[])[1];
 if(!sessions(text).includes(SESSION[t.domain]))fail(134,'Bootstrap failed: 134: Service cannot load in requested session');
 if(reg.jobs[t.domain+'/'+label])fail(5,'Bootstrap failed: 5: Input/output error');
 const program=[...((text.match(/<key>ProgramArguments<\\/key><array>([\\s\\S]*?)<\\/array>/)||[])[1]||'').matchAll(/<string>([^<]*)<\\/string>/g)].map((x)=>x[1]);
 const source=fs.realpathSync(program[1]);
 if((reg.broken||[]).includes(source))fail(5,'Bootstrap failed: 5: Input/output error');
 reg.jobs[t.domain+'/'+label]={path:a[2],source};save();process.exit(0);
}
if(a[0]==='bootout'){
 const t=target(a[1],'Boot-out failed');
 if(!reg.jobs[t.domain+'/'+t.label])fail(113,'Boot-out failed: 113: Could not find specified service');
 delete reg.jobs[t.domain+'/'+t.label];save();process.exit(0);
}
fail(64,'fake launchctl: unsupported '+a.join(' '));
`;

async function withFixture(domains, body) {
  const priorEnv = { ...process.env };
  // A short root: the daemon socket path must fit macOS's sun_path limit.
  const temp = fs.mkdtempSync("/tmp/com8-ld-");
  const home = path.join(temp, "home"), data = path.join(home, "data"), state = path.join(home, "state"), bin = path.join(home, "bin");
  const registry = path.join(temp, "launchd.json"), calls = path.join(temp, "calls.jsonl");
  let server;
  Object.defineProperty(process, "platform", { value: "darwin" });
  try {
    for (const key of ["COMMUNICATE_DATA", "COMM_STATE", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "COM8_SOCK"]) delete process.env[key];
    fs.mkdirSync(bin, { recursive: true });
    fs.mkdirSync(path.join(state, "com8"), { recursive: true });
    fs.writeFileSync(path.join(bin, "launchctl"), FAKE_LAUNCHCTL, { mode: 0o755 });
    // Nothing here is a client; a stand-in keeps the machine's codex from running.
    fs.writeFileSync(path.join(bin, "codex"), "#!/bin/sh\necho 'codex is no client in this test' >&2\nexit 1\n", { mode: 0o755 });
    Object.assign(process.env, { HOME: home, COMMUNICATE_DATA: data, COMM_STATE: state, COM8_SELF: "fixture",
      PATH: bin + path.delimiter + priorEnv.PATH, LAUNCHD_REGISTRY: registry, LAUNCHD_CALLS: calls });
    fs.writeFileSync(registry, JSON.stringify({ domains, jobs: {}, broken: [] }));
    fs.writeFileSync(calls, "");
    const release = (name) => {
      const p = path.join(data, name);
      fs.mkdirSync(path.join(p, "vendor/lib"), { recursive: true });
      fs.writeFileSync(path.join(p, "vendor/lib/com8.py"), "# fixture source " + name);
      return p;
    };
    const one = release("one"), two = release("two");
    const current = path.join(data, "current");
    const point = (target) => { fs.rmSync(current, { force: true }); fs.symlinkSync(target, current); };
    point(one);
    const read = () => JSON.parse(fs.readFileSync(registry));
    const write = (value) => fs.writeFileSync(registry, JSON.stringify(value));
    const label = serviceDefinition("darwin", "/usr/bin/python3", "fixture").label;
    // The daemon answers from whichever release its loaded job started.
    server = net.createServer((socket) => {
      let input = "";
      socket.on("data", (chunk) => { input += chunk; });
      socket.on("end", () => {
        const job = Object.entries(read().jobs).find(([key]) => key.endsWith("/" + label))?.[1];
        if (!job) { socket.end(); return; }
        const request = JSON.parse(input);
        socket.end(JSON.stringify(request.op === "stop" ? { ok: true } : { ok: true, self: { device: "fixture", source_file: job.source } }) + "\n");
      });
    });
    server.listen(path.join(state, "com8/com8.sock")); await once(server, "listening");
    const callLog = () => fs.readFileSync(calls, "utf8").trim().split("\n").filter(Boolean).map((line) => JSON.parse(line));
    const mutations = () => callLog().filter((a) => a[0] === "bootstrap" || a[0] === "bootout");
    const quiet = async (fn) => {
      const log = console.log; console.log = () => {};
      try { return await fn(); } finally { console.log = log; }
    };
    await body({ temp, home, data, state, one, two, point, read, write, label, callLog, mutations, quiet,
      launchctl: (...args) => spawnSync(path.join(bin, "launchctl"), args, { encoding: "utf8", env: process.env }) });
  } finally {
    if (server) await new Promise((resolve) => server.close(resolve));
    Object.defineProperty(process, "platform", { value: realPlatform });
    for (const key of Object.keys(process.env)) if (!(key in priorEnv)) delete process.env[key];
    Object.assign(process.env, priorEnv);
    fs.rmSync(temp, { recursive: true, force: true });
  }
}

test("gui available: installs into gui/<uid> as 0.7.0 did and records that domain", async () => {
  await withFixture({ gui: true, user: true }, async (f) => {
    const record = await f.quiet(() => installService());
    assert.equal(record.domain, "gui", "the saved state does not say which domain holds the service");
    assert.deepEqual(f.mutations(), [["bootstrap", `gui/${uid}`, record.path]]);
    assert.deepEqual(Object.keys(f.read().jobs), [`gui/${f.label}`]);
    // A gui installation keeps 0.7.0's bytes, so an update does not rewrite it.
    const legacy = serviceDefinition("darwin", record.python, "fixture", { environment: record.environment });
    assert.equal(fs.readFileSync(record.path, "utf8"), legacy.content);
    assert(!legacy.content.includes("LimitLoadToSessionType"));
    assert.equal(await f.quiet(() => installService(false, () => {}, record)), record, "unchanged setup restarted the service");
    assert.equal(f.mutations().length, 1);
    assert.match(lifecycle.serviceDomainReport(record), new RegExp(`^gui/${uid}, loaded: .*console`));
    await f.quiet(() => uninstallService(record));
    assert.deepEqual(f.mutations().at(-1), ["bootout", `gui/${uid}/${f.label}`]);
    assert.deepEqual(f.read().jobs, {});
    assert(!fs.existsSync(record.path));
  });
});

test("gui unavailable, user available: install, status, repeat, a later console login, and bootout use user/<uid>", async () => {
  await withFixture({ gui: false, user: true }, async (f) => {
    const record = await f.quiet(() => installService());
    assert.equal(record.domain, "user");
    assert.deepEqual(f.mutations(), [["bootstrap", `user/${uid}`, record.path]]);
    assert.deepEqual(Object.keys(f.read().jobs), [`user/${f.label}`]);
    const plist = fs.readFileSync(record.path, "utf8");
    assert.match(plist, /<key>LimitLoadToSessionType<\/key><string>Background<\/string>/);
    assert.equal(f.read().jobs[`user/${f.label}`].source, fs.realpathSync(path.join(f.one, "vendor/lib/com8.py")));

    // Status says where it is and what is not known about a restart.
    const report = lifecycle.serviceDomainReport(record);
    assert.match(report, new RegExp(`^user/${uid}, loaded: `));
    assert.match(report, /ssh/);
    assert.match(report, /restart/);

    // Repeating setup in the same conditions changes nothing.
    assert.equal(await f.quiet(() => installService(false, () => {}, record)), record);
    assert.equal(f.mutations().length, 1);

    // The owner later logs in at the console. A GUI login loads the plists in
    // ~/Library/LaunchAgents into gui/<uid>; this one must refuse, or a second
    // daemon would run on the same state.
    const jobs = f.read(); jobs.domains.gui = true; f.write(jobs);
    const login = f.launchctl("bootstrap", `gui/${uid}`, record.path);
    assert.equal(login.status, 134, "a console login would load a second copy: " + login.stderr);
    assert.deepEqual(Object.keys(f.read().jobs), [`user/${f.label}`]);
    // Setup run from that console session keeps the service where it is.
    assert.equal(await f.quiet(() => installService(false, () => {}, record)), record, "setup moved a running user-domain service");

    // A restart clears both domains; nothing reloads the job here. Status says
    // so and names the command that loads it again.
    const cleared = f.read(); cleared.jobs = {}; cleared.domains.gui = false; f.write(cleared);
    assert.match(lifecycle.serviceDomainReport(record), new RegExp(`^user/${uid}, not loaded: .*com8 setup --service`));
    const reloaded = await f.quiet(() => installService(false, () => {}, record));
    assert.equal(reloaded.domain, "user");
    assert.deepEqual(f.mutations().at(-1), ["bootstrap", `user/${uid}`, record.path]);

    await f.quiet(() => uninstallService(reloaded));
    assert.deepEqual(f.mutations().at(-1), ["bootout", `user/${uid}/${f.label}`]);
    assert.deepEqual(f.read().jobs, {});
    assert(!fs.existsSync(record.path));
    // The only gui/ call is the simulated console login above.
    assert.deepEqual(f.mutations().filter((a) => a[1].startsWith("gui/")), [["bootstrap", `gui/${uid}`, record.path]],
      "setup or uninstall touched gui/<uid>");
  });
});

test("gui unavailable: a failed activation boots the new job out of user/<uid> and restores the previous release there", async () => {
  await withFixture({ gui: false, user: true }, async (f) => {
    const first = await f.quiet(() => installService());
    assert.equal(first.domain, "user");
    f.point(f.two);
    const jobs = f.read(); jobs.broken = [fs.realpathSync(path.join(f.two, "vendor/lib/com8.py"))]; f.write(jobs);
    await assert.rejects(f.quiet(() => installService(false, () => f.point(f.one), first)), /launchctl bootstrap user\/\d+ .*Input\/output error/);
    assert.equal(fs.realpathSync(path.join(f.data, "current")), fs.realpathSync(f.one), "previous payload was not restored");
    assert.equal(fs.readFileSync(first.path, "utf8"), first.content, "previous plist was not restored");
    assert.deepEqual(Object.keys(f.read().jobs), [`user/${f.label}`], "previous job was not reloaded into user/<uid>");
    assert.equal(f.read().jobs[`user/${f.label}`].source, fs.realpathSync(path.join(f.one, "vendor/lib/com8.py")));
    assert(!f.mutations().some((a) => a[1].startsWith("gui/")));
  });
});

test("0.7.0 saved state (no domain recorded): kept in gui while it exists, moved to user/<uid> when it is gone", async () => {
  await withFixture({ gui: true, user: true }, async (f) => {
    const installed = await f.quiet(() => installService());
    const legacy = JSON.parse(JSON.stringify(installed));
    delete legacy.domain; delete legacy.previousDomain;
    assert.equal(await f.quiet(() => installService(false, () => {}, legacy)), legacy, "an unchanged 0.7.0 gui service was replaced");
    // The console session ends: the gui domain and its job are gone.
    const jobs = f.read(); jobs.domains.gui = false; jobs.jobs = {}; f.write(jobs);
    const moved = await f.quiet(() => installService(false, () => {}, legacy));
    assert.equal(moved.domain, "user");
    assert.deepEqual(Object.keys(f.read().jobs), [`user/${f.label}`]);
    await f.quiet(() => uninstallService(moved));
    assert.deepEqual(f.read().jobs, {});
  });
});

test("neither domain available: setup and uninstall stop with an actionable error and change nothing", async () => {
  await withFixture({ gui: true, user: true }, async (f) => {
    const record = await f.quiet(() => installService());
    const jobs = f.read(); jobs.domains = { gui: false, user: false }; jobs.jobs = {}; f.write(jobs);
    const before = f.mutations().length;
    const expected = new RegExp(`neither gui/${uid} nor user/${uid}.*console or ssh login.*com8 start`);
    await assert.rejects(f.quiet(() => uninstallService(record)), expected);
    assert(fs.existsSync(record.path), "uninstall removed the plist without verifying the job");
    fs.rmSync(record.path);
    await assert.rejects(f.quiet(() => installService()), expected);
    assert(!fs.existsSync(record.path), "setup wrote a plist it cannot load");
    assert.equal(f.mutations().length, before, "launchctl was asked to change something");
  });
});

test("ownership: the label loaded in user/<uid> from another file is never replaced, even when gui is available", async () => {
  await withFixture({ gui: true, user: true }, async (f) => {
    const jobs = f.read(); jobs.jobs[`user/${f.label}`] = { path: path.join(f.temp, "someone-else.plist"), source: "/elsewhere/daemon.py" }; f.write(jobs);
    await assert.rejects(f.quiet(() => installService()), /another\/unknown unit/);
    assert.deepEqual(f.mutations(), [], "a foreign job was booted out or shadowed");
    assert.deepEqual(Object.keys(f.read().jobs), [`user/${f.label}`]);
  });
});

test("service PATH: built from where setup resolved the daemon's programs; another account's directory is left out", () => {
  const priorHome = process.env.HOME;
  try {
    process.env.HOME = "/Users/you";
    const found = { node: "/Users/you/.local/share/mise/installs/node/26/bin/node", tmux: "/opt/homebrew/bin/tmux", bash: "/bin/bash",
      claude: "/Users/you/.local/bin/claude", codex: "/Users/you/.local/share/mise/shims/codex" };
    const resolve = (tool) => found[tool] ?? null;
    const py = "/Users/you/homebrew/bin/python3";
    // Python first, then each resolved directory once, the shared prefixes, the system directories.
    const own = lifecycle.servicePathEntries(py, { platform: "darwin", resolve, check: () => null });
    assert.deepEqual(own.entries, ["/Users/you/homebrew/bin", "/Users/you/.local/share/mise/installs/node/26/bin", "/opt/homebrew/bin",
      "/Users/you/.local/bin", "/Users/you/.local/share/mise/shims", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]);
    assert.deepEqual(own.dropped, []);
    assert.deepEqual(lifecycle.servicePathEntries(py, { platform: "darwin", resolve, check: () => null }), own, "the same tools gave different bytes");
    // A shared Mac: the console owner's Homebrew (uid 502) holds tmux. It is left out and reported.
    const foreign = (dir) => dir.startsWith("/opt/homebrew") ? { path: "/opt/homebrew", uid: 502, why: "belongs to another account (uid 502)" } : null;
    const shared = lifecycle.servicePathEntries(py, { platform: "darwin", resolve, check: foreign });
    assert(!shared.entries.includes("/opt/homebrew/bin"));
    assert.deepEqual(shared.dropped, [{ dir: "/opt/homebrew/bin", problem: foreign("/opt/homebrew/bin"), tools: ["tmux"] }]);
    // The Python setup selected is the person's own choice, even from that prefix.
    const chosen = lifecycle.servicePathEntries("/opt/homebrew/bin/python3", { platform: "darwin", resolve, check: foreign });
    assert.equal(chosen.entries[0], "/opt/homebrew/bin");
    // Linux: no macOS prefix, ~/.local/bin only where a tool resolved, mise wrappers where claude and codex resolved.
    const wrappers = "/home/you/.local/share/mise/command-wrappers/bin";
    const linux = lifecycle.servicePathEntries("/usr/bin/python3", { platform: "linux", check: () => null,
      resolve: (tool) => ({ node: "/usr/bin/node", tmux: "/usr/bin/tmux", bash: "/usr/bin/bash", claude: wrappers + "/claude", codex: wrappers + "/codex" })[tool] });
    assert.deepEqual(linux.entries, ["/usr/bin", wrappers, "/usr/local/bin", "/bin", "/usr/sbin", "/sbin"]);
    // A relative PATH entry is never written into a service.
    assert.deepEqual(lifecycle.servicePathEntries("/usr/bin/python3", { platform: "linux", check: () => null, resolve: () => "bin/claude" }).entries,
      ["/usr/bin", "/usr/local/bin", "/bin", "/usr/sbin", "/sbin"]);
    for (const platform of ["darwin", "linux"])
      assert.equal(serviceDefinition(platform, py, "fixture").environment.PATH, lifecycle.servicePathEntries(py, { platform }).entries.join(path.delimiter),
        `${platform} service PATH is not the resolved one`);
  } finally { process.env.HOME = priorHome; }
});

test("setup with no launchd domain stops before it changes anything and suggests com8 start", async () => {
  await withFixture({ gui: false, user: false }, async (f) => {
    const before = fs.readlinkSync(path.join(f.data, "current"));
    assert.throws(() => lifecycle.launchdPreflight(null), new RegExp(`neither gui/${uid} nor user/${uid}.*com8 start`));
    assert.deepEqual(f.mutations(), []);
    assert.equal(fs.readlinkSync(path.join(f.data, "current")), before);
    // With user/<uid> present the preflight names it and says why.
    const jobs = f.read(); jobs.domains.user = true; f.write(jobs);
    const placement = lifecycle.launchdPreflight(null);
    assert.equal(placement.domain, "user");
    assert.match(placement.note, new RegExp(`no console login.*gui/${uid}.*user/${uid}`));
    jobs.domains.gui = true; f.write(jobs);
    assert.deepEqual({ ...lifecycle.launchdPreflight(null), note: undefined }, { domain: "gui", note: undefined });
    assert.deepEqual(f.mutations(), []);
  });
});

test("com8 setup --service with no launchd domain: a plain error naming com8 start, and nothing staged", {
  skip: realPlatform !== "darwin" && "the CLI takes the systemd branch on this platform",
}, async () => {
  const cli = new URL("../src/com8.mjs", import.meta.url).pathname;
  await withFixture({ gui: false, user: false }, async (f) => {
    // A fresh account: no release staged yet.
    fs.rmSync(path.join(f.data, "current")); fs.rmSync(path.join(f.data, "one"), { recursive: true }); fs.rmSync(path.join(f.data, "two"), { recursive: true });
    const env = { ...process.env, CLAUDE_CONFIG_DIR: path.join(f.home, ".claude"), CODEX_HOME: path.join(f.home, ".codex"), XDG_CONFIG_HOME: path.join(f.home, ".config") };
    for (const key of ["CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "COM8_SOCK", "COM8_SOCK_DIR", "COM8_SESSIONS_DIR"]) delete env[key];
    const r = spawnSync(process.execPath, [cli, "setup", "--no-clients", "--service"], { env, encoding: "utf8", timeout: 60000 });
    assert.notEqual(r.status, 0);
    assert.match(r.stderr, new RegExp(`neither gui/${uid} nor user/${uid}.*com8 start`));
    assert.doesNotMatch(r.stderr, /Activation failed|previous payload restored/, "nothing was activated, so nothing was restored");
    assert.deepEqual(fs.readdirSync(f.data).filter((name) => name !== "install.lock"), [], "setup staged a release it could not serve");
    assert.deepEqual(f.mutations(), []);
  });
});
