"""Local, best-effort work accounting, independent of controller checkpoints."""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .util import now_iso

TOKEN_FIELDS = {
    "input_tokens": "inputTokens", "output_tokens": "outputTokens",
    "cache_read_tokens": "cacheReadTokens", "cache_write_tokens": "cacheWriteTokens",
    "reasoning_tokens": "reasoningTokens",
}
COUNTERS = (*TOKEN_FIELDS, "nano_ai_credits", "premium_requests", "legacy_premium_requests")
CLASSES = ("delivery", "retry", "replan", "maintenance")
MAINTENANCE = {"wrapup", "librarian", "skills", "scan", "grade", "eval", "curate", "skill_generation"}
IO_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError)


def measurement(known=0, unknown=0) -> dict:
    return {"known": known, "unknown": unknown, "complete": unknown == 0}


def add(a: dict, b: dict) -> dict:
    return measurement(a["known"] + b["known"], a["unknown"] + b["unknown"])


def ratio(n: dict, d: dict) -> dict:
    return {"numerator": n, "denominator": d,
            "value": n["known"] / d["known"] if n["complete"] and d["complete"] and d["known"] > 0 else None}


def _valid(value, *, integer=True) -> bool:
    if type(value) is int:
        return value >= 0
    return not integer and type(value) is float and math.isfinite(value) and value >= 0


def normalize_usage(raw: object, *, source: str) -> dict:
    diagnostics = []
    root = raw if isinstance(raw, dict) else {}

    def counter(node, name, address, integer=True):
        value = node.get(name) if isinstance(node, dict) else None
        if not _valid(value, integer=integer):
            diagnostics.append(f"{address}.{name}: missing or invalid counter")
            return None
        return value

    def credits(node, address):
        value = counter(node, "totalNanoAiu", address)
        if not isinstance(node, dict) or node.get("aiCreditsStatus") != "complete":
            diagnostics.append(f"{address}.aiCreditsStatus: incomplete credits")
            return None
        return value

    models = root.get("modelMetrics")
    per_model = {}
    if isinstance(models, dict):
        for name, model in models.items():
            if not isinstance(name, str):
                diagnostics.append("modelMetrics: invalid reported model identifier")
                continue
            node = model if isinstance(model, dict) else {}
            address = f"modelMetrics.{name}"
            per_model[name] = {field: counter(node.get("usage"), key, address + ".usage")
                               for field, key in TOKEN_FIELDS.items()}
            per_model[name].update(
                nano_ai_credits=credits(node, address),
                premium_requests=counter(node.get("requests"), "cost", address + ".requests", False),
                legacy_premium_requests=None)
    if not per_model:
        diagnostics.append("modelMetrics: missing or empty authoritative token view")
    session = {
        "nano_ai_credits": credits(root, "session"),
        "premium_requests": counter(root, "totalPremiumRequestCost", "session", False),
        "legacy_premium_requests": counter(root, "premiumRequests", "session", False),
    }
    return {"adapter_id": "copilot-1.0.123-v1", "reported_models": sorted(per_model),
            "per_model": per_model, "session": session, "raw_context": raw,
            "provenance": [{"source": source}], "diagnostics": diagnostics}


def attribute_usage(snapshot: dict, *, fresh_session: bool) -> dict:
    def measured(value):
        return measurement(value) if fresh_session and value is not None else measurement(0, 1)

    by_model = {name: {key: measured(values.get(key)) for key in COUNTERS}
                for name, values in snapshot["per_model"].items()}
    totals = {}
    for key in TOKEN_FIELDS:
        total = measurement()
        if not fresh_session or not by_model:
            total = measurement(0, 1)
        else:
            for model in by_model.values():
                total = add(total, model[key])
        totals[key] = total
    totals.update({key: measured(snapshot["session"].get(key)) for key in COUNTERS if key not in TOKEN_FIELDS})
    return {"totals": totals, "by_model": by_model, "raw_context": snapshot["raw_context"],
            "reported_models": snapshot["reported_models"], "adapter_id": snapshot["adapter_id"],
            "provenance": snapshot["provenance"],
            "diagnostics": [*snapshot["diagnostics"], *([] if fresh_session else ["unknown_scope"])]}


def zero_usage() -> dict:
    return {"totals": {key: measurement() for key in COUNTERS}, "by_model": {}, "diagnostics": []}


def _empty_totals() -> dict:
    return {key: measurement() for key in (*COUNTERS, "active_seconds", "watch_seconds")}


def _sum_totals(rows) -> dict:
    result = _empty_totals()
    for row in rows:
        for key in result:
            result[key] = add(result[key], row[key])
    return result


def _evals(operations) -> list:
    groups = {}
    for op in operations:
        if op.get("case") is not None and op.get("outcome") in ("ok", "fail"):
            key = (op.get("skill"), op.get("version"), op.get("batch"))
            groups.setdefault(key, []).append(op)
    latest = {}
    for skill, version, batch in groups:
        latest[skill] = max(latest.get(skill, ""), batch or "")
    return [{"skill": skill, "version": version, "batch": batch, "latest": (batch or "") == latest[skill],
             "pass_rate": ratio(measurement(sum(o["outcome"] == "ok" for o in rows)), measurement(len(rows)))}
            for (skill, version, batch), rows in groups.items()]


def summarize(runs: list[dict], operations: list[dict]) -> dict:
    """Aggregate unique usage owners and outermost active spans without IO."""
    operations = copy.deepcopy(operations)
    for run in runs:
        if (run.get("finished") and run.get("status") in ("verified", "failed") and
                not any(o.get("run_id") == run["run_id"] for o in operations)):
            operations.append({
                "operation_id": "history-gap-" + run["run_id"], "run_id": run["run_id"],
                "phase": "unknown", "step": "history_gap", "outcome": "unknown",
                "cost_class": "delivery", "duration_seconds": None,
                "usage": attribute_usage(normalize_usage(None, source="missing history"), fresh_session=False),
                "diagnostics": ["finished run has no surviving work observations"],
            })
    by_id = {op["operation_id"]: op for op in operations}
    contributions = {}
    for op in operations:
        totals = _empty_totals()
        shared = bool(op.get("shared_cost_owner"))
        if not shared:
            totals.update(op.get("usage", {}).get("totals", {}))
        watch = op.get("phase") == "watch" or op.get("step") == "watch"
        covered, parent, seen = False, op.get("parent_id"), set()
        while parent in by_id and parent not in seen:
            seen.add(parent)
            ancestor = by_id[parent]
            if ancestor.get("phase") != "watch" and ancestor.get("step") != "watch" and not ancestor.get("shared_cost_owner"):
                covered = True
            parent = ancestor.get("parent_id")
        duration = op.get("duration_seconds")
        if not shared and not covered and not watch:
            totals["active_seconds"] = measurement(duration) if _valid(duration, integer=False) else measurement(0, 1)
        if watch:
            totals["watch_seconds"] = measurement(duration) if _valid(duration, integer=False) else measurement(0, 1)
        contributions[op["operation_id"]] = totals

    def group(ops):
        overhead = {name: _empty_totals() for name in CLASSES}
        phases, models = {}, {}
        for op in ops:
            values = contributions[op["operation_id"]]
            cost = op.get("cost_class", "delivery")
            overhead[cost] = _sum_totals([overhead[cost], values])
            phase = op.get("phase") or "unknown"
            phases[phase] = _sum_totals([phases.get(phase, _empty_totals()), values])
            if not op.get("shared_cost_owner"):
                for name, usage in op.get("usage", {}).get("by_model", {}).items():
                    model_values = _empty_totals()
                    model_values.update(usage)
                    models[name] = _sum_totals([models.get(name, _empty_totals()), model_values])
        failures = [o for o in ops if o.get("outcome") in ("fail", "redesign") and
                    o.get("step") in ("design_check", "plan_check", "baseline", "validate", "validation")]
        return {"operations": ops, "totals": _sum_totals(contributions[o["operation_id"]] for o in ops),
                "by_phase": phases, "by_model": models, "overhead": overhead,
                "validation_failures": failures, "evals": _evals(ops)}

    result_runs, eligible, successes, eligibility_unknown = [], 0, 0, 0
    finished_totals, verified_totals, verified = [], [], 0
    for run in runs:
        rid = run["run_id"]
        ops = [o for o in operations if o.get("run_id") == rid]
        detail = group(ops)
        calls = [o for o in ops if o.get("phase") in ("design", "verify", "code") and
                 (o.get("session_id") or o.get("step") == "invocation") and not o.get("shared_cost_owner")]
        known = bool(calls) and all(o.get("outcome") in ("ok", "fail", "redesign") and
                                    not o.get("history_unknown") for o in calls)
        phase_groups = {}
        for op in calls:
            phase_groups.setdefault((op.get("revision"), op["phase"]), []).append(op)
        phases = [{"revision": rev, "phase": phase, "eligible": all(o.get("outcome") in ("ok", "fail", "redesign")
                                                                  and not o.get("history_unknown") for o in rows),
                   "success": len(rows) == 1 and rows[0].get("outcome") == "ok" and
                              not rows[0].get("replan") and not rows[0].get("repeated_execution")}
                  for (rev, phase), rows in phase_groups.items()]
        finished = run.get("status") in ("verified", "failed") and bool(run.get("finished"))
        first = known and run.get("status") == "verified" and not run.get("replans_total") and all(
            p["success"] for p in phases)
        if finished:
            finished_totals.append(detail["totals"])
            if run.get("status") == "verified":
                verified += 1
                verified_totals.append(detail["totals"])
            if known:
                eligible += 1
                successes += int(first)
            else:
                eligibility_unknown += 1
        detail.update(run_id=rid, metadata=copy.deepcopy(run),
                      first_pass={"eligible": finished and known, "success": bool(first and finished), "phases": phases})
        wall = None
        if run.get("created") and run.get("finished"):
            try:
                wall = (dt.datetime.fromisoformat(run["finished"].replace("Z", "+00:00")) -
                        dt.datetime.fromisoformat(run["created"].replace("Z", "+00:00"))).total_seconds()
            except (TypeError, ValueError):
                pass
        detail["wall_seconds"] = measurement(wall) if _valid(wall, integer=False) else measurement(0, 1)
        detail["maintenance_overhead"] = {key: ratio(detail["overhead"]["maintenance"][key], detail["totals"][key])
                                          for key in (*COUNTERS, "active_seconds")}
        result_runs.append(detail)
    unassigned = group([o for o in operations if o.get("run_id") is None])
    all_local = group(operations)
    totals = _sum_totals([*(r["totals"] for r in result_runs), unassigned["totals"]])
    fleet = _sum_totals(finished_totals)
    diagnostics = [f"{o['operation_id']}: {d}" for o in operations
                   for d in [*o.get("diagnostics", []), *o.get("usage", {}).get("diagnostics", [])]]
    return {
        "schema_version": 1, "selection": {"run_ids": [r["run_id"] for r in runs]},
        "runs": result_runs, "unassigned": unassigned, "totals": totals, "all_local_totals": totals,
        "finished_run_totals": fleet, "verified_only_totals": _sum_totals(verified_totals),
        "overhead": all_local["overhead"], "by_phase": all_local["by_phase"], "by_model": all_local["by_model"],
        "evals": all_local["evals"],
        "maintenance_overhead": {key: ratio(all_local["overhead"]["maintenance"][key], totals[key])
                                 for key in (*COUNTERS, "active_seconds")},
        "rates": {"first_pass": ratio(measurement(successes), measurement(eligible)),
                  **{key + "_per_verified_run": ratio(fleet[key], measurement(verified))
                     for key in (*COUNTERS, "active_seconds")}},
        "coverage": {"storage_available": True, "history_complete": not diagnostics and not eligibility_unknown,
                     "eligibility_unknown": eligibility_unknown,
                     "unknown_measurements": {key: value["unknown"] for key, value in totals.items()}},
        "diagnostics": diagnostics,
    }


def classify(context: dict) -> str:
    if context.get("phase") in MAINTENANCE or context.get("maintenance"):
        return "maintenance"
    if (context.get("replan") or 0) > 0:
        return "replan"
    return "retry" if context.get("repeated_execution") else "delivery"


def _source_identity(value: str) -> str:
    path = Path(value)
    return os.path.normcase(str(path.resolve())) if path.is_absolute() else value


def _checked_operation(value, oid=None):
    if not isinstance(value, dict) or not isinstance(value.get("operation_id"), str):
        raise ValueError("invalid operation identity")
    if oid is not None and value["operation_id"] != oid:
        raise ValueError("operation identity disagrees with ledger key")
    if not all(isinstance(value.get(key), str) for key in ("phase", "step")):
        raise ValueError("invalid operation context")
    if value.get("cost_class") not in CLASSES:
        raise ValueError("invalid operation cost class")
    totals = value.get("usage", {}).get("totals", {})
    for key in COUNTERS:
        counter = totals.get(key)
        if not isinstance(counter, dict) or not _valid(counter.get("known"), integer=False) or not _valid(counter.get("unknown")):
            raise ValueError(f"invalid stored {key} measurement")
    return value


class MetricsRecorder:
    def __init__(self, home: Path):
        self.home = Path(home)
        self.db = None
        self.diagnostics = []
        self.pending = {}
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(str(self.home / "metrics.db"), timeout=0.1)
            self.db.execute("PRAGMA busy_timeout=100")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS metrics_meta(version INTEGER);
                INSERT INTO metrics_meta SELECT 1 WHERE NOT EXISTS(SELECT 1 FROM metrics_meta);
                CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS observations(
                    operation_id TEXT, kind TEXT, identity TEXT, data TEXT NOT NULL,
                    PRIMARY KEY(operation_id,kind,identity));
            """)
            self.db.commit()
        except IO_ERRORS as exc:
            self.warn(exc)
            self.close()

    def warn(self, error):
        message = f"metrics: {error}"
        self.diagnostics.append(message)
        try:
            print(message, file=sys.stderr)
        except (OSError, ValueError) as exc:
            self.diagnostics.append(f"metrics: stderr unavailable: {exc}")

    def close(self):
        if self.db is not None:
            try:
                self.db.close()
            except sqlite3.Error as exc:
                self.warn(exc)
            self.db = None

    def _rows(self):
        rows = {}
        if self.db is not None:
            try:
                for oid, data in self.db.execute("SELECT id,data FROM operations"):
                    try:
                        rows[oid] = _checked_operation(json.loads(data), oid)
                    except (ValueError, TypeError, AttributeError) as exc:
                        self.warn(f"operation {oid}: {exc}")
            except IO_ERRORS as exc:
                self.warn(exc)
        rows.update(self.pending)
        return rows

    def _save(self, op):
        self.pending[op["operation_id"]] = copy.deepcopy(op)
        if self.db is not None:
            try:
                with self.db:
                    self.db.execute("INSERT OR REPLACE INTO operations VALUES(?,?)",
                                    (op["operation_id"], json.dumps(op)))
                self.pending.pop(op["operation_id"], None)
            except IO_ERRORS as exc:
                self.warn(exc)

    def start(self, context: dict) -> str:
        oid = str(uuid.uuid4())
        self._start(oid, context)
        return oid

    def _start(self, oid, context):
        op = {
            "operation_id": oid, "parent_id": None, "run_id": None, "revision": None, "replan": None,
            "phase": "unknown", "step": "invocation", "attempt": None, "invocation": None,
            "session_id": None, "resumed": None, "repeated_execution": False, "started_at": now_iso(),
            "finished_at": None, "duration_seconds": None, "duration_basis": "monotonic",
            "process_exit": None, "timed_out": False, "outcome": "pending", "causes": [],
            "predecessor_id": None, "report_path": None, "requested_model": None, "reported_models": [],
            "shared_cost_owner": None, "skill": None, "version": None, "case": None, "batch": None,
            "provenance": [], "diagnostics": [],
        }
        op.update(context)
        op["operation_id"] = oid
        op.setdefault("usage", attribute_usage(normalize_usage(None, source="missing"), fresh_session=False)
                      if op["step"] == "invocation" else zero_usage())
        op["cost_class"] = context.get("cost_class") or classify(op)
        rows = self._rows()
        peers = [r for r in rows.values() if r.get("run_id") == op["run_id"] and
                 r.get("revision") == op["revision"] and r.get("replan") == op["replan"] and
                 r.get("phase") == op["phase"] and r.get("step") == op["step"] and
                 all(r.get(key) == op.get(key) for key in ("skill", "version", "case")) and
                 not r.get("shared_cost_owner")]
        if peers and op["step"] in ("invocation", "stage") and not op.get("shared_cost_owner"):
            op["repeated_execution"] = True
            if peers[-1].get("outcome") != "ok":
                op["predecessor_id"] = peers[-1]["operation_id"]
            op["cost_class"] = classify(op)
        op["invocation"] = op.get("invocation") or (1 + len(peers))
        self._save(op)
        return op

    def _receipt(self, op):
        path = op.get("log_path")
        if not path or any("legacy" in item for item in op.get("provenance", [])):
            return
        receipt = Path(path).with_suffix(".metrics.json")
        temp = receipt.with_name(receipt.name + "." + str(uuid.uuid4()) + ".tmp")
        try:
            receipt.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps({"schema_version": 1, "operation": op}), encoding="utf-8")
            temp.replace(receipt)
        except IO_ERRORS as exc:
            self.warn(exc)
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError as exc:
                self.warn(exc)

    def receipt(self, oid):
        op = self._rows().get(oid)
        if op:
            self._receipt(op)

    def observe(self, operation_id: str, observation: dict):
        try:
            rows = self._rows()
            op = rows.get(operation_id)
            if op is None:
                self.warn(f"unknown operation {operation_id}")
                return
            kind, identity = observation["source_kind"], _source_identity(observation["source_identity"])
            previous = None
            owners = []
            if self.db is not None:
                previous = self.db.execute("SELECT data FROM observations WHERE operation_id=? AND kind=? AND identity=?",
                                           (operation_id, kind, identity)).fetchone()
                owners = [r[0] for r in self.db.execute(
                    "SELECT operation_id FROM observations WHERE kind=? AND identity=? AND operation_id<>?",
                    (kind, identity, operation_id))]
            raw = observation.get("raw_usage")
            if previous:
                old = json.loads(previous[0])
                if old == observation:
                    return
                if old.get("raw_usage") is not None:
                    before = normalize_usage(old["raw_usage"], source=identity)
                    after = normalize_usage(raw, source=identity)
                    pairs = [(before["session"], after["session"])]
                    pairs.extend((model, after["per_model"].get(name, {}))
                                 for name, model in before["per_model"].items())
                    if any(value is not None and value != new.get(key)
                           for prior, new in pairs for key, value in prior.items()):
                        op["diagnostics"].append(f"conflict: completed source {identity} changed")
                        self._save(op)
                        self.warn(op["diagnostics"][-1])
                        return
            session_conflict = bool(op.get("session_id") and op.get("resumed") is False and any(
                other["operation_id"] != operation_id and other.get("session_id") == op["session_id"] and
                other.get("run_id") == op.get("run_id") and other.get("resumed") is False for other in rows.values()))
            log_conflict = bool(op.get("log_path") and any(
                other["operation_id"] != operation_id and other.get("log_path") and
                _source_identity(other["log_path"]) == _source_identity(op["log_path"]) for other in rows.values()))
            conflict = bool(owners) or session_conflict or log_conflict
            if conflict:
                op["diagnostics"].append(f"conflict: source or session ownership {identity}")
            fresh = op.get("resumed") is False and not conflict
            if "raw_usage" in observation:
                usage = attribute_usage(normalize_usage(raw, source=identity), fresh_session=fresh)
            else:
                usage = observation.get("usage") or attribute_usage(normalize_usage(None, source=identity),
                                                                   fresh_session=False)
                if not fresh:
                    usage = attribute_usage(normalize_usage(usage.get("raw_context"), source=identity),
                                            fresh_session=False)
            op.update(usage=usage, reported_models=usage.get("reported_models", []))
            op["provenance"] = [*op.get("provenance", []), {"source_kind": kind, "source_identity": identity}]
            self.pending[operation_id] = op
            self._receipt(op)
            if self.db is not None:
                with self.db:
                    self.db.execute("INSERT OR REPLACE INTO observations VALUES(?,?,?,?)",
                                    (operation_id, kind, identity, json.dumps(observation)))
                    self.db.execute("INSERT OR REPLACE INTO operations VALUES(?,?)", (operation_id, json.dumps(op)))
                self.pending.pop(operation_id, None)
        except IO_ERRORS as exc:
            self.warn(exc)

    def finish(self, operation_id: str, result: dict):
        op = self._rows().get(operation_id)
        if op is None:
            self.warn(f"unknown operation {operation_id}")
            return
        result = dict(result)
        if op.get("outcome") in ("ok", "fail", "redesign") and "outcome" in result and result["outcome"] != op["outcome"]:
            op["diagnostics"].append("conflict: checked outcome replacement")
            self.warn(op["diagnostics"][-1])
            result.pop("outcome")
        op.update(result)
        if result.get("duration_seconds") is not None:
            op["finished_at"] = result.get("finished_at") or now_iso()
        self._save(op)
        self._receipt(op)

    @contextmanager
    def span(self, context):
        oid = self.start({"step": "local", **context})
        started = time.monotonic()
        result = {"outcome": "ok"}
        try:
            yield oid, result
        except BaseException:
            result.update(outcome="fail", causes=["interruption" if sys.exc_info()[0] is KeyboardInterrupt else "unknown"])
            raise
        finally:
            self.finish(oid, {**result, "duration_seconds": time.monotonic() - started})

    def _read_json(self, path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except IO_ERRORS as exc:
            self.warn(f"{path}: {exc}")
            return None

    def reconcile(self, run_dir: Path):
        try:
            self._recover_receipts(run_dir)
            state_path = run_dir / "state.json"
            if not state_path.is_file():
                return
            state = self._read_json(state_path)
            if not isinstance(state, dict):
                return
            rows = self._rows()
            attempts = state.get("attempts", [])
            for i, attempt in enumerate(attempts):
                log_path = attempt.get("log_path") or attempt.get("log")
                if any(o.get("run_id") == state["run_id"] and
                       ((log_path and o.get("log_path") == log_path) or
                        (o.get("session_id") == attempt.get("session_id") and o.get("phase") == attempt.get("phase") and
                         o.get("attempt") == attempt.get("attempt"))) for o in rows.values()):
                    continue
                oid = "legacy-" + hashlib.sha256(f"{state['run_id']}:attempt:{i}".encode()).hexdigest()
                if oid in rows:
                    continue
                ambiguous = not log_path or sum((a.get("log_path") or a.get("log")) == log_path for a in attempts) > 1
                label = attempt.get("attempt", "")
                match = re.fullmatch(r"r(\d+)p(\d+)i(\d+)", label)
                op = self._start(oid, {
                    "run_id": state["run_id"], "phase": attempt.get("phase", "unknown"), "attempt": label,
                    "session_id": attempt.get("session_id"), "resumed": attempt.get("resumed") if not ambiguous else None,
                    "revision": int(match[1]) if match else None, "replan": int(match[2]) if match else None,
                    "repeated_execution": bool(match and int(match[3])), "log_path": log_path,
                    "duration_seconds": attempt.get("duration"), "finished_at": attempt.get("ts"),
                    "process_exit": attempt.get("exit_code"), "timed_out": attempt.get("timed_out", False),
                    "outcome": {True: "ok", False: "fail", None: "unknown"}.get(attempt.get("success"), "unknown"),
                    "history_unknown": ambiguous or not match,
                    "provenance": [{"legacy": "state.attempts", "index": i}],
                    "diagnostics": ["legacy history: ownership or boundaries unknown"] if ambiguous or not match else [],
                })
                raw = None
                path = Path(log_path).with_suffix(".usage.json") if log_path else None
                if path and path.is_file():
                    raw = self._read_json(path)
                self.observe(oid, {"source_kind": "usage", "source_identity": str(path) if path and not ambiguous else oid,
                                   "raw_usage": raw})
                rows[oid] = op
            self._legacy_events(run_dir, state)
            rows = self._rows()
            for path in (run_dir / "validation").glob("*.json"):
                oid = "legacy-validation-" + hashlib.sha256(str(path).encode()).hexdigest()
                if oid in rows or any(o.get("report_path") == str(path) for o in rows.values()):
                    continue
                validation = self._read_json(path)
                if isinstance(validation, dict):
                    self._start(oid, {"run_id": state["run_id"], "phase": "code", "step": "validate",
                                      "outcome": "ok" if validation.get("passed") else "fail", "report_path": str(path),
                                      "causes": [] if validation.get("passed") else ["evidence_failed"],
                                      "provenance": [{"legacy": str(path)}]})
            self._legacy_usage(run_dir, state)
        except IO_ERRORS as exc:
            self.warn(exc)

    def _legacy_events(self, run_dir, state):
        path = run_dir / "events.jsonl"
        if not path.is_file():
            return
        rows = self._rows()
        try:
            with path.open(encoding="utf-8-sig") as source:
                for index, line in enumerate(source):
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError as exc:
                        self.warn(f"{path}:{index + 1}: {exc}")
                        continue
                    if not isinstance(event, dict) or event.get("event") not in ("step", "maintenance_error"):
                        continue
                    phase, label = event.get("stage", "skills"), event.get("label")
                    if any(o.get("run_id") == state["run_id"] and o.get("phase") == phase and
                           o.get("attempt") == label and o.get("step") == "stage" for o in rows.values()):
                        continue
                    oid = "legacy-event-" + hashlib.sha256(f"{path}:{index}".encode()).hexdigest()
                    if oid in rows:
                        continue
                    match = re.fullmatch(r"r(\d+)p(\d+)i(\d+)", label or "")
                    # The event supplements an invocation's checked result; it is not another timed execution.
                    owners = [o for o in rows.values() if o.get("run_id") == state["run_id"] and
                              o.get("phase") == phase and o.get("attempt") == label and
                              not o.get("shared_cost_owner") and o.get("step") == "invocation"]
                    owner = owners[-1]["operation_id"] if len(owners) == 1 else None
                    causes = (["maintenance_error"] if event["event"] == "maintenance_error" else
                              [event["effect"]] if event.get("effect") not in (None, "none") else [])
                    op = self._start(oid, {
                        "run_id": state["run_id"], "phase": phase, "step": "controller_event", "attempt": label,
                        "revision": int(match[1]) if match else None, "replan": int(match[2]) if match else None,
                        "parent_id": owner, "shared_cost_owner": owner,
                        "duration_basis": "shared_phase" if owner else "unknown", "history_unknown": True,
                        "outcome": event.get("outcome", "fail" if causes else "unknown"),
                        "causes": causes, "detail": event.get("error"), "finished_at": event.get("ts"),
                        "provenance": [{"legacy": str(path), "line": index + 1}],
                    })
                    rows[oid] = op
        except IO_ERRORS as exc:
            self.warn(exc)

    def _legacy_usage(self, run_dir, state):
        rows = self._rows()
        for path in (run_dir / "logs").glob("*.usage.json"):
            identity = _source_identity(str(path))
            if any(o.get("log_path") and
                   _source_identity(str(Path(o["log_path"]).with_suffix(".usage.json"))) == identity
                   for o in rows.values()):
                continue
            oid = "legacy-usage-" + hashlib.sha256(identity.encode()).hexdigest()
            if oid not in rows:
                op = self._start(oid, {
                    "run_id": state["run_id"], "phase": "unknown",
                    "log_path": str(path.with_suffix("").with_suffix(".jsonl")),
                    "resumed": None, "history_unknown": True, "outcome": "unknown",
                    "diagnostics": ["legacy usage export has no surviving invocation ownership"],
                    "provenance": [{"legacy": str(path)}],
                })
                rows[oid] = op
            self.observe(oid, {"source_kind": "usage", "source_identity": str(path),
                               "raw_usage": self._read_json(path)})

    def _recover_receipts(self, root):
        for path in root.rglob("*.metrics.json") if root.exists() else []:
            receipt = self._read_json(path)
            if not isinstance(receipt, dict) or not isinstance(receipt.get("operation"), dict):
                continue
            try:
                op = _checked_operation(receipt["operation"])
            except (ValueError, TypeError, AttributeError) as exc:
                self.warn(f"{path}: {exc}")
                continue
            oid = op.get("operation_id")
            if not oid:
                self.warn(f"{path}: receipt has no operation id")
                continue
            rows = self._rows()
            recovered = oid not in rows
            if recovered:
                self._save(op)
            usage_path = Path(op.get("log_path") or path).with_suffix(".usage.json")
            current = self._rows()[oid]
            if usage_path.is_file() or recovered or not current.get("usage_observed"):
                raw = (self._read_json(usage_path) if usage_path.is_file() else
                       op.get("usage", {}).get("raw_context"))
                self.observe(oid, {"source_kind": "usage", "source_identity": str(usage_path),
                                   "raw_usage": raw})
                if not current.get("usage_observed"):
                    self.finish(oid, {"usage_observed": True})

    def _legacy_evals(self):
        path = self.home / "skills.db"
        if not path.is_file():
            return
        db = None
        try:
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
            with db:
                db.row_factory = sqlite3.Row
                exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='eval_results'").fetchone()
                if not exists:
                    return
                rows = self._rows()
                for row in db.execute("SELECT * FROM eval_results"):
                    row = dict(row)
                    if any(o.get("skill") == row["skill"] and o.get("batch") == row["batch"] and
                           o.get("case") == row["case_id"] for o in rows.values()):
                        continue
                    oid = f"legacy-eval-{row['id']}"
                    if oid not in rows:
                        self._start(oid, {"phase": "eval", "step": "invocation", "skill": row["skill"],
                                          "version": row["version"], "batch": row["batch"], "case": row["case_id"],
                                          "outcome": "ok" if row["passed"] else "fail", "history_unknown": True,
                                          "provenance": [{"legacy": "skills.db.eval_results", "id": row["id"]}]})
        except IO_ERRORS as exc:
            self.warn(exc)
        finally:
            if db is not None:
                db.close()

    def report(self, run_ids: list[str] | None = None) -> dict:
        runs = []
        try:
            self._recover_receipts(self.home)
            for path in sorted((self.home / "runs").glob("*/state.json")):
                if run_ids is not None and path.parent.name not in run_ids:
                    continue
                self.reconcile(path.parent)
                state = self._read_json(path)
                if isinstance(state, dict):
                    runs.append(state)
            self._legacy_evals()
        except IO_ERRORS as exc:
            self.warn(exc)
        ops = list(self._rows().values())
        if run_ids is not None:
            ops = [o for o in ops if o.get("run_id") in run_ids]
        # A receipt may survive the controller's very first state save.
        for rid in sorted({o.get("run_id") for o in ops if o.get("run_id")} - {r["run_id"] for r in runs}):
            runs.append({"run_id": rid, "status": "unknown", "finished": None})
        by_id = {o["operation_id"]: o for o in ops}
        for op in ops:
            seen, parent = {op["operation_id"]}, op.get("parent_id")
            while parent in by_id:
                if parent in seen:
                    op["parent_id"] = None
                    op["duration_seconds"] = None
                    op["diagnostics"].append("conflict: cyclic duration ownership")
                    break
                seen.add(parent)
                parent = by_id[parent].get("parent_id")
        result = summarize(runs, ops)
        result["diagnostics"].extend(self.diagnostics)
        result["coverage"]["storage_available"] = self.db is not None and not self.diagnostics
        result["coverage"]["history_complete"] = (
            result["coverage"]["history_complete"] and result["coverage"]["storage_available"] and
            all(v["complete"] for v in result["totals"].values()))
        return result


def finish_result(home: Path, result, checked: dict):
    """Enrich an actual runner result without changing its caller's return contract."""
    oid = getattr(result, "operation_id", None)
    if oid:
        recorder = MetricsRecorder(home)
        try:
            if oid not in recorder._rows():
                receipt = result.log_path.with_suffix(".metrics.json")
                if receipt.is_file():
                    saved = recorder._read_json(receipt)
                    if isinstance(saved, dict) and isinstance(saved.get("operation"), dict):
                        recorder._save(saved["operation"])
            recorder.finish(oid, checked)
        finally:
            recorder.close()
