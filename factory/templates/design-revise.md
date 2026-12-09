## Mode: revision $revision (PR review feedback)

The change is already published as a pull request. Reviewers asked for changes. The change request (triaged
summary + original comments): `$change_request` — read it completely.

The current, previously verified design, Lean spec, verification plan and proof are in `$docs_dir` (`design.md`,
`design.json`, `spec/`, `verification-plan.json`, `proof.md`). **Update the design in place**:

- keep ids stable for everything that does not change; add new ids for new requirements/assumptions/decisions;
- change or remove items only where the feedback requires it, and say so;
- if feedback contradicts an earlier requirement, the reviewer wins: update the requirement and its rationale;
- add a section **Revision $revision** at the top of `design.md`: what the reviewers asked, what changes in the
  design, and which ids are new/changed/removed.

If this revision already failed before (see `$history`), learn from those failures first.
Previously validated evidence ($guards) will act as regression guards unless your change intentionally alters that
behaviour; mention any such intentional behaviour change explicitly in the Revision section.
