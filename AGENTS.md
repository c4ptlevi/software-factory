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
- **The controller is proved.** `verification/spec/Factory.lean` is the 7-stage machine
  (`design → acceptance → code → verify → publish → watch → done`). `factory/control.py` is its line-by-line mirror,
  and `tests/test_control.py` checks them differentially on a full state grid. Change both together, keep the theorems
  proving (`lean verification/spec/Factory.lean`), and keep the Lean file LF-only.
- **Converged `verify` stage.** `verify` runs enabled sub-steps in order (`validate` deterministic guardrails →
  adversarial `swarm` stress/shared-path testing → multi-aspect `review`). Validation failures retry `code` (`tries.code`);
  review/swarm critical findings loop back to `code` with `.factory/feedback.md` (`max_review_loops`). Both `swarm` and
  `review` clean throwaway worktree changes (`git.discard_changes()`) while keeping `.factory/` artifacts.
- **Lean is an optional skill, never mandatory.** Target repo designs and acceptance plans do NOT require Lean specs or
  Lean checks, and PR bodies never attach Lean proofs. Agents may use `.github/skills/lean-design-spec` in any phase when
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
- **Acquired repositories are untrusted.** Remote clones never load the foreign repository's `.factory.json`.

## Editing on Windows

- Do not rewrite files with Windows PowerShell `Get-Content`/`Set-Content`: it adds a BOM and mangles non-ASCII.
  Use an editor tool or Python with `encoding="utf-8"`.
- Scratch files go to `D:\tmp`, not the C: drive.
