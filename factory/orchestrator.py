"""Thin declarative stage engine driven by `factory.json` and proved by `verification/spec/Factory.lean`."""
from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path

from . import control, ui
from .config import FACTORY_ROOT, TEMPLATES_DIR, apply_env, factory_home, seed_skills_dir
from .copilot import AgentResult, run_agent
from .guardrails import GuardrailContext, GuardrailResult, evidence_digest, evidence_lines, render_pr_body, run_guardrails
from .skills import catalog_text
from .util import (
    append_jsonl, extract_json, log, new_run_id, now_iso, read_json, read_text,
    render, write_json, write_text,
)
from .vcs import Git, GitHub, Task, acquire_repo, fence_untrusted, load_task


def _limits(cfg: dict) -> dict:
    lim = cfg["limits"]
    return {
        "tries": {k: int(v) for k, v in lim["tries"].items()},
        "max_review_loops": int(lim["max_review_loops"]),
        "max_replans": int(lim["max_replans"]),
        "max_rounds": int(lim["max_rounds"]),
    }


def _apply_delta(path: Path, add: object, remove: object, max_chars: int) -> bool:
    """Apply line-level add/remove deltas to a bounded markdown bullet file."""
    norm = lambda v: [v] if isinstance(v, str) else (v if isinstance(v, list) else [])
    old = [ln.strip() for ln in (read_text(path, "") or "").splitlines() if ln.strip()]
    drops = [r.strip().lower() for r in norm(remove) if isinstance(r, str) and r.strip()]
    kept = {ln.lower(): ln for ln in old if not any(d in ln.lower() for d in drops)}
    for r in norm(add):
        if isinstance(r, str) and (s := " ".join(r.split())):
            ln = s if s.startswith("- ") else f"- {s}"
            kept.setdefault(ln.lower(), ln)
    if list(kept.values()) == old:
        return False
    out = ""
    for ln in kept.values():
        if len(out) + len(ln) + 1 > max_chars:
            out = out or (ln[: max(0, max_chars - 1)].rstrip() + "\n")
            break
        out += ln + "\n"
    write_text(path, out)
    return True


def _record_feedback(repo_dir: Path, header: str, results: list[GuardrailResult], extra: str = "") -> None:
    lines = [f"# {header}", ""]
    extras = [extra.strip()] if extra.strip() else []
    for r in results:
        lines.append(f"- **{'PASS' if r.ok else 'FAIL'}** `{r.name}`: {r.summary}")
        if isinstance(r.details, dict) and r.details.get("feedback_extra"):
            extras.append(str(r.details["feedback_extra"]).strip())
    if extras:
        lines += ["", "\n\n".join(extras)]
    write_text(repo_dir / ".factory/feedback.md", "\n".join(lines).strip() + "\n")


class Factory:
    def __init__(self, cfg: dict, repo_dir: Path, task: Task, *, run_id: str | None = None,
                 state: dict | None = None, no_push: bool = False, no_watch: bool = False):
        self.cfg = cfg
        apply_env(cfg)
        self.repo_dir = Path(repo_dir).resolve()
        self.task = task
        self.no_push = no_push
        self.no_watch = no_watch
        self.home = factory_home(cfg)
        self.run_id = run_id or new_run_id(task.title)
        self.run_dir = self.home / "runs" / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.git = Git(self.repo_dir, cfg["publish"]["exclude_from_commit"])
        self.deadline = time.monotonic() + float(cfg["limits"]["session_timeout_min"]) * 60.0
        if state is None:
            shutil.rmtree(self.repo_dir / ".factory", ignore_errors=True)
        self.state = state or self._init_state()
        self._save()

    def _init_state(self) -> dict:
        upstream_exists = bool(self.git.remote_repo("upstream"))
        base_remote = "upstream" if upstream_exists else self.cfg["publish"]["remote"]
        base = self.cfg["publish"]["base"] or self.git.default_branch(base_remote)
        branch = f"{self.cfg['publish']['branch_prefix']}{self.run_id}"
        start_ref = f"upstream/{base}" if upstream_exists else None
        self.git.ensure_branch(branch, base=start_ref)
        base_sha = self.git.head()
        return {
            "run_id": self.run_id, "created_at": now_iso(), "status": "running",
            "repo_dir": str(self.repo_dir), "repo": self.task.repo or self.cfg["publish"]["repo"] or self.git.remote_repo(self.cfg["publish"]["remote"]),
            "base": base, "base_sha": base_sha, "branch": branch,
            "task": {"title": self.task.title, "goal": self.task.goal, "source": self.task.source,
                     "repo": self.task.repo, "issue_number": self.task.issue_number, "issue_url": self.task.issue_url},
            "ctl": control.start(), "pr": None, "seen_comments": [], "history": [],
        }

    def _save(self) -> None:
        self.state["updated_at"] = now_iso()
        write_json(self.run_dir / "state.json", self.state)

    def _remaining_sec(self) -> float:
        return self.deadline - time.monotonic()

    def _memory_paths(self) -> tuple[Path, Path, Path]:
        mcfg = self.cfg["memory"]
        root = Path(mcfg["dir"]) if mcfg["dir"] else self.home / "memory"
        raw_slug = (self.state.get("repo") or self.repo_dir.name).replace("/", "__")
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_slug).strip("_") or "repo"
        return root, root / "Lessons.md", root / "repos" / f"{slug}.md"

    def _load_lessons(self) -> tuple[str, str, str]:
        mcfg = self.cfg["memory"]
        _, gpath, rpath = self._memory_paths()
        gtxt = (read_text(gpath, "") or "")[: int(mcfg["max_chars"])].strip()
        rtxt = (read_text(rpath, "") or "")[: int(mcfg["max_repo_chars"])].strip()
        parts = [p for p in (f"### Global\n{gtxt}" if gtxt else "", f"### Repo\n{rtxt}" if rtxt else "") if p]
        return gtxt, rtxt, ("\n\n".join(parts) if parts else "(none yet)")

    def _brief_vars(self, stage: str, needed: set[str] | None = None) -> dict[str, str]:
        fdir, base = self.repo_dir / ".factory", self.state["base_sha"]
        def _feedback() -> str:
            fb, notes = (read_text(fdir / "feedback.md", "") or "").strip(), list(self.state.get("notes") or [])[-8:]
            if notes and (fb or self.state["ctl"]["iter"] > 0 or self.state["ctl"]["replans"] > 0):
                fb = "\n\n".join(p for p in (fb, "### Prior attempts\n" + "\n".join(f"- {n}" for n in notes)) if p)
            return fb or "(none)"
        builders = {
            "stage": lambda: stage,
            "goal": lambda: self.task.goal,
            "design": lambda: read_text(fdir / "design.md", "(not written yet)") or "(not written yet)",
            "plan": lambda: read_text(fdir / "plan.json", "(not written yet)") or "(not written yet)",
            "evidence": lambda: evidence_digest(fdir / "state/evidence.json"),
            "swarm": lambda: read_text(fdir / "swarm.md", "(not run yet)") or "(not run yet)",
            "review": lambda: read_text(fdir / "review.json", "(not run yet)") or "(not run yet)",
            "feedback": _feedback,
            "skills": lambda: catalog_text(seed_skills_dir(FACTORY_ROOT), self.repo_dir / ".github" / "skills"),
            "lessons": lambda: self._load_lessons()[2],
            "changed_files": lambda: "\n".join(f"- {f}" for f in self.git.changed_files(base)) or "(none yet)",
            "diff_stat": lambda: self.git.diff_stat(base) or "(no diff)",
            "diff": lambda: self.git.diff_text(base) or "(no diff)",
        }
        return {k: fn() for k, fn in builders.items() if needed is None or k in needed}

    def _note_attempt(self, label: str, outcome: str, detail: str = "") -> None:
        line = " ".join((detail or "").split())[:160]
        self.state["notes"] = (list(self.state.get("notes") or []) + [f"{label} ({outcome})" + (f": {line}" if line else "")])[-12:]

    def _run_agent_spec(self, label: str, spec: dict, extra_vars: dict[str, str] | None = None) -> tuple[AgentResult | None, bool]:
        rem = self._remaining_sec()
        if rem <= 0:
            return None, True
        timeout = min(float(spec.get("timeout_min", self.cfg["copilot"]["phase_timeout_min"])) * 60.0, rem)
        tpl = TEMPLATES_DIR / spec["brief"]
        needed = set(re.findall(r"\$([a-zA-Z_][a-zA-Z0-9_]*)", read_text(tpl, "") or ""))
        bvars = {**self._brief_vars(label, needed), **(extra_vars or {})}
        prompt = render(tpl, **bvars)
        ev_path = self.run_dir / f"{label}-{len(self.state['history'])}.jsonl"
        res = run_agent(prompt, self.cfg, self.repo_dir, agent=spec.get("agent"), model=spec.get("model"),
                        reasoning_effort=spec.get("reasoning_effort"), timeout_sec=timeout, events_path=ev_path,
                        extra_dirs=[FACTORY_ROOT] if FACTORY_ROOT != self.repo_dir else None, stage_label=label,
                        heartbeat_sec=float(self.cfg["ui"]["heartbeat_min"]) * 60.0,
                        remaining_fn=self._remaining_sec)
        if res.cheat_hits:
            log(f"Anti-cheat violation in {label}: {'; '.join(res.cheat_hits)}", level="error")
            self.state.setdefault("cheat_violations", []).append({"stage": label, "hits": res.cheat_hits})
        return res, (res.timed_out or self._remaining_sec() <= 0)

    def _done_stages(self) -> set[str]:
        return {h["stage"] for h in self.state["history"] if h.get("outcome") == "ok"}

    def _model_tag(self, spec: dict | None = None) -> str:
        cop = self.cfg["copilot"]
        model = (spec or {}).get("model") or cop.get("model") or "default"
        effort = (spec or {}).get("reasoning_effort") or cop.get("reasoning_effort")
        return f"{model} ({effort})" if effort else str(model)

    def _emit_stage_summary(self, label: str, outcome: str, last_msg: str = "",
                            results: list[GuardrailResult] | None = None) -> None:
        ucfg, arr, f = self.cfg["ui"], ui.glyph("→", "->"), self.repo_dir / ".factory"
        max_l, max_c, lines = int(ucfg["summary_max_lines"]), int(ucfg["summary_max_chars"]), []
        if label in ("design", "verify.swarm"):
            doc = "design.md" if label == "design" else "swarm.md"
            lines = ui.extract_md_summary(read_text(f / doc, "") or "", max_lines=max_l)
        elif label == "acceptance":
            plan = read_json(f / "plan.json", {}) or {}
            base = {r["id"]: r for r in (read_json(f / "state/baseline.json", {}) or {}).get("checks", [])}
            chks = plan.get("checks", [])
            lines = [f"[Plan Flow] {len(chks)} check(s) {arr} {len(plan.get('freeze_paths', []))} frozen"] + [
                f"- {c['id']} (baseline: {'PASS' if base.get(c['id'], {}).get('passed') else 'FAIL'}, expect {c.get('expect_baseline', 'fail')})"
                for c in chks]
        elif label == "code":
            stat = [ln.strip() for ln in self.git.diff_stat(self.state["base_sha"]).splitlines() if ln.strip()]
            msg = [f"- {ln.strip()}" for ln in (last_msg or "").splitlines() if ln.strip() and not ln.strip().startswith(("{", "```"))][:2]
            lines = (["[Changes]", *stat[: max(2, max_l - 4)]] if stat else []) + (["[Summary]", *msg] if msg else [])
        elif label == "verify.validate":
            if bad := [r for r in (results or []) if not r.ok and r.name != "commands"]:
                lines = ["[Gate Failed]"] + [f"- {r.name}: {r.summary}" for r in bad]
            elif rows := (read_json(f / "state/evidence.json", {}) or {}).get("checks", []):
                counts = [(sum(bool(r.get("passed")) for r in rows), "pass"),
                          (sum(not r.get("passed") and not r.get("skipped") for r in rows), "fail"),
                          (sum(bool(r.get("skipped")) for r in rows), "skip"),
                          (sum(bool(r.get("cached")) for r in rows), "cached")]
                stat = f" {ui.glyph('·', '|')} ".join(f"{n} {k}" for n, k in counts if n or k == "pass")
                tot = ui.fmt_dur(sum(float(r.get("duration_sec", 0)) for r in rows))
                lines = [f"[Validation Flow] fast {arr} full | {stat} ({tot})"] + evidence_lines(f / "state/evidence.json", fail_lines=1, with_logs=False)
        elif label == "verify.review" and (rev := read_json(f / "review.json", {}) or {}):
            lines = ([f"[Verdict] {rev.get('verdict', '?')} {arr} {rev.get('summary', '')}"]
                     + [f"- {k}: {v}" for k, v in (rev.get("checks") or {}).items()]
                     + [f"- CRITICAL {i.get('location', '')}: {i.get('detail', '')}" for i in (rev.get("critical") or [])[:4]])
        if lines:
            ui.stage_summary(f"{label} summary ({outcome})", lines, max_lines=max_l, max_chars=max_c)

    def _run_stage(self, stage: str) -> str:
        if self._remaining_sec() <= 0:
            return "timeout"
        spec = self.cfg["stages"][stage]
        if not spec.get("enabled", True):
            log(f"{stage}: disabled -- skipping")
            return "ok"
        if stage == "verify":
            return self._run_verify(spec)
        rem, sep = ui.fmt_dur(self._remaining_sec()), ui.glyph("·", "|")
        ui.stage_header(stage, done=self._done_stages(),
                        meta=f"{self._model_tag(spec)} {sep} iter {self.state['ctl']['iter']} {sep} {rem} left")
        res, timed_out = self._run_agent_spec(stage, spec)
        if timed_out:
            return "timeout"
        assert res is not None
        if not res.ok:
            write_text(self.repo_dir / ".factory/feedback.md", f"# {stage} agent failed (exit {res.exit_code})\n\n{res.stderr}\n")
            self._note_attempt(stage, "fail", f"agent exit {res.exit_code}: {res.stderr}")
            return "fail"
        ctx = GuardrailContext(self.repo_dir, self.git, self.state["base_sha"], self.cfg, stage,
                               remaining_fn=self._remaining_sec, last_message=res.last_message)
        outcome, results = run_guardrails(spec.get("guardrails", []), ctx)
        if outcome != "ok":
            _record_feedback(self.repo_dir, f"{stage} guardrails failed", results)
            self._note_attempt(stage, outcome, "; ".join(f"{r.name}: {r.summary}" for r in results if not r.ok))
        else:
            (self.repo_dir / ".factory/feedback.md").unlink(missing_ok=True)
            self._note_attempt(stage, "ok", (res.last_message or "").splitlines()[0] if res.last_message else "")
        final = "timeout" if self._remaining_sec() <= 0 else outcome
        self._emit_stage_summary(stage, final, res.last_message, results=results)
        return final

    def _run_verify(self, spec: dict) -> str:
        """Converged verify stage: deterministic validation -> adversarial swarm -> multi-aspect review."""
        sep = ui.glyph("·", "|")
        for step_cfg in spec.get("steps", []):
            name = step_cfg["name"]
            if not step_cfg.get("enabled", True):
                log(f"verify.{name}: disabled -- skipping")
                continue
            if self._remaining_sec() <= 0:
                return "timeout"
            tag = self._model_tag(step_cfg) if step_cfg.get("kind") == "agent" else "deterministic"
            ui.stage_header(f"verify.{name}", done=self._done_stages(),
                            meta=f"{tag} {sep} {ui.fmt_dur(self._remaining_sec())} left")
            last_msg = ""
            if step_cfg.get("kind") == "agent":
                snap = self.git.snapshot_worktree() if step_cfg.get("clean_worktree", False) else None
                try:
                    res, timed_out = self._run_agent_spec(f"verify-{name}", step_cfg)
                finally:
                    if snap is not None:
                        self.git.restore_worktree(snap)
                if timed_out:
                    return "timeout"
                assert res is not None
                last_msg = res.last_message
                if not res.ok:
                    write_text(self.repo_dir / ".factory/feedback.md", f"# verify.{name} failed (exit {res.exit_code})\n\n{res.stderr}\n")
                    return "fail"
            ctx = GuardrailContext(self.repo_dir, self.git, self.state["base_sha"], self.cfg, "verify",
                                   step=name, remaining_fn=self._remaining_sec, last_message=last_msg)
            outcome, results = run_guardrails(step_cfg.get("guardrails", []), ctx)
            final = "timeout" if self._remaining_sec() <= 0 else outcome
            self._emit_stage_summary(f"verify.{name}", final, last_msg, results=results)
            if outcome != "ok":
                if name != "review":  # review_verdict writes structured critical feedback itself
                    _record_feedback(self.repo_dir, f"verify.{name} failed", results)
                self._note_attempt(f"verify.{name}", outcome, "; ".join(f"{r.name}: {r.summary}" for r in results if not r.ok))
                return final
            # If swarm found critical issues and review step is disabled, surface critical directly
            if name == "swarm" and not any(s.get("name") == "review" and s.get("enabled", True) for s in spec.get("steps", [])):
                sdata = read_json(self.repo_dir / ".factory/state/swarm.json")
                if isinstance(sdata, dict) and str(sdata.get("verdict", "")).lower() == "critical":
                    write_text(self.repo_dir / ".factory/feedback.md", read_text(self.repo_dir / ".factory/swarm.md", "") or "")
                    self._note_attempt("verify.swarm", "critical", str(sdata.get("findings") or ""))
                    return "critical"
        (self.repo_dir / ".factory/feedback.md").unlink(missing_ok=True)
        self._note_attempt("verify", "ok", "all verification steps passed")
        return "ok"

    def _apply_effect(self, effect: str) -> None:
        if effect == "none":
            return
        log(f"Controller effect: {effect}", level="warning")
        arch = self.run_dir / f"archive-{len(self.state['history'])}"
        fdir = self.repo_dir / ".factory"
        if fdir.exists():
            shutil.copytree(
                fdir, arch, dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("scratch", "venv", ".venv", "node_modules", "__pycache__", "*cache*"),
            )
        if effect in ("replan", "abandon_revision"):
            self.git.reset_hard(self.state["base_sha"])
            for rel in ("plan.json", "swarm.md", "review.json"):
                (fdir / rel).unlink(missing_ok=True)
            for rel in ("state", "logs"):
                shutil.rmtree(fdir / rel, ignore_errors=True)
        if effect == "fail_run":
            self.state["status"] = "failed"

    def _publish(self) -> str:
        ctl = self.state["ctl"]
        verified = bool(ctl["verified"])
        changed = self.git.changed_files(self.state["base_sha"])
        sha = self.git.commit_all(f"factory: {self.task.title}")
        log(f"Published commit={sha or 'none'} verified={verified} files={len(changed)}", level="success" if verified else "warning")
        body = render_pr_body(self.task, self.repo_dir, verified=verified, changed_files=changed)
        write_text(self.run_dir / "pr_body.md", body)
        if not self.no_push and self.state.get("repo"):
            remote = self.cfg["publish"]["remote"]
            self.git.push(remote, self.state["branch"], force_with_lease=bool(ctl["rev"]))
            gh = GitHub(self.cfg["github"]["command"], repo=self.state["repo"], cwd=self.repo_dir)
            draft = bool(self.cfg["publish"]["draft"] or not verified)
            if self.state.get("pr"):
                gh.edit_pr(self.state["repo"], self.state["pr"]["number"], body=body)
            else:
                origin_repo = self.git.remote_repo(remote)
                head_ref = (
                    f"{origin_repo.split('/')[0]}:{self.state['branch']}"
                    if origin_repo and origin_repo.lower() != self.state["repo"].lower()
                    else self.state["branch"]
                )
                self.state["pr"] = gh.create_pr(repo=self.state["repo"], base=self.state["base"],
                                                head=head_ref, title=self.task.title,
                                                body=body, draft=draft)
                log(f"Opened PR: {self.state['pr']['url']}", level="success")
        if verified and self.state["status"] != "failed":
            self.state["status"] = "published"
        return "ok"

    def _watch(self) -> str:
        if self.no_watch or self.no_push or not self.state.get("pr") or not self.state.get("repo"):
            return "ok"
        wcfg = self.cfg["watch"]
        gh = GitHub(self.cfg["github"]["command"], repo=self.state["repo"], cwd=self.repo_dir)
        watch_end = min(self.deadline, time.monotonic() + float(wcfg["timeout_hours"]) * 3600.0)
        seen = set(self.state.get("seen_comments", []))
        allowed = set(wcfg["allowed_associations"])
        while time.monotonic() < watch_end:
            pr = gh.pr_view(self.state["repo"], self.state["pr"]["number"])
            if pr.get("state") in ("MERGED", "CLOSED"):
                return "ok"
            pr_author = (pr.get("author") or {}).get("login")
            fresh: list[dict] = []
            for item in (pr.get("comments") or []) + (pr.get("reviews") or []):
                cid = str(item.get("id") or f"{item.get('createdAt')}:{item.get('body', '')[:40]}")
                author = (item.get("author") or {}).get("login", "")
                assoc = item.get("authorAssociation", "")
                if cid in seen or not (item.get("body") or "").strip():
                    continue
                if not wcfg["respond_to_bots"] and author.endswith("[bot]"):
                    continue
                if assoc not in allowed and not (wcfg["allow_pr_author"] and author == pr_author):
                    continue
                fresh.append({"id": cid, "author": author, "body": item["body"]})
            if fresh:
                for c in fresh:
                    seen.add(c["id"])
                self.state["seen_comments"] = sorted(seen)
                self._save()
                fb = "\n\n".join(f"From @{c['author']}:\n{fence_untrusted(c['body'], 'pr-comment')}" for c in fresh)
                res, timed_out = self._run_agent_spec("respond", self.cfg["stages"]["respond"], {"pr_comments": fb})
                if timed_out:
                    return "timeout"
                triage = extract_json(res.last_message if res else "") or {}
                if triage.get("reply"):
                    gh.comment_pr(self.state["repo"], self.state["pr"]["number"], str(triage["reply"]))
                if triage.get("action") == "change":
                    write_text(self.repo_dir / ".factory/feedback.md", str(triage.get("summary") or fb))
                    return "feedback"
            sleep_s = min(float(wcfg["interval_sec"]), max(0.0, watch_end - time.monotonic()))
            if sleep_s <= 0:
                break
            time.sleep(sleep_s)
        return "timeout" if self._remaining_sec() <= 0 else "ok"

    def _learn(self) -> None:
        """Record deterministic run telemetry and apply optional LLM memory deltas without touching the repo."""
        mcfg = self.cfg["memory"]
        root, gpath, rpath = self._memory_paths()
        rows = (read_json(self.repo_dir / ".factory/state/evidence.json") or {}).get("checks", [])
        append_jsonl(root / "runs.jsonl", {
            "ts": now_iso(), "run_id": self.run_id, "repo": self.state.get("repo") or self.repo_dir.name,
            "status": self.state["status"], "verified": bool(self.state["ctl"]["verified"]),
            "retries": sum(1 for h in self.state["history"] if h["outcome"] != "ok"),
            "stages": [[h["stage"], h["outcome"]] for h in self.state["history"]],
            "failed_checks": [r["id"] for r in rows if isinstance(r, dict) and not r.get("passed") and not r.get("skipped")],
            "flaky_checks": [r["id"] for r in rows if isinstance(r, dict) and r.get("retried")],
        })
        spec = self.cfg["stages"]["learn"]
        if not spec.get("enabled", True) or self._remaining_sec() <= 0:
            return
        log(f"Running post-run learn ({self._model_tag(spec)})", level="stage")
        gtxt, rtxt, _ = self._load_lessons()
        snap = self.git.snapshot_worktree()
        try:
            res, timed_out = self._run_agent_spec("learn", spec, {
                "history": json.dumps(self.state["history"], indent=2),
                "global_lessons": gtxt or "(empty)", "repo_lessons": rtxt or "(empty)",
                "max_chars": str(int(mcfg["max_chars"])), "max_repo_chars": str(int(mcfg["max_repo_chars"])),
            })
            data = None if (timed_out or not res or not res.ok) else (
                read_json(self.repo_dir / ".factory/state/learn.json") or extract_json(res.last_message))
            if not isinstance(data, dict):
                return
            updated = {
                "global": _apply_delta(gpath, data.get("global_add"), data.get("global_remove"), int(mcfg["max_chars"])),
                "repo": _apply_delta(rpath, data.get("repo_add"), data.get("repo_remove"), int(mcfg["max_repo_chars"])),
            }
            if isinstance(data.get("harness_idea"), str) and data["harness_idea"].strip():
                updated["harness_idea"] = _apply_delta(root / "improvements.md", f"[{self.run_id}] {data['harness_idea']}", None, 8000)
            self.state["learned"] = updated
        except Exception as exc:
            log(f"learn hook skipped ({exc})", level="warning")
        finally:
            self.git.restore_worktree(snap)

    def run(self) -> dict:
        t0 = time.monotonic()
        lim = _limits(self.cfg)
        if self.no_watch:
            lim["max_rounds"] = 0
        sep, dash = ui.glyph("·", "|"), ui.glyph("—", "-")
        log_path = self.run_dir / "run.log"
        ui.set_log_file(log_path)
        try:
            ui.banner("Software Factory", [
                ("task", f"{self.task.source} {dash} {self.task.title}" if self.task.source != "inline" else self.task.title),
                ("repo", str(self.repo_dir)),
                ("branch", f"{self.state['branch']} (base: {self.state['base']}) {sep} timeout {ui.fmt_dur(self._remaining_sec())}"),
                ("model", f"{self._model_tag()} {sep} heartbeat {self.cfg['ui']['heartbeat_min']}m"),
                ("log", str(log_path)),
            ])
            while self.state["ctl"]["stage"] != "done":
                stage = self.state["ctl"]["stage"]
                if stage in ("design", "acceptance", "code", "verify"):
                    outcome = self._run_stage(stage)
                elif stage == "publish":
                    ui.stage_header("publish", done=self._done_stages())
                    outcome = self._publish()
                elif stage == "watch":
                    outcome = self._watch()
                else:
                    break
                nxt, effect = control.step(lim, self.state["ctl"], outcome)
                rec = {"ts": now_iso(), "stage": stage, "outcome": outcome, "next": nxt["stage"], "effect": effect}
                self.state["history"].append(rec)
                append_jsonl(self.run_dir / "events.jsonl", rec)
                self.state["ctl"] = nxt
                self._apply_effect(effect)
                self._save()
            if self.state["status"] == "running":
                self.state["status"] = "completed" if self.state["ctl"]["verified"] else "failed"
            self._learn()
            self._save()
            ok = bool(self.state["ctl"]["verified"])
            rows = [
                ("run_id", self.run_id),
                ("status", f"{self.state['status']} (verified={ok}) {sep} elapsed {ui.fmt_dur(time.monotonic() - t0)}"),
                ("branch", self.state["branch"]),
                ("log", str(log_path)),
            ]
            if self.state.get("pr"):
                rows.append(("pr", str(self.state["pr"].get("url") or "")))
            ui.banner("Run Complete" if ok else "Run Failed", rows)
            return self.state
        finally:
            ui.set_log_file(None)


def start_run(target: str, cfg: dict, *, repo_dir: Path | None = None,
              no_push: bool = False, no_watch: bool = False) -> dict:
    task = load_task(target, cfg, cwd=repo_dir)
    rdir = repo_dir.resolve() if repo_dir else (acquire_repo(task.repo, cfg) if task.repo else Path.cwd().resolve())
    return Factory(cfg, rdir, task, no_push=no_push, no_watch=no_watch).run()


def resume_run(run_id: str, cfg: dict, *, no_push: bool = False, no_watch: bool = False) -> dict:
    sfile = factory_home(cfg) / "runs" / run_id / "state.json"
    state = read_json(sfile)
    if not state:
        raise FileNotFoundError(f"run not found: {run_id}")
    state.setdefault("ctl", control.start()).setdefault("review_loops", 0)
    t = state["task"]
    task = Task(title=t["title"], goal=t["goal"], source=t["source"],
                repo=t.get("repo"), issue_number=t.get("issue_number"), issue_url=t.get("issue_url"))
    return Factory(cfg, Path(state["repo_dir"]), task, run_id=run_id, state=state,
                   no_push=no_push, no_watch=no_watch).run()
