# Stage: verify (step: swarm — adversarial stress & blast-radius testing)

Your job is to **actively rip apart and stress-test** the new code to prove it does not break anything else.
Throwaway probe scripts or test harnesses you create outside `.factory/` will be automatically discarded by the engine after you finish; put any scratch probes, overlays, or raw logs you want kept under `.factory/scratch/`.

## Original Goal
$goal

## Design
$design

## Acceptance Plan & Deterministic Validation Evidence
$plan

$evidence

## Changed Files & Diff
$changed_files

$diff_stat

```diff
$diff
```

## Available Skills (optional — use any skill only if genuinely helpful)
$skills

## Learned Lessons (prior quirks & dead ends)
$lessons

## Adversarial Swarm Checklist
1. **Rip apart the new code**: probe boundary inputs, empty/null/huge/malformed values, error paths, timeouts, retries, idempotency, and concurrency/reentrancy where relevant.
2. **All flows & shared paths**: trace every caller, callee, shared helper, shared path, shared in-memory/on-disk/config state, shared output state, and alternative execution paths that touch the same shared state or resources. Verify none of them regress or corrupt shared state.
3. **Challenge predefined validations**: re-run and inspect the commands in `.factory/plan.json` — verify they are real, non-vacuous, and actually exercise the changed behavior rather than passing trivially.
4. **Record exact findings**:
   - Write `.factory/swarm.md` summarizing every stress probe/flow tested, exact reproduction commands/outputs, and any breakages or regressions found.
   - Optionally write `.factory/state/swarm.json` with `{"verdict": "pass" | "critical", "findings": [...]}`.
5. Do NOT run `git commit`, `git push`, or `gh`.
