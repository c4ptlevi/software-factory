---
name: lean-proving
brief: embedded
description: Use Lean 4 to explore, refute or prove invariants of state machines, bounds, permission tables, roundtrips, fast paths and refactors. Pair executable models with native replay in any language.
---
# Lean 4 proving & refutation (state machines, invariants & equivalence)

Tests sample executions; Lean 4 checks **every reachable state and input** — and an executable Lean model can **refute bugs in seconds** before you spend time on induction. Put scratch `.lean` files under `.factory/scratch/` (never commit them into target-repo PRs unless the repo itself uses Lean).

## 1. When to use Lean 4 (and when to pick another tool)

- **Use Lean 4 when:**
  - **Pure / sequential cores & unbounded `∀ N` invariants:** state machines, retry/rollback/lease transition tables, auth/permission/policy evaluation, pricing/rounding/allocation math, slot/window/offset/splice/overflow arithmetic (`%`, `- 1`, `+ 1`, `>>`), parser/codec roundtrips (`decode (encode x) = some x`), DAG/graph properties (acyclicity, topological dispatch).
  - **Executable reference models & differential oracles:** write a tiny pure Lean `def`, prove its invariants for all inputs, and diff-test it against production code.
  - **Proof-guided simplification & fix equivalence:** prove `guard_implied`, `reach_iff`, `∀ s op, new s op = old s op` (refactor), or `∀ x, ¬BugCond x → fixed x = old x` (bugfix preserves valid inputs).
  - **Existing Lean repos:** filling `sorry`s, checking axioms, or refactoring/golfing proofs.
- **Pick another tool instead when:**
  - **Thread interleavings, deadlocks, wakeups, liveness/fairness, crash recovery:** use TLA+/TLC or `adversarial-stress-testing` (pair with Lean only for the pure arithmetic/algorithm inside an atomic step; never collapse read-modify-write into one atomic step unless real code is atomic).
  - **Bounded sequential Rust (`unsafe`/OOB/overflow):** prefer Kani if installed; use Lean for unbounded/cross-language proofs.
  - **Simple sequential code where executing real code suffices:** use `property-and-differential-testing`.
  - **Performance:** benchmark speed natively and model the fast path's semantic equivalence in Lean. For UI, I/O and configuration, look for a pure decision rule or transition inside the integration.

## 2. Disciplined proving workflow (Refute → Freeze → Prove → Audit → Bridge)

1. **Isolate the pure core (20–120 lines)** in `.factory/scratch/<Name>.lean` using **Lean 4 core only** (`Nat`, `Int`, `BitVec`, `Bool`, `List`, `Option`, small `inductive`/`structure` types — do **not** pull Mathlib unless the target repo already uses Mathlib). Avoid `partial def` in reasoned functions (use structural recursion or a `fuel : Nat` parameter).
2. **Tag correspondence & log approximations:** put `-- src: path:lines` on modeled functions and list simplifications at the top as `exact | over | under | divergent` (see `formal-verification`).
3. **Refute first, then freeze the theorem statement:**
   - Run `#eval` / `decide` / small BFS checks on the executable model first — refuting a broken invariant takes seconds.
   - **Never weaken a theorem header to close a proof.** Treat theorem statements as immutable contracts; if a statement is false, keep it untouched, add `theorem <name>_counterexample` (or fix the real bug), and **replay the counterexample natively on untouched production code** before calling it a confirmed bug.
4. **Sanity-check non-vacuity & prove with an explicit budget:**
   - Include at least one concrete `example : ... := by decide` witness proving the interesting transition/state is reachable (and check that breaking a real guard makes the theorem fail).
   - Strengthen inductive invariants only with real system invariants (`P s ∧ Aux s`).
   - **Cap compile attempts (~15–25 `lean` runs):** if blocked, triage the exact stuck subgoal (real bug? missing auxiliary invariant? wrong abstraction?) and report `inconclusive` rather than grinding blindly. Golf/refactor proofs only *after* a clean compile.
5. **Audit trust base & bridge to real code:**
   - Run `lean .factory/scratch/<Name>.lean` — must exit `0` with **zero** `sorry`, `admit`, `native_decide`, or custom `axiom`.
   - Check `#print axioms <theorem_name>` — allow **only** standard axioms (`propext`, `Classical.choice`, `Quot.sound`).
   - Pair with a differential test (or native counterexample test) checking the real implementation agrees with the Lean `def` over boundary + grid/seeded inputs.

<!-- end-stage-brief -->

## 3. Core proof patterns (Lean 4 core)

```lean
namespace Proof
-- LEDGER: exact (capacity/order); under (single-threaded queue only)
-- src: queue.py:12-28

inductive Op where | push (x : Nat) | pop deriving DecidableEq, Repr

def step (cap : Nat) (q : List Nat) : Op → List Nat
  | .push x => if q.length < cap then q ++ [x] else q
  | .pop    => q.drop 1

def exec (cap : Nat) (q : List Nat) : List Op → List Nat
  | []        => q
  | op :: ops => exec cap (step cap q op) ops

-- 1. Non-vacuity witness: interesting transitions actually fire
example : exec 2 [] [.push 1, .push 2, .push 3, .pop] = [2] := by decide

-- 2. State-machine safety by induction (generalize mutable state!)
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

-- 3. Refactor / guard-implication / post-fix non-regression equivalence
inductive Action where | read | write | delete deriving DecidableEq, Repr
def allowedOld : Action → Bool | .read => true | _ => false
def allowedNew (a : Action) : Bool := decide (a = .read)

theorem refactor_equiv (a : Action) : allowedNew a = allowedOld a := by
  cases a <;> rfl

#print axioms exec_bounded
end Proof
```

## 4. Tactics cheat sheet (Lean 4 core)

| Goal | Tactic |
|---|---|
| Linear arithmetic on `Nat`/`Int` (including truncated `-`) | `omega` |
| Fixed-width `BitVec` / `UInt32` / `UInt64` overflow & bit-ops | `bv_decide` |
| Congruence + case/arithmetic automation (Lean ≥ 4.22) | `grind` |
| Unfold a pattern-matching `def` on a constructor | `simp only [f]` or `simp [f]` |
| Branch on `if`/`match` inside goal | `split` then `·` bullet per branch |
| Trace/list/step-sequence invariant | `induction ops generalizing s with \| nil => ... \| cons op ops ih => ...` |
| Finite enum / boolean truth table | `cases a <;> simp_all [f]` or `cases a <;> rfl` |
| Concrete ground check / non-vacuity witness | `decide` or `rfl` |
| Destructure hypotheses / conjunctions | `rcases h with ⟨h1, h2⟩` |

## 5. Pitfalls & rationalizations to reject

- **`unfold f; split` on pattern-matching defs** splits the `match`, not your `if` — use `simp only [f]`.
- **`split <;> simp <;> omega`** fails if one branch already closed — use `·` bullets.
- **Windows encoding:** never pipe Unicode (`→ ≤ ∀`) through Windows PowerShell 5.1; write `.lean` files in UTF-8 with LF line endings via file tools or Python (`encoding="utf-8", newline="\n"`).
- **Stuck subgoal = potential bug:** before adding hypotheses, check whether the unprovable branch is a real counterexample in production code.

| Rationalization | Required action |
|---|---|
| "I'll leave one `sorry` or use `native_decide`" | Zero `sorry`/`admit`/`native_decide`; check `#print axioms` |
| "I'll weaken the theorem slightly so it compiles" | Never alter a frozen claim; investigate or record a counterexample |
| "Lean found a counterexample, so it's a confirmed bug" | Only `bug suspected` until natively replayed on untouched source |
| "The Lean proof passed, so the code is bug-free" | Run a differential bridge test and report the Approximation Ledger |
| "Let's formalize the whole codebase" | Model only the tiny core transition/math logic (20–120 lines) |

