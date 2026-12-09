---
name: design-doc
description: Write a canonical design.json contract with requirements, assumptions, decisions, interfaces and optional unique context, later proved in Lean or tested. Use when planning a change, writing or revising design.json, re-planning after failed validation, or when a design check reports missing assumptions, decisions or rationale.
---
# Canonical design contract

## When to use

Design or revise a change before implementation. Author only design.json; human reviews are generated from it.
Do not author a Markdown mirror or put a second engineering document inside a JSON string.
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
5. Pin `interfaces` (exact module/function signatures, endpoints, CLI flags) so tests can be written before code.
6. Write design.md (below), then validate design.json parses.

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
  Architect --> Design["design.md"] --> Verifier
```
The architect writes the engineering design in design.md, which the verifier reads before preparing checks.

- Real names (files, functions, flags) and short snippets; each alternative with the reason it lost.
- The edge cases a reviewer would ask about; exhaustive corners (Unicode classes, type quirks) stay in design.json.
- Testing = the strategy in plain words (which behaviours, which level); the verifier turns it into checks.
- Good: "`rle_decode([5])` raises `TypeError` because items are unpacked in the loop header, before validation."
  Bad: "D1 normalizes unpacking (A4); R1 is proved over the item model."

## Optional investigation reporting

## Steps

1. Read the task fully, then relevant code, docs, tests and build files. Investigate existing behavior when
   uncertainty and risk warrant it: reproduction, focused tests/builds, runtime probes, logs or current references.
   Reuse existing repros/environments. Straightforward work needs no mandatory research or live service.
   Ground environment assumptions in actual checks. Use bounded, non-destructive checks; do not mutate shared/live
   state or implementation during design. Record actual blockers instead of claiming successful reproduction.
2. Write title, kind (`feature | fix | refactor | perf | docs | chore`), summary and concrete examples
   (`case`, `after`, and `before` for fixes/performance). Name the symptom and root cause for a fix.
3. Write requirements as observable behavior with an acceptance example and priority (`must | should | could`).
   `must` gets a Lean theorem: use a tiny invariant (bounds, ordering, round-trip, uniqueness, state-machine safety).
   UI/IO behavior that cannot be modeled can be `should`, tested through e2e/api/browser checks.
4. State assumptions with category, statement, rationale, validation and if_false. Check environment (runtime,
   OS/paths, tools, network, ports, scratch), domain (input validity, ordering, concurrency, permissions, limits),
   and implementation (which real function conforms to which model; which existing behavior stays unchanged).
   Every proved requirement needs an implementation conformance assumption bridging the model to real code,
   validated by differential/property tests.
5. Give each real decision a choice, alternatives actually considered, rationale, depends_on (assumption ids) and
   satisfies (requirement ids). If there is no real alternative, it is not a decision.
6. Pin interfaces (exact names/signatures/endpoints/flags), components in reading order (name/files/responsibility),
   a small model sketch for the verifier, risks and out_of_scope. Keep facts in their structured fields.
7. Keep ids unique across requirements R*, assumptions A* and decisions D*. Give each item a short plain title.
   On replan/revision, keep ids stable for unchanged items; add ids for new items. Record unique explanations of
   what failed or changed and why in optional notes, including intentional changes to prior regression guards.
8. Use optional notes only for otherwise unrepresented context (compatibility, rollout, revision rationale).
   Do not duplicate requirements, decisions, alternatives, risks or investigation there. Optional diagram is
   unfenced Mermaid source (at most 10 nodes). When present, notes and diagram must be nonblank strings;
   omit unused fields, never supply null or empty strings.
9. Record useful investigation once in the optional investigation object described below. Keep confirmed facts
   separate from hypotheses. Summarize large logs without sensitive output. Findings inform the design and later
   independent checks; historical exploration is not passing frozen evidence and is not automatically replayed.
10. Validate JSON syntax: `python -m json.tool design.json` (use the actual artifact path).

## Investigation shape

When present, investigation has five required fields: status (`performed | blocked | not_needed`), nonblank
rationale, observations (list), constraints and uncertainty (lists of nonblank strings, possibly empty).
Each observation has kind (`confirmed | hypothesis | blocked`) and nonblank action and result. Action records
the exact command and cwd or reference/location/current status; result records the actual outcome, even failures.
`performed` requires a confirmed observation; mixed findings may include blocked attempts and hypotheses.
Completely `blocked` work requires a blocked observation naming the attempt and actual reason, never claimed success.
`not_needed` may explain a deliberate skip with empty lists; omission is valid and no status is mandatory.
Explicit null, false, empty containers and malformed nested fields are invalid; extra keys are allowed.
Shape validation does not establish factual truth.

## Pitfalls

- "Use a dict" is a decision, not observable behavior. "Works correctly" needs numbers and an acceptance example.
- Environment assumptions must hold before coding; a false assumption sends the design back for replanning.
- Keep formal vocabulary in model/contract fields, not the plain reviewer summary.
