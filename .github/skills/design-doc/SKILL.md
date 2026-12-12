---
name: design-doc
description: Write a design as two files - design.md, a normal engineering design doc sized to the work (problem, design, alternatives, risks, testing), and design.json, the verifiable contract with requirements, assumptions and decisions (ids R*/A*/D*) that are later proved in Lean or tested. Use when planning a change, writing or revising design.md/design.json, re-planning after failed validation, or when a design check reports missing assumptions, decisions or rationale.
---
# Design doc + verifiable contract

Two audiences, two files. **design.md** is the design doc engineers review: plain language about the codebase, no
ids, no formal-methods vocabulary. **design.json** is the contract everything later is held to: the Lean spec proves
`assumptions + decisions ⟹ requirements`, the evidence plan tests every assumption/decision, and the PR shows which
ones held.

## Steps

1. Read the task fully, then the relevant code, docs, tests and build files. Before proposing changes, investigate
   existing behavior when warranted by uncertainty and risk. Use judgment, not a mandatory checklist or `kind` gate:
   bugs, ambiguous behavior, integration, concurrency and performance often need runtime evidence beyond reading.
   Reuse existing repros/environments; choose reproduction, focused existing tests, runtime probes, logs, and current
   issue discussions/docs for status and known solutions. Straightforward changes can skip unnecessary setup and
   research; live services/network access are not required. Ground environment assumptions in actual checks.
   Use bounded, non-destructive checks; do not mutate shared/live state or modify implementation during design.
   Record blocked attempts and actual reasons; never claim reproduction succeeded when blocked.
2. Write requirements as **observable behaviour** with an acceptance example. `must` = will get a Lean theorem, so
   phrase it as an invariant over a tiny model (bound, ordering, round-trip, idempotence, uniqueness, no lost update,
   permission rule, state-machine safety). UI/IO behaviour that cannot be modelled → `should`, tested e2e/api/browser.
3. Run the assumption checklist below; write each hit as an assumption with how to check it and what breaks if false.
4. One decision per real choice: choice, alternatives actually considered, rationale, `depends_on` (A ids),
   `satisfies` (R ids). If you could not name an alternative, it is not a decision.
   Where the **task leaves a behaviour open** (which error, which value, whether to warn or raise, what an edge case
   returns), add an `open_choices` entry: resolve it with the task's own words first, then the closest analogous
   case already in the code (how the sibling function handles it), then the smallest change; `confidence: "low"`
   when none of these settles it, or when the choice invents a new error, option or behaviour. Maintainers usually
   pick what the code already does in the analogous place. An existing test that pins "not implemented" (or a
   similar refusal) for a neighbouring case is not evidence: it marks the gap the fix may be expected to fill, so a
   choice that keeps it is at most `"medium"`.
5. Pin `interfaces` (exact module/function signatures, endpoints, CLI flags) so tests can be written before code.
6. Write design.md (below), then validate design.json parses.
7. In the factory the same design is then formalized in Lean (`spec`, `lean_map`, `waivers` in design.json; see the
   lean-design-spec skill) and must kernel-check before it is accepted: phrase `must` requirements so they can be.

## design.md: the engineering doc

Sections and length follow the kind and size of the work; drop a section that would say nothing.

| Work | Sections |
|---|---|
| small fix (≤ 25 lines) | Problem (symptom, root cause, where) · Fix · Alternatives considered · Testing |
| feature / refactor in one function or module (≤ 40) | Context · Design · Alternatives considered · Testing |
| feature / refactor across modules (≤ 80) | Context · Goals / Non-goals · Design (API, behaviour, edge cases, errors) · Alternatives considered · Compatibility and risks · Testing |
| perf | + Measurements (method, baseline, target) |
| large (≤ 150) | + Mermaid diagram of the new flow · Rollout / migration · Open questions |
| docs / chore (≤ 15) | What and why |

### Visual explanations

Choose useful visuals at any work size, not only for large changes:
- Use Mermaid flowcharts for structure or flow, sequence diagrams for interactions, and state diagrams for lifecycles.
- Use Markdown tables for comparisons or edge cases, and short code or before/after examples for concrete behaviour.
- Replace repetitive prose rather than duplicate it. Simple fixes and docs-only changes can remain prose-only.
- Use real component, file or function names; keep each diagram to at most 10 nodes or participants.
- Explain each diagram nearby in plain language so the source remains useful without rendering.
- Visual markup counts toward the existing line budgets; keep the sections and limits above.

Copy this small example and adapt it to the change:
```mermaid
flowchart LR
  Architect --> Design["design.md"] --> Acceptance
```
The architect writes the engineering design in design.md, which the acceptance planner reads before preparing checks.

- Real names (files, functions, flags) and short snippets; each alternative with the reason it lost.
- The edge cases a reviewer would ask about; exhaustive corners (Unicode classes, type quirks) stay in design.json.
- Testing = the strategy in plain words (which behaviours, which level); the acceptance planner turns it into checks.
- Good: "`rle_decode([5])` raises `TypeError` because items are unpacked in the loop header, before validation."
  Bad: "D1 normalizes unpacking (A4); R1 is proved over the item model."

## Optional investigation reporting

When useful, add an optional **Investigation** section to design.md, outside the ordinary short-design line budget.
Separate confirmed facts from hypotheses. Record exact commands with working directories (cwd) and results, or
reference locations and current status; include environment constraints, blockers and remaining uncertainty.
Summarize large logs without sensitive output. Explain how findings inform requirements, assumptions and decisions,
and the acceptance planner's independent checks. Exploration is historical context, not passing frozen verification evidence;
never automatically execute recorded actions or promote exploratory checks to frozen tests.

The optional top-level design.json `investigation` object has five required fields when present:
`status` (`performed | blocked | not_needed`), nonblank string `rationale`, list `observations`, and lists
`constraints` and `uncertainty` of nonblank strings. Each observation is an object with `kind`
(`confirmed | hypothesis | blocked`) and nonblank string `action` and `result`; action describes the exact command
and cwd or source/reference, and result records the actual outcome, including failures.
`performed` needs a confirmed observation; mixed findings may include blocked observations.
Completely `blocked` work needs a blocked observation naming the attempted action and actual reason (such as an
unavailable service), without claiming success. `not_needed` may have empty lists and a skip rationale but is never
required. Omission is valid; explicit null, false, empty containers and malformed nested fields are invalid.
Extra fields are allowed. Shape validation cannot establish factual truth.

## Assumption checklist (find the hidden ones)

| Category | Ask |
|---|---|
| environment | Language/runtime version? OS (Windows paths, cmd.exe quoting, CRLF)? Tools on PATH? Ports free? Network allowed? Disk/temp location? Timezone/locale? |
| domain | Are ids unique? Inputs valid/UTF-8/bounded? Ordering guaranteed? Clock monotonic? Single writer or concurrent? Who is the caller and what are they allowed to do? Limits (size, rate, count)? |
| implementation | Which function will behave exactly like which model (`implX = modelX`)? Which existing behaviour stays unchanged (regression)? Which library behaviour do we rely on? |

Every `must` requirement needs at least one **implementation** (conformance) assumption: it is the bridge from the
proof about the model to the real code, and the differential/property tests check exactly that bridge.

## Example design.json (compact)

```json
{
  "title": "Add per-client rate limit to shorten()",
  "summary": "shorten() accepts at most N requests per client in each fixed 60 s window; excess calls raise RateLimited. Existing behaviour is unchanged otherwise.",
  "requirements": [
    {"id": "R1", "text": "Within one window a client never gets more than N accepted shorten() calls", "priority": "must", "acceptance": "N=2: 3rd call in the same window raises RateLimited"},
    {"id": "R2", "text": "A new window resets the client's count", "priority": "must", "acceptance": "call at t=0,1 then t=60 is accepted"},
    {"id": "R3", "text": "Existing shorten/resolve round-trip keeps working", "priority": "should", "acceptance": "existing tests pass"}
  ],
  "assumptions": [
    {"id": "A1", "statement": "Limiter.allow behaves like the model step(limit, count) on every call", "category": "implementation", "rationale": "single small function", "validation": "differential test vs Lean model", "if_false": "R1/R2 proofs do not transfer to the code"},
    {"id": "A2", "statement": "The injected clock is monotonic and in whole seconds", "category": "domain", "rationale": "time.monotonic is used", "validation": "property test with a fake clock", "if_false": "windows could repeat; R2 breaks"},
    {"id": "A3", "statement": "Single-process, single-threaded use", "category": "domain", "rationale": "library has no shared state today", "validation": "documented; no concurrency test", "if_false": "counts can be lost under threads"},
    {"id": "A4", "statement": "Python >= 3.9 is available as `python`", "category": "environment", "rationale": "repo uses 3.9 syntax", "validation": "python --version at baseline", "if_false": "nothing runs"}
  ],
  "decisions": [
    {"id": "D1", "title": "Fixed window", "choice": "count per (client, floor(t/60))", "alternatives": ["sliding log", "token bucket"], "rationale": "simplest model that meets R1; exact bound is easy to prove", "depends_on": ["A1", "A2"], "satisfies": ["R1", "R2"]},
    {"id": "D2", "title": "Fail with exception", "choice": "raise RateLimited", "alternatives": ["return None", "block"], "rationale": "explicit, testable, no silent failure", "depends_on": ["A3"], "satisfies": ["R1", "R3"]}
  ],
  "interfaces": [{"name": "shortener.Shortener.shorten", "signature": "shorten(url: str, client: str = 'anon') -> str", "notes": "raises shortener.RateLimited"}],
  "open_choices": [{"question": "What does a rate-limited call return or raise?", "choice": "raise RateLimited, a ValueError subclass", "options": ["raise RateLimited", "return None"], "evidence": "shorten() already raises ValueError subclasses for bad input (shortener.py InvalidURL)", "confidence": "high"}],
  "components": [{"name": "limiter", "files": ["shortener.py"], "responsibility": "window counting"}],
  "risks": ["memory grows with distinct clients (out of scope: eviction)"],
  "out_of_scope": ["distributed rate limiting"]
}
```

## Pitfalls

- Requirements that restate the implementation ("use a dict") are decisions, not requirements.
- "Works correctly" is not checkable: give numbers and an acceptance example.
- Environment assumptions are checked **before** coding; if one is false the run re-plans, so only claim what holds.
- On re-plan: keep ids stable for unchanged items, add new ids for new ones, and say in design.md what changed and why.
- Filling a gap in the task with your own preference: list it in `open_choices` with the code evidence, or it will be
  read as what the task asked for.
- Stating how existing code, libraries, locks/leases, timeouts, retries, or backends behave from memory: always read the implementing file first and cite `file:symbol` (or `file:line`) in design.md; mark unverified claims explicitly or omit them.
- Ids, "Lean", "axiom", "theorem" in design.md: they belong in design.json; reviewers read design.md as a normal doc.
