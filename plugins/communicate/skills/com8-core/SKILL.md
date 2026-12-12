---
name: com8-core
description: Create persistent COM8 agents, select a configured model such as GLM to power Claude Code or Codex, give workers tasks and collect their answers. Use for creating a researcher, asking a worker to investigate, saved agent messages, or explicit terminal-seat control. Existing sessions and registered buses use their own routes.
---

# COM8 agents, messages and execution

The user states the outcome; you perform the COM8 operations with MCP tools or
the installed CLI. For example, "Create a Claude agent called researcher,
investigate the flaky test, and bring me its answer" is a request to complete
that workflow, not to hand the user a list of claim/start/send commands.

COM8 keeps existing mechanisms behind three explicit command paths. Select the
path that owns the target; a matching label in another path is not a substitute.

| Target | Commands | Meaning |
| --- | --- | --- |
| Durable identity | `com8 agents`, `claim`, `send`, `ask`, `inbox` | A persistent name with saved messages and optional current execution. |
| Existing native session | `com8 native agents`, `route`, `ask`, `codex queue` | An exact supported Claude Code socket or Codex queue target; no pane required. |
| Bounded local Codex task | `com8 native codex run`, `com8 native codex result` | Read-only execution, saved reply and exact thread resume by request ID. |
| Local Antigravity consultation | `com8 native agy run`, `com8 native agy result` | Plan mode, provider tools and exact conversation continuation. |
| Registered bus agent | `com8 bus status`, `register`, `agents`, `send`, `reply` | Exact registrations under the selected hub's membership rules. |
| Terminal seat | `com8 seat spawn`, `read`, `send`, `state`, `bind` | Explicit terminal control on the configured tmux server or granted remote link. |

`communicate com8` is the kernel's subcommand spelling of `com8`; `communicate`
and `communicate bus` keep their own meanings. The previous release's command,
MCP tool and skill names are not aliased. The plugin identifier remains
`communicate@communicate`.
MCP tools `com8_*` expose durable identities/seats; existing `bus_*` and native
tools retain their meanings. `com8 profile` is optional terminal/mesh setup;
do not alter shell or desktop settings to satisfy a messaging request.

## Choose a workflow, a fresh reader or a returning specialist

Ask what the next step needs. A workflow can reproduce a calculation from
pinned inputs. For a second opinion, give a fresh helper the evidence and
withhold the proposed answer. Explore independent approaches in parallel
when useful. Each helper can run workflows or recruit further help.

When a result depends on an earlier choice that the artifact omits, check
whether the original conversation is resumable. Inspect the installed tools,
the exact session or request, its current owner and the workspace. Resume that
conversation if available. A new agent with the same name starts with different
context. If the original is gone, give a successor the inputs, one failed
approach, a runnable check and the open question. Identify it as a successor.

Use a terminal seat for work that needs an interactive client. For recurring
questions, preserve a route back to the worker. If other people need to reach
it, have the helper register itself on the intended bus and return its exact
agent ID. Test the route after idle with a new question about the earlier work.
Check who replied and which request they answered. Label a parent's relay
explicitly. A live mailbox alone cannot establish wake or retained context.

## Start with the intended identity

Inspect `com8 status --json` before assuming the local daemon is available.
If a requested local identity or agent operation needs it, start the daemon
with `com8_start` / `com8 start`; no separate user command is needed. Inspection
alone does not start it, and neither action joins a remote bus.
`com8 agents --json` lists durable identities and their observed bindings.

## Your own name in a Claude Code session

`com8_claim` claims a name for the session that calls it. In a Claude Code
session it binds the name to this session: mail to the name is pushed into the
session through its live socket, with no `/rename` and no `com8 adopt`.
Check for a correlated reply before reporting that the worker handled it.
`com8 status --json` shows the binding as the identity's `bound_session`. A live
session that carries the name natively is pushed first, and a name that another
live session already receives is refused. The binding ends when the name is
released or moves, when a seat is bound to it (`com8_spawn` binds one), and when
this session's process ends. `/clear` or `/resume` to another conversation sets
it aside until that conversation returns: in a new conversation or a restarted
session, claim the name again. A `com8 claim` in a shell binds nothing unless it
passes `--mcp-session` with this session's pid, which only the tool should do.
A subagent's `com8_claim` binds this whole session, since subagents share its MCP
server: give a subagent's per-task sender a name you are content to be woken for.
Under Codex or Antigravity nothing is bound, and the claim says so; pull with
`com8_wait` and `unread: true`. A worker's name comes from `com8_spawn`,
never from your own `com8_claim`: a name bound to a worker's seat is refused to
any session but the agent in that seat, and this session then neither reads nor
pulls its mail.

## Delegate a bounded local Codex task

For a read-only question using the local Codex CLI,
call `codex_run` with a fresh `request_id`, absolute `dir`, and a `message`
that includes scope and evidence needed. No daemon, tmux seat or bus
registration is required. This path uses `--ignore-user-config`. To select
a Codex model ID or reasoning effort, verify `model` or `effort` in the
active schema and supply it on each turn. Check the corresponding
`requested_model` or `requested_effort` in the reply. Execution settings
remain unverified. Named model connections require a seat.
After a disconnect, call `codex_result` with the
same ID. Report the `reply` only for a completed request. To continue the
exact thread, pass its latest completed request ID as `resume` with a new
`request_id` and the same directory. See `communicate-codex` for CLI examples.

For Codex and Antigravity use `native_owner` to inspect ownership and
`native_handoff` to transfer the latest native request before opening a
terminal. Transfer ends native resume for the session. Read saved results
after a disconnect and reconcile any uncertain attempt before new work.

## Complete a durable agent task

1. Inspect daemon status and the durable roster. Reuse an intended existing
   identity when appropriate; do not overwrite an unrelated agent with the same
   name. Start the local daemon if needed for the requested work.
2. Use `com8_spawn` with the requested name, provider and project directory.
   If the user selected GLM or another model connection, inspect
   `com8_model_list` / `com8 model list --json` and pass its exact name as
   `model_connection` (`--model-connection` in the CLI). This chooses the model
   powering the coding client itself, not a consultation tool or a bus agent.
   If the requested connection is missing, explain the setup requirement;
   do not fall back to a paid subscription or another model.
   The seat driver creates its session when needed, on the daemon's configured
   tmux server (default: named server `com8`, session `com8-seats`). It does not
   require the human to start tmux or put their current terminal into a pane.
   Keep that server selection; do not replace it with the caller's ambient pane.
   Missing tmux/provider tools or provider sign-in are setup issues to report,
   not reasons to claim a model is running.
   Built-in selectors pin the executable found by the caller. Custom commands
   and model connections select their own clients. A custom Claude command must
   set the matching name at launch.
3. For Claude, inspect `adopted`, `adoption.status` and the identity's
   reported `route`, `seat` and `surface`. Automatic verification observes the
   composer, pane ancestry and live endpoint without sending keys. Check the
   returned PID and session ID before relying on the route. A usable native route is live and
   unambiguous; `ok:true` from spawning alone is insufficient. If adoption is
   incomplete, inspect that returned seat for startup, trust or login prompts.
   The daemon holds mail for unverified Claude launches. Once a blocked
   or timed-out worker is ready, use `com8_spawn` with its original name,
   `cli: "claude"` and `recheck: true` only, or use
   `com8 spawn NAME --recheck --json`. A recheck never launches a client.
   Check for held mail before resending. A restarted Claude worker also
   needs this check before the daemon will push mail to it.
   A question marked `consult_state: "quarantined"` in `com8 inbox NAME`
   was held back from a replacement. Its `consult_archive` identifies the
   saved record under that mailbox's local `quarantine/` directory. Confirm
   the intended session before asking again. Claude and Codex consultations
   require the full reply token and the expected sender name.
   Resolve only actions already authorized; do not substitute another session
   or automatically enable keyboard relay. Codex spawning does not bind
   its durable name to a queue. Establish the exact thread belonging to the
   returned seat, then use its verified native or bus queue and reply mechanism.
   Do not guess from the newest transcript or shared cwd; report the blocker if
   that exact thread cannot be established.
4. For a verified durable recipient, claim an unused per-task sender name with
   `com8_claim` when a reply destination is needed; in a Claude Code session the
   name is then yours, and other mail to it is pushed into this session. Use
   `com8_ask_strict` with that sender, the task and a bounded timeout. Require
   the exact tool on the connected server before sending. If absent, stop.
   Older `com8_ask` servers can silently ignore a `strict` field. Tell the
   worker to answer using the supplied exact reply token (`com8_reply` /
   `com8 reply`), which is included in the delivered request. For a native or bus target, use that route's own
   reply mechanism; do not use a spawned Codex agent's durable name as though
   it were automatically bound to the Codex queue. An idle Codex client
   already attached to the exact registered thread can consume queued mail.
   For a dedicated reader with a running local Codex server, see
   `communicate-bus` for the optional `resume_on_mail` setting.
   Earlier messages in that same queue can run too.
   For a completed headless task, explicitly resume the saved request.
   Report which route actually produced a reply.
5. Bring the returned answer to the user. A stored request, queued turn or idle
   screen is not a completed investigation. If blocked or timed out, report the
   measured state and what remains; do not invent an answer or repeatedly send
   the same task. Leave identities and executions intact unless cleanup was
   requested.

The command examples below are for you to execute as needed. The user's normal
workflow is setup, provider sign-in, and a natural-language request in a fresh
client session.

```sh
com8 claim reviewer
com8 spawn worker --cli claude --cwd /path/to/project
com8 spawn checker --cli codex --cwd /path/to/project
```

Claim creates an address without launching a model. Spawn creates a claim and
an execution using the configured provider; authentication remains the user's.
Never spawn a replacement to satisfy a request to register an existing session.
Do not infer the current session from a newest transcript or shared cwd.

## Choosing a model

Existing model connections are private local settings, separate from identities
and bus registration. A request such as "Have a GLM-powered Codex worker review
this change" selects the configured connection for that new execution:

```sh
com8 model list --json
com8 model doctor glm --json
com8 spawn checker --cli codex --model-connection glm --cwd /path/to/project --json
```

`doctor` checks authenticated model discovery only; `inference_tested:false`
must not be reported as a successful coding run. Verify the actual worker's
task and reply normally. Per-launch selection preserves ordinary client defaults
and logins. A running session's model is not changed by sending it a message.

If configuration is requested, use `com8 setup --model` for the human's hidden
key prompt, or `com8 model add` with an explicitly supplied private key file or
stdin. Never ask for a key in chat, read an unrelated credential store, put keys
in arguments or forward them to another agent. Use the model service's scoped
key, not a bus invitation or provider/master credential. Connection metadata is
safe to list; keys are not. CLI support does not establish desktop-app support.

For a live Claude composer in the caller's tmux server, `com8 adopt NAME --pane
%ID` submits `/rename` using the existing seat driver and confirms that pane's
session sidecar. Use `--socket PATH` for another exact server. This renames the
native session; claiming a durable address is a separate `com8 claim NAME`. A
session that only needs its durable name's mail pushed to it does not need a
rename: its own `com8_claim` binds the name to it (above).
`com8 retitle TRANSCRIPT_OR_UUID NAME` changes a dormant Claude transcript's
title for resume. A restart is process supervision, not proof of restored
conversation state. Surface that distinction when reporting recovery.

## Send and receive

```sh
com8 send reviewer --from worker -- "Review this result"
com8 ask-strict reviewer --from worker --timeout 90 --json -- "What should change?"
com8 inbox reviewer
com8 wait reviewer --timeout 60 --json
com8 reply EXACT_RETURN_TOKEN --from reviewer -- "Here is my answer"
```

Use a claimed sender so replies have a durable destination. Preserve the exact
return token. Strict asks require a nonempty reply, matching declared sender
and the original return route. Names are self-reported. For an assignment,
check that `strict` and `correlated` are both true and `reply_mode` is
`explicit`. Pin the target as `name@device` and check the returned
`target`, `from` and `via`. Expect null locally and the selected link
remotely. An ordinary ask accepts plain mail as `natural`
and can accept a token from an unexpected sender. Both are uncorrelated.
The outgoing `corr` alone cannot establish a match. A timeout ends the wait.
Check the inbox for late replies.

A plain `wait` returns only mail that arrives after it starts. An agent with no
socket push, which waits, answers and waits again, uses
`com8 wait NAME --unread --timeout SEC --json` (MCP: `com8_wait` with `unread`):
it first hands over the mail the identity has not been given yet, so nothing
sent between two waits is missed. Pull only for your own identity; through MCP,
claim it with `com8_claim` in this session first. Pulling another identity's
mail makes that agent miss it, while `com8 inbox` reads without taking anything.

A pull is at-least-once: mail counts as delivered once the program that called
the pull has it, and mail from a wait that was cancelled or cut short before
that is handed over again, so tell a repeat by its `msg_id`. Through MCP a call
that ends just after its answer reached the tool server, because it was
cancelled or timed out or the client or the server went away, is the exception:
that mail may not be handed over again, and `com8 inbox NAME` still shows it.
One answer carries at most 100 messages; when its `more` is not 0, pull again at
once. A name claimed with an empty inbox is handed all the mail sent to it from
its claim on. One with no record of what it has read and mail already in its
inbox, such as a name that was sent mail under an earlier release, is not handed
that older mail at its first pull: `earlier` says how many such messages there
are, and `com8 inbox NAME` shows them. Keep one such wait running per name: a
second is refused. A pull is also refused for a name not claimed here and for an
identity whose mail is pushed to a session (the one that claimed it included), a
container or a seat. During a managed Claude session gap the whole pull
is refused and the cursor stays put. Inspect with `com8 inbox NAME` and
recheck the original seat when ready. After reclaim, a pull can return
a quarantine marker for an earlier session's question. A damaged record
also yields a marker. Neither marker is an answer.

A pull that says the daemon predates it took nothing:
restart the daemon (`com8 stop`, then `com8 start`) and pull again. For a name
with no record of what it has read, mail from before the restart is then counted
in `earlier`, and `com8 inbox NAME` shows it.

Stored, submitted, and replied are different evidence. Messages can persist while
its execution is absent. A socket write or Codex queue receipt does not prove
the model consumed the turn. Reading terminal output does not prove a reply.
Follow the adapter's reported state, including held, unavailable and unknown.

## Execution control is explicit

```sh
com8 seat spawn 'bash --norc --noprofile' --cwd /path/to/project
com8 seat spawn --json --cwd /path/to/project -- 'bash --norc --noprofile'
com8 seat ls --json
com8 seat read %ID
com8 seat send %ID 'a command requested by the user'
com8 seat state %ID
com8 seat bind %ID reviewer
```

Panes are scoped to their device and tmux server lifetime. A pane ID is not a
globally durable identity, an authenticated principal, or a sandbox boundary.
JSON seat listings and spawn results include `tmux_server` with the observed
socket path and server PID. Ordinary `tmux` may select another server; use the
reported exact socket when inspecting externally, and keep COM8's server
selection unchanged. Put program flags inside the quoted command or after `--`;
`--json` outside the command selects COM8 JSON output.
Ordinary shell input can execute commands. Do not deliver agent messages into a
shell just because native messaging is unavailable. With the updated daemon,
`seat send` stages text once and presses Enter at most once per attempt.
The updated daemon refuses a blank or unreadable starting screen. Its
`screen changed` result means two consecutive clear samples differed from
the starting screen. In interactive clients both must show changed text
above the prompt. A changing footer alone or a client that finishes silently
can leave the send unconfirmed. Check the task result for confirmation. On
`Submission unknown` (exit 2 or MCP error) the work may already be running.
Inspect the seat and result before any retry. Never automatically repeat the
text or Enter. Older daemons can still repeat Enter.

Keyboard relay requires explicit `seat bind --relay` opt-in and a visibly
empty prompt on an idle supported client. A concurrent relay opt-in for
the same name is refused during a keyboard send. A bind without relay can
still turn it off. An uncertain send, a failed cursor update or a daemon
restart during a send can leave keyboard relay off. Check `seat_relay`
and `undelivered` in `com8_agents` or `com8 agents --json` on updated daemons.
Reconcile unread mail against actual work before a new opt-in, which can
type the same message again.
Relay holds mail if the original server or pane process changes or an older
binding lacks that information. Verify the current pane before renewing any
authorized opt-in. Restart can leave a busy or unverified old pane running.
Inspect both panes before retrying a failed handover.

`com8 seat interrupt` sends Escape; `seat kill` terminates a pane. `com8 release`
releases a durable claim, and `com8 stop` stops the daemon. These are distinct
from deleting saved messages and state. Do not use them interchangeably.

## Other devices and the bus

Existing durable device links use `com8 link DEVICE --addr USER@HOST`; paired
devices use `com8 pair USER@HOST`. Provisioning and SSH access are intentional
operations, not consequences of discovering a hostname. Remote seat control is
separately granted with the existing `--allow-seats` option.

Before bus discovery or registration, inspect `com8 bus status --no-start --json`
and use the configured hub. For an explicit hosted request, inspect
`com8 bus --hub https://bus.nonlocally.org status --no-start --json`; it requires
enrollment there, never a local fallback. Use `communicate-bus` for the existing
connect/use flow, local or self-hosted buses, graph and human inbox.
A bus registration is not automatically a durable COM8 claim.
Bus replies must retain their hub/registration/message identity; durable COM8
replies must retain their return token. Remote enrollment, publication and
compute-control permission remain distinct.
