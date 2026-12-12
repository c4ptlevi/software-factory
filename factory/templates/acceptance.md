# Stage: acceptance

Create the executable acceptance & regression verification plan at `.factory/plan.json` (and any new test files it runs). Do NOT implement the production fix in this stage.

## Original Goal
$goal

## Design
$design

## Previous Feedback (if retrying)
$feedback

## Available Skills (optional — use any skill only if genuinely helpful)
$skills

## Learned Lessons (prior quirks & dead ends)
$lessons

## Plan Contract (`.factory/plan.json`)
Write valid JSON with this shape:
```json
{
  "freeze_paths": [".factory/plan.json", "path/to/new_acceptance_test.py"],
  "checks": [
    {
      "id": "goal-behavior",
      "description": "<1-line summary of the behavior or invariant this check verifies>",
      "cmd": "<repo-native test or verification command>",
      "goal": true,
      "expect_baseline": "fail",
      "timeout_sec": 120
    },
    {
      "id": "existing-suite",
      "description": "<1-line summary of what existing behavior this regression/lint guard covers>",
      "cmd": "<existing test/lint command>",
      "kind": "regression",
      "tier": "full",
      "guard": true,
      "expect_baseline": "pass",
      "timeout_sec": 300
    }
  ]
}
```

## Rules
1. **Every command runs locally on this exact host:** `verify.validate` executes both `"fast"` and `"full"` checks deterministically in this same shell/environment — there is no separate CI runner. Before finalizing `.factory/plan.json`, preflight every command's binary/toolchain on this host (including `"tier": "full"` checks skipped during baseline); if a repo-wide suite cannot run here, substitute the strongest locally runnable equivalent instead of freezing a guaranteed failure.
2. Include at least one check with `"goal": true` written directly from **Original Goal** (not just the design) that fails before coding (`"expect_baseline": "fail"`) and passes after coding. Reserve `"goal": true` strictly for requirements from Original Goal — put design-internal or secondary hardening checks in separate checks (without `"goal": true`) and separate test files when practical so later compaction can simplify internals without fighting frozen goal tests.
3. Include regression / lint / typecheck guards (`"guard": true`, `"expect_baseline": "pass"`) using the repository's own locally runnable tools. Mark slow suites with `"tier": "full"` (skipped in baseline and run after fast checks pass); keep targeted tests and fast linters on the default `"fast"` tier, and prefer bounded package/module suites over 30-minute whole-monorepo runs when targeted suites already cover the affected area.
4. Keep tests focused, fast, and proportional to the task (small high-signal cases well inside their timeout; prefer adding tight cases to existing test files over exhaustive matrices or heavy scaffolding). Cover key in-scope modes/boundaries from the design (e.g., dry-run, fallback/rollback, and point-of-no-return preservation when relevant), while staying strictly within Original Goal and Design Scope / Non-Goals — do NOT add checks that force edits to untouched lower layers, unrelated packages, or out-of-scope hardening. Put any new test files into `"freeze_paths"` so the coder cannot weaken them.
5. `.factory/plan.json` (with the exact schema above) is the sole plan contract, even if an optional skill shows another format. On a replan, existing worktree changes and `.factory/plan.json` are preserved unless `design` requested a worktree reset — update `.factory/plan.json` incrementally as needed and ensure every path in `freeze_paths` exists so it can be freshly frozen.
6. Lean proofs are **not required** in the plan. Put any scratch logs or temporary files under `.factory/scratch/`.
7. Do NOT run `git commit`, `git push`, or `gh`.
