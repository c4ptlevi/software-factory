"""Configuration: factory.json <- factory.local.json <- <repo>/.factory.json <- CLI overrides."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from .util import read_json

FACTORY_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STAGE_MODEL_KEYS = ("design", "acceptance", "code", "verify", "review", "compact-pr", "respond", "learn")


def parse_stage_models(specs: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in (p.strip() for raw in (specs or []) for p in str(raw).split(",") if p.strip()):
        stage, sep, model = (x.strip() for x in item.partition("="))
        if not sep or stage not in STAGE_MODEL_KEYS or not model:
            raise ValueError(f"Invalid --stage-model {item!r}: use STAGE=MODEL ({', '.join(STAGE_MODEL_KEYS)})")
        out[stage] = model
    return out


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def load_config(repo_dir: Path | None = None, overrides: dict | None = None, root: Path = FACTORY_ROOT) -> dict:
    cfg = json.loads((root / "factory.json").read_text(encoding="utf-8"))  # every default lives here
    for layer in (root / "factory.local.json", *([Path(repo_dir) / ".factory.json"] if repo_dir else [])):
        cfg = deep_merge(cfg, read_json(layer, {}))
    return deep_merge(cfg, overrides or {})


def factory_home(cfg: dict, root: Path = FACTORY_ROOT) -> Path:
    home = os.environ.get("FACTORY_HOME") or cfg["home"] or str(root / "home")
    path = Path(home).expanduser().resolve()
    for sub in ("runs", "worktrees", "repos"):
        (path / sub).mkdir(parents=True, exist_ok=True)
    return path


def factory_env(cfg: dict) -> dict[str, str | None]:
    env: dict[str, str | None] = {k: (None if v is None else str(v)) for k, v in cfg["env"].items()}
    prepend = [str(p) for p in cfg["path_prepend"]]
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
