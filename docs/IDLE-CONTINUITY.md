# What starts another turn?

Check **which address received the work** and **which client is still
listening**. A message can reach a socket, queue or mailbox before any
model sees it. Ask for a reply that depends on the previous turn if you
need to verify continuity.

| Address and client | What can start work | What to check if the reply is missing |
| --- | --- | --- |
| Managed Claude Code seat | COM8 pushes to the verified live cross-session socket when the composer is ready. | Inspect the [launch result](CLI.md#verify-a-new-worker). After a menu clears, use `com8 spawn NAME --recheck --json` on that seat. Leave prompts and drafts alone. |
| Codex bus registration for an exact thread | A compatible interactive client can read its queue while idle. With [explicit opt-in](#request-a-codex-resume-on-bus-mail), a running local Codex server can resume an unloaded chat. | Confirm the registration and client refer to the returned UUID. A `queued` receipt alone leaves consumption unknown. |
| Completed headless Codex task | The controller starts a new turn by [resuming the saved request](CODEX-RUN.md#continue-an-exact-thread). | Read the saved result first. Use the original directory, a fresh `--request-id` and `--resume PRIOR_REQUEST_ID`. A completed process has no active reader. |
| [Headless Antigravity consultation](ANTIGRAVITY-RUN.md) | The controller explicitly calls `agy_run` in the same directory with a fresh request ID and `resume` set to that conversation’s latest successful request ID. | Check that the server offers `agy_run` and `agy_result`. Recover the saved result by request ID. Verify the same `conversation_id` and a one-step increase in `num_turns`. |
| Local COM8 name eligible for pull, including a spawned Codex seat | A worker calls `com8 wait NAME --unread --timeout 60 --json` or `com8_wait` with `unread: true` after `com8_claim` through that MCP server. | Check the binding and unread count. A plain wait sees only new mail. Spawning a pane does not register a native Codex thread. Managed Claude seats keep their push route during outages. |
| Antigravity or another bus mailbox | A running client handles the result of `bus_wait`. The Antigravity plugin requests background execution. | Use `bus_inbox` to peek. Register the mailbox in the consuming MCP session. For explicit acknowledgement use `no_ack: true` and then `bus_ack` through the processed sequence. |

The [paired Antigravity check](https://github.com/nonlocally/com8/blob/071e256d2721ff19a239ef746b9610523154d399/scripts/qualify-agy-run.py)
in [candidate #95](https://github.com/nonlocally/com8/pull/95)
verified explicit continuation with CLI 1.5.29. Two conversations received
the same follow-up. Only the conversation given the first marker recalled
it. The check exercised no bus registration, mailbox wake or worker-authored
bus reply.

Model aliases use the route of the client running them. Neither a fleet link
nor a periodic sender establishes that a recipient is active. Relaying text
through a terminal is a separate controller action.

For a durable assignment use `com8 ask-strict` or `com8_ask_strict`. Require
an explicit reply with `strict` and `correlated` both true, the expected
sender, target and device route. On a bus, check the worker registration,
recipient, parent message, conversation and payload against the receipt.
Avoid switching address spaces to recover an unanswered request.

## Request a Codex resume on Bus mail

**Use a dedicated thread.** Enabling resume for a Bus lets a message
on that Bus trigger earlier work already in the same Codex queue.
The thread can have pending messages from other sources. Check its
backlog, ownership, local tools, permissions and model budget first.
If a COM8 native request still owns the conversation, continue it with
the native owner. Follow the [handoff procedure](NATIVE-HANDOFF.md)
if you want to transfer control permanently. This option makes no transfer.

For a team that wants that behavior, first check that `codex queue --help`
lists `--resume` and the COM8 registration help lists `--resume-on-mail`.
Use a compatible local Codex app server that already serves the same
account and Codex home. The [Codex app server](https://developers.openai.com/codex/app-server/)
supports a Unix socket. COM8 relies on normal local discovery and supplies
no remote endpoint. The adapter does not start or install a Codex daemon.

From within the intended interactive thread, after checking the hub
and choosing the private team and authorized sender, run

```sh
com8 bus status --no-start --json
com8 bus register --kind codex --bus "$team" --allow-from "$sender_user" --resume-on-mail --json
```

An owner operating from a different shell can supply the verified
`--session "$thread_uuid"`. With MCP, check that `bus_register`
advertises `resume_on_mail` and set it to true. Require the exact agent,
Bus and `resume_on_mail: true` in the result. Shared and guest Buses
use the existing auto-accept registration rules. Inbound sender restrictions
apply to the registration on this hub and continue to apply after opting out.

The default is queue only. The latest explicit registration of this
thread on this hub selects **one** trigger Bus. Registering again without
`--resume-on-mail` clears the request, including when joining another Bus.
Leaving the selected Bus or retiring the registration clears it too.
These actions leave previously queued and running work intact.

For a matching dispatch, the worker asks Codex to enqueue once with
`--resume`. [Codex CLI 0.177.1](https://github.com/openai/codex/blob/rust-v0.177.1/codex-rs/tui/src/session_queue_commands.rs#L85-L95)
can warn about a failed resume even on a successful enqueue. COM8 keeps
the receipt at `queued`. Look for the warning or the request in receipt
details and wait for a correlated reply. If the app server was absent,
check for another reader and any pending work before opening the exact
thread. Avoid reposting. The same message may already be waiting.

### Check which message the reader picked up

On the **recipient device**, use the hub URL, Bus, message ID and
target agent ID from the same assignment. This experimental check
needs a current registration made with `--resume-on-mail` and a matching
local dispatch from this build. The owner can run it from another
terminal. It uses the existing local Codex server and returns JSON.

```sh
com8 bus reader-status "$message_id" --hub "$hub_url" --bus "$team" \
  --target "$worker_id" --json
```

| Observation | What it tells you |
| --- | --- |
| `dispatch=queued`, `reader=unknown` | The adapter received a queue acknowledgement. No usable reader observation is available. |
| `assignment=pending` | The queue submission ID and exact frame digest match. `ahead` counts earlier items. |
| `match=submission_and_client` | During this check the queued item and a turn were linked by client message ID and content. `assignment` reports the observed turn status. |
| `match=content_only` | A recent input matches the frame. `observed_turn` describes that turn. The input alone cannot establish which submission produced it, so `assignment` stays `unknown`. |
| `dispatch=unknown` | No matching local evidence. This is never a reason to repeat a send automatically. |

Add `--wait 30` to follow a pending item in the **same invocation**
for up to 30 seconds plus any in-flight read. A new invocation cannot
recover the client ID after dequeue. Waiting ends on a terminal turn,
a prompt for approval or input, or a loss of evidence. The reader can
be active on earlier work. `reply=unchecked` in every case. Check the
actual Bus response against the original message and conversation.

The command starts no client, broker or worker. It never acknowledges
mail or submits input. It reads the registered Codex home's default
Unix socket. Only the experimental Codex CLI 0.177.1 interface has been
exercised. It compares two observations of the queue and recent turns.
The current reader handles up to eight pending entries and examines
the first item of the four most recent turns. A missing server, changing
data, unexpected shapes or an unsupported API may yield `unknown`.

For an opted-in dispatch the adapter may retain a local queue ID, a
digest of the framed message, time and a registration checksum beside
the delivery receipt. No message text or prompt is added to this record.
These fields stay off the hub. Lookup expires after 48 hours, with
cleanup during worker pruning. A crash after normal delivery recording
can leave no observation. Re-registration, retirement or a different
Codex home can invalidate a link. A receipt database converted to
write-ahead logging gives no observation, since even a read-only open
can create [SQLite auxiliary files](https://www.sqlite.org/wal.html#read_only_databases).
Check ownership before reopening.

### Repeat without a provider account

On macOS with Codex CLI 0.177.1, Python 3.12, Node 20+ and Bash,
use the repository's scripts and a checkout or an extracted release.

```sh
python3.12 -IBOS scripts/qualify-codex-queue.py --cli /absolute/path/to/bin/com8
```

The check uses four disposable homes, a local broker, real Codex queue
commands and synthetic model responses. A plain registration left one
pending message. With a server and explicit opt-in, the new message
started one turn. An earlier pending prompt resulted in two separate
turns, in order. Without the server, Codex warned and left the message
pending. These checks inspect the queue, context and exact turn records.
The synthetic endpoint sends no Bus replies.

## Two finite Codex checks

Use a checkout containing these scripts and an unchanged extracted release
with the [runtime prerequisites](INSTALL.md) of Node.js 20+, Python 3.9+
and Bash. The idle check also needs tmux.
Each command makes two real model turns using an authorized ChatGPT login
and an installed Codex CLI with native queue support.
For the idle check, export a separate owner-only `CODEX_HOME` with a test
login and no `sessions` directory, configuration, hooks or rules. The test
client writes state and transcripts there. Keep this directory private.
Run that check first if using the same disposable home for both commands.
Both use temporary COM8 state and a loopback broker. Neither installs a
service or schedules more work.

```sh
export CODEX_HOME=/path/to/disposable-test-home
cli=/path/to/extracted/com8-VERSION/bin/com8
python3 -B scripts/qualify-codex-idle.py --cli "$cli" --run-live
python3 -B scripts/qualify-codex-run.py --cli "$cli" --run-live --worker-reply
```

Both start a fresh thread with a random value A, require `READY` and
register its exact UUID. The controller sends only a new value B. The
worker must call the packaged `bus_reply` tool with A and B together. The
check allows 60 seconds for mailbox delivery and matches that tool result
to the single unread reply. Both receipts and the mailbox entry must carry
integer `correlation_version` 1. Every queue receipt, including interim
states, must match the original message ID, conversation, explicit null
parent and integer version.

* **Idle client.** The first turn includes the reply instructions. Before
  sending B the fixture attaches an interactive `codex resume --no-daemon`
  to the seeded thread and checks the pane, client and idle composer twice.
  After dispatch the controller only observes. The new root turn must
  report `turn_attribution.turn_trigger` as `queue`. The one user-role
  frame must match the queued message. Client context and tool discovery
  can also appear. The check rejects the withheld value in those inputs
  and matches each assistant response to its completed item, including
  the final answer after the successful tool call. Observation allows
  30 seconds for a new turn and 90 seconds from queue acceptance for
  the completed transcript.

  Before sending, the controller rechecks the exact bytes of the complete,
  newline-terminated transcript. It then records a wall-clock bound just
  before invoking send. The `task_started` record timestamp must fall between
  that bound and observation. The whole-second `started_at` must also agree
  at its own precision. A timestamp rounded below the bound leaves the trial
  unqualified. The reported `start_record_ms_after_send_bound` measures
  when the start was logged relative to that bound. It includes dispatch
  and logging time. It cannot isolate model latency.

* **Headless control.** After queue acceptance the controller explicitly
  resumes the thread with the reply instructions. This checks the worker's
  reply and memory with that intervention.

The idle check passed with Codex CLI 0.177.1 on macOS. It depends on that
client's composer and rollout format. A different format can leave the
result unqualified. This check covers an already attached terminal.
Desktop delivery, reopening a closed client and automatic plugin discovery
remain untested.

## Offline checks and limits

- `scripts/test-codex-idle.py` checks queue attribution, framed input, turn
  order, tool evidence and agreement between transcript records.
  `scripts/test-codex-seat-handoff.py` uses a
  deterministic worker to compare held mail with an active unread wait.
- `scripts/test-com8-consult-routing.py` uses a real Unix socket with
  a simulated Claude receiver. It checks held mail, a correlated reply
  and a silent receiver whose inbox cursor advances. The separate
  [Claude provider check](SEAT-PROVIDER-QUALIFICATION.md) requires
  `--launch cli` to test native delivery without terminal forwarding.
- `scripts/test-com8-mcp-interface.mjs` exercises mailbox registration,
  wait cancellation, readback and acknowledgement. The [packaged mailbox
  test](INSTALLED-QUALIFICATION.md#check-an-active-antigravity-mailbox-reader)
  verifies that a waiting reader can receive a new challenge and send a
  correlated reply. A live Antigravity model turn needs separate evidence.
