import Com8Signing.Obligations
/-
Refuted mutants. Each policy below is the protocol with one rule taken out,
and each theorem proves that the obligation that rule exists for is then
FALSE: a concrete message the mutant decides wrongly. An obligation that no
mutant could violate would not be saying anything.

The scheme is an ideal toy: a signature is the pair (key, bytes), so it
verifies exactly when it was made with that key over those bytes.
-/
namespace Com8.Signing

/-- An ideal signature scheme: the identity encoding and unforgeable pairs. -/
def toy : Scheme Nat (Nat × Envelope) Envelope where
  encode := id
  encode_injective := fun _ _ h => h
  verify := fun k b s => decide (s = (k, b))

/-- In the toy scheme a signature that verifies determines its key and its
bytes: the scheme is unforgeable by construction, so the assumption the
theorems make of a real scheme is one a scheme can meet. -/
theorem toy_verify_iff (k : Nat) (b : Envelope) (s : Nat × Envelope) :
    toy.verify k b s = true ↔ s = (k, b) := by
  simp [toy]

namespace Example

/-- Agent 1 holds key 42 under key id 7; agent 1 also has a withdrawn key 43
under key id 8. Nothing else is registered. -/
def registry : Registry Nat := fun agent keyId =>
  if agent = 1 ∧ keyId = 7 then some { key := 42, revokedAt := none, rotated := false }
  else if agent = 1 ∧ keyId = 8 then some { key := 43, revokedAt := some 0, rotated := false }
  else none

def st : State Nat := { registry := registry, seen := [], now := 1000, past := 300, future := 300 }

def env : Envelope :=
  { agent := 1, name := 2, bus := 3, recipient := 4, conversation := none, inReplyTo := none,
    sentAt := 1000, nonce := 9, bodyHash := 5, keyId := 7 }

def ctx : Context :=
  { sender := 1, name := 2, bus := 3, recipient := 4, conversation := none, inReplyTo := none,
    bodyHash := 5 }

/-- A correctly signed message from agent 1. -/
def good : Msg (Nat × Envelope) := { env := some (env, (42, env)), ctx := ctx }

/-- The same envelope under a signature made with another key. -/
def forged : Msg (Nat × Envelope) := { env := some (env, (41, env)), ctx := ctx }

/-- Agent 1's envelope and signature, presented as sent by agent 6. -/
def borrowed : Msg (Nat × Envelope) := { good with ctx := { ctx with sender := 6 } }

def unsigned : Msg (Nat × Envelope) := { env := none, ctx := ctx }

/-- A message signed with the withdrawn key. -/
def withdrawn : Msg (Nat × Envelope) :=
  { env := some ({ env with keyId := 8 }, (43, { env with keyId := 8 })), ctx := ctx }

/-- The protocol accepts the good message, so the obligations are not
satisfied by rejecting everything. -/
theorem spec_accepts_good : accepts Policy.spec toy .require st good = .accept .verified := by decide

end Example

open Example

/-- Without the bus rule, O3 is false. -/
theorem mutant_no_bus_refuted : ¬ BindsBus (accepts { bus := false } toy) := by
  intro h
  obtain ⟨r, hr⟩ := h .require st good 99 (by decide) (by decide)
  have acc : accepts { bus := false } toy .require st (good.withBus 99) = .accept .verified := by decide
  rw [acc] at hr; cases hr

/-- Without the recipient rule, O4 is false. -/
theorem mutant_no_recipient_refuted : ¬ BindsRecipient (accepts { recipient := false } toy) := by
  intro h
  obtain ⟨r, hr⟩ := h .require st good 99 (by decide) (by decide)
  have acc : accepts { recipient := false } toy .require st (good.withRecipient 99)
      = .accept .verified := by decide
  rw [acc] at hr; cases hr

/-- Without the conversation rule, O5 is false. -/
theorem mutant_no_conversation_refuted :
    ¬ BindsConversation (accepts { conversation := false } toy) := by
  intro h
  obtain ⟨r, hr⟩ := (h .require st good (by decide)).1 (some 99) (by decide)
  have acc : accepts { conversation := false } toy .require st (good.withConversation (some 99))
      = .accept .verified := by decide
  rw [acc] at hr; cases hr

/-- Without the body rule, O6 is false. -/
theorem mutant_no_body_refuted : ¬ BindsBody (accepts { body := false } toy) := by
  intro h
  obtain ⟨r, hr⟩ := h .require st good 99 (by decide) (by decide)
  have acc : accepts { body := false } toy .require st (good.withBodyHash 99)
      = .accept .verified := by decide
  rw [acc] at hr; cases hr

/-- Without the replay rule, O7 is false. -/
theorem mutant_no_replay_refuted : ¬ RejectsReplay (accepts { replay := false } toy) := by
  intro h
  obtain ⟨r, hr⟩ := h .require { st with seen := [(1, 9)] } good env (42, env) (by decide) rfl (by decide)
  have acc : accepts { replay := false } toy .require { st with seen := [(1, 9)] } good
      = .accept .verified := by decide
  rw [acc] at hr; cases hr

/-- Without the revocation rule, O8 is false. -/
theorem mutant_no_revocation_refuted : ¬ RejectsRevoked (accepts { revocation := false } toy) := by
  intro h
  obtain ⟨r, hr⟩ := h .require st withdrawn _ _ { key := 43, revokedAt := some 0, rotated := false } 0
    (by decide) rfl rfl rfl rfl
  have acc : accepts { revocation := false } toy .require st withdrawn = .accept .verified := by decide
  rw [acc] at hr; cases hr

/-- Without the freshness rule, O13 is false. -/
theorem mutant_no_freshness_refuted :
    ¬ RejectsOutsideWindow (accepts { freshness := false } toy) := by
  intro h
  obtain ⟨r, hr⟩ := h .require { st with now := 5000 } good env (42, env) (by decide) rfl (by decide)
  have acc : accepts { freshness := false } toy .require { st with now := 5000 } good
      = .accept .verified := by decide
  rw [acc] at hr; cases hr

/-- Without the signature rule, O1 is false: a forgery is accepted. -/
theorem mutant_no_signature_refuted :
    ¬ RequireSound toy (accepts { signature := false } toy) := by
  intro h
  obtain ⟨_, e, s, r, he, hr, _, hv, _⟩ := h st forged .verified (by decide)
  cases he
  have : r = { key := 42, revokedAt := none, rotated := false } := by
    have h' : registry 1 7 = some r := hr
    simp [registry] at h'
    exact h'.symm
  subst this
  revert hv; decide

/-- Without the agent rule, O1 is false: one agent's signature is accepted
as another's. -/
theorem mutant_no_agent_refuted :
    ¬ RequireSound toy (accepts { agent := false } toy) := by
  intro h
  have accepted : accepts { agent := false } toy .require
      { st with registry := fun _ _ => some { key := 42, revokedAt := none, rotated := false } }
      borrowed = .accept .verified := by decide
  obtain ⟨_, e, s, r, he, _, _, _, ha, _⟩ := h _ borrowed .verified accepted
  cases he
  revert ha; decide

/-- If `require` let unsigned messages through, O12 and O1 are false. -/
theorem mutant_require_admits_unsigned_refuted :
    ¬ RequireRejectsUnsigned (accepts { requireSigned := false } toy)
    ∧ ¬ RequireSound toy (accepts { requireSigned := false } toy) := by
  refine ⟨fun h => ?_, fun h => ?_⟩
  · have := h st unsigned rfl
    revert this; decide
  · obtain ⟨_, e, s, r, he, _⟩ := h st unsigned .verified (by decide)
    cases he

/-- If `warn` called an unsigned message verified, O9 and O10 are false. -/
theorem mutant_warn_mislabels_refuted :
    ¬ WarnLabelsUnsigned (accepts { warnUnsigned := .verified } toy)
    ∧ ¬ WarnVerifiedSound toy (accepts { warnUnsigned := .verified } toy) := by
  refine ⟨fun h => ?_, fun h => ?_⟩
  · have := h st unsigned rfl
    revert this; decide
  · obtain ⟨e, s, r, he, _⟩ := h st unsigned (by decide)
    cases he

/-- If `off` called anything verified, O11 is false. -/
theorem mutant_off_verifies_refuted :
    ¬ OffNeverVerifies (accepts { offLabel := .verified } toy) := by
  intro h
  exact h st unsigned (by decide)

end Com8.Signing
