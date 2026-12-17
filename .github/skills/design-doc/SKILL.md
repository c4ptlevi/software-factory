---
name: design-doc
description: Write or revise .factory/design.md (overview & root cause, decisions table, scope/non-goals, edge cases & risks, local verification handoff map, inline Mermaid). Use during design or replanning.
---
# Engineering design doc (`.factory/design.md`)

`.factory/design.md` is the single design artifact reviewed by humans and consumed by acceptance, code, and review stages. Keep prose tight, scannable, and grounded in observed code.

## Steps

1. **Observe before designing:** read the task fully, then read the relevant source files, tests, and repo conventions. For bugs, reproduce the symptom when practical; for features, trace the real data flow and existing building blocks.
2. **Inventory symmetry, callers & parity:** grep for (a) dual/counterpart methods (`Map`/`Verify`, `Encode`/`Decode`, `Write`/`Erase`, `RangeMap`, `Sync`/`Async`), (b) caller feature flags, config gates, and composed rules, and (c) sibling backends or fallbacks (`disk` vs `inmem`, byte/hash fallback). Either handle them in-scope or explicitly record why they stay out of scope.
3. **Verify every factual claim in code:** before stating how a lock, lease, retry, timeout, default, or lower-layer helper behaves, read its implementation and cite `path:symbol` (or `path:line`). Never assert unverified behavior from memory.
4. **Scope internal flags & lifecycles tightly:** avoid leaving transient state, shutdown/closed flags, or fallback toggles active outside the exact window they protect.
5. **Compare before selecting:** distinguish competing explanations from competing fixes. For a real choice, record the success measure and test competing mechanisms before seeking prior solutions. Then compare relevant prior work where permitted. A working prototype demonstrates feasibility, not necessity.
6. **Close the invariant cleanly:** fix every adjacent seam where the new behavior would silently return wrong answers, OOM, bypass resource limits, or leave subsystem conformance tests skipped or failing — even across module boundaries — keeping edits focused on the invariant.

## Sections & visuals

- **`## Overview & Root Cause`** — observed symptom/behavior, root cause, and fix summary (2–4 crisp bullets).
- **`## Decisions & Choices`** — Markdown table (`| Decision / Choice | Alternatives Considered | Why / Trade-off |`) plus `### Scope & Non-Goals`. Include decisive evidence and what would reverse the choice, not a list of hypothetical drawbacks.
  - For prior solutions, distinguish **First pass** (hints already supplied, independent experiments and results) from **Prior work** (same-workload comparison or missing evidence, what changed, and why an equivalent submission would be useful). Preserve that distinction on replans.
- **`## Edge Cases & Risks`** — failure modes, regressions, point-of-no-return / abort safety, and healthy-path behavior backed by `path:symbol` citations.
- **`## Verification & Handoff Map`** — integration points, constraints and choices left to Code. Separate commands actually run and results from proposed fast/full checks and CI-only commands. Do not run broad suites just to populate the handoff.

Embed small inline ` ```mermaid ` diagrams (`flowchart`, `sequenceDiagram`, `stateDiagram-v2`, ≤ 10 nodes, real symbol names, 1-line italic caption) directly inside the section they clarify whenever they replace repetitive prose.

## Pitfalls

- Do not generate extra `design.json` or formal-methods IDs (`R1`/`A1`/`D1`) unless you explicitly invoke `lean-proving`.
- Do not hand off CI-only commands as local verification gates.
- On replan, keep worktree edits incremental unless the approach is fundamentally wrong (`Reset-Worktree: true`).

