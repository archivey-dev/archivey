# Diagnostics: what archivey noticed and did not raise

**In one minute.** Many things in real archives are odd and not fatal: bytes after the
end, a name that displays as another one, a date out of range. Archivey reads the
archive and records each as a `Diagnostic`: a code to test for, a sentence for people,
and the details as data. A policy chooses which codes to ignore and which to raise. The
guide's [Diagnostics](../../docs/errors-and-diagnostics.md#diagnostics) says how to use
them, and the docstrings of `archivey/diagnostics.py` say what each code and each field
means, why a code is or is not in `STRICT`, and which group it is in. This page has the
rules that go across the codes. The overview for maintainers is [page 9 of the
guide](../guide/09-errors-and-diagnostics.md#diagnostics).

## Guarantees

A program uses diagnostics for three things: to refuse an archive that is odd in a way
it cares about, to tell a user what is wrong with a file, and to keep a record of what
was read.

**What a diagnostic says**

| Guarantee | Why |
| --- | --- |
| `code` and the fields of `context` are the contract. `message` is not | A program should never search a sentence |
| `message` has control characters escaped. `context` has the raw values | The first goes to a terminal. The second is compared with `member.name` |
| `to_dict()` can be written as JSON as it is. Raw bytes are base64, in a field whose name says so | Reports end up in structured logs |
| No diagnostic holds a password, a key, or how many passwords were given | They are logged by default |
| Each code is in one group (`code.group`). `DAMAGE` means that the listing may be incomplete, or that a member's data or fields may be wrong or unchecked | "Is this archive damaged?" is one test, and it stays right when a release adds a code |
| What an operation reports for each member is in its result only: a refused or failed member of `extract_all()` is an `ExtractionResult`, and no diagnostic | Two records of one fact can disagree, and a caller would count it twice |
| Whatever archivey logs about an archive has a code, or is in such a result | A program can act on a code and not on a log line |

**Where they are, and how many**

| Guarantee | Why |
| --- | --- |
| `reader.diagnostics` has everything since the archive was opened, detection included. `stream.diagnostics` has that stream's own reads, and the report of a call has that call, also while other threads use the reader | The caller can tell which call found it |
| `counts` is exact, ignored codes included | It is safe to decide on |
| At most `max_retained_diagnostic_references` records are kept for a reader (or for a stream from `open_stream()`), 256 by default. The copy on a member counts as another one, and gives way first, so `member.diagnostics` can be empty for a member that has a diagnostic. `dropped_count` says how many records were not kept | A crafted archive can have a million odd members. A program that needs every record uses `on_diagnostic` |
| A summary does not change after it was taken | It can be compared with a later one |
| A code that is documented as recorded once per stream or reader is recorded, logged and counted once, however often it happens | A seek back in a loop would fill the log |

**Choosing what happens (`DiagnosticPolicy`)**

| Guarantee | Why |
| --- | --- |
| A code in `ignore` is only counted. A code in `raise_on` is recorded and then raises. Every other code is recorded, logged and given to `on_diagnostic` | A code that a program expects can be kept out of its log, and the counts stay right |
| `raise_on` stops the call each time it happens, also for a code that is recorded once | A guard that works only the first time is no guard |
| `DiagnosticRaisedError` holds the diagnostic of the event that raised. When the event comes with a read error, that error is raised in its place, with its own type | Raising on a code must not turn a `TruncatedError` into something the caller does not catch |
| `on_diagnostic` is called in the caller's thread, when the record is already in the summary and in the log, and before the policy raises. Archivey holds no lock then | It can read `reader.diagnostics` and use other readers. A call on the same reader raises `ArchiveyUsageError` |
| An exception from `on_diagnostic` or from a log handler stops the operation and reaches the caller, whatever `on_problem` says | It is the caller's code |
| `STRICT` raises on the codes about the archive's own bytes (`ARCHIVE_INTEGRITY_CODES`), and `PEDANTIC` on all. A patch release adds a code to `STRICT` only when it reports damage that should have been caught before | `STRICT` can stay in a program over updates. `PEDANTIC` will start to raise on codes the program has never seen |
| A code is removed or renamed only as the [stability policy](../../docs/how-it-is-built.md#versioning-and-stability) allows. A new code may come in any release | A policy names codes |
| A code in both sets, a name that is no code, a single string and a mapping raise `ArchiveyUsageError` | Each would leave out what the caller asked for without saying so |

**Four codes whose limits matter**

| Guarantee | Why |
| --- | --- |
| An archive without members is an error only under a policy that raises on `EMPTY_ARCHIVE`, as `PEDANTIC` does and `STRICT` does not. The code is recorded once for a reader, only when the listing ended without an error, and a second code says when the format was only assumed (`EXTENSION_FORMAT_UNCONFIRMED`, `EXPLICIT_FORMAT_LISTED_EMPTY`) | An empty TAR is nothing but zeros, so no check can tell it from a file of zeros ([ADR 0015](../decisions/0015-zero-filled-files-are-valid-empty-tars.md)) |
| A password that the format cannot use fails the open only under a policy that raises on the report, as `PEDANTIC` does and `STRICT` does not. It is reported once, before `open_archive()` returns. A password function is not reported | A program may pass the same password for every file. A function is only asked when there is something to unlock |
| A member read from a damaged header reports `MEMBER_HEADER_DAMAGED` at each read, before any byte, and not when it is listed | A policy that raises on it refuses that member, and the rest of the archive can be read |
| `SOLID_OPEN_REDECOMPRESSES` is decided before the member is decoded | A policy that raises on it saves the work it is there to prevent |

## 1. When to add a code

A new code has to pass both questions:

- **Does it tell the caller something that the call did not already say, and that they
  can act on?** It may be about the archive or about how the caller's request met it. It
  must not repeat `reader.cost`.
- **Is there no result that could hold it?** Where a call returns a report with a row
  for each member, the row is the only place. If a caller then loses the way to stop on
  it, the operation gets an option for that, as `on_problem="stop"` is for
  extraction.

A code goes in a group in the release that adds it, and moves to another one only in a
minor release. It goes into `STRICT` when it says that the archive's bytes contradict
themselves, are damaged or hide something. It stays out when a common tool writes the
shape, when it is about the caller's arguments or way of reading, or when the read has
already failed with its own error. The docstring of `ARCHIVE_INTEGRITY_CODES` has the
reason for each code that is out. Every `DAMAGE` code is in `STRICT`, with three codes
for names beside them, and `EXTENSION_FORMAT_UNCONFIRMED`. That one is not `DAMAGE`
because an intact empty TAR has it, but a strict caller should not take a file of zeros
for an archive on its name alone.

A context class is public only where a format package creates it, and then in
`archivey.formats`. Callers read the fields of `diagnostic.context` without the class,
from the table in `docs/api.md`. After a change to a code or a field, write that table
again with `scripts/checks/diagnostic_fields.py --write`.

Several codes may share one kind of context when a field of it tells them apart.
`_validate_code_context()` checks that field. One code is used in several places only
when it means the same in each. What differs is in its context. A step of detection that
archivey's own fixed limit stops is not reported as `DETECTION_DECODER_LIMITED`: that
code is only for the limit that the caller set, since only that can be raised.

## 2. How one is delivered

`internal/diagnostics_collector.py` does it in this order: resolve the policy, count and
keep the record under the lock, let go of the lock, log, call `on_diagnostic`, raise.

- **One collector for a reader.** Detection writes to the collector that the reader then
  takes over, so nothing is copied, counted twice or renumbered. A member stream and
  `extract_all()` have a scope on it. A stream from `open_stream()` has its own
  collector.
- **A decoder cannot stop in the middle.** A read or a seek holds what would raise,
  brings its own state in order, and then raises the first one. It raises once, and the
  next call is judged anew.
- **Recorded once, judged each time.** `escalate_only()` asks the policy without
  recording. Whoever emits the code knows what "once" means for it.
- **A listing that starts over** repeats what it found before without recording it
  again.
- **`EXPLICIT_FORMAT_LISTED_EMPTY`** needs a second detection. It runs only on an empty
  listing of a file given as a path, since a stream could not be read again.
- **`ENCRYPTED_MEMBER_UNVERIFIED`** is for bytes that were given out before anything
  strong confirmed the password. A read that was confirmed, or gave nothing, does not
  report it.

## 3. Verify

```bash
./scripts/test.sh tests/test_diagnostics.py tests/test_diagnostic_groups.py \
  tests/test_diagnostic_shared_kinds.py tests/test_diagnostic_code_merges.py
```
