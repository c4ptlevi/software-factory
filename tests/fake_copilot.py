"""Programmable fake Copilot CLI used by end-to-end pipeline tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def _emit(ev_type: str, data: dict) -> None:
    print(json.dumps({"type": ev_type, "data": data}), flush=True)


def _finish(stage_nano_aiu: int, in_tok: int, out_tok: int, cache_tok: int = 0) -> int:
    _emit("session.usage_checkpoint", {"totalNanoAiu": stage_nano_aiu, "totalPremiumRequests": 1})
    print(json.dumps({
        "type": "result", "sessionId": "fake-sid", "exitCode": 0,
        "usage": {"premiumRequests": 1, "totalNanoAiu": stage_nano_aiu,
                  "inputTokens": in_tok, "outputTokens": out_tok, "cacheReadTokens": cache_tok,
                  "sessionDurationMs": 1200},
    }), flush=True)
    return 0


def main() -> int:
    prompt = sys.stdin.read()
    cwd = Path.cwd()
    scenario = os.environ.get("FAKE_SCENARIO", "happy")
    log_path = os.environ.get("FAKE_LOG")
    review_info: dict = {}
    if prompt.startswith("# Stage: verify (step: review"):
        # Record the repo state the reviewer actually sees (before it writes any throwaway probe)
        def _git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True).stdout
        review_info = {
            "review_prompt": prompt,
            "review_head": _git("rev-parse", "HEAD").strip(),
            "review_status": _git("status", "--porcelain", "-uall").splitlines(),
        }
        if os.environ.get("FAKE_HOME"):
            # Persisted run state as seen while verify.review is running
            review_info["review_saved_validated_sha"] = [
                json.loads(p.read_text(encoding="utf-8")).get("validated_sha")
                for p in sorted(Path(os.environ["FAKE_HOME"]).glob("runs/*/state.json"))
            ]
    if log_path:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "argv": sys.argv[1:],
                "prompt_head": prompt.splitlines()[0] if prompt else "",
                "has_learned_marker": "QUIRK_TEST_ENV_RESET" in prompt,
                **review_info,
                "learn_has_artifacts": (
                    "Implement add(a, b) cleanly." in prompt
                    and '"first_verify": {"ok": 1}' in prompt
                    and '"cached_input_pct"' in prompt
                    and "goal-add" in prompt
                    and "All 6 review dimensions passed." in prompt
                    and "RESEARCH_NOTE_MARKER" in prompt
                    and "WEB_RESEARCH_FINDING" in prompt
                ),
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
        _emit("tool.execution_start", {"toolCallId": "doc-1", "toolName": "context7-query_docs", "mcpServerName": "context7",
                                       "arguments": {"query": "python int addition coercion"}})
        _emit("tool.execution_complete", {"toolCallId": "doc-1", "success": True, "result": {"content": "WEB_RESEARCH_FINDING: use int() coercion"}})
        (fdir / "design.md").write_text("# Design\nImplement add(a, b) cleanly.\n", encoding="utf-8")
        (fdir / "research.md").write_text("# Research\nRESEARCH_NOTE_MARKER: verified coercion semantics.\n", encoding="utf-8")
        _emit("assistant.message", {"content": "Design written.", "outputTokens": 400})
        return _finish(2_000_000_000, 12_000, 400, 8_000)

    if head.startswith("# Stage: acceptance"):
        acc_file = fdir / "fake_acc_runs.txt"
        an = int(acc_file.read_text(encoding="utf-8")) + 1 if acc_file.exists() else 1
        acc_file.write_text(str(an), encoding="utf-8")
        if scenario == "plan_defect_stall" and an == 1:
            (cwd / "test_goal.py").write_text(
                "import app\nassert app.add(2, 3) == 999, 'broken frozen check'\n", encoding="utf-8"
            )
        else:
            (cwd / "test_goal.py").write_text(
                "import app\nassert app.add(2, 3) == 5, 'add failed'\n", encoding="utf-8"
            )
        checks = [
            {"id": "goal-add", "cmd": f'"{sys.executable}" test_goal.py', "goal": True, "expect_baseline": "fail",
             "reproduction": prompt.split("## Original Goal\n", 1)[1].strip().splitlines()[0],
             "expected": "add(2, 3) returns 5",
             "description": "Adding 2 and 3 returns 5"},
            {"id": "existing-guard", "cmd": f'"{sys.executable}" test_existing.py', "kind": "regression",
             "guard": True, "expect_baseline": "pass"},
        ]
        freeze_paths = [".factory/plan.json", "test_goal.py"]
        if scenario in ("compact_pr_shrink", "compact_pr_break"):
            (cwd / "test_helper.py").write_text(
                "import helper\nassert helper.sum_vals(2, 3) == 5\n", encoding="utf-8"
            )
            checks.append({"id": "unit-helper", "cmd": f'"{sys.executable}" test_helper.py', "expect_baseline": "fail"})
            freeze_paths.append("test_helper.py")
        plan = {"freeze_paths": freeze_paths, "checks": checks}
        (fdir / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
        _emit("assistant.message", {"content": "Acceptance plan written.", "outputTokens": 300})
        return _finish(1_500_000_000, 10_000, 300, 6_000)

    if head.startswith("# Stage: code"):
        state_file = fdir / "fake_code_runs.txt"
        n = int(state_file.read_text(encoding="utf-8")) + 1 if state_file.exists() else 1
        state_file.write_text(str(n), encoding="utf-8")
        # In review_loop scenario, first code pass fixes add() but leaves edge bug caught by review; second pass fixes it
        if scenario == "review_loop" and n == 1:
            (cwd / "app.py").write_text("def add(a, b):\n    return a + b  # TODO_SHARED_BUG\n", encoding="utf-8")
        elif scenario in ("compact_pr_shrink", "compact_pr_break"):
            (cwd / "helper.py").write_text(
                "# bloated wrapper\n" + "\n".join(f"_UNUSED_{i} = {i}" for i in range(10)) +
                "\ndef sum_vals(a, b):\n    return int(a) + int(b)\n", encoding="utf-8"
            )
            (cwd / "app.py").write_text("import helper\ndef add(a, b):\n    return helper.sum_vals(a, b)\n", encoding="utf-8")
        else:
            (cwd / "app.py").write_text("def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8")
        _emit("assistant.message", {"content": f"Code attempt {n} complete.", "outputTokens": 600})
        return _finish(4_000_000_000, 25_000, 600, 18_000)

    if head.startswith("# Stage: compact-pr"):
        if scenario == "compact_pr_shrink":
            (cwd / "helper.py").unlink(missing_ok=True)
            (cwd / "test_helper.py").unlink(missing_ok=True)
            (cwd / "app.py").write_text("def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8")
            plan = json.loads((fdir / "plan.json").read_text(encoding="utf-8"))
            plan["checks"] = [c for c in plan["checks"] if c["id"] != "unit-helper"]
            plan["freeze_paths"] = [p for p in plan["freeze_paths"] if p != "test_helper.py"]
            (fdir / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
            _emit("assistant.message", {"content": "Removed helper.py and pruned non-goal unit-helper check.", "outputTokens": 250})
        elif scenario == "compact_pr_break":
            (cwd / "helper.py").unlink(missing_ok=True)
            (cwd / "app.py").write_text("def add(a, b):\n    return 999\n", encoding="utf-8")
            _emit("assistant.message", {"content": "Over-aggressive shrink that breaks add().", "outputTokens": 250})
        else:
            _emit("assistant.message", {"content": "Already minimal.", "outputTokens": 150})
        return _finish(1_000_000_000, 8_000, 250, 5_000)

    if head.startswith("# Stage: verify (step: review"):
        if scenario == "review_crash_once":
            rc_file = fdir / "fake_review_runs.txt"
            rn = int(rc_file.read_text(encoding="utf-8")) + 1 if rc_file.exists() else 1
            rc_file.write_text(str(rn), encoding="utf-8")
            if rn == 1:
                print("simulated review crash", file=sys.stderr)
                return 1
        # Create a throwaway scratch file outside .factory/ to verify engine cleans worktree!
        (cwd / "scratch_review_probe.tmp").write_text("should be discarded\n", encoding="utf-8")
        code_text = (cwd / "app.py").read_text(encoding="utf-8") if (cwd / "app.py").exists() else ""
        has_bug = "TODO_SHARED_BUG" in code_text or scenario == "always_critical"
        verdict = "critical" if has_bug else ("minor" if scenario == "always_minor" else "approve")
        review = {
            "verdict": verdict,
            "resolution": {"status": "resolved", "observations": {"goal-add": "add(2, 3) returned 5"}},
            "pr": {"summary": "Return the sum instead of a constant.", "decisions": ["Use native addition."],
                   "results": "Adding 2 and 3 now returns 5."},
            "summary": (
                "Shared-path bug found; loop back to code." if has_bug else
                ("Minor polish items found." if verdict == "minor" else "All 6 review dimensions passed.")
            ),
            "checks": {
                "language_specifics": "pass",
                "coding_standards": "minor — tighten docstring" if verdict == "minor" else "pass",
                "repo_guidelines": "pass",
                "predefined_validations": "pass",
                "stress_and_shared_paths": "critical: shared bug" if has_bug else "pass",
                "docs_and_claims": "pass",
            },
            "critical": [{"area": "stress_and_shared_paths", "location": "app.py:2", "detail": "Remove TODO_SHARED_BUG and coerce inputs"}] if has_bug else [],
            "minor": [{"area": "coding_standards", "location": "app.py:1", "detail": "Add brief docstring"}] if verdict == "minor" else [],
            "comments": ["Looks clean."],
        }
        (fdir / "review.json").write_text(json.dumps(review, indent=2), encoding="utf-8")
        _emit("assistant.message", {"content": json.dumps(review), "outputTokens": 500})
        return _finish(2_500_000_000, 15_000, 500, 10_000)

    if head.startswith("# Stage: learn"):
        learned = {
            "global_add": {"setup": ["When running on Windows -> use QUIRK_TEST_ENV_RESET"]},
            "global_remove": {"setup": ["OBSOLETE_BULLET"]},
            "repo_add": {
                "setup": ["When validating -> run python test_existing.py"],
                "domain": ["When adding -> preserve DOMAIN_INVARIANT"],
            },
            "repo_remove": {},
            "harness_idea": "Cache repeated baseline checks.",
        }
        (fdir / "state").mkdir(parents=True, exist_ok=True)
        (fdir / "state/learn.json").write_text(json.dumps(learned), encoding="utf-8")
        _emit("assistant.message", {"content": json.dumps(learned), "outputTokens": 200})
        return _finish(500_000_000, 5_000, 200, 3_000)

    _emit("assistant.message", {"content": '{"action": "reply", "reply": "Done."}', "outputTokens": 100})
    return _finish(500_000_000, 4_000, 100, 2_000)


if __name__ == "__main__":
    sys.exit(main())
