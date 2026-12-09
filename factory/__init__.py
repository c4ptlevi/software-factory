"""Software factory: task -> design -> Lean-verified validation plan -> code <-> validate -> PR -> watch, with
per-phase memory, an Obsidian knowledge vault and graded, self-curating Copilot skills."""

__version__ = "0.1.0"

from .proofkit import repair_git_env as _repair_git_env  # noqa: E402

_repair_git_env()
