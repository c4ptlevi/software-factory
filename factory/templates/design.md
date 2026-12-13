# Stage: design

Write a concise, actionable engineering design at `.factory/design.md` that solves the task below.

## Original Goal
$goal

## Previous Feedback (if retrying or replanning)
$feedback

## Available Skills (scan before starting — load any that apply)
$skills

## Learned Lessons (prior quirks & dead ends)
$lessons

## Instructions
1. **Understand current state first (observe before designing):**
   - Inspect repository structure, existing patterns, shared state, available utilities/APIs, and repo guidelines (`AGENTS.md`, linters, CI).
   - **For bugs/issues:** try to reproduce the symptom (run relevant tests/commands, inspect logs/state/traces) to verify the actual behavior and root cause.
   - **For features/other tasks:** trace how related components, APIs, interactions, data flows, and logs currently work and what building blocks already exist.
   - **Inventory sibling callers, dual methods & parity paths:** when fixing a bug or invariant, grep for (a) **dual/counterpart methods & lifecycles** (`Map`/`Verify`, `Encode`/`Decode`, `Write`/`Erase`, `RangeMap`, `Sync`/`Async`), (b) **caller feature flags / config gates** (`enableX`, modes, composed rules) so gated behavior stays gated and composed rules still interact cleanly, and (c) **sibling backends / fallbacks** (`disk` vs `inmem`, byte/hash fallbacks, create/cancel/rollback/cleanup/dry-run). When the root cause lives in a shared lifecycle/runner/helper mechanism, explicitly weigh fixing that shared mechanism vs patching only the single mode named in the issue; handle each in-scope counterpart or justify why it stays out of scope under **Scope & Non-Goals** rather than silently missing it.
   - **Check `git blame` before inverting existing tests or guards:** if your fix requires changing or flipping a pre-existing test assertion or removing an existing check, run `git log -S` / `git blame` on it first to verify *why* it exists and cite that evidence in `.factory/design.md` so you do not break a live invariant (e.g., feature-flag gating or copy-phase safety).
   - **Verify every factual claim in code (never guess from memory):** before stating how an existing primitive, lock, lease, retry, timeout, background worker, default, or lower-layer backend behaves, read the implementing file(s) and cite `path:symbol` (or `path:line`) in `.factory/design.md`. If you have not read the implementation, verify it first or explicitly mark it unverified / omit the claim — never assert unverified behavior as fact.
   - **Scope internal flags/state to their exact lifecycle window:** avoid leaving transient guards, closed/shutdown flags, or fallback toggles active outside the exact window they protect (e.g., post-`__exit__` or post-rollback misuse).
   - Keep tracked files untouched: put any scratch repro script, overlay, or raw logs under `.factory/scratch/`, and write your design to `.factory/design.md`.
2. **Minimize scope & code changes first, solve completely.**
   - Solve the task at the **right layer** by reusing existing primitives/APIs instead of rewriting lower-layer backends, drivers, or unrelated packages.
   - Only modify sibling implementations/backends when the task *itself* changes an interface they implement; if you notice pre-existing limitations in untouched lower layers or adjacent packages, record them under **Scope & Non-Goals** instead of pulling them into this change.
   - Prefer the **smallest, most localized diff** (small edits/callbacks in existing files over new abstraction files, wrappers, or cross-package refactors); design broader changes only when genuinely required to satisfy the goal.
3. Write `.factory/design.md` as a **concise, diagram-first engineering brief** (keep prose tight and scannable — 1–2 short sentences per bullet or table cell — and embed ` ```mermaid ` diagrams inline wherever they clarify the explanation):
   - **No separate `## Diagrams` section:** place each ` ```mermaid ` diagram (`sequenceDiagram`, `flowchart LR/TD`, `stateDiagram-v2`; ≤ 10 nodes, real file/symbol names, 1-line italic caption below) directly inside the section it explains (e.g., failure vs. fixed flow inside Overview, component flow inside Architecture/Decisions, lifecycle/point-of-no-return inside Edge Cases & Risks).
   - **`## Overview & Root Cause`** — 2–4 crisp bullets (1–2 sentences each: observed symptom/repro or traced current behavior, root cause, fix summary) plus an inline Mermaid diagram if it makes the bug/fix immediately obvious.
   - **`## Decisions & Choices`** — compact Markdown table (`| Decision / Choice | Alternatives Considered | Why / Trade-off |`; 1–2 crisp sentences per cell, no multi-sentence essays) plus an inline Mermaid component/flow diagram if helpful, followed by **`### Scope & Non-Goals`** bullets (including which sibling callers and untouched lower layers/backends stay intentionally out of scope).
   - **`## Edge Cases & Risks`** — concise bullets covering failure modes, regressions to guard against, **abort/point-of-no-return safety** (identify any irreversible/post-commit phase where failing closed mid-flight would leave worse state than continuing, and preserve existing completion behavior there — an inline `stateDiagram-v2` works well here when lifecycle states matter), and **healthy-path behavioral changes** (trace the actual lock/lease/timeout/renewal implementation in code rather than assuming background keep-alive or defaults, and state exact `path:symbol` evidence for any slow-operation or failure-mode claim).
   - **`## Verification & Handoff Map`** — concise table/bullets of touched files, symbol names, and line ranges, plus **locally runnable** fast (targeted) and full test/lint commands verified on this host (note CI-only commands separately — never hand them off as local gates).
4. `.factory/design.md` is the sole required design artifact (do not generate extra schema files like `design.json` unless you actually use Lean formalization). On a replan, your existing worktree changes and `.factory/` artifacts are preserved by default — decide whether to refine them incrementally (default) or discard the prior implementation and start clean from base. Only if the prior approach was fundamentally wrong, include a standalone line `Reset-Worktree: true` in `.factory/design.md` (and state why) so the factory resets the worktree to base before acceptance.
5. Do NOT write production code in this stage. Do NOT run `git commit`, `git push`, or `gh`.
6. Lean formalization is **not required**; only use the `lean-design-spec` skill if proving a subtle state machine or invariant adds real value.
