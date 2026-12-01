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

// Group names for picking a group this account is in but cannot vouch for.
const groupNames = () => new Map(fs.readFileSync("/etc/group", "utf8").split("\n").map((line) => line.split(":"))
  .filter((f) => f.length > 2 && /^\d+$/.test(f[2])).map((f) => [Number(f[2]), f[0]]));

test("the account check, on real folders: other owners, folders others can write, links and the program file", () => {
  const s = scratch();
  const check = lifecycle.untrustedPath;
  try {
    const own = s.dir("own");
    assert.equal(check(own), null, "this account's own folder (under a sticky /tmp) was refused");
    assert.equal(check("/usr/bin"), null);
    assert.equal(check("/"), null);
    assert.equal(check(path.join(s.root, "missing")), null, "a missing folder runs nothing");
    const open = s.dir("open", 0o777);
    assert.equal(check(open)?.path, fs.realpathSync(open), "a folder anyone can write was trusted");
    assert.match(check(open).why, /other accounts can change it/);
    assert.equal(check(s.dir("sticky", 0o1777))?.path, fs.realpathSync(path.join(s.root, "sticky")), "a sticky folder anyone can add programs to was trusted");
    // A program file others can write, and a link that leads into a folder others can write.
    const loose = s.tool(own, "loose"); fs.chmodSync(loose, 0o777);
    assert.equal(check(loose)?.path, fs.realpathSync(loose));
    const inOpen = s.tool(open, "tmux");
    fs.symlinkSync(inOpen, path.join(own, "tmux"));
    assert.equal(check(path.join(own, "tmux"))?.path, fs.realpathSync(open), "a link was judged by where it sits, not where it leads");
    // A group this account belongs to but cannot vouch for (staff on macOS).
    const names = groupNames(), me = process.env.USER;
    const shared = process.getgroups().find((gid) => gid !== 0 && !["wheel", "admin", "sudo", "root", me].includes(names.get(gid)));
    if (shared !== undefined) {
      const group = s.dir("group", 0o775); fs.chownSync(group, process.getuid(), shared);
      assert.equal(check(group)?.path, fs.realpathSync(group), `a folder group ${names.get(shared) ?? shared} can write was trusted`);
    }
    // Another account's folder above a root-owned one, named directly and through a link (macOS: /private/var/at is daemon's).
    if (fs.existsSync("/private/var/at/tabs") && fs.statSync("/private/var/at").uid !== 0) {
      assert.deepEqual([check("/private/var/at/tabs")?.path, check("/private/var/at/tabs")?.uid], ["/private/var/at", fs.statSync("/private/var/at").uid]);
      fs.symlinkSync("/private/var/at/tabs", path.join(own, "linked"));
      assert.equal(check(path.join(own, "linked"))?.path, "/private/var/at");
    }
  } finally { s.done(); }
});

test("a tool in a folder other accounts can write stays off the service PATH, and setup names it", () => {
  const s = scratch();
  try {
    const open = s.dir("open", 0o777), tmux = s.tool(open, "tmux");
    const result = lifecycle.servicePathEntries("/usr/bin/python3", { platform: "linux", resolve: (tool) => tool === "tmux" ? tmux : null });
    assert(!result.entries.includes(open), "the service PATH names a folder anyone can write");
    assert.deepEqual(result.dropped.map((d) => [d.dir, d.tools]), [[open, ["tmux"]]]);
  } finally { s.done(); }
});
