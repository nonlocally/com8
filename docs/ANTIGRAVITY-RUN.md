# Ask an Antigravity worker a second question

Use a local `agy` conversation for a consultation that may benefit from a
follow-up. Each new turn starts a process. COM8 records a result you can
recover even after the original caller disconnects. A terminal seat is optional.
To return after reservation, [submit one turn](NATIVE-HANDOFF.md#submit-one-turn-before-leaving)
using `com8 native agy submit` or `agy_submit`.

For a repeatable calculation, keep a script and its inputs. For independent
reviews, start separate conversations. When the reviewer has useful context,
resume the last completed request. To make someone responsible for future
mail, arrange [Bus membership and a working inbox](CLI.md) separately.
A conversation ID alone supplies neither an address nor an active listener.

## Start, recover and resume

Use a trusted project and an already configured local Antigravity CLI. Choose
a model ID offered by `agy models`. These examples assume `MODEL` is set to
that ID and the model supports the requested effort.

```sh
printf '%s\n' 'Which assumption in this design would you test first?' |
  com8 native agy run --request-id review1 --dir "$PWD" \
    --model "$MODEL" --effort high --stdin

com8 native agy result --request-id review1

printf '%s\n' 'Give a concrete counterexample to that assumption.' |
  com8 native agy run --request-id review2 --resume review1 --dir "$PWD" \
    --model "$MODEL" --effort high --stdin
```

For MCP, check that `tools/list` includes `agy_run` and `agy_result`. Pass
`request_id`, the absolute `dir` and `message` to `agy_run`. Optional fields
are `model`, `effort`, `timeout` and `resume`. Pass just `request_id` to
`agy_result`. The timeout is 1–1800 seconds, default 120. IDs use 1–64 ASCII
letters, digits, hyphens or underscores, starting with a letter or digit.

Read `reply` only on `status: completed` with `ok: true`. Save the local
request ID. A completed record includes the selected `model` reported by the
client, the `conversation_id` and `num_turns`. A requested model must match.
When omitted, the provider chooses the model. The effort flag is forwarded,
and the receipt makes no claim about effective reasoning effort.

* Repeating `run` with the same ID, canonical directory, message bytes, model and effort
  arguments and predecessor returns the saved status. A change to the timeout
  alone leaves the assignment unchanged. Changing the task needs a new ID.
* A continuation needs the latest successful request from that conversation,
  in the same directory. Use a fresh request ID each time. COM8 serializes
  continuations and checks the precise UUID and the next turn number. A stale
  predecessor, a missing local pointer or a concurrent continuation fails.
  Older answers remain readable. If `error_code` is `resume_busy` or
  `workspace_changed`, wait for the lock or restore the original folder, then
  [check the result and ownership](NATIVE-HANDOFF.md#recover-after-a-disconnect)
  before retrying the same follow-up ID.
* [Transfer ownership](NATIVE-HANDOFF.md) before opening a terminal.
  Antigravity reports the turn count after submission. COM8 cannot detect
  uncoordinated external turns in advance. After a skipped turn, interruption
  or timeout, check the pending request and reconcile any effects. An
  uncertain outcome blocks further continuation, including with a new ID.
* If the caller disappears, look up the request first. A `running` result
  has no answer yet. A partial MCP message is rejected before execution.
  An unknown ID alone cannot establish that a different client is idle.

## Execution and privacy

COM8 searches absolute directories in `COMM_AGY_PATH`, then `PATH`, then
`~/.local/bin`. The client must support single-message stream JSON on stdin,
`--print=`, `--mode plan`, `--sandbox` and `--disable-slash-commands`. The
adapter requires `request-review` in the initialization event. These request
terminal restrictions and review. The provider's own configured tools, data
access and history still apply. Use [Codex tasks](CODEX-RUN.md) for the
separate read-only Codex execution path.

Use `--stdin` to keep the task out of shell history and argument lists.
The provider receives a single JSON user message. COM8 keeps private
`$COMM_STATE/agy-runs` files containing result text, workspace, IDs, status
and a task fingerprint. Treat the answers and provider history as sensitive.
The adapter rejects ambiguous event payloads, inconsistent session IDs,
nonfinite numbers and conflicting terminal errors. A successful turn can
still explain that a tool was denied. Verify any claimed action separately.
For Bus, check the delivered message and its broker correlation. To test
wake, send a new challenge after confirming the participant is idle.

## Check an artifact

```sh
python3 -IB scripts/test-agy-run.py
COM8_MCP_TEST_ENTRY="$RUNTIME/src/cli.mjs" node scripts/test-com8-mcp-codex-thread.mjs
```

These use local fixtures. To test an authorized account with provider quota,
select the unpacked runtime and a supported model and effort explicitly.

```sh
python3 -IB scripts/qualify-agy-run.py --run-live \
  --cli "$RUNTIME/bin/com8" --model "$MODEL" --effort high
```

The live check leaves two conversations in the signed-in provider's history.
One sees a random marker, the other does not. The same second prompt in both
asks for the marker and a fresh challenge. The control must answer ABSENT.
The test also recovers results, replays identical IDs and checks changed
tasks are refused. It reports timing and outcomes without publishing the
markers, paths, answers or conversation IDs.
