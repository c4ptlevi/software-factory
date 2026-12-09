---
name: obsidian-knowledge-vault
description: Maintain an Obsidian vault of atomic, linked notes (learnings, patterns, pitfalls, documentation gaps, repo conventions) from agent retrospectives without creating duplicates. Use when turning retros, memory files or run reports into vault notes, updating the vault index, or deduplicating/merging notes.
---
# Obsidian knowledge vault

## When to use

- After a run: convert retrospective JSON (learned / reusable / pitfalls / undocumented) into notes.
- Cleaning up: near-duplicate notes, missing links, notes missing from `00 Index.md`.

## Steps

1. **Search first** for every item: file names *and* contents (`rg -i "omega" vault` or `grep -ril`). Same idea
   already noted → update that note (add the new run to `sources`, add the new example, raise `confidence`).
2. Pick the folder by type: `Learnings/` fact or technique · `Patterns/` reusable procedure · `Pitfalls/` problem +
   fix · `Gaps/` undocumented thing + where it should be documented · `Repos/<name>.md` repo conventions.
3. Name = short specific claim, valid on Windows (no `: * ? " < > |`): `Lean simp only unfolds match defs.md`.
4. Write the note (template below). One idea per note; "use X when Y" + minimal example; no filler.
5. Link: the source run `[[Runs/<run-id>]]`, related notes, and skills `[[Skills/<name>]]`.
6. Add each *new* note under the matching heading of `00 Index.md` (`- [[Pitfalls/Name]]`); keep headings.

## Note template

~~~~markdown
---
type: pitfall
tags: [lean, proofs]
sources: [20250101-120000-rate-limit]
updated: 2025-01-01
confidence: medium
---
# Lean `split` after `unfold` splits the match, not the if

**Problem:** `unfold step; split` on a pattern-matching def case-splits the `match`.
**Fix:** use `simp only [step]` then `split`, one `·` bullet per branch.

```lean
simp only [step]
split
· simp; omega
· exact h
```

Related: [[Patterns/Prove invariants by induction over ops]] · [[Skills/lean-design-spec]] · [[Runs/20250101-120000-rate-limit]]
~~~~

## Confidence

`low` = seen once / unverified · `medium` = worked in one run · `high` = confirmed by 2+ runs or a test.

## Pitfalls

- Don't rewrite factory-owned folders (`Runs/`, `Memory/`, `Skills/Skills Report.md`).
- Don't paste whole retros: extract the reusable claim, drop run-specific detail.
- Wikilinks use the path without `.md`; renaming a note breaks links, so prefer updating in place.
- Keep YAML valid: quote values containing `:` or `#`; lists in `[a, b]` form.
