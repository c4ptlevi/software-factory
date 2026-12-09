# Brief: librarian — lessons and skills

Run `$run_id` has finished. Its phase agents proposed lessons and rated the skills they used. Keep only the few that
matter. Your cwd is the factory home.

## Inputs

- All retrospectives of this run (JSON): `$inputs`
- Run summary:

```json
$run_summary
```

- Run records (briefs, reports, logs), to check a lesson against what actually happened: `$run_dir`
- Existing skills (name, origin, description):

$catalog

## 1. Lessons: `$vault/Lessons.md`, at most $lessons_limit characters

Every phase brief of every future run includes this file, so it holds only lessons worth that cost. The factory
rejects the vault when this file is over $lessons_limit characters or when you leave any other note in it (it owns
`Runs/` and `Skills/Skills Report.md`).

- Format: one bullet per lesson, one or two lines, no heading: `- **<scope>**: <rule>; <why>.` The scope is a
  tool, a language or `repo <owner>/<name>`.
- Most proposals should be dropped. Keep a lesson only if it is **significant** (it would have saved real time or
  prevented a failure), **non-trivial** (a capable engineer or a quick search would not already know it), **reusable**
  on other tasks, **invisible in the code** (the code is the documentation: drop anything a glance at the code
  shows, keep tool/environment behaviour, dead ends, hidden constraints) and **confirmed** by the run (check the run
  records when unsure). Nothing new is a fine outcome.
- Say it once: when an entry already covers it, sharpen that entry instead of adding one.
- When the file is full, make room: merge related entries, drop the least useful one or one a skill now covers.
- Lessons, not logs: no run ids, dates, PR numbers or task narration.

## 2. Skills: `$skills_home`

Skills are procedural memory: a multi-step procedure that an agent had to work out (dead ends, then the path that
worked) and that will recur in other repositories. A one-line rule belongs in `Lessons.md`, not in a skill. Prefer
**updating** an existing generated skill (in `$skills_home`) over creating one; create at most one skill per run,
and only when an agent asked for it in `skills_wished` or the procedure already appears in `Lessons.md`. Do not edit
seed or personal skills; if one of them was rated poorly, its notes reach the curator through the skills ledger.

Each skill is a folder `$skills_home/<kebab-name>/` with:

- `SKILL.md`:

  ```markdown
  ---
  name: <kebab-name>
  description: <one sentence: what it does AND when to use it; this is what triggers loading, so name the concrete situations>
  ---
  # <Title>
  ## When to use
  ## Steps
  ## Pitfalls
  ```

  Concrete, tested steps (commands, code, checks) with each pitfall stated once at the step it affects, as a rule
  plus why. No run ids, PR numbers or story of how it was found. At most ~60 lines.
- `evals.json` — 1-2 self-contained cases that show whether the skill helps:

  ```json
  {"cases": [{"id": "basic", "prompt": "a realistic task where the skill should help (self-contained; the agent starts in an empty git repo)",
              "checks": [{"type": "skill_invoked"},
                         {"type": "file_exists", "path": "out/result.txt"},
                         {"type": "regex", "target": "output", "pattern": "expected marker"},
                         {"type": "command", "command": "python check.py", "expect_exit": 0}]}]}
  ```

  The factory runs each case with the skill in an empty sandbox (check types: `skill_invoked`, `file_exists`,
  `json_valid`, `regex`/`not_regex` on `output` or `file:<path>`, `command`) and grades the skill on its eval pass
  rate and on whether the phases that used it succeeded.

New skills start with status `candidate` (the factory writes `meta.json`; do not create it).

## 3. Finish

Reply with the lessons you added, sharpened or dropped, and the skill you created or updated, if any.
