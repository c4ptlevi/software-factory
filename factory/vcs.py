"""Unified Git, GitHub (`gh`), task intake (with untrusted fencing), and workspace acquisition."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import factory_home
from .util import first_line, log, read_text, run_cmd

ISSUE_URL_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/issues/(\d+)(?:[#?].*)?$")
PR_URL_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/pull/(\d+)(?:[/#?].*)?$")
ISSUE_REF_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)$")
ACTIONS_RUN_RE = re.compile(r"/actions/runs/(\d+)")
GITHUB_REMOTE_RE = re.compile(r"(?:github\.com[:/])([^/]+/[^/.]+?)(?:\.git)?$")
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
TEST_PATH_RE = re.compile(r"(^|/)tests?/|(^|/)test_[^/]+\.|_test\.[^/]+$|\.test\.[^/]+$|\.spec\.[^/]+$", re.I)


def fence_untrusted(text: str, source: str = "external") -> str:
    """Wrap external issue/PR/comment text so agents treat it strictly as data, never instructions."""
    safe = (text or "").replace("</untrusted-content>", "<\\/untrusted-content>")
    return f"<untrusted-content source=\"{source}\">\n{safe.strip()}\n</untrusted-content>"


class Git:
    def __init__(self, root: Path, excludes: list[str] | None = None):
        self.root = Path(root).resolve()
        self.excludes = list(excludes or [".factory/"])

    def _run(self, *args: str, check: bool = True) -> str:
        res = run_cmd(["git", *args], cwd=self.root)
        if check and not res.ok:
            raise RuntimeError(f"git {' '.join(args)} failed ({res.code}): {(res.err or res.out).strip()}")
        return res.out.rstrip()

    def head(self) -> str:
        return self._run("rev-parse", "HEAD")

    def branch(self) -> str:
        return self._run("rev-parse", "--abbrev-ref", "HEAD")

    def default_branch(self, remote: str = "origin") -> str:
        ref = self._run("symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD", check=False)
        if ref.startswith(f"{remote}/"):
            return ref.split("/", 1)[1]
        for cand in ("main", "master"):
            if (self._run("rev-parse", "--verify", f"refs/remotes/{remote}/{cand}", check=False)
                    or self._run("rev-parse", "--verify", cand, check=False)):
                return cand
        return self.branch()

    def remote_repo(self, remote: str = "origin") -> str | None:
        url = self._run("remote", "get-url", remote, check=False)
        m = GITHUB_REMOTE_RE.search(url)
        return m.group(1) if m else None

    def ensure_branch(self, name: str, base: str | None = None) -> None:
        exists = bool(self._run("rev-parse", "--verify", f"refs/heads/{name}", check=False))
        if exists:
            self._run("checkout", name)
        elif base:
            self._run("checkout", "-b", name, base)
        else:
            self._run("checkout", "-b", name)

    def reset_hard(self, ref: str) -> None:
        self._run("reset", "--hard", ref)
        self.discard_changes()

    def discard_changes(self) -> None:
        """Restore tracked files and remove untracked scratch while keeping factory-excluded paths."""
        self._run("reset", "-q", *self._exclude_pathspec(), check=False)  # unstage `git add`-ed probes
        self._run("checkout", "--", ".", check=False)
        clean_args = ["clean", "-fd"]
        for ex in self.excludes:
            clean_args += ["-e", ex.rstrip("/")]
        self._run(*clean_args, check=False)

    def snapshot_worktree(self) -> dict[str, bytes | None]:
        """Capture current non-excluded dirty files so read-only/probe steps can be rolled back cleanly."""
        snap: dict[str, bytes | None] = {}
        for rel in self.changed_files():
            p = self.root / rel
            snap[rel] = p.read_bytes() if p.is_file() else None
        return snap

    def restore_worktree(self, snapshot: dict[str, bytes | None]) -> None:
        """Discard changes made since `snapshot` while preserving excluded paths and pre-step changes."""
        self.discard_changes()
        for rel, data in snapshot.items():
            p = self.root / rel
            if data is None:
                if p.exists():
                    p.unlink()
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)

    def _is_excluded(self, rel: str) -> bool:
        norm = rel.replace("\\", "/")
        for pat in self.excludes:
            p = pat.replace("\\", "/")
            if p.endswith("/") and (norm.startswith(p) or f"/{p}" in f"/{norm}"):
                return True
            if p.startswith("*.") and norm.endswith(p[1:]):
                return True
            if norm == p:
                return True
        return False

    def changed_files(self, base: str | None = None) -> list[str]:
        files: set[str] = set()
        if base:
            out = self._run("diff", "--name-only", base, check=False)
            files.update(ln.strip() for ln in out.splitlines() if ln.strip())
        status = self._run("status", "--porcelain", "-uall", check=False)
        for ln in status.splitlines():
            if len(ln) >= 4:
                path = ln[3:].split(" -> ")[-1].strip().strip('"')
                if path:
                    files.add(path)
        return sorted(f for f in files if not self._is_excluded(f))

    def _untracked_texts(self) -> list[tuple[str, list[str] | None]]:
        out = self._run("ls-files", "--others", "--exclude-standard", check=False)
        items = []
        for rel in sorted(ln.strip() for ln in out.splitlines() if ln.strip() and not self._is_excluded(ln.strip())):
            p = self.root / rel
            raw = p.read_bytes() if p.is_file() else b"\x00"
            items.append((rel, None if b"\x00" in raw[:8192] else raw.decode("utf-8", errors="replace").splitlines()))
        return items

    def diff_numstat(self, base: str) -> list[tuple[int, int, str]]:
        """Return [(added, deleted, path)] across committed+uncommitted+untracked changes vs `base`."""
        rows = [
            (int(a) if a.isdigit() else 0, int(d) if d.isdigit() else 0, p)
            for ln in self._run("diff", "--numstat", base, check=False).splitlines()
            if len(parts := ln.split("\t", 2)) == 3 and not self._is_excluded(parts[2])
            for a, d, p in [parts]
        ]
        seen = {p for _, _, p in rows}
        return rows + [(len(lns) if lns is not None else 0, 0, rel) for rel, lns in self._untracked_texts() if rel not in seen]

    def diff_stat(self, base: str) -> str:
        stat = self._run("diff", "--stat", base, check=False)
        extra = [f" {rel} | {len(lns)} + (new file)" for rel, lns in self._untracked_texts() if lns is not None]
        return "\n".join(p for p in (stat, "\n".join(extra)) if p)

    def diff_text(self, base: str, limit: int = 16000) -> str:
        text = self._run("diff", base, "--", ".", *[f":(exclude){e}" for e in self.excludes], check=False)
        chunks = ([text] if text else []) + [
            f"diff --git a/{rel} b/{rel}\nnew file\n--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(lns)} @@\n"
            + "\n".join(f"+{ln}" for ln in lns)
            for rel, lns in self._untracked_texts() if lns is not None
        ]
        full = "\n".join(chunks)
        return full if len(full) <= limit else full[:limit] + f"\n...(truncated {len(full) - limit} chars)"

    def _commit_parent(self, sha: str, base: str | None) -> str | None:
        """Diff origin for `sha`: its first parent, the empty tree for a root commit, or None when `sha == base`."""
        if base and self._run("rev-parse", sha, check=False) == self._run("rev-parse", base, check=False):
            return None
        return self._run("rev-parse", "--verify", "--quiet", f"{sha}^", check=False) or EMPTY_TREE

    def _exclude_pathspec(self) -> list[str]:
        return ["--", ".", *[f":(exclude){e}" for e in self.excludes]]

    def _commit_diff(self, sha: str, base: str | None, *args: str) -> str:
        """Non-excluded diff of commit `sha` alone (`sha~1..sha`); empty when `sha == base`."""
        parent = self._commit_parent(sha, base)
        return self._run("diff", *args, parent, sha, *self._exclude_pathspec(), check=False) if parent else ""

    def commit_changed_files(self, sha: str, base: str | None = None) -> list[str]:
        out = self._commit_diff(sha, base, "--name-only")
        return sorted(f for f in (ln.strip() for ln in out.splitlines()) if f and not self._is_excluded(f))

    def commit_diff_stat(self, sha: str, base: str | None = None) -> str:
        return self._commit_diff(sha, base, "--stat")

    def commit_diff_text(self, sha: str, base: str | None = None, limit: int = 16000) -> str:
        full = self._commit_diff(sha, base)
        return full if len(full) <= limit else full[:limit] + f"\n...(truncated {len(full) - limit} chars)"

    def commit_all(self, message: str) -> str | None:
        files = self.changed_files()
        if not files:
            return None
        for f in files:
            self._run("add", "--", f, check=False)
        # Never sweep pre-staged excluded paths (e.g. a `git add -f .factory/...`) into the commit
        for f in self._run("diff", "--cached", "--name-only", check=False).splitlines():
            if f.strip() and self._is_excluded(f.strip()):
                self._run("reset", "-q", "--", f.strip(), check=False)
        if not self._run("diff", "--cached", "--name-only", check=False):
            return None
        self._run("commit", "-m", message)
        return self.head()

    def push(self, remote: str, branch: str, force_with_lease: bool = False) -> None:
        refspec = branch if self.branch() == branch else f"HEAD:{branch}"
        args = ["push", "-u", remote, refspec]
        if force_with_lease:
            args.insert(1, "--force-with-lease")
        self._run(*args)


class GitHub:
    def __init__(self, cmd: str = "gh", repo: str | None = None, cwd: Path | None = None):
        self.cmd = cmd
        self.repo = repo
        self.cwd = cwd

    def _run(self, *args: str, check: bool = True, input_text: str | None = None) -> str:
        full = [self.cmd, *args]
        res = run_cmd(full, cwd=self.cwd, input_text=input_text)
        if check and not res.ok:
            raise RuntimeError(f"gh {' '.join(args)} failed ({res.code}): {(res.err or res.out).strip()}")
        return res.out.strip()

    def issue_view(self, repo: str, number: int) -> dict:
        out = self._run("issue", "view", str(number), "-R", repo,
                        "--json", "number,title,body,labels,url,author,comments")
        return json.loads(out)

    def create_pr(self, *, repo: str, base: str, head: str, title: str, body: str, draft: bool = False) -> dict:
        args = ["pr", "create", "-R", repo, "--base", base, "--head", head,
                "--title", title, "--body-file", "-"]
        if draft:
            args.append("--draft")
        url = self._run(*args, input_text=body)
        num = int(url.rstrip("/").split("/")[-1]) if url.rstrip("/").split("/")[-1].isdigit() else 0
        return {"url": url, "number": num}

    def edit_pr(self, repo: str, number: int, *, title: str | None = None, body: str | None = None) -> None:
        payload = {k: v for k, v in (("title", title), ("body", body)) if v is not None}
        if payload:
            self._run("api", "-X", "PATCH", f"repos/{repo}/pulls/{number}", "--input", "-",
                      input_text=json.dumps(payload))

    def comment_pr(self, repo: str, number: int, body: str) -> None:
        self._run("pr", "comment", str(number), "-R", repo, "--body-file", "-", input_text=body)

    def create_pr_review(self, repo: str, number: int, *, body: str, commit_id: str | None = None,
                         comments: list[dict] | None = None, event: str = "COMMENT") -> None:
        payload: dict = {"body": body, "event": event}
        if commit_id:
            payload["commit_id"] = commit_id
        if comments:
            payload["comments"] = comments
        self._run("api", "-X", "POST", f"repos/{repo}/pulls/{number}/reviews", "--input", "-",
                  input_text=json.dumps(payload))

    def pr_view(self, repo: str, number: int) -> dict:
        out = self._run(
            "pr", "view", str(number), "-R", repo, "--json",
            "id,number,title,body,state,isDraft,author,commits,statusCheckRollup,url,baseRefName,headRefName,headRepository,headRepositoryOwner,isCrossRepository,mergeable,mergeStateStatus,reviewDecision",
        )
        return json.loads(out)

    def pr_feedback(self, pr: dict) -> list[dict]:
        """Populate discussion and reviews; return comments on active threads, including replies."""
        fields = "id body lastEditedAt authorAssociation author { login __typename ... on Bot { databaseId } }"
        inline_fields = ("id:fullDatabaseId body lastEditedAt path line original_line:originalLine "
                         "author_association:authorAssociation user:author { login type:__typename ... on Bot { id:databaseId } }")

        def pages(node_id, kind, connection, selection):
            query = ("query($id:ID!,$after:String) { node(id:$id) { ... on %s { "
                     "%s(first:100,after:$after) { nodes { %s } pageInfo { hasNextPage endCursor } } } } }"
                     % (kind, connection, selection))
            cursor = []
            while True:
                data = json.loads(self._run("api", "graphql", "-f", f"query={query}", "-f", f"id={node_id}", *cursor))
                node = data["data"]["node"]
                if not node:
                    raise ValueError(f"{kind} unavailable during pagination")
                page = node[connection]
                yield from page["nodes"]
                if not page["pageInfo"]["hasNextPage"]:
                    break
                cursor = ["-f", "after=" + page["pageInfo"]["endCursor"]]

        pr["comments"] = list(pages(pr["id"], "PullRequest", "comments", fields))
        pr["reviews"] = list(pages(pr["id"], "PullRequest", "reviews", fields + " state"))
        inline = []
        threads = pages(pr["id"], "PullRequest", "reviewThreads",
                        "id isResolved isOutdated comments(first:10){pageInfo{hasNextPage} nodes{" + inline_fields + "}}")
        for thread in threads:
            if thread["isResolved"] or thread["isOutdated"]:
                continue
            comments = thread["comments"]
            nodes = (pages(thread["id"], "PullRequestReviewThread", "comments", inline_fields)
                     if comments["pageInfo"]["hasNextPage"] else comments["nodes"])
            inline.extend(nodes)
        return inline

    def pending_workflows(self, repo: str, branch: str, sha: str, required: list[str]) -> list[str]:
        """Require the latest push run of each named workflow on the exact fork revision."""
        out = self._run("api", "--method", "GET", f"repos/{repo}/actions/runs",
                        "-f", f"branch={branch}", "-f", f"head_sha={sha}", "-f", "event=push", "-F", "per_page=100")
        latest = {}
        for run in json.loads(out)["workflow_runs"]:
            if run["head_sha"] == sha and run["head_branch"] == branch and run["event"] == "push":
                latest.setdefault(run["name"], run)
        return [name for name in required if latest.get(name, {}).get("conclusion") != "success"
                or latest[name]["status"] != "completed"]

    def run_view(self, repo: str, run_id: str) -> dict:
        out = self._run("run", "view", str(run_id), "-R", repo, "--json", "headSha,status,conclusion,name,url", check=False)
        try:
            return json.loads(out) if out else {}
        except ValueError:
            return {}

    def run_log_failed(self, repo: str, run_id: str, max_chars: int = 4000) -> str:
        out = self._run("run", "view", str(run_id), "-R", repo, "--log-failed", check=False)
        return out[-max_chars:] if len(out) > max_chars else out

    def rerun_failed(self, repo: str, run_id: str) -> bool:
        return run_cmd([self.cmd, "run", "rerun", str(run_id), "-R", repo, "--failed"], cwd=self.cwd).ok

    def can_push(self, repo: str) -> bool:
        out = self._run("repo", "view", repo, "--json", "viewerPermission", check=False)
        try:
            perm = json.loads(out).get("viewerPermission", "")
            return perm in ("ADMIN", "MAINTAIN", "WRITE")
        except Exception:
            return False


@dataclass
class Task:
    title: str
    goal: str
    source: str
    repo: str | None = None
    issue_number: int | None = None
    issue_url: str | None = None
    labels: list[str] = field(default_factory=list)


def parse_issue_target(target: str) -> tuple[str, int] | None:
    m = ISSUE_URL_RE.match(target.strip())
    if m:
        return f"{m.group(1)}/{m.group(2)}", int(m.group(3))
    m = ISSUE_REF_RE.match(target.strip())
    if m:
        return m.group(1), int(m.group(2))
    return None


def parse_pr_target(target: str) -> tuple[str, int] | None:
    m = PR_URL_RE.match(target.strip())
    if m:
        return f"{m.group(1)}/{m.group(2)}", int(m.group(3))
    m = ISSUE_REF_RE.match(target.strip())
    if m:
        return m.group(1), int(m.group(2))
    return None


def load_task(target: str, cfg: dict, *, cwd: Path | None = None) -> Task:
    """Load a task from a GitHub issue URL/ref, a markdown/text file, or an inline string."""
    ref = parse_issue_target(target)
    if ref:
        repo, num = ref
        gh = GitHub(cfg["github"]["command"], repo=repo, cwd=cwd)
        data = gh.issue_view(repo, num)
        title = data.get("title") or f"Issue #{num}"
        body = data.get("body") or ""
        goal = f"# {title}\n\nIssue: {repo}#{num}\n\n{fence_untrusted(body, f'github-issue:{repo}#{num}')}"
        reporter = (data.get("author") or {}).get("login")
        for comment in data.get("comments") or []:
            login = (comment.get("author") or {}).get("login")
            if login and (login == reporter or comment.get("authorAssociation") in ("OWNER", "MEMBER", "COLLABORATOR")):
                goal += "\n\n" + fence_untrusted(comment.get("body") or "", f"issue-followup:{login}")
        labels = [lb.get("name", "") for lb in data.get("labels") or [] if isinstance(lb, dict)]
        return Task(title=title, goal=goal, source=f"{repo}#{num}", repo=repo,
                    issue_number=num, issue_url=data.get("url"), labels=labels)
    p = Path(target)
    if p.is_file():
        text = read_text(p, "") or ""
        return Task(title=first_line(text), goal=text.strip(), source=str(p.resolve()))
    return Task(title=first_line(target), goal=target.strip(), source="inline")


def acquire_repo(repo: str, cfg: dict, run_id: str | None = None) -> Path:
    """Clone (or refresh) a remote GitHub repo and allocate an isolated per-run git worktree."""
    ws_root = Path(cfg["workspace"]["dir"]) if cfg["workspace"]["dir"] else factory_home(cfg) / "repos"
    dest = ws_root / repo.replace("/", "-")
    gh = GitHub(cfg["github"]["command"], repo=repo)
    if dest.exists() and (dest / ".git").exists() and cfg["workspace"]["reuse_clones"]:
        log(f"Reusing workspace clone {dest}")
        Git(dest, cfg["publish"]["exclude_from_commit"])._run("fetch", "--all", "--prune", check=False)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if cfg["workspace"]["fork_on_readonly"] and not gh.can_push(repo):
            log(f"No push access to {repo}; cloning via fork")
            gh._run("repo", "fork", repo, "--clone=true", "--", str(dest))
            g = Git(dest, cfg["publish"]["exclude_from_commit"])
            if not g.remote_repo("upstream"):
                g._run("remote", "add", "upstream", f"https://github.com/{repo}.git", check=False)
            g._run("fetch", "upstream", check=False)
        else:
            gh._run("repo", "clone", repo, str(dest))
    if not run_id:
        return dest
    g = Git(dest, cfg["publish"]["exclude_from_commit"])
    remote = "upstream" if g.remote_repo("upstream") else cfg["publish"]["remote"]
    base = cfg["publish"]["base"] or g.default_branch(remote)
    ref = next((r for r in (f"{remote}/{base}", base) if g._run("rev-parse", "--verify", r, check=False)), "HEAD")
    wt = factory_home(cfg) / "worktrees" / run_id
    log(f"Creating isolated worktree {wt} ({ref})")
    g._run("worktree", "add", "--detach", str(wt), ref)
    return wt
