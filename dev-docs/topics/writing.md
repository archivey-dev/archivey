# Writing archives

**In one minute.** `archivey.writing` is an experimental public module.
`create_archive()` returns an `ArchiveWriter` that writes a ZIP, a 7z, or a TAR plain or
with gzip, bzip2, xz or zstd; `create_stream()` writes one compressed file. The code is
archivey's own and lives in `internal/writing/`: `writer.py` keeps the order of calls
and the failure rules, `tar.py`, `zip.py` and `sevenzip.py` turn members into bytes,
`encoders.py` compresses, and `destination.py` is the path or stream it all ends up in.
Bytes only go forward, so a pipe gets the same archive as a file. The exception is a 7z,
which ends with its first 32 bytes and needs an output that can seek. How to use it is
on the user page [Writing](../../docs/writing.md).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows are the
contract. Everything else on this page describes how it works today and may change.

| Guarantee | Why |
| --- | --- |
| **An archive that looks complete is complete.** At a path, the file appears only when `close()` succeeds, and what was there before stays until then. On a stream, where nothing can be taken back, an unfinished archive is one that readers refuse | A backup that lacks half its files and opens without an error is found out on the day it is needed |
| An error before a member's first byte costs only that member. One after it ends the writer for good: every later call raises, `close()` included | Half a member can't be taken out of the output again, and a caller that catches the error must not be able to finish the archive |
| The `with` block finishes the archive only when it ends without an exception. A writer that is never closed is given up, with a `ResourceWarning` | An exception means that something is missing |
| A member whose data is longer or shorter than its declared size fails, before its last piece is written | A TAR stores the size first, so every later member would be misread |
| The same calls give the same bytes with the same version of the compression library, to a path or a stream. No time, name or process id of the machine gets in. A member with no `modified=` has no time stored; a TAR says 1970-01-01, because p7zip 16.02 and the like, still on many systems, refuse a header with a blank time. Two exceptions, unless `reproducible=True`: a time without a zone is read as this machine's local time, as extraction reads it, and a ZIP's DOS time field holds every time as this machine's local time (maintainer, 2026-12-29) | Reproducible builds compare the bytes. The DOS field has no zone, and old tools show it as it is |
| `reproducible=True` also gives every member one time, no owner and plain permissions | The same files on two machines differ in these |
| Names that the caller gives follow one rule in every format: no absolute name, no `..` part, no NUL, and none twice. Only `/` separates; a backslash is stored as a character, and a 7z, where it separates too, refuses it. This holds for a name that a filter of `add_path()` chooses | An archive nobody can unpack safely should not be made by accident |
| `add_members()` keeps the names of the source, unsafe and repeated ones too, and reports them: `MEMBER_NAME_UNSAFE`, `MEMBER_NAME_DUPLICATE`. One with a NUL is refused | Converting must not lose or rename files, and whoever unpacks the result should have been warned. Readers end a name at its NUL, so that one would come out as another name. For the report a backslash separates too, because an unpacking tool on Windows takes `..\x` for a path |
| What the format can't hold is reported: `MEMBER_METADATA_DROPPED` for a field, `MEMBER_NOT_WRITTEN` for a member. §3 names three exceptions in a ZIP, and §3a how a 7z reports owners and `ctime` | A caller who needs everything sets these codes to raise |
| `add_members()` is held to `ExtractionLimits`, as `extract_all()` is, copies of hard links included. `add_path()` has no limit | An archive from outside can expand without end; the caller's own files don't |
| From a salvaging reader, `add_members(on_problem="continue")` adds every member it can, copies of hard links included, and only then raises the damage that ended the walk. That error does not end the writer. `"stop"` works as it does without salvage (the repair plan that the maintainer agreed to, 2027-01-01, project thread "Make salvage convert repair archives") | A caller who repairs an archive catches it and finishes the new one (`docs/writing.md`) |
| A 7z is refused, before anything is written, on a stream that cannot seek or that appends every write to the end of its file. Where that shows only by trying, the same error comes once the first bytes are out: a `GzipFile` says that it can seek, and Windows does not tell that a file was opened for appending | The start header is filled in last. Holding the archive in memory or in a temporary file is not done without being asked (ADR [0010](../decisions/0010-no-silent-buffer-nonseekable.md)) |
| `add_path()` follows no symlink, and refuses a file that was swapped between listing and opening | It opens files the way [the folder reader](../formats/directory.md) does |
| An archive never contains itself, under any of its names. Another hard link to the file it replaces is packed, because that name keeps the old contents | Packing a folder into a file inside it would not end |
| A path given to `add_path()` that is itself the file being replaced is refused, not left out | The caller asked to pack it, and replacing it would lose it |
| When the output replaces a file that `add_members()` reads (the archive, any volume of it, the archive around a nested one), only the caller's own choice leaves a member out. One that can't be read or stored stops the call, whatever `on_problem` says, and a salvaging reader is refused. So is an archive whose reader reports that it may hold more than it lists (`_UNLISTED` in `writing.py`). Both rules look at every reader from the one added up to the one whose file is replaced, and the second is checked again at `close()`, for a reader around the added one that is still in its own pass. That check sees only what the pass has read by then. Any error of the call ends the writer, so a caller that catches it cannot finish the archive. One entry is still left out and reported: a hard link whose name a later member has, if its data is in the archive under another name | The source holds the only copy, and salvage can miss data without knowing it |

## 1. How failure is made visible

`PathDestination` writes to a hidden name beside the final path, with the permissions of
the file it replaces, and renames it at the end. When it replaces a file, the data is
forced to the disk first, so that a power cut leaves the old file or the new one.
Without `overwrite="replace"` the rename is a hard link, which refuses a name that was
taken meanwhile. A file system without hard links, such as FAT, gets the system's own
rename that refuses a taken name (`exclusive_rename.py`, Linux and macOS). Where that is
missing too, the name is first taken by creating an empty file, and the archive is
renamed onto that. Only then can the final name show an empty file for a moment, and a
program that replaces that file in the same moment loses its own.

An interrupt (Ctrl-C) can come at any step, and at a path it leaves no hidden file and
keeps its own type. Three rules hold that. Making a `PathDestination` creates nothing,
so whoever made it can discard it from before the file exists. A writer counts as closed
or failed only after its output was given up, so a second attempt (the end of the `with`
block, or the collector) does what an interrupt cut short. And the writer's claim on
"one call at a time" is given back without a function call or a loop, because Python
raises an interrupt only around calls and as a loop goes round.

Three cases are left:

- Before the `with` block has the writer, and as the block ends, the hidden file goes
  when Python collects the writer.
- On Windows the hidden file stays when the interrupt lands in the moment it is created,
  because nothing can close it.
- Where the final name is taken with an empty file (above), that file stays when the
  interrupt lands in the moment it is created. Nothing then tells it from an empty file
  that another program made, so it is not deleted.

For anything else (a caller's stream, a named pipe, `/dev/stdout`) nothing can be taken
back:

- **TAR.** GNU tar and Python's `tarfile` read a TAR without its end marker as complete.
  Both refuse one whose last header promises data that isn't there, so
  `TarWriteBackend.poison` writes such a header, for a file of 1 MiB. An interrupt can
  leave open whether the write it hit went out, and so whether a reader still waits for
  data. If it does, the header is taken for that data. The backend therefore keeps every
  count that is possible (`_owed`) and writes as many headers as are wrong for none of
  them. Two rules keep that to a few blocks: the last block of a member goes out with
  its padding in a write of its own, and a member that surely lacks data gets no header.
  One gap is left: a pipe takes a write whole or not at all only up to 4 KiB. A member
  whose own header is longer (a name or link target of thousands of bytes) can be cut
  inside that header, and GNU tar and `tarfile` may then read what came before as a
  complete archive. No marker after the cut would change that for `tarfile`.
- **Compressed output.** The compressor is left without its end (`Encoder.abandon`).
  Some tools take an empty file for an empty stream, so at least the magic is written.
- **ZIP.** Most readers look for the directory, which is written last. Java's
  `ZipInputStream` walks the members instead and takes the end of its input for the end
  of the archive, so `ZipWriteBackend.poison` also leaves a header that promises 1 byte.
  It does so wherever the output stopped. Inside a member those bytes are taken for its
  data, and its checksum refuses them.

- **7z.** The start header holds `FF` bytes until the archive is finished, so its
  checksum is wrong and every reader refuses the file. Nothing has to be added. Zeros
  would not do: 7-Zip and archivey take them for a write that was cut in its last step,
  and look for an index at the end of the file, where the last stored member can be a
  whole 7z.

`MemberWriter` always holds one piece of data back. A source that checks itself, such as
a member of another archive with a checksum, reports damage only at its end. The piece
held back keeps the member incomplete until then.

## 2. TAR

The output is pax: a plain ustar header, and an extended header only for a value that
doesn't fit in it. That is a name that is long or not ASCII, a size past 8 GiB, a time
with a fraction, a large id. An ordinary member is an ordinary header that any tool
reads.

A name that isn't UTF-8 is kept byte for byte with `hdrcharset=BINARY`. GNU tar prints a
warning for that record and reads the name right. Extended attributes and ACLs of a TAR
source are copied as they are, and so is a comment, which the reader leaves in
`TarExtra.PAX_HEADERS`.

A hard link is one more name of a file, and unpacking tools set what its header says on
that file. So its header repeats the file's mode, owner and times, and a different value
of the link's own is reported as dropped. `accessed` is not, because packing a file can
change it between two names.

Windows attributes have no place in a TAR and are reported. Three are left out silently:
"folder" and "normal", which the entry says anyway, and "archive", which nearly every
file has. So is the reparse point flag of a symlink, since the entry says that it is
one.

## 3. ZIP

A ZIP keeps the first eight Windows attributes, the DOS ones. Any other is reported,
with the exceptions a TAR has.

A ZIP gets no entry for the archive's root, the `./` that `tar cf x.tar .` stores.
The TAR reader lists the root as `.`, without the final `/` that makes a ZIP entry a
folder. Stored under that name, it would be a file: Python's `zipfile` fails to extract
it, and Info-ZIP's `unzip` writes a file named `_`. Other ZIP tools store no root entry
either. Its mode and time are lost without a report, because nearly every such TAR has
one and the root has no other content.

A member of any other type whose name is only `.` and `/` is left out of both formats
and reported (`MEMBER_NOT_WRITTEN`), since no tool can extract it.

A member of up to 1 MiB is held until its end, so its header has the sizes and the
checksum. A larger one is streamed, with a data descriptor after it. The output is
never sought.

- A descriptor has 64-bit sizes when the size is unknown or near 4 GiB. The local header
  then has a ZIP64 field, which is how readers know the width.
- A stored member of unknown size is refused on a stream, because a reader in one pass
  could not find its end.
- Times are written as the DOS time, the Extended Timestamp, and an NTFS field for a
  fraction of a second, for another time than `modified`, or for a year past 2038. The
  reader takes the Extended Timestamp first, so archivey itself lists whole seconds.
- A `modified` without a zone that the DOS time holds in full stays there alone when the
  member has no other time, so that a ZIP converted to a ZIP keeps it as it is. Any
  other time without a zone is stored as this machine's local time. A time before 1601
  fits nowhere and is reported.
- Owner ids need 32 bits. Larger ones are left out and reported, since readers drop
  them.
- Two more losses are not reported: the owner's names when the numbers are stored, and
  `ctime`, which no tool can set on a file. Nearly every member from a TAR or a folder
  has them, so they would hide the losses that matter.

## 3a. 7z

Files are packed in solid blocks (the format's folders), each one LZMA2 stream, in the
order they were added. The index is one LZMA2 stream too. An empty file, like a folder,
has no data and is in no block. A new block starts for

- a file that would take the block past its size, `block_size=`. Without it that is four
  times the dictionary, and at least 16 MiB: 32 MiB at the default level, 256 MiB at the
  highest. On 64 MiB of Python packages, 32 MiB blocks came out 0.4% larger than one of
  64 MiB, 16 MiB blocks 1.3% and 4 MiB blocks 5.4%.
- a file with another method or level than the one before it.
- a file whose size is not known, which may not fit in the current one.
- a stored file, always, so that it is read in place.

A file larger than a block starts the dictionary anew every `block_size` bytes, and the
reader takes those places as [restarts](../formats/7z.md#restart-rules). The dictionary
is the level's own in liblzma, or the block size when that is smaller: a larger one
would only cost the reader memory.

- The attribute word holds a Unix mode, as 7-Zip writes it on Linux. A member with
  Windows attributes and no mode keeps those, as on Windows, and gets no mode. Left out
  and reported are the five bits by which archivey or 7-Zip takes the word for one: the
  four of the file type, and `0x8000`. A RAR made on Windows can have them set, and its
  files would come out with permissions, setuid among them, that the RAR never listed.
- The format has one field for "Created". It gets the creation time when there is one,
  and `ctime` when there is not, as 7-Zip on Linux has it. archivey's reader takes the
  field for `ctime` whenever there is a mode ([Attribute
  rules](../formats/7z.md#attribute-rules)), so a creation time next to a mode is listed
  as `ctime`. A ZIP has the same case. A `ctime` that gives way to a creation time is
  not reported, as a ZIP's is not: a source that has both has them on every file. Any
  other `ctime` that is lost is reported.
- Owners have no place. Nearly every member of a TAR or a folder has one, so a report
  for each would hide the other losses, and no report would hide that a backup has none.
  So the first member with an owner is reported, and the others are not. A policy that
  raises on the report refuses every such member.
- A name that is not text, or that holds a backslash, is refused. Every reader would
  give another name.
- Hard links are copies, which cost little when they are in the same block as the file.
  Special files are left out and reported, as in a ZIP.
- No filter for programs (BCJ) is used, and no file is moved to sit beside others of its
  kind, as 7-Zip does for a better ratio.

## 4. Independent blocks

`block_size=` ends the compressor every so many bytes and starts a new one. Each form is
an ordinary file of its format, with what archivey's own reader looks for in order to
jump: the BGZF or mgzip size in a gzip header, the xz index, and the seek table of the
Seekable Zstandard format. bzip2 is refused: it always compresses in blocks, so the
option would add nothing. See [seeking](seeking.md).

A TAR has no index, so the blocks help only once the members' places are known. Listing
it still decompresses everything before the last header.

## 5. Members from disk and from archives

Both `add_path()` and `add_members()` go through `transfer.py` in one forward pass. The
hard link is the case that needs care, because its data belongs to another name:

| | TAR | ZIP, 7z |
| --- | --- | --- |
| The first name was written, source on disk or opened for random access | a hard link | a copy, reported and counted |
| The first name was written, source with `streaming=True` | a hard link | a problem of that member |
| The first name was left out, source on disk or opened for random access | a file with the data | a file with the data |
| The first name was left out, source with `streaming=True` | a problem of that member | a problem of that member |

"The first name" is found by the data and not by the name: a source can use a name twice
with other data, and a hard link can lead through another one. When a later member has
taken the first name in the new archive, a link to it would give that member's data, so
the link goes to the newest other name of its data, or becomes a copy when there is
none. A copy is written after all other members, so one whose name a later member has
taken in the new archive is left out and reported.

`on_problem="continue"` passes over a member only while none of it is in the output. So
`add_path()` and `add_members()` read a member of up to 1 MiB whole before they write
its header, and hold about 2 MiB of a larger one at most: a stream over damaged data
returns the bytes before the damage first. `add_stream()` does not read ahead, and a
stream that fails part-way ends the archive. Limits always stop.

- A file that grows after it was listed is cut at the size it was listed with, and
  reported with `MEMBER_SOURCE_GREW`. One that shrinks can't be stored. It ends the
  archive once part of it is written, and until then it is a file that can't be read.
  GNU tar pads it with zeros, which makes damage look like data.
- A filter sees the members in the source's order, once each, also one whose copy is
  written at the end. A filter can count or number them.
- A ZIP read from a pipe is refused as a source. It says only at its end which members
  are links or folders. With `allow_temp_copy=True` it is read from a file, so it works.
- An indexed source is listed before the pass, because 7z keeps a link's target in the
  link's data. When the whole archive is converted, the listed sizes are held to the
  limits then, before any work.
- `add_path()` stores no access time and no `ctime`, as GNU tar does by default. Reading
  a file changes the first, and no tool can restore the second.

## 6. Decisions

| Decision | Why | Rejected |
| --- | --- | --- |
| Experimental, in a module of its own (maintainer, 2026-12-26) | The names can still change once people have used them | Top-level names, which are a promise |
| Owners are stored by default, and `owners=False` leaves them out (maintainer, 2026-12-26, on the default) | GNU tar, bsdtar and `tarfile` store them, and a backup without them is found out only when it is restored | Leaving them out unless asked |
| Two commands, `create` and `convert` (maintainer, 2026-12-26) | Each does one thing. `convert` takes what `extract` takes | One command with an option |
| `add_path()` and `add_members()` stop at the first problem; the commands go on and exit with 1 | Leaving something out silently is for the caller to choose. The commands do what `tar` does | The same default in both |
| No `tarfile` or `zipfile` | Neither gives the failure rules above, and `zipfile` seeks back in its output. The tests use both to check ours | Wrapping them |
| A TAR needs a file's size first; ZIP doesn't | It fails on the first call whatever the data, so it can't surprise anyone later | Holding unknown data in memory or in a temporary file |
| A 7z too (maintainer, 2027-01-01) | It is useful for recompressing archives, and with it the main formats are covered | |
| A 7z is LZMA2 or stored | Every 7z reader has both. The other methods are larger, slower to read, or unknown to 7-Zip | Every method the reader knows |
| No password or plugin writers | Nobody has asked for them yet | |

## 7. Where the tests are

| Tests | What they pin |
| --- | --- |
| `tests/test_writing.py` | TAR and `create_stream()`: names, sizes, failure to a path and to a stream for every compression |
| `tests/test_writing_zip.py` | ZIP: methods, ZIP64, descriptors, times, what is dropped |
| `tests/test_writing_sevenzip.py` | 7z: blocks, restarts, attributes, what is dropped, outputs that cannot seek |
| `tests/test_writing_blocks.py` | `block_size=`: jumps, and other tools reading the output |
| `tests/test_writing_sources.py` | `add_path()` and `add_members()` |
| `tests/test_writing_interrupts.py` | Ctrl-C around every call, writing to a path and to a stream |
| `tests/test_cli_create.py` | `create` and `convert` |

They read the output back with archivey and with `tarfile`, `zipfile`, `py7zr`, GNU tar,
bsdtar, `unzip`, 7-Zip and `bgzip` where these are installed.
