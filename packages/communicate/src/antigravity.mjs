// Antigravity CLI as a client of the installer.
//
// The CLI copies a plugin folder into its own store (under ~/.gemini/config/plugins), following symbolic links,
// and never looks at the source again. So what COM8 owns there is a copy: it is recognised by its content,
// replaced with `agy plugin install`, and what was there before the first setup is kept aside to be put back.
// Nothing in the CLI's own files is edited by hand.
//
// Three rules hold throughout.
// - A client that was not named on the command line never stops the command: whatever goes wrong with it is
//   said, and the command goes on.
// - A kept copy is removed only once no saved record needs it, and only when nothing can be lost with it: the
//   client holds that plugin again (put back and verified), or it is a copy of COM8's own plugin. A copy of any
//   other plugin stays, and a full uninstall lists it.
// - Before a step changes the client, the record says what it may hold afterwards (`uncertain`: the contents and
//   versions of COM8's own plugin that the step installs or puts back), so a command that is cut off leaves a
//   record the next one can finish. A step that succeeds or is undone replaces it; one whose undo fails leaves it.
//   The next command takes a content it lists as COM8's to replace, enabled or not. A copy of a version it lists,
//   or a plugin whose server names this installation's data folder, is taken for COM8's as well, but that is a
//   guess, so its copy is kept. Anything else is the user's. What was there before setup stays recorded and is
//   never on those lists, so the user's own plugin, put back by hand, stays theirs.
import fs from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { home, dataRoot, executable, hash, assertManagedPath } from "./lifecycle.mjs";

export const AGY_PLUGIN = "communicate";
export const antigravityStore = () => path.join(home(), ".gemini", "config", "plugins");
const keptRoot = () => path.join(dataRoot(), "client-backups");
// The name a copy has while it is made, beside where it goes. A command cut off then leaves it under this name, which
// a full uninstall lists with the other kept copies, and which the next command that keeps or drops a copy removes.
export const UNFINISHED = "antigravity-unfinished-";

function agy(args, timeout = 30000) {
  const result = spawnSync("agy", args, { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], timeout });
  if (result.status !== 0)
    throw new Error(`agy ${args.join(" ")} failed: ${(result.stderr || result.stdout || result.error?.message || "no output").trim()}`);
  return result.stdout;
}
// Every file and folder of a plugin folder as the client copies it, each folder before what it holds: through symbolic
// links, a link to a file being that file and a link to a folder that folder. A link that points nowhere or loops, a
// link to a folder that holds it, and anything that is neither a file nor a folder are refused, as no copy of such a
// plugin could be that plugin.
function walk(dir, above = new Set()) {
  const real = fs.realpathSync(dir);
  if (above.has(real)) throw new Error(`a symbolic link in the plugin loops back to ${real}`);
  const inside = new Set(above).add(real);
  return fs.readdirSync(dir).flatMap((name) => {
    const file = path.join(dir, name);
    let stat;
    try { stat = fs.statSync(file); }
    catch (error) {
      if (!["ENOENT", "ELOOP"].includes(error.code) || !fs.lstatSync(file, { throwIfNoEntry: false })?.isSymbolicLink()) throw error;
      throw new Error(`a symbolic link in the plugin ${error.code === "ELOOP" ? "loops" : "points nowhere"}: ${file}`);
    }
    if (stat.isDirectory()) return [{ file, stat }, ...walk(file, inside)];
    if (stat.isFile()) return [{ file, stat }];
    throw new Error(`the plugin holds ${file}, which is neither a file nor a folder`);
  });
}
// Every file of a plugin folder, by its path in the folder, with a hash of its bytes.
function filesOf(dir) {
  // No prototype, so that a file named like an object's own property (`__proto__`) is a file like any other.
  const files = Object.create(null);
  for (const file of walk(dir).filter(({ stat }) => stat.isFile()).map(({ file }) => file).sort())
    files[path.relative(dir, file)] = hash(fs.readFileSync(file));
  return files;
}
// Copy a plugin folder into `dest`, an empty folder, as the client copies it (see walk): the copy holds no symbolic
// link, so it needs nothing outside it. Each file keeps its mode. Each folder keeps its own once the copy is checked
// against `content`: until then, a folder that is read-only in the plugin can still be filled, and the copy removed.
// This walks the folder itself: fs.cpSync keeps a link below the top as a link on some Node releases.
function copyPlugin(source, dest, content) {
  const folders = [];
  for (const { file, stat } of walk(source)) {
    const to = path.join(dest, path.relative(source, file));
    if (stat.isDirectory()) { fs.mkdirSync(to, { mode: 0o700 }); folders.push([to, stat.mode & 0o7777]); }
    else { fs.copyFileSync(file, to, fs.constants.COPYFILE_EXCL); fs.chmodSync(to, stat.mode & 0o7777); }
  }
  if (contentOf(dest) !== content) throw new Error("the plugin Antigravity holds changed while COM8 copied it");
  // The innermost first, so that no folder is read-only before what it holds is set.
  for (const [folder, mode] of folders.reverse()) fs.chmodSync(folder, mode);
}
// One value for a plugin folder as it stands: the path of every file with its bytes.
const contentOf = (dir) => hash(JSON.stringify(filesOf(dir)));
// Whether every file of `dir` is the same file of the plugin folder `source`: a copy of it, or a part of one that the
// client did not finish.
function partOf(dir, source) {
  try {
    const whole = filesOf(source);
    return Object.entries(filesOf(dir)).every(([name, sum]) => whole[name] === sum);
  } catch { return false; }
}
// COM8's own plugin folders: one in each integration this installation has staged, one per release.
const pluginFolders = (integrations) => (integrations || []).map((item) => path.join(item.root, "plugins", AGY_PLUGIN));
// Whether every file of `dir` is the same file of one of COM8's own plugin folders.
const partOfAny = (dir, folders) => !!dir && folders.some((folder) => !!folder && fs.existsSync(folder) && partOf(dir, folder));
const partNote = " The plugin Antigravity held had only files of COM8's own plugin, so no copy of it was kept.";
const leftNote = (kept, error) => error?.modeLeft ? ` ${error.message} A full com8 uninstall lists it.` : fs.existsSync(kept)
  ? ` The copy of the plugin from before setup could not be removed; it stays at ${kept}, and a full com8 uninstall lists it.`
  : " The copy of the plugin from before setup could not be removed whole; what is left is set aside, and a full com8 uninstall lists it.";
const earlierNote = " The plugin Antigravity held had only files of the plugin from before setup, which stays kept whole, so no copy of it was kept.";
function listed(timeout) {
  let rows;
  try { rows = JSON.parse(agy(["plugin", "list", "--json"], timeout)); }
  catch (error) { throw new Error(`Antigravity plugin list could not be read: ${error.message}`); }
  if (!Array.isArray(rows)) throw new Error("Antigravity plugin list is not a list");
  const mine = rows.filter((row) => row?.name === AGY_PLUGIN);
  if (mine.length > 1) throw new Error(`Antigravity lists the ${AGY_PLUGIN} plugin more than once`);
  if (mine[0] && (typeof mine[0].enabled !== "boolean" || typeof mine[0].path !== "string" || !fs.existsSync(mine[0].path)))
    throw new Error(`Antigravity reports the ${AGY_PLUGIN} plugin in a form this installer does not know`);
  return mine[0] || null;
}

// What the client holds now; null when its CLI is not on PATH.
export function snapshotAntigravity(timeout) {
  if (!executable("agy")) return null;
  const row = listed(timeout);
  return row ? { installed: true, enabled: row.enabled, version: row.version ?? null, path: row.path, content: contentOf(row.path) }
    : { installed: false };
}

// A release from before Antigravity CLI was supported has no plugin for it.
export const antigravityShipped = (integration) =>
  fs.existsSync(path.join(integration.root, "plugins", AGY_PLUGIN, ".antigravity-plugin", "plugin.json"));

// Keep a copy of the plugin the client holds, named by its content and with its links followed as the client
// follows them, so that it can be put back. Null when it holds none.
function keepAntigravity(snapshot) {
  if (!snapshot?.installed) return null;
  const kept = path.join(keptRoot(), `antigravity-${snapshot.content.slice(0, 20)}`);
  assertManagedPath(kept);
  dropUnfinished();
  // A folder of that name is reused only when it holds exactly this plugin. One whose removal stopped part way, or that
  // was changed by hand, is set aside first, where a full uninstall lists it, and the copy is made again.
  if (fs.existsSync(kept) && !sameContent(kept, snapshot.content)) setAside(kept);
  if (!fs.existsSync(kept)) {
    fs.mkdirSync(keptRoot(), { recursive: true, mode: 0o700 });
    // Made under a temporary name beside it and renamed: a folder never moves to another parent. The temporary folder
    // is its owner's to write (copyPlugin sets the mode of the folders inside it only), so every system renames it.
    const temp = fs.mkdtempSync(path.join(keptRoot(), UNFINISHED));
    try {
      copyPlugin(snapshot.path, temp, snapshot.content);
      fs.renameSync(temp, kept);
    } finally {
      // A part that cannot be removed is left, and never hides why the copy failed.
      try { fs.rmSync(temp, { recursive: true, force: true }); } catch { /* removed or listed later, as one cut off */ }
    }
  }
  return kept;
}
// Remove what a command cut off while it made a copy left. Nothing needs it: no record names it, and each copy is made
// before the client changes, so the plugin it was copying stayed where it was. Every copy is made under the
// installation lock, so none is being made now. What cannot be removed is listed when COM8 is uninstalled.
function dropUnfinished() {
  try {
    assertManagedPath(keptRoot());
    for (const name of fs.readdirSync(keptRoot())) if (name.startsWith(UNFINISHED))
      try { fs.rmSync(path.join(keptRoot(), name), { recursive: true, force: true }); } catch { /* listed */ }
  } catch { /* no folder of kept copies, or one this installer does not manage */ }
}
const sameContent = (dir, content) => { try { return contentOf(dir) === content; } catch { return false; } };
// Rename a kept copy, beside where it is, to a name that no record and no later copy uses (it is listed when COM8 is
// uninstalled). The name is new, not a folder made for it: no folder is renamed over another. Whether a folder its
// owner cannot write may be renamed within its parent depends on the system: most allow it, and some macOS releases
// (a CI guest among them) refuse it with EACCES or EPERM. Where that is refused, the folder is given its owner's write
// permission for the rename alone, and its mode is put back after it. Only a folder of COM8's own kept copies is changed
// so, and no permission but its owner's write is ever added. Its mode is changed through a descriptor of the folder
// itself, opened without following a link and checked to be the folder looked at, so a link put in its place changes
// nothing, and the mode goes back on the same folder under whichever name it then has. A folder that cannot be renamed
// is left as it was, and the error says so; one in a folder of kept copies that is itself read-only is refused on every
// system. A folder that is renamed but whose mode cannot be put back is an error too (`modeLeft`): nothing in it may be
// removed, as its mode would have kept it. Returns its new path.
function setAside(kept) {
  let aside;
  do aside = path.join(keptRoot(), `antigravity-set-aside-${randomBytes(6).toString("hex")}`); while (fs.existsSync(aside));
  try { fs.renameSync(kept, aside); return aside; }
  catch (error) {
    const locked = ["EACCES", "EPERM"].includes(error.code) ? lockedKeptFolder(kept) : null;
    if (!locked) throw notSetAside(kept, error, false);
    let fd;
    try { fd = fs.openSync(kept, fs.constants.O_RDONLY | fs.constants.O_DIRECTORY | fs.constants.O_NOFOLLOW); }
    catch (open) {
      // A folder its owner cannot read cannot be opened, though nothing took its place.
      throw notSetAside(kept, error, false, open.code === "EACCES" && !(locked.mode & 0o400)
        ? `It is left as it was: its owner cannot read it (mode ${locked.mode.toString(8)}), so COM8 cannot open it to change its mode.`
        : `It is left as it was: it could not be opened as itself (${open.message}).`);
    }
    try {
      const info = fs.fstatSync(fd, { bigint: true });
      if (info.dev !== locked.dev || info.ino !== locked.ino)
        throw notSetAside(kept, error, false, "It is left as it was: another folder took its place while COM8 looked at it.");
      try { fs.fchmodSync(fd, locked.mode | 0o200); }
      catch { throw notSetAside(kept, error, false); }
      let refused = null;
      try { fs.renameSync(kept, aside); }
      catch (again) { refused = again; }
      try { fs.fchmodSync(fd, locked.mode); }
      catch (restore) {
        const left = `its mode could not be put back to ${locked.mode.toString(8)} (${restore.message}), so it keeps its owner's write permission`;
        if (refused) throw notSetAside(kept, refused, true, `It is left where it was, but ${left}.`);
        throw Object.assign(new Error(`The folder ${kept} was set aside as ${aside}, but ${left}. Nothing in it was removed.`),
          { code: restore.code, cause: restore, modeLeft: true, aside });
      }
      if (refused) throw notSetAside(kept, refused, true);
      return aside;
    } finally { fs.closeSync(fd); }
  }
}
// The mode and identity of a folder of COM8's own kept copies that its owner (this user) cannot write; null for
// anything else.
function lockedKeptFolder(kept) {
  try {
    if (path.dirname(path.resolve(kept)) !== path.resolve(keptRoot()) || !path.basename(kept).startsWith("antigravity-")) return null;
    assertManagedPath(kept);
    const info = fs.lstatSync(kept, { bigint: true });
    if (!info.isDirectory() || info.uid !== BigInt(process.getuid()) || info.mode & 0o200n) return null;
    return { mode: Number(info.mode & 0o7777n), dev: info.dev, ino: info.ino };
  } catch { return null; }
}
const notSetAside = (kept, error, retried, left = "It is left as it was.") => Object.assign(new Error(
  `The folder ${kept} could not be set aside: ${error.message}${retried ? " (also with its owner's write permission added for the rename)" : ""}. ${left}`),
  { code: error.code, cause: error });
// Remove a kept copy, and nothing that is not one but what a copy cut off left; the folder goes with the last of them.
// The copy is set aside first, so a removal that stops part way never leaves a part of it under the name that
// `keepAntigravity` reuses. One set aside whose read-only mode could not be put back is not removed at all.
function dropKept(kept) {
  if (kept && path.dirname(path.resolve(kept)) === path.resolve(keptRoot()) && path.basename(kept).startsWith("antigravity-")
      && fs.existsSync(kept))
    fs.rmSync(setAside(kept), { recursive: true, force: true });
  dropUnfinished();
  try { fs.rmdirSync(keptRoot()); } catch { /* not empty, or not there */ }
}
// A command's own copy of what the client held, once the ledger no longer needs it: dropped when nothing can be lost
// with it (`disposable`: the client holds that plugin again, or it is a copy of COM8's own plugin), and never when it
// is the copy of what was there before setup. Any other copy stays, and a full uninstall lists it.
function dropRunCopy(kept, original, disposable) {
  try { if (kept && disposable && kept !== original?.kept) dropKept(kept); }
  catch { /* a copy left behind is listed when COM8 is uninstalled */ }
}
const keptAside = (kept) => ` COM8 cannot tell whether the plugin Antigravity held was its own, so a copy of it is kept at ${kept}.`;
// COM8's own copy from an earlier setup of this installation whose record is gone (a setup that was cut off, or a
// rollback that ended the record and could not change the client): its server names this installation's data folder.
function ownCopy(snapshot) {
  if (!snapshot?.installed) return false;
  try {
    const server = JSON.parse(fs.readFileSync(path.join(snapshot.path, "mcp_config.json"), "utf8")).mcpServers?.communicate;
    const named = server?.env?.COMMUNICATE_DATA;
    // COM8 names its data folder by an absolute path. A server that names none (COM8's stock plugin has none), or a
    // relative one, which would depend on the folder a command runs from, is anybody's.
    if (typeof named !== "string" || !path.isAbsolute(named)) return false;
    const real = (value) => { try { return fs.realpathSync(value); } catch { return path.resolve(value); } };
    return real(named) === real(dataRoot());
  } catch { return false; }
}
// What a record keeps of the state before the first setup.
const originalOf = (snapshot, kept) => snapshot.installed
  ? { installed: true, enabled: snapshot.enabled, version: snapshot.version, content: snapshot.content, kept }
  : { installed: false };
const keptNote = (original) => !original?.kept ? "" : fs.existsSync(original.kept)
  ? ` What was there before setup is kept at ${original.kept}.` : ` The copy of what was there before setup, at ${original.kept}, is gone.`;

// The contents a record takes as COM8's own: the copy it installed and, after a step that did not finish, the copies
// of COM8's plugin that a step installed. Only COM8's own plugin is ever on this list.
const ours = (record) => [record?.content, ...(record?.uncertain?.contents || [])].filter(Boolean);
// The record to save while the client may hold any of COM8's `contents`, or a copy of one of COM8's `versions` that
// the client did not finish, installing it or putting it back. What was there before setup is never on those lists.
// `restoring`: the step puts the plugin from before setup back, so the client may then hold a part of it.
const uncertainOf = (record, original, contents, versions = [], restoring = false) => ({ ...(record || {}), original,
  uncertain: { contents: [...new Set([...ours(record), ...contents.filter(Boolean)])].filter((content) => content !== original?.content),
    versions: [...new Set([...(record?.uncertain?.versions || []), ...versions.filter(Boolean)])].filter((version) => version !== original?.version),
    ...(restoring ? { restoring: true } : {}) } });
// Whether the client's plugin is a copy of COM8's own plugin, by its content: nothing is lost when it is replaced.
const com8Made = (record, snapshot) => !!snapshot?.installed && ours(record).includes(snapshot.content);
// Whether the client's plugin is COM8's to replace: a copy of COM8's own plugin or, after a step that did not finish,
// a copy of a version COM8 installed or put back, or one whose server names this installation's data folder. The
// last two are guesses: such a plugin may be the user's, so its copy is kept.
const isOurs = (record, snapshot) => snapshot.installed && (com8Made(record, snapshot) ||
  (!!record?.uncertain && ((record.uncertain.versions || []).includes(snapshot.version) || ownCopy(snapshot))));

function checkOwnership(record, snapshot, { named } = {}) {
  if (!record) return;
  if (record.uncertain) {
    if (!snapshot.installed || isOurs(record, snapshot)) return;
    // The plugin that was there before setup is back, whole or in part. Only a setup that names this client replaces
    // it again; its copy stays kept and recorded.
    if (snapshot.content === record.original?.content) {
      if (named) return;
      throw new Error("the plugin that was there before setup is back in Antigravity and stays; com8 setup --antigravity installs COM8's again, and com8 uninstall --antigravity ends the registration");
    }
    if (record.uncertain.restoring && partlyBack(snapshot, record.original)) {
      if (named) return;
      throw new Error("a part of the plugin that was there before setup is in Antigravity, as a put-back that did not finish leaves it; com8 setup --antigravity installs COM8's again, and com8 uninstall --antigravity puts that plugin back whole");
    }
    throw new Error("Antigravity plugin was changed after a step did not finish; user changes are preserved. Reconcile the owned registration before setup, rollback or uninstall.");
  }
  if (!snapshot.installed || snapshot.enabled !== true || snapshot.content !== record.content)
    throw new Error("Antigravity plugin registration or enablement changed after setup; user changes are preserved. Reconcile the owned registration before setup, rollback or uninstall.");
}

// Set the plugin's enablement and check that it took. Returns what could not be done.
function setEnabled(enabled) {
  try {
    agy(["plugin", enabled ? "enable" : "disable", AGY_PLUGIN]);
    if (listed()?.enabled !== enabled) throw new Error("the plugin's enablement did not change");
    return [];
  } catch (error) { return [`Antigravity: ${error.message}`]; }
}
// The plugin that was there before setup is in the client again (put back by hand, or by a restore that went part
// way): ending ownership then only sets its enablement as it was.
const alreadyBack = (snapshot, original) => snapshot?.installed && original.installed && snapshot.content === original.content;
// A part of the plugin that was there before setup, as a put-back that did not finish leaves it: every file is the
// same file of its kept copy. Ending ownership puts that plugin back whole.
const partlyBack = (snapshot, original) => !!snapshot?.installed && !!original?.installed && !!original.kept &&
  snapshot.content !== original.content && fs.existsSync(original.kept) && partOf(snapshot.path, original.kept);
// What ending ownership puts back: what was there before setup, or nothing when the copy of it is gone.
function putBack(original) {
  if (original.installed && (!original.kept || !fs.existsSync(original.kept)))
    return { target: { installed: false },
      lost: ` The plugin that was there before setup could not be put back: its copy${original.kept ? " at " + original.kept : ""} is gone.` };
  return { target: original, lost: "" };
}

// Give the client a copy of `source` and check that it holds exactly that, enabled.
function install(source, version, log) {
  agy(["plugin", "install", source]);
  let row = listed();
  // The client keeps a plugin disabled across a reinstall. Setup is a request to use it.
  if (row && row.enabled === false) { agy(["plugin", "enable", AGY_PLUGIN]); row = listed(); }
  const content = contentOf(source);
  if (!row || row.enabled !== true || row.version !== version || contentOf(row.path) !== content)
    throw new Error("Antigravity plugin verification failed: the client does not hold this installation's copy");
  log(`Antigravity CLI: plugin ${AGY_PLUGIN} ${row.version} installed and enabled. Start a new session to load it.`);
  return { version: row.version, content, path: row.path };
}

// Put the client back to an earlier state, from its kept copy. Returns what could not be done.
function restore(snapshot, kept) {
  try {
    if (!snapshot.installed) {
      agy(["plugin", "uninstall", AGY_PLUGIN]);
      if (listed()) throw new Error("the plugin is still listed after its removal");
      return [];
    }
    if (!kept || !fs.existsSync(kept)) throw new Error("the copy of the earlier plugin is gone");
    agy(["plugin", "install", kept]);
    agy(["plugin", snapshot.enabled ? "enable" : "disable", AGY_PLUGIN]);
    const row = listed();
    if (!row || row.enabled !== snapshot.enabled || contentOf(row.path) !== snapshot.content)
      throw new Error("the earlier plugin could not be verified after it was put back");
    return [];
  } catch (error) { return [`Antigravity: ${error.message}`]; }
}

// What a dry run says of this client. It does not call the client, so it cannot tell whether the plugin was
// changed after setup; it says what the real run would then do.
export function antigravityPlan(integration, record, { named, log }) {
  if (!executable("agy")) return log("[dry-run] would skip Antigravity CLI: agy is not on PATH");
  try { assertManagedPath(antigravityStore()); }
  catch (error) { return log(`[dry-run] would skip Antigravity CLI: ${error.message}`); }
  const unless = !record ? "" : record.uncertain
    ? (named ? " (refused if Antigravity holds a plugin other than COM8's or the one from before setup)" : " (left as it is if Antigravity holds a plugin other than COM8's)")
    : (named ? " (refused if the plugin was changed after setup)" : " (left as it is if the plugin was changed after setup)");
  log(`[dry-run] would run: agy plugin install ${path.join(integration.root, "plugins", AGY_PLUGIN)}${unless}`);
}

// One command's dealings with the client, for setup, update and rollback. Null when the client is left alone in
// this run: its CLI is missing or, when it was not named on the command line, its state cannot be read or is no
// longer what setup left. Otherwise:
//   install(integration)  gives the client this installation's copy and returns the record to save. Before the client
//                         changes, `save` writes a record that says what it may hold. Named, a failure is thrown and
//                         the caller calls recover(). Not named, the failure is undone here and said, and the record
//                         to save is returned all the same.
//   recover()             after a failed command: puts back what the client held when it began and saves the record
//                         that is then true (the one there was, or the uncertain one when putting back failed).
//                         Returns what could not be done.
//   settle(saved)         once the ledger holds `saved`: drops this command's copy unless `saved` needs it.
// `save(record)` writes the client's record (null to remove it) to the ledger at once.
export function antigravityRun(record, { named, log, save, integrations = [] }) {
  let before;
  try {
    assertManagedPath(antigravityStore());
    before = snapshotAntigravity();
    if (!before) {
      log(`Antigravity CLI unavailable; ${record ? "its plugin is left as it is" : "nothing was installed"}. Rerun com8 setup --antigravity when agy is on PATH.`);
      return null;
    }
    checkOwnership(record, before, { named });
  } catch (error) {
    if (named) throw error;
    log(`left the Antigravity CLI plugin as it is: ${error.message}`);
    return null;
  }
  // With no record, the client may hold this installation's own copy from a setup whose record is gone. It is not
  // what was there before setup, so nothing is recorded as that.
  const own = !record && ownCopy(before);
  if (own) log("Antigravity CLI holds what looks like this installation's own plugin from an earlier setup whose record is gone (its server names this data folder); it is not recorded as what was there before setup.");
  // Whether the client holds a copy of COM8's own plugin: if not, this command's copy of it is kept.
  const made = com8Made(record, before);
  // Whether a failed step puts back the plugin from before setup (the client holds it, or a part of it), so that a
  // put-back that does not finish may leave a part of it.
  const restoring = !!before.installed && (record ? before.content === record.original?.content
    || (!!record.original?.kept && partOf(before.path, record.original.kept)) : !own);
  let kept = null, changed = false, source = null, attempted = null, attemptedVersion = null, told = false;
  const original = () => record?.original || (own ? { installed: false } : originalOf(before, kept));
  // The client may then hold the copy being installed, or the one it held, as it is put back: COM8's own, or a
  // plugin taken for COM8's by a guess, which is not added to the list.
  const uncertain = () => uncertainOf(record, original(), [attempted], [attemptedVersion, record?.version], restoring);
  // A ledger that cannot be written is said, never in place of what went wrong before it.
  const record_ = (value) => {
    try { save(value); return []; }
    catch (error) { return [`Antigravity: the installer's ledger could not record this (${error.message}).${keptNote(original())}`]; }
  };
  const run = {
    install(integration) {
      try {
        kept = keepAntigravity(before);
        source = path.join(integration.root, "plugins", AGY_PLUGIN);
        attempted = contentOf(source);
        attemptedVersion = integration.pluginVersion;
        save(uncertain());
        changed = true;
        return { original: original(), ...install(source, integration.pluginVersion, log) };
      } catch (error) {
        if (named) throw error;
        const { failed, unsaved } = run.putBack();
        if (!failed.length) log(`left the Antigravity CLI plugin as it was: ${error.message}${unsaved.length ? " " + unsaved.join(" ") : ""}`);
        else log(`could not give Antigravity CLI this installation's plugin (${error.message}), and putting back what it held failed too: ${failed.join(" ")}${unsaved.length ? " " + unsaved.join(" ")
          : " The registration records this: com8 doctor shows it, and the next com8 setup --antigravity or com8 uninstall --antigravity finishes the job."}`);
        return failed.length ? uncertain() : record;
      }
    },
    // Put back what the client held when the command began, save the record that is then true, drop this command's
    // copy unless that record needs it.
    putBack() {
      const failed = changed ? restore(before, kept).map((line) => line + "." + keptNote(original())) : [];
      if (changed && !failed.length) changed = false;
      const now = failed.length ? uncertain() : record || null;
      const unsaved = record_(now);
      // Unsaved, the ledger still holds the record written before the client changed, which needs the copies it names.
      run.settle(unsaved.length ? uncertain() : now);
      return { failed, unsaved };
    },
    recover() {
      const { failed, unsaved } = run.putBack();
      return [...failed, ...unsaved];
    },
    // This command's copy of what the client held is dropped when the client holds that plugin again (it was never
    // changed, or was put back), or when it was COM8's own: a copy its record lists, or the plugin being installed or
    // a part of it. A plugin taken for COM8's by a guess keeps its copy: if the guess was wrong, it is a leftover that
    // a full uninstall lists, not a loss.
    settle(saved) {
      // COM8's own plugin, whole or a part the client did not finish, of this release or another this installation
      // staged; or a part of the plugin from before setup, which stays kept whole.
      const ofCom8 = !!kept && partOfAny(kept, [source, ...pluginFolders(integrations)]);
      const ofEarlier = !!kept && !!original().kept && kept !== original().kept && partOf(kept, original().kept);
      const disposable = !changed || made || ofCom8 || ofEarlier;
      dropRunCopy(kept, saved?.original, disposable);
      if (told || !kept || kept === saved?.original?.kept) return;
      if (!disposable) { told = true; log(`Antigravity CLI:${keptAside(kept)}`); }
      else if (changed && !made && ofCom8) { told = true; log(`Antigravity CLI:${partNote}`); }
      else if (changed && !made && ofEarlier) { told = true; log(`Antigravity CLI:${earlierNote}`); }
    },
  };
  return run;
}

// End ownership of the client's copy. True when the record may be removed.
//   - The copy is this installation's: it is removed and what was there before the first setup is put back.
//   - The user removed it: what was there before is put back all the same, as uninstall promises.
//   - The user replaced it: theirs stays, and the earlier plugin stays where it is kept.
//   - The user disabled it: refused, as for the other clients, until that is reconciled.
// Named on the command line, a refusal or a failure is thrown. Not named, it is said and the record is kept, so
// that the command goes on. `save(record)` writes the ledger when the record has to say that a restore failed.
export function antigravityUninstall(record, { named, log, save, integrations = [] }) {
  const original = record.original || { installed: false };
  try {
    assertManagedPath(antigravityStore());
    const before = snapshotAntigravity();
    if (!before) { log("kept Antigravity registration: its CLI is unavailable to remove the plugin"); return false; }
    if (alreadyBack(before, original)) {
      // A ledger that cannot be written stops here, before the client's enablement changes.
      save(record);
      const failed = before.enabled === original.enabled ? [] : setEnabled(original.enabled);
      if (failed.length) throw new Error(`Antigravity plugin restoration failed: ${failed.join("; ")}.${keptNote(original)}`);
      // The record ends before the copy it names goes; a copy that cannot be removed is a leftover, listed later.
      try { save(null); }
      catch (error) { throw new Error(`the plugin that was there before setup is back in Antigravity CLI, but the installer's ledger could not record this (${error.message}); run com8 uninstall --antigravity again.${keptNote(original)}`); }
      let partLeft = "";
      try { dropKept(original.kept); } catch (error) { partLeft = leftNote(original.kept, error); }
      log("the plugin that was there before setup is already back in Antigravity CLI; ended the registration." + partLeft);
      return true;
    }
    // A part of the plugin from before setup, as a put-back of it that did not finish leaves it, is put back whole.
    // Only then: otherwise such a plugin is the user's, and stays.
    const partBack = !!record.uncertain?.restoring && partlyBack(before, original);
    if (before.installed && !partBack && !isOurs(record, before)) {
      log(`kept the Antigravity plugin and released installer ownership: it is no longer this installation's copy.${keptNote(original)}`);
      return true;
    }
    if (before.installed && !partBack) checkOwnership(record, before);
    const made = com8Made(record, before);
    const { target, lost } = putBack(original);
    const current = keepAntigravity(before);
    // Before the client changes, the record says what it may then hold: a part of the plugin from before setup, as it
    // is put back, or of the plugin it holds, as that is put back in turn. A ledger that cannot be written stops here,
    // and this command's copy goes, the client being as it was.
    try { save(uncertainOf(record, original, [], [record.version], !!target.installed)); }
    catch (error) { dropRunCopy(current, original, true); throw error; }
    // Nothing is lost with this command's copy when it is COM8's own plugin, whole or in part, or a part of the
    // plugin from before setup, which is kept whole.
    const ofCom8 = !made && partOfAny(current, pluginFolders(integrations));
    const spare = made || ofCom8 || partBack;
    const failed = restore(target, target.kept);
    if (failed.length) {
      const back = restore(before, current);
      let unsaved = "";
      // The client holds what it held again, so the record from before this command is true again. Otherwise the
      // record written before the change stays.
      if (!back.length) {
        try { save(record); }
        catch (error) { unsaved = ` The installer's ledger could not record this (${error.message}).`; }
      }
      dropRunCopy(current, original, !back.length || spare);
      throw new Error(`Antigravity plugin restoration failed: ${failed.join("; ")}; ${back.length
        ? "and the plugin it held could not be put back either: " + back.join("; ") : "the plugin it held was put back"}.${unsaved}${!back.length || !current ? ""
        : !spare ? keptAside(current) : ofCom8 ? partNote : partBack ? earlierNote : ""}${keptNote(original)}`);
    }
    // The record ends before the copies it names go; a copy that cannot be removed is a leftover, listed later.
    try { save(null); }
    catch (error) {
      dropRunCopy(current, original, spare);
      throw new Error(`${original.installed && !lost ? "the plugin that was there before setup was put back in Antigravity CLI" : before.installed ? "the plugin Antigravity CLI held was removed" : "Antigravity CLI holds no communicate plugin"}, but the installer's ledger could not record this (${error.message}); run com8 uninstall --antigravity again.${!spare && current ? keptAside(current) : ""}${keptNote(original)}`);
    }
    dropRunCopy(current, original, spare);
    let partLeft = "";
    try { dropKept(original.kept); } catch (error) { partLeft = leftNote(original.kept, error); }
    log((partBack ? "the plugin that was there before setup was only partly back in Antigravity CLI; it was put back whole, and the registration ended."
      : (before.installed ? `removed the Antigravity plugin${original.installed && !lost ? " and put back the one that was there before setup" : ""}.`
        : `${original.installed && !lost ? "put back the plugin that was there before setup in Antigravity CLI" : "Antigravity CLI held no communicate plugin"}; ended the registration.`)
        + `${lost}${!current ? "" : !spare ? keptAside(current) : ofCom8 ? partNote : ""}`) + partLeft);
    return true;
  } catch (error) {
    if (named) throw error;
    log(`kept Antigravity registration: ${error.message}`);
    return false;
  }
}

// A release that does not know this client is being restored. Its code could never clear the record, so a rollback
// that completes ends it, whatever happens here, and nothing here stops the rollback (one that fails keeps it):
//   - the client cannot be looked at: it is not touched;
//   - it holds a plugin that is not this installation's: that one stays;
//   - it holds the plugin that was there before setup: only its enablement is set as it was;
//   - otherwise (this installation's copy, enabled or not, or none): what was there before setup is put back.
// Returns the step as antigravityRun's: recover() if a later step of the rollback fails (it records an uncertain
// state when it cannot put the client back), and settle(saved) once the ledger holds `saved` (null when the rollback
// went through). `save(record)` writes the client's record to the ledger at once.
export function antigravityLeave(record, { log, save, integrations = [] }) {
  const original = record.original || { installed: false };
  const untouched = { recover: () => [], settle() {} };
  let before;
  try {
    assertManagedPath(antigravityStore());
    before = snapshotAntigravity();
    if (!before) throw new Error("agy is not on PATH");
  } catch (error) {
    log(`the restored release does not know Antigravity CLI, and its plugin could not be looked at (${error.message}), so the client is not changed. The registration ends if the rollback completes; if COM8's plugin is then still installed there, remove it with: agy plugin uninstall ${AGY_PLUGIN}.${keptNote(original)}`);
    return untouched;
  }
  if (alreadyBack(before, original)) {
    // A ledger that cannot be written stops here, before the client's enablement changes.
    try { save(record); }
    catch (error) {
      log(`the restored release does not know Antigravity CLI, and its plugin could not be changed (${error.message}). The plugin that was there before setup is already back. The registration ends if the rollback completes.${keptNote(original)}`);
      return untouched;
    }
    const failed = before.enabled === original.enabled ? [] : setEnabled(original.enabled);
    const enablement = before.enabled === original.enabled ? "" : failed.length ? ", but its enablement could not be set as it was (" + failed.join("; ") + ")"
      : `, and it was ${original.enabled ? "enabled" : "disabled"} as it was before setup`;
    log(`the restored release does not know Antigravity CLI; the plugin that was there before setup is already back${enablement}. The registration ends if the rollback completes.${failed.length ? keptNote(original) : ""}`);
    return { recover: () => [], settle(saved) { if (!failed.length && !saved) { try { dropKept(original.kept); } catch { /* listed when COM8 is uninstalled */ } } } };
  }
  // A part of the plugin from before setup, as a put-back of it that did not finish leaves it, is put back whole. Only
  // then: otherwise such a plugin is the user's, and stays.
  const partBack = !!record.uncertain?.restoring && partlyBack(before, original);
  if (before.installed && !partBack && !isOurs(record, before)) {
    log(`the restored release does not know Antigravity CLI; the plugin Antigravity holds is not this installation's and stays as it is. The registration ends if the rollback completes.${keptNote(original)}`);
    return untouched;
  }
  const made = com8Made(record, before);
  // Nothing is lost with this command's copy when it is COM8's own plugin, whole or in part, or a part of the plugin
  // from before setup, which is kept whole.
  let current = null, back = false, ofCom8 = false, spare = made || partBack, overEarlier = false;
  try {
    const { target, lost } = putBack(original);
    current = keepAntigravity(before);
    ofCom8 = !spare && partOfAny(current, pluginFolders(integrations));
    spare ||= ofCom8;
    // Before the client changes, the record says what it may then hold. A ledger that cannot be written stops here,
    // with the client as it is.
    try { save(uncertainOf(record, original, [], [record.version], !!target.installed)); }
    catch (error) { dropRunCopy(current, original, true); current = null; throw error; }
    // A later put-back of the plugin held goes over the plugin from before setup.
    overEarlier = !!target.installed;
    const failed = restore(target, target.kept);
    if (failed.length) {
      const again = restore(before, current);
      // Put back: the record from before is true again, until a rollback that completes ends it.
      if (!again.length) { try { save(record); } catch { /* the rollback's own write ends the record, or fails */ } }
      dropRunCopy(current, original, !again.length || spare);
      log(`the restored release does not know Antigravity CLI, and what was there before setup could not be put back (${failed.join("; ")}). ${again.length
        ? `Nor could the plugin Antigravity held be put back (${again.join("; ")}): check agy plugin list.${!spare ? keptAside(current) : ofCom8 ? partNote : partBack ? earlierNote : ""}`
        : "The plugin Antigravity held was put back and stays installed."} The registration ends if the rollback completes${again.length ? "." : `; if the plugin Antigravity held is COM8's, then remove it with: agy plugin uninstall ${AGY_PLUGIN}.`}${keptNote(original)}`);
      return untouched;
    }
    log((partBack ? "the restored release does not know Antigravity CLI; the plugin that was there before setup was only partly back, and it was put back whole."
      : (lost ? `the restored release has no Antigravity CLI plugin, and Antigravity now holds no communicate plugin.${lost}`
        : "the restored release has no Antigravity CLI plugin, and what was there before setup was put back.") + (!current ? "" : !spare ? keptAside(current) : ofCom8 ? partNote : ""))
      + " The registration ends if the rollback completes.");
    back = true;
  } catch (error) {
    // Only keeping the copy or writing the record can fail, and both come before the client changes.
    dropRunCopy(current, original, spare);
    log(`the restored release does not know Antigravity CLI, and its plugin could not be changed (${error.message}). The registration ends if the rollback completes; if COM8's plugin is then still installed there, remove it with: agy plugin uninstall ${AGY_PLUGIN}.${keptNote(original)}`);
    return untouched;
  }
  return {
    recover() {
      if (!back) return [];
      back = false;
      const failed = restore(before, current).map((line) => line + "." + keptNote(original));
      let unsaved = [];
      // Put back: the record from before the rollback is true again. Otherwise the client may hold a part of the
      // plugin from before setup, which this put-back went over, or of the plugin it held.
      try { save(failed.length ? uncertainOf(record, original, [], [record.version], overEarlier) : record); }
      catch (error) { unsaved = [`Antigravity: the installer's ledger could not record this (${error.message}).${keptNote(original)}`]; }
      dropRunCopy(current, original, !failed.length || spare);
      const note = !failed.length || !current ? "" : !spare ? keptAside(current) : ofCom8 ? partNote : partBack ? earlierNote : "";
      return [...failed, ...unsaved, ...(note ? [`Antigravity:${note}`] : [])];
    },
    settle(saved) {
      dropRunCopy(current, original, spare);
      // Put back, and no record needs it any more.
      if (back && !saved) { try { dropKept(original.kept); } catch { /* listed when COM8 is uninstalled */ } }
    },
  };
}

// Earlier plugins kept aside that no record needs: left for the user when a restore failed or a plugin was
// released, and what a copy cut off left (its name starts with UNFINISHED). Reported when COM8 is uninstalled.
export function antigravityLeftovers(record) {
  try {
    return fs.readdirSync(keptRoot()).filter((name) => name.startsWith("antigravity-"))
      .map((name) => path.join(keptRoot(), name)).filter((kept) => kept !== record?.original?.kept);
  } catch { return []; }
}

// One line for doctor: what the client holds, without changing anything. Without inspect, agy is not run: the line
// says what the record holds.
export function antigravityStatus(record, { inspect = true } = {}) {
  const unsure = record?.uncertain ? "; a step did not finish, so run com8 setup --antigravity or com8 uninstall --antigravity" : "";
  if (!inspect) return `registered by this installation${unsure}; agy not run (com8 doctor --clients runs it)`;
  if (!executable("agy")) return "agy CLI not found" + unsure;
  try {
    const state = snapshotAntigravity(10000);
    return (!state.installed ? "not installed" : `${state.enabled ? "installed and enabled" : "installed but disabled"} (${state.version || "no version"})`) + unsure;
  } catch { return "unknown (plugin inspection unsupported or failed)" + unsure; }
}
