"""Skill tracking, grading, evals and curation.

Evidence sources (all stored in a SQLite ledger under FACTORY_HOME):
  * usage      - skill.invoked events from every Copilot session (factory runs + a scan of all sessions)
  * feedback   - what agents said in their retrospectives: helpful 0-5, worked yes/no, notes
  * outcomes   - did the phase that used the skill succeed (e.g. code iteration passed validation)
  * evals      - A/B runs of each skill's evals.json cases with and without the skill available
Grades turn into recommendations: keep / promote / update / merge / discard / observe.
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import FACTORY_ROOT, copilot_home, get, seed_skills_dir
from .copilot import parse_events
from .memory import _fm, render
from .util import log, now_iso, parse_iso, read_json, read_text, run_cmd, write_json, write_text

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

STOPWORDS = set("""a an and are as at be by for from has have in into is it its of on or that the this to was were
will with when use used using skill skills you your can should must not do does how what which who why all any each
""".split())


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
        self.db.execute("INSERT INTO skill_grades(ts, skill, score, confidence, recommendation, detail) VALUES(?,?,?,?,?,?)",
                        (now_iso(), g.skill, g.score, g.confidence, g.recommendation, json.dumps(asdict(g))))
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
    components: dict
    evidence: int
    score: float | None
    confidence: float
    trigger_rate: float | None
    recommendation: str
    reasons: list[str] = field(default_factory=list)
    merge_with: str | None = None
    notes: list[str] = field(default_factory=list)


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z0-9\-]{2,}", text.lower()) if w not in STOPWORDS}


def similarity(a: SkillInfo, b: SkillInfo) -> float:
    ta = _tokens(a.description + " " + a.body)
    tb = _tokens(b.description + " " + b.body)
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def grade_all(ledger: Ledger, cat: dict[str, SkillInfo], scfg: dict) -> list[Grade]:
    min_ev = int(scfg.get("min_evidence", 3))
    keep_t = float(scfg.get("keep_threshold", 0.7))
    upd_t = float(scfg.get("update_threshold", 0.45))
    stale_days = int(scfg.get("stale_days", 60))
    weights = scfg.get("weights") or {"helpful": .25, "worked": .25, "outcome": .25, "eval": .25}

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
    feedback: dict[str, list[sqlite3.Row]] = {}
    for r in ledger.q("SELECT * FROM skill_feedback"):
        feedback.setdefault(r["skill"], []).append(r)
    outcomes = {r["session_id"]: r for r in ledger.q("SELECT * FROM phase_outcomes")}
    evals: dict[str, list[sqlite3.Row]] = {}
    for r in ledger.q("SELECT * FROM skill_evals e WHERE batch = "
                      "(SELECT MAX(batch) FROM skill_evals WHERE skill = e.skill)"):
        evals.setdefault(r["skill"], []).append(r)

    names = set(cat) | set(usage) | set(feedback) | set(evals)
    grades: dict[str, Grade] = {}
    now = datetime.now(timezone.utc)
    for name in sorted(names):
        info = cat.get(name) or SkillInfo(name, None, "", "", "unknown")
        comps: dict[str, float] = {}
        reasons: list[str] = []
        notes: list[str] = []
        fb = feedback.get(name, [])
        if fb:
            comps["helpful"] = sum(r["helpful"] for r in fb) / len(fb) / 5.0
            comps["worked"] = (sum(r["worked"] for r in fb) + 1) / (len(fb) + 2)
            notes += [f"[{r['phase']}] {r['notes']}" for r in fb if r["notes"] and (not r["worked"] or r["helpful"] <= 2)]
        used_sessions = usage.get(name, set())
        with_rows = [outcomes[s] for s in used_sessions if s in outcomes]
        if with_rows:
            phases = {r["phase"] for r in with_rows}
            without = [r for s, r in outcomes.items() if s not in used_sessions and r["phase"] in phases]
            rate_with = (sum(r["success"] for r in with_rows) + 1) / (len(with_rows) + 2)
            if without:
                rate_wo = (sum(r["success"] for r in without) + 1) / (len(without) + 2)
                comps["outcome"] = _clamp(0.5 + rate_with - rate_wo)
            else:
                comps["outcome"] = rate_with
        ev = evals.get(name, [])
        ev_with = [r for r in ev if r["variant"] == "with"]
        ev_wo = [r for r in ev if r["variant"] == "without"]
        trigger = None
        if ev_with:
            pw = sum(r["passed"] for r in ev_with) / len(ev_with)
            if ev_wo:
                po = sum(r["passed"] for r in ev_wo) / len(ev_wo)
                comps["eval"] = 0.6 * pw + 0.4 * _clamp(0.5 + pw - po)
                if pw <= po:
                    reasons.append(f"no eval lift: {pw:.0%} with vs {po:.0%} without")
            else:
                comps["eval"] = pw
            trigger = sum(r["invoked"] for r in ev_with) / len(ev_with)
            notes += [f"[eval {r['case_id']}] failed: {json.loads(r['detail'] or '{}').get('failed', '')}"
                      for r in ev_with if not r["passed"]]
        present = {k: v for k, v in comps.items() if k in weights}
        score = (sum(weights[k] * v for k, v in present.items()) / sum(weights[k] for k in present)) if present else None
        evidence = len(fb) + len(with_rows) + len(ev_with)
        confidence = min(1.0, evidence / (2 * min_ev))
        status = info.meta.get("status", "active") if info.managed else "external"
        created = parse_iso(info.meta.get("created"))
        age_days = (now - created).days if created else 0

        if info.managed and status == "candidate" and not used_sessions and age_days > stale_days:
            rec = "discard"
            reasons.append(f"candidate never used in {age_days} days")
        elif evidence < min_ev or score is None:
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
        if (trigger is not None and len(ev_with) >= 2 and trigger < float(scfg.get("low_trigger_rate", 0.5))
                and rec in ("keep", "promote", "observe")):
            rec = "update"
            reasons.append(f"agents loaded it in only {trigger:.0%} of relevant evals: sharpen the description")
        grades[name] = Grade(name, info.origin, info.managed, status, len(used_sessions), available.get(name, 0),
                             last_used.get(name), {k: round(v, 3) for k, v in comps.items()}, evidence,
                             None if score is None else round(score, 3), round(confidence, 2), trigger, rec,
                             reasons, None, notes[:20])

    _detect_merges(grades, cat, usage, scfg)
    return list(grades.values())


def _detect_merges(grades: dict[str, Grade], cat: dict[str, SkillInfo], usage: dict[str, set[str]], scfg: dict) -> None:
    sim_t = float(scfg.get("merge_similarity", 0.55))
    co_t = float(scfg.get("co_usage_ratio", 0.8))
    min_co = int(scfg.get("min_co_uses", 3))
    managed = sorted(n for n, g in grades.items() if g.managed and n in cat and g.recommendation != "discard")
    taken: set[str] = set()
    for i, a in enumerate(managed):
        for b in managed[i + 1:]:
            if a in taken or b in taken:
                continue
            sim = similarity(cat[a], cat[b])
            sa, sb = usage.get(a, set()), usage.get(b, set())
            co = len(sa & sb)
            co_ratio = co / min(len(sa), len(sb)) if sa and sb else 0.0
            if sim >= sim_t or (co >= min_co and co_ratio >= co_t):
                ga, gb = grades[a], grades[b]
                target, other = (ga, gb) if (ga.score or 0, ga.uses) >= (gb.score or 0, gb.uses) else (gb, ga)
                other.recommendation = "merge"
                other.merge_with = target.skill
                other.reasons.append(f"overlaps with {target.skill} (text similarity {sim:.2f}, co-used {co}x)")
                taken |= {a, b}


# ====================================================================== reports

def write_skill_notes(vault: Path, grades: list[Grade]) -> Path:
    rows = ["| Skill | Origin | Status | Uses | Score | Confidence | Trigger | Recommendation |",
            "|---|---|---|---|---|---|---|---|"]
    for g in sorted(grades, key=lambda g: (g.recommendation, -(g.score or 0))):
        rows.append(f"| [[Skills/{g.skill}|{g.skill}]] | {g.origin} | {g.status} | {g.uses} | "
                    f"{'—' if g.score is None else f'{g.score:.2f}'} | {g.confidence:.2f} | "
                    f"{'—' if g.trigger_rate is None else f'{g.trigger_rate:.0%}'} | **{g.recommendation}**"
                    f"{f' → {g.merge_with}' if g.merge_with else ''} |")
        note = [
            _fm({"type": "skill", "skill": g.skill, "origin": g.origin, "status": g.status, "score": g.score,
                 "recommendation": g.recommendation, "updated": now_iso(), "tags": ["factory/skill", f"rec/{g.recommendation}"]}),
            f"# Skill: {g.skill}", "", f"- origin: {g.origin} · status: {g.status} · uses: {g.uses} sessions "
            f"(available in {g.available_sessions}) · last used: {g.last_used or '—'}",
            f"- score: {g.score} (confidence {g.confidence}) · components: {g.components}",
            f"- recommendation: **{g.recommendation}**" + (f" into [[Skills/{g.merge_with}|{g.merge_with}]]" if g.merge_with else ""),
            "", "## Reasons", *([f"- {r}" for r in g.reasons] or ["- —"]),
            "", "## Negative feedback / failed evals", *([f"- {n}" for n in g.notes] or ["- —"]), "",
        ]
        write_text(vault / "Skills" / f"{g.skill}.md", "\n".join(note))
    report = [_fm({"type": "skills-report", "updated": now_iso(), "tags": ["factory/skills"]}),
              "# Skills report", "", f"Generated {now_iso()} from the skills ledger.", "", *rows, ""]
    return write_text(vault / "Skills" / "Skills Report.md", "\n".join(report))


def print_grades(grades: list[Grade]) -> None:
    print(f"{'skill':32} {'origin':10} {'uses':>4} {'score':>6} {'conf':>5} {'trig':>5}  recommendation")
    for g in sorted(grades, key=lambda g: (g.recommendation, g.skill)):
        score = "-" if g.score is None else f"{g.score:.2f}"
        trig = "-" if g.trigger_rate is None else f"{g.trigger_rate:.0%}"
        extra = f" -> {g.merge_with}" if g.merge_with else ""
        print(f"{g.skill[:32]:32} {g.origin:10} {g.uses:>4} {score:>6} {g.confidence:>5.2f} {trig:>5}  {g.recommendation}{extra}")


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
        from .util import extract_json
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


def curate(runner: Any, ledger: Ledger, cat: dict[str, SkillInfo], grades: list[Grade], home: Path, cfg: dict,
           apply: bool, work_dir: Path) -> list[dict]:
    actions: list[dict] = []
    for g in grades:
        info = cat.get(g.skill)
        if not g.managed or not info or not info.dir:
            continue
        if g.recommendation in ("keep", "observe"):
            continue
        if info.origin == "seed" and g.recommendation in ("discard", "merge") and get(cfg, "skills.protect_seed", True):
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
            _snapshot(info, home, g.recommendation)
            if target is not info:
                _snapshot(target, home, "merge-target")
            brief = work_dir / f"curate-{g.skill}.md"
            write_text(brief, render(
                "curate.md", action=g.recommendation, skill=g.skill, skill_dir=info.dir,
                target=target.name, target_dir=target.dir, grade=json.dumps(asdict(g), indent=2),
                notes="\n".join(f"- {n}" for n in g.notes) or "- (none)"))
            res = runner.run(f"Read the skill curation brief at {brief} and carry it out.", cwd=work_dir,
                             log_path=work_dir / "logs" / f"curate-{g.skill}.jsonl",
                             agent=get(cfg, "phases.curate.agent"), model=get(cfg, "phases.curate.model"),
                             label=f"curate {g.recommendation} {g.skill}")
            action["session_id"] = res.session_id
            action["ok"] = res.ok
            if g.recommendation == "merge" and res.ok:
                shutil.rmtree(info.dir, ignore_errors=True)
                _bump(target, "merge", f"absorbed {g.skill}")
            elif res.ok:
                _bump(info, "update", "; ".join(g.reasons)[:500])
        ledger.record_action(g.skill, g.recommendation, action)
    return actions
