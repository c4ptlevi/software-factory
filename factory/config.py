"""Configuration loading: factory.json <- factory.local.json <- <repo>/.factory.json <- CLI overrides."""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

from .util import read_json

FACTORY_ROOT = Path(__file__).resolve().parent.parent


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def load_config(repo_dir: Path | None = None, overrides: dict | None = None, root: Path = FACTORY_ROOT) -> dict:
    cfg = read_json(root / "factory.json", {}) or {}
    cfg = deep_merge(cfg, read_json(root / "factory.local.json", {}) or {})
    if repo_dir is not None:
        cfg = deep_merge(cfg, read_json(Path(repo_dir) / ".factory.json", {}) or {})
    env_override = os.environ.get("FACTORY_CONFIG")
    if env_override:
        cfg = deep_merge(cfg, read_json(env_override, {}) or {})
    return deep_merge(cfg, overrides or {})


def factory_home(cfg: dict, root: Path = FACTORY_ROOT) -> Path:
    home = os.environ.get("FACTORY_HOME") or cfg.get("home") or str(root / "home")
    path = Path(home).expanduser().resolve()
    for sub in ("runs", "memory", "skills", "skills-archive", "vault", "worktrees", "evals"):
        (path / sub).mkdir(parents=True, exist_ok=True)
    return path


def copilot_home() -> Path:
    return Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")


def get(cfg: dict, dotted: str, default: Any = None) -> Any:
    node: Any = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return default if node is None else node


def factory_env(cfg: dict) -> dict[str, str | None]:
    """Environment for the factory and every child (agents, evidence): cfg.env plus PATH additions (lean)."""
    env: dict[str, str | None] = {k: (None if v is None else str(v)) for k, v in (cfg.get("env") or {}).items()}
    prepend = [str(p) for p in cfg.get("path_prepend") or []]
    elan = env.get("ELAN_HOME") or os.environ.get("ELAN_HOME")
    if elan:
        prepend.append(str(Path(elan) / "bin"))
    current = env.get("PATH") or os.environ.get("PATH", "")
    missing = [p for p in prepend if p.lower() not in current.lower().split(os.pathsep)]
    if missing:
        env["PATH"] = os.pathsep.join(missing + [current])
    return env


def apply_env(cfg: dict) -> None:
    for key, value in factory_env(cfg).items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def seed_skills_dir(root: Path = FACTORY_ROOT) -> Path:
    return root / ".github" / "skills"
