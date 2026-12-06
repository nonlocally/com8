/-
The model of agent signatures on bus messages (docs/BUS-SIGNING.md).

Core Lean only. Identifiers (agents, buses, conversations, nonces, hashes, key
ids) are `Nat`: any type with decidable equality would do, and nothing here
uses arithmetic on them. Times are `Nat` seconds.

What is abstract, and therefore ASSUMED rather than proved, is collected in
`Scheme` and `Unforgeable` below and nowhere else. There is no `axiom` in
this development.
-/
namespace Com8.Signing

inductive Mode where
  | off | warn | require
  deriving DecidableEq, Repr

/-- The signed fields of one message, without the signature. -/
structure Envelope where
  agent : Nat
  name : Nat
  bus : Nat
  recipient : Nat
  conversation : Option Nat
  inReplyTo : Option Nat
  sentAt : Nat
  nonce : Nat
  bodyHash : Nat
  keyId : Nat
  deriving DecidableEq, Repr

/-- What the verifier knows about a message without believing its envelope:
who the hub says sent it, where it arrived, and the hash of the body it
arrived with. -/
structure Context where
  sender : Nat
  name : Nat
  bus : Nat
  recipient : Nat
  conversation : Option Nat
  inReplyTo : Option Nat
  bodyHash : Nat
  deriving DecidableEq, Repr

/-- One key of one agent in the identity registry. -/
structure KeyRecord (κ : Type) where
  key : κ
  revokedAt : Option Nat
  /-- The key was replaced by a successor it signed for, not withdrawn. -/
  rotated : Bool

/-- A revoked key signs nothing more. A rotated key stays good for what it
signed before the rotation. -/
def KeyRecord.usable {κ : Type} (r : KeyRecord κ) (sentAt : Nat) : Bool :=
  match r.revokedAt with
  | none => true
  | some t => r.rotated && decide (sentAt < t)

/-- The registry: agent uuid and key id to that agent's key record. -/
abbrev Registry (κ : Type) := Nat → Nat → Option (KeyRecord κ)

/-- The canonical serialisation and the signature scheme, both abstract.

ASSUMPTION (structure field, not an axiom): `encode_injective`. The canonical
serialisation maps different envelopes to different byte strings. The Python
implementation is tested for it; it is not proved about the Python. -/
structure Scheme (κ σ β : Type) where
  encode : Envelope → β
  encode_injective : ∀ a b, encode a = encode b → a = b
  verify : κ → β → σ → Bool

/-- ASSUMPTION (a hypothesis of the theorems that use it, not an axiom):
existential unforgeability. A signature that verifies under a key was made
over exactly those bytes by the holder of that key, where `Signed k b` is
the fact "the holder of k signed b". Nothing in Lean proves this of Ed25519,
and it also assumes the private key stayed with the agent. -/
def Unforgeable {κ σ β : Type} (S : Scheme κ σ β) (Signed : κ → β → Prop) : Prop :=
  ∀ k b s, S.verify k b s = true → Signed k b

/-- A message as it reaches a verifier: an optional signed envelope, and the
verifier's own context. -/
structure Msg (σ : Type) where
  env : Option (Envelope × σ)
  ctx : Context

/-- The verifier's state: the registry, the (agent, nonce) pairs it has
accepted, its clock, and the window around the clock it accepts. -/
structure State (κ : Type) where
  registry : Registry κ
  seen : List (Nat × Nat)
  now : Nat
  past : Nat
  future : Nat

inductive Reason where
  | unsigned | unknownKey | wrongAgent | wrongName | wrongBus | wrongRecipient
  | wrongConversation | wrongBody | badSignature | revokedKey | supersededKey
  | stale | fromTheFuture | replay
  deriving DecidableEq, Repr

inductive Label where
  /-- Nothing is said about a signature. -/
  | silent
  | unverified
  | verified
  deriving DecidableEq, Repr

inductive Decision where
  | accept (label : Label)
  | reject (reason : Reason)
  deriving DecidableEq, Repr

/-- Which rules a decision procedure applies. `Policy.spec` is the protocol;
every other value is a mutant, kept so that each obligation can be shown to
fail without its rule (Mutants.lean). -/
structure Policy where
  agent : Bool := true
  name : Bool := true
  bus : Bool := true
  recipient : Bool := true
  conversation : Bool := true
  body : Bool := true
  signature : Bool := true
  revocation : Bool := true
  freshness : Bool := true
  replay : Bool := true
  /-- `require` refuses an unsigned message. -/
  requireSigned : Bool := true
  /-- What `warn` says about an unsigned message. -/
  warnUnsigned : Label := .unverified
  /-- What `off` says about any message. -/
  offLabel : Label := .silent

def Policy.spec : Policy := {}

/-- The first reason a signed envelope is refused, or `none`. The order is
the order of the implementation, so the two can be compared reason by reason. -/
def failure {κ σ β : Type} (p : Policy) (S : Scheme κ σ β) (st : State κ)
    (e : Envelope) (s : σ) (x : Context) : Option Reason :=
  match st.registry x.sender e.keyId with
  | none => some .unknownKey
  | some r =>
    if p.agent ∧ e.agent ≠ x.sender then some .wrongAgent
    else if p.name ∧ e.name ≠ x.name then some .wrongName
    else if p.bus ∧ e.bus ≠ x.bus then some .wrongBus
    else if p.recipient ∧ e.recipient ≠ x.recipient then some .wrongRecipient
    else if p.conversation ∧ (e.conversation ≠ x.conversation ∨ e.inReplyTo ≠ x.inReplyTo) then
      some .wrongConversation
    else if p.body ∧ e.bodyHash ≠ x.bodyHash then some .wrongBody
    else if p.signature ∧ S.verify r.key (S.encode e) s = false then some .badSignature
    else if p.revocation ∧ r.revokedAt.isSome ∧ r.rotated = false then some .revokedKey
    else if p.revocation ∧ r.usable e.sentAt = false then some .supersededKey
    else if p.freshness ∧ e.sentAt + st.past < st.now then some .stale
    else if p.freshness ∧ st.now + st.future < e.sentAt then some .fromTheFuture
    else if p.replay ∧ (x.sender, e.nonce) ∈ st.seen then some .replay
    else none

/-- The acceptance predicate: what a verifier does with a message in a mode. -/
def accepts {κ σ β : Type} (p : Policy) (S : Scheme κ σ β) (mode : Mode) (st : State κ)
    (m : Msg σ) : Decision :=
  match mode with
  | .off => .accept p.offLabel
  | .warn =>
    match m.env with
    | none => .accept p.warnUnsigned
    | some (e, s) =>
      match failure p S st e s m.ctx with
      | none => .accept .verified
      | some r => .reject r
  | .require =>
    match m.env with
    | none => if p.requireSigned then .reject .unsigned else .accept .verified
    | some (e, s) =>
      match failure p S st e s m.ctx with
      | none => .accept .verified
      | some r => .reject r

end Com8.Signing
