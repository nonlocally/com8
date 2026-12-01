# Installation

With Homebrew installed, start here:

```sh
brew install nonlocally/tap/com8
com8 setup
com8 doctor
```

Setup lets you choose Claude Code, Codex, and optional tools, and review any
missing software before installing it. Sign into your selected provider, then
open a fresh session and ask your agent to create peers, send messages, or
coordinate work. See the [Quickstart](QUICKSTART.md) for examples and
[Homebrew](#homebrew) below for upgrades and removal.

You can also install from the [COM8 0.7.0 release archive](https://github.com/nonlocally/com8/releases/tag/v0.7.0).

## Requirements

| Needed for | Requirement |
|---|---|
| Launch the archive | macOS or Linux; Node.js 20 or later; Bash |
| COM8 runtime | Python 3.9 or later; guided setup can install it when missing |
| Terminal seats and spawned executions | tmux; included in guided dependency checks when either client is selected, even without a terminal profile |
| Agent sessions | Claude Code CLI and/or Codex CLI; guided setup offers missing clients, with login separately selected; see [Clients](#clients). Antigravity CLI is optional and never installed by setup |
| Other devices | SSH; Tailscale optional |
| Optional profiles | Bash 4+ and fzf; tmux for terminal, jq and SSH for mesh; see [PROFILES.md](PROFILES.md) |

Guided setup can install missing dependencies and clients for selected features.
It can also join a shared bus using your invitation; this is an explicit choice.
Provider sign-in remains with the provider, and installation alone grants no hosted access.
Node.js must already be available to start the archive's installer; the COM8
Homebrew formula supplies Node and the core runtime dependencies.

Windows is not supported. Running COM8 inside WSL2 has not been tested. COM8 is
also a reserved device name on Windows, so a native Windows checkout of this
repository can fail on paths that contain it.

## Get the archive

The release provides `com8-VERSION.tar.gz` and its matching `.sha256` file.
Download both, then verify the archive before extracting it:

```sh
curl -fLO https://github.com/nonlocally/com8/releases/download/v0.7.0/com8-0.7.0.tar.gz
curl -fLO https://github.com/nonlocally/com8/releases/download/v0.7.0/com8-0.7.0.tar.gz.sha256
shasum -a 256 -c com8-0.7.0.tar.gz.sha256
tar -xzf com8-0.7.0.tar.gz
```

The archive contains the CLI, the MCP server, the plugin, the daemon, and its
production Node dependencies. COM8 itself needs no Git checkout, npm account, or
registry access to install from the archive. Installing missing third-party
tools does need network access to their installation sources. An archive copied
to a machine over SSH installs exactly like a downloaded one.

## Run setup

For Homebrew, run `com8 setup`. From an extracted archive, use:

```sh
./com8-0.7.0/bin/com8 setup
```

With no flags in an interactive terminal, `setup` guides you through the clients,
terminal/mesh tools, optional Ghostty, service and bus choices. It shows the selected
package and configuration actions before asking you to apply them. Use
`--guided` to request that flow explicitly. Declining or reaching end-of-input
at confirmation does not authorize installation.

For automation or a selection you already know, use explicit flags:

```sh
# Preview only: no downloads, login, package installation or configuration writes.
./com8-0.7.0/bin/com8 setup --install-missing --claude --codex --terminal --mesh --dry-run

# Apply that selection; omit either client or profile you do not want.
./com8-0.7.0/bin/com8 setup --install-missing --claude --codex --terminal --mesh --yes

# CLI-only configuration, including on a server:
./com8-0.7.0/bin/com8 setup --no-clients --no-service
```

Add `--ghostty` on macOS to select the application, the configured Nerd Font,
and the terminal profile. It is never inferred from a server or terminal selection. `--terminal` and
`--mesh` select the corresponding owned profiles. Without `--install-missing`,
these selections require their dependencies to be present and report any missing
ones. New noninteractive selections require `--yes` and an explicit client choice
(`--claude`, `--codex`, or `--no-clients`). `--guided --dry-run` does not prompt;
it plans only the explicitly selected features and core requirements.
Selecting a client includes tmux for agent seats; it does not select terminal
configuration. `--no-clients` without terminal/Ghostty selection can omit tmux
for messaging-only use.

Existing explicit commands such as `setup --claude`, `setup --no-clients`, and
`profile install` retain their configuration-only behavior. Bare setup without a
terminal also retains its prior behavior; it does not silently authorize package
downloads. `update` remains the explicit release activation command.

| Flag | Effect |
|---|---|
| `--guided` | Choose features interactively and review the installation plan. |
| `--install-missing` | Permit installation of missing dependencies for the selected features after confirmation, or with `--yes`. |
| `--claude`, `--codex` | Select clients for plugin registration. In configuration-only setup, with none of `--claude`, `--codex` and `--antigravity`, setup attempts both existing CLIs; with any of them, it attempts Claude Code and Codex only when they are named. |
| `--antigravity` | Install the plugin in Antigravity CLI. It is registered only when named; plain setup does not add it. In configuration-only setup; guided setup does not offer it yet. See [Antigravity CLI](#antigravity-cli). |
| `--no-clients` | Install the CLI only; register clients later with `com8 setup --claude`, `--codex` or `--antigravity`. |
| `--terminal`, `--mesh` | Select owned profiles and check their required tools. |
| `--ghostty` | Explicitly select Ghostty, its configured font, and the terminal profile on macOS. |
| `--model` | Configure a named model connection (0.5 and later) with a hidden key prompt. Requires a terminal; automation uses `com8 model add --key-file` or `--key-stdin`. |
| `--bus=local` | Select local bus operation without starting a broker; keep saved remote connections. |
| `--bus=HTTPS_ORIGIN` | Select a shared hub this installation has already joined. Does not enroll a new device. |
| `--bus-invite-file=/absolute/path` | Join using a private invitation file owned by you. Cannot be combined with `--bus`. |
| `--yes` | Confirm the explicit installation selection; does not authorize provider login. |
| `--login-claude`, `--login-codex` | Request the selected provider's interactive login separately; skip it if already logged in. Requires a terminal. |
| `--service` | Also install the per-user daemon service (launchd or systemd `--user`). |
| `--no-service` | Leave an existing managed service untouched during an update. |
| `--service-inherit=NAME` | Add an allowed variable to the service environment, such as `CLAUDE_CONFIG_DIR` or `CODEX_HOME`. Repeat for each variable. |
| `--dry-run` | Print the selected setup/dependency plan and change nothing. Use `com8 profile preview` for the exact profile paths and conflicts. |

### Choosing a model

Guided setup (0.5 and later) can add a model API connection, such as GLM, to
power Claude Code or Codex directly. This is optional and does not change ordinary
client defaults or subscription login. The service's canonical HTTPS `/v1`
address, model ID and scoped key are needed; setup never guesses a public
endpoint or uses a bus credential for inference. Use `com8 setup --model` to
configure it later. The key prompt is hidden; automated configuration uses a
private file or stdin through `com8 model add`.

Setup saves the connection without making a model request. `com8 model doctor`
checks catalog access separately; an actual coding task establishes inference
and tool use. See [model connections](MODELS.md) for the nonlocally endpoint
and client requirements. Model connections require release 0.5 or later (0.6.0 is the first
COM8-named release).

### Choosing a bus

Setup keeps your existing connection unless you explicitly choose another. For
local work, no hosted account is needed. For a shared hub, get an invitation
from its administrator, enter it at the hidden prompt, and confirm the displayed
HTTPS destination. You can finish installation and connect later with
`com8 setup --guided`.

Automated setup accepts `--bus-invite-file=/absolute/path` alongside an explicit
client selection and `--yes`. The file must be a regular, non-symlink file owned
by your account with no permissions for other accounts, for example mode `0600`.
The invitation travels to the bus command through standard input and is never
printed. Dry-run does not read its contents or contact the hub. Setup does not
delete your invitation file; remove it yourself when it is no longer needed.

If joining fails after core installation, setup reports the connection failure
and keeps the installed core available. Correct the invitation or connection and
retry. Agent publication is a separate action, performed by your agent when you
ask it to join a bus. See [connecting agents](HOSTED.md) for general and private
bus workflows.

### Installing missing tools

On macOS, guided setup uses Homebrew and includes Homebrew bootstrap in the
reviewed plan if it is needed. Selected clients require tmux for agent seats.
Terminal selection additionally requires Bash 4+ and fzf;
mesh adds jq and SSH. Selected Claude Code and Codex use their Homebrew casks;
Ghostty and the font are installed only when selected.

Package availability follows [Homebrew's platform requirements](https://docs.brew.sh/Installation).
The fresh-package CI check uses macOS 15 with Apple Silicon;
the core runtime matrix also uses macOS 14 with existing dependencies.
If Homebrew cannot supply a dependency, setup reports its error and stops;
it does not silently opt into an unsupported source build.

On Linux, system-tool recipes use `apt-get` where available. Provider clients use
their official native installers. Missing Ghostty on Linux requires manual
installation; the plan reports it before applying changes. A system without a
supported recipe receives a manual prerequisite instruction. COM8 does not add
a new package manager or a substitute container backend for that system.

Existing provider executables are not implicitly upgraded. If an installed
client lacks COM8's required capabilities, setup reports that failure so you can
choose how to update it. Installing software and signing into it are separate:
`--yes` alone never starts login. Login uses the provider's own interactive CLI;
COM8 does not collect your password or create a hosted account.

Third-party package installation is not part of COM8's configuration rollback.
If a later step fails, installed packages remain available; COM8 does not remove
them during a retry, rollback or uninstall. Core setup and profile installation
have their own ownership and recovery boundaries, and report any recovery needed.

### Installed configuration

Core setup verifies the archive against its manifest; copies the
release to `~/.local/share/communicate/<version>-<hash>/`, which is never modified
again; points the stable link `~/.local/share/communicate/current` at it; creates
`~/.local/share/communicate/bin/com8` and `bin/communicate`; registers the plugin
with the clients you named through their own CLIs; optionally installs the
service. If activation fails, setup attempts to restore the previous state and
reports any recovery still needed.

Then:

```sh
export PATH="$HOME/.local/share/communicate/bin:$PATH"   # add to ~/.bashrc, ~/.zshrc, or equivalent
com8 doctor
```

`doctor` reports the executable in use, the installed release and its source
commit, the running daemon and whether it runs the installed release, client
registration and the cached plugin version, the managed service, and optional
dependencies. It also reports the selected bus, enrollment and reachability,
including saved connections that are offline. It never starts a daemon and never
prints credentials. A bus worker heartbeat does not prove a model is running.

## Clients

After `setup --claude`, restart Claude Code. After `setup --codex`, start a new
Codex thread. A running session keeps the plugin it loaded at start.

The plugin is `communicate@communicate` from the marketplace `communicate`, served
from the installed release. Setup records what was registered before it ran
(installed, enabled, marketplace source, and for Codex the plugin's user
configuration) and restores that installation and its settings on uninstall. If you edit those client
settings after setup, later setup, rollback, or uninstall refuse to replace them
until you reconcile the change; they are never silently overwritten. Client
plugin registration is verified with Claude Code's `claude plugin` commands and
Codex CLI 0.156.1's `codex plugin` commands.

Codex queued delivery requires `codex queue`. Plugin setup also requires the
client's versioned configuration API so existing settings can be restored safely;
setup checks these capabilities before replacing a registration. Installation and
restoration are verified with Codex 0.156.1; queued input is also verified with
0.153.4. These are separate from full model and platform qualification, recorded
in [PROVIDER-QUALIFICATION.md](PROVIDER-QUALIFICATION.md).

Avoid concurrent edits to client configuration while setup, rollback, or removal
is running. Changes already present are checked before replacement; client CLI
commands do not provide a transaction spanning all registration changes.

### Antigravity CLI

`com8 setup --antigravity` installs the `communicate` plugin with
`agy plugin install`. Start a new Antigravity session afterwards. Antigravity CLI
keeps its own copy of a plugin, under `~/.gemini/config/plugins`, made by
following any symbolic links in it, and does not look at the source again. Five
things follow.

- The copy starts the installed release by absolute path, so the MCP server it
  runs is the current one after every update. Its skills and version are the
  copy's own, so once the plugin is registered, every later `com8 setup` and
  `com8 update` without `--no-clients` installs the copy again, and `com8
  rollback` installs the previous release's. A dry run of setup or update
  shows that step, what the real run would do if the copy had been changed,
  and that it skips a plugin store that has become a symbolic link;
  `com8 rollback --dry-run` does not show it.
- Setup records what was there before: nothing, or another `communicate` plugin
  and whether it was enabled. That plugin is kept aside, under `client-backups`
  in the data folder, and `com8 uninstall --antigravity` or a full
  `com8 uninstall` puts it back, enabled or disabled as it was. It is kept as
  Antigravity copies a plugin: a symbolic link in it is kept as the file or
  folder it points to, so the copy needs nothing outside it. No copy could put
  back a plugin with a link that points nowhere or loops, or with anything that
  is neither a file nor a folder, so such a plugin is refused. A copy that this
  installation itself left in Antigravity, from a setup whose record is gone, is
  recognised by the data folder its server names, as an absolute path, and is
  not taken for it. Unless it holds nothing but files of COM8's plugin, it is
  kept aside all the same, so a wrong guess leaves a copy behind and never loses
  the plugin. If you put the earlier plugin back yourself, uninstall finds
  it back and only sets its enablement as it was; if a put-back that did not
  finish left only a part of it, uninstall puts it back whole. If its kept
  copy has been deleted, uninstall says so: it removes COM8's copy, and leaves
  any other plugin where it is. A plugin Antigravity had disabled stays
  disabled across a reinstall, so setup enables it.
- What you change afterwards is kept. A copy you disabled is not changed by
  `com8 setup --antigravity` or `com8 uninstall --antigravity` until you enable
  it again. A copy you replaced is yours: uninstall leaves it, ends ownership,
  and says where the plugin from before setup is kept. After a step that did
  not finish, the exceptions below apply; they drop nothing but COM8's own
  plugin and parts of it, and parts of the plugin from before setup, which
  stays kept whole. If you removed the copy, uninstall still puts back what was
  there before setup.
- A command that does not name this client is never stopped by it. If its CLI is
  missing, its plugin list cannot be read, its store is a symbolic link, the
  copy is no longer what setup left, or a step fails, an update, a rollback and
  a full uninstall say so and go on. `com8 uninstall --purge` still refuses
  while the registration remains, as it does for the other clients.
- Before any command changes the client, the registration is written, saying
  which copies of COM8's plugin the client may then hold, and whether the
  plugin from before setup is being put back. A command that cannot write it
  leaves the client as it is. A step that succeeds or is undone replaces it. If
  a step fails and the plugin cannot be put back either, or the command is cut
  off, it stays. A failed step's message says so and where the plugin from
  before setup is kept; a command that is cut off prints nothing, and
  `com8 doctor` shows that a step did not finish. The next
  `com8 setup --antigravity`, update or uninstall then takes COM8's own copies
  as its to replace, enabled or not,
  including a copy the client did not finish while installing it or putting it
  back. It also takes for COM8's a plugin that carries a version COM8 was
  installing or putting back, or whose server names this data folder, such as
  a copy of COM8's plugin that you edited. That is a guess, so the command
  keeps a copy of such a plugin under `client-backups` and says where, unless
  every file in it is a file of COM8's plugin of some release this installation
  has staged: then it keeps no copy and says that. Any other plugin is yours:
  an update leaves it and setup refuses it. The one exception is the plugin from
  before setup, put back by hand or partly back after a put-back that did not
  finish: an update leaves it, `com8 setup --antigravity` replaces it again,
  keeping it aside and recorded, and uninstall puts it back whole.
  If the installer's ledger itself cannot be written, the message says that
  too.

A rollback to a release from before Antigravity CLI was supported ends the
registration, since that release has no plugin for it and could not remove the
record itself. It changes the client before it makes the older release current,
so a rollback cut off in that step leaves `com8` the release that can finish it:
run the rollback again, or `com8 uninstall --antigravity`. One cut off after
that step leaves the client as that step left it and the registration in
place, where the older release cannot see it; the newer release's own `com8`,
`src/com8.mjs` in its folder under the data folder, ends it with
`uninstall --antigravity`. A rollback that fails in a later step keeps the
registration. If the client holds
COM8's copy, enabled or not, or nothing, what was there before setup is put
back; if it already holds that plugin, only its
enablement is set as it was, and if a step that did not finish left a part of
it, it is put back whole; a plugin you replaced it with stays. If the client
cannot be looked at, or putting back fails, the plugin is left where it is, and
the message says where the plugin from before setup is kept and how to remove
COM8's copy; if the plugin Antigravity held could not be put back either, it
says to check `agy plugin list`. A full `com8 uninstall` of a release that
supports Antigravity CLI lists what COM8 set aside under `client-backups` and no
registration needs any more, each as an earlier plugin: plugins from before
setup, copies of a plugin taken for COM8's by a guess, copies of COM8's own
plugin left by a command that was cut off, and what is left of a copy whose
removal stopped part way. They are yours to remove. What a command cut off
while it was making a copy leaves, named `antigravity-unfinished-` and a
suffix, is listed the same way, and the next command that keeps or drops a copy
removes it.

Guided setup and setup with `--bus` do not take `--antigravity`, and with no
client chosen they leave an installed copy as it is. Run `com8 setup
--antigravity` afterwards to refresh it.

An Antigravity session has no socket that COM8 can push to. It receives mail by
waiting for it: see the `communicate-antigravity` skill, and
[CLI.md](CLI.md) for what `com8 wait --unread` promises. Installation, update,
rollback and removal were last run against Antigravity CLI 1.5.15, in a home of
its own, before COM8 changed how it copies the plugin it keeps aside. The plugin
folder passes Antigravity CLI 1.5.20's own `agy plugin validate` with no errors.
The failure paths (a step that fails, a restore that fails, a plugin list
that cannot be read, a command that is cut off, a copy left unfinished) are
tested with a stand-in for the CLI that fails on purpose. Whether Antigravity
CLI itself can leave an unfinished copy has not been measured. The plugin's
tools ask for approval in a session as any MCP tool does.

## The daemon

`com8 start` runs an unmanaged daemon for the current login. `com8 setup --service`
installs a managed one:

- macOS: `~/Library/LaunchAgents/com.communicate.com8.plist`
- Linux: `~/.config/systemd/user/communicate-com8.service`

The service runs the installed release with an explicit environment: your home,
the state directory, the device name, and a PATH containing the selected Python
and standard executable directories. Use `--service-inherit=PATH` to pass your
current PATH explicitly. An installation in
an isolated home gets a scoped service name, so a qualification install can
never replace your real service. A previous definition under the same name is
backed up before replacement. Only one daemon owns a state root at a time.

## Update, roll back, uninstall

If you installed optional profiles, remove their configuration separately with
`com8 profile uninstall` before removing COM8 itself.

```sh
com8 upgrade --check                    # active, launcher and latest versions; changes nothing
com8 upgrade                            # move to the latest published release
/path/to/com8-0.7.0/bin/com8 update     # or update from an archive you verified yourself
com8 rollback --dry-run
com8 rollback
com8 uninstall --claude                 # remove only this client's registration
com8 uninstall --antigravity            # the same for Antigravity CLI
com8 uninstall                          # remove owned integrations, service, executable links
com8 uninstall --purge                  # also delete retained release payloads
```

Rules that hold throughout:

- A release directory is never changed in place; `update` stages the new one
  and switches `current`. `rollback` switches back to the retained previous
  release and re-registers clients on it.
- Setup only ever replaces what it still owns. A client registration, executable
  link, or service file that someone else changed is kept, and setup says so.
- Uninstall preserves identities, saved messages, credentials, and configuration
  under `~/.local/state/communicate/`. `--purge` removes release payloads only,
  and refuses while any owned integration remains.
- An interrupted run leaves `~/.local/share/communicate/install.lock` with the
  owner's PID and start time. `doctor` shows it. After confirming that process is
  gone, rename that exact directory out of the way and retry; COM8 never removes
  another process's lock.

### Upgrade with `com8 upgrade`

`com8 upgrade` (0.7.1 and later) moves your per-user installation, the release
that `~/.local/share/communicate/current` points to, to the latest published
release or to `--version X`. It runs only when you ask; COM8 never checks for
releases in the background. In order, it:

1. finds the latest release through GitHub's redirect from
   `https://github.com/nonlocally/com8/releases/latest` to the release tag, which
   is not subject to the API's rate limit. If that gives no tag, it asks
   `https://api.github.com/repos/nonlocally/com8/releases/latest` (60
   unauthenticated requests an hour per address). `--version X` skips this step.
2. downloads `com8-X.tar.gz` and `com8-X.tar.gz.sha256` into a new private
   temporary folder (mode 0700) under `TMPDIR`, or the system's temporary folder
   when it is unset;
3. checks the archive against that SHA-256 before reading anything in it;
4. extracts it, refusing absolute paths, `..`, links that leave the release
   folder, writes through a link, and anything other than files, folders and links;
5. checks that the archive's `package.json` and `vendor/release.json` both name X;
6. runs that release's own `com8 update` through `bash`, exactly as
   `bash ./com8-X/bin/com8 update` from the archive would;
7. removes the temporary folder, also when a step fails or the command is
   interrupted. An interrupt before the update starts changes nothing.

The temporary folder needs room for the archive and its extracted copy, about
40 MB for 0.7.0. Running the launcher through `bash` means a temporary folder on
a `noexec` mount works. If the default folder is too small or shared, point
`TMPDIR` at a private folder of your own for the command.

```sh
com8 upgrade --dry-run                  # download and verify, then run the new release's update --dry-run
com8 upgrade --version 0.7.1            # a specific release
com8 upgrade --version 0.7.0 --allow-downgrade
com8 upgrade --version 0.7.1 --reinstall  # 0.7.1 again, when 0.7.1 is the active release
com8 upgrade --no-clients               # client and service flags pass to the new release's update
```

An older release needs `--allow-downgrade`, and the release that is already active
needs `--reinstall`. Without them, `com8 upgrade` says the active release is
current, exits 0 and changes nothing; naming an older release with `--version`
fails. `--check` and `--dry-run` never change anything. A failure before the new
release's `update` starts changes nothing either; if that `update` fails, it
restores the previous release as `update` always does. An interrupt while that
`update` runs is reported once it returns: if it finished, the upgrade stands and
`com8 upgrade` exits 0 with a note; if it failed or was cut short, the command
says so, asks you to run `com8 doctor`, and exits with the signal's status (130
for Ctrl-C). `--reinstall` alone
reinstalls only when the active release is also the latest; otherwise it
upgrades.

`com8 upgrade` adds no client flags of its own: which clients get registered is
up to the new release's `update`, exactly as when you run that `update` from the
archive. From 0.7.1, `update` keeps the clients you chose at setup; earlier
releases register Claude Code and Codex whenever their CLIs are on PATH, so when
moving to one of those, pass `--no-clients` or the client flags you chose at setup
to keep a narrower selection. Client and service flags you give `com8 upgrade`
are passed to that `update` unchanged.

Which code runs: a launcher older than the active release hands `upgrade` to that
release, so the newest upgrade code available runs; a launcher at least as new
keeps it. Launchers from 0.6.0 to 0.7.0 have no `upgrade` and pass it to the
active release, which handles it from 0.7.1 on. Older launchers do not pass it
on; with one of those, run the active release's own
`~/.local/share/communicate/bin/com8 upgrade`. A source checkout always runs its
own code.

Trust: requests go only to `https://github.com/nonlocally/com8/releases/...` and
`https://api.github.com/repos/nonlocally/com8/...`, plus the redirect GitHub
itself issues for a release download to `release-assets.githubusercontent.com` or
`objects.githubusercontent.com`. Any other redirect, or one to plain HTTP, is
refused. Nothing from the archive is extracted or run before its checksum
matches. The checksum is published in the same GitHub release as the archive, so
it proves the download arrived intact, not who built it: origin rests on TLS to
GitHub and on who can publish releases in this repository. That is the Homebrew
tap's model as well, TLS plus a published SHA-256, with one difference: the tap's
formula keeps its own copy of the checksum in the tap repository, so it would
also notice an archive replaced after the formula was written. Neither path
checks a signature.

Proxies: `com8 upgrade` honors `HTTPS_PROXY` (or `https_proxy`) naming an
`http://` proxy, through which it tunnels HTTPS with CONNECT, and `NO_PROXY`.
Credentials in the proxy URL are sent as proxy authorization and never printed.
A TLS-inspecting proxy needs its CA in `NODE_EXTRA_CA_CERTS`. Node's built-in
`fetch` ignores these variables, so COM8 reads them itself.

Homebrew, release archives and other copies: `com8 upgrade` changes only your
per-user installation. A Homebrew `com8` stays at its version until Homebrew
upgrades it, and an extracted release archive's `bin/com8` stays at the version
it was. Runtime commands through either already use the active release. While
such a copy is older, run `setup` and `update` by the active release's full path,
`~/.local/share/communicate/bin/com8`, because an older copy's `update`
re-activates that copy's own, older release. `com8 upgrade` names each such copy
it finds on PATH, and prints the Homebrew command for Homebrew's. On a shared Mac where Homebrew
belongs to another account, `com8 upgrade` upgrades your installation without it.

Upgrading from Communicate 0.1.x or 0.2.x keeps the original payload. Use the
new release's `bin/com8` for lifecycle commands; the old package has no `com8`
entry point.

Upgrading from a 0.3-0.5.1 installation: 0.6.0 renames the product command, the
managed service label (`com.communicate.com8` / `communicate-com8.service`),
the `COM8_*` environment variables, the durable state subdirectory under
`~/.local/state/communicate/`, the tmux server that holds seats, the profile
configuration and state directories under `~/.config/` and `~/.local/state/`,
the `~/.local/bin/com8-*` profile wrappers and their shell rc block, the
`com8_*` MCP tools and `com8-core` skill, the tag on planted session files,
the signed-card kind and `com8v1.` invite-code prefix, the `com8-fleet:` marker
in `~/.ssh/authorized_keys` and the `~/.ssh/id_com8` fabric key. The release
does not migrate identities, saved messages, device links, profile ownership
ledgers, recorded service environment overrides or a previously installed
service, and `doctor` does not report the previous release's directories.
The [0.6.0 release notes](https://github.com/nonlocally/com8/releases/tag/v0.6.0)
name each previous identifier. To find what the previous release left behind,
list services with `launchctl list | grep com.communicate.` on macOS or
`systemctl --user list-units 'communicate-*'` on Linux: labels other than
`com.communicate.com8` / `communicate-com8.service` (and a hub operator's
`com.communicate.bus-hub`) belong to the previous release. Its state and
configuration directories sit beside `com8/` under `~/.local/state/communicate/`
and `~/.config/`. Before running `com8 setup --service`:

- Remove the previous service with that release's own `uninstall` (or boot out
  and disable its unit by hand). The renamed service is installed beside the
  old one, not in its place, and only one daemon may own a state root.
- Run that release's `profile uninstall` so its rc block, wrappers, ownership
  ledger and snapshot schedule are removed, then reopen your shells.
- Keep the previous state subdirectory until you no longer need it. Re-export
  any custom socket, sessions or tmux overrides under their `COM8_*` names when
  you install the new service.
- Delete planted session files that the stopped daemon left in
  `~/.claude/sessions`; 0.6.0 would otherwise treat them as real sessions.
- Re-create saved model connections with `com8 model add` (or
  `com8 setup --model`). They now live in `~/.config/com8/models` with the
  ownership marker `com8-model-connection-v1`, so connections saved by the
  previous release are not listed, and a copied directory is refused.
- Run `com8-box build` again before `com8-box run`; the contained-agent image
  is now named `com8-agent`.
- Remove or rename an existing `<repo>-worktrees/<name>` directory on the
  previous release's branch before re-spawning that worktree agent; worktree
  agents now use branches named `com8/<name>`.
- After `update` repoints `current`, the previous release's launcher symlink in
  `~/.local/share/communicate/bin` dangles until `com8 uninstall` removes it.

Devices joined with `pair`, `adopt`, `connect` or `federate` must all run
0.6.0. `pair` and `adopt` do not recognise the previous release's daemon,
service unit, staged kernel or fabric key on the far device and would install
a second set beside them, so upgrade every device first (removing its old unit,
staged kernel and key file) and re-run `adopt` or `pair` from both ends.
Invite codes and signed cards issued by the previous release are rejected;
re-issue them after the upgrade. `authorized_keys` lines appended by the
previous release are not recognised by `federate accept` or `federate revoke`;
remove them by hand before accepting the same peer again.

## Private configuration

Nothing personal ships in the package. Where your settings go:

| Purpose | Location |
|---|---|
| Installed releases, `current`, `bin/` | `~/.local/share/communicate/` (`COMMUNICATE_DATA`) |
| Identities, saved messages, daemon and bus state, device links | `~/.local/state/communicate/` (`COMM_STATE`) |
| Bus broker selection, enrollment, device credential | `~/.local/state/communicate/bus/` |
| Optional profile files, `local.sh`, tmux/Ghostty overrides, mesh hosts | `~/.config/com8/profiles/` |
| Python for the daemon | `COM8_PYTHON=/path/to/python3` |

Keep invitations, device credentials, and hosts out of source control and
public logs. A bus invitation grants membership on one bus; it never grants
shell access or seat control on any device.

## Optional profiles

```sh
com8 profile preview --terminal --mesh    # read-only: every file, action, and conflict
com8 profile install --terminal --mesh
com8 profile status
com8 profile uninstall
```

Modules: `--terminal`, `--mesh`, `--snapshots`, `--box`, `--accounts`. Guided setup
offers only terminal/mesh and optional Ghostty; the other modules are explicit
later choices. Terminal configuration retains the `cx`/`cxx` and `cdx`/`cdxx`
agent shortcuts as commands callable from zsh or Bash. It uses Bash internally,
leaves the interactive shell choice unchanged, and adds only a managed PATH
include to `.zshrc` alongside its existing Bash startup includes.
Profile installation starts no service, runs no package manager, and reloads
no tmux server. It records every file it writes with a backup and
removes only what is still exactly what it wrote. See [PROFILES.md](PROFILES.md),
[SNAPSHOTS.md](SNAPSHOTS.md), and [CONTAINED-EXECUTION.md](CONTAINED-EXECUTION.md).

## Troubleshooting

- **`com8: command not found`** — add `~/.local/share/communicate/bin` to PATH, or
  call the installed `~/.local/share/communicate/bin/com8` directly.
- **The session does not see COM8** — restart Claude Code or start a new Codex
  thread; `com8 doctor` shows the registration and cached version. A cached
  plugin proves installation, not that a running client loaded it.
- **`daemon release parity: different`** in `doctor` — the running daemon was
  started from another source (an unmanaged `com8 start`, or an older service).
  `com8 setup --service` restarts it on the installed release.
- **`MCP dependencies are missing`** — the installed payload was damaged.
  `uninstall --purge` from the retained archive, then `setup` again; state is
  preserved.
- **Setup refuses a file or registration** — it is no longer what COM8 wrote.
  The message names it; move it aside or reconcile the change, then retry.

## Homebrew

```sh
brew install nonlocally/tap/com8
com8 setup
com8 doctor
```

`brew install nonlocally/tap/com8` installs the same archive under Homebrew's prefix and
puts `com8` and `communicate` on PATH; you still run `com8 setup` to register
clients and, optionally, the service. Formula installation never configures your
machine by itself.

Homebrew upgrades make a new release available; activate it explicitly:

```sh
HOMEBREW_NO_INSTALL_CLEANUP=1 brew upgrade nonlocally/tap/com8
"$(brew --prefix nonlocally/tap/com8)/bin/com8" update
com8 doctor
```

`brew upgrade` also upgrades the formula's outdated dependencies (Node, Python
and their libraries) and can run a full `brew cleanup` afterwards;
`HOMEBREW_NO_INSTALL_CLEANUP=1` skips that cleanup. To move only your per-user
installation and leave Homebrew alone, run `com8 upgrade` instead (see
[Upgrade with `com8 upgrade`](#upgrade-with-com8-upgrade)); the formula then stays
at its version until you upgrade it.

Calling the formula's full path ensures that `update` uses the new installer
even if an older COM8 launcher comes first on PATH.

The tap records the formula rename: its `formula_renames.json` maps the formula
name used by the 0.3-0.5.1 releases to `com8`. Homebrew documents that it uses
such a mapping during `brew update` and `brew migrate` to carry an installed
formula over to its new name; that path was not exercised for 0.6.0. However the
`com8` formula arrives, run its `update` from the full path as above and confirm
with `com8 doctor`. If `brew list` still shows the previous formula,
`brew uninstall` it so only one launcher remains on PATH. Runtime commands
continue using the release selected by setup or rollback until you activate
another one.

If you selected profiles, run `com8 profile uninstall` first. Then remove COM8's
owned client registrations and service before removing the formula:

```sh
"$(brew --prefix nonlocally/tap/com8)/bin/com8" uninstall
brew uninstall nonlocally/tap/com8
```

Use `uninstall --purge` in the first command if you also want to remove retained
release copies. Identities, saved messages and credentials remain preserved.
Homebrew alone does not remove COM8's per-user integrations or state.

## Qualification

How a release is built, tested, and qualified before publication is described in
[RELEASING.md](RELEASING.md), with the installed-artifact, client-restoration,
and provider harnesses linked from [index.md](index.md).
