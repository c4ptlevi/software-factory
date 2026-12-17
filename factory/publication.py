"""Repository-specific publication rules. Interpret data only, never agent-supplied code."""
from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from . import ui
from .guardrails import GuardrailContext, _load_plan, _sha256, _worktree_fp, pr_guidance, pr_publication, resolution_gap
from .util import read_json, write_json, write_text
from .vcs import GitHub, Task


class PublicationHeld(RuntimeError):
    """An expected publication gate stopped the run, not an engine failure."""

    def __init__(self, *reasons: str, pushed: bool = False):
        self.reasons = reasons
        self.pushed = pushed
        super().__init__("; ".join(reasons))


def validate_rules(ctx: GuardrailContext, plan: dict) -> list[str]:
    """Require source-backed rules or an explicit disposition for each discovered guide."""
    rules = plan.get("publication")
    if not isinstance(rules, list):
        return ["Missing publication rules; rerun acceptance."]
    templates, guides = pr_guidance(ctx.repo_dir)
    required = set(guides + templates)
    checks = {c["id"] for c in plan["checks"] if c.get("guard") or c.get("goal")}
    errors, sources = [], {}
    for i, rule in enumerate(rules):
        if not isinstance(rule, dict) or not all(isinstance(rule.get(k), str) and rule[k].strip()
                                                for k in ("source", "quote", "kind", "value")):
            errors.append(f"publication[{i}] needs source, quote, kind and value strings")
            continue
        source, quote, kind, value = (rule[k] for k in ("source", "quote", "kind", "value"))
        if source not in sources:
            path = PurePosixPath(source)
            if path.is_absolute() or ".." in path.parts or "\\" in source or ":" in source:
                errors.append(f"Invalid publication source: {source}")
                continue
            sources[source] = ctx.git._run("show", f"{ctx.base_sha}:{source}", check=False)
        if " ".join(quote.split()) not in " ".join(sources[source].split()):
            errors.append(f"Publication quote not found at base: {source}")
        required.discard(source)
        if kind not in {"title_prefix", "title_max", "body_contains", "body_excludes", "checked",
                        "base", "branch", "changed", "check", "template", "fork_ci",
                        "no_draft", "fork", "issue", "hold", "not_applicable"}:
            errors.append(f"Unsupported publication rule: {kind}")
        elif kind == "title_max" and not (value.isascii() and value.isdigit() and 0 < len(value) <= 6 and int(value)):
            errors.append("title_max needs a positive length")
        elif kind == "check" and value not in checks:
            errors.append(f"Required check must be a planned goal or guard: {value}")
        elif kind == "template" and value not in templates:
            errors.append(f"Unknown PR template: {value}")
    if required:
        errors.append("Missing publication rules for " + ", ".join(sorted(required)))
    if templates and not any(isinstance(r, dict) and r.get("kind") == "template" for r in rules):
        errors.append("No PR template selected in acceptance.")
    return errors


def check_publication(ctx: GuardrailContext, state: dict, task: Task, gh: GitHub, origin: str | None,
                      body: str, draft: bool, run_dir: Path) -> tuple[str, list[str]]:
    """Validate the exact commit and outgoing PR fields before any remote write."""
    existing, base, branch = state.get("pr"), state["base"], state["branch"]
    plan = _load_plan(ctx)
    if state["ctl"]["verified"]:
        ui.check_line("Verification", "pass", tier="publish")
    title, hold = pr_publication(ctx.repo_dir, verified=state["ctl"]["verified"], draft=draft and not existing)
    if hold:
        raise PublicationHeld(hold)
    ui.check_line("Repository submission policy", "pass", tier="publish")
    if not state["ctl"]["verified"] or "publication_rules" not in state or state["publication_rules"] != plan.get("publication"):
        raise PublicationHeld("Unverified revision or changed acceptance rules.")
    if ctx.git.changed_files():
        raise PublicationHeld("Uncommitted changes after checkpoint.")
    ui.check_line("Verified checkpoint and acceptance rules", "pass", tier="publish")
    if existing:
        live = gh.pr_view(state["repo"], existing["number"])
        actual_title = title or live["title"]
        base, draft = live["baseRefName"], live["isDraft"]
        if live["state"] != "OPEN" or live["headRefName"] != branch:
            raise PublicationHeld("Existing PR closed or head branch changed.")
    else:
        actual_title = title or task.title
    write_text(run_dir / "pr_title.txt", actual_title)
    errors, workflows = preflight(
        ctx, title=actual_title, body=body, base=base, branch=branch, draft=draft,
        fork=bool(origin and origin.lower() != state["repo"].lower()), issue=task.issue_number,
        creating=not existing,
    )
    write_json(run_dir / "publication.json", {"rules": plan.get("publication"), "errors": errors,
                                              "required_workflows": workflows})
    if errors:
        raise PublicationHeld(*errors)
    ui.check_line("PR content and verification evidence", "pass", tier="publish")
    return title if existing else actual_title, workflows


def preflight(ctx: GuardrailContext, *, title: str, body: str, base: str, branch: str, draft: bool,
              fork: bool, issue: int | None, creating: bool) -> tuple[list[str], list[str]]:
    """Check the final payload locally; defer only exact-commit fork checks until after push."""
    plan = _load_plan(ctx)
    lock = read_json(ctx.repo_dir / ".factory/state/frozen.json", {}) or {}
    path = ctx.cfg["guardrails"]["plan_valid"]["plan_path"]
    if not (ctx.repo_dir / path).is_file() or lock.get(path) != _sha256(ctx.repo_dir / path):
        return ["Missing or modified frozen acceptance plan."], []
    if errors := validate_rules(ctx, plan):
        return errors, []
    evidence = read_json(ctx.repo_dir / ctx.cfg["guardrails"]["commands"]["evidence_path"], {}) or {}
    if not evidence.get("passed") or evidence.get("tree") != _worktree_fp(ctx):
        return ["Missing, failed or stale verification evidence for this tree."], []
    rows = {r["id"]: r for r in evidence["checks"]}
    review = read_json(ctx.repo_dir / ".factory/review.json", {}) or {}
    if issue and (gap := resolution_gap(plan, evidence, review)):
        errors.append(gap)
    pr = review.get("pr") or {}
    if pr.get("standards_checked") is not True:
        errors.append("Review has not checked the publication rules.")
    changed = ctx.git.changed_files(ctx.base_sha)
    checks = {c["id"]: c for c in plan["checks"]}
    workflows = []
    for rule in plan["publication"]:
        kind, value = rule["kind"], rule["value"]
        row = rows.get(value, {})
        if kind == "fork_ci" and creating:
            workflows.append(value)
        passed = {
            "title_prefix": lambda: title.startswith(value),
            "title_max": lambda: len(title) <= int(value),
            "body_contains": lambda: value in body,
            "body_excludes": lambda: value not in body,
            "checked": lambda: any(line.strip().lower() in (f"- [x] {value.lower()}", f"* [x] {value.lower()}")
                                   for line in body.splitlines()),
            "base": lambda: base == value,
            "branch": lambda: fnmatchcase(branch, value),
            "changed": lambda: any(fnmatchcase(p, value) and (ctx.repo_dir / p).is_file() for p in changed),
            "check": lambda: row.get("passed") is True and not row.get("skipped") and not row.get("timed_out")
                             and row.get("cmd") == checks[value]["cmd"],
            "template": lambda: pr.get("template") == value,
            "fork_ci": lambda: not creating or fork,
            "fork": lambda: fork,
            "no_draft": lambda: not draft,
            "issue": lambda: bool(issue and f"#{issue}" in body),
            "hold": lambda: False,
            "not_applicable": lambda: True,
        }[kind]()
        if not passed:
            errors.append(f"{rule['source']}: {kind} ({value})")
    return errors, workflows
