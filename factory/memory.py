"""Per-phase retrospectives (agent memory) and the deterministic part of the Obsidian vault.

Modelled on bounded agent memory (Hermes' MEMORY.md): the vault keeps one `Lessons.md` under a hard character limit,
injected into every phase brief, so it only holds lessons worth that cost; a write past the limit goes back to the
librarian to consolidate instead of being truncated."""
from __future__ import annotations

import json
import re
from pathlib import Path
from string import Template
from typing import Any

from .util import now_iso, read_json, write_json, write_text

TEMPLATES = Path(__file__).resolve().parent / "templates"
RETRO_KEYS = ("lessons", "skills_used", "skills_wished")
MAX_LESSONS = 2       # proposals per phase retrospective
LESSONS = "Lessons.md"
LESSONS_LIMIT = 2500  # characters
VAULT_FILES = re.compile(r"(Lessons\.md|Runs/[^/]+\.md|Skills/Skills Report\.md)")
IN_CALL_CONTEXT = ("Do this as the **last step** of your phase, after the work in your main brief is complete. The "
                   "factory checks the outcome independently, so report what actually happened, including what did "
                   "not work.")


def render(name: str, **values: Any) -> str:
    text = (TEMPLATES / name).read_text(encoding="utf-8")
    return Template(text).safe_substitute({k: ("" if v is None else str(v)) for k, v in values.items()})


def _retro_json(memory_dir: Path, phase: str, attempt: str) -> Path:
    return memory_dir / f"{phase}-{attempt}.json"


def retro_request(*, run_id: str, phase: str, attempt: str, run_dir: Path, memory_dir: Path) -> str:
    """Render the retrospective brief; the returned sentence is appended to the phase prompt (no extra Copilot call)."""
    brief, out = run_dir / "briefs" / f"retro-{phase}-{attempt}.md", _retro_json(memory_dir, phase, attempt)
    out.unlink(missing_ok=True)
    write_text(brief, render("retro.md", phase=phase, attempt=attempt, run_id=run_id, out_json=out,
                             context=IN_CALL_CONTEXT))
    return (f"Last step, after the work above is complete: read the retrospective brief at {brief} and write the "
            f"retrospective JSON `{out}` it describes.")


def _skill(item: Any) -> dict | None:
    item = {"name": item} if isinstance(item, str) else item
    if not isinstance(item, dict) or not item.get("name"):
        return None
    try:
        helpful = max(0.0, min(5.0, float(item.get("helpful", 3))))
    except (TypeError, ValueError):
        helpful = 3.0
    worked = item.get("worked", True)
    worked = worked if isinstance(worked, bool) else str(worked).lower() in ("true", "yes", "1")
    return {"name": str(item["name"]).strip(), "helpful": helpful, "worked": worked,
            "notes": str(item.get("notes", ""))[:1000]}


def collect_retro(*, run_id: str, phase: str, attempt: str, memory_dir: Path, result: Any, outcome: str) -> dict:
    """Normalize the retrospective the phase wrote in its own call (ValueError when it wrote none). It stays raw input
    for the librarian; only what the librarian distils reaches the vault."""
    path = _retro_json(memory_dir, phase, attempt)
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"the agent wrote no retrospective ({path})")
    retro: dict[str, Any] = {"run_id": run_id, "phase": phase, "attempt": attempt, "session_id": result.session_id,
                             "created": now_iso(), "outcome": outcome}
    for key in RETRO_KEYS:
        value = data.get(key) or []
        retro[key] = value if isinstance(value, list) else [value]
    retro["lessons"] = [str(x) for x in retro["lessons"][:MAX_LESSONS]]
    retro["skills_used"] = [s for s in map(_skill, retro["skills_used"]) if s]
    # What the runtime saw, so a skill that was used but not rated still shows up.
    rated = {s["name"] for s in retro["skills_used"]}
    retro["skills_invoked_observed"] = list(result.skill_names)
    retro["skills_unrated"] = [s for s in result.skill_names if s not in rated]
    write_json(path, retro)
    return retro


# ====================================================================== vault notes

def _fm(fields: dict) -> str:
    return "\n".join(["---", *(f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in fields.items()), "---"])


def lessons(vault: Path) -> str:
    """`Lessons.md` as every phase brief includes it."""
    path = vault / LESSONS
    return path.read_text(encoding="utf-8").strip() if path.exists() else "(none yet)"


def vault_errors(vault: Path) -> str:
    """What the librarian must fix: `Lessons.md` over its limit, or notes besides it (the factory owns the rest)."""
    size = len((vault / LESSONS).read_text(encoding="utf-8")) if (vault / LESSONS).exists() else 0
    extra = sorted(r for p in vault.rglob("*.md") if not VAULT_FILES.fullmatch(r := p.relative_to(vault).as_posix()))
    return " ".join([
        *([f"{LESSONS} is {size} characters, {size - LESSONS_LIMIT} over its {LESSONS_LIMIT} limit: merge related "
           f"entries or drop the least useful ones, then save it again."] if size > LESSONS_LIMIT else []),
        *([f"Notes besides {LESSONS}: {', '.join(extra)}. Fold what is worth keeping into {LESSONS}, then delete "
           f"them."] if extra else [])])


def write_run_note(vault: Path, state: dict) -> Path:
    rid, pr, v = state["run_id"], state["pr"], state["validation"]
    rows = ["| Phase | Attempt | Agent session | Result | Skills invoked |", "|---|---|---|---|---|"]
    for a in state["attempts"]:
        result = {True: "ok", False: "failed", None: "-"}[a["success"]]
        used = ", ".join(f"`{s}`" for s in a["skills"]) or "-"
        rows.append(f"| {a['phase']} | {a['attempt']} | `{(a['session_id'] or '')[:8]}` | {result} | {used} |")
    body = [
        _fm({"type": "run", "run": rid, "status": state["status"], "repo": state["repo"], "pr": pr["url"],
             "created": state["created"], "tags": ["factory/run", f"status/{state['status']}"]}),
        f"# Run {rid}", "", f"**Task:** {state['task']['title']}  ",
        f"**Source:** {state['task']['source']['type']}  ",
        f"**Status:** {state['status']} · replans {state['replans_total']} · revisions {state['ctl']['rev']}  ",
        f"**PR:** {pr['url'] or '-'}", "", "## Phases", *rows, "",
        "## Validation", f"{v['passed_count']}/{v['total']} checks passed, verdict **{v['verdict']}**" if v else "- _none_",
        ""]
    return write_text(vault / "Runs" / f"{rid}.md", "\n".join(body))


def librarian_inputs(memory_root: Path, run_id: str, run_dir: Path) -> Path:
    """Bundle the run's memories into one file the librarian reads."""
    mems = [read_json(p) for p in sorted((memory_root / run_id).glob("*.json"))]
    return write_json(run_dir / "librarian-input.json", {"run_id": run_id, "memories": mems})
