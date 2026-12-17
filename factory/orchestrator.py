"""Thin declarative stage engine driven by `factory.json` and proved by `verification/spec/Factory.lean`."""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import time
import webbrowser
from contextlib import suppress
from pathlib import Path

from . import control, evals, metrics, ui
from .config import FACTORY_ROOT, TEMPLATES_DIR, apply_env, factory_env, factory_home, seed_skills_dir
from .copilot import AgentResult, fork_session, run_agent, session_exists, session_state_dir, valid_session_id
from .design_html import render_design_html
from .guardrails import (
    GuardrailContext, GuardrailResult, _worktree_fp, evidence_digest, pr_guidance,
    render_pr_body, run_guardrails, submission_restriction,
)
from .publication import PublicationHeld, check_publication, validate_rules
from .skills import catalog_text, skill_instructions
from .util import (
    IS_WINDOWS, append_jsonl, extract_json, log, new_run_id, now_iso, read_json, read_text,
    render, write_json, write_text,
)
from .vcs import ACTIONS_RUN_RE, TEST_PATH_RE, Git, GitHub, Task, acquire_repo, fence_untrusted, load_task, parse_pr_target

FACTORY_COMMENT_MARKER = "<!-- software-factory -->"
RESUME_STAGES = ("design", "acceptance", "code", "verify", "compact-pr", "publish", "watch")
_SESSION_MODES = {"design": "reuse", "code": "fork:design"}
_FAIL_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "STALE", "CANCELLED"})


def _collect_pr_checks(pr: dict) -> tuple[bool, str, list[dict]]:
    """Return `(any_pending, head_sha, failed_checks)` from `pr['statusCheckRollup']`."""
    commits = [c for c in (pr.get("commits") or []) if isinstance(c, dict)]
    head_sha = str(commits[-1].get("oid") or "") if commits else ""
    pending, failed = False, []
    for c in pr.get("statusCheckRollup") or []:
        if not isinstance(c, dict):
            continue
        if c.get("__typename") == "StatusContext" or ("context" in c and "status" not in c):
            st = str(c.get("state") or "").upper()
            if st in ("PENDING", "EXPECTED"):
                pending = True
            elif st in ("FAILURE", "ERROR"):
                failed.append({"name": str(c.get("context") or "status"), "conclusion": st,
                               "url": str(c.get("targetUrl") or ""), "description": str(c.get("description") or ""),
                               "completed": str(c.get("createdAt") or ""), "run_id": ""})
        else:
            st, concl = str(c.get("status") or "").upper(), str(c.get("conclusion") or "").upper()
            if st and st != "COMPLETED":
                pending = True
            elif concl in _FAIL_CONCLUSIONS:
                url = str(c.get("detailsUrl") or "")
                m = ACTIONS_RUN_RE.search(url)
                failed.append({"name": str(c.get("name") or "check"), "conclusion": concl, "url": url,
                               "description": "", "completed": str(c.get("completedAt") or ""),
                               "run_id": m.group(1) if m else ""})
    return pending, head_sha, failed


def _collect_pr_feedback(pr: dict, inline: list[dict] | None, *, seen: set[str],
                         allowed: set[str], allow_pr_author: bool, respond_to_bots: bool,
                         inline_review_bot_ids: tuple[int, ...] = ()) -> list[dict]:
    pr_author = (pr.get("author") or {}).get("login")
    fresh = []
    for kind, items in (("comment", pr.get("comments")), ("review", pr.get("reviews")), ("inline", inline)):
        for c in items or []:
            user = c.get("user") or c.get("author") or {}
            author = user.get("login") or ""
            bot = user.get("type") == "Bot" or user.get("__typename") == "Bot" or author.endswith("[bot]")
            trusted = (c.get("author_association") or c.get("authorAssociation")) in allowed
            finding = (kind == "inline" and c.get("path") and c.get("line") is not None
                       and user.get("type") == "Bot" and user.get("id") in inline_review_bot_ids)
            if not finding and ((bot and not respond_to_bots) or not (trusted or (allow_pr_author and author == pr_author))):
                continue
            state = c.get("state") if kind == "review" else None
            if state in ("DISMISSED", "PENDING"):
                continue
            body = (c.get("body") or "").strip()
            if FACTORY_COMMENT_MARKER in body or (not body and state != "CHANGES_REQUESTED"):
                continue
            key = ("inline:" if kind == "inline" else "") + str(c["id"])
            if c.get("lastEditedAt"):
                key += "@" + c["lastEditedAt"]
            if state:
                body = f"[Review: {state}]\n{body}"
            if kind == "inline" and c.get("path"):
                body = f"[{c['path']}:{c.get('line') or c.get('original_line') or '?'}]\n{body}"
            if key not in seen:
                fresh.append({"id": key, "author": author, "body": body})
    return fresh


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
        self.recorder = metrics.Recorder(cfg, self.run_dir, self.state)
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

    def _save(self, *, duration_sec: float | None = None, finished: bool = False) -> None:
        self.state["updated_at"] = now_iso()
        write_json(self.run_dir / "state.json", self.state)
        metrics.record_run(self.cfg, self.state, duration_sec=duration_sec, finished=finished)

    def _remaining_sec(self) -> float:
        return self.deadline - time.monotonic()

    def _memory_paths(self) -> tuple[Path, Path, Path]:
        mcfg = self.cfg["memory"]
        root = Path(mcfg["dir"]) if mcfg["dir"] else self.home / "memory"
        raw_slug = (self.state.get("repo") or self.repo_dir.name).replace("/", "__")
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_slug).strip("_") or "repo"
        return root, root / "global", root / "repos" / slug

    def _load_lessons(self, stage: str | None = None) -> tuple[str, str, str]:
        mcfg = self.cfg["memory"]
        _, gdir, rdir = self._memory_paths()
        wanted = mcfg["stage_classes"].get((stage or "").split(".")[0], mcfg["classes"])
        read = lambda d, lim, lbl: "\n\n".join(
            f"#### {lbl} / {c}\n{t}" for c in wanted
            if (t := (read_text(d / f"{c}.md", "") or "")[:lim].strip()))
        g, r = read(gdir, int(mcfg["max_chars"]), "Global"), read(rdir, int(mcfg["max_repo_chars"]), "Repo")
        return g, r, ("\n\n".join(p for p in (g, r) if p) or "(none yet)")

    def _brief_vars(
        self,
        stage: str,
        needed: set[str] | None = None,
        *,
        stage_skills: list[str] | None = None,
    ) -> dict[str, str]:
        fdir, base = self.repo_dir / ".factory", self.state["base_sha"]
        def _feedback() -> str:
            fb, notes = (read_text(fdir / "feedback.md", "") or "").strip(), list(self.state.get("notes") or [])[-8:]
            ctl = self.state["ctl"]
            if notes and (fb or ctl["iter"] > 0 or ctl.get("review_loops", 0) > 0 or ctl["replans"] > 0):
                fb = "\n\n".join(p for p in (fb, "### Prior attempts\n" + "\n".join(f"- {n}" for n in notes)) if p)
            return fb or "(none)"
        builders = {
            "stage": lambda: stage,
            "goal": lambda: self.task.goal,
            "pr_guidance": lambda: fence_untrusted(json.dumps(dict(zip(
                ("templates", "guides"), pr_guidance(self.repo_dir)))), "repository-pr-files"),
            "pr_target": lambda: "update existing PR" if self.state.get("pr") else "create new PR",
            "design": lambda: read_text(fdir / "design.md", "(not written yet)") or "(not written yet)",
            "plan": lambda: read_text(fdir / "plan.json", "(not written yet)") or "(not written yet)",
            "evidence": lambda: evidence_digest(fdir / "state/evidence.json"),
            "review": lambda: read_text(fdir / "review.json", "(not run yet)") or "(not run yet)",
            "review_context": lambda: (
                "- `verify.validate` **already executed every check in `.factory/plan.json`** on this exact worktree "
                "(results are in Validation Evidence below and `.factory/logs/`). **Do NOT re-run passing `plan.json` "
                "test/lint suites** — inspect the plan, evidence, and logs instead, and spend your execution budget on "
                "**new** targeted adversarial probes not covered by the plan."
            ),
            "feedback": _feedback,
            "skills": lambda: catalog_text(
                seed_skills_dir(FACTORY_ROOT),
                only=stage_skills,
                always_roots=(self.repo_dir / ".github" / "skills",) if self.repo_dir != FACTORY_ROOT.resolve() else (),
            ),
            "lessons": lambda: self._load_lessons(stage)[2],
            "changed_files": lambda: "\n".join(f"- {f}" for f in self.git.changed_files(base)) or "(none yet)",
            "diff_stat": lambda: self.git.diff_stat(base) or "(no diff)",
            "diff": lambda: self.git.diff_text(base) or "(no diff)",
        }
        return {k: fn() for k, fn in builders.items() if needed is None or k in needed}

    def _note_attempt(self, label: str, outcome: str, detail: str = "") -> None:
        line = " ".join((detail or "").split())[:160]
        self.state["notes"] = (list(self.state.get("notes") or []) + [f"{label} ({outcome})" + (f": {line}" if line else "")])[-12:]

    def _run_agent_spec(self, label: str, spec: dict, extra_vars: dict[str, str] | None = None,
                        parent_spec: dict | None = None) -> tuple[AgentResult | None, bool]:
        rem = self._remaining_sec()
        if rem <= 0:
            return None, True
        timeout = min(float(spec.get("timeout_min", self.cfg["copilot"]["phase_timeout_min"])) * 60.0, rem)
        tpl = TEMPLATES_DIR / spec["brief"]
        needed = set(re.findall(r"\$([a-zA-Z_][a-zA-Z0-9_]*)", read_text(tpl, "") or ""))
        bvars = {**self._brief_vars(label, needed - set(extra_vars or {}), stage_skills=spec.get("skills")), **(extra_vars or {})}
        stage_skills = (spec.get("skills") or []) if "skills" in needed else []
        instructions, embedded = skill_instructions(stage_skills, seed_skills_dir(FACTORY_ROOT))
        if stage_skills:
            bvars["skills"] = instructions + bvars["skills"]
        prompt = render(tpl, **bvars)
        extra_dirs = ([FACTORY_ROOT] if FACTORY_ROOT != self.repo_dir else []) + ([self.run_dir] if label == "learn" else [])
        kind = control.SESSION_STAGE.get(label, "respond")
        mode = _SESSION_MODES.get(kind)
        enabled = bool(mode) and bool(self.cfg["sessions"]["enabled"]) and spec.get("session") == mode
        sess = self.state.get("sessions") or control.session_start()
        home = factory_env(self.cfg).get("COPILOT_HOME")
        action = control.resolve_session(enabled, kind, sess)
        for k in range(3):
            ev_path = self.recorder.log_path(label, k)
            resume, forked = None, None
            if action == "fork_design":
                resume = forked = fork_session(sess["design_id"], home)
            elif action in ("resume_design", "resume_code"):
                sid = sess["design_id" if action == "resume_design" else "code_id"]
                resume = sid if session_exists(sid, home) else None
            if action != "fresh" and resume is None:
                log(f"{label}: cannot {action.replace('_', ' ')} (session missing or unreadable); falling back", level="warning")
                sess = control.record_session(kind, action, False, "", sess)
                action = control.session_fallback(sess, action)
                continue
            started_at = now_iso()
            res = run_agent(prompt, self.cfg, self.repo_dir, agent=spec.get("agent"),
                            model=(parent_spec or {}).get("model") or spec.get("model"),
                            reasoning_effort=spec.get("reasoning_effort"), timeout_sec=timeout, events_path=ev_path,
                            extra_dirs=extra_dirs or None, stage_label=label,
                            heartbeat_sec=float(self.cfg["ui"]["heartbeat_min"]) * 60.0,
                            remaining_fn=self._remaining_sec, resume_session=resume)
            if embedded:
                res.telemetry["embedded_skills"] = embedded
            self.recorder.session(label, spec.get("agent"), res, started_at)
            if (resume and not res.ok and not res.timed_out and not res.tool_calls and not res.cheat_hits
                    and k < 2 and self._remaining_sec() > 0):
                log(f"{label}: {action.replace('_', ' ')} {resume} failed (exit {res.exit_code}); falling back", level="warning")
                if forked:
                    shutil.rmtree(session_state_dir(forked, home), ignore_errors=True)
                sess = control.record_session(kind, action, False, "", sess)
                sess["log"] = [*sess.get("log", []), {"label": label, "action": action, "session_id": resume,
                                                      "events_path": ev_path.name, "ok": False}]
                action = control.session_fallback(sess, action)
                timeout = min(timeout, self._remaining_sec())
                continue
            break
        if res.ok and stage_skills:
            missing = set(stage_skills).difference(embedded, res.telemetry.get("loaded_skills", ()),
                                                   res.telemetry.get("skill_skips", ()))
            if missing:
                log(f"{label}: skills without a confirmed load or skip reason: {', '.join(sorted(missing))}", level="warning")
        if kind in _SESSION_MODES:
            tid = str(res.telemetry.get("session_id") or "")
            new_id = resume or tid
            if resume and tid and tid != resume:
                log(f"{label}: CLI reported session {tid}, not resumed {resume}; recording it as fresh", level="warning")
                action, new_id = "fresh", tid
            ok = res.ok and valid_session_id(new_id) and (
                action in ("resume_design", "resume_code") or new_id not in (sess["design_id"], sess["code_id"]))
            sess = control.record_session(kind, action, ok, new_id, sess)
            sess["log"] = [*sess.get("log", []), {"label": label, "action": action, "session_id": new_id,
                                                  "events_path": ev_path.name, "ok": ok}]
            self.state["sessions"] = sess
            self._save()
        if res.cheat_hits:
            log(f"Anti-cheat violation in {label}: {'; '.join(res.cheat_hits)}", level="error")
            self.state.setdefault("cheat_violations", []).append({"stage": label, "hits": res.cheat_hits})
        return res, (res.timed_out or self._remaining_sec() <= 0)

    def _done_stages(self, current: str | None = None) -> set[str]:
        order = ("design", "acceptance", "code", "verify", "compact-pr", "publish")
        done: set[str] = set()
        for h in self.state["history"]:
            st, nxt = h.get("stage"), h.get("next")
            if (h.get("outcome") == "ok" or (st == "verify" and nxt == "compact-pr")) and st in order:
                done.add(st)
            if nxt in order:
                idx = order.index(nxt)
                done = {s for s in done if order.index(s) < idx}
        if current:
            base = current.split(".")[0]
            if base in order:
                idx = order.index(base)
                done = {s for s in done if order.index(s) < idx}
        return done

    def _iter_tag(self, stage: str) -> str:
        ctl, lim = self.state["ctl"], self.cfg["limits"]
        base = stage.split(".")[0]
        budget = control.BUDGET.get(base, base)
        parts: list[str] = []
        if budget in lim["tries"]:
            parts.append(f"try {int(ctl['iter']) + 1}/{int(lim['tries'][budget])}")
        if base in ("code", "verify") and int(ctl.get("review_loops", 0)) > 0:
            parts.append(f"loop {int(ctl['review_loops'])}/{int(lim['max_review_loops'])}")
        if int(ctl.get("replans", 0)) > 0:
            parts.append(f"replan {int(ctl['replans'])}/{int(lim['max_replans'])}")
        if int(ctl.get("rev", 0)) > 0:
            parts.append(f"rev {int(ctl['rev'])}/{int(lim['max_rounds'])}")
        return f" {ui.glyph('·', '|')} ".join(parts)

    def _model_tag(self, spec: dict | None = None, parent: dict | None = None) -> str:
        cop = self.cfg["copilot"]
        model = (parent or {}).get("model") or (spec or {}).get("model") or cop.get("model") or "default"
        effort = (spec or {}).get("reasoning_effort") or (parent or {}).get("reasoning_effort") or cop.get("reasoning_effort")
        return f"{model} ({effort})" if effort else str(model)

    def _emit_stage_summary(self, label: str, outcome: str, last_msg: str = "",
                            results: list[GuardrailResult] | None = None) -> None:
        ucfg, f = self.cfg["ui"], self.repo_dir / ".factory"
        pfx = "design_" if label == "design" else ("review_" if label == "verify.review" else "")
        max_l, max_c, lines = int(ucfg[f"{pfx}summary_max_lines"]), int(ucfg[f"{pfx}summary_max_chars"]), []
        if label == "design":
            md = read_text(f / "design.md", "") or ""
            html_info: dict | None = None
            if ucfg["design_html"] and md.strip():
                with suppress(Exception):
                    html_info = render_design_html(
                        md,
                        self.run_dir / "design.html",
                        mmdc_path=ucfg["mmdc"],
                        meta={"run": self.run_id, "stage": f"design ({outcome})"},
                    )
                if html_info and ucfg["design_html_open"] and ui._tty():
                    with suppress(Exception):
                        webbrowser.open(html_info["path"].resolve().as_uri())
            lines = ui.extract_md_summary(
                md,
                max_lines=max_l,
                ascii_diagrams=(html_info is None),
                html_path=(html_info["path"] if html_info else None),
                svg_count=(int(html_info["svg_rendered"]) if html_info else 0),
            )
        elif label == "acceptance":
            plan = read_json(f / "plan.json", {}) or {}
            base = {r["id"]: r for r in (read_json(f / "state/baseline.json", {}) or {}).get("checks", [])}
            chks = plan.get("checks", [])
            is_goal = lambda c: bool(c.get("goal") or c.get("from_goal") or c.get("kind") == "goal")
            frozen = [p for p in plan.get("freeze_paths", []) if p != ".factory/plan.json"]
            ng = sum(is_goal(c) for c in chks)
            frz = f" {ui.glyph('·', '|')} frozen: {', '.join(frozen[:12])}" + (f" (+{len(frozen) - 12})" if len(frozen) > 12 else "") if frozen else ""
            lines = [f"[Acceptance Plan] {len(chks)} check(s) ({ng} goal, {len(chks) - ng} guard){frz}"]
            for c in chks:
                tier = str(c.get("tier", "fast")).lower()
                row = base.get(c["id"])
                bstat = ("SKIP" if (row is None and tier == "full") or (row and row.get("skipped"))
                         else ("PASS" if (row and row.get("passed")) else "FAIL"))
                role = "goal" if is_goal(c) else ("guard" if (c.get("guard") or c.get("kind") == "regression") else "check")
                lines.append(f"- [{role}/{tier}] {c['id']} (baseline {bstat}, expect {c.get('expect_baseline', 'fail')})")
                if gist := " ".join(str(c.get("description") or c.get("what") or c.get("summary") or c.get("cmd") or "").split()):
                    lines.append(f"    {gist}")
        elif label in ("code", "compact-pr"):
            stat = [ln.strip() for ln in self.git.diff_stat(self.state["base_sha"]).splitlines() if ln.strip()]
            msg = [f"- {ln.strip()}" for ln in (last_msg or "").splitlines() if ln.strip() and not ln.strip().startswith(("{", "```"))][:12]
            head: list[str] = []
            if label == "compact-pr" and (cp := self.state.get("compact_pr")):
                icon = {"compacted": ui.glyph("✓", "+"), "rolled_back": "!"}.get(cp.get("status", ""), ui.glyph("·", "-"))
                head = ["[Compaction]", f"{icon} {self._compact_line(cp)}"]
            lines = head + (["[Changes]", *stat[: max(2, max_l - 14)]] if stat else []) + (["[Summary]", *msg] if msg else [])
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
                ok_all = outcome == "ok"
                sym = ui.style(ui.glyph("✓", "+") if ok_all else ui.glyph("✗", "x"), "green" if ok_all else "red")
                ui.emit(f"  {sym} {ui.style('validate', 'bold')}: {stat} {ui.style(f'({tot})', 'gray')}")
                return
        elif label == "verify.review" and (rev := read_json(f / "review.json", {}) or {}):
            ok_g, bad_g, dot_g, sep = ui.glyph("✓", "+"), ui.glyph("✗", "x"), ui.glyph("·", "-"), ui.glyph("·", "|")
            one = lambda x: " ".join(str(x or "").split())
            crits = rev.get("critical") or rev.get("issues") or []
            comms = list(rev.get("minor") or []) + list(rev.get("comments") or [])
            lines = [f"[Verdict] {str(rev.get('verdict', '?')).upper()} {sep} {len(crits)} critical, {len(comms)} comment(s)"]
            if s := one(rev.get("summary")):
                lines.append(f"  {s}")
            for d in (rev.get("diagrams") or []):
                if isinstance(d, str) and d.strip():
                    body = [ln for ln in d.splitlines() if not ln.strip().startswith("```")]
                    lines += ["[Diagram]", *ui.render_mermaid(body)]
            if checks := (rev.get("checks") or {}):
                lines += ["[Areas]"] + [
                    f"  {bad_g if (sv := one(v)).lower().startswith(('critical', 'fail', 'redesign')) else ('!' if sv.lower().startswith(('minor', 'warn')) else ok_g)} {k}: {sv}"
                    for k, v in checks.items()]
            if crits:
                lines.append("[Critical]")
                for i in crits:
                    if isinstance(i, dict):
                        loc = " ".join(x for x in (f"[{i['area']}]" if i.get("area") else "", one(i.get("location"))) if x)
                        lines.append(f"  {bad_g} {loc or 'issue'}")
                        if det := one(i.get("detail") or i.get("message")):
                            lines.append(f"      {det}")
                    elif txt := one(i):
                        lines.append(f"  {bad_g} {txt}")
            if comms:
                lines += ["[Comments]"] + [f"  {dot_g} {txt}" for c in comms if (txt := one(
                    f"{c.get('location', '')}: {c.get('detail') or c.get('message', '')}".strip(": ") if isinstance(c, dict) else c))]
        if lines:
            ui.stage_summary(f"{label} summary ({outcome})", lines, max_lines=max_l, max_chars=max_c)

    def _run_stage(self, stage: str) -> str:
        if self._remaining_sec() <= 0:
            return "timeout"
        spec = self.cfg["stages"][stage]
        if not spec.get("enabled", True):
            self.recorder.trace["skipped"] = True
            log(f"{stage}: disabled -- skipping")
            return "ok"
        if stage == "verify":
            return self._run_verify(spec)
        snap = None
        if stage == "compact-pr":
            if (snap := self._compact_snap(spec)) is None:
                self.recorder.trace["skipped"] = True
                return "ok"
        rem, sep = ui.fmt_dur(self._remaining_sec()), ui.glyph("·", "|")
        it = self._iter_tag(stage)
        extra = f"prod {snap['pf']}f/{snap['pl']}L" if snap else ""
        meta = f" {sep} ".join(p for p in (self._model_tag(spec), it, extra, f"{rem} left") if p)
        ui.stage_header(stage, done=self._done_stages(stage), meta=meta)
        res, timed_out = self._run_agent_spec(stage, spec)
        if timed_out:
            return "timeout"
        assert res is not None
        if not res.ok:
            write_text(self.repo_dir / ".factory/feedback.md", f"# {stage} agent failed (exit {res.exit_code})\n\n{res.stderr}\n")
            self._note_attempt(stage, "fail", f"agent exit {res.exit_code}: {res.stderr}")
            if snap is not None:
                self._set_compact("rolled_back", snap, reason=f"agent exit {res.exit_code}")
                self._emit_stage_summary(stage, "fail", res.last_message)
            return "fail"
        if snap is not None:
            cur_wt = {k: (base64.b64encode(v).decode("ascii") if v is not None else None) for k, v in self.git.snapshot_worktree().items()}
            if (cur_wt == snap["worktree"]
                    and (read_text(self.repo_dir / snap["plan_path"], "") or "") == snap["plan_raw"]
                    and read_text(self.repo_dir / ".factory/extra_checks.json") == snap.get("extra_checks_raw")):
                self._compact_snap_path().unlink(missing_ok=True)
                self._set_compact("unchanged", snap, reason="already minimal")
                self._note_attempt("compact-pr", "ok", "already compact")
                self._emit_stage_summary(stage, "ok", res.last_message)
                return "ok"
            apf, apl, atf, atl = self._diff_counts()
            shrank = (apl <= snap["pl"] and apf <= snap["pf"]
                      and (apl < snap["pl"] or apf < snap["pf"] or atl < snap["tl"] or atf < snap["tf"]))
            if not shrank:
                msg = f"diff did not shrink (prod {snap['pf']}f/{snap['pl']}L -> {apf}f/{apl}L, total {snap['tf']}f/{snap['tl']}L -> {atf}f/{atl}L)"
                write_text(self.repo_dir / ".factory/feedback.md", f"# compact-pr rejected\n\n- {msg}\n")
                self._set_compact("rolled_back", snap, reason=msg)
                self._note_attempt("compact-pr", "fail", msg)
                self._emit_stage_summary(stage, "fail", res.last_message)
                return "fail"
        ctl = self.state["ctl"]
        ctx = GuardrailContext(self.repo_dir, self.git, self.state["base_sha"], self.cfg, stage,
                               original_goal=self.task.goal,
                               step="validate" if stage == "compact-pr" else None,
                               remaining_fn=self._remaining_sec, last_message=res.last_message,
                               replan=bool(ctl.get("replans") or ctl.get("rev")
                                           or (stage == "acceptance" and any(h.get("stage") == "code" for h in self.state.get("history", [])))))
        outcome, results = run_guardrails(spec.get("guardrails", []), ctx)
        if stage == "acceptance" and outcome == "ok" and not self.no_push and self.state.get("repo"):
            plan = read_json(self.repo_dir / self.cfg["guardrails"]["plan_valid"]["plan_path"], {})
            errors = validate_rules(ctx, plan)
            if errors:
                outcome = "fail"
                results.append(GuardrailResult(False, "publication", "fail", "; ".join(errors)))
            else:
                self.state["publication_rules"] = plan["publication"]
        self.recorder.checks(results)
        final = "timeout" if self._remaining_sec() <= 0 else outcome
        if final != "ok":
            _record_feedback(self.repo_dir, f"{stage} guardrails failed", results)
            why = "; ".join(f"{r.name}: {r.summary}" for r in results if not r.ok)
            self._note_attempt(stage, final, why)
            if snap is not None:
                self._set_compact("rolled_back", snap, reason=why or final)
        else:
            (self.repo_dir / ".factory/feedback.md").unlink(missing_ok=True)
            if snap is not None:
                after = self._diff_counts()
                self._compact_snap_path().unlink(missing_ok=True)
                cp = self._set_compact("compacted", snap, after)
                self._note_attempt("compact-pr", "ok", self._compact_line(cp))
            else:
                self._note_attempt(stage, "ok", (res.last_message or "").splitlines()[0] if res.last_message else "")
        if stage == "design" and final == "ok":
            dp = self.repo_dir / ".factory/design.md"
            design_md = read_text(dp, "") or ""
            updated, n = re.subn(r"(?im)^(\s*reset[_ -]?worktree\s*:\s*)(?:true|yes)\s*$", r"\1applied", design_md)
            if n:
                log("Design requested worktree reset to base", level="warning")
                self.git.reset_hard(self.state["base_sha"])
                write_text(dp, updated)
        self._emit_stage_summary(stage, final, res.last_message, results=results)
        return final

    def _run_verify(self, spec: dict) -> str:
        """Converged verify stage: deterministic validation -> adversarial stress-test & multi-aspect review."""
        if not any(s.get("enabled", True) for s in spec.get("steps", [])):
            self.recorder.trace["skipped"] = True
        sep = ui.glyph("·", "|")
        review_vars: dict[str, str] | None = None
        for step_cfg in spec.get("steps", []):
            name = step_cfg["name"]
            if not step_cfg.get("enabled", True):
                log(f"verify.{name}: disabled -- skipping")
                continue
            if self._remaining_sec() <= 0:
                return "timeout"
            tag = self._model_tag(step_cfg, spec) if step_cfg.get("kind") == "agent" else "deterministic"
            it = self._iter_tag(f"verify.{name}")
            meta = f" {sep} ".join(p for p in (tag, it, f"{ui.fmt_dur(self._remaining_sec())} left") if p)
            ui.stage_header(f"verify.{name}", done=self._done_stages("verify"), meta=meta)
            last_msg = ""
            if step_cfg.get("kind") == "agent":
                tries = max(1, int(step_cfg.get("tries", 1)))
                res = None
                for attempt in range(1, tries + 1):
                    snap = self.git.snapshot_worktree() if step_cfg.get("clean_worktree", False) else None
                    try:
                        res, timed_out = self._run_agent_spec(f"verify-{name}", step_cfg, parent_spec=spec,
                                                              extra_vars=review_vars if name == "review" else None)
                    finally:
                        if snap is not None:
                            self.git.restore_worktree(snap)
                    if timed_out:
                        return "timeout"
                    assert res is not None
                    if res.ok or attempt >= tries or self._remaining_sec() <= 0:
                        break
                    log(f"verify.{name} exited {res.exit_code}; retrying in-place ({attempt}/{tries - 1})", level="warning")
                assert res is not None
                last_msg = res.last_message
                if not res.ok:
                    write_text(self.repo_dir / ".factory/feedback.md", f"# verify.{name} failed (exit {res.exit_code})\n\n{res.stderr}\n")
                    return "fail"
            ctx = GuardrailContext(self.repo_dir, self.git, self.state["base_sha"], self.cfg, "verify",
                                   step=name, remaining_fn=self._remaining_sec, last_message=last_msg,
                                   original_goal=self.task.goal)
            outcome, results = run_guardrails(step_cfg.get("guardrails", []), ctx)
            self.recorder.checks(results)
            if name == "validate" and outcome == "fail":
                outcome = self._check_verify_stall(ctx, results, outcome)
            elif name == "validate" and outcome == "ok":
                (self.repo_dir / ".factory/state/verify_ledger.json").unlink(missing_ok=True)
                if step_cfg.get("commit_on_pass"):
                    review_vars = self._commit_validated()
            final = "timeout" if self._remaining_sec() <= 0 else outcome
            self._emit_stage_summary(f"verify.{name}", final, last_msg, results=results)
            if outcome != "ok":
                if name != "review":  # review_verdict writes structured critical feedback itself
                    _record_feedback(self.repo_dir, f"verify.{name} failed", results)
                self._note_attempt(f"verify.{name}", outcome, "; ".join(f"{r.name}: {r.summary}" for r in results if not r.ok))
                return final
        (self.repo_dir / ".factory/feedback.md").unlink(missing_ok=True)
        self._note_attempt("verify", "ok", "all verification steps passed")
        return "ok"

    def _commit_validated(self) -> dict[str, str] | None:
        """Checkpoint-commit the validated worktree (excluding `.factory/`) and build commit-scoped review vars."""
        base = self.state["base_sha"]
        loop = int(self.state["ctl"].get("review_loops", 0))
        sha = self.git.commit_all(f"factory(validate): {self.task.title} (review loop {loop})") or self.git.head()
        self.state["validated_sha"], short = sha, sha[:12]
        log(f"verify.validate: checkpoint commit {short}", level="success")
        self._save()
        if sha == base:
            return None
        earlier = int(self.git._run("rev-list", "--count", f"{base}..{sha}", check=False) or "0") > 1
        ctx = self._brief_vars("verify.review", {"review_context"})["review_context"] + "\n" + "\n".join([
            f"- `verify.validate` **committed the validated changes at commit `{short}`**. Review the diff of the "
            "**latest commit** shown below (Changed Files, Diff Stat, and Diff are scoped to `" + short + "` only).",
            *([f"- Earlier checkpoint commits exist in `{base[:12]}..{short}`; inspect surrounding files/history "
               "(`git log`/`git show`) only if needed to verify invariants, but focus your review on the latest commit's diff."]
              if earlier else []),
            f"- Throwaway probes/mutations are auto-reverted back to the committed `HEAD` (`{short}`) after review finishes.",
        ])
        return {
            "review_context": ctx,
            "changed_files": "\n".join(f"- {f}" for f in self.git.commit_changed_files(sha, base)) or "(none)",
            "diff_stat": self.git.commit_diff_stat(sha, base) or "(no diff)",
            "diff": self.git.commit_diff_text(sha, base) or "(no diff)",
        }

    def _check_verify_stall(self, ctx: GuardrailContext, results: list[GuardrailResult], outcome: str) -> str:
        """Detect zero-diff retry with identical frozen failing checks -> route straight to acceptance (`plan_defect`)."""
        cmd_res = next((r for r in results if r.name == "commands" and not r.ok), None)
        ledger_path = self.repo_dir / ".factory/state/verify_ledger.json"
        if not cmd_res or not isinstance(cmd_res.details, dict):
            return outcome
        fp = _worktree_fp(ctx)
        sig = sorted(
            [r["id"], int(r.get("code") or 0), "\n".join(r.get("failure_lines", [])[:3])]
            for r in cmd_res.details.get("checks", []) if not r.get("passed") and not r.get("skipped")
        )
        prev = read_json(ledger_path, {}) or {}
        write_json(ledger_path, {"fp": fp, "sig": sig})
        if prev.get("fp") == fp and prev.get("sig") == sig and sig:
            log("Zero-diff retry with unchanged failing checks -- routing to acceptance (plan_defect)", level="warning")
            ledger_path.unlink(missing_ok=True)
            return "plan_defect"
        return outcome

    def _diff_counts(self) -> tuple[int, int, int, int]:
        rows = self.git.diff_numstat(self.state["base_sha"])
        prod = [(a, d) for a, d, p in rows if not TEST_PATH_RE.search(p)]
        return len(prod), sum(a + d for a, d in prod), len(rows), sum(a + d for a, d, _ in rows)

    def _set_compact(self, status: str, snap: dict, after: tuple[int, int, int, int] | None = None, *, reason: str = "") -> dict:
        bpf, bpl = int(snap.get("pf", 0)), int(snap.get("pl", 0))
        btf, btl = int(snap.get("tf", bpf)), int(snap.get("tl", bpl))
        apf, apl, atf, atl = after if after is not None else (bpf, bpl, btf, btl)
        cp = {
            "status": status, "worked": status == "compacted",
            "before_prod_files": bpf, "before_prod_lines": bpl,
            "after_prod_files": apf, "after_prod_lines": apl,
            "net_prod_files": bpf - apf, "net_prod_lines": bpl - apl,
            "before_total_lines": btl, "after_total_lines": atl,
            "net_total_lines": btl - atl, "reason": reason,
        }
        self.state["compact_pr"] = cp
        return cp

    @staticmethod
    def _compact_line(cp: dict) -> str:
        st, arr, sep = cp.get("status", ""), ui.glyph("→", "->"), ui.glyph("·", "|")
        bpf, bpl = int(cp.get("before_prod_files", 0)), int(cp.get("before_prod_lines", 0))
        apf, apl = int(cp.get("after_prod_files", bpf)), int(cp.get("after_prod_lines", bpl))
        btl, atl = int(cp.get("before_total_lines", bpl)), int(cp.get("after_total_lines", apl))
        nf, nl, ntl = int(cp.get("net_prod_files", 0)), int(cp.get("net_prod_lines", 0)), int(cp.get("net_total_lines", 0))
        if st == "compacted":
            if nl == 0 and nf == 0 and ntl > 0:
                return f"compacted {sep} tests/total {btl}L {arr} {atl}L (net -{ntl}L)"
            pct = f" / -{round(100 * nl / bpl)}%" if bpl > 0 and nl > 0 else ""
            fpart = f"-{nf}f, " if nf > 0 else (f"+{-nf}f, " if nf < 0 else "")
            tpart = f"; total -{ntl}L" if ntl > 0 and ntl != nl else ""
            return f"compacted {sep} prod {bpf}f/{bpl}L {arr} {apf}f/{apl}L (net {fpart}-{nl}L{pct}{tpart})"
        if st == "unchanged":
            return f"unchanged {sep} prod {bpf}f/{bpl}L (already minimal, net 0L)"
        if st == "rolled_back":
            why = f" — {cp['reason']}" if cp.get("reason") else ""
            return f"rolled back {sep} kept verified prod {bpf}f/{bpl}L (net 0L){why}"
        return f"skipped {sep} prod {bpf}f/{bpl}L ({cp.get('reason') or 'below threshold'})"

    def _compact_snap_path(self) -> Path:
        return self.repo_dir / ".factory/state/compact_pr_snap.json"

    def _compact_snap(self, spec: dict) -> dict | None:
        sp = self._compact_snap_path()
        if sp.is_file():
            return read_json(sp, {}) or {}
        pf, pl, tf, tl = self._diff_counts()
        min_l, min_tl = int(spec["min_prod_lines"]), int(spec["min_total_lines"])
        if pl <= min_l and tl <= min_tl:
            self._set_compact("skipped", {"pf": pf, "pl": pl, "tf": tf, "tl": tl}, reason=f"<= {min_l} prod and <= {min_tl} total lines")
            log(f"compact-pr: diff already compact (prod {pf}f/{pl}L, total {tf}f/{tl}L) -- skipping")
            return None
        fdir, pp = self.repo_dir / ".factory", self.cfg["guardrails"]["plan_valid"]["plan_path"]
        snap = {
            "pf": pf, "pl": pl, "tf": tf, "tl": tl, "plan_path": pp,
            "plan": read_json(self.repo_dir / pp, {}) or {}, "plan_raw": read_text(self.repo_dir / pp, "") or "",
            "frozen": read_json(fdir / "state/frozen.json", {}) or {}, "evidence": read_json(fdir / "state/evidence.json"),
            "extra_checks_raw": read_text(fdir / "extra_checks.json"),
            "worktree": {k: (base64.b64encode(v).decode("ascii") if v is not None else None) for k, v in self.git.snapshot_worktree().items()},
        }
        write_json(sp, snap)
        return snap

    def _apply_effect(self, effect: str) -> None:
        if effect == "none":
            return
        if effect == "rollback":
            log("Controller effect: rollback (restoring verified snapshot)", level="warning")
            if isinstance(snap := read_json(self._compact_snap_path()), dict):
                self.git.restore_worktree({k: (base64.b64decode(v) if v is not None else None) for k, v in (snap.get("worktree") or {}).items()})
                if snap.get("plan_path") and snap.get("plan_raw"):
                    write_text(self.repo_dir / snap["plan_path"], snap["plan_raw"])
                if isinstance(snap.get("frozen"), dict):
                    write_json(self.repo_dir / ".factory/state/frozen.json", snap["frozen"])
                if snap.get("evidence") is not None:
                    write_json(self.repo_dir / ".factory/state/evidence.json", snap["evidence"])
                if "extra_checks_raw" in snap:
                    ec = self.repo_dir / ".factory/extra_checks.json"
                    if snap["extra_checks_raw"] is None:
                        ec.unlink(missing_ok=True)
                    else:
                        write_text(ec, snap["extra_checks_raw"])
                if (self.state.get("compact_pr") or {}).get("status") != "rolled_back":
                    self._set_compact("rolled_back", snap, reason="timeout or rollback")
            if self.state["ctl"]["stage"] != "compact-pr":
                self._compact_snap_path().unlink(missing_ok=True)
            return
        log(f"Controller effect: {effect}", level="warning")
        self._compact_snap_path().unlink(missing_ok=True)
        arch = self.run_dir / f"archive-{len(self.state['history'])}"
        fdir = self.repo_dir / ".factory"
        if fdir.exists():
            shutil.copytree(
                fdir, arch, dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("scratch", "venv", ".venv", "node_modules", "__pycache__", "*cache*"),
            )
        if effect == "abandon_revision":
            self.git.reset_hard(self.state.get("published_sha") or self.state["base_sha"])
        if effect in ("replan", "abandon_revision"):
            for rel in ("state", "logs"):
                shutil.rmtree(fdir / rel, ignore_errors=True)
            (fdir / "extra_checks.json").unlink(missing_ok=True)
        if effect == "fail_run":
            self.state["status"] = "failed"

    def _publish(self) -> str:
        ctl = self.state["ctl"]
        verified = bool(ctl["verified"])
        changed = self.git.changed_files(self.state["base_sha"])
        body = render_pr_body(
            self.task, self.repo_dir, verified=verified, changed_files=changed,
            models=metrics.run_models(self.cfg, self.state["run_id"]),
            results_sha=self.state.get("validated_sha") or "",
        )
        write_text(self.run_dir / "pr_body.md", body)
        sha = self.git.commit_all(f"factory: {self.task.title}") or self.git.head()
        # Retain private evaluation counts after cleanup without parsing the public PR.
        with suppress(OSError, ValueError, TypeError, AttributeError):
            self.state["published_artifacts"] = evals.collect_artifacts(self.repo_dir, self.run_dir)
        if not self.no_push and self.state.get("repo"):
            remote = self.state.get("push_remote") or self.cfg["publish"]["remote"]
            origin_repo = self.git.remote_repo(remote)
            gh = GitHub(self.cfg["github"]["command"], repo=self.state["repo"], cwd=self.repo_dir)
            draft = bool(self.cfg["publish"]["draft"] or not verified)
            ctx = GuardrailContext(self.repo_dir, self.git, self.state["base_sha"], self.cfg, "publish")
            title, workflows = check_publication(ctx, self.state, self.task, gh, origin_repo, body, draft, self.run_dir)
            self.git.push(remote, self.state["branch"], force_with_lease=bool(ctl["rev"]))
            ui.check_line("Branch pushed", "pass", sha[:12], tier="publish")
            if workflows:
                pending = gh.pending_workflows(origin_repo, self.state["branch"], sha, workflows)
                if pending:
                    raise PublicationHeld(f"Waiting for fork CI at {sha[:12]}: {', '.join(pending)}. Resume after success.", pushed=True)
                ui.check_line("Required fork CI", "pass", tier="publish")
            if self.state.get("pr"):
                gh.edit_pr(self.state["repo"], self.state["pr"]["number"], title=title or None, body=body)
            else:
                head_ref = (
                    f"{origin_repo.split('/')[0]}:{self.state['branch']}"
                    if origin_repo and origin_repo.lower() != self.state["repo"].lower()
                    else self.state["branch"]
                )
                self.state["pr"] = gh.create_pr(repo=self.state["repo"], base=self.state["base"],
                                                head=head_ref, title=title,
                                                body=body, draft=draft)
                log(f"Opened PR: {self.state['pr']['url']}", level="success")
        self.state["published_sha"] = sha
        log(f"Publication commit={sha[:12]} verified={verified} files={len(changed)}")
        if verified and self.state["status"] != "failed":
            self.state["status"] = "published"
        return "ok"

    def _requeue_pr_checks(self, gh: GitHub, run_ids: list[str], wcfg: dict) -> bool:
        reruns = self.state.setdefault("check_reruns", {})
        rev_key, cap = str(self.state["ctl"]["rev"]), int(wcfg["max_check_reruns"])
        if int(reruns.get(rev_key, 0)) >= cap:
            log(f"CI check rerun cap ({cap}) reached for rev {rev_key}; skipping requeue.", level="warning")
            return False
        repo = self.state["repo"]
        if run_ids and all(gh.rerun_failed(repo, rid) for rid in run_ids):
            reruns[rev_key] = int(reruns.get(rev_key, 0)) + 1
            self._save()
            log(f"Requeued failed CI workflow run(s): {', '.join(run_ids)}", level="success")
            return True
        log("CI rerun unavailable; not rewriting the published commit to bypass publication checks.", level="warning")
        return False

    def _handle_pr_checks(self, gh: GitHub, pr: dict, seen_checks: set[str], wcfg: dict) -> str | None:
        pending, head_sha, failed = _collect_pr_checks(pr)
        pub_sha = self.state.get("published_sha") or ""
        if not failed or (pub_sha and head_sha and head_sha != pub_sha):
            return None
        unseen = {f"{head_sha}|{c['name']}={c['conclusion']}@{c['completed']}:{c['url']}": c for c in failed}
        failed = [c for key, c in unseen.items() if key not in seen_checks]
        if not failed:
            return None

        def handled():
            seen_checks.update(unseen)
            self.state["seen_checks"] = sorted(seen_checks)
            self._save()

        repo = self.state["repo"]
        run_ids = list(dict.fromkeys(c["run_id"] for c in failed if c["run_id"]))
        run_info = {rid: gh.run_view(repo, rid) for rid in run_ids}
        is_stale = lambda c: c["conclusion"] == "STALE" or bool(
            c["run_id"] and head_sha and (sha := run_info.get(c["run_id"], {}).get("headSha")) and sha != head_sha
        )
        if all(is_stale(c) for c in failed):
            if pending:
                return None
            log(f"Detected {len(failed)} stale CI check(s); requeuing.", level="warning")
            self._requeue_pr_checks(gh, run_ids, wcfg)
            handled()
            return None
        logs = {rid: gh.run_log_failed(repo, rid) for rid in run_ids}
        sections = [f"Failed PR CI checks for commit `{head_sha[:8] or '?'}`:"]
        for c in failed:
            stale_note = " (stale run)" if is_stale(c) else ""
            sections.append(f"- **{c['name']}**: `{c['conclusion']}`{stale_note} {c['url']}" + (f" — {c['description']}" if c["description"] else ""))
        for rid, txt in logs.items():
            if txt.strip():
                sections.append(f"### Workflow run {rid} failed log\n{fence_untrusted(txt, f'ci-log-{rid}')}")
        ci_report = fence_untrusted("\n\n".join(sections), "ci-report")
        res, timed_out = self._run_agent_spec("respond", self.cfg["stages"]["respond"], {"pr_comments": ci_report})
        if timed_out:
            return "timeout"
        triage = extract_json(res.last_message if res else "") or {}
        action = str(triage.get("action") or "").lower()
        if not res or not res.ok or action not in ("reply", "ignore", "change", "requeue"):
            log("CI triage failed; retrying next poll.", level="warning")
            return None
        if action == "requeue" and pending:
            log("Deferring CI rerun while jobs are pending.")
            return None
        if triage.get("reply"):
            gh.comment_pr(repo, self.state["pr"]["number"], f"{str(triage['reply']).rstrip()}\n\n{FACTORY_COMMENT_MARKER}")
        if action == "change":
            write_text(self.repo_dir / ".factory/feedback.md", str(triage.get("summary") or ci_report))
            handled()
            return "feedback"
        if action == "requeue":
            self._requeue_pr_checks(gh, run_ids, wcfg)
        handled()
        return None

    def _watch(self) -> str:
        if self.no_watch or self.no_push or not self.state.get("pr") or not self.state.get("repo"):
            return "ok"
        wcfg = self.cfg["watch"]
        _, guides = pr_guidance(self.repo_dir)
        restriction = submission_restriction(self.repo_dir, guides)
        if restriction:
            log(f"Read-only watch: {restriction}", level="warning")
        gh = GitHub(self.cfg["github"]["command"], repo=self.state["repo"], cwd=self.repo_dir)
        watch_end = min(self.deadline, time.monotonic() + float(wcfg["timeout_hours"]) * 3600.0)
        seen = set(self.state.get("seen_comments", []))
        seen_checks = set(self.state.get("seen_checks", []))
        allowed = set(wcfg["allowed_associations"])
        ui.stage_header("watch", done=self._done_stages("watch"))
        log(f"Watching {self.state['pr']['url']} (poll every {int(wcfg['interval_sec'])}s, timeout {ui.fmt_dur(max(0.0, watch_end - time.monotonic()))})")
        while time.monotonic() < watch_end:
            try:
                pr = gh.pr_view(self.state["repo"], self.state["pr"]["number"])
            except (RuntimeError, ValueError, OSError) as exc:
                log(f"PR poll failed; retrying next interval: {exc}", level="warning")
                time.sleep(min(float(wcfg["interval_sec"]), max(0.0, watch_end - time.monotonic())))
                continue
            if pr.get("state") in ("MERGED", "CLOSED"):
                log(f"PR {self.state['pr']['url']} is {pr.get('state')} -- stopping watch.", level="success")
                return "ok"
            pending, head, failed = _collect_pr_checks(pr)
            merge = pr.get("mergeStateStatus") or "UNKNOWN"
            conflict = pr.get("mergeable") == "CONFLICTING" or merge == "DIRTY"
            health = {"head": head, "merge": merge, "mergeable": pr.get("mergeable"),
                      "review": pr.get("reviewDecision") or "", "pending": pending,
                      "failed": [c["name"] for c in failed]}
            if health != self.state.get("watch_health"):
                self.state["watch_health"] = health
                self._save()
                if conflict:
                    log(f"Merge conflict with {pr.get('baseRefName')}; manual resolution required.", level="warning")
            try:
                inline = gh.pr_feedback(pr)
            except (RuntimeError, ValueError, OSError) as exc:
                log(f"Feedback poll failed; retaining thread state and checking CI: {exc}", level="warning")
                inline = []
            else:
                active = {f"inline:{c['id']}" for c in inline}
                inactive = {key for key in seen if key.startswith("inline:") and key.split("@")[0] not in active}
                if inactive:
                    seen -= inactive
                    self.state["seen_comments"] = sorted(seen)
                    self._save()
            fresh = _collect_pr_feedback(
                pr, inline, seen=seen, allowed=allowed,
                allow_pr_author=bool(wcfg["allow_pr_author"]),
                respond_to_bots=bool(wcfg["respond_to_bots"]),
                inline_review_bot_ids=tuple(wcfg["inline_review_bot_ids"]),
            )
            log(f"Watch poll: {len(pr.get('comments') or [])} comments, {len(pr.get('reviews') or [])} reviews, "
                f"{len(inline)} active inline; {len(fresh)} new eligible; CI: {len(failed)} failed"
                f"{', still pending' if pending else ''}; review: {health['review'] or 'none'}; "
                f"merge: {merge} ({health['mergeable'] or 'UNKNOWN'}).")
            if head and self.state.get("published_sha") and head != self.state["published_sha"]:
                log("Remote PR head changed; reattach before acting on the new code.", level="warning")
                fresh = []
            if fresh and not restriction:
                fb = "\n\n".join(f"From @{c['author']}:\n{fence_untrusted(c['body'], 'pr-comment')}" for c in fresh)
                res, timed_out = self._run_agent_spec("respond", self.cfg["stages"]["respond"], {"pr_comments": fb})
                if timed_out:
                    return "timeout"
                triage = extract_json(res.last_message if res else "") or {}
                if not res or not res.ok or triage.get("action") not in ("reply", "change", "ignore"):
                    log("Review triage failed; retaining feedback for the next poll.", level="warning")
                else:
                    if triage.get("reply"):
                        reply = str(triage["reply"]).rstrip()
                        gh.comment_pr(self.state["repo"], self.state["pr"]["number"], f"{reply}\n\n{FACTORY_COMMENT_MARKER}")
                    if triage["action"] == "change":
                        write_text(self.repo_dir / ".factory/feedback.md", str(triage.get("summary") or fb))
                    seen.update(c["id"] for c in fresh)
                    self.state["seen_comments"] = sorted(seen)
                    self._save()
                    if triage["action"] == "change":
                        return "feedback"
            if not restriction and wcfg["check_ci"] and (ci_outcome := self._handle_pr_checks(gh, pr, seen_checks, wcfg)):
                return ci_outcome
            sleep_s = min(float(wcfg["interval_sec"]), max(0.0, watch_end - time.monotonic()))
            if sleep_s <= 0:
                break
            time.sleep(sleep_s)
        return "timeout" if self._remaining_sec() <= 0 else "ok"

    def _learn_artifacts(self) -> dict[str, str]:
        """Collect design/markdown notes, prior-replan archives, compaction outcome, and useful external research."""
        fdir, md_chunks, arch_fb, arch_rev, research = self.repo_dir / ".factory", [], [], [], []
        cands = [(f".factory/{p.relative_to(fdir).as_posix()}", p, 1600) for p in (sorted(fdir.rglob("*.md")) if fdir.is_dir() else [])
                 if not p.relative_to(fdir).as_posix().startswith("scratch/") and p.relative_to(fdir).as_posix() not in ("design.md", "feedback.md")]
        for ad in sorted(self.run_dir.glob("archive-*")):
            if not ad.is_dir():
                continue
            for p in sorted(ad.glob("*.md")):
                if p.name == "feedback.md" and (t := (read_text(p, "") or "").strip()):
                    arch_fb.append(f"### {ad.name}/feedback.md\n{t[:1200]}")
                elif p.name != "feedback.md":
                    cands.append((f"{ad.name}/{p.name}", p, 1200))
            if isinstance(rv := read_json(ad / "review.json"), dict) and rv.get("critical"):
                crits = "; ".join(f"{c.get('location', '?')}: {c.get('detail', '')}" for c in rv["critical"][:5] if isinstance(c, dict))
                arch_rev.append(f"- {ad.name} ({rv.get('verdict', '')}): {rv.get('summary', '')} [{crits}]")
        cands.append(("pr_body.md", self.run_dir / "pr_body.md", 1200))
        used_md = 0
        for lbl, p, cap in cands:
            if used_md < 5000 and p.is_file() and (txt := (read_text(p, "") or "").strip()):
                take = min(cap, 5000 - used_md)
                md_chunks.append(f"### {lbl}\n{txt[:take]}{'...' if len(txt) > take else ''}")
                used_md += take
        res_re, used_r = re.compile(r"^(?:web_search|web_fetch|mcp__|context7|github-mcp-server)", re.I), 0
        for jf in sorted(self.run_dir.glob("*.jsonl")):
            if jf.name == "events.jsonl" or jf.stem.startswith("learn-") or used_r >= 3500:
                continue
            pending, stg = {}, jf.stem.rsplit("-", 1)[0]
            for ln in (read_text(jf, "") or "").splitlines():
                with suppress(ValueError):
                    ev = json.loads(ln)
                    et, d = (ev.get("type", ""), ev.get("data") or {}) if isinstance(ev, dict) else ("", {})
                    cid = str(d.get("toolCallId") or "")
                    if et == "tool.execution_start" and cid:
                        name = str(d.get("toolName") or d.get("name") or "")
                        if res_re.search(name) or d.get("mcpServerName"):
                            a = d.get("arguments") if isinstance(d.get("arguments"), dict) else {}
                            q = str(a.get("query") or a.get("url") or a.get("topic") or a.get("libraryName") or json.dumps(a, ensure_ascii=False)[:140])
                            pending[cid] = (name, " ".join(q.split())[:180])
                    elif et == "tool.execution_complete" and cid in pending:
                        name, q = pending.pop(cid)
                        if d.get("success", True):
                            raw = d.get("result")
                            ex = " ".join(str(raw.get("content", "") if isinstance(raw, dict) else raw or "").split())[:320]
                            entry = f"- [{stg}] {name}({q})" + (f" => {ex}" if ex else "")
                            research.append(entry); used_r += len(entry)
                            if used_r >= 3500:
                                break
        base = self._brief_vars("learn", {"feedback", "review"})
        fb = ([base["feedback"]] if base["feedback"] != "(none)" else []) + arch_fb
        rv = ([base["review"]] if base["review"] != "(not run yet)" else []) + (["### Prior Replan Review Criticals\n" + "\n".join(arch_rev)] if arch_rev else [])
        cp = self.state.get("compact_pr")
        return {
            "md_artifacts": "\n\n".join(md_chunks) or "(none)",
            "compact_summary": f"Compaction: {self._compact_line(cp)}" if isinstance(cp, dict) else "(not run)",
            "feedback": "\n\n".join(fb) or "(none)", "review": "\n\n".join(rv) or "(not run yet)",
            "research": "\n".join(research) or "(none)",
        }

    def _finalize_usage(self, t0: float, base_elapsed: float, *, finished: bool) -> tuple[dict, str]:
        sess_el = time.monotonic() - t0
        total_el = round(base_elapsed + sess_el, 2)
        self.state["elapsed_sec"] = total_el
        usage = self.recorder.snapshot(total_el)
        tot = usage.get("total") or {}
        if tot.get("sessions"):
            self.state["usage"] = usage
        self._save(duration_sec=total_el, finished=finished)
        sep = ui.glyph("·", "|")
        time_s = f"total {ui.fmt_dur(total_el)}" + (f" (this resume {ui.fmt_dur(sess_el)})" if base_elapsed > 0 else "")
        if tot.get("duration_sec"):
            time_s += f" {sep} agent {ui.fmt_dur(float(tot['duration_sec']))}"
        return usage, time_s

    def _learn(self) -> None:
        """Record deterministic run telemetry and apply optional LLM memory deltas without touching the repo."""
        mcfg = self.cfg["memory"]
        root, gdir, rdir = self._memory_paths()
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
        observations = self.recorder.snapshot(self.state.get("elapsed_sec", 0))
        log(f"Running post-run learn ({self._model_tag(spec)})", level="stage")
        gtxt, rtxt, _ = self._load_lessons()
        arts = self._learn_artifacts()
        snap = self.git.snapshot_worktree()
        try:
            classes = mcfg["classes"]
            res, timed_out = self._run_agent_spec("learn", spec, {
                **arts,
                "history": json.dumps(self.state["history"]),
                "observations": json.dumps(observations),
                "classes": ", ".join(classes),
                "global_lessons": gtxt or "(empty)", "repo_lessons": rtxt or "(empty)",
                "max_chars": str(int(mcfg["max_chars"])), "max_repo_chars": str(int(mcfg["max_repo_chars"])),
            })
            data = None if (timed_out or not res or not res.ok) else (
                read_json(self.repo_dir / ".factory/state/learn.json") or extract_json(res.last_message))
            if not isinstance(data, dict):
                return
            apply = lambda d, add, rem, lim: [c for c in classes if _apply_delta(
                d / f"{c}.md", add.get(c) if isinstance(add, dict) else None, rem.get(c) if isinstance(rem, dict) else None, lim)]
            updated: dict[str, object] = {
                "global": apply(gdir, data.get("global_add"), data.get("global_remove"), int(mcfg["max_chars"])),
                "repo": apply(rdir, data.get("repo_add"), data.get("repo_remove"), int(mcfg["max_repo_chars"])),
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
        base_elapsed = float(self.state.get("elapsed_sec") or 0.0)
        lim = _limits(self.cfg)
        if self.no_watch:
            lim["max_rounds"] = 0
        sep, dash = ui.glyph("·", "|"), ui.glyph("—", "-")
        log_path = self.run_dir / "run.log"
        ui.set_log_file(log_path)
        try:
            sm = {k: v["model"] for k, v in self.cfg["stages"].items() if isinstance(v, dict) and v.get("model")}
            if "verify" not in sm and (rm := next((s.get("model") for s in self.cfg["stages"]["verify"].get("steps", []) if s.get("name") == "review"), None)):
                sm["review"] = rm
            model_line = self._model_tag() + (f" [{', '.join(f'{k}={v}' for k, v in sm.items())}]" if sm else "")
            ui.banner("Software Factory", [
                ("task", f"{self.task.source} {dash} {self.task.title}" if self.task.source != "inline" else self.task.title),
                ("repo", str(self.repo_dir)),
                ("branch", f"{self.state['branch']} (base: {self.state['base']}) {sep} timeout {ui.fmt_dur(self._remaining_sec())}"),
                ("model", f"{model_line} {sep} heartbeat {self.cfg['ui']['heartbeat_min']}m"),
                ("log", str(log_path)),
            ])
            ctl, resuming = self.state["ctl"], bool(self.state["history"]) or self.state["ctl"]["stage"] != "design"
            goal_lines = ui.extract_goal_summary(self.task.goal, max_lines=6 if resuming else 8)
            if resuming:
                it = self._iter_tag(ctl["stage"])
                done_list = ", ".join(sorted(self._done_stages(ctl["stage"]))) or "none"
                box = [f"[Status] next: {ctl['stage']}" + (f" ({it})" if it else "") + f" {sep} done: {done_list}"]
                box += [f"- last: {self.state['notes'][-1]}"] if self.state.get("notes") else []
                ui.stage_summary(f"resuming {sep} {ctl['stage']}", box + (["[Goal]", *goal_lines] if goal_lines else []), max_lines=10, max_chars=1100)
            elif goal_lines:
                ui.stage_summary("goal", goal_lines, max_lines=8, max_chars=900)
            while self.state["ctl"]["stage"] != "done":
                stage, st_t0 = self.state["ctl"]["stage"], time.monotonic()
                self.recorder.begin()
                if stage in ("design", "acceptance", "code", "verify", "compact-pr"):
                    outcome = self._run_stage(stage)
                elif stage == "publish":
                    self._compact_snap_path().unlink(missing_ok=True)
                    ui.stage_header("publish", done=self._done_stages("publish"))
                    try:
                        outcome = self._publish()
                    except PublicationHeld as hold:
                        for reason in hold.reasons:
                            ui.check_line(reason, "retry" if hold.pushed else "fail", tier="publish")
                        self.state.update(status="held", publication_errors=list(hold.reasons))
                        self.recorder.finish("held", stage, "none", time.monotonic() - st_t0, False)
                        self._finalize_usage(t0, base_elapsed, finished=False)
                        ui.banner("Publication held", [
                            ("remote", "Branch pushed; PR not opened" if hold.pushed else "No push or PR changes"),
                            ("run_id", self.run_id), ("log", str(log_path)),
                        ])
                        return self.state
                elif stage == "watch":
                    outcome = self._watch()
                else:
                    break
                cur_ctl = self.state["ctl"]
                nxt, effect = control.step(lim, cur_ctl, outcome)
                if stage == "verify" and outcome == "minor" and nxt["stage"] == "compact-pr":
                    (self.repo_dir / ".factory/feedback.md").unlink(missing_ok=True)
                self.recorder.finish(outcome, nxt["stage"], effect, time.monotonic() - st_t0, self._remaining_sec() <= 0)
                self.state["ctl"] = nxt
                self._apply_effect(effect)
                self.state["elapsed_sec"] = round(base_elapsed + (time.monotonic() - t0), 2)
                self._save()
            if self.state["status"] == "running":
                self.state["status"] = "completed" if self.state["ctl"]["verified"] else "failed"
            self._learn()
            usage, time_s = self._finalize_usage(t0, base_elapsed, finished=True)
            ok = bool(self.state["ctl"]["verified"])
            rows = [("run_id", self.run_id), ("status", f"{self.state['status']} (verified={ok})"),
                    ("time", time_s), ("branch", self.state["branch"]), ("log", str(log_path))]
            if uline := ui.fmt_usage_line(usage.get("total") or {}):
                rows.append(("usage", uline))
            if cp := self.state.get("compact_pr"):
                rows.append(("compact", self._compact_line(cp)))
            if self.state.get("pr"):
                rows.append(("pr", str(self.state["pr"].get("url") or "")))
            ui.banner("Run Complete" if ok else "Run Failed", rows)
            ui.usage_summary(usage)
            return self.state
        except KeyboardInterrupt:
            self.state["status"] = "stopped"
            usage, time_s = self._finalize_usage(t0, base_elapsed, finished=False)
            ctl = self.state["ctl"]
            flags = (" --no-push" if self.no_push else "") + (" --no-watch" if self.no_watch else "")
            fh = os.environ.get("FACTORY_HOME")
            prefix = (f"$env:FACTORY_HOME = '{fh}'; " if IS_WINDOWS else f"FACTORY_HOME={fh} ") if fh else ""
            stop_rows = [
                ("run_id", self.run_id),
                ("task", f"{self.task.source} {dash} {self.task.title}" if self.task.source != "inline" else self.task.title),
                ("stage", f"{ctl['stage']}" + (f" ({self._iter_tag(ctl['stage'])})" if self._iter_tag(ctl["stage"]) else "")),
                ("time", time_s),
                *( [("usage", uline)] if (uline := ui.fmt_usage_line(usage.get("total") or {})) else [] ),
                ("repo", str(self.repo_dir)), ("branch", self.state["branch"]), ("log", str(log_path)),
                ("resume", f"{prefix}python sf.py resume {self.run_id}{flags}"),
            ]
            ui.banner("Run Stopped (Ctrl+C)", stop_rows)
            ui.usage_summary(usage)
            return self.state
        finally:
            ui.set_log_file(None)

    def review_only(self, *, gh: GitHub, pr_info: dict, prompt: str | None = None, no_post: bool = False) -> dict:
        """Review and locally validate a PR without pushing code changes; post bugs & comments to the PR."""
        t0, base_elapsed, log_path = time.monotonic(), float(self.state.get("elapsed_sec") or 0.0), self.run_dir / "run.log"
        sep, dash = ui.glyph("·", "|"), ui.glyph("—", "--")
        repo, num = self.state["repo"], int(self.state["pr"]["number"])
        pr_url = str(self.state["pr"].get("url") or f"https://github.com/{repo}/pull/{num}")
        ui.set_log_file(log_path)

        def _fail(reason: str) -> dict:
            self.state.update(status="failed", error=reason)
            usage, time_s = self._finalize_usage(t0, base_elapsed, finished=True)
            ui.banner("PR Review Failed", [("run_id", self.run_id), ("pr", pr_url), ("error", reason), ("time", time_s), ("log", str(log_path))])
            ui.usage_summary(usage)
            return self.state

        try:
            (self.repo_dir / ".factory").mkdir(parents=True, exist_ok=True)
            verify_cfg = self.cfg["stages"]["verify"]
            step_cfg = next((s for s in verify_cfg.get("steps", []) if s.get("name") == "review"), {
                "name": "review", "brief": "review.md", "agent": "factory-reviewer", "timeout_min": 20, "guardrails": ["review_verdict"],
            })
            ui.banner(f"Software Factory {dash} PR Review", [
                ("pr", f"{repo}#{num} {dash} {self.task.title}"), ("url", pr_url), ("repo", str(self.repo_dir)),
                ("branch", f"{self.state['branch']} (base: {self.state['base']}) {sep} timeout {ui.fmt_dur(self._remaining_sec())}"),
                ("model", f"{self._model_tag(step_cfg, verify_cfg)} {sep} mode {'local only (--no-post)' if no_post else 'review & post comments'}"),
                ("log", str(log_path)),
            ])
            pending, _, failed_ci = _collect_pr_checks(pr_info)
            ctx_parts = [
                "- **Standalone PR review & local validation mode**: no code changes will be committed or pushed — "
                "bugs, comments, and validation results will be posted to the PR.",
                "- **Experiment freely locally**: run the repo's tests/linters/typecheckers, write throwaway probes, or "
                "temporarily toggle branches to verify non-vacuity; the engine restores the worktree automatically.",
                "- **Validate locally**: `verify.validate` did not run. Run relevant checks yourself and record them in "
                '`"validation": [{"cmd": "...", "passed": true, "note": "..."}]` inside `.factory/review.json`.',
                "- Ignore missing `.factory/design.md` / `.factory/plan.json` (normal for external PRs). Cite exact "
                'repo-relative `path:line` inside the diff in `critical[].location` and `comments` (`{"location", "detail"}`) so they post inline.',
            ]
            if prompt and prompt.strip():
                ctx_parts.append(f"- **Extra reviewer focus**: {prompt.strip()}")
            if failed_ci:
                seen_runs: set[str] = set()
                lines = ["Failing PR CI checks:"]
                for c in failed_ci:
                    lines.append(f"- `{c['name']}` ({c['conclusion']})" + (f" — {c['url']}" if c.get("url") else ""))
                    rid = c.get("run_id") or ""
                    if rid and rid not in seen_runs:
                        seen_runs.add(rid)
                        if tail_log := gh.run_log_failed(repo, rid, max_chars=2000):
                            lines.append(f"  ```text\n{tail_log}\n  ```")
                ctx_parts.append("\n".join(lines))
            elif pending:
                ctx_parts.append("Note: some PR CI checks are still pending.")

            ui.stage_header("verify.review", done=set(), meta=f"{self._model_tag(step_cfg, verify_cfg)} {sep} {ui.fmt_dur(self._remaining_sec())} left")
            snap = self.git.snapshot_worktree()
            try:
                res, timed_out = self._run_agent_spec("verify-review", step_cfg, extra_vars={"review_context": "\n".join(ctx_parts)}, parent_spec=verify_cfg)
            finally:
                self.git.restore_worktree(snap)
            if timed_out or res is None or not res.ok:
                return _fail("timed out" if timed_out else (f"agent exit {res.exit_code}: {res.stderr}" if res else "agent failed"))

            ctx = GuardrailContext(self.repo_dir, self.git, self.state["base_sha"], self.cfg, "verify",
                                   step="review", remaining_fn=self._remaining_sec, last_message=res.last_message)
            outcome, results = run_guardrails(step_cfg.get("guardrails", ["review_verdict"]), ctx)
            self._emit_stage_summary("verify.review", outcome, res.last_message, results=results)
            if outcome == "fail":
                return _fail("; ".join(f"{r.name}: {r.summary}" for r in results if not r.ok) or "invalid review output")

            review = read_json(self.repo_dir / ".factory/review.json", {}) or {}
            diff_lines = _diff_right_lines(self.git._run("diff", f"{self.state['base_sha']}..HEAD", check=False))
            review_body, inline_comments, fallback_body = _format_pr_review(review, diff_lines=diff_lines)
            write_text(self.repo_dir / ".factory/pr_review.md", fallback_body + "\n")
            posted, post_note = False, "skipped (--no-post)"
            if not no_post:
                try:
                    gh.create_pr_review(repo, num, body=review_body, commit_id=self.state["published_sha"],
                                        comments=inline_comments or None, event="COMMENT")
                    posted, post_note = True, (f"yes ({len(inline_comments)} inline + summary)" if inline_comments else "yes (summary review)")
                except RuntimeError as e:
                    log(f"PR review API failed ({e}); falling back to PR comment.", level="warning")
                    gh.comment_pr(repo, num, fallback_body)
                    posted, post_note = True, "yes (comment fallback)"

            verdict = str(review.get("verdict") or "unknown").lower()
            crits, comms = review.get("critical") or review.get("issues") or [], list(review.get("minor") or []) + list(review.get("comments") or [])
            self.state.update(review=review, posted=posted, status="completed")
            self.state["ctl"].update(stage="done", verified=(outcome == "ok"))
            usage, time_s = self._finalize_usage(t0, base_elapsed, finished=True)
            rows = [("run_id", self.run_id), ("pr", pr_url), ("verdict", f"{verdict.upper()} ({len(crits)} bug(s), {len(comms)} comment(s))"),
                    ("posted", post_note), ("time", time_s), ("log", str(log_path))]
            if uline := ui.fmt_usage_line(usage.get("total") or {}):
                rows.append(("usage", uline))
            ui.banner("PR Review Complete", rows)
            ui.usage_summary(usage)
            return self.state
        except KeyboardInterrupt:
            self.state["status"] = "stopped"
            self._finalize_usage(t0, base_elapsed, finished=False)
            return self.state
        finally:
            ui.set_log_file(None)


def _alloc_run_id(cfg: dict, label: str) -> str:
    run_id = new_run_id(label)
    home = factory_home(cfg)
    return f"{run_id}-{os.getpid()}" if (home / "runs" / run_id).exists() or (home / "worktrees" / run_id).exists() else run_id


def start_run(target: str, cfg: dict, *, repo_dir: Path | None = None,
              no_push: bool = False, no_watch: bool = False) -> dict:
    task = load_task(target, cfg, cwd=repo_dir)
    run_id = _alloc_run_id(cfg, task.title)
    rdir = repo_dir.resolve() if repo_dir else (acquire_repo(task.repo, cfg, run_id=run_id) if task.repo else Path.cwd().resolve())
    return Factory(cfg, rdir, task, run_id=run_id, no_push=no_push, no_watch=no_watch).run()


def resume_run(run_id: str, cfg: dict, *, from_stage: str | None = None,
               no_push: bool = False, no_watch: bool = False) -> dict:
    if from_stage is not None and from_stage not in RESUME_STAGES:
        raise ValueError(f"invalid resume stage: {from_stage!r}")
    if run_id in ("", ".", "..") or Path(run_id).name != run_id:
        raise ValueError(f"invalid run ID: {run_id!r}")
    sfile = factory_home(cfg) / "runs" / run_id / "state.json"
    state = read_json(sfile)
    if not state:
        raise FileNotFoundError(f"run not found: {run_id}")
    state["status"] = "running"
    state.pop("publication_errors", None)
    ctl = state.setdefault("ctl", control.start())
    ctl.setdefault("review_loops", 0)
    repo_dir = Path(state["repo_dir"])
    if from_stage is not None:
        snap = repo_dir / ".factory/state/compact_pr_snap.json"
        if ctl.get("stage") == "compact-pr" and from_stage in ("publish", "watch") and snap.exists():
            raise ValueError("interrupted compact-pr has unverified edits; resume compact-pr or use --from verify")
        if from_stage != "compact-pr":
            snap.unlink(missing_ok=True)
        ctl.update(stage=from_stage, iter=0)
        if from_stage in ("design", "acceptance", "code", "verify"):
            ctl["verified"] = False
            if from_stage in ("design", "acceptance"):
                ctl["review_loops"] = 0
            (repo_dir / cfg["guardrails"]["review_verdict"]["path"]).unlink(missing_ok=True)
            if from_stage == "verify":
                (repo_dir / ".factory/state/check_cache.json").unlink(missing_ok=True)
        elif from_stage == "compact-pr":
            ctl["verified"] = True
    t = state["task"]
    task = Task(title=t["title"], goal=t["goal"], source=t["source"],
                repo=t.get("repo"), issue_number=t.get("issue_number"), issue_url=t.get("issue_url"))
    return Factory(cfg, repo_dir, task, run_id=run_id, state=state,
                   no_push=no_push, no_watch=no_watch).run()


_LOC_RE = re.compile(r"^\s*`?([A-Za-z0-9_./\\-]+\.[A-Za-z0-9_+-]+):(\d+)(?:-\d+)?`?\s*$")


def _diff_right_lines(diff_text: str) -> dict[str, set[int]]:
    """Return {path: {right-side line numbers commentable in PR diff hunks}}."""
    out: dict[str, set[int]] = {}
    cur, lineno = None, 0
    for raw in (diff_text or "").splitlines():
        if raw.startswith("+++ b/"):
            cur = raw[6:]
            out.setdefault(cur, set())
        elif raw.startswith("+++ "):
            cur = None
        elif cur and raw.startswith("@@ "):
            m = re.search(r"\+(\d+)", raw)
            lineno = int(m.group(1)) if m else 0
        elif cur and lineno > 0:
            if raw.startswith(("+", " ")):
                out[cur].add(lineno)
                lineno += 1
            elif not raw.startswith(("-", "\\")):
                lineno = 0
    return out


def _parse_location(loc: str) -> tuple[str, int] | None:
    m = _LOC_RE.match(str(loc or "").strip())
    if not m:
        return None
    path = m.group(1).replace("\\", "/").lstrip("./")
    return path, int(m.group(2))


def _format_pr_review(review: dict, *, diff_lines: dict[str, set[int]]) -> tuple[str, list[dict], str]:
    """Build (review_body, inline_comments, fallback_body) from `.factory/review.json`."""
    verdict = str(review.get("verdict") or "minor").lower().strip()
    label = {"approve": "Approve", "minor": "Minor Comments", "critical": "Bugs / Changes Needed",
             "redesign": "Redesign Needed"}.get(verdict, verdict.title())
    summary = str(review.get("summary") or "").strip()
    crits = review.get("critical") or review.get("issues") or []
    comms = list(review.get("minor") or []) + list(review.get("comments") or [])
    vals = [v for v in (review.get("validation") or []) if isinstance(v, dict) and v.get("cmd")]
    checks = review.get("checks") if isinstance(review.get("checks"), dict) else {}

    inline: list[dict] = []
    crit_body, crit_all, comm_body, comm_all = [], [], [], []

    for item in crits:
        if isinstance(item, dict):
            area, loc = str(item.get("area") or "bug").strip(), str(item.get("location") or "").strip()
            detail = str(item.get("detail") or item.get("message") or "").strip()
            full_line = f"- **{area}**" + (f" (`{loc}`)" if loc else "") + f": {detail}"
            crit_all.append(full_line)
            parsed = _parse_location(loc)
            if parsed and parsed[1] in diff_lines.get(parsed[0], set()):
                inline.append({"path": parsed[0], "line": parsed[1], "side": "RIGHT",
                               "body": f"**[Bug · {area}]** {detail}"})
                crit_body.append(f"- **{area}** (`{parsed[0]}:{parsed[1]}` — see inline comment)")
            else:
                crit_body.append(full_line)
        elif txt := str(item or "").strip():
            crit_all.append(f"- {txt}")
            crit_body.append(f"- {txt}")

    for item in comms:
        if isinstance(item, dict):
            loc = str(item.get("location") or "").strip()
            detail = str(item.get("detail") or item.get("message") or "").strip()
            if not detail:
                continue
            full_line = (f"- `{loc}`: {detail}" if loc else f"- {detail}")
            comm_all.append(full_line)
            parsed = _parse_location(loc)
            if parsed and parsed[1] in diff_lines.get(parsed[0], set()):
                inline.append({"path": parsed[0], "line": parsed[1], "side": "RIGHT",
                               "body": f"**[Comment]** {detail}"})
            else:
                comm_body.append(full_line)
        elif txt := str(item or "").strip():
            comm_all.append(f"- {txt}")
            comm_body.append(f"- {txt}")

    def _assemble(c_lines: list[str], m_lines: list[str]) -> str:
        parts = [f"### PR Review: {label}"]
        if summary:
            parts.append(summary)
        if vals:
            v_lines = [f"- {'PASS' if v.get('passed') else 'FAIL'}: `{v['cmd']}`" + (f" — {v['note']}" if v.get("note") else "") for v in vals]
            parts.append("#### Local Validation\n" + "\n".join(v_lines))
        if c_lines:
            parts.append("#### Bugs / Critical Issues\n" + "\n".join(c_lines))
        if m_lines:
            parts.append("#### Comments\n" + "\n".join(m_lines))
        if checks:
            chk_lines = [f"- **{k}**: {v}" for k, v in checks.items()]
            parts.append("<details><summary>Review area breakdown</summary>\n\n" + "\n".join(chk_lines) + "\n\n</details>")
        parts.append(FACTORY_COMMENT_MARKER)
        return "\n\n".join(parts)

    return _assemble(crit_body, comm_body), inline, _assemble(crit_all, comm_all)


def _adopt_pr(target: str, cfg: dict, *, prefix: str, repo_dir: Path | None = None,
              skip_closed: bool = False) -> tuple[GitHub, dict, dict, Path, Task, str, dict | None]:
    """Fetch PR metadata, check out PR head into a worktree, and compute merge-base."""
    ref = parse_pr_target(target)
    if not ref:
        raise ValueError(f"Invalid PR target (expected PR URL or owner/repo#N): {target}")
    repo, num = ref
    gh = GitHub(cfg["github"]["command"], repo=repo, cwd=repo_dir)
    pr = gh.pr_view(repo, num)
    pr_url = pr.get("url") or f"https://github.com/{repo}/pull/{num}"
    if skip_closed and pr.get("state") in ("MERGED", "CLOSED"):
        log(f"PR {pr_url} is already {pr.get('state')} -- nothing to do.", level="warning")
        early = {"run_id": "", "status": "completed", "ctl": {**control.start(), "stage": "done", "verified": True},
                 "pr": {"url": pr_url, "number": num}}
        return gh, pr, {}, Path(), Task(title="", goal="", source=""), "", early

    title = pr.get("title") or f"PR #{num}"
    goal = f"# {title}\n\nPull Request: {repo}#{num} ({pr_url})\n\n{fence_untrusted(pr.get('body') or '', f'github-pr:{repo}#{num}')}"
    task = Task(title=title, goal=goal, source=f"{repo}#{num}", repo=repo, issue_url=pr_url)
    run_id = _alloc_run_id(cfg, f"{prefix}-{num}-{title}")
    rdir = repo_dir.resolve() if repo_dir else acquire_repo(repo, cfg, run_id=run_id)
    git = Git(rdir, cfg["publish"]["exclude_from_commit"])

    base_ref, head_ref = pr.get("baseRefName") or cfg["publish"]["base"] or "main", pr.get("headRefName") or f"pr-{num}"
    h_owner, h_name = (pr.get("headRepositoryOwner") or {}).get("login") or "", (pr.get("headRepository") or {}).get("name") or ""
    head_repo = f"{h_owner}/{h_name}" if (h_owner and h_name) else repo
    default_remote = cfg["publish"]["remote"]
    remotes = {r: (git.remote_repo(r) or "").lower() for r in (default_remote, "upstream")}
    base_remote = "upstream" if remotes["upstream"] == repo.lower() else default_remote
    push_remote = next((r for r, slug in remotes.items() if slug == head_repo.lower()), None) or (
        default_remote if git._run("ls-remote", "--heads", default_remote, head_ref, check=False) else f"https://github.com/{head_repo}.git"
    )
    try:
        git._run("fetch", push_remote, head_ref)
    except RuntimeError:
        git._run("fetch", base_remote, f"pull/{num}/head")
    try:
        git._run("checkout", "-B", head_ref, "FETCH_HEAD")
    except RuntimeError:
        git._run("checkout", "-B", f"{prefix}/{run_id}", "FETCH_HEAD")
    git._run("fetch", base_remote, base_ref, check=False)
    base_sha = git._run("merge-base", f"{base_remote}/{base_ref}", "HEAD", check=False) or git._run("merge-base", base_ref, "HEAD", check=False) or git.head()
    state = {
        "run_id": run_id, "created_at": now_iso(), "status": "running",
        "repo_dir": str(rdir), "repo": repo, "base": base_ref, "base_sha": base_sha,
        "published_sha": git.head(), "branch": head_ref, "push_remote": push_remote,
        "task": {"title": task.title, "goal": task.goal, "source": task.source,
                 "repo": task.repo, "issue_number": task.issue_number, "issue_url": task.issue_url},
        "ctl": control.start(), "pr": {"url": pr_url, "number": num}, "seen_comments": [], "history": [],
    }
    return gh, pr, state, rdir, task, run_id, None


def watch_pr(target: str, cfg: dict, *, repo_dir: Path | None = None,
             prompt: str | None = None, no_push: bool = False, no_watch: bool = False) -> dict:
    """Attach the factory to an existing GitHub pull request to watch or revise it."""
    _, _, state, rdir, task, run_id, early = _adopt_pr(target, cfg, prefix="watch", repo_dir=repo_dir, skip_closed=True)
    if early is not None:
        return early
    if prompt:
        write_text(rdir / ".factory/feedback.md", prompt.strip() + "\n")
    state["ctl"] = {**control.start(), "rev": 1} if prompt else {**control.start(), "stage": "watch", "verified": True}
    return Factory(cfg, rdir, task, run_id=run_id, state=state, no_push=no_push, no_watch=no_watch).run()


def review_pr(target: str, cfg: dict, *, repo_dir: Path | None = None,
              prompt: str | None = None, no_post: bool = False) -> dict:
    """Review and locally validate an existing GitHub PR without pushing code changes; post bugs & comments."""
    gh, pr, state, rdir, task, run_id, _ = _adopt_pr(target, cfg, prefix="review", repo_dir=repo_dir, skip_closed=False)
    state["ctl"] = {**control.start(), "stage": "verify"}
    return Factory(cfg, rdir, task, run_id=run_id, state=state, no_push=True, no_watch=True).review_only(
        gh=gh, pr_info=pr, prompt=prompt, no_post=no_post,
    )
