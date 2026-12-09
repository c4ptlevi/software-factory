"""Fast tests (no Lean): event parsing, design rules, skills ledger/scan/grade/curate/evals, PR body budget."""
from __future__ import annotations

import copy
import io
import itertools
import json
import random
import re
import tempfile
import unittest
from copy import deepcopy
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from support import FactoryCase, git
from factory import config, control, memory
from factory import proofkit as pk
from factory import skills
from factory import verification as vf
from factory.copilot import AgentResult, CopilotRunner, _echo_event, _is_delta, parse_events
from factory.git import GitError
from factory.orchestrator import BODY_LIMIT, NEW_STATE, Factory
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
        self.assertEqual(out.getvalue().splitlines()[0].strip(), "> apply_patch: docs/a.md")
        self.assertEqual(parse_events([line, ev("tool.execution_start", {"toolName": "skill", "arguments": "x"})])
                         ["tools"], {"apply_patch": 1, "skill": 1})
        self.assertTrue(_is_delta('{"type":"assistant.tool_call_delta","data":{}}'))
        self.assertFalse(_is_delta('{"type":"assistant.message","data":{}}'))


class ProgressLabelsTest(unittest.TestCase):
    """Exercise real formatting and logging without Git worktrees or external agents."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="sf-progress-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        state = {**copy.deepcopy(NEW_STATE), "run_id": "progress", "worktree": str(root), "repo": str(root),
                 "round_base": "base"}
        ledger = mock.patch("factory.orchestrator.skills.Ledger")
        ledger.start()
        self.addCleanup(ledger.stop)
        self.f = Factory(config.load_config(), root / "home", state)
        self.f.runner = mock.Mock()
        self.f.runner.run.side_effect = self.result
        self.f.git = mock.Mock()
        retro = mock.patch("factory.orchestrator.memory.collect_retro", return_value={})
        self.retro = retro.start()
        self.addCleanup(retro.stop)

    def result(self, _prompt, **kwargs):
        write_text(kwargs["log_path"], '{"type":"result","exitCode":7}\n')
        return AgentResult(kwargs["session"] or "session-progress", 7, "finished", kwargs["log_path"],
                           duration=12.4)

    def test_projection_matches_model_and_does_not_mutate(self):
        f, count = self.f, 0
        stages = ("design", "verify", "code", "publish", "watch", "wrapup", "done")
        counters = list(itertools.product(range(6), repeat=3)) + [(10**30, 10**20, 10**10)]
        for stage, (rev, replans, retry) in itertools.product(stages, counters):
            f.state["ctl"] = dict(stage=stage, rev=rev, replans=replans, iter=retry, verified=False)
            before = copy.deepcopy(f.state)
            # Port of Spec.display; deliberately do not use control.NEXT as the oracle.
            fields = (rev, replans, retry + 1 if stage in ("design", "verify", "code") else None)
            expected = f"revision={fields[0]} replan={fields[1]}"
            if fields[2] is not None:
                expected += f" attempt={fields[2]}"
            self.assertEqual((f.progress_label(), f.progress_label()), (expected, expected))
            self.assertEqual(f.label(), f"r{rev}p{replans}i{retry}")
            self.assertEqual(f.state, before)
            count += 1
        f.state["ctl"] = dict(stage="code", rev=2, replans=3, iter=4, verified=True)
        self.assertEqual(f.progress_label(), "revision=2 replan=3 attempt=5")
        for stage in stages[3:]:
            f.ctl["stage"] = stage
            self.assertEqual(f.progress_label(), "revision=2 replan=3")
        print(f"progress implementation and model agree on {count} cases")

    def test_controller_trace_resets_stage_local_attempts(self):
        f = self.f
        lim = {"tries": dict.fromkeys(control.NEXT, 2), "max_replans": 1, "max_rounds": 2}
        trace = [
            ("design", "revision=0 replan=0 attempt=1", "fail"),
            ("design", "revision=0 replan=0 attempt=2", "ok"),
            ("verify", "revision=0 replan=0 attempt=1", "fail"),
            ("verify", "revision=0 replan=0 attempt=2", "fail"),
            ("design", "revision=0 replan=1 attempt=1", "ok"),
            ("verify", "revision=0 replan=1 attempt=1", "ok"),
            ("code", "revision=0 replan=1 attempt=1", "fail"),
            ("code", "revision=0 replan=1 attempt=2", "ok"),
            ("publish", "revision=0 replan=1", "ok"),
            ("watch", "revision=0 replan=1", "feedback"),
            ("design", "revision=1 replan=0 attempt=1", "ok"),
        ]
        for stage, label, outcome in trace:
            self.assertEqual(f.ctl["stage"], stage)
            self.assertEqual(f.progress_label(), label)
            before = copy.deepcopy(f.ctl)
            new, _ = control.step(lim, f.ctl, outcome)
            self.assertEqual(f.ctl, before)
            self.assertTrue(all(type(new[k]) is int and new[k] >= 0 for k in ("rev", "replans", "iter")))
            f.state["ctl"] = new

    def test_run_banners_include_all_contract_examples(self):
        f, out = self.f, io.StringIO()
        f.state["watch_pr"] = True
        f.cfg["watch"]["max_rounds"] = 1
        f.cfg["loop"]["tries"]["code"] = 2
        code = iter(("fail", "ok"))
        f.agent_stage = lambda: next(code) if f.ctl["stage"] == "code" else "ok"
        f.publish = f.watch = f.wrapup = lambda: "ok"
        with redirect_stdout(out):
            state = f.run()
        self.assertEqual(state["ctl"]["stage"], "done")
        banners = [line[line.index("====="):] for line in out.getvalue().splitlines() if "=====" in line]
        self.assertEqual(banners, [
            "===== design [r0p0i0; revision=0 replan=0 attempt=1] =====",
            "===== verify [r0p0i0; revision=0 replan=0 attempt=1] =====",
            "===== code [r0p0i0; revision=0 replan=0 attempt=1] =====",
            "===== code [r0p0i1; revision=0 replan=0 attempt=2] =====",
            "===== publish [r0p0i0; revision=0 replan=0] =====",
            "===== watch [r0p0i0; revision=0 replan=0] =====",
            "===== wrapup [r0p0i0; revision=0 replan=0] =====",
        ])

    def test_call_and_outcome_context_for_new_resumed_and_maintenance_agents(self):
        f = self.f
        for stage, phase, att, retry, session in (
            ("design", "design", "r0p0i0", 0, None),
            ("design", "design", "r0p0i1", 1, "session-progress"),
            ("watch", "respond", "w3", 9, None),
            ("wrapup", "librarian", "r0", 9, "session-progress"),
        ):
            with self.subTest(stage=stage, retry=retry):
                f.ctl.update(stage=stage, iter=retry)
                out = io.StringIO()
                with redirect_stdout(out):
                    res = f.call(phase, att, "prompt", session=session, deny=["write(secret)"], cwd=f.home)
                    self.assertEqual(f.done(res, "fail", "validation failed", "report.md"), "fail")
                progress = "revision=0 replan=0" + (f" attempt={retry + 1}" if stage == "design" else "")
                context = f"{phase} [{att}; {progress}]"
                args, kwargs = f.runner.run.call_args
                self.assertEqual(args, ("prompt",))
                self.assertEqual(kwargs["label"], context)
                self.assertEqual((kwargs["session"], kwargs["deny"], kwargs["cwd"]),
                                 (session, ["write(secret)"], f.home))
                self.assertIn(f"{context}: copilot exited with 7 after 12s", out.getvalue())
                self.assertIn(f"{context}: fail: validation failed", out.getvalue())
                self.assertEqual((f.state["reason"], f.state["report"]), ("validation failed", "report.md"))
                self.assertEqual(self.retro.call_args.kwargs["attempt"], att)
        f.ctl.update(stage="code", iter=4, rev=2, replans=3)
        with redirect_stdout(io.StringIO()):
            res = f.call("code", "r2p3i4", "prompt")
            self.assertEqual(f.done(res, "ok", "validated"), "ok")
        self.assertEqual(f.runner.run.call_args.kwargs["label"],
                         "code [r2p3i4; revision=2 replan=3 attempt=5]")
        self.assertTrue(f.state["attempts"][-1]["success"])

    def test_compact_artifacts_and_attempt_records_remain_compatible(self):
        f = self.f
        with redirect_stdout(io.StringIO()):
            for retry in (0, 1):
                f.ctl["iter"] = retry
                att = f"r0p0i{retry}"
                before = copy.deepcopy(f.ctl)
                f.event("identity", attempt=att)
                report = f.report("failure", "failed check")
                f.check_design = mock.Mock(return_value=("fail", "failed check", report))
                self.assertEqual(f.agent_stage(), "fail")
                self.assertEqual(f.ctl, before)
                self.assertEqual(f.label(), att)
                self.assertEqual(Path(report), f.run_dir / "reports" / f"failure-{att}.md")
                self.assertEqual(Path(report).read_text(encoding="utf-8"), "failed check")
                log_path = f.run_dir / "logs" / f"{retry + 1:02d}-design-{att}.jsonl"
                self.assertTrue(log_path.is_file())
                self.assertTrue((f.run_dir / "briefs" / f"retro-design-{att}.md").is_file())
                self.assertTrue((f.run_dir / "briefs" / "design-r0p0.md").is_file())
                self.assertEqual(f.runner.run.call_args.kwargs["session"], "session-progress" if retry else None)
                self.assertEqual(f.state["session"], "session-progress")
                self.assertIn(str(f.memory_dir / f"design-{att}.json"), f.runner.run.call_args.args[0])
                a = read_json(f.run_dir / "state.json")["attempts"][-1]
                self.assertEqual((a["phase"], a["attempt"], a["resumed"], a["log"], a["exit_code"], a["duration"]),
                                 ("design", att, bool(retry), str(log_path), 7, 12.4))
                self.assertEqual(self.retro.call_args.kwargs["attempt"], att)
                self.assertEqual(f.ledger.record_outcome.call_args.args[2:5], ("design", att, False))
        events = [json.loads(line) for line in (f.run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["label"] for e in events], ["r0p0i0", "r0p0i1"])
        self.assertEqual([e["attempt"] for e in events], ["r0p0i0", "r0p0i1"])

    def test_resume_continues_the_interrupted_agent_session(self):
        f, ok = self.f, mock.Mock(return_value=("ok", "fine", None))
        f.check_design = ok
        f.runner.run.side_effect = KeyboardInterrupt  # the user stops the factory mid-call
        with redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            f.agent_stage()
        started = f.runner.run.call_args.kwargs["new_session"]
        self.assertEqual(read_json(f.run_dir / "state.json")["attempts"][-1]["session_id"], started)
        f.runner.run.side_effect = self.result
        with redirect_stdout(io.StringIO()):
            self.assertEqual(f.agent_stage(), "ok")
        args, kwargs = f.runner.run.call_args
        self.assertEqual(kwargs["session"], started)
        self.assertTrue(args[0].startswith("The factory stopped before it checked your work"))
        self.assertEqual(Path(kwargs["log_path"]).name, "02-design-r0p0i0.jsonl")
        self.assertEqual([a["success"] for a in f.state["attempts"]], [None, True])
        with redirect_stdout(io.StringIO()):  # once checked, the next attempt starts fresh again
            f.agent_stage()
        self.assertIsNone(f.runner.run.call_args.kwargs["session"])

    def test_uncommittable_worktree_fails_the_attempt_instead_of_the_run(self):
        f = self.f
        f.check_design = mock.Mock()
        f.git.commit_all.side_effect = GitError("error: open(\".factory/investigation/python/bin/2to3\"): Invalid argument")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(f.agent_stage(), "fail")
        f.check_design.assert_not_called()
        report = Path(f.state["report"]).read_text(encoding="utf-8")
        self.assertIn("2to3", report)
        self.assertIn(str(f.scratch), report)
        self.assertIn(str(f.scratch), (f.run_dir / "briefs" / "design-r0p0.md").read_text(encoding="utf-8"))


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


class VisualDesignGuidanceTest(unittest.TestCase):
    def guides(self):
        root = Path(__file__).resolve().parents[1]
        return {
            "template": (root / "factory" / "templates" / "design.md").read_text(encoding="utf-8"),
            "skill": (root / ".github" / "skills" / "design-doc" / "SKILL.md").read_text(encoding="utf-8"),
            "rendered": memory.render("design.md", run_id="visual-check", revision=3, mode="new"),
        }

    def test_choose_visuals_for_the_explanation_at_any_size(self):
        policy = (
            r"(?:any|all|every) (?:work )?size",
            r"flowcharts?.{0,100}(?:structure|flow)",
            r"sequence(?: diagrams?)?.{0,100}interact",
            r"state(?: diagrams?)?.{0,100}(?:lifecycle|life cycle|transition)",
            r"tables?.{0,100}comparisons?",
            r"tables?.{0,100}edge cases?",
            r"(?:short|small|concrete).{0,60}(?:code|examples?)",
            r"before.{0,10}after",
            r"(?:prose.only|(?:simple|small|typo).{0,100}(?:need not|no diagram|without|optional))",
        )
        for name, text in self.guides().items():
            with self.subTest(guide=name):
                normalized = " ".join(text.lower().split())
                for pattern in policy:
                    self.assertIsNotNone(re.search(pattern, normalized), f"{name}: missing guidance {pattern!r}")

    def test_compact_mermaid_example_and_readability_rules(self):
        for name, text in self.guides().items():
            with self.subTest(guide=name):
                normalized = " ".join(text.lower().split())
                for pattern in (
                    r"(?:at most|up to|no more than|<=|≤)\s*(?:10|ten)\s+(?:\w+\s+){0,3}nodes",
                    r"participants",
                    r"(?:explain|explanation|describe).{0,100}plain.language",
                    r"real.{0,30}(?:component|file|function|name)",
                    r"(?:replace|instead of|rather than).{0,100}(?:prose|paragraph|text)",
                    r"(?:duplicat|redundan|repetit)",
                    r"(?:visual|diagram|mermaid|markup).{0,100}(?:count|includ).{0,100}(?:budget|limit)",
                ):
                    self.assertIsNotNone(re.search(pattern, normalized), f"{name}: missing guidance {pattern!r}")
                examples = re.findall(r"^```mermaid[ \t]*\n(.*?)^```[ \t]*$", text, re.M | re.S)
                self.assertTrue(examples, f"{name}: include a complete copyable Mermaid fence")
                example = examples[0]
                self.assertRegex(example, r"^(?:flowchart|graph) (?:LR|TD|TB)\b")
                self.assertGreaterEqual(example.count("-->"), 2)
                self.assertRegex(example.lower(), r"architect|verifier|factory|design\.md|design\.json|copilot|brief|task")

    def test_readme_describes_native_visuals(self):
        text = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        paragraphs = re.split(r"\n\s*\n", text.lower())
        self.assertTrue(any("mermaid" in p and "table" in p and
                            ("example" in p or "snippet" in p) and "design" in p for p in paragraphs),
                        "README should describe native design visuals together, not a new artifact pipeline")

    def test_existing_design_contract_and_template_substitution(self):
        guides = self.guides()
        for name, text in guides.items():
            with self.subTest(guide=name):
                for label, budget in (("small fix", 25), ("one function or module", 40),
                                      ("across", 80), ("large", 150), ("docs", 15)):
                    rows = [line for line in text.splitlines() if line.startswith("|") and label in line]
                    self.assertTrue(any(str(budget) in row for row in rows), (name, label, budget))
                for retained in ("design.md", "design.json", "Alternatives considered", "Testing", "Measurements",
                                 "Rollout / migration", "Open questions", "Investigation", "blocked", "historical"):
                    self.assertIn(retained, text)
                normalized = " ".join(text.lower().split())
                self.assertRegex(normalized, r"no.{0,50}(?:ids|formal.methods)")
                self.assertRegex(normalized, r"(?:not|no) passing(?: \w+){0,3} evidence")
        rendered = guides["rendered"]
        for value in ("Run `visual-check`", "**Revision 3**", "design (new)"):
            self.assertIn(value, rendered)
        for placeholder in ("$run_id", "$revision", "$mode"):
            self.assertNotIn(placeholder, rendered)
        self.assertEqual(re.findall(r"^```mermaid\n.*?^```", guides["template"], re.M | re.S),
                         re.findall(r"^```mermaid\n.*?^```", rendered, re.M | re.S))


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
                              "command": ["python", "tests/t.py"], "files": ["tests/t.py"]},
                             {"id": "E2", "kind": "static", "title": "one handler", "validates": ["D1"],
                              "command": ["python", "check.py"]}]}
        write_json(docs.path(pk.DESIGN_FILE), design)
        write_json(docs.path(pk.PLAN_FILE), plan)
        write_text(docs.path(vf.DESIGN_MD), "# Design\n\n```mermaid\nflowchart LR\n  A --> B\n```\n")
        results = {"E1": {"passed": True}, "E2": {"passed": True}}
        status = pk.evaluate(design, plan, {}, results, True)
        body = vf.review(docs, {"lean": {"ok": True}}, status, results, {"E1": "fails", "E2": "fails"}, diff=diff)
        return body.split("<details>")[0]

    def test_small_fix_shows_before_and_after_only(self):
        text = self.visible("fix", [{"case": "`parse('1,')`", "before": "`IndexError`", "after": "`[1]`"}],
                            [("parse.py", 5, 1), ("tests/t.py", 20, 0)])
        for needle in ("**🐛 Fix** · 2 files, +25 −1", "| Case | Before | After |", "| `parse('1,')` | `IndexError` | `[1]` |",
                       "2/2 checks pass · 1 reproduced the bug before this change", "- **split on commas** — simplest"):
            self.assertIn(needle, text)
        for absent in ("Where to look", "What is guaranteed", "mermaid", "Instead of", "Needs your judgement"):
            self.assertNotIn(absent, text)

    def test_large_feature_adds_diagram_guarantees_and_reading_order(self):
        diff = [("parse.py", 50, 0), ("tests/t.py", 40, 0)] + [(f"lib/m{i}.py", 30, 5) for i in range(20)]
        text = self.visible("feature", [{"case": "`parse('1,2')`", "after": "`[1, 2]`"}], diff)
        for needle in ("**✨ Feature** · 22 files", "| Example | Result |", "```mermaid", "**What is guaranteed**",
                       "| Decision | Instead of | Why |", "1. **Parser** — parsing · `parse.py` +50 −0",
                       "2. **Tests**, written before the code · `tests/t.py` +40 −0", "3. Other · `lib/m0.py` +30 −5",
                       "+16 more"):
            self.assertIn(needle, text)

    def test_native_markdown_publication_matches_model_at_every_size(self):
        diffs = {
            "small": [("guide.md", 20, 0)],
            "medium": [("guide.md", 151, 0)],
            "large": [("guide.md", 601, 0)],
        }
        # Initialize the existing real Docs/review fixture, not a mocked renderer.
        self.visible("docs", [], diffs["small"])
        docs = vf.Docs(self.tmp, "r")
        design = read_json(docs.path(pk.DESIGN_FILE))
        plan = read_json(docs.path(pk.PLAN_FILE))
        results = {"E1": {"passed": True}, "E2": {"passed": True}}
        status = pk.evaluate(design, plan, {}, results, True)
        count = 0
        for n in range(201):
            diagrams = [
                f"```mermaid\nflowchart LR\n  Architect --> Verifier{n}\n```",
                f"```mermaid\nsequenceDiagram\n  Verifier{n}->>Coder: frozen tests\n```",
            ][:n % 3]
            table = "| Case | Result |\n|---|---|\n| typo | prose only |\n| interaction | sequence |"
            example = f"```python\nrender('design.md', run_id='visual-{n}')\n```"
            markdown = "\n\n".join([f"# Design {n}", *diagrams, table, example, "Keep native Markdown intact."])
            if n >= 199:
                target = 14999 if n == 199 else 15000
                markdown += "\n\n" + "x" * (target - len(markdown) - 2)
            self.assertLessEqual(len(markdown), 15000)
            source = "\n\n" + markdown + "\n" if n % 2 else markdown
            write_text(docs.path(vf.DESIGN_MD), source)
            for size, diff in diffs.items():
                with self.subTest(case=n, size=size):
                    body = vf.review(docs, {"lean": {"ok": True}}, status, results, diff=diff)
                    visible = body.split("<details>", 1)[0]
                    folded = body.split("Design</summary>\n\n", 1)[1].split("\n\n</details>", 1)[0]
                    # Spec.publish uses the existing outer-whitespace-normalized source.
                    expected = (markdown, diagrams[0] if size == "large" and diagrams else None)
                    shown = re.findall(r"```mermaid\n.*?```", visible, re.S)
                    self.assertLessEqual(len(shown), 1)
                    self.assertEqual((folded, shown[0] if shown else None), expected)
                    self.assertLess(len(body), BODY_LIMIT)
                    count += 1
        print(f"native Markdown publication and model agree on {count} cases")


class ReferencePolicyTest(unittest.TestCase):
    LOCAL = [".factory/design.md", r".FACTORY\spec\Spec.lean", ".factory", "docs/.factory/proof.md",
             r"C:\Tools\Python\python.exe", "c:/Tools/python.exe", r"\\host\share\report.md",
             "//host/share/report.md", "/tmp/report.md", "~/report.md", r"~\report.md",
             "file:///tmp/report.md", "FILE:///C:/report.md", "../report.md", r"..\report.md",
             "docs/../report.md", r"run:\reports\baseline.md", "WT:/proof.md"]
    PUBLIC = ["README.md", "factory/verification.py", "tests/check.py", "docs/design.md", "design.md",
              "proof.md", "verification-plan.md", r"docs\guide.md", "./README.md", "factory.json",
              "docs/.factory-notes.md", "https://example.com/docs", "http://example.com/.factory/a",
              "https://example.com/a/../b?path=/tmp/a", "a / b", "ordinary text", ""]
    MARKER = "[local file omitted]"

    @staticmethod
    def model_local(candidate):
        candidate = candidate.strip().strip("`'\"<>").replace("\\", "/")
        lower = candidate.lower()
        if lower.startswith(("https://", "http://")):
            return False
        parts = lower.split("/")
        return (lower.startswith(("/", "~/", "file:", "wt:", "run:"))
                or (len(lower) >= 2 and lower[0].isalpha() and lower[1] == ":")
                or ".." in parts or ".factory" in parts)

    def test_explicit_path_policy_and_public_markdown_names(self):
        for path in self.LOCAL + self.PUBLIC:
            with self.subTest(path=path):
                self.assertEqual(vf.local_reference(path), path in self.LOCAL)
        for path in self.LOCAL:
            for delimiter in ("`", "'", '"'):
                self.assertTrue(vf.local_reference(delimiter + path + delimiter))

    def test_reference_contexts_spaces_labels_and_source(self):
        m = self.MARKER
        cases = [
            ("See .factory/design.md", f"See {m}"),
            ("`See .factory/design.md`", f"`See {m}`"),
            (r"'C:\Program Files\Python\python.exe'", f"'{m}'"),
            ('"~/my reports/proof.md"', f'"{m}"'),
            ("[report](.factory/design.md)", "report"),
            (r"![proof](C:\reports\proof.png)", "proof"),
            ("[`.factory/design.md`](../report.md)", f"`{m}`"),
            ('[report](<C:/my reports/proof.md>)', "report"),
            ('<a href="file:///tmp/report.md">report</a>', f'<a href="{m}">report</a>'),
            ('<img src="/tmp/report.png" alt="proof">', f'<img src="{m}" alt="proof">'),
            ("```python\n# See /tmp/report.md\nx = '.factory/proof.md'\n```",
             f"```python\n# See {m}\nx = '{m}'\n```"),
            ("README.md and .factory/design.md and docs/design.md",
             f"README.md and {m} and docs/design.md"),
        ]
        for source, expected in cases:
            with self.subTest(source=source):
                self.assertEqual(vf.reviewer_text(source), expected)
                self.assertEqual(vf.reviewer_text(expected), expected)
        for source in self.PUBLIC + [m, "[guide](https://example.com/.factory/design.md)",
                                      "![image](https://example.com/image.png)", "x = a / b\n"]:
            self.assertEqual(vf.reviewer_text(source), source)
        for source in ("<file:///tmp/report.md>", "<C:/reports/proof.md>"):
            cleaned = vf.reviewer_text(source)
            self.assertNotIn(source[1:-1], cleaned)
            self.assertIn(m, cleaned)
            self.assertEqual(vf.reviewer_text(cleaned), cleaned)

    def test_generated_projection_agrees_with_reference_model(self):
        rng = random.Random(20261209)
        paths = self.LOCAL + self.PUBLIC[:10]
        paths += [p.replace("/", "\\") for p in paths if not p.startswith(("http", "file:"))]
        paths += [r"C:\my reports\proof.md", ".factory/my reports.md", "docs/my guide.md"]
        count = 0
        for _ in range(2200):
            source, expected = [], []
            for _ in range(rng.randint(1, 6)):
                path = rng.choice(paths)
                local = self.model_local(path)
                self.assertEqual(vf.local_reference(path), local, path)
                form = rng.choice(("code", "quote", "link", "image"))
                label = rng.choice(("report", "README.md", "`docs/design.md`"))
                if form in ("code", "quote"):
                    delimiter = "`" if form == "code" else '"'
                    source.append(delimiter + path + delimiter)
                    expected.append(delimiter + (self.MARKER if local else path) + delimiter)
                else:
                    prefix = "!" if form == "image" else ""
                    source.append(f"{prefix}[{label}]({path})")
                    expected.append(label if local else source[-1])
            # Port of Spec.project: ordered flatMap, local paths omitted, local links keep labels.
            raw, want = " then ".join(source), " then ".join(expected)
            got = vf.reviewer_text(raw)
            self.assertEqual(got, want, raw)
            self.assertEqual(vf.reviewer_text(got), got, raw)
            count += 1
        print(f"reference projection agree on {count} cases")


class ReviewLocalReferencesTest(FactoryCase):
    def fixture(self, docs=None):
        docs = docs or vf.Docs(self.tmp, "reference-review")
        design = {
            "kind": "fix", "summary": "Keep README.md; omit `.factory/summary.md`.",
            "examples": [{"case": "See `.factory/example.md`", "before": "old", "after": "README.md"}],
            "requirements": [{"id": "R1", "title": "Keep README.md", "text": "See `/tmp/requirement.md`",
                              "priority": "must"}],
            "assumptions": [{"id": "A1", "title": "Check `~/assumption.md`", "statement": "See `../ledger.md`",
                             "category": "implementation"}],
            "decisions": [{"id": "D1", "title": "Use `.factory/choice.md`", "choice": "Keep README.md",
                           "rationale": "See `run:/decision.md`", "alternatives": ["See `wt:/alternative.md`"]}],
            "components": [{"name": "Private", "files": [".factory/design.md"], "responsibility": "local"},
                           {"name": "Public", "files": ["README.md", ".factory/design.md", "README.md"],
                            "responsibility": "read first"}]}
        late = "python tests/check.py " + ("--verbose " * 20)
        plan = {"spec": {"dir": "spec", "main": "Spec.lean"}, "evidence": [
            {"id": "E1", "kind": "unit", "title": "first", "validates": ["R1", "D1"],
             "command": late + r"C:\Tools\Python\python.exe",
             "files": [".factory/checks/check.py", "tests/check.py"]},
            {"id": "E2", "kind": "integration", "title": "second", "validates": ["A1"],
             "command": ["python", "tests/check.py"] + ["--verbose"] * 20 + [r"C:\my reports\check.py"],
             "files": [r".factory\private.py"]}]}
        write_json(docs.path(pk.DESIGN_FILE), design)
        write_json(docs.path(pk.PLAN_FILE), plan)
        write_text(docs.path(vf.DESIGN_MD),
                   "# Inline design\nSee `.factory/design.md`; keep README.md.\n"
                   "```mermaid\nflowchart LR\n A[\"/tmp/diagram.md\"] --> B[\"README.md\"]\n```\n")
        write_text(docs.path("spec/Spec.lean"), "-- source: file:///tmp/source.lean\nnamespace Spec\nend Spec\n")
        return docs, design, plan

    def test_planned_evaluated_and_all_layouts_preserve_results_and_inline_detail(self):
        docs, design, plan = self.fixture()
        results, before = {"E1": {"passed": True}, "E2": {"passed": False}}, {"E1": "fails", "E2": "holds"}
        check = {"lean": {"ok": False, "errors": ["See `../gap.md`"]}}
        raw = {p: p.read_bytes() for p in docs.dir.rglob("*") if p.is_file()}
        for diff in (None, [("README.md", 2, 1)],
                     [("README.md", 200, 1), ("tests/check.py", 20, 0), ("/tmp/fallback.md", 3, 0)],
                     [("README.md", 2, 1), ("tests/check.py", 20, 0), ("/tmp/fallback.md", 700, 0)]):
            for evaluated in (False, True):
                with self.subTest(diff=diff, evaluated=evaluated):
                    rs = results if evaluated else None
                    status = pk.evaluate(design, plan, {}, rs, False)
                    snapshot = deepcopy((check, status, results, before, diff))
                    text = vf.review(docs, check, status, rs, before, diff=diff)
                    self.assertNotIn(".factory/", text)
                    self.assertNotIn(".factory\\", text)
                    for absent in ("/tmp/", "~/assumption.md", "../ledger.md", "../gap.md",
                                   "run:/decision.md", "wt:/alternative.md", "C:\\", "**Private**"):
                        self.assertNotIn(absent, text)
                    for kept in ("README.md", "Inline design", "namespace Spec", "Design</summary>", "**E1**", "**E2**"):
                        self.assertIn(kept, text)
                    self.assertEqual(text.count("factory-only check (not in this PR)"), 2)
                    if evaluated:
                        self.assertIn("1/2 checks pass", text)
                        rows = [line for line in text.splitlines() if line.startswith("| **E")]
                        self.assertIn(f"{vf.ICON['bad']} → {vf.ICON['ok']}", rows[0])
                        self.assertIn(f"{vf.ICON['ok']} → {vf.ICON['bad']}", rows[1])
                    else:
                        self.assertIn("2 checks written and frozen", text)
                    if diff is None or sum(a + d for _, a, d in diff) > 150:
                        self.assertIn("1. **Public**", text)
                        self.assertIn("2. **Tests**", text)
                    if diff:
                        totals = (f"{len(diff)} file{'s' if len(diff) > 1 else ''}, "
                                  f"+{sum(a for _, a, _ in diff)} −{sum(d for _, _, d in diff)}")
                        self.assertIn(totals, text)
                    visible = text.split("<details>")[0]
                    large = diff is None or sum(a + d for _, a, d in diff) > 600
                    self.assertEqual("```mermaid" in visible, large)
                    self.assertEqual((check, status, results, before, diff), snapshot)
        self.assertEqual({p: p.read_bytes() for p in raw}, raw)

    def test_reading_order_filters_before_numbering_and_more_count(self):
        docs, design, plan = self.fixture()
        public = [f"docs/guide{i}.md" for i in range(6)]
        design["components"] = [{"name": "Guides", "files": [".factory/a.md", *public, public[0]],
                                 "responsibility": "read"}]
        write_json(docs.path(pk.DESIGN_FILE), design)
        status = pk.evaluate(design, plan, {}, None, True)
        for diff in (None, [(p, 1, 0) for p in [".factory/a.md", *public, "extra.md", "/tmp/other.md"]]):
            lines = vf.Review(docs, {"lean": {"ok": True}}, status, diff=diff).files()
            text = "\n".join(lines)
            self.assertNotIn(".factory", text)
            self.assertNotIn("/tmp/", text)
            self.assertIn("+2 more", text)
            self.assertNotIn("+3 more", text)
            self.assertEqual([line.split(". ", 1)[0] for line in lines if line[:1].isdigit()], ["1", "2"])

    def test_public_commands_remain_runnable_and_local_commands_are_classified_in_full(self):
        docs, design, plan = self.fixture()
        for command in (["python", "tests/check.py"], "python tests/check.py",
                        "python tests/check.py https://example.com/.factory/report.md"):
            plan["evidence"] = [dict(plan["evidence"][0], command=command)]
            write_json(docs.path(pk.PLAN_FILE), plan)
            status = pk.evaluate(design, plan, {}, None, True)
            rows = "\n".join(vf.Review(docs, {"lean": {"ok": True}}, status).checks())
            shown = command if isinstance(command, str) else " ".join(command)
            self.assertIn(f"`{shown}`", rows)
            self.assertNotIn("factory-only check", rows)

    def test_plan_and_proof_markdown_writers_use_clean_review_output(self):
        f = self.factory()
        docs, design, plan = self.fixture(f.docs)
        for evidence in plan["evidence"]:
            evidence["expect_baseline"] = "pass"
        write_json(docs.path(pk.PLAN_FILE), plan)
        results = {"E1": {"passed": True}, "E2": {"passed": True}}
        pc = {"ok": True, "lean": {"ok": True, "version": "fixture"}, "analysis": {}}
        lock = {"files": {}, "lock_digest": "fixture", "lean_version": "fixture"}
        with mock.patch.object(vf, "freeze", return_value=lock), \
                mock.patch.object(vf, "run_evidence", return_value=results):
            errors, falsified, _ = f.freeze_and_baseline(pc)
        self.assertEqual((errors, falsified), ([], []))
        f.last_vr = {**pc, "passed": True, "restored": [], "plan_errors": [], "results": results,
                     "status": pk.evaluate(design, plan, {}, results, True), "commit": f.git.head()}
        f.prove()
        for name in (vf.PLAN_MD, vf.PROOF_MD):
            text = docs.path(name).read_text(encoding="utf-8")
            for absent in (".factory/", "/tmp/", "C:\\", "run:/"):
                self.assertNotIn(absent, text)
            for kept in ("Inline design", "README.md", "namespace Spec"):
                self.assertIn(kept, text)


class PrLocalReferencesTest(FactoryCase):
    def test_failure_and_supplied_review_are_cleaned_before_body_clipping(self):
        f = self.factory()
        f.state["failure_reason"] = r"See C:\private\failure.md and ../failure.md"
        # A long private destination must disappear before it consumes the review budget.
        review = ("# Review\n[report](C:/" + "x" * BODY_LIMIT + "/proof.md)\n"
                  "TAIL README.md and https://example.com/docs\n`See .factory/design.md`\n")
        for passed in (False, True):
            body = f.pr_body(passed, review)
            self.assertLessEqual(len(body), BODY_LIMIT)
            for kept in ("<!-- software-factory -->", "# Review", "report", "TAIL README.md",
                         "https://example.com/docs", "Comment to request changes"):
                self.assertIn(kept, body)
            for absent in ("C:/", "C:\\", "../failure.md", ".factory/design.md"):
                self.assertNotIn(absent, body)
            self.assertEqual("Not verified" in body, not passed)


if __name__ == "__main__":
    unittest.main()
