# Skill curation

You curate the factory's **generated** skills in `$skills_home`. The factory grades every skill on its eval pass
rate and on whether the factory phases that used it succeeded; agents' notes explain what went wrong. The factory
already archived a copy of every generated skill, and re-versions and re-evaluates any skill whose files you change.

## Generated skills (you may edit, merge or delete these)

$generated

## Seed skills (read-only reference; they ship with the factory)

$seeds

## 1. Fix the skills graded `update`

$updates

For each one, rewrite its `SKILL.md` to fix what the notes and failed evals show. Make the `description` trigger in
the right situations (an eval failure "skill was not loaded" means the description is vague or wrong). Keep it
concrete (commands, code, checks) and under ~150 lines. Update `evals.json` cases if they no longer reflect the
skill's purpose.

## 2. Merge overlaps

If two generated skills cover the same situation, fold the useful, non-duplicated instructions of one into the
other, widen the survivor's `description` to cover both, merge their `evals.json` cases (copy needed fixtures into
the survivor's `fixtures/`), then **delete the absorbed skill's folder**. If a generated skill duplicates a seed
skill, delete the generated one (if it holds a genuinely new one-line rule, add it to the vault's `Lessons.md`).

Only merge real overlaps: different situations stay separate skills.

## Rules

- Only edit `SKILL.md`, `evals.json` and `fixtures/` inside `$skills_home/<skill>/`; never edit `meta.json`.
- No scratch files in skill folders (experiment elsewhere in your cwd).
- Reply with a short summary: which skills you changed, merged (into what) or deleted, and why.
