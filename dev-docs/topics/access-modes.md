# Access modes, sources and cost

**In one minute.** Archivey reads in one of three ways. By default the caller
may read members in any order. `streaming=True` promises one pass from start to end over
a source that can seek, and `open_pipe()` reads the source once, as a pipe is read,
whatever the object can do. The caller chooses, and archivey never changes the way
because of the object it was given. `reader.cost` says what the archive will cost to
read, and never allows or refuses anything. The guide's [pipes and
files](../guide/07-pipes-and-files.md) page tells why it is so and what each format
gives up on a pipe, and users read [`docs/reading.md`](../../docs/reading.md).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows are the
contract. Rows also stated in `docs/reading.md` change only together with that page.
Everything else on this page describes how it works today and may change. Which formats
can be read from a pipe is in
[`docs/formats.md`](../../docs/formats.md#reading-from-a-pipe), and what other calls
raise beside a running pass is with the rules for threads and passes.

**The three ways to read**

| Guarantee | Why |
| --- | --- |
| By default the source must be able to seek, and every method works, in any order, as often as wanted | Code tested on one format works on all of them |
| With `streaming=True` or `open_pipe()` there is one pass, on every format: `stream_members()`, iteration or `extract_all()`. A second one raises `ArchiveyUsageError`, also after a `break`. `members()`, `get()`, `open()` and `read()` raise from the start, even where an index would make them cheap | The caller asked to be stopped when their code would read an archive twice, and a test on a ZIP must catch what would be slow on a `.tar.gz` |
| `streaming=True` gives the same members, metadata and errors as the default. The one difference is a TAR with a damaged header, where the pass looks ahead 4 MiB for the next header and the default has no limit | It is a promise about the calling code, and not another way to understand the archive |
| **A source that cannot seek opens only with `open_pipe()`.** Otherwise it raises `StreamNotSeekableError` before any member, and the message says what to do | A pipe can be read once, and only in some formats, so the caller chooses it. A socket passed by accident is found at once |
| **Archivey never copies such a source to memory or disk behind the caller's back.** A RAR or a 7z from a pipe is refused, and the caller copies it to a file first or passes `open_pipe(allow_temp_copy=True)` | Someone who streams a large file does so to avoid a copy |
| `open_pipe(allow_temp_copy=True)` opens every format the installed readers open. A format that reads from a pipe is not copied. Any other is copied, and so are a ZIP and one not recognised from its start, or whose start names a format that a marker at the end can overrule (a bare bzip2 or xz stream, which may be a DMG). The copy goes to a temporary file within `SpoolLimits.max_bytes`, is read as a file is, and is removed when the reader closes | One call can serve any archive a program is sent, and the caller has agreed to the disk space |
| In a loop over a ZIP from a pipe, a member's field that only the index at the ZIP's end decides raises `ArchiveyUsageError` (`type`, `is_file`, `mode`, `comment` and the rest). It never holds a guess. The same objects are filled in when the index has been read | A guess is right for most archives, so code that trusts it passes its tests. A raise fails on the first ZIP, whatever it holds |
| With `open_pipe()` the result depends on the bytes, the name and the arguments, and not on whether the object can seek. Archivey never seeks the object | Code meant for a pipe can be tested with a file |
| A format that cannot be read from a pipe says so, before it says that a package is missing | Installing the package would not help |
| `open_pipe()` refuses a directory and a set of volumes, does not take `concurrent_operations`, and `streaming=True` refuses it | One stream cannot carry them, and one pass cannot serve two readers |
| `members_report()` works in every mode. On a one-pass reader it runs what is left of the pass and returns everything seen, or raises `ResourceLimitError` where the rest crosses a listing limit | It is the way to a full list after a loop that stopped early |
| `members_report_if_available()` never reads anything and never uses up the pass. It returns the list when archivey already has one, and else `None` | A program can show a total when it is free |
| Members from that call are the same objects that later calls return, and a link whose target is stored as member data is filled in on them later | A program can keep them |

**The source**

| Guarantee | Why |
| --- | --- |
| Archivey closes what it opened and never what it was given, also when opening fails | The caller may go on using the file |
| A source whose `read()` returns fewer bytes than asked works like any other. One with nothing ready (`None`) raises `BlockingIOError`, also in the middle of an archive | A socket returns what it has. Taking that for the end would report a good archive as cut, or list half of it |
| A length written in the archive never decides how much memory is asked for at the source | A 55 KiB file can claim a directory of 4 GiB |
| From a pipe, archivey reads ahead only what recognising the format needs, at most 2 MiB, and what a decoder asks for | A sender that waits for an answer is not blocked by a large buffer |

**Cost**

| Guarantee | Why |
| --- | --- |
| `reader.cost` is there from the open, reads no member, and does not change, whatever is read later. The one exception is a CPIO file with a compressed later archive that the open could not see ([Cost of several archives](../formats/cpio.md#cost-of-several-archives)) | A program decides how to read before it reads |
| `access_cost` says whether reaching a member can mean decompressing others (`SOLID`), `listing_cost` what a listing has to read, `stream_capability` whether the source could seek | Each answers a question a program asks: loop or look up, list first or not, try again or not |
| `StreamCapability` values can be compared, `FORWARD_ONLY < SEEKABLE`. `ListingCost` and `AccessCost` values cannot | "Is this source good enough" is a real question. The kinds of work are not one better than the other |
| Cost never allows or refuses a call | A call that works on one archive must not fail on another because it is slower |

## 1. How a source is read

Every source crosses one boundary and becomes an `ArchiveSource`, which gives the
backends full reads, bounded reads, the borrowed close and the cheap facts (path, size,
name), so no backend repeats them. `detect_format` is outside it, except for an
`fsspec.core.OpenFile`.

| Source | What is put in front of it |
| --- | --- |
| A path | Python's own file buffer, opened on first use |
| A stream that can seek and is buffered (`BytesIO`, `open()`) | Nothing |
| A stream that can seek and is not | A buffer of fixed size |
| A stream that cannot seek | What detection looked at, handed out again to the first reads |
| An `fsspec.core.OpenFile` | The range planner, whose size is a fact from the store |

A `size` attribute that a caller's stream carries is a claim. It is used for reporting
and by detection, and bounds no read.

With `open_pipe()` the wrapper goes on before anything measures the object, so a source
that can seek has no path, no size and no volumes for the code behind it. Its name
stays, and so do the change checks of an `OpenFile`.

**Messages at open.** After detection the message asks for a new source, since the start
of this one was read. With `format=` nothing was read, and it says that instead.

**The index comes first.** On a format with an index, a one-pass reader reads the whole
index before its first member, so a loop that stops at once has paid for it (maintainer,
2026-11-24). On an ISO that is about 0.65 s for 20,000 members.

**What `members_report_if_available()` has.** After the open: the full list for a format
with an index (ZIP, 7z, RAR, ISO, CAB and others) and for a single compressed file, when
the source can seek. For a directory or a TAR: nothing until a
listing or a pass has ended. After damage: the members found, with the error.
`members()` still raises then. After a listing limit: nothing.

## 2. The cost receipt

| Archive | `listing_cost` | `access_cost` |
| --- | --- | --- |
| ZIP, 7z that is not solid | `INDEXED` | `DIRECT` |
| Solid 7z | `INDEXED` | `SOLID` |
| Plain TAR | `REQUIRES_SCANNING` | `DIRECT` |
| `.tar.gz`, macOS package | `REQUIRES_DECOMPRESSION` | `SOLID` |

A caller who reads a solid archive out of order hears it twice: from `SOLID` at the
open, and from one diagnostic when data really is decompressed again
(`SOLID_OPEN_REDECOMPRESSES` for 7z and RAR, `STREAM_REWIND_REDECOMPRESSES` for about 1
MiB or more of a compressed TAR).

`solid_block_count` counts the parts that hold several members, and `notes` are short
texts about the archive. What happens while reading (a slow seek, a lost index) is a
diagnostic and not a change of the receipt. In the CPIO exception above the receipt
changes and no diagnostic is reported. What detection read is on the detection
result, since it happens before there is an archive.

## 3. Decisions

- **Two booleans, no "auto" mode** ([ADR
  0004](../decisions/0004-streaming-bool-not-intent-enum.md); `pipe=` by the maintainer,
  2026-11-21, moved to `open_pipe()` on 2026-12-22).
- **No silent copy of a pipe** ([ADR
  0010](../decisions/0010-no-silent-buffer-nonseekable.md)). A copy the caller asks for
  is an argument of `open_pipe()` (the maintainer, in the project thread "Design a
  separate reader for pipes", 2026-12-26). It reuses
  `SpoolLimits.max_bytes` and has no limit of its own.
- **A ZIP is read from a pipe with its unknown fields raising** (the maintainer,
  2026-12-27; [ZIP handbook](../formats/zip.md)). `extract_all()` refuses it, since
  links and modes are known too late, and `allow_temp_copy=True` copies it.
- **Seeking and parallel streams are switched on by name**
  ([ADR 0003](../decisions/0003-member-streams-opt-in.md)).

## 4. Verify

```bash
./scripts/test.sh tests/test_cost_receipt.py tests/test_archive_source.py \
    tests/test_pipe_mode.py tests/test_pipe_temp_copy.py tests/test_short_read_sources.py tests/test_source_ownership.py
```
