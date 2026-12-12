# CLI and delivery semantics

`com8` is the product entry point; existing `communicate` operations retain their
meaning. Resolve names within the selected address space. Failure must not create
a substitute agent or target another route silently.

| Operation | Meaning |
|---|---|
| `com8 claim NAME` | Persistent identity with saved messages; no model launch implied. Binds no session (see below). |
| `com8 spawn NAME --cli claude --cwd DIR` | Start and bind an execution. |
| `com8 spawn NAME --cli codex --model-connection CONNECTION` | Start the client using an explicitly selected model connection (v0.5). |
| `com8 model list --json` | Inspect configured model connections without exposing keys. |
| `com8 model doctor CONNECTION --json` | Check the selected API catalog; no inference test. |
| `com8 model run CONNECTION --cli claude` | Launch the client with that model, preserving ordinary defaults. |
| `com8 send NAME MESSAGE` | Durable mail. |
| `com8 inbox NAME` | Stored JSONL inbox; reading does not imply acknowledgement. |
| `com8 ask [--strict] NAME --from ASKER --timeout SEC --json -- QUESTION` | Wait for a durable reply. Use `--strict` to require the supplied token, expected sender and return route. |
| `com8 ask-strict NAME --from ASKER --timeout SEC --json -- QUESTION` | Require a strict reply using a command that an older CLI will refuse. |
| `com8 seat ls` | Execution endpoints for the configured seat driver. |
| `com8 seat ls --json` | Seats plus the configured tmux selector and observed server socket/PID. |
| `com8 seat spawn --json -- 'bash --norc --noprofile'` | Start a seat and return its pane ID and server coordinates. |
| `com8 bus register [--bus NAME] [--kind claude\|codex\|mailbox\|antigravity] [--name NAME] [--session ID] [--allow-from PAT] [--allow-untrusted]` | Attach the exact current Claude/Codex session or register a durable local bus mailbox adapter (`mailbox` / `antigravity` alias; requires explicit `--name` or `--session`), with optional local sender allowlist and auto-accept guardrail override. |
| `com8 bus inbox [TARGET] [--hub URL] [--all] [--tail N] [--json]` | Non-consuming peek of unread (or `--all`) messages in a local bus mailbox; zero network calls. Text output frames peer bodies safely with `com8_text.shown` + provenance banner. |
| `com8 bus ack [TARGET] [--hub URL] [--through SEQ \| --all] [--json]` | Explicitly advance a local bus mailbox read cursor (`cursor.json`) monotonically and refresh `meta.json` / `summary.json`; zero network calls. |
| `com8 bus wait [TARGET] [--hub URL] [--timeout SEC] [--ack-on-stdin \| --no-ack] [--takeover] [--json]` | Return unread bus mailbox messages immediately or block locally until new mail arrives (at-least-once print-then-ack or `--ack-on-stdin` 8s `ok` handshake, single-consumer `wait.lock`, zero network calls). |
| `com8 bus register-service` | Intentionally publish a configured application service; see [service adapters](SERVICE-ADAPTERS.md). |
| `com8 bus agents --json` | Registered sessions on that broker (peer-authored names, descriptions, and device labels are sanitized/wrapped as untrusted). |
| `com8 bus send ID --bus NAME [--from AGENT] -- MESSAGE` | Bus delivery with membership checks (`--from` accepts registered Claude, Codex, or mailbox agent names/IDs). |
| `com8 bus reply MSG_ID [--from AGENT] -- ANSWER` | Reply within an existing bus conversation (`--from` accepts registered Claude, Codex, or mailbox agent names/IDs). |
| `com8 bus reader-status MSG_ID --hub URL --bus NAME --target AGENT_ID [--wait SECONDS] [--json]` | On the receiving device, [inspect one opt-in Codex dispatch](IDLE-CONTINUITY.md#check-which-message-the-reader-picked-up). Reads existing local state and a running Codex server. An unconfirmed assignment stays unknown. |
| `com8 bus retire [TARGET]` | Leave every bus, stop worker heartbeats/polling, clear any mailbox summary entry, and release registration quota. |
| `com8 bus worker install\|uninstall\|status [--dry-run]` | Manage the supervised outbound bus worker (macOS `com.communicate.bus-worker` LaunchAgent or Linux `com8-bus-worker.service` systemd user unit). |
| `com8 native codex run --request-id ID --dir DIR [--resume PRIOR_ID] [--model MODEL] [--effort LEVEL] --stdin` | Run a local read-only task and [save the answer and requested settings](CODEX-RUN.md). |
| `com8 native codex result --request-id ID` | Retrieve the saved status and answer without launching a worker. |
| `com8 native agy run --request-id ID --dir DIR [--resume PRIOR_ID] [--model MODEL] [--effort LEVEL] --stdin` | [Start or continue an Antigravity consultation](ANTIGRAVITY-RUN.md) in plan mode. |
| `com8 native agy result --request-id ID` | Read an Antigravity status or reply without running a provider. |
| `com8 native agents` | Existing native socket/SSH routing table. |
| `com8 native route NAME MESSAGE` | Native session route. |
| `com8 profile preview --terminal --mesh` | Preview optional configuration. |

Run `com8 start` for an unmanaged daemon or `com8 setup --service` for persistence.
`com8 stop` returns once the daemon has exited and its control socket no longer
answers, so a `com8 start` right after it starts a new one. It waits at most 20
seconds (`--timeout SEC` changes that); a daemon that has not exited by then is
reported, with exit status 1, and is not signalled.
A supervisor may restart a managed daemon after `com8 stop`. `com8 uninstall`
removes the owned service, client integrations and executable links while preserving
saved identities, mail, histories and credentials. `--no-clients` preserves client
registrations during removal, but still removes owned executable links; it is not
a daemon-only operation. Legacy `com8 daemon install|uninstall` and
`communicate com8 install|uninstall` refuse service changes because they lack the
managed lifecycle's ownership record. Use `com8 setup --service` for persistence.

`com8 daemon pair USER@HOST` enrolls another of your devices. It discovers the far
daemon in this order: an installed COM8 release (`~/.local/share/communicate/current`,
run through its own `com8` CLI and upgraded only by `com8 update` there), a kernel
pair itself staged earlier, then `communicate` on the remote PATH. It never stages a
kernel over an installed release, never overwrites a service definition it did not
write (the fix is `com8 setup --service` on that device, or `--no-persist`), and
backs its own previous definition up beside it before refreshing it.

To link with another person's COM8, exchange cards. `com8 connect --invite`
prints this device's card as a code; the other person runs
`com8 connect @HANDLE --code CODE`. `com8 federate invite` and
`com8 federate accept PEER --card CARD --yes` exchange the same card by hand.
Both accept paths check a card the same way: a signed (v2) card must verify,
and an unsigned (v1) card is refused unless you pass `--allow-unsigned`, which
prints a warning.

A v2 card is signed by the key it carries. A valid signature therefore proves
only that the card's fields (handle, device, address, inbound path) were not
changed after it was signed. It does not prove who made the card: anyone can
create a key and sign a card with it. What confirms who you are linking with is
the fingerprint printed on acceptance: check it with that person out of band,
in person or over a channel you already trust, before relying on the link.

Model connections configure execution, not identity or bus membership. See
[model connections](MODELS.md) for private setup, client requirements and
qualification limits. These commands require release 0.5 or later
(0.6.0 is the first COM8-named release).

## Receipts

- **Stored:** the identity's message store or broker accepted the message durably.
- **Submitted:** a provider socket, queue or terminal accepted input; retain any
  uncertainty about consumption.
- **Replied:** a response correlated to the request arrived.

When sending from a bus mailbox, save the hub, bus, mailbox ID, worker ID and
send receipt. After a disconnect, run `com8 bus --hub URL inbox MAILBOX_ID --all --json`
to read retained mail without advancing the cursor. Verify the hub and bus.
The local `agent_id` and broker `target` must both identify the receiving mailbox.
Match `sender.id` to the worker ID in the send receipt's `target`. Require the
integer `correlation_version` 1 on both records, the receipt's `conversation_id`,
and `in_reply_to` equal to the receipt's `id`. Deduplicate by `msg_id`. The
mailbox preserves missing fields, nulls and malformed versions separately.
Leave these unverified, including boolean and floating-point values that
some languages compare equal to 1. Save the result
before acknowledging it because compaction can remove acknowledged mail.

A session with a socket has its mail pushed, and the identity's read cursor moves
when the socket accepts it. A Claude Code session is pushed a name's mail when it
carries the name natively (its `/rename` name, which `com8 adopt NAME --pane %ID`
also sets) or when it claimed the name for itself with the `com8_claim` MCP tool:
that claim binds the name to the session that runs the tool's server, with no
rename. The tool runs `com8 claim NAME --mcp-session PID` with its server's parent
as PID; the command checks that PID is one of its own parent processes, and the
daemon binds only a live session whose record Claude Code wrote, by the process
that runs at that pid now (its start time is read and compared). A claim without
the flag binds nothing: one typed in a shell, and the claims that spawn, ask and
arriving mail make. The flag guards against a mistaken binding, not a deliberate
one: a command in a session's Bash tool that passes `--mcp-session` with that
session's pid binds it, and the daemon's control socket trusts any process of the
same user, as it does for pulls, reads and releases.

A live Claude Code session that carries the name natively is pushed first, ahead
of any sidecar another program planted under the name whatever their start times
(the collision rule chooses only among Claude Code sessions), then the session the
claim bound, and only then a planted sidecar. A name that another live session already receives is
refused to a second session, exit status 4; it may have the name once the first
releases it or ends. So is a name another agent is pulling, while its
`com8 wait --unread` runs (between two pulls the name looks free). The claiming
session's own pull does not refuse its claim: one its MCP server runs (the
server's host is that session), or one typed in its shell with only shells and
command-line wrappers between it and the session. The claim binds, and that pull
then ends, as the mail is pushed from then on. A pull by another agent the session
started from its shell (a headless Codex, a script under python or node) still
refuses the claim. A name bound to
a worker's seat (by spawn or `seat bind`) belongs to the agent in that seat: its
own claim from inside the seat is a plain claim, and a claim through any other MCP
server is refused. After such a refusal that server neither reads nor pulls the
name's mail. A name that a sidecar planted by another program holds (an older
daemon's `communicate-homi` sidecar, say) is claimed plainly, with no binding, as
0.7.0 claimed it, and such a sidecar never takes a bound session's mail.

The binding ends when the name is released or moves to another device, when a seat
is bound to it, and when the session's process ends; a record left behind by a
crash, at a pid that a later process now has, is not that session. While the
process shows another conversation (`/clear`, `/resume`) the binding is set aside,
and it holds again if that conversation returns. `com8 status --json` shows it as
the identity's `bound_session`. A claim through MCP that binds no session says so
and why (under Codex or Antigravity, or with a daemon that predates binding) and
how the name's mail reaches its agent instead: typed into its seat when the relay
is on, pushed to the session that carries the name natively, or by a pull. Claude Code subagents use their session's MCP server, so a
subagent's `com8_claim` binds the main session: mail to that name keeps waking the
main conversation after the subagent has ended.

A reply to a `com8 ask` is stored in the asker's inbox and pushed to the asker's
session, also when the waiting ask returned it: the ask's caller may have gone, so
a reply is never dropped, and a session that asked may see the answer twice. A
delivered ask ends with how to answer:
`communicate com8 reply TOKEN "<answer>" --from NAME`, and the `com8_reply` MCP
tool with its arguments `token`, `from` and `message`.

For assignments, use `com8 ask-strict` or MCP `com8_ask_strict`. Both
require a correlated reply without an extra option. Before sending, check
the connected server's `tools/list` for the exact name `com8_ask_strict`.
If absent, stop. Several builds report version `0.7.1`, and older servers
can discard `strict: true` on `com8_ask` and deliver an ordinary question.
Never retry a required match through that tool. The distinct command also
lets an older CLI or daemon refuse before dispatch. Updated clients still
accept `com8 ask --strict` and the `strict` option on `com8_ask`.

Confirm the intended device with `com8_status` and the identity with
`com8_agents`. For example, to pin a task to `reviewer` on the local
device `desk`, call `com8_ask_strict` with these arguments.

```json
{"target":"reviewer@desk","from":"controller","message":"Review this result","timeout":90}
```

Check `ok`, `strict` and `correlated` are true, `reply_mode` is `explicit`,
`target` is `reviewer@desk`, `from` is `reviewer`, `local_device` is
`desk` and `via` is null. For a remote task, pin the link in the target
and require that link in `via`. For qualified targets the named command
reads `local_device` from the daemon before delivery.
A fleet reply can qualify the sender with the link name.

The worker must send a nonempty answer
with the full return token and its expected name. For a linked device, the
arrival link, destination and correlation ID must match the original request.
The remote name `unknown` is reserved because older peers use it for missing
senders. Sender names are self-reported. These checks do not authenticate
the author. Claude and Codex consultations use the same strict matching.
A bare name can resolve to a known proxy. For a strict ask addressed to
`name@this-device`, a proxy to a different device is refused before sending.

Ordinary asks still accept plain mail as a best-effort answer to the oldest
unanswered ordinary request whose deadline has not passed. Linked peers
that both support question markers keep incoming questions out of that
fallback. An older peer may send a question as plain
mail. A successful JSON result includes the original `target`, declared
`from`, `via` (the incoming link, or `null` locally), `strict`, `reply_mode`
(`explicit` or `natural`) and `correlated`. Plain mail and explicit replies
that fail the full match have `correlated: false`. The outgoing `corr`
identifies the question even in that case. For a required match, check
that `strict` and `correlated` are both true and confirm the target.
Treat results from older daemons without those fields as unverified.
Use a positive, finite timeout in seconds. The reply deadline includes time
spent on delivery. Late replies remain in the inbox.

Pass `--from NAME` and `--timeout SEC` as separate arguments. The flags
`--strict` and `--json` take no values. The CLI rejects missing values and
forms such as `--strict=true` before sending. Put literal question text after
`--` to preserve words that look like options.

An agent without a socket pulls: `com8 wait NAME --unread`
hands over the mail the identity has not been given yet, or waits for the next
message. A plain `com8 wait` returns only mail that arrives after it starts and
moves nothing.

A pull is at-least-once. The daemon writes the unread mail to the caller and
counts it as delivered, moving the read cursor, only when the caller has
acknowledged it on the same connection; `undelivered` in `com8 status` falls
then, as it does for pushed mail. The command acknowledges after it has printed
the mail. Mail written to a caller that then went away, was stopped or could not
print it is not acknowledged, and the next pull hands it over again; so does the
first pull after a daemon that was killed between the two. A message can
therefore arrive twice, with the same `msg_id`, and none is counted as delivered
before the calling program has it (the older mail of a name's first pull, below,
is set aside at that pull and no longer counts as undelivered). An
acknowledgement says that the calling program has the mail, not that anybody has
read it.

Without `--json` the command prints each message as `FROM: TEXT`. A character
the output cannot carry, such as a lone surrogate or a byte of another encoding
that a sender passed on undecoded, is printed as its backslash escape, for
example `\ud800`; `--json` prints JSON escapes. A command that cannot print its
mail exits with status 1 and says why on standard error, unless nobody is left
to read what it prints.

An answer that hands mail over says in `more` how many messages are left unread,
and so does one that times out. A daemon started before this release, which an
upgrade leaves running until it is restarted, takes a pull for a plain wait and
answers without `more`. The command then prints and acknowledges nothing of that
answer, exits with status 2 and says to restart the daemon (`com8 stop`, then
`com8 start`); through MCP the call fails with the same words. The command can
tell only once that daemon answers: when new mail arrives, or when the wait
times out. After the restart, a name with no record of what it has read is not
handed the mail that arrived before it: `earlier` counts it, and
`com8 inbox NAME` shows it.

A program that passes the mail on runs the command with `--ack-on-stdin` and
writes a line `ok` to its input within 8 seconds after the mail was printed.
What is already on that input when the command begins to print is discarded,
but an `ok` written while the mail is still being printed counts: the program
writes it only once it has read the whole answer. Without that line in time no
acknowledgement is sent, or sending it failed, and the command exits with status
3: the mail was printed, is not counted as delivered, and is handed over again.
Once the acknowledgement has been sent the command exits 0, also when the daemon
is slow to confirm it, since the mail may be counted by then.
The MCP tool works this way, and does not write `ok` for a call that has already
ended: cancelled by its client, past the tool's own time limit, or cut off
because the client closed the server's input or the server is exiting. One gap
remains there: a call that ends in one of these ways in the moment after its
answer reached the tool server, tens of milliseconds as a rule, may have been
acknowledged, and then its mail is not handed over again. `com8 inbox` still
shows that mail.

One answer carries at most 100 messages and about a megabyte of the inbox, but
at least one message while any is unread, however long that message is. `more`
in the answer counts the unread messages left, so pull again at once. A name
claimed with an empty inbox has a record of what it has read from its claim, so
its first pull hands over all the mail sent to it since. A name with no such
record and mail already in its inbox, such as one that was sent mail under an
earlier release, is not handed that older mail. Its unread mail starts at its
first pull, whatever becomes of that call, and every answer carries `earlier`,
the number of older messages, until a caller has acknowledged one, or until that
mail is handed over instead; an answer with nothing else to hand over comes at
once with no message. `com8 inbox NAME` shows the older mail.

A `com8 move` takes with it a name's record of what it has read, as it stands
when the name leaves the device. A push or a pull that is handing the name mail
at that moment is let finish first, for up to 45 seconds; if one is still going
then, the name has not left and the move says so, so it can be tried again.
With a record, a notice of older mail that was still open is not carried: that
mail counts as delivered on the new device and is not announced again, there or
on the device it left when a move brings the name back with a record. If the
move fails after the name has left, the device it left keeps the notice, for the
name claimed there again. A name moved without a record arrives without one. If
it already has older mail set aside on the new device, what it brings arrives
unread and is handed over. Its first pull on the new device is a first pull like
any other: the mail it brought is announced as older mail and not handed over as
a whole history, and mail that arrived there meanwhile is handed over. If mail
had already been delivered to the name on the new device, the mail it brings
arrives unread and is handed over. A session that holds such a name is pushed
all of its mail, as before, and mail it was pushed is not announced later as
older mail.

Only a locally claimed identity can pull mail. The daemon refuses
`wait --unread` while a launch is in progress, a container or keyboard
relay owns delivery, or a live session receives mail through its native
name or `com8_claim`. The daemon repeats these checks while a pull waits.

For an ordinary session, a pull can take held mail while the session is
offline. A managed Claude launch keeps its route even when the session
record disappears. The daemon refuses the whole pull and leaves the cursor
unchanged, including when a managed route appears during a session check.
Use `com8 inbox NAME` for inspection. Once the original route is verified
and ready again, queued mail drains in order. A plain wait skips pinned
questions. After release and reclaim, a pull can receive a quarantine
marker and later mail. Only its acknowledgement advances the cursor.

One caller at a time pulls for a name. A second caller is refused: at once when
the holder ends its wait in the ordinary way, and otherwise after about 12 to 17
seconds, or when its own timeout ends if that is sooner. A caller that arrives
while the holder is being handed mail first waits for that to end, whatever its
own timeout, which can take about 42 seconds. The command itself gives up after
its timeout plus 30 seconds without an answer, so with a timeout under about 12
seconds it can give up first: it says that com8 did not answer, exits with
status 1, and nothing is handed to it after that. A later call takes the name
when nobody holds it. The second caller takes the holder's place only if the
holder is found gone in that time: it closed its connection, took nothing of a
write for 2 seconds, did not take a whole answer within 30 seconds, or did not
acknowledge within 10 seconds. A holder that is stopped but still connected
keeps the name until mail arrives for it, which it then fails to acknowledge, or
until its own wait ends. A caller that was waiting behind such a holder is then
handed the mail. The command ends itself, with nothing taken, when nobody is
left to read what it prints, and a signal sent to it ends the pull.

The control socket has no proof of who holds a name: any process of this user may
pull for a local identity when nobody else is, as it may read its inbox or
release it. Pulling another identity's mail makes that agent miss it. Through MCP
a pull is accepted only for a name claimed through the same server. A claim of a
name that is already claimed succeeds, so this stops a mistaken pull, not a
deliberate one. A pull lasts at most a day, and a plain wait through MCP at most
600 seconds.

A sender is told `routed: live` when its mail was pushed to a session by the time
the send returned, and `routed: inbox` otherwise, also when a waiting pull has
already taken it.

Not every transport implements every level. Legacy weak reply fallbacks are not
strong correlation. Codex queue success does not establish wake or consumption by
the exact session. See [what starts another turn](IDLE-CONTINUITY.md) for
the checks that distinguish queue acceptance, a live reader and a worker reply.

Native filesystem/SSH trust, broker membership, and remote seat control are separate
capabilities. A bus invitation does not authorize arbitrary shell control. A pane
is not a container; select isolation explicitly when needed.

## Verify a new worker

For a built-in `--cli claude` or `--cli codex` launch, the CLI resolves the
executable on its own PATH before sending the command to the daemon. This
avoids selecting another installed version on an older tmux server. An
explicit `COM8_CLAUDE_CMD`, `COM8_CODEX_CMD`, model connection or raw
command owns its executable selection. Codex still needs its exact native
thread ID for queue delivery.

`com8 spawn reviewer --cli claude --cwd "$PWD" --json` passes the name at
launch. Automatic adoption observes the seat without typing into it. Use
a Claude client that supports `--name`. A custom Claude command must set
its own matching name. Older daemons reject the new verified launch
operations. Use a matching CLI and daemon and leave active workers intact.

Check `adopted` and `adoption.status` in the JSON result. A seat can start
successfully while the client is still on a trust or login screen. A
`verified` observation requires an empty composer and a single live Claude
endpoint in the launched pane's process tree. The result includes the PID
and session ID observed at verification. Recheck the current route before
sending work. Only a correlated answer demonstrates that the worker
handled the request.

The daemon holds mail during launch and while it cannot confirm the route.
`blocked` covers login and approval menus. `timeout` means the client did
not become ready within the boot window. For either, inspect the returned
seat on the recorded tmux server. When the prompt clears or work finishes,
run `com8 spawn reviewer --recheck --json` with the original name. This
observes the same pane without starting a client or sending keys. A
successful check lets the daemon drain held mail. A Claude worker started
by an explicit `restart` also needs a recheck. Restart binds a live replacement
and records its server and pane process together. It retires the previous pane
only when idle, still owned and on the same server as the replacement.
A saved record without a pane PID or complete server identity leaves the
old pane running. The CLI refuses a daemon without guarded restart support.
If the bind fails, inspect the returned pane before retrying. An unbound
replacement may still be running.

Manual `seat bind` requires a live pane ID on the configured server and
refuses a pane already bound to another name. Binding keeps the saved restart
command but gives restart no authority to retire the manually selected pane.
Keyboard relay consent applies to the measured server and pane process.
Older relay records without those observations hold mail until the owner
checks the pane and explicitly binds it again with `--relay`.

`wrong_session`, `changed` and `ambiguous` require investigation. Inspect
`com8 status --json` and the saved messages with `com8 inbox NAME` before
retrying. Rebinding a pane cannot confirm a Claude launch. An explicit
`com8 adopt NAME --pane %ID` can rename a session through its empty
composer and is separate from launch verification.

A Claude `fan` group includes only verified members. A later `consult`
can recheck a blocked consultant and refuses a different command, model
connection or previously verified conversation. Claude and Codex consultations
require a nonempty answer with the full reply token and expected sender name.
Names are self-reported. A Codex seat still needs a delivery path. For
either provider, the CLI refuses a daemon without full-token support.

A queued native Claude question stays pinned to its original route. While
the managed session is unavailable or blocked, mail waits. When a verified
replacement takes over, COM8 archives the stale question and continues
with later mail. A replacement relay or a pull after reclaim can also
quarantine a native question. Look for `consult_state: "quarantined"` and
the original message ID in `com8 inbox NAME`. The complete record stays
on that device under `$COM8_STATE/mail/NAME/quarantine/` in the file named
by `consult_archive`. The archive does not count as a delivered answer.
If a write left an incomplete JSON object, COM8 saves the fragment in
the same directory. A `mail_state: "damaged"` marker names the file in
`archive`. Automatic delivery withholds the fragment because the missing
part might contain the route pin.

## Terminal server coordinates

COM8 normally uses the named tmux server `com8`; ordinary `tmux` may use a
different server. `%2` on one server can be a different pane on another. Use
`com8 seat ls --json` or a JSON spawn receipt to inspect `tmux_server.socket_path`
and `tmux_server.pid`. External tmux inspection must select that exact socket,
for example `tmux -S /exact/observed/socket list-panes -a`. Do not switch the
daemon's server to make a stale pane reference resolve. Coordinates apply only
on the reported device during that server's lifetime; a VM restart ends running
seats even though durable identities and mail persist.

`seat spawn` accepts `--json`, `--cwd`, `--name`, and `--device`. Quote a complete
shell command or put command arguments after `--`; arguments after this separator
belong to the program, including its own `--json`. Unknown COM8 options fail
before creating a seat. JSON output describes the launch and selected server;
use `com8 seat state %ID` and the provider's native route to verify readiness.

## Checking terminal input

`com8 seat send %ID -- TEXT` can execute commands. For each send attempt the
updated daemon stages literal input once, presses Enter at most once, then
only observes the terminal. Calling it again starts another attempt.
This applies to all seats, including shells. Update the daemon driving the pane
to get this behavior. A new CLI can translate an older daemon's staged error
but cannot prevent that daemon from pressing Enter again.

| Exit | What to do |
| --- | --- |
| 0, `sent` | Check the actual task result. With the updated daemon, tmux acknowledged one Enter and two consecutive clear samples each differed from the pre-send screen. Older daemons can report `sent` without observing a change. |
| 1 | Check the reported error, such as a missing seat or a refused link. |
| 2, `Submission unknown` | The task may already be running. Inspect `com8 seat read %ID` and independent task output. Never automatically repeat the text or Enter. |

The daemon takes a baseline of the full visible pane before staging. If
the baseline is unreadable or blank it refuses to type. After Enter it looks for
an empty prompt and checks for a wrapped draft, paste marker or permission
menu. It counts shell prompts and command echoes only when it observed a
known shell before staging. It schedules up to 6.3 seconds of waits including
staging. A startup banner alone or a single clear frame at the deadline leaves
submission uncertain. A custom prompt may go unrecognized. An echoed prompt
can also look like a draft even while a tool runs.

An identical prompt can mean the client has yet to process the input or
that it finished without leaving any visible output. Either way, an unchanged
screen gives `Submission unknown`. Returning to the original screen resets the
count of consecutive clear samples. Whitespace changes alone do not count.
For interactive clients, both samples must also show changed, nonempty text
above the prompt. A different footer, a moving progress indicator below the
prompt or a change to a horizontal rule cannot establish that. If a banner
or draft disappears and leaves only an empty prompt or a fragment of the
old text, submission remains uncertain. This can also happen if a client
repeats an earlier answer.
The receipt field `screen_changed: true` records a visible difference only.
Unrelated output can change the screen too.

The daemon can report `enter_acknowledged: true` with `delivery_verified: false`
even on exit 2. This records tmux accepting the key. Only independent task
evidence can establish what the application did. A lost reply may leave no
keypress evidence at all.
COM8 has no verified Antigravity composer boundary. The MCP tool
`com8_seat_send` reports this uncertainty as an error with the same warning.

### Rebinding a keyboard relay

Before typing mail, the relay checks for an idle supported client with a
visibly empty prompt. A draft, menu or unrecognized prompt holds the mail
without typing. The relay can try again once the prompt is clear.

Before pressing Enter the relay checks the binding, foreground command and
visible input again. It withholds Enter if it sees a new menu or an unexpected
draft. These checks and the keystrokes are separate terminal operations.
The relay advances the cursor for a keyboard send only with a receipt showing
two clear samples that differ from the baseline.

The daemon refuses `seat bind %ID NAME --relay` if the opt-in overlaps a
keyboard send for that name, even when the requested pane is different.
Binding without `--relay` remains possible. It cannot recall keys already sent.

Before typing each message the daemon saves the binding with keyboard relay
off. If that write fails, it sends no keys. An unreadable or malformed
existing cursor also holds automatic relay mail. The live daemon can retry
these checks after storage recovers.

The daemon saves the opt-in again only after recording the cursor or
confirming that the driver refused input before typing. An uncertain send
or failed cursor write leaves the relay off. If the daemon exits between
the two saves, a restart retains the seat with keyboard relay off. A row
without a saved cursor advance stays unread even if the client accepted it.
If the last opt-in save fails, the running daemon can still serve later
rows. Check the restored setting after restart.

Check `seat_relay` and `undelivered` on the bound local entry in
`com8 agents --json` or `com8_agents`. The relay flag shows the live
setting. Older daemons may omit it. Compare `com8 inbox NAME` with the
actual task result before enabling the relay again.
The recipient can use `com8 wait NAME --unread` to collect and acknowledge
the unread batch. A later explicit opt-in can type any mail still unread,
including the same task. This recovery covers daemon interruption with intact
local files. A missing cursor is treated as a new mailbox. Losing or rolling
back local state can still cause repeats.
