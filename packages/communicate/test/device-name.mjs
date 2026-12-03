#!/usr/bin/env node
// The installer's device name comes from the one shared resolver: an explicit COM8_SELF wins, an installed service's
// recorded name is kept (even a DHCP-looking hostname), and a new installation gets the kernel's neutral default, the
// same name a plain `com8 start` takes. Only the service preview runs (dry): no service manager, daemon, client or
// real home is used.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { installService, serviceDefinition } from "../src/lifecycle.mjs";

const pkg = path.resolve(fileURLToPath(new URL("..", import.meta.url)));
const checkout = path.resolve(pkg, "../..");
const kernel = process.env.COM8_KERNEL_DIR ? path.join(process.env.COM8_KERNEL_DIR, "com8.py") : path.join(checkout, "lib/com8.py");
const temp = fs.mkdtempSync(path.join(os.tmpdir(), "com8-device-name-"));
const priorEnv = { ...process.env };
try {
  for (const key of ["COM8_SELF", "COM8_SOCK", "COM8_SOCK_DIR", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR",
    "CLAUDE_CODE_MESSAGING_SOCKET"]) delete process.env[key];
  Object.assign(process.env, { HOME: path.join(temp, "home"), COMMUNICATE_DATA: path.join(temp, "data"),
    COMM_STATE: path.join(temp, "state"), CLAUDE_CONFIG_DIR: path.join(temp, "claude"), PYTHONDONTWRITEBYTECODE: "1" });
  fs.mkdirSync(process.env.HOME, { recursive: true });
  // Its own launchctl and systemctl first on PATH: the service preview asks launchd which domains exist, and the
  // machine's service manager must never be reached (each call is written down; only reads are answered).
  const fakeBin = path.join(temp, "bin"), managerCalls = path.join(temp, "manager-calls");
  fs.mkdirSync(fakeBin);
  for (const name of ["launchctl", "systemctl"]) fs.writeFileSync(path.join(fakeBin, name),
    `#!/bin/sh\nprintf '%s\\n' "${name} $*" >> ${JSON.stringify(managerCalls)}\n` +
    `if [ "$1" = print ]; then echo "Could not find service \\"$2\\"" >&2; exit 113; fi\necho "${name}: not in this test" >&2\nexit 1\n`,
    { mode: 0o755 });
  process.env.PATH = fakeBin + path.delimiter + process.env.PATH;

  // The service preview prints its receipt; read the COM8_SELF it would install.
  const preview = async (prior) => {
    const lines = [], log = console.log;
    console.log = (line) => lines.push(String(line));
    try { await installService(true, undefined, prior); } finally { console.log = log; }
    const receipt = lines.find((line) => line.startsWith("[dry-run] would verify/update service "));
    assert(receipt, "no service preview: " + lines.join("\n"));
    return JSON.parse(receipt.slice("[dry-run] would verify/update service ".length)).environment.COM8_SELF;
  };
  const kernelName = () => {
    const r = spawnSync("python3", ["-B", kernel, "selfname", "--json"], { encoding: "utf8", env: process.env });
    assert.equal(r.status, 0, r.stderr);
    return JSON.parse(r.stdout);
  };

  // A new installation: the kernel's neutral default, never the hostname.
  const fresh = await preview(null);
  assert.match(fresh, /^(mac|linux|device)-[0-9a-f]{10}$/, `new installation got ${fresh}`);
  assert.notEqual(fresh, os.hostname().split(".")[0].toLowerCase());
  assert.deepEqual(kernelName(), { device: fresh, source: "default" }, "the service and com8 start disagree");

  // An upgrade keeps the name the installed service already records (in the ledger), even a DHCP-assigned
  // hostname, and `com8 start` (the kernel) reads the same record, so both give one name.
  const recorded = { environment: { COM8_SELF: "dhcp-pool-10-0-0-7", COMM_STATE: process.env.COMM_STATE, PATH: "/usr/bin:/bin" },
    state: process.env.COMM_STATE };
  fs.mkdirSync(process.env.COMMUNICATE_DATA, { recursive: true });
  fs.writeFileSync(path.join(process.env.COMMUNICATE_DATA, "install.json"), JSON.stringify({ schema: 1, service: recorded }));
  assert.equal(await preview(recorded), "dhcp-pool-10-0-0-7");
  assert.deepEqual(kernelName(), { device: "dhcp-pool-10-0-0-7", source: "service" });
  fs.rmSync(path.join(process.env.COMMUNICATE_DATA, "install.json"));

  // An earlier daemon's name (no service): the kernel resolver keeps it for the service too.
  fs.mkdirSync(path.join(temp, "state/com8"), { recursive: true });
  fs.writeFileSync(path.join(temp, "state/com8/routes.json"), JSON.stringify({ self: { device: "dhcp-pool-9-9-9-9" } }));
  assert.equal(await preview(null), "dhcp-pool-9-9-9-9");

  // An explicit name wins over both.
  fs.writeFileSync(path.join(process.env.COMMUNICATE_DATA, "install.json"), JSON.stringify({ schema: 1, service: recorded }));
  process.env.COM8_SELF = "studio";
  assert.equal(await preview(recorded), "studio");
  delete process.env.COM8_SELF;

  // The address peers dial is separate from the name; a managed service can carry an explicit one.
  process.env.COM8_DIAL_HOST = "studio.example";
  assert.equal(serviceDefinition(process.platform, "/usr/bin/python3", "fixture", { inherit: ["COM8_DIAL_HOST"] })
    .environment.COM8_DIAL_HOST, "studio.example");
  delete process.env.COM8_DIAL_HOST;
  // Only reads reached the service manager stand-ins.
  const asked = fs.existsSync(managerCalls) ? fs.readFileSync(managerCalls, "utf8").trim().split("\n") : [];
  assert(asked.every((line) => /^launchctl print /.test(line)), "the service manager was asked to change something: " + asked.join("; "));
  console.log("device name: ok");
} finally {
  for (const key of Object.keys(process.env)) if (!(key in priorEnv)) delete process.env[key];
  Object.assign(process.env, priorEnv);
  fs.rmSync(temp, { recursive: true, force: true });
}
