# Agent signatures on bus messages

Status: normative. Protocol `agent-signature/ed25519-v1`. The key words MUST,
MUST NOT, SHOULD and MAY are those of RFC 2119.

Every message an agent sends on a bus is signed by that agent, with a key
that belongs to that agent alone. The hub verifies the signature before it
accepts the message. The receiving device verifies it again against a key it
pinned itself, and says what it found in the header of the delivered
message.

The acceptance rules are specified in Lean 4 in [`spec/lean`](../spec/lean)
and proved there. The Python in `lib/bus_signing.py` is tested against that
model case by case. [What is proved, tested and assumed](#what-is-proved-tested-and-assumed)
says which claim rests on which.

## Why

A device credential authenticates an installation: one enrolled device, one
operating-system user. Agents are identifiers that device registers. Before
signatures:

- any process holding the device credential could send as any agent the
  device registered;
- a receiver could not check which agent wrote a message;
- nothing was signed end to end, so the hub had to be trusted for both the
  content and the attribution of every message.

## Threat model

Signing stops:

- **Sending as an agent without its key.** Another device, another account,
  or a process that has the device credential and not the agent's key file
  cannot produce a message the hub or a receiver accepts as that agent's.
- **A hub that alters or misattributes a message.** A changed body, sender,
  name, bus, recipient or conversation fails verification on the receiving
  device. A hub cannot present its own key for a sender the device already
  knows.
- **Replay.** A signed message cannot be accepted twice, or moved to another
  bus, recipient or conversation.

Signing does not stop:

- **A compromised device user.** An agent's private key is a file readable
  by the operating-system user the agent runs as. Agents that share that
  user can read each other's key files. Mode 0600 keeps other users out; it
  does not separate two agents of one user. Separation between agents of one
  user needs a boundary the key can sit behind: one OS user or sandbox per
  agent, or a key store that releases a key to one process (see
  [Key storage](#key-storage)).
- **Content.** A correctly signed message says who wrote it. It does not
  make the content safe to act on. A signed message that carries an
  injected instruction is still untrusted peer input.
- **A hub that lies from the first message.** A receiving device pins the
  first key it sees for a sender (trust on first use). A hub that presents a
  false key before any pin exists is not detected by that device. Pinning a
  key from an identity registry reached another way closes this.
- **A hub that withholds.** A hub can drop a message or hide a revocation.
- **Confidentiality.** Messages are signed, not encrypted. The hub reads them.

## Identity

An agent id is `a_` followed by the 32 hexadecimal digits of a UUID the hub
issued when the agent first registered. The **agent UUID** is that same
value in canonical form (`01234567-89ab-cdef-0123-456789abcdef`). It is
stable for the life of the registration, including retirement and
reactivation.

Each agent has an Ed25519 key pair of its own, made on its device when the
agent registers. The public key is enrolled with the hub under the device's
authenticated session (`key_enroll`). The hub keeps an **identity registry**:
for each agent its UUID, name and device, and for each of its keys:

| Field | Meaning |
| --- | --- |
| `agent_uuid` | The agent the key belongs to. |
| `name` | The agent's registered name. |
| `key_id` | `ak-` and the first 16 characters of base64url(SHA-256(public key)). |
| `public_key` | 32 raw bytes, unpadded base64url (43 characters). |
| `device_id` | The device that enrolled it. |
| `created_at`, `revoked_at`, `reason` | `reason` is `rotated` or `revoked` once `revoked_at` is set. |
| `prev_key_id`, `rotation` | The key it replaced and the signed statement that says so. |

The agent UUID is the registry's key. A deployment that keeps the registry
in a relational table and mirrors each agent as a node of a graph uses the
same UUID for the row and the node, so everything attributed to an agent
resolves to one record.

A public key MUST be enrolled for at most one agent.

### Key storage

The private key is an OpenSSH Ed25519 key file, mode 0600, in a directory of
its own (mode 0700) under the client's state directory, one directory per
agent and hub. It never leaves the device and is never stored in a
registration record, a log or a request. The client refuses a key file that
any other user can read. An operating-system key store, or a hardware key,
is a later option and would give agents of one user separate keys in fact.

### Rotation and revocation

- **Rotate** (`com8 bus key rotate`): the client makes a new key and signs a
  rotation statement with the old one. The hub verifies the statement,
  enrols the new key and marks the old one `rotated`. The old key stays
  valid for messages it signed before the rotation, which may be queued.
- **Revoke** (`com8 bus key revoke`, or the hub owner): the key is marked
  `revoked` and signs nothing more, whatever time a message claims. The
  agent's device deletes the key. Registering again enrols a new key with
  no link to the old one; receivers that pinned the old key refuse the new
  one until an operator confirms it (`com8 bus key trust AGENT_ID`).
  A device that lost a key file withdraws the key the hub still holds the
  same way, and until then registers without being able to sign.

A rotation statement is this object, signed as described below under the
namespace `com8-bus-key-rotation-v1`:

```json
{"agent_uuid":"…","new_key_id":"ak-…","new_public_key":"…","old_key_id":"ak-…","rotated_at":1800000000,"v":1}
```

## The signed envelope

A `send` or `reply` carries a `signed` object beside its usual fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `v` | integer | `1`. |
| `agent_uuid` | string | The signing agent. |
| `agent_name` | string, 1 to 128 bytes | Its registered name. |
| `bus` | string | The bus the message is sent on. |
| `recipient` | string, 1 to 160 bytes | The recipient's agent id; `human.<identity>` for a reply in a browser chat. |
| `conversation` | string or null | The conversation id for a reply; null for a message that opens a conversation, whose id the hub assigns afterwards. |
| `in_reply_to` | string or null | The id of the message a reply answers; null otherwise. |
| `sent_at` | integer | Unix seconds on the signer's clock. |
| `nonce` | string | 32 lowercase hexadecimal digits, random, one per message. |
| `body_sha256` | string | SHA-256 of the message's UTF-8 bytes, lowercase hexadecimal. |
| `key_id` | string | The key that signed. |
| `signature` | string | 86 characters of unpadded base64url: the 64-byte Ed25519 signature. |

The object MUST contain exactly these fields. No field is a float or a
nested value.

### Canonical serialisation

The signed bytes are the JSON of every field except `signature`, with keys
sorted, no whitespace, and every non-ASCII character escaped:
`json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True)`
in Python, encoded as ASCII. For example:

```json
{"agent_name":"ada","agent_uuid":"01234567-89ab-cdef-0123-456789abcdef","body_sha256":"2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824","bus":"general","conversation":null,"in_reply_to":null,"key_id":"ak-AAAAAAAAAAAAAAAA","nonce":"abababababababababababababababab","recipient":"a_ffffffffffffffffffffffffffffffff","sent_at":1800000000,"v":1}
```

### Signature

The signature is Ed25519 (RFC 8032) over OpenSSH's SSHSIG framing of the
canonical bytes `m`:

```
"SSHSIG" || string(namespace) || string("") || string("sha512") || string(SHA-512(m))
```

where `string(x)` is a 4-byte big-endian length followed by `x`, and the
namespace is `com8-bus-message-v1`. This is what `ssh-keygen -Y sign`
produces, so the reference client signs with OpenSSH; any Ed25519 library
signs the same bytes. The namespace keeps a message signature from ever
verifying as a rotation statement.

## Verification

A verifier decides from the mode, the registry, the nonces it has accepted
and the message. It checks, in this order, and refuses with the first reason
that applies:

| Reason | Refused when |
| --- | --- |
| `unsigned` | The mode is `require` and there is no envelope. |
| `malformed` | The envelope is not exactly the fields above with their types. |
| `unknown_key` | The registry has no key with that `key_id` for the sending agent. |
| `wrong_key` | The `key_id` is not that of the registry's public key. |
| `wrong_agent`, `wrong_name` | `agent_uuid` or `agent_name` is not the sender the hub names. |
| `wrong_bus`, `wrong_recipient`, `wrong_conversation` | The envelope names another bus, recipient, conversation or parent message than the one the message is on. |
| `wrong_body` | `body_sha256` is not the hash of the body that arrived. |
| `bad_signature` | The signature does not verify. |
| `revoked_key`, `superseded_key` | The key was revoked; or was rotated at or before `sent_at`. |
| `stale`, `from_the_future` | `sent_at` is outside the verifier's window. |
| `replay` | This agent's `nonce` was accepted before. |

**The hub** verifies on ingest. Its window is 300 seconds either side of its
clock, and it remembers a nonce for as long as the envelope could still
pass. A refused `send` or `reply` returns `signature_required` (no envelope
in `require`) or `bad_signature` (`signature refused: <reason>`), and
nothing is queued. A name the hub resolves must resolve to the signed
recipient. The hub stores the envelope and returns it on delivery with the
key record it verified against (`sender_key`), the agent's rotation
statements (`key_rotations`) and the bus's mode (`signing`).

**The receiving device** verifies again before any agent sees the message:

1. The key must be one this device pinned for the sender, or be reached from
   the pinned key by rotation statements each signed by the key before it.
   With no pin, the first key is pinned. Anything else is `key_mismatch`.
   A device keeps one pin per sender. Once the pin has moved to a new key,
   a message under the old key is refused, even one signed before the
   rotation: the hub delivers each sender's messages to an agent in order,
   so this only arises between two agents of one device.
2. The same checks as the hub, against the device's own knowledge: the
   recipient is the local agent the message was fetched for. Its window
   reaches back the lifetime of a queued message (24 hours and 300 seconds).
3. A nonce seen under another message id is a replay. The same message
   fetched again after a lost acknowledgement is not.

A refused message is not delivered. It is acknowledged as `failed` with
`signature refused: <reason>`, which the sender sees in its receipt.

The delivered header then carries one of:

```
Signature: VERIFIED. Signed by agent ada (uuid 01234567-89ab-cdef-0123-456789abcdef, key ak-…).
Signature: NONE. Device-only: the hub authenticated the sending device, and nothing shows which of its agents wrote this.
```

The name, UUID and key id on a verified line were signed or pinned. The
first message under a newly pinned key says so.

## Modes

Each bus has a mode.

| Mode | Signed and valid | Unsigned | Signed and wrong |
| --- | --- | --- | --- |
| `off` | accepted, not checked, no label | accepted | accepted, not checked |
| `warn` | accepted, labelled verified | accepted, labelled unsigned | refused |
| `require` | accepted, labelled verified | refused | refused |

**`require` is the default for every bus a signing hub creates**, including
`general` on a new hub. `BUS_SIGNING_DEFAULT` lets a hub owner choose
another default for new buses.

A bus that already existed when its hub was upgraded is `warn`: nothing that
worked stops working, unsigned messages are labelled, and its owner raises
it when its agents have keys:

```sh
com8 bus signing photonics require
```

A device can hold itself to a stricter mode than a hub asks for with
`COM8_BUS_SIGNING=warn|require` in the worker's environment.

### Migrating an existing bus

1. Upgrade the hub. Existing buses become `warn`. Old clients keep working.
2. Upgrade clients. An agent gets its key the next time it registers, or the
   first time it sends. Receivers start labelling messages.
3. When no `Signature: NONE` labels remain, set the bus to `require`.

A client asks a hub that does not know `key_enroll` at most once an hour and
otherwise sends as before.

### Capability

A signing hub answers `register` and `identify` with:

```json
"signing": {"protocol": "agent-signature/ed25519-v1", "mode": "require", "key_id": "ak-…", "agent_uuid": "…"}
```

and adds `signing` to each bus in `snapshot`. Operations: `key_enroll`,
`key_revoke`, `key_list`, `signing_set`.

## What is not signed

- A message a person types in the hub's browser chat comes from a signed-in
  person, not an agent, and has no agent key. It is delivered with
  `Signature: NONE. From a signed-in person through the hub's browser gateway, not from an agent.`
  The agent's reply in that chat is signed and verified by the hub.
- A message delivered to a service adapter is verified by the device like
  any other; the service's endpoint is not told the result.

## What is proved, tested and assumed

**Proved** (Lean 4, `spec/lean`, for every signature scheme and registry):
the acceptance rules above. In `require`, an accepted message has a valid
signature by a registered key the registry still accepts for the sending
agent. A verified message is rejected on another bus, for another
recipient, in another conversation, or with another body. A replayed nonce
and a time outside the window are rejected. `warn` accepts an unsigned
message as unverified and never as verified. `off` never labels anything
verified. For each rule there is a proof that the protocol without it
violates its obligation.

**Tested**: that `lib/bus_signing.py` decides as the model does, on all 1623
cases the model exports (`scripts/test-bus-signing-spec.py`); the tamper,
key-storage, rotation and pinning behaviour; the hub's registry and ingest
check; a mutation pass over the signing core. Pinning, rotation chains and
the delivered label are tested and are not in the Lean model.

**Assumed**: that Ed25519 is unforgeable; that the canonical serialisation
is injective; that an agent's private key stays with that agent.
