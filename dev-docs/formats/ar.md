# ar

Current maintainer truth for Unix ar archives: static libraries (`.a`, Windows `.lib`) and
the outer layer of a `.deb` package. The format is a magic and then one header after
another, with no index, so archivey reads it in one forward pass, from a pipe and inside a
compression stream too. The reader is written against `archivey.formats`, the API a
format added from outside uses, and ships in
[`archivey-package-formats`](../../packages/archivey-package-formats/README.md), as
RPM's does ([RPM](rpm.md) says what archivey itself keeps). Its salvage search is
archivey's, which has no public name yet (`archivey.internal.salvage`).

## At a glance

| | |
| --- | --- |
| Read | Yes. `archivey_package_formats/ar.py`, an `ArHandler` (`SequentialFormatHandler`) and an `ArReader` (`SequentialReader`), named by the package's `archivey-manifest.toml` |
| Write | **Not shipped**, for any format ([writing design](../investigations/archive-writing-design.md)) |
| Source | A file, a stream that can seek, or a pipe (`pipe=True`). Inside any single-file compression stream (`.a.gz`, `.ar.xz`, …), as TAR is |
| Listing cost | `REQUIRES_SCANNING`, header by header; inside a compression stream, `REQUIRES_DECOMPRESSION`, as a compressed TAR is |
| Access cost | `DIRECT` from a source that can seek; inside a compression stream, `SOLID`, as a compressed TAR is |
| Dependencies | archivey |
| Encryption | None |
| Checksums | None. Damage shows only as a header that does not parse |
| Name encoding | Bytes. UTF-8 first, then `fallback_encoding`, then escaped, as in every format |
| Refuses | A thin archive (`!<thin>\n`), with `UnsupportedFeatureError` |
| Contract | [Guarantees](#guarantees) below, with the tests in §8. No OpenSpec spec |

Not here, though a reader might look for it: `ArchiveInfo.format_version` is always
`None` (the dialect is in `extra["ar.dialect"]`, [Guarantees](#guarantees)), the symbol
table's contents are not exposed, and the members of a thin archive are not followed to
the files it names.

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. §6 holds the longer reasoning where a row needs more than a sentence. Rows also
promised in the public docs (`docs/formats.md`, ar) change only together with that page.
Anything else on this page describes how the reader behaves today and may change.
Behaviour every reader shares (the reader API, `format=` spellings, detection, limits,
extraction rules) is not repeated here. The tests in the files §8 runs explore each
row's cases.

| Guarantee | Why |
| --- | --- |
| Both dialects can be read forward-only: from a file, a seekable stream or a pipe, and inside the single-file compression streams archivey reads. This promises the capability, not that every operation makes exactly one pass | Callers can process an archive as it arrives, without keeping a seekable copy. The format allows it: there is no index and no trailer (§1) |
| Every listed member is a `FILE` | Callers can treat every member as a regular file. ar has no directory or link entry, and mode bits from the archive never make one, so extraction never creates a link the archive chose |
| Reading an uncompressed ar archive needs `archivey-package-formats` and no third-party library; a compression wrapper may need its own | Static libraries and `.deb` packages are read by build and packaging tools, which should not need a compiled library; the format needs only header parsing |
| `format_version` is `None` | GNU and BSD are dialects, and neither is a version of the other; the dialect is in `extra["ar.dialect"]`. TAR, whose dialects (v7, ustar, GNU, PAX) are the nearest precedent, reports `None` too |
| Symbol tables are skipped, not listed; `extra["ar.symbol_table"]` says one was seen | A symbol table is the linker's index, not a file the caller put in. GNU ar `t`, bsdtar and llvm-ar hide them too. Callers that care (a build tool checking for `ranlib`) can still ask |
| `extra["ar.dialect"]` is `"gnu"` or `"bsd"` when the walk has seen dialect evidence (a name or a symbol table), and absent when it has not. Zero listed members does not mean no evidence: a symbol table alone sets it | Callers must be able to tell GNU, BSD and unknown apart, so archivey never guesses a dialect |
| Both keys are final once a complete walk ends. During a streaming walk they may still change, but they never claim a symbol table or dialect the walk has not reached | Callers can inspect the evidence gathered so far; only a completed walk sets the final values (a streaming walk can see `ar.dialect` go from `"bsd"` to `"gnu"`, §2.2). The reader stays free to change when it records evidence |
| An archive holding only `!<arch>\n` is valid and lists zero members, with diagnostics under the ordinary policy | ar has no minimum member count and no trailer, so an empty archive is what `ar rc` writes with no files |
| The reported costs follow the shared cost model's access model. Today: plain ar is `REQUIRES_SCANNING` listing and `DIRECT` access; inside a compression stream, `REQUIRES_DECOMPRESSION` and `SOLID` | Callers choose between a sequential pass and lookups by these values. A future wrapper with independent access may report a cheaper cost |
| A BSD name over 64 KiB, or longer than its member, raises `CorruptionError` before its bytes are read | A damaged length must not decide the size of a buffer (§6, DR-9) |
| The `//` table is charged to `max_metadata_bytes` before it is read, in one total with the members | The table is archive-controlled text of any length; charging first keeps one oversized table from being read before the limit applies (§4, DR-9) |
| Padding a writer counts in a member's declared size (macOS `\n` padding to 8 bytes) stays in the member's bytes. The one alignment byte after an odd-sized member, outside its size, is never part of it | Removing counted padding would need a guess about which trailing bytes belong to the file; other readers keep them too (§6). The alignment byte is outside the size the writer declared (§1) |
| A thin archive raises `UnsupportedFeatureError` at the open, never `FormatDetectionError` | The caller learns the file is ar and what is missing, rather than that it is not an archive. Following its members would read files the caller did not hand over (§6) |
| In salvage mode, members after damage are listed with `MEMBER_FOUND_BY_SCAN`; a `/n` name whose table was lost keeps its raw name with `"name"` unchecked; a found `//` table names the members after it | Salvage recovers what the bytes still show and marks what it could not check (§2.2) |

## 1. Shape

- **A magic, then headers back to back, and nothing at the end.** `!<arch>\n`, then each
  member as a 60-byte header, its data, and one `\n` pad byte when the data length is
  odd. With no index and no trailer, listing is a walk, the walk works on a pipe, and an
  archive cut on a header boundary is indistinguishable from a shorter whole one.
- **The header is ASCII, space-padded, fixed width.** Name (16), mtime (12, decimal), uid
  (6), gid (6), mode (8, octal), size (10, decimal), then `` `\n ``. A numeric field may
  be blank, which lists as `None`. Every member is a file: ar has no directories or
  links, so a member's mode is never trusted to make one.
- **Two dialects, told apart by how a long name is stored.** Names longer than 15 bytes
  do not fit, and the dialects put them in different places:
  - **GNU** (System V, also Windows `.lib`): a short name ends with `/`. A member named
    `//` holds the long names, each ended by `/\n` (or `\0` in Windows libraries), and a
    member named `/123` takes the name at offset 123 of that table. The table comes
    before the members that use it, so the walk keeps it for the rest of the pass.
  - **BSD** (and macOS): a short name is stored as it is. A member named `#1/20` has a
    20-byte name at the start of its data area, which the header's size counts, so its
    data starts after the name.

  Nothing in the magic says which dialect follows, so the dialect is known only once the
  walk reads a name or symbol table spelled in one dialect's own way.

## 2. The pipeline here

### 2.1 Identify

`!<arch>\n` at offset 0 is exact magic, and `!<thin>\n` at 0 is claimed too, so a thin
archive is refused by name rather than with `FormatDetectionError`. Inside a compressor,
the inner-container probe finds `!<arch>\n` in the first decoded bytes as it finds TAR's
`ustar`. The extensions are `.a`, `.ar` and `.lib`. Nothing here is a content probe.

### 2.2 Open and list

The walk (`ArReader.walk`) reads each header, resolves the name, and yields one member
per file:

- **Symbol tables** (`/`, `/SYM64/`, the `/<ECSYMBOLS>/` and `/<XFGHASHMAP>/` of Windows
  libraries, `__.SYMDEF` and its `SORTED` and `_64` forms, as a name field or as a BSD
  `#1/` name) are the linker's index, not files. The walk skips
  them, and `ArchiveInfo.extra["ar.symbol_table"]` says whether one was seen.
- `extra["ar.dialect"]` is `"gnu"` or `"bsd"`, and absent until the walk sees a name or
  a symbol table. A GNU name spelling (a `//` table, a `/123` name, a short name ending
  in `/`) sets `"gnu"` whenever it appears. Anything else (a symbol table of either
  dialect, a `#1/` name, a bare short name) sets its dialect only while none is set.
- Both keys say what the walk has seen so far: in a streaming pass over an archive with
  the table after a file, `ar.symbol_table` turns true when the walk reaches it. GNU ar
  and llvm-ar write it first.
- mtime, uid, gid and mode map to the member's fields; a blank field is `None`, and a
  timestamp past `datetime`'s range (12 decimal digits reach the year 33658) is
  `modified=None`.

With `ArchiveyConfig(salvage=SalvageLimits())`, where a header fails, the walk searches
forward at 2-byte steps for the next header that passes the search's check and lists
every member after the damage with `MEMBER_FOUND_BY_SCAN`. A GNU `/123` name whose table
was lost keeps that raw name, with `"name"` in `unchecked`; a found `//` table names the
members after it (`openspec/changes/archive/2026-12-06-salvage-mode`, design decision
8). A `.deb` uses the same search on its ar level.

### 2.3 Member data

Nothing here is format-specific: a member's data is the span after its header (after the
name, for a BSD `#1/` member), and archivey reads and skips it itself, checking each
member's length, as for every format read through `archivey.formats`.

### 2.4 Extract

Nothing here is format-specific. Every member is a `FILE`, and names go through the same
extraction rules as every format's.

### 2.5 Write

Not shipped.

## 3. In the wild

- **GNU ar** (binutils) writes the GNU dialect with a `/` symbol table first.
- **llvm-ar** writes either dialect (`--format=gnu|bsd|darwin`), and pads a name stored
  in the data area with NULs; the NULs are not part of the name.
- **macOS ar** pads each member with `\n` so the next header starts on 8 bytes, and
  counts that padding in the member's size. The padding is then part of the member, as
  llvm-ar and bsdtar extract it.
- **Windows `.lib`** is the GNU dialect with `\0`-ended long names.
- **`.deb`** packages are GNU-dialect ar archives holding `debian-binary`,
  `control.tar.*` and `data.tar.*`.
- Some writers leave off the last pad byte, which is harmless. Some pad numbers on the
  left; GNU ar reads them with `strtol`, and so does archivey.
- **Corpus evidence.** On 2026-10-28 the reader matched libarchive and arpy on every
  archive both read.

## 4. Threat surface

ar names are archive-controlled bytes like any format's, and go through the same
extraction rules ([`threat-model.md`](../threat-model.md)). The format-specific surface is
memory a header can ask for:

- The `//` long-name table is held for the whole walk, so its size is charged to
  `ListingLimits.max_metadata_bytes` before it is read, in the same running total as
  the members' names and fields: a table that would take the total over the cap raises
  `ResourceLimitError`. The charge is released when the walk ends.
- A BSD name is read into memory before the member, so it is bounded: over 64 KiB, or
  longer than its member, is `CorruptionError` before it is read.
- Size fields are parsed but never allocated; member data is streamed by the framework.

## 5. Sharp edges

| What you see | Where | More |
| --- | --- | --- |
| `extra["ar.symbol_table"]` is `False` partway through a streaming pass, then `True` | **format** | The table is a member like any other; it is only conventionally first (§2.2) |
| A thin archive raises `UnsupportedFeatureError` | **archivey** | Its members are paths outside the archive; following them would read files the caller did not hand over (§6) |
| An archive cut exactly between members lists as complete | **format** | There is no trailer or count to compare against (§1) |
| A macOS member is a few bytes longer than the file that went in | **format** | The `\n` padding is counted in the member's size (§3) |
| `format_version` is `None` | **archivey** | The dialect is in `extra["ar.dialect"]` ([Guarantees](#guarantees)) |

## 6. Decisions

- **In a package of archivey's own, not in core.** `archivey-package-formats` reads it
  (plugin-platform task 5.1), and archivey finds the package by itself. Until then it
  was built in (the maintainer's call, 2026-10-28), because a package needed an install
  and a registration call. For 0.7 only, the reader uses the salvage search's three
  names, which are not public (maintainer ruling, 2026-12-23); 0.8 makes them public
  first (task 5.1b).
- **macOS padding stays part of the member.** It is counted in the size, and llvm-ar and
  bsdtar extract it; trimming would need a guess about which trailing `\n` are padding,
  and a wrong guess removes real file contents. Reconsider if a reliable way to tell
  padding from contents appears.
- **Thin archives are refused, not followed.** Following a member to a path outside the
  archive would turn a read of one file into reads of others.
- **A 64 KiB cap on a BSD name, as a module constant.** Structural, not policy: no file
  system takes a path that long, and the cap keeps a damaged length from growing one
  buffer to the member's size. Its guarantee is under [Guarantees](#guarantees) (DR-9).

## 7. Open questions

None are open.

## 8. Verify

```bash
./scripts/test.sh packages/archivey-package-formats/tests/test_{ar,salvage_cpio_ar}.py
```

The fixtures in `tests/fixtures/ar/` were written by GNU ar 2.42, bsdtar 3.7.2 and
llvm-ar 18 (`--format=darwin`); `tests/fixtures/ar/make-archives.sh` writes them again.
Windows long names, blank fields and damaged headers are built in the tests. The Atheris
target `ar` fuzzes the walk, plain and inside gzip, and the libarchive and Commons
Compress corpus harnesses compare the reader with those libraries.

## 9. References

- The ar format has no standard. FreeBSD
  [`ar(5)`](https://man.freebsd.org/cgi/man.cgi?query=ar&sektion=5) describes both
  dialects; binutils `bfd/archive.c` is GNU's.
- llvm-ar's [`--format`](https://llvm.org/docs/CommandGuide/llvm-ar.html) options and its
  darwin padding.
- `openspec/changes/archive/2026-11-27-plugin-api/tasks.md` §3a, the reader's history as
  a plugin.
