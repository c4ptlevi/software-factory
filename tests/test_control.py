"""Differential check: `factory/control.py` matches proved `verification/spec/Factory.lean` on every grid state."""
from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

from factory import control

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "verification" / "spec" / "Factory.lean"


class ControlMirrorTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("lean"), "lean not on PATH")
    def test_lean_spec_proves_and_matches_python_grid(self) -> None:
        self.assertNotIn(b"\r", SPEC.read_bytes(), "Factory.lean must be LF-only")
        out = subprocess.run(["lean", "--run", str(SPEC)], capture_output=True, text=True, timeout=180, check=True)
        lines = [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
        self.assertGreater(len(lines), 5000)

        step_count = baseline_count = 0
        for line in lines:
            lhs, rhs = line.split(" -> ")
            toks = lhs.split()
            if toks[0] == "step":
                td, ta, tc, tm, mrl, mr, mo = map(int, toks[1:8])
                st = {
                    "stage": toks[8], "iter": int(toks[9]), "review_loops": int(toks[10]),
                    "replans": int(toks[11]), "rev": int(toks[12]), "verified": toks[13] == "true",
                }
                lim = {"tries": {"design": td, "acceptance": ta, "code": tc, "compact-pr": tm},
                       "max_review_loops": mrl, "max_replans": mr, "max_rounds": mo}
                nxt, eff = control.step(lim, st, toks[14])
                got = f"{nxt['stage']} {nxt['iter']} {nxt['review_loops']} {nxt['replans']} {nxt['rev']} {str(nxt['verified']).lower()} {eff}"
                self.assertEqual(got, rhs, f"Mismatch on {line}")
                step_count += 1
            elif toks[0] == "baseline":
                got = control.baseline_verdict(toks[1], toks[2] == "true", toks[3] == "true")
                self.assertEqual(got, rhs, f"Baseline mismatch on {line}")
                baseline_count += 1
        self.assertGreater(step_count, 5000)
        self.assertEqual(baseline_count, 12)

    def test_verify_critical_loops_back_bounded_and_timeout_exits(self) -> None:
        lim = {"tries": {"design": 2, "acceptance": 2, "code": 2, "compact-pr": 2},
               "max_review_loops": 2, "max_replans": 1, "max_rounds": 1}
        s = {"stage": "verify", "iter": 0, "review_loops": 0, "replans": 0, "rev": 0, "verified": False}
        s1, e1 = control.step(lim, s, "critical")
        self.assertEqual((s1["stage"], s1["review_loops"], e1), ("code", 1, "none"))
        # verify.minor loops once when review_loops == 0, then proceeds to compact-pr on next pass
        m1, me1 = control.step(lim, s, "minor")
        self.assertEqual((m1["stage"], m1["review_loops"], m1["verified"], me1), ("code", 1, False, "none"))
        m2, me2 = control.step(lim, {**s, "review_loops": 1}, "minor")
        self.assertEqual((m2["stage"], m2["review_loops"], m2["verified"], me2), ("compact-pr", 1, True, "none"))
        m0, me0 = control.step({**lim, "max_review_loops": 0}, s, "minor")
        self.assertEqual((m0["stage"], m0["verified"], me0), ("compact-pr", True, "none"))
        s_max = {**s, "review_loops": 2}
        s2, e2 = control.step(lim, s_max, "critical")
        self.assertEqual((s2["stage"], s2["replans"], e2), ("design", 1, "replan"))
        st, et = control.step(lim, s, "timeout")
        self.assertEqual((st["stage"], st["verified"], et), ("publish", False, "fail_run"))
        # verify.ok -> compact-pr (verified=True); compact-pr fail/timeout rolls back and preserves verified=True
        sm, em = control.step(lim, s, "ok")
        self.assertEqual((sm["stage"], sm["verified"], em), ("compact-pr", True, "none"))
        sm1, em1 = control.step(lim, sm, "fail")
        self.assertEqual((sm1["stage"], sm1["iter"], sm1["verified"], em1), ("compact-pr", 1, True, "rollback"))
        sm2, em2 = control.step(lim, sm1, "fail")
        self.assertEqual((sm2["stage"], sm2["verified"], em2), ("publish", True, "rollback"))
        smt, emt = control.step(lim, sm, "timeout")
        self.assertEqual((smt["stage"], smt["verified"], emt), ("publish", True, "rollback"))
        # verify.plan_defect routes straight to acceptance (not design) and exhausts replans cleanly
        sp, ep = control.step(lim, s, "plan_defect")
        self.assertEqual((sp["stage"], sp["replans"], sp["verified"], ep), ("acceptance", 1, False, "replan"))
        sp2, ep2 = control.step(lim, {**s, "replans": 1}, "plan_defect")
        self.assertEqual((sp2["stage"], sp2["verified"], ep2), ("publish", False, "fail_run"))


if __name__ == "__main__":
    unittest.main()
