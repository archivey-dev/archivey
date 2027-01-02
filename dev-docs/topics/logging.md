# Logging

**In one minute.** Archivey logs through the standard `logging` module, under one logger
named `archivey`, and never decides what happens to a record: it adds no handler, level
or formatter. What it logs about an archive is a
[diagnostic](../guide/09-errors-and-diagnostics.md) written out as text, so nothing
about an archive is known only to the log.

## Guarantees

What callers may rely on, with why each rule is worth keeping. Rows also stated in
[`docs/errors-and-diagnostics.md`](../../docs/errors-and-diagnostics.md) change only
together with that page. Everything else here may change.

| Guarantee | Why |
| --- | --- |
| Every record goes to a logger under `archivey`, and archivey configures none of them | The application owns its logs. One name is enough to silence, raise or route all of archivey |
| Each diagnostic that is not ignored writes one record. It is a WARNING, except for the few codes `docs/errors-and-diagnostics.md` lists, which are INFO | A script that calls `logging.basicConfig()` sees what is wrong with an archive. The INFO codes fire on ordinary archives or on the caller's own access pattern, so a warning would be noise |
| A diagnostic the policy ignores writes no record, and is still counted | Turning a code off must quiet it, without making the summary wrong |
| What a warning says about the archive is also in the diagnostics or, for how extracting a member ended, in that member's `ExtractionResult` | A program can act on a value and cannot act on a log line |
| The record of a diagnostic carries `diagnostic_code` and `diagnostic_occurrence_id`. The message text is for people and may change | A structured log can group and count by code, without matching words |
| The record is written before `on_diagnostic` is called and before the policy raises | When a policy stops the operation, the log already says why |
| An exception from an application's log handler reaches the caller, and archivey holds no lock while the handler runs | A handler that opens an archive or closes the reader must not hang, and archivey does not hide the application's own bug |

## How it works

`internal/logs.py` names every logger (`archivey.detection`, `.normalization`,
`.extraction`, `.backends`, `.streams`, `.integrity`, `.diagnostics`). The names say
which part of the library wrote the record, and the list may grow. There is one
`backends` logger for all formats, because the archive's format is in the diagnostic.

`internal/diagnostics_collector.py` writes the record after it has counted and kept the
diagnostic. The codes logged at INFO are `_INFO_LOG_CODES` in `diagnostics.py`, whose
docstring gives the reason for each; a test holds the user page to that list.

Other warnings are only logged, because they are about the machine, a package or the
call: a scratch or staging file that could not be removed, a package that is installed
but fails to import, a rapidgzip child that cannot start, a bug in a plugin's probe or
codec, a close that failed after another error (also a note on that error), and an
`OpenFile` that fsspec decompresses.

## Verify

```bash
./scripts/test.sh tests/test_logs.py tests/test_diagnostics.py
```
