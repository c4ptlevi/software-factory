# Brief: librarian — knowledge vault and skills

Run `$run_id` has finished its phases. Every phase agent wrote a retrospective. Turn them into durable knowledge:
an **Obsidian vault** of atomic notes and **reusable Copilot skills**. Your cwd is the factory home.

## Inputs

- All retrospectives of this run (JSON): `$inputs`
- Run summary:

```json
$run_summary
```

- Run records (briefs, reports, failure reports, validation results, history): `$run_dir`
- Existing skills (name, origin, description):

$catalog

## 1. Obsidian vault: `$vault`

Already maintained by the factory (do not rewrite): `Runs/`, `Memory/`, `Skills/Skills Report.md`.
You maintain these folders, one idea per note, Markdown with YAML front matter:

- `Learnings/` — facts and techniques (`type: learning`)
- `Patterns/` — reusable solutions/procedures with when-to-use and example (`type: pattern`)
- `Pitfalls/` — problems and fixes (`type: pitfall`)
- `Gaps/` — undocumented things worth documenting (`type: gap`, with where it should be documented)
- `Repos/<owner-or-folder name>.md` — conventions of the target repository (build/test commands, layout)

Rules:

- **Search before writing** (file names and contents): update and strengthen an existing note instead of creating a
  near-duplicate. Note names are short, specific titles (`Lean omega closes Nat bounds after unfold.md`).
- Front matter: `type`, `tags` (e.g. `[lean, testing, python]`), `sources` (list of run ids), `updated` (date),
  `confidence` (low/medium/high; raise it when several runs confirm the same thing).
- Link generously with `[[wikilinks]]`: to the run (`[[Runs/$run_id]]`), to the memory notes, to skills
  (`[[Skills/<name>]]`) and between related notes. Add new notes to the matching section of `00 Index.md`.
- Short and direct: "use X when Y" plus a minimal example. No filler.

## 2. Skills: `$skills_home`

Create or update skills from `reusable` items marked `skill_candidate`, recurring pitfalls, and `skills_wished`,
when the procedure is reusable across repositories/tasks (not one-off facts). Prefer **updating** an existing
generated skill (in `$skills_home`) over creating an overlapping one. Do not edit seed or personal skills; if one of
them was rated poorly, write a note in `Gaps/` instead.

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
  ## Example
  ## Pitfalls
  ```

  Concrete, tested procedures only (commands, code, checks). Under ~150 lines.
- `evals.json` — 1-3 cases that show whether the skill helps:

  ```json
  {"cases": [{"id": "basic", "prompt": "a realistic task where the skill should help (self-contained; the agent starts in an empty git repo)",
              "checks": [{"type": "skill_invoked"},
                         {"type": "file_exists", "path": "out/result.txt"},
                         {"type": "regex", "target": "output", "pattern": "expected marker"},
                         {"type": "command", "command": "python check.py", "expect_exit": 0}],
              "judge": "rubric for an LLM judge scoring 1-5 (optional)"}]}
  ```

  The factory runs each case (optionally also without the skill, to measure lift) and grades the skill on its eval
  pass rate and on whether the phases that used it succeeded.

New skills start with status `candidate` (the factory writes `meta.json`; do not create it).

## 3. Finish

Reply with a short list of the notes and skills you created or updated.
