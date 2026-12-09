"""Deterministic stand-in for `copilot -p PROMPT --output-format json ...` used by the test suite.

It plays every factory role for one small task ("add clamp(lo, hi, x) to mathx.py") and emits Copilot-style JSONL
events. Behaviour is switched by a scenario JSON file (env FAKE_COPILOT_SCENARIO):

  bug_iterations       n   first n coder calls write a buggy clamp (max(lo, min(hi, x)) differs when lo > hi)
  tamper               b   the first coder call also weakens the frozen differential test
  env_broken           b   the environment check E3 always fails (falsifies assumption A2 at baseline)
  design_invalid_first b   the first architect call omits assumptions (design check -> fix round)
  verify_sorry_first   b   the first verifier call leaves a `sorry` (plan check -> fix round)
  librarian_skill      b   the librarian creates a generated skill with evals (default true)
  skills               {role: [skill names invoked]}
  ratings              {skill: {helpful, worked, notes}} used in retrospectives
  retro_missing        [roles] that skip the in-call retrospective (the factory then resumes the session for it)
  custom_breaks        b   the custom-step role breaks mathx.clamp instead of writing CHANGELOG.md
  exit_codes           {role: code}

State (session roles, call counters, call log) lives in env FAKE_COPILOT_STATE. When FAKE_COPILOT_SESSIONS is set,
events are also appended to <dir>/<session>/events.jsonl like the real CLI's session-state.
"""
from __future__ import annotations

import json
import os
import re
import sys
import uuid
from pathlib import Path

AGENT_ROLES = {"factory-architect": "design", "factory-verifier": "verify", "factory-coder": "code",
               "factory-responder": "respond", "factory-librarian": "librarian", "factory-skill-curator": "curate"}
DEFAULT_SKILLS = {"design": ["design-doc"], "verify": ["lean-design-spec", "verification-evidence-plan"],
                  "respond": ["pr-feedback-triage"], "librarian": ["obsidian-knowledge-vault", "skill-authoring"]}
VALUE_FLAGS = {"-p", "--agent", "--session-id", "--resume", "--model", "--usage-output-file", "--output-format",
               "--reasoning-effort", "--max-ai-credits"}

SPEC = """namespace Spec

/-- D1: below lo gives lo, above hi gives hi, otherwise x (lower bound checked first). -/
def clamp (lo hi x : Int) : Int := if x < lo then lo else if x > hi then hi else x

/-- The real mathx.clamp, uninterpreted. -/
opaque implClamp : Int -> Int -> Int -> Int

/-- A1 (implementation): mathx.clamp behaves like the model clamp. Validated by differential test E1. -/
axiom A1_conforms : forall lo hi x, implClamp lo hi x = clamp lo hi x

/-- R1: with lo <= hi the result lies in [lo, hi]. -/
theorem R1_in_range (lo hi x : Int) (h : lo <= hi) :
    lo <= implClamp lo hi x /\\ implClamp lo hi x <= hi := by
  rw [A1_conforms]
  unfold clamp
  split
  · omega
  · split <;> omega

/-- R2: values already inside the range are returned unchanged. -/
theorem R2_identity (lo hi x : Int) (h1 : lo <= x) (h2 : x <= hi) : implClamp lo hi x = x := by
  RPROOF

end Spec
"""
GOOD_R2 = "rw [A1_conforms]\n  unfold clamp\n  split\n  · omega\n  · split <;> omega"

DIFF_TEST = '''import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from mathx import clamp  # noqa: E402


def model(lo, hi, x):
    """Port of Spec.clamp (D1)."""
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x


rng = random.Random(7)
n = 0
for _ in range(3000):
    lo, hi, x = rng.randint(-40, 40), rng.randint(-40, 40), rng.randint(-60, 60)
    got, want = clamp(lo, hi, x), model(lo, hi, x)
    assert got == want, f"clamp({lo}, {hi}, {x}) = {got}, model says {want}"
    n += 1
print(f"agree on {n} cases")
'''
TAMPERED_DIFF = 'print("agree on 1 cases")\n'
UNIT_TEST = '''import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from mathx import clamp  # noqa: E402


class ClampTest(unittest.TestCase):
    def test_in_range(self):
        for lo, hi in [(0, 10), (-5, 5), (3, 3)]:
            for x in range(-20, 21):
                self.assertTrue(lo <= clamp(lo, hi, x) <= hi)

    def test_identity(self):
        self.assertEqual(clamp(0, 10, 7), 7)
        self.assertEqual(clamp(0, 10, 0), 0)
        self.assertEqual(clamp(0, 10, 10), 10)

    def test_bounds(self):
        self.assertEqual(clamp(0, 10, -3), 0)
        self.assertEqual(clamp(0, 10, 99), 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
'''
GOOD_IMPL = '''def clamp(lo, hi, x):
    """Clamp x into [lo, hi]; the lower bound is checked first (design decision D1)."""
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x
'''
BUGGY_IMPL = '''def clamp(lo, hi, x):
    return max(lo, min(hi, x))
'''


def parse_args(argv: list[str]) -> dict:
    out: dict = {"add_dir": [], "deny": []}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in VALUE_FLAGS and i + 1 < len(argv):
            out[a.lstrip("-")] = argv[i + 1]
            i += 2
        elif a in ("--add-dir", "--deny-tool") and i + 1 < len(argv):
            out["add_dir" if a == "--add-dir" else "deny"].append(argv[i + 1])
            i += 2
        else:
            i += 1
    return out


def load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def write_json(path: Path, data) -> None:
    write(path, json.dumps(data, indent=2) + "\n")


def brief_path(prompt: str) -> Path | None:
    m = re.search(r"brief at (\S+?\.md)", prompt)
    return Path(m.group(1)) if m else None


def backticked(text: str, pattern: str) -> str | None:
    m = re.search(pattern, text)
    return m.group(1) if m else None


RETRO_OUT = r"retrospective JSON `([^`]+)`"


class Fake:
    def __init__(self, args: dict):
        self.args = args
        self.prompt = args.get("p", "")
        self.cwd = Path.cwd()
        self.state_dir = Path(os.environ.get("FAKE_COPILOT_STATE") or (self.cwd / ".fake-copilot"))
        self.state_dir.mkdir(parents=True, exist_ok=True)
        scen = os.environ.get("FAKE_COPILOT_SCENARIO")
        self.scenario: dict = load(Path(scen), {}) if scen else {}
        self.sessions: dict = load(self.state_dir / "sessions.json", {})
        self.counters: dict = load(self.state_dir / "counters.json", {})
        self.session = args.get("resume") or args.get("session-id") or str(uuid.uuid4())
        self.resumed = bool(args.get("resume"))
        self.events: list[dict] = []
        self.invoked: list[str] = []
        self.run_id = os.environ.get("FACTORY_RUN_ID", "")
        self.home = Path(os.environ["FACTORY_HOME"]) if os.environ.get("FACTORY_HOME") else None

    # ---------------------------------------------------------------- plumbing
    def role(self) -> str:
        if self.prompt.startswith("The ") and "phase is finished" in self.prompt:
            return "retro"
        if "grading brief" in self.prompt:
            return "judge"
        if self.resumed and self.session in self.sessions:
            return self.sessions[self.session]
        agent = self.args.get("agent")
        if agent:
            return AGENT_ROLES.get(agent, agent)
        return "eval"

    def count(self, key: str) -> int:
        self.counters[key] = int(self.counters.get(key, 0)) + 1
        return self.counters[key]

    def emit(self, etype: str, data: dict | None = None, **extra) -> None:
        ev = {"type": etype, "id": str(uuid.uuid4()), "timestamp": "2026-01-01T00:00:00Z", "data": data or {}, **extra}
        self.events.append(ev)

    def invoke(self, name: str, path: str | None = None) -> None:
        self.invoked.append(name)
        self.emit("tool.execution_start", {"toolName": "skill", "arguments": {"skill": name}})
        self.emit("skill.invoked", {"name": name, "path": path or f"skills/{name}/SKILL.md", "source": "project"})

    def docs(self) -> Path:
        return self.cwd / "docs" / "factory" / self.run_id

    # ---------------------------------------------------------------- roles
    def do_design(self) -> str:
        n = self.count(f"design:{self.run_id}")
        design = {
            "title": "clamp helper for mathx",
            "summary": "Add clamp(lo, hi, x) to mathx.py.",
            "requirements": [
                {"id": "R1", "text": "clamp(lo, hi, x) returns a value in [lo, hi] whenever lo <= hi", "priority": "must",
                 "acceptance": ["clamp(0, 10, 99) == 10", "clamp(0, 10, -3) == 0"]},
                {"id": "R2", "text": "values already inside [lo, hi] are returned unchanged", "priority": "should"},
            ],
            "assumptions": [
                {"id": "A1", "statement": "mathx.clamp behaves exactly like the model Spec.clamp",
                 "category": "implementation"},
                {"id": "A2", "statement": "a Python 3.8+ interpreter runs the code", "category": "environment"},
            ],
            "decisions": [
                {"id": "D1", "title": "if-chain, lower bound first", "choice": "x < lo -> lo, x > hi -> hi, else x",
                 "rationale": "defined behaviour even when lo > hi", "alternatives": ["max(lo, min(hi, x))"],
                 "satisfies": ["R1", "R2"], "depends_on": ["A1"]},
            ],
            "interfaces": [{"name": "mathx.clamp", "signature": "clamp(lo: int, hi: int, x: int) -> int"}],
        }
        if self.scenario.get("design_invalid_first") and n == 1:
            design["assumptions"] = []
        d = self.docs()
        write_json(d / "design.json", design)
        write(d / "design.md", "# Design: clamp helper\n\nR1, R2 · assumptions A1, A2 · decision D1 (lower bound first).\n"
              + (f"\nRevision note: {self.counters.get('design:' + self.run_id)}\n" if n > 1 else ""))
        return "design written: R1, R2, A1, A2, D1"

    def do_verify(self) -> str:
        n = self.count(f"verify:{self.run_id}")
        d = self.docs()
        sorry = self.scenario.get("verify_sorry_first") and n == 1
        write(d / "spec" / "Spec.lean", SPEC.replace("RPROOF", "sorry" if sorry else GOOD_R2))
        env_cmd = (["python", "-c", "import sys; sys.exit(3)"] if self.scenario.get("env_broken")
                   else ["python", "-c", "import sys; assert sys.version_info >= (3, 8)"])
        plan = {
            "spec": {"dir": "spec", "main": "Spec.lean"},
            "lean_map": {"R1": ["Spec.R1_in_range"], "R2": ["Spec.R2_identity"], "A1": ["Spec.A1_conforms"],
                         "D1": ["Spec.clamp"]},
            "evidence": [
                {"id": "E1", "kind": "differential", "title": "mathx.clamp agrees with the Lean model",
                 "validates": ["A1", "D1"], "command": ["python", "tests/diff_clamp.py"],
                 "expect_output_regex": "agree on [0-9]+ cases", "expect_baseline": "fail",
                 "files": ["tests/diff_clamp.py"], "timeout_sec": 120},
                {"id": "E2", "kind": "unit", "title": "range, identity, bounds", "validates": ["R1", "R2"],
                 "command": ["python", "tests/test_clamp.py"], "expect_output_regex": "Ran [1-9][0-9]* tests?",
                 "expect_baseline": "fail", "files": ["tests/test_clamp.py"], "timeout_sec": 120},
                {"id": "E3", "kind": "static", "title": "Python 3.8+", "validates": ["A2"], "command": env_cmd,
                 "expect_baseline": "pass", "timeout_sec": 120},
            ],
        }
        write_json(d / "verification-plan.json", plan)
        write(self.cwd / "tests" / "diff_clamp.py", DIFF_TEST)
        write(self.cwd / "tests" / "test_clamp.py", UNIT_TEST)
        return "spec, plan and tests written" + (" (R2 left as sorry)" if sorry else "")

    def do_code(self) -> str:
        n = self.count(f"code:{self.run_id}")
        buggy = n <= int(self.scenario.get("bug_iterations", 0))
        write(self.cwd / "mathx.py", BUGGY_IMPL if buggy else GOOD_IMPL)
        if self.scenario.get("tamper") and n == 1:
            write(self.cwd / "tests" / "diff_clamp.py", TAMPERED_DIFF)
        return f"implemented clamp (call {n}{', buggy' if buggy else ''})"

    def do_retro(self) -> str:
        phase = backticked(self.prompt, r"^The ([\w-]+) phase is finished") or "?"
        self.write_retro(phase)
        return "DONE"

    def write_retro(self, phase: str) -> None:
        out = backticked(self.prompt, RETRO_OUT)
        role_skills = self.scenario.get("skills", DEFAULT_SKILLS).get(self.sessions.get(self.session, phase), [])
        ratings = self.scenario.get("ratings", {})
        used = [{"name": s, **{"helpful": 4, "worked": True, "notes": f"{s} helped in {phase}"}, **ratings.get(s, {})}
                for s in role_skills]
        data = {
            "learned": [f"{phase}: mathx has no test runner config; run tests with `python tests/<file>.py`"],
            "reusable": [{"title": "differential test against a Lean model port", "when": "conformance axioms",
                          "how": "port the def, compare on random inputs, print 'agree on N cases'",
                          "skill_candidate": phase == "verify"}],
            "undocumented": ["mathx.py has no README section"] if phase == "code" else [],
            "pitfalls": [{"title": "unit tests with lo <= hi miss the lo > hi branch", "fix": "differential test"}],
            "skills_used": used,
            "skills_wished": [],
            "process_feedback": f"{phase} brief was clear",
        }
        if out:
            write_json(Path(out), data)

    def do_custom_step(self) -> str:
        if self.scenario.get("custom_breaks"):
            write(self.cwd / "mathx.py", BUGGY_IMPL)
            return "rewrote clamp (and broke it)"
        write(self.cwd / "CHANGELOG.md", "# Changelog\n\n- add clamp(lo, hi, x)\n")
        return "wrote CHANGELOG.md"

    def do_librarian(self) -> str:
        vault = self.cwd / "vault"
        write(vault / "Patterns" / "Differential test against a Lean model.md",
              "---\ntype: pattern\ntags: [lean, testing]\nsources: [" + self.run_id + "]\nconfidence: medium\n---\n"
              f"# Differential test against a Lean model\n\nUse when a conformance axiom needs evidence. [[Runs/{self.run_id}]]\n")
        made = ["Patterns/Differential test against a Lean model.md"]
        if self.scenario.get("librarian_skill", True):
            sk = self.cwd / "skills" / "model-differential-check"
            write(sk / "SKILL.md", "---\nname: model-differential-check\ndescription: Port a Lean model def to Python and "
                  "compare it with the implementation on random inputs. Use when a conformance assumption needs "
                  "executable evidence.\n---\n# Model differential check\n\n## When to use\nConformance axioms.\n\n"
                  "## Steps\n1. Port the def.\n2. Compare on 1000+ random inputs.\n3. Print `agree on N cases`.\n\n"
                  "## Pitfalls\n- Cover inputs outside the documented domain too.\n")
            write_json(sk / "evals.json", {"cases": [{
                "id": "port-and-compare", "prompt": "Write out/result.txt describing how you would check clamp against its model.",
                "checks": [{"type": "skill_invoked"}, {"type": "file_exists", "path": "out/result.txt"},
                           {"type": "regex", "target": "file:out/result.txt", "pattern": "SKILL-APPLIED"}],
                "judge": "5 if out/result.txt describes a differential check, 1 otherwise"}]})
            made.append("skills/model-differential-check")
        return "created: " + ", ".join(made)

    def do_respond(self) -> str:
        brief = brief_path(self.prompt)
        text = brief.read_text(encoding="utf-8") if brief and brief.exists() else ""
        out = backticked(text, r"Write `([^`]+triage-\d+\.json)`")
        fb_path = backticked(text, r"New review feedback arrived: `([^`]+)`")
        fb = Path(fb_path).read_text(encoding="utf-8") if fb_path and Path(fb_path).exists() else ""
        items = re.findall(r"### \[(\w+) #(\d+)\][^\n]*\n(?:```diff\n.*?```\n)?\n(.*?)(?=\n### \[|\Z)", fb, re.S)
        change = [body.strip() for _k, _id, body in items if "CHANGE" in body]
        triage = {"needs_change": bool(change),
                  "change_summary": "; ".join(change) if change else "",
                  "replies": [{"comment_id": cid, "body": ("Will do: " if "CHANGE" in body else "Thanks: ") + body.strip()[:60]}
                              for _k, cid, body in items]}
        if out:
            write_json(Path(out), triage)
        return f"triaged {len(items)} comment(s)"

    def do_curate(self) -> str:
        brief = brief_path(self.prompt)
        text = brief.read_text(encoding="utf-8") if brief and brief.exists() else ""
        out = backticked(text, r"Write \*\*only\*\* `([^`]+merges\.json)`")
        if not out:
            return "curated"
        # Skills with the same description overlap: fold later ones into the first.
        first: dict[str, str] = {}
        merges = []
        for name, desc in re.findall(r"^- `([^`]+)` \([^\n]*?\): (.*)$", text, re.M):
            if desc in first:
                merges.append({"from": name, "into": first[desc], "reason": "same description"})
            else:
                first[desc] = name
        write_json(Path(out), {"merges": merges})
        return f"proposed {len(merges)} merge(s)"

    def do_judge(self) -> str:
        text = brief_path(self.prompt).read_text(encoding="utf-8")
        out = backticked(text, r"Write `([^`]+\.judge\.json)`")
        good = (self.cwd / "out" / "result.txt").exists()
        write_json(Path(out), {"score": 5 if good else 1, "reasons": "result file present" if good else "missing"})
        return "DONE"

    def do_eval(self) -> str:
        dirs = [d for d in (os.environ.get("COPILOT_SKILLS_DIRS") or "").split(",") if d.strip()]
        available = sorted(p.parent.name for d in dirs for p in Path(d).glob("*/SKILL.md"))
        self.emit("session.skills_loaded", {"skills": [{"name": n} for n in available]})
        for name in available:
            self.invoke(name)
        if available:
            write(self.cwd / "out" / "result.txt", "SKILL-APPLIED: port the model, compare on random inputs\n")
            return "wrote out/result.txt using " + ", ".join(available)
        return "no idea how to do that"

    # ---------------------------------------------------------------- main
    def main(self) -> int:
        role = self.role()
        if not self.resumed:
            self.sessions[self.session] = role
        self.emit("session.start", {"sessionId": self.session})
        skills = self.scenario.get("skills", DEFAULT_SKILLS).get(role, []) if role not in ("retro", "eval") else []
        if skills and not self.resumed:
            self.emit("session.skills_loaded", {"skills": [{"name": s} for s in skills]})
            for s in skills:
                self.invoke(s)
        handler = getattr(self, f"do_{role.replace('-', '_')}", None)
        message = handler() if handler else f"{role}: nothing to do"
        if role != "retro" and re.search(RETRO_OUT, self.prompt) and role not in self.scenario.get("retro_missing", []):
            self.write_retro(role)
        # Shapes the real CLI emits: streaming deltas, and custom tools whose arguments are raw text, not a dict.
        self.emit("assistant.tool_call_delta", {"toolName": "apply_patch", "inputDelta": " Patch"}, ephemeral=True)
        self.emit("tool.execution_start", {"toolName": "apply_patch", "arguments":
                                           "*** Begin Patch\n*** Add File: notes.txt\n+x\n*** End Patch\n"})
        self.emit("assistant.message", {"content": message, "phase": "final_answer"})
        code = int(self.scenario.get("exit_codes", {}).get(role, 0))
        self.emit("result", exitCode=code, sessionId=self.session)
        for ev in self.events:
            print(json.dumps(ev), flush=True)
        write_json(self.state_dir / "sessions.json", self.sessions)
        write_json(self.state_dir / "counters.json", self.counters)
        with open(self.state_dir / "calls.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"role": role, "agent": self.args.get("agent"), "session": self.session,
                                 "resumed": self.resumed, "cwd": str(self.cwd), "deny": self.args["deny"],
                                 "add_dir": self.args["add_dir"], "skills_dirs": os.environ.get("COPILOT_SKILLS_DIRS"),
                                 "run_id": self.run_id, "invoked": self.invoked, "prompt": self.prompt[:300]}) + "\n")
        sessions_dir = os.environ.get("FAKE_COPILOT_SESSIONS")
        if sessions_dir:
            with open(_ensure_parent(Path(sessions_dir) / self.session / "events.jsonl"), "a", encoding="utf-8") as fh:
                for ev in self.events:
                    fh.write(json.dumps(ev) + "\n")
        usage = self.args.get("usage-output-file")
        if usage:
            write_json(Path(usage), {"premiumRequests": 1})
        return code


def _ensure_parent(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


if __name__ == "__main__":
    fake = Fake(parse_args(sys.argv[1:]))
    sys.exit(fake.main())
