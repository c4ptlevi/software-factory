# Brief: responder — triage PR review feedback

Run `$run_id`. The factory published a pull request ($pr_url) with a design, a Lean-checked verification plan and a
proof. New review feedback arrived: `$feedback` — read it completely.

Context: task `$task_md` · design `$design_md` · verification plan `$plan_md` · proof `$docs_dir/proof.md` ·
repository `$worktree` (inspect code with git / file reads).

**Do not modify any file** except the JSON below: if a change is needed the factory runs a full revision round
(design → Lean spec + plan → code → validation) based on your summary.

Decide for each comment:

- a question or a misunderstanding → answer it precisely (cite files, ids like R1/A2/D3, theorem names, evidence ids);
- a change request, a defect, a missing case, a disagreement with an assumption or decision → it needs a change;
- praise / acknowledgement / out of scope → short polite reply (or none).

Write `$triage_json`:

```json
{
  "needs_change": true,
  "change_summary": "precise, self-contained description of every change to make, grouped per comment, naming the affected R/A/D ids and files; this is the change request for the next design round",
  "replies": [
    {"comment_id": "123456", "body": "reply in Markdown (answer, or what will change and why)"}
  ]
}
```

`comment_id` is the number shown in the feedback headers (`[kind #ID]`). Reply to every comment that deserves an
answer; the factory posts your replies right away. Keep them short and factual and never claim something was done:
when a change is needed, say what will change, and the factory comments again with the actual outcome after the
revision round. Finish with a one-line summary.
