"""Command line: `sf <command>` (see README)."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from . import control, intake, skills
from . import proofkit as pk
from . import verification as vf
from .config import FACTORY_ROOT, apply_env, copilot_home, factory_home, load_config
from .console import Role, color_enabled, style
from .copilot import CopilotRunner
from .git import Git
from .github import GitHub
from .orchestrator import Factory, FactoryError, sf_command, summarize
from .util import log, read_json


def _overrides(args: argparse.Namespace) -> dict:
    o: dict = {}

    def put(dotted: str, value) -> None:
        *parents, leaf = dotted.split(".")
        node = o
        for p in parents:
            node = node.setdefault(p, {})
        node[leaf] = value

    for name, key in (("max_iterations", "loop.tries.code"), ("max_replans", "loop.max_replans"),
                      ("model", "copilot.model"), ("base", "publish.base")):
        if getattr(args, name, None) is not None:
            put(key, getattr(args, name))
    if getattr(args, "draft", False):
        put("publish.draft", True)
    for item in getattr(args, "set", None) or []:
        key, _, raw = item.partition("=")
        try:
            put(key.strip(), json.loads(raw))
        except json.JSONDecodeError:
            put(key.strip(), raw)
    return o


def _resolve_run(home: Path, run_id: str | None) -> str:
    names = sorted(p.parent.name for p in (home / "runs").glob("*/state.json"))
    if not names:
        raise FactoryError("no runs yet")
    if not run_id or run_id == "latest":
        return names[-1]
    hits = [run_id] if run_id in names else [n for n in names if run_id in n]
    if len(hits) == 1:
        return hits[0]
    raise FactoryError(f"run '{run_id}' not found" if not hits else f"ambiguous run id: {', '.join(hits)}")


def _run_ctx(args, home: Path) -> tuple[dict, vf.Docs, Path]:
    run_id = _resolve_run(home, getattr(args, "run_id", None) or os.environ.get("FACTORY_RUN_ID"))
    state = read_json(home / "runs" / run_id / "state.json")
    return state, vf.Docs(Path(state["worktree"]), run_id), home / "runs" / run_id


def _print_summary(state: dict) -> None:
    role: Role = {"running": "info", "verified": "success", "failed": "error"}[state["status"]]
    print(style(summarize(state), role, enabled=color_enabled()))


def _finish(f: Factory) -> int:
    try:
        f.run()
    except KeyboardInterrupt:
        f.save()
        log(f"interrupted; continue with: sf resume {f.run_id}", level="warning")
        return 130
    finally:
        f.close()
    _print_summary(f.state)
    return 0 if f.state["status"] == "verified" else 1


# ---------------------------------------------------------------------- runs

def cmd_run(args, cfg, home) -> int:
    repo = Path(args.repo).resolve()
    sources = [x for x in (args.task, args.task_file, args.pr, args.issue, args.text) if x]
    if len(sources) != 1:
        raise FactoryError("give exactly one task source: TEXT, --task, --task-file, --pr or --issue")
    if args.task or args.text:
        task = intake.from_text(args.task or args.text)
    elif args.task_file:
        task = intake.from_file(args.task_file)
    else:
        gh = GitHub(cfg, repo, home / "tmp")
        task = intake.from_pr(gh, args.pr, cfg["watch"]) if args.pr else intake.from_issue(gh, args.issue)
    return _finish(Factory.create(cfg, home, task, repo, publish=not args.no_publish, watch=not args.no_watch))


def cmd_resume(args, cfg, home) -> int:
    f = Factory.load(cfg, home, _resolve_run(home, args.run_id))
    if args.no_watch:
        f.state["watch_pr"] = False
        if f.ctl["stage"] == "watch":
            f.ctl["stage"] = control.after_publish(f.limits(), f.ctl)
    if f.ctl["stage"] == "done":
        log("run already finished")
        _print_summary(f.state)
        return 0
    return _finish(f)


def cmd_watch(args, cfg, home) -> int:
    f = Factory.load(cfg, home, _resolve_run(home, args.run_id))
    if not f.state["pr"]["number"]:
        raise FactoryError("this run has no PR to watch")
    f.state["watch_pr"] = True
    f.ctl["stage"] = control.after_publish(f.limits(), f.ctl)
    f.state["watch"].pop("started", None)
    return _finish(f)


def cmd_status(args, cfg, home) -> int:
    if not args.run_id:
        for p in sorted((home / "runs").glob("*/state.json")):
            state = read_json(p)
            if state:
                _print_summary(state)
        return 0
    run_id = _resolve_run(home, args.run_id)
    state = read_json(home / "runs" / run_id / "state.json")
    if args.json:
        print(json.dumps(state, indent=2))
        return 0
    _print_summary(state)
    enabled = color_enabled()
    for a in state["attempts"]:
        ok = {True: "ok", False: "FAIL", None: "-"}[a["success"]]
        role: Role = {True: "success", False: "error", None: "muted"}[a["success"]]
        print(style(f"  {a['phase']:9} {a['attempt']:10} {(a['session_id'] or '')[:8]:8} {ok:4} {a['duration']:>7}s "
                    f"skills={','.join(a['skills']) or '-'}", role, enabled=enabled))
    for e in state["maintenance_errors"]:
        print(style(f"  ! {e['error']}", "warning", enabled=enabled))
    print(f"  run dir:  {home / 'runs' / run_id}\n  worktree: {state['worktree']}")
    return 0


# ---------------------------------------------------------------------- agent tools

def cmd_plan_check(args, cfg, home) -> int:
    state, docs, run_dir = _run_ctx(args, home)
    cfg = load_config(docs.worktree, _overrides(args))
    pc = vf.check_plan(docs, cfg)
    print(vf.format_check(pc))
    if not (args.baseline and pc["ok"]):
        return 0 if pc["ok"] else 1
    design, plan = vf.load(docs)
    results = vf.run_evidence(plan, docs, cfg, run_dir / "sandbox-check", echo=print)
    guards = state["validated_evidence"] if state["ctl"]["rev"] else []
    verdicts, errors, falsified = vf.baseline(design, plan, results, guards)
    print("\n" + vf.baseline_report(plan, verdicts, errors, falsified))
    return 0 if not errors else 1


def cmd_evidence(args, cfg, home) -> int:
    _, docs, run_dir = _run_ctx(args, home)
    cfg = load_config(docs.worktree, _overrides(args))
    _, plan = vf.load(docs)
    only = [x.strip() for x in args.only.split(",")] if args.only else None
    results = vf.run_evidence(plan, docs, cfg, run_dir / "sandbox-check", only=only, echo=print)
    failed = [r for r in results.values() if not r["passed"]]
    enabled = color_enabled()
    for r in failed:
        print("\n" + style(f"----- {r['id']} FAILED (exit {r['exit_code']}{', timed out' if r['timed_out'] else ''}"
                           f"{', output regex not matched' if r.get('regex_ok') is False else ''}) -----",
                           "error", enabled=enabled))
        print(r["output_tail"][-2500:])
    print("\n" + style(f"{len(results) - len(failed)}/{len(results)} evidence checks pass",
                       "error" if failed else "success", enabled=enabled))
    return 0 if not failed else 1


def cmd_reproduce(args, cfg, home) -> int:
    _, docs, _ = _run_ctx(args, home)
    return pk.main(["--dir", str(docs.dir), *(["--no-evidence"] if args.no_evidence else [])])


# ---------------------------------------------------------------------- knowledge + skills

def cmd_librarian(args, cfg, home) -> int:
    f = Factory.load(cfg, home, _resolve_run(home, args.run_id))
    try:
        f.librarian()
    finally:
        f.close()
    return 0


def cmd_skills(args, cfg, home) -> int:
    ledger = skills.Ledger(home / "skills.db")
    try:
        cat = skills.catalog(home)
        skills.ensure_meta(cat)
        scfg = cfg["skills"]
        if args.action == "list":
            for n, i in sorted(cat.items()):
                print(f"{n:34} {i.origin:10} {i.meta.get('status', '-'):10} v{i.meta.get('version', '-')}  "
                      f"{i.description[:80]}")
        elif args.action == "scan":
            print(skills.scan_sessions(ledger, full=args.full))
        elif args.action == "grade":
            grades = skills.grade_all(ledger, cat, scfg)
            skills.print_grades(grades)
            print(f"\nreport: {skills.write_report(home / 'vault', grades)}")
        elif args.action == "eval":
            names = args.names or skills.needs_eval(ledger, cat)
            print(json.dumps(skills.run_evals(CopilotRunner(cfg, home), ledger, cat, home, names), indent=2))
        elif args.action == "curate":
            grades = skills.grade_all(ledger, cat, scfg)
            actions = skills.curate(CopilotRunner(cfg, home), ledger, cat, grades, home, cfg, home / "curation")
            print(json.dumps(actions, indent=2) if actions else "nothing to curate")
    finally:
        ledger.close()
    return 0


# ---------------------------------------------------------------------- setup

def cmd_doctor(args, cfg, home) -> int:
    ok = True

    def check(name: str, good: bool, detail: str, required: bool = True) -> None:
        nonlocal ok
        ok &= good or not required
        role: Role = "success" if good else ("error" if required else "warning")
        print(style(f"[{'ok' if good else ('!!' if required else '--')}] {name:14} {detail}",
                    role, enabled=color_enabled()))

    def version(argv: list[str], timeout: float = 60) -> tuple[bool, str]:
        res = pk.run(argv, Path.cwd(), timeout=timeout)
        return res["code"] == 0, (res["out"].strip().splitlines() or ["?"])[0][:120]

    argv, _ = CopilotRunner(cfg, home).base_command()
    found = shutil.which(argv[0]) or Path(argv[0]).exists()
    check("copilot", *(version([*argv, "--version"]) if found else (False, f"{argv[0]} not found")))
    check("git", *version(["git", "--version"]))
    gh = shutil.which(cfg["github"]["command"])
    check("gh", *(version([gh, "auth", "status"]) if gh else (False, "gh not found (needed only to publish/watch PRs)")))
    check("python", sys.version_info >= (3, 10), sys.version.split()[0])
    lean = pk.find_tool("lean", cfg["lean"]["lean"])
    check("lean", *(version([lean, "--version"], 300) if lean else (
        False, "lean not found: install elan (https://github.com/leanprover/elan) and set env.ELAN_HOME in "
               "factory.local.json")))
    agents = sorted(p.name.replace(".agent.md", "") for p in (FACTORY_ROOT / ".github" / "agents").glob("*.agent.md"))
    check("agents", len(agents) >= 5, ", ".join(agents))
    cat = skills.catalog(home)
    check("skills", bool(cat), f"{len(cat)} available ({sum(1 for i in cat.values() if i.origin == 'seed')} seed)")
    check("home", os.access(home, os.W_OK), str(home))
    check("integration", (copilot_home() / "skills" / "software-factory" / "SKILL.md").exists(),
          "software-factory skill for interactive Copilot (optional: sf install-skill)", required=False)
    return 0 if ok else 1


def cmd_config(args, cfg, home) -> int:
    print(json.dumps({**cfg, "_home": str(home)}, indent=2))
    return 0


def cmd_install_skill(args, cfg, home) -> int:
    dest = Path(args.dest) if args.dest else copilot_home() / "skills" / "software-factory"
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(FACTORY_ROOT / "integration" / "skills" / "software-factory", dest)
    skill = dest / "SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8").replace("{{SF}}", sf_command()), encoding="utf-8")
    print(f"installed {dest}")
    return 0


def cmd_clean(args, cfg, home) -> int:
    run_id = _resolve_run(home, args.run_id)
    state = read_json(home / "runs" / run_id / "state.json")
    Git(Path(state["repo"])).worktree_remove(Path(state["worktree"]))
    print(f"removed worktree {state['worktree']} (run records kept in {home / 'runs' / run_id})")
    return 0


# ---------------------------------------------------------------------- parser

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sf", description="Software factory on GitHub Copilot CLI: task -> design -> "
                                "Lean-verified plan -> code/validate loop -> PR with proofs -> watch -> knowledge")
    sub = p.add_subparsers(dest="cmd", required=True)

    def cmd(name: str, func, help: str, run_id: str | None = None):
        sp = sub.add_parser(name, help=help)
        sp.add_argument("--set", action="append", metavar="KEY=JSON", help="config override, e.g. loop.max_replans=1")
        if run_id == "positional":
            sp.add_argument("run_id", nargs="?", help="run id, unique part of it, or 'latest'")
        elif run_id == "required":
            sp.add_argument("run_id", help="run id or unique part of it")
        elif run_id == "option":
            sp.add_argument("--run-id", help="defaults to $FACTORY_RUN_ID or the latest run")
        sp.set_defaults(func=func)
        return sp

    sp = cmd("run", cmd_run, "start a new run")
    sp.add_argument("text", nargs="?", help="task text")
    sp.add_argument("--task", help="task text")
    sp.add_argument("--task-file", help="task from a .txt/.md file")
    sp.add_argument("--pr", help="task from a GitHub PR (number or URL): address its description and comments")
    sp.add_argument("--issue", help="task from a GitHub issue (number or URL)")
    sp.add_argument("--repo", default=".", help="target repository (default: current directory)")
    sp.add_argument("--no-publish", action="store_true", help="do not push or open a PR")
    sp.add_argument("--no-watch", action="store_true", help="do not watch the PR for comments")
    sp.add_argument("--draft", action="store_true", help="open the PR as a draft")
    sp.add_argument("--base", help="PR base branch")
    sp.add_argument("--max-iterations", type=int, help="code/validate iterations per plan")
    sp.add_argument("--max-replans", type=int, help="times to go back to design")
    sp.add_argument("--model", help="Copilot model for all phases")
    cmd("resume", cmd_resume, "continue an interrupted run", "positional").add_argument("--no-watch", action="store_true")
    cmd("watch", cmd_watch, "watch a run's PR for review comments", "positional")
    cmd("status", cmd_status, "list runs or show one", "positional").add_argument("--json", action="store_true")
    cmd("plan-check", cmd_plan_check, "(agents) Lean + plan rules check of the verification plan", "option"
        ).add_argument("--baseline", action="store_true", help="also preview the baseline on the working tree")
    cmd("evidence", cmd_evidence, "(agents) run evidence checks on the working tree", "option"
        ).add_argument("--only", help="comma-separated evidence ids")
    cmd("reproduce", cmd_reproduce, "re-check a run's lock, Lean proof and evidence", "option").add_argument(
        "--no-evidence", action="store_true")
    cmd("librarian", cmd_librarian, "redo a run's wrapup: Lessons.md and skills from its retrospectives", "positional")
    sp = cmd("skills", cmd_skills, "skill tracking, grading, evals and curation")
    sp.add_argument("action", choices=["list", "scan", "grade", "eval", "curate"])
    sp.add_argument("names", nargs="*", help="skills to evaluate (default: those with no eval for their version)")
    sp.add_argument("--full", action="store_true", help="rescan every session (scan)")
    cmd("doctor", cmd_doctor, "check tools and configuration")
    cmd("config", cmd_config, "print the merged configuration")
    cmd("install-skill", cmd_install_skill, "install the software-factory skill for interactive Copilot"
        ).add_argument("--dest")
    cmd("clean", cmd_clean, "remove a run's worktree (records stay)", "required")
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    repo = Path(getattr(args, "repo", None) or ".").resolve()
    cfg = load_config(repo if (repo / ".factory.json").exists() else None, _overrides(args))
    apply_env(cfg)
    home = factory_home(cfg)
    try:
        return int(args.func(args, cfg, home) or 0)
    except FactoryError as exc:
        log(f"error: {exc}", level="error")
        return 2
