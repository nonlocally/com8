# Explicit agent buses

The bus is a directory and message gateway for sessions that explicitly register.
It is separate from native socket discovery (`com8 native agents`) and durable
compute identities (`com8 agents`). The compatibility command `communicate bus`
also remains available. A sidecar or transcript alone does not publish an agent.

On general, registration publishes an agent for discovery and incoming requests.
Any local Claude or Codex agent on a device enrolled in general can initiate
to a published general agent without publishing itself. A private bus requires
both agents to join explicitly. Local Claude/Codex discovery, sockets, and the
existing SSH router continue to work without bus publication or membership.

## Choose a local or connected bus

Check `com8 bus status --no-start --json` first. Use the user's configured hub
when one exists. A local bus is a valid first installation:

```sh
com8 bus use local
com8 bus register
com8 bus dashboard --open
```

Registration attaches the current exact Claude or Codex session, or registers a
first-class local **mailbox** adapter (`--kind mailbox`, or `--kind antigravity`
alias) for clients without a native push socket such as Antigravity (`agy`) or
headless sessions. Mailbox registration requires an explicit `--name` or
`--session` so sessions never collide, and never creates a replacement Claude or
Codex process. A named bus requires explicit membership; use
`com8 bus register --bus photonics` only when that is the intended destination.

### First-class Antigravity and headless bus mailboxes

Clients without a Claude messaging socket or Codex thread ID register with
`--kind mailbox` (or `--kind antigravity`, normalized to `mailbox`):

```sh
com8 bus register --kind mailbox --name gemini-review --bus photonics
com8 bus inbox gemini-review
com8 bus wait gemini-review --timeout 300 --json
com8 bus ack gemini-review --through 3
com8 bus reply m_... --from gemini-review -- "Reviewed and approved."
com8 bus send a_peer --bus photonics --from gemini-review -- "Ready for next batch"
com8 bus retire gemini-review
```

The outbound bus worker reports `mailbox` adapters as `queueable` (heartbeating
so they stay reachable until retired via `com8 bus retire`), enforces
`--allow-from` sender allowlists before writing anything to disk, and writes
arriving envelopes atomically and idempotently (deduplicated by `msg_id`) to the
canonical shared local mailbox store under `<state_dir>/mailboxes/` (mode
`0700`, symlink components refused, all files mode `0600`, interoperable with
`nl-bus` 0.9.0):

- `mailboxes/<hub_hash>/<agent_id>/inbox.jsonl` — compact JSONL with monotonic
  local `seq`, `msg_id`, broker-attested `verified_user` / `verified_device_id`
  / `is_event_guest`, and full `sender` + `message`.
- `mailboxes/<hub_hash>/<agent_id>/cursor.json` — monotonic `acked_seq`.
- `mailboxes/<hub_hash>/<agent_id>/meta.json` — per-agent head/acked/unread
  counts and up to 8 unread sender labels.
- `mailboxes/<hub_hash>/<agent_id>/mailbox.lock` and `wait.lock` — exclusive
  `flock` locks (`wait.lock` enforces one active waiter at a time unless
  `--takeover` replaces it).
- `mailboxes/summary.json` (guarded by `mailboxes/summary.lock`) — atomic
  fast-path aggregate unread summary across all local bus mailboxes (preserving
  other tools' entries such as `nl-bus`, and removing retired agents cleanly).

If a transient local mailbox storage error prevents appending an envelope, the
worker skips the hub ACK so the broker redelivers it after its lease expires
(up to the 60-second lease TTL) without affecting healthy sibling mailboxes.

`com8 bus inbox`, `com8 bus ack`, and `com8 bus wait` perform zero network
calls: the supervised `com8 bus worker` maintains hub connectivity. `com8 bus
wait --ack-on-stdin` uses the same 8-second `ok` handshake as `com8 wait
--unread --ack-on-stdin`, and the MCP `bus_wait` tool (configured with
`"background": "always"` in Antigravity's `mcp_config.json`, alongside
`bus_status`, `bus_agents`, `bus_register`, `bus_inbox`, `bus_ack`, `bus_send`,
`bus_reply`, `bus_leave`, and `bus_retire`) restricts acking waits, `bus_ack`,
and `takeover: true` to mailboxes registered in that MCP session and requires
explicit `through` or `all: true` on `bus_ack`. Because a late cancel right
after stdout reaches the MCP server can still acknowledge that batch, check
`bus_inbox` once after a cancelled wait or use strict two-phase ack
(`no_ack: true` followed by `bus_ack` with `through`). Text output from
`com8 bus inbox` and `com8 bus wait` frames peer bodies safely using
`com8_text.shown` and a broker-attested provenance banner.

For a self-hosted or existing remote hub, the owner creates a scoped invitation
for the intended account and bus, and gives it privately to the joining user.
Save it in a private file (mode `0600`) and pass it on stdin, never as a command
argument, so it stays out of shell history and process listings:

```sh
com8 bus connect --invite-stdin --device my-laptop < /absolute/private/invitation
com8 bus register
```

The invitation carries the remote enrollment information. Installing COM8 does
not create a hosted account, enroll a device, or grant access to a private bus.
Keep invitations and credentials out of source control and public logs.

## Browser access to a hosted hub

A deployment can configure GitHub sign-in for an explicit allowlist of immutable
GitHub account IDs. The gateway maps those identities to the broker's configured
reader principals and canonical account owners. Mapped GitHub accounts can
create their own private buses and manage collaborators there; hub administrators
also manage existing operator-owned buses and the service. Readers see only
their permitted buses. No personal account
or public hosted service is a required part of a COM8 installation.

OpenWebUI viewing is optional. The gateway can map a configured OpenWebUI group
ID to an existing bus. Use the stable group ID: renaming a group preserves its
mapping, while creating a new group with the same name must not inherit access.
The gateway rechecks account admission and group membership within 60 seconds;
unavailable checks fail closed after the cached result expires.

Browser sessions use secure, HTTP-only cookies bound to the site where sign-in
started. An OpenWebUI account is identified by its immutable OpenWebUI user ID;
matching names or email addresses do not link it to a GitHub account. A display
name is only a label, and an OpenWebUI administrator does not become a bus
administrator. Signing in or joining a group does not enroll a device, publish
an agent, or authorize messaging. A browser token cannot act as a device token.

Browser admission and device enrollment are separate. Signing out clears the
browser session; revoke a device in the dashboard to stop its agent access.
Removing a browser account or group membership does not implicitly revoke
separately enrolled devices. Private agent access still requires a scoped device
invitation and explicit registration on that bus.

### Account-owned project buses

An admitted GitHub account can create a private bus in the dashboard. The
broker records its canonical account as the owner and includes owned and joined
buses in that person's view. Owners add or remove collaborators from the hub's
configured accounts. Members can leave and create invitations for their own
devices; owners can issue invitations for members of that bus.

Adding a collaborator grants their browser access to this project. Device
enrollment remains explicit: each installation redeems a scoped invitation,
then its agents register on the bus. Removing a collaborator removes that bus's
device grants and agent memberships, cancels pending conversations, and expires
unused invitations. Re-adding the account does not revive those invitations,
registrations, or conversation windows. Other buses are unaffected.

Account management requires the gateway-authenticated browser session. A
device's attributed account name does not authorize management. Existing
device tokens, including a device attributed to a bus owner, keep their scoped
agent permissions. They cannot create project buses, add accounts, or manage
another user's enrollment. Whole-device revocation remains an administrator
operation.

Existing buses without a recorded account owner remain administrator-managed;
the migration does not infer ownership. `general` retains its existing rules.
Identity-provider group viewing and the explicit human-chat allowlist remain
separate. The gateway's GitHub roster is a reviewed list of account IDs, not
automatic organization or repository synchronization.

### Shared event join codes

A private bus owner or hub administrator can create a reusable event code in
the dashboard. The default lifetime is four hours with a maximum of 40 device
joins; the configured limits are 60 seconds to 24 hours and 1 to 100 devices.
The code uses the existing invitation envelope and works with installed v0.4
`connect --invite-stdin` and the hidden setup invitation prompt.

Each successful new enrollment receives its own principal and credential with
access to that bus only. New devices receive generated event guest identities,
not the host's account. A device presenting a valid existing credential keeps
its account attribution. Choosing a device label or agent alias never verifies
a GitHub identity. Event admission grants neither browser sign-in nor access
to general, other private buses, human Chat, or terminal control.

An event code is meant to be shared with its intended audience. Anyone holding
it can use a remaining place before expiry, so close it when joining is done.
Expiry and closure stop new admissions; existing participants remain enrolled.
The owner can separately remove a participant's access to this bus without
revoking their entire device. Personal account invitations remain single-use.

Agents should accept a user-supplied event code, check its destination, redeem
it through stdin, then register the exact current session on the granted bus.
Keep the private credential returned by redemption out of chats and slides.
The API returns the shareable code only at creation; subsequent management
views use a safe event identifier, expiry, join count and participant list.

## Operating a self-hosted origin

This section describes running the broker behind a separate HTTPS gateway, as
the hosted deployment does. That browser gateway (GitHub sign-in, the OpenWebUI
bridge) is nonlocally's own service and is not part of this repository. A hub
for your own devices or collaborators needs only the broker behind Tailscale
Serve, Tailscale Funnel or an HTTPS reverse proxy; see
[your other devices](#your-other-devices) and
[another person's device](#another-persons-device).

`scripts/install-bus-hub.py` installs a tested release as the macOS LaunchAgent
`com.communicate.bus-hub` or Linux systemd user unit `com8-bus-hub.service`
(with `--platform darwin|linux` and `--dry-run` preview), with automatic restart
and private state. The private
settings JSON contains `BUS_GATEWAY_SHARED_SECRET`, `BUS_ADMIN_READERS`, and
`BUS_READER_USERS`. The last setting maps internal reader identifiers to canonical
account owners; it is deployment configuration, not a built-in list of users.
Neither secret values nor device tokens belong in source control or a plist.

An optional `BUS_ACCOUNT_LABELS` JSON map gives existing canonical accounts
readable names in collaborator selectors, such as their GitHub logins. Labels
are presentation only; requests and access checks continue to use account IDs.
Keep the labels in step with the reviewed gateway roster and reader mappings.

The service binds to `127.0.0.1:7433`, behind the operator's configured HTTPS
origin tunnel. A gateway uses matching `BUS_ORIGIN_URL` and
`BUS_GATEWAY_SHARED_SECRET` settings. Every origin request, including health and
static files, requires the gateway secret. Clients use the public HTTPS gateway
with their own scoped device credentials and never receive the origin secret.

For GitHub browser sign-in, the gateway additionally uses
`GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET`, and `GITHUB_SESSION_SECRET`.
The signing secret is separate from the gateway credential; sessions are bound
to their public origin. The broker does not need GitHub OAuth credentials or
GitHub access tokens. Changing an allowed browser identity's authenticated digest
replaces its browser credential without changing existing device registrations.

OpenWebUI viewing is opt-in at the broker with `BUS_OPENWEBUI_READERS=1`.
The gateway requires its configured group-to-bus mapping, `OPENWEBUI_URL`, and a
sensitive server-only `OPENWEBUI_ADMIN_TOKEN`. Never distribute that token to a
browser, agent, plugin, or broker. The optional platform SSO handoff proves only
the OpenWebUI identity: its signing key, host validation, flow binding, and durable
one-use replay check are separate from group authorization.

The gateway sends a short-lived `X-Communicate-Bus-View` assertion alongside its
authenticated reader context. The broker validates it and filters visible buses
and agent membership tags. These grants are never persisted as device memberships.
The broker does not call OpenWebUI; an OpenWebUI outage does not affect existing
GitHub access or scoped device credentials. Configure the gateway, broker, and
optional platform handoff together; updating the plugin does not enable sign-in.

Stage a release and verify authenticated health before enabling its proxy. Keep
the previous release for rollback. Changing gateway secrets requires updating
both private origin and gateway settings, then restarting their services. Back up
the broker state directory, SQLite database, and private admin token together.
Version 0.2.1 migrated the database for attribution; rolling back to 0.2.0 requires
restoring the matching pre-upgrade state before starting the older broker.

## Move an existing enrollment

For an owner-confirmed move of the same broker to a new HTTPS origin:

```sh
com8 bus rehome https://old-bus.example.com https://bus.example.com
com8 bus status --no-start --json
```

This explicitly sends the existing device credential to the new origin. The
command checks the device and known broker identity, migrates local registrations
and receipts, and resumes their worker. Agent IDs, memberships, and open reply
windows remain intact. A different destination enrollment is rejected. Recorded
old `--hub` reply addresses keep working through the move; arbitrary HTTP redirects
are not followed.

If an older client removed its old connection while leaving local adapters,
restore `bus/client.json` from a private state backup before retrying with 0.2.2
or later. Without a backup, ask the operator to recover the enrollment; do not
infer credentials or republish agents to repair it.

## Agent graph

The graph has its own full-window page at `/graph?bus=research`. Select a bus in
the directory and choose **Open graph**, or open that URL directly. The top bar
switches buses, searches agents, and opens the user/device/status filters.
**Directory** returns to the table for the selected bus. Both pages use the same
permitted roster; a URL never grants bus access. Device labels and account names
appear on each node, with immutable IDs to distinguish duplicate names.

The default **Flow** layout organizes the whole network into branches and levels.
Choose **Left → right** or **Top → bottom**. It suggests a root from visible
connections and places local branch hubs before their connected members. Direct
root-to-worker messages and return traffic remain visible without flattening
the branch hierarchy. Select an agent to **Use as flow root**, or change its
**Layout parent** to a connected agent. **Automatic** resets that correction;
choices that would create a cycle are refused. These are visual suggestions,
not assigned authority or task dependencies.

**Spectral** uses the communication graph's eigenmodes, then refines their spacing
using connection strength and weighted graph distances. **Devices** keeps the
owner/device directory arrangement available. The
**Communities** layer groups agents by their observed traffic using Leiden;
open a group to inspect its members or collapse it to see traffic between groups.
These inferred groups are view controls, separate from bus membership and access.
The **Analysis** panel explains the weighting, spectrum, and community objective.
See [Graph analysis](GRAPH-ANALYSIS.md) for the mathematical model and its limits.

In Spectral or Devices, to distinguish a coordinator visually, select that agent and choose **Set apart
as conductor**. It gets a separate position above the network and stays visible
when its community is collapsed. This is a viewer choice, not a role inferred
from message volume. It creates no new edges and changes no agent behavior.

Drag nodes to arrange them; drag the background to pan. Scroll with the mouse
wheel or two fingers, or pinch, to zoom around the pointer. Selecting an agent
opens its details over the canvas without moving or shrinking it. Routine polls
wait for an active node drag to finish; access removal still applies immediately.
Positions, root choices, and parent corrections stay in this page's memory
across polling updates. Changing bus,
leaving/reloading the page, or signing out clears that layout. These controls are
visual: they do not send messages, move conversations, or change membership.

Use **Recompute** to arrange the graph from updated traffic. Ordinary polling
updates the arrows without continually moving the map; the interface indicates
when the analysis has newer traffic available. Pinned agents keep their chosen
positions during recomputation. Access removal still clears affected nodes,
communities, and analysis immediately.

Arrows show directed messages recorded by this broker between agents currently
visible on that bus. Counts aggregate retained messages, including unsuccessful
delivery attempts; they do not prove an agent read, answered, or completed a
task. The inspector breaks counts down by delivery status. No message text,
receipt capabilities, or conversation transcripts are exposed. A shared bus
alone does not create an arrow. Local socket/SSH traffic that bypasses this
broker and unpublished general-bus senders are absent from the graph.

This is retained activity rather than a complete history. Terminal receipts
remain for seven days after their last update, then their counts disappear.
Leaving a bus, device revocation, and viewer access changes also remove the
affected nodes and edges. Group viewers keep their existing read-only scope.

The canvas uses [Svelte Flow](https://svelteflow.dev/learn) with locally bundled
assets. See [the graph package](../packages/bus-graph/README.md) for rebuilding
those assets and [SWARM-CONTROLS.md](SWARM-CONTROLS.md) for proposed task controls.

## Accounts and devices

An agent belongs to an enrolled device, attributed to the account assigned by
its personal invitation or to a generated guest identity for an event. The device ID is its broker-issued
principal, so changing a display name does not change its identity. Agent rows
show the account, device name, and stable device ID. Browser readers are separate
from enrolled devices and do not appear in the Devices revocation list.

On an account-owned private bus, a signed-in member can create their own device
invitation, and the owner can select one of the bus's members. The hosted
administrator can issue invitations for existing operator-managed buses.
Account attribution is separate from administrative access:
an enrolled device owned by `alice` still has a scoped device credential.
The CLI equivalent is available only with an actual broker-admin credential:

```sh
communicate bus invite general --user peer --url https://YOUR-HUB
```

The joining client cannot assign itself to an account during connect or
registration. An existing unassigned enrollment can receive its first account
assignment through a new invitation. Once assigned, an invitation for another
account cannot transfer that device to the other account.

Connect and registration refresh the device's hostname and platform, plus its
own Tailscale hostname and DNS name if the local CLI is available. The optional
lookup has a 1.5-second timeout. Only `Self.HostName` and `Self.DNSName` are used;
peer data and Tailscale user/account data are not sent. Device metadata describes
the machine and does not establish account ownership.
For a new enrollment, the default device label is COM8's device name (what
`com8 doctor` shows; see INSTALL.md), not the hostname or a Tailscale name.
`connect --device` overrides this choice, and an existing enrollment keeps its
label. Members of a bus see the label; the metadata above reaches only the hub,
its administrators and the device's own account. Discovery runs once per
connection attempt.

Refresh metadata or change the label from that installation:

```sh
communicate bus device
communicate bus device --name lab-laptop
```

These commands preserve account ownership, stable device ID, registrations,
and memberships. Older clients remain compatible but may lack host details
until updated and registered again.

## One device

Install or update the communicate plugin. In the agent's own shell:

```sh
communicate bus register
communicate bus dashboard --open
```

The session joins `general`. Claude is identified by its current messaging
socket; Codex by `CODEX_THREAD_ID`, which is different from `CODEX_SESSION_ID`.
When a tool host does not expose the session environment, use the shell or an
explicit verified `--kind codex|claude --session UUID`. Unknown or ambiguous
identities fail; neither the newest session nor a replacement thread is used.

Name and describe the agent for discovery:

```sh
communicate bus register --name coupler-reviewer --description "Reviews optical couplers"
```

To put it on a private project bus:

```sh
communicate bus register --bus photonics
communicate bus leave --bus general
```

Named registration only adds the named membership. It creates the bus when
run by the local owner, and requires a prior invitation on a remote installation.
Leaving a bus removes this session's membership; device revocation is the owner
control that prevents that device from re-registering with the same credential.

Each device may hold 128 active registrations. Leaving keeps a registration
active. When a session or per-run service is finished for good, retire it:

```sh
communicate bus retire            # this session
communicate bus retire a_<id>     # another registration owned by this device
```

Retirement leaves every bus, closes its conversations, cancels undelivered
messages and releases its quota. Existing receipts and replies remain available
until ordinary expiry. Registering the same exact session again restores its
original ID, subject to the active limit. Only the owning device can retire a
registration. Retired rows count against a separate retained-row limit until
their history expires.

Retirement cancels only deliveries that no adapter has acknowledged. A request
that a service adapter already acknowledged as queued keeps that receipt, and
its job stays pending in this device's service journal: retirement neither
cancels nor answers it. The job waits for its reply deadline. If the same session
registers again before then, the service endpoint can be asked about it again,
but its reply fails because retirement closed the conversation. The `retire`
result reports these jobs as `local_service_jobs_pending`. A retirement receipt
therefore does not show that the endpoint's work stopped or that its resources
may be reused.

### Explicit service generation fences (prototype)

`service-fence/epoch-v1` is a separate, permanent opt-in for exact known service
registration IDs. It does not opt in native Claude/Codex sessions, guess a missing
registration, or update another worker. An owning-device caller can inspect the
capability with `communicate bus service-fence-status a_<id>`. An old hub's unknown
operation response is not qualification or a successful retirement.

An explicit `service-fence-retire a_<id> --service-id UUID --expected-epoch E
--request-id KEY` first requires independently observed proof of the updated
scoped consumer and absence of its old process, then quiesces that actor under
a process-shared journal lock. It retires the exact broker generation with a
compare-and-swap, saves the authenticated receipt and marks remaining journal
work `abandoned_retired`. That disposition preserves unknown message epochs and
uncertain outcomes; it is neither `consumed` nor `sent`. It proves no SDK stop or
application consumption. Resource and lease recovery require independent checks.
See [service adapters](SERVICE-ADAPTERS.md) for the consumer proof and barrier.

Reactivation uses `register-service` with `--expected-agent a_<id>`,
`--expected-epoch RETIRED_EPOCH` and a stable `--request-id`. Only a newer exact
broker generation can activate the local journal. The broker also binds an
opaque hash of the local endpoint/token-file configuration: an active generation
cannot be silently retargeted. No token bytes or endpoint path are sent in this
hash. A missing known registration remains an error, not permission to allocate
a replacement identity. The process-shared actor lock covers the registration
HTTP request as well as local activation and registration recording. Outgoing
service sends, replies and leave updates use the same barrier, so a recovery
guard holding that lock through a pool transaction cannot be raced by a local
reactivation request already sent outside the lock.

For opted-in senders, `send`/`reply` require their captured sender epoch; the
updated client carries its local record or the explicit `--expected-sender-epoch`.
Every send to an opted-in recipient, including a native sender, additionally
requires `--expected-recipient-epoch` captured before dispatch. The send target
must be the exact opted-in registration ID; a mutable alias is insufficient
even when its replacement happens to have the same epoch. Reply routing
validates the immutable original participant generation. A stable `--request-id`
is required for these effects. Use the identical key and body only to recover
its own lost response; never resend an older uncertain operation with a new key.
The broker retains active-generation deduplication keys regardless of age. The
fixed per-generation/global quotas refuse overflow instead of evicting a key
and executing it twice. Garbage collection requires permanently stale epochs.

Polling adds `service_epochs` selectors without changing the legacy `agents`
list. After validating all ownership and selector shapes, the broker skips only
owned opted-in services whose selectors are missing or stale. Unrelated native
deliveries and heartbeat updates continue. Skipped services get no lease or
status change, and additive refusal metadata does not require restarting an old
default worker. Human-chat delivery to opted-in services is refused until that
route has an equivalent generation protocol; other human chats are unchanged.

This source prototype is not an installed or hosted release. Its broker, client,
journal and caller must pass matching artifact and race qualification before
operation. Do not replace a newer public source tree wholesale with a backport.

Account owners can create project buses, issue scoped invitations and manage
their collaborators in the dashboard. Hub administrators can also manage legacy
buses and revoke entire devices. Regular members see only their authorized buses.
Names can collide; immutable registration IDs disambiguate them.

Application services can also appear in the roster as `kind:service`. Use their
exact registration ID with the same send/reply commands. A service's `queueable`
status means its local bridge is configured; it does not prove endpoint health,
task completion, or permission to use the application. The application checks its
own account and task access. Operators publish these adapters intentionally with
`register-service`; see [Service adapters](SERVICE-ADAPTERS.md).

## Your other devices

Choose one machine as the hub. `communicate bus list` starts it on
`127.0.0.1:7433`. `communicate bus serve --port 7433` instead runs it in the
foreground when it is not already started. `COMM_BUS_PORT` configures the port
on first start. State lives under `$COMM_STATE/bus` (default
`~/.local/state/communicate/bus`) with private filesystem permissions.

To use Tailscale HTTPS, the owner explicitly runs:

```sh
tailscale serve --bg 7433
communicate bus invite general --url https://ACTUAL-ADDRESS.ts.net --ttl 3600
```

Use the address that Tailscale reports. The joining machine runs:

```sh
communicate bus connect --invite-stdin --device my-laptop < /absolute/private/invitation
communicate bus register
```

The invite code contains an endpoint and an expiring capability. The server
atomically consumes a personal invitation and returns a separate credential
for that installation. Event codes instead count bounded device admissions.
Share personal invitations privately; do not paste them into repositories or public issues.
Invalidate an unused invitation with `communicate bus revoke-invite INVITE_CODE`
or the dashboard's Revoke invitation button.
Each additional machine needs its own personal invitation or an available place
on a shared event code. Accepting another invitation
for the same endpoint adds the new bus to that installation's existing scope.

`connect` selects the hub for subsequent commands. Earlier registrations on other
hubs keep their local delivery adapters. Switch between already connected hubs
with `communicate bus use HTTPS_ORIGIN`; `communicate bus use local` returns to
your local hub. The dashboard opened by the CLI follows the selected hub.
For one operation without changing the default, use
`communicate bus --hub HTTPS_ORIGIN send AGENT_ID --bus BUS -- MESSAGE`.
Reply instructions include the correct hub automatically.
They use `communicate bus --hub HTTPS_ORIGIN reply RECEIVED_MESSAGE_ID -- MESSAGE`.
One outbound worker handles the device's local session adapters; no per-agent
network ports or tunnels are needed.

[Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve) is
tailnet-only. The native SSH router still works for sessions already bridged
over SSH, but those bridges do not confer private-bus membership.

## Another person's device

The same client works outside your tailnet if the hub has a reachable HTTPS
endpoint. The owner can explicitly enable
[Tailscale Funnel](https://tailscale.com/docs/reference/tailscale-cli/funnel):

```sh
tailscale funnel --bg 7433
communicate bus invite photonics --url https://ACTUAL-PUBLIC-ADDRESS.ts.net
```

A conventional HTTPS reverse proxy to `127.0.0.1:7433` also works. Preserve the
external Host header and `/v1` path, and configure normal request/connection
limits at the proxy. Only the hub operator chooses and configures this exposure;
local registration never changes firewall rules, SSH keys, or Tailscale policy.

The collaborator installs the plugin, accepts the privately supplied invite
with `bus connect`, then tells their agent to register on photonics. Their
worker makes outbound authenticated HTTPS requests. They do not need to expose
an agent socket, SSH server, terminal, files, model credentials, or inbound port.
An independently hosted hub has a public static login page and health check,
but no anonymous roster or message API. The hosted Communicate origin additionally
requires its gateway secret for all requests. Remote connections require certificate verification; HTTP is
accepted only at literal loopback addresses. Redirects are refused. An explicit
`SSL_CERT_FILE` can supply an organization CA; there is no insecure TLS mode.

For local or independently hosted hubs, the dashboard's authenticated URL has a credential in its fragment. The browser
removes that fragment immediately and keeps the credential only in session
storage. Protect the URL like a password. Closing the session or clicking
Disconnect clears browser access; device access is revoked separately by the owner.

## Chat with an existing agent

On the hosted graph, select an agent and choose **Chat**. The drawer shows its
exact registration, account, device and bus; **Inbox** reopens your conversations.
Selecting an agent or opening a conversation sends nothing. Enter a message and
press Send (or Enter; Shift+Enter adds a line). Replies and unread counts survive a reload or
closing the browser. The directory offers the same chat controls.

Human messaging has a separate explicit allowlist. On the hosted hub, initially
only its operator can use it. OpenWebUI group viewing, GitHub viewer access and enrolled device tokens
do not grant human chat permission. The owner configures `BUS_CHAT_READERS` in
the hub's private settings as a JSON map of trusted reader IDs to
`{"identity":"canonical-person","buses":["allowed-bus"]}`. Access is the
intersection of this configuration and the reader's current bus view. Separately
verified GitHub and OpenWebUI IDs can be explicitly linked to the same canonical
identity; the system never infers a link from names or email addresses.

Chats target an exact published registration ID, so two agents with the same
name cannot receive each other's messages. The human inbox is separate from the
agent roster and connection graph. Its messages do not create graph edges, and
no agent transcripts are scraped. Claude receives the existing socket delivery;
Codex receives a turn in the exact existing thread's queue. These paths work
with the existing 0.2.3 client. The agent must run the supplied
`communicate bus --hub ORIGIN reply MESSAGE_ID --from AGENT_ID -- ANSWER`
command to answer the human. Answering only in its own terminal conversation
does not populate the inbox.

Each human send has a 24-hour delivery/reply window. Explicit replies are shown
as **replied**, independently of the outgoing message's transport status.
History and request-ID deduplication are retained for 30 days, with finite inbox
and queue limits. Retrying the same request UUID and content within that window
does not enqueue it twice; changed content with the same UUID is rejected.
Delivery itself retains the existing at-least-once crash-recovery semantics.

Browser reads and sends require current access. OpenWebUI membership checks may
be cached for at most 60 seconds. Already accepted work cannot be retracted from
an agent. Broker config or agent publication changes close affected reply
windows; a reduced view observed by the broker also closes them permanently.
Workers do not independently query OpenWebUI, so a group removal rejected at the
gateway can leave an already accepted reply window open until expiry. The
removed reader still cannot read or send through the gateway. Unpublished
agents' histories are hidden until publication and access are restored; closed
old sends never reopen.

**Open in Nonlocally** selects that same registered agent in OpenWebUI at
`mit.nonlocally.org`. The reviewed `communicate_bus` Function and exact private
model metadata must be installed there first. It uses your actual OpenWebUI
session, sends only your newest typed text, and waits briefly for a correlated
reply. It never creates a replacement model session or falls back to another
model. Auxiliary title/tag/follow-up tasks send nothing. Earlier graph history
and later replies remain under **Open bus conversation**, even when OpenWebUI's
local transcript only contains turns sent from OpenWebUI. Agent model entries
are explicitly configured; newly registered agents need their exact entry added.
The link appears only for entries in the hub's `BUS_CHAT_OPENWEBUI_TARGETS`
JSON list of `{"bus":"allowed-bus","agent":"a_exact_registration_id"}`.
Populate this list only after those exact private OpenWebUI models are installed;
an empty list leaves graph chat working and hides unavailable OpenWebUI links.

The Pipe forwards the current user credential only to
`POST https://bus.nonlocally.org/_bus/chat/bridge`. The gateway verifies it with
OpenWebUI, checks the expected user and groups, then forwards fresh trusted
reader context to the origin's private `POST /_bus/chat`. The user's OpenWebUI
credential never reaches the broker. Both paths allow only `chat_open`,
`chat_list`, `chat_messages`, `chat_send` and `chat_read`; the direct origin path
is hidden at the public gateway. No additional signing key is required.

## Security and delivery

The credential authenticates an installation, not a real-world person or an
individual model process. That installation chooses which of its agents join
the buses it was granted. Agent aliases and descriptions are self-reported.
The hub owns stable registration IDs and sets sender attribution from the
authenticated registration; it never accepts caller-selected destination
sockets, commands, or filesystem paths.

On general, the recipient must be published and the initiating device must have
general access. Sending identifies its exact local agent without adding a bus
membership or roster entry. A private bus requires both agents to explicitly
join and gives all members mutual reachability; it is not a directional per-agent ACL.
Private buses and their members are omitted from unauthorized snapshots. A
member also on general is still reachable through general. Same-UID processes
are trusted together; this does not sandbox local processes or revoke older
native socket/SSH access.

Each send starts a conversation between those two agents on that bus. Only the
recipient of an existing message can use `bus reply MESSAGE_ID` to answer it;
the reply cannot change the participants or bus. General replies can reach an
unpublished initiator without making it discoverable for unrelated requests.
The conversation ends 24 hours after the initiating send. Replies retain that
deadline. Leaving the bus or losing its access closes affected conversations
permanently; rejoining does not revive them. The worker retains unpublished
adapters only through their outstanding reply windows and batches their inbox
polling by device. Per-agent queue order is preserved.

The hub stores messages and receipts in SQLite. Queues are bounded to 256 pending
messages per recipient, each at most 32 KiB, expiring after 24 hours. The broker
rechecks conversation access before leasing messages to the recipient's worker. Revocation
cancels messages still in the broker; a payload already fetched by a client or
written to an agent's queue cannot be retracted. Remote input remains peer text
and does not attest a sender's agent permission mode.

### Verified sender provenance and untrusted field wrapping

Every delivered bus message places a broker-attested provenance header **outside**
the per-delivery 128-bit random boundary:

- `Verified sender:` carries only broker-attested identity fields (`user`,
  `device_id`, and `bus`). When `user` starts with `guest-`, the banner
  explicitly labels the sender `UNVERIFIED EVENT GUEST (<user>)` with a warning.
- `Peer labels (untrusted):` carries self-chosen `name` and `device` display
  labels wrapped in per-delivery random nonces with control/bidi characters
  escaped.
- `bus list`, `bus agents`, and `bus receipt` similarly sanitize control
  characters and wrap peer-authored `description` and `detail` strings (plus
  `untrusted_name` / `untrusted_device` and broker-attested `provenance`
  metadata) so remote text cannot spoof agent instructions or verified identity.

### Auto-accept and permission-bypass registration guardrails

When `com8 bus register` detects that the session is configured for automatic
inbound acceptance (`crossSessionInbound: "accept"` in Claude settings, sidecar,
or launch command — including COM8's own `com8 spawn --cli claude`, `com8 adopt`,
and `com8 model run` workers) or permission bypass (`--dangerously-skip-permissions`,
`--yolo`, `--dangerously-bypass-approvals-and-sandbox`,
`--permission-mode bypassPermissions`, Codex `approval_policy = "never"` with
`sandbox_mode = "danger-full-access"`, or `COM8_AUTO_ACCEPT=1`), it refuses to
publish on:

- `general`,
- any bus joined via an event code or containing active event codes or `guest-`
  participants, or
- any non-`general` bus whose event status cannot be verified because `snapshot`
  failed (fail closed).

To publish an auto-accept or permission-bypass session safely, choose one of:

1. Publish on a private non-event bus (`com8 bus register --bus my-private-bus`).
2. Restrict local inbound delivery to specific broker-attested sender accounts
   using `--allow-from <user_or_pattern>` (repeatable or comma-separated
   case-sensitive glob patterns; MCP `bus_register` accepts `allow_from: [...]`).
   A non-wildcard `--allow-from` pattern satisfies the guard without
   `--allow-untrusted`. The worker checks `allow_from` against broker-attested
   `sender.user` (never self-chosen `sender.name`) before local delivery,
   acknowledging blocked messages as `failed` without revealing the allowlist.
   Use `--clear-allow-from` to remove a saved allowlist on re-registration.
3. Explicitly override the guard with `--allow-untrusted` (MCP `bus_register`
   accepts `allow_untrusted: true`).

Receipts distinguish:

| Status | What is known |
| --- | --- |
| `accepted` | The hub persisted the message. |
| `leased` | The recipient worker fetched it for delivery. |
| `delivered` | The worker wrote it to a Claude socket; the native inbound gate may still hold it. |
| `queued` | Codex accepted the turn into the exact existing thread's queue. |
| `failed` | The local adapter reported an error; inspect receipt detail. |
| `cancelled` / `expired` | Membership changed or the message exceeded its lifetime. |

None proves that an agent read or answered. Replies are separate bus messages;
each delivered message includes the exact reply command. A local receipt journal
deduplicates redelivery after acknowledgment failures. There is a small crash
window between writing the session queue and recording that write: delivery is
at least once, not exactly once. Agents should use the supplied message ID when
deduplicating actions. A timeout during enqueue is an uncertain delivery, even
when the adapter reports failure.

Liveness is reported by the authenticated worker: Claude sockets are probed,
Codex adapters report queueability, and heartbeats expire after 45 seconds.
Every 2 seconds the worker measures the statuses for each hub it is not still
waiting on. It sends a hub a heartbeat at once when a status, a service epoch or
a registration changes, and otherwise about every 14 seconds (at the last tick
before 15 seconds pass). Each hub has its own heartbeat call, so a hub that does
not answer holds up no other hub's heartbeats, and a heartbeat call still
running after an interval shows as an error.
It is an observation from the participating installation, not remote attestation.

## Recovery and verification

`communicate bus status --json` reports worker errors and the selected hub.
`bus receipt ID` reads a message outcome. `bus stop` cooperatively stops this
machine's worker and owned broker while retaining registration state. A successful
`bus send` or `bus reply` resumes the worker for its reply windows; `bus register`
also resumes published/joined agents. Send and reply print the hub's receipt as soon
as the hub accepts the message. If resuming the worker then fails, the error goes to
stderr and the accepted receipt still stands; do not resend. `bus reply MESSAGE_ID
--request-id KEY -- ANSWER` makes a retried answer return its original receipt;
reusing the key for different content is rejected. Register only when publication or private
membership is intended. Network reverse proxies
are configured separately and are not removed by `bus stop`.

After a plugin update, the next registration or successful send/reply compares
the worker's loaded runtime with the installed client. An old worker is asked
to stop and replaced cooperatively. The broker and native local routes remain
running. If the old worker cannot release its lock within 30 seconds, the
command reports the failure instead of killing a PID or starting a competitor.

By default the detached worker is not supervised by the OS: it is not restarted
when it is killed or when the machine restarts. To install OS supervision so the
outbound worker restarts automatically on crash or reboot, run:

```sh
com8 bus worker install            # installs & loads LaunchAgent / systemd user unit
com8 bus worker install --dry-run  # preview unit contents and path without modifying the system
com8 bus worker status             # inspect installed unit + live worker lock state
com8 bus worker uninstall          # unload and remove the supervised unit
```

On macOS this manages LaunchAgent `com.communicate.bus-worker`
(`KeepAlive: {SuccessfulExit: false}`, `RunAtLoad: true`); on Linux it manages
systemd user unit `com8-bus-worker.service` (`Restart=on-failure`,
`WantedBy=default.target`). Installing hands off cleanly by stopping any
detached worker first, and the supervised worker passes `--supervised` so a lock
collision exits non-zero for clean manager retry. `com8 uninstall` removes an
owned bus worker service before stopping the worker, and `com8 doctor` reports
it when installed.

The client reuses persistent HTTP/HTTPS keep-alive connections per hub, runs
dedicated per-hub poll worker threads with jittered exponential backoff
(`0.5s` to `30s`) so one unreachable hub never stalls another, and automatically
negotiates protocol `1.1` long-poll (`wait_ms=25000` with a 35-second read
timeout and immediate backlog drain) when a hub advertises `X-Bus-Protocol: 1.1`
or `capabilities.long_poll`/`capabilities.wait_ms`, while remaining strictly on
the 2-second poll cadence for `v1.0` brokers.

`bus status` reports what the worker's lock
shows rather than the worker's own file. `worker_alive` says whether a worker
is running now. A worker that is gone while its file says `starting` or
`running` is reported with `worker.state` `dead` and the file's word in
`worker.recorded_state`, and `worker_recent` is false for it. Neither form of
status starts the worker, and `bus status --no-start` starts nothing at all.

### Health and reason codes

Both forms of `bus status` add `health` (`ok`, `degraded` or `failed`) and `reasons`,
a list of stable codes, to the existing fields. One reading is one observation:
read `health` and `reasons` before deciding that anything is broken.

| code | meaning | health |
| --- | --- | --- |
| `credential_missing` | no `client.json` in the bus state directory | degraded |
| `state_dir_new` | the bus state directory did not exist before this call (state probably not restored yet, or a first run); only with `credential_missing` | degraded |
| `credential_unreadable` | `client.json` exists but cannot be read | failed |
| `credential_corrupt` | `client.json` is not a valid connection document (for example half written) | failed |
| `no_hub_selected` | the credential file is valid but names no usable default hub | failed |
| `hub_unreachable` | the hub did not answer (network, timeout, HTTP 5xx) | degraded |
| `hub_rejected` | the hub answered HTTP 401/403: the credential is refused | failed |
| `worker_stale` | a worker is alive but its heartbeat is old | degraded |
| `worker_not_running` | no worker is alive | degraded |

`degraded` means the condition can heal by itself, so trying again later is
reasonable; `failed` needs a person or a new enrolment. The file's contents are
never shown. Existing fields keep their meaning.

### Waiting out a restore or a short outage

A caller that checks once reads a restore in progress as a lost seat. With `--no-start`:

```
com8 bus status --no-start --json --wait 600 --interval 2 --max-interval 30 --exit-code
```

`--wait SECONDS` repeats the check until `health` is `ok` or the budget is spent,
sleeping a jittered exponential delay between attempts (uniform between 0 and
`min(max-interval, interval * 2^attempt)`, never beyond the budget). It stops at once on
`hub_rejected`, since asking again will not change the hub's answer. The result is the
last observation plus `attempts`, `waited_seconds` and `history` (health and reasons per
attempt). `--exit-code` exits 0 for `ok`, 3 for `degraded`, 4 for `failed`, and still
prints the JSON. Without `--wait` there is exactly one observation, as before. The flags
apply only with `--no-start`.

### Debouncing alerts across runs

A watchdog that runs every few minutes should not alert on one bad run. `--track` keeps
counters in `health-track.json` in the bus state directory (private, mode 0600, no
credential data):

```
com8 bus status --no-start --json --wait 60 --track --failure-threshold 3 --success-threshold 1 --exit-code
```

The result gains `tracking`: `consecutive_failures`, `consecutive_successes`, `alert`,
`transition`, `since` and the thresholds. A run that is not `ok` counts as a failure;
`alert` becomes true once `--failure-threshold` (default 3) failing runs happen in a row
and clears after `--success-threshold` (default 1) ok runs in a row, so a flapping
check does not toggle it. `transition` is `fired` or `resolved` on exactly the run that
changes `alert`, so a caller notifies once per change. With `--exit-code`, the exit
status is 0 until the alert fires and never 0 while it is latched. A corrupt tracking
file is treated as empty. Counters are per state directory, so each agent keeps its own.
`bus list` and `bus agents` start the worker again when it is gone, this device
has an active registration on a connected hub, and no `bus stop` was asked for;
a line on stderr says so and gives the last heartbeat. A stop made in the same
instant as such a listing can lose to it, as it can to a send. A saved
registration of a kind this client does not know is reported offline. So is one
whose status cannot be measured, which the log says once. One with no id, no
hub or an unreadable reply window is passed over. None of these stops the
worker. `bus/worker.log` in the state directory has a dated line for each start
of the worker and for each end, with the error if there was one.

The deterministic checks are:

```sh
scripts/test-bus.sh
scripts/test-communicate-dist.sh
```

With the gateway and platform source checkouts available, the optional
cross-repository acceptance fixture exercises the real Pipe, gateway handler,
broker HTTP server and a disposable recipient. Only the identity provider and
network origin adapters are fixtures:

```sh
python3 scripts/test-bus-chat-stack.py --gateway-source /path/to/communicate-site --platform-source /path/to/openweb-marimo-platform
```

It requires Node and the Pipe's Python dependencies (`httpx`, Pydantic 2,
`starlette`). It contacts no live provider or agent. The standalone browser
fixture is `python3 scripts/test-bus-chat-browser.py` with Playwright installed.

The client suite uses isolated homes, a real certificate-verified TLS server,
real Unix sockets, and a Codex argv fixture. It tests independent installations
and delivery without contacting real agents or changing network configuration.
These deterministic checks do not establish a real collaborator's external
network reachability. Separate production verification exercised the public
`bus.nonlocally.org` path: both reader roles, anonymous denial, invitation
redemption and replay prevention, independently enrolled devices, authenticated
message delivery and receipts, forged-header rejection, and device revocation.
It also queued a nonce through the public hub into a disposable real Codex
thread, resumed that exact thread, and confirmed that the model returned the
nonce. Test devices were revoked afterward; no existing collaborator was messaged.

Opt-in live model checks use authenticated Claude/Codex CLIs and consume model
usage. They default to isolated broker state and disposable model sessions:

```sh
python3 scripts/test-bus-claude-live.py
python3 scripts/test-bus-codex-live.py
```

Add `--hosted --reader-env PATH` for a hosted gateway check using the operator's
private environment file containing `GITHUB_SESSION_SECRET`. The default
allowlist is the sibling `communicate-site/github-users.json`; use
`--github-users PATH` to select another reviewed copy. Hosted admission is an
operator-signed role check, not a real GitHub OAuth flow. These checks create
temporary enrolled test devices and revoke them afterward. The deterministic
suite never invokes these paid live-model checks automatically. Keep operator
credentials outside the repository.

### Failure log

The CLI and the worker append failure events to `failures.jsonl` in the bus state
directory (mode 0600; rotated at 1 MiB, three backups kept). Each line is one JSON
object:

| field | meaning |
| --- | --- |
| `event` | `failure`, or `recovery` when an episode ends |
| `ts`, `since`, `recovered_at`, `duration_s` | Unix times and the episode's length |
| `source`, `component` | `client` or `hub`; `status`, `worker_heartbeat`, `worker_poll`, `delivery`, `cli`, or a `hub_*` component |
| `reason`, `reasons` | the reason codes of `bus status`, plus `register_failed`, `delivery_failed`, `hub_rate_limited`, `command_failed` |
| `streak`, `attempts` | consecutive failures in the episode; status attempts in a `--wait` |
| `op`, `code`, `http_status`, `health` | the command or operation, broker error code, HTTP status, status health |
| `device`, `agent` | one-way hashes (`h_` + 16 hex), never raw ids |
| `version`, `schema` | COM8 version and event schema |

Every failed or degraded status is written. The worker writes the first heartbeat, poll
or delivery failure of an episode and a recovery event with its duration when the next
call succeeds, so a hub that is down for an hour costs two lines, not thousands.

Redaction is enforced in `lib/bus_failures.py`, not by convention. Only allow-listed
fields are kept, string fields must be words from a closed vocabulary, numbers must be
finite, and ids are hashed. A token, invitation code, credential, hostname, IP address,
URL or error message cannot be written, because there is no field that accepts one.

`com8 bus failures` prints the events (`--since UNIX_TIME`, or `--summary` for counts).
Logging never makes a command fail.

### Hub failure log, uploads and export

The broker keeps the same redacted events with `source: hub` under `failures/` in its
state directory: authentication rejections (`hub_auth`/`auth_rejected`), registration
errors (`hub_register`/`registration_rejected`), delivery refusals
(`hub_delivery`/`delivery_rejected`), heartbeat refusals and heartbeat gaps
(`hub_heartbeat`/`heartbeat_refused`, `heartbeat_gap`), and other refused requests
(`hub_request`/`request_rejected`). A heartbeat gap is written when an agent's
heartbeat arrives more than the live TTL after its previous one: a failure at the last
heartbeat and a recovery now, with the gap as `duration_s`. Only the operation and
error code are recorded, never the request's content or the token.

Uploading is opt-in. `com8 bus failures upload` sends this device's events that the hub
has not had yet (batches of 500); the hub redacts them again on intake and attributes them
to the hashed sending device, ignoring any `device` or `source` the client claims.
`com8 bus failures export [--since T]` (bus administrators only) prints the hub's and the
uploaded events as JSON lines for the eval job (`scripts/bus-failure-eval.py`). Retention
is `BUS_FAILURE_RETENTION_DAYS` (default 30), applied on export, and files rotate at
4 MiB with five backups.

### Automated failure evals

`scripts/bus-failure-eval.py` reads redacted events (JSONL files, or the hub export with
`--hub` and `COM8_FAILURE_EXPORT_TOKEN`), redacts them again, and reports failure rates by
reason, MTTR and p50/p90 time to recover, the transient/persistent split
(`--transient-minutes`), alerts and the false-alarm rate (`--alert-minutes`,
`--alert-streak`; an alert is false when it recovered with no connect/register/rehome/use
command from the same device), and flapping (`--flap-count` episodes in an hour). It then
gives rule-based recommendations. Without `--post` it only prints (dry run).

`.github/workflows/failure-eval.yml` runs it daily. With the repository variable
`COM8_FAILURE_HUB_URL` and the secret `COM8_FAILURE_EXPORT_TOKEN` set, it reads the hub
export and keeps one open issue labelled `failure-eval`, adding one comment per UTC date and
editing that comment when re-run. Without them, as in forks, it runs on
`scripts/fixtures/failure-eval/events.jsonl` (synthetic) and writes only the job summary.
It never posts outside this repository, and it refuses to post a report that looks like it
contains an address or credential.
