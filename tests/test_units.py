"""Fast tests (no Lean): event parsing, design rules, skills ledger/scan/grade/curate/evals, PR body budget."""
from __future__ import annotations

import io
import json
import unittest
from copy import deepcopy
from contextlib import redirect_stdout
from pathlib import Path

from support import FactoryCase, git
from factory import proofkit as pk
from factory import skills
from factory import verification as vf
from factory.copilot import CopilotRunner, _echo_event, _is_delta, parse_events
from factory.orchestrator import BODY_LIMIT
from factory.util import read_json, write_json, write_text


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


class DesignErrorsTest(unittest.TestCase):
    @staticmethod
    def valid_design():
        return {
            "kind": "feature",
            "requirements": [{"id": "R1", "text": "preserve behavior", "priority": "must"}],
            "assumptions": [{"id": "A1", "statement": "conforms", "category": "implementation"}],
            "decisions": [{"id": "D1", "choice": "extend validation", "rationale": "compatible"}],
        }

    @staticmethod
    def investigation(status="performed"):
        kind = "blocked" if status == "blocked" else "confirmed"
        return {
            "status": status,
            "rationale": "Check the reported failure",
            "observations": [] if status == "not_needed" else [{
                "kind": kind,
                "action": "python repro.py (cwd: repository root)",
                "result": "Service unavailable" if status == "blocked" else "Exit 1: duplicate key",
            }],
            "constraints": ["Service unavailable"] if status == "blocked" else [],
            "uncertainty": [],
        }

    def test_investigation_accepts_reproduction_blocked_skip_and_mixed_findings(self):
        performed = self.investigation()
        blocked = self.investigation("blocked")
        skipped = self.investigation("not_needed")
        mixed = deepcopy(performed)
        mixed["observations"] += blocked["observations"] + [{
            "kind": "hypothesis", "action": "Inspect logs at logs/app.log",
            "result": "A race may explain the duplicate; not reproduced concurrently",
        }]
        extra = deepcopy(performed)
        extra["future_field"] = {"unrecognized": True}
        extra["observations"][0]["reference"] = "issue discussion"
        for report in (performed, blocked, skipped, mixed, extra):
            with self.subTest(report=report):
                design = {**self.valid_design(), "investigation": report}
                before = deepcopy(design)
                self.assertEqual(pk.design_errors(design), [])
                self.assertEqual(design, before)

    def test_investigation_rejects_malformed_fields_with_paths(self):
        bad = [(value, "investigation") for value in (None, False, [], {}, "", 0)]
        for key in ("status", "rationale", "observations", "constraints", "uncertainty"):
            report = self.investigation()
            del report[key]
            bad.append((report, key))
        invalid_fields = {
            "status": [None, False, [], {}, "unknown", " performed "],
            "rationale": [None, False, 7, [], {}, "", " \t\r\n", "\u2003"],
            "observations": [None, False, {}, "", 3, [None], [False], [[]], [{}]],
            "constraints": [None, False, {}, "", [None], [True], [4], [[]], [""], [" \t"]],
            "uncertainty": [None, False, {}, "", [None], [True], [4], [[]], [""], ["\u2003"]],
        }
        for key, values in invalid_fields.items():
            bad.extend(({**self.investigation(), key: value}, key) for value in values)
        for key in ("kind", "action", "result"):
            observation = self.investigation()["observations"][0]
            missing = {k: v for k, v in observation.items() if k != key}
            values = [None, False, [], {}, 0, "", " \t", "\u2003"]
            if key == "kind":
                values += ["unknown", "Confirmed"]
            for entry in [missing] + [{**observation, key: value} for value in values]:
                report = self.investigation()
                report["observations"] = [entry]
                bad.append((report, f"observations.{key}"))
        for status, observations in (("performed", []), ("blocked", []),
                                     ("blocked", self.investigation()["observations"]),
                                     ("performed", self.investigation("blocked")["observations"])):
            bad.append(({**self.investigation(status), "observations": observations}, "observations"))
        for report, field in bad:
            with self.subTest(report=report, field=field):
                design = {**self.valid_design(), "investigation": report}
                before = deepcopy(design)
                errors = pk.design_errors(design)
                self.assertTrue(errors, f"accepted malformed investigation: {report!r}")
                text = "\n".join(errors).lower()
                self.assertIn("investigation", text)
                for part in field.split("."):
                    self.assertIn(part, text)
                self.assertEqual(design, before)

    def test_investigation_preserves_legacy_diagnostics_and_input(self):
        valid = self.valid_design()
        self.assertEqual(pk.design_errors(valid), [])
        self.assertEqual(pk.design_errors(None), ["design.json is missing or not valid JSON"])
        invalid = deepcopy(valid)
        invalid["requirements"][0]["priority"] = "urgent"
        legacy = ["R1: requirement needs `text` and priority in ['could', 'must', 'should']"]
        self.assertEqual(pk.design_errors(invalid), legacy)
        for original in (valid, invalid):
            for report in (self.investigation(), None, {}, False):
                with self.subTest(original=original, report=report):
                    design = {**deepcopy(original), "investigation": report}
                    before = deepcopy(design)
                    errors = pk.design_errors(design)
                    expected = [] if original == valid else legacy
                    self.assertEqual(errors[:len(expected)], expected)
                    self.assertEqual(design, before)
                    if report is not None and isinstance(report, dict) and report:
                        self.assertEqual(errors, expected)
                    else:
                        self.assertGreater(len(errors), len(expected))

    def test_reports_every_structural_problem(self):
        text = "\n".join(pk.design_errors({
            "requirements": [{"id": "R1", "text": "x", "priority": "urgent"}, {"id": "R2"}],
            "assumptions": [{"id": "R1", "statement": "dup id", "category": "hope"}],
            "decisions": [{"id": "D1", "choice": "c"}],
            "examples": [{"case": "f(1)"}],
        }))
        for needle in ("duplicate id R1", "R1: requirement needs `text` and priority", "R2: requirement needs `text`",
                       "R1: assumption needs `statement` and category", "D1: decision needs `choice` and `rationale`",
                       "design.json needs `kind`", "examples[0] needs `case` and `after`"):
            self.assertIn(needle, text)

    def test_a_design_without_assumptions_is_rejected(self):
        self.assertEqual(pk.design_errors({"kind": "fix", "requirements": [{"id": "R1", "text": "x"}], "assumptions": [],
                                           "decisions": [{"id": "D1", "choice": "c", "rationale": "r"}]}),
                         ["design.json needs at least one assumption"])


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
        self.runner = CopilotRunner(self.config, self.home)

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

    def test_phase_outcomes_grade_skills_and_curation_acts_on_the_grades(self):
        gen = self.home / "skills"
        desc = "Compare code against a ported Lean model. Use when conformance needs evidence."
        body = "# Port model\n1. Port the Lean definition.\n2. Compare on random inputs.\n"
        make_skill(gen, "good-skill", desc, body)
        make_skill(gen, "good-skill-copy", desc, body)
        make_skill(gen, "weak-skill", "Configure webpack aliases. Use when bundling breaks.", "# Webpack\n")
        for i in range(3):
            for name, ok in (("good-skill", True), ("weak-skill", False)):
                sid = f"{name}-{i}"
                self.ledger.add("skill_usage", {"ts": "2026-01-01T00:00:00Z", "session_id": sid, "run_id": "r",
                                                "phase": "code", "skill": name, "origin": "factory"})
                self.ledger.record_outcome(sid, "r", "code", f"i{i}", ok)
                # Self-ratings are inflated on purpose: grading follows the phase outcomes, not the agent.
                self.ledger.record_feedback({"run_id": "r", "phase": "code", "attempt": f"i{i}", "session_id": sid,
                                             "skills_used": [{"name": name, "helpful": 5 if ok or i else 1,
                                                              "worked": ok or bool(i),
                                                              "notes": "" if ok or i else "instructions were wrong"}]})
        cat = skills.catalog(self.home)
        skills.ensure_meta(cat)
        grades = {g.skill: g for g in skills.grade_all(self.ledger, cat, self.config["skills"])}
        self.assertEqual((grades["good-skill"].phase_success, grades["good-skill"].recommendation), (1.0, "promote"))
        self.assertEqual((grades["weak-skill"].phase_success, grades["weak-skill"].recommendation), (0.0, "discard"))
        self.assertGreater(grades["weak-skill"].rating, 0.6, "the agents liked it, but its phases all failed")
        self.assertEqual(grades["good-skill-copy"].recommendation, "observe")
        self.assertTrue(any("instructions were wrong" in n for n in grades["weak-skill"].notes))

        actions = skills.curate(self.runner, self.ledger, cat, list(grades.values()), self.home, self.config,
                                self.tmp / "curation")
        self.assertEqual({(a["skill"], a["action"]) for a in actions},
                         {("good-skill", "promote"), ("weak-skill", "discard"), ("good-skill-copy", "merged-away")})
        self.assertEqual(sorted(p.name for p in gen.iterdir()), ["good-skill"])
        self.assertTrue(any((self.home / "skills-archive" / "weak-skill").iterdir()))
        self.assertEqual(read_json(gen / "good-skill" / "meta.json")["status"], "active")
        curator_calls = [c for c in self.calls() if c["agent"] == "factory-skill-curator"]
        self.assertEqual(len(curator_calls), 1)

        cat = skills.catalog(self.home)
        again = skills.curate(self.runner, self.ledger, cat, skills.grade_all(self.ledger, cat, self.config["skills"]),
                              self.home, self.config, self.tmp / "curation")
        self.assertEqual(again, [])
        self.assertEqual(len([c for c in self.calls() if c["agent"] == "factory-skill-curator"]), 1,
                         "an unchanged catalog costs no curator call")

    def test_eval_results_feed_the_grade(self):
        make_skill(self.home / "skills", "result-writer", "Write out/result.txt. Use when asked for a result file.",
                   "# Result writer\n", {"cases": [{
                       "id": "basic", "prompt": "Produce the result file.",
                       "checks": [{"type": "skill_invoked"}, {"type": "file_exists", "path": "out/result.txt"},
                                  {"type": "regex", "target": "file:out/result.txt", "pattern": "SKILL-APPLIED"},
                                  {"type": "regex", "pattern": "never printed"}]}]})
        cat = skills.catalog(self.home)
        skills.ensure_meta(cat)
        self.assertIn("result-writer", skills.needs_eval(self.ledger, cat))
        [result] = skills.run_evals(self.runner, self.ledger, cat, self.home, ["result-writer"])
        self.assertEqual((result["passed"], result["invoked"], result["failed"]),
                         (False, True, ["/never printed/ not in output"]))
        self.assertNotIn("result-writer", skills.needs_eval(self.ledger, cat), "this version has been evaluated")
        g = {g.skill: g for g in skills.grade_all(self.ledger, cat, self.config["skills"])}["result-writer"]
        self.assertEqual((g.eval_pass, g.evidence), (0.0, 1))
        self.assertTrue(any("never printed" in n for n in g.notes))


class ReadJsonTest(FactoryCase):
    def test_json_written_by_windows_powershell_is_readable(self):
        path = self.tmp / "bom.json"
        path.write_bytes(b'\xef\xbb\xbf{"id": "R1"}')
        self.assertEqual((read_json(path), pk.read_json(path)), ({"id": "R1"}, {"id": "R1"}))


class PrBodyTest(FactoryCase):
    def test_body_fits_github_limit_with_huge_artifacts(self):
        f = self.factory()
        body = f.pr_body(True, "# Proof\n" + ("| R1 | proved |\n" * 10000))
        self.assertLessEqual(len(body), BODY_LIMIT)
        for needle in ("<!-- software-factory -->", "# Proof", "truncated"):
            self.assertIn(needle, body)
        self.assertEqual(git(self.repo, "branch", "--show-current"), "main", "the user's checkout is untouched")


class ReviewTest(FactoryCase):
    """The PR description follows the kind of work and the size of the diff."""

    def visible(self, kind: str, examples: list, diff: list) -> str:
        docs = vf.Docs(self.tmp, "r")
        design = {"kind": kind, "summary": "Parse lists.", "examples": examples,
                  "requirements": [{"id": "R1", "title": "commas parse", "text": "t", "priority": "must"}],
                  "assumptions": [{"id": "A1", "statement": "conforms", "category": "implementation"}],
                  "decisions": [{"id": "D1", "title": "split on commas", "choice": "c", "rationale": "simplest",
                                 "alternatives": ["regex"]}],
                  "components": [{"name": "Parser", "files": ["parse.py"], "responsibility": "parsing"}]}
        plan = {"evidence": [{"id": "E1", "kind": "unit", "title": "parses", "validates": ["R1", "A1"],
                              "command": ["python", "tests/t.py"], "files": ["tests/t.py"]}]}
        write_json(docs.path(pk.DESIGN_FILE), design)
        write_json(docs.path(pk.PLAN_FILE), plan)
        write_text(docs.path(vf.DESIGN_MD), "# Design\n\n```mermaid\nflowchart LR\n  A --> B\n```\n")
        results = {"E1": {"passed": True}}
        status = pk.evaluate(design, plan, {}, results, True)
        body = vf.review(docs, {"lean": {"ok": True}}, status, results, {"E1": "fails"}, diff=diff)
        return body.split("<details>")[0]

    def test_small_fix_shows_before_and_after_only(self):
        text = self.visible("fix", [{"case": "`parse('1,')`", "before": "`IndexError`", "after": "`[1]`"}],
                            [("parse.py", 5, 1), ("tests/t.py", 20, 0)])
        for needle in ("**🐛 Fix** · 2 files, +25 −1", "| Case | Before | After |", "| `parse('1,')` | `IndexError` | `[1]` |",
                       "1/1 checks pass · 1 reproduced the bug before this change", "- **split on commas** — simplest"):
            self.assertIn(needle, text)
        for absent in ("Where to look", "What is guaranteed", "mermaid", "Instead of"):
            self.assertNotIn(absent, text)

    def test_large_feature_adds_diagram_guarantees_and_reading_order(self):
        diff = [("parse.py", 50, 0), ("tests/t.py", 40, 0)] + [(f"lib/m{i}.py", 30, 5) for i in range(20)]
        text = self.visible("feature", [{"case": "`parse('1,2')`", "after": "`[1, 2]`"}], diff)
        for needle in ("**✨ Feature** · 22 files", "| Example | Result |", "```mermaid", "**What is guaranteed**",
                       "| Decision | Instead of | Why |", "1. **Parser** — parsing · `parse.py` +50 −0",
                       "2. **Tests**, written before the code · `tests/t.py` +40 −0", "3. Other · `lib/m0.py` +30 −5",
                       "+16 more"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
