// Minimal MCP face over the vendored communicate CLI. No fabric logic here:
// every tool is one spawn of the CLI. APPEND ONLY — order is the tools/list contract.
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";
import { execFile, spawn } from "node:child_process";
import { promisify } from "node:util";
import { communicateCli, packageVersion } from "./paths.mjs";

const exec = promisify(execFile);
const run = async (args, timeoutMs = 120000, input) => {
  const pending = exec(communicateCli, args, { encoding: "utf8", timeout: timeoutMs, maxBuffer: 8 * 1024 * 1024 });
  if (input !== undefined) {
    // Keep the task off the command line. The CLI may reject its arguments before reading stdin.
    pending.child.stdin.on("error", () => {});
    pending.child.stdin.end(input, "utf8");
  }
  return (await pending).stdout;
};
// A pull of unread mail is the one call that takes something: what it prints counts as delivered once it is
// acknowledged. So it does not run as the other tools do. It is ended when its call is cancelled, when the client
// closes this server's input and when this server exits; and its command is told that the mail was passed on only if
// the call is still wanted when the mail arrives. A command this server could not end ends itself: it stops once
// nobody reads what it prints.
const pulls = new Set(); // how to end each pull that is running
const endPulls = (why) => { for (const end of pulls) end(why); };
process.on("exit", () => endPulls("this server is exiting"));
const withAckOnStdin = (args) => {
  const cut = args.indexOf("--");
  return cut === -1 ? [...args, "--ack-on-stdin"] : [...args.slice(0, cut), "--ack-on-stdin", ...args.slice(cut)];
};
const runPull = (args, timeoutMs, signal, { ackOnStdin = true } = {}) => new Promise((resolve, reject) => {
  if (signal?.aborted) { reject(new Error("the call was cancelled")); return; }
  const child = spawn(communicateCli, ackOnStdin ? withAckOnStdin(args) : args, { detached: true, stdio: ["pipe", "pipe", "pipe"] });
  const out = [], err = [];
  let ended = null, answered = false;
  // An ended pull acknowledges nothing: its command is told nothing more, and is stopped with whatever it started.
  const end = (why) => {
    ended ??= why;
    child.stdin.end();
    if (child.exitCode !== null || child.signalCode !== null) return;
    try { process.kill(-child.pid, "SIGTERM"); } catch { /* it has already gone */ }
  };
  const cancelled = () => end("the call was cancelled");
  const timer = setTimeout(() => end("the wait did not end in time"), timeoutMs);
  const settle = (how) => {
    clearTimeout(timer);
    signal?.removeEventListener("abort", cancelled);
    pulls.delete(end);
    how();
  };
  pulls.add(end);
  signal?.addEventListener("abort", cancelled, { once: true });
  child.stdin.on("error", () => {}); // the command may be gone before it is answered
  if (!ackOnStdin) child.stdin.end();
  child.stdout.setEncoding("utf8").on("data", (part) => {
    out.push(part);
    if (!ackOnStdin || answered || !part.includes("\n")) return;
    answered = true;
    // The whole answer is here. Say that it is being passed on, unless nobody is waiting for it any more.
    child.stdin.end(ended || signal?.aborted ? undefined : "ok\n");
  });
  child.stderr.setEncoding("utf8").on("data", (part) => { err.push(part); });
  child.on("error", (e) => settle(() => reject(e)));
  child.on("close", (code) => settle(() => {
    const stdout = out.join(""), stderr = err.join("");
    if (ended) reject(Object.assign(new Error(ended), { stderr }));
    else if (code === 0) resolve(stdout);
    // Printed and not acknowledged: the next pull hands it over again, so it is not passed on from here as well.
    else if (code === 3) reject(new Error("the mail could not be acknowledged; pull again and it is handed over again"));
    else reject(Object.assign(new Error(`${args[0] === "bus" ? "bus" : "com8"} wait ended with status ${code}`), { stdout, stderr }));
  }));
});
// The names claimed through this server. A pull is only for those: a model must not be able to take another
// identity's mail by naming it.
const claimedHere = new Set();
// Bus mailboxes registered through this MCP server, scoped strictly by canonical
// (normalized_hub, agent_id). Acking wait, bus_ack, and takeover are restricted to
// mailboxes registered on that exact hub in this session, and always forward the
// canonical resolved agent_id and --hub=<claimed_hub> to the CLI.
const claimedBusByKey = new Map();     // `${hub}\0${id}` -> { hub, id, names: Set<string> }
const claimedBusByHubName = new Map(); // `${hub}\0${name}` -> id
let claimedLocalHub = null;
const normalizeBusHub = (value) => {
  if (typeof value !== "string" || !value.trim()) return null;
  const trimmed = value.trim();
  if (trimmed === "local") return "local";
  try {
    const u = new URL(trimmed);
    if (u.protocol !== "http:" && u.protocol !== "https:") return trimmed.replace(/\/+$/, "").toLowerCase();
    return `${u.protocol}//${u.host}`.toLowerCase();
  } catch {
    return trimmed.replace(/\/+$/, "").toLowerCase();
  }
};
const recordClaimedBus = (out, a) => {
  try {
    const parsed = JSON.parse(out);
    if (parsed?.ok && (parsed.kind === "mailbox" || a.kind === "mailbox" || a.kind === "antigravity")) {
      const hub = normalizeBusHub(parsed.hub) || normalizeBusHub(a.hub);
      const id = typeof parsed.id === "string" && parsed.id ? parsed.id : null;
      if (hub && hub !== "local" && id) {
        if (a.hub === "local" || /^http:\/\/(?:127\.0\.0\.1|\[::1\]):/.test(hub)) claimedLocalHub = hub;
        const key = `${hub}\0${id}`;
        const entry = claimedBusByKey.get(key) ?? { hub, id, names: new Set() };
        for (const candidate of [parsed.name, a.name]) {
          if (typeof candidate === "string" && candidate) {
            const nameKey = `${hub}\0${candidate}`;
            const prevId = claimedBusByHubName.get(nameKey);
            if (prevId && prevId !== id) claimedBusByKey.get(`${hub}\0${prevId}`)?.names.delete(candidate);
            entry.names.add(candidate);
            claimedBusByHubName.set(nameKey, id);
          }
        }
        claimedBusByKey.set(key, entry);
      }
    }
  } catch { /* non-JSON output */ }
  return out;
};
const releaseClaimedBus = (out, a) => {
  let retiredId = null;
  try {
    const parsed = JSON.parse(out);
    if (typeof parsed?.agent === "string" && parsed.agent) retiredId = parsed.agent;
  } catch { /* ignore */ }
  const normHub = normalizeBusHub(a.hub);
  const reqHub = normHub === "local" ? claimedLocalHub : normHub;
  for (const [key, entry] of [...claimedBusByKey.entries()]) {
    if (reqHub && entry.hub !== reqHub) continue;
    const matches = retiredId
      ? entry.id === retiredId
      : (typeof a.target === "string" && (entry.id === a.target || entry.names.has(a.target)));
    if (!matches) continue;
    claimedBusByKey.delete(key);
    for (const name of entry.names) {
      if (claimedBusByHubName.get(`${entry.hub}\0${name}`) === entry.id) {
        claimedBusByHubName.delete(`${entry.hub}\0${name}`);
      }
    }
  }
  return out;
};
const resolveClaimedBus = (a) => {
  if (!a.target) return { entry: null, reason: "missing_target" };
  const normHub = normalizeBusHub(a.hub);
  if (normHub !== null) {
    const reqHub = normHub === "local" ? claimedLocalHub : normHub;
    if (!reqHub) return { entry: null, reason: "hub_mismatch" };
    const direct = claimedBusByKey.get(`${reqHub}\0${a.target}`);
    if (direct) return { entry: direct, reason: null };
    const byNameId = claimedBusByHubName.get(`${reqHub}\0${a.target}`);
    if (byNameId) {
      const entry = claimedBusByKey.get(`${reqHub}\0${byNameId}`);
      if (entry) return { entry, reason: null };
    }
    return { entry: null, reason: "hub_mismatch" };
  }
  const matches = [];
  for (const entry of claimedBusByKey.values()) {
    if (entry.id === a.target || entry.names.has(a.target)) matches.push(entry);
  }
  if (matches.length === 1) return { entry: matches[0], reason: null };
  if (matches.length > 1) return { entry: null, reason: "ambiguous_hub" };
  return { entry: null, reason: "not_claimed" };
};
const busWaitRefusal = (a) => {
  const needsOwnership = a.no_ack !== true || a.takeover === true;
  if (!needsOwnership) return null;
  const { entry, reason } = resolveClaimedBus(a);
  if (entry) return null;
  if (reason === "missing_target") {
    return "bus_wait (with acking or takeover) requires an explicit target registered by this session via bus_register (kind: mailbox or antigravity). Use bus_inbox or bus_wait with no_ack: true to inspect read-only.";
  }
  if (reason === "ambiguous_hub") {
    return `mailbox ${a.target} was registered on multiple hubs in this session; specify hub explicitly for bus_wait.`;
  }
  return `bus_wait with acking or takeover is only allowed for a mailbox this session registered on ${a.hub ? `hub ${a.hub}` : "that hub"} with bus_register (kind: mailbox or antigravity). If ${a.target} is your own mailbox on that hub, call bus_register for it first; use bus_inbox or bus_wait with no_ack: true to inspect read-only.`;
};
const busAckRefusal = (a) => {
  if (a.through !== undefined && a.all) return "choose through or all, not both";
  if (a.through === undefined && a.all !== true) {
    return "bus_ack requires explicit through (sequence number) or all: true so unseen mail is never acknowledged accidentally.";
  }
  const { entry, reason } = resolveClaimedBus(a);
  if (entry) return null;
  if (reason === "ambiguous_hub") {
    return `mailbox ${a.target} was registered on multiple hubs in this session; specify hub explicitly for bus_ack.`;
  }
  return `bus_ack is only allowed for a mailbox this session registered on ${a.hub ? `hub ${a.hub}` : "that hub"} with bus_register (kind: mailbox or antigravity). Call bus_register for ${a.target || "your mailbox"} on that hub first.`;
};
// com8_claim is a claim by the session that runs this server, for itself: the CLI is told this server's parent, checks
// that it is one of its own parents, and the daemon binds the name to it only when it is a live Claude Code session.
// No other tool, and no claim typed in a shell, says this.
const claimingSession = () => (process.ppid > 1 ? ["--mcp-session", String(process.ppid)] : []);
// The names com8_claim was refused because another agent receives their mail (a worker's seat, another session, a
// running pull): the CLI exits 4 for those. This session reads and pulls none of their mail through these tools.
const refusedHere = new Map();
const heldRefusal = (name) => refusedHere.has(name) ? `${name} is not yours: ${refusedHere.get(name)} This session does not read or pull its mail.` : null;
const waitRefusal = (a) => {
  const held = heldRefusal(a.name);
  if (held) return held;
  if (!a.unread && (a.timeout ?? 60) > 600) return "A plain wait lasts at most 600 seconds. Only a pull of unread mail (unread: true) may last longer, up to 86400.";
  if (a.unread && !claimedHere.has(a.name)) return `com8_wait with unread takes mail, so it is only for an identity this session has claimed. If ${a.name} is your own name, call com8_claim for it first. Pulling another identity's mail makes that agent miss it; com8_inbox reads any inbox and takes nothing.`;
  return null;
};
const text = (s) => ({ content: [{ type: "text", text: s || "(no output)" }] });
const fail = (e) => ({ content: [{ type: "text", text: String(e.stdout || e.stderr || e.message || e) }], isError: true });

// Handshake guidance is also available to clients that expose MCP instructions.
// Client activation is verified separately; a handshake is not a system prompt.
const INSTRUCTIONS = `COM8 lets agents create workers, exchange messages and return actual results. Perform the tool calls for the user's request; do not hand them a list of commands. Keep address spaces distinct: com8_* tools address persistent identities and terminal seats; bus_* tools address exact registrations on a selected hub; agents_list/route/send/ask and codex_* tools use native sessions. A matching name in another space is not a substitute.
For a durable task result, require com8_ask_strict in tools/list. If unavailable, stop before sending. Older com8_ask servers can ignore strict. Preserve the full return token. Require strict and correlated both true, explicit reply_mode and the expected target, from and via.
When asked to register yourself on the bus, discover bus agents or open its dashboard, inspect bus_status first; it never starts services. Use the configured hub unless the user selected another. COM8's hosted hub at https://bus.nonlocally.org is an option alongside local and self-hosted operation. An explicit request for that hub requires enrollment there: inspect bus_status with its hub URL and use that same hub for registration/discovery/sends. If unconfigured, redeem the user-supplied personal invitation or shared event code through CLI connect --invite-stdin, or request one if absent; then register this exact session on the granted bus. Event codes intentionally support sharing with participants; keep the returned device credential private. Never silently substitute a local broker. Installation, provider login, browser sign-in and Tailscale reachability do not enroll a device. For unspecified scope without a configured hub, follow the user's stated local/shared intent or clarify it. Existing CLI connect/use commands handle enrollment and selection; see communicate-bus.
Register the exact existing Claude socket or CODEX_THREAD_ID, or for Antigravity / headless sessions without a native socket, register with kind: "mailbox" (or "antigravity") and an explicit name or session and receive mail via bus_wait / bus_inbox / bus_ack. If MCP lacks native session context, run the equivalent CLI in this session's shell; never guess the newest session or create a replacement. General permits an unpublished exact local sender on an enrolled device to initiate to a published recipient. Private buses require explicit membership; joining one does not also join general. Preserve the originating hub, recipient ID and reply command; bus_reply keeps the original participants and fixed 24-hour window. Names, email addresses and device labels do not establish account ownership. Keep invitations, credentials and dashboard fragment tokens private.
For a bounded local read-only Codex task, use codex_run with a unique request_id and absolute dir. For explicit model or effort selection, check that tools/list advertises each requested field before sending. Older servers can ignore them. Verify requested_model and requested_effort for the options supplied. These record the request only. Recover the result with codex_result using that same ID. If asked to register this worker, inspect bus_status then pass kind=codex and session=the returned thread_id to bus_register on the requested bus.
For a local Antigravity consultation, agy_run can start or explicitly resume an agy conversation in plan mode. It requests terminal restrictions and uses the local provider’s configured tools. Recover a saved answer with agy_result. Keep a provider result distinct from a Bus reply or wake.
To start one bounded background turn, use codex_submit or agy_submit. Save the request_id first. A reserved receipt confirms the local reservation only. Use the matching result tool for completion or recovery, including after a lost response. Do not start a second turn to check on the first.
For either provider, use native_owner with a completed request_id to check the current owner and head_request_id. Resume only when owner is native and both workspace_bound and workspace_current are true, using the latest completed request ID as resume, the original directory and a new request_id. Before separately opening the session in a terminal, use native_handoff once with that latest ID and verify status transferred. This permanently ends native resume for that session. If ownership is uncertain, stop and reconcile the session.
For a new durable worker, inspect com8_status and com8_agents; start the local daemon when needed, then com8_spawn in the intended project. When the user selects GLM or another configured model, inspect com8_model_list and pass the exact connection as model_connection; this powers the coding client itself and does not change its ordinary subscription defaults. com8_model_doctor checks catalog access, not successful inference. Never fall back to another model or ask for API keys in messages; private connection setup uses the CLI's hidden prompt, key file or stdin. Its seat driver creates the configured tmux session (default server com8, session com8-seats). Verify Claude adoption and a live, unambiguous native route. A spawned Codex durable name is not automatically a queue binding: establish its exact thread before using the native/bus queue. Missing tools, login or routing are blockers, not successful execution. Use com8_ask_strict with a claimed task sender and the supplied reply token for a verified durable recipient. Return its actual answer; follow com8-core for details.
A stored message, queue receipt and model reply are different results. Queueing does not prove consumption or desktop wake. Report held, refused, unavailable or timed-out delivery without blind retries. A process restart does not prove restored conversation state; legacy natural-reply fallback is not explicit correlation. Terminal input is separate permission to execute commands; remote seat control and keyboard relay require their existing grants. Claim release, process termination and deletion of saved data remain distinct. Terminal/mesh profiles are optional; the bus dashboard, graph and human inbox remain available.`;
const identityName = z.string().regex(/^[a-z0-9][a-z0-9._-]*$/);
const askTarget = z.string().regex(/^[a-z0-9][a-z0-9._-]{0,63}(?:@[A-Za-z0-9][A-Za-z0-9._-]{0,63})?$/,
  "a durable target is name or name@device");
// Bus positional targets/IDs cannot start with '-' or contain control characters, preventing option injection.
const busTarget = z.string().min(1).max(256).regex(/^[^-\x00-\x1f\x7f][^\x00-\x1f\x7f]*$/,
  "must not start with '-' or contain control characters");
// A codex thread names a file in the codex state folder; lib/codex.sh refuses
// anything else too, wherever it is called from. This makes the error early.
const codexThread = z.string().regex(/^[A-Za-z0-9._-]+$/, "a codex thread name uses letters, digits and . _ - only");
const nativeRequestId = z.string().regex(/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/, "use 1–64 letters, digits, _ or -, starting with a letter or digit");
const nativeProvider = z.enum(["codex", "agy"]);
// Reject text that would change when Node encodes argv or stdin as UTF-8.
// A replacement character in a directory can select a different workspace.
const nativeTextRefusal = (args) => Object.values(args).some(
  (v) => typeof v === "string" && !v.isWellFormed()
) ? "Native turn arguments must contain well-formed Unicode." : null;
const codexTurn = {
  request_id: nativeRequestId.describe("unique ID for this task, including each follow-up"),
  dir: z.string().startsWith("/").describe("absolute local project directory"),
  message: z.string().min(1),
  resume: nativeRequestId.optional().describe("request_id of the latest completed native turn in this Codex thread"),
  model: z.string().regex(/^[A-Za-z0-9][A-Za-z0-9._:/-]*$/).optional().describe("Codex model ID to request for this turn"),
  effort: z.enum(["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]).optional().describe("reasoning effort supported by the selected model"),
  timeout: z.number().int().min(1).max(1800).optional().describe("seconds to wait (default 120)"),
};
const agyTurn = {
  request_id: nativeRequestId.describe("unique ID for this task, including each follow-up"),
  dir: z.string().startsWith("/").describe("absolute local project directory"),
  message: z.string().min(1),
  resume: nativeRequestId.optional().describe("request_id of the latest successful turn in this Antigravity conversation"),
  model: z.string().regex(/^[^-\s]\S*$/).optional().describe("model ID from agy models"),
  effort: z.enum(["none", "low", "medium", "high", "xhigh", "max"]).optional(),
  timeout: z.number().int().min(1).max(1800).optional().describe("seconds to wait (default 120)"),
};

// A reservation is a separate operation. An older server could silently
// strip a new flag on an existing tool before the caller sees the response.
function nativeTurn(provider, action) {
  const fields = provider === "codex" ? codexTurn : agyTurn;
  const submit = action === "submit";
  const shape = submit ? { ...fields, timeout: fields.timeout.describe("seconds allowed for the provider (default 120)") } : fields;
  return {
    // Keep the original agy_run input contract. New calls reject unknown fields.
    schema: !submit && provider === "agy" ? shape : z.object(shape).strict(),
    refusal: nativeTextRefusal,
    argv: (a) => [provider, action, "--request-id", a.request_id, "--dir", a.dir,
      ...(a.resume ? ["--resume", a.resume] : []), ...(a.model ? ["--model", a.model] : []),
      ...(a.effort ? ["--effort", a.effort] : []), "--timeout", String(a.timeout ?? 120),
      "--stdin", "--stdin-bytes", String(Buffer.byteLength(a.message, "utf8"))],
    stdin: (a) => a.message,
    timeoutMs: (a) => ((a.timeout ?? 120) + 30) * 1000,
  };
}

// A reply token is <asker>@<device>~<corr> as the asking daemon wrote it (or a
// bare corr). Its asker names a mailbox, so it is an identity name; the daemon
// refuses anything else too. This makes the error early.
const replyToken = z.string().regex(/^(?:[a-z0-9][a-z0-9._-]{0,63}(?:@[A-Za-z0-9][A-Za-z0-9._-]{0,63})?~)?[A-Za-z0-9_-]{1,64}$/,
  "a reply token is <asker>@<device>~<id> as it arrived with the question");
const seconds = z.number().min(0.1).max(600);
// A pull of unread mail may last a day: it is ended with its call, and takes no mail that was not passed on.
// A plain wait keeps the bound of the other blocking tools; waitRefusal says so.
const waitSeconds = z.number().min(0.1).max(86400);
const busWaitSeconds = z.number().min(0).max(86400);
// The CLI prints the dashboard link with this device's bus credential in its
// fragment. That link belongs in the person's own browser, never in a transcript.
const dashboardResult = (out, a) => {
  let origin;
  try { origin = new URL(out.trim()).origin; } catch { return "The bus dashboard link could not be read; run com8 bus dashboard --open in a terminal on this computer."; }
  return a.open
    ? `Asked this computer's default browser to open the bus dashboard at ${origin}. Its link carries this device's bus credential, so it is not shown here. If nothing opened, for example on a remote or headless machine, run com8 bus dashboard in a terminal there.`
    : `Bus dashboard: ${origin}. Its link carries this device's bus credential, so it is not returned here. Call bus_dashboard with open: true to open it in this computer's browser, or run com8 bus dashboard --open in a terminal on this computer.`;
};

// Distinct names at each boundary let old servers, CLIs and daemons refuse
// before delivery. An older MCP schema can silently discard an unknown field.
const askTool = (required) => ({
  schema: { target: askTarget, message: z.string(), from: identityName, timeout: seconds.optional(),
    strict: (required ? z.literal(true) : z.boolean()).optional() },
  argv: (a) => ["com8", required || a.strict ? "ask-strict" : "ask",
    "--from", a.from, "--timeout", String(a.timeout ?? 90), "--json", "--", a.target, a.message],
  timeoutMs: (a) => ((a.timeout ?? 90) + 30) * 1000,
  result: (out, a) => {
    if (!required && !a.strict) return out;
    const r = JSON.parse(out);
    const [worker, device] = a.target.split("@");
    // A local name may be self-qualified. A bare proxy may return over a
    // link, and fleets qualify the sender with that link's local name.
    const route = r?.via === null ? r.from === worker
      : typeof r?.via === "string" && /^[a-z0-9][a-z0-9._-]{0,63}$/.test(r.via)
        && (r.from === worker || r.from === worker + "@" + r.via);
    const pinned = !device || (typeof r?.local_device === "string" && r.local_device.trim()
      && r.via === (r.local_device === device ? null : device));
    if (r?.ok !== true || r.strict !== true || r.correlated !== true || r.reply_mode !== "explicit"
        || r.target !== a.target || !route || !pinned
        || typeof r.corr !== "string" || !/^[A-Za-z0-9_-]{1,64}$/.test(r.corr)
        || typeof r.reply !== "string" || !r.reply.trim()) {
      throw new Error("No verified strict reply. Inspect the inbox before retrying.");
    }
    return out;
  },
});

// Exported for tests that check what each tool hands the CLI.
export const TOOLS = [
  { name: "agents_list", desc: "Legacy socket routing table (separate from explicit bus membership): local Claude sessions, bridged remotes, and Codex peers with status, working dir, and DESCRIPTION — each session's own chat title. Match intent against descriptions, then address by exact name.", schema: { json: z.boolean().optional().describe("machine-readable rows incl. sockets") }, argv: (a) => a.json ? ["agents", "--json"] : ["agents"] },
  { name: "whereis", desc: "Resolve an agent name to type/via/socket.", schema: { name: z.string() }, argv: (a) => ["whereis", a.name] },
  { name: "route", desc: "Send a message to any agent by name (Claude or Codex, local or bridged). The reply returns to the caller's messaging socket when one exists.", schema: { name: z.string(), message: z.string() }, argv: (a) => ["route", a.name, "--", a.message] },
  { name: "send", desc: "Raw-inject one message into a peer socket or named peer, with optional from-name attribution.", schema: { target: z.string(), message: z.string(), as: z.string().optional() }, argv: (a) => a.as ? ["send", a.target, "--as", a.as, "--", a.message] : ["send", a.target, "--", a.message] },
  { name: "codex_queue", desc: "Enqueue a turn into an EXISTING Codex session, named by its UUID or a plain name (letters, digits and . _ -; async; the reply stays in that session). Codex CLI >= 0.151.", schema: { device: z.string(), session: codexThread, message: z.string() }, argv: (a) => ["codex", "queue", a.device, a.session, "--", a.message] },
  { name: "codex_ask", desc: "Ask a headless Codex agent synchronously (codex exec with remembered thread continuity; read-only sandbox unless auto).", schema: { device: z.string(), message: z.string(), dir: z.string().optional(), thread: codexThread.optional(), fresh: z.boolean().optional(), auto: z.boolean().optional() }, argv: (a) => ["codex", "ask", a.device, ...(a.dir ? ["--dir", a.dir] : []), ...(a.thread ? ["--thread", a.thread] : []), ...(a.fresh ? ["--new"] : []), ...(a.auto ? ["--auto"] : []), "--", a.message] },
  { name: "status", desc: "Active bridges, codex peers, and wakes started by communicate on this machine.", schema: {}, argv: () => ["status"] },
  { name: "ask", desc: "Ask any agent by name and WAIT for the reply. Works on Claude sessions/peers and on local Codex sessions (by native thread name). The delivered question carries an in-band [reply-to ...] block teaching the receiver exactly how to answer, so nothing needs to be installed on their side.", schema: { name: z.string(), message: z.string(), timeout: z.number().optional().describe("seconds to wait (default 90)") }, argv: (a) => ["ask", a.name, "--timeout", String(a.timeout ?? 90), "--", a.message], timeoutMs: (a) => ((a.timeout ?? 90) + 30) * 1000 },
  { name: "card_set", desc: "Set a legacy socket-roster card (Claude sidecar identity). Cards beat chat titles in that roster and survive resumes. For explicit bus registrations, use bus_register with description instead.", schema: { name: z.string().describe("agent name, or 'self'"), what: z.string().optional(), ask_me_for: z.string().optional() }, argv: (a) => ["card", "set", a.name, ...(a.what ? ["--what", a.what] : []), ...(a.ask_me_for ? ["--ask-me-for", a.ask_me_for] : [])] },
  { name: "bus_register", desc: "Inspect bus_status first, then publish this existing agent on general for discovery and incoming requests, or explicitly join a private named bus. Defaults to self/general; a named bus joins only that bus. Resolves the current Claude socket or CODEX_THREAD_ID, or registers a durable local mailbox adapter with kind: \"mailbox\" (or \"antigravity\" alias) and an explicit name or session for Antigravity / headless sessions; never creates a replacement native agent. Sessions with auto-accept (crossSessionInbound: \"accept\", including COM8-spawned Claude workers) or permission-bypass flags are refused on general or event-code buses unless restricted with allow_from (non-wildcard) or explicitly overridden with allow_untrusted. If identity is unavailable through MCP, run the equivalent CLI inside the session shell.", schema: { hub: z.string().optional().describe("connected broker origin, or local; selects this operation only"), target: busTarget.optional().describe("self (default), or exact local agent name"), bus: z.string().optional(), name: z.string().optional().describe("bus display alias (required with kind: mailbox/antigravity unless session is given)"), session: z.string().optional().describe("verified existing session ID or explicit mailbox session key; never guess"), kind: z.enum(["claude", "codex", "mailbox", "antigravity"]).optional().describe("claude, codex, mailbox, or antigravity (alias for mailbox)"), description: z.string().optional(), allow_from: z.array(z.string()).optional().describe("restrict local inbound delivery to broker-attested sender users or glob patterns; satisfies the auto-accept guard on shared or event-code buses when non-wildcard"), allow_untrusted: z.boolean().optional().describe("explicitly allow publishing an auto-accept or permission-bypass session on general or event-code buses") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "register", `--bus=${a.bus ?? "general"}`, ...(a.name ? [`--name=${a.name}`] : []), ...(a.session ? [`--session=${a.session}`] : []), ...(a.kind ? [`--kind=${a.kind}`] : []), ...(a.description ? [`--description=${a.description}`] : []), ...(a.allow_from?.length ? a.allow_from.map((p) => `--allow-from=${p}`) : []), ...(a.allow_untrusted ? ["--allow-untrusted"] : []), "--", a.target ?? "self"], result: recordClaimedBus },
  { name: "bus_list", desc: "Inspect bus_status first, then list buses visible to this device on the selected broker. General is local to that broker, not an internet-wide directory.", schema: { hub: z.string().optional().describe("connected broker origin, or local; selects this operation only") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "list", "--json"] },
  { name: "bus_agents", desc: "Inspect bus_status first, then list registered agents and their membership/status on the selected bus broker. Codex queueable means an exact existing thread can receive queued turns; it does not prove an active agent.", schema: { bus: z.string().optional(), hub: z.string().optional().describe("connected broker origin, or local; selects this operation only") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "agents", ...(a.bus ? [`--bus=${a.bus}`] : []), "--json"] },
  { name: "bus_leave", desc: "Remove this session's membership in one bus.", schema: { target: busTarget.optional().describe("self (default), or registered agent ID"), bus: z.string().optional(), hub: z.string().optional().describe("connected broker origin, or local; selects this operation only") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "leave", `--bus=${a.bus ?? "general"}`, "--", a.target ?? "self"] },
  { name: "bus_send", desc: "Initiate a conversation with a published recipient. General permits any exact local agent on an enrolled device without publishing the sender; private buses require both agents to join. Use bus_reply for answers. Returns a receipt, not an agent answer.", schema: { target: busTarget, message: z.string(), bus: z.string().optional(), from: z.string().optional().describe("self (default), or sender registration ID owned by this device"), hub: z.string().optional().describe("connected broker origin, or local; selects this operation only") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "send", `--bus=${a.bus ?? "general"}`, `--from=${a.from ?? "self"}`, a.target, "--", a.message] },
  { name: "bus_receipt", desc: "Inspect delivery status for a bus message receipt. Distinguishes gateway acceptance from endpoint delivery or Codex queueing; does not assert an answer.", schema: { id: busTarget, hub: z.string().optional().describe("connected broker origin, or local; selects this operation only") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "receipt", "--", a.id] },
  { name: "bus_status", desc: "Inspect this device's selected broker and worker without starting services. configured:false means this selection has no saved connection; it does not imply that another configured hub is absent.", schema: { hub: z.string().optional().describe("broker origin to inspect, or local; an unconnected origin reports configured:false without starting services") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "status", "--json", "--no-start"] },
  { name: "bus_dashboard", desc: "Inspect bus_status first, then open the selected bus interface in this computer's browser (open: true) or report its address. Its authenticated link carries this device's bus credential and is never returned.", schema: { hub: z.string().optional().describe("connected broker origin, or local; selects this operation only"), open: z.boolean().optional().describe("open the authenticated dashboard in this computer's default browser") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "dashboard", ...(a.open ? ["--open"] : [])], result: dashboardResult },
  { name: "bus_create", desc: "Inspect bus_status first, then create a named bus using broker-administrator credentials, including the local owner. Ordinary enrolled device tokens cannot create buses. Admitted hosted users create their own project buses in the signed-in dashboard, then enroll devices and register agents there; see communicate-bus.", schema: { name: busTarget, hub: z.string().optional().describe("connected broker origin, or local; selects this operation only") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "create", "--", a.name] },
  { name: "bus_device", desc: "Refresh this installation's device metadata or display name on the selected broker. Stable device identity and administrator-assigned account ownership do not change. Only this machine's hostname, platform, and optional Tailscale Self names are collected.", schema: { name: z.string().optional().describe("new display label for this device"), hub: z.string().optional().describe("connected broker origin, or local; selects this operation only") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "device", ...(a.name ? [`--name=${a.name}`] : [])] },
  { name: "bus_reply", desc: "Reply to a message received by this exact agent, within its original participants and bus. The conversation expires 24 hours after initiation; replies do not extend it. This permits replies to unpublished general senders without publishing them.", schema: { id: busTarget.describe("received message ID"), message: z.string(), from: z.string().optional().describe("self (default), or original recipient registration ID owned by this device"), hub: z.string().optional().describe("originating connected broker; selects this operation only") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "reply", `--from=${a.from ?? "self"}`, a.id, "--", a.message] },

  // Durable COM8 tools append to the original native/bus list. Every operation
  // delegates to the existing CLI and daemon; no second message store or resolver.
  { name: "com8_status", desc: "Inspect the durable daemon, identities and measured execution state. Does not start it.", schema: {}, argv: () => ["com8", "status", "--json"] },
  { name: "com8_start", desc: "Start the existing local durable COM8 daemon when requested. Does not enroll a remote device or spawn an agent.", schema: {}, argv: () => ["com8", "start"] },
  { name: "com8_agents", desc: "List durable identities, messages and current execution bindings; separate from native sessions and bus registrations.", schema: {}, argv: () => ["com8", "agents", "--json"] },
  { name: "com8_claim", desc: "Claim a persistent identity as this session's own name; it receives messages without starting an agent. In a Claude Code session, messages to the name are then pushed into this session and wake it when idle, with no /rename or adopt; the binding lasts while this session runs, and ends when the name is released. A subagent's claim binds this whole session, since subagents share this server. Elsewhere its mail waits for com8_wait with unread. For a worker's name, use com8_spawn instead. Existing claims are retained; a name that another live session already receives is refused.", schema: { name: identityName, cwd: z.string().optional() }, argv: (a) => ["com8", "claim", a.name, ...(a.cwd ? ["--cwd", a.cwd] : []), ...claimingSession()], result: (out, a) => { claimedHere.add(a.name); refusedHere.delete(a.name); return out; }, failure: (e, a) => { if (e.code === 4) { claimedHere.delete(a.name); refusedHere.set(a.name, String(e.stderr || "").trim()); } } },
  { name: "com8_release", desc: "Release a durable identity's active claim. This is not execution termination or deletion of its saved messages.", schema: { name: identityName }, argv: (a) => ["com8", "release", a.name], result: (out, a) => { claimedHere.delete(a.name); return out; } },
  { name: "com8_send", desc: "Store and route a message to a durable identity (optionally name@device). A successful route is not an agent answer.", schema: { target: z.string(), message: z.string(), from: identityName }, argv: (a) => ["com8", "send", a.target, "--from", a.from, "--", a.message] },
  { name: "com8_ask", desc: "Send to a durable identity and wait for a reply. Accepts ordinary mail by default. For assignments use com8_ask_strict. Older servers can ignore the optional strict flag.", ...askTool(false) },
  { name: "com8_reply", desc: "Answer using the exact durable request's reply token and your claimed identity.", schema: { token: replyToken, message: z.string(), from: identityName }, argv: (a) => ["com8", "reply", a.token, "--from", a.from, "--", a.message] },
  { name: "com8_inbox", desc: "Read saved messages for a local persistent identity as JSON lines. Reading does not claim execution or completion.", schema: { name: identityName }, refusal: (a) => heldRefusal(a.name), argv: (a) => ["com8", "inbox", a.name] },
  { name: "com8_wait", desc: "Wait for new messages at a durable local identity. This does not start a sleeping model process. A plain wait lasts up to 600 seconds, skips pinned consultations and takes nothing. With unread set to true, pull unread mail or wait for up to 86400 seconds. A managed Claude route refuses pulls even while the session is offline. Inspect with com8_inbox. After reclaim, a pull can return a quarantine marker in place of a pinned question. Pull only for your own identity, claimed with com8_claim in this session: pulling another identity's mail makes that agent miss it, and the check that asks for the claim stops a mistake, not a deliberate pull. A pull is at-least-once: mail counts as delivered once this tool server has it, and mail from a call that was cancelled or cut short before that is handed over again, so a message can arrive twice (compare msg_id). A call that ends just after its answer reached this server, because it was cancelled or timed out or the client or this server went away, may lose that mail to the pull; com8_inbox still shows it. One answer carries at most 100 messages and about a megabyte; more says how many are still unread, so pull again at once. An identity claimed with an empty inbox is handed all the mail sent to it from its claim on. One with no record of what it has read and mail already in its inbox, such as an identity that was sent mail under an earlier release, is not handed that older mail at its first pull: earlier says how many such messages there are, and com8_inbox shows them.", schema: { name: identityName, timeout: waitSeconds.optional(), unread: z.boolean().optional() }, refusal: waitRefusal, pull: (a) => a.unread === true, argv: (a) => ["com8", "wait", a.name, ...(a.unread ? ["--unread", ...claimingSession()] : []), "--timeout", String(a.timeout ?? 60), "--json"], timeoutMs: (a) => ((a.timeout ?? 60) + 30) * 1000 },
  { name: "com8_spawn", desc: "Create a durable identity and start Claude Code or Codex in a tmux seat. Check adopted and adoption.status for Claude. Unverified launches hold mail. After onboarding clears, set recheck to verify the original Claude seat without typing or spawning. A new launch can select a configured model_connection, otherwise it uses existing provider authentication.",
    schema: { name: identityName, cli: z.enum(["claude", "codex"]), cwd: z.string().optional(), model_connection: identityName.optional(), recheck: z.boolean().optional() },
    refusal: (a) => a.recheck && (a.cli !== "claude" || a.cwd !== undefined || a.model_connection !== undefined)
      ? "Recheck requires cli claude and the existing name only" : null,
    argv: (a) => a.recheck ? ["com8", "spawn", a.name, "--recheck", "--json"]
      : ["com8", "spawn", a.name, "--cli", a.cli, ...(a.cwd ? ["--cwd", a.cwd] : []), ...(a.model_connection ? ["--model-connection", a.model_connection] : []), "--json"] },
  { name: "com8_restart", desc: "Restart a supervised identity with its recorded command and directory. Busy or unverified old panes may remain. Check the replacement and recheck Claude adoption before using it. Conversation state may have changed.", schema: { name: identityName }, argv: (a) => ["com8", "restart", a.name] },
  { name: "com8_seats", desc: "List terminal seats and the observed socket/PID of the daemon's configured tmux server. Pane IDs are local to that server's lifetime.", schema: {}, argv: () => ["com8", "seat", "ls", "--json"] },
  { name: "com8_seat_spawn", desc: "Explicitly run a command in a new terminal seat and return its tmux server socket/PID. Remote creation needs an existing link with seat permission. An ordinary seat is not sandboxed.", schema: { command: z.string(), cwd: z.string().optional(), device: z.string().optional() }, argv: (a) => ["com8", "seat", "spawn", "--json", ...(a.cwd ? ["--cwd", a.cwd] : []), ...(a.device ? ["--device", a.device] : []), "--", a.command] },
  { name: "com8_seat_send", desc: "Send terminal input to a seat. This can execute shell commands. Use messaging for agent mail. An unchanged prompt leaves submission unknown. A changed screen can reflect unrelated activity. Verify delivery from the task result. Never resend automatically.", schema: { seat: z.string(), input: z.string() }, argv: (a) => ["com8", "seat", "send", a.seat, "--", a.input] },
  { name: "com8_seat_read", desc: "Read a terminal screen and observed state; screen text is not a correlated agent answer.", schema: { seat: z.string(), lines: z.number().int().min(1).max(2000).optional() }, argv: (a) => ["com8", "seat", "read", a.seat, "--lines", String(a.lines ?? 40)] },
  { name: "com8_seat_state", desc: "Observe a seat's terminal state. Unknown means the driver could not establish its state, not that it died.", schema: { seat: z.string() }, argv: (a) => ["com8", "seat", "state", a.seat] },
  { name: "com8_seat_bind", desc: "Bind a live pane to a claimed identity. A pane bound to another name is refused. Relay requires explicit opt-in for this server and pane process. Opt-in during a keyboard send is refused. Check unread mail and task results before re-enabling relay to avoid duplicate work.", schema: { seat: z.string(), name: identityName, relay: z.boolean().optional() }, argv: (a) => ["com8", "seat", "bind", a.seat, a.name, ...(a.relay ? ["--relay"] : [])] },
  { name: "com8_seat_interrupt", desc: "Send Escape to the selected seat using the existing driver. The identity and saved messages remain.", schema: { seat: z.string() }, argv: (a) => ["com8", "seat", "interrupt", a.seat] },
  { name: "com8_seat_kill", desc: "Terminate the selected terminal pane when explicitly requested. This does not delete its durable identity or saved state.", schema: { seat: z.string() }, argv: (a) => ["com8", "seat", "kill", a.seat] },
  { name: "com8_model_list", desc: "List locally configured model connections without credentials or network calls. Use the exact connection name with com8_spawn model_connection when the user selects a model such as GLM.", schema: {}, argv: () => ["com8", "model", "list", "--json"] },
  { name: "com8_model_doctor", desc: "Check a configured model's authenticated catalog access and model ID. This sends a discovery request to its configured endpoint; it does not perform inference or prove a coding client works.", schema: { name: identityName }, argv: (a) => ["com8", "model", "doctor", a.name, "--json"] },

  // Bus mailbox & retirement tools (appended to preserve tools/list contract order).
  { name: "bus_inbox", desc: "Read messages from a local bus mailbox without consuming or acknowledging them. Defaults to unread messages; set all: true for full history or tail for the last N matching messages. Zero network calls.", schema: { target: busTarget.optional().describe("registered mailbox name or agent ID (optional only when strictly one registered mailbox exists)"), hub: z.string().optional().describe("connected broker origin, or local; selects this operation only"), all: z.boolean().optional().describe("include already-acknowledged messages"), tail: z.number().int().min(1).max(1000).optional().describe("return only the last N matching messages") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "inbox", ...(a.all ? ["--all"] : []), ...(a.tail !== undefined ? [`--tail=${a.tail}`] : []), "--json", ...(a.target ? ["--", a.target] : [])] },
  { name: "bus_ack", desc: "Explicitly acknowledge unread messages in a local bus mailbox registered by this session, advancing cursor.json monotonically and updating unread summary counts. Requires explicit target and either through (sequence number) or all: true. Zero network calls.", schema: { target: busTarget.describe("registered mailbox name or agent ID owned by this session via bus_register"), hub: z.string().optional().describe("connected broker origin, or local; selects this operation only"), through: z.number().int().min(0).optional().describe("acknowledge messages up through this sequence number"), all: z.boolean().optional().describe("acknowledge all currently stored messages") }, refusal: busAckRefusal, argv: (a) => { const resolved = resolveClaimedBus(a).entry; const hub = resolved ? resolved.hub : a.hub; const target = resolved ? resolved.id : a.target; return ["bus", ...(hub ? [`--hub=${hub}`] : []), "ack", ...(a.through !== undefined ? [`--through=${a.through}`] : []), ...(a.all ? ["--all"] : []), "--json", "--", target]; } },
  { name: "bus_wait", desc: "Wait for unread messages in a local bus mailbox (for Antigravity and headless sessions without a native socket push). Returns unread mail immediately or blocks locally with zero network calls while the bus worker polls the hub. Acking waits and takeover require an explicit target registered by this session via bus_register (kind: mailbox or antigravity). Mail is acknowledged only after this server receives stdout and the call has not been cancelled; if cancelled before arrival, nothing is acknowledged and the next wait delivers it again (deduplicate by msg_id). Because a late cancel/timeout right after stdout reaches this server can still acknowledge that batch, check bus_inbox once after a cancelled or timed-out wait, or use strict two-phase acknowledgement (no_ack: true followed by bus_ack with through: SEQ).", schema: { target: busTarget.optional().describe("registered mailbox name or agent ID (required for acking wait or takeover; must be registered by this session via bus_register)"), hub: z.string().optional().describe("connected broker origin, or local; selects this operation only"), timeout: busWaitSeconds.optional().describe("seconds to wait, 0 to 86400 (default 60)"), no_ack: z.boolean().optional().describe("return unread messages without advancing the read cursor"), takeover: z.boolean().optional().describe("replace an existing waiter holding wait.lock (requires target owned by this session)") }, refusal: busWaitRefusal, pull: () => true, ackOnStdin: (a) => a.no_ack !== true, argv: (a) => { const needsOwnership = a.no_ack !== true || a.takeover === true; const resolved = needsOwnership ? resolveClaimedBus(a).entry : null; const hub = resolved ? resolved.hub : a.hub; const target = resolved ? resolved.id : a.target; return ["bus", ...(hub ? [`--hub=${hub}`] : []), "wait", `--timeout=${a.timeout ?? 60}`, ...(a.no_ack ? ["--no-ack"] : []), ...(a.takeover ? ["--takeover"] : []), "--json", ...(target ? ["--", target] : [])]; }, timeoutMs: (a) => ((a.timeout ?? 60) + 30) * 1000 },
  { name: "bus_retire", desc: "Retire a bus agent owned by this device, leaving every bus, stopping worker heartbeats/polling, removing its unread summary entry, and releasing registration quota. History is kept and the same session can register again.", schema: { target: busTarget.optional().describe("self (default), registered mailbox/agent name, or agent ID"), hub: z.string().optional().describe("connected broker origin, or local; selects this operation only") }, argv: (a) => ["bus", ...(a.hub ? [`--hub=${a.hub}`] : []), "retire", "--", a.target ?? "self"], result: releaseClaimedBus },

  { name: "codex_run", desc: "Run one local Codex task in a read-only sandbox. Pass model or effort to request them for this turn. Returns JSON with request_id, status and, on completion, thread_id and reply. Output fields requested_model and requested_effort record caller choices without verifying what ran. Repeat the same options to retrieve a saved request. Resume requires native ownership, the latest completed request ID for this thread and the same directory. No tmux seat or bus registration.",
    ...nativeTurn("codex", "run") },
  { name: "codex_result", desc: "Read a saved codex_run or codex_submit status or reply by request ID after a disconnect. Never launches a worker.",
    schema: { request_id: nativeRequestId }, argv: (a) => ["codex", "result", "--request-id", a.request_id] },
  { name: "com8_ask_strict", desc: "Require an explicit reply to a durable task using the exact token, declared sender and return route. Check target, from and via. Names are self-reported. Never fall back to an ordinary ask.", ...askTool(true) },
  { name: "agy_run", desc: "Run one Antigravity CLI turn in plan mode with the provider's configured tools and permissions. Use a trusted local project. Returns JSON with request_id, status and, on completion, conversation_id, model, num_turns and reply. An identical retry recovers the saved status. Resume requires native ownership, the latest completed request ID for this conversation and the same directory. No seat, registration or automatic wake.",
    ...nativeTurn("agy", "run") },
  { name: "agy_result", desc: "Read an Antigravity turn by local request ID without starting or resuming a conversation.",
    schema: { request_id: nativeRequestId }, argv: (a) => ["agy", "result", "--request-id", a.request_id] },
  { name: "native_owner", desc: "Check local ownership from a completed request ID. Returns owner (native, terminal or uncertain), head_request_id, dir and provider session ID. workspace_bound means a directory identity was saved. workspace_current checks that identity now. Resume and transfer recheck it. submit_version 1 indicates background submission support. Never launches a client.",
    schema: { provider: nativeProvider, request_id: nativeRequestId.describe("any completed request ID for this session") },
    argv: (a) => [a.provider, "owner", "--request-id", a.request_id] },
  { name: "native_handoff", desc: "Irreversibly transfer a native session to terminal ownership once. Use the latest completed request ID. This never launches a client. Only a successful transfer returns terminal_argv for separate launch in dir. Native resume cannot be restored for this session. Saved results remain readable.",
    schema: { provider: nativeProvider, request_id: nativeRequestId.describe("latest completed request ID for this native session") },
    argv: (a) => [a.provider, "handoff", "--request-id", a.request_id] },
  { name: "codex_submit", desc: "Start one bounded local Codex task in a read-only sandbox. Returns a reservation before the answer. Keep the unique request_id and call codex_result after disconnect or to check completion. Use the same directory and latest native request ID to resume. No terminal or automatic reply.",
    ...nativeTurn("codex", "submit") },
  { name: "agy_submit", desc: "Start one bounded Antigravity plan-mode turn in a trusted local project using the configured tools and permissions. Returns a reservation before the answer. Keep the unique request_id and call agy_result to check completion. Resume requires the latest native request in the same directory. No terminal or automatic reply.",
    ...nativeTurn("agy", "submit") },
];

export async function runServe(argv = []) {
  // A client starts this server with no arguments. Help must not start it: it would wait on stdin for a client.
  if (argv.some((a) => a === "-h" || a === "--help")) {
    console.log("Usage: com8 serve\nRun COM8's MCP server on stdin/stdout. Claude Code, Codex and Antigravity CLI start it from the\nCOM8 plugin; it is not an interactive command.\n  -h, --help  show this help");
    return;
  }
  const server = new McpServer({ name: "communicate", version: packageVersion }, { instructions: INSTRUCTIONS });
  for (const t of TOOLS) {
    server.registerTool(t.name, { description: t.desc, inputSchema: t.schema }, async (args, extra) => {
      const a = args ?? {};
      try {
        const refusal = t.refusal?.(a);
        if (refusal) return fail(new Error(refusal));
        const timeoutMs = t.timeoutMs ? t.timeoutMs(a) : undefined;
        const out = t.pull?.(a) ? await runPull(t.argv(a), timeoutMs, extra?.signal, { ackOnStdin: t.ackOnStdin ? t.ackOnStdin(a) : true }) : await run(t.argv(a), timeoutMs, t.stdin?.(a));
        return text(t.result ? t.result(out, a) : out);
      } catch (e) { t.failure?.(e, a); return fail(e); }
    });
  }
  // A client that has closed this server's input can be handed nothing more.
  for (const event of ["end", "close"]) process.stdin.on(event, () => endPulls("the client closed this server's input"));
  await server.connect(new StdioServerTransport());
}
