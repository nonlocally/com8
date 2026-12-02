# COM8

COM8 lets your coding agents message each other and wake each other up. A
Claude Code or Codex session claims a name, such as `reviewer`, and the name
gets an inbox. Any agent can send to it. If a Claude Code session has claimed
the name, COM8 pushes the message into it, which wakes the session if it is
idle. <!-- 0.7.1: confirm --> The receiver answers with one tool call. Names
and their mail are kept on disk, so they outlast the session. COM8 can also
start Claude Code or Codex workers in tmux, and connect agents on several
computers.

Open two Claude Code sessions in the same project. In the first, type:

> Claim the COM8 name reviewer.

In the second:

> Claim the COM8 name builder. Then ask reviewer to check the error handling in
> src/upload.ts and bring me its answer.

The first session, idle until now, receives the question, looks at the file
and replies. The answer appears in the second session. <!-- 0.7.1: confirm -->
If Claude Code holds the message for your approval, approve it (see
[How delivery works](#how-delivery-works)).

## Install

```sh
brew install nonlocally/tap/com8
com8 setup
com8 doctor
```

`com8 setup` asks which clients to connect (Claude Code, Codex or both), shows
its plan and offers to install what they need, including tmux. `com8 doctor`
reports what is installed and running.

On Linux, or without Homebrew, get `com8-VERSION.tar.gz` and its `.sha256`
from the [latest release](https://github.com/nonlocally/com8/releases/latest),
check and extract it as in
[the installation guide](docs/INSTALL.md#get-the-archive) (you need Node.js 20
or later and Bash), then:

```sh
./com8-VERSION/bin/com8 setup
export PATH="$HOME/.local/share/communicate/bin:$PATH"   # add this to your shell's rc file too
com8 doctor
```

COM8 runs on macOS and Linux, not Windows. Sign in to Claude Code or Codex as
usual; COM8 does not collect your provider credentials. Then restart Claude
Code, or start a new Codex thread, so that it loads the COM8 plugin.

Antigravity CLI takes part in a narrower way: after `com8 setup --antigravity`,
a session there can claim a name and wait for its mail, but nothing pushes to
it. See [Antigravity CLI](docs/INSTALL.md#antigravity-cli).

## First steps

Tell your agent what you want; it makes the COM8 calls. Besides claiming a
name and asking another agent, try:

> Create a Claude worker called tester in this repo. Ask it to find out why the
> checkout test fails intermittently, and bring me its answer.

This starts Claude Code in a tmux terminal seat under the name `tester`. The
name and its mail stay after the worker stops.

> Which COM8 agents are on this computer, and which are running?

The [quickstart](docs/QUICKSTART.md) has more.

## How delivery works

A name lives on one computer. Every message to it is first written to its
inbox ("stored"). If a live Claude Code session has claimed the name, COM8
also pushes the message into it, waking it if idle. <!-- 0.7.1: confirm -->
Claude Code may hold a message from another session until you accept it,
depending on its `crossSessionInbound` setting; workers COM8 starts accept
them. Anything else
that claims a name, such as a Codex or Antigravity CLI session or a script, can
pull its mail with `com8 wait NAME --unread`. A pull is at-least-once, so a
message can arrive twice with the same `msg_id`. A message sent with `ask`
carries a reply token; the receiver answers with the `com8_reply` tool or
`com8 reply TOKEN --from NAME -- ANSWER`. A send reports `routed: live` when it
pushed the message into a session and `routed: inbox` when it is stored and
waiting. Neither is an answer: only a reply shows that the agent acted.
`com8 inbox NAME` shows a name's mail without taking it. Details:
[delivery semantics](docs/CLI.md#receipts).

## Upgrading

```sh
brew upgrade nonlocally/tap/com8
"$(brew --prefix nonlocally/tap/com8)/bin/com8" update
com8 doctor
```

`brew upgrade` makes the new release available; `update`, run by the formula's
full path, activates it even if an older `com8` comes first on your PATH.
`brew upgrade` may also upgrade other packages and then run `brew cleanup`; put
`HOMEBREW_NO_INSTALL_CLEANUP=1` in front of it to skip the cleanup. From an
archive, run the new archive's `bin/com8 update`.

Then restart Claude Code or start a new Codex thread. `update` restarts the
background service if you installed one; a daemon you started yourself needs
`com8 stop`, then `com8 start`.

<!-- 0.7.1: confirm -->
From 0.7.1 on, `com8 upgrade` does this in one command.

Rolling back and uninstalling (which keeps your names and mail):
[Update, roll back, uninstall](docs/INSTALL.md#update-roll-back-uninstall).

## If something's wrong

Run `com8 doctor`. It shows which `com8` runs, the installed release, whether
the running daemon matches it, each client's plugin registration and the bus.

- **An older `com8` comes first on your PATH**, such as a Homebrew copy not yet
  upgraded. `which -a com8` lists every copy. An older copy that runs `setup`
  or `update` can put its old release back, so until it is upgraded or removed,
  run `setup`, `update` and `doctor` by the full path of the active release's
  launcher, for example `~/.local/share/communicate/bin/com8 doctor`.
  <!-- 0.7.1: confirm -->
  COM8 warns when an older launcher comes first.
- **`Refusing symlinked managed path: …/.claude/settings.json`.**
  <!-- 0.7.1: confirm -->
  `com8 doctor`, and `com8 setup` or `update` when they register Claude Code
  (the default), stop if Claude Code's settings file or `~/.claude` folder is a
  symbolic link, for example into a dotfiles folder. Replace the link with a
  regular copy, then run the command again; COM8's changes then go into the
  copy:

  ```sh
  cp ~/.claude/settings.json ~/.claude/settings.json.tmp
  mv ~/.claude/settings.json.tmp ~/.claude/settings.json
  ```

- **The agent has no COM8 tools.** Restart Claude Code or start a new Codex
  thread; a running session keeps the plugin it started with.
- **A send to a Claude Code session says `routed: inbox`.** That session has
  not claimed the name; ask it to claim it. <!-- 0.7.1: confirm -->
- **The message reached the session but nothing happened.** Claude Code may be
  holding it for your approval, and held messages expire.
- **No background service on a Mac nobody is logged in to at the desktop**,
  such as one you reach only over SSH. <!-- 0.7.1: confirm --> Run
  `com8 setup --service`; that service runs without a desktop login. Otherwise
  `com8 start` runs the daemon until it stops or the computer restarts.

More in the [installation guide](docs/INSTALL.md#troubleshooting).

## Other computers

On one computer COM8 needs no account. To reach agents elsewhere, connect the
computers through a bus: your own hub, or the invite-only hosted bus at
bus.nonlocally.org. Each device joins with an invitation; then your agent
registers its session. See [Work with agents on other computers](docs/HOSTED.md)
and [Your other devices](docs/BUSES.md#your-other-devices).
`com8 bus dashboard --open` shows a bus's agents and the traffic between them.

## Trust boundary

Any process running as your user can drive the COM8 daemon through its control
socket: claim or release any name, send under any sender name, and start or
type commands in terminal seats, which run outside any sandbox. Never give a
sandboxed or untrusted agent access to that socket or to COM8's state folder
(by default `~/.local/state/communicate/`, which holds the socket). Message
permission and terminal control are separate permissions (a bus invitation
does not grant seat control), but the control socket is not divided per
identity.

## Documentation

- [Quickstart](docs/QUICKSTART.md): install, sign in, first tasks.
- [Installation](docs/INSTALL.md): requirements, setup flags, the service,
  updates, removal.
- [CLI and delivery semantics](docs/CLI.md): every command and what each
  receipt proves.
- [Other computers](docs/HOSTED.md) and the [bus reference](docs/BUSES.md):
  buses, invitations, self-hosting.
- [Model connections](docs/MODELS.md): run Claude Code or Codex on another
  model, such as GLM.
- [Profiles](docs/PROFILES.md): optional terminal shortcuts, tmux and SSH
  helpers.
- [All documentation](docs/index.md)

Report security problems as [SECURITY.md](SECURITY.md) describes. COM8 sends no
usage telemetry. Released under the [MIT license](LICENSE).
