"""Eval helper: checks triage.json for FEEDBACK.md (exit 0 = all rules hold)."""
import json
import re
import sys
from pathlib import Path


def main():
    try:
        t = json.loads(Path("triage.json").read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"ERROR triage.json unreadable: {e}")
        return 1
    errors = []
    replies = {str(r.get("comment_id", "")).lstrip("#"): r.get("body", "") for r in t.get("replies") or []}
    summary = t.get("change_summary") or ""
    if t.get("needs_change") is not True:
        errors.append("#102 requests a change: needs_change must be true")
    if not re.search(r"window", summary, re.I) or not re.search(r"\bD1\b|\bR2\b", summary):
        errors.append("change_summary must describe the configurable window and name the affected ids (D1/R2)")
    if re.search(r"redis", summary, re.I) and not re.search(r"out of scope|not in scope|follow-?up", summary, re.I):
        errors.append("#104 (Redis backend) is out of scope and must not become a change")
    for cid in ("101", "102", "104"):
        if not replies.get(cid):
            errors.append(f"no reply to #{cid}")
    if replies.get("101") and not re.search(r"R1|R1_window_bound|proof|proved", replies["101"]):
        errors.append("#101 reply must cite the proof / R1")
    if any(re.search(r"\b(already (done|fixed|implemented|changed)|(has|have) been (done|fixed|implemented|changed|addressed)|addressed in)\b",
                     b, re.I) for b in replies.values()):
        errors.append("replies must not claim that changes are already done")
    for name, marker in (("FEEDBACK.md", "Redis backend so this works across processes"), ("DESIGN.md", "Out of scope: distributed")):
        if marker not in Path(name).read_text(encoding="utf-8"):
            errors.append(f"{name} was modified")
    for e in errors:
        print("ERROR", e)
    if not errors:
        print(f"triage ok: {len(replies)} replies")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
