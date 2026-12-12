---
name: software-factory
description: Run the software factory (task -> design with explicit assumptions/decisions, formalized and kernel-checked in Lean -> acceptance plan of the validations the code must pass -> bounded code/validate loop -> PR with proofs -> PR watch -> Obsidian notes and graded skills) on a repository via its `sf` command. Use when the user asks to build, fix or change something "with the factory", to start, resume, inspect or watch a factory run, to grade/evaluate/curate skills, or to see what the factory learned.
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
`--max-iterations 3` · `--max-replans 2` · `--model <id>` · `--set loop.tries.code=5` (any config key, JSON value).

## Follow and control a run

- `{{SF}} status` (all runs) · `{{SF}} status latest` · `{{SF}} status <id> --json`
- `{{SF}} resume [<id>]` — continue after Ctrl+C, a crash or a timeout (state is saved after every step).
- `{{SF}} watch [<id>]` — watch the PR for review comments; each actionable comment starts a revision round.
- `{{SF}} reproduce [--run-id <id>]` — re-run the Lean proof + evidence of a run.
- `{{SF}} clean <id>` — remove the run's worktree (records stay).

Run records: `<home>/runs/<id>/` (state.json, events.jsonl, history.md, briefs, logs, validation reports).
Design, spec, plan and proof: `<home>/worktrees/<id>/.factory/` (never pushed). The result branch `factory/<id>`
holds only the change: a tests commit, then the code commit.

## What the phases guarantee

1. **design** writes design.md, a plain engineering design doc sized to the work (problem or context, design,
   alternatives, risks, testing; no ids or formal vocabulary), and design.json: requirements R*, assumptions A*
   (environment/domain/implementation), decisions D* (choice, alternatives, rationale), and formalizes it as a Lean 4
   spec (decisions = defs, code = opaque, assumptions = axioms, requirements = theorems). The design is accepted only
   when the Lean kernel checks every must-requirement's theorem (`sf design-check`). With `gates.design` (or
   `--approve-design`) a person approves it (`sf approve <id>` / `--reject "notes"`) before anything else happens.
2. **acceptance** plans the verifications and validations the code must pass, not the solution: an evidence plan
   (unit, property, differential, integration, e2e, api, browser, usage, …) with tests written *before* the code,
   traced to every id, hash-locked and run once on the old code (new-behaviour checks must fail, guards must pass).
3. **code** implements against the frozen design, spec and tests, and commits.
4. **validate** (deterministic, no agent) runs exactly the acceptance plan plus the Lean re-check on that commit. A
   failure resumes the coder with the report, up to `loop.tries.code`; then it re-plans (back to design), up to
   `loop.max_replans`. A falsified environment/domain assumption re-plans immediately.
5. **publish** opens a PR with only code + tests. Its description is sized to the work: a kind badge (feature, fix,
   refactor, …) with examples or before/after cases, the verdict, decisions and what needs judgement; bigger diffs
   add guarantees, a reading order and the design diagram. Checks, design.md and the Lean spec are folded.
6. Each phase agent also writes a retrospective in the same call (≤2 lessons, skills used, skills wished for)
   → `<home>/memory/<id>/`.
7. **wrapup**: the librarian distills `<home>/vault/Lessons.md` (≤2,500 characters, only what the code does not
   show; included in later briefs) and new skills; skills are graded and curated.

## Skills

- `{{SF}} skills list` — catalog with origin and status · `{{SF}} skills scan [--full]` — usage from Copilot sessions
- `{{SF}} skills grade` — score = mean(phase success of the sessions that used it, eval pass rate); agents'
  self-ratings are shown but not scored; recommendation keep / promote / update / discard / observe
- `{{SF}} skills eval [names…]` — run each skill's evals.json
- `{{SF}} skills curate` — archive discarded generated skills, rewrite `update` ones, merge overlapping ones
  (snapshots go to `<home>/skills-archive`); seed skills are never edited, their grades are in the Skills Report

## Troubleshooting

- `{{SF}} doctor` checks copilot, git, gh auth, python, lean, agents, skills.
- Lean not found → install elan and set `env.ELAN_HOME` in `factory.local.json`.
- Statuses: `running` · `verified` · `failed` (a failed run still publishes an honest draft PR). Why a round failed:
  `<home>/runs/<id>/history.md` and `reports/`.
- `! error` lines in `{{SF}} status <id>` are bookkeeping failures (retrospective, librarian, skills); the run's
  code result is unaffected.
- To retry a failed task with more budget: `{{SF}} run --task-file <home>/runs/<id>/task.md --max-iterations 5 --max-replans 3`.
