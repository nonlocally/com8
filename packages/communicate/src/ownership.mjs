// Who can change the tools COM8 runs. On a shared machine a tool can come from another account's prefix (its
// Homebrew, say), and that account can upgrade, replace or remove it at any time.
import fs from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { executable } from "./lifecycle.mjs";

const names = new Map();
export function accountName(uid) {
  if (!names.has(uid)) {
    const result = spawnSync("id", ["-nu", String(uid)], { encoding: "utf8", timeout: 5000 });
    names.set(uid, (result.status === 0 && result.stdout.trim()) || `uid ${uid}`);
  }
  return names.get(uid);
}

// A tool's line: where it is on PATH, the file it leads to and that file's owner. The warning names every other
// account (neither this user nor root) that owns the PATH entry, its folder or the file it leads to.
export function describeTool(name, file, { uid = process.getuid() } = {}) {
  if (!file) return { line: "not on PATH", warning: null };
  let real = file;
  try { real = fs.realpathSync(file); } catch { /* reported as it is named */ }
  const owners = [];
  for (const [entry, stat] of [[path.dirname(file), fs.statSync], [file, fs.lstatSync], [real, fs.statSync]])
    try { owners.push(stat(entry).uid); } catch { /* a missing part has no owner */ }
  const owner = fs.existsSync(real) ? accountName(fs.statSync(real).uid) : "unknown";
  const others = [...new Set(owners.filter((id) => id !== uid && id !== 0))].map(accountName);
  return { line: `${file}${real !== file ? ` -> ${real}` : ""} (owner ${owner})`,
    warning: others.length ? `${name} belongs to another account (${others.join(", ")}), which can change or remove it; install your own and put it first on PATH` : null };
}

// node, python3 and tmux as COM8 finds them on PATH, and the login shell that tmux starts.
export function toolReport(options = {}) {
  const tools = [["node", executable("node")], ["python3", executable(process.env.COM8_PYTHON || "python3")], ["tmux", executable("tmux")]];
  if (process.env.SHELL) tools.push(["login shell", process.env.SHELL]);
  return tools.map(([name, file]) => {
    const found = describeTool(name, file, options);
    if (!file && name === "node") found.warning = `node is not on PATH: clients start COM8's MCP server with the node on PATH (this command runs ${process.execPath})`;
    return { name, ...found };
  });
}
