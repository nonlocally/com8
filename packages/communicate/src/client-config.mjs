// A client's configuration file that setup changes: Claude Code's settings.json, which setup writes, and Codex's
// config.toml, which Codex's own config API writes at the path setup gives it. People often keep these files in a
// dotfiles folder and link them into place. A link someone else planted must never make setup write elsewhere, so
// setup writes through a link only when nobody but this user could have made it or could change where it leads:
//   - the link is this user's, and no other account can write any folder above it;
//   - it leads, in one step, to a regular file this user owns that no other account can write, and no other account
//     can write any folder above that file;
//   - the path to the file has no further link (a chain of links, or a linked folder) other than the system's own
//     root-owned aliases such as /tmp and /var on macOS.
// Setup then writes the file the link leads to, and the link stays as it is. Anything else is refused.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { assertManagedPath } from "./lifecycle.mjs";
import { accountName } from "./ownership.mjs";

const LABEL = { claude: "Claude Code settings", codex: "Codex configuration" };

export class ClientConfigRefusal extends Error {
  constructor(client, file, target, reason) {
    super(target
      ? `Refusing to write ${LABEL[client]} through the symlink ${file} -> ${target}: ${reason}. Setup writes through a ` +
        "link only to a regular file you own, reached in one step, when no other account can write the file, the link's " +
        "folders or the file's folders."
      : `Refusing to write ${LABEL[client]} at ${file}: ${reason}.`);
    Object.assign(this, { client, file, target, reason });
  }
}

// A user-private group: this user's primary group, named after the user, with no other member. Debian, Ubuntu,
// Fedora and RHEL give each user one with a umask of 002, so dotfiles there are group-writable, yet only this user can
// write them. It is vouched for only where the local files are the whole account database, since a directory (LDAP,
// SSSD, NIS, Directory Services) can add members or a group with the same gid that these files do not show:
//   - on Linux only (macOS answers from Directory Services, and gives no user a private group);
//   - /etc/nsswitch.conf names `files` alone on every line for passwd and for group, and initgroups is absent or
//     `files` alone;
//   - neither file has an NIS line (+ or -);
//   - exactly one group in /etc/group has this gid: the user's, with no other member listed, and no other account
//     in /etc/passwd has it as its primary group.
const localFile = (file) => { try { return fs.readFileSync(file, "utf8"); } catch { return ""; } };
let accountFiles;
const entries = (text) => text.split("\n").filter((line) => line.trim() && !line.trimStart().startsWith("#"));
// The sources /etc/nsswitch.conf names for a database, one list per line that names it. glibc versions differ on which
// of two lines they read, so a check needs every one.
// glibc also reads `group : files`, with space before the colon.
const sources = (nsswitch, database) => entries(nsswitch).map((entry) => entry.replace(/#.*/, "").trim().match(/^(\w+)\s*:(.*)$/))
  .filter((match) => match?.[1] === database).map((match) => match[2].trim().split(/\s+/).join(" "));
const filesAlone = (nsswitch, database) => { const lines = sources(nsswitch, database); return lines.length > 0 && lines.every((line) => line === "files"); };
export function isUserPrivateGroup(gid, options = {}) {
  accountFiles ??= { group: localFile("/etc/group"), passwd: localFile("/etc/passwd"), nsswitch: localFile("/etc/nsswitch.conf") };
  const { platform = process.platform, nsswitch = accountFiles.nsswitch, group = accountFiles.group, passwd = accountFiles.passwd,
    user = os.userInfo().username, uid = process.getuid(), primary = process.getgid() } = options;
  if (platform !== "linux" || gid !== primary) return false;
  if (!filesAlone(nsswitch, "passwd") || !filesAlone(nsswitch, "group")) return false;
  // initgroups, when set, gives a user's supplementary groups: absent, or the files alone.
  if (sources(nsswitch, "initgroups").some((line) => line !== "files")) return false;
  if ([...entries(group), ...entries(passwd)].some((line) => /^[+-]/.test(line))) return false;
  const sameGid = entries(group).map((line) => line.split(":")).filter((fields) => /^\d+$/.test(fields[2] || "") && Number(fields[2]) === gid);
  if (sameGid.length !== 1 || sameGid[0][0] !== user) return false;
  if ((sameGid[0][3] || "").split(",").map((name) => name.trim()).some((name) => name && name !== user)) return false;
  return !entries(passwd).map((line) => line.split(":"))
    .some(([name, , id, primaryGid]) => name && name !== user && Number(id) !== uid && /^\d+$/.test(primaryGid || "") && Number(primaryGid) === gid);
}
// Whether a path has an ACL beyond its mode bits (Linux): true, false, or null when this system cannot tell. A POSIX
// ACL's mask shows in the group bits, so a group-write bit may admit a named account the group does not include. The
// ACL attributes are listed with python3 (which COM8 needs): a POSIX access or default ACL, or an NFSv4 ACL, which
// getfacl and ls do not show. When they cannot be listed (python3 missing, or the filesystem or call refuses), it
// cannot tell. getfacl, when present, is asked as well.
const ACL_PROBE = `import os, sys
try:
    names = os.listxattr(sys.argv[1], follow_symlinks=False)
except OSError:
    sys.exit(2)
print(1 if any(name in names for name in ("system.posix_acl_access", "system.posix_acl_default", "system.nfs4_acl")) else 0)`;
const runQuiet = (command, args) => spawnSync(command, args, { encoding: "utf8", timeout: 5000, stdio: ["ignore", "pipe", "ignore"] });
export function posixAcl(file, { run = runQuiet, python = process.env.COM8_PYTHON || "python3" } = {}) {
  const listed = run(python, ["-I", "-B", "-c", ACL_PROBE, file]);
  const answer = listed.error || listed.status !== 0 ? null : listed.stdout.trim();
  if (answer !== "0" && answer !== "1") return null;
  if (answer === "1") return true;
  for (const getfacl of ["/usr/bin/getfacl", "/bin/getfacl"]) {
    // --skip-base prints nothing for a file whose ACL is its mode bits.
    const shown = run(getfacl, ["--absolute-names", "--skip-base", "--", file]);
    if (shown.error?.code === "ENOENT") continue;
    return shown.status === 0 ? shown.stdout.trim() !== "" : null;
  }
  return false;
}
// Group write is excused only for this user's private group, and only when the path has no ACL: one that cannot be
// read counts as one.
export function groupWriteExcused(file, stat, options = {}) {
  if (!(stat.mode & 0o020)) return true;
  return isUserPrivateGroup(stat.gid, options) && (options.acl || posixAcl)(file) === false;
}
// The settings file setup writes is a new temporary file in the target's folder, given the target's mode. A default
// ACL on that folder (which its mode bits do not show) passes to the new file, and the file's group-write bit then
// opens it to the accounts that ACL names. So a group-writable target is excused only when its folder has no ACL
// either; one that cannot be read counts as one.
export function targetGroupWriteSafe(file, stat, options = {}) {
  if (!(stat.mode & 0o020)) return true;
  return groupWriteExcused(file, stat, options) && (options.acl || posixAcl)(path.dirname(file)) === false;
}
// Whether an account other than the owner can write it: world write, or group write that is not excused.
const othersMayWrite = (stat, file) => (stat.mode & 0o002) !== 0 || !groupWriteExcused(file, stat);
// How to close a path another account can write: chmod for this user's own; for another account's (root's shared
// folder, say), whose it is, since changing it is not this user's to do.
export function writeAdvice(file) {
  let owner;
  try { owner = fs.lstatSync(file).uid; } catch { return ""; }
  return owner === process.getuid() ? ` (chmod g-w,o-w '${file.replaceAll("'", "'\\''")}' fixes that)`
    : ` (it belongs to ${accountName(owner)}: keep the file in a folder only you can write)`;
}
const fix = writeAdvice;

// Every folder from the root down to dir, by its real path.
function folders(dir) {
  const real = fs.realpathSync.native(dir);
  let current = path.parse(real).root;
  return ["", ...real.slice(current.length).split(path.sep).filter(Boolean)].map((part) => (current = path.join(current, part)));
}

// The first existing folder, from the root down to dir, that an account other than its owner can write. A folder
// that root owns with the sticky bit set (/tmp) is safe: nobody can rename or remove another account's entries in it.
function writableByOthers(dir) {
  for (const current of folders(dir)) {
    const stat = fs.lstatSync(current);
    if (othersMayWrite(stat, current) && !(stat.uid === 0 && (stat.mode & 0o1000))) return current;
  }
  return null;
}

// On macOS an access control entry can let another account write a folder or file whose mode bits do not (Finder's
// Sharing & Permissions, or one inherited from a shared parent). Linux shows POSIX ACLs in the group mode bits, which
// groupWriteExcused checks. The
// first of `paths` with an entry that allows anyone but this user to change it, and that entry; null when none does.
const ACL_WRITE = new Set(["write", "append", "add_file", "add_subdirectory", "delete_child", "delete", "writeattr", "writeextattr", "writesecurity", "chown"]);
// One entry as `ls -le` prints it ("0: group:Domain Users inherited allow write,append"): whether it lets anyone but
// `me` change the folder or file. A name may hold spaces (directory groups such as "EXAMPLE\Domain Users"). An entry
// this cannot read counts as one that does: it is refused, never passed over.
export function aclEntryUnsafe(entry, me = `user:${os.userInfo().username}`) {
  const match = entry.trim().match(/^\d+: (.+?)(?: inherited)? (allow|deny) ([\w,]+)$/);
  if (!match) return true;
  return match[2] === "allow" && match[1] !== me && match[3].split(",").some((right) => ACL_WRITE.has(right));
}
function aclWritable(paths) {
  if (process.platform !== "darwin" || !paths.length) return null;
  const me = `user:${os.userInfo().username}`;
  // -f keeps the order given; each entry's ACL lines follow its own line.
  const list = (batch) => {
    const result = spawnSync("/bin/ls", ["-ldef", ...batch], { encoding: "utf8", timeout: 10000 });
    if (result.status !== 0) throw new Error(`cannot read the access control list of ${batch.join(", ")}`);
    const entries = [];
    for (const line of result.stdout.split("\n").filter(Boolean)) {
      if (/^\s*\d+: /.test(line)) entries.at(-1)?.push(line.trim());
      else entries.push([]);
    }
    return entries;
  };
  let entries = list(paths);
  // A name with a line break would shift the entries: then each path is listed on its own.
  if (entries.length !== paths.length) entries = paths.map((file) => list([file])[0] || []);
  for (const [index, acl] of entries.entries()) for (const entry of acl)
    if (aclEntryUnsafe(entry, me)) return { path: paths[index], entry };
  return null;
}

// What setup writes for this client file: { file, write, link }. `write` is the file itself, or the file its link
// leads to; `link` is null or { text, target }. Throws a ClientConfigRefusal when setup must not write it.
export function clientConfig(client, file) {
  let info;
  try { info = fs.lstatSync(file); } catch (error) { if (error.code !== "ENOENT") throw error; }
  if (!info?.isSymbolicLink()) {
    try { assertManagedPath(file); } catch (error) { throw new ClientConfigRefusal(client, file, null, error.message); }
    return { file, write: file, link: null };
  }
  const text = fs.readlinkSync(file);
  const target = path.resolve(path.dirname(file), text);
  try { return judgeLink(client, file, info, text, target); }
  catch (error) {
    if (error instanceof ClientConfigRefusal) throw error;
    // Anything the system will not show of the way (a regular file used as a folder, a folder setup cannot read)
    // is a refusal like any other, with the plan and the choices.
    throw new ClientConfigRefusal(client, file, target, `setup cannot follow it to the file (${error.code || error.message})`);
  }
}

function judgeLink(client, file, info, text, target) {
  const refuse = (reason) => { throw new ClientConfigRefusal(client, file, target, reason); };
  try { assertManagedPath(path.dirname(file)); } catch (error) { refuse(`the link's folder is not one setup writes in (${error.message})`); }
  if (info.uid !== process.getuid()) refuse(`the link belongs to another account (${accountName(info.uid)})`);
  const openFolder = writableByOthers(path.dirname(file));
  if (openFolder) refuse(`another account can write ${openFolder}, so it could replace the link${fix(openFolder)}`);
  let leadsTo;
  try { leadsTo = fs.lstatSync(target); } catch (error) { if (error.code === "ENOENT") refuse("nothing is there (a dangling link)"); throw error; }  // others: see clientConfig
  if (leadsTo.isSymbolicLink()) refuse("it leads to another link (a chain of links); point the link straight at the file");
  if (!leadsTo.isFile()) refuse("it does not lead to a regular file");
  if (leadsTo.uid !== process.getuid()) refuse(`the file belongs to another account (${accountName(leadsTo.uid)})`);
  if (othersMayWrite(leadsTo, target)) refuse(`another account can write the file${fix(target)}`);
  // The checks above judged the link's text. The system follows it component by component, so `sub/../file` through
  // a linked folder reaches another file: it must be the very file checked.
  const reached = fs.statSync(file);
  if (reached.dev !== leadsTo.dev || reached.ino !== leadsTo.ino)
    refuse("its text passes through another link, so it reaches a different file than it names; point the link straight at the file");
  let write;
  try { write = assertManagedPath(target); }
  catch (error) { refuse(/symlinked/i.test(error.message) ? `the path to the file passes through another link (${error.message})` : error.message); }
  if (!targetGroupWriteSafe(write, leadsTo))
    refuse(`the file is group-writable and its folder ${path.dirname(write)} may carry an access control list the new copy would inherit${fix(write)}`);
  const openTargetFolder = writableByOthers(path.dirname(write));
  if (openTargetFolder) refuse(`another account can write ${openTargetFolder}, so it could replace the file${fix(openTargetFolder)}`);
  const granted = aclWritable([...new Set([...folders(path.dirname(file)), ...folders(path.dirname(write))]), write]);
  if (granted) refuse(`an access control entry on ${granted.path} lets another account write it, or setup cannot read it (${granted.entry}); see ls -led '${granted.path}'`);
  return { file, write, link: { text, target: write } };
}

// For a plan line: where setup writes this file.
export const describeConfig = (config) => config.link ? `${config.file}, a symlink: setup writes ${config.link.target} and keeps the link` : config.file;

// A client CLI writes this file too (`claude plugin ...`, `codex plugin ...`). Setup cannot control how. Note the
// link now, and say after the run if a client replaced it with a file; nothing is changed back automatically.
export function watchLink(file) {
  let before = null;
  try { before = fs.readlinkSync(file); } catch { return () => null; }
  return () => {
    let after = null;
    try { after = fs.readlinkSync(file); } catch { /* replaced or removed */ }
    if (after === before) return null;
    const target = path.resolve(path.dirname(file), before);
    // Quoted for the shell, and the link gets back its own text (a relative link stays relative).
    const quote = (value) => `'${String(value).replaceAll("'", "'\\''")}'`;
    const keep = after === null ? `cp -- ${quote(file)} ${quote(target)} && ` : "";
    return `warning: ${file} was a symlink to ${target}, and a client CLI ${after === null ? "replaced it with a regular file" : `pointed it at ${after}`} ` +
      `during this run. ${target} no longer receives its changes. To keep the link, run: ${keep}ln -sfn -- ${quote(before)} ${quote(file)}`;
  };
}
