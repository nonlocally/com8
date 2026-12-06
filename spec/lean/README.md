# Signing specification (Lean 4)

The requirement that every bus message is signed by a named agent, written as
proof obligations before any code. `docs/BUS-SIGNING.md` is the protocol in
prose; this directory is the part of it that is proved.

| File | What it holds |
| --- | --- |
| `Com8Signing/Spec.lean` | The model: envelope, registry, modes, and the acceptance predicate `accepts`. |
| `Com8Signing/Obligations.lean` | Obligations O1 to O13 as properties of any decision procedure, and the proof that `accepts Policy.spec` has each of them for every scheme. |
| `Com8Signing/Mutants.lean` | The protocol with one rule removed, once per rule, and a proof that the matching obligation is then false. |
| `Com8Signing/Cases.lean`, `Export.lean` | Every combination of mode, registry state, tampering, time and replay, decided by the model and exported as `cases.jsonl`. |
| `check.sh` | The gate: build without warnings, kernel replay, source scan, axiom gate, case table pinned by hash. |
| `negative_control.sh` | Five planted defects the gate must refuse, a `sorry` among them. |

Core Lean only, no Mathlib, toolchain pinned in `lean-toolchain`. Run
`./check.sh` and `./negative_control.sh`; both need `lake` on the path.

## What is proved, tested and assumed

**Proved in Lean**, for every signature scheme and every registry: the
acceptance logic. In `require` an accepted message carries a signature that
verifies under a key the registry holds for the sending agent and still
accepts (O1, O8, O12). A verified message is refused on another bus, for
another recipient, in another conversation or with another body (O3 to O6).
A nonce seen before is refused, and so is a time outside the window (O7,
O13). `warn` accepts an unsigned message as unverified and never as verified
(O9, O10). `off` never calls anything verified (O11).

**Tested, not proved**: that the Python implementation is this model.
`scripts/test-bus-signing-spec.py` builds each of the 1623 exported cases
with real Ed25519 keys and requires `bus_signing.decide` to return the same
decision and the same reason. The table is pinned by SHA-256, and the gate
regenerates it from the model. The tamper tests and the mutation pass in
`scripts/` are also tests. Key pinning on the receiving device and the
rotation chain are implemented and tested, and are not in the model.

**Assumed**, stated as a hypothesis or a structure field and never as an
axiom: that the canonical serialisation is injective
(`Scheme.encode_injective`), that Ed25519 is unforgeable (`Unforgeable`, used
by O2 only), and with it that an agent's private key stays with that agent.
Nothing here says anything about a process that can read the key file.
