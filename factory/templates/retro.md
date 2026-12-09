# Retrospective: $phase ($attempt) — run $run_id

$context

Write down what a future agent should know. Be concrete and specific to what you actually did in this session:
commands, file paths, error messages, APIs, versions. No generic advice, no restating the brief. Empty lists are
fine when there is nothing worth keeping.

Write **only** this JSON file: `$out_json`

```json
{
  "learned": ["new fact you discovered, e.g. 'repo X runs tests with `python -m pytest -q tests/` and needs PYTHONPATH=src'"],
  "reusable": [{"title": "pattern / snippet / procedure worth reusing in other work",
                "when": "when to use it", "how": "steps or code", "skill_candidate": true}],
  "undocumented": ["thing that was missing from the repository's, tool's or factory's docs and cost you time"],
  "pitfalls": [{"title": "what went wrong or nearly did", "fix": "how to avoid it"}],
  "skills_used": [{"name": "exact skill name", "helpful": 4, "worked": true,
                   "notes": "what in the skill helped / was wrong / was missing"}],
  "skills_wished": ["a skill that would have helped and does not exist yet: name + one-line purpose"],
  "process_feedback": "one or two sentences on the factory process or brief for this phase (what to improve)"
}
```

- `skills_used`: list **every** skill you loaded or followed, `helpful` 0–5, `worked` = its instructions were correct
  when you followed them. Skills are graded on their evals and on whether the phases that used them succeeded; your
  `notes` (what was wrong, missing or misleading) are what the curator uses to fix them, so be specific.
- `reusable` with `skill_candidate: true` marks procedures the librarian should consider turning into a skill.
