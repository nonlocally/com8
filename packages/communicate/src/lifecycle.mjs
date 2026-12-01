// Installation mechanics only. Identity, mail and execution remain in the kernel.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import net from "node:net";
import { spawnSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";

export const home = () => process.env.HOME || os.homedir();
export const dataRoot = () => process.env.COMMUNICATE_DATA || path.join(home(), ".local/share/communicate");
export const stateRoot = () => process.env.COMM_STATE || path.join(process.env.XDG_STATE_HOME || path.join(home(), ".local/state"), "communicate");
export const currentLink = () => path.join(dataRoot(), "current");
export const ledgerPath = () => path.join(dataRoot(), "install.json");
export const readJson = (p, fallback = {}) => fs.existsSync(p) ? JSON.parse(fs.readFileSync(p, "utf8")) : fallback;
export const hash = (data) => createHash("sha256").update(data).digest("hex");
export function assertManagedPath(target, boundary = home()) {
  const base = path.resolve(boundary), absolute = path.resolve(target);
  // HOME may itself be a deliberately configured alias. Resolve that boundary
  // once; aliases inside it are not permission to modify their destinations.
  const realBase = fs.existsSync(base) ? fs.realpathSync(base) : base;
  const mapped = absolute === base || absolute.startsWith(base + path.sep)
    ? path.join(realBase, path.relative(base, absolute)) : absolute;
  let current = path.parse(mapped).root;
  const components = mapped.slice(current.length).split(path.sep).filter(Boolean);
  for (let i = 0; i < components.length; i++) {
    current = path.join(current, components[i]);
    let stat;
    try { stat = fs.lstatSync(current); } catch (e) { if (e.code === "ENOENT") continue; throw e; }
    if (stat.isSymbolicLink()) {
      // macOS /tmp and /var are root-owned platform aliases, above user roots.
      if (i !== components.length - 1 && stat.uid === 0 &&
          !(current === realBase || current.startsWith(realBase + path.sep))) {
        current = fs.realpathSync(current); continue;
      }
      throw new Error(`Refusing symlinked managed path: ${current}`);
    }
    if (stat.uid !== process.getuid() && (stat.uid !== 0 || i === components.length - 1))
      throw new Error(`Managed path is not owned by this user: ${current}`);
  }
  return mapped;
}
export function writeJson(p, value) {
  assertManagedPath(p);
  fs.mkdirSync(path.dirname(p), { recursive: true, mode: 0o700 });
  const staging = fs.mkdtempSync(path.join(path.dirname(p), ".com8-write-"));
  try {
    const tmp = path.join(staging, "value");
    fs.writeFileSync(tmp, JSON.stringify(value, null, 2) + "\n", { mode: 0o600, flag: "wx" });
    fs.renameSync(tmp, p);
  } finally { fs.rmSync(staging, { recursive: true, force: true }); }
}
export function linkTarget(link = currentLink()) {
  try { return path.resolve(path.dirname(link), fs.readlinkSync(link)); }
  catch (error) { if (error.code === "ENOENT") return null; throw new Error(`Refusing non-symlink installation pointer: ${link}`); }
}
export function switchCurrent(target) {
  assertManagedPath(dataRoot());
  const tmp = currentLink() + `.tmp-${process.pid}`;
  fs.rmSync(tmp, { force: true });
  if (target === null) { fs.rmSync(currentLink(), { force: true }); return; }
  fs.symlinkSync(target, tmp);
  fs.renameSync(tmp, currentLink());
}
export function installLockStatus() {
  const lock = path.join(dataRoot(), "install.lock");
  let stat;
  try { stat = fs.lstatSync(lock); } catch (error) { if (error.code === "ENOENT") return null; throw error; }
  assertManagedPath(lock);
  if (!stat.isDirectory()) throw new Error(`Installation lock is not a directory: ${lock}`);
  let owner = {};
  try { owner = readJson(path.join(lock, "owner.json")); } catch {}
  let rawPid = owner.pid;
  if (rawPid === undefined) try { rawPid = fs.readFileSync(path.join(lock, "pid"), "utf8").trim(); } catch {}
  const pid = /^\d+$/.test(String(rawPid)) && Number(rawPid) > 0 ? Number(rawPid) : null;
  let status = "owner unknown";
  if (pid) {
    try { process.kill(pid, 0); status = "PID exists (may have been reused)"; }
    catch (error) { status = error.code === "ESRCH" ? "PID is not running" : "PID cannot be inspected"; }
  }
  return { path: lock, pid, status, started: owner.started || null, host: owner.host || null,
    recovery: "Confirm no installer is running, then rename this exact lock directory out of the way and retry. Existing locks are never removed automatically." };
}
export async function withInstallLock(action) {
  assertManagedPath(dataRoot());
  fs.mkdirSync(dataRoot(), { recursive: true, mode: 0o700 });
  fs.chmodSync(dataRoot(), 0o700);
  const lock = path.join(dataRoot(), "install.lock");
  try { fs.mkdirSync(lock, { mode: 0o700 }); }
  catch (error) {
    if (error.code !== "EEXIST") throw error;
    const owner = installLockStatus();
    throw new Error(`Installation is locked: ${lock} (pid=${owner?.pid ?? "unknown"}, ${owner?.status || "owner unknown"}; started=${owner?.started || "unrecorded"}). ${owner?.recovery || "Inspect the lock before retrying."}`);
  }
  const identity = fs.statSync(lock);
  const owner = { pid: process.pid, started: new Date().toISOString(), host: os.hostname(), token: randomUUID() };
  let recorded = false;
  try {
    fs.writeFileSync(path.join(lock, "owner.json"), JSON.stringify(owner) + "\n", { mode: 0o600, flag: "wx" });
    recorded = true;
    fs.writeFileSync(path.join(lock, "pid"), String(process.pid), { mode: 0o600, flag: "wx" });
    return await action();
  } finally {
    // If an operator moved a live lock, do not delete a replacement installer's
    // lock at the same path. A killed process leaves its owner record intact.
    let current;
    try { current = fs.lstatSync(lock); } catch (error) { if (error.code !== "ENOENT") throw error; }
    if (current && !current.isSymbolicLink() && current.dev === identity.dev && current.ino === identity.ino &&
        (!recorded || readJson(path.join(lock, "owner.json")).token === owner.token)) fs.rmSync(lock, { recursive: true });
  }
}
export function executable(name) {
  if (name.includes(path.sep)) return name;
  for (const dir of (process.env.PATH || "").split(path.delimiter)) {
    const candidate = path.join(dir, name);
    try { fs.accessSync(candidate, fs.constants.X_OK); return candidate; } catch {}
  }
  return null;
}
export function python() {
  const candidate = executable(process.env.COM8_PYTHON || "python3");
  if (!candidate || spawnSync(candidate, ["-B", "-c", "import sys; assert sys.version_info >= (3,9)"], { stdio: "ignore", timeout: 10000 }).status !== 0)
    throw new Error("COM8 requires Python 3.9 or later; set COM8_PYTHON to its executable");
  return candidate;
}
const xml = (s) => String(s).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const unit = (s) => '"' + String(s).replaceAll("\\", "\\\\").replaceAll('"', '\\"').replaceAll("%", "%%").replaceAll("\n", "\\n") + '"';
const INHERITABLE = ["PATH", "COM8_SOCK_DIR", "COM8_SESSIONS_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "COM8_TMUX_SOCKET"];
const canonical = (p) => {
  let existing = path.resolve(p), tail = [];
  while (!fs.existsSync(existing)) { tail.unshift(path.basename(existing)); existing = path.dirname(existing); }
  return path.join(fs.realpathSync(existing), ...tail);
};
function serviceScope() {
  // os.homedir() honors $HOME; userInfo() reads the actual account database.
  const accountHome = canonical(os.userInfo().homedir);
  const scope = { home: canonical(home()), data: canonical(dataRoot()), state: canonical(stateRoot()) };
  const standard = scope.home === accountHome && scope.data === path.join(accountHome, ".local/share/communicate") &&
    scope.state === path.join(accountHome, ".local/state/communicate");
  return { ...scope, standard, suffix: standard ? "" : hash(JSON.stringify(scope)).slice(0, 12) };
}
export function serviceDefinition(platform, py, device, options = {}) {
  const daemon = path.join(currentLink(), "vendor/lib/com8.py");
  const scope = serviceScope();
  let vars = { HOME: home(), COMM_STATE: stateRoot(), COM8_SELF: device,
    PATH: [...new Set([path.dirname(py), "/opt/homebrew/bin", "/usr/local/bin", path.join(home(), ".local/bin"), "/usr/bin", "/bin", "/usr/sbin", "/sbin"])].join(path.delimiter) };
  for (const name of INHERITABLE) if (options.environment?.[name] !== undefined) vars[name] = options.environment[name];
  for (const name of options.inherit || []) {
    if (!INHERITABLE.includes(name)) throw new Error(`Unsupported inherited service variable: ${name}`);
    if (process.env[name] === undefined) throw new Error(`Cannot inherit unset service variable: ${name}`);
    vars[name] = process.env[name];
  }
  // Flag order and replaying a saved environment must not change service bytes
  // or restart an unchanged daemon. Resolve values first, then order them once.
  vars = Object.fromEntries(Object.keys(vars).sort().map((name) => [name, vars[name]]));
  const macLabel = "com.communicate.com8" + (scope.suffix ? "." + scope.suffix : "");
  const linuxLabel = "communicate-com8" + (scope.suffix ? "-" + scope.suffix : "") + ".service";
  if (platform === "darwin") return { platform, label: macLabel, scope, environment: vars, python: py,
    path: path.join(home(), "Library/LaunchAgents", macLabel + ".plist"),
    content: `<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict>
<key>Label</key><string>${macLabel}</string>
<key>ProgramArguments</key><array><string>${xml(py)}</string><string>${xml(daemon)}</string><string>daemon</string></array>
<key>EnvironmentVariables</key><dict>${Object.entries(vars).map(([k,v]) => `<key>${xml(k)}</key><string>${xml(v)}</string>`).join("")}</dict>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>ProcessType</key><string>Interactive</string>
<key>StandardOutPath</key><string>${xml(path.join(stateRoot(), "com8/launchd.log"))}</string>
<key>StandardErrorPath</key><string>${xml(path.join(stateRoot(), "com8/launchd.log"))}</string>
</dict></plist>\n` };
  if (platform === "linux") return { platform, label: linuxLabel, scope, environment: vars, python: py,
    path: path.join(process.env.XDG_CONFIG_HOME || path.join(home(), ".config"), "systemd/user", linuxLabel),
    content: `[Unit]\nDescription=COM8 durable agent identities\n[Service]\nExecStart=${unit(py)} ${unit(daemon)} daemon\n${Object.entries(vars).map(([k,v]) => `Environment=${unit(k + "=" + v)}`).join("\n")}\nRestart=always\nRestartSec=2\n[Install]\nWantedBy=default.target\n` };
  throw new Error("Persistent services are supported on macOS and Linux only");
}
function serviceRun(command, args, allowFailure = false) {
  const result = spawnSync(command, args, { encoding: "utf8", timeout: 30000 });
  if (!allowFailure && (result.error || result.status !== 0))
    throw new Error(`${command} ${args.join(" ")} failed: ${(result.stderr || result.error?.message || "").trim()}`);
}
function serviceState(definition) {
  const expected = serviceDefinition(definition.platform, definition.python || "python3", "scope-check");
  if (definition.label !== expected.label || canonical(definition.path) !== canonical(expected.path))
    throw new Error("Service ownership belongs to another HOME/state scope; refusing service-manager action");
  assertManagedPath(definition.path);
  const result = definition.platform === "darwin"
    ? spawnSync("launchctl", ["print", `gui/${process.getuid()}/${definition.label}`], { encoding: "utf8", timeout: 10000, stdio: ["ignore", "pipe", "pipe"] })
    : spawnSync("systemctl", ["--user", "show", definition.label, "--property=FragmentPath", "--property=ActiveState", "--property=UnitFileState"], { encoding: "utf8", timeout: 10000, stdio: ["ignore", "pipe", "pipe"] });
  if (result.error) throw new Error(`Could not inspect service ownership: ${result.error.message}`);
  if (result.status !== 0) {
    if (/could not find service|not found|not loaded|does not exist/i.test((result.stderr || "") + (result.stdout || ""))) return { active: false, enabled: false };
    throw new Error(`Could not verify service ownership: ${(result.stderr || result.stdout || "unknown manager error").trim()}`);
  }
  const activePath = definition.platform === "darwin"
    ? result.stdout.match(/^\s*path = (.+)$/m)?.[1]?.trim()
    : result.stdout.match(/^FragmentPath=(.*)$/m)?.[1]?.trim();
  const activeState = result.stdout.match(/^ActiveState=(.*)$/m)?.[1];
  const unitFileState = definition.platform === "linux" ? result.stdout.match(/^UnitFileState=(.*)$/m)?.[1] : undefined;
  if (!activePath && definition.platform === "linux") {
    // systemd can describe an absent unit successfully. Only its explicit
    // inactive/failed, non-enabled state proves there is no job to own/stop.
    if (/^(inactive|failed)$/.test(activeState || "") && /^(|disabled|not-found)$/.test(unitFileState ?? ""))
      return { active: false, enabled: false };
    throw new Error("Could not verify service ownership: systemd reported no FragmentPath for an active, enabled or unknown unit");
  }
  if (!activePath || canonical(activePath) !== canonical(definition.path))
    throw new Error(`Refusing to replace a loaded service from another/unknown unit: ${activePath || definition.label}`);
  const running = definition.platform === "darwin" || !/^(inactive|failed)$/.test(activeState || "");
  if (definition.platform === "linux" && !unitFileState)
    throw new Error("Could not verify service enablement: UnitFileState was not reported");
  return { active: running, enabled: definition.platform === "darwin" ? running : /^(enabled|enabled-runtime)$/.test(unitFileState), unitFileState, path: activePath };
}
export function unloadService(definition) {
  const status = serviceState(definition);
  if (definition.platform === "darwin") {
    if (status.active) serviceRun("launchctl", ["bootout", `gui/${process.getuid()}/${definition.label}`]);
  } else if (status.active || status.enabled) serviceRun("systemctl", ["--user", "disable", ...(status.unitFileState === "enabled-runtime" ? ["--runtime"] : []), "--now", definition.label]);
  // launchd can accept bootout before the job disappears from its domain.
  // Poll only inspection, checking the owned path every time; a successful
  // stop command alone is not permission to remove the unit or its ledger.
  const deadline = performance.now() + 3000;
  const sleeper = new Int32Array(new SharedArrayBuffer(4));
  for (;;) {
    const after = serviceState(definition);
    if (!after.active && !after.enabled) return;
    const remaining = deadline - performance.now();
    if (remaining <= 0)
      throw new Error("Service manager did not stop and disable the owned service; ownership retained");
    Atomics.wait(sleeper, 0, 0, Math.min(100, remaining));
  }
}
export function loadService(definition, activation = { active: true, enabled: true }) {
  serviceState(definition); // A colliding manager label is never ours to replace.
  if (definition.platform === "darwin") {
    if (activation.active !== false) serviceRun("launchctl", ["bootstrap", `gui/${process.getuid()}`, definition.path]);
  } else {
    serviceRun("systemctl", ["--user", "daemon-reload"]);
    // Starting and enabling are independent. An original manually started
    // service must not gain autostart, nor should an enabled idle one start.
    if (activation.enabled !== false)
      serviceRun("systemctl", ["--user", "enable", ...(activation.unitFileState === "enabled-runtime" ? ["--runtime"] : []), definition.label]);
    if (activation.active !== false) serviceRun("systemctl", ["--user", "start", definition.label]);
  }
}
export function daemonRequest(op = "status", timeout = 3000, serviceControl = false) {
  // A diagnosis never autostarts services. Preserve control authentication.
  if (serviceControl) {
    for (const name of ["com8", "com8/control.token", "com8/com8.sock"])
      assertManagedPath(path.join(stateRoot(), name));
  }
  return new Promise((resolve) => {
    const root = path.join(stateRoot(), "com8");
    const request = { op };
    const token = path.join(root, "control.token");
    if (fs.existsSync(token)) request.auth = fs.readFileSync(token, "utf8").trim();
    const socket = net.createConnection((!serviceControl && process.env.COM8_SOCK) || path.join(root, "com8.sock"));
    let text = "", done = false;
    const finish = (value) => { if (!done) { done = true; clearTimeout(timer); socket.destroy(); resolve(value); } };
    const timer = setTimeout(() => finish(null), timeout);
    socket.on("error", () => finish(null));
    socket.on("connect", () => socket.end(JSON.stringify(request) + "\n"));
    socket.on("data", (data) => {
      text += data;
      if (text.length > 8 * 1024 * 1024) return finish(null);
      if (text.includes("\n")) { try { finish(JSON.parse(text.split("\n")[0])); } catch { finish(null); } }
    });
    socket.on("end", () => finish(null));
  });
}
// How long an update waits for the daemon it stopped to exit.
export const STOP_WAIT_MS = 20000;
// What tells a pid's process from any later one given the same pid, while it runs: { start, uid, command }. null once
// it has exited, a zombie included (an exited process not yet reaped holds no socket or lock); false when it cannot be
// read here.
export function processIdentity(pid) {
  if (!Number.isInteger(pid) || pid <= 1) return null;
  if (fs.existsSync("/proc/self/stat")) {
    // Linux: the kernel's own record. starttime is field 22, counted in clock ticks after boot; the command name before
    // it may hold spaces.
    try {
      const stat = fs.readFileSync(`/proc/${pid}/stat`, "latin1");
      const fields = stat.slice(stat.lastIndexOf(")") + 1).trim().split(/\s+/);
      if (fields[0] === "Z") return null;
      const uid = fs.statSync(`/proc/${pid}`).uid;
      const command = fs.readFileSync(`/proc/${pid}/cmdline`, "utf8").replaceAll("\0", " ").trim();
      return fields[19] ? { start: fields[19], uid, command } : false;
    } catch (error) { return ["ENOENT", "ESRCH"].includes(error.code) ? null : false; }
  }
  // Elsewhere ps: -ww so that no command is cut short, the C locale for one start format ("Tue Dec  1 05:45:36 2026").
  const ps = spawnSync("ps", ["-ww", "-o", "stat=,uid=,lstart=,command=", "-p", String(pid)],
    { encoding: "utf8", timeout: 5000, env: { ...process.env, LC_ALL: "C" } });
  if (ps.error) return false;
  const fields = (ps.stdout || "").trim().split(/\s+/);
  if (ps.status !== 0 || !fields[0]) return null;
  if (fields.length < 7 || !/^\d+$/.test(fields[1])) return false;
  if (fields[0].startsWith("Z")) return null;
  return { start: fields.slice(2, 7).join(" "), uid: Number(fields[1]), command: fields.slice(7).join(" ") };
}
// A pid with the start of its process, if that process is a COM8 one of this user: what an update waits on.
function daemonIdentity(pid) {
  const identity = processIdentity(pid);
  return identity && identity.uid === process.getuid() && identity.command.includes("com8") ? { pid, start: identity.start } : null;
}
// Still the same process: not yet exited, and not replaced by a later one given its pid. Unreadable counts as running.
export function stillRunning({ pid, start }) {
  const now = processIdentity(pid);
  return now === false || (now !== null && now.start === start);
}
function filedPid() {
  try { return Number.parseInt(fs.readFileSync(path.join(stateRoot(), "com8/daemon.pid"), "utf8").trim(), 10); }
  catch { return null; }
}
// A daemon answers `stop` before it shuts down and holds its lock until it exits; a successor started before then
// refuses to double-bind. Wait for each stopped daemon's process to exit and for the socket to stop answering. Once
// they have exited, a daemon that still answers is another one: that is said at once. Nothing is signalled from here.
async function waitForStoppedDaemon(daemons, limitMs) {
  const deadline = Date.now() + limitMs, sock = path.join(stateRoot(), "com8/com8.sock");
  const log = path.join(stateRoot(), "com8/daemon.log"), seconds = limitMs / 1000;
  for (;;) {
    const running = daemons.filter(stillRunning);
    const status = running.length ? null : await daemonRequest("status", 3000, true);
    if (!running.length && !status) return;
    const other = Number.isInteger(status?.self?.pid) ? ` (pid ${status.self.pid})` : "";
    if (!running.length && daemons.length)
      throw new Error(`Another COM8 daemon${other} answers at ${sock} now that the one that was stopped (pid ${daemons.map((d) => d.pid).join(", ")}) has exited; it may belong to another service. Nothing was signalled: stop it, then run this again.`);
    if (Date.now() >= deadline) {
      throw new Error(running.length
        ? `The COM8 daemon (pid ${running.map((d) => d.pid).join(", ")}) was asked to stop and has not exited after ${seconds}s; nothing was signalled. Its log: ${log}`
        : `The COM8 daemon's control socket ${sock} still answers${other} after ${seconds}s; nothing was signalled. Its log: ${log}`);
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
}
function writeService(file, data, mode = 0o600) {
  assertManagedPath(file);
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const staging = fs.mkdtempSync(path.join(path.dirname(file), ".com8-unit-"));
  try {
    const tmp = path.join(staging, "unit");
    fs.writeFileSync(tmp, data, { mode, flag: "wx" });
    fs.renameSync(tmp, file);
  } finally { fs.rmSync(staging, { recursive: true, force: true }); }
}
function originalService(record) {
  if (Object.hasOwn(record || {}, "original")) return record.original;
  // Older installer records had one backup. Preserve that available lineage;
  // never replace it with another copy of COM8's own generated unit.
  if (record?.backup) {
    assertManagedPath(record.backup);
    return { backup: record.backup, hash: hash(fs.readFileSync(record.backup)), mode: 0o600, active: true };
  }
  return undefined;
}
function originalBytes(original) {
  if (!original) return null;
  assertManagedPath(original.backup);
  const bytes = fs.readFileSync(original.backup);
  if (hash(bytes) !== original.hash) throw new Error("Original service backup changed; refusing service mutation");
  return bytes;
}
export async function installService(dry = false, beforeRestore = () => {}, priorRecord = null, options = {}) {
  const py = python();
  assertManagedPath(stateRoot());
  const incumbent = dry ? null : await daemonRequest("status", 3000, true);
  // Who answered, and who the pid file names, while they run: later, either pid could name another process.
  const incumbentDaemon = dry ? null : daemonIdentity(incumbent?.self?.pid);
  const filedDaemon = dry ? null : daemonIdentity(filedPid());
  const device = process.env.COM8_SELF || incumbent?.self?.device || os.hostname().split(".")[0].toLowerCase();
  const definition = serviceDefinition(process.platform, py, device, { ...options, environment: priorRecord?.environment });
  assertManagedPath(definition.path);
  const receipt = { label: definition.label, scope: definition.scope, path: definition.path, python: py, environment: definition.environment };
  if (dry) { console.log(`[dry-run] would verify/update service ${JSON.stringify(receipt)}`); return null; }
  const active = serviceState(definition); // Inspect BEFORE bootout/stop or writes.
  if (priorRecord && (priorRecord.path !== definition.path || priorRecord.label !== definition.label))
    throw new Error("Recorded service belongs to another HOME/state scope; migrate it explicitly");
  if (priorRecord && fs.existsSync(definition.path) && hash(fs.readFileSync(definition.path)) !== priorRecord.hash)
    throw new Error("Service unit changed outside this installation; refusing to overwrite it");
  let original = originalService(priorRecord);
  if (original !== undefined) originalBytes(original);
  const expectedSource = fs.realpathSync(path.join(currentLink(), "vendor/lib/com8.py"));
  if (priorRecord && fs.existsSync(definition.path) && active.active && hash(definition.content) === priorRecord.hash && incumbent?.ok && incumbent.self?.source_file === expectedSource) {
    console.log(`daemon unchanged (release and unit unchanged): ${JSON.stringify(receipt)}`);
    return priorRecord;
  }
  fs.mkdirSync(path.join(stateRoot(), "com8"), { recursive: true, mode: 0o700 });
  fs.mkdirSync(path.dirname(definition.path), { recursive: true });
  const before = fs.existsSync(definition.path) ? fs.readFileSync(definition.path) : null;
  const beforeMode = before === null ? 0o600 : fs.statSync(definition.path).mode & 0o777;
  let backup = null;
  if (before !== null) {
    backup = path.join(dataRoot(), "service-backups", hash(before) + ".original");
    assertManagedPath(backup);
    fs.mkdirSync(path.dirname(backup), { recursive: true, mode: 0o700 });
    if (fs.existsSync(backup)) {
      if (hash(fs.readFileSync(backup)) !== hash(before)) throw new Error("Service backup collision");
    } else fs.writeFileSync(backup, before, { mode: 0o600, flag: "wx" });
  }
  if (original === undefined && before === null) original = null;
  else if (original === undefined) {
    original = { backup, hash: hash(before), mode: beforeMode, active: active.active, enabled: active.enabled, unitFileState: active.unitFileState };
  }
  unloadService(definition);
  const stopped = await daemonRequest("stop", 3000, true);
  // The daemon that answered status before, the one its pid file named, and the one that answered stop (an older one
  // does not say its pid there). The pid file counts only when a daemon answered: one that crashed leaves its pid file,
  // whose pid can since name any process.
  const stoppedDaemons = [];
  for (const daemon of [incumbentDaemon, incumbent || stopped ? filedDaemon : null, daemonIdentity(stopped?.pid)])
    if (daemon && !stoppedDaemons.some((d) => d.pid === daemon.pid && d.start === daemon.start)) stoppedDaemons.push(daemon);
  try {
    // Inside the try: a daemon that does not exit leaves the previous unit restored.
    await waitForStoppedDaemon(stoppedDaemons, options.stopWaitMs ?? STOP_WAIT_MS);
    writeService(definition.path, definition.content);
    loadService(definition);
    for (let i = 0; i < 50; i++) {
      const status = await daemonRequest("status", 3000, true);
      if (status?.ok && status.self?.source_file === expectedSource) {
        console.log(`managed service: ${JSON.stringify(receipt)}`);
        return { ...definition, hash: hash(definition.content), original, backup, previousActive: active.active, previousEnabled: active.enabled, previousUnitFileState: active.unitFileState, previousMode: beforeMode, state: stateRoot() };
      }
      await new Promise((r) => setTimeout(r, 200));
    }
    throw new Error("Service did not answer from the selected release; inspect its preserved logs and com8 doctor");
  } catch (error) {
    unloadService(definition);
    // The previous unit may itself use /current. Restore that pointer before
    // restarting it, otherwise a failed upgrade can relaunch the new payload.
    beforeRestore();
    if (before === null) fs.rmSync(definition.path, { force: true });
    else {
      writeService(definition.path, before, beforeMode);
      try { loadService(definition, active); }
      catch (restoreError) { throw new Error(`${error.message}; previous service also failed to restart: ${restoreError.message}`); }
    }
    throw error;
  }
}
export async function uninstallService(record, dry = false) {
  if (!record) return true;
  assertManagedPath(record.path);
  const before = fs.existsSync(record.path) ? fs.readFileSync(record.path) : null;
  if (before !== null && hash(before) !== record.hash) {
    console.log(`kept changed service definition: ${record.path}`); return false;
  }
  const original = originalService(record), originalData = originalBytes(original);
  if (dry) { console.log(`[dry-run] would stop owned service ${record.label} at ${record.path}; ${original ? "restore original unit" : "remove owned unit"}; preserve ${record.state}`); return true; }
  // A deleted unit file does not mean its manager job stopped. Verify the
  // recorded scope and loaded path before dropping ownership or restoring the
  // original unit, even when there is no file left on disk.
  const active = serviceState(record);
  unloadService(record);
  try {
    if (originalData === null) fs.rmSync(record.path, { force: true });
    else writeService(record.path, originalData, original.mode ?? 0o600);
    if (record.platform === "linux") serviceRun("systemctl", ["--user", "daemon-reload"]);
    if (original) loadService(record, original);
  } catch (error) {
    if (before !== null) {
      writeService(record.path, before);
      loadService(record, active);
    } else {
      // There was no unit available to reload. Keep the filesystem as found;
      // the caller retains the ledger and original backup for an explicit retry.
      fs.rmSync(record.path, { force: true });
      if (record.platform === "linux") serviceRun("systemctl", ["--user", "daemon-reload"]);
      throw new Error(`${error.message}; managed unit was already missing, so its prior job cannot be reloaded; ownership and original backup retained`);
    }
    throw error;
  }
  console.log(original ? `restored original service ${record.path}${original.active ? " and reloaded it" : " (previously inactive)"}` : `removed owned service ${record.path}`);
  return true;
}
