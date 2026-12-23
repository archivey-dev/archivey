# A reader of its own for `open_pipe()`: prototype and comparison

The maintainer asked for this prototype on 23 December 2026, before any public name
merges. It follows [the plan](../agent-api-2026-12/pipe-api.md). Nothing here ships:
`src/` does not change. To run it again: `python
review/pipe-reader-prototype-2026-12/compare.py` (about 30 seconds).

**Status: parked (maintainer, 23 December 2026, project chat), to think more about it.**
No design is chosen, and #2238 waits with it.

## The problem

A ZIP keeps each member's type in its index, at the end. From a pipe, a symlink's
data arrives before anything says that it is a symlink, so `member.is_file` is `True`
in the loop and `False` after it. In a trial in December, 4 of 11 programs published
such a link as a file.

## The designs

| Design | Opener | The pass | It yields |
| --- | --- | --- | --- |
| A | `open_pipe()` | `stream_members()` | `ArchiveMember`, as today |
| B | `open_pipe()` | `stream_members()` | an object with `member_id` and `name` |
| C | `open_pipe()` | `stream_provisional_members()` | `ArchiveMember` |
| D | `open_pipe()` | `stream_provisional_members()` | an object with `member_id` and `name` |
| E | `open_pipe()` | `stream_provisional_members()` | an object with `member_id` and `name_so_far` |

A is what the open pull request for `open_pipe()` does. E is
[`pipe_reader.py`](pipe_reader.py). [`consumer.py`](consumer.py) is the plan's hashing
program before and after.

## What came out

**Recommendation: E.** It is the only design in which every copied loop below fails on
the first member of an ordinary archive, before a symlink ever turns up. The plan's own
proposal is D. It stops `member.is_file`, but a loop that never asks for the type and
stores its results by `member.name` still publishes a link, and the older of two copies,
without an error.

What E does not solve: a caller can still write `results[entry.name_so_far]`. The name
is a hint, not a proof. No fresh programs were written against E, so how well its
messages work is untested.

**Why `name_so_far`, and why no `type_so_far`.** The maintainer asked both.

- The name can change, though rarely, and in these tests only in a ZIP. A directory stored
  with no final slash gains it at the end (`folder` to `folder/`). Where the index and
  the local header give two names, the index wins (`bbb.txt` to `aaa.txt`). The larger
  reason for the suffix is the loop above that keys its results by `member.name`.
- The type changes in ordinary archives: a symlink, a named pipe and a directory with no
  final slash all show as files in a piped ZIP. E gives no type in the loop. A
  `type_so_far` would be right from the start in a TAR, and would say "file" for a ZIP's
  symlink, the mistake this design is meant to stop. Whether to add it is open.

**What a caller loses in E.** Each of these works today on a TAR, whose headers carry
the facts before the data:

- Reading only regular files: `stream is None` still leaves out a TAR's links and
  directories, but the caller cannot ask for the type.
- Uploading each member as it arrives with its size or date: both are in the report,
  after the pass. An upload that must send the size first needs `extract_all()`, or a
  source that can seek.
- One function for files and pipes: the two readers are different types.

Adding a field to the new object later breaks nobody, and taking one away does. That is
the reason to start with two.

**Other calls that hand over a member.** On the prototype:

| Call | What it hands over |
| --- | --- |
| `for member in reader` | Left out: it raises and names the pass |
| `members=` selector (pass and extraction) | The new object. Today a ZIP extraction asks the selector twice, first with an unsettled member |
| `filter=` in `extract_all()` | `ArchiveMember` with its real type. In a TAR, `is_current` can still change |
| `on_progress` in `extract_all()` | **Still unsettled:** `ArchiveMember`, and a ZIP symlink shows as a file while its data is copied |
| `members_report()`, `verify_all()`, extraction results | Settled members |

**What shipping E would need:** the type in `archivey.reader`, `parent=` accepting it (the
prototype unwraps it), the same treatment for `on_progress`, the command line moving to
it, and the docs. `open_archive(pipe=True)` keeps its loop until 0.8.0.

## Measured

The cost of the prototype is within the noise of these runs. A cell is the outcome of the
loop: `right` means the rows a seekable read gives.

### The loop copied unchanged, `reader.stream_members()`

| Loop | Archive | A opener only | B new item | C new name | D both | E both, no `name` |
| --- | --- | --- | --- | --- | --- | --- |
| `if member.is_file` | TAR, one file | right | raises AttributeError | raises AttributeError | raises AttributeError | raises AttributeError |
| `if member.is_file` | ZIP, one file | right | raises AttributeError | raises AttributeError | raises AttributeError | raises AttributeError |
| `if member.is_file` | ZIP, a file and a symlink | **WRONG, silent** | raises AttributeError | raises AttributeError | raises AttributeError | raises AttributeError |
| `if member.is_file` | TAR, one name twice | right | raises AttributeError | raises AttributeError | raises AttributeError | raises AttributeError |
| `if member.is_file` | ZIP, reversed copies and an unlisted entry | **WRONG, silent** | raises AttributeError | raises AttributeError | raises AttributeError | raises AttributeError |
| `if stream is not None`, keyed by name | TAR, one file | right | right | raises AttributeError | raises AttributeError | raises AttributeError |
| `if stream is not None`, keyed by name | ZIP, one file | right | right | raises AttributeError | raises AttributeError | raises AttributeError |
| `if stream is not None`, keyed by name | ZIP, a file and a symlink | **WRONG, silent** | **WRONG, silent** | raises AttributeError | raises AttributeError | raises AttributeError |
| `if stream is not None`, keyed by name | TAR, one name twice | right | right | raises AttributeError | raises AttributeError | raises AttributeError |
| `if stream is not None`, keyed by name | ZIP, reversed copies and an unlisted entry | **WRONG, silent** | **WRONG, silent** | raises AttributeError | raises AttributeError | raises AttributeError |

### The same loop body after the caller changes only the method name

| Loop | Archive | A opener only | B new item | C new name | D both | E both, no `name` |
| --- | --- | --- | --- | --- | --- | --- |
| `if member.is_file` | TAR, one file | raises AttributeError | raises AttributeError | right | raises AttributeError | raises AttributeError |
| `if member.is_file` | ZIP, one file | raises AttributeError | raises AttributeError | right | raises AttributeError | raises AttributeError |
| `if member.is_file` | ZIP, a file and a symlink | raises AttributeError | raises AttributeError | **WRONG, silent** | raises AttributeError | raises AttributeError |
| `if member.is_file` | TAR, one name twice | raises AttributeError | raises AttributeError | right | raises AttributeError | raises AttributeError |
| `if member.is_file` | ZIP, reversed copies and an unlisted entry | raises AttributeError | raises AttributeError | **WRONG, silent** | raises AttributeError | raises AttributeError |
| `if stream is not None`, keyed by name | TAR, one file | raises AttributeError | raises AttributeError | right | right | raises AttributeError |
| `if stream is not None`, keyed by name | ZIP, one file | raises AttributeError | raises AttributeError | right | right | raises AttributeError |
| `if stream is not None`, keyed by name | ZIP, a file and a symlink | raises AttributeError | raises AttributeError | **WRONG, silent** | **WRONG, silent** | raises AttributeError |
| `if stream is not None`, keyed by name | TAR, one name twice | raises AttributeError | raises AttributeError | right | right | raises AttributeError |
| `if stream is not None`, keyed by name | ZIP, reversed copies and an unlisted entry | raises AttributeError | raises AttributeError | **WRONG, silent** | **WRONG, silent** | raises AttributeError |

### The plan's hidden pairs, on the prototype (E)

| Check | Result |
| --- | --- |
| A source that can seek gives what a pipe gives (8 archives) | pass |
| It is never asked to seek | pass |
| The same from a start position past 0 | pass |
| The same with short reads | pass |
| 7z is refused from both | pass |
| Reversed copies: pass ids 0, 1, 2; report ids 0, 2; current `dup` is 0 | pass |
| The hashing program is right on every archive, before and after | pass |
| Leaving early frees the reader; the report then finishes it | pass |
| So does an exception in the block | pass |
| An entry keeps its meaning after the pass | pass |
| Extraction: the selector sees entries, the filter sees the real type | pass |
| A nested archive opens with `parent=` | pass |

### What the copied loop raises in E and B, on a TAR with one file

- **E both, no `name`:** `a pipe reader has no stream_members(): it cannot know a member in full before the archive ends. For the data as it arrives, use `with reader.stream_provisional_members() as entries:`; for the members, use reader.members_report() (it reads to the end).`
- **B new item:** `PipeMember has no 'is_file': the archive may say more about this member after its data, so a pipe pass gives only name_so_far and member_id. After the pass, reader.members_report().members has it in full: keep your result by member_id and look it up there.`

### What a type checker flags in the copied loop

| Checker | Line | A opener only | B new item | C new name | D both | E both, no `name` |
| --- | --- | --- | --- | --- | --- | --- |
| ty | the method | - | - | error | error | error |
| ty | `member.is_file` | - | error | - | - | - |
| ty | `member.name` | - | - | - | - | - |
| ty | a helper typed `ForwardArchiveReader` | - | error | error | error | error |
| pyrefly | the method | - | - | error | error | error |
| pyrefly | `member.is_file` | - | error | - | - | - |
| pyrefly | `member.name` | - | - | - | - | - |
| pyrefly | a helper typed `ForwardArchiveReader` | - | error | error | error | error |
| ty | `member.is_file`, method renamed | no such method | no such method | - | error | error |
| ty | `member.name`, method renamed | no such method | no such method | - | - | error |
| pyrefly | `member.is_file`, method renamed | no such method | no such method | - | error | error |
| pyrefly | `member.name`, method renamed | no such method | no such method | - | - | error |

### Cost: 1,500 files of 20 KB, best of 7 interleaved runs

| Archive | Program | First bytes | Total | Python peak |
| --- | --- | --- | --- | --- |
| ZIP | pipe, today | 1.2 ms | 0.23 s | 3.7 MB |
| ZIP | pipe, prototype | 1.0 ms | 0.23 s | 3.7 MB |
| ZIP | file | 26.1 ms | 0.17 s | 32.2 MB |
| TAR.GZ | pipe, today | 1.8 ms | 0.31 s | 2.9 MB |
| TAR.GZ | pipe, prototype | 1.7 ms | 0.33 s | 2.9 MB |
| TAR.GZ | file | 1.9 ms | 0.36 s | 4.2 MB |
