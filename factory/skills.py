"""Agent skills discovery and validation (SKILL.md front matter)."""
from __future__ import annotations

from collections.abc import Collection
import re
from pathlib import Path

from .util import parse_frontmatter, read_text

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def skill_instructions(names: Collection[str], seeds: Path) -> tuple[str, list[str]]:
    """Inline designated factory playbooks without treating them as agent tool calls."""
    embedded = {}
    for name in names:
        if not NAME_RE.fullmatch(name):
            continue
        meta, body = parse_frontmatter(read_text(seeds / name / "SKILL.md", "") or "")
        if meta and meta.get("brief") == "embedded":
            embedded[name] = body.partition("<!-- end-stage-brief -->")[0].strip()
    remaining = [name for name in names if name not in embedded]
    instructions = (
        "**Required skill check for this stage (including retries and forks):** " + ", ".join(remaining) + ".\n"
        "Before the relevant work, invoke each matching playbook with the `skill` tool and apply it. "
        "Descriptions are not the playbooks. Reassess when the scope changes. Do not reload an active skill.\n"
        "For each listed name not newly loaded, emit one plain progress line `Skill skip: name - specific reason` "
        "(including already active, unavailable, or why another check suffices). Keep these lines out of "
        "artifacts and the final response. Repository-specific skills are optional.\n\n"
    ) if remaining else ""
    for name, workflow in embedded.items():
        instructions += f"## Embedded {name} workflow (already supplied; no skill call or skip line needed)\n{workflow}\n\n"
    return instructions, list(embedded)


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


def catalog_text(
    *roots: Path,
    only: Collection[str] | None = None,
    always_roots: Collection[Path] = (),
) -> str:
    """Compact bullet catalog of available skills rendered into a stage brief.

    When `only` is given, skills from `roots` are filtered to those names (preserving
    `only` order); skills from `always_roots` (e.g. target repo skills) are always kept.
    """
    skills = discover_skills(*roots)
    if only is not None:
        ordered = [skills[n] for n in only if n in skills]
        chosen = {s["name"]: s for s in ordered}
    else:
        chosen = dict(skills)
    if always_roots:
        chosen.update(discover_skills(*always_roots))
    if not chosen:
        return "(no skills installed)"
    return "\n".join(f"- **{s['name']}** (`{s['path']}`): {s['description']}" for s in chosen.values())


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
    return errors


def validate_all(skills_root: Path) -> dict[str, list[str]]:
    if not skills_root.is_dir():
        return {}
    return {d.name: validate_skill(d) for d in sorted(skills_root.iterdir()) if d.is_dir()}
