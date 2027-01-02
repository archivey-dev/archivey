# Salvage mode

**In one minute.** When damage stops the walk over an archive, the default is to give
what came before it and then the error. `ArchiveyConfig(salvage=SalvageLimits())` goes
on: it searches the rest of the file for something that passes as one of the format's
headers, and lists what it finds, marked as found. It is for getting data back from an
archive that the caller already trusts. Nothing proves that a found member ever belonged
to it. Users read [`docs/security.md`](../../docs/security.md), and the command line's
`--salvage` is in [`docs/cli.md`](../../docs/cli.md).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows are the
contract. Rows also stated in `docs/` change only together with it. Everything else on
this page describes how it works today and may change. How each format searches is on
its page in [`formats/`](../formats/README.md), and how the search goes on past damage
inside a compressed stream is on [`salvage-segments.md`](salvage-segments.md).

| Guarantee | Why |
| --- | --- |
| It is off by default, and then nothing of it runs | A file must not have two contents depending on how badly it is damaged |
| **It only adds.** Every member that the default lists is there, in the same order and with the same data, each found one stands where its bytes are, and the listing ends in the same error. Only `is_current` may change, when a found copy has the same name. An archive without damage reads as it does without salvage, except a ZIP whose index leaves members out: they are added, and nothing is raised for them. Bytes in such a ZIP that hold no header are reported as skipped | A program can turn it on without losing anything, and the damage still shows |
| Each added member has a diagnostic that says so: `MEMBER_FOUND_BY_SCAN`; `MEMBER_NAME_UNKNOWN` when no header names it and archivey made the name up; `MEMBER_HIDDEN` when the archive reads whole without salvage and its index leaves the member out | The caller must be able to tell the archive's word from a guess |
| Each range that was passed over is reported as `ARCHIVE_REGION_SKIPPED`, up to `max_reported_regions`, and then one record counts the rest | It tells how much was lost |
| `members()`, `stream_members()`, `extract_all()` and `verify_all()` all use the longer list | One archive, one answer for a reader |
| It needs a source that can seek. `open_archive(streaming=True)` and `open_pipe()` raise `ArchiveyUsageError` before it reads anything | A search has to come back to what it found |
| A format that cannot search reads as usual and records `SALVAGE_UNAVAILABLE` once | One config can serve a folder of mixed archives, and the caller learns that nobody searched |
| When the start of the file is lost, the format given with `format=`, or the one that the file's extension names, is searched from the first byte. Without either, the open fails as usual | The start is what detection looks at, and the part most often lost. `detect_format()` still says what it says without salvage |
| `max_search_bytes` stops the search, not the reading: what was found is listed, one `ARCHIVE_REGION_SKIPPED` says `search_limit`, and the listing ends as it does without salvage | A search over a large damaged disk can be long |
| The limits and the safety checks of extraction hold for found members as for others | Found bytes are less trusted, not more |
| `extract --salvage` names each file it wrote that may have wrong contents, and keeps it (maintainer, 2027-01-01, project thread "Make salvage convert repair archives"). §2 says which files those are | Deflate decodes on past damage without an error, and a TAR has no checksum of a file's data |
| `convert --salvage` writes only members that it read to their end in a first pass, leaves out those of §2 unless `--keep-unchecked` says otherwise, and names each one left out (maintainer, 2027-01-01, project thread "Make salvage convert repair archives") | A new archive has good checksums for whatever goes in, so a wrong file in it would look right |

`open_stream()` does not look at the setting. A reader with `parent=` and no `config=`
takes it from its parent, and is refused with it when it is opened in one pass.

## 1. How the search is bounded

A walk examines each byte of a layer once at most, where a layer is the file itself or a
decompressed stream in it. The exception is a look ahead that does not confirm an
offset: the search then examines those bytes again and counts them again
([guarantee](salvage-segments.md#guarantees)). Trial decodes of a damaged stream's next
segment stop when the failed ones have done more than four times the bytes searched and
1 MiB. A reader that has to walk again to reach a member's data searches again, counts
from zero, finds the same members, and records nothing a second time.

In the file itself, headers are looked for only at the format's own step, counted from
the start: 512 bytes for a TAR, 4 for CPIO `newc` and `crc`, 2 for ar, 1 for CPIO `odc`.
A ZIP is searched by its bytes that no member, directory or end record accounts for
([ZIP page](../formats/zip.md), "Salvage mode").
A TAR that lost some other number of bytes from its front gives nothing. After a hole in
a damaged compressed stream, nobody knows how many bytes are missing, so there every
byte is tried until a header passes, unless the codec says where the next part belongs
(an `.xz` with its index, for example). The step is fixed before a search starts, so no
range is searched twice. A member that spans a hole reads up to it and raises.

An archive that a format reads inside its own is salvaged too, unless it is read forward
only: the search goes back over bytes it has read. Then it records `SALVAGE_UNAVAILABLE`
with `forward_only_reader`.

## 2. Files that may be wrong

`cli/unchecked.py` picks them after the pass, from public fields and diagnostics. A file
counts when its read ended (`verified` is `LENGTH`) and a checksum covers it that did not pass
(`verifiable` is `CHECKSUM`), or when the archive is compressed as a whole. The second
part is for a file past the damage that no checksum covers any more, and for zstd and
LZ4 written without one. Which of those are named depends on how the walk ended:

| The walk | Named |
| --- | --- |
| It is only cut short | None: the bytes up to the cut are right |
| It met damage | Those from the first member the search found on, and the member right before it, which can hold the damage. With no member found, the last member. That one is not named when it is a folder, or a file that was not read |
| It met bytes where a header belongs that are none, and the stream decoded there | Also the file right before each such place, even at `CHECKSUM`: a whole gzip member, or zstd or LZ4 frame, can be missing, doubled or out of place, and each one passes |
| It met damage after a member whose header is odd (`MEMBER_HEADER_AMBIGUOUS` or `MEMBER_HEADER_DAMAGED`) | Also that member, the one before it, and those after it: a TAR header's checksum is a plain sum, so a damaged header can parse. Not when the first member's header is odd too, because then the tool writes them so |
| It ended at an end marker with more data after it (`ARCHIVE_TRAILING_DATA`) | All, and the last file even at `CHECKSUM`: damage can decode to zeros, and the checksum at the end was not reached. Two TARs compressed as one look the same, so their files are named too |
| It reached the end, and the checksum failed there | All: the damage can be anywhere |

Measured with a 437 kB archive of 58 source files: with 64 bytes damaged, 300 `.tar.gz`
files had no wrong file without a warning, and 1 of 150 `.tar.zst` files had some (18).
With one bit flipped, 2 of 400 `.tar.gz` files did (7 in all). The damage there showed
only in a later header, and nothing tells those files from the right ones around them.
Of 266 archives with a whole part missing, doubled or swapped, 1 had a wrong file without
a warning among the 207 that showed damage. In 59 what was left was a valid TAR, which
nothing reports; 17 of those had a wrong file.
bzip2 and xz check each block, and a BGZF file or a zstd file of several frames each
part, so there the files in the parts that passed are confirmed
(`topics/verification.md` §2.5) and are not named.

`convert --salvage` uses the same rule to leave files out (`cli/repair.py`). The rule
needs to know how the whole walk ended, and a member over 1 MiB that fails half written
ends the writer, so the archive is read twice: once to choose, once to write. Hard links
follow the file they point to. An older copy of a name that salvage found is always left
out. One that the archive lists is written only together with the current one: alone,
its contents would pass for the current ones. A
file with a damaged header (`MEMBER_HEADER_DAMAGED`) counts as one that may be wrong, as
its name is checked by nothing. Folders and links with such a header are written: they
have no data to read, so nothing reports them one by one, but the error at the end names
the header. A plain TAR, and an LZ4 stream without a checksum, show no sign of
damaged file data, so nothing is named there.

## 3. Decisions

- **Content is never used to guess where a file ends.** A solid stream whose sizes are
  lost is listed as one member, as the archive delimits it. Rejected: splitting it by
  the signatures of files, which gives invented members.
- **A field of the config, not an argument of `open_archive()`.** Whoever turns it on
  must have read what it does, and it has limits of its own.
- **Never by default, and never as a fallback** ([DR-1](../design-rules.md)). An
  attacker who can damage an archive could otherwise choose what it shows, and the
  default list would differ from other tools'.
- **The error stays.** A salvaged listing that ended cleanly would look like a whole
  archive.

## 4. Verify

```bash
./scripts/test.sh tests/test_salvage_switch.py tests/test_salvage_search.py \
    tests/test_salvage_segments.py tests/test_tar_salvage.py \
    tests/test_rar_salvage.py tests/test_sevenzip_salvage.py \
    packages/archivey-package-formats/tests/test_salvage_cpio_ar.py \
    tests/test_single_file_salvage.py \
    tests/test_zip_salvage.py tests/test_cli_salvage.py
```
