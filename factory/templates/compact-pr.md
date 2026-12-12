# Stage: compact-pr

## Original Goal
$goal

## Design
$design

## Acceptance Plan
$plan

## Current Verified Diff Stat
$diff_stat

## Current Verified Diff
$diff

## Feedback from Previous compact-pr Attempt
$feedback

## Learned Lessons
$lessons

## Available Skills
$skills

## Instructions
**All acceptance checks and review already pass.** Before touching code, step back and challenge the current diff from first principles against the original goal:
1. **Question every file & scope:** For each file in the diff stat above, ask whether touching it is even needed for the goal. Revert whole files or hunks that solve speculative/adjacent problems, add unnecessary cross-package or exported APIs, refactor unrelated code, over-guard irreversible/post-commit paths, or expand scope beyond the issue.
2. **Simplify the mechanism:** Ask if the whole fix can be expressed far more simply — fewer states, branches, helpers, wrappers, or new files — by reusing existing repo primitives directly instead of layering new abstractions.
3. **Prove risky simplifications (optional):** If a simplification collapses tricky state transitions, edge-case guards, or concurrency/ordering invariants, you may use the `lean-design-spec` skill (in `.factory/` scratch files, never in the PR) to check that the simpler logic preserves the required invariants before editing.
4. **Checks & tests:** NEVER alter/remove `"goal": true` or `"guard": true` checks in `.factory/plan.json`, their test files, or pre-existing repo test lines (`protect_existing_tests`). You MAY prune non-goal/non-guard checks and newly created test files that only tested code you removed (keep `freeze_paths` updated).
5. Run fast acceptance checks locally to verify behavior. If the scope and diff are already minimal, make **no edits** and reply briefly.
6. Any altered goal/guard check, failing check, or non-shrinking diff automatically rolls back to the verified snapshot.
7. Do NOT run `git commit`, `git push`, or `gh`.
