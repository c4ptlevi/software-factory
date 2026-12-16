# Software Factory

A declarative, resumable autonomous engineering loop powered by **GitHub Copilot CLI** with a **Lean 4-proved controller** and zero third-party Python dependencies.

Given a GitHub issue, task file, or inline prompt, the factory designs a surgical solution, writes and baseline-checks an acceptance plan before implementation, codes, verifies deterministically and adversarially, compacts oversized diffs safely, publishes a clean PR, watches for follow-up review comments, and distills non-obvious lessons into bounded memory.

```mermaid
flowchart LR
  D[design] --> A[acceptance] --> C[code] --> V[verify: validate + review]
  V -->|ok| M[compact-pr] --> P[publish] --> W[watch] --> Done((done))
  V -->|fail / critical| C
  V -.->|redesign / budget spent| D
  M -.->|fail / timeout: rollback verified snapshot| P
  W -->|PR feedback| D
```

## Pipeline stages

| Stage | Agent / Runner | What it does |
|---|---|---|
| **design** | `factory-architect` | Produces diagram-first `.factory/design.md` (Mermaid flowcharts/sequence/state diagrams, Decisions & Choices table, edge cases, verification map). Rendered visually in the terminal. |
| **acceptance** | `factory-acceptance` | Writes `.factory/plan.json` (goal + guard checks discovered from the repo) and focused tests before code exists; runs `plan_valid`, `baseline` (goal checks must fail on base, guards must pass), and `freeze` (SHA-256 hash lock). |
| **code** | `factory-coder` | Implements the minimal change against the goal, design, and frozen acceptance plan. Replans and review loops keep existing worktree edits so the model decides what to revise. |
| **verify** | `validate` → `factory-reviewer` | Converged verification stage: **(1) `validate`** runs deterministic guardrails (`freeze`, `protect_existing_tests`, `diff_budget`, tiered `commands` with tree-hash caching, fail-fast fast→full tiers, lossless logs, and flaky-guard retry), and on pass (`commit_on_pass`) checkpoint-commits the validated changes (excluding `.factory/`) as `state.validated_sha`; **(2) `review`** runs adversarial stress-testing and multi-aspect code review of that latest commit's diff (`.factory/review.json`, optional Mermaid diagrams) and restores any throwaway probe edits back to the committed `HEAD` (`git.restore_worktree`). |
| **compact-pr** | `factory-compactor` | Rollback-safe pass after `verify` passes (`verified = true`). Skipped when production diff is `<= min_prod_lines` (default 40) **and** total diff is `<= min_total_lines` (default 100). Shrinks bloated code and newly added tests (`freeze` is lifted here) while `compact_pr_plan` keeps goal/guard checks intact and verifies any edited goal tests still fail on unpatched base production code. Any failure or timeout rolls back to the verified snapshot and still publishes `verified = true`. |
| **publish** | Factory engine (no agent) | Commits any remaining non-excluded changes (never `.factory/`) as `factory: <title>` on top of the `factory(validate): …` checkpoint commits (so the PR history shows those too), pushes to `factory/<run_id>`, and opens/updates the PR (draft if unverified or `publish.draft`). |
| **watch** | `factory-responder` | Checks existing, new and edited comments, submitted reviews, and unresolved current threads (including replies and reopened threads). Triages failed checks even while other jobs run. A confirmed change starts another Design round; replies and reruns stay in Watch. |
| **learn** | `factory-librarian` | Best-effort post-run hook that distills non-obvious quirks/dead ends into class-separated bounded files (`<memory.dir>/global/<class>.md` and `repos/<repo>/<class>.md` for `setup`, `domain`, `code`, `workflow`), stage-filtered and injected into future briefs as `$lessons`. |

> **Lean 4 is available without a flag.** Design, Acceptance, Code, Review and Compact PR receive the proving workflow directly. They can use scratch models for counterexamples, equivalence and native replay without requiring a completed proof or attaching it to the PR. `--enable-lean` controls a separate `lean_check` guardrail.

## Install

Requirements:
- Python ≥ 3.10 (stdlib only — no `pip install` needed)
- `git`
- [GitHub Copilot CLI](https://docs.github.com/copilot/how-tos/copilot-cli) (authenticated)
- `gh` CLI (authenticated; required for GitHub issues, workspace cloning/forking, publishing, and watching PRs)
- Lean 4 via [elan](https://github.com/leanprover/elan) *(optional — only required for controller proof tests in `tests/test_control.py` or the opt-in `lean_check` guardrail)*

Optional machine-local overrides go in `factory.local.json` (git-ignored):

```json
{
  "home": "D:\\factory-home",
  "env": {"ELAN_HOME": "D:\\tools\\elan", "TEMP": "D:\\tmp", "TMP": "D:\\tmp"}
}
```

Verify your environment:

```powershell
python sf.py doctor
```

## Usage

Run via `python sf.py`, `python -m factory`, or `sf.cmd`:

```powershell
# Inline task on a local repository
python sf.py run "Fix add(a, b) to return sum" --repo D:\src\my-repo

# Task from a markdown/text file, local-only (no push/PR)
python sf.py run D:\specs\task.md --repo D:\src\my-repo --no-push

# GitHub issue URL or owner/repo#num (clones/forks automatically into <home>/repos)
python sf.py run https://github.com/owner/project/issues/123 --no-watch
python sf.py run owner/project#123 --model claude-opus-5.5 --stage-model review=gpt-6.2-sol --session-timeout 60

# Resume after Ctrl+C, crash, or timeout (or rewind to a specific stage with --from)
python sf.py resume <run_id> [--from verify]

# Watch or revise an existing GitHub PR
python sf.py watch https://github.com/owner/project/pull/123 [-m "Review and fix ..."] [--no-watch]

# Review & locally validate an existing GitHub PR (no code changes pushed; posts bugs & comments)
python sf.py review https://github.com/owner/project/pull/123 [-m "Focus on ..."] [--no-post]

# Inspect runs, aggregate SQLite metrics, guardrails, skills, and resolved config
python sf.py status [run_id]
python sf.py stats [--limit 10] [--json] [--backfill]
python sf.py check --repo D:\src\my-repo [guardrails...]
python sf.py skills list|validate
python sf.py config [--repo D:\src\my-repo]
```

### CLI commands & flags

| Command | Description |
|---|---|
| `run <target> [--repo DIR] [--model M] [--stage-model STAGE=M] [--session-timeout MIN] [--max-review-loops N] [--skip STAGE] [--enable-lean] [--playwright] [--no-push] [--no-watch]` | Start a run from a GitHub issue URL/`owner/repo#N`, task file, or inline prompt (`--stage-model` overrides one or more phases while keeping `--model` / `copilot.model` as fallback; `--playwright` attaches headless Playwright MCP). |
| `resume <run_id> [--from STAGE] [run flags...]` | Resume a saved or interrupted (`Ctrl+C`) run from `<home>/runs/<run_id>/state.json`, or rewind to `design\|acceptance\|code\|verify\|compact-pr\|publish\|watch`. |
| `watch <pr_target> [-m PROMPT] [--repo DIR] [run flags...]` | Watch or revise an existing GitHub PR (`https://github.com/owner/repo/pull/N` or `owner/repo#N`). |
| `review <pr_target> [-m PROMPT] [--repo DIR] [--model M] [--playwright] [--no-post] [--json]` | Review and locally validate an existing PR (posts bugs & inline comments, leaves/pushes no code changes). |
| `status [run_id]` | List recent runs or print full JSON state for one run. |
| `stats [--run RUN_ID] [--limit N] [--json] [--backfill]` | Aggregate metrics or one ordered attempt trace. `--limit` only limits recent runs. `--backfill` imports available run history and eligible session logs. |
| `check [--repo DIR] [--base REF] [--stage S] [guardrails...]` | Run guardrails directly against a repo (defaults to `verify.validate` guardrails). |
| `skills list\|validate` | List seed skills or validate `.github/skills/*` against the Agent Skills contract. |
| `doctor` | Verify `python`, `git`, `gh`, `copilot`, and optional `lean`. |
| `config [--repo DIR]` | Print the merged configuration. |
| `prune [--all] [--dry-run]` | Remove finished per-run git worktrees under `<home>/worktrees` and prune git worktree metadata. |
| `eval add\|run\|analyze\|report\|diagnose\|compare\|cleanup` | Automated benchmark eval runner (`--jobs 1\|2`), safe repo cleanup (preserving build caches), deterministic limits/gap tracking, and no-scoring Factory-vs-Reference PR diff diagnosis. |

### Pull request descriptions

**Repository rules come first.** Design and Acceptance inspect contribution guides, templates, AGENTS.md and PR workflows. Acceptance translates the target's requirements into `publication` rules in the frozen plan, each with a file, quote, rule type and value. Review checks for omissions and supplies the title and filled Markdown. The [acceptance contract](factory/templates/acceptance.md) lists supported rules. Use `hold` for requirements needing human judgment or unsupported evidence.

Before pushing, the factory verifies the plan, final tree, check results and actual PR fields against these rules. Missing or stale evidence blocks remote publication. For required pre-opening fork CI, it pushes only to the fork and checks named workflows on that exact commit. If pending, resume the run after success; no PR opens until then. Watch cannot force-push to retrigger CI. Local `--no-push` previews do not certify compliance. The following format is the fallback.

Nontrivial changes include a collapsible design appendix. Review adapts `design.md` into `pr.design_markdown` with GitHub-rendered Mermaid diagrams. Publish never copies the raw working document or internal review diagrams into the PR.

Publish links the issue and combines the public `pr` fields from review (summary, results, design decisions and relevant limitations) with test descriptions and recorded before/after outcomes. Measurements from review are labeled with the validated commit, since later compaction may change the patch. Internal verdicts, comments, raw logs and file inventories stay out of generated descriptions. The AI usage section names Software Factory, GitHub Copilot CLI and the models recorded by stage. A custom `.factory/pr_body.md` replaces the generated narrative but retains attribution.

### Automatic run observations

Each run writes `<home>/runs/<run_id>/observations.json` even when learning is disabled. The learning step gets the pre-learning snapshot. Finalization refreshes it with session usage, including learning. No stats command is needed. For later analysis use `sf stats --json` or `sf stats --run RUN_ID --json`.

Follow `events.jsonl` by `trace.attempt_id` (one-based within a run). `retry_of` points to the previous attempt of that stage in the current round; `triggered_by` identifies the preceding non-OK transition. Compare `tree` fingerprints when available and open `session_logs` for the agent evidence. A repeated failure on an unchanged tree is different from a new failure after a change.

- **First verify** counts only runs that reached verification. Recovery means a later verify advanced to `compact-pr` after the first did not. A minor verdict may trigger rework.
- **Rework** is the share of repeated design, acceptance, code, verify and compaction attempts within each run, averaged with equal weight per run. A new PR feedback round resets the stage counters. Skips are excluded when recorded. Runtime is context, not a quality score.
- **Problems** group check failures by role and exit status. `sf stats --run RUN_ID` identifies repeats by check ID and a digest of the normalized failure excerpt. Other failures and legacy history use broader categories, not proof of an identical bug. Expected failing baselines are excluded.
- **Check cache** counts hits over eligible lookups, including cached failures. Cold, changed check, changed tree and bypassed lookups are misses. Skips, baselines and unavailable caches are excluded. Older runs without check traces do not contribute.
- **Agent sessions** show cached input tokens as a share of reported input, turns, context compactions, tool errors among explicit completion results, and consecutive identical requests with arguments (excluding PowerShell polling). Repeats may be intentional. Missing event data is not evidence of zero errors.

### Terminal UI & logs

- Interactive runs render live progress rails, tool spinners with `[s]` status / `[v]` verbose shortcuts, periodic heartbeats, closed resize-safe summary boxes with terminal-rendered Mermaid diagrams for `design` and `verify.review`, and full logs at `<home>/runs/<run_id>/run.log` plus per-stage Copilot event streams (`*.jsonl`).
- Press `Ctrl+C` during a run to cleanly terminate active subprocesses, save state, and print the exact `sf resume <run_id>` command.
- Secrets (private keys, GitHub/OpenAI/AWS/Slack/Google tokens, auth headers, `*_SECRET`/`*_TOKEN` assignments, URL credentials) are redacted to `[REDACTED]` before hitting logs or the terminal.

## Control loop (proved in Lean 4)

`verification/spec/Factory.lean` defines the pure stage controller (`step : Limits → St → Outcome → St × Effect`), the baseline check classifier (`baselineVerdict`), and the session-lineage kernel (`resolveSession`, `recordSession`, `fallback`). `factory/control.py` is its line-by-line Python mirror, differentially verified on a full state grid in `tests/test_control.py`.

| Theorem | Guarantee |
|---|---|
| `run_ends_done`, `step_decreases`, `replan_decreases`, `onTimeout_decreases` | Every run strictly decreases a lexicographic measure and terminates at `done`. |
| `inv_start`, `inv_step` | Attempt, review-loop, replan, and revision counters stay within configured `Limits`. |
| `verify_critical_loops_to_code` | A critical `verify` verdict loops back to `code` while `review_loops < max_review_loops`. |
| `verify_minor_loops_once` / `verify_minor_ignored_after_first_loop` | A non-blocking `minor` `verify` verdict loops back to `code` once (`review_loops == 0`), and any subsequent `minor` proceeds to `compact-pr` (`verified = true`). |
| `verify_ok_enters_compact_pr` | Passing `verify` sets `verified = true` and enters `compact-pr`. |
| `compact_pr_preserves_verified`, `compact_pr_never_loses_work` | `compact-pr` always preserves `verified = true` and rolls back to the verified snapshot on failure or timeout, publishing verified work. |
| `publish_verified`, `unverified_publish_fails_run` | Unverified code is published only when the original round fails; revisions never overwrite a PR with unverified code. |
| `timeout_leaves_loop` | Wall-clock session timeout immediately exits the loop (rolling back `compact-pr`, abandoning revisions, or publishing/ending safely). |
| `baseline_pass_on_fail_expect_is_vacuous_unless_guard`, `baseline_failed_guard_is_broken` | Baseline checks that already pass on base without being guards are flagged vacuous; failing guards are flagged broken. |
| `isolated_stages_always_fresh`, `disabled_always_fresh` | `acceptance`, `verify.review`, `compact-pr`, `learn`, and `respond` always start a fresh Copilot session, as does every stage when `sessions.enabled` is `false`. |
| `code_never_resumes_design`, `design_intact_outside_design`, `inv_record`, `failed_fork_preserves_design` | `code` only runs on its own fork of the design session (never on the design session itself), the code session id always differs from the design session id, and failed forks or resumes leave design lineage intact. |
| `code_reuses_fork_within_design_rev`, `replan_reuses_original_design`, `code_reforks_after_design_replan`, `fallback_progress`, `end_to_end_trace` | Review feedback and validation retries resume the active code fork. A replan resumes the original design session, and the next `code` forks it again. Fallback to a fresh session is bounded. |

## Guardrails & security

All guardrails are declarative and opt-in via `factory.json`:

- **`files_exist:<stage>`** — requires non-empty artifacts (e.g., `.factory/design.md`).
- **`plan_valid`** — each goal check quotes the original request or reporter/maintainer follow-up in `reproduction` and states the observable `expected` result. Review checks coverage independently. A proxy or missing observation routes back to Acceptance (`plan_defect`); a remaining product failure goes back to Code. Automatic `Fixes` linkage requires matching fail-before/pass-after evidence and a resolved review.
- **`baseline`** — runs fast-tier checks and every original reproduction, including full-tier reproductions (goal checks must fail, guard checks must pass).
- **`freeze`** — SHA-256 locks `.factory/plan.json` and `freeze_paths` at acceptance and verifies integrity before code is accepted.
- **`compact_pr_plan`** — keeps goal/guard checks intact during `compact-pr`, lets dead non-goal checks and verbose new tests be tightened, and re-verifies any edited goal tests still fail against unpatched base production code (preventing vacuous tests).
- **`protect_existing_tests`** — prevents deleting lines from pre-existing test files.
- **`diff_budget`** — caps total files/lines and production files/lines.
- **`commands`** — executes tiered checks (`fast` → `full` fail-fast) in parallel with git-tree result caching, per-check log files under `.factory/logs/`, and automatic retry for flaky guards.
- **`review_verdict`** — parses `.factory/review.json`, enforces required review areas, and routes `ok`, `minor` (single polish pass), `critical`, or `redesign`.
- **`lean_check`** *(disabled by default)* — runs `lean` over `.factory/**/*.lean`.

Security boundaries:
- Agents run with `copilot.deny_tools` (no `git push/commit/reset/rebase/checkout/switch`, no `gh`). Optional benchmark anti-cheat (blocking web/MCP/PR/remote lookups) is off by default and opt-in via `--anti-cheat` or `copilot.anti_cheat: true`.
- External issue and PR comment text is wrapped in `<untrusted-content>` fences.
- Remote repositories cloned for issue URLs never load the foreign repository's `.factory.json`.

## Configuration

Precedence: `factory.json` (all defaults) ← `factory.local.json` ← `<repo>/.factory.json` (local repos only) ← CLI flags.

| Section | Key defaults |
|---|---|
| `home`, `memory` | `home: ./home` (`FACTORY_HOME` overrides); class-wise bounded memory (`setup`, `domain`, `code`, `workflow`) in `global/<class>.md` + `repos/<repo>/<class>.md` (1500 chars/class) with per-stage `stage_classes` filtering |
| `ui` | `heartbeat_min: 10`, `summary_max_lines: 14`, `design_summary_max_lines: 120` / `12000` chars, `review_summary_max_lines: 120` / `12000` chars |
| `limits` | `tries`: design `3`, acceptance `3`, code `4`, compact-pr `2`; `max_review_loops: 2`, `max_replans: 2`, `max_rounds: 3`, `session_timeout_min: 960` |
| `stages` | Per-stage `enabled`, `brief`, `agent`, `model`, `reasoning_effort`, `timeout_min`, `guardrails` (`compact-pr.min_prod_lines: 40`). Set `stages.<stage>.model` (including `stages.verify.model`) in `factory.json`/`factory.local.json`, or pass `--stage-model STAGE=MODEL` per run, to override `copilot.model` for specific phases. |
| `guardrails` | Settings for `files_exist`, `plan_valid`, `freeze`, `baseline`, `commands`, `protect_existing_tests`, `diff_budget`, `review_verdict`, `lean_check` |
| `sessions` | `enabled: true`. `stages.design.session: "reuse"` resumes the design session on a replan. `stages.code.session: "fork:design"` forks the design session into a code session once per design revision and resumes that fork on feedback or retries. `--fresh-sessions` (on `run`, `resume`, `watch`, and `eval run`) disables reuse. Lineage is stored in `state.json` under `sessions`. |
| `copilot` | `model: "claude-opus-5.5"`, `deny_tools`, `extra_args`, `phase_timeout_min: 180`, `infra_retries: 3`, `echo: true` |
| `publish`, `workspace`, `watch` | `branch_prefix: "factory/"`, `exclude_from_commit`, `fork_on_readonly: true`, `interval_sec: 120`, `timeout_hours: 24` |

Watch records the head, review decision, merge status and CI failures in `state.json` under `watch_health`. `CONFLICTING` or `DIRTY` requires manual conflict resolution; `BLOCKED` alone is not a conflict. If someone pushes a different head, reattach with `sf.py watch <pr_target>` before acting on it. Author filters still apply; set `watch.inline_review_bot_ids` to `[]` to disable the exception for inline Copilot findings.

## Repository layout

```
sf.py, sf.cmd                   CLI entry points
factory.json                    Single source of truth for all defaults
factory/
  cli.py                        CLI subcommands (run, resume, status, stats, check, skills, doctor, config)
  orchestrator.py               Declarative stage runner, snapshots/rollback, publish/watch/learn hooks
  control.py                    Line-by-line Python mirror of verification/spec/Factory.lean
  guardrails.py                 Composable guardrails, tiered check runner, PR body renderer
  copilot.py                    Copilot CLI runner, streaming event parser, anti-cheat & retry logic
  vcs.py                        Git, GitHub (gh), task intake with untrusted fencing, repo acquisition
  ui.py                         Terminal UI, closed resize-safe boxes, Mermaid renderer, spinner/logs
  metrics.py                    Stdlib SQLite telemetry store (<home>/metrics.db) & backfill
  skills.py                     Agent Skills discovery and validation
  config.py, util.py            Config layering, secret redaction, strict template rendering, subprocesses
factory/templates/              Stage briefs (design, acceptance, code, review, compact-pr, respond, learn)
verification/spec/Factory.lean  Proved 8-stage controller & baseline classifier
.github/agents/                 One-line agent personas (architect, acceptance, coder, compactor, reviewer, responder, librarian)
.github/skills/                 Seed Agent Skills (SKILL.md)
tests/                          Unit, end-to-end pipeline, and Lean differential controller tests
AGENTS.md                       Instructions and invariants for agents working on this repo
```

## Testing

```powershell
# With Lean 4 on PATH (runs controller proofs + differential parity + unit + pipeline tests)
$env:ELAN_HOME = 'D:\tools\elan'; $env:PATH = "D:\tools\elan\bin;$env:PATH"
$env:TEMP = 'D:\tmp'; $env:TMP = 'D:\tmp'
python -m unittest discover -s tests -v
python sf.py skills validate
```
