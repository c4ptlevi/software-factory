---
name: pr-feedback-triage
description: Triage pull-request review feedback into answers versus change requests and write a precise, self-contained change summary plus short factual replies (.factory/triage.json). Use when responding to PR review comments, issue comments, or review summaries on a factory PR, or deciding whether feedback needs a new revision round.
---
# PR feedback triage (`.factory/triage.json`)

## When to use

- New human comments on a factory PR (review comments, issue comments, or review summaries).
- Writing `.factory/triage.json` for the `respond` stage.

## Classify each comment

| Comment says | Class | Action |
|---|---|---|
| "why…?", "how does…?", "is X covered?" and it *is* covered | question | answer with concrete evidence (`file:line`, test/check id) |
| "is X covered?" and it is *not* | gap → change | add to `change_summary` (behavior + test), reply what will change |
| "please change/rename/use…", "this is wrong", failing case, concrete nit | change | add to `change_summary` |
| disagrees with a design decision or scope boundary | change | explain the decision to revisit in `change_summary` |
| "LGTM", thanks, emoji | ack | short reply or none |
| outside the task (new feature, unrelated refactor) | out of scope | polite reply suggesting a follow-up issue; no change |

Bots, CI summaries, and the factory's own comments: no reply.

## `change_summary` (input to the next revision round)

- Self-contained: the next design/code round does not see the PR thread.
- One bullet per requested change: `[#<comment id>] <what to change> — files: <paths>; acceptance: <observable check>`.
- State what must remain unchanged when the reviewer implies it.
- Set `needs_change: false` and `change_summary: ""` when no code/doc changes are needed.

## Replies

- `comment_id` = the ID from the feedback header; one reply per comment that warrants one.
- Short, factual, grounded in the real files and `.factory/state/evidence.json` check IDs.
- Never claim a change is already pushed; the factory updates the PR after validation passes.

## Example (`.factory/triage.json`)

```json
{
  "needs_change": true,
  "change_summary": "- [#102] Make window_sec configurable (default 60) in shortener.py; acceptance: Shortener(window_sec=1) resets after 1s with a fake clock.\n- Keep the fixed-window algorithm and RateLimited exception unchanged.",
  "replies": [
    {"comment_id": "101", "body": "Covered in `shortener.py:42` and verified by acceptance check `goal-window-bound`."},
    {"comment_id": "102", "body": "Good catch — I will make `window_sec` configurable (default 60) and add a fake-clock test."}
  ]
}
```

