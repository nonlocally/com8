#!/usr/bin/env node
// Isolated model of Antigravity CLI's plugin store; --real-client uses the actual CLI. Either way its home is a
// throwaway folder (it keeps its plugins under $HOME), no model is called and no live configuration is read.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { createHash } from "node:crypto";
import { isDeepStrictEqual } from "node:util";
import { UNFINISHED } from "../src/antigravity.mjs";

const pkg = path.resolve(fileURLToPath(new URL("..", import.meta.url))), cli = path.join(pkg, "src/com8.mjs");
const real = process.argv.includes("--real-client"), temp = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), "com8-agy-restoration-"));
const originalEnv = { ...process.env }, NAME = "communicate";
// Whether this system renames a read-only folder within its parent. Most do; a macOS CI guest was seen to refuse, with
// EACCES or EPERM. Where it refuses, COM8 gives a read-only folder of its kept copies its owner's write permission for
// the rename alone, so the cases that set aside a read-only folder (kept-copy-read-only-folder,
// read-only-stale-folder-under-a-kept-name) expect the same on both kinds of system. The probe only says which kind
// this run had.
let readOnlyRenameRefusal = null;
const renamesReadOnlyFolder = (() => {
  const probe = fs.mkdtempSync(path.join(temp, "rename-probe-")), folder = path.join(probe, "read-only");
  fs.mkdirSync(folder); fs.chmodSync(folder, 0o555);
  let at = folder;
  try { fs.renameSync(folder, path.join(probe, "renamed")); at = path.join(probe, "renamed"); return true; }
  catch (error) { readOnlyRenameRefusal = String(error.message).split(", rename ")[0]; return false; }
  finally { fs.chmodSync(at, 0o755); fs.rmSync(probe, { recursive: true, force: true }); }
})();
console.log(`this system ${renamesReadOnlyFolder ? "renames" : `refuses to rename (${readOnlyRenameRefusal})`} a read-only folder within its parent`);
const escaped = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
// A shim for COM8's own process (src/com8.mjs), loaded with --import by the cases that need it. It refuses to rename a
// folder of the kept copies that its owner cannot write, as the CI guest does. The first time COM8 goes to change or
// open such a folder, it can put something else in its place, as a process racing COM8 could: a link to the file
// SWAP_VICTIM names, or, with SWAP_FOLDER=1, another read-only folder. With REFUSE_RESTORE=1 it refuses to give such a
// folder a mode without its owner's write permission, as a restore that fails would.
const raceShim = path.join(temp, "kept-race-shim.mjs");
fs.writeFileSync(raceShim, [
  'import fs from "node:fs"; import path from "node:path"; import { syncBuiltinESMExports } from "node:module";',
  'const keptFolder = (t) => path.basename(path.dirname(String(t))) === "client-backups" && path.basename(String(t)).startsWith("antigravity-");',
  'const locked = (t) => { try { const i = fs.lstatSync(t); return keptFolder(t) && i.isDirectory() && !(i.mode & 0o200); } catch { return false; } };',
  'const refusal = (code, text, call, t, d) => Object.assign(new Error(code + ": " + text + ", " + call + " \'" + t + "\'" + (d ? " -> \'" + d + "\'" : "")), { code, syscall: call, path: String(t) });',
  'const { renameSync, chmodSync, openSync, fchmodSync, fstatSync, symlinkSync, mkdirSync, writeFileSync } = fs;',
  'let raced = false;',
  'function race(t) {',
  '  if (raced || !(process.env.SWAP_VICTIM || process.env.SWAP_FOLDER === "1") || !locked(t)) return;',
  '  raced = true; const away = t + "-moved-by-a-racer";',
  '  chmodSync(t, 0o755); renameSync(t, away); chmodSync(away, 0o555);',
  '  if (process.env.SWAP_VICTIM) symlinkSync(process.env.SWAP_VICTIM, t);',
  '  else { mkdirSync(t); writeFileSync(path.join(t, "racer"), "a racer\'s\\n"); chmodSync(t, 0o555); }',
  '}',
  'if ((process.argv[1] || "").endsWith(path.join("src", "com8.mjs"))) {',
  '  fs.renameSync = function (s, t, ...r) { if (locked(s)) throw refusal("EACCES", "permission denied", "rename", s, t); return renameSync.call(this, s, t, ...r); };',
  '  fs.openSync = function (t, ...r) { race(t); return openSync.call(this, t, ...r); };',
  '  fs.chmodSync = function (t, m, ...r) { race(t); if (process.env.REFUSE_RESTORE === "1" && keptFolder(t) && !(m & 0o200)) throw refusal("EPERM", "operation not permitted", "chmod", t); return chmodSync.call(this, t, m, ...r); };',
  '  fs.fchmodSync = function (fd, m, ...r) { if (process.env.REFUSE_RESTORE === "1" && fstatSync(fd).isDirectory() && !(m & 0o200)) throw refusal("EPERM", "operation not permitted", "fchmod", fd); return fchmodSync.call(this, fd, m, ...r); };',
  '  syncBuiltinESMExports();',
  '}',
].join("\n") + "\n");
function withRaceShim(extra, body) {
  const before = { ...process.env };
  Object.assign(process.env, extra, { NODE_OPTIONS: [originalEnv.NODE_OPTIONS, "--import=" + raceShim].filter(Boolean).join(" ") });
  try { return body(); }
  finally { for (const key of Object.keys(process.env)) if (!(key in before)) delete process.env[key]; Object.assign(process.env, before); }
}
// Make every folder of kept copies writable again for the clean-up, without following a link put among them.
const unlockKept = () => { for (const dir of kept()) if (fs.lstatSync(dir).isDirectory()) fs.chmodSync(dir, 0o755); };
// What the real client was seen to do: a plugin is a folder copied whole into its store, through symbolic links
// (a link to a file arrives as that file; a link that points nowhere, or outside the plugin, stops the install); a
// disabled plugin stays disabled across a reinstall; uninstall succeeds whether or not the plugin is there. The
// stand-in copies by walking the folder (`copy`): fs.cpSync keeps a link below the top as a link on some Node releases.
const fake = `#!/usr/bin/env node
const fs=require('node:fs'),path=require('node:path'),a=process.argv.slice(2),h=process.env.HOME;
const config=path.join(h,'.gemini/config'),store=path.join(config,'plugins'),settings=path.join(config,'config.json');
fs.appendFileSync(path.join(h,'agy.log'),JSON.stringify(a)+'\\n');
if(a[0]==='--version'){console.log('1.5.15');process.exit(0);}
if(a[0]!=='plugin')process.exit(7);
fs.mkdirSync(store,{recursive:true});
const s=fs.existsSync(settings)?JSON.parse(fs.readFileSync(settings)):{};s.plugins??={};
const save=()=>fs.writeFileSync(settings,JSON.stringify(s));
const manifest=(dir)=>JSON.parse(fs.readFileSync(path.join(dir,'.antigravity-plugin/plugin.json')));
const copy=(s,d)=>{const st=fs.statSync(s);if(st.isDirectory()){fs.mkdirSync(d);for(const n of fs.readdirSync(s))copy(path.join(s,n),path.join(d,n));}else fs.copyFileSync(s,d);fs.chmodSync(d,st.mode&0o7777);};
if(a[1]==='list'){
 if(fs.existsSync(path.join(h,'fail-list')))process.exit(1);
 console.log(JSON.stringify(fs.readdirSync(store).map((name)=>({name,enabled:s.plugins[name]?.enabled!==false,
  version:manifest(path.join(store,name)).version,source:'antigravity',path:path.join(store,name),skills:[],mcpServers:['communicate']}))));
 process.exit(0);
}
if(a[1]==='install'){
 if(!a[2]||!fs.existsSync(a[2])||!fs.statSync(a[2]).isDirectory()){console.error('Error: install target must be a directory: '+a[2]);process.exit(1);}
 if(a[2].includes('/client-backups/')&&fs.existsSync(path.join(h,'fail-restore')))process.exit(9);
 if(a[2].includes('/client-backups/')&&fs.existsSync(path.join(h,'fail-restore-once'))){fs.rmSync(path.join(h,'fail-restore-once'));process.exit(9);}
 if(a[2].includes('/client-backups/')&&fs.existsSync(path.join(h,'break-ledger-then-fail-restore'))){const l=path.join(process.env.COMMUNICATE_DATA,'install.json');
  if(!fs.existsSync(l+'.held')){fs.renameSync(l,l+'.held');fs.symlinkSync(l+'.held',l);}
  else{fs.rmSync(l);fs.renameSync(l+'.held',l);fs.rmSync(path.join(h,'break-ledger-then-fail-restore'));fs.writeFileSync(path.join(h,'partial-restore'),'fixture');}}
 if(a[2].includes('/client-backups/')&&fs.existsSync(path.join(h,'break-ledger-and-fail-restore-once'))){fs.rmSync(path.join(h,'break-ledger-and-fail-restore-once'));const l=path.join(process.env.COMMUNICATE_DATA,'install.json');fs.renameSync(l,l+'.held');fs.symlinkSync(l+'.held',l);process.exit(9);}
 if(a[2].includes('/client-backups/')&&fs.existsSync(path.join(h,'break-ledger-then-mend'))){const l=path.join(process.env.COMMUNICATE_DATA,'install.json');
  if(!fs.existsSync(l+'.held')){fs.renameSync(l,l+'.held');fs.symlinkSync(l+'.held',l);}
  else{fs.rmSync(l);fs.renameSync(l+'.held',l);fs.rmSync(path.join(h,'break-ledger-then-mend'));}}
 if(a[2].includes('/client-backups/')&&fs.existsSync(path.join(h,'interrupt-mid-restore'))){fs.rmSync(path.join(h,'interrupt-mid-restore'));const d=path.join(store,manifest(a[2]).name);fs.rmSync(d,{recursive:true,force:true});fs.mkdirSync(path.join(d,'.antigravity-plugin'),{recursive:true});fs.copyFileSync(path.join(a[2],'.antigravity-plugin/plugin.json'),path.join(d,'.antigravity-plugin/plugin.json'));process.kill(process.ppid,'SIGINT');process.exit(0);}
 if(a[2].includes('/client-backups/')&&fs.existsSync(path.join(h,'partial-restore'))){const d=path.join(store,manifest(a[2]).name);fs.rmSync(d,{recursive:true,force:true});fs.mkdirSync(path.join(d,'.antigravity-plugin'),{recursive:true});fs.copyFileSync(path.join(a[2],'.antigravity-plugin/plugin.json'),path.join(d,'.antigravity-plugin/plugin.json'));process.exit(9);}
 if(a[2].includes('/integrations/')&&fs.existsSync(path.join(h,'ignore-install'))){console.log('  [ok]    '+manifest(a[2]).name);process.exit(0);}
 if(a[2].includes('/client-backups/')&&fs.existsSync(path.join(h,'ignore-restore'))){console.log('  [ok]    '+manifest(a[2]).name);process.exit(0);}
 const top=fs.realpathSync(a[2]);
 const check=(d)=>{for(const n of fs.readdirSync(d)){const f=path.join(d,n);if(fs.lstatSync(f).isSymbolicLink()){
  if(!fs.existsSync(f)){console.error('Error: failed to copy plugin: lstat '+f+': no such file or directory');process.exit(1);}
  const r=fs.realpathSync(f);if(r!==top&&!r.startsWith(top+path.sep)){console.error('Error: failed to copy plugin: symlink '+f+' points outside '+top);process.exit(1);}}
  if(fs.statSync(f).isDirectory())check(f);}};
 check(a[2]);
 if(a[2].includes('/client-backups/')&&fs.existsSync(path.join(h,'lock-kept-top-after-restore'))){fs.rmSync(path.join(h,'lock-kept-top-after-restore'));const d=path.join(store,manifest(a[2]).name);fs.rmSync(d,{recursive:true,force:true});copy(a[2],d);fs.chmodSync(a[2],0o555);console.log('  [ok]    '+manifest(a[2]).name);process.exit(0);}
 if(a[2].includes('/client-backups/')&&fs.existsSync(path.join(h,'lock-kept-after-restore'))){fs.rmSync(path.join(h,'lock-kept-after-restore'));const d=path.join(store,manifest(a[2]).name);fs.rmSync(d,{recursive:true,force:true});copy(a[2],d);fs.chmodSync(path.join(a[2],'skills/communicate'),0o555);console.log('  [ok]    '+manifest(a[2]).name);process.exit(0);}
 if(a[2].includes('/integrations/')&&fs.existsSync(path.join(h,'interrupt-before-install'))){fs.rmSync(path.join(h,'interrupt-before-install'));process.kill(process.ppid,'SIGINT');process.exit(0);}
 const dir=path.join(store,manifest(a[2]).name);const unlock=(d)=>{fs.chmodSync(d,0o755);for(const n of fs.readdirSync(d)){const f=path.join(d,n);if(fs.lstatSync(f).isDirectory())unlock(f);}};if(fs.existsSync(path.join(h,'writable-store'))&&fs.existsSync(dir))unlock(dir);fs.rmSync(dir,{recursive:true,force:true});copy(a[2],dir);
 if(a[2].includes('/integrations/')&&fs.existsSync(path.join(h,'break-ledger'))){const l=path.join(process.env.COMMUNICATE_DATA,'install.json');fs.renameSync(l,l+'.held');fs.symlinkSync(l+'.held',l);}
 if(a[2].includes('/integrations/')&&fs.existsSync(path.join(h,'interrupt-mid-install'))){fs.rmSync(path.join(h,'interrupt-mid-install'));fs.rmSync(dir,{recursive:true,force:true});fs.mkdirSync(path.join(dir,'.antigravity-plugin'),{recursive:true});fs.copyFileSync(path.join(a[2],'.antigravity-plugin/plugin.json'),path.join(dir,'.antigravity-plugin/plugin.json'));process.kill(process.ppid,'SIGINT');process.exit(0);}
 if(a[2].includes('/integrations/')&&fs.existsSync(path.join(h,'interrupt-after-install'))){fs.rmSync(path.join(h,'interrupt-after-install'));process.kill(process.ppid,'SIGINT');process.exit(0);}
 if(a[2].includes('/integrations/')&&fs.existsSync(path.join(h,'fail-activation')))process.exit(9);
 console.log('  [ok]    '+manifest(a[2]).name);process.exit(0);
}
if(a[1]==='uninstall'){fs.rmSync(path.join(store,a[2]),{recursive:true,force:true});delete s.plugins[a[2]];save();console.log('Uninstalled plugin "'+a[2]+'"');process.exit(0);}
if(['enable','disable'].includes(a[1])){
 if(!fs.existsSync(path.join(store,a[2]))){console.error('Error: plugin "'+a[2]+'" not found or invalid');process.exit(1);}
 if(a[1]==='disable')s.plugins[a[2]]={enabled:false};else delete s.plugins[a[2]];
 save();process.exit(0);
}
process.exit(10);
`;

function run(entry, args, success = true, cwd = undefined) {
  const result = spawnSync(process.execPath, [entry, ...args], { encoding: "utf8", env: process.env, timeout: 120000, cwd });
  assert.equal(result.status === 0, success, args.join(" ") + "\n" + result.stdout + result.stderr); return result;
}
function client(args) {
  const result = spawnSync("agy", args, { encoding: "utf8", env: process.env, timeout: 60000, stdio: ["ignore", "pipe", "pipe"] });
  assert.equal(result.status, 0, "agy " + args.join(" ") + "\n" + result.stderr); return result.stdout;
}
// Every file of a plugin folder with a hash of its bytes, through symbolic links as the client copies them.
function tree(dir) {
  const files = Object.create(null);
  const walk = (at) => { for (const name of fs.readdirSync(at)) {
    const file = path.join(at, name);
    if (fs.statSync(file).isDirectory()) walk(file); else files[path.relative(dir, file)] = createHash("sha256").update(fs.readFileSync(file)).digest("hex");
  } };
  walk(dir); return files;
}
// The symbolic links in a folder, by their path in it; none is followed.
function links(dir) {
  const found = [];
  const walk = (at) => { for (const name of fs.readdirSync(at)) {
    const file = path.join(at, name), stat = fs.lstatSync(file);
    if (stat.isSymbolicLink()) found.push(path.relative(dir, file)); else if (stat.isDirectory()) walk(file);
  } };
  walk(dir); return found.sort();
}
function state() {
  const row = JSON.parse(client(["plugin", "list", "--json"])).find((item) => item.name === NAME);
  return { installed: !!row, enabled: row?.enabled ?? false, version: row?.version ?? null, files: row ? tree(row.path) : null };
}
const ledger = (f) => JSON.parse(fs.readFileSync(f.ledger));
// The copies of earlier plugins that setup keeps aside.
const keptDir = () => path.join(process.env.COMMUNICATE_DATA, "client-backups");
const kept = () => fs.existsSync(keptDir()) ? fs.readdirSync(keptDir()).map((name) => path.join(keptDir(), name)) : [];
const calls = (f) => fs.existsSync(path.join(f.home, "agy.log")) ? fs.readFileSync(path.join(f.home, "agy.log"), "utf8").trim().split("\n").length : 0;
function fixture(name) {
  const home = path.join(temp, name); fs.mkdirSync(home, { mode: 0o700 });
  process.env = Object.fromEntries(Object.entries(originalEnv).filter(([key]) => !/^(CODEX_|COMM|COM8|ANU|CLAUDE|XDG|OPENAI|GEMINI|ANTIGRAVITY)/.test(key) && !["TMUX", "TMUX_PANE"].includes(key)));
  Object.assign(process.env, { HOME: home, CLAUDE_CONFIG_DIR: path.join(home, ".claude"), CODEX_HOME: path.join(home, ".codex"),
    COMMUNICATE_DATA: path.join(home, "data"), COMM_STATE: path.join(home, "state"), COM8_SOCK_DIR: path.join(home, "sockets") });
  // Nothing but this fixture's client, node and the system's own tools: no other client on this machine is found.
  fs.mkdirSync(path.join(home, "bin")); fs.mkdirSync(path.join(home, "tools"));
  fs.symlinkSync(process.execPath, path.join(home, "tools/node"));
  if (real) {
    const found = (originalEnv.PATH || "").split(path.delimiter).map((dir) => path.join(dir, "agy")).find((file) => fs.existsSync(file));
    assert(found, "--real-client needs agy on PATH"); fs.symlinkSync(fs.realpathSync(found), path.join(home, "tools/agy"));
  } else fs.writeFileSync(path.join(home, "bin/agy"), fake, { mode: 0o755 });
  process.env.PATH = [path.join(home, "bin"), path.join(home, "tools"), "/usr/bin", "/bin"].join(path.delimiter);
  // A plugin of the same name that somebody else installed: another version, and a file of its own.
  const original = path.join(home, "original-plugin"); fs.cpSync(path.join(pkg, "vendor/plugins/communicate"), original, { recursive: true });
  const manifest = path.join(original, ".antigravity-plugin/plugin.json"), plugin = JSON.parse(fs.readFileSync(manifest));
  plugin.version = "0.2.3-fixture"; fs.writeFileSync(manifest, JSON.stringify(plugin));
  fs.writeFileSync(path.join(original, "skills/communicate/NOTE.md"), "somebody else's note\n");
  fs.symlinkSync("NOTE.md", path.join(original, "skills/communicate/LINKED.md"));
  return { home, original, ledger: path.join(process.env.COMMUNICATE_DATA, "install.json"), store: path.join(home, ".gemini/config/plugins") };
}
function nextArtifact() {
  const next = path.join(temp, "next-artifact"); fs.mkdirSync(next);
  for (const name of ["src", "vendor", "package.json", "LICENSE"]) fs.cpSync(path.join(pkg, name), path.join(next, name), { recursive: true });
  fs.symlinkSync(path.join(pkg, "node_modules"), path.join(next, "node_modules"));
  const metadata = JSON.parse(fs.readFileSync(path.join(next, "package.json"))); metadata.version = "99.0.0-fixture";
  fs.writeFileSync(path.join(next, "package.json"), JSON.stringify(metadata));
  for (const kind of [".claude-plugin", ".codex-plugin", ".antigravity-plugin"]) {
    const file = path.join(next, "vendor/plugins/communicate", kind, "plugin.json"), plugin = JSON.parse(fs.readFileSync(file));
    plugin.version = metadata.version; fs.writeFileSync(file, JSON.stringify(plugin));
  }
  const file = path.join(next, "vendor/release.json"), manifest = JSON.parse(fs.readFileSync(file)); manifest.version = metadata.version;
  for (const [prefix, rows] of [["vendor", manifest.files], ["", manifest.packageFiles]])
    for (const name of Object.keys(rows)) rows[name] = createHash("sha256").update(fs.readFileSync(path.join(next, prefix, name))).digest("hex");
  fs.writeFileSync(file, JSON.stringify(manifest)); return path.join(next, "src/com8.mjs");
}
// A release from before Antigravity CLI was supported: it ships no plugin for it.
const olderArtifact2 = () => path.join(temp, "older-artifact/src/com8.mjs");
function olderArtifact() {
  const older = path.join(temp, "older-artifact"); fs.mkdirSync(older);
  for (const name of ["src", "vendor", "package.json", "LICENSE"]) fs.cpSync(path.join(pkg, name), path.join(older, name), { recursive: true });
  fs.symlinkSync(path.join(pkg, "node_modules"), path.join(older, "node_modules"));
  const metadata = JSON.parse(fs.readFileSync(path.join(older, "package.json"))); metadata.version = "0.2.9-fixture";
  fs.writeFileSync(path.join(older, "package.json"), JSON.stringify(metadata));
  fs.rmSync(path.join(older, "vendor/plugins/communicate/mcp_config.json"));
  fs.rmSync(path.join(older, "vendor/plugins/communicate/.antigravity-plugin"), { recursive: true });
  for (const kind of [".claude-plugin", ".codex-plugin"]) {
    const file = path.join(older, "vendor/plugins/communicate", kind, "plugin.json"), plugin = JSON.parse(fs.readFileSync(file));
    plugin.version = metadata.version; fs.writeFileSync(file, JSON.stringify(plugin));
  }
  const file = path.join(older, "vendor/release.json"), manifest = JSON.parse(fs.readFileSync(file)); manifest.version = metadata.version;
  for (const [prefix, rows] of [["vendor", manifest.files], ["", manifest.packageFiles]])
    for (const name of Object.keys(rows)) {
      if (!fs.existsSync(path.join(older, prefix, name))) { delete rows[name]; continue; }
      rows[name] = createHash("sha256").update(fs.readFileSync(path.join(older, prefix, name))).digest("hex");
    }
  fs.writeFileSync(file, JSON.stringify(manifest)); return path.join(older, "src/com8.mjs");
}
const flags = ["setup", "--antigravity", "--no-service"];
try {
  const next = nextArtifact();
  for (const variant of ["enabled", "disabled", "none"]) {
    const f = fixture(variant);
    if (variant !== "none") client(["plugin", "install", f.original]);
    if (variant === "disabled") client(["plugin", "disable", NAME]);
    const before = state();
    assert.doesNotMatch(run(cli, flags).stdout, /COM8 cannot tell|no copy of it was kept/, variant + ": setup spoke of the earlier plugin's copy as a guess");
    const first = ledger(f).clients.antigravity;
    assert.deepEqual(Object.keys(ledger(f).clients), ["antigravity"], variant + ": another client was registered");
    assert.equal(first.original.installed, before.installed); assert.equal(first.original.enabled ?? false, before.enabled);
    assert.deepEqual(kept(), before.installed ? [first.original.kept] : [], variant + ": what is kept aside is not exactly the earlier plugin");
    if (before.installed) assert.deepEqual(tree(first.original.kept), before.files);
    let now = state();
    assert(now.installed && now.enabled, variant + ": the plugin is not installed and enabled");
    assert.equal(now.version, ledger(f).integration.pluginVersion, variant + ": the installed copy is not this installation's");
    // The copy the client keeps starts this installation, by absolute path and with its environment.
    const server = JSON.parse(fs.readFileSync(path.join(f.store, NAME, "mcp_config.json"))).mcpServers.communicate;
    assert(path.isAbsolute(server.command)); assert.equal(server.env.COMMUNICATE_DATA, process.env.COMMUNICATE_DATA);
    assert.equal(server.tools.com8_wait.background, "always");
    for (const again of [run(next, flags), run(next, flags)])
      assert.doesNotMatch(again.stdout, /COM8 cannot tell|no copy of it was kept/, variant + ": an update spoke of COM8's own copy as a guess");
    now = state(); assert.equal(now.version, ledger(f).integration.pluginVersion); assert.notEqual(now.version, first.version);
    run(next, ["rollback"]);
    now = state(); assert(now.installed && now.enabled); assert.equal(now.version, ledger(f).integration.pluginVersion);
    assert.equal(now.version, first.version, variant + ": rollback did not bring the earlier copy back");
    assert.deepEqual(ledger(f).clients.antigravity.original, first.original, variant + ": what was there first was forgotten");
    assert.deepEqual(kept(), before.installed ? [first.original.kept] : [], variant + ": an update or a rollback left a copy behind");
    assert.doesNotMatch(run(next, ["uninstall", "--antigravity"]).stdout, /COM8 cannot tell|no copy of it was kept|is gone/, variant + ": uninstall spoke of COM8's own copy as a part or a guess");
    assert.deepEqual(state(), before, variant + ": what was there before setup was not restored");
    assert(!ledger(f).clients.antigravity); assert.deepEqual(kept(), [], variant + ": a kept copy outlived the uninstall");
    assert(!fs.existsSync(keptDir()), variant + ": the empty folder of kept copies was left");
  }
  // Nobody asked for this client: a plain setup and a plain update leave it alone.
  const unasked = fixture("unasked"); run(cli, ["setup", "--no-service"]); run(next, ["update", "--no-service"]);
  assert.equal(state().installed, false, "a plain setup installed the plugin unasked"); assert(!ledger(unasked).clients?.antigravity);
  // A registration that is owned follows every setup and update, and a full uninstall removes it.
  const owned = fixture("owned"); run(cli, flags);
  const shown = run(cli, ["doctor", "--clients"]).stdout;
  assert.match(shown, /antigravity plugin\s+installed and enabled/, shown);
  assert.match(run(next, ["update", "--no-service", "--dry-run"]).stdout, /would run: agy plugin install .*\(left as it is if the plugin was changed after setup\)/,
    "a dry run left out the registered client, or what it does with a changed plugin");
  assert.match(run(next, [...flags, "--dry-run"]).stdout, /would run: agy plugin install .*\(refused if the plugin was changed after setup\)/);
  run(next, ["update", "--no-service"]);
  assert.equal(state().version, ledger(owned).integration.pluginVersion, "an update left the owned copy behind");
  assert.deepEqual(Object.keys(ledger(owned).clients), ["antigravity"], "an update registered a client nobody asked for");
  // Back to the checkout's older release, so the release changes while --no-clients holds the client still.
  const stale = state().version; run(cli, ["setup", "--allow-downgrade", "--no-clients", "--no-service"]);
  assert.equal(state().version, stale, "--no-clients touched a client");
  run(next, ["uninstall"]); assert.equal(state().installed, false, "a full uninstall left the plugin"); assert(!ledger(owned).clients.antigravity);
  // A rollback to a release that has no plugin for this client removes the registration and puts the original back.
  const rolled = fixture("older-release"); client(["plugin", "install", rolled.original]); client(["plugin", "disable", NAME]);
  const untouched = state(); run(olderArtifact(), ["setup", "--no-clients", "--no-service"]);
  assert.deepEqual(state(), untouched, "a release without the plugin touched the client");
  run(cli, flags); assert.equal(state().version, ledger(rolled).integration.pluginVersion);
  const rolledSaid = run(cli, ["rollback"]).stdout;
  assert.match(rolledSaid, /has no Antigravity CLI plugin/); assert.doesNotMatch(rolledSaid, /COM8 cannot tell|no copy of it was kept|is gone/);
  assert.deepEqual(state(), untouched, "a rollback to a release without the plugin did not put the original back");
  assert(!ledger(rolled).clients.antigravity);
  assert.deepEqual(kept(), [], "the earlier plugin's copy outlived a rollback that put it back"); assert(!fs.existsSync(keptDir()));
  // The same, with the copy disabled by the user: it is still this installation's, so the original is put back.
  const turnedOff = fixture("older-release-user-disabled"); client(["plugin", "install", turnedOff.original]); const firstState = state();
  run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags); client(["plugin", "disable", NAME]);
  assert.match(run(cli, ["rollback"]).stdout, /what was there before setup was put back/);
  assert.deepEqual(state(), firstState, "a copy the user disabled kept a rollback from putting the original back");
  assert(!ledger(turnedOff).clients.antigravity); assert.deepEqual(kept(), []);
  // Replaced by the user before such a rollback: theirs stays, and so does the copy of the original, where it is said.
  const swapped = fixture("older-release-user-replaced"); client(["plugin", "install", swapped.original]); const firstOfAll = state();
  run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
  const third = path.join(swapped.home, "third-plugin"); fs.cpSync(swapped.original, third, { recursive: true, verbatimSymlinks: true });
  fs.writeFileSync(path.join(third, "skills/communicate/NOTE.md"), "a third plugin\n"); client(["plugin", "install", third]); const usersOwn = state();
  const swappedSaid = run(cli, ["rollback"]).stdout;
  assert.match(swappedSaid, /is not this installation's and stays as it is/); assert.deepEqual(state(), usersOwn);
  assert(!ledger(swapped).clients.antigravity);
  assert.equal(kept().length, 1); assert.deepEqual(tree(kept()[0]), firstOfAll.files); assert(swappedSaid.includes(kept()[0]));
  // A full uninstall says that it is still there.
  assert.match(run(cli, ["uninstall"]).stdout, /1 earlier Antigravity plugin that COM8 set aside and no longer uses remains in/);
  // A file named like an object's own property is a file like any other: the copy is changed, and an update leaves it.
  const odd = fixture("file-named-proto"); run(cli, flags);
  fs.writeFileSync(path.join(odd.store, NAME, "__proto__"), "the user's own file\n"); const oddState = state();
  assert.match(run(next, ["update", "--no-service"]).stdout, /left the Antigravity CLI plugin as it is/); assert.deepEqual(state(), oddState);
  // What the user changed is kept.
  const edited = fixture("user-disabled"); run(cli, flags); client(["plugin", "disable", NAME]); const disabledByUser = state();
  assert.match(run(cli, ["uninstall", "--antigravity"], false).stderr, /changed after setup/); assert.deepEqual(state(), disabledByUser);
  assert.match(run(cli, flags, false).stderr, /changed after setup/); assert.deepEqual(state(), disabledByUser);
  // Named, the change stops the command. Not named, the client is left as it is and the command goes on.
  assert.match(run(next, ["update", "--no-service"]).stdout, /left the Antigravity CLI plugin as it is/); assert.deepEqual(state(), disabledByUser);
  assert.match(run(next, ["rollback"]).stdout, /left the Antigravity CLI plugin as it is/); assert.deepEqual(state(), disabledByUser);
  assert.match(run(cli, ["uninstall"]).stdout, /kept Antigravity registration: .*changed after setup/, "a full uninstall stopped at a copy the user disabled");
  assert.deepEqual(state(), disabledByUser); assert(ledger(edited).clients.antigravity);
  client(["plugin", "enable", NAME]); run(cli, ["uninstall", "--antigravity"]); assert.equal(state().installed, false);
  // Replaced by the user: theirs stays, and the plugin setup had set aside stays where it is kept.
  const replaced = fixture("user-replaced"); client(["plugin", "install", replaced.original]); const earlier = state(); run(cli, flags);
  const another = path.join(replaced.home, "another-plugin"); fs.cpSync(replaced.original, another, { recursive: true, verbatimSymlinks: true });
  fs.writeFileSync(path.join(another, "skills/communicate/NOTE.md"), "a third plugin\n"); client(["plugin", "install", another]); const theirs = state();
  const released = run(cli, ["uninstall", "--antigravity"]).stdout;
  assert.match(released, /released/); assert.deepEqual(state(), theirs); assert(!ledger(replaced).clients.antigravity);
  assert.equal(kept().length, 1, "the earlier plugin was thrown away with the ownership"); assert.deepEqual(tree(kept()[0]), earlier.files);
  assert(released.includes(kept()[0]), "the user is not told where the earlier plugin is kept");
  // Removed by the user: uninstall still puts back what was there before setup.
  const removed = fixture("user-removed"); client(["plugin", "install", removed.original]); client(["plugin", "disable", NAME]);
  const beforeSetup = state(); run(cli, flags); client(["plugin", "uninstall", NAME]);
  run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), beforeSetup, "what was there before setup was not put back"); assert.deepEqual(kept(), []);
  // Removed by the user, and the copy of the original deleted by hand: there is nothing to put back, and that is said.
  const bare = fixture("earlier-copy-deleted"); client(["plugin", "install", bare.original]); run(cli, flags); client(["plugin", "uninstall", NAME]);
  const lostCopy = ledger(bare).clients.antigravity.original.kept; fs.rmSync(lostCopy, { recursive: true });
  const bareSaid = run(cli, ["uninstall", "--antigravity"]).stdout;
  assert.match(bareSaid, /could not be put back: its copy at .* is gone/); assert(bareSaid.includes(lostCopy));
  assert.equal(state().installed, false); assert(!ledger(bare).clients.antigravity);
  // A plugin in the client's store with symbolic links inside it (put there by hand), one to a file and one to a
  // folder of the plugin: setup keeps a copy that holds that file and that folder in their place, so the copy needs
  // nothing outside it, and uninstall puts back a plugin that holds them as a regular file and a folder.
  const nested = fixture("nested-links-in-the-store"); client(["plugin", "install", nested.original]);
  const nestedTop = path.join(nested.store, NAME), nestedLink = path.join(nestedTop, "skills/communicate/LINKED.md");
  const nestedFolder = path.join(nestedTop, "skills/communicate/linked-references");
  fs.rmSync(nestedLink); fs.symlinkSync("NOTE.md", nestedLink); fs.symlinkSync("references", nestedFolder);
  const nestedFirst = state(); run(cli, flags);
  const nestedKept = ledger(nested).clients.antigravity.original.kept;
  assert.deepEqual(links(nestedKept), [], "the kept copy of a plugin holds symbolic links");
  assert.deepEqual(tree(nestedKept), nestedFirst.files);
  run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), nestedFirst, "a plugin with links inside it was not put back");
  assert(fs.lstatSync(nestedLink).isFile(), "a link to a file in the plugin did not come back as a regular file");
  assert(fs.lstatSync(nestedFolder).isDirectory(), "a link to a folder in the plugin did not come back as a folder");
  // A link that points nowhere, or that loops back to a folder that holds it: no copy could put such a plugin back as
  // it is, so setup refuses it, says why, and keeps and records nothing.
  if (!real) {
    const refused = fixture("links-that-cannot-be-followed"); client(["plugin", "install", refused.original]);
    const refusedLink = path.join(refused.store, NAME, "skills/communicate/LINKED.md"); fs.rmSync(refusedLink);
    fs.symlinkSync("NOWHERE.md", refusedLink);
    assert.match(run(cli, flags, false).stderr, /a symbolic link in the plugin points nowhere: .*LINKED\.md/);
    fs.rmSync(refusedLink); fs.symlinkSync("..", refusedLink);
    assert.match(run(cli, flags, false).stderr, /a symbolic link in the plugin loops back to /);
    assert.equal(fs.readlinkSync(refusedLink), "..", "a refused plugin was changed");
    assert(!fs.existsSync(keptDir()) && !fs.existsSync(refused.ledger), "a refused plugin was kept or recorded");
  }
  // A plugin in the client's store that holds what is neither a file nor a folder: a link to a device, or a FIFO. No
  // copy of it could be put back as it is, and reading it might never end (a link to /dev/zero, or a FIFO that nothing
  // writes to), so setup refuses it before it reads it. The device here is /dev/null, which reads as empty: without the
  // refusal, setup would go on with it.
  if (!real) {
    const special = fixture("neither-a-file-nor-a-folder"); client(["plugin", "install", special.original]);
    const specialConfig = path.join(special.store, NAME, "mcp_config.json"); fs.rmSync(specialConfig); fs.symlinkSync("/dev/null", specialConfig);
    assert.match(run(cli, flags, false).stderr, /the plugin holds .*mcp_config\.json, which is neither a file nor a folder/);
    fs.rmSync(specialConfig); fs.copyFileSync(path.join(special.original, "mcp_config.json"), specialConfig);
    const fifo = path.join(special.store, NAME, "skills/communicate/PIPE");
    assert.equal(spawnSync("mkfifo", [fifo], { env: process.env }).status, 0, "the fixture could not make a FIFO");
    // Bounded: a setup that read the FIFO would wait for a writer that never comes.
    const fifoSetup = spawnSync(process.execPath, [cli, ...flags], { encoding: "utf8", env: process.env, timeout: 30000 });
    assert.match(fifoSetup.stderr, /the plugin holds .*PIPE, which is neither a file nor a folder/,
      "setup did not refuse a FIFO: " + (fifoSetup.signal || fifoSetup.stderr));
    assert(!fs.existsSync(keptDir()) && !fs.existsSync(special.ledger), "a refused plugin was kept or recorded");
  }
  // The plugin changes while setup copies it: the copy is not the plugin setup took it to be, so setup refuses it, keeps
  // no part of it and records nothing. A helper changes a file of the plugin just before that file is copied, and runs
  // setup as com8 does.
  if (!real) {
    const moving = fixture("plugin-changed-while-copied"); client(["plugin", "install", moving.original]);
    const changeWhileCopied = path.join(moving.home, "change-while-copied.mjs");
    fs.writeFileSync(changeWhileCopied, [
      'import fs from "node:fs"; import { pathToFileURL } from "node:url";',
      "const copyFileSync = fs.copyFileSync;",
      "let changed = false;",
      "fs.copyFileSync = (from, to, mode) => {",
      '  if (!changed && to.includes("/client-backups/") && from.endsWith("NOTE.md")) {',
      '    changed = true; fs.appendFileSync(from, "changed while it was copied\\n");',
      "  }",
      "  return copyFileSync(from, to, mode);",
      "};",
      "try { await (await import(pathToFileURL(process.argv[2]).href)).runSetup(process.argv.slice(3)); }",
      'catch (error) { console.error("com8: " + error.message); process.exitCode = 1; }',
      'if (!changed) { console.error("the helper changed nothing"); process.exitCode = 3; }',
    ].join("\n"));
    const movingSaid = run(changeWhileCopied, [path.join(pkg, "src/setup.mjs"), ...flags.slice(1)], false).stderr;
    assert.match(movingSaid, /the plugin Antigravity holds changed while COM8 copied it/);
    assert.deepEqual(kept(), [], "a copy that is not the plugin it is named by was kept, or a part of it was left");
    assert(!ledger(moving).clients?.antigravity, "a plugin whose copy was refused was recorded");
  }
  // A folder that is read-only in the plugin is read-only in its kept copy, and in the plugin put back from that copy.
  if (!real) {
    const roFolder = fixture("read-only-folder-in-the-plugin"); client(["plugin", "install", roFolder.original]);
    const roRefs = path.join(roFolder.store, NAME, "skills/communicate/references"), modeOf = (dir) => fs.statSync(dir).mode & 0o777;
    fs.chmodSync(roRefs, 0o555); fs.writeFileSync(path.join(roFolder.home, "writable-store"), "fixture"); const roFolderFirst = state();
    try {
      run(cli, flags);
      const roKept = path.join(ledger(roFolder).clients.antigravity.original.kept, "skills/communicate/references");
      assert.equal(modeOf(roKept), 0o555, "a read-only folder of the plugin is not read-only in its kept copy");
      run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), roFolderFirst);
      assert.equal(modeOf(roRefs), 0o555, "a read-only folder of the plugin is not read-only in the plugin put back");
    } finally {
      // Unlock what this case made read-only, so that a failure is reported as this case's own and not the clean-up's.
      if (fs.existsSync(roRefs)) fs.chmodSync(roRefs, 0o755);
      for (const dir of kept()) {
        const refs = path.join(dir, "skills/communicate/references"); if (fs.existsSync(refs)) fs.chmodSync(refs, 0o755);
      }
    }
  }
  // A plugin in the client's store that holds a symbolic link (put there by hand: the client itself copies links as
  // files) is kept by what the link points to: the target may change or go before the plugin is put back.
  const handMade = fixture("link-in-the-store"); client(["plugin", "install", handMade.original]);
  const outside = path.join(handMade.home, "outside-note.md"); fs.writeFileSync(outside, "a note outside the plugin\n");
  const inStore = path.join(handMade.store, NAME, "skills/communicate/LINKED.md"); fs.rmSync(inStore); fs.symlinkSync(outside, inStore);
  const withLink = state(); run(cli, flags); fs.rmSync(outside);
  run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), withLink, "a plugin with a link in it was not put back as it was");
  // A command cut off while it copied the plugin Antigravity held leaves what it had copied under the name a copy has
  // while it is made. Nothing needs it, so the next command that keeps a copy removes it, and the folder of kept copies
  // goes with the last of them.
  const cutCopy = fixture("setup-cut-off-while-it-copied"); client(["plugin", "install", cutCopy.original]); const cutCopyFirst = state();
  const unfinished = path.join(keptDir(), UNFINISHED + "cutoff"); fs.mkdirSync(path.join(unfinished, "skills"), { recursive: true });
  fs.writeFileSync(path.join(unfinished, "skills/part.md"), "a part of a copy\n");
  run(cli, flags); assert(!fs.existsSync(unfinished), "setup left what a copy cut off had left");
  run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), cutCopyFirst);
  assert(!fs.existsSync(keptDir()), "the folder of kept copies was left");
  // With no command after it that keeps or drops a copy, a full uninstall lists it with the copies COM8 set aside.
  const cutLeft = fixture("copy-cut-off-then-full-uninstall"); run(cli, ["setup", "--no-clients", "--no-service"]);
  fs.mkdirSync(path.join(keptDir(), UNFINISHED + "cutoff"), { recursive: true });
  assert.match(run(cli, ["uninstall"]).stdout, /1 earlier Antigravity plugin that COM8 set aside and no longer uses remains in .*client-backups/,
    "a full uninstall did not list what a copy cut off had left");
  assert(fs.existsSync(path.join(keptDir(), UNFINISHED + "cutoff")) && !ledger(cutLeft).clients?.antigravity);
  if (!real) {
    const dry = fixture("dry-run"); assert.doesNotMatch(run(cli, [...flags, "--dry-run"]).stdout, /if the plugin was changed/);
    assert.equal(calls(dry), 0, "a dry run called the client"); assert(!fs.existsSync(process.env.COMMUNICATE_DATA), "a dry run wrote");
    const failing = fixture("activation-failure"); client(["plugin", "install", failing.original]); client(["plugin", "disable", NAME]);
    const before = state(); fs.writeFileSync(path.join(failing.home, "fail-activation"), "fixture");
    assert.match(run(cli, flags, false).stderr, /Activation failed/); assert.deepEqual(state(), before, "a failed activation lost the disabled original");
    assert(!ledger(failing).clients?.antigravity); assert.deepEqual(kept(), [], "a copy was left behind after the original was put back");
    // The activation fails and so does putting the original back: its copy is kept, and the user is told where.
    const twice = fixture("restore-fails-too"); client(["plugin", "install", twice.original]); const lost = state();
    fs.writeFileSync(path.join(twice.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(twice.home, "fail-restore"), "fixture");
    const failed = run(cli, flags, false).stderr;
    assert.equal(kept().length, 1, "the only copy of the earlier plugin was dropped"); assert.deepEqual(tree(kept()[0]), lost.files);
    assert(failed.includes("What was there before setup is kept at " + kept()[0]), "the user is not told where the earlier plugin is kept");
    // The ledger says that the client's state is uncertain, and keeps what was there before setup ...
    const unsure = ledger(twice).clients?.antigravity;
    assert(unsure?.uncertain, "a failed restore left no record of what was there before setup"); assert.equal(unsure.original.kept, kept()[0]);
    // ... so that the next setup takes what the client holds as COM8's, and an uninstall then puts the original back.
    fs.rmSync(path.join(twice.home, "fail-activation")); fs.rmSync(path.join(twice.home, "fail-restore"));
    run(cli, flags); assert(!ledger(twice).clients.antigravity.uncertain); assert.deepEqual(ledger(twice).clients.antigravity.original, unsure.original);
    run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), lost, "a failed restore lost what was there before setup"); assert.deepEqual(kept(), []);
    // An update whose plugin step fails and cannot be undone: the client was not named, so the update goes on, the
    // ledger and doctor say what happened, and the next update finishes the job.
    const shaky = fixture("update-restore-fails"); client(["plugin", "install", shaky.original]); const shakyFirst = state(); run(cli, flags);
    fs.writeFileSync(path.join(shaky.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(shaky.home, "fail-restore"), "fixture");
    assert.match(run(next, ["update", "--no-service"]).stdout,
      /could not give Antigravity CLI this installation's plugin .*putting back what it held failed too: .*What was there before setup is kept at .*com8 doctor shows it/);
    assert(ledger(shaky).clients.antigravity.uncertain, "a failed restore in an update was not recorded");
    assert.deepEqual(kept(), [ledger(shaky).clients.antigravity.original.kept], "a copy other than the original's was left behind");
    assert.match(run(next, ["doctor"]).stdout, /antigravity plugin\s+.*a step did not finish/);
    assert.match(run(next, ["update", "--no-service", "--dry-run"]).stdout, /would run: agy plugin install .*\(left as it is if Antigravity holds a plugin other than COM8's\)/);
    fs.rmSync(path.join(shaky.home, "fail-activation")); fs.rmSync(path.join(shaky.home, "fail-restore"));
    run(next, ["update", "--no-service"]); assert(!ledger(shaky).clients.antigravity.uncertain);
    assert.equal(state().version, ledger(shaky).integration.pluginVersion);
    run(next, ["uninstall"]); assert.deepEqual(state(), shakyFirst); assert.deepEqual(kept(), []);
    // In that state a plugin the user installs is theirs: an update leaves it, and an uninstall releases it.
    const meanwhile = fixture("uncertain-then-users-plugin"); client(["plugin", "install", meanwhile.original]); run(cli, flags);
    fs.writeFileSync(path.join(meanwhile.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(meanwhile.home, "fail-restore"), "fixture");
    run(next, ["update", "--no-service"]); assert(ledger(meanwhile).clients.antigravity.uncertain);
    fs.rmSync(path.join(meanwhile.home, "fail-activation")); fs.rmSync(path.join(meanwhile.home, "fail-restore"));
    const fourth = path.join(meanwhile.home, "fourth-plugin"); fs.cpSync(meanwhile.original, fourth, { recursive: true, verbatimSymlinks: true });
    fs.writeFileSync(path.join(fourth, "skills/communicate/NOTE.md"), "installed by the user meanwhile\n"); client(["plugin", "install", fourth]);
    const theirsNow = state();
    assert.match(run(next, ["update", "--no-service"]).stdout, /left the Antigravity CLI plugin as it is: .*changed after a step did not finish/);
    assert.deepEqual(state(), theirsNow, "an update replaced a plugin the user installed after a failed restore");
    assert.match(run(cli, ["uninstall", "--antigravity"]).stdout, /released installer ownership/); assert.deepEqual(state(), theirsNow);
    assert(!ledger(meanwhile).clients.antigravity);
    // In that state, a copy of COM8's plugin that the user edited and installed carries COM8's version and names this
    // data folder, so setup run again takes it for COM8's and replaces it. That is a guess: although it has the same
    // files as COM8's plugin, one of them is the user's, so its copy is kept, setup says where, and a full uninstall
    // lists it.
    const editedCopy = fixture("users-edited-copy-after-a-failed-step"); client(["plugin", "install", editedCopy.original]);
    fs.writeFileSync(path.join(editedCopy.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(editedCopy.home, "fail-restore"), "fixture");
    run(cli, flags, false); assert(ledger(editedCopy).clients.antigravity.uncertain);
    fs.rmSync(path.join(editedCopy.home, "fail-activation")); fs.rmSync(path.join(editedCopy.home, "fail-restore"));
    const mine = path.join(editedCopy.home, "my-edited-copy"); fs.cpSync(path.join(editedCopy.store, NAME), mine, { recursive: true });
    fs.appendFileSync(path.join(mine, "skills/communicate/SKILL.md"), "\nMy own note.\n"); client(["plugin", "install", mine]); const myCopy = state();
    const editedSaid = run(cli, flags).stdout;
    assert.equal(state().version, ledger(editedCopy).integration.pluginVersion, "setup did not take the edited copy for COM8's");
    assert.notDeepEqual(state().files, myCopy.files);
    const myKept = kept().find((dir) => isDeepStrictEqual(tree(dir), myCopy.files));
    assert(myKept, "the user's edited copy of COM8's plugin was lost"); assert(editedSaid.includes(myKept), "setup did not say where it is kept");
    assert.match(run(cli, ["uninstall"]).stdout, /1 earlier Antigravity plugin that COM8 set aside and no longer uses remains/);
    // The same edited copy, removed by uninstall: the earlier plugin is put back, and the edited copy is kept.
    const editedOff = fixture("users-edited-copy-then-uninstall"); client(["plugin", "install", editedOff.original]); const offFirst = state();
    fs.writeFileSync(path.join(editedOff.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(editedOff.home, "fail-restore"), "fixture");
    run(cli, flags, false); fs.rmSync(path.join(editedOff.home, "fail-activation")); fs.rmSync(path.join(editedOff.home, "fail-restore"));
    const offCopy = path.join(editedOff.home, "my-edited-copy"); fs.cpSync(path.join(editedOff.store, NAME), offCopy, { recursive: true });
    fs.writeFileSync(path.join(offCopy, "skills/communicate/MINE.md"), "my own addition\n"); client(["plugin", "install", offCopy]); const offEdited = state();
    // Putting the earlier plugin back fails once: the edited copy is put back, so this command's copy of it goes.
    fs.writeFileSync(path.join(editedOff.home, "fail-restore-once"), "fixture");
    assert.match(run(cli, ["uninstall", "--antigravity"], false).stderr, /restoration failed: .*the plugin it held was put back/);
    assert.deepEqual(state(), offEdited);
    assert(!kept().some((dir) => isDeepStrictEqual(tree(dir), offEdited.files)), "the copy of a plugin that was put back was kept");
    // Both put-backs fail: the edited copy may be gone from the client, so its copy is kept and the message says where.
    fs.writeFileSync(path.join(editedOff.home, "fail-restore"), "fixture");
    const offFailed = run(cli, ["uninstall", "--antigravity"], false).stderr; fs.rmSync(path.join(editedOff.home, "fail-restore"));
    const offAside = kept().find((dir) => isDeepStrictEqual(tree(dir), offEdited.files));
    // The client's own error names the copy too, so the sentence is checked whole.
    assert(offAside && offFailed.includes("so a copy of it is kept at " + offAside), "a failed uninstall did not keep, or did not name, the copy of a plugin taken for COM8's");
    const offSaid = run(cli, ["uninstall", "--antigravity"]).stdout; assert.deepEqual(state(), offFirst);
    const offKept = kept().find((dir) => isDeepStrictEqual(tree(dir), offEdited.files));
    assert(offKept, "uninstall lost the user's edited copy of COM8's plugin"); assert(offSaid.includes(offKept), "uninstall did not say where it is kept");
    // And by a rollback to a release that does not know this client, after a failed setup of the current one.
    const editedLeave = fixture("users-edited-copy-then-rollback-to-an-older-release"); client(["plugin", "install", editedLeave.original]);
    const leaveFirst = state(); run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    fs.writeFileSync(path.join(editedLeave.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(editedLeave.home, "fail-restore"), "fixture");
    run(cli, flags, false); assert(ledger(editedLeave).clients.antigravity.uncertain);
    fs.rmSync(path.join(editedLeave.home, "fail-activation")); fs.rmSync(path.join(editedLeave.home, "fail-restore"));
    const leaveCopy = path.join(editedLeave.home, "my-edited-copy"); fs.cpSync(path.join(editedLeave.store, NAME), leaveCopy, { recursive: true });
    fs.writeFileSync(path.join(leaveCopy, "skills/communicate/MINE.md"), "my own addition\n"); client(["plugin", "install", leaveCopy]); const leaveEdited = state();
    const leaveSaid = run(cli, ["rollback"]).stdout;
    assert.match(leaveSaid, /what was there before setup was put back/); assert.deepEqual(state(), leaveFirst);
    const leaveKept = kept().find((dir) => isDeepStrictEqual(tree(dir), leaveEdited.files));
    assert(leaveKept, "a rollback lost the user's edited copy of COM8's plugin"); assert(leaveSaid.includes(leaveKept), "the rollback did not say where it is kept");
    // The same, with both put-backs failing: the edited copy may be gone from the client, so its copy is kept and the
    // message says where.
    const editedStuck = fixture("users-edited-copy-then-rollback-both-put-backs-fail"); client(["plugin", "install", editedStuck.original]);
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    fs.writeFileSync(path.join(editedStuck.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(editedStuck.home, "fail-restore"), "fixture");
    run(cli, flags, false); fs.rmSync(path.join(editedStuck.home, "fail-activation"));
    const stuckCopy = path.join(editedStuck.home, "my-edited-copy"); fs.cpSync(path.join(editedStuck.store, NAME), stuckCopy, { recursive: true });
    fs.writeFileSync(path.join(stuckCopy, "skills/communicate/MINE.md"), "my own addition\n"); client(["plugin", "install", stuckCopy]); const stuckEdited = state();
    const stuckSaid = run(cli, ["rollback"]).stdout; fs.rmSync(path.join(editedStuck.home, "fail-restore"));
    const stuckAside = kept().find((dir) => isDeepStrictEqual(tree(dir), stuckEdited.files));
    assert.match(stuckSaid, /Nor could the plugin Antigravity held be put back/);
    assert(stuckAside && stuckSaid.includes("so a copy of it is kept at " + stuckAside), "a rollback whose put-backs failed did not keep, or did not name, the copy of a plugin taken for COM8's");
    // After a failed setup the user installs COM8's copy without its server, to keep the skills alone. Every file of it
    // is a file of COM8's plugin, so setup replaces it, keeps no copy of it, and says so.
    const fewer = fixture("users-copy-with-files-removed"); client(["plugin", "install", fewer.original]);
    fs.writeFileSync(path.join(fewer.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(fewer.home, "fail-restore"), "fixture");
    run(cli, flags, false); fs.rmSync(path.join(fewer.home, "fail-activation")); fs.rmSync(path.join(fewer.home, "fail-restore"));
    const skillsOnly = path.join(fewer.home, "skills-only"); fs.cpSync(path.join(fewer.store, NAME), skillsOnly, { recursive: true });
    fs.rmSync(path.join(skillsOnly, "mcp_config.json")); client(["plugin", "install", skillsOnly]);
    fs.writeFileSync(path.join(fewer.home, "fail-restore"), "fixture");
    assert.match(run(cli, ["uninstall", "--antigravity"], false).stderr, /could not be put back either: .*had only files of COM8's own plugin, so no copy of it was kept/s);
    fs.rmSync(path.join(fewer.home, "fail-restore"));
    assert.match(run(cli, flags).stdout, /had only files of COM8's own plugin, so no copy of it was kept/);
    assert.deepEqual(kept(), [ledger(fewer).clients.antigravity.original.kept]);
    // After a failed first setup the user puts the earlier plugin back by hand, from where the message said it is
    // kept. It is theirs again: a plain update leaves it, and uninstall finds it already back.
    const handBack = fixture("earlier-plugin-put-back-by-hand"); client(["plugin", "install", handBack.original]); const handFirst = state();
    fs.writeFileSync(path.join(handBack.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(handBack.home, "fail-restore"), "fixture");
    run(cli, flags, false); const handKept = ledger(handBack).clients.antigravity.original.kept;
    fs.rmSync(path.join(handBack.home, "fail-activation")); fs.rmSync(path.join(handBack.home, "fail-restore"));
    client(["plugin", "install", handKept]); client(["plugin", "disable", NAME]); const handDisabled = state();
    assert.match(run(next, ["update", "--no-service"]).stdout, /the plugin that was there before setup is back in Antigravity and stays/);
    assert.deepEqual(state(), handDisabled, "an update replaced the user's own plugin, put back by hand");
    assert.match(run(cli, ["uninstall", "--antigravity"]).stdout, /already back in Antigravity CLI; ended the registration/);
    assert.deepEqual(state(), handFirst, "uninstall did not set the plugin's enablement as it was before setup");
    assert(!ledger(handBack).clients.antigravity); assert.deepEqual(kept(), []);
    // The same state, but the user then names the client: setup replaces the earlier plugin, which stays recorded
    // and kept, and uninstall puts it back.
    const handNamed = fixture("earlier-plugin-back-then-named-setup"); client(["plugin", "install", handNamed.original]); const namedFirst = state();
    fs.writeFileSync(path.join(handNamed.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(handNamed.home, "fail-restore"), "fixture");
    run(cli, flags, false); const namedKept = ledger(handNamed).clients.antigravity.original.kept;
    fs.rmSync(path.join(handNamed.home, "fail-activation")); fs.rmSync(path.join(handNamed.home, "fail-restore"));
    client(["plugin", "install", namedKept]);
    assert.match(run(cli, [...flags, "--dry-run"]).stdout, /refused if Antigravity holds a plugin other than COM8's or the one from before setup/);
    run(cli, flags); assert.equal(state().version, ledger(handNamed).integration.pluginVersion);
    assert.equal(ledger(handNamed).clients.antigravity.original.version, "0.2.3-fixture"); assert(!ledger(handNamed).clients.antigravity.uncertain);
    run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), namedFirst); assert.deepEqual(kept(), []);
    // A first setup cut off while the client was still copying: the copy it left is COM8's by its version. Doctor says
    // a step did not finish, the setup run again replaces it, and uninstall puts the earlier plugin back.
    const midway = fixture("setup-cut-off-mid-copy"); client(["plugin", "install", midway.original]); const midwayFirst = state();
    fs.writeFileSync(path.join(midway.home, "interrupt-mid-install"), "fixture");
    const cutMid = spawnSync(process.execPath, [cli, ...flags], { env: process.env, encoding: "utf8", timeout: 120000 });
    assert.equal(cutMid.signal, "SIGINT", "the fixture did not cut the setup off: " + cutMid.stdout + cutMid.stderr);
    fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.lock"), { recursive: true });
    const midDoctor = spawnSync(process.execPath, [cli, "doctor"], { encoding: "utf8", env: process.env, timeout: 120000 });
    assert.match(midDoctor.stdout, /antigravity plugin\s+.*a step did not finish/, midDoctor.stdout + midDoctor.stderr);
    run(cli, flags); assert.equal(state().version, ledger(midway).integration.pluginVersion);
    run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), midwayFirst, "a copy the client did not finish was released as the user's");
    assert.deepEqual(kept(), []);
    // An update whose step fails, and whose putting back of COM8's copy stops part way: what the client is left with is
    // COM8's by the version it was putting back, so the setup run next replaces it, and uninstall puts the earlier
    // plugin back.
    const halfBack = fixture("put-back-stopped-part-way"); client(["plugin", "install", halfBack.original]); const halfFirst = state();
    run(cli, flags); const halfVersion = state().version;
    fs.writeFileSync(path.join(halfBack.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(halfBack.home, "partial-restore"), "fixture");
    run(next, ["update", "--no-service"]);
    fs.rmSync(path.join(halfBack.home, "fail-activation")); fs.rmSync(path.join(halfBack.home, "partial-restore"));
    assert(ledger(halfBack).clients.antigravity.uncertain, "a put-back that stopped part way was not recorded");
    assert.deepEqual(Object.keys(state().files), [".antigravity-plugin/plugin.json"], "the fixture did not leave a part of COM8's copy");
    assert.equal(state().version, halfVersion);
    const halfUpdated = run(next, ["update", "--no-service"]).stdout;
    assert.equal(state().version, ledger(halfBack).integration.pluginVersion); assert(!ledger(halfBack).clients.antigravity.uncertain);
    assert.match(halfUpdated, /had only files of COM8's own plugin, so no copy of it was kept/);
    run(next, ["uninstall", "--antigravity"]); assert.deepEqual(state(), halfFirst); assert.deepEqual(kept(), []);
    // A first setup cut off while the client was copying, then uninstall: what the client holds is a part of COM8's
    // plugin, so no copy of it is kept, and the earlier plugin is put back.
    const midOff = fixture("setup-cut-off-mid-copy-then-uninstall"); client(["plugin", "install", midOff.original]); const midOffFirst = state();
    fs.writeFileSync(path.join(midOff.home, "interrupt-mid-install"), "fixture");
    const midOffCut = spawnSync(process.execPath, [cli, ...flags], { env: process.env, encoding: "utf8", timeout: 120000 });
    assert.equal(midOffCut.signal, "SIGINT", "the fixture did not cut the setup off: " + midOffCut.stdout + midOffCut.stderr);
    fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.lock"), { recursive: true });
    assert.match(run(cli, ["uninstall", "--antigravity"]).stdout, /put back the one that was there before setup\. The plugin Antigravity held had only files of COM8's own plugin/);
    assert.deepEqual(state(), midOffFirst); assert.deepEqual(kept(), []);
    // An uninstall whose putting back of the earlier plugin, and then of COM8's copy, both stop part way: the ledger
    // records the version of COM8's copy, so the setup run next takes what is left for COM8's.
    const halfOff = fixture("uninstall-put-back-stopped-part-way"); client(["plugin", "install", halfOff.original]); const halfOffFirst = state();
    run(cli, flags); fs.writeFileSync(path.join(halfOff.home, "partial-restore"), "fixture");
    assert.match(run(cli, ["uninstall", "--antigravity"], false).stderr, /could not be put back either/);
    fs.rmSync(path.join(halfOff.home, "partial-restore")); assert(ledger(halfOff).clients.antigravity.uncertain);
    run(cli, flags); assert(!ledger(halfOff).clients.antigravity.uncertain);
    run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), halfOffFirst); assert.deepEqual(kept(), []);
    // A first setup fails, and putting the earlier plugin back stops part way: the client holds a part of that plugin. A
    // plain setup leaves it and says so, a setup that names the client replaces it, and uninstall puts it back whole.
    const partOriginal = fixture("earlier-plugin-put-back-part-way"); client(["plugin", "install", partOriginal.original]); const partFirst = state();
    fs.writeFileSync(path.join(partOriginal.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(partOriginal.home, "partial-restore"), "fixture");
    run(cli, flags, false); fs.rmSync(path.join(partOriginal.home, "fail-activation")); fs.rmSync(path.join(partOriginal.home, "partial-restore"));
    assert.deepEqual(Object.keys(state().files), [".antigravity-plugin/plugin.json"]); assert.equal(state().version, "0.2.3-fixture");
    assert.match(run(cli, ["setup", "--no-service"]).stdout, /a part of the plugin that was there before setup is in Antigravity/);
    assert.match(run(cli, flags).stdout, /only files of the plugin from before setup, which stays kept whole, so no copy of it was kept/);
    assert.equal(state().version, ledger(partOriginal).clients.antigravity.version);
    assert.deepEqual(kept(), [ledger(partOriginal).clients.antigravity.original.kept], "the copy of a part of the earlier plugin was kept");
    run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), partFirst); assert.deepEqual(kept(), []);
    // The same state, ended by uninstall.
    const partOff = fixture("earlier-plugin-put-back-part-way-then-uninstall"); client(["plugin", "install", partOff.original]); const partOffFirst = state();
    fs.writeFileSync(path.join(partOff.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(partOff.home, "partial-restore"), "fixture");
    run(cli, flags, false); fs.rmSync(path.join(partOff.home, "fail-activation")); fs.rmSync(path.join(partOff.home, "partial-restore"));
    fs.writeFileSync(path.join(partOff.home, "fail-restore"), "fixture");
    assert.match(run(cli, ["uninstall", "--antigravity"], false).stderr, /could not be put back either: .*had only files of the plugin from before setup, which stays kept whole/s);
    fs.rmSync(path.join(partOff.home, "fail-restore"));
    assert.match(run(cli, ["uninstall", "--antigravity"]).stdout, /only partly back in Antigravity CLI; it was put back whole/);
    assert.deepEqual(state(), partOffFirst); assert(!ledger(partOff).clients.antigravity); assert.deepEqual(kept(), []);
    // And by a rollback to a release that does not know this client.
    const partLeave = fixture("older-release-earlier-plugin-part-way"); client(["plugin", "install", partLeave.original]); const partLeaveFirst = state();
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, ["setup", "--no-clients", "--no-service"]);
    fs.writeFileSync(path.join(partLeave.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(partLeave.home, "partial-restore"), "fixture");
    run(cli, flags, false); fs.rmSync(path.join(partLeave.home, "fail-activation")); fs.rmSync(path.join(partLeave.home, "partial-restore"));
    assert.match(run(cli, ["rollback"]).stdout, /only partly back, and it was put back whole/);
    assert.deepEqual(state(), partLeaveFirst); assert(!ledger(partLeave).clients.antigravity); assert.deepEqual(kept(), []);
    // The earlier plugin's kept copy is deleted while the client holds a part of it: nothing can put it back whole, so
    // uninstall leaves the part, ends the registration, and says that the copy is gone.
    const partGone = fixture("earlier-plugin-part-way-and-its-copy-gone"); client(["plugin", "install", partGone.original]);
    fs.writeFileSync(path.join(partGone.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(partGone.home, "partial-restore"), "fixture");
    run(cli, flags, false); fs.rmSync(path.join(partGone.home, "fail-activation")); fs.rmSync(path.join(partGone.home, "partial-restore"));
    const goneCopy = ledger(partGone).clients.antigravity.original.kept; fs.rmSync(goneCopy, { recursive: true }); const partHeld = state();
    const goneSaid = run(cli, ["uninstall", "--antigravity"]).stdout;
    assert(goneSaid.includes(goneCopy + ", is gone"), "uninstall named a kept copy that is gone as kept: " + goneSaid);
    assert.deepEqual(state(), partHeld); assert(!ledger(partGone).clients.antigravity);
    // After a setup that went through, the user installs their earlier plugin again with some of its files removed. That
    // is a change of theirs, not a put-back that did not finish: uninstall releases it and leaves it, ...
    const trimmed = fixture("users-earlier-plugin-trimmed-after-setup"); client(["plugin", "install", trimmed.original]); run(cli, flags);
    const lessFiles = path.join(trimmed.home, "earlier-trimmed"); fs.cpSync(ledger(trimmed).clients.antigravity.original.kept, lessFiles, { recursive: true });
    fs.rmSync(path.join(lessFiles, "skills/communicate/NOTE.md")); fs.rmSync(path.join(lessFiles, "skills/communicate/LINKED.md"));
    client(["plugin", "install", lessFiles]); const trimmedState = state();
    assert.match(run(cli, ["uninstall", "--antigravity"]).stdout, /released installer ownership/); assert.deepEqual(state(), trimmedState);
    // ... and so does a rollback to a release that does not know this client.
    const trimmedLeave = fixture("users-earlier-plugin-trimmed-then-rollback"); client(["plugin", "install", trimmedLeave.original]);
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    const lessLeave = path.join(trimmedLeave.home, "earlier-trimmed"); fs.cpSync(ledger(trimmedLeave).clients.antigravity.original.kept, lessLeave, { recursive: true });
    fs.rmSync(path.join(lessLeave, "skills/communicate/NOTE.md")); fs.rmSync(path.join(lessLeave, "skills/communicate/LINKED.md"));
    client(["plugin", "install", lessLeave]); const trimmedLeaveState = state();
    assert.match(run(cli, ["rollback"]).stdout, /is not this installation's and stays as it is/); assert.deepEqual(state(), trimmedLeaveState);
    // After a failed update, which was putting COM8's copy back, the user installs their earlier plugin with files
    // removed: no put-back of it was under way, so it is theirs, and uninstall releases it.
    const afterUpdate = fixture("users-earlier-plugin-trimmed-after-a-failed-update"); client(["plugin", "install", afterUpdate.original]); run(cli, flags);
    fs.writeFileSync(path.join(afterUpdate.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(afterUpdate.home, "fail-restore"), "fixture");
    run(next, ["update", "--no-service"]); fs.rmSync(path.join(afterUpdate.home, "fail-activation")); fs.rmSync(path.join(afterUpdate.home, "fail-restore"));
    assert(ledger(afterUpdate).clients.antigravity.uncertain);
    const lessAfter = path.join(afterUpdate.home, "earlier-trimmed"); fs.cpSync(ledger(afterUpdate).clients.antigravity.original.kept, lessAfter, { recursive: true });
    fs.rmSync(path.join(lessAfter, "skills/communicate/NOTE.md")); fs.rmSync(path.join(lessAfter, "skills/communicate/LINKED.md"));
    client(["plugin", "install", lessAfter]); const lessAfterState = state();
    assert.match(run(next, ["update", "--no-service"]).stdout, /left the Antigravity CLI plugin as it is: Antigravity plugin was changed after a step did not finish/);
    assert.match(run(next, ["uninstall", "--antigravity"]).stdout, /released installer ownership/); assert.deepEqual(state(), lessAfterState);
    // An uninstall cut off while it copies the earlier plugin back: the record written before it changed the client says
    // so, doctor says a step did not finish, and the next uninstall puts the earlier plugin back whole.
    const offCut = fixture("uninstall-cut-off-while-putting-back"); client(["plugin", "install", offCut.original]); const offCutFirst = state();
    run(cli, flags); fs.writeFileSync(path.join(offCut.home, "interrupt-mid-restore"), "fixture");
    const offCutRun = spawnSync(process.execPath, [cli, "uninstall", "--antigravity"], { env: process.env, encoding: "utf8", timeout: 120000 });
    assert.equal(offCutRun.signal, "SIGINT", "the fixture did not cut the uninstall off: " + offCutRun.stdout + offCutRun.stderr);
    fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.lock"), { recursive: true, force: true });
    assert.deepEqual(Object.keys(state().files), [".antigravity-plugin/plugin.json"]);
    assert.match(run(cli, ["doctor"]).stdout, /antigravity plugin\s+.*a step did not finish/);
    const offCutLeft = kept().filter((dir) => dir !== ledger(offCut).clients.antigravity.original.kept);
    assert.match(run(cli, ["uninstall", "--antigravity"]).stdout, /only partly back in Antigravity CLI; it was put back whole/);
    assert.deepEqual(state(), offCutFirst); assert(!ledger(offCut).clients.antigravity);
    assert.deepEqual(kept(), offCutLeft, "uninstall kept a copy of a part of the earlier plugin, or the earlier plugin's copy");
    // A rollback to a release that does not know this client, cut off in the same way: the rollback run again puts the
    // earlier plugin back whole.
    const leaveCut = fixture("rollback-cut-off-while-putting-back"); client(["plugin", "install", leaveCut.original]); const leaveCutFirst = state();
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    fs.writeFileSync(path.join(leaveCut.home, "interrupt-mid-restore"), "fixture");
    const leaveCutRun = spawnSync(process.execPath, [cli, "rollback"], { env: process.env, encoding: "utf8", timeout: 120000 });
    assert.equal(leaveCutRun.signal, "SIGINT", "the fixture did not cut the rollback off: " + leaveCutRun.stdout + leaveCutRun.stderr);
    fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.lock"), { recursive: true, force: true });
    assert(ledger(leaveCut).clients.antigravity.uncertain?.restoring, "a rollback did not record that it was putting the earlier plugin back");
    // Its client step runs before the older release is made current, so `com8` is still the release that can finish it.
    assert.equal(fs.realpathSync(path.join(process.env.COMMUNICATE_DATA, "current")), fs.realpathSync(ledger(leaveCut).current),
      "a rollback cut off in its client step left the older release current");
    assert.match(run(cli, ["rollback"]).stdout, /only partly back, and it was put back whole/);
    assert.deepEqual(state(), leaveCutFirst); assert(!ledger(leaveCut).clients.antigravity);
    // In that state both of the rollback's put-backs fail: the message says that the part held is a part of the earlier
    // plugin, which stays kept whole.
    const leaveStuck = fixture("rollback-over-a-part-of-the-earlier-plugin-put-backs-fail"); client(["plugin", "install", leaveStuck.original]);
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    fs.writeFileSync(path.join(leaveStuck.home, "interrupt-mid-restore"), "fixture");
    assert.equal(spawnSync(process.execPath, [cli, "rollback"], { env: process.env, encoding: "utf8", timeout: 120000 }).signal, "SIGINT");
    fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.lock"), { recursive: true, force: true });
    fs.writeFileSync(path.join(leaveStuck.home, "fail-restore"), "fixture");
    const stuckLeaveSaid = run(cli, ["rollback"]).stdout; fs.rmSync(path.join(leaveStuck.home, "fail-restore"));
    assert.match(stuckLeaveSaid, /Nor could the plugin Antigravity held be put back .*had only files of the plugin from before setup, which stays kept whole/s);
    // After a failed setup the user puts the earlier plugin back by hand, and the setup that names the client then fails
    // as it puts that plugin back: what is left is a part of it, recorded as such, and uninstall puts it back whole.
    const byHand = fixture("earlier-plugin-by-hand-then-setup-put-back-part-way"); client(["plugin", "install", byHand.original]); const byHandFirst = state();
    fs.writeFileSync(path.join(byHand.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(byHand.home, "fail-restore"), "fixture");
    run(cli, flags, false); fs.rmSync(path.join(byHand.home, "fail-restore"));
    client(["plugin", "install", ledger(byHand).clients.antigravity.original.kept]);
    fs.writeFileSync(path.join(byHand.home, "partial-restore"), "fixture");
    run(cli, flags, false); fs.rmSync(path.join(byHand.home, "fail-activation")); fs.rmSync(path.join(byHand.home, "partial-restore"));
    assert(ledger(byHand).clients.antigravity.uncertain?.restoring, "a setup over the earlier plugin did not record that its put-back went over it");
    assert.match(run(cli, ["uninstall", "--antigravity"]).stdout, /only partly back in Antigravity CLI; it was put back whole/);
    assert.deepEqual(state(), byHandFirst);
    // A rollback over a part of the earlier plugin puts it back whole, a later step fails, and putting the part back stops
    // part way: the record says that this put-back went over the earlier plugin, and uninstall puts it back whole.
    const overEarlier = fixture("rollback-recover-over-the-earlier-plugin-part-way"); client(["plugin", "install", overEarlier.original]);
    const overFirst = state(); run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    fs.writeFileSync(path.join(overEarlier.home, "interrupt-mid-restore"), "fixture");
    assert.equal(spawnSync(process.execPath, [cli, "rollback"], { env: process.env, encoding: "utf8", timeout: 120000 }).signal, "SIGINT");
    fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.lock"), { recursive: true, force: true });
    fs.writeFileSync(path.join(overEarlier.home, "break-ledger-then-fail-restore"), "fixture");
    assert.match(run(cli, ["rollback"], false).stderr, /Rollback activation failed/);
    fs.rmSync(path.join(overEarlier.home, "partial-restore"), { force: true });
    assert(ledger(overEarlier).clients.antigravity.uncertain?.restoring, "a failed put-back over the earlier plugin was not recorded as such");
    assert.match(run(cli, ["uninstall", "--antigravity"]).stdout, /only partly back in Antigravity CLI; it was put back whole/);
    assert.deepEqual(state(), overFirst);
    // A rollback to such a release after a failed setup that was putting COM8's copy back, with the user's earlier plugin
    // installed again with files removed: no put-back of it was under way, so it stays.
    const leaveAfterFail = fixture("users-earlier-plugin-trimmed-after-a-failed-setup-then-rollback"); client(["plugin", "install", leaveAfterFail.original]);
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    fs.writeFileSync(path.join(leaveAfterFail.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(leaveAfterFail.home, "fail-restore"), "fixture");
    run(cli, flags, false); fs.rmSync(path.join(leaveAfterFail.home, "fail-activation")); fs.rmSync(path.join(leaveAfterFail.home, "fail-restore"));
    const afterFailRecord = ledger(leaveAfterFail).clients.antigravity; assert(afterFailRecord.uncertain && !afterFailRecord.uncertain.restoring);
    const lessFail = path.join(leaveAfterFail.home, "earlier-trimmed"); fs.cpSync(afterFailRecord.original.kept, lessFail, { recursive: true });
    fs.rmSync(path.join(lessFail, "skills/communicate/NOTE.md")); fs.rmSync(path.join(lessFail, "skills/communicate/LINKED.md"));
    client(["plugin", "install", lessFail]); const lessFailState = state();
    assert.match(run(cli, ["rollback"]).stdout, /is not this installation's and stays as it is/); assert.deepEqual(state(), lessFailState);
    // A rollback whose client step goes through and whose later step fails, and COM8's copy is put back: the registration
    // from before the rollback is written again.
    const unrolledBack = fixture("older-release-rollback-fails-then-com8s-copy-put-back"); client(["plugin", "install", unrolledBack.original]);
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    const unrolledBackHeld = state(), unrolledBackRecord = ledger(unrolledBack).clients.antigravity;
    fs.writeFileSync(path.join(unrolledBack.home, "break-ledger-then-mend"), "fixture");
    const unrolledBackRun = run(cli, ["rollback"], false); assert.match(unrolledBackRun.stderr, /Rollback activation failed/);
    // The step said that the registration ends only if the rollback completes, which it did not.
    assert.match(unrolledBackRun.stdout, /what was there before setup was put back\. The registration ends if the rollback completes/);
    assert.doesNotMatch(unrolledBackRun.stdout, /rollback ends/, "a rollback that failed said that it ended the registration");
    assert.deepEqual(state(), unrolledBackHeld);
    assert.deepEqual(ledger(unrolledBack).clients.antigravity, unrolledBackRecord, "the registration from before the rollback was not written again");
    // An update cut off while the client was copying, then a rollback: the rollback's step takes what the client holds,
    // a part of the newer release's plugin, for COM8's own, so it keeps no copy of it and says so.
    const newerPart = fixture("rollback-over-a-part-of-the-newer-plugin"); run(cli, flags); run(next, ["update", "--no-service"]);
    fs.writeFileSync(path.join(newerPart.home, "interrupt-mid-install"), "fixture");
    const newerCut = spawnSync(process.execPath, [next, "update", "--no-service"], { env: process.env, encoding: "utf8", timeout: 120000 });
    assert.equal(newerCut.signal, "SIGINT", "the fixture did not cut the update off: " + newerCut.stdout + newerCut.stderr);
    fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.lock"), { recursive: true });
    assert.match(run(next, ["rollback"]).stdout, /had only files of COM8's own plugin, so no copy of it was kept/);
    assert.equal(state().version, ledger(newerPart).integration.pluginVersion);
    // Setup run from inside the data folder, with COM8's stock plugin there before it (its server names no data folder):
    // that plugin is still what was there before setup, and uninstall puts it back.
    const inData = fixture("setup-from-the-data-folder"); client(["plugin", "install", inData.original]); const inDataFirst = state();
    fs.mkdirSync(process.env.COMMUNICATE_DATA, { recursive: true });
    const inDataSaid = run(cli, flags, true, process.env.COMMUNICATE_DATA).stdout;
    assert.doesNotMatch(inDataSaid, /own plugin from an earlier setup/, "the user's plugin was taken for COM8's own copy");
    assert.equal(ledger(inData).clients.antigravity.original.version, "0.2.3-fixture");
    run(cli, ["uninstall", "--antigravity"], true, process.env.COMMUNICATE_DATA); assert.deepEqual(state(), inDataFirst);
    // The same with a plugin whose server names its data folder by a relative path: COM8 names its data folder by an
    // absolute one, so this is not COM8's copy, whatever folder setup runs from.
    const relative = fixture("users-plugin-naming-a-relative-data-folder");
    const relativeConfig = path.join(relative.original, "mcp_config.json"), relativeServer = JSON.parse(fs.readFileSync(relativeConfig));
    relativeServer.mcpServers.communicate.env = { COMMUNICATE_DATA: "." }; fs.writeFileSync(relativeConfig, JSON.stringify(relativeServer));
    client(["plugin", "install", relative.original]); const relativeFirst = state(); fs.mkdirSync(process.env.COMMUNICATE_DATA, { recursive: true });
    assert.doesNotMatch(run(cli, flags, true, process.env.COMMUNICATE_DATA).stdout, /own plugin from an earlier setup/, "a relative data folder was taken for this one");
    assert.equal(ledger(relative).clients.antigravity.original.version, "0.2.3-fixture");
    run(cli, ["uninstall", "--antigravity"], true, process.env.COMMUNICATE_DATA); assert.deepEqual(state(), relativeFirst); assert.deepEqual(kept(), []);
    // A plugin of the user's whose server happens to name this data folder, here by a symbolic link to it, is taken for
    // COM8's own copy. The guess is wrong here, so its copy is kept all the same: uninstall leaves it in client-backups,
    // where a full uninstall lists it.
    const lookalike = fixture("users-plugin-naming-this-data-folder");
    const alias = path.join(lookalike.home, "data-alias"); fs.mkdirSync(process.env.COMMUNICATE_DATA, { recursive: true });
    fs.symlinkSync(process.env.COMMUNICATE_DATA, alias);
    const config = path.join(lookalike.original, "mcp_config.json"), described = JSON.parse(fs.readFileSync(config));
    described.mcpServers.communicate.env = { COMMUNICATE_DATA: alias }; fs.writeFileSync(config, JSON.stringify(described));
    client(["plugin", "install", lookalike.original]); const lookalikeFirst = state();
    assert.match(run(cli, flags).stdout, /holds what looks like this installation's own plugin from an earlier setup whose record is gone/);
    run(cli, ["uninstall", "--antigravity"]); assert.equal(state().installed, false);
    assert.equal(kept().length, 1, "the copy of a plugin taken for COM8's own was not kept");
    assert.deepEqual(tree(kept()[0]), lookalikeFirst.files);
    assert.match(run(cli, ["uninstall"]).stdout, /1 earlier Antigravity plugin that COM8 set aside and no longer uses remains/);
    // Such a plugin, after an update that was cut off: the user puts it back from its copy, and the next update takes
    // it for COM8's by the data folder its server names, replaces it, and keeps its copy again, saying where.
    const lookBack = fixture("users-plugin-back-after-a-cut-off-update");
    const lookConfig = path.join(lookBack.original, "mcp_config.json"), lookServer = JSON.parse(fs.readFileSync(lookConfig));
    lookServer.mcpServers.communicate.env = { COMMUNICATE_DATA: process.env.COMMUNICATE_DATA }; fs.writeFileSync(lookConfig, JSON.stringify(lookServer));
    client(["plugin", "install", lookBack.original]); const lookFirst = state(); run(cli, flags);
    assert.equal(kept().length, 1); const lookKept = kept()[0];
    fs.writeFileSync(path.join(lookBack.home, "interrupt-after-install"), "fixture");
    const lookCut = spawnSync(process.execPath, [next, "update", "--no-service"], { env: process.env, encoding: "utf8", timeout: 120000 });
    assert.equal(lookCut.signal, "SIGINT", "the fixture did not cut the update off: " + lookCut.stdout + lookCut.stderr);
    fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.lock"), { recursive: true });
    client(["plugin", "install", lookKept]); assert.deepEqual(state(), lookFirst);
    const lookSaid = run(next, ["update", "--no-service"]).stdout;
    assert.equal(state().version, ledger(lookBack).integration.pluginVersion, "an update after a cut-off left a plugin that names this data folder");
    assert(kept().includes(lookKept), "the copy of a plugin taken for COM8's by its data folder was dropped"); assert(lookSaid.includes(lookKept));
    assert.deepEqual(tree(lookKept), lookFirst.files);
    // Such a plugin again, with the setup that guesses cut off before the client changes: the setup run again takes it
    // for COM8's by its data folder, replaces it, and keeps its copy all the same.
    const guessCut = fixture("users-plugin-guess-then-cut-off");
    const guessConfig = path.join(guessCut.original, "mcp_config.json"), guessServer = JSON.parse(fs.readFileSync(guessConfig));
    guessServer.mcpServers.communicate.env = { COMMUNICATE_DATA: process.env.COMMUNICATE_DATA }; fs.writeFileSync(guessConfig, JSON.stringify(guessServer));
    client(["plugin", "install", guessCut.original]); const guessFirst = state();
    fs.writeFileSync(path.join(guessCut.home, "interrupt-before-install"), "fixture");
    const guessKilled = spawnSync(process.execPath, [cli, ...flags], { env: process.env, encoding: "utf8", timeout: 120000 });
    assert.equal(guessKilled.signal, "SIGINT", "the fixture did not cut the setup off: " + guessKilled.stdout + guessKilled.stderr);
    fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.lock"), { recursive: true });
    assert(ledger(guessCut).clients.antigravity.uncertain); assert.deepEqual(state(), guessFirst);
    assert.equal(kept().length, 1); const guessKept = kept()[0];
    const guessSaid = run(cli, flags).stdout; assert.equal(state().version, ledger(guessCut).integration.pluginVersion);
    assert.deepEqual(kept(), [guessKept], "the copy of a plugin taken for COM8's was dropped when the setup was run again");
    assert(guessSaid.includes(guessKept), "the setup run again did not say where the plugin is kept");
    run(cli, ["uninstall", "--antigravity"]); assert.equal(state().installed, false); assert.deepEqual(kept(), [guessKept]);
    // Such a plugin once more, then a plain setup whose step fails and cannot put it back: the step settles twice, and
    // the copy is named once.
    const toldOnce = fixture("guessed-plugin-named-once");
    const toldConfig = path.join(toldOnce.original, "mcp_config.json"), toldServer = JSON.parse(fs.readFileSync(toldConfig));
    toldServer.mcpServers.communicate.env = { COMMUNICATE_DATA: process.env.COMMUNICATE_DATA }; fs.writeFileSync(toldConfig, JSON.stringify(toldServer));
    client(["plugin", "install", toldOnce.original]); fs.writeFileSync(path.join(toldOnce.home, "interrupt-before-install"), "fixture");
    const toldCut = spawnSync(process.execPath, [cli, ...flags], { env: process.env, encoding: "utf8", timeout: 120000 });
    assert.equal(toldCut.signal, "SIGINT", "the fixture did not cut the setup off: " + toldCut.stdout + toldCut.stderr);
    fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.lock"), { recursive: true });
    fs.writeFileSync(path.join(toldOnce.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(toldOnce.home, "fail-restore"), "fixture");
    const toldSaid = run(cli, ["setup", "--no-service"]).stdout;
    fs.rmSync(path.join(toldOnce.home, "fail-activation")); fs.rmSync(path.join(toldOnce.home, "fail-restore"));
    assert.equal(toldSaid.split("COM8 cannot tell").length - 1, 1, "the copy of a plugin taken for COM8's was not named exactly once: " + toldSaid);
    // An uninstall whose ledger cannot be written stops before it changes the client, since it could not record what
    // the client may hold if it were cut off, and keeps no copy of its own.
    const blocked = fixture("uninstall-ledger-unwritable"); client(["plugin", "install", blocked.original]); run(cli, flags);
    const blockedHeld = state(), blockedLedger = path.join(process.env.COMMUNICATE_DATA, "install.json");
    fs.renameSync(blockedLedger, blockedLedger + ".held"); fs.symlinkSync(blockedLedger + ".held", blockedLedger);
    const blockedSaid = run(cli, ["uninstall", "--antigravity"], false).stderr;
    assert.match(blockedSaid, /Refusing symlinked managed path/); assert.deepEqual(state(), blockedHeld, "an uninstall that could not record changed the client");
    assert.deepEqual(kept(), [ledger(blocked).clients.antigravity.original.kept], "an uninstall that stopped kept a copy of its own");
    // The earlier plugin is back, enabled where it was disabled before setup, and the ledger cannot be written: uninstall
    // stops before it changes the client's enablement or drops the earlier plugin's copy.
    const backBlocked = fixture("earlier-plugin-back-ledger-unwritable"); client(["plugin", "install", backBlocked.original]); client(["plugin", "disable", NAME]);
    run(cli, flags); const backBlockedKept = ledger(backBlocked).clients.antigravity.original.kept;
    client(["plugin", "install", backBlockedKept]); const backBlockedHeld = state(); assert.equal(backBlockedHeld.enabled, true);
    const bbLedger = path.join(process.env.COMMUNICATE_DATA, "install.json"); fs.renameSync(bbLedger, bbLedger + ".held"); fs.symlinkSync(bbLedger + ".held", bbLedger);
    assert.match(run(cli, ["uninstall", "--antigravity"], false).stderr, /Refusing symlinked managed path/);
    assert.deepEqual(state(), backBlockedHeld, "uninstall changed the client's enablement although it could not write its ledger");
    assert(fs.existsSync(backBlockedKept), "uninstall dropped the earlier plugin's copy although it could not end the registration");
    // Uninstall puts the earlier plugin back over a plugin it took for COM8's by a guess (an edited copy of COM8's
    // plugin, installed after a step did not finish), and then cannot record the end: the copy of that plugin stays,
    // and the message says where.
    const guessUnsaved = fixture("guessed-plugin-then-end-unrecorded"); client(["plugin", "install", guessUnsaved.original]);
    fs.writeFileSync(path.join(guessUnsaved.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(guessUnsaved.home, "fail-restore"), "fixture");
    run(cli, flags, false); fs.rmSync(path.join(guessUnsaved.home, "fail-activation")); fs.rmSync(path.join(guessUnsaved.home, "fail-restore"));
    const guessEdited = path.join(guessUnsaved.home, "my-edited-copy"); fs.cpSync(path.join(guessUnsaved.store, NAME), guessEdited, { recursive: true });
    fs.writeFileSync(path.join(guessEdited, "skills/communicate/MINE.md"), "my own addition\n"); client(["plugin", "install", guessEdited]);
    const guessHeld = state(); fs.writeFileSync(path.join(guessUnsaved.home, "break-ledger-then-mend"), "fixture");
    const unrecordedSaid = run(cli, ["uninstall", "--antigravity"], false).stderr;
    const guessLedger = path.join(process.env.COMMUNICATE_DATA, "install.json");
    fs.rmSync(guessLedger); fs.renameSync(guessLedger + ".held", guessLedger); fs.rmSync(path.join(guessUnsaved.home, "break-ledger-then-mend"));
    assert.match(unrecordedSaid, /was put back in Antigravity CLI, but the installer's ledger could not record this/);
    const guessAside = kept().find((dir) => isDeepStrictEqual(tree(dir), guessHeld.files));
    assert(guessAside && unrecordedSaid.includes("so a copy of it is kept at " + guessAside),
      "an uninstall that could not record its end dropped, or did not name, the copy of a plugin taken for COM8's: " + unrecordedSaid);
    // A full uninstall goes on when this client's step fails, and writes the ledger again for the steps after it. When
    // only the write that ends this registration fails, those later writes keep the registration the ledger holds, and
    // the client integration it needs, so that the next uninstall can end it. A helper refuses that one write and runs
    // the uninstall as com8 does.
    const endUnsaved = fixture("full-uninstall-end-unrecorded-once"); client(["plugin", "install", endUnsaved.original]); const endFirst = state();
    run(cli, flags);
    const refuseOnce = path.join(endUnsaved.home, "refuse-one-write.mjs");
    fs.writeFileSync(refuseOnce, [
      'import fs from "node:fs"; import path from "node:path"; import { pathToFileURL } from "node:url";',
      'const ledger = path.join(process.env.COMMUNICATE_DATA, "install.json"), renameSync = fs.renameSync;',
      "let refuse = true;",
      "fs.renameSync = (from, to) => {",
      '  if (refuse && to === ledger && !JSON.parse(fs.readFileSync(from, "utf8")).clients?.antigravity) {',
      '    refuse = false; throw new Error("the ledger cannot be written this once");',
      "  }",
      "  return renameSync(from, to);",
      "};",
      'await (await import(pathToFileURL(process.argv[2]).href)).runSetup(["--uninstall"]);',
      'if (refuse) { console.error("the helper refused no write of the ledger"); process.exitCode = 3; }',
    ].join("\n"));
    const endSaid = run(refuseOnce, [path.join(pkg, "src/setup.mjs")]).stdout;
    assert.match(endSaid, /kept Antigravity registration: .*the installer's ledger could not record this \(the ledger cannot be written this once\)/);
    assert(ledger(endUnsaved).clients?.antigravity?.uncertain, "a later write of the ledger dropped a registration whose end was not recorded");
    for (const item of ledger(endUnsaved).integrations)
      assert(fs.existsSync(item.root), "a full uninstall removed the client integration of a registration it kept: " + item.root);
    run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), endFirst); assert(!ledger(endUnsaved).clients.antigravity);
    // The folder of kept copies is a symbolic link: uninstall cannot keep a copy of the plugin it holds, so it stops
    // before it writes anything.
    const keepRefused = fixture("uninstall-kept-copies-linked"); client(["plugin", "install", keepRefused.original]); run(cli, flags);
    const keepRefusedRecord = ledger(keepRefused).clients.antigravity;
    const movedKeep = path.join(keepRefused.home, "kept-elsewhere"); fs.renameSync(keptDir(), movedKeep); fs.symlinkSync(movedKeep, keptDir());
    assert.match(run(cli, ["uninstall", "--antigravity"], false).stderr, /Refusing symlinked managed path/);
    assert.deepEqual(ledger(keepRefused).clients.antigravity, keepRefusedRecord, "an uninstall that changed nothing left a new record");
    // The earlier plugin's kept copy cannot be removed whole (a folder in it is read-only): uninstall still puts the plugin
    // back and ends the registration. What is left is set aside under a name that no copy reuses, so a later setup keeps
    // the whole plugin again, and uninstall puts it back.
    const stuckDrop = fixture("kept-copy-removal-stops-part-way"); client(["plugin", "install", stuckDrop.original]); const stuckDropFirst = state();
    run(cli, flags); const stuckKept = ledger(stuckDrop).clients.antigravity.original.kept;
    fs.writeFileSync(path.join(stuckDrop.home, "lock-kept-after-restore"), "fixture");
    try {
      assert.match(run(cli, ["uninstall", "--antigravity"]).stdout, /could not be removed whole; what is left is set aside/);
      assert.deepEqual(state(), stuckDropFirst);
      assert(!("antigravity" in (ledger(stuckDrop).clients || {})), "uninstall left an entry for the registration it ended");
      assert(!fs.existsSync(stuckKept), "a part of the earlier plugin's copy was left under its kept name");
      run(cli, flags); assert.deepEqual(tree(ledger(stuckDrop).clients.antigravity.original.kept), stuckDropFirst.files, "setup kept a part of the earlier plugin as its copy");
      run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), stuckDropFirst, "the earlier plugin was lost");
    } finally {
      for (const dir of kept()) for (const inner of ["plugin/skills/communicate", "skills/communicate"])
        if (fs.existsSync(path.join(dir, inner))) fs.chmodSync(path.join(dir, inner), 0o755);
    }
    // The same when the copy's own folder is read-only. It is set aside beside where it is, so nothing is left under its
    // name: where the system refuses to rename a read-only folder, with its owner's write permission added for the rename.
    const topLocked = fixture("kept-copy-read-only-folder"); client(["plugin", "install", topLocked.original]); const topLockedFirst = state();
    run(cli, flags); const topKept = ledger(topLocked).clients.antigravity.original.kept;
    fs.writeFileSync(path.join(topLocked.home, "lock-kept-top-after-restore"), "fixture");
    try {
      const topSaid = run(cli, ["uninstall", "--antigravity"]).stdout;
      assert(topSaid.includes("could not be removed whole; what is left is set aside"), topSaid);
      assert(!fs.existsSync(topKept), "a read-only copy was left under its kept name");
      const topAside = kept().filter((dir) => path.basename(dir).startsWith("antigravity-set-aside-"));
      assert.equal(topAside.length, 1, "the read-only copy was not set aside once: " + JSON.stringify(topAside));
      assert.equal(fs.statSync(topAside[0]).mode & 0o777, 0o555, "the read-only copy did not keep its mode where it was set aside");
      assert.deepEqual(state(), topLockedFirst);
      run(cli, flags); run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), topLockedFirst);
    } finally {
      // A plugin put back from a read-only copy is read-only too: unlock it, so the clean-up reports no failure of its own.
      for (const dir of kept()) fs.chmodSync(dir, 0o755);
      const top = path.join(topLocked.store, NAME); if (fs.existsSync(top)) fs.chmodSync(top, 0o755);
    }
    // A read-only folder holding something else under a copy's name: setup sets it aside beside where it is, with what it
    // holds and its mode, and keeps the whole plugin.
    const lockedStale = fixture("read-only-stale-folder-under-a-kept-name"); client(["plugin", "install", lockedStale.original]); const lockedStaleFirst = state();
    run(cli, flags); const lockedStaleKept = ledger(lockedStale).clients.antigravity.original.kept; run(cli, ["uninstall", "--antigravity"]);
    fs.mkdirSync(lockedStaleKept, { recursive: true }); fs.writeFileSync(path.join(lockedStaleKept, "left-over"), "a part\n"); fs.chmodSync(lockedStaleKept, 0o555);
    try {
      run(cli, flags); assert.deepEqual(tree(lockedStaleKept), lockedStaleFirst.files, "setup took a read-only folder that holds something else for the copy");
      const staleAside = kept().filter((dir) => path.basename(dir).startsWith("antigravity-set-aside-"));
      assert.equal(staleAside.length, 1, "the read-only folder was not set aside once: " + JSON.stringify(staleAside));
      assert.deepEqual(Object.keys(tree(staleAside[0])), ["left-over"], "the folder set aside lost what it held");
      assert.equal(fs.readFileSync(path.join(staleAside[0], "left-over"), "utf8"), "a part\n", "the folder set aside lost what it held");
      assert.equal(fs.statSync(staleAside[0]).mode & 0o777, 0o555, "the folder set aside did not keep its mode");
      run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), lockedStaleFirst);
    } finally { for (const dir of kept()) fs.chmodSync(dir, 0o755); }
    // The same, in a read-only folder of kept copies: no system renames within it, with or without the owner's write
    // permission on the folder that is moved. Setup stops before the client changes, says which rename was refused and
    // that the folder is left as it was, and records nothing; the folder keeps what it holds and its mode.
    const lockedBoth = fixture("read-only-stale-folder-in-read-only-kept-copies"); client(["plugin", "install", lockedBoth.original]); const lockedBothFirst = state();
    run(cli, flags); const lockedBothKept = ledger(lockedBoth).clients.antigravity.original.kept; run(cli, ["uninstall", "--antigravity"]);
    fs.mkdirSync(lockedBothKept, { recursive: true }); fs.writeFileSync(path.join(lockedBothKept, "left-over"), "a part\n");
    fs.chmodSync(lockedBothKept, 0o555); fs.chmodSync(keptDir(), 0o555);
    try {
      assert.match(run(cli, flags, false).stderr, new RegExp("Activation failed; previous payload restored\\. The folder " + escaped(lockedBothKept) +
        " could not be set aside: E(ACCES|PERM): [^,]+, rename '" + escaped(lockedBothKept) + "' -> '" + escaped(keptDir()) +
        "/antigravity-set-aside-[0-9a-f]{12}' \\(also with its owner's write permission added for the rename\\)\\. It is left as it was\\."));
      assert.deepEqual(state(), lockedBothFirst, "a setup that stopped changed the client");
      assert.deepEqual(fs.readdirSync(keptDir()), [path.basename(lockedBothKept)], "a setup that stopped left something in the kept copies");
      assert.deepEqual(Object.keys(tree(lockedBothKept)), ["left-over"], "a setup that stopped changed the folder under the kept name");
      assert.equal(fs.readFileSync(path.join(lockedBothKept, "left-over"), "utf8"), "a part\n", "a setup that stopped changed what the folder holds");
      assert.equal(fs.statSync(lockedBothKept).mode & 0o777, 0o555, "a setup that stopped changed the folder's mode");
      assert.equal(fs.statSync(keptDir()).mode & 0o777, 0o555, "a setup that stopped changed the mode of the kept copies' folder");
      assert(!ledger(lockedBoth).clients?.antigravity, "a setup that stopped recorded the client");
    } finally { fs.chmodSync(keptDir(), 0o755); for (const dir of kept()) fs.chmodSync(dir, 0o755); }
    // A read-only folder under a copy's name is replaced, while setup sets it aside, by a link to a file of the user's
    // (as a process racing COM8 could). COM8 changes the mode of the folder only through the folder itself, opened
    // without following a link: the file's mode is not touched, and setup stops with nothing changed by COM8.
    const swapped = fixture("read-only-folder-swapped-for-a-link-while-set-aside"); client(["plugin", "install", swapped.original]); const swappedFirst = state();
    run(cli, flags); const swappedKept = ledger(swapped).clients.antigravity.original.kept; run(cli, ["uninstall", "--antigravity"]);
    fs.mkdirSync(swappedKept, { recursive: true }); fs.writeFileSync(path.join(swappedKept, "left-over"), "a part\n"); fs.chmodSync(swappedKept, 0o555);
    const victim = path.join(swapped.home, "private-key"); fs.writeFileSync(victim, "secret\n", { mode: 0o600 });
    try {
      const said = withRaceShim({ SWAP_VICTIM: victim }, () => spawnSync(process.execPath, [cli, ...flags], { encoding: "utf8", env: process.env, timeout: 120000 }));
      assert.equal(fs.statSync(victim).mode & 0o777, 0o600, "setup changed the mode of a file a link pointed to: " + said.stdout + said.stderr);
      assert.equal(fs.readFileSync(victim, "utf8"), "secret\n");
      assert.notEqual(said.status, 0, "setup set aside what took the folder's place: " + said.stdout);
      assert.match(said.stderr, new RegExp("The folder " + escaped(swappedKept) + " could not be set aside: .*\\. It is left as it was: it could not be opened as itself \\("));
      assert.deepEqual(state(), swappedFirst, "a setup that stopped changed the client");
      assert(!ledger(swapped).clients?.antigravity, "a setup that stopped recorded the client");
    } finally { unlockKept(); }
    // The same with another read-only folder in its place: COM8 checks that the folder it opened is the one it looked at,
    // so it changes neither, and setup stops.
    const replaced = fixture("read-only-folder-replaced-while-set-aside"); client(["plugin", "install", replaced.original]); const replacedFirst = state();
    run(cli, flags); const replacedKept = ledger(replaced).clients.antigravity.original.kept; run(cli, ["uninstall", "--antigravity"]);
    fs.mkdirSync(replacedKept, { recursive: true }); fs.writeFileSync(path.join(replacedKept, "left-over"), "a part\n"); fs.chmodSync(replacedKept, 0o555);
    try {
      const said = withRaceShim({ SWAP_FOLDER: "1" }, () => run(cli, flags, false)).stderr;
      assert.match(said, new RegExp("The folder " + escaped(replacedKept) + " could not be set aside: .*\\. It is left as it was: another folder took its place while COM8 looked at it\\."));
      assert.deepEqual(state(), replacedFirst, "a setup that stopped changed the client");
      assert.deepEqual(Object.keys(tree(replacedKept)), ["racer"], "setup changed the folder that took the place of the one it looked at");
      assert.equal(fs.statSync(replacedKept).mode & 0o777, 0o555, "setup changed the mode of the folder that took the place of the one it looked at");
      assert.equal(fs.statSync(replacedKept + "-moved-by-a-racer").mode & 0o777, 0o555, "setup changed the folder it looked at");
      assert(!ledger(replaced).clients?.antigravity, "a setup that stopped recorded the client");
    } finally { unlockKept(); }
    // A folder under a copy's name that its owner can neither write nor read, where its rename is refused: COM8 cannot
    // open it to change its mode, and says that this is why, not that something took its place. Setup stops; the
    // folder is left as it was.
    const unreadable = fixture("read-only-folder-its-owner-cannot-read"); client(["plugin", "install", unreadable.original]); const unreadableFirst = state();
    run(cli, flags); const unreadableKept = ledger(unreadable).clients.antigravity.original.kept; run(cli, ["uninstall", "--antigravity"]);
    fs.mkdirSync(unreadableKept, { recursive: true }); fs.writeFileSync(path.join(unreadableKept, "left-over"), "a part\n"); fs.chmodSync(unreadableKept, 0o111);
    try {
      const said = withRaceShim({}, () => run(cli, flags, false)).stderr;
      assert.match(said, new RegExp("The folder " + escaped(unreadableKept) + " could not be set aside: .*\\. It is left as it was: its owner cannot read it \\(mode 111\\), so COM8 cannot open it to change its mode\\."));
      assert.deepEqual(state(), unreadableFirst, "a setup that stopped changed the client");
      assert.equal(fs.statSync(unreadableKept).mode & 0o777, 0o111, "a setup that stopped changed the folder's mode");
      assert(!ledger(unreadable).clients?.antigravity, "a setup that stopped recorded the client");
    } finally { unlockKept(); }
    // The read-only copy is set aside at uninstall, but its mode cannot be put back: uninstall says so and removes nothing
    // of it, as its mode would have kept it.
    const modeLeft = fixture("kept-copy-mode-not-put-back"); client(["plugin", "install", modeLeft.original]); const modeLeftFirst = state();
    run(cli, flags); const modeLeftKept = ledger(modeLeft).clients.antigravity.original.kept;
    fs.writeFileSync(path.join(modeLeft.home, "lock-kept-top-after-restore"), "fixture");
    try {
      const said = withRaceShim({ REFUSE_RESTORE: "1" }, () => run(cli, ["uninstall", "--antigravity"])).stdout;
      assert.match(said, new RegExp("The folder " + escaped(modeLeftKept) + " was set aside as " + escaped(keptDir()) +
        "/antigravity-set-aside-[0-9a-f]{12}, but its mode could not be put back to 555 \\(.*\\), so it keeps its owner's write permission\\. Nothing in it was removed\\. A full com8 uninstall lists it\\."));
      assert.deepEqual(state(), modeLeftFirst);
      const aside = kept().filter((dir) => path.basename(dir).startsWith("antigravity-set-aside-"));
      assert.equal(aside.length, 1, "the copy was not set aside once: " + JSON.stringify(aside));
      assert.deepEqual(tree(aside[0]), modeLeftFirst.files, "uninstall removed what the copy's read-only mode would have kept");
      assert.equal(fs.statSync(aside[0]).mode & 0o777, 0o755, "the copy set aside does not have the mode the message gives");
    } finally {
      unlockKept();
      const top = path.join(modeLeft.store, NAME); if (fs.existsSync(top)) fs.chmodSync(top, 0o755);
    }
    // The user's earlier plugin is read-only in the client's store: setup makes its copy in a folder of its own beside
    // where the copy goes, which its owner can write, and renames that folder there, so the plugin is kept, and
    // uninstall puts it back.
    const roPlugin = fixture("earlier-plugin-read-only-in-the-store"); client(["plugin", "install", roPlugin.original]);
    fs.chmodSync(path.join(roPlugin.store, NAME), 0o555); const roFirst = state(); fs.writeFileSync(path.join(roPlugin.home, "writable-store"), "fixture");
    try {
      run(cli, flags); assert.deepEqual(tree(ledger(roPlugin).clients.antigravity.original.kept), roFirst.files, "a read-only plugin was not kept");
      run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), roFirst);
    } finally {
      // Unlock what this case made read-only, and what a failed copy of it may have left, so a failure is reported as
      // this case's own and not as the clean-up's.
      const top = path.join(roPlugin.store, NAME); if (fs.existsSync(top)) fs.chmodSync(top, 0o755);
      if (fs.existsSync(keptDir())) for (const name of fs.readdirSync(keptDir())) for (const inner of ["", "plugin"]) {
        const dir = path.join(keptDir(), name, inner); if (fs.existsSync(dir) && fs.statSync(dir).isDirectory()) fs.chmodSync(dir, 0o755);
      }
    }
    // The folder of kept copies itself is read-only when uninstall finds the earlier plugin back: the copy cannot be set
    // aside, so it stays whole where it is, and the message says so.
    const roParent = fixture("kept-copies-folder-read-only"); client(["plugin", "install", roParent.original]); const roParentFirst = state();
    run(cli, flags); const roParentKept = ledger(roParent).clients.antigravity.original.kept;
    client(["plugin", "install", roParentKept]); fs.chmodSync(keptDir(), 0o555);
    try {
      const roParentSaid = run(cli, ["uninstall", "--antigravity"]).stdout;
      assert(roParentSaid.includes("could not be removed; it stays at " + roParentKept), "uninstall did not say that the copy stays where it is: " + roParentSaid);
      assert.deepEqual(state(), roParentFirst); assert.deepEqual(tree(roParentKept), roParentFirst.files);
    } finally { fs.chmodSync(keptDir(), 0o755); }
    // A folder is found under the name the earlier plugin's copy would take, holding something else (a part that an
    // older release left when its removal stopped): setup sets it aside and keeps the whole plugin.
    const staleName = fixture("stale-folder-under-a-kept-name"); client(["plugin", "install", staleName.original]); const staleFirst = state();
    run(cli, flags); const staleKept = ledger(staleName).clients.antigravity.original.kept; run(cli, ["uninstall", "--antigravity"]);
    fs.mkdirSync(staleKept, { recursive: true }); fs.writeFileSync(path.join(staleKept, "left-over"), "a part\n");
    run(cli, flags); assert.equal(ledger(staleName).clients.antigravity.original.kept, staleKept);
    assert.deepEqual(tree(staleKept), staleFirst.files, "setup took a folder that holds something else for the earlier plugin's copy");
    run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), staleFirst);
    // The earlier plugin's put-back fails and the ledger breaks as it does, and COM8's copy is put back: the registration
    // from before cannot be written again, and the message says so.
    const unsavedOff = fixture("uninstall-put-back-fails-and-ledger-breaks"); client(["plugin", "install", unsavedOff.original]); run(cli, flags);
    fs.writeFileSync(path.join(unsavedOff.home, "break-ledger-and-fail-restore-once"), "fixture");
    assert.match(run(cli, ["uninstall", "--antigravity"], false).stderr, /the plugin it held was put back\. The installer's ledger could not record this/);
    // A first setup cut off right after the client took COM8's copy (Ctrl-C): the record written before that step
    // keeps what was there, so the setup run again records it, and uninstall puts it back.
    const cut = fixture("setup-cut-off"); client(["plugin", "install", cut.original]); const cutFirst = state();
    fs.writeFileSync(path.join(cut.home, "interrupt-after-install"), "fixture");
    const killed = spawnSync(process.execPath, [cli, ...flags], { env: process.env, encoding: "utf8", timeout: 120000 });
    assert.equal(killed.signal, "SIGINT", "the fixture did not cut the setup off: " + killed.stdout + killed.stderr);
    assert(ledger(cut).clients?.antigravity?.uncertain, "a setup cut off left no record of what was there before it");
    fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.lock"), { recursive: true });  // as the lock's message says
    run(cli, flags);
    const cutOriginal = ledger(cut).clients.antigravity.original;
    assert.equal(cutOriginal.version, "0.2.3-fixture", "COM8's own copy was recorded as what was there before setup");
    assert.deepEqual(tree(cutOriginal.kept), cutFirst.files);
    run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), cutFirst); assert.deepEqual(kept(), []);
    // The ledger cannot be written while the client is put back: what went wrong, the ledger and the kept copy are
    // all said, in a setup and in a rollback, and the client is put back.
    const unwritable = fixture("ledger-unwritable"); client(["plugin", "install", unwritable.original]); const unwritableFirst = state();
    fs.writeFileSync(path.join(unwritable.home, "fail-activation"), "fixture"); fs.writeFileSync(path.join(unwritable.home, "break-ledger"), "fixture");
    const unwritableSaid = run(cli, flags, false).stderr;
    assert.match(unwritableSaid, /Activation failed.*the installer's ledger could not record this.*What was there before setup is kept at/s);
    assert.deepEqual(state(), unwritableFirst, "the earlier plugin was not put back");
    assert.equal(kept().length, 1, "the earlier plugin's copy, which the ledger still names, was dropped");
    const turned = fixture("rollback-ledger-unwritable"); run(cli, flags); run(next, flags); const newer = state();
    fs.writeFileSync(path.join(turned.home, "break-ledger"), "fixture");
    assert.match(run(next, ["rollback"], false).stderr, /Rollback activation failed.*the installer's ledger could not record this/s);
    assert.deepEqual(state(), newer, "a rollback that failed after its client step did not put the client back");
    // An uninstall that cannot put the original back. Named, it says why and keeps the registration: first with the
    // plugin it held put back, then with that failing too, which the ledger records. A full uninstall goes on.
    const stuck = fixture("uninstall-restore-fails"); client(["plugin", "install", stuck.original]); const stuckFirst = state(); run(cli, flags);
    const stuckOurs = state(); fs.writeFileSync(path.join(stuck.home, "fail-restore-once"), "fixture");
    assert.match(run(cli, ["uninstall", "--antigravity"], false).stderr, /restoration failed: .*the plugin it held was put back/);
    assert.deepEqual(state(), stuckOurs); assert(ledger(stuck).clients.antigravity && !ledger(stuck).clients.antigravity.uncertain);
    fs.writeFileSync(path.join(stuck.home, "fail-restore"), "fixture");
    assert.match(run(cli, ["uninstall", "--antigravity"], false).stderr, /restoration failed: .*could not be put back either/);
    assert(ledger(stuck).clients.antigravity.uncertain, "a failed restore during uninstall was not recorded");
    const stuckFull = run(cli, ["uninstall"]).stdout;
    assert.match(stuckFull, /kept Antigravity registration: Antigravity plugin restoration failed/);
    assert.doesNotMatch(stuckFull, /earlier Antigravity plugin/, "the copy the kept registration still needs was listed as left over");
    assert(ledger(stuck).clients.antigravity);
    fs.rmSync(path.join(stuck.home, "fail-restore"));
    run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), stuckFirst); assert.deepEqual(kept(), []);
    // The client's list cannot be read: named, that stops the command; not named, the client is left as it is.
    const unread = fixture("list-fails"); run(cli, flags); const heldBefore = ledger(unread).clients.antigravity;
    fs.writeFileSync(path.join(unread.home, "fail-list"), "fixture");
    assert.match(run(cli, flags, false).stderr, /could not be read/);
    assert.match(run(next, ["update", "--no-service"]).stdout, /left the Antigravity CLI plugin as it is/);
    assert.deepEqual(ledger(unread).clients.antigravity, heldBefore);
    assert.match(run(cli, ["uninstall"]).stdout, /kept Antigravity registration: Antigravity plugin list could not be read/);
    assert.deepEqual(ledger(unread).clients.antigravity, heldBefore); fs.rmSync(path.join(unread.home, "fail-list"));
    // Naming this client names no other: the others' programs are not run.
    const only = fixture("named-only");
    for (const other of ["claude", "codex"]) fs.writeFileSync(path.join(only.home, "bin", other), `#!/bin/sh\necho "$0 $*" >> "$HOME/other-clients.log"\nexit 1\n`, { mode: 0o755 });
    run(cli, flags); assert(!fs.existsSync(path.join(only.home, "other-clients.log")), "another client's program was run");
    assert.deepEqual(Object.keys(ledger(only).clients), ["antigravity"]);
    // A client that says it installed the plugin and still holds the other one is not believed.
    const lying = fixture("install-ignored"); client(["plugin", "install", lying.original]); const held = state();
    fs.writeFileSync(path.join(lying.home, "ignore-install"), "fixture");
    assert.match(run(cli, flags, false).stderr, /verification failed/); assert.deepEqual(state(), held);
    assert(!ledger(lying).clients?.antigravity);
    // Nor is one that says it put the earlier plugin back and still holds COM8's copy: uninstall fails, and the
    // registration and the copy of the earlier plugin stay.
    const unbelieved = fixture("put-back-ignored"); client(["plugin", "install", unbelieved.original]); run(cli, flags);
    const ignoredHeld = state(), ignoredRecord = ledger(unbelieved).clients.antigravity;
    fs.writeFileSync(path.join(unbelieved.home, "ignore-restore"), "fixture");
    const ignoredSaid = run(cli, ["uninstall", "--antigravity"], false).stderr; fs.rmSync(path.join(unbelieved.home, "ignore-restore"));
    assert.match(ignoredSaid, /the earlier plugin could not be verified after it was put back/);
    assert.deepEqual(state(), ignoredHeld); assert.deepEqual(ledger(unbelieved).clients.antigravity, ignoredRecord);
    assert.deepEqual(kept(), [ignoredRecord.original.kept], "the earlier plugin's copy was dropped although it was not put back");
    const absent = fixture("no-client"); fs.rmSync(path.join(absent.home, "bin/agy"));
    assert.match(run(cli, flags).stdout, /Antigravity CLI unavailable/); assert(!ledger(absent).clients?.antigravity);
    // A client that was registered and whose CLI has since gone does not stop an update, a rollback or an
    // uninstall of the rest; its registration is kept as it was.
    const gone = fixture("client-gone-later"); run(cli, flags); const record = ledger(gone).clients.antigravity;
    const client_ = fs.readFileSync(path.join(gone.home, "bin/agy")); fs.rmSync(path.join(gone.home, "bin/agy"));
    assert.match(run(next, ["update", "--no-service", "--dry-run"]).stdout, /would skip Antigravity CLI/);
    assert.match(run(next, ["update", "--no-service"]).stdout, /Antigravity CLI unavailable/);
    assert.match(run(next, ["rollback"]).stdout, /Antigravity CLI unavailable/);
    assert.match(run(next, ["uninstall"]).stdout, /kept Antigravity registration/);
    assert.deepEqual(ledger(gone).clients.antigravity, record, "a registration that could not be checked was changed");
    fs.writeFileSync(path.join(gone.home, "bin/agy"), client_, { mode: 0o755 });
    assert.deepEqual({ installed: state().installed, version: state().version }, { installed: true, version: record.version });
    run(cli, ["uninstall", "--antigravity"]); assert.equal(state().installed, false);
    // A store that is a symbolic link is refused: named on the command line, even for a dry run, ...
    const linked = fixture("symlinked-store"); fs.mkdirSync(path.join(linked.home, ".gemini/config"), { recursive: true });
    fs.mkdirSync(path.join(linked.home, "elsewhere")); fs.symlinkSync(path.join(linked.home, "elsewhere"), linked.store);
    assert.match(run(cli, [...flags, "--dry-run"], false).stderr, /Refusing symlinked managed path/);
    assert.match(run(cli, flags, false).stderr, /Refusing symlinked managed path/); assert.equal(calls(linked), 0);
    // ... and for an uninstall that names the client. Where it is not named, the client is left as it is: an
    // update, a rollback and a full uninstall go on without calling it.
    const moved = fixture("store-moved-later"); run(cli, flags); const callsBefore = calls(moved), movedRecord = ledger(moved).clients.antigravity;
    fs.renameSync(moved.store, path.join(moved.home, "elsewhere")); fs.symlinkSync(path.join(moved.home, "elsewhere"), moved.store);
    assert.match(run(cli, ["uninstall", "--antigravity"], false).stderr, /Refusing symlinked managed path/);
    assert.match(run(next, ["update", "--no-service", "--dry-run"]).stdout, /would skip Antigravity CLI: Refusing symlinked managed path/);
    assert.match(run(next, ["update", "--no-service"]).stdout, /left the Antigravity CLI plugin as it is: Refusing symlinked managed path/);
    assert.match(run(next, ["rollback"]).stdout, /left the Antigravity CLI plugin as it is/);
    assert.match(run(next, ["uninstall"]).stdout, /kept Antigravity registration: Refusing symlinked managed path/);
    assert.equal(calls(moved), callsBefore, "the client was called although its store is a symbolic link");
    assert.deepEqual(ledger(moved).clients.antigravity, movedRecord);
    // A release that does not know this client is restored while the client cannot be changed: the record ends
    // there, since that release could never clear it, and the client is not touched.
    const stranded = fixture("older-release-without-the-client"); client(["plugin", "install", stranded.original]);
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    const holds = state(); fs.rmSync(path.join(stranded.home, "bin/agy"));
    const strandedSaid = run(cli, ["rollback"]).stdout;
    assert.match(strandedSaid, /does not know Antigravity CLI/); assert(!ledger(stranded).clients.antigravity);
    assert.equal(kept().length, 1); assert(strandedSaid.includes(kept()[0]), "the user is not told where the earlier plugin is kept");
    fs.writeFileSync(path.join(stranded.home, "bin/agy"), fake, { mode: 0o755 }); assert.deepEqual(state(), holds);
    // COM8's copy is still in the client, with no record. A new setup does not record it as what was there before
    // setup, uninstall removes it, and the earlier plugin stays where it is kept.
    assert.match(run(cli, flags).stdout, /holds what looks like this installation's own plugin from an earlier setup whose record is gone/);
    assert.equal(ledger(stranded).clients.antigravity.original.installed, false);
    const strandedOff = run(cli, ["uninstall", "--antigravity"]).stdout;
    assert.doesNotMatch(strandedOff, /put back the one that was there before setup/); assert.equal(state().installed, false);
    assert.equal(kept().length, 1, "the earlier plugin's copy was not kept");
    const failing2 = fixture("older-release-restore-fails"); client(["plugin", "install", failing2.original]); const failingFirst = state();
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    fs.writeFileSync(path.join(failing2.home, "fail-restore"), "fixture");
    const failingSaid = run(cli, ["rollback"]).stdout;
    assert.match(failingSaid, /what was there before setup could not be put back .*Nor could the plugin Antigravity held be put back/s); assert(!ledger(failing2).clients.antigravity);
    assert.equal(kept().length, 1); assert.deepEqual(tree(kept()[0]), failingFirst.files); assert(failingSaid.includes("What was there before setup is kept at " + kept()[0]));
    // A setup cut off while the client was copying, then a rollback to such a release: what the client holds is a part
    // of COM8's plugin, so no copy of it is kept, and the earlier plugin is put back.
    const partCom8 = fixture("older-release-over-a-part-of-com8s-copy"); client(["plugin", "install", partCom8.original]); const partCom8First = state();
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    fs.writeFileSync(path.join(partCom8.home, "interrupt-mid-install"), "fixture");
    const partCom8Cut = spawnSync(process.execPath, [cli, ...flags], { env: process.env, encoding: "utf8", timeout: 120000 });
    assert.equal(partCom8Cut.signal, "SIGINT", "the fixture did not cut the setup off: " + partCom8Cut.stdout + partCom8Cut.stderr);
    fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.lock"), { recursive: true });
    // The setup that was cut off left its own copy of COM8's plugin behind, as any command cut off does; a full uninstall
    // lists it. The rollback adds no copy, and drops the earlier plugin's once it is back.
    const leftByTheCutOff = kept().filter((dir) => dir !== ledger(partCom8).clients.antigravity.original.kept);
    assert.match(run(cli, ["rollback"]).stdout, /what was there before setup was put back\. The plugin Antigravity held had only files of COM8's own plugin/);
    assert.deepEqual(state(), partCom8First); assert(!ledger(partCom8).clients.antigravity);
    assert.deepEqual(kept(), leftByTheCutOff, "the rollback kept a copy of a part of COM8's plugin, or the earlier plugin's copy");
    // Putting the earlier plugin back fails once: COM8's copy is put back, stays installed, and the message says how
    // to remove it and where the earlier plugin is kept.
    const halfLeave = fixture("older-release-restore-fails-once"); client(["plugin", "install", halfLeave.original]);
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags); const comsCopy = state();
    const halfKept = ledger(halfLeave).clients.antigravity.original.kept; fs.writeFileSync(path.join(halfLeave.home, "fail-restore-once"), "fixture");
    const halfSaid = run(cli, ["rollback"]).stdout;
    assert.match(halfSaid, /could not be put back .*The plugin Antigravity held was put back and stays installed\. The registration ends if the rollback completes; if the plugin Antigravity held is COM8's, then remove it with: agy plugin uninstall communicate/s);
    assert.deepEqual(state(), comsCopy); assert(!ledger(halfLeave).clients.antigravity);
    assert.deepEqual(kept(), [halfKept]); assert(halfSaid.includes("What was there before setup is kept at " + halfKept));
    // Its client step goes through and a later step of the rollback fails, while putting COM8's copy back stops part
    // way: the ledger records that a step did not finish, with the version of COM8's copy, so the setup run next takes
    // what is left for COM8's, and uninstall then puts the earlier plugin back.
    const unrolled = fixture("older-release-rollback-fails-after-its-client-step"); client(["plugin", "install", unrolled.original]);
    const unrolledFirst = state(); run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    fs.writeFileSync(path.join(unrolled.home, "break-ledger-then-fail-restore"), "fixture");
    assert.match(run(cli, ["rollback"], false).stderr, /Rollback activation failed.*client registry recovery needs attention: Antigravity: agy plugin install/s);
    fs.rmSync(path.join(unrolled.home, "partial-restore"));
    assert(ledger(unrolled).clients.antigravity.uncertain, "a rollback that could not put COM8's copy back did not record it");
    assert.deepEqual(Object.keys(state().files), [".antigravity-plugin/plugin.json"], "the fixture did not leave a part of COM8's copy");
    run(cli, flags); assert(!ledger(unrolled).clients.antigravity.uncertain);
    run(cli, ["uninstall", "--antigravity"]); assert.deepEqual(state(), unrolledFirst); assert(!ledger(unrolled).clients.antigravity);
    assert.deepEqual(kept(), []);
    // The folder of kept copies has become a symbolic link: the client is not changed, the registration ends, and the
    // message says how to remove COM8's copy.
    const linkedBackups = fixture("older-release-kept-copies-linked"); client(["plugin", "install", linkedBackups.original]);
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags); const stillCom8s = state();
    const movedBackups = path.join(linkedBackups.home, "kept-elsewhere"); fs.renameSync(keptDir(), movedBackups); fs.symlinkSync(movedBackups, keptDir());
    assert.match(run(cli, ["rollback"]).stdout, /its plugin could not be changed \(Refusing symlinked managed path.*\. The registration ends if the rollback completes; if COM8's plugin is then still installed there, remove it with: agy plugin uninstall communicate/);
    assert.deepEqual(state(), stillCom8s); assert(!ledger(linkedBackups).clients.antigravity);
    // The same with a ledger that cannot be written: the rollback stops on it, and the client's enablement is not changed.
    const backLeaveBlocked = fixture("older-release-earlier-plugin-back-ledger-unwritable"); client(["plugin", "install", backLeaveBlocked.original]);
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    client(["plugin", "install", ledger(backLeaveBlocked).clients.antigravity.original.kept]); client(["plugin", "disable", NAME]); const backBlockedState = state();
    const blLedger = path.join(process.env.COMMUNICATE_DATA, "install.json"); fs.renameSync(blLedger, blLedger + ".held"); fs.symlinkSync(blLedger + ".held", blLedger);
    const backBlockedRun = run(cli, ["rollback"], false); assert.match(backBlockedRun.stderr, /Rollback activation failed/);
    assert.doesNotMatch(backBlockedRun.stdout, /rollback ends/, "a rollback that failed said that it ended the registration");
    assert(ledger(backLeaveBlocked).clients.antigravity, "a rollback that failed ended the registration");
    assert.deepEqual(state(), backBlockedState, "a rollback changed the client's enablement although it could not write its ledger");
    const backLeave = fixture("older-release-earlier-plugin-back"); client(["plugin", "install", backLeave.original]); const backFirst = state();
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    client(["plugin", "install", ledger(backLeave).clients.antigravity.original.kept]); client(["plugin", "disable", NAME]);
    assert.match(run(cli, ["rollback"]).stdout, /the plugin that was there before setup is already back, and it was enabled as it was before setup/);
    assert.deepEqual(state(), backFirst); assert(!ledger(backLeave).clients.antigravity); assert.deepEqual(kept(), []);
    const lostLeave = fixture("older-release-earlier-copy-gone"); client(["plugin", "install", lostLeave.original]);
    run(olderArtifact2(), ["setup", "--no-clients", "--no-service"]); run(cli, flags);
    fs.rmSync(ledger(lostLeave).clients.antigravity.original.kept, { recursive: true });
    const lostSaid = run(cli, ["rollback"]).stdout;
    assert.match(lostSaid, /holds no communicate plugin\. The plugin that was there before setup could not be put back: its copy at .* is gone/);
    assert.doesNotMatch(lostSaid, /was put back/); assert.equal(state().installed, false); assert(!ledger(lostLeave).clients.antigravity);
    const mixed = fixture("no-clients-with-a-client");
    assert.match(run(cli, ["setup", "--no-clients", "--antigravity"], false).stderr, /--no-clients cannot be combined/);
  }
  console.log(`PASS (${real ? "actual Antigravity CLI in a throwaway home" : "isolated fake client"}): original plugin and enablement restored, upgrade/rollback lineage, owned copy follows updates, changed-user-state kept, plugins with links${real ? "" : ", dry run, failed activation and restore, uncertain state recovered, absent client and symlinked store"}`);
} finally { process.env = originalEnv; fs.rmSync(temp, { recursive: true, force: true }); }
