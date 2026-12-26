# `library` OpenSpec schema

Kept only for the open changes that name it in their `.openspec.yaml`. New changes use
[`plan`](../plan/README.md), which has no delta specs.

The main specs that these instructions name (`openspec/specs/`) are gone. When a change
with this schema ships, its deltas become rules on the handbook pages (`CONTRIBUTING.md`
§"Archiving an OpenSpec change").

Workflow: **proposal → specs + design → tasks**.

Tuned for a developer-facing Python library:

- **Specs** keep OpenSpec’s `### Requirement:` / `#### Scenario:` headers
  (required by `openspec validate`) but prefer signatures + matrices over
  user-story BDD.
- **design.md** holds technical investigations, alternatives, and decisions
  (format parsers, concurrency, codecs, etc.). For trivial deltas, a short
  stub is enough — the file is still required so status stays complete.

## Artifact roles

| Artifact | Role |
| --- | --- |
| `proposal.md` | Why / what / which capabilities |
| `specs/**/*.md` | Normative caller-visible behavior (sparse: signatures / non-goals / MUST-refuse) |
| `design.md` | HOW: investigations, rejected options, module layout |
| `tasks.md` | Checkbox implementation plan |

`specs` and `design` both depend only on `proposal`, so either can be written
first (common for spikes: design before specs crystallize).

## Spec density (summary)

- No user stories; normative `SHALL`/`MUST` only
- Prefer API signatures and markdown tables inside scenarios
- One scenario per behavioral axis; don’t explode edge cases into WHEN/THEN farms
- Don’t restate what type hints already declare
- Put “why we chose X over Y” in design.md or a handbook page, not in requirement prose
- **Thin as you go:** prefer a pytest over a new scenario; when editing a covered
  requirement, collapse/delete redundant scenarios rather than growing the farm. Direction
  and checklist:
  [`dev-docs/discussions/2026-09-specs-to-handbook-and-tests.md`](../../dev-docs/discussions/2026-09-specs-to-handbook-and-tests.md)
