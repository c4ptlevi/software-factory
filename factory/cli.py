"""Command-line interface for the declarative software factory."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from . import ui
from .config import FACTORY_ROOT, factory_home, load_config, seed_skills_dir
from .copilot import resolve_copilot
from .guardrails import GuardrailContext, run_guardrails
from .orchestrator import resume_run, start_run
from .skills import discover_skills, validate_all
from .util import read_json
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
    return ov


def cmd_run(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve() if args.repo else None
    cfg = load_config(repo if repo and not args.target.startswith("http") else None, _build_overrides(args))
    state = start_run(args.target, cfg, repo_dir=repo, no_push=args.no_push, no_watch=args.no_watch)
    print(json.dumps({"run_id": state["run_id"], "status": state["status"],
                      "verified": state["ctl"]["verified"], "pr": state.get("pr")}, indent=2))
    return 0 if state["ctl"]["verified"] else 1


def cmd_resume(args: argparse.Namespace) -> int:
    cfg = load_config(overrides=_build_overrides(args))
    state = resume_run(args.run_id, cfg, no_push=args.no_push, no_watch=args.no_watch)
    print(json.dumps({"run_id": state["run_id"], "status": state["status"],
                      "verified": state["ctl"]["verified"], "pr": state.get("pr")}, indent=2))
    return 0 if state["ctl"]["verified"] else 1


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


def cmd_config(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.repo).resolve() if args.repo else None)
    print(json.dumps(cfg, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="sf", description="Declarative spec-driven software factory")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_run_flags(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--model", help="Override Copilot model")
        sp.add_argument("--session-timeout", type=float, help="Session wall-clock timebound (minutes)")
        sp.add_argument("--max-review-loops", type=int, help="Max critical review/swarm loops back to code")
        sp.add_argument("--skip", action="append", default=[], help="Disable a stage (repeatable)")
        sp.add_argument("--enable-lean", action="store_true", help="Opt into lean_check guardrail")
        sp.add_argument("--no-push", action="store_true", help="Do not push or open PR")
        sp.add_argument("--no-watch", action="store_true", help="Do not watch PR for follow-up feedback")

    r = sub.add_parser("run", help="Run the factory on an issue URL/ref, file, or prompt")
    r.add_argument("target", help="GitHub issue URL/ref, task file path, or inline task")
    r.add_argument("--repo", help="Local git repository path")
    add_run_flags(r)
    r.set_defaults(func=cmd_run)

    res = sub.add_parser("resume", help="Resume a saved run")
    res.add_argument("run_id")
    add_run_flags(res)
    res.set_defaults(func=cmd_resume)

    st = sub.add_parser("status", help="List runs or inspect one run")
    st.add_argument("run_id", nargs="?")
    st.set_defaults(func=cmd_status)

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

    args = p.parse_args(argv)
    return args.func(args)
