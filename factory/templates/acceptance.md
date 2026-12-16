# Stage: acceptance

Create the executable acceptance & regression verification plan at `.factory/plan.json` (and any new test files it runs). Do NOT implement the production fix in this stage.

## Original Goal
$goal

## Design
$design

## Previous Feedback (if retrying)
$feedback

## Available Skills (use when relevant — detailed playbooks live in each skill)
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
1. **Every command runs locally on this host (and in parallel) without silently skipping:** `verify.validate` runs both `"fast"` and `"full"` checks in this exact shell, executing checks within a tier **in parallel**. Preflight fast checks directly; for slow `"tier": "full"` guards skipped during baseline, do only a quick `<5s` binary/selector smoke check (e.g., `--version` / `--collect-only` / `-list`) instead of running the full suite here, substituting the strongest locally runnable equivalent if a repo-wide suite cannot run on this host. **Silently skipped `"goal": true` checks fail validation** (`--- SKIP:`, `0 passed`, `N skipped`, `no tests to run`), so goal tests must execute cleanly on a fresh host without relying on `design` scratch side effects. Use unique per-invocation temp paths (PID/GUID) under `.factory/scratch/` (unfrozen) for helper scripts/binaries, freezing only `.factory/plan.json` and test files. **Windows `cmd.exe` quoting:** use double quotes around regexes/`|` arguments (e.g., `go test -run "A|B"`, never single quotes).
2. **Non-vacuous goal checks at public seams:** include at least one `"goal": true` check derived directly from **Original Goal** (not only the design) with `"expect_baseline": "fail"` that covers required positive, negative/adversarial, and boundary cases (even if `design.md` tried to defer them).
   - **Assert concrete positive outcomes:** before checking `f(a) == f(b)`, assert `f(a)` returned the expected valid value; assert BOTH safety rejections AND that legitimate operations succeed (never accept "error OR ok").
   - **Test at public seams, prevent mock drift:** verify behavior through public interfaces so `compact-pr` can simplify internals without breaking frozen goal checks; keep design-internal checks non-goal. Ground any fake/mock behavior in the real dependency's code, types, or recorded output — never invent mock returns that real dependencies cannot produce.
   - **Specialized verification playbooks:** load `verification-evidence-plan` for plan design. Also load `property-and-differential-testing` before writing differential checks, checking optimization equivalence, or testing parsers/codecs/routers/math/state machines, `adversarial-stress-testing` for concurrency/locks/timeouts/I/O/lifecycles, `security-review` for untrusted input/archives/paths/auth/DoS limits, and `playwright-browser-testing` for frontend/UI flows.
3. **Regression & lint guards:** include `"guard": true`, `"expect_baseline": "pass"` checks using the repo's locally runnable tools. Put slow suites on `"tier": "full"` (prefer bounded module/package suites over whole-monorepo runs when targeted suites cover the affected area) and fast tests/linters on `"fast"`.
4. **Lean, high-signal tests & `allowed_test_updates`:**
   - **Compact, high-signal tests:** write a small set of focused, table-driven/parametrized cases covering real behavioral contracts, state transitions, and non-trivial edge cases proportional to the change's risk.
   - **Extend one existing test file by default** rather than creating standalone `*_issue_*_test.*` files unless no matching test file exists; list newly created test files in `"freeze_paths"`.
   - When the fix genuinely changes an obsolete expectation in a pre-existing test file (verified via `git blame` / `design.md`), list that relative path in optional `"allowed_test_updates"`; omit it when no pre-existing test lines need deletion.
   - Cover key in-scope boundaries (dual/sibling methods, feature-flag off/on, fallback/rollback, lifecycle windows) proportional to actual risk and the code's trust boundary. When an integration test must skip on this OS, cover the full input-shape matrix (objects, primitives, arrays, `null`, empty, malformed) in its unit substitute.
5. `.factory/plan.json` (exact schema above) is the sole plan contract. On a replan, existing worktree changes and `.factory/plan.json` are preserved unless `design` requested a reset — update incrementally and ensure every path in `freeze_paths` exists.
6. Put scratch logs/temp files under `.factory/scratch/`. Do NOT implement production code or run `git commit`, `git push`, or `gh`.
