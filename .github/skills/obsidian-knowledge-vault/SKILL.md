---
name: obsidian-knowledge-vault
description: Curate the bounded lessons file (Lessons.md) of an Obsidian vault from agent retrospectives, keeping only significant, non-trivial, reusable lessons, merging duplicates and staying under a character limit. Use when turning proposed lessons or run notes into Lessons.md, when Lessons.md is over its limit, or when deduplicating lessons.
---
# Bounded lessons file

Every future agent reads `Lessons.md`, so each line costs context on every run. Keep few, dense, proven lessons.

## When to use

- After a run: decide which proposed lessons (a retrospective's `lessons`) earn a place.
- The vault was rejected: `Lessons.md` over its limit, or notes other than `Lessons.md` left behind.

## Steps

1. Read `Lessons.md` and count it: `(Get-Content Lessons.md -Raw).Length` (PowerShell) or `wc -m Lessons.md`.
2. Drop a proposal unless it is all of: **significant** (saved real time or prevented a failure), **non-trivial**
   (a capable engineer or one search would not already know it), **reusable** on other tasks, **invisible in the
   code** (the code is the documentation: what a glance at it shows is not a lesson) and **confirmed** by the run.
3. Search for the same idea (`rg -i "<keyword>" Lessons.md`). Found: sharpen that bullet (exact command, error text
   or condition) instead of adding a second one.
4. Add each survivor as one bullet: `- **<scope>**: <rule>; <why>.` (scope = tool, language or `repo owner/name`).
5. Over the limit: merge bullets with the same scope and cause, drop the least useful one or one a skill now
   covers, recount.
6. Write no other notes. A multi-step procedure becomes a skill, not a note.

## Examples

- Keep: `- **Lean 4**: simp only [f] can unfold a recursive f twice, so rw [ih] finds no pattern; use change to
  expose one step.`
- Keep: `- **repo acme/api**: tests need PYTHONPATH=src; plain pytest imports the installed package instead.`
- Drop: "Created Spec.lean; plan-check passed." (a log) · "R2 needs A5." (this task) · "Test edge cases." (generic) ·
  "clamp returns lo when x < lo." (visible in the code)

## Pitfalls

- A lesson without the exact command, error text or condition cannot be applied: sharpen it or drop it.
- Run ids, dates and PR numbers spend the budget on provenance; the factory's `Runs/` notes already keep it.
