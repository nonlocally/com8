# Move a native conversation to a terminal

Use this path when a person or an interactive worker will take over an
existing Codex thread or Antigravity conversation. A transfer permanently
ends native continuation of that session in this COM8 state. It neither
opens a terminal nor sends a prompt. You can still read every saved answer.

Use one COM8 build and one state directory for all participants. Keep the
same local provider account, home and project. Check the server for both
`native_owner` and `native_handoff` before relying on this workflow. Older
clients, direct provider commands and separate state directories can bypass it.

## Transfer from a completed request

1. Stop assigning new turns to this session. Account for pending messages
   and confirm that no other client is using it. A queued message alone
   does not show whether a client consumed it.
2. Set `provider` to `codex` or `agy` and `id` to a completed request ID.
   Review the stored result. Check the local owner and compare the session
   UUID and directory with the result.

   ```sh
   com8 native "$provider" result --request-id "$id"
   com8 native "$provider" owner --request-id "$id"
   ```

3. Continue only if `owner` is `native`, `workspace_bound` is true and
   `head_request_id` equals the request you reviewed. If another request
   is current, read it first. Have exactly one participant make the transfer.

   ```sh
   com8 native "$provider" handoff --request-id "$id"
   ```

4. Require `ok: true`, `status: transferred`, `owner: terminal` and the
   same request, directory and session UUID. Only the successful transfer
   returns `terminal_argv`. Use that argument array once in the returned
   `dir`. Pass arguments directly to the process without shell evaluation.
   Verify the exact session in the terminal before assigning new work.

The equivalent MCP tools take `provider` and `request_id`. Neither tool
starts the provider, creates a seat, registers a bus address or confirms
that a terminal is live. The terminal runs with its own local configuration.
Codex requests a read-only sandbox and includes noninteractive threads.
Antigravity requests plan mode and its sandbox. Its configured tools and
permissions still apply.

## Recover after a disconnect

| Observation | Next action |
| --- | --- |
| Request still running or session busy | Wait for the original request. Read its result and check ownership again. |
| Native owner | Only the latest successful request may be resumed or transferred. A missing client or changed checkpoint can still prevent the operation. |
| Terminal owner, including a lost transfer receipt | Locate the designated terminal using the exact UUID. Check with the recipient before opening another client. COM8 cannot prove that a client launched or exited. A second transfer is refused. |
| Uncertain owner with `pending_request_id` | Read that request's result. A crash can leave a completed answer and an outstanding reservation. Reconcile provider activity and possible effects before new work. |
| Uncertain owner without a pending request | The answer was verified, but COM8 could not establish a local checkpoint. Read the result using `head_request_id`. Further resume and terminal transfer are blocked even if the metadata returns. |
| Missing, legacy or invalid ownership record | Recover any valid saved answer. If an older owner record lacks directory identity, `workspace_bound` is false. Use a fresh session after accounting for outstanding work. |

A completed answer can become readable while its runner still holds the
session lock. A `run --resume` failure with `error_code` set to `resume_busy`
means this attempt reserved no follow-up ID and launched no provider.
Once the lock clears, check the follow-up's `result` and the predecessor's
`owner`. If the follow-up ID is unknown, `owner` is `native` and `head_request_id`
matches the predecessor, retry the identical follow-up with the same ID.
If a different turn won, review that result before assigning any new work.
A fresh run without `--resume` can encounter the same lock **after** submission.
It has no `resume_busy` code. Recover its saved failure and reconcile any
effects before starting another task. Older failures remain saved.

To return to native work after terminal activity, prepare a short summary
with the last verified result, any effects to check and unfinished work.
Start a new request without `--resume` and verify the new UUID. Never copy
ownership records, increment a saved turn count or select the most recent
session to force continuation.

## What COM8 can verify

The runner locks each provider session, checks the latest request and
records an uncertain outcome before submitting a continuation. It saves
the answer before publishing the next native owner. The lock also covers
transfer. A second claimant cannot receive a new launch instruction.

The runner records the canonical project directory's device and inode.
`workspace_bound` indicates that those values were recorded. Before resume
or handoff, COM8 checks that the directory still matches. Editing files
within it is fine. Replacing it with another directory, a file or a link
prevents the operation. A workspace mismatch before submission leaves the
request ID available for retry after restoring the original directory.
If the directory no longer matches after execution, COM8 keeps any
verified answer and marks ownership uncertain.

These checks can miss inode reuse or a temporary replacement restored
between observations. They cannot prevent a change between validation
and launch. Keep the directory in place during transfer and recheck the
project before using the separate terminal.

Codex additionally compares the identity, size and timestamps of the one
matching local session file. An external edit can invalidate the checkpoint
even when no model turn took place. A change after the check can still race
the launch. Antigravity's local home check cannot detect a separate client
advancing the conversation. The provider reports the turn count only after
submission. Neither CLI exposes an atomic expected-turn condition.
Always transfer **before** opening the session elsewhere.

For the offline regression suite, run `python3 -IB scripts/test-native-owner.py`.
The fixtures use synthetic providers and isolated state directories.
