# `library` OpenSpec schema

Default OpenSpec workflow: **proposal → specs + design → tasks**.

Tuned for a developer-facing Python library:

- **Specs** keep OpenSpec’s `### Requirement:` / `#### Scenario:` headers
  (required by `openspec validate`) and state the obligation with a concise scenario.
- **design.md** holds technical investigations, alternatives, and decisions
  (format parsers, concurrency, codecs, etc.). For trivial deltas, a short
  stub is enough — the file is still required so status stays complete.

## Activate

```yaml
# openspec/config.yaml
schema: library
```

Or per change: `openspec new change <name> --schema library`

## Artifact roles

| Artifact | Role |
| --- | --- |
| `proposal.md` | Why / what / which capabilities |
| `specs/**/*.md` | Normative caller-visible behavior |
| `design.md` | HOW: investigations, rejected options, module layout |
| `tasks.md` | Checkbox implementation plan |

`specs` and `design` both depend only on `proposal`, so either can be written
first (common for spikes: design before specs crystallize).

## When to use something else

| Schema | Use when |
| --- | --- |
| `library` (default) | Normal and hard library changes |
| `minimalist` | Tiny deltas where proposal + design are overhead |
| `spec-driven` | Prefer the stock four-artifact wording (same shape as `library`) |

## Spec density (summary)

- No user stories; normative `SHALL`/`MUST` only
- Keep signatures in code and concrete variants in tests.
- Preserve distinct guarantees when trimming scenarios.
- See [Working with the
  specs](../../../CONTRIBUTING.md#working-with-the-specs-please-read) for scope and
  authority.
