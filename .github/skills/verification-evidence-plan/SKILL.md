---
name: verification-evidence-plan
description: Design an executable evidence plan (unit, property, differential, integration, e2e, api, browser, usage, performance, static, security, regression checks) that validates a design's assumptions, decisions and requirements, with tests written before the implementation. Use when writing verification-plan.json, choosing test kinds, writing differential/property tests against a Lean model, or when a baseline/evidence check is vacuous, flaky or failing.
---
# Verification evidence plan

Evidence connects the Lean proof to the real code: theorems are about the model, evidence shows the code matches the
model and the world matches the assumptions.

## When to use

- Writing `verification-plan.json` + its tests before implementation.
- A plan-check says an assumption/decision/requirement has no evidence, or a baseline check is "vacuous" (passes
  before the change) or "broken" (a guard fails before the change).

## Goal checks first

The design is one reading of the task; a plan that only checks the design inherits its misreadings. Before reading
the design, turn each behaviour the task itself states (its example and expected output, the error that must go away,
the values it names) into a check with a `goal` field quoting the task, e.g.
`{"id": "E0", "kind": "usage", "goal": "\"decode([5]) should raise ValueError\"", "expect_baseline": "fail", ...}`.
For a feature/fix/perf at least one goal check must fail at baseline. Assert only what the task fixes; behaviour the
task leaves open is the design's choice (`open_choices`) and gets ordinary checks. A design that contradicts the task
is a design defect, not something to test around.

## Pick the kind per claim

| Claim in design.json | Strongest practical evidence |
|---|---|
| implementation assumption "code conforms to model `f`" | **differential**: port the Lean `def` 1:1, compare on thousands of seeded random + edge inputs |
| requirement as invariant / property | **property** test over generated inputs (stdlib `random` with a fixed seed is enough) + **unit** cases from the acceptance criteria |
| environment assumption (versions, tools, ports, OS) | **static** check with `expect_baseline: "pass"` (falsifies a wrong assumption before coding) |
| domain assumption (data shape, uniqueness, encoding) | **integration** check on real/fixture data, usually `expect_baseline: "pass"` |
| user-visible flow | **e2e** / **usage** in `sandbox: true` (clean export of the commit), driving the CLI/app like a user |
| HTTP/gRPC contract | **api** check against a `service` with a readiness probe |
| UI behaviour | **browser** (Playwright) against a `service`; install browsers in `setup` (`sandbox_only`) |
| "nothing else broke" | **regression**: the existing suite, `expect_baseline: "pass"` |
| "meets the repo's standards" | **static**: the repo's own CI lint/format/type checks on the changed files, `expect_baseline: "pass"` |
| limits/latency | **performance** with explicit thresholds and generous timeouts |
| abuse cases | **security**: negative tests (path traversal, injection, authz) |

## Baseline semantics (checked automatically before any code exists)

- `expect_baseline: "fail"` — new behaviour; MUST fail on today's code (else it proves nothing).
- `expect_baseline: "pass"` — guard / environment fact; MUST already pass (else the assumption is false → re-plan).
- `expect_baseline: "any"` — informational only.

## Differential test template (Python; prints a summary the regex can match)

```python
import random, sys
sys.path.insert(0, ".")
from boundedq import BoundedQueue          # real code under test

def model_step(cap, q, op):                 # 1:1 port of Spec.step
    kind, x = op
    if kind == "push":
        return q + [x] if len(q) < cap else q
    return q[1:]

def model_exec(cap, q, ops):                # 1:1 port of Spec.exec
    for op in ops:
        q = model_step(cap, q, op)
    return q

def impl_exec(cap, ops):
    bq = BoundedQueue(cap)
    for kind, x in ops:
        bq.push(x) if kind == "push" else bq.pop()
    return bq.items()

def main():
    rng = random.Random(20240601)           # fixed seed
    cases = [(0, []), (1, [("push", 1), ("push", 2)]), (2, [("pop", None)])]   # edges first
    cases += [(rng.randrange(6), [("push", rng.randrange(100)) if rng.random() < 0.6 else ("pop", None)
                                  for _ in range(rng.randrange(30))]) for _ in range(2000)]
    for cap, ops in cases:
        want, got = model_exec(cap, [], ops), impl_exec(cap, ops)
        if want != got:
            print(f"MISMATCH cap={cap} ops={ops}\n  model={want}\n  impl ={got}")
            return 1
    print(f"impl and model agree on {len(cases)} cases")
    return 0

sys.exit(main())
```

Plan entry: `{"id": "E2", "kind": "differential", "validates": ["A1", "D1"], "command": ["python",
"tests/diff_boundedq.py"], "expect_output_regex": "agree on [0-9]+ cases", "expect_baseline": "fail",
"files": ["tests/diff_boundedq.py"]}`. (Verified: it passes a correct queue and catches an off-by-one mutant.)

## Output regexes that prove tests actually ran

- unittest: `Ran [1-9][0-9]* tests?` (and exit 0) · pytest: `[1-9][0-9]* passed` · node --test: `# pass [1-9]`
- go test: `^ok\s` · cargo test: `test result: ok\. [1-9]` · custom scripts: print `... agree on N cases`.

## Rules for robust checks

- argv lists (`["python", "-m", "unittest", "-v", "tests.test_x"]`) avoid shell quoting; on Windows string commands
  run in cmd.exe. Use `python`, not an absolute interpreter path, so reviewers can re-run the plan.
- Deterministic: fixed seeds, no wall-clock assertions, no external network unless the design requires it.
- Bounded: `timeout_sec` on every slow check; services need `ready_url`/`ready_port`/`ready_regex`.
- Fixed ports in the 8700–8799 range are fine for services; say so as an environment assumption if it matters.
- List every test/fixture file in `files` (they are hash-locked) and shared fixtures in `support_files`.
- Tests target the interfaces pinned in design.json; a test that cannot even import the module still counts as
  "fails at baseline", but prefer behavioural failures (stubs raising NotImplementedError are acceptable).
- Never test the model against itself: the differential test must call the real code.
