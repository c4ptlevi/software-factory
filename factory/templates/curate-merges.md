# Skill curation: find overlapping skills

Skills that cover the same situation compete for the same trigger and split their feedback, so overlapping skills
should be merged. Decide which, if any, of these skills overlap.

## Catalog

$catalog

Each entry gives the skill folder: read the `SKILL.md` files you need to compare.

## What to do

- Propose a merge only when two skills trigger in the same situations and one `SKILL.md` can hold both without
  getting vague. Different tools, languages or phases are not overlap.
- Fold the narrower or weaker skill (`from`) into the broader or better one (`into`). A skill appears in at most one
  merge.
- Do not edit any skill. Write **only** `$out_json`:

```json
{"merges": [{"from": "skill-to-fold-in", "into": "skill-that-stays", "reason": "one sentence"}]}
```

Write `{"merges": []}` when nothing overlaps. Reply with a one-line summary.
