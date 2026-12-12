# Stage: design

Write a concise, actionable engineering design at `.factory/design.md` that solves the task below.

## Original Goal
$goal

## Previous Feedback (if retrying or replanning)
$feedback

## Available Skills (optional — use any skill only if genuinely helpful)
$skills

## Learned Lessons (prior quirks & dead ends)
$lessons

## Instructions
1. **Understand current state first (observe before designing):**
   - Inspect repository structure, existing patterns, shared state, available utilities/APIs, and repo guidelines (`AGENTS.md`, linters, CI).
   - **For bugs/issues:** try to reproduce the symptom (run relevant tests/commands, inspect logs/state/traces) to verify the actual behavior and root cause.
   - **For features/other tasks:** trace how related components, APIs, interactions, data flows, and logs currently work and what building blocks already exist.
   - Keep tracked files untouched: put any scratch repro script, overlay, or raw logs under `.factory/scratch/`, and write your design to `.factory/design.md`.
2. **Evaluate solution options, then prefer surgical first, solve completely.** Consider the viable ways to solve the task (reusing existing mechanisms vs new changes) and their trade-offs. Pick the smallest complete change that cleanly solves it; design broader changes only when genuinely needed.
3. Write `.factory/design.md` covering:
   - **Current state & observations:** repro output/root cause (for bugs) or traced APIs, interactions, logs, and available primitives (for other work)
   - **Problem & requirements** traced directly to the original goal
   - **Options considered & chosen design:** candidate solutions with brief trade-offs, why the chosen approach fits best, exact touched files, shared-state invariants, and a compact ASCII flow/architecture diagram (`<= 8` lines) showing the core control/data flow
   - **Edge cases, failure modes, and regressions** to guard against
   - **Verification strategy** (what existing + new tests will prove it works)
   - **Handoff map:** exact file paths, symbol names, and line ranges to edit/test, plus **locally runnable** fast (targeted) and full test/lint commands verified on this host so downstream stages do not re-discover them (note any CI-only commands that cannot run in this environment separately — do not hand them off as local gates)
4. `.factory/design.md` is the sole required design artifact (do not generate extra schema files like `design.json` unless you actually use Lean formalization). On a replan after failed validation, tracked files were reset to base — revise `.factory/design.md` directly to fix the root cause (including broken check assumptions) rather than treating prior `.factory/plan.json` or frozen files as immutable.
5. Do NOT write production code in this stage. Do NOT run `git commit`, `git push`, or `gh`.
6. Lean formalization is **not required**; only use the `lean-design-spec` skill if proving a subtle state machine or invariant adds real value.
