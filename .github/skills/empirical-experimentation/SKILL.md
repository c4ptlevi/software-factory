---
name: empirical-experimentation
description: Reproduce a bug or resolve uncertain runtime behavior (design, code, verify.review, or respond) by running live experiments—verbose logs, `.factory/scratch/` scenario probes, temporary `[EXP]` instrumentation, threshold/gate bypasses, repro minimization, and ranked hypotheses.
---
# Empirical experimentation (learn by running, not just reading)

Reading code shows intent; running experiments shows what the system actually does (dynamic wiring, defaults, flags, OS quirks, error paths). A 2-minute live probe beats guessing across 15 files.

## Probe patterns by symptom
| Uncertainty | Fastest discriminating probe |
|---|---|
| Which handler/backend/default actually runs? | Run existing test or CLI with verbose/debug logs, or add 2–3 `[EXP]` prints showing entry + effective config. |
| Does a limiter/guard/cache fire before or after parser P? | Lower the threshold temporarily (`1 GiB -> 4 KiB`, `30s -> 50ms`) or log entry timestamps in `.factory/scratch/` probe. |
| Why did a fix or test behave unexpectedly? | Ablate one suspect line/condition at a time (A/B diff) and compare raw stdout/stderr/exit codes. |
| Is a repro minimal enough for an acceptance test? | Strip inputs, flags, and setup steps one by one until every remaining element is load-bearing. |

## Loop: Question → Minimal Experiment → Minimize & Hypothesize → Observe → Clean Up

1. **Ask one concrete question** ("Does path X run for input Y?", "What exact value/error reaches Z?", "Does limiter L fire before parser P?").
2. **Run the cheapest experiment** that answers it directly (verbose logs → `.factory/scratch/` probe → temporary `[EXP]` prints/bypasses → controlled A/B diff).
3. **Minimize the repro & weigh 3–5 hypotheses:** once a failing probe goes red, strip non-essential inputs/steps until minimal. Before locking onto a fix, list **3–5 ranked hypotheses** and test the sharpest discriminator rather than anchoring on the first plausible guess.
4. **Record raw facts (redact secrets):** record exact command + observed output/exit code, separating observed behavior from untested assumptions. Replace any token, credential, or auth header with `<REDACTED>` before quoting logs in `.factory/` notes.
5. **Revert immediately:** delete every `[EXP]` print/dummy edit (`git checkout -- <path>`) and verify `git diff` is clean before finishing `design` or handing off `code`. Keep scratch scripts in `.factory/scratch/` (or `$TEMP`), and never leave persistent host state (caches, loopback/OS config, background processes) that could mask skips or warm later tests.
