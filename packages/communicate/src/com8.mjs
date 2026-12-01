#!/usr/bin/env node
// COM8's package entry point. Runtime behavior stays in the shared CLI kernel.
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { pkgDir, com8Cli, packageVersion } from "./paths.mjs";
import { dispatchActive, lifecycleArgs, versionReport } from "./runtime-selection.mjs";

const [command = "help", ...given] = process.argv.slice(2);
const lifecycle = ["setup", "update", "uninstall", "rollback", "doctor"].includes(command);
// version names the active release and, when it differs, this launcher, so it is answered here.
const local = lifecycle || command === "version" || command === "--version" || command === "upgrade";
try {
  // upgrade picks the newest upgrade code itself (see upgrade.mjs), so an older
  // active release never receives it blindly and a newer one is preferred.
  const args = lifecycle ? lifecycleArgs("com8.mjs", command, given) : given;
  if (args === null || (!local && dispatchActive("com8.mjs", [command, ...args]))) {
    // The selected release supplied the result and exit status.
  } else {
  switch (command) {
    case "setup": {
      const onboarding = await import("./onboarding.mjs");
      if (onboarding.shouldGuide(args)) {
        const result = await onboarding.runOnboarding(args);
        if (result.status === "cancelled") { console.log("Setup cancelled."); process.exitCode = 130; }
      }
      else await (await import("./setup.mjs")).runSetup(args, { narratePlan: args.length === 0 });
      break;
    }
    case "update":
      await (await import("./setup.mjs")).runSetup(args, { update: true });
      break;
    case "uninstall":
      await (await import("./setup.mjs")).runSetup(["--uninstall", ...args]);
      break;
    case "rollback":
      await (await import("./setup.mjs")).runRollback(args);
      break;
    case "upgrade":
      await (await import("./upgrade.mjs")).runUpgrade(args);
      break;
    case "doctor":
      await (await import("./setup.mjs")).runDoctor(args);
      break;
    case "serve":
      await (await import("./serve.mjs")).runServe(args);
      break;
    case "version": case "--version": {
      const describe = (dir) => {
        const manifest = path.join(dir, "vendor", "release.json");
        const source = existsSync(manifest) ? JSON.parse(readFileSync(manifest, "utf8")).source : null;
        const version = JSON.parse(readFileSync(path.join(dir, "package.json"), "utf8")).version;
        return `COM8 ${version}${source ? ` (${source.commit}${source.dirty ? ", modified checkout" : ""})`
          : path.resolve(dir) === path.resolve(pkgDir) ? " (source checkout)" : " (no release manifest)"}`;
      };
      const { line, note } = versionReport("com8.mjs", "COM8", describe);
      console.log(line);
      if (note) console.error(`note: ${note}`);
      break;
    }
    default: {
      if (!existsSync(com8Cli)) throw new Error("COM8 payload missing; rebuild or reinstall the release artifact");
      const result = spawnSync(com8Cli, [command, ...args], { stdio: "inherit" });
      if (result.error) throw result.error;
      process.exitCode = result.status ?? 1;
    }
  }
  }
} catch (error) {
  console.error(`com8: ${error.message}`);
  process.exitCode = 1;
}
