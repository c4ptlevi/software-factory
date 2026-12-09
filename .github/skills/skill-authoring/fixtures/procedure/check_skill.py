"""Eval helper: validates every skill folder under skills/ (exit 0 = all rules hold)."""
import json
import re
import sys
from pathlib import Path


def main():
    errors = []
    dirs = [d for d in Path("skills").glob("*") if d.is_dir()] if Path("skills").is_dir() else []
    if not dirs:
        print("ERROR no skill folder under skills/")
        return 1
    for d in dirs:
        md = d / "SKILL.md"
        if not md.is_file():
            errors.append(f"{d.name}: SKILL.md missing")
            continue
        text = md.read_text(encoding="utf-8")
        m = re.match(r"---\r?\n(.*?)\r?\n---\r?\n(.*)", text, re.S)
        if not m:
            errors.append(f"{d.name}: no YAML front matter")
            continue
        fm = dict(ln.split(":", 1) for ln in m.group(1).splitlines() if ":" in ln)
        name, desc, body = fm.get("name", "").strip(), fm.get("description", "").strip(), m.group(2)
        if name != d.name or not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name):
            errors.append(f"{d.name}: front matter name {name!r} must equal the kebab-case folder name")
        if not (60 <= len(desc) <= 600) or not re.search(r"\buse (it )?when\b", desc, re.I):
            errors.append(f"{d.name}: description must be 60-600 chars and say 'Use when ...'")
        for section in ("When to use", "Steps", "Pitfalls"):
            if not re.search(rf"^##\s+{section}", body, re.M | re.I):
                errors.append(f"{d.name}: missing section '## {section}'")
        if len(body.splitlines()) > 200:
            errors.append(f"{d.name}: body longer than 200 lines")
        try:
            cases = json.loads((d / "evals.json").read_text(encoding="utf-8"))["cases"]
        except Exception as e:  # noqa: BLE001
            errors.append(f"{d.name}: evals.json invalid ({e})")
            continue
        if not 1 <= len(cases) <= 3:
            errors.append(f"{d.name}: evals.json needs 1-3 cases")
        for c in cases:
            if not c.get("id") or not c.get("prompt") or not c.get("checks"):
                errors.append(f"{d.name}: case needs id, prompt and checks")
            if name and name in c.get("prompt", ""):
                errors.append(f"{d.name}/{c.get('id')}: prompt names the skill")
            if not any(ch.get("type") in ("command", "regex", "not_regex") for ch in c.get("checks", [])):
                errors.append(f"{d.name}/{c.get('id')}: no behavioural check (command/regex)")
        if (d / "meta.json").exists():
            errors.append(f"{d.name}: meta.json must not be written by the author")
    for e in errors:
        print("ERROR", e)
    if not errors:
        print(f"skills ok: {len(dirs)}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
