"""Additional recovery regressions beyond the frozen accounting contract."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from factory.metrics import MetricsRecorder, finish_result
from factory.orchestrator import observed
from test_metrics import export, measurement, operation, write_state


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sf-recovery-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        write_state(self.home)

    def recorder(self):
        recorder = MetricsRecorder(self.home)
        self.addCleanup(recorder.close)
        return recorder

    def test_partial_source_enriches_without_replacing_known_fields(self):
        recorder = self.recorder()
        oid = recorder.start(operation("unused"))
        raw = export()
        del raw["modelMetrics"]["engine"]["usage"]["outputTokens"]
        recorder.observe(oid, {"source_kind": "usage", "source_identity": "source", "raw_usage": raw})
        self.assertEqual(recorder.report(["run"])["totals"]["output_tokens"], measurement(0, 1))
        recorder.observe(oid, {"source_kind": "usage", "source_identity": "source", "raw_usage": export()})
        totals = recorder.report(["run"])["totals"]
        self.assertEqual(totals["input_tokens"], measurement(100))
        self.assertEqual(totals["output_tokens"], measurement(20))

    def test_checked_receipt_survives_unavailable_database(self):
        (self.home / "metrics.db").mkdir()
        path = self.home / "runs" / "run" / "logs" / "agent.jsonl"
        with contextlib.redirect_stderr(io.StringIO()):
            recorder = self.recorder()
            oid = recorder.start(operation("unused", log_path=str(path), raw=export(), outcome="pending"))
            recorder.receipt(oid)
            finish_result(self.home, SimpleNamespace(operation_id=oid, log_path=path),
                          {"outcome": "fail", "causes": ["evidence_failed"]})
        (self.home / "metrics.db").rmdir()
        recovered = self.recorder()
        for _ in range(2):
            recovered.reconcile(self.home / "runs" / "run")
        [op] = recovered.report(["run"])["runs"][0]["operations"]
        self.assertEqual(op["outcome"], "fail")
        self.assertEqual(op["causes"], ["evidence_failed"])

    def test_recovered_receipts_register_source_and_session_ownership(self):
        raw = export()
        for i in range(2):
            path = self.home / "runs" / "run" / "logs" / f"agent-{i}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            op = operation(f"recovered-{i}", session_id="shared-session", log_path=str(path), raw=raw)
            path.with_suffix(".metrics.json").write_text(json.dumps({"schema_version": 1, "operation": op}),
                                                         encoding="utf-8")
        recorder = self.recorder()
        result = recorder.report(["run"])
        self.assertLessEqual(result["totals"]["input_tokens"]["known"], 100)
        self.assertFalse(result["totals"]["input_tokens"]["complete"])
        self.assertEqual(result["totals"], recorder.report(["run"])["totals"])

    def test_structurally_corrupt_receipt_is_diagnosed(self):
        path = self.home / "runs" / "run" / "logs" / "bad.metrics.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"operation":{"operation_id":"broken"}}', encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            result = self.recorder().report(["run"])
        self.assertFalse(result["coverage"]["history_complete"])
        self.assertTrue(result["diagnostics"])
        self.assertTrue(stderr.getvalue())

    def test_orphan_legacy_export_and_event_remain_unknown_and_idempotent(self):
        run_dir = self.home / "runs" / "run"
        path = run_dir / "logs" / "orphan.usage.json"
        path.parent.mkdir()
        path.write_text(json.dumps(export()), encoding="utf-8")
        (run_dir / "events.jsonl").write_text(json.dumps({
            "event": "step", "stage": "code", "label": "r0p0i0", "outcome": "fail",
            "effect": "replan", "ts": "2026-01-01T00:00:12Z"}) + "\n", encoding="utf-8")
        recorder = self.recorder()
        first = recorder.report(["run"])
        self.assertEqual(first["totals"]["input_tokens"], measurement(0, 1))
        self.assertIn("replan", json.dumps(first["runs"][0]["operations"]))
        self.assertEqual(first["totals"], recorder.report(["run"])["totals"])
        self.assertFalse(list(run_dir.rglob("*.metrics.json")), "legacy artifacts remain read-only")

    def test_reconciliation_diagnoses_changed_completed_export(self):
        path = self.home / "runs" / "run" / "logs" / "agent.jsonl"
        path.parent.mkdir()
        raw_path = path.with_suffix(".usage.json")
        raw_path.write_text(json.dumps(export()), encoding="utf-8")
        recorder = self.recorder()
        oid = recorder.start(operation("unused", log_path=str(path), raw=None))
        recorder.observe(oid, {"source_kind": "usage", "source_identity": str(raw_path), "raw_usage": export()})
        recorder.finish(oid, {"usage_observed": True})
        raw_path.write_text(json.dumps(export((999, 20, 60, 5, 3))), encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            report = recorder.report(["run"])
        self.assertIn("conflict", json.dumps(report["diagnostics"]))
        self.assertEqual(report["totals"]["input_tokens"]["known"], 100)

    def test_finished_legacy_run_without_observations_is_not_zero_cost(self):
        report = self.recorder().report(["run"])
        self.assertEqual(report["totals"]["input_tokens"], measurement(0, 1))
        self.assertIsNone(report["rates"]["input_tokens_per_verified_run"]["value"])

    def test_validation_observer_preserves_keyword_call_and_result_identity(self):
        recorder = self.recorder()
        factory = SimpleNamespace(metrics=recorder, _metrics_parent=None,
                                  metrics_context=lambda phase: {"run_id": "run", "phase": phase},
                                  run_dir=self.home / "runs" / "run", ctl={"stage": "code"})
        expected = {"passed": True, "lean": {"ok": True}, "results": {}}

        @observed("code", "validate")
        def validate(owner, *, tag):
            return expected

        self.assertIs(validate(factory, tag="keyword"), expected)
        [op] = recorder.report(["run"])["runs"][0]["operations"]
        self.assertTrue(op["report_path"].endswith("keyword.json"))

