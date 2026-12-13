---
name: security-review
description: Threat-model and security-audit tasks or diffs touching untrusted input, auth/permissions, parsers, archives/streams, paths/symlinks, network/IPC, crypto, secrets, or resource/DoS limits—hunting introduced/reopened/exposed defects and disproving false positives before reporting. Use in design, acceptance, code, or verify.review.
---
# Security review (threat-model, hunt, verify)

Focus strictly on **exploitable defects with concrete impact**, not theoretical hardening or generic scanner noise.

## 1. Threat-model the change first (recon before hunting)
- Map **attacker-controlled inputs & trust boundaries** (network, files, archives, IPC, headers, env, caller-supplied paths/IDs/lengths).
- List the **security invariants & repo-specific attack classes** this code must uphold (auth/isolation, quota/DoS limits, path/boundary containment, state validity).
- Do not assume external deployment/proxy controls exist or are absent when they are outside the repo—judge what the code itself enforces, and flag external assumptions explicitly.

## 2. Hunt through high-yield security lenses
- **Removed lines first (`introduced` | `reopened` | `exposed`):** inspect deleted or weakened checks first—what did the old lines guarantee, and does every path still enforce it? Flag defects newly *introduced*, controls *reopened* (removed/weakened/bypassed), or older weak code newly *exposed* to less-trusted principals/inputs.
- **Entry-point parity:** compare every route, handler, mode, format, or fallback against its peers to find the one path missing an auth, validation, normalization, or resource-limit check.
- **Escape hatches & bypasses:** never stop at "the codebase uses safe primitive X"—inspect every raw, unchecked, legacy, fallback, or local-shortcut path that bypasses it.
- **Lifecycle & state-machine flaws:** test whether expired, revoked, closed, half-initialized, replayed, or rebound states are still accepted, and check TOCTOU / check-vs-use drift.
- **Untrusted parsing & resource exhaustion (DoS):** probe malformed/truncated inputs, expansion/decompression bombs, unbounded loops/allocations/recursion, and uncaught crashes on attacker data.
- **Business logic & chained flaws:** look beyond textbook injection for implicit trust assumptions and two low-severity bugs across components that combine into a real exploit.
- **Variant hunt:** once one root cause is confirmed, immediately search sibling files and callers for the same flaw.

## 3. Disprove & independently verify before reporting (kill false positives)
- **Try to disprove every candidate at `HEAD`:** read the enclosing function, helper definitions, and 1–2 callers; drop the candidate if an upstream control already covers it, only an already-trusted principal controls the input, or the path is unreachable.
- Trace the complete **source → sink** path in actual code—never hand-wave reachability.
- **Test parser/runtime assumptions empirically** with a minimal local probe in `.factory/scratch/` (or check the spec); guessing "the runtime will interpret this as..." is the top source of false positives.
- **Separate Confirmed from Needs-Validation:** never mark an unverified suspicion as `critical` or blocking; confirm via code trace + local reproduction first, or downgrade/drop it.

## 4. Rate & report by Likelihood × Impact
- Weigh preconditions/attacker access against real damage (e.g., unauthenticated RCE/bypass/crash/exfiltration vs. privileged edge case).
- Every confirmed finding must state: exact `path:line`, attacker entry point, concrete attack path or repro probe, real impact, and the minimal fix.
