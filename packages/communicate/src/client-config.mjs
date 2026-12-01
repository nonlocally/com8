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
import path from "node:path";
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

// The first existing folder, from the root down to dir, that an account other than its owner can write. A folder
// that root owns with the sticky bit set (/tmp) is safe: nobody can rename or remove another account's entries in it.
function writableByOthers(dir) {
  const real = fs.realpathSync(dir);
  let current = path.parse(real).root;
  for (const part of ["", ...real.slice(current.length).split(path.sep).filter(Boolean)]) {
    current = path.join(current, part);
    const stat = fs.lstatSync(current);
    if ((stat.mode & 0o022) && !(stat.uid === 0 && (stat.mode & 0o1000))) return current;
  }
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
  const refuse = (reason) => { throw new ClientConfigRefusal(client, file, target, reason); };
  try { assertManagedPath(path.dirname(file)); } catch (error) { refuse(`the link's folder is not one setup writes in (${error.message})`); }
  if (info.uid !== process.getuid()) refuse(`the link belongs to another account (${accountName(info.uid)})`);
  const openFolder = writableByOthers(path.dirname(file));
  if (openFolder) refuse(`another account can write ${openFolder}, so it could replace the link`);
  let leadsTo;
  try { leadsTo = fs.lstatSync(target); } catch (error) { if (error.code === "ENOENT") refuse("nothing is there (a dangling link)"); throw error; }
  if (leadsTo.isSymbolicLink()) refuse("it leads to another link (a chain of links); point the link straight at the file");
  if (!leadsTo.isFile()) refuse("it does not lead to a regular file");
  if (leadsTo.uid !== process.getuid()) refuse(`the file belongs to another account (${accountName(leadsTo.uid)})`);
  if (leadsTo.mode & 0o022) refuse("another account can write the file");
  // The checks above judged the link's text. The system follows it component by component, so `sub/../file` through
  // a linked folder reaches another file: it must be the very file checked.
  const reached = fs.statSync(file);
  if (reached.dev !== leadsTo.dev || reached.ino !== leadsTo.ino)
    refuse("its text passes through another link, so it reaches a different file than it names; point the link straight at the file");
  let write;
  try { write = assertManagedPath(target); }
  catch (error) { refuse(/symlinked/i.test(error.message) ? `the path to the file passes through another link (${error.message})` : error.message); }
  const openTargetFolder = writableByOthers(path.dirname(write));
  if (openTargetFolder) refuse(`another account can write ${openTargetFolder}, so it could replace the file`);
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
    return `warning: ${file} was a symlink to ${target}, and a client CLI ${after === null ? "replaced it with a regular file" : `pointed it at ${after}`} ` +
      `during this run. ${target} no longer receives its changes. To keep the link, copy ${file} over ${target}, then run: ln -sf ${target} ${file}`;
  };
}
