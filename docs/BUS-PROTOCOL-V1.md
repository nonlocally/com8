# COM8 Bus Protocol v1 Specification

Status: Normative (Protocol v1.0 with additive v1.1 extensions)

This document specifies the HTTP wire protocol for a COM8 bus broker (`POST /v1` and its companion health and gateway routes). Any server implementation that satisfies this specification and passes `scripts/bus-conformance.py` interoperates with COM8 0.6/0.7 CLI and worker clients, direct `/v1` service clients, and chat bridge clients without client changes.

The key words **MUST**, **MUST NOT**, **REQUIRED**, **SHALL**, **SHOULD**, and **MAY** in this document are to be interpreted as described in RFC 2119.

---

## 1. Framing and Transport

### 1.1 RPC Endpoint (`POST /v1`)

All RPC operations share a single endpoint: **`POST /v1`**.

- The request target MUST be exactly `/v1` (no trailing slash `/v1/`, no sub-path `/v1/snapshot`, no query string `/v1?x=1`, no alternate case `/V1`, no version `/v2`). Other paths MUST be rejected with HTTP `404` (or `405` for non-POST methods on `/v1`) and MUST NOT return `2xx` or `3xx` redirects.
- Clients MUST NOT follow HTTP redirects; servers MUST NOT redirect `/v1` or any companion route.
- Requests MUST include:
  - Exactly one `Content-Type` header whose media type (before any `;` parameters) is `application/json`.
  - Exactly one `Content-Length` header whose decimal integer value satisfies `1 <= length <= 131072` (`MAX_BODY`, 128 KiB).
  - No `Transfer-Encoding` header.
- Framing violations:
  - Missing, duplicate, or non-`application/json` `Content-Type`, or presence of `Transfer-Encoding`: HTTP `400` (`code: "invalid_request"`).
  - Duplicate or unparseable `Content-Length`, incomplete body, invalid UTF-8, or malformed JSON: HTTP `400` (`code: "invalid_request"`).
  - `Content-Length` of `0` or `> 131072`, or serialized JSON exceeding `131072` UTF-8 bytes: HTTP `413` (`code: "too_large"`).
- Same-origin protection: if an `Origin` header is present on `POST /v1` (or `POST /_bus/*`), the server MUST parse it as a URL and verify `scheme in ("http", "https")`, `netloc == Host`, `path in ("", "/")`, and empty query and fragment. Cross-origin or malformed `Origin` headers MUST be rejected with HTTP `403` (`code: "forbidden"`). Requests without an `Origin` header (such as CLI/daemon clients) are allowed.
- Response security headers: servers SHOULD include `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and `X-Frame-Options: DENY` on JSON responses.

### 1.2 Response Envelopes

Every `POST /v1` (and `/_bus/*`) response MUST be a UTF-8 JSON object:

- **Success (HTTP `200`):** `{"ok": true, ...}`. A server MUST NOT answer HTTP `200` with `"ok": false` or without boolean `"ok"`.
- **Error (HTTP `4xx` / `5xx`):** `{"ok": false, "error": "<message>", "code": "<code>"}`, where `error` and `code` are strings.
  - Overload shedding (`503 Service Unavailable`) MAY carry an empty body or a JSON error object with `Retry-After`.
- **Client size caps:** Released clients bound response reads strictly:
  - `200` responses MUST NOT exceed **2 MiB (`2,097,152` bytes)** encoded on the wire.
  - Error (`4xx`/`5xx`) responses MUST NOT exceed **64 KiB (`65,536` bytes)** encoded on the wire.
  - Clients enforce a default request timeout of **12 seconds** (`CLIENT_TIMEOUT`, or 15 s for direct TypeScript clients) on standard v1 calls.

### 1.3 Status-Code Mapping

Error `code` values MUST map to HTTP status codes as follows:

| `code` | HTTP Status | Meaning |
| --- | ---: | --- |
| `invalid_request` (or any unmapped code) | `400` | Malformed JSON, missing/invalid field, unknown `op`, invalid framing |
| `unauthorized` | `401` | Missing, malformed, unknown, expired, or revoked bearer credential, or invalid gateway/reader context |
| `forbidden` | `403` | Authenticated caller lacks permission, cross-origin request, invalid/expired/reused invite, or disallowed scope |
| `not_found` | `404` | Unknown or unowned agent, recipient, message, conversation, event, chat, or unrevokable principal |
| `conflict` | `409` | Stale/expired lease, stale service epoch, duplicate `request_id` with different payload, bus name collision, SSO replay, unread `chat_read` |
| `ambiguous` | `409` | Recipient display name matches multiple published agents on the target bus |
| `too_large` | `413` | Request body outside `1..131072` bytes or single chat message exceeding page cap |
| `limit` | `429` | Quota or capacity bound reached (pending queue, registrations, buses, invites, events, principals, records) |
| `internal_error` | `500` | Unexpected server failure |
| `unavailable` (or empty body) | `503` | Temporary overload shedding or backend maintenance |

### 1.4 Companion Routes

| Route | Auth | Contract |
| --- | --- | --- |
| `GET /health` | None | Returns HTTP `200` with JSON `{"ok": true}` (MAY include additive fields such as `server_id`). |
| `GET /_bus/session` | Trusted gateway + reader | Bootstraps a browser bearer credential (`web1.<hmac>`) bound to the gateway-authenticated reader and reader hash. Returns `404` when gateway integration is not configured. |
| `POST /_bus/sso/consume` | Trusted gateway only | Consumes a single-use SSO handoff `{"jti": "<uuidv4>", "exp": <int>}`. Rejects duplicate JSON keys. Refuses requests carrying `Authorization`, `Cookie`, or `X-Communicate-Bus-Reader*`/`View` headers with `403 forbidden`. Returns `404` when gateway is not configured. |
| `POST /_bus/chat` | Trusted gateway + reader | Chat bridge accepting ONLY `chat_open`, `chat_list`, `chat_messages`, `chat_send`, `chat_read`. Rejects duplicate JSON keys. Refuses requests carrying `Authorization` or `Cookie` with `403 forbidden`. Non-chat ops fail with `403 forbidden`. Returns `404` when gateway is not configured. |

---

## 2. Authentication and Principals

### 2.1 Bearer Tokens

- Clients pass credentials via `Authorization: Bearer <token>` (case-sensitive `"Bearer "` prefix).
- Valid bearer tokens are strings of `32` to `512` characters.
- Brokers store tokens as their **unsalted SHA-256 hex digest** (`sha256(token.encode("utf-8")).hexdigest()`). Preserving this digest format enables zero-re-enrollment database migrations across broker implementations.
- Every `POST /v1` operation except `redeem` REQUIRES a valid, unrevoked bearer token. Missing or unknown tokens MUST fail with `401 unauthorized`.
- `redeem` MAY be called without an `Authorization` header to enroll a new device principal. If an `Authorization` header IS supplied to `redeem`:
  - With a valid device token: adds the invited bus grant to the existing device principal (subject to user ownership rules).
  - With an invalid/revoked token and a personal invite: fails with `401 unauthorized` (allowing clients to detect revocation and re-enroll cleanly).
  - With an invalid/revoked token and an `event1.` event join code: MUST fail with `403 forbidden` so an existing installation does not silently fall back to creating a guest identity.

### 2.2 Principal Types and Roles

| Principal | ID format | Capabilities |
| --- | --- | --- |
| Hub Administrator | `admin` (or `is_admin = 1`) | Full access across all buses (`role: "admin"`), can create operator-owned buses, invite, revoke devices, call `members`, manage any event. |
| Enrolled Device | `p_<32 lowercase hex>` | Scoped strictly to its granted buses; registers/heartbeats/polls/acks/sends/replies for its own agents; updates its own device name/metadata via `device`. Cannot call `create`, `member_*`, `invite*`, `event_*`, `members`, `revoke`, or `chat_*`. |
| Browser Session | `web_<64 lowercase hex>` | Bound to trusted gateway headers (`X-Communicate-Bus-Gateway` + `X-Communicate-Bus-Reader` + `X-Communicate-Bus-Reader-Hash`, plus optional `X-Communicate-Bus-View`, or signed `X-Nonlocally-Viewer` Ed25519 JWS as specified in `docs/GATEWAY-STATEMENTS.md`). Cannot enroll devices (`redeem`), update devices (`device`), or register agents (`register`/`identify`). |

Per-bus roles returned in `snapshot`:
- `admin`: principal has `is_admin = 1` (NOTE: `owui.<uuid>` readers MUST NEVER be promoted to admin).
- `owner`: authenticated account-mapped browser user matching the bus's `owner_user`.
- `member`: authenticated account-mapped browser user in `account_memberships` for an account-owned bus.
- `viewer`: all other principals with read visibility to the bus.

### 2.3 Gateway Headers (Legacy Shared-Secret Bridge and Signed Statements)

When `BUS_GATEWAY_SHARED_SECRET` (minimum 32 characters) is configured:
- Every request MUST carry exactly one `X-Communicate-Bus-Gateway` header matching the secret in constant time; otherwise HTTP `401 unauthorized`.
- Browser identity headers (`X-Communicate-Bus-Reader`, `X-Communicate-Bus-Reader-Hash`, optional `X-Communicate-Bus-View`) are accepted only from the authenticated gateway:
  - `reader` matches `^[A-Za-z0-9_.@-]{1,128}$`; `reader_hash` matches `^[a-f0-9]{64}$`.
  - Duplicate reader/hash/view headers or mismatched pairs fail with `401 unauthorized`.
  - If `reader` starts with `owui.`, `BUS_OPENWEBUI_READERS` MUST be enabled, `reader[5:]` MUST be a canonical UUID, and a valid `X-Communicate-Bus-View` JSON object (≤ 8192 UTF-8 bytes, no duplicate keys, `v == 1`, matching `reader` and `reader_hash`, integer `iat`/`exp` with `1 <= exp - iat <= 60`, `iat <= now + 5`, `exp > now`, unique list of ≤ 64 valid existing `buses`, optional `display_name` ≤ 160 UTF-8 bytes with no Unicode Cc/Cf/Cs characters) is REQUIRED.
- For asymmetric gateway-to-broker viewer statements (`X-Nonlocally-Viewer` Ed25519 JWS), see `docs/GATEWAY-STATEMENTS.md`.

---

## 3. Identifiers, Types, Limits, and Time Constants

### 3.1 Identifier Grammars and Validation

- **Bus name (`bus`)**: `^[a-z0-9][a-z0-9._-]{0,62}$` (1–63 characters). The built-in open bus is `"general"`.
- **User handle (`user`)**: `^[a-z0-9][a-z0-9._-]{0,62}$` (1–63 characters), or `owui.<canonical-uuid>` for federated directory readers.
- **Agent ID (`agent` / `id`)**: `^a_[0-9a-f]{32}$`.
- **Device Principal ID (`principal` / `device_id`)**: `^p_[0-9a-f]{32}$` (plus `"admin"` and `"web_<64hex>"`).
- **Message ID**: `^m_[0-9a-f]{32}$` (agent-to-agent), `^hm_[0-9a-f]{32}$` (human-to-agent chat), `^hr_[0-9a-f]{32}$` (agent-to-human chat reply).
- **Conversation ID**: `^c_[0-9a-f]{32}$` (agent-to-agent) or `^hc_[0-9a-f]{32}$` (human chat).
- **Event ID**: `^e_[0-9a-f]{32}$`; event join code secret prefix: `event1.`.
- **Personal Invite Card (CLI encoding)**: `commbus1.<unpadded-base64url(JSON({"url": origin, "invite": secret}))>`.
- **Server ID (`server_id`)**: Non-empty printable ASCII string (reference broker uses 32 lowercase hex chars), generated once on initial bootstrap and **MUST remain identical across server restarts and migrations** so clients can verify broker identity during origin rehoming.
- **Bounded single-line text** (`device`, `name`, `session_key`, `description`, `detail`, `target`, `request_id`, etc.): UTF-8 string within its byte limit, containing NO ASCII control characters (`ord(c) < 32`), and non-empty after `.strip()` unless marked optional.
  - Note on v1.1 `ack.detail`: see Section 6.4 (servers MAY sanitize control characters in `ack.detail` instead of failing with `400`).
- **Message content (`message`)**: UTF-8 string of `1` to `32768` bytes (`MAX_MESSAGE`), non-empty after `.strip()`, containing NO NUL byte (`\x00`). Multiline text (LF/CR/TAB) and arbitrary non-ASCII UTF-8 (CJK, emoji) are valid.
- **`device_metadata`**: JSON object containing only keys from:
  - `hostname` (≤ 253 UTF-8 bytes)
  - `platform` (≤ 64 UTF-8 bytes)
  - `tailscale_hostname` (≤ 253 UTF-8 bytes)
  - `tailscale_dns_name` (≤ 253 UTF-8 bytes)
  Unknown keys or invalid values fail with `400 invalid_request`.

### 3.2 Limits

| Constant | Default Value | Meaning |
| --- | ---: | --- |
| `MAX_BODY` | `131072` (128 KiB) | Maximum `POST /v1` request body size in bytes |
| `MAX_MESSAGE` | `32768` (32 KiB) | Maximum UTF-8 byte length of one message body |
| `MAX_PENDING` | `256` | Maximum active (`accepted` + `leased`) queued messages per target agent (agent + human chat combined) |
| `POLL_LIMIT` | `32` | Maximum messages returned by one `poll_device` call |
| `MAX_AGENTS` | `128` | Default active registrations per principal (configurable via `BUS_REGISTRATION_LIMITS` up to 8192; see `docs/BROKER-REGISTRATION-LIMITS.md`) |
| `MAX_TOTAL_AGENTS` | `4096` | Default active registrations hub-wide (ceiling 65536) |
| `MAX_RETAINED_AGENTS` | `1024` | Default retained (active + retired) rows per principal (ceiling 32768) |
| `MAX_TOTAL_RETAINED_AGENTS` | `32768` | Default retained rows hub-wide (ceiling 262144) |
| `MAX_CHAT_PAGE_BYTES` | `524288` (512 KiB) | Maximum encoded JSON response size for one `chat_messages` page |
| `MAX_EVENT_HISTORY` | `20` | Maximum recent events included per bus in `snapshot` |
| `MAX_ACTIVE_EVENTS_PER_BUS` | `8` | Maximum concurrently active event codes per private bus |
| `MAX_SERVICE_REQUESTS_PER_GENERATION` | `1024` | Cached idempotent service requests per active generation |
| `CLIENT_RESPONSE_CAP` | `2097152` (2 MiB) | Hard client read cap on any `200` response |
| `CLIENT_ERROR_CAP` | `65536` (64 KiB) | Hard client read cap on any error response |

### 3.3 Time and TTL Constants

All timestamps on the wire are Unix epoch seconds (JSON numbers).

| Constant | Value | Normative Rule |
| --- | ---: | --- |
| `LIVE_TTL` | `45` s | In `snapshot` and `chat_*` summaries, an agent's effective `status` is its stored status (`live`, `queueable`, `offline`) while `now - last_seen <= 45`, and `"offline"` when `now - last_seen > 45`. |
| `LEASE_TTL` | `60` s | `poll` / `poll_device` leases a message until `lease_until = now + 60`. While `lease_until > now`, the message MUST NOT be leased again; once `lease_until <= now`, the next poll MAY issue a fresh lease token and redeliver it. `ack` against an expired lease (`lease_until <= now`) fails with `409 conflict`. |
| `MESSAGE_TTL` | `86400` s (24 h) | New messages and conversations expire at `expires_at = now + 86400`. When `expires_at <= now`, active messages transition to `status = "expired"`, `detail = "message expired"`, and their conversation closes permanently. |
| `RECEIPT_RETENTION` | `604800` s (7 d) | Terminal message receipts (`delivered`, `queued`, `failed`, `expired`, `cancelled`) remain queryable via `receipt` and contribute to `snapshot` `graph` edges while `now - updated_at <= 604800`, and may be purged once `updated_at < now - 604800`. |
| `CHAT_RETENTION` | `2592000` s (30 d) | Human chat messages (`human_chat_messages`) and empty `human_chats` are retained for 30 days (`created_at >= now - 2592000`). |

---

## 4. Operations Reference (`POST /v1`)

All request bodies are JSON objects containing `"op": "<name>"`. Every successful response contains `"ok": true` merged with the operation's fields listed below.

### 4.1 Enrolment and Device Operations

#### `redeem`
Redeems a one-time personal invitation or a shared `event1.` event join code. **Authentication optional.**

- **Request:**
  - `invite` (string, required, ≤ 512 B): invitation secret (personal secret or `event1.<secret>`).
  - `device` (string, optional, default `"device"`, ≤ 128 B): display label for the device.
  - `device_metadata` (object, optional): validated `DEVICE_FIELDS` dictionary.
- **Behavior (Personal invite):**
  - Unknown, expired (`expires_at <= now`), or already redeemed (`redeemed_at IS NOT NULL`) invites MUST fail with `403 forbidden`.
  - Concurrent redemptions of the same personal invite MUST serialize atomically so **exactly one** succeeds and all others fail with `403 forbidden`.
  - Anonymous call creates a new principal `p_<32hex>`, a new bearer token (≥ 32 chars), assigns `user` from the invitation, and grants the invited bus.
  - Authenticated device call keeps the same `principal` and `token`, adds the bus grant, and optionally updates `device_metadata`. If the device already has a `user` different from `invite.user`, MUST fail with `403 forbidden`. Browser principals MUST fail with `403 forbidden`.
- **Behavior (`event1.` event join code):**
  - Revoked (`revoked = 1`) or expired (`expires_at <= now`) codes fail with `403 forbidden`.
  - Full codes (`uses >= max_uses`) fail with `429 limit` (except idempotent retry by an already-admitted, unremoved device, which returns the existing enrollment without consuming a slot).
  - Browser or admin callers fail with `403 forbidden`.
  - Invalid/revoked bearer with an `event1.` code MUST fail with `403 forbidden` (never falls back to anonymous guest).
  - Anonymous call creates a new guest principal `p_<32hex>` with `user = "guest-<32hex>"` and grants ONLY the event's private bus.
  - A principal previously removed via `event_remove` on that bus MUST be refused with `403 forbidden` on retry.
- **Response (`200`):**
  `{"ok": true, "token": "<bearer>", "principal": "p_...", "buses": ["..."], "server_id": "...", "user": "...", "device": "...", "device_id": "p_...", "device_metadata": {...}}`

#### `device`
Updates the authenticated device's display name and/or metadata without changing its `principal` or `user`.

- **Auth:** Device or admin (browser sessions fail with `403 forbidden`).
- **Request:** optional `device` (string ≤ 128 B), optional `device_metadata` (object). Providing `"user"` or `"owner"` MUST fail with `403 forbidden`.
- **Response (`200`):** `{"ok": true, "principal": "...", "user": "...", "device": "...", "device_id": "...", "device_metadata": {...}}`

#### `revoke`
Revokes a device principal, immediately invalidating its bearer token(s), removing its bus grants and agent memberships, setting its agents offline, and cancelling active conversations and pending messages involving its agents.

- **Auth:** Administrator (`403 forbidden` for ordinary device tokens; v1.1 hubs MAY additionally allow an authenticated account owner to revoke their own device).
- **Request:** `principal` (string, required, ≤ 128 B).
- **Errors:** Browser principal → `403 forbidden`; unknown principal or admin principal → `404 not_found`.
- **Response (`200`):** `{"ok": true, "principal": "p_...", "revoked": true}`

### 4.2 Registration and Liveness

#### `register`
Registers (or updates/reactivates) an agent on this device and publishes it on `bus`.

- **Auth:** Device or admin (browser sessions fail with `403 forbidden`). Caller MUST hold a grant for `bus`, and `bus` MUST exist (`403 forbidden` otherwise).
- **Request:**
  - `bus` (string, optional, default `"general"`): valid bus name.
  - `session_key` (string, required, ≤ 256 B): unique per `(principal, session_key)`.
  - `name` (string, required, ≤ 128 B): display name.
  - `kind` (string, optional, default `"claude"`): one of `"claude"`, `"codex"`, `"service"`.
  - `description` (string, optional, default `""`, ≤ 2048 B).
  - `status` (string, optional, default `"queueable"` if `kind == "codex"` else `"live"`): one of `"live"`, `"queueable"`, `"offline"`.
  - `device_metadata` (object, optional): updates the principal's metadata.
  - Fenced service fields (ONLY when a service fence is enabled for `(principal, session_key)`): `agent`, `expected_epoch`, `service_config_hash` (64 lowercase hex), `request_id`. Sending these before a fence exists MUST fail with `409 conflict`.
- **Idempotency & Epoch Semantics:**
  - Re-registering the same `(principal, session_key)` keeps the exact same `a_<32hex>` agent ID and adds `bus` to `buses` without removing memberships on other buses.
  - If the registration was previously retired (`retired_at IS NOT NULL`), re-registering reactivates the same `a_<32hex>` ID, clears `retired_at`, and increments `epoch` by 1.
  - A new or reactivated registration checks active and retained registration limits (`429 limit` if full).
- **Response (`200`):**
  `{"ok": true, "id": "a_...", "agent": "a_...", "name": "...", "bus": "...", "buses": ["..."], "epoch": <int>, "principal": "...", "status": "...", "last_seen": <float>, "server_id": "...", "user": "...", "device": "...", "device_id": "...", "device_metadata": {...}}`
  (plus `protocol`, `fence_protocol`, `service_id`, `service_config_hash` when fenced).

#### `identify`
Identifies a local session without publishing it to any bus directory, allowing it to initiate outbound messages on `"general"` and receive replies within those conversations.

- **Auth:** Device or admin with grant to `"general"` (`403 forbidden` otherwise).
- **Request:** Same as `register` except `bus` is omitted. Cannot reactivate a retired fenced service (`409 conflict`).
- **Response (`200`):** Same as `register` with `"bus": null`.

#### `heartbeat`
Refreshes `status` and `last_seen` for one or more agents owned by the caller.

- **Auth:** Device or admin.
- **Request:** `agents` (list of objects, length `0..max(128, active_per_principal)`), each `{"id": "a_...", "status": "live"|"queueable"|"offline", "epoch": <optional int>}`.
  - Every listed `id` MUST be owned by the caller (`404 not_found` if any is unknown or owned by another principal).
  - A heartbeat MUST NOT revive a retired agent (`retired_at IS NOT NULL` rows are ignored).
  - For fenced services, missing or stale `epoch` is reported per-agent in `refusals` (`code: "service_epoch_required"` or `"stale_service_epoch"`) without failing unfenced agents in the same batch.
- **Response (`200`):** `{"ok": true, "updated": <int>, "ts": <float>}` (plus `"refusals": [...]` if non-empty).

#### `leave`
Removes an agent's membership from one bus and closes all active conversations (and cancels pending messages) involving that agent on that bus. Does NOT retire the agent or release active registration quota.

- **Auth:** Owning device or admin (`404 not_found` otherwise).
- **Request:** `agent` (string, required), `bus` (string, optional, default `"general"`), optional `expected_epoch` (required if fenced).
- **Response (`200`):** `{"ok": true, "agent": "a_...", "bus": "...", "left": true}`

#### `retire`
Owner-only retirement of an unfenced agent: removes all bus memberships, closes all conversations, cancels pending messages, sets `status = "offline"`, records `retired_at`, increments `epoch` by 1, and releases active registration quota while retaining the row and its receipt history.

- **Auth:** Owning device ONLY (even admin cannot retire another principal's agent via `retire`: `404 not_found`).
- **Request:** `agent` (string, required).
- **Errors:** Calling `retire` on a fenced service MUST fail with `409 conflict` (must use `service_fence_retire`).
- **Idempotency:** Retiring an already-retired unfenced agent succeeds idempotently without incrementing `epoch` again.
- **Response (`200`):** `{"ok": true, "agent": "a_...", "retired": true, "epoch": <int>}`

### 4.3 Discovery

#### `snapshot`
Returns the caller's visible buses, published agents (with effective `LIVE_TTL` status), retained communication graph edges, capabilities, and chat configuration.

- **Auth:** Any authenticated principal.
- **Request:** `{"op": "snapshot"}`.
- **Visibility rules:**
  - `buses` lists only buses visible to the caller (sorted by name): `view_buses` for OWUI view assertions, all buses for admin, or granted + account-member buses otherwise.
  - Each bus entry includes `name`, `visibility` (`"open"` | `"private"`), `owner_user`, `role`, `capabilities` (`invite`, `manage_members`, `leave`, `event_join`), `agents` (sorted by `name, id`), and `graph` (`{"edges": [...], "retention_seconds": 604800, "basis": "retained_bus_messages"}`).
  - `agents` includes ONLY agents currently published on that bus whose principal is unrevoked and still granted that bus. Each agent's `buses` list is filtered to buses visible to the caller.
  - `device_metadata` on an agent row is included ONLY when the caller is `is_admin`, owns that agent's principal, or is the authenticated account matching the agent's `user`.
  - `graph.edges` includes ONLY edges where BOTH `source` and `target` are currently visible published agents on that bus (preventing unpublished `identify` senders from leaking into the directory graph). Each edge has `source`, `target`, `message_count`, `last_sent_at`, `status_counts`.
  - When `capabilities.manage_members` is true, `members` lists `[{"user": ..., "role": "owner"|"member"}, ...]`.
  - When `capabilities.event_join` is true, `events` lists up to `MAX_EVENT_HISTORY` (20) recent event summaries (without plaintext codes or participant lists).
  - Admin callers also receive `principals` (excluding browser sessions).
- **Response (`200`):**
  `{"ok": true, "server_id": "...", "is_admin": <bool>, "can_create_bus": <bool>, "principal": "...", "buses": [...], "ts": <float>, "user": "...", "device": "...", "device_id": "...", "device_metadata": {...}, "chat": {"enabled": <bool>, "buses": [...], "openwebui": [...]}}`

#### `members`
Admin-only alias for `snapshot`. Non-admin callers fail with `403 forbidden`.

### 4.4 Messaging, Leasing, Acknowledgements, and Receipts

#### `send`
Initiates a new conversation and enqueues a message from an owned unretired `sender` to a published `target` on `bus`.

- **Auth:** Device or admin owning `sender` (`404 not_found` otherwise). Retired `sender` fails with `409 conflict`.
- **Request:**
  - `sender` (string, required): owned agent ID.
  - `target` (string, required, ≤ 128 B): exact agent ID (`a_...`) OR unique display name on `bus`.
  - `bus` (string, optional, default `"general"`): target bus.
  - `message` (string, required): `1..32768` UTF-8 bytes, non-whitespace, no `\x00`.
  - Optional service-fence fields: `expected_sender_epoch`, `expected_recipient_epoch`, `request_id`.
  - **Forbidden fields:** Supplying `conversation_id`, `in_reply_to`, or `correlation_version` MUST fail with `400 invalid_request` (correlation is broker-authored only).
- **Bus isolation & resolution:**
  - Caller MUST be granted `bus`. For `bus != "general"`, `sender` MUST also be a published member of `bus`; for `bus == "general"`, an unpublished `identify` sender on a granted device MAY initiate sends.
  - `target` MUST be a published member of `bus`. If `target` matches an exact agent ID on `bus`, it selects that agent; else if it matches >1 agent names on `bus`, MUST fail with `409 ambiguous`; if 0 matches, `404 not_found`.
  - A fenced target MUST be addressed by exact agent ID (`409 conflict` if addressed by name).
  - Queue capacity: if target has `>= MAX_PENDING` (256) active messages, MUST fail with `429 limit`.
- **Response (`200`):**
  `{"ok": true, "id": "m_...", "status": "accepted", "target": "a_...", "expires_at": <float>, "conversation_expires_at": <float>, "correlation_version": 1, "conversation_id": "c_...", "in_reply_to": null}`

#### `reply`
Sends a correlated reply to a previously received message (`m_...` or `hm_...`) within its fixed conversation.

- **Auth:** Device or admin owning `sender` (which MUST be the exact `target` of message `id`).
- **Request:**
  - `sender` (string, required): owned agent ID.
  - `id` (string, required, ≤ 128 B): received message ID (`m_...` or `hm_...`).
  - `message` (string, required): `1..32768` UTF-8 bytes, non-whitespace, no `\x00`.
  - `request_id` (string, optional, ≤ 128 B): idempotency key.
  - Optional `expected_sender_epoch` (required if fenced).
  - **Forbidden fields:** Supplying any of `target`, `bus`, `conversation`, `chat`, `identity`, `conversation_id`, `in_reply_to`, `correlation_version` MUST fail with `400 invalid_request`.
- **Rules:**
  - The original message `id` MUST exist, target `sender`, and have status in `("leased", "delivered", "queued")` — replying to an unpolled `"accepted"`, `"failed"`, `"expired"`, or `"cancelled"` message MUST fail with `404 not_found`.
  - The conversation MUST still be open (`closed == 0`), unexpired (`expires_at > now`), and its participants MUST still hold valid bus access/epochs (`404 not_found` otherwise).
  - **Idempotency (`request_id`):** Repeating `(sender, id, request_id)` with identical `message` returns the exact cached receipt without enqueuing a second message (even if the sender later retired!). Reusing the same `(sender, id, request_id)` with a different `message` MUST fail with `409 conflict`.
  - Replying to an `hm_...` human chat message appends an `"assistant"` message (`hr_...`) to the chat with `status: "replied"` and `target: "human.<identity>"`.
- **Response (`200`):**
  - Agent-to-agent: `{"ok": true, "id": "m_...", "status": "accepted", "target": "<original_sender>", "expires_at": <conv_exp>, "conversation_expires_at": <conv_exp>, "correlation_version": 1, "conversation_id": "c_...", "in_reply_to": "<id>"}`
  - Human chat: `{"ok": true, "id": "hr_...", "status": "replied", "target": "human.<identity>", "expires_at": <msg_exp>, "conversation_expires_at": <msg_exp>, "correlation_version": 1, "conversation_id": "hc_...", "in_reply_to": "<hm_id>"}`

#### `poll`
Leases at most one next FIFO pending message for a single owned agent.

- **Auth:** Device or admin owning `agent` (`404 not_found` otherwise).
- **Request:** `agent` (string, required), optional `expected_epoch` (required if fenced).
- **Response (`200`):** `{"ok": true, "messages": [<0 or 1 envelope>], "lease_seconds": 60}`

#### `poll_device`
Leases pending messages across a list of owned agents in a single round-trip.

- **Auth:** Device or admin owning ALL listed agents. Ownership of every listed ID is validated BEFORE leasing anything (`404 not_found` if any ID is not owned; no partial lease on ownership error).
- **Request:**
  - `agents` (list of unique strings, length `1..max(128, active_per_principal)`): exact agent IDs.
  - `service_epochs` (object, optional): `{agent_id: epoch}` for fenced services; keys MUST be a subset of `agents`.
  - Additive v1.1 optional fields (Section 6): `wait_ms`, `max_per_target`.
- **FIFO & Leasing Guarantees:**
  - Messages for each target are ordered strictly FIFO in a shared durable outbound queue covering both agent messages (`m_...`) and human chat messages (`hm_...`).
  - With default `max_per_target = 1`, **at most one message per target** is leased at a time: while the head-of-line message for target `A` holds an unexpired lease (`lease_until > now`), later messages queued for `A` MUST NOT be leased out of order.
  - Under concurrent `poll` / `poll_device` calls, a message MUST NEVER be leased to two callers simultaneously (atomic lease acquisition).
  - Once `lease_until <= now` (after `LEASE_TTL = 60` s), the head-of-line message becomes eligible for redelivery with a newly generated `lease` token; the prior `lease` token is invalidated.
  - Up to `POLL_LIMIT` (32) messages total are returned per call, subject to the 2 MiB response size cap.
  - Fenced agents with missing/stale entries in `service_epochs` are skipped and listed in `"refusals": [{"agent": "a_...", "code": "service_epoch_required"|"stale_service_epoch"}]`.
- **Message Envelope (`messages[i]`):**
  - Agent message:
    ```json
    {
      "id": "m_...",
      "sender": {"id": "a_...", "name": "...", "kind": "claude|codex|service", "device": "...", "user": "...", "device_id": "p_..."},
      "target": "a_...",
      "bus": "...",
      "message": "...",
      "created_at": 1700000000.0,
      "expires_at": 1700086400.0,
      "lease": "<opaque token>",
      "reply_to": "m_...",
      "conversation_expires_at": 1700086400.0,
      "correlation_version": 1,
      "conversation_id": "c_...",
      "in_reply_to": null
    }
    ```
    (When either endpoint is fenced, adds `"protocol": "service-fence/epoch-v1"`, `"recipient_epoch": <int|null>`, and `"sender": {..., "epoch": <int|null>}`.)
  - Human chat message: same core fields, with `"id": "hm_..."`, `"sender": {"id": "human.<identity>", "name": "<identity>", "kind": "human", "user": "<identity>", "device": "browser", "device_id": null}`, `"sender_type": "human"`, `"chat": "hc_..."`, `"conversation_id": "hc_..."`, `"in_reply_to": null`.
- **Response (`200`):** `{"ok": true, "messages": [...], "lease_seconds": 60}` (plus optional `"refusals"`).

#### `ack`
Transitions a leased message (`m_...` or `hm_...`) to a terminal delivery status.

- **Auth:** Device or admin owning `agent`.
- **Request:**
  - `agent` (string, required): target agent ID.
  - `id` (string, required): message ID.
  - `lease` (string, required): exact current `lease` token from `poll`/`poll_device` (compared in constant time; wrong or missing lease → `404 not_found`).
  - `status` (string, required): one of `"delivered"`, `"queued"`, `"failed"`.
  - `detail` (string, optional, default `""`, ≤ 1024 B): diagnostic note.
  - Optional `expected_epoch` (required if fenced).
- **State Transition Matrix:**
  - `leased` (unexpired, `lease_until > now`) → `delivered` | `queued` | `failed`: succeeds (`200`), releases head-of-line for target's next queued message.
  - Already terminal with the **same** `status` and matching `lease`: idempotent `200 {"ok": true, "id": ..., "status": ...}`.
  - Already terminal with a **different** `status`, or expired lease (`lease_until <= now`), or cancelled/expired message: MUST fail with `409 conflict`.
  - Wrong `lease` or unowned/unknown message: MUST fail with `404 not_found`.
- **Response (`200`):** `{"ok": true, "id": "...", "status": "delivered|queued|failed"}`

#### `receipt`
Reads the delivery status and metadata (never the message body) of a message.

- **Auth:** Caller must own the sender OR target principal for `m_...` messages, or the target agent's principal for `hm_...`/`hr_...` messages (`404 not_found` for any third party).
- **Request:** `id` (string, required, ≤ 128 B).
- **Response (`200`):**
  `{"ok": true, "id": "...", "status": "accepted|leased|delivered|queued|failed|expired|cancelled|replied", "detail": "...", "created_at": <float>, "updated_at": <float>, "expires_at": <float|null>, "correlation_version": 1, "conversation_id": "...", "in_reply_to": <string|null>}`

### 4.5 Bus Administration and Invitations

#### `create`
Creates a private bus (idempotent for admins or the existing bus's owner).

- **Auth:** Admin (creates operator-owned bus with `owner_user: null`) or account-mapped browser user (creates account-owned bus with `owner_user: account`). Ordinary devices fail with `403 forbidden`.
- **Request:** `bus` (string, required, valid bus name).
- **Conflict:** Non-admin attempting to create `"general"` or a bus owned by another user/operator fails with `409 conflict`.
- **Response (`200`):** `{"ok": true, "bus": "...", "owner_user": <string|null>}`

#### `member_add` / `member_remove`
Adds or removes an account user on an account-owned private bus.

- **Auth:**
  - `member_add`: `admin` or bus `owner` on an account-owned private bus (`owner_user IS NOT NULL`, `bus != "general"`). `user` must be a valid configured account (`403 forbidden` otherwise).
  - `member_remove`: `admin`, `owner`, or `member` removing **themselves** (leaving). Cannot remove the bus owner or act on `"general"` / operator-owned buses (`403 forbidden`). Immediately revokes the user's device grants, agent memberships, unredeemed invites, active conversations, and open human chat reply windows on that bus ONLY (other buses stay intact).
- **Requests:** `{"op": "member_add", "bus": "...", "user": "..."}` / `{"op": "member_remove", "bus": "...", "user": "..."}`.
- **Responses (`200`):** `{"ok": true, "bus": "...", "user": "...", "role": "owner|member", "added": true}` / `{"ok": true, "bus": "...", "user": "...", "removed": true}`.

#### `invite` / `invite_revoke`
Creates or revokes a one-time personal device invitation.

- **Auth:** `admin` or `owner` (for any admitted user on the bus), or `member` (for their own account only).
- **`invite` Request:** `bus` (optional, default `"general"`), `user` (optional for non-admin; required for admin when `BUS_READER_USERS` is configured), `ttl` (number `60..604800`, default `3600`).
- **`invite` Response (`200`):** `{"ok": true, "invite": "<secret>", "bus": "...", "user": "...", "expires_at": <float>}` (v1.1 MAY also include `"invite_id": "inv_..."`).
- **`invite_revoke` Request:** `invite` (unredeemed secret string; v1.1 MAY also accept `invite_id`). Unknown or already-redeemed invites fail with `404 not_found`.
- **`invite_revoke` Response (`200`):** `{"ok": true, "revoked": true, "bus": "..."}`

### 4.6 Event Join Codes

Shared, multi-use, bounded-time admission codes for private buses (`bus != "general"` and `visibility == "private"`).

- **`event_create`:** Auth `admin` or `owner`. Request: `bus` (required), `ttl` (integer `60..86400`, default `14400`), `max_uses` (integer `1..100`, default `40`). Returns `{"ok": true, "event": <EventRecord with participants>, "invite": "event1.<secret>", "bus": "...", "expires_at": <float>}`. Refuses `"general"` with `403 forbidden`.
- **`event_get`:** Auth `admin` or `owner` of event's bus. Request: `event` (`e_...`). Returns `{"ok": true, "event": <EventRecord with participants>}`.
- **`event_revoke`:** Auth `admin` or `owner`. Request: `event` (`e_...`). Closes future admission (`revoked = true`, `active = false`); already-enrolled participants keep access. Returns `{"ok": true, "event": "e_...", "bus": "...", "revoked": true}`.
- **`event_remove`:** Auth `admin` or `owner`. Request: `event` (`e_...`), `principal` (`p_...`). Removes that participant's grant and agent memberships on the event's bus, cancels its active conversations/messages on that bus, and permanently blocks replay on that bus (keeping other buses and device credential intact). Returns `{"ok": true, "event": "e_...", "principal": "p_...", "bus": "...", "removed": true}`.

`EventRecord`: `{"id": "e_...", "bus": "...", "created_at": <float>, "expires_at": <float>, "max_uses": <int>, "uses": <int>, "revoked": <bool>, "active": <bool>}` (plus `"participants": [{"principal", "user", "device", "joined_at", "removed"}, ...]` on `event_create` and `event_get`).

### 4.7 Service Generation Fences (`service-fence/epoch-v1`)

Fences provide linearizable compare-and-swap (CAS) lifecycle epochs and exact-payload idempotency for `kind: "service"` registrations whose `session_key` has the form `service:<canonical-uuid>`.

#### Canonical `payload_hash` Rule (NORMATIVE)

To guarantee identical hashes across Python and non-Python servers and clients, `payload_hash` for any fenced operation request object `request` MUST be computed as:

```python
canonical = json.dumps(request, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=True)
payload_hash = hashlib.sha256(canonical.encode("ascii")).hexdigest()
```

Key requirements of this canonicalization:
1. Object keys sorted lexicographically by Unicode code point (`sort_keys=True`), recursively.
2. No insignificant whitespace (`","` and `":"` separators).
3. Non-finite floats (`NaN`, `Infinity`) refused (`allow_nan=False`).
4. **ASCII escaping (`ensure_ascii=True`):** Every non-ASCII character MUST be escaped as lowercase `\uXXXX` (and surrogate pairs `\uD83D\uDE00` for supplementary plane code points such as emoji), exactly matching Python's `json.dumps(..., ensure_ascii=True)`. Implementations in Rust, Go, TypeScript, etc. MUST NOT emit raw UTF-8 bytes when hashing `payload_hash`.
5. UTF-8/ASCII bytes hashed with SHA-256 and rendered as 64 lowercase hexadecimal characters.

#### Fenced Operations

- **`service_fence_status`:**
  - Request: `{"op": "service_fence_status", "agent": "a_..."}` (caller must own `agent`, which must be `kind == "service"` with `session_key == "service:<uuid>"`; otherwise `404 not_found`).
  - Response (`200`): `{"ok": true, "protocol": "service-fence/epoch-v1", "enabled": <bool>, "agent": "a_...", "service_id": "<uuid>", "epoch": <int>, "retired": <bool>, "principal": "p_...", "server_id": "..."}`.
- **`service_fence_retire`:**
  - Request: `{"op": "service_fence_retire", "agent": "a_...", "service_id": "<uuid>", "expected_epoch": <int>, "request_id": "<text<=128B>"}`.
  - Creates the fence (if not yet enabled) or advances the existing fence from `expected_epoch` to `expected_epoch + 1` in state `"retired"`, deletes memberships, closes conversations, cancels pending messages, sets `retired_at = now`.
  - Response (`200`): `{"ok": true, "protocol": "service-fence/epoch-v1", "agent": "a_...", "service_id": "<uuid>", "previous_epoch": <expected>, "epoch": <expected+1>, "retired_epoch": <expected+1>, "retired": true, "principal": "p_...", "server_id": "...", "request_id": "...", "payload_hash": "<64hex>"}`.
- **Fenced Reactivation (`register`):**
  - After retirement at epoch `E`, reactivating requires `register` with `agent`, `expected_epoch: E`, `service_config_hash` (64 lowercase hex), and `request_id`. Advances epoch to `E + 1` and sets state `"active"`.
  - While `"active"` at epoch `E`, repeating `register` requires `expected_epoch: E` and the same `service_config_hash`; changing `service_config_hash` without retiring first MUST fail with `409 conflict`.
- **Idempotency & `historical_replay`:**
  - Fenced `service_fence_retire`, `register`, `send`, and `reply` cache their response keyed by `(principal, actor, op, request_id)` with `payload_hash` and guard epochs `{agent_id: epoch}`.
  - Replaying the exact same request (same `payload_hash`) returns the cached response; if any guarded agent's current fence epoch has since advanced beyond the recorded guard epoch, the response MUST include `"historical_replay": true`.
  - Reusing the same `(principal, actor, op, request_id)` with a different payload (`payload_hash` mismatch) MUST fail with `409 conflict`.
  - Active-generation replay records MUST NEVER be evicted by time or LRU while any guarded fence remains at that epoch.
- **Epoch Enforcement on Data Ops:**
  - Fenced `send` requires `expected_sender_epoch` (when sender is fenced) and `expected_recipient_epoch` + exact agent ID `target` (when target is fenced), plus `request_id`.
  - Fenced `reply` requires `expected_sender_epoch` (when sender is fenced) and `request_id`; also rejects with `409 conflict` if the original sender is fenced and its epoch has changed.
  - Fenced `poll` and `ack` require `expected_epoch`; fenced `poll_device` uses `service_epochs`; fenced `heartbeat` uses per-entry `epoch`; fenced `leave` requires `expected_epoch`.
  - Human chat (`chat_open`, `chat_send`) MUST refuse fenced services with `409 conflict`.

### 4.8 Browser and Human Chat Bridge Operations

Available to gateway-authenticated browser readers granted chat access (`BUS_CHAT_READERS` or v1.1 native identity policy) via `POST /v1` (with `web1.` bearer + gateway headers) or `POST /_bus/chat` (gateway headers only, no `Authorization`/`Cookie`). Unexpected fields outside the operation's exact allowed key set MUST fail with `400 invalid_request`.

- **`chat_open`** (allowed keys: `bus`, `agent`):
  - Opens or returns the unique `(identity, bus, agent)` conversation (`hc_<32hex>`). Fails `404 not_found` if `bus` is not chat-permitted or `agent` is not a member of `bus`; fails `409 conflict` if `agent` is fenced.
  - Response: `{"ok": true, "chat": <ChatSummary>}` where `ChatSummary` is `{"id": "hc_...", "bus": "...", "agent": {"id", "name", "kind", "user", "device", "device_id", "status"}, "created_at": <float>, "updated_at": <float>, "unread": <int>, "can_send": <bool>}`.
- **`chat_list`** (allowed keys: none):
  - Lists the identity's visible chats ordered by `updated_at DESC, id ASC`.
  - Response: `{"ok": true, "chats": [<ChatSummary>, ...]}`.
- **`chat_send`** (allowed keys: `chat`, `request_id`, `message`):
  - `request_id` MUST be a canonical UUID (`400 invalid_request` otherwise).
  - Enqueues a `"user"` message (`hm_<32hex>`) with monotonically increasing `seq` (`1, 2, ...`) into the shared `outbound_queue` for the chat's agent, and marks it seen by `sender_reader`.
  - Deduplication: repeating `(identity, request_id)` with the same `chat` and `message` returns `{"ok": true, "chat": "hc_...", "message": <ChatMessage>, "deduplicated": true}` without enqueuing again. Reusing `(identity, request_id)` with a different `chat` or `message` MUST fail with `409 conflict`.
  - Response: `{"ok": true, "chat": "hc_...", "message": {"id": "hm_...", "seq": <int>, "role": "user", "content": "...", "created_at": <float>, "status": "accepted", "request_id": "<uuid>"}, "deduplicated": <bool>}`.
- **`chat_messages`** (allowed keys: `chat`, `after`, `limit`; v1.1 adds `wait_ms`):
  - `after` (int `>= 0`, default `0`), `limit` (int `1..100`, default `100`).
  - Returns messages with `seq > after` in ascending `seq` order, capping the encoded `{"ok": true, ...}` JSON response to `MAX_CHAT_PAGE_BYTES` (512 KiB). Sets `has_more` and `next_after` accurately and records returned `seq` values as seen by the requesting reader.
  - Response: `{"ok": true, "chat": <ChatSummary>, "messages": [<ChatMessage>, ...], "has_more": <bool>, "next_after": <int>}`.
- **`chat_read`** (allowed keys: `chat`, `through`):
  - Advances `read_seq = max(read_seq, through)` where `0 <= through < next_seq`.
  - Every message with `read_seq < seq <= through` MUST have been previously observed by this reader via `chat_messages` or `chat_send`; otherwise MUST fail with `409 conflict`.
  - Response: `{"ok": true, "unread": <int>}`.

---

## 5. Client Compatibility Profiles

Conforming v1 brokers MUST remain wire-compatible with three deployed client families:

1. **COM8 CLI & Outbound Worker (0.6.x / 0.7.x):**
   - Sends `POST /v1` with `Content-Type: application/json`, `Authorization: Bearer <token>`, 12 s timeout, `NoRedirect`, 2 MiB response read cap, 64 KiB error read cap.
   - Polls up to 128 agents per `poll_device`, expects `messages` list and `lease_seconds`, tracks local receipts by `(hub, id)`, and checks `server_id` preservation across `redeem`, `register`, and `snapshot` (used by `com8 bus rehome`).
2. **Direct `/v1` Service Clients (TypeScript engines):**
   - Sends `Accept: application/json`, `Content-Type: application/json`, `Authorization: Bearer <token>`.
   - Uses `register` (`kind: "service"`, `session_key: "service:<uuid>"`, `status: "queueable"`), `heartbeat`, `send` (passing an optional `request_id` even on unfenced sends — servers MUST accept it cleanly), `poll`, `reply` (with `request_id`), `ack`, and `leave`.
   - Parses `id` (`m_...`), `conversation_id` (`c_...`), `in_reply_to`, `correlation_version: 1`, `conversation_expires_at`, and maps 4xx `{ok: false, error, code}` refusals.
3. **Chat Bridge / OpenWebUI Pipe Clients:**
   - Calls `chat_open`, `chat_send` (deterministic UUIDv5 `request_id`), and `chat_messages` (`after`, `limit: 20`) through `/_bus/chat`.
   - Validates `chat.id`, `chat.bus`, `chat.agent.id`, `chat.can_send === true`, `message.seq >= 1`, monotonic `next_after >= after`, and matches replies where `role == "assistant"` and `in_reply_to == user_message_id`.

---

## 6. Additive Protocol v1.1 Extensions

Protocol v1.1 is strictly additive and backwards-compatible with v1.0 clients. A v1.1 server:

1. **Version Header:** Advertises `X-Bus-Protocol: 1.1` on `POST /v1` (and `/_bus/chat`) responses.
2. **Long-Poll (`wait_ms`):** `poll_device` and `chat_messages` MAY accept an optional integer `wait_ms` (`0 <= wait_ms <= 25000`, default `0`). When `wait_ms > 0` and no messages are immediately available, the server waits up to `wait_ms` milliseconds and wakes promptly when a message arrives for any requested target or chat.
3. **Per-Target Batching (`max_per_target`):** `poll_device` MAY accept an optional integer `max_per_target` (`1 <= max_per_target <= 16`, default `1`). Default `1` preserves strict v1.0 single-in-flight FIFO head-of-line behavior.
4. **Encoded Response Cap & Detail Sanitization:**
   - `poll_device` MUST measure encoded JSON byte length (with ASCII escaping) before leasing each message and stop cleanly below `CLIENT_RESPONSE_CAP` (e.g. `<= 1.8 MiB`), leaving unleased messages in `accepted` state for subsequent polls rather than returning an oversized response that clients reject.
   - `ack` MAY sanitize ASCII control characters in `detail` (e.g. replacing CR/LF/TAB with space and stripping other `< 0x20` / `0x7F` bytes) instead of returning `400 invalid_request`.
5. **Overlapping Credential Rotation (`rotate`):** Enrolled devices MAY call `{"op": "rotate", "grace_seconds": 0..86400, "ttl_seconds": <optional 60..31536000>}` to issue a replacement bearer token while keeping the prior token valid until `previous_expires_at` (or immediately revoking it when `grace_seconds == 0`).
6. **Reserved Envelope Fields:** Clients MUST ignore unknown top-level fields on message envelopes (such as future `sig` and `enc` fields for message signing and end-to-end encryption).

---

## 7. Conformance Test Hooks

Test hooks MUST NEVER be enabled in production. When running `scripts/bus-conformance.py --clock-url <URL>`, the test harness exposes a loopback-only HTTP control endpoint implementing:

| Method & Path | Request Body | Response (`200`) | Semantics |
| --- | --- | --- | --- |
| `GET /now` | *(none)* | `{"now": <float>}` | Current broker clock in Unix epoch seconds. |
| `POST /advance` | `{"seconds": <number >= 0>}` | `{"now": <float>}` | Monotonically advances the broker's clock by `seconds` (time never moves backwards). |
| `POST /restart` *(optional)* | `{}` | `{"restarted": true}` | Rebuilds/restarts the broker from durable storage while preserving its state directory/database. Return `404` if unsupported. |

For servers whose restart is managed externally, `scripts/bus-conformance.py` also supports two-phase persistence verification via `--seed-out <manifest.json>` before restart and `--seed-in <manifest.json>` after restart.

### Running the Reference Conformance Suite

```sh
# Start the reference broker with the test-clock wrapper
python3 scripts/bus-test-clock.py --ready-file /tmp/bus-ready.json &
# Read url, admin_token, clock_url from /tmp/bus-ready.json, then run:
python3 scripts/bus-conformance.py --url "$URL" --admin-token "$ADMIN_TOKEN" --clock-url "$CLOCK_URL"
```

Run with `--strict` to treat any known-defect (`XFAIL`) checks as ordinary failures, `--gateway-secret <secret>` to enable gateway/browser/chat checks, and `--extra <module.py>` to load implementation-specific private conformance checks.
