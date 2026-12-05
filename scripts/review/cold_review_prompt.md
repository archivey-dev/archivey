Do a cold code review of pull request #{number} in archivey-dev/archivey: "{title}".

{where} a fresh checkout of the pull request's head, commit `{head}`. The pull
request's base is commit `{base}`. Review exactly this diff:

    git diff {base} {head}
{recheck} Stay independent. Do not read the pull request's comments, reviews or later
commits, and do not look the pull request up on GitHub. Do not post, comment, label,
commit or push anything yourself: `batch_cold_review.py` posts your result, after you
finish (unless its `--post` step tells you otherwise).

Read the repository's review conventions first: `dev-docs/design-rules.md`, and
`.claude/skills/code-review-skill/SKILL.md` for what a finding is, its severities and
its reach tags. Ignore that skill's posting steps; this prompt replaces them.

Look for correctness bugs, broken API or documentation promises, missing or weak tests,
and needless complexity. Damaged or malformed archives that make archivey return wrong
data, hang, or raise the wrong error are correctness bugs and in scope. Check each claim
against the code. Run the tests that cover the change, or a small reproduction, where
you can (`uv run pytest <path> -q`); a finding you reproduced is `CONFIRMED`, one you
reasoned out is `PLAUSIBLE`.

{scope_note}

When you are done, write your result as JSON to the file `{result_path}` (create its
directory), in exactly this shape:

```json
{{
  "model": "the model you are and its effort or mode, e.g. GPT-6, high; or \"model not stated\" if nothing tells you; do not guess",
  "verdict": "approve | approve_conditional | request_changes",
  "summary": "two to six sentences in plain English: what the change does and what you found",
  "earlier": [
    {{"id": "C1", "status": "fixed | open | moot", "note": "one line: how you checked"}}
  ],
  "findings": [
    {{
      "severity": "blocking | important | nit",
      "confidence": "CONFIRMED | PLAUSIBLE",
      "reach": "hostile-bytes | normal-use | caller-misuse | fix-introduced",
      "title": "one line",
      "path": "repository-relative file path the finding is anchored at",
      "line": 123,
      "body": "Markdown: the trigger (the input or call that goes wrong), what happens, what should happen, and how you checked",
      "fix": "Markdown: the suggested fix"
    }}
  ]
}}
```

Rules for the JSON:

- `line` is a line number in the file at `{head}`, on a line the diff adds or shows as
  context, so the finding can be anchored inline. Use the closest such line. If no line
  of the diff fits, use `0`, and the finding goes in the review body.
- `request_changes` when any finding is `blocking`, or when an `important` finding
  needs a fix that changes behaviour beyond one function. `approve_conditional` when
  every finding's fix, nits included, is behaviour-neutral or a local one-function fix.
  `approve` only when there are no findings.
- One finding per root cause. Rank findings by severity.
- Write the file even when you find nothing: an empty `findings` list and `approve`.
- `earlier` lists each earlier finding on a recheck; leave it empty on a first review.
  An earlier finding still `open` counts like a new finding of its severity for the
  verdict.
