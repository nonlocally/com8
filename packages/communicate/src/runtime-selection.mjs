// Package managers deliver an available release; explicit setup activates it.
// Runtime commands follow that activation, including after rollback. Source
// checkouts deliberately keep executing their own code for development.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { pkgDir, isSourceCheckout, packageVersion } from "./paths.mjs";

const dataDir = () => process.env.COMMUNICATE_DATA || path.join(process.env.HOME || os.homedir(), ".local/share/communicate");

export function selectedRuntime() {
  if (isSourceCheckout) return path.resolve(pkgDir);
  const data = dataDir();
  const ledger = path.join(data, "install.json");
  if (!fs.existsSync(ledger)) return path.resolve(pkgDir);
  const installed = JSON.parse(fs.readFileSync(ledger, "utf8"));
  if (!installed.current) return path.resolve(pkgDir);
  const active = fs.realpathSync(path.join(data, "current"));
  if (active !== fs.realpathSync(installed.current) || !fs.existsSync(path.join(active, "package.json")))
    throw new Error("Installed runtime pointer disagrees with its ownership record; inspect com8 doctor before activation");
  return active;
}

export function dispatchActive(entry, args) {
  const active = selectedRuntime();
  if (active === fs.realpathSync(pkgDir)) return false;
  const target = path.join(active, "src", entry);
  if (!fs.existsSync(target))
    throw new Error("The active legacy release has no COM8 CLI; use communicate for its native tools or run this archive's com8 setup to upgrade");
  const result = spawnSync(process.execPath, [target, ...args], { stdio: "inherit" });
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 1;
  return true;
}

// Release order of two versions (build metadata after "+" is ignored; a
// prerelease comes before its release). null when either is not a version.
export function compareVersions(a, b) {
  const parse = (v) => /^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/.exec(String(v ?? "").trim());
  const x = parse(a), y = parse(b);
  if (!x || !y) return null;
  for (let i = 1; i <= 3; i++) if (Number(x[i]) !== Number(y[i])) return Number(x[i]) < Number(y[i]) ? -1 : 1;
  if (!x[4] || !y[4]) return x[4] ? -1 : y[4] ? 1 : 0;
  const p = x[4].split("."), q = y[4].split(".");
  for (let i = 0; i < Math.max(p.length, q.length); i++) {
    if (p[i] === undefined || q[i] === undefined) return p[i] === undefined ? -1 : 1;
    const m = /^\d+$/.test(p[i]), n = /^\d+$/.test(q[i]);
    if (m && n && Number(p[i]) !== Number(q[i])) return Number(p[i]) < Number(q[i]) ? -1 : 1;
    if (m !== n) return m ? -1 : 1;
    if (!m && p[i] !== q[i]) return p[i] < q[i] ? -1 : 1;
  }
  return 0;
}

const LAUNCHERS = { "com8.mjs": "com8", "cli.mjs": "communicate" };
// The first release whose launchers refuse to install themselves over a newer active release.
export const GUARD_SINCE = "0.7.1";

// Reads a file only when it is a regular file. Something else found where a
// package file is expected, such as a FIFO or a device, could block a read.
export function readRegular(file) {
  if (!fs.statSync(file).isFile()) throw new Error(`not a regular file: ${file}`);
  return fs.readFileSync(file, "utf8");
}

// The release `current` points at, read from its own files: its directory,
// version, and the launcher that runs it (the per-user link when that still
// leads there). null when there is no readable active release.
export function activeRelease(entry = "com8.mjs") {
  const data = dataDir();
  let dir, version;
  try {
    dir = fs.realpathSync(path.join(data, "current"));
    version = JSON.parse(readRegular(path.join(dir, "package.json"))).version;
  } catch { return null; }
  if (typeof version !== "string") return null;
  const own = path.join(dir, "src", entry), link = path.join(data, "bin", LAUNCHERS[entry] || "com8");
  let launcher = own;
  try { if (fs.realpathSync(link) === fs.realpathSync(own)) launcher = link; } catch {}
  return { dir, version, launcher, entry: own };
}

// The COM8 package a launcher on disk belongs to, read from the package files
// beside it and never by running it: a release or archive (src/com8.mjs,
// bin/com8), Homebrew's wrapper (bin/com8 beside libexec/), a release's
// vendor/bin, the legacy npm face (dist/cli.js) or a source checkout's bin.
// dir and version are null when no COM8 package.json is found there.
export function launcherPackage(file) {
  let real;
  try { real = fs.realpathSync(file); } catch { return null; }
  const up = path.dirname(path.dirname(real));
  for (const dir of [up, path.join(up, "libexec"), path.dirname(up), path.join(up, "packages", "communicate")]) {
    try {
      const meta = JSON.parse(readRegular(path.join(dir, "package.json")));
      if (["@aadarwal/communicate", "@aadarwal/com8"].includes(meta.name) && typeof meta.version === "string")
        return { dir: fs.realpathSync(dir), version: meta.version, real };
    } catch {}
  }
  return { dir: null, version: null, real };
}

// The COM8 package whose launcher started this process: an older launcher hands
// runtime commands, version among them, to the active release by running its
// entry with node, so the parent process runs that package's src/com8.mjs or
// src/cli.mjs. Read from the parent's command line, never by running it.
function invokingPackage(own) {
  let args = null;
  try { args = fs.readFileSync(`/proc/${process.ppid}/cmdline`, "utf8").split("\0").filter(Boolean); } catch {}
  if (!args) {
    const r = spawnSync("ps", ["-o", "command=", "-p", String(process.ppid)], { encoding: "utf8", timeout: 5000 });
    if (r.status !== 0 || !r.stdout) return null;
    args = r.stdout.trim().split(" ");
  }
  const i = args.findIndex((arg) => /\/src\/(com8|cli)\.mjs$/.test(arg));
  // ps joins arguments with spaces, so a path with spaces spans several tokens.
  for (let j = i; j >= 0; j--) {
    const file = args.slice(j, i + 1).join(" ");
    if (!path.isAbsolute(file) || !fs.existsSync(file)) continue;
    const pkg = launcherPackage(file);
    return pkg?.dir && pkg.dir !== own ? pkg : null;
  }
  return null;
}

// What `version` prints. Runtime commands run the active release, so its line
// comes first, as before. When the launcher belongs to another package (a new
// archive before setup, a Homebrew or archive copy elsewhere, or an older
// launcher that handed `version` to this release), its version and place follow
// on the same line, and a note on stderr says what that difference means.
export function versionReport(entry, label, describe) {
  const own = fs.realpathSync(pkgDir), active = activeRelease(entry);
  if (active && active.dir !== own) {
    if (isSourceCheckout) return { line: `${describe(own)} - the active release is ${describe(active.dir)}` };
    return { line: `${describe(active.dir)} (active) - this launcher is ${label} ${packageVersion} at ${own}`,
      note: compareVersions(packageVersion, active.version) === 1
        ? `runtime commands run the active ${label} ${active.version} until this launcher's setup or update activates ${packageVersion}` : null };
  }
  const caller = active && invokingPackage(own);
  if (!caller) return { line: describe(own) };
  const unguarded = compareVersions(caller.version, active.version) === -1 && compareVersions(caller.version, GUARD_SINCE) === -1;
  return { line: `${describe(own)} (active) - this launcher is ${label} ${caller.version ?? "(version unknown)"} at ${caller.dir}`,
    note: unguarded ? `this launcher's setup, update, uninstall, rollback and doctor run its own ${caller.version} code and can put it back over ${active.version}; ` +
      `run them by the full path of the active release's launcher: ${quote(active.launcher)}` : null };
}

export const quote = (s) => /^[A-Za-z0-9_\/.,:=@%+-]+$/.test(s) ? s : `'${String(s).replaceAll("'", "'\\''")}'`;

// This package's own launcher by its full path, for a message that tells the user
// to run it: `com8` on PATH may well be another copy. An archive's or keg's bin/,
// else the executable entry, else node with the entry.
function ownLauncher(entry) {
  const root = path.resolve(pkgDir), name = LAUNCHERS[entry] || "com8";
  const candidates = [path.join(root, "bin", name), path.join(root, "src", entry)];
  // Homebrew's wrapper beside libexec/ also puts the formula's node on PATH.
  if (path.basename(root) === "libexec") candidates.unshift(path.join(path.dirname(root), "bin", name));
  for (const file of candidates) {
    try { fs.accessSync(file, fs.constants.X_OK); if (fs.statSync(file).isFile()) return quote(file); } catch {}
  }
  return `${quote(process.execPath)} ${quote(path.join(root, "src", entry))}`;
}

// A help request, as setup and every other command read it: -h or --help as a whole argument. setup.mjs uses this one.
export const wantsHelp = (argv) => argv.some((a) => a === "-h" || a === "--help");

// Lifecycle commands run this package's own code, as before, with one exception:
// a package older than the active release never acts on that release. setup and
// update would install the older package over it, so they refuse unless
// --allow-downgrade is given (rollback is the supported way back); their help is
// the active release's to answer. doctor,
// uninstall and rollback are about the installation itself, so the active
// release, which wrote that state, runs them. Returns the arguments for this
// package's own code, or null when the active release ran the command.
export function lifecycleArgs(entry, command, args) {
  const installs = command === "setup" || command === "update";
  const own = installs ? args.filter((a) => a !== "--allow-downgrade") : args;
  // Help for setup and update is answered by the active release, as its doctor, uninstall and rollback are. It is
  // handed only `<command> --help`, so a help request can never install, whatever else is on the line.
  const help = installs && !own.includes("--uninstall") && wantsHelp(own);
  const active = activeRelease(entry);
  if (!active || active.dir === fs.realpathSync(pkgDir) || compareVersions(packageVersion, active.version) !== -1) return own;
  const name = LAUNCHERS[entry] || "com8";
  if (installs && !own.includes("--uninstall") && !help) {
    if (args.includes("--allow-downgrade")) return own;
    throw new Error([
      `refusing to ${command} with COM8 ${packageVersion} (${path.resolve(pkgDir)}): the active release is COM8 ${active.version}, so this would replace it with an older one.`,
      "Run the active release's launcher instead:",
      `  ${[active.launcher, command, ...own].map(quote).join(" ")}`,
      `To return to the previous release, use ${quote(active.launcher)} rollback. To install ${packageVersion} over ${active.version} anyway, add --allow-downgrade.`,
    ].join("\n"));
  }
  if (!fs.existsSync(active.entry))
    throw new Error(`the active release COM8 ${active.version} at ${active.dir} has no ${entry}; this older ${name} ${packageVersion} will not ${command} it. Reinstall the active release, or install this one over it with ${ownLauncher(entry)} setup --allow-downgrade.`);
  console.error(`${name}: this launcher is COM8 ${packageVersion}; the active release COM8 ${active.version} runs ${command} instead: ${quote(active.launcher)}`);
  const result = spawnSync(process.execPath, [active.entry, command, ...(help ? ["--help"] : own)], { stdio: "inherit" });
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 1;
  return null;
}
