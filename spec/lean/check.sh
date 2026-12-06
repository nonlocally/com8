#!/usr/bin/env bash
# The gate for the signing specification. Fails closed. It passes only if:
#   1. `lake build` succeeds with no warning;
#   2. the kernel replays every module (`leanchecker`);
#   3. no source line uses sorry, admit, axiom, native_decide, unsafe,
#      implemented_by, extern or a debugging escape;
#   4. every obligation, every refuted mutant and the facts they rest on depend
#      on no axiom outside {propext, Quot.sound, Classical.choice};
#   5. every theorem declared in Obligations.lean and Mutants.lean was checked
#      in step 4, so none can be added without the gate seeing it;
#   6. the case table exported from the model is byte for byte the committed
#      cases.jsonl, whose SHA-256 is the committed cases.sha256.
set -euo pipefail
cd "$(dirname "$0")"
SRC="${SPEC_SOURCES:-Com8Signing.lean Com8Signing Export.lean}"

out=$(lake build 2>&1) || { echo "$out"; echo "BUILD FAILED"; exit 1; }
if echo "$out" | grep -qE 'warning|declaration uses'; then
  echo "$out"; echo "BUILD FAILED: warnings are not accepted"; exit 1
fi

for m in Com8Signing.Spec Com8Signing.Obligations Com8Signing.Mutants Com8Signing.Cases; do
  lake env leanchecker "$m" || { echo "KERNEL REPLAY FAILED: $m"; exit 1; }
done

# shellcheck disable=SC2086
if grep -rnE '\b(sorry|admit|native_decide|implemented_by|unsafe|extern|dbg_trace|debug\.skipKernelTC)\b|^[[:space:]]*(private |protected )?axiom\b' \
    --include='*.lean' $SRC; then
  echo "SOURCE SCAN FAILED: forbidden token above"; exit 1
fi

mkdir -p build
thms=$(grep -hoE '^theorem [A-Za-z_][A-Za-z0-9_.]*' Com8Signing/Obligations.lean Com8Signing/Mutants.lean \
       | awk '{print $2}' | sort -u)
count=$(echo "$thms" | wc -l | tr -d ' ')
{
  echo 'import Com8Signing'
  echo 'open Com8.Signing Com8.Signing.Example'
  for t in $thms; do echo "#print axioms $t"; done
} > build/Axioms.lean
ax=$(lake env lean build/Axioms.lean 2>&1) || { echo "$ax"; echo "AXIOM GATE FAILED: a theorem did not resolve"; exit 1; }
bad=$(echo "$ax" | python3 -I -c '
import re, sys
allowed = {"propext", "Quot.sound", "Classical.choice"}
want = int(sys.argv[1]); bad = set(); seen = 0
for line in sys.stdin.read().replace(",\n", ", ").splitlines():
    found = re.search(r"depends on axioms: \[(.*)\]", line)
    if found:
        seen += 1
        bad |= {a.strip() for a in found.group(1).split(",") if a.strip()} - allowed
    elif "does not depend on any axioms" in line:
        seen += 1
    elif line.strip():
        bad.add("unparsed: " + line.strip()[:80])
if seen != want:
    bad.add("checked %d of %d theorems" % (seen, want))
print(" ".join(sorted(bad)))' "$count")
[ -z "$bad" ] || { echo "$ax"; echo "AXIOM GATE FAILED: $bad"; exit 1; }

lake exe export-cases > build/cases.jsonl
cmp -s build/cases.jsonl cases.jsonl || { echo "CASE TABLE FAILED: cases.jsonl is not what the model exports"; exit 1; }
want=$(cut -d' ' -f1 cases.sha256)
have=$(python3 -I -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' cases.jsonl)
[ "$want" = "$have" ] || { echo "CASE TABLE FAILED: cases.sha256 does not match cases.jsonl"; exit 1; }

echo "SPEC CHECK PASSED: build, kernel replay, source scan, $count theorems within {propext, Quot.sound, Classical.choice}, $(wc -l < cases.jsonl | tr -d ' ') cases pinned ($have)"
