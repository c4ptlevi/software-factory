"""Command line: `sf <command>` (see README)."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from . import intake, skills
from . import proofkit as pk
from . import verification as vf
from .config import FACTORY_ROOT, apply_env, copilot_home, factory_home, get, load_config
from .copilot import CopilotRunner
from .git import Git
from .github import GitHub
from .orchestrator import Factory, FactoryError, sf_command, summarize
from .util import log, python_exe, read_json, run_cmd


# ---------------------------------------------------------------------- helpers

def _overrides(args: argparse.Namespace) -> dict:
    o: dict = {}

    def put(dotted: str, value) -> None:
        node = o
        parts = dotted.split(".")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = value

    for name, key in (("max_iterations", "loop.max_code_iterations"), ("max_replans", "loop.max_replans"),
                      ("model", "copilot.model"), ("base", "publish.base")):
        if getattr(args, name, None) is not None:
            put(key, getattr(args, name))
    if getattr(args, "draft", False):
        put("publish.draft", True)
    for item in getattr(args, "set", None) or []:
        key, _, raw = item.partition("=")
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            value = raw
        put(key.strip(), value)
    return o


def _resolve_run(home: Path, run_id: str | None) -> str:
    runs = sorted((home / "runs").glob("*/state.json"), key=lambda p: p.parent.name)
    names = [p.parent.name for p in runs]
    if not names:
        raise FactoryError("no runs yet")
    if not run_id or run_id == "latest":
        return names[-1]
    if run_id in names:
        return run_id
    hits = [n for n in names if n.startswith(run_id) or run_id in n]
    if len(hits) == 1:
        return hits[0]
    raise FactoryError(f"run '{run_id}' not found" if not hits else f"ambiguous run id: {', '.join(hits)}")


def _run_ctx(args, home: Path) -> tuple[str, dict, vf.Docs, Path]:
    run_id = _resolve_run(home, getattr(args, "run_id", None) or os.environ.get("FACTORY_RUN_ID"))
    state = read_json(home / "runs" / run_id / "state.json")
    return run_id, state, vf.Docs(Path(state["worktree"]), run_id), home / "runs" / run_id


def _finish(f: Factory) -> int:
    try:
        f.run()
    except KeyboardInterrupt:
        f.save()
        log(f"interrupted; continue with: sf resume {f.run_id}")
        return 130
    finally:
        f.close()
    print(summarize(f.state))
    return 0 if f.state["status"] in ("validated", "published", "done") else 1


# ---------------------------------------------------------------------- commands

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
        task = intake.from_pr(gh, args.pr, get(cfg, "watch", {})) if args.pr else intake.from_issue(gh, args.issue)
    f = Factory.create(cfg, home, task, repo, publish=not args.no_publish, watch=not args.no_watch)
    return _finish(f)


def cmd_resume(args, cfg, home) -> int:
    f = Factory.load(cfg, home, _resolve_run(home, args.run_id))
    if args.no_watch:
        f.state["options"]["watch"] = False
        if f.state["stage"] == "watch":
            f.state["stage"] = f.next_stage("watch")
    if f.state["stage"] == "done":
        log("run already finished")
        print(summarize(f.state))
        return 0
    return _finish(f)


def cmd_watch(args, cfg, home) -> int:
    f = Factory.load(cfg, home, _resolve_run(home, args.run_id))
    if not (f.state.get("pr") or {}).get("number"):
        raise FactoryError("this run has no PR to watch")
    f.state["options"]["watch"] = True
    f.state["stage"] = "watch"
    f.state.get("watch", {}).pop("started", None)
    return _finish(f)


def cmd_status(args, cfg, home) -> int:
    if args.run_id:
        run_id = _resolve_run(home, args.run_id)
        state = read_json(home / "runs" / run_id / "state.json")
        if args.json:
            print(json.dumps(state, indent=2))
        else:
            print(summarize(state))
            for a in state.get("attempts", []):
                print(f"  {a['phase']:9} {a['attempt']:10} {a['session_id'][:8]} "
                      f"{'ok' if a.get('success') else 'FAIL' if a.get('success') is False else '-':4} "
                      f"{a.get('duration', 0):>7}s skills={','.join(a.get('skills') or []) or '-'}")
            for e in state.get("maintenance_errors") or []:
                print(f"  ! {e['error']}")
            print(f"  run dir:  {home / 'runs' / run_id}\n  worktree: {state['worktree']}")
        return 0
    for p in sorted((home / "runs").glob("*/state.json")):
        state = read_json(p)
        if state:
            print(summarize(state))
    return 0


def cmd_plan_check(args, cfg, home) -> int:
    run_id, state, docs, run_dir = _run_ctx(args, home)
    cfg = load_config(docs.worktree, _overrides(args))
    pc = vf.check_plan(docs, cfg, run_dir / "lean")
    print(vf.format_plan_check(pc))
    code = 0 if pc.ok else 1
    if args.baseline and pc.ok:
        design, plan = vf.load(docs)
        results = vf.run_evidence(plan, docs, cfg, run_dir / "sandbox-check", run_dir / "logs" / "plan-check-baseline",
                                  echo=print, working=True)
        guards = set(state.get("validated_evidence") or []) if state.get("revision") else set()
        _b, errors, warnings, falsified = vf.evaluate_baseline(
            design, plan, results, bool(get(cfg, "validation.require_non_vacuous", True)), guards)
        print("\n# Baseline preview (working tree, before implementation)")
        for line in [f"ERROR: {e}" for e in errors] + [f"warning: {w}" for w in warnings]:
            print(line)
        if falsified:
            print(f"FALSIFIED assumptions: {', '.join(falsified)}")
        print("baseline OK" if not errors else "baseline NOT OK")
        code = 0 if not errors else 1
    return code


def cmd_evidence(args, cfg, home) -> int:
    run_id, state, docs, run_dir = _run_ctx(args, home)
    cfg = load_config(docs.worktree, _overrides(args))
    _design, plan = vf.load(docs)
    only = [x.strip() for x in args.only.split(",")] if args.only else None
    results = vf.run_evidence(plan, docs, cfg, run_dir / "sandbox-check", run_dir / "logs" / "evidence-check",
                              only=only, echo=print, working=not args.head)
    failed = [r for r in results.values() if not r["passed"]]
    for r in failed:
        print(f"\n----- {r['id']} FAILED (exit {r['exit_code']}{', timed out' if r['timed_out'] else ''}"
              f"{', output regex not matched' if r.get('regex_ok') is False else ''}) -----")
        print(r["output_tail"][-2500:])
    print(f"\n{len(results) - len(failed)}/{len(results)} evidence checks pass")
    return 0 if not failed else 1


def cmd_reproduce(args, cfg, home) -> int:
    run_id, state, docs, run_dir = _run_ctx(args, home)
    script = docs.path(vf.REPRODUCE)
    if not script.exists():
        raise FactoryError(f"{script} does not exist yet (written at publish)")
    extra = ["--no-evidence"] if args.no_evidence else []
    res = run_cmd([python_exe(), str(script), *extra], cwd=docs.worktree)
    print(res.out + res.err)
    return res.code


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
        if args.action == "list":
            pending = skills.pending_proposals(home)
            for n, i in sorted(cat.items()):
                meta = i.meta or {}
                flag = "  [proposal pending]" if n in pending else ""
                print(f"{n:34} {i.origin:10} {meta.get('status', '-'):10} v{meta.get('version', '-')}  "
                      f"{i.description[:80]}{flag}")
        elif args.action == "apply":
            if not args.names:
                pending = skills.pending_proposals(home)
                for n, rec in sorted(pending.items()):
                    print(f"{n}: {skills.proposals_dir(home) / n}  absorbs={','.join(rec.get('absorbs', [])) or '-'}")
                print("nothing pending" if not pending else "review a proposal, then: sf skills apply NAME")
            for name in args.names:
                try:
                    rec = skills.apply_proposal(home, cat, name)
                except ValueError as exc:
                    log(f"error: {exc}")
                    return 2
                print(f"applied the curator's proposal to {rec['applied_to']} (previous version: "
                      f"{rec['previous_version']}); review with git diff before committing")
        elif args.action == "scan":
            print(skills.scan_sessions(ledger, full=args.full))
        elif args.action == "grade":
            grades = skills.grade_all(ledger, cat, get(cfg, "skills", {}))
            for g in grades:
                ledger.record_grade(g)
            skills.print_grades(grades)
            print(f"\nreport: {skills.write_skill_notes(home / 'vault', grades)}")
        elif args.action == "eval":
            variants = skills.eval_variants(cfg, args.ab)
            results = skills.run_evals(CopilotRunner(cfg, home), ledger, cat, home, args.names or None, variants, cfg)
            print(json.dumps(results, indent=2))
        elif args.action == "curate":
            grades = skills.grade_all(ledger, cat, get(cfg, "skills", {}))
            work = home / "curation"
            work.mkdir(parents=True, exist_ok=True)
            actions = skills.curate(CopilotRunner(cfg, home), ledger, cat, grades, home, cfg, args.apply, work)
            print(json.dumps(actions, indent=2) if actions else "nothing to curate")
            if actions and not args.apply:
                print("(dry run: pass --apply to carry these out)")
    finally:
        ledger.close()
    return 0


def cmd_doctor(args, cfg, home) -> int:
    ok = True

    def check(name: str, good: bool, detail: str, required: bool = True) -> None:
        nonlocal ok
        ok &= good or not required
        print(f"[{'ok' if good else ('!!' if required else '--')}] {name:14} {detail}")

    runner = CopilotRunner(cfg, home)
    argv, _ = runner.base_command()
    res = run_cmd([*argv, "--version"], timeout=60) if shutil.which(argv[0]) or Path(argv[0]).exists() else None
    check("copilot", bool(res and res.ok), (res.out.strip().splitlines() or ["?"])[0] if res else f"{argv[0]} not found")
    res = run_cmd(["git", "--version"])
    check("git", res.ok, res.out.strip())
    gh_cmd = shutil.which(get(cfg, "github.command", "gh"))
    if gh_cmd:
        res = run_cmd([gh_cmd, "auth", "status"])
        check("gh", res.ok, "authenticated" if res.ok else (res.err or res.out).strip()[:120])
    else:
        check("gh", False, "gh not found (needed only to publish/watch PRs)")
    check("python", sys.version_info >= (3, 10), sys.version.split()[0])
    lean = pk.find_tool("lean", get(cfg, "lean.lean"))
    if lean:
        res = run_cmd([lean, "--version"], timeout=300)
        check("lean", res.ok, res.out.strip()[:100])
    else:
        check("lean", False, "lean not found: install elan (https://github.com/leanprover/elan) and set env.ELAN_HOME "
                             "in factory.local.json")
    agents = sorted(p.name for p in (FACTORY_ROOT / ".github" / "agents").glob("*.agent.md"))
    check("agents", len(agents) >= 5, ", ".join(a.replace(".agent.md", "") for a in agents))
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
    src = FACTORY_ROOT / "integration" / "skills" / "software-factory"
    dest = Path(args.dest) if args.dest else copilot_home() / "skills" / "software-factory"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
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

    def common(sp, run_id: bool = False, optional_id: bool = False):
        sp.add_argument("--set", action="append", metavar="KEY=JSON", help="config override, e.g. loop.max_replans=1")
        if run_id:
            sp.add_argument("run_id", nargs="?" if optional_id else None, help="run id, unique part of it, or 'latest'")
        return sp

    sp = common(sub.add_parser("run", help="start a new run"))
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
    sp.set_defaults(func=cmd_run)

    sp = common(sub.add_parser("resume", help="continue an interrupted run"), True, True)
    sp.add_argument("--no-watch", action="store_true")
    sp.set_defaults(func=cmd_resume)
    common(sub.add_parser("watch", help="watch a run's PR for review comments"), True, True).set_defaults(func=cmd_watch)
    sp = common(sub.add_parser("status", help="list runs or show one"), True, True)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_status)

    sp = common(sub.add_parser("plan-check", help="(agents) Lean + traceability check of the verification plan"))
    sp.add_argument("--run-id", help="defaults to $FACTORY_RUN_ID or the latest run")
    sp.add_argument("--baseline", action="store_true", help="also preview the baseline on the working tree")
    sp.set_defaults(func=cmd_plan_check)
    sp = common(sub.add_parser("evidence", help="(agents) run evidence checks on the working tree"))
    sp.add_argument("--run-id")
    sp.add_argument("--only", help="comma-separated evidence ids")
    sp.add_argument("--head", action="store_true", help="sandbox checks use committed HEAD instead of the working tree")
    sp.set_defaults(func=cmd_evidence)
    sp = common(sub.add_parser("reproduce", help="run the PR's reproduce_proof.py"))
    sp.add_argument("--run-id")
    sp.add_argument("--no-evidence", action="store_true")
    sp.set_defaults(func=cmd_reproduce)

    common(sub.add_parser("librarian", help="(re)build vault notes and skills from a run's memories"), True, True
           ).set_defaults(func=cmd_librarian)
    sp = common(sub.add_parser("skills", help="skill tracking, grading, evals and curation"))
    sp.add_argument("action", choices=["list", "scan", "grade", "eval", "curate", "apply"])
    sp.add_argument("names", nargs="*", help="skills to evaluate (eval) or proposals to apply (apply)")
    sp.add_argument("--full", action="store_true", help="rescan every session (scan)")
    sp.add_argument("--ab", action="store_true", help="eval: also run each case without the skill (A/B baseline)")
    sp.add_argument("--apply", action="store_true", help="apply curation actions (curate)")
    sp.set_defaults(func=cmd_skills)

    common(sub.add_parser("doctor", help="check tools and configuration")).set_defaults(func=cmd_doctor)
    common(sub.add_parser("config", help="print the merged configuration")).set_defaults(func=cmd_config)
    sp = common(sub.add_parser("install-skill", help="install the software-factory skill for interactive Copilot"))
    sp.add_argument("--dest")
    sp.set_defaults(func=cmd_install_skill)
    common(sub.add_parser("clean", help="remove a run's worktree (records stay)"), True).set_defaults(func=cmd_clean)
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
        log(f"error: {exc}")
        return 2
