# Qualifying an extracted COM8 release

Copy `scripts/qualify-installed.py` and the release archive to the target machine.
Extract the archive; no repository checkout, Python packages, model credentials,
or fixture tree are required. The machine needs Node, Python 3.9+, and Bash 4+.

```sh
python3 qualify-installed.py /path/to/com8-VERSION > qualification.json
```

The exit status is zero when the exercised checks pass. JSON separates passing
and failing checks from unqualified behavior, and records actual artifact,
installed CLI, daemon source, MCP launcher, profile payload, and executable paths.
All installation and runtime state lives under a private temporary directory.
The supplied artifact is read-only; tests use a disposable copy. Temporary files
are removed on exit unless `--keep-temp` is given for investigation.

Checks use the artifact's actual public CLI, plugin MCP launcher, durable kernel,
and profile installer. They verify manifests, fresh installation, repeat update,
mailbox operations through MCP, source resolution, artifact relocation, core
uninstall/reinstall preserving mail, and profile preview/install/repeat/uninstall/
reinstall preserving user edits and private overlays. Provider, network, Git,
package-manager, service-manager and tmux commands are blocked; attempts fail the
run. No user services or current terminal sessions are changed.

Use the runner from the candidate revision. The candidate must support the
combined [worker, seat and reply changes](RELEASE-CANDIDATE.md). The runner
checks the installed payload even when a previous release reports the same
version. Only the candidate has to pass the new capability checks.

- A private writer delivers synthetic Bus envelopes and a fresh installed CLI
  reads them back. The test includes duplicate delivery, an unrelated target,
  another sender with the same name, another parent or conversation, and
  absent, null and malformed versions. Reading must leave the cursor untouched.
- The installed MCP server must expose `codex_run`, `codex_result`, `agy_run`, `agy_result`,
  `com8_ask_strict` and the boolean `strict` option on `com8_ask`.
  The `codex_run` schema must advertise optional `model` and `effort` inputs
  and disallow unknown arguments.
  The runner calls the dedicated tool without a flag and pins the target to
  the fixture device. A real local strict ask must ignore
  ordinary mail, a bare ID and a wrong sender before accepting the full reply
  from the requested identity. The installed CLI must also refuse to recheck
  an identity with no recorded Claude launch without starting a new client.

Fresh login and non-login Bash startup must resolve helpers from the installed
profile; fresh zsh is checked to remain unchanged. Profile configuration and
ownership/backups must be private to the owner.
All optional modules are selected during the profile lifecycle check. Their
installed help, scoped snapshot preview, and private literal file reply work
without contacting providers or a service manager, including after core
uninstall. The immutable profile payload must remain unchanged. This proves
package independence, not actual account handoff, container execution, or
scheduled snapshots.

To qualify an upgrade and rollback, supply a second **real** release:

```sh
python3 qualify-installed.py /path/to/candidate \
  --previous-runtime /path/to/previous > qualification.json
```

The two release manifests must differ. The runner first exercises the candidate's
fresh lifecycle, then installs the previous release into the same disposable
installation, upgrades to the candidate, verifies retained mail and loaded daemon
source, and rolls back the release pointer. Without the previous artifact, this
check is explicitly unqualified; an idempotent repeat install is not reported as
a version upgrade.

This runner does not qualify real agent plugin activation, model wake/resume,
service activation or reboot persistence, Ghostty rendering, interactive tmux,
remote network access, registry publication, or Homebrew's installation path.
Those require their own environment-specific checks. The repository's focused
profile tests cover isolated tmux behavior separately.

## Check all worker routes in one archive

Run this from the same checkout as the build. Supply an extracted release
and keep its contents unchanged. The test needs Python, Node, Bash and tmux.

```sh
python3 -B scripts/test-packed-workers.py /path/to/com8-VERSION
```

The runner checks the manifest before and after testing. It points the MCP
server, CLI and plugin launcher at the same package, with temporary homes,
local brokers, private tmux fixtures and stand-in providers. It exercises
the seat handoff, a waiting Antigravity mailbox, interrupted task input,
the MCP tool list, both native continuation paths, reply tokens and the
durable interface. Run the installation and rollback checks separately.

## Check an active Antigravity mailbox reader

From a checkout, point the separate reader test at an extracted release.

```sh
python3 -B scripts/test-antigravity-wait.py --runtime /path/to/com8-VERSION
```

The test verifies the artifact and launches the MCP server through the
Antigravity plugin configuration. It uses two MCP clients, one private
loopback broker and temporary state. A first message remains unread across
two inbox checks until the receiver explicitly acknowledges it. The test
then verifies an outstanding `bus_wait` on the empty mailbox before
generating a second value. The same reader receives it and replies with
both values. The controller checks the exact registrations, parent,
conversation, version, device and reply bytes.

Both registrations share one local device. A deterministic client handles
the wait result. The test covers the plugin launcher and the mailbox path.
Proving a model turn also requires observing a running Antigravity client
process the result without further input.
