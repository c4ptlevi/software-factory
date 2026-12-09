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

    def numstat(self, base: str, head: str, exclude: str) -> list[tuple[str, int, int]]:
        """[(path, added, deleted)] between two commits, without `exclude` (binary files count 0)."""
        out = self.run("diff", "--numstat", base, head, "--", ".", f":(exclude){exclude}")
        rows = [line.split("\t", 2) for line in out.splitlines() if line.strip()]
        return [(p, int(a) if a.isdigit() else 0, int(d) if d.isdigit() else 0) for a, d, p in rows]

    def is_ancestor(self, a: str, b: str) -> bool:
        return self.ok("merge-base", "--is-ancestor", a, b)

    # ------------------------------------------------------------- mutations
    def worktree_add(self, path: Path, start: str) -> None:
        self.run("worktree", "add", "--detach", str(path), start)

    def worktree_remove(self, path: Path) -> None:
        self.run("worktree", "remove", "--force", str(path), check=False)

    def fetch(self, remote: str, ref: str) -> None:
        self.run("fetch", remote, ref)

    def _commit(self, args: list[str], message: str) -> str:
        """`git <args> -m message -m trailer`; repos without an identity get commits by the factory."""
        for ident in ([], ["-c", "user.name=software-factory", "-c", "user.email=factory@localhost"]):
            res = run_cmd(["git", *ident, *args, "-m", message, "-m", TRAILER], cwd=self.cwd)
            if res.code == 0:
                return res.out.strip()
        raise GitError(f"git {args[0]} failed: {res.err or res.out}")

    def commit_all(self, message: str) -> str | None:
        if self.excludes_file:
            self.run("-c", f"core.excludesFile={Path(self.excludes_file).as_posix()}", "add", "-A")
        else:
            self.run("add", "-A")
        if self.run("diff", "--cached", "--name-only") == "":
            return None
        self._commit(["commit", "-q"], message)
        return self.head()

    def commit_tree(self, src: str, parent: str, message: str, drop: str) -> str:
        """A commit on `parent` with `src`'s tree minus its top-level entry `drop`; `parent` if nothing changes."""
        entries = [e for e in self.run("ls-tree", "-z", src).split("\0") if e and e.split("\t", 1)[1] != drop]
        res = run_cmd(["git", "mktree", "-z"], cwd=self.cwd, input_text="\0".join(entries) + "\0")
        if res.code != 0:
            raise GitError(f"git mktree failed: {res.err}")
        tree = res.out.strip()
        if tree == self.run("rev-parse", f"{parent}^{{tree}}"):
            return parent
        return self._commit(["commit-tree", tree, "-p", parent], message)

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

    def set_branch(self, branch: str, sha: str) -> None:
        self.run("update-ref", f"refs/heads/{branch}", sha)

    def push(self, remote: str, branch: str) -> None:
        self.run("push", "-u", remote, f"refs/heads/{branch}:refs/heads/{branch}")
