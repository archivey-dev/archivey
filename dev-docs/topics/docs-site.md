# The user docs site

**In one minute.** `docs/` is what users read, built by MkDocs. The API reference on it
is generated from the docstrings in `src/`, so a docstring is user documentation.
Everything for maintainers lives in `dev-docs/`, which is not published. Several checks
fail the build when the site would be broken in a way MkDocs only mentions. How to write
a page is in the [`write-user-docs`](../../.claude/skills/write-user-docs/SKILL.md)
skill.

## Rules

| Rule | Why |
| --- | --- |
| Every file in `docs/` is for users and has an entry in the navigation of `mkdocs.yml` and in `llms.txt` | A page outside the navigation is still online and found by search, and nobody maintains it |
| A page links to `dev-docs/` only by its full address on GitHub | The site does not have those files |
| The reference comes from docstrings and never from a page written by hand. It has every name in `archivey.__all__` and in the `__all__` of each public module | A list kept by hand goes stale |
| Each field and enum member has its own docstring, and shows once, in a list | Readers look up a field, not a class |
| A docstring refers to another name with a role (`` :class:`~archivey.ArchiveMember` ``). It shows as a link, or as code when the site has no place for it | Editors understand roles, and a role shown as raw text looks broken |
| A page fits a phone 390 px wide without scrolling sideways. In practice a table has three columns at most, and more become a list | Many people read docs on a phone |
| One page does one job, which its first lines say | A reader knows whether to go on |

## 1. What must be said to users

These are on the site today, and stay when a page is rewritten:

- `members()` gives the whole list or raises, `members_report()` gives what was found
  and the error, and iterating gives the members before it raises
  (`errors-and-diagnostics.md`).
- A TAR cut between two members looks complete, and only `ARCHIVE_EOF_MARKER_MISSING`
  shows it. How to refuse such a file (`errors-and-diagnostics.md`, `formats.md`).
- Which formats store a digest for each member, and how to find duplicates with it, or
  by computing one (`opening.md`).
- What each format needs installed (`install.md`).

## 2. What checks it

| Check | Fails on |
| --- | --- |
| `mkdocs build --strict` | A name in the reference that no longer exists, a broken link |
| `scripts/checks/check_docs_nav.py` | A page that is in no menu or not in `llms.txt`, an entry with no page, a link to a file or heading that does not exist, in this repository or on the site |
| `scripts/checks/check_docs_rendered.py` | A role shown as text, or one that leads nowhere and is not on its list of known cases |

`scripts/check.sh` runs all three. Nothing checks the phone width: look at the built
page. `scripts/docs/griffe_extensions.py` turns fields and enum members into lists and
roles into links.

Why archivey uses one library and not another for a codec is for maintainers and is in
[`library-analysis.md`](../library-analysis.md).
