#!/usr/bin/env node
// The service PATH and the programs it lets the daemon run. Real temporary
// folders and files stand in for tool directories; the account check runs on
// real folders. No service manager, daemon or real home is used.
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import * as lifecycle from "../src/lifecycle.mjs";

function scratch() {
  const root = fs.mkdtempSync("/tmp/com8-sp-");
  const dir = (name, mode = 0o755) => { const p = path.join(root, name); fs.mkdirSync(p, { recursive: true }); fs.chmodSync(p, mode); return p; };
  const tool = (folder, name, body = "#!/bin/sh\nexit 0\n") => { const p = path.join(folder, name); fs.writeFileSync(p, body, { mode: 0o755 }); return p; };
  return { root, dir, tool, done: () => fs.rmSync(root, { recursive: true, force: true }) };
}
function withPath(entries, fn) {
  const prior = process.env.PATH;
  process.env.PATH = entries.join(path.delimiter);
  try { return fn(); } finally { process.env.PATH = prior; }
}

test("a folder that only has the tool's name is not the tool", () => {
  const s = scratch();
  try {
    const decoy = s.dir("checkout"); fs.mkdirSync(path.join(decoy, "node"));
    const real = s.dir("bin"); const node = s.tool(real, "node");
    assert.equal(withPath([decoy, real], () => lifecycle.executable("node")), node);
    assert.equal(withPath([decoy], () => lifecycle.executable("node")), null);
  } finally { s.done(); }
});
