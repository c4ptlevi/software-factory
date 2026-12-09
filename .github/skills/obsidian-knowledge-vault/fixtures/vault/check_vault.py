"""Eval helper: checks the vault after the agent processed retros.json (exit 0 = all rules hold)."""
import re
import sys
from pathlib import Path

V = Path("vault")
FOLDERS = ("Learnings", "Patterns", "Pitfalls", "Gaps")
FM_KEYS = ("type", "tags", "sources", "updated", "confidence")


def front_matter(text):
    m = re.match(r"---\r?\n(.*?)\r?\n---", text, re.S)
    return {k.strip(): v.strip() for k, v in (ln.split(":", 1) for ln in m.group(1).splitlines() if ":" in ln)} if m else None


def main():
    errors = []
    notes = [p for f in FOLDERS for p in (V / f).glob("*.md")] if V.exists() else []
    index = (V / "00 Index.md").read_text(encoding="utf-8") if (V / "00 Index.md").exists() else ""
    for p in notes:
        text = p.read_text(encoding="utf-8")
        fm = front_matter(text)
        rel = p.relative_to(V).with_suffix("").as_posix()
        if fm is None:
            errors.append(f"{rel}: no front matter")
            continue
        errors += [f"{rel}: front matter lacks {k}" for k in FM_KEYS if k not in fm]
        if "[[" not in text:
            errors.append(f"{rel}: no wikilinks")
        if f"[[{rel}" not in index and f"[[{p.stem}" not in index:
            errors.append(f"{rel}: not linked from 00 Index.md")
    split_notes = [p for p in (V / "Pitfalls").glob("*.md") if re.search(r"split", p.read_text(encoding="utf-8"), re.I)]
    if len(split_notes) != 1:
        errors.append(f"expected exactly one Lean split pitfall note (dedupe), found {len(split_notes)}")
    elif "run-002" not in split_notes[0].read_text(encoding="utf-8"):
        errors.append("existing split pitfall was not updated with run-002 as a source")
    if not any("INTEGRATION" in p.read_text(encoding="utf-8") for p in (V / "Gaps").glob("*.md")):
        errors.append("undocumented Makefile INTEGRATION=1 behaviour not captured in Gaps/")
    if not any(re.search(r"differential", p.read_text(encoding="utf-8"), re.I) for p in (V / "Patterns").glob("*.md")):
        errors.append("differential-test pattern not captured in Patterns/")
    for e in errors:
        print("ERROR", e)
    if not errors:
        print(f"vault ok: {len(notes)} notes")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
