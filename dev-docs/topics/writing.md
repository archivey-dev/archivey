# Writing archives

**In one minute.** `archivey.writing` is an experimental public module.
`create_archive()` returns an `ArchiveWriter` that writes a TAR, plain or with gzip,
bzip2, xz or zstd; `create_stream()` writes one compressed file. The code is archivey's
own and lives in `internal/writing/`: `writer.py` keeps the order of calls and the
failure rules, `tar.py` turns members into bytes, `encoders.py` compresses, and
`destination.py` is the path or stream it all ends up in. Bytes only go forward, so a
pipe gets the same archive as a file.

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows are the
contract. Everything else on this page describes how it works today and may change.

| Guarantee | Why |
| --- | --- |
| **An archive that looks complete is complete.** At a path, the file appears only when `close()` succeeds, and what was there before stays until then. On a stream, where nothing can be taken back, an unfinished archive is one that readers refuse | A backup that lacks half its files and opens without an error is found out on the day it is needed |
| An error before a member's first byte costs only that member. One after it ends the writer for good: every later call raises, `close()` included | Half a member can't be taken out of the output again, and a caller that catches the error must not be able to finish the archive |
| The `with` block finishes the archive only when it ends without an exception. A writer that is never closed is given up, with a `ResourceWarning` | An exception means that something is missing |
| A member whose data is longer or shorter than its declared size fails, before its last piece is written | A TAR stores the size first, so every later member would be misread |
| The same calls give the same bytes with the same version of the compression library, to a path or a stream. No time, name or process id of the machine gets in. A member with no `modified=` has no time stored; a TAR says 1970-01-01, because p7zip 16.02 and the like, still on many systems, refuse a header with a blank time. One exception: a time without a zone is read as this machine's local time, as extraction reads it, unless `reproducible=True` | Reproducible builds compare the bytes |
| `reproducible=True` also gives every member one time, no owner and plain permissions | The same files on two machines differ in these |
| Names that the caller gives follow one rule in every format: no absolute name, no `..` part, no NUL, and none twice. Only `/` separates; a backslash is stored as a character. | An archive nobody can unpack safely should not be made by accident |
| What the format can't hold is reported with `MEMBER_METADATA_DROPPED` | A caller who needs everything sets the code to raise |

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

For anything else (a caller's stream, a named pipe, `/dev/stdout`) nothing can be taken
back:

- **TAR.** GNU tar and Python's `tarfile` read a TAR without its end marker as complete.
  Both refuse one whose last header promises data that isn't there, so
  `TarWriteBackend.poison` writes such a header, for a file of 1 byte.
- **Compressed output.** The compressor is left without its end (`Encoder.abandon`).
  Some tools take an empty file for an empty stream, so at least the magic is written.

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

## 3. Decisions

| Decision | Why | Rejected |
| --- | --- | --- |
| Experimental, in a module of its own (maintainer, 2026-12-26) | The names can still change once people have used them | Top-level names, which are a promise |
| No `tarfile` or `zipfile` | Neither gives the failure rules above, and `zipfile` seeks back in its output. The tests use both to check ours | Wrapping them |
| A TAR needs a file's size first | It fails on the first call whatever the data, so it can't surprise anyone later | Holding unknown data in memory or in a temporary file |
| No password, 7z or plugin writers | Nobody has asked for them yet | |

## 4. Where the tests are

| Tests | What they pin |
| --- | --- |
| `tests/test_writing.py` | TAR and `create_stream()`: names, sizes, failure to a path and to a stream for every compression |

They read the output back with archivey and with `tarfile`, GNU tar and 7-Zip where
these are installed.
