"""Focused unit tests for automated eval runner, safe cleanup, and deterministic limits/metrics tracking."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from factory import cli, evals
from factory.config import load_config
from factory.util import run_cmd, write_json, write_text


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ["git", "init", "-b", "base"],
        ["git", "config", "user.email", "eval@test.local"],
        ["git", "config", "user.name", "Eval Test"],
    ):
        assert run_cmd(cmd, cwd=repo).code == 0
    write_text(repo / ".gitignore", "node_modules/\ntarget/\n")
    write_text(repo / "src" / "app.py", "def f(x):\n    return x\n")
    write_text(repo / "tests" / "test_app.py", "def test_f():\n    assert True\n")
    assert run_cmd(["git", "add", "."], cwd=repo).code == 0
    assert run_cmd(["git", "commit", "-m", "base"], cwd=repo).code == 0
    return run_cmd(["git", "rev-parse", "HEAD"], cwd=repo).out.strip()


class EvalMetricsAndLimitsTest(unittest.TestCase):
    def test_unified_diff_limits_and_overlap_audit(self) -> None:
        cfg = load_config()
        cfg["guardrails"]["diff_budget"] = {"enabled": True, "max_files": 5, "max_lines": 50, "max_prod_files": 2, "max_prod_lines": 10}
        ref_diff = "\n".join([
            "diff --git a/src/a.py b/src/a.py",
            "--- a/src/a.py",
            "+++ b/src/a.py",
            "@@ -1 +1,7 @@",
            "+1\n+2\n+3\n+4\n+5\n+6",
            "diff --git a/src/b.py b/src/b.py",
            "--- a/src/b.py",
            "+++ b/src/b.py",
            "@@ -1 +1,6 @@",
            "+1\n+2\n+3\n+4\n+5",
            "diff --git a/src/c.py b/src/c.py",
            "--- a/src/c.py",
            "+++ b/src/c.py",
            "@@ -1 +1,2 @@",
            "+1",
            "diff --git a/tests/test_a.py b/tests/test_a.py",
            "--- a/tests/test_a.py",
            "+++ b/tests/test_a.py",
            "@@ -1 +1,3 @@",
            "+assert 1\n+assert 2",
        ])
        ref_sum = evals.summarize_diff(evals.parse_unified_diff(ref_diff))
        ref_lim = evals.evaluate_diff_limits(ref_sum, cfg)
        self.assertFalse(ref_lim["ok"])
        self.assertIn("prod_files 3>2", ref_lim["violations"])
        self.assertIn("prod_lines 12>10", ref_lim["violations"])

        fac_sum = evals.summarize_diff([(4, 0, "src/a.py"), (3, 1, "tests/test_a.py")])
        fac_lim = evals.evaluate_diff_limits(fac_sum, cfg)
        self.assertTrue(fac_lim["ok"])
        ov = evals.compute_overlap(fac_sum, ref_sum)
        self.assertAlmostEqual(ov["prod_file_recall"], 0.333, places=3)
        self.assertAlmostEqual(ov["prod_file_precision"], 1.0, places=3)
        self.assertAlmostEqual(ov["prod_lines_ratio"], round(4 / 12, 3), places=3)
        self.assertEqual(ov["missed_prod_files"], ["src/b.py", "src/c.py"])

    def test_cleanup_preserves_ignored_caches_and_prunes_branches_and_pdbs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo"
            _init_git_repo(repo)
            cache_file = repo / "node_modules" / "pkg" / "index.js"
            pdb_file = repo / "target" / "debug" / "deps" / "big.pdb"
            write_text(cache_file, "module.exports = 1;")
            write_text(pdb_file, "x" * 2048)
            write_text(repo / ".factory" / "plan.json", "{}")
            assert run_cmd(["git", "checkout", "-b", "factory/run-1"], cwd=repo).code == 0
            write_text(repo / "src" / "app.py", "changed\n")
            assert run_cmd(["git", "commit", "-am", "wip"], cwd=repo).code == 0

            info = evals.cleanup_repo(repo, keep_build_caches=True, prune_pdb=True)
            self.assertTrue(info["ok"])
            self.assertEqual(info["branches_removed"], 1)
            self.assertEqual(info["pdb_removed"], 1)
            self.assertTrue(cache_file.is_file())
            self.assertFalse(pdb_file.exists())
            self.assertFalse((repo / ".factory").exists())
            cur_branch = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo).out.strip()
            self.assertEqual(cur_branch, "base")

    def test_score_store_report_and_compare_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            cfg = load_config(overrides={"home": str(home), "eval": {"dir": str(root / "evals")}})
            repo = root / "evals" / "bench" / "demo-1"
            base_sha = _init_git_repo(repo)

            assert run_cmd(["git", "checkout", "-b", "factory/r1"], cwd=repo).code == 0
            write_text(repo / "src" / "app.py", "def f(x):\n    return x + 1\n")
            write_text(repo / "tests" / "test_app.py", "def test_f():\n    assert True\n    assert 1 == 1\n")
            assert run_cmd(["git", "commit", "-am", "fix"], cwd=repo).code == 0
            pub_sha = run_cmd(["git", "rev-parse", "HEAD"], cwd=repo).out.strip()

            run_dir = home / "runs" / "r1"
            write_json(run_dir / "state.json", {
                "run_id": "r1", "status": "published", "repo_dir": str(repo), "repo": "o/r",
                "base": "base", "base_sha": base_sha, "branch": "factory/r1", "published_sha": pub_sha,
                "ctl": {"stage": "done", "verified": True, "replans": 0, "review_loops": 1},
                "history": [], "elapsed_sec": 120.0,
                "compact_pr": {"status": "compacted", "net_prod_lines": 2},
                "usage": {"total": {"sessions": 4, "ai_credits": 50.0, "input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 500}},
            })
            write_text(run_dir / "pr_body.md", "## Validation\n\n| Check | Result | Time |\n|---|---|---|\n| `goal-1` | PASS | 1s |\n| `guard-1` | PASS | 1s |\n\n**Verdict:** `approve` — clean\n\nNotes:\n- tiny note\n")
            ref_p = root / "evals" / "bench-ref" / "demo-1.json"
            write_json(ref_p, {
                "slug": "demo-1", "repo": "o/r", "pr": 99, "issue": 1, "base_sha": base_sha,
                "files": [{"filename": "src/app.py", "additions": 2, "deletions": 1},
                          {"filename": "tests/test_app.py", "additions": 2, "deletions": 0}],
            })

            cases = evals.discover_cases(root / "evals")
            self.assertEqual([c["slug"] for c in cases], ["demo-1"])
            rec_a = evals.score_run(cfg, run_id="r1", slug="demo-1", batch_id="b1", ref_json_path=ref_p, repo_dir=repo)
            self.assertEqual(rec_a["fac_prod_files"], 1)
            self.assertEqual(rec_a["prod_file_recall"], 1.0)
            self.assertEqual(rec_a["review_verdict"], "approve")
            self.assertEqual(rec_a["checks_passed"], 2)
            self.assertEqual(rec_a["ref_budget_ok"], 1)

            rec_b = dict(rec_a, batch_id="b2", ai_credits=40.0, duration_sec=100.0)
            evals.record_eval(cfg, rec_b)
            rep = evals.format_report(evals.query_evals(cfg, batch_id="b1"), cfg)
            self.assertIn("Limits Audit", rep)
            self.assertIn("demo-1", rep)
            cmp_d = evals.compare_batches(cfg, "b1", "b2")
            self.assertEqual(cmp_d["cases"][0]["delta_aic"], -10.0)

    def test_concurrent_runner_respects_jobs_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            cfg = load_config(overrides={"home": str(home), "eval": {"dir": str(root / "evals"), "concurrency": 2}})
            cases = []
            for slug in ("c1", "c2", "c3"):
                repo = root / "evals" / "repos" / slug
                sha = _init_git_repo(repo)
                cases.append({"slug": slug, "repo": "o/r", "issue": "https://github.com/o/r/issues/1",
                              "repo_dir": str(repo), "base_sha": sha})

            import threading as _th
            lock = _th.Lock()
            in_flight = 0
            max_seen = 0
            real_popen = subprocess.Popen

            class FakeProc:
                def __init__(self, slug: str) -> None:
                    self.returncode = 0
                    self.slug = slug
                def communicate(self) -> tuple[str, None]:
                    nonlocal in_flight, max_seen
                    with lock:
                        in_flight += 1
                        max_seen = max(max_seen, in_flight)
                    import time as _t
                    _t.sleep(0.05)
                    with lock:
                        in_flight -= 1
                    return json.dumps({"run_id": f"run-{self.slug}"}), None
                def terminate(self) -> None:
                    pass

            def fake_popen(cmd, **kw):
                if isinstance(cmd, list) and "--repo" in cmd:
                    repo_arg = cmd[cmd.index("--repo") + 1]
                    slug = Path(repo_arg).name
                    write_json(home / "runs" / f"run-{slug}" / "state.json", {
                        "run_id": f"run-{slug}", "status": "published", "repo_dir": repo_arg,
                        "base": "base", "ctl": {"stage": "done", "verified": True}, "history": [], "elapsed_sec": 1.0,
                    })
                    return FakeProc(slug)
                return real_popen(cmd, **kw)

            with mock.patch.object(evals.subprocess, "Popen", side_effect=fake_popen):
                out = evals.run_eval_batch(cfg, cases, root=root / "evals", batch_id="par", concurrency=2)
            self.assertEqual(len(out), 3)
            self.assertTrue(all(o.record and o.record["verified"] == 1 for o in out))
            self.assertLessEqual(max_seen, 2)

    def test_deterministic_gaps_and_no_scoring_diagnosis(self) -> None:
        from factory import copilot
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            cfg = load_config(overrides={"home": str(home), "eval": {"dir": str(root / "evals")}})
            repo = root / "evals" / "bench" / "gap-1"
            base_sha = _init_git_repo(repo)
            assert run_cmd(["git", "checkout", "-b", "factory/g1"], cwd=repo).code == 0
            write_text(repo / "src" / "extra.py", "x = 1\n")
            assert run_cmd(["git", "add", "."], cwd=repo).code == 0
            assert run_cmd(["git", "commit", "-m", "partial"], cwd=repo).code == 0
            pub_sha = run_cmd(["git", "rev-parse", "HEAD"], cwd=repo).out.strip()

            write_json(home / "runs" / "g1" / "state.json", {
                "run_id": "g1", "status": "published", "repo_dir": str(repo), "repo": "o/r",
                "base": "base", "base_sha": base_sha, "branch": "factory/g1", "published_sha": pub_sha,
                "task": {"goal": "Fix src/app.py edge case"},
                "ctl": {"stage": "done", "verified": True}, "history": [], "elapsed_sec": 30.0,
            })
            ref_j = root / "evals" / "bench-ref" / "gap-1.json"
            ref_d = root / "evals" / "bench-ref" / "gap-1.diff"
            write_json(ref_j, {"slug": "gap-1", "repo": "o/r", "pr": 55, "issue": 10, "base_sha": base_sha,
                               "files": [{"filename": "src/app.py", "additions": 40, "deletions": 5}]})
            write_text(ref_d, "diff --git a/src/app.py b/src/app.py\n+def guard(): pass\n")

            rec = evals.score_run(cfg, run_id="g1", slug="gap-1", batch_id="bg", ref_json_path=ref_j, ref_diff_path=ref_d, repo_dir=repo)
            rec["skills_json"] = json.dumps(["design-doc", "security-review"])
            flags, missed, extra = evals.deterministic_gaps(rec)
            self.assertTrue(any(f.startswith("UNDER_SCOPED") for f in flags))
            self.assertTrue(any(f.startswith("LOW_FILE_OVERLAP") for f in flags))
            self.assertEqual(missed, ["src/app.py"])
            self.assertEqual(extra, ["src/extra.py"])
            rep = evals.format_report([rec], cfg)
            self.assertIn("[Gaps & Missed Prod Files]", rep)
            self.assertIn("skills: design-doc, security-review", rep)
            self.assertIn("missed: src/app.py", rep)
            self.assertIn("extra:  src/extra.py", rep)
            md_rep = evals.format_report([rec], cfg, markdown=True)
            self.assertIn("| Skills |", md_rep)
            self.assertIn("design-doc, security-review", md_rep)

            seen_prompt = {}
            def fake_agent(prompt, *a, **kw):
                seen_prompt["text"] = prompt
                return copilot.AgentResult(0, "## What Factory Missed\n- Missed `src/app.py` guard.", 0.5)

            with mock.patch.object(copilot, "run_agent", side_effect=fake_agent):
                out_p, body = evals.diagnose_run(cfg, rec, root=root / "evals", ref_json_path=ref_j, ref_diff_path=ref_d, repo_dir=repo)
            self.assertIn("Do NOT assign any numeric score", seen_prompt["text"])
            self.assertIn("Skills invoked: design-doc, security-review", seen_prompt["text"])
            self.assertIn("def guard()", seen_prompt["text"])
            self.assertIn("x = 1", seen_prompt["text"])
            self.assertTrue(out_p.is_file())
            self.assertIn("What Factory Missed", body)

    def test_cross_test_discovery_and_inference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config()
            (root / "ref").mkdir()
            repo = root / "repos" / "go-case"
            (repo / ".git").mkdir(parents=True)
            (repo / "go.mod").write_text("module example.com/m\n", encoding="utf-8")
            (repo / "pkg").mkdir()
            (repo / "pkg/foo_test.go").write_text("package pkg\n", encoding="utf-8")
            write_json(root / "ref/go-case.json", {"slug": "go-case", "repo": "o/r", "pr": 1, "issue": 2, "cross_test_cmd": "go test ./explicit"})
            write_text(root / "ref/go-case.diff", "diff --git a/pkg/foo_test.go b/pkg/foo_test.go\n+func TestX(t *testing.T) {}\n")
            cases = evals.discover_cases(root)
            self.assertEqual(cases[0]["cross_test_cmd"], "go test ./explicit")
            self.assertEqual(evals._resolve_cross_test_cmd(cfg, cases[0], repo), "go test ./explicit")
            self.assertEqual(evals.infer_cross_test_cmd(repo, root / "ref/go-case.diff"), "go test ./pkg")
            self.assertEqual(evals._resolve_cross_test_cmd(cfg, {**cases[0], "cross_test_cmd": None}, repo), "go test ./pkg")
            cfg["eval"]["run_cross_tests"] = False
            self.assertIsNone(evals._resolve_cross_test_cmd(cfg, cases[0], repo))
            self.assertIsNone(evals._resolve_cross_test_cmd(cfg, {**cases[0], "cross_test_cmd": None}, repo))


if __name__ == "__main__":
    unittest.main()
