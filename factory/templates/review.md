# Brief: reviewer — code review after validation passed

Run `$run_id`. The implementation passes the frozen verification plan (Lean spec + evidence). Review it like a senior
engineer before it is published. You are read-only: **do not modify any file** except the JSON report below.

- Task: `$task_md`
- Design: `$design_md` · verification plan: `$plan_md`
- The change: `git diff $base_sha HEAD` (and `git diff --stat $base_sha HEAD`) in `$worktree`

Look for what tests cannot catch: correctness gaps outside the tested inputs, security issues (injection, path
traversal, secrets, unsafe deserialization), concurrency/resource leaks, error handling, API/compat breaks, code that
games the tests, deviations from the design's decisions, maintainability problems.

Write `$review_json`:

```json
{"approve": true,
 "blocking": ["file:line — concrete defect and the fix (only real defects that must be fixed before merging)"],
 "suggestions": ["non-blocking improvement"]}
```

Be strict about `blocking` (defects, not taste). Finish with a one-paragraph summary.
