---
name: adversarial-stress-testing
description: Stress-test diffs or acceptance plans touching concurrency, shutdown/lifecycles, locks/leases, timeouts, I/O, caches, fallbacks, or state transitions using Source x Sink matrices, delay/barrier race sweeps, mid-flight fault injection, seeded swarm fuzzing, and branch-toggle mutation probes. Use in verify.review or acceptance.
---
# Adversarial stress testing & extreme failure search

Example tests prove one happy path works. Adversarial stress probes actively try to break the fix across timings, interleavings, state combinations, and injected faults. Put throwaway probe scripts under `.factory/scratch/` (or outside `.factory/` during `verify.review`, where the engine restores tracked files automatically).

**Applicability:** Use this playbook when the diff touches concurrency/races, untrusted external inputs, network/IPC, locks/leases/timeouts, parsers/codecs, or multi-step storage transactions. Focus probes on realistic inputs and failure modes at the code's actual trust boundary, keeping findings and fixes proportional to the change.

## 1. Source × Sink state matrix (build before writing probes)

Do not invent ad-hoc cases — cross every relevant **Source** state, **Sink** state, and **Config/Flag** state, and probe every non-trivial cell:

| Axis | States to cross |
|---|---|
| **Source (input / producer)** | empty, missing, `null`, primitive (`"x"`, `0`, `-1`), array `[]`, malformed/unparseable, duplicate, leading-zero/dot/sign (`"02"`, `".0"`, `"+1"`, whitespace), huge/boundary, concurrent writer |
| **Sink (target / store / consumer)** | fresh/empty, already populated, overlapping/shadowed keys or roots, read-only, full/quota error, mid-commit, stale lease, already-closed, **reused after `__exit__`/close** |
| **Config / mode** | feature flag OFF vs ON, composed rules (A + B together), sync vs async, fallback backend (`disk` vs `inmem`, byte vs numeric fallback) |

When an integration test must be skipped on the host OS, run the full matrix in the unit substitute — especially non-object shapes (`"x"`, `[]`, `null`), not just happy-path dicts/objects.

## 2. Time-delay & schedule sweeps ("BUGGIFY" races)

Real races hide inside sub-millisecond windows that a single clean run never hits.

- **Sweep delays across boundaries:** wrap callbacks, writes, flushes, or lock releases with delays `[0ms, 0.2ms, 1ms, 5ms, 25ms, >timeout]` to hit before/during/after shutdown, cancel, or lease expiry.
- **Force exact overlap with barriers:**
  - Python threads: `threading.Barrier(2)` right before the state transition + `sys.setswitchinterval(1e-6)` over 200+ iterations.
  - Python asyncio: inject `await asyncio.sleep(0)` between reads/writes and cancel a sibling mid-`await` (`task.cancel()`) to catch lost writes on `CancelledError`.
  - Go: close a `start := make(chan struct{})` channel in goroutines + `runtime.Gosched()` + `go test -race -count=20`.
- **Re-entry & post-close misuse:** call `submit()`/`write()`/`close()` *during* teardown, *twice* concurrently, and *after* `__exit__`/`Close()` returns — verify transient shutdown flags do not remain armed or leak handles/threads.

```python
# Minimal barrier + delay sweep probe (Python stdlib only)
import threading, time
for delay_ms in (0.0, 0.5, 2.0, 10.0):
    gate = threading.Barrier(2)
    def slow_writer():
        gate.wait(); time.sleep(delay_ms / 1000.0); do_write()
    def failing_sibling():
        gate.wait(); trigger_failure()
    # Run both, then assert slow_writer's state was NOT silently lost
```

## 3. Mid-flight fault & abort injection

Inject an error, cancellation, or timeout at **every boundary** in the new flow:

1. **Before side effect** — must fail cleanly with zero partial mutation.
2. **Mid-flight (after step 1, before commit)** — must roll back cleanly, release locks/FDs, and leave sink consistent for the next caller.
3. **Past point-of-no-return (after commit / publish)** — failing closed must NOT leave worse state than finishing; verify completion/cleanup still succeeds.
4. **Inside `defer` / `__exit__` / callback** — secondary failure must not swallow the primary error or skip resource cleanup.
5. **Fail-on-Nth-call sweep & leak check:** wrap I/O/storage/RPC helpers to fail on call `k = 1..N` in a loop (hits every boundary automatically) and compare open FDs / threads / goroutines / temp files before and after injected faults.

## 4. Seeded swarm fuzzing + counterexample shrinking

When logic involves sequences of operations, rules, or parsers, sweep 500–2000 seeded random scenarios (stdlib `random.Random(seed)` / Go `math/rand`, zero extra deps):

- **Swarm testing:** per seed, randomly toggle which operations/faults/input classes are enabled so rare combinations (e.g., only deletes + overlapping roots, no creates) get explored.
- **Shrink on failure:** once a seed fails, greedily drop one op/input at a time while the failure still reproduces so your review finding or regression test is a minimal 3-line repro.

## 5. Branch-toggle mutation probes (kill vacuous tests)

Before trusting a passing test (especially a concurrency, fallback, or review-loop test):

1. Temporarily apply a targeted mutation to 3–5 high-risk changed lines in your throwaway workspace: disable the new fix/fallback branch, flip `if` (`true`/`false`), shift a boundary (`<` ↔ `<=`), delete a state-update/cleanup statement, or inject an early error return.
2. Re-run the test that claims to cover that line.
3. **If the test still passes, it is vacuous, missing a boundary assertion, or never hits the branch** — flag as `"critical"` in `verify.review` (or strengthen the test in `acceptance`/`code`).

## Rationalizations to reject

| Rationalization | Action |
|---|---|
| "It passed once, so there's no race" | Sweep delays + barriers over 100–300 iterations with `-race` / low switch interval |
| "The fallback path is obviously right" | Toggle the fallback off and prove a test actually fails |
| "Only valid objects reach this code" | Probe `null`, primitive, array, empty, and post-close inputs anyway |
| "Unit tests pass; integration is skipped on this OS" | Cover the skipped integration's edge shapes in the unit probe |
