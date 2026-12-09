"""Watch a published PR: triage new review feedback, run revision rounds through the full loop, reply."""
from __future__ import annotations

import datetime as _dt
from typing import TYPE_CHECKING

from .config import get
from .intake import feedback_key, format_feedback, is_allowed
from .util import NEXT, extract_json, log, now_iso, parse_iso, read_json, write_text

if TYPE_CHECKING:
    from .orchestrator import Factory


def watch(f: "Factory") -> str:
    """Poll until the PR closes, the time budget ends or max_rounds feedback rounds were handled."""
    pr = f.state.get("pr")
    if not pr or not pr.get("number") or not f.state["options"].get("watch"):
        return NEXT
    wcfg = get(f.cfg, "watch", {}) or {}
    interval = float(wcfg.get("interval_sec", 120))
    max_rounds = int(wcfg.get("max_rounds", 10))
    gh = f.gh()
    me = gh.current_user()
    w = f.state.setdefault("watch", {})
    w.setdefault("started", now_iso())
    w.setdefault("rounds", 0)
    w.pop("ended", None)
    deadline = parse_iso(w["started"]) + _dt.timedelta(hours=float(wcfg.get("timeout_hours", 24)))
    log(f"watching {pr.get('url')} every {interval:.0f}s (until {deadline:%Y-%m-%d %H:%M} UTC or {max_rounds} rounds). "
        f"Ctrl+C stops; resume with: sf watch {f.run_id}")
    while True:
        if w["rounds"] >= max_rounds:
            w["ended"] = "max_rounds"
            break
        if _dt.datetime.now(_dt.timezone.utc) >= deadline:
            w["ended"] = "timeout"
            break
        info = gh.pr(pr["slug"], pr["number"])
        if info.get("state") == "closed":
            w["ended"] = "merged" if info.get("merged") else "closed"
            break
        author = pr.get("author") or (info.get("user") or {}).get("login", "")
        seen = set(f.state.get("feedback_seen") or [])
        fresh = [c for c in gh.pr_feedback(pr["slug"], pr["number"]) if feedback_key(c) not in seen]
        new = [c for c in fresh if is_allowed(c, wcfg, me, author)]
        ignored = [feedback_key(c) for c in fresh if c not in new]
        f.state["feedback_seen"] = sorted(seen | set(ignored))
        w["last_poll"] = now_iso()
        if new:
            w["rounds"] += 1
            log(f"{len(new)} new feedback item(s) on the PR")
            respond(f, new)
            f.state["feedback_seen"] = sorted(set(f.state["feedback_seen"]) | {feedback_key(c) for c in new})
        f.save()
        f.sleep(interval)
    log(f"stopped watching: {w['ended']}")
    f.event("watch_ended", reason=w["ended"])
    f.save()
    return NEXT


def respond(f: "Factory", items: list[dict]) -> None:
    n = int(f.state["revision"]) + 1
    att = f"w{n}"
    fb_dir = f.run_dir / "feedback"
    fb_md = write_text(fb_dir / f"round-{n}.md", f"# Review feedback, round {n}\n\n{format_feedback(items)}")
    triage_path = fb_dir / f"triage-{n}.json"
    brief = f.brief(f"respond-{n}", "respond.md", feedback=fb_md, triage_json=triage_path,
                    pr_url=(f.state.get("pr") or {}).get("url"))
    res = f.agent("respond", brief=brief, attempt=att)
    triage = read_json(triage_path) or extract_json(res.final_message) or {}
    f.git.discard_changes()  # the responder only triages; stray edits never reach the PR
    needs_change = bool(triage.get("needs_change"))
    note = ""
    if needs_change:
        change = write_text(fb_dir / f"change-{n}.md", "\n".join([
            f"# Change request (PR review round {n})", "", "## Summary from triage", "",
            str(triage.get("change_summary") or "(none)"), "", "## Original feedback", "", format_feedback(items)]))
        log(f"revision {n}: {triage.get('change_summary', '')}")
        f.start_revision(n, change)
        f.drive(stop={"watch", "wrapup"})
        failed = f.state.pop("revision_failed", None)
        if failed:
            note = (f"⚠️ I attempted this change but could not verify it ({failed}). The PR is unchanged; "
                    f"details are in the factory run `{f.run_id}`.")
        else:
            v = f.state.get("validation") or {}
            note = (f"✅ Addressed in `{f.git.head()[:10]}` (revision {n}): design, verification plan and proof updated; "
                    f"{v.get('passed_count')}/{v.get('total')} evidence checks pass.")
        f.state["stage"] = "watch"
        f.outcome("respond", att, res, not failed, note)
    else:
        f.outcome("respond", att, res, True, "answered without code changes")
    post_replies(f, items, triage.get("replies") or [], note)


def post_replies(f: "Factory", items: list[dict], replies: list[dict], note: str) -> None:
    pr = f.state["pr"]
    gh = f.gh()
    by_id = {str(c["id"]): c for c in items}
    answered: set[str] = set()
    for r in replies:
        if not isinstance(r, dict) or not r.get("body"):
            continue
        c = by_id.get(str(r.get("comment_id")))
        body = str(r["body"]).strip() + (f"\n\n{note}" if note else "")
        try:
            if c and c["kind"] == "review_comment":
                gh.reply_review_comment(pr["slug"], pr["number"], int(c["id"]), body)
            else:
                quote = ""
                if c:
                    first = (c["body"].strip().splitlines() or [""])[0][:200]
                    quote = f"> @{c['author']}: {first}\n\n"
                gh.comment(pr["slug"], pr["number"], quote + body)
            if c:
                answered.add(str(c["id"]))
        except Exception as exc:
            log(f"could not post a reply: {exc}")
    if note and not answered:
        try:
            gh.comment(pr["slug"], pr["number"], note)
        except Exception as exc:
            log(f"could not post the revision note: {exc}")
