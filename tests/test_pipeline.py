"""End-to-end declarative engine tests using real git and programmable fake Copilot CLI."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from factory.config import load_config
from factory.orchestrator import Factory, start_run
from factory.vcs import Git, Task

FAKE_SCRIPT = Path(__file__).resolve().parent / "fake_copilot.py"


def _make_fake_copilot(bin_dir: Path) -> str:
    if os.name == "nt":
        shim = bin_dir / "fake_copilot.cmd"
        shim.write_text(f'@"{sys.executable}" "{FAKE_SCRIPT}" %*\r\n', encoding="utf-8")
        return str(shim)
    shim = bin_dir / "fake_copilot"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_SCRIPT}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return str(shim)


def _setup_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    g = Git(repo)
    g._run("init")
    g._run("config", "user.email", "t@example.com")
    g._run("config", "user.name", "Test")
    (repo / "app.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    (repo / "test_existing.py").write_text("assert 1 + 1 == 2\n", encoding="utf-8")
    g._run("add", ".")
    g._run("commit", "-m", "init")
    return repo


class PipelineEndToEndTest(unittest.TestCase):
    def _run(self, scenario: str, overrides: dict | None = None) -> tuple[dict, Path, list[dict]]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _setup_repo(root)
            fake = _make_fake_copilot(root)
            log_file = root / "calls.jsonl"
            cfg = load_config(overrides={
                "home": str(root / "home"),
                "copilot": {"command": fake, "echo": False},
                "env": {"FAKE_SCENARIO": scenario, "FAKE_LOG": str(log_file)},
                **(overrides or {}),
            })
            state = start_run("Fix add(a, b) to return sum", cfg, repo_dir=repo, no_push=True, no_watch=True)
            calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()] if log_file.exists() else []
            # Snapshot worktree & pr_body before temp dir closes
            state["_scratch_exists"] = (repo / "scratch_review_probe.tmp").exists()
            state["_helper_exists"] = (repo / "helper.py").exists()
            state["_head_sha"] = Git(repo).head()
            state["_app_py"] = (repo / "app.py").read_text(encoding="utf-8")
            state["_plan_ids"] = [c["id"] for c in (json.loads((repo / ".factory/plan.json").read_text(encoding="utf-8")).get("checks", []))] if (repo / ".factory/plan.json").exists() else []
            state["_pr_body"] = (Path(cfg["home"]) / "runs" / state["run_id"] / "pr_body.md").read_text(encoding="utf-8") if (Path(cfg["home"]) / "runs" / state["run_id"] / "pr_body.md").exists() else ""
            return state, repo, calls

    def test_happy_path_converged_verify_and_worktree_cleanup(self) -> None:
        state, _, calls = self._run("happy")
        self.assertTrue(state["ctl"]["verified"])
        self.assertEqual(state["status"], "published")
        self.assertNotEqual(state["_head_sha"], state["base_sha"], "code changes must be committed")
        self.assertIn("int(a) + int(b)", state["_app_py"])
        self.assertFalse(state["_scratch_exists"], "review scratch files must be discarded")
        self.assertNotIn("Lean", state["_pr_body"])
        heads = [c["prompt_head"] for c in calls]
        self.assertTrue(any("step: review" in h for h in heads))
        # End-of-run telemetry tracks cumulative time, tokens, AI credits, and phase distribution
        self.assertGreaterEqual(state.get("elapsed_sec", -1), 0)
        usage = state.get("usage") or {}
        self.assertAlmostEqual(usage["total"]["ai_credits"], 10.5, places=2)
        self.assertEqual(usage["total"]["input_tokens"], 67_000)
        self.assertEqual(usage["total"]["output_tokens"], 2_000)
        phases = {p["phase"]: p for p in usage["by_phase"]}
        self.assertEqual(set(phases), {"design", "acceptance", "code", "verify-review", "learn"})
        self.assertAlmostEqual(sum(p["credits_pct"] for p in phases.values()), 100.0, delta=0.5)
        self.assertAlmostEqual(sum(p["tokens_pct"] for p in phases.values()), 100.0, delta=0.5)

    def test_review_critical_loops_back_to_code_with_feedback_and_succeeds(self) -> None:
        state, _, _ = self._run("review_loop")
        self.assertTrue(state["ctl"]["verified"])
        self.assertEqual(state["ctl"]["review_loops"], 1)
        outcomes = [(h["stage"], h["outcome"], h["next"]) for h in state["history"]]
        self.assertIn(("verify", "critical", "code"), outcomes)
        self.assertIn(("verify", "ok", "compact-pr"), outcomes)
        self.assertIn(("compact-pr", "ok", "publish"), outcomes)

    def test_compact_pr_shrinks_and_prunes_non_goal_check_or_rolls_back_safely(self) -> None:
        # 1) Compact removes bloated helper + dead non-goal check while keeping goal/guard checks passing
        s_ok, _, _ = self._run("compact_pr_shrink", {"stages": {"compact-pr": {"min_prod_lines": 5}}})
        self.assertTrue(s_ok["ctl"]["verified"])
        self.assertEqual(s_ok["status"], "published")
        self.assertFalse(s_ok["_helper_exists"])
        self.assertIn("int(a) + int(b)", s_ok["_app_py"])
        self.assertEqual(s_ok["_plan_ids"], ["goal-add", "existing-guard"])
        cp_ok = s_ok.get("compact_pr") or {}
        self.assertEqual(cp_ok.get("status"), "compacted")
        self.assertTrue(cp_ok.get("worked"))
        self.assertGreater(cp_ok.get("net_prod_lines", 0), 0)
        self.assertGreaterEqual(cp_ok.get("net_prod_files", 0), 1)

        # 2) Broken compact rolls back to verified snapshot and still publishes verified=True
        s_rb, _, _ = self._run("compact_pr_break", {"stages": {"compact-pr": {"min_prod_lines": 5}}})
        self.assertTrue(s_rb["ctl"]["verified"])
        self.assertEqual(s_rb["status"], "published")
        self.assertTrue(s_rb["_helper_exists"], "verified snapshot must be restored on rollback")
        self.assertIn("helper.sum_vals", s_rb["_app_py"])
        self.assertIn("unit-helper", s_rb["_plan_ids"])
        self.assertTrue(any(h["stage"] == "compact-pr" and h["effect"] == "rollback" for h in s_rb["history"]))
        cp_rb = s_rb.get("compact_pr") or {}
        self.assertEqual(cp_rb.get("status"), "rolled_back")
        self.assertFalse(cp_rb.get("worked"))
        self.assertEqual(cp_rb.get("net_prod_lines"), 0)

    def test_bounded_review_loops_stops_infinite_critical_cycle(self) -> None:
        state, _, _ = self._run("always_critical", {"limits": {"max_review_loops": 1, "max_replans": 0}})
        self.assertFalse(state["ctl"]["verified"])
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["ctl"]["stage"], "done")

    def test_review_minor_loops_once_then_ignores_subsequent_minor(self) -> None:
        state, _, calls = self._run("always_minor")
        self.assertTrue(state["ctl"]["verified"])
        self.assertEqual(state["ctl"]["stage"], "done")
        self.assertEqual(state["ctl"]["review_loops"], 1)
        verify_steps = [(h["outcome"], h["next"], h["review_loops"]) for h in state["history"] if h["stage"] == "verify"]
        self.assertEqual(verify_steps, [("minor", "code", 0), ("minor", "compact-pr", 1)])
        code_calls = [c for c in calls if c["prompt_head"].startswith("# Stage: code")]
        self.assertEqual(len(code_calls), 2)

    def test_opt_in_stages_and_steps_can_be_disabled_in_spec(self) -> None:
        state, _, calls = self._run("happy", {
            "stages": {
                "design": {"enabled": False},
                "verify": {"steps": [
                    {"name": "validate", "enabled": True, "kind": "guardrails",
                     "guardrails": ["freeze", "protect_existing_tests", "diff_budget", "commands"]},
                    {"name": "review", "enabled": False},
                ]},
            }
        })
        self.assertTrue(state["ctl"]["verified"])
        heads = [c["prompt_head"] for c in calls]
        self.assertFalse(any("Stage: design" in h for h in heads))
        self.assertFalse(any("step: review" in h for h in heads))

    def test_session_wall_clock_timebound_enforced(self) -> None:
        state, _, _ = self._run("timeout", {"limits": {"session_timeout_min": 0.015}})
        self.assertFalse(state["ctl"]["verified"])
        self.assertEqual(state["ctl"]["stage"], "done")
        self.assertTrue(any(h["outcome"] == "timeout" for h in state["history"]))

    def test_self_learning_persists_lessons_and_feeds_next_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = _make_fake_copilot(root)
            home = root / "home"
            # Seed an obsolete bullet to verify delta removal preserves non-matching entries
            lessons_file = home / "memory" / "global" / "setup.md"
            lessons_file.parent.mkdir(parents=True, exist_ok=True)
            lessons_file.write_text("- OBSOLETE_BULLET\n", encoding="utf-8")

            # Run 1 applies bounded global/repo deltas, records harness idea & telemetry
            repo1 = _setup_repo(root / "r1")
            log1 = root / "calls1.jsonl"
            cfg1 = load_config(overrides={
                "home": str(home),
                "memory": {"max_chars": 80, "max_repo_chars": 80},
                "copilot": {"command": fake, "echo": False},
                "env": {"FAKE_SCENARIO": "happy", "FAKE_LOG": str(log1)},
            })
            st1 = start_run("Fix add(a, b) to return sum", cfg1, repo_dir=repo1, no_push=True, no_watch=True)
            self.assertTrue(st1["ctl"]["verified"])
            self.assertEqual(st1.get("learned"), {
                "global": ["setup"],
                "repo": ["setup", "domain"],
                "harness_idea": True,
            })
            calls1 = [json.loads(ln) for ln in log1.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(c["prompt_head"].startswith("# Stage: learn") and c["learn_has_artifacts"] for c in calls1))
            gtext = lessons_file.read_text(encoding="utf-8")
            self.assertIn("QUIRK_TEST_ENV_RESET", gtext)
            self.assertNotIn("DOMAIN_INVARIANT", gtext)
            self.assertNotIn("OBSOLETE_BULLET", gtext)
            self.assertLessEqual(len(gtext), 80)
            r_setup = (home / "memory" / "repos" / "repo" / "setup.md").read_text(encoding="utf-8")
            r_domain = (home / "memory" / "repos" / "repo" / "domain.md").read_text(encoding="utf-8")
            self.assertIn("test_existing.py", r_setup)
            self.assertNotIn("DOMAIN_INVARIANT", r_setup)
            self.assertIn("DOMAIN_INVARIANT", r_domain)
            self.assertNotIn("test_existing.py", r_domain)
            # Stage-aware filtering keeps setup/Windows quirks out of domain/code-only stages (compact-pr, respond)
            f_chk = Factory(cfg1, repo1, Task("t", "g", "inline"), state=st1, no_push=True, no_watch=True)
            compact_mem = f_chk._load_lessons("compact-pr")[2]
            self.assertIn("DOMAIN_INVARIANT", compact_mem)
            self.assertNotIn("QUIRK_TEST_ENV_RESET", compact_mem)
            self.assertNotIn("test_existing.py", compact_mem)
            self.assertIn("Cache repeated baseline checks.", (home / "memory" / "improvements.md").read_text(encoding="utf-8"))

            # Run 2 in same home receives learned lessons; disabling learn skips LLM hook but still writes telemetry
            repo2 = _setup_repo(root / "r2")
            log2 = root / "calls2.jsonl"
            cfg2 = load_config(overrides={
                "home": str(home),
                "stages": {"learn": {"enabled": False}},
                "copilot": {"command": fake, "echo": False},
                "env": {"FAKE_SCENARIO": "happy", "FAKE_LOG": str(log2)},
            })
            st2 = start_run("Fix add(a, b) again", cfg2, repo_dir=repo2, no_push=True, no_watch=True)
            self.assertTrue(st2["ctl"]["verified"])
            self.assertNotIn("learned", st2)
            calls2 = [json.loads(ln) for ln in log2.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(c["prompt_head"].startswith("# Stage: design") and c["has_learned_marker"] for c in calls2))
            self.assertFalse(any(c["prompt_head"].startswith("# Stage: learn") for c in calls2))
            telemetry = [json.loads(ln) for ln in (home / "memory" / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(telemetry), 2)
            self.assertTrue(all(t["verified"] for t in telemetry))

    def test_verify_stall_routes_to_acceptance_and_review_crash_retries_in_place(self) -> None:
        # 1) Zero-diff retry with unchanged failing frozen check routes directly to acceptance (not design)
        state, _, calls = self._run("plan_defect_stall")
        self.assertTrue(state["ctl"]["verified"])
        self.assertTrue(any(h["stage"] == "verify" and h["outcome"] == "plan_defect" and h["next"] == "acceptance" for h in state["history"]))
        design_calls = [c for c in calls if c["prompt_head"].startswith("# Stage: design")]
        acc_calls = [c for c in calls if c["prompt_head"].startswith("# Stage: acceptance")]
        self.assertEqual(len(design_calls), 1)
        self.assertEqual(len(acc_calls), 2)

        # 2) verify.review process crash retries in-place without bouncing back to code
        st2, _, calls2 = self._run("review_crash_once")
        self.assertTrue(st2["ctl"]["verified"])
        code_calls = [c for c in calls2 if c["prompt_head"].startswith("# Stage: code")]
        rev_calls = [c for c in calls2 if c["prompt_head"].startswith("# Stage: verify (step: review")]
        self.assertEqual(len(code_calls), 1)
        self.assertEqual(len(rev_calls), 2)


if __name__ == "__main__":
    unittest.main()
