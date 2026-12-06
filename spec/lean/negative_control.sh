#!/usr/bin/env bash
# The gate must fail when it should. Each control copies the specification to a
# temporary directory, plants one defect, and passes only if check.sh fails
# there for the stated reason. The real sources are never written.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/com8-signing-spec.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

control() {   # name, expected message, python edit
  local name="$1" expect="$2" edit="$3" dir="$WORK/$1" out
  mkdir -p "$dir"
  (cd "$HERE" && tar -cf - --exclude .lake --exclude build .) | tar -xf - -C "$dir"
  (cd "$dir" && python3 -I -c "$edit")
  if out=$("$dir/check.sh" 2>&1); then
    echo "NEGATIVE CONTROL FAILED: $name passed the gate"; exit 1
  fi
  echo "$out" | grep -q "$expect" || { echo "$out" | tail -20; echo "NEGATIVE CONTROL FAILED: $name failed for another reason than '$expect'"; exit 1; }
  echo "control $name: gate refused it ($expect)"
}

# 1. A proof replaced by sorry.
control planted-sorry "BUILD FAILED\|SOURCE SCAN FAILED" '
p = "Com8Signing/Obligations.lean"
s = open(p).read()
a = s.index("theorem spec_off_never_verifies")
b = s.index(":= by", a) + len(":= by")
e = s.index("\n\n", b)
open(p, "w").write(s[:b] + "\n  sorry" + s[e:])'

# 2. A custom axiom that makes an obligation trivial.
control planted-axiom "SOURCE SCAN FAILED" '
p = "Com8Signing/Obligations.lean"
s = open(p).read()
open(p, "w").write(s.replace("end Com8.Signing", "axiom everything_verifies : False\n\nend Com8.Signing"))'

# 3. The same axiom smuggled past the source scan: the axiom gate must catch it.
control hidden-axiom "AXIOM GATE FAILED" '
p = "Com8Signing/Obligations.lean"
s = open(p).read()
s = s.replace("namespace Com8.Signing\n", "namespace Com8.Signing\n\nmacro \"planted\" : command => `(command| " + "ax" + "iom $(Lean.mkIdent `planted_false) : False)\nplanted\n", 1)
a = s.index("theorem spec_off_never_verifies")
b = s.index(":= by", a) + len(":= by")
e = s.index("\n\n", b)
open(p, "w").write("import Lean\n" + s[:b] + "\n  exact planted_false.elim" + s[e:])'

# 4. The specification weakened: the recipient rule removed from the protocol.
#    The obligation it exists for no longer has a proof.
control weakened-spec "BUILD FAILED" '
p = "Com8Signing/Spec.lean"
s = open(p).read()
needle = "    else if p.recipient ∧ e.recipient ≠ x.recipient then some .wrongRecipient\n"
assert needle in s
open(p, "w").write(s.replace(needle, ""))'

# 5. The committed case table edited by hand.
control edited-table "CASE TABLE FAILED" '
p = "cases.jsonl"
s = open(p).read()
needle = "\"mode\":\"require\",\"signed\":false,\"registry\":\"active\",\"tamper\":\"none\",\"time\":\"ok\",\"replay\":false,\"decision\":\"reject\",\"detail\":\"unsigned\""
assert needle in s
open(p, "w").write(s.replace(needle, needle.replace("\"reject\",\"detail\":\"unsigned\"", "\"accept\",\"detail\":\"verified\"")))'

echo "NEGATIVE CONTROLS PASSED: the gate refused all 5 planted defects"
