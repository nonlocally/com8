#!/usr/bin/env node
// The settings module starts `codex app-server` for Codex's config API. A caller that replaces process.env, as the
// installer's own tests do, must have that environment reach the client: some Node versions give a child started
// without `env` the process's real environment instead. The module runs here in a process of its own whose real
// environment points at one stand-in client (A); process.env is replaced there with one that points at another (B),
// and B must be the one that answers. Neither stand-in is the real client, and the real home is in neither
// environment, so the real client cannot be reached even when this test fails.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const pkg = path.resolve(fileURLToPath(new URL("..", import.meta.url)));
const settings = path.join(pkg, "src/codex-settings.mjs");
const temp = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), "com8-codex-env-"));
// A stand-in for `codex app-server`: it writes down which stand-in it is and the environment it was given, then
// answers the config API with one user layer for its own CODEX_HOME.
const standIn = (label) => `#!/usr/bin/env node
const fs=require('node:fs'),path=require('node:path'),readline=require('node:readline');
fs.writeFileSync(path.join(process.env.HOME,'seen.json'),JSON.stringify({label:${JSON.stringify(label)},home:process.env.HOME,codexHome:process.env.CODEX_HOME,args:process.argv.slice(2)}));
if(process.argv[2]!=='app-server')process.exit(7);
readline.createInterface({input:process.stdin}).on('line',(line)=>{const q=JSON.parse(line);
 if(q.method==='initialize')console.log(JSON.stringify({id:q.id,result:{}}));
 else if(q.method==='config/read')console.log(JSON.stringify({id:q.id,result:{layers:[{name:{type:'user',file:path.join(process.env.CODEX_HOME,'config.toml')},version:'1',config:{plugins:{}}}]}}));
 else console.log(JSON.stringify({id:q.id,error:{code:-32601,message:'not in this stand-in'}}));
});
`;
function client(label) {
  const dir = path.join(temp, label);
  fs.mkdirSync(path.join(dir, "bin"), { recursive: true });
  fs.mkdirSync(path.join(dir, ".codex"), { mode: 0o700 });
  fs.writeFileSync(path.join(dir, "bin/codex"), standIn(label), { mode: 0o755 });
  return dir;
}
const seen = (dir) => fs.existsSync(path.join(dir, "seen.json")) ? JSON.parse(fs.readFileSync(path.join(dir, "seen.json"))) : null;

try {
  // Only node and the system's own tools besides a stand-in: no other codex on any PATH used here.
  const tools = path.join(temp, "tools"); fs.mkdirSync(tools); fs.symlinkSync(process.execPath, path.join(tools, "node"));
  const env = (dir) => ({ HOME: dir, CODEX_HOME: path.join(dir, ".codex"), PATH: [path.join(dir, "bin"), tools, "/usr/bin", "/bin"].join(path.delimiter) });
  const a = client("A"), b = client("B");
  const inside = `
    process.env = ${JSON.stringify(env(b))};
    const { readCodexSettings } = await import(${JSON.stringify(settings)});
    console.log(JSON.stringify(await readCodexSettings()));`;
  const result = spawnSync(process.execPath, ["--input-type=module", "-e", inside], { env: env(a), encoding: "utf8", timeout: 60000 });
  assert.equal(seen(a), null, "the client was started with the process's real environment, not the one its caller set: " + JSON.stringify(seen(a)));
  assert.deepEqual(seen(b), { label: "B", home: b, codexHome: path.join(b, ".codex"), args: ["app-server"] }, result.stdout + result.stderr);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  console.log("PASS: the Codex config API is started with the environment its caller set");
} finally { fs.rmSync(temp, { recursive: true, force: true }); }
