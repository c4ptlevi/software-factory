"""Fast tests (no Lean): event parsing, design check, skills ledger/scan/grade/curate/evals, PR body budget."""
from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from support import FactoryCase, git
from factory import skills
from factory import proofkit as pk
from factory import verification as vf
from factory.copilot import CopilotRunner, _echo_event, _is_delta, parse_events
from factory.orchestrator import BODY_LIMIT, Factory, check_design, check_pipeline
from factory.util import write_json, write_text


def ev(etype: str, data: dict | None = None, **extra) -> str:
    return json.dumps({"type": etype, "data": data or {}, **extra})


class ParseEventsTest(unittest.TestCase):
    def test_skill_counted_once_and_final_answer_wins(self):
        lines = [
            "not json",
            ev("session.start", {"sessionId": "s1"}),
            ev("session.skills_loaded", {"skills": [{"name": "b"}, {"name": "a"}, {"name": "a"}]}),
            ev("tool.execution_start", {"toolName": "skill", "arguments": {"skill": "a"}}, id="t1"),
            ev("skill.invoked", {"name": "a", "path": "/s/a/SKILL.md", "source": "project"}, id="e1"),
            ev("skill.invoked", {"name": "a", "path": "/s/a/SKILL.md"}, id="e1"),
            ev("tool.execution_start", {"toolName": "powershell", "arguments": {"command": "dir"}}),
            ev("assistant.message", {"content": "final words", "phase": "final_answer"}),
            ev("assistant.message", {"content": "trailing chatter"}),
            ev("result", exitCode=3, sessionId="s1"),
        ]
        info = parse_events(lines)
        self.assertEqual(info["session_id"], "s1")
        self.assertEqual(info["skills_loaded"], ["a", "b"])
        self.assertEqual([s["name"] for s in info["skills_invoked"]], ["a"])
        self.assertEqual(info["skills_invoked"][0]["via"], "skill.invoked")
        self.assertEqual(info["tools"], {"skill": 1, "powershell": 1})
        self.assertEqual(info["final"], "final words")
        self.assertEqual(info["exit_code"], 3)

    def test_custom_tool_with_text_arguments_is_echoed_not_fatal(self):
        line = ev("tool.execution_start", {"toolName": "apply_patch",
                                           "arguments": "*** Begin Patch\n*** Add File: docs/a.md\n+x\n*** End Patch"})
        out = io.StringIO()
        with redirect_stdout(out):
            _echo_event(line)
        self.assertEqual(out.getvalue().strip(), "> apply_patch: docs/a.md")
        self.assertEqual(parse_events([line, ev("tool.execution_start", {"toolName": "skill", "arguments": "x"})])
                         ["tools"], {"apply_patch": 1, "skill": 1})
        self.assertTrue(_is_delta('{"type":"assistant.tool_call_delta","data":{}}'))
        self.assertFalse(_is_delta('{"type":"assistant.message","data":{}}'))


class RepairGitEnvTest(unittest.TestCase):
    def test_pairs_without_value_are_dropped_and_renumbered(self):
        env = {"GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "1",
               "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_KEY_2": "c.d", "GIT_CONFIG_VALUE_2": "x"}
        self.assertEqual(pk.repair_git_env(env), ["core.fsmonitor"])
        self.assertEqual(env, {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "1",
                               "GIT_CONFIG_KEY_1": "c.d", "GIT_CONFIG_VALUE_1": "x"})


class CheckDesignTest(FactoryCase):
    def docs(self, design: dict | None, md: bool = True) -> vf.Docs:
        d = vf.Docs(self.tmp, "run-x")
        if md:
            write_text(d.path(vf.DESIGN_MD), "# design\n")
        if design is not None:
            write_json(d.path(vf.DESIGN_JSON), design)
        return d

    def test_reports_every_structural_problem(self):
        errors = check_design(self.docs({
            "requirements": [{"id": "R1", "text": "x", "priority": "urgent"}, {"id": "R2"}],
            "assumptions": [{"id": "R1", "statement": "dup id", "category": "hope"}],
            "decisions": [{"id": "D1", "choice": "c"}],
        }, md=False))
        text = "\n".join(errors)
        for needle in ("design.md is missing", "duplicate ids: R1", "R1: priority", "R2: requirement needs `text`",
                       "category must be one of", "D1: decision needs `rationale`"):
            self.assertIn(needle, text)

    def test_missing_assumptions_are_rejected(self):
        errors = check_design(self.docs({"requirements": [{"id": "R1", "text": "x"}], "assumptions": [],
                                         "decisions": [{"id": "D1", "choice": "c", "rationale": "r"}]}))
        self.assertTrue(any("lists no assumptions" in e for e in errors))

    def test_valid_design_passes(self):
        self.assertEqual(check_design(self.docs({
            "requirements": [{"id": "R1", "text": "x", "priority": "must"}],
            "assumptions": [{"id": "A1", "statement": "s", "category": "implementation"}],
            "decisions": [{"id": "D1", "choice": "c", "rationale": "r"}]})), [])


def make_skill(base: Path, name: str, description: str, body: str, evals: dict | None = None) -> Path:
    d = base / name
    write_text(d / "SKILL.md", f"---\nname: {name}\ndescription: {description}\n---\n{body}\n")
    if evals:
        write_json(d / "evals.json", evals)
    return d


class SkillsTest(FactoryCase):
    def setUp(self):
        super().setUp()
        self.config = self.cfg()
        from factory.config import factory_home
        self.home = factory_home(self.config)
        self.ledger = skills.Ledger(self.home / "skills.db")
        self.addCleanup(self.ledger.close)

    def test_scan_indexes_interactive_sessions_once(self):
        events = self.copilot_home / "session-state" / "sess-1" / "events.jsonl"
        write_text(events, "\n".join([
            ev("session.start", {"sessionId": "sess-1"}),
            ev("session.skills_loaded", {"skills": [{"name": "design-doc"}, {"name": "lean-design-spec"}]}),
            ev("skill.invoked", {"name": "design-doc", "source": "personal"}, id="x1"),
            ev("result", exitCode=0, sessionId="sess-1")]) + "\n")
        stats = skills.scan_sessions(self.ledger)
        self.assertEqual((stats["sessions"], stats["scanned"], stats["invocations"]), (1, 1, 1))
        rows = self.ledger.q("SELECT skill, origin FROM skill_usage WHERE session_id='sess-1'")
        self.assertEqual([(r["skill"], r["origin"]) for r in rows], [("design-doc", "scan")])
        self.assertEqual(skills.scan_sessions(self.ledger)["scanned"], 0, "unchanged sessions are skipped")

    def test_seed_metadata_stays_out_of_the_factory_checkout(self):
        cat = skills.catalog(self.home)
        skills.ensure_meta(cat)
        seed = cat["design-doc"]
        self.assertEqual(seed.origin, "seed")
        self.assertFalse((seed.dir / "meta.json").exists())
        self.assertTrue((self.home / "skills-meta" / "design-doc.json").exists())

    def test_grades_drive_promote_merge_and_discard(self):
        gen = self.home / "skills"
        good_body = ("# Port model\n## Steps\n1. Port the Lean definition to Python.\n2. Compare implementation and "
                     "port on thousands of random inputs.\n3. Print agree on N cases.\n")
        make_skill(gen, "good-skill", "Compare code against a ported Lean model. Use when conformance needs evidence.",
                   good_body)
        make_skill(gen, "good-skill-copy", "Compare code against a ported Lean model. Use when conformance needs "
                   "evidence.", good_body)
        make_skill(gen, "weak-skill", "Configure webpack aliases for monorepos. Use when bundling breaks.",
                   "# Webpack\nEdit webpack.config.js resolve.alias entries.\n")
        for i in range(3):
            for name, ok in (("good-skill", True), ("weak-skill", False)):
                sid = f"{name}-{i}"
                self.ledger.record_usage(sid, name, run_id="r", phase="code")
                self.ledger.record_outcome(sid, "r", "code", f"i{i}", ok)
                # Self-ratings are inflated on purpose: grading must follow the phase outcomes, not the agent.
                self.ledger.record_feedback({"run_id": "r", "phase": "code", "attempt": f"i{i}", "session_id": sid,
                                             "skills_used": [{"name": name, "helpful": 5 if ok or i else 1,
                                                              "worked": ok or bool(i),
                                                              "notes": "" if ok or i else "instructions were wrong"}]})
        cat = skills.catalog(self.home)
        skills.ensure_meta(cat)
        grades = {g.skill: g for g in skills.grade_all(self.ledger, cat, self.config["skills"])}
        self.assertEqual(grades["good-skill"].recommendation, "promote")
        self.assertEqual(grades["good-skill"].phase_success, 1.0)
        self.assertEqual(grades["weak-skill"].recommendation, "discard")
        self.assertEqual(grades["weak-skill"].phase_success, 0.0)
        self.assertGreater(grades["weak-skill"].rating, 0.6, "the agents liked it, but its phases all failed")
        self.assertEqual(grades["good-skill-copy"].recommendation, "observe")
        self.assertTrue(any("instructions were wrong" in n for n in grades["weak-skill"].notes))

        runner = CopilotRunner(self.config, self.home)
        actions = skills.curate(runner, self.ledger, cat, list(grades.values()), self.home, self.config, True,
                                self.tmp / "curation")
        by_skill = {a["skill"]: a for a in actions}
        self.assertEqual({k: by_skill[k]["action"] for k in ("good-skill", "good-skill-copy", "weak-skill")},
                         {"good-skill": "promote", "good-skill-copy": "merge", "weak-skill": "discard"})
        self.assertEqual(by_skill["good-skill-copy"]["merge_with"], "good-skill", "the curator proposed the merge")
        self.assertFalse((gen / "weak-skill").exists())
        self.assertFalse((gen / "good-skill-copy").exists())
        self.assertTrue(any((self.home / "skills-archive" / "weak-skill").iterdir()))
        meta = json.loads((gen / "good-skill" / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "active")
        self.assertEqual([h["action"] for h in meta["history"]], ["promote", "merge"])
        self.assertIn("factory-skill-curator", [c["agent"] for c in self.calls()])

        def overlap_reviews():
            return sum("curate-merges.md" in c["prompt"] for c in self.calls())
        cat = skills.catalog(self.home)
        grades = skills.grade_all(self.ledger, cat, self.config["skills"])
        before = overlap_reviews()
        for _ in range(2):
            self.assertEqual(skills.propose_merges(runner, cat, grades, self.home, self.config, True,
                                                   self.tmp / "curation"), [])
        self.assertEqual(overlap_reviews(), before + 1, "an unchanged catalog is not reviewed again")

    def test_seed_skills_change_only_through_an_applied_proposal(self):
        root = self.tmp / "factory-root"
        desc = "Write a Lean spec for a design. Use when requirements need proofs."
        seed = make_skill(root / ".github" / "skills", "design-lean", desc, "# Seed\n")
        make_skill(self.home / "skills", "lean-design-notes", desc, "# Generated\n")
        cat = skills.catalog(self.home, root)
        skills.ensure_meta(cat)
        grades = skills.grade_all(self.ledger, cat, self.config["skills"])
        actions = skills.curate(CopilotRunner(self.config, self.home), self.ledger, cat, grades, self.home,
                                self.config, True, self.tmp / "curation")
        proposal = skills.proposals_dir(self.home) / "design-lean"
        self.assertEqual([(a["skill"], a["action"], a.get("proposal")) for a in actions],
                         [("lean-design-notes", "merge", str(proposal))])
        self.assertEqual((seed / "SKILL.md").read_text(encoding="utf-8").split("---\n")[-1], "# Seed\n\n",
                         "the factory checkout is untouched")
        brief = (self.tmp / "curation" / "curate-lean-design-notes.md").read_text(encoding="utf-8")
        self.assertIn(str(proposal), brief, "the curator edits the proposal copy")
        self.assertEqual(skills.pending_proposals(self.home)["design-lean"]["absorbs"], ["lean-design-notes"])
        self.assertTrue((self.home / "skills" / "lean-design-notes").exists(), "kept until the proposal is applied")

        write_text(proposal / "SKILL.md", f"---\nname: design-lean\ndescription: {desc}\n---\n# Seed + notes\n")
        skills.apply_proposal(self.home, cat, "design-lean")
        self.assertIn("# Seed + notes", (seed / "SKILL.md").read_text(encoding="utf-8"))
        self.assertFalse((seed / skills.PROPOSAL_FILE).exists())
        self.assertFalse(proposal.exists())
        self.assertFalse((self.home / "skills" / "lean-design-notes").exists())
        self.assertEqual(skills.catalog(self.home, root)["design-lean"].meta["version"], 2)

    def test_evals_ab_compares_with_and_without_the_skill(self):
        make_skill(self.home / "skills", "result-writer", "Write out/result.txt. Use when asked for a result file.",
                   "# Result writer\n", {"cases": [{
                       "id": "basic", "prompt": "Produce the result file.",
                       "checks": [{"type": "skill_invoked"}, {"type": "file_exists", "path": "out/result.txt"},
                                  {"type": "regex", "target": "file:out/result.txt", "pattern": "SKILL-APPLIED"}],
                       "judge": "5 if out/result.txt exists"}]})
        cat = skills.catalog(self.home)
        results = skills.run_evals(CopilotRunner(self.config, self.home), self.ledger, cat, self.home,
                                   ["result-writer"], skills.eval_variants(self.config, ab=True), self.config)
        by_variant = {r["variant"]: r for r in results}
        self.assertTrue(by_variant["with"]["passed"], by_variant["with"])
        self.assertTrue(by_variant["with"]["invoked"])
        self.assertEqual(by_variant["with"]["score"], 5.0)
        self.assertFalse(by_variant["without"]["passed"])
        self.assertIn("missing out/result.txt", by_variant["without"]["failed"])
        eval_calls = [c for c in self.calls() if c["role"] == "eval"]
        self.assertEqual([bool(c["skills_dirs"]) for c in eval_calls], [True, False])
        g = {g.skill: g for g in skills.grade_all(self.ledger, cat, self.config["skills"])}["result-writer"]
        self.assertEqual(g.eval_pass, 1.0)
        self.assertFalse(any("no eval lift" in r for r in g.reasons))


class ReadJsonTest(FactoryCase):
    def test_json_written_by_windows_powershell_is_readable(self):
        from factory.util import read_json
        path = self.tmp / "bom.json"
        path.write_bytes(b'\xef\xbb\xbf{"id": "R1"}')
        self.assertEqual((read_json(path), pk.read_json(path)), ({"id": "R1"}, {"id": "R1"}))


class PipelineConfigTest(unittest.TestCase):

    def test_rejects_misplaced_or_unconfigured_stages(self):
        def errors(pipe: list, **phases) -> str:
            return " | ".join(check_pipeline({"pipeline": pipe, "phases": phases}))
        core = ["design", "verify", "code"]
        self.assertEqual(errors(core + ["docs", "publish", "wrapup"], docs={"brief": "docs.md"}), "")
        self.assertIn("must start with design, verify, code", errors(["verify", "design", "code"]))
        self.assertIn("needs phases.docs.brief", errors(core + ["docs"]))
        self.assertIn("between code and", errors(core + ["publish", "docs"], docs={"brief": "docs.md"}))
        self.assertIn("watch needs publish", errors(core + ["watch", "wrapup"]))
        self.assertIn("'respond' cannot be a stage name", errors(core + ["respond"], respond={"brief": "x.md"}))

    def test_jumps_to_left_out_stages_land_on_the_next_one_present(self):
        no_publish = SimpleNamespace(pipeline=["design", "verify", "code", "docs", "wrapup"])
        self.assertEqual(Factory.resolve(no_publish, "publish"), "wrapup", "a failed run still wraps up")
        self.assertEqual(Factory.resolve(SimpleNamespace(pipeline=["design", "verify", "code"]), "wrapup"), "done")


class PrBodyTest(FactoryCase):
    def test_body_fits_github_limit_with_huge_artifacts(self):
        f = self.factory()
        write_text(f.docs.path(vf.DESIGN_MD), "# Design\n" + ("design text " * 20000))
        write_text(f.docs.path(vf.PLAN_MD), "# Plan\n" + ("plan text " * 20000))
        body = f.pr_body(True, "# Proof\n" + ("| R1 | proved |\n" * 10000), "acme/widgets")
        self.assertLessEqual(len(body), BODY_LIMIT)
        self.assertIn("<!-- software-factory -->", body)
        self.assertIn("## Verification proof", body)
        self.assertIn("truncated", body)
        self.assertIn("https://github.com/acme/widgets/blob/", body)
        self.assertEqual(git(self.repo, "branch", "--show-current"), "main", "the user's checkout is untouched")


if __name__ == "__main__":
    unittest.main()
