"""Skill tracking, evals, grading and curation.

Signals, kept in a SQLite ledger under FACTORY_HOME:
  usage     skill invocations from factory phases plus a scan of every Copilot session on this machine
  outcomes  whether each factory phase reached its goal (checked by the factory, not by the agent)
  evals     each skill's evals.json cases, run with the skill in an isolated sandbox, once per skill version
  feedback  the agents' retrospective notes: shown to the curator, not scored (self-ratings cluster near 4/5)
score = mean(eval pass rate, success rate of the phases that used the skill) -> observe | keep | promote | update | discard
Generated skills are curated by one agent call per run (fix from notes, merge overlaps). Seed skills ship with the
factory and are only reported. A skill's version is bumped whenever its content changes, which re-arms its evals.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from . import proofkit as pk
from .config import FACTORY_ROOT, copilot_home, seed_skills_dir
from .copilot import parse_events
from .memory import _fm, render
from .metrics import MetricsRecorder, finish_result
from .util import log, now_iso, read_json, read_text, write_json, write_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_usage(id INTEGER PRIMARY KEY, ts TEXT, session_id TEXT, run_id TEXT, phase TEXT,
    skill TEXT, source TEXT, path TEXT, via TEXT, origin TEXT, UNIQUE(session_id, skill));
CREATE TABLE IF NOT EXISTS skills_loaded(session_id TEXT PRIMARY KEY, ts TEXT, run_id TEXT, phase TEXT, skills TEXT);
CREATE TABLE IF NOT EXISTS skill_feedback(id INTEGER PRIMARY KEY, ts TEXT, run_id TEXT, phase TEXT, attempt TEXT,
    session_id TEXT, skill TEXT, helpful REAL, worked INTEGER, notes TEXT);
CREATE TABLE IF NOT EXISTS phase_outcomes(session_id TEXT PRIMARY KEY, ts TEXT, run_id TEXT, phase TEXT, attempt TEXT,
    success INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS eval_results(id INTEGER PRIMARY KEY, ts TEXT, batch TEXT, skill TEXT, version INTEGER,
    case_id TEXT, passed INTEGER, invoked INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS skill_actions(id INTEGER PRIMARY KEY, ts TEXT, skill TEXT, action TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS scan_state(path TEXT PRIMARY KEY, size INTEGER, mtime REAL);
"""


# ====================================================================== ledger

class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def q(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return list(self.db.execute(sql, tuple(args)))

    def add(self, table: str, row: dict, verb: str = "INSERT") -> int:
        """Insert one row; `verb` picks the conflict rule (INSERT OR IGNORE / INSERT OR REPLACE)."""
        cur = self.db.execute(f"{verb} INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})",
                              tuple(row.values()))
        self.db.commit()
        return max(cur.rowcount, 0)

    def record_agent_result(self, res: Any, run_id: str | None, phase: str | None, origin: str = "factory",
                            verb: str = "INSERT OR REPLACE") -> int:
        n = sum(self.add("skill_usage", {"ts": s.get("ts") or now_iso(), "session_id": res.session_id, "run_id": run_id,
                                         "phase": phase, "skill": s["name"], "source": s.get("source"),
                                         "path": s.get("path"), "via": s.get("via"), "origin": origin}, verb)
                for s in res.skills_invoked)
        if res.skills_loaded:
            self.add("skills_loaded", {"session_id": res.session_id, "ts": now_iso(), "run_id": run_id, "phase": phase,
                                       "skills": json.dumps(sorted(set(res.skills_loaded)))}, verb)
        return n

    def record_outcome(self, session_id: str, run_id: str, phase: str, attempt: str, success: bool, detail: str = "") -> None:
        self.add("phase_outcomes", {"session_id": session_id, "ts": now_iso(), "run_id": run_id, "phase": phase,
                                    "attempt": attempt, "success": int(bool(success)), "detail": detail}, "INSERT OR REPLACE")

    def record_feedback(self, retro: dict) -> None:
        for s in retro.get("skills_used", []):
            self.add("skill_feedback", {"ts": now_iso(), "run_id": retro["run_id"], "phase": retro["phase"],
                                        "attempt": retro["attempt"], "session_id": retro["session_id"], "skill": s["name"],
                                        "helpful": s["helpful"], "worked": int(bool(s["worked"])), "notes": s.get("notes", "")})

    def record_action(self, skill: str, action: str, **detail: Any) -> dict:
        self.add("skill_actions", {"ts": now_iso(), "skill": skill, "action": action, "detail": json.dumps(detail)})
        return {"skill": skill, "action": action, **detail}


# ====================================================================== cross-session scan

@dataclass
class _Scanned:
    session_id: str
    skills_invoked: list
    skills_loaded: list


def scan_sessions(ledger: Ledger, home: Path | None = None, full: bool = False) -> dict:
    """Index skill usage from every Copilot session on this machine ($COPILOT_HOME/session-state/*/events.jsonl)."""
    root = (home or copilot_home()) / "session-state"
    stats = {"sessions": 0, "scanned": 0, "invocations": 0}
    for events in root.glob("*/events.jsonl") if root.exists() else []:
        stats["sessions"] += 1
        st = events.stat()
        prev = ledger.q("SELECT size, mtime FROM scan_state WHERE path=?", [str(events)])
        if not full and prev and (prev[0]["size"], prev[0]["mtime"]) == (st.st_size, st.st_mtime):
            continue
        try:
            with events.open(encoding="utf-8", errors="replace") as fh:
                info = parse_events(line for line in fh if "skill" in line)
        except OSError:
            continue
        stats["scanned"] += 1
        found = _Scanned(events.parent.name, info["skills_invoked"], info["skills_loaded"])
        stats["invocations"] += ledger.record_agent_result(found, None, None, "scan", "INSERT OR IGNORE")
        ledger.add("scan_state", {"path": str(events), "size": st.st_size, "mtime": st.st_mtime}, "INSERT OR REPLACE")
    return stats


# ====================================================================== catalog + versions

@dataclass
class SkillInfo:
    name: str
    dir: Path | None
    description: str
    origin: str  # seed | generated | personal | unknown
    meta: dict = field(default_factory=dict)
    meta_path: Path | None = None

    @property
    def managed(self) -> bool:
        return self.origin in ("seed", "generated")


def parse_skill_md(path: Path) -> dict:
    m = re.match(r"^---\s*\n(.*?)\n---", read_text(path, "") or "", re.S)
    return {k.strip(): v.strip().strip("'\"") for k, _, v in
            (ln.partition(":") for ln in (m.group(1).splitlines() if m else []) if ":" in ln and ln[:1] not in " \t")}


def content_digest(skill_dir: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(skill_dir.rglob("*")):
        if p.is_file() and p.name != "meta.json":
            h.update(f"{p.relative_to(skill_dir).as_posix()}\0{pk.digest_file(p)}\n".encode())
    return h.hexdigest()


def catalog(home: Path, root: Path = FACTORY_ROOT) -> dict[str, SkillInfo]:
    found: dict[str, SkillInfo] = {}
    for base, origin in ((seed_skills_dir(root), "seed"), (home / "skills", "generated"),
                         (copilot_home() / "skills", "personal")):
        for md in sorted(base.glob("*/SKILL.md")) if base.exists() else []:
            fm = parse_skill_md(md)
            name = fm.get("name") or md.parent.name
            if name in found:
                continue
            # Seed skills live in the factory checkout: their bookkeeping stays in the factory home.
            mpath = {"seed": home / "skills-meta" / f"{name}.json", "generated": md.parent / "meta.json"}.get(origin)
            meta = (read_json(mpath) or {}) if mpath else {}
            if mpath:
                for k, v in {"origin": origin, "status": "active" if origin == "seed" else "candidate", "version": 1,
                             "created": now_iso(), "history": []}.items():
                    meta.setdefault(k, v)
            found[name] = SkillInfo(name, md.parent, fm.get("description", ""), origin, meta, mpath)
    return found


def ensure_meta(cat: dict[str, SkillInfo]) -> None:
    """Write missing meta files and bump the version of every managed skill whose content changed."""
    for info in cat.values():
        if not (info.managed and info.meta_path and info.dir):
            continue
        digest, old = content_digest(info.dir), info.meta.get("digest")
        if old == digest and info.meta_path.exists():
            continue
        if old and old != digest:
            info.meta["version"] = int(info.meta["version"]) + 1
            info.meta["history"].append({"ts": now_iso(), "action": "changed", "version": info.meta["version"]})
        info.meta["digest"] = digest
        write_json(info.meta_path, info.meta)


def set_status(info: SkillInfo, status: str, why: str) -> None:
    info.meta["status"] = status
    info.meta["history"].append({"ts": now_iso(), "action": status, "detail": why})
    write_json(info.meta_path, info.meta)


def archive(info: SkillInfo, home: Path, tag: str) -> Path:
    dest = home / "skills-archive" / info.name / f"v{info.meta.get('version', 1)}-{tag}-{datetime.now():%Y%m%d%H%M%S}"
    shutil.copytree(info.dir, dest)
    return dest


# ====================================================================== grading

@dataclass
class Grade:
    skill: str
    origin: str
    managed: bool
    status: str
    uses: int
    rating: float | None         # agents' self-rating, mean of (helpful/5 + worked) / 2: shown, not scored
    phase_success: float | None  # share of factory phases that used the skill and reached their goal
    eval_pass: float | None      # latest eval batch
    evidence: int                # phase outcomes + eval cases
    score: float | None          # mean of phase_success and eval_pass
    recommendation: str
    reasons: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _mean(xs: list[float]) -> float | None:
    return round(sum(xs) / len(xs), 3) if xs else None


def grade_all(ledger: Ledger, cat: dict[str, SkillInfo], scfg: dict) -> list[Grade]:
    min_ev, keep_t, upd_t = scfg["min_evidence"], scfg["keep_threshold"], scfg["update_threshold"]
    usage: dict[str, set[str]] = {}
    for r in ledger.q("SELECT skill, session_id FROM skill_usage"):
        usage.setdefault(r["skill"], set()).add(r["session_id"])
    outcomes = {r["session_id"]: r["success"] for r in ledger.q("SELECT session_id, success FROM phase_outcomes")}
    feedback: dict[str, list] = {}
    for r in ledger.q("SELECT * FROM skill_feedback"):
        feedback.setdefault(r["skill"], []).append(r)
    evals: dict[str, list] = {}
    for r in ledger.q("SELECT * FROM eval_results e WHERE batch = (SELECT MAX(batch) FROM eval_results WHERE skill = e.skill)"):
        evals.setdefault(r["skill"], []).append(r)

    grades = []
    for name in sorted(set(cat) | set(usage) | set(feedback) | set(evals)):
        info = cat.get(name) or SkillInfo(name, None, "", "unknown")
        fb, ev = feedback.get(name, []), evals.get(name, [])
        notes = [f"[{r['phase']}] {r['notes']}" for r in fb if r["notes"] and (not r["worked"] or r["helpful"] <= 2)]
        notes += [f"[eval {r['case_id']}] failed: {', '.join(json.loads(r['detail'] or '{}').get('failed', []))}"
                  for r in ev if not r["passed"]]
        phases = [outcomes[s] for s in usage.get(name, ()) if s in outcomes]
        phase_success, eval_pass = _mean(phases), _mean([r["passed"] for r in ev])
        score = _mean([x for x in (phase_success, eval_pass) if x is not None])
        evidence = len(phases) + len(ev)
        status = info.meta.get("status", "active") if info.managed else "external"
        if score is None or evidence < min_ev:
            rec, why = "observe", f"insufficient evidence ({evidence}/{min_ev})"
        elif score >= keep_t:
            rec, why = ("promote" if status == "candidate" else "keep"), ""
        elif score >= upd_t:
            rec, why = "update", f"score {score:.2f} below keep threshold {keep_t}"
        else:
            rec, why = "discard", f"score {score:.2f} below update threshold {upd_t}"
        grades.append(Grade(name, info.origin, info.managed, status, len(usage.get(name, ())),
                            _mean([(r["helpful"] / 5.0 + r["worked"]) / 2 for r in fb]),
                            phase_success, eval_pass, evidence, score, rec, [why] if why else [], notes[:20]))
    return grades


def _pct(x: float | None, none: str = "-") -> str:
    return none if x is None else f"{x:.0%}"


def write_report(vault: Path, grades: list[Grade]) -> Path:
    """The only skills note: the factory's skills, their grades and what to fix; other Copilot skills on one line."""
    ours = sorted((g for g in grades if g.managed), key=lambda g: (g.recommendation, -(g.score or 0)))
    other = sorted((g for g in grades if not g.managed), key=lambda g: (-g.uses, g.skill))
    rows = ["| Skill | Origin | Uses | Phases succeeded | Evals passed | Self-rating | Score | Recommendation |",
            "|---|---|---|---|---|---|---|---|"]
    rows += [f"| `{g.skill}` | {g.origin} | {g.uses} | {_pct(g.phase_success)} | {_pct(g.eval_pass)} | {_pct(g.rating)} | "
             f"{'-' if g.score is None else f'{g.score:.2f}'} | **{g.recommendation}** {'; '.join(g.reasons)} |"
             for g in ours]
    fixes = [f"- `{g.skill}` {n}" for g in ours for n in g.notes]
    return write_text(vault / "Skills" / "Skills Report.md", "\n".join([
        _fm({"type": "skills-report", "updated": now_iso(), "tags": ["factory/skills"]}), "# Skills report", "",
        "Score = mean(phases succeeded, evals passed); self-ratings are shown, not scored. Seed skills marked "
        "update/discard need a human edit.", "", *rows,
        *(["", "## What to fix", *fixes] if fixes else []),
        *(["", "Other skills seen in Copilot sessions (uses): " + " · ".join(f"`{g.skill}` {g.uses}" for g in other)]
          if other else []), ""]))


def print_grades(grades: list[Grade]) -> None:
    print(f"{'skill':32} {'origin':10} {'uses':>4} {'phases':>6} {'evals':>6} {'score':>6} {'self':>5}  recommendation")
    for g in sorted(grades, key=lambda g: (g.recommendation, g.skill)):
        print(f"{g.skill[:32]:32} {g.origin:10} {g.uses:>4} {_pct(g.phase_success):>6} {_pct(g.eval_pass):>6} "
              f"{'-' if g.score is None else f'{g.score:.2f}':>6} {_pct(g.rating):>5}  {g.recommendation}")


# ====================================================================== evals

def load_cases(skill_dir: Path) -> list[dict]:
    data = read_json(skill_dir / "evals.json")
    data = data.get("cases") if isinstance(data, dict) else data
    return [c for c in (data or []) if isinstance(c, dict) and c.get("id") and c.get("prompt")]


def evaluate_checks(checks: list[dict], sandbox: Path, output: str, invoked: bool) -> list[str]:
    """Deterministic checks of an eval case; returns what failed."""
    failed = []
    for chk in checks or []:
        kind, target = chk.get("type"), chk.get("target", "output")
        text = output if target == "output" else (read_text(sandbox / target.split(":", 1)[-1], "") or "")
        if kind == "file_exists" and not (sandbox / chk["path"]).exists():
            failed.append(f"missing {chk['path']}")
        elif kind == "regex" and not re.search(chk["pattern"], text, re.M | re.I):
            failed.append(f"/{chk['pattern']}/ not in {target}")
        elif kind == "not_regex" and re.search(chk["pattern"], text, re.M | re.I):
            failed.append(f"/{chk['pattern']}/ unexpectedly in {target}")
        elif kind == "json_valid" and read_json(sandbox / chk["path"]) is None:
            failed.append(f"{chk['path']} is not valid JSON")
        elif kind == "command":
            res = pk.run(chk["command"], sandbox, timeout=float(chk.get("timeout_sec", 300)))
            if res["code"] != int(chk.get("expect_exit", 0)):
                failed.append(f"`{chk['command']}` exit {res['code']}: {pk.tail(res['out'], 300)}")
        elif kind == "skill_invoked" and not invoked:
            failed.append("skill was not loaded")
    return failed


def needs_eval(ledger: Ledger, cat: dict[str, SkillInfo]) -> list[str]:
    """Managed skills with eval cases and no eval result for their current version (generated skills first)."""
    done = {(r["skill"], r["version"]) for r in ledger.q("SELECT DISTINCT skill, version FROM eval_results")}
    todo = [i for i in cat.values() if i.managed and i.dir and load_cases(i.dir)
            and (i.name, int(i.meta.get("version", 1))) not in done]
    return [i.name for i in sorted(todo, key=lambda i: (i.origin != "generated", i.name))]


def run_evals(runner: Any, ledger: Ledger, cat: dict[str, SkillInfo], home: Path, names: list[str], *,
              metrics_context: dict | None = None) -> list[dict]:
    batch, results = datetime.now().strftime("%Y%m%d%H%M%S%f") + "-" + uuid.uuid4().hex, []
    targets = [cat[n] for n in names if n in cat and cat[n].dir and load_cases(cat[n].dir)]
    log(f"skills: running evals for {', '.join(i.name for i in targets) or 'none'}")
    for info in targets:
        skillset = home / "evals" / batch / "skillsets" / info.name
        shutil.copytree(info.dir, skillset / info.name, ignore=shutil.ignore_patterns("evals.json", "meta.json", "fixtures"))
        for case in load_cases(info.dir):
            sandbox = home / "evals" / batch / "runs" / info.name / case["id"] / "work"
            sandbox.mkdir(parents=True)
            if case.get("fixture") and (info.dir / case["fixture"]).is_dir():
                shutil.copytree(info.dir / case["fixture"], sandbox, dirs_exist_ok=True)
            pk.run(["git", "init", "-q"], sandbox)  # own git root: no other project skills leak in
            res = runner.run(case["prompt"], cwd=sandbox, log_path=sandbox.parent / "eval.jsonl", add_dirs=[],
                             skill_dirs=[str(skillset)], label=f"eval {info.name}/{case['id']}",
                             metrics_context={**(metrics_context or {}), "phase": "eval", "skill": info.name,
                                              "version": int(info.meta.get("version", 1)),
                                              "case": case["id"], "batch": batch},
                             timeout_min=float(case.get("timeout_min", 15)))
            invoked = info.name in res.skill_names
            failed = evaluate_checks(case.get("checks", []), sandbox, res.final_message, invoked)
            finish_result(home, res, {"outcome": "fail" if failed else "ok",
                                      "causes": ["evidence_failed"] if failed else [],
                                      "failed_checks": failed, "invoked": invoked})
            ledger.add("eval_results", {"ts": now_iso(), "batch": batch, "skill": info.name,
                                        "version": int(info.meta.get("version", 1)), "case_id": case["id"],
                                        "passed": int(not failed), "invoked": int(invoked), "detail": json.dumps(
                                            {"failed": failed, "session": res.session_id, "exit": res.exit_code})})
            results.append({"skill": info.name, "case": case["id"], "passed": not failed, "invoked": invoked,
                            "failed": failed})
            log(f"eval {info.name}/{case['id']}: {'PASS' if not failed else 'FAIL'}"
                f"{' (skill loaded)' if invoked else ''} {'; '.join(failed)}")
    return results


# ====================================================================== curation

def curate(runner: Any, ledger: Ledger, cat: dict[str, SkillInfo], grades: list[Grade], home: Path, cfg: dict,
           work_dir: Path, *, metrics_context: dict | None = None) -> list[dict]:
    """Discard/promote generated skills by grade, then one curator call fixes the `update` ones and merges overlaps.
    The call is skipped while nothing needs an update and the generated catalog is unchanged since the last one."""
    by = {g.skill: g for g in grades}
    gen = {n: i for n, i in cat.items() if i.origin == "generated" and i.dir and i.dir.exists()}
    actions = []
    for name, info in list(gen.items()):
        g = by.get(name)
        if g and g.recommendation == "discard":
            dest = archive(info, home, "discarded")
            shutil.rmtree(info.dir)
            del gen[name]
            actions.append(ledger.record_action(name, "discard", archived=str(dest), reasons=g.reasons))
        elif g and g.recommendation == "promote":
            set_status(info, "active", f"score {g.score}")
            actions.append(ledger.record_action(name, "promote", score=g.score))
    updates = [by[n] for n in gen if n in by and by[n].recommendation == "update"]
    state_path = home / "curation" / "last.json"
    state = {n: i.meta.get("digest") for n, i in sorted(gen.items())}
    if not gen or (not updates and (len(gen) < 2 or read_json(state_path) == state)):
        write_json(state_path, state)
        return actions
    for info in gen.values():
        archive(info, home, "pre-curate")
    fmt = lambda i: (f"- `{i.name}` ({i.origin}, v{i.meta.get('version', 1)}, `{i.dir}`): {i.description}"  # noqa: E731
                     + (f"\n  grade: {by[i.name].recommendation}, score {by[i.name].score}" if i.name in by else ""))
    upd = "\n".join(f"- `{g.skill}`: {'; '.join(g.reasons)}\n" + "\n".join(f"  - {n}" for n in g.notes)
                    for g in updates) or "- (none)"
    brief = write_text(work_dir / "briefs" / "curate.md", render(
        "curate.md", skills_home=home / "skills", generated="\n".join(fmt(i) for i in gen.values()),
        seeds="\n".join(fmt(i) for i in cat.values() if i.origin == "seed") or "- (none)", updates=upd))
    res = runner.run(f"Read the skill curation brief at {brief} and carry it out.", cwd=home,
                     log_path=work_dir / "logs" / "curate.jsonl", label="curate skills",
                     metrics_context={**(metrics_context or {}), "phase": "curate"}, **cfg["phases"]["curate"])
    after = {n: i for n, i in catalog(home).items() if i.origin == "generated"}
    ensure_meta(after)
    for name, info in gen.items():
        if name not in after:
            actions.append(ledger.record_action(name, "merged-away", session=res.session_id))
        elif after[name].meta["version"] != info.meta["version"]:
            actions.append(ledger.record_action(name, "update", version=after[name].meta["version"],
                                                session=res.session_id))
    for name in sorted(set(after) - set(gen)):
        actions.append(ledger.record_action(name, "created", session=res.session_id))
    finish_result(home, res, {"outcome": "ok" if res.ok else "fail",
                              "causes": [] if res.ok else ["agent_exit"], "actions": actions})
    recorder = MetricsRecorder(home)
    try:
        for action in actions:
            recorder.start({**(metrics_context or {}), "phase": "curate", "step": "skill_action",
                            "parent_id": res.operation_id, "shared_cost_owner": res.operation_id,
                            "skill": action["skill"], "duration_basis": "shared_maintenance",
                            "outcome": "ok", "action": action["action"]})
    finally:
        recorder.close()
    if res.ok:
        write_json(state_path, {n: i.meta.get("digest") for n, i in sorted(after.items())})
    else:
        raise RuntimeError(f"the curator agent exited with code {res.exit_code}")
    return actions
