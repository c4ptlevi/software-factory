"""Per-phase retrospectives (agent memory) and deterministic Obsidian vault notes."""
from __future__ import annotations

import json
from pathlib import Path
from string import Template
from typing import Any

from .util import extract_json, now_iso, read_json, read_text, write_json, write_text

TEMPLATES = Path(__file__).resolve().parent / "templates"
RETRO_KEYS = ("learned", "reusable", "undocumented", "pitfalls", "skills_used", "skills_wished")


def render(name: str, **values: Any) -> str:
    text = (TEMPLATES / name).read_text(encoding="utf-8")
    return Template(text).safe_substitute({k: ("" if v is None else str(v)) for k, v in values.items()})


def normalize_retro(data: Any, *, run_id: str, phase: str, attempt: str, session_id: str) -> dict:
    data = data if isinstance(data, dict) else {}
    out: dict[str, Any] = {"run_id": run_id, "phase": phase, "attempt": attempt, "session_id": session_id,
                           "created": now_iso(), "captured": bool(data)}
    for key in RETRO_KEYS:
        value = data.get(key) or []
        out[key] = value if isinstance(value, list) else [value]
    skills = []
    for item in out["skills_used"]:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict) or not item.get("name"):
            continue
        try:
            helpful = max(0.0, min(5.0, float(item.get("helpful", 3))))
        except (TypeError, ValueError):
            helpful = 3.0
        worked = item.get("worked", True)
        worked = worked if isinstance(worked, bool) else str(worked).lower() in ("true", "yes", "1")
        skills.append({"name": str(item["name"]).strip(), "helpful": helpful, "worked": worked,
                       "notes": str(item.get("notes", ""))[:1000]})
    out["skills_used"] = skills
    out["process_feedback"] = str(data.get("process_feedback", ""))[:2000]
    return out


IN_CALL_CONTEXT = ("Do this as the **last step** of your phase, after the work in your main brief is complete. The factory "
                   "checks the outcome independently, so report what actually happened, including what did not work.")


def retro_paths(run_dir: Path, memory_dir: Path, phase: str, attempt: str) -> tuple[Path, Path]:
    return run_dir / "briefs" / f"retro-{phase}-{attempt}.md", memory_dir / f"{phase}-{attempt}.json"


def retro_request(*, run_id: str, phase: str, attempt: str, run_dir: Path, memory_dir: Path, fresh: bool) -> str:
    """Render the retrospective brief and return the line appended to the phase prompt (no extra Copilot call)."""
    brief, out = retro_paths(run_dir, memory_dir, phase, attempt)
    if fresh:
        out.unlink(missing_ok=True)
    write_text(brief, render("retro.md", phase=phase, attempt=attempt, run_id=run_id, out_json=out,
                             context=IN_CALL_CONTEXT))
    return (f"Last step, after the work above is complete: read the retrospective brief at {brief} and write the "
            f"retrospective JSON `{out}` it describes.")


def run_retro(runner: Any, *, run_id: str, phase: str, attempt: str, session_id: str, cwd: Path,
              run_dir: Path, memory_dir: Path, vault: Path, agent_result: Any, outcome: str = "") -> dict:
    """Collect the phase's retrospective. Normally the phase wrote it in its own call; if not, resume the session
    (it still has full context) and ask for it."""
    brief_path, out_json = retro_paths(run_dir, memory_dir, phase, attempt)
    data = read_json(out_json)
    via = "in-call"
    if not isinstance(data, dict):
        via = "resume"
        context = (f"Your phase is finished. Outcome recorded by the factory: **{outcome or '(not recorded)'}**\n\n"
                   f"Skills the runtime saw in this session — loaded: "
                   f"{', '.join(agent_result.skills_loaded) or '(none reported)'} · invoked: "
                   f"{', '.join(agent_result.skill_names) or '(none)'}")
        write_text(brief_path, render("retro.md", phase=phase, attempt=attempt, run_id=run_id, out_json=out_json,
                                      context=context))
        prompt = (f"The {phase} phase is finished. Outcome: {outcome or 'n/a'}. Read the retrospective brief at "
                  f"{brief_path} and write the retrospective JSON `{out_json}` it describes. Reply DONE when the file "
                  f"is written.")
        res = runner.run(prompt, cwd=cwd, log_path=run_dir / "logs" / f"retro-{phase}-{attempt}.jsonl",
                         session_id=session_id, resume=True, label=f"retro {phase}-{attempt}", timeout_min=15)
        data = read_json(out_json) or extract_json(res.final_message)
    retro = normalize_retro(data, run_id=run_id, phase=phase, attempt=attempt, session_id=session_id)
    retro["via"], retro["outcome"] = via, outcome
    # Objective usage is merged in so a skill that was loaded but not rated still shows up.
    rated = {s["name"] for s in retro["skills_used"]}
    retro["skills_invoked_observed"] = agent_result.skill_names
    retro["skills_unrated"] = [s for s in agent_result.skill_names if s not in rated]
    write_json(out_json, retro)
    write_memory_note(vault, retro)
    return retro


# ====================================================================== vault (deterministic part)

def _fm(fields: dict) -> str:
    lines = ["---"]
    for k, v in fields.items():
        lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
    lines.append("---")
    return "\n".join(lines)


def _bullets(items: list, fmt=None) -> list[str]:
    if not items:
        return ["- _none_"]
    out = []
    for it in items:
        if fmt:
            out.append(fmt(it))
        elif isinstance(it, dict):
            title = it.get("title") or it.get("name") or ""
            rest = "; ".join(f"{k}: {v}" for k, v in it.items() if k not in ("title", "name") and v)
            out.append(f"- **{title}** — {rest}" if title else f"- {rest}")
        else:
            out.append(f"- {it}")
    return out


def write_memory_note(vault: Path, retro: dict) -> Path:
    path = vault / "Memory" / retro["run_id"] / f"{retro['phase']}-{retro['attempt']}.md"
    skills_fmt = (lambda s: f"- [[Skills/{s['name']}|{s['name']}]] helpful {s['helpful']:.0f}/5, "
                            f"{'worked' if s['worked'] else 'did NOT work'} — {s.get('notes', '')}")
    body = [
        _fm({"type": "memory", "run": retro["run_id"], "phase": retro["phase"], "attempt": retro["attempt"],
             "created": retro["created"], "tags": ["factory/memory", f"phase/{retro['phase']}"]}),
        f"# {retro['phase']} {retro['attempt']} — [[Runs/{retro['run_id']}|{retro['run_id']}]]", "",
        "## Learned", *_bullets(retro["learned"]), "",
        "## Reusable", *_bullets(retro["reusable"]), "",
        "## Not documented (should be)", *_bullets(retro["undocumented"]), "",
        "## Pitfalls", *_bullets(retro["pitfalls"]), "",
        "## Skills used", *_bullets(retro["skills_used"], skills_fmt), "",
        "## Skills wished for", *_bullets(retro["skills_wished"]), "",
    ]
    if retro.get("process_feedback"):
        body += ["## Process feedback", retro["process_feedback"], ""]
    return write_text(path, "\n".join(body))


def ensure_index(vault: Path) -> None:
    index = vault / "00 Index.md"
    if index.exists():
        return
    write_text(index, "\n".join([
        _fm({"type": "index", "tags": ["factory/index"]}),
        "# Software Factory knowledge vault", "",
        "Maintained by the factory librarian. Atomic notes link back to the runs that produced them.", "",
        "## Maps", "- [[Skills/Skills Report|Skills report]]", "", "## Learnings", "", "## Patterns", "",
        "## Pitfalls", "", "## Documentation gaps", "", "## Repositories", "", "## Runs", "",
    ]) + "\n")


def write_run_note(vault: Path, state: dict) -> Path:
    rid = state["run_id"]
    attempts = state.get("attempts", [])
    rows = ["| Phase | Attempt | Agent session | Result | Skills invoked |", "|---|---|---|---|---|"]
    for a in attempts:
        rows.append(f"| {a.get('phase')} | {a.get('attempt')} | `{(a.get('session_id') or '')[:8]}` | "
                    f"{'ok' if a.get('success') else 'failed' if a.get('success') is False else '—'} | "
                    f"{', '.join(f'[[Skills/{s}|{s}]]' for s in a.get('skills', [])) or '—'} |")
    memories = sorted((vault / "Memory" / rid).glob("*.md")) if (vault / "Memory" / rid).exists() else []
    pr = state.get("pr") or {}
    body = [
        _fm({"type": "run", "run": rid, "status": state.get("status"), "repo": state.get("repo"),
             "pr": pr.get("url"), "created": state.get("created"), "tags": ["factory/run", f"status/{state.get('status')}"]}),
        f"# Run {rid}", "", f"**Task:** {state.get('task', {}).get('title', '')}  ",
        f"**Source:** {state.get('task', {}).get('source', {}).get('type', '')}  ",
        f"**Status:** {state.get('status')} · replans {state.get('replan', 0)} · revisions {state.get('revision', 0)}  ",
        f"**PR:** {pr.get('url') or '—'}", "", "## Phases", *rows, "", "## Memories",
        *([f"- [[Memory/{rid}/{m.stem}|{m.stem}]]" for m in memories] or ["- _none_"]), "",
    ]
    if state.get("validation"):
        v = state["validation"]
        body += ["## Validation", f"{v.get('passed_count')}/{v.get('total')} checks passed — verdict **{v.get('verdict')}**", ""]
    return write_text(vault / "Runs" / f"{rid}.md", "\n".join(body))


def collect_memories(memory_root: Path, run_id: str) -> list[dict]:
    d = memory_root / run_id
    return [read_json(p) for p in sorted(d.glob("*.json"))] if d.exists() else []


def librarian_inputs(memory_root: Path, run_id: str, run_dir: Path) -> Path:
    """Bundle the run's memories into one file the librarian can read."""
    mems = collect_memories(memory_root, run_id)
    path = run_dir / "librarian-input.json"
    write_json(path, {"run_id": run_id, "memories": mems})
    return path


def read_task(run_dir: Path) -> str:
    return read_text(run_dir / "task.md", "") or ""
