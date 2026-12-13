# Stage: acceptance

Create the executable acceptance & regression verification plan at `.factory/plan.json` (and any new test files it runs). Do NOT implement the production fix in this stage.

## Original Goal
$goal

## Design
$design

## Previous Feedback (if retrying)
$feedback

## Available Skills (scan before starting — load any that apply)
$skills

## Learned Lessons (prior quirks & dead ends)
$lessons

## Plan Contract (`.factory/plan.json`)
Write valid JSON with this shape:
```json
{
  "freeze_paths": [".factory/plan.json", "path/to/new_acceptance_test.py"],
  "allowed_test_updates": ["path/to/existing_test_whose_assertion_must_change.py"],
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
1. **Every command runs locally on this exact host (and in parallel):** `verify.validate` executes both `"fast"` and `"full"` checks deterministically in this same shell/environment — there is no separate CI runner, and checks within a tier run **in parallel**. Before finalizing `.factory/plan.json`, preflight every command's binary/toolchain on this host (including `"tier": "full"` checks skipped during baseline); if a repo-wide suite cannot run here, substitute the strongest locally runnable equivalent instead of freezing a guaranteed failure. Any helper script or compiled test binary must use per-invocation unique temp paths (PID or GUID) so concurrent checks never collide, and should live under `.factory/scratch/` (unfrozen) while freezing only `.factory/plan.json` and test files. **Windows `cmd.exe` quoting:** on Windows, commands run under `cmd.exe` where single quotes are literal — NEVER wrap regexes or `|` arguments in single quotes (e.g., use `go test -run "A|B"`, not `-run 'A|B'`).
2. **Non-vacuous goal checks from Original Goal:** include at least one `"goal": true` check written directly from **Original Goal** (not just the design) that fails before coding (`"expect_baseline": "fail"`) and passes after coding. Assert the **actual positive expected outcome**, never a vacuous check:
   - Never assert only `f(a) == f(b)` without first asserting `f(a)` returned the expected valid/non-error value (prevents `None == None` / `DestinationNone == DestinationNone` vacuous passes).
   - Never accept "either error or success" when the goal expects legitimate operations to succeed — assert BOTH the safety/security invariant AND that valid operations produce the expected data/result.
   - Reserve `"goal": true` strictly for requirements from Original Goal; put design-internal or secondary checks in separate non-goal checks so later compaction can simplify internals without fighting frozen goal tests.
3. Include regression / lint / typecheck guards (`"guard": true`, `"expect_baseline": "pass"`) using the repository's own locally runnable tools. Mark slow suites with `"tier": "full"` (skipped in baseline and run after fast checks pass); keep targeted tests and fast linters on the default `"fast"` tier, and prefer bounded package/module suites over 30-minute whole-monorepo runs when targeted suites already cover the affected area.
4. **Test layout, boundaries & `allowed_test_updates`:**
   - **Extend existing test files by default** (add tight test functions/cases directly in the module's existing test file rather than creating extra standalone `*_issue_*_test.*` files unless no matching test file exists). Put any newly created test files in `"freeze_paths"`.
   - If the fix genuinely changes an obsolete expectation in a pre-existing test file (verified via `git blame` / `design.md` as not guarding an active invariant), list that relative path in optional `"allowed_test_updates"` (instead of working around `protect_existing_tests` with hacky edits); omit `"allowed_test_updates"` when no pre-existing test lines need deletion.
   - Cover key in-scope boundaries from the design (dual/sibling methods, feature-flag off/on, fallback/rollback, concurrency/lifecycle windows). When an integration check must be skipped on the host OS, make its unit substitute cover the full input-shape matrix (objects, primitives, arrays, `null`, empty, malformed/error inputs — not only happy-path objects). Stay strictly within Original Goal and Design Scope / Non-Goals.
5. `.factory/plan.json` (with the exact schema above) is the sole plan contract, even if an optional skill shows another format. On a replan, existing worktree changes and `.factory/plan.json` are preserved unless `design` requested a worktree reset — update `.factory/plan.json` incrementally as needed and ensure every path in `freeze_paths` exists so it can be freshly frozen.
6. Lean proofs are **not required** in the plan. Put any scratch logs or temporary files under `.factory/scratch/`.
7. Do NOT run `git commit`, `git push`, or `gh`.
