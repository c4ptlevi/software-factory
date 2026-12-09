"""Report contract and generated finite ownership forests, porting Spec's accounting model."""
from __future__ import annotations

import random
import unittest

from test_metrics import export, measurement, metrics, operation, run_record


def report(ops, runs=None):
    return metrics().summarize([run_record()] if runs is None else runs, ops)


def ratio_number(value):
    return value["known"] if isinstance(value, dict) else value


class SummaryTest(unittest.TestCase):
    def test_missing_usage_keeps_twelve_seconds_and_checked_outcome(self):
        got = report([operation("missing", duration=12, raw=None, outcome="fail", process_exit=0)])
        self.assertEqual(got["totals"]["active_seconds"], measurement(12))
        self.assertEqual(got["totals"]["input_tokens"], measurement(0, 1))
        self.assertEqual(got["totals"]["nano_ai_credits"], measurement(0, 1))
        self.assertEqual(got["runs"][0]["operations"][0]["outcome"], "fail")

    def test_failed_finished_run_is_in_fleet_cost_and_first_pass_denominator(self):
        runs = [run_record("good"), run_record("bad", status="failed")]
        ops = [operation("good-call", run_id="good", duration=10, raw=export()),
               operation("bad-call", run_id="bad", duration=5, raw=export((40, 0, 0, 0, 0)),
                         outcome="fail", causes=["evidence_failed"])]
        got = report(ops, runs)
        first = got["rates"]["first_pass"]
        self.assertEqual((ratio_number(first["numerator"]), ratio_number(first["denominator"]), first["value"]),
                         (1, 2, 0.5))
        self.assertEqual(got["rates"]["input_tokens_per_verified_run"]["value"], 140)
        self.assertEqual(got["rates"]["active_seconds_per_verified_run"]["value"], 15)
        # Unassigned maintenance belongs in all-local totals, not fleet efficiency.
        ops.append(operation("unassigned", run_id=None, phase="librarian", cost_class="maintenance",
                             raw=export((99, 0, 0, 0, 0)), duration=99))
        got = report(ops, runs)
        self.assertEqual(got["rates"]["input_tokens_per_verified_run"]["value"], 140)
        self.assertTrue(got["unassigned"])

    def test_embedded_retrospective_and_generated_skills_are_non_additive(self):
        ops = [
            operation("design", phase="design", duration=15, raw=export((50, 0, 0, 0, 0))),
            operation("retro", phase="retro", parent="design", duration=2, raw=export((50, 0, 0, 0, 0)),
                      shared_cost_owner="design", duration_basis="shared_phase"),
            operation("librarian", phase="librarian", cost_class="maintenance", duration=8,
                      raw=export((30, 0, 0, 0, 0))),
        ]
        ops += [operation(f"skill-{i}", phase="skill_generation", parent="librarian",
                          raw=export((30, 0, 0, 0, 0)), cost_class="maintenance",
                          shared_cost_owner="librarian", duration_basis="shared_maintenance", skill=f"skill-{i}")
                for i in range(2)]
        got = report(ops)
        self.assertEqual(got["totals"]["input_tokens"], measurement(80))
        self.assertEqual(got["totals"]["active_seconds"], measurement(23))
        classes = got["runs"][0]["overhead"]
        self.assertEqual(classes["maintenance"]["input_tokens"], measurement(30))

    def test_seeded_forests_match_disjoint_class_and_outermost_time_model(self):
        rng = random.Random(1907)
        names = ("delivery", "retry", "replan", "maintenance")
        for case in range(400):
            ops, buckets, seconds, tokens = [], dict.fromkeys(names, 0), 0, 0
            for root in range(rng.randrange(1, 7)):
                duration, value = rng.randrange(100), rng.randrange(1000)
                maintenance, replan, repeated = rng.choice([False, True]), rng.randrange(3), rng.choice([False, True])
                # Direct port of Spec.classify; the partition sums each unique charge once.
                cost = ("maintenance" if maintenance else "replan" if replan > 0 else
                        "retry" if repeated else "delivery")
                oid = f"{case}-{root}"
                ops.append(operation(oid, phase="librarian" if maintenance else "code", duration=duration,
                                     raw=export((value, 0, 0, 0, 0)), cost_class=cost,
                                     replan=replan, repeated_execution=repeated))
                buckets[cost] += value
                seconds += duration
                tokens += value
                for child in range(rng.randrange(4)):
                    val = rng.randrange(1000)
                    shared = rng.choice([True, False])
                    ops.append(operation(f"{oid}-{child}", parent=oid, duration=rng.randrange(100),
                                         raw=export((val, 0, 0, 0, 0)), cost_class=cost,
                                         replan=replan, repeated_execution=repeated,
                                         shared_cost_owner=oid if shared else None))
                    if not shared:
                        buckets[cost] += val
                        tokens += val
            got = report(ops)
            self.assertEqual(got["totals"]["input_tokens"], measurement(tokens))
            self.assertEqual(got["totals"]["active_seconds"], measurement(seconds))
            by_class = got["runs"][0]["overhead"]
            for name in names:
                self.assertEqual(by_class[name]["input_tokens"], measurement(buckets[name]), (case, name))
            self.assertEqual(sum(by_class[name]["input_tokens"]["known"] for name in names), tokens)
        print("impl and ownership model agree on 400 forests")

    def test_watch_is_non_additive_but_responder_is_active(self):
        ops = [operation("watch", phase="watch", step="watch", duration=100, raw=export((0, 0, 0, 0, 0))),
               operation("respond", phase="respond", parent="watch", duration=7, raw=export()),
               operation("nested", parent="respond", duration=3, raw=export((0, 0, 0, 0, 0)))]
        self.assertEqual(report(ops)["totals"]["active_seconds"], measurement(7))
        ops[1]["duration_seconds"] = None
        self.assertEqual(report(ops)["totals"]["active_seconds"], measurement(0, 1))

    def test_unknown_cost_or_zero_denominator_yields_null_efficiency(self):
        for runs, ops in [
            ([], []),
            ([run_record(status="failed")], [operation("failed", outcome="fail", raw=export())]),
            ([run_record()], [operation("missing", raw=None)]),
            ([run_record()], [operation("resumed", raw=None, resumed=True)]),
        ]:
            got = report(ops, runs)
            self.assertIsNone(got["rates"]["input_tokens_per_verified_run"]["value"])
        zero = report([operation("zero", raw=export((0, 0, 0, 0, 0)))])
        self.assertEqual(zero["rates"]["input_tokens_per_verified_run"]["value"], 0)
        missing = report([operation("known", raw=export((10, 0, 0, 0, 0))),
                          operation("missing", raw=None)])
        self.assertEqual(missing["totals"]["input_tokens"], measurement(10, 1))
        self.assertIsNone(missing["rates"]["input_tokens_per_verified_run"]["value"])

    def test_replan_retry_unknown_and_running_histories_are_not_first_pass(self):
        runs = [run_record("retry"), run_record("replan"), run_record("legacy"),
                run_record("running", status="running", finished=None)]
        ops = [operation("retry-1", run_id="retry", raw=export(), outcome="fail"),
               operation("retry-2", run_id="retry", raw=export(), resumed=True,
                         repeated_execution=True, cost_class="retry", attempt="r0p0i1"),
               operation("replan-1", run_id="replan", raw=export(), outcome="fail"),
               operation("replan-2", run_id="replan", raw=export(), replan=1, attempt="r0p1i0",
                         cost_class="replan"),
               operation("running", run_id="running", raw=export(), outcome="pending")]
        got = report(ops, runs)
        rate = got["rates"]["first_pass"]
        self.assertEqual(ratio_number(rate["numerator"]), 0)
        self.assertEqual(ratio_number(rate["denominator"]), 2)
        self.assertGreaterEqual(got["coverage"]["eligibility_unknown"], 1)

    def test_eval_two_of_three_explicit_batches_and_no_process_exit_override(self):
        ops = [operation(f"case-{i}", phase="eval", cost_class="maintenance", skill="skill",
                         version=2, case=str(i), batch="20260101-a", raw=export(),
                         outcome="ok" if i < 2 else "fail", process_exit=17 if i == 0 else 0)
               for i in range(3)]
        got = report(ops)
        batches = got["runs"][0]["evals"]
        text = str(batches)
        self.assertIn("skill", text)
        self.assertIn("20260101-a", text)
        # Locate the explicit rate independent of whether the renderer groups skill/version/batch as lists or maps.
        def ratios(node):
            if isinstance(node, dict):
                if {"numerator", "denominator", "value"} <= node.keys():
                    yield node
                for value in node.values():
                    yield from ratios(value)
            elif isinstance(node, list):
                for value in node:
                    yield from ratios(value)
        self.assertTrue(any(ratio_number(r["numerator"]) == 2 and
                            ratio_number(r["denominator"]) == 3 and abs(r["value"] - 2 / 3) < 1e-12
                            for r in ratios(batches)), batches)

    def test_expected_baseline_failures_are_not_validation_failures(self):
        ops = [
            operation("baseline", phase="verify", step="baseline", outcome="ok", raw=export(),
                      causes=[], expected_baseline_failures=["E1"]),
            operation("validation", step="validate", outcome="fail", raw=export(),
                      causes=["evidence_failed"], failed_evidence=["E1", "E2"]),
        ]
        failed = report(ops)["runs"][0]["validation_failures"]
        self.assertEqual(len(failed), 1)
        self.assertIn("validation", str(failed))


if __name__ == "__main__":
    unittest.main(verbosity=2)
