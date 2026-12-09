"""The factory's decisions: a mirror of `step` in verification/spec/Factory.lean.

Lean proves the properties (every run terminates; at most `tries` attempts per agent stage, `max_replans` replans per
round and `max_rounds` revisions; failures loop back to design while the budget lasts; a PR is published as verified
exactly when validation just passed, and unverified only when the original round fails). tests/test_control.py checks
this mirror agrees with Lean on every state of a grid. Effects name what the driver does: none | replan |
abandon_revision | fail_run.
"""
from __future__ import annotations

NEXT = {"design": "verify", "verify": "code", "code": "publish"}  # the agent stages and where success leads
OUTCOMES = ("ok", "fail", "redesign", "feedback")


def start() -> dict:
    return {"stage": "design", "iter": 0, "replans": 0, "rev": 0, "verified": False}


def after_publish(lim: dict, s: dict) -> str:
    return "watch" if s["rev"] < lim["max_rounds"] else "wrapup"


def replan(lim: dict, s: dict) -> tuple[dict, str]:
    if s["replans"] < lim["max_replans"]:
        return {**s, "stage": "design", "iter": 0, "replans": s["replans"] + 1, "verified": False}, "replan"
    if 0 < s["rev"]:
        return {**s, "stage": after_publish(lim, s), "iter": 0}, "abandon_revision"
    return {**s, "stage": "publish" if s["stage"] == "code" else "wrapup", "iter": 0, "verified": False}, "fail_run"


def step(lim: dict, s: dict, o: str) -> tuple[dict, str]:
    stage = s["stage"]
    if stage in NEXT:
        if o == "ok":
            return {**s, "stage": NEXT[stage], "iter": 0, "verified": s["verified"] or stage == "code"}, "none"
        if o == "fail" and s["iter"] + 1 < lim["tries"][stage]:
            return {**s, "iter": s["iter"] + 1}, "none"
        return replan(lim, s)
    if stage == "publish":
        return {**s, "stage": after_publish(lim, s)}, "none"
    if stage == "watch":
        if o == "feedback" and s["rev"] < lim["max_rounds"]:
            return {**start(), "rev": s["rev"] + 1}, "none"
        return {**s, "stage": "wrapup"}, "none"
    return {**s, "stage": "done"}, "none"  # wrapup -> done; done stays done
