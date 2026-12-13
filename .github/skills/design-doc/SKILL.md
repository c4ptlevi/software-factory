---
name: design-doc
description: Write a concise, diagram-first engineering design doc at .factory/design.md (overview & root cause, decisions & choices, scope/non-goals, edge cases & risks, verification handoff map). Use when planning a change, writing or revising .factory/design.md, or re-planning after failed verification.
---
# Engineering design doc (`.factory/design.md`)

`.factory/design.md` is the single design artifact reviewed by humans and consumed by acceptance, code, and review stages. Keep prose tight, scannable, and grounded in observed code.

## Steps

1. **Observe before designing:** read the task fully, then read the relevant source files, tests, and repo conventions. For bugs, reproduce the symptom when practical; for features, trace the real data flow and existing building blocks.
2. **Inventory symmetry, callers & parity:** grep for (a) dual/counterpart methods (`Map`/`Verify`, `Encode`/`Decode`, `Write`/`Erase`, `RangeMap`, `Sync`/`Async`), (b) caller feature flags, config gates, and composed rules, and (c) sibling backends or fallbacks (`disk` vs `inmem`, byte/hash fallback). Either handle them in-scope or explicitly record why they stay out of scope.
3. **Verify every factual claim in code:** before stating how a lock, lease, retry, timeout, default, or lower-layer helper behaves, read its implementation and cite `path:symbol` (or `path:line`). Never assert unverified behavior from memory.
4. **Scope internal flags & lifecycles tightly:** avoid leaving transient state, shutdown/closed flags, or fallback toggles active outside the exact window they protect.
5. **Resolve open choices from the codebase first:** follow the task wording first, then the closest analogous sibling in the repo, then the smallest localized change.
6. **Keep scope minimal:** solve at the right layer using existing primitives instead of inventing new wrappers or modifying untouched lower layers.

## Sections & visuals

- **`## Overview & Root Cause`** — observed symptom/behavior, root cause, and fix summary (2–4 crisp bullets).
- **`## Decisions & Choices`** — Markdown table (`| Decision / Choice | Alternatives Considered | Why / Trade-off |`) plus `### Scope & Non-Goals`.
- **`## Edge Cases & Risks`** — failure modes, regressions, point-of-no-return / abort safety, and healthy-path behavior backed by `path:symbol` citations.
- **`## Verification & Handoff Map`** — touched files/symbols plus **locally runnable** fast and full test/lint commands verified on this host.

Embed small inline ` ```mermaid ` diagrams (`flowchart`, `sequenceDiagram`, `stateDiagram-v2`, ≤ 10 nodes, real symbol names, 1-line italic caption) directly inside the section they clarify whenever they replace repetitive prose.

## Pitfalls

- Do not generate extra `design.json` or formal-methods IDs (`R1`/`A1`/`D1`) unless you explicitly invoke `lean-design-spec`.
- Do not hand off CI-only commands as local verification gates.
- On replan, keep worktree edits incremental unless the approach is fundamentally wrong (`Reset-Worktree: true`).

