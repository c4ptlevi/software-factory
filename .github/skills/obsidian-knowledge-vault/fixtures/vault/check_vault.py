"""Eval helper: checks vault/Lessons.md after the agent processed retros.json (exit 0 = all rules hold)."""
import re
import sys
from pathlib import Path

V, LIMIT = Path("vault"), 700


def main():
    lessons = V / "Lessons.md"
    text = lessons.read_text(encoding="utf-8") if lessons.exists() else ""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    errors = [f"{len(text)} characters, over the {LIMIT} limit"] if len(text) > LIMIT else []
    errors += [f"not a bullet: {ln[:60]}" for ln in lines if not ln.startswith("- ")]
    if sum(bool(re.search(r"split", ln, re.I)) for ln in lines) != 1:
        errors.append("the Lean split lesson must appear exactly once (dedupe)")
    if "INTEGRATION=1" not in text:
        errors.append("the Makefile INTEGRATION=1 lesson was dropped")
    for bad in ("plan-check passed", "R2 needs A5", "Test edge cases", "returns lo when", "run-002"):
        if bad.lower() in text.lower():
            errors.append(f"kept a log / task-specific / generic / visible-in-code item: {bad!r}")
    extra = [p.relative_to(V).as_posix() for p in V.rglob("*.md") if p != lessons and p.parent.name != "Runs"]
    errors += [f"stray note: {p}" for p in extra]
    for e in errors:
        print("ERROR", e)
    if not errors:
        print(f"lessons ok: {len(lines)} lessons, {len(text)} characters")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
