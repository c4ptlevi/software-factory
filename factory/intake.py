"""Task intake: free-text prompt, a .txt/.md document, a GitHub PR (its comments) or an issue."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .github import MARKER, GitHub
from .util import first_line, read_text


@dataclass
class Task:
    title: str
    body: str
    source: dict
    pr: dict | None = None
    feedback_ids: list[str] = field(default_factory=list)


def feedback_key(c: dict) -> str:
    return f"{c['kind']}:{c['id']}"


def is_allowed(c: dict, wcfg: dict, me: str, pr_author: str) -> bool:
    """Feedback the factory acts on: not its own posts, no bots unless enabled; me, the PR author or a trusted role."""
    trusted = {me, pr_author if wcfg["allow_pr_author"] else me}
    return (MARKER not in c["body"] and (c["author_type"] != "Bot" or wcfg["respond_to_bots"])
            and (c["author"] in trusted or c["association"] in wcfg["allowed_associations"]))


def format_feedback(items: list[dict]) -> str:
    out = []
    for c in items:
        where = f" on `{c['path']}` line {c.get('line')}" if c.get("path") else ""
        head = f"### [{c['kind']} #{c['id']}] @{c['author']}{where}"
        hunk = f"\n```diff\n{c['diff_hunk']}\n```" if c.get("diff_hunk") else ""
        out.append(f"{head}{hunk}\n\n{c['body'].strip()}\n")
    return "\n".join(out)


def from_text(text: str) -> Task:
    return Task(first_line(text), text.strip(), {"type": "prompt"})


def from_file(path: str) -> Task:
    p = Path(path).resolve()
    text = read_text(p)
    if text is None:
        raise FileNotFoundError(path)
    return Task(first_line(text), text.strip(), {"type": "file", "path": str(p)})


def pr_info(gh: GitHub, slug: str, number: int) -> dict:
    pr = gh.pr(slug, number)
    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name") or slug
    # The factory's PR stacks on this one: on its head branch, or on its base when the head lives in a fork.
    return {"slug": slug, "number": number, "url": pr.get("html_url"), "title": pr.get("title", ""),
            "body": pr.get("body") or "", "author": (pr.get("user") or {}).get("login", ""),
            "stack_base": pr["head"]["ref"] if head_repo == slug else pr["base"]["ref"]}


def from_pr(gh: GitHub, ref: str, wcfg: dict) -> Task:
    slug, number = gh.parse_ref(ref, "pull")
    info = pr_info(gh, slug, number)
    me = gh.current_user()
    everything = gh.pr_feedback(slug, number)
    feedback = [c for c in everything if is_allowed(c, wcfg, me, info["author"])]
    parts = [f"# Address feedback on PR #{number}: {info['title']}", "", f"PR: {info['url']}", "",
             "## PR description", "", info["body"].strip() or "_(empty)_", ""]
    if feedback:
        parts += ["## Review feedback to address", "", format_feedback(feedback)]
    else:
        parts += ["_No review comments yet: treat the PR description as the task._"]
    return Task(f"PR #{number}: {info['title']}"[:72], "\n".join(parts),
                {"type": "pr", "ref": ref, "url": info["url"], "slug": slug, "number": number},
                pr=info, feedback_ids=[feedback_key(c) for c in everything])


def from_issue(gh: GitHub, ref: str) -> Task:
    slug, number = gh.parse_ref(ref, "issue")
    issue: Any = gh.issue(slug, number)
    comments = gh.api_list(f"repos/{slug}/issues/{number}/comments")
    parts = [f"# {issue.get('title')}", "", f"Issue: {issue.get('html_url')}", "", issue.get("body") or ""]
    for c in comments:
        parts += ["", f"### @{(c.get('user') or {}).get('login')}", c.get("body") or ""]
    return Task(issue.get("title", f"issue {number}")[:72], "\n".join(parts),
                {"type": "issue", "ref": ref, "url": issue.get("html_url"), "number": number, "slug": slug})


def render_task_md(task: Task) -> str:
    src = task.source
    origin = src.get("url") or src.get("path") or src.get("type")
    return f"<!-- source: {src.get('type')} {origin} -->\n\n{task.body.strip()}\n"
