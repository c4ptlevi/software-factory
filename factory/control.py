"""The factory's decisions: exact mirror of `step`, `baselineVerdict`, and the session-lineage kernel
(`resolveSession`, `fallback`, `recordSession`) in verification/spec/Factory.lean.

Stages: design -> acceptance -> code -> verify -> compact-pr -> publish -> watch -> done.
`verify` converges deterministic validation and adversarial stress-testing / multi-aspect code review:
- verify.fail retries code while iter + 1 < tries.code
- verify.critical loops back to code with feedback while review_loops < max_review_loops
- verify.minor loops back to code once (review_loops == 0 and 0 < max_review_loops), then proceeds to compact-pr
- verify.ok enters compact-pr (rollback-safe diff-compacting pass that never loses verified=True)
- timeout leaves the loop immediately
Effects: none | replan | rollback | abandon_revision | fail_run.
"""
from __future__ import annotations

NEXT = {"design": "acceptance", "acceptance": "code", "code": "verify", "verify": "compact-pr"}
BUDGET = {"verify": "code"}
CODED = ("code", "verify", "compact-pr")


def start() -> dict:
    return {"stage": "design", "iter": 0, "review_loops": 0, "replans": 0, "rev": 0, "verified": False}


def after_publish(lim: dict, s: dict) -> str:
    return "watch" if s["rev"] < lim["max_rounds"] else "done"


def replan(lim: dict, s: dict, target: str = "design") -> tuple[dict, str]:
    if s["replans"] < lim["max_replans"]:
        return {**s, "stage": target, "iter": 0, "review_loops": 0,
                "replans": s["replans"] + 1, "verified": False}, "replan"
    if 0 < s["rev"]:
        return {**s, "stage": after_publish(lim, s), "iter": 0, "review_loops": 0}, "abandon_revision"
    return {**s, "stage": "publish" if s["stage"] in CODED else "done",
            "iter": 0, "review_loops": 0, "verified": False}, "fail_run"


def on_timeout(s: dict) -> tuple[dict, str]:
    if s["stage"] == "compact-pr":
        return {**s, "stage": "publish", "iter": 0, "verified": True}, "rollback"
    if s["stage"] in ("publish", "watch", "done"):
        return {**s, "stage": "done", "iter": 0}, "none"
    if 0 < s["rev"]:
        return {**s, "stage": "done", "iter": 0, "review_loops": 0}, "abandon_revision"
    return {**s, "stage": "publish" if s["stage"] in CODED else "done",
            "iter": 0, "review_loops": 0, "verified": False}, "fail_run"


def step(lim: dict, s: dict, o: str) -> tuple[dict, str]:
    if o == "timeout":
        return on_timeout(s)
    stage = s["stage"]
    if stage in NEXT:
        if o == "ok" and stage == "code":
            return {**s, "stage": "verify"}, "none"
        if o == "ok":
            return {**s, "stage": NEXT[stage], "iter": 0,
                    "verified": True if stage == "verify" else s["verified"]}, "none"
        if stage == "verify" and o == "minor":
            if s["review_loops"] == 0 and 0 < lim["max_review_loops"]:
                return {**s, "stage": "code", "iter": 0,
                        "review_loops": s["review_loops"] + 1, "verified": False}, "none"
            return {**s, "stage": "compact-pr", "iter": 0, "verified": True}, "none"
        if stage == "verify" and o == "plan_defect":
            return replan(lim, s, "acceptance")
        if stage == "verify" and o == "critical":
            if s["review_loops"] < lim["max_review_loops"]:
                return {**s, "stage": "code", "iter": 0,
                        "review_loops": s["review_loops"] + 1, "verified": False}, "none"
            return replan(lim, s)
        budget = BUDGET.get(stage, stage)
        if o == "fail" and s["iter"] + 1 < lim["tries"][budget]:
            return {**s, "stage": budget, "iter": s["iter"] + 1}, "none"
        return replan(lim, s)
    if stage == "compact-pr":
        if o == "ok":
            return {**s, "stage": "publish", "iter": 0, "verified": True}, "none"
        if o == "fail" and s["iter"] + 1 < lim["tries"]["compact-pr"]:
            return {**s, "stage": "compact-pr", "iter": s["iter"] + 1}, "rollback"
        return {**s, "stage": "publish", "iter": 0, "verified": True}, "rollback"
    if stage == "publish":
        return {**s, "stage": after_publish(lim, s)}, "none"
    if stage == "watch":
        if o == "feedback" and s["rev"] < lim["max_rounds"]:
            return {**start(), "rev": s["rev"] + 1}, "none"
        return {**s, "stage": "done"}, "none"
    return dict(s), "none"


def baseline_verdict(expect: str, passed: bool, is_guard: bool) -> str:
    """Exact mirror of `baselineVerdict` in verification/spec/Factory.lean."""
    if expect == "fail":
        return ("guard" if is_guard else "vacuous") if passed else "fails"
    if expect == "pass":
        return "holds" if passed else "broken"
    return "recorded"


# Agent label -> session stage; unknown labels are isolated (always fresh).
SESSION_STAGE = {"design": "design", "code": "code", "acceptance": "acceptance", "verify-review": "review",
                 "compact-pr": "compact-pr", "learn": "learn", "respond": "respond"}


def session_start() -> dict:
    return {"has_design": False, "design_id": "", "design_rev": 0,
            "has_code": False, "code_id": "", "code_parent_rev": 0, "log": []}


def resolve_session(enabled: bool, stage: str, s: dict) -> str:
    """Exact mirror of `resolveSession` in verification/spec/Factory.lean."""
    if not enabled:
        return "fresh"
    if stage == "design":
        return "resume_design" if s["has_design"] else "fresh"
    if stage == "code":
        if s["has_code"] and s["code_parent_rev"] == s["design_rev"]:
            return "resume_code"
        return "fork_design" if s["has_design"] else "fresh"
    return "fresh"


def session_fallback(s: dict, a: str) -> str:
    """Exact mirror of `fallback` in verification/spec/Factory.lean."""
    if a == "resume_code":
        return "fork_design" if s["has_design"] else "fresh"
    return "fresh"


def record_session(stage: str, a: str, ok: bool, new_id: str, s: dict) -> dict:
    """Exact mirror of `recordSession` in verification/spec/Factory.lean."""
    if stage == "design":
        if ok:
            return {**s, "has_design": True, "design_id": s["design_id"] if a == "resume_design" else new_id,
                    "design_rev": s["design_rev"] + 1}
        return dict(s)
    if stage == "code":
        if ok:
            return dict(s) if a == "resume_code" else {**s, "has_code": True, "code_id": new_id,
                                                        "code_parent_rev": s["design_rev"]}
        if a in ("resume_code", "fork_design"):
            return {**s, "has_code": False}
        return dict(s)
    return dict(s)
