"""The factory loop.

Every decision is `control.step`, a mirror of verification/spec/Factory.lean, where termination, the attempt / replan /
revision limits and "published as verified exactly when validation just passed" are proved (tests/test_control.py
checks the mirror against Lean). This module only does the work: each stage returns an outcome
(ok | fail | redesign | feedback) and `step`'s effect names the bookkeeping (none | replan | abandon_revision | fail_run).

  design -> verify (Lean spec + evidence plan, frozen, baseline) -> code (validated) -> publish (PR with design + proof)
         -> watch (review feedback starts a revision round) -> wrapup (librarian, skills)

design, verify and code are one generic agent stage: brief -> agent -> factory check. A failed check resumes the same
agent session with the check's report until the stage's tries run out; then the run goes back to design.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import platform
import shutil
import time
from functools import wraps
from pathlib import Path
from typing import Any

from . import control, memory, skills
from . import metrics
from . import proofkit as pk
from . import verification as vf
from .config import FACTORY_ROOT
from .copilot import AgentResult, CopilotRunner
from .git import Git, GitError
from .github import MARKER, GitHub
from .intake import Task, feedback_key, format_feedback, is_allowed, render_task_md
from .util import (IS_WINDOWS, append_jsonl, extract_json, log, new_run_id, now_iso, python_exe, read_json, read_text,
                   tail, write_json, write_text)

BODY_LIMIT = 60000
FEEDBACK = "design-feedback.json"
KINDS = ("requirements", "assumptions", "decisions")
GIT_EXCLUDES = ("# software-factory: never commit tool/test byproducts\n__pycache__/\n*.py[cod]\n.pytest_cache/\n"
                ".mypy_cache/\n.ruff_cache/\n.coverage\nhtmlcov/\nnode_modules/\n.lake/\n.venv/\nplaywright-report/\n"
                "test-results/\n.DS_Store\nThumbs.db\n")
OS_INFO = ("Windows. Your shell tool is PowerShell. Evidence commands given as a string run through cmd.exe (no "
           "PowerShell syntax there); an argv list avoids shell quoting entirely." if IS_WINDOWS else
           f"{platform.system()}. Evidence command strings run through /bin/sh.")
BRIEF = ("You are the {phase} agent of the software factory (run {run_id}). Read your brief at {brief} and carry it out "
         "completely and autonomously; nobody can answer questions. Finish with a short summary of what you did.")
FIX = ("Attempt {n} of {tries}: the factory checked your work and it does not pass yet. Read the report at {report} "
       "and fix the problems; your brief at {brief} still applies (frozen files are read-only and are restored if "
       "touched). Re-run the checks from your brief, then reply with a short summary.")
VAULT_FIX = "The factory rejected the vault: {errors} Your brief at {brief} still applies; reply with a short summary."
NEW_STATE: dict[str, Any] = {
    "status": "running", "ctl": control.start(), "replans_total": 0, "attempts": [], "session": None, "reason": "",
    "report": None, "validation": None, "validated_evidence": [], "freeze_commit": None, "published": None,
    "pr_mode": "local", "pr": {"slug": None, "number": None, "url": None, "author": None}, "watch_pr": False,
    "watch": {}, "feedback_seen": [], "change_request": "(none)", "failure_reason": None, "maintenance_errors": [],
    "skill_actions": None, "finished": None,
}


class FactoryError(RuntimeError):
    pass


def sf_command() -> str:
    # Agents' shell is PowerShell on Windows: a quoted path only runs with the call operator.
    return f'{"& " if IS_WINDOWS else ""}"{python_exe()}" "{FACTORY_ROOT / "sf.py"}"'


def observed(phase: str | None = None, step: str = "stage"):
    """Keep local timing outside the handler's control and exception paths."""
    def decorate(handler):
        @wraps(handler)
        def wrapped(self, *args, **kwargs):
            context = self.metrics_context(phase or self.ctl["stage"])
            with self.metrics.span({**context, "step": step}) as (oid, result):
                parent = self._metrics_parent
                self._metrics_parent = oid
                try:
                    value = handler(self, *args, **kwargs)
                    outcome = value[0] if isinstance(value, tuple) and value else value
                    if isinstance(outcome, str) and outcome in ("ok", "fail", "redesign", "feedback"):
                        result["outcome"] = outcome
                        if outcome in ("fail", "redesign"):
                            result["causes"] = ["assumption_falsified" if outcome == "redesign" else
                                                step if step != "stage" else "unknown"]
                        if isinstance(value, tuple):
                            result.update(detail=value[1], report_path=value[2])
                    if step == "validate":
                        tag = args[0] if args else kwargs["tag"]
                        result.update(outcome="ok" if value["passed"] else "fail",
                                      causes=[] if value["passed"] else (
                                          ["lean_failed"] if not value["lean"]["ok"] else ["evidence_failed"]),
                                      failed_evidence=[k for k, v in value["results"].items() if not v["passed"]],
                                      report_path=str(self.run_dir / "validation" / f"{tag}.json"))
                    if step == "baseline":
                        result.update(outcome="fail" if value[0] else "ok",
                                      causes=["baseline_mismatch"] if value[0] else [],
                                      report_path=value[2])
                    return value
                finally:
                    self._metrics_parent = parent
        return wrapped
    return decorate


class Factory:
    def __init__(self, cfg: dict, home: Path, state: dict):
        self.cfg, self.home, self.state = cfg, home, state
        self.run_id: str = state["run_id"]
        self.run_dir = home / "runs" / self.run_id
        self.history = self.run_dir / "history.md"
        self.worktree = Path(state["worktree"])
        self.git = Git(self.worktree, excludes_file=write_text(home / "git-excludes", GIT_EXCLUDES))
        self.docs = vf.Docs(self.worktree, self.run_id)
        self.runner = CopilotRunner(cfg, home)
        self.gh = GitHub(cfg, self.worktree, self.run_dir / "tmp")
        self.ledger = skills.Ledger(home / "skills.db")
        self.vault = home / "vault"
        self.memory_dir = home / "memory" / self.run_id
        self.last_vr: dict | None = None
        self.sleep = time.sleep
        self.metrics = metrics.MetricsRecorder(home)
        self._metrics_parent: str | None = None

    def metrics_context(self, phase: str) -> dict:
        return {"run_id": self.run_id, "revision": self.ctl["rev"], "replan": self.ctl["replans"],
                "phase": phase, "attempt": self.label(), "parent_id": self._metrics_parent,
                "repeated_execution": bool(self.ctl["iter"]) if phase in ("design", "verify", "code") else False}

    # ================================================================== lifecycle
    @classmethod
    def create(cls, cfg: dict, home: Path, task: Task, repo: Path, *, publish: bool = True,
               watch: bool = True) -> "Factory":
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
        pcfg, run_id = cfg["publish"], new_run_id(task.title)
        remote = pcfg["remote"]
        has_remote = rgit.has_remote(remote)
        start, base = head, pcfg["base"]
        if task.pr:  # build on the PR's head; the result is a new PR stacked on it
            if not has_remote:
                raise FactoryError(f"--pr needs the git remote '{remote}' pointing at {task.pr['slug']}")
            rgit.run("fetch", remote, f"pull/{task.pr['number']}/head")
            start, base = rgit.run("rev-parse", "FETCH_HEAD"), base or task.pr["stack_base"]
        base = base or (rgit.remote_default_branch(remote) if has_remote else None) or rgit.branch()
        mode = "new" if publish and has_remote else "local"
        branch, worktree = pcfg["branch_prefix"] + run_id, home / "worktrees" / run_id
        rgit.worktree_add(worktree, start)  # detached: the factory's own commits never reach the PR branch
        state = {**copy.deepcopy(NEW_STATE), "run_id": run_id, "created": now_iso(), "repo": str(root),
                 "worktree": str(worktree), "branch": branch, "remote": remote, "base_sha": start, "round_base": start,
                 "base_branch": base, "task": {"title": task.title, "source": task.source}, "pr_mode": mode,
                 "watch_pr": watch and mode != "local", "feedback_seen": list(task.feedback_ids)}
        f = cls(cfg, home, state)
        write_text(f.run_dir / "task.md", render_task_md(task))
        write_text(f.history, "# Attempt history\n\n_No failed attempts yet._\n")
        f.save()
        f.event("created", repo=str(root), branch=branch, start=start, pr_mode=mode)
        log(f"run {run_id}: worktree {worktree} (from {start[:10]}), result branch {branch}, publish: {mode}")
        return f

    @classmethod
    def load(cls, cfg: dict, home: Path, run_id: str) -> "Factory":
        state = read_json(home / "runs" / run_id / "state.json")
        if not state:
            raise FactoryError(f"unknown run {run_id} (no state.json under {home / 'runs'})")
        missing = sorted(NEW_STATE.keys() - state.keys())
        if missing:
            raise FactoryError(f"run {run_id} was made by an older factory version (no {', '.join(missing)})")
        if not Path(state["worktree"]).exists():
            raise FactoryError(f"worktree {state['worktree']} is gone; cannot resume")
        return cls(cfg, home, state)

    @property
    def ctl(self) -> dict:
        return self.state["ctl"]

    def limits(self) -> dict:
        loop = self.cfg["loop"]
        return {"tries": loop["tries"], "max_replans": loop["max_replans"],
                "max_rounds": self.cfg["watch"]["max_rounds"] if self.state["watch_pr"] else 0}

    def label(self) -> str:
        return "r{rev}p{replans}i{iter}".format(**self.ctl)

    def save(self) -> None:
        self.state["updated"] = now_iso()
        write_json(self.run_dir / "state.json", self.state)

    def event(self, name: str, **detail: Any) -> None:
        append_jsonl(self.run_dir / "events.jsonl", {"ts": now_iso(), "event": name, "label": self.label(), **detail})

    def close(self) -> None:
        self.ledger.close()
        self.metrics.close()

    def report(self, kind: str, text: str) -> str:
        return str(write_text(self.run_dir / "reports" / f"{kind}-{self.label()}.md", text))

    def lock(self) -> dict:
        return read_json(self.docs.path(pk.LOCK_FILE))

    # ================================================================== driving
    def run(self) -> dict:
        handlers = {"design": self.agent_stage, "verify": self.agent_stage, "code": self.agent_stage,
                    "publish": self.publish, "watch": self.watch, "wrapup": self.wrapup}
        actions = {"none": lambda: None, "replan": self.replan, "abandon_revision": self.abandon_revision,
                   "fail_run": self.fail_run}
        try:
            while self.ctl["stage"] != "done":
                stage = self.ctl["stage"]
                log(f"===== {stage} [{self.label()}] =====")
                outcome = handlers[stage]()
                new, effect = control.step(self.limits(), self.ctl, outcome)
                self.event("step", stage=stage, outcome=outcome, effect=effect, to=new["stage"])
                actions[effect]()
                self.state["ctl"] = new
                self.save()
        finally:
            self.save()
        return self.state

    def archive(self) -> str:
        """Keep the failed attempt (docs, code diff, history entry) for the next design; returns why it failed."""
        att, reason, report = self.label(), self.state["reason"], self.state["report"]
        dest = self.run_dir / "replans" / att
        if self.docs.dir.exists():
            shutil.copytree(self.docs.dir, dest / "docs", dirs_exist_ok=True)
        write_text(dest / "attempt.patch", self.git.diff(self.state["round_base"], "HEAD"))
        write_text(self.history, read_text(self.history) + (
            f"\n## {att} failed\n\n- reason: {reason}\n- report: {report}\n- previous design + plan: {dest / 'docs'}\n"
            f"- code diff: {dest / 'attempt.patch'}\n\n<details><summary>report excerpt</summary>\n\n"
            f"{tail(read_text(report, ''), 4000)}\n</details>\n"))
        return reason

    def replan(self) -> None:
        log(f"REPLAN: {self.archive()}")
        self.git.reset_hard(self.state["round_base"])
        self.state["replans_total"] += 1

    def abandon_revision(self) -> None:
        """A revision round could not be verified: the PR keeps its last verified state."""
        reason = self.archive()
        log(f"revision {self.ctl['rev']} abandoned: {reason}")
        self.git.reset_hard(self.state["round_base"])
        self.comment(f"⚠️ I attempted this change but could not verify it ({reason}). The PR is unchanged; details "
                     f"are in the factory run `{self.run_id}`.")

    def fail_run(self) -> None:
        reason = self.archive()
        log(f"run failed: {reason}")
        self.state.update(status="failed", failure_reason=reason)

    # ================================================================== agents
    def vars(self, **extra: Any) -> dict:
        d, c, s, cfg = self.docs, self.ctl, self.state, self.cfg
        spec_dir, main, _ = vf.spec_of(read_json(d.path(pk.PLAN_FILE)) or {}, d)
        previous = max(self.run_dir.glob("replans/*/docs"), key=lambda p: p.stat().st_mtime, default="(none)")
        return dict(
            run_id=self.run_id, run_dir=self.run_dir, worktree=self.worktree, task_md=self.run_dir / "task.md",
            docs_dir=d.dir, docs_rel=d.rel, design_md=d.path(vf.DESIGN_MD), design_json=d.path(pk.DESIGN_FILE),
            plan_json=d.path(pk.PLAN_FILE), plan_md=d.path(vf.PLAN_MD), lock_json=d.path(pk.LOCK_FILE),
            spec_dir=spec_dir, spec_main=main, design_feedback=d.path(FEEDBACK), sf=sf_command(), os_info=OS_INFO,
            mode="revise" if c["rev"] else "replan" if c["replans"] else "new", previous=previous,
            revision=c["rev"], replan=c["replans"], max_replans=cfg["loop"]["max_replans"],
            code_tries=cfg["loop"]["tries"]["code"], history=self.history,
            evidence_kinds=", ".join(sorted(pk.EVIDENCE_KINDS)), categories=", ".join(sorted(pk.ASSUMPTION_CATEGORIES)),
            require_theorem_for=", ".join(cfg["validation"]["require_theorem_for"]),
            allow_trusted=cfg["validation"]["allow_trusted_assumptions"],
            guards=", ".join(s["validated_evidence"]) or "(none)", change_request=s["change_request"],
            base_sha=s["round_base"], vault=self.vault, skills_home=self.home / "skills",
            lessons=memory.lessons(self.vault), lessons_limit=memory.LESSONS_LIMIT, **extra)

    def brief(self, name: str, template: str, **extra: Any) -> Path:
        return write_text(self.run_dir / "briefs" / f"{name}.md", memory.render(template, **self.vars(**extra)))

    def call(self, phase: str, att: str, prompt: str, *, session: str | None = None, deny: list[str] | tuple = (),
             cwd: Path | None = None) -> AgentResult:
        log_path = self.run_dir / "logs" / f"{len(self.state['attempts']) + 1:02d}-{phase}-{att}.jsonl"
        res = self.runner.run(prompt, cwd=cwd or self.worktree, log_path=log_path, session=session, deny=deny,
                              env_extra={"FACTORY_HOME": str(self.home), "FACTORY_RUN_ID": self.run_id},
                              label=f"{phase} {att}", metrics_context={**self.metrics_context(phase), "attempt": att},
                              **self.cfg["phases"][phase])
        self.ledger.record_agent_result(res, self.run_id, phase)
        self.state["attempts"].append({
            "phase": phase, "attempt": att, "session_id": res.session_id, "resumed": bool(session),
            "exit_code": res.exit_code, "timed_out": res.timed_out, "duration": round(res.duration, 1),
            "skills": res.skill_names, "success": None, "log": str(res.log_path), "ts": now_iso()})
        log(f"{phase} {att}: copilot exited with {res.exit_code} after {res.duration:.0f}s")
        self.save()
        return res

    def agent(self, phase: str, att: str, prompt: str, *, session: str | None = None,
              deny: list[str] | tuple = ()) -> AgentResult:
        """An agent call that ends with the agent's retrospective (memory), in the same call."""
        retro = memory.retro_request(run_id=self.run_id, phase=phase, attempt=att, run_dir=self.run_dir,
                                     memory_dir=self.memory_dir)
        return self.call(phase, att, f"{prompt} {retro}", session=session, deny=deny)

    @observed()
    def agent_stage(self) -> str:
        """design / verify / code: brief -> agent -> factory check (`check_<stage>`)."""
        c, stage, att = self.ctl, self.ctl["stage"], self.label()
        brief = self.run_dir / "briefs" / f"{stage}-r{c['rev']}p{c['replans']}.md"
        if c["iter"]:  # the check failed: the same session continues with the factory's report
            session, prompt = self.state["session"], FIX.format(
                n=c["iter"] + 1, tries=self.cfg["loop"]["tries"][stage], report=self.state["report"], brief=brief)
        else:
            write_text(brief, memory.render(f"{stage}.md", **self.vars()))
            session, prompt = None, BRIEF.format(phase=stage, run_id=self.run_id, brief=brief)
        res = self.agent(stage, att, prompt, session=session, deny=[f"write({p})" for p in self.read_only(stage)])
        self.state["session"] = res.session_id
        return self.done(res, *getattr(self, f"check_{stage}")())

    def read_only(self, stage: str) -> list[str]:
        """Advisory edit rules: shell writes bypass them, so validation restores frozen files from the lock."""
        d = self.docs
        return {"design": lambda: [],
                "verify": lambda: [d.relpath(vf.DESIGN_MD), d.relpath(pk.DESIGN_FILE)],
                "code": lambda: [f"{d.rel}/**", *(f for f in sorted(self.lock()["files"])
                                                   if not f.startswith(d.rel + "/"))]}[stage]()

    def done(self, res: AgentResult, outcome: str, reason: str, report: str | None = None) -> str:
        """Record the factory-checked outcome of the last agent call and collect its retrospective."""
        a, ok = self.state["attempts"][-1], outcome == "ok"
        a.update(success=ok, detail=reason[:300])
        self.state.update(reason=reason, report=report)
        self.ledger.record_outcome(res.session_id, self.run_id, a["phase"], a["attempt"], ok, reason[:2000])
        causes = []
        if not ok:
            causes = (["assumption_falsified"] if outcome == "redesign" else
                      ["design_check"] if a["phase"] == "design" else
                      ["plan_check"] if a["phase"] == "verify" else ["evidence_failed"])
        if res.timed_out:
            causes.append("timeout")
        elif not res.ok:
            causes.append("agent_exit")
        metrics.finish_result(self.home, res, {"outcome": outcome, "causes": causes,
                                               "report_path": report, "detail": reason[:2000]})
        shared = self.metrics.start({
            **self.metrics_context("retro"), "step": "retrospective", "parent_id": res.operation_id,
            "shared_cost_owner": res.operation_id, "duration_basis": "shared_phase"})
        try:
            self.ledger.record_feedback(memory.collect_retro(
                run_id=self.run_id, phase=a["phase"], attempt=a["attempt"], memory_dir=self.memory_dir,
                result=res, outcome=f"{outcome.upper()}: {reason[:500]}"))
        except Exception as exc:  # memory upkeep never breaks the loop, but stays visible
            self.metrics.finish(shared, {"outcome": "fail", "causes": ["maintenance_error"]})
            self.maintenance_error(f"retrospective {a['phase']} {a['attempt']}", exc)
        else:
            self.metrics.finish(shared, {"outcome": "ok"})
        log(f"{a['phase']} {a['attempt']}: {outcome}: {reason[:300]}")
        self.save()
        return outcome

    def maintenance_error(self, what: str, error: BaseException) -> None:
        msg = f"{what}: {type(error).__name__}: {error}"[:500]
        log(f"WARNING {msg}")
        self.state["maintenance_errors"].append({"ts": now_iso(), "error": msg})
        self.event("maintenance_error", error=msg)

    # ================================================================== checks (the factory's, not the agent's)
    @observed("design", "design_check")
    def check_design(self) -> tuple[str, str, str | None]:
        d = self.docs
        design = read_json(d.path(pk.DESIGN_FILE))
        errors = pk.design_errors(design) + ([] if d.path(vf.DESIGN_MD).is_file() else
                                             [f"{d.relpath(vf.DESIGN_MD)} is missing"])
        if errors:
            return "fail", "design check: " + "; ".join(errors[:5]), self.report(
                "design-check", "# Design check failed\n\n" + "\n".join(f"- {e}" for e in errors) + "\n")
        self.git.commit_all(f"factory: design ({self.label()})\n\n{design.get('title', '')}")
        return "ok", f"design written: {({k: len(pk.ids(design, k)) for k in KINDS})}", None

    def check_verify(self) -> tuple[str, str, str | None]:
        d = self.docs
        if d.path(FEEDBACK).exists():  # the verifier rejects the design
            rpt = self.report("design-feedback", read_text(d.path(FEEDBACK)))
            d.path(FEEDBACK).unlink()
            return "redesign", "the verifier found the design unverifiable (see the report for its reasons)", rpt
        with self.metrics.span({**self.metrics_context("verify"), "step": "plan_check"}) as (_, result):
            pc = vf.check_plan(d, self.cfg)
            result.update(outcome="ok" if pc["ok"] else "fail", causes=[] if pc["ok"] else ["plan_check"])
        if not pc["ok"]:
            return "fail", "the verification plan check failed", self.report("plan-check", vf.format_check(pc))
        log("plan check passed (Lean kernel + plan rules); freezing and running the baseline")
        errors, falsified, rpt = self.freeze_and_baseline(pc)
        if falsified:
            return "redesign", f"baseline falsified assumption(s) {', '.join(falsified)} before any code", rpt
        if errors:
            return "fail", f"baseline: {len(errors)} evidence check(s) did not behave as planned", rpt
        return "ok", f"plan frozen at {self.state['freeze_commit'][:10]}; baseline behaved as planned", None

    def check_code(self) -> tuple[str, str, str | None]:
        self.git.commit_all(f"factory: implementation ({self.label()})")
        vr = self.validate(f"code-{self.label()}")
        ok, total = vf.counts(vr)
        if vr["passed"]:
            return "ok", f"validation passed: Lean ok, {ok}/{total} evidence checks", None
        rpt = self.report("failure", vf.failure_report(*vf.load(self.docs), vr))
        if vr["falsified"]:
            return "redesign", f"validation falsified assumption(s) {', '.join(vr['falsified'])}", rpt
        return "fail", f"validation failed: Lean {'ok' if vr['lean']['ok'] else 'FAILED'}, {ok}/{total} evidence", rpt

    @observed("verify", "baseline")
    def freeze_and_baseline(self, pc: dict) -> tuple[list[str], list[str], str]:
        d, att = self.docs, self.label()
        design, plan = vf.load(d)
        lock = vf.freeze(plan, d, pc["lean"]["version"])
        planned = pk.evaluate(design, plan, pc["analysis"], None, pc["lean"]["ok"])
        write_text(d.path(vf.PLAN_MD), vf.review(d, pc, planned))
        lock["freeze_commit"] = self.git.commit_all(f"factory: freeze design + verification plan ({att})") or self.git.head()
        results = vf.run_evidence(plan, d, self.cfg, self.run_dir / "sandbox", echo=lambda m: log("  baseline " + m))
        self.git.discard_changes()
        guards = self.state["validated_evidence"] if self.ctl["rev"] else []
        verdicts, errors, falsified = vf.baseline(design, plan, results, guards)
        write_json(d.path(pk.LOCK_FILE), lock)
        write_json(d.path(vf.BASELINE_FILE), verdicts)
        self.git.commit_all(f"factory: verification lock + baseline ({att})")
        self.state["freeze_commit"] = lock["freeze_commit"]
        log(f"baseline: {len(errors)} error(s)")
        return errors, falsified, self.report("baseline", vf.baseline_report(plan, verdicts, errors, falsified))

    @observed("code", "validate")
    def validate(self, tag: str) -> dict:
        d, lock = self.docs, self.lock()
        tampered = pk.check_lock(lock, self.worktree)
        if tampered:  # file-edit deny rules do not cover shell writes; restoring is the real guarantee
            log(f"frozen files were modified and are restored from the freeze commit: {', '.join(tampered)}")
            self.git.restore_files(lock["freeze_commit"], tampered)
            self.git.commit_all("factory: restore frozen verification files")
        log("validating: lock, Lean kernel check, evidence")
        vr = vf.validate(d, lock, self.cfg, self.run_dir / "sandbox", echo=lambda m: log("  " + m))
        vr.update(restored=tampered, commit=self.git.head())
        self.git.discard_changes()
        ok, total = vf.counts(vr)
        self.state["validation"] = {"tag": tag, "passed": vr["passed"], "passed_count": ok, "total": total,
                                    "verdict": vr["status"]["verdict"], "commit": vr["commit"],
                                    "lean_ok": vr["lean"]["ok"], "ts": now_iso()}
        write_json(self.run_dir / "validation" / f"{tag}.json", {**self.state["validation"], **{
            k: vr[k] for k in ("status", "plan_errors", "restored", "tampered", "falsified", "results")}})
        self.last_vr = vr
        self.save()
        log(f"validation {'PASSED' if vr['passed'] else 'FAILED'}: {ok}/{total} evidence, verdict {vr['status']['verdict']}")
        return vr

    # ================================================================== proof + publish
    def prove(self) -> tuple[dict, str]:
        """proof.json + the review (proof.md) for the current commit (re-validating if the code changed)."""
        d, lock = self.docs, self.lock()
        vr = self.last_vr if self.last_vr and self.last_vr["commit"] == self.git.head() else self.validate("final")
        design, plan = vf.load(d)
        meta = {"run_id": self.run_id, "title": design.get("title") or self.state["task"]["title"],
                "commit": vr["commit"], "base_commit": self.state["round_base"], "revision": self.ctl["rev"],
                "replans": self.state["replans_total"], "restored": vr["restored"]}
        base = read_json(d.path(vf.BASELINE_FILE))
        write_json(d.path(pk.PROOF_JSON), vf.build_proof(meta, vr, base, lock))
        review = vf.review(d, vr, vr["status"], vr["results"], base, rev=self.ctl["rev"],
                           diff=self.git.numstat(self.state["base_sha"], "HEAD", vf.DIR))
        write_text(d.path(vf.PROOF_MD), review)
        self.git.commit_all(f"factory: verification proof ({self.label()}, verdict {vr['status']['verdict']})")
        if vr["passed"]:
            self.state["validated_evidence"] = sorted(k for k, r in vr["results"].items() if r["passed"])
        self.save()
        return vr, review

    @observed("publish")
    def publish(self) -> str:
        vr, review = self.prove()
        passed = self.ctl["verified"] and vr["passed"]
        self.state["status"] = "verified" if passed else "failed"
        self.publish_branch()
        {"local": self.keep_local, "new": self.open_pr, "ours": self.update_pr}[self.state["pr_mode"]](passed, review)
        if self.ctl["rev"]:  # a revision round ends here: tell the reviewers what happened
            v = self.state["validation"]
            self.comment(f"✅ Addressed in `{self.state['published'][:10]}` (revision {self.ctl['rev']}); "
                         f"{v['passed_count']}/{v['total']} checks pass. The description shows the updated design and proof.")
        self.event("published", mode=self.state["pr_mode"], url=self.state["pr"]["url"], passed=passed)
        return "ok"

    def publish_branch(self) -> None:
        """The result branch holds only the change: the tests (frozen before the code existed), then the code. The
        factory's artifacts (.factory/) stay in the worktree's history; reviewers get them in the PR description."""
        s, v = self.state, self.state["validation"]
        title = s["task"]["title"] + (f" (revision {self.ctl['rev']})" if self.ctl["rev"] else "")
        tests = self.git.commit_tree(s["freeze_commit"], s["published"] or s["base_sha"], f"{title}: tests\n\n"
                                     "Written from the design and frozen before the implementation existed.", vf.DIR)
        s["published"] = self.git.commit_tree("HEAD", tests, f"{title}\n\n{v['passed_count']}/{v['total']} "
                                              "verification checks pass.", vf.DIR)
        self.git.set_branch(s["branch"], s["published"])

    def keep_local(self, passed: bool, review: str) -> None:
        log(f"not publishing: the result is branch {self.state['branch']}; the review is {self.docs.path(vf.PROOF_MD)}")

    def open_pr(self, passed: bool, review: str) -> None:
        s = self.state
        self.git.push(s["remote"], s["branch"])
        slug = self.gh.repo_slug()
        data = self.gh.create_pr(slug, s["branch"], s["base_branch"], self.pr_title(passed),
                                 self.pr_body(passed, review), not passed or self.cfg["publish"]["draft"])
        s.update(pr_mode="ours", pr={"slug": slug, "number": data["number"], "url": data["html_url"],
                                     "author": data["user"]["login"]})
        log(f"PR: {data['html_url']}")
        src = s["task"]["source"]
        if src["type"] in ("issue", "pr"):
            self.gh.comment(src["slug"], src["number"], f"The software factory opened {data['html_url']} for this.")

    def update_pr(self, passed: bool, review: str) -> None:
        pr = self.state["pr"]
        self.git.push(self.state["remote"], self.state["branch"])
        self.gh.update_pr(pr["slug"], pr["number"], self.pr_title(passed), self.pr_body(passed, review))
        log(f"PR updated: {pr['url']}")

    def comment(self, body: str) -> None:
        self.gh.comment(self.state["pr"]["slug"], self.state["pr"]["number"], body)

    def pr_title(self, passed: bool) -> str:
        return (self.state["task"]["title"] if passed else f"[unverified] {self.state['task']['title']}")[:240]

    def pr_body(self, passed: bool, review: str) -> str:
        failed = [] if passed else [f"> ❌ **Not verified:** {self.state['failure_reason'] or 'see below'}", ""]
        return "\n".join([MARKER, *failed, vf.clip(review.strip(), BODY_LIMIT - 1000), "",
                          "_Comment to request changes: the factory updates the design, re-verifies and replies here._"])

    # ================================================================== watch the PR
    @observed("watch", "watch")
    def watch(self) -> str:
        """Poll until the PR closes or the time budget ends; feedback that needs a change starts a revision round."""
        pr, wcfg, w = self.state["pr"], self.cfg["watch"], self.state["watch"]
        me = self.gh.current_user()
        w.setdefault("started", now_iso())
        deadline = (dt.datetime.fromisoformat(w["started"].replace("Z", "+00:00"))
                    + dt.timedelta(hours=wcfg["timeout_hours"]))
        log(f"watching {pr['url']} every {wcfg['interval_sec']}s until {deadline:%Y-%m-%d %H:%M} UTC. "
            f"Ctrl+C stops; resume with: sf watch {self.run_id}")
        while dt.datetime.now(dt.timezone.utc) < deadline:
            info = self.gh.pr(pr["slug"], pr["number"])
            if info["state"] == "closed":
                w["ended"] = "merged" if info.get("merged") else "closed"
                return "ok"
            seen = set(self.state["feedback_seen"])
            fresh = [c for c in self.gh.pr_feedback(pr["slug"], pr["number"]) if feedback_key(c) not in seen]
            new = [c for c in fresh if is_allowed(c, wcfg, me, pr["author"])]
            self.state["feedback_seen"] = sorted(seen | {feedback_key(c) for c in fresh if c not in new})
            w["last_poll"] = now_iso()
            self.save()
            if new and self.triage(new):
                return "feedback"
            self.sleep(wcfg["interval_sec"])
        w["ended"] = "timeout"
        return "ok"

    @observed("respond", "triage")
    def triage(self, items: list[dict]) -> bool:
        """The responder answers every comment; a change request becomes the next revision round."""
        k = sum(a["phase"] == "respond" for a in self.state["attempts"]) + 1
        fb_dir = self.run_dir / "feedback"
        log(f"{len(items)} new feedback item(s) on the PR")
        feedback = write_text(fb_dir / f"round-{k}.md", f"# Review feedback {k}\n\n{format_feedback(items)}")
        out = fb_dir / f"triage-{k}.json"
        brief = self.brief(f"respond-{k}", "respond.md", feedback=feedback, triage_json=out, pr_url=self.state["pr"]["url"])
        res = self.agent("respond", f"w{k}", BRIEF.format(phase="respond", run_id=self.run_id, brief=brief))
        self.git.discard_changes()  # the responder only triages; stray edits never reach the PR
        t = read_json(out) or extract_json(res.final_message) or {}
        change = bool(t.get("needs_change"))
        self.state["feedback_seen"] = sorted(set(self.state["feedback_seen"]) | {feedback_key(c) for c in items})
        self.post_replies(items, [r for r in t.get("replies") or [] if isinstance(r, dict) and r.get("body")])
        if change:
            summary = str(t.get("change_summary") or "(none)")
            req = write_text(fb_dir / f"change-{k}.md", "\n".join([
                f"# Change request (PR review, revision {self.ctl['rev'] + 1})", "", "## Summary from triage", "",
                summary, "", "## Original feedback", "", format_feedback(items)]))
            self.state.update(round_base=self.git.head(), change_request=str(req))
        self.done(res, "ok" if t else "fail", "change requested" if change else "answered without code changes")
        return change

    def post_replies(self, items: list[dict], replies: list[dict]) -> None:
        pr, by_id = self.state["pr"], {str(c["id"]): c for c in items}
        for r in replies:
            c, body = by_id.get(str(r.get("comment_id"))), str(r["body"]).strip()
            if c and c["kind"] == "review_comment":
                self.gh.reply_review_comment(pr["slug"], pr["number"], int(c["id"]), body)
            else:
                quote = f"> @{c['author']}: {(c['body'].strip().splitlines() or [''])[0][:200]}\n\n" if c else ""
                self.comment(quote + body)

    # ================================================================== knowledge + skills
    @observed("wrapup")
    def wrapup(self) -> str:
        for name, step in (("librarian", self.librarian), ("skills maintenance", self.skills_maintenance)):
            try:
                step()
            except Exception as exc:  # knowledge upkeep never fails a finished run, but stays visible
                self.maintenance_error(name, exc)
        self.state["finished"] = now_iso()
        memory.write_run_note(self.vault, self.state)
        log(f"run {self.run_id} finished: {self.state['status']}, "
            f"{len(self.state['maintenance_errors'])} memory/skills error(s) (see `sf status {self.run_id}`)")
        return "ok"

    @observed("librarian")
    def librarian(self) -> None:
        inputs = memory.librarian_inputs(self.home / "memory", self.run_id, self.run_dir)
        cat = skills.catalog(self.home)
        listing = "\n".join(f"- `{n}` ({i.origin}): {i.description}" for n, i in sorted(cat.items())) or "- (none)"
        summary = {k: self.state[k] for k in ("run_id", "status", "task", "ctl", "replans_total", "validation",
                                              "failure_reason", "pr", "repo")}
        brief = self.brief("librarian", "librarian.md", inputs=inputs, catalog=listing,
                           run_summary=json.dumps(summary, indent=2, default=str)[:6000])
        att = f"r{self.ctl['rev']}"
        res = self.call("librarian", att, BRIEF.format(phase="librarian", run_id=self.run_id, brief=brief),
                        cwd=self.home)
        with self.metrics.span({**self.metrics_context("librarian"), "step": "vault_check",
                                "parent_id": res.operation_id}) as (_, result):
            errors = memory.vault_errors(self.vault)
            result.update(outcome="fail" if errors else "ok", causes=["maintenance_error"] if errors else [])
        metrics.finish_result(self.home, res, {"outcome": "ok" if res.ok and not errors else "fail",
                                               "causes": ["maintenance_error"] if errors else
                                               [] if res.ok else ["agent_exit"], "detail": errors})
        if errors and res.ok:  # like an overflowing memory write: the agent makes room itself, once
            res = self.call("librarian", att, VAULT_FIX.format(errors=errors, brief=brief), session=res.session_id,
                            cwd=self.home)
            with self.metrics.span({**self.metrics_context("librarian"), "step": "vault_check",
                                    "parent_id": res.operation_id}) as (_, result):
                errors = memory.vault_errors(self.vault)
                result.update(outcome="fail" if errors else "ok", causes=["maintenance_error"] if errors else [])
            metrics.finish_result(self.home, res, {"outcome": "ok" if res.ok and not errors else "fail",
                                                   "causes": ["maintenance_error"] if errors else
                                                   [] if res.ok else ["agent_exit"], "detail": errors})
        self.ledger.record_outcome(res.session_id, self.run_id, "librarian", att, res.ok and not errors,
                                   errors or f"exit {res.exit_code}")
        skills.ensure_meta(skills.catalog(self.home))
        for name, info in skills.catalog(self.home).items():
            if info.origin == "generated":
                self.metrics.start({**self.metrics_context("skill_generation"), "step": "skill_generation",
                                    "skill": name, "version": info.meta.get("version"), "parent_id": res.operation_id,
                                    "shared_cost_owner": res.operation_id, "duration_basis": "shared_maintenance",
                                    "outcome": "ok"})
        self.metrics.start({**self.metrics_context("librarian"), "step": "lessons", "parent_id": res.operation_id,
                            "shared_cost_owner": res.operation_id, "duration_basis": "shared_maintenance",
                            "outcome": "ok" if res.ok and not errors else "fail"})
        if not res.ok or errors:
            raise FactoryError(errors or f"the librarian agent exited with code {res.exit_code}")

    @observed("skills")
    def skills_maintenance(self) -> None:
        scfg = self.cfg["skills"]
        with self.metrics.span({**self.metrics_context("scan"), "step": "scan"}):
            stats = skills.scan_sessions(self.ledger)
        log(f"skills: scanned {stats['scanned']}/{stats['sessions']} Copilot sessions, "
            f"{stats['invocations']} new invocations")
        cat = skills.catalog(self.home)
        skills.ensure_meta(cat)
        skills.run_evals(self.runner, self.ledger, cat, self.home,
                         skills.needs_eval(self.ledger, cat)[: scfg["max_evals_per_run"]],
                         metrics_context=self.metrics_context("eval"))
        with self.metrics.span({**self.metrics_context("grade"), "step": "grade"}):
            grades = skills.grade_all(self.ledger, cat, scfg)
        skills.write_report(self.vault, grades)
        self.state["skill_actions"] = skills.curate(self.runner, self.ledger, cat, grades, self.home, self.cfg,
                                                    self.run_dir, metrics_context=self.metrics_context("curate"))


def summarize(s: dict) -> str:
    v, c = s["validation"] or {"passed_count": "-", "total": "-"}, s["ctl"]
    return (f"{s['run_id']}  stage={c['stage']}  status={s['status']}  rev={c['rev']}  replans={s['replans_total']}  "
            f"validation={v['passed_count']}/{v['total']}  pr={s['pr']['url'] or '-'}  "
            f"maintenance_errors={len(s['maintenance_errors'])}")
