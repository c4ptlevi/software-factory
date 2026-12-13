---
name: lean-proving
description: Prove state-machine invariants, protocol safety/liveness, refactor equivalence, permission tables, or algebraic roundtrips in Lean 4 core (`lean <file>.lean`) with differential bridge tests. Optional—use in any stage when formal proof adds real rigor.
---
# Lean 4 proving (state machines, invariants & equivalence)

Tests check sampled executions. A Lean 4 proof checks **every reachable state and transition** — and when a proof gets stuck on a subgoal, the exact unprovable branch hands you the concrete bug or missing guard. Put scratch `.lean` files under `.factory/scratch/` (never commit them into target-repo PRs unless the repo itself uses Lean).

## 1. When to prove (and when to skip)

- **Worth proving:** state machines / retry / rollback loops, lock/lease/shutdown protocols, auth/permission matrices, parser/canonicalizer roundtrips, risky `compact-pr` simplifications (`newStep s op = oldStep s op`), or checking whether an edge-case bug in a PR is actually reachable.
- **Skip:** plain glue/IO, UI formatting, config plumbing, or one-line bugfixes where a crisp test already covers the whole domain.

## 2. Four-step proving workflow

1. **Isolate the pure core** in `.factory/scratch/<Name>.lean` using only Lean 4 core (`Nat`, `Int`, `Bool`, `List`, `Option`, small `inductive`/`structure` types — no Mathlib needed).
2. **State the real property, not a tautology:** safety (`P (exec s ops)`), termination/progress, refactor equivalence (`∀ s op, simplified s op = original s op`), or roundtrip (`∀ x, decode (encode x) = some x`).
3. **Kernel-check cleanly:** run `lean .factory/scratch/<Name>.lean` — must exit `0` with **zero** `sorry`, `admit`, or `native_decide` warnings.
4. **Bridge model ↔ real code:** pair the proof with a small differential test checking the real implementation agrees with the Lean `def` over a state/input grid (so the code actually matches what you proved).

## 3. Core proof patterns (Lean 4 core)

```lean
namespace Proof

inductive Op where | push (x : Nat) | pop

def step (cap : Nat) (q : List Nat) : Op → List Nat
  | .push x => if q.length < cap then q ++ [x] else q
  | .pop    => q.drop 1

def exec (cap : Nat) (q : List Nat) : List Op → List Nat
  | []        => q
  | op :: ops => exec cap (step cap q op) ops

-- 1. State-machine safety by induction (generalize mutable state!)
theorem step_bounded (cap : Nat) (q : List Nat) (op : Op) (h : q.length ≤ cap) :
    (step cap q op).length ≤ cap := by
  cases op with
  | push x =>
    simp only [step]
    split
    · simp; omega
    · exact h
  | pop => simp [step]; omega

theorem exec_bounded (cap : Nat) (q : List Nat) (ops : List Op) (h : q.length ≤ cap) :
    (exec cap q ops).length ≤ cap := by
  induction ops generalizing q with
  | nil => simpa [exec] using h
  | cons op ops ih => exact ih _ (step_bounded cap q op h)

-- 2. Finite permission/decision tables or refactor equivalence: case split + simp_all
inductive Action where | read | write | delete deriving DecidableEq, Repr

def allowedOld : Action → Bool | .read => true | _ => false
def allowedNew (a : Action) : Bool := decide (a = .read)

theorem refactor_equiv (a : Action) : allowedNew a = allowedOld a := by
  cases a <;> rfl

-- 3. Closed concrete sanity check
example : exec 2 [] [.push 1, .push 2, .push 3, .pop] = [2] := by decide

end Proof
```

## 4. Tactics cheat sheet (Lean 4 core)

| Goal | Tactic |
|---|---|
| Linear arithmetic on `Nat`/`Int` (including truncated `-`) | `omega` |
| Unfold a pattern-matching `def` on a constructor | `simp only [f]` or `simp [f]` |
| Branch on `if`/`match` inside goal | `split` then `·` bullet per branch |
| Trace/list/step-sequence invariant | `induction ops generalizing s with \| nil => ... \| cons op ops ih => ...` |
| Finite enum / boolean truth table | `cases a <;> simp_all [f]` or `cases a <;> rfl` |
| Concrete ground check | `decide` or `rfl` |
| Destructure hypotheses / conjunctions | `rcases h with ⟨h1, h2⟩` |

## 5. Pitfalls & rationalizations to reject

- **`unfold f; split` on pattern-matching defs** splits the `match`, not your `if` — use `simp only [f]`.
- **`split <;> simp <;> omega`** fails if one branch already closed — use `·` bullets.
- **Windows encoding:** never pipe Unicode (`→ ≤ ∀`) through Windows PowerShell 5.1; write `.lean` files in UTF-8 with LF line endings via file tools or Python (`encoding="utf-8", newline="\n"`).
- **Stuck subgoal = potential bug:** before weakening a theorem, check whether the unprovable branch is a real counterexample in the code!

| Rationalization | Required action |
|---|---|
| "I'll leave one `sorry` for the trivial branch" | Zero `sorry`/`admit`/`native_decide` — close it or fix the bug it exposed |
| "The Lean model proves it, so the code must be right" | Run a differential test checking the real implementation matches the model |
| "Let's formalize the whole codebase" | Model only the tiny core state/transition logic (20–80 lines) |

