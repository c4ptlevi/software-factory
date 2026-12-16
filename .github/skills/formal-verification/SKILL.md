---
name: formal-verification
description: Choose the right formal method (Lean 4 vs. TLA+/model checking vs. Kani vs. property/stress testing) and run disciplined bug-hunting or invariant proofs with an approximation ledger, frozen properties, non-vacuity/mutation checks, and mandatory native counterexample replay. Optional—use in design or verify.review for high-blast-radius cores.
---
# Formal verification & tool selection

Formal methods pay off only on **small, high-blast-radius cores** (20–150 lines of state transitions, bounds math, authorization, codecs, or protocols). Never formalize a whole repository — scope one concrete concern, pick the right tool, **refute before proving**, and **reproduce every counterexample on real code** before calling it a bug.

## 1. When to use Lean 4 — and when to pick something else

| Code / risk shape | Best tool | Why |
|---|---|---|
| State machines, retry/rollback/lease transitions, permission/policy tables, pricing/rounding/slot/offset/overflow arithmetic, parser/codec roundtrips, DAG/graph invariants, **unbounded "for all N" proofs**, proof-guided simplification | **Lean 4 (`lean-proving`)** | Proves over *all* inputs/sizes, doubles as an executable `#eval` differential oracle, and pinpoints bugs via stuck subgoals. |
| Thread interleavings, lock/wakeup/deadlock bugs, distributed consensus, crash recovery, **liveness / fairness** | **TLA+ / TLC** (if installed) or **`adversarial-stress-testing`** | Automatic interleaving & temporal search. Combine with Lean when needed: TLA+ models the interleavings (abstracting math as one atomic step), Lean proves the math inside. |
| Bounded sequential Rust (`unsafe`, panics, OOB, overflow) | **Kani** (if installed) or **Lean 4** | Kani checks real Rust directly within bounds without hand-encoding; escalate to Lean for unbounded `∀ N` proofs. |
| Sequential code where running real code suffices (formatters, normalizers, query/router parity) | **`property-and-differential-testing`** | Cheaper than formal modeling and exercises the actual production binary directly. |
| Performance, memory/FD leaks, UI/DOM flows, plain I/O/config glue, disjoint data-parallel loops | **Skip formal methods** | Use profiling, race detectors (`-race`/TSan), `playwright-browser-testing`, or focused unit tests. |

## 2. Six-step verification & bug-hunting workflow

1. **Scope one concern & map correspondence:** pick the single highest-risk invariant or bug class. Annotate every modeled state variable and action with `src: <path>:<lines>` so model ↔ code drift stays visible.
2. **Maintain an Approximation Ledger:** record every simplification explicitly:
   - `exact` — faithful semantics of the source.
   - `over` — allows *more* behaviors than source (proofs are sound; counterexamples may be spurious until natively replayed).
   - `under` — allows *fewer* behaviors than source (counterexamples are real; proofs hold only inside the modeled slice).
   - `divergent` — differs in both directions (fix before trusting either result).
   - **Never collapse read-modify-write into one atomic step** unless production code is truly atomic — collapsing RMW hides concurrency bugs.
3. **Harvest & freeze properties before searching:** derive properties from (a) core safety invariants ("two holders never own the lease"), (b) boundary/width/conservation rules (no lost/duplicated items, `0 ≤ idx < len`, integer width), and (c) past bugs in `git log`. **Freeze the property statements** — never weaken a claim to make a proof pass.
4. **Sanity-check the model (non-vacuity + mutation):**
   - **Non-vacuity witness:** prove at least one concrete execution actually reaches the interesting transition/state (`decide` or trace witness) so an empty/deadlocked model can't "pass" safety vacuously.
   - **Mutation check:** temporarily break one real guard (or replay a historical bug commit) in the model and confirm the property *fails* — a spec that can't fail proves nothing.
5. **Refute first, then prove (with a hard budget):**
   - Run cheap executable search / `#eval` / bounded checking first to catch bugs fast.
   - Only invest in inductive proofs after bounded search passes. Cap effort (e.g., ~15–25 tool/compile calls); if still stuck, report **`inconclusive`** with the exact blocking subgoal or state rather than grinding.
6. **Confirm bugs natively & verify fixes don't regress valid inputs:**
   - A model counterexample is only **`bug suspected`**. Replay a lawful caller input on **untouched production code** (failing test or live probe) to promote it to **`bug confirmed`**.
   - After fixing a confirmed bug, verify **non-regression outside the counterexample** (in model or differential test): `∀ x, ¬BugCond x → fixed x = old x`, so the fix doesn't silently break valid inputs.

## 3. Honest reporting contract

Keep scratch models under `.factory/scratch/` (never commit them into target-repo PRs unless the repo uses formal specs). When reporting a finding or proof in design/review notes, always state:
- **Status:** `bug confirmed` (with native repro) | `proved within scope` | `inconclusive` (with stuck subgoal).
- **Approximation Ledger & scope limits:** exact bounds, integer widths, concurrency assumptions, and what sits *outside* the model.
- **Trust base:** zero `sorry`/`admit`/`native_decide`, standard axioms only (`#print axioms`), and differential/native bridge coverage.
