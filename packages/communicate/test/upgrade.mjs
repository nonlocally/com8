#!/usr/bin/env node
// `com8 upgrade` against loopback release fixtures. Archives are built the way
// scripts/build-release.py builds the real one (its own launcher text, PAX tar,
// normalized metadata). Every child runs with DNS sealed, so no test can reach
// github.com even if a code path ignored the test origin or the proxy.
import test from "node:test";
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import https from "node:https";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const pkg = fileURLToPath(new URL("..", import.meta.url));
const repo = path.resolve(pkg, "../..");
const cli = path.join(pkg, "src/com8.mjs");
const shared = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "com8-upgrade-fixtures-")));
test.after(() => fs.rmSync(shared, { recursive: true, force: true }));
const sha256 = (data) => createHash("sha256").update(data).digest("hex");

const GUARD = `import dns from "node:dns";
import fs from "node:fs";
const refuse = (hostname, ...rest) => {
  fs.appendFileSync(process.env.COM8_TEST_SEAL_LOG, hostname + "\\n");
  const done = rest.find((item) => typeof item === "function");
  const error = Object.assign(new Error("sealed test network: no lookup of " + hostname), { code: "ENOTFOUND" });
  if (done) process.nextTick(done, error); else throw error;
};
dns.lookup = refuse;
dns.promises.lookup = async (hostname) => refuse(hostname);
// Fault injection for one test: writes to the downloaded archive fail as on a full disk.
if (process.env.COM8_TEST_DISK_FULL) {
  const archives = new Set(), open = fs.openSync, write = fs.writeSync;
  fs.openSync = (file, ...rest) => {
    const fd = open(file, ...rest);
    const name = String(file);
    if (name.includes("/com8-upgrade-") && name.split("/").pop().startsWith("com8-") && name.endsWith(".tar.gz")) archives.add(fd);
    return fd;
  };
  fs.writeSync = (fd, ...rest) => {
    if (archives.has(fd)) throw Object.assign(new Error("ENOSPC: no space left on device, write"), { code: "ENOSPC", errno: -28, syscall: "write" });
    return write(fd, ...rest);
  };
}
`;
const guard = path.join(shared, "seal.mjs");
fs.writeFileSync(guard, GUARD);

// The archive half of build-release.py: its launchers and its tar loop, plus
// optional crafted entries for the extraction-safety cases.
const PACKER = `import gzip, importlib.util, io, json, sys, tarfile
from pathlib import Path
repo, spec = Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text())
loader = importlib.util.spec_from_file_location("com8_release_builder", repo / "scripts/build-release.py")
builder = importlib.util.module_from_spec(loader)
loader.loader.exec_module(builder)
stage, epoch = Path(spec["stage"]), 1700000000
(stage / "bin").mkdir()
for name, entry in (("com8", "com8.mjs"), ("communicate", "cli.mjs")):
    path = stage / "bin" / name
    path.write_text(builder.launcher(entry, name))
    path.chmod(spec.get("launcher_mode", 0o755) if name == "com8" else 0o755)
with open(spec["output"], "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=epoch) as zipped:
    with tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for file in [] if spec.get("only_extra") else [stage, *sorted(stage.rglob("*"))]:
            info = archive.gettarinfo(str(file), arcname=file.relative_to(stage.parent).as_posix())
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = epoch
            info.pax_headers = {}
            info.mode = 0o755 if file.is_dir() or file.stat().st_mode & 0o111 else 0o644
            if info.isfile():
                with file.open("rb") as stream:
                    archive.addfile(info, stream)
            else:
                archive.addfile(info)
        for extra in spec.get("extra", []):
            info = tarfile.TarInfo(extra["name"])
            info.mtime, info.mode = epoch, 0o644
            if extra["type"] == "file":
                data = extra.get("data", "").encode()
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
                continue
            info.type = {"dir": tarfile.DIRTYPE, "symlink": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE}[extra["type"]]
            info.linkname = extra.get("linkname", "")
            archive.addfile(info)
`;
const packer = path.join(shared, "pack.py");
fs.writeFileSync(packer, PACKER);

// The new release's update: record the call, then activate the way setup does
// (a new release folder, an atomic current switch, the ledger's current).
const FAKE_UPDATE = `import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
const pkgDir = path.resolve(fileURLToPath(new URL("..", import.meta.url)));
const version = JSON.parse(fs.readFileSync(path.join(pkgDir, "package.json"), "utf8")).version;
const [command, ...args] = process.argv.slice(2);
const temp = path.dirname(path.dirname(pkgDir));
fs.appendFileSync(process.env.COM8_FIXTURE_LOG, JSON.stringify({ command, args, pkgDir, temp,
  tempMode: fs.statSync(temp).mode & 0o777, version }) + "\\n");
if (command !== "update") { console.error("the fixture release implements only update"); process.exit(2); }
if (process.env.COM8_FIXTURE_UPDATE_FAIL) { console.error("fixture update failed on purpose"); process.exit(3); }
// A slow update, so a test can signal while it runs (before it activates anything).
if (process.env.COM8_FIXTURE_UPDATE_SLEEP) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, Number(process.env.COM8_FIXTURE_UPDATE_SLEEP));
if (args.includes("--dry-run")) { console.log("[dry-run] fixture " + version + " would stage and switch current"); process.exit(0); }
const data = process.env.COMMUNICATE_DATA, dest = path.join(data, version + "-fixture");
fs.mkdirSync(path.join(dest, "src"), { recursive: true });
fs.writeFileSync(path.join(dest, "package.json"), JSON.stringify({ version, type: "module" }));
fs.writeFileSync(path.join(dest, "src/com8.mjs"), "console.log('ACTIVE-RAN');\\n");
const ledger = JSON.parse(fs.readFileSync(path.join(data, "install.json"), "utf8"));
const tmp = path.join(data, "current.tmp-fixture");
fs.rmSync(tmp, { force: true });
fs.symlinkSync(dest, tmp);
fs.renameSync(tmp, path.join(data, "current"));
Object.assign(ledger, { previous: ledger.current, current: dest });
fs.writeFileSync(path.join(data, "install.json"), JSON.stringify(ledger));
console.log("fixture " + version + ": current -> " + dest);
`;

// setup.mjs in a release built from this tree's own launcher (release(…, { guarded: true })): com8.mjs and the
// older-launcher guard in runtime-selection.mjs are the real ones, so the guard decides; this stand-in records the
// call the guard let through and activates as FAKE_UPDATE does.
const FAKE_SETUP = `import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
export async function runSetup(args, { update = false } = {}) {
  const pkgDir = path.resolve(fileURLToPath(new URL("..", import.meta.url)));
  const version = JSON.parse(fs.readFileSync(path.join(pkgDir, "package.json"), "utf8")).version;
  fs.appendFileSync(process.env.COM8_FIXTURE_LOG, JSON.stringify({ command: update ? "update" : "setup", args, version, via: "setup.mjs" }) + "\\n");
  if (args.includes("--dry-run")) { console.log("[dry-run] fixture " + version + " would stage and switch current"); return; }
  const data = process.env.COMMUNICATE_DATA, dest = path.join(data, version + "-fixture");
  fs.mkdirSync(path.join(dest, "src"), { recursive: true });
  fs.writeFileSync(path.join(dest, "package.json"), JSON.stringify({ version, type: "module" }));
  fs.writeFileSync(path.join(dest, "src/com8.mjs"), "console.log('ACTIVE-RAN');\\n");
  const ledger = JSON.parse(fs.readFileSync(path.join(data, "install.json"), "utf8"));
  const tmp = path.join(data, "current.tmp-fixture");
  fs.rmSync(tmp, { force: true });
  fs.symlinkSync(dest, tmp);
  fs.renameSync(tmp, path.join(data, "current"));
  Object.assign(ledger, { previous: ledger.current, current: dest });
  fs.writeFileSync(path.join(data, "install.json"), JSON.stringify(ledger));
  console.log("fixture " + version + ": current -> " + dest);
}
`;

const built = new Map();
function release(version, { packageVersion = version, vendorVersion = version, extra = [], key = "", launcherMode, onlyExtra = false, bulk = 0, guarded = false } = {}) {
  const id = `${version}${key}`;
  if (built.has(id)) return built.get(id);
  const base = path.join(shared, "build", id);
  const stage = path.join(base, `com8-${version}`);
  const write = (relative, text, mode = 0o644) => {
    fs.mkdirSync(path.dirname(path.join(stage, relative)), { recursive: true });
    fs.writeFileSync(path.join(stage, relative), text, { mode });
  };
  write("package.json", JSON.stringify({ name: "@aadarwal/communicate", version: packageVersion, type: "module" }, null, 2) + "\n");
  write("package-lock.json", "{}\n");
  write("README.md", "fixture\n");
  write("LICENSE", "MIT fixture\n");
  write("src/com8.mjs", FAKE_UPDATE, 0o755);
  write("src/cli.mjs", "console.log('fixture cli');\n", 0o755);
  write("vendor/release.json", JSON.stringify({ schema: 1, product: "COM8", version: vendorVersion }) + "\n");
  write("release.json", JSON.stringify({ product: "COM8", version: packageVersion }) + "\n");
  if (guarded) {
    fs.cpSync(path.join(pkg, "src"), path.join(stage, "src"), { recursive: true });
    write("src/setup.mjs", FAKE_SETUP);
  }
  // Longer than tar's 100-byte name field, so the archive needs PAX headers.
  const deep = "node_modules/fixture-dependency/lib/a-folder-name-long-enough/to-push-this-entry-past-the-ustar-limit/index.js";
  write(deep, "export default 1;\n");
  fs.mkdirSync(path.join(stage, "node_modules/.bin"), { recursive: true });
  fs.symlinkSync("../fixture-dependency/lib/a-folder-name-long-enough/to-push-this-entry-past-the-ustar-limit/index.js",
    path.join(stage, "node_modules/.bin/fixture"));
  // Many small files make extraction take long enough to signal the process during it.
  if (bulk) {
    fs.mkdirSync(path.join(stage, "node_modules/bulk"), { recursive: true });
    for (let i = 0; i < bulk; i++) fs.writeFileSync(path.join(stage, "node_modules/bulk", `f${i}.js`), `export default ${i};\n`);
  }
  const output = path.join(base, `com8-${version}.tar.gz`);
  const spec = path.join(base, "spec.json");
  fs.writeFileSync(spec, JSON.stringify({ stage, output, extra, launcher_mode: launcherMode, only_extra: onlyExtra }));
  const packed = spawnSync("python3", ["-I", "-B", packer, repo, spec], { encoding: "utf8" });
  assert.equal(packed.status, 0, packed.stderr);
  const archive = fs.readFileSync(output);
  const result = { archive, sum: Buffer.from(`${sha256(archive)}  com8-${version}.tar.gz\n`) };
  built.set(id, result);
  return result;
}

function routesFor({ latest, releases }) {
  return (req, res) => {
    if (req.url === "/nonlocally/com8/releases/latest") {
      res.writeHead(302, { location: `/nonlocally/com8/releases/tag/v${latest}` });
      return res.end();
    }
    const match = req.url.match(/^\/nonlocally\/com8\/releases\/download\/v([^/]+)\/com8-([^/]+)\.tar\.gz(\.sha256)?$/);
    const found = match && match[1] === match[2] && releases[match[1]];
    if (!found) { res.writeHead(404); return res.end("not found"); }
    const body = match[3] ? found.sum : found.archive;
    res.writeHead(200, { "content-length": body.length });
    res.end(body);
  };
}

async function listen(t, server, host = "127.0.0.1") {
  await new Promise((resolve) => server.listen(0, host, resolve));
  t.after(() => new Promise((resolve) => { server.closeAllConnections?.(); server.close(resolve); }));
  return server.address().port;
}

async function origin(t, { latest = "9.2.0", releases = {}, routes = {} } = {}) {
  const requests = [];
  const standard = routesFor({ latest, releases });
  const server = http.createServer((req, res) => {
    requests.push(req.url);
    (routes[req.url] || standard)(req, res);
  });
  return { url: `http://127.0.0.1:${await listen(t, server)}`, requests };
}

function installRelease(data, version, entry = "console.log('ACTIVE-RAN');\n") {
  const dir = path.join(data, `${version}-fixture`);
  fs.mkdirSync(path.join(dir, "src"), { recursive: true });
  fs.writeFileSync(path.join(dir, "package.json"), JSON.stringify({ version, type: "module" }));
  fs.writeFileSync(path.join(dir, "src/com8.mjs"), entry);
  return dir;
}

function world(t, { active = "9.1.0", activeEntry } = {}) {
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "com8-upgrade-test-")));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const dirs = Object.fromEntries(["home", "data", "state", "tmp", "bin"].map((name) => [name, path.join(root, name)]));
  for (const dir of Object.values(dirs)) fs.mkdirSync(dir, { mode: 0o700 });
  const current = installRelease(dirs.data, active, activeEntry);
  fs.symlinkSync(current, path.join(dirs.data, "current"));
  fs.writeFileSync(path.join(dirs.data, "install.json"), JSON.stringify({ schema: 1, current, releases: [current] }));
  fs.mkdirSync(path.join(dirs.data, "bin"));
  fs.symlinkSync("../current/src/com8.mjs", path.join(dirs.data, "bin/com8"));
  // Only this Node on PATH: a package manager's real com8 beside it must not leak in.
  fs.symlinkSync(process.execPath, path.join(dirs.bin, "node"));
  const log = path.join(root, "fixture.log"), seal = path.join(root, "seal.log");
  // A whole private home: nothing here may reach a real installation, daemon, socket or session sidecar.
  fs.mkdirSync(path.join(dirs.home, ".claude/sessions"), { recursive: true, mode: 0o700 });
  fs.mkdirSync(path.join(root, "socks"), { mode: 0o700 });
  const env = { HOME: dirs.home, COMMUNICATE_DATA: dirs.data, COMM_STATE: dirs.state, TMPDIR: dirs.tmp,
    CLAUDE_CONFIG_DIR: path.join(dirs.home, ".claude"), CODEX_HOME: path.join(dirs.home, ".codex"),
    COM8_SESSIONS_DIR: path.join(dirs.home, ".claude/sessions"), COM8_SOCK_DIR: path.join(root, "socks"),
    PATH: [dirs.bin, "/usr/bin", "/bin"].join(path.delimiter),
    COM8_FIXTURE_LOG: log, COM8_TEST_SEAL_LOG: seal, NODE_OPTIONS: `--import=${pathToFileURL(guard).href}` };
  return { root, ...dirs, env,
    calls: () => fs.existsSync(log) ? fs.readFileSync(log, "utf8").trim().split("\n").map((line) => JSON.parse(line)) : [],
    lookups: () => fs.existsSync(seal) ? fs.readFileSync(seal, "utf8").trim() : "",
    active: () => fs.realpathSync(path.join(dirs.data, "current")) };
}

function snapshot(dir) {
  const lines = [];
  const walk = (current) => {
    for (const name of fs.readdirSync(current).sort()) {
      const file = path.join(current, name), stat = fs.lstatSync(file), relative = path.relative(dir, file);
      if (stat.isSymbolicLink()) lines.push(`${relative} -> ${fs.readlinkSync(file)}`);
      else if (stat.isDirectory()) { lines.push(`${relative}/`); walk(file); }
      else lines.push(`${relative} ${sha256(fs.readFileSync(file))}`);
    }
  };
  walk(dir);
  return lines.join("\n");
}

function run(w, args, { env = {}, entry = cli, started = () => {}, group = false } = {}) {
  return new Promise((resolve) => {
    // group: its own process group, like a terminal job, so a test can signal the whole job at once.
    const child = spawn(process.execPath, [entry, "upgrade", ...args], { env: { ...w.env, ...env }, stdio: ["ignore", "pipe", "pipe"], detached: group });
    let stdout = "", stderr = "";
    child.stdout.on("data", (chunk) => { stdout += chunk; });
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    child.on("close", (status, signal) => resolve({ status, signal, stdout, stderr, out: stdout + stderr }));
    started(child);
  });
}

// Resolves once check() is true, polling quickly; rejects after the deadline.
function waitFor(check, deadline = 20000) {
  return new Promise((resolve, reject) => {
    const until = Date.now() + deadline;
    const timer = setInterval(() => {
      let value = false;
      try { value = check(); } catch {}
      if (value) { clearInterval(timer); resolve(value); }
      else if (Date.now() > until) { clearInterval(timer); reject(new Error("timed out waiting for the fixture")); }
    }, 2);
  });
}

// Nothing changed: the installation is byte-for-byte the same, no update ran,
// the private temporary folder is gone and no name was looked up.
function assertUnchanged(w, before, result) {
  assert.equal(snapshot(w.data), before, "the installation changed");
  assert.deepEqual(w.calls(), [], "the new release's update ran");
  assert.deepEqual(fs.readdirSync(w.tmp), [], "the temporary folder was left behind");
  assert.equal(w.lookups(), "", "a host name was looked up: " + result.out);
}

const good = () => ({ "9.0.0": release("9.0.0"), "9.1.0": release("9.1.0"), "9.2.0": release("9.2.0") });

test("a good upgrade verifies, runs the new release's update and moves current", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const fixture = await origin(t, { releases: good() });
  const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(result.status, 0, result.out);
  assert.equal(w.active(), path.join(w.data, "9.2.0-fixture"));
  assert.match(result.stdout, /COM8 upgraded: 9\.1\.0 -> 9\.2\.0/);
  assert.match(result.stdout, /verified com8-9\.2\.0\.tar\.gz sha256 [0-9a-f]{64}/);
  assert.deepEqual(fixture.requests, ["/nonlocally/com8/releases/latest",
    "/nonlocally/com8/releases/download/v9.2.0/com8-9.2.0.tar.gz.sha256",
    "/nonlocally/com8/releases/download/v9.2.0/com8-9.2.0.tar.gz"]);
  const [call] = w.calls();
  assert.deepEqual([call.command, call.args, call.version], ["update", [], "9.2.0"]);
  assert.equal(call.tempMode, 0o700, "the extraction folder was not private");
  assert.ok(call.pkgDir.startsWith(w.tmp + path.sep), `update did not run from the extracted archive: ${call.pkgDir}`);
  assert.equal(fs.existsSync(call.temp), false, "the temporary folder survived");
  assert.deepEqual(fs.readdirSync(w.tmp), []);
  assert.equal(w.lookups(), "");
});

test("a checksum mismatch is refused before anything is extracted or run", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const releases = good();
  releases["9.2.0"] = { ...releases["9.2.0"], sum: Buffer.from(`${"0".repeat(64)}  com8-9.2.0.tar.gz\n`) };
  const fixture = await origin(t, { releases });
  const before = snapshot(w.data);
  const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(result.status, 1, result.out);
  assert.match(result.stderr, /checksum mismatch for com8-9\.2\.0\.tar\.gz/);
  assert.match(result.stderr, /Nothing was extracted or run/);
  assertUnchanged(w, before, result);
});

test("already on the latest release: says so, exits 0 and changes nothing", { timeout: 60000 }, async (t) => {
  const w = world(t, { active: "9.2.0" });
  const fixture = await origin(t, { releases: good() });
  const before = snapshot(w.data);
  const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(result.status, 0, result.out);
  assert.match(result.stdout, /COM8 9\.2\.0 is already active and is the latest release; nothing changed/);
  assert.deepEqual(fixture.requests, ["/nonlocally/com8/releases/latest"]);
  assertUnchanged(w, before, result);
  // The same version by name is a reinstall, which also needs asking for.
  const named = await run(w, ["--version", "9.2.0"], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(named.status, 0, named.out);
  assert.match(named.stdout, /already active and is the requested release; nothing changed\. Pass --reinstall/);
  assertUnchanged(w, before, named);
  const reinstall = await run(w, ["--version", "9.2.0", "--reinstall"], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(reinstall.status, 0, reinstall.out);
  assert.deepEqual(w.calls().map((call) => [call.command, call.version, call.args]), [["update", "9.2.0", []]]);
});

test("a downgrade is refused unless --allow-downgrade asks for it", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const fixture = await origin(t, { releases: good() });
  const before = snapshot(w.data);
  const refused = await run(w, ["--version", "9.0.0"], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(refused.status, 1, refused.out);
  assert.match(refused.stderr, /Refusing to downgrade COM8 9\.1\.0 to 9\.0\.0; pass --allow-downgrade/);
  assert.deepEqual(fixture.requests, []);
  assertUnchanged(w, before, refused);
  // A latest release older than the active one is not an upgrade either.
  const older = await origin(t, { latest: "9.0.0", releases: good() });
  const implicit = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: older.url } });
  assert.equal(implicit.status, 0, implicit.out);
  assert.match(implicit.stdout, /newer than the latest published release 9\.0\.0; nothing changed/);
  assertUnchanged(w, before, implicit);
  const allowed = await run(w, ["--version", "9.0.0", "--allow-downgrade"], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(allowed.status, 0, allowed.out);
  assert.equal(w.active(), path.join(w.data, "9.0.0-fixture"));
  // 9.0.0 has the older-launcher guard, so its update is told the downgrade was asked for.
  assert.deepEqual(w.calls().at(-1).args, ["--allow-downgrade"]);
});

test("--allow-downgrade reaches the target's update only for a downgrade to a release with the guard", { timeout: 60000 }, async (t) => {
  // The target runs this tree's own launcher at 9.1.0, older than the active 9.2.0 and after GUARD_SINCE, so its
  // older-launcher guard refuses its own update unless the update is told the downgrade was asked for.
  const w = world(t, { active: "9.2.0" });
  const fixture = await origin(t, { releases: { "9.1.0": release("9.1.0", { key: "-guarded", guarded: true }) } });
  const dry = await run(w, ["--version", "9.1.0", "--allow-downgrade", "--dry-run"], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(dry.status, 0, dry.out);
  assert.match(dry.stdout, /then run: com8 update --allow-downgrade --dry-run/);
  assert.match(dry.stdout, /Dry run complete: nothing changed; COM8 9\.2\.0 is still active/);
  assert.equal(w.active(), path.join(w.data, "9.2.0-fixture"));
  const done = await run(w, ["--version", "9.1.0", "--allow-downgrade"], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(done.status, 0, done.out);
  assert.match(done.stdout, /COM8 upgraded: 9\.2\.0 -> 9\.1\.0/);
  assert.equal(w.active(), path.join(w.data, "9.1.0-fixture"));
  // The real guard let both through; it hands setup the arguments without the flag it consumed.
  assert.deepEqual(w.calls().map((call) => [call.via, call.command, call.version, call.args]),
    [["setup.mjs", "update", "9.1.0", ["--dry-run"]], ["setup.mjs", "update", "9.1.0", []]]);
  // A target from before GUARD_SINCE never gets the flag: its setup refuses flags it does not know.
  const old = world(t, { active: "0.7.9" });
  const legacy = await origin(t, { releases: { "0.7.0": release("0.7.0") } });
  const older = await run(old, ["--version", "0.7.0", "--allow-downgrade"], { env: { COM8_UPGRADE_TEST_ORIGIN: legacy.url } });
  assert.equal(older.status, 0, older.out);
  assert.deepEqual(old.calls().map((call) => [call.command, call.version, call.args]), [["update", "0.7.0", []]]);
});

test("--check reports active, launcher and latest versions and changes nothing", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const fixture = await origin(t, { releases: good() });
  const before = snapshot(w.data);
  const result = await run(w, ["--check"], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(result.status, 0, result.out);
  assert.match(result.stdout, new RegExp(`^active: +9\\.1\\.0 \\(${w.data.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}/9\\.1\\.0-fixture\\)$`, "m"));
  assert.match(result.stdout, /^launcher: +\S+ \(source checkout, /m);
  assert.match(result.stdout, /^latest: +9\.2\.0$/m);
  assert.match(result.stdout, /An upgrade is available: com8 upgrade/);
  assert.deepEqual(fixture.requests, ["/nonlocally/com8/releases/latest"]);
  assertUnchanged(w, before, result);
  // Without a release redirect, the API names the latest release.
  const api = await origin(t, { routes: {
    "/nonlocally/com8/releases/latest": (req, res) => { res.writeHead(200, { "content-type": "text/html" }); res.end("<html></html>"); },
    "/repos/nonlocally/com8/releases/latest": (req, res) => {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ tag_name: "v9.3.0", draft: false, prerelease: false }));
    } } });
  const fallback = await run(w, ["--check"], { env: { COM8_UPGRADE_TEST_ORIGIN: api.url } });
  assert.equal(fallback.status, 0, fallback.out);
  assert.match(fallback.stdout, /^latest: +9\.3\.0$/m);
  // An exhausted unauthenticated API limit is named, with the way around it.
  const limited = await origin(t, { routes: {
    "/nonlocally/com8/releases/latest": (req, res) => { res.writeHead(404); res.end(); },
    "/repos/nonlocally/com8/releases/latest": (req, res) => {
      res.writeHead(403, { "x-ratelimit-remaining": "0", "x-ratelimit-reset": "1900000000" });
      res.end("{}");
    } } });
  const exhausted = await run(w, ["--check"], { env: { COM8_UPGRADE_TEST_ORIGIN: limited.url } });
  assert.equal(exhausted.status, 1, exhausted.out);
  assert.match(exhausted.stderr, /rate limit for unauthenticated requests is used up; retry after 2030-03-17T17:46:40\.000Z, or pass --version X/);
  assertUnchanged(w, before, exhausted);
});

test("--dry-run verifies the archive and runs the new release's update --dry-run without changes", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const fixture = await origin(t, { releases: good() });
  const before = snapshot(w.data);
  const result = await run(w, ["--dry-run"], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(result.status, 0, result.out);
  assert.match(result.stdout, /Dry run: COM8 9\.1\.0 -> 9\.2\.0/);
  assert.match(result.stdout, /\[dry-run\] fixture 9\.2\.0 would stage and switch current/);
  assert.match(result.stdout, /Dry run complete: nothing changed; COM8 9\.1\.0 is still active/);
  assert.deepEqual(w.calls().map((call) => [call.command, call.args]), [["update", ["--dry-run"]]]);
  assert.equal(snapshot(w.data), before);
  assert.deepEqual(fs.readdirSync(w.tmp), []);
});

test("network failures are named and change nothing", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const before = snapshot(w.data);
  // A port that was just free: the connection is refused.
  const probe = net.createServer();
  const port = await new Promise((resolve) => probe.listen(0, "127.0.0.1", () => resolve(probe.address().port)));
  await new Promise((resolve) => probe.close(resolve));
  const refused = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: `http://127.0.0.1:${port}` } });
  assert.equal(refused.status, 1, refused.out);
  assert.match(refused.stderr, /network error: 127\.0\.0\.1:\d+ refused the connection/);
  assertUnchanged(w, before, refused);
  // The connection drops halfway through the archive.
  const releases = good();
  const cut = await origin(t, { releases, routes: {
    "/nonlocally/com8/releases/download/v9.2.0/com8-9.2.0.tar.gz": (req, res) => {
      res.writeHead(200, { "content-length": releases["9.2.0"].archive.length });
      res.write(releases["9.2.0"].archive.subarray(0, 64), () => res.socket.destroy());
    } } });
  const dropped = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: cut.url } });
  assert.equal(dropped.status, 1, dropped.out);
  assert.match(dropped.stderr, /network error: .*(ended early|closed before the response was complete|was reset)/);
  assert.match(dropped.stderr, /Nothing was changed/);
  assertUnchanged(w, before, dropped);
  // A release without assets.
  const missing = await origin(t, { latest: "9.4.0", releases });
  const absent = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: missing.url } });
  assert.equal(absent.status, 1, absent.out);
  assert.match(absent.stderr, /release asset not found: .*com8-9\.4\.0\.tar\.gz\.sha256/);
  assertUnchanged(w, before, absent);
  // The test origin is loopback HTTP only.
  const remote = await run(w, ["--check"], { env: { COM8_UPGRADE_TEST_ORIGIN: "http://example.com:8080" } });
  assert.equal(remote.status, 1, remote.out);
  assert.match(remote.stderr, /COM8_UPGRADE_TEST_ORIGIN is for tests only/);
  assertUnchanged(w, before, remote);
});

test("archives that leave their folder or misname their version are refused before update", { timeout: 120000 }, async (t) => {
  const w = world(t);
  const before = snapshot(w.data);
  const top = "com8-9.2.0";
  const cases = [
    ["dotdot", [{ name: `${top}/../../../../escaped-dotdot`, type: "file", data: "x" }], /leaves the release folder/],
    ["absolute", [{ name: `${w.root}/escaped-absolute`, type: "file", data: "x" }], /absolute path/],
    ["outside-top", [{ name: "elsewhere/file", type: "file", data: "x" }], /outside com8-9\.2\.0\//],
    ["link-out", [{ name: `${top}/out`, type: "symlink", linkname: "../../../../escaped-link" }], /points outside the release folder/],
    ["link-absolute", [{ name: `${top}/abs`, type: "symlink", linkname: `${w.root}/escaped-target` }], /absolute or empty target/],
    ["through-link", [{ name: `${top}/through`, type: "symlink", linkname: "." },
      { name: `${top}/through/written`, type: "file", data: "x" }], /passes through a link/],
    ["link-chain", [{ name: `${top}/deep`, type: "dir" }, { name: `${top}/deep/up`, type: "symlink", linkname: ".." },
      { name: `${top}/chain`, type: "symlink", linkname: "deep/up/.." }], /does not resolve inside the release folder/],
    ["hardlink-out", [{ name: `${top}/hard`, type: "hardlink", linkname: "/etc/hosts" }], /absolute path/],
  ];
  for (const [key, extra, message] of cases) {
    const releases = { "9.2.0": release("9.2.0", { extra, key: `-${key}` }) };
    const fixture = await origin(t, { releases });
    const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
    assert.equal(result.status, 1, `${key}: ${result.out}`);
    assert.match(result.stderr, message, key);
    assertUnchanged(w, before, result);
    for (const name of ["escaped-dotdot", "escaped-absolute", "escaped-link", "escaped-target"])
      assert.equal(fs.existsSync(path.join(w.root, name)), false, `${key} wrote ${name}`);
  }
  for (const [key, options, message] of [
    ["package-version", { packageVersion: "9.3.0" }, /says it is "9\.3\.0" in package\.json/],
    ["vendor-version", { vendorVersion: "9.1.0" }, /says it is "9\.1\.0" in vendor\/release\.json/],
  ]) {
    const fixture = await origin(t, { releases: { "9.2.0": release("9.2.0", { ...options, key: `-${key}` }) } });
    const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
    assert.equal(result.status, 1, `${key}: ${result.out}`);
    assert.match(result.stderr, message, key);
    assertUnchanged(w, before, result);
  }
});

// A launcher that is not a source checkout: a copy of this package's code.
function launcherCopy(w, version, where) {
  const dir = path.join(w.root, where);
  fs.mkdirSync(dir, { recursive: true });
  fs.cpSync(path.join(pkg, "src"), path.join(dir, "src"), { recursive: true });
  const manifest = JSON.parse(fs.readFileSync(path.join(pkg, "package.json"), "utf8"));
  fs.writeFileSync(path.join(dir, "package.json"), JSON.stringify({ ...manifest, version }));
  return dir;
}

test("routing: an older launcher hands upgrade to a newer active release; a newer launcher keeps it", { timeout: 60000 }, async (t) => {
  const echo = "console.log(JSON.stringify({ active: true, args: process.argv.slice(2), launcher: process.env.COM8_UPGRADE_LAUNCHER })); process.exit(7);\n";
  const newer = world(t, { active: "9.2.0", activeEntry: echo });
  const old = launcherCopy(newer, "9.1.5", "dist/com8-9.1.5");
  const handed = await run(newer, ["--check", "--future-flag"], { entry: path.join(old, "src/com8.mjs") });
  assert.equal(handed.status, 7, handed.out);
  assert.match(handed.stdout, /Using the active release's upgrade: COM8 9\.2\.0 is newer than this launcher \(9\.1\.5\)/);
  const echoed = JSON.parse(handed.stdout.trim().split("\n").at(-1));
  assert.deepEqual(echoed, { active: true, args: ["upgrade", "--check", "--future-flag"], launcher: old });

  const older = world(t, { active: "9.1.0" });
  const fresh = launcherCopy(older, "9.1.5", "dist/com8-9.1.5");
  const fixture = await origin(t, { releases: good() });
  const kept = await run(older, ["--check"], { entry: path.join(fresh, "src/com8.mjs"), env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(kept.status, 0, kept.out);
  assert.doesNotMatch(kept.out, /ACTIVE-RAN/);
  assert.match(kept.stdout, /^launcher: +9\.1\.5 \(release, /m);
  assert.match(kept.stdout, /^active: +9\.1\.0 /m);
});

test("a Homebrew com8 is upgraded around and told how to follow", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const cellar = path.join(w.root, "brew/Cellar/com8/9.1.5");
  const libexec = launcherCopy(w, "9.1.5", "brew/Cellar/com8/9.1.5/libexec");
  fs.mkdirSync(path.join(cellar, "bin"));
  fs.writeFileSync(path.join(cellar, "bin/com8"), `#!/bin/sh\nexec node "${libexec}/src/com8.mjs" "$@"\n`, { mode: 0o755 });
  fs.mkdirSync(path.join(w.root, "brew/bin"));
  fs.symlinkSync("../Cellar/com8/9.1.5/bin/com8", path.join(w.root, "brew/bin/com8"));
  const fixture = await origin(t, { releases: good() });
  // Started through Homebrew's launcher.
  const result = await run(w, [], { entry: path.join(libexec, "src/com8.mjs"), env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(result.status, 0, result.out);
  assert.equal(w.active(), path.join(w.data, "9.2.0-fixture"));
  assert.match(result.stdout, /Homebrew's com8 9\.1\.5 \(.*\/brew\/Cellar\/com8\/9\.1\.5\/bin\/com8\) stays at 9\.1\.5 until Homebrew upgrades it/);
  assert.match(result.stdout, /HOMEBREW_NO_INSTALL_CLEANUP=1 brew upgrade nonlocally\/tap\/com8/);
  assert.ok(result.stdout.includes(`run setup and update\nby the active release's full path (a copy before 0.7.1 puts its own release back; from 0.7.1 on it refuses):\n  ${path.join(w.data, "bin/com8")} update`), result.stdout);
  // A Homebrew com8 on PATH is named even when another launcher ran the upgrade.
  const onPath = { PATH: [path.join(w.root, "brew/bin"), w.env.PATH].join(path.delimiter), COM8_UPGRADE_TEST_ORIGIN: fixture.url };
  const check = await run(w, ["--check"], { env: onPath });
  assert.equal(check.status, 0, check.out);
  assert.match(check.stdout, /^copy: +9\.1\.5 \(Homebrew, .*\/brew\/bin\/com8\)$/m);
  const latest = await run(w, [], { env: onPath });
  assert.equal(latest.status, 0, latest.out);
  assert.match(latest.stdout, /already active and is the latest release/);
  assert.match(latest.stdout, /Homebrew's com8 9\.1\.5 .* stays at 9\.1\.5/);
});

function certificate(dir) {
  if (spawnSync("openssl", ["version"]).status !== 0) return null;
  fs.writeFileSync(path.join(dir, "cert.cnf"), [
    "[req]", "prompt = no", "distinguished_name = dn", "x509_extensions = ext",
    "[dn]", "CN = com8 upgrade fixture",
    "[ext]", "basicConstraints = critical, CA:TRUE", "keyUsage = critical, digitalSignature, keyCertSign",
    "subjectAltName = DNS:github.com, DNS:api.github.com, DNS:release-assets.githubusercontent.com, DNS:evil.example", ""].join("\n"));
  const made = spawnSync("openssl", ["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "2",
    "-keyout", path.join(dir, "key.pem"), "-out", path.join(dir, "cert.pem"), "-config", path.join(dir, "cert.cnf")], { encoding: "utf8" });
  assert.equal(made.status, 0, made.stderr);
  return { key: fs.readFileSync(path.join(dir, "key.pem")), cert: fs.readFileSync(path.join(dir, "cert.pem")), file: path.join(dir, "cert.pem") };
}

test("HTTPS_PROXY carries the real GitHub URLs; redirects leave GitHub's release hosts only by refusal", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const tlsFiles = certificate(w.root);
  if (!tlsFiles) return t.skip("UNQUALIFIED: openssl is not installed");
  const releases = good();
  let sumTarget = null;
  const seen = [];
  const site = https.createServer({ key: tlsFiles.key, cert: tlsFiles.cert }, (req, res) => {
    const where = `${req.headers.host}${req.url}`;
    seen.push(where);
    const send = (body) => { res.writeHead(200, { "content-length": body.length }); res.end(body); };
    if (where === "github.com/nonlocally/com8/releases/latest") {
      res.writeHead(302, { location: "https://github.com/nonlocally/com8/releases/tag/v9.2.0" }); return res.end();
    }
    if (where === "github.com/nonlocally/com8/releases/download/v9.2.0/com8-9.2.0.tar.gz.sha256") {
      if (sumTarget) { res.writeHead(302, { location: sumTarget }); return res.end(); }
      return send(releases["9.2.0"].sum);
    }
    if (where === "github.com/nonlocally/com8/releases/download/v9.2.0/com8-9.2.0.tar.gz") {
      res.writeHead(302, { location: "https://release-assets.githubusercontent.com/fixture/com8-9.2.0.tar.gz?token=fixture" }); return res.end();
    }
    if (where === "release-assets.githubusercontent.com/fixture/com8-9.2.0.tar.gz?token=fixture") return send(releases["9.2.0"].archive);
    res.writeHead(404); res.end();
  });
  const sitePort = await listen(t, site);
  // A CONNECT proxy that sends every tunnel to the fixture site, whatever host it names.
  const tunnels = [];
  const proxy = net.createServer((client) => {
    let buffered = Buffer.alloc(0);
    const onData = (chunk) => {
      buffered = Buffer.concat([buffered, chunk]);
      const end = buffered.indexOf("\r\n\r\n");
      if (end < 0) return;
      client.off("data", onData);
      const [method, target] = buffered.subarray(0, end).toString("latin1").split("\r\n")[0].split(" ");
      if (method !== "CONNECT") return client.end("HTTP/1.1 405 Method Not Allowed\r\n\r\n");
      tunnels.push(target);
      const rest = buffered.subarray(end + 4);
      const upstream = net.connect(sitePort, "127.0.0.1", () => {
        client.write("HTTP/1.1 200 Connection Established\r\n\r\n");
        if (rest.length) upstream.write(rest);
        upstream.pipe(client);
        client.pipe(upstream);
      });
      for (const [one, other] of [[client, upstream], [upstream, client]]) {
        one.on("error", () => other.destroy());
        one.on("close", () => other.destroy());
      }
    };
    client.on("data", onData);
  });
  const proxyPort = await listen(t, proxy);
  const env = { HTTPS_PROXY: `http://127.0.0.1:${proxyPort}`, NODE_EXTRA_CA_CERTS: tlsFiles.file };
  const result = await run(w, [], { env });
  assert.equal(result.status, 0, result.out);
  assert.equal(w.active(), path.join(w.data, "9.2.0-fixture"));
  assert.deepEqual(tunnels, ["github.com:443", "github.com:443", "github.com:443", "release-assets.githubusercontent.com:443"]);
  assert.deepEqual(seen, ["github.com/nonlocally/com8/releases/latest",
    "github.com/nonlocally/com8/releases/download/v9.2.0/com8-9.2.0.tar.gz.sha256",
    "github.com/nonlocally/com8/releases/download/v9.2.0/com8-9.2.0.tar.gz",
    "release-assets.githubusercontent.com/fixture/com8-9.2.0.tar.gz?token=fixture"]);
  assert.equal(w.lookups(), "");

  const settled = snapshot(w.data);
  for (const target of ["https://evil.example/com8-9.2.0.tar.gz.sha256", "http://release-assets.githubusercontent.com/x"]) {
    sumTarget = target;
    tunnels.length = 0;
    const redirected = await run(w, ["--version", "9.2.0", "--reinstall"], { env });
    assert.equal(redirected.status, 1, redirected.out);
    assert.match(redirected.stderr, /refusing to fetch from \S+: COM8 upgrade only downloads from GitHub's release hosts/);
    assert.deepEqual(tunnels, ["github.com:443"]);
    assert.equal(snapshot(w.data), settled);
    assert.equal(w.calls().length, 1, "an update ran after a refused redirect");
    assert.deepEqual(fs.readdirSync(w.tmp), []);
  }
});

// ---- review 1 ----

test("I1: the launcher runs through bash, so a noexec temporary folder still works", { timeout: 60000 }, async (t) => {
  // A launcher without its exec bit stands in for a noexec mount: neither can be executed directly.
  const w = world(t);
  const fixture = await origin(t, { releases: { "9.2.0": release("9.2.0", { launcherMode: 0o644, key: "-noexec" }) } });
  const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
  assert.equal(result.status, 0, result.out);
  assert.equal(w.active(), path.join(w.data, "9.2.0-fixture"));
  assert.deepEqual(w.calls().map((call) => [call.command, call.version]), [["update", "9.2.0"]]);
  assert.deepEqual(fs.readdirSync(w.tmp), []);
});

test("I1: an update that never starts says nothing was changed", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const fixture = await origin(t, { releases: good() });
  const before = snapshot(w.data);
  // No bash on PATH: the new release's launcher cannot start.
  const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url, PATH: w.bin } });
  assert.equal(result.status, 1, result.out);
  assert.match(result.stderr, /could not run COM8 9\.2\.0's update: .*ENOENT.*\. Nothing was changed/);
  assertUnchanged(w, before, result);
});

test("I2: a signal during extraction stops the upgrade before the update runs", { timeout: 120000 }, async (t) => {
  const w = world(t);
  const fixture = await origin(t, { releases: { "9.2.0": release("9.2.0", { bulk: 12000, key: "-slow" }) } });
  const before = snapshot(w.data);
  const extracting = () => fs.readdirSync(w.tmp).some((name) => fs.existsSync(path.join(w.tmp, name, "release", "com8-9.2.0")));
  const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url },
    started: (child) => waitFor(extracting).then(() => child.kill("SIGINT"), () => {}) });
  assert.equal(result.status, 130, result.out);
  assert.match(result.stdout, /verified com8-9\.2\.0\.tar\.gz/);
  assert.doesNotMatch(result.stdout, /running COM8 9\.2\.0's own update/);
  assertUnchanged(w, before, result);
});

test("M8: SIGINT, SIGTERM and SIGHUP during the download remove the temporary folder", { timeout: 120000 }, async (t) => {
  const w = world(t);
  const releases = good();
  const archivePath = "/nonlocally/com8/releases/download/v9.2.0/com8-9.2.0.tar.gz";
  // The archive response starts and then stalls.
  const fixture = await origin(t, { releases, routes: { [archivePath]: (req, res) => {
    res.writeHead(200, { "content-length": releases["9.2.0"].archive.length });
    res.write(releases["9.2.0"].archive.subarray(0, 64));
  } } });
  const before = snapshot(w.data);
  for (const [signal, code] of [["SIGINT", 130], ["SIGTERM", 143], ["SIGHUP", 129]]) {
    const seen = fixture.requests.length;
    const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url },
      started: (child) => waitFor(() => fixture.requests.slice(seen).includes(archivePath) && fs.readdirSync(w.tmp).length)
        .then(() => new Promise((resolve) => setTimeout(resolve, 100))).then(() => child.kill(signal), () => {}) });
    assert.deepEqual([result.status, result.signal], [code, null], `${signal}: ${result.out}`);
    assertUnchanged(w, before, result);
  }
});

test("M1/M3: hard links stay inside, and malformed archives are named as the archive's fault", { timeout: 120000 }, async (t) => {
  const w = world(t);
  fs.writeFileSync(path.join(w.root, "canary-secret"), "CANARY\n");
  const before = snapshot(w.data);
  const top = "com8-9.2.0";
  const cases = [
    // Each link stays inside on paper; together they climb to the test's folder.
    ["hardlink-chain", [{ name: `${top}/deep`, type: "dir" }, { name: `${top}/deep/up`, type: "symlink", linkname: ".." },
      { name: `${top}/c1`, type: "symlink", linkname: "deep/up/.." }, { name: `${top}/c2`, type: "symlink", linkname: "c1/.." },
      { name: `${top}/c3`, type: "symlink", linkname: "c2/.." }, { name: `${top}/c4`, type: "symlink", linkname: "c3/.." },
      { name: `${top}/stolen`, type: "hardlink", linkname: `${top}/c4/canary-secret` }],
      /archive hard link "com8-9\.2\.0\/stolen" does not name a file inside the release folder/],
    ["duplicate", [{ name: `${top}/README.md`, type: "file", data: "again" }], /archive entry "com8-9\.2\.0\/README\.md" appears twice/],
    ["hardlink-onto-link", [{ name: `${top}/node_modules/.bin/fixture`, type: "hardlink", linkname: `${top}/README.md` }],
      /archive entry "com8-9\.2\.0\/node_modules\/\.bin\/fixture" appears twice/],
  ];
  for (const [key, extra, message] of cases) {
    const fixture = await origin(t, { releases: { "9.2.0": release("9.2.0", { extra, key: `-${key}` }) } });
    const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
    assert.equal(result.status, 1, `${key}: ${result.out}`);
    assert.match(result.stderr, message, key);
    assert.doesNotMatch(result.stderr, /EEXIST|ENOENT/, key);
    assertUnchanged(w, before, result);
  }
  const empty = await origin(t, { releases: { "9.2.0": release("9.2.0", { onlyExtra: true, key: "-empty" }) } });
  const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: empty.url } });
  assert.equal(result.status, 1, result.out);
  assert.match(result.stderr, /the archive has no com8-9\.2\.0\/ folder/);
  assertUnchanged(w, before, result);
});

test("M2: hard-link copies count toward the unpacked limit", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const top = "com8-9.2.0";
  const big = "x".repeat(1024 * 1024);
  const { archive } = release("9.2.0", { key: "-amplify", extra: [{ name: `${top}/big`, type: "file", data: big },
    { name: `${top}/h1`, type: "hardlink", linkname: `${top}/big` }, { name: `${top}/h2`, type: "hardlink", linkname: `${top}/big` }] });
  const file = path.join(w.root, "amplify.tar.gz");
  fs.writeFileSync(file, archive);
  // Extract in a child under the test's private home, with a small limit.
  const extract = (limit) => {
    const into = fs.mkdtempSync(path.join(w.root, "into-"));
    const script = `import { extractRelease } from ${JSON.stringify(pathToFileURL(path.join(pkg, "src/upgrade.mjs")).href)};
try { extractRelease(process.argv[1], process.argv[2], "${top}", { limit: Number(process.argv[3]) }); console.log("ACCEPTED"); }
catch (error) { console.log("REFUSED " + error.message); }`;
    const result = spawnSync(process.execPath, ["--input-type=module", "-e", script, file, into, String(limit)], { env: w.env, encoding: "utf8" });
    return { out: result.stdout.trim() + result.stderr, into };
  };
  const tight = extract(2.5 * 1024 * 1024);
  assert.match(tight.out, /^REFUSED the archive unpacks to more than 2621440 bytes/);
  assert.equal(fs.existsSync(path.join(tight.into, top, "h2")), false, "the copy past the limit was written");
  assert.equal(extract(8 * 1024 * 1024).out, "ACCEPTED");
});

test("M4: a full disk during the download is a local error, not a network one", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const fixture = await origin(t, { releases: good() });
  const before = snapshot(w.data);
  const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url, COM8_TEST_DISK_FULL: "1" } });
  assert.equal(result.status, 1, result.out);
  assert.match(result.stderr, /could not write the download to .*com8-9\.2\.0\.tar\.gz: ENOSPC: no space left on device/);
  assert.doesNotMatch(result.stderr, /network error/);
  assert.match(result.stderr, /Nothing was changed/);
  assertUnchanged(w, before, result);
});

test("M5: a com8 from an extracted archive on PATH is named with the full-path rule", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const archived = path.join(w.root, "opt/com8-9.1.5");
  fs.mkdirSync(path.join(archived, "bin"), { recursive: true });
  fs.mkdirSync(path.join(archived, "src"));
  fs.writeFileSync(path.join(archived, "package.json"), JSON.stringify({ version: "9.1.5" }));
  fs.writeFileSync(path.join(archived, "src/com8.mjs"), "console.log('ARCHIVE-COPY-RAN');\n");
  fs.writeFileSync(path.join(archived, "bin/com8"), '#!/usr/bin/env bash\nexec node "$(dirname "$0")/../src/com8.mjs" "$@"\n', { mode: 0o755 });
  fs.mkdirSync(path.join(w.root, "sysbin"));
  fs.symlinkSync("../opt/com8-9.1.5/bin/com8", path.join(w.root, "sysbin/com8"));
  const fixture = await origin(t, { releases: good() });
  const env = { PATH: [path.join(w.root, "sysbin"), w.env.PATH].join(path.delimiter), COM8_UPGRADE_TEST_ORIGIN: fixture.url };
  const check = await run(w, ["--check"], { env });
  assert.equal(check.status, 0, check.out);
  assert.match(check.stdout, /^copy: +9\.1\.5 \(release archive, .*\/sysbin\/com8\)$/m);
  const result = await run(w, [], { env });
  assert.equal(result.status, 0, result.out);
  assert.match(result.stdout, /COM8 9\.1\.5 from a release archive \(.*\/sysbin\/com8\) stays at 9\.1\.5/);
  assert.ok(result.stdout.includes(`by the active release's full path (a copy before 0.7.1 puts its own release back; from 0.7.1 on it refuses):\n  ${path.join(w.data, "bin/com8")} update`), result.stdout);
});

test("M7: client and service flags pass through unchanged and none are added", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const fixture = await origin(t, { releases: good() });
  for (const flags of [[], ["--claude"], ["--no-clients", "--no-service"]]) {
    const result = await run(w, ["--dry-run", ...flags], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url } });
    assert.equal(result.status, 0, result.out);
    assert.deepEqual(w.calls().at(-1).args, [...flags, "--dry-run"]);
  }
});

test("N5: links in a release survive setup and the removal of the folder it came from", { timeout: 120000 }, async (t) => {
  // com8 upgrade deletes the extracted archive right after its update; the installed copy must not point into it.
  const w = world(t);
  const data = path.join(w.root, "fresh-data");
  const source = path.join(w.root, "extracted/com8-9.3.0");
  fs.cpSync(path.join(pkg, "src"), path.join(source, "src"), { recursive: true });
  fs.writeFileSync(path.join(source, "package.json"), JSON.stringify({ name: "@aadarwal/communicate", version: "9.3.0",
    type: "module", dependencies: { "fixture-dep": "1.0.0" } }));
  fs.writeFileSync(path.join(source, "LICENSE"), "MIT fixture\n");
  fs.mkdirSync(path.join(source, "vendor/fixture"), { recursive: true });
  fs.writeFileSync(path.join(source, "vendor/release.json"), JSON.stringify({ schema: 1, version: "9.3.0", files: {}, packageFiles: {} }));
  fs.writeFileSync(path.join(source, "vendor/fixture/target.txt"), "linked\n");
  fs.symlinkSync("target.txt", path.join(source, "vendor/fixture/link.txt"));
  fs.symlinkSync("../release.json", path.join(source, "vendor/fixture/manifest.json"));
  // A dependency with its own relative link: copied by copyRuntimeDependencies.
  const dep = path.join(source, "node_modules/fixture-dep");
  fs.mkdirSync(dep, { recursive: true });
  fs.writeFileSync(path.join(dep, "package.json"), JSON.stringify({ name: "fixture-dep", version: "1.0.0" }));
  fs.writeFileSync(path.join(dep, "index.js"), "export default 1;\n");
  fs.symlinkSync("index.js", path.join(dep, "alias.js"));
  const env = { ...w.env, COMMUNICATE_DATA: data };
  const setup = spawnSync(process.execPath, [path.join(source, "src/com8.mjs"), "setup", "--no-clients"], { env, encoding: "utf8" });
  assert.equal(setup.status, 0, setup.stdout + setup.stderr);
  const installed = fs.realpathSync(path.join(data, "current"));
  assert.match(path.basename(installed), /^9\.3\.0-/);
  fs.rmSync(path.join(w.root, "extracted"), { recursive: true });
  assert.equal(fs.readlinkSync(path.join(installed, "vendor/fixture/link.txt")), "target.txt");
  assert.equal(fs.readlinkSync(path.join(installed, "vendor/fixture/manifest.json")), "../release.json");
  assert.equal(fs.readFileSync(path.join(installed, "vendor/fixture/link.txt"), "utf8"), "linked\n");
  assert.equal(JSON.parse(fs.readFileSync(path.join(installed, "vendor/fixture/manifest.json"), "utf8")).version, "9.3.0");
  const alias = path.join(installed, "node_modules/fixture-dep/alias.js");
  assert.equal(fs.readFileSync(alias, "utf8"), "export default 1;\n");
  assert.equal(w.lookups(), "");
});

test("D1: a signal to com8 upgrade alone while the update runs does not undo a completed upgrade", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const fixture = await origin(t, { releases: good() });
  const result = await run(w, [], { env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url, COM8_FIXTURE_UPDATE_SLEEP: "1500" },
    started: (child) => waitFor(() => w.calls().length).then(() => child.kill("SIGTERM"), () => {}) });
  assert.deepEqual([result.status, result.signal], [0, null], result.out);
  assert.equal(w.active(), path.join(w.data, "9.2.0-fixture"));
  assert.match(result.stdout, /COM8 upgraded: 9\.1\.0 -> 9\.2\.0/);
  assert.match(result.stdout, /SIGTERM arrived while COM8 9\.2\.0's update ran; the update finished, so the upgrade stands/);
  assert.deepEqual(fs.readdirSync(w.tmp), []);
});

test("D1: Ctrl-C to the whole job while the update runs is reported with the doctor hint", { timeout: 60000 }, async (t) => {
  const w = world(t);
  const fixture = await origin(t, { releases: good() });
  const before = snapshot(w.data);
  const result = await run(w, [], { group: true, env: { COM8_UPGRADE_TEST_ORIGIN: fixture.url, COM8_FIXTURE_UPDATE_SLEEP: "5000" },
    started: (child) => waitFor(() => w.calls().length).then(() => process.kill(-child.pid, "SIGINT"), () => {}) });
  assert.deepEqual([result.status, result.signal], [130, null], result.out);
  assert.match(result.stderr, /com8: COM8 9\.2\.0's update was interrupted by SIGINT \(signal SIGINT\); its output above says what it restored\. Run com8 doctor/);
  // The fixture's update died before activating, so the installation is as it was.
  assert.equal(snapshot(w.data), before);
  assert.deepEqual(fs.readdirSync(w.tmp), []);
});
