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

## Available Skills (use when relevant — detailed playbooks live in each skill)
$skills

## Learned Lessons (prior quirks & dead ends)
$lessons

## Instructions
1. **Surgical, minimal production changes:** reuse existing functions, interfaces, and pipelines directly in existing files rather than adding wrapper files, speculative branches, or edits to untouched packages. Match the repository's existing style even when you would write it differently, and remove only dead code that *your* change made unused — leave adjacent working code untouched. Load `variant-and-parity-hunt` or `security-review` if your edits touch shared helpers, dual methods, untrusted input, parsers/archives, paths, auth, or resource limits.
2. Follow repository coding guidelines (`AGENTS.md`, `CODING_STANDARDS.md`, linters) and language idioms. Verify every factual claim in any `.md`/doc/comment you write or touch directly against source code — and update `.factory/design.md` if you discover or review flags an inaccurate claim.
3. Address **every** code/test item in Feedback (failed validations, critical review findings, and minor review findings on a polish pass) with the smallest clean change. If Feedback shows **only** a broken or unrunnable frozen check in `.factory/plan.json` that cannot be fixed without modifying `freeze_paths`, confirm runnable fast checks still pass and exit promptly with a short note explaining the plan defect so replanning can fix it.
4. Run targeted / `"fast"` acceptance checks locally — load `empirical-experimentation` if behavior or a test failure is surprising; leave slow `"tier": "full"` suites to `verify.validate`.
5. **Diff-minimization pass before finishing:** inspect `git diff --stat` and `git diff` on production files, cut dead code, redundant helpers, speculative checks, or out-of-scope edits without sacrificing clarity (use `code-simplification` for non-trivial refactors), then re-verify fast acceptance checks still pass.
6. Keep frozen acceptance files (`.factory/plan.json` and `freeze_paths`) untouched. Existing test files are guarded against deleted lines (`protect_existing_tests`) unless listed in `.factory/plan.json`'s `"allowed_test_updates"` — keep edits to other existing test files additive, and place new tests outside selectors matched by `"expect_baseline": "pass"` guards when practical. **Review-loop tests:** register any new test file or regression check added during a fix/review loop that isn't covered by `plan.json` in `.factory/extra_checks.json` (`{"checks": [{"id": "review-...", "cmd": "...", "timeout_sec": 120}]}`) so `verify.validate` runs it deterministically. Confirm every new test fails if your fix/fallback branch is disabled.
7. Do NOT run `git commit`, `git push`, or `gh`.
