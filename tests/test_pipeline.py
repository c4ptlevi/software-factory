"""End-to-end factory runs against a scratch repo with the fake Copilot CLI and fake gh (real Lean, real git).

The controller's decisions are proved in Lean and checked by test_control; these tests check that the driver carries
them out: the right agent calls, git state, reports, PR traffic and knowledge artifacts.
"""
from __future__ import annotations

import json
import unittest

from fake_copilot import DIFF_TEST, GOOD_IMPL, GOOD_R2, SPEC
from support import FactoryCase, git, needs_lean
from factory import memory
from factory import proofkit as pk
from factory import skills
from factory import verification as vf
from factory.util import read_json, write_text

DESIGN = {
    "kind": "feature",
    "requirements": [{"id": "R1", "text": "in range", "priority": "must"}],
    "assumptions": [{"id": "A1", "statement": "conforms", "category": "implementation"}],
    "decisions": [{"id": "D1", "choice": "if-chain", "rationale": "defined for lo > hi"}],
}
PLAN = {"lean_map": {"R1": ["Spec.R1_in_range"], "A1": ["Spec.A1_conforms"], "D1": ["Spec.clamp"]},
        "evidence": [{"id": "E1", "kind": "differential", "validates": ["A1", "D1"], "command": ["python", "t.py"]}]}
QUIET = {"skills": {"max_evals_per_run": 0}}
R1_PROOF = "  rw [A1_conforms]\n  unfold clamp\n  split\n  · omega\n  · split <;> omega\n\n/-- R2"


def steps(f) -> list[tuple[str, str, str]]:
    """The controller's decisions as the run logged them: (stage, outcome, effect)."""
    events = map(json.loads, (f.run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines())
    return [(e["stage"], e["outcome"], e["effect"]) for e in events if e["event"] == "step"]


@needs_lean
class ProofkitTest(FactoryCase):
    """The formal layer rejects proofs that do not really prove anything."""

    def check(self, spec: str) -> tuple[list[str], dict]:
        spec_dir = self.tmp / "spec"
        write_text(spec_dir / "Spec.lean", spec)
        lean = pk.lean_check(spec_dir, "Spec.lean", names=pk.lean_names(PLAN), timeout=300)
        errors, _warnings, analysis = pk.validate_plan(DESIGN, PLAN, lean, self.repo)
        return errors, analysis

    def test_sound_spec_reports_assumptions_per_theorem(self):
        errors, analysis = self.check(SPEC.replace("RPROOF", GOOD_R2))
        self.assertEqual(errors, [])
        self.assertEqual(analysis["theorems"]["Spec.R1_in_range"]["assumptions"], ["A1"])
        self.assertEqual(analysis["requirements"]["R1"], {"theorems": ["Spec.R1_in_range"], "assumptions": ["A1"]})

    def test_sorry_is_rejected(self):
        errors, _ = self.check(SPEC.replace("RPROOF", GOOD_R2).replace(R1_PROOF, "  sorry\n\n/-- R2", 1))
        self.assertTrue(any("R1: theorem Spec.R1_in_range uses sorry" in e for e in errors), errors)

    def test_hidden_axiom_is_rejected(self):
        spec = SPEC.replace("RPROOF", GOOD_R2).replace(R1_PROOF, "  exact shortcut lo hi x\n\n/-- R2", 1).replace(
            "/-- R1:", "axiom shortcut : forall lo hi x : Int, lo <= implClamp lo hi x /\\ implClamp lo hi x <= hi\n\n"
                       "/-- R1:", 1)
        errors, _ = self.check(spec)
        self.assertTrue(any("not design assumptions: Spec.shortcut" in e for e in errors), errors)

    def test_broken_proof_is_a_lean_error(self):
        errors, _ = self.check(SPEC.replace("RPROOF", "rfl"))
        self.assertTrue(any(e.startswith("Lean: ") for e in errors), errors)


@needs_lean
class PipelineTest(FactoryCase):
    def calls_by_role(self) -> list[tuple[str, bool]]:
        return [(c["role"], c["resumed"]) for c in self.calls()]

    def test_happy_path_validates_proves_and_learns(self):
        self.scenario(lessons_overflow=True)
        f = self.factory(copilot={"echo": True})
        state = f.run()
        self.assertEqual((state["status"], state["ctl"]["stage"]), ("verified", "done"), state["failure_reason"])
        rid, d = f.run_id, f.docs
        design_log = (f.run_dir / "logs" / "01-design-r0p0i0.jsonl").read_text(encoding="utf-8")
        self.assertIn('"apply_patch"', design_log)
        self.assertNotIn("tool_call_delta", design_log, "streaming deltas are not logged")

        proof = read_json(d.path(pk.PROOF_JSON))
        self.assertEqual(proof["verdict"], "pass")
        reqs = proof["status"]["requirements"]
        self.assertEqual({k: v["status"] for k, v in reqs.items()}, {"R1": "proved", "R2": "proved"})
        self.assertEqual(proof["status"]["assumptions"]["A1"]["status"], "validated")
        self.assertEqual(proof["status"]["decisions"]["D1"]["status"], "tested")
        self.assertEqual(proof["baseline"], {"E1": "fails", "E2": "fails", "E3": "holds"})
        tracked = git(f.worktree, "ls-files").splitlines()
        for name in (pk.DESIGN_FILE, pk.PLAN_FILE, pk.LOCK_FILE, vf.BASELINE_FILE,
                     pk.PROOF_JSON, vf.PROOF_MD, "spec/Spec.lean"):
            self.assertIn(d.relpath(name), tracked)
        for name in ("design.md", "verification-plan.md"):
            self.assertFalse(d.path(name).exists(), "fresh runs do not create intermediate mirrors")
        lock = read_json(d.path(pk.LOCK_FILE))
        self.assertEqual(lock["freeze_commit"], state["freeze_commit"])
        for path in lock["files"]:
            self.assertEqual(git(f.worktree, "rev-parse", f"{lock['freeze_commit']}:{path}"),
                             git(f.worktree, "hash-object", path), "the freeze commit holds the locked sources")
        self.assertEqual(git(self.repo, "log", "--format=%s"), "initial", "the user's branch is untouched")
        branch, title = state["branch"], state["task"]["title"]
        self.assertEqual(git(self.repo, "diff", "--name-only", "main", branch).splitlines(),
                         ["mathx.py", "tests/diff_clamp.py", "tests/test_clamp.py"], "the result is only code + tests")
        self.assertEqual(git(self.repo, "log", "--format=%s", f"main..{branch}").splitlines(), [title, f"{title}: tests"])
        self.assertEqual(git(self.repo, "diff", "--name-only", f"{branch}~2", f"{branch}~1").splitlines(),
                         ["tests/diff_clamp.py", "tests/test_clamp.py"], "the tests are committed before the code")
        review = d.path(vf.PROOF_MD).read_text(encoding="utf-8")
        self.assertIn("result stays in range", review, "the review lists requirements by their short titles")

        code_call = next(c for c in self.calls() if c["role"] == "code")
        self.assertIn(f"write({d.rel}/**)", code_call["deny"])
        self.assertIn("write(tests/diff_clamp.py)", code_call["deny"])
        verify_call = next(c for c in self.calls() if c["role"] == "verify")
        self.assertIn(f"write({d.rel}/{pk.DESIGN_FILE})", verify_call["deny"])

        mem = f.home / "memory" / rid
        self.assertEqual([s["name"] for s in read_json(mem / "verify-r0p0i0.json")["skills_used"]],
                         ["lean-design-spec", "verification-evidence-plan"])
        self.assertEqual(self.calls_by_role(), [("design", False), ("verify", False), ("code", False),
                                                ("librarian", False), ("librarian", True), ("eval", False),
                                                ("eval", False)],
                         "retrospectives cost no extra call; an overflowing Lessons.md is fixed in the same session")
        vault = f.home / "vault"
        self.assertEqual(sorted(p.relative_to(vault).as_posix() for p in vault.rglob("*.md")),
                         ["Lessons.md", f"Runs/{rid}.md", "Skills/Skills Report.md"])
        self.assertLessEqual(len((vault / "Lessons.md").read_text(encoding="utf-8")), memory.LESSONS_LIMIT)

        led = skills.Ledger(f.home / "skills.db")
        self.addCleanup(led.close)
        used = {(r["skill"], r["phase"]) for r in led.q("SELECT skill, phase FROM skill_usage WHERE run_id=?", [rid])}
        self.assertLessEqual({("lean-design-spec", "verify"), ("design-doc", "design")}, used)
        fb = led.q("SELECT helpful, worked FROM skill_feedback WHERE skill='lean-design-spec'")
        self.assertEqual([(r["helpful"], r["worked"]) for r in fb], [(4.0, 1)])
        self.assertTrue(led.q("SELECT 1 FROM phase_outcomes WHERE phase='code' AND success=1"))
        evals = led.q("SELECT passed, invoked FROM eval_results WHERE skill='model-differential-check'")
        self.assertEqual([(r["passed"], r["invoked"]) for r in evals], [(1, 1)], "the librarian's new skill is evaluated")
        self.assertEqual(state["maintenance_errors"], [])

    def test_tampered_tests_are_restored_and_the_resumed_coder_fixes_the_bug(self):
        self.scenario(bug_iterations=1, tamper=True)
        f = self.factory(**QUIET)
        state = f.run()
        self.assertEqual(state["status"], "verified", state["failure_reason"])
        self.assertEqual(steps(f)[2:4], [("code", "fail", "none"), ("code", "ok", "none")])
        self.assertEqual(self.calls_by_role()[2:4], [("code", False), ("code", True)])
        self.assertEqual((f.worktree / "tests" / "diff_clamp.py").read_text(encoding="utf-8"), DIFF_TEST)
        self.assertEqual((f.worktree / "mathx.py").read_text(encoding="utf-8"), GOOD_IMPL)
        self.assertEqual(read_json(f.run_dir / "validation" / "code-r0p0i0.json")["restored"], ["tests/diff_clamp.py"])
        self.assertIn("clamp(", (f.run_dir / "reports" / "failure-r0p0i0.md").read_text(encoding="utf-8"))
        self.assertIn("restore frozen verification files", git(f.worktree, "log", "--format=%s"))

    def test_persistent_failure_replans_then_publishes_an_honest_failure(self):
        self.scenario(bug_iterations=99)
        f = self.factory(loop={"tries": {"code": 1}, "max_replans": 1}, **QUIET)
        state = f.run()
        self.assertEqual((state["status"], state["replans_total"]), ("failed", 1))
        self.assertIn("validation failed", state["failure_reason"])
        self.assertEqual([s for s in steps(f) if s[2] != "none"],
                         [("code", "fail", "replan"), ("code", "fail", "fail_run")])
        history = (f.run_dir / "history.md").read_text(encoding="utf-8")
        self.assertEqual(history.count(" failed\n"), 2, history)
        self.assertTrue((f.run_dir / "replans" / "r0p0i0" / "docs" / pk.DESIGN_FILE).exists())
        self.assertEqual([r for r, resumed in self.calls_by_role() if r != "librarian"], ["design", "verify", "code"] * 2)
        proof = read_json(f.docs.path(pk.PROOF_JSON))
        self.assertEqual(proof["verdict"], "fail", "the failed attempt still gets an honest proof report")
        self.assertEqual(proof["status"]["assumptions"]["A1"]["status"], "violated")

    def test_falsified_environment_assumption_goes_back_to_design_before_coding(self):
        self.scenario(env_broken=True)
        f = self.factory(loop={"max_replans": 0}, **QUIET)
        state = f.run()
        self.assertEqual(state["status"], "failed")
        self.assertIn("falsified assumption(s) A2", state["failure_reason"])
        self.assertEqual(steps(f)[1], ("verify", "redesign", "fail_run"))
        self.assertNotIn("code", [r for r, _ in self.calls_by_role()])
        self.assertTrue((f.run_dir / "reports" / "baseline-r0p0i0.md").exists())

    def test_design_and_plan_fix_rounds_resume_the_same_session(self):
        self.scenario(design_invalid_first=True, verify_sorry_first=True)
        f = self.factory(**QUIET)
        state = f.run()
        self.assertEqual(state["status"], "verified", state["failure_reason"])
        self.assertEqual(self.calls_by_role()[:4], [("design", False), ("design", True), ("verify", False),
                                                    ("verify", True)])
        self.assertIn("uses sorry", (f.run_dir / "reports" / "plan-check-r0p0i0.md").read_text(encoding="utf-8"))
        self.assertTrue((f.run_dir / "reports" / "design-check-r0p0i0.md").exists())


class ReviewPublishTest(FactoryCase):
    def test_fake_github_creation_and_update_receive_clean_inline_reviews(self):
        origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", str(origin))
        git(self.repo, "remote", "add", "origin", str(origin))
        git(self.repo, "push", "-q", "origin", "main")
        f = self.factory(publish=True)
        git(f.worktree, "branch", f.state["branch"])
        f.open_pr(True, "# Inline design\n`See .factory/design.md`\nREADME.md\n")
        created = self.gh()["pulls"]["1"]["body"]
        f.state["failure_reason"] = "See file:///tmp/failure.md"
        f.update_pr(False, "# Updated design\n[proof](../proof.md)\nREADME.md\n")
        updated = self.gh()["pulls"]["1"]["body"]
        self.assertIn("# Inline design", created)
        self.assertIn("# Updated design", updated)
        self.assertIn("Not verified", updated)
        self.assertIn(["PATCH", "repos/acme/widgets/pulls/1"], self.gh()["calls"])
        for body in (created, updated):
            self.assertIn("README.md", body)
            self.assertIn("[local file omitted]", body)
            for absent in (".factory/design.md", "../proof.md", "file:///tmp/failure.md"):
                self.assertNotIn(absent, body)


@needs_lean
class PublishWatchTest(FactoryCase):
    def published_factory(self, **overrides):
        origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", str(origin))
        git(self.repo, "remote", "add", "origin", str(origin))
        git(self.repo, "push", "-q", "origin", "main")
        return self.factory(publish=True, watch=True, **QUIET, **overrides), origin

    def review_then_merge(self, f) -> None:
        """Poll 1: a reviewer asks for a change; the poll after the revision is published: the PR is merged."""
        polls = []

        def reviewer(_seconds):
            polls.append(1)
            gh = self.gh()
            if len(polls) == 1:
                gh["review_comments"]["1"] = [{
                    "id": 501, "body": "CHANGE: also clamp floats", "path": "mathx.py", "line": 2,
                    "diff_hunk": "@@ -0,0 +1 @@\n+def clamp", "user": {"login": "alice", "type": "User"},
                    "author_association": "MEMBER", "created_at": "2026-01-01T01:00:00Z"}]
            else:
                gh["pulls"]["1"].update(state="closed", merged=True)
            self.set_gh(gh)

        f.sleep = reviewer

    def test_publish_pr_then_answer_review_with_a_revision(self):
        f, origin = self.published_factory()
        self.review_then_merge(f)
        state = f.run()
        gh = self.gh()
        pr = gh["pulls"]["1"]
        self.assertEqual((state["status"], state["pr"]["number"], state["ctl"]["rev"]), ("verified", 1, 1))
        self.assertEqual((pr["head"]["ref"], pr["base"]["ref"]), (state["branch"], "main"))
        for needle in ("<!-- software-factory -->", "**✨ Feature** · 3 files", "| `clamp(0, 10, 99)` | `10` |",
                       "✅ **Verified**", "revision 1", "Design</summary>", "theorem R1_in_range"):
            self.assertIn(needle, pr["body"])
        visible = pr["body"].split("<details>")[0]
        self.assertNotIn("Where to look", visible, "a small change gets the short layout")
        self.assertLess(len(visible.splitlines()), 25)
        self.assertIn(["PATCH", "repos/acme/widgets/pulls/1"], gh["calls"], "the revision updated the PR")
        self.assertEqual(state["watch"]["ended"], "merged")

        replies = [c for c in gh["review_comments"]["1"] if c.get("in_reply_to_id") == 501]
        self.assertEqual(len(replies), 1)
        self.assertIn("Will do", replies[0]["body"])
        self.assertTrue(any("Addressed in" in c["body"] for c in gh["issue_comments"]["1"]))
        self.assertTrue(read_json(f.run_dir / "feedback" / "triage-1.json")["needs_change"])
        self.assertTrue((f.run_dir / "feedback" / "change-1.md").exists())
        self.assertIn(("design", "r1p0i0"), [(a["phase"], a["attempt"]) for a in state["attempts"]])
        pushed = git(self.tmp, "--git-dir", str(origin), "rev-parse", f"refs/heads/{state['branch']}")
        self.assertEqual(pushed, state["published"])
        files = git(self.tmp, "--git-dir", str(origin), "ls-tree", "-r", "--name-only", pushed).splitlines()
        self.assertFalse([p for p in files if p.startswith(vf.DIR)], "factory artifacts never reach the PR")
        self.assertEqual(read_json(f.docs.path(pk.PROOF_JSON))["revision"], 1)

    def test_unverifiable_revision_is_abandoned_and_the_pr_keeps_its_verified_state(self):
        self.scenario(good_calls=1)  # the revision's coder never gets it right
        f, origin = self.published_factory(loop={"tries": {"code": 1}, "max_replans": 0})
        self.review_then_merge(f)
        state = f.run()
        gh = self.gh()
        self.assertEqual((state["status"], state["ctl"]["rev"]), ("verified", 1))
        self.assertIn(("code", "fail", "abandon_revision"), steps(f))
        self.assertNotIn(["PATCH", "repos/acme/widgets/pulls/1"], gh["calls"])
        self.assertTrue(any("could not verify it" in c["body"] for c in gh["issue_comments"]["1"]))
        published = git(self.tmp, "--git-dir", str(origin), "rev-parse", f"refs/heads/{state['branch']}")
        self.assertEqual(published, state["published"])
        self.assertEqual(git(f.worktree, "diff", "--name-only", published, "HEAD", "--", ".", f":!{vf.DIR}"), "",
                         "the worktree is back at the PR's head")
        self.assertEqual((f.worktree / "mathx.py").read_text(encoding="utf-8"), GOOD_IMPL)


if __name__ == "__main__":
    unittest.main()
