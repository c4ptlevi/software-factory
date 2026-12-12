# Stage: verify (step: review — multi-aspect code & blast-radius review)

Perform a thorough, independent review of the change across all 6 required dimensions and write your verdict to `.factory/review.json`.

## Original Goal
$goal

## Design
$design

## Acceptance Plan & Validation Evidence
$plan

$evidence

## Adversarial Swarm & Stress-Test Report
$swarm

## Changed Files & Diff
$changed_files

$diff_stat

```diff
$diff
```

## Available Skills (optional — use any skill only if genuinely helpful)
$skills

## Learned Lessons (prior quirks & dead ends)
$lessons

## Required Review Dimensions
Evaluate all 6 areas thoroughly:
1. **`language_specifics`**: language idioms, type/null safety, resource/handle cleanup, encoding/platform quirks, concurrency/async pitfalls, runtime edge cases.
2. **`coding_standards`**: proportionality (flag unjustified bloat — unnecessary wrappers, helpers, or boilerplate when a small surgical fix clearly would do the job cleanly; allow larger changes when genuinely required), clarity, simplicity, error handling, and avoiding brittle branching.
3. **`repo_guidelines`**: adherence to repo conventions (`AGENTS.md`, linters, architecture invariants, naming/layout).
4. **`predefined_validations`**: audit `.factory/plan.json` and `.factory/state/evidence.json` — confirm the predefined checks really test the goal and regressions, without vacuous or bypassed assertions.
5. **`stress_and_shared_paths`**: rip apart the new code & incorporate `.factory/swarm.md` — check all flows, shared paths, shared state, shared output state, alternative paths touching the same shared state, and side effects on unrelated features.
6. **`general_comments`**: minor improvements, docs, maintainability suggestions (non-blocking).

## Output Contract (`.factory/review.json`)
Write valid JSON to `.factory/review.json`:
```json
{
  "verdict": "approve | minor | critical | redesign",
  "summary": "1-3 sentence executive verdict",
  "checks": {
    "language_specifics": "pass | minor | critical — brief note",
    "coding_standards": "pass | minor | critical — brief note",
    "repo_guidelines": "pass | minor | critical — brief note",
    "predefined_validations": "pass | minor | critical — brief note",
    "stress_and_shared_paths": "pass | minor | critical — brief note"
  },
  "critical": [
    {"area": "stress_and_shared_paths", "location": "path:line", "detail": "exact bug/regression and required fix"}
  ],
  "comments": ["optional non-blocking general comments"]
}
```
- Use `"critical"` whenever there is a real bug, regression, shared-state breakage, broken validation, security/correctness defect, violation of repo invariants, or an unjustified bloated diff where a small surgical change would clearly solve the task cleanly (do not flag genuinely necessary larger changes).
- Use `"redesign"` only if the overall design approach cannot satisfy the goal.
- Use `"minor"` or `"approve"` when there are no blocking defects.
- Do NOT edit production code or run `git commit`, `git push`, or `gh`.
