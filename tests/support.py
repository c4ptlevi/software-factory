"""Shared helpers: hermetic factory home / Copilot home / fake CLIs per test, scratch kept for inspection."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory import config  # noqa: E402
from factory import proofkit as pk  # noqa: E402
from factory.intake import from_text  # noqa: E402
from factory.orchestrator import Factory  # noqa: E402

config.apply_env(config.load_config())
LEAN = pk.find_tool("lean")
FAKE_COPILOT = TESTS / "fake_copilot.py"
FAKE_GH = TESTS / "fake_gh.py"
# Scratch is kept after the run (inspect artifacts there); each test wipes only its own folder when it starts.
SCRATCH = Path(os.environ.get("SF_TEST_TMP") or (r"D:\tmp\sf-tests" if os.name == "nt" and Path("D:/").exists()
                                                 else os.path.join(tempfile.gettempdir(), "sf-tests")))
TASK = "Add clamp(lo, hi, x) to mathx.py\n\nReturn x limited to the closed range [lo, hi]."

needs_lean = unittest.skipUnless(LEAN, "Lean 4 not found (set ELAN_HOME or put lean on PATH)")


def _force_remove(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def rmtree(path: Path) -> None:
    if path.exists():
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_force_remove)
        else:
            shutil.rmtree(path, onerror=_force_remove)


def git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@localhost", *args], cwd=str(cwd),
                         capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {res.stderr}")
    return res.stdout.strip()


class FactoryCase(unittest.TestCase):
    """Each test gets: a target repo with one commit, a factory home, a Copilot home, fake copilot + gh state."""

    def setUp(self) -> None:
        self.tmp = SCRATCH / f"{type(self).__name__}.{self._testMethodName}"
        rmtree(self.tmp)
        self.tmp.mkdir(parents=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "mathx.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.repo / "README.md").write_text("# mathx\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "initial")
        self.home = self.tmp / "home"
        self.copilot_home = self.tmp / "copilot-home"
        self.scenario_path = self.tmp / "scenario.json"
        self.gh_state = self.tmp / "gh-state.json"
        self.fake_state = self.tmp / "fake-copilot"
        env = {"COPILOT_HOME": str(self.copilot_home), "FAKE_COPILOT_STATE": str(self.fake_state),
               "FAKE_COPILOT_SCENARIO": str(self.scenario_path), "FAKE_GH_STATE": str(self.gh_state),
               "FAKE_COPILOT_SESSIONS": str(self.copilot_home / "session-state")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("FACTORY_HOME", "COPILOT_SKILLS_DIRS", "FACTORY_CONFIG", "FACTORY_RUN_ID"):
            os.environ.pop(key, None)
        self.scenario()

    def scenario(self, **values) -> None:
        self.scenario_path.write_text(json.dumps(values), encoding="utf-8")

    def cfg(self, **overrides) -> dict:
        base = {"home": str(self.home),
                "copilot": {"command": [sys.executable, str(FAKE_COPILOT)], "echo": False, "phase_timeout_min": 5},
                "github": {"command": [sys.executable, str(FAKE_GH)]},
                "watch": {"interval_sec": 0},
                "lean": {"timeout_sec": 300}}
        return config.load_config(None, config.deep_merge(base, overrides))

    def factory(self, *, publish: bool = False, watch: bool = False, **overrides) -> Factory:
        cfg = self.cfg(**overrides)
        home = config.factory_home(cfg)
        f = Factory.create(cfg, home, from_text(TASK), self.repo, publish=publish, watch=watch)
        self.addCleanup(f.close)
        return f

    def calls(self) -> list[dict]:
        path = self.fake_state / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def gh(self) -> dict:
        return json.loads(self.gh_state.read_text(encoding="utf-8")) if self.gh_state.exists() else {}

    def set_gh(self, data: dict) -> None:
        self.gh_state.write_text(json.dumps(data, indent=2), encoding="utf-8")
