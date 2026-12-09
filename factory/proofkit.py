#!/usr/bin/env python3
"""software-factory proof kit (stdlib only).

The factory imports this module to check plans and validate changes, and copies it *verbatim* into
every PR as ``reproduce_proof.py`` so reviewers re-run exactly the same logic:

  1. Lean 4 kernel-checks the design argument  (assumptions + decisions  =>  requirements)
     and reports, per theorem, which axioms (= declared assumptions) it really depends on;
  2. evidence (unit / property / differential / integration / e2e / api / browser / usage /
     performance / static / security / regression checks) validates every assumption, decision
     and requirement against the real implementation;
  3. statuses are derived mechanically: a requirement is *proved* only if its theorem holds and
     every assumption it depends on is validated by passing evidence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

STANDARD_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
NATIVE_AXIOMS = {"Lean.ofReduceBool", "Lean.trustCompiler"}
SORRY_AXIOMS = {"sorryAx"}
EVIDENCE_KINDS = {
    "unit": "unit test of one function/class",
    "property": "property-based / generative test over many inputs",
    "differential": "implementation compared against the executable Lean model or a reference",
    "integration": "several real components together (fs, db, network stubs)",
    "e2e": "end-to-end flow, normally in a clean sandbox checkout",
    "api": "HTTP/gRPC/CLI contract test against a running service",
    "browser": "browser automation (e.g. Playwright) against a running app",
    "usage": "real-world usage scenario: drive the software like a user on realistic inputs",
    "performance": "benchmark / load test with explicit thresholds",
    "static": "build, type-check, lint, compile",
    "security": "security scan or negative/abuse tests",
    "regression": "pre-existing test suite still passes",
    "manual": "human check (only when explicitly allowed)",
}
BASELINES = {"fail", "pass", "any"}
ASSUMPTION_CATEGORIES = {"environment", "domain", "implementation"}
DESIGN_FILE, PLAN_FILE, LOCK_FILE, PROOF_JSON = "design.json", "verification-plan.json", "verification.lock.json", "proof.json"
SKIP_DIRS = {".lake", "build", "lake-packages", "__pycache__", ".git"}

LEAN_FOOTER = r'''

/-! software-factory proof report: appended by the checker, not part of the spec -/
open Lean Elab Command Meta in
#eval show CommandElabM Unit from do
  let env ← getEnv
  let roots : Array Name := @@ROOTS@@
  let mut names : Array Name := #[]
  for (n, _) in env.constants.map₂.toList do
    names := names.push n
  for i in [0:env.header.moduleNames.size] do
    if roots.any (fun r => r.isPrefixOf env.header.moduleNames[i]!) then
      names := names ++ env.header.moduleData[i]!.constNames
  let scope : NameSet := names.foldl (fun s n => s.insert n) {}
  let mut out : Array Json := #[]
  for n in names do
    if n.isInternalDetail then continue
    let some ci := env.find? n | continue
    let some rng ← findDeclarationRanges? n | continue
    let kind := match ci with
      | .axiomInfo _ => "axiom" | .thmInfo _ => "theorem" | .defnInfo _ => "def"
      | .opaqueInfo _ => "opaque" | .inductInfo _ => "inductive" | .ctorInfo _ => "ctor"
      | .recInfo _ => "rec" | .quotInfo _ => "quot"
    let axs ← if kind == "theorem" || kind == "def" || kind == "opaque" then collectAxioms n else pure #[]
    let body : Array Name := match ci with
      | .thmInfo v => v.value.getUsedConstants
      | .defnInfo v => v.value.getUsedConstants
      | _ => #[]
    let used := ci.type.getUsedConstants ++ body
    let uses := (used.filter (fun u => scope.contains u && u != n)).map toString
    let doc ← findDocString? env n
    let ty ← liftTermElabM do return toString (← ppExpr ci.type)
    let prop ← liftTermElabM do isProp ci.type
    out := out.push <| Json.mkObj [
      ("name", toJson n.toString), ("kind", toJson kind), ("line", toJson rng.range.pos.line),
      ("doc", toJson doc), ("type", toJson ty), ("axioms", toJson (axs.map toString)),
      ("uses", toJson uses.toList.eraseDups), ("prop", toJson prop),
      ("false_axiom", toJson (kind == "axiom" && ci.type.isConstOf ``False))]
  IO.FS.writeFile @@REPORT@@ (Json.compress (Json.arr out))
'''

MSG_RX = re.compile(r"^(?P<file>.+?):(?P<line>\d+):(?P<col>\d+): (?P<sev>error|warning|info)(?:\([^)]*\))?: ?(?P<msg>.*)$")


# ====================================================================== small helpers

def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def read_json(path, default=None):
    try:  # utf-8-sig: Windows PowerShell writes JSON with a BOM
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def digest_bytes(data: bytes) -> str:
    if b"\0" not in data:
        data = data.replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def digest_file(path) -> str | None:
    try:
        return digest_bytes(Path(path).read_bytes())
    except OSError:
        return None


def tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else "…" + text[-limit:]


def kill_tree(pid: int) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30)
        else:
            os.killpg(os.getpgid(pid), 9)
    except Exception:
        pass


def _popen_kw() -> dict:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def run(cmd, cwd, env=None, timeout: float = 600) -> dict:
    """Run a shell string or argv list; combined output; process tree killed on timeout."""
    start = time.time()
    try:
        proc = subprocess.Popen(cmd, shell=isinstance(cmd, str), cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **_popen_kw())
    except OSError as exc:
        return {"code": 127, "out": f"cannot start: {exc}", "duration": 0.0, "timed_out": False}
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc.pid)
        try:
            out, _ = proc.communicate(timeout=30)
        except Exception:
            out = b""
    code = 124 if timed_out else proc.returncode
    return {"code": code, "out": (out or b"").decode("utf-8", "replace"), "duration": round(time.time() - start, 2),
            "timed_out": timed_out}


def evidence_env(extra: dict | None = None) -> dict:
    env = dict(os.environ)
    env.update({"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "CI": "1", "NO_COLOR": "1"})
    for k, v in (extra or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = str(v)
    return env


def repair_git_env(env=None) -> list[str]:
    """Drop GIT_CONFIG_KEY_n/VALUE_n pairs with a missing value and renumber the rest.

    Windows cannot hand an empty environment variable to a child process, so a parent that sets
    GIT_CONFIG_VALUE_n="" makes every git command fail with "missing config value". Returns dropped keys."""
    env = os.environ if env is None else env
    try:
        count = int(env.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        return []
    pairs, dropped = [], []
    for i in range(count):
        key, value = env.pop(f"GIT_CONFIG_KEY_{i}", None), env.pop(f"GIT_CONFIG_VALUE_{i}", None)
        if key and value is not None and (value or os.name != "nt"):
            pairs.append((key, value))
        elif key:
            dropped.append(key)
    for i, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    if pairs:
        env["GIT_CONFIG_COUNT"] = str(len(pairs))
    elif "GIT_CONFIG_COUNT" in env:
        del env["GIT_CONFIG_COUNT"]
    return dropped


def git_root(start: Path) -> Path | None:
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=start, capture_output=True, text=True)
        return Path(out.stdout.strip()) if out.returncode == 0 else None
    except OSError:
        return None


# ====================================================================== lean

def find_tool(name: str, explicit: str | None = None) -> str | None:
    if explicit:
        return explicit
    exe = name + (".exe" if os.name == "nt" else "")
    bases = [os.environ.get("FACTORY_LEAN_BIN")]
    if os.environ.get("ELAN_HOME"):
        bases.append(os.path.join(os.environ["ELAN_HOME"], "bin"))
    bases.append(os.path.join(os.path.expanduser("~"), ".elan", "bin"))
    for base in bases:
        if base and Path(base, exe).is_file():
            return str(Path(base, exe))
    return shutil.which(name)


def spec_files(spec_dir: Path) -> list[Path]:
    out = []
    for p in sorted(spec_dir.rglob("*")):
        if p.is_file() and not (set(p.relative_to(spec_dir).parts) & SKIP_DIRS):
            out.append(p)
    return out


AUX_SUFFIXES = {"casesOn", "recOn", "rec", "noConfusion", "noConfusionType", "below", "brecOn", "binductionOn",
                "ibelow", "sizeOf_spec", "injEq", "inj", "ctorIdx", "toCtorIdx", "ctorElim", "ctorElimType"}


def _auxiliary(d: dict) -> bool:
    """Compiler-generated declarations (recursors, noConfusion, ...) are not part of the design."""
    parts = str(d.get("name", "")).split(".")
    return (d.get("kind") in ("ctor", "rec") or parts[-1] in AUX_SUFFIXES
            or parts[-1].startswith(("match_", "proof_", "eq_", "_")))


def _lean_name_array(names: list[str]) -> str:
    return "#[" + ", ".join("`" + n for n in names) + "]"


def _lean_string(path: Path) -> str:
    return json.dumps(str(path).replace("\\", "/"))


def parse_messages(output: str, rename: dict[str, str], line_offset: int, footer_from: int) -> tuple[list, list]:
    errors: list[dict] = []
    warnings: list[dict] = []
    cur = None
    for raw in output.splitlines():
        m = MSG_RX.match(raw)
        if m:
            fname = m.group("file").replace("\\", "/")
            line = int(m.group("line"))
            src = rename.get(Path(fname).name, fname)
            if src.endswith("<factory-check>") or (footer_from and line >= footer_from and src != fname):
                src, line = "<factory-check>", line
            else:
                line -= line_offset
            cur = {"file": src, "line": line, "col": int(m.group("col")), "severity": m.group("sev"), "message": m.group("msg")}
            if cur["severity"] == "error":
                errors.append(cur)
            elif cur["severity"] == "warning":
                warnings.append(cur)
        elif cur is not None and raw.strip():
            cur["message"] += "\n" + raw
    return errors, warnings


def lean_check(spec_dir, main: str = "Spec.lean", roots: list[str] | None = None, timeout: float = 900,
               work_dir=None, lean: str | None = None, lake: str | None = None) -> dict:
    """Kernel-check the spec and return a report of every user declaration (kind, doc, axioms, uses)."""
    spec_dir = Path(spec_dir)
    start = time.time()
    lean_bin, lake_bin = find_tool("lean", lean), find_tool("lake", lake)
    result = {"ok": False, "errors": [], "warnings": [], "decls": [], "version": None, "mode": None,
              "duration": 0.0, "output": ""}
    if not lean_bin:
        result["errors"].append({"file": "", "line": 0, "col": 0, "severity": "error",
                                 "message": "lean not found (install elan, or set ELAN_HOME / FACTORY_LEAN_BIN)"})
        return result
    ver = run([lean_bin, "--version"], cwd=spec_dir if spec_dir.is_dir() else Path.cwd(), timeout=300)
    result["version"] = ver["out"].strip().splitlines()[0] if ver["out"].strip() else None
    if not (spec_dir / main).is_file() and not any((spec_dir / f).is_file() for f in ("lakefile.toml", "lakefile.lean")):
        result["errors"].append({"file": main, "line": 0, "col": 0, "severity": "error", "message": f"spec file {main} not found"})
        return result
    work = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="leancheck-"))
    work.mkdir(parents=True, exist_ok=True)
    report = work / "lean-report.json"
    if report.exists():
        report.unlink()
    lake_mode = any((spec_dir / f).is_file() for f in ("lakefile.toml", "lakefile.lean"))
    roots = roots or [Path(main).stem]
    footer = LEAN_FOOTER.replace("@@ROOTS@@", _lean_name_array(roots)).replace("@@REPORT@@", _lean_string(report))
    outputs = []
    if lake_mode:
        result["mode"] = "lake"
        if not lake_bin:
            result["errors"].append({"file": "", "line": 0, "col": 0, "severity": "error", "message": "lake not found"})
            return result
        build = run([lake_bin, "build"], cwd=spec_dir, timeout=timeout)
        outputs.append(build["out"])
        if build["code"] != 0:
            errs, warns = parse_messages(build["out"], {}, 0, 0)
            result["errors"] = errs or [{"file": "", "line": 0, "col": 0, "severity": "error",
                                         "message": "lake build failed:\n" + tail(build["out"], 4000)}]
            result["warnings"] = warns
            result["output"] = tail(build["out"], 8000)
            result["duration"] = round(time.time() - start, 2)
            return result
        check = work / "FactoryCheck.lean"
        check.write_text("import Lean\n" + "".join(f"import {r}\n" for r in roots) + footer, encoding="utf-8")
        res = run([lake_bin, "env", lean_bin, str(check)], cwd=spec_dir, timeout=timeout)
        rename, offset, footer_from = {"FactoryCheck.lean": "<factory-check>"}, 0, 0
    else:
        result["mode"] = "file"
        src = (spec_dir / main).read_text(encoding="utf-8-sig")
        check = work / Path(main).name
        check.write_text("import Lean\n" + src.rstrip() + "\n" + footer, encoding="utf-8")
        res = run([lean_bin, str(check)], cwd=spec_dir, timeout=timeout)
        rename = {Path(main).name: main.replace("\\", "/")}
        offset, footer_from = 1, src.rstrip().count("\n") + 3
    outputs.append(res["out"])
    errs, warns = parse_messages(res["out"], rename, offset, footer_from)
    if res["timed_out"]:
        errs.append({"file": "", "line": 0, "col": 0, "severity": "error", "message": f"lean timed out after {timeout}s"})
    result["errors"], result["warnings"] = errs, warns
    decls = read_json(report, None)
    if decls is None and not errs:
        result["errors"].append({"file": "<factory-check>", "line": 0, "col": 0, "severity": "error",
                                 "message": "lean produced no report:\n" + tail(res["out"], 3000)})
    decls = [d for d in decls or [] if not _auxiliary(d)]
    result["decls"] = sorted(decls, key=lambda d: (d.get("line") or 0, d.get("name")))
    result["ok"] = res["code"] == 0 and not result["errors"] and decls is not None
    result["output"] = tail("\n".join(outputs), 8000)
    result["duration"] = round(time.time() - start, 2)
    return result


# ====================================================================== plan analysis

def _ids(design: dict, key: str) -> list[dict]:
    return [x for x in (design.get(key) or []) if isinstance(x, dict) and x.get("id")]


def _closure(name: str, uses: dict[str, list[str]]) -> set[str]:
    seen, stack = set(), [name]
    while stack:
        n = stack.pop()
        for u in uses.get(n, []):
            if u not in seen:
                seen.add(u)
                stack.append(u)
    return seen


def analyze(design: dict, plan: dict, lean: dict, allow_native: bool = False, extra_axioms: list[str] | None = None) -> dict:
    """Map Lean declarations onto the design ids and find every logical hole."""
    errors: list[str] = []
    decls = {d["name"]: d for d in lean.get("decls") or []}
    uses = {n: d.get("uses") or [] for n, d in decls.items()}
    lean_map = plan.get("lean_map") or {}
    reqs, asms, decs = _ids(design, "requirements"), _ids(design, "assumptions"), _ids(design, "decisions")
    known = {x["id"] for x in reqs + asms + decs}
    for key in lean_map:
        if key not in known:
            errors.append(f"lean_map references unknown design id {key}")
    axiom_owner: dict[str, str] = {}
    for a in asms:
        for name in lean_map.get(a["id"]) or []:
            d = decls.get(name)
            if not d:
                errors.append(f"{a['id']}: Lean axiom {name} not found in the spec")
            elif d["kind"] != "axiom":
                errors.append(f"{a['id']}: {name} must be an `axiom` (it is a {d['kind']})")
            else:
                axiom_owner[name] = a["id"]
    allowed = STANDARD_AXIOMS | set(extra_axioms or []) | (NATIVE_AXIOMS if allow_native else set())
    for name, d in decls.items():
        if d["kind"] == "axiom":
            if name not in axiom_owner:
                hint = ("; it is not a proposition: declare uninterpreted implementation symbols with `opaque`, "
                        "not `axiom`" if d.get("prop") is False else "")
                errors.append(f"axiom {name} (line {d.get('line')}) is not mapped to any design assumption in lean_map; "
                              f"hidden assumptions are not allowed{hint}")
            if d.get("false_axiom"):
                errors.append(f"axiom {name} asserts False; the spec would prove anything")
    theorems: dict[str, dict] = {}

    def theorem_info(name: str) -> dict:
        if name in theorems:
            return theorems[name]
        d = decls.get(name)
        info = {"name": name, "ok": False, "problems": [], "axioms": [], "assumptions": [], "line": None,
                "type": None, "doc": None, "trusted_core": []}
        if not d:
            info["problems"].append("not found in spec")
        elif d["kind"] != "theorem":
            info["problems"].append(f"is a {d['kind']}, expected theorem")
        else:
            axs = d.get("axioms") or []
            info.update(line=d.get("line"), type=d.get("type"), doc=d.get("doc"), axioms=axs)
            if set(axs) & SORRY_AXIOMS:
                info["problems"].append("uses sorry")
            bad = [a for a in axs if a not in allowed and a not in axiom_owner and a not in SORRY_AXIOMS]
            if bad:
                info["problems"].append("depends on disallowed axioms: " + ", ".join(bad))
            info["assumptions"] = sorted({axiom_owner[a] for a in axs if a in axiom_owner})
            info["trusted_core"] = sorted(a for a in axs if a in STANDARD_AXIOMS | NATIVE_AXIOMS)
            info["ok"] = not info["problems"]
        theorems[name] = info
        return info

    requirements = {}
    for r in reqs:
        names = lean_map.get(r["id"]) or []
        infos = [theorem_info(n) for n in names]
        for i in infos:
            for p in i["problems"]:
                errors.append(f"{r['id']}: theorem {i['name']} {p}")
        requirements[r["id"]] = {"theorems": names,
                                 "assumptions": sorted({a for i in infos for a in i["assumptions"]})}
    decisions = {}
    thm_names = [n for n, d in decls.items() if d["kind"] == "theorem"]
    for dec in decs:
        names = lean_map.get(dec["id"]) or []
        for n in names:
            if n not in decls:
                errors.append(f"{dec['id']}: Lean definition {n} not found in the spec")
        used_by = sorted(t for t in thm_names if set(names) & (_closure(t, uses) | {t}))
        for t in used_by:
            theorem_info(t)
        decisions[dec["id"]] = {"lean": names, "theorems": used_by}
    return {"errors": errors, "theorems": theorems, "requirements": requirements, "decisions": decisions,
            "axiom_owner": axiom_owner}


def validate_plan(design: dict, plan: dict, lean: dict, repo: Path, *, allow_manual: bool = False,
                  allow_trusted: bool = True, allow_native: bool = False, require_theorem_for=("must",),
                  extra_axioms: list[str] | None = None) -> tuple[list[str], list[str], dict]:
    """Return (errors, warnings, analysis). Errors make the plan unacceptable."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(design, dict):
        return ["design.json is missing or invalid"], warnings, {}
    if not isinstance(plan, dict):
        return ["verification-plan.json is missing or invalid"], warnings, {}
    reqs, asms, decs = _ids(design, "requirements"), _ids(design, "assumptions"), _ids(design, "decisions")
    all_ids = [x["id"] for x in reqs + asms + decs]
    if len(set(all_ids)) != len(all_ids):
        errors.append("design ids must be unique across requirements, assumptions and decisions")
    if not reqs:
        errors.append("design.json has no requirements")
    if not asms:
        warnings.append("design.json lists no assumptions; every design rests on some, state them explicitly")
    if not decs:
        warnings.append("design.json lists no decisions")
    for a in asms:
        if a.get("category") not in ASSUMPTION_CATEGORIES:
            errors.append(f"{a['id']}: category must be one of {sorted(ASSUMPTION_CATEGORIES)}")
    if not lean.get("ok"):
        for e in lean.get("errors") or []:
            errors.append(f"Lean {e.get('file')}:{e.get('line')}: {e.get('message')}")
        if not lean.get("errors"):
            errors.append("Lean check failed")
    analysis = analyze(design, plan, lean, allow_native, extra_axioms) if lean.get("ok") else {}
    errors += analysis.get("errors", [])
    if lean.get("ok") and not analysis.get("theorems"):
        errors.append("the Lean spec proves no mapped theorem; map at least one requirement to a theorem")

    evidence = plan.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        errors.append("plan.evidence must be a non-empty list")
        evidence = []
    services = {s.get("id") for s in plan.get("services") or [] if isinstance(s, dict)}
    for s in plan.get("services") or []:
        if not isinstance(s, dict) or not s.get("id") or not s.get("command"):
            errors.append("each service needs id and command")
        elif not (s.get("ready_url") or s.get("ready_regex") or s.get("ready_port")):
            warnings.append(f"service {s['id']}: no readiness probe (ready_url/ready_regex/ready_port)")
    seen: set[str] = set()
    targets: dict[str, list[str]] = {}
    for idx, e in enumerate(evidence):
        label = f"evidence[{idx}] {e.get('id', '?') if isinstance(e, dict) else '?'}"
        if not isinstance(e, dict):
            errors.append(f"{label}: must be an object")
            continue
        eid = e.get("id")
        if not eid or eid in seen or eid in all_ids:
            errors.append(f"{label}: id missing, duplicated or clashing with a design id")
        seen.add(eid)
        kind = e.get("kind")
        if kind not in EVIDENCE_KINDS:
            errors.append(f"{label}: kind must be one of {sorted(EVIDENCE_KINDS)}")
        if kind == "manual" and not allow_manual:
            errors.append(f"{label}: manual evidence is not allowed; make it executable")
        for t in e.get("validates") or []:
            if t not in all_ids:
                errors.append(f"{label}: validates unknown id {t}")
            targets.setdefault(t, []).append(eid)
        if not e.get("validates"):
            errors.append(f"{label}: validates must list the design ids it provides evidence for")
        if kind != "manual":
            cmd = e.get("command")
            if not cmd or not isinstance(cmd, (str, list)):
                errors.append(f"{label}: command must be a non-empty string or argv list")
            cwd = e.get("cwd", ".")
            if not _rel_ok(cwd) or not (repo / cwd).is_dir():
                errors.append(f"{label}: cwd '{cwd}' must be an existing repo-relative dir")
        rx = e.get("expect_output_regex")
        if rx:
            try:
                re.compile(rx)
            except re.error as exc:
                errors.append(f"{label}: invalid expect_output_regex: {exc}")
        elif kind in ("unit", "property", "differential", "integration", "regression"):
            warnings.append(f"{label}: no expect_output_regex; a test runner that collects nothing could pass silently")
        if e.get("expect_baseline", "fail") not in BASELINES:
            errors.append(f"{label}: expect_baseline must be fail|pass|any")
        for svc in e.get("services") or []:
            if svc not in services:
                errors.append(f"{label}: unknown service {svc}")
        for f in e.get("files") or []:
            if not _rel_ok(f) or not (repo / f).is_file():
                errors.append(f"{label}: evidence file missing or not repo-relative: {f}")
    trusted = plan.get("trusted") or {}
    waivers = plan.get("waivers") or {}
    for a in asms:
        if not targets.get(a["id"]):
            if a["id"] in trusted and allow_trusted:
                warnings.append(f"{a['id']} is trusted without evidence: {trusted[a['id']]}")
            else:
                errors.append(f"assumption {a['id']} has no evidence (add a check that validates it"
                              + (", or justify it under plan.trusted)" if allow_trusted else ")"))
        if a.get("category") == "environment":
            for eid in targets.get(a["id"], []):
                e = next((x for x in evidence if isinstance(x, dict) and x.get("id") == eid), {})
                if e.get("expect_baseline", "fail") == "fail":
                    warnings.append(f"{eid}: validates environment assumption {a['id']}; such checks usually hold "
                                    f"before the change (expect_baseline 'pass' falsifies a wrong assumption early)")
    for d in decs:
        dinfo = analysis.get("decisions", {}).get(d["id"], {})
        if not targets.get(d["id"]) and not dinfo.get("theorems"):
            errors.append(f"decision {d['id']} is neither used by a checked theorem nor validated by evidence")
    for r in reqs:
        prio = r.get("priority", "must")
        rinfo = analysis.get("requirements", {}).get(r["id"], {})
        has_thm = bool(rinfo.get("theorems"))
        if not has_thm and prio in require_theorem_for and r["id"] not in waivers:
            errors.append(f"requirement {r['id']} ({prio}) has no Lean theorem in lean_map "
                          f"(prove it, or justify under plan.waivers)")
        if not has_thm and not targets.get(r["id"]):
            (errors if prio in ("must", "should") else warnings).append(
                f"requirement {r['id']} ({prio}) has neither a theorem nor evidence")
        if has_thm and not targets.get(r["id"]) and not rinfo.get("assumptions"):
            (errors if prio in ("must", "should") else warnings).append(
                f"requirement {r['id']}: its theorem uses no assumption and no evidence validates it, so nothing links "
                f"the proof to the implementation (add a conformance assumption or direct evidence)")
    for f in plan.get("support_files") or []:
        if not _rel_ok(f) or not (repo / f).is_file():
            errors.append(f"support file missing or not repo-relative: {f}")
    return errors, warnings, analysis


def _rel_ok(rel: str) -> bool:
    rel = str(rel).replace("\\", "/")
    return bool(rel) and not rel.startswith("/") and ":" not in rel and ".." not in rel.split("/")


# ====================================================================== services & sandbox

class Service:
    def __init__(self, spec: dict, cwd: Path, log_dir: Path, env: dict):
        self.spec, self.cwd, self.env = spec, cwd, env
        self.log_path = log_dir / f"service-{spec['id']}.log"
        self.proc = None
        self.error = None

    def start(self) -> bool:
        s = self.spec
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "wb")
        cmd = s["command"]
        try:
            self.proc = subprocess.Popen(cmd, shell=isinstance(cmd, str), cwd=str(self.cwd / s.get("cwd", ".")),
                                         env=evidence_env({**self.env, **(s.get("env") or {})}), stdin=subprocess.DEVNULL,
                                         stdout=log, stderr=subprocess.STDOUT, **_popen_kw())
        except OSError as exc:
            self.error = f"cannot start: {exc}"
            return False
        deadline = time.time() + float(s.get("timeout_sec", 60))
        while time.time() < deadline:
            if self.proc.poll() is not None:
                self.error = f"exited with {self.proc.returncode} before becoming ready"
                return False
            if self._ready():
                return True
            time.sleep(0.5)
        self.error = f"not ready after {s.get('timeout_sec', 60)}s"
        return False

    def _ready(self) -> bool:
        s = self.spec
        if s.get("ready_url"):
            try:
                with urllib.request.urlopen(s["ready_url"], timeout=2) as r:
                    return r.status < 500
            except urllib.error.HTTPError as exc:
                return exc.code < 500
            except Exception:
                return False
        if s.get("ready_port"):
            try:
                with socket.create_connection((s.get("ready_host", "127.0.0.1"), int(s["ready_port"])), timeout=1):
                    return True
            except OSError:
                return False
        if s.get("ready_regex"):
            try:
                text = self.log_path.read_bytes().decode("utf-8", "replace")
            except OSError:
                return False
            return re.search(s["ready_regex"], text, re.M) is not None
        time.sleep(float(s.get("warmup_sec", 2)))
        return True

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            kill_tree(self.proc.pid)
            try:
                self.proc.wait(timeout=15)
            except Exception:
                pass

    def log_tail(self, n: int = 1500) -> str:
        try:
            return tail(self.log_path.read_bytes().decode("utf-8", "replace"), n)
        except OSError:
            return ""


def export_sandbox(repo: Path, dest: Path, working: bool = False) -> Path:
    """Clean checkout of HEAD (tracked files only): what a fresh user/CI would get.
    working=True copies the working tree instead (tracked + untracked, minus ignored) for pre-commit self-checks."""
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    if working:
        listing = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard"], cwd=repo,
                                 capture_output=True, check=True).stdout.decode("utf-8", "replace")
        for rel in filter(None, listing.split("\0")):
            src = repo / rel
            if src.is_file():
                (dest / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest / rel)
        return dest
    data = subprocess.run(["git", "archive", "--format=tar", "HEAD"], cwd=repo, capture_output=True, check=True).stdout
    with tarfile.open(fileobj=__import__("io").BytesIO(data)) as tar:
        try:
            tar.extractall(dest, filter="data")
        except TypeError:
            tar.extractall(dest)
    return dest


# ====================================================================== evidence

def check_result(e: dict, res: dict, tail_chars: int, location: str) -> dict:
    out = res["out"]
    passed = res["code"] == int(e.get("expect_exit", 0)) and not res["timed_out"]
    regex_ok = None
    if e.get("expect_output_regex"):
        regex_ok = re.search(e["expect_output_regex"], out, re.M) is not None
        passed = passed and regex_ok
    cmd = e.get("command")
    return {"id": e["id"], "kind": e.get("kind"), "command": cmd if isinstance(cmd, str) else " ".join(cmd or []),
            "location": location, "exit_code": res["code"], "passed": passed, "timed_out": res["timed_out"],
            "regex_ok": regex_ok, "duration": res["duration"], "output_sha256": digest_bytes(out.encode("utf-8")),
            "output_tail": tail(out, tail_chars)}


def run_evidence(plan: dict, repo: Path, *, sandbox_root: Path | None = None, log_dir: Path | None = None,
                 default_timeout: float = 600, tail_chars: int = 3000, only: list[str] | None = None,
                 env: dict | None = None, echo=None, working: bool = False) -> dict[str, dict]:
    """Run setup, services and every evidence check. Returns id -> result."""
    env = env or {}
    log_dir = log_dir or Path(tempfile.mkdtemp(prefix="evidence-logs-"))
    items = [e for e in plan.get("evidence") or [] if isinstance(e, dict) and e.get("kind") != "manual"
             and (only is None or e.get("id") in only)]
    results: dict[str, dict] = {}
    locations = {"repo": repo}
    if any(e.get("sandbox") for e in items) or any(s.get("sandbox") for s in plan.get("services") or []):
        root = sandbox_root or Path(tempfile.mkdtemp(prefix="sandbox-"))
        try:
            locations["sandbox"] = export_sandbox(repo, root / "checkout", working)
        except Exception as exc:
            for e in items:
                if e.get("sandbox"):
                    results[e["id"]] = check_result(e, {"code": 125, "out": f"sandbox export failed: {exc}",
                                                        "duration": 0, "timed_out": False}, tail_chars, "sandbox")
            items = [e for e in items if not e.get("sandbox")]
    setup_failed: dict[str, str] = {}
    for loc, cwd in locations.items():
        for s in plan.get("setup") or []:
            if loc == "sandbox" or not s.get("sandbox_only"):
                res = run(s["command"], cwd / s.get("cwd", "."), evidence_env({**env, **(s.get("env") or {})}),
                          float(s.get("timeout_sec") or default_timeout))
                if echo:
                    echo(f"setup[{loc}] {s.get('id', s['command'])}: exit {res['code']}")
                if res["code"] != 0:
                    setup_failed[loc] = f"setup '{s.get('id', s['command'])}' failed (exit {res['code']}):\n{tail(res['out'], 2000)}"
                    break
    running: dict[str, Service] = {}
    svc_specs = {s["id"]: s for s in plan.get("services") or [] if isinstance(s, dict) and s.get("id")}
    try:
        for e in items:
            loc = "sandbox" if e.get("sandbox") else "repo"
            if loc in setup_failed:
                results[e["id"]] = check_result(e, {"code": 125, "out": setup_failed[loc], "duration": 0,
                                                    "timed_out": False}, tail_chars, loc)
                continue
            svc_error = None
            for sid in e.get("services") or []:
                if sid not in running:
                    spec = svc_specs.get(sid, {"id": sid, "command": "false"})
                    svc = Service(spec, locations["sandbox" if spec.get("sandbox") and "sandbox" in locations else "repo"],
                                  log_dir, env)
                    svc.start()
                    running[sid] = svc
                if running[sid].error:
                    svc_error = f"service {sid} {running[sid].error}\n{running[sid].log_tail()}"
            if svc_error:
                res = {"code": 125, "out": svc_error, "duration": 0, "timed_out": False}
            else:
                res = run(e["command"], locations[loc] / e.get("cwd", "."), evidence_env({**env, **(e.get("env") or {})}),
                          float(e.get("timeout_sec") or default_timeout))
            results[e["id"]] = check_result(e, res, tail_chars, loc)
            if echo:
                r = results[e["id"]]
                echo(f"{'PASS' if r['passed'] else 'FAIL'} {e['id']} [{e.get('kind')}] {r['duration']}s {e.get('title', '')}")
    finally:
        for svc in running.values():
            svc.stop()
    return results


# ====================================================================== statuses

def evaluate(design: dict, plan: dict, analysis: dict, results: dict | None, lean_ok: bool) -> dict:
    """Derive the status of every assumption, decision and requirement from Lean + evidence results."""
    evidence = [e for e in plan.get("evidence") or [] if isinstance(e, dict)]
    by_target: dict[str, list[str]] = {}
    for e in evidence:
        for t in e.get("validates") or []:
            by_target.setdefault(t, []).append(e["id"])
    trusted = plan.get("trusted") or {}
    waivers = plan.get("waivers") or {}
    theorems = analysis.get("theorems") or {}

    def ev(ids: list[str]) -> str:
        if not ids:
            return "none"
        if results is None:
            return "planned"
        rs = [results.get(i) for i in ids]
        if any(r is None for r in rs):
            return "fail"
        return "pass" if all(r["passed"] for r in rs) else "fail"

    asm = {}
    for a in _ids(design, "assumptions"):
        st = ev(by_target.get(a["id"], []))
        status = {"fail": "violated", "pass": "validated", "planned": "planned"}.get(st)
        if status is None:
            status = "trusted" if a["id"] in trusted else "unvalidated"
        asm[a["id"]] = {"status": status, "evidence": by_target.get(a["id"], []), "category": a.get("category"),
                        "lean": (plan.get("lean_map") or {}).get(a["id"], []), "trusted": trusted.get(a["id"])}
    dec = {}
    for d in _ids(design, "decisions"):
        info = (analysis.get("decisions") or {}).get(d["id"], {"lean": [], "theorems": []})
        thm_ok = lean_ok and all(theorems.get(t, {}).get("ok") for t in info["theorems"])
        st = ev(by_target.get(d["id"], []))
        if not thm_ok or st == "fail":
            status = "failed"
        elif st == "planned":
            status = "planned"
        elif info["theorems"] and st in ("pass", "none"):
            status = "proved" if st == "none" else "proved+tested"
        elif st == "pass":
            status = "tested"
        else:
            status = "unverified"
        dec[d["id"]] = {"status": status, "evidence": by_target.get(d["id"], []), **info}
    req = {}
    for r in _ids(design, "requirements"):
        info = (analysis.get("requirements") or {}).get(r["id"], {"theorems": [], "assumptions": []})
        thms = info["theorems"]
        thm_ok = lean_ok and all(theorems.get(t, {}).get("ok") for t in thms)
        deps = info["assumptions"]
        dep_status = {a: asm.get(a, {}).get("status", "unvalidated") for a in deps}
        st = ev(by_target.get(r["id"], []))
        relies_on = sorted(a for a, s in dep_status.items() if s == "trusted")
        if (thms and not thm_ok) or st == "fail" or "violated" in dep_status.values():
            status = "failed"
        elif results is None:
            status = "planned"
        elif thms and all(s in ("validated", "trusted") for s in dep_status.values()) and (deps or st == "pass"):
            status = "proved" if not relies_on else "proved-trusting"
        elif not thms and st == "pass":
            status = "tested"
        else:
            status = "unverified"
        req[r["id"]] = {"status": status, "priority": r.get("priority", "must"), "theorems": thms,
                        "assumptions": dep_status, "evidence": by_target.get(r["id"], []), "relies_on_trusted": relies_on,
                        "waiver": waivers.get(r["id"])}
    ok_states = {"proved", "proved-trusting", "tested"}
    all_ev_pass = results is not None and all(r["passed"] for r in results.values())
    verdict = (results is not None and lean_ok and all_ev_pass
               and all(v["status"] in ok_states for v in req.values() if v["priority"] in ("must", "should"))
               and not any(v["status"] == "violated" for v in asm.values())
               and not any(v["status"] == "failed" for v in dec.values()))
    return {"verdict": "pass" if verdict else "fail", "requirements": req, "assumptions": asm, "decisions": dec}


def falsified_environment(design: dict, status: dict) -> list[str]:
    cats = {a["id"]: a.get("category") for a in _ids(design, "assumptions")}
    return [a for a, v in status.get("assumptions", {}).items()
            if v["status"] == "violated" and cats.get(a) in ("environment", "domain")]


# ====================================================================== lock

def lock_targets(plan: dict, docs_rel: str, spec_dir_rel: str, repo: Path) -> list[str]:
    files = [f"{docs_rel}/{DESIGN_FILE}", f"{docs_rel}/{PLAN_FILE}"]
    spec_dir = repo / spec_dir_rel
    if spec_dir.is_dir():
        files += [p.relative_to(repo).as_posix() for p in spec_files(spec_dir)]
    for e in plan.get("evidence") or []:
        files += [str(f).replace("\\", "/") for f in (e.get("files") or [])]
    files += [str(f).replace("\\", "/") for f in plan.get("support_files") or []]
    return sorted(set(files))


def check_lock(lock: dict, repo: Path) -> list[dict]:
    bad = []
    for rel, expected in (lock.get("files") or {}).items():
        actual = digest_file(repo / rel)
        if actual != expected:
            bad.append({"file": rel, "expected": expected, "actual": actual})
    return bad


# ====================================================================== reproduce (PR reviewers)

def _print_lean(lean: dict) -> None:
    print(f"   {lean.get('version')} ({lean.get('mode')}, {lean.get('duration')}s)")
    for e in lean.get("errors") or []:
        print(f"   ERROR {e.get('file')}:{e.get('line')}: {e.get('message')}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Re-run the software-factory proof for this change.")
    ap.add_argument("--no-lean", action="store_true", help="skip the Lean kernel check")
    ap.add_argument("--no-evidence", action="store_true", help="skip running evidence checks")
    ap.add_argument("--only", nargs="*", help="run only these evidence ids")
    ap.add_argument("--dir", default=str(Path(__file__).resolve().parent), help="docs/factory/<run> directory")
    args = ap.parse_args(argv)
    repair_git_env()
    here = Path(args.dir).resolve()
    repo = git_root(here) or here.parents[2]
    design = read_json(here / DESIGN_FILE, {})
    plan = read_json(here / PLAN_FILE, {})
    lock = read_json(here / LOCK_FILE, {})
    expected = read_json(here / PROOF_JSON, {})
    ok = True
    print("== 1. lock (plan, spec and checks unchanged since they were frozen before implementation)")
    bad = check_lock(lock, repo)
    for rel in lock.get("files") or {}:
        good = rel not in {b["file"] for b in bad}
        print(("   OK   " if good else "   BAD  ") + rel)
    ok = ok and not bad
    fc = lock.get("freeze_commit")
    if fc:
        anc = subprocess.run(["git", "merge-base", "--is-ancestor", fc, "HEAD"], cwd=repo).returncode == 0
        print(("   OK   " if anc else "   BAD  ") + f"freeze commit {fc[:12]} is an ancestor of HEAD")
        ok = ok and anc
    spec = plan.get("spec") or {}
    spec_dir = here / spec.get("dir", "spec")
    lean = {"ok": True, "decls": expected.get("lean", {}).get("decls", [])}
    if not args.no_lean:
        print("== 2. Lean kernel check of the design argument")
        lean = lean_check(spec_dir, spec.get("main", "Spec.lean"), spec.get("roots"))
        _print_lean(lean)
        ok = ok and lean["ok"]
    errors, _warnings, analysis = validate_plan(design, plan, lean, repo,
                                                allow_manual=True, allow_trusted=True,
                                                allow_native=bool(expected.get("policy", {}).get("allow_native")),
                                                extra_axioms=expected.get("policy", {}).get("extra_axioms"))
    for name, t in (analysis.get("theorems") or {}).items():
        exp = ((expected.get("lean") or {}).get("theorems") or {}).get(name)
        same = exp is None or sorted(exp.get("axioms", [])) == sorted(t["axioms"])
        print(f"   {'OK  ' if t['ok'] and same else 'BAD '} {name}: assumptions {', '.join(t['assumptions']) or '-'}"
              + ("" if same else "  (axiom set differs from proof.json)"))
        ok = ok and t["ok"] and same
    for e in errors:
        print(f"   PLAN {e}")
    results = None
    if not args.no_evidence:
        print("== 3. evidence")
        results = run_evidence(plan, repo, only=args.only, echo=lambda m: print("   " + m))
    status = evaluate(design, plan, analysis, results, lean.get("ok", False))
    print("== 4. status")
    for group in ("assumptions", "decisions", "requirements"):
        for k, v in status[group].items():
            print(f"   {k:<6} {v['status']}")
    if results is not None:
        ok = ok and status["verdict"] == "pass"
    print("RESULT: " + ("PROOF REPRODUCED" if ok else "VERIFICATION FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
