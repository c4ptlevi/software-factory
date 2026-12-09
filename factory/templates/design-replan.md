## Mode: re-plan (attempt $replan of $max_replans)

A previous design for this task **failed** and the repository was reset to `$base_sha`. Before designing:

1. Read the attempt history `$history`: the reason of every failed round, its failure / baseline report, and the
   paths of the archived design, plan and code diff.
2. Read the most recent archived design and verification plan in `$previous` (and its `attempt.patch` next to it).
3. Diagnose *why* it failed. Typical causes: an environment/domain assumption was **falsified** (the world is not
   as assumed: change the design, do not restate the same assumption); a requirement was impossible to prove or test
   as stated (restate it precisely); the implementation could not conform to the model (simplify the model or pick a
   different decision); evidence was flaky or environment-dependent (design for determinism).

Then write a **new** design. Reuse what was sound (keep the same ids for unchanged items), change what failed, and add
a section **Changes from the previous attempt** to `design.md`: what failed, the root cause, what you changed and
why the new design avoids it.
