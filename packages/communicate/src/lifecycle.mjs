// Installation mechanics only. Identity, mail and execution remain in the kernel.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import net from "node:net";
import { spawnSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { kernelFile } from "./paths.mjs";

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
// An executable regular file (or a link to one); a folder with the name is not.
const isExecutableFile = (file) => { try { return fs.statSync(file).isFile() && (fs.accessSync(file, fs.constants.X_OK), true); } catch { return false; } };
export function executable(name) {
  if (name.includes(path.sep)) return name;
  for (const dir of (process.env.PATH || "").split(path.delimiter)) {
    const candidate = path.join(dir, name);
    if (isExecutableFile(candidate)) return candidate;
  }
  return null;
}
// The device name comes from the kernel's one resolver (lib/com8.py
// resolve_device), the same order `com8 start` uses: COM8_SELF, the installed
// service's recorded name (from this ledger), the name saved at an earlier
// start, the name an earlier daemon ran under, or the neutral default. Asked
// read-only, so a preview saves nothing. Never the hostname.
export const DEVICE_SOURCES = {
  explicit: "set by COM8_SELF", service: "kept from the installed service", running: "reported by the running daemon",
  saved: "saved at an earlier start", recorded: "kept from an earlier daemon", default: "new neutral default; set COM8_SELF to choose another" };
export function resolveDevice({ py, kernel = kernelFile } = {}) {
  const result = spawnSync(py || python(), ["-B", kernel, "selfname", "--json"],
    { encoding: "utf8", timeout: 20000, stdio: ["ignore", "pipe", "pipe"] });
  let answer = null;
  try { answer = JSON.parse(result.stdout); } catch {}
  if (result.status !== 0 || typeof answer?.device !== "string" || !answer.device)
    throw new Error(`Could not resolve this device's name with ${kernel}: ${(result.stderr || result.error?.message || "no answer").trim()}`);
  return { device: answer.device, source: answer.source || "default" };
}
export const describeDevice = ({ device, source }) => `${device} (${DEVICE_SOURCES[source] || source})`;
// The service's Python. COM8_PYTHON is an explicit choice and is used as given.
// Otherwise the first python3 on PATH that no other account could change; a
// copy another account could change is never chosen silently, so with only
// such copies setup refuses and names COM8_PYTHON as the way to accept one.
// Accepting one is remembered in the service record (`accepted`): later runs
// without COM8_PYTHON keep it while it is the same file and no Python of this
// account's own is on PATH, and say so. One of your own always wins.
const pythonIdentity = (file) => { const real = fs.realpathSync(file); return { path: file, real, sha256: hash(fs.readFileSync(real)) }; };
const PYTHON_CHANGE = "To change it, install your own Python 3.9 or later, which setup then prefers, or set COM8_PYTHON to another Python.";
export function servicePython({ searchPath = pathEntries(), check = untrustedPath, accepted } = {}) {
  const works = (file) => spawnSync(file, ["-B", "-c", "import sys; assert sys.version_info >= (3,9)"], { stdio: "ignore", timeout: 10000 }).status === 0;
  if (process.env.COM8_PYTHON) {
    const chosen = executable(process.env.COM8_PYTHON);
    if (!chosen || !works(chosen)) throw new Error("COM8 requires Python 3.9 or later; set COM8_PYTHON to its executable");
    const problem = check(path.dirname(chosen)) || check(chosen);
    if (!problem) return { file: chosen };
    return { file: chosen, accepted: pythonIdentity(chosen),
      note: `the service's daemon runs ${chosen}, as COM8_PYTHON says, although ${problem.path} ${problem.why}; its folder stays off the service PATH. ` +
        `Setup remembers this choice for later updates and rollbacks. ${PYTHON_CHANGE}` };
  }
  const found = candidates("python3", searchPath, check);
  const usable = found.find((entry) => !entry.problem && works(entry.file));
  if (usable) return { file: usable.file,
    note: accepted ? `the service now uses ${usable.file}, which no other account can change, instead of ${accepted.path}, accepted earlier through COM8_PYTHON` : undefined };
  if (accepted) {
    let now = null;
    try { now = pythonIdentity(accepted.path); } catch {}
    if (!now) throw new Error(`The Python accepted earlier through COM8_PYTHON, ${accepted.path}, no longer exists. ` +
      "Install your own Python 3.9 or later, or set COM8_PYTHON to the Python to use.");
    if (now.real !== accepted.real || now.sha256 !== accepted.sha256) throw new Error(`The Python accepted earlier through COM8_PYTHON, ${accepted.path}, ` +
      `is no longer the same file. Set COM8_PYTHON=${accepted.path} again to accept the one there now, or install your own Python 3.9 or later.`);
    if (!works(accepted.path)) throw new Error(`The Python accepted earlier through COM8_PYTHON, ${accepted.path}, no longer runs as Python 3.9 or later. ${PYTHON_CHANGE}`);
    return { file: accepted.path, accepted, note: `the service keeps ${accepted.path}, accepted earlier through COM8_PYTHON, although another account can change it. ${PYTHON_CHANGE}` };
  }
  const other = found.find((entry) => entry.problem);
  if (other) throw new Error(`The service needs a Python 3.9 or later that no other account can change. The python3 at ${other.file} ` +
    `on PATH is not one: ${other.problem.path} ${other.problem.why}. Install your own Python, or set COM8_PYTHON=${other.file} to accept it.`);
  throw new Error("COM8 requires Python 3.9 or later; set COM8_PYTHON to its executable");
}
export const python = (options) => servicePython(options).file;
const xml = (s) => String(s).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const unit = (s) => '"' + String(s).replaceAll("\\", "\\\\").replaceAll('"', '\\"').replaceAll("%", "%%").replaceAll("\n", "\\n") + '"';
const INHERITABLE = ["PATH", "COM8_SOCK_DIR", "COM8_SESSIONS_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "COM8_TMUX_SOCKET", "COM8_DIAL_HOST"];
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
// The service PATH is built from where setup found the programs the daemon
// runs, not from the invoking shell's whole PATH: the selected Python, then the
// directories of node, tmux, bash, claude and codex as this setup resolves them
// (a version manager's shims included), then the platform's shared package
// prefixes for anything installed later, then the system directories. A folder
// or program that another account could change (see untrustedPath) is left out
// and reported; --service-inherit=PATH remains the explicit way to accept the
// shell's PATH. The same tools in the same places give the same bytes, and a
// saved PATH is replayed unchanged.
const SERVICE_TOOLS = ["node", "tmux", "bash", "claude", "codex"];
const SHARED_BIN = { darwin: ["/opt/homebrew/bin", "/usr/local/bin"], linux: ["/usr/local/bin"] };
const SYSTEM_BIN = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"];
let groupNames;
function groupName(gid) {
  if (!groupNames) {
    groupNames = new Map();
    try {
      for (const line of fs.readFileSync("/etc/group", "utf8").split("\n")) {
        const [name, , id] = line.split(":");
        if (name && /^\d+$/.test(id || "")) groupNames.set(Number(id), name);
      }
    } catch {}
  }
  return groupNames.get(gid);
}
// A group whose members can already act as root (wheel, admin, sudo), or this
// user's own private group. Homebrew leaves its bin folder writable by admin.
const vouchedGroup = (gid) => gid === 0 || ["wheel", "admin", "sudo", "root", os.userInfo().username].includes(groupName(gid));
// Whether an account other than this user or root could change what runs from
// `target`: null when none can, else the folder or file that lets it, and why.
// Links are resolved first, then the real path and every folder above it are
// checked. Each must belong to this user or root and must not be writable by
// other accounts; a sticky folder above (such as /tmp) protects what this user
// or root owns inside it, but a sticky folder is no protection as the target,
// where anyone could add a program. A missing path runs nothing and passes.
export function untrustedPath(target) {
  let current;
  try { current = fs.realpathSync(target); } catch { return null; }
  for (let first = true; ; first = false) {
    const stat = fs.statSync(current);
    if (stat.uid !== process.getuid() && stat.uid !== 0)
      return { path: current, uid: stat.uid, why: `belongs to another account (uid ${stat.uid})` };
    const mode = stat.mode & 0o7777;
    if (((mode & 0o002) || ((mode & 0o020) && !vouchedGroup(stat.gid))) && (first || !(mode & 0o1000)))
      return { path: current, mode, why: `other accounts can change it (mode ${mode.toString(8)})` };
    const parent = path.dirname(current);
    if (parent === current) return null;
    current = parent;
  }
}
const pathEntries = () => (process.env.PATH || "").split(path.delimiter);
// Every executable `name` in the PATH folders, in order, with what (if
// anything) another account could change about its folder or the program.
function candidates(name, searchPath, check) {
  const found = [];
  for (const [index, dir] of searchPath.entries()) {
    const file = path.join(dir, name);
    if (path.isAbsolute(dir) && isExecutableFile(file)) found.push({ file, dir, index, problem: check(dir) || check(file) });
  }
  return found;
}
// The folders keep the order they have on setup's PATH, so the service finds
// each program where setup found it and no folder shadows a later one. A folder
// that holds a program (of those above) another account could change is left
// out entirely, so no copy of it can come first.
export function servicePathEntries(py, { platform = process.platform, searchPath = pathEntries(), check = untrustedPath, shared = SHARED_BIN[platform] || [] } = {}) {
  const dropped = new Map();
  const drop = (dir, problem, tool) => dropped.set(dir, { dir, problem: dropped.get(dir)?.problem || problem, tools: [...new Set([...(dropped.get(dir)?.tools || []), tool])] });
  const found = Object.fromEntries([...SERVICE_TOOLS, "python3"].map((tool) => [tool, candidates(tool, searchPath, check)]));
  for (const [tool, list] of Object.entries(found)) for (const entry of list) if (entry.problem) drop(entry.dir, entry.problem, tool);
  const pyDir = path.dirname(py), pyProblem = check(pyDir) || check(py);
  if (pyProblem) drop(pyDir, pyProblem, "python3");
  const kept = new Map(); // folder -> its place on setup's PATH
  for (const tool of SERVICE_TOOLS) {
    const pick = found[tool].find((entry) => !dropped.has(entry.dir));
    if (pick) kept.set(pick.dir, Math.min(kept.get(pick.dir) ?? Infinity, pick.index));
  }
  // A Python named outside PATH comes after every folder setup found on it.
  if (!dropped.has(pyDir) && !kept.has(pyDir)) kept.set(pyDir, searchPath.indexOf(pyDir) === -1 ? searchPath.length : searchPath.indexOf(pyDir));
  const entries = [...kept].sort((a, b) => a[1] - b[1]).map(([dir]) => dir);
  // Only shared folders that exist now: a missing one passes the account check
  // (nothing runs from it) and could later be created by another account.
  for (const dir of shared) {
    if (entries.includes(dir) || dropped.has(dir) || !fs.existsSync(dir)) continue;
    const problem = check(dir);
    if (problem) drop(dir, problem, null); else entries.push(dir);
  }
  return { entries: [...new Set([...entries, ...SYSTEM_BIN])], dropped: [...dropped.values()].map((entry) => ({ ...entry, tools: entry.tools.filter(Boolean) })) };
}
// What setup says about the service PATH. A composed PATH names what it left
// out. A saved or inherited PATH is kept as it is, so its bytes do not change,
// but every folder in it is checked again each time, including a shared folder
// that did not exist when it was saved, and each one another account could
// change is named.
const NEW_PATH_HINT = "run com8 setup --service --service-new-path to compose a new PATH from where setup finds the programs now";
function servicePathNotes(py, definition, source = "composed") {
  const named = definition.environment.PATH.split(path.delimiter);
  const notes = servicePathEntries(py, { platform: definition.platform }).dropped.filter(({ dir }) => !named.includes(dir)).map(({ dir, problem, tools }) =>
    `service PATH leaves out ${dir}${tools.length ? ` (${tools.join(", ")} there)` : ""}: ${problem.path} ${problem.why}. ` +
    "Install your own copy, or pass --service-inherit=PATH to give the service this shell's PATH.");
  for (const { dir, problem } of servicePathProblems(definition.environment.PATH))
    notes.push(`the service PATH ${source === "inherited" ? "taken from this shell (--service-inherit=PATH)" : "saved for this service"} names ${dir}: ${problem.path} ${problem.why}; ` +
      (source === "inherited" ? "the daemon may run that account's programs" : NEW_PATH_HINT));
  return notes;
}
const servicePathProblems = (value) => String(value || "").split(path.delimiter).filter((dir) => path.isAbsolute(dir))
  .map((dir) => ({ dir, problem: untrustedPath(dir) })).filter(({ problem }) => problem);
// One line for doctor: whether any folder of the recorded service PATH is one
// another account could change. Read-only; never throws.
export function servicePathReport(record) {
  if (!record?.environment?.PATH) return null;
  try {
    const problems = servicePathProblems(record.environment.PATH);
    return problems.length ? problems.map(({ dir, problem }) => `names ${dir} (${problem.path} ${problem.why})`).join("; ") + `; ${NEW_PATH_HINT}`
      : "no folder that another account could change";
  } catch (error) { return `not verified: ${error.message}`; }
}
export function serviceDefinition(platform, py, device, options = {}) {
  const daemon = path.join(currentLink(), "vendor/lib/com8.py");
  const scope = serviceScope();
  let vars = { HOME: home(), COMM_STATE: stateRoot(), COM8_SELF: device,
    PATH: servicePathEntries(py, { platform }).entries.join(path.delimiter) };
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
  if (platform === "darwin" && ![undefined, ...LAUNCHD_DOMAINS].includes(options.domain))
    throw new Error(`Unsupported launchd domain: ${options.domain}`);
  // A plist without LimitLoadToSessionType is an Aqua agent (TN2083), which
  // launchd loads only at a GUI login (launchctl(1), legacy load -S); user/<uid>
  // reports session Background. launchd.plist(5): the key limits a plist to the
  // session types it names, so Background alone is meant to keep a later
  // console login from loading it into gui/<uid> beside the running copy (shown
  // with the fake launchctl only so far). A gui plist keeps 0.7.0's bytes.
  const session = options.domain === "user" ? "<key>LimitLoadToSessionType</key><string>Background</string>\n" : "";
  if (platform === "darwin") return { platform, label: macLabel, scope, environment: vars, python: py,
    ...(options.domain ? { domain: options.domain } : {}),
    path: path.join(home(), "Library/LaunchAgents", macLabel + ".plist"),
    content: `<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict>
<key>Label</key><string>${macLabel}</string>
${session}<key>ProgramArguments</key><array><string>${xml(py)}</string><string>${xml(daemon)}</string><string>daemon</string></array>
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
// launchctl(1): gui/<uid> is the user-login domain, which exists only while
// this user is logged in at the console. user/<uid> "may exist independently of
// a logged-in user"; sshd's pam_launchd places an ssh login there. The two hold
// separate services under one label, so ownership is checked in both.
export const LAUNCHD_DOMAINS = ["gui", "user"];
export const launchdTarget = (domain, label) => `${domain}/${process.getuid()}${label ? "/" + label : ""}`;
const NOT_LOADED = /could not find service|not found|not loaded|does not exist/i;
// launchctl error 112: "Could not find specified domain"; 125: "Domain does
// not support specified action", what gui/<uid> answers with no console login.
const DOMAIN_MISSING = /could not find (specified )?domain|domain does not support specified action/i;
function launchdLookup(domain, label) {
  const result = spawnSync("launchctl", ["print", launchdTarget(domain, label)], { encoding: "utf8", timeout: 10000, stdio: ["ignore", "pipe", "pipe"] });
  if (result.error) throw new Error(`Could not inspect service ownership: ${result.error.message}`);
  const text = ((result.stderr || "") + (result.stdout || "")).trim();
  if (result.status === 0) return { available: true, loaded: true, path: result.stdout.match(/^\s*path = (.+)$/m)?.[1]?.trim() };
  if (NOT_LOADED.test(text)) return { available: true, loaded: false };
  // No such domain means no job of ours can be loaded in it, and none can be.
  if (result.status === 112 || result.status === 125 || DOMAIN_MISSING.test(text))
    return { available: false, loaded: false, reason: text || `launchctl exited ${result.status}` };
  throw new Error(`Could not verify service ownership in ${launchdTarget(domain)}: ${text || "unknown manager error"}`);
}
const noLaunchdDomain = (domains) => `launchd offers this account neither ${launchdTarget("gui")} nor ${launchdTarget("user")} ` +
  `(gui: ${domains.gui.reason}; user: ${domains.user.reason}). ${launchdTarget("gui")} exists only while this user is logged in at the console, ` +
  `and an ssh login normally creates ${launchdTarget("user")}: run this from a console or ssh login of this account, ` +
  "or use com8 start for a daemon that launchd does not manage.";
function launchdState(definition) {
  const domains = Object.fromEntries(LAUNCHD_DOMAINS.map((domain) => [domain, launchdLookup(domain, definition.label)]));
  const available = LAUNCHD_DOMAINS.filter((domain) => domains[domain].available);
  // Nothing can be verified, loaded or removed; ownership stays as recorded.
  if (!available.length) throw new Error(noLaunchdDomain(domains));
  const loaded = LAUNCHD_DOMAINS.filter((domain) => domains[domain].loaded);
  for (const domain of loaded) {
    const activePath = domains[domain].path;
    if (!activePath || canonical(activePath) !== canonical(definition.path))
      throw new Error(`Refusing to replace a loaded service from another/unknown unit: ${activePath || launchdTarget(domain, definition.label)}`);
  }
  if (!loaded.length) return { active: false, enabled: false, loaded, available };
  return { active: true, enabled: true, path: domains[loaded[0]].path, domain: loaded[0], loaded, available };
}
// Where a darwin service is (re)installed. --service-domain=gui|user is obeyed,
// even for a running job, and is remembered in the record (`choice`); auto
// clears that. Otherwise a running job stays where it is loaded; one that is
// not loaded goes to the remembered domain while it exists, else gui/<uid>
// when it exists, as earlier releases did, else user/<uid>. setup says when
// this moves a service from the domain recorded for it (launchdMoveNote).
function chooseLaunchdDomain(status, requested, choice) {
  if (requested && requested !== "auto") return requestedDomain(requested, status.available);
  if (status.domain && status.available.includes(status.domain)) return status.domain;
  const kept = requested === "auto" ? undefined : choice;
  return kept && status.available.includes(kept) ? kept : status.available[0];
}
// A domain asked for with --service-domain must exist now.
function requestedDomain(requested, available) {
  if (available.includes(requested)) return requested;
  throw new Error(`${launchdTarget(requested)} does not exist now` + (requested === "gui"
    ? ": it exists while this user is logged in at the console, so log in there first and run this again." : "."));
}
// The plist of a user-domain service names only the Background session, so a
// console login is not expected to load it (a gui domain refused such a plist on
// a test Mac; loading at login time was not observed).
// The remembered --service-domain choice for a new record: gui or user as asked,
// none after auto, otherwise whatever the previous record remembered.
const domainChoice = (prior, requested) => {
  const choice = requested ? (requested === "auto" ? undefined : requested) : prior?.domainChoice;
  return choice ? { domainChoice: choice } : {};
};
const domainChoiceNote = (requested, domain) => requested === "auto"
  ? "cleared the domain choice: setup keeps a running service where it runs, and otherwise uses gui/<uid> when it exists, else user/<uid>."
  : `the service stays in ${launchdTarget(domain)} on later setups while that domain exists; com8 setup --service-domain=auto clears this choice.`;
function launchdMoveNote(from, to, asked) {
  if (from === to) return null;
  const moved = `moved the service from ${launchdTarget(from)} to ${launchdTarget(to)}` + (asked ? ", as --service-domain asked" : "");
  return to === "user"
    ? `${moved}${asked ? "" : `: ${launchdTarget("gui")} does not exist now (no console login for this account)`}. A console login is not expected to start it; ` +
      "com8 setup --service-domain=gui, run while this user is logged in at the console, moves it back."
    : `${moved}${asked ? "" : `: it was not loaded and ${launchdTarget("gui")} exists now`}. It runs while this user is logged in at the console and stops at logout; ` +
      `com8 setup --service-domain=user moves it back to ${launchdTarget("user")}.`;
}
// Only what is shown or documented: setup checks that the daemon answers after
// launchd starts it, and the plist's KeepAlive asks launchd to restart it.
// Surviving the end of the last ssh session, or a restart, is not shown yet.
const USER_DOMAIN_UNKNOWN = "whether it keeps running after your last ssh session ends, or after a restart, is not established";
// Before setup changes anything: the domain a service would go in, and why, or
// the reason no domain can hold it. Read-only.
export function launchdPreflight(priorRecord, requested) {
  if (process.platform !== "darwin") return null;
  const label = serviceDefinition("darwin", "python3", "preflight").label;
  const domains = Object.fromEntries(LAUNCHD_DOMAINS.map((domain) => [domain, launchdLookup(domain, label)]));
  const available = LAUNCHD_DOMAINS.filter((domain) => domains[domain].available);
  if (!available.length) throw new Error(noLaunchdDomain(domains));
  const domain = chooseLaunchdDomain({ available, domain: LAUNCHD_DOMAINS.find((d) => domains[d].loaded) }, requested, priorRecord?.domainChoice);
  return { domain, note: domains.gui.available ? undefined
    : `no console login for this account (${launchdTarget("gui")}: ${domains.gui.reason}), so the service goes in ${launchdTarget("user")}. ` +
      `For a service there, ${USER_DOMAIN_UNKNOWN}; com8 doctor shows whether it is loaded` };
}
// One line for doctor and setup: the domain, whether the job is loaded now, and
// what launchd does with it. Read-only; never throws.
export function serviceDomainReport(record) {
  const report = launchdReport(record);
  if (!report || !record.domainChoice) return report;
  const chosen = launchdTarget(record.domainChoice), where = launchdTarget(record.domain || "gui");
  // After a fallback the service is not where the choice says; say where it is and when the choice applies again.
  const fallback = record.domainChoice !== (record.domain || "gui")
    ? `; it is in ${where} because ${chosen} did not exist; setup moves it once it is not running and ${chosen} exists, ` +
      `or now with --service-domain=${record.domainChoice}` : "";
  return `${report}. chosen domain ${chosen} (--service-domain)${fallback}; com8 setup --service-domain=auto clears the choice`;
}
function launchdReport(record) {
  if (record?.platform !== "darwin") return null;
  const recorded = record.domain || "gui", target = launchdTarget(recorded);
  let status;
  try { status = serviceState(record); }
  catch (error) { return `${target}, not verified: ${error.message}`; }
  const elsewhere = status.loaded.length && (status.loaded.length > 1 || status.domain !== recorded);
  const loaded = !status.loaded.length ? "not loaded" : elsewhere ? `loaded in ${status.loaded.map((d) => launchdTarget(d)).join(" and ")}` : "loaded";
  if (recorded === "gui" && !status.loaded.length && !status.available.includes("gui"))
    return `${target}, not loaded: ${target} does not exist now (no console login for this account). launchd loads it at this user's next console login; ` +
      `com8 setup --service run now would move it to ${launchdTarget("user")}, where a console login is not expected to start it`;
  if (recorded === "gui") return `${target}, ${loaded}: launchd loads it when this user logs in at the console and stops it at logout` +
    (status.loaded.length ? "" : "; run com8 setup --service to load it now");
  return `${target}, ${loaded}: ` + (status.loaded.length
    ? `its plist asks launchd to restart it if it exits (KeepAlive). ${USER_DOMAIN_UNKNOWN[0].toUpperCase() + USER_DOMAIN_UNKNOWN.slice(1)}; check this line again after either`
    : "run com8 setup --service from a console or ssh login of this account to load it");
}
function serviceState(definition) {
  const expected = serviceDefinition(definition.platform, definition.python || "python3", "scope-check");
  if (definition.label !== expected.label || canonical(definition.path) !== canonical(expected.path))
    throw new Error("Service ownership belongs to another HOME/state scope; refusing service-manager action");
  assertManagedPath(definition.path);
  if (definition.platform === "darwin") return launchdState(definition);
  const result = spawnSync("systemctl", ["--user", "show", definition.label, "--property=FragmentPath", "--property=ActiveState", "--property=UnitFileState"], { encoding: "utf8", timeout: 10000, stdio: ["ignore", "pipe", "pipe"] });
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
    // Every domain holding our job; a copy left in either would keep running.
    for (const domain of status.loaded) serviceRun("launchctl", ["bootout", launchdTarget(domain, definition.label)]);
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
// The session types a plist names (LimitLoadToSessionType); Aqua when it names
// none (TN2083). Null when the file cannot be read.
function plistSessions(file) {
  let text;
  try { text = fs.readFileSync(file, "utf8"); } catch { return null; }
  const match = text.match(/<key>LimitLoadToSessionType<\/key>\s*(?:<string>([^<]*)<\/string>|<array>([\s\S]*?)<\/array>)/);
  if (!match) return ["Aqua"];
  return match[1] !== undefined ? [match[1]] : [...match[2].matchAll(/<string>([^<]*)<\/string>/g)].map((m) => m[1]);
}
export function loadService(definition, activation = { active: true, enabled: true }) {
  serviceState(definition); // A colliding manager label is never ours to replace.
  if (definition.platform === "darwin") {
    if (activation.active === false) return;
    // A restored unit goes back where it was loaded; records from 0.7.0 and
    // earlier name no domain, and those releases loaded only into gui/<uid>.
    const domain = activation.domain || definition.domain || "gui", target = launchdTarget(domain);
    try { serviceRun("launchctl", ["bootstrap", target, definition.path]); }
    catch (error) {
      if (DOMAIN_MISSING.test(error.message)) error.message += `. ${target} does not exist now; gui/<uid> exists only while this user is logged in at the console`;
      else {
        // launchd refuses a plist whose session types leave out the domain's
        // with a bare "5: Input/output error", so the hint comes from the plist.
        const wanted = { gui: "Aqua", user: "Background" }[domain], sessions = plistSessions(definition.path);
        if (sessions && !sessions.includes(wanted))
          error.message += `. The plist at ${definition.path} is limited to the ${sessions.join(", ")} session${sessions.length > 1 ? "s" : ""}, and ${target} is the ${wanted} session`;
      }
      throw error;
    }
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
  const chosenPython = servicePython({ accepted: priorRecord?.pythonAccepted }), py = chosenPython.file;
  assertManagedPath(stateRoot());
  const incumbent = dry ? null : await daemonRequest("status", 3000, true);
  // Who answered, and who the pid file names, while they run: later, either pid could name another process.
  const incumbentDaemon = dry ? null : daemonIdentity(incumbent?.self?.pid);
  const filedDaemon = dry ? null : daemonIdentity(filedPid());
  const device = resolveDevice({ py }).device;
  // --service-new-path composes the PATH again instead of replaying the saved one.
  const saved = priorRecord?.environment && options.newPath ? { ...priorRecord.environment, PATH: undefined } : priorRecord?.environment;
  const pathSource = options.inherit?.includes("PATH") ? "inherited" : saved?.PATH !== undefined ? "saved" : "composed";
  let definition = serviceDefinition(process.platform, py, device, { ...options, environment: saved });
  assertManagedPath(definition.path);
  const receipt = { label: definition.label, scope: definition.scope, path: definition.path, python: py, environment: definition.environment };
  if (dry) {
    const placement = launchdPreflight(priorRecord, options.serviceDomain);
    if (placement) receipt.domain = launchdTarget(placement.domain);
    console.log(`[dry-run] would verify/update service ${JSON.stringify(receipt)}`);
    if (chosenPython.note) console.log(`[dry-run] ${chosenPython.note}`);
    if (placement?.note) console.log(`[dry-run] ${placement.note}`);
    for (const line of servicePathNotes(py, definition, pathSource)) console.log(`[dry-run] ${line}`);
    return null;
  }
  const active = serviceState(definition); // Inspect BEFORE bootout/stop or writes.
  if (process.platform === "darwin") {
    // --service-domain moves even a running job: unloadService below boots it out
    // of every domain and waits before the plist is loaded where it was asked.
    const domain = chooseLaunchdDomain(active, options.serviceDomain, priorRecord?.domainChoice);
    definition = serviceDefinition(process.platform, py, device, { ...options, environment: saved, domain });
    receipt.domain = launchdTarget(domain);
  }
  if (priorRecord && (priorRecord.path !== definition.path || priorRecord.label !== definition.label))
    throw new Error("Recorded service belongs to another HOME/state scope; migrate it explicitly");
  if (priorRecord && fs.existsSync(definition.path) && hash(fs.readFileSync(definition.path)) !== priorRecord.hash)
    throw new Error("Service unit changed outside this installation; refusing to overwrite it");
  let original = originalService(priorRecord);
  if (original !== undefined) originalBytes(original);
  const expectedSource = fs.realpathSync(path.join(currentLink(), "vendor/lib/com8.py"));
  // An unchanged darwin job counts only where it belongs, and only once.
  const placed = process.platform !== "darwin" || (active.domain === definition.domain && active.loaded.length === 1);
  if (priorRecord && fs.existsSync(definition.path) && active.active && placed && hash(definition.content) === priorRecord.hash && incumbent?.ok && incumbent.self?.source_file === expectedSource) {
    console.log(`daemon unchanged (release and unit unchanged): ${JSON.stringify(receipt)}`);
    for (const line of servicePathNotes(py, definition, pathSource)) console.log(line);
    // Record-only changes go into the same record object, so callers still see
    // an unchanged service (nothing to restore) and save it with the ledger.
    if (chosenPython.accepted) priorRecord.pythonAccepted = chosenPython.accepted;
    else delete priorRecord.pythonAccepted;
    if (options.serviceDomain) {
      delete priorRecord.domainChoice;
      Object.assign(priorRecord, domainChoice(null, options.serviceDomain));
      console.log(domainChoiceNote(options.serviceDomain, definition.domain));
    }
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
    original = { backup, hash: hash(before), mode: beforeMode, active: active.active, enabled: active.enabled, unitFileState: active.unitFileState,
      ...(active.domain ? { domain: active.domain } : {}) };
  }
  unloadService(definition);
  const stopped = await daemonRequest("stop", 3000, true);
  // The daemon that answered status before, the one its pid file named, and the one that answered stop (an older one
  // does not say its pid there). The pid file counts only when a daemon answered: one that crashed leaves its pid file,
  // whose pid can since name any process.
  const stoppedDaemons = [];
  for (const daemon of [incumbentDaemon, incumbent || stopped ? filedDaemon : null, daemonIdentity(stopped?.pid)])
    if (daemon && !stoppedDaemons.some((d) => d.pid === daemon.pid && d.start === daemon.start)) stoppedDaemons.push(daemon);
  // The daemons that answered once the new unit was loaded: if the activation fails, the previous unit is loaded again
  // only after they have exited (an unloaded daemon can still be shutting down), so the two never run at once.
  const answered = [];
  let loaded = false;
  try {
    // Inside the try: a daemon that does not exit leaves the previous unit restored.
    await waitForStoppedDaemon(stoppedDaemons, options.stopWaitMs ?? STOP_WAIT_MS);
    writeService(definition.path, definition.content);
    loadService(definition);
    loaded = true;
    for (let i = 0; i < 50; i++) {
      const status = await daemonRequest("status", 3000, true);
      const daemon = daemonIdentity(status?.self?.pid);
      if (daemon && !answered.some((d) => d.pid === daemon.pid && d.start === daemon.start)) answered.push(daemon);
      if (status?.ok && status.self?.source_file === expectedSource) {
        console.log(`managed service: ${JSON.stringify(receipt)}`);
        const record = { ...definition, hash: hash(definition.content), original, backup, previousActive: active.active, previousEnabled: active.enabled, previousUnitFileState: active.unitFileState,
          ...(active.domain ? { previousDomain: active.domain } : {}), previousMode: beforeMode, state: stateRoot(),
          ...(chosenPython.accepted ? { pythonAccepted: chosenPython.accepted } : {}), ...domainChoice(priorRecord, options.serviceDomain) };
        // A record from 0.7.0 or earlier names no domain; those releases used gui/<uid>.
        const moved = priorRecord && launchdMoveNote(priorRecord.domain || "gui", definition.domain, !!options.serviceDomain && options.serviceDomain !== "auto");
        if (moved) console.log(moved);
        if (options.serviceDomain) console.log(domainChoiceNote(options.serviceDomain, definition.domain));
        if (definition.domain === "user") console.log(`service domain: ${serviceDomainReport(record)}`);
        for (const line of servicePathNotes(py, definition, pathSource)) console.log(line);
        return record;
      }
      await new Promise((r) => setTimeout(r, 200));
    }
    throw new Error("Service did not answer from the selected release; inspect its preserved logs and com8 doctor");
  } catch (error) {
    unloadService(definition);
    // Wait for the new daemon as for a stopped one: nothing is signalled. One that does not exit in time leaves the
    // previous unit put back but not started, and the failure says so.
    if (loaded) {
      try { await waitForStoppedDaemon(answered, options.stopWaitMs ?? STOP_WAIT_MS); }
      catch (waitError) {
        beforeRestore();
        if (before === null) fs.rmSync(definition.path, { force: true });
        else writeService(definition.path, before, beforeMode);
        throw new Error(`${error.message}; the previous service was put back but not started: ${waitError.message}`);
      }
    }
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

export const BUS_WORKER_LAUNCHD_LABEL = "com.communicate.bus-worker";
export const BUS_WORKER_SYSTEMD_UNIT = "com8-bus-worker.service";

export function busWorkerServiceSpec(platform = process.platform) {
  if (platform === "darwin") {
    return { platform, label: BUS_WORKER_LAUNCHD_LABEL,
      path: path.join(home(), "Library/LaunchAgents", BUS_WORKER_LAUNCHD_LABEL + ".plist") };
  }
  if (platform === "linux") {
    return { platform, label: BUS_WORKER_SYSTEMD_UNIT,
      path: path.join(process.env.XDG_CONFIG_HOME || path.join(home(), ".config"), "systemd/user", BUS_WORKER_SYSTEMD_UNIT) };
  }
  return null;
}

function isOwnedBusWorkerUnit(filePath) {
  try {
    const text = fs.readFileSync(filePath, "utf8");
    return text.includes("bus.py") && text.includes("__worker");
  } catch { return false; }
}

// Read-only report for com8 doctor; never mutates state or throws.
export function busWorkerServiceStatus(platform = process.platform) {
  const spec = busWorkerServiceSpec(platform);
  if (!spec) return { installed: false, owned: false, label: null, path: null };
  try {
    const installed = fs.existsSync(spec.path);
    const owned = installed && isOwnedBusWorkerUnit(spec.path);
    return { installed, owned, label: spec.label, path: spec.path };
  } catch { return { installed: false, owned: false, label: spec.label, path: spec.path }; }
}

// Unload and remove an owned supervised bus worker unit during com8 uninstall.
// Leaves non-COM8 units untouched and does not fail if no unit was installed.
export function uninstallBusWorkerService(dry = false, options = {}) {
  const platform = options.platform ?? process.platform;
  const log = options.log ?? console.log;
  const run = options.run ?? ((cmd, args) => serviceRun(cmd, args, true));
  const spec = busWorkerServiceSpec(platform);
  if (!spec || !fs.existsSync(spec.path)) return false;
  assertManagedPath(spec.path);
  if (!isOwnedBusWorkerUnit(spec.path)) {
    log(`kept non-COM8 service unit: ${spec.path}`);
    return false;
  }
  if (dry) {
    log(`[dry-run] would unload and remove owned bus worker service ${spec.label} at ${spec.path}`);
    return true;
  }
  if (platform === "darwin") {
    for (const domain of LAUNCHD_DOMAINS) run("launchctl", ["bootout", launchdTarget(domain, spec.label)]);
  } else if (platform === "linux") {
    run("systemctl", ["--user", "disable", "--now", spec.label]);
  }
  fs.rmSync(spec.path, { force: true });
  if (platform === "linux") run("systemctl", ["--user", "daemon-reload"]);
  log(`removed owned bus worker service ${spec.path}`);
  return true;
}
