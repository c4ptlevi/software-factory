---
name: lean-design-spec
description: Encode a software design as a Lean 4 spec (decisions as defs, implementation as opaque, assumptions as axioms, requirements as theorems) and get it to kernel-check. Use when writing or fixing a Spec.lean for a design, proving invariants of a model, or when a Lean proof/plan-check fails.
---
# Lean design spec

The spec proves *assumptions + decisions ⟹ requirements* with the Lean kernel. Lean 4 core only (no Mathlib).

## When to use

- Writing `spec/Spec.lean` for a design with ids R* (requirements), A* (assumptions), D* (decisions).
- A Lean error or a plan-check error mentions axioms, theorems, `sorry` or unmapped names.

## Steps

1. One `namespace Spec … end Spec`. Any `import` lines go first in the file.
2. Model each **decision** as a small executable `def` (pure function, step function of a state machine, permission
   table). Doc comment starts with its id: `/-- D1: … -/`.
3. Declare the real code as `opaque implX : …` (never `axiom` for functions/data; `opaque` needs an `Inhabited` type,
   which `Nat`, `Bool`, `List _` and functions into them have).
4. State each **assumption** as an `axiom` over a proposition. Conformance (category implementation):
   `axiom A1_conforms : ∀ x, implX x = modelX x`. Domain/environment: constrain opaque data
   (`axiom A3_unique_ids : ∀ o1 o2 : Order, o1.id = o2.id → o1 = o2`). Every axiom must appear in `lean_map`.
5. Prove each **requirement** as a `theorem` about the *model* first (helper lemmas), then transfer it to `implX`
   with `rw [A1_conforms]`. A theorem that uses no assumption says nothing about the code.
6. Check: `lean spec/Spec.lean` (exit 0, no `sorry` warning), then the factory plan-check.

## Example (kernel-checked with Lean 4.36)

```lean
namespace Spec

inductive Op where
  | push (x : Nat)
  | pop

/-- D1: a bounded queue rejects a push when it is full. -/
def step (cap : Nat) (q : List Nat) : Op → List Nat
  | .push x => if q.length < cap then q ++ [x] else q
  | .pop => q.drop 1

/-- D1: operations are applied in order. -/
def exec (cap : Nat) (q : List Nat) : List Op → List Nat
  | [] => q
  | op :: ops => exec cap (step cap q op) ops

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

opaque implExec : Nat → List Nat → List Op → List Nat

/-- A1 (implementation): the queue code behaves like `exec`. -/
axiom A1_conforms : ∀ cap q ops, implExec cap q ops = exec cap q ops

/-- R1: starting empty, the queue never holds more than `cap` items. -/
theorem R1_never_over_capacity (cap : Nat) (ops : List Op) : (implExec cap [] ops).length ≤ cap := by
  rw [A1_conforms]; exact exec_bounded cap [] ops (by simp)

-- finite tables: case split, then simp
inductive Action where
  | read | write | delete
  deriving DecidableEq, Repr

def guestAllowed : Action → Bool
  | .read => true
  | _ => false

theorem guest_read_only (a : Action) (h : guestAllowed a = true) : a = .read := by
  cases a <;> simp_all [guestAllowed]

-- concrete computations: decide / rfl
example : exec 2 [] [.push 1, .push 2, .push 3, .pop] = [2] := by decide

end Spec
```

lean_map for it: `{"R1": ["Spec.R1_never_over_capacity"], "A1": ["Spec.A1_conforms"], "D1": ["Spec.step", "Spec.exec"]}`.

## Tactics that work in core

| Goal | Use |
|---|---|
| linear arithmetic over Nat/Int (incl. truncated `-`) | `omega` |
| unfold a pattern-matching def on a constructor | `simp only [f]` or `simp [f]` |
| `if` inside the goal | `split` then one `·` bullet per branch |
| recursion over lists/ops | `induction xs generalizing acc with \| nil => … \| cons x xs ih => …` |
| finite enum cases | `cases a <;> simp_all [f]` |
| closed concrete computation | `decide` or `rfl` |
| rewrite with an axiom/lemma | `rw [A1_conforms]`, `rw [A1_conforms] at h` |

## Pitfalls

- `unfold f; split` on a def defined by pattern matching splits the **match**, not your `if`: use `simp only [f]`.
- `split <;> simp <;> omega` fails with "`simp` made no progress" when one branch is already simple: use bullets.
- Hidden assumptions: any `axiom` not in `lean_map` is rejected; `axiom … : False` is rejected.
- `sorry`, `admit` and `native_decide` are rejected (the last one trusts the compiler).
- `opaque Foo : Type` is fine; `opaque f : Foo → Bar` needs `Inhabited Bar`.
- Keep models tiny (Nat, Bool, List, small inductives). Model *behaviour*, not the whole program.
- Field notation `o.id` needs the function to live in the type's namespace (`opaque Order.id : Order → Nat`).
- Writing Lean through a Windows PowerShell 5.1 pipe turns `→ ≤ ∀` into `?`: write the file with a file-editing
  tool or Python reading UTF-8, not `'…' | python -`.
