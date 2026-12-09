"""End-to-end factory runs against a scratch repo with the fake Copilot CLI and fake gh (real Lean, real git)."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from fake_copilot import DIFF_TEST, GOOD_IMPL, GOOD_R2, SPEC
from support import FactoryCase, git, needs_lean
from factory import proofkit as pk
from factory import skills
from factory import verification as vf
from factory.util import read_json, write_text

DESIGN = {
    "requirements": [{"id": "R1", "text": "in range", "priority": "must"}],
    "assumptions": [{"id": "A1", "statement": "conforms", "category": "implementation"}],
    "decisions": [{"id": "D1", "choice": "if-chain", "rationale": "defined for lo > hi"}],
}
PLAN = {"lean_map": {"R1": ["Spec.R1_in_range"], "A1": ["Spec.A1_conforms"], "D1": ["Spec.clamp"]},
        "evidence": [{"id": "E1", "kind": "differential", "validates": ["A1", "D1"], "command": ["python", "t.py"]}]}


@needs_lean
class ProofkitTest(FactoryCase):
    """The formal layer rejects proofs that do not really prove anything."""

    def check(self, spec: str) -> tuple[list[str], dict]:
        spec_dir = self.tmp / "spec"
        write_text(spec_dir / "Spec.lean", spec)
        lean = pk.lean_check(spec_dir, "Spec.lean", work_dir=self.tmp / "lean-work", timeout=300)
        errors, _warnings, analysis = pk.validate_plan(DESIGN, PLAN, lean, self.repo)
        return errors, analysis

    def test_sound_spec_reports_assumptions_per_theorem(self):
        errors, analysis = self.check(SPEC.replace("RPROOF", GOOD_R2))
        self.assertEqual(errors, [])
        self.assertEqual(analysis["theorems"]["Spec.R1_in_range"]["assumptions"], ["A1"])
        self.assertEqual(analysis["decisions"]["D1"]["theorems"], ["Spec.R1_in_range", "Spec.R2_identity"])

    def test_sorry_is_rejected(self):
        spec = SPEC.replace("RPROOF", GOOD_R2).replace(
            "  rw [A1_conforms]\n  unfold clamp\n  split\n  · omega\n  · split <;> omega\n\n/-- R2", "  sorry\n\n/-- R2", 1)
        errors, _ = self.check(spec)
        self.assertTrue(any("R1: theorem Spec.R1_in_range uses sorry" in e for e in errors), errors)

    def test_hidden_axiom_is_rejected(self):
        spec = SPEC.replace("RPROOF", GOOD_R2).replace(
            "end Spec", "axiom shortcut : forall lo hi x : Int, lo <= x\n\nend Spec")
        errors, _ = self.check(spec)
        self.assertTrue(any("axiom Spec.shortcut" in e and "hidden assumptions" in e for e in errors), errors)

    def test_broken_proof_is_a_lean_error(self):
        errors, _ = self.check(SPEC.replace("RPROOF", "rfl"))
        self.assertTrue(any(e.startswith("Lean ") for e in errors), errors)


@needs_lean
class PipelineTest(FactoryCase):
    def phases(self, f) -> list[tuple[str, str, bool]]:
        return [(a["phase"], a["attempt"], a["resumed"]) for a in f.state["attempts"]]

    def test_happy_path_validates_proves_and_learns(self):
        f = self.factory(copilot={"echo": True})
        state = f.run()
        self.assertEqual(state["status"], "validated", state.get("failure_reason"))
        self.assertEqual(state["stage"], "done")
        rid, d = f.run_id, f.docs
        design_log = (f.run_dir / "logs" / "design-r0p0.jsonl").read_text(encoding="utf-8")
        self.assertIn('"apply_patch"', design_log)
        self.assertNotIn("tool_call_delta", design_log, "streaming deltas are not logged")

        proof = read_json(d.path(vf.PROOF_JSON))
        self.assertEqual(proof["verdict"], "pass")
        reqs = proof["status"]["requirements"]
        self.assertEqual({k: v["status"] for k, v in reqs.items()}, {"R1": "proved", "R2": "proved"})
        self.assertEqual(proof["status"]["assumptions"]["A1"]["status"], "validated")
        self.assertEqual(proof["status"]["decisions"]["D1"]["status"], "proved+tested")
        self.assertEqual(proof["baseline"], {"E1": "non-vacuous", "E2": "non-vacuous", "E3": "holds"})
        tracked = git(f.worktree, "ls-files").splitlines()
        for name in (vf.DESIGN_MD, vf.DESIGN_JSON, vf.PLAN_FILE, vf.PLAN_MD, vf.LOCK_FILE, vf.BASELINE_FILE,
                     vf.PROOF_JSON, vf.PROOF_MD, vf.REPRODUCE, "spec/Spec.lean", "spec/lean-toolchain"):
            self.assertIn(d.relpath(name), tracked)
        log = git(f.worktree, "log", "--format=%s")
        self.assertIn("factory: freeze design + verification plan", log)
        self.assertIn("Co-authored-by: Copilot", git(f.worktree, "log", "-1", "--format=%B"))
        self.assertEqual(git(self.repo, "log", "--format=%s"), "initial", "the user's branch is untouched")

        code_call = next(c for c in self.calls() if c["role"] == "code")
        self.assertIn(f"write({d.rel}/**)", code_call["deny"])
        self.assertIn("write(tests/diff_clamp.py)", code_call["deny"])
        verify_call = next(c for c in self.calls() if c["role"] == "verify")
        self.assertIn(f"write({d.rel}/design.json)", verify_call["deny"])

        mem = f.home / "memory" / rid
        for phase in ("design-r0p0", "verify-r0p0", "code-r0p0i1"):
            retro = read_json(mem / f"{phase}.json")
            self.assertTrue(retro["captured"], phase)
            self.assertEqual(retro["via"], "in-call", phase)
        self.assertNotIn("retro", [c["role"] for c in self.calls()], "retrospectives cost no extra Copilot call")
        self.assertEqual([s["name"] for s in read_json(mem / "verify-r0p0.json")["skills_used"]],
                         ["lean-design-spec", "verification-evidence-plan"])
        vault = f.home / "vault"
        for note in (f"Runs/{rid}.md", f"Memory/{rid}/verify-r0p0.md", "00 Index.md", "Skills/Skills Report.md",
                     "Skills/lean-design-spec.md", "Patterns/Differential test against a Lean model.md"):
            self.assertTrue((vault / note).exists(), note)

        led = skills.Ledger(f.home / "skills.db")
        self.addCleanup(led.close)
        used = {(r["skill"], r["phase"]) for r in led.q("SELECT skill, phase FROM skill_usage WHERE run_id=?", [rid])}
        self.assertIn(("lean-design-spec", "verify"), used)
        self.assertIn(("design-doc", "design"), used)
        fb = led.q("SELECT helpful, worked FROM skill_feedback WHERE skill='lean-design-spec'")
        self.assertEqual([(r["helpful"], r["worked"]) for r in fb], [(4.0, 1)])
        self.assertTrue(led.q("SELECT 1 FROM phase_outcomes WHERE phase='code' AND success=1"))
        evals = {r["variant"]: r["passed"] for r in
                 led.q("SELECT variant, passed FROM skill_evals WHERE skill='model-differential-check'")}
        self.assertEqual(evals, {"with": 1}, "the librarian's new skill was evaluated (with the skill; A/B is opt-in)")
        self.assertTrue((f.home / "skills" / "model-differential-check" / "meta.json").exists())

    def test_tampered_tests_are_restored_and_bug_is_fixed_in_next_iteration(self):
        self.scenario(bug_iterations=1, tamper=True)
        f = self.factory(skills={"auto_eval": "none"}, knowledge={"run_librarian": False})
        state = f.run()
        self.assertEqual(state["status"], "validated", state.get("failure_reason"))
        self.assertEqual(state["code_iter"], 2)
        self.assertEqual(len(state["failures"]), 1)
        self.assertEqual(state["failures"][0]["restored"], ["tests/diff_clamp.py"])
        self.assertIn("clamp(", Path(state["failures"][0]["report"]).read_text(encoding="utf-8"))
        self.assertEqual((f.worktree / "tests" / "diff_clamp.py").read_text(encoding="utf-8"), DIFF_TEST)
        self.assertIn(("code", "r0p0i2", True), self.phases(f), "iteration 2 resumes the coder's session")
        self.assertIn("restore frozen verification files", git(f.worktree, "log", "--format=%s"))

    def test_persistent_failure_replans_then_gives_up_with_history(self):
        self.scenario(bug_iterations=99)
        f = self.factory(loop={"max_code_iterations": 1, "max_replans": 1},
                         skills={"auto_eval": "none"}, knowledge={"run_librarian": False})
        state = f.run()
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["replans_total"], 1)
        self.assertIn("still failing after 1 implementation iteration", state["failure_reason"])
        history = (f.run_dir / "history.md").read_text(encoding="utf-8")
        self.assertEqual(history.count(" failed\n"), 2, history)
        self.assertTrue((f.run_dir / "replans" / "r0p0" / "docs" / vf.DESIGN_JSON).exists())
        self.assertEqual([p for p, a, r in self.phases(f) if not r], ["design", "verify", "code"] * 2)
        proof = read_json(f.docs.path(vf.PROOF_JSON))
        self.assertEqual(proof["verdict"], "fail", "the failed attempt still gets an honest proof report")
        self.assertEqual(proof["status"]["assumptions"]["A1"]["status"], "violated")

    def test_falsified_environment_assumption_goes_back_to_design_before_coding(self):
        self.scenario(env_broken=True)
        f = self.factory(loop={"max_replans": 0}, skills={"auto_eval": "none"}, knowledge={"run_librarian": False})
        state = f.run()
        self.assertEqual(state["status"], "failed")
        self.assertIn("falsified assumption(s) A2", state["failure_reason"])
        self.assertNotIn("code", [p for p, _a, _r in self.phases(f)])
        self.assertTrue(any(f.run_dir.glob("reports/baseline-*.md")))

    def test_design_and_plan_fix_rounds_resume_the_same_session(self):
        self.scenario(design_invalid_first=True, verify_sorry_first=True)
        f = self.factory(skills={"auto_eval": "none"}, knowledge={"run_librarian": False})
        state = f.run()
        self.assertEqual(state["status"], "validated", state.get("failure_reason"))
        phases = self.phases(f)
        self.assertEqual(phases[:4], [("design", "r0p0", False), ("design", "r0p0", True),
                                      ("verify", "r0p0", False), ("verify", "r0p0", True)])
        check = (f.run_dir / "reports" / "plan-check-r0p0-0.md").read_text(encoding="utf-8")
        self.assertIn("uses sorry", check)
        self.assertTrue(any(f.run_dir.glob("reports/design-check-r0p0-1.md")))

    def test_custom_stage_changes_are_kept_only_while_validation_passes(self):
        brief = write_text(self.tmp / "changelog-brief.md", "# Stage $stage of run $run_id\nWrite CHANGELOG.md.\n")
        over = dict(pipeline=["design", "verify", "code", "changelog", "wrapup"],
                    phases={"changelog": {"agent": "custom-step", "brief": str(brief)}},
                    skills={"auto_eval": "none"}, knowledge={"run_librarian": False})
        self.scenario(retro_missing=["custom-step"])
        f = self.factory(**over)
        state = f.run()
        self.assertEqual(state["status"], "validated", state.get("failure_reason"))
        self.assertTrue((f.worktree / "CHANGELOG.md").exists())
        self.assertEqual(state["validation"]["tag"], "changelog-r0p0", "the custom stage's changes were re-validated")
        self.assertEqual(read_json(f.docs.path(vf.PROOF_JSON))["verdict"], "pass", "wrapup proves without publish")
        self.assertIn(f"# Stage changelog of run {f.run_id}",
                      (f.run_dir / "briefs" / "changelog-r0p0.md").read_text(encoding="utf-8"))
        retro = read_json(f.home / "memory" / f.run_id / "changelog-r0p0.json")
        self.assertEqual((retro["via"], retro["captured"]), ("resume", True), "missing in-call retro -> resume")

        self.scenario(custom_breaks=True)
        g = self.factory(**over)
        state = g.run()
        self.assertEqual(state["status"], "validated", state.get("failure_reason"))
        self.assertEqual((g.worktree / "mathx.py").read_text(encoding="utf-8"), GOOD_IMPL, "broken change reverted")
        self.assertEqual(state["validation"]["tag"], "code-r0p0i1")
        step = next(a for a in state["attempts"] if a["phase"] == "changelog")
        self.assertFalse(step["success"])
        self.assertIn("changes reverted", step["detail"])


@needs_lean
class PublishWatchTest(FactoryCase):
    def test_publish_pr_then_answer_review_with_a_revision(self):
        origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", str(origin))
        git(self.repo, "remote", "add", "origin", str(origin))
        git(self.repo, "push", "-q", "origin", "main")
        f = self.factory(publish=True, watch=True, skills={"auto_eval": "none"}, knowledge={"run_librarian": False})
        polls = []

        def reviewer(_seconds):
            polls.append(1)
            gh = self.gh()
            if len(polls) == 1:
                gh["review_comments"]["1"] = [{
                    "id": 501, "body": "CHANGE: also clamp floats", "path": "mathx.py", "line": 2,
                    "diff_hunk": "@@ -0,0 +1 @@\n+def clamp", "user": {"login": "alice", "type": "User"},
                    "author_association": "MEMBER", "created_at": "2026-01-01T01:00:00Z"}]
                gh["review_comments"].setdefault("1", [])
            elif len(polls) >= 2:
                gh["pulls"]["1"].update(state="closed", merged=True)
            self.set_gh(gh)

        f.sleep = reviewer
        state = f.run()
        gh = self.gh()
        pr = gh["pulls"]["1"]
        self.assertEqual(state["pr"]["number"], 1)
        self.assertEqual(state["status"], "published")
        self.assertEqual(pr["head"]["ref"], state["branch"])
        self.assertEqual(pr["base"]["ref"], "main")
        for needle in ("<!-- software-factory -->", "Verified", "## Verification proof", "📐 Design",
                       "Verification plan (frozen before implementation)", "Spec.R1_in_range"):
            self.assertIn(needle, pr["body"])
        self.assertIn(["PATCH", "repos/acme/widgets/pulls/1"], gh["calls"], "the revision updated the PR body")

        self.assertEqual(state["revision"], 1)
        self.assertEqual(state["watch"]["ended"], "merged")
        self.assertEqual(state["watch"]["rounds"], 1)
        replies = [c for c in gh["review_comments"]["1"] if c.get("in_reply_to_id") == 501]
        self.assertEqual(len(replies), 1)
        self.assertIn("Will do", replies[0]["body"])
        self.assertIn("Addressed in", replies[0]["body"])
        self.assertIn("<!-- software-factory -->", replies[0]["body"])
        triage = read_json(f.run_dir / "feedback" / "triage-1.json")
        self.assertTrue(triage["needs_change"])
        self.assertTrue((f.run_dir / "feedback" / "change-1.md").exists())
        self.assertIn(("design", "r1p0"), [(a["phase"], a["attempt"]) for a in state["attempts"]])
        pushed = git(self.tmp, "--git-dir", str(origin), "rev-parse", f"refs/heads/{state['branch']}")
        self.assertEqual(pushed, git(f.worktree, "rev-parse", "HEAD"))
        lock = read_json(f.docs.path(vf.LOCK_FILE))
        self.assertTrue(lock["files"])
        self.assertEqual(json.loads(json.dumps(read_json(f.docs.path(vf.PROOF_JSON))["revision"])), 1)


if __name__ == "__main__":
    unittest.main()
