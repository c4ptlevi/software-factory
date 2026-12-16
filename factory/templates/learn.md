# Stage: learn

Emit **minimal, verified deltas** from all artifacts of this run (design, acceptance/validation, coding/compaction, verification review, markdown notes, useful external research, and feedback). Do not rewrite existing files.

## Original Goal
$goal

## Run History
$history

## Observations
$observations

Use repeat signatures and retry links to locate the relevant attempts in the history. Check the evidence before proposing a lesson: a repeated call or a long run alone is not a defect. Distinguish a cached failure from a fresh execution. Leave uncertain explanations for later review rather than turning them into rules.

## Design & Markdown Artifacts
$design

$md_artifacts

## Acceptance Plan & Validation Evidence
$plan

$evidence

## Coding & Compaction Summary
$diff_stat
$compact_summary

## Verification Review Findings
$review

## External Research & Doc Lookups
$research

## Feedback, Prior Replans & Failures
$feedback

## Current Global Memory (per class, max $max_chars chars each; classes: $classes)
$global_lessons

## Current Repo Memory (per class, max $max_repo_chars chars each; classes: $classes)
$repo_lessons

## Memory Classes (strictly separate — NEVER mix setup/OS with domain or code)
- **`setup`**: host/OS/Windows/PowerShell/WSL quirks, toolchains, build/test/lint commands, required env vars, build tags, baseline flakes.
- **`domain`**: repo/product domain invariants, subsystem boundaries, locking/concurrency contracts, state machines, protocol/API semantics. (Repo scope only — never global.)
- **`code`**: language/library/framework traps, error-wrapping gotchas, review/CI standards, implementation/simplification pitfalls.
- **`workflow`**: reusable debugging, negative-control, overlay, or verification techniques across runs.

## Rules
1. **Empty `{}` / `[]` is the default.** Add a bullet ONLY if it is **not visible at a glance in code** and was **directly validated or useful in this run**. Never promote an unverified claim from `design.md` or other `.md` notes into memory unless corroborated by code, test output, or logs in this run (and never copy claims flagged as false by `verify.review`).
2. **Classify strictly:** put every bullet into its exact matching class (`setup`, `domain`, `code`, `workflow`). Never put Windows/WSL/build/test-command notes in `domain` or `code`, and never put domain/code invariants in `setup`.
3. **One line per bullet:** `When <condition> -> <exact command or action>` (include exact flags, env vars, or error text; never write run summaries, PR/issue numbers, or generic coding advice).
4. **`repo_add`** (loaded ONLY for this repo, stored in `memory/repos/<repo>/<class>.md`): repo-specific `setup`, `domain`, `code`, or `workflow` bullets. **Never** restate what this task changed or fixed.
5. **`global_add`** (loaded on EVERY repo, stored in `memory/global/<class>.md` — keep near-empty): ONLY cross-repo host/OS (`setup`) or general tooling (`workflow`) quirks that apply to every repo. **Never** repo-specific facts or `domain`.
6. **`global_remove` / `repo_remove` (active pruning bar):** a lean memory outperforms a bloated one. Remove any existing bullet that is stale, contradicted by this run, obvious from code, misclassified, or redundant (merge overlapping bullets into one sharper `When <condition> -> <action>` rule).
7. **`harness_idea`** (optional one-line string or `null`; NOT injected into prompts): a concrete factory wrapper, guardrail, or skill fix — especially when a lesson has recurred across runs and should be encoded structurally instead of repeated in memory.
8. Do NOT edit repository files or run `git` / `gh`.

## Output Contract
Write `.factory/state/learn.json` (or output as final JSON):
```json
{
  "global_add": {"setup": [], "code": [], "workflow": []},
  "global_remove": {"setup": [], "code": [], "workflow": []},
  "repo_add": {"setup": [], "domain": [], "code": [], "workflow": []},
  "repo_remove": {"setup": [], "domain": [], "code": [], "workflow": []},
  "harness_idea": null
}
```
