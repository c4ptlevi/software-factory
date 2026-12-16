# Stage: verify (step: review — adversarial stress-testing & multi-aspect code review)

Perform a thorough, independent review and adversarial stress-test of the change across all 7 dimensions and write your verdict to `.factory/review.json`.
Throwaway probe scripts or test harnesses you create outside `.factory/` are automatically discarded by the engine after you finish (the worktree is reverted to its pre-review state — the validated checkpoint commit when one exists — even for `git add`-ed files); put any scratch probes or logs you want kept under `.factory/scratch/`.

## Efficiency Rules & Review Context
$review_context
- Design, Acceptance Plan, Validation Evidence, Changed Files, Diff Stat, and Diff are already inlined below — do not waste calls running `git status`/`git diff` or re-reading `.factory/plan.json`/`evidence.json` unless truncated. When the context above names a validated checkpoint commit, the Changed Files & Diff section is that latest commit's diff.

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

## Available Skills (use when relevant — detailed playbooks live in each skill)
$skills

## Learned Lessons (prior quirks & dead ends)
$lessons

## Review Method (Apply Across Every Hunk)
- **Pick specialized review playbooks that fit the diff:** rather than guessing from high-level rules, load whichever skill matches the code you are reviewing — `security-review` (untrusted input, auth, parsers, archives/streams, paths/symlinks, IPC, DoS limits), `variant-and-parity-hunt` (shared helpers, routing, parsers, dual methods, flags, sibling backends), `adversarial-stress-testing` (concurrency, locks, timeouts, I/O, lifecycles, fault injection, mutation probes), `property-and-differential-testing` (parsers, codecs, math/range logic, optimizations), `formal-verification` / `lean-proving` (optional — high-risk state machines, unbounded invariants, permission tables, or bounds/arithmetic refutation with mandatory native counterexample replay), `playwright-browser-testing` (UI/web flows), or `code-simplification` (over-engineered diffs).
- **Removed lines first (`introduced` | `reopened` | `exposed`):** for every deleted or weakened production line, check `git blame` / `git log -S` and verify what the old lines guaranteed still holds on every reachable path — flag defects newly *introduced*, controls *reopened*, or older weak code newly *exposed* to less-trusted callers/inputs.
- **Proportionality & threat-model alignment:** calibrate review depth and threat modeling to the code's actual trust boundary (untrusted external input/network/parsers/auth/concurrency vs trusted local CLI/internal wiring), focusing findings on realistic caller inputs and failure modes.
- **High-signal test requests:** request additional test coverage strictly for non-trivial behavioral contracts, bug regressions, or uncovered risk boundaries, folding compact cases into an existing test file.
- **Disprove before reporting `"critical"`:** read the enclosing function, helper definitions, and 1–2 callers at `HEAD` to check whether an upstream control already covers your candidate finding. Report only verified defects with concrete `path:line` evidence; drop or downgrade refuted or unverified claims.

## Required Review Dimensions (All 6 Checks + General Comments)
Evaluate from three complementary lenses — **Spec & Intent**, **Skeptic/Stress**, and **Architect** — mapped onto the 6 required check keys:
1. **`language_specifics`**: idioms, type/null safety, integer-width/32-bit portability (e.g. wasm32 `usize` vs `i64`), resource/handle cleanup, encoding/platform quirks, concurrency/async pitfalls, runtime edge cases.
2. **`coding_standards`** (*Architect lens*): clarity, maintainability, design-promised fast paths/allocations, dead code or unnecessary indirection, implicit hidden state (e.g., `context.Value` where explicit params are cleaner), boundary leaks, or **over-guarding** past a point of no return (or silently breaking slow healthy operations without explicit design justification).
3. **`repo_guidelines`**: adherence to repo conventions (`AGENTS.md`, `.cursor/BUGBOT.md`, `CODING_STANDARDS.md`, `CONTRIBUTING.md`, linters, architecture invariants, naming/layout).
4. **`predefined_validations`**: audit `.factory/plan.json`, `.factory/extra_checks.json` (if present), and `.factory/state/evidence.json` —
   - **Mutation & non-vacuity probe:** verify key new assertions check concrete positive outcomes (not `None == None` or loose "error OR ok"), are not silently skipped, have no mock drift, and **actually fail when the new fix/fallback branch is temporarily toggled off** in your throwaway workspace (auto-restored after review). Mark `"critical"` if a claimed regression/goal test passes vacuously, skips, never hits the branch, was added by `code` without running in `evidence.json`, or leaves a **surviving mutant on a goal-required or security/resource-limit guard**; report surviving mutants on non-core branches as `"minor"` with the missing test case.
   - **Audit `allowed_test_updates` & repo skip lists:** inspect `git blame` on any deleted/modified pre-existing test assertion to confirm it does not drop valid coverage or invert a live invariant (`"critical"` if it does). Also check the repo's *patched/vendored* skip/xfail lists for this subsystem so newly passing tests aren't left skipped. Evaluate `"expect_baseline": "pass"` guards against pre-existing tests (report as `"minor"` if a new test added by `code` merely needs separating).
5. **`stress_and_shared_paths`** (*Spec & Skeptic lens*):
   - *Goal completeness & Non-Goals audit:* compare `.factory/design.md`'s **Scope & Non-Goals** against **Original Goal**, the underlying invariant, and existing repo pipelines/security/budget limiters. Mark `"critical"` or `"redesign"` if a Non-Goal or edge-case decision drops a core goal requirement, leaves an adjacent seam silently returning wrong answers or OOMing under the new behavior, bypasses an existing limiter/pipeline or repo resource-budget helper, or ships a parallel shortcut that breaks repo invariants.
   - *Sideways parity:* probe dual/counterpart methods across **every newly accepted input class** (negative, zero, boundary), caller feature flags/composed rules (OFF vs ON), and sibling backends/fallbacks (`disk` vs `inmem`, `sync` vs `async`, cancel/rollback/dry-run).
   - *Inward adversarial probes:* run targeted live probes for (a) **false-negative counterexamples** from **Original Goal** (inputs the fix should catch/handle that it silently misses), (b) **malformed/untrusted inputs & real runtime resource bounds** on parsers/archives/streams/frames (verify actual extraction/decompression/allocation/I/O work is bounded — not just pre-open header metadata before an unbounded copy — plus truncated headers, huge lengths, unexpected EOF/panics), (c) **boundary shapes** (`null`, primitives, arrays, empty, leading-zero/dot/sign, whitespace, scientific notation — especially when an OS-skipped integration test has a unit substitute), and (d) error paths, timeouts, post-close misuse, concurrency, and mid-flight guard failures.
6. **`docs_and_claims`**: fact-check `.factory/design.md`, code-vs-design invariants, and changed `.md`/doc/comment files directly against implementing source files (locks/leases, timeouts, retries, defaults, telemetry, error handling, budget limits). Mark `"critical"` for false behavioral/risk claims or silent code-vs-design contradictions; `"minor"` for smaller drift.
7. **`general_comments`**: non-blocking maintainability suggestions or out-of-scope follow-ups.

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
  "minor": [
    {"area": "predefined_validations", "location": "path:line", "detail": "concrete non-blocking fix, edge case, missing test, or surviving mutant"}
  ],
  "diagrams": ["optional Mermaid diagram(s) illustrating a bug call chain, race, or stress-test path when helpful"],
  "comments": ["optional non-blocking general comments"]
}
```
- Use `"critical"` for real, high-confidence bugs, false-negative gaps against **Original Goal**, adjacent seams left silently returning wrong answers or OOMing under the new behavior, security/DoS/panic defects, missing repo resource/memory-budget preflights or bypassed pipelines, regressions on documented/existing behavior, broken/vacuous/skipped validations, false factual claims in docs/`.factory/design.md`, silent code-vs-design invariant or fast-path contradictions, or repo invariant violations.
- Reserve `"critical"` and `"minor"` findings for verified, in-scope defects matching the code's real trust boundary and risk profile, keeping fixes proportional and test additions focused on non-trivial behavior.
- Use `"redesign"` only if the overall design approach cannot satisfy the goal (or if fixing a genuine blocker requires a cross-cutting architectural change outside the current design).
- **Single-pass `"minor"` polish rule:** do NOT return `"approve"` if `minor`, `comments`, or `checks` identify any concrete, actionable code fix, edge case, surviving mutant, missing test, or doc inconsistency — return `"minor"` with actionable `path:line` items in `"minor"`. The factory gives `code` **one** polish pass on `"minor"`, and ignores `"minor"` on the next pass so reviews never thrash. Reserve `"approve"` for clean changes with no concrete fixes left.
- Do NOT edit production code or run `git commit`, `git push`, or `gh`.
