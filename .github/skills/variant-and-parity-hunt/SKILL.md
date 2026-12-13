---
name: variant-and-parity-hunt
description: Find missed sibling bugs, root-cause variants, blast-radius callers, asymmetric dual methods, feature-flag bypasses, and sharp-edge API/config footguns across a codebase. Use in design, acceptance, or verify.review after identifying a root cause or reviewing any diff touching shared helpers, validation, routing, auth, parsers, or state.
---
# Variant, parity & sharp-edge hunt

One root cause rarely lives in only one function. Small diffs are not low-risk diffs — Heartbleed was 2 lines. Hunt systematically along every axis below before finalizing a design or approving a review.

## 1. Risk triage & blast-radius count (before reading details)

- **Classify by risk, not diff size:** auth, permissions, routing, parsing/escaping, serialization, locks/lifecycles, validation removal, and shared primitives are always **HIGH** risk even for a 3-line change.
- **Check `git blame` on deleted/modified checks:** run `git blame` / `git log -S` on removed or relaxed checks — if a line came from a prior `fix:` / security / CVE commit, verify the old bug is not re-introduced.
- **Count callers & compatibility (blast radius):** grep 1-hop and 2-hop callers of every modified symbol across packages. Check feature flags (`enableX`, modes), composed rules (e.g., table + shard rules), exact error types/sentinels callers match on, and backward-compatible reading of old on-disk/wire formats.

## 2. Dual-method & backend parity audit

Whenever a fix changes one side of a pair, inspect and probe its counterpart on the **exact inputs the fix newly accepts or rejects**:

| Changed | Must check counterpart |
|---|---|
| `Map` / `Route` / `Match` | `Verify`, `RangeMap`, reverse lookup, deny/allow inversion |
| `Encode` / `Serialize` / `Write` | `Decode`, `Deserialize`, `Read`, `Erase`, `Truncate`, `Delete` |
| `Sync` path | `Async` path (or explicitly record async as out-of-scope in `design.md`) |
| Primary backend (`inmem`, `hash`) | Sibling/fallback backend (`disk`, `binary`/`xxhash`, `static`) |
| `Create` / `Start` | `Update`, `Cancel`, `Rollback`, `Cleanup`, `DryRun` |

## 3. Five-step variant search (find other instances of the same bug)

1. **Extract the root cause** (why it broke, not which line): e.g., *"parsed string key falls through to raw byte hash"* or *"unescaped path overwrites parent root"*.
2. **Match the exact instance** with `grep` first to calibrate your pattern.
3. **Generalize one axis at a time** (same helper name → sibling type/file → similar parse/convert/guard pattern). Read matches after each step; stop when >50% are noise.
4. **Check cross-layer duplicates:** sibling packages often copy-paste the same helper or validation logic.
5. **Triage honestly:** include in-scope variants in the fix/review; record untouched lower-layer or out-of-scope variants explicitly under **Scope & Non-Goals** (in `design.md`) or non-blocking `comments` (in `review.json`).

## 4. Sharp-edge footgun checklist

Probe every new parameter, config, helper, or fallback for misuse traps:

- **Zero / empty / negative / null:** what do `0`, `-1`, `""`, `null`, `[]`, `{}` do? (`timeout=0` → infinite or immediate expiry? empty string → bypass?)
- **Silent bypasses:** boolean return values ignored, empty `catch`/fallback branches swallowing parse/security errors, or returning a default/no-op on malformed input.
- **Canonicalization traps:** `"02"` vs `"2"`, `".0"`, `"+1"`, `" 1 "`, `"1e2"`, `NaN`/`Inf`, `float64 > 2^53`, trailing slashes, path traversal / escaped delimiters (`~0`, `~1`, `%2F`).
- **Flag cliffs & interaction traps:** does setting flag A=off still leak new behavior? Do rule A + rule B together produce a non-monotonic or inverted allow/deny result?
- **Lifecycle leaks:** does an internal flag (`closed`, `draining`, `in_fallback`) stay stuck after the operation/context exits?

## Rationalizations to reject

| Rationalization | Required action |
|---|---|
| "It's a 4-line fix, quick review" | Classify by risk & blast radius, not line count |
| "The issue only mentioned `Map`" | Check `Verify` / `RangeMap` / sibling backends too |
| "The original PoC passes now" | Craft at least one independent root-cause variant on another entry point or input shape |
| "Callers won't pass that config" | Grep callers and test flag OFF vs ON + composed rules |
