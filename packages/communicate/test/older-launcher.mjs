#!/usr/bin/env node
// A launcher whose package is older than the active release never acts on that release: setup and update refuse
// unless --allow-downgrade is given, and the active release runs doctor, uninstall and rollback. Setup and doctor name
// an older com8 first on PATH, and HOMI-era leftovers, without running or removing them. Each case has its own
// home; no client, service, bus or model is involved, and nothing outside the temporary folder is read or written.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { fileURLToPath, pathToFileURL } from "node:url";
import { createHash } from "node:crypto";

const pkg = path.resolve(fileURLToPath(new URL("..", import.meta.url)));
const temp = fs.mkdtempSync(path.join(os.tmpdir(), "com8-older-launcher-"));
const OLDER = "99.0.0-fixture", NEWER = "99.1.0-fixture";
// Marks the older package's own lifecycle code: it prints this whenever that code is loaded.
const OLDER_CODE = "older-package-lifecycle-code";
const quote = (s) => /^[A-Za-z0-9_\/.,:=@%+-]+$/.test(s) ? s : `'${s.replaceAll("'", "'\\''")}'`;

// A release artifact like the checkout's package, with its own version and verified manifest.
function artifact(name, version, edit = () => {}) {
  const root = path.join(temp, name);
  fs.mkdirSync(root);
  for (const item of ["src", "vendor", "package.json", "LICENSE"]) fs.cpSync(path.join(pkg, item), path.join(root, item), { recursive: true });
  fs.symlinkSync(path.join(pkg, "node_modules"), path.join(root, "node_modules"));
  const metadata = JSON.parse(fs.readFileSync(path.join(root, "package.json")));
  metadata.version = version;
  fs.writeFileSync(path.join(root, "package.json"), JSON.stringify(metadata));
  for (const kind of [".claude-plugin", ".codex-plugin", ".antigravity-plugin"]) {
    const file = path.join(root, "vendor/plugins/communicate", kind, "plugin.json"), plugin = JSON.parse(fs.readFileSync(file));
    plugin.version = version; fs.writeFileSync(file, JSON.stringify(plugin));
  }
  edit(root);
  const file = path.join(root, "vendor/release.json"), manifest = JSON.parse(fs.readFileSync(file));
  manifest.version = version;
  manifest.source.commit = createHash("sha256").update(version).digest("hex").slice(0, 40);
  manifest.source.dirty = version === NEWER;
  for (const [prefix, rows] of [["vendor", manifest.files], ["", manifest.packageFiles]])
    for (const item of Object.keys(rows)) rows[item] = createHash("sha256").update(fs.readFileSync(path.join(root, prefix, item))).digest("hex");
  fs.writeFileSync(file, JSON.stringify(manifest));
  return root;
}
const older = artifact("older artifact", OLDER, (root) => fs.appendFileSync(path.join(root, "src/setup.mjs"), `\nconsole.error(${JSON.stringify(OLDER_CODE)});\n`));
// The newer package writes down the arguments its setup code is run with, when a case asks (COM8_TEST_ARGV_LOG).
const newer = artifact("newer artifact", NEWER, (root) => fs.appendFileSync(path.join(root, "src/setup.mjs"),
  "\nif (process.env.COM8_TEST_ARGV_LOG) (await import(\"node:fs\")).appendFileSync(process.env.COM8_TEST_ARGV_LOG, JSON.stringify(process.argv.slice(2)) + \"\\n\");\n"));
const tools = path.join(temp, "tools");
fs.mkdirSync(tools);
fs.symlinkSync(process.execPath, path.join(tools, "node"));

let count = 0;
function fixture() {
  const home = path.join(temp, `home ${++count} with spaces`);
  fs.mkdirSync(home, { mode: 0o700 });
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/^(CODEX_|COMM|COM8|ANU|CLAUDE|XDG|OPENAI|HOMI)/.test(key) && !["TMUX", "TMUX_PANE"].includes(key)));
  Object.assign(env, { HOME: home, COMMUNICATE_DATA: path.join(home, ".local/share/communicate"), COMM_STATE: path.join(home, ".local/state/communicate"),
    XDG_CONFIG_HOME: path.join(home, ".config"), CLAUDE_CONFIG_DIR: path.join(home, ".claude"), CODEX_HOME: path.join(home, ".codex"),
    COM8_SOCK_DIR: path.join(home, "sockets"), PATH: [tools, "/usr/bin", "/bin"].join(path.delimiter) });
  const data = env.COMMUNICATE_DATA;
  const run = (file, args, ok = true, extra = {}, timeout = 60000) => {
    const r = spawnSync(process.execPath, [file, ...args], { env: { ...env, ...extra }, encoding: "utf8", timeout });
    assert.equal(r.status === 0, ok, `${path.basename(file)} ${args.join(" ")} exited ${r.status}:\n${r.stdout}\n${r.stderr}`);
    return r;
  };
  const current = () => fs.realpathSync(path.join(data, "current"));
  const ledger = () => fs.readFileSync(path.join(data, "install.json"), "utf8");
  // The older release installed first, then the newer one over it: the newer is active and the older is previous.
  const install = () => {
    run(path.join(older, "src/com8.mjs"), ["setup", "--no-clients", "--no-service"]);
    const first = current();
    run(path.join(newer, "src/com8.mjs"), ["setup", "--no-clients", "--no-service"]);
    assert.notEqual(current(), first, "the newer release did not become active");
    return { olderRelease: first, newerRelease: current() };
  };
  return { home, data, env, run, current, ledger, install, launcher: (name) => path.join(data, "bin", name) };
}
const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const rows = (stdout, label) => stdout.split("\n").filter((line) => line.trimStart().startsWith(label + " ")).map((line) => line.trim().slice(label.length).trim());

// A Homebrew keg of an older COM8 and the HOMI-era leftovers seen on a shared Mac. Running the keg's launcher would
// leave a marker; nothing here may be run, changed or removed.
function shadowedHome(f) {
  const keg = path.join(f.home, "brew/Cellar/com8/0.6.0");
  fs.mkdirSync(path.join(keg, "libexec"), { recursive: true });
  fs.mkdirSync(path.join(keg, "bin"));
  fs.mkdirSync(path.join(f.home, "brew/bin"));
  fs.writeFileSync(path.join(keg, "libexec/package.json"), JSON.stringify({ name: "@aadarwal/communicate", version: "0.6.0" }));
  for (const name of ["com8", "communicate"]) {
    fs.writeFileSync(path.join(keg, "bin", name), `#!/bin/sh\ntouch ${quote(path.join(f.home, "brew-launcher-ran"))}\n`, { mode: 0o755 });
    fs.symlinkSync(`../Cellar/com8/0.6.0/bin/${name}`, path.join(f.home, "brew/bin", name));
  }
  const local = path.join(f.home, ".local/bin");
  fs.mkdirSync(local, { recursive: true });
  fs.writeFileSync(path.join(local, "communicate"), '#!/bin/sh\nexec python3 "$HOME/.local/share/homi/daemon/current/homi.py" call "$@"\n', { mode: 0o755 });
  fs.symlinkSync("../lib/node_modules/@aadarwal/homi/dist/cli.js", path.join(local, "homi"));
  fs.mkdirSync(path.join(f.home, ".local/share/homi/daemon"), { recursive: true });
  fs.mkdirSync(path.join(f.env.COMM_STATE, "homi"), { recursive: true });
  fs.writeFileSync(path.join(f.env.COMM_STATE, "homi/identities.json"), "{}\n");
  const unit = process.platform === "darwin"
    ? [path.join(f.home, "Library/LaunchAgents"), "com.communicate.homi.plist", "<plist><dict><key>Label</key><string>com.communicate.homi</string><key>RunAtLoad</key><true/><key>KeepAlive</key><true/></dict></plist>\n"]
    : [path.join(f.home, ".config/systemd/user"), "communicate-homi.service", "[Service]\nExecStart=/bin/true\n[Install]\nWantedBy=default.target\n"];
  fs.mkdirSync(unit[0], { recursive: true });
  fs.writeFileSync(path.join(unit[0], unit[1]), unit[2]);
  const snapshot = () => Object.fromEntries([path.join(local, "communicate"), path.join(local, "homi"), path.join(unit[0], unit[1]),
    path.join(f.env.COMM_STATE, "homi/identities.json"), path.join(f.home, ".local/share/homi/daemon"), path.join(keg, "bin/com8")]
    .map((file) => [file, fs.lstatSync(file).isSymbolicLink() ? "-> " + fs.readlinkSync(file) : fs.statSync(file).isDirectory() ? "dir" : fs.readFileSync(file, "utf8")]));
  // ~/.local/bin first, as on that Mac, then the older keg, then node.
  const PATH = [local, path.join(f.home, "brew/bin"), tools, "/usr/bin", "/bin"].join(path.delimiter);
  return { keg, local, unit: path.join(unit[0], unit[1]), snapshot, PATH };
}

const cases = {
  "setup and update from an older package refuse and change nothing"() {
    const f = fixture(), { newerRelease } = f.install(), before = f.ledger();
    for (const [entry, name] of [["com8.mjs", "com8"], ["cli.mjs", "communicate"]])
      for (const command of ["setup", "update"]) {
        const r = f.run(path.join(older, "src", entry), [command, "--no-clients", "--no-service"], false);
        for (const text of [`refusing to ${command} with COM8 ${OLDER}`, `the active release is COM8 ${NEWER}`,
          `\n  ${quote(f.launcher(name))} ${command} --no-clients --no-service\n`, `${quote(f.launcher(name))} rollback`, "add --allow-downgrade"])
          assert(r.stderr.includes(text), `${name} ${command}: refusal lacks ${JSON.stringify(text)}:\n${r.stderr}`);
        assert(!r.stderr.includes(OLDER_CODE), `${name} ${command}: the older package's lifecycle code ran`);
        assert.equal(f.current(), newerRelease, `${name} ${command}: the active release changed`);
        assert.equal(f.ledger(), before, `${name} ${command}: the installation record changed`);
      }
    const dry = f.run(path.join(older, "src/com8.mjs"), ["setup", "--no-clients", "--dry-run"], false);
    assert(!dry.stdout.includes("[dry-run]") && dry.stderr.includes("refusing to setup"), "a dry run previewed the downgrade instead of refusing");
  },
  "help for setup and update from an older package is answered by the active release, which is handed only the help request"() {
    const f = fixture(), { newerRelease } = f.install();
    // Every file under the data root and the state, with its size and modification time.
    const listing = () => {
      const lines = [];
      const walk = (dir) => {
        if (!fs.existsSync(dir)) return;
        for (const name of fs.readdirSync(dir).sort()) {
          const file = path.join(dir, name), stat = fs.lstatSync(file);
          lines.push(`${file} ${stat.isSymbolicLink() ? "-> " + fs.readlinkSync(file) : stat.size} ${stat.mtimeMs}`);
          if (stat.isDirectory()) walk(file);
        }
      };
      walk(f.data); walk(f.env.COMM_STATE);
      return lines.join("\n");
    };
    const argvLog = path.join(f.home, "argv.log"), before = listing();
    for (const [entry, name] of [["com8.mjs", "com8"], ["cli.mjs", "communicate"]])
      for (const args of [["setup", "--help"], ["setup", "-h"], ["update", "--help"]]) {
        const r = f.run(path.join(older, "src", entry), args, true, { COM8_TEST_ARGV_LOG: argvLog });
        assert(r.stdout.includes("Usage: com8 setup"), `${name} ${args.join(" ")}: no help:\n${r.stdout}\n${r.stderr}`);
        assert(r.stderr.includes(`this launcher is COM8 ${OLDER}; the active release COM8 ${NEWER} runs ${args[0]} instead: ${quote(f.launcher(name))}`), r.stderr);
        assert(!r.stderr.includes(OLDER_CODE), `${name} ${args.join(" ")}: the older package's lifecycle code ran`);
      }
    // Whatever else is on the line, the active release is handed only the help request.
    f.run(path.join(older, "src/com8.mjs"), ["setup", "--yes", "--no-clients", "--no-service", "--help"], true, { COM8_TEST_ARGV_LOG: argvLog });
    assert.deepEqual(fs.readFileSync(argvLog, "utf8").trim().split("\n").map((line) => JSON.parse(line)),
      [["setup", "--help"], ["setup", "--help"], ["update", "--help"], ["setup", "--help"], ["setup", "--help"], ["update", "--help"], ["setup", "--help"]]);
    fs.rmSync(argvLog);
    assert.equal(listing(), before, "a help request changed the data root or the state");
    assert.equal(f.current(), newerRelease);
    // Plain setup from the older package is still refused, with the same message.
    const r = f.run(path.join(older, "src/com8.mjs"), ["setup", "--no-clients", "--no-service"], false);
    assert(r.stderr.includes(`refusing to setup with COM8 ${OLDER}`) && r.stderr.includes("add --allow-downgrade"), r.stderr);
  },
  "--allow-downgrade installs the older package; the same and a newer version proceed as before"() {
    const f = fixture(), { olderRelease, newerRelease } = f.install();
    f.run(path.join(older, "src/com8.mjs"), ["setup", "--allow-downgrade", "--no-clients", "--no-service"]);
    assert.equal(f.current(), olderRelease, "--allow-downgrade did not install the older package");
    assert.equal(fs.realpathSync(JSON.parse(f.ledger()).previous), newerRelease, "the replaced newer release is not retained as previous");
    f.run(path.join(older, "src/com8.mjs"), ["update", "--no-clients", "--no-service"]);
    assert.equal(f.current(), olderRelease, "a same-version update changed the release");
    f.run(path.join(newer, "src/cli.mjs"), ["update", "--no-clients", "--no-service"]);
    assert.equal(f.current(), newerRelease, "a newer package's update did not activate it");
  },
  "doctor from an older package is run by the active release"() {
    const f = fixture(), { newerRelease } = f.install();
    for (const [entry, name] of [["com8.mjs", "com8"], ["cli.mjs", "communicate"]]) {
      const r = f.run(path.join(older, "src", entry), ["doctor"]);
      assert(!r.stderr.includes(OLDER_CODE), `${name} doctor: the older package's lifecycle code ran`);
      assert(r.stderr.includes(`this launcher is COM8 ${OLDER}; the active release COM8 ${NEWER} runs doctor instead: ${quote(f.launcher(name))}`), r.stderr);
      assert.equal(rows(r.stdout, "package version")[0], NEWER, r.stdout);
      assert.equal(rows(r.stdout, "invoked package")[0].replace(/\/$/, ""), newerRelease, r.stdout);
    }
  },
  "rollback from an older package is run by the active release and records the restored source"() {
    const f = fixture(), { olderRelease, newerRelease } = f.install(), before = f.ledger();
    const source = () => JSON.parse(fs.readFileSync(path.join(f.current(), "vendor/release.json"))).source;
    assert.deepEqual(JSON.parse(before).source, source());
    f.run(path.join(older, "src/com8.mjs"), ["rollback", "--dry-run"]);
    assert.equal(f.ledger(), before);
    const r = f.run(path.join(older, "src/com8.mjs"), ["rollback"]);
    assert(!r.stderr.includes(OLDER_CODE), "the older package's own rollback ran");
    assert(r.stderr.includes(`the active release COM8 ${NEWER} runs rollback instead`), r.stderr);
    assert.equal(f.current(), olderRelease, "rollback did not return to the previous release");
    assert.deepEqual(JSON.parse(f.ledger()).source, source());
    f.run(path.join(newer, "src/com8.mjs"), ["rollback"]);
    assert.equal(f.current(), newerRelease);
    assert.deepEqual(JSON.parse(f.ledger()).source, source());
  },
  "a malformed release manifest stops rollback before the switch"() {
    const f = fixture(), { olderRelease, newerRelease } = f.install(), before = f.ledger();
    fs.writeFileSync(path.join(olderRelease, "vendor/release.json"), "{");
    f.run(path.join(newer, "src/com8.mjs"), ["rollback"], false);
    assert.equal(f.current(), newerRelease);
    assert.equal(f.ledger(), before);
  },
  "a legacy rollback clears the source until the combined release returns"() {
    const f = fixture(), { olderRelease } = f.install(), before = f.ledger();
    const cli = path.join(newer, "src/com8.mjs");
    // Stand in for a retained Communicate package from before release manifests.
    fs.writeFileSync(path.join(olderRelease, "package.json"), JSON.stringify({ name: "@aadarwal/communicate", version: "0.2.0" }));
    fs.rmSync(path.join(olderRelease, "vendor/release.json"));
    f.run(cli, ["rollback"]);
    assert.equal(f.current(), olderRelease);
    assert(!Object.hasOwn(JSON.parse(f.ledger()), "source"));
    f.run(cli, ["rollback"]);
    assert.deepEqual(JSON.parse(f.ledger()).source, JSON.parse(before).source);
  },
  "purge clears the source with the retained release"() {
    const f = fixture();
    f.install();
    f.run(path.join(newer, "src/com8.mjs"), ["uninstall", "--no-clients", "--no-service", "--purge"]);
    assert.equal(JSON.parse(f.ledger()).current, null);
    assert(!Object.hasOwn(JSON.parse(f.ledger()), "source"));
  },
  "uninstall from an older package is run by the active release"() {
    const f = fixture();
    f.install();
    const before = JSON.parse(f.ledger());
    const r = f.run(path.join(older, "src/cli.mjs"), ["uninstall", "--no-clients"]);
    assert.deepEqual(JSON.parse(f.ledger()).source, before.source);
    assert(!r.stderr.includes(OLDER_CODE), "the older package's own uninstall ran");
    assert(r.stderr.includes(`the active release COM8 ${NEWER} runs uninstall instead`), r.stderr);
    assert(!fs.existsSync(f.launcher("com8")) && !fs.existsSync(f.launcher("communicate")), "uninstall left its executable links");
  },
  "doctor names an older com8 first on PATH and the fix, and runs none of it"() {
    const f = fixture();
    f.install();
    const s = shadowedHome(f), own = quote(f.launcher("com8"));
    const r = f.run(f.launcher("com8"), ["doctor"], true, { PATH: s.PATH });
    const [release] = rows(r.stdout, "com8 on PATH release"), [warning] = rows(r.stdout, "com8 on PATH warning");
    assert.match(release || "", new RegExp(`brew/bin/com8 is COM8 0\\.6\\.0 \\(.*libexec\\): OLDER than the active release COM8 ${NEWER.replaceAll(".", "\\.")}`), r.stdout);
    assert(warning?.includes(`Until that copy is upgraded or removed from PATH, run setup, update, uninstall, rollback and doctor by the full path of the active release's launcher: ${own}`), r.stdout);
    const fixes = rows(r.stdout, "com8 on PATH fix").join("\n");
    assert(fixes.includes("brew upgrade nonlocally/tap/com8"), r.stdout);
    assert(fixes.includes('add this line to your shell startup file: export PATH="$HOME/.local/share/communicate/bin:$PATH"'), r.stdout);
    // ~/.local/bin is the user's own and comes before the keg: a link there is offered, never made.
    assert.equal(rows(r.stdout, "com8 on PATH link")[0], `or link it from ${s.local}, which comes earlier on PATH: ln -s ${own} ${quote(path.join(s.local, "com8"))}`, r.stdout);
    assert(!fs.existsSync(path.join(s.local, "com8")), "doctor created a link");
    assert.match(rows(r.stdout, "communicate on PATH release")[0] || "", /\.local\/bin\/communicate is a HOMI-era shim, not a COM8 launcher/, r.stdout);
    assert(!fs.existsSync(path.join(f.home, "brew-launcher-ran")), "doctor ran another launcher");
    // With the keg first, no directory of the user's own comes before it: no link is offered.
    const kegFirst = f.run(f.launcher("com8"), ["doctor"], true, { PATH: [path.join(f.home, "brew/bin"), s.PATH].join(path.delimiter) });
    assert(rows(kegFirst.stdout, "com8 on PATH warning").length && !rows(kegFirst.stdout, "com8 on PATH link").length, kegFirst.stdout);
    // An older copy from 0.7.1 on refuses by itself, and doctor says so, with the same full-path rule.
    const guarded = path.join(f.home, "guarded bin");
    fs.mkdirSync(guarded);
    fs.chmodSync(path.join(older, "src/com8.mjs"), 0o755);
    fs.symlinkSync(path.join(older, "src/com8.mjs"), path.join(guarded, "com8"));
    const refusing = f.run(f.launcher("com8"), ["doctor"], true, { PATH: [guarded, s.PATH].join(path.delimiter) });
    assert(rows(refusing.stdout, "com8 on PATH warning")[0]?.startsWith(`its setup and update refuse to install COM8 ${OLDER} over ${NEWER}, but launchers before 0.7.1 do not. ` +
      `Until that copy is upgraded or removed from PATH, run setup, update, uninstall, rollback and doctor by the full path of the active release's launcher: ${own}`), refusing.stdout);
    // The active release's own launcher first on PATH: nothing to report about com8.
    const clean = f.run(f.launcher("com8"), ["doctor"], true, { PATH: [path.join(f.data, "bin"), s.PATH].join(path.delimiter) });
    assert(!/com8 on PATH (release|warning|fix|link)/.test(clean.stdout), clean.stdout);
  },
  "doctor lists HOMI-era leftovers with the steps to remove them by hand, and leaves them in place"() {
    const f = fixture();
    f.install();
    const s = shadowedHome(f), before = s.snapshot();
    // A HOMI link in COM8's own bin that a 0.5 setup recorded in the ledger: uninstall removes it too.
    const recorded = path.join(f.data, "bin/homi"), record = JSON.parse(f.ledger());
    fs.symlinkSync("../current/src/homi.mjs", recorded);
    record.links[recorded] = "../current/src/homi.mjs";
    fs.writeFileSync(path.join(f.data, "install.json"), JSON.stringify(record));
    const r = f.run(f.launcher("com8"), ["doctor"], true, { PATH: [tools, "/usr/bin", "/bin"].join(path.delimiter) });
    const commands = rows(r.stdout, "HOMI command").join("\n");
    assert(commands.includes(`${recorded} -> ../current/src/homi.mjs (broken); com8 uninstall removes it, or remove it by hand: rm ${quote(recorded)}`), r.stdout);
    assert(commands.includes(`${path.join(s.local, "homi")} -> ../lib/node_modules/@aadarwal/homi/dist/cli.js (broken); remove it by hand when unused: rm ${quote(path.join(s.local, "homi"))}`), r.stdout);
    assert(commands.includes(`${path.join(s.local, "communicate")}; remove it by hand when unused: rm ${quote(path.join(s.local, "communicate"))}`), r.stdout);
    const [service] = rows(r.stdout, "HOMI service");
    assert(service?.startsWith(`${s.unit} starts the HOMI daemon at login; remove it by hand: `), r.stdout);
    assert(service.includes(process.platform === "darwin" ? 'launchctl bootout "gui/$(id -u)/"com.communicate.homi;' : "systemctl --user disable --now communicate-homi.service;"), service);
    assert(rows(r.stdout, "HOMI state")[0]?.startsWith(`${path.join(f.env.COMM_STATE, "homi")} holds HOMI identities and saved messages`), r.stdout);
    assert(rows(r.stdout, "HOMI payload")[0]?.startsWith(path.join(f.home, ".local/share/homi")), r.stdout);
    // With ~/.local/bin first on PATH, the HOMI shim is the communicate that runs, and doctor says so.
    const first = f.run(f.launcher("com8"), ["doctor"], true, { PATH: s.PATH });
    assert(rows(first.stdout, "HOMI command").some((row) => row.includes("communicate, the first communicate on PATH")), first.stdout);
    assert.deepEqual(s.snapshot(), before, "doctor changed a HOMI-era leftover");
  },
  "the printed HOMI service removal commands quote the label and the unit name"() {
    const f = fixture();
    f.install();
    const s = shadowedHome(f), name = process.platform === "darwin" ? "com.communicate.homi.$(touch pasted).plist" : "communicate-homi-$(touch pasted).service";
    fs.writeFileSync(path.join(path.dirname(s.unit), name), "\n");
    const r = f.run(f.launcher("com8"), ["doctor"], true, { PATH: s.PATH });
    const step = rows(r.stdout, "HOMI service").find((row) => row.includes("pasted")) || "";
    assert(step.includes(process.platform === "darwin" ? `launchctl bootout "gui/$(id -u)/"'com.communicate.homi.$(touch pasted)';`
      : `systemctl --user disable --now 'communicate-homi-$(touch pasted).service';`), r.stdout);
  },
  "a directory named com8 on PATH is not taken for a launcher"() {
    const f = fixture();
    f.install();
    const s = shadowedHome(f), folder = path.join(f.home, "folder bin");
    // A shell skips a directory; so must doctor, here ahead of the keg (a clone in a PATH directory, or "." on PATH).
    fs.mkdirSync(path.join(folder, "com8"), { recursive: true, mode: 0o755 });
    const r = f.run(f.launcher("com8"), ["doctor"], true, { PATH: [folder, s.PATH].join(path.delimiter) });
    assert.match(rows(r.stdout, "com8 on PATH")[0] || "", /brew\/bin\/com8 -> /, r.stdout);
    assert(!r.stdout.includes(path.join(folder, "com8")), r.stdout);
  },
  "a directory named homi on PATH is not listed as a HOMI command"() {
    const f = fixture();
    f.install();
    const s = shadowedHome(f), folder = path.join(f.home, "folder bin");
    fs.mkdirSync(path.join(folder, "homi"), { recursive: true, mode: 0o755 });
    const r = f.run(f.launcher("com8"), ["doctor"], true, { PATH: [folder, s.PATH].join(path.delimiter) });
    const commands = rows(r.stdout, "HOMI command");
    // The HOMI link in ~/.local/bin is listed, so the listing ran; the directory is not a command.
    assert(commands.some((row) => row.startsWith(`${path.join(s.local, "homi")} -> `)), r.stdout);
    assert(!commands.some((row) => row.startsWith(path.join(folder, "homi"))), r.stdout);
  },
  "a FIFO where a launcher, a package file or a HOMI service is expected is never opened"() {
    const f = fixture();
    f.install();
    const s = shadowedHome(f);
    const mkfifo = (file) => { const r = spawnSync("mkfifo", [file], { encoding: "utf8" }); assert.equal(r.status, 0, r.stderr); fs.chmodSync(file, 0o755); };
    // FIFOs named com8 ahead of the keg, one of them in ~/.local/bin, which doctor also scans for HOMI shims.
    const pipes = path.join(f.home, "pipe bin");
    fs.mkdirSync(pipes);
    mkfifo(path.join(pipes, "com8"));
    mkfifo(path.join(s.local, "com8"));
    // A launcher whose package.json is a FIFO, and a HOMI login service that is a FIFO.
    const piped = path.join(f.home, "piped package");
    fs.mkdirSync(path.join(piped, "bin"), { recursive: true });
    fs.writeFileSync(path.join(piped, "bin/communicate"), "#!/bin/sh\n", { mode: 0o755 });
    mkfifo(path.join(piped, "package.json"));
    const unit = path.join(path.dirname(s.unit), process.platform === "darwin" ? "com.communicate.homi.piped.plist" : "communicate-homi-piped.service");
    mkfifo(unit);
    const r = f.run(f.launcher("com8"), ["doctor"], true, { PATH: [pipes, path.join(piped, "bin"), s.PATH].join(path.delimiter) }, 20000);
    assert.match(rows(r.stdout, "com8 on PATH")[0] || "", /brew\/bin\/com8 -> /, r.stdout);
    assert.match(rows(r.stdout, "communicate on PATH release")[0] || "", /piped package\/bin\/communicate is not the active release's launcher; no COM8 package files are beside it$/, r.stdout);
    assert(!rows(r.stdout, "HOMI command").some((row) => /(pipe bin|\.local\/bin)\/com8/.test(row)), r.stdout);
    assert.equal(rows(r.stdout, "HOMI service").find((row) => row.startsWith(unit)), `${unit}; remove it by hand: ` + (process.platform === "darwin"
      ? `launchctl bootout "gui/$(id -u)/"com.communicate.homi.piped; rm ${quote(unit)}` : `systemctl --user disable --now communicate-homi-piped.service; rm ${quote(unit)}; systemctl --user daemon-reload`), r.stdout);
    // The end of setup reads the same places.
    f.run(path.join(newer, "src/com8.mjs"), ["update", "--no-clients", "--no-service"], true, { PATH: [pipes, path.join(piped, "bin"), s.PATH].join(path.delimiter) }, 20000);
  },
  "a refusal when the active release has no entry names this launcher by its full path"() {
    const f = fixture(), { newerRelease } = f.install();
    fs.rmSync(path.join(newerRelease, "src/com8.mjs"));
    const r = f.run(path.join(older, "src/com8.mjs"), ["rollback"], false);
    assert(r.stderr.includes(`${quote(path.join(fs.realpathSync(older), "src/com8.mjs"))} setup --allow-downgrade`), r.stderr);
    assert(!r.stderr.includes("with com8 setup"), r.stderr);
  },
  "setup names an older com8 first on PATH and the HOMI-era leftovers"() {
    const f = fixture();
    f.install();
    const s = shadowedHome(f), before = s.snapshot();
    const r = f.run(path.join(newer, "src/com8.mjs"), ["update", "--no-clients", "--no-service"], true, { PATH: s.PATH });
    for (const text of [`com8 on PATH: ${path.join(f.home, "brew/bin/com8")} is COM8 0.6.0`, `OLDER than the active release COM8 ${NEWER}`,
      `run setup, update, uninstall, rollback and doctor by the full path of the active release's launcher: ${quote(f.launcher("com8"))}`,
      'export PATH="$HOME/.local/share/communicate/bin:$PATH"', "HOMI-era leftovers: 5 found; com8 doctor lists them"])
      assert(r.stdout.includes(text), `setup output lacks ${JSON.stringify(text)}:\n${r.stdout}`);
    assert(!r.stdout.includes("to PATH if needed"), r.stdout);
    assert(!fs.existsSync(path.join(f.home, "brew-launcher-ran")), "setup ran another launcher");
    assert.deepEqual(s.snapshot(), before, "setup changed a HOMI-era leftover");
  },
  "version names the active release and, when it differs, this launcher"() {
    const f = fixture();
    f.install();
    const line = (r) => { assert.equal(r.stdout.trim().split("\n").length, 1, r.stdout); return r.stdout.trim(); };
    const head = `^COM8 ${esc(NEWER)} \\([0-9a-f]+(, modified checkout)?\\)`;
    const own = line(f.run(f.launcher("com8"), ["version"]));
    assert.match(own, new RegExp(head + "$"), "the active release's own launcher changed its version line");
    const guarded = f.run(path.join(older, "src/com8.mjs"), ["version"]);
    assert.match(line(guarded), new RegExp(`${head} \\(active\\) - this launcher is COM8 ${esc(OLDER)} at ${esc(fs.realpathSync(older))}$`));
    assert.equal(guarded.stderr, "", "a launcher that refuses by itself got a note");
    assert.match(line(f.run(path.join(older, "src/cli.mjs"), ["version"])),
      new RegExp(`^@aadarwal/communicate ${esc(NEWER)} \\(payload .+\\) \\(active\\) - this launcher is @aadarwal/communicate ${esc(OLDER)} at `));
    // A launcher from before 0.7.1 hands version to the active release, which reads that launcher from its parent.
    const legacy = path.join(f.home, "old keg 0.6.0");
    fs.mkdirSync(path.join(legacy, "src"), { recursive: true });
    fs.writeFileSync(path.join(legacy, "package.json"), JSON.stringify({ name: "@aadarwal/communicate", version: "0.6.0", type: "module" }));
    fs.writeFileSync(path.join(legacy, "src/com8.mjs"), 'import { spawnSync } from "node:child_process"; import fs from "node:fs"; import path from "node:path";\n' +
      'const active = fs.realpathSync(path.join(process.env.COMMUNICATE_DATA, "current"));\n' +
      'process.exitCode = spawnSync(process.execPath, [path.join(active, "src/com8.mjs"), ...process.argv.slice(2)], { stdio: "inherit" }).status;\n');
    const old = f.run(path.join(legacy, "src/com8.mjs"), ["version"]);
    assert.match(line(old), new RegExp(`${head} \\(active\\) - this launcher is COM8 0\\.6\\.0 at ${esc(fs.realpathSync(legacy))}$`));
    assert(old.stderr.includes(`run them by the full path of the active release's launcher: ${quote(f.launcher("com8"))}`), old.stderr);
    // A new archive before its setup: the active release runs until that setup activates the archive.
    const g = fixture();
    g.run(path.join(older, "src/com8.mjs"), ["setup", "--no-clients", "--no-service"]);
    const fresh = g.run(path.join(newer, "src/com8.mjs"), ["version"]);
    assert.match(line(fresh), new RegExp(`^COM8 ${esc(OLDER)} .*\\(active\\) - this launcher is COM8 ${esc(NEWER)} at `));
    assert(fresh.stderr.includes(`until this launcher's setup or update activates ${NEWER}`), fresh.stderr);
  },
  "doctor reports the shell's PATH that guided setup passes on"() {
    const f = fixture();
    f.install();
    const s = shadowedHome(f), setup = JSON.stringify(pathToFileURL(path.join(pkg, "src/setup.mjs")).href);
    const doctor = (...shell) => spawnSync(process.execPath, ["--input-type=module", "-e",
      `const { runDoctor } = await import(${setup}); await runDoctor([], process.argv[1] ? { shellPath: process.argv[1] } : undefined);`, ...shell],
      { env: { ...f.env, PATH: [tools, "/usr/bin", "/bin"].join(path.delimiter) }, encoding: "utf8", timeout: 60000 });
    const passed = doctor(s.PATH), plain = doctor();
    assert.equal(passed.status, 0, passed.stderr);
    assert.match(rows(passed.stdout, "com8 on PATH")[0] || "", /brew\/bin\/com8 -> /, passed.stdout);
    assert.match(rows(passed.stdout, "com8 on PATH release")[0] || "", /OLDER than the active release/, passed.stdout);
    assert.equal(rows(plain.stdout, "com8 on PATH")[0], "not on PATH", plain.stdout);
  },
  async "versions are ordered as releases, and a launcher's package is read beside it"() {
    const { compareVersions, launcherPackage } = await import(pathToFileURL(path.join(pkg, "src/runtime-selection.mjs")).href);
    for (const [a, b, order] of [["0.6.0", "0.7.0", -1], ["0.7.1", "0.7.0", 1], ["0.7.10", "0.7.9", 1], ["0.7.1-rc.1", "0.7.1", -1],
      ["0.7.1-rc.2", "0.7.1-rc.10", -1], ["0.7.1-alpha", "0.7.1-1", 1], ["1.0.0+build.5", "1.0.0", 0], ["0.7", "0.7.0", null], [undefined, "0.7.0", null]])
      assert.equal(compareVersions(a, b), order, `${a} vs ${b}`);
    const root = path.join(temp, "layouts"), file = (rel, text, mode = 0o644) => {
      fs.mkdirSync(path.dirname(path.join(root, rel)), { recursive: true }); fs.writeFileSync(path.join(root, rel), text, { mode });
    };
    const meta = (name, version) => JSON.stringify({ name, version });
    file("brew/Cellar/com8/0.6.0/libexec/package.json", meta("@aadarwal/communicate", "0.6.0"));
    file("brew/Cellar/com8/0.6.0/bin/com8", "#!/bin/sh\n", 0o755);
    fs.mkdirSync(path.join(root, "brew/bin")); fs.symlinkSync("../Cellar/com8/0.6.0/bin/com8", path.join(root, "brew/bin/com8"));
    file("com8-0.5.1/package.json", meta("@aadarwal/communicate", "0.5.1")); file("com8-0.5.1/bin/com8", "#!/bin/sh\n", 0o755);
    file("release/package.json", meta("@aadarwal/communicate", "0.7.0")); file("release/vendor/bin/com8", "#!/bin/sh\n", 0o755);
    file("npm/@aadarwal/com8/package.json", meta("@aadarwal/com8", "0.6.1")); file("npm/@aadarwal/com8/dist/cli.js", "", 0o755);
    fs.mkdirSync(path.join(root, "npm/.bin")); fs.symlinkSync("../@aadarwal/com8/dist/cli.js", path.join(root, "npm/.bin/com8"));
    file("other/package.json", meta("not-com8", "9.9.9")); file("other/bin/com8", "#!/bin/sh\n", 0o755);
    fs.symlinkSync("nowhere", path.join(root, "broken"));
    const read = (rel) => { const found = launcherPackage(path.join(root, rel)); return found && [found.version, found.dir && path.relative(fs.realpathSync(root), found.dir)]; };
    assert.deepEqual(read("brew/bin/com8"), ["0.6.0", "brew/Cellar/com8/0.6.0/libexec"]);
    assert.deepEqual(read("com8-0.5.1/bin/com8"), ["0.5.1", "com8-0.5.1"]);
    assert.deepEqual(read("release/vendor/bin/com8"), ["0.7.0", "release"]);
    assert.deepEqual(read("npm/.bin/com8"), ["0.6.1", "npm/@aadarwal/com8"]);
    assert.deepEqual(read("other/bin/com8"), [null, null]);
    assert.equal(read("broken"), null);
  },
};

let failed = 0;
try {
  for (const [name, check] of Object.entries(cases)) {
    try { await check(); console.log(`PASS: ${name}`); }
    catch (error) { failed++; console.log(`FAIL: ${name}\n  ${String(error.message).split("\n").slice(0, 12).join("\n  ")}`); }
  }
} finally { fs.rmSync(temp, { recursive: true, force: true }); }
if (failed) { console.log(`older-launcher: ${failed} of ${Object.keys(cases).length} cases failed`); process.exitCode = 1; }
else console.log("PASS: older-launcher — downgrade refusal, hand-off of doctor/uninstall/rollback, both versions in version, stale PATH launcher and HOMI leftovers reported without running or removing them");
