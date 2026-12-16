"""Session forking (design -> code), targeted session reuse, and strict verifier isolation.

Covers the proved session-lineage kernel (Python mirror + Lean differential grid), the Copilot CLI session I/O
(`--resume`, local `fork_session`, per-invocation usage deltas), and end-to-end pipeline lineage with a
session-emulating fake CLI (tests/fake_copilot_sessions.py).
"""
from __future__ import annotations

import hashlib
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

from factory import control
from factory.config import load_config
from factory.vcs import Git

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "verification" / "spec" / "Factory.lean"
FAKE_SESSIONS = Path(__file__).resolve().parent / "fake_copilot_sessions.py"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_copilot_sessions import manifest  # noqa: E402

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

    def test_session_start_is_empty_lineage(self) -> None:
        s = control.session_start()
        self.assertEqual((s["has_design"], s["design_rev"], s["has_code"], s["code_parent_rev"]), (False, 0, False, 0))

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
print(json.dumps({"type": "result", "sessionId": sid, "exitCode": 0,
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


def _setup_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    g = Git(repo)
    g._run("init")
    g._run("config", "user.email", "t@example.com")
    g._run("config", "user.name", "Test")
    (repo / "app.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    (repo / "test_existing.py").write_text("assert 1 + 1 == 2\n", encoding="utf-8")
    g._run("add", ".")
    g._run("commit", "-m", "init")
    return repo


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


if __name__ == "__main__":
    unittest.main()
