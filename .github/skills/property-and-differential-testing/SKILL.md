---
name: property-and-differential-testing
description: Design non-vacuous property-based, metamorphic, and differential tests over whole input domains with reachability markers, tautology/vacuity detection, and dependency-free seeded harnesses. Use in acceptance or verify.review when writing or auditing tests for parsers, normalizers, codecs, routers, vindexes, state machines, or optimizations.
---
# Property & differential testing

An example test checks one point. A property or differential test checks a rule across hundreds of generated inputs and hunts for the counterexample you forgot to imagine. Use this whenever the code has an algebraic shape, a reference/sibling implementation, or a rich input grammar; for plain glue/IO code with no such shape, stick to crisp example tests.

## 1. Pick the strongest property the code supports

Strength ladder (weakest → strongest — always aim as high as the code allows):

| Level | Formula | Best fit |
|---|---|---|
| **Oracle / Differential** | `new(x) == reference(x)` or `disk(x) == inmem(x)` | Refactors, sibling backends, type-normalized lookups |
| **Roundtrip / Inverse** | `decode(encode(x)) == x`, `verify(x, map(x)) == true` | Codecs, parsers, escaping, hashing/vindex pairs |
| **Idempotence** | `norm(norm(x)) == norm(x)` | Normalizers, canonicalizers, deduplication, sorting |
| **Metamorphic** | `f(equivalent(x)) == f(x)` (e.g., `hash(Decimal("1.00")) == hash(Int(1))`) | Format/type equivalence, query rewriting, caching |
| **Invariant** | `P(state)` holds before and after every op sequence | State machines, routers, quotas, bundle root isolation |
| **Type / No-crash** | Never panics; returns valid typed error on bad input | Untrusted parsers (combine with a stronger property above) |

## 2. Three ways a test silently asserts nothing (NEVER ship these)

1. **Vacuous equivalence (`None == None`):**
   - Bad: `assert map(Decimal("1.00")) == map(Int(1))` — passes vacuously if BOTH return `DestinationNone` or error!
   - Good: **first** assert `res_int` is a concrete valid destination/value, **then** assert `res_dec == res_int` AND `verify(Decimal("1.00"), res_int) is True`.
2. **Permissive "error OR ok":**
   - Bad: accept either an error or success when a valid second operation must succeed while blocking the malicious first one.
   - Good: assert BOTH the security/safety rejection AND that the legitimate payload is present/readable afterward.
3. **Tautology or over-filtered generator:**
   - Do not restate the implementation as the oracle (`assert add(a, b) == a + b`).
   - Do not reject 99% of generated inputs with `if not valid(x): continue` — generate valid + targeted boundary shapes directly and assert a non-zero tested-case count (`assert checked >= 100`).

## 3. Reachability proof on baseline-failing checks

A non-zero exit code on baseline does not prove the bug reproduced — a syntax error, missing import, bad shell quote, or broken fixture also exits non-zero.

- In acceptance checks (`"expect_baseline": "fail"`), verify baseline logs show the **target assertion failed** (not a harness/build/quoting error).
- For standalone probe scripts, print an explicit marker (e.g., `print("PROBE_REACHED", flush=True)`) right before the assertion so stdout proves execution reached the check.

## 4. Dependency-free seeded harness (works in any repo)

Prefer the repo's existing PBT library (`hypothesis`, `rapid`, `fast-check`, `proptest`, `testing.F`) when already installed. Otherwise, stdlib seeded randomness needs zero new dependencies:

```python
import random

rng = random.Random(20261213)  # fixed seed -> deterministic & replayable
edges = ["", "0", "-0", "+1", "02", ".0", "1.00", " 1 ", "1e2", "9007199254740993"]
corpus = edges + [f"{rng.randint(-10**9, 10**9)}.{rng.choice(['0', '00', '5'])}" for _ in range(500)]
checked = 0
for raw in corpus:
    got = parse_and_map(raw)
    if is_integral(raw):
        want = map_int(int(float(raw)))
        assert want is not None, f"oracle failed on {raw!r}"   # positive assertion first!
        assert got == want, f"mismatch for {raw!r}: {got} != {want}"
        assert verify(raw, got) is True, f"dual Verify failed for {raw!r}"
        checked += 1
assert checked > 50, "vacuous: too few integral cases checked"
```
