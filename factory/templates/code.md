# Stage: code

Implement the solution to satisfy the original goal, design, acceptance plan, and any verification/review feedback.

## Original Goal
$goal

## Design
$design

## Acceptance Plan
$plan

## Feedback from Previous Attempt / Swarm / Review
$feedback

## Available Skills (optional — use any skill only if genuinely helpful)
$skills

## Learned Lessons (prior quirks & dead ends)
$lessons

## Instructions
1. **Prefer surgical first, solve completely.** Check first whether a small surgical change cleanly solves the task — if less code does the job properly, prefer less code. If the problem genuinely requires a larger change, implement it cleanly; just avoid unnecessary wrappers, boilerplate, or unrelated refactors.
2. Follow repository coding guidelines, language idioms, and existing patterns.
3. Address **every** code/test item in Feedback (failed validations, swarm breakages, critical review findings). If Feedback shows **only** a broken or unrunnable frozen check in `.factory/plan.json` that cannot be fixed without modifying `freeze_paths`, do not thrash rewriting passing code — confirm runnable fast checks still pass and exit promptly with a short note explaining the plan defect so replanning can fix it.
4. Run targeted / `"fast"` acceptance checks locally to verify your fix; leave slow `"tier": "full"` suites to `verify.validate` instead of duplicating them.
5. Do NOT modify frozen acceptance files (`.factory/plan.json` or its `freeze_paths`). Existing test files are guarded against deleted lines (`protect_existing_tests`) — keep edits to existing test files strictly additive (add new test cases or helper setup rather than deleting or rewriting existing test lines).
6. Do NOT run `git commit`, `git push`, or `gh`.
