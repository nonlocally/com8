// `com8 upgrade`: move the per-user installation to a published COM8 release.
// It runs only when asked. It fetches over HTTPS from GitHub's release hosts for
// nonlocally/com8, verifies the archive against the release's published SHA-256
// before reading it, extracts it into a private temporary folder, and runs that
// release's own `update`. The checksum proves the archive is intact, not who
// built it; origin rests on TLS to GitHub, as with the Homebrew tap.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import http from "node:http";
import net from "node:net";
import tls from "node:tls";
import zlib from "node:zlib";
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import { pkgDir, packageVersion, isSourceCheckout } from "./paths.mjs";
import { dataRoot, currentLink, ledgerPath, readJson, installLockStatus } from "./lifecycle.mjs";
import { compareVersions as compareReleases, GUARD_SINCE } from "./runtime-selection.mjs";

const REPO = "nonlocally/com8";
const WEB = "https://github.com";
const API = "https://api.github.com";
// GitHub answers a release download on github.com with a redirect to one of
// these asset hosts. No other host is ever contacted.
const ASSET_HOSTS = new Set(["release-assets.githubusercontent.com", "objects.githubusercontent.com"]);
const VERSION = /^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/;
const TIMEOUT_MS = 30_000;
const MAX_ARCHIVE = 256 * 1024 * 1024;
const MAX_UNPACKED = 1024 * 1024 * 1024;
const MAX_SMALL = 1024 * 1024;
const USAGE = `usage: com8 upgrade [--check] [--version X] [--dry-run] [--allow-downgrade] [--reinstall]
                    [--claude|--codex|--antigravity|--no-clients] [--service|--no-service]

Move your per-user COM8 installation to the latest published release (or --version X).
The release archive is downloaded from GitHub and checked against the SHA-256 published
in the same release (this proves the download is intact, not who built it). It is then
extracted into a private temporary folder, and that release's own \`com8 update\` runs.

  --check            report the active, launcher and latest versions; change nothing
  --version X        upgrade to release X instead of the latest
  --dry-run          download and verify, then run the new release's update --dry-run; change nothing
  --allow-downgrade  permit a release older than the active one
  --reinstall        permit the release that is already active
  client and service flags are passed to the new release's update unchanged

HTTPS_PROXY (an http:// proxy) and NO_PROXY are honored. See docs/INSTALL.md.`;
const PASSTHROUGH = new Set(["--claude", "--codex", "--antigravity", "--no-clients", "--service", "--no-service"]);

const log = (line) => console.log(line);
const quote = (text) => JSON.stringify(String(text));

export function compareVersions(a, b) {
  const parse = (version) => {
    const cut = version.indexOf("-");
    return { core: (cut < 0 ? version : version.slice(0, cut)).split(".").map(Number),
      pre: cut < 0 ? [] : version.slice(cut + 1).split(".") };
  };
  const x = parse(a), y = parse(b);
  for (let i = 0; i < 3; i++) if (x.core[i] !== y.core[i]) return x.core[i] < y.core[i] ? -1 : 1;
  if (!x.pre.length || !y.pre.length) return x.pre.length === y.pre.length ? 0 : x.pre.length ? -1 : 1;
  for (let i = 0; i < Math.max(x.pre.length, y.pre.length); i++) {
    const p = x.pre[i], q = y.pre[i];
    if (p === undefined || q === undefined) return p === undefined ? -1 : 1;
    if (p === q) continue;
    const pn = /^\d+$/.test(p), qn = /^\d+$/.test(q);
    if (pn && qn) return Number(p) < Number(q) ? -1 : 1;
    if (pn !== qn) return pn ? -1 : 1;
    return p < q ? -1 : 1;
  }
  return 0;
}

function parseArgs(argv) {
  const options = { check: false, dryRun: false, allowDowngrade: false, reinstall: false, version: null, passthrough: [], help: false };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "-h" || arg === "--help") options.help = true;
    else if (arg === "--check") options.check = true;
    else if (arg === "--dry-run") options.dryRun = true;
    else if (arg === "--allow-downgrade") options.allowDowngrade = true;
    else if (arg === "--reinstall") options.reinstall = true;
    else if (arg === "--version" || arg.startsWith("--version=")) {
      const value = arg === "--version" ? argv[++i] : arg.slice("--version=".length);
      if (!value) throw new Error(`--version needs a release, such as 0.7.1\n${USAGE}`);
      options.version = value.replace(/^v/, "");
      if (!VERSION.test(options.version)) throw new Error(`not a release version: ${quote(value)}`);
    } else if (PASSTHROUGH.has(arg)) options.passthrough.push(arg);
    else throw new Error(`unknown upgrade option: ${quote(arg)}\n${USAGE}`);
  }
  if (options.check && (options.dryRun || options.version || options.allowDowngrade || options.reinstall || options.passthrough.length))
    throw new Error("--check only reports versions; it takes no other options");
  return options;
}

// The per-user release that runtime commands follow, or null without one.
function activeRelease() {
  const ledger = ledgerPath();
  if (!fs.existsSync(ledger)) return null;
  const installed = readJson(ledger);
  if (!installed.current) return null;
  let active, recorded;
  try { active = fs.realpathSync(currentLink()); recorded = fs.realpathSync(installed.current); }
  catch { throw new Error(`The installed release pointer ${currentLink()} or its recorded release is missing; inspect com8 doctor before upgrading`); }
  if (active !== recorded)
    throw new Error("Installed runtime pointer disagrees with its ownership record; inspect com8 doctor before upgrading");
  const version = readJson(path.join(active, "package.json"), {}).version;
  if (typeof version !== "string" || !VERSION.test(version))
    throw new Error(`The active release at ${active} reports no comparable version; upgrade it with a release archive's com8 update`);
  return { dir: active, version };
}

const homebrewVersion = (real) => {
  const match = real.match(/^(.*\/Cellar\/com8\/([^/]+))\/(?:libexec|bin\/com8)$/);
  if (!match) return null;
  return readJson(path.join(match[1], "libexec", "package.json"), {}).version || match[2];
};

// The program that was started. A launcher hands its own folder to a newer
// active release that it routes the upgrade to (see runUpgrade).
function launcherInfo() {
  const handed = process.env.COM8_UPGRADE_LAUNCHER;
  const dir = handed && path.isAbsolute(handed) && fs.existsSync(path.join(handed, "package.json")) ? handed : fs.realpathSync(pkgDir);
  const version = dir === handed ? readJson(path.join(dir, "package.json"), {}).version || "unknown" : packageVersion;
  const brew = homebrewVersion(dir);
  return { dir, version, homebrew: brew !== null, sourceCheckout: dir !== handed && isSourceCheckout };
}

// Every other com8 on PATH: a package manager's copy keeps its own version
// until that package manager upgrades it.
function pathCopies() {
  const own = (() => { try { return fs.realpathSync(dataRoot()); } catch { return path.resolve(dataRoot()); } })();
  const seen = new Set(), copies = [];
  for (const dir of (process.env.PATH || "").split(path.delimiter)) {
    if (!dir || !path.isAbsolute(dir)) continue;
    const file = path.join(dir, "com8");
    let real;
    try { fs.accessSync(file, fs.constants.X_OK); real = fs.realpathSync(file); } catch { continue; }
    if (seen.has(real) || real === own || real.startsWith(own + path.sep)) continue;
    seen.add(real);
    const brew = homebrewVersion(real);
    let version = brew, kind = brew ? "homebrew" : "other";
    if (!version && real.endsWith(`${path.sep}src${path.sep}com8.mjs`))
      version = readJson(path.join(path.dirname(path.dirname(real)), "package.json"), {}).version || null;
    // A release archive's own launcher: <release>/bin/com8 beside src/com8.mjs and package.json.
    const root = path.dirname(path.dirname(real));
    if (!version && path.basename(real) === "com8" && path.basename(path.dirname(real)) === "bin" &&
        fs.existsSync(path.join(root, "src", "com8.mjs"))) {
      version = readJson(path.join(root, "package.json"), {}).version || null;
      kind = "archive";
    }
    if (version) copies.push({ file, version, kind });
  }
  return copies;
}

function releaseSource() {
  const override = process.env.COM8_UPGRADE_TEST_ORIGIN;
  if (!override) return { web: WEB, api: API, test: false };
  // Test fixtures only: a plain-HTTP origin on this machine's loopback address.
  let url = null;
  try { url = new URL(override); } catch {}
  if (!url || url.protocol !== "http:" || !["127.0.0.1", "[::1]"].includes(url.hostname) || !url.port ||
      url.pathname !== "/" || url.search || url.hash || url.username || url.password)
    throw new Error("COM8_UPGRADE_TEST_ORIGIN is for tests only and accepts only http://127.0.0.1:PORT or http://[::1]:PORT");
  process.stderr.write(`com8 upgrade: using the test-only release origin ${url.origin}\n`);
  return { web: url.origin, api: url.origin, test: true };
}

function permitted(url, source, { asset = false } = {}) {
  if (source.test) return url.origin === source.web;
  if (url.protocol !== "https:" || url.port || url.username || url.password) return false;
  if (url.hostname === "github.com") return url.pathname.startsWith(`/${REPO}/releases/`);
  if (url.hostname === "api.github.com") return url.pathname.startsWith(`/repos/${REPO}/`);
  return asset && ASSET_HOSTS.has(url.hostname);
}

function proxyFor(url) {
  if (url.protocol !== "https:") return null;
  const value = process.env.https_proxy || process.env.HTTPS_PROXY;
  if (!value) return null;
  const host = url.hostname.toLowerCase();
  const bypass = (process.env.no_proxy || process.env.NO_PROXY || "").split(/[\s,]+/).filter(Boolean).some((raw) => {
    const entry = raw.toLowerCase().replace(/:\d+$/, "").replace(/^\*?\./, "");
    return entry === "*" || host === entry || host.endsWith("." + entry);
  });
  if (bypass) return null;
  let proxy = null;
  try { proxy = new URL(value.includes("://") ? value : `http://${value}`); } catch {}
  if (!proxy) throw new Error("HTTPS_PROXY is not a valid proxy URL");
  if (proxy.protocol !== "http:")
    throw new Error(`HTTPS_PROXY must name an http:// proxy (it names a ${proxy.protocol} one); COM8 upgrade tunnels HTTPS through it`);
  return proxy;
}

function describe(error, where) {
  const code = error.code || "";
  if (code === "ENOTFOUND" || code === "EAI_AGAIN") return new Error(`network error: cannot resolve ${where}; check the connection or DNS`);
  if (code === "ECONNREFUSED") return new Error(`network error: ${where} refused the connection`);
  if (code === "ECONNRESET" || code === "EPIPE") return new Error(`network error: the connection to ${where} was reset`);
  if (code === "ETIMEDOUT") return new Error(`network error: timed out waiting for ${where}`);
  if (code === "ENETUNREACH" || code === "EHOSTUNREACH") return new Error(`network error: ${where} is unreachable`);
  if (/CERT|SELF_SIGNED|ALTNAME|UNABLE_TO_VERIFY|UNABLE_TO_GET_ISSUER/.test(code))
    return new Error(`network error: TLS verification failed for ${where} (${code}). A TLS-inspecting proxy needs its CA in NODE_EXTRA_CA_CERTS`);
  return new Error(`network error: ${where}: ${error.message}`);
}

function tunnel(proxy, host, port) {
  const where = `the proxy at ${proxy.host}`;
  return new Promise((resolve, reject) => {
    const headers = { host: `${host}:${port}` };
    if (proxy.username || proxy.password)
      headers["proxy-authorization"] = "Basic " + Buffer.from(`${decodeURIComponent(proxy.username)}:${decodeURIComponent(proxy.password)}`).toString("base64");
    const request = http.request({ host: proxy.hostname.replace(/^\[|\]$/g, ""), port: Number(proxy.port) || 80,
      method: "CONNECT", path: `${host}:${port}`, headers, agent: false });
    request.setTimeout(TIMEOUT_MS, () => request.destroy(Object.assign(new Error("timeout"), { code: "ETIMEDOUT" })));
    const refuse = (status, socket) => {
      socket?.destroy();
      reject(new Error(`network error: ${where} refused to connect to ${host} (HTTP ${status})`));
    };
    request.once("connect", (response, socket, head) => {
      request.setTimeout(0);
      if (response.statusCode !== 200) return refuse(response.statusCode, socket);
      if (head.length) socket.unshift(head);
      resolve(socket);
    });
    request.once("response", (response) => { response.resume(); refuse(response.statusCode); });
    request.once("error", (error) => reject(describe(error, where)));
    request.end();
  });
}

async function openSocket(url) {
  const host = url.hostname.replace(/^\[|\]$/g, "");
  const port = Number(url.port) || (url.protocol === "https:" ? 443 : 80);
  if (url.protocol === "http:") return net.connect({ host, port });
  const proxy = proxyFor(url);
  const socket = proxy ? await tunnel(proxy, host, port) : undefined;
  return tls.connect({ host, port, servername: host, socket, ALPNProtocols: ["http/1.1"] });
}

async function send(url, accept) {
  const socket = await openSocket(url);
  return new Promise((resolve, reject) => {
    let response = null;
    const request = http.request({ host: url.hostname, path: url.pathname + url.search, method: "GET",
      headers: { host: url.host, "user-agent": `com8-upgrade/${packageVersion}`, accept, connection: "close" },
      createConnection: () => socket });
    request.setTimeout(TIMEOUT_MS, () => request.destroy(Object.assign(new Error("timeout"), { code: "ETIMEDOUT" })));
    request.on("error", (error) => {
      const described = describe(error, url.host);
      if (response) response.destroy(described); else reject(described);
    });
    request.once("response", (incoming) => { response = incoming; resolve(incoming); });
    request.end();
  });
}

function consume(response, url, limit, onChunk) {
  return new Promise((resolve, reject) => {
    const declared = Number(response.headers["content-length"]);
    if (Number.isFinite(declared) && declared > limit) {
      response.destroy();
      return reject(new Error(`${url.host} offered ${declared} bytes, more than the ${limit}-byte limit`));
    }
    let total = 0, ended = false;
    response.on("data", (chunk) => {
      total += chunk.length;
      if (total > limit) return response.destroy(new Error(`the response from ${url.host} exceeds the ${limit}-byte limit`));
      // Storing the chunk failed here, not on the network: report it as it is.
      try { onChunk(chunk); } catch (error) { reject(error); response.destroy(); }
    });
    response.once("error", (error) => reject(error.code ? describe(error, url.host) : error));
    response.once("end", () => {
      ended = true;
      if (!response.complete || (Number.isFinite(declared) && total !== declared))
        reject(new Error(`network error: the response from ${url.host} ended early`));
      else resolve(total);
    });
    response.once("close", () => { if (!ended) reject(new Error(`network error: the connection to ${url.host} closed before the response was complete`)); });
  });
}

async function fetchBody(url, accept, limit = MAX_SMALL) {
  const response = await send(url, accept);
  const chunks = [];
  await consume(response, url, limit, (chunk) => chunks.push(chunk));
  return { status: response.statusCode, headers: response.headers, body: Buffer.concat(chunks) };
}

// Release assets: follow only redirects that stay on GitHub's release hosts.
async function fetchAsset(start, source, limit, onChunk) {
  let url = new URL(start);
  for (let hop = 0; hop < 6; hop++) {
    if (!permitted(url, source, { asset: hop > 0 }))
      throw new Error(`refusing to fetch from ${url.origin}: COM8 upgrade only downloads from GitHub's release hosts for ${REPO}`);
    const response = await send(url, "application/octet-stream");
    const status = response.statusCode;
    if ([301, 302, 303, 307, 308].includes(status)) {
      response.resume();
      if (!response.headers.location) throw new Error(`${url.host} answered ${status} without a location`);
      url = new URL(response.headers.location, url);
      continue;
    }
    if (status !== 200) {
      response.resume();
      if (status === 404) throw new Error(`release asset not found: ${start} (is that version published?)`);
      throw new Error(`downloading ${start} failed: HTTP ${status} from ${url.host}`);
    }
    return consume(response, url, limit, onChunk);
  }
  throw new Error(`too many redirects downloading ${start}`);
}

// The latest published release. The web redirect has no API rate limit; the
// API (60 unauthenticated requests an hour per address) is the fallback when the
// redirect gives no release tag.
async function latestVersion(source) {
  const page = new URL(`${source.web}/${REPO}/releases/latest`);
  const probe = await send(page, "text/html");
  probe.resume();
  if ([301, 302, 303, 307, 308].includes(probe.statusCode) && probe.headers.location) {
    const target = new URL(probe.headers.location, page);
    const prefix = `/${REPO}/releases/tag/v`;
    const version = target.pathname.startsWith(prefix) ? decodeURIComponent(target.pathname.slice(prefix.length)) : "";
    if (target.origin === page.origin && VERSION.test(version)) return version;
  }
  const api = new URL(`${source.api}/repos/${REPO}/releases/latest`);
  const { status, headers, body } = await fetchBody(api, "application/vnd.github+json");
  if ((status === 403 || status === 429) && headers["x-ratelimit-remaining"] === "0") {
    const reset = Number(headers["x-ratelimit-reset"]);
    const when = Number.isFinite(reset) && reset > 0 ? ` after ${new Date(reset * 1000).toISOString()}` : " later";
    throw new Error(`GitHub's API rate limit for unauthenticated requests is used up; retry${when}, or pass --version X`);
  }
  if (status === 404) throw new Error(`no published release found for ${REPO}`);
  if (status !== 200) throw new Error(`could not read the latest release: HTTP ${status} from ${api.host}`);
  let release = null;
  try { release = JSON.parse(body.toString("utf8")); } catch {}
  const version = typeof release?.tag_name === "string" ? release.tag_name.replace(/^v/, "") : "";
  if (!VERSION.test(version) || release.draft || release.prerelease)
    throw new Error(`the latest release of ${REPO} has no usable version tag`);
  return version;
}

function parseChecksum(text, name) {
  const line = text.split(/\r?\n/).find((entry) => entry.trim());
  const match = line?.trim().match(/^([0-9a-fA-F]{64})(?:\s+\*?(\S+))?$/);
  if (!match) throw new Error(`${name}.sha256 is not a SHA-256 checksum file`);
  if (match[2] && match[2] !== name) throw new Error(`${name}.sha256 names a different file: ${quote(match[2])}`);
  return match[1].toLowerCase();
}

// ---- tar extraction: everything stays inside the release's own folder ----

const cstring = (bytes) => { const end = bytes.indexOf(0); return bytes.subarray(0, end < 0 ? bytes.length : end).toString("utf8"); };
function tarNumber(field) {
  if (field[0] & 0x80) {
    let value = 0;
    for (let i = 1; i < field.length; i++) value = value * 256 + field[i];
    if (!Number.isSafeInteger(value)) throw new Error("archive entry size is out of range");
    return value;
  }
  const text = cstring(field).trim();
  if (text && !/^[0-7]+$/.test(text)) throw new Error("archive header has a malformed number");
  return text ? parseInt(text, 8) : 0;
}
function paxRecords(body) {
  const records = {};
  let at = 0;
  while (at < body.length) {
    const space = body.indexOf(0x20, at);
    const length = space < 0 ? NaN : Number(body.subarray(at, space).toString("ascii"));
    if (!Number.isSafeInteger(length) || length <= 0 || at + length > body.length || body[at + length - 1] !== 0x0a)
      throw new Error("archive has a malformed extended header");
    const record = body.subarray(space + 1, at + length - 1).toString("utf8");
    const equals = record.indexOf("=");
    if (equals < 0) throw new Error("archive has a malformed extended header");
    records[record.slice(0, equals)] = record.slice(equals + 1);
    at += length;
  }
  return records;
}
function entryPath(name, top) {
  if (!name || name.includes("\0")) throw new Error("archive entry has no usable name");
  if (name.startsWith("/")) throw new Error(`archive entry has an absolute path: ${quote(name)}`);
  const parts = name.split("/").filter((part) => part && part !== ".");
  if (parts.includes("..")) throw new Error(`archive entry leaves the release folder: ${quote(name)}`);
  if (parts[0] !== top) throw new Error(`archive entry is outside ${top}/: ${quote(name)}`);
  return parts;
}
// Never write through a link: every existing parent must be a real folder.
function prepareParents(root, parts) {
  let current = root;
  for (const part of parts.slice(0, -1)) {
    current = path.join(current, part);
    let stat = null;
    try { stat = fs.lstatSync(current); } catch (error) { if (error.code !== "ENOENT") throw error; }
    if (!stat) fs.mkdirSync(current, { mode: 0o700 });
    else if (!stat.isDirectory()) throw new Error(`archive entry passes through a link or file: ${quote(parts.join("/"))}`);
  }
}

export function extractRelease(archive, into, top, { limit = MAX_UNPACKED } = {}) {
  const tooLarge = () => new Error(`the archive unpacks to more than ${limit} bytes`);
  let data;
  try { data = zlib.gunzipSync(fs.readFileSync(archive), { maxOutputLength: limit }); }
  catch (error) {
    if (error.code === "ERR_BUFFER_TOO_LARGE" || error instanceof RangeError) throw tooLarge();
    throw new Error(`the archive is not a readable gzip file: ${error.message}`);
  }
  // Hard links are copies, so they count toward the limit as well.
  let unpacked = data.length, release = null;
  const root = () => release ??= fs.realpathSync.native(path.join(into, top));
  const inside = (real) => real === root() || real.startsWith(root() + path.sep);
  const links = [];
  let offset = 0, pax = {}, longName = null, longLink = null, ended = false;
  while (offset + 512 <= data.length) {
    const header = data.subarray(offset, offset + 512);
    offset += 512;
    if (header.every((byte) => byte === 0)) { ended = true; break; }
    let sum = 0;
    for (let i = 0; i < 512; i++) sum += i >= 148 && i < 156 ? 0x20 : header[i];
    if (sum !== tarNumber(header.subarray(148, 156))) throw new Error("archive header checksum mismatch");
    const type = header[156] === 0 ? "0" : String.fromCharCode(header[156]);
    const meta = ["x", "g", "L", "K"].includes(type);
    const size = !meta && pax.size !== undefined ? Number(pax.size) : tarNumber(header.subarray(124, 136));
    if (!Number.isSafeInteger(size) || size < 0) throw new Error("archive entry size is out of range");
    const body = data.subarray(offset, offset + size);
    if (body.length !== size) throw new Error("archive is truncated");
    offset += Math.ceil(size / 512) * 512;
    if (type === "x") { pax = paxRecords(body); continue; }
    if (type === "g") {
      const global = paxRecords(body);
      if ("path" in global || "linkpath" in global) throw new Error("archive sets a global path, which is not accepted");
      continue;
    }
    if (type === "L") { longName = cstring(body); continue; }
    if (type === "K") { longLink = cstring(body); continue; }
    let name = cstring(header.subarray(0, 100));
    if (header.subarray(257, 263).toString("latin1") === "ustar\0") {
      const prefix = cstring(header.subarray(345, 500));
      if (prefix) name = `${prefix}/${name}`;
    }
    name = pax.path ?? longName ?? name;
    const linkname = pax.linkpath ?? longLink ?? cstring(header.subarray(157, 257));
    pax = {}; longName = null; longLink = null;
    const parts = entryPath(name, top);
    const target = path.join(into, ...parts);
    const mode = tarNumber(header.subarray(100, 108)) & 0o755;
    prepareParents(into, parts);
    const create = (action) => {
      try { action(); }
      catch (error) {
        if (error.code === "EEXIST") throw new Error(`archive entry ${quote(name)} appears twice`);
        throw new Error(`could not extract archive entry ${quote(name)}: ${error.message}`);
      }
    };
    if (type === "5") {
      let stat = null;
      try { stat = fs.lstatSync(target); } catch (error) { if (error.code !== "ENOENT") throw error; }
      if (!stat) create(() => fs.mkdirSync(target, { mode: mode | 0o700 }));
      else if (!stat.isDirectory()) throw new Error(`archive entry replaces a link or file with a folder: ${quote(name)}`);
    } else if (type === "0" || type === "7") {
      create(() => fs.writeFileSync(target, body, { flag: "wx", mode: mode | 0o600 }));
    } else if (type === "2") {
      if (!linkname || linkname.includes("\0") || linkname.startsWith("/"))
        throw new Error(`archive link ${quote(name)} has an absolute or empty target`);
      const resolved = path.posix.normalize(path.posix.join(path.posix.dirname(parts.join("/")), linkname));
      if (resolved !== top && !resolved.startsWith(top + "/"))
        throw new Error(`archive link ${quote(name)} points outside the release folder`);
      create(() => fs.symlinkSync(linkname, target));
      links.push({ target, name });
    } else if (type === "1") {
      // Resolve the source as the OS will before reading a byte: links on its way may lead outside.
      const source = path.join(into, ...entryPath(linkname, top));
      let real = null, stat = null;
      try {
        real = fs.realpathSync.native(source);
        stat = inside(real) ? fs.statSync(real) : null;
      } catch {}
      if (!stat?.isFile())
        throw new Error(`archive hard link ${quote(name)} does not name a file inside the release folder`);
      unpacked += stat.size;
      if (unpacked > limit) throw tooLarge();
      create(() => fs.copyFileSync(real, target, fs.constants.COPYFILE_EXCL));
      fs.chmodSync(target, (stat.mode & 0o755) | 0o600);
    } else {
      throw new Error(`archive entry ${quote(name)} has an unsupported type (${quote(type)})`);
    }
  }
  if (!ended) throw new Error("archive has no end-of-archive marker");
  try { root(); } catch { throw new Error(`the archive has no ${top}/ folder`); }
  // Links were each checked alone; a chain of them must also resolve inside.
  // The OS resolver follows ".." after a link physically, as every later reader
  // will; fs.realpathSync's JavaScript resolver would normalize it lexically.
  for (const { target, name } of links) {
    let real = null;
    try { real = fs.realpathSync.native(target); } catch {}
    if (!real || !inside(real))
      throw new Error(`archive link ${quote(name)} does not resolve inside the release folder`);
  }
  return release;
}

// The archive's own records must name the version that was asked for.
function verifyRelease(release, version) {
  const regular = (relative) => {
    const file = path.join(release, relative);
    let stat = null;
    try { stat = fs.lstatSync(file); } catch {}
    if (!stat?.isFile()) throw new Error(`the archive for ${version} has no ${relative}`);
    return file;
  };
  const named = (relative) => {
    const text = fs.readFileSync(regular(relative), "utf8");
    let value = null;
    try { value = JSON.parse(text).version; } catch {}
    if (value !== version) throw new Error(`the archive for ${version} says it is ${quote(value ?? "unversioned")} in ${relative}; refusing it`);
  };
  named("package.json");
  named("vendor/release.json");
  if (fs.existsSync(path.join(release, "release.json"))) named("release.json");
  // Run through bash, which only reads it: the temporary folder may be on a noexec mount.
  return regular("bin/com8");
}

// Signal listeners run when the event loop polls. One immediate can fire before
// the next poll; the second waits for a full turn, so a queued signal runs first.
const signalsDelivered = () => new Promise((resolve) => setImmediate(() => setImmediate(resolve)));

function privateTemp() {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "com8-upgrade-"));
  fs.chmodSync(temp, 0o700);
  const stat = fs.lstatSync(temp);
  if (!stat.isDirectory() || stat.uid !== process.getuid() || (stat.mode & 0o077))
    throw new Error(`temporary folder ${temp} is not private`);
  return temp;
}

function packageManagerNotes(copies, target, activeDir) {
  const lines = [];
  const link = path.join(dataRoot(), "bin", "com8");
  const runner = fs.existsSync(link) ? link : path.join(activeDir, "src", "com8.mjs");
  for (const copy of copies.filter((item) => compareVersions(item.version, target) < 0)) {
    lines.push(copy.kind === "homebrew"
      ? `Homebrew's com8 ${copy.version} (${copy.file}) stays at ${copy.version} until Homebrew upgrades it:\n` +
        `  HOMEBREW_NO_INSTALL_CLEANUP=1 brew upgrade nonlocally/tap/com8`
      : copy.kind === "archive"
        ? `COM8 ${copy.version} from a release archive (${copy.file}) stays at ${copy.version}: replace that folder with the new release, or take it off PATH.`
        : `Another com8 copy, ${copy.version} at ${copy.file}, stays at ${copy.version} until whatever installed it upgrades it.`);
  }
  if (lines.length)
    lines.push(`Runtime commands through an older copy use the active release. While it is older, run setup and update\n` +
      `by the active release's full path (a copy before ${GUARD_SINCE} puts its own release back; from ${GUARD_SINCE} on it refuses):\n  ${runner} update`);
  return lines;
}

function routeToNewer(argv) {
  // Prefer the newest upgrade code available. A source checkout always runs
  // its own code; a dispatched process (COM8_UPGRADE_LAUNCHER) never routes again.
  if (isSourceCheckout || process.env.COM8_UPGRADE_LAUNCHER) return false;
  const active = activeRelease();
  const self = fs.realpathSync(pkgDir);
  if (!active || active.dir === self || !VERSION.test(packageVersion) || compareVersions(active.version, packageVersion) <= 0) return false;
  const entry = path.join(active.dir, "src", "com8.mjs");
  if (!fs.existsSync(entry)) return false;
  log(`Using the active release's upgrade: COM8 ${active.version} is newer than this launcher (${packageVersion}).`);
  const result = spawnSync(process.execPath, [entry, "upgrade", ...argv], { stdio: "inherit",
    env: { ...process.env, COM8_UPGRADE_LAUNCHER: self } });
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 1;
  return true;
}

export async function runUpgrade(argv) {
  if (routeToNewer(argv)) return;
  const options = parseArgs(argv);
  if (options.help) { log(USAGE); return; }
  const source = releaseSource();
  const launcher = launcherInfo();
  const active = activeRelease();
  const copies = pathCopies();
  // A Homebrew launcher that is not on PATH (started by its full path) counts too.
  if (launcher.homebrew && !copies.some((copy) => copy.kind === "homebrew"))
    copies.push({ file: path.join(path.dirname(launcher.dir), "bin", "com8"), version: launcher.version, kind: "homebrew" });
  if (options.check) {
    const latest = await latestVersion(source);
    const kind = launcher.homebrew ? "Homebrew" : launcher.sourceCheckout ? "source checkout" : "release";
    log(`active:   ${active ? `${active.version} (${active.dir})` : "none; run com8 setup to install one"}`);
    log(`launcher: ${launcher.version} (${kind}, ${launcher.dir})`);
    const kinds = { homebrew: "Homebrew, ", archive: "release archive, ", other: "" };
    for (const copy of copies) log(`copy:     ${copy.version} (${kinds[copy.kind]}${copy.file})`);
    log(`latest:   ${latest}`);
    if (active) {
      const order = compareVersions(latest, active.version);
      log(order > 0 ? `An upgrade is available: com8 upgrade` : order === 0 ? "The active release is the latest." :
        "The active release is newer than the latest published release.");
    }
    return;
  }
  if (!active) throw new Error("No per-user COM8 installation to upgrade. Run com8 setup first; com8 doctor shows the installation");
  const lock = installLockStatus();
  if (lock) throw new Error(`Installation is locked: ${lock.path} (pid=${lock.pid ?? "unknown"}, ${lock.status}). ${lock.recovery}`);
  const target = options.version || await latestVersion(source);
  const order = compareVersions(target, active.version);
  const label = options.version ? "the requested release" : "the latest release";
  if (order === 0 && !options.reinstall) {
    log(`COM8 ${active.version} is already active and is ${label}; nothing changed. Pass --reinstall to install it again.`);
    for (const line of packageManagerNotes(copies, active.version, active.dir)) log(line);
    return;
  }
  if (order < 0 && !options.allowDowngrade) {
    if (!options.version) {
      log(`The active COM8 ${active.version} is newer than the latest published release ${target}; nothing changed.`);
      return;
    }
    throw new Error(`Refusing to downgrade COM8 ${active.version} to ${target}; pass --allow-downgrade to do it deliberately. Nothing was changed.`);
  }
  // From GUARD_SINCE on, a release's own update refuses to install it over a newer active release unless it is passed
  // --allow-downgrade; an earlier release's setup refuses that flag as unknown. So it goes only with a downgrade the
  // user asked for, to a target that has the guard, as the guard itself compares versions.
  const updateArgs = ["update", ...options.passthrough,
    ...(order < 0 && [0, 1].includes(compareReleases(target, GUARD_SINCE)) ? ["--allow-downgrade"] : []),
    ...(options.dryRun ? ["--dry-run"] : [])];
  const name = `com8-${target}.tar.gz`;
  const assetUrl = `${source.web}/${REPO}/releases/download/v${encodeURIComponent(target)}/${name}`;
  log(`${options.dryRun ? "Dry run: " : ""}COM8 ${active.version} -> ${target} (${label})`);
  log(`  download ${assetUrl} and its .sha256 into a private temporary folder`);
  log(`  verify the SHA-256, extract, check the archive's version, then run: com8 ${updateArgs.join(" ")}`);

  const temp = privateTemp();
  const cleanup = () => fs.rmSync(temp, { recursive: true, force: true });
  const signals = ["SIGINT", "SIGTERM", "SIGHUP"];
  const signalStatus = (signal) => 128 + (os.constants.signals[signal] || 1);
  // Before the update starts, a signal cleans up and exits: nothing has changed. Once it runs, the update owns the
  // installation and its own recovery, so a signal is only recorded and reported when the update returns.
  let updateRunning = false, interrupted = null;
  const onSignal = (signal) => {
    if (updateRunning) { interrupted ??= signal; return; }
    cleanup();
    process.exit(signalStatus(signal));
  };
  for (const signal of signals) process.on(signal, onSignal);
  let updateStarted = false;
  try {
    const sums = [];
    await fetchAsset(`${assetUrl}.sha256`, source, MAX_SMALL, (chunk) => sums.push(chunk));
    const expected = parseChecksum(Buffer.concat(sums).toString("utf8"), name);
    const archive = path.join(temp, name);
    const digest = createHash("sha256");
    const fd = fs.openSync(archive, "wx", 0o600);
    const store = (chunk) => {
      digest.update(chunk);
      try { for (let at = 0; at < chunk.length;) at += fs.writeSync(fd, chunk, at); }
      catch (error) { throw new Error(`could not write the download to ${archive}: ${error.message}`); }
    };
    try { await fetchAsset(assetUrl, source, MAX_ARCHIVE, store); }
    finally { fs.closeSync(fd); }
    const actual = digest.digest("hex");
    if (actual !== expected)
      throw new Error(`checksum mismatch for ${name}: the release publishes ${expected}, the download is ${actual}. Nothing was extracted or run`);
    log(`verified ${name} sha256 ${actual}`);
    const unpacked = path.join(temp, "release");
    fs.mkdirSync(unpacked, { mode: 0o700 });
    const release = extractRelease(archive, unpacked, `com8-${target}`);
    fs.rmSync(archive);
    const launcherPath = verifyRelease(release, target);
    const args = updateArgs;
    // A signal that arrived during the synchronous extraction waits for the event loop. Give it its turn now, so an
    // interrupt before the update starts still changes nothing (the handler cleans up and exits).
    await signalsDelivered();
    log(`running COM8 ${target}'s own update: com8 ${args.join(" ")}`);
    const env = { ...process.env };
    delete env.COM8_UPGRADE_LAUNCHER;
    updateRunning = true;
    const result = spawnSync("bash", [launcherPath, ...args], { stdio: "inherit", env });
    // Signals that arrived while the update ran are delivered now, and only recorded.
    await signalsDelivered();
    if (result.error) throw new Error(`could not run COM8 ${target}'s update: ${result.error.message}`);
    updateStarted = true;
    if (result.status !== 0) {
      const message = `COM8 ${target}'s update ${interrupted ? `was interrupted by ${interrupted}` : "failed"} ` +
        `(${result.status === null ? `signal ${result.signal}` : `exit ${result.status}`}); its output above says what it restored. Run com8 doctor`;
      if (!interrupted) throw new Error(message);
      console.error(`com8: ${message}`);
      process.exitCode = signalStatus(interrupted);
      return;
    }
    const note = interrupted ? `${interrupted} arrived while COM8 ${target}'s update ran; the update finished, so the upgrade stands.` : null;
    if (options.dryRun) {
      log(`Dry run complete: nothing changed; COM8 ${active.version} is still active.`);
      if (note) log(note);
      for (const line of packageManagerNotes(copies, target, active.dir)) log(line);
      return;
    }
    const after = activeRelease();
    if (after?.version !== target)
      throw new Error(`COM8 ${target}'s update finished, but the active release is ${after?.version ?? "none"}; run com8 doctor`);
    log(`COM8 upgraded: ${active.version} -> ${target} (${after.dir})`);
    if (note) log(note);
    for (const line of packageManagerNotes(copies, target, after.dir)) log(line);
  } catch (error) {
    if (!updateStarted && !/Nothing was/.test(error.message)) error.message += ". Nothing was changed";
    throw error;
  } finally {
    cleanup();
    for (const signal of signals) process.off(signal, onSignal);
  }
}
