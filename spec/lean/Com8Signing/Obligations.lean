import Com8Signing.Spec
/-
The proof obligations. Each is first a property of an arbitrary decision
procedure, so that the same statement can be proved of the protocol here and
refuted of a mutant in Mutants.lean. The theorems at the end prove every one
of them of `accepts Policy.spec`, for every scheme.
-/
namespace Com8.Signing

variable {κ σ β : Type}

/-- A decision procedure: what `accepts` is, with its policy and scheme fixed. -/
abbrev Procedure (κ σ : Type) := Mode → State κ → Msg σ → Decision

/-- The facts that make a signed message good. -/
def Valid (S : Scheme κ σ β) (st : State κ) (m : Msg σ) : Prop :=
  ∃ e s r, m.env = some (e, s)
    ∧ st.registry m.ctx.sender e.keyId = some r
    ∧ r.usable e.sentAt = true
    ∧ S.verify r.key (S.encode e) s = true
    ∧ e.agent = m.ctx.sender ∧ e.name = m.ctx.name

/-- O1. In `require`, an accepted message is labelled verified and carries a
signature that verifies under a key the registry holds for the sending agent
and still accepts, over an envelope that names that agent. -/
def RequireSound (S : Scheme κ σ β) (D : Procedure κ σ) : Prop :=
  ∀ st m l, D .require st m = .accept l → l = .verified ∧ Valid S st m

/-- O2. With the unforgeability assumption, the holder of that registered key
signed this envelope and no other: any envelope with the same bytes is it. -/
def RequireAuthentic (S : Scheme κ σ β) (Signed : κ → β → Prop) (D : Procedure κ σ) : Prop :=
  ∀ st m l, D .require st m = .accept l →
    ∃ e s r, m.env = some (e, s) ∧ st.registry m.ctx.sender e.keyId = some r
      ∧ Signed r.key (S.encode e) ∧ ∀ e', S.encode e' = S.encode e → e' = e

def Msg.withBus (m : Msg σ) (v : Nat) : Msg σ := { m with ctx := { m.ctx with bus := v } }
def Msg.withRecipient (m : Msg σ) (v : Nat) : Msg σ := { m with ctx := { m.ctx with recipient := v } }
def Msg.withConversation (m : Msg σ) (v : Option Nat) : Msg σ :=
  { m with ctx := { m.ctx with conversation := v } }
def Msg.withInReplyTo (m : Msg σ) (v : Option Nat) : Msg σ :=
  { m with ctx := { m.ctx with inReplyTo := v } }
def Msg.withBodyHash (m : Msg σ) (v : Nat) : Msg σ := { m with ctx := { m.ctx with bodyHash := v } }

/-- O3. A verified message presented on another bus is rejected. -/
def BindsBus (D : Procedure κ σ) : Prop :=
  ∀ mode st m v, D mode st m = .accept .verified → v ≠ m.ctx.bus →
    ∃ r, D mode st (m.withBus v) = .reject r

/-- O4. A verified message presented to another recipient is rejected. -/
def BindsRecipient (D : Procedure κ σ) : Prop :=
  ∀ mode st m v, D mode st m = .accept .verified → v ≠ m.ctx.recipient →
    ∃ r, D mode st (m.withRecipient v) = .reject r

/-- O5. A verified message presented in another conversation, or as a reply
to another message, is rejected. -/
def BindsConversation (D : Procedure κ σ) : Prop :=
  ∀ mode st m, D mode st m = .accept .verified →
    (∀ v, v ≠ m.ctx.conversation → ∃ r, D mode st (m.withConversation v) = .reject r)
    ∧ (∀ v, v ≠ m.ctx.inReplyTo → ∃ r, D mode st (m.withInReplyTo v) = .reject r)

/-- O6. A verified message presented with another body is rejected. -/
def BindsBody (D : Procedure κ σ) : Prop :=
  ∀ mode st m v, D mode st m = .accept .verified → v ≠ m.ctx.bodyHash →
    ∃ r, D mode st (m.withBodyHash v) = .reject r

/-- O7. Outside `off`, a signed message whose (agent, nonce) was accepted
before is rejected. -/
def RejectsReplay (D : Procedure κ σ) : Prop :=
  ∀ mode st m e s, mode ≠ .off → m.env = some (e, s) → (m.ctx.sender, e.nonce) ∈ st.seen →
    ∃ r, D mode st m = .reject r

/-- O8. Outside `off`, a message signed with a withdrawn key is rejected,
whatever time it claims. -/
def RejectsRevoked (D : Procedure κ σ) : Prop :=
  ∀ mode st m e s r t, mode ≠ .off → m.env = some (e, s) →
    st.registry m.ctx.sender e.keyId = some r → r.revokedAt = some t → r.rotated = false →
    ∃ reason, D mode st m = .reject reason

/-- O13. Outside `off`, a signed message whose time lies outside the
verifier's window, on either side, is rejected. -/
def RejectsOutsideWindow (D : Procedure κ σ) : Prop :=
  ∀ mode st m e s, mode ≠ .off → m.env = some (e, s) →
    (e.sentAt + st.past < st.now ∨ st.now + st.future < e.sentAt) →
    ∃ r, D mode st m = .reject r

/-- O9. `warn` accepts an unsigned message and labels it unverified. -/
def WarnLabelsUnsigned (D : Procedure κ σ) : Prop :=
  ∀ st m, m.env = none → D .warn st m = .accept .unverified

/-- O10. `warn` never labels a message verified unless it is valid. -/
def WarnVerifiedSound (S : Scheme κ σ β) (D : Procedure κ σ) : Prop :=
  ∀ st m, D .warn st m = .accept .verified → Valid S st m

/-- O11. `off` never labels anything verified. -/
def OffNeverVerifies (D : Procedure κ σ) : Prop :=
  ∀ st m, D .off st m ≠ .accept .verified

/-- O12. `require` rejects an unsigned message. -/
def RequireRejectsUnsigned (D : Procedure κ σ) : Prop :=
  ∀ st m, m.env = none → D .require st m = .reject .unsigned

/-! ### The protocol meets every obligation -/

theorem ite_some_eq_none {α : Type} {c : Prop} [Decidable c] {a : α} {b : Option α} :
    (if c then some a else b) = none ↔ ¬ c ∧ b = none := by
  split <;> simp [*]

/-- Everything that holds when no rule of the protocol refuses an envelope. -/
theorem failure_none {S : Scheme κ σ β} {st : State κ} {e : Envelope} {s : σ} {x : Context}
    (h : failure Policy.spec S st e s x = none) :
    ∃ r, st.registry x.sender e.keyId = some r
      ∧ e.agent = x.sender ∧ e.name = x.name ∧ e.bus = x.bus ∧ e.recipient = x.recipient
      ∧ e.conversation = x.conversation ∧ e.inReplyTo = x.inReplyTo ∧ e.bodyHash = x.bodyHash
      ∧ S.verify r.key (S.encode e) s = true
      ∧ ¬ (r.revokedAt.isSome ∧ r.rotated = false)
      ∧ r.usable e.sentAt = true
      ∧ ¬ (e.sentAt + st.past < st.now) ∧ ¬ (st.now + st.future < e.sentAt)
      ∧ (x.sender, e.nonce) ∉ st.seen := by
  unfold failure at h
  split at h
  · contradiction
  · rename_i r hr
    simp only [Policy.spec, true_and, ite_some_eq_none] at h
    obtain ⟨h1, h2, h3, h4, h5, h6, h7, h8, h9, h10, h11, h12, _⟩ := h
    have h5' := not_or.mp h5
    exact ⟨r, hr, Decidable.of_not_not h1, Decidable.of_not_not h2, Decidable.of_not_not h3,
      Decidable.of_not_not h4, Decidable.of_not_not h5'.1, Decidable.of_not_not h5'.2,
      Decidable.of_not_not h6, by simpa using h7, h8, by simpa using h9, h10, h11, h12⟩

/-- Outside `off`, "accepted as verified" means signed and refused by no rule. -/
theorem accept_verified {S : Scheme κ σ β} {mode : Mode} {st : State κ} {m : Msg σ}
    (h : accepts Policy.spec S mode st m = .accept .verified) :
    ∃ e s, m.env = some (e, s) ∧ failure Policy.spec S st e s m.ctx = none := by
  unfold accepts at h
  cases mode <;> simp only [Policy.spec] at h
  · cases h
  · split at h
    · cases h
    · rename_i e s he
      split at h
      · exact ⟨e, s, he, by assumption⟩
      · cases h
  · split at h
    · simp at h
    · rename_i e s he
      split at h
      · exact ⟨e, s, he, by assumption⟩
      · cases h

/-- In `require`, every acceptance is an acceptance as verified. -/
theorem require_accept_is_verified {S : Scheme κ σ β} {st : State κ} {m : Msg σ} {l : Label}
    (h : accepts Policy.spec S .require st m = .accept l) : l = .verified := by
  unfold accepts at h
  simp only [Policy.spec] at h
  split at h
  · simp at h
  · split at h
    · cases h; rfl
    · cases h

theorem valid_of_accept_verified {S : Scheme κ σ β} {mode : Mode} {st : State κ} {m : Msg σ}
    (h : accepts Policy.spec S mode st m = .accept .verified) : Valid S st m := by
  obtain ⟨e, s, he, hf⟩ := accept_verified h
  obtain ⟨r, hr, ha, hn, _, _, _, _, _, hv, _, hu, _, _, _⟩ := failure_none hf
  exact ⟨e, s, r, he, hr, hu, hv, ha, hn⟩

/-- A signed message that some rule refuses is rejected outside `off`. -/
theorem reject_of_failure {S : Scheme κ σ β} {mode : Mode} {st : State κ} {m : Msg σ}
    {e : Envelope} {s : σ} {reason : Reason} (hm : mode ≠ .off) (he : m.env = some (e, s))
    (hf : failure Policy.spec S st e s m.ctx = some reason) :
    accepts Policy.spec S mode st m = .reject reason := by
  cases mode
  · exact absurd rfl hm
  all_goals simp [accepts, he, hf]

/-- A signed message is, outside `off`, either rejected or refused by no rule. -/
theorem reject_or_clean {S : Scheme κ σ β} {mode : Mode} {st : State κ} {m : Msg σ}
    {e : Envelope} {s : σ} (hm : mode ≠ .off) (he : m.env = some (e, s)) :
    (∃ r, accepts Policy.spec S mode st m = .reject r) ∨ failure Policy.spec S st e s m.ctx = none := by
  cases hf : failure Policy.spec S st e s m.ctx with
  | none => exact Or.inr rfl
  | some reason => exact Or.inl ⟨reason, reject_of_failure hm he hf⟩

theorem mode_ne_off_of_verified {S : Scheme κ σ β} {mode : Mode} {st : State κ} {m : Msg σ}
    (h : accepts Policy.spec S mode st m = .accept .verified) : mode ≠ .off := by
  intro hm
  subst hm
  simp [accepts, Policy.spec] at h

theorem spec_require_sound (S : Scheme κ σ β) : RequireSound S (accepts Policy.spec S) := by
  intro st m l h
  have hl := require_accept_is_verified h
  subst hl
  exact ⟨rfl, valid_of_accept_verified h⟩

theorem spec_require_authentic (S : Scheme κ σ β) (Signed : κ → β → Prop)
    (unforgeable : Unforgeable S Signed) : RequireAuthentic S Signed (accepts Policy.spec S) := by
  intro st m l h
  obtain ⟨_, e, s, r, he, hr, _, hv, _, _⟩ := spec_require_sound S st m l h
  exact ⟨e, s, r, he, hr, unforgeable _ _ _ hv, fun e' h' => S.encode_injective e' e h'⟩

theorem spec_binds_bus (S : Scheme κ σ β) : BindsBus (accepts Policy.spec S) := by
  intro mode st m v h hv
  obtain ⟨e, s, he, hf⟩ := accept_verified h
  obtain ⟨_, _, _, _, hb, _⟩ := failure_none hf
  rcases reject_or_clean (S := S) (st := st) (m := m.withBus v) (mode_ne_off_of_verified h) he with hr | hc
  · exact hr
  · obtain ⟨_, _, _, _, hb', _⟩ := failure_none hc
    exact absurd (hb'.symm.trans hb) hv

theorem spec_binds_recipient (S : Scheme κ σ β) : BindsRecipient (accepts Policy.spec S) := by
  intro mode st m v h hv
  obtain ⟨e, s, he, hf⟩ := accept_verified h
  obtain ⟨_, _, _, _, _, hb, _⟩ := failure_none hf
  rcases reject_or_clean (S := S) (st := st) (m := m.withRecipient v) (mode_ne_off_of_verified h) he with hr | hc
  · exact hr
  · obtain ⟨_, _, _, _, _, hb', _⟩ := failure_none hc
    exact absurd (hb'.symm.trans hb) hv

theorem spec_binds_conversation (S : Scheme κ σ β) : BindsConversation (accepts Policy.spec S) := by
  intro mode st m h
  obtain ⟨e, s, he, hf⟩ := accept_verified h
  obtain ⟨_, _, _, _, _, _, hc, hi, _⟩ := failure_none hf
  refine ⟨fun v hv => ?_, fun v hv => ?_⟩
  · rcases reject_or_clean (S := S) (st := st) (m := m.withConversation v) (mode_ne_off_of_verified h) he with hr | hk
    · exact hr
    · obtain ⟨_, _, _, _, _, _, hc', _⟩ := failure_none hk
      exact absurd (hc'.symm.trans hc) hv
  · rcases reject_or_clean (S := S) (st := st) (m := m.withInReplyTo v) (mode_ne_off_of_verified h) he with hr | hk
    · exact hr
    · obtain ⟨_, _, _, _, _, _, _, hi', _⟩ := failure_none hk
      exact absurd (hi'.symm.trans hi) hv

theorem spec_binds_body (S : Scheme κ σ β) : BindsBody (accepts Policy.spec S) := by
  intro mode st m v h hv
  obtain ⟨e, s, he, hf⟩ := accept_verified h
  obtain ⟨_, _, _, _, _, _, _, _, hb, _⟩ := failure_none hf
  rcases reject_or_clean (S := S) (st := st) (m := m.withBodyHash v) (mode_ne_off_of_verified h) he with hr | hc
  · exact hr
  · obtain ⟨_, _, _, _, _, _, _, _, hb', _⟩ := failure_none hc
    exact absurd (hb'.symm.trans hb) hv

theorem spec_rejects_replay (S : Scheme κ σ β) : RejectsReplay (accepts Policy.spec S) := by
  intro mode st m e s hm he hseen
  rcases reject_or_clean (S := S) (st := st) hm he with hr | hc
  · exact hr
  · obtain ⟨_, _, _, _, _, _, _, _, _, _, _, _, _, _, hn⟩ := failure_none hc
    exact absurd hseen hn

theorem spec_rejects_revoked (S : Scheme κ σ β) : RejectsRevoked (accepts Policy.spec S) := by
  intro mode st m e s r t hm he hr ht hrot
  rcases reject_or_clean (S := S) (st := st) hm he with hrej | hc
  · exact hrej
  · obtain ⟨r', hr', _, _, _, _, _, _, _, _, hk, _⟩ := failure_none hc
    rw [hr] at hr'
    cases hr'
    exact absurd ⟨by simp [ht], hrot⟩ hk

theorem spec_rejects_outside_window (S : Scheme κ σ β) :
    RejectsOutsideWindow (accepts Policy.spec S) := by
  intro mode st m e s hm he hw
  rcases reject_or_clean (S := S) (st := st) hm he with hr | hc
  · exact hr
  · obtain ⟨_, _, _, _, _, _, _, _, _, _, _, _, hp, hf, _⟩ := failure_none hc
    rcases hw with hw | hw
    · exact absurd hw hp
    · exact absurd hw hf

theorem spec_warn_labels_unsigned (S : Scheme κ σ β) : WarnLabelsUnsigned (accepts Policy.spec S) := by
  intro st m he
  simp [accepts, he, Policy.spec]

theorem spec_warn_verified_sound (S : Scheme κ σ β) : WarnVerifiedSound S (accepts Policy.spec S) :=
  fun _ _ h => valid_of_accept_verified h

theorem spec_off_never_verifies (S : Scheme κ σ β) : OffNeverVerifies (accepts Policy.spec S) := by
  intro st m h
  simp [accepts, Policy.spec] at h

theorem spec_require_rejects_unsigned (S : Scheme κ σ β) :
    RequireRejectsUnsigned (accepts Policy.spec S) := by
  intro st m he
  simp [accepts, he, Policy.spec]

end Com8.Signing
