# COM8 0.8.0 candidate for worker results and reliable replies

**Unreleased.** The combined candidate is versioned 0.8.0. Earlier
development builds shared the version string `0.7.1` with a published release.
Use the source commit and archive checksum to identify the exact build.
Qualify the CLI, MCP server and daemon from that same archive.

## Choose how the worker receives a follow-up

For a bounded local consultation, keep the request ID and explicitly
resume the conversation. For ongoing work, check the worker's live route
or arrange an active mailbox reader. The [continuity guide](IDLE-CONTINUITY.md)
covers the verified idle Codex path and explains what an unread message,
a delivered socket write and a completed background wait each establish.

## Recover a Codex result

Run a bounded read-only task with `com8 native codex run` or MCP `codex_run`.
To request a model or reasoning effort, specify `--model` or `--effort` on
each turn. For MCP, check that the active tool lists `model` and `effort`
before relying on them. Older servers can silently drop new inputs. Saved
choices describe what was requested. [Check the evidence limits](CODEX-RUN.md#choose-a-model-and-reasoning-effort).

Keep the request ID. After a disconnect, `com8 native codex result` or
`codex_result` reads the saved status and answer without launching another
worker. A follow-up uses a fresh request ID, the previous request ID and the
same project directory. See [Codex tasks](CODEX-RUN.md) for client lookup,
timeouts and exact thread checks. A queued message can still require an
explicit resume. Record who sent a reply if a controller relayed the answer.

For Bus replies, save the send receipt. The [mailbox](CLI.md) now retains
the original target, parent and correlation version. Match the hub, bus,
receiving mailbox, worker ID, conversation and parent before acknowledging.
Require integer version 1 on both records. Older mail with missing fields
remains readable but cannot establish this match.

## Continue an Antigravity consultation

Use `com8 native agy run` or MCP `agy_run` on a trusted local project. Save
the request ID, recover the result and resume the latest completed turn.
See [Antigravity consultations](ANTIGRAVITY-RUN.md) for permission scope,
client requirements and the paired recall check.

## Recover a refused follow-up

For either native provider, `resume_busy` means this attempt could not take
the session lock. `workspace_changed` means the original bound directory
could not be confirmed. Neither attempt reserved a follow-up ID.
After the lock clears or the original directory is restored, check
the follow-up's saved result and the previous request's owner. Retry the
identical follow-up with the same ID only if the ID remains unknown and
the native head still matches the previous request. For a changed head,
an uncertain submission or a transfer to a terminal, follow the
[ownership checks](NATIVE-HANDOFF.md#recover-after-a-disconnect).

## Check the seat before assigning work

Claude launch verification observes the pane and its live session without
typing into prompts. If a launch is blocked or times out, inspect the
original seat. Once ready, use `com8 spawn NAME --recheck --json`.
Managed mail waits for a verified route. A stale consultation is quarantined
so later mail can proceed. Restart and keyboard relay require evidence that
the server and pane still belong to the recorded session. Older bindings may
require inspection and a new explicit relay binding. See [seat handling](CLI.md).

If `com8 seat send` reports `Submission unknown` (exit 2), inspect the
task result before sending anything else. Keyboard relay pauses before
typing each message. An interruption can leave the relay off with the
message still unread even if the client accepted it. Compare the inbox
with the task result before [enabling relay again](CLI.md#rebinding-a-keyboard-relay).

## Require an explicit answer

Use `com8 ask-strict NAME@DEVICE --from ASKER --timeout 90 --json -- QUESTION`
or check the active server's tool list for `com8_ask_strict` and call
that exact tool. If it is missing, stop before dispatch. Older servers
may ignore a `strict` option on ordinary asks. Follow the
[route check](CLI.md) to verify both `strict` and `correlated`, explicit
reply mode, declared sender, target, `local_device` and return route. Claude and
Codex consultations also require an explicit reply. Ordinary asks still
accept plain mail and label it `correlated: false`. Names are self-reported.
Strict matching alone cannot authenticate an operator or prove model authorship.

## Upgrade and verification

Keep the CLI, MCP server and daemon on the same qualified build. A client
can refuse an older daemon that lacks a guarded operation. Coordinate an
upgrade with the owners of active sessions before changing running services.

Run [installed qualification](INSTALLED-QUALIFICATION.md) against the exact
archive with the previous runtime supplied for upgrade and rollback coverage.
The offline checks use synthetic Bus envelopes and a private local daemon.
The separate [reader check](INSTALLED-QUALIFICATION.md#check-an-active-antigravity-mailbox-reader)
exercises the packaged Antigravity plugin against a loopback broker.
[Live Claude acceptance](SEAT-PROVIDER-QUALIFICATION.md), real provider
turns, cross-device delivery and deployed broker compatibility require
separate evidence.
