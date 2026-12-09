# Software factory (GitHub Copilot CLI + Lean 4)

A reusable, resumable loop that takes a task, designs a solution with **explicit assumptions and decisions**, writes a
**formal (Lean 4) and executable validation plan before any code exists**, codes until the plan passes, publishes a
PR with the design and the proofs, watches the PR for review comments, and distills what the agents learned (only
what the code does not show) into a small Obsidian lessons file and graded, self-curating Copilot skills.

```
 task (prompt | .txt/.md | issue | PR comments)
   │
   ▼
 design ─────────► design.json               R* requirements · A* assumptions · D* decisions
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
 code ◄──► validate     ≤ loop.tries.code; tampered locked files are restored
   │   exhausted / assumption falsified ──► re-plan (back to design, ≤ loop.max_replans)
   ▼
 publish ────────► PR = only the change: commit 1 the tests (frozen before the code), commit 2 the code.
   │               Description sized to the work: kind badge + examples, verdict, decisions, what needs judgement;
   │               bigger diffs add guarantees, reading order, diagram. Checks, design, Lean folded.
   ▼
 watch ──────────► review comments → triage → answer, or a full revision round (design → … → validate)
   ▼
 wrapup ─────────► librarian: Lessons.md (few lessons, not visible in the code) + new skills · skills: grade, curate

 every agent phase ends with a retrospective written in the same Copilot call
   → memory/<run>/<phase>.json (≤2 lessons, skills used + notes, skills wished for)
```

The stage order and every retry / re-plan / give-up decision come from one small controller that is proved in Lean
(see [Control loop](#control-loop-proved-in-lean)).

Agents author and consume canonical JSON: verify reads the design; code reads the design and plan plus the separate
specification; feedback triage reads the design, plan and proof JSON. Optional design `notes` hold only unique
context and `diagram` holds Mermaid source. The PR description and local `proof.md` are generated human outputs.
Fresh runs create no intermediate Markdown mirrors; historical mirrors and frozen lock entries remain untouched
but are not authoritative inputs.
Designs can use native Mermaid flowcharts, sequence and state diagrams, Markdown tables, and short code or
before/after examples to replace lengthy prose at any size. Visuals count toward the existing design.md line
budgets; simple fixes and docs-only changes can stay prose-only. No extra artifacts or rendering tools are needed:
the folded Design section retains this Markdown within existing size limits, and only large PR summaries promote
the first Mermaid diagram.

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

The factory asks Lean itself about every name in the plan's `lean_map` (`#print axioms N`, `#check @N`, and whether
`N` is a proof), so the dependency analysis is done by the kernel, not by trusting the agent. `sorry` and axioms that
are not declared assumptions (including the one `native_decide` adds) are rejected.

What Lean cannot check is whether a theorem *means* what the requirement says. The PR description lists each
requirement's text and folds the Lean spec, so a reviewer can make that judgement.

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
sf run --pr 17                       # address PR 17's description + comments in a new PR stacked on its branch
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
| `librarian [RUN]` | redo a run's wrapup: Lessons.md and skills from its retrospectives |
| `skills list|scan|grade|eval|curate` | skill ledger, evals, grading, curation (see below) |
| `doctor`, `config`, `install-skill`, `clean RUN` | tools check, merged config, integration skill, remove worktree |

`RUN` is a run id, a unique part of it, or `latest`.

Each run works in its own detached git worktree (`<home>/worktrees/<run>`); your checkout is not touched. The
factory's artifacts (design, spec, plan, lock, proof) are committed under `.factory/` in the worktree's own history,
which the freeze, tamper-restore and re-plan steps use. At publish the factory writes branch `factory/<run>` with two
clean commits, tests then code, and no `.factory/` files. Review detail, including folded design and proof, is inline
in the PR description, with inaccessible local references omitted; original artifacts remain in local worktree history.
Run records: `<home>/runs/<run>/` (state.json, events.jsonl, history.md, briefs, agent logs, reports).
Compact labels such as `r0p0i0` use zero-based counters: `r` is the revision, `p` is the replan, and `i` is the
stage-local retry. Human logs also show `revision=0 replan=0 attempt=1`, with a one-based attempt for design,
verify, and code only. Retries reset to zero after a successful agent stage, a replan, or a new revision, so
`r0p0i0` can intentionally repeat across successive stages; it is not a global step number. Publish, watch,
wrapup, and done have no agent-attempt counter. Compact identifiers in stored records and artifact paths stay unchanged.

Failures in the bookkeeping steps (retrospectives, librarian, skills maintenance) do not stop a run, but they are
recorded in `state.json` → `maintenance_errors` and printed by `sf status <run>`. A run ends `verified` or `failed`;
a failed run still publishes an honest inline proof report (draft PR), with local references omitted, so the attempt
can be reviewed without local files. Original artifacts remain in local worktree history.

### Console previews and agent logs

Each echo-enabled agent call prints its received-event log path and display roots. `wt:` denotes the worktree
and `run:` the run directory, so `wt:\factory\copilot.py` retains the useful relative filename. These are display
aliases, not executable paths; actual tool arguments and subprocess working directories are unchanged.

On a terminal, previews wrap to the current width. Long previews keep both ends around `...` within four content
lines, followed by `[factory display abbreviated]` and the agent-log location. Below 20 columns, wrapping is
lossless instead. Redirected output has no width-based wrapping or display abbreviation. Patch-file lists are
explicitly labeled as an argument summary with a log reference. Preview control characters such as newlines and
tabs are shown as `\n` and `\t`; strict column bounds assume single-column characters, not every Unicode glyph.

Lifecycle lines carry ASCII severity labels: `[INFO]` (blue), `[STAGE]` (bold cyan), `[OK]` (green),
`[WARN]` (yellow), and `[FAIL]` (bold red). Agent tool previews are magenta, assistant previews cyan,
loaded skills green, and omission notices yellow; references and roots are dim. Human status summaries
and diagnostics use the same semantic palette. Labels and existing preview prefixes remain readable
without color; output is append-only, with no animations or cursor movement.

Color is automatic on supported terminals, including Windows consoles with virtual-terminal processing.
Redirected output, unsupported consoles, and `TERM=dumb` (case-insensitive) stay plain. Set a nonempty
`NO_COLOR` value (including `0`) to disable color; an empty value does not disable it. `FORCE_COLOR` is
ignored. JSON serialization, saved records, reports, and captured child output are not decorated.

Agent logs are `<home>\runs\<run>\logs\<call>-<phase>-<attempt>.jsonl`, distinct from the run-level `events.jsonl`.
They retain complete received non-delta events, including tool arguments, available result fields, and shell
chunks, before console rendering. Existing streaming token-delta events remain excluded. Echo off, display
abbreviation, or a caught renderer error does not shorten those saved events. Ordinary completion bodies and
shell chunks stay off the console.

`[tool output truncated upstream]` means the tool itself reported a limit. The console identifies the call,
preserves its continuation instruction or temporary-file reference, and points to the received-event log.
Only received content was saved: missing upstream output cannot be recovered from that log. The factory does
not copy upstream temporary files or guarantee their durability; absence of a notice does not prove completeness.

## Control loop (proved in Lean)

`verification/spec/Factory.lean` is the controller: a pure `step : limits → state → outcome → state × effect`.
`factory/control.py` is its line-by-line Python port, and `tests/test_control.py` runs both on every small state and
outcome (`lean --run`) and fails on any difference. The orchestrator only executes stages and the effect the
controller returns (`none | replan | abandon_revision | fail_run`); it makes no retry or limit decisions itself.

| theorem | guarantee |
|---|---|
| `run_ends_done`, `step_decreases` | every run reaches `done`, whatever the agents do |
| `fail_retries` | a failed stage is retried (resuming the same agent session) while `loop.tries.<stage>` allows |
| `failure_replans` | after the tries (or a falsified assumption): back to design while `loop.max_replans` allows |
| `give_up` | the factory gives up only when the replan budget is spent: a revision round is abandoned, only the original round fails the run |
| `publish_verified` | a result is published as verified exactly when the code stage just passed validation |
| `unverified_publish_fails_run` | unverified code is published only when the original round fails; a revision never puts unverified code on the PR |
| `revision_from_feedback` | only PR feedback starts a revision round, and it starts from a fresh design |
| `inv_start`, `inv_step` | attempts, replans and revisions stay within their limits; the PR is watched only while another revision is allowed |

A revision that cannot be verified is abandoned: the branch goes back to the last published commit, the PR keeps its
verified state, and the factory says so in a PR comment.

## Knowledge and skills

- **Memory:** each phase agent's call ends with a retrospective: at most 2 proposed lessons (none is the usual
  answer), the skills it used with what was wrong with them, and skills it wished for →
  `<home>/memory/<run>/*.json`, raw input for the librarian. It costs no extra Copilot call; a missing retrospective
  is recorded as a maintenance error.
- **Lessons:** `<home>/vault/Lessons.md` is the factory's memory, bounded like Hermes' agent memory: at most
  2,500 characters, included in every design, verify and code brief. The librarian keeps only lessons that are
  **not visible from a glance at the code** (tool quirks, why an approach failed, a hidden constraint) and would
  change how an agent works on a different task; it merges or drops entries instead of growing the file. The factory
  checks the size and that no other notes were written, and resumes the librarian once to fix either.
  The rest of the vault is factory-written: `Runs/<run>.md` and `Skills/Skills Report.md`. A skill is created
  only when a procedure recurs across runs or an agent asked for it.
- **Skills:** seed skills in `.github/skills/` (design-doc, lean-design-spec, verification-evidence-plan,
  pr-feedback-triage, obsidian-knowledge-vault, skill-authoring); generated skills in `<home>/skills/`.
- **Tracking:** `sf skills scan` reads every Copilot session's `events.jsonl` under `COPILOT_HOME/session-state`
  (interactive sessions too) and records which skills were loaded, in which session and with which outcome. This
  format is internal to the Copilot CLI and may change; the factory's own runs are tracked from the CLI's JSON
  output regardless.
- **Grading** (`sf skills grade`): score = mean of **phase success** (share of the factory phases that used the
  skill and reached their goal) and the **eval pass rate** (latest eval batch). Agents' self-ratings are shown but
  not scored: they are almost always high. With at least `min_evidence` phases + eval cases: score ≥ 0.7 → `keep`
  (a new candidate skill is `promote`d), ≥ 0.45 → `update`, below → `discard`; otherwise `observe`.
  Report: `vault/Skills/Skills Report.md`.
- **Evals** (`sf skills eval [names]`): each skill's `evals.json` cases run in a fresh repo (+ fixture) with the
  skill available; checks: `skill_invoked` (did the description trigger it), `file_exists`, `regex`, `not_regex`,
  `json_valid`, `command`. Wrapup evaluates up to `skills.max_evals_per_run` skills whose current version has no
  result yet (generated skills first).
- **Curation** (wrapup, or `sf skills curate`): generated skills graded `discard` are archived and removed, `promote`d
  ones become active; then one curator agent call rewrites the `update` ones and merges overlapping generated skills
  (deleting the absorbed folders). The call is skipped while nothing needs an update and the generated catalog is
  unchanged. Previous versions go to `<home>/skills-archive`. **Seed skills** (this repository's `.github/skills`)
  are never edited by the factory: their grades in the Skills Report tell a human what to change. Version/status
  bookkeeping lives in `meta.json` (generated skills) or `<home>/skills-meta/<name>.json` (seed skills).

## Configuration

`factory.json` (all defaults, nothing else has any) ← `factory.local.json` ← `<repo>/.factory.json` ← `--set` / flags.

| key | default | meaning |
|---|---|---|
| `home` | `./home` | runs, worktrees, memory, vault, skills, ledger (`FACTORY_HOME` overrides) |
| `env`, `path_prepend` | | environment for agents and evidence (`ELAN_HOME/bin` is added to PATH) |
| `copilot.model`, `phases.<phase>.model`/`agent`/`reasoning_effort` | CLI default | per run / per phase |
| `copilot.deny_tools` | git push/commit/reset…, gh pr… | agents cannot publish or rewrite history; the factory does |
| `copilot.phase_timeout_min` | 60 | per agent call |
| `loop.tries.design`/`verify`/`code` | 3 | attempts per stage before re-planning (`--max-iterations` sets `code`) |
| `loop.max_replans` | 2 | returns to design before the run fails |
| `validation.allow_trusted_assumptions` | true | allow documented, untested assumptions (shown as proved-trusting) |
| `validation.require_theorem_for` | `["must"]` | priorities that need a Lean theorem |
| `lean.lean`, `lean.timeout_sec` | PATH, 900 | Lean binary and kernel-check timeout |
| `publish.remote`, `base`, `branch_prefix`, `draft` | origin, default branch, `factory/`, false | PR creation |
| `watch.interval_sec`, `timeout_hours`, `max_rounds`, `allowed_associations` | 120, 24, 10, owner/member/collab | PR watch |
| `skills.keep_threshold`, `update_threshold`, `min_evidence` | 0.7, 0.45, 3 | grading |
| `skills.max_evals_per_run` | 2 | evals per wrapup |

## Layout

```
sf.py, sf.cmd                  entry points
factory.json                   defaults
factory/                       orchestrator (runs stages + effects), control (Python port of Factory.lean), proofkit
                               (Lean + evidence core), verification (+ the PR review renderer), copilot
                               runner, git, github (gh api), intake, memory, skills, cli
factory/templates/             phase briefs (design, verify, code, respond, librarian, curate): the complete
                               instructions for each step
verification/spec/Factory.lean the proved controller; tests/test_control.py checks control.py against it
.github/agents/                factory-* custom agents (one-line personas; the brief carries the instructions)
.github/skills/                seed skills (+ evals.json and fixtures)
integration/skills/            personal skill for interactive Copilot (sf install-skill)
tests/                         unittest suite (fake Copilot + fake gh): python -m unittest discover -s tests
```
