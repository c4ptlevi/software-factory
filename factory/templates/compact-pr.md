# Stage: compact-pr

## Original Goal
$goal

## Design
$design

## Acceptance Plan
$plan

Keep every goal check's original reproduction, expected outcome, command and assertions intact. Never replace the reported workload with a proxy.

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
**Your job is to actively shrink and simplify this verified diff (both production code and newly added tests) without losing behavior or test coverage.** Any mistake automatically rolls back to the verified snapshot — so actually audit and cut real bloat instead of rubber-stamping the diff as "already minimal".

> **IMPORTANT — `freeze` is LIFTED in `compact-pr`:** Unlike the `code` stage, `compact-pr` does **not** run the `freeze` guardrail. You **ARE allowed** to edit, deduplicate, tighten, and fold newly added test files listed in `freeze_paths` (and update `.factory/plan.json` and `.factory/extra_checks.json` to match). Never skip compacting or folding a newly added test file just because it appears in `freeze_paths`.

1. **Audit every changed/added file for waste (prod AND tests):** inspect every newly added or substantially modified file in `$diff_stat` before deciding what to keep:
   - **Production code:** remove dead code, single-use pass-through wrappers, duplicated branches, verbose control flow, unrelated formatting churn, or debug leftovers while preserving all cross-file fixes, fast paths, resource-limit guards, and edge-case invariants.
   - **Newly added tests:** parametrize / table-drive repetitive cases, collapse duplicated fixture builders onto minimal inline or reused repo fixtures, delete redundant or internal-detail tests that duplicate coverage or test deleted helpers, and fold small/standalone review-added test files into the main or existing test file where they belong.
2. **Simplify & prove equivalence:** Use `code-simplification` for structural simplification, the embedded Lean workflow for state-machine/table and refactor equivalence, and `property-and-differential-testing` for native replay. Keep an edit only when it is simpler/clearer and behavior-preserving. Preserve `publication` rules unchanged in the plan.
3. **Hard boundaries (enforced by guardrails):**
   - **NEVER** delete lines from **pre-existing** repo test files (`protect_existing_tests`).
   - **NEVER** remove `"goal": true` or `"guard": true` checks from `.factory/plan.json`, **NEVER** alter `"guard": true` commands, and **NEVER** expand `allowed_test_updates`.
   - **NEVER** weaken a goal test so it stops catching the original bug (`compact_pr_plan` automatically re-runs edited goal tests against unpatched base production code and rejects vacuous tests).
   - **Keep metadata in sync:** whenever you edit, rename, fold, or delete a test file, update `freeze_paths`, any affected goal check `cmd` in `.factory/plan.json`, and `.factory/extra_checks.json` (remove or update entries for folded/deleted review-added test files).
   - **Never grow the production diff:** compaction must shrink production lines/files or total lines/files without increasing production lines or production file count.
4. **Verify locally before finishing:** run the fast acceptance checks (and any extra checks in `.factory/extra_checks.json`) after your edits. Only leave the diff unchanged if, after reading each major changed prod and test file, no safe reduction exists — and explain per large file why nothing could be cut.
5. Do NOT run `git commit`, `git push`, or `gh`.
