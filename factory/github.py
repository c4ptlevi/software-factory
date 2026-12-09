"""GitHub access through `gh api` (works with old gh versions; no extra dependencies)."""
from __future__ import annotations

import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .config import get
from .util import run_cmd

MARKER = "<!-- software-factory -->"
PR_URL = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)")
ISSUE_URL = re.compile(r"github\.com/([^/]+/[^/]+)/issues/(\d+)")


class GitHubError(RuntimeError):
    pass


class GitHub:
    def __init__(self, cfg: dict, cwd: Path, tmp_dir: Path | None = None):
        cmd = get(cfg, "github.command", "gh")
        self.argv = list(cmd) if isinstance(cmd, list) else [cmd]
        self.argv[0] = shutil.which(self.argv[0]) or self.argv[0]
        self.cwd = cwd
        self.tmp_dir = tmp_dir or cwd

    def _gh(self, *args: str, input_text: str | None = None) -> str:
        res = run_cmd([*self.argv, *args], cwd=self.cwd, input_text=input_text)
        if res.code != 0:
            raise GitHubError(f"gh {' '.join(args[:3])} failed: {res.err.strip() or res.out.strip()}")
        return res.out

    def api(self, path: str, method: str = "GET", fields: dict[str, Any] | None = None) -> Any:
        """Call the REST API. String field values that are long or multi-line are sent via a temp file."""
        args = ["api", path, "-X", method]
        temp_files: list[Path] = []
        try:
            for key, value in (fields or {}).items():
                if isinstance(value, bool):
                    args += ["-F", f"{key}={'true' if value else 'false'}"]
                elif isinstance(value, (int, float)):
                    args += ["-F", f"{key}={value}"]
                elif len(str(value)) < 200 and "\n" not in str(value):
                    args += ["-f", f"{key}={value}"]
                else:
                    Path(self.tmp_dir).mkdir(parents=True, exist_ok=True)
                    fd, name = tempfile.mkstemp(prefix="factory-gh-", suffix=".txt", dir=str(self.tmp_dir))
                    with open(fd, "w", encoding="utf-8") as fh:
                        fh.write(str(value))
                    temp_files.append(Path(name))
                    args += ["-F", f"{key}=@{name}"]
            out = self._gh(*args)
        finally:
            for p in temp_files:
                p.unlink(missing_ok=True)
        out = out.strip()
        return json.loads(out) if out else None

    def api_list(self, path: str, per_page: int = 100, max_pages: int = 20) -> list[dict]:
        items: list[dict] = []
        sep = "&" if "?" in path else "?"
        for page in range(1, max_pages + 1):
            batch = self.api(f"{path}{sep}per_page={per_page}&page={page}") or []
            items.extend(batch)
            if len(batch) < per_page:
                break
        return items

    # ------------------------------------------------------------- helpers
    def repo_slug(self) -> str:
        data = json.loads(self._gh("repo", "view", "--json", "nameWithOwner"))
        return data["nameWithOwner"]

    def current_user(self) -> str:
        return (self.api("user") or {}).get("login", "")

    def parse_ref(self, ref: str, kind: str = "pull") -> tuple[str, int]:
        pattern = PR_URL if kind == "pull" else ISSUE_URL
        m = pattern.search(ref)
        if m:
            return m.group(1), int(m.group(2))
        num = ref.lstrip("#")
        if not num.isdigit():
            raise GitHubError(f"not a {kind} reference: {ref}")
        return self.repo_slug(), int(num)

    def pr(self, slug: str, number: int) -> dict:
        return self.api(f"repos/{slug}/pulls/{number}")

    def issue(self, slug: str, number: int) -> dict:
        return self.api(f"repos/{slug}/issues/{number}")

    def pr_feedback(self, slug: str, number: int) -> list[dict]:
        """All human feedback on a PR, normalized: issue comments, inline review comments, review bodies."""
        out: list[dict] = []
        for c in self.api_list(f"repos/{slug}/issues/{number}/comments"):
            out.append(_norm(c, "issue_comment"))
        for c in self.api_list(f"repos/{slug}/pulls/{number}/comments"):
            item = _norm(c, "review_comment")
            item.update(path=c.get("path"), line=c.get("line") or c.get("original_line"),
                        diff_hunk=(c.get("diff_hunk") or "")[-800:], in_reply_to=c.get("in_reply_to_id"))
            out.append(item)
        for r in self.api_list(f"repos/{slug}/pulls/{number}/reviews"):
            if (r.get("body") or "").strip():
                item = _norm(r, "review")
                item["state"] = r.get("state")
                item["created_at"] = r.get("submitted_at") or item["created_at"]
                out.append(item)
        out.sort(key=lambda c: c.get("created_at") or "")
        return out

    def create_pr(self, slug: str, head: str, base: str, title: str, body: str, draft: bool) -> dict:
        return self.api(f"repos/{slug}/pulls", "POST",
                        {"title": title, "head": head, "base": base, "body": body, "draft": draft})

    def update_pr(self, slug: str, number: int, body: str | None = None, title: str | None = None) -> dict:
        fields: dict[str, Any] = {}
        if body is not None:
            fields["body"] = body
        if title is not None:
            fields["title"] = title
        return self.api(f"repos/{slug}/pulls/{number}", "PATCH", fields)

    def add_labels(self, slug: str, number: int, labels: list[str]) -> None:
        for label in labels:
            self.api(f"repos/{slug}/issues/{number}/labels", "POST", {"labels[]": label})

    def comment(self, slug: str, number: int, body: str) -> dict:
        return self.api(f"repos/{slug}/issues/{number}/comments", "POST", {"body": _mark(body)})

    def reply_review_comment(self, slug: str, number: int, comment_id: int, body: str) -> dict:
        return self.api(f"repos/{slug}/pulls/{number}/comments/{comment_id}/replies", "POST", {"body": _mark(body)})


def _mark(body: str) -> str:
    return body if MARKER in body else f"{body}\n\n{MARKER}"


def _norm(c: dict, kind: str) -> dict:
    user = c.get("user") or {}
    return {
        "id": c.get("id"), "kind": kind, "author": user.get("login", ""),
        "author_type": user.get("type", "User"), "association": c.get("author_association", "NONE"),
        "body": c.get("body") or "", "created_at": c.get("created_at") or c.get("submitted_at") or "",
        "url": c.get("html_url"),
    }
