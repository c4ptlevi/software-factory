# AGENTS.md

Instructions for coding agents working on this repository (the software factory itself, not a repository it runs on).

## Build and test

- Python ≥ 3.10, no third-party packages. Lean 4 via elan is needed only for the controller proof tests (`tests/test_control.py`).
- Full suite:
  ```powershell
  $env:ELAN_HOME = 'D:\tools\elan'; $env:PATH = "D:\tools\elan\bin;$env:PATH"
  $env:TEMP = 'D:\tmp'; $env:TMP = 'D:\tmp'
  python -m unittest discover -s tests -v
  ```
- One module: `python -m unittest tests.test_control` (Lean-dependent tests skip when `lean` is not on PATH).
- `python sf.py doctor` checks the tools; `python sf.py skills validate` checks the seed skills.

## Architecture & Invariants

- **Declarative spec + thin engine.** Stages, opt-in guardrails, loop limits (`tries`, `max_review_loops`, `max_replans`,
  `max_rounds`), and session wall-clock timebound (`session_timeout_min`) are declared in `factory.json` and
  `factory/templates/*.md`. The Python engine (`factory/*.py`) only executes the declared spec.
- **The controller is proved.** `verification/spec/Factory.lean` is the 8-stage machine
  (`design → acceptance → code → verify → compact-pr → publish → watch → done`). `factory/control.py` is its line-by-line mirror,
  and `tests/test_control.py` checks them differentially on a full state grid. Change both together, keep the theorems
  proving (`lean verification/spec/Factory.lean`), and keep the Lean file LF-only.
- **Rollback-safe `compact-pr` stage.** After `verify` passes (`verified := true`), `compact-pr` shrinks bloated code
  and newly added tests above `min_prod_lines` / `min_total_lines` while keeping goal/guard checks intact
  (`compact_pr_plan`), re-verifying any edited goal tests still fail against unpatched base production code, and
  allowing pruning of dead non-goal helper checks/tests. Any failure or timeout emits `.rollback` (restoring the verified
  snapshot) and still publishes `verified = true` — proved in Lean (`compact_pr_preserves_verified`, `compact_pr_never_loses_work`).
- **Converged `verify` stage.** `verify` runs enabled sub-steps in order (`validate` deterministic guardrails →
  adversarial stress-testing & multi-aspect `review`). Validation failures retry `code` (`tries.code`);
  review critical findings loop back to `code` with `.factory/feedback.md` (`max_review_loops`). When `validate`
  passes with `commit_on_pass`, the engine checkpoint-commits the validated changes (never `.factory/`), stores
  `state["validated_sha"]` (optional on load), and `review` reviews only that latest commit's diff; guardrails and
  `compact-pr` metrics still measure the whole branch against `base_sha`. `review`
  cleans throwaway worktree changes (`git.restore_worktree()`, back to `HEAD`) while keeping `.factory/` artifacts.
- **Non-resetting replans/recodes.** Replanning or looping back to `code` keeps existing worktree edits so the model
  decides what to keep or revise instead of hard-resetting the branch.
- **Diagram-first summaries & terminal UI.** `.factory/design.md` uses Mermaid diagrams + Decisions & Choices tables;
  `factory/ui.py` renders Mermaid diagrams (`flowchart`/`sequenceDiagram`/`stateDiagram-v2`) in closed boxes for both
  `design` and `verify.review` summaries with high non-stripping limits (`ui.design_summary_*` / `ui.review_summary_*`).
- **Telemetry & resumability.** `factory/metrics.py` records runs, agent sessions, stages, skills, and MCP usage in
  SQLite (`<home>/metrics.db`, surfaced via `sf stats`). `Ctrl+C` saves state and prints the exact `sf resume <run_id>` command.
- **Lean is an optional skill, never mandatory.** Target repo designs and acceptance plans do NOT require Lean specs or
  Lean checks, and PR bodies never attach Lean proofs. Agents may use `.github/skills/lean-proving` in any phase when
  formal proofs genuinely help, and users may opt into the `lean_check` guardrail in `factory.json`.
- **The goal is in every brief.** `$goal` is rendered into every stage brief, and `plan_valid` requires at least one
  goal check written from the task.
- **No hardcoded repo checks.** Agents discover each repository's lint/test commands and declare them in `.factory/plan.json`.
- **Agents never publish.** Agents run with `copilot.deny_tools` (no `git push/commit/reset/…`, no `gh`); the factory
  commits, pushes, and comments. External issue/PR text is fenced with `<untrusted-content>`.
- **Defaults live only in `factory.json`.** Code reads config without fallbacks. New state keys must be optional on load.
- **Self-learning memory is opt-in & bounded.** After a run ends, the best-effort `stages.learn` hook distills only
  non-obvious quirks/dead ends into `<memory.dir>/Lessons.md` and `repos/<repo>.md` (capped by `memory.max_chars` /
  `memory.max_repo_chars`), injected into stage briefs as `$lessons`. It never fails a run or alters the repo worktree.
- **Session lineage is proved and verifiers stay isolated.** `design` resumes its own session on replan. `code` runs on
  a local fork of the design session (`copilot.fork_session`, which never mutates the source). The fork is created
  once per `design_rev` and resumed on feedback or retries. Every other stage always starts fresh
  (`resolveSession`/`recordSession`/`fallback` in `Factory.lean`, mirrored in `control.py`). Resumed invocations bill
  usage as deltas over a pre-run baseline (`snapshot_session_usage`). `sessions.enabled=false` / `--fresh-sessions`
  disables reuse.
- **Acquired repositories are untrusted.** Remote clones never load the foreign repository's `.factory.json`.

## Editing on Windows

- Do not rewrite files with Windows PowerShell `Get-Content`/`Set-Content`: it adds a BOM and mangles non-ASCII.
  Use an editor tool or Python with `encoding="utf-8"`.
- Scratch files go to `D:\tmp`, not the C: drive.
