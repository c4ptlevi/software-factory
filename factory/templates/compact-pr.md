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

## Available Skills (use when relevant — detailed playbooks live in each skill)
$skills

## Instructions
**All acceptance checks and review already pass.** Review the diff strictly for genuine waste and mechanical simplification while preserving full functional scope:
1. **Cut waste, preserve completeness:** remove dead code, redundant helpers, duplicated branches, unrelated formatting churn, or debug leftovers while preserving all cross-file fixes, fast paths, resource-limit guards, and adjacent-seam edge cases needed for invariant completeness.
2. **Simplify & prove equivalence:** Use `code-simplification` for the structural simplification & equivalence-proving playbook (plus `lean-proving` for state-machine/table proofs or `property-and-differential-testing` for pure/parser differential oracles when helpful). Keep an edit only when it is both simpler/clearer and equivalence-verified.
3. **Audit & compact tests too:** Review every newly added test file, fixture, and test case alongside production code:
   - Deduplicate repetitive test cases (use table-driven / parametrized tests where idiomatic for the repo).
   - Remove redundant, trivial, or internal-detail tests that duplicate coverage or test deleted helpers.
   - Replace bloated fixtures or oversized test roots with minimal inline or reused repo fixtures, and fold unnecessary brand-new test files into existing test files when appropriate.
   - NEVER delete pre-existing repo test lines (`protect_existing_tests`), NEVER remove `"goal": true` or `"guard": true` checks from `.factory/plan.json`, NEVER alter `"guard": true` commands, and NEVER weaken goal tests so they stop catching the original bug (any edited goal test is automatically re-checked against unpatched base production code and rejected if vacuous). Keep `freeze_paths`, any folded goal check `cmd`, and `.factory/extra_checks.json` (update or remove entries for folded/deleted review-added test files) in sync, and never grow the production diff.
4. Run fast acceptance checks locally to verify behavior. If both production code and tests are already minimal, make **no edits** and reply briefly.
5. Any weakened/vacuous goal test, altered guard check, failing check, or non-shrinking diff automatically rolls back to the verified snapshot.
6. Do NOT run `git commit`, `git push`, or `gh`.
