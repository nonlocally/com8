// setup/doctor for @aadarwal/communicate — stabilize the payload, register
// both ecosystems, reversibly. Never touches CLI-owned plugin state files;
// never hand-edits ~/.codex/config.toml.
import { cpSync, existsSync, mkdirSync, readFileSync, readdirSync, writeFileSync, rmSync, symlinkSync, renameSync, readlinkSync, realpathSync, chmodSync, lstatSync, statSync, accessSync, constants,
  openSync, closeSync, writeSync, fchmodSync } from "node:fs";
import { randomBytes } from "node:crypto";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";
import { isDeepStrictEqual } from "node:util";
import { copyRuntimeDependencies, hasRuntimeDependencies } from "./runtime-deps.mjs";
import { home, dataRoot, currentLink, ledgerPath, readJson, writeJson, hash, linkTarget, switchCurrent,
  withInstallLock, executable, stateRoot, daemonRequest, installService, uninstallService, unloadService, loadService, assertManagedPath, installLockStatus, serviceDomainReport, launchdPreflight, servicePathReport, servicePython,
  busWorkerServiceStatus, uninstallBusWorkerService,
  resolveDevice, describeDevice, python } from "./lifecycle.mjs";
import { communicateCli, kernelFile } from "./paths.mjs";
import { activeRelease, launcherPackage, compareVersions, quote, readRegular, GUARD_SINCE, wantsHelp } from "./runtime-selection.mjs";
import { buildIntegration, removeIntegration } from "./integration.mjs";
import { readCodexSettings, writeCodexSettings } from "./codex-settings.mjs";
import { antigravityStore, antigravityRun, antigravityPlan, antigravityUninstall, antigravityLeave, antigravityShipped,
  antigravityStatus, antigravityLeftovers } from "./antigravity.mjs";
import { inspectBus, busSummary, busStateDir, stopBus } from "./bus-setup.mjs";
import { toolReport } from "./ownership.mjs";
import { clientConfig, ClientConfigRefusal, describeConfig, watchLink } from "./client-config.mjs";

const pkgDir = path.resolve(fileURLToPath(new URL("..", import.meta.url)));
const pkg = JSON.parse(readFileSync(path.join(pkgDir, "package.json"), "utf8"));
const settingsPath = () => path.join(process.env.CLAUDE_CONFIG_DIR || path.join(home(), ".claude"), "settings.json");
const codexHome = () => process.env.CODEX_HOME || path.join(home(), ".codex");
const codexConfigPath = () => path.join(codexHome(), "config.toml");
const MARKET_ID = "communicate";
const PLUGIN_ID = "communicate@communicate";

const log = (s) => console.log(s);
const clientExec = (command, args) => spawnSync(command, args, { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], timeout: 30000 });
const hasCodex = () => clientExec("codex", ["--version"]).status === 0;
// Where the daemon binds its own sockets (identity plants), from the kernel's resolver. Never fatal to doctor.
const SOCKET_SOURCES = { explicit: "set by COM8_SOCK_DIR", recorded: "kept where an earlier daemon's identities live",
  runtime: "this account's XDG_RUNTIME_DIR", "per-user": "this account's own folder" };
// Names longer than the room left by the folder's path do not fit the platform's socket-path cap.
const socketRoom = (dir) => (process.platform === "darwin" ? 103 : 107) - Buffer.byteLength(path.join(dir, "com8-")) - ".sock".length;
// Doctor and setup's plan run the kernel only with a python3 that no other account can change, as the service does.
// With none on PATH they say why a row is not shown, and how to accept one (COM8_PYTHON).
const kernelPython = () => {
  try { return { py: python() }; }
  catch (error) {
    return { refused: "not shown: COM8 runs its kernel only with a python3 that no other account can change. " +
      error.message.replace(/^The service needs a Python 3\.9 or later that no other account can change\. /, "") };
  }
};
const socketLine = (daemon) => {
  if (daemon?.ok && daemon.self?.sock_dir)
    return `${daemon.self.sock_dir} (${SOCKET_SOURCES[daemon.self.sock_dir_source] || "reported by the running daemon"}; names up to ${daemon.self.name_room ?? socketRoom(daemon.self.sock_dir)} bytes fit)`;
  const { py, refused } = kernelPython();
  if (refused) return refused;
  try {
    const r = spawnSync(py, ["-B", kernelFile, "sockdir", "--json"], { encoding: "utf8", timeout: 20000, stdio: ["ignore", "pipe", "pipe"] });
    const answer = JSON.parse(r.stdout);
    return `${answer.sock_dir} (${SOCKET_SOURCES[answer.source] || answer.source}; names up to ${socketRoom(answer.sock_dir)} bytes fit); the daemon is not running`;
  } catch (error) { return `unknown (${error.message})`; }
};
// The name this device's daemon runs (or will run) under, from the one shared resolver. Never fatal to a plan.
const deviceLine = () => {
  const { py, refused } = kernelPython();
  if (refused) return refused;
  try { return describeDevice(resolveDevice({ py })); }
  catch (error) { return `unknown (${error.message})`; }
};

// -h/--help is answered before any flag is read, so it never changes or inspects anything. The predicate is the one the
// older-launcher guard uses (runtime-selection.mjs), so both read a help request the same way.
export { wantsHelp };
const HELP = {
  setup: `Usage: com8 setup [options]
       com8 update [options]
Install or refresh COM8 from this release, make it current, and register clients. update takes the same options.
  --claude, --codex, --antigravity  register only the named clients. Without them, setup registers Claude Code
                                    and Codex, and update keeps the clients this installation registered
  --no-clients                      install COM8 without registering a client
  --service | --no-service          install or refresh the per-user daemon service, or leave it as it is
  --service-inherit=NAME            pass NAME from this shell to the service (PATH, COM8_SOCK_DIR,
                                    COM8_SESSIONS_DIR, CLAUDE_CONFIG_DIR, CODEX_HOME, COM8_TMUX_SOCKET,
                                    COM8_DIAL_HOST)
  --service-new-path                compose the service PATH again from where setup finds the programs now,
                                    instead of reusing the saved one; implies --service
  --service-domain=gui|user|auto    macOS: move the service to that launchd domain and keep it there on later
                                    setups while the domain exists; auto clears the choice; implies --service
  --allow-downgrade                 install this package although the active release is newer
  --dry-run                         print the plan; change nothing and run no client CLI
  -y, --yes                         apply without asking
  -h, --help                        show this help
Guided setup: com8 setup --guided, or --install-missing [--terminal] [--mesh] [--ghostty] [--model]
  [--login-claude] [--login-codex] [--bus=local|HTTPS_ORIGIN | --bus-invite-file=FILE]. See docs/INSTALL.md.`,
  uninstall: `Usage: com8 uninstall [--claude|--codex|--antigravity] [--purge] [--dry-run]
Remove what setup installed and still owns: client registrations, executable links and the managed service.
Identities, mail, credentials and configuration are kept.
  --claude, --codex, --antigravity  remove only that client's registration
  --purge                           also delete the retained release payloads (full uninstall only)
  --dry-run                         print what would be removed and change nothing
  -h, --help                        show this help`,
  rollback: `Usage: com8 rollback [--dry-run]
Make the retained previous release current again, with its client registrations and service.
  --dry-run   print what would be restored and change nothing
  -h, --help  show this help`,
  doctor: `Usage: com8 doctor [--clients] [--online]
Report the installed release, client registrations, the daemon, the service, the bus and the tools COM8 uses.
It changes nothing and never starts a daemon or a bus worker. It makes no network request and runs no client
binary unless asked. By default it reads files, asks the local daemon over its socket and runs ps and id. On
macOS, with a managed service, it also runs launchctl print to see where the service is. When the daemon is not
running, it runs COM8's kernel with a python3 that no other account can change, to show the device name and the
socket folder; on a Mac that reads the hardware identifier with ioreg. By default it never runs a python3 another
account could change.
  --clients   also ask the client CLIs this installation registered (claude plugin list; codex --version,
              plugin list and marketplace list; agy plugin list)
  --online    also ask the saved bus hub whether this device's enrollment works (an authenticated request)
  -h, --help  show this help`,
};
export const printHelp = (command) => log(HELP[command]);

function parseFlags(argv, { update = false } = {}) {
  const f = { claude: false, codex: false, antigravity: false, dryRun: false, uninstall: false, purge: false, yes: false, service: false, noClients: false, serviceInherit: [], serviceNewPath: false };
  for (const a of argv) {
    if (a === "--claude") f.claude = true;
    else if (a === "--codex") f.codex = true;
    else if (a === "--antigravity") f.antigravity = true;
    else if (a === "--dry-run") f.dryRun = true;
    else if (a === "--uninstall") f.uninstall = true;
    else if (a === "--purge") f.purge = true;
    else if (a === "--service") f.service = true;
    else if (a === "--no-service") { f.service = false; f.noService = true; }
    else if (a === "--no-clients") f.noClients = true;
    // Compose the service PATH again rather than replay the saved one; implies --service.
    else if (a === "--service-new-path") { f.serviceNewPath = true; f.service = true; }
    // Move the launchd service to this domain, even while it runs, and keep it
    // there on later setups; auto clears that choice. Implies --service.
    else if (a.startsWith("--service-domain=")) {
      f.serviceDomain = a.slice("--service-domain=".length);
      if (!["gui", "user", "auto"].includes(f.serviceDomain)) throw new Error("--service-domain takes gui, user or auto");
      f.service = true;
    }
    else if (a.startsWith("--service-inherit=")) {
      const name = a.slice("--service-inherit=".length);
      if (!["PATH", "COM8_SOCK_DIR", "COM8_SESSIONS_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "COM8_TMUX_SOCKET", "COM8_DIAL_HOST"].includes(name))
        throw new Error(`unsupported service environment variable: ${name}`);
      f.serviceInherit.push(name);
    }
    else if (a === "-y" || a === "--yes") f.yes = true;
    else throw new Error(`unknown flag: ${a}`);
  }
  if (f.noClients && (f.claude || f.codex || f.antigravity)) throw new Error("--no-clients cannot be combined with --claude, --codex or --antigravity");
  if (f.serviceNewPath && f.noService) throw new Error("--service-new-path and --no-service cannot be combined");
  if (f.serviceDomain && f.noService) throw new Error("--service-domain and --no-service cannot be combined");
  if (f.serviceNewPath && f.serviceInherit.includes("PATH"))
    throw new Error("--service-new-path composes the service PATH and --service-inherit=PATH copies this shell's; choose one");
  if (f.serviceDomain && process.platform !== "darwin") throw new Error("--service-domain applies to macOS launchd services only");
  if (f.service && f.noService) throw new Error("--service and --no-service cannot be combined");
  f.selective = f.claude || f.codex || f.antigravity;
  if (f.purge && f.selective) throw new Error("--purge requires full uninstall; do not combine it with --claude, --codex or --antigravity");
  // With no client named, setup registers Claude Code and Codex, and update keeps the clients this installation
  // registered (runSetup reads them). Antigravity CLI is registered when it is named; once it is, every later setup,
  // update and full uninstall includes it (see runSetup).
  if (!f.noClients && !f.selective) {
    if (update && !f.uninstall) f.fromRecord = true;
    else { f.claude = true; f.codex = true; }
  }
  if (f.purge && !f.uninstall) throw new Error("--purge only applies to uninstall; identity state is always preserved");
  return f;
}

function stabilize(dry) {
  const manifestPath = path.join(pkgDir, "vendor/release.json");
  if (!existsSync(manifestPath)) throw new Error("Release manifest missing; build or reinstall the COM8 artifact");
  const manifest = readJson(manifestPath);
  if (manifest.version !== pkg.version) throw new Error("Package version and release manifest disagree");
  const manifestHash = hash(readFileSync(manifestPath)).slice(0, 12);
  const dest = path.join(dataRoot(), `${pkg.version}-${manifestHash}`);
  assertManagedPath(dest);
  const hasDeps = hasRuntimeDependencies(pkgDir);
  if (!hasDeps) throw new Error("MCP runtime dependencies are missing; install the release package before setup");
  if (dry) {
    // Say what the real run does: a staged release is verified, not copied again.
    log(existsSync(dest) ? `[dry-run] payload already staged at ${dest}; would verify it`
      : `[dry-run] would copy payload -> ${dest} (vendor, src, package.json${hasDeps ? ", node_modules" : ""})`);
    let current = null;
    try { current = linkTarget(); } catch { /* the real run refuses it */ }
    log(current === dest ? `[dry-run] ${currentLink()} already points at ${dest}` : `[dry-run] would point symlink ${currentLink()} -> ${dest}`);
    return dest;
  }
  // Verify the source artifact before staging. Never replace an immutable
  // release directory in place: old processes and rollback keep using it.
  const verify = (root) => {
    for (const [prefix, files] of [["vendor", manifest.files], ["", manifest.packageFiles || {}]])
      for (const [name, expected] of Object.entries(files)) {
        const base = path.join(root, prefix), file = path.resolve(base, name);
        if (!file.startsWith(base + path.sep) || hash(readFileSync(file)) !== expected)
          throw new Error(`Release payload verification failed: ${name} in ${root}`);
      }
  };
  verify(pkgDir);
  if (existsSync(dest)) {
    if (readFileSync(path.join(dest, "vendor/release.json"), "utf8") !== readFileSync(manifestPath, "utf8"))
      throw new Error(`Release path collision: ${dest}`);
    verify(dest);
    if (!hasRuntimeDependencies(dest, { localOnly: true }))
      throw new Error("Installed MCP dependencies are missing. Use the retained release archive to uninstall --purge, then setup again; runtime state is preserved.");
    return dest;
  }
  const tmp = dest + `.tmp-${process.pid}`;
  rmSync(tmp, { recursive: true, force: true });
  mkdirSync(tmp, { recursive: true });
  for (const item of ["vendor", "src", "package.json", "LICENSE"]) cpSync(path.join(pkgDir, item), path.join(tmp, item), { recursive: true, verbatimSymlinks: true });
  for (const file of ["cli.mjs", "com8.mjs"]) chmodSync(path.join(tmp, "src", file), 0o755);
  if (hasDeps) copyRuntimeDependencies(pkgDir, tmp);
  // The release's plugin launcher is relative to its bundled Node source.
  // Keep it immutable so repeat setup verifies the same release hashes.
  renameSync(tmp, dest);
  log(`payload staged -> ${dest}`);
  return dest;
}

function readSettings() {
  const p = clientConfig("claude", settingsPath()).file;
  if (!existsSync(p)) return {};
  try { return JSON.parse(readFileSync(p, "utf8")); }
  catch { throw new Error(`refusing to touch unparsable ${p} — fix it first`); }
}

function writeSettings(obj, dry, why) {
  const config = clientConfig("claude", settingsPath());
  const p = config.file, where = describeConfig(config);
  if (dry) { log(`[dry-run] would ${why} in ${where}`); return; }
  mkdirSync(path.dirname(p), { recursive: true, mode: 0o700 });
  const hadSettings = existsSync(config.write);
  // The backup holds what the file (a link's target) held. It sits beside settingsPath(), never in the folder a link
  // leads to, such as a dotfiles repository.
  if (hadSettings) writeFileSync(`${p}.communicate-backup-${process.hrtime.bigint()}-${process.pid}`, readFileSync(config.write), { mode: 0o600, flag: "wx" });
  // Replaced in one step beside the file itself, so a link keeps leading to it. The temporary file has a name nobody
  // can guess, and a linked file's mode is set through its descriptor, so nothing follows a name swapped meanwhile.
  const temp = `${config.write}.tmp-${process.pid}-${randomBytes(6).toString("hex")}`;
  const fd = openSync(temp, "wx", 0o600);
  try {
    if (config.link) fchmodSync(fd, statSync(config.write).mode & 0o777);
    writeSync(fd, JSON.stringify(obj, null, 2) + "\n");
  } finally { closeSync(fd); }
  renameSync(temp, config.write);
  log(`${why} in ${where} (${hadSettings ? "private backup written" : "private file created"})`);
}

function claudePlugin() {
  const result = clientExec("claude", ["plugin", "list", "--json"]);
  let rows;
  try { rows = result.status === 0 ? JSON.parse(result.stdout) : null; } catch {}
  if (!Array.isArray(rows)) throw new Error("Could not inspect Claude user-scope installed plugin state; no client changes made");
  if (rows.some((row) => row.id === PLUGIN_ID && row.scope !== "user"))
    throw new Error("Another Claude scope uses the COM8 plugin marketplace; preserve/manage that scope before replacing its shared registration");
  const matches = rows.filter((row) => row.id === PLUGIN_ID && row.scope === "user");
  if (matches.length > 1 || (matches.length && typeof matches[0].enabled !== "boolean"))
    throw new Error("Claude user-scope installed/enabled state is ambiguous; no client changes made");
  return { installed: matches.length === 1, enabled: matches[0]?.enabled ?? false };
}

function snapshotClaude() {
  const settings = readSettings();
  if (!executable("claude")) return { settings, available: false };
  const state = claudePlugin();
  if (state.installed && !settings.extraKnownMarketplaces?.[MARKET_ID])
    throw new Error("Installed Claude COM8 plugin has no restorable user marketplace; preserve its registration before setup");
  const restoreMarket = structuredClone(settings.extraKnownMarketplaces?.[MARKET_ID]);
  const source = restoreMarket?.source?.path;
  const mutable = path.resolve(currentLink());
  const aliases = [mutable];
  if (existsSync(path.dirname(mutable))) aliases.push(path.join(realpathSync(path.dirname(mutable)), path.basename(mutable)));
  // Old packages registered through `current`. Pin that managed pointer before
  // switching it, or uninstall would reinstall the new package as the original.
  // Ordinary user symlinks elsewhere remain entirely user-controlled.
  if (source && aliases.some((base) => path.resolve(source).startsWith(base + path.sep)))
    restoreMarket.source.path = realpathSync(source);
  return { settings, restoreMarket, ...state, available: true };
}

function checkClaudeOwnership(record, snapshot) {
  if (!record) return;
  if (typeof record.previousInstalled !== "boolean" || typeof record.previousPluginEnabled !== "boolean")
    throw new Error("Earlier installer did not record original Claude installed/enabled state. Preserve and manage that registration manually before retrying; no client changes made.");
  if (!snapshot.available || !snapshot.installed || !snapshot.enabled ||
      snapshot.settings.enabledPlugins?.[PLUGIN_ID] !== true ||
      snapshot.settings.extraKnownMarketplaces?.[MARKET_ID]?.source?.path !== record.marketRoot)
    throw new Error("Claude plugin registration or enablement changed after setup; user changes are preserved. Reconcile the owned registration before setup, rollback or uninstall.");
}

// The plugins this release's marketplace provides. Another plugin enabled under
// the same marketplace name stops resolving once that registration points here.
const shippedPlugins = () => JSON.parse(readFileSync(path.join(pkgDir, "vendor/plugins/.claude-plugin/marketplace.json"), "utf8"))
  .plugins.map((plugin) => `${plugin.name}@${MARKET_ID}`);

// The plugin IDs a local marketplace lists, or null when its list cannot be read (another kind of source, or none).
function marketplacePlugins(source) {
  if (source?.source !== "directory" || !source.path) return null;
  try {
    const plugins = JSON.parse(readFileSync(path.join(source.path, ".claude-plugin/marketplace.json"), "utf8")).plugins;
    return Array.isArray(plugins) ? new Set(plugins.map((plugin) => `${plugin.name}@${MARKET_ID}`)) : null;
  } catch { return null; }
}

function claudeInstall(dry, integration) {
  const marketRoot = integration ? path.join(integration.root, "plugins") : path.join(currentLink(), "vendor", "plugins");
  log(`Claude configuration: ${path.dirname(settingsPath())}${process.env.CLAUDE_CONFIG_DIR ? " (CLAUDE_CONFIG_DIR)" : ""}`);
  if (!executable("claude")) { log("Claude CLI unavailable; rerun com8 setup --claude after installing it."); return false; }
  const s = readSettings();
  const previous = s.extraKnownMarketplaces?.[MARKET_ID]?.source;
  const previousSource = previous?.path || previous?.repo || previous?.url;
  if (previousSource && previousSource !== marketRoot) {
    const shipped = new Set(shippedPlugins());
    const missing = Object.entries(s.enabledPlugins || {})
      .filter(([id, enabled]) => enabled === true && id.endsWith(`@${MARKET_ID}`) && !shipped.has(id)).map(([id]) => id);
    // Only a plugin the previous marketplace lists stops resolving because of this run; one it does not list was
    // already unresolved. When its list cannot be read, the warning does not blame this run.
    const listed = marketplacePlugins(previous);
    const stranded = listed ? missing.filter((id) => listed.has(id)) : missing;
    if (stranded.length)
      log(`warning: ${dry ? "setup would replace" : "replacing"} the existing Claude marketplace "${MARKET_ID}" (${previousSource}). ` +
        (listed ? `These enabled plugins come from it and stop resolving while COM8 is installed: ${stranded.join(", ")}. `
          : `Its plugin list could not be read. These enabled plugins are not in COM8's marketplace, so they do not resolve while COM8 is installed (they may not have resolved before either): ${stranded.join(", ")}. `) +
        `They stay enabled in ${settingsPath()}; com8 uninstall restores the previous marketplace.`);
  }
  // add, replace (naming what was there) or rewrite unchanged: the plan says which.
  const market = `extraKnownMarketplaces.${MARKET_ID}`;
  const change = !previous ? `add ${market}` : previousSource === marketRoot ? `rewrite ${market} (unchanged)`
    : `replace ${market} (was ${previousSource ?? "an entry without a source"})`;
  s.extraKnownMarketplaces = { ...(s.extraKnownMarketplaces || {}), [MARKET_ID]: { source: { source: "directory", path: marketRoot } } };
  s.enabledPlugins = { ...(s.enabledPlugins || {}), [PLUGIN_ID]: true };
  writeSettings(s, dry, `${change} + enabledPlugins["${PLUGIN_ID}"]`);
  const commands = [["plugin", "marketplace", "add", marketRoot], ["plugin", "update", PLUGIN_ID, "--scope", "user"]];
  if (dry) {
    for (const args of commands) log(`[dry-run] would run: claude ${args.join(" ")}`);
    return true;
  }
  const probe = spawnSync("claude", ["--version"], {stdio: "ignore", timeout: 30000});
  if (probe.error?.code === "ENOENT") {
    log("Claude CLI not found; after installing it, rerun this archive's communicate setup --claude.");
    return;
  }
  const run = (args) => spawnSync("claude", args, {encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], timeout: 30000}).status === 0;
  if (!run(commands[0])) throw new Error("Claude marketplace registration failed; rerun this archive's communicate setup --claude.");
  if (!run(commands[1]) && !run(["plugin", "install", PLUGIN_ID, "--scope", "user"]))
    throw new Error(`Claude plugin refresh failed; run claude plugin update ${PLUGIN_ID} --scope user.`);
  const expected = JSON.parse(readFileSync(path.join(marketRoot, "communicate", ".claude-plugin", "plugin.json"), "utf8")).version;
  const matches = () => {
    const listed = clientExec("claude", ["plugin", "list", "--json"]);
    try {
      const installed = listed.status === 0 ? JSON.parse(listed.stdout) : [];
      return Array.isArray(installed) && installed.some((p) => p.id === PLUGIN_ID && p.scope === "user" && p.version === expected);
    } catch { return false; }
  };
  // Some client versions treat changed build metadata as the same version.
  // Refresh that cache through its CLI, never by editing the client's registry.
  if (!matches() && !(run(["plugin", "uninstall", PLUGIN_ID, "--scope", "user"])
      && run(["plugin", "install", PLUGIN_ID, "--scope", "user"]) && matches()))
    throw new Error(`Claude plugin version verification failed; run claude plugin update ${PLUGIN_ID} --scope user.`);
  log("Claude plugin installed/refreshed via CLI. Restart Claude Code to load COM8's skills, commands, CLI, and MCP tools.");
  return true;
}

function claudeUninstall(dry, record = {}) {
  const s = readSettings();
  if (s.extraKnownMarketplaces?.[MARKET_ID]?.source?.path !== (record.marketRoot || path.join(currentLink(), "vendor/plugins"))) {
    log("kept Claude registration and released installer ownership: it no longer points at this installation"); return true;
  }
  if (!dry && !executable("claude")) { log("kept Claude registration: its CLI is unavailable to remove the registry entry"); return false; }
  const before = snapshotClaude();
  checkClaudeOwnership(record, before);
  const original = structuredClone(s);
  if (record.previousMarket) s.extraKnownMarketplaces[MARKET_ID] = record.previousMarket;
  else delete s.extraKnownMarketplaces[MARKET_ID];
  if (s.enabledPlugins?.[PLUGIN_ID] === true) {
    if (record.previousEnabled !== undefined) s.enabledPlugins[PLUGIN_ID] = record.previousEnabled;
    else delete s.enabledPlugins[PLUGIN_ID];
  }
  if (!dry) {
    const failures = restoreClaude({ settings: { extraKnownMarketplaces: { [MARKET_ID]: record.previousMarket }, enabledPlugins: { [PLUGIN_ID]: record.previousEnabled } },
      installed: record.previousInstalled, enabled: record.previousPluginEnabled, available: true });
    if (failures.length) {
      const compensation = restoreClaude(before);
      writeSettings(original, false, "retain installer ownership after incomplete Claude registry removal");
      throw new Error(`Claude registry restoration failed: ${failures.join("; ")}${compensation.length ? "; current registration recovery needs attention: " + compensation.join("; ") : "; current registration restored"}`);
    }
  }
  writeSettings(s, dry, "remove owned COM8 plugin settings (restore previous values)");
  return true;
}

function codexMarketplace(strict = false) {
  if (!executable("codex")) return null;
  const r = spawnSync("codex", ["plugin", "marketplace", "list", "--json"], { encoding: "utf8", timeout: 30000 });
  if (r.status !== 0) { if (strict) throw new Error("Could not inspect Codex marketplace ownership"); return null; }
  try {
    const rows = JSON.parse(r.stdout);
    return (Array.isArray(rows) ? rows : rows.marketplaces || []).find((m) => m.name === MARKET_ID) || null;
  } catch { if (strict) throw new Error("Could not parse Codex marketplace ownership"); return null; }
}
function codexPlugin() {
  const result = clientExec("codex", ["plugin", "list", "--marketplace", MARKET_ID, "--json"]);
  if (result.status !== 0) throw new Error("Could not inspect Codex installed plugin state; no client changes made");
  let rows;
  try { rows = JSON.parse(result.stdout); } catch { throw new Error("Could not parse Codex installed plugin state"); }
  if (!Array.isArray(rows.installed)) throw new Error("Codex plugin list must expose installed/enabled state; update Codex before setup");
  const matches = rows.installed.filter((row) => row.pluginId === PLUGIN_ID);
  if (matches.length > 1 || (matches.length && (matches[0].installed !== true || typeof matches[0].enabled !== "boolean")))
    throw new Error("Codex installed plugin state is ambiguous; no client changes made");
  return { installed: matches.length === 1, enabled: matches[0]?.enabled ?? false };
}

const codexRoot = (market) => market?.marketplaceSource?.source || market?.root;
const sameLocalRoot = (a, b) => typeof a === "string" && typeof b === "string" &&
  (existsSync(a) ? realpathSync(a) : path.resolve(a)) === (existsSync(b) ? realpathSync(b) : path.resolve(b));
async function snapshotCodex({ preflight = true } = {}) {
  if (!executable("codex")) return null;
  clientConfig("codex", codexConfigPath());
  // Codex rejects an explicit CODEX_HOME that does not exist, even for list.
  // Do this only during selected client setup/restoration, after path checks;
  // dry-run and doctor must not create a client home. Existing modes stay intact.
  mkdirSync(codexHome(), { recursive: true, mode: 0o700 });
  const market = codexMarketplace(true), plugin = codexPlugin();
  if (market && market.marketplaceSource?.sourceType !== "local")
    throw new Error("Codex COM8 marketplace is not a verified local source; preserve/export it before switching installations");
  if (plugin.installed && !market) throw new Error("Installed Codex COM8 plugin has no restorable marketplace; no client changes made");
  return { market, ...plugin, settings: await readCodexSettings({ preflight }) };
}

function checkCodexOwnership(record, snapshot) {
  if (!record) return;
  if (!record.original || !("ownedSettings" in record))
    throw new Error("Earlier installer did not record original Codex plugin settings. Preserve the current configuration and restore/manage its registration manually before retrying; no client changes made.");
  if (!sameLocalRoot(codexRoot(snapshot?.market), record.marketRoot) || !snapshot?.installed ||
      !isDeepStrictEqual(snapshot.settings, record.ownedSettings))
    throw new Error("Codex plugin registration or settings changed after setup. User edits are preserved; reconcile the owned registration/settings before setup, rollback or uninstall.");
}

async function codexInstall(dry, integration, before) {
  const config = clientConfig("codex", codexConfigPath());
  log(`Codex configuration: ${codexHome()}${process.env.CODEX_HOME ? " (CODEX_HOME)" : ""}${config.link ? `; config.toml is a symlink, so Codex is given ${config.link.target} to write` : ""}`);
  const marketRoot = integration?.root || path.join(currentLink(), "vendor");
  const cmds = [["plugin", "marketplace", "add", marketRoot], ["plugin", "add", PLUGIN_ID]];
  // A dry run executes no client binary: it looks the CLI up on PATH.
  if (!(dry ? executable("codex") : hasCodex())) {
    log("codex CLI not found — run these once it is installed:");
    for (const c of cmds) log(`  codex ${c.join(" ")}`);
    log("After installing Codex, rerun this archive's communicate setup --codex to register its local MCP payload.");
    return false;
  }
  for (const c of cmds) {
    if (dry) { log(`[dry-run] would run: codex ${c.join(" ")}`); continue; }
    const r = clientExec("codex", c);
    const out = (r.stdout || "") + (r.stderr || "");
    if (r.status === 0) log(`codex ${c.join(" ")} — ok`);
    else {
      // Switching a registered checkout to this release is explicit setup.
      if (c[1] === "marketplace" && c[2] === "add") {
        clientExec("codex", ["plugin", "marketplace", "remove", MARKET_ID]);
        if (clientExec("codex", c).status === 0) continue;
      }
      throw new Error(`codex ${c.join(" ")} failed (${out.trim().slice(0, 200)})`);
    }
  }
  if (!dry) {
    // `plugin add` enables a plugin. Keep every prior per-tool policy and
    // restore only the installer-owned enabled change on later uninstall.
    const wanted = { ...(before?.settings || {}), enabled: true };
    const current = await readCodexSettings();
    if (!isDeepStrictEqual(current, wanted) && !isDeepStrictEqual(current, { enabled: true }))
      throw new Error("Codex plugin settings changed during registration; refusing to replace custom settings");
    await writeCodexSettings(wanted, current);
    const installed = codexPlugin();
    if (!installed.installed || !installed.enabled) throw new Error("Codex plugin did not become installed and enabled");
  }
  log("Codex: start a NEW thread to see the skills and MCP tools.");
  return true;
}

async function codexUninstall(dry, record = {}) {
  clientConfig("codex", codexConfigPath());
  if (!executable("codex")) { log("kept Codex registration: its CLI is unavailable to verify ownership"); return false; }
  const market = codexMarketplace(true);
  const ownedRoot = record.marketRoot || path.join(currentLink(), "vendor");
  if (!market || !sameLocalRoot(codexRoot(market), ownedRoot)) {
    log("kept Codex registration and released installer ownership: it no longer points at this installation"); return true;
  }
  const before = await snapshotCodex();
  checkCodexOwnership(record, before);
  if (dry) { log("[dry-run] would restore original Codex marketplace, installation and plugin settings"); return true; }
  const failures = await restoreCodex(record.original);
  if (failures.length) {
    const compensation = await restoreCodex(before);
    throw new Error(`Codex original state restoration failed; installer ownership retained. ${failures.join("; ")}${compensation.length ? "; current registration recovery needs attention: " + compensation.join("; ") : "; current registration restored"}`);
  }
  log("Codex original marketplace, installation and plugin settings restored");
  return true;
}

async function restoreCodex(snapshot) {
  // CLI-owned registry files are never edited directly.
  if (!snapshot) return [];
  const failures = [];
  try {
    const currentSettings = await readCodexSettings();
    const expected = [snapshot.settings, { ...(snapshot.settings || {}), enabled: true }, { enabled: true }, null];
    if (!expected.some((settings) => isDeepStrictEqual(currentSettings, settings)))
      throw new Error("Codex plugin settings changed during activation; user edits preserved, reconcile the registration manually");
    if (codexPlugin().installed && clientExec("codex", ["plugin", "remove", PLUGIN_ID]).status !== 0)
      throw new Error("Codex plugin removal failed");
    if (codexMarketplace(true) && clientExec("codex", ["plugin", "marketplace", "remove", MARKET_ID]).status !== 0)
      throw new Error("Codex marketplace removal failed");
    const previous = codexRoot(snapshot.market);
    if (previous && clientExec("codex", ["plugin", "marketplace", "add", previous]).status !== 0)
      throw new Error("Codex marketplace restoration failed");
    if (snapshot.installed && clientExec("codex", ["plugin", "add", PLUGIN_ID]).status !== 0)
      throw new Error("Codex installed plugin restoration failed");
    const current = await readCodexSettings();
    // Removal must leave either no table or the freshly-added default table.
    if (current !== null && !isDeepStrictEqual(current, { enabled: true }))
      throw new Error("Codex plugin settings changed during restoration; user edits preserved");
    await writeCodexSettings(snapshot.settings, current);
    const after = codexPlugin();
    if (after.installed !== snapshot.installed || after.enabled !== snapshot.enabled)
      throw new Error("Codex installed/enabled state did not restore exactly");
  } catch (error) { failures.push(error.message); }
  return failures;
}

function restoreClaude(snapshot) {
  if (!snapshot?.available) return [];
  const settings = snapshot.settings;
  const failures = [];
  const run = (args) => {
    if (clientExec("claude", args).status !== 0) failures.push(`claude ${args.join(" ")}`);
  };
  // Removal of a missing plugin is harmless; the marketplace operation below
  // is the registration boundary whose success must be checked.
  clientExec("claude", ["plugin", "uninstall", PLUGIN_ID, "--scope", "user"]);
  run(["plugin", "marketplace", "remove", MARKET_ID]);
  const market = snapshot.restoreMarket || settings.extraKnownMarketplaces?.[MARKET_ID];
  if (market) {
    const source = market.source?.path || market.source?.repo || market.source?.url;
    if (!source) failures.push("previous Claude marketplace has an unsupported source; restore its saved settings manually");
    else {
      run(["plugin", "marketplace", "add", source]);
      if (snapshot.installed) {
        run(["plugin", "install", PLUGIN_ID, "--scope", "user"]);
        try {
          const state = claudePlugin();
          // Claude treats an already-enabled/disabled operation as an error.
          if (state.installed && state.enabled !== snapshot.enabled)
            run(["plugin", snapshot.enabled ? "enable" : "disable", PLUGIN_ID, "--scope", "user"]);
        } catch (error) { failures.push(error.message); }
      }
    }
  }
  try {
    const restored = claudePlugin();
    if (restored.installed !== snapshot.installed || restored.enabled !== snapshot.enabled)
      failures.push("Claude user-scope installed/enabled state did not restore exactly");
  } catch (error) { failures.push(error.message); }
  return failures;
}

function restoreService(record) {
  unloadService(record);
  if (record.backup) {
    cpSync(record.backup, record.path);
    if (record.previousMode !== undefined) chmodSync(record.path, record.previousMode);
    loadService(record, { active: record.previousActive ?? true, enabled: record.previousEnabled ?? true,
      unitFileState: record.previousUnitFileState, domain: record.previousDomain });
  } else rmSync(record.path, { force: true });
}

// Uninstall keeps people's data; say exactly what stays and where.
function remainingAfterUninstall() {
  const lines = [];
  const busDir = busStateDir();
  if (existsSync(busDir)) {
    const bus = inspectBus({ offline: true });
    lines.push(bus.configured && !bus.local
      ? `bus: this device stays enrolled at ${bus.hub}; its credential and registrations remain in ${busDir}. Its agents stay listed there until they leave or the hub administrator revokes this device.`
      : `bus: local registrations and messages remain in ${busDir}`);
  }
  const models = process.env.COM8_MODEL_CONFIG || path.join(process.env.XDG_CONFIG_HOME || path.join(home(), ".config"), "com8/models");
  if (existsSync(models)) lines.push(`model connections and their keys remain in ${models}`);
  const claudeDir = path.dirname(settingsPath());
  const backups = existsSync(claudeDir) ? readdirSync(claudeDir).filter((name) => name.startsWith("settings.json.communicate-backup-")).length : 0;
  if (backups) lines.push(`${backups} private Claude settings backup${backups === 1 ? "" : "s"} remain in ${claudeDir} (settings.json.communicate-backup-*)`);
  const kept = antigravityLeftovers(readJson(ledgerPath()).clients?.antigravity);
  if (kept.length) lines.push(`${kept.length} earlier Antigravity plugin${kept.length === 1 ? "" : "s"} that COM8 set aside and no longer uses remain${kept.length === 1 ? "s" : ""} in ${path.dirname(kept[0])}`);
  return lines;
}

// node, python3, tmux and the login shell with their owners: every row in a plan, otherwise only the warnings.
function showTools({ all }) {
  const tools = toolReport();
  if (all) {
    log("Tools COM8 runs, as found on PATH:");
    for (const tool of tools) log(`  ${tool.name.padEnd(12)} ${tool.line}`);
  }
  for (const tool of tools) if (tool.warning) log(`warning: ${tool.warning}`);
}

// A client this installation registered that this run leaves as it is keeps the copy of an earlier setup: say so.
function notRefreshed(f) {
  const clients = readJson(ledgerPath()).clients || {}, lines = [];
  for (const [id, label, flag] of [["claude", "Claude Code", "--claude"], ["codex", "Codex", "--codex"], ["antigravity", "Antigravity CLI", "--antigravity"]]) {
    const record = clients[id];
    if (!record || (id === "antigravity" ? f.antigravity || !f.noClients : f[id])) continue;
    const held = id === "antigravity" ? `COM8's plugin ${record.version || "from an earlier setup"}` : record.marketRoot ? `registered to ${record.marketRoot}` : "registered by an earlier setup";
    lines.push(`note: ${label} stays ${held}; this run does not refresh it (com8 update ${flag} does)`);
  }
  return lines;
}

// Each selected client's file, checked before anything changes. A refusal is kept to show in the plan, then stops
// setup: { claude: config | { file, refusal }, codex: ... }.
function clientConfigs(f) {
  const found = {};
  for (const [client, selected, file] of [["claude", f.claude, settingsPath()], ["codex", f.codex, codexConfigPath()]]) {
    if (!selected) continue;
    try { found[client] = clientConfig(client, file); }
    catch (error) { if (!(error instanceof ClientConfigRefusal)) throw error; found[client] = { file, refusal: error }; }
  }
  return found;
}
function refusalMessage(refused) {
  const names = refused.map((config) => config.refusal.client);
  const options = [["claude", "--claude", "Claude Code"], ["codex", "--codex", "Codex"]].filter(([id]) => !names.includes(id))
    .map(([, flag, label]) => `com8 setup ${flag} registers only ${label}`);
  options.push("com8 setup --no-clients installs COM8 without registering a client");
  return [...refused.map((config) => config.refusal.message), `Nothing was changed. Fix that and run setup again, or: ${options.join("; ")}.`].join("\n");
}

// Plain `com8 setup` without a terminal applies its default selection, which
// automation relies on. Say what that selection does before changing anything.
// Any other run shows the same plan before it refuses a client's file.
function showDefaultPlan(f, configs = {}, { narrated = true } = {}) {
  const saved = readJson(ledgerPath());
  log(narrated ? "No interactive terminal, so setup applies its default plan:" : "Setup plan:");
  log(`  - stage COM8 ${pkg.version} in ${dataRoot()} and make it current`);
  // Plain setup registers the default clients even where an earlier setup chose fewer; update keeps that choice.
  const added = narrated && existsSync(ledgerPath()) ? [["claude", "Claude Code"], ["codex", "Codex"]]
    .filter(([id]) => f[id] && !saved.clients?.[id] && executable(id)).map(([, label]) => label) : [];
  if (added.length) log(`  - note: this installation has not registered ${added.join(" or ")}; plain setup adds ${added.length > 1 ? "them" : "it"}, while com8 update keeps the registered clients`);
  const client = (id, label, cli, where) => {
    if (configs[id]?.refusal) log(`  - ${label}: setup refuses to write ${configs[id].file} (why below)`);
    else log(executable(cli) ? `  - register COM8 with ${label} (${configs[id] ? describeConfig(configs[id]) : where})` : `  - skip ${label}: its CLI is not on PATH`);
  };
  if (f.claude) client("claude", "Claude Code", "claude", settingsPath());
  if (f.codex) client("codex", "Codex", "codex", codexHome());
  if (f.antigravity || saved.clients?.antigravity) log(executable("agy") ? `  - install the COM8 plugin in Antigravity CLI (${antigravityStore()})` : "  - skip Antigravity CLI: agy is not on PATH");
  log(!f.noService && (f.service || saved.service) ? "  - refresh the installed daemon service" : "  - leave the daemon service unchanged");
  log(`  - this device's COM8 name: ${deviceLine()}`);
  showTools({ all: true });
  log("Preview without changes: com8 setup --dry-run. Choose clients with --claude, --codex, --antigravity or --no-clients, or run com8 setup in a terminal for guided setup.");
}

export async function runSetup(argv, { narratePlan = false, update = false, shellPath } = {}) {
  if (wantsHelp(argv)) return printHelp(argv.includes("--uninstall") ? "uninstall" : "setup");
  const f = parseFlags(argv, { update });
  if (f.fromRecord) {
    // update with no client named keeps the clients this installation registered: a person who chose --no-clients,
    // or one client, keeps that choice. With no installation recorded yet it registers the default clients.
    const recorded = existsSync(ledgerPath()) ? readJson(ledgerPath()).clients || {} : null;
    f.claude = recorded ? !!recorded.claude : true;
    f.codex = recorded ? !!recorded.codex : true;
    if (recorded && !f.claude && !f.codex && !recorded.antigravity)
      log("This installation has no client registered, and update keeps it so. com8 setup --claude or --codex registers one.");
  }
  const configs = f.uninstall ? {} : clientConfigs(f);
  const refused = Object.values(configs).filter((config) => config.refusal);
  if (!f.dryRun && !f.uninstall && (narratePlan || refused.length)) showDefaultPlan(f, configs, { narrated: narratePlan });
  if (refused.length && !f.dryRun) throw new Error(refusalMessage(refused));
  if (!f.uninstall && f.antigravity) assertManagedPath(antigravityStore());
  if (!f.uninstall) for (const line of notRefreshed(f)) log(line);
  if (f.dryRun) {
    if (f.uninstall) {
      log(`[dry-run] would remove only owned registrations and executable links; preserve ${stateRoot()}`);
      if (!f.selective && existsSync(busStateDir()))
        log("[dry-run] would stop the bus worker and any owned local broker; registrations and enrollment are kept");
      const saved = readJson(ledgerPath());
      if (!f.selective) await uninstallService(saved.service, true);
      if (!f.selective) uninstallBusWorkerService(true, { log });
    } else {
      stabilize(true);
      const saved = readJson(ledgerPath());
      const antigravity = f.antigravity || (!f.noClients && !!saved.clients?.antigravity);
      const integration = (f.claude || f.codex || antigravity) ? buildIntegration(pkgDir, { dry: true }) : null;
      if (f.claude) {
        if (configs.claude.refusal) log(`[dry-run] would refuse Claude Code: setup will not write ${configs.claude.file} (why below)`);
        else claudeInstall(true, integration);
      }
      if (f.codex) {
        if (configs.codex.refusal) log(`[dry-run] would refuse Codex: setup will not write ${configs.codex.file} (why below)`);
        else await codexInstall(true, integration);
      }
      if (antigravity) antigravityPlan(integration, saved.clients?.antigravity, { named: f.antigravity, log });
      if (!f.noService && (f.service || saved.service)) await installService(true, undefined, saved.service, { inherit: f.serviceInherit, newPath: f.serviceNewPath, serviceDomain: f.serviceDomain });
      log(`[dry-run] this device's COM8 name: ${deviceLine()}`);
      showTools({ all: true });
      if (refused.length) throw new Error(refusalMessage(refused));
    }
    return;
  }
  if (!f.uninstall && !narratePlan) showTools({ all: false });
  // Client CLIs write these files too; say afterwards if one replaced a link.
  const watched = [f.claude && settingsPath(), f.codex && codexConfigPath()].filter(Boolean).map(watchLink);
  try { await withInstallLock(async () => {
    const saved = readJson(ledgerPath(), { schema: 1, releases: [], clients: {}, links: {} });
    saved.clients ||= {}; saved.links ||= {}; saved.releases ||= []; saved.integrations ||= [];
    if (f.uninstall) {
      const inspectClients = Object.keys(saved.clients).length > 0 || saved.integrations.length > 0;
      if (f.claude && saved.clients.claude && claudeUninstall(false, saved.clients.claude)) {
        delete saved.clients.claude; writeJson(ledgerPath(), saved);
      }
      if (f.codex && saved.clients.codex && await codexUninstall(false, saved.clients.codex)) {
        delete saved.clients.codex; writeJson(ledgerPath(), saved);
      }
      // Named, or part of a full uninstall; --no-clients leaves every client alone. Its record changes in `saved` only
      // once the ledger holds the change: when a write fails, the rest of the uninstall goes on from the record the
      // ledger still holds, and a later write keeps it.
      const recordAntigravity = (record) => {
        const next = { ...saved, clients: { ...saved.clients } };
        if (record) next.clients.antigravity = record; else delete next.clients.antigravity;
        writeJson(ledgerPath(), next);
        if (record) saved.clients.antigravity = record; else delete saved.clients.antigravity;
      };
      if ((f.antigravity || (!f.selective && !f.noClients)) && saved.clients.antigravity &&
          antigravityUninstall(saved.clients.antigravity, { named: f.antigravity, log, integrations: saved.integrations, save: recordAntigravity })) {
        delete saved.clients.antigravity; writeJson(ledgerPath(), saved);
      }
      if (!f.selective && await uninstallService(saved.service)) { delete saved.service; writeJson(ledgerPath(), saved); }
      // Unload any supervised bus worker unit before stopping the worker so launchd/systemd does not relaunch it.
      if (!f.selective) {
        try { uninstallBusWorkerService(false, { log }); }
        catch { log("warning: could not remove the supervised bus worker service; run com8 bus worker uninstall"); }
      }
      // An uninstalled machine must not keep polling a hub or delivering messages.
      if (!f.selective) {
        try {
          const stopped = stopBus();
          if (stopped) log(stopped === "stopped" ? "stopped the bus worker and any owned local broker" : "the bus worker and local broker are stopping");
        } catch { log("warning: could not stop the bus worker; run com8 bus stop"); }
      }
      if (!f.selective) for (const [file, target] of Object.entries(saved.links)) {
        try {
          if (readlinkSync(file) === target) { rmSync(file); delete saved.links[file]; }
          else { log(`kept changed executable link and released ownership: ${file}`); delete saved.links[file]; }
        } catch (e) { delete saved.links[file]; if (e.code !== "ENOENT") log(`kept user-owned executable: ${file}`); }
      }
      if (!f.selective && !Object.keys(saved.clients).length && saved.integrations.length) {
        const roots = [readSettings().extraKnownMarketplaces?.[MARKET_ID]?.source?.path, codexMarketplace()?.root].filter(Boolean);
        saved.integrations = saved.integrations.filter((item) => {
          if (roots.some((root) => root === item.root || root.startsWith(item.root + path.sep))) {
            log(`kept client integration still referenced by a registration: ${item.root}`); return true;
          }
          return !removeIntegration(item);
        });
        if (!saved.integrations.some((item) => item.root === saved.integration?.root)) delete saved.integration;
      }
      // Persist successful detachments even when a later purge precondition
      // refuses deletion. A retry must reflect what was actually removed.
      writeJson(ledgerPath(), saved);
      if (f.purge) {
        if (f.selective || Object.keys(saved.clients).length || saved.service || Object.keys(saved.links).length || saved.integrations.length)
          throw new Error("Cannot purge while integrations remain; inspect ownership changes with com8 doctor");
        const runtime = path.resolve(stateRoot());
        const registered = inspectClients ? [readSettings().extraKnownMarketplaces?.[MARKET_ID]?.source?.path,
          codexMarketplace()?.root].filter(Boolean).map((entry) => path.resolve(entry)) : [];
        const running = await daemonRequest();
        for (const release of saved.releases) {
          const resolved = path.resolve(release);
          assertManagedPath(resolved);
          if (path.dirname(resolved) !== path.resolve(dataRoot()) || !existsSync(path.join(resolved, "vendor/release.json")))
            throw new Error(`Refusing unrecognized release directory: ${release}`);
          if (runtime === resolved || runtime.startsWith(resolved + path.sep)) throw new Error("Runtime state is inside a release; move it before purging code");
          if (registered.some((entry) => entry === resolved || entry.startsWith(resolved + path.sep)))
            throw new Error(`A client still references retained release ${resolved}; detach it before purge`);
          const loadedSource = running?.self?.source_file;
          if (loadedSource && (path.resolve(loadedSource).startsWith(resolved + path.sep) ||
              (existsSync(resolved) && path.resolve(loadedSource).startsWith(realpathSync(resolved) + path.sep))))
            throw new Error("A running daemon still uses a retained release; stop it explicitly before purging code");
        }
        switchCurrent(null);
        for (const release of saved.releases) rmSync(release, { recursive: true, force: true });
        saved.current = null; saved.previous = null; saved.releases = [];
        delete saved.source;
      }
      writeJson(ledgerPath(), saved);
      log(`uninstalled owned integrations; identities, mail, credentials and configuration preserved at ${stateRoot()}`);
      if (!f.purge) log(`release payloads retained at ${dataRoot()} for rollback/reinstall`);
      if (!f.selective) for (const line of remainingAfterUninstall()) log(line);
      return;
    }
    // The service's Python and, on a Mac, its launchd domain are checked here,
    // before setup stages or changes anything, so a refusal changes nothing.
    if (!f.noService && (f.service || saved.service)) servicePreflight(saved.service, f.serviceDomain);
    const previous = linkTarget();
    const claudeBefore = f.claude ? snapshotClaude() : null;
    const before = claudeBefore?.settings || {};
    if (claudeBefore) checkClaudeOwnership(saved.clients.claude, claudeBefore);
    const codexBefore = f.codex ? await snapshotCodex() : null;
    if (f.codex && codexBefore) checkCodexOwnership(saved.clients.codex, codexBefore);
    // The client keeps a copy of the plugin, so a copy that is owned follows every setup and update. Null when
    // the client is left alone in this run: not asked for, its CLI missing, or, when it was not named, changed.
    // Its record is written as the client changes, not only at the end: `saved` is what the ledger holds until then.
    const saveAntigravity = (record) => {
      if (record) saved.clients.antigravity = record; else delete saved.clients.antigravity;
      writeJson(ledgerPath(), saved);
    };
    const antigravity = f.antigravity || (!f.noClients && !!saved.clients.antigravity)
      ? antigravityRun(saved.clients.antigravity, { named: f.antigravity, log, save: saveAntigravity, integrations: saved.integrations }) : null;
    const dest = stabilize(false);
    // Completed staging is owned even if activation later fails. Keep it
    // inspectable and purgeable without claiming it is the active release.
    saved.releases = [...new Set([...saved.releases, dest])];
    writeJson(ledgerPath(), saved);
    const next = structuredClone(saved);
    const integration = (f.claude || f.codex || antigravity) ? buildIntegration(dest) : saved.integration;
    if (integration && !saved.integrations.some((item) => item.root === integration.root)) {
      saved.integrations.push(integration);
      writeJson(ledgerPath(), saved);
    }
    const bins = path.join(dataRoot(), "bin");
    assertManagedPath(bins);
    const linksBefore = new Map();
    for (const [name, entry] of [["com8", "com8.mjs"], ["communicate", "cli.mjs"]]) {
      const file = path.join(bins, name), target = `../current/src/${entry}`;
      let existing = null;
      try { existing = readlinkSync(file); }
      catch (e) { if (e.code !== "ENOENT") throw new Error(`Refusing to replace user-owned executable: ${file}`); }
      if (existing !== null && existing !== target && existing !== saved.links[file])
        throw new Error(`Refusing to replace user-owned executable: ${file}`);
      linksBefore.set(file, existing);
      next.links[file] = target;
    }
    let serviceChanged = false, codexChanged = false, claudeChanged = false;
    try {
      switchCurrent(dest);
      claudeChanged = !!claudeBefore?.available;
      if (f.claude && claudeInstall(false, integration)) {
        next.clients.claude ||= { previousMarket: claudeBefore.restoreMarket,
          previousMarketLiteral: isDeepStrictEqual(claudeBefore.restoreMarket, before.extraKnownMarketplaces?.[MARKET_ID]) ? undefined : before.extraKnownMarketplaces?.[MARKET_ID],
          previousEnabled: before.enabledPlugins?.[PLUGIN_ID], previousInstalled: claudeBefore.installed,
          previousPluginEnabled: claudeBefore.enabled };
        next.clients.claude.marketRoot = path.join(integration.root, "plugins");
      }
      if (f.codex) {
        codexChanged = !!codexBefore;
        if (await codexInstall(false, integration, codexBefore)) {
          next.clients.codex ||= { original: codexBefore };
          next.clients.codex.marketRoot = integration.root;
          next.clients.codex.ownedSettings = await readCodexSettings();
        }
      }
      if (antigravity) {
        // What was there before the first setup is recorded once and put back by uninstall.
        const held = antigravity.install(integration);
        if (held) next.clients.antigravity = held; else delete next.clients.antigravity;
      }
      mkdirSync(bins, { recursive: true });
      for (const file of linksBefore.keys()) {
        rmSync(file, { force: true });
        symlinkSync(next.links[file], file);
      }
      if (!f.noService && (f.service || saved.service)) {
        next.service = await installService(false, () => switchCurrent(previous), saved.service, { inherit: f.serviceInherit, newPath: f.serviceNewPath, serviceDomain: f.serviceDomain });
        serviceChanged = next.service !== saved.service;
      }
      next.current = dest;
      if (previous && previous !== dest) next.previous = previous;
      next.releases = [...new Set([...next.releases, dest])];
      next.source = readJson(path.join(dest, "vendor/release.json")).source;
      if (integration) {
        next.integration = integration;
        if (!next.integrations.some((item) => item.root === integration.root)) next.integrations.push(integration);
      }
      writeJson(ledgerPath(), next);
      // The ledger is saved: this run's copy of what the client held is not needed, unless it is the original's.
      antigravity?.settle(next.clients.antigravity);
      log(`current -> ${dest}`);
      log(`CLI: ${path.join(bins, "com8")}`);
      // Activation is complete and recorded: a report that cannot be made must not undo it.
      try {
        for (const [key, text] of pathFindings("com8", "com8.mjs", shellPath))
          log(key === "link" ? `     ${text}` : `${key === "release" ? "com8 on PATH" : key}: ${text}`);
        const leftovers = homiLeftovers(shellPath).length;
        if (leftovers) log(`HOMI-era leftovers: ${leftovers} found; com8 doctor lists them with the steps to remove them by hand (COM8 never removes them)`);
      } catch (error) { log(`note: could not inspect com8 on PATH (${error.message}); com8 doctor reports it`); }
      log(serviceChanged ? "durable daemon service installed" : "daemon service unchanged; use com8 start or com8 setup --service when needed");
      log(`this device's COM8 name: ${deviceLine()}`);
      log("done — run the installed com8 doctor; local operation needs no hosted invitation.");
    } catch (error) {
      switchCurrent(previous);
      for (const [file, target] of linksBefore) {
        rmSync(file, { force: true });
        if (target !== null) symlinkSync(target, file);
      }
      if (serviceChanged) restoreService(next.service);
      // Restore just the keys this installer owns, preserving unrelated edits.
      const recoveryFailures = claudeChanged ? restoreClaude(claudeBefore) : [];
      if (claudeChanged) {
        const now = readSettings();
        for (const [parent, key] of [["extraKnownMarketplaces", MARKET_ID], ["enabledPlugins", PLUGIN_ID]]) {
          now[parent] ||= {};
          if (before[parent]?.[key] === undefined) delete now[parent][key];
          else now[parent][key] = before[parent][key];
        }
        writeSettings(now, false, "restore plugin settings after failed activation");
      }
      if (codexChanged) recoveryFailures.push(...await restoreCodex(codexBefore));
      // The ledger on disk is `saved`: the new one was never written. The step records what it leaves there.
      if (antigravity) recoveryFailures.push(...antigravity.recover());
      if (!recoveryFailures.length && integration?.created && !saved.integrations.some((item) => item.root === integration.root)) removeIntegration(integration);
      throw new Error(`Activation failed; previous payload restored. ${error.message}${recoveryFailures.length ? " Client registry recovery needs attention: " + recoveryFailures.join("; ") : ""}`);
    }
  }); } finally { for (const report of watched) { const line = report(); if (line) log(line); } }
}

function servicePreflight(record, serviceDomain) {
  const chosen = servicePython({ accepted: record?.pythonAccepted });
  if (chosen.note) log(chosen.note);
  const placement = launchdPreflight(record, serviceDomain);
  if (placement?.note) log(placement.note);
}

export async function runRollback(argv = []) {
  if (wantsHelp(argv)) return printHelp("rollback");
  if (argv.some((a) => a !== "--dry-run")) throw new Error("usage: com8 rollback [--dry-run]");
  const saved = readJson(ledgerPath());
  if (!saved.previous) throw new Error("No retained previous release to roll back to");
  const combined = existsSync(path.join(saved.previous, "vendor/release.json"));
  const priorPackage = readJson(path.join(saved.previous, "package.json"));
  const legacy = !combined && priorPackage.name === "@aadarwal/communicate" && /^0\.[12]\.\d+(?:[+-].*)?$/.test(priorPackage.version || "") &&
    ["src/cli.mjs", "vendor/bin/communicate", "vendor/plugins/communicate/.claude-plugin/plugin.json"].every((name) => existsSync(path.join(saved.previous, name)));
  if (!combined && !legacy) throw new Error("Previous installation is not a recognized retained COM8 or legacy Communicate payload; no changes made");
  // A historical communicate-only package never shipped the durable daemon.
  // Do not replace its service's code pointer with a directory lacking com8.py.
  if (legacy && saved.service) throw new Error("Legacy rollback requires restoring or removing the managed daemon service first; the old package has no durable kernel. No pointer or client changes made. Keep the retained new archive for lifecycle commands.");
  if (argv.includes("--dry-run")) { log(`[dry-run] would restore ${saved.previous}; identities and mail stay at ${stateRoot()}`); return; }
  const watched = [saved.clients?.claude && settingsPath(), saved.clients?.codex && codexConfigPath()].filter(Boolean).map(watchLink);
  try { await withInstallLock(async () => {
    if (saved.service) servicePreflight(saved.service);
    const from = linkTarget();
    // Read before switching anything. Legacy Communicate has no manifest, so omit source from the saved JSON.
    const restoredSource = combined ? readJson(path.join(saved.previous, "vendor/release.json")).source : undefined;
    const claudeBefore = saved.clients?.claude ? snapshotClaude() : null;
    if (claudeBefore) checkClaudeOwnership(saved.clients.claude, claudeBefore);
    const before = claudeBefore?.settings;
    const codexBefore = saved.clients?.codex ? await snapshotCodex() : null;
    if (saved.clients?.codex) {
      if (!codexBefore) throw new Error("Codex CLI is required to restore its owned registration; no changes made");
      checkCodexOwnership(saved.clients.codex, codexBefore);
    }
    const integration = Object.keys(saved.clients || {}).length ? buildIntegration(saved.previous) : null;
    // A release from before Antigravity CLI was supported has no plugin for it, and its code could never clear the
    // record: the record ends with this rollback. Otherwise the owned copy follows the release. A rollback cannot
    // name a client, so neither ever stops it.
    const antigravityRecord = saved.clients?.antigravity;
    const leaving = !!antigravityRecord && !antigravityShipped(integration);
    // The ledger on disk keeps the record from before the rollback until the rollback is written; only the client's
    // entry there is rewritten as the client changes.
    const saveAntigravity = (record) => {
      const disk = readJson(ledgerPath());
      disk.clients ||= {};
      if (record) disk.clients.antigravity = record; else delete disk.clients.antigravity;
      writeJson(ledgerPath(), disk);
    };
    const antigravity = antigravityRecord && !leaving
      ? antigravityRun(antigravityRecord, { named: false, log, save: saveAntigravity, integrations: saved.integrations }) : null;
    let codexChanged = false, claudeChanged = false, left = null;
    try {
      // The release being restored does not know this client and could not finish its record, so the client is changed
      // while the current release, which can, is still the one `com8` runs: a rollback cut off in this step leaves it so.
      if (leaving) {
        left = antigravityLeave(antigravityRecord, { log, save: saveAntigravity, integrations: saved.integrations });
        delete saved.clients.antigravity;
      }
      switchCurrent(saved.previous);
      if (saved.clients?.claude) {
        claudeChanged = true;
        claudeInstall(false, integration);
        saved.clients.claude.marketRoot = path.join(integration.root, "plugins");
      }
      if (saved.clients?.codex) {
        codexChanged = true;
        await codexInstall(false, integration, codexBefore);
        saved.clients.codex.marketRoot = integration.root;
        saved.clients.codex.ownedSettings = await readCodexSettings();
      }
      if (antigravity) {
        const held = antigravity.install(integration);
        if (held) saved.clients.antigravity = held; else delete saved.clients.antigravity;
      }
      if (saved.service) saved.service = await installService(false, () => switchCurrent(from), saved.service);
      saved.current = saved.previous; saved.previous = from;
      saved.source = restoredSource;
      if (integration) {
        saved.integration = integration; saved.integrations ||= [];
        if (!saved.integrations.some((item) => item.root === integration.root)) saved.integrations.push(integration);
      }
      writeJson(ledgerPath(), saved);
      // Only now that the ledger no longer needs them.
      left?.settle(null);
      antigravity?.settle(saved.clients?.antigravity);
      log(`rolled back to ${saved.current}; runtime state preserved`);
      if (legacy) log(`legacy Communicate ${priorPackage.version} restored; it has no combined com8 entry point. Use the retained new archive's bin/com8 for doctor, update, rollback or uninstall.`);
    } catch (error) {
      switchCurrent(from);
      const failures = claudeChanged ? restoreClaude(claudeBefore) : [];
      if (claudeChanged) {
        const now = readSettings();
        for (const [parent, key] of [["extraKnownMarketplaces", MARKET_ID], ["enabledPlugins", PLUGIN_ID]]) {
          now[parent] ||= {};
          if (before[parent]?.[key] === undefined) delete now[parent][key]; else now[parent][key] = before[parent][key];
        }
        writeSettings(now, false, "restore client settings after failed rollback");
      }
      if (codexChanged) failures.push(...await restoreCodex(codexBefore));
      // The ledger on disk is still the one from before the rollback; each step records what it leaves there.
      for (const step of [left, antigravity]) if (step) failures.push(...step.recover());
      if (!failures.length && integration?.created) removeIntegration(integration);
      throw new Error(`Rollback activation failed; original payload restored: ${error.message}${failures.length ? "; client registry recovery needs attention: " + failures.join("; ") : ""}`);
    }
  }); } finally { for (const report of watched) { const line = report(); if (line) log(line); } }
}

// Reading the launchers on PATH: each is identified from the package files beside it and never run. One older than
// the active release installs itself over it on setup or update (launchers before GUARD_SINCE without asking), so setup and
// doctor name the full path to use instead and the line or link that puts the active release's launcher first.
// Report only: COM8 changes no PATH and no shell file, and removes nothing it did not install.
const homeRelative = (dir) => dir === home() || dir.startsWith(home() + path.sep) ? "$HOME" + dir.slice(home().length) : dir;
const pathLine = (dir) => /["$`\\]/.test(dir) ? `export PATH=${quote(dir)}:"$PATH"` : `export PATH="${homeRelative(dir)}:$PATH"`;
const present = (file) => { try { lstatSync(file); return true; } catch { return false; } };
// The PATH being reported: the shell's, which guided setup passes on, since it runs setup and doctor with the
// directories of the tools it selected put first.
const pathDirs = (shellPath) => (shellPath ?? process.env.PATH ?? "").split(path.delimiter).filter(Boolean);
function firstOnPath(name, shellPath) {
  for (const dir of pathDirs(shellPath)) {
    const file = path.join(dir, name);
    // As a shell does, only an executable regular file (or a link to one) counts; a directory or a FIFO does not.
    try { accessSync(file, constants.X_OK); if (statSync(file).isFile()) return file; } catch {}
  }
  return null;
}
// A HOMI-era shim names homi in its link or its (small) text; COM8's launchers never do.
function homiShaped(file) {
  try {
    if (lstatSync(file).isSymbolicLink() && /homi/i.test(readlinkSync(file))) return true;
    const real = realpathSync(file);
    const stat = statSync(real);
    return stat.isFile() && stat.size <= 65536 && /homi/i.test(readFileSync(real, "utf8"));
  } catch { return false; }
}

function pathFindings(command, entry, shellPath) {
  const active = activeRelease(entry);
  if (!active) return [];
  const found = firstOnPath(command, shellPath), pkg = found ? launcherPackage(found) : null;
  if (pkg && pkg.dir === active.dir) return [];
  const out = [], own = active.launcher;
  if (pkg) {
    let owner = null;
    try { owner = statSync(pkg.real).uid; } catch {}
    const foreign = owner !== null && owner !== process.getuid(), order = compareVersions(pkg.version, active.version);
    const what = pkg.version ? `COM8 ${pkg.version} (${pkg.dir})` : homiShaped(found) ? "a HOMI-era shim, not a COM8 launcher" : "not the active release's launcher; no COM8 package files are beside it";
    out.push(["release", `${found} is ${what}${foreign ? ", owned by another account" : ""}` +
      (order === -1 ? `: OLDER than the active release COM8 ${active.version}`
        : order === 1 ? `: newer than the active release COM8 ${active.version}; activate it with ${quote(found)} update`
        : order === 0 ? ": the same version as the active release, from another copy" : "")]);
    // A newer copy needs activating, not avoiding; another copy of this version is harmless while it stays the user's.
    if (order === 1 || (order === 0 && !foreign)) return out;
    const guarded = compareVersions(pkg.version, GUARD_SINCE) !== -1;
    out.push(["warning", (order !== -1 ? "While that copy comes first on PATH, "
      : guarded ? `its setup and update refuse to install COM8 ${pkg.version} over ${active.version}, but launchers before ${GUARD_SINCE} do not. Until that copy is upgraded or removed from PATH, `
      : `its setup or update installs COM8 ${pkg.version} over ${active.version} without asking. Until that copy is upgraded or removed from PATH, `) +
      `run setup, update, uninstall, rollback and doctor by the full path of the active release's launcher: ${quote(own)}`]);
    if (order === -1 || foreign) out.push(["fix", foreign ? `${pkg.real} belongs to another account, so only that account can upgrade or remove it`
      : `upgrade or remove ${found}${pkg.real.includes(`${path.sep}Cellar${path.sep}`) ? " (a Homebrew copy: brew upgrade nonlocally/tap/com8, or brew uninstall it)" : ""}`]);
  }
  if (path.basename(own) !== command) return out;
  const bin = path.dirname(own), dirs = pathDirs(shellPath).map((dir) => path.resolve(dir));
  const ahead = found ? dirs.slice(0, Math.max(0, dirs.indexOf(path.resolve(path.dirname(found))))) : dirs;
  out.push(["fix", `${found ? `put ${command} from the active release first: ` : `${command} is not on PATH: `}add this line to your shell startup file: ${pathLine(bin)}`]);
  const link = ahead.find((dir) => {
    if (dir === bin || !(dir === home() || dir.startsWith(home() + path.sep)) || present(path.join(dir, command))) return false;
    try { const stat = statSync(dir); return stat.isDirectory() && stat.uid === process.getuid(); } catch { return false; }
  });
  if (link) out.push(["link", `or link it from ${link}, which ${found ? "comes earlier" : "is"} on PATH: ln -s ${quote(own)} ${quote(path.join(link, command))}`]);
  return out;
}

// What the HOMI-named releases (before 0.6.0) may have left: commands, a login service, state and an old payload.
// Listed with the step to remove each by hand (docs/INSTALL.md, "Leftovers from HOMI"); COM8 never removes them.
function homiLeftovers(shellPath) {
  const rows = [], seen = new Set();
  // A link that an earlier setup recorded in this installation's ledger is removed by com8 uninstall as well.
  let recorded = [];
  try { recorded = Object.keys(readJson(ledgerPath()).links || {}).map((link) => path.resolve(link)); } catch {}
  for (const dir of [...pathDirs(shellPath), path.join(home(), ".local/bin"), path.join(dataRoot(), "bin")])
    for (const name of ["homi", "communicate", "com8"]) {
      const file = path.join(path.resolve(dir), name);
      if (seen.has(file) || !present(file)) continue;
      // A homi command is a link or a regular file; a shim named communicate or com8 must also be HOMI-shaped.
      if (name === "homi" ? !(lstatSync(file).isSymbolicLink() || lstatSync(file).isFile()) : launcherPackage(file)?.version || !homiShaped(file)) continue;
      seen.add(file);
      let link = null, leads = true;
      try { if (lstatSync(file).isSymbolicLink()) link = readlinkSync(file); } catch {}
      try { realpathSync(file); } catch { leads = false; }
      rows.push(["HOMI command", `${file}${link === null ? "" : ` -> ${link}`}${leads ? "" : " (broken)"}${firstOnPath(name, shellPath) === file ? `, the first ${name} on PATH` : ""}; ` +
        `${recorded.includes(file) ? "com8 uninstall removes it, or remove it by hand" : "remove it by hand when unused"}: rm ${quote(file)}`]);
    }
  const darwin = process.platform === "darwin";
  const units = darwin ? path.join(home(), "Library/LaunchAgents") : path.join(process.env.XDG_CONFIG_HOME || path.join(home(), ".config"), "systemd/user");
  let names = [];
  try { names = readdirSync(units).filter((name) => darwin ? /^com\.communicate\.homi(\..+)?\.plist$/.test(name) : /^communicate-homi(-.+)?\.service$/.test(name)); } catch {}
  for (const name of names) {
    const file = path.join(units, name);
    let text = "";
    try { text = readRegular(file); } catch {}
    const starts = darwin ? /<key>RunAtLoad<\/key>\s*<true\/>/.test(text) || /<key>KeepAlive<\/key>\s*<(true\/|dict)>/.test(text) : /WantedBy=/.test(text);
    rows.push(["HOMI service", `${file}${starts ? " starts the HOMI daemon at login" : ""}; remove it by hand: ` + (darwin
      ? `launchctl bootout "gui/$(id -u)/"${quote(name.slice(0, -".plist".length))}; rm ${quote(file)}`
      : `systemctl --user disable --now ${quote(name)}; rm ${quote(file)}; systemctl --user daemon-reload`)]);
  }
  const state = path.join(stateRoot(), "homi");
  if (existsSync(state)) rows.push(["HOMI state", `${state} holds HOMI identities and saved messages, which COM8 does not read; keep it while you need them, then move it out of the way by hand`]);
  const payload = path.join(home(), ".local/share/homi");
  if (existsSync(payload)) rows.push(["HOMI payload", `${payload}; once no HOMI service or command uses it, remove it by hand: rm -r ${quote(payload)}`]);
  return rows;
}

export async function runDoctor(argv = [], { shellPath } = {}) {
  if (wantsHelp(argv)) return printHelp("doctor");
  const ask = { clients: false, online: false };
  for (const a of argv) {
    if (a === "--clients") ask.clients = true;
    else if (a === "--online") ask.online = true;
    else throw new Error(`unknown doctor flag: ${a} (see com8 doctor --help)`);
  }
  // Doctor is a diagnosis. A check that fails is one row that says why, and every other check still runs.
  const rows = [];
  let failed = false;
  const check = async (label, inspect) => {
    try { for (const row of (await inspect()) || []) rows.push(row); }
    catch (error) { failed = true; rows.push([label, `FAILED: ${String(error?.message ?? error).replace(/\s+/g, " ").trim()}`]); }
  };
  try {
    const cur = currentLink();
    let payloadOk = false;
    rows.push(["invoked package", pkgDir]);
    rows.push(["selected CLI", communicateCli]);
    rows.push(["package version", pkg.version]);
    await check("payload", () => {
      payloadOk = existsSync(cur) && existsSync(path.join(cur, "vendor", "bin", "communicate"));
      const ver = payloadOk && existsSync(path.join(cur, "vendor", "VERSION")) ? readFileSync(path.join(cur, "vendor", "VERSION"), "utf8").trim() : "-";
      return [["payload", payloadOk ? `ok (${ver} at ${realpathSync(cur)})` : "MISSING — run setup"]];
    });
    rows.push(["runtime state", stateRoot()]);
    await check("bus connection", () => {
      // Offline, the saved selection is read from its file; only --online contacts the hub.
      const bus = inspectBus({ offline: !ask.online });
      const found = [["bus connection", `${busSummary(bus)}${bus.configured && !ask.online ? "; not contacted (com8 doctor --online checks it)" : ""}`]];
      if (bus.user) found.push(["bus account", bus.user]);
      if (bus.device) found.push(["bus device", bus.device]);
      if (bus.deviceId) found.push(["bus device ID", bus.deviceId]);
      if (bus.configured) found.push(["bus worker", !ask.online ? "not inspected offline; doctor never starts it"
        : bus.workerRecent ? "recent heartbeat (not proof of model activity)" : "no recent heartbeat; registration starts its worker; doctor never starts it"]);
      const workerSvc = busWorkerServiceStatus();
      if (workerSvc.installed) found.push(["bus worker service", workerSvc.owned ? `${workerSvc.label} at ${workerSvc.path}` : `non-COM8 file at ${workerSvc.path}`]);
      return found;
    });
    await check("installation lock", () => {
      const lock = installLockStatus();
      return [["installation lock", lock ? `${lock.path}: pid=${lock.pid ?? "unknown"}, ${lock.status}, started=${lock.started || "unrecorded"}` : "none"],
        ...(lock ? [["lock recovery", lock.recovery]] : [])];
    });
    rows.push(["Claude configuration", path.dirname(settingsPath())]);
    rows.push(["Codex configuration", codexHome()]);
    await check("legacy checkout pointer", () => {
      const legacyPointer = path.join(dataRoot(), "repo-path");
      return existsSync(legacyPointer) ? [["legacy checkout pointer", readFileSync(legacyPointer, "utf8").trim()]] : [];
    });
    for (const command of ["com8", "communicate"]) await check(`${command} on PATH`, () => {
      const resolved = firstOnPath(command, shellPath);
      return [[`${command} on PATH`, resolved ? `${resolved} -> ${realpathSync(resolved)}` : "not on PATH"]];
    });
    await check("PATH launchers", () => {
      const found = [];
      for (const [command, entry] of [["com8", "com8.mjs"], ["communicate", "cli.mjs"]])
        for (const [key, text] of pathFindings(command, entry, shellPath)) found.push([`${command} on PATH ${key}`, text]);
      return [...found, ...homiLeftovers(shellPath)];
    });
    if (payloadOk) await check("source commit", () => {
      const manifest = readJson(path.join(cur, "vendor/release.json"));
      return [["source commit", `${manifest.source?.commit || "unknown"}${manifest.source?.dirty ? " (modified checkout)" : ""}`],
        ["installed MCP", path.join(cur, "src/cli.mjs")], ["installed daemon", path.join(cur, "vendor/lib/com8.py")]];
    });
    await check("Codex config", () => {
      const config = clientConfig("codex", codexConfigPath());
      return config.link ? [["Codex config", `symlink to ${config.link.target}; setup writes through it`]] : [];
    });
    await check("Claude settings", () => {
      const config = clientConfig("claude", settingsPath());
      const s = readSettings();
      return [["Claude settings", config.link ? `symlink to ${config.link.target}; setup writes through it` : existsSync(config.file) ? config.file : "none yet"],
        ["claude marketplace", s.extraKnownMarketplaces?.[MARKET_ID]?.source?.path || "not registered"],
        ["claude plugin enabled", s.enabledPlugins?.[PLUGIN_ID] ? "ok" : "not enabled"]];
    });
    // Client CLIs run only with --clients, and only for the clients this installation registered.
    let recorded = {};
    await check("recorded clients", () => { recorded = readJson(ledgerPath()).clients || {}; });
    const notAsked = (cli) => { const found = executable(cli); return found ? `${cli} at ${found}; not run (com8 doctor --clients runs it)` : `${cli} CLI not on PATH`; };
    const notRecorded = (cli) => { const found = executable(cli); return `not registered by this installation${found ? `; ${cli} at ${found} not run` : ""}`; };
    await check("codex plugin", () => {
      if (!recorded.codex) return [["codex plugin", notRecorded("codex")]];
      if (!ask.clients) return [["codex plugin", `registered by this installation; ${notAsked("codex")}`]];
      if (!hasCodex()) return [["codex plugin", "codex CLI not found"]];
      const found = [["Codex CLI version", clientExec("codex", ["--version"]).stdout.trim()]];
      try {
        const state = codexPlugin();
        found.push(["codex plugin", !state.installed ? "not installed" : state.enabled ? "installed and enabled" : "installed but disabled"]);
      } catch { found.push(["codex plugin", "unknown (installed/enabled inspection unsupported or failed)"]); }
      found.push(["codex marketplace", codexMarketplace()?.root || "not registered/unknown"]);
      return found;
    });
    await check("antigravity plugin", () => {
      if (!recorded.antigravity) return executable("agy") ? [["antigravity plugin", notRecorded("agy")]] : [];
      return [["antigravity plugin", antigravityStatus(recorded.antigravity, { inspect: ask.clients })]];
    });
    await check("Claude cached version", () => {
      if (!recorded.claude) return [["Claude cached version", notRecorded("claude")]];
      if (!ask.clients) return [["Claude cached version", notAsked("claude")]];
      if (!executable("claude")) return [];
      const r = spawnSync("claude", ["plugin", "list", "--json"], { encoding: "utf8", timeout: 10000 });
      try { return [["Claude cached version", JSON.parse(r.stdout).find((p) => p.id === PLUGIN_ID)?.version || "not installed"]]; } catch { return []; }
    });
    let daemon = null;
    await check("running daemon", async () => {
      daemon = await daemonRequest();
      const found = [["running daemon", daemon?.ok ? `pid=${daemon.self?.pid} kernel=${daemon.self?.version} release=${daemon.self?.release || "unreported"} state=${daemon.self?.state_root}` : "not running (not started by doctor)"]];
      found.push(["device name", daemon?.ok && daemon.self?.device
        ? describeDevice({ device: daemon.self.device, source: daemon.self.device_source || "running" })
        : `${deviceLine()}; the daemon is not running`]);
      found.push(["COM8 sockets", socketLine(daemon)]);
      const parked = Object.entries(daemon?.parked || {});
      if (parked.length) {
        found.push(["names not answering", parked.map(([name, entry]) => `${name}: ${entry.err}`).join("; ")]);
        process.exitCode = 1;
      }
      if (daemon?.self?.source_file) found.push(["daemon loaded source", daemon.self.source_file]);
      if (daemon?.self?.source_commit) found.push(["daemon loaded commit", daemon.self.source_commit]);
      if (daemon?.self?.user?.handle) found.push(["user claimed", `@${daemon.self.user.handle}`]);
      if (payloadOk && daemon?.ok) {
        const kernel = path.join(cur, "vendor/lib/com8.py");
        if (existsSync(kernel)) found.push(["daemon release parity", daemon.self.source_file === realpathSync(kernel) ? "current" : "different/unreported source; restart explicitly with com8 setup --service"]);
        else found.push(["daemon release parity", "legacy communication payload has no durable kernel"]);
      }
      return found;
    });
    await check("orphaned legacy state", () => {
      const orphan = path.join(process.env.XDG_STATE_HOME || path.join(home(), ".local/state"), "com8");
      if (path.resolve(orphan) === path.join(path.resolve(stateRoot()), "com8") || !existsSync(path.join(orphan, "mail"))) return [];
      failed = true;
      return [["orphaned legacy state", `${orphan} contains mail; inspect before migration or removal`]];
    });
    if (daemon?.self?.pid) await check("daemon executable", () => {
      const r = spawnSync("ps", ["-p", String(daemon.self.pid), "-o", "command="], { encoding: "utf8", timeout: 5000 });
      return [["daemon executable", r.status === 0 ? r.stdout.trim() : "process unavailable"]];
    });
    await check("installation record", () => {
      const ledger = readJson(ledgerPath());
      const serviceDomain = serviceDomainReport(ledger.service);
      const servicePath = servicePathReport(ledger.service);
      return [...(ledger.integration ? [["client projection", `${ledger.integration.pluginVersion} at ${ledger.integration.root}`],
        ["MCP runtime paths", JSON.stringify(ledger.integration.environment)]] : []),
      ["managed service", ledger.service?.path || "none installed by this setup"],
      ...(serviceDomain ? [["service domain", serviceDomain]] : []), ...(servicePath ? [["service PATH", servicePath]] : [])];
    });
    rows.push(["bash", executable("bash") || "unavailable (capability requires it)"]);
    await check("tools", () => toolReport().map(({ name, line, warning }) => [name, warning ? `${line}; warning: ${warning}` : line]));
    for (const bin of ["ssh", "gh", "tailscale"]) rows.push([bin, executable(bin) || "unavailable (capability requires it)"]);
    rows.push(["client activation", "start fresh client sessions to load refreshed integrations; cached files do not prove a running client loaded them"]);
  } finally {
    for (const [k, v] of rows) console.log(`  ${k.padEnd(24)} ${v}`);
    if (failed) process.exitCode = 1;
  }
}
