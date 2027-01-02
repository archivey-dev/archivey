# scripts/

The commands people run sit at the top: `check.sh` (every fast gate), `test.sh` (the
library's test suite), `setup-dev-env.sh` (provision a machine) and
`install-git-hooks.sh`. Everything else is in a folder by kind, because each kind needs
a different sort of attention.

| Folder | What is in it | A change to it runs |
|---|---|---|
| `ci/` | What `ci.yml`, `atheris-fuzz.yml` and `speedups-publish.yml` run to test the library and archivey-speedups: the queue scope rule, the native-module runner, the JUnit summaries, the unrar, unar and 7-Zip installers, the archivey-speedups installed-package tests | every leg |
| `fixtures/` | Generators of the committed test fixtures and the pins library tests read | every leg |
| `checks/` | Repository gates `check.sh` runs: the API surface, the docs tree and links, OpenSpec, tracker URLs, line width | every leg (a library test runs `api_surface.py`) |
| `investigations/` | Benchmarks, stress runs, sweeps and `exploration/`; several are run by workflows or by library tests. A script that only backed a finished study [moves out](../dev-docs/history/records.md) once its page is written | every leg |
| `review/` | The review loop and the review tooling around it | the reduced run (below) |
| `release/` | `release.py` | the reduced run (below) |
| `docs/` | Hooks the docs build loads (mkdocstrings, llms.txt) | the reduced run (below) |
| `tests/` | The tests of everything here; they never import `archivey` | the reduced run (below); the lint job runs them |

"Every leg" means the full run: all of the pull request set on a pull request push,
and all of the merge queue's set in the merge queue. A diff that stays in the last four
folders (or on other paths off `FULL`, such as most docs) gets the reduced run instead.
On a pull request push that is the lint job alone, which runs `scripts/tests/`. In the
merge queue it is the queue's set, on the merged tree, without macOS and PyPy.
`ci/ci_scope.py` holds the rule:
`NOT_FULL` lists the last four folders, and everything else under `scripts/` counts as
a full-run path, a new folder included. `tests/test_ci_scope.py` fails when a library
test reads, or `ci.yml` runs, a file in one of the four.

A new script goes in the folder that matches its kind. If a library test reads it, or
`ci.yml` runs it, it cannot go in a folder that skips legs. Its test goes in `tests/`.
