# Adding a format

`archivey.formats` is a small set of shared structures for reading a format. A format
describes itself and hands archivey its members and their bytes, and archivey does the
heavy lifting: name checks, limits, links, digests, extraction, and decoding the
compression around or inside the archive. archivey's own readers for ISO 9660, SquashFS,
CPIO, CAB, RPM and most of the other formats in its separate packages are written this way. The same
structures are public, so a program or a separate package (a *plugin*) can add a format
of its own. A format added this way works with `open_archive`, `detect_format`,
`format=`, `format_availability`, the format lists, extraction and the `archivey`
command, as the built-in formats do.

The other built-in readers (ZIP, 7z, RAR, TAR, the single-file compressors and
directories) are written directly against archivey's internal reader classes. That route
is for formats that do not fit this model, or that need special features or more speed,
and it is not public.

!!! warning "Experimental"
    `archivey.formats` is experimental and outside the
    [stability policy](versioning.md): any release, a patch
    release included, may change or remove it with no deprecation warning first. So may
    the name that exists only for it, `FormatPolicy.replace`. A program that calls
    `register_format()` itself should pin the exact archivey version it is tested with
    (`archivey==X.Y.Z`). A package that archivey finds by its manifest should not: its `api` key
    says which versions it works with ([below](#a-package-archivey-finds-by-itself)).

A format reader reads one of two kinds of format:

- **A format with an index**, where the reader can list every member first and then open
  any one of them, from a file or another source that can seek. ISO 9660, SquashFS, CAB
  and WIM are this kind.
- **A format read in one pass**, a header and then the member's data, again and again to
  the end. It can be read from a pipe. CPIO and AR are this kind. See
  [Formats read in one pass](#formats-read-in-one-pass).

A format read in one pass can also be read inside a compressor, such as a `.cpio.gz`,
with no extra code; see [Inside a compression stream](#inside-a-compression-stream).
A compressor archivey does not decode is added the same way, with one class; see
[Adding a compression format](#adding-a-compression-format).
[What is not supported yet](#what-is-not-supported-yet) lists what a format reader cannot
do.

A file that holds one compressed file behind a header of its own, as `.gz` does, can be read either
way, and most such formats are better off as a compression format. The two differ in this:

| | A compression format (codec) | A format reader |
| --- | --- | --- |
| `open_stream()`, and a TAR inside the file | Yes | No |
| Other readers can decode with it (`ReaderContext.decompress`) | Yes | No |
| The member's name | From the file's own name, or what [`member_name()`](#naming-the-file-inside) returns; the stored one goes in `raw_name` and `extra` | The reader's choice |
| `ReaderContext`: diagnostics, format options, `fallback_encoding`, `inflate()` | No | Yes |
| A size in the header | Your decoder checks it | archivey checks it |
| A method the reader can't decode | The file is listed, and reading it raises | The member is listed, and reading it raises |

## What a format reader is

A format is two classes:

- An **`IndexedFormatHandler`** subclass. Its class attributes say what the format is
  called and how to recognise it: an `ArchiveFormat`, file extensions, and magic bytes.
  Its `open()` method returns a reader. Its `non_seekable_reason` says, in a few words,
  why the format needs a seekable source (`"its index is at the end of the file"`), for
  the error a pipe gets.
- An **`IndexedReader`** subclass. It lists the members with `iter_members()`, and returns
  the data of one member with `open_member()`.

A format read in one pass uses a `SequentialFormatHandler` and a `SequentialReader`
instead, described in [Formats read in one pass](#formats-read-in-one-pass). The rest of
this page applies to both kinds unless it says otherwise.

The reader hands archivey members and bytes. archivey does everything after that the
same way it does for a built-in format: it normalizes member names, checks them, applies
the listing limits, resolves links, checks each member's size and checksum as it is read,
and extracts safely.

Two complete readers to look at are in `archivey-package-formats`, a plugin package of archivey's
own. The RPM reader
([`rpm.py`](https://github.com/archivey-dev/archivey/blob/main/packages/archivey-package-formats/src/archivey_package_formats/rpm.py))
reads an archive in one pass, and the CAB reader
([`cab.py`](https://github.com/archivey-dev/archivey/blob/main/packages/archivey-package-formats/src/archivey_package_formats/cab.py))
reads a format with an index. The RPM reader imports only archivey's public names, as your package
should. In 0.7 the CAB reader also imports two functions from `archivey.internal.sfx`, for cabinets
inside a self-extracting program. Don't copy that import: `archivey.internal` can change in any
release, and a plugin from outside archivey is never given an archive inside such a program.

## A complete example

The example format here, TOYA, is small enough to read in full. A TOYA file starts with
the 8 bytes `TOYARC1\n` and a 4-byte member count. One index entry per member follows: the
name, a directory flag, the size, a CRC-32 and the offset of the data. The data of all
members comes after the index. All numbers are little-endian.

```python
from collections.abc import Iterator

from archivey import ArchiveFormat, ArchiveMember, MemberType
from archivey.types import HashAlgorithm
from archivey.formats import (
    IndexedFormatHandler,
    IndexedReader,
    Magic,
    MemberData,
    MemberRecord,
    ReaderContext,
    ReaderSource,
    register_format,
)


TOYA = ArchiveFormat("toya")

# Where a member's data is: (offset, length).
Locator = tuple[int, int]


class ToyReader(IndexedReader[Locator]):
    def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
        self._source = source
        self._context = context
        # read_struct() and read_exact() raise TruncatedError when the archive ends
        # early, where struct.unpack() would fail on the short read with an error of
        # its own.
        (self._count,) = source.read_struct(8, "<I")

    def iter_members(self) -> Iterator[MemberRecord[Locator]]:
        pos = 12
        for _ in range(self._count):
            (name_len,) = self._source.read_struct(pos, "<H")
            raw_name = self._source.read_exact(pos + 2, name_len)
            is_dir, size, crc, offset = self._source.read_struct(
                pos + 2 + name_len, "<BIIQ"
            )
            pos += 2 + name_len + 17
            name, name_encoding = self._context.decode_name_and_encoding(raw_name)
            member = ArchiveMember(
                type=MemberType.DIRECTORY if is_dir else MemberType.FILE,
                name=name,
                raw_name=raw_name,
                name_encoding=name_encoding,
                size=0 if is_dir else size,
                hashes={} if is_dir else {HashAlgorithm.CRC32: crc.to_bytes(4)},
            )
            yield MemberRecord(member, locator=(offset, size))

    def open_member(self, member: ArchiveMember, locator: Locator) -> MemberData:
        offset, size = locator
        return MemberData(self._source.view(offset, size))


class ToyHandler(IndexedFormatHandler):
    format = TOYA
    extensions = (".toya",)
    magic = (Magic(0, b"TOYARC1\n"),)
    uses_encoding = True

    def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
        return ToyReader(source, context)


register_format(ToyHandler)
```

The last line is for a program that defines the format itself. In a package archivey
[finds by itself](#a-package-archivey-finds-by-itself), leave that call out: the manifest adds
the format, and adding it twice is an error.

After `register_format`, a TOYA file opens like any other archive:

```python
import archivey

with archivey.open_archive("photos.toya") as archive:
    for member in archive.members():
        print(member.name, member.size)
    archive.extract_all("out/")
```

`detect_format("photos.toya").format` is `TOYA`, and `format="toya"` opens a TOYA file
whatever its name is.

### The names you need, and the rest

Everything a reader is built from comes from `archivey.formats`. These ten names are enough for a
format with an index, such as the one above:

| Name | What it is for |
| --- | --- |
| `IndexedFormatHandler` | The class that describes the format and opens a reader |
| `Magic` | The bytes that identify the format |
| `IndexedReader` | The class that lists the members and opens their data |
| `MemberRecord` | One member, as the reader lists it |
| `MemberData` | One member's data |
| `ReaderSource` | The archive's bytes |
| `ReaderContext` | What archivey does for the reader: names, times, limits, decoders, warnings |
| `ReaderArchiveInfo` | What the reader knows about the archive as a whole |
| `register_format` | Makes archivey read the format |
| `API_VERSION` | The version of this interface, for a package that archivey finds by itself |

The other names are for one kind of format or one need each. Skip them until you reach it:

| For | Names |
| --- | --- |
| [A format read in one pass](#formats-read-in-one-pass) | `SequentialFormatHandler`, `SequentialReader`, `MemberSpan`, `ForwardStream` |
| [A digest over an archive inside the archive](#an-archive-inside-the-archive) | `WatchedTake` |
| [Checksums](#what-archivey-checks) | `MemberDigest`, `Hasher`, `SpanningCheck` |
| [Encrypted archives](#encrypted-archives) | `NeedsPassword`, `PasswordConfirmVerdict` |
| [Member data stored as blocks or read in small pieces](#reading-member-data) | `block_stream`, `buffered_stream` |
| [A stream you make yourself](#streams-of-your-own) | `ReadStream`, `WrapperStream`, `decoder_stream`, `read_at_stream`, `prefixed_stream`, `resolve_seek` |
| Listing members from Unix or DOS fields | `unix_member_type`, `TimeField` |
| Reading a file the plugin opens itself | `ReadProgress` |
| [Data after the archive's end](#reporting-problems-that-do-not-stop-the-read) | `DEFAULT_TRAILING_SCAN` |
| [Exceptions from the caller's own code](#reporting-problems-that-do-not-stop-the-read) | `is_callback_error` |
| [Untrusted names and sizes](#reading-untrusted-bytes) | `collision_key`, `extracted_segments`, `str_retained_bytes` |
| [A compression format](#adding-a-compression-format) | `register_codec`, `CodecHandler`, `CodecCall`, `Decompressor`, `RestartableDecompressor`, `BlockStart`, `FrameCheck`, `StoredMetadata`, `StreamChecksumError`, `NativeError`, `ProbeContext` |
| [Installed plugin packages](#registration-and-trust) | `list_providers`, `load_provider`, `disable_autoload`, `ProviderInfo`, `ProviderStatus` |
| Type hints for either kind of format | `FormatHandler` |
| [Details of a reported problem](#reporting-problems-that-do-not-stop-the-read) | `raw_name_to_base64` and the classes whose names end in `Context`, apart from `ReaderContext` and `ProbeContext` |

The other names on this page come from seven modules:

| Import from | Names |
| --- | --- |
| `archivey` | `ArchiveFormat`, `ArchiveMember`, `ArchiveyConfig`, `FormatPolicy`, `MemberType` |
| `archivey.types` | `CompressionAlgorithm`, `CompressionMethod`, `ContainerFormat`, `CreateSystem`, `ExtraKey`, `HashAlgorithm`, `MissingComponent`, `StreamFormat` |
| `archivey.config` | `DecoderLimits`, `ListingLimits` |
| `archivey.cost` | `ListingCost`, `StreamCapability` |
| `archivey.diagnostics` | `DiagnosticCode` |
| `archivey.detection` | `DetectionConfidence` |
| `archivey.exceptions` | Every exception, such as `CorruptionError`, `TruncatedError` and `StreamNotSeekableError` |

## The format's identity

A format is an `ArchiveFormat`, a pair of a container and a stream. A plugin names its
container with a string of its own, in ASCII letters, digits, `.`, `_` and `-`, and leaves
the stream out: `ArchiveFormat("toya")` has `StreamFormat.UNCOMPRESSED`. The name is what
`format=` and the command line take too, so it may not already name a format or a
compression: not a built-in one (`"zip"`, `"gz"`, `"TAR_GZ"` and the others) and not
another plugin's. Another case, or `-` for `_`, does not make a name free.
`register_format()` refuses a plugin whose name is taken.

A program can build `ArchiveFormat("toya")` before the plugin is registered, to read it
from a config file for example. A call that uses it then raises `ArchiveyUsageError`
until the plugin is there. Compare a plugin's name with `==`: only archivey's own
constants, such as `ContainerFormat.ZIP`, are single objects that `is` can test.

Code that matches on `ArchiveFormat.container` needs a default case: `ContainerFormat` has
a constant for each container archivey reads, and takes any other name.

## Listing members

`iter_members()` yields one `MemberRecord` per member, in archive order, and must yield
the same members in the same order if archivey calls it again.

Each record holds an `ArchiveMember` and a locator. The member carries the public fields
your format stores: at least `type`, `name` and, for a file, `size`. The others (`mode`,
`modified`, `link_target` and so on) are the fields of
[`ArchiveMember`](api.md#archivey.ArchiveMember). Two of them take a type of their own:
`compression` is a tuple of `CompressionMethod`, such as
`(CompressionMethod(CompressionAlgorithm.LZMA),)`, and `create_system` is a
`CreateSystem`. A method archivey has no constant for takes its own name, as a container does:
`CompressionAlgorithm("xpress")`. `mode` holds the permission bits alone: give
`stat.S_IMODE(st_mode)` when the format stores a whole Unix `st_mode`, whose file type goes in
`type`.

`size`, `compression` and `hashes` describe the data of the member's own entry, in every format.
archivey sets them for the members that have none, so you can leave them out there: a directory, a
hard link and a device list `size` 0, no compression and no digest, whatever the record gave them.
Leave a symlink's size `None`: it becomes the length of `link_target` in UTF-8, also when archivey
reads the target from the member's data (`link_target_in_data`). A size that you give a symlink is
kept as it is, so give one only when you mean another number, such as the length your index records
for a target that a listing does not read. A directory or a special
file that you give a size above 0 keeps it, with its compression and digests: that is an entry that
declares data.

The name is decoded but not cleaned up. archivey normalizes it (`./a//b` becomes `a/b`) and reports
`MEMBER_NAME_NORMALIZED` when that changes it, as for a built-in format. A leading `./` alone, or a
directory's added `/`, is not reported. A hard link's `link_target` names another member, so
archivey normalizes it the same way, as in every format: give it as the archive stores it too. Some
formats store no such name, only several paths to one inode. Yield the first path as the `FILE` and
each later one as a `HARDLINK` whose `link_target` is the first path, as the SquashFS reader does.

`ReaderContext.decode_name_and_encoding()` decodes a stored member name or link target the
way the built-in formats do: valid UTF-8 wins, then the caller's
`ArchiveyConfig(fallback_encoding=...)`, then
UTF-8 with no byte lost. It also returns the codec that decoded it
(`None` for valid UTF-8): set it as the member's `name_encoding`, and archivey reports
the member as `MEMBER_NAME_FALLBACK_ENCODING`, naming that codec. Under
`fallback_encoding="auto"` it guesses the codec from the names it was given so far, so call
it in the order you yield the members. For other text, such as a comment or a user name,
`decode_name()` returns the text alone and never guesses. A reader that decodes a
path one component at a time sets the codec of the deepest component that went through
the fallback. Set `uses_encoding = True` on the handler when it decodes names this way,
and `encoding = true` in the manifest if it has one: without it the caller's encoding never
reaches the reader.

Three helpers fill fields many formats store the same way, and report a bad value as a
built-in format does:

- `unix_member_type(mode, has_data=...)` turns a Unix `st_mode` into the member's `type`,
  and names a device, FIFO or socket for `extra["special_file_type"]`. Such a file is
  `OTHER`, or a `FILE` when the archive stores data for it. Type bits it does not know
  come back as `"unknown"`: store that in `extra` as well, and report it as
  `MEMBER_TYPE_UNKNOWN`.
- `ReaderContext.set_unix_time(member, "modified", seconds, nanoseconds=0, source="cpio")`
  sets a UTC time from seconds since 1970.
- `ReaderContext.set_filetime(member, "modified", ticks, source="wim")` sets a UTC time from a
  Windows FILETIME (100-nanosecond ticks since 1601). Zero means no time.
- `ReaderContext.set_dos_time(member, "modified", stamp, source="dos")` sets a local time
  from a DOS date and time word (`date << 16 | time`). Zero means no time. If the format also
  stores a UTC offset, add it before you yield the member, when `member.modified` is not `None`:
  `member.modified = member.modified.replace(tzinfo=...)`.

A time no `datetime` can hold leaves the field unset and is reported as
`MEMBER_TIMESTAMP_INVALID` on the member.

A member is current (`is_current` is `True`) unless a later current member has the same name, and
extraction writes only current members. If your format marks old versions or deleted files itself,
set `member.is_current = False` on those before you yield them. archivey keeps that, wherever they
come in the archive and whether or not another member has the name, and callers can still read them.

The locator is anything your reader needs to find the member's data again: an offset, a
tuple, or an object from the library you wrap. archivey keeps it and hands it back to
`open_member()` without looking inside. `IndexedReader[Locator]` tells a type checker what
it is, so `open_member()` gets a `tuple[int, int]` and not an `object`.

Set `listing_cost` on the reader to the `archivey.cost.ListingCost` that says what
`iter_members()` does, and archivey reports it in `archive.cost`. The default, `INDEXED`,
means it reads one index. Use `REQUIRES_SCANNING` when it reads headers from all through
the file, and `REQUIRES_DECOMPRESSION` when it has to decompress the archive's data to
find the members, as a macOS package does.

## Reading member data

`open_member()` returns a `MemberData`. Its `stream` holds the member's bytes, decoded
and read from the start. archivey closes the stream when the caller is done with it. The
other fields say how archivey can check those bytes, as described in
[What archivey checks](#what-archivey-checks).

### Where the bytes come from

There are four ways to build the stream. Pick the first one that fits your format.

Whichever you pick, an archive read by range from an `fsspec` file system fetches a
member's bytes in one request, rather than in steps that start small, when archivey knows
where they are. It knows when the stream is a `ReaderSource.view()`, a
`ReaderContext.decompress()` over one, or a `block_stream()` whose blocks are those, as
TOYA's is. For any other stream, such as one from your own library, name the ranges it
reads in `MemberData.ranges` as `(start, end)` pairs; they win over what archivey
infers. On a local file the ranges do nothing, and they never change what a read returns.

In these calls a *span* is always `(start, length)` and a *range* is always `(start,
end)`, with `end` exclusive.

**Stored bytes.** `ReaderSource.view(start, length)` is a stream over part of the archive
with its own position, so two members open at the same time do not move each other. A
format that stores members uncompressed returns a view, as TOYA does. When a member's
bytes sit in several places (an ISO file in more than one extent),
`ReaderSource.view_spans([(start, length), ...])` reads them back to back as one
seekable stream; a span whose start is `None` reads as that many zero bytes, for a run
the format leaves unrecorded.

A reader that knows which parts of the archive its listing reads next (the ISO reader
reads a path table that says where the directories are) can say so with
`ReaderSource.will_read(start, end)`, so a remote source fetches each part in one
request. `end` is exclusive, and a hint never changes what a read returns.
`ReaderSource.max_read_hints` is how many such ranges the source keeps at once,
and 0 on a local file, where hints change nothing: gather none then.

A format that reads its bytes from other files beside the archive (a `.cue` sheet's
track files) reports those reads to the caller's `on_source_read` through
`ReaderSource.read_progress(name, size)`: call the `report(position, n, at_end=)` of what
it returns after each read, with `position` the position just after the read. It
returns `None` when the caller asked for no reports.

**A compression method archivey decodes.** Hand the member's compressed bytes to
`ReaderContext.decompress()` and return what it gives:

```python
def open_member(self, member: ArchiveMember, locator: Locator) -> MemberData:
    offset, compressed_size = locator
    data = self._source.view(offset, compressed_size)
    return MemberData(
        self._context.decompress(data, CompressionAlgorithm.DEFLATE, size=member.size)
    )
```

`decompress()` takes one of these methods:

- raw Deflate and Deflate64;
- bzip2;
- Zstandard and LZ4 frames;
- Brotli;
- raw LZO1X, with `size` as the most it may decode to (the call raises
  `UnsupportedFeatureError` without it);
- raw LZMA and LZMA2, with the `properties` bytes the format stores;
- XZ, for `.xz` data kept inside a member, as ZIP method 95 keeps it;
- `STORED`, for data kept as is, so a format with a per-member method can pass every
  method through the same call.

It also takes a `StreamFormat` in place of a method. The data is then a whole stream with
its own framing, decoded the way a file of that format is: `StreamFormat.ZLIB` for
Deflate with the zlib header, and `GZIP`, `XZ`, `LZMA_ALONE`, `LZIP` and the rest.

The decoding uses the caller's decoder limits, process isolation and accelerator
settings. It turns the decoder's errors into archivey's own, so your
`translate_exception()` never sees them. A method whose optional package is missing
raises `PackageNotInstalledError`, and a method not in the list above raises
`UnsupportedFeatureError`.

Where the compressed data ends depends on the method:

- **Zstandard and LZ4** data may be several frames, and all of them are decoded.
- **XZ** data may be several xz streams, with stream padding (groups of four zero bytes)
  between and after them, and all of them are decoded.
- **bzip2** data is one stream, and a second stream after it raises `CorruptionError`.
- **LZMA and LZMA2** end at their end marker. Raw LZMA1, which may have none, then ends
  at `size`.
- For every method, bytes left after that end raise `CorruptionError`.
- A **stream format** ends where its format says. Bytes after that end are reported as
  `ARCHIVE_TRAILING_DATA`, as they are for a file of that format.
- A **stream format with `one_stream=True`** is a member's data that is one stream and
  nothing else, as in XAR. Bytes after its end raise `CorruptionError`, as for a
  method, and a second bzip2 or LZMA Alone stream is such bytes. It takes `ZLIB`,
  `BZIP2`, `XZ`, `LZMA_ALONE`, `ZSTD`, `LZ4` and `BROTLI`; any other stream format
  raises `UnsupportedFeatureError`. One exception, as for a ZIP member: when rapidgzip
  decodes, several zlib streams whose last trailer matches the Adler-32 of them all
  read as one.

**A file in independent blocks.** Some formats store a file as fixed-size blocks, each
compressed on its own, so a reader can start at any block: SquashFS, CAB, WIM and CSO all
do this. Return `block_stream(size, block_size, read_block)`, where `read_block(i)` returns
block `i` decoded. archivey takes care of the rest:

- it calls `read_block` when a read first needs a block, and keeps only the current one;
- it handles reads that cross from one block into the next;
- a seek decodes only the block it lands in, not the file up to it;
- a block of the wrong length raises `CorruptionError`.

Every block but the last has to decode to `block_size` bytes. For a file made of pieces of
different lengths, return a seekable stream of your own.

`read_block` may return the stream `decompress()` gives rather than bytes. archivey then
asks it for one byte more than the block's length and refuses the block if it gets it.
How much the stream decodes to answer is the stream's own: a decoder that buffers decodes
up to its buffer, so keep that buffer near the block size. The SquashFS reader's `read_block`
is short: it reads the block list as far as it needs, returns zeros for a sparse block,
and decodes the rest. Its first branch returns the file's tail, which SquashFS keeps in a
fragment block shared with other files: `read_block` only has to return the right bytes
for each index, wherever the format stores them.

**A block held whole.** When the format gives each block's compressed length and only
the most it decodes to (a SquashFS block decodes to the block size, a file's last block
to less), read the block's bytes and call `context.decompress_block(data, method,
max_size=most)`. It returns the decoded bytes, at most `max_size` of them, under the
same limits and settings as `decompress()`; `max_size` is a cap, and a block that must
decode to an exact length is yours to check. A block that decodes to more, or whose
stream stops before its end, raises `CorruptionError`: you handed it over whole, so it
is damaged, not cut off. The decoded block is held in memory, so a `max_size` above
`max_decoder_memory` raises `ResourceLimitError` before anything decodes. It takes what
`decompress()` takes except raw `LZMA` and `LZMA2`, which need properties
(`PluginError`), and `one_stream=True` as `decompress()` does (bytes after the
stream are damage); `LZ4` here is one raw LZ4 block with no frame, as SquashFS stores
it, and `LZO` is raw LZO1X. The block call refuses a method the caller turned off only
when it decodes a block; when the archive names one method for all its data (a
SquashFS superblock's compressor), call `context.check_compression_allowed(method)` at
open, so that the archive is refused when it opens.

**A deflate block it does not take.** `context.inflate(data, max_size)` decodes a zlib
stream, or raw deflate with `wbits=-15`, and returns `(output, ended)`: at most `max_size`
bytes, and whether the stream ended there. Use it when bytes follow the stream, when you
want only its start, or when each block refers back to the last one's output, which you
pass as `dictionary` (CAB's MSZIP). Call it rather than `zlib` yourself: with
`ProcessIsolation.NATIVE_DECODERS` the caller is promised that no native decoder, zlib
included, reads archive data in their own process. It checks no limit, so bound
`max_size` yourself.

**Your own decoder.** For a method archivey does not decode, wrap the view in your
library's decoder, or one of your own. archivey holds what the stream returns to
`DecoderLimits.max_ratio`, as for any member, so your decoder needs no ratio check. Give the
member's `compressed_size` if the format stores it: without it, archivey can only compare with the
size of the whole archive. What happens inside the decoder is yours to limit. It must stop at the
size the format allows, so pass the expected output size and refuse anything longer. If the archive
says how much memory the decoder needs, call `context.check_decoder_memory()` first.

### Seeking and short reads

The stream does not need to seek. A caller can seek in a member only after opening the
archive with `seekable_members=True`, even when your stream can seek, so pass that in a
test that seeks. When the stream cannot seek, archivey then seeks for it:

- a forward seek reads the bytes in between;
- a backward seek calls `open_member()` again and reads forward from the start, which
  is slow for a large member;
- when the listing gives no `size`, a seek from the end reads to the end once to find it.

A view and a `block_stream()` seek by themselves, and cheaply. A `decompress()` result
seeks by itself too, but a backward seek decodes again from the start, as the fallback
does.

A raw stream may also return fewer bytes than asked before it ends, as an `io.RawIOBase`
may. One that stops each read at the end of a block is an example. archivey asks it again
for the rest, and reads nothing ahead. An `io.BufferedIOBase` is taken at its word, as
that class promises full reads until the end, and so are the streams archivey hands out
(a view, a `decompress()` result, `block_stream()`). For a raw stream whose reads cost more than a
copy, such as one call into a library per read, return `buffered_stream(stream)`, which
puts an `io.BufferedReader` in front of it. Closing that also closes the stream it wraps.

### Streams of your own

When no stream archivey hands out fits, `archivey.formats` has the parts to make one, so
a reader does not write an `io.RawIOBase` subclass by hand.

| You have | Use |
|---|---|
| bytes you produce yourself, a few at a time | a subclass of `ReadStream` |
| another stream whose bytes you change, count or check | a subclass of `WrapperStream` |
| a decoder object of your own and the stored bytes | `decoder_stream(data, decompressor)` |
| a function that reads at an offset | `read_at_stream(read_at, size)` |
| a stream whose first bytes you already read | `prefixed_stream(head, stream)` |

**`ReadStream`.** A subclass writes one method, `read(n)`. It is called only with `n` of 1
or more, and returns up to `n` bytes, or `b""` at the end. `read(-1)`, `readall()`,
`readinto()` and the refusal to read a closed stream are built on it. A stream that can
seek also writes `seekable()`, `seek()` and `tell()`; `resolve_seek(offset, whence,
pos=..., end=...)` returns the position a seek asks for, by the rules of `io.BytesIO`.
A stream that holds something open writes `close()` and calls `super().close()` in it.
Python calls `close()` even on a stream whose `__init__` raised, so it can use only what
`__init__` had set by then.

**`WrapperStream`.** It is a `ReadStream` over one inner stream. `seek()`, `tell()` and
`seekable()` go to the inner stream, and closing the wrapper closes it. Every read goes
through your `read`. When your `read` keeps state, such as a checksum or a count, also
write `seekable()` to return `False`. Then your `read` sees each byte once. Without it, a
seek shows it the same bytes again, and a read to the end that fails part-way seeks back
to where it started.

```python
class Xored(WrapperStream):
    def __init__(self, inner: BinaryIO, key: int) -> None:
        super().__init__(inner)
        self._key = key

    def read(self, n: int = -1, /) -> bytes:
        return bytes(b ^ self._key for b in super().read(n))
```

**`decoder_stream`.** It drives a decoder with the interface of `bz2.BZ2Decompressor`
(`archivey.formats.Decompressor`) over the member's stored bytes, usually a
`ReaderSource.view()`. A read decodes no more than it returns, so reading a header's
worth of a member costs only those bytes. Stored bytes that end before the decoder does
raise `TruncatedError`. A sized read that meets damage returns the bytes before it, and
the next read raises. Closing the stream closes the stored bytes, and calls the decoder's
`close()` if it has one.

**`read_at_stream`.** It makes a seekable stream of `size` bytes from a function
`read_at(offset, n)`, for data that is not one run of the archive, such as a file your
reader finds through a table of extents.

**`prefixed_stream`.** It gives back the whole stream after you read its first bytes to
find out what it holds: `head`, then the rest. Closing it leaves `stream` open, so you
can still read what the other reader left of it; pass `close_stream=True` to close both.

The streams that `decoder_stream()` and `read_at_stream()` return give full reads until
the end, and archivey takes them at their word. A `prefixed_stream()` and your own
subclasses may return short reads, and archivey asks again for the rest. When one of
those later reads raises, archivey keeps the bytes that the earlier ones returned, so
your stream never has to take them back. Bytes that the failing `read` itself took from
its input are yours to keep.

A sized read that meets an error in the data returns the bytes before it, and the next
read raises the error. An error from the caller's own source or callback, an interrupt,
and a `read()` to the end raise at once.

### What archivey checks

archivey checks every member stream against what the listing said.

- **Size.**
    - A stream that ends before `member.size` raises `TruncatedError`, and one that runs
      past it raises `CorruptionError`.
    - A file listed with no size is read to the end of its stream, and only its
      checksums are checked.
    - To find out whether a stream runs past the size, archivey reads one more byte at
      the end. It skips that read for a view or a `block_stream()` no longer than the
      member, which cannot run past it. For another stream that cannot return more
      than `member.size` bytes, such as your own decoder that stops at the size, set
      `bounded=True` on the `MemberData`. The extra read is a measurable part of
      opening a small member. Leave `bounded` off when your decoder still has something to
      check after the last byte, such as an end marker: without the extra read, that
      check never runs.
- **Checksums in the index.** archivey computes every `HashAlgorithm`: CRC-32, BLAKE2sp, MD5,
  SHA-1 and the SHA-2 family. One of these that the index stores, known when listing, goes in
  `member.hashes`, where callers see it: `hashes={HashAlgorithm.SHA1: stored_sha1}`. It is checked
  as the stream is read. A mismatch raises `CorruptionError`, and a full read with a match reaches
  `Verification.CHECKSUM`.
- **Checksums you read when opening.** A checksum the member's own header stores goes in
  `MemberData.digests`, as a `MemberDigest` with its name and stored value. For a name
  archivey computes (`"crc32"`, `"sha1"` and the other `HashAlgorithm` values) that is all; for a
  CRC-16 or any other checksum, also pass a function that makes a fresh hasher, such as a class of
  your own or `hashlib.sha3_256`. A hasher is any object with `update(bytes)` and `digest()`. The
  stored value is `bytes`, equal to what `digest()` returns; archivey keeps a CRC big-endian, so a
  CRC-16 is `crc.to_bytes(2, "big")`. archivey feeds it the bytes as they are read, and checks the
  result the same way as a CRC-32. A checksum archivey computes, given this way, is also added to
  `member.hashes` when the member is opened unless the index already stores it, so callers see it.
  For example, for a header that stores a CRC-32 and a SHA3-256:

    ```python
    return MemberData(
        self._source.view(offset, size),
        digests=(
            MemberDigest("crc32", stored_crc),
            MemberDigest("sha3-256", stored_sha3, hashlib.sha3_256),
        ),
    )
    ```

    A name, ignoring case, appears once in `digests`, and one archivey does not compute
    needs a hasher; otherwise opening the member raises `PluginError`. When the index and
    the header both store a CRC-32, put each where it is read: archivey checks both, so
    a read fails when either does not match the data, rather than one replacing the
    other. A field the format leaves unset (a zero CRC in a header whose value comes
    later, say) is left out, not passed: archivey compares whatever value you give it.

    If the listing already shows that a member has such a checksum, call
    `context.mark_checked(member)` before you yield it. Its `verifiable` is then `CHECKSUM` from
    the start. Otherwise it is `LENGTH` until the member is opened.

- **Checksums the stream checks itself.** If the stream your library returns checks its
  own checksum and raises when it does not match, set `checked=True` on the
  `MemberData`. A read to the end then counts as `Verification.CHECKSUM` too. Raise
  `StreamChecksumError`, or an `EncryptionError` with one as its `__cause__`: the read
  that meets it then returns none of the bytes that failed. After any other error, a
  sized read first returns the bytes before it, and the next read raises. A caller can ask
  for the failed bytes too (`recover_partial_data="all"`, or extraction that keeps partial
  files). If your stream checks its last bytes before it returns them, give it a method
  `return_failed_chunks()`. Archivey calls it before the first read, and from then on the
  stream returns those bytes and raises on the read after them. The call reaches your
  stream through `WrapperStream` and `prefixed_stream()` too. Don't put the stream in
  `buffered_stream()`, which loses the bytes of a read that meets an error. Leave
  `bounded` off, so that archivey makes the read after the last byte.
- **Checksums of a block.** Some formats store a checksum for each compressed block, and
  a block may hold several members. Check it when a member read loads the block, raise
  `CorruptionError` if it does not match, and set `checked=True` on the `MemberData`. While
  listing, call `context.mark_checked(member)`. Don't check the data blocks in `open()` or
  `iter_members()`: opening would then read the whole archive, and one damaged block would
  keep the caller from every member, not only from those in it. A block that holds the
  index is different, and is checked when the index is read.

Whichever way a checksum archivey has no name for gets checked, keep the stored value in
`member.extra` under a key named after your format, such as `"toya.sha3"`, so callers can
see it. Give the key a constant, and list it in the handler's `extra_keys`:

```python
from typing import Final

from archivey.types import ExtraKey


class ToyaExtra:
    SHA3: Final = ExtraKey[bytes]("toya.sha3")


class ToyHandler(IndexedFormatHandler):
    extra_keys = (ToyaExtra.SHA3,)
    ...
```

`ToyaExtra.SHA3` is the string `"toya.sha3"`, so `member.extra[ToyaExtra.SHA3]` and
`member.extra["toya.sha3"]` read the same value, and with the constant a type checker knows
it is `bytes`. Do the same for any other value of your own in `extra`. `extra_keys` leaves
out the keys every format shares (`EXTRA_IS_JUNCTION` and the others without a dot) and
those a nested archive's reader sets.

## Formats read in one pass

A format of header, data, header, data has no index to list from: the only way to find
the members is to read the archive from the start. Such a format can be read from a pipe,
and a plugin for it has two other classes:

- A **`SequentialFormatHandler`** subclass. It declares the format as an
  `IndexedFormatHandler` does, but implements `open_sequential(context)` instead of
  `open()`. There is no `ReaderSource`, because the archive may be a pipe.
- A **`SequentialReader`** subclass. Its `walk(stream)` is a generator that reads headers
  from a `ForwardStream` and yields one `MemberSpan` per member.

The reader parses headers and archivey owns the data. A `MemberSpan` holds the member
and `data_length`, the number of bytes after the header that are the member's data,
stored as they are. archivey hands those bytes to the caller as the member's stream.
Before it resumes the walk, it skips whatever the caller did not read, so when `walk()`
continues after its `yield`, the stream is at the end of the member's data. The walk then
reads any padding and the next header:

```python
import struct
from collections.abc import Iterator

from archivey import ArchiveMember, CorruptionError, MemberType
from archivey.formats import (
    ForwardStream,
    MemberDigest,
    MemberSpan,
    SequentialReader,
)

HEADER = struct.Struct("<2scHII")  # magic, type, name length, data length, CRC-32


class ToysReader(SequentialReader):
    link_target_in_data = True  # a symlink's data is its target

    def __init__(self, context):
        self._context = context

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        while True:
            at = stream.offset
            magic, code, name_len, length, crc = stream.read_struct(HEADER)
            if magic != b"TS":
                raise CorruptionError(f"no header at offset {at}")
            if code == b"E":  # the end-of-archive header
                return
            kind = {b"F": MemberType.FILE, b"L": MemberType.SYMLINK}.get(code)
            if kind is None:
                raise CorruptionError(f"unknown member type {code!r} at offset {at}")
            raw = stream.read_exact(name_len)
            name, name_encoding = self._context.decode_name_and_encoding(raw)
            member = ArchiveMember(
                type=kind, name=name, raw_name=raw, name_encoding=name_encoding
            )
            digest = MemberDigest("crc32", crc.to_bytes(4, "big"))
            yield MemberSpan(member, length, (digest,))
            stream.skip(-length % 4)  # padding to four bytes
```

`ForwardStream` reads forward only. `read(n)` returns fewer bytes only at the end of the
archive; `read_exact(n)`, `read_struct(fmt)` and `skip(n)` raise `TruncatedError` there
instead. `offset` is how far the archive has been read, for messages. A walk never reads
a member's data itself.

On a pipe, `read(n)` waits until all `n` bytes have arrived. `read1(n)` returns up to `n` of
what has arrived, waits only while there is nothing, and returns `b""` only at the end. Use
it to feed a decoder of your own, so that members are listed as they come.

archivey takes the first step of the walk when it opens the archive, so a file that is
not your format fails to open, as a built-in one does. The end of the archive is
`walk()`'s to check: an end marker, a trailer, or bytes after it. Raise
`CorruptionError` or `TruncatedError` when they are wrong, and archivey keeps the members
the walk yielded before it.

What archivey does with the spans:

- **Pipes and passes.** Opened with `streaming=True` (or `open_pipe()`, for a pipe), the
  walk is the reader's one forward pass, so `stream_members()`, iteration and
  `extract_all()` each read the archive once. The listing limits count members as they arrive.
- **Random access on a file.** Opened from a file or a seekable stream without
  `streaming=True`, archivey walks the archive once to list it and records where each
  member's data starts. `open()` and `read()` then read a member directly, in any order.
- **Sizes.** A `FILE`'s `size` is its `data_length`. Leave `size` unset and archivey
  fills it in; a different one raises `PluginError`, since the data is stored as it is.
- **Checksums.** `MemberSpan.digests` are checked as `MemberData.digests` are (see
  [What archivey checks](#what-archivey-checks)). A `HashAlgorithm` digest, such as the
  CRC-32 above, is also listed in `ArchiveMember.hashes`.
- **Link targets stored as data.** With `link_target_in_data = True`, a symlink's data is
  its target. archivey reads it while walking, up to 4096 bytes, decodes it as
  `ReaderContext.decode_name()` does, and drops NULs at its end. A longer one, or one that does not
  match the span's digests, is reported with `SYMLINK_TARGET_UNAVAILABLE` and left unset.
- **Other members' data.** The data of a member that is not a file, a directory or such
  a symlink is skipped. A directory with data keeps it as its `size`: a read delivers
  the bytes, extraction creates the directory, and the listing reports
  `MEMBER_DATA_IGNORED`, as for a built-in format.

`SequentialFormatHandler` takes the same class attributes as `IndexedFormatHandler`, except
`non_seekable_reason`: it reads a pipe. Both share the base class `FormatHandler`, which
holds those attributes and `translate_exception()`. The format's
`archive.info.cost` says the listing needs a scan, and `format_availability()` reports
that it can be read from a source that cannot seek: its `required_source` is
`StreamCapability.FORWARD_ONLY`, where a format read through an
`IndexedFormatHandler` has `SEEKABLE`.

A reader that must know how the file ends before it walks there, to report the cost of
the listing at open, calls `context.read_tail(n)`. It gives the last `n` bytes without
moving the walk, or `None` where they cannot be reached cheaply: a pipe, a stream of
unknown size, a stream whose seeks decode (a compressed member of another archive), or
an archive inside a compression stream. So your reader must also work without them.

### Inside a compression stream

A format read in one pass is often compressed whole, as a `.tar.gz` is: `.cpio.gz`,
`.a.xz`. archivey reads these with no extra code. Registering the format also registers
it inside each compression stream archivey decodes, as
`ArchiveFormat(<your container>, StreamFormat.GZIP)` and so on, and adds your extensions
followed by the compressor's (`.cpio` gives `.cpio.gz`, `.cpio.xz`, `.cpio.zst`, …), as
`format=` spellings too. archivey decodes the stream and `walk()` reads the decoded
bytes, from a file or a pipe.

- **Detection.** A compressed file is first recognised as one gzip or xz member. archivey
  then decodes its first 512 bytes, the same bytes it decodes to find a TAR inside, and
  looks for your `magic` in them. So a sequential format's magic must end within the
  first 512 bytes, and registration refuses one that does not. A format found only by its
  `probe` is found inside a compressor where the name says so (`.cpio.gz`) or with
  `always_probe_content=True`: the probe runs on those 512 decoded bytes. Only `PROBABLE`, or a
  `GUESS` the name raises, counts there: a `GUESS` the name does not back leaves the file a plain
  compressed file, which opens for sure.
- **Cost.** One compression stream holds every member, so the archive is solid:
  `archive.info.is_solid` is `True`, the listing needs decompression, and with random
  access, reading a member before the last one read decodes again from the nearest
  restart point before it: about every MiB for gzip, a frame, member or block boundary
  the listing passed for xz, zstd, lzip and bzip3, and the start for bzip2.
  On a reader that has not listed the archive yet, `stream_members()` and
  `extract_all()` read each member's data as the walk reaches it, so they decode the
  archive once, as for a `.tar.gz`. Once the archive is listed (`members()` first), a
  pass decodes it a second time, in one forward sweep.
- **Limits.** The decoder limits and the decompression-ratio guard apply as for a
  `.tar.gz`, and bytes after the compressed stream are reported with
  `ARCHIVE_TRAILING_DATA`.

### Compression that starts part-way

Some formats store headers and then compress the rest: an RPM package is a few headers
followed by a gzip, xz or zstd stream holding a CPIO archive. A walk reads the headers,
then calls `stream.decompress(StreamFormat.XZ)` and reads on from the stream it returns:

```python
def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
    read_rpm_headers(stream)
    stream = stream.decompress(payload_format)
    yield from walk_cpio(stream)
```

The returned stream holds the decoded bytes, and its `offset` counts them from 0. The
members the walk yields after the call are read from those bytes, from a pipe too, with
random access to them on a file. archivey decodes with its own codecs, a codec added
with `register_codec()` included (pass its `stream_format`), under the
caller's decoder limits and the decompression-ratio guard. The stream the walk called
`decompress()` on refuses further reads. archivey cannot know the archive holds a
compression stream before the walk reaches it, so have `archive_info()` return
`ReaderArchiveInfo(is_solid=True)`: the cost receipt then says members are read through
one stream, and that listing needs decompression, from the moment the archive opens.
The compressed stream is taken to run to the end of the archive: bytes after its end are
reported with `ARCHIVE_TRAILING_DATA`, not refused. A pass over such an archive decodes
it once, as one inside a compression stream does (see **Cost** above).

### An archive inside the archive

Some formats store whole archives as members: a `.deb` is an `ar` archive holding
`control.tar.xz` and `data.tar.xz`, and what a user wants is the files inside them. A
walk hands such a member to archivey's own reader for the inner format and yields its
members as its own:

```python
def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
    size, inner_format = read_box_header(stream)
    for span in self._context.open_nested(stream.take(size), inner_format):
        span.member.name = "payload/" + span.member.name
        yield span
    read_next_header(stream)  # resumes after the inner archive's bytes
```

- **`stream.take(n)`** gives the next `n` bytes as a stream of their own, read forward
  from the archive as they come, from a pipe too. The walk resumes after them: the next
  `read()`, `skip()`, `take()` or `decompress()` first skips what the inner reader left
  unread, such as padding after a tar's end. A `read(0)` or `skip(0)` moves nothing
  and leaves the stream open.
  A span with a `data_length` is not such a call: after a take you read yourself,
  yield one only once the taken bytes were read or skipped, or the read raises
  `PluginError`. After a take you handed to `context.open_nested` or
  `context.decompress`, the span's data starts at the take's end. That holds for the
  take itself, passed as it is, and only once the call took it. A `decompress` that
  raised opened no decoder, and a take wrapped in a stream of your own (an
  `io.BufferedReader`, say) is not recognised: in both cases read the take to its
  end yourself (`taken.read()`) before you yield the span.
- **`context.open_nested(data, format)`** reads `data` with archivey's reader for
  `format` (`ArchiveFormat.TAR_XZ`, say), in one forward pass, and yields one
  `MemberSpan` per inner member, its decoded data in `MemberSpan.data`. A format that
  needs a seekable source (7z, or RAR without RARLAB `unrar` 7.00 or later) raises
  `UnsupportedFeatureError`, and so does an archive nested more than 8 deep, which a format that
  reads its inner format from its own bytes can be made to reach. A format whose provider
  `FormatPolicy(providers=)` leaves out raises it too. The inner reader uses the caller's
  `ArchiveyConfig.fallback_encoding` when your handler sets `uses_encoding`. Call it from
  `walk()`, from an indexed reader's `iter_members()`, or from its `open_member()` for a member
  listed from an inner archive; anywhere else it raises `ArchiveyUsageError`. Stop early by
  closing the iterator it returns; archivey closes one left open when the archive closes.
- **One archive to the caller.** The inner reader works for the outer one: it shares the
  outer archive's limits rather than getting its own. What it keeps counts toward the
  same `max_metadata_bytes`, its decoders get the `max_decoder_memory` the outer levels
  left, and its `max_ratio` is to the outer archive's compressed size. What it reports
  (a TAR header it had to guess at, bytes after its end) goes into the outer reader's
  diagnostics, naming
  the member as the caller sees it, and reaches that member's `diagnostics`, while the
  data is read too. Its errors raise from the walk. Names are checked once, by the
  outer listing, after the walk renames them.
- **Yield every span, in order.** The inner reader numbers its members as the outer
  listing will, so yield each span before taking the next. The walk may change the
  member first: rename it (and a hard link's `link_target` with it: the inner listing
  has normalized it already, and archivey normalizes the renamed one again), or add
  `MemberSpan.digests` from a checksum list the outer archive keeps.
- **Borders between trees.** A walk that joins several trees into one listing names
  the borders between them, and archivey checks each inner member against them.
  `open_nested(data, fmt, under="Payload/")` lists the inner members in that folder and
  refuses one that extracts outside it (`Payload/../Bom` would replace the outer
  `Bom`). `keep_out=("DEBIAN/",)` names folders no inner member may reach, under any
  spelling a filesystem takes for the same folder, by a hard link or through the inner
  archive's own symlinks (`d -> .`, then `d/DEBIAN/control`). With either, a member
  under a symlink of the inner archive is refused, since where it lands depends on
  which members are extracted.
- **Data read whole.** A walk that reads an inner member's data itself, as a `.deb`
  reads `control` for the archive info, calls `data, span = context.read_nested(span)`
  and yields the returned span. Its data is served from the bytes read, which count
  once toward `max_decoded_bytes`, not twice. Charge them with `charge_metadata`
  first.
- **A digest over the inner archive as stored.** Wrapping the take to hash its bytes makes
  it a stream archivey reads forward only. `stream.take_watched(size, digest.update)` gives
  you the bytes and leaves the take as it is: hand `.stream` to `open_nested()`, and call
  `.finish()` once the inner archive is read, which passes on the bytes nothing read. It
  returns `None` when the source is read once: take the bytes and wrap them then. In an
  archive that is cut inside those bytes, the stream ends where the file does, with no
  error, and `open_nested()` and `.finish()` raise `TruncatedError` afterwards. When you
  decode the bytes first (decryption, base64), hand `open_nested()` what
  `.over(data, damage)` returns, where `data` is your decoded stream, able to seek.
- **Cost.** Inner members are decoded data, so the rules of the next section hold: a
  pass reads them once, and `open()` of one afterwards walks the archive again to it.
  When `data` is what `stream.take()` returned and the source can seek, that walk is
  kept, and an `open()` of a member it has passed goes back inside the inner archive
  instead of walking again. Data you wrap or decode first is read forward only.
  Have `archive_info()` return `ReaderArchiveInfo(is_solid=True)`.

### Data a library decodes

Some formats compress each member on its own, with a method only a library decodes (ACE),
or are read through a library that decodes as it walks (a libarchive wrapper).
There are no stored bytes to describe with `data_length`. Hand archivey the decoded
data instead, as a stream in `MemberSpan.data`, and leave `data_length` at 0:

```python
def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
    while (header := read_header(stream)) is not None:
        member = ArchiveMember(type=MemberType.FILE, name=header.name, size=header.size)
        data = MemberDecoder(stream, header.method, header.packed_size)
        yield MemberSpan(member, 0, (MemberDigest("crc32", header.crc),), data=data)
        stream.skip(data.packed_left)
```

- **When it is read.** The stream needs to be good only until the walk moves on.
  Before archivey asks `walk()` for the next member, it reads what the caller left of
  the data, up to the `size` you gave the member, and closes the stream. So when `walk()` resumes,
  the library is past the member, and the walk reads on from there.
- **Sizes.** Give `size` when the header lists it. Data longer than it raises
  `CorruptionError`, and shorter `TruncatedError`, as for any member. A `FILE` with no
  `size` is read to the end of the stream, and `size` is filled in once it has been.
  Draining unread data stops one byte past the `size` you gave, so a header that lies
  about it cannot make archivey decode without end. That holds for a hard link too, which
  archivey lists with `size` 0. With no `size`, the data is drained to the end of the
  stream, within the reader's limits.
- **Checks.** `MemberSpan.digests` are checked against the decoded bytes. If the
  library checks them itself and raises when they do not match, set
  `MemberSpan(checked=True)`, as for `MemberData.checked`. The failed check then belongs
  to that member, and the walk goes on to the next one. So raise `StreamChecksumError`, or an
  `EncryptionError` with one as its cause, only once your library is past the member's
  data. An error that `translate_exception()` turns into one of these counts too. Any other
  error ends the walk.
- **Random access.** A member's decoded data exists only while the walk is at it. In a
  pass (`stream_members()`, `extract_all()`), archivey reads it right then, so the
  archive is decoded once. `open()` or `read()` of a member afterwards walks the archive
  again from the start to that member, draining the members before it. Opening members
  in archive order carries on from the last one, so reading them all in order decodes
  the archive once more, not once per member. With `seekable_members=True`, a seek
  back walks again too. Have `archive_info()` return
  `ReaderArchiveInfo(is_solid=True)` so the cost receipt says so.
- **Walking again.** Because of that, outside a pass each open member stream that
  reads its data through a walk has a walk of its own, so `walk()` is called again
  while an earlier walk is still open, and with `concurrent_operations=True` from
  several threads. A pass has the reader to itself: while one runs, nothing else reads
  the archive. Keep a walk's state in the generator, not on the reader. A second walk
  must yield the same members in the same order: archivey finds a member again by its
  place, and raises `PluginError` if another member is there.
- **Threads.** archivey calls your reader's methods from one thread at a time, and
  holds one lock per reader across each call into it and each read of the streams it
  returns, so you need no lock of your own. It never closes a stream while one of its
  reads runs, and never closes your reader while one of its methods runs.
  `translate_exception()` is the one method called without that lock: map the
  exception you are given, and read no state of the reader or its library there.
- **Link targets.** With `link_target_in_data = True`, a symlink's target is read from
  its decoded data.

## Reading untrusted bytes

archivey cannot check how your reader parses the archive, only what it hands back.
These habits keep a crafted file from doing more than raising one of archivey's errors:
`CorruptionError`, `TruncatedError` or `UnsupportedFeatureError`.

- **Read with `ReaderSource.read_struct()` and `read_exact()`** wherever the bytes must
  all be there, as the example does. They raise `TruncatedError` when the archive ends
  early. They and `read_at()` are the cheap way to parse: each is one read of the
  archive, with no stream built, and safe from any thread. Keep `view()` for a member's
  data.
- **Check every size and offset against what the format allows** before you allocate or
  read with it. Bound offsets by the format's own structures (a superblock's table
  offsets, an index's declared extent, the bytes a read returned), and also by
  `ReaderSource.size` when it is not `None`: it is `None` for a stream whose length
  archivey cannot learn cheaply. Refuse a count or length larger than the format can
  hold, and bound a count the format leaves wide open by `config.listing_limits`.
- **Count the records you skip.** archivey counts the members you yield, but not the deleted
  or unknown entries your reader passes over, so a file with millions of them passes no limit.
  Count them too, and raise `ResourceLimitError` past `config.listing_limits.max_members`
  (`None` means no limit).
- **Charge an index you decompress, before you decompress it.** Call
  `ReaderContext.charge_listing_decoded(size)` with its decoded size, which counts toward
  `ListingLimits.max_decoded_bytes`. Then decode it with `decompress_block()`, which stops at
  `max_size`. When the format does not store the decoded size, decode first, with the most the
  format allows as `max_size`, and then charge the length you got. If the format sets no maximum
  either, choose one, no higher than `config.decoder_limits.max_decoder_memory` when that is set.
  You can do this in the handler's `open()` or in `iter_members()`. If you keep the
  decoded index in memory, also charge that toward `max_metadata_bytes`: with
  `charge_metadata(size, what="the index")` when `iter_members()` reads it and lets it go, or
  with `charge_retained_metadata()` when the reader keeps it until it closes. Only the second
  one can be called in `open()`. The compressed bytes need `charge_metadata()` of
  their own only if you keep those too.
- **Walk trees with a loop and a set of what you have seen**, not recursion. A directory
  that lists itself is then an error, not a hang.
- **Validate names** before you yield them. A name with `/` in a format that stores one
  path component per entry is damage. archivey checks the final path in any case.
- **Cap every decode** at the size the format allows, as
  [Where the bytes come from](#where-the-bytes-come-from) describes for a decoder of
  your own.
- **Raise archivey's exceptions** for damage, and let your own bugs propagate, as
  [Errors](#errors) describes.

The SquashFS reader's tests show a way to test this. They take an image `mksquashfs`
wrote, change one field (a block size, a fragment index, a directory entry's type) and
check that each change raises `CorruptionError`, `TruncatedError` or
`UnsupportedFeatureError`.

## Encrypted archives

A reader never reads the caller's `password=` itself. Where a part of the archive needs
a password, it hands archivey a `NeedsPassword` request that says how to test one, and
archivey tries the caller's passwords on it and gives back what the winning one
unlocked. archivey tries them in the same order, and raises the same errors, as for a
ZIP or 7z archive: the password that last unlocked a part of this archive first, then
the passwords given, then the caller's password callback, one answer at a time.

Three things make a format ready for passwords:

- Set `supports_password = True` on the handler. Without it, archivey reports a
  `password=` given for the format as unused, and treats a request from its reader as a
  plugin bug.
- Mark what needs a password. An encrypted member gets `is_encrypted=True` on its
  `ArchiveMember`. When the member list itself is encrypted, as in a 7z archive with
  encrypted headers, set `is_encrypted=True` on the reader's `ReaderArchiveInfo` too.
- Hand over a `NeedsPassword` where the reader needs the key.

### A request from `open_member`

Say TOYA encrypts a member with a key derived from the password, and its index entry
stores one check byte of that key, as ZipCrypto does. `open_member` returns a request
in place of the `MemberData`, and archivey calls its `then` with the key that won:

```python
import hashlib
import zlib

from archivey.formats import NeedsPassword, PasswordConfirmVerdict

ROUNDS = 10_000


class ToyReader(IndexedReader[Locator]):
    ...

    def _key(self, password: bytes, salt: bytes) -> bytes:
        # Counted against the caller's key-derivation limit before the work.
        self._context.charge_key_derivation(ROUNDS)
        return hashlib.pbkdf2_hmac("sha256", password, salt, ROUNDS)

    def open_member(
        self, member: ArchiveMember, locator: Locator
    ) -> MemberData | NeedsPassword[bytes, MemberData]:
        offset, size, crc32, salt, check_byte = locator
        if not member.is_encrypted:
            return MemberData(self._source.view(offset, size))

        def check(password: bytes) -> tuple[bytes | None, PasswordConfirmVerdict]:
            key = self._key(password, salt)
            if key[0] != check_byte:
                return None, PasswordConfirmVerdict.REJECTED
            # One byte in 256 matches by chance: not enough to be sure.
            return key, PasswordConfirmVerdict.INCONCLUSIVE

        def full_check(
            password: bytes,
        ) -> tuple[bytes | None, PasswordConfirmVerdict]:
            key = self._key(password, salt)
            crc = 0
            with somelib.decrypting_reader(self._source.view(offset, size), key) as data:
                while chunk := data.read(1 << 16):
                    crc = zlib.crc32(chunk, crc)
            if crc != crc32:
                return None, PasswordConfirmVerdict.REJECTED
            return key, PasswordConfirmVerdict.CONFIRMED

        def then(key: bytes, verdict: PasswordConfirmVerdict) -> MemberData:
            data = somelib.decrypting_reader(self._source.view(offset, size), key)
            return MemberData(data, unlocked=verdict)

        return NeedsPassword(
            member.name, check, full_check=full_check, member=member, then=then
        )
```

`check` tests one password and returns what it unlocked with a verdict:

- `CONFIRMED` when the archive proves the password right. That takes a check at least
  as strong as a CRC-32 over 4 bytes or more, or a cryptographic one: an HMAC, an AES
  key-wrap check, a key-check value of 4 bytes or more.
- `INCONCLUSIVE` when the password passes a weaker test, such as a check byte or a
  file magic in the first decrypted block.
- `REJECTED`, with `None` in place of the data, when the password is wrong.

A `CONFIRMED` password wins at once. An `INCONCLUSIVE` one is set aside while archivey
tries the other passwords given. archivey then runs `full_check`, if the request has
one, when more than one password passed, when one passed while the callback could still
be asked for another, and on each answer the callback gives. Give a `full_check` only
where the reader can read the part again, and make it read in bounded chunks, as above,
rather than hold the part in memory.

Pass the verdict on, as `MemberData(unlocked=verdict)`. Under an `INCONCLUSIVE`
password, a checksum that fails at the end of the member raises an `EncryptionError`
that says the password is wrong or the data damaged, rather than a plain
`CorruptionError`.

archivey writes every password error for you, all `EncryptionError`, with `what`
naming the part:

- "{what} is encrypted: pass password= to read it" when no password was given;
- "Wrong password for {what}" when `check` rejected every one;
- "Wrong password for {what}, or its data is damaged" when `full_check` rejected one,
  since a checksum also fails under the right password when the data is damaged.

An exception that `check`, `full_check` or `then` raises ends the search, and goes
through `translate_exception()` like any other.

### Where else a request can come from

- **The handler's `open`**, for an archive encrypted as a whole: return a request
  whose `then` builds the reader. Leave `member` at `None`, and the password callback
  is shown no member.
- **`iter_members` or `walk`**, when the listing itself needs the key, or a sequential
  format reaches an encrypted part: yield the request, with no `then`, and take the
  result from the `yield`:

  ```python
  key, verdict = yield NeedsPassword("payload 2", check)
  ```

  A sequential walk cannot read a part twice, so its request has no `full_check`, and
  archivey decides on `check` alone.
- **A `then`** may return a further request, for a format that needs two keys.

### What archivey takes care of

- **Each part is unlocked once.** archivey keeps the password that won each request
  for the life of the reader. When the same member is opened again, or a seek takes
  its stream back to the start, the saved password is tried first, and the caller's
  password callback is never asked twice for the same part.
- **The callback runs outside your code.** `check`, `full_check` and `then` run under
  the same locks as the call that handed over the request, so they may read the
  archive as that call could. The caller's callback runs between them, never inside
  them.
- **Limits.** Call `charge_key_derivation()` before each key derivation with the
  number of rounds the archive asks for, as `_key` does above. A malicious archive can
  ask for a billion rounds, and the call raises `ResourceLimitError` before the work
  when the caller's limit would be passed.
- **Opening the member again.** When archivey opens a member again, the new
  `MemberData` must state the same `digests`, `checked` and `bounded` as the first: a
  change is a plugin bug.

## Errors

When the archive is damaged, raise archivey's own exceptions from the reader:
`CorruptionError` for bytes that cannot be right, `TruncatedError` for an archive that
ends too early, and `UnsupportedFeatureError` for a feature your reader does not handle.

An exception from a library you wrap can go through `translate_exception()`. It is asked
about every exception raised while archivey calls the reader, and while a member stream
it returned is read. Errors from `ReaderContext.decompress()` are archivey's own already
and never reach it. Return the archivey exception to raise in its place, or `None` to
let it propagate as it is:

```python
def translate_exception(self, exc: Exception) -> archivey.ArchiveyError | None:
    if isinstance(exc, somelib.BadArchive):
        return archivey.CorruptionError(str(exc))
    return None
```

Define it on the handler to cover `open()` too, where there is no reader yet. The
plugin's `translate_exception()` is also asked about anything the reader's returns
`None` for, so a translation that needs nothing from the open archive is written once,
on the plugin.

A message that names a place in the file should say `source.file_offset(pos)` rather than `pos`.
The two differ for an archive behind the program of a self-extracting file: the `ReaderSource`
starts at the archive, and the person reading the message sees the whole file. archivey finds such
archives only for the formats of its own packages today, so for yours they are equal.

When a plugin breaks the interface itself, archivey raises
`archivey.exceptions.PluginError`: a walk that yields something else than a
`MemberSpan`, say, or a `hold()` outside a walk. Its message names your handler class and
your package, and its `plugin` and `provider` attributes hold the two names. It is
neither an `ArchiveyError` nor an `ArchiveyUsageError`, so a program that skips damaged
archives does not skip your bug, and `translate_exception()` is never asked about it.
Where this guide says that something is a plugin bug, this is the error. Three
mistakes raise other errors. A class that `register_format()` or `register_codec()`
refuses raises `ArchiveyUsageError`. A `StoredMetadata` with a value it cannot hold, and a
negative size given to the stream's `read()`, `read1()`, `skip()` or `take()`, raise
`ValueError`, since the value may come from a damaged file, and `translate_exception()` is
asked about it.

Once the reader is torn down, a `ReaderContext` call that does work (`decompress`,
`open_nested`, `report`, the `charge_` and `check_` calls, the timestamp setters and
the like) raises `ArchiveyUsageError`, as a call on the closed reader does. `close()`
closes the reader's member streams, and teardown waits for work already running on
them; the context stays usable until teardown ends, the plugin's own `close()`
included. archivey refuses the calls itself, so a reader needs no check of its own.

## Reporting problems that do not stop the read

Some damage is worth telling the caller about without refusing the archive: a date that
is not a date, a header field that had to be skipped, bytes after the end of the
archive. Report it with `ReaderContext.report()`, using one of archivey's own diagnostic
codes and the context type that code takes, which `archivey.formats` exports. For bytes after the
end, when the format says where the archive ends, `ReaderSource.first_nonzero(end)` gives the
position of the first byte at or after `end` that is not zero padding (subtract `end` for the
padding's length), looking at most `archivey.formats.DEFAULT_TRAILING_SCAN` bytes (1 MiB), as
archivey's own readers look. Report a hit as `ARCHIVE_TRAILING_DATA`, whose context is an
`ArchiveEofContext`:

```python
from archivey.diagnostics import DiagnosticCode
from archivey.formats import ArchiveEofContext

hit = self._source.first_nonzero(end)
if hit is not None:
    self._context.report(
        DiagnosticCode.ARCHIVE_TRAILING_DATA,
        f"A non-zero byte is {hit - end} bytes after the end of the archive",
        ArchiveEofContext(
            format="toya",
            expected_marker="zeros_to_eof",
            expected_bytes=0,
            observed_bytes=hit - end,
            observed_kind="nonzero",
        ),
    )
```

A report about one member, here a date that isn't one:

```python
from archivey.diagnostics import DiagnosticCode
from archivey.formats import MemberTimestampContext

self._context.report(
    DiagnosticCode.MEMBER_TIMESTAMP_INVALID,
    f"Invalid date for {member.name!r}: {raw!r}",
    MemberTimestampContext(
        member_name=member.name,
        field="modified",
        source="header",
        value_repr=repr(raw),
    ),
    member=member,
)
```

Each code takes its own context type (`MEMBER_DATA_IGNORED` takes `DirectoryDataContext`
or `LinkDataContext`). These are the codes a format reader usually needs:

| Code (`DiagnosticCode.`) | Context type | Use it for |
| --- | --- | --- |
| `ARCHIVE_TRAILING_DATA`, `ARCHIVE_EOF_MARKER_MISSING` | `ArchiveEofContext` | Bytes after the end, or no end mark |
| `ARCHIVE_STRUCTURE_INCONSISTENT` | `ArchiveStructureContext` | A damaged structure that the read works around |
| `ARCHIVE_UNLISTED_DATA` | `UnlistedDataContext` | Data that belongs to no member |
| `MEMBER_HEADER_DAMAGED` | `MemberHeaderDamageContext` | A member listed from a header that failed its checksum |
| `MEMBER_HEADER_RECORD_SKIPPED` | `MemberHeaderRecordContext` | An optional record of a member that was dropped |
| `MEMBER_TIMESTAMP_INVALID` | `MemberTimestampContext` | A time in a form that no `ReaderContext` time method takes |
| `MEMBER_TYPE_UNKNOWN` | `UnknownMemberTypeContext` | A member type you don't know |
| `MEMBER_SPECIAL_FILE_HAS_DATA` | `SpecialFileDataContext` | A device or socket stored with data |
| `DIGEST_UNVERIFIABLE` | `DigestContext` | A stored checksum that can't be checked |

[The API reference](api.md) describes each code, and `help()` on a context type lists its fields.

Leave `archive_name` and `member_id` unset: archivey fills them in. Pass `member` to
attach the report to a member, either while listing it (before it is yielded) or while
opening it.

Name the member in the report as the archive stores it, the same name you give
`member.name`. archivey normalizes names only once `iter_members()` or `walk()` yields
them, so it holds a report made while listing until then, and sends it with the
normalized name as the context's `member_name`. The message goes out as you wrote it,
so it can quote `./dev` for the member listed as `dev`: callers match a report to its
member by `member_name`, not by the message. The caller's `DiagnosticPolicy` applies
when the report is sent, so a code the caller raises on raises from the listing. A
report on a member you never yield is sent when the walk ends, under your name and
with no member id, or when the reader closes if the walk's first step, taken at open,
was never listed. It raises only if the walk reached its end: when the caller stopped
the listing early, or damage ended it, the report is recorded and the policy does not
raise. In a walk archivey starts over to reach member data, a report names the member
as listed.

A symlink whose target cannot be read is reported with
`ReaderContext.link_target_unavailable()`, which also leaves `link_target` unset and
tells extraction whether the archive holds a target the reader could not reach.

The caller finds the reports in `archive.diagnostics` and `member.diagnostics`. In a test of your
own, `[d.code for d in archive.diagnostics.retained]` lists the codes.

`ReaderContext.config` is the caller's `ArchiveyConfig`. A reader that parses a large
index itself can bound that work by `config.listing_limits`. archivey applies those
limits to the members it is handed in any case.

A format with settings of its own gives them an options class: a frozen dataclass whose
fields hold plain values (text, numbers, booleans, a named choice or a path; a config
with any other value is refused) and all have defaults. The caller passes one object of it in
`ArchiveyConfig(format_options=[MyFormatOptions(...)])`, and the reader reads it with
`context.options(MyFormatOptions)`, which returns the caller's object, or
`MyFormatOptions()` when there is none. The lookup matches the class exactly, so a
subclass is a different options class.

A reader that keeps members back to yield them later, such as a CPIO hard link held
until the link that carries its data, passes each one to `ReaderContext.hold()` when it
keeps it, from `walk()` or `iter_members()`; a call made anywhere else raises
`PluginError`. The member then counts toward `max_members` and
`max_metadata_bytes` with the members already listed, and `hold()` raises
`ResourceLimitError` when it would cross either. Pass what the held members are as
`reason=`, for the error. Yielding that same member object takes the hold off before
archivey lists it, so it is counted once; a copy would count twice until the walk
ends. In a walk archivey starts over to reach a member's data, `hold()` does nothing.

A walk that keeps something in memory beyond its members, such as an ar long-name
table or an RPM header, passes its size to `ReaderContext.charge_metadata(nbytes,
what=...)` before reading it. The bytes count toward `max_metadata_bytes` with the
members, and the call raises `ResourceLimitError` when they would cross it. The charge
lasts until the walk ends. Like `hold()`, it is called from `walk()` or
`iter_members()` only. A name read only to put on the member it yields needs no
charge, since archivey counts the member. A table kept to look names up in is
charged, though its entries become names. In a reader that `open_nested` built, the
charge counts toward the outer archive's total too.

These calls cover work a reader does outside the walk and the member streams. Their
names follow one rule: a `charge_x(n)` call adds `n` to a count archivey keeps and
raises past the limit, and a `check_x(value)` call compares a value your reader holds
with the limit and keeps nothing.

| Call | Limit | When to call it | How long it counts |
| --- | --- | --- | --- |
| `hold(member)` | `max_members`, `max_metadata_bytes` | listing (`walk()`, `iter_members()`) | until the member is yielded, or the walk ends |
| `charge_metadata(n, what=)` | `max_metadata_bytes` | listing | until the walk ends |
| `charge_retained_metadata(n, what=)` | `max_metadata_bytes` | any time | until the reader closes |
| `charge_listing_decoded(n)` | `ListingLimits.max_decoded_bytes` | open and listing (does nothing in a member read) | for the listing |
| `charge_key_derivation(rounds)` | `max_key_derivation_rounds` | a `NeedsPassword` check | for the whole archive |
| `skip_decoded(read, n)` | `max_nest_decoded_bytes` | outside a member stream | for the whole archive |
| `check_decoder_memory(declared, what=)` | `max_decoder_memory` | before making a decoder | nothing is kept |
| `check_archive_ratio(total, archive_size=, what=)` | `DecoderLimits.max_ratio` | each time your total grows | nothing is kept: your reader keeps `total` |
| `check_compression_allowed(method)` | `ArchiveyConfig.formats`, library settings | at open, or before decoding with your own code | nothing is kept |

- `check_decoder_memory(declared, what=...)` refuses a decoder allocation the archive
  declares, such as a window size, when it passes `max_decoder_memory`. Call it before
  making the decoder, with the size the header gives. For a count worked out from
  header values, `counted_from=` names them, and the message says the count is counted
  from them.
- A table the reader keeps for as long as it is open, read on first use, is not a
  `charge_metadata` charge. `charge_retained_metadata(nbytes, what=...)` counts it
  against `max_metadata_bytes` with what the listing holds, at any time, and the charge
  lasts until the reader closes. This is the recommended way. A reader with its own
  accounting, which keeps its own total instead, raises
  `context.metadata_limit_error(detail)`, archivey's own listing-limit error, past it.
- `charge_listing_decoded(n)` counts bytes decoded to list the archive (a compressed
  catalog block) toward `max_decoded_bytes`. Your reader charges its listing work
  whatever decodes it: your own code, a speedup, `decompress()` or
  `decompress_block()`, none of which draws this budget itself. What the handler's
  `open()` or `open_sequential()` charges counts with the first listing. During a member
  read it does nothing: the member's limits hold there.
- `check_compression_allowed(method)` refuses, with `UnsupportedFeatureError`, a
  compression method `ArchiveyConfig.formats` turns off, and, with
  `PackageNotInstalledError`, one whose library is missing or turned off. Ask it at
  open for a method the archive declares for all its data, and before decoding with
  your own code or a speedup; `decompress()` and `decompress_block()` ask it
  themselves.
- `check_archive_ratio(total, archive_size=..., what=...)` holds work your reader
  repeats by its own choice (a cached block decoded again for each member that needs
  it) to `DecoderLimits.max_ratio` times the archive's size. The check is stateless:
  keep one running total and call it each time the total grows. With `archive_size`
  `None` (unknown) or 0, no ratio is checked.
- `skip_decoded(read, n)` decodes and drops `n` bytes through your `read(k)`, counting
  them toward `max_nest_decoded_bytes`: the start of a solid block, decoded to reach a
  member inside it. A member stream's bytes are counted already. It returns the bytes
  it skipped: fewer than `n` only when `read` returned `b""` first, which your reader
  treats as truncated data.
- `mark_checked(member)`, while listing, says that a read to the end checks every byte
  of a member whose `hashes` holds no checksum, because your reader checks a checksum
  per block, or gives one in `MemberData.digests` or sets `MemberData.checked` when the
  member is opened. The member's `verifiable` is then `CHECKSUM`.
- `register_spanning_pass(run)`, called once at open, registers a check whose bytes no
  member read reaches, such as a disk image's per-partition checksum that also covers
  free space. `verify_all()` calls `run(check_open)` after reading the members, at
  every `verify_all()` call. `run` reports through its `spanning_check` checks, and
  your reader keeps the results, so a second call decodes nothing. `run` calls
  `check_open()` between its reads, so that closing the reader stops it. It returns
  whether the pass was registered: on a context you build yourself in a test it does
  nothing and returns `False`, and `spanning_check` raises `ArchiveyUsageError` there,
  so make your checks only when it returned `True`.
- `is_callback_error(exc)`, from `archivey.formats`, tells an exception the caller's own
  callback raised to stop (`on_source_read`, `on_diagnostic`). A reader that catches
  archivey's errors to turn them into a result of its own raises such an exception
  again unchanged.

A partition checksum pass, as DMG runs one. The checks are made while listing; the
pass computes each result once and reports it to the check of the latest listing:

```python
class MyImageReader(IndexedReader[MyEntry]):
    def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
        self._source = source
        self._context = context
        self._partitions = read_partition_table(source)
        self._checks: dict[int, SpanningCheck] = {}
        self._crc_ok: dict[int, bool] = {}  # kept for every later verify_all()
        self._checking = context.register_spanning_pass(self._check_partitions)

    def iter_members(self) -> Iterator[MemberRecord[MyEntry]]:
        for index, partition in enumerate(self._partitions):
            if self._checking:
                check = self._context.spanning_check(("partition", index))
                self._checks[index] = check
            for entry in partition.entries():
                if self._checking:
                    check.cover(entry.member)
                yield MemberRecord(entry.member, entry)

    def _check_partitions(self, check_open: Callable[[], None]) -> None:
        for index, check in self._checks.items():
            if index not in self._crc_ok:
                partition = self._partitions[index]
                crc = 0
                for offset in range(partition.start, partition.end, 1 << 20):
                    check_open()  # raises once the reader is closed
                    length = min(1 << 20, partition.end - offset)
                    crc = zlib.crc32(self._source.read_at(offset, length), crc)
                self._crc_ok[index] = crc == partition.crc
            if self._crc_ok[index]:
                check.passed()
            else:
                check.failed(f"partition {index} does not match its CRC-32")
```

## Archive details

`archive_info()` returns a `ReaderArchiveInfo` with what archivey cannot work out itself:

```python
def archive_info(self) -> ReaderArchiveInfo:
    return ReaderArchiveInfo(
        format_version="1", comment=self._comment, extra={"toya.count": self._count}
    )
```

Its other fields are `is_solid`, for members that share one decode, and `is_encrypted`, for a
member list that is itself encrypted. The keys of `extra` start with your format's name, and go in
the handler's `extra_keys` with [those of the members](#what-archivey-checks). A key a
built-in format already defines, such as `7z.volume_count`, is not yours to write. archivey
fills in the rest of `archive.info`.

## Detection

archivey recognises a plugin's format by its `magic`, its `extensions`, and an optional
`probe`:

- A **magic** is exact bytes at an offset. It counts only when no built-in format's magic matched,
  so a plugin never takes a file archivey recognises by an exact signature. That includes the
  signatures archivey looks for further in, such as an ISO image's at 32 KiB. A plugin can take one
  archivey knows only by weaker evidence, such as its extension or an old TAR header without the
  `ustar` mark, so choose a magic that text and other formats do not start with. Because of the
  signatures further in, detection reads about 32 KiB of a file before it decides that the file is
  in your format, not the 4 KiB a built-in magic near the start needs. That is as far as it reads:
  a magic has to end within the first 32,774 bytes, where an ISO image's ends. One that ends later
  finds the format only for a caller whose `DetectionBudget` sets a wider `max_far_bytes`, and for
  a package archivey finds by itself `list_providers()` says so.
- An **extension** is a dot and at least one more character, such as `.toya`. It may have more
  dots, as `.toya.old` does, and a space, but no `/` or `\`: registration refuses the format. An
  extension that a built-in format uses is refused at registration too.
- A **probe** is a function that takes the first bytes of the source and returns a verdict:
  `DetectionConfidence.REJECTED` when the bytes are not your format, `DetectionConfidence.GUESS`
  when they might be, and `DetectionConfidence.PROBABLE` when they are. A probe that can only tell
  yes from no returns `PROBABLE` or `REJECTED`. `detect_format()` reports the verdict as the
  confidence, and reports a `GUESS` as `PROBABLE` when the source's name has one of your extensions.
  `CERTAIN` is for exact signatures only: a probe that returns it, or returns `None`, `True` or
  `False`, counts as no match, with the same warning as a probe that raises. So a probe that forgets
  a `return` shows up in the log. The probe gets only the bytes detection has already read, and runs
  after every built-in check. Like a built-in format's probe, it runs when the source's name
  has one of your extensions, when the source has no name at all (a stream passed to
  `open_stream()`), or when `ArchiveyConfig(always_probe_content=True)` is set. So it
  sees untrusted bytes that may not be your format at all. The prefix may be shorter
  than your format's header. A probe that raises counts as no match, and the first
  time it does archivey logs a warning on `archivey.detection`. `MemoryError` and
  `OSError` are the exception: they propagate, as everywhere else, so decide from the
  prefix alone and do not reach outside it. Use a probe only for a format with no fixed
  signature.

`FormatInfo.provider` is the name your registration gave as `provider=` when detection chose your
format, and `"archivey"` for a built-in one. See [Registration and trust](#registration-and-trust).

## Optional dependencies

A plugin that wraps a library names its modules in `requires` and what to install in
`install_hint`:

```python
class CabHandler(IndexedFormatHandler):
    requires = ("cabarchive",)
    install_hint = "pip install cabarchive"
```

When a module is missing, `format_availability()` reports the format as
`FormatSupport.NONE` with the hint, and opening a file of that format raises
`PackageNotInstalledError`, as for a built-in format whose extra is not installed.

A caller can turn an optional package off with `FormatPolicy(exclude_libraries=)`, or
allow only some with `FormatPolicy(only_libraries=)`. Both take any package, yours included, so a
caller who allows only some has to list every package your plugin needs. Say in your documentation
which ones those are. archivey checks `requires` against it, so a plugin that names the package
there needs nothing more: the format is reported as not available, and its content probe does not
run. A probe is not handed the policy, so it must not import anything `requires` does not
name. A plugin that imports an optional package only for some files, outside
`requires`, checks `context.config.formats.allows_library("pyppmd")` itself before it imports
the package, and raises `PackageNotInstalledError` with a `MissingComponent` whose
`reason` says the policy turned it off. The helper the built-in readers use for that
reason is internal, so a plugin writes its own.

A library that needs a file name rather than a stream can use `ReaderSource.path`, which is
the path the archive was opened from, or `None` when it was opened from a stream.

## Fast decoders from archivey-speedups

archivey-speedups, archivey's optional Rust package, makes some decoders faster and safer, with the
same results either way. A reader asks for one by name with `context.speedup()`, and a codec with
`call.speedup()`. The call returns the speedup when it can run, and `None` when it can't:
the package is not installed or too old, the caller's `FormatPolicy` turns it off, or,
for a decoder under `ProcessIsolation.NATIVE_DECODERS`, no decoder child can run it.
`"crc16_arc"` and `"crc32c"` are checksums, and checksums run in this process under every
isolation setting, so those two are not affected. Keep a Python decoder with the same interface for
the `None` case:

```python
make = context.speedup("lzw") or my_lzw.Decompressor
decoder = make(max_width=16, block_mode=True)
```

Each one decodes one format's variant of a method, so check that yours is the same:

| Name | What it decodes |
| --- | --- |
| `"adc"` | Apple Data Compression, in old DMG images |
| `"brotli"` | Brotli |
| `"crc16_arc"` | The CRC-16/ARC checksum, as LHA uses |
| `"crc32c"` | The CRC-32C checksum (Castagnoli), as framed Snappy uses |
| `"lzfse"`, `"lzvn"` | Apple's LZFSE and raw LZVN |
| `"lzh"` | The LHA, ARJ and Zoo methods, Zoo's LZW included |
| `"lzo1x"` | One LZO1X block |
| `"lzw"` | Unix `compress` (`.Z`) |
| `"lzx"` | Microsoft LZX as CAB stores it, not as WIM does |
| `"snappy"` | One raw Snappy block |
| `"zip_legacy"` | ZIP's Shrink, Reduce, Implode and DCL Implode |

`archivey.speedups` has the interface each one returns. A speedup gives
the same bytes and raises the same errors as a correct Python decoder of the same interface, so the
choice changes speed only. `"brotli"` also reports where a stream ends, which the `brotli` package
can't. When a speedup runs in a decoder child, archivey gives the child back when the reader closes
(for `context.speedup()`) or when the member stream closes (for `call.speedup()`). It does so too
when the reader's `open` or the handler's `decompressor()` raises. A reader that makes an `"lzw"` or
`"lzx"` decompressor for each member calls its `close()` when the member is done, so it does
not hold a decoder child per member until the reader closes. Closing twice is harmless,
so archivey's own close at the end does no harm. The Python decoder you keep for the
`None` case needs a `close()` too, one that does nothing.

Under `NATIVE_DECODERS`, the first `speedup()` call in a process may start a decoder
child, to learn what the package can run. Making a decoder or decoding a block then
takes a decoder child of its own. If none can start then, that call raises
`ResourceUnavailableError`, as archivey's own decoders do. The fallback happens at the
`speedup()` call only.

An `"lzw"` decompressor has its own interface, with a `flush()` that marks the end of
the input. A codec's decompressor signals the end with `end_input()` (see
`Decompressor`), so a codec that returns one wraps it:

```python
class LzwCodecDecompressor:
    def __init__(self, make):
        self._lzw = make()
        self._ended = False

    def decompress(self, data, max_length=-1):
        if not self._ended:
            return self._lzw.decompress(data, max_length)
        out = self._lzw.flush(max_length)
        if not out and self._lzw.truncation is not None:
            raise EOFError(self._lzw.truncation)
        return out

    def end_input(self):
        self._ended = True

    @property
    def eof(self):
        # A cut-short stream is not complete: the next call raises.
        return self._lzw.eof and self._lzw.truncation is None

    @property
    def needs_input(self):
        return self._lzw.needs_input and not self._ended

    @property
    def unused_data(self):
        return self._lzw.unused_data
```

When the stream was cut short, `flush()` returns the output decoded before the cut and
sets `truncation` to the reason. The wrapper then keeps `eof` false and raises
`EOFError` with that reason from the next call, which archivey reports as
`TruncatedError` after the output it already returned.

An `"lzx"` decompressor ends at its output size and has no `unused_data`: it decodes
a CAB folder inside a format reader, not a codec's stream.

## Replacing a built-in reader

A plugin can also read a format archivey already reads, in place of the built-in
reader, for the calls that ask for it. It is not registered. The caller names it in the
config of each call:

```python
from archivey import ArchiveyConfig, ContainerFormat, FormatPolicy, open_archive

MY_ZIP = ArchiveyConfig(formats=FormatPolicy(replace={ContainerFormat.ZIP: MyZipPlugin}))

with open_archive("a.zip", config=MY_ZIP) as reader:
    ...
```

The replacement is an indexed plugin whose `format` is the built-in one, here
`ArchiveFormat.ZIP`, and it declares no `extensions`, `magic` or `probe`: the file is
found by the built-in detection, which does not change. `reader.format` is the built-in
format and `format_info.provider` is `"archivey"`, or the package that reads the format:
`"archivey-package-formats"` for XAR and CAB, `"archivey-disk-images"` for ISO and SquashFS,
`"archivey-dmg"` for DMG, `"archivey-legacy-formats"` for LHA, ARJ and Zoo. ZIP, 7z, RAR,
ISO, SquashFS, XAR, CAB, LHA, ARJ, Zoo and DMG can be replaced. `FormatPolicy` checks the
plugin when it is built, so a plugin that does not fit fails there, before any open.

The replacement gets what any indexed plugin gets: a source that can seek, from the
start of the archive. archivey refuses, before `open()` runs, a multi-volume set and an
archive behind a prefix (a self-extracting stub or other leading bytes) with
`UnsupportedFeatureError`, a source that
cannot seek with `StreamNotSeekableError`, and a raw CD sector image detected as ISO,
since its bytes are not an ISO 9660 image (archivey's own reader strips the sectors as it
reads). The format's own config options, such as `RarOptions.decompressor`, reach the
plugin through `ReaderContext.options(RarOptions)`; honouring them is the plugin's job.
`password=` reaches a replacement that sets `supports_password` and asks for passwords
with `NeedsPassword`, as any plugin does, and `fallback_encoding` reaches it through
`ReaderContext.decode_name()`. A missing module in `requires` raises
`PackageNotInstalledError` naming the plugin, without falling back to the built-in reader.

### Choosing between two packages

`replace=` also takes the name of an [installed package](#a-package-archivey-finds-by-itself).
Use it when two packages read the same format and you want the one that isn't the default, or to
read a format of archivey's own with a package:

```python
DWARFS = ContainerFormat("dwarfs")
config = ArchiveyConfig(
    formats=FormatPolicy(replace={DWARFS: "archivey-extra-formats-experimental"})
)
```

On the command line it's `--reader dwarfs=archivey-extra-formats-experimental`.

The key is a `ContainerFormat`, not a plain string. Any archive format can be one, TAR included. For
an archive format, the package has to read the format in one pass exactly when the default reader
does: an indexed reader for TAR, or a one-pass reader for ZIP, is left out, and `list_providers()`
says so. The file is still found by the default reader's signatures and probe. So if you also set
`providers=`, list both the default package and the one you chose there, and if the chosen package
reads a variant with another signature, pass `format=` as well. If the package isn't installed, or
doesn't have the format, opening a file of that format raises `PackageNotInstalledError`, and never
falls back to the default reader.

For a type of compressed file, the key is a `StreamFormat`, and the package's codec decodes it:

```python
config = ArchiveyConfig(
    formats=FormatPolicy(replace={StreamFormat.GZIP: "archivey-extra-formats-experimental"})
)
```

On the command line that's `--reader gz=archivey-extra-formats-experimental`. The codec then decodes
the compression around the whole file, so a `.gz` file and the gzip of a `.tar.gz`. A compressed
member of an archive, such as a bzip2 member of a ZIP, is decoded as usual. What archivey reads from
the file's header or index itself, such as the name and time in a `.gz`, stays on the member; what
the chosen codec's `stored_metadata()` returns goes on top. If its `member_name()` returns `None`,
the default codec's is asked. If the package that has the type by default fails to load, the file is
read without its metadata. Here too the file is found as it is without `replace=`, so if you also
set `providers=`, list the package that has the type by default as well as the one you chose. In
salvage mode, only archivey's own codecs look for more data after damage, so a file read by a chosen
codec ends there.

`list_providers()` and `archivey --version -v` say which packages have a format they aren't the
default for.

## Adding a compression format

A compression format, such as one that a library outside archivey decodes, is one
`CodecHandler` subclass, registered with `register_codec()`. Its `decompressor(call)`
returns a new decoder for one stream, with the interface of the standard library's
`bz2.BZ2Decompressor`: `decompress(data, max_length)`, `eof`, `unused_data` and
`needs_input`. Decoders from `lz4.frame` and Python 3.14's `compression.zstd` have this
interface already, so `decompressor()` can return one as it is. Import the library once,
at the top of the module, not in `decompressor()`: archivey calls it for every stream,
and a failed import costs more than decoding a small one.

A format with no end mark, whose stream ends where its input does, gives its decoder an
`end_input()` method as well. archivey calls it once, when the input has ended and the
decoder asks for more (`needs_input`). It returns nothing, and raises (for example
`TruncatedError`) when the stream cannot end there. A decoder that held output back
until it knew the input ended returns it from the calls to `decompress(b"", max_length)`
that follow, which archivey makes until `eof` is set, so a long tail still comes in
bounded pieces. If one returns nothing, or asks for input, before `eof` is set,
archivey raises `TruncatedError`.

A whole codec for such a format, whose files are a signature and then every byte XORed with `0xAA`:

```python
from archivey import CorruptionError, StreamFormat, TruncatedError
from archivey.formats import CodecHandler, Magic, register_codec

SIGNATURE = b"XOR1"
TABLE = bytes(i ^ 0xAA for i in range(256))


class XorDecoder:
    def __init__(self):
        self.eof = False
        self.unused_data = b""  # no end mark, so nothing can follow the end
        self._signature = b""
        self._data = b""  # input that max_length left undecoded
        self._ended = False

    @property
    def needs_input(self):
        return not self._data and not self._ended

    def decompress(self, data, max_length=-1):
        missing = len(SIGNATURE) - len(self._signature)
        self._signature += data[:missing]
        if not SIGNATURE.startswith(self._signature):
            raise CorruptionError("no XOR1 signature")
        self._data += data[missing:]
        size = len(self._data) if max_length < 0 else max_length
        out, self._data = self._data[:size], self._data[size:]
        self.eof = self._ended and not self._data
        return out.translate(TABLE)

    def end_input(self):
        if self._signature != SIGNATURE:
            raise TruncatedError("the file ends inside its signature")
        self._ended = True
        self.eof = not self._data


class XorHandler(CodecHandler):
    stream_format = StreamFormat("xor1")
    magic = (Magic(0, SIGNATURE),)
    concatenated = False

    def decompressor(self, call):
        return XorDecoder()


register_codec(XorHandler)
```

A decoder may raise archivey's own errors, as this one does, and then needs no
`translate_exception`.

`open_archive()` decodes the first byte of a file, so a file with bad data at its start fails there.
One that your decoder refuses with `UnsupportedFeatureError` is still listed, with what
[its header says](#reporting-what-the-header-stores), and the error comes when it is read.

`call` is a `CodecCall`: what archivey knows about the data beyond its bytes:

- `size` and `properties`: what a format reader passed to `ReaderContext.decompress`.
  `size` is the most the data may decode to. Both are `None` for a file of the format.
- `limits`: the caller's `DecoderLimits`. When the data declares a working set (a window,
  a dictionary, a block size), call `call.check_decoder_memory(declared, what=...)`
  before allocating it: it notes the declaration in the reader's resource usage and
  raises `ResourceLimitError` past `limits.max_decoder_memory`. For a count worked out
  from header values, say which with `counted_from=` ("twice the size the header
  declares"). A call your own tests build notes nowhere. archivey applies the ratio
  limits itself.
- `probe_bound`: set while detection decodes the start of the data, as the most output
  it reads. A decoder that would reserve much more than that may raise
  `ResourceLimitError`, which detection reads as "can't tell".
- `restart`: the block a seek starts the decoder at, for a codec with
  `restart_points` (see [Seeking to a block](#seeking-to-a-block)). `None` at the start
  of a stream.
- `method_id` and `method_flags`: for a ZIP member, its method number and its
  general-purpose flags, for a codec whose settings are in them. `None` and `0`
  everywhere else.

A format that wraps xz streams in a framing of its own, as Apple's pbzx does, gets
archivey's xz decoder from `call.core_decompressor(StreamFormat.XZ)`, one decoder per
xz stream. It refuses a dictionary over `limits.max_decoder_memory` before allocating
it, refuses a block that runs a filter the caller's `FormatPolicy` excludes, runs in a
decoder child when the caller's process isolation asks for one, and raises archivey's own
exceptions, so `translate_exception` need not know liblzma. Bytes fed
after the end of its stream are in its `unused_data`. It gives back its decoder child
when its xz stream ends, and archivey gives back one it still holds when the stream
closes. No other stream format is served yet.

```python
import lzham  # a stand-in for the library that decodes the format

from archivey import CorruptionError, StreamFormat
from archivey.formats import CodecHandler, Magic, register_codec


LZHAM = StreamFormat("lzham")  # the file extension, without the dot


class LzhamHandler(CodecHandler):
    stream_format = LZHAM
    magic = (Magic(0, b"LZH0"),)
    requires = ("lzham",)
    install_hint = "pip install lzham"

    def decompressor(self, call):
        return lzham.Decompressor()

    def translate_exception(self, exc):
        if isinstance(exc, lzham.Error):
            return CorruptionError(f"bad LZHAM stream: {exc}")
        return None


register_codec(LzhamHandler)
```

After the call, archivey reads the format everywhere it reads its own compressors:

- a single compressed file, `ArchiveFormat(ContainerFormat.RAW_STREAM,
  LZHAM)`, from `.lzham` and from its magic;
- a TAR inside it (`.tar.lzham`), found by the TAR header in the decoded bytes too;
- each [format read in one pass](#inside-a-compression-stream) inside it, whether that
  format is registered before the codec or after it;
- `open_stream()`, and `ReaderContext.decompress(data, LZHAM)` in a format
  reader;
- `detect_format`, `format_availability`, the format lists and `format="lzham"`.

archivey reads the decoder's output under the caller's decoder limits and the
decompression-ratio guard, and a backward seek decodes again from the start, or from a
block for a codec with `restart_points`. The end of
the data follows the rules of archivey's own codecs:

- Input that ends inside a stream raises `TruncatedError`, and so does an empty file.
- After a stream's end, zeros are padding.
- When `concatenated` is true (the default), bytes that start with a `magic` at offset 0
  begin a further stream, and its output follows the first's, as for `cat a.gz b.gz`. A
  codec with no magic at offset 0 reads one stream. A format whose further streams start
  with other magics too lists them all in `further_stream_magic`: LZ4 gives its frame
  magic, its legacy magic and the 16 skippable-frame magics, and its decoder reads a
  skippable frame as a stream with no output. Bytes one byte off any of them raise
  `CorruptionError`, since they look like a damaged stream.
- Any other byte after the end ends the data. A file of the format reports it as
  `ARCHIVE_TRAILING_DATA`.

`eof` must become true only once the decoder has returned all its output: while a
`max_length` holds output back, it stays false, as in the standard library's
decoders. A decoder that checks every byte against a checksum the format requires sets
`checks_content`, which a stream's verification level reads. One that also checks each
block before it returns any of it sets `checks_before_output` too: what it returned before some
later damage is then verified too. A format whose check is
optional per frame, as LZ4's content checksum is, sets `frame_check` instead: a
`FrameCheck(head, judge)`, where `judge` gets each frame's first `head` bytes and answers
`True` (the frame carries a check its decoder verifies), `False` (it carries none) or
`None` (the frame holds no content). A frame shorter than `head` is not judged,
except one whose output fills a whole read before its end, which is judged on bytes past
its end; a short frame with content counts as unchecked either way. A read reaches
`Verification.CHECKSUM` only when every frame it read was checked. A failed checksum over
a whole stream, rather than one
block, is a `StreamChecksumError` from `translate_exception`: archivey keeps it when it
would otherwise ignore damage after the end of an archive's data, because the bytes it
covers were already handed out. The decoder's own errors go
through `translate_exception`; an `EOFError` that it leaves untranslated becomes
`TruncatedError`. Detection decodes the start of a stream your magic or probe matched,
to look for a TAR or a sequential format inside it. If your decoder raises an exception
there that `translate_exception` does not map, detection takes it as "no archive inside"
and logs it on `archivey.detection`: a warning the first time, as for a probe that
raises. The open then raises the exception unchanged.

`extension_aliases` adds other file extensions, and `probe` recognises a format that
has no exact signature, as a format reader's `probe` does. A missing module in
`requires` makes each format the codec is part of report `FormatSupport.NONE`, and the
`probe` of an installed package's codec does not run.
Registration refuses a `stream_format` that is not a `StreamFormat`, a name that a
built-in format or another plugin uses (another case, or `-` for `_`, does not make it free), and
an extension that is already claimed, `.tar.<value>` included.

A decoder that meets bad data may first return every good byte before the damage and
raise only on a later call. Set `holds_back_errors` on the handler when it does: on a
source that can seek, archivey otherwise decodes that part again to find those bytes
before it raises (unless `recover_partial_data` is `OFF` for a stream).

### A native decoder library

A codec whose decoder is a native library names its decoder object in `native`, as
`"module:Name"`, and builds it with `call.native(...)`. archivey builds it in this
process, or in a decoder child process when the caller's `process_isolation` asks for
one; `native_isolation = "known_crashes"` asks for a child under the default setting
too, for a library with a history of memory-safety bugs. The exception types listed in
`native_errors` (a tuple of class names) reach `translate_exception` as one
`NativeError(type_name, message)`, wherever the object ran. `register_codec` refuses a
handler whose `native_errors` is not such a tuple, whose `native_isolation` is not one
of its two values, or whose `metadata_head` is not a whole number of bytes. In a child,
what the decoder prints is dropped: the child's standard output is not the pipe archivey
reads its answers from. For a library that is not one decoder object, name a small
class in a module of your package that imports only that library.

A library that only speeds up a decoder you also have in Python goes in `speedups`, not
`requires`: without it the format stays readable and `format_availability` lists it in
`faster_with`. `call.native(optional=True)` then returns `None` when none of the
`speedups` is installed and allowed by the caller's library policy, or when the object
must run in a decoder child and none can start, so the handler uses its Python decoder.
Otherwise it builds the object with `libraries=`, the ones it may use, in the order the
handler lists them. archivey finds them without importing them, so one may still fail to
import (a broken build): the class imports each inside `try: ... except Exception` and
skips the ones that fail, or that lack what it needs. Give it a `libraries_used()`
method that returns the ones it imported and uses: archivey lists those in
`backends_used`, and `call.native(optional=True)` returns `None` when it uses none (a
library can import and still be unusable, such as a build without the algorithm).
archivey asks once, right after building the object, so the answer must not change
afterwards. Without the method, every library passed is listed. A `libraries_failed()` method may
also return a dict of each one that failed to import, to why: archivey warns about each
once, in your caller's process (a decoder child's own log is not kept), and stops
passing it for the rest of the process to objects that run where it failed. A library
that failed in a decoder child is still passed to objects in the caller's process, and
the other way round, so each place warns once:

```python
class FastHandler(CodecHandler):
    native = "mypackage.fast_worker:FastBlocks"
    speedups = ("fastlib", "otherlib")  # either one decodes blocks faster

    def decompressor(self, call):
        fast = call.native(optional=True)  # FastBlocks(libraries=...) or None
        return MyDecoder(fast.decode_block if fast else decode_block_python)


# mypackage/fast_worker.py
import importlib


class FastBlocks:
    def __init__(self, libraries):
        self.decode_block = None
        self.used = []
        self.failed = {}
        for name in libraries:
            try:
                module = importlib.import_module(name)
            except Exception as exc:  # found but broken: skip it, say why
                self.failed[name] = repr(exc)
                continue
            decode_block = getattr(module, "decode_block", None)
            if not callable(decode_block):
                continue  # a build without the block decoder
            self.decode_block = decode_block
            self.used.append(name)
            break

    def libraries_used(self):
        return self.used

    def libraries_failed(self):
        return self.failed
```

### A format with no signature

A format whose files start with no fixed bytes has no `magic`; its `probe` tells its
data apart instead, as `FormatHandler.probe` does for a container. A probe gets the
bytes detection already holds and nothing more. A probe that must read further, or try
its decoder, opts in with a keyword-only parameter named `context`, and gets a
`ProbeContext` there; a probe without a parameter of that name is called with the bytes
alone, whatever else it accepts:

```python
def probe(prefix: bytes, *, context: ProbeContext) -> DetectionConfidence:
    if not prefix.startswith(b"\x0b"):
        return DetectionConfidence.REJECTED
    if not context.decodes():  # the decoder takes the bytes handed over
        return DetectionConfidence.REJECTED
    return DetectionConfidence.GUESS
```

- `context.source_length` is the source's length, or `None` when detection does not
  know it cheaply. Do not reject because it is unknown.
- `context.read_at(offset, length)` reads further, and returns `None` when the detection
  budget does not reach that far: keep the answer you have then. On a pipe it waits for
  the bytes; `context.read_available(offset, length)` waits for the first byte, then
  returns those that have arrived and whether the source ended, so a writer that holds
  the pipe open does not stall it.
- `context.decodes()` runs your own `decompressor()` over the bytes handed over, under the caller's
  limits and process isolation; with the whole source in hand, a stream that has not ended by its
  last byte does not decode. `context.decodes(end)` decodes the source's first `end` bytes, which
  the stream may run past, and returns `None` when the detection budget, the 1 MiB probe reach or
  the source does not reach them; to decode a short source to its end, cap `end` at
  `context.source_length`. A decoder over `max_decoder_memory` raises `ResourceLimitError`: let it
  propagate, and detection records that it could not tell.

Answer `PROBABLE` for a match, or `GUESS` for a weak one, which detection raises to
`PROBABLE` when the file's name agrees.

### Reading the input again

A library that fails the same way on damage and on bytes after the end of its stream
(the `brotli` package does) cannot tell its caller where the stream ended. Its decoder can find out
by decoding part of the input a second time: `call.reopen_input()` returns a new,
independent, seekable reader of the decoder's input. Its offset 0 is the first byte fed
to this decoder (also for one built at a restart point), and it reads to the end of the
data, past the stream's end too, without moving the decode. It is valid only during the
active decode: read it inside a call archivey makes to the decoder. It is `None` when the
data cannot be read twice, such as a pipe: there, report the failure.

### Reporting what the header stores

Some single-file formats store facts about the file they compressed: its name, its
modification time, its permission bits or its decoded size. A codec reports them by
setting `metadata_head` to the number of leading bytes it needs, and by returning a
`StoredMetadata` from `stored_metadata(head)`. archivey calls it when it lists a file
of the format, with the file's first `metadata_head` bytes (fewer for a shorter file):

```python
class MyHandler(CodecHandler):
    metadata_head = 64

    def stored_metadata(self, head: bytes) -> StoredMetadata | None:
        if not head.startswith(MY_MAGIC):
            return None
        return StoredMetadata(
            name=stored_name_bytes,
            name_key="myformat.original_filename",
            modified=stored_time,
            mode=stored_mode & 0o7777,
        )
```

archivey puts each field that is not `None` on the member. The member's `name` stays
the one [every single file gets](opening.md#single-compressed-files), from the source's own name, so
a stored name cannot place the file elsewhere. The stored name goes to `raw_name` and, decoded with
`name_encoding` (UTF-8 by default, other bytes kept as surrogates), to
`extra[name_key]`. Set `size` only when your decoder raises unless the data decodes to
exactly that size. `extra` holds more values under the format's own keys. List each key the
record can set, `name_key` included, in the handler's `extra_keys`, as a format reader does
(`ExtraKey` constants, as [above](#what-archivey-checks)).

A damaged header adds nothing: raise an `ArchiveyError`, or an error your
`translate_exception` maps, and the read raises for the damage. A stored name that
`name_encoding` cannot decode, even with surrogates, drops the whole record too. Any other exception
propagates, as a bug in the hook. A record checks its own fields when you make it: an
unknown encoding, a negative size, a mode with more than permission bits, a `name` without a
`name_key`, or a `name_key` that is also in `extra` raises `ValueError`.

### Naming the file inside

archivey names the file inside by removing the format's extension: `notes.txt.xor1` holds
`notes.txt`. For a format that names its files in another way, return the name from
`member_name(source_name, head)`. MS-DOS installers replaced the last letter of the extension with
`_`, and stored the letter in the header:

```python
class DosHandler(CodecHandler):
    metadata_head = 10

    def member_name(self, source_name: str | None, head: bytes) -> str | None:
        if source_name is None or not source_name.endswith("_") or len(head) < 10:
            return None
        return source_name[:-1] + chr(head[9])
```

`source_name` is the compressed file's name without its directory, or `None` for a source with no
name. `head` has the file's first `metadata_head` bytes. Return `None` for archivey's own rule.

The result has to be a file name alone, and one that can be extracted under every policy. A name
with `/`, `\`, one of `:<>"|?*` or a control character in it, of nothing but dots and spaces, over
255 bytes, or that Windows reserves (`CON`) isn't used, and archivey's own rule names the member: a
crafted header can lead to such a name, and the file still has to open. An exception works as it
does in `stored_metadata()`.

### Seeking to a block

Some formats store a stream as blocks that each decode on their own, as bzip2 and lzop
do. A seek in such a stream can start at the block it lands in, instead of decoding
everything before it. To get that, set `restart_points = True` on the handler and give
the decoder a `block_starts()` method (the `RestartableDecompressor` protocol):

- After each call that decodes, archivey calls `block_starts()`. It returns the blocks the decoder
  began since the last call, as `BlockStart(input_offset, output_offset, state)`. A decoder whose
  block state depends on data after the block may hold the block and report it in a later call, once
  the state is known. The offsets count from the decoder's own first input byte and first output
  byte. They are non-negative `int`s, and `input_offset` is within the input fed so far. Blocks come
  in order: each starts further in the input than the one before, and not earlier in the output. A
  block may be reported before its output, but not past the output its stream ends with. archivey
  holds at most 64 blocks that output has not reached yet; a block reported while 64 are held is not
  kept on that pass. Past 262,144 blocks, or 16 MiB of states, archivey keeps a spaced subset and
  reports `SEEK_TABLE_THINNED`. `state` is what a decoder needs to start at the block that the
  block's bytes do not hold, such as a block size from the file's header, or `None`. It is `None`, a
  `bool`, `int`, `float`, `str` or `bytes`, or a tuple of those, taking at most 256 bytes of memory,
  charged at least as CPython spends it: a `bytes` of up to 223, an ASCII `str` of up to 207 or
  another `str` of up to 44 characters, or a tuple of a few numbers. It holds no NaN `float`, since
  a NaN is not equal to itself. archivey refuses any other report with `PluginError`.
- When the caller asked for seeking, or an archive reads its members out of order,
  archivey keeps those blocks. A seek backward builds
  a new decoder with `call.restart` set to the block, its offsets counted from the start
  of the data, and feeds it the input from the block's first byte. `decompressor()`
  builds it there. A seek starts at the nearest block archivey kept at or before its
  target: a seek into the first block starts from the stream's start, with no
  `restart`.
- A decoder built at a block must give the same bytes as a decode from the start, and
  every decode must report an equal `BlockStart` for a block. Of two blocks at one
  output offset (a block with no output, then the next), archivey keeps the later. A
  block with no output may also be left out. A decode that reports another input
  offset or state for a block archivey kept raises `CorruptionError`.

```python
class BlockHandler(CodecHandler):
    stream_format = BlockStream.BLK
    magic = (Magic(0, b"BLK1"),)
    restart_points = True

    def decompressor(self, call):
        # From the file's start, or from the block a seek chose: its state is
        # whatever block_starts() reported for it.
        return BlockDecoder(start=call.restart)
```

A decoder that does not match the handler's setting, one with no `block_starts()` for a
handler with `restart_points` or the other way round, raises `PluginError`. While
detection probes the data (`call.probe_bound` is set), `decompressor()` may return a plain
decoder: detection never seeks.

A decoder reports only the blocks it passes. Two hooks give seek points before a decode
gets there:

- `further_stream_restarts(head)`: for a `concatenated` codec, whether a decode can start
  at a further stream, given its first bytes (at least the magic). archivey then keeps
  that stream's start as a seek point, and a seek there builds a decoder with no
  `restart`. Answer `False` for a stream that has no output, such as an LZ4 skippable
  frame, and for one whose first block the decoder reports itself.
- `seek_index(source)`: for a format whose headers say where each block is, such as bzip3's
  block headers, a generator that reads the compressed data without decoding it, yields a
  `BlockStart` for each block as it reads the header, and returns the decoded size when the
  headers prove it, else `None`. `source` is at the start of the data, and the offsets count
  from there. archivey calls it
  at most once for a stream, only when the caller asked for seeking and a seek needs it, so that a
  seek forward starts at the block it lands in. It takes the blocks one at a time and keeps a spaced
  subset when there are very many, so yield each block rather than build a list: a crafted file of
  millions of tiny blocks then costs no more memory than an honest one. Of blocks at one output
  offset (an empty block), archivey keeps the last. Read only headers, and stop at the first one
  that looks wrong: the blocks before it stand, and the decode raises when it gets there. archivey
  checks the blocks as it checks those a decoder reports and refuses a bad one with
  `PluginError`, as it does a result that is not an iterator and a returned size that is not
  a non-negative `int`. A decode that then reports another input offset or state for an indexed
  block raises `CorruptionError`. An `ArchiveyError`, or an error `translate_exception` maps, raised
  from the walk drops the whole index and reports `SEEK_INDEX_DEGRADED`, and so does a block at or
  past the end of the data; any other error propagates.

```python
    def seek_index(self, source):
        out = 0
        for at, size in walk_block_headers(source):  # your header walk
            yield BlockStart(at, out, None)
            out += size
        return out
```

## Testing a reader

A reader meets files nobody made on purpose: downloads that stopped half-way, damaged copies, and
sources that return a few bytes at a time. `archivey.testing` tries a reader on those. Give it a
small archive and what is in it:

```python
import pytest

from archivey.testing import (
    SAMPLE_CHECKS,
    FormatSample,
    check_extraction_stays_inside,
    check_not_detected,
)

FILES = {"a.txt": b"hello", "docs/b.bin": bytes(1000)}


@pytest.mark.parametrize("check", SAMPLE_CHECKS.values(), ids=list(SAMPLE_CHECKS))
def test_sample(check):
    check(FormatSample(build_toya(FILES), "toya", FILES))


def test_other_files_are_not_toya():
    check_not_detected("toya")


def test_extraction_stays_inside():
    check_extraction_stays_inside(lambda name: build_toya({name: b"x"}), "toya")
```

For a [compression format](#adding-a-compression-format), the file's one member is called `data`,
since the sample has no file name: `FormatSample(build_xor(b"hello"), "xor1", {"data": b"hello"})`.
A format with no size, checksum or end mark can't tell that a file was cut. Pass
`cut_noticed=False` for it, and `cut_short` accepts the first part of a file.

`build_toya` here is your own function that writes an archive. `FILES` has the regular files only,
in the order the reader lists them: leave out directories and links, hard links included. A check
raises `AssertionError` with what went wrong, so it works without pytest too. An error your reader
raises on the undamaged sample can also come out as it is. `check_sample()` runs all of
`SAMPLE_CHECKS`:

| Check | What it holds the reader to |
| --- | --- |
| `reads` | The files and their bytes, listed twice and read in either order and in one pass |
| `detection` | The bytes alone say what the format is, by `magic` or by `probe` (`detected=False` for a format that only its extension gives away, also when its bytes are detected as another format) |
| `short_reads` | The same result from a source that returns 1 or 7 bytes a read |
| `pipe` | The same result from a source that can't seek, or `StreamNotSeekableError` at the open |
| `cut_short` | A copy that ends early raises archivey's errors only, never wrong bytes for a file |
| `damaged` | A copy with a changed byte raises archivey's errors only |
| `limits` | The caller's `ListingLimits` stop the reader |
| `early_close` | Closing the archive half-way through a file works, and leaves the caller's source open |

`check_not_detected()` shows files that are no archive to the format's probe, and
`check_extraction_stays_inside()` extracts files with names like `../outside`. The second one
changes the working directory of the process, so do not run it while other threads of the same
process run tests.

None of this says that the reader understands the format. For that, test it on archives from the
format's own tools too. In a test of your own, `open_archive()` takes a path or a binary file
object, not `bytes`: put a damaged copy you hold in memory in an `io.BytesIO`.
[Opening an archive](opening.md) has the rest.

If the tests read through the [installed package](#a-package-archivey-finds-by-itself), install it
with `pip install -e .`. Python must not find another copy of the package first, such as `src/` on
`sys.path` beside an ordinary install: archivey runs only the installed files, so it refuses the
plugin, and the error names the copy it found. It also refuses an editable install that adds an
import hook, since that doesn't say which files are the package's own. Hatchling adds a directory
instead, and so does setuptools for a `src/` layout, but not for a package at the top of the
project.

## Registration and trust

There are two ways to add a format. A program calls `register_format()` or `register_codec()`
itself. Or it installs a package that says which formats it adds, and archivey finds the package
([below](#a-package-archivey-finds-by-itself)).

A plugin's code runs in your process like any other import. archivey's limits cover what
the plugin hands over: listing limits, member names, extraction limits, and the size and
checksum checks on member data. They cannot cover the plugin's own parser, which could use
unbounded memory or crash on a crafted file; [Reading untrusted bytes](#reading-untrusted-bytes)
lists what a plugin's author can do about that. A program that reads untrusted archives
can choose whose code runs in a call with
`ArchiveyConfig(formats=FormatPolicy(providers={"archivey", "archivey-ace"}))`, or keep every plugin
out with `providers={"archivey"}`, as `FormatPolicy.COMMON` does. A format whose provider is not
listed is not detected either, so its code does not run. The rule holds inside an archive too: a
`ReaderContext.decompress` or `ForwardStream.decompress` call that asks for such a codec raises
`UnsupportedFeatureError`, and so does a `ReaderContext.open_nested` call for such a format. A
[replacement](#replacing-a-built-in-reader) class runs whatever `providers=` says, and only in a
call whose config names it in `replace=`. A package that `replace=` names has to be listed in
`providers=`, or the policy is refused.

Both calls refuse a name, an extension or a signature (the same bytes at the same offset) that
another format or codec has, with `ArchiveyUsageError`.

Give your package's name when you register, so that a program can list it:

```python
register_format(AceHandler, provider="archivey-ace")
```

A handler registered without `provider=` opens files under the default policy only: every value of
`providers=` leaves it out. `only=` and `exclude=` choose which formats open, not whose code runs:
the magic, extensions and probe of a plugin format they refuse still count in detection, and the
open then refuses the file.

### A package archivey finds by itself

An installed package adds a format with no call in the program when it has an entry point and a
manifest. A whole package for the [TOYA reader](#a-complete-example) is four files:

```text
archivey-toya/
  pyproject.toml
  src/archivey_toya/
    __init__.py               (empty)
    archivey-manifest.toml
    reader.py                 (the example, without its register_format() call)
```

The entry point is in `pyproject.toml`, in the `archivey.plugins` group, and names the top-level
package:

```toml
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "archivey-toya"
version = "1.0"
dependencies = ["archivey>=0.7.0"]

[project.entry-points."archivey.plugins"]
toya = "archivey_toya"

[tool.hatch.build.targets.wheel]
packages = ["src/archivey_toya"]
```

archivey 0.7.0 is the first version that finds packages. Give no upper bound and no exact pin: the
manifest's `api` says which versions the package works with, and archivey checks it.

The manifest, `archivey-manifest.toml`, says how to recognise the format and where its handler is.
It has to be inside the wheel, beside `__init__.py`. Hatchling puts it there; other build tools may
need to be told to include a file that is not Python.

```toml
api = "1.0"

[[format]]
name = "toya"
extensions = [".toya"]
signatures = [{ offset = 0, hex = "544f59415243310a" }]
handler = "archivey_toya.reader:ToyHandler"
encoding = true
```

`api` is the version of this interface the package needs, as a string. archivey's own is
`archivey.formats.API_VERSION`, a tuple: `(1, 0)` is `"1.0"`. archivey accepts a package that asks
for the same major version and a minor version no higher than its own. A change that breaks plugins
raises the major version, so a package that works keeps working until then.

Ask for the lowest version that has what you use. `"1.0"` is archivey 0.7.0. `"1.1"` is
archivey 0.8.0, and is for a package that uses one of these: a `refines` check's `inflate`,
`ReaderContext.inflate()`, `ReaderSource.file_offset()`, `first_nonzero(archive_end=)`,
`ForwardStream.take_watched()`, `CodecHandler.checks_before_output`, or, imported from
`archivey.formats`, a diagnostic's context class or `raw_name_to_base64`. `"1.2"` is also archivey
0.8.0, and is for a package that uses `ReadStream`, `WrapperStream`, `decoder_stream()`,
`read_at_stream()`, `prefixed_stream()` or `resolve_seek()`. `"1.3"` is archivey 0.9.0, and is for a
package that says `experimental`, that uses `ReaderContext.set_filetime()` or
`CodecHandler.member_name()`, or that needs a file with an unsupported method to be listed.

Write `experimental = true` below the `api` line if your package is a trial, such as a new reader
for a format that a stable package already has. It then takes no format from another package:
where both are installed, the other one reads the file, unless the call [asks for
yours](#choosing-between-two-packages). Without that line, the package whose name comes first in
the alphabet is the default for a format that two packages have.

The other keys of a format are optional:

| Key | Type | The handler's attribute |
| --- | --- | --- |
| `extensions` | list of strings | `extensions` |
| `signatures` | list of `{ offset, hex }` | `magic` |
| `probe` | string, a path like `handler` | `probe` |
| `sequential` | boolean | No attribute. Has to be `true` for a `SequentialFormatHandler` |
| `password` | boolean | `supports_password` |
| `encoding` | boolean | `uses_encoding` |
| `requires` | list of strings | `requires` |
| `install_hint` | string | `install_hint` |
| `non_seekable_reason` | string | `non_seekable_reason` |
| `refines` | list of `{ format, check }` | No attribute |
| `salvage` | boolean | No attribute. For archivey's own packages only: the reader searches past damage |

`refines` is for a narrower format, whose files another format of your package would also match: a
`.acepkg` that is a `.ace` archive with a certain first member. `format` names the wider one, which
has to come before it in the same manifest, and `check` is the path of a function
`(peek, name) -> bool`. `peek(end)` returns the first `end` bytes of the file, or fewer if it is
short or can't seek, and `name` is the file's name or `None`. If both formats are `sequential`,
the check also runs inside a compressed file (`.ace.gz`), where `peek` returns at most the first 512
decompressed bytes. A check that has to decode deflate data takes a third, keyword-only parameter
named `inflate`, which works as `ReaderContext.inflate()` does. The manifest has to say
`api = "1.1"` for that. The check runs every time the wider format's signature matches, so keep
what it reads small.

archivey goes by the manifest. The handler needs only `format`, and may leave the attributes in the
table above at their defaults. If it does set one, the manifest has to say it too: archivey refuses
to open the file otherwise, and the error names the key. `extra_keys` has no manifest key: set it on
the handler only. A key archivey doesn't know is an error, so a typo doesn't go unnoticed. Don't
call `register_format()` for the same format too: it is taken by then.

A [codec](#adding-a-compression-format), a type of compressed file, goes in a `[[codec]]` table, and
a manifest may have both kinds:

```toml
[[codec]]
name = "toz"
extensions = [".tz1"]
signatures = [{ offset = 0, hex = "544f5a01" }]
handler = "archivey_toya.codec:TozHandler"
speedups = ["fast_toz"]
```

`name` is the handler's `stream_format`. The other keys are `extensions` (the handler's
`extension_aliases`; `.toz` needs no line), `signatures`, `probe`, `requires`, `speedups` and
`install_hint`, with the meaning they have on the handler and in the table above. Everything else
(`concatenated`, `metadata_head`, `holds_back_errors`, `extra_keys` and so on) goes on the handler
only. Don't call `register_codec()` for it.

If the codec's `native` names a module of your own package, that module has to import only the
library it decodes with. A decoder process runs that one file, without the rest of your package.

The third table, `[[method]]`, is for archivey's own packages: a compression method that only
archives use, such as ZIP's Shrink. archivey refuses it from any other package.

**If your format isn't found,** ask `archivey.formats.list_providers()`, or run
`archivey --version -v`. Both list the packages found, with what was refused and why: a manifest
missing from the wheel, a key with the wrong type, a signature another format has, an extension with
a `/` or `\` in it. They also list what the package keeps but can't use, such as a signature that
ends past the first 32,774 bytes, which is all detection reads for one by default. A package that
isn't listed at all has no entry point, or isn't installed in this environment.

archivey reads the file when it first needs its list of formats, and runs none of the package's code
then. The reader's module is imported when a file of its format is opened, and the probe's when a
file has to be identified by it, and neither in a call whose `providers=` leaves the package out.
The name to list there is the package's own.

A plugin adds formats and takes nothing over. A format whose name another format has is kept for the
calls that [name the package](#choosing-between-two-packages). One whose signature another format
has is refused, and an extension another format has is dropped. The same holds for a format that
archivey knows and a package of its own reads, even where that package isn't installed.
When two installed packages contain the same top-level package,
neither one's code runs.

To load only the packages your program names, set `ARCHIVEY_PLUGIN_AUTOLOAD=0` in the environment or
call `archivey.formats.disable_autoload()` before anything else, then
`archivey.formats.load_provider("archivey-ace")` for each one.

## What is not supported yet

- A format with an index inside an outer compressor. Only a format read in one pass can
  be.
- Self-extracting archives and multi-volume sets.
- New diagnostic codes. A plugin reports with archivey's existing codes.
- Writing archives.
