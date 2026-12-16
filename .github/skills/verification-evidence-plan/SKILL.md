---
name: verification-evidence-plan
description: Build executable .factory/plan.json checks (goal, regression, property, differential, integration, security) at public seams before coding—preventing vacuous baselines, mock drift, and OS-skip gaps. Use in acceptance or when fixing failing/vacuous checks.
---
# Acceptance & verification plan (`.factory/plan.json`)

Write executable checks in `.factory/plan.json` (plus focused repo-native tests) before implementation begins.

## Goal checks first (and never vacuous)

- Derive `"goal": true` checks directly from **Original Goal** and relevant follow-ups. Each must include `"reproduction"` (a verbatim task excerpt), `"expected"` (the observable outcome asserted by the command) and `"expect_baseline": "fail"`. Preserve the original interface and workload. Keep proxies diagnostic: a faster downstream stage does not prove an upstream regression is fixed.
- Always assert the **actual positive expected value**, never only `f(a) == f(b)` (which passes vacuously if both return `None` / error / empty), and never accept "error OR success" when valid operations must succeed.
- **Test at public seams:** observe behavior through public interfaces rather than private helpers so `compact-pr` can refactor internals cleanly without breaking frozen goal tests.
- **Prevent mock drift:** ground every fake/mock's return values, errors, and side effects in the real dependency's code, types, or recorded output—never invent mock behavior that the real dependency cannot produce.
- Keep design-internal or secondary hardening checks separate (without `"goal": true`) so later compaction can simplify internals cleanly.

## Plan schema (`.factory/plan.json`)

```json
{
  "freeze_paths": [".factory/plan.json", "path/to/new_test.py"],
  "allowed_test_updates": ["path/to/existing_test_whose_assertion_must_change.py"],
  "checks": [
    {
      "id": "goal-behavior",
      "description": "1-line summary of the verified behavior",
      "cmd": "python -m unittest tests.test_module",
      "goal": true,
      "expect_baseline": "fail",
      "timeout_sec": 120
    },
    {
      "id": "existing-suite",
      "description": "Existing module regression suite",
      "cmd": "python -m unittest discover -s tests",
      "kind": "regression",
      "tier": "full",
      "guard": true,
      "expect_baseline": "pass",
      "timeout_sec": 300
    }
  ]
}
```

## Baseline semantics (verified automatically before coding)

- `"expect_baseline": "fail"` — new behavior; MUST fail on base code (otherwise flagged vacuous).
- `"expect_baseline": "pass"` — regression/lint guard; MUST already pass on base code (otherwise flagged broken).
- `"tier": "full"` — skipped during baseline and run after `"fast"` checks pass during `verify.validate`.

## Rules for robust, lean checks

- **Compact, high-signal tests:** write a small, table-driven/parametrized set of cases targeting real behavioral contracts, state transitions, and non-trivial edge cases proportional to the change's risk.
- **Extend one existing test file by default** instead of creating extra `*_issue_*_test.*` files; use `"allowed_test_updates"` only when the fix genuinely flips an obsolete pre-existing test assertion.
- **Preflight every command on this exact host** (including `"tier": "full"`). On Windows `cmd.exe`, NEVER wrap regexes or `|` arguments in single quotes (use `go test -run "A|B"`, not `-run 'A|B'`).
- **OS-skipped integration substitutes:** if an integration test must be skipped on the host OS, cover the full input-shape matrix in the unit substitute (objects, primitives, arrays, `null`, empty, malformed/error cases).
- **Deterministic & bounded:** fixed random seeds, no external network unless required, explicit `timeout_sec`.
- **Dual methods & boundaries:** cover counterpart methods (`Map`/`Verify`, `Encode`/`Decode`, `Sync`/`Async`), feature-flag off/on, and fallback/rollback paths in-scope.

