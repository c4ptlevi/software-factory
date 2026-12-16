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
        self.assertIn("Return the sum instead of a constant.", state["_pr_body"])
        self.assertIn("Use native addition.", state["_pr_body"])
        self.assertIn("Adding 2 and 3 returns 5 | Failed | Passed", state["_pr_body"])
        self.assertIn("GitHub Copilot CLI", state["_pr_body"])
        self.assertIn("implementation", state["_pr_body"])
        self.assertNotIn("Verdict", state["_pr_body"])
        self.assertEqual(state["published_artifacts"]["review_verdict"], "approve")
        heads = [c["prompt_head"] for c in calls]
        self.assertTrue(any("step: review" in h for h in heads))
        # End-of-run telemetry tracks cumulative time, tokens, AI credits, and phase distribution
        self.assertGreaterEqual(state.get("elapsed_sec", -1), 0)
        usage = state.get("usage") or {}
        diag = usage["diagnostics"]
        self.assertEqual(diag["first_verify"], {"ok": 1})
        self.assertEqual(diag["rework_attempts"], 0)
        self.assertGreater(diag["checks"]["baseline"], 0)
        self.assertEqual(diag["problems"], {})  # Expected red baseline is not a defect.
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
        diag = state["usage"]["diagnostics"]
        self.assertEqual(diag["first_verify"], {"critical": 1})
        self.assertEqual(diag["recovered"], 1)
        self.assertEqual(diag["rework_by_stage"], {"code": 1, "verify": 1})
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
            for state in (st1, st2):
                run = home / "runs" / state["run_id"]
                obs = json.loads((run / "observations.json").read_text(encoding="utf-8"))
                self.assertEqual(obs["diagnostics"], state["usage"]["diagnostics"])
                self.assertNotIn("timeline", obs["diagnostics"])
                self.assertEqual(obs["total"]["sessions"], len(calls1) - int(state is st2))
                events = [json.loads(line) for line in (run / obs["events"]).read_text(encoding="utf-8").splitlines()]
                self.assertEqual(events, state["history"])
            calls2 = [json.loads(ln) for ln in log2.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(c["prompt_head"].startswith("# Stage: design") and c["has_learned_marker"] for c in calls2))
            self.assertFalse(any(c["prompt_head"].startswith("# Stage: learn") for c in calls2))
            telemetry = [json.loads(ln) for ln in (home / "memory" / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(telemetry), 2)
            self.assertTrue(all(t["verified"] for t in telemetry))

    def test_verify_stall_routes_to_acceptance_and_review_crash_retries_in_place(self) -> None:
        # 1) Zero-diff retry with unchanged failing frozen check routes directly to acceptance (not design)
        state, _, calls = self._run("plan_defect_stall")
        diag = state["usage"]["diagnostics"]
        history = state["history"]
        stalled = next(r["trace"] for r in history if r["outcome"] == "plan_defect")
        previous = history[stalled["retry_of"] - 1]["trace"]
        self.assertEqual(previous["tree"], stalled["tree"])
        self.assertEqual(history[stalled["attempt_id"]]["trace"]["triggered_by"], stalled["attempt_id"])
        self.assertTrue(diag["repeated"])
        self.assertGreater(stalled["checks"]["cached_failures"], 0)
        self.assertNotIn("broken frozen check", json.dumps(diag))
        self.assertTrue(state["ctl"]["verified"])
        self.assertTrue(any(h["stage"] == "verify" and h["outcome"] == "plan_defect" and h["next"] == "acceptance" for h in state["history"]))
        design_calls = [c for c in calls if c["prompt_head"].startswith("# Stage: design")]
        acc_calls = [c for c in calls if c["prompt_head"].startswith("# Stage: acceptance")]
        self.assertEqual(len(design_calls), 1)
        self.assertEqual(len(acc_calls), 2)

        # 2) verify.review process crash retries in-place without bouncing back to code
        st2, _, calls2 = self._run("review_crash_once")
        logs = next(h["trace"]["session_logs"] for h in st2["history"] if h["stage"] == "verify")
        self.assertEqual(len(set(logs)), 2)
        self.assertTrue(st2["ctl"]["verified"])
        code_calls = [c for c in calls2 if c["prompt_head"].startswith("# Stage: code")]
        rev_calls = [c for c in calls2 if c["prompt_head"].startswith("# Stage: verify (step: review")]
        self.assertEqual(len(code_calls), 1)
        self.assertEqual(len(rev_calls), 2)


class ValidateCheckpointCommitTest(unittest.TestCase):
    """verify.validate commits a checkpoint (excluding .factory/) and verify.review reviews that latest commit."""

    def _run_inspect(self, scenario: str, overrides: dict | None = None,
                     resume_from: str | None = None) -> tuple[dict, dict, list[dict]]:
        from factory.orchestrator import resume_run

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _setup_repo(root)
            fake = _make_fake_copilot(root)
            log_file = root / "calls.jsonl"
            cfg = load_config(overrides={
                "home": str(root / "home"),
                "copilot": {"command": fake, "echo": False},
                "env": {"FAKE_SCENARIO": scenario, "FAKE_LOG": str(log_file), "FAKE_HOME": str(root / "home")},
                **(overrides or {}),
            })
            state = start_run("Fix add(a, b) to return sum", cfg, repo_dir=repo, no_push=True, no_watch=True)
            g = Git(repo)
            first = {"state": state, "head": g.head(), "n_calls": 0}
            if resume_from:
                # Simulate an older state.json that predates the optional `validated_sha` key
                sfile = Path(cfg["home"]) / "runs" / state["run_id"] / "state.json"
                old = json.loads(sfile.read_text(encoding="utf-8"))
                old.pop("validated_sha", None)
                sfile.write_text(json.dumps(old), encoding="utf-8")
                first["n_calls"] = len(log_file.read_text(encoding="utf-8").splitlines())
                state = resume_run(state["run_id"], cfg, from_stage=resume_from, no_push=True, no_watch=True)
            calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()][first["n_calls"]:]
            base = state["base_sha"]
            commits = g._run("rev-list", "--reverse", f"{base}..HEAD").split()
            vsha = state.get("validated_sha")
            info = {
                "first_head": first["head"],
                "head": g.head(),
                "commits": commits,
                "parents": {c: g._run("rev-parse", f"{c}^") for c in commits},
                "branch_files": sorted(set(g._run("log", "--name-only", "--format=", f"{base}..HEAD").split())),
                "dirty": Git(repo, cfg["publish"]["exclude_from_commit"]).changed_files(),
                "validated_files": g._run("show", "--name-only", "--format=", vsha).split() if vsha else [],
                "helper_exists": (repo / "helper.py").exists(),
                "scratch_exists": (repo / "scratch_review_probe.tmp").exists(),
            }
            ex = Git(repo, cfg["publish"]["exclude_from_commit"])
            reviews = [c for c in calls if c["prompt_head"].startswith("# Stage: verify (step: review")]
            for rv in reviews:
                rv["review_dirty"] = [ln for ln in rv.get("review_status", [])
                                      if not ex._is_excluded(ln[3:].split(" -> ")[-1].strip().strip('"'))]
            return state, info, reviews

    def _assert_published_clean(self, state: dict, info: dict) -> None:
        self.assertTrue(state["ctl"]["verified"])
        self.assertEqual(state["status"], "published")
        self.assertEqual(state["published_sha"], info["head"])
        self.assertEqual(info["dirty"], [], "nothing outside .factory/ may be left uncommitted")
        self.assertFalse(info["scratch_exists"], "review probes must be discarded")
        self.assertFalse([p for p in info["branch_files"] if p.startswith(".factory/")], ".factory/ must never be committed")

    def test_validate_pass_commits_checkpoint_before_review_and_review_sees_latest_commit(self) -> None:
        state, info, reviews = self._run_inspect("happy")
        self._assert_published_clean(state, info)
        self.assertEqual(len(reviews), 1)
        rv = reviews[0]
        sha = rv["review_head"]
        self.assertNotEqual(sha, state["base_sha"], "verify.validate must commit before verify.review starts")
        self.assertIn(sha, info["commits"])
        self.assertEqual(state.get("validated_sha"), sha)
        self.assertEqual(rv.get("review_saved_validated_sha"), [sha],
                         "validated_sha must be persisted to state.json before verify.review starts")
        self.assertEqual(rv["review_dirty"], [],
                         "worktree must have no dirty non-.factory files when verify.review starts")
        self.assertEqual(sorted(info["validated_files"]), ["app.py", "test_goal.py"])
        prompt = rv["review_prompt"]
        self.assertIn(sha[:7], prompt)
        self.assertIn("latest commit", prompt.lower())
        self.assertIn("diff --git a/app.py b/app.py", prompt)
        self.assertIn("+    return int(a) + int(b)", prompt)
        self.assertIn("- app.py", prompt.splitlines())

    def test_review_loop_commits_incremental_fix_and_reviews_only_latest_commit(self) -> None:
        state, info, reviews = self._run_inspect("review_loop")
        self._assert_published_clean(state, info)
        self.assertEqual(state["ctl"]["review_loops"], 1)
        self.assertEqual(len(reviews), 2)
        c1, c2 = reviews[0]["review_head"], reviews[1]["review_head"]
        self.assertNotEqual(c1, state["base_sha"])
        self.assertNotEqual(c2, c1, "loop 2 verify.validate must create a new commit")
        self.assertEqual(info["parents"][c2], c1, "non-resetting loop: fix is committed on top of C1")
        self.assertEqual(state.get("validated_sha"), c2)
        p1, p2 = reviews[0]["review_prompt"], reviews[1]["review_prompt"]
        self.assertIn(c1[:7], p1)
        self.assertIn("diff --git a/test_goal.py", p1)
        self.assertIn("+    return a + b  # TODO_SHARED_BUG", p1)
        self.assertIn(c2[:7], p2)
        self.assertIn("latest commit", p2.lower())
        self.assertIn("diff --git a/app.py b/app.py", p2)
        self.assertIn("-    return a + b  # TODO_SHARED_BUG", p2)
        self.assertIn("+    return int(a) + int(b)", p2)
        self.assertNotIn("diff --git a/test_goal.py", p2, "files only touched in C1 must not be re-shown")
        self.assertIn("- app.py", p2.splitlines())
        self.assertNotIn("- test_goal.py", p2.splitlines())
        self.assertNotIn("Earlier checkpoint commits", p1)
        self.assertIn("Earlier checkpoint commits", p2)
        self.assertIn(f"{state['base_sha'][:12]}..{c2[:12]}", p2)

    def test_compact_pr_shrink_and_rollback_publish_on_top_of_validated_checkpoint(self) -> None:
        ov = {"stages": {"compact-pr": {"min_prod_lines": 5}}}
        s_ok, i_ok, _ = self._run_inspect("compact_pr_shrink", ov)
        self._assert_published_clean(s_ok, i_ok)
        self.assertEqual((s_ok.get("compact_pr") or {}).get("status"), "compacted")
        v_ok = s_ok.get("validated_sha")
        self.assertIn(v_ok, i_ok["commits"])
        self.assertIn("helper.py", i_ok["validated_files"])
        self.assertNotEqual(i_ok["head"], v_ok, "compaction is published as a commit on top of the checkpoint")
        self.assertFalse(i_ok["helper_exists"])

        s_rb, i_rb, _ = self._run_inspect("compact_pr_break", ov)
        self._assert_published_clean(s_rb, i_rb)
        self.assertEqual((s_rb.get("compact_pr") or {}).get("status"), "rolled_back")
        self.assertTrue(i_rb["helper_exists"], "rollback restores the verified state at validated_sha")
        self.assertIn("helper.py", i_rb["validated_files"])
        self.assertEqual(s_rb.get("validated_sha"), i_rb["head"], "rolled-back run publishes the validated commit itself")

    def test_resume_from_verify_on_clean_committed_branch_keeps_head_as_validated_sha(self) -> None:
        state, info, reviews = self._run_inspect("happy", resume_from="verify")
        self._assert_published_clean(state, info)
        self.assertEqual(info["head"], info["first_head"], "clean worktree must not create an empty commit")
        self.assertEqual(state.get("validated_sha"), info["head"])
        self.assertEqual(len(reviews), 1)
        self.assertIn(info["head"][:7], reviews[0]["review_prompt"])
        self.assertIn("diff --git a/app.py b/app.py", reviews[0]["review_prompt"])

    def test_validate_without_commit_on_pass_keeps_reviewing_uncommitted_branch_diff(self) -> None:
        steps = json.loads(json.dumps(load_config()["stages"]["verify"]["steps"]))
        for st in steps:
            st.pop("commit_on_pass", None)
        state, info, reviews = self._run_inspect("happy", {"stages": {"verify": {"steps": steps}}})
        self._assert_published_clean(state, info)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]["review_head"], state["base_sha"], "no checkpoint commit when the flag is off")
        self.assertIn("diff --git a/app.py b/app.py", reviews[0]["review_prompt"])
        self.assertIn("+    return int(a) + int(b)", reviews[0]["review_prompt"])
        self.assertEqual(len(info["commits"]), 1, "only the publish commit exists")


if __name__ == "__main__":
    unittest.main()
