# Software factory (GitHub Copilot CLI + Lean 4)

A reusable, resumable loop in four verified stages, after a best-effort preparation: it **prepares** the repository
(builds its development environment and reproduces the bug, replayed by the factory), **designs** a solution with
explicit assumptions and decisions and **proves the design in Lean 4** (assumptions + decisions ⟹ requirements,
kernel-checked), plans the
**acceptance** criteria (the verifications and validations the code must pass, frozen before any code exists),
**codes**, and **validates** the code against exactly that plan. Then it publishes a PR with the design and the
proofs, watches the PR for review comments, and distills what the agents learned (only what the code does not
show) into a small Obsidian lessons file and graded, self-curating Copilot skills.

```
 task (prompt | .txt/.md | issue | PR comments; fenced as untrusted data)
   │  an issue/PR URL of another repository: the factory clones it (forks it when you cannot push there)
   ▼
 0 prepare ──────► prepare.json              setup recipe (environment in scratch), smoke test, repro of the bug
   │  preparer      replay ─► the factory re-runs the recipe on the base commit: setup must pass, the repro must
   │                          show the symptom, the worktree must stay clean (else one retry, ≤ loop.tries.prepare)
   │                prepare.md               the factory's report, quoted into the design, acceptance and code briefs
   │                best effort: a failed preparation goes on to design with its report (no replan spent)
   ▼
 1 design ───────► design.md                 engineering design doc, sections sized to the work
   │  architect     design.json               R* requirements · A* assumptions · D* decisions + lean_map
   │                spec/Spec.lean            decisions = defs · code = opaque · assumptions = axioms
   │                                          requirements = theorems
   │  design-check ► design rules + Lean kernel: every must-requirement proved, no sorry,
   │                 no hidden axioms (fix loop, same session)
   │  [gate] ──────► optional human approval of the verified design (gates.design: true, or "auto" = only when
   │                 the design resolved an open choice in the task with low confidence)
   ▼
 2 acceptance ───► verification-plan.json    what the code must pass, not how to build it:
   │  planner       + tests (before code)     goal checks written from the task first, then
   │                                          unit · property · differential · integration · e2e · sandbox
   │                                          api · browser · usage · performance · static · security
   │  plan-check ──► every A/D/R covered by evidence, and the task's goal by a goal check (fix loop)
   │  freeze ──────► hash lock of design, spec, plan, tests
   │  baseline ────► run on the OLD code: new-behaviour checks must fail (non-vacuous), guards must pass
   │                 (else an assumption is falsified → back to design)
   ▼
 3 code ─────────► implementation commit against the frozen design, spec and tests
   │  coder        diff review: existing tests not rewritten, diff within code.diff_budget_lines,
   │               no touched Python function newly over code.max_complexity (asked once to simplify)
   ▼
 4 validate ─────► deterministic, no agent: restore tampered frozen files, Lean re-check, run exactly the
   │                acceptance plan, derive each requirement's status
   │  fail ───────► back to 3 with the report (same coder session), ≤ loop.tries.code
   │  exhausted / assumption falsified ──► re-plan (back to 1, ≤ loop.max_replans)
   ▼
 audit ──────────► advisory, on a verified commit (never blocks the PR): mutation check (flip an operator in a
   │  reviewer      few of the coder's new lines, re-run the passing checks; a surviving mutant marks an untested
   │                line) + an independent reviewer (no repo writes) that audits each test against the task, reviews
   │                the diff and runs the code on what the tests skipped; findings say whether they were reproduced
   ▼
 publish ────────► PR = only the change: commit 1 the tests (frozen before the code), commit 2 the code.
   │               Description sized to the work: kind badge + examples, verdict, decisions, what needs judgement;
   │               bigger diffs add guarantees, reading order, diagram. Checks, design, Lean folded.
   ▼
 watch ──────────► review comments → triage → answer, or a full revision round (design → … → validate)
   ▼
 wrapup ─────────► librarian: Lessons.md (few lessons, not visible in the code) + new skills · skills: grade, curate

 every agent stage ends with a retrospective written in the same Copilot call
   → memory/<run>/<phase>.json (≤2 lessons, skills used + notes, skills wished for)
```

The stage order and every retry / re-plan / give-up decision come from one small controller that is proved in Lean
(see [Control loop](#control-loop-proved-in-lean)).

**The goal stays in view.** Proving the design says nothing about whether the design is what the task asked for. So
every brief (design, acceptance, code, respond) carries the original task as the goal, and:
- the design lists `open_choices`: each place where the task leaves behaviour open, the choice made, the evidence for
  it (the issue, the docs, the code's existing conventions), and a confidence. The PR review flags low-confidence ones.
- the acceptance planner writes **goal checks** from the task before it reads the design: at least one evidence
  entry has a `goal` field quoting the task, and for features, fixes and perf work one goal check must fail on the old
  code. A design that contradicts the goal goes back to design feedback instead of being tested as is.
- the coder re-reads the goal before finishing, keeps the diff minimal and leaves existing tests alone.

**Repository checks are discovered, not configured.** Agents find the repo's own CI, lint and test commands (CI
workflows, `tox.ini`, `pyproject.toml`, `package.json`, contributor docs) and run them as `static` checks. They report
what they found in the retrospective's `repo_checks`; the librarian keeps it as a per-repository skill
`repo-<owner>-<name>`, which later runs on that repo load first.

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

The design stage cannot finish until this holds (`sf design-check`), and validation re-checks it against the
frozen spec. The factory asks Lean itself about every name in design.json's `lean_map` (`#print axioms N`, `#check @N`, and whether
`N` is a proof), so the dependency analysis is done by the kernel, not by trusting the agent. `sorry` and axioms that
are not declared assumptions (including the one `native_decide` adds) are rejected.

What Lean cannot check is whether a theorem *means* what the requirement says. The PR description lists each
requirement's text and folds the Lean spec, so a reviewer can make that judgement.

**Frozen files.** The acceptance planner cannot edit the verified design or spec. After the plan check, the
design, spec, plan and tests are hash-locked and the coder runs with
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
# any GitHub issue, from any directory: the factory clones the repository into <home>/repos (workspace.dir), forks
# it when you cannot push there, prepares the environment and the repro itself, and opens the PR upstream
sf run --issue https://github.com/owner/project/issues/123 --draft
# or use your own fork checkout: push to the fork (origin), open the PR in the upstream repository
sf run --issue https://github.com/owner/project/issues/123 --repo D:\src\project-fork --pr-repo owner/project
```

| command | what it does |
|---|---|
| `run [TEXT] [--task|--task-file|--pr|--issue] [--repo] [--no-publish] [--no-watch] [--draft] [--base] [--pr-repo OWNER/NAME] [--max-iterations N] [--max-replans N] [--model M] [--approve-design] [--set key=json]` | start a run |
| `resume [RUN]` | continue after Ctrl+C / crash (state is saved after every step) |
| `approve [RUN] [--reject NOTES]` | decide the design gate: continue to acceptance, or redesign with the notes |
| `watch [RUN]` | (re)start watching the run's PR |
| `status [RUN] [--json]` | list runs / show one (stage, verdict, PR, credits, premium requests, adoption) |
| `stats [--json]` | across all runs: verified / merged / zero-touch counts, credits per verified run and per merged PR, prompt-cache share, per-phase medians and cost outliers |
| `reproduce [--run-id] [--no-evidence]` | re-run the Lean check and evidence of a run |
| `design-check`, `plan-check [--baseline]`, `evidence [--only E1,E2]` | used by agents to self-check (architect, acceptance planner, coder); also handy for debugging |
| `librarian [RUN]` | redo a run's wrapup: Lessons.md and skills from its retrospectives |
| `skills list|scan|grade|eval|validate|curate` | skill ledger, evals, grading, Agent Skills spec check, curation (see below) |
| `export-ofs [--out DIR]` | export the factory as an Open Software Factory v0.1 package (see [Standards](#standards)) |
| `doctor`, `config`, `install-skill`, `clean RUN` | tools check, merged config, integration skill, remove worktree |

`RUN` is a run id, a unique part of it, or `latest`.

Each run works in its own detached git worktree (`<home>/worktrees/<run>`); your checkout is not touched. The
factory's artifacts (design, spec, plan, lock, proof) are committed under `.factory/` in the worktree's own history,
which the freeze, tamper-restore and re-plan steps use. At publish the factory writes branch `factory/<run>` with two
clean commits, tests then code, and no `.factory/` files. Review detail, including folded design and proof, is inline
in the PR description, with inaccessible local references omitted; original artifacts remain in local worktree history.
Run records: `<home>/runs/<run>/` (state.json, events.jsonl, history.md, briefs, agent logs, reports).
Compact labels such as `r0p0i0` use zero-based counters: `r` is the revision, `p` is the replan, and `i` is the
stage-local retry. Human logs also show `revision=0 replan=0 attempt=1`, with a one-based attempt for prepare, design,
acceptance, code and validate only (validate shows the code attempt it judges). Retries reset to zero after a successful agent stage, a replan, or a new revision, so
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
`[WARN]` (yellow), and `[FAIL]` (bold red). Agent tool previews are white, assistant previews cyan,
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

Credentials are masked as `[REDACTED]` before a line reaches the agent log or the console: private keys, GitHub /
OpenAI / AWS / Slack / Google key shapes, `Authorization:` headers, `*_TOKEN|SECRET|PASSWORD|API_KEY=` assignments
whose value is quoted or contains a digit, and `user:password@` in URLs. Stored traces are where leaked keys get
harvested.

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
| `prepare_best_effort`, `prepare_once` | preparation is retried while `loop.tries.prepare` allows, then goes on to design either way (no replan, no failure); nothing returns to it, so replans and revisions reuse its report |
| `fail_retries` | a failed stage is retried (resuming the same agent session) while `loop.tries.<stage>` allows; a failed validation goes back to code |
| `code_is_validated` | committed code always goes to the validate stage: nothing skips validation |
| `failure_replans` | after the tries (or a falsified assumption): back to design while `loop.max_replans` allows |
| `give_up` | the factory gives up only when the replan budget is spent: a revision round is abandoned, only the original round fails the run |
| `publish_verified` | a result is published as verified exactly when the validate stage just passed |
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
  2,500 characters, included in every design, acceptance and code brief. The librarian keeps only lessons that are
  **not visible from a glance at the code** (tool quirks, why an approach failed, a hidden constraint) and would
  change how an agent works on a different task; it merges or drops entries instead of growing the file. The factory
  checks the size and that no other notes were written, and resumes the librarian once to fix either.
  The rest of the vault is factory-written: `Runs/<run>.md` and `Skills/Skills Report.md`. A skill is created
  only when a procedure recurs across runs or an agent asked for it.
- **Skills:** seed skills in `.github/skills/` (design-doc, lean-design-spec, verification-evidence-plan,
  pr-feedback-triage, obsidian-knowledge-vault, skill-authoring); generated skills in `<home>/skills/`, including one
  `repo-<owner>-<name>` skill per repository with its check commands (never merged with other skills).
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
| `copilot.deny_tools` | git push/commit/reset…, `shell(gh)` | agents cannot publish, call GitHub or rewrite history; the factory does (safe outputs) |
| `copilot.phase_timeout_min` | 60 | per agent call |
| `loop.tries.design`/`acceptance`/`code` | 3 | attempts per agent stage before re-planning; validate spends code's (`--max-iterations` sets `code`) |
| `loop.tries.prepare` | 2 | preparation attempts (the factory replays each recipe) before design starts with the last report |
| `workspace.dir` | `<home>/repos` | where `sf run --issue/--pr <url of another repository>` clones it (`<dir>/<owner>/<name>`, reused by later runs) |
| `gates.design` | false | pause for a human approval of the verified design (`sf approve`); `"auto"` pauses only on low-confidence open choices |
| `loop.max_replans` | 2 | returns to design before the run fails |
| `validation.allow_trusted_assumptions` | true | allow documented, untested assumptions (shown as proved-trusting) |
| `validation.require_theorem_for` | `["must"]` | priorities that need a Lean theorem |
| `validation.require_goal_evidence` | true | the plan needs goal checks written from the task (not for docs/chore) |
| `code.diff_budget_lines` | 300 | changed library lines before the coder is asked once to shrink the diff |
| `code.max_complexity` | 10 | branch complexity of a touched Python function before the coder is asked once to simplify (only functions it made more complex) |
| `code.protect_existing_tests` | true | fail the code stage if it rewrites tests that existed before the run |
| `validation.mutants` | 4 | mutants of the coder's new lines run against the passing checks before publish (0 = off; advisory) |
| `review.enabled`, `review.max_findings` | true, 8 | independent read-only reviewer before publish (advisory); set `phases.review.model` to a model other than the coder's |
| `stats.outlier_min_calls`, `outlier_z` | 8, 3.5 | `sf stats`: calls a phase needs before outliers are judged, and the modified z-score of log credits that flags one |
| `wrapup.librarian`, `wrapup.skills` | true, true | run the librarian / skills maintenance at wrapup |
| `lean.lean`, `lean.timeout_sec` | PATH, 900 | Lean binary and kernel-check timeout |
| `publish.remote`, `repo`, `base`, `branch_prefix`, `draft` | origin, the remote's repository, default branch, `factory/`, false | PR creation (`repo`: open the PR in another repository, e.g. upstream of a fork; set automatically when the factory forked an acquired repository) |
| `watch.interval_sec`, `timeout_hours`, `max_rounds`, `allowed_associations` | 120, 24, 10, owner/member/collab | PR watch |
| `skills.keep_threshold`, `update_threshold`, `min_evidence` | 0.7, 0.45, 3 | grading |
| `skills.max_evals_per_run` | 2 | evals per wrapup |

## Layout

```
sf.py, sf.cmd                  entry points
factory.json                   defaults
factory/                       orchestrator (runs stages + effects), control (Python port of Factory.lean), proofkit
                               (Lean + evidence core), verification (+ the PR review renderer), copilot
                               runner, git, github (gh api), intake, workspace (clone/fork an issue's repository),
                               prepare (replay of the preparer's recipe), memory, skills, quality (complexity + mutants),
                               metrics (cost, adoption, stats), cli
factory/templates/             phase briefs (prepare, design, acceptance, code, review, respond, librarian, curate): the
                               complete instructions for each step
verification/spec/Factory.lean the proved controller; tests/test_control.py checks control.py against it
.github/agents/                factory-* custom agents (one-line personas; the brief carries the instructions)
.github/skills/                seed skills (+ evals.json and fixtures)
integration/skills/            personal skill for interactive Copilot (sf install-skill)
tests/                         unittest suite (fake Copilot + fake gh): python -m unittest discover -s tests
AGENTS.md                      instructions for coding agents working on this repository
```

## Standards

The factory follows the current agent-factory conventions from Warp, GitHub, Anthropic and OpenAI:

| standard | how the factory uses it |
|---|---|
| [Open Software Factory](https://github.com/warpdotdev/open-factory-spec) v0.1 (Warp) | `sf export-ofs` writes `factory.yaml` (blueprint stages, edges, gate, `x-tries`, `scorerDefaults` = the reviewer's model), `workers/*/worker.md`, `stages/*.md` and `scorers/code-review/scorer.md` (the reviewer's rubric as an LLM-as-a-judge scorer); the stage graph mirrors the Lean controller and the export validates against the OFS schemas |
| [Agent Skills](https://agentskills.io) (Anthropic, adopted by GitHub Copilot and OpenAI Codex) | skills are `SKILL.md` folders with spec front matter; `sf skills validate` checks them and generated skills that do not conform are quarantined |
| [AGENTS.md](https://agents.md) (OpenAI and others) | `AGENTS.md` tells coding agents how to build, test and change this repository |
| GitHub Agentic Workflows / Copilot cloud agent | safe outputs (agents cannot push, merge or call `gh`; the factory publishes), untrusted issue/PR text fenced as data, a human design gate, cost (credits, premium requests) and adoption (merged, zero-touch) metrics per run |
| [Model Context Protocol](https://modelcontextprotocol.io) | agents use the Copilot CLI's MCP servers; the factory adds none of its own |
