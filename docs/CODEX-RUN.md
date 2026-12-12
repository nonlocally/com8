# Run a local Codex task and recover its result

Use `com8 native codex run` for a bounded, read-only question. It runs one
headless Codex turn and waits for the answer. You can retrieve the result
from a different terminal with the same local COM8 state. This needs a
signed-in Codex CLI with `exec --json`, `--ignore-user-config` and read-only
sandbox support. It skips your user configuration. For a named model
connection or an interactive worker, use [a terminal seat](CLI.md).

To leave before the answer, [submit one turn](NATIVE-HANDOFF.md#submit-one-turn-before-leaving)
using `com8 native codex submit` or `codex_submit`. Save the ID first.

Local native `probe`, `run`, `queue`, `ask` and new Codex bus registrations
look for the client in the directories in `COMM_CODEX_PATH`, then the
caller's `PATH`, then `~/.local/bin` and `~/.codex/packages/standalone/current/bin`.
Use literal directory names separated by colons. An existing registration
keeps the absolute path it probed. This lookup does not change SSH dispatch.

## First task

Save a fresh request ID before launch. Use 1–64 ASCII letters, digits,
underscores or hyphens, starting with a letter or digit. Include the question,
scope, relevant files and what would count as evidence. Keep credentials
out of the task and reply.

```sh
review="review-$(uuidgen)"
printf '%s\n' "$review"
com8 native codex run --request-id "$review" --dir "$PWD" --timeout 120 --stdin <<'TASK'
Read the repository's tests. Which failure in the parser lacks a regression
test? Cite the parser file and line. Do not edit files or run external tools.
TASK
```

The directory must be absolute. The timeout is an integer from 1 to 1800
seconds and defaults to 120. Use `--stdin` for multiline input or pass one
quoted message after `--`. The equivalent MCP tool is `codex_run` with
`request_id`, `dir`, `message` and optional `timeout`, `resume`, `model` and
`effort`.

## Choose a model and reasoning effort

Set either option independently, or specify both when the assignment
requires a particular combination. Use a model ID available to this Codex
client. The example expects `CODEX_MODEL` to contain that ID.

```sh
selected="review-$(uuidgen)"
com8 native codex run --request-id "$selected" --dir "$PWD" \
  --model "${CODEX_MODEL:?set CODEX_MODEL to an available ID}" --effort high \
  -- "Read the parser and identify one missing test. Cite the file and line."
com8 native codex result --request-id "$selected"
```

- `--model` takes an ASCII letter or digit followed by letters, digits,
  periods, underscores, colons, slashes or hyphens.
- `--effort` accepts `none`, `minimal`, `low`, `medium`, `high`, `xhigh`,
  `max` or `ultra`. Check the selected model's
  [supported reasoning levels](https://learn.chatgpt.com/docs/config-file/config-reference).
  Clients can reject or adjust unsupported choices.
- COM8 passes the supplied options to `codex exec` as `--model ID` and
  `-c 'model_reasoning_effort="high"'` for the example above. No profile or
  user configuration is changed. Omitting both keeps the previous command
  and request fingerprint. Repeat desired choices on **every** `--resume`.
  Codex can choose different defaults on a follow-up. A terminal handoff
  does not add these flags to the returned launch command.

**Before MCP dispatch**, inspect the active server's `tools/list` response.
Require each field you need under `codex_run.inputSchema.properties`.
Send `model` and `effort` as inputs. This build rejects unrecognized
arguments, including the output field names, before launching a turn.
An older server with the same package version can silently drop these fields
and start a default turn. If a field is absent, use a CLI whose
`com8 native codex run --help` lists that option.

**After dispatch**, compare the saved `requested_model` and
`requested_effort` with the supplied values. Omitted choices have no field.
These fields describe caller intent even on a failed request. A missing
field after a call to an older server leaves the selection unconfirmed.
Recover the original result before deciding whether to launch more work.
Older readers can reject records containing the new fields, so use the
selecting build or a compatible reader for recovery.

Codex CLI 0.177.1 completed a local replay without exposing the synthetic
server's response model or reasoning level in its `exec --json` answer.
With a synthetic model using fallback metadata, the local turn context
recorded `ultra` while the outgoing request contained `medium`. A completed
answer alone cannot verify which model or reasoning level executed.

## Recover a result

After a client disconnect, retrieve the original request ID and run
`com8 native codex result --request-id "$review"` or call `codex_result`
with `request_id`. This reads saved JSON without starting a worker.

| Status | What to do |
| --- | --- |
| `running` | Check again with the same ID. The worker has no recorded answer yet and `ok` remains false. |
| `completed` | Verify the `request_id` and `thread_id`, then review the `reply` against the requested evidence. |
| `failed` | Read `error` and investigate before starting another task. |

Closing the waiting client can leave the worker running. Use `result`
first, even if the project has moved. An unknown ID alone cannot tell you
whether a worker started. The runner may still be initializing.
If the runner itself exits unexpectedly, the provider may keep working
without the runner's timeout or thread lock. See [when to retry a
follow-up](#decide-whether-to-retry-a-follow-up).

When Codex supplies turn IDs, every reported ID must agree across the
events and their items. A stream without turn IDs can still establish
one completed turn on one thread. An unlabelled answer followed by more
work is ambiguous and fails verification. A malformed saved record returns
a structured failure on lookup, replay or resume. COM8 leaves the record
intact and starts no provider for that request.

Once a request record exists, repeating `run` with the same ID, resolved directory,
message, resume target and model and effort choices retrieves the saved
state, including a failure. Adding, removing or changing a choice under
the same ID is refused before another provider launch.
Changing the timeout does not re-execute it. Reusing that ID for different
work is an error.

COM8 stores private JSON records under `$COMM_STATE/codex-runs` (directory
mode `0700`, files `0600`). Records can contain answers. The original prompt
is fingerprinted, though Codex can retain it in its own session history.
`communicate codex forget` only clears the separate legacy thread cache.

## Continue an exact thread

Wait for completion. Use a new ID for the next turn and point `--resume`
at the latest completed **request ID**. Keep the same project directory.
COM8 serializes native work sharing its state directory. It checks the
local session file for changes and refuses an older predecessor.
Before opening a terminal, [transfer ownership](NATIVE-HANDOFF.md).
You can recover the answer after transfer. Further native work requires
a fresh session with an explicit summary.

```sh
followup="review-$(uuidgen)"
com8 native codex run --request-id "$followup" --dir "$PWD" --resume "$review" \
  -- "Describe a minimal test for the failure you found."
```

Verify that both completed replies have the same `thread_id`. If the original
thread is unavailable or another thread answers, resume fails. To start
fresh, choose a new request ID and omit `--resume`. The legacy
`communicate codex ask` can start a new thread when resume fails.

## Decide whether to retry a follow-up

Use the follow-up ID to recover its result and the last completed ID to
check [session ownership](NATIVE-HANDOFF.md#recover-after-a-disconnect).

```sh
com8 native codex result --request-id "$followup"
com8 native codex owner --request-id "$review"
```

| What happened | What to do |
| --- | --- |
| `run --resume` returned `error_code` of `resume_busy` | Wait for the session lock to clear. If `result` still reports an unknown follow-up ID and `owner` reports `native` with `head_request_id` equal to `$review`, repeat the same command with the same `$followup` ID. |
| `run --resume` or `submit --resume` returned `error_code` of `workspace_changed` | That attempt reserved no ID and launched no provider. Restore the original directory. If the follow-up ID remains unknown, `owner` is `native`, `workspace_current` is true and `head_request_id` still matches `$review`, repeat the same command with the **same** `$followup` ID. An older text-only error requires independent review. |
| The runner was interrupted or timed out after reserving the turn | The provider may have acted or may still be running. Read any `pending_request_id` with `result` and reconcile its effects. Restoring the directory or choosing another request ID cannot clear uncertain ownership. For further work, start a fresh thread without `--resume` and supply reviewed context. |
| A completed answer is available but ownership is uncertain | Keep the answer. A lost checkpoint or interrupted ownership update can block further turns even when the reply was saved. |

Other refusals can leave a saved failure even if no provider started.
In particular, `workspace unavailable` can occur before COM8 looks up
the ID. Check the saved result before deciding whether to repeat work.

## Optional bus registration

Running a task creates no durable COM8 claim, seat or bus membership.
When registration is wanted, inspect the selected hub, then use the completed
result's **thread ID** as the Codex session. Set `bus` to the intended bus
and `thread_id` to the exact returned UUID.

```sh
com8 bus status --no-start --json
com8 bus register --bus "$bus" --kind codex --session "$thread_id"
com8 bus agents --bus "$bus" --json
```

With MCP, use `bus_status`, `bus_register` with `bus`, `kind: "codex"` and
`session` set to that UUID, then `bus_agents`. Verify the returned registration
ID on the intended bus. A queueable thread can accept messages while idle.
Require an attributed answer before relying on a handoff. See [Buses](BUSES.md).

## Reproduce the checks from a checkout

- `python3 -B scripts/test-codex-run.py` uses a fake provider to exercise
  exact arguments, default fingerprints, disconnect, duplicate requests,
  missing tools, timeouts and wrong replies.
- On macOS, `python3 -IB scripts/qualify-codex-options.py --cli /path/to/extracted/bin/com8`
  runs the installed Codex executable with a temporary home and a synthetic
  Responses endpoint. It restricts that client to the local fixture port,
  checks fresh and resumed requests, and counts extra requests on replay,
  conflicting input and a stale predecessor. It reports a separate fallback
  model observation. This exercises the CLI without model inference.
- `python3 -B scripts/test-codex-local-path.py` checks which client receives
  each operation when multiple local clients are installed.
- `python3 -B scripts/test-native-owner.py` checks same-ID retry after
  lock contention and directory restoration, interrupted attempts and
  saved-answer recovery.
- `python3 -B scripts/test-codex-seat-handoff.py` starts an isolated tmux
  server and a deterministic worker. The request stays unread until the
  worker pulls it and replies with the supplied token. A second request
  arrives during a bounded wait and requires context from the first.
- [Idle seat qualification](IDLE-CONTINUITY.md) tests a real Codex client
  already attached to the registered thread before the message arrives.
- `python3 -B scripts/qualify-codex-run.py --run-live` uses two real Codex
  turns with an existing ChatGPT login. The selected CLI's resolver chooses
  Codex before the test switches to a temporary home. The login check, turns
  and queue registration use that selection. The first turn remembers a random value.
  A private loopback bus queues a second value to that exact thread.
  The controller explicitly resumes it, checks both values and relays
  the answer using the worker's registered ID. The test checks attribution
  in the controller's mailbox. It does not test autonomous wake or a model
  calling a reply tool. The native test thread stays in `CODEX_HOME`.
- To test a worker-authored reply, add `--worker-reply --cli /path/to/extracted/bin/com8`
  to the live command. The qualifier resumes the exact thread directly
  with a temporary MCP configuration exposing just the package's `bus_reply`.
  The model combines its remembered value and the queued value. The test
  requires one completed tool call during the turn, before the final answer.
  A start or update must precede completion and identify the same call.
  Completion must include the expected arguments. Starts and updates can
  omit them, but any arguments they supply must match. The test matches
  the completed tool call to the broker receipt and mailbox record,
  including the broker target, local mailbox registration, worker ID,
  integer correlation version, conversation, parent message and exact bytes.
  This requires explicit resume. It does not test automatic plugin discovery.
