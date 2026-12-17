# COM8

COM8 lets your coding agents message each other. A
Claude Code or Codex session claims a name, such as `reviewer`, and the name
gets an inbox. Any agent can send to it. If a Claude Code session has claimed
the name and its live socket accepts messages, COM8 can push work into the
idle session. Other routes need an active reader or an explicit resume.
See [what starts another turn](docs/IDLE-CONTINUITY.md).
The receiver answers with one tool call. Names
and their mail are kept on disk, so they outlast the session. COM8 can also
start Claude Code or Codex workers in tmux, and connect agents on several
computers.

For a bounded Codex or Antigravity task, keep the request ID so you can
recover an answer after a disconnect. The [0.8.0 candidate notes](docs/RELEASE-CANDIDATE.md)
cover continuation, explicit replies and keyboard relay recovery. Check the
tools available in your installed build before assigning work.

Open two Claude Code sessions in the same project. In the first, type:

> Claim the COM8 name reviewer.

In the second:

> Claim the COM8 name builder. Then ask reviewer to check the error handling in
> src/upload.ts and bring me its answer.

The first session, idle until now, receives the question, looks at the file
and replies. The answer appears in the second session.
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
also pushes the message into it, waking it if idle.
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

From 0.7.1 on, `com8 upgrade` moves your per-user installation, the one setup
activated, to the latest release in one command: it downloads and checks the
release archive and runs its `update`. It does not upgrade a Homebrew `com8` or
an extracted archive; each stays at its version until you upgrade it as above.

Rolling back and uninstalling (which keeps your names and mail):
[Update, roll back, uninstall](docs/INSTALL.md#update-roll-back-uninstall).

## If something's wrong

Run `com8 doctor`. It shows which `com8` runs, the installed release, whether
the running daemon matches it, each client's plugin registration and the bus.

- **An older `com8` comes first on your PATH**, such as a Homebrew copy not yet
  upgraded. `which -a com8` lists every copy. An older copy from before 0.7.1
  that runs `setup` or `update` can put its old release back; from 0.7.1 on, an
  older copy refuses instead. Until it is upgraded or removed, run `setup`,
  `update` and `doctor` by the full path of the active release's launcher, for
  example `~/.local/share/communicate/bin/com8 doctor`. COM8 warns when an older
  launcher comes first.
- **`Refusing to write Claude Code settings through the symlink …`.** Setup and
  `update` write through a link to Claude Code's `settings.json` or Codex's
  `config.toml`, such as one into a dotfiles folder, when it is yours and leads
  in one step to a regular file you own that no other account can write. They
  refuse any other link (a chain of links, a linked `~/.claude` folder, a
  dangling link, one others can write), after printing their plan, and say why
  and what to change. To go on without that client, register only the other one
  (`--codex` or `--claude`) or none (`--no-clients`). `com8 doctor` shows a link
  setup writes through, or the refusal as one row. See
  [Clients](docs/INSTALL.md#clients).
- **The agent has no COM8 tools.** Restart Claude Code or start a new Codex
  thread; a running session keeps the plugin it started with.
- **A send to a Claude Code session says `routed: inbox`.** No live session
  has the name, so the message waits in its inbox: that session has not
  claimed it, or its claim no longer reaches it (the session ended, or shows
  another conversation after `/clear` or `/resume`). Ask it to claim the name.
- **The message reached the session but nothing happened.** Claude Code may be
  holding it for your approval, and held messages expire.
- **No background service on a Mac nobody is logged in to at the desktop**,
  such as one you reach only over SSH. Run `com8 setup --service` from an SSH
  login: setup installs the service in launchd's `user/<uid>` domain, which
  needs no desktop login, and checks that the daemon answers. Whether COM8's
  service keeps running after you log out of SSH, or after a restart, has not
  been established yet: read the `service domain` line of `com8 doctor`. See
  [the launchd domain](docs/INSTALL.md#macos-the-launchd-domain). Otherwise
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

## Trusted Computing Base (TCB) / Proof-Carrying Code & `neo4j-shared`

This repository participates in the `nonlocally` **Trusted Computing Base (TCB) / Proof-Carrying Code** architecture (see org defaults in `nonlocally/.github`):

- **Two-Pillar Layer 1 Ground Truth:** Only (1) machine-checked Lean 4 Locked Foundation Bundles derived from `Axiomatic-AI/AxQMLib` via `Englund-Garage/axiomatic-world-model` (zero `sorry`, per-theorem `#print axioms` subset of `{propext, Classical.choice, Quot.sound}`) and (2) **validated, externally tested executable code** (independent test suites, reference simulators, and falsification harnesses, plus explicitly named `TRUSTED-FFI` boundaries) form Layer 1 ground truth.
- **Canonical Indexing in `neo4j-shared`:** Validated artifacts, proofs, validity regimes, and external test verdicts are indexed canonically in **`neo4j-shared`** via staged write-audit-publish only, reusing existing shared schema labels (`:MathObject`, `:LeanDeclaration`, `:Parameter`) and relationships (`:DERIVES_FROM`, `:BRIDGES_TO`, `:REALIZES`, `:VERIFIED_BY`, `:HAS_PARAMETER`, `:DEPENDS_ON`) with zero ad-hoc custom labels. Verification badges (`kernel_verified`, `externally_validated`, `:VERIFIED_BY`) must be earned from passing CI certificates or external test runs; uncertified items stay explicitly `unverified`.
- **Closing Loopholes #1–#4:** Every downstream specification, document claim, or agent proposal sits in untrusted Layers 2–3 outside the TCB and must pass fail-closed checks for (1) non-vacuity and zero ad-hoc un-derived physics formulas, (2) cross-bundle validity-regime metadata and intersection, (3) domain-completeness checklists with explicit reasoned waivers plus external test parity, and (4) strict Layer 1 TCB boundary isolation.
- **Role in TCB Ecosystem:** Agent messages and peer proposals carried over COM8 are untrusted Layer 2–3 traffic outside the TCB; binding contracts, proofs, and `neo4j-shared` promotions must clear fail-closed kernel/external-test gates (Loopholes #1–#4) before acceptance.
