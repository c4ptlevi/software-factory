---
type: pitfall
tags: [lean, proofs]
sources: [run-001]
updated: 2025-01-01
confidence: medium
---
# Lean split after unfold splits the match

**Problem:** `unfold step; split` on a pattern-matching def splits the `match`, not the `if`.
**Fix:** `simp only [step]`, then `split` with one bullet per branch.

Related: [[Runs/run-001]]
