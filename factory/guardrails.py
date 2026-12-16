"""Composable opt-in guardrails and concise PR body rendering (no Lean proof attached to PRs)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import ui
from .config import factory_env
from .control import baseline_verdict
from .util import extract_json, merged_env, read_json, read_text, redact, run_cmd, tail, write_json, write_text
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
    original_goal: str = ""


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


def _is_goal(chk: dict) -> bool:
    return bool(chk.get("goal") or chk.get("from_goal") or chk.get("kind") == "goal")


def _is_guard(chk: dict) -> bool:
    return bool(chk.get("guard") or chk.get("kind") == "regression")


def _is_protected(chk: dict) -> bool:
    return _is_goal(chk) or _is_guard(chk)


def _load_plan(ctx: GuardrailContext) -> dict:
    plan = read_json(ctx.repo_dir / _gcfg(ctx, "plan_valid")["plan_path"], {})
    return plan if isinstance(plan, dict) else {}


def check_files_exist(ctx: GuardrailContext, arg: str = "") -> GuardrailResult:
    paths = _gcfg(ctx, "files_exist").get(arg or ctx.stage, [])
    missing = [p for p in paths if not (ctx.repo_dir / p).is_file() or not (read_text(ctx.repo_dir / p, "") or "").strip()]
    if missing:
        return GuardrailResult(False, f"files_exist:{arg}", "fail", f"missing or empty required file(s): {', '.join(missing)}")
    return GuardrailResult(True, f"files_exist:{arg}", "ok", f"found {len(paths)} required file(s)")


def check_plan_valid(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g = _gcfg(ctx, "plan_valid")
    plan = read_json(ctx.repo_dir / g["plan_path"])
    if not isinstance(plan, dict) or not isinstance(plan.get("checks"), list) or not plan["checks"]:
        return GuardrailResult(False, "plan_valid", "fail", f"{g['plan_path']} must be JSON with a non-empty 'checks' list")
    errors = [f"check[{i}] requires 'id' and 'cmd'" for i, chk in enumerate(plan["checks"])
              if not isinstance(chk, dict) or not chk.get("id") or not chk.get("cmd")]
    if g.get("require_goal_check", True) and not any(isinstance(c, dict) and _is_goal(c) for c in plan["checks"]):
        errors.append("plan needs at least one goal check (set '\"goal\": true' written from the task)")
    if ctx.original_goal and not errors:
        ids = [c["id"] for c in plan["checks"]]
        if len(set(ids)) != len(ids):
            errors.append("check IDs must be unique")
        goal = " ".join(ctx.original_goal.split())
        for check in filter(_is_goal, plan["checks"]):
            source, expected = check.get("reproduction"), check.get("expected")
            if not isinstance(source, str) or not source.strip() or " ".join(source.split()) not in goal:
                errors.append(f"{check['id']}: reproduction must quote the original task or issue follow-up")
            if not isinstance(expected, str) or not expected.strip():
                errors.append(f"{check['id']}: specify the expected observable outcome")
            if check.get("allow_skip") or _is_guard(check) or check.get("expect_baseline", "fail") != "fail":
                errors.append(f"{check['id']}: use a non-skippable fail-first goal, not a regression guard")
    if errors:
        return GuardrailResult(False, "plan_valid", "fail", "; ".join(errors))
    return GuardrailResult(True, "plan_valid", "ok", f"{len(plan['checks'])} valid check(s)")


def check_freeze(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g, lock_path = _gcfg(ctx, "freeze"), ctx.repo_dir / ".factory/state/frozen.json"
    targets = list(dict.fromkeys(list(g.get("paths", [])) + list(_load_plan(ctx).get("freeze_paths", []))))
    if ctx.stage == "acceptance":
        hashes = {p: _sha256(ctx.repo_dir / p) for p in targets if (ctx.repo_dir / p).is_file()}
        write_json(lock_path, hashes)
        return GuardrailResult(True, "freeze", "ok", f"froze {len(hashes)} file(s)")
    locked = read_json(lock_path, {}) or {}
    tampered = [p for p, h in locked.items() if not (ctx.repo_dir / p).is_file() or _sha256(ctx.repo_dir / p) != h]
    if tampered:
        return GuardrailResult(False, "freeze", "fail", f"frozen acceptance file(s) modified: {', '.join(tampered)}")
    return GuardrailResult(True, "freeze", "ok", f"{len(locked)} frozen file(s) intact")


def check_compact_pr_plan(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    """Keep goal/guard checks intact while allowing compact-pr to tighten tests (re-verifying edited goal tests still fail on base)."""
    plan_path = _gcfg(ctx, "plan_valid")["plan_path"]
    snap = read_json(ctx.repo_dir / ".factory/state/compact_pr_snap.json", {}) or {}
    before, now = snap.get("plan") or {}, _load_plan(ctx)
    if before.get("publication") != now.get("publication"):
        return GuardrailResult(False, "compact_pr_plan", "fail", "cannot change frozen publication rules")
    cur = {c["id"]: c for c in now.get("checks", []) if isinstance(c, dict) and "id" in c}
    prot = [c for c in before.get("checks", []) if isinstance(c, dict) and "id" in c and _is_protected(c)]
    for check in filter(_is_goal, prot):
        if check.get("reproduction") and cur.get(check["id"]) != check:
            return GuardrailResult(False, "compact_pr_plan", "fail", f"cannot change reproduction: {check['id']}")
    if bad_guards := [c["id"] for c in prot if _is_guard(c) and (c["id"] not in cur or cur[c["id"]].get("cmd") != c.get("cmd") or not _is_protected(cur[c["id"]]))]:
        return GuardrailResult(False, "compact_pr_plan", "fail", f"protected guard check(s) altered or removed: {', '.join(bad_guards)}")
    if bad_goals := [c["id"] for c in prot if _is_goal(c) and (c["id"] not in cur or not _is_goal(cur[c["id"]]))]:
        return GuardrailResult(False, "compact_pr_plan", "fail", f"protected goal check(s) removed: {', '.join(bad_goals)}")
    if set(now.get("allowed_test_updates") or []) - set(before.get("allowed_test_updates") or []):
        return GuardrailResult(False, "compact_pr_plan", "fail", "cannot expand allowed_test_updates during compact-pr")
    goal_cmd_changed = any(_is_goal(c) and cur[c["id"]].get("cmd") != c.get("cmd") for c in prot)
    frozen_before = snap.get("frozen") or {}
    tests_changed = goal_cmd_changed or any(
        p.replace("\\", "/") != plan_path.replace("\\", "/")
        and (not (ctx.repo_dir / p).is_file() or _sha256(ctx.repo_dir / p) != h)
        for p, h in frozen_before.items()
        if TEST_PATH_RE.search(p.replace("\\", "/")) or any(p.replace("\\", "/") in str(c.get("cmd") or "") or Path(p).name in str(c.get("cmd") or "") for c in prot)
    )
    if tests_changed:
        goal_chks = [cur[c["id"]] for c in prot if _is_goal(c) and cur[c["id"]].get("expect_baseline", "fail") == "fail"]
        if goal_chks:
            prod_files = [p for p in ctx.git.changed_files(ctx.base_sha) if not TEST_PATH_RE.search(p)]
            saved_prod = {p: ((ctx.repo_dir / p).read_bytes() if (ctx.repo_dir / p).is_file() else None) for p in prod_files}
            try:
                for p in prod_files:
                    r = subprocess.run(["git", "show", f"{ctx.base_sha}:{p}"], cwd=str(ctx.repo_dir), capture_output=True)
                    if r.returncode == 0:
                        (ctx.repo_dir / p).parent.mkdir(parents=True, exist_ok=True)
                        (ctx.repo_dir / p).write_bytes(r.stdout)
                    else:
                        (ctx.repo_dir / p).unlink(missing_ok=True)
                env, g = merged_env(factory_env(ctx.cfg)), _gcfg(ctx, "commands")
                vacuous = [chk["id"] for chk in goal_chks if _run_one(ctx, chk, env, g)["passed"]]
            finally:
                for p, raw in saved_prod.items():
                    if raw is None:
                        (ctx.repo_dir / p).unlink(missing_ok=True)
                    else:
                        (ctx.repo_dir / p).parent.mkdir(parents=True, exist_ok=True)
                        (ctx.repo_dir / p).write_bytes(raw)
            if vacuous:
                return GuardrailResult(False, "compact_pr_plan", "fail",
                                       f"goal check(s) became vacuous after test edits: {', '.join(vacuous)}")
    targets = list(dict.fromkeys(list(_gcfg(ctx, "freeze").get("paths", [])) + list(now.get("freeze_paths", []))))
    write_json(ctx.repo_dir / ".factory/state/frozen.json", {p: _sha256(ctx.repo_dir / p) for p in targets if (ctx.repo_dir / p).is_file()})
    dropped = max(0, len(before.get("checks", [])) - len(now.get("checks", [])))
    notes = (["compacted tests verified non-vacuous"] if tests_changed else []) + ([f"pruned {dropped} non-goal check(s)"] if dropped else [])
    return GuardrailResult(True, "compact_pr_plan", "ok", "goal/guard checks intact" + (f" ({', '.join(notes)})" if notes else ""))


_FAIL_RE = re.compile(r"(?i)(^--- FAIL:|^FAIL\b|\bFAILED\b|^ERROR\b|Error:|AssertionError|Traceback|panic:|Exception:|fatal error|^\s*E\s+)")
_BASELINE_INFRA_RE = re.compile(
    r"(?im)(?:^|\b)(?:command not found|not recognized as an internal or external command"
    r"|no such file or directory|syntaxerror|indentationerror|usage:\s|unknown flag"
    r"|unrecognized arguments|flag provided but not defined|\[setup failed\]"
    r"|failed to lock|waiting for file lock|permission denied|access is denied|exec format error)"
)
_SKIP_RE = re.compile(r"(?m)(^--- SKIP:\s+\S+|^\s*test\s+\S+\s+\.\.\.\s+ignored\b|^(?:SKIPPED\s+\[|\S+::\S+\s+SKIPPED\b)|\.\.\.\s+skipped\s+['\"]|\bOK \(skipped=[1-9]\d*\))")


def _baseline_infra_reason(row: dict, text: str) -> str | None:
    if row.get("timed_out") or row.get("code") in (124, 126, 127):
        return f"exit/timeout ({row.get('code')})"
    m = _BASELINE_INFRA_RE.search(text)
    return m.group(0).strip() if m else None
_PASS_RE = re.compile(r"(?m)(^--- PASS:\s+\S+|\b[1-9]\d*\s+pass(?:ed|ing)\b|^Ran [1-9]\d* tests?\b|\bTests:\s+.*[1-9]\d*\s+passed\b)")
_ZERO_SKIP_RE = re.compile(r"(?m)(testing: warning: no tests to run|\[no tests to run\]|^Ran 0 tests\b|\bno tests ran\b|\bcollected 0 items\b|\b0 passed;\s*0 failed\b|(?i:\b0 passing\b)|(?i:\b[1-9]\d*\s+skipped\b))")


def _goal_skip_reason(text: str) -> str | None:
    m = _SKIP_RE.search(text) or (None if _PASS_RE.search(text) else _ZERO_SKIP_RE.search(text))
    return m.group(1).strip() if m else None


def _worktree_fp(ctx: GuardrailContext) -> str:
    parts = [ctx.base_sha] + [
        f"{r}:{_sha256(ctx.repo_dir / r) if (ctx.repo_dir / r).is_file() else '-'}"
        for r in sorted(ctx.git.changed_files(ctx.base_sha))
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _check_sig(chk: dict) -> list:
    return [
        chk["cmd"], int(chk.get("expect_exit", 0)),
        chk.get("stdout_regex") or "", chk.get("stderr_regex") or "",
        bool(chk.get("allow_skip")), _is_goal(chk) or bool(chk.get("extra")),
    ]


def _check_row(chk: dict, **extra) -> dict:
    return {
        "id": chk["id"], "cmd": chk["cmd"], "kind": chk.get("kind", "check"),
        "tier": str(chk.get("tier", "fast")).lower(), "goal": _is_goal(chk),
        "expect_baseline": chk.get("expect_baseline", "fail"), "is_guard": _is_guard(chk),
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
    skip_reason = (
        _goal_skip_reason(res.out + "\n" + res.err)
        if ok and ctx.stage != "acceptance" and g["fail_on_skipped_goal"] and not chk.get("allow_skip")
        and (chk.get("goal") or chk.get("from_goal") or chk.get("kind") == "goal" or chk.get("extra"))
        else None
    )
    ok = ok and not skip_reason
    dur, tier = round(res.duration, 2), str(chk.get("tier", "fast")).lower()
    extra: dict = {"passed": ok, "code": res.code, "timed_out": res.timed_out, "duration_sec": dur,
                   "stdout_tail": tail(res.out, int(g["output_tail_chars"])),
                   "stderr_tail": tail(res.err, int(g["output_tail_chars"]))}
    if ok:
        ui.check_line(chk["id"], "pass", f"({ui.fmt_dur(dur)})", tier=tier)
    else:
        rel = f"{g['logs_dir'].rstrip('/')}/{re.sub(r'[^A-Za-z0-9_.-]+', '_', chk['id']).strip('_') or 'check'}.log"
        note = f"goal check silently skipped tests ({skip_reason})" if skip_reason else ""
        write_text(ctx.repo_dir / rel, (f"{note}\n" if note else "") + res.out + (f"\n--- STDERR ---\n{res.err}" if res.err else ""))
        lines = [ln.rstrip() for ln in (res.out + "\n" + res.err).splitlines() if ln.strip()]
        n_ex = int(g["failure_excerpt_lines"])
        excerpt = (([note] if note else []) + (list(dict.fromkeys(ln for ln in lines if _FAIL_RE.search(ln)))[:n_ex] or lines[-min(n_ex, 10):]))[:n_ex]
        extra.update(log_path=rel, failure_lines=excerpt)
        ui.check_line(chk["id"], "fail", f"({f'skipped: {skip_reason}' if skip_reason else f'exit {res.code}'}, {ui.fmt_dur(dur)}{', timeout' if res.timed_out else ''})  {rel}",
                      tier=tier, excerpt=excerpt)
    return _check_row(chk, **extra)


def _run_batch(ctx: GuardrailContext, checks: list[dict], *, tier: str = "", fp: str = "", cache: dict | None = None,
               reuse_failed: bool = False, max_workers: int | None = None) -> list[dict]:
    if not checks:
        return []
    g, env = _gcfg(ctx, "commands"), merged_env(factory_env(ctx.cfg))
    lock, active, done, total, tag, sep = threading.Lock(), [], 0, len(checks), (f"{tier} " if tier else ""), ui.glyph("·", "|")
    workers = max(1, min(int(g["max_workers"]) if max_workers is None else int(max_workers), total))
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
                if (isinstance(hit, dict) and hit.get("fp") == fp and hit.get("sig") == _check_sig(chk)
                        and isinstance(row, dict) and (row.get("passed") or (reuse_failed and not row.get("timed_out")))):
                    ui.check_line(cid, "cached", "(unchanged)" if row.get("passed") else "(unchanged fail)", tier=ctier)
                    return {**row, "cached": True, "cache_status": "hit"}
                result = _run_one(ctx, chk, env, g)
                if cache is not None:
                    result["cache_status"] = (
                        "unavailable" if not fp else "cold" if not isinstance(hit, dict)
                        else "check_changed" if hit.get("sig") != _check_sig(chk)
                        else "tree_changed" if hit.get("fp") != fp else "bypassed"
                    )
                return result
            finally:
                with lock:
                    active.remove(cid); done += 1; _upd()
                spin.bump_tools(cid)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(_exec, checks))


def check_baseline(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g, plan = _gcfg(ctx, "baseline"), _load_plan(ctx)
    checks = plan.get("checks", [])
    if g["skip_full_tier"]:
        checks = [c for c in checks if str(c.get("tier", "fast")).lower() != "full" or c.get("reproduction")]
    has_wip = ctx.replan and bool(set(ctx.git.changed_files(ctx.base_sha)) - set(plan.get("freeze_paths", [])))
    by_id = {c["id"]: c for c in checks if isinstance(c, dict) and c.get("id")}
    rows = _run_batch(ctx, checks)
    bad = []
    for r in rows:
        before = len(bad)
        r["baseline_verdict"] = v = baseline_verdict(r["expect_baseline"], r["passed"], r["is_guard"])
        chk = by_id.get(r["id"], {})
        log_txt = (read_text(ctx.repo_dir / r["log_path"], "") or "") if r.get("log_path") else "\n".join(r.get("failure_lines", []))
        if v == "vacuous" and g.get("fail_on_vacuous", True) and not has_wip:
            bad.append(f"{r['id']}: passed before coding (vacuous check)")
        elif v == "broken" and g.get("fail_on_broken_guard", True):
            bad.append(f"{r['id']}: guard failed on clean base (broken)")
        elif v == "fails" and g.get("reject_infra_errors", True) and (infra := _baseline_infra_reason(r, log_txt)):
            r["baseline_verdict"] = "infra_error"
            bad.append(f"{r['id']}: fail-first baseline failed due to infra/compile/timeout error ({infra}), not a test assertion")
        elif v == "fails" and (pat := chk.get("baseline_regex")):
            if not re.search(pat, log_txt, re.M):
                r["baseline_verdict"] = "regex_mismatch"
                bad.append(f"{r['id']}: fail-first baseline output did not match baseline_regex {pat!r}")
        if len(bad) > before:
            r["rejected"] = True
    write_json(ctx.repo_dir / ".factory/state/baseline.json", {"checks": rows})
    return (GuardrailResult(False, "baseline", "fail", "; ".join(bad), {"checks": rows}) if bad
            else GuardrailResult(True, "baseline", "ok", f"baseline verified for {len(rows)} check(s)", {"checks": rows}))


def check_commands(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g, checks = _gcfg(ctx, "commands"), list(_load_plan(ctx).get("checks", []))
    extra = read_json(ctx.repo_dir / g["extra_checks_path"])
    extra_list = extra.get("checks", []) if isinstance(extra, dict) else (extra if isinstance(extra, list) else [])
    seen = {c["id"] for c in checks if isinstance(c, dict) and c.get("id")}
    for c in extra_list:
        if isinstance(c, dict) and c.get("id") and c.get("cmd") and c["id"] not in seen:
            checks.append({**c, "extra": True}); seen.add(c["id"])
    fast = [c for c in checks if str(c.get("tier", "fast")).lower() != "full"]
    full = [c for c in checks if str(c.get("tier", "fast")).lower() == "full"]
    fp = _worktree_fp(ctx) if g["cache_by_tree"] else ""
    cache_path = ctx.repo_dir / ".factory/state/check_cache.json"
    cache = (read_json(cache_path, {}) or {}) if fp else {}

    by_id, max_retry_s = {c["id"]: c for c in checks}, float(g["guard_retry_max_sec"])

    def _run_tier(batch: list[dict], tier: str) -> list[dict]:
        res = _run_batch(ctx, batch, tier=tier, fp=fp, cache=cache, reuse_failed=True)
        # Re-run once sequentially if 2+ fresh checks failed together in a parallel batch (e.g. temp-file/port contention)
        if len(batch) > 1 and int(g["max_workers"]) > 1:
            collided = [
                r["id"] for r in res
                if not r["passed"] and not r.get("cached") and not r.get("timed_out")
                and float(r.get("duration_sec", 0)) <= max_retry_s
            ]
            if len(collided) >= 2:
                ui.check_line(", ".join(collided), "retry", "parallel collision retry (sequential)")
                seq = {r["id"]: {**r, "retried": True} for r in _run_batch(ctx, [by_id[i] for i in collided], tier="retry", fp=fp, cache=cache, max_workers=1)}
                res = [seq.get(r["id"], r) for r in res]
        return res

    rows = _run_tier(fast, "fast")
    if all(r["passed"] for r in rows):
        rows += _run_tier(full, "full")
    else:
        for c in full:
            ui.check_line(c["id"], "skip", "(skipped: fast failed)", tier="full")
        rows += [_check_row(c, skipped=True) for c in full]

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
        retried = {r["id"]: {**r, "retried": True} for r in _run_batch(ctx, [by_id[i] for i in retry_ids], tier="retry", fp=fp, cache=cache, max_workers=1)}
        rows = [retried.get(r["id"], r) for r in rows]

    if fp:
        for r in rows:
            if not r.get("skipped") and not r.get("cached") and not r.get("timed_out"):
                cache[r["id"]] = {"fp": fp, "cmd": r["cmd"], "sig": _check_sig(by_id[r["id"]]), "row": r}
        write_json(cache_path, cache)

    evidence = {"passed": bool(rows) and all(r["passed"] for r in rows), "checks": rows,
                "tree": fp or _worktree_fp(ctx)}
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
    g, plan = _gcfg(ctx, "protect_existing_tests"), _load_plan(ctx)
    allowed = {p.replace("\\", "/") for p in (plan.get("allowed_test_updates") or []) if isinstance(p, str)}
    max_del = int(g.get("max_deleted_lines", 0))
    violations = [(p.replace("\\", "/"), d) for _, d, p in ctx.git.diff_numstat(ctx.base_sha)
                  if TEST_PATH_RE.search(p) and p.replace("\\", "/") not in allowed and d > max_del]
    if violations:
        locked = {k.replace("\\", "/") for k in (read_json(ctx.repo_dir / ".factory/state/frozen.json", {}) or {})}
        outcome = "plan_defect" if (ctx.stage == "verify" and all(p in locked for p, _ in violations)) else "fail"
        vlist = ", ".join(f"{p} (-{d} lines)" for p, d in violations)
        return GuardrailResult(
            False, "protect_existing_tests", outcome,
            f"deleted existing test lines not listed in plan.json 'allowed_test_updates': {vlist} "
            "(restore deleted lines, or if intentional per design.md, add the file path to 'allowed_test_updates' in .factory/plan.json)",
        )
    return GuardrailResult(True, "protect_existing_tests", "ok", "existing tests preserved")


def check_diff_budget(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g = _gcfg(ctx, "diff_budget")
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


def resolution_gap(plan: dict, evidence: dict, review: dict) -> str:
    """A passing implementation check alone cannot establish that a reported problem is fixed."""
    resolution = review.get("resolution")
    if not isinstance(resolution, dict):
        return "Missing independent assessment of the original problem."
    if resolution.get("status") != "resolved" or resolution.get("gap"):
        return str(resolution.get("gap") or "Original problem not established as resolved.")
    observations = resolution.get("observations")
    goals = [c for c in plan.get("checks", []) if _is_goal(c)]
    if not goals or not isinstance(observations, dict):
        return "Missing reproduction checks or observed outcomes."
    rows = {r["id"]: r for r in evidence.get("checks", [])}
    for c in goals:
        cid = c["id"]
        row, observed = rows.get(cid, {}), observations.get(cid)
        if not (c.get("reproduction") and c.get("expected") and isinstance(observed, str) and observed.strip()
                and row.get("cmd") == c["cmd"] and row.get("passed") is True
                and not row.get("skipped") and not row.get("timed_out")):
            return f"{cid}: missing matching, passing reproduction evidence or independent observation."
    return ""


def check_review_verdict(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    g = _gcfg(ctx, "review_verdict")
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
    resolution = data.get("resolution")
    if ctx.original_goal and (verdict in ("approve", "minor") or
                              (isinstance(resolution, dict) and resolution.get("status") == "plan_defect")):
        evidence = read_json(ctx.repo_dir / _gcfg(ctx, "commands")["evidence_path"], {}) or {}
        if gap := resolution_gap(_load_plan(ctx), evidence, data):
            write_text(ctx.repo_dir / ".factory/feedback.md", f"# Original problem not verified\n\n{gap}\n")
            return GuardrailResult(False, "review_verdict", "plan_defect", gap, data)
    if verdict == "approve":
        return GuardrailResult(True, "review_verdict", "ok", data.get("summary") or "review: approve", data)
    items = (
        list(data.get("minor") or []) + list(data.get("comments") or [])
        + [f"**{k}**: {v}" for k, v in checks.items() if isinstance(v, str) and v.strip().lower().startswith("minor")]
    ) if verdict == "minor" else (data.get("critical") or data.get("issues") or [])
    lines = [f"# Review feedback ({verdict})", "", data.get("summary", ""), *(
        f"- {it}" if isinstance(it, str) else f"- **{it.get('area', 'issue')}** ({it.get('location', '?')}): {it.get('detail') or it.get('message', '')}"
        for it in items
    )]
    write_text(ctx.repo_dir / ".factory/feedback.md", "\n".join(lines).strip() + "\n")
    return GuardrailResult(False, "review_verdict", verdict, f"review verdict={verdict}: {len(items)} finding(s)", data)


def check_lean(ctx: GuardrailContext, _arg: str = "") -> GuardrailResult:
    """Opt-in Lean check (disabled by default in factory.json; Lean is an optional skill, not core)."""
    g = _gcfg(ctx, "lean_check")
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
            if not fn:
                res = GuardrailResult(False, spec, "fail", f"unknown guardrail: {name}")
            elif not _gcfg(ctx, name).get("enabled", name != "lean_check"):
                res = GuardrailResult(True, name, "ok", "disabled (opt-in)" if name == "lean_check" else "disabled")
            else:
                res = fn(ctx, arg)
            results.append(res)
            if ctx.step == "validate" and name != "commands":
                gates.append((name, res.ok, res.summary))
            if not res.ok:
                return res.outcome, results
        return "ok", results
    finally:
        ui.gate_bar(gates)


def pr_guidance(repo_dir: Path) -> tuple[list[str], list[str]]:
    """Find local GitHub PR templates and contribution guides without following external links."""
    templates, guides = [], []
    for folder in (repo_dir, repo_dir / ".github", repo_dir / "docs"):
        if not folder.is_dir() or folder.is_symlink():
            continue
        for entry in folder.iterdir():
            if entry.is_symlink():
                continue
            if entry.is_dir() and entry.name.lower() == "pull_request_template":
                templates.extend(p.relative_to(repo_dir).as_posix() for p in entry.iterdir()
                                 if not p.is_symlink() and p.is_file() and p.suffix.lower() in (".md", ".txt"))
            elif entry.stem.lower() in ("pull_request_template", "contributing", "agents") and entry.is_file():
                if entry.stem.lower() == "pull_request_template":
                    templates.append(entry.relative_to(repo_dir).as_posix())
                elif entry.stem.lower() == "contributing" or entry.name.lower() == "agents.md":
                    guides.append(entry.relative_to(repo_dir).as_posix())
    workflows = repo_dir / ".github" / "workflows"
    if workflows.is_dir() and not workflows.is_symlink() and not workflows.parent.is_symlink():
        for path in workflows.iterdir():
            if path.suffix.lower() in (".yml", ".yaml") and path.is_file() and not path.is_symlink():
                if re.search(r"pull_request(?:_target)?\b", read_text(path, "")):
                    guides.append(path.relative_to(repo_dir).as_posix())
    return sorted(templates), sorted(guides)


def submission_restriction(repo_dir: Path, guides: list[str]) -> str:
    for guide in guides:
        policy = " ".join(read_text(repo_dir / guide, "").lower().split())
        if re.search(r"\b(?:do not submit|do not accept|no) (?:any )?(?:ai[- ]generated (?:pull requests|prs|contributions)"
                     r"|(?:pull requests|prs|contributions) generated by (?:ai|llms?))\b", policy):
            return f"{guide} prohibits AI-generated submissions."
    return ""


def pr_publication(repo_dir: Path, *, verified: bool, draft: bool) -> tuple[str, str]:
    """Return the reviewed title override and any reason to hold remote publication."""
    templates, guides = pr_guidance(repo_dir)
    if restriction := submission_restriction(repo_dir, guides):
        return "", restriction
    review = read_json(repo_dir / ".factory/review.json", {})
    pr = review.get("pr") if isinstance(review, dict) else None
    pr = pr if isinstance(pr, dict) else {}
    if pr.get("hold"):
        return "", redact(str(pr["hold"]))
    if draft and pr.get("no_draft"):
        return "", "Repository does not allow draft PRs."
    if (templates or guides) and (not verified or pr.get("standards_checked") is not True):
        return "", "Repository PR requirements have not been verified."
    title = pr.get("title")
    title = redact(" ".join(title.split())) if verified and isinstance(title, str) else ""
    if templates:
        selected = pr.get("template")
        body = pr.get("body_markdown")
        if selected not in templates or not isinstance(body, str) or not body.strip():
            return "", "Missing reviewed PR template selection or filled body."
        template = read_text(repo_dir / selected, "")
        if template.strip() == body.strip():
            return "", "PR template has not been filled in."
        pos = 0
        def structure(markdown: str) -> list[str]:
            return [re.sub(r"^([-*+] )\[[xX]\]", r"\1[ ]", line.strip())
                    for line in markdown.splitlines() if re.match(r"^(?:#{1,6}\s|[-*+] \[[ xX]\])", line.strip())]

        submitted = structure(body)
        for item in structure(template):
            at = next((i for i in range(pos, len(submitted)) if submitted[i].startswith(item)), -1)
            if at < 0:
                return "", f"Missing or reordered PR template heading or checklist item: {item}"
            pos = at + 1
    return title, ""


def render_pr_body(task: Task, repo_dir: Path, *, verified: bool, changed_files: list[str],
                   models: dict[str, list[str]] | None = None, results_sha: str = "") -> str:
    """Publish maintainer-facing text and recorded outcomes, never internal review notes or logs."""
    root = repo_dir / ".factory"

    def text(value: object) -> str:
        return " ".join(value.split()) if isinstance(value, str) else ""

    def checks(path: str) -> dict:
        data = read_json(root / path, {})
        rows = data.get("checks") if isinstance(data, dict) else data
        return {c["id"]: c for c in rows if isinstance(c, dict) and c.get("id")} if isinstance(rows, list) else {}

    def outcome(row: dict) -> str:
        if row.get("skipped"):
            return "Skipped"
        if row.get("timed_out"):
            return "Timed out"
        return "Passed" if row.get("passed") else "Failed"

    review = read_json(root / "review.json", {}) or {}
    pr = review.get("pr") if isinstance(review, dict) else None
    pr = pr if isinstance(pr, dict) and verified else {}
    plan = {**checks("extra_checks.json"), **checks("plan.json")}
    baseline, final = checks("state/baseline.json"), checks("state/evidence.json")
    baseline = {cid: row for cid, row in baseline.items()
                if cid in final and row.get("cmd") == final[cid].get("cmd")}
    lines = ["## Summary", "", text(pr.get("summary")) or text(task.title)]
    accepted = read_json(root / "plan.json", {}) or {}
    resolved_issue = (verified and not resolution_gap(accepted, {"checks": list(final.values())}, review)
                      and all(baseline.get(c["id"], {}).get("baseline_verdict") == "fails"
                              for c in accepted.get("checks", []) if _is_goal(c)))
    issue = f"{'Fixes' if resolved_issue else 'Refs'} #{task.issue_number}" if task.issue_number else ""
    if issue:
        lines += ["", issue]
    if not verified:
        lines += ["", "Draft: verification is incomplete."]

    results = text(pr.get("results"))
    if results:
        lines += ["", "## Results", "", f"At `{results_sha[:12]}`: {results}" if results_sha else results]
    elif verified:
        resolved = [text(plan[cid].get("description")) for cid, row in final.items()
                    if cid in plan and _is_goal(plan[cid]) and row.get("passed")
                    and baseline.get(cid, {}).get("baseline_verdict") == "fails"]
        if any(resolved):
            lines += ["", "## Results", "", "Previously failing cases now pass:", "",
                      *[f"- {description}" for description in resolved if description]]
    decisions = pr.get("decisions")
    if isinstance(decisions, list) and (items := [f"- {text(d)}" for d in decisions if text(d)]):
        lines += ["", "## Design decisions", "", *items]
    if limit := text(pr.get("limitations")):
        lines += ["", "## Limitations", "", limit]

    lines += ["", "## Verification", ""]
    verification_start = len(lines)
    if final:
        lines += ["| Test coverage | Before | After |", "|---|---|---|"]
        for cid, row in final.items():
            description = (text(plan.get(cid, {}).get("description")) or f"`{cid}`").replace("|", r"\|")
            before = outcome(baseline[cid]) if cid in baseline else "Not recorded"
            lines.append(f"| {description} | {before} | {outcome(row)} |")
    else:
        lines.append("No local test results recorded.")

    verification = "\n".join(lines[verification_start:])
    reviewed = pr.get("body_markdown")
    reviewed = reviewed.strip() if isinstance(reviewed, str) else ""
    custom = reviewed or (read_text(root / "pr_body.md", "") or "").strip()
    if custom:
        lines = [custom]
    elif isinstance(design := pr.get("design_markdown"), str) and design.strip():
        appendix = ["", "<details>", "<summary>Design notes and diagrams</summary>", "",
                    design.strip(), "", "</details>"]
        if len("\n".join(lines + appendix)) <= 64000:
            lines += appendix
    attribution = ["AI-assisted development with [Software Factory]"
                   "(https://github.com/c4ptlevi/software-factory) and GitHub Copilot CLI.", ""]
    roles = {"design": "design", "acceptance": "test design", "code": "implementation",
             "verify-review": "code review", "compact-pr": "refinement", "respond": "feedback"}
    for model, stages in (models or {}).items():
        if work := [role for stage, role in roles.items() if stage in stages]:
            attribution.append(f"- `{text(model)}`: {', '.join(work)}")
    if not attribution[-1]:
        attribution.append("Model information was not recorded.")
    if reviewed:
        body = reviewed.replace("{{issue}}", issue).replace("{{verification}}", verification)
        if issue and "{{issue}}" not in reviewed and f"#{task.issue_number}" not in reviewed:
            body += "\n\n" + issue
        if "{{ai_usage}}" in body:
            return redact(body.replace("{{ai_usage}}", "\n".join(attribution))) + "\n"
        lines = [body]
    lines += ["", "## AI usage", "", *attribution]
    return redact("\n".join(lines).strip()) + "\n"
