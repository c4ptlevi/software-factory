---
name: software-factory
description: Run the software factory (task -> design with explicit assumptions/decisions -> Lean-verified validation plan -> bounded code/validate loop -> PR with proofs -> PR watch -> Obsidian notes and graded skills) on a repository via its `sf` command. Use when the user asks to build, fix or change something "with the factory", to start, resume, inspect or watch a factory run, to grade/evaluate/curate skills, or to see what the factory learned.
---
# Software factory

`sf` = `{{SF}}` (run it from the target repository; long runs take a while, so prefer an async/background shell).

## Start a run

| Task source | Command |
|---|---|
| prompt text | `{{SF}} run "Add a --json flag to the report command"` |
| file (.txt/.md) | `{{SF}} run --task-file D:\specs\task.md` |
| GitHub issue | `{{SF}} run --issue 42` |
| PR comments / description | `{{SF}} run --pr 17` |

Useful flags: `--repo <path>` · `--no-publish` (no push/PR) · `--no-watch` · `--draft` · `--base main` ·
`--max-iterations 3` · `--max-replans 2` · `--model <id>` · `--set loop.max_code_iterations=5` (any config key, JSON value).

## Follow and control a run

- `{{SF}} status` (all runs) · `{{SF}} status latest` · `{{SF}} status <id> --json`
- `{{SF}} resume [<id>]` — continue after Ctrl+C, a crash or a timeout (state is saved after every step).
- `{{SF}} watch [<id>]` — watch the PR for review comments; each actionable comment starts a revision round.
- `{{SF}} reproduce [--run-id <id>]` — re-run the Lean proof + evidence of a run.
- `{{SF}} clean <id>` — remove the run's worktree (records stay).

Run records: `<home>/runs/<id>/` (state.json, events.jsonl, history.md, briefs, logs, validation reports).
In the PR branch: `docs/factory/<id>/` (design.md, design.json, verification-plan.md/json, spec/*.lean, proof.md).

## What the phases guarantee

1. **design** writes design.md + design.json: requirements R*, assumptions A* (environment/domain/implementation),
   decisions D* (choice, alternatives, rationale).
2. **verify** writes a Lean 4 spec (decisions = defs, code = opaque, assumptions = axioms, requirements = theorems)
   and an evidence plan (unit, property, differential, integration, e2e, api, browser, usage, …) with tests written
   *before* the code. The plan is kernel-checked, traced to every id, hash-locked and run once on the old code
   (new-behaviour checks must fail, guards must pass).
3. **code ↔ validate** loops up to `loop.max_code_iterations`; then it re-plans (back to design), up to
   `loop.max_replans`. A falsified environment/domain assumption re-plans immediately.
4. **publish** opens a PR with the design, plan, proof report (per-requirement status: proved / proved-trusting /
   tested / failed) and `reproduce_proof.py`.
5. After every phase the agent writes a retrospective (learned, reusable, undocumented, pitfalls, skills used and
   how helpful they were) → `<home>/memory/<id>/` and the Obsidian vault `<home>/vault/`.
6. **wrapup**: the librarian turns memories into vault notes and new skills; skills are graded and curated.

## Skills

- `{{SF}} skills list` — catalog with origin and status · `{{SF}} skills scan [--full]` — usage from Copilot sessions
- `{{SF}} skills grade` — score (agent ratings, outcomes, evals, trigger rate) + recommendation
  (keep / promote / update / merge / discard / observe)
- `{{SF}} skills eval [names…]` — run each skill's evals.json with and without the skill
- `{{SF}} skills curate [--apply]` — apply update / merge / discard (snapshots go to `<home>/skills-archive`)

## Troubleshooting

- `{{SF}} doctor` checks copilot, git, gh auth, python, lean, agents, skills.
- Lean not found → install elan and set `env.ELAN_HOME` in `factory.local.json`.
- Statuses: `running` · `validated` · `published` · `published-unverified` (PR opened with failing evidence, marked
  in the proof) · `failed` · `done`. Why a round failed: `<home>/runs/<id>/history.md` and `reports/`.
- To retry a failed task with more budget: `{{SF}} run --task-file <home>/runs/<id>/task.md --max-iterations 5 --max-replans 3`.
