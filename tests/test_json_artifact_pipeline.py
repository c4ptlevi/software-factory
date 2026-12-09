"""Real Git/Lean, fake-agent lifecycle checks for JSON-only and historical runs."""
from __future__ import annotations

import subprocess
import sys

from support import FactoryCase, git
from factory import proofkit as pk
from factory import verification as vf
from factory.orchestrator import Factory
from factory.util import read_json, write_json, write_text


class JsonArtifactPipelineTest(FactoryCase):
    def test_fresh_run(self):
        origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", str(origin))
        git(self.repo, "remote", "add", "origin", str(origin))
        git(self.repo, "push", "-q", "origin", "main")
        self.scenario(librarian_skill=False)
        f = self.factory(publish=True, skills={"max_evals_per_run": 0})
        state = f.run()
        self.assertEqual(state["status"], "verified", state["failure_reason"])
        for name in ("design.md", "verification-plan.md"):
            self.assertFalse(f.docs.path(name).exists(), name)
        for name in ("design.json", "verification-plan.json", "spec/Spec.lean", "proof.json", "proof.md"):
            self.assertTrue(f.docs.path(name).is_file(), name)
        lock = read_json(f.docs.path(pk.LOCK_FILE))
        self.assertEqual(pk.check_lock(lock, f.worktree), [])
        self.assertEqual(set(lock["files"]), {
            ".factory/design.json", ".factory/verification-plan.json", ".factory/spec/Spec.lean",
            "tests/diff_clamp.py", "tests/test_clamp.py"})
        proof = read_json(f.docs.path(pk.PROOF_JSON))
        self.assertEqual(proof["baseline"], {"E1": "fails", "E2": "fails", "E3": "holds"})
        self.assertEqual(proof["verdict"], "pass")
        self.assertEqual({i: s["status"] for i, s in proof["status"]["requirements"].items()},
                         {"R1": "proved", "R2": "proved"})
        human = f.docs.path("proof.md").read_text(encoding="utf-8")
        self.assertIn("result stays in range", human)
        self.assertIn("theorem R1_in_range", human)
        self.assertIn(human.strip(), self.gh()["pulls"]["1"]["body"])
        branch, title = state["branch"], state["task"]["title"]
        self.assertEqual(git(self.repo, "log", "--format=%s", f"main..{branch}").splitlines(),
                         [title, f"{title}: tests"])
        self.assertEqual(git(self.repo, "diff", "--name-only", f"{branch}~2", f"{branch}~1").splitlines(),
                         ["tests/diff_clamp.py", "tests/test_clamp.py"])
        self.assertEqual(git(self.repo, "diff", "--name-only", f"{branch}~1", branch).splitlines(), ["mathx.py"])

    def test_legacy_resume(self):
        self.scenario(librarian_skill=False)
        f = self.factory(skills={"max_evals_per_run": 0})
        self.assertEqual(f.run()["status"], "verified")
        write_text(f.docs.path("design.md"), "# STALE_LEGACY_DESIGN\nRename the CLI flags.\n")
        write_text(f.docs.path("verification-plan.md"), "# STALE_LEGACY_PLAN\n")
        design, plan = vf.load(f.docs)
        design["notes"] = "Keep the existing CLI flags."
        plan["support_files"] = [".factory/design.md"]
        write_json(f.docs.path(pk.DESIGN_FILE), design)
        write_json(f.docs.path(pk.PLAN_FILE), plan)
        lock = vf.freeze(plan, f.docs, None)
        lock["freeze_commit"] = f.git.commit_all("fixture: historical explicitly locked support")
        write_json(f.docs.path(pk.LOCK_FILE), lock)
        f.git.commit_all("fixture: stored historical lock")
        f.state["freeze_commit"] = lock["freeze_commit"]
        f.save()
        paths = [f.docs.path(name) for name in ("design.md", "verification-plan.md", pk.LOCK_FILE)]
        original = [p.read_bytes() for p in paths]
        f.close()
        resumed = Factory.load(f.cfg, f.home, f.run_id)
        self.addCleanup(resumed.close)
        vr, human = resumed.prove()
        self.assertTrue(vr["passed"], vr["plan_errors"])
        self.assertIn("Keep the existing CLI flags.", human)
        self.assertNotIn("STALE_LEGACY", human)
        self.assertEqual([p.read_bytes() for p in paths], original)
        self.assertEqual(pk.check_lock(lock, resumed.worktree), [])
        cmd = [sys.executable, "-m", "factory.proofkit", "--dir", str(resumed.docs.dir)]
        reproduction = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        self.assertEqual(reproduction.returncode, 0, reproduction.stdout + reproduction.stderr)
        self.assertEqual([p.read_bytes() for p in paths], original)
