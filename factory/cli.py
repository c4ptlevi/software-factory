"""Command-line interface for the declarative software factory."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from . import metrics, ui
from .config import FACTORY_ROOT, factory_home, load_config, seed_skills_dir
from .copilot import resolve_copilot
from .design_html import render_design_html
from .guardrails import GuardrailContext, run_guardrails
from .orchestrator import resume_run, start_run, watch_pr
from .skills import discover_skills, validate_all
from .util import read_json, read_text, run_cmd
from .vcs import Git


def _build_overrides(args: argparse.Namespace) -> dict:
    ov: dict = {}
    if getattr(args, "model", None):
        ov.setdefault("copilot", {})["model"] = args.model
    if getattr(args, "session_timeout", None) is not None:
        ov.setdefault("limits", {})["session_timeout_min"] = args.session_timeout
    if getattr(args, "max_review_loops", None) is not None:
        ov.setdefault("limits", {})["max_review_loops"] = args.max_review_loops
    if getattr(args, "skip", None):
        for s in args.skip:
            ov.setdefault("stages", {}).setdefault(s, {})["enabled"] = False
    if getattr(args, "enable_lean", False):
        ov.setdefault("guardrails", {}).setdefault("lean_check", {})["enabled"] = True
    if getattr(args, "anti_cheat", False):
        ov.setdefault("copilot", {})["anti_cheat"] = True
    return ov


def _finish_run(state: dict, *, as_json: bool = False) -> int:
    if state.get("status") == "stopped":
        return 130
    if as_json:
        out = {"run_id": state["run_id"], "status": state["status"],
               "verified": state["ctl"]["verified"], "pr": state.get("pr")}
        if state.get("elapsed_sec") is not None:
            out["elapsed_sec"] = state["elapsed_sec"]
        if state.get("usage"):
            out["usage"] = state["usage"]
        print(json.dumps(out, indent=2))
    return 0 if state["ctl"]["verified"] else 1


def cmd_run(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve() if args.repo else None
    cfg = load_config(repo if repo and not args.target.startswith("http") else None, _build_overrides(args))
    return _finish_run(start_run(args.target, cfg, repo_dir=repo, no_push=args.no_push, no_watch=args.no_watch), as_json=args.json)


def cmd_resume(args: argparse.Namespace) -> int:
    cfg = load_config(overrides=_build_overrides(args))
    return _finish_run(resume_run(args.run_id, cfg, no_push=args.no_push, no_watch=args.no_watch), as_json=args.json)


def cmd_watch(args: argparse.Namespace) -> int:
    cfg = load_config(overrides=_build_overrides(args))
    if args.session_timeout is None and not args.no_watch:
        cfg["limits"]["session_timeout_min"] = max(float(cfg["limits"]["session_timeout_min"]), float(cfg["watch"]["timeout_hours"]) * 60.0)
    return _finish_run(
        watch_pr(args.target, cfg, repo_dir=Path(args.repo).resolve() if args.repo else None,
                 prompt=args.prompt, no_push=args.no_push, no_watch=args.no_watch),
        as_json=args.json,
    )


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    runs_dir = factory_home(cfg) / "runs"
    if args.run_id:
        st = read_json(runs_dir / args.run_id / "state.json")
        if not st:
            print(f"Run not found: {args.run_id}", file=sys.stderr)
            return 1
        print(json.dumps(st, indent=2))
        return 0
    rows = []
    for p in sorted(runs_dir.glob("*/state.json"), reverse=True)[:20]:
        st = read_json(p, {})
        ok = bool(st.get("ctl", {}).get("verified"))
        badge = ui.style(f"{st.get('status', '?'):10s}", "green" if ok else "yellow")
        rows.append(f"{ui.style(st.get('run_id', '?'), 'cyan')}  {badge}  stage={st.get('ctl', {}).get('stage')}  verified={ok}")
    print("\n".join(rows) if rows else "(no runs)")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    repo = Path(args.repo or ".").resolve()
    cfg = load_config(repo, _build_overrides(args))
    git = Git(repo, cfg["publish"]["exclude_from_commit"])
    names = args.guardrails or cfg["stages"]["verify"]["steps"][0]["guardrails"]
    ctx = GuardrailContext(repo, git, args.base or git.default_branch(), cfg, args.stage)
    outcome, results = run_guardrails(names, ctx)
    for r in results:
        ui.check_line(r.name, "pass" if r.ok else "fail", r.summary)
    return 0 if outcome == "ok" else 1


def cmd_skills(args: argparse.Namespace) -> int:
    root = seed_skills_dir(FACTORY_ROOT)
    if args.action == "list":
        for s in discover_skills(root).values():
            print(f"  {ui.style(ui.glyph('●', '*'), 'cyan')} {ui.style(s['name'], 'bold')}: {s['description'][:90]}")
        return 0
    report = validate_all(root)
    bad = 0
    for name, errs in report.items():
        if errs:
            bad += 1
            for e in errs:
                print(f"  {ui.style(ui.glyph('✗', 'x'), 'bold', 'red')} {e}", file=sys.stderr)
        else:
            print(f"  {ui.style(ui.glyph('✓', '+'), 'green')} {name}")
    return 1 if bad else 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    cfg = load_config()
    checks = {
        "python": sys.version.split()[0],
        "git": shutil.which("git") or "MISSING",
        "gh": shutil.which(cfg["github"]["command"]) or "MISSING",
        "copilot": resolve_copilot(cfg["copilot"]["command"]) or "MISSING",
        "lean (optional skill)": shutil.which("lean") or "not installed (optional)",
    }
    for k, v in checks.items():
        ok = v != "MISSING"
        icon = ui.style(ui.glyph("✓", "+"), "green") if ok else ui.style(ui.glyph("✗", "x"), "bold", "red")
        print(f"  {icon} {ui.style(f'{k:22s}', 'bold')} {v}")
    return 0 if all(v != "MISSING" for k, v in checks.items() if "optional" not in k) else 1


def cmd_stats(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.backfill:
        nr, ns = metrics.backfill(cfg)
        print(f"Backfilled {nr} run(s) and {ns} session(s) into {metrics.db_path(cfg)}")
    d = metrics.summary(cfg, limit=args.limit)
    if args.json:
        print(json.dumps(d, indent=2)); return 0
    ov, sep = d["overall"], ui.glyph("·", "|")
    pct = f"{(100 * ov['verified'] / ov['total']):.0f}%" if ov["total"] else "0%"
    u_ov = ui.fmt_usage_line(ov)
    lines = [
        f"[Overall] {ov['total']} run(s) ({ov['verified']} verified / {pct}, {ov['failed']} failed, {ov['running']} running)",
        f"- {ov['sessions']} session(s)" + (f" {sep} {u_ov}" if u_ov else "")
        + f" {sep} {ov['tool_calls']} tools {sep} agent time {ui.fmt_dur(ov['total_agent_sec'])} {sep} +{ov['lines_added']}/-{ov['lines_removed']}",
    ]
    cp = d.get("compaction") or {}
    if cp.get("total"):
        att = int(cp["compacted"]) + int(cp["unchanged"]) + int(cp["rolled_back"])
        cpct = f" (-{round(100 * cp['net_lines'] / cp['before_lines'])}%)" if cp.get("before_lines") and cp.get("net_lines") else ""
        bits = [f"{cp['compacted']}/{att} compacted" if att else f"0/{cp['total']} compacted"]
        for k, lbl in (("unchanged", "unchanged"), ("rolled_back", "rolled back"), ("skipped", "skipped")):
            if cp.get(k):
                bits.append(f"{cp[k]} {lbl}")
        lines.append(f"[Compaction] {', '.join(bits)} {sep} net -{cp['net_lines']} prod lines{cpct}")
    if d["by_model"]:
        lines += ["[Models]"] + [
            f"- {m['model']}: {m['sessions']} session(s), avg {ui.fmt_dur(m['avg_sec'] or 0)}"
            + (f", {m['ai_credits']} AIC" if m.get("ai_credits") else "")
            + f", {m['premium_requests']} req" for m in d["by_model"][:5]
        ]
    if d.get("by_phase"):
        lines += ["[Phase Usage]"] + [
            f"- {p['phase']}: {p['sessions']}x, {ui.fmt_dur(p['duration_sec'])}"
            + (f", {p['ai_credits']:.1f} AIC ({p['credits_pct']:.0f}%)" if p.get("ai_credits") else f", {p['premium_requests']:g} req")
            + (f", {ui.fmt_tokens(p['total_tokens'])} tok ({p['tokens_pct']:.0f}%)" if p.get("total_tokens") else "")
            for p in d["by_phase"]
        ]
    if d["by_stage"]:
        lines += ["[Stages]"] + [f"- {s['stage']}: {s['ok']}/{s['runs']} ok" + (f", avg {ui.fmt_dur(s['avg_sec'])}" if s["avg_sec"] is not None else "") for s in d["by_stage"][:6]]
    for label, key in (("[Skills]", "skills"), ("[MCPs]", "mcps")):
        if d[key]:
            lines.append(f"{label} {', '.join(f'{k} ({v})' for k, v in d[key][:8])}")
    if d["recent_runs"]:
        lines += ["[Recent Runs]"] + [
            f"- {r['run_id']} [{r['status']}{'/verified' if r['verified'] else ''}] {r['source'] or ''} ({r['sessions']} sess"
            + (f", {r['ai_credits']:.1f} AIC" if r.get("ai_credits") else f", {r['premium_requests']} req")
            + (f", compact -{r['compact_net_lines']}L" if r.get("compact_status") == "compacted" and r.get("compact_net_lines") else
               (f", compact {r['compact_status']}" if r.get("compact_status") in ("rolled_back", "unchanged") else ""))
            + (f", {ui.fmt_dur(r['duration_sec'])}" if r["duration_sec"] else "") + ")" for r in d["recent_runs"]
        ]
    ui.stage_summary(f"Factory Metrics ({d['db_path']})", lines, max_lines=50, max_chars=6000)
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.repo).resolve() if args.repo else None)
    print(json.dumps(cfg, indent=2))
    return 0


def cmd_design(args: argparse.Namespace) -> int:
    import webbrowser
    cfg = load_config()
    runs_dir = factory_home(cfg) / "runs"
    meta: dict[str, str] = {}
    if args.target and Path(args.target).is_file():
        md_path = Path(args.target).resolve()
        out_path = md_path.with_suffix(".html")
    else:
        run_dir = (runs_dir / args.target) if args.target else next(iter(sorted(runs_dir.glob("*"), reverse=True)), None)
        if not run_dir or not (st := read_json(run_dir / "state.json")):
            print(f"Run not found: {args.target or '(no runs)'}", file=sys.stderr)
            return 1
        meta["run"] = st.get("run_id", run_dir.name)
        repo_md = Path(st["repo_dir"]) / ".factory/design.md" if st.get("repo_dir") else None
        md_path = repo_md if (repo_md and repo_md.is_file()) else next(iter(sorted(run_dir.glob("archive-*/design.md"), reverse=True)), None)
        out_path = run_dir / "design.html"
    if not md_path or not md_path.is_file():
        print("No design.md found for target.", file=sys.stderr)
        return 1
    md, ucfg = read_text(md_path, "") or "", cfg["ui"]
    info = render_design_html(md, out_path, mmdc_path=ucfg["mmdc"], meta=meta)
    lines = ui.extract_md_summary(md, ascii_diagrams=False, html_path=info["path"], svg_count=int(info["svg_rendered"]))
    ui.stage_summary("design summary", lines, max_lines=int(ucfg["design_summary_max_lines"]), max_chars=int(ucfg["design_summary_max_chars"]))
    if args.open:
        webbrowser.open(info["path"].resolve().as_uri())
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    home = factory_home(load_config())
    wt_root, runs_dir, repos_dir = home / "worktrees", home / "runs", home / "repos"
    removed = 0
    if wt_root.is_dir():
        for wt in sorted(p for p in wt_root.iterdir() if p.is_dir()):
            st = read_json(runs_dir / wt.name / "state.json", {}) or {}
            if not args.all and st.get("status") == "running":
                continue
            print(f"{'would remove' if args.dry_run else 'removing'} {wt}")
            if not args.dry_run:
                shutil.rmtree(wt, ignore_errors=True)
            removed += 1
    if not args.dry_run and repos_dir.is_dir():
        for repo in sorted(p for p in repos_dir.iterdir() if (p / ".git").exists()):
            run_cmd(["git", "worktree", "prune"], cwd=repo, timeout=30)
    print(f"{'Would prune' if args.dry_run else 'Pruned'} {removed} worktree(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="sf", description="Declarative spec-driven software factory")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_run_flags(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--model", help="Override Copilot model")
        sp.add_argument("--session-timeout", type=float, help="Session wall-clock timebound (minutes)")
        sp.add_argument("--max-review-loops", type=int, help="Max critical review loops back to code")
        sp.add_argument("--skip", action="append", default=[], help="Disable a stage (repeatable)")
        sp.add_argument("--enable-lean", action="store_true", help="Opt into lean_check guardrail")
        sp.add_argument("--anti-cheat", action="store_true", help="Block web/PR/remote lookups (for benchmark testing)")
        sp.add_argument("--no-push", action="store_true", help="Do not push or open PR")
        sp.add_argument("--no-watch", action="store_true", help="Do not watch PR for follow-up feedback")
        sp.add_argument("--json", action="store_true", help="Also print machine-readable JSON summary at the end")

    r = sub.add_parser("run", help="Run the factory on an issue URL/ref, file, or prompt")
    r.add_argument("target", help="GitHub issue URL/ref, task file path, or inline task")
    r.add_argument("--repo", help="Local git repository path")
    add_run_flags(r)
    r.set_defaults(func=cmd_run)

    res = sub.add_parser("resume", help="Resume a saved run")
    res.add_argument("run_id")
    add_run_flags(res)
    res.set_defaults(func=cmd_resume)

    w = sub.add_parser("watch", help="Watch or revise an existing GitHub PR")
    w.add_argument("target", help="GitHub PR URL or owner/repo#N")
    w.add_argument("-m", "--prompt", help="Immediately revise the PR with these instructions")
    w.add_argument("--repo", help="Local git repository path")
    add_run_flags(w)
    w.set_defaults(func=cmd_watch)

    st = sub.add_parser("status", help="List runs or inspect one run")
    st.add_argument("run_id", nargs="?")
    st.set_defaults(func=cmd_status)

    mt = sub.add_parser("stats", help="Show aggregate metrics and sessions from SQLite")
    mt.add_argument("--limit", type=int, default=10, help="Number of recent runs to show")
    mt.add_argument("--json", action="store_true", help="Print JSON output")
    mt.add_argument("--backfill", action="store_true", help="Import existing run folders into metrics.db first")
    mt.set_defaults(func=cmd_stats)

    chk = sub.add_parser("check", help="Run guardrails directly on a repo")
    chk.add_argument("--repo", help="Repository directory")
    chk.add_argument("--base", help="Base git ref for diff guardrails")
    chk.add_argument("--stage", default="verify")
    chk.add_argument("guardrails", nargs="*", help="Guardrail names (defaults to verify.validate guardrails)")
    chk.set_defaults(func=cmd_check)

    sk = sub.add_parser("skills", help="List or validate agent skills")
    sk.add_argument("action", choices=("list", "validate"))
    sk.set_defaults(func=cmd_skills)

    sub.add_parser("doctor", help="Check installed tools").set_defaults(func=cmd_doctor)

    cf = sub.add_parser("config", help="Print resolved factory configuration")
    cf.add_argument("--repo", help="Include repo .factory.json")
    cf.set_defaults(func=cmd_config)

    ds = sub.add_parser("design", help="Render a run's design.md to dark-mode HTML with Mermaid SVGs and print summary")
    ds.add_argument("target", nargs="?", help="Run ID, path to design.md, or omit for latest run")
    ds.add_argument("--open", action="store_true", help="Open rendered design.html in the default browser")
    ds.set_defaults(func=cmd_design)

    pr = sub.add_parser("prune", help="Remove finished per-run git worktrees under <home>/worktrees")
    pr.add_argument("--all", action="store_true", help="Also remove worktrees for runs marked running")
    pr.add_argument("--dry-run", action="store_true", help="List worktrees that would be removed without deleting")
    pr.set_defaults(func=cmd_prune)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
