"""Eval helper: mechanically checks canonical docs/design.json (exit 0 = all rules hold)."""
import json
import re
import sys
from pathlib import Path

CATEGORIES = {"environment", "domain", "implementation"}
PRIORITIES = {"must", "should", "could"}


def main():
    errors = []
    try:
        d = json.loads(Path("docs/design.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"docs/design.json unreadable: {e}")
        return 1
    if not isinstance(d, dict):
        print("ERROR docs/design.json must be an object")
        return 1
    for key in ("notes", "diagram"):
        if key in d and (not isinstance(d[key], str) or not d[key].strip()):
            errors.append(f"{key} must be a nonblank string")
    for key in ("title", "summary"):
        if not d.get(key):
            errors.append(f"missing {key}")
    reqs, asms, decs = (d.get(k) or [] for k in ("requirements", "assumptions", "decisions"))
    for name, items, prefix in (("requirements", reqs, "R"), ("assumptions", asms, "A"), ("decisions", decs, "D")):
        if not items:
            errors.append(f"no {name}")
        for it in items:
            if not re.fullmatch(prefix + r"\d+", str(it.get("id", ""))):
                errors.append(f"{name}: bad id {it.get('id')!r}")
    ids = [str(x.get("id")) for x in reqs + asms + decs]
    errors += [f"duplicate id {i}" for i in sorted({i for i in ids if ids.count(i) > 1})]
    r_ids, a_ids = {r.get("id") for r in reqs}, {a.get("id") for a in asms}
    for r in reqs:
        if not r.get("text") or not r.get("acceptance"):
            errors.append(f"{r.get('id')}: needs text and acceptance")
        if r.get("priority") not in PRIORITIES:
            errors.append(f"{r.get('id')}: bad priority")
    for a in asms:
        if a.get("category") not in CATEGORIES:
            errors.append(f"{a.get('id')}: bad category")
        for key in ("statement", "validation", "if_false"):
            if not a.get(key):
                errors.append(f"{a.get('id')}: needs {key}")
    if not any(a.get("category") == "implementation" for a in asms):
        errors.append("no implementation (conformance) assumption")
    if not any(a.get("category") in ("environment", "domain") for a in asms):
        errors.append("no environment/domain assumption")
    satisfied = set()
    for x in decs:
        for key in ("choice", "rationale"):
            if not x.get(key):
                errors.append(f"{x.get('id')}: needs {key}")
        if not x.get("alternatives"):
            errors.append(f"{x.get('id')}: no alternatives")
        errors += [f"{x.get('id')}: depends_on unknown {i}" for i in x.get("depends_on") or [] if i not in a_ids]
        errors += [f"{x.get('id')}: satisfies unknown {i}" for i in x.get("satisfies") or [] if i not in r_ids]
        satisfied.update(x.get("satisfies") or [])
    errors += [f"{r.get('id')}: must requirement not satisfied by any decision" for r in reqs
               if r.get("priority") == "must" and r.get("id") not in satisfied]
    if not d.get("interfaces"):
        errors.append("no interfaces pinned")
    if not str(d.get("model") or "").strip():
        errors.append("no model sketch for the verifier")
    for e in errors:
        print("ERROR", e)
    if not errors:
        print(f"design ok: {len(reqs)} requirements, {len(asms)} assumptions, {len(decs)} decisions")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
