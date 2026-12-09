"""Skill tracking, grading, evals and curation.

Evidence (all stored in a SQLite ledger under FACTORY_HOME):
  * usage      - skill.invoked events from every Copilot session (factory runs + a scan of all sessions)
  * outcomes   - whether each factory phase achieved its goal (checked by the factory, not the agent)
  * evals      - each skill's evals.json cases run with the skill (optionally also without it, for A/B)
  * feedback   - what agents said in their retrospectives (helpful 0-5, worked, notes): shown to the curator,
                 NOT scored, because self-ratings cluster around 4/5 whatever happened
Score = mean(eval pass rate, success rate of the phases that used the skill)
     -> keep / promote / update / discard / observe.
Merges are proposed by the curator agent, which reads the catalog.
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .config import FACTORY_ROOT, copilot_home, get, seed_skills_dir
from .copilot import parse_events
from .memory import _fm, render
from .util import extract_json, log, now_iso, read_json, read_text, run_cmd, write_json, write_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_usage(id INTEGER PRIMARY KEY, ts TEXT, session_id TEXT, run_id TEXT, phase TEXT,
    skill TEXT, source TEXT, path TEXT, via TEXT, origin TEXT, UNIQUE(session_id, skill));
CREATE TABLE IF NOT EXISTS skills_loaded(session_id TEXT PRIMARY KEY, ts TEXT, run_id TEXT, phase TEXT, skills TEXT);
CREATE TABLE IF NOT EXISTS skill_feedback(id INTEGER PRIMARY KEY, ts TEXT, run_id TEXT, phase TEXT, attempt TEXT,
    session_id TEXT, skill TEXT, helpful REAL, worked INTEGER, notes TEXT);
CREATE TABLE IF NOT EXISTS phase_outcomes(session_id TEXT PRIMARY KEY, ts TEXT, run_id TEXT, phase TEXT, attempt TEXT,
    success INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS skill_evals(id INTEGER PRIMARY KEY, ts TEXT, batch TEXT, skill TEXT, case_id TEXT,
    variant TEXT, passed INTEGER, score REAL, invoked INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS skill_grades(id INTEGER PRIMARY KEY, ts TEXT, skill TEXT, score REAL, confidence REAL,
    recommendation TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS skill_actions(id INTEGER PRIMARY KEY, ts TEXT, skill TEXT, action TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS scan_state(path TEXT PRIMARY KEY, size INTEGER, mtime REAL);
"""


# ====================================================================== ledger

class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def q(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return list(self.db.execute(sql, tuple(args)))

    def record_usage(self, session_id: str, skill: str, *, run_id: str | None = None, phase: str | None = None,
                     source: str | None = None, path: str | None = None, via: str | None = None,
                     origin: str = "factory", ts: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO skill_usage(ts, session_id, run_id, phase, skill, source, path, via, origin) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id, skill) DO UPDATE SET "
            "run_id=COALESCE(excluded.run_id, run_id), phase=COALESCE(excluded.phase, phase)",
            (ts or now_iso(), session_id, run_id, phase, skill, source, path, via, origin))
        self.db.commit()

    def record_loaded(self, session_id: str, skills: list[str], run_id: str | None = None, phase: str | None = None) -> None:
        if not skills:
            return
        self.db.execute("INSERT INTO skills_loaded VALUES(?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                        "run_id=COALESCE(excluded.run_id, run_id), phase=COALESCE(excluded.phase, phase), skills=excluded.skills",
                        (session_id, now_iso(), run_id, phase, json.dumps(sorted(set(skills)))))
        self.db.commit()

    def record_agent_result(self, res: Any, run_id: str, phase: str) -> None:
        for s in res.skills_invoked:
            self.record_usage(res.session_id, s["name"], run_id=run_id, phase=phase, source=s.get("source"),
                              path=s.get("path"), via=s.get("via"), ts=s.get("ts"))
        self.record_loaded(res.session_id, res.skills_loaded, run_id, phase)

    def record_feedback(self, retro: dict) -> None:
        for s in retro.get("skills_used", []):
            self.db.execute(
                "INSERT INTO skill_feedback(ts, run_id, phase, attempt, session_id, skill, helpful, worked, notes) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (now_iso(), retro["run_id"], retro["phase"], retro["attempt"], retro["session_id"], s["name"],
                 s["helpful"], int(bool(s["worked"])), s.get("notes", "")))
        self.db.commit()

    def record_outcome(self, session_id: str, run_id: str, phase: str, attempt: str, success: bool, detail: str = "") -> None:
        self.db.execute("INSERT INTO phase_outcomes VALUES(?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                        "success=excluded.success, detail=excluded.detail, ts=excluded.ts",
                        (session_id, now_iso(), run_id, phase, attempt, int(bool(success)), detail))
        self.db.commit()

    def record_eval(self, batch: str, skill: str, case_id: str, variant: str, passed: bool, score: float | None,
                    invoked: bool, detail: dict) -> None:
        self.db.execute("INSERT INTO skill_evals(ts, batch, skill, case_id, variant, passed, score, invoked, detail) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (now_iso(), batch, skill, case_id, variant, int(passed), score, int(invoked), json.dumps(detail)))
        self.db.commit()

    def record_grade(self, g: "Grade") -> None:
        self.db.execute("INSERT INTO skill_grades(ts, skill, score, recommendation, detail) VALUES(?,?,?,?,?)",
                        (now_iso(), g.skill, g.score, g.recommendation, json.dumps(asdict(g))))
        self.db.commit()

    def record_action(self, skill: str, action: str, detail: dict) -> None:
        self.db.execute("INSERT INTO skill_actions(ts, skill, action, detail) VALUES(?,?,?,?)",
                        (now_iso(), skill, action, json.dumps(detail)))
        self.db.commit()


# ====================================================================== cross-session scan

def scan_sessions(ledger: Ledger, home: Path | None = None, full: bool = False) -> dict:
    """Index skill usage from every Copilot session on this machine ($COPILOT_HOME/session-state/*/events.jsonl)."""
    root = (home or copilot_home()) / "session-state"
    stats = {"sessions": 0, "scanned": 0, "invocations": 0}
    if not root.exists():
        return stats
    for events in root.glob("*/events.jsonl"):
        stats["sessions"] += 1
        st = events.stat()
        prev = ledger.q("SELECT size, mtime FROM scan_state WHERE path=?", [str(events)])
        if not full and prev and prev[0]["size"] == st.st_size and prev[0]["mtime"] == st.st_mtime:
            continue
        session_id = events.parent.name
        try:
            with events.open(encoding="utf-8", errors="replace") as fh:
                info = parse_events(line for line in fh if "skill" in line or '"result"' in line)
        except OSError:
            continue
        stats["scanned"] += 1
        for inv in info["skills_invoked"]:
            cur = ledger.db.execute(
                "INSERT OR IGNORE INTO skill_usage(ts, session_id, run_id, phase, skill, source, path, via, origin) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (inv.get("ts") or now_iso(), session_id, None, None, inv["name"], inv.get("source"), inv.get("path"),
                 inv.get("via"), "scan"))
            stats["invocations"] += max(cur.rowcount, 0)
        if info["skills_loaded"]:
            ledger.db.execute("INSERT OR IGNORE INTO skills_loaded VALUES(?,?,?,?,?)",
                              (session_id, now_iso(), None, None, json.dumps(info["skills_loaded"])))
        ledger.db.execute("INSERT OR REPLACE INTO scan_state VALUES(?,?,?)", (str(events), st.st_size, st.st_mtime))
        ledger.db.commit()
    return stats


# ====================================================================== catalog

@dataclass
class SkillInfo:
    name: str
    dir: Path | None
    description: str
    body: str
    origin: str  # seed | generated | personal | unknown
    meta: dict = field(default_factory=dict)
    meta_path: Path | None = None

    @property
    def managed(self) -> bool:
        return self.origin in ("seed", "generated")


def parse_skill_md(path: Path) -> tuple[dict, str]:
    text = read_text(path, "") or ""
    fm: dict[str, str] = {}
    body = text
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if m:
        body = m.group(2)
        for line in m.group(1).splitlines():
            if ":" in line and not line.startswith((" ", "\t")):
                k, v = line.split(":", 1)
                fm[k.strip()] = v.strip().strip("'\"")
    return fm, body


def load_meta(meta_path: Path | None, origin: str) -> dict:
    meta = (read_json(meta_path) if meta_path else None) or {}
    meta.setdefault("origin", origin)
    meta.setdefault("status", "active" if origin == "seed" else "candidate")
    meta.setdefault("version", 1)
    meta.setdefault("created", now_iso())
    meta.setdefault("history", [])
    return meta


def meta_path_for(home: Path, skill_dir: Path, name: str, origin: str) -> Path | None:
    # Seed skills live in the factory checkout: keep their bookkeeping in the factory home instead.
    if origin == "seed":
        return home / "skills-meta" / f"{name}.json"
    return skill_dir / "meta.json" if origin == "generated" else None


def catalog(home: Path, root: Path = FACTORY_ROOT) -> dict[str, SkillInfo]:
    found: dict[str, SkillInfo] = {}
    sources = [(seed_skills_dir(root), "seed"), (home / "skills", "generated"), (copilot_home() / "skills", "personal")]
    for base, origin in sources:
        if not base.exists():
            continue
        for md in sorted(base.glob("*/SKILL.md")):
            fm, body = parse_skill_md(md)
            name = fm.get("name") or md.parent.name
            if name in found:
                continue
            mpath = meta_path_for(home, md.parent, name, origin)
            meta = load_meta(mpath, origin) if mpath else {}
            found[name] = SkillInfo(name, md.parent, fm.get("description", ""), body, origin, meta, mpath)
    return found


def ensure_meta(cat: dict[str, SkillInfo]) -> None:
    for info in cat.values():
        if info.managed and info.meta_path and not info.meta_path.exists():
            write_json(info.meta_path, info.meta)


# ====================================================================== grading

@dataclass
class Grade:
    skill: str
    origin: str
    managed: bool
    status: str
    uses: int
    available_sessions: int
    last_used: str | None
    rating: float | None         # agents' self-rating, mean of (helpful/5 + worked) / 2; informational only
    phase_success: float | None  # share of factory phases that used the skill and achieved their goal
    eval_pass: float | None      # latest eval batch, with the skill
    evidence: int                # phase outcomes + eval cases
    score: float | None          # mean of phase_success and eval_pass
    recommendation: str
    reasons: list[str] = field(default_factory=list)
    merge_with: str | None = None
    notes: list[str] = field(default_factory=list)


def _mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def grade_all(ledger: Ledger, cat: dict[str, SkillInfo], scfg: dict) -> list[Grade]:
    min_ev = int(scfg.get("min_evidence", 3))
    keep_t = float(scfg.get("keep_threshold", 0.7))
    upd_t = float(scfg.get("update_threshold", 0.45))

    usage: dict[str, set[str]] = {}
    last_used: dict[str, str] = {}
    for r in ledger.q("SELECT skill, session_id, ts FROM skill_usage"):
        usage.setdefault(r["skill"], set()).add(r["session_id"])
        if r["ts"] and r["ts"] > last_used.get(r["skill"], ""):
            last_used[r["skill"]] = r["ts"]
    available: dict[str, int] = {}
    for r in ledger.q("SELECT skills FROM skills_loaded"):
        for s in json.loads(r["skills"] or "[]"):
            available[s] = available.get(s, 0) + 1
    outcomes = {r["session_id"]: r["success"] for r in ledger.q("SELECT session_id, success FROM phase_outcomes")}
    feedback: dict[str, list[sqlite3.Row]] = {}
    for r in ledger.q("SELECT * FROM skill_feedback"):
        feedback.setdefault(r["skill"], []).append(r)
    evals: dict[str, list[sqlite3.Row]] = {}
    for r in ledger.q("SELECT * FROM skill_evals e WHERE batch = "
                      "(SELECT MAX(batch) FROM skill_evals WHERE skill = e.skill)"):
        evals.setdefault(r["skill"], []).append(r)

    grades: list[Grade] = []
    for name in sorted(set(cat) | set(usage) | set(feedback) | set(evals)):
        info = cat.get(name) or SkillInfo(name, None, "", "", "unknown")
        reasons: list[str] = []
        fb = feedback.get(name, [])
        rating = _mean([(r["helpful"] / 5.0 + r["worked"]) / 2 for r in fb])
        notes = [f"[{r['phase']}] {r['notes']}" for r in fb if r["notes"] and (not r["worked"] or r["helpful"] <= 2)]
        ev_with = [r for r in evals.get(name, []) if r["variant"] == "with"]
        ev_without = [r for r in evals.get(name, []) if r["variant"] == "without"]
        eval_pass = _mean([r["passed"] for r in ev_with])
        notes += [f"[eval {r['case_id']}] failed: {json.loads(r['detail'] or '{}').get('failed', '')}"
                  for r in ev_with if not r["passed"]]
        baseline = _mean([r["passed"] for r in ev_without])
        if eval_pass is not None and baseline is not None and eval_pass <= baseline:
            reasons.append(f"no eval lift: {eval_pass:.0%} with the skill vs {baseline:.0%} without")
        phases = [outcomes[s] for s in usage.get(name, ()) if s in outcomes]
        phase_success = _mean(phases)
        score = _mean([x for x in (phase_success, eval_pass) if x is not None])
        evidence = len(phases) + len(ev_with)
        status = info.meta.get("status", "active") if info.managed else "external"

        if score is None or evidence < min_ev:
            rec = "observe"
            reasons.append(f"insufficient evidence ({evidence}/{min_ev})")
        elif score >= keep_t:
            rec = "promote" if status == "candidate" else "keep"
        elif score >= upd_t:
            rec = "update"
            reasons.append(f"score {score:.2f} below keep threshold {keep_t}")
        else:
            rec = "discard"
            reasons.append(f"score {score:.2f} below update threshold {upd_t}")
        rnd = lambda x: None if x is None else round(x, 3)  # noqa: E731
        grades.append(Grade(name, info.origin, info.managed, status, len(usage.get(name, ())), available.get(name, 0),
                            last_used.get(name), rnd(rating), rnd(phase_success), rnd(eval_pass), evidence, rnd(score),
                            rec, reasons,
                            None, notes[:20]))
    return grades


# ====================================================================== reports

def _pct(x: float | None, none: str = "—") -> str:
    return none if x is None else f"{x:.0%}"


def write_skill_notes(vault: Path, grades: list[Grade]) -> Path:
    rows = ["| Skill | Origin | Status | Uses | Phases succeeded | Evals passed | Score | Self-rating | Recommendation |",
            "|---|---|---|---|---|---|---|---|---|"]
    for g in sorted(grades, key=lambda g: (g.recommendation, -(g.score or 0))):
        rows.append(f"| [[Skills/{g.skill}|{g.skill}]] | {g.origin} | {g.status} | {g.uses} | {_pct(g.phase_success)} | "
                    f"{_pct(g.eval_pass)} | {'—' if g.score is None else f'{g.score:.2f}'} | {_pct(g.rating)} | "
                    f"**{g.recommendation}**{f' → {g.merge_with}' if g.merge_with else ''} |")
        note = [
            _fm({"type": "skill", "skill": g.skill, "origin": g.origin, "status": g.status, "score": g.score,
                 "recommendation": g.recommendation, "updated": now_iso(), "tags": ["factory/skill", f"rec/{g.recommendation}"]}),
            f"# Skill: {g.skill}", "", f"- origin: {g.origin} · status: {g.status} · uses: {g.uses} sessions "
            f"(available in {g.available_sessions}) · last used: {g.last_used or '—'}",
            f"- score: {g.score} = mean(phases succeeded {_pct(g.phase_success)}, evals passed {_pct(g.eval_pass)}) "
            f"· evidence: {g.evidence}",
            f"- agents' self-rating (not scored): {_pct(g.rating)}",
            f"- recommendation: **{g.recommendation}**" + (f" into [[Skills/{g.merge_with}|{g.merge_with}]]" if g.merge_with else ""),
            "", "## Reasons", *([f"- {r}" for r in g.reasons] or ["- —"]),
            "", "## Negative feedback / failed evals", *([f"- {n}" for n in g.notes] or ["- —"]), "",
        ]
        write_text(vault / "Skills" / f"{g.skill}.md", "\n".join(note))
    report = [_fm({"type": "skills-report", "updated": now_iso(), "tags": ["factory/skills"]}),
              "# Skills report", "", f"Generated {now_iso()} from the skills ledger.", "", *rows, ""]
    return write_text(vault / "Skills" / "Skills Report.md", "\n".join(report))


def print_grades(grades: list[Grade]) -> None:
    print(f"{'skill':32} {'origin':10} {'uses':>4} {'phases':>6} {'evals':>6} {'score':>6} {'self':>5}  recommendation")
    for g in sorted(grades, key=lambda g: (g.recommendation, g.skill)):
        score = "-" if g.score is None else f"{g.score:.2f}"
        extra = f" -> {g.merge_with}" if g.merge_with else ""
        print(f"{g.skill[:32]:32} {g.origin:10} {g.uses:>4} {_pct(g.phase_success, '-'):>6} {_pct(g.eval_pass, '-'):>6} "
              f"{score:>6} {_pct(g.rating, '-'):>5}  {g.recommendation}{extra}")


# ====================================================================== evals

def load_cases(skill_dir: Path) -> list[dict]:
    data = read_json(skill_dir / "evals.json")
    if isinstance(data, dict):
        data = data.get("cases")
    return [c for c in (data or []) if isinstance(c, dict) and c.get("id") and c.get("prompt")]


def evaluate_checks(checks: list[dict], sandbox: Path, output: str, invoked: bool, variant: str) -> tuple[bool, list[str]]:
    failed: list[str] = []
    for chk in checks or []:
        kind = chk.get("type")
        target = chk.get("target", "output")
        text = output if target == "output" else (read_text(sandbox / target.split(":", 1)[-1], "") or "")
        if kind == "file_exists":
            if not (sandbox / chk["path"]).exists():
                failed.append(f"missing {chk['path']}")
        elif kind == "regex":
            if not re.search(chk["pattern"], text, re.M | re.I):
                failed.append(f"/{chk['pattern']}/ not in {target}")
        elif kind == "not_regex":
            if re.search(chk["pattern"], text, re.M | re.I):
                failed.append(f"/{chk['pattern']}/ unexpectedly in {target}")
        elif kind == "json_valid":
            if read_json(sandbox / chk["path"]) is None:
                failed.append(f"{chk['path']} is not valid JSON")
        elif kind == "command":
            res = run_cmd(chk["command"], cwd=sandbox, timeout=float(chk.get("timeout_sec", 300)))
            if res.code != int(chk.get("expect_exit", 0)):
                failed.append(f"`{chk['command']}` exit {res.code}")
        elif kind == "skill_invoked":
            if variant == "with" and not invoked:
                failed.append("skill was not loaded")
    return not failed, failed


def run_evals(runner: Any, ledger: Ledger, cat: dict[str, SkillInfo], home: Path, names: list[str] | None,
              variants: tuple[str, ...], cfg: dict) -> list[dict]:
    batch = now_iso()
    results = []
    targets = [cat[n] for n in (names or sorted(cat)) if n in cat and cat[n].dir and load_cases(cat[n].dir)]
    if not targets:
        log("no skills with evals.json found")
    for info in targets:
        skillset = home / "evals" / "skillsets" / info.name
        if skillset.exists():
            shutil.rmtree(skillset)
        shutil.copytree(info.dir, skillset / info.name, ignore=shutil.ignore_patterns("evals.json", "meta.json", "fixtures"))
        for case in load_cases(info.dir):
            for variant in variants:
                sandbox = home / "evals" / "runs" / info.name / case["id"] / variant
                if sandbox.exists():
                    shutil.rmtree(sandbox)
                sandbox.mkdir(parents=True)
                if case.get("fixture") and (info.dir / case["fixture"]).is_dir():
                    shutil.copytree(info.dir / case["fixture"], sandbox, dirs_exist_ok=True)
                # Own git root so project-level skill discovery cannot leak other factory skills in.
                subprocess.run(["git", "init", "-q"], cwd=sandbox, capture_output=True)
                res = runner.run(case["prompt"], cwd=sandbox, log_path=sandbox.parent / f"{variant}.jsonl",
                                 add_dirs=[], skill_dirs=[str(skillset)] if variant == "with" else [],
                                 label=f"eval {info.name}/{case['id']}/{variant}",
                                 timeout_min=float(case.get("timeout_min", 15)))
                invoked = info.name in res.skill_names
                ok, failed = evaluate_checks(case.get("checks", []), sandbox, res.final_message, invoked, variant)
                score = None
                if case.get("judge"):
                    score = judge(runner, cfg, info.name, case, sandbox, res.final_message, variant)
                    if score is None or score < float(case.get("judge_pass_score", get(cfg, "skills.eval_judge_pass_score", 4))):
                        ok = False
                        failed.append(f"judge score {score}")
                ledger.record_eval(batch, info.name, case["id"], variant, ok, score, invoked,
                                   {"failed": failed, "session": res.session_id, "exit": res.exit_code})
                results.append({"skill": info.name, "case": case["id"], "variant": variant, "passed": ok,
                                "invoked": invoked, "score": score, "failed": failed})
                log(f"eval {info.name}/{case['id']}/{variant}: {'PASS' if ok else 'FAIL'}"
                    f"{' (skill loaded)' if invoked else ''} {'; '.join(failed)}")
    return results


def judge(runner: Any, cfg: dict, skill: str, case: dict, sandbox: Path, output: str, variant: str) -> float | None:
    out_path = sandbox.parent / f"{variant}.judge.json"
    brief = sandbox.parent / f"{variant}.judge.md"
    write_text(brief, render("judge.md", skill=skill, case_prompt=case["prompt"], rubric=case["judge"],
                             output=output[-6000:], sandbox=sandbox, out_json=out_path))
    res = runner.run(f"Read the grading brief at {brief} and write the JSON verdict it asks for.", cwd=sandbox,
                     log_path=sandbox.parent / f"{variant}.judge.jsonl", add_dirs=[str(sandbox.parent)], skill_dirs=[],
                     agent=get(cfg, "phases.judge.agent"), model=get(cfg, "phases.judge.model"),
                     label=f"judge {skill}/{case['id']}/{variant}", timeout_min=10)
    data = read_json(out_path) or {}
    try:
        return float(data.get("score"))
    except (TypeError, ValueError):
        data = extract_json(res.final_message) or {}
        try:
            return float(data.get("score"))
        except (TypeError, ValueError):
            return None


# ====================================================================== curation

def _snapshot(info: SkillInfo, home: Path, tag: str) -> Path:
    dest = home / "skills-archive" / info.name / f"v{info.meta.get('version', 1)}-{tag}-{datetime.now().strftime('%Y%m%d%H%M%S')}"
    shutil.copytree(info.dir, dest)
    return dest


def _bump(info: SkillInfo, action: str, detail: str) -> None:
    if not info.meta_path:
        return
    meta = load_meta(info.meta_path, info.origin)
    meta["version"] = int(meta.get("version", 1)) + (0 if action == "promote" else 1)
    if action == "promote":
        meta["status"] = "active"
    meta["history"].append({"ts": now_iso(), "action": action, "detail": detail})
    write_json(info.meta_path, meta)


def propose_merges(runner: Any, cat: dict[str, SkillInfo], grades: list[Grade], home: Path, cfg: dict, apply: bool,
                   work_dir: Path) -> list[tuple[str, str, str]]:
    """Ask the curator agent which skills overlap. Skipped while the catalog is unchanged since its last review."""
    live = sorted(g.skill for g in grades if g.managed and g.recommendation != "discard"
                  and g.skill in cat and cat[g.skill].dir)
    if len(live) < 2 or all(cat[n].origin == "seed" for n in live):
        return []
    listing = "\n".join(f"- `{n}` ({cat[n].origin}, v{cat[n].meta.get('version', 1)}, `{cat[n].dir}`): "
                        f"{cat[n].description}" for n in live)
    seen_path = home / "curation" / "merge-review.json"
    if (read_json(seen_path) or {}).get("catalog") == listing:
        return []
    out = work_dir / "merges.json"
    out.unlink(missing_ok=True)
    brief = write_text(work_dir / "curate-merges.md", render("curate-merges.md", catalog=listing, out_json=out))
    res = runner.run(f"Read the skill curation brief at {brief} and carry it out.", cwd=work_dir,
                     log_path=work_dir / "logs" / "curate-merges.jsonl", agent=get(cfg, "phases.curate.agent"),
                     model=get(cfg, "phases.curate.model"), label="curate: find overlapping skills")
    data = read_json(out) or extract_json(res.final_message) or {}
    merges = data.get("merges") if isinstance(data, dict) else None
    proposals: list[tuple[str, str, str]] = []
    taken: set[str] = set()
    for m in merges if isinstance(merges, list) else []:
        if not isinstance(m, dict):
            continue
        src, dst = str(m.get("from", "")), str(m.get("into", ""))
        if src in live and dst in live and src != dst and not {src, dst} & taken:
            proposals.append((src, dst, str(m.get("reason", ""))[:300]))
            taken |= {src, dst}
    if apply and res.ok:
        write_json(seen_path, {"catalog": listing, "ts": now_iso(), "merges": proposals})
    return proposals


def eval_variants(cfg: dict, ab: bool = False) -> tuple[str, ...]:
    return ("with", "without") if ab or get(cfg, "skills.eval_ab", False) else ("with",)


PROPOSAL_FILE = "PROPOSAL.json"


def proposals_dir(home: Path) -> Path:
    return home / "curation" / "proposals"


def pending_proposals(home: Path) -> dict[str, dict]:
    base = proposals_dir(home)
    found = {p.parent.name: read_json(p) for p in base.glob(f"*/{PROPOSAL_FILE}")} if base.exists() else {}
    return {k: v for k, v in found.items() if isinstance(v, dict)}


def _proposal_workspace(home: Path, seed: SkillInfo) -> Path:
    """Seed skills belong to the factory checkout: the curator edits a copy that a human applies (`sf skills apply`).
    An existing proposal is extended rather than restarted."""
    dest = proposals_dir(home) / seed.name
    if not dest.exists():
        shutil.copytree(seed.dir, dest, ignore=shutil.ignore_patterns("meta.json"))
    return dest


def apply_proposal(home: Path, cat: dict[str, SkillInfo], name: str) -> dict:
    """Copy a curator proposal over its seed skill and retire the generated skills it absorbed."""
    prop = proposals_dir(home) / name
    rec = read_json(prop / PROPOSAL_FILE)
    info = cat.get(name)
    if not isinstance(rec, dict) or not info or not info.dir:
        raise ValueError(f"no pending proposal for skill '{name}'")
    archived = _snapshot(info, home, "before-proposal")
    shutil.rmtree(info.dir)
    shutil.copytree(prop, info.dir, ignore=shutil.ignore_patterns(PROPOSAL_FILE, "meta.json"))
    for src in rec.get("absorbs", []):
        s = cat.get(src)
        if s and s.origin == "generated" and s.dir and s.dir.exists():
            _snapshot(s, home, "merged")
            shutil.rmtree(s.dir)
    _bump(info, "update", "applied curator proposal: " + "; ".join(c.get("action", "") for c in rec.get("changes", [])))
    shutil.rmtree(prop)
    return {**rec, "applied_to": str(info.dir), "previous_version": str(archived)}


def curate(runner: Any, ledger: Ledger, cat: dict[str, SkillInfo], grades: list[Grade], home: Path, cfg: dict,
           apply: bool, work_dir: Path) -> list[dict]:
    by_name = {g.skill: g for g in grades}
    for src, dst, reason in propose_merges(runner, cat, grades, home, cfg, apply, work_dir):
        g = by_name[src]
        g.recommendation, g.merge_with = "merge", dst
        g.reasons.append(f"curator: overlaps with {dst}" + (f" ({reason})" if reason else ""))
    protect_seed = get(cfg, "skills.protect_seed", True)
    pending = pending_proposals(home)
    absorbed = {s for rec in pending.values() for s in rec.get("absorbs", [])}
    actions: list[dict] = []
    for g in grades:
        info = cat.get(g.skill)
        if not g.managed or not info or not info.dir:
            continue
        if g.recommendation in ("keep", "observe") or g.skill in absorbed:
            continue
        if info.origin == "seed" and g.recommendation in ("discard", "merge") and protect_seed:
            # Seed skills ship with the factory: rewrite them instead of deleting them automatically.
            g.reasons.append(f"seed skill protected from automatic {g.recommendation}; updating instead")
            if g.merge_with:
                g.notes.append(f"overlaps with {g.merge_with}: absorb or sharpen the distinction")
            g.recommendation, g.merge_with = "update", None
        action = {"skill": g.skill, "action": g.recommendation, "merge_with": g.merge_with, "reasons": g.reasons}
        actions.append(action)
        if not apply:
            continue
        if g.recommendation == "promote":
            _bump(info, "promote", "score above keep threshold")
        elif g.recommendation == "discard":
            dest = _snapshot(info, home, "discarded")
            shutil.rmtree(info.dir)
            action["archived_to"] = str(dest)
        elif g.recommendation in ("update", "merge"):
            target = cat.get(g.merge_with) if g.recommendation == "merge" else info
            if g.recommendation == "merge" and (not target or not target.dir):
                continue
            proposal = protect_seed and target.origin == "seed"
            if proposal:
                edit_dir = _proposal_workspace(home, target)
            else:
                edit_dir = target.dir
                _snapshot(info, home, g.recommendation)
                if target is not info:
                    _snapshot(target, home, "merge-target")
            brief = work_dir / f"curate-{g.skill}.md"
            write_text(brief, render(
                "curate.md", action=g.recommendation, skill=g.skill,
                skill_dir=edit_dir if target is info else info.dir, target=target.name, target_dir=edit_dir,
                grade=json.dumps(asdict(g), indent=2), notes="\n".join(f"- {n}" for n in g.notes) or "- (none)"))
            res = runner.run(f"Read the skill curation brief at {brief} and carry it out.", cwd=work_dir,
                             log_path=work_dir / "logs" / f"curate-{g.skill}.jsonl",
                             agent=get(cfg, "phases.curate.agent"), model=get(cfg, "phases.curate.model"),
                             label=f"curate {g.recommendation} {g.skill}")
            action["session_id"] = res.session_id
            action["ok"] = res.ok
            if proposal and res.ok:
                rec = read_json(edit_dir / PROPOSAL_FILE) or {"skill": target.name, "absorbs": [], "changes": []}
                if target is not info:
                    rec["absorbs"] = sorted(set(rec["absorbs"]) | {g.skill})
                rec["changes"].append({"ts": now_iso(), "action": g.recommendation, "skill": g.skill,
                                       "reasons": g.reasons, "session_id": res.session_id})
                write_json(edit_dir / PROPOSAL_FILE, rec)
                action["proposal"] = str(edit_dir)
                log(f"skills: proposed {g.recommendation} of seed skill {target.name} in {edit_dir} "
                    f"(review, then `sf skills apply {target.name}`)")
            elif g.recommendation == "merge" and res.ok:
                shutil.rmtree(info.dir, ignore_errors=True)
                _bump(target, "merge", f"absorbed {g.skill}")
            elif res.ok:
                _bump(info, "update", "; ".join(g.reasons)[:500])
        ledger.record_action(g.skill, g.recommendation, action)
    return actions
