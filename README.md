# Software factory (GitHub Copilot CLI + Lean 4)

A reusable, resumable loop that takes a task, designs a solution with **explicit assumptions and decisions**, writes a
**formal (Lean 4) and executable validation plan before any code exists**, codes until the plan passes, publishes a
PR with the design and the proofs, watches the PR for review comments, and turns everything the agents learned into
an Obsidian vault and graded, self-curating Copilot skills.

```
 task (prompt | .txt/.md | issue | PR comments)
   │
   ▼
 design ─────────► design.md + design.json   R* requirements · A* assumptions · D* decisions
   │                                          (choice, alternatives, rationale, depends_on, satisfies)
   ▼
 verify ─────────► spec/Spec.lean            decisions = defs · code = opaque · assumptions = axioms
   │                                          requirements = theorems  (kernel-checked, no sorry)
   │               verification-plan.json    evidence: unit · property · differential · integration · e2e
   │               + tests (before code)     sandbox · api · browser · usage · performance · static · security
   ▼
 plan-check ─────► Lean compiles, every R/A/D traced (lean_map / evidence), no hidden axioms   (fix loop)
 freeze ─────────► hash lock of design, spec, plan, tests
 baseline ───────► run evidence on the OLD code: new-behaviour checks must fail (non-vacuous),
   │               guards/environment checks must pass (else assumption falsified → re-plan)
   ▼
 code ◄──► validate     ≤ loop.max_code_iterations; tampered locked files are restored
   │   exhausted / assumption falsified ──► re-plan (back to design, ≤ loop.max_replans)
   ▼
 publish ────────► PR: design.md, verification-plan.md, Spec.lean, proof.md (per requirement:
   │               proved / proved-trusting / tested / failed), reproduce_proof.py
   ▼
 watch ──────────► review comments → triage → answer, or a full revision round (design → … → validate)
   ▼
 wrapup ─────────► librarian: Obsidian vault + new skills · skills: scan, evals, grade, curate

 every agent phase ends with a retrospective written in the same Copilot call
   → memory/<run>/<phase>.json (learned, reusable, undocumented, pitfalls, skills used + notes)
```

The stage order is the `pipeline` list in `factory.json`; extra stages can be added (see
[Pipeline](#pipeline-and-custom-stages)).

## What "proved" means

The Lean spec proves **assumptions + decisions ⟹ requirements** about a small model. The model is connected to the
real code by *implementation assumptions* (`axiom A1_conforms : ∀ x, implF x = modelF x`), and every assumption is
backed by executable evidence (differential/property tests against a 1:1 port of the Lean model, integration and
environment checks, e2e/api/browser/usage tests). The proof report shows, per requirement:

| status | meaning |
|---|---|
| `proved` | Lean theorem checked, and every assumption it depends on is validated by passing evidence |
| `proved-trusting` | Lean theorem checked, but it uses an assumption listed as `trusted` (documented, not tested) |
| `tested` | no theorem (e.g. a `should` UI requirement), validated by passing evidence |
| `failed` / `unverified` | a check failed / nothing validates it |

The factory appends a small Lean meta-program to the spec that reports, via the kernel's `collectAxioms`, which
axioms each theorem actually depends on, so the dependency analysis is done by Lean, not by trusting the agent.
`sorry`, `native_decide` and axioms that are not declared assumptions are rejected.

What Lean cannot check is whether a theorem *means* what the requirement says. `proof.md` lists each requirement's
text next to its theorem name and the PR includes `Spec.lean`, so a reviewer can make that judgement.

**Frozen files.** After the plan check, the design, spec, plan and tests are hash-locked and the coder runs with
`--deny-tool write(<file>)` rules. With Copilot CLI 1.0.123 these rules block the file-edit tool but **not** shell
commands (a `Set-Content` from the shell still writes). The real guarantee is therefore the validation step:
any frozen file that differs from the freeze commit is restored before checks run, and the run log names it.

## Install

Requirements: Python ≥ 3.10, git, [GitHub Copilot CLI](https://docs.github.com/copilot/how-tos/copilot-cli)
(logged in), `gh` (logged in; only to read issues/PRs and to publish/watch), Lean 4 via
[elan](https://github.com/leanprover/elan).

```powershell
# Lean (example: install to D:\tools\elan instead of the user profile)
$env:ELAN_HOME = "D:\tools\elan"
Invoke-WebRequest https://raw.githubusercontent.com/leanprover/elan/master/elan-init.ps1 -OutFile D:\tmp\elan-init.ps1
powershell -ExecutionPolicy Bypass -File D:\tmp\elan-init.ps1 -NoPrompt 1 -DefaultToolchain stable
```

`factory.local.json` (git-ignored) holds machine settings, e.g.:

```json
{"env": {"ELAN_HOME": "D:\\tools\\elan", "TEMP": "D:\\tmp", "TMP": "D:\\tmp"}, "home": "D:\\factory-home"}
```

Then: `python sf.py doctor`. Optional: `python sf.py install-skill` installs a personal Copilot skill so interactive
`copilot` sessions know how to drive the factory ("run this with the factory").

Launchers: `sf.cmd` (cmd/PowerShell), `python sf.py`, or `python -m factory` from this folder.

## Use

```powershell
cd D:\src\my-repo
python E:\projects\software-factory\sf.py run "Add a --json flag to the report command"
sf run --task-file D:\specs\rate-limit.md --draft
sf run --issue 42
sf run --pr 17                       # address the PR description and its review comments
sf run "..." --no-publish --no-watch # local only: result stays on the run's branch/worktree
```

| command | what it does |
|---|---|
| `run [TEXT] [--task|--task-file|--pr|--issue] [--repo] [--no-publish] [--no-watch] [--draft] [--base] [--max-iterations N] [--max-replans N] [--model M] [--set key=json]` | start a run |
| `resume [RUN]` | continue after Ctrl+C / crash (state is saved after every step) |
| `watch [RUN]` | (re)start watching the run's PR |
| `status [RUN] [--json]` | list runs / show one |
| `reproduce [--run-id] [--no-evidence]` | re-run the Lean check and evidence of a run |
| `plan-check`, `evidence [--only E1,E2]` | used by agents to self-check; also handy for debugging |
| `librarian [RUN]` | rebuild vault notes and skills from a run's memories |
| `skills list|scan|grade|eval|curate|apply` | skill ledger, evals, curation, seed-skill proposals (see below) |
| `doctor`, `config`, `install-skill`, `clean RUN` | tools check, merged config, integration skill, remove worktree |

`RUN` is a run id, a unique part of it, or `latest`.

Each run works in its own git worktree (`<home>/worktrees/<run>`) on branch `factory/<run>`; your checkout is not
touched. Run records: `<home>/runs/<run>/` (state.json, events.jsonl, history.md, briefs, agent logs, reports).
Failures in the bookkeeping steps (retrospectives, librarian, skills maintenance) do not stop a run, but they are
recorded in `state.json` → `maintenance_errors` and printed by `sf status <run>`.

## Pipeline and custom stages

`pipeline` in the config is the stage order. It must start with `design, verify, code`; `publish`, `watch` and
`wrapup` are optional but keep that order (`watch` needs `publish`). Custom stages go between `code` and the rest:

```json
{"pipeline": ["design", "verify", "code", "changelog", "publish", "watch", "wrapup"],
 "phases": {"changelog": {"brief": "docs/factory-changelog-brief.md", "agent": null, "model": null}}}
```

A custom stage runs one agent call with its brief (absolute, repo-relative, or a file in `factory/templates/`;
`$run_id`, `$worktree`, `$docs_dir`, `$design_md`, `$stage` and the other brief variables are substituted), under
the same frozen-file rules as the coder. If it changed anything, the frozen plan is re-validated: the change is kept
only if validation still passes, otherwise it is reverted with a failure report and the run carries on. Leaving a
stage out skips it (e.g. no `publish` = local only; wrapup still writes `proof.md`).

## Knowledge and skills

- **Memory:** each phase agent's call ends with a retrospective (what it learned, what is reusable, what was
  undocumented, pitfalls, which skills it used and what was wrong with them, skills it wished for) →
  `<home>/memory/<run>/*.json` and `<home>/vault/Memory/`. It costs no extra Copilot call; only if the agent skipped
  it does the factory resume that session once to ask for it.
- **Vault:** `<home>/vault` is an Obsidian vault: `Runs/`, `Memory/`, `Learnings/`, `Patterns/`, `Pitfalls/`, `Gaps/`,
  `Repos/`, `Skills/` and `00 Index.md`, maintained by the librarian agent with wikilinks and front matter.
- **Skills:** seed skills in `.github/skills/` (design-doc, lean-design-spec, verification-evidence-plan,
  pr-feedback-triage, obsidian-knowledge-vault, skill-authoring); generated skills in `<home>/skills/`.
- **Tracking:** `sf skills scan` reads every Copilot session's `events.jsonl` under `COPILOT_HOME/session-state`
  (interactive sessions too) and records which skills were loaded, in which session and with which outcome. This
  format is internal to the Copilot CLI and may change; the factory's own runs are tracked from the CLI's JSON
  output regardless, and `skills.auto_scan: false` turns the scan off.
- **Grading** (`sf skills grade`): score = mean of **phase success** (share of the factory phases that used the
  skill and reached their goal) and the **eval pass rate** (latest eval batch). Agents' self-ratings are shown but
  not scored: they are almost always high. With at least `min_evidence` phases + eval cases: score ≥ 0.7 → `keep`
  (a new candidate skill is `promote`d), ≥ 0.45 → `update`, below → `discard`; otherwise `observe`.
  Report: `vault/Skills/Skills Report.md`.
- **Evals** (`sf skills eval [names] [--ab]`): each skill's `evals.json` cases run in a fresh repo (+ fixture) with
  the skill available; checks: `skill_invoked` (did the description trigger it), `file_exists`, `regex`,
  `not_regex`, `json_valid`, `command`, plus an optional LLM judge rubric. `--ab` (or `skills.eval_ab`) also runs
  each case without the skill and reports when the skill gives no lift.
- **Curation** (`sf skills curate --apply`): the curator agent reads the catalog and proposes merges of overlapping
  skills, then rewrites (`update`) or merges skills from the evidence; discarded and replaced versions are archived
  in `<home>/skills-archive`. **Seed skills** (this repository's `.github/skills`) are never edited in place: an
  update of a seed skill, or a merge into one, is written to `<home>/curation/proposals/<name>/`;
  `sf skills apply` lists them and `sf skills apply <name>` copies one over the seed skill (review with `git diff`)
  and retires the generated skills it absorbed. Version/status bookkeeping lives in `meta.json` (generated skills)
  or `<home>/skills-meta/<name>.json` (seed skills).

## Configuration

`factory.json` (defaults) ← `factory.local.json` ← `<repo>/.factory.json` ← `$FACTORY_CONFIG` ← `--set` / flags.

| key | default | meaning |
|---|---|---|
| `home` | `./home` | runs, worktrees, memory, vault, skills, ledger (`FACTORY_HOME` overrides) |
| `pipeline` | design … wrapup | stage order; custom stages need `phases.<stage>.brief` (see [Pipeline](#pipeline-and-custom-stages)) |
| `env`, `path_prepend` | | environment for agents and evidence (`ELAN_HOME/bin` is added to PATH) |
| `copilot.model`, `phases.<phase>.model` | CLI default | model per run / per phase |
| `copilot.deny_tools` | git push/commit/reset…, gh pr… | agents cannot publish or rewrite history; the factory does |
| `copilot.phase_timeout_min` | 60 | per agent call |
| `loop.max_code_iterations` | 3 | code ↔ validate rounds per plan |
| `loop.max_replans` | 2 | returns to design before giving up |
| `loop.max_plan_fixes` | 2 | verifier retries when plan-check fails |
| `validation.require_non_vacuous` | true | new-behaviour evidence must fail on the old code |
| `validation.allow_trusted_assumptions` | true | allow documented, untested assumptions (shown as proved-trusting) |
| `validation.require_theorem_for` | `["must"]` | priorities that need a Lean theorem |
| `validation.replan_on_falsified_assumption` | true | failing guard at baseline → back to design |
| `lean.lean`, `lean.lake`, `lean.timeout_sec` | PATH, 900 | Lean tools; a `lakefile.toml`/`lakefile.lean` in the spec folder switches to `lake build` |
| `publish.enabled`, `draft`, `base`, `branch_prefix`, `publish_on_failure`, `labels` | | PR creation |
| `watch.interval_sec`, `timeout_hours`, `max_rounds`, `allowed_associations` | 120, 24, 10, owner/member/collab | PR watch |
| `memory.retro_after_each_phase` | true | ask every phase agent for its retrospective |
| `skills.auto_scan`, `auto_grade`, `auto_curate`, `auto_eval` | true, true, true, `generated` | wrapup automation (`auto_eval`: none / generated / all) |
| `skills.keep_threshold`, `update_threshold`, `min_evidence` | 0.7, 0.45, 3 | grading |
| `skills.protect_seed` | true | seed skills change only through proposals (`sf skills apply`) |
| `skills.eval_ab`, `max_evals_per_run` | false, 2 | also run evals without the skill; evals per wrapup |

## Layout

```
sf.py, sf.cmd                  entry points
factory.json                   defaults
factory/                       orchestrator, proofkit (Lean + evidence core, shipped in PRs as reproduce_proof.py),
                               verification, copilot runner, git, github (gh api), intake, watch, memory, skills, cli
factory/templates/             phase briefs (design, verify, code, respond, retro, librarian, judge, curate): the
                               complete instructions for each step
.github/agents/                factory-* custom agents (one-line personas; the brief carries the instructions)
.github/skills/                seed skills (+ evals.json and fixtures)
integration/skills/            personal skill for interactive Copilot (sf install-skill)
tests/                         unittest suite (fake Copilot + fake gh): python -m unittest discover -s tests
```
