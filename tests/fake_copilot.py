"""Programmable fake Copilot CLI used by end-to-end pipeline tests."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def _emit(ev_type: str, data: dict) -> None:
    print(json.dumps({"type": ev_type, "data": data}), flush=True)


def main() -> int:
    prompt = sys.stdin.read()
    cwd = Path.cwd()
    scenario = os.environ.get("FAKE_SCENARIO", "happy")
    log_path = os.environ.get("FAKE_LOG")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "argv": sys.argv[1:],
                "prompt_head": prompt.splitlines()[0] if prompt else "",
                "has_learned_marker": "QUIRK_TEST_ENV_RESET" in prompt,
            }) + "\n")

    if scenario == "timeout":
        time.sleep(2.5)
        _emit("assistant.message", {"content": "late"})
        return 0

    head = prompt.splitlines()[0] if prompt else ""
    fdir = cwd / ".factory"
    fdir.mkdir(exist_ok=True)
    _emit("tool.execution_start", {"toolName": "edit"})

    if head.startswith("# Stage: design"):
        (fdir / "design.md").write_text("# Design\nImplement add(a, b) cleanly.\n", encoding="utf-8")
        _emit("assistant.message", {"content": "Design written."})
        return 0

    if head.startswith("# Stage: acceptance"):
        (cwd / "test_goal.py").write_text(
            "import app\nassert app.add(2, 3) == 5, 'add failed'\n", encoding="utf-8"
        )
        plan = {
            "freeze_paths": [".factory/plan.json", "test_goal.py"],
            "checks": [
                {"id": "goal-add", "cmd": f'"{sys.executable}" test_goal.py', "goal": True, "expect_baseline": "fail"},
                {"id": "existing-guard", "cmd": f'"{sys.executable}" test_existing.py', "kind": "regression",
                 "guard": True, "expect_baseline": "pass"},
            ],
        }
        (fdir / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
        _emit("assistant.message", {"content": "Acceptance plan written."})
        return 0

    if head.startswith("# Stage: code"):
        state_file = fdir / "fake_code_runs.txt"
        n = int(state_file.read_text(encoding="utf-8")) + 1 if state_file.exists() else 1
        state_file.write_text(str(n), encoding="utf-8")
        # In review_loop scenario, first code pass fixes add() but leaves edge bug caught by review; second pass fixes it
        if scenario == "review_loop" and n == 1:
            (cwd / "app.py").write_text("def add(a, b):\n    return a + b  # TODO_SHARED_BUG\n", encoding="utf-8")
        else:
            (cwd / "app.py").write_text("def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8")
        _emit("assistant.message", {"content": f"Code attempt {n} complete."})
        return 0

    if head.startswith("# Stage: verify (step: swarm"):
        # Create a throwaway scratch file outside .factory/ to verify engine cleans worktree!
        (cwd / "scratch_swarm_probe.tmp").write_text("temporary probe\n", encoding="utf-8")
        (fdir / "swarm.md").write_text("# Swarm Report\nTested boundaries, shared paths, and predefined checks.\n", encoding="utf-8")
        _emit("assistant.message", {"content": "Swarm complete."})
        return 0

    if head.startswith("# Stage: verify (step: review"):
        (cwd / "scratch_review_probe.tmp").write_text("should be discarded\n", encoding="utf-8")
        code_text = (cwd / "app.py").read_text(encoding="utf-8") if (cwd / "app.py").exists() else ""
        has_bug = "TODO_SHARED_BUG" in code_text or scenario == "always_critical"
        verdict = "critical" if has_bug else "approve"
        review = {
            "verdict": verdict,
            "summary": "Shared-path bug found; loop back to code." if has_bug else "All 6 review dimensions passed.",
            "checks": {
                "language_specifics": "pass",
                "coding_standards": "pass",
                "repo_guidelines": "pass",
                "predefined_validations": "pass",
                "stress_and_shared_paths": "critical: shared bug" if has_bug else "pass",
            },
            "critical": [{"area": "stress_and_shared_paths", "location": "app.py:2", "detail": "Remove TODO_SHARED_BUG and coerce inputs"}] if has_bug else [],
            "comments": ["Looks clean."],
        }
        (fdir / "review.json").write_text(json.dumps(review, indent=2), encoding="utf-8")
        _emit("assistant.message", {"content": json.dumps(review)})
        return 0

    if head.startswith("# Stage: learn"):
        learned = {
            "global_add": ["When running on Windows -> use QUIRK_TEST_ENV_RESET"],
            "global_remove": ["OBSOLETE_BULLET"],
            "repo_add": ["When validating -> run python test_existing.py"],
            "repo_remove": [],
            "harness_idea": "Cache repeated baseline checks.",
        }
        (fdir / "state").mkdir(parents=True, exist_ok=True)
        (fdir / "state/learn.json").write_text(json.dumps(learned), encoding="utf-8")
        _emit("assistant.message", {"content": json.dumps(learned)})
        return 0

    _emit("assistant.message", {"content": '{"action": "reply", "reply": "Done."}'})
    return 0


if __name__ == "__main__":
    sys.exit(main())
