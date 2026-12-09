# Retrospective: $phase ($attempt) — run $run_id

$context

Propose **at most 2 lessons** for future runs; none is the usual answer. A lesson is a rule another agent can apply
on a *different* task, plus one clause of why. It is significant (it would have saved real time or prevented a
failure), non-trivial (not something a capable engineer or a quick search already knows), reusable (beyond this
task) and **invisible in the code**: the code is the documentation, so anything a reader sees at a glance (names,
structure, signatures, what a function does) is not a lesson. Lessons capture what reading the code does not show:
how tools and environments actually behave, dead ends, hidden constraints, why the obvious approach fails. Lessons,
not logs.

- Good: Lean 4: `simp only [f]` can unfold a recursive `f` twice, so a following `rw [ih]` finds no pattern; use
  `change` to expose exactly one step.
- Good: repo acme/api: tests need `PYTHONPATH=src`; plain `pytest` imports the installed package instead.
- Bad (log): "Created Spec.lean and the plan; plan-check passed." Bad (this task): "R2 needs A5." Bad (generic):
  "Test edge cases." Bad (visible in the code): "textutil helpers return new strings and never mutate input."

Qualifies: a tool or environment quirk and its workaround, a dead end and the path that worked, a repo convention
the code does not show (setup, ordering, hidden coupling), a documentation gap that cost you time. Does not: what
you did or checked, facts about this task's code or design, anything a glance at the code reveals, anything your
brief or a skill already says.

Write **only** this JSON file: `$out_json`

```json
{
  "lessons": ["<scope>: <rule>; <why>"],
  "skills_used": [{"name": "exact skill name", "helpful": 4, "worked": true,
                   "notes": "what in the skill helped / was wrong / was missing"}],
  "skills_wished": ["a multi-step procedure you had to work out that a skill should have given you: name + purpose"]
}
```

- `skills_used`: list **every** skill you loaded or followed, `helpful` 0–5, `worked` = its instructions were correct
  when you followed them. Skills are graded on their evals and on whether the phases that used them succeeded; your
  `notes` (what was wrong, missing or misleading) are what the curator uses to fix them, so be specific.
