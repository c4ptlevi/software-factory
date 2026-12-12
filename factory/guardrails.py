"""Composable opt-in guardrails and concise PR body rendering (no Lean proof attached to PRs)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import base64
import hashlib
import re
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import ui
from .config import factory_env
from .control import baseline_verdict
from .util import extract_json, merged_env, read_json, read_text, run_cmd, tail, write_json, write_text
from .vcs import TEST_PATH_RE, Git, Task


@dataclass
class GuardrailContext:
    repo_dir: Path
    git: Git
    base_sha: str
    cfg: dict
    stage: str
    step: str = ""
    remaining_fn: Callable[[], float] | None = None
    last_message: str = ""
    replan: bool = False


@dataclass
class GuardrailResult:
    ok: bool
    name: str
    outcome: str = "ok"  # ok | fail | critical | redesign
    summary: str = ""
    details: dict = field(default_factory=dict)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _gcfg(ctx: GuardrailContext, key: str) -> dict:
    return ctx.cfg["guardrails"].get(key, {})


def check_files_exist(ctx: GuardrailContext, arg: str = "") -> GuardrailResult:
    table = _gcfg(ctx, "files_exist")
    paths = table.get(arg or ctx.stage, [])
    missing = [p for p in paths if not (ctx.repo_dir / p).is_file() or not (read_text(ctx.repo_dir / p, "") or "").strip()]
    if missing:
        return GuardrailResult(False, f"files_exist:{arg}", "fail", f"missing or empty required file(s): {', '.join(missing)}")
    return GuardrailResult(True, f"files_exist:{arg}", "ok", f"found {len(paths)} required file(s)")


def check_plan_valid(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g = _gcfg(ctx, "plan_valid")
    if not g.get("enabled", True):
        return GuardrailResult(True, "plan_valid", "ok", "disabled")
    plan = read_json(ctx.repo_dir / g["plan_path"])
    if not isinstance(plan, dict) or not isinstance(plan.get("checks"), list) or not plan["checks"]:
        return GuardrailResult(False, "plan_valid", "fail", f"{g['plan_path']} must be JSON with a non-empty 'checks' list")
    errors: list[str] = []
    has_goal = False
    for i, chk in enumerate(plan["checks"]):
        if not isinstance(chk, dict) or not chk.get("id") or not chk.get("cmd"):
            errors.append(f"check[{i}] requires 'id' and 'cmd'")
        elif chk.get("goal") or chk.get("from_goal") or chk.get("kind") == "goal":
            has_goal = True
    if g.get("require_goal_check", True) and not has_goal:
        errors.append("plan needs at least one goal check (set '\"goal\": true' written from the task)")
    if errors:
        return GuardrailResult(False, "plan_valid", "fail", "; ".join(errors))
    return GuardrailResult(True, "plan_valid", "ok", f"{len(plan['checks'])} valid check(s)")


def check_freeze(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g = _gcfg(ctx, "freeze")
    if not g.get("enabled", True):
        return GuardrailResult(True, "freeze", "ok", "disabled")
    lock_path = ctx.repo_dir / ".factory/state/frozen.json"
    plan = read_json(ctx.repo_dir / _gcfg(ctx, "plan_valid")["plan_path"], {}) or {}
    targets = list(dict.fromkeys(list(g.get("paths", [])) + list(plan.get("freeze_paths", []))))
    if ctx.stage == "acceptance":
        hashes = {p: _sha256(ctx.repo_dir / p) for p in targets if (ctx.repo_dir / p).is_file()}
        write_json(lock_path, hashes)
        return GuardrailResult(True, "freeze", "ok", f"froze {len(hashes)} file(s)")
    locked = read_json(lock_path, {}) or {}
    tampered = [p for p, h in locked.items() if not (ctx.repo_dir / p).is_file() or _sha256(ctx.repo_dir / p) != h]
    if tampered:
        return GuardrailResult(False, "freeze", "fail", f"frozen acceptance file(s) modified: {', '.join(tampered)}")
    return GuardrailResult(True, "freeze", "ok", f"{len(locked)} frozen file(s) intact")


def _is_protected(chk: dict) -> bool:
    return bool(chk.get("goal") or chk.get("from_goal") or chk.get("kind") == "goal"
                or chk.get("guard") or chk.get("kind") == "regression")


def check_compact_pr_plan(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    """Lock goal/guard checks & their frozen test files while allowing compact-pr to prune dead helper checks/tests."""
    plan_path = _gcfg(ctx, "plan_valid")["plan_path"]
    snap = read_json(ctx.repo_dir / ".factory/state/compact_pr_snap.json", {}) or {}
    before, now = snap.get("plan") or {}, read_json(ctx.repo_dir / plan_path, {}) or {}
    cur = {c["id"]: c for c in now.get("checks", []) if isinstance(c, dict) and "id" in c}
    prot = [c for c in before.get("checks", []) if isinstance(c, dict) and "id" in c and _is_protected(c)]
    if bad := [c["id"] for c in prot if c["id"] not in cur or cur[c["id"]].get("cmd") != c.get("cmd") or not _is_protected(cur[c["id"]])]:
        return GuardrailResult(False, "compact_pr_plan", "fail", f"protected goal/guard check(s) altered or removed: {', '.join(bad)}")
    cmds = [str(c.get("cmd") or "") for c in prot]
    toks = {m.strip("\"'") for cmd in cmds for m in re.findall(r"(?:-(?:run|k|t)\s+|::)([A-Za-z0-9_.-]+)", cmd)}
    wt, tampered = snap.get("worktree") or {}, []
    for p, h in (snap.get("frozen") or {}).items():
        norm = p.replace("\\", "/")
        if norm == plan_path.replace("\\", "/"):
            continue
        in_base = bool(ctx.git._run("ls-tree", "--name-only", ctx.base_sha, "--", norm, check=False).strip())
        raw = base64.b64decode(wt[p]).decode("utf-8", errors="ignore") if isinstance(wt.get(p), str) else (read_text(ctx.repo_dir / p, "") or "")
        if in_base or any(norm in c or Path(p).name in c for c in cmds) or any(t in raw for t in toks):
            if not (ctx.repo_dir / p).is_file() or _sha256(ctx.repo_dir / p) != h:
                tampered.append(p)
    if tampered:
        return GuardrailResult(False, "compact_pr_plan", "fail", f"locked goal/guard test file(s) modified: {', '.join(tampered)}")
    targets = list(dict.fromkeys(list(_gcfg(ctx, "freeze").get("paths", [])) + list(now.get("freeze_paths", []))))
    write_json(ctx.repo_dir / ".factory/state/frozen.json", {p: _sha256(ctx.repo_dir / p) for p in targets if (ctx.repo_dir / p).is_file()})
    dropped = max(0, len(before.get("checks", [])) - len(now.get("checks", [])))
    return GuardrailResult(True, "compact_pr_plan", "ok", "goal/guard checks & locked tests intact" + (f", pruned {dropped} non-goal check(s)" if dropped else ""))


_FAIL_RE = re.compile(r"(?i)(^--- FAIL:|^FAIL\b|\bFAILED\b|^ERROR\b|Error:|AssertionError|Traceback|panic:|Exception:|fatal error|^\s*E\s+)")


def _worktree_fp(ctx: GuardrailContext) -> str:
    parts = [ctx.base_sha] + [
        f"{r}:{_sha256(ctx.repo_dir / r) if (ctx.repo_dir / r).is_file() else '-'}"
        for r in sorted(ctx.git.changed_files(ctx.base_sha))
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _check_row(chk: dict, **extra) -> dict:
    return {
        "id": chk["id"], "cmd": chk["cmd"], "kind": chk.get("kind", "check"),
        "tier": str(chk.get("tier", "fast")).lower(),
        "goal": bool(chk.get("goal") or chk.get("from_goal") or chk.get("kind") == "goal"),
        "expect_baseline": chk.get("expect_baseline", "fail"),
        "is_guard": bool(chk.get("guard", False) or chk.get("kind") == "regression"),
        "passed": False, "code": -1, "timed_out": False, "duration_sec": 0.0,
        "stdout_tail": "", "stderr_tail": "", **extra,
    }


def _run_one(ctx: GuardrailContext, chk: dict, env: dict[str, str], g: dict) -> dict:
    timeout = float(chk.get("timeout_sec", g["default_timeout_sec"]))
    if ctx.remaining_fn:
        timeout = max(1.0, min(timeout, ctx.remaining_fn()))
    res = run_cmd(chk["cmd"], cwd=ctx.repo_dir, env=env, timeout=timeout)
    ok = (not res.timed_out) and (res.code == int(chk.get("expect_exit", 0)))
    ok = ok and (not chk.get("stdout_regex") or bool(re.search(chk["stdout_regex"], res.out, re.M)))
    ok = ok and (not chk.get("stderr_regex") or bool(re.search(chk["stderr_regex"], res.err, re.M)))
    dur, tier = round(res.duration, 2), str(chk.get("tier", "fast")).lower()
    extra: dict = {"passed": ok, "code": res.code, "timed_out": res.timed_out, "duration_sec": dur,
                   "stdout_tail": tail(res.out, int(g["output_tail_chars"])),
                   "stderr_tail": tail(res.err, int(g["output_tail_chars"]))}
    if ok:
        ui.check_line(chk["id"], "pass", f"({ui.fmt_dur(dur)})", tier=tier)
    else:
        rel = f"{g['logs_dir'].rstrip('/')}/{re.sub(r'[^A-Za-z0-9_.-]+', '_', chk['id']).strip('_') or 'check'}.log"
        write_text(ctx.repo_dir / rel, res.out + (f"\n--- STDERR ---\n{res.err}" if res.err else ""))
        lines = [ln.rstrip() for ln in (res.out + "\n" + res.err).splitlines() if ln.strip()]
        n_ex = int(g["failure_excerpt_lines"])
        excerpt = list(dict.fromkeys(ln for ln in lines if _FAIL_RE.search(ln)))[:n_ex] or lines[-min(n_ex, 10):]
        extra.update(log_path=rel, failure_lines=excerpt)
        ui.check_line(chk["id"], "fail", f"(exit {res.code}, {ui.fmt_dur(dur)}{', timeout' if res.timed_out else ''})  {rel}",
                      tier=tier, excerpt=excerpt)
    return _check_row(chk, **extra)


def _run_batch(ctx: GuardrailContext, checks: list[dict], *, tier: str = "", fp: str = "", cache: dict | None = None,
               reuse_failed: bool = False) -> list[dict]:
    if not checks:
        return []
    g, env = _gcfg(ctx, "commands"), merged_env(factory_env(ctx.cfg))
    lock, active, done, total, tag, sep = threading.Lock(), [], 0, len(checks), (f"{tier} " if tier else ""), ui.glyph("·", "|")
    with ui.Spinner(f"{tag}0/{total}", prefix=ctx.step or ctx.stage, heartbeat_sec=float(ctx.cfg["ui"]["heartbeat_min"]) * 60.0,
                    remaining_fn=ctx.remaining_fn, unit="check") as spin:
        def _upd() -> None:
            cur = ", ".join(active[:2]) + (f" +{len(active) - 2}" if len(active) > 2 else "")
            spin.set(f"{tag}{done}/{total}" + (f" {sep} running: {cur}" if cur else ""))

        def _exec(chk: dict) -> dict:
            nonlocal done
            cid, ctier = chk["id"], str(chk.get("tier", tier or "fast")).lower()
            with lock:
                active.append(cid); _upd()
            try:
                hit = cache.get(cid) if (fp and cache is not None) else None
                row = hit.get("row") if isinstance(hit, dict) else None
                if (isinstance(hit, dict) and hit.get("fp") == fp and hit.get("cmd") == chk["cmd"]
                        and isinstance(row, dict) and (row.get("passed") or (reuse_failed and not row.get("timed_out")))):
                    ui.check_line(cid, "cached", "(unchanged)" if row.get("passed") else "(unchanged fail)", tier=ctier)
                    return {**row, "cached": True}
                return _run_one(ctx, chk, env, g)
            finally:
                with lock:
                    active.remove(cid); done += 1; _upd()
                spin.bump_tools(cid)

        with ThreadPoolExecutor(max_workers=max(1, min(int(g["max_workers"]), total))) as pool:
            return list(pool.map(_exec, checks))


def check_baseline(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g = _gcfg(ctx, "baseline")
    if not g.get("enabled", True):
        return GuardrailResult(True, "baseline", "ok", "disabled")
    plan = read_json(ctx.repo_dir / _gcfg(ctx, "plan_valid")["plan_path"], {}) or {}
    checks = plan.get("checks", [])
    if g["skip_full_tier"]:
        checks = [c for c in checks if str(c.get("tier", "fast")).lower() != "full"]
    has_wip = ctx.replan and bool(set(ctx.git.changed_files(ctx.base_sha)) - set(plan.get("freeze_paths", [])))
    rows = _run_batch(ctx, checks)
    bad = []
    for r in rows:
        r["baseline_verdict"] = v = baseline_verdict(r["expect_baseline"], r["passed"], r["is_guard"])
        if v == "vacuous" and g.get("fail_on_vacuous", True) and not has_wip:
            bad.append(f"{r['id']}: passed before coding (vacuous check)")
        elif v == "broken" and g.get("fail_on_broken_guard", True):
            bad.append(f"{r['id']}: guard failed on clean base (broken)")
    write_json(ctx.repo_dir / ".factory/state/baseline.json", {"checks": rows})
    return (GuardrailResult(False, "baseline", "fail", "; ".join(bad), {"checks": rows}) if bad
            else GuardrailResult(True, "baseline", "ok", f"baseline verified for {len(rows)} check(s)", {"checks": rows}))


def check_commands(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g = _gcfg(ctx, "commands")
    if not g.get("enabled", True):
        return GuardrailResult(True, "commands", "ok", "disabled")
    checks = (read_json(ctx.repo_dir / _gcfg(ctx, "plan_valid")["plan_path"], {}) or {}).get("checks", [])
    fast = [c for c in checks if str(c.get("tier", "fast")).lower() != "full"]
    full = [c for c in checks if str(c.get("tier", "fast")).lower() == "full"]
    fp = _worktree_fp(ctx) if g["cache_by_tree"] else ""
    cache_path = ctx.repo_dir / ".factory/state/check_cache.json"
    cache = (read_json(cache_path, {}) or {}) if fp else {}

    rows = _run_batch(ctx, fast, tier="fast", fp=fp, cache=cache, reuse_failed=True)
    if all(r["passed"] for r in rows):
        rows += _run_batch(ctx, full, tier="full", fp=fp, cache=cache, reuse_failed=True)
    else:
        for c in full:
            ui.check_line(c["id"], "skip", "(skipped: fast failed)", tier="full")
        rows += [_check_row(c, skipped=True) for c in full]

    by_id, max_retry_s = {c["id"]: c for c in checks}, float(g["guard_retry_max_sec"])
    for _ in range(max(0, int(g["guard_retries"]))):
        if not all(r["passed"] for r in rows if not r["is_guard"] and not r.get("skipped")):
            break
        retry_ids = [
            r["id"] for r in rows
            if not r["passed"] and r["is_guard"] and not r.get("skipped")
            and not r.get("cached") and not r.get("timed_out") and float(r.get("duration_sec", 0)) <= max_retry_s
        ]
        if not retry_ids:
            break
        ui.check_line(", ".join(retry_ids), "retry", "flaky guard retry")
        retried = {r["id"]: {**r, "retried": True} for r in _run_batch(ctx, [by_id[i] for i in retry_ids], tier="retry", fp=fp, cache=cache)}
        rows = [retried.get(r["id"], r) for r in rows]

    if fp:
        for r in rows:
            if not r.get("skipped") and not r.get("cached") and not r.get("timed_out"):
                cache[r["id"]] = {"fp": fp, "cmd": r["cmd"], "row": r}
        write_json(cache_path, cache)

    evidence = {"passed": bool(rows) and all(r["passed"] for r in rows), "checks": rows}
    write_json(ctx.repo_dir / g["evidence_path"], evidence)
    failed = [r for r in rows if not r["passed"] and not r.get("skipped")]
    if failed:
        evidence["feedback_extra"] = "\n\n".join(
            f"### `{r['id']}` (exit {r['code']}, log: `{r.get('log_path', '')}`)\n```\n" + "\n".join(r.get("failure_lines", [])) + "\n```"
            for r in failed
        )
        return GuardrailResult(False, "commands", "fail", "failed check(s): " + ", ".join(f"{r['id']} (exit {r['code']})" for r in failed), evidence)
    return GuardrailResult(True, "commands", "ok", f"all {len(rows)} check(s) passed", evidence)


def evidence_lines(path: Path, *, fail_lines: int = 8, with_logs: bool = True) -> list[str]:
    """Compact per-check lines from `.factory/state/evidence.json` (shared by prompts and UI summary)."""
    ev = read_json(path)
    if not isinstance(ev, dict) or not isinstance(ev.get("checks"), list):
        return []
    out: list[str] = []
    for r in ev["checks"]:
        st = "SKIP" if r.get("skipped") else ("PASS" if r.get("passed") else f"FAIL(exit {r.get('code')})")
        tags = ",".join([str(r.get("tier", "fast")), *(["cached"] if r.get("cached") else []), *(["retried"] if r.get("retried") else [])])
        log_note = f" log={r['log_path']}" if (with_logs and r.get("log_path")) else ""
        out.append(f"- {r.get('id')} [{tags}]: {st} ({ui.fmt_dur(r.get('duration_sec', 0))}){log_note}")
        if not r.get("passed") and not r.get("skipped") and r.get("failure_lines"):
            out.extend(f"  > {ln}" for ln in r["failure_lines"][:fail_lines])
    return out


def evidence_digest(path: Path) -> str:
    ev = read_json(path)
    lines = evidence_lines(path)
    return "\n".join([f"Validation passed: {bool(ev.get('passed'))}", *lines]) if (isinstance(ev, dict) and lines) else "(not run yet)"


def check_protect_existing_tests(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g = _gcfg(ctx, "protect_existing_tests")
    if not g.get("enabled", True):
        return GuardrailResult(True, "protect_existing_tests", "ok", "disabled")
    max_del = int(g.get("max_deleted_lines", 0))
    violations = [f"{p} (-{d} lines)" for _, d, p in ctx.git.diff_numstat(ctx.base_sha)
                  if TEST_PATH_RE.search(p) and d > max_del]
    if violations:
        return GuardrailResult(False, "protect_existing_tests", "fail",
                               f"deleted existing test lines: {', '.join(violations)}")
    return GuardrailResult(True, "protect_existing_tests", "ok", "existing tests preserved")


def check_diff_budget(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g = _gcfg(ctx, "diff_budget")
    if not g.get("enabled", True):
        return GuardrailResult(True, "diff_budget", "ok", "disabled")
    rows = ctx.git.diff_numstat(ctx.base_sha)
    prod = [(a, d) for a, d, p in rows if not TEST_PATH_RE.search(p)]
    tf, tl, pf, pl = len(rows), sum(a + d for a, d, _ in rows), len(prod), sum(a + d for a, d in prod)
    checks = [
        (tf > int(g["max_files"]) or tl > int(g["max_lines"]), f"total {tf}f/{tl}L > {g['max_files']}f/{g['max_lines']}L"),
        (g.get("max_prod_files") is not None and pf > int(g["max_prod_files"]), f"prod {pf} files > max_prod_files ({g.get('max_prod_files')})"),
        (g.get("max_prod_lines") is not None and pl > int(g["max_prod_lines"]), f"prod {pl} lines > max_prod_lines ({g.get('max_prod_lines')})"),
    ]
    if errs := [msg for bad, msg in checks if bad]:
        return GuardrailResult(False, "diff_budget", "fail", "diff exceeds budget: " + "; ".join(errs) + " — trim production edits")
    return GuardrailResult(True, "diff_budget", "ok", f"diff {tf} files / {tl} lines (prod {pf} files / {pl} lines)")


def check_review_verdict(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g = _gcfg(ctx, "review_verdict")
    if not g.get("enabled", True):
        return GuardrailResult(True, "review_verdict", "ok", "disabled")
    path = ctx.repo_dir / g["path"]
    data = read_json(path) or extract_json(ctx.last_message)
    if not isinstance(data, dict):
        return GuardrailResult(False, "review_verdict", "fail", f"missing or invalid JSON review at {g['path']}")
    write_json(path, data)
    verdict = str(data.get("verdict", "")).lower().strip()
    if verdict not in ("approve", "minor", "critical", "redesign"):
        return GuardrailResult(False, "review_verdict", "fail", f"invalid review verdict {verdict!r}")
    checks = data.get("checks") if isinstance(data.get("checks"), dict) else {}
    missing = [k for k in g.get("required_checks", []) if k not in checks]
    if missing:
        return GuardrailResult(False, "review_verdict", "fail", f"review missing required area(s): {', '.join(missing)}")
    if verdict in ("approve", "minor"):
        return GuardrailResult(True, "review_verdict", "ok", data.get("summary") or f"review: {verdict}", data)
    criticals = data.get("critical") or data.get("issues") or []
    lines = [f"# Review feedback ({verdict})", "", data.get("summary", ""), ""]
    for item in criticals:
        lines.append(f"- {item}" if isinstance(item, str) else f"- **{item.get('area', 'issue')}** ({item.get('location', '?')}): {item.get('detail') or item.get('message', '')}")
    write_text(ctx.repo_dir / ".factory/feedback.md", "\n".join(lines).strip() + "\n")
    outcome = "redesign" if verdict == "redesign" else "critical"
    return GuardrailResult(False, "review_verdict", outcome, f"review verdict={verdict}: {len(criticals)} finding(s)", data)


def check_lean(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    """Opt-in Lean check (disabled by default in factory.json; Lean is an optional skill, not core)."""
    g = _gcfg(ctx, "lean_check")
    if not g.get("enabled", False):
        return GuardrailResult(True, "lean_check", "ok", "disabled (opt-in)")
    files = sorted(ctx.repo_dir.glob(g.get("glob", ".factory/**/*.lean")))
    if not files:
        return GuardrailResult(True, "lean_check", "ok", "no .lean files")
    lean_exe = g.get("lean") or shutil.which("lean")
    if not lean_exe:
        return GuardrailResult(False, "lean_check", "fail", "lean executable not found on PATH")
    env = merged_env(factory_env(ctx.cfg))
    for f in files:
        res = run_cmd([lean_exe, str(f)], cwd=ctx.repo_dir, env=env, timeout=float(g.get("timeout_sec", 120)))
        if not res.ok or "declaration uses 'sorry'" in (res.out + res.err):
            return GuardrailResult(False, "lean_check", "fail", f"lean failed on {f.name}: {tail(res.err or res.out, 800)}")
    return GuardrailResult(True, "lean_check", "ok", f"checked {len(files)} .lean file(s)")


REGISTRY: dict[str, Callable[[GuardrailContext, str], GuardrailResult]] = {
    "files_exist": check_files_exist,
    "plan_valid": check_plan_valid,
    "freeze": check_freeze,
    "compact_pr_plan": check_compact_pr_plan,
    "baseline": check_baseline,
    "commands": check_commands,
    "protect_existing_tests": check_protect_existing_tests,
    "diff_budget": check_diff_budget,
    "review_verdict": check_review_verdict,
    "lean_check": check_lean,
}


def run_guardrails(names: list[str], ctx: GuardrailContext) -> tuple[str, list[GuardrailResult]]:
    """Run declared guardrails in order; stop on first failure and return (outcome, results)."""
    results, gates = [], []
    try:
        for spec in names:
            name, _, arg = spec.partition(":")
            if name == "commands" and gates:
                ui.gate_bar(gates); gates.clear()
            fn = REGISTRY.get(name)
            res = fn(ctx, arg) if fn else GuardrailResult(False, spec, "fail", f"unknown guardrail: {name}")
            results.append(res)
            if ctx.step == "validate" and name != "commands":
                gates.append((name, res.ok, res.summary))
            if not res.ok:
                return res.outcome, results
        return "ok", results
    finally:
        ui.gate_bar(gates)


def render_pr_body(task: Task, repo_dir: Path, *, verified: bool, changed_files: list[str]) -> str:
    """Concise PR body: summary, validation evidence table, review summary, changed files (no Lean proof)."""
    evidence = read_json(repo_dir / ".factory/state/evidence.json", {}) or {}
    review = read_json(repo_dir / ".factory/review.json", {}) or {}
    status = "Verified" if verified else "Draft (unverified)"
    lines = [f"## Summary", "", f"{task.title}", "", f"**Status:** {status}"]
    if task.issue_number:
        lines.append(f"**Closes:** #{task.issue_number}")
    checks = evidence.get("checks") or []
    if checks:
        lines += ["", "## Validation", "", "| Check | Result | Time |", "|---|---|---|"]
        for c in checks:
            lines.append(f"| `{c['id']}` | {'PASS' if c['passed'] else 'FAIL'} | {c['duration_sec']}s |")
    if review:
        lines += ["", "## Verification & Review", "", f"**Verdict:** `{review.get('verdict', 'n/a')}` — {review.get('summary', '')}"]
        minor = review.get("minor") or review.get("comments") or []
        if minor:
            lines += ["", "Notes:"] + [f"- {m}" for m in minor[:6]]
    if changed_files:
        lines += ["", "## Changed Files", ""] + [f"- `{f}`" for f in changed_files[:40]]
    return "\n".join(lines).strip() + "\n"
