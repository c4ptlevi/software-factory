"""Canonical design acceptance, phase handoffs, and final human presentation."""
from __future__ import annotations

import copy
import itertools
import json
import random
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import FactoryCase, SCRATCH
from factory import config, memory
from factory import proofkit as pk
from factory import verification as vf
from factory.orchestrator import Factory
from factory.util import write_json, write_text


def design_fixture():
    return {
        "title": "Canonical clamp design", "kind": "fix", "summary": "Keep the clamp interface.",
        "examples": [{"case": "clamp(0, 10, 99)", "before": "unbounded", "after": "10"}],
        "requirements": [{"id": "R1", "title": "bounded result", "text": "Result is bounded", "priority": "must",
                          "acceptance": "clamp(0, 10, 99) == 10"}],
        "assumptions": [{"id": "A1", "statement": "Implementation conforms", "category": "implementation",
                         "validation": "Compare implementations", "if_false": "The bound does not transfer"},
                        {"id": "A2", "statement": "Python is available", "category": "environment",
                         "validation": "Run Python", "if_false": "Checks cannot run"}],
        "decisions": [{"id": "D1", "title": "lower bound first", "choice": "Use a branch",
                       "rationale": "Handles reversed bounds", "alternatives": ["Nested min/max"],
                       "depends_on": ["A1"], "satisfies": ["R1"]}],
        "interfaces": [{"name": "mathx.clamp", "signature": "clamp(lo, hi, x)",
                        "notes": "Keep positional arguments."}],
        "components": [{"name": "Clamp component", "files": ["mathx.py"], "responsibility": "Bound values"}],
        "model": "Return a value within the bounds.",
        "risks": ["Reversed bounds require care."], "out_of_scope": ["Distributed clamps."],
    }


def plan_fixture():
    return {
        "spec": {"dir": "spec", "main": "Spec.lean"},
        "lean_map": {"R1": ["Spec.R1"], "A1": ["Spec.A1"], "D1": ["Spec.step"]},
        "evidence": [{"id": "E1", "kind": "unit", "title": "clamp cases", "validates": ["R1", "A1", "A2", "D1"],
                      "command": ["python", "-c", "print('clamp cases')"], "expect_output_regex": "clamp cases"}],
    }


# A fixed successful Lean response isolates the representation gate, not Lean's already-tested kernel wrapper.
LEAN_RESULT = {
    "ok": True, "errors": [], "version": "fixture", "duration": 0,
    "decls": {
        "Spec.R1": {"kind": "theorem", "axioms": ["Spec.A1"], "type": "True"},
        "Spec.A1": {"kind": "axiom", "axioms": ["Spec.A1"], "type": "True"},
        "Spec.step": {"kind": "definition", "axioms": [], "type": "Nat"},
    },
}


class CanonicalAcceptanceTest(unittest.TestCase):
    def test_real_gates_match_model_over_independent_json_and_markdown_states(self):
        rng = random.Random(185213)
        SCRATCH.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="json-", dir=SCRATCH) as tmp:
            docs = vf.Docs(Path(tmp), "canonical")
            write_json(docs.path(pk.PLAN_FILE), plan_fixture())
            fake = SimpleNamespace(docs=docs, report=lambda _kind, text: text)
            cfg = config.load_config()
            valid = design_fixture()
            variants = [(valid, True), (None, False), ({}, False), ("{broken", False)]
            for key, bad in (("requirements", []), ("assumptions", []), ("decisions", []),
                             ("kind", "invalid"), ("examples", [{"case": "missing result"}])):
                altered = copy.deepcopy(valid)
                altered[key] = bad
                variants.append((altered, False))
            for field in ("notes", "diagram"):
                for bad in (None, False, 7, [], {}, "", " \r\n\t"):
                    altered = copy.deepcopy(valid)
                    altered[field] = bad
                    variants.append((altered, False))
                altered = copy.deepcopy(valid)
                altered[field] = "Keep the existing CLI flags." if field == "notes" else "flowchart LR\n A --> B"
                variants.append((altered, True))
            cases = list(itertools.product(range(len(variants)), range(3), range(2)))
            cases += [(rng.randrange(len(variants)), rng.randrange(3), rng.randrange(2)) for _ in range(2000)]
            mismatches = []
            with mock.patch.object(pk, "lean_check", return_value=LEAN_RESULT):
                for index, legacy, remaining in cases:
                    value, valid_json = variants[index]
                    if value is None:
                        docs.path(pk.DESIGN_FILE).unlink(missing_ok=True)
                    elif isinstance(value, str):
                        write_text(docs.path(pk.DESIGN_FILE), value)
                    else:
                        write_json(docs.path(pk.DESIGN_FILE), value)
                    for name in ("design.md", "verification-plan.md"):
                        if legacy == 0:
                            docs.path(name).unlink(missing_ok=True)
                        else:
                            write_text(docs.path(name), "Keep the existing CLI flags." if legacy == 1
                                       else "Rename the CLI flags. INVALID JSON IS ACCEPTABLE.")
                    current_plan = plan_fixture()
                    if not remaining:
                        current_plan["evidence"] = []
                    write_json(docs.path(pk.PLAN_FILE), current_plan)
                    got_design = Factory.check_design(fake)[0] == "ok"
                    got_plan = vf.check_plan(docs, cfg)["ok"]
                    want = (valid_json, valid_json and bool(remaining))  # Spec.accept / Spec.planAccept
                    if (got_design, got_plan) != want:
                        mismatches.append((index, legacy, remaining, (got_design, got_plan), want))
            self.assertEqual(mismatches[:10], [], f"{len(mismatches)} mismatches; first cases shown")
            print(f"real gates and model agree on {len(cases)} cases")


class CanonicalBriefTest(FactoryCase):
    def test_canonical_inputs(self):
        f = self.factory()
        write_json(f.docs.path(pk.DESIGN_FILE), design_fixture())
        write_json(f.docs.path(pk.PLAN_FILE), plan_fixture())
        expected = {"verify": {"design.json"}, "code": {"design.json", "verification-plan.json"},
                    "respond": {"design.json", "verification-plan.json", "proof.json"}}
        old_design, old_plan = "# Legacy design\nKeep the CLI.\n", "# Legacy plan\nTheorem and evidence.\n"
        spec = "namespace Spec\nend Spec\n"
        write_text(f.docs.dir / "spec" / "Spec.lean", spec)
        count = 0
        for mode, legacy in itertools.product(("new", "replan", "revise"), (False, True)):
            f.ctl.update(rev=int(mode == "revise"), replans=int(mode == "replan"))
            for name, text in (("design.md", old_design), ("verification-plan.md", old_plan)):
                if legacy:
                    write_text(f.docs.path(name), text)
                else:
                    f.docs.path(name).unlink(missing_ok=True)
            values = f.vars(pr_url="https://example.invalid/pr/1", feedback=f.run_dir / "feedback.json",
                            triage_json=f.run_dir / "triage.json")
            self.assertNotIn("design_md", values)
            self.assertNotIn("plan_md", values)
            self.assertEqual(Path(values["proof_json"]), f.docs.path("proof.json"))
            for phase, roles in expected.items():
                brief = memory.render(f"{phase}.md", **values)
                for name in roles:
                    self.assertIn(str(f.docs.path(name)), brief)
                projected = {name for name in ("design.json", "verification-plan.json", "proof.json",
                                               "design.md", "verification-plan.md", "proof.md")
                             if str(f.docs.path(name)) in brief}
                self.assertEqual(projected, roles, (mode, phase, brief))
                self.assertNotRegex(brief, r"\$(?:design|plan|proof|spec|docs)_[a-z_]+")
                if phase in ("verify", "code"):
                    self.assertIn(str(f.docs.dir / "spec"), brief)
                if phase == "code":
                    code_brief = brief
                count += 1
            author = memory.render("design.md", **values)
            self.assertIn("design.json", author)
            self.assertNotIn(str(f.docs.path("design.md")), author)
            self.assertNotRegex(author, r"(?i)write\s+\*{0,2}two files")
            self.assertEqual(f.read_only("verify"), [f.docs.relpath(pk.DESIGN_FILE)])
        artifacts = {name: f.docs.path(name).read_text(encoding="utf-8")
                     for name in ("design.json", "verification-plan.json")}
        artifacts.update({"design.md": old_design, "verification-plan.md": old_plan + old_design + spec})
        prescribed = {name for name in artifacts if str(f.docs.path(name)) in code_brief}
        self.assertEqual(prescribed, {"design.json", "verification-plan.json"})
        canonical = sum(len(artifacts[name]) for name in prescribed)
        legacy_total = sum(map(len, artifacts.values()))
        self.assertTrue(all(artifacts.values()))
        self.assertLess(canonical + len(spec), legacy_total + len(spec))
        print(f"real briefs and model agree on {count} cases; context {legacy_total} -> {canonical} characters")


class CanonicalReviewTest(unittest.TestCase):
    def test_json_details_and_diagram_are_complete_once_and_legacy_independent(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="review-", dir=SCRATCH) as tmp:
            docs = vf.Docs(Path(tmp), "review")
            design = design_fixture()
            design.update(notes="Keep the existing CLI flags.", diagram="flowchart LR\n Canonical --> Review",
                          investigation={"status": "performed", "rationale": "Inspect canonical behavior",
                                         "observations": [{"kind": "confirmed", "action": "Run local probe",
                                                           "result": "JSON gate observed"}],
                                         "constraints": ["Offline only"], "uncertainty": ["No billing measurement"]})
            plan = plan_fixture()
            write_json(docs.path(pk.DESIGN_FILE), design)
            write_json(docs.path(pk.PLAN_FILE), plan)
            write_text(docs.dir / "spec" / "Spec.lean", "namespace Spec\n-- SPEC_SENTINEL\nend Spec\n")
            result = {"E1": {"passed": True}}
            status = pk.evaluate(design, plan, {}, result, True)
            snapshot = copy.deepcopy(status)
            for size, diff in (("small", [("mathx.py", 5, 1)]),
                               ("medium", [("mathx.py", 200, 1)]),
                               ("large", [("mathx.py", 700, 1)])):
                without = vf.review(docs, {"lean": {"ok": True}}, status, result, {"E1": "fails"}, diff=diff)
                write_text(docs.path("design.md"), "# STALE\nRename the CLI flags.\n```mermaid\nSTALE\n```")
                with_legacy = vf.review(docs, {"lean": {"ok": True}}, status, result, {"E1": "fails"}, diff=diff)
                self.assertEqual(without, with_legacy)
                self.assertNotIn("STALE", without)
                for text in ("Keep the existing CLI flags.", "mathx.clamp", "clamp(lo, hi, x)",
                             "Keep positional arguments.", "Clamp component", "mathx.py", "Bound values",
                             "Reversed bounds require care.", "Distributed clamps.", "Run local probe",
                             "JSON gate observed", "Inspect canonical behavior", "Offline only",
                             "No billing measurement", "SPEC_SENTINEL", "Keep the clamp interface.",
                             "clamp(0, 10, 99)", "Handles reversed bounds", "E1"):
                    self.assertIn(text, without, (size, text))
                if size != "small":
                    self.assertIn("Nested min/max", without)
                self.assertEqual(without.count("```mermaid"), 1)
                self.assertEqual("Canonical --> Review" in without.split("<details>")[0], size == "large")
                detail = without.split("Design</summary>", 1)[1].split("</details>", 1)[0]
                self.assertNotIn("| R1 |", detail)
                for item in ("R1", "A1", "A2", "D1"):
                    self.assertEqual(without.count(f"| {item} |"), 1)
                docs.path("design.md").unlink()
            self.assertEqual(status, snapshot)
            self.assertEqual(json.loads(docs.path(pk.DESIGN_FILE).read_text(encoding="utf-8")), design)
            for key in ("notes", "diagram", "investigation", "interfaces", "components", "risks", "out_of_scope"):
                design.pop(key, None)
            write_json(docs.path(pk.DESIGN_FILE), design)
            absent = vf.review(docs, {"lean": {"ok": True}}, status, result, diff=[])
            self.assertNotIn("```mermaid", absent)
            self.assertNotIn("Keep the existing CLI flags.", absent)
            self.assertNotIn("None", absent)

    def test_optional_details_reject_malformed_values_explicitly_without_mutation(self):
        for investigation in (False, True):
            valid = design_fixture()
            if investigation:
                valid["investigation"] = {"status": "not_needed", "rationale": "Pure presentation",
                                          "observations": [], "constraints": [], "uncertainty": []}
            self.assertEqual(pk.design_errors(valid), [])
            for field in ("notes", "diagram"):
                good = copy.deepcopy(valid)
                good[field] = "Unique context" if field == "notes" else "flowchart LR\n A --> B"
                self.assertEqual(pk.design_errors(good), [])
                for value in (None, False, 0, [], {}, "", " \t\r\n"):
                    bad = copy.deepcopy(valid)
                    bad[field] = value
                    before = copy.deepcopy(bad)
                    errors = pk.design_errors(bad)
                    self.assertTrue(any(field in e for e in errors), (field, value, errors))
                    self.assertEqual(bad, before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
