# Grading brief: skill `$skill`

An agent was given the task below (variant: with or without the skill; you are not told which on purpose). Grade the
**result** against the rubric. The agent's working folder is `$sandbox` (inspect files there; do not modify them).

## Task given to the agent

$case_prompt

## Rubric

$rubric

## Agent's final message (tail)

```text
$output
```

Write `$out_json`:

```json
{"score": 1, "reasons": "short justification citing concrete evidence (files, output)"}
```

`score` is an integer 1–5 (1 = failed the task, 3 = acceptable with issues, 5 = fully meets the rubric).
Reply DONE when the file is written.
