"""Session forking (design -> code), targeted session reuse, and strict verifier isolation.

Covers the proved session-lineage kernel (Python mirror + Lean differential grid), the Copilot CLI session I/O
(`--resume`, local `fork_session`, per-invocation usage deltas), and end-to-end pipeline lineage with a
session-emulating fake CLI (tests/fake_copilot_sessions.py).
"""
from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from factory import control, metrics
from factory.config import load_config
from factory.copilot import AgentResult, _parse_event
from factory.vcs import Task

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "verification" / "spec" / "Factory.lean"
FAKE_SESSIONS = Path(__file__).resolve().parent / "fake_copilot_sessions.py"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_copilot_sessions import manifest  # noqa: E402
from test_pipeline import _setup_repo  # noqa: E402

STAGES = ("design", "acceptance", "code", "review", "compact-pr", "learn", "respond")
ISOLATED = ("acceptance", "review", "compact-pr", "learn", "respond")
ACTIONS = ("fresh", "resume_design", "fork_design", "resume_code")
KEYS = ("has_design", "design_id", "design_rev", "has_code", "code_id", "code_parent_rev")


def _sess(hd=False, did="", drev=0, hc=False, cid="", cpr=0) -> dict:
    return {**control.session_start(), "has_design": hd, "design_id": did, "design_rev": drev,
            "has_code": hc, "code_id": cid, "code_parent_rev": cpr}


def _six(s: dict) -> tuple:
    return tuple(s[k] for k in KEYS)


def _inv(s: dict) -> bool:
    return not s["has_code"] or (s["code_id"] != s["design_id"] and s["code_parent_rev"] <= s["design_rev"])


def _grid():
    for hd in (False, True):
        for drev in range(3):
            for hc in (False, True):
                for cpr in range(3):
                    yield hd, drev, hc, cpr


def _shim(bin_dir: Path, script: Path) -> str:
    if os.name == "nt":
        shim = bin_dir / f"{script.stem}.cmd"
        shim.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        return str(shim)
    shim = bin_dir / script.stem
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return str(shim)


class SessionKernelTest(unittest.TestCase):
    """Python mirror of resolveSession / recordSession / fallback in Factory.lean."""

    def test_verifiers_and_disabled_always_fresh(self) -> None:
        for hd, drev, hc, cpr in _grid():
            s = _sess(hd, "D", drev, hc, "C", cpr)
            for st in STAGES:
                self.assertEqual(control.resolve_session(False, st, s), "fresh", (st, s))
            for st in ISOLATED:
                self.assertEqual(control.resolve_session(True, st, s), "fresh", (st, s))

    def test_design_and_code_resolution(self) -> None:
        for hd, drev, hc, cpr in _grid():
            s = _sess(hd, "D", drev, hc, "C", cpr)
            self.assertEqual(control.resolve_session(True, "design", s), "resume_design" if hd else "fresh")
            code = control.resolve_session(True, "code", s)
            self.assertNotEqual(code, "resume_design")
            want = "resume_code" if hc and cpr == drev else ("fork_design" if hd else "fresh")
            self.assertEqual(code, want, s)

    def test_record_session_lineage_updates(self) -> None:
        s = _sess(True, "D", 1, True, "C1", 1)
        d_resume = control.record_session("design", "resume_design", True, "D", s)
        self.assertEqual(_six(d_resume), (True, "D", 2, True, "C1", 1))
        d_fresh = control.record_session("design", "fresh", True, "D2", _sess())
        self.assertEqual(_six(d_fresh), (True, "D2", 1, False, "", 0))
        self.assertEqual(_six(control.record_session("design", "resume_design", False, "", s)), _six(s))
        c_fork = control.record_session("code", "fork_design", True, "C2", d_resume)
        self.assertEqual(_six(c_fork), (True, "D", 2, True, "C2", 2))
        self.assertEqual(_six(control.record_session("code", "resume_code", True, "C1", s)), _six(s))
        for a in ("resume_code", "fork_design"):
            failed = control.record_session("code", a, False, "", s)
            self.assertEqual(_six(failed), (True, "D", 1, False, "C1", 1), a)
        for st in ISOLATED:
            for a in ACTIONS:
                for ok in (False, True):
                    self.assertEqual(_six(control.record_session(st, a, ok, "X", s)), _six(s), (st, a, ok))

    def test_fallback_is_bounded_and_never_resumes_design(self) -> None:
        for hd in (False, True):
            s = _sess(hd, "D", 1, True, "C", 1)
            self.assertEqual(control.session_fallback(s, "resume_code"), "fork_design" if hd else "fresh")
            for a in ("fresh", "resume_design", "fork_design"):
                self.assertEqual(control.session_fallback(s, a), "fresh")

    def test_end_to_end_trace_and_random_walk_invariants(self) -> None:
        trace = [("design", "D"), ("acceptance", "A"), ("code", "C1"), ("review", "R"), ("code", "X1"),
                 ("design", "Y"), ("acceptance", "A2"), ("code", "C2")]
        s, actions = control.session_start(), []
        for st, nid in trace:
            a = control.resolve_session(True, st, s)
            actions.append(a)
            s = control.record_session(st, a, True, nid, s)
            self.assertTrue(_inv(s), (st, s))
        self.assertEqual(actions, ["fresh", "fresh", "fork_design", "fresh", "resume_code",
                                   "resume_design", "fresh", "fork_design"])
        self.assertEqual(_six(s), (True, "D", 2, True, "C2", 2))
        rng = random.Random(1337)
        for _ in range(300):
            s = control.session_start()
            for _ in range(25):
                st = rng.choice(STAGES)
                a = control.resolve_session(True, st, s)
                if rng.random() < 0.3 and a != "fresh":
                    s2 = control.record_session(st, a, False, "", s)
                    a = control.session_fallback(s2, a)
                    s = s2
                nid = str(uuid.uuid4())
                prev = s
                s = control.record_session(st, a, rng.random() < 0.8, nid, s)
                self.assertTrue(_inv(s))
                if st != "design":
                    self.assertEqual(_six(s)[:3], _six(prev)[:3])


class LeanSessionGridTest(unittest.TestCase):
    """Factory.lean proves the session kernel and its grid agrees 100% with factory/control.py."""

    REQUIRED = ("isolated_stages_always_fresh", "disabled_always_fresh", "code_never_resumes_design",
                "design_intact_outside_design", "inv_record", "code_reuses_fork_within_design_rev",
                "replan_reuses_original_design", "code_reforks_after_design_replan", "failed_fork_preserves_design",
                "end_to_end_trace")

    def test_lean_session_theorems_and_differential_grid(self) -> None:
        text = SPEC.read_bytes()
        self.assertNotIn(b"\r", text, "Factory.lean must be LF-only")
        src = text.decode("utf-8")
        for name in self.REQUIRED:
            self.assertRegex(src, rf"(?m)^theorem {name}\b", name)
        self.assertNotIn("sorry", src)
        self.assertNotRegex(src, r"(?m)^\s*axiom\b")
        lean = shutil.which("lean") or (str(Path(os.environ["ELAN_HOME"]) / "bin" / "lean")
                                        if os.environ.get("ELAN_HOME") else None)
        if not lean:
            self.skipTest("lean not available")
        out = subprocess.run([lean, "--run", str(SPEC)], capture_output=True, text=True, timeout=300)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:] + out.stdout[-2000:])
        lines = [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
        self.assertFalse([ln for ln in lines if "warning" in ln.lower() or "sorry" in ln.lower()])
        b = lambda t: t == "true"
        counts = {"session-resolve": 0, "session-record": 0, "session-fallback": 0}
        for line in lines:
            if not line.startswith("session-"):
                continue
            lhs, rhs = line.split(" -> ")
            t = lhs.split()
            if t[0] == "session-resolve":
                s = _sess(b(t[3]), "0", int(t[4]), b(t[5]), "1", int(t[6]))
                self.assertIn(t[2], STAGES)
                self.assertEqual(control.resolve_session(b(t[1]), t[2], s), rhs, line)
            elif t[0] == "session-record":
                self.assertIn(t[1], STAGES)
                self.assertIn(t[2], ACTIONS)
                s = _sess(b(t[5]), t[6], int(t[7]), b(t[8]), t[9], int(t[10]))
                r = control.record_session(t[1], t[2], b(t[3]), t[4], s)
                got = (f"{str(r['has_design']).lower()} {r['design_id']} {r['design_rev']} "
                       f"{str(r['has_code']).lower()} {r['code_id']} {r['code_parent_rev']}")
                self.assertEqual(got, rhs, line)
            elif t[0] == "session-fallback":
                self.assertEqual(control.session_fallback(_sess(b(t[2]), "0", 0, True, "1", 0), t[1]), rhs, line)
            else:
                self.fail(f"unknown grid line {line}")
            counts[t[0]] += 1
        self.assertEqual(counts, {"session-resolve": 504, "session-record": 24192, "session-fallback": 8})


_USAGE_FAKE = r'''
import json, os, sys, uuid
from datetime import datetime, timezone
argv = sys.argv[1:]
sys.stdin.read()
sid = argv[argv.index("--resume") + 1]
with open(os.environ["FAKE_ARGV_LOG"], "w", encoding="utf-8") as fh:
    json.dump(argv, fh)
ev = os.path.join(os.environ["COPILOT_HOME"], "session-state", sid, "events.jsonl")
cum = {"totalNanoAiu": 6000000000, "totalPremiumRequests": 2,
       "modelMetrics": {"m": {"usage": {"inputTokens": 37000, "outputTokens": 1000, "cacheReadTokens": 26000}}}}
ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
with open(ev, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"type": "session.shutdown", "id": str(uuid.uuid4()), "timestamp": ts, "data": cum}) + "\n")
print(json.dumps({"type": "tool.execution_start", "data": {"toolName": "edit"}}))
print(json.dumps({"type": "assistant.message", "data": {"content": "code turn", "outputTokens": 600}}))
# No sessionId/session.start: run_agent must seed the resumed id to bill the delta
print(json.dumps({"type": "result", "exitCode": 0,
                  "usage": {"premiumRequests": 2, "totalNanoAiu": 6000000000, "inputTokens": 37000,
                            "outputTokens": 1000, "cacheReadTokens": 26000}}))
'''


def _make_session(chome: Path, sid: str) -> Path:
    sdir = chome / "session-state" / sid
    (sdir / "checkpoints").mkdir(parents=True)
    (sdir / "files").mkdir()
    (sdir / "workspace.yaml").write_text(
        f"id: {sid}\ncwd: E:\\work\\repo\nsummary: Design the add fix\nsummary_count: 2\n"
        "mc_task_id: task-123\nmc_session_id: remote-456\nmc_last_event_id: evt-789\n"
        "created_at: 2026-12-16T10:00:00.000Z\nupdated_at: 2026-12-16T10:05:00.000Z\n", encoding="utf-8")
    events = [
        {"type": "session.start", "id": "e1", "timestamp": "2026-12-16T10:00:00.000Z", "parentId": None,
         "data": {"sessionId": sid, "version": 1, "producer": "copilot-agent", "copilotVersion": "1.0.128"}},
        {"type": "user.message", "id": "e2", "timestamp": "2026-12-16T10:00:01.000Z", "parentId": "e1",
         "data": {"content": f"mentions {sid} literally"}},
        {"type": "session.shutdown", "id": "e3", "timestamp": "2026-12-16T10:05:00.000Z", "parentId": "e2",
         "data": {"totalNanoAiu": 2000000000, "totalPremiumRequests": 1,
                  "modelMetrics": {"m": {"usage": {"inputTokens": 12000, "outputTokens": 400, "cacheReadTokens": 8000}}}}},
    ]
    (sdir / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    (sdir / "checkpoints" / "index.md").write_text("# Checkpoints\n1. design\n", encoding="utf-8")
    (sdir / "files" / "notes.txt").write_text("arch notes\n", encoding="utf-8")
    (sdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
    (sdir / "session.db").write_bytes(bytes(range(256)) * 4)
    (sdir / "inuse.4242.lock").write_text("4242", encoding="utf-8")
    (sdir / ".workspace-fork.lock").write_text("", encoding="utf-8")
    return sdir


class CopilotSessionIOTest(unittest.TestCase):
    def test_build_command_resume_flag_only_when_supplied(self) -> None:
        from factory.copilot import build_command
        cfg = load_config(overrides={"copilot": {"command": "copilot-not-installed"}})
        n_deny = len(cfg["copilot"]["deny_tools"])
        cmd = build_command(cfg, agent="factory-coder", model="m-x", resume_session="abc-123")
        self.assertEqual(cmd.count("--resume"), 1)
        self.assertEqual(cmd[cmd.index("--resume") + 1], "abc-123")
        self.assertEqual(cmd[cmd.index("--agent") + 1], "factory-coder")
        self.assertEqual(cmd[cmd.index("--model") + 1], "m-x")
        self.assertEqual(cmd.count("--deny-tool"), n_deny)
        for kw in ({}, {"resume_session": None}):
            plain = build_command(cfg, agent="factory-coder", model="m-x", **kw)
            self.assertNotIn("--resume", plain)
            self.assertEqual(plain.count("--deny-tool"), n_deny)

    def test_fork_session_clones_rewrites_and_leaves_source_intact(self) -> None:
        from factory.copilot import fork_session
        with tempfile.TemporaryDirectory() as tmp:
            chome = Path(tmp) / "chome"
            src = str(uuid.uuid4())
            sdir = _make_session(chome, src)
            before = manifest(sdir)
            new = fork_session(src, copilot_home=chome)
            self.assertIsInstance(new, str)
            self.assertNotEqual(new, src)
            self.assertEqual(uuid.UUID(new).version, 4)
            self.assertEqual(manifest(sdir), before, "source session must stay byte-identical")
            self.assertEqual(sorted(p.name for p in (chome / "session-state").iterdir()), sorted([src, new]))
            ddir = chome / "session-state" / new
            names = {p.relative_to(ddir).as_posix() for p in ddir.rglob("*") if p.is_file()}
            self.assertEqual(names, {"workspace.yaml", "events.jsonl", "checkpoints/index.md", "files/notes.txt",
                                     "plan.md", "session.db"})
            for rel in ("checkpoints/index.md", "files/notes.txt", "plan.md", "session.db"):
                self.assertEqual((ddir / rel).read_bytes(), (sdir / rel).read_bytes(), rel)
            ws = (ddir / "workspace.yaml").read_text(encoding="utf-8").splitlines()
            self.assertIn(f"id: {new}", ws)
            self.assertNotIn(f"id: {src}", ws)
            self.assertFalse([ln for ln in ws if ln.startswith("mc_")])
            for keep in ("cwd: E:\\work\\repo", "summary: Design the add fix", "summary_count: 2",
                         "created_at: 2026-12-16T10:00:00.000Z"):
                self.assertIn(keep, ws)
            s_lines = (sdir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            d_lines = (ddir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(d_lines), len(s_lines))
            start = json.loads(d_lines[0])
            self.assertEqual(start["type"], "session.start")
            self.assertEqual(start["data"]["sessionId"], new)
            self.assertEqual(start["data"]["copilotVersion"], "1.0.128")
            self.assertEqual(d_lines[1:], s_lines[1:], "only session.start may be rewritten")

    def test_fork_session_rejects_missing_and_malicious_ids(self) -> None:
        from factory.copilot import fork_session
        with tempfile.TemporaryDirectory() as tmp:
            chome = Path(tmp) / "chome"
            src = str(uuid.uuid4())
            _make_session(chome, src)
            (Path(tmp) / "outside").mkdir()
            (Path(tmp) / "outside" / "events.jsonl").write_text("{}\n", encoding="utf-8")
            snapshot = sorted(p.as_posix() for p in Path(tmp).rglob("*"))
            for bad in ("does-not-exist", "", "..", ".", "../outside", "..\\outside", "a/b", "a\\b",
                        f"{src}/..", "C:outside", "/etc", "x" * 200):
                self.assertIsNone(fork_session(bad, copilot_home=chome), repr(bad))
            self.assertEqual(sorted(p.as_posix() for p in Path(tmp).rglob("*")), snapshot)
            self.assertIsNone(fork_session(src, copilot_home=Path(tmp) / "no-home"))

    def test_resumed_fork_bills_only_the_new_turn(self) -> None:
        from factory.copilot import fork_session, run_agent
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chome = root / "chome"
            d = str(uuid.uuid4())
            ddir = _make_session(chome, d)
            c1 = fork_session(d, copilot_home=chome)
            self.assertTrue(c1)
            d_before = manifest(ddir)
            script = root / "usage_fake.py"
            script.write_text(_USAGE_FAKE, encoding="utf-8")
            argv_log = root / "argv.json"
            work = root / "work"
            work.mkdir()
            cfg = load_config(overrides={
                "copilot": {"command": _shim(root, script), "echo": False, "infra_retries": 0},
                "env": {"COPILOT_HOME": str(chome), "FAKE_ARGV_LOG": str(argv_log)},
            })
            res = run_agent("# Stage: code\nfix it\n", cfg, work, agent="factory-coder", timeout_sec=60,
                            events_path=root / "ev.jsonl", resume_session=c1)
            self.assertTrue(res.ok, res.stderr)
            argv = json.loads(argv_log.read_text(encoding="utf-8"))
            self.assertEqual(argv[argv.index("--resume") + 1], c1)
            t = res.telemetry
            self.assertEqual(t.get("session_id"), c1)
            self.assertAlmostEqual(float(t["ai_credits"]), 4.0, places=3)
            self.assertEqual(int(t["input_tokens"]), 25_000)
            self.assertEqual(int(t["output_tokens"]), 600)
            self.assertEqual(int(t["cache_read_tokens"]), 18_000)
            self.assertEqual(manifest(ddir), d_before)


class FreshSessionsFlagTest(unittest.TestCase):
    def test_factory_json_declares_session_policy(self) -> None:
        cfg = load_config()
        self.assertIs(cfg["sessions"]["enabled"], True)
        self.assertEqual(cfg["stages"]["design"]["session"], "reuse")
        self.assertEqual(cfg["stages"]["code"]["session"], "fork:design")

    def _main(self, argv: list[str]) -> None:
        import contextlib
        import io
        from factory import cli
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                cli.main(argv)
        except SystemExit as e:
            if e.code not in (None, 0):
                self.fail(f"sf rejected argv {argv!r} (exit {e.code}); the --fresh-sessions flag must be accepted")

    def test_fresh_sessions_cli_flag_disables_reuse(self) -> None:
        stopped = {"status": "stopped", "run_id": "r", "ctl": {"verified": False}}
        with mock.patch("factory.cli.resume_run", return_value=stopped) as rr:
            self._main(["resume", "rid", "--no-push", "--no-watch", "--fresh-sessions"])
            self.assertIs(rr.call_args[0][1]["sessions"]["enabled"], False)
            self._main(["resume", "rid", "--no-push", "--no-watch"])
            self.assertIs(rr.call_args[0][1]["sessions"]["enabled"], True)
        with mock.patch("factory.cli.start_run", return_value=stopped) as sr:
            self._main(["run", "Fix add", "--no-push", "--no-watch", "--fresh-sessions"])
            self.assertIs(sr.call_args[0][1]["sessions"]["enabled"], False)


class PipelineSessionTest(unittest.TestCase):
    """End-to-end lineage through Factory with real git and a session-emulating fake Copilot CLI."""

    def _run(self, scenario: str, overrides: dict | None = None, session_mode: str = "",
             resume_from: str | None = None, drop_sessions: bool = False) -> dict:
        from factory.orchestrator import resume_run, start_run
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ):
            os.environ.pop("FACTORY_HOME", None)
            for k in [k for k in os.environ if k.startswith("GIT_CONFIG_")]:
                os.environ.pop(k)
            root = Path(tmp)
            repo = _setup_repo(root)
            chome = root / "chome"
            slog = root / "sessions.jsonl"
            cfg = load_config(overrides={
                "home": str(root / "home"),
                "copilot": {"command": _shim(root, FAKE_SESSIONS), "echo": False},
                "env": {"FAKE_SCENARIO": scenario, "FAKE_LOG": str(root / "calls.jsonl"),
                        "COPILOT_HOME": str(chome), "FAKE_SESSION_LOG": str(slog), "FAKE_SESSION_MODE": session_mode},
                **(overrides or {}),
            })
            state = start_run("Fix add(a, b) to return sum", cfg, repo_dir=repo, no_push=True, no_watch=True)
            sfile = Path(cfg["home"]) / "runs" / state["run_id"] / "state.json"
            out: dict = {"first_state": state, "saved_sessions": json.loads(sfile.read_text(encoding="utf-8")).get("sessions")}
            n_first = len(slog.read_text(encoding="utf-8").splitlines())
            if resume_from:
                if drop_sessions:
                    old = json.loads(sfile.read_text(encoding="utf-8"))
                    old.pop("sessions", None)
                    sfile.write_text(json.dumps(old), encoding="utf-8")
                state = resume_run(state["run_id"], cfg, from_stage=resume_from, no_push=True, no_watch=True)
            calls = [json.loads(ln) for ln in slog.read_text(encoding="utf-8").splitlines()]
            sroot = chome / "session-state"
            out.update(state=state, calls=calls, n_first=n_first,
                       dirs={p.name: manifest(p) for p in sroot.iterdir()} if sroot.is_dir() else {},
                       ws={p.name: (p / "workspace.yaml").read_text(encoding="utf-8") for p in sroot.iterdir()
                           if (p / "workspace.yaml").is_file()} if sroot.is_dir() else {})
            return out

    @staticmethod
    def _by(calls: list[dict], prefix: str) -> list[dict]:
        return [c for c in calls if c["head"].startswith(prefix)]

    def _assert_isolated(self, calls: list[dict]) -> None:
        for prefix in ("# Stage: acceptance", "# Stage: verify (step: review", "# Stage: compact-pr", "# Stage: learn"):
            for c in self._by(calls, prefix):
                self.assertIsNone(c["resume"], f"{prefix} must never resume a session")
                self.assertNotIn("--resume", c["argv"])

    def _assert_published(self, state: dict) -> None:
        self.assertTrue(state["ctl"]["verified"])
        self.assertEqual(state["status"], "published")

    def _fresh_ids(self, calls: list[dict]) -> set:
        return {c["sid"] for c in calls if c["resume"] is None and c["sid"]}

    def test_normal_flow_forks_code_from_design_and_keeps_verifiers_fresh(self) -> None:
        r = self._run("happy")
        st, calls = r["state"], r["calls"]
        self._assert_published(st)
        self._assert_isolated(calls)
        (design,) = self._by(calls, "# Stage: design")
        (code,) = self._by(calls, "# Stage: code")
        self.assertIsNone(design["resume"])
        d, c1 = design["sid"], code["resume"]
        self.assertTrue(c1, "code must start with --resume <forked id>")
        self.assertNotEqual(c1, d, "code must never resume the design session directly")
        self.assertNotIn(c1, self._fresh_ids(calls), "code session must be a fork, not a CLI-created session")
        self.assertEqual(code["sid"], c1)
        self.assertIn(f"id: {c1}", r["ws"][c1].splitlines())
        self.assertEqual(r["dirs"][d], design["manifest"], "design session must be byte-identical after code")
        self.assertTrue(self._by(calls, "# Stage: verify (step: review"))
        sess = st["sessions"]
        self.assertEqual((sess["has_design"], sess["design_id"], sess["design_rev"]), (True, d, 1))
        self.assertEqual((sess["has_code"], sess["code_id"], sess["code_parent_rev"]), (True, c1, 1))
        usage = st["usage"]["total"]
        self.assertAlmostEqual(usage["ai_credits"], 10.5, places=2, msg="forked code must not re-bill design usage")
        self.assertEqual(usage["input_tokens"], 67_000)
        self.assertEqual(usage["output_tokens"], 2_000)

    def test_review_feedback_loop_reuses_same_code_fork(self) -> None:
        r = self._run("review_loop")
        st, calls = r["state"], r["calls"]
        self._assert_published(st)
        self.assertEqual(st["ctl"]["review_loops"], 1)
        self._assert_isolated(calls)
        (design,) = self._by(calls, "# Stage: design")
        codes = self._by(calls, "# Stage: code")
        self.assertEqual(len(codes), 2)
        c1 = codes[0]["resume"]
        self.assertTrue(c1)
        self.assertNotEqual(c1, design["sid"])
        self.assertEqual(codes[1]["resume"], c1, "feedback loop must resume the same code fork")
        self.assertEqual(len(self._by(calls, "# Stage: verify (step: review")), 2)
        self.assertEqual(r["dirs"][design["sid"]], design["manifest"])
        self.assertEqual(len(r["dirs"]), len(self._fresh_ids(calls)) + 1, "exactly one fork for one design rev")

    def test_replan_resumes_original_design_and_reforks_code(self) -> None:
        r = self._run("review_loop", {"limits": {"max_review_loops": 0}})
        st, calls = r["state"], r["calls"]
        self._assert_published(st)
        self.assertTrue(any(h.get("effect") == "replan" for h in st["history"]))
        self._assert_isolated(calls)
        designs = self._by(calls, "# Stage: design")
        codes = self._by(calls, "# Stage: code")
        self.assertEqual((len(designs), len(codes)), (2, 2))
        d = designs[0]["sid"]
        self.assertIsNone(designs[0]["resume"])
        self.assertEqual(designs[1]["resume"], d, "replan must resume the original design session")
        c1, c2 = codes[0]["resume"], codes[1]["resume"]
        self.assertTrue(c1 and c2)
        self.assertEqual(len({d, c1, c2}), 3, "post-replan code must be a brand-new fork")
        self.assertNotIn(c2, self._fresh_ids(calls))
        self.assertEqual(r["dirs"][d], designs[1]["manifest"], "updated design session stays intact after code")
        sess = st["sessions"]
        self.assertEqual((sess["design_id"], sess["design_rev"], sess["code_id"], sess["code_parent_rev"]), (d, 2, c2, 2))

    def test_sf_resume_preserves_lineage_and_tolerates_old_state(self) -> None:
        r = self._run("happy", resume_from="code")
        saved = r["saved_sessions"]
        self.assertTrue(saved and saved["code_id"] and saved["design_id"])
        self._assert_published(r["state"])
        later = r["calls"][r["n_first"]:]
        self._assert_isolated(later)
        codes = self._by(later, "# Stage: code")
        self.assertEqual([c["resume"] for c in codes], [saved["code_id"]], "resumed run keeps the code fork")
        self.assertFalse(self._by(later, "# Stage: design"))

        old = self._run("happy", resume_from="code", drop_sessions=True)
        self._assert_published(old["state"])
        codes = self._by(old["calls"][old["n_first"]:], "# Stage: code")
        self.assertEqual(len(codes), 1)
        self.assertIsNone(codes[0]["resume"], "no lineage in an older state.json means a fresh code session")

    def test_failed_resume_or_missing_fork_source_falls_back_cleanly(self) -> None:
        r = self._run("happy", session_mode="resume_fail")
        self._assert_published(r["state"])
        codes = self._by(r["calls"], "# Stage: code")
        self.assertGreaterEqual(len(codes), 2)
        self.assertTrue(codes[0]["resume"])
        self.assertEqual(codes[0]["rc"], 1)
        self.assertIsNone(codes[-1]["resume"], "fallback runs code in a fresh session")
        self.assertEqual(codes[-1]["rc"], 0)
        self._assert_isolated(r["calls"])
        (design,) = self._by(r["calls"], "# Stage: design")
        self.assertEqual(r["dirs"][design["sid"]], design["manifest"])

        m = self._run("happy", session_mode="design_no_persist")
        self._assert_published(m["state"])
        codes = self._by(m["calls"], "# Stage: code")
        self.assertTrue(codes)
        self.assertTrue(all(c["resume"] is None for c in codes), "missing design session cannot be forked")

    def test_disabled_sessions_never_resume_or_fork(self) -> None:
        r = self._run("review_loop", {"sessions": {"enabled": False}, "limits": {"max_review_loops": 0}})
        self._assert_published(r["state"])
        self.assertTrue(r["calls"])
        self.assertTrue(all(c["resume"] is None for c in r["calls"]))
        self.assertEqual(set(r["dirs"]), self._fresh_ids(r["calls"]), "no fork directories when disabled")


class BackfillSessionReuseTest(unittest.TestCase):
    """`sf stats --backfill` never re-bills resumed/forked sessions with cumulative session-state totals."""

    def _backfill(self, shutdowns: dict, log: list, rows: dict, live: dict | None = None) -> dict:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ):
            chome = Path(tmp) / "chome"
            for sid, datas in shutdowns.items():
                ev = chome / "session-state" / sid / "events.jsonl"
                ev.parent.mkdir(parents=True)
                ev.write_text("".join(json.dumps({"type": "session.shutdown", "data": d}) + "\n" for d in datas),
                              encoding="utf-8")
            cfg = load_config(overrides={"home": str(Path(tmp) / "home"), "env": {"COPILOT_HOME": str(chome)}})
            rdir = Path(cfg["home"]) / "runs" / "r1"
            rdir.mkdir(parents=True)
            (rdir / "state.json").write_text(json.dumps({"run_id": "r1", "status": "completed", "history": [],
                                                         "sessions": {"log": log}}), encoding="utf-8")
            for name, sid in rows.items():
                (rdir / name).write_text(json.dumps({"type": "result", "sessionId": sid, "exitCode": 0}) + "\n",
                                         encoding="utf-8")
            for name, aic in (live or {}).items():
                metrics.record_session(cfg, "r1", "design", "", AgentResult(0, "", 1.0, events_path=rdir / name, telemetry={
                    "session_id": rows[name], "ai_credits": aic, "input_tokens": int(aic * 1000)}),
                    started_at="2026-01-01T00:00:00")
            metrics.backfill(cfg)
            return metrics.summary(cfg)["overall"]

    def test_backfill_does_not_rebill_resumed_or_forked_sessions(self) -> None:
        overall = self._backfill({"d1": [{"totalNanoAiu": 2_000_000_000}], "c1": [{"totalNanoAiu": 50_000_000_000}]},
                                 [{"label": "design", "action": "fresh", "events_path": "design-0.jsonl"},
                                  {"label": "code", "action": "fork_design", "events_path": "code-2.jsonl"}],
                                 {"design-0.jsonl": "d1", "code-2.jsonl": "c1"})
        self.assertEqual(overall["sessions"], 1)
        self.assertAlmostEqual(overall["ai_credits"], 2.0)

    def test_backfill_keeps_live_fresh_row_of_later_resumed_session(self) -> None:
        overall = self._backfill(
            {"d1": [{"totalNanoAiu": n * 1_000_000_000, "modelMetrics": {"m": {"usage": {"inputTokens": n * 1000}}}}
                    for n in (1, 3)]},
            [{"label": "design", "action": "fresh", "session_id": "d1", "events_path": "design-0.jsonl"},
             {"label": "design", "action": "resume_design", "session_id": "d1", "events_path": "design-5.jsonl"}],
            {"design-0.jsonl": "d1", "design-5.jsonl": "d1"}, live={"design-0.jsonl": 1.0, "design-5.jsonl": 2.0})
        self.assertEqual((overall["sessions"], overall["input_tokens"]), (2, 3000))
        self.assertAlmostEqual(overall["ai_credits"], 3.0)


class SessionEngineEdgeTest(unittest.TestCase):
    """Defensive branches of the session loop in `Factory._run_agent_spec`."""

    def _run_stage(self, label: str, sessions: dict, results: list) -> tuple[list, dict, Path]:
        from factory.orchestrator import Factory
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        root = Path(tmp.name)
        chome = root / "chome"
        for sid in ("D", "C1"):
            ev = chome / "session-state" / sid / "events.jsonl"
            ev.parent.mkdir(parents=True)
            ev.write_text(json.dumps({"type": "session.start", "data": {"sessionId": sid}}) + "\n", encoding="utf-8")
        cfg = load_config(overrides={"home": str(root / "home"), "env": {"COPILOT_HOME": str(chome)}})
        fac = Factory(cfg, _setup_repo(root), Task("t", "g", "inline"))
        fac.state["sessions"] = {**control.session_start(), **sessions}
        calls: list = []

        def _agent(_prompt, _cfg, _cwd, **kw):
            calls.append({**kw, "prompt": _prompt})
            return results[len(calls) - 1]
        with mock.patch("factory.orchestrator.run_agent", side_effect=_agent):
            fac._run_agent_spec(label, cfg["stages"][label])
        return calls, fac.state["sessions"], chome

    def test_fork_audits_current_stage_skill_decisions_without_retry(self) -> None:
        state = {}
        for cid, name, ok in (("a", "variant-and-parity-hunt", True), ("b", "empirical-experimentation", False)):
            _parse_event(json.dumps({"type": "tool.execution_start", "data": {
                "toolCallId": cid, "toolName": "skill", "arguments": {"skill": name}}}), [], False, state=state)
            _parse_event(json.dumps({"type": "tool.execution_complete", "data": {
                "toolCallId": cid, "success": ok}}), [], False, state=state)
        _parse_event(json.dumps({"type": "assistant.message", "data": {"content":
            "Skill skip: lean-proving - native parity test suffices\nSkill skip: security-review -   "}}),
            [], False, state=state)
        with mock.patch("factory.orchestrator.log") as log:
            calls, sess, _ = self._run_stage("code", {"has_design": True, "design_id": "D", "design_rev": 1},
                                              [AgentResult(0, "ok", 0.1, telemetry=state)])
        self.assertEqual(len(calls), 1)
        self.assertTrue(sess["log"][-1]["ok"])
        self.assertIn("Skill skip:", calls[0]["prompt"])
        self.assertIn("Embedded lean-proving workflow", calls[0]["prompt"])
        self.assertIn("Disciplined proving workflow", calls[0]["prompt"])
        warning = next(c.args[0] for c in log.call_args_list if "confirmed load" in c.args[0])
        self.assertIn("empirical-experimentation", warning)
        self.assertIn("security-review", warning)
        self.assertNotIn("variant-and-parity-hunt", warning)
        self.assertNotIn("lean-proving", warning)
        self.assertNotIn("design-doc", warning)

    def test_cli_reported_session_mismatch_is_recorded_as_fresh(self) -> None:
        calls, sess, _ = self._run_stage("design", {"has_design": True, "design_id": "D", "design_rev": 1},
                                         [AgentResult(0, "ok", 0.1, telemetry={"session_id": "X9"})])
        self.assertEqual(calls[0]["resume_session"], "D")
        self.assertEqual((sess["design_id"], sess["design_rev"]), ("X9", 2))
        self.assertEqual((sess["log"][-1]["action"], sess["log"][-1]["session_id"]), ("fresh", "X9"))

    def test_fresh_session_colliding_with_lineage_id_is_not_adopted(self) -> None:
        calls, sess, _ = self._run_stage("design", {"code_id": "C1"},
                                         [AgentResult(0, "ok", 0.1, telemetry={"session_id": "C1"})])
        self.assertIsNone(calls[0]["resume_session"])
        self.assertEqual((sess["has_design"], sess["design_rev"]), (False, 0))
        self.assertFalse(sess["log"][-1]["ok"])

    def test_failed_fork_launch_removes_fork_and_falls_back_fresh(self) -> None:
        calls, sess, chome = self._run_stage("code", {"has_design": True, "design_id": "D", "design_rev": 1}, [
            AgentResult(1, "", 0.1, stderr="cannot resume"),
            AgentResult(0, "ok", 0.1, telemetry={"session_id": "F2"}),
        ])
        fork = calls[0]["resume_session"]
        self.assertNotIn(fork, (None, "D", "C1"))
        self.assertFalse((chome / "session-state" / fork).exists(), "failed fork dir must be deleted")
        self.assertTrue((chome / "session-state" / "D" / "events.jsonl").is_file())
        self.assertIsNone(calls[1]["resume_session"])
        self.assertTrue(str(calls[1]["events_path"]).endswith(".1.jsonl"))
        self.assertEqual((sess["has_code"], sess["code_id"], sess["code_parent_rev"]), (True, "F2", 1))
        self.assertEqual([e["ok"] for e in sess["log"]], [False, True])


if __name__ == "__main__":
    unittest.main()
