#!/usr/bin/env node
// @aadarwal/communicate — node verbs (setup/doctor/serve/version) + bash passthrough.
import { spawnSync } from "node:child_process";
import { readFileSync, existsSync } from "node:fs";
import path from "node:path";
import { pkgDir, communicateCli } from "./paths.mjs";
import { dispatchActive, lifecycleArgs, versionReport } from "./runtime-selection.mjs";

const [cmd, ...given] = process.argv.slice(2);
const lifecycle = ["setup", "update", "uninstall", "rollback", "doctor"].includes(cmd);
// version names the active release and, when it differs, this launcher, so it is answered here.
const local = lifecycle || cmd === "version" || cmd === "--version";

const describe = (dir) => {
  const v = JSON.parse(readFileSync(path.join(dir, "package.json"), "utf8")).version;
  const vp = path.join(dir, "vendor", "VERSION");
  const stamp = existsSync(vp) ? readFileSync(vp, "utf8").trim() : "unvendored";
  return `@aadarwal/communicate ${v} (payload ${stamp})`;
};
const version = () => {
  const { line, note } = versionReport("cli.mjs", "@aadarwal/communicate", describe);
  console.log(line);
  if (note) console.error(`note: ${note}`);
};

try {
const rest = lifecycle ? lifecycleArgs("cli.mjs", cmd, given) : given;
if (rest === null || (!local && dispatchActive("cli.mjs", process.argv.slice(2)))) {
  // The selected release supplied the result and exit status.
} else switch (cmd) {
  case undefined:
  case "help":
  case "--help":
    version();
    console.log("verbs: setup/update [--claude|--codex|--antigravity|--no-clients] [--service|--no-service] [--dry-run] | rollback | uninstall [--purge] | doctor | serve | version");
    console.log("       setup/update --service [--service-inherit=NAME] [--service-new-path] [--service-domain=gui|user|auto]");
    console.log("       setup --guided | setup --install-missing [--claude|--codex|--no-clients] [--terminal] [--mesh] [--ghostty] [--yes] [--dry-run]");
    console.log("       setup [--claude|--codex|--no-clients] [--bus=local|HTTPS_ORIGIN | --bus-invite-file=ABS_PRIVATE_FILE] [--yes] [--dry-run]");
    console.log("       any communicate CLI verb (bus ..., agents, route, send, codex ..., claude ..., wake ...)");
    break;
  case "version":
  case "--version":
    version();
    break;
  case "setup": {
    const onboarding = await import("./onboarding.mjs");
    if (onboarding.shouldGuide(rest)) {
      const result = await onboarding.runOnboarding(rest);
      if (result.status === "cancelled") { console.log("Setup cancelled."); process.exitCode = 130; }
    }
    else await (await import("./setup.mjs")).runSetup(rest, { narratePlan: rest.length === 0 });
    break;
  }
  case "update":
    await (await import("./setup.mjs")).runSetup(rest, { update: true });
    break;
  case "uninstall":
    await (await import("./setup.mjs")).runSetup(["--uninstall", ...rest]);
    break;
  case "rollback":
    await (await import("./setup.mjs")).runRollback(rest);
    break;
  case "doctor":
    await (await import("./setup.mjs")).runDoctor(rest);
    break;
  case "serve":
    await (await import("./serve.mjs")).runServe(rest);
    break;
  default: {
    if (!existsSync(communicateCli)) {
      console.error("communicate: payload missing — reinstall @aadarwal/communicate (or run: npm run vendor)");
      process.exit(127);
    }
    const r = spawnSync(communicateCli, [cmd, ...rest], { stdio: "inherit" });
    process.exit(r.status ?? 1);
  }
}
} catch (error) {
  console.error(`communicate: ${error.message}`);
  process.exitCode = 1;
}
