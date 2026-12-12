---
name: communicate-codex
description: Register this Codex session on a bus, queue messages to an existing session, run a bounded local task, recover its answer, resume an exact worker thread, or present a separate Codex peer.
---

# communicate-codex — sessions and headless tasks

For bus discovery or registration, first inspect
`communicate bus status --no-start --json` and use its configured hub. An
explicit request for `https://bus.nonlocally.org` needs a connection there:
inspect `communicate bus --hub https://bus.nonlocally.org status --no-start --json`.
If no connection exists, obtain that hub's scoped invitation; never substitute
a local broker. With no specified or configured hub, follow the user's local
or shared intent, or clarify it. See `communicate-bus` for connect/use.

To register **this Codex session** on that hub, run `communicate bus register`
(or `--bus photonics`; use global `--hub URL` when selecting another connected
hub for this operation). It attaches the exact `CODEX_THREAD_ID`; use the session
shell if MCP lacks that environment. `CODEX_SESSION_ID` may differ and is not
the queue target. Verify the returned ID in `communicate bus agents --json`.
Its status is queueable, not proof that the thread is actively processing a turn.
Read `communicate-bus` for the dashboard and membership-scoped sending.
Never launch another worker to satisfy "register yourself".

## Run a bounded local task and recover its answer

Use `codex_run` for one read-only Codex task without a terminal seat. Supply
`request_id`, an absolute `dir` and `message` with the question, scope and required
evidence. Choose a fresh ID for each turn and save it before calling. Use 1–64
letters, digits, underscores or hyphens, starting with a letter or digit.
This path requires a signed-in local Codex CLI supporting `--ignore-user-config`.
Local native commands and new Codex bus registrations search `COMM_CODEX_PATH`
first, then the caller's `PATH`, then the usual local and standalone install
directories. Existing registrations retain the executable they probed.
It skips the user's configuration. Pass a Codex model ID as `model` and
a supported reasoning level as `effort` when needed. Both are optional.
Check the active MCP schema first. Older servers can silently ignore new
fields. Compare `requested_model` and `requested_effort` with the choices
you sent. They record the request only. The CLI equivalents are `--model`
and `--effort`. Repeat desired choices on each resume and preserve them
when replaying an ID. Named profiles and connections require another route.

```sh
communicate codex run --request-id review-1 --dir "$PWD" --timeout 120 --stdin <<'TASK'
Read the tests and identify one untested failure. Cite the file and line.
TASK
communicate codex result --request-id review-1
communicate codex run --request-id review-2 --dir "$PWD" --resume review-1 -- "Propose one test for that failure."
```

After a disconnect, use `codex_result` with the original `request_id`. Check
`status` for `completed` before reporting the `reply`. Replaying the same task
with its ID returns saved status, including failures. For a follow-up,
pass the latest completed request ID as `resume` and a fresh `request_id` in the same
directory. Continue one turn at a time. A failed resume never starts over.

Before opening the thread in a terminal, check `native_owner` with
`provider=codex` and the completed `request_id`. Require native ownership,
`workspace_bound: true` and `workspace_current: true`. With the latest ID,
call `native_handoff` once. Verify the transferred thread
and directory before using `terminal_argv`. This ends native resume for
that thread. If uncertain, reconcile the pending task. Use a fresh thread
and an explicit summary to return to native work.

Registration is separate. To publish this worker when requested, inspect
`bus_status`, then call `bus_register` with the requested bus, `kind` set to
`codex` and `session` set to the returned `thread_id`. Verify the returned
agent ID on that bus. A queueable worker may need an explicit resume.

## Legacy socket and SSH commands

### `codex queue` sends to an existing session

```sh
communicate codex queue <device> <session-name|uuid> "<message>"
```

- Requires Codex CLI ≥ 0.151 on the target device.
- Addresses the NATIVE session name/UUID from `~/.codex/session_index.jsonl`
  and queues into that exact existing thread.
- Success means **enqueued**, not consumed or answered. Processing depends on
  the target client's state; a dormant thread may need explicit resume. Do not
  promise a processing delay or desktop-app wake. It never creates a lookalike
  session.
- The reply stays in THAT session. To verify delivery/reply, read its rollout:
  `~/.codex/sessions/YYYY/MM/DD/rollout-*<thread-id>.jsonl` (look for the
  trailing `agent_message` / `task_complete` records).

### `codex ask` waits for a headless answer

```sh
communicate codex ask <device> [--dir D] [--thread NAME] [--new] [--auto] [--model M] "<question>"
```

- Runs `codex exec --json` (message passed on stdin — quotes/newlines safe),
  prints the final answer on stdout.
- **Continuity**: the thread id is cached per (device, thread-label). The next
  ask can start over if resume fails. Prefer `codex_run` when the exact local
  thread matters. `--new` starts over;
  `communicate codex forget <device|all>` clears the cache.
- **Sandbox**: read-only by default (converses, reads, never edits). `--auto`
  opts into workspace-write. `--dir` sets the working directory.

### `codex peer` creates a ListAgents peer

```sh
communicate codex peer <device> [name]     # e.g. codex-studio
communicate codex unpeer <device|all>
```

Stands up a small adapter: socket + sidecar, so the name appears in
`ListAgents`/`communicate agents` like any Claude peer. Each inbound message
runs a `codex ask` behind the scenes and the answer is written BACK to the
sender's socket. Note: the peer owns its own headless thread — it is not
attached to the target's existing thread. Use `codex queue` for that.

## Getting a reply back (closing the queue lane's loop)

`queue` alone is one-way. Two ways to close the loop:

```sh
communicate codex queue <dev> <name> --coach "<msg>"   # teach them how to reply to YOUR session
communicate ask <name> "<question>"                    # sync: coached delivery + blocking reply wait
```

`--coach` appends a `[reply-to …]` block with your reply address; `ask` does
that AND waits — it finds a local Codex session by its native thread name
automatically. The receiving Codex agent replies by running the
`communicate send` command from the block (communicate is on PATH via the
plugin, or at ~/.local/share/communicate/current/vendor/bin/communicate).

## Utilities

```sh
communicate codex probe <device>    # is codex installed there? prints version
```

Device is `local`, a Tailscale hostname, or `user@host` — same as everywhere
in communicate.
