#!/usr/bin/env bash
# Mutation pass over the specification itself. Each mutant is Spec.lean with
# one rule of `failure` or `accepts` disabled, in a temporary copy. A mutant
# is killed when the gate then fails: some obligation no longer has a proof.
# A survivor is a rule no obligation depends on. The real sources are never
# written. Exits 0 only when every mutant is killed.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/com8-signing-mutation.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

mutants=(
  'p.agent ∧ e.agent ≠ x.sender ==> False ∧ e.agent ≠ x.sender'
  'p.name ∧ e.name ≠ x.name ==> False ∧ e.name ≠ x.name'
  'p.bus ∧ e.bus ≠ x.bus ==> False ∧ e.bus ≠ x.bus'
  'p.recipient ∧ e.recipient ≠ x.recipient ==> False ∧ e.recipient ≠ x.recipient'
  'p.conversation ∧ (e.conversation ≠ x.conversation ∨ e.inReplyTo ≠ x.inReplyTo) ==> p.conversation ∧ (e.conversation ≠ x.conversation)'
  'p.conversation ∧ (e.conversation ≠ x.conversation ∨ e.inReplyTo ≠ x.inReplyTo) ==> p.conversation ∧ (e.inReplyTo ≠ x.inReplyTo)'
  'p.body ∧ e.bodyHash ≠ x.bodyHash ==> False ∧ e.bodyHash ≠ x.bodyHash'
  'p.signature ∧ S.verify r.key (S.encode e) s = false ==> False ∧ S.verify r.key (S.encode e) s = false'
  'p.revocation ∧ r.revokedAt.isSome ∧ r.rotated = false ==> False ∧ r.revokedAt.isSome ∧ r.rotated = false'
  'p.revocation ∧ r.usable e.sentAt = false ==> False ∧ r.usable e.sentAt = false'
  'p.freshness ∧ e.sentAt + st.past < st.now ==> False ∧ e.sentAt + st.past < st.now'
  'p.freshness ∧ st.now + st.future < e.sentAt ==> False ∧ st.now + st.future < e.sentAt'
  'p.replay ∧ (x.sender, e.nonce) ∈ st.seen ==> False ∧ (x.sender, e.nonce) ∈ st.seen'
  '| .off => .accept p.offLabel ==> | .off => .accept .verified'
  '| none => .accept p.warnUnsigned ==> | none => .accept .verified'
  '| none => if p.requireSigned then .reject .unsigned else .accept .verified ==> | none => .accept .verified'
  '| none => some .unknownKey ==> | none => none'
)

killed=0; total=0; survivors=()
for mutant in "${mutants[@]}"; do
  total=$((total + 1))
  dir="$WORK/$total"
  mkdir -p "$dir"
  (cd "$HERE" && tar -cf - --exclude .lake --exclude build .) | tar -xf - -C "$dir"
  MUTANT="$mutant" python3 -I -c '
import os, sys
old, new = os.environ["MUTANT"].split(" ==> ", 1)
source = open(sys.argv[1]).read()
assert source.count(old) == 1, (old, source.count(old))
open(sys.argv[1], "w").write(source.replace(old, new))' "$dir/Com8Signing/Spec.lean"
  if (cd "$dir" && ./check.sh) > "$dir/out.log" 2>&1; then
    survivors+=("$mutant")
    echo "SURVIVED: $mutant"
  else
    killed=$((killed + 1))
    echo "killed ($(grep -oE '^[A-Z ]+ FAILED' "$dir/out.log" | head -1)): ${mutant%% ==> *}"
  fi
done
echo "Spec.lean: $total mutants, $killed killed, ${#survivors[@]} survived"
[ "${#survivors[@]}" -eq 0 ]
