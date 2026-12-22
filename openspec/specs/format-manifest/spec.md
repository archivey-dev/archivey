# Format Manifest

## Purpose

Core describes every format it reads as data: one entry per format in a table inside
`archivey`, in the shape a plugin package's manifest will have. The registry and
detection read the entries without importing the readers, so `import archivey` loads
no reader and a format's reader loads when that format is first needed. The plan is
`openspec/changes/plugin-platform` (design.md §1 and §3); discovery of other packages'
manifests, the hint table and name ownership come in its later steps.

## Related specs

| Spec | Relationship |
| --- | --- |
| `backend-registry` | Registers core's backends from the table on its first use |
| `format-detection` | Reads signatures, extensions, trailers and refinements from the entries |
| `format-plugins` | The handler declarations an entry repeats as data |

## Requirements

### Requirement: Core's formats are entries in one table

Core SHALL list every format it reads as an entry in one table inside `archivey`
(`internal/format_table.py`). An entry for a reader written against `archivey.formats`
SHALL name its handler by dotted path and SHALL repeat, as data, what the handler
declares as class attributes: the format, its extensions, its signatures at a fixed
offset, the dotted path of its content probe, whether it takes a password, what it
requires and the install hint, whether it reads in one pass, whether it decodes names
in an encoding, and for an indexed handler the reason it cannot read a forward-only
source.

The entry SHALL also carry what a handler cannot declare yet, which only the entry
holds: its trailers and the formats they preempt, a refinement of another format (by a
check's dotted path), a check to run before open, whether its signature may sit behind
a self-extracting stub (with the stub-hit validator, and whether its reader scans the
stub itself), and whether its reader searches past damage in salvage mode. A reader
written against `BaseArchiveReader` SHALL be named by the dotted path of its backend
class until it becomes a handler.

A test SHALL hold every field the entry repeats from its handler equal to the handler's
declaration, and SHALL import every dotted path the table names.

#### Scenario: table and handler agree

| Case | Expected |
| --- | --- |
| An entry's extensions, magic, `sequential`, `uses_encoding` or `non_seekable_reason` differ from its handler's | `tests/test_format_table.py` fails |
| An entry names a probe, refinement check, stub validator or pre-open check that does not import | `tests/test_format_table.py` fails |

### Requirement: The registry is built from the table on its first use

`import archivey` SHALL import no reader module. The registry SHALL register core's
whole table on its first use (an open, `detect_format()`, `format_availability()`,
`list_supported_formats()`), once per process, from every thread at once without
listing part of the table. A registration that fails or is interrupted SHALL leave the
registry as it was, so that the next use registers again from the start.

A format whose reader is written against `archivey.formats` SHALL be registered from its
entry alone. Its handler module SHALL be imported on the first open of the format, or
earlier when detection first calls its content probe, refinement check or stub
validator. A content probe whose module fails to import SHALL count as no match and
log a warning that names the probe; a refinement check or stub validator whose module
fails to import SHALL raise.

#### Scenario: what loads when

| Case | Expected |
| --- | --- |
| `import archivey` | No module that core's table names is imported (no reader module) |
| First use of the registry | Only the `BaseArchiveReader` modules are imported |
| Opening an ar archive in a fresh process | `ar_reader` is the only handler module imported |
| A ZIP, a `.tar.gz` or a file that is no archive, opened in a fresh process | No handler module is imported |
| Eight threads use the registry first at the same time | Each sees all of core's formats |
| Ctrl-C during the first registration | The next use registers the whole table |
| A fork while another thread registers | The child registers, and does not deadlock |
