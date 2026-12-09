# Model (from spec/Spec.lean)

```lean
/-- D1: values below `lo` become `lo`, values above `hi` become `hi`; the lower bound is checked first. -/
def clamp (lo hi x : Int) : Int :=
  if x < lo then lo else if x > hi then hi else x

opaque implClamp : Int → Int → Int → Int

/-- A1 (implementation): clamp.clamp behaves exactly like `clamp`, for all integers, including lo > hi. -/
axiom A1_conforms : ∀ lo hi x, implClamp lo hi x = clamp lo hi x
```

The real implementation is `clamp(lo, hi, x)` in `clamp.py` (Python ints).
