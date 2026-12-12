"""End-to-end declarative engine tests using real git and programmable fake Copilot CLI."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from factory.config import load_config
from factory.orchestrator import start_run
from factory.vcs import Git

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
            state["_scratch_exists"] = (repo / "scratch_swarm_probe.tmp").exists() or (repo / "scratch_review_probe.tmp").exists()
            state["_head_sha"] = Git(repo).head()
            state["_app_py"] = (repo / "app.py").read_text(encoding="utf-8")
            state["_pr_body"] = (Path(cfg["home"]) / "runs" / state["run_id"] / "pr_body.md").read_text(encoding="utf-8") if (Path(cfg["home"]) / "runs" / state["run_id"] / "pr_body.md").exists() else ""
            return state, repo, calls

    def test_happy_path_converged_verify_and_worktree_cleanup(self) -> None:
        state, _, calls = self._run("happy")
        self.assertTrue(state["ctl"]["verified"])
        self.assertEqual(state["status"], "published")
        self.assertNotEqual(state["_head_sha"], state["base_sha"], "code changes must be committed")
        self.assertIn("int(a) + int(b)", state["_app_py"])
        self.assertFalse(state["_scratch_exists"], "swarm/review scratch files must be discarded")
        self.assertNotIn("Lean", state["_pr_body"])
        heads = [c["prompt_head"] for c in calls]
        self.assertTrue(any("step: swarm" in h for h in heads))
        self.assertTrue(any("step: review" in h for h in heads))

    def test_review_critical_loops_back_to_code_with_feedback_and_succeeds(self) -> None:
        state, _, _ = self._run("review_loop")
        self.assertTrue(state["ctl"]["verified"])
        self.assertEqual(state["ctl"]["review_loops"], 1)
        outcomes = [(h["stage"], h["outcome"], h["next"]) for h in state["history"]]
        self.assertIn(("verify", "critical", "code"), outcomes)
        self.assertIn(("verify", "ok", "publish"), outcomes)

    def test_bounded_review_loops_stops_infinite_critical_cycle(self) -> None:
        state, _, _ = self._run("always_critical", {"limits": {"max_review_loops": 1, "max_replans": 0}})
        self.assertFalse(state["ctl"]["verified"])
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["ctl"]["stage"], "done")

    def test_opt_in_stages_and_steps_can_be_disabled_in_spec(self) -> None:
        state, _, calls = self._run("happy", {
            "stages": {
                "design": {"enabled": False},
                "verify": {"steps": [
                    {"name": "validate", "enabled": True, "kind": "guardrails",
                     "guardrails": ["freeze", "protect_existing_tests", "diff_budget", "commands"]},
                    {"name": "swarm", "enabled": False},
                    {"name": "review", "enabled": False},
                ]},
            }
        })
        self.assertTrue(state["ctl"]["verified"])
        heads = [c["prompt_head"] for c in calls]
        self.assertFalse(any("Stage: design" in h for h in heads))
        self.assertFalse(any("step: swarm" in h for h in heads))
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
            lessons_file = home / "memory" / "Lessons.md"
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
            self.assertEqual(st1.get("learned"), {"global": True, "repo": True, "harness_idea": True})
            gtext = lessons_file.read_text(encoding="utf-8")
            self.assertIn("QUIRK_TEST_ENV_RESET", gtext)
            self.assertNotIn("OBSOLETE_BULLET", gtext)
            self.assertLessEqual(len(gtext), 80)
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


if __name__ == "__main__":
    unittest.main()
