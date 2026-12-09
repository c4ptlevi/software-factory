"""The factory loop.

  intake -> design (design.md + design.json: requirements R*, assumptions A*, decisions D*)
         -> verify (Lean spec + evidence plan + tests) -> plan-check (fix loop) -> freeze -> baseline
         -> code <-> validate (bounded) ... exhausted / falsified assumption -> replan (back to design)
         -> [custom stages: kept only if validation still passes]
         -> publish PR (design + verification plan + proof) -> watch PR comments (revision rounds)
         -> wrapup: librarian (Obsidian vault + new skills) and skill grading / evals / curation
The stage order comes from `pipeline` in factory.json. Every agent phase ends with a retrospective (memory files).
"""
from __future__ import annotations

import json
import platform
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from . import memory, skills
from . import proofkit as pk
from . import verification as vf
from . import watch as watch_mod
from .config import FACTORY_ROOT, get
from .copilot import AgentResult, CopilotRunner
from .git import Git, GitError
from .github import MARKER, GitHub
from .intake import Task, render_task_md
from .util import (IS_WINDOWS, NEXT, append_jsonl, log, new_run_id, now_iso, python_exe, read_json, read_text, tail,
                   write_json, write_text)

SF_SCRIPT = FACTORY_ROOT / "sf.py"
BODY_LIMIT = 60000
PRIORITIES = {"must", "should", "could"}
BUILTIN_STAGES = ("design", "verify", "code", "publish", "watch", "wrapup")
RESERVED_STAGES = {"done", NEXT, "respond", "librarian", "curate", "retro", "eval", "judge"}
STAGE_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")
GIT_EXCLUDES = """# software-factory: never commit tool/test byproducts
__pycache__/
*.py[cod]
.pytest_cache/
.mypy_cache/
.ruff_cache/
.coverage
htmlcov/
node_modules/
.lake/
.venv/
playwright-report/
test-results/
.DS_Store
Thumbs.db
"""


class FactoryError(RuntimeError):
    pass


def sf_command() -> str:
    # Agents' shell is PowerShell on Windows: a quoted path only runs with the call operator.
    return f'{"& " if IS_WINDOWS else ""}"{python_exe()}" "{SF_SCRIPT}"'


def ensure_excludes(home: Path) -> Path:
    path = home / "git-excludes"
    if not path.exists():
        write_text(path, GIT_EXCLUDES)
    return path


def check_design(docs: vf.Docs) -> list[str]:
    """Structural check of the architect's output (the semantic check happens in Lean later)."""
    errors: list[str] = []
    if not docs.path(vf.DESIGN_MD).is_file():
        errors.append(f"{docs.relpath(vf.DESIGN_MD)} is missing")
    design = read_json(docs.path(vf.DESIGN_JSON))
    if not isinstance(design, dict):
        return errors + [f"{docs.relpath(vf.DESIGN_JSON)} is missing or not valid JSON"]
    reqs, asms, decs = pk._ids(design, "requirements"), pk._ids(design, "assumptions"), pk._ids(design, "decisions")
    if not reqs:
        errors.append("design.json needs at least one requirement with an id")
    if not asms:
        errors.append("design.json lists no assumptions: every design rests on some; state them (environment, domain, "
                      "and implementation-conformance assumptions)")
    if not decs:
        errors.append("design.json lists no decisions")
    ids = [x["id"] for x in reqs + asms + decs]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        errors.append(f"duplicate ids: {', '.join(dup)}")
    for r in reqs:
        if not r.get("text"):
            errors.append(f"{r['id']}: requirement needs `text`")
        if r.get("priority", "must") not in PRIORITIES:
            errors.append(f"{r['id']}: priority must be one of {sorted(PRIORITIES)}")
    for a in asms:
        if not a.get("statement"):
            errors.append(f"{a['id']}: assumption needs `statement`")
        if a.get("category") not in pk.ASSUMPTION_CATEGORIES:
            errors.append(f"{a['id']}: category must be one of {sorted(pk.ASSUMPTION_CATEGORIES)}")
    for d in decs:
        if not (d.get("choice") or d.get("title")):
            errors.append(f"{d['id']}: decision needs `title` and `choice`")
        if not d.get("rationale"):
            errors.append(f"{d['id']}: decision needs `rationale` (why this over the alternatives)")
    return errors


def check_pipeline(cfg: dict) -> list[str]:
    """`pipeline` = design, verify, code, then optional custom stages, then any of publish, watch, wrapup."""
    pipe = get(cfg, "pipeline", list(BUILTIN_STAGES))
    if not isinstance(pipe, list) or not all(isinstance(s, str) for s in pipe):
        return ["`pipeline` must be a list of stage names"]
    errors: list[str] = []
    dup = sorted({s for s in pipe if pipe.count(s) > 1})
    if dup:
        errors.append(f"stages listed more than once: {', '.join(dup)}")
    if pipe[:3] != ["design", "verify", "code"]:
        errors.append("the pipeline must start with design, verify, code")
    rest = pipe[3:]
    custom = [s for s in rest if s not in BUILTIN_STAGES]
    tail_stages = [s for s in rest if s in BUILTIN_STAGES]
    if rest != custom + tail_stages:
        errors.append("custom stages go between code and publish/watch/wrapup (their changes are re-validated "
                      "before anything is published)")
    if tail_stages != [s for s in BUILTIN_STAGES if s in tail_stages]:
        errors.append("publish, watch and wrapup must stay in that order")
    if "watch" in pipe and "publish" not in pipe:
        errors.append("watch needs publish (there is no PR to watch otherwise)")
    for s in custom:
        if s in RESERVED_STAGES or not STAGE_NAME.match(s):
            errors.append(f"'{s}' cannot be a stage name (reserved, or not lowercase letters/digits/-/_)")
        elif not get(cfg, f"phases.{s}.brief"):
            errors.append(f"custom stage '{s}' needs phases.{s}.brief (path to its markdown brief)")
    return errors


class Factory:
    def __init__(self, cfg: dict, home: Path, state: dict):
        errors = check_pipeline(cfg)
        if errors:
            raise FactoryError("invalid `pipeline` in the config: " + "; ".join(errors))
        self.cfg = cfg
        self.pipeline: list[str] = list(get(cfg, "pipeline", list(BUILTIN_STAGES)))
        self.home = home
        self.state = state
        self.run_id: str = state["run_id"]
        self.run_dir = home / "runs" / self.run_id
        self.worktree = Path(state["worktree"])
        self.git = Git(self.worktree, excludes_file=ensure_excludes(home))
        self.docs = vf.Docs(self.worktree, self.run_id)
        self.runner = CopilotRunner(cfg, home)
        self.ledger = skills.Ledger(home / "skills.db")
        self.vault = home / "vault"
        self.memory_dir = home / "memory" / self.run_id
        self.last_vr: vf.ValidationResult | None = None
        self.sleep: Callable[[float], None] = time.sleep
        self._gh: GitHub | None = None

    # ================================================================== lifecycle
    @classmethod
    def create(cls, cfg: dict, home: Path, task: Task, repo: Path, *, publish: bool = True,
               watch: bool = True) -> "Factory":
        errors = check_pipeline(cfg)
        if errors:
            raise FactoryError("invalid `pipeline` in the config: " + "; ".join(errors))
        root = Git.toplevel(repo)
        if not root:
            raise FactoryError(f"{repo} is not inside a git repository")
        rgit = Git(root)
        try:
            head = rgit.head()
        except GitError:
            raise FactoryError("the repository has no commits yet; commit something first") from None
        if not rgit.is_clean():
            log("warning: uncommitted changes in the repository are NOT included (the factory works from HEAD)")
        remote = get(cfg, "publish.remote", "origin")
        has_remote = rgit.has_remote(remote)
        run_id = new_run_id(task.title)
        branch = f"{get(cfg, 'publish.branch_prefix', 'factory/')}{run_id}"
        remote_branch, start, pr_state = branch, head, None
        if task.pr:
            if not has_remote:
                raise FactoryError(f"--pr needs the git remote '{remote}' pointing at {task.pr['slug']}")
            rgit.run("fetch", remote, f"pull/{task.pr['number']}/head")
            start = rgit.run("rev-parse", "FETCH_HEAD")
            if task.pr.get("cross_repo"):
                log("the PR comes from a fork: changes go to a new branch and a new PR")
            else:
                remote_branch = task.pr["head"]
                pr_state = {"slug": task.pr["slug"], "number": task.pr["number"], "url": task.pr["url"],
                            "head": remote_branch, "author": task.pr.get("author"), "created_by_factory": False}
        base_branch = (get(cfg, "publish.base") or (task.pr or {}).get("base")
                       or (rgit.remote_default_branch(remote) if has_remote else None) or rgit.branch())
        worktree = home / "worktrees" / run_id
        rgit.worktree_add(worktree, branch, start)
        state = {
            "run_id": run_id, "created": now_iso(), "updated": now_iso(), "status": "running", "stage": "design",
            "repo": str(root), "worktree": str(worktree), "branch": branch, "remote": remote,
            "remote_branch": remote_branch, "base_sha": start, "round_base": start, "base_branch": base_branch,
            "task": {"title": task.title, "source": task.source, "pr": task.pr},
            "options": {"publish": bool(publish and has_remote),
                        "watch": bool(watch and get(cfg, "watch.enabled", True))},
            "revision": 0, "replan": 0, "replans_total": 0, "code_iter": 0, "attempts": [], "failures": [],
            "validation": None, "freeze_commit": None, "pr": pr_state, "feedback_seen": list(task.feedback_ids),
            "watch": {}, "validated_evidence": [], "last_failure_report": None, "change_request": None,
        }
        if publish and not has_remote:
            log(f"no git remote '{remote}': the run stays local (no PR)")
        f = cls(cfg, home, state)
        write_text(f.run_dir / "task.md", render_task_md(task))
        f.save()
        f.event("created", repo=str(root), branch=branch, start=start)
        log(f"run {run_id}: worktree {worktree} on branch {branch} (from {start[:10]})")
        return f

    @classmethod
    def load(cls, cfg: dict, home: Path, run_id: str) -> "Factory":
        state = read_json(home / "runs" / run_id / "state.json")
        if not state:
            raise FactoryError(f"unknown run {run_id} (no state.json under {home / 'runs'})")
        if not Path(state["worktree"]).exists():
            raise FactoryError(f"worktree {state['worktree']} is gone; cannot resume")
        return cls(cfg, home, state)

    def save(self) -> None:
        self.state["updated"] = now_iso()
        write_json(self.run_dir / "state.json", self.state)

    def event(self, name: str, **detail: Any) -> None:
        append_jsonl(self.run_dir / "events.jsonl", {"ts": now_iso(), "event": name, "stage": self.state.get("stage"),
                                                     "label": self.label(), **detail})

    def close(self) -> None:
        self.ledger.close()

    def gh(self) -> GitHub:
        if self._gh is None:
            self._gh = GitHub(self.cfg, self.worktree, self.run_dir / "tmp")
        return self._gh

    def label(self, iteration: int | None = None) -> str:
        return f"r{self.state['revision']}p{self.state['replan']}" + (f"i{iteration}" if iteration else "")

    # ================================================================== driving
    def next_stage(self, stage: str) -> str:
        if stage in self.pipeline:
            i = self.pipeline.index(stage)
            return self.pipeline[i + 1] if i + 1 < len(self.pipeline) else "done"
        return self.resolve(stage)

    def resolve(self, target: str) -> str:
        """A jump to a stage the pipeline leaves out lands on the next built-in stage the pipeline has."""
        if target == "done" or target in self.pipeline:
            return target
        start = BUILTIN_STAGES.index(target) + 1 if target in BUILTIN_STAGES else BUILTIN_STAGES.index("publish")
        return next((s for s in BUILTIN_STAGES[start:] if s in self.pipeline), "done")

    def drive(self, stop: set[str] | frozenset[str] = frozenset()) -> None:
        handlers = {"design": self.phase_design, "verify": self.phase_verify, "code": self.phase_code,
                    "publish": self.phase_publish, "watch": lambda: watch_mod.watch(self), "wrapup": self.phase_wrapup}
        while self.state["stage"] != "done" and self.state["stage"] not in stop:
            stage = self.state["stage"]
            log(f"===== {stage} [{self.label()}] =====")
            self.event("stage", to=stage)
            nxt = handlers[stage]() if stage in handlers else self.phase_custom(stage)
            self.state["stage"] = self.next_stage(stage) if nxt == NEXT else self.resolve(nxt)
            self.save()

    def run(self) -> dict:
        try:
            self.drive()
        finally:
            self.save()
        return self.state

    # ================================================================== agent plumbing
    def vars(self, **extra: Any) -> dict:
        d = self.docs
        plan = read_json(d.path(vf.PLAN_FILE)) or {}
        spec_dir, main, _roots, spec_rel = vf.spec_location(plan, d)
        shell = ("Windows. Your shell tool is PowerShell. Evidence commands given as a string run through cmd.exe "
                 "(no PowerShell syntax there); an argv list avoids shell quoting entirely."
                 if IS_WINDOWS else f"{platform.system()}. Evidence command strings run through /bin/sh.")
        values = dict(
            run_id=self.run_id, run_dir=self.run_dir, worktree=self.worktree, task_md=self.run_dir / "task.md",
            docs_dir=d.dir, docs_rel=d.rel, design_md=d.path(vf.DESIGN_MD), design_json=d.path(vf.DESIGN_JSON),
            plan_json=d.path(vf.PLAN_FILE), plan_md=d.path(vf.PLAN_MD), spec_dir=spec_dir, spec_rel=spec_rel,
            spec_main=main, lock_file=d.path(vf.LOCK_FILE), design_feedback=d.path("design-feedback.json"),
            sf=sf_command(), python=python_exe(), os_info=shell, revision=self.state["revision"],
            replan=self.state["replan"], max_replans=get(self.cfg, "loop.max_replans", 2),
            max_iterations=get(self.cfg, "loop.max_code_iterations", 3),
            history=self.history_path() if self.history_path().exists() else "(none)",
            evidence_kinds=", ".join(sorted(pk.EVIDENCE_KINDS)),
            categories=", ".join(sorted(pk.ASSUMPTION_CATEGORIES)),
            require_theorem_for=", ".join(get(self.cfg, "validation.require_theorem_for", ["must"])),
            allow_trusted=get(self.cfg, "validation.allow_trusted_assumptions", True),
            guards=", ".join(self.state.get("validated_evidence") or []) or "(none)",
            change_request=self.state.get("change_request") or "(none)",
            base_sha=self.state["round_base"], branch=self.state["branch"],
            vault=self.vault, skills_home=self.home / "skills",
        )
        values.update(extra)
        return values

    def brief(self, name: str, template: str, **extra: Any) -> Path:
        return write_text(self.run_dir / "briefs" / f"{name}.md", memory.render(template, **self.vars(**extra)))

    def agent(self, phase: str, *, attempt: str, brief: Path | None = None, prompt: str | None = None,
              resume: str | None = None, deny: list[str] | tuple = (), cwd: Path | None = None,
              timeout_min: float | None = None, retro: bool = True) -> AgentResult:
        pcfg = get(self.cfg, f"phases.{phase}", {}) or {}
        if prompt is None:
            prompt = (f"You are the {phase} agent of the software factory (run {self.run_id}). Read your brief at "
                      f"{brief} and carry it out completely and autonomously; nobody can answer questions. "
                      f"Finish with a short summary of what you did.")
        if retro and get(self.cfg, "memory.retro_after_each_phase", True):
            prompt += " " + memory.retro_request(run_id=self.run_id, phase=phase, attempt=attempt,
                                                 run_dir=self.run_dir, memory_dir=self.memory_dir, fresh=not resume)
        n = sum(1 for a in self.state["attempts"] if a["phase"] == phase and a["attempt"] == attempt)
        log_path = self.run_dir / "logs" / f"{phase}-{attempt}{f'-{n}' if n else ''}.jsonl"
        res = self.runner.run(
            prompt, cwd=cwd or self.worktree, log_path=log_path, agent=pcfg.get("agent"), session_id=resume,
            resume=bool(resume), deny=list(deny), model=pcfg.get("model"), effort=pcfg.get("reasoning_effort"),
            timeout_min=timeout_min, env_extra={"FACTORY_HOME": str(self.home), "FACTORY_RUN_ID": self.run_id},
            label=f"{phase} {attempt}")
        self.ledger.record_agent_result(res, self.run_id, phase)
        self.state["attempts"].append({
            "phase": phase, "attempt": attempt, "session_id": res.session_id, "resumed": bool(resume),
            "exit_code": res.exit_code, "timed_out": res.timed_out, "duration": round(res.duration, 1),
            "skills": res.skill_names, "success": None, "log": str(log_path), "ts": now_iso()})
        self.save()
        if not res.ok:
            log(f"{phase} agent exited with code {res.exit_code}{' (timed out)' if res.timed_out else ''}")
        return res

    def outcome(self, phase: str, attempt: str, res: AgentResult, success: bool, detail: str) -> None:
        """Record whether the phase achieved its goal and collect the phase's retrospective (memory)."""
        self.ledger.record_outcome(res.session_id, self.run_id, phase, attempt, success, detail[:2000])
        for a in reversed(self.state["attempts"]):
            if a["session_id"] == res.session_id:
                a["success"], a["detail"] = success, detail[:300]
                break
        self.save()
        if not get(self.cfg, "memory.retro_after_each_phase", True):
            return
        try:
            retro = memory.run_retro(
                self.runner, run_id=self.run_id, phase=phase, attempt=attempt, session_id=res.session_id,
                cwd=self.worktree, run_dir=self.run_dir, memory_dir=self.memory_dir, vault=self.vault,
                agent_result=res, outcome=("SUCCESS: " if success else "FAILED: ") + detail[:500])
            self.ledger.record_feedback(retro)
            if not retro["captured"]:
                self.maintenance_error(f"retrospective {phase} {attempt}", "the agent wrote no retrospective")
        except Exception as exc:  # memory must never break the loop
            self.maintenance_error(f"retrospective {phase} {attempt}", exc)

    def history_path(self) -> Path:
        return self.run_dir / "history.md"

    def report(self, name: str, text: str) -> Path:
        return write_text(self.run_dir / "reports" / name, text)

    # ================================================================== design
    def phase_design(self) -> str:
        att = self.label()
        self.state["code_iter"] = 0
        self.state["last_failure_report"] = None
        if self.state["revision"]:
            mode = "revise"
        elif self.state["replan"]:
            mode = "replan"
        else:
            mode = "new"
        previous = sorted((self.run_dir / "replans").glob("*/docs"), key=lambda p: p.stat().st_mtime)
        brief = self.brief(f"design-{att}", "design.md", mode=mode, previous=previous[-1] if previous else "(none)")
        res = self.agent("design", brief=brief, attempt=att)
        errors = check_design(self.docs)
        fixes = 0
        while errors and fixes < int(get(self.cfg, "loop.max_plan_fixes", 2)):
            fixes += 1
            rpt = self.report(f"design-check-{att}-{fixes}.md", "# Design check failed\n\n" +
                              "\n".join(f"- {e}" for e in errors) + "\n")
            res = self.agent("design", attempt=att, resume=res.session_id, prompt=(
                f"The factory checked your design and found problems listed in {rpt}. Fix {vf.DESIGN_MD} and "
                f"{vf.DESIGN_JSON} in {self.docs.dir} accordingly, then reply with a short summary."))
            errors = check_design(self.docs)
        if errors:
            reason = "the architect could not produce a valid design: " + "; ".join(errors[:5])
            self.outcome("design", att, res, False, reason)
            return self.replan(reason)
        design = read_json(self.docs.path(vf.DESIGN_JSON))
        self.git.commit_all(f"factory: design ({att})\n\n{design.get('title', '')}")
        counts = {k: len(pk._ids(design, k)) for k in ("requirements", "assumptions", "decisions")}
        self.outcome("design", att, res, True, f"design written: {counts}")
        return NEXT

    # ================================================================== verification plan
    def phase_verify(self) -> str:
        att = self.label()
        d = self.docs
        deny = [f"write({d.rel}/{vf.DESIGN_MD})", f"write({d.rel}/{vf.DESIGN_JSON})"]
        brief = self.brief(f"verify-{att}", "verify.md")
        res = self.agent("verify", brief=brief, attempt=att, deny=deny)
        session = res.session_id
        max_fixes = int(get(self.cfg, "loop.max_plan_fixes", 2))
        fixes = 0
        while True:
            fb = read_json(d.path("design-feedback.json"))
            if isinstance(fb, dict) and fb.get("replan"):
                reasons = "; ".join(str(r) for r in fb.get("reasons") or []) or "no reason given"
                rpt = self.report(f"design-feedback-{att}.json", json.dumps(fb, indent=2))
                d.path("design-feedback.json").unlink(missing_ok=True)
                reason = f"the verifier found the design unverifiable: {reasons}"
                self.outcome("verify", att, res, False, reason)
                return self.replan(reason, rpt)
            pc = vf.check_plan(d, self.cfg, self.run_dir / "lean")
            rpt = self.report(f"plan-check-{att}-{fixes}.md", vf.format_plan_check(pc))
            if pc.ok:
                log("plan check passed (Lean kernel + traceability); freezing and running the baseline")
                errors, warnings, falsified, base_rpt = self.freeze_and_baseline(pc, att)
                if not errors:
                    note = f" ({len(warnings)} warning(s))" if warnings else ""
                    self.outcome("verify", att, res, True, f"plan frozen at {self.state['freeze_commit'][:10]}; "
                                                           f"baseline behaved as planned{note}")
                    return NEXT
                if falsified and get(self.cfg, "validation.replan_on_falsified_assumption", True):
                    reason = f"baseline falsified assumption(s) {', '.join(falsified)} before any code was written"
                    self.outcome("verify", att, res, False, reason)
                    return self.replan(reason, base_rpt)
                rpt = base_rpt
            fixes += 1
            if fixes > max_fixes:
                reason = f"verification plan still not acceptable after {max_fixes} fix round(s)"
                self.outcome("verify", att, res, False, reason)
                return self.replan(reason, rpt)
            log(f"verification plan not acceptable; fix round {fixes}/{max_fixes}")
            res = self.agent("verify", attempt=att, resume=session, deny=deny, prompt=(
                f"The factory checked your verification plan and it is not acceptable yet. Read {rpt}, fix the "
                f"spec / plan / tests (do not edit design.md or design.json), re-run the plan-check command from your "
                f"brief until it passes, then reply with a short summary."))

    def freeze_and_baseline(self, pc: vf.PlanCheck, att: str) -> tuple[list[str], list[str], list[str], Path]:
        d = self.docs
        design, plan = vf.load(d)
        spec_dir, _main, _roots, spec_rel = vf.spec_location(plan, d)
        if any(spec_dir.glob("lakefile.*")) and not (spec_dir / ".gitignore").exists():
            write_text(spec_dir / ".gitignore", ".lake/\n")
        lock = vf.freeze(plan, d, pc.lean.get("version"))
        write_text(d.path(vf.PLAN_MD), vf.render_plan_md(design, plan, pc, lock, spec_rel))
        sha = self.git.commit_all(f"factory: freeze design + verification plan ({att})") or self.git.head()
        lock["freeze_commit"] = sha
        results = vf.run_evidence(plan, d, self.cfg, self.run_dir / "sandbox", self.run_dir / "logs" / f"baseline-{att}",
                                  echo=lambda m: log("  baseline " + m))
        self.git.discard_changes()
        guards = set(self.state.get("validated_evidence") or []) if self.state["revision"] else set()
        baseline, errors, warnings, falsified = vf.evaluate_baseline(
            design, plan, results, bool(get(self.cfg, "validation.require_non_vacuous", True)), guards)
        write_json(d.path(vf.LOCK_FILE), lock)
        write_json(d.path(vf.BASELINE_FILE), baseline)
        self.git.commit_all(f"factory: verification lock + baseline ({att})")
        self.state.update(freeze_commit=sha, lock_digest=lock["lock_digest"])
        self.save()
        lines = ["# Baseline report (before implementation)", "",
                 "New-behaviour checks (expect_baseline 'fail') must FAIL now; guards and environment assumptions "
                 "(expect_baseline 'pass') must PASS now.", "", "| Evidence | Expected | Verdict |", "|---|---|---|"]
        for e in plan.get("evidence") or []:
            if isinstance(e, dict):
                lines.append(f"| {e.get('id')} | {e.get('expect_baseline', 'fail')} | {baseline['verdicts'].get(e.get('id'))} |")
        if errors:
            lines += ["", "## Errors"] + [f"- {x}" for x in errors]
        if warnings:
            lines += ["", "## Warnings"] + [f"- {x}" for x in warnings]
        if falsified:
            lines += ["", f"## Falsified assumptions: {', '.join(falsified)}",
                      "The design depends on these and they do not hold in this repository/environment."]
        for eid, r in results.items():
            if baseline["verdicts"].get(eid) in ("vacuous", "broken"):
                lines += ["", f"### {eid} output", "```text", r["output_tail"].strip()[-1500:], "```"]
        rpt = self.report(f"baseline-{att}.md", "\n".join(lines) + "\n")
        log(f"baseline: {len(errors)} error(s), {len(warnings)} warning(s)")
        return errors, warnings, falsified, rpt

    # ================================================================== code <-> validate
    def frozen_deny(self) -> list[str]:
        """Deny rules for the file-edit tool. Shell writes are not covered: validate() restores tampered files."""
        rel = self.docs.rel
        locked = sorted((read_json(self.docs.path(vf.LOCK_FILE)) or {}).get("files") or [])
        return [f"write({rel}/**)"] + [f"write({f})" for f in locked if not f.startswith(rel + "/")]

    def phase_code(self) -> str:
        d = self.docs
        lock = read_json(d.path(vf.LOCK_FILE)) or {}
        if not lock.get("files"):
            raise FactoryError("no verification lock: the verify phase has not completed")
        max_iter = int(get(self.cfg, "loop.max_code_iterations", 3))
        locked = sorted(lock["files"])
        deny = self.frozen_deny()
        report = self.state.get("last_failure_report")
        session: str | None = None
        for i in range(int(self.state.get("code_iter") or 0) + 1, max_iter + 1):
            att = self.label(i)
            if session is None:
                brief = self.brief(f"code-{att}", "code.md", iteration=i,
                                   failure_report=report or "(none: this is the first implementation attempt)",
                                   locked_files="\n".join(f"- `{f}`" for f in locked))
                res = self.agent("code", brief=brief, attempt=att, deny=deny)
                session = res.session_id
            else:
                res = self.agent("code", attempt=att, resume=session, deny=deny, prompt=(
                    f"Iteration {i}/{max_iter}: the factory validated your implementation and it does not pass yet. "
                    f"Read the failure report at {report} and fix the implementation (frozen verification files are "
                    f"read-only and get restored if touched). Re-run the failing checks yourself, then reply with a "
                    f"short summary."))
            self.git.commit_all(f"factory: implementation, iteration {i} ({att})")
            vr = self.validate(f"code-{att}")
            self.state["code_iter"] = i
            ok, total = vr.counts()
            if vr.passed:
                self.state["last_failure_report"] = None
                self.outcome("code", att, res, True, f"validation passed: Lean ok, {ok}/{total} evidence checks")
                return NEXT
            design, plan = vf.load(d)
            rpt = self.report(f"failure-{att}.md", vf.failure_report(design, plan, vr))
            report = str(rpt)
            summary = f"validation failed: Lean {'ok' if vr.lean.get('ok') else 'FAILED'}, {ok}/{total} evidence"
            self.state["failures"].append({"attempt": att, "report": report, "summary": summary,
                                           "falsified": vr.falsified, "restored": vr.restored})
            self.state["last_failure_report"] = report
            self.outcome("code", att, res, False, summary)
            if vr.falsified and get(self.cfg, "validation.replan_on_falsified_assumption", True):
                return self.replan(f"validation falsified environment/domain assumption(s) "
                                   f"{', '.join(vr.falsified)}: the design rests on something untrue", rpt)
        return self.replan(f"validation still failing after {max_iter} implementation iteration(s)",
                           Path(report) if report else None)

    # ================================================================== custom stages
    def custom_brief(self, name: str) -> Path:
        spec = str(get(self.cfg, f"phases.{name}.brief", "") or "")
        if not spec:
            raise FactoryError(f"stage '{name}' is not configured (phases.{name}.brief)")
        p = Path(spec).expanduser()
        for cand in [p] if p.is_absolute() else [self.worktree / p, memory.TEMPLATES / p]:
            if cand.is_file():
                return cand
        raise FactoryError(f"brief for stage '{name}' not found: {spec} (absolute, repo-relative or a factory template)")

    def phase_custom(self, name: str) -> str:
        """A configured extra step on the validated code (docs, changelog, ...): kept only if validation still passes."""
        att = self.label()
        before = self.git.head()
        prev_vr, prev_validation = self.last_vr, self.state.get("validation")
        brief = self.brief(f"{name}-{att}", str(self.custom_brief(name)), stage=name)
        res = self.agent(name, brief=brief, attempt=att, deny=self.frozen_deny())
        self.git.commit_all(f"factory: {name} ({att})")
        if self.git.head() == before:
            self.outcome(name, att, res, res.ok, "no changes" if res.ok else f"agent exited with {res.exit_code}")
            return NEXT
        vr = self.validate(f"{name}-{att}")
        ok, total = vr.counts()
        if vr.passed:
            self.outcome(name, att, res, True, f"changes kept: validation still passes ({ok}/{total} evidence)")
            return NEXT
        design, plan = vf.load(self.docs)
        rpt = self.report(f"failure-{name}-{att}.md", vf.failure_report(design, plan, vr))
        log(f"{name} broke validation; its changes are reverted (report: {rpt})")
        self.git.reset_hard(before)
        self.last_vr, self.state["validation"] = prev_vr, prev_validation
        self.outcome(name, att, res, False, f"changes reverted: validation failed ({ok}/{total} evidence), see {rpt}")
        return NEXT

    def validate(self, tag: str) -> vf.ValidationResult:
        lock = read_json(self.docs.path(vf.LOCK_FILE)) or {}

        def restored(files: list[str]) -> None:
            log(f"frozen files were modified and are restored from the freeze commit: {', '.join(files)}")
            self.git.commit_all("factory: restore frozen verification files")

        log("validating: lock, Lean kernel check, evidence")
        vr = vf.validate(self.docs, lock, self.git, self.cfg, self.run_dir / "lean", self.run_dir / "sandbox",
                         self.run_dir / "logs" / tag, echo=lambda m: log("  " + m), on_restore=restored)
        vr.commit = self.git.head()
        self.git.discard_changes()
        ok, total = vr.counts()
        self.state["validation"] = {"tag": tag, "passed": vr.passed, "passed_count": ok, "total": total,
                                    "verdict": vr.status.get("verdict"), "commit": vr.commit,
                                    "lean_ok": bool(vr.lean.get("ok")), "ts": now_iso()}
        write_json(self.run_dir / "validation" / f"{tag}.json", {
            **self.state["validation"], "status": vr.status, "plan_errors": vr.plan_errors, "restored": vr.restored,
            "falsified": vr.falsified, "results": vr.results, "lean_errors": vr.lean.get("errors")})
        self.last_vr = vr
        self.save()
        log(f"validation {'PASSED' if vr.passed else 'FAILED'}: Lean {'ok' if vr.lean.get('ok') else 'FAILED'}, "
            f"{ok}/{total} evidence, verdict {vr.status.get('verdict')}")
        return vr

    # ================================================================== replanning
    def replan(self, reason: str, report: Path | str | None = None) -> str:
        n = int(self.state["replan"]) + 1
        att = self.label()
        self.event("replan", reason=reason, report=str(report) if report else None)
        archive = self.run_dir / "replans" / att
        if self.docs.dir.exists():
            shutil.copytree(self.docs.dir, archive / "docs", dirs_exist_ok=True)
        try:
            write_text(archive / "attempt.patch", self.git.diff(self.state["round_base"], "HEAD"))
        except GitError:
            pass
        excerpt = tail(read_text(report, "") or "", 4000) if report else ""
        hist = read_text(self.history_path(), "# Attempt history\n") or ""
        hist += (f"\n## {att} failed\n\n- reason: {reason}\n- report: {report or 'n/a'}\n"
                 f"- previous design + plan: {archive / 'docs'}\n- code diff: {archive / 'attempt.patch'}\n"
                 + (f"\n<details><summary>report excerpt</summary>\n\n{excerpt}\n</details>\n" if excerpt else ""))
        write_text(self.history_path(), hist)
        if n > int(get(self.cfg, "loop.max_replans", 2)):
            return self.exhausted(reason)
        log(f"REPLAN {n}: {reason}")
        self.git.reset_hard(self.state["round_base"])
        self.state.update(replan=n, replans_total=int(self.state.get("replans_total", 0)) + 1, code_iter=0,
                          last_failure_report=None)
        return "design"

    def exhausted(self, reason: str) -> str:
        self.event("exhausted", reason=reason)
        log(f"giving up on this round: {reason}")
        if self.state["revision"]:
            self.git.reset_hard(self.state["round_base"])
            self.state["revision_failed"] = reason
            return "watch"
        self.state["status"] = "failed"
        self.state["failure_reason"] = reason
        if read_json(self.docs.path(vf.LOCK_FILE)) and get(self.cfg, "publish.publish_on_failure", True):
            return "publish"
        return "wrapup"

    def start_revision(self, n: int, change_request: Path) -> None:
        self.git.discard_changes()
        self.state.update(revision=n, replan=0, code_iter=0, round_base=self.git.head(), stage="design",
                          change_request=str(change_request), last_failure_report=None)
        self.state.pop("revision_failed", None)
        self.save()

    # ================================================================== proof + publish
    def prove(self) -> tuple[vf.ValidationResult, str]:
        """Write proof.json / proof.md for the current commit (re-validating if the code changed since)."""
        d = self.docs
        lock = read_json(d.path(vf.LOCK_FILE)) or {}
        vr = self.last_vr if self.last_vr and self.last_vr.commit == self.git.head() else self.validate("final")
        design, plan = vf.load(d)
        _s, _m, _r, spec_rel = vf.spec_location(plan, d)
        meta = {"run_id": self.run_id, "title": design.get("title") or self.state["task"]["title"],
                "validated_commit": vr.commit, "base_commit": self.state["round_base"],
                "branch": self.state["remote_branch"], "revision": self.state["revision"],
                "replans": self.state.get("replans_total", 0), "code_iterations": self.state.get("code_iter"),
                "task_source": self.state["task"]["source"].get("type")}
        proof = vf.build_proof(meta, design, plan, lock, read_json(d.path(vf.BASELINE_FILE)), vr, self.cfg)
        write_json(d.path(vf.PROOF_JSON), proof)
        proof_md = vf.render_proof_md(proof, d.rel, spec_rel)
        write_text(d.path(vf.PROOF_MD), proof_md)
        write_text(d.path(vf.REPRODUCE), vf.reproduce_script())
        self.git.commit_all(f"factory: verification proof ({self.label()}, verdict {proof['verdict']})")
        if vr.passed:
            self.state["validated_evidence"] = sorted(k for k, r in vr.results.items() if r["passed"])
            if not self.state["revision"]:
                self.state["status"] = "validated"
        self.state["proof_commit"] = self.git.head()
        self.save()
        return vr, proof_md

    def phase_publish(self) -> str:
        vr, proof_md = self.prove()
        if not (self.state["options"]["publish"] and get(self.cfg, "publish.enabled", True)):
            log(f"not publishing: the result is on branch {self.state['branch']} in {self.worktree}")
            return NEXT
        self.push_and_pr(vr.passed, proof_md)
        return NEXT

    def push_and_pr(self, passed: bool, proof_md: str) -> None:
        gh = self.gh()
        remote, rb = self.state["remote"], self.state["remote_branch"]
        log(f"pushing to {remote}/{rb}")
        self.git.push(remote, rb)
        pr = self.state.get("pr")
        slug = (pr or {}).get("slug") or gh.repo_slug()
        body = self.pr_body(passed, proof_md, slug)
        if pr and pr.get("number"):
            if pr.get("created_by_factory"):
                gh.update_pr(slug, pr["number"], body=body)
            else:
                gh.comment(slug, pr["number"], body)
        else:
            title = self.state["task"]["title"]
            if not passed:
                title = f"[unverified] {title}"
            draft = (not passed) or bool(get(self.cfg, "publish.draft", False))
            data = gh.create_pr(slug, rb, self.state["base_branch"], title[:240], body, draft)
            pr = {"slug": slug, "number": data["number"], "url": data.get("html_url"), "head": rb,
                  "author": (data.get("user") or {}).get("login"), "created_by_factory": True, "draft": draft}
            self.state["pr"] = pr
            labels = list(get(self.cfg, "publish.labels", []) or [])
            if labels:
                try:
                    gh.add_labels(slug, pr["number"], labels)
                except Exception as exc:
                    log(f"could not add labels: {exc}")
            src = self.state["task"]["source"]
            if src.get("type") == "issue" and src.get("slug") and src.get("number"):
                try:
                    gh.comment(src["slug"], src["number"], f"The software factory opened {pr['url']} for this issue.")
                except Exception as exc:
                    log(f"could not comment on the issue: {exc}")
        self.state["status"] = "published" if passed else "published-unverified"
        self.event("published", url=pr.get("url"), passed=passed)
        log(f"PR: {pr.get('url')}")

    def pr_body(self, passed: bool, proof_md: str, slug: str) -> str:
        d = self.docs
        rb = self.state["remote_branch"]
        link = lambda rel: f"https://github.com/{slug}/blob/{rb}/{rel}"
        plan = read_json(d.path(vf.PLAN_FILE)) or {}
        _s, _m, _r, spec_rel = vf.spec_location(plan, d)
        verdict = ("✅ **Verified** — every requirement is established by a Lean-checked argument and passing evidence."
                   if passed else "❌ **Not verified** — see the proof below for what failed.")
        head = [MARKER, f"## 🏭 Software factory: {self.state['task']['title']}", "", verdict, "",
                f"Run `{self.run_id}` · revision {self.state['revision']} · "
                f"{self.state.get('code_iter') or 0} implementation iteration(s) in the last round · "
                f"{self.state.get('replans_total', 0)} replan(s)", ""]
        if self.state.get("failure_reason"):
            head += [f"> **Stopped:** {self.state['failure_reason']}", ""]
        head += ["### How to review", "",
                 f"1. **Design** — requirements, explicit assumptions and decisions: [{vf.DESIGN_MD}]({link(d.relpath(vf.DESIGN_MD))})",
                 f"2. **Verification plan** — frozen before any code: Lean spec [{spec_rel}]({link(spec_rel)}) + "
                 f"evidence plan [{vf.PLAN_MD}]({link(d.relpath(vf.PLAN_MD))})",
                 f"3. **Proof** — results below ([{vf.PROOF_MD}]({link(d.relpath(vf.PROOF_MD))})); reproduce with "
                 f"`python {d.relpath(vf.REPRODUCE)}`",
                 "4. Comment on this PR to request changes: the factory re-plans, re-verifies and replies.", ""]
        task = read_text(self.run_dir / "task.md", "") or ""
        proof = proof_md.split("\n", 1)[1] if proof_md.startswith("# ") else proof_md
        proof_section = ["## Verification proof", proof]

        def details(title: str, text: str, limit: int) -> list[str]:
            text = text.strip()
            if len(text) > limit:
                text = text[:limit] + "\n\n…(truncated; see the file in this PR)"
            return [f"<details><summary>{title}</summary>", "", text, "", "</details>", ""]

        fixed = len("\n".join(head)) + 600
        proof_budget = min(len(proof), max(8000, BODY_LIMIT // 2))
        if len(proof) > proof_budget:
            proof_section = ["## Verification proof", proof[:proof_budget] + "\n\n…(truncated; see proof.md)"]
        remaining = max(2000, BODY_LIMIT - fixed - len("\n".join(proof_section)))
        sections = (details("📋 Task", task, remaining // 6)
                    + details("📐 Design", read_text(d.path(vf.DESIGN_MD), "") or "", remaining * 5 // 12)
                    + details("🧪 Verification plan (frozen before implementation)",
                              read_text(d.path(vf.PLAN_MD), "") or "", remaining * 5 // 12))
        body = "\n".join(head + sections + proof_section)
        return body[:BODY_LIMIT]

    # ================================================================== knowledge + skills
    def maintenance_error(self, what: str, error: BaseException | str) -> None:
        """Memory/knowledge/skill upkeep never stops a run, but its failures stay visible in the run state."""
        msg = f"{what}: {error if isinstance(error, str) else f'{type(error).__name__}: {error}'}"[:500]
        log(f"WARNING {msg}")
        self.state.setdefault("maintenance_errors", []).append({"ts": now_iso(), "error": msg})
        self.event("maintenance_error", error=msg)
        self.save()

    def phase_wrapup(self) -> str:
        if read_json(self.docs.path(vf.LOCK_FILE)) and self.state.get("proof_commit") != self.git.head():
            self.prove()  # pipelines without publish still end with a proof report
        memory.ensure_index(self.vault)
        if get(self.cfg, "knowledge.run_librarian", True):
            try:
                self.librarian()
            except Exception as exc:
                self.maintenance_error("librarian", exc)
        try:
            self.skills_maintenance()
        except Exception as exc:
            self.maintenance_error("skills maintenance", exc)
        if self.state["status"] == "running":
            self.state["status"] = "done"
        self.state["finished"] = now_iso()
        memory.write_run_note(self.vault, self.state)
        errors = self.state.get("maintenance_errors") or []
        log(f"run {self.run_id} finished: {self.state['status']}"
            + (f" ({len(errors)} memory/skills error(s); see `sf status {self.run_id}`)" if errors else ""))
        return NEXT

    def librarian(self) -> None:
        inputs = memory.librarian_inputs(self.home / "memory", self.run_id, self.run_dir)
        cat = skills.catalog(self.home)
        listing = "\n".join(f"- `{n}` ({i.origin}): {i.description}" for n, i in sorted(cat.items())) or "- (none)"
        summary = {k: self.state.get(k) for k in ("run_id", "status", "task", "revision", "replans_total", "validation",
                                                   "failures", "pr", "repo")}
        brief = self.brief("librarian", "librarian.md", inputs=inputs, catalog=listing,
                           run_summary=json.dumps(summary, indent=2, default=str)[:6000],
                           memory_dir=self.memory_dir)
        res = self.agent("librarian", brief=brief, attempt=f"r{self.state['revision']}", cwd=self.home, retro=False)
        self.ledger.record_outcome(res.session_id, self.run_id, "librarian", f"r{self.state['revision']}", res.ok,
                                   "librarian finished" if res.ok else "librarian failed")
        skills.ensure_meta(skills.catalog(self.home))
        if not res.ok:
            raise FactoryError(f"the librarian agent exited with code {res.exit_code}"
                               f"{' (timed out)' if res.timed_out else ''}")

    def skills_maintenance(self) -> None:
        scfg = get(self.cfg, "skills", {}) or {}
        if scfg.get("auto_scan", True):
            stats = skills.scan_sessions(self.ledger)
            log(f"skills: scanned {stats['scanned']}/{stats['sessions']} Copilot sessions, "
                f"{stats['invocations']} new invocations")
        cat = skills.catalog(self.home)
        skills.ensure_meta(cat)
        mode = scfg.get("auto_eval", "generated")
        if mode and mode != "none":
            pending = [n for n, i in sorted(cat.items())
                       if i.managed and i.dir and skills.load_cases(i.dir)
                       and (mode == "all" or i.origin == "generated")
                       and not self.ledger.q("SELECT 1 FROM skill_evals WHERE skill=? LIMIT 1", [n])]
            pending = pending[: int(scfg.get("max_evals_per_run", 2))]
            if pending:
                log(f"skills: running evals for {', '.join(pending)}")
                skills.run_evals(self.runner, self.ledger, cat, self.home, pending, skills.eval_variants(self.cfg),
                                 self.cfg)
        grades = skills.grade_all(self.ledger, cat, scfg)
        for g in grades:
            self.ledger.record_grade(g)
        skills.write_skill_notes(self.vault, grades)
        if scfg.get("auto_curate", True):
            actions = skills.curate(self.runner, self.ledger, cat, grades, self.home, self.cfg, True, self.run_dir)
            self.state["skill_actions"] = actions
            if actions:
                log("skills curated: " + ", ".join(f"{a['skill']}:{a['action']}" for a in actions))


def summarize(state: dict) -> str:
    v = state.get("validation") or {}
    pr = state.get("pr") or {}
    errors = len(state.get("maintenance_errors") or [])
    return (f"{state['run_id']}  stage={state['stage']}  status={state['status']}  rev={state['revision']}  "
            f"replans={state.get('replans_total', 0)}  validation="
            f"{(str(v.get('passed_count')) + '/' + str(v.get('total'))) if v else '-'}  pr={pr.get('url') or '-'}"
            + (f"  maintenance_errors={errors}" if errors else ""))
