---
name: skill-authoring
description: Create or improve a GitHub Copilot agent skill (folder with SKILL.md front matter + evals.json) from a proven procedure, with a trigger-quality description and eval cases that measure whether the skill helps. Use when turning a multi-step procedure an agent had to work out into a skill, updating a poorly graded skill, or merging overlapping skills.
---
# Skill authoring

A skill is loaded only when its `description` matches the task, and it is kept only if evals show it helps.

## When to use

- A multi-step procedure took dead ends to work out and will recur in other repos/tasks (a retro's `skills_wished`,
  or a lesson in the vault's `Lessons.md` that needs more than one line). One-line rules stay lessons.
- The skills report says `update` / `discard` for a skill, or agents rated it unhelpful.

## Steps

1. Folder `<root>/<kebab-name>/`; `name` in front matter == folder name (lowercase, digits, hyphens).
2. Write the description as the **trigger**: what it does + "Use when …" listing concrete situations, tools, file
   names and error messages an agent would see (they are what matching works on). 1–3 sentences.
3. Body: `# Title` · `## When to use` · `## Steps` (numbered, imperative, exact commands) · `## Pitfalls` (a rule
   plus why, stated once at the step it affects). Lessons, not logs: no run ids, PR numbers or how it was found.
   At most ~60 lines; move long references into extra files in the folder and link them.
4. Only tested content: run every command/code sample once before writing it down.
5. `evals.json`: 1–2 realistic, self-contained cases (the agent starts in an empty git repo plus an optional
   `fixture` folder copied from the skill folder). Prefer mechanical checks; a fixture `check_*.py` validator makes
   pass/fail objective.
6. Merging A into B: move A's unique steps/pitfalls into B, widen B's description to cover A's triggers, combine
   eval cases, delete A.

## Example

~~~~markdown
---
name: python-differential-tests
description: Write a seeded differential test comparing real code with a ported reference model, printing "agree on N cases". Use when code must conform to a Lean/spec model or when refactoring must keep behaviour identical.
---
# Differential tests
## When to use
...
~~~~

```json
{"cases": [{"id": "clamp", "fixture": "fixtures/clamp",
  "prompt": "clamp.py must behave like the model in MODEL.md. Write tests/diff_clamp.py ...",
  "checks": [{"type": "skill_invoked"},
             {"type": "file_exists", "path": "tests/diff_clamp.py"},
             {"type": "command", "command": "python tests/diff_clamp.py", "expect_exit": 0, "timeout_sec": 120},
             {"type": "regex", "target": "file:tests/diff_clamp.py", "pattern": "random\\.Random\\("}],
  "timeout_min": 15}]}
```

Check types: `skill_invoked` · `file_exists {path}` · `regex|not_regex {target: output | file:<path>, pattern}` ·
`json_valid {path}` · `command {command, expect_exit, timeout_sec}`.

## Pitfalls

- Vague descriptions ("helps with testing") never trigger; over-broad ones trigger everywhere and score low.
- Prompts that name the skill test nothing: describe the task, not the skill.
- Checks that also pass without the skill (e.g. only `file_exists`) show no lift; add a behaviour check.
- Don't write `meta.json`: the factory manages versions and status.
