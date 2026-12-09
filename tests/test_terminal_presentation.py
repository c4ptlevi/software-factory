"""Semantic output integration without live agents, authentication, or shared runs."""
from __future__ import annotations

import copy
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import support
import test_console as previews
import test_units as units
from factory import cli, copilot as cp, orchestrator as orch, skills
from factory.config import load_config
from factory.util import log, read_json, write_json
from test_terminal_primitives import Output, PREFIX, RESET, console, model_row

SGR = re.compile(r"\x1b\[(?:34|1;36|32|33|1;31|35|36|2|0)m")


def plain(text):
    return SGR.sub("", text)


@contextmanager
def capture(enabled=True):
    api, out, err = console(), Output(enabled), io.StringIO()
    with patch.dict(os.environ, {"NO_COLOR": "" if enabled else "1", "TERM": "xterm"}), \
            patch.object(api, "_enable_windows_vt", return_value=True), \
            redirect_stdout(out), redirect_stderr(err):
        yield out
    assert err.getvalue() == "", f"presentation unexpectedly moved to stderr: {err.getvalue()!r}"


class Roles(unittest.TestCase):
    def assert_role(self, text, needle, role):
        rows = [row for row in text.splitlines() if needle in plain(row)]
        self.assertEqual(len(rows), 1, (needle, text))
        self.assertEqual(rows[0], model_row(True, role, plain(rows[0])))


class LogTest(Roles):
    def test_examples_labels_payload_flush_and_row_resets(self):
        labels = {"info": "INFO", "stage": "STAGE", "success": "OK", "warning": "WARN", "error": "FAIL"}
        message = "validation FAILED: 0/1 evidence, verdict failed"
        for enabled in (False, True):
            with capture(enabled) as out, patch.object(out, "flush", wraps=out.flush) as flush:
                for level in labels:
                    log(message, level=level)
                log("FAILED is quoted agent text")
                log("first\n\nlast", level="error")
            rows = out.getvalue().splitlines()
            self.assertEqual(len(rows), 9)
            for row, (role, label) in zip(rows, labels.items()):
                self.assertRegex(plain(row), rf"^\[factory \d{{2}}:\d{{2}}:\d{{2}}\] \[{label}\] {re.escape(message)}$")
                self.assertEqual(row, model_row(enabled, role, plain(row)))
            self.assertIn("[INFO] FAILED is quoted agent text", plain(rows[5]))
            self.assertRegex(plain(rows[6]), r"^\[factory \d{2}:\d{2}:\d{2}\] \[FAIL\] first$")
            self.assertEqual(plain(rows[7]), "")
            self.assertEqual(plain(rows[8]), "last")
            for row in (rows[6], rows[8]):
                self.assertEqual(row, model_row(enabled, "error", plain(row)))
            self.assertTrue(flush.called)
            self.assertNotIn("\x1b", plain(out.getvalue()))
            if not enabled:
                self.assertNotIn("\x1b", out.getvalue())


class LifecycleTest(Roles):
    setUp = units.ProgressLabelsTest.setUp
    result = units.ProgressLabelsTest.result

    def test_stage_done_exit_and_replan_roles(self):
        f = self.f
        f.ctl["stage"] = "verify"
        f.agent_stage = lambda: "ok"
        f.publish = f.watch = f.wrapup = lambda: "ok"
        with capture() as out:
            f.run()
        self.assert_role(out.getvalue(),
                         "===== verify [r0p0i0; revision=0 replan=0 attempt=1] =====", "stage")
        for outcome, role, label in (("ok", "success", "OK"), ("fail", "error", "FAIL"),
                                      ("redesign", "warning", "WARN")):
            with capture() as out:
                result = f.call("verify", "r0p0i0", "prompt")
                self.assertEqual(f.done(result, outcome, "checked"), outcome)
            self.assert_role(out.getvalue(), "copilot exited with 7", "error")
            self.assert_role(out.getvalue(), f": {outcome}: checked", role)
            self.assertIn(f"[{label}]", plain(out.getvalue()))
        for timed_out in (False, True):
            f.runner.run.side_effect = lambda _prompt, **kw: cp.AgentResult(
                "zero", 0, "FAILED quoted", kw["log_path"], timed_out=timed_out)
            with capture() as out:
                f.call("verify", "r0p0i0", "prompt")
            self.assert_role(out.getvalue(), "copilot exited with 0", "error" if timed_out else "info")
        f.archive = Mock(return_value="fixture reason")
        f.comment = Mock()
        with capture() as out:
            f.replan()
            f.abandon_revision()
            f.fail_run()
        for needle, role in (("REPLAN:", "warning"), ("abandoned:", "warning"), ("run failed:", "error")):
            self.assert_role(out.getvalue(), needle, role)
        self.assertEqual(f.state["status"], "failed")

    def test_validation_baseline_and_persisted_records(self):
        f = self.f
        f.lock = Mock(return_value={})
        f.git.head.return_value = "head"
        for passed in (False, True):
            vr = {"passed": passed, "status": {"verdict": "tested" if passed else "failed"},
                  "lean": {"ok": True}, "results": {"E": {"passed": passed}},
                  "plan_errors": [], "tampered": [], "falsified": []}
            with capture() as out, patch.object(orch.pk, "check_lock", return_value=[]), \
                    patch.object(orch.vf, "validate", return_value=copy.deepcopy(vr)):
                self.assertEqual(f.validate("fixture")["passed"], passed)
            self.assert_role(out.getvalue(), "validation PASSED" if passed else "validation FAILED",
                             "success" if passed else "error")
            stored = read_json(f.run_dir / "validation" / "fixture.json")
            self.assertEqual(stored["results"], vr["results"])
            self.assertEqual(stored["status"], vr["status"])
            self.assertNotIn("\x1b", json.dumps(stored))
            self.assertEqual(read_json(f.run_dir / "state.json"), f.state)
        f.git.commit_all.return_value = "freeze"
        for errors in ([], ["fixture error"]):
            with capture() as out, patch.object(orch.vf, "load", return_value=({}, {})), \
                    patch.object(orch.vf, "freeze", return_value={}), \
                    patch.object(orch.pk, "evaluate", return_value={}), \
                    patch.object(orch.vf, "review", return_value="unchanged report"), \
                    patch.object(orch.vf, "run_evidence", return_value={}), \
                    patch.object(orch.vf, "baseline", return_value=({}, errors, [])), \
                    patch.object(orch.vf, "baseline_report", return_value="unchanged baseline"):
                f.freeze_and_baseline({"lean": {"version": "fixture", "ok": True}, "analysis": {}})
            self.assert_role(out.getvalue(), f"baseline: {len(errors)} error(s)",
                             "error" if errors else "success")

    def test_maintenance_and_finish_use_persisted_status(self):
        f = self.f
        f.librarian = Mock(side_effect=ValueError("fixture upkeep"))
        f.skills_maintenance = Mock()
        for status in ("verified", "failed"):
            f.state.update(status=status, maintenance_errors=[])
            with capture() as out, patch.object(orch.memory, "write_run_note"):
                self.assertEqual(f.wrapup(), "ok")
            self.assert_role(out.getvalue(), "WARNING librarian:", "warning")
            self.assert_role(out.getvalue(), f"finished: {status}", "success" if status == "verified" else "error")
            self.assertEqual(f.state["status"], status)
            self.assertEqual(len(f.state["maintenance_errors"]), 1)


class PreviewColorTest(Roles):
    def test_roles_post_layout_and_exact_plain_equivalence(self):
        fixtures = [
            (previews.event("tool.execution_start", {"toolName": "view", "arguments": {
                "path": str(previews.WT / ("long" * 100) / "tail.py"), "view_range": [1, -1]}}), "tool"),
            (previews.event("assistant.message", {"content": "FAILED \x1b \r\n" + "x" * 600}), "assistant"),
            (previews.event("skill.invoked", {"name": "design-doc"}), "success"),
            ("ordinary FAILED output", "info"),
            (previews.event("tool.execution_complete", {"toolCallId": "c1", "result": {
                "content": "hidden-body\n" + previews.VIEW_NOTICE}}), "warning"),
            (previews.event("tool.execution_start", {"toolName": "apply_patch", "arguments":
                "*** Begin Patch\n*** Update File: a.py\n@@\n-old\n+new\n*** End Patch"}), "tool"),
        ]
        for width in (1, 8, 19, 20, 40, 80):
            for line, role in fixtures:
                outputs = []
                for enabled in (False, True):
                    with capture(enabled) as out:
                        cp._echo_event(line, width=width, is_tty=True, log_path=previews.LOG,
                                       worktree=previews.WT, run_dir=previews.RUN)
                    outputs.append(out.getvalue())
                with self.subTest(width=width, role=role):
                    self.assertEqual(plain(outputs[1]), outputs[0])
                    self.assertTrue(all(len(row) <= width for row in outputs[0].splitlines()))
                    self.assertTrue(outputs[1].startswith(PREFIX[role]))
                    self.assertNotIn("hidden-body", outputs[1])
                    for row in outputs[1].splitlines():
                        self.assertTrue(row.endswith(RESET), repr(row))
                    self.assertNotIn("\x1b", plain(outputs[1]))
        for needle in ("[factory display abbreviated]", "[factory argument summary]",
                       "[tool output truncated upstream]"):
            for line, _ in fixtures:
                with capture() as out:
                    cp._echo_event(line, width=80, is_tty=True, log_path=previews.LOG)
                if needle in plain(out.getvalue()):
                    self.assert_role(out.getvalue(), needle, "warning")
                    self.assert_role(out.getvalue(), "received-event log", "muted")
        with capture() as out:
            abbreviated = cp._print_console("x\r\n\t\x1b", width=40, role="assistant")
        self.assertFalse(abbreviated)
        self.assertEqual(plain(out.getvalue()), r"    x\n\t\x1b" + "\n")
        # A layout override must never turn a pipe into a color-capable stream.
        with capture(False) as out:
            cp._echo_event(fixtures[0][0], width=40, is_tty=True)
        self.assertNotIn("\x1b", out.getvalue())

    def test_real_pump_modes_preserve_received_bytes_and_child_environment(self):
        with tempfile.TemporaryDirectory(prefix="sf-color-") as directory:
            tmp = Path(directory)
            launches = []
            real = cp.subprocess.Popen

            def launch(*args, **kwargs):
                launches.append((args, kwargs.copy()))
                return real(*args, **kwargs)

            for enabled, echo, fail in ((False, True, False), (True, True, False),
                                        (True, False, False), (True, True, True)):
                with capture(enabled) as out, patch.object(cp.subprocess, "Popen", side_effect=launch):
                    output, path = previews.PumpTest.replay(
                        self, tmp, echo_on=echo, tty=enabled, width=40, fail=fail, context=True)
                self.assertEqual(launches[-1][1]["env"].get("NO_COLOR"), "" if enabled else "1")
                expected = "".join(line for line in previews.stream_fixture()
                                   if "assistant.tool_call_delta" not in line)
                # TextIO on Windows writes CRLF; color must not change those saved bytes.
                self.assertEqual(path.read_bytes(), expected.replace("\n", os.linesep).encode("utf-8"))
                self.assertNotIn("\x1b", path.read_text(encoding="utf-8"))
                if enabled and echo and not fail:
                    self.assertIn(PREFIX["tool"], output)
                    self.assertIn(PREFIX["assistant"], output)
                    self.assertIn(PREFIX["success"], output)
                if fail:
                    self.assert_role(output, "echo disabled", "warning")
            first = launches[0]
            for args, kwargs in launches[1:]:
                self.assertEqual(args, first[0])
                self.assertEqual(kwargs["cwd"], first[1]["cwd"])
                baseline_env = {k: v for k, v in first[1]["env"].items() if k != "NO_COLOR"}
                self.assertEqual({k: v for k, v in kwargs["env"].items() if k != "NO_COLOR"}, baseline_env)

    def test_process_timeout_is_error_and_retains_124(self):
        with tempfile.TemporaryDirectory(prefix="sf-timeout-") as directory:
            tmp = Path(directory)
            runner = cp.CopilotRunner(load_config(None, {"copilot": {"echo": False}}), tmp)
            proc = Mock(stdout=io.StringIO(""), pid=12345, returncode=0)
            proc.wait.side_effect = [subprocess.TimeoutExpired("fixture", 1), 0]
            with capture() as out, patch.object(runner, "build_argv", return_value=["fixture"]), \
                    patch.object(cp.subprocess, "Popen", return_value=proc), patch.object(cp, "kill_tree") as kill:
                result = runner.run("prompt", cwd=tmp, log_path=tmp / "received.jsonl", timeout_min=0.01)
            kill.assert_called_once_with(12345)
            self.assertEqual((result.exit_code, result.timed_out, result.ok), (124, True, False))
            self.assert_role(out.getvalue(), "phase timed out", "error")


class CliTest(Roles):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="sf-cli-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = {**copy.deepcopy(orch.NEW_STATE), "run_id": "example", "worktree": str(self.home / "tree")}
        self.path = self.home / "runs" / "example" / "state.json"
        self.cfg = load_config()

    def test_summary_status_rows_and_json_example(self):
        attempts = [{"phase": "verify", "attempt": f"r0p0i{i}", "session_id": "session",
                     "duration": 12, "skills": [], "success": success} for i, success in enumerate((True, False, None))]
        self.state.update(attempts=attempts, maintenance_errors=[{"error": "upkeep warning"}])
        for status, role in (("running", "info"), ("verified", "success"), ("failed", "error")):
            self.state["status"] = status
            before = copy.deepcopy(self.state)
            want = (f"example  stage=design  status={status}  rev=0  replans=0  "
                    "validation=-/-  pr=-  maintenance_errors=1")
            self.assertEqual(orch.summarize(self.state), want)
            with capture() as out:
                cli._print_summary(self.state)
            self.assertEqual(out.getvalue(), model_row(True, role, want) + "\n")
            write_json(self.path, self.state)
            with capture() as out:
                self.assertEqual(cli.cmd_status(SimpleNamespace(run_id="example", json=False), self.cfg, self.home), 0)
            self.assert_role(out.getvalue(), want, role)
            for i, attempt_role in enumerate(("success", "error", "muted")):
                self.assert_role(out.getvalue(), f"r0p0i{i}", attempt_role)
            self.assert_role(out.getvalue(), "upkeep warning", "warning")
            with capture() as out:
                cli.cmd_status(SimpleNamespace(run_id=None, json=False), self.cfg, self.home)
            self.assertEqual(out.getvalue(), model_row(True, role, want) + "\n")
            with capture() as out:
                self.assertEqual(cli.cmd_status(SimpleNamespace(run_id="example", json=True), self.cfg, self.home), 0)
            self.assertEqual(json.loads(out.getvalue()), before)
            self.assertNotIn("\x1b", out.getvalue())
            self.assertEqual(read_json(self.path), before)
            self.assertEqual(self.state, before)

    def test_machine_json_finish_interrupt_and_factory_error_returns(self):
        with capture() as out:
            self.assertEqual(cli.cmd_config(None, self.cfg, self.home), 0)
        self.assertEqual(json.loads(out.getvalue()), {**self.cfg, "_home": str(self.home)})
        payload = [{"skill": "sample", "passed": False, "failed": ["unchanged"]}]
        for action in ("eval", "curate"):
            with capture() as out, patch.object(cli.skills, "Ledger"), \
                    patch.object(cli.skills, "catalog", return_value={}), patch.object(cli.skills, "ensure_meta"), \
                    patch.object(cli.skills, "grade_all", return_value=[]), \
                    patch.object(cli.skills, "run_evals", return_value=payload), \
                    patch.object(cli.skills, "curate", return_value=payload):
                self.assertEqual(cli.cmd_skills(
                    SimpleNamespace(action=action, names=["sample"]), self.cfg, self.home), 0)
            self.assertEqual(json.loads(out.getvalue()), payload)
        for status, code, role in (("verified", 0, "success"), ("failed", 1, "error")):
            f = Mock(state={**self.state, "status": status}, run_id="example")
            with capture() as out:
                self.assertEqual(cli._finish(f), code)
            self.assert_role(out.getvalue(), f"status={status}", role)
            f.close.assert_called_once()
            f.ctl = {"stage": "done"}
            with capture() as out, patch.object(cli, "_resolve_run", return_value="example"), \
                    patch.object(cli.Factory, "load", return_value=f):
                self.assertEqual(cli.cmd_resume(
                    SimpleNamespace(run_id="example", no_watch=False), self.cfg, self.home), 0)
            self.assert_role(out.getvalue(), f"status={status}", role)
        f = Mock(state=self.state, run_id="example")
        f.run.side_effect = KeyboardInterrupt
        with capture() as out:
            self.assertEqual(cli._finish(f), 130)
        self.assert_role(out.getvalue(), "interrupted; continue", "warning")
        f.save.assert_called_once()
        f.close.assert_called_once()
        with capture() as out, patch.object(cli, "factory_home", return_value=self.home), \
                patch.object(cli, "apply_env"), patch.object(cli, "load_config", return_value=self.cfg), \
                patch.object(cli, "cmd_status", side_effect=cli.FactoryError("fixture failure")):
            self.assertEqual(cli.main(["status", "example"]), 2)
        self.assert_role(out.getvalue(), "error: fixture failure", "error")

    def test_evidence_structured_failures_leave_captured_child_text_untouched(self):
        child = "raw child output: FAILED \x1b[95mexternal\x1b[0m\n"
        for passed in (False, True):
            result = {"E": {"id": "E", "passed": passed, "exit_code": 0 if passed else 1,
                            "timed_out": False, "regex_ok": True, "output_tail": child}}
            before = copy.deepcopy(result)
            with capture() as out, patch.object(cli, "_run_ctx", return_value=({}, Mock(), self.home)), \
                    patch.object(cli, "load_config", return_value=self.cfg), \
                    patch.object(cli.vf, "load", return_value=({}, {})), \
                    patch.object(cli.vf, "run_evidence", return_value=result):
                self.assertEqual(cli.cmd_evidence(SimpleNamespace(only=None), self.cfg, self.home), 0 if passed else 1)
            self.assert_role(out.getvalue(), f"{int(passed)}/1 evidence checks pass", "success" if passed else "error")
            if not passed:
                self.assert_role(out.getvalue(), "E FAILED", "error")
                self.assertIn(child + "\n", out.getvalue())
            self.assertEqual(result, before)

    def test_doctor_required_failure_optional_missing_and_success(self):
        for fail_git in (False, True):
            def version(argv, *_args, **_kwargs):
                return {"code": int(fail_git and argv[0] == "git"), "out": "fixture version"}

            with capture() as out, patch.object(cli.CopilotRunner, "base_command", return_value=(["fixture"], False)), \
                    patch.object(cli.shutil, "which", return_value="fixture"), \
                    patch.object(cli.pk, "run", side_effect=version), \
                    patch.object(cli.pk, "find_tool", return_value="lean"), \
                    patch.object(cli.skills, "catalog", return_value={"sample": SimpleNamespace(origin="seed")}), \
                    patch.object(cli, "copilot_home", return_value=self.home / "missing"):
                self.assertEqual(cli.cmd_doctor(None, self.cfg, self.home), int(fail_git))
            self.assert_role(out.getvalue(), "] git ", "error" if fail_git else "success")
            self.assert_role(out.getvalue(), "] integration ", "warning")
            self.assert_role(out.getvalue(), "] python ", "success")


class SkillEvalTest(Roles):
    def test_eval_role_comes_from_failed_checks_not_process_exit_or_message(self):
        with tempfile.TemporaryDirectory(prefix="sf-eval-") as directory:
            home = Path(directory)
            source = home / "source"
            source.mkdir()
            (source / "SKILL.md").write_text("fixture", encoding="utf-8")
            info = SimpleNamespace(name="sample", dir=source, meta={"version": 1})
            result = cp.AgentResult("sample", 0, "PASS FAILED quoted", home / "log")
            runner, ledger = Mock(), Mock()
            runner.run.return_value = result
            for failed in ([], ["missing output"]):
                with capture() as out, patch.object(skills, "load_cases", return_value=[
                        {"id": "one", "prompt": "fixture", "checks": []}]), \
                        patch.object(skills.pk, "run", return_value={}), \
                        patch.object(skills, "evaluate_checks", return_value=failed):
                    got = skills.run_evals(runner, ledger, {"sample": info}, home, ["sample"])
                self.assertEqual(got[0]["passed"], not failed)
                self.assertEqual(got[0]["failed"], failed)
                self.assert_role(out.getvalue(), "eval sample/one:", "error" if failed else "success")


if __name__ == "__main__":
    unittest.main()
