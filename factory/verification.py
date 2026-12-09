"""Verification orchestration around proofkit (Lean 4 + executable evidence).

  design phase  -> design.md + design.json: requirements R*, assumptions A*, decisions D*
  verify phase  -> spec/Spec.lean (decisions = defs, assumptions = axioms, requirements = theorems)
                   + verification-plan.json (lean_map, evidence, services) + the evidence tests
  factory       -> check_plan (Lean kernel + traceability) -> freeze (hash lock + freeze commit) -> baseline
  code/validate -> validate (lock restore, Lean re-check, evidence, mechanical statuses) -> proof.md
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import proofkit as pk
from .config import get
from .util import now_iso, read_json, read_text, run_cmd, sha256_text, write_text

DESIGN_MD = "design.md"
DESIGN_JSON = pk.DESIGN_FILE
PLAN_FILE = pk.PLAN_FILE
PLAN_MD = "verification-plan.md"
LOCK_FILE = pk.LOCK_FILE
BASELINE_FILE = "baseline.json"
PROOF_JSON = pk.PROOF_JSON
PROOF_MD = "proof.md"
REPRODUCE = "reproduce_proof.py"
SPEC_DIR = "spec"
SPEC_MAIN = "Spec.lean"
OK_REQ = {"proved", "proved-trusting", "tested"}


@dataclass
class Docs:
    """Committed factory artifacts for one run inside the worktree."""
    worktree: Path
    run_id: str

    @property
    def rel(self) -> str:
        return f"docs/factory/{self.run_id}"

    @property
    def dir(self) -> Path:
        return self.worktree / self.rel

    def path(self, name: str) -> Path:
        return self.dir / name

    def relpath(self, name: str) -> str:
        return f"{self.rel}/{name}"


def load(docs: Docs) -> tuple[dict, dict]:
    return read_json(docs.path(DESIGN_JSON), {}) or {}, read_json(docs.path(PLAN_FILE), {}) or {}


def spec_location(plan: dict, docs: Docs) -> tuple[Path, str, list[str] | None, str]:
    spec = plan.get("spec") or {}
    rel = str(spec.get("dir", SPEC_DIR)).replace("\\", "/").strip("/") or SPEC_DIR
    if not pk._rel_ok(rel):
        rel = SPEC_DIR
    return docs.dir / rel, spec.get("main", SPEC_MAIN), spec.get("roots"), f"{docs.rel}/{rel}"


def lean_kwargs(cfg: dict) -> dict:
    return {"timeout": float(get(cfg, "lean.timeout_sec", 900)), "lean": get(cfg, "lean.lean"), "lake": get(cfg, "lean.lake")}


def toolchain_id(cfg: dict) -> str | None:
    if get(cfg, "lean.toolchain"):
        return get(cfg, "lean.toolchain")
    lean = pk.find_tool("lean", get(cfg, "lean.lean"))
    if not lean:
        return None
    res = run_cmd([lean, "--version"], timeout=300)
    m = re.search(r"version (\d+\.\d+\.\d+(?:-rc\d+)?)", res.out or "")
    return f"leanprover/lean4:v{m.group(1)}" if m else None


def ensure_toolchain(spec_dir: Path, cfg: dict) -> None:
    """Pin the Lean version next to the spec so reviewers check with the same kernel."""
    if spec_dir.is_dir() and not (spec_dir / "lean-toolchain").exists():
        tc = toolchain_id(cfg)
        if tc:
            write_text(spec_dir / "lean-toolchain", tc + "\n")


def policy(cfg: dict) -> dict:
    return {
        "allow_manual": bool(get(cfg, "validation.allow_manual_evidence", False)),
        "allow_trusted": bool(get(cfg, "validation.allow_trusted_assumptions", True)),
        "allow_native": bool(get(cfg, "lean.allow_native_decide", False)),
        "require_theorem_for": tuple(get(cfg, "validation.require_theorem_for", ["must"])),
        "extra_axioms": list(get(cfg, "lean.extra_axioms", [])),
    }


# ====================================================================== plan check

@dataclass
class PlanCheck:
    errors: list[str]
    warnings: list[str]
    lean: dict
    analysis: dict

    @property
    def ok(self) -> bool:
        return not self.errors


def check_plan(docs: Docs, cfg: dict, work_dir: Path) -> PlanCheck:
    design, plan = load(docs)
    spec_dir, main, roots, _ = spec_location(plan, docs)
    ensure_toolchain(spec_dir, cfg)
    lean = pk.lean_check(spec_dir, main, roots, work_dir=work_dir, **lean_kwargs(cfg))
    errors, warnings, analysis = pk.validate_plan(design, plan, lean, docs.worktree, **policy(cfg))
    if not docs.path(DESIGN_MD).is_file():
        errors.insert(0, f"{docs.relpath(DESIGN_MD)} is missing")
    return PlanCheck(errors, warnings, lean, analysis)


def format_plan_check(pc: PlanCheck) -> str:
    lines = ["# Plan check", "", "PASS" if pc.ok else f"FAIL: {len(pc.errors)} error(s)", ""]
    if pc.lean.get("version"):
        lines.append(f"Lean: {pc.lean['version']} ({pc.lean.get('mode')}, {pc.lean.get('duration')}s)")
    if pc.errors:
        lines += ["", "## Errors"] + [f"- {e}" for e in pc.errors]
    if pc.warnings:
        lines += ["", "## Warnings"] + [f"- {w}" for w in pc.warnings]
    if pc.analysis.get("theorems"):
        lines += ["", "## Theorems (Lean-reported dependencies)"]
        for name, t in pc.analysis["theorems"].items():
            lines.append(f"- {'ok ' if t['ok'] else 'BAD'} `{name}` depends on assumptions: "
                         f"{', '.join(t['assumptions']) or 'none'}" + (f"; problems: {'; '.join(t['problems'])}" if t['problems'] else ""))
    return "\n".join(lines) + "\n"


# ====================================================================== freeze & baseline

def freeze(plan: dict, docs: Docs, lean_version: str | None = None) -> dict:
    _, _, _, spec_rel = spec_location(plan, docs)
    files = {rel: pk.digest_file(docs.worktree / rel) for rel in pk.lock_targets(plan, docs.rel, spec_rel, docs.worktree)}
    digest = sha256_text("\n".join(f"{k}:{v}" for k, v in sorted(files.items())))
    return {"version": 2, "run_id": docs.run_id, "created": now_iso(), "algorithm": "sha256 over LF-normalized text",
            "lean_version": lean_version, "files": files, "lock_digest": digest, "freeze_commit": None}


def run_evidence(plan: dict, docs: Docs, cfg: dict, sandbox_root: Path, log_dir: Path,
                 only: list[str] | None = None, echo=None, working: bool = False) -> dict[str, dict]:
    return pk.run_evidence(plan, docs.worktree, sandbox_root=sandbox_root, log_dir=log_dir,
                           default_timeout=float(get(cfg, "validation.default_timeout_sec", 600)),
                           tail_chars=int(get(cfg, "validation.output_tail_chars", 3000)), only=only,
                           env=get(cfg, "validation.env", {}) or {}, echo=echo, working=working)


def evaluate_baseline(design: dict, plan: dict, results: dict[str, dict], require_non_vacuous: bool,
                      guards: set[str] | None = None) -> tuple[dict, list[str], list[str], list[str]]:
    """Before implementation: new-behaviour checks must fail, environment assumptions/regression guards must hold.
    `guards` are evidence ids already validated in an earlier round (PR revisions): passing is expected for them."""
    guards = guards or set()
    cats = {a["id"]: a.get("category") for a in pk._ids(design, "assumptions")}
    verdicts: dict[str, str] = {}
    errors: list[str] = []
    warnings: list[str] = []
    falsified: list[str] = []
    for e in plan.get("evidence") or []:
        r = results.get(e.get("id"))
        if r is None:
            verdicts[e.get("id")] = "n/a"
            continue
        expect = e.get("expect_baseline", "fail")
        if expect == "fail" and e.get("id") in guards and r["passed"]:
            verdicts[e["id"]] = "guard (validated in an earlier round)"
            continue
        env_asms = [t for t in e.get("validates") or [] if cats.get(t) in ("environment", "domain")]
        if expect == "fail":
            verdicts[e["id"]] = "vacuous" if r["passed"] else "non-vacuous"
            if r["passed"]:
                msg = (f"{e['id']} already passes before implementation: it cannot distinguish the new behaviour "
                       f"(tighten it, or set expect_baseline 'pass'/'any' if it is a guard)")
                (errors if require_non_vacuous else warnings).append(msg)
        elif expect == "pass":
            verdicts[e["id"]] = "holds" if r["passed"] else "broken"
            if not r["passed"]:
                if env_asms:
                    falsified += env_asms
                    errors.append(f"{e['id']} falsifies assumption(s) {', '.join(env_asms)} before any code was written: "
                                  f"the design rests on something untrue\n{pk.tail(r['output_tail'], 1200)}")
                else:
                    errors.append(f"{e['id']} must hold before the change (guard) but fails at baseline\n"
                                  f"{pk.tail(r['output_tail'], 1200)}")
        else:
            verdicts[e["id"]] = "recorded"
    baseline = {"created": now_iso(), "verdicts": verdicts,
                "results": {k: {x: y for x, y in v.items() if x != "output_tail"} for k, v in results.items()}}
    return baseline, errors, warnings, sorted(set(falsified))


# ====================================================================== validation

@dataclass
class ValidationResult:
    passed: bool
    results: dict[str, dict]
    status: dict
    lean: dict
    analysis: dict
    plan_errors: list[str] = field(default_factory=list)
    lock_mismatches: list[dict] = field(default_factory=list)
    restored: list[str] = field(default_factory=list)
    unrestorable: list[dict] = field(default_factory=list)
    falsified: list[str] = field(default_factory=list)
    commit: str | None = None
    duration: float = 0.0

    def counts(self) -> tuple[int, int]:
        return sum(1 for r in self.results.values() if r["passed"]), len(self.results)


def validate(docs: Docs, lock: dict, git: Any, cfg: dict, work_dir: Path, sandbox_root: Path, log_dir: Path,
             echo=None, on_restore=None) -> ValidationResult:
    start = time.time()
    mismatches = pk.check_lock(lock, docs.worktree)
    restored: list[str] = []
    if mismatches and lock.get("freeze_commit"):
        restored = [m["file"] for m in mismatches]
        git.restore_files(lock["freeze_commit"], restored)
        if on_restore:
            on_restore(restored)
    unrestorable = pk.check_lock(lock, docs.worktree)
    design, plan = load(docs)
    spec_dir, main, roots, _ = spec_location(plan, docs)
    lean = pk.lean_check(spec_dir, main, roots, work_dir=work_dir, **lean_kwargs(cfg))
    plan_errors, _w, analysis = pk.validate_plan(design, plan, lean, docs.worktree, **policy(cfg))
    results = run_evidence(plan, docs, cfg, sandbox_root, log_dir, echo=echo)
    status = pk.evaluate(design, plan, analysis, results, lean.get("ok", False))
    passed = status["verdict"] == "pass" and not unrestorable and not plan_errors
    return ValidationResult(passed, results, status, lean, analysis, plan_errors, mismatches, restored, unrestorable,
                            pk.falsified_environment(design, status), duration=round(time.time() - start, 2))


def _by_id(design: dict, key: str) -> dict[str, dict]:
    return {x["id"]: x for x in pk._ids(design, key)}


def failure_report(design: dict, plan: dict, vr: ValidationResult) -> str:
    ok, total = vr.counts()
    items = {e.get("id"): e for e in plan.get("evidence") or [] if isinstance(e, dict)}
    asms, decs, reqs = _by_id(design, "assumptions"), _by_id(design, "decisions"), _by_id(design, "requirements")
    lines = ["# Validation failure report", "", f"{ok}/{total} evidence checks passed; Lean "
             + ("ok" if vr.lean.get("ok") else "FAILED") + "."]
    if vr.restored:
        lines += ["", "## Frozen verification files were modified and have been RESTORED",
                  "Do not edit them; fix the implementation instead:"] + [f"- `{f}`" for f in vr.restored]
    if vr.plan_errors:
        lines += ["", "## Plan / Lean errors"] + [f"- {e}" for e in vr.plan_errors[:30]]
    violated = [a for a, v in vr.status.get("assumptions", {}).items() if v["status"] == "violated"]
    if violated:
        lines += ["", "## Violated assumptions"]
        for a in violated:
            info = asms.get(a, {})
            note = (" (environment/domain fact: the DESIGN is wrong, not the code)" if a in vr.falsified
                    else " (the implementation does not conform to the model)")
            lines.append(f"- **{a}** [{info.get('category')}] {info.get('statement', '')}{note}; evidence "
                         + ", ".join(vr.status['assumptions'][a]['evidence']))
    bad_dec = [d for d, v in vr.status.get("decisions", {}).items() if v["status"] == "failed"]
    if bad_dec:
        lines += ["", "## Decisions not upheld"] + [f"- **{d}** {decs.get(d, {}).get('title', '')}" for d in bad_dec]
    bad_req = [r for r, v in vr.status.get("requirements", {}).items() if v["status"] not in OK_REQ]
    if bad_req:
        lines += ["", "## Requirements not established"]
        lines += [f"- **{r}** ({vr.status['requirements'][r]['status']}) {reqs.get(r, {}).get('text', '')}" for r in bad_req]
    for eid, r in vr.results.items():
        if r["passed"]:
            continue
        e = items.get(eid, {})
        lines += ["", f"## {eid} FAILED [{e.get('kind')}] validates {', '.join(e.get('validates') or [])}",
                  f"- {e.get('title', '')}", f"- command: `{r['command']}` in {r['location']} "
                  f"(exit {r['exit_code']}{', timed out' if r['timed_out'] else ''})"]
        if r.get("regex_ok") is False:
            lines.append(f"- expected output to match: `{e.get('expect_output_regex')}`")
        lines += ["", "```text", r["output_tail"].strip()[-2500:], "```"]
    return "\n".join(lines) + "\n"


# ====================================================================== rendering

def _cell(text: Any, limit: int = 160) -> str:
    s = str(text if text is not None else "").replace("\n", " ").replace("|", "\\|")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _cmd(e: dict) -> str:
    c = e.get("command", "")
    return c if isinstance(c, str) else " ".join(c)


def _decls(lean: dict) -> dict[str, dict]:
    return {d["name"]: d for d in lean.get("decls") or []}


def render_plan_md(design: dict, plan: dict, pc: PlanCheck, lock: dict | None, spec_rel: str) -> str:
    decls = _decls(pc.lean)
    lmap = plan.get("lean_map") or {}
    evidence = [e for e in plan.get("evidence") or [] if isinstance(e, dict)]
    by_target: dict[str, list[dict]] = {}
    for e in evidence:
        for t in e.get("validates") or []:
            by_target.setdefault(t, []).append(e)
    ev_ref = lambda i: ", ".join(f"{e['id']} ({e.get('kind')})" for e in by_target.get(i, [])) or "—"
    lines = [f"# Verification plan: {design.get('title', '')}", "",
             "Frozen before implementation. The design argument is written in Lean 4 "
             f"(`{spec_rel}`) and kernel-checked: requirements are theorems, decisions are definitions, "
             "assumptions are axioms. Lean reports which assumptions each theorem depends on; executable "
             "evidence then validates every assumption, decision and requirement against the implementation.", ""]
    if lock:
        lines += [f"Lock `{lock.get('lock_digest', '')[:16]}…` over {len(lock.get('files', {}))} files · "
                  f"{pc.lean.get('version') or 'Lean ?'}", ""]
    lines += ["## Assumptions (what must be true for the design to work)", "",
              "| ID | Category | Statement | Lean axiom | Validated by | Baseline |", "|---|---|---|---|---|---|"]
    for a in pk._ids(design, "assumptions"):
        names = lmap.get(a["id"]) or []
        base = ", ".join(sorted({e.get("expect_baseline", "fail") for e in by_target.get(a["id"], [])})) or "—"
        trusted = (plan.get("trusted") or {}).get(a["id"])
        lines.append(f"| {a['id']} | {a.get('category')} | {_cell(a.get('statement'), 220)} | "
                     f"{', '.join(f'`{n}`' for n in names) or '—'} | {ev_ref(a['id'])}"
                     f"{' · trusted: ' + _cell(trusted, 120) if trusted else ''} | {base} |")
    lines += ["", "## Decisions", "", "| ID | Decision | Lean definition | Used by theorems | Validated by |", "|---|---|---|---|---|"]
    for d in pk._ids(design, "decisions"):
        info = pc.analysis.get("decisions", {}).get(d["id"], {})
        lines.append(f"| {d['id']} | {_cell(d.get('title') or d.get('choice'), 160)} | "
                     f"{', '.join(f'`{n}`' for n in lmap.get(d['id']) or []) or '—'} | "
                     f"{', '.join(f'`{t}`' for t in info.get('theorems', [])) or '—'} | {ev_ref(d['id'])} |")
    lines += ["", "## Requirements", "", "| ID | Priority | Requirement | Lean theorem | Depends on | Validated by |",
              "|---|---|---|---|---|---|"]
    for r in pk._ids(design, "requirements"):
        info = pc.analysis.get("requirements", {}).get(r["id"], {})
        waiver = (plan.get("waivers") or {}).get(r["id"])
        thm = ", ".join(f"`{t}`" for t in info.get("theorems", [])) or (f"waived: {_cell(waiver, 100)}" if waiver else "—")
        lines.append(f"| {r['id']} | {r.get('priority', 'must')} | {_cell(r.get('text'), 200)} | {thm} | "
                     f"{', '.join(info.get('assumptions', [])) or '—'} | {ev_ref(r['id'])} |")
    thms = pc.analysis.get("theorems") or {}
    if thms or any(lmap.get(a["id"]) for a in pk._ids(design, "assumptions")):
        lines += ["", "## Formal statements (from the Lean kernel)", "", "```lean"]
        for a in pk._ids(design, "assumptions"):
            for n in lmap.get(a["id"]) or []:
                if n in decls:
                    lines.append(f"axiom {n} : {decls[n]['type']}    -- {a['id']}")
        for name, t in thms.items():
            lines.append(f"theorem {name} : {t.get('type')}")
            lines.append(f"  -- depends on: {', '.join(t['assumptions']) or 'no assumptions'}")
        lines.append("```")
    lines += ["", "## Evidence plan", "", "| ID | Kind | Validates | Title | Where | Services | Baseline | Command |",
              "|---|---|---|---|---|---|---|---|"]
    for e in evidence:
        lines.append(f"| {e.get('id')} | {e.get('kind')} | {', '.join(e.get('validates') or [])} | {_cell(e.get('title'), 100)} | "
                     f"{'sandbox' if e.get('sandbox') else 'repo'} | {', '.join(e.get('services') or []) or '—'} | "
                     f"{e.get('expect_baseline', 'fail')} | `{_cell(_cmd(e), 110)}` |")
    if plan.get("services"):
        lines += ["", "## Services", ""] + [f"- **{s.get('id')}**: `{_cell(_cmd(s), 120)}` ready via "
                                           f"{s.get('ready_url') or s.get('ready_port') or s.get('ready_regex') or 'warmup'}"
                                           for s in plan["services"]]
    for key, title in (("waivers", "Waivers (requirements without a theorem)"), ("trusted", "Trusted assumptions")):
        if plan.get(key):
            lines += ["", f"## {title}", ""] + [f"- **{k}**: {v}" for k, v in plan[key].items()]
    if pc.warnings:
        lines += ["", "## Plan-check warnings", ""] + [f"- {w}" for w in pc.warnings]
    if design.get("out_of_scope") or plan.get("out_of_scope"):
        lines += ["", "## Out of scope", ""] + [f"- {x}" for x in (design.get("out_of_scope") or []) + (plan.get("out_of_scope") or [])]
    return "\n".join(lines) + "\n"


def build_proof(meta: dict, design: dict, plan: dict, lock: dict, baseline: dict | None, vr: ValidationResult, cfg: dict) -> dict:
    thms = {n: {k: t[k] for k in ("ok", "axioms", "assumptions", "problems", "type", "line")}
            for n, t in (vr.analysis.get("theorems") or {}).items()}
    return {
        "version": 2, "generated": now_iso(), **meta, "verdict": "pass" if vr.passed else "fail",
        "policy": {k: (list(v) if isinstance(v, tuple) else v) for k, v in policy(cfg).items()},
        "lock": {"digest": lock.get("lock_digest"), "files": len(lock.get("files", {})),
                 "freeze_commit": lock.get("freeze_commit"), "mismatches_found": vr.lock_mismatches,
                 "restored": vr.restored, "unrestorable": vr.unrestorable},
        "lean": {"ok": vr.lean.get("ok"), "version": vr.lean.get("version"), "mode": vr.lean.get("mode"),
                 "duration": vr.lean.get("duration"), "theorems": thms, "decls": vr.lean.get("decls"),
                 "errors": vr.lean.get("errors")},
        "plan_errors": vr.plan_errors,
        "baseline": (baseline or {}).get("verdicts", {}),
        "status": vr.status,
        "evidence": {k: {x: y for x, y in v.items() if x != "output_tail"} for k, v in vr.results.items()},
        "design": {"requirements": pk._ids(design, "requirements"), "assumptions": pk._ids(design, "assumptions"),
                   "decisions": pk._ids(design, "decisions")},
    }


_MARK = {"proved": "✅ proved", "proved-trusting": "✅ proved (trusting)", "tested": "🧪 tested",
         "validated": "✅ validated", "trusted": "⚠️ trusted", "violated": "❌ violated", "failed": "❌ failed",
         "proved+tested": "✅ proved + tested", "unverified": "❔ unverified", "unvalidated": "❔ unvalidated",
         "planned": "planned"}


def render_proof_md(proof: dict, docs_rel: str, spec_rel: str) -> str:
    st = proof["status"]
    reqs, asms, decs = st["requirements"], st["assumptions"], st["decisions"]
    design = proof["design"]
    text = {x["id"]: x for x in design["requirements"] + design["assumptions"] + design["decisions"]}
    ev = proof["evidence"]
    n_ok = sum(1 for r in ev.values() if r["passed"])
    proved = sum(1 for v in reqs.values() if v["status"].startswith("proved"))
    verdict = ("✅ **Verified**" if proof["verdict"] == "pass" else "❌ **Not verified**")
    lock = proof["lock"]
    lean = proof["lean"]
    lines = [
        f"# Verification proof: {proof.get('title', '')}", "",
        f"> software-factory run `{proof.get('run_id')}` · commit `{(proof.get('validated_commit') or 'n/a')[:12]}` · "
        f"{lean.get('version') or 'Lean n/a'} · {proof['generated']}", "",
        f"{verdict}: {proved}/{len(reqs)} requirements proved, "
        f"{sum(1 for v in reqs.values() if v['status'] == 'tested')} tested; "
        f"{sum(1 for v in asms.values() if v['status'] == 'validated')}/{len(asms)} assumptions validated; "
        f"{n_ok}/{len(ev)} evidence checks pass; Lean kernel check {'✅' if lean.get('ok') else '❌'}.", "",
        "**How to read this.** The design argument is machine-checked by Lean 4: each requirement is a theorem proved "
        "from the design decisions (definitions) and explicitly stated assumptions (axioms), and Lean reports exactly "
        "which assumptions each proof depends on. Executable evidence then validates those assumptions, decisions and "
        "requirements against the real implementation. A requirement is *proved* when its theorem checks **and** every "
        "assumption it depends on is validated by passing evidence.", "",
        "## Requirements", "", "| ID | Requirement | Lean theorem | Depends on | Evidence | Status |", "|---|---|---|---|---|---|"]
    for rid, v in reqs.items():
        deps = ", ".join(f"{a} {'✅' if s == 'validated' else '⚠️' if s == 'trusted' else '❌'}" for a, s in v["assumptions"].items())
        thm = ", ".join(f"`{t}`" for t in v["theorems"]) or (f"waived: {_cell(v.get('waiver'), 80)}" if v.get("waiver") else "—")
        lines.append(f"| {rid} ({v['priority']}) | {_cell(text.get(rid, {}).get('text'), 160)} | {thm} | {deps or '—'} | "
                     f"{', '.join(v['evidence']) or '—'} | {_MARK.get(v['status'], v['status'])} |")
    lines += ["", "## Assumptions", "", "| ID | Category | Statement | Lean | Evidence | Status |", "|---|---|---|---|---|---|"]
    for aid, v in asms.items():
        lines.append(f"| {aid} | {v.get('category')} | {_cell(text.get(aid, {}).get('statement'), 180)} | "
                     f"{', '.join(f'`{n}`' for n in v.get('lean') or []) or '—'} | "
                     f"{', '.join(v['evidence']) or (('trusted: ' + _cell(v.get('trusted'), 80)) if v.get('trusted') else '—')} | "
                     f"{_MARK.get(v['status'], v['status'])} |")
    lines += ["", "## Decisions", "", "| ID | Decision | Lean | Used by theorems | Evidence | Status |", "|---|---|---|---|---|---|"]
    for did, v in decs.items():
        t = text.get(did, {})
        lines.append(f"| {did} | {_cell(t.get('title') or t.get('choice'), 140)} | {', '.join(f'`{n}`' for n in v.get('lean') or []) or '—'} | "
                     f"{', '.join(f'`{n}`' for n in v.get('theorems') or []) or '—'} | {', '.join(v['evidence']) or '—'} | "
                     f"{_MARK.get(v['status'], v['status'])} |")
    lines += ["", "## Evidence", "", "| ID | Kind | Where | Baseline | Result | Time | Output sha256 |", "|---|---|---|---|---|---|---|"]
    for eid, r in ev.items():
        lines.append(f"| {eid} | {r.get('kind')} | {r.get('location')} | {proof['baseline'].get(eid, 'n/a')} | "
                     f"{'✅ pass' if r['passed'] else '❌ fail'} (exit {r['exit_code']}) | {r['duration']}s | `{r['output_sha256'][:12]}` |")
    lines += ["", "## Lean theorems", "", f"Spec: `{spec_rel}` · {lean.get('mode')} mode · {lean.get('duration')}s", "", "```lean"]
    for name, t in lean.get("theorems", {}).items():
        lines.append(f"theorem {name} : {t.get('type')}")
        lines.append(f"  -- axioms: {', '.join(t['axioms']) or 'none'}" + ("" if t["ok"] else f"  !! {'; '.join(t['problems'])}"))
    lines.append("```")
    if lean.get("errors"):
        lines += ["", "Lean errors:"] + [f"- {e.get('file')}:{e.get('line')}: {_cell(e.get('message'), 300)}" for e in lean["errors"]]
    base_counts: dict[str, int] = {}
    for v in proof["baseline"].values():
        base_counts[v] = base_counts.get(v, 0) + 1
    lines += ["", "## Chain of custody", "", "| Step | Evidence |", "|---|---|",
              f"| Design + spec + evidence frozen before implementation | freeze commit `{(lock.get('freeze_commit') or 'n/a')[:12]}` "
              f"is an ancestor of the validated commit |",
              f"| Frozen files unchanged | lock `{(lock.get('digest') or '')[:16]}…` over {lock.get('files')} files: "
              + ("verified ✅" if not lock.get("mismatches_found") else
                 f"{len(lock['mismatches_found'])} modified file(s) restored from the freeze commit before validation ⚠️") + " |",
              f"| Baseline (before implementation) | " + (", ".join(f"{k}: {v}" for k, v in sorted(base_counts.items())) or "n/a") + " |",
              f"| Final validation | Lean {'ok' if lean.get('ok') else 'FAILED'}, {n_ok}/{len(ev)} evidence checks |"]
    if proof.get("plan_errors"):
        lines += ["", "## Plan errors at validation", ""] + [f"- {_cell(e, 300)}" for e in proof["plan_errors"]]
    lines += ["", "## Reproduce", "", "```bash", f"python {docs_rel}/{REPRODUCE}            # lock + Lean + evidence",
              f"python {docs_rel}/{REPRODUCE} --no-evidence  # only the Lean kernel check", "```",
              "", "Requires git, python 3.10+ and Lean 4 (elan) for the kernel check."]
    return "\n".join(lines) + "\n"


def reproduce_script() -> str:
    return read_text(Path(pk.__file__)) or ""
