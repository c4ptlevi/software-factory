"""Console contracts: lexical paths, lossless layout, provenance, and real pump IO."""
from __future__ import annotations

import io
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import support  # repository import setup, shared with the existing unittest suite
from factory import copilot as cp
from factory.config import load_config
from factory.orchestrator import Factory

WT = Path(r"E:\Factory Work\tree")
RUN = Path(r"E:\Factory Work\runs\example")
LOG = Path(r"E:\Factory Work\runs\example\logs\02-verify.jsonl")
VIEW_NOTICE = "[Output truncated. Use view_range=[544, ...] to continue reading. File has at least 577 lines.]"
TEMP_NOTICE = r"[Truncated ... full output temporarily saved to D:\tmp\copilot-output.txt]"


def event(kind, data=None, **extra):
    return json.dumps({"type": kind, "data": data or {}, **extra}, ensure_ascii=False) + "\n"


class Output(io.StringIO):
    def __init__(self, tty=False):
        super().__init__()
        self.tty = tty

    def isatty(self):
        return self.tty


def echo(line, width=80, tty=False, **kwargs):
    out = Output(tty)
    with redirect_stdout(out):
        cp._echo_event(line, width=width, is_tty=tty, log_path=LOG,
                       worktree=WT, run_dir=RUN, **kwargs)
    return out.getvalue()


def joined(output):
    return "".join(line[4:] if line.startswith("    ") else line for line in output.splitlines())


def layout_model(text, prefix, width, lines=4):
    """Port of Spec.layout, with its flattened payload hard-wrapped into rows."""
    if width is None:
        return [prefix + text], False
    decoration = prefix[:min(len(prefix), max(0, width - 5))]
    columns = width - len(decoration)
    budget = lines * columns
    abbreviated = width >= 20 and len(text) > budget
    if abbreviated:
        retained = budget - 3
        head, tail = (retained + 1) // 2, retained // 2
        text = text[:head] + "..." + text[len(text) - tail:]
    rows = [decoration + text[i:i + columns] for i in range(0, len(text), columns)]
    return rows or [decoration], abbreviated


class LayoutTest(unittest.TestCase):
    def test_exact_model_on_boundaries_and_generated_printable_inputs(self):
        self.assertTrue(callable(getattr(cp, "_layout_preview", None)), "missing layout helper")
        rng = random.Random(20261209)
        cases = []
        for width in (1, 8, 19, 20, 40, 80, None):
            for prefix in ("", "    ", "decorative-prefix-that-is-too-long: "):
                for lines in (1, 4):
                    capacity = 40 if width is None else width - min(len(prefix), max(0, width - 5))
                    for length in (0, 1, lines * capacity - 1, lines * capacity, lines * capacity + 1, 501):
                        cases.append((" aZ9'\\\" " * (length // 8 + 1), length, prefix, width, lines))
        for _ in range(2500):
            length = rng.randrange(1200)
            text = "".join(chr(rng.randrange(32, 127)) for _ in range(length))
            cases.append((text, length, " " * rng.randrange(35),
                          rng.choice((None, 1, 8, 19, 20, 40, 80)), rng.randrange(1, 7)))
        for source, length, prefix, width, lines in cases:
            text = (source * (length + 1))[:length] if len(source) < length else source[:length]
            with self.subTest(width=width, length=length, lines=lines):
                self.assertEqual(cp._layout_preview(text, prefix=prefix, width=width, max_lines=lines),
                                 layout_model(text, prefix, width, lines))
        print(f"layout and model agree on {len(cases)} cases")


class PreviewTest(unittest.TestCase):
    def test_lexical_roots_and_complete_arguments(self):
        paths = [
            (r"E:\Factory Work\tree\factory\copilot.py", r"wt:\factory\copilot.py"),
            (r"E:\Factory Work\runs\example\briefs\design-r0p0.md", r"run:\briefs\design-r0p0.md"),
            (r"e:\FACTORY WORK\TREE\factory\copilot.py", r"wt:\factory\copilot.py"),
            ("e:/FACTORY WORK/TREE/factory/copilot.py", "wt:/factory/copilot.py"),
            (str(WT), "wt:"),
            (r"E:\Factory Work\tree-other\copilot.py", r"E:\Factory Work\tree-other\copilot.py"),
            (r"D:\elsewhere\copilot.py", r"D:\elsewhere\copilot.py"),
            (r"E:\Factory Work\tree\space name\long-file.extension", r"wt:\space name\long-file.extension"),
        ]
        for path, want in paths:
            with self.subTest(path=path):
                self.assertEqual(cp._display_path(path, worktree=WT, run_dir=RUN), want)
        self.assertEqual(cp._display_path(str(WT), worktree=WT, run_dir=WT), "wt:")
        self.assertEqual(cp._display_path(str(WT / "nested" / "a.py"),
                                         worktree=WT, run_dir=WT / "nested"), r"run:\a.py")
        self.assertEqual(cp._display_path(r"\\SERVER\Share\tree\a.py",
                                         worktree=Path(r"\\server\share\tree")), r"wt:\a.py")
        if os.name != "nt":
            self.assertEqual(cp._display_path("/Tree/a.py", worktree=Path("/tree")), "/Tree/a.py")
        actual = r"E:\projects\software-factory\home\worktrees\20261209-143858-add-local-factory-metrics-toke"
        self.assertEqual(cp._display_path(actual + r"\factory\copilot.py", worktree=Path(actual)),
                         r"wt:\factory\copilot.py")
        command = f"Get-Content '{WT}\\factory\\copilot.py' -Tail 8"
        hint = cp._tool_hint({"command": command}, worktree=WT)
        self.assertEqual(hint, r"Get-Content 'wt:\factory\copilot.py' -Tail 8")
        ambiguous = f"Write-Output 'prefix{WT}\\a.py'"
        self.assertEqual(cp._tool_hint({"command": ambiguous}, worktree=WT), ambiguous)
        hint = cp._tool_hint({"path": str(WT / "a.py"), "view_range": [544, -1]}, worktree=WT)
        self.assertIn(r"wt:\a.py", hint)
        self.assertIn('"view_range":[544,-1]', hint)
        self.assertEqual(json.loads(cp._tool_hint({"unknown": "value", "count": 2})),
                         {"unknown": "value", "count": 2})
        self.assertEqual(cp._tool_hint("x" * 800), "x" * 800)
        with patch.object(Path, "resolve", side_effect=AssertionError("paths are lexical")), \
                patch.object(Path, "stat", side_effect=AssertionError("paths are lexical")):
            self.assertEqual(cp._display_path(str(WT / "not-present.py"), worktree=WT), r"wt:\not-present.py")

    def test_controls_are_visible_not_executed(self):
        raw = "a\r\nb\rc\nd\te\x1bf\x00g\x7f"
        want = r"a\nb\nc\nd\te\x1bf\x00g\x7f"
        self.assertEqual(cp._tool_hint(raw).lower(), want.lower())
        for line in (event("assistant.message", {"content": raw}), raw,
                     event("tool.execution_start", {"toolName": "custom", "arguments": raw})):
            output = echo(line)
            self.assertIn(want.lower(), output.lower())
            self.assertNotRegex(output, r"[\x00-\x09\x0b-\x1f\x7f]")

    def test_examples_widths_redirection_and_omission_references(self):
        command = ("Get-Content 'D:\\tmp\\1796807443611-copilot-tool-output-28956-"
                   "2d79f136-6d8f-46bc-8901-76b52661dcbe.txt' -Tail 8")
        line = event("tool.execution_start", {"toolName": "powershell", "arguments": {"command": command}})
        output = echo(line, width=40, tty=True)
        self.assertTrue(all(len(row) <= 40 for row in output.splitlines()))
        # This real command fits the four-row budget without dropping its quoted tail.
        self.assertIn(command, joined(output))
        self.assertNotIn("[factory display abbreviated]", output)
        command = "Get-Content '" + "x" * (500 - len("Get-Content '' -Tail 8")) + "' -Tail 8"
        self.assertEqual(len(command), 500)
        for width in (1, 8, 19, 20, 40, 80):
            line = event("tool.execution_start", {"toolName": "powershell", "arguments": {"command": command}})
            output = echo(line, width=width, tty=True)
            rows = output.splitlines()
            self.assertTrue(all(len(row) <= width for row in rows), (width, rows))
            expected_rows, abbreviated = layout_model("> powershell: " + command, "    ", width)
            self.assertEqual(rows[:len(expected_rows)], expected_rows)
            if not abbreviated:
                self.assertEqual(rows, expected_rows)
            flat = joined(output)
            if width < 20:
                # Whitespace stripping is not a lossless inverse at width 1; the pure helper checks that case.
                self.assertNotIn("[factorydisplayabbreviated]", flat.replace(" ", ""))
                self.assertIn("Get-Content".replace(" ", ""), flat.replace(" ", ""))
            else:
                self.assertIn("[factory display abbreviated]", flat)
                self.assertIn(str(LOG), flat)
                preview = flat.split("[factory display abbreviated]")[0]
                self.assertIn("Get-Content", preview)
                self.assertIn("...", preview)
                self.assertIn("' -Tail 8", preview)
                self.assertNotIn(command, preview)
            redirected = echo(line, width=width, tty=False)
            self.assertIn(command, redirected)
            self.assertNotIn("[factory display abbreviated]", redirected)
            self.assertEqual(len(redirected.splitlines()), 1)
        for line in (event("assistant.message", {"content": "m" * 600}),
                     "plain-" + "p" * 600,
                     event("tool.execution_start", {"toolName": "t" * 300, "arguments": {"skill": "s"}})):
            self.assertTrue(all(len(row) <= 20 for row in echo(line, width=20, tty=True).splitlines()))
        with patch.object(cp.shutil, "get_terminal_size", side_effect=OSError("no console")):
            output = echo(event("assistant.message", {"content": "x" * 1000}), width=None, tty=True)
        self.assertTrue(all(len(row) <= 80 for row in output.splitlines()))
        self.assertIn("[factory display abbreviated]", joined(output))
        self.assertEqual(echo(event("tool.execution_start", {"toolName": "skill",
                                                            "arguments": {"skill": "design-doc"}})).strip(),
                         "> skill: design-doc")

    def test_patch_summary_is_explicit_and_links_received_log(self):
        patch_text = "*** Begin Patch\n*** Update File: docs/a.md\n@@\n-old\n+new\n*** End Patch"
        output = echo(event("tool.execution_start", {"toolName": "apply_patch", "arguments": patch_text}))
        self.assertIn("docs/a.md", output)
        self.assertIn("argument summary", output.lower())
        self.assertIn(str(LOG), output)
        direct = Output()
        with redirect_stdout(direct):
            cp._echo_event(event("assistant.message", {"content": "x" * 1000}), width=40, is_tty=True)
        self.assertIn("unavailable", joined(direct.getvalue()).lower())

    def test_upstream_markers_are_standalone_deduplicated_and_not_recovered(self):
        for field in ("content", "detailedContent"):
            for marker in (VIEW_NOTICE, TEMP_NOTICE):
                result = {field: "ordinary-body-sentinel\n" + marker,
                          "detailedContent" if field == "content" else "content": marker}
                line = event("tool.execution_complete", {"toolCallId": "call-42", "result": result})
                with patch.object(Path, "open", side_effect=AssertionError("must not open upstream files")):
                    output = echo(line)
                self.assertEqual(output.count("[tool output truncated upstream]"), 1)
                for text in ("call-42", marker, str(LOG), "received"):
                    self.assertIn(text, output)
                self.assertNotIn("ordinary-body-sentinel", output)
                self.assertNotIn("full output saved", output.lower())
                narrow = echo(line, width=20, tty=True)
                self.assertTrue(all(len(row) <= 20 for row in narrow.splitlines()))
                self.assertIn(str(LOG), joined(narrow))
        for text in ("ordinary response", "The output was truncated earlier.",
                     'notice = "[Output truncated. not a notice]"',
                     "prefix [Truncated ...] suffix", "[Unknown truncated notice]"):
            self.assertEqual(echo(event("tool.execution_complete",
                                        {"toolCallId": "call-42", "result": {"content": text}})), "")
        self.assertEqual(echo(event("tool.shell_output", {"content": "hidden shell output"})), "")
        long_start = event("tool.execution_start", {"toolName": "shell", "arguments": {"command": "x" * 600}})
        complete = event("tool.execution_complete", {"toolCallId": "same-call",
                                                     "result": {"content": VIEW_NOTICE}})
        combined = joined(echo(long_start, width=40, tty=True) + echo(complete, width=40, tty=True))
        self.assertIn("[factory display abbreviated]", combined)
        self.assertIn("[tool output truncated upstream]", combined)


def stream_fixture():
    return [
        event("session.start", {"sessionId": "fixture-session"}),
        event("session.skills_loaded", {"skills": [{"name": "design-doc"}]}),
        event("tool.execution_start", {"toolName": "view", "arguments": {
            "path": str(WT / ("long folder " * 30) / "copilot.py"), "view_range": [1, -1]}}),
        event("tool.execution_start", {"toolName": "powershell", "arguments": {
            "command": f"Get-Content '{WT}\\space name\\copilot.py' " + "x" * 900 + " -Tail 8"}}),
        event("tool.execution_start", {"toolName": "skill", "arguments": {"skill": "design-doc"}}),
        event("skill.invoked", {"name": "design-doc", "source": "project"}, id="skill-1"),
        '{"type":"assistant.tool_call_delta","data":{"content":"excluded-only"}}\n',
        event("tool.execution_complete", {"toolCallId": "view-1", "result": {
            "content": "body " * 2000 + "\n" + VIEW_NOTICE,
            "detailedContent": "details " * 2000 + "\n" + TEMP_NOTICE}}),
        event("tool.shell_output", {"toolCallId": "shell-1", "content": "received chunk \u03bb\r\n\t" * 500}),
        event("unknown.future", {"preserved": True}),
        event("assistant.message", {"content": "fixture complete", "phase": "final_answer"}),
        event("result", exitCode=0, sessionId="fixture-session"),
    ]


class PumpTest(unittest.TestCase):
    def replay(self, tmp, *, echo_on, tty=False, width=80, fail=False, context=False):
        cfg = load_config(None, {"home": str(tmp), "copilot": {"echo": echo_on}})
        runner = cp.CopilotRunner(cfg, tmp)
        log_dir = tmp / ("agent logs " + "a" * 50) / ("b" * 50)
        name_length = max(1, 235 - len(str(log_dir)) - len("\\.jsonl"))
        log_path = log_dir / ("c" * name_length + ".jsonl")
        lines = stream_fixture()
        expected = "".join(line for line in lines if "assistant.tool_call_delta" not in line)
        source = tmp / "received-input.jsonl"
        source.write_text("".join(lines), encoding="utf-8")
        code = ("import sys; from pathlib import Path; sys.stdout.reconfigure(encoding='utf-8'); "
                "sys.stdout.write(Path(sys.argv[1]).read_text(encoding='utf-8'))")
        argv = [sys.executable, "-c", code, str(source)]
        out = Output(tty)
        kwargs = {"worktree": WT, "run_dir": RUN} if context else {}
        real_popen = subprocess.Popen
        real_echo = cp._echo_event
        observed_saved = []

        def renderer(line, **values):
            # The current event must already be flushed before any rendering side effect.
            observed_saved.append(log_path.read_text(encoding="utf-8"))
            self.assertTrue(observed_saved[-1].endswith(line))
            if fail:
                raise ValueError("fixture-render-failure")
            return real_echo(line, **values)

        with redirect_stdout(out), patch.object(runner, "build_argv", return_value=argv), \
                patch.object(cp.subprocess, "Popen", wraps=real_popen) as popen, \
                patch.object(cp.shutil, "get_terminal_size", return_value=os.terminal_size((width, 25))), \
                patch.object(cp, "_echo_event", side_effect=renderer) as render:
            result = runner.run("fixture prompt", cwd=tmp, log_path=log_path, timeout_min=0.1, **kwargs)
        self.assertEqual(log_path.read_text(encoding="utf-8"), expected)
        info = cp.parse_events(expected.splitlines())
        self.assertEqual((result.exit_code, result.final_message, result.tools_used,
                          result.skills_invoked, result.skills_loaded),
                         (info["exit_code"], info["final"], info["tools"],
                          info["skills_invoked"], info["skills_loaded"]))
        self.assertEqual(result.skill_names, ["design-doc"])
        self.assertTrue(result.ok)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.log_path, log_path)
        self.assertIsNone(result.usage)
        self.assertEqual(popen.call_args.args[0], argv)
        self.assertEqual(popen.call_args.kwargs["cwd"], str(tmp))
        if fail:
            self.assertEqual(render.call_count, 1)
            self.assertIn("echo disabled", out.getvalue())
            self.assertIn("fixture-render-failure", out.getvalue())
        elif echo_on:
            self.assertEqual(render.call_count, len(lines) - 1)
        else:
            render.assert_not_called()
        return out.getvalue(), log_path

    def test_received_stream_guard_across_echo_modes_and_failure(self):
        with tempfile.TemporaryDirectory(prefix="sf-console-") as directory:
            for echo_on, tty, width, fail in ((False, False, 80, False), (True, False, 80, False),
                                              (True, True, 8, False), (True, True, 40, False),
                                              (True, False, 80, True)):
                with self.subTest(echo=echo_on, tty=tty, width=width, fail=fail):
                    self.replay(Path(directory), echo_on=echo_on, tty=tty, width=width, fail=fail)

    def test_startup_references_and_explicit_context(self):
        with tempfile.TemporaryDirectory(prefix="sf-console-") as directory:
            tmp = Path(directory)
            output, path = self.replay(tmp, echo_on=True, tty=True, width=40, context=True)
            self.assertGreater(len(str(path)), 220)
            flat = joined(output)
            for text in (str(path), str(WT), str(RUN), "wt:", "run:"):
                self.assertIn(text, flat)
            # Existing timestamped lifecycle diagnostics are not preview/reference lines.
            preview_lines = [row for row in output.splitlines() if not row.startswith("[factory ")]
            self.assertTrue(all(len(row) <= 40 for row in preview_lines))
            output, path = self.replay(tmp, echo_on=True)
            self.assertIn(str(tmp), output)  # legacy caller defaults its worktree display root to cwd
            self.assertIn(str(path), output)
            output, _ = self.replay(tmp, echo_on=False)
            self.assertNotIn("wt:", output)
            self.assertNotIn("received-event", output.lower())


class ForwardingTest(unittest.TestCase):
    def test_factory_passes_roots_independently_of_phase_cwd(self):
        result = cp.AgentResult("session", 0, "done", LOG)
        factory = SimpleNamespace(
            run_dir=RUN, worktree=WT, home=Path(r"E:\factory home"), run_id="example",
            runner=SimpleNamespace(run=Mock(return_value=result)),
            ledger=SimpleNamespace(record_agent_result=Mock()), state={"attempts": []},
            cfg={"phases": {"verify": {}}}, save=Mock(), progress_label=Mock(return_value="revision=0 replan=0"))
        vault = Path(r"E:\elsewhere\vault")
        self.assertIs(Factory.call(factory, "verify", "r0p0i0", "prompt", cwd=vault), result)
        kwargs = factory.runner.run.call_args.kwargs
        self.assertEqual(kwargs["cwd"], vault)
        self.assertEqual(kwargs["worktree"], WT)
        self.assertEqual(kwargs["run_dir"], RUN)
        self.assertEqual(kwargs["log_path"], RUN / "logs" / "01-verify-r0p0i0.jsonl")


if __name__ == "__main__":
    unittest.main()
