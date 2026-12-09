#!/usr/bin/env python3
"""software-factory proof kit (stdlib only).

The factory imports this module; `sf reproduce` re-runs exactly the same checks on a run's worktree:

  1. Lean 4 kernel-checks the design argument: requirements are theorems, decisions are definitions and
     assumptions are axioms. Lean itself reports, per mapped name, its type, whether it is a proof and its axiom
     closure (`#print axioms`), which is exactly the set of design assumptions a theorem depends on (plus any
     `sorry` or undeclared axiom).
  2. Executable evidence (unit, property, differential, integration, e2e, api, browser, usage, ...) validates
     every assumption, decision and requirement against the real implementation.
  3. Statuses follow mechanically: a requirement is *proved* only if its theorem checks and every assumption it
     depends on is validated by passing evidence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STANDARD_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
EVIDENCE_KINDS = {
    "unit": "unit test of one function/class",
    "property": "property-based / generative test over many inputs",
    "differential": "implementation compared against the executable Lean model or a reference",
    "integration": "several real components together (fs, db, network stubs)",
    "e2e": "end-to-end flow, normally in a clean sandbox copy",
    "api": "HTTP/gRPC/CLI contract test (the command starts and stops any server it needs)",
    "browser": "browser automation (e.g. Playwright) against a running app",
    "usage": "real-world usage scenario: drive the software like a user on realistic inputs",
    "performance": "benchmark / load test with explicit thresholds",
    "static": "build, type-check, lint, compile",
    "security": "security scan or negative/abuse tests",
    "regression": "pre-existing test suite still passes",
}
BASELINES = {"fail", "pass", "any"}
ASSUMPTION_CATEGORIES = {"environment", "domain", "implementation"}
PRIORITIES = {"must", "should", "could"}
WORK_KINDS = ("feature", "fix", "refactor", "perf", "docs", "chore")  # how the PR presents the change
OK_REQ = {"proved", "proved-trusting", "tested"}
DESIGN_FILE, PLAN_FILE, LOCK_FILE, PROOF_JSON = "design.json", "verification-plan.json", "verification.lock.json", "proof.json"
SKIP_DIRS = {".lake", "build", "__pycache__", ".git"}


# ====================================================================== helpers

def read_json(path, default=None):
    try:  # utf-8-sig: Windows PowerShell writes JSON with a BOM
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def digest_file(path) -> str | None:
    """sha256 with LF line endings for text, so autocrlf checkouts verify identically."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    return hashlib.sha256(data if b"\0" in data else data.replace(b"\r\n", b"\n")).hexdigest()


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


def run(cmd, cwd, env=None, timeout: float = 600, stdin: bytes | None = None) -> dict:
    """Run a shell string or argv list with combined output; the process tree is killed on timeout."""
    start = time.time()
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    try:
        proc = subprocess.Popen(cmd, shell=isinstance(cmd, str), cwd=str(cwd), env=env,
                                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **group)
    except OSError as exc:
        return {"code": 127, "out": f"cannot start: {exc}", "duration": 0.0, "timed_out": False}
    timed_out = False
    try:
        out, _ = proc.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc.pid)
        out, _ = proc.communicate()
    return {"code": 124 if timed_out else proc.returncode, "out": (out or b"").decode("utf-8", "replace"),
            "duration": round(time.time() - start, 2), "timed_out": timed_out}


def repair_git_env(env=None) -> list[str]:
    """Drop GIT_CONFIG_KEY_n/VALUE_n pairs whose value is missing and renumber the rest.

    Windows cannot pass an empty environment variable to a child, so a parent that sets GIT_CONFIG_VALUE_n=""
    makes every git command fail with "missing config value". Returns the dropped keys."""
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
    else:
        env.pop("GIT_CONFIG_COUNT", None)
    return dropped


def find_tool(name: str, explicit: str | None = None) -> str | None:
    if explicit:
        return explicit
    exe = name + (".exe" if os.name == "nt" else "")
    bases = [os.environ.get("FACTORY_LEAN_BIN"), os.environ.get("ELAN_HOME") and os.path.join(os.environ["ELAN_HOME"], "bin"),
             os.path.join(os.path.expanduser("~"), ".elan", "bin")]
    for base in bases:
        if base and Path(base, exe).is_file():
            return str(Path(base, exe))
    return shutil.which(name)


def ids(design: dict, key: str) -> list[dict]:
    return [x for x in (design.get(key) or []) if isinstance(x, dict) and x.get("id")]


def rel_ok(rel) -> bool:
    rel = str(rel).replace("\\", "/")
    return bool(rel) and not rel.startswith("/") and ":" not in rel and ".." not in rel.split("/")


# ====================================================================== lean

def lean_check(spec_dir, main: str = "Spec.lean", names=(), timeout: float = 900, lean: str | None = None) -> dict:
    """Kernel-check the spec, then let Lean answer three questions about every mapped name:
    `#print axioms N` (its axiom closure), `#check @N` (its type) and `type_of% @N : Prop` (is it a proof?)."""
    start = time.time()
    result = {"ok": False, "version": None, "errors": [], "decls": {}, "duration": 0.0}
    lean_bin, path = find_tool("lean", lean), Path(spec_dir) / main
    if not lean_bin:
        result["errors"].append("lean not found (install elan, or set ELAN_HOME / FACTORY_LEAN_BIN)")
        return result
    if not path.is_file():
        result["errors"].append(f"spec file {main} not found")
        return result
    version = run([lean_bin, "--version"], cwd=path.parent, timeout=300)["out"].strip()
    result["version"] = version.splitlines()[-1] if version else None
    src = path.read_text(encoding="utf-8-sig").rstrip() + "\n"
    first, footer, where = src.count("\n") + 1, [], {}
    for n in names:
        for probe, cmd in (("axioms", f"#print axioms {n}"), ("type", f"#check @{n}"),
                           ("prop", f"example : Prop := type_of% @{n}")):
            where[first + len(footer)] = (n, probe)
            footer.append(cmd)
    # stdin, not a temp copy: diagnostics then carry the spec's own line numbers
    out = run([lean_bin, "--stdin", "--json"], cwd=path.parent, timeout=timeout,
              stdin=(src + "\n".join(footer) + "\n").encode("utf-8"))
    decls = {n: {"found": True, "proof": True, "type": None, "axioms": []} for n in names}
    messages = 0
    for line in out["out"].splitlines():
        try:
            m = json.loads(line)
            ln, sev, data = m["pos"]["line"], m["severity"], str(m["data"]).strip()
        except (ValueError, KeyError, TypeError):
            continue
        messages += 1
        if ln in where:
            name, probe = where[ln]
            d = decls[name]
            if sev == "error":
                d["proof" if probe == "prop" else "found"] = False
            elif probe == "axioms":
                found = re.search(r"depends on axioms: \[(.*)\]", data, re.S)
                d["axioms"] = sorted(a.strip() for a in found.group(1).split(",")) if found else []
            elif probe == "type":
                d["type"] = data.split(" : ", 1)[-1]
        elif sev == "error" or (sev == "warning" and "sorry" in data):
            result["errors"].append(f"{main}:{ln}: {data}")
    if out["timed_out"]:
        result["errors"].append(f"lean timed out after {timeout}s")
    elif out["code"] != 0 and not messages:
        result["errors"].append("lean failed:\n" + tail(out["out"], 3000))
    for n, d in decls.items():
        d["kind"] = ("missing" if not d["found"] else "axiom" if n in d["axioms"]
                     else "theorem" if d["proof"] else "definition")
    result.update(ok=not result["errors"], decls=decls, duration=round(time.time() - start, 2))
    return result


def lean_names(plan: dict) -> list[str]:
    return sorted({n for v in (plan.get("lean_map") or {}).values() if isinstance(v, list) for n in v})


def analyze(design: dict, plan: dict, lean: dict) -> dict:
    """Map Lean's answers onto the design ids: which assumptions each requirement's theorems really use."""
    lmap, decls = plan.get("lean_map") or {}, lean.get("decls") or {}
    errors: list[str] = []
    owner = {n: a["id"] for a in ids(design, "assumptions") for n in lmap.get(a["id"]) or []}
    known = {x["id"] for k in ("requirements", "assumptions", "decisions") for x in ids(design, k)}
    errors += [f"lean_map references unknown design id {k}" for k in lmap if k not in known]
    for n, aid in owner.items():
        d = decls.get(n) or {"kind": "missing"}
        if d["kind"] != "axiom":
            errors.append(f"{aid}: {n} must be an `axiom` in the spec (it is {d['kind']})")
        elif d.get("type") == "False":
            errors.append(f"{aid}: axiom {n} asserts False, so the spec would prove anything")
    for dec in ids(design, "decisions"):
        errors += [f"{dec['id']}: Lean definition {n} not found in the spec" for n in lmap.get(dec["id"]) or []
                   if (decls.get(n) or {}).get("kind", "missing") == "missing"]
    theorems, requirements = {}, {}
    for r in ids(design, "requirements"):
        for n in lmap.get(r["id"]) or []:
            d = decls.get(n) or {"kind": "missing", "axioms": []}
            problems = [] if d["kind"] == "theorem" else [f"is {d['kind']}, expected a theorem"]
            if "sorryAx" in d["axioms"]:
                problems.append("uses sorry")
            hidden = [a for a in d["axioms"] if a not in STANDARD_AXIOMS and a not in owner and a != "sorryAx"]
            if hidden:
                problems.append("depends on axioms that are not design assumptions: " + ", ".join(hidden))
            theorems[n] = {"ok": not problems, "problems": problems, "axioms": d["axioms"], "type": d.get("type"),
                           "assumptions": sorted({owner[a] for a in d["axioms"] if a in owner})}
            errors += [f"{r['id']}: theorem {n} {p}" for p in problems]
        names = lmap.get(r["id"]) or []
        requirements[r["id"]] = {"theorems": names,
                                 "assumptions": sorted({a for n in names for a in theorems[n]["assumptions"]})}
    return {"errors": errors, "theorems": theorems, "requirements": requirements}


# ====================================================================== plan rules

def design_errors(design) -> list[str]:
    if not isinstance(design, dict):
        return ["design.json is missing or not valid JSON"]
    reqs, asms, decs = ids(design, "requirements"), ids(design, "assumptions"), ids(design, "decisions")
    errors = [f"design.json needs at least one {k[:-1]}" for k, v in
              (("requirements", reqs), ("assumptions", asms), ("decisions", decs)) if not v]
    all_ids = [x["id"] for x in reqs + asms + decs]
    errors += [f"duplicate id {i}" for i in sorted({i for i in all_ids if all_ids.count(i) > 1})]
    errors += [f"{r['id']}: requirement needs `text` and priority in {sorted(PRIORITIES)}" for r in reqs
               if not r.get("text") or r.get("priority", "must") not in PRIORITIES]
    errors += [f"{a['id']}: assumption needs `statement` and category in {sorted(ASSUMPTION_CATEGORIES)}" for a in asms
               if not a.get("statement") or a.get("category") not in ASSUMPTION_CATEGORIES]
    errors += [f"{d['id']}: decision needs `choice` and `rationale`" for d in decs
               if not (d.get("choice") or d.get("title")) or not d.get("rationale")]
    errors += [] if design.get("kind") in WORK_KINDS else [f"design.json needs `kind`, one of {', '.join(WORK_KINDS)}"]
    errors += [f"examples[{i}] needs `case` and `after`" for i, e in enumerate(design.get("examples") or [])
               if not (isinstance(e, dict) and e.get("case") and e.get("after"))]
    for key in ("notes", "diagram"):
        if key in design and (not isinstance(design[key], str) or not design[key].strip()):
            errors.append(f"{key} must be a nonblank string")
    if "investigation" not in design:
        return errors
    investigation = design["investigation"]
    if not isinstance(investigation, dict):
        return errors + ["investigation must be an object"]

    def nonblank(value):
        return isinstance(value, str) and bool(value.strip())

    status = investigation.get("status")
    if not isinstance(status, str) or status not in ("performed", "blocked", "not_needed"):
        errors.append("investigation.status must be performed, blocked or not_needed")
    if not nonblank(investigation.get("rationale")):
        errors.append("investigation.rationale must be a nonblank string")
    for key in ("constraints", "uncertainty"):
        values = investigation.get(key)
        if not isinstance(values, list):
            errors.append(f"investigation.{key} must be a list of nonblank strings")
        else:
            for i, value in enumerate(values):
                if not nonblank(value):
                    errors.append(f"investigation.{key}[{i}] must be a nonblank string")
    observations = investigation.get("observations")
    if not isinstance(observations, list):
        errors.append("investigation.observations must be a list of objects")
    else:
        kinds = set()
        for i, observation in enumerate(observations):
            label = f"investigation.observations[{i}]"
            if not isinstance(observation, dict):
                errors.append(f"{label} must be an object")
                continue
            kind = observation.get("kind")
            if not isinstance(kind, str) or kind not in ("confirmed", "hypothesis", "blocked"):
                errors.append(f"{label}.kind must be confirmed, hypothesis or blocked")
            else:
                kinds.add(kind)
            for key in ("action", "result"):
                if not nonblank(observation.get(key)):
                    errors.append(f"{label}.{key} must be a nonblank string")
        if status == "performed" and "confirmed" not in kinds:
            errors.append("investigation.observations must include a confirmed observation for performed status")
        if status == "blocked" and "blocked" not in kinds:
            errors.append("investigation.observations must include a blocked observation for blocked status")
    return errors


def targets(plan: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for e in plan.get("evidence") or []:
        if isinstance(e, dict):
            for t in e.get("validates") or []:
                out.setdefault(t, []).append(e.get("id"))
    return out


def validate_plan(design: dict, plan: dict, lean: dict, repo: Path, *, allow_trusted: bool = True,
                  require_theorem_for=("must",)) -> tuple[list[str], list[str], dict]:
    """Return (errors, warnings, analysis). Errors make the plan unacceptable."""
    errors, warnings = design_errors(design), []
    if not isinstance(plan, dict):
        return errors + ["verification-plan.json is missing or invalid"], warnings, {}
    if errors:
        return errors, warnings, {}
    errors += [f"Lean: {e}" for e in lean.get("errors") or []]
    analysis = analyze(design, plan, lean)
    errors += analysis["errors"]
    if not analysis["theorems"]:
        errors.append("lean_map maps no requirement to a theorem")
    all_ids = {x["id"] for k in ("requirements", "assumptions", "decisions") for x in ids(design, k)}
    evidence = plan.get("evidence") if isinstance(plan.get("evidence"), list) else []
    if not evidence:
        errors.append("plan.evidence must be a non-empty list")
    seen: set = set()
    for i, e in enumerate(evidence):
        label = f"evidence[{i}] {e.get('id', '?') if isinstance(e, dict) else '?'}"
        if not isinstance(e, dict):
            errors.append(f"{label}: must be an object")
            continue
        if not e.get("id") or e["id"] in seen or e["id"] in all_ids:
            errors.append(f"{label}: id missing, duplicated or clashing with a design id")
        seen.add(e.get("id"))
        if e.get("kind") not in EVIDENCE_KINDS:
            errors.append(f"{label}: kind must be one of {sorted(EVIDENCE_KINDS)}")
        if not e.get("validates") or any(t not in all_ids for t in e["validates"]):
            errors.append(f"{label}: validates must list known design ids")
        if not e.get("command") or not isinstance(e["command"], (str, list)):
            errors.append(f"{label}: command must be a non-empty string or argv list")
        if not rel_ok(e.get("cwd", ".")) or not (repo / e.get("cwd", ".")).is_dir():
            errors.append(f"{label}: cwd must be an existing repo-relative directory")
        try:
            re.compile(e.get("expect_output_regex") or "")
        except re.error as exc:
            errors.append(f"{label}: invalid expect_output_regex: {exc}")
        if e.get("expect_baseline", "fail") not in BASELINES:
            errors.append(f"{label}: expect_baseline must be one of {sorted(BASELINES)}")
        errors += [f"{label}: file missing or not repo-relative: {f}" for f in e.get("files") or []
                   if not rel_ok(f) or not (repo / f).is_file()]
    by = targets(plan)
    trusted, waivers = plan.get("trusted") or {}, plan.get("waivers") or {}
    for a in ids(design, "assumptions"):
        if not by.get(a["id"]):
            if allow_trusted and a["id"] in trusted:
                warnings.append(f"{a['id']} is trusted without evidence: {trusted[a['id']]}")
            else:
                errors.append(f"assumption {a['id']} has no evidence validating it")
    lmap = plan.get("lean_map") or {}
    for d in ids(design, "decisions"):
        if not by.get(d["id"]) and not lmap.get(d["id"]):
            errors.append(f"decision {d['id']} has neither a Lean definition nor evidence")
    for r in ids(design, "requirements"):
        prio, info = r.get("priority", "must"), analysis["requirements"][r["id"]]
        if not info["theorems"] and prio in require_theorem_for and r["id"] not in waivers:
            errors.append(f"requirement {r['id']} ({prio}) needs a Lean theorem in lean_map (or a plan.waivers entry)")
        if not info["theorems"] and not by.get(r["id"]):
            (errors if prio != "could" else warnings).append(f"requirement {r['id']} has neither a theorem nor evidence")
        if info["theorems"] and not by.get(r["id"]) and not info["assumptions"]:
            errors.append(f"requirement {r['id']}: its theorem uses no assumption and no evidence validates it, so "
                          f"nothing links the proof to the implementation (add a conformance axiom or evidence)")
    errors += [f"support file missing or not repo-relative: {f}" for f in plan.get("support_files") or []
               if not rel_ok(f) or not (repo / f).is_file()]
    return errors, warnings, analysis


# ====================================================================== evidence

def evidence_env(extra: dict | None = None) -> dict:
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "CI": "1", "NO_COLOR": "1"}
    for k, v in (extra or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = str(v)
    return env


def sandbox_copy(repo: Path, dest: Path) -> Path:
    """A clean copy of the working tree: tracked and untracked files, minus everything git ignores."""
    shutil.rmtree(dest, ignore_errors=True)
    listing = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard"], cwd=repo,
                             capture_output=True, check=True).stdout.decode("utf-8", "replace")
    for rel in filter(None, listing.split("\0")):
        if (repo / rel).is_file():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(repo / rel, dest / rel)
    dest.mkdir(parents=True, exist_ok=True)
    return dest


def run_evidence(plan: dict, repo: Path, *, sandbox: Path | None = None, timeout: float = 600, tail_chars: int = 3000,
                 only=None, env: dict | None = None, echo=None) -> dict[str, dict]:
    """Run setup steps, then every evidence check (in the repo, or in a sandbox copy). Returns id -> result."""
    items = [e for e in plan.get("evidence") or [] if isinstance(e, dict) and (only is None or e.get("id") in only)]
    used, places, broken = {"sandbox" if e.get("sandbox") else "repo" for e in items}, {}, {}
    if "repo" in used:
        places["repo"] = Path(repo)
    if "sandbox" in used:
        try:
            places["sandbox"] = sandbox_copy(Path(repo), Path(sandbox or tempfile.mkdtemp(prefix="sf-sandbox-")) / "checkout")
        except Exception as exc:
            broken["sandbox"] = f"sandbox copy failed: {exc}"
    for where, cwd in places.items():
        for s in plan.get("setup") or []:
            if s.get("sandbox_only") and where != "sandbox":
                continue
            res = run(s["command"], cwd / s.get("cwd", "."), evidence_env({**(env or {}), **(s.get("env") or {})}),
                      float(s.get("timeout_sec") or timeout))
            if res["code"] != 0:
                broken[where] = f"setup {s.get('id', s['command'])} failed (exit {res['code']}):\n{tail(res['out'], 2000)}"
                break
    results = {}
    for e in items:
        where = "sandbox" if e.get("sandbox") else "repo"
        res = ({"code": 125, "out": broken[where], "duration": 0.0, "timed_out": False} if where in broken else
               run(e["command"], places[where] / e.get("cwd", "."), evidence_env({**(env or {}), **(e.get("env") or {})}),
                   float(e.get("timeout_sec") or timeout)))
        regex_ok = None if not e.get("expect_output_regex") else bool(re.search(e["expect_output_regex"], res["out"], re.M))
        cmd = e.get("command")
        results[e["id"]] = {
            "id": e["id"], "kind": e.get("kind"), "command": cmd if isinstance(cmd, str) else " ".join(cmd or []),
            "location": where, "exit_code": res["code"], "timed_out": res["timed_out"], "regex_ok": regex_ok,
            "passed": res["code"] == int(e.get("expect_exit", 0)) and not res["timed_out"] and regex_ok is not False,
            "duration": res["duration"], "output_tail": tail(res["out"], tail_chars)}
        if echo:
            r = results[e["id"]]
            echo(f"{'PASS' if r['passed'] else 'FAIL'} {e['id']} [{e.get('kind')}] {r['duration']}s {e.get('title', '')}")
    return results


# ====================================================================== statuses

def evaluate(design: dict, plan: dict, analysis: dict, results: dict | None, lean_ok: bool) -> dict:
    """Derive every assumption, decision and requirement status from Lean's report and the evidence results.
    results=None means "not run yet": the statuses describe the plan."""
    by, lmap = targets(plan), plan.get("lean_map") or {}
    trusted, waivers = plan.get("trusted") or {}, plan.get("waivers") or {}
    theorems = analysis.get("theorems") or {}

    def ev(i: str) -> str:
        if not by.get(i):
            return "none"
        if results is None:
            return "planned"
        return "pass" if all((results.get(e) or {}).get("passed") for e in by[i]) else "fail"

    asm = {}
    for a in ids(design, "assumptions"):
        st = ev(a["id"])
        status = {"fail": "violated", "pass": "validated", "planned": "planned"}.get(
            st, "trusted" if a["id"] in trusted else "unvalidated")
        asm[a["id"]] = {"status": status, "category": a.get("category"), "evidence": by.get(a["id"], []),
                        "lean": lmap.get(a["id"], []), "trusted": trusted.get(a["id"])}
    dec = {}
    for d in ids(design, "decisions"):
        st = ev(d["id"])
        status = {"fail": "failed", "pass": "tested", "planned": "planned"}.get(
            st, "defined" if lmap.get(d["id"]) and lean_ok else "unverified")
        dec[d["id"]] = {"status": status, "evidence": by.get(d["id"], []), "lean": lmap.get(d["id"], [])}
    req = {}
    for r in ids(design, "requirements"):
        info = (analysis.get("requirements") or {}).get(r["id"]) or {"theorems": [], "assumptions": []}
        thms, deps = info["theorems"], {a: asm.get(a, {}).get("status", "unvalidated") for a in info["assumptions"]}
        st = ev(r["id"])
        if (thms and not (lean_ok and all(theorems.get(t, {}).get("ok") for t in thms))) or st == "fail" \
                or "violated" in deps.values():
            status = "failed"
        elif results is None:
            status = "planned"
        elif thms and all(s in ("validated", "trusted") for s in deps.values()) and (deps or st == "pass"):
            status = "proved-trusting" if "trusted" in deps.values() else "proved"
        elif not thms and st == "pass":
            status = "tested"
        else:
            status = "unverified"
        req[r["id"]] = {"status": status, "priority": r.get("priority", "must"), "theorems": thms,
                        "assumptions": deps, "evidence": by.get(r["id"], []), "waiver": waivers.get(r["id"])}
    verdict = (results is not None and lean_ok and all(r["passed"] for r in results.values())
               and all(v["status"] in OK_REQ for v in req.values() if v["priority"] != "could")
               and "violated" not in {v["status"] for v in asm.values()}
               and "failed" not in {v["status"] for v in dec.values()})
    return {"verdict": "pass" if verdict else "fail", "requirements": req, "assumptions": asm, "decisions": dec}


def falsified_environment(status: dict, plan: dict, results: dict) -> list[str]:
    """Environment/domain assumptions disproved by a failing guard (expect_baseline "pass": it does not depend on the new
    code). A failing check of new behaviour may just be a code bug, so it never falsifies an assumption on its own."""
    guards = {e.get("id") for e in plan.get("evidence") or [] if isinstance(e, dict) and e.get("expect_baseline") == "pass"}
    return sorted(a for a, v in status.get("assumptions", {}).items()
                  if v["status"] == "violated" and v.get("category") in ("environment", "domain")
                  and any(e in guards and not (results.get(e) or {}).get("passed") for e in v["evidence"]))


# ====================================================================== lock

def lock_targets(plan: dict, docs_rel: str, spec_rel: str, repo: Path) -> list[str]:
    files = [f"{docs_rel}/{DESIGN_FILE}", f"{docs_rel}/{PLAN_FILE}"]
    spec_dir = repo / spec_rel
    if spec_dir.is_dir():
        files += [p.relative_to(repo).as_posix() for p in sorted(spec_dir.rglob("*"))
                  if p.is_file() and not set(p.relative_to(spec_dir).parts) & SKIP_DIRS]
    for e in plan.get("evidence") or []:
        files += [str(f).replace("\\", "/") for f in (e.get("files") or [])]
    files += [str(f).replace("\\", "/") for f in plan.get("support_files") or []]
    return sorted(set(files))


def check_lock(lock: dict, repo: Path) -> list[str]:
    """Frozen files whose content changed since the freeze."""
    return [rel for rel, digest in (lock.get("files") or {}).items() if digest_file(repo / rel) != digest]


# ====================================================================== reproduce

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Re-run the software-factory proof of a run.")
    ap.add_argument("--no-evidence", action="store_true", help="only re-check the lock and the Lean argument")
    ap.add_argument("--only", nargs="*", help="run only these evidence ids")
    ap.add_argument("--dir", required=True, help="the run's artifacts directory (<worktree>/.factory)")
    args = ap.parse_args(argv)
    repair_git_env()
    here = Path(args.dir).resolve()
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=here, capture_output=True, text=True)
    repo = Path(top.stdout.strip()) if top.returncode == 0 else here.parent
    design, plan = read_json(here / DESIGN_FILE, {}), read_json(here / PLAN_FILE, {})
    lock, expected = read_json(here / LOCK_FILE, {}), read_json(here / PROOF_JSON, {})
    print("== 1. lock: design, plan, spec and checks unchanged since they were frozen before implementation")
    bad = check_lock(lock, repo)
    for rel in lock.get("files") or {}:
        print(("   BAD  " if rel in bad else "   OK   ") + rel)
    ok = not bad
    if lock.get("freeze_commit"):
        anc = subprocess.run(["git", "merge-base", "--is-ancestor", lock["freeze_commit"], "HEAD"], cwd=repo).returncode == 0
        print(("   OK   " if anc else "   BAD  ") + f"freeze commit {lock['freeze_commit'][:12]} is an ancestor of HEAD")
        ok = ok and anc
    print("== 2. Lean kernel check of the design argument")
    spec = plan.get("spec") or {}
    lean = lean_check(here / spec.get("dir", "spec"), spec.get("main", "Spec.lean"), lean_names(plan))
    print(f"   {lean['version']} ({lean['duration']}s)")
    errors, _warnings, analysis = validate_plan(design, plan, lean, repo)
    for name, t in (analysis.get("theorems") or {}).items():
        was = (expected.get("theorems") or {}).get(name)
        same = was is None or sorted(was.get("axioms", [])) == t["axioms"]
        print(f"   {'OK ' if t['ok'] and same else 'BAD'} {name}: assumptions {', '.join(t['assumptions']) or '-'}"
              + ("" if same else "  (axioms differ from proof.json)"))
        ok = ok and t["ok"] and same
    for e in errors:
        print(f"   PLAN {e}")
    ok = ok and lean["ok"] and not errors
    results = None
    if not args.no_evidence:
        print("== 3. evidence")
        results = run_evidence(plan, repo, only=args.only, echo=lambda m: print("   " + m))
    status = evaluate(design, plan, analysis, results, lean["ok"])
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
