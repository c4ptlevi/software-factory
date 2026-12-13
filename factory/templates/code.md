# Stage: code

Implement the solution to satisfy the original goal, design, acceptance plan, and any verification/review feedback.

## Original Goal
$goal

## Design
$design

## Acceptance Plan
$plan

## Feedback from Previous Attempt / Review
$feedback

## Available Skills (scan before starting — load any that apply)
$skills

## Learned Lessons (prior quirks & dead ends)
$lessons

## Instructions
1. **Minimize production code changes while keeping every check passing.** Reuse existing functions, interfaces, and patterns directly in existing files rather than introducing new helper/wrapper files, extra abstraction layers, speculative defensive branches, or edits to untouched packages/layers outside the task scope.
2. Follow repository coding guidelines, language idioms, and existing patterns. Verify every factual claim in any `.md`/doc/comment you write or touch directly against source code — and if you notice an inaccurate or outdated claim in `.factory/design.md` (or review flags one), correct `.factory/design.md` too rather than leaving wrong documentation behind.
3. Address **every** code/test item in Feedback (failed validations and critical review findings) with the smallest clean change — do not spiral into broad rewrites when a localized fix resolves the finding. If Feedback shows **only** a broken or unrunnable frozen check in `.factory/plan.json` that cannot be fixed without modifying `freeze_paths`, do not thrash rewriting passing code — confirm runnable fast checks still pass and exit promptly with a short note explaining the plan defect so replanning can fix it.
4. Run targeted / `"fast"` acceptance checks locally to verify your fix; leave slow `"tier": "full"` suites to `verify.validate` instead of duplicating them.
5. **Diff-minimization pass before finishing:** inspect `git diff --stat` and `git diff` on production files, actively remove dead code, redundant helpers, speculative checks, or out-of-scope edits so the production diff is as small and clean as possible, then re-verify the fast acceptance checks still pass.
6. Do NOT modify frozen acceptance files (`.factory/plan.json` or its `freeze_paths`). Existing test files are guarded against deleted lines (`protect_existing_tests`) unless explicitly listed in `.factory/plan.json`'s `"allowed_test_updates"` — keep edits to other existing test files strictly additive, and place new tests outside selectors matched by `"expect_baseline": "pass"` guards when practical. **Review-loop tests:** whenever you add a new test file or regression check during a fix/review loop that isn't covered by an existing `plan.json` check, register it in `.factory/extra_checks.json` (`{"checks": [{"id": "review-...", "cmd": "...", "timeout_sec": 120}]}`) so `verify.validate` runs it deterministically (it never overrides frozen `plan.json` checks). Verify every new test actually fails if your new fix/fallback branch is disabled.
7. Do NOT run `git commit`, `git push`, or `gh`.
