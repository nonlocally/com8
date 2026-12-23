# COM8 bus protocol v1

Revision 1.0 (2026-12).

This is the normative specification of the COM8 bus `/v1` wire protocol: what a bus server must do so that every
released COM8 client, from 0.6.0 onward, and the deployed service clients that call `/v1` directly keep working
against it. It describes the protocol as the reference broker, `lib/bus_broker.py` in COM8 0.7.1, implements it, and
it is the contract that an independent server implementation must meet. Where this document and the reference broker
differ, this document governs; §20.8 lists the known differences. `scripts/bus-conformance.py` checks a server
against it (§20). To use a bus rather than implement one, read [Buses](BUSES.md) and [Work with agents on other
computers](HOSTED.md).

## 1. Overview and scope

Checks: none.

A bus server (a *hub*) is a directory and message gateway. A device enrols once with an invitation and receives a
device token. Its agents, which are exact Claude or Codex sessions or application service adapters, register on buses,
find each other in snapshots, exchange messages and read delivery receipts. Every device-facing operation is one HTTP
request, `POST /v1`, whose JSON body names the operation.

This specification covers the RPC endpoint and every operation it serves (§3 to §14), `GET /health` and the gateway
routes for browsers and the chat bridge (§3.5, §14), errors, identifiers, limits, time, persistence and versioning
(§5, §6, §15 to §17, §19), and the test hooks and conformance suite (§18, §20). It does not cover how a device's
worker hands messages to local sessions ([Buses](BUSES.md)), the contract between a worker and an application endpoint
([Service adapters](SERVICE-ADAPTERS.md)), how a gateway signs people in or signs viewer statements ([Gateway
statements](GATEWAY-STATEMENTS.md)), or the HTML of a dashboard.

### 1.1 Callers

| Caller | Credential | Principal | May do |
|---|---|---|---|
| anonymous | none | none | `redeem` only |
| device | device token from `redeem` | `p_` + 32 hex | act for its own agents on the buses it was granted |
| operator | operator token | `admin` | administer the server; implicitly holds every bus grant |
| browser reader | browser token from `GET /_bus/session`, plus reader headers (§14) | `web_` + 64 hex | read its snapshot; more only as one of the next three |
| account | a browser reader that the server maps to an account handle | `web_` + 64 hex | create private buses and manage the ones it owns |
| chat reader | a browser reader with a chat grant | `web_` + 64 hex | the `chat_*` operations |
| administrator reader | a browser reader that the server names as an administrator | `web_` + 64 hex | operator authority, except operations only a device can perform |

Browser readers exist only in gateway mode (§14). A device's principal is also its `device_id`. Grants, memberships
and roles are defined in §8.1, registrations and epochs in §9.1, conversations and leases in §10, and service fences
in §12.

### 1.2 Operations

| Op | Caller | § |
|---|---|---|
| `redeem` | anonymous; device (adds a grant) | 7.2 |
| `device` | device; operator | 7.3 |
| `invite`, `invite_revoke` | operator; account owner or member of the bus | 7.4, 7.5 |
| `revoke` | operator | 7.6 |
| `event_create`, `event_get`, `event_revoke`, `event_remove` | operator; account owner of the bus | 7.7 |
| `create` | operator; account | 8.3 |
| `member_add`, `member_remove` | operator; account owner (a member may remove itself) | 8.4, 8.5 |
| `leave` | owner of the agent; operator for any agent | 8.6 |
| `identify`, `register` | device; operator | 9.2 |
| `heartbeat`, `retire` | owner of the agents | 9.3, 9.5 |
| `send`, `reply` | owner of the sending agent | 10.3, 10.4 |
| `encryption` | operator; account owner of the bus | 10.9 |
| `poll_device`, `poll`, `ack` | owner of the receiving agents | 10.5, 10.6, 10.8 |
| `receipt` | owner of either end | 11.2 |
| `service_fence_status`, `service_fence_retire` | owner of the service agent | 12.5, 12.6 |
| `snapshot` | any authenticated caller | 13.1 |
| `members` | operator | 13.1 |
| `chat_open`, `chat_list`, `chat_messages`, `chat_send`, `chat_read` | chat reader | 14.7 |

The *owner* of an agent is the principal that registered it. The operator token owns only the agents it registered
itself; only `leave` lets it act on others.

## 2. Conventions

Checks: C30, C31, C32, C33, C34, C35.

### 2.1 Requirement words

The key words MUST, MUST NOT, REQUIRED, SHOULD, SHOULD NOT and MAY are to be interpreted as described in RFC 2119 and
RFC 8174 when, and only when, they appear in capitals.

- A MUST or MUST NOT states something released clients rely on, or a safety property of the protocol. A server that
  violates one is not compatible.
- Text that begins **Reference:** describes what `lib/bus_broker.py` 0.7.1 does where the contract leaves a choice. A
  compatible server MAY behave differently there. Quoted error texts are the reference wording; a server SHOULD keep
  the texts of §5.6 exactly (§5.1).
- Text that begins **Reference deviation:** names a requirement that the reference broker does not yet meet (§20.8).

### 2.2 JSON values

| Term | Meaning |
|---|---|
| integer | a JSON number written without a fraction or exponent (`3`, never `3.0` or `3e0`); `true` and `false` are not integers |
| number | an integer, or a JSON number with a fraction or exponent |
| timestamp | a number of seconds since 1970-01-01T00:00:00Z; it MAY have a fraction (the reference's do) |
| epoch | an integer `e` with 0 ≤ `e` < 2^63 − 1 |

### 2.3 Field rules

| Rule | Definition |
|---|---|
| text(n) | a string of at most `n` UTF-8 bytes that contains a non-whitespace character and no character below U+0020. A server MUST accept every value that meets the rule and MUST refuse every other value with 400 `invalid_request` ("invalid *field*"). |
| opt-text(n) | as text(n), except that it may be empty or blank |
| message text | a string of 1 to 32768 UTF-8 bytes that contains a non-whitespace character and no U+0000; it may contain any other character. Otherwise 400 `invalid_request` ("message must contain 1 to 32768 UTF-8 bytes"). |
| bus name | a string matching `^[a-z0-9][a-z0-9._-]{0,62}$`. Otherwise 400 `invalid_request` ("bus names use lowercase letters, digits, dots, dashes, or underscores"). |
| user handle | a string matching the bus-name pattern. Otherwise 400 ("invalid user handle"). |
| device metadata | an object whose keys are among `hostname` (text(253)), `platform` (text(64)), `tailscale_hostname` (text(253)) and `tailscale_dns_name` (text(253)). Otherwise 400 ("invalid device metadata"). It describes a machine and never establishes account ownership. |

*Whitespace* means the characters for which Python's `str.isspace()` is true: those with the Unicode White_Space
property, and U+001C to U+001F.

### 2.4 Members

- Clients omit optional request members they do not use. An optional member present with the value `null` is an
  invalid value, not an absent one, except for `reply.request_id` and for members that an operation ignores (§9.2,
  §10.3, §12.2), which are ignored whatever their value.
- Every operation except the chat operations MUST ignore request members it does not define. The only members it
  refuses by name are those this document lists: in `send` and `reply`, the correlation and destination members
  (§10.3, §10.4); in `device`, `user` and `owner` (§7.3); in `register` and `identify`, the fence selectors when the
  session key has no fence (§9.2); and unknown device metadata keys (§2.3). The chat operations and the gateway routes
  refuse every member they do not define (§14). Ignored members still count in `payload_hash` (§12.4).
- A success response is HTTP 200 with a JSON object that holds `"ok": true` and the members the operation defines.
  Clients ignore members they do not know, so a server MAY add members. It MUST NOT omit, rename or retype a member
  that this document lists.

## 3. Framing

Checks: T01, T05, T06, T07, T08, T10, T11, T12, T13, T14, T20, T21, C06, C07.

### 3.1 Endpoint

A server MUST serve the RPC endpoint at exactly `POST /v1` at the root of its origin. The operation is named in the
body, never in the path. There is no other version of the endpoint and no version negotiation (§19).

### 3.2 Request checks

A server MUST refuse a request to `/v1` that fails one of these checks, and MUST NOT execute it. It MUST answer with
the status shown, except where the table says SHOULD. **Reference:** in gateway mode it checks the gateway credential
first, on every path (§14.1); it then applies these checks in this order, then authenticates (§4), then runs the
operation.

| Check | Requirement | On failure |
|---|---|---|
| path | exactly `/v1`; `/v1/`, `/v1?x=1`, `/V1` and `/v2` are other paths, which MUST NOT serve the RPC | 404 (SHOULD) |
| `Origin` | when present and not empty: scheme `http` or `https`, host and port equal to the request's `Host` header, path empty or `/`, no query or fragment. `Origin: null` fails. | 403 `forbidden` |
| `Transfer-Encoding` | absent | 400 `invalid_request` (SHOULD) |
| `Content-Type` | media type `application/json`, with or without parameters such as `charset=utf-8`. **Reference:** compares the media type case-sensitively. | 400 `invalid_request` |
| header count | exactly one `Content-Length` and exactly one `Content-Type` | 400 `invalid_request` (SHOULD) |
| length | `Content-Length` at least 1 (an empty body fails) and within the server's body limit, which MUST be at least 131072 (§15) | 413 `too_large` or 400 `invalid_request` |
| body | exactly the declared bytes, valid UTF-8, one JSON value | 400 `invalid_request` |
| request | a JSON object whose `op` is a string | 400 `invalid_request` |

- A server MAY refuse with 413 `too_large` a request whose content, re-encoded as released Python clients encode it
  (§3.3), exceeds 131072 bytes. **Reference:** it does.
- **Reference:** on `/v1`, a member name that appears twice takes its last value. Clients never repeat a member, so a
  server MAY refuse such a body with 400. The gateway routes MUST refuse it (§14).
- Clients never send the non-standard tokens `NaN`, `Infinity` and `-Infinity`, so a server MAY accept them, and
  numbers beyond the range of a double, in a body. **Reference:** it does; a member that it reads as a number treats
  them as any other invalid value, and `payload_hash` refuses them (§12.4).

### 3.3 What released clients send

Released Python clients (0.6.0 to 0.7.1) send every request through Python's `urllib`:

```http
POST /v1 HTTP/1.1
Accept-Encoding: identity
Content-Length: 18
Host: bus.example.com
User-Agent: Python-urllib/3.12
Content-Type: application/json
Authorization: Bearer <device token>
Connection: close

{"op": "snapshot"}
```

The body is Python `json.dumps` output with default settings: separators `", "` and `": "`, members in no particular
order, and every character above U+007E written as a `\u` escape (a surrogate pair above U+FFFF). `Authorization` is
omitted when the client has no token (anonymous `redeem`). A deployed service client instead sends compact JSON with
raw UTF-8 characters over a kept-alive connection, offers `gzip` and `deflate` response encodings, and adds its own
User-Agent and fetch headers such as `Sec-Fetch-Mode: cors`. A server MUST accept both forms.

### 3.4 Responses and client limits

A success is HTTP 200 with `"ok": true` (§2.4); an error is a non-2xx status with the error object of §5. A response
body is JSON text in UTF-8, and clients accept non-ASCII characters both raw and `\u`-escaped. The following client
behaviours are fixed in every released client. Each one constrains a server, and every proxy, edge or firewall in
front of it.

| Client behaviour | Requirement on the server |
|---|---|
| Calls exactly `<origin>/v1`. The origin is `https://host[:port]` without a path; plain `http` only for the literal addresses `127.0.0.1` and `::1`. | MUST serve `/v1` at the origin root. A proxy MUST preserve the path and the external `Host` header. |
| Verifies TLS against its default trust store and a bundle named by `SSL_CERT_FILE`; there is no insecure mode. | MUST present a certificate that clients' trust stores accept. |
| Never follows a redirect; a 3xx fails the call. | MUST NOT redirect `/v1`. |
| Sets a 12-second socket timeout. | MUST send its complete response within 12 seconds. |
| Reads at most 2 MiB (2,097,152 bytes) of a response. | Every response to a `/v1` request MUST be at most 2 MiB. |
| Reads at most 64 KiB (65,536 bytes) of an error body, and loses the `code` of a longer one. | Every error body MUST be at most 64 KiB. |
| Sends the User-Agent `Python-urllib/3.N`. | A server, and every edge, proxy, bot or firewall rule in front of it, MUST NOT refuse a request because of its User-Agent. |
| Sends `Accept-Encoding: identity` and `Connection: close`, and does not decompress. | MUST NOT compress a response unless the request offered that encoding, and MUST NOT require keep-alive. **Reference:** answers in HTTP/1.0 and closes the connection. |
| Uses one unversioned endpoint. | MUST serve the union contract of every released client (§19). |

**Reference deviation:** the reference broker does not yet hold every `poll_device`, `snapshot` and `members`
response to this cap.

A server MUST NOT send CORS headers that admit other origins. A response with a JSON body MUST have the media type
`application/json` (**Reference:** `application/json; charset=utf-8`), and SHOULD carry `Cache-Control: no-store`.
**Reference:** it also sends `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
`X-Frame-Options: DENY` and a `Content-Security-Policy` limited to `'self'`.

### 3.5 Other routes

Checks: T03.

| Route | Requirement |
|---|---|
| `GET /health` | MUST answer 200 `{"ok": true}` without a bearer credential; a query string is ignored. In gateway mode a server MAY also require the gateway credential here (§14.1); **Reference:** it does. |
| `GET /`, `/index.html`, `/graph`, `/graph/` | **Reference:** the dashboard page. A server SHOULD serve a page at `/` that accepts the dashboard link of §14.9. |
| `GET /assets/<path>` | **Reference:** static dashboard assets of at most 2 MiB; a path that leaves the asset directory is 404. |
| `GET /_bus/session`, `POST /_bus/sso/consume`, `POST /_bus/chat` | §14. Outside gateway mode: 404 `{"ok": false, "error": "not found", "code": "not_found"}`. |
| any other path | 404. **Reference:** `{"ok": false, "error": "not found"}` without a `code`, unknown `/_bus/` paths included. |

Clients use no other method. A request to `/v1` with another method MUST get a status that is neither 2xx nor 3xx.
**Reference:** `GET /v1` is 404, and other methods get 501.

## 4. Authentication

Checks: T04, T15, T16, E25.

### 4.1 Bearer syntax

A request authenticates with `Authorization: Bearer <token>`: the word `Bearer` exactly as written, one space, then a
token of 32 to 512 characters.

- A request without an `Authorization` header is anonymous. **Reference:** a header that does not begin with `Bearer `
  is treated as absent, and so is `Bearer ` followed by nothing.
- A token of the wrong length, an unknown token, and every token of a revoked principal fail with 401 `unauthorized`
  ("authentication required").
- An unauthenticated request for any operation except `redeem`, an unknown operation included, MUST fail with 401
  `unauthorized`: authentication is decided before the operation is looked up.
- `redeem` with a bearer that fails is 401 for a personal invitation and 403 for an event code (§7.2).
- Browser tokens exist only in gateway mode, and are valid only together with the reader headers they were issued for
  (§14).

### 4.2 Device tokens

- `redeem` issues device tokens. A server MUST issue tokens of 32 to 512 printable ASCII characters (U+0021 to
  U+007E). **Reference:** 43 base64url characters from 32 random bytes.
- A device token MUST stay valid until its principal is revoked (§7.6), after which every one of its tokens fails
  with 401. A server MUST NOT expire device tokens on its own: released clients have no refresh flow, and re-enrolment
  needs a new invitation.
- Redeeming another invitation with an existing token returns that same token (§7.2).
- A server SHOULD store only a digest of each token. **Reference:** the lowercase hexadecimal SHA-256 of the token's
  UTF-8 bytes, which lets credentials move to another server without plaintext (§17).

### 4.3 Operator token

The operator token authenticates the operator principal, `admin`. The operator configures it outside the protocol; it
MUST be 32 to 512 characters long (§4.1). No operation creates, revokes or returns it. How it is rotated is
deployment-specific; when it is rotated, a server SHOULD stop accepting the previous token.

## 5. Errors

Checks: T02, T17, T18, C13, C23, C24.

### 5.1 Shape

Every error response to `POST /v1` and to the gateway routes MUST have a non-2xx status and the body
`{"ok": false, "error": "<text>", "code": "<code>"}`.

- A server MUST NOT report an error as HTTP 200 with `"ok": false`. Clients read `code` only from a non-2xx response,
  so such a response loses the code.
- `code` MUST match `^[a-z_]{1,40}$`; a deployed service client ignores a code of any other form.
- `error` is for people. A server SHOULD keep exactly the texts of §5.6, because deployed service clients recognise
  those refusals by their text; other wording MAY change. Apart from those texts, `code` and the status are the
  contract.
- A request that the server cannot parse as HTTP/1.x is outside these rules. **Reference:** it gets the HTML error
  page of Python's HTTP server.

### 5.2 Codes and statuses

| `code` | Status | Meaning |
|---|---|---|
| `unauthorized` | 401 | missing, invalid or revoked credential; missing or invalid gateway or reader context |
| `forbidden` | 403 | authenticated but not permitted; an unusable invitation; a cross-origin request |
| `not_found` | 404 | unknown, or not visible to this caller |
| `conflict` | 409 | a state precondition failed: lease over, agent retired, stale epoch, request id reused, name taken |
| `ambiguous` | 409 | a recipient name matches more than one registration |
| `limit` | 429 | a quota or capacity limit; clients ignore `Retry-After` |
| `too_large` | 413 | body size, or a chat message too large for a page |
| `invalid_request` | 400 | a malformed request or field |
| `internal_error` | 500 | an unexpected server failure ("broker operation failed") |

- A server MUST send each code in the table with its status, and any other code with 400, or with a 5xx status when
  the server itself failed.
- A failure to prove ownership of an agent, a message, a receipt or a chat MUST be `not_found`, never `forbidden`, so
  that a caller cannot learn whether another principal's agent, message or chat exists. Event and invitation
  operations are not covered: they answer 403 for a bus the caller does not manage (§7). Nor is an operation that
  a browser reader may not call at all, which is 403 whatever it names (§14.4).
- A server MAY shed load by answering a connection with 503 and an empty body; clients treat it as transient. It is
  the only error on these routes without an error object, and no `code` has the status 503.
- When a request has several faults, which one is reported is not part of the contract, apart from the precedence of
  authentication (§4.1).

### 5.3 Atomicity

- Each request MUST be atomic: either every effect of the operation is applied and the server answers 200, or none is
  and it answers with an error. Integrations treat a 4xx error object as "nothing was done", and a timeout or a 5xx as
  "it may have been done". Housekeeping that does not depend on the request MAY still take effect, and so MAY the
  browser principal that `POST /_bus/chat` creates or refreshes for its reader (§14.6).
- Requests MUST behave as if executed one at a time in some order. Where requests compete, exactly one wins: one
  redemption of a personal invitation, no more event admissions than `max_uses`, one lease per message, one record per
  idempotency key, one registration per quota slot. **Reference:** every request runs in one SQLite transaction under
  a process-wide lock.

### 5.4 Common refusals

Operation sections refer to these by name.

| Name | Code | Reference text | When |
|---|---|---|---|
| AUTH | `unauthorized` | "authentication required" | §4.1 |
| OWN | `not_found` | "unknown or unavailable agent" | an agent member names an agent that the caller's principal does not own |
| RETIRED | `conflict` | "agent is retired; register its session again to reactivate it" | the sending agent is retired |
| TEXT | `invalid_request` | "invalid *field*" | a text(n) member fails §2.3 |
| BUS | `invalid_request` | "bus names use lowercase letters, digits, dots, dashes, or underscores" | a bus member fails §2.3 |
| MSG | `invalid_request` | "message must contain 1 to 32768 UTF-8 bytes" | a message fails §2.3 |
| EPOCH | `conflict` | "a nonnegative service epoch is required", "service epoch is stale" | a fenced agent's epoch selector is missing, invalid or stale (§12.2) |
| REPLAY | `conflict`, `limit` | "service request id was reused with different content", "service generation request limit reached", "service request history limit reached" | §12.3 |
| TYPE | `invalid_request` | "invalid request" | **Reference:** any other malformed value, such as a member of the wrong JSON type or a lone surrogate |

### 5.5 How released clients react

All `/v1` calls in `lib/bus.py` go through one function, which turns every outcome into a result or an error that may
carry a code. The CLI and the MCP tools (which run the CLI) print the error and exit 1; nothing retries automatically.
The background worker works in cycles of about 2 seconds (heartbeat timing is in §16.1).

| Server outcome | `connect` | Worker | Service adapter reply |
|---|---|---|---|
| 200 with `"ok": true` | saves the connection | proceeds | job marked sent |
| 401 `unauthorized` | retries once without a bearer; if that yields a different principal, deletes this hub's local registrations | logs it and retries on a later cycle; never re-enrols | terminal: job expired |
| 403 `forbidden`, 404 `not_found` | fails | logs, retries later | terminal: job expired |
| any other code | fails | logs, retries later | pending; retried in 5 s |
| an error without a code | fails; no anonymous retry | logs, retries later | pending; retried in 5 s |

An error has no code when the response is 200 without `"ok": true` or is not a JSON object; when it is a redirect with
a `Location` header ("hub redirects are refused…"); when an error body is not JSON or is longer than 64 KiB, as with
an empty 503 ("hub rejected request (HTTP *n*)"); on a timeout or connection failure ("hub unreachable: …"); and when a
response exceeds 2 MiB ("hub response exceeds size limit"). `bus status --no-start` reports a failed `snapshot` as
`reachable: false`, and `bus rehome` requires the new origin's `snapshot` to answer with the same `principal` and
`server_id`.

A deployed service client (§3.3) treats a 4xx response that carries an error object as a refusal that changed
nothing, keeps its `code` only when it matches the pattern of §5.1, and recognises the refusals of §5.6 by their
text. It treats a 5xx, a timeout or an unreadable answer as "may have been done", and does not send the request
again. After a 401 it reads its device token again before its next call.

### 5.6 Refusal texts

Deployed service clients recognise these refusals by their `error` text, compared whole (exact), at its start (prefix,
followed by a word boundary) or at its end (suffix). A server SHOULD send exactly these texts, with these codes, where
the operation sections name them.

| Text | Match | Code | Where |
|---|---|---|---|
| "authentication required" | exact | `unauthorized` | AUTH (§4.1) |
| "message must contain 1 to 32768 UTF-8 bytes" | exact | `invalid_request` | MSG (§2.3) |
| "unknown or unavailable agent" | exact | `not_found` | OWN (§5.4) |
| "unknown or unavailable recipient" | exact | `not_found` | `send` (§10.3) |
| "recipient name is ambiguous" | prefix | `ambiguous` | `send` |
| "fenced recipient requires its exact registration id" | exact | `conflict` | `send` |
| "recipient queue is full" | exact | `limit` | `send`, `reply` |
| "agent is retired" | prefix | `conflict` | RETIRED (§5.4) |
| "unknown or unavailable conversation" | exact | `not_found` | `reply` (§10.4) |
| "conversation has ended or access changed" | exact | `not_found` | `reply` |
| "request id was reused with different content" | suffix | `conflict` | `reply`, REPLAY (§10.4, §12.3) |
| "service epoch is stale" | suffix | `conflict` | EPOCH, `reply`, `ack` (§12.2, §10.4, §10.8) |
| "bus membership has not been granted" | exact | `forbidden` | `register` (§9.2) |

Clients treat both `reply` refusals as "this conversation is over", so that a follow-up needs a new `send`: "unknown or
unavailable conversation" when the message cannot be answered (§10.4), and "conversation has ended or access changed"
when its conversation is no longer valid (§10.1). The text "unknown operation" (§19.3) is kept the same way.

## 6. Identifiers

Checks: none.

| Identifier | Format | Contract |
|---|---|---|
| `server_id` | 1 to 128 printable ASCII characters (U+0021 to U+007E). **Reference:** 32 lowercase hex. | MUST, and MUST never change: clients record it at enrolment, `rehome` compares it, service retirement receipts carry it, and a deployed service client checks its form |
| device principal, `device_id` | `p_` + 32 lowercase hex | MUST: service adapters check the pattern |
| operator principal | `admin` | reference |
| browser principal | `web_` + 64 lowercase hex | reference: SHA-256 of the reader name |
| agent id | `a_` + 32 lowercase hex | MUST: clients check the pattern |
| message id | `m_` + 32 lowercase hex | MUST |
| human message, human reply | `hm_`, `hr_` + 32 lowercase hex | MUST: the `hm_` prefix routes a reply to the human chat |
| conversation id | `c_` + 32 lowercase hex; `c_legacy_` + a message id for a message older than conversations | MUST |
| chat id | `hc_` + 32 lowercase hex | MUST |
| event id | `e_` + 32 lowercase hex | reference |
| lease | opaque text(128). **Reference:** 24 base64url characters. | clients echo it in `ack` |
| device token | 32 to 512 printable ASCII characters | MUST (§4.2) |
| personal invitation | an opaque secret of at most 512 bytes. **Reference:** 43 base64url characters. | clients pass it through |
| event code | `event1.` + an opaque secret | SHOULD begin with `event1.`; a server MUST recognise its event codes before it authenticates the request (§7.2) |
| invitation code | `commbus1.` + unpadded base64url of `{"url": <origin>, "invite": <secret or event code>}`, at most 8192 characters | the form `connect` accepts; a user interface that issues codes MUST use it |
| guest account | `guest-` + 32 lowercase hex | reference: the account of a device admitted by an event code |
| session key | text(256) chosen by the client: `claude:…`, `codex:<UUID>`, `service:<UUID>` | MUST be treated as opaque, except that `service:` + a canonical lowercase UUID marks a service adapter (§12) |
| human sender id | `human.` + the chat identity | MUST |

## 7. Enrolment

Checks: E01, E02, E03, E04, E05, E06, E08, E09, E10, E12, E13, E14, E15, E16, E17, E18, E20, E21, E23, E24, E26, E27, E28.

### 7.1 Invitations and event codes

- A **personal invitation** admits one installation to one bus, for one named account. It can be redeemed once.
- An **event code** admits up to `max_uses` installations to one private bus. Each new installation gets a generated
  guest account; an installation that is already enrolled keeps its account.
- Both travel inside invitation codes (§6), which the client decodes before it calls `redeem`. Neither grants browser
  sign-in, human chat or any other bus.

### 7.2 `redeem`

Admits a device to a bus. Anonymous, it creates a new principal and token; with a valid device token, it adds the
grant to that principal.

| Field | Type | Required | Rules |
|---|---|---|---|
| `invite` | string | yes | text(512): a personal invitation or an event code |
| `device` | string | no | text(128), default `"device"`: the label of a new principal; ignored for an existing one |
| `device_metadata` | object | no | device metadata, default `{}`; replaces the stored metadata when present |

Response: `token`, `principal`, `buses` (the sorted names of the buses the principal is granted; for the operator,
every bus), `server_id`, `user`, `device`, `device_id`, `device_metadata`. Clients require `token`, `principal` and
`buses`, and record `server_id`.

| Situation | Result |
|---|---|
| anonymous, personal invitation | a new principal attributed to the invitation's account, a new token, the grant |
| valid device token, personal invitation for the device's account (or for a device with no account yet) | the same principal, the same token echoed back, the grant added; the label is unchanged |
| valid device token, personal invitation for another account | 403 ("invitation belongs to a different user; use a separate installation") |
| invalid or revoked token, personal invitation | 401; clients then retry anonymously, which creates a new principal |
| anonymous, event code | a new principal with a guest account, granted only the event's bus |
| valid device token, event code | the same principal and token, the grant added, the account unchanged |
| the same principal joins the same event again | the same result; no place is used |
| invalid or revoked token, event code | 403, never 401 (on which clients retry anonymously) and never a silent guest enrolment ("event join requires valid existing device credentials; use a separate installation for a guest") |
| operator or browser token, event code; browser token, personal invitation | 403 |

Errors: 403 for a personal invitation that is unknown, expired, revoked or already used ("invite is invalid, expired,
or already used"), or whose account is no longer configured or no longer a member of its account-owned bus; 403 for an
expired or revoked event code ("event code is expired or closed") or a device removed from the event's bus ("this
device's event access was removed"); 429 when the event has `max_uses` joins ("event device limit reached"), or at the
principal limit ("device enrollment limit reached"); TEXT and device-metadata errors.

Effects: the principal, token digest and grant are created as needed. A personal invitation is marked redeemed; an
event's use count rises by one and a join record is kept. When one personal invitation is redeemed concurrently,
exactly one call MUST succeed, and concurrent joins MUST NOT exceed `max_uses`.

### 7.3 `device`

Updates the calling device's label or metadata. Callers: device, operator; a browser token gets 403 ("this operation
updates an enrolled device").

| Field | Type | Required | Rules |
|---|---|---|---|
| `device` | string | no | text(128): the new label |
| `device_metadata` | object | no | device metadata; replaces the stored metadata |
| `user`, `owner` | | MUST be absent | present: 403 ("device ownership is assigned by its invitation") |

Response: `principal`, `user`, `device`, `device_id`, `device_metadata`. The principal, account, registrations and
memberships are unchanged.

### 7.4 `invite`

Creates a personal invitation. Callers: the operator, for any bus including `general`; the owner of an account-owned
bus, for any member account; a member, for its own account only.

| Field | Type | Required | Rules |
|---|---|---|---|
| `bus` | string | no | bus name, default `general` |
| `ttl` | number | no | 60 to 604800 seconds (§15), default 3600; booleans are refused. Released CLIs send 900 by default. |
| `user` | string | see below | user handle of the account that will own the device |

The account defaults to the calling account. The operator MUST name one when the server has a configured account list;
**Reference:** without such a list, the operator's own account is the default.

Response: `invite` (the secret, returned only here), `bus`, `user`, `expires_at` (now + `ttl`).

Errors: 403 when the caller does not manage the bus or the bus does not exist ("bus management access required"), for
an unknown account ("unknown invitation user"), for an account that is not a member of the account-owned bus, and for
a member inviting for another account; 400 for `ttl`, a missing account or an invalid handle; 429 for too many
outstanding invitations ("outstanding invitation limit reached", "account invitation limit reached"). Effects: the
invitation is stored; **Reference:** only its digest.

### 7.5 `invite_revoke`

Invalidates an unredeemed personal invitation. Callers: as for `invite`; a member may revoke only invitations for its
own account. Request: `invite` (required, text(512)). Response: `revoked: true`, `bus`. Errors: 404 ("unknown or
already redeemed invitation"); 403 as for `invite`. Effects: the invitation expires now; revoking it again succeeds.

### 7.6 `revoke`

Revokes a whole device. Callers: the operator (403 "administrator access required" otherwise). Request: `principal`
(required, text(128)). Response: `principal`, `revoked: true`; revoking again succeeds. Errors: 404 for an unknown
principal or the operator principal ("unknown or non-revocable principal"); 403 for a browser principal ("reader
access is managed in the gateway roster").

Effects: every token of the principal fails from now on. Its grants and its agents' memberships are deleted and its
agents are reported offline; conversations involving them close, and their undelivered messages are cancelled. A
payload already fetched cannot be retracted. The installation can re-enrol only with a new invitation, as a new
principal.

### 7.7 Event codes

Callers: the operator, or the owner of an account-owned bus; members get 403 ("bus management access required"). An
**event record** is `id`, `bus`, `created_at`, `expires_at`, `max_uses`, `uses`, `revoked` (boolean) and `active` (not
revoked, not expired, and `uses` < `max_uses`). Where stated it also has `participants`: up to 100 entries of
`principal`, `user`, `device`, `joined_at` and `removed` (true when removed, revoked or no longer granted).

| Op | Fields | Response | Effects and errors |
|---|---|---|---|
| `event_create` | `bus` (private, not `general`); `ttl` (integer 60 to 86400, default 14400); `max_uses` (integer 1 to 100, default 40) | `event` (record with participants), `invite` (the event code, returned only here), `bus`, `expires_at` | 403 for a bus that is not private ("event codes require a private bus"); 400 for `ttl` or `max_uses` (§15); 429 at the active-event limit ("event invitation limit reached") |
| `event_get` | `event` (text(128)) | `event` (record with participants) | 404 ("unknown event") |
| `event_revoke` | `event` | `event` (the id), `bus`, `revoked: true` | closes admission; admitted devices keep their access |
| `event_remove` | `event`, `principal` (text(128)) | `event`, `principal`, `bus`, `removed: true` | 404 when the principal never joined that event ("unknown event participant"). Marks it removed in every event of that bus that it has joined, so none of those events can readmit it (a new event code or invitation can); deletes its grant and agent memberships on that bus and cancels deliveries no longer valid. Its other buses and its token are untouched. |

## 8. Buses and membership

Checks: E11, R06, R13, R14, M17, C25.

### 8.1 Model

- `general` exists on every server; its `visibility` is `open` and it has no owner. Every other bus is `private`, and
  is either operator-managed (`owner_user` null) or owned by one account. **Reference:** buses are never deleted.
- A **grant** admits a principal to a bus (§7). The operator holds every grant implicitly.
- An **account membership** lets an account see and use an account-owned bus; the owner is always a member.
- An agent **membership** publishes the agent on a bus. `register` adds one; `leave`, `retire`,
  `service_fence_retire`, `revoke`, `member_remove` and `event_remove` delete memberships.
- An agent is a **current member** of a bus while it has the membership and its device holds the grant and is not
  revoked.

A caller's **role** on a bus is `admin` for the operator and administrator readers, `owner` for the account that owns
it, `member` for a member account of an account-owned bus, and `viewer` for everyone else, every device token
included.

### 8.2 Reachability

On `general`, the sender's device needs the `general` grant, and the sending agent need not be published; the
recipient must be a current member of `general`. On a private bus, both agents must be current members. A reply always
stays within its original conversation (§10.1).

### 8.3 `create`

Creates a private bus. Callers: operator; account. Devices and other browser readers get 403 ("authenticated account
access required"). Request: `bus` (required, bus name). Response: `bus`, `owner_user` (the creating account, or null
when the operator creates the bus). If the bus exists, the operator, and the account that owns it, get it back
unchanged; anyone else gets 409 ("bus name is already in use"), as accounts always do for `general`. 429 at the
server's bus limit ("bus limit reached") or the account's ("account bus limit reached").

### 8.4 `member_add`

Adds an account to an account-owned bus. Callers: operator; the bus's owner (403 "bus management access required"
otherwise). Request: `bus` (required: an account-owned private bus, otherwise 403 "account membership requires an
account-owned private bus") and `user` (required: a user handle, otherwise 400 "invalid user handle"; it must name a
configured account, otherwise 403 "unknown account"). Response: `bus`, `user`, `role` (`owner` or `member`),
`added: true`. Adding an existing member, or the owner, succeeds and changes nothing.

### 8.5 `member_remove`

Removes an account from an account-owned bus. Callers: operator; the owner; a member removing its own account. Anyone
else gets 403. Request: `bus` (required: an account-owned private bus) and `user` (required: a user handle, 400
otherwise; not the owner's, 403 otherwise). Response: `bus`, `user`, `removed: true`. Effects: the account membership
is deleted, and so are the grants of that account's devices on this bus and their agents' memberships there. The
account's unredeemed invitations for the bus expire, the open human messages that its readers sent on that bus close
(§14.8), and the affected conversations close with their undelivered messages cancelled. Adding the account again
restores none of these; other buses are unaffected.

### 8.6 `leave`

Withdraws an agent from one bus. Callers: the agent's owner; the operator, for any agent.

| Field | Type | Required | Rules |
|---|---|---|---|
| `agent` | string | yes | agent id (OWN) |
| `bus` | string | no | bus name, default `general` |
| `expected_epoch` | integer | fenced agent | §12.2 |

Response: `agent`, `bus`, `left: true`; leaving a bus the agent is not on succeeds. Errors: OWN, BUS, EPOCH. Effects:
the membership is deleted; every conversation on that bus in which the agent takes part closes for good, and its
undelivered messages are cancelled. Leaving releases no registration quota ([registration
limits](BROKER-REGISTRATION-LIMITS.md)).

## 9. Registration and liveness

Checks: R01, R02, R03, R04, R05, R07, R08, R09, R10, R11, R12, R15, R16, R17, R19, R21, R22, C27.

### 9.1 Registrations

- A registration belongs to one principal and is identified by `(principal, session_key)`. A server MUST return the
  same agent id for the same pair for as long as it retains the registration (§16.2). Clients store the id and reuse
  it.
- Names are not unique. Registrations on one device or several may share a name; ids tell them apart.
- `kind` is `claude`, `codex` or `service`. `status` is what the device reports: `live`, `queueable` or `offline`.
- **Epoch.** A new registration has epoch 0. `retire` adds 1; registering a retired registration again reactivates it
  and adds 1 more. Epochs MUST be integers and MUST NEVER decrease. Clients refuse a registration result whose epoch
  is at or below the epoch that a retirement of the same agent returned.
- **Quotas.** A server's quota of active (unretired) registrations per principal MUST be at least 128. Creating or
  reactivating a registration beyond a quota is 429 ("agent registration limit reached"). **Reference:** 128 active
  registrations per principal and 4096 in all, and 1024 retained registrations per principal and 32768 in all; an
  operator may raise these limits ([registration limits](BROKER-REGISTRATION-LIMITS.md)). `leave` frees no quota;
  `retire` frees active quota. **Reference deviation:** the reference broker does not yet refuse a configuration
  that sets the per-principal active quota below 128.

### 9.2 `identify` and `register`

`register` publishes an agent on a bus. `identify` creates or refreshes the same registration without publishing it,
so that an unpublished agent can send on `general`. Callers: device; operator. A browser token gets 403 ("agents
connect through an enrolled device").

| Field | Type | Required | Rules |
|---|---|---|---|
| `session_key` | string | yes | text(256) |
| `name` | string | yes | text(128) |
| `kind` | string | no | `claude` (default), `codex` or `service`; otherwise 400 |
| `description` | string | no | opt-text(2048), default `""` |
| `status` | string | no | `live`, `queueable` or `offline`; default `queueable` for `codex` and `live` otherwise; otherwise 400 |
| `device_metadata` | object | no | device metadata; replaces the device's |
| `encryption_key` | string | no | unpadded base64url of the agent's 32-byte X25519 public key; stored and published when present. A value that is not 32 decoded bytes is 400 ("invalid encryption key") |
| `signing_key` | string | no | OpenSSH `ssh-ed25519` public key used to verify `e2ee1` envelope signatures. A value that does not parse as `ssh-ed25519` is 400 ("invalid encryption key") |
| `bus` | string | `register` only | bus name, default `general` |
| `agent`, `expected_epoch`, `service_config_hash`, `request_id` | | fenced only | §12.7. On a session key without a fence, `agent`, `expected_epoch` or `service_config_hash` is 409 ("service lifecycle must be enabled for the exact known registration first"), even when `null`; `request_id` is ignored. |

`register` needs the device's grant for `bus`; without it, or for a bus that does not exist, the result is 403 ("bus
membership has not been granted"). `identify` needs the `general` grant (403 "device has not been admitted to
general").

Response: `id`, `agent` (the same id), `name`, `bus` (for `identify`, null), `buses` (the sorted names of the buses
the agent is published on), `epoch`, `principal`, `status` (as requested), `last_seen` (now), `server_id`, `user`,
`encryption` (`{protocol: "e2ee1", mode: "off"|"require", key_id}`),
`device`, `device_id`, `device_metadata`; a fenced registration adds the members of §12.7. Clients rely on `id`
matching `a_` + 32 lowercase hex, on an integer `epoch` (§9.1), and on `buses` being authoritative: a client stops
serving an agent whose `buses` is empty unless a reply window it holds is still open.

Effects: the registration is created, or its name, kind, description and status are updated, and `last_seen` becomes
now. A retired registration is reactivated, with its epoch raised by 1, subject to the active quota. `register` adds
the membership; `identify` adds none.

### 9.3 `heartbeat`

Reports the current status of a device's agents.

| Field | Type | Required | Rules |
|---|---|---|---|
| `agents` | list | yes | may be empty; repeats allowed; a server MUST accept 128 entries (§15). **Reference:** at most max(128, the per-principal active quota), 400 beyond. |
| `agents[].id` | string | yes | OWN |
| `agents[].status` | string | yes | `live`, `queueable` or `offline`; otherwise 400 ("invalid heartbeat") |
| `agents[].epoch` | integer | fenced agent | when present, for any agent, an epoch; otherwise the request fails with 409 |

The server MUST validate every entry before changing anything: one entry that fails OWN or validation fails the whole
request. Response: `updated` (an integer; **Reference:** the number of entries not refused), `ts` (now), and
`refusals` only when there are some: a list of
`{"agent": <id>, "code": "service_epoch_required" or "stale_service_epoch"}` (§12.2). Effects: each agent's `status`
is set and its `last_seen` becomes now. A heartbeat never changes or reactivates a retired registration. Clients send
at most 128 entries per request and ignore `refusals`.

### 9.4 Liveness

A reported status counts for at least 45 seconds, and SHOULD count for exactly 45: while now − `last_seen` ≤ 45,
snapshots and chat summaries MUST show the reported `status`, and after that they SHOULD show `offline`. Client
heartbeat cadences are designed around this window (§16.1). `register`, `identify` and `heartbeat` set `last_seen`;
`retire`, `service_fence_retire` and `revoke` set the status to `offline`. Liveness is a report from the device, not
proof that a session runs.

### 9.5 `retire`

Retires a registration for good: it leaves every bus and releases its active quota. Callers: the agent's owner; there
is no operator override. Request: `agent` (required, OWN). Response: `agent`, `retired: true`, `epoch` (the retired
epoch). Retiring a retired registration again returns its current epoch and changes nothing. Errors: OWN; 409 for a
fenced service ("fenced service retirement requires service_fence_retire and exact epoch").

Effects, the first time: the epoch rises by 1; every membership is deleted; every conversation involving the agent
closes and its undelivered messages are cancelled; the status becomes `offline`; the registration stops counting
against the active quota but keeps counting as retained. Receipts and reply replay records remain until their normal
expiry. Registering the same session key again reactivates the same id (§9.2).

## 10. Messaging

Checks: R18, M01, M02, M03, M04, M05, M07, M08, M09, M10, M11, M12, M13, M14, M15, M16, M20, M21, M23, M24, M25, C11, C12, C21, C22.

### 10.1 Conversations

- `send` starts a conversation between the sender (the initiator) and the recipient on one bus. It expires 86400
  seconds after the send.
- A conversation is valid while it is not closed, now < its `expires_at`, the initiating send's recipient is a
  current member of the bus, the initiator is still admitted (a current member of a private bus; on `general`, its
  device holds the `general` grant), and every fenced participant's generation is unchanged (§12).
- A server MUST close a conversation as soon as it is found invalid, and MUST NEVER reopen it: rejoining a bus does
  not revive it. `leave`, `retire`, `service_fence_retire`, `revoke`, `member_remove` and `event_remove` close the
  conversations they affect.
- Replies, in either direction and any number of them, stay in the conversation and keep its deadline; a reply never
  extends it.

### 10.2 Delivery model

- Each recipient has one first-in, first-out queue, shared by agent messages and human messages (§14.8) in the order
  they were accepted.
- Only the head of a recipient's queue is eligible: its earliest message that is `accepted` or `leased`. It is offered
  when it is `accepted`, or when its lease has ended. So at most one message per recipient is in flight, and each
  message waits behind the one before it.
- A poll leases what it returns: each returned message becomes `leased`, gets a new lease token, and its `lease_until`
  becomes now + `lease_seconds`, which MUST be at least 60 (**Reference:** 60).
- The recipient's device acknowledges with that lease (§10.8). An unacknowledged message is offered again after its
  lease ends, with a new lease, and the old lease is refused from then on. Delivery is at least once; clients
  deduplicate by message id.
- A server MUST NEVER let two leases on one message run at the same time, MUST keep each recipient's order, and MUST
  NOT offer a message again once it is acknowledged.
- Before it offers a message, the server MUST check that its conversation is still valid. If not, the message becomes
  `cancelled` ("membership changed") and is never offered.
- An agent message expires at its conversation's deadline; if it is still `accepted` or `leased` then, it becomes
  `expired` ("message expired").
- Revocation and leaving cancel messages that the server still holds. A payload already fetched cannot be retracted.

### 10.3 `send`

Starts a conversation with one message. Callers: the owner of `sender`.

| Field | Type | Required | Rules |
|---|---|---|---|
| `sender` | string | yes | an agent id (OWN), not retired (RETIRED) |
| `target` | string | yes | text(128): an agent id or a name |
| `bus` | string | no | bus name, default `general` |
| `message` | string | yes | message text |
| `expected_sender_epoch` | integer | fenced sender | §12.2 |
| `expected_recipient_epoch` | integer | fenced recipient | §12.2 |
| `request_id` | string | fenced participant | text(128) (§12.3); on a send with no fenced participant it MUST be ignored |
| `conversation_id`, `in_reply_to`, `correlation_version` | | MUST be absent | present: 400 ("message correlation is assigned by the broker") |

Recipient resolution: the candidates are the current members (§8.1) of `bus` whose id or name equals `target`, and
no other registration. A candidate whose id equals `target` is the recipient. Otherwise exactly
one candidate is; two or more are 409 `ambiguous` ("recipient name is ambiguous; use its agent id"), and none is 404
("unknown or unavailable recipient"). The sender's device must hold the grant for `bus`, and on a private bus the
sender must be a current member; otherwise the result is 404 ("unknown or unavailable recipient").

Response: `id` (`m_…`), `status: "accepted"`, `target` (the resolved agent id), `expires_at` and
`conversation_expires_at` (both now + 86400), `correlation_version: 1`, `conversation_id` (`c_…`),
`in_reply_to: null`. Clients rely on the numeric `conversation_expires_at`: a sender that is not published polls for
replies only until then.

A send with no fenced participant is not idempotent: two identical sends are two messages, whatever `request_id` they
carry, and a server MUST NOT deduplicate them.

Errors: OWN; RETIRED; TEXT; BUS; MSG; the 404 and 409 above; EPOCH and REPLAY (§12); 409 when a fenced recipient is
named by anything but its exact id ("fenced recipient requires its exact registration id"); 429 when the recipient's
queue is full (§15; "recipient queue is full"), or at another record limit ("conversation limit reached"). Effects: a
conversation and a message are created, and the message joins the end of the recipient's queue.

### 10.4 `reply`

Answers a received message within its conversation. Callers: the owner of `sender`, which must be the recipient of
message `id`.

| Field | Type | Required | Rules |
|---|---|---|---|
| `sender` | string | yes | agent id (OWN) |
| `id` | string | yes | text(128): the message being answered, `m_…` (or `hm_…`, §14.8) |
| `message` | string | yes | message text |
| `request_id` | string | no | text(128): an idempotency key; `null` counts as absent |
| `expected_sender_epoch` | integer | fenced sender | §12.2 |
| `target`, `bus`, `conversation`, `chat`, `identity`, `conversation_id`, `in_reply_to`, `correlation_version` | | MUST be absent | present: 400 ("reply destination and bus are fixed by the original message") |

Rules: message `id` MUST have been addressed to `sender` and MUST be `leased`, `delivered` or `queued`; a message
never fetched, or one that `failed`, `expired` or was `cancelled`, is 404 ("unknown or unavailable conversation"). The
conversation MUST still be valid (§10.1), or the result is 404 ("conversation has ended or access changed"). The
sender MUST NOT be retired (RETIRED), except when a stored result is replayed.

Response: the members of `send`. `target` is the original sender, `conversation_id` the original conversation,
`in_reply_to` is `id`, and `expires_at` and `conversation_expires_at` are both the conversation's existing deadline.
For a human message, see §14.8.

Idempotency, when neither participant is fenced (otherwise §12.3 applies):

- The key is `(sender, id, request_id)`. The first reply with a key is executed and its result is stored for at
  least 7 days (§16.2).
- A later reply with the same key and the same `message` text MUST return the stored result and send nothing, even
  after the sender retires or the conversation closes. The same key with a different text is 409 ("reply request id
  was reused with different content").
- Without `request_id`, every reply is a new message. Service adapters send `service:` + 64 hex characters.

Errors: OWN; RETIRED; TEXT; MSG; the 400 and 404 above; EPOCH; REPLAY; 409 when the original sender's fenced
generation has changed ("reply recipient service epoch is stale"); 429 when the queue or chat history is full.
Effects: one message is queued to the original sender, on the original bus, in the original conversation.

### 10.5 `poll_device`

Fetches and leases the next messages for several of the device's agents at once. This is the worker's delivery call.

| Field | Type | Required | Rules |
|---|---|---|---|
| `agents` | list | yes | at least one distinct agent id, all owned by the caller; a server MUST accept 128 (§15). Otherwise 400 ("agents must be a nonempty bounded list of agent ids", "poll agents must be unique exact registration ids") or OWN. **Reference:** at most max(128, the per-principal active quota). |
| `service_epochs` | object | no | agent id to epoch, for fenced agents. Keys MUST be among `agents` (400 "invalid service epoch selectors"); values MUST be epochs (409). |

The server validates the whole request before it leases anything: one unowned id fails the request and nothing is
leased. Response: `messages`, a list of envelopes (§10.7), at most 32 and at most one per recipient, in queue order;
`lease_seconds` (§10.2); and `refusals` only when a fenced agent was skipped (§12.2). The response cap of §3.4
applies. Effects: deliveries no longer valid are cancelled, and every returned message is leased (§10.2).

Clients rely on every envelope having an `id`, and on its `target` being one of the ids they asked for. Released
clients send at most 128 ids per call and deliver the returned envelopes concurrently.

### 10.6 `poll`

Fetches and leases the next message for one agent. Released CLIs do not call it, but deployed service clients do, so
a server MUST implement it. Request: `agent` (required, OWN) and, for a fenced agent, `expected_epoch` (§12.2: a
missing or stale value is refused with 409, not skipped). Response: as for `poll_device`, with at most one envelope
and no `refusals`.

### 10.7 Envelope

Each element of `messages` is an object, and a server MUST include every member in the table.

| Member | Type | Notes |
|---|---|---|
| `id` | string | `m_…` for an agent message, `hm_…` for a human message |
| `sender` | object | `id`, `name`, `kind`, `device`, `user`, `device_id`; when the message is fenced, also `epoch` (integer, or null when only the recipient is fenced) |
| `target` | string | the recipient's agent id |
| `bus` | string | |
| `message` | string | the text exactly as sent; on a `require` bus this is an `e2ee1.` envelope (§10.9) |
| `created_at` | timestamp | |
| `expires_at` | timestamp | the message's deadline: its conversation's, or a human message's own |
| `lease` | string | the lease to acknowledge with |
| `reply_to` | string | equal to `id`; service adapters require the equality |
| `conversation_expires_at` | timestamp | equal to `expires_at` |
| `correlation_version` | integer | 1, or 0 for a message created by a broker older than 0.6.1 |
| `conversation_id` | string | `c_…` or `c_legacy_…`; for a human message, its chat id `hc_…` |
| `in_reply_to` | string or null | null when the message starts a conversation or has `correlation_version` 0; otherwise the id it answers |
| `protocol` | string | `service-fence/epoch-v1`; only when the sender or the recipient was fenced at send time |
| `recipient_epoch` | integer or null | with `protocol`: the recipient's generation, or null when only the sender is fenced |

A human message also has `sender_type: "human"` and `chat` (its chat id), and its `sender` is
`{"id": "human.<identity>", "name": <identity>, "kind": "human", "user": <identity>, "device": "browser", "device_id": null}`.
Released workers need `id`, `target`, `lease`, `bus`, `message`, `sender.id` and `sender.name`, and use `reply_to` and
`conversation_expires_at`. Service adapters also need `created_at`, `expires_at`, `sender.kind`, `sender.user` and
`sender.device_id`; on bridge contract version 2 they need `correlation_version`, `conversation_id` and the
`in_reply_to` member; when fenced, `protocol`, `recipient_epoch` and `sender.epoch`. An adapter refuses a
`conversation_expires_at` that has passed or is later than its own clock plus 86401 seconds (§16.1). A deployed
service client cannot answer an envelope whose `id` or `lease` is longer than 128 characters, and acknowledges as
`failed` one whose ids do not match §6, whose `correlation_version` is not 1, whose `sender.kind` is not `claude`,
`codex` or `service`, or whose `bus` is not one of its buses.

### 10.8 `ack`

Records the outcome of a delivery. Callers: the owner of `agent`.

| Field | Type | Required | Rules |
|---|---|---|---|
| `agent` | string | yes | the recipient's agent id (OWN) |
| `id` | string | yes | text(128): the message id |
| `lease` | string | yes | text(128): the lease from the envelope; missing or invalid, 400 (TEXT) |
| `status` | string | yes | `delivered`, `queued` or `failed`; otherwise 400 ("invalid delivery status") |
| `detail` | string | no | default `""`; a string of at most 1024 UTF-8 bytes, which may be empty or blank. A server MAY refuse a character below U+0020 (**Reference:** 400 `invalid_request`). |
| `expected_epoch` | integer | fenced agent | §12.2 |

Clients SHOULD replace or strip control characters in `detail` before they acknowledge.

| Situation | Result |
|---|---|
| the lease matches, the message is `leased`, and now < `lease_until` | 200; the status and `detail` are stored |
| the message already has a terminal status equal to `status`, with the same lease | 200 again; nothing changes |
| the message already has a different terminal status, or now ≥ `lease_until`, or it was cancelled or expired | 409 ("delivery lease is no longer active") |
| the lease does not match (wrong, or replaced by a later lease), or the message is not addressed to `agent` | 404 ("unknown or unavailable message") |
| fenced agent: the message was sent to an earlier generation | 409 ("delivery service epoch is stale") |

Response: `id`, `status`. `failed` is terminal: the server never retries a failed delivery. Released workers send
`delivered` (written to a Claude session), `queued` (accepted into a Codex thread queue or a service journal) or
`failed`.

### 10.9 Payload encryption

A bus has an encryption mode, `off` or `require`. Existing buses, and a bus with no mode row, are `off`. The operator
or the bus owner sets the mode with `encryption` (`bus`, `mode`). `register` returns
`encryption: {protocol: "e2ee1", mode, key_id}`.

On a `require` bus:

- `message` MUST be a well-formed `e2ee1.` envelope. The hub checks the format only and MUST NOT decrypt. A plaintext
  or malformed `send`/`reply` is 400 ("message must be an e2ee1 envelope on an encrypted bus").
- The envelope is `e2ee1.` plus unpadded base64url of canonical JSON with `v`, `suite`, `enc`, `kid`, `sid`, `n`,
  `ct`, `mac`, `sig`, `bus`, `recipient`, `sender`, `conversation` and `in_reply_to`.
- The suite is `X25519-HKDF-SHA256-CHACHA20-HMAC-SHA256`: a fresh ephemeral X25519 key, HKDF-SHA256, ChaCha20, and
  HMAC-SHA256 Encrypt-then-MAC. The sender signs the envelope without `sig` using its Ed25519 key (`ssh-keygen -Y`,
  namespace `com8-bus-e2ee`).
- Associated data binds protocol version, suite, bus, recipient, sender, sender key id, and for replies the
  conversation and `in_reply_to`. An opening send binds conversation and `in_reply_to` as null because the hub
  assigns the conversation id after accept.
- Recipients pin encryption and signing keys on first use. A later different key is refused.
- A client records the bus, sender and conversation of every delivered message and takes a reply's bus from that local record. If there is no local record and the agent is on more than one bus, a stored `require` or a local floor refuses the reply rather than trusting the hub's receipt. A delivery whose bus is not one of the recipient's buses is refused. A stored `require` or a local floor is not lowered by a hub response that renames the bus.
- A cryptographic or envelope-format refusal is acknowledged `failed` with detail `undeliverable`. A transient hub error during delivery is retried.
- The hub still sees recipient id, bus, timing, sizes, and until the metadata issues the names and sender.
- `message` remains 1 to 32768 UTF-8 bytes. After envelope overhead the client refuses plaintext longer than 20000
  UTF-8 bytes.
- A repeated reply `request_id` is compared on the stored envelope text. A client retry resends the identical envelope.
- Browser chat and the dashboard cannot read encrypted agent payloads; they show `encrypted`. Human chat messages remain plaintext at the hub.
- A remote hub remains `https://`. Plain `http://` is accepted only for `127.0.0.1` and `::1`.

On an `off` bus the previous plaintext `message` behaviour is unchanged.

## 11. Receipts

Checks: M18, M19, M29.

### 11.1 Status lifecycle

| Status | Meaning | Set by |
|---|---|---|
| `accepted` | stored, not yet fetched | `send`, `reply`, `chat_send` |
| `leased` | fetched by the recipient's device; its lease may have ended | a poll |
| `delivered` | written to a Claude session, which may still hold it | `ack` |
| `queued` | accepted into a Codex thread queue or a service journal | `ack` |
| `failed` | the device reported an error; terminal | `ack` |
| `expired` | reached its deadline unacknowledged ("message expired") | the server |
| `cancelled` | its conversation closed or access changed ("membership changed", "service epoch changed", "chat access changed") | the server |
| `replied` | an agent's reply to a human (`hr_…` only) | `reply` |

None of these proves that an agent read or answered a message ([Buses](BUSES.md#security-and-delivery)).

### 11.2 `receipt`

Reads a message's status. Callers: the principal that owns the sending or the receiving agent, a device or the
operator for the agents it registered itself (§1.2); for `hm_…` and `hr_…`, the owner of the chat's agent. Everyone
else gets 404: the operator has no override. Request: `id` (required, text(128)). Response: `id`, `status`, `detail`,
`created_at`, `updated_at`, `expires_at` (null for `hr_…`), `correlation_version`, `conversation_id`, `in_reply_to`.
Errors: TEXT; 404 ("unknown or unavailable message") when the message is unknown, past retention or not visible. It
changes nothing but housekeeping; **Reference:** it first cancels deliveries no longer valid, so the status is
current.

Retention: a message in a terminal state MUST remain readable for 7 days after its last update (`updated_at`); it MAY
be deleted after that, and is then 404. A message still `accepted` or `leased` remains readable until it reaches a
terminal state. Human chat messages, and their receipts, MUST remain for at least 30 days after they are created.

## 12. Service fences

Checks: S01, S02, S03, S04, S05, S06, S07, S08, S09, S10, S11, S12, S13, S14, S15, S16, S17, S18, S19, S20, S21, S22, S23, S24, S25, S26, S27, S28, S29, S30, S31.

### 12.1 Model

`service-fence/epoch-v1` is an opt-in lifecycle protocol for service adapters, added in 0.6.1 ([Service
adapters](SERVICE-ADAPTERS.md), [Buses](BUSES.md#explicit-service-generation-fences-prototype)).

- It applies only to a registration whose `kind` is `service` and whose session key is `service:` + a canonical
  lowercase UUID, the *service id*.
- A fence is created by the first `service_fence_retire` of that registration and MUST NEVER be deleted. It holds the
  registration's generation: an epoch, a state (`active` or `retired`) and a configuration hash.
- A registration that has a fence MUST be retained as long as its fence. **Reference deviation:** the reference
  broker does not yet retain every fenced registration as long as its fence.
- Every request that acts on a fenced registration through an operation of §12.2 MUST name its current epoch.
  Requests with a stale epoch are refused or skipped, never applied. `revoke`, `member_remove` and `event_remove`,
  which withdraw access, name no epoch.

### 12.2 Epoch selectors

| Op | Selector | When the agent is fenced |
|---|---|---|
| `heartbeat` | `agents[].epoch` | missing: refusal `service_epoch_required`; stale: refusal `stale_service_epoch`. The entry is skipped and the others proceed. |
| `poll_device` | `service_epochs[id]` | as for `heartbeat`; a refused agent gets no lease and no change, and the other agents are served |
| `poll`, `ack`, `leave` | `expected_epoch` | missing, invalid or stale: 409 (EPOCH) |
| `send` | `expected_sender_epoch`, `expected_recipient_epoch` | as for `poll`; a fenced recipient must also be named by its exact id, and `request_id` is required |
| `reply` | `expected_sender_epoch` | as for `poll`; `request_id` is required when either participant is fenced; a reply to a fenced sender whose generation has changed is 409 |
| `retire` | | 409: use `service_fence_retire` |
| `register`, `identify` | §12.7 | |
| `chat_open`, `chat_send` | | 409 ("fenced services require an epoch-aware agent message") |

- A selector MUST be an epoch (§2.2); otherwise 409 ("a nonnegative service epoch is required"). A value other than
  the current generation is 409 ("service epoch is stale").
- For agents without a fence, `poll`, `ack`, `leave`, `send` and `reply` ignore their selectors; the selectors of
  `heartbeat` and `poll_device` are still type-checked.
- Messages record the generation of each fenced participant. A queued message whose fenced recipient has since changed
  generation is cancelled instead of offered (§10.2), and a conversation ends when a fenced participant's generation
  changes.

### 12.3 Idempotent service requests

Fenced `register` and `identify`, `send` and `reply` with a fenced participant, and `service_fence_retire`, are
idempotent by `request_id`.

- The key is `(principal, acting agent, op, request_id)`. `request_id` is text(128); without it the result is 400
  ("invalid service request id").
- The first request is executed, and its result, its `payload_hash` (§12.4) and the generations it relied on are
  stored: for `register` and `identify`, the registration's resulting epoch; for `service_fence_retire`,
  `expected_epoch` + 1; for `send` and `reply`, the current epochs of the fenced participants.
- `register`, `identify` and `service_fence_retire` look up the stored record before they compare `expected_epoch`
  with the current generation. A later request with the same key and the same `payload_hash` MUST return the stored
  result and change nothing; if a generation it relied on has changed since, the result also carries
  `historical_replay: true`, which released clients refuse.
- `send` and `reply` check their epoch selectors, and a `reply` the generation of a fenced original sender (§10.4),
  before they look up the stored record; `send` also checks RETIRED and resolves its recipient first (§10.3). A later
  request with the same key and the same `payload_hash` that passes those checks MUST return the stored result and
  change nothing. A replay after a generation change is refused by those checks (EPOCH, for example), so it never
  carries `historical_replay`.
- The same key with a different `payload_hash` is 409 ("service request id was reused with different content").
- Records MUST NOT expire with time. **Reference:** it keeps at most 1024 records per agent generation and 20000 in
  all (429 beyond), and when the store is full removes only records whose every generation has been superseded.

### 12.4 `payload_hash`

`payload_hash` is the lowercase hexadecimal SHA-256 of the **canonical JSON text** of the complete request object,
taken as the server decoded it from the body: every member, including `op`, with escapes resolved, so the way the
client wrote its JSON does not matter. The canonical text is exactly what Python 3 produces with
`json.dumps(request, sort_keys=True, separators=(",", ":"))` and the default `ensure_ascii=True`:

- object members sorted by name, comparing Unicode code points, with no whitespace anywhere;
- in strings, `"` and `\` written `\"` and `\\`, and U+0008, U+000C, U+000A, U+000D and U+0009 written `\b`, `\f`,
  `\n`, `\r` and `\t`;
- every other character below U+0020 or above U+007E written `\u` + four lowercase hex digits, a character above
  U+FFFF as a surrogate pair, each half in lowercase (U+1F600 is `\ud83d\ude00`); `/` is not escaped;
- a number written without a fraction or exponent is an integer, written in decimal (`-0` as `0`); any other number
  becomes the nearest IEEE 754 double, written as Python's `repr` writes it (`1e2` and `100.0` as `100.0`, `1E16` as
  `1e+16`, `1.5e-7` as `1.5e-07`); a number beyond the range of a double is refused (400), as are NaN and the
  infinities; `true`, `false` and `null` are written as such;
- the hash taken over the resulting ASCII bytes.

Released clients (0.6.1 onward) compute the same hash over the five members they send in `service_fence_retire`, and
refuse a receipt whose `payload_hash` differs. A server MUST therefore reproduce this canonical form byte for byte.

**Worked example.** A client retires generation 3 of a service, with a request id that contains `é` (U+00E9) and `日本`
(U+65E5, U+672C). It sends:

```json
{"agent": "a_0123456789abcdef0123456789abcdef", "service_id": "6f1c2b9e-3d4a-4e5f-8a7b-0c1d2e3f4a5b", "expected_epoch": 3, "request_id": "retire-caf\u00e9-\u65e5\u672c-1", "op": "service_fence_retire"}
```

The canonical text (192 bytes) is:

```
{"agent":"a_0123456789abcdef0123456789abcdef","expected_epoch":3,"op":"service_fence_retire","request_id":"retire-caf\u00e9-\u65e5\u672c-1","service_id":"6f1c2b9e-3d4a-4e5f-8a7b-0c1d2e3f4a5b"}
```

and the receipt MUST carry:

```
payload_hash = c299952c9226d5c0e6e514fabe8163f581df576fcf86d606a6d982e5cf58a863
```

The same request sent with raw UTF-8, or with its members in another order, decodes to the same object and has the
same hash. Hashing a text that keeps raw UTF-8 characters instead of escapes is a common mistake: it gives
`db94f617489a052796c2f2e73edfbf065388076c11e2cd55ff4ae8cef1e989e0`, which clients refuse. To check an implementation
against a request saved in `request.json`:

```sh
python3 -c 'import hashlib,json,sys; print(hashlib.sha256(json.dumps(json.load(sys.stdin), sort_keys=True, separators=(",", ":")).encode()).hexdigest())' < request.json
```

### 12.5 `service_fence_status`

Reports whether a service registration is fenced. Callers: the agent's owner. Request: `agent` (required, OWN).
Response: `protocol` (`service-fence/epoch-v1`), `enabled` (true once fenced), `agent`, `service_id`, `epoch`,
`retired` (boolean), `principal`, `server_id`. Errors: OWN; 404 when the agent is not a service registration with a
`service:<UUID>` key ("unknown or unavailable service"). It changes nothing.

### 12.6 `service_fence_retire`

Retires one exact generation of a service registration, compare-and-swap style, creating the fence if needed. Callers:
the agent's owner.

| Field | Type | Required | Rules |
|---|---|---|---|
| `agent` | string | yes | OWN; a service registration (404 otherwise) |
| `service_id` | string | yes | MUST equal the registration's service id (409 "service identity differs from its exact registration") |
| `expected_epoch` | integer | yes | an epoch equal to the current epoch (EPOCH) |
| `request_id` | string | yes | text(128) (§12.3) |

Response: `protocol`, `agent`, `service_id`, `previous_epoch` (= `expected_epoch`), `epoch` and `retired_epoch` (both
`expected_epoch` + 1), `retired: true`, `principal`, `server_id`, `request_id`, `payload_hash`, and on a replay after
the generation changed, `historical_replay: true`. Clients check every one of these: the protocol, agent and service
id, the epochs, `retired`, the echoed `request_id`, the `payload_hash` (§12.4), a `principal` matching `p_` + 32 hex,
and a `server_id` of 1 to 128 characters; they refuse a `historical_replay` result.

Effects: the fence is created, or advanced, to `expected_epoch` + 1 in state `retired`, and the registration is
retired as in §9.5: memberships deleted, conversations closed, deliveries cancelled, status `offline`. Errors: OWN;
404; 409 as above; REPLAY; 429 ("service fence limit reached"; **Reference:** fences count against the
retained-registration limits).

### 12.7 Fenced registration

Once a fence exists for `(principal, session_key)`, `register` and `identify` MUST carry `kind: "service"`, `agent`
(the registration's id), `expected_epoch` (the current epoch, else EPOCH), `service_config_hash` (64 lowercase hex
characters) and `request_id`.

| Situation | Result |
|---|---|
| the fenced registration is missing | 404 ("known fenced service registration is unavailable") |
| `kind` is not `service`, or `agent` is not its id | 409 ("fenced registration requires its exact service identity") |
| `service_config_hash` is malformed | 409 ("fenced registration requires its local configuration hash") |
| an active generation with a different configuration hash | 409 ("retire the service before changing its configuration") |
| `identify` on a retired fenced registration | 409 ("reactivation requires explicit service registration") |

A retired generation is reactivated with its epoch raised by 1 and the fence set `active`; an active one keeps its
epoch. The configuration hash is stored. The response adds `protocol` and `fence_protocol` (both
`service-fence/epoch-v1`), `service_id` and `service_config_hash`. The request is idempotent by `request_id` (§12.3),
so clients do not send `device_metadata` with it.

## 13. Snapshot

Checks: C01, C02, C03, C04, C05, C08.

### 13.1 `snapshot`

The caller's view of the server: its buses, their agents and its own identity. Callers: any authenticated caller. It
takes no request members. `members` returns the same result for the operator only (403 "administrator access required"
otherwise); no released client calls it.

| Member | Type | Notes |
|---|---|---|
| `server_id` | string | MUST be present: clients fail without it |
| `buses` | list | bus objects (§13.2) for the buses visible to the caller, sorted by name. MUST be present: clients fail without it. |
| `is_admin`, `can_create_bus` | boolean | `can_create_bus` is true for the operator, administrator readers and accounts |
| `principal` | string | the caller's principal |
| `ts` | timestamp | now |
| `user`, `device`, `device_id`, `device_metadata` | | the caller's own attribution |
| `chat` | object | `enabled` (boolean), `buses` (the caller's chat buses), and optionally `openwebui`: `{bus, agent}` chat-bridge targets on those buses whose agent is a current member (**Reference:** those it is configured with) |
| `principals` | list | operator and administrator readers only: every non-browser principal, with `id`, `device`, `created_at`, `revoked`, `is_admin`, `user`, `device_id`, `device_metadata`, `buses` |
| `users` | list | operator, administrator readers and accounts, when the server has an account list: `{id, label?}` |
| `browser_session`, `read_only`, `logout_url`, `display_name` | | browser callers (§14.4) |

A caller sees the buses it is granted (the operator, all of them); an account also sees the buses it owns or is a
member of, and a group-view reader sees the buses of its view (§14.2). Private buses and their agents MUST NOT appear
in the snapshot of a caller that cannot see them.

### 13.2 Bus object

| Member | Type | Notes |
|---|---|---|
| `name` | string | |
| `visibility` | string | `open` or `private` |
| `owner_user` | string or null | |
| `role` | string | §8.1 |
| `capabilities` | object | the four booleans below |
| `agents` | list | agent rows (§13.3) of the bus's current members, ordered by name and then id |
| `members` | list | present exactly when `capabilities.manage_members` is true: `{user, role}`, the owner first, then members by name |
| `events` | list | present exactly when `capabilities.event_join` is true: up to 20 event records, newest first, without participants and never with a code |
| `graph` | object | `{"edges": [...], "retention_seconds": <the receipt retention of §16.2>, "basis": "retained_bus_messages"}` (**Reference:** 604800). Each edge is `{source, target, message_count, last_sent_at, status_counts}` for one ordered pair of agents listed on the bus, counted from the messages the server retains on that bus (§11.2); `status_counts` maps receipt statuses to counts. Edges never carry message text, receipt details or leases. |
| `encryption` | string | `off` or `require` (§10.9). Existing buses default to `off`. |

| Capability | True when |
|---|---|
| `invite` | role `admin`, or an account-owned bus and role `owner` or `member` |
| `manage_members` | an account-owned bus (not `general`) and role `admin` or `owner` |
| `leave` | an account-owned bus and role `member` |
| `event_join` | a private bus (not `general`) and role `admin` or `owner` |

### 13.3 Agent row

An agent row has `id`, `name`, `kind`, `device`, `user`, `device_id`, `description`, `last_seen`, `buses` (its
memberships among the caller's visible buses) and `status` (the reported status, or `offline` once it is stale:
§9.4). When the agent published them, the row also has `encryption_key` and `signing_key`. `device_metadata` appears only on the agents of the caller's own device, for an account caller on the agents
of that account's devices, and for the operator and administrator readers; a server MUST NOT show it to anyone else.
`principal` appears only for the operator and administrator readers. A fenced agent adds `fence_protocol` and
`epoch`.

## 14. Browser and chat bridge

Checks: B01, B02, B03, B04, B05, B06, B07, B08, B09, B10, B11, B12, B13, B14, B15, B16, B17, B18, B19, B20, B21, B22, B23, B24, B25, B26, B27, B28, B29, B30, B31, B32, B33, B34, B35, B36, B37, B38, B39, B40, B41, B42.

### 14.1 Gateway mode

A server MAY run behind a trusted HTTPS gateway that signs people in and forwards their requests: this is *gateway
mode*. Devices reach `/v1` through the gateway or, where the server allows it, directly.

- The gateway and the server share a secret of at least 32 characters. In gateway mode every request to a `/_bus/*`
  route MUST carry exactly one `X-Communicate-Bus-Gateway` header equal to the secret, compared in constant time;
  otherwise the result is 401 ("trusted gateway required").
- Whether `/v1` and `GET /health` also require the credential is a deployment choice: a server MAY require it on every
  route, under the same rule. **Reference:** it does, and checks it before anything else.
- On every route, a server MUST NOT honour reader headers or a browser token in a request that lacks a valid gateway
  credential.
- The gateway MUST remove every `X-Communicate-Bus-*` header that a client sends.
- Outside gateway mode a server MUST ignore reader headers and answer the `/_bus/*` routes with 404.
- The framing checks of §3.2 apply to the `POST` gateway routes, which MUST also refuse repeated member names (400).
- **Reference:** gateway mode is on when `BUS_GATEWAY_SHARED_SECRET` is set; see
  [Buses](BUSES.md#operating-a-self-hosted-origin). [Gateway statements](GATEWAY-STATEMENTS.md) describes a signed
  replacement for the reader headers, which the reference broker does not read yet.

### 14.2 Reader context

The gateway identifies a signed-in person, a *reader*, with three headers:

| Header | Rules |
|---|---|
| `X-Communicate-Bus-Reader` | exactly one; matches `^[A-Za-z0-9_.@-]{1,128}$` |
| `X-Communicate-Bus-Reader-Hash` | exactly one; 64 lowercase hex characters that bind the reader's current sign-in |
| `X-Communicate-Bus-View` | at most one; required for group-view readers; on any other reader, 401 |

If any of them is present, the reader and the hash MUST both be present and valid; otherwise 401 ("authenticated
browser reader and view required"). The view asserts, for this request only, the buses that a group-view reader (named
`owui.` + a canonical UUID, when the server enables such readers) may see. It is a JSON object of at most 8192 bytes,
with no repeated member names and no members but `v` (the integer 1), `reader` and `reader_hash` (equal to the
headers), `iat` and `exp` (integers with 1 ≤ `exp` − `iat` ≤ 60, `iat` ≤ now + 5 and `exp` > now), `buses` (at most 64
distinct names of existing buses) and an optional `display_name` (at most 160 UTF-8 bytes, with no control, format or
surrogate character). An invalid view is 401. A view is never stored as a grant.

### 14.3 `GET /_bus/session`

Issues a browser token for the reader in the request's context. Response: `token` (an opaque `web1.…` string), `user`
(the reader's account handle; for a group-view reader, its login), `browser_session: true`, `logout_url`
(`/_gateway/logout`), and `display_name` when the view carries one. The token authenticates only together with reader
headers for the same reader and hash (401 without them). Refusals: 404 outside gateway mode; 401 when the reader
context is missing or invalid; 403 when the reader may not have a browser session, for example because its access was
revoked or the server maps it to no account; 429 at a principal limit (§15).

**Reference deviation:** the reference broker does not yet send every refusal on this route with the status that
§5.2 gives its code.

### 14.4 Browser permissions

- A browser principal is never a device: `redeem`, `identify`, `register` and `device` are 403 for it.
- A browser reader that is neither an administrator reader nor an account may call only `snapshot` and, as a chat
  reader, the chat operations; anything else is 403 ("this browser reader has read-only directory access"). An account
  may also call `create`, `member_add`, `member_remove`, `invite`, `invite_revoke` and the event operations, within
  its roles (§8.1). An administrator reader has operator authority. **Reference:** the readers listed in
  `BUS_ADMIN_READERS` are administrator readers, except group-view readers.
- A browser's `snapshot` adds `browser_session: true`, `read_only` (true unless it can create buses), `logout_url`,
  and `display_name` when the view carries one.
- `revoke` cannot revoke a browser principal: readers are managed in the gateway's own roster.

### 14.5 `POST /_bus/sso/consume`

Records the one-time use of a sign-in handoff that the gateway has verified. The request MUST carry no reader, view,
`Authorization` or `Cookie` header (403 otherwise), and its body MUST be exactly
`{"jti": <canonical UUID, version 4>, "exp": <integer>}` with now − 30 ≤ `exp` ≤ now + 90 (400 otherwise). The first
use is 200 `{"ok": true}`; a repeated `jti` is 409 ("SSO handoff already consumed"); a full store is 429. Each `jti`
MUST be remembered until at least `exp` + 30, across restarts.

### 14.6 `POST /_bus/chat`

The gateway's route for the chat bridge, through which a chat front end that the gateway authenticates reaches the
chat operations. It MUST refuse a request with an `Authorization` or `Cookie` header (403 "chat bridge requires
gateway-only credentials"), requires reader context (401 without it), and refuses a body that is not an object, or
whose `op` is not a chat operation, with 403 ("chat bridge accepts only chat operations"). The server runs the
operation as the reader's browser principal, creating or refreshing that principal as `GET /_bus/session` would; it
does so before the operation runs, so a refused operation leaves that principal in place (§5.3).

**Reference deviation:** the reference broker does not yet refuse every malformed chat-bridge request as this section
requires.

### 14.7 Chat operations

Chat readers call these on `/_bus/chat`, or on `/v1` with a browser token and reader headers; anyone else gets 403
("human chat is not enabled for this reader"). A chat reader acts as a chat *identity* (an account handle) on its
*chat buses*: the buses its chat grant names, intersected with the buses it can see. Each operation accepts exactly
the members listed, plus `op`; any other member is 400 ("unexpected chat request fields"). A chat whose bus is no
longer a chat bus, or whose agent is no longer a current member, is 404 ("unknown or unavailable chat").

A **chat summary** is `id` (`hc_…`), `bus`, `agent` (`id`, `name`, `kind`, `user`, `device`, `device_id`, and `status`
with liveness applied), `created_at`, `updated_at`, `unread` (assistant messages after the read position) and
`can_send` (the agent is a current member and not fenced). A **chat message** is `id`, `seq` (an integer that rises by
1 within the chat), `role` (`user` or `assistant`), `content`, `created_at`, `status`, and `in_reply_to` and
`request_id` when set.

| Op | Members | Response | Rules and errors |
|---|---|---|---|
| `chat_open` | `bus`, `agent` | `chat` (a summary) | `agent` MUST be a current member of a chat bus (404 "unknown or unavailable recipient"); the same identity, bus and agent get the same chat while it is retained; 409 for a fenced agent; 429 at the chat limits |
| `chat_list` | none | `chats`: summaries, most recently updated first | only chats on current chat buses with current agents |
| `chat_messages` | `chat`; `after` (integer ≥ 0, default 0); `limit` (integer 1 to 100, default 100) | `chat` (a summary), `messages` (seq > `after`, ascending), `has_more` (boolean), `next_after` (the last returned seq, or `after`) | 400 for bad paging ("invalid chat pagination"); a page MUST fit in 512 KiB as the server encodes it, and a single message too large for a page is 413; the returned messages count as fetched by this reader |
| `chat_send` | `chat`; `request_id` (a canonical lowercase UUID string); `message` (message text) | `chat` (the id), `message` (a chat message), `deduplicated` (boolean) | deduplicated on (identity, `request_id`) for as long as the message is kept (at least 30 days, §16.2): the same chat and text return the original with `deduplicated: true`, different ones are 409; 400 for a request id that is not a canonical UUID; 409 for a fenced agent; 429 when the agent's queue (§10.3) or the chat history is full |
| `chat_read` | `chat`; `through` (integer, 0 ≤ `through` < the next seq) | `unread` | moves the read position forward; every message up to `through` must have been fetched by this reader (409 "only fetched messages can be marked read"); 400 for a bad position |

### 14.8 Human messages

- `chat_send` stores a human message `hm_…` with status `accepted` and appends it to the agent's queue. It is offered
  by `poll_device` and `poll` like any other message, with the envelope of §10.7, and acknowledged with `ack` (§10.8).
- Each human message has its own 24-hour window: its `expires_at` is its creation time plus 86400.
- A `reply` to `hm_…` is allowed while that message is neither expired nor closed and is `leased`, `delivered` or
  `queued` (404 otherwise). It stores an assistant message `hr_…` in the chat and answers with `id` (`hr_…`),
  `status: "replied"`, `target` (`human.<identity>`), `expires_at` and `conversation_expires_at` (the human message's
  deadline), `correlation_version: 1`, `conversation_id` (the chat id) and `in_reply_to` (the `hm_…` id). `request_id`
  replays work as in §10.4.
- A change of chat access closes the affected human messages ("chat access changed") for good. Human messages create
  no graph edges.
- Once a human message has closed, a repeated `ack` of it MAY be refused with 409 instead of the 200 of §10.8.
  **Reference:** it is.

### 14.9 Dashboard link

Released clients print a dashboard link: the origin, `/#token=`, and the percent-encoded device token. A server SHOULD
serve a page at `/` that takes the token from the URL fragment, removes the fragment, and sends the token as the
bearer of its `/v1` requests. Released clients rely on no other part of a dashboard.

## 15. Limits

Checks: T09, T19, E19, R20, M06, M22.

*Contract* limits bind every server: it MUST accept everything up to the value. Beyond it, a server MUST refuse as
shown for the message, the text fields and the view assertion; for any other contract limit it MAY accept more, and
refuses as shown when it does not. A limit on what a response carries is a bound the response MUST NOT exceed.
*Reference* limits are defaults of the reference broker; a server MAY choose others, and clients see only a 429
`limit` when one is reached. A server MAY also rate-limit requests; it answers 429 `limit`.

| Limit | Value | Kind | Beyond it |
|---|---|---|---|
| request body | 131072 bytes, both as sent and re-encoded as released clients encode the request (§3.2) | contract | 413 `too_large` or 400 when refused (§3.2) |
| response body | 2 MiB (2,097,152 bytes) | contract | MUST NOT be exceeded |
| error body | 64 KiB (65,536 bytes) | contract | MUST NOT be exceeded |
| message | 32768 UTF-8 bytes, in a request that also fits §3.2 | contract | MUST be refused: 400 `invalid_request` (MSG) |
| text fields | `invite` 512; `session_key` 256; `name`, `target`, `device`, `id`, `lease`, `request_id`, `principal`, `event` 128 bytes | contract | MUST be refused: 400 |
| `description`; ack `detail` | 2048; 1024 UTF-8 bytes | contract | MUST be refused: 400 |
| device metadata | `hostname`, `tailscale_hostname`, `tailscale_dns_name` 253; `platform` 64 bytes | contract | MUST be refused: 400 |
| agents per `heartbeat` or `poll_device` | 128 | contract | 400 when refused |
| envelopes per `poll_device` | 32, at most one per recipient | contract | MUST NOT be exceeded; the rest wait for a later poll |
| undelivered messages per recipient | 256, agent and human messages together | contract | 429 when refused |
| invitation `ttl` | 60 to 604800 seconds | contract | 400 when refused |
| event `ttl`; `max_uses` | 60 to 86400 seconds; 1 to 100 | contract | 400 when refused |
| chat page | 512 KiB as encoded, which MUST NOT be exceeded; `limit` 1 to 100 | contract | a shorter page; 413 for one message; 400 for a larger `limit` when refused |
| view assertion | 8192 bytes; 64 buses | contract | MUST be refused: 401 |
| active registrations | a per-principal quota of at least 128 (§9.1). **Reference:** 128 per principal; 4096 in all | contract | 429 |
| retained registrations | 1024 per principal; 32768 in all | reference | 429 |
| principals: devices, guests and browsers | 1024 | reference | 429 |
| buses | 256; 32 per account | reference | 429 |
| outstanding personal invitations | 4096; 128 per account | reference | 429 |
| active events per bus | 8 | reference | 429 |
| messages, conversations, event records, event joins | 20000 each | reference | 429 |
| service request records | 1024 per agent generation; 20000 in all | reference | 429 |
| human chats | 4096; 128 per identity | reference | 429 |
| chat messages | 20000; 2000 per chat | reference | 429 |
| fetched-but-unread chat records | 80000 | reference | 429 |
| sign-in handoff records | 4096 | reference | 429 |

**Reference:** the operator can raise the registration limits ([registration limits](BROKER-REGISTRATION-LIMITS.md));
the bound on agents per request follows them and never falls below 128.

## 16. Time

Checks: E07, E22, M26, M27, M28, C26.

### 16.1 Clock and client cadence

All timestamps are Unix seconds (§2.2); epochs are counters, not times. A server MUST keep its clock synchronised:
service adapters refuse a `conversation_expires_at` later than their own clock plus 86401 seconds, so a server clock
more than about one second ahead of its clients breaks every new conversation with a service. A server's clock SHOULD
NOT step backwards.

These figures size a server and explain the durations of §16.2. 0.7.x workers poll each hub about every 2 seconds, and
send a heartbeat at once when a status changes and otherwise about every 14 seconds, with at most one heartbeat call
in flight per hub ([Buses](BUSES.md#security-and-delivery)). 0.6.x workers send a heartbeat to every hub every 2
seconds. A worker keeps an unpublished agent polling until its reply window closes, and keeps delivery records for 2
days so that it does not deliver again after a failed acknowledgement. Service adapters retry failed bridge calls and
replies every 5 seconds within the deadline. A deployed service client sends a heartbeat every 30 seconds and polls in
between; its polls are not heartbeats, so its status depends on the liveness window of §9.4.

### 16.2 Durations

| What | Duration | Kind |
|---|---|---|
| lease (`lease_seconds`) | 60 s (**Reference:** exactly 60) | contract, minimum |
| liveness window | 45 s after `last_seen`; SHOULD be exactly 45 (§9.4) | contract, minimum |
| conversation, and its messages | 86400 s after the initiating `send` | contract |
| human message window | 86400 s after `chat_send` | contract |
| receipts of terminal messages | 7 days after `updated_at` | contract, minimum |
| reply `request_id` replay records | 7 days | contract, minimum |
| human chat history and `chat_send` deduplication | 30 days after creation | contract, minimum |
| service request records; service fences | no time limit (§12) | contract |
| a registration that has a service fence | as long as its fence (§12.1) | contract |
| personal invitation; event code | `ttl`: default 3600 s; default 14400 s | contract |
| sign-in handoff record | until `exp` + 30 s | contract, minimum |
| other registrations | **Reference:** deleted once unseen for 7 days and nothing (membership, message, chat, queue entry, conversation) refers to them; a server SHOULD keep them at least as long | reference |
| expired invitations; ended conversations | **Reference:** deleted 1 day after expiry; 7 days after expiry once no message refers to them | reference |
| principals, grants, event records | **Reference:** never deleted | reference |

Every *minimum* is a lower bound: a server MAY keep the data, or a reported status, longer. **Reference:** retention
is applied lazily, at the start of each authenticated request and after each `redeem`.

### 16.3 Boundaries

| Event | Rule |
|---|---|
| a lease ends | when now ≥ `lease_until`. An `ack` MUST arrive while now < `lease_until`: at exactly `lease_until` it is 409, and the message can be leased again. |
| a status may go stale | once now − `last_seen` > 45 (§9.4); at exactly 45.0 s the reported status still counts |
| a message expires; a conversation ends | when now ≥ `expires_at` |
| a receipt may be deleted | when `updated_at` < now − 604800 |
| a personal invitation can be redeemed | while now < `expires_at` |
| an event admits | while it is not revoked, now < `expires_at`, and `uses` < `max_uses` |

## 17. Persistence and migration

Checks: X01, X02, X03, X04, X05, X06, X07, X08, X09, X10, X11, X12, X13, X14, X15, X16, X17, X20, X21, X22, X23, X24, X25, X26, X27, X28, X29.

### 17.1 What a server must preserve

Everything in this table MUST survive a server restart, leases included (`lease_until` is honoured across a restart),
and a new or migrated server MUST carry it over unchanged, so that existing devices keep working without enrolling or
registering again. Nothing a client relies on may live only in memory. **Reference:** all state is in one SQLite
database in its state directory; only configuration is held in memory.

| Data | Why |
|---|---|
| `server_id` | clients pin it at enrolment; `rehome` and service retirement receipts compare it |
| device token digests and their principals | tokens never expire (§4.2); each must keep authenticating its principal |
| principals: id, account, label, metadata, revoked flag | identity and attribution in snapshots and envelopes |
| registrations: id, `(principal, session_key)`, name, kind, description, status, `last_seen`, epoch, retirement | clients store the id and the epoch, and refuse an epoch that goes backwards |
| buses and owners, account memberships, grants, agent memberships | access and reachability |
| conversations: participants, bus, deadline, closed flag, participant generations | the reply windows that clients hold open |
| messages: status, detail, lease, `lease_until`, timestamps, conversation, `in_reply_to`, `correlation_version`, participant generations | receipts, redelivery, and replies to messages already fetched |
| the queue order of undelivered messages | per-recipient order (§10.2) |
| reply `request_id` replay records; service fences and service request records | §10.4, §12 |
| personal invitations, event records and event joins | outstanding invitations, use counts and removals |
| chats, chat messages and fetch records; sign-in handoff records | §14 |

### 17.2 Migrating from the reference broker

- Import the reference's tables: `meta` (`server_id`), `principals`, `tokens`, `browser_credentials`, `buses`,
  `bus_ownership`, `account_memberships`, `grants`, `invites`, `event_invites`, `event_joins`, `agents`,
  `memberships`, `conversations`, `messages`, `outbound_queue` (the queue order), `reply_requests`, `service_fences`,
  `service_requests`, `human_chats`, `human_chat_messages`, `human_chat_seen` and `sso_replays`. Secrets appear there
  only as SHA-256 digests.
- The operator principal `admin` and its token digests are not device credentials: do not import them, and configure
  the new server's operator token as §4.3 describes.
- Messages created by brokers older than 0.6.1 carry `correlation_version` 0, and messages older than conversations
  themselves have a `c_legacy_<message id>` conversation. They MUST keep working: they are delivered, receipted and
  answerable as before.
- The suite's group X checks a migration (§20.6).

### 17.3 Client-side state that depends on the server

Per hub, clients keep the origin, device token, principal and `server_id`; each registration's id, buses, reply-window
end, epoch and fence protocol; the epochs returned by retirements; the ids of messages already delivered (for 2 days);
and service jobs keyed by message id. A client cannot repair any of these if the server changes the values they refer
to.

## 18. Conformance test hooks

Checks: none.

A server under test exposes a controllable clock and, optionally, a restart, so that the suite can test leases,
liveness, expiry, retention and persistence without waiting. The hooks are served on a separate, test-only listener (a
port, or a path prefix that exists only in a test configuration) and MUST NOT be reachable in production. A server
MUST NOT enable them by default, and SHOULD compile them out of, or refuse them in, every production configuration.
The suite is given the hooks' base URL with `--clock-url`, and every path below is relative to it. **Reference:**
`scripts/bus-test-clock.py` runs the unmodified broker with an injected clock and serves the hooks on a separate
loopback port.

### 18.1 Endpoints

| Hook | Request | Response | Semantics |
|---|---|---|---|
| `GET /now` | none | `{"now": <number>}` | the server's current time, in the Unix seconds it uses for every time-dependent rule |
| `POST /advance` | `{"seconds": <number>}`, at least 0 | `{"now": <number>}`, the new time | the server's time moves forward by `seconds` at once, for every request that starts afterwards; a negative or non-numeric value, or a boolean, is 400 (**Reference:** at most ten years per call) |
| `POST /restart` (optional) | `{}` | `{"restarted": true}` | answered once the server has rebuilt all in-memory state from durable storage, as a process restart would; it MUST then answer `GET /health` within 15 seconds. Unsupported: 404, and the checks that need it are skipped. |

Time under the hooks never moves backwards, and every time-dependent behaviour MUST follow the controlled clock:
leases, liveness, message, conversation and chat expiry, retention, invitation and event expiry, sign-in handoff and
view windows, and every timestamp in responses.

## 19. Versioning and compatibility

Checks: C10, C20.

### 19.1 One endpoint, union contract

There is one endpoint, `/v1`, with no version header and no negotiation. A server cannot tell client versions apart,
so it MUST serve the union of what every released client sends and expects: every operation of §1.2, every request
member that any version sends (each optional where older clients omit it), and every response member that any version
reads. The only in-band markers are `correlation_version` in envelopes and receipts, and `protocol` and
`fence_protocol` (`service-fence/epoch-v1`) on fenced registrations and messages.

### 19.2 What each version uses

| Client | Operations called | Wire changes |
|---|---|---|
| 0.6.0 | `redeem`, `device`, `identify`, `register`, `create`, `heartbeat`, `poll_device`, `ack`, `send`, `reply`, `receipt`, `leave`, `snapshot`, `invite`, `invite_revoke`, `revoke` | reads only `id` and `buses` from registration results, and `conversation_expires_at` from sends |
| 0.6.1 | adds `retire`, `service_fence_status`, `service_fence_retire` | adds service registration, epochs, `service_epochs` selectors, reply `request_id` and the correlation members |
| 0.7.0 | as 0.6.1 | none; heartbeats move from every 2 s to on change or about every 14 s |
| 0.7.1 | as 0.6.1 | none; the changes are in the client only |
| deployed service clients | `register`, `heartbeat` (every 30 s), `poll`, `ack`, `send`, `reply`, `leave` | rely on the request form of §3.3, `request_id` on every `send` and `reply`, the envelope checks of §10.7 and the refusal texts of §5.6 |

The browser dashboard and chat bridge use the operations of §13 and §14.

### 19.3 Rules for change

- New request members MUST be optional, and new response members additive (§2.4). An existing member MUST NOT be
  removed, renamed or retyped, and an existing code MUST NOT change its meaning.
- A new operation MAY be added. After authentication (§4.1), a server MUST answer an operation it does not implement
  with 400 `invalid_request`, and SHOULD use exactly the text "unknown operation". A client MAY treat that refusal,
  recognised by that text, as "not supported" and nothing more. A browser reader that is not an administrator reader
  gets 403 instead for any operation that §14.4 does not allow it, an unknown one included.
- Additive changes are published as revisions of this document and keep `/v1`. A change that breaks a requirement of
  this document needs a new endpoint name and a new version of this specification.

### 19.4 Future extensions (informative)

Nothing in this subsection is part of the contract; clients MUST NOT assume it.

- Proposed additive v1 changes (§19.3): an optional `poll_device` member letting a service agent take more than one
  message per call (a server that ignores it keeps §10.5's one envelope per recipient, within the cap of §3.4); and an
  operation exporting receipts in pages (clients detect its absence by "unknown operation").
- Candidates for a later revision: mailboxes with a hold operation; per-agent credentials and further agent kinds;
  further heartbeat members.
- Adding a value to a closed set (agent kind, `sender.kind`, receipt status) is not additive: released clients
  validate these sets and drop what they do not know.

## 20. Running the conformance suite

Checks: none.

`scripts/bus-conformance.py` is a black-box suite. It speaks only HTTP to the server under test and to the hooks of
§18, uses only the Python 3 standard library, and runs under `python3 -I`. Every check creates its own uniquely named
buses, accounts, devices and agents, and revokes the devices it enrolled when it ends, so the suite can run repeatedly
against one disposable server, one run at a time. It uses the operator token and leaves buses and principals behind:
run it only against a disposable test instance, never against a production server. One full run creates about 200
principals and 31 buses, which stay counted against the reference limits; use a fresh instance after a few runs.

### 20.1 Against the reference broker

`scripts/bus-test-clock.py` runs the reference broker on loopback, with a temporary state directory and the hooks of
§18. It writes one JSON line with `url`, `admin_token`, `clock_url`, `state_dir` and `pid`, and serves until it is
interrupted:

```bash
rm -f ready.json
python3 scripts/bus-test-clock.py --ready-file ready.json & WRAPPER=$!
until [ -s ready.json ]; do sleep 0.1; done
read -r URL TOKEN CLOCK < <(python3 -c 'import json; r = json.load(open("ready.json")); print(r["url"], r["admin_token"], r["clock_url"])')
python3 -I scripts/bus-conformance.py --url "$URL" --admin-token="$TOKEN" --clock-url "$CLOCK"
kill "$WRAPPER"
```

Write secrets as `--admin-token=VALUE` and `--gateway-secret=VALUE`: a generated token can begin with `-`, which would
otherwise be read as an option. `--frozen` holds the wrapper's clock still except for `/advance`; `--state-dir DIR`
reuses a state directory, `--keep` keeps a temporary one, `--start T` sets the clock's first reading, and `--lib DIR`
imports the broker from another `lib/` directory. `--env KEY=VALUE` configures the broker before it starts. For gateway
mode with the chat readers of §20.6, start the wrapper with the gateway configuration, read `ready.json` as above, and
run the suite with the matching options. The reference broker requires the gateway credential on every route, so the
suite is told so with `--gateway-required-everywhere`:

```bash
SECRET=$(python3 -c 'import secrets; print(secrets.token_urlsafe(36))')
rm -f ready.json
python3 scripts/bus-test-clock.py --ready-file ready.json --env BUS_GATEWAY_SHARED_SECRET="$SECRET" \
    --env BUS_OPENWEBUI_READERS=1 \
    --env BUS_CHAT_READERS='{"owui.4f9a3c1e-0b6d-4e2a-9c7f-1d2e3f4a5b6c": {"identity": "conformance-chat-a", "buses": ["general"]}, "conformance-web-a": {"identity": "conformance-chat-a", "buses": ["general"]}, "owui.7c1d2e3f-4a5b-4c6d-8e9f-0a1b2c3d4e5f": {"identity": "conformance-chat-b", "buses": ["general"]}}' & WRAPPER=$!
until [ -s ready.json ]; do sleep 0.1; done
read -r URL TOKEN CLOCK < <(python3 -c 'import json; r = json.load(open("ready.json")); print(r["url"], r["admin_token"], r["clock_url"])')
python3 -I scripts/bus-conformance.py --url "$URL" --admin-token="$TOKEN" --clock-url "$CLOCK" \
    --gateway-secret="$SECRET" --gateway-required-everywhere \
    --chat-reader owui.4f9a3c1e-0b6d-4e2a-9c7f-1d2e3f4a5b6c=conformance-chat-a \
    --chat-reader conformance-web-a=conformance-chat-a \
    --chat-reader owui.7c1d2e3f-4a5b-4c6d-8e9f-0a1b2c3d4e5f=conformance-chat-b
kill "$WRAPPER"
```

`scripts/test-bus-conformance.py` runs the suite in these ways: twice against one broker and once more without the
clock hook; once in gateway mode, with `--gateway-required-everywhere`; through a migration cycle of one seeding run
and two verification runs (§20.6); once against a server that answers 200 `{"ok": true}` to everything, which must be
RED without any ERROR; and against small fake servers and clock hooks that each pin one of the suite's own rules: the
response invariants of §20.4, `--strict`, and the not-applicable checks of §20.5.

### 20.2 Against any server

```sh
python3 -I scripts/bus-conformance.py --url http://127.0.0.1:7433 \
    --admin-token-file ./operator.token --clock-url http://127.0.0.1:7434
```

Without `--clock-url`, the checks that need the clock or a restart are skipped. Checks that need time to pass run
last, after every check that does not. Passing the suite is necessary for conformance, not sufficient: a conforming
server reports GREEN with `--strict` and `--clock-url`, with `--client-lib` for each released client (0.6.0, 0.6.1,
0.7.0 and 0.7.1), and, if it offers gateway mode, with `--gateway-secret` and its reader configuration (§20.6), adding
`--gateway-required-everywhere` when it requires the credential on every route (§14.1). Its clock hook supports
`/restart`, or a migration to it is verified with `--seed-in`, so that the JSON report shows `claim_complete` true
(§20.5).

### 20.3 Options

| Option | Purpose |
|---|---|
| `--url URL` | the server under test (required) |
| `--admin-token=T`, `--admin-token-file F` | the operator token, or the variable `BUS_CONFORMANCE_ADMIN_TOKEN` |
| `--clock-url URL` | the hooks of §18 |
| `--gateway-secret=S` | the gateway credential, sent on every request as a gateway would; enables group B |
| `--gateway-required-everywhere` | the server requires the gateway credential on `/v1` and `GET /health` too (§14.1); enables the checks of that choice |
| `--chat-reader LOGIN=IDENTITY` | a reader the server grants human chat as IDENTITY; repeatable, or `BUS_CONFORMANCE_CHAT_READERS=login=identity,…` (§20.6) |
| `--scoped-reader LOGIN` | a reader that receives a view assertion (§14.2); repeatable. By default, every login of the form `owui.` + a canonical UUID (§20.6) |
| `--chat-bus BUS` | the bus those chat grants name: `general` by default, or `BUS_CONFORMANCE_CHAT_BUS` |
| `--ungranted-reader LOGIN` | a reader the gateway authenticates that has no chat grant: `conformance-nochat` by default, or `BUS_CONFORMANCE_UNGRANTED_READER` |
| `--users a,b,…` | the account handles the server accepts for invitations, when it has an account list, or `BUS_CONFORMANCE_USERS` (§20.6) |
| `--client-lib DIR` | a COM8 `lib/` directory whose released client C10 to C13 drive |
| `--seed-out PATH`, `--seed-in PATH` | group X: write a manifest before a migration, then verify it against the migrated server (§20.6) |
| `--only`, `--skip` | comma-separated groups (`T`) or check ids and prefixes (`M07`), in either case |
| `--strict` | known defects count as ordinary checks, and an unexpected SKIP fails (§20.5) |
| `--strict-wording` | a refusal text that differs from §5.6 FAILs; without it, it is a NOTE (§20.4) |
| `--extra FILE` | load more checks (§20.5); repeatable |
| `--json PATH` | write a JSON report (§20.5) |
| `--list`, `--verbose` | list the selected checks with their needs, `spec=` section and requirement; add tracebacks to ERROR results |

### 20.4 Statuses and exit codes

| Status | Meaning |
|---|---|
| PASS | the server met the requirement |
| FAIL | the server violated it |
| ERROR | the check itself broke, or the server stopped answering or sent something the check could not read |
| SKIP | a hook or configuration the check needs is absent, and the detail names the option that provides it; or a capability the run configured turned out to be absent, which makes the check not applicable (§20.5) |
| XFAIL, XPASS | a check marked as a known defect failed, or passed, without `--strict`; an error stays ERROR |

A refusal whose text differs from §5.6 is reported as a NOTE: printed, and listed under `notes` in the JSON report.
A NOTE never fails a run unless `--strict-wording` is given, which makes it a FAIL.

Besides its own assertions, every check applies these invariants to the `/v1` and `/_bus/*` responses it receives: the
body is at most 2 MiB; a 200 is a JSON object with `"ok": true`; and any other status, except an empty 503, carries an
error object of §5.1 of at most 64 KiB whose `code` matches `^[a-z_]{1,40}$` and whose status matches that code
(§5.2). The exit status is 0 when no check failed or errored (GREEN) and 1 when one did (RED). It is 2 for a usage or
configuration error, found before any check runs: no operator token without `--list`; an empty selection; an
`--extra` module that cannot be loaded; an unreadable or unwritable `--seed-in`, `--seed-out`, `--json` or
`--admin-token-file`; a server whose `/health` cannot be reached, answers 5xx or answers 401 ("check
--gateway-secret"); or an operator `snapshot` that is not ok or not `is_admin` ("check --admin-token"). A run also
stops with 2 when a fixture's `redeem`, `create` or `invite` gets 429 ("the server's fixture budget is exhausted; use
a fresh server").

### 20.5 Strict mode, extra checks and the JSON report

A check can be registered with `known_defect=` naming an implementation known to fail it. Without `--strict` it
reports XFAIL or XPASS and cannot make the run RED; with `--strict` it is an ordinary check, and a claim of
conformance uses `--strict`. With `--strict`, a check that SKIPs at run time although every need it declares is met
also FAILs, unless a capability the run configured turned out to be absent: a clock hook that answers `/restart` with
404 (§18.1), or a client release without the feature. Such a check is *not applicable*: it SKIPs even with
`--strict`, and so do the later checks that need the same capability.

`--extra FILE` loads a Python module and calls its `register(conformance)` with the suite module, so that it can add
checks with the built-in API: the `check(id, title, needs=…, known_defect=…, spec=…)` decorator; the `Ctx`
fixtures (`ctx.device()`, `ctx.agent()`, `ctx.identify()`, `ctx.send()`, `ctx.poll()`, `ctx.ack()`, `ctx.receipt()`,
`ctx.clock`, `ctx.now()`, `ctx.restart()`, `ctx.configured_users()`, `ctx.pick_user()`, `ctx.gateway_headers()`); the
request helpers (`ctx.call()`, `ctx.ok()`, `ctx.err(token, op, code, http_status=…, phrase=…)`, `ctx.raw()`,
`ctx.post_oversized()`, `ctx.check_response()`); and `short()`, `expect_refused()`, `expect_ok()`, `fail`, `expect`
and `Skip`. A check's `spec=` names the section of this document that it pins, and each section's "Checks:" line lists
the checks that name it.

`--json PATH` writes an object with `suite_version`, `url`, `started`, `finished`, `strict`, `strict_wording`,
`clock`, `gateway`, `gateway_everywhere`, `chat`, `seed_in` (true for a `--seed-in` run), `counts` (status to number),
`green`, `not_applicable`, `claim_complete`, `notes` (§20.4) and `results`.

- `not_applicable` lists the ids of the checks that were not applicable, in the order they ran.
- `claim_complete` is false when a persistence check (S28, X01 to X17) was not applicable and the run was not a
  `--seed-in` run: such a run has shown nothing about persistence and cannot support a claim of conformance. It
  covers only that; `strict`, `clock` and `gateway` show the other conditions of §20.2.
- Each result has `id`, `group`, `title`, `status`, `detail`, `ms`, `known_defect`, `spec`, `requirement` (the
  check's one-sentence requirement) and `notes` (its NOTEs).

### 20.6 Readers, accounts and migration

- **Chat readers.** Group B needs `--gateway-secret`; without it only B01 runs. The chat checks also need readers that
  the server grants human chat on the chat bus, given as `--chat-reader LOGIN=IDENTITY`. Readers that share an
  identity share its inbox. The suite sends a current view assertion, minted on the server's clock, to each scoped
  reader: the logins named with `--scoped-reader`, or by default every login of the form `owui.` + a canonical UUID,
  as the reference's group-view readers are (§14.2). A few checks need readers of two identities, two readers of one
  identity, or a group-view reader, and SKIP without them. The reference broker matches the readers of
  §20.1 when it is configured with `BUS_GATEWAY_SHARED_SECRET`, `BUS_OPENWEBUI_READERS=1` and the `BUS_CHAT_READERS`
  shown there. It keeps up to 128 chats per identity for 30 days, and a run without the clock hook opens about 13 per
  identity, so a long-lived server needs more identities.
- **Accounts.** A server with a configured account list accepts invitations only for its accounts. Name them with
  `--users a,b,…`: fixtures take them in turn, and a check that needs two different accounts SKIPs with only one.
  Without `--users`, every fixture gets an account handle of its own.
- **Migration.** Run the suite with `--seed-out PATH` against the old server: X20 records what it creates, from devices
  and registrations to queued, answered and leased messages, invitations, an event join and a service fence. Seeding
  and verification runs never advance the clock (checks that need it SKIP), so nothing ages the manifest. The manifest
  holds device tokens and invitation secrets: the suite writes it readable by its owner only; treat it as a secret.
  After the migration, start the new server with a clock no earlier than the old server's last reading, then run the
  suite with `--seed-in PATH` against it: X21 to X29 check that it still honours the manifest without any device
  enrolling again. Verification can be repeated.

### 20.7 Groups

Each check's `spec=` names the section it pins. The groups map onto this document as follows; checks that need time or
a restart declare `needs=("clock",)` or `needs=("restart",)` and use §18.

| Group | Checks | Covers | Sections |
|---|---|---|---|
| T | 21: T01 to T21 | transport: framing, authentication, errors | §3, §4, §5, §15 |
| E | 28: E01 to E28 | enrolment and invitations | §4, §7, §8, §15, §16 |
| R | 22: R01 to R22 | registration, ownership and liveness | §8, §9, §10, §15 |
| M | 29: M01 to M29 | messaging and receipts | §8, §10, §11, §15, §16 |
| S | 31: S01 to S31 | service fences | §12 |
| B | 42: B01 to B42 | browser and chat bridge | §14 |
| X | 27: X01 to X17, X20 to X29 | persistence and migration | §17 |
| C | 26: C01 to C08, C10 to C13, C20 to C27, C30 to C35 | client compatibility: snapshot shape and privacy, released clients, deployed service clients, request members that newer clients add | §2, §3, §5, §8, §9, §10, §13, §16, §19 |

### 20.8 Known reference deviations

The reference broker 0.7.1 does not yet meet these requirements, and where it differs this document governs:

- the response cap of §3.4, for `poll_device`, `snapshot` and `members`;
- refusing a configuration that sets the per-principal active quota below 128 (§9.1);
- retaining a fenced registration as long as its fence (§12.1);
- the §5.2 statuses of the refusals of `GET /_bus/session` (§14.3);
- refusing every malformed chat-bridge request as §14.6 requires.

The suite marks its checks of the fenced registration (S29) and of the `GET /_bus/session` statuses (B42) as known
defects of the reference broker, so a claim of conformance, which uses `--strict` (§20.5), requires passing them.
