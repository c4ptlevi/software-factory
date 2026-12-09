# Skill curation: $action `$skill`

The factory grades skills from real usage across sessions (agents' helpfulness ratings, whether the instructions
worked, outcomes of the phases that used them, trigger rate) and from A/B evals (with vs. without the skill).
Skill `$skill` (folder `$skill_dir`) was graded and the recommendation is **$action**. A snapshot was already
archived, so edit in place.

## Grade

```json
$grade
```

## Notes from agents who used it

$notes

## What to do

- **update** — rewrite `$skill_dir/SKILL.md` to fix what agents reported as wrong, missing or unhelpful; make the
  `description` trigger in the right situations (low trigger rate = description too vague or wrong); keep it concise
  (under ~150 lines) and concrete (commands, code, checks). Update `evals.json` cases if they no longer reflect the
  skill's purpose (keep the case ids that still apply).
- **merge** — merge `$skill` into `$target` (folder `$target_dir`): fold every useful, non-duplicated instruction of
  `$skill` into `$target_dir/SKILL.md`, widen its `description` to cover both trigger situations, and merge their
  `evals.json` cases. Do not delete `$skill_dir` (the factory removes it after you succeed).

Never edit `meta.json` (the factory versions skills). Do not touch any other skill. Reply with a short summary of
what you changed.
