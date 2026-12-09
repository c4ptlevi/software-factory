---
name: pr-feedback-triage
description: Triage pull-request review feedback into answers versus change requests and write a precise, self-contained change summary plus short factual replies (triage JSON). Use when responding to PR review comments, issue comments or review summaries on a factory PR, or deciding whether feedback needs a new design/verification round.
---
# PR feedback triage

## When to use

- New comments on a PR that carries a design (R/A/D ids), a Lean spec, a verification plan and a proof.
- Writing `triage-N.json` for the factory responder.

## Classify each comment

| Comment says | Class | Action |
|---|---|---|
| "why…?", "how does…?", "is X covered?" and it *is* covered | question | answer with evidence: file:line, R/A/D id, theorem name, evidence id |
| "is X covered?" and it is *not* | gap → change | add to `change_summary` (new requirement/test), reply what will change |
| "please change/rename/use…", "this is wrong", failing case, nit with a concrete fix | change | add to `change_summary` |
| disagrees with an assumption or decision | change | name the A/D id; the design round re-decides it |
| "LGTM", thanks, emoji | ack | short reply or none |
| outside the task (new feature, unrelated refactor) | out of scope | polite reply, suggest a follow-up issue; no change |

Bots, CI summaries and the factory's own comments: no reply.

## change_summary (it is the change request for the next design round)

- Self-contained: the next agent will not see the PR thread.
- One bullet per requested change: `[#<comment id>] <what to change> — affects <R/A/D ids>, <files>; acceptance: <check>`.
- Say what must stay unchanged when the reviewer implies it ("keep D2 fixed window").
- `needs_change: false` and `change_summary: ""` when nothing must change.

## Replies

- `comment_id` = the number in the feedback header `[kind #ID]`; one reply per comment that deserves one.
- Read canonical `design.json`, `verification-plan.json` and `proof.json`, not generated human presentations.
- Short, factual, cite ids: "R2 is proved by `Spec.R2_window_reset` (`proof.json`) and tested by E3."
- Never claim a change is done: the factory appends "Addressed in <sha>" only after validation passes.
- Uncertain? Say what will be checked rather than guessing.

## Example

```json
{
  "needs_change": true,
  "change_summary": "- [#102] Make the window length configurable (default 60 s) instead of a constant: affects D1, A2, R2, shortener.py; acceptance: Shortener(window_sec=1) resets after 1 s in a fake-clock test.\n- Keep the fixed-window algorithm (D1) and the RateLimited exception (D2) unchanged.",
  "replies": [
    {"comment_id": "101", "body": "Yes: R1 (never more than `limit` per window) is proved for the model by `Spec.R1_window_bound` and transferred to the code via A1, which the differential test E2 checks on 2000 seeded cases."},
    {"comment_id": "102", "body": "Agreed: the window length will become a constructor parameter (default 60 s); D1/R2 and their proofs/tests will be updated."}
  ]
}
```
