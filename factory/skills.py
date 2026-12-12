"""Agent skills discovery and validation (SKILL.md front matter + evals.json)."""
from __future__ import annotations

import re
from pathlib import Path

from .util import parse_frontmatter, read_json, read_text

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def discover_skills(*roots: Path) -> dict[str, dict]:
    """Return {name: {name, description, path}} across skill directories (later roots override)."""
    found: dict[str, dict] = {}
    for root in roots:
        if not root or not root.is_dir():
            continue
        for skill_md in sorted(root.glob("*/SKILL.md")):
            meta, _ = parse_frontmatter(read_text(skill_md, "") or "")
            if not meta or not meta.get("name"):
                continue
            found[meta["name"]] = {
                "name": meta["name"],
                "description": meta.get("description", ""),
                "path": str(skill_md),
            }
    return found


def catalog_text(*roots: Path) -> str:
    """Compact bullet catalog of available skills rendered into every stage brief."""
    skills = discover_skills(*roots)
    if not skills:
        return "(no skills installed)"
    return "\n".join(f"- **{s['name']}** (`{s['path']}`): {s['description']}" for s in skills.values())


def validate_skill(skill_dir: Path) -> list[str]:
    """Check one skill directory against the Agent Skills contract."""
    errors: list[str] = []
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        return [f"{skill_dir.name}: missing SKILL.md"]
    meta, body = parse_frontmatter(read_text(skill_md, "") or "")
    if not meta:
        return [f"{skill_dir.name}: missing YAML front matter"]
    name, desc = meta.get("name", ""), meta.get("description", "")
    if not NAME_RE.match(name) or name != skill_dir.name:
        errors.append(f"{skill_dir.name}: front matter name {name!r} must match folder name (lowercase-hyphen)")
    if len(desc) < 20:
        errors.append(f"{skill_dir.name}: description too short ({len(desc)} chars)")
    if len(body.strip()) < 40:
        errors.append(f"{skill_dir.name}: SKILL.md body too short")
    evals = read_json(skill_dir / "evals.json")
    if evals is None:
        errors.append(f"{skill_dir.name}: missing or invalid evals.json")
    elif not isinstance(evals, dict) or not evals.get("cases"):
        errors.append(f"{skill_dir.name}: evals.json needs non-empty 'cases'")
    return errors


def validate_all(skills_root: Path) -> dict[str, list[str]]:
    if not skills_root.is_dir():
        return {}
    return {d.name: validate_skill(d) for d in sorted(skills_root.iterdir()) if d.is_dir()}
