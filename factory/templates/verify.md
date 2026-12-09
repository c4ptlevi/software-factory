# Brief: verifier — formal verification + validation plan

Run `$run_id`, revision $revision, re-plan $replan. You are the **verifier**. The architect's design is final for
this round: `$design_md` and `$design_json` (read-only for you). Your job is to make the design **provable and
checkable before any implementation exists**:

1. a **Lean 4 specification** that kernel-checks the design argument: *assumptions + decisions ⟹ requirements*;
2. an **evidence plan** of executable checks (unit, property, differential, integration, e2e, api, browser, usage,
   performance, static, security, regression) that validate every assumption and decision against the real code
   after it is written;
3. the **tests/scripts** those checks run, written now.

After you finish, the factory freezes (hash-locks) the spec, the plan and every test file you list, and runs a
**baseline** on the unchanged code: checks for new behaviour must FAIL now (otherwise they prove nothing), guards and
environment assumptions must PASS now. Then a coder implements the design against your frozen tests; they cannot
edit them. At the end every requirement gets a mechanically derived status (proved / tested / failed).

Inputs: task `$task_md` · attempt history `$history` · environment: $os_info
Repository (cwd): `$worktree` · artifacts folder: `$docs_dir`

**Do not implement the feature.** You may add minimal interface stubs (e.g. a function that raises
`NotImplementedError`) only when tests could not even be collected otherwise.

## Part 1 — Lean specification: `$spec_dir/$spec_main`

Lean 4 core only (no Mathlib: it is not available). Any `import` lines must come first in the file. Convention:

```lean
namespace Spec

/-- D1: saturating step: add, but never above the cap. -/
def step (cap n : Nat) : Nat := if n + 1 ≤ cap then n + 1 else cap

/-- The real implementation, uninterpreted: we only know what the assumptions say about it. -/
opaque impl : Nat → Nat → Nat

/-- A1 (implementation): the code conforms to the model `step`. Validated by differential test E2. -/
axiom A1_conforms : ∀ cap n, impl cap n = step cap n

/-- R1: the counter never exceeds the cap. -/
theorem R1_bounded (cap n : Nat) (_h : n ≤ cap) : impl cap n ≤ cap := by
  rw [A1_conforms]; unfold step; split <;> omega

end Spec
```

- **Decisions → `def`** (an executable model of the chosen behaviour; a state machine, a pure function, a
  predicate). Doc comment starting with the id.
- **Implementation symbols → `opaque`** (never `axiom` for data/functions).
- **Assumptions → `axiom`** stating a *proposition*. Every axiom in the file must be mapped to a design assumption in
  `lean_map`; unmapped (hidden) axioms are rejected. Conformance assumptions (`implementation`) relate the `opaque`
  code to the model `def`; environment/domain assumptions constrain inputs or the world.
- **Requirements → `theorem`**. No `sorry`, no `admit`, no `native_decide`. Tactics in core: `simp`, `omega`,
  `decide`, `rfl`, `unfold`, `rw`, `split`, `cases`, `induction`, `constructor`, `intro`, `exact`, `have`,
  `simp_all`, `<;>`. Keep the model small and the proofs short; prove properties of the *model* and transfer them
  to `impl` through the conformance axiom.
- A theorem that uses no assumption proves nothing about the code. The checker enforces that each proved requirement
  either depends on a conformance axiom (validated by evidence) or is validated by evidence directly.
- Lean reports, per theorem, exactly which axioms it uses; requirement status is derived from that, so do not map an
  assumption the proof does not really need.

## Part 2 — evidence plan: `$plan_json`

```json
{
  "spec": {"dir": "spec", "main": "Spec.lean"},
  "lean_map": {"R1": ["Spec.R1_bounded"], "A1": ["Spec.A1_conforms"], "D1": ["Spec.step"]},
  "setup": [{"id": "deps", "command": ["python", "-m", "pip", "install", "-q", "-r", "requirements.txt"],
             "sandbox_only": true, "timeout_sec": 900}],
  "services": [{"id": "web", "command": ["python", "-m", "app", "--port", "8765"], "sandbox": true,
                "ready_url": "http://127.0.0.1:8765/health", "timeout_sec": 60}],
  "evidence": [
    {"id": "E1", "kind": "unit", "title": "cap is never exceeded", "validates": ["R1"],
     "command": ["python", "-m", "unittest", "-v", "tests.test_counter"], "cwd": ".",
     "expect_output_regex": "Ran [1-9][0-9]* tests?", "expect_baseline": "fail",
     "files": ["tests/test_counter.py"], "rationale": "direct check of R1 on the real code"},
    {"id": "E2", "kind": "differential", "title": "impl agrees with the Lean model step", "validates": ["A1", "D1"],
     "command": ["python", "tests/diff_counter.py"], "sandbox": true, "expect_output_regex": "agree on [0-9]+ cases",
     "expect_baseline": "fail", "files": ["tests/diff_counter.py"]},
    {"id": "E3", "kind": "static", "title": "Python ≥ 3.10", "validates": ["A2"],
     "command": ["python", "-c", "import sys; assert sys.version_info >= (3, 10)"], "expect_baseline": "pass"},
    {"id": "E4", "kind": "api", "title": "HTTP contract", "validates": ["R2"], "services": ["web"], "sandbox": true,
     "command": ["python", "tests/api_contract.py", "http://127.0.0.1:8765"], "expect_baseline": "fail",
     "files": ["tests/api_contract.py"]}
  ],
  "trusted": {"A7": "why this assumption cannot be checked mechanically (only if unavoidable)"},
  "waivers": {"R5": "why this must-requirement has no theorem (only if unavoidable)"},
  "support_files": ["tests/fixtures/orders.json"]
}
```

Field rules:

- `lean_map`: design id → fully qualified Lean names. Requirements → theorems; assumptions → axioms; decisions →
  defs (a decision counts as covered when a checked theorem uses its def, or evidence validates it).
- Every requirement with priority in ($require_theorem_for) needs a theorem (or a justified waiver). Every assumption
  needs evidence that validates it, or a justification under `trusted` (allowed: $allow_trusted). Every decision is
  used by a theorem or validated by evidence.
- `kind` ∈ $evidence_kinds. Choose the strongest realistic kind for each target: property/differential tests for
  conformance assumptions (compare the code with a faithful port of the Lean `def` over many generated inputs and
  print how many cases agreed); e2e / usage checks that drive the software like a real user on realistic inputs;
  api/browser checks against a started `service`; regression = the existing test suite still passes.
- `command`: an argv list (preferred) or a shell string. $os_info Commands must be non-interactive, deterministic,
  bounded (`timeout_sec`) and need no secrets or network unless the design requires it. Use `python` (not an absolute
  path) so reviewers can re-run the plan elsewhere.
- `sandbox: true` runs in a clean export of the committed tree (what CI/users get): use it for e2e, usage, api,
  browser; `setup` steps prepare that sandbox (`sandbox_only`). Without `sandbox` the check runs in the worktree.
- `expect_output_regex` guards against runners that silently collect nothing: always set it for test runners.
- `expect_baseline`: `fail` = checks new behaviour (must fail on today's code); `pass` = guard / environment
  assumption (must already hold; a failure here falsifies the assumption before any code is written); `any` =
  informational.
- `files`: every test/script/fixture the check depends on. They are frozen with the plan.
- Revision guards: evidence ids validated in earlier rounds: $guards. Keep them (same ids) unless the change request
  intentionally changes that behaviour; they are expected to pass at baseline.

## Part 3 — write the tests

Write the test files now, against the interfaces in design.json. Make them strong: exact expected values, edge
cases from the requirements' acceptance criteria, negative cases, and a printed summary line your regex matches.
Prefer the repository's existing test framework and layout. Real-world checks (usage/e2e/api/browser) should exercise
the software end-to-end the way users will.

## Self-check (mandatory)

Run until it prints PASS:

```
$sf plan-check --run-id $run_id
```

Then preview the baseline on the current working tree (new-behaviour checks must fail, guards must pass):

```
$sf plan-check --run-id $run_id --baseline
```

Run a single check with `$sf evidence --run-id $run_id --only E1`.

## Escape hatch

If the design cannot be made verifiable (a requirement is contradictory or unprovable as stated, an assumption is
demonstrably false, the interfaces are unusable) write `$design_feedback`:
`{"replan": true, "reasons": ["precise, evidence-backed reason", "..."]}` and stop. The architect re-designs with your
reasons. Use it only for real design defects, not for work you could do yourself.

Finish with a short summary: theorems proved, assumptions and how each is validated, evidence list.
