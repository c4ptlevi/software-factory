# Stage: learn

Emit **minimal, verified deltas** from this run's execution facts. Do not rewrite existing files.

## Original Goal
$goal

## Run History
$history

## Feedback / Failures Encountered
$feedback

## Validation Evidence
$evidence

## Current Global Memory (`Lessons.md`, max $max_chars chars)
$global_lessons

## Current Repo Memory (max $max_repo_chars chars)
$repo_lessons

## Rules
1. **Empty `[]` is the default.** Add a bullet ONLY if it is **not visible at a glance in code** and was **directly observed in this run**.
2. **One line per bullet:** `When <condition> -> <exact command or action>` (include exact flags, env vars, or error text; never write run summaries, PR/issue numbers, or generic coding advice).
3. **`repo_add`** (loaded ONLY for this repo): exact working test/lint/build commands, required env vars or tags, known flaky tests, PR/CI/commit traps. **Never** what this task changed or fixed.
4. **`global_add`** (loaded on EVERY repo — keep near-empty): ONLY host/OS/environment quirks that affect all repos. **Never** language-specific tips or repo facts.
5. **`global_remove` / `repo_remove`**: short substrings of existing bullets that are stale, wrong, generic, or obvious from code.
6. **`harness_idea`** (optional one-line string or `null`; NOT injected into prompts): a concrete factory wrapper, guardrail, or skill fix if this run hit avoidable workflow friction.
7. Do NOT edit repository files or run `git` / `gh`.

## Output Contract
Write `.factory/state/learn.json` (or output as final JSON):
```json
{
  "global_add": [],
  "global_remove": [],
  "repo_add": [],
  "repo_remove": [],
  "harness_idea": null
}
```
