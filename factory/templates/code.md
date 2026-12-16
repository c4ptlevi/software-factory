# Stage: code

Implement the selected approach against the current repository, original goal, acceptance plan, and verification/review feedback. Reuse sound parts of a prototype where they fit; follow the evidence for the choice, not whichever patch happened to work first.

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
1. **Own the production implementation:** use the design evidence without repeating settled experiments. Check the selected mechanism against actual callers and the closest existing implementation. Choose the smallest idiomatic integration that preserves the required fast paths, error timing, resource lifetimes, and fallback behavior. Reuse existing interfaces, pipelines, and security/resource-budget helpers; drop experimental shortcuts and instrumentation. If new evidence contradicts a design assumption, document it rather than forcing the prototype through. Load `variant-and-parity-hunt` or `security-review` if your edits touch shared helpers, dual methods, untrusted input, parsers/archives, paths, auth, or resource limits.
2. Follow repository coding guidelines (`AGENTS.md`, `CODING_STANDARDS.md`, linters) and language idioms. Verify every factual claim in any `.md`/doc/comment you write or touch directly against source code — and update `.factory/design.md` if you discover or review flags an inaccurate claim.
3. Address **every** code/test item in Feedback (failed validations, critical review findings, and minor review findings on a polish pass) cleanly and completely. If Feedback shows **only** a broken or unrunnable frozen check in `.factory/plan.json` that cannot be fixed without modifying `freeze_paths`, confirm runnable fast checks still pass and exit promptly with a short note explaining the plan defect so replanning can fix it.
4. **Inspect retained check logs first, then run targeted checks:** when retrying after validation failures, read `.factory/logs/<check-id>.log` before re-running commands; run only targeted / `"fast"` acceptance checks locally — load `empirical-experimentation` if behavior or a test failure is surprising; leave slow `"tier": "full"` suites to `verify.validate`.
5. **Self-check before finishing:** inspect `git diff --stat` and `git diff` on production files to verify all design invariants and fast paths hold, remove dead code or temporary debug leftovers (use `code-simplification` for non-trivial refactors, and `lean-proving` optionally when verifying a subtle state machine or post-fix equivalence adds real value), then re-verify fast acceptance checks still pass.
6. Keep frozen acceptance files (`.factory/plan.json` and `freeze_paths`) untouched. Existing test files are guarded against deleted lines (`protect_existing_tests`) unless listed in `.factory/plan.json`'s `"allowed_test_updates"` — keep edits to other existing test files additive, and place new tests outside selectors matched by `"expect_baseline": "pass"` guards when practical. **Review-loop tests:** add regression tests for non-trivial behavioral fixes as compact cases inside an existing test file, registering them in `.factory/extra_checks.json` (`{"checks": [{"id": "review-...", "cmd": "...", "timeout_sec": 120}]}`) when `plan.json` does not already run them. Confirm every new test fails if your fix/fallback branch is disabled.
7. Do NOT run `git commit`, `git push`, or `gh`.
