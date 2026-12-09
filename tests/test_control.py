"""Differential test: factory/control.py agrees with the Lean controller model on every state of a grid."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from factory import control  # noqa: E402
from factory.proofkit import find_tool  # noqa: E402

SPEC = ROOT / "verification" / "spec" / "Factory.lean"
LEAN = find_tool("lean")


def parse(words: list[str]) -> dict:
    stage, it, rp, rev, ver = words
    return {"stage": stage, "iter": int(it), "replans": int(rp), "rev": int(rev), "verified": ver == "true"}


@unittest.skipUnless(LEAN, "Lean 4 not found (set ELAN_HOME or put lean on PATH)")
class ControlMatchesLean(unittest.TestCase):
    def test_grid(self):
        out = subprocess.run([LEAN, "--run", str(SPEC)], capture_output=True, text=True, timeout=600)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        lines = out.stdout.splitlines()
        self.assertGreater(len(lines), 8000)
        for line in lines:
            w = line.split()
            lim = {"tries": dict(zip(control.NEXT, map(int, w[0:3]))), "max_replans": int(w[3]),
                   "max_rounds": int(w[4])}
            got = control.step(lim, parse(w[5:10]), w[10])
            self.assertEqual(got, (parse(w[12:17]), w[17]), line)


if __name__ == "__main__":
    unittest.main()
