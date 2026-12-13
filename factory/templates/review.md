# Stage: verify (step: review — adversarial stress-testing & multi-aspect code review)

Perform a thorough, independent review and adversarial stress-test of the change across all 7 dimensions and write your verdict to `.factory/review.json`.
Throwaway probe scripts or test harnesses you create outside `.factory/` are automatically discarded by the engine after you finish; put any scratch probes or logs you want kept under `.factory/scratch/`.

## Efficiency Rules (Avoid Duplicated Work)
- `verify.validate` **already executed every check in `.factory/plan.json`** on this exact worktree (results are in Validation Evidence below and `.factory/logs/`). **Do NOT re-run passing `plan.json` test/lint suites** — inspect the plan, evidence, and logs instead, and spend your execution budget on **new** targeted adversarial probes not covered by the plan.
- `$design`, `$plan`, `$evidence`, `$changed_files`, `$diff_stat`, and `$diff` are already inlined below — do not waste calls running `git status`/`git diff` or re-reading `.factory/plan.json`/`evidence.json` unless truncated.

## Original Goal
$goal

## Design
$design

## Acceptance Plan & Validation Evidence
$plan

$evidence

## Changed Files & Diff
$changed_files

$diff_stat

```diff
$diff
```

## Available Skills (scan before starting — load any that apply)
$skills

## Learned Lessons (prior quirks & dead ends)
$lessons

## Required Review Dimensions
Evaluate all 7 areas thoroughly:
1. **`language_specifics`**: language idioms, type/null safety, resource/handle cleanup, encoding/platform quirks, concurrency/async pitfalls, runtime edge cases.
2. **`coding_standards`**: **minimality, scope & abort-safety discipline** — flag over-engineering, bloated production diffs, unnecessary new files/wrappers/abstractions, hidden implicit state (e.g., `context.Value` where explicit parameters are cleaner), speculative code, or scope creep (especially new exported APIs in untouched lower layers/packages) when a smaller localized change satisfies the goal; also flag **over-guarding** where failing closed mid-operation (e.g., past a point of no return) leaves worse state than continuing or silently breaks slow healthy operations without explicit design justification.
3. **`repo_guidelines`**: adherence to repo conventions (`AGENTS.md`, linters, architecture invariants, naming/layout).
4. **`predefined_validations`**: audit `.factory/plan.json`, `.factory/extra_checks.json` (if present), and `.factory/state/evidence.json` —
   - **Test-mutation & non-vacuity probe:** inspect every new test (especially equivalence assertions like `f(a) == f(b)`, concurrency/fallback tests, and review-loop tests). Actively verify that key new assertions check the **actual expected positive outcome** (not `None == None` or loose "error OR ok") and **actually fail when the new fix/fallback branch is temporarily toggled off** in your throwaway workspace (restored automatically after review). Mark `"critical"` if a claimed regression/goal test passes vacuously, never exercises the branch it claims to cover, or was added by `code` without being executed in `evidence.json`.
   - **Audit `allowed_test_updates`:** if `.factory/plan.json` declares `allowed_test_updates` and pre-existing test lines were deleted/modified, inspect `git log`/`git blame` on the changed assertion to verify *why* it existed and confirm the change does not drop valid coverage or invert a live invariant (mark `"critical"` if it does).
   - Evaluate `"expect_baseline": "pass"` guards against pre-existing tests; do NOT mark `"critical"` merely because a new test added by `code` requires the fix (report as `"minor"` if worth separating).
5. **`stress_and_shared_paths`**: **actively rip apart and stress-test the new code in both directions** —
   - *Sideways (symmetry, callers & parity):* actively probe (a) **dual/counterpart methods & lifecycles** (`Verify`/`Decode`/`RangeMap`/`Erase`/`Async`) across **every input class** the fix newly accepts (including negative/signed/zero/boundary values — not just one happy positive example), (b) **caller feature flags, config gates & composed rules** (flag OFF vs ON, cross-rule combinations), and (c) **sibling backends, modes & fallback paths** (`disk` vs `inmem`, `sync` vs `async`, byte/hash fallbacks, create/cancel/rollback/dry-run) so none are silently broken or inconsistent unless explicitly listed in **Scope & Non-Goals**.
   - *Inward (counterexamples, failure-mode inversion & stress):* write & run targeted new probes for **boundary input shapes** (`null`, primitives `"x"`, arrays `[]`, empty, leading-zero `"02"`, leading-dot `".0"`, `"+1"`, whitespace, scientific notation, malformed values — especially when an OS-skipped integration test was replaced by a unit test), error paths, timeouts, retries, idempotency, post-close/post-`__exit__` misuse, concurrency/reentrancy, and **what happens when a new guard itself fails mid-flight** (partial state, irreversible/point-of-no-return boundaries, detached rollback, slow healthy ops). Respect the design's **Scope & Non-Goals** — do not demand changes to untouched lower-layer backends or unrelated packages unless the diff itself breaks or alters their contract.
6. **`docs_and_claims`**: **fact-check `.factory/design.md` and any changed `.md`/doc/comment files directly against the codebase** — never take claims in `.factory/design.md` at face value. Spot-check concrete statements about runtime/backend/lifecycle behavior (e.g., lock/lease renewal, timeouts, retries, defaults, error codes, concurrency, compatibility, healthy-path impact) by reading the actual implementing source files (including lower-layer helpers those claims describe). Mark `"critical"` if any `.md` file or `.factory/design.md` states a false claim that introduces incorrect documentation, misrepresents a user-facing behavioral change/risk, or relies on a false invariant; mark `"minor"` only for harmless wording drift.
7. **`general_comments`**: minor improvements, docs, maintainability suggestions, or out-of-scope follow-ups (non-blocking).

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
    "stress_and_shared_paths": "pass | minor | critical — brief note",
    "docs_and_claims": "pass | minor | critical — brief note"
  },
  "critical": [
    {"area": "stress_and_shared_paths", "location": "path:line", "detail": "exact bug/regression, reproduction probe/output, and required fix"}
  ],
  "diagrams": ["optional Mermaid diagram(s) illustrating a bug call chain, race, or stress-test path when helpful"],
  "comments": ["optional non-blocking general comments"]
}
```
- Use `"critical"` only for real, high-confidence bugs, regressions on documented/existing behavior, broken/vacuous validations, false factual claims in `.md`/doc files or `.factory/design.md` that misstate runtime behavior/risks, security/correctness defects, repo invariant violations, or clearly over-engineered/over-scoped production diffs where a much smaller localized fix works (specify exactly what to trim).
- Do NOT mark `"critical"` for pre-existing limitations in untouched lower layers/backends, out-of-scope hardening beyond the task's goal/non-goals, narrowing an already-acknowledged non-fenced race window if fixing it would require new exported APIs or edits in untouched lower-layer packages, contrived edge cases that only "worked" before *because of the bug being fixed*, or speculative unverified edge cases — record those as non-blocking `comments` instead of forcing `code` to bloat the diff or break package boundaries.
- Use `"redesign"` only if the overall design approach cannot satisfy the goal (or if fixing a genuine blocker requires a cross-cutting architectural change outside the current design).
- Use `"minor"` or `"approve"` when there are no blocking defects.
- Do NOT edit production code or run `git commit`, `git push`, or `gh`.
