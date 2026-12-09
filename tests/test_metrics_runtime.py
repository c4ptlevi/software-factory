"""Hermetic runner, CLI, legacy recovery, and self-hosted factory metrics checks."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from support import FactoryCase, ROOT, git, needs_lean
from test_metrics import FIXTURES, export, measurement, metrics, operation, run_record, write_state
from test_units import make_skill
from factory import cli, config, skills
from factory.copilot import CopilotRunner
from factory.orchestrator import Factory
from factory.util import read_json

FAKE = Path(__file__).parent / "metrics_fake_copilot.py"


class MetricsCase(FactoryCase):
    def cfg(self, **overrides):
        merged = config.deep_merge({"copilot": {"command": [sys.executable, str(FAKE)], "echo": False}}, overrides)
        return super().cfg(**merged)

    def recorder(self):
        r = metrics().MetricsRecorder(self.home)
        self.addCleanup(r.close)
        return r

    def invoke_cli(self, *args):
        result = subprocess.run(
            [sys.executable, str(ROOT / "sf.py"), *args, "--set", "home=" + json.dumps(str(self.home)),
             "--set", "copilot.command=" + json.dumps([sys.executable, str(FAKE)]),
             "--set", "copilot.echo=false"],
            cwd=str(ROOT), text=True, capture_output=True, timeout=60)
        return result


class RunnerTest(MetricsCase):
    def call(self, runner, path, **extra):
        return runner.run("Say hello.", cwd=self.repo, log_path=path, add_dirs=[], **extra)

    def test_fresh_resume_distinct_paths_and_receipts(self):
        self.scenario(metrics_usage=export())
        runner = CopilotRunner(self.cfg(), self.home)
        path = self.home / "logs" / "same.jsonl"
        fresh = self.call(runner, path)
        original_log = fresh.log_path.read_bytes()
        self.scenario(metrics_usage=export((160, 35, 90, 8, 4)))
        resumed = self.call(runner, path, session=fresh.session_id)
        self.assertEqual(fresh.log_path, path)
        self.assertNotEqual(resumed.log_path, fresh.log_path)
        self.assertEqual(fresh.log_path.read_bytes(), original_log)
        self.assertEqual(resumed.session_id, fresh.session_id)
        self.assertNotEqual(fresh.operation_id, resumed.operation_id)
        for result in (fresh, resumed):
            self.assertTrue(result.operation_id)
            self.assertTrue(result.log_path.with_suffix(".usage.json").is_file())
            receipt = result.log_path.with_suffix(".metrics.json")
            self.assertTrue(receipt.is_file())
            self.assertIn(result.operation_id, receipt.read_text(encoding="utf-8"))
        got = self.recorder().report()
        self.assertEqual(got["totals"]["input_tokens"], measurement(100, 1))
        self.assertIn("unknown_scope", json.dumps(got))
        self.assertTrue(all(o["run_id"] is None for o in got["unassigned"]["operations"]))

    def test_existing_usage_or_receipt_alone_reserves_original_stem(self):
        runner = CopilotRunner(self.cfg(), self.home)
        for suffix in (".usage.json", ".metrics.json"):
            path = self.home / "logs" / ("usage" if suffix == ".usage.json" else "receipt")
            candidate = path.with_suffix(".jsonl")
            existing = candidate.with_suffix(suffix)
            existing.parent.mkdir(parents=True, exist_ok=True)
            existing.write_text("KEEP", encoding="utf-8")
            result = self.call(runner, candidate)
            self.assertNotEqual(result.log_path, candidate)
            self.assertEqual(existing.read_text(encoding="utf-8"), "KEEP")

    def test_malformed_or_missing_usage_preserves_process_and_duration(self):
        runner = CopilotRunner(self.cfg(), self.home)
        for mode in ("missing", "malformed"):
            self.scenario(metrics_usage=mode, exit_codes={"eval": 17})
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                result = self.call(runner, self.home / "logs" / f"{mode}.jsonl")
            self.assertEqual(result.exit_code, 17)
            self.assertFalse(result.timed_out)
            self.assertIsNone(result.usage)
            self.assertGreaterEqual(result.duration, 0)
            if mode == "malformed":
                self.assertTrue(stderr.getvalue().strip())
        got = self.recorder().report()
        self.assertEqual(got["totals"]["input_tokens"], measurement(0, 2))
        for op in got["unassigned"]["operations"]:
            self.assertNotEqual(op["outcome"], "ok", "a process result is not a checked outcome")

    def test_export_receipt_recovers_database_outage_without_controller_save(self):
        # A directory is a portable unwritable SQLite target, even under an administrator account.
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "metrics.db").mkdir()
        runner = CopilotRunner(self.cfg(), self.home)
        stderr = io.StringIO()
        self.scenario(metrics_usage=export())
        with contextlib.redirect_stderr(stderr):
            result = self.call(runner, self.home / "runs" / "run" / "logs" / "agent.jsonl",
                               metrics_context={"run_id": "run", "phase": "code", "revision": 0, "replan": 0})
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(stderr.getvalue().strip())
        self.assertTrue(result.log_path.with_suffix(".metrics.json").exists())
        (self.home / "metrics.db").rmdir()
        write_state(self.home)
        r = self.recorder()
        for _ in range(2):
            r.reconcile(self.home / "runs" / "run")
        got = r.report(["run"])
        self.assertEqual(got["totals"]["input_tokens"], measurement(100))
        matching = [o for o in got["runs"][0]["operations"] if o["operation_id"] == result.operation_id]
        self.assertEqual(len(matching), 1)
        self.assertNotEqual(matching[0]["outcome"], "ok", "receipt recovery cannot invent checked success")

    def test_eval_batches_retain_artifacts_and_preserve_existing_check_semantics(self):
        cfg = self.cfg()
        config.factory_home(cfg)
        make_skill(self.home / "skills", "result-writer", "Write a result.", "# Result\n",
                   {"cases": [{"id": "pass", "prompt": "Produce result.",
                               "checks": [{"type": "file_exists", "path": "out/result.txt"}]},
                              {"id": "fail", "prompt": "Produce result.",
                               "checks": [{"type": "regex", "pattern": "never printed"}]}]})
        ledger = skills.Ledger(self.home / "skills.db")
        self.addCleanup(ledger.close)
        cat = skills.catalog(self.home)
        skills.ensure_meta(cat)
        runner = CopilotRunner(cfg, self.home)
        self.scenario(exit_codes={"eval": 17})
        first = skills.run_evals(runner, ledger, cat, self.home, ["result-writer"])
        paths = {p: p.read_bytes() for p in (self.home / "evals").rglob("*.usage.json")}
        self.assertEqual(len(paths), 2)
        second = skills.run_evals(runner, ledger, cat, self.home, ["result-writer"])
        self.assertEqual(first, second)
        self.assertEqual([r["passed"] for r in first], [True, False], "checked cases ignore process exit")
        for path, contents in paths.items():
            self.assertEqual(path.read_bytes(), contents)
        self.assertEqual(len(list((self.home / "evals").rglob("*.usage.json"))), 4)
        batches = [r["batch"] for r in ledger.q("SELECT DISTINCT batch FROM eval_results ORDER BY batch")]
        self.assertEqual(len(batches), 2)
        got = self.recorder().report()
        cases = [o for o in got["unassigned"]["operations"] if o.get("case") in ("pass", "fail")]
        self.assertEqual(len(cases), 4)
        self.assertEqual({o["outcome"] for o in cases if o["case"] == "pass"}, {"ok"})
        self.assertTrue(all(o["run_id"] is None and o["skill"] == "result-writer" for o in cases))


class CliLegacyTest(MetricsCase):
    def test_empty_human_and_single_json_object(self):
        for args in [("metrics",), ("metrics", "--json")]:
            result = self.invoke_cli(*args)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertTrue(result.stdout.strip())
            if "--json" in args:
                got = json.loads(result.stdout)
                self.assertEqual(got["schema_version"], 1)
                self.assertEqual(got["runs"], [])
                for key in ("selection", "unassigned", "totals", "rates", "coverage", "diagnostics"):
                    self.assertIn(key, got)
                self.assertTrue(got["coverage"]["storage_available"])

    def test_selectors_missing_worktree_and_status_compatibility(self):
        paths = [write_state(self.home, rid, worktree=str(self.home / "gone")) for rid in
                 ("20260101-common-alpha", "20260102-common-beta")]
        saved = {p: p.read_bytes() for p in paths}
        with mock.patch.object(Factory, "load", side_effect=AssertionError("metrics must not load a worktree")):
            args = cli.build_parser().parse_args(["metrics", "latest", "--json"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(args.func(args, self.cfg(), self.home), 0)
            self.assertEqual(json.loads(out.getvalue())["runs"][0]["run_id"], "20260102-common-beta")
        for selector, expected in [("alpha", "20260101-common-alpha"), ("latest", "20260102-common-beta"),
                                   ("20260101-common-alpha", "20260101-common-alpha")]:
            result = self.invoke_cli("metrics", selector, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([r["run_id"] for r in json.loads(result.stdout)["runs"]], [expected])
        for selector in ("common", "not-a-run"):
            result = self.invoke_cli("metrics", selector, "--json")
            self.assertEqual(result.returncode, 2)
            self.assertTrue(result.stderr.strip())
            self.assertEqual(result.stdout.strip(), "")
        status = self.invoke_cli("status", "alpha", "--json")
        self.assertEqual(json.loads(status.stdout), json.loads(paths[0].read_text(encoding="utf-8")))
        for path, content in saved.items():
            self.assertEqual(path.read_bytes(), content)

    def test_legacy_fixture_loads_without_new_required_state_keys(self):
        state = run_record(worktree=str(self.repo), repo=str(self.repo),
                           base_sha=git(self.repo, "rev-parse", "HEAD"))
        write_state(self.home, **state)
        f = Factory.load(self.cfg(), self.home, state["run_id"])
        self.addCleanup(f.close)
        self.assertEqual(f.state, state)

    def test_overwritten_legacy_usage_is_unknown_and_import_is_read_only_idempotent(self):
        raw_path = self.home / "runs" / "legacy" / "logs" / "same.jsonl"
        raw_path.parent.mkdir(parents=True)
        raw_path.write_text('{"type":"result","exitCode":0}\n', encoding="utf-8")
        raw_path.with_suffix(".usage.json").write_text('{"premiumRequests":7}', encoding="utf-8")
        attempts = [{"phase": "code", "attempt": f"r0p0i{i}", "session_id": "reused", "resumed": bool(i),
                     "duration": 12, "log": str(raw_path), "log_path": str(raw_path),
                     "success": i == 1, "skills": []} for i in range(2)]
        path = write_state(self.home, "legacy", attempts=attempts, worktree=str(self.home / "gone"))
        before = path.read_bytes()
        ledger = skills.Ledger(self.home / "skills.db")
        ledger.close()
        skills_before = (self.home / "skills.db").read_bytes()
        first = self.invoke_cli("metrics", "legacy", "--json")
        second = self.invoke_cli("metrics", "legacy", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        a, b = json.loads(first.stdout), json.loads(second.stdout)
        self.assertEqual(a["totals"], b["totals"])
        self.assertFalse(a["totals"]["input_tokens"]["complete"])
        self.assertGreater(a["coverage"]["eligibility_unknown"], 0)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual((self.home / "skills.db").read_bytes(), skills_before)

    def test_corrupt_storage_is_a_degraded_report_not_complete_empty_history(self):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "metrics.db").write_bytes(b"broken database")
        result = self.invoke_cli("metrics", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        got = json.loads(result.stdout)
        self.assertFalse(got["coverage"]["storage_available"])
        self.assertFalse(got["coverage"]["history_complete"])
        self.assertTrue(got["diagnostics"])
        self.assertTrue(result.stderr.strip())

    def test_standalone_scan_grade_and_curator_stay_unassigned(self):
        config.factory_home(self.cfg())
        # Two overlapping generated skills trigger the existing curator, without requiring new grades.
        for name in ("overlap-a", "overlap-b"):
            make_skill(self.home / "skills", name, "Compare models. Use for differential tests.", "# Compare\n")
        for action in ("scan", "grade", "curate"):
            result = self.invoke_cli("skills", action)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        got = self.recorder().report()
        ops = got["unassigned"]["operations"]
        for name in ("scan", "grade", "curate"):
            self.assertTrue(any(name in (o["phase"] + " " + o["step"]) for o in ops), name)
        self.assertTrue(all(o["run_id"] is None for o in ops))
        self.assertEqual(len([c for c in self.calls() if c["role"] == "curate"]), 1)


@needs_lean
class FactoryMetricsTest(MetricsCase):
    def test_real_retry_librarian_repair_generated_skill_and_eval_flow(self):
        self.scenario(bug_iterations=1, lessons_overflow=True, metrics_usage=export())
        f = self.factory()
        state = f.run()
        self.assertEqual(state["status"], "verified", state["failure_reason"])
        got = self.recorder().report([f.run_id])
        run = got["runs"][0]
        calls = self.calls()
        invocations = [o for o in run["operations"] if o.get("session_id")
                       and not o.get("shared_cost_owner")]
        self.assertEqual(len(invocations), len(calls))
        self.assertEqual(len({o["operation_id"] for o in invocations}), len(calls))
        self.assertEqual(got["totals"]["input_tokens"], measurement(100 * sum(not c["resumed"] for c in calls),
                                                                  sum(c["resumed"] for c in calls)))
        for role in ("design", "verify", "code", "librarian", "eval"):
            self.assertTrue(any(o["phase"] == role for o in invocations), role)
        code = [o for o in invocations if o["phase"] == "code"]
        self.assertEqual([o["outcome"] for o in code], ["fail", "ok"])
        self.assertEqual([o["cost_class"] for o in code], ["delivery", "retry"])
        self.assertTrue(code[1]["predecessor_id"])
        librarians = [o for o in invocations if o["phase"] == "librarian"]
        self.assertEqual([o["outcome"] for o in librarians], ["fail", "ok"])
        self.assertTrue(all(o["cost_class"] == "maintenance" for o in librarians))
        self.assertTrue(any(o["shared_cost_owner"] and o["duration_basis"] == "shared_phase"
                            for o in run["operations"]))
        self.assertTrue(any(o["shared_cost_owner"] and o["duration_basis"] == "shared_maintenance"
                            for o in run["operations"]))
        self.assertEqual(len(run["validation_failures"]), 1, "expected red baseline is not another failure")
        self.assertEqual(got["rates"]["first_pass"]["value"], 0)
        for op in invocations:
            self.assertEqual(op["run_id"], f.run_id)
            self.assertIsNotNone(op["revision"])
            self.assertIsNotNone(op["replan"])
            self.assertTrue(op["requested_model"] is None or isinstance(op["requested_model"], str))
            self.assertEqual(op["reported_models"], ["engine"])

    def test_replan_precedence_and_metrics_io_failure_preserve_actual_control(self):
        self.scenario(bug_iterations=99, metrics_usage=export())
        f = self.factory(loop={"tries": {"code": 1}, "max_replans": 1}, skills={"max_evals_per_run": 0})
        state = f.run()
        self.assertEqual((state["status"], state["replans_total"]), ("failed", 1))
        got = self.recorder().report([f.run_id])
        calls = [o for o in got["runs"][0]["operations"] if o.get("session_id") and o["replan"] == 1
                 and o["phase"] in ("design", "verify", "code")]
        self.assertTrue(calls)
        self.assertTrue(all(o["cost_class"] == "replan" for o in calls))
        self.assertEqual(got["rates"]["first_pass"]["value"], 0)
        self.assertIsNone(got["rates"]["input_tokens_per_verified_run"]["value"])

    def test_storage_failure_does_not_replace_original_handler_exception_or_control(self):
        config.factory_home(self.cfg())
        (self.home / "metrics.db").mkdir()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            f = self.factory(skills={"max_evals_per_run": 0})
            original = OSError("original handler failure")
            with mock.patch.object(f, "agent_stage", side_effect=original):
                with self.assertRaises(OSError) as raised:
                    f.run()
            self.assertIs(raised.exception, original)
            state = f.run()
        self.assertEqual(state["status"], "verified", state["failure_reason"])
        self.assertEqual([(c["role"], c["resumed"]) for c in self.calls()],
                         [("design", False), ("verify", False), ("code", False), ("librarian", False)])
        self.assertTrue(stderr.getvalue().strip())

    def test_publish_watch_response_and_manual_librarian_keep_run_ownership(self):
        from test_pipeline import PublishWatchTest
        f, _origin = PublishWatchTest.published_factory(self)
        PublishWatchTest.review_then_merge(self, f)
        state = f.run()
        self.assertEqual((state["status"], state["watch"]["ended"]), ("verified", "merged"))
        f.librarian()
        got = self.recorder().report([f.run_id])
        ops = got["runs"][0]["operations"]
        for phase in ("publish", "watch", "respond", "librarian"):
            self.assertTrue(any(o["phase"] == phase for o in ops), phase)
        self.assertTrue(all(o["run_id"] == f.run_id for o in ops))
        self.assertTrue(any(o["phase"] == "respond" and o["parent_id"] for o in ops))


if __name__ == "__main__":
    unittest.main(verbosity=2)
