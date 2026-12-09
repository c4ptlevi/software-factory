"""Thin git wrapper used for worktrees, freeze/iteration commits, resets and pushes."""
from __future__ import annotations

from pathlib import Path

from .util import run_cmd

TRAILER = "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>"


class GitError(RuntimeError):
    pass


class Git:
    def __init__(self, cwd: Path | str, excludes_file: Path | str | None = None):
        self.cwd = Path(cwd)
        self.excludes_file = excludes_file

    def run(self, *args: str, check: bool = True) -> str:
        res = run_cmd(["git", *args], cwd=self.cwd)
        if check and res.code != 0:
            raise GitError(f"git {' '.join(args)} failed: {res.err.strip() or res.out.strip()}")
        return res.out.strip()

    def ok(self, *args: str) -> bool:
        return run_cmd(["git", *args], cwd=self.cwd).code == 0

    # ------------------------------------------------------------- queries
    @staticmethod
    def toplevel(path: Path | str) -> Path | None:
        res = run_cmd(["git", "rev-parse", "--show-toplevel"], cwd=path)
        return Path(res.out.strip()).resolve() if res.code == 0 else None

    def head(self) -> str:
        return self.run("rev-parse", "HEAD")

    def branch(self) -> str:
        return self.run("rev-parse", "--abbrev-ref", "HEAD")

    def is_clean(self) -> bool:
        return self.run("status", "--porcelain") == ""

    def has_remote(self, remote: str) -> bool:
        return remote in self.run("remote").split()

    def remote_default_branch(self, remote: str) -> str | None:
        out = run_cmd(["git", "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD"], cwd=self.cwd)
        if out.code == 0 and "/" in out.out.strip():
            return out.out.strip().split("/", 1)[1]
        return None

    def changed_files(self, base: str, head: str = "HEAD") -> list[str]:
        out = self.run("diff", "--name-only", base, head)
        return [line for line in out.splitlines() if line.strip()]

    def diff(self, base: str, head: str = "HEAD", paths: list[str] | None = None) -> str:
        args = ["diff", "--binary", base, head]
        if paths:
            args += ["--", *paths]
        return self.run(*args)

    def is_ancestor(self, a: str, b: str) -> bool:
        return self.ok("merge-base", "--is-ancestor", a, b)

    # ------------------------------------------------------------- mutations
    def worktree_add(self, path: Path, branch: str, start: str, create: bool = True) -> None:
        if create:
            self.run("worktree", "add", "-B", branch, str(path), start)
        else:
            self.run("worktree", "add", str(path), branch)

    def worktree_remove(self, path: Path) -> None:
        self.run("worktree", "remove", "--force", str(path), check=False)

    def fetch(self, remote: str, ref: str) -> None:
        self.run("fetch", remote, ref)

    def commit_all(self, message: str, trailer: bool = True) -> str | None:
        if self.excludes_file:
            self.run("-c", f"core.excludesFile={Path(self.excludes_file).as_posix()}", "add", "-A")
        else:
            self.run("add", "-A")
        if self.run("diff", "--cached", "--name-only") == "":
            return None
        full = message + (f"\n\n{TRAILER}\n" if trailer else "\n")
        res = run_cmd(["git", "commit", "-q", "-F", "-"], cwd=self.cwd, input_text=full)
        if res.code != 0:
            # Repos without an identity still get commits, attributed to the factory.
            res = run_cmd(
                ["git", "-c", "user.name=software-factory", "-c", "user.email=factory@localhost",
                 "commit", "-q", "-F", "-"], cwd=self.cwd, input_text=full)
            if res.code != 0:
                raise GitError(f"git commit failed: {res.err or res.out}")
        return self.head()

    def reset_hard(self, sha: str) -> None:
        self.run("reset", "--hard", sha)
        self.run("clean", "-fdq")

    def discard_changes(self) -> None:
        """Drop tracked edits and untracked (non-ignored) files, e.g. artifacts left by test runs."""
        self.run("checkout", "--", ".", check=False)
        self.run("clean", "-fdq", check=False)

    def restore_files(self, sha: str, files: list[str]) -> None:
        if files:
            self.run("checkout", sha, "--", *files)

    def push(self, remote: str, branch: str) -> None:
        self.run("push", "-u", remote, f"HEAD:refs/heads/{branch}")
