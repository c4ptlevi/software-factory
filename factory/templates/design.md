# Stage: design

Write a concise, actionable engineering design at `.factory/design.md` that solves the task below.

## Original Goal
$goal

## Previous Feedback (if retrying or replanning)
$feedback

## Available Skills (use when relevant — detailed playbooks live in each skill)
$skills

## Learned Lessons (prior quirks & dead ends)
$lessons

## Instructions
1. **Observe & prove the current state before designing:**
   - Inspect repository structure, shared state, existing pipelines/registries/limiters, target/build profiles (e.g., 32-bit/wasm, debug vs release), repo standards (`AGENTS.md`, `.cursor/BUGBOT.md`, `CODING_STANDARDS.md`, `CONTRIBUTING.md`, linters, CI), and any skipped/xfail or patched vendored conformance tests for this subsystem.
   - **Reproduce & trace live behavior:** build a tight, deterministic failing repro (or trace live wiring/defaults/call chains) before locking onto a root cause; load `empirical-experimentation` when static reading leaves uncertainty about dynamic wiring, defaults, limits, or error paths.
   - **Check sibling & parity paths:** load `variant-and-parity-hunt` when touching shared helpers, routing, parsers, auth, dual/counterpart methods, feature flags, or sibling backends; cover every affected counterpart in scope or justify why it is genuinely unrelated under **Scope & Non-Goals**.
   - **Check security boundaries:** load `security-review` when touching untrusted input, auth/permissions, parsers, archives/streams, paths/symlinks, IPC, or resource/DoS limits.
   - **Check `git blame` before changing existing guards or tests:** run `git log -S` / `git blame` on any pre-existing guard or test assertion you plan to alter so you preserve live invariants, and cite that evidence in `.factory/design.md`.
   - **Verify every factual claim in code:** read implementing files before describing any lock, lease, retry, timeout, background worker, default, or lower-layer backend, and cite `path:symbol` (or `path:line`); mark unverified claims or omit them. Scope internal flags/state strictly to the lifecycle window they protect.
   - Keep tracked files clean: store scratch repros or logs under `.factory/scratch/` and revert any temporary probe edits so `git diff` stays empty.
2. **Solve the underlying root cause and close the invariant boundary:**
   - Identify the **core invariant** behind the issue and wire directly into the repository's **existing pipelines, registries, handlers, and security/budget/resource-limit mechanisms** so every core goal invariant and resource limiter stays active end to end. Distinguish **core goal outcomes** from non-binding issue implementation hints (e.g., *"Possible shape"*): when the repo already has a bounded subsystem for this concern, wire into it.
   - **Close adjacent seams that break the new invariant:** if an adjacent type, builtin, caller, or target width (e.g. 32-bit/wasm) would otherwise produce a silent wrong answer, OOM/panic, resource-limit bypass, or leave directly relevant subsystem/conformance tests skipped or failing when used with the new behavior, include that seam in scope — even across module boundaries. Reserve **Scope & Non-Goals** strictly for genuinely unrelated features or speculative refactoring.
3. **Write `.factory/design.md`** (use `design-doc` for section/diagram formatting):
   - Required sections: **`## Overview & Root Cause`** (observed symptom/repro, root cause, fix summary), **`## Decisions & Choices`** (compact `| Decision / Choice | Alternatives Considered | Why / Trade-off |` table + `### Scope & Non-Goals`), **`## Edge Cases & Risks`** (failure modes, abort/point-of-no-return safety, and healthy-path impact with `path:symbol` citations), and **`## Verification & Handoff Map`** (touched files/symbols plus **locally runnable** fast and full commands verified on this host; list CI-only commands separately).
   - Place concise inline ` ```mermaid ` diagrams (≤ 10 nodes, real symbols, 1-line italic caption) directly inside the section they clarify rather than in a separate Diagrams section.
4. `.factory/design.md` is the sole required design artifact. On a replan, existing worktree changes and `.factory/` artifacts are preserved by default — refine incrementally unless the prior approach was fundamentally wrong, in which case include a standalone line `Reset-Worktree: true` (with rationale) so the factory resets the worktree before acceptance.
5. Leave production code untouched in this stage; do NOT run `git commit`, `git push`, or `gh`.
6. Use `formal-verification` / `lean-proving` only when formally modeling or proving a high-risk state machine, bounds/arithmetic invariant, permission table, or codec roundtrip adds concrete value (skip for glue/IO/UI or where property/stress tests suffice).
