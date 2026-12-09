"""Fresh-only accounting and transactional replay; no real Copilot calls."""
from __future__ import annotations

import contextlib
import copy
import io
import json
import random
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from support import ROOT

FIXTURES = Path(__file__).parent / "fixtures"
FIELDS = {
    "input_tokens": "inputTokens", "output_tokens": "outputTokens",
    "cache_read_tokens": "cacheReadTokens", "cache_write_tokens": "cacheWriteTokens",
    "reasoning_tokens": "reasoningTokens",
}


def metrics():
    from factory import metrics as module
    return module


def measurement(known=0, unknown=0):
    return {"known": known, "unknown": unknown, "complete": unknown == 0}


def export(values=(100, 20, 60, 5, 3)):
    return {"modelMetrics": {"engine": {"usage": dict(zip(FIELDS.values(), values))}},
            "totalNanoAiu": 2500000000, "aiCreditsStatus": "complete", "totalPremiumRequestCost": 1}


def usage(raw=None, *, fresh=True):
    m = metrics()
    return m.attribute_usage(m.normalize_usage(raw, source="fixture"), fresh_session=fresh)


def operation(oid, *, run_id="run", parent=None, phase="code", duration=0, raw=None,
              cost_class="delivery", **extra):
    row = {
        "operation_id": oid, "parent_id": parent, "run_id": run_id, "revision": 0, "replan": 0,
        "phase": phase, "step": "invocation", "attempt": "r0p0i0", "invocation": 1,
        "session_id": "session-" + oid, "resumed": False, "cost_class": cost_class,
        "repeated_execution": False, "started_at": "2026-01-01T00:00:00Z",
        "finished_at": "2026-01-01T00:00:15Z", "duration_seconds": duration,
        "duration_basis": "monotonic", "process_exit": 0, "timed_out": False, "outcome": "ok",
        "causes": [], "predecessor_id": None, "report_path": None,
        "usage": usage(raw), "requested_model": "requested", "reported_models": ["engine"],
        "shared_cost_owner": None, "skill": None, "version": None, "case": None, "batch": None,
        "provenance": [], "diagnostics": [],
    }
    row.update(extra)
    return row


def run_record(rid="run", *, status="verified", **extra):
    row = json.loads((FIXTURES / "metrics_legacy_state.json").read_text(encoding="utf-8"))
    row.update(run_id=rid, status=status)
    row.update(extra)
    return row


def write_state(home, rid="run", **extra):
    row = run_record(rid, **extra)
    path = home / "runs" / rid / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(row), encoding="utf-8")
    return path


class AccountingTest(unittest.TestCase):
    def test_observed_export_uses_only_authoritative_model_view(self):
        raw = json.loads((FIXTURES / "copilot_usage.json").read_text(encoding="utf-8"))
        parsed = metrics().normalize_usage(raw, source="observed-sanitized")
        self.assertEqual(parsed["adapter_id"], "copilot-1.0.123-v1")
        self.assertEqual(parsed["reported_models"], ["gpt-6.1-sol"])
        got = metrics().attribute_usage(parsed, fresh_session=True)
        for field, expected in zip(FIELDS, (1146404, 15821, 1072641, 73706, 3714)):
            self.assertEqual(got["totals"][field], measurement(expected))
        self.assertEqual(got["totals"]["nano_ai_credits"], measurement(44985310000))
        self.assertEqual(got["totals"]["premium_requests"], measurement(1))
        raw["providerModelMetrics"] = copy.deepcopy(raw["modelMetrics"])
        raw["agentMetrics"]["child"] = copy.deepcopy(raw["agentMetrics"]["main"])
        self.assertEqual(usage(raw)["totals"], got["totals"])

    def test_seeded_optional_counters_match_lean_measure_and_attribute(self):
        rng = random.Random(20261209)
        invalid = [None, True, False, -1, 0.5, "12", {}, [], float("nan"), float("inf")]
        for case in range(2200):
            raw = export()
            models = {}
            for i in range(rng.randrange(1, 5)):
                counters = {field: rng.choice(invalid + [0, rng.randrange(10**12)])
                            for field in FIELDS.values()}
                models[str(i)] = {"usage": counters}
            raw["modelMetrics"] = models
            fresh = case % 3 != 0
            got = usage(raw, fresh=fresh)
            for field, source_field in FIELDS.items():
                values = [model["usage"][source_field] for model in models.values()]
                valid = [v for v in values if type(v) is int and v >= 0]
                want = measurement(sum(valid), len(values) - len(valid)) if fresh else measurement(0, 1)
                self.assertEqual(got["totals"][field], want, (case, field, values, fresh))
        print("impl and optional-counter model agree on 2200 cases")

    def test_resume_equal_increasing_decreasing_and_missing_never_charge(self):
        for raw in [export(), export((160, 35, 90, 8, 4)), export((1, 0, 0, 0, 0)),
                    {"premiumRequests": 1}, {}, None]:
            with self.subTest(raw=raw):
                got = usage(raw, fresh=False)
                for field in [*FIELDS, "nano_ai_credits", "premium_requests"]:
                    self.assertEqual(got["totals"][field], measurement(0, 1))
                self.assertIn("unknown_scope", json.dumps(got))

    def test_missing_models_and_invalid_fields_are_unknown_not_zero(self):
        for raw in [None, [], "bad", {}, {"modelMetrics": {}}, {"modelMetrics": []},
                    {"modelMetrics": {"engine": {"usage": []}}}]:
            for field in FIELDS:
                self.assertEqual(usage(raw)["totals"][field], measurement(0, 1))
        raw = export((10, 0, 0, 0, 0))
        raw["modelMetrics"]["other"] = {"usage": {"outputTokens": 4}}
        got = usage(raw)
        self.assertEqual(got["totals"]["input_tokens"], measurement(10, 1))
        self.assertEqual(got["totals"]["output_tokens"], measurement(4))
        self.assertIn("input", json.dumps(got["diagnostics"]).lower())

    def test_credits_do_not_fall_back_to_premium_or_token_details(self):
        old = usage({"premiumRequests": 7, "totalPremiumRequestCost": 2,
                     "tokenDetails": {"input": {"tokenCount": 99}}})["totals"]
        self.assertEqual(old["legacy_premium_requests"], measurement(7))
        self.assertEqual(old["premium_requests"], measurement(2))
        self.assertEqual(old["nano_ai_credits"], measurement(0, 1))
        self.assertEqual(old["input_tokens"], measurement(0, 1))
        raw = export()
        raw["modelMetrics"]["engine"]["totalNanoAiu"] = 9000000000
        raw["aiCreditsStatus"] = "partial"
        self.assertFalse(usage(raw)["totals"]["nano_ai_credits"]["complete"])
        raw["aiCreditsStatus"] = "complete"
        self.assertEqual(usage(raw)["totals"]["nano_ai_credits"], measurement(2500000000))
        for bad in [True, -1, 1.5, float("inf"), "100"]:
            raw["totalNanoAiu"] = bad
            self.assertEqual(usage(raw)["totals"]["nano_ai_credits"], measurement(0, 1))


class PersistenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sf-metrics-ledger-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        write_state(self.home)

    def recorder(self):
        r = metrics().MetricsRecorder(self.home)
        self.addCleanup(r.close)
        return r

    def observe(self, recorder, oid, identity="source", raw=None):
        recorder.observe(oid, {"source_kind": "usage", "source_identity": identity,
                               "usage": usage(raw), "raw_usage": raw})

    def test_duplicate_reopen_and_distinct_real_invocations(self):
        r = self.recorder()
        oid = r.start(operation("unused", raw=export()))
        self.observe(r, oid, raw=export())
        r.finish(oid, {"outcome": "ok", "duration_seconds": 12, "process_exit": 0})
        before = r.report(["run"])["totals"]["input_tokens"]
        self.assertEqual(before, measurement(100))
        for _ in range(3):
            self.observe(r, oid, raw=export())
        r.close()
        r = self.recorder()
        self.observe(r, oid, raw=export())
        self.assertEqual(r.report(["run"])["totals"]["input_tokens"], before)
        second = r.start(operation("unused2", raw=export(), session_id="distinct"))
        self.observe(r, second, identity="source2", raw=export())
        self.assertEqual(r.report(["run"])["totals"]["input_tokens"], measurement(200))

    def test_missing_observation_enriches_in_place_and_conflict_is_diagnosed(self):
        r = self.recorder()
        oid = r.start(operation("unused"))
        self.observe(r, oid)
        self.assertEqual(r.report(["run"])["totals"]["input_tokens"], measurement(0, 1))
        self.observe(r, oid, raw=export())
        self.assertEqual(r.report(["run"])["totals"]["input_tokens"], measurement(100))
        self.observe(r, oid, raw=export((999, 20, 60, 5, 3)))
        report = r.report(["run"])
        self.assertNotEqual(report["totals"]["input_tokens"]["known"], 1099)
        self.assertIn("conflict", json.dumps(report).lower())

    def test_interrupted_owner_remains_unknown_after_two_reconciliations(self):
        r = self.recorder()
        oid = r.start(operation("unused", finished_at=None, duration=None, outcome="pending"))
        r.close()
        r = self.recorder()
        for _ in range(2):
            r.reconcile(self.home / "runs" / "run")
        report = r.report(["run"])
        [row] = [o for o in report["runs"][0]["operations"] if o["operation_id"] == oid]
        self.assertNotEqual(row["outcome"], "ok")
        self.assertEqual(report["totals"]["active_seconds"], measurement(0, 1))

    def test_separate_run_writers_have_unique_durable_identities(self):
        for i in range(8):
            write_state(self.home, f"run-{i}")
        # Initialize schema before exercising short independent transactions.
        self.recorder()

        def writer(i):
            r = metrics().MetricsRecorder(self.home)
            try:
                oid = r.start(operation("unused", run_id=f"run-{i}", raw=export()))
                self.observe(r, oid, identity=f"source-{i}", raw=export())
                r.finish(oid, {"outcome": "ok", "duration_seconds": 1})
                return oid
            finally:
                r.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(writer, range(8)))
        self.assertEqual(len(set(ids)), 8)
        self.assertEqual(self.recorder().report([f"run-{i}" for i in range(8)])
                         ["totals"]["input_tokens"], measurement(800))

    def test_seeded_source_ledgers_match_keyed_insertion_on_replay(self):
        rng = random.Random(421)
        r = self.recorder()
        expected = 0
        for case in range(40):
            n = rng.randrange(10000)
            raw = export((n, 0, 0, 0, 0))
            fresh = case % 3 != 0
            oid = r.start(operation(f"unused-{case}", raw=None, session_id=f"session-{case}", resumed=not fresh))
            observation = {"source_kind": "usage", "source_identity": f"source-{case}",
                           "usage": usage(raw, fresh=fresh), "raw_usage": raw}
            for _ in range(rng.randrange(1, 8)):
                r.observe(oid, observation)
            expected += n if fresh else 0
            got = r.report(["run"])["totals"]["input_tokens"]
            self.assertEqual(got, measurement(expected, (case // 3) + 1))
        print("impl and keyed-insertion model agree on 40 ledgers")

    def test_conflicting_session_or_log_ownership_does_not_double_charge(self):
        for conflict in ("session", "source"):
            home = self.home / conflict
            write_state(home)
            r = metrics().MetricsRecorder(home)
            self.addCleanup(r.close)
            for i in range(2):
                oid = r.start(operation(f"unused-{i}", session_id="shared" if conflict == "session" else f"new-{i}"))
                self.observe(r, oid, identity="shared" if conflict == "source" else f"source-{i}", raw=export())
            got = r.report(["run"])
            self.assertLessEqual(got["totals"]["input_tokens"]["known"], 100)
            self.assertFalse(got["totals"]["input_tokens"]["complete"])
            self.assertTrue(got["diagnostics"])

    def test_process_termination_at_committed_boundaries_survives_reopen(self):
        code = """
import json, os, sys
from pathlib import Path
from factory.metrics import MetricsRecorder, normalize_usage, attribute_usage
r = MetricsRecorder(Path(sys.argv[1]))
oid = r.start(json.loads(sys.argv[3]))
print(oid, flush=True)
if int(sys.argv[2]) >= 1:
    raw = json.loads(sys.argv[4])
    r.observe(oid, {"source_kind":"usage", "source_identity":"source",
                   "usage":attribute_usage(normalize_usage(raw, source="source"), fresh_session=True),
                   "raw_usage":raw})
if int(sys.argv[2]) >= 2:
    r.finish(oid, {"outcome":"ok", "duration_seconds":12, "process_exit":0})
os._exit(0)
"""
        for boundary in range(3):
            home = self.home / f"boundary-{boundary}"
            write_state(home)
            context = operation("unused", duration=None, finished_at=None, outcome="pending")
            child = subprocess.run([sys.executable, "-c", code, str(home), str(boundary),
                                    json.dumps(context), json.dumps(export())],
                                   cwd=str(ROOT), text=True, capture_output=True, timeout=30)
            self.assertEqual(child.returncode, 0, child.stderr)
            r = metrics().MetricsRecorder(home)
            self.addCleanup(r.close)
            for _ in range(2):
                r.reconcile(home / "runs" / "run")
            got = r.report(["run"])
            self.assertEqual(got["totals"]["input_tokens"], measurement(100) if boundary else measurement(0, 1))
            matching = [o for o in got["runs"][0]["operations"] if o["operation_id"] == child.stdout.strip()]
            self.assertEqual(len(matching), 1)
            self.assertEqual(matching[0]["outcome"] == "ok", boundary == 2)

    def test_locked_corrupt_and_unwritable_sidecar_warn_without_raising(self):
        r = self.recorder()
        r.close()
        lock = sqlite3.connect(self.home / "metrics.db", timeout=0.1)
        self.addCleanup(lock.close)
        lock.execute("BEGIN EXCLUSIVE")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            r = self.recorder()
            oid = r.start(operation("unused"))
            r.observe(oid, {"source_kind": "usage", "source_identity": "locked", "usage": usage(export())})
            r.finish(oid, {"outcome": "ok"})
            r.close()
        self.assertTrue(oid)
        self.assertTrue(stderr.getvalue().strip())
        lock.rollback()
        lock.close()
        for kind in ("corrupt", "directory"):
            home = self.home / kind
            home.mkdir()
            if kind == "corrupt":
                (home / "metrics.db").write_bytes(b"not sqlite")
            else:
                (home / "metrics.db").mkdir()
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                broken = metrics().MetricsRecorder(home)
                token = broken.start({"phase": "code"})
                broken.finish(token, {"outcome": "ok"})
                report = broken.report()
                broken.close()
            self.assertFalse(report["coverage"]["storage_available"])
            self.assertFalse(report["coverage"]["history_complete"])
            self.assertTrue(report["diagnostics"])
            self.assertTrue(stderr.getvalue().strip())


if __name__ == "__main__":
    unittest.main(verbosity=2)
