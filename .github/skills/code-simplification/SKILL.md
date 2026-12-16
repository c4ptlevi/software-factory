---
name: code-simplification
description: Compact and simplify a verified diff or non-trivial refactor (compact-pr or code diff-minimization) without changing behavior—cutting dead code, implied guards, redundant wrappers, and deep nesting while proving equivalence via Lean 4 (`guard_implied`/`reach_iff`/equality), assumption audits, differential oracles, or public-seam parity checks.
---
# Code simplification & proof-guided equivalence

Simplification only wins when the code gets **both** simpler/clearer **and** provably behavior-preserving. Never trade readability for clever code golf, never guess that a guard is dead, and never delete trust-boundary checks on external input.

## 1. Simplification candidates (harvest these first)
- **Single-caller wrappers & middlemen:** inline one-off helper structs/functions/files that merely forward arguments until a second real caller exists.
- **Parallel re-implementations:** replace new local logic with direct reuse of an existing repo primitive, registry, parser, or limiter.
- **Dead state, flags & implied guards:** delete unused parameters, redundant counters/flags, duplicate checks already enforced upstream, impossible defensive branches, or unused retry/fallback/lock arms — *only after proving them dead and auditing assumptions*.
- **Complex→simple replacement & flat control flow:** replace multi-branch `if`/`match` trees or elaborate algorithms with early returns, compact lookup tables, or simpler proven-equal expressions while keeping intent obvious.

## 2. Prove equivalence (pick the strongest tier that fits)
| Change shape | Strongest equivalence check |
|---|---|
| Implied guard / dead branch / state-machine / permission table / collapsed states | **Lean 4 proof (`lean-proving`)**: model old vs. new in `.factory/scratch/<Name>.lean`, kernel-check `Inv s → guard s = true` (`guard_implied`), `reach_iff` (dead state/branch deletion), or `∀ s op, new s op = old s op` (zero `sorry`, `#print axioms` clean), plus a small differential bridge check. |
| Pure/deterministic logic, parser, normalizer, router, range/math arithmetic | **Old-vs-new differential oracle (`property-and-differential-testing`)**: snapshot pre-refactor function in `.factory/scratch/`, assert `new(x) == old(x)` on boundary inputs + hundreds of seeded random cases (assert valid positive outputs first, never `None == None`). For bugfixes, check `fixed(x) == old(x)` on all inputs outside the bug condition. |
| Stateful, concurrent, or I/O-bound code | **Public-seam & fault-parity check**: verify public-seam acceptance tests, error/rollback paths, and resource cleanup behave identically before and after. |

## 3. Assumption audit before deleting any guard (`proof-simplify` gate)
A proof that a guard is redundant holds **only under its modeled assumptions**. Before removing a defensive check, classify every assumption the proof relied on:

| Where the assumption is enforced | Action |
|---|---|
| Type system, local/module invariant, or guaranteed runtime/protocol semantics | **Remove** the redundant guard. |
| Caller convention only (could drift in future refactors) | **Downgrade** to a cheap debug assert / invariant check or metric, not silent deletion. |
| **External trust boundary** (untrusted input, network, disk, FFI, env) or unmodeled fault path | **Keep** the guard — defense in depth beats shaving lines. |

## 4. One-at-a-time keep-or-revert gate
- **Apply and re-verify simplifications one at a time** when removing guards or collapsing state: deleting guard A can invalidate the assumption that made guard B redundant.
- Keep a simplification only if it is **strictly simpler and clearer** AND passes both its equivalence check and fast acceptance checks; revert immediately if it weakens a guard, breaks a boundary, or hurts clarity. Keep all scratch proofs/oracles under `.factory/scratch/` so the PR stays clean.
