"""Stdlib SQLite telemetry store for factory runs, agent sessions, stage outcomes, skills, and MCPs."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import factory_env, factory_home
from .util import append_jsonl, now_iso, read_json, write_json

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, repo TEXT, source TEXT, title TEXT, branch TEXT,
    status TEXT, verified INTEGER, stage TEXT, iters INTEGER, replans INTEGER,
    review_loops INTEGER, pr_url TEXT, duration_sec REAL,
    started_at TEXT, updated_at TEXT, finished_at TEXT,
    compact_status TEXT, compact_before_lines INTEGER, compact_after_lines INTEGER, compact_net_lines INTEGER);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, session_id TEXT,
    stage TEXT, agent TEXT, model TEXT, effort TEXT, exit_code INTEGER, timed_out INTEGER,
    ok INTEGER, duration_sec REAL, api_duration_ms INTEGER, premium_requests REAL,
    tool_count INTEGER, skills_json TEXT, mcps_json TEXT,
    lines_added INTEGER, lines_removed INTEGER, files_modified INTEGER,
    events_path TEXT UNIQUE, started_at TEXT, finished_at TEXT,
    ai_credits REAL, input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER);
CREATE TABLE IF NOT EXISTS stages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, stage TEXT, outcome TEXT,
    next_stage TEXT, effect TEXT, duration_sec REAL, detail TEXT, ts TEXT, UNIQUE(run_id, stage, ts));
CREATE INDEX IF NOT EXISTS idx_sessions_run ON sessions(run_id);
CREATE INDEX IF NOT EXISTS idx_stages_run ON stages(run_id);
"""

_RUN_EXTRA_COLS = (
    ("compact_status", "TEXT"), ("compact_before_lines", "INTEGER"),
    ("compact_after_lines", "INTEGER"), ("compact_net_lines", "INTEGER"),
)
_SESS_EXTRA_COLS = (
    ("ai_credits", "REAL"), ("input_tokens", "INTEGER"), ("output_tokens", "INTEGER"), ("cache_read_tokens", "INTEGER"),
    ("turns", "INTEGER"), ("tool_results", "INTEGER"), ("tool_errors", "INTEGER"),
    ("repeat_calls", "INTEGER"), ("context_compactions", "INTEGER"),
)
_PHASE_ORDER = ("design", "acceptance", "code", "verify-review", "compact-pr", "respond", "learn")


def db_path(cfg: dict) -> Path:
    return factory_home(cfg) / "metrics.db"


@contextmanager
def _connect(cfg: dict) -> Iterator[sqlite3.Connection]:
    p = db_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=5.0)
    try:
        con.row_factory = sqlite3.Row
        con.executescript("PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;" + _SCHEMA)
        for tbl, extras in (("runs", _RUN_EXTRA_COLS), ("sessions", _SESS_EXTRA_COLS)):
            cols = {r[1] for r in con.execute(f"PRAGMA table_info({tbl})")}
            for cname, ctype in extras:
                if cname not in cols:
                    con.execute(f"ALTER TABLE {tbl} ADD COLUMN {cname} {ctype}")
        with con:
            yield con
    finally:
        con.close()


_RUN_SQL = """INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(run_id) DO UPDATE SET
  status=excluded.status, verified=excluded.verified, stage=excluded.stage,
  iters=excluded.iters, replans=excluded.replans, review_loops=excluded.review_loops,
  pr_url=COALESCE(NULLIF(excluded.pr_url,''), runs.pr_url),
  duration_sec=COALESCE(excluded.duration_sec, runs.duration_sec),
  updated_at=excluded.updated_at, finished_at=COALESCE(excluded.finished_at, runs.finished_at),
  compact_status=COALESCE(NULLIF(excluded.compact_status,''), runs.compact_status),
  compact_before_lines=COALESCE(excluded.compact_before_lines, runs.compact_before_lines),
  compact_after_lines=COALESCE(excluded.compact_after_lines, runs.compact_after_lines),
  compact_net_lines=COALESCE(excluded.compact_net_lines, runs.compact_net_lines)"""

_SESS_SQL = """INSERT INTO sessions(run_id, session_id, stage, agent, model, effort,
  exit_code, timed_out, ok, duration_sec, api_duration_ms, premium_requests,
  tool_count, skills_json, mcps_json, lines_added, lines_removed, files_modified,
  events_path, started_at, finished_at, ai_credits, input_tokens, output_tokens, cache_read_tokens,
  turns, tool_results, tool_errors, repeat_calls, context_compactions)
  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(events_path) DO UPDATE SET
  session_id=COALESCE(NULLIF(excluded.session_id,''), sessions.session_id),
  agent=COALESCE(NULLIF(excluded.agent,''), sessions.agent),
  model=COALESCE(NULLIF(excluded.model,''), sessions.model),
  effort=COALESCE(NULLIF(excluded.effort,''), sessions.effort),
  turns=COALESCE(excluded.turns, sessions.turns),
  tool_results=COALESCE(excluded.tool_results, sessions.tool_results),
  tool_errors=COALESCE(excluded.tool_errors, sessions.tool_errors),
  repeat_calls=COALESCE(excluded.repeat_calls, sessions.repeat_calls),
  context_compactions=COALESCE(excluded.context_compactions, sessions.context_compactions),
  ai_credits=MAX(COALESCE(sessions.ai_credits,0), excluded.ai_credits),
  input_tokens=MAX(COALESCE(sessions.input_tokens,0), excluded.input_tokens),
  output_tokens=MAX(COALESCE(sessions.output_tokens,0), excluded.output_tokens),
  cache_read_tokens=MAX(COALESCE(sessions.cache_read_tokens,0), excluded.cache_read_tokens)"""

_STAGE_SQL = """INSERT OR IGNORE INTO stages(run_id, stage, outcome, next_stage, effect, duration_sec, detail, ts)
VALUES (?,?,?,?,?,?,?,?)"""


def _run_params(state: dict, duration_sec: float | None = None, finished: bool = False) -> tuple:
    ctl, task, pr, now = state.get("ctl") or {}, state.get("task") or {}, state.get("pr") or {}, now_iso()
    hist = state.get("history") or []
    iters = max(int(ctl.get("iter", 0)), sum(1 for h in hist if h.get("outcome") in ("fail", "critical", "redesign")))
    replans = max(int(ctl.get("replans", 0)), sum(1 for h in hist if h.get("effect") == "replan"))
    rloops = max(int(ctl.get("review_loops", 0)),
                 sum(1 for h in hist if h.get("stage") == "verify" and h.get("outcome") == "critical" and h.get("next") == "code"))
    cp = state.get("compact_pr") if isinstance(state.get("compact_pr"), dict) else {}
    return (state.get("run_id"), task.get("repo") or state.get("repo_dir"), task.get("source"),
            task.get("title"), state.get("branch"), state.get("status"), int(bool(ctl.get("verified"))),
            ctl.get("stage"), iters, replans, rloops, pr.get("url") or "", duration_sec,
            state.get("created_at") or now, now, now if finished else None,
            str(cp.get("status") or ""),
            int(cp["before_prod_lines"]) if "before_prod_lines" in cp else None,
            int(cp["after_prod_lines"]) if "after_prod_lines" in cp else None,
            int(cp["net_prod_lines"]) if "net_prod_lines" in cp else None)


def _sess_params(run_id: str, stage: str, agent: str, res: Any, started_at: str | None, finished_at: str | None) -> tuple:
    t = getattr(res, "telemetry", None) or {}
    chg = t.get("code_changes") if isinstance(t.get("code_changes"), dict) else {}
    return (run_id, str(t.get("session_id") or ""), stage, agent, str(t.get("model") or ""), str(t.get("effort") or ""),
            int(res.exit_code), int(bool(res.timed_out)), int(bool(res.ok)), round(float(res.duration_sec), 2),
            int(t.get("api_duration_ms") or 0), float(t.get("premium_requests") or 0.0), len(res.tool_calls or ()),
            json.dumps(res.skills or []), json.dumps(res.mcps or []), int(chg.get("linesAdded") or 0),
            int(chg.get("linesRemoved") or 0), len(chg.get("filesModified") or ()),
            str(res.events_path) if res.events_path else None, started_at, finished_at,
            round(float(t.get("ai_credits") or 0.0), 4), int(t.get("input_tokens") or 0),
            int(t.get("output_tokens") or 0), int(t.get("cache_read_tokens") or 0),
            t.get("turns"), t.get("tool_results"), t.get("tool_errors"),
            t.get("repeat_calls", 0) if "last_tool_key" in t else None, t.get("context_compactions"))


def record_run(cfg: dict, state: dict, *, duration_sec: float | None = None, finished: bool = False) -> None:
    with suppress(Exception), _connect(cfg) as con:
        con.execute(_RUN_SQL, _run_params(state, duration_sec, finished))


def record_session(cfg: dict, run_id: str, stage: str, agent: str | None, res: Any, *, started_at: str) -> None:
    with suppress(Exception), _connect(cfg) as con:
        con.execute(_SESS_SQL, _sess_params(run_id, stage, agent or "", res, started_at, now_iso()))


class Recorder:
    """Keep attempt evidence with run history; SQLite is a best-effort index."""

    def __init__(self, cfg: dict, run_dir: Path, state: dict):
        self.cfg, self.run_dir, self.state = cfg, run_dir, state
        self.trace: dict = {}

    def begin(self) -> None:
        history = self.state["history"]
        self.trace = {"attempt_id": len(history) + 1}
        stage = self.state["ctl"]["stage"]
        for i in range(len(history) - 1, -1, -1):
            prev = history[i]
            if prev["stage"] == "watch" and prev["outcome"] == "feedback":
                break
            if prev["stage"] == stage and not prev.get("trace", {}).get("skipped"):
                self.trace["retry_of"] = i + 1
                break
        if history:
            last = history[-1]
            if last.get("next") == stage and last["outcome"] != "ok":
                self.trace["triggered_by"] = len(history)

    def session(self, label: str, agent: str | None, res: Any, started_at: str) -> None:
        record_session(self.cfg, self.state["run_id"], label, agent, res, started_at=started_at)
        if res.events_path:
            self.trace.setdefault("session_logs", []).append(Path(res.events_path).name)
        if res.timed_out:
            self.trace["timeout_source"] = label

    def log_path(self, label: str, attempt: int) -> Path:
        prefix = f"{label}-{len(self.state['history'])}"
        while True:
            path = self.run_dir / (f"{prefix}.{attempt}.jsonl" if attempt else f"{prefix}.jsonl")
            if not path.exists():
                return path
            attempt += 1

    def checks(self, results: list) -> None:
        with suppress(Exception):
            capture_checks(self.trace, results)

    def finish(self, outcome: str, next_stage: str, effect: str, elapsed: float, expired: bool) -> None:
        ctl = self.state["ctl"]
        if outcome == "timeout" and expired:
            self.trace["timeout_source"] = "session"
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
               "stage": ctl["stage"], "outcome": outcome, "next": next_stage, "effect": effect,
               "duration_sec": round(elapsed, 2), "trace": self.trace,
               "iter": ctl["iter"], "review_loops": ctl.get("review_loops", 0), "replans": ctl["replans"]}
        self.state["history"].append(rec)
        self.trace = {}
        append_jsonl(self.run_dir / "events.jsonl", rec)
        record_stage(self.cfg, self.state["run_id"], ctl["stage"], outcome, next_stage, effect,
                     duration_sec=elapsed, ts=rec["ts"], trace=rec["trace"])

    def snapshot(self, elapsed: float) -> dict:
        rid = self.state["run_id"]
        usage = {"diagnostics": _diagnostics(dict(h, run_id=rid, next_stage=h.get("next"))
                                             for h in self.state["history"])}
        with suppress(Exception):
            usage.update(run_usage(self.cfg, rid, total_elapsed_sec=elapsed, include_trace=False))
        with suppress(OSError):
            write_json(self.run_dir / "observations.json", {
                "run_id": rid, "status": self.state["status"], "verified": self.state["ctl"]["verified"],
                "events": "events.jsonl", "log": "run.log",
                "base_sha": self.state.get("base_sha"), "updated_at": now_iso(), **usage,
            })
        return usage


def capture_checks(trace: dict, results: list) -> None:
    """Keep counts and short failure signatures, never commands or their output."""
    for result in results:
        if result.name not in ("commands", "baseline"):
            if not result.ok:
                trace.setdefault("problems", []).append(f"{result.name}:{result.outcome}")
            continue
        if result.details.get("tree"):
            trace["tree"] = result.details["tree"]
        counts = trace.setdefault("checks", Counter())
        for row in result.details.get("checks", []):
            if row.get("skipped"):
                counts["skipped"] += 1
                continue
            if result.name == "baseline":
                counts["baseline"] += 1
                if not row.get("rejected"):
                    continue
                reason = "baseline:" + row["baseline_verdict"]
            else:
                counts[row.get("cache_status", "unavailable")] += 1
                if row.get("cached"):
                    counts["cached_failures"] += int(not row["passed"])
                elif row.get("retried"):
                    counts["retried"] += 1
                    counts["retry_passed"] += int(row["passed"])
                if row["passed"]:
                    continue
                reason = "guard" if row.get("is_guard") else "goal" if row.get("goal") else "check"
                reason += ":timeout" if row.get("timed_out") else f":exit={row['code']}"
            check = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(row["id"]))[:64]
            excerpt = " ".join(row.get("failure_lines", [])[:3])
            normalized = re.sub(r"0x[\da-f]+|\b\d+(?:\.\d+)?\s*(?:ms|s)\b", "#", excerpt.lower())
            sig = hashlib.sha256(normalized.encode()).hexdigest()[:12]
            trace.setdefault("problems", []).append(f"{reason}/{check}/{sig}")


def record_stage(cfg: dict, run_id: str, stage: str, outcome: str, next_stage: str = "",
                 effect: str = "", duration_sec: float | None = None, detail: str = "", ts: str | None = None,
                 trace: dict | None = None) -> None:
    with suppress(Exception), _connect(cfg) as con:
        con.execute(_STAGE_SQL, (run_id, stage, outcome, next_stage, effect,
                                 round(float(duration_sec), 2) if duration_sec is not None else None,
                                 json.dumps(trace) if trace else detail[:300], ts or now_iso()))


def backfill(cfg: dict) -> tuple[int, int]:
    """Import existing run folders (`state.json` + stage `.jsonl` logs) into `metrics.db` idempotently."""
    from .copilot import AgentResult, _parse_event, enrich_session_usage
    runs_dir = factory_home(cfg) / "runs"
    if not runs_dir.is_dir():
        return 0, 0
    chome = factory_env(cfg).get("COPILOT_HOME")
    n_runs = n_sess = 0
    with _connect(cfg) as con:
        for sfile in sorted(runs_dir.glob("*/state.json")):
            st = read_json(sfile)
            if not isinstance(st, dict) or not st.get("run_id"):
                continue
            rid = st["run_id"]
            con.execute(_RUN_SQL, _run_params(st, duration_sec=st.get("elapsed_sec"),
                                              finished=st.get("status") in ("completed", "failed")))
            n_runs += 1
            for h in st.get("history") or []:
                con.execute(_STAGE_SQL, (rid, h.get("stage", ""), h.get("outcome", ""), h.get("next", ""),
                                         h.get("effect", ""), h.get("duration_sec"), json.dumps(h.get("trace", {})),
                                         h.get("ts") or now_iso()))
            # Resumed/forked invocations were billed live as deltas; re-importing would merge in cumulative totals.
            # A fresh session that is later resumed has newer cumulative totals in its session-state, so never enrich it.
            reused_log = [e for e in ((st.get("sessions") or {}).get("log") or [])
                          if isinstance(e, dict) and e.get("action") != "fresh"]
            reused = {e.get("events_path") for e in reused_log}
            reused_ids = {e.get("session_id") for e in reused_log if e.get("session_id")}
            for jf in sorted(sfile.parent.glob("*.jsonl")):
                if jf.name == "events.jsonl" or jf.name in reused:
                    continue
                tools, t = [], {}
                for ln in jf.read_text(encoding="utf-8", errors="replace").splitlines():
                    _parse_event(ln, tools, False, state=t)
                if t.get("session_id") not in reused_ids:
                    enrich_session_usage(t, chome)
                res = AgentResult(int(t.get("exit_code") or 0), "", float(t.get("session_duration_ms") or 0) / 1000.0,
                                  events_path=jf, tool_calls=tools, skills=t.get("skills", []), mcps=t.get("mcps", []), telemetry=t)
                con.execute(_SESS_SQL, _sess_params(rid, jf.stem.rsplit("-", 1)[0], "", res, st.get("created_at"), None))
                n_sess += 1
    return n_runs, n_sess


def _phase_rows(rows: list[dict]) -> tuple[dict, list[dict]]:
    tot = {k: sum(r[k] for r in rows) for k in ("sessions", "input_tokens", "output_tokens", "cache_read_tokens")}
    tot.update(duration_sec=round(sum(float(r["duration_sec"]) for r in rows), 2),
               ai_credits=round(sum(float(r["ai_credits"]) for r in rows), 4),
               premium_requests=round(sum(float(r["premium_requests"]) for r in rows), 2),
               total_tokens=tot["input_tokens"] + tot["output_tokens"])
    order = {p: i for i, p in enumerate(_PHASE_ORDER)}
    pct = lambda v, d: round(100.0 * v / d, 1) if d > 0 else 0.0
    out = [{
        **r, "duration_sec": round(float(r["duration_sec"]), 2),
        "ai_credits": round(float(r["ai_credits"]), 4), "premium_requests": round(float(r["premium_requests"]), 2),
        "total_tokens": (ttok := int(r["input_tokens"]) + int(r["output_tokens"])),
        "cached_input_pct": pct(r["cache_read_tokens"], r["input_tokens"]) if r["input_tokens"] else None,
        "tool_error_pct": pct(r["tool_errors"], r["tool_results"]) if r["tool_results"] else None,
        "credits_pct": pct(float(r["ai_credits"]), tot["ai_credits"]) if tot["ai_credits"] > 0 else pct(float(r["premium_requests"]), tot["premium_requests"]),
        "tokens_pct": pct(ttok, tot["total_tokens"]), "time_pct": pct(float(r["duration_sec"]), tot["duration_sec"]),
    } for r in sorted(rows, key=lambda x: (order.get(x["phase"], 99), x["phase"]))]
    return tot, out


_PHASE_SQL = """SELECT COALESCE(NULLIF(stage,''),'other') phase, COUNT(*) sessions,
    COUNT(turns) turn_sessions, SUM(turns) turns, SUM(tool_results) tool_results, SUM(tool_errors) tool_errors,
    SUM(repeat_calls) repeat_calls, SUM(context_compactions) context_compactions,
    COALESCE(SUM(duration_sec),0) duration_sec, COALESCE(SUM(ai_credits),0) ai_credits,
    COALESCE(SUM(premium_requests),0) premium_requests,
    COALESCE(SUM(input_tokens),0) input_tokens, COALESCE(SUM(output_tokens),0) output_tokens,
    COALESCE(SUM(cache_read_tokens),0) cache_read_tokens FROM sessions"""


def _stage_rows(con: sqlite3.Connection, run_id: str | None) -> Iterator[dict]:
    sql = "SELECT run_id, stage, outcome, next_stage, effect, duration_sec, detail, ts FROM stages"
    args = () if run_id is None else (run_id,)
    if run_id is not None:
        sql += " WHERE run_id=?"
    for row in con.execute(sql + " ORDER BY run_id, ts, id", args):
        event = dict(row)
        with suppress(ValueError):
            data = json.loads(event.pop("detail") or "{}")
            if isinstance(data, dict):
                event["trace"] = data
        yield event


def _diagnostics(rows: Iterator[dict], *, timeline: bool = False) -> dict:
    first, checks, causes, repeats, by_stage = Counter(), Counter(), Counter(), Counter(), Counter()
    affected, verified, recovered, traced = set(), set(), set(), set()
    attempts, rework, timeouts = Counter(), Counter(), Counter()
    events = []
    previous = None
    for row in rows:
        rid, stage, outcome = row["run_id"], row["stage"], row["outcome"]
        if rid != previous:
            previous = rid
            seen, problems = set(), set()
        trace = row.pop("trace", {})
        if "checks" in trace:
            traced.add(rid)
            checks.update(trace["checks"])
        redo = stage in seen and not trace.get("skipped")
        if not trace.get("skipped") and stage in ("design", "acceptance", "code", "verify", "compact-pr"):
            attempts[rid] += 1
            seen.add(stage)
            if redo:
                by_stage[stage] += 1
                rework[rid] += 1
        elif stage == "watch" and outcome == "feedback":
            seen.clear()
        if stage == "verify" and not trace.get("skipped"):
            if rid not in verified:
                verified.add(rid)
                first[outcome] += 1
                if row["next_stage"] != "compact-pr":
                    affected.add(rid)
            elif rid in affected and row["next_stage"] == "compact-pr":
                recovered.add(rid)
        issues = set(trace.get("problems", []))
        if outcome == "timeout":
            timeouts[trace.get("timeout_source", "unknown")] += 1
        if not issues and outcome in ("fail", "timeout", "critical", "redesign", "plan_defect"):
            issues.add(f"{stage}:{outcome}")
        for issue in issues:
            category = issue.partition("/")[0]
            causes[category] += 1
            if issue in problems:
                repeats[category] += 1
        if timeline:
            events.append({**row, **trace, "rework": redo, "repeated": sorted(problems & issues)})
        problems.update(issues)
    hits = checks["hit"]
    lookups = hits + sum(checks[k] for k in ("cold", "tree_changed", "check_changed", "bypassed"))
    total, extra = sum(attempts.values()), sum(rework.values())
    return {
        "first_verify": dict(first), "verify_runs": len(verified), "not_accepted_first": len(affected),
        "recovered": len(recovered), "unresolved": len(affected - recovered),
        "attempts": total, "rework_attempts": extra, "rework_runs": len(rework), "attempt_runs": len(attempts),
        "mean_rework_pct": round(100 * sum(rework[k] / n for k, n in attempts.items()) / len(attempts), 1) if attempts else None,
        "rework_by_stage": dict(by_stage), "timeout_sources": dict(timeouts),
        "problems": dict(causes.most_common()), "repeated": dict(repeats.most_common()),
        "check_runs": len(traced), "checks": dict(checks), "cache_lookups": lookups,
        "cache_hit_pct": round(100 * hits / lookups, 1) if lookups else None,
        **({"timeline": events} if timeline else {}),
    }


def run_models(cfg: dict, run_id: str) -> dict[str, list[str]]:
    """Group stages by the model recorded for each invocation, including resumed runs."""
    models: dict[str, list[str]] = {}
    with suppress(sqlite3.Error, OSError), _connect(cfg) as con:
        for model, stage in con.execute(
            "SELECT model, stage FROM sessions WHERE run_id=? AND model != '' GROUP BY model, stage ORDER BY MIN(started_at)",
            (run_id,),
        ):
            models.setdefault(model, []).append(stage)
    return models


def run_usage(cfg: dict, run_id: str, *, total_elapsed_sec: float | None = None,
              include_trace: bool = True) -> dict:
    """Aggregate total tokens, AI credits, premium requests, duration, and per-phase distribution for one run."""
    with _connect(cfg) as con:
        rows = [dict(r) for r in con.execute(f"{_PHASE_SQL} WHERE run_id=? GROUP BY 1", (run_id,))]
        trace = {"diagnostics": _diagnostics(_stage_rows(con, run_id), timeline=True)} if include_trace else {}
    tot, by_phase = _phase_rows(rows)
    if total_elapsed_sec is not None:
        tot["total_elapsed_sec"] = round(float(total_elapsed_sec), 2)
    return {"total": tot, "by_phase": by_phase, **trace}


def summary(cfg: dict, *, limit: int = 10) -> dict:
    """Aggregate overall run, session, model, stage, phase-usage, skill, and MCP metrics from `metrics.db`."""
    with _connect(cfg) as con:
        q = lambda sql, *p: [dict(r) for r in con.execute(sql, p)]
        r_ov = q("""SELECT COUNT(*) total, COALESCE(SUM(verified),0) verified,
            COALESCE(SUM(status='completed'),0) completed, COALESCE(SUM(status='failed'),0) failed,
            COALESCE(SUM(status='running'),0) running, COALESCE(SUM(duration_sec),0) total_run_sec FROM runs""")[0]
        s_ov = q("""SELECT COUNT(*) sessions, COALESCE(SUM(duration_sec),0) total_agent_sec,
            COALESCE(SUM(ai_credits),0) ai_credits, COALESCE(SUM(premium_requests),0) premium_requests,
            COALESCE(SUM(input_tokens),0) input_tokens, COALESCE(SUM(output_tokens),0) output_tokens,
            COALESCE(SUM(cache_read_tokens),0) cache_read_tokens,
            COALESCE(SUM(tool_count),0) tool_calls,
            COALESCE(SUM(lines_added),0) lines_added, COALESCE(SUM(lines_removed),0) lines_removed FROM sessions""")[0]
        by_model = q("""SELECT COALESCE(NULLIF(model,''),'default') model, COUNT(*) sessions,
            ROUND(AVG(duration_sec),1) avg_sec, ROUND(COALESCE(SUM(ai_credits),0),2) ai_credits,
            ROUND(SUM(premium_requests),2) premium_requests,
            COALESCE(SUM(input_tokens),0) input_tokens, COALESCE(SUM(output_tokens),0) output_tokens
            FROM sessions GROUP BY 1 ORDER BY sessions DESC""")
        by_stage = q("""SELECT stage, COUNT(*) runs, SUM(outcome='ok') ok, ROUND(AVG(duration_sec),1) avg_sec
            FROM stages GROUP BY stage ORDER BY runs DESC""")
        _, by_phase = _phase_rows(q(f"{_PHASE_SQL} GROUP BY 1"))
        diagnostics = _diagnostics(_stage_rows(con, None))
        sk, mcp = Counter(), Counter()
        for r in con.execute("SELECT skills_json, mcps_json FROM sessions"):
            with suppress(Exception):
                sk.update(json.loads(r[0] or "[]")); mcp.update(json.loads(r[1] or "[]"))
        comp = q("""SELECT COUNT(*) total, COALESCE(SUM(compact_status='compacted'),0) compacted,
            COALESCE(SUM(compact_status='unchanged'),0) unchanged, COALESCE(SUM(compact_status='rolled_back'),0) rolled_back,
            COALESCE(SUM(compact_status='skipped'),0) skipped,
            COALESCE(SUM(CASE WHEN compact_status='compacted' THEN compact_before_lines ELSE 0 END),0) before_lines,
            COALESCE(SUM(COALESCE(compact_net_lines,0)),0) net_lines
            FROM runs WHERE compact_status IS NOT NULL AND compact_status != ''""")[0]
        recent = q("""SELECT r.run_id, r.source, r.status, r.verified, r.stage, r.iters, r.review_loops, r.replans, r.duration_sec,
            r.compact_status, r.compact_net_lines,
            COUNT(s.id) sessions, ROUND(COALESCE(SUM(s.ai_credits),0),2) ai_credits,
            ROUND(COALESCE(SUM(s.premium_requests),0),2) premium_requests,
            COALESCE(SUM(s.input_tokens),0) input_tokens, COALESCE(SUM(s.output_tokens),0) output_tokens
            FROM runs r LEFT JOIN sessions s ON s.run_id=r.run_id
            GROUP BY r.run_id ORDER BY COALESCE(r.updated_at, r.started_at) DESC LIMIT ?""", limit)
    return {"db_path": str(db_path(cfg)), "overall": {**r_ov, **s_ov}, "compaction": comp, "by_model": by_model,
            "by_stage": by_stage, "by_phase": by_phase, "skills": sk.most_common(12), "mcps": mcp.most_common(12),
            "recent_runs": recent, "diagnostics": diagnostics}
