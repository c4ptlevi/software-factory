---
name: code-simplification
description: Compact and simplify a verified diff or non-trivial refactor (compact-pr or code diff-minimization) without changing behavior—cutting dead code, redundant wrappers, and deep nesting while proving equivalence via Lean 4, differential oracles, or public-seam parity checks.
---
# Code simplification & equivalence proving

Simplification only wins when the code gets **both** simpler/clearer **and** provably behavior-preserving. Never trade readability for clever code golf, and never guess that a refactor is equivalent.

## 1. Structural simplification checklist (cut these first)
- **Single-caller wrappers & middlemen:** inline one-off helper structs/functions/files that merely forward arguments until a second real caller exists.
- **Parallel re-implementations:** replace new local logic with direct reuse of an existing repo primitive, registry, parser, or limiter.
- **Dead state & speculative flags:** delete unused parameters, config knobs, feature hooks, or defensive branches for impossible states.
- **Nested control flow:** flatten multi-level `if`/`match` trees with early returns or compact lookup tables, keeping intent obvious (reject dense clever one-liners).

## 2. Prove equivalence (pick the strongest tier that fits)
| Change shape | Strongest equivalence check |
|---|---|
| State machine, retry/rollback transitions, permission/decision table, collapsed guards | **Lean 4 proof (`lean-proving`)**: model old vs. new in `.factory/scratch/<Name>.lean`, kernel-check `∀ s op, new s op = old s op` (exit `0`, zero `sorry`), plus a small differential bridge check. |
| Pure/deterministic logic, parser, normalizer, router, range/math arithmetic | **Old-vs-new differential oracle (`property-and-differential-testing`)**: snapshot pre-refactor function in `.factory/scratch/`, assert `new(x) == old(x)` on boundary inputs + hundreds of seeded random cases (assert valid positive outputs first, never `None == None`). |
| Stateful, concurrent, or I/O-bound code | **Public-seam & fault-parity check**: verify public-seam acceptance tests, error/rollback paths, and resource cleanup behave identically before and after. |

## 3. Keep-or-revert gate
- Keep a simplification only if it is **strictly simpler and clearer** AND passes both its equivalence check and fast acceptance checks.
- Revert immediately if a simplification weakens a guard, breaks a boundary, adds fragility, or only shaves characters at the cost of clarity. Keep all scratch proofs/oracles under `.factory/scratch/` so the PR stays clean.
