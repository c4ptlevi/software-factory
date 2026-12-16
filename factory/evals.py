"""Automated benchmark eval runner, safe cleanup, and deterministic limits/metrics tracker."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

from . import metrics, ui
from .config import FACTORY_ROOT, factory_env, factory_home
from .util import merged_env, now_iso, read_json, read_text, run_cmd, write_json, write_text
from .vcs import TEST_PATH_RE

_PR_REF_RE = re.compile(r"^(?:https?://github\.com/)?([\w.-]+/[\w.-]+)(?:/pull/|#)(\d+)/?$")
_ISSUE_LINK_RE = re.compile(r"(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)\s+(?:([\w.-]+/[\w.-]+))?#(\d+)", re.I)
_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.*?) b/(.*)$")
_MERMAID_RE = re.compile(r"```mermaid\b", re.I)

_EVAL_COL_SPECS: tuple[tuple[str, str], ...] = (
    ("batch_id", "TEXT NOT NULL"), ("slug", "TEXT NOT NULL"), ("repo", "TEXT"),
    ("issue_num", "INTEGER"), ("ref_pr_num", "INTEGER"), ("run_id", "TEXT NOT NULL"),
    ("model", "TEXT"), ("status", "TEXT"), ("verified", "INTEGER"),
    ("duration_sec", "REAL"), ("ai_credits", "REAL"),
    ("input_tokens", "INTEGER"), ("output_tokens", "INTEGER"), ("cache_read_tokens", "INTEGER"),
    ("tool_calls", "INTEGER"), ("sessions", "INTEGER"), ("replans", "INTEGER"),
    ("review_loops", "INTEGER"), ("stage_timeouts", "INTEGER"),
    ("max_stage_pct", "REAL"), ("session_wall_pct", "REAL"),
    ("review_verdict", "TEXT"), ("review_critical", "INTEGER"), ("review_minor", "INTEGER"),
    ("compact_status", "TEXT"), ("compact_net_lines", "INTEGER"),
    ("fac_files", "INTEGER"), ("fac_lines", "INTEGER"),
    ("fac_prod_files", "INTEGER"), ("fac_prod_lines", "INTEGER"),
    ("fac_test_files", "INTEGER"), ("fac_test_lines", "INTEGER"),
    ("ref_files", "INTEGER"), ("ref_lines", "INTEGER"),
    ("ref_prod_files", "INTEGER"), ("ref_prod_lines", "INTEGER"),
    ("ref_test_files", "INTEGER"), ("ref_test_lines", "INTEGER"),
    ("prod_lines_ratio", "REAL"), ("file_jaccard", "REAL"), ("prod_file_jaccard", "REAL"),
    ("prod_file_recall", "REAL"), ("prod_file_precision", "REAL"),
    ("ref_budget_ok", "INTEGER"), ("ref_budget_violations", "TEXT"), ("ref_prod_lines_pct", "REAL"),
    ("fac_budget_ok", "INTEGER"), ("fac_budget_violations", "TEXT"), ("fac_prod_lines_pct", "REAL"),
    ("goal_checks", "INTEGER"), ("guard_checks", "INTEGER"),
    ("checks_passed", "INTEGER"), ("checks_failed", "INTEGER"), ("checks_skipped", "INTEGER"),
    ("skipped_goal_checks", "INTEGER"), ("allowed_test_updates", "INTEGER"),
    ("existing_test_del_lines", "INTEGER"), ("design_lines", "INTEGER"), ("mermaid_count", "INTEGER"),
    ("skills_json", "TEXT"), ("cross_test_exit", "INTEGER"), ("cross_test_summary", "TEXT"),
    ("detail_json", "TEXT"), ("created_at", "TEXT"),
)
_EVAL_COLS = tuple(name for name, _ in _EVAL_COL_SPECS)
_EVAL_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS eval_runs (\n    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
    + "".join(f"    {c} {t},\n" for c, t in _EVAL_COL_SPECS)
    + "    UNIQUE(batch_id, slug, run_id)\n);\n"
    + "CREATE INDEX IF NOT EXISTS idx_eval_batch ON eval_runs(batch_id);\n"
    + "CREATE INDEX IF NOT EXISTS idx_eval_slug ON eval_runs(slug);\n"
)


def eval_root(cfg: dict, override: str | Path | None = None) -> Path:
    if override:
        return Path(override).resolve()
    d = cfg["eval"]["dir"]
    return Path(d).resolve() if d else (factory_home(cfg) / "evals")


def _ensure_eval_table(con: Any) -> None:
    con.executescript(_EVAL_SCHEMA)


# ── Diff parsing & deterministic comparison ──────────────────────────────────

def parse_unified_diff(diff_text: str) -> list[tuple[int, int, str]]:
    """Parse a unified diff into `(additions, deletions, path)` rows."""
    rows: list[tuple[int, int, str]] = []
    cur_path: str | None = None
    adds = dels = 0
    for ln in (diff_text or "").splitlines():
        m = _DIFF_HEADER_RE.match(ln)
        if m:
            if cur_path is not None:
                rows.append((adds, dels, cur_path))
            cur_path = m.group(2).strip()
            adds = dels = 0
        elif cur_path is not None:
            if ln.startswith("+++ ") or ln.startswith("--- "):
                continue
            if ln.startswith("+"):
                adds += 1
            elif ln.startswith("-"):
                dels += 1
    if cur_path is not None:
        rows.append((adds, dels, cur_path))
    return rows


def diff_rows_from_ref(ref_data: dict | None, diff_text: str = "") -> list[tuple[int, int, str]]:
    if isinstance(ref_data, dict) and isinstance(ref_data.get("files"), list) and ref_data["files"]:
        out: list[tuple[int, int, str]] = []
        for f in ref_data["files"]:
            p = str(f.get("filename") or f.get("path") or "").replace("\\", "/")
            if p:
                out.append((int(f.get("additions") or 0), int(f.get("deletions") or 0), p))
        if out:
            return out
    return parse_unified_diff(diff_text)


def diff_rows_from_git(repo_dir: Path, base_ref: str, head_ref: str | None = None) -> list[tuple[int, int, str]]:
    if not repo_dir.is_dir() or not base_ref:
        return []
    args = ["git", "diff", "--numstat", f"{base_ref}..{head_ref}"] if head_ref else ["git", "diff", "--numstat", base_ref]
    res = run_cmd(args, cwd=repo_dir, timeout=60)
    if res.code != 0:
        return []
    rows: list[tuple[int, int, str]] = []
    for ln in res.out.splitlines():
        parts = ln.split("\t", 2)
        if len(parts) != 3:
            continue
        a, d, p = parts
        p = p.replace("\\", "/")
        if p.startswith(".factory/"):
            continue
        rows.append((int(a) if a.isdigit() else 0, int(d) if d.isdigit() else 0, p))
    return rows


def summarize_diff(rows: list[tuple[int, int, str]]) -> dict[str, Any]:
    prod = [(a, d, p) for a, d, p in rows if not TEST_PATH_RE.search(p)]
    tests = [(a, d, p) for a, d, p in rows if TEST_PATH_RE.search(p)]
    return {
        "files": len(rows),
        "lines": sum(a + d for a, d, _ in rows),
        "additions": sum(a for a, _, _ in rows),
        "deletions": sum(d for _, d, _ in rows),
        "prod_files": len(prod),
        "prod_lines": sum(a + d for a, d, _ in prod),
        "test_files": len(tests),
        "test_lines": sum(a + d for a, d, _ in tests),
        "test_deletions": sum(d for _, d, _ in tests),
        "all_paths": sorted({p.replace("\\", "/") for _, _, p in rows}),
        "prod_paths": sorted({p.replace("\\", "/") for _, _, p in prod}),
    }


def _pct(val: float, limit: float | None) -> float:
    return round(100.0 * val / limit, 1) if (limit and limit > 0) else 0.0


def evaluate_diff_limits(diff_sum: dict[str, Any], cfg: dict) -> dict[str, Any]:
    """Check any PR diff summary (reference OR factory) against `factory.json` `diff_budget` limits."""
    g = cfg["guardrails"]["diff_budget"]
    tf, tl, pf, pl = diff_sum["files"], diff_sum["lines"], diff_sum["prod_files"], diff_sum["prod_lines"]
    mf, ml = int(g["max_files"]), int(g["max_lines"])
    mpf = int(g["max_prod_files"]) if g.get("max_prod_files") is not None else None
    mpl = int(g["max_prod_lines"]) if g.get("max_prod_lines") is not None else None
    violations: list[str] = []
    if tf > mf:
        violations.append(f"files {tf}>{mf}")
    if tl > ml:
        violations.append(f"lines {tl}>{ml}")
    if mpf is not None and pf > mpf:
        violations.append(f"prod_files {pf}>{mpf}")
    if mpl is not None and pl > mpl:
        violations.append(f"prod_lines {pl}>{mpl}")
    return {
        "ok": not violations,
        "violations": violations,
        "files_pct": _pct(tf, mf),
        "lines_pct": _pct(tl, ml),
        "prod_files_pct": _pct(pf, mpf),
        "prod_lines_pct": _pct(pl, mpl),
    }


def compute_overlap(fac: dict[str, Any], ref: dict[str, Any]) -> dict[str, Any]:
    f_all, r_all = set(fac["all_paths"]), set(ref["all_paths"])
    f_prod, r_prod = set(fac["prod_paths"]), set(ref["prod_paths"])
    jacc = lambda a, b: round(len(a & b) / len(a | b), 3) if (a or b) else 1.0
    shared = sorted(f_prod & r_prod)
    return {
        "file_jaccard": jacc(f_all, r_all),
        "prod_file_jaccard": jacc(f_prod, r_prod),
        "prod_file_recall": round(len(shared) / len(r_prod), 3) if r_prod else (1.0 if not f_prod else 0.0),
        "prod_file_precision": round(len(shared) / len(f_prod), 3) if f_prod else (1.0 if not r_prod else 0.0),
        "prod_lines_ratio": round(fac["prod_lines"] / ref["prod_lines"], 3) if ref["prod_lines"] > 0 else 0.0,
        "shared_prod_files": shared,
        "missed_prod_files": sorted(r_prod - f_prod),
        "extra_prod_files": sorted(f_prod - r_prod),
    }


def _stage_timeout_sec(cfg: dict, stage: str) -> float:
    st = cfg["stages"]
    if stage in st and isinstance(st[stage], dict) and st[stage].get("timeout_min"):
        return float(st[stage]["timeout_min"]) * 60.0
    if stage.startswith("verify-"):
        step_name = stage.split("-", 1)[1]
        for s in st.get("verify", {}).get("steps", []):
            if s.get("name") == step_name and s.get("timeout_min"):
                return float(s["timeout_min"]) * 60.0
    return float(cfg["copilot"]["phase_timeout_min"]) * 60.0


def collect_artifacts(repo_dir: Path | None, run_dir: Path) -> dict[str, Any]:
    """Read `.factory/` artifacts from repo or latest run archive without mutating anything."""
    candidates: list[Path] = []
    if repo_dir and (repo_dir / ".factory").is_dir():
        candidates.append(repo_dir / ".factory")
    candidates.extend(sorted(run_dir.glob("archive-*"), reverse=True))

    def _find_json(rel: str) -> dict:
        for base in candidates:
            p = base / rel
            if p.is_file():
                d = read_json(p)
                if isinstance(d, dict):
                    return d
        return {}

    plan = _find_json("plan.json")
    ev = _find_json("state/evidence.json") or _find_json("evidence.json")
    rev = _find_json("review.json")
    design_md = ""
    for base in candidates:
        p = base / "design.md"
        if p.is_file():
            design_md = read_text(p, "") or ""
            break

    plan_checks = plan.get("checks") if isinstance(plan.get("checks"), list) else []
    ev_checks = ev.get("checks") if isinstance(ev.get("checks"), list) else []
    goal_ids = {c.get("id") for c in plan_checks if c.get("kind") == "goal"}
    out = {
        "goal_checks": sum(1 for c in plan_checks if c.get("kind") == "goal"),
        "guard_checks": sum(1 for c in plan_checks if c.get("kind") == "guard"),
        "checks_passed": sum(1 for c in ev_checks if c.get("passed") and not c.get("skipped")),
        "checks_failed": sum(1 for c in ev_checks if not c.get("passed") and not c.get("skipped")),
        "checks_skipped": sum(1 for c in ev_checks if c.get("skipped")),
        "skipped_goal_checks": sum(1 for c in ev_checks if c.get("skipped") and c.get("id") in goal_ids),
        "allowed_test_updates": len(plan.get("allowed_test_updates") or []),
        "review_verdict": str(rev.get("verdict") or ""),
        "review_critical": len(rev.get("critical") or rev.get("issues") or []),
        "review_minor": len(list(rev.get("minor") or []) + list(rev.get("comments") or [])),
        "design_lines": len(design_md.splitlines()) if design_md else 0,
        "mermaid_count": len(_MERMAID_RE.findall(design_md)),
    }
    # Fallback to rendered pr_body.md when publish has already cleaned `.factory/`
    pr_body = read_text(run_dir / "pr_body.md", "") or ""
    if pr_body:
        if not ev_checks:
            for cid, res_tok in re.findall(r"^\|\s*`([^`]+)`\s*\|\s*(PASS|FAIL|SKIP)\b", pr_body, re.M):
                if cid.startswith("goal"):
                    out["goal_checks"] += 1
                elif cid.startswith("guard"):
                    out["guard_checks"] += 1
                if res_tok == "PASS":
                    out["checks_passed"] += 1
                elif res_tok == "FAIL":
                    out["checks_failed"] += 1
                elif res_tok == "SKIP":
                    out["checks_skipped"] += 1
                    if cid.startswith("goal"):
                        out["skipped_goal_checks"] += 1
        if not out["review_verdict"]:
            vm = re.search(r"\*\*Verdict:\*\*\s*`([^`]+)`", pr_body)
            if vm:
                out["review_verdict"] = vm.group(1)
                notes_sec = re.search(r"(?:^|\n)Notes:\n((?:- .+\n?)+)", pr_body)
                if notes_sec:
                    out["review_minor"] = sum(1 for ln in notes_sec.group(1).splitlines() if ln.startswith("- "))
    return out


def score_run(
    cfg: dict,
    *,
    run_id: str,
    slug: str = "",
    batch_id: str = "manual",
    ref_json_path: Path | None = None,
    ref_diff_path: Path | None = None,
    repo_dir: Path | None = None,
    cross_test_cmd: str | None = None,
) -> dict[str, Any]:
    """Deterministically score a finished factory run against its reference PR and `factory.json` limits."""
    run_dir = factory_home(cfg) / "runs" / run_id
    st = read_json(run_dir / "state.json")
    if not isinstance(st, dict):
        raise FileNotFoundError(f"Run state not found: {run_dir / 'state.json'}")

    repo_path = repo_dir or (Path(st["repo_dir"]) if st.get("repo_dir") else None)
    ref_data = read_json(ref_json_path) if (ref_json_path and ref_json_path.is_file()) else {}
    ref_diff_text = read_text(ref_diff_path, "") if (ref_diff_path and ref_diff_path.is_file()) else ""
    ref_rows = diff_rows_from_ref(ref_data, ref_diff_text)
    ref_sum = summarize_diff(ref_rows)
    ref_lim = evaluate_diff_limits(ref_sum, cfg)

    base_sha = st.get("base_sha") or st.get("base") or (ref_data.get("base_sha") if isinstance(ref_data, dict) else "") or "base"
    head_ref = st.get("published_sha") or st.get("branch")
    fac_rows = diff_rows_from_git(repo_path, base_sha, head_ref) if repo_path else []
    if not fac_rows and repo_path and head_ref:
        fac_rows = diff_rows_from_git(repo_path, base_sha, None)
    fac_sum = summarize_diff(fac_rows)
    fac_lim = evaluate_diff_limits(fac_sum, cfg)
    ov = compute_overlap(fac_sum, ref_sum)

    # Pull session telemetry from metrics.db (with fallback to state.json usage)
    sess_rows: list[dict] = []
    with suppress(Exception), metrics._connect(cfg) as con:
        sess_rows = [dict(r) for r in con.execute("SELECT * FROM sessions WHERE run_id=?", (run_id,))]
    usage_tot = (st.get("usage") or {}).get("total") or {}
    models = sorted({r["model"] for r in sess_rows if r.get("model")})
    skills: set[str] = set()
    for r in sess_rows:
        with suppress(Exception):
            skills.update(json.loads(r.get("skills_json") or "[]"))

    stage_timeouts = sum(int(r.get("timed_out") or 0) for r in sess_rows)
    max_stage_pct = max(
        (_pct(float(r.get("duration_sec") or 0), _stage_timeout_sec(cfg, str(r.get("stage") or ""))) for r in sess_rows),
        default=0.0,
    )
    dur_sec = float(st.get("elapsed_sec") or usage_tot.get("total_elapsed_sec") or sum(float(r.get("duration_sec") or 0) for r in sess_rows))
    session_wall_pct = _pct(dur_sec, float(cfg["limits"]["session_timeout_min"]) * 60.0)

    ctl = st.get("ctl") or {}
    hist = st.get("history") or []
    replans = max(int(ctl.get("replans") or 0), sum(1 for h in hist if h.get("effect") == "replan"))
    rloops = max(int(ctl.get("review_loops") or 0), sum(1 for h in hist if h.get("stage") == "verify" and h.get("outcome") == "critical" and h.get("next") == "code"))
    cp = st.get("compact_pr") if isinstance(st.get("compact_pr"), dict) else {}
    art = st.get("published_artifacts") or collect_artifacts(repo_path, run_dir)

    cross_exit, cross_summary = None, ""
    if cross_test_cmd and repo_path and repo_path.is_dir():
        cres = run_cmd(cross_test_cmd, cwd=repo_path, timeout=600, env=merged_env(factory_env(cfg)))
        cross_exit = cres.code
        txt = (cres.out or cres.err).strip()
        cross_summary = (txt.splitlines()[-1] if txt else "")[:200]

    task = st.get("task") or {}
    rec: dict[str, Any] = {
        "batch_id": batch_id,
        "slug": slug or (ref_data.get("slug") if isinstance(ref_data, dict) else "") or run_id,
        "repo": (ref_data.get("repo") if isinstance(ref_data, dict) else None) or task.get("repo") or st.get("repo") or "",
        "issue_num": int((ref_data.get("issue") if isinstance(ref_data, dict) else None) or task.get("issue_number") or 0),
        "ref_pr_num": int((ref_data.get("pr") if isinstance(ref_data, dict) else None) or 0),
        "run_id": run_id,
        "model": models[0] if models else str(cfg["copilot"]["model"]),
        "status": str(st.get("status") or ""),
        "verified": int(bool(ctl.get("verified"))),
        "duration_sec": round(dur_sec, 1),
        "ai_credits": round(float(usage_tot.get("ai_credits") or sum(float(r.get("ai_credits") or 0) for r in sess_rows)), 2),
        "input_tokens": int(usage_tot.get("input_tokens") or sum(int(r.get("input_tokens") or 0) for r in sess_rows)),
        "output_tokens": int(usage_tot.get("output_tokens") or sum(int(r.get("output_tokens") or 0) for r in sess_rows)),
        "cache_read_tokens": int(usage_tot.get("cache_read_tokens") or sum(int(r.get("cache_read_tokens") or 0) for r in sess_rows)),
        "tool_calls": sum(int(r.get("tool_count") or 0) for r in sess_rows),
        "sessions": int(usage_tot.get("sessions") or len(sess_rows)),
        "replans": replans,
        "review_loops": rloops,
        "stage_timeouts": stage_timeouts,
        "max_stage_pct": max_stage_pct,
        "session_wall_pct": session_wall_pct,
        "review_verdict": art["review_verdict"],
        "review_critical": art["review_critical"],
        "review_minor": art["review_minor"],
        "compact_status": str(cp.get("status") or ""),
        "compact_net_lines": int(cp.get("net_prod_lines") or 0),
        "fac_files": fac_sum["files"],
        "fac_lines": fac_sum["lines"],
        "fac_prod_files": fac_sum["prod_files"],
        "fac_prod_lines": fac_sum["prod_lines"],
        "fac_test_files": fac_sum["test_files"],
        "fac_test_lines": fac_sum["test_lines"],
        "ref_files": ref_sum["files"],
        "ref_lines": ref_sum["lines"],
        "ref_prod_files": ref_sum["prod_files"],
        "ref_prod_lines": ref_sum["prod_lines"],
        "ref_test_files": ref_sum["test_files"],
        "ref_test_lines": ref_sum["test_lines"],
        "prod_lines_ratio": ov["prod_lines_ratio"],
        "file_jaccard": ov["file_jaccard"],
        "prod_file_jaccard": ov["prod_file_jaccard"],
        "prod_file_recall": ov["prod_file_recall"],
        "prod_file_precision": ov["prod_file_precision"],
        "ref_budget_ok": int(ref_lim["ok"]),
        "ref_budget_violations": "; ".join(ref_lim["violations"]),
        "ref_prod_lines_pct": ref_lim["prod_lines_pct"],
        "fac_budget_ok": int(fac_lim["ok"]),
        "fac_budget_violations": "; ".join(fac_lim["violations"]),
        "fac_prod_lines_pct": fac_lim["prod_lines_pct"],
        "goal_checks": art["goal_checks"],
        "guard_checks": art["guard_checks"],
        "checks_passed": art["checks_passed"],
        "checks_failed": art["checks_failed"],
        "checks_skipped": art["checks_skipped"],
        "skipped_goal_checks": art["skipped_goal_checks"],
        "allowed_test_updates": art["allowed_test_updates"],
        "existing_test_del_lines": fac_sum["test_deletions"],
        "design_lines": art["design_lines"],
        "mermaid_count": art["mermaid_count"],
        "skills_json": json.dumps(sorted(skills)),
        "cross_test_exit": cross_exit,
        "cross_test_summary": cross_summary,
        "detail_json": json.dumps({"overlap": ov, "ref_limits": ref_lim, "fac_limits": fac_lim}),
        "created_at": now_iso(),
    }
    record_eval(cfg, rec)
    return rec


def record_eval(cfg: dict, rec: dict[str, Any]) -> None:
    placeholders = ",".join("?" for _ in _EVAL_COLS)
    updates = ",".join(f"{c}=excluded.{c}" for c in _EVAL_COLS if c not in ("batch_id", "slug", "run_id"))
    sql = f"INSERT INTO eval_runs({','.join(_EVAL_COLS)}) VALUES ({placeholders}) ON CONFLICT(batch_id, slug, run_id) DO UPDATE SET {updates}"
    with metrics._connect(cfg) as con:
        _ensure_eval_table(con)
        con.execute(sql, tuple(rec.get(c) for c in _EVAL_COLS))


def query_evals(cfg: dict, *, batch_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    with metrics._connect(cfg) as con:
        _ensure_eval_table(con)
        if batch_id:
            rows = con.execute("SELECT * FROM eval_runs WHERE batch_id=? ORDER BY slug, id DESC", (batch_id,))
        else:
            rows = con.execute("SELECT * FROM eval_runs ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]


# ── Suite discovery, PR import, safe cleanup, disk guard ─────────────────────

def discover_cases(root: Path, suite_path: Path | None = None) -> list[dict[str, Any]]:
    """Load cases from `suite.json` or auto-discover `(repos|bench)/<slug>` + `(ref|bench-ref)/<slug>.json`."""
    sp = suite_path or (root / "suite.json")
    if sp.is_file():
        data = read_json(sp)
        if isinstance(data, dict) and isinstance(data.get("cases"), list):
            return data["cases"]
        if isinstance(data, list):
            return data
    ref_dir = next((p for p in (root / "ref", root / "bench-ref") if p.is_dir()), None)
    if not ref_dir:
        return []
    repo_roots = [root / "bench", root / "repos"] if ref_dir.name == "bench-ref" else [root / "repos", root / "bench"]
    cases: list[dict[str, Any]] = []
    for jf in sorted(ref_dir.glob("*.json")):
        d = read_json(jf)
        if not isinstance(d, dict):
            continue
        slug = str(d.get("slug") or jf.stem)
        repo = str(d.get("repo") or "")
        issue = d.get("issue")
        matched_repo = next((rr / slug for rr in repo_roots if (rr / slug / ".git").exists()), None)
        fallback_root = next((rr for rr in repo_roots if rr.is_dir()), None)
        cases.append({
            "slug": slug,
            "repo": repo,
            "issue": f"https://github.com/{repo}/issues/{issue}" if (repo and issue) else "",
            "ref_pr": int(d.get("pr") or 0),
            "base_sha": str(d.get("base_sha") or ""),
            "repo_dir": str(matched_repo) if matched_repo else (str(fallback_root / slug) if fallback_root else ""),
            "ref_json": str(jf),
            "ref_diff": str(jf.with_suffix(".diff")) if jf.with_suffix(".diff").is_file() else "",
            "cross_test_cmd": d.get("cross_test_cmd") or None,
        })
    return cases


def infer_cross_test_cmd(repo_dir: Path, ref_diff_path: Path | None) -> str | None:
    """Infer a bounded language-appropriate test command for ref-PR test files when `cross_test_cmd` isn't explicit."""
    if not ref_diff_path or not ref_diff_path.is_file() or not repo_dir.is_dir():
        return None
    test_files = [p for _, _, p in parse_unified_diff(read_text(ref_diff_path, "") or "")
                  if TEST_PATH_RE.search(p) and (repo_dir / p).is_file()]
    if not test_files:
        return None
    if (repo_dir / "go.mod").is_file() and (go_pkgs := sorted({f"./{Path(p).parent.as_posix()}" if Path(p).parent.as_posix() != "." else "." for p in test_files if p.endswith(".go")})):
        return "go test " + " ".join(go_pkgs)
    if (py_tests := [p for p in test_files if p.endswith(".py")]):
        runner = "pytest -q" if shutil.which("pytest") else f"{sys.executable} -m unittest"
        return f"{runner} " + " ".join(py_tests)
    if (repo_dir / "Cargo.toml").is_file() and any(p.endswith(".rs") for p in test_files):
        return "cargo test --lib"
    return None


def _resolve_cross_test_cmd(cfg: dict, case: dict[str, Any], repo_dir: Path) -> str | None:
    if not bool(cfg["eval"]["run_cross_tests"]):
        return None
    if explicit := case.get("cross_test_cmd"):
        return str(explicit)
    ref_diff = Path(case["ref_diff"]) if case.get("ref_diff") else None
    return infer_cross_test_cmd(repo_dir, ref_diff)


def add_pr_case(
    pr_target: str,
    cfg: dict,
    *,
    root: Path,
    suite_path: Path | None = None,
    issue_num: int | None = None,
    slug: str | None = None,
) -> dict[str, Any]:
    """Fetch a GitHub PR via `gh`, save ref JSON+diff, shallow-clone its base commit (no origin), and update `suite.json`."""
    m = _PR_REF_RE.match(pr_target.strip())
    if not m:
        raise ValueError(f"Expected PR URL or owner/repo#N, got: {pr_target}")
    repo, pr_num = m.group(1), int(m.group(2))
    gh = cfg["github"]["command"]

    r_pr = run_cmd([gh, "api", f"repos/{repo}/pulls/{pr_num}"], timeout=60)
    if r_pr.code != 0:
        raise RuntimeError(f"gh api failed for {repo}#{pr_num}: {(r_pr.err or r_pr.out).strip()}")
    pr = json.loads(r_pr.out)
    r_f = run_cmd([gh, "api", "--paginate", f"repos/{repo}/pulls/{pr_num}/files"], timeout=60)
    files = json.loads(r_f.out) if r_f.code == 0 else []
    r_d = run_cmd([gh, "pr", "diff", str(pr_num), "--repo", repo], timeout=60)

    if issue_num is None:
        lm = _ISSUE_LINK_RE.search(str(pr.get("body") or ""))
        if lm:
            issue_num = int(lm.group(2))
    base_sha = str((pr.get("base") or {}).get("sha") or "")
    head_sha = str((pr.get("head") or {}).get("sha") or "")
    case_slug = slug or f"{repo.split('/')[-1]}-{issue_num or pr_num}"

    ref_dir, repos_dir = root / "ref", root / "repos"
    ref_dir.mkdir(parents=True, exist_ok=True)
    repos_dir.mkdir(parents=True, exist_ok=True)
    ref_json_p, ref_diff_p, repo_dir = ref_dir / f"{case_slug}.json", ref_dir / f"{case_slug}.diff", repos_dir / case_slug

    write_json(ref_json_p, {
        "slug": case_slug, "repo": repo, "pr": pr_num, "issue": issue_num,
        "title": pr.get("title") or "", "body": pr.get("body") or "",
        "base_sha": base_sha, "head_sha": head_sha,
        "additions": int(pr.get("additions") or 0), "deletions": int(pr.get("deletions") or 0),
        "changed_files": int(pr.get("changed_files") or len(files)),
        "files": [{"filename": f["filename"], "status": f.get("status", ""),
                   "additions": int(f.get("additions") or 0), "deletions": int(f.get("deletions") or 0)} for f in files],
    })
    if r_d.code == 0 and r_d.out:
        write_text(ref_diff_p, r_d.out)

    if not (repo_dir / ".git").exists():
        repo_dir.mkdir(parents=True, exist_ok=True)
        for cmd in (
            ["git", "init", "-b", "base"],
            ["git", "remote", "add", "origin", f"https://github.com/{repo}.git"],
            ["git", "fetch", "--depth=1", "origin", base_sha],
            ["git", "checkout", "-B", "base", "FETCH_HEAD"],
            ["git", "remote", "remove", "origin"],
        ):
            cres = run_cmd(cmd, cwd=repo_dir, timeout=180)
            if cres.code != 0:
                raise RuntimeError(f"{' '.join(cmd)} failed: {(cres.err or cres.out).strip()}")

    entry = {
        "slug": case_slug, "repo": repo,
        "issue": f"https://github.com/{repo}/issues/{issue_num}" if issue_num else "",
        "ref_pr": pr_num, "base_sha": base_sha, "repo_dir": str(repo_dir),
        "ref_json": str(ref_json_p), "ref_diff": str(ref_diff_p) if ref_diff_p.is_file() else "",
        "cross_test_cmd": None,
    }
    sp = suite_path or (root / "suite.json")
    existing = discover_cases(root, sp) if sp.is_file() else []
    existing = [c for c in existing if c.get("slug") != case_slug] + [entry]
    write_json(sp, {"cases": existing})
    return entry


def prune_pdbs(root: Path, *, dry_run: bool = False) -> tuple[int, int]:
    """Delete huge Windows `.pdb` debug files under `target/` directories to reclaim disk space safely."""
    count = freed = 0
    if not root.is_dir():
        return 0, 0
    for pdb in root.rglob("*.pdb"):
        if "target" not in pdb.parts:
            continue
        with suppress(OSError):
            sz = pdb.stat().st_size
            if not dry_run:
                pdb.unlink()
            count += 1
            freed += sz
    return count, freed


def ensure_disk_space(root: Path, cfg: dict) -> tuple[bool, float]:
    target = root if root.exists() else root.parent
    free_gb = shutil.disk_usage(target).free / (1024 ** 3)
    if free_gb < float(cfg["eval"]["prune_pdb_below_gb"]):
        prune_pdbs(root)
        free_gb = shutil.disk_usage(target).free / (1024 ** 3)
    return free_gb >= float(cfg["eval"]["min_free_gb"]), round(free_gb, 2)


def cleanup_repo(
    repo_dir: Path,
    *,
    base_branch: str = "base",
    keep_build_caches: bool = True,
    prune_pdb: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Reset a benchmark repo to `base`, delete `.factory/` & `factory/*` branches, preserving ignored build caches by default."""
    info: dict[str, Any] = {"repo_dir": str(repo_dir), "branches_removed": 0, "pdb_removed": 0, "pdb_freed_mb": 0.0, "ok": True}
    if not (repo_dir / ".git").exists():
        info["ok"] = False
        return info
    if not dry_run:
        run_cmd(["git", "worktree", "prune"], cwd=repo_dir, timeout=30)
        res = run_cmd(["git", "checkout", "-f", base_branch], cwd=repo_dir, timeout=60)
        if res.code != 0:
            info["ok"] = False
            return info
        run_cmd(["git", "reset", "--hard", base_branch], cwd=repo_dir, timeout=60)
        run_cmd(["git", "clean", "-fd" if keep_build_caches else "-fdx"], cwd=repo_dir, timeout=60)
        fdir = repo_dir / ".factory"
        if fdir.exists():
            shutil.rmtree(fdir, ignore_errors=True)
    r_b = run_cmd(["git", "branch", "--list", "factory/*"], cwd=repo_dir, timeout=30)
    branches = [ln.lstrip("* ").strip() for ln in r_b.out.splitlines() if ln.strip()] if r_b.code == 0 else []
    for br in branches:
        if not dry_run:
            run_cmd(["git", "branch", "-D", br], cwd=repo_dir, timeout=30)
        info["branches_removed"] += 1
    if prune_pdb:
        n, b = prune_pdbs(repo_dir, dry_run=dry_run)
        info["pdb_removed"], info["pdb_freed_mb"] = n, round(b / (1024 * 1024), 1)
    return info


# ── Concurrent queue runner (1 or 2 at a time) ──────────────────────────────

@dataclass
class CaseOutcome:
    slug: str
    run_id: str
    exit_code: int
    elapsed_sec: float
    record: dict[str, Any] | None = None
    error: str = ""


def _parse_json_run_id(stdout: str) -> str:
    idx = stdout.rfind("{")
    if idx != -1:
        with suppress(Exception):
            obj = json.loads(stdout[idx:])
            if isinstance(obj, dict) and obj.get("run_id"):
                return str(obj["run_id"])
    return ""


def _latest_run_for_repo(cfg: dict, repo_dir: Path, since_ts: float) -> str:
    runs_dir = factory_home(cfg) / "runs"
    target = str(repo_dir.resolve()).lower()
    for p in sorted(runs_dir.glob("*/state.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.stat().st_mtime + 2.0 < since_ts:
            break
        st = read_json(p)
        if isinstance(st, dict) and str(Path(st.get("repo_dir", "")).resolve()).lower() == target:
            return str(st.get("run_id") or "")
    return ""


def run_eval_batch(
    cfg: dict,
    cases: list[dict[str, Any]],
    *,
    root: Path,
    batch_id: str,
    concurrency: int | None = None,
    model: str | None = None,
    anti_cheat: bool | None = None,
    cleanup_after: bool = False,
    extra_flags: list[str] | None = None,
) -> list[CaseOutcome]:
    """Run eval cases with bounded concurrency (default 2), pre-run cleanups, disk guard, and deterministic scoring."""
    workers = max(1, int(concurrency if concurrency is not None else cfg["eval"]["concurrency"]))
    use_ac = bool(cfg["eval"]["anti_cheat"] if anti_cheat is None else anti_cheat)
    keep_caches = bool(cfg["eval"]["keep_build_caches"])
    active: set[subprocess.Popen] = set()
    lock = threading.Lock()
    stop_ev = threading.Event()
    logs_dir = root / "logs" / batch_id
    logs_dir.mkdir(parents=True, exist_ok=True)

    def _run_one(case: dict[str, Any]) -> CaseOutcome:
        slug = str(case["slug"])
        repo_dir = Path(case["repo_dir"]).resolve()
        issue = str(case.get("issue") or "")
        if stop_ev.is_set():
            return CaseOutcome(slug, "", 130, 0.0, error="cancelled")
        ok_disk, free_gb = ensure_disk_space(root, cfg)
        if not ok_disk:
            return CaseOutcome(slug, "", 1, 0.0, error=f"low disk space ({free_gb} GB < {cfg['eval']['min_free_gb']} GB)")
        if not (repo_dir / ".git").exists():
            return CaseOutcome(slug, "", 1, 0.0, error=f"missing repo: {repo_dir}")

        cl = cleanup_repo(repo_dir, keep_build_caches=keep_caches)
        if not cl["ok"]:
            return CaseOutcome(slug, "", 1, 0.0, error=f"failed to reset {repo_dir} to base")

        cmd = [sys.executable, str(FACTORY_ROOT / "sf.py"), "run", issue, "--repo", str(repo_dir),
               "--no-push", "--no-watch", "--json"]
        if model:
            cmd += ["--model", model]
        if use_ac:
            cmd.append("--anti-cheat")
        if extra_flags:
            cmd.extend(extra_flags)

        env = os.environ.copy()
        env.update({"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"})
        t0 = time.time()
        print(f"  [eval] START {slug} ({case.get('repo', '')}) model={model or cfg['copilot']['model']}", flush=True)
        proc = subprocess.Popen(cmd, cwd=str(FACTORY_ROOT), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        with lock:
            active.add(proc)
        try:
            out, _ = proc.communicate()
            rc = proc.returncode
        finally:
            with lock:
                active.discard(proc)
        elapsed = round(time.time() - t0, 1)
        write_text(logs_dir / f"{slug}.log", out or "")

        run_id = _parse_json_run_id(out or "") or _latest_run_for_repo(cfg, repo_dir, t0)
        rec = None
        err = ""
        if run_id:
            try:
                rec = score_run(
                    cfg, run_id=run_id, slug=slug, batch_id=batch_id,
                    ref_json_path=Path(case["ref_json"]) if case.get("ref_json") else None,
                    ref_diff_path=Path(case["ref_diff"]) if case.get("ref_diff") else None,
                    repo_dir=repo_dir, cross_test_cmd=_resolve_cross_test_cmd(cfg, case, repo_dir),
                )
            except Exception as exc:
                err = str(exc)
        else:
            err = f"no run_id found (exit={rc})"
        if cleanup_after:
            wt = factory_home(cfg) / "worktrees" / run_id if run_id else None
            if wt and wt.is_dir():
                shutil.rmtree(wt, ignore_errors=True)
        st_lbl = f"{rec['status']}/v={rec['verified']}" if rec else f"exit={rc}"
        print(f"  [eval] DONE  {slug} [{st_lbl}] {ui.fmt_dur(elapsed)} run={run_id or '?'}", flush=True)
        return CaseOutcome(slug, run_id, rc, elapsed, rec, err)

    outcomes: list[CaseOutcome] = []
    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_run_one, c) for c in cases]
            for fut in as_completed(futs):
                outcomes.append(fut.result())
    except KeyboardInterrupt:
        stop_ev.set()
        with lock:
            for p in list(active):
                with suppress(Exception):
                    p.terminate()
        raise
    return sorted(outcomes, key=lambda o: o.slug)


def _fmt_paths(paths: list[str], limit: int = 5) -> str:
    if not paths:
        return "none"
    head = ", ".join(paths[:limit])
    return f"{head} (+{len(paths) - limit} more)" if len(paths) > limit else head


def deterministic_gaps(rec: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """Return concrete deterministic failure/gap flags plus missed and extra prod files (no arbitrary scores)."""
    detail = {}
    with suppress(Exception):
        detail = json.loads(rec.get("detail_json") or "{}")
    ov = detail.get("overlap") or {}
    missed = list(ov.get("missed_prod_files") or [])
    extra = list(ov.get("extra_prod_files") or [])
    flags: list[str] = []
    if not rec.get("verified"):
        flags.append("UNVERIFIED")
    if int(rec.get("stage_timeouts") or 0) > 0:
        flags.append(f"STAGE_TIMEOUT({rec['stage_timeouts']})")
    if not rec.get("ref_budget_ok"):
        flags.append(f"REF_OVER_LIMITS({rec.get('ref_budget_violations')})")
    if not rec.get("fac_budget_ok"):
        flags.append(f"FAC_OVER_LIMITS({rec.get('fac_budget_violations')})")
    if int(rec.get("ref_prod_lines") or 0) > 0 and float(rec.get("prod_lines_ratio") or 0) < 0.25:
        flags.append(f"UNDER_SCOPED({rec['prod_lines_ratio']:.2f}x)")
    if int(rec.get("ref_prod_files") or 0) > 0 and float(rec.get("prod_file_recall") or 0) < 0.50:
        flags.append(f"LOW_FILE_OVERLAP(recall={rec['prod_file_recall']:.2f})")
    if int(rec.get("skipped_goal_checks") or 0) > 0:
        flags.append(f"SKIPPED_GOAL({rec['skipped_goal_checks']})")
    if int(rec.get("existing_test_del_lines") or 0) > 0:
        flags.append(f"DEL_EXISTING_TESTS(-{rec['existing_test_del_lines']}L)")
    if rec.get("cross_test_exit") not in (None, 0):
        flags.append(f"CROSS_TEST_FAIL(exit={rec['cross_test_exit']})")
    return flags, missed, extra


def _git_unified_diff(repo_dir: Path | None, base_ref: str, head_ref: str | None) -> str:
    if not repo_dir or not repo_dir.is_dir() or not base_ref:
        return ""
    args = ["git", "diff", f"{base_ref}..{head_ref}"] if head_ref else ["git", "diff", base_ref]
    res = run_cmd(args, cwd=repo_dir, timeout=60)
    return res.out if res.code == 0 else ""


def _trim_text(txt: str, limit: int = 28000) -> str:
    if len(txt) <= limit:
        return txt
    return txt[:limit] + f"\n... [truncated {len(txt) - limit} chars]"


def _fmt_skills(rec: dict[str, Any]) -> str:
    raw = rec.get("skills_json") or "[]"
    try:
        items = [str(s) for s in json.loads(raw) if s]
    except Exception:
        items = []
    return ", ".join(items) if items else "none"


def build_diagnosis_prompt(
    rec: dict[str, Any],
    *,
    goal: str,
    ref_diff: str,
    fac_diff: str,
    ref_comments: list[str] | None = None,
) -> str:
    """Build a strictly factual, no-scoring gap comparison prompt (Factory PR vs Reference PR)."""
    flags, missed, extra = deterministic_gaps(rec)
    comments_blk = "\n".join(f"- {c[:400]}" for c in (ref_comments or [])[:12]) or "(none)"
    return (
        "Compare the Factory-generated PR diff against the Reference PR diff for the same GitHub issue.\n"
        "STRICT RULES:\n"
        "- Do NOT assign any numeric score, rating, percentage, or letter grade.\n"
        "- Do NOT modify any files or run write commands; answer directly in Markdown.\n"
        "- Cite concrete file paths, symbols, edge cases, and diff hunks for every claim.\n\n"
        f"## Deterministic Facts\n"
        f"- Case: {rec.get('slug')} ({rec.get('repo')} issue #{rec.get('issue_num')} vs RefPR #{rec.get('ref_pr_num')})\n"
        f"- Factory status: {rec.get('status')} (verified={bool(rec.get('verified'))}), model={rec.get('model')}, "
        f"review={rec.get('review_verdict') or '-'} ({rec.get('review_critical')}C/{rec.get('review_minor')}m), "
        f"loops={rec.get('review_loops')}, replans={rec.get('replans')}, timeouts={rec.get('stage_timeouts')}\n"
        f"- Skills invoked: {_fmt_skills(rec)}\n"
        f"- Prod diff: Factory {rec.get('fac_prod_files')}f/{rec.get('fac_prod_lines')}L vs "
        f"Reference {rec.get('ref_prod_files')}f/{rec.get('ref_prod_lines')}L ({rec.get('prod_lines_ratio'):.2f}x)\n"
        f"- Flags: {', '.join(flags) if flags else 'none'}\n"
        f"- Prod files in Reference PR missed by Factory: {_fmt_paths(missed, limit=20)}\n"
        f"- Extra prod files touched only by Factory: {_fmt_paths(extra, limit=20)}\n\n"
        f"## Issue Goal\n{_trim_text(goal or '(unavailable)', 6000)}\n\n"
        f"## Reference PR Review Notes (if any)\n{comments_blk}\n\n"
        f"## Reference PR Diff\n```diff\n{_trim_text(ref_diff or '(unavailable)', 28000)}\n```\n\n"
        f"## Factory PR Diff\n```diff\n{_trim_text(fac_diff or '(no diff — run produced no changes)', 28000)}\n```\n\n"
        "Respond using ONLY these four sections with concise, factual bullet points:\n"
        "## What Factory Missed\n"
        "## What Factory Messed Up / Regressed\n"
        "## Where Factory Matched or Did Better\n"
        "## Root Cause in Factory Process\n"
        "(Name which stage — design, acceptance, code, verify.review, or factory.json limits — allowed each major gap and the concrete fix.)\n"
    )


def diagnose_run(
    cfg: dict,
    rec: dict[str, Any],
    *,
    root: Path,
    ref_json_path: Path | None = None,
    ref_diff_path: Path | None = None,
    repo_dir: Path | None = None,
    model: str | None = None,
) -> tuple[Path, str]:
    """Run a read-only, no-scoring gap diagnosis comparing Factory diff vs Reference PR diff and save Markdown."""
    from . import copilot

    run_dir = factory_home(cfg) / "runs" / rec["run_id"]
    st = read_json(run_dir / "state.json") or {}
    rpath = repo_dir or (Path(st["repo_dir"]) if st.get("repo_dir") else FACTORY_ROOT)
    base_sha = st.get("base_sha") or st.get("base") or "base"
    head_ref = st.get("published_sha") or st.get("branch")
    fac_diff = _git_unified_diff(rpath, base_sha, head_ref)
    if not fac_diff and head_ref:
        fac_diff = _git_unified_diff(rpath, base_sha, None)

    ref_data = read_json(ref_json_path) if (ref_json_path and ref_json_path.is_file()) else {}
    ref_diff = read_text(ref_diff_path, "") if (ref_diff_path and ref_diff_path.is_file()) else ""
    ref_comments = []
    if isinstance(ref_data, dict):
        for key in ("review_comments", "comments", "reviews"):
            for item in (ref_data.get(key) or []):
                txt = item.get("body") if isinstance(item, dict) else str(item)
                if txt and txt.strip():
                    ref_comments.append(txt.strip())

    goal = str((st.get("task") or {}).get("goal") or (ref_data.get("title") if isinstance(ref_data, dict) else "") or "")
    prompt = build_diagnosis_prompt(rec, goal=goal, ref_diff=ref_diff, fac_diff=fac_diff, ref_comments=ref_comments)

    diag_cfg = json.loads(json.dumps(cfg))
    diag_cfg["copilot"]["echo"] = False
    out_dir = root / "reports" / str(rec.get("batch_id") or "manual")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{rec['slug']}-diagnosis.md"
    res = copilot.run_agent(
        prompt, diag_cfg, rpath if rpath.is_dir() else FACTORY_ROOT,
        model=model or cfg["copilot"]["model"], timeout_sec=600.0,
        events_path=out_dir / f"{rec['slug']}-diagnosis.jsonl", stage_label="eval-diagnose",
    )
    body = (res.last_message or "").strip() or f"(diagnosis failed: exit={res.exit_code})"
    write_text(out_path, f"# Gap Diagnosis: {rec['slug']} ({rec['batch_id']})\n\n{body}\n")

    detail = {}
    with suppress(Exception):
        detail = json.loads(rec.get("detail_json") or "{}")
    detail["diagnosis_path"] = str(out_path)
    updated = dict(rec, detail_json=json.dumps(detail))
    record_eval(cfg, updated)
    return out_path, body


# ── Reports & batch comparison ───────────────────────────────────────────────

def format_report(records: list[dict[str, Any]], cfg: dict, *, markdown: bool = False) -> str:
    if not records:
        return "(no eval records)"
    g = cfg["guardrails"]["diff_budget"]
    lim = cfg["limits"]
    lines: list[str] = []

    if markdown:
        lines.append("| Slug | Status | Model | Time | AIC | Fac/Ref Prod L (Ratio) | Prod Recall/Jacc | Review | Checks (P/F/S) | Ref vs Limits | Fac vs Limits | Skills | Gaps |")
        lines.append("|---|---|---|---:|---:|---:|---:|---|---|---|---|---|---|")
        for r in records:
            st = f"{r['status']}{'/ok' if r['verified'] else ''}"
            ratio = f"{r['fac_prod_lines']}/{r['ref_prod_lines']} ({r['prod_lines_ratio']:.2f}x)"
            ov = f"{r['prod_file_recall']:.2f}/{r['prod_file_jaccard']:.2f}"
            rev = f"{r['review_verdict'] or '-'} ({r['review_critical']}C/{r['review_minor']}m)"
            chk = f"{r['checks_passed']}/{r['checks_failed']}/{r['checks_skipped']}"
            rl = "OK" if r["ref_budget_ok"] else f"OVER: {r['ref_budget_violations']}"
            fl = "OK" if r["fac_budget_ok"] else f"OVER: {r['fac_budget_violations']}"
            flags, _, _ = deterministic_gaps(r)
            lines.append(f"| {r['slug']} | {st} | {r['model']} | {ui.fmt_dur(r['duration_sec'] or 0)} | {r['ai_credits']:.1f} | {ratio} | {ov} | {rev} | {chk} | {rl} | {fl} | {_fmt_skills(r)} | {', '.join(flags) or 'none'} |")
        return "\n".join(lines)

    sep = ui.glyph("·", "|")
    lines.append(f"[Factory Limits] diff_budget: {g['max_files']}f/{g['max_lines']}L (prod {g['max_prod_files']}f/{g['max_prod_lines']}L) {sep} loops={lim['max_review_loops']} {sep} replans={lim['max_replans']} {sep} session={lim['session_timeout_min']}m")
    lines.append("[Results: Factory vs Reference PR]")
    for r in records:
        badge = "PASS" if r["verified"] else "FAIL"
        cp = f", compact -{r['compact_net_lines']}L" if r.get("compact_status") == "compacted" and r.get("compact_net_lines") else ""
        lines.append(
            f"- {r['slug']:18s} [{badge}/{r['status']:9s}] {ui.fmt_dur(r['duration_sec'] or 0):>6s} | {r['ai_credits']:5.1f} AIC | "
            f"prod {r['fac_prod_lines']:4d}/{r['ref_prod_lines']:4d}L ({r['prod_lines_ratio']:.2f}x) | "
            f"pRec={r['prod_file_recall']:.2f} pJac={r['prod_file_jaccard']:.2f} | "
            f"rev={r['review_verdict'] or '-'}({r['review_critical']}C/{r['review_minor']}m) | "
            f"chk={r['checks_passed']}P/{r['checks_failed']}F/{r['checks_skipped']}S{cp}"
        )

    lines.append("[Limits Audit: Reference PR vs Factory PR]")
    for r in records:
        ref_tag = f"OK ({r['ref_prod_lines_pct']:.0f}% prodL)" if r["ref_budget_ok"] else f"EXCEEDS ({r['ref_budget_violations']})"
        fac_tag = f"OK ({r['fac_prod_lines_pct']:.0f}% prodL)" if r["fac_budget_ok"] else f"EXCEEDS ({r['fac_budget_violations']})"
        to_tag = f" timeouts={r['stage_timeouts']}" if r["stage_timeouts"] else ""
        lines.append(
            f"- {r['slug']:18s} RefPR #{r['ref_pr_num'] or '?':<5}: {ref_tag:34s} | "
            f"Factory: {fac_tag:22s} | loops={r['review_loops']}/{lim['max_review_loops']} replans={r['replans']}/{lim['max_replans']} "
            f"maxStg={r['max_stage_pct']:.0f}% wall={r['session_wall_pct']:.0f}%{to_tag}"
        )

    lines.append("[Gaps & Missed Prod Files]")
    for r in records:
        flags, missed, extra = deterministic_gaps(r)
        flag_s = ", ".join(flags) if flags else "none"
        lines.append(f"- {r['slug']:18s} flags: {flag_s} | skills: {_fmt_skills(r)}")
        if missed:
            lines.append(f"    missed: {_fmt_paths(missed)}")
        if extra:
            lines.append(f"    extra:  {_fmt_paths(extra)}")

    n = len(records)
    ver = sum(int(r["verified"] or 0) for r in records)
    ref_over = sum(1 for r in records if not r["ref_budget_ok"])
    fac_over = sum(1 for r in records if not r["fac_budget_ok"])
    tot_aic = sum(float(r["ai_credits"] or 0) for r in records)
    avg_rec = sum(float(r["prod_file_recall"] or 0) for r in records) / n
    avg_jac = sum(float(r["prod_file_jaccard"] or 0) for r in records) / n
    lines.append(
        f"[Aggregate] {ver}/{n} verified ({100*ver/n:.0f}%) | {tot_aic:.1f} AIC total | "
        f"avg prod recall={avg_rec:.2f}, jaccard={avg_jac:.2f} | "
        f"ref>limits={ref_over}/{n}, fac>limits={fac_over}/{n}"
    )
    return "\n".join(lines)


def compare_batches(cfg: dict, batch_a: str, batch_b: str) -> dict[str, Any]:
    a = {r["slug"]: r for r in query_evals(cfg, batch_id=batch_a)}
    b = {r["slug"]: r for r in query_evals(cfg, batch_id=batch_b)}
    rows = []
    for slug in sorted(set(a) | set(b)):
        ra, rb = a.get(slug), b.get(slug)
        rows.append({
            "slug": slug,
            "a_verified": bool(ra["verified"]) if ra else None,
            "b_verified": bool(rb["verified"]) if rb else None,
            "delta_recall": round(rb["prod_file_recall"] - ra["prod_file_recall"], 3) if (ra and rb) else None,
            "delta_ratio": round(rb["prod_lines_ratio"] - ra["prod_lines_ratio"], 3) if (ra and rb) else None,
            "delta_aic": round(rb["ai_credits"] - ra["ai_credits"], 2) if (ra and rb) else None,
            "delta_sec": round(rb["duration_sec"] - ra["duration_sec"], 1) if (ra and rb) else None,
        })
    return {"batch_a": batch_a, "batch_b": batch_b, "cases": rows}
