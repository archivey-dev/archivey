# `plan` OpenSpec schema

The default workflow: **proposal → design → tasks**, plus a one-minute `brief.md`.

It has no delta specs. The contract is the handbook, the user docs and the tests, so a
change moves a rule by editing the page and the test in the pull request that ships it.
`openspec new change <name>` writes `skip_specs: true` into the change, which is what
lets `openspec validate --strict` pass without deltas.

| Artifact | Role |
| --- | --- |
| `proposal.md` | Why, what, and which handbook or user-doc rules change |
| `design.md` | How: investigations, rejected options, module layout. A short stub for a trivial change |
| `tasks.md` | Checkbox implementation plan |
| `brief.md` | A summary that can be read aloud in under a minute |

A change too small to need a proposal and a design needs no change folder: put the brief
in the pull request ([`dev-docs/pair-workflow.md`](../../../dev-docs/pair-workflow.md)).

The `library` schema, with delta specs, stays only for the open changes that name it in
their `.openspec.yaml`. Start no new change with it.
