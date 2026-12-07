import Com8Signing.Mutants
/-
The table of cases that ties the implementation to this model. Every
combination of mode, registry state, tampering, time and replay is decided
here by `accepts Policy.spec`, and exported as one JSON object per line. The
implementation builds the same situation with real keys and must return the
same decision and the same reason on every line (scripts/test-bus-signing-spec.py).
-/
namespace Com8.Signing.Cases

inductive RegistryKind where
  | active | unknown | revoked | rotatedAfter | rotatedBefore | shared
  deriving DecidableEq, Repr

inductive Tamper where
  | none | agent | name | bus | recipient | conversation | inReplyTo | body | signature
  deriving DecidableEq, Repr

inductive Time where
  | ok | edgePast | stale | edgeFuture | future
  deriving DecidableEq, Repr

structure Case where
  mode : Mode
  signed : Bool
  registry : RegistryKind
  tamper : Tamper
  time : Time
  replay : Bool

def now : Nat := 1000000
def window : Nat := 300

def sentAt : Time → Nat
  | .ok => now
  | .edgePast => now - window
  | .stale => now - window - 1
  | .edgeFuture => now + window
  | .future => now + window + 1

def env (c : Case) : Envelope :=
  { agent := 1, name := 2, bus := 3, recipient := 4, conversation := some 11, inReplyTo := some 12,
    sentAt := sentAt c.time, nonce := 9, bodyHash := 5, keyId := 7 }

def ctx (c : Case) : Context :=
  let x : Context := { sender := 1, name := 2, bus := 3, recipient := 4, conversation := some 11,
                       inReplyTo := some 12, bodyHash := 5 }
  match c.tamper with
  | .agent => { x with sender := 6 }
  | .name => { x with name := 96 }
  | .bus => { x with bus := 97 }
  | .recipient => { x with recipient := 98 }
  | .conversation => { x with conversation := some 99 }
  | .inReplyTo => { x with inReplyTo := none }
  | .body => { x with bodyHash := 95 }
  | _ => x

def record (c : Case) : Option (KeyRecord Nat) :=
  match c.registry with
  | .unknown => none
  | .active | .shared => some { key := 42, revokedAt := none, rotated := false }
  | .revoked => some { key := 42, revokedAt := some (sentAt c.time + 1), rotated := false }
  | .rotatedAfter => some { key := 42, revokedAt := some (sentAt c.time + 1), rotated := true }
  | .rotatedBefore => some { key := 42, revokedAt := some (sentAt c.time), rotated := true }

def state (c : Case) : State Nat :=
  { registry := fun agent keyId =>
      if keyId = 7 ∧ (agent = 1 ∨ c.registry = .shared) then record c else none
    seen := if c.replay then [((ctx c).sender, 9)] else []
    now := now, past := window, future := window }

def msg (c : Case) : Msg (Nat × Envelope) :=
  { env := if c.signed then some (env c, (if c.tamper = .signature then 41 else 42, env c)) else none
    ctx := ctx c }

def decision (c : Case) : Decision := accepts Policy.spec toy c.mode (state c) (msg c)

def all : List Case := Id.run do
  let mut out := []
  for mode in [Mode.off, .warn, .require] do
    out := out ++ [{ mode, signed := false, registry := .active, tamper := .none, time := .ok, replay := false }]
    for registry in [RegistryKind.active, .unknown, .revoked, .rotatedAfter, .rotatedBefore, .shared] do
      for tamper in [Tamper.none, .agent, .name, .bus, .recipient, .conversation, .inReplyTo, .body, .signature] do
        for time in [Time.ok, .edgePast, .stale, .edgeFuture, .future] do
          for replay in [false, true] do
            out := out ++ [{ mode, signed := true, registry, tamper, time, replay }]
  return out

def modeName : Mode → String
  | .off => "off" | .warn => "warn" | .require => "require"

def registryName : RegistryKind → String
  | .active => "active" | .unknown => "unknown" | .revoked => "revoked"
  | .rotatedAfter => "rotated_after" | .rotatedBefore => "rotated_before" | .shared => "shared"

def tamperName : Tamper → String
  | .none => "none" | .agent => "agent" | .name => "name" | .bus => "bus" | .recipient => "recipient"
  | .conversation => "conversation" | .inReplyTo => "in_reply_to" | .body => "body" | .signature => "signature"

def timeName : Time → String
  | .ok => "ok" | .edgePast => "edge_past" | .stale => "stale" | .edgeFuture => "edge_future" | .future => "future"

def reasonName : Reason → String
  | .unsigned => "unsigned" | .unknownKey => "unknown_key" | .wrongAgent => "wrong_agent"
  | .wrongName => "wrong_name" | .wrongBus => "wrong_bus" | .wrongRecipient => "wrong_recipient"
  | .wrongConversation => "wrong_conversation" | .wrongBody => "wrong_body"
  | .badSignature => "bad_signature" | .revokedKey => "revoked_key" | .supersededKey => "superseded_key"
  | .stale => "stale" | .fromTheFuture => "from_the_future" | .replay => "replay"

def labelName : Label → String
  | .silent => "silent" | .unverified => "unverified" | .verified => "verified"

def line (c : Case) : String :=
  let verdict := match decision c with
    | .accept l => s!"\"decision\":\"accept\",\"detail\":\"{labelName l}\""
    | .reject r => s!"\"decision\":\"reject\",\"detail\":\"{reasonName r}\""
  s!"\{\"mode\":\"{modeName c.mode}\",\"signed\":{c.signed},\"registry\":\"{registryName c.registry}\"," ++
  s!"\"tamper\":\"{tamperName c.tamper}\",\"time\":\"{timeName c.time}\",\"replay\":{c.replay},{verdict}}"

end Com8.Signing.Cases
