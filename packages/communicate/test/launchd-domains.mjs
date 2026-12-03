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
// A plist without LimitLoadToSessionType is an Aqua agent (TN2083): launchd
// loads it into gui (Aqua) and refuses it in user (Background), and the reverse
// for a Background-only plist. Real launchd answers that refusal with
// "5: Input/output error" (seen on test Macs), and so does this fake.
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
 if(!sessions(text).includes(SESSION[t.domain]))fail(5,'Bootstrap failed: 5: Input/output error');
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
    // Its own node by absolute path, so tests that narrow PATH still reach it.
    fs.writeFileSync(path.join(bin, "launchctl"), FAKE_LAUNCHCTL.replace("#!/usr/bin/env node", "#!" + process.execPath), { mode: 0o755 });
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
    // What a step prints, and its result.
    const said = async (fn) => {
      const log = console.log, lines = []; console.log = (...args) => lines.push(args.join(" "));
      try { return { value: await fn(), text: lines.join("\n") }; } finally { console.log = log; }
    };
    await body({ temp, home, data, state, one, two, point, read, write, label, callLog, mutations, quiet, said,
      bin, launchctl: (...args) => spawnSync(path.join(bin, "launchctl"), args, { encoding: "utf8", env: process.env }) });
  } finally {
    if (server) await new Promise((resolve) => server.close(resolve));
    Object.defineProperty(process, "platform", { value: realPlatform });
    for (const key of Object.keys(process.env)) if (!(key in priorEnv)) delete process.env[key];
    Object.assign(process.env, priorEnv);
    fs.rmSync(temp, { recursive: true, force: true });
  }
}

// A stand-in service Python: it passes the version check, and answers the kernel's `selfname --json`, which
// installService asks for the device name (shared's resolveDevice) before it writes anything.
const FAKE_PYTHON = "#!/bin/sh\ncase \"$*\" in *selfname*) echo '{\"device\": \"fixture\", \"source\": \"explicit\"}';; esac\nexit 0\n";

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
    assert.equal(login.status, 5, "a console login would load a second copy: " + login.stderr);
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

test("a saved service PATH is checked again every time: setup and doctor name another account's folder, and --service-new-path replaces it", async () => {
  await withFixture({ gui: true, user: true }, async (f) => {
    const installed = await f.quiet(() => installService());
    // A folder other accounts can write, in the saved PATH (an earlier release's, or one saved before it changed hands).
    const open = path.join(f.temp, "open"); fs.mkdirSync(open); fs.chmodSync(open, 0o777);
    const tainted = { ...installed, environment: { ...installed.environment, PATH: open + path.delimiter + installed.environment.PATH } };
    const replaced = await f.said(() => installService(false, () => {}, tainted));
    assert.match(replaced.text, new RegExp(`saved for this service names ${open}: .*other accounts can change it.*--service-new-path`));
    assert.equal(replaced.value.environment.PATH, tainted.environment.PATH, "the saved PATH was not kept as it was");
    // Unchanged: nothing restarts, and it is still named.
    const unchanged = await f.said(() => installService(false, () => {}, replaced.value));
    assert.equal(unchanged.value, replaced.value);
    assert.match(unchanged.text, new RegExp(`names ${open}`));
    assert.match(lifecycle.servicePathReport(replaced.value), new RegExp(`^names ${open} .*--service-new-path`));
    // The supported way to take the newly composed PATH, without uninstalling.
    const renewed = await f.said(() => installService(false, () => {}, replaced.value, { newPath: true }));
    assert(!renewed.value.environment.PATH.split(path.delimiter).includes(open));
    assert.doesNotMatch(renewed.text, /saved for this service names/);
    assert.equal(lifecycle.servicePathReport(renewed.value), "no folder that another account could change");
  });
});

test("com8 setup --service-new-path is accepted and composes a new PATH; without it the dry run names the saved folder", {
  skip: !fs.existsSync(new URL("../vendor/release.json", import.meta.url)) && "needs the built package (npm run vendor), as CI builds it",
}, async () => {
  const cli = new URL("../src/com8.mjs", import.meta.url).pathname;
  await withFixture({ gui: true, user: true }, async (f) => {
    const installed = await f.quiet(() => installService());
    const open = path.join(f.temp, "open"); fs.mkdirSync(open); fs.chmodSync(open, 0o777);
    const record = { ...installed, environment: { ...installed.environment, PATH: open + path.delimiter + installed.environment.PATH } };
    fs.writeFileSync(path.join(f.data, "install.json"), JSON.stringify({ schema: 1, releases: [], clients: {}, links: {}, service: record }));
    const before = f.mutations().length;
    const env = { ...process.env, CLAUDE_CONFIG_DIR: path.join(f.home, ".claude"), CODEX_HOME: path.join(f.home, ".codex"), XDG_CONFIG_HOME: path.join(f.home, ".config") };
    for (const key of ["CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "COM8_SOCK", "COM8_SOCK_DIR", "COM8_SESSIONS_DIR"]) delete env[key];
    const dry = (...flags) => spawnSync(process.execPath, [cli, "setup", "--dry-run", "--no-clients", ...flags], { env, encoding: "utf8", timeout: 60000 });
    const kept = dry();
    assert.equal(kept.status, 0, kept.stderr);
    assert.match(kept.stdout, new RegExp(`saved for this service names ${open}`));
    const renewed = dry("--service-new-path");
    assert.equal(renewed.status, 0, renewed.stderr);
    const receipt = JSON.parse(renewed.stdout.match(/would verify\/update service (\{.*\})/)[1]);
    assert(!receipt.environment.PATH.split(path.delimiter).includes(open));
    assert.notEqual(dry("--service-new-path", "--no-service").status, 0);
    assert.equal(f.mutations().length, before, "a dry run changed launchd");
  });
});

test("moving between domains: setup moves a service only when it is not loaded, and says what changes", async () => {
  await withFixture({ gui: true, user: true }, async (f) => {
    const gui = await f.quiet(() => installService());
    assert.equal(gui.domain, "gui");
    // The console session ends: gui/<uid> and its job are gone. Doctor says what setup would do.
    const jobs = f.read(); jobs.domains.gui = false; jobs.jobs = {}; f.write(jobs);
    assert.match(lifecycle.serviceDomainReport(gui), new RegExp(`^gui/${uid}, not loaded: gui/${uid} does not exist now.*com8 setup --service .*would move it to user/${uid}`));
    const away = await f.said(() => installService(false, () => {}, gui));
    assert.equal(away.value.domain, "user");
    assert.match(away.text, new RegExp(`moved the service from gui/${uid} to user/${uid}.*console login is not expected to start it.*com8 setup --service-domain=gui`));
    // Later, with a console login and the job not loaded (after a restart), setup puts it back in gui/<uid>.
    const back = f.read(); back.domains.gui = true; back.jobs = {}; f.write(back);
    const home = await f.said(() => installService(false, () => {}, away.value));
    assert.equal(home.value.domain, "gui", "a service that was not loaded stayed in user/<uid> although gui/<uid> exists");
    assert.match(home.text, new RegExp(`moved the service from user/${uid} to gui/${uid}.*stops at logout`));
    // A running service stays where it runs, without a word about moving.
    const stay = await f.said(() => installService(false, () => {}, home.value));
    assert.equal(stay.value, home.value);
    assert.doesNotMatch(stay.text, /moved the service/);
  });
});

test("what setup, doctor and the docs say about user/<uid> is only what is shown or cited", async () => {
  const unshown = /does not depend on an ssh session|apart from the ssh session|may not, without a console login|when nobody logs in at the console/;
  await withFixture({ gui: false, user: true }, async (f) => {
    const placement = lifecycle.launchdPreflight(null);
    assert.doesNotMatch(placement.note, unshown);
    assert.match(placement.note, /not established/);
    const installed = await f.said(() => installService());
    assert.doesNotMatch(installed.text, unshown);
    const loaded = lifecycle.serviceDomainReport(installed.value);
    assert.doesNotMatch(loaded, unshown);
    assert.match(loaded, /KeepAlive.*whether it keeps running after your last ssh session ends, or after a restart, is not established/i);
    const cleared = f.read(); cleared.jobs = {}; f.write(cleared);
    assert.doesNotMatch(lifecycle.serviceDomainReport(installed.value), unshown);
  });
  const docs = fs.readFileSync(new URL("../../../docs/INSTALL.md", import.meta.url), "utf8");
  assert.doesNotMatch(docs, unshown);
  assert.match(docs, /pam_launchd/, "the ssh-login claim does not cite where it comes from");
});

test("another account's Python accepted once through COM8_PYTHON is remembered, re-checked, and given up for one of your own", async () => {
  await withFixture({ gui: true, user: true }, async (f) => {
    const prior = { PATH: process.env.PATH, COM8_PYTHON: process.env.COM8_PYTHON };
    try {
      // The only python3 is in a folder other accounts can write (the console owner's Homebrew, say).
      const open = path.join(f.temp, "open"); fs.mkdirSync(open); fs.chmodSync(open, 0o777);
      const theirs = path.join(open, "python3"); fs.writeFileSync(theirs, FAKE_PYTHON, { mode: 0o755 });
      process.env.PATH = [f.bin, open].join(path.delimiter);
      delete process.env.COM8_PYTHON;
      await assert.rejects(f.quiet(() => installService()), new RegExp(`COM8_PYTHON=${theirs}`));
      process.env.COM8_PYTHON = theirs;
      const accepted = await f.said(() => installService());
      assert.equal(accepted.value.python, theirs);
      assert.equal(accepted.value.pythonAccepted?.path, theirs, "the acceptance is not in the service record");
      // A later update or rollback without the variable keeps it, and says so.
      delete process.env.COM8_PYTHON;
      const kept = await f.said(() => installService(false, () => {}, accepted.value));
      assert.equal(kept.value.python, theirs);
      assert.match(lifecycle.servicePython({ accepted: kept.value.pythonAccepted }).note, /accepted earlier through COM8_PYTHON.*install your own Python.*COM8_PYTHON/);
      // Replaced by something else at the same path: not the file that was accepted.
      fs.writeFileSync(theirs, "#!/bin/sh\n# replaced\nexit 0\n", { mode: 0o755 });
      await assert.rejects(f.quiet(() => installService(false, () => {}, kept.value)), /no longer the same file.*COM8_PYTHON/);
      // A Python of this account's own is preferred, and the acceptance lapses.
      const own = path.join(f.temp, "own"); fs.mkdirSync(own); fs.writeFileSync(path.join(own, "python3"), FAKE_PYTHON, { mode: 0o755 });
      process.env.PATH = [f.bin, own, open].join(path.delimiter);
      const mine = await f.said(() => installService(false, () => {}, kept.value));
      assert.equal(mine.value.python, path.join(own, "python3"));
      assert.equal(mine.value.pythonAccepted, undefined);
    } finally {
      process.env.PATH = prior.PATH;
      if (prior.COM8_PYTHON === undefined) delete process.env.COM8_PYTHON; else process.env.COM8_PYTHON = prior.COM8_PYTHON;
    }
  });
});

test("com8 setup checks the service's Python before it stages anything", async () => {
  const cli = new URL("../src/com8.mjs", import.meta.url).pathname;
  await withFixture({ gui: true, user: true }, async (f) => {
    fs.rmSync(path.join(f.data, "current")); fs.rmSync(path.join(f.data, "one"), { recursive: true }); fs.rmSync(path.join(f.data, "two"), { recursive: true });
    const open = path.join(f.temp, "open"); fs.mkdirSync(open); fs.chmodSync(open, 0o777);
    fs.writeFileSync(path.join(open, "python3"), "#!/bin/sh\nexit 0\n", { mode: 0o755 });
    const env = { ...process.env, PATH: [f.bin, open].join(path.delimiter), CLAUDE_CONFIG_DIR: path.join(f.home, ".claude"),
      CODEX_HOME: path.join(f.home, ".codex"), XDG_CONFIG_HOME: path.join(f.home, ".config") };
    for (const key of ["CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "COM8_SOCK", "COM8_SOCK_DIR", "COM8_SESSIONS_DIR", "COM8_PYTHON"]) delete env[key];
    const r = spawnSync(process.execPath, [cli, "setup", "--no-clients", "--service"], { env, encoding: "utf8", timeout: 60000 });
    assert.notEqual(r.status, 0);
    assert.match(r.stderr, /needs a Python 3\.9 or later that no other account can change.*COM8_PYTHON=/);
    assert.doesNotMatch(r.stderr, /Activation failed|previous payload restored/);
    assert.deepEqual(fs.readdirSync(f.data).filter((name) => name !== "install.lock"), [], "setup staged a release before refusing");
  });
});

test("--service-domain moves a running service on request, says so, and refuses a domain that does not exist", async () => {
  await withFixture({ gui: false, user: true }, async (f) => {
    const user = await f.quiet(() => installService());
    assert.equal(user.domain, "user");
    // Without a console login there is no gui/<uid> to move to; nothing changes.
    const before = f.mutations().length;
    await assert.rejects(f.quiet(() => installService(false, () => {}, user, { serviceDomain: "gui" })), new RegExp(`gui/${uid} does not exist now.*console`));
    assert.throws(() => lifecycle.launchdPreflight(user, "gui"), new RegExp(`gui/${uid} does not exist now`));
    assert.equal(f.mutations().length, before);
    // With a console login, the running job is booted out of user/<uid> and loaded into gui/<uid>.
    const jobs = f.read(); jobs.domains.gui = true; f.write(jobs);
    const moved = await f.said(() => installService(false, () => {}, user, { serviceDomain: "gui" }));
    assert.equal(moved.value.domain, "gui");
    assert.deepEqual(f.mutations().slice(before), [["bootout", `user/${uid}/${f.label}`], ["bootstrap", `gui/${uid}`, user.path]]);
    assert.deepEqual(Object.keys(f.read().jobs), [`gui/${f.label}`]);
    assert.match(moved.text, new RegExp(`moved the service from user/${uid} to gui/${uid}, as --service-domain asked.*stops at logout.*--service-domain=user`));
    // Asking for where it already runs changes nothing.
    const again = await f.said(() => installService(false, () => {}, moved.value, { serviceDomain: "gui" }));
    assert.equal(again.value, moved.value);
    assert.doesNotMatch(again.text, /moved the service/);
    // And back again.
    const back = await f.said(() => installService(false, () => {}, moved.value, { serviceDomain: "user" }));
    assert.equal(back.value.domain, "user");
    assert.match(back.text, new RegExp(`moved the service from gui/${uid} to user/${uid}, as --service-domain asked.*console login is not expected to start it`));
  });
});

test("com8 setup --service-domain takes gui, user or auto, implies --service, and is refused where it cannot apply", async () => {
  const cli = new URL("../src/com8.mjs", import.meta.url).pathname;
  await withFixture({ gui: true, user: true }, async (f) => {
    const env = { ...process.env, CLAUDE_CONFIG_DIR: path.join(f.home, ".claude"), CODEX_HOME: path.join(f.home, ".codex"), XDG_CONFIG_HOME: path.join(f.home, ".config") };
    for (const key of ["CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "COM8_SOCK", "COM8_SOCK_DIR", "COM8_SESSIONS_DIR"]) delete env[key];
    const setup = (...flags) => spawnSync(process.execPath, [cli, "setup", "--no-clients", ...flags], { env, encoding: "utf8", timeout: 60000 });
    assert.match(setup("--service-domain=elsewhere").stderr, /--service-domain takes gui, user or auto/);
    assert.match(setup("--service-domain=gui", "--no-service").stderr, /--service-domain and --no-service cannot be combined/);
    if (realPlatform !== "darwin") assert.match(setup("--service-domain=user").stderr, /--service-domain applies to macOS/);
  });
});

test("a plist refused for its session type: the error says which session the plist names and which the domain is", async () => {
  await withFixture({ gui: true, user: true }, async (f) => {
    // Real launchd answers "5: Input/output error" for this refusal (seen on test Macs); the hint comes from the plist.
    const aqua = serviceDefinition("darwin", "/usr/bin/python3", "fixture", { domain: "gui" });
    fs.mkdirSync(path.dirname(aqua.path), { recursive: true }); fs.writeFileSync(aqua.path, aqua.content);
    assert.throws(() => lifecycle.loadService(aqua, { active: true, domain: "user" }),
      new RegExp(`5: Input/output error.*limited to the Aqua session, and user/${uid} is the Background session`));
    const background = serviceDefinition("darwin", "/usr/bin/python3", "fixture", { domain: "user" });
    fs.writeFileSync(background.path, background.content);
    assert.throws(() => lifecycle.loadService(background, { active: true, domain: "gui" }),
      new RegExp(`limited to the Background session, and gui/${uid} is the Aqua session`));
    assert.deepEqual(f.read().jobs, {});
  });
});

test("the service flags: listed in help, passed on by guided setup, and --service-new-path refused with --service-inherit=PATH", async () => {
  const pkg = new URL("..", import.meta.url).pathname;
  const { parseOnboardingArgs } = await import("../src/onboarding.mjs");
  const guided = parseOnboardingArgs(["--guided", "--service-new-path"]);
  assert(guided.service && guided.setupArgs.includes("--service-new-path"), "guided setup dropped or refused --service-new-path");
  if (realPlatform === "darwin") {
    const moved = parseOnboardingArgs(["--install-missing", "--service-domain=user"]);
    assert(moved.service && moved.setupArgs.includes("--service-domain=user"));
  }
  assert.throws(() => parseOnboardingArgs(["--guided", "--service-new-path", "--service-inherit=PATH"]), /choose one/);
  await withFixture({ gui: true, user: true }, async (f) => {
    const env = { ...process.env, CLAUDE_CONFIG_DIR: path.join(f.home, ".claude"), CODEX_HOME: path.join(f.home, ".codex"), XDG_CONFIG_HOME: path.join(f.home, ".config") };
    for (const key of ["CLAUDE_CODE_MESSAGING_SOCKET", "CODEX_THREAD_ID", "COM8_SOCK", "COM8_SOCK_DIR", "COM8_SESSIONS_DIR"]) delete env[key];
    const both = spawnSync(process.execPath, [path.join(pkg, "src/com8.mjs"), "setup", "--dry-run", "--no-clients", "--service-new-path", "--service-inherit=PATH"], { env, encoding: "utf8", timeout: 60000 });
    assert.notEqual(both.status, 0, "both PATH choices were accepted: " + both.stdout);
    assert.match(both.stderr, /--service-new-path.*--service-inherit=PATH.*choose one/);
    const help = spawnSync(process.execPath, [path.join(pkg, "src/cli.mjs"), "help"], { env, encoding: "utf8", timeout: 60000 }).stdout;
    for (const flag of ["--service-new-path", "--service-domain=gui|user"]) {
      assert(help.includes(flag), `communicate help does not list ${flag}`);
      assert(fs.readFileSync(path.join(pkg, "../../bin/com8"), "utf8").includes(flag), `com8 help does not list ${flag}`);
    }
  });
});

test("INSTALL.md gives the device result with its limits, com8 start after a restart, and the cost of trusting admin-writable folders", () => {
  const docs = fs.readFileSync(new URL("../../../docs/INSTALL.md", import.meta.url), "utf8").replace(/\s+/g, " ");
  // A test job (not COM8) ran on the Mac without a GUI login; the gui refusal was on another Mac, with a GUI login.
  assert.match(docs, /On a test Mac without a GUI login, a test job \(not COM8\) whose plist sets `LimitLoadToSessionType` to `Background` loaded into `user\/<uid>`, kept running after the ssh session that loaded it ended \(80 s observed, other user processes present\), and was restarted by launchd after a kill\. On a Mac with a GUI login, `gui\/<uid>` refused the same plist\./);
  assert.doesNotMatch(docs, /the service kept running after the ssh session/, "the device result is attributed to COM8's service");
  assert.match(docs, /If it says `not loaded`, run `com8 setup --service` from an ssh login, or `com8 start`/);
  assert.match(docs, /another admin account can write to your own Homebrew `bin` folder/);
  // What the re-check of an accepted Python does not cover.
  assert.match(docs, /Setup checks an accepted Python only when setup runs; launchd \(or systemd\) starts whatever is at that path each time it starts the daemon, so accepting another account's Python means trusting that account/);
  assert.doesNotMatch(docs, /no longer starts it/);
  assert.doesNotMatch(docs, /keep it in the domain you chose whenever that domain exists/, "a running service elsewhere is not moved");
});

test("accepting a Python on an unchanged service still saves the acceptance (a 0.7.0 record has none)", async () => {
  await withFixture({ gui: true, user: true }, async (f) => {
    const prior = { PATH: process.env.PATH, COM8_PYTHON: process.env.COM8_PYTHON };
    try {
      const open = path.join(f.temp, "open"); fs.mkdirSync(open); fs.chmodSync(open, 0o777);
      const theirs = path.join(open, "python3"); fs.writeFileSync(theirs, FAKE_PYTHON, { mode: 0o755 });
      process.env.PATH = [f.bin, open].join(path.delimiter);
      process.env.COM8_PYTHON = theirs;
      const installed = await f.quiet(() => installService());
      // What 0.7.0 saved: the same service, another account's Python, no acceptance and no domain.
      const legacy = JSON.parse(JSON.stringify(installed)); delete legacy.pythonAccepted; delete legacy.domain; delete legacy.previousDomain;
      const before = f.mutations().length;
      const unchanged = await f.quiet(() => installService(false, () => {}, legacy));
      assert.equal(unchanged, legacy, "an unchanged service came back as a different record");
      assert.equal(f.mutations().length, before, "saving the acceptance restarted the service");
      assert.equal(unchanged.pythonAccepted?.path, theirs, "the acceptance was not saved on the unchanged path");
      delete process.env.COM8_PYTHON;
      assert.equal((await f.quiet(() => installService(false, () => {}, unchanged))).python, theirs, "the next run without COM8_PYTHON refused again");
    } finally {
      process.env.PATH = prior.PATH;
      if (prior.COM8_PYTHON === undefined) delete process.env.COM8_PYTHON; else process.env.COM8_PYTHON = prior.COM8_PYTHON;
    }
  });
});

test("a service Python that cannot answer the kernel's selfname stops setup before the service is written", async () => {
  await withFixture({ gui: true, user: true }, async (f) => {
    const prior = { COM8_PYTHON: process.env.COM8_PYTHON };
    try {
      const installed = await f.quiet(() => installService());
      const unit = fs.readFileSync(installed.path), before = f.mutations().length;
      // It passes the version check but answers nothing else, as a broken interpreter would.
      const silent = path.join(f.temp, "silent"); fs.mkdirSync(silent, { mode: 0o700 });
      fs.writeFileSync(path.join(silent, "python3"), "#!/bin/sh\nexit 0\n", { mode: 0o755 });
      process.env.COM8_PYTHON = path.join(silent, "python3");
      f.point(f.two);
      await assert.rejects(f.quiet(() => installService(false, () => f.point(f.one), installed)), /Could not resolve this device's name/);
      assert.deepEqual(fs.readFileSync(installed.path), unit, "the previous unit was changed");
      assert.equal(f.mutations().length, before, "launchctl was asked to change something");
    } finally {
      if (prior.COM8_PYTHON === undefined) delete process.env.COM8_PYTHON; else process.env.COM8_PYTHON = prior.COM8_PYTHON;
    }
  });
});

test("a device name with an invisible character stops setup before the service is written", async () => {
  await withFixture({ gui: true, user: true }, async (f) => {
    const prior = process.env.COM8_SELF;
    try {
      const installed = await f.quiet(() => installService());
      const unit = fs.readFileSync(installed.path), before = f.mutations().length;
      process.env.COM8_SELF = "studio\u200b";
      f.point(f.two);
      await assert.rejects(f.quiet(() => installService(false, () => f.point(f.one), installed)),
        /The device name in COM8_SELF has U\+200B at character 7, an invisible or control character/);
      assert.deepEqual(fs.readFileSync(installed.path), unit, "the previous unit was changed");
      assert.equal(f.mutations().length, before, "launchctl was asked to change something");
    } finally {
      process.env.COM8_SELF = prior;
    }
  });
});

test("an explicit --service-domain choice is kept by plain setups while that domain exists, and --service-domain=auto clears it", async () => {
  await withFixture({ gui: true, user: true }, async (f) => {
    const gui = await f.quiet(() => installService());
    const chosen = await f.said(() => installService(false, () => {}, gui, { serviceDomain: "user" }));
    assert.equal(chosen.value.domain, "user");
    assert.equal(chosen.value.domainChoice, "user", "the choice is not in the service record");
    assert.match(chosen.text, new RegExp(`stays in user/${uid} on later setups while that domain exists.*--service-domain=auto`));
    assert.match(lifecycle.serviceDomainReport(chosen.value), new RegExp(`chosen domain user/${uid} \\(--service-domain\\); com8 setup --service-domain=auto clears the choice`));
    // A restart with a console login: the job is not loaded and gui/<uid> exists. A plain setup keeps the choice.
    const restart = () => { const jobs = f.read(); jobs.jobs = {}; f.write(jobs); };
    restart();
    const kept = await f.said(() => installService(false, () => {}, chosen.value));
    assert.equal(kept.value.domain, "user", "a plain setup moved a service the person had put in user/<uid>");
    assert.doesNotMatch(kept.text, /moved the service/);
    assert.equal(kept.value.domainChoice, "user");
    // auto clears the choice without moving the running service; after the next restart setup uses gui/<uid> again.
    const cleared = await f.said(() => installService(false, () => {}, kept.value, { serviceDomain: "auto" }));
    assert.equal(cleared.value, kept.value, "clearing the choice restarted an unchanged service");
    assert.equal(cleared.value.domainChoice, undefined);
    assert.match(cleared.text, /cleared the domain choice/);
    restart();
    const back = await f.said(() => installService(false, () => {}, cleared.value));
    assert.equal(back.value.domain, "gui");
    // A chosen domain that does not exist now gives way, as before, with a note.
    const again = await f.quiet(() => installService(false, () => {}, back.value, { serviceDomain: "gui" }));
    assert.equal(again.domainChoice, "gui");
    const gone = f.read(); gone.jobs = {}; gone.domains.gui = false; f.write(gone);
    const away = await f.said(() => installService(false, () => {}, again));
    assert.equal(away.value.domain, "user");
    assert.match(away.text, /moved the service/);
    assert.equal(away.value.domainChoice, "gui", "the choice was lost when its domain was missing for a while");
    // Doctor says where it is and when the choice applies again, not that it is kept where it is not.
    const report = lifecycle.serviceDomainReport(away.value);
    assert.match(report, new RegExp(`chosen domain gui/${uid} \\(--service-domain\\); it is in user/${uid} because gui/${uid} did not exist; ` +
      `setup moves it once it is not running and gui/${uid} exists, or now with --service-domain=gui`));
    assert.doesNotMatch(report, /Kept in/);
  });
});
