# Single-file compressors

Current maintainer truth for the backend that reads a bare compressed stream: `.gz`,
`.zz`, `.bz2`, `.xz`, `.lz`, `.lzma`, `.zst`, `.lz4`, `.br` and `.Z`. None of them is an
archive. Each is one compressed byte stream with, at most, a name and a time in its
header, and archivey presents it as an archive with exactly one member. This page keeps
what the ten codecs share: the one-member reader, the codec layer they all plug into, the
decode engine and its seek table, the truncation contract, and detection. Each codec's own
behaviour is on its page, linked from §2. Registers keep the status; this page states the
behaviour and links the row.

| Codec page | Covers |
| --- | --- |
| [`gzip.md`](gzip.md) | gzip, zlib, and raw DEFLATE as the ZIP and 7z coder; the `rapidgzip` accelerator and its child process |
| [`bzip2.md`](bzip2.md) | bzip2, and the bzip2 decoder of `rapidgzip`, in a child process |
| [`xz.md`](xz.md) | xz, lzip and LZMA Alone: the LZMA family, with archivey's own seekable xz and lzip decoders |
| [`zstd-lz4.md`](zstd-lz4.md) | zstd and LZ4: frame formats read through their libraries; zstd seeks from frame starts and the seekable format's table |
| [`brotli.md`](brotli.md) | Brotli: no magic, found by a content probe |
| [`unix-compress.md`](unix-compress.md) | Unix `compress` (`.Z`): archivey's own LZW decoder |

A compressed TAR (`.tar.gz` and the rest) runs its outer stream through the same codec
layer; what differs is on [`tar.md`](tar.md) §2.3.

## At a glance

| | |
| --- | --- |
| Read | Yes, ten codecs, one reader (`SingleFileReader`). Each is `ContainerFormat.RAW_STREAM` plus a `StreamFormat` (`ArchiveFormat.GZ`, …) |
| Write | gzip, bzip2, xz and zstd with `archivey.writing.create_stream()`, experimental ([`topics/writing.md`](../topics/writing.md)). The others: **not shipped** |
| Source | Any. Random access needs a seekable source; a pipe needs `open_pipe()` and gives one forward pass. `start_offset` is refused |
| Listing cost | `INDEXED`. The one member is built at open without decoding; the few fields that need the source come from its header or its end (§2.2) |
| Access cost | `DIRECT` — one member, nothing solid in front of it |
| Stream capability | `SEEKABLE` on a seekable source, `FORWARD_ONLY` on a pipe. What a backward seek costs depends on the codec (§2.3) |
| Core dependencies | The standard library reads gzip, zlib, bzip2, xz, lzip, LZMA Alone. zstd uses `compression.zstd` on Python 3.14+ and `backports.zstd` from `[recommended]` below it. LZ4 (`lz4`), Brotli (`brotli`; archivey-speedups first when installed) and `.Z` are `[recommended]`, and need the package below |
| Packages | Core recognises every file on this page, and names the package to install when it is missing. LZ4, mozlz4, Brotli, lzop, bzip3 and Snappy are read by `archivey-compressors`, `.Z` by `archivey-legacy-formats` and pbzx by `archivey-package-formats`, all in `[recommended]` ([`plugin-packages.md`](../topics/plugin-packages.md)) |
| Optional | `[seekable]`: `rapidgzip`, a seek index for gzip, zlib, raw DEFLATE and bzip2 |
| Refuses | `start_offset` · random access on a non-seekable source · a second open of the member of a non-seekable source (`StreamNotSeekableError`) · writing |
| Contract | [Guarantees](#guarantees) below, with the rows on [`bzip3.md`](bzip3.md#guarantees) and [`uu-base64.md`](uu-base64.md#guarantees) |
| Accepts and ignores | `password=` (`PASSWORD_ARGUMENT_UNUSED`) |

**Five things a reader might expect and will not find.** `member.size` is `None` for most
codecs: only xz and lzip (from their index, on a seekable source) and an LZMA Alone header
that declares it give one, although zstd and LZ4 frames can carry a content size too
(§2.2). `member.hashes` is empty for every codec but lzip; gzip's trailer CRC-32 is left
out on purpose ([`gzip.md`](gzip.md) §6). Bytes after the last stream are neither an error
nor ignored: the payload reads in full and the bytes are reported as
`ARCHIVE_TRAILING_DATA`, although `xz` and `zstd` refuse such a file (§2.3, §3). A
backward seek decodes again from the start of the stream unless the codec has resume
points in front of the target. Most formats record none; on declared seek demand, or on
restart points (which the codec stream of a compressed TAR opened for random access asks
for, [`tar.md`](tar.md) §2.3), gzip, zlib and raw DEFLATE get a zlib snapshot about
every MiB a read passes (§2.3). And the gzip header's stored
filename is reported, never used: the member's name comes from the name of the file
archivey was given (§2.2).

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The section covers every format opened as one compressed or encoded file: gzip,
zlib, bzip2, xz, lzip, LZMA Alone, zstd, LZ4, Brotli, `.Z`, lzop, mozlz4, bzip3, Snappy,
pbzx, uuencode and base64. The contract is these rows and the exact rules a row links to
by name: [Member name rules](#member-name-rules), [Compression
rules](#compression-rules), [Size rules](#size-rules), [Rules for bytes after the
data](#rules-for-bytes-after-the-data), [Segment rules](#segment-rules), [Snappy
rules](#snappy-rules) and [pbzx rules](#pbzx-rules). bzip3 has rows of its own on [its
page](bzip3.md#guarantees), and so have [uuencode and base64](uu-base64.md#guarantees).
A link to a section for its reasoning does not make that section binding, so the rest of
this page describes how the reader behaves today and may change. Rows also promised in
the public docs (`docs/formats.md`, Single-file compressors) change only together with
that page. Behaviour shared with other readers and streams (the reader API, detection,
seeking and its costs, when a cut or damaged stream raises, digests checked while
reading, decoder memory, where native decoders run, a missing package) is not repeated
here.

**The one member**

| Guarantee | Why |
| --- | --- |
| The source lists as exactly one member, a `FILE`, with `INDEXED` listing and `DIRECT` access. Salvage mode is the exception: it can list more parts of a damaged stream, and its listing has to decode, by [Segment rules](#segment-rules) | Callers handle a `.gz` and a `.zip` with the same code, and learn from the receipt that listing costs nothing here (DR-10) |
| The member's name comes from the source's filename, or from a plugin codec's `member_name()`, which must return one plain file name. A built-in codec never takes it from a name stored in the stream. [Member name rules](#member-name-rules) has every case | The source's filename is the name the caller chose, it exists for every codec, and it is not bytes an attacker picked (§6). Some plugin formats do not add an extension, so that rule cannot undo their names: `SETUP.EX_` holds `SETUP.EXE`, and the `E` is in the header (maintainer ruling 2027-01-01). So part of a plugin's name can come from a crafted file, and archivey keeps it only when it cannot place the file elsewhere and every extraction policy writes it (rule 5) |
| `compression` is the one method the stream decodes with, by [Compression rules](#compression-rules). It is `()` for uuencode, base64 and a plugin codec with no method of its own. A file inside the file names only its own layer, and the members of a `.tar.gz` do not name the gzip around them | A caller can sort members by method without a special case for single files. `UNKNOWN` would be wrong for `()`: it means a method archivey cannot decode |
| Each of these formats can be read forward from a pipe | Compressed files often arrive as a stream, and none of the formats needs its end first |

**Sizes, digests and stored metadata**

| Guarantee | Why |
| --- | --- |
| `size` is listed at open where the format records it in a place that is cheap to reach: xz, lzip, mozlz4, and LZMA Alone when its header declares it. Otherwise it is `None`, and the first full read fills it in. [Size rules](#size-rules) has the conditions | Callers use the size for progress, limits and planning, and no open may pay a decode of the whole file for it |
| `compressed_size` is the length of the source where that is known without decoding, by [Size rules](#size-rules) 5 and 6 | The ratio limits of extraction divide by it, and callers show progress against it, so it must not depend on `seekable_members` |
| `hashes` has the CRC-32 of the whole content for an lzip file, wherever its size is listed at open, joined from the members' own checks when there are several. No other of these formats lists a digest, before or after a read, and archivey never scans or decodes a file to make one | A caller can compare lzip files without reading them. gzip's stored CRC covers only its last member, and proving that there is one member takes a pass over the file (§6) |
| The filename a gzip or lzop header stores is in `extra["gzip.original_filename"]` or `extra["lzop.original_filename"]`, its undecoded bytes in `raw_name`, and the stored time in `modified`, each when the header has one. lzop's stored mode is in `mode` | They are the file's own record, useful to a caller who wants the original name, and too little to be trusted as the member's name |
| gzip's last four bytes are in `extra["gzip.isize"]` where the end is cheap to reach, and never in `size` | They are the size modulo 2³² for a file of one gzip member with nothing after it, and something else for any other file. Nothing short of a full read tells which, so the caller has to choose to trust them |

**Opening and refusing**

| Guarantee | Why |
| --- | --- |
| `open_archive` decodes one byte of a source that can seek, so a source whose first byte does not decode raises there, without a member's name in the error. A pipe is checked the same way when detection has already read all of it; otherwise the first read raises. Damage after the first byte is found by a read. A valid empty stream opens and reads as `b""`. A source too short to hold the format's header raises at open; base64 has no header, so a file of no bytes reads as empty. `UnsupportedFeatureError` is the one error that waits for the read: the file is listed | A file that is not what its name claims fails where the caller opened it, and an open costs no more than one decoded block (DR-15b, §2.2). A file whose method archivey does not support is no such file: it is the codec's, and its name, size and stored metadata are worth listing, as for a ZIP member with such a method (maintainer ruling 2027-01-01) |
| No accelerator process starts at open, but one that `ON` asks for and that cannot run raises there | A problem that is cheap to find must not wait for the first read, and an open that reads one byte must not pay for a process (DR-15b) |
| A header the format's own tool refuses as unsupported raises `UnsupportedFeatureError` and is not decoded, also when it is a later member's: a gzip method other than 8 or a reserved gzip flag, an LZ4 frame of another version, a zstd frame that needs a dictionary, a `.Z` code width over 16 bits, and an lzip member of any version but 1. When it is the file's first header, the open and the listing work and the read raises. The message says that a damaged header reads the same. A header the tool calls damaged raises `CorruptionError` | A caller sorting files must tell "needs another tool" from "broken" (DR-4) |
| A seek to or past an lzip member of another version raises as the read does, and such a file has no listed size or CRC-32 | A seek must not step over a member that a read refuses, or the caller would get later data as if the file were whole |

**Bytes after the data**

| Guarantee | Why |
| --- | --- |
| For gzip, zlib, bzip2, xz, lzip, LZMA Alone, zstd, LZ4, Brotli and lzop, streams of one codec written one after another read as one payload, where the format allows it. Other bytes after the last stream do not stop the read: the whole payload is returned, then `ARCHIVE_TRAILING_DATA` is reported once per opened stream, with the offset of the first byte that is not zero. Zero bytes that run to the end are not reported. [Rules for bytes after the data](#rules-for-bytes-after-the-data) says how the cases are told apart and which formats cannot do it. `.Z`, Snappy, pbzx, [bzip3](bzip3.md) and [uuencode and base64](uu-base64.md) have their own rules |
| Any byte after the block of a mozlz4 file, a zero byte too, raises `CorruptionError` | The format is one block up to the end of the file, so the decoder cannot tell a tail from damaged data | The payload is intact, so refusing it helps no one, and hidden bytes must not go unnoticed (DR-3). Files padded by `dd` or a tape are normal |
| Up to 1 MiB of bytes after an xz or lzip file do not cost its size, its lzip CRC-32 or its seeks | A signature or padding appended to a download is common, and the index is still there behind it. The search is bounded so that a crafted tail cannot make an open slow (DR-9) |

### Member name rules

These rules are part of the guarantee about the member's name: each numbered rule is a
promise. Extensions are compared without regard to case.

1. A name that ends in a compression extension of a codec archivey knows loses exactly
   that extension: `data.txt.gz` holds `data.txt`.
2. A one-word name for a compressed TAR ends in `.tar` instead (`data.tgz` holds
   `data.tar`), as `gzip -d` and `xz -d` name it. `.jsonlz4` becomes `.json` and
   `.baklz4` becomes `.bak`, the names Firefox writes.
3. Any other name gets `.uncompressed` at its end, and so does a name of which only dots
   and spaces would be left (`..gz`). The name does not depend on the extraction policy.
4. A source with no name holds `data`.
5. A plugin codec's `member_name()` comes before rules 1 to 4. A result that is not one
   plain file name that every extraction policy writes (a path separator, one of
   `:<>"|?*`, a control character, nothing but dots and spaces, bytes that are not
   UTF-8, a name Windows reserves, over 255 bytes) is not used, and rules 1 to 4 name
   the member: part of it may come from a crafted header.

### Compression rules

These rules are part of the guarantee about `compression`: each numbered rule is a
promise.

1. gzip and zlib list `DEFLATE`, bzip2 `BZIP2`, xz and pbzx `XZ`, LZMA Alone and lzip
   `LZMA`, zstd `ZSTD`, LZ4 and mozlz4 `LZ4`, Brotli `BROTLI`, lzop `LZO`, `.Z` `LZW`,
   bzip3 `BZIP3`, and Snappy `SNAPPY`. A ZIP or 7z member compressed with one of these
   methods lists the same value.
2. The value is the same from a file, a seekable stream and a forward pass.

### Size rules

These rules are part of the guarantees about `size` and `compressed_size`: each numbered
rule is a promise.

1. xz takes the size from its index and lzip from its trailers, when the source can seek
   and its end is cheap to reach. mozlz4 and LZMA Alone take it from the header, so a
   pipe gives it too. An LZMA Alone header with the "unknown" marker gives none. In a
   file of several LZMA Alone streams the size is the first stream's, because its header
   cannot say whether another follows; the first full read corrects it. No other of
   these formats lists a size at open.
2. What is cheap depends on the source only. `seekable_members` never changes what a
   member lists.
3. A source whose seek may decode what it skips, such as a deflated ZIP member or a
   standard-library `GzipFile`, counts as cheap only when it answers that a seek near
   its end resumes near its end. A stored ZIP entry does. Nothing is decoded to find
   out.
4. On a remote source, an xz file of several streams or an lzip file of several members
   lists no size and no CRC-32: finding them takes one more request for each.
5. `compressed_size` is the length a member stream of another archive declares, or
   `None` when it declares none. For any other source that can seek, it is its cheap
   length: a path's `stat`, a `BytesIO`'s buffer, or a caller stream's `size` attribute,
   which is not checked. Without one it is one `seek(0, SEEK_END)` when that seek is
   cheap, and `None` when it is not, as for a standard-library `GzipFile`, `BZ2File`,
   `LZMAFile` or `ZipExtFile`.
6. A caller's stream that cannot seek has `compressed_size` `None`, even when it has a
   `size` attribute.
7. A missing size is filled in on the reader's own member by the first read that
   returned every byte from the start to the end and that the decoder finished without
   error. A seek back does not spoil it, and neither does a seek forward whose gap was
   decoded. A read that stopped early, raised or jumped over bytes nothing decoded
   leaves the size as it is, until a later read has covered what was missed.
8. The filled size is as good as the codec's own end check. A cut that a `.Z` cannot
   show gives the length of the cut data.
9. A size the format records is never replaced.

### Rules for bytes after the data

These rules are part of the guarantee about bytes after the last stream: each numbered
rule is a promise. They hold for gzip, zlib, bzip2, xz, lzip, LZMA Alone, zstd, LZ4 and
Brotli, read as a bare file, as the outer stream of a compressed TAR, or by
`open_stream`. For lzop only rule 2 is promised. Inside a ZIP or 7z member the
container's own rules hold.

1. The start of another stream of the same codec is more data. LZMA Alone has no magic,
   so its next stream is found by a header `liblzma` accepts, as Python's `lzma` does. A
   zstd or LZ4 skippable frame counts as part of the data. zlib and Brotli hold one
   stream only.
2. Zero bytes that run to the end of the file are padding. After zero bytes, the first
   byte that is not zero is trailing data, also when it starts another stream, and
   whether an accelerator is used or not. xz is the exception: it reads on after the
   padding its format defines between streams.
3. For xz, lzip, zstd, LZ4 and bzip2, bytes that match the codec's magic in at least
   half of its positions, but not in all, are a further stream with a damaged header.
   The read raises `CorruptionError`, and so does a seek that reaches them. Fewer bytes
   than a magic are not judged.
4. xz judges the bytes after its padding. zstd, LZ4 and bzip2 judge the bytes right
   after a stream, where zeros fewer than the magic's length can be its damaged first
   bytes.
5. When the last stream's own footer or trailer is damaged, xz and lzip do not take an
   earlier one for the last: the size and CRC-32 are unknown, and the read or seek that
   reaches the damage raises `CorruptionError`.
6. When more than 1 MiB follows the last xz or lzip footer, or the search meets too many
   places that look like one, the size is unknown and a seek reports
   `SEEK_INDEX_DEGRADED`. A read from the start still returns the payload and reports
   the trailing data.
7. Brotli's decoder cannot tell bytes after the end from damage, so archivey decodes the
   source a second time to find out. From a pipe it cannot, and trailing bytes raise
   `CorruptionError`.
8. A `.Z` file has no end marker: bytes after its data decode as more data.

### Segment rules

These rules are part of the guarantee about the one member: each numbered rule is a
promise. They hold in salvage mode only, for gzip, lzip, zstd, LZ4, bzip2 and xz. What a
segment is, and what holds for its offsets and limits, is on
[`salvage-segments.md`](../topics/salvage-segments.md).

1. The default member comes first and does not change: the same name, fields and bytes,
   and the same error where its decode stops. The listing ends in that error.
2. Each later segment is one `FILE` member after it, named after the default member with
   the segment's number: `data.txt.segment-0002` is the first. The number has at least
   four digits.
3. Such a member carries `MEMBER_NAME_UNKNOWN` with `method="content"` and the number in
   `segment`. It has no `modified`, and a name or time in a later gzip member's header
   is not used.
4. Its `size` is given when the stream's structure gives the size of each of its own
   units, and is `None` otherwise. A size that the failed unit stores is never used.
5. Its `verifiable` is `CHECKSUM` when each of its units carries a check of its data,
   `LENGTH` when each stores its size without one, and `UNLOCKED` otherwise.
6. When the first unit is damaged and the codec's magic is intact, the default member is
   listed with no bytes and raises when it is read. When the magic is lost too, there is
   no default member.
7. The default member is listed before anything more is decoded, and the stream is
   decoded up to the next damage only when the next member is asked for.
8. `cost.listing_cost` is `REQUIRES_DECOMPRESSION` in salvage mode, on an intact stream
   too: only decoding the stream shows whether there is a second member.

### Snappy rules

What `.sz` files promise beyond the rows above. Each numbered rule is a promise. Snappy
has no end mark, so these rules take the place of those for bytes after the data.

1. No package is needed, and which ones are installed never changes which files are read
   or what they read to. A block that a package refuses, or decodes to another length
   than the block declares, is decoded again in Python, and that result counts.
2. Each data chunk is checked against its CRC-32C before its data is returned. The check
   has two known forms, the standard one and the one Firefox writes. The first data
   chunk of the file fixes the form for all the others.
3. `CorruptionError` is raised for a file that does not start with the stream
   identifier, a chunk of a reserved type that may not be skipped, a data chunk too
   short or too long for its format, and a block that declares more than 64 KiB, the
   last before it is decoded. Reserved chunks that may be skipped, and padding chunks,
   are read past without being held in memory.
4. A file cut inside a chunk raises `TruncatedError`. A file cut between chunks reads
   short with no error, since the format cannot show it.
5. Four or more zero bytes that run to the end are padding, with no report. One to three
   raise `TruncatedError`, since a chunk header can start with them. Zeros followed by
   other bytes, and any other bytes after the last chunk, raise `CorruptionError`.

### pbzx rules

What pbzx files, Apple's chunked xz, promise beyond the rows above. Each numbered rule
is a promise.

1. A chunk whose stored length equals its decoded size is stored data. Any other chunk
   is one xz stream that must decode to exactly its decoded size, with nothing after it;
   otherwise `CorruptionError` is raised. Each one is held to
   `DecoderLimits.max_decoder_memory`.
2. A chunk shorter than the file's chunk size ends the data, and bytes after it are
   reported as `ARCHIVE_TRAILING_DATA`. When no chunk is shorter, the data ends with the
   file.
3. A chunk size of 0, and a chunk that declares 0 bytes or more than the chunk size,
   raise `CorruptionError`. A file cut inside its header or a chunk raises
   `TruncatedError`.
4. A CPIO inside, the shape of a macOS package's payload, lists as a CPIO.

## 1. Shape

Four properties generate most of this page.

**One stream, one member, no directory.** There is no member table to read, so listing
costs nothing and cannot be wrong about what exists. The member's name is not in the
stream, except for gzip's optional `FNAME`, so archivey takes it from the outside: the
source's filename with the codec extension removed (`notes.txt.gz` → `notes.txt`), a
one-word compressed-tar suffix replaced with `.tar` (`data.tgz` → `data.tar`, as `gzip
-d` and `xz -d` name it), the filename plus `.uncompressed` when the extension is not a
codec's, and `data` for a stream with no name. Its type is always `FILE`, and extraction
writes one file.

**What is known about the content is at the end of the stream, if anywhere.** gzip ends
each member with a CRC-32 and the size mod 2³²; xz ends each stream with an index of block
sizes; lzip ends each member with a CRC-32, a data size and a member size. bzip2 and zlib
keep their check values inside the stream, zstd and LZ4 frames carry optional ones, and
Brotli and `.Z` have none. So `size` is reported only where the end can be read cheaply,
which needs a seekable source (§2.2); a pipe gets `size=None` for every codec but LZMA
Alone, whose size is in its header. And a
stream cut short is caught with certainty by the codecs that end in a check, and only by
luck by `.Z` ([`unix-compress.md`](unix-compress.md)).

**Most of them allow concatenation.** gzip members, bzip2 streams, xz streams (with zero
padding between them), lzip members, zstd frames and LZ4 frames can each follow one
another in one file, and the file's content is all of them joined. archivey reads every
codec's concatenation as one payload. For every codec but xz that means segments with
nothing between them: zero bytes there end the data, as in each codec's own tool (GNU
`gzip`, `bzip2`, `zstd`, `lz4`, `xz --format=lzma`) and in 7-Zip for gzip, bzip2 and LZMA
Alone (§6). xz alone defines Stream Padding between streams, and reads past it. The
consequence is that a trailer describes its own segment, not the file: gzip's ISIZE is the
last member's size, which is why archivey never reports it as the file's size.

**Decoding runs forward, and random access needs points to resume from.** A decoder
reaches offset N by decoding everything before it, unless the stream has places where
decoding can restart: xz blocks and streams, lzip members, `.Z` CLEAR codes, zstd and
LZ4 frames, bzip2 and bzip3 blocks, lzop blocks, legacy LZ4 blocks, Snappy data chunks,
and the index `rapidgzip` builds as it reads gzip or bzip2. For DEFLATE (gzip, zlib,
raw), the standard library engine also keeps its own on declared seek demand or restart
points: a copy of zlib's decoder state about every MiB a read passes
([`gzip.md`](gzip.md) §2.3; none under PyPy). Where there are none, and for most files
there are none (default `xz` writes one block, `lzip` one member, and `plzip` one member
for a small file), a backward seek decodes again from byte zero. The decode engine
(§2.3) keeps the points it finds and reports a backward seek that costs more than a
megabyte.

## 2. The pipeline here

Each stage: who does the work, what is shared across the codecs, what is refused.

### 2.1 Identify

Seven codecs have magic at offset 0, declared on their codec descriptor in
`internal/streams/codecs/` and aggregated by the detector: gzip `1f 8b`, bzip2 `BZh`,
xz `fd 37 7a 58 5a 00`, lzip `LZIP`, zstd `28 b5 2f fd`, LZ4 `04 22 4d 18` (and its legacy
stream `02 21 4c 18`), `.Z` `1f 9d`.
zstd and LZ4 (frame or legacy stream) also match behind a run of skippable frames
([`zstd-lz4.md`](zstd-lz4.md) §2.1). The other three have none that is safe to trust,
and are found by a **content probe** that decodes a bounded sample: LZMA Alone, then
zlib, then Brotli, in that order. The steps run strongest signal first — near magic, the
SFX scan, far magic, content probes, extension — so a probe only sees what nothing
stronger claimed. By default a probe runs only when the source's extension names its
format; `always_probe_content=True` and `open_stream` run them all
([`topics/detection.md`](../topics/detection.md) §2.6).
[`topics/detection.md`](../topics/detection.md) has the order and why.

What is codec-specific about a probe: it runs with accelerators off and under the
caller's `DecoderLimits` (`StreamCodec._decodes_sample`). It does not reserve what the
header declares: a probe sets `StreamConfig.probe_read_bound`, the decoder is sized to
that read (§4), and the cap is checked against that size, so a stream whose declared
dictionary is over the cap is still recognised and then refused on open. A probe the cap
refuses raises `ResourceLimitError`, which detection reads as "can't tell", not "not
this format": it records `content_probe` as `CAPABILITY_UNAVAILABLE` and reports
`DETECTION_DECODER_LIMITED`. The shared machinery around the probes (the sample size,
the whole-source re-check, the decode allowance, and the `format_unconfirmed` stamp on a
probe-only result) is on [`topics/detection.md`](../topics/detection.md) §2.6 and §4.1.

Every match is then offered to the **inner-TAR probe** (`_probe_inner_container`; its
bounds are on [`topics/detection.md`](../topics/detection.md) §2). Its 1 MiB input bound
is sized for bzip2, which emits no output until a whole block of up to 900 kB has been
read. A pre-POSIX tar has no `ustar`, and its first header is recognised by its checksum
instead ([`tar.md`](tar.md) §2.1).

The extension is the last resort (`GUESS`): `.gz`, `.zz`, `.bz2`, `.xz`, `.lz`, `.lzma`,
`.zst`, `.lz4`, `.br`, `.Z`, compared case-insensitively.

### 2.2 Open and list

**`SingleFileReader` serves every codec.** It is codec-agnostic: the codec is picked by the
format, and everything format-specific is a method on that codec's `StreamCodec` subclass.
Adding a codec is one subclass in its own `codecs/<name>_codec.py`, listed in
`codecs/registry.py`'s codec list, with no edit to the detector, the reader or the
backend registry. Each of those reads the list when asked (`stream_codecs()`,
`single_file_codecs()`), so a codec registered later with `archivey.formats.register_codec`
reaches them too, and the backend registry makes the `RAW_STREAM` and TAR pairs from it
(`ReadBackend.RAW_STREAMS`, `STREAM_PAIRS`).

**The source decides how members are opened.** A path is handed to the codec on every
open, so concurrent opens get independent handles. A seekable stream is wrapped once in a
`SharedSource` and every open reads its own view of it. A non-seekable stream gets one
decompressor at construction, handed to the first open; a second open raises
`StreamNotSeekableError`.

**`open_archive` decodes one byte** of a seekable source (`_validate_at_open`), so a file
that is not the codec its name or its detection claims fails at open rather than at the
first read. It checks nothing further in: damage past the first byte still fails on the
read. A valid empty stream opens and reads as `b""`. A pipe is checked only when
detection's peek already holds all of it (`ArchiveSource.held_rest`): the byte is then
decoded from a copy. Otherwise it is not checked, because the byte would come out of its
one pass. The cost is one decoded block, which matters only
for bzip2 ([`bzip2.md`](bzip2.md) §2.2). The byte is decoded with the standard library
whatever `use_rapidgzip` says, so no rapidgzip child starts at open.
An `ON` accelerator is still resolved there (`StreamCodec.check_accelerator`), so rapidgzip
absent or no child process possible raises at open as before. One `ON` failure moved to the
first read: a child that fails to start (a process cap, no writable temporary directory, too
many open files), which cannot be known without starting one. `AUTO` is resolved by the read.

What is filled in on the member, and where from:

| Field | Source |
| --- | --- |
| `name` | The source's filename, as in §1 |
| `size` | xz: the stream index; lzip: the member trailers; LZMA Alone: the header, when it is not the "unknown" marker. `None` for every other codec |
| `compressed_size` | The source's length. A member stream reports its advertised `size`, seekable or not. Any other seekable source reports its cheap size (a path's `stat`, a `BytesIO`, a `size` attribute), else one `seek(0, SEEK_END)`. `None` on a caller's pipe (also one with a `size` attribute), and on a member stream that advertises no length |
| `modified` | gzip's `MTIME`, when non-zero. `None` for every other codec |
| `raw_name`, `extra["gzip.original_filename"]` | gzip's `FNAME` ([`gzip.md`](gzip.md) §2.2) |
| `hashes` | lzip only: the CRC-32 of the whole content, combined from each member's trailer ([`xz.md`](xz.md) §2.2) |

The xz index and the lzip trailers are read by a backward peek from the end of the
source. That peek is decided by the source's shape, not by `seekable_members`: the
declaration is about seeking the member stream, and the peek hands nobody a stream. Tying
it to the flag would make the same `.xz` report `size=None` on a plain open and its size
with the flag. The peeks run with the accelerators off, since they decode nothing.

On a remote source (an fsspec `OpenFile`, `ArchiveSource.remote_sources` non-empty) the
peek reads only the last stream's footer and index, or the last member's trailer, and
stops when that shows an earlier one (`SingleFileReader._remote_with_earlier_streams`):
`size` is `None` and the lzip CRC is absent. This is the maintainer's ruling of
2026-11-08, "lazy for multi-stream only": the walk costs a step per stream on every open,
and a read from the start never needs it. A path keeps the whole walk. A seek in the
member walks the index then. A `.xz` whose last 64 KiB are all zeros (stream padding,
which has no length limit) is treated the same way: the scan back over the padding
would read every byte of it.

A source whose seek may decode what it skips (`seek_is_expensive`: another archive's
member stream passed to `open_archive(member_stream)`, or a standard-library `GzipFile`,
`BZ2File`, `LZMAFile` or `ZipExtFile`) is peeked only when it says the peek is cheap
(`seeks_to_end_are_cheap` in `internal/source.py`). It asks the stream's
`nearest_resume_offset` about the last 64 bytes, where the trailers sit, the middle,
which an index walk may cross, and the current position, which the peek restores; each
answer must be at most 4 KiB before its target, and not 0 for a later target. A stored
ZIP entry or an uncompressed TAR member is a slice of its container's bytes and answers
every target itself, so a `.xz`, `.lz` or `.gz` in one is peeked as a file is. A `.xz`
stored deflated in a ZIP answers far earlier, since a seek to its end decompresses the
whole member and the restore decompresses it again; it is not peeked. A member of a
`.tar.xz` or `.tar.gz` is a slice of decoded data: it answers its decoder's resume point,
and its view clamps a point behind the member's start to 0. A small member late in a
`.tar.xz` therefore answers 0 for every target, and reaching its tail would decode the
outer stream from its origin each time (measured in review: seven times for a 20 MB
`.tar.xz`), which is why 0 does not count. A standard-library `GzipFile`, `BZ2File`,
`LZMAFile` or `ZipExtFile` has no `nearest_resume_offset`, so a `.xz` read through one
is never peeked; before, the peek decoded it twice. The end itself is not asked: a
decoder can resume there, with nothing left to decode, and still decode everything before
it. A source that is not peeked reports `size=None`, no lzip `CRC32`, no `gzip.isize`, and
a `compressed_size` only when the member stream advertises its length. `size` and
`CRC32` are metadata: the decoder still checks the xz index and the lzip trailers when
the member is read. The gzip codec's own ISIZE peek at codec open ([`gzip.md`](gzip.md)
§2.3), which lets `AUTO` pick `rapidgzip`, asks the same question only when the open did
not declare seeking: an open that did needs the decode to the end for its index anyway.
The truncation checks that run once `rapidgzip` is picked read the trailer either way.

A member stream's advertised length is the length its container's header declares, not a
caller's claim, so it is the `compressed_size` whether the member stream is seekable or
not. The outer archive's `seekable_members` decides only that, and metadata must not
depend on it. A caller's own non-seekable stream reports `None` even with a `size`
attribute. The reason is seekability, not trust: a seekable caller stream's `size` is
reported unchecked, and a pipe has no `SEEK_END` to answer instead. `compressed_size` is
more than metadata. Extraction has two ratio guards: the per-member one divides by
`compressed_size`, and the archive-wide one divides by
`BaseArchiveReader.compressed_source_size`. Both follow this rule
([`extraction.md`](../topics/extraction.md) §6), so a pipe's `size` attribute
reaches neither, and the live ratio applies. A member stream's declared length is
unchecked too: a ZIP member that holds less than it declares is refused with
`TruncatedError` only after its payload is decoded, and a TAR member answers a
`SEEK_END` from the same declared length. For a nested archive, `max_extracted_bytes` is
the bound that holds.

`ArchiveInfo` has `member_count=1`, `format_version=None`, `comment=None` and
`is_solid=False`.

**In salvage mode a damaged stream can list more than one member**
(`ArchiveyConfig(salvage=SalvageLimits())`, gzip, lzip, zstd, LZ4, bzip2 and xz so far;
`backends/single_file_salvage.py`). The default member comes first, unchanged. Then each
run of units that decode after a gap (a *segment*, `streams/codecs/segments.py`) is a
member of its own, `data.txt.segment-0002` for the first, flagged `MEMBER_NAME_UNKNOWN`
with the segment's number and, when the xz index gives it, its decoded offset. The
listing ends in the default member's error.

- Finding segment `n + 1` takes decoding segment `n` to its end, so the listing cost is
  `REQUIRES_DECOMPRESSION`, `member_count` is `None`, and an intact stream is decoded
  once by `members()`. That decode counts toward `ListingLimits.max_decoded_bytes`.
  `stream_members()` and extraction share their decode with the listing, except where an
  accelerator read the segment, since it does not say which unit failed.
- A segment's `size` is `None` when its end was damage and no structure gives the size.
- A first unit that fails the open's one-byte probe does not raise when the codec's
  magic is intact: the default member then holds no bytes. When the magic is gone too
  and the format came from `format=` or the file's extension, there is no default
  member, and the first one found is `.segment-0002`. When nothing is found, the open
  raises as usual.
- A first unit that does not decode also hides a TAR, CPIO or ar archive from detection,
  which answers with the bare codec. In salvage mode a name such as `x.tar.bz2` then
  decides (`detection._resolve_single_file_or_tar`), so the file lists its members and
  not one segment of archive bytes. A stream with no name still lists the segment.
  Damage that a unit's check finds only at its end can give a head of wrong bytes that
  decodes; detection then keeps the bare codec, and `format=` names the container.
- The other codecs read as the default and record `SALVAGE_UNAVAILABLE`.

### 2.3 Member data

**The codec layer.** `open_codec_stream(codec, source, config=…)` returns an
`ArchiveStream` around whichever backend the codec's `open` chose for this configuration.
The `ArchiveStream` translates the backend's exceptions through the translator that
matches the chosen backend (`rapidgzip` raises different ones from the standard library),
stamps them with the archive and member, and reports expensive backward seeks. The
container formats reach the same codecs through `resolve_codec` and `CodecParams`:
ZIP's DEFLATE, 7z's LZMA2, a `.tar.xz`'s outer stream.

**One engine.** Every codec decodes through archivey's own engine, `DecompressorStream`
(`internal/streams/decompressor_stream.py`): zlib and gzip with the standard library's
`zlib`, xz and lzip with the standard library's `lzma` driven by archivey's own framing
code, Brotli with archivey-speedups or the `brotli` package, and `.Z` with archivey's
own LZW. bzip2, LZMA Alone, zstd and LZ4 run their library's one-stream decompressor
inside `FramedDecompressorStream`, which starts another at the next stream's magic. The
library file objects (`bz2.open`, `lzma.LZMAFile`, the packages' `open`) cannot say
where the last stream ends, which reporting bytes after it needs (§2.3). The engine owns
the output buffer, the position and the seek table; a codec plugs in as a `Decoder` with
`feed`/`flush`/`recreate` and, where the format has an index, `build_index`. The
`rapidgzip` accelerator for gzip, zlib and bzip2 is the one stream outside it.

**Seek points.** The engine keeps a sorted table of `SeekPoint`s, each a decompressed
offset, the compressed offset to resume from, and whatever state the codec needs there.
A forward read adds the points it passes; xz and lzip can also fill the table from the end
of the file, without decoding (`build_index_backwards`), when a caller seeks to the end or
asks the size. A seek bisects to the nearest point before the target, rebuilds the decoder
there and decodes forward, discarding output in 64 KiB steps. The table is capped at
2¹⁸ points (`MAX_SEEK_POINTS`): past that it is thinned to an evenly spaced half, which
costs seeks some extra decoding and emits `SEEK_TABLE_THINNED`. zlib snapshot points,
about 40 KiB each, have a cap of their own, 32 MiB a stream (`MAX_SNAPSHOT_BYTES`), past
which only they are thinned, silently. A codec with no points
starts every backward seek from byte zero. Library-backed codecs seek the same way inside
the library, from the start.

Where resume points come from, per codec:

| Codec | Resume points |
| --- | --- |
| xz | Every block, and every stream in a multi-stream file. Default `xz` writes one block; `xz -T0` and `--block-size` write many |
| lzip | Every member from the trailer walk; every member with output from a forward read (an empty member's output offset is the next member's, or the end of the output). Default `lzip` writes one; `plzip` one per data block, many with a small `-B` |
| `.Z` | Every CLEAR code, which `compress` emits when the dictionary stops paying |
| gzip | On declared seek demand or restart points: every member after the first, recorded as a forward read reaches it, and a zlib snapshot about every MiB inside a member (none under PyPy); on declared seek demand only, every BGZF member, walked without decoding ([`gzip.md`](gzip.md) §2.3). With `rapidgzip` engaged, its own index, built as it decodes |
| zlib, raw DEFLATE | None natively. With `rapidgzip` engaged, its own index, built as it decodes; without it, on declared seek demand or restart points, zlib snapshots a read has passed (`gzip.md` §2.3; none under PyPy) |
| bzip2 | On declared seek demand or restart points: every block the standard library engine checks, recorded as a forward read reaches it; nothing indexes the blocks without decoding ([`bzip2.md`](bzip2.md)). With `rapidgzip` engaged, its own index, built as it decodes |
| zstd | On declared seek demand or restart points: every regular frame after the first, recorded as a forward read reaches it; on declared seek demand only, every frame the seekable format's seek table lists ([`zstd-lz4.md`](zstd-lz4.md) §2.3) |
| bzip3 | On declared seek demand or restart points: every block after the first, recorded as a forward read reaches it; on declared seek demand only, every block from a walk of the block headers, without decoding ([`bzip3.md`](bzip3.md) §2.1) |
| LZ4 | On declared seek demand or restart points: every frame after the first, and every block of a legacy (`lz4 -l`) stream, recorded as a forward read reaches it. A frame's own blocks are not points ([`zstd-lz4.md`](zstd-lz4.md) §2.3) |
| lzop | On declared seek demand or restart points: every block, recorded as a forward read reaches it; nothing indexes the blocks without decoding |
| Snappy | On declared seek demand or restart points: every data chunk with output, recorded as a forward read reaches it; nothing indexes the chunks without decoding |
| uuencode, base64 | On declared seek demand or restart points: about every 192 KiB of output, recorded as a forward read reaches it. Skipped characters and short lines put no fixed distance between text and output, so no point can be computed |
| LZMA Alone, Brotli | None |

**The rewind report.** A backward seek emits `STREAM_REWIND_REDECOMPRESSES`, once per
stream, when the decoded progress it discards reaches 1 MiB
(`REWIND_REDECODE_WARN_BYTES`). That progress is the position before the seek minus the
nearest resume point at or before the target, not the target's distance from that
point: a seek back to a block start still discards everything decoded after it. A
`RewindWarning` can set `min_redecode_bytes` as a floor on this number, for a carrier
that re-decodes bytes the stream's own position does not count. The threshold is
absolute, not relative to the jump: on a 1 GB single-block `.xz`, seeking from the end
back to 900 MB re-decodes 900 MB for a 100 MB jump, and a relative rule would stay quiet
exactly there. The message says where decoding restarts: the start of the stream, the
target when it is a resume point, or the nearest resume point and how far before the
target it is. For the DEFLATE family and bzip2 it also names `rapidgzip`, and suggests
installing it only when it is absent.

**Accelerators.** `ArchiveyConfig.use_rapidgzip` (gzip, zlib, raw DEFLATE and bzip2) is an
`AcceleratorMode`. `OFF` never uses `rapidgzip`; `ON` always does, and raises
`PackageNotInstalledError` without it and `StreamNotSeekableError` on a source that
cannot seek; `AUTO` uses it only when seeking was declared (`seekable_members=True`,
`open_stream(seekable=True)`) and it is installed. For the DEFLATE family `AUTO` adds
two conditions, a compressed input of at least 16 MiB and a way to check the decoded
length. It also takes a large sequential read there, at 3:1 or less, on Linux and macOS.
All of it is on [`gzip.md`](gzip.md) §2.3; bzip2 has its own threshold
([`bzip2.md`](bzip2.md) §2.3). `rapidgzip` runs in a child process for both.

**Truncation.** A decoder's `flush` runs once, at compressed end of file. When the stream
is incomplete it arms a `TruncatedError` rather than raising it, and hands back whatever
it could still decode. A caller reading in sized pieces gets every byte that preceded the
cut, then the error on the next read; a caller asking for everything with `read()` gets the
error and no bytes, since a short payload handed back as the whole is the worse outcome. Once raised, the error is raised again at every later end of data,
including after a seek back: the source has not changed, so a re-read must not end
cleanly (PR #491). Integrity errors surface from reads, never from `close()` (ADR 0014).
How sure each codec is that a stream ended early differs a great deal; each page has its
row, and §3 has the table.

**Decoder memory.** `DecoderLimits.max_decoder_memory` (2 GiB by default) is checked
against a dictionary size the stream declares before the dictionary is allocated: xz per block,
through liblzma's `memlimit`; lzip per member, whose format caps the dictionary at 512 MiB
anyway; LZMA Alone per stream, through liblzma's `memlimit` too, refused on the first read
so the refusal carries the probe's `format_unconfirmed` stamp ([`xz.md`](xz.md) §2.3);
zstd per frame, through libzstd's `window_log_max` ([`zstd-lz4.md`](zstd-lz4.md) §4).
bzip2, LZ4, Brotli and gzip have small fixed windows. The `.Z` decoder's table stays
under about 19 MiB (about 20 MiB on a free-threaded build) whatever the stream does
([`unix-compress.md`](unix-compress.md) §4).

**Bytes after the end.** Each decoder knows where its stream ends: the gzip member's
trailer, zlib's Adler-32, the end of an xz stream, lzip member or LZMA Alone payload,
and the end the bzip2, zstd and LZ4 libraries report for one stream. For bzip2, LZMA
Alone, zstd and LZ4, `FramedDecoder` in `internal/streams/codecs/framed_decoder.py` runs one
library decompressor per stream and starts another only when the next bytes are that
codec's magic (a skippable frame counts, for zstd and LZ4), so a concatenated file still
reads as one payload. LZMA Alone has no magic; the next bytes start a stream when the
header's properties byte is one liblzma decodes and byte 13, the range coder's first
byte, is zero, which every LZMA encoder writes and text almost never has. That is how
`lzma.LZMAFile` reads a concatenated `.lzma` too, and a second stream's dictionary is
checked against `max_decoder_memory` like the first. Past the end, zero bytes are
padding, as `tar` pads its records, only when they run to the end of the file; the first
non-zero byte ends the stream there, also after zeros and also when it starts a further
stream (`FramedDecoder`, `GzipDecoder`; lzip's decoder ends its data at zeros too).
One exception: bytes that hold the codec's stream magic in at least half of its
positions, and not in all of them, are a further stream with a damaged header, not
appended data. xz, lzip, zstd, LZ4 and bzip2 raise `CorruptionError` there, on the
forward read and in the xz and lzip index searches, so a file is never read as its
first stream alone. The rule is lzip's for a corrupt header in a multimember file;
`near_stream_magic()` in `decompressor_stream.py` states it once for all five. A tail
shorter than the magic is too short to judge and is trailing data. xz judges the bytes
after its Stream Padding. zstd, LZ4 and bzip2 read no stream after zeros, so they judge
the bytes right after a stream, and a run of zeros shorter than the magic as the
magic's first bytes, since the damaged byte can be a zero, also when the file ends
right after the magic. What follows a longer run is trailing data, a damaged magic too
(§6). Unlike `lzip --loose-trailing`, nothing turns the rule off. gzip does not apply
the rule (§7). Otherwise `DecompressorStream` stops reading the source, returns
everything decoded, and emits one `ARCHIVE_TRAILING_DATA` with
`expected_marker="end_of_stream"` at that byte's offset.
Only a bare file, a compressed TAR's codec and `open_stream` report
(`StreamConfig.report_trailing_data`); a codec inside a ZIP or 7z member stops silently,
because the container's sizes decide there, and so do the detection and metadata probes.
Brotli and the two accelerators need more than this ([`brotli.md`](brotli.md) §2.3,
[`gzip.md`](gzip.md) §2.3, [`bzip2.md`](bzip2.md) §2.3), and xz and lzip search back for
their index through up to 1 MiB of such bytes ([`xz.md`](xz.md) §2.2). `.Z` has no end
to find ([`unix-compress.md`](unix-compress.md)).

**Compressed input is counted.** On a pipe the reader wraps the source so the extraction
ratio guard has a denominator; a path or seekable stream uses its length.

### 2.4 Extract

Nothing here is codec-specific. The one member is written under its inferred name through
the shared extraction machinery
([`extraction.md`](../topics/extraction.md)). gzip's `FNAME` is
never used as the output name: it is attacker-chosen bytes, and a caller renaming
`a.gz` to `b.gz` expects `b`.

### 2.5 Write

`create_stream()` writes gzip, bzip2, xz and zstd, and none of the others.
`archivey.writing` is experimental. What it promises and how it works:
[`topics/writing.md`](../topics/writing.md).

## 3. In the wild

**Measured producers.** Each file below was built from the same 4 MB text payload with
the tool named, then listed and read through `open_archive`, plainly and with
`seekable_members=True`, on the development container (gzip 1.12, pigz 2.8, bgzip from
htslib 1.19, bzip2 1.0.8, pbzip2 1.1.13, lbzip2 2.5, xz 5.4.5, plzip 1.11 (the container's `lzip` command is plzip too, so every lzip row is plzip output),
zstd 1.5.5, lz4 1.9.4, brotli 1.1.0, ncompress 5.0). Every one read back correctly, except
where the table says otherwise; the per-codec pages carry the details.

| Producer | Result |
| --- | --- |
| `gzip`, `gzip -n`, `pigz`, `pigz -i`, `bgzip`, two `gzip` members concatenated, NUL padding after the member | Read. `bgzip` writes many small members, `pigz -i` one member in independently compressed blocks; `-n` gives no `FNAME` and `modified=None` |
| `bzip2`, `pbzip2`, `lbzip2`, two streams concatenated | Read |
| `xz`, `xz -T4 --block-size`, `-C none`, `-C sha256`, two streams with zero padding | Read; `size` from the index |
| `xz --format=lzma` | Detected by the probe (`PROBABLE`), read; `size=None` because `xz` writes the "unknown size" marker |
| `plzip`, `plzip -B` | Read; `size` and the combined CRC-32 from the trailers |
| `zstd`, `zstd --no-check`, `pzstd`, two frames concatenated, `zstd --long=31` from a file | Read |
| `zstd --long=31` from standard input (frame declares a 2 GiB window) | Read under the default 2 GiB `max_decoder_memory` ([`zstd-lz4.md`](zstd-lz4.md) §4) |
| `lz4`, `lz4 -BD`, `lz4 --content-size`, two frames concatenated | Read; `size=None` even with `--content-size` |
| `lz4 -l` (legacy frame, magic `02 21 4c 18`) | **Not detected**; named `.lz4` it opens by extension and fails with `CorruptionError` stamped `format_unconfirmed` ([`zstd-lz4.md`](zstd-lz4.md) §3) |
| `brotli` | Detected by the probe, `PROBABLE` |
| `compress`, `compress -b12` | Read |

**Bytes after the last stream.** Measured by appending `junk\n` to each file above. The
codecs' own tools disagree; archivey treats every codec with an end marker the same way:

| Codec | archivey | The codec's own tool |
| --- | --- | --- |
| gzip, zlib, bzip2, xz, lzip, LZMA Alone, zstd, LZ4, Brotli | The whole payload, then `ARCHIVE_TRAILING_DATA` at the junk's offset; `DiagnosticRaisedError` under `STRICT`. xz and lzip keep `size` and seeks | — |
| gzip | as above | `gzip -t`: "trailing garbage ignored", exit 2 |
| bzip2 | as above; the accelerator's own warning goes to its process's temporary standard error file, not the caller's | `bzip2 -t`: "trailing garbage after EOF ignored", exit 0 |
| xz | as above | `xz -t`: "Unexpected end of input", exit 1 |
| lzip | as above | `plzip -t`: exit 0; the lzip manual allows trailing data |
| zstd | as above | `zstd -t`: "unsupported format", exit 1 |
| xz, lzip, zstd, LZ4, bzip2, a second stream whose magic has one damaged byte | `CorruptionError`, on a read and on a seek | `xz -t`: "Compressed data is corrupt", exit 1; `lzip` reports a corrupt header; `bzip2 -t`: "trailing garbage after EOF ignored", exit 0 |
| gzip, the same | The first member, then `ARCHIVE_TRAILING_DATA` | `gzip -t`: "trailing garbage ignored", exit 2 |
| Brotli from a pipe | As above with archivey-speedups. With the `brotli` package, `CorruptionError`: telling the junk from damage needs a second read ([`brotli.md`](brotli.md) §2.3) | — |
| `.Z` | `TruncatedError`, because the junk decodes as codes | — |

## 4. Threat surface

Shared by the codecs; each page adds its own.

- **A small stream decodes to a large output.** Every codec can expand by orders of
  magnitude, and a `read(n)` is bounded by `n`, not by the input. The engine decodes at
  most the requested output per call (`max_length`), Brotli included where the library
  allows it ([`brotli.md`](brotli.md) §4); extraction's ratio guard bounds what is written.
- **A declared dictionary sizes an allocation.** xz, lzip and LZMA Alone declare their
  dictionary before any data, and liblzma reserves it. `DecoderLimits` refuses one over the
  cap before the dictionary is allocated: inside liblzma for xz and LZMA Alone, before the
  decoder is built for lzip (§2.3). Detection probes lift the cap and do not
  reserve the declaration either: a probe sets `StreamConfig.probe_read_bound` to the
  output it reads, and the decoder is built with a dictionary of that size (4 KiB at
  least), which decodes those bytes identically, since a match never reaches back past
  output already produced. `.lzma` and lzip rewrite the probe's copy of the header; xz
  decodes each block raw with its filter chain and a clamped LZMA2 dictionary, walking
  into later streams, and a chain Python's `lzma` cannot build raw (ARM64, RISC-V)
  leaves the inner TAR unclaimed, recorded as `CAPABILITY_UNAVAILABLE`.
- **A crafted index misplaces bytes on a seek.** xz, lzip, seekable-zstd and BGZF seeks
  trust the file's own index; a forward read verifies it, a cold seek does not. Accepted:
  threat-model O17.
- **A seek table grows with the unit count the file declares.** An lzip member can be 26
  bytes, so a table could cost several times the file's size; capped by
  `MAX_SEEK_POINTS` (§2.3).
- **Many tiny units cost calls, not bytes, under `NATIVE_DECODERS`.** Each gzip member,
  bzip2 or xz stream, or zstd or lz4 frame opens a new decoder in the child, about three
  round trips; one child serves the whole stream. 6 000 one-byte units take 1 to 2 s
  isolated against 0.1 to 0.7 s in the parent: 5 to 30 s a MB. Linear, and no
  limit bounds time: threat-model "No CPU or wall-clock bound".
- **A content probe can fabricate a member** from bytes that are not the codec, and
  deliver a prefix of fabricated output before the read fails: threat-model O10.
  Detection-time decode work is bounded by the detection budget: O11.
- **A native decoder can take the process down.** `rapidgzip` aborts on a DEFLATE stream
  that ends early, so it runs in a child process ([`gzip.md`](gzip.md) §4). The same
  pattern isolates PPMd, a ZIP and 7z coder ([`7z.md`](7z.md)).

## 5. Sharp edges

*Where it lives*: **format** — inherent, no implementation fixes it · **library** — an
upstream library's behaviour, fixable only there or by replacing it · **archivey** — ours.

| What you see | Where it lives | More |
| --- | --- | --- |
| `member.size` is `None` for gzip, bzip2, zlib, zstd, LZ4, Brotli and `.Z`, and on a pipe for every codec but LZMA Alone | **format** / **archivey** | Most of those formats store no reliable total (§1). zstd and LZ4 frames can declare a content size, which archivey does not read ([`zstd-lz4.md`](zstd-lz4.md) §5) |
| A file `xz -t` or `zstd -t` refuses reads, with a warning | **archivey** | Bytes after the stream are reported, not refused (§6); `DiagnosticPolicy.STRICT` refuses them |
| Zero bytes read as an empty `.lzma` | **format** | Eighteen zero bytes are a complete empty LZMA Alone stream, a 13-byte header and 5 bytes of range coder, and the rest is padding (§2.3) |
| A backward seek is slow, and the log says so | **format** | Decoding restarts from the start (no resume point before the target), or from a resume point that is still at least 1 MiB behind the previous position (§2.3). Use `stream_members()` or read forward once; for gzip and bzip2, `rapidgzip`; for xz and lzip, smaller blocks or members |
| A second `open()` of the member of a pipe raises `StreamNotSeekableError` | **format** | The one pass is spent; buffer the source to re-read it |
| A file that is not the claimed codec fails at `open_archive`, a damaged one only at the read | **archivey** | Open decodes one byte (§2.2) |
| `password=` is accepted and has no effect | **archivey** | Shared behaviour for formats without encryption |

## 6. Decisions

| Choice | Why | Rejected |
| --- | --- | --- |
| One reader for every standalone codec, with the codec as a descriptor class (PR #16) | A new codec is one subclass; the detector, the reader and the registry read the descriptors, so they cannot disagree about a codec | Per-codec tables in each consumer |
| Present the stream as a one-member archive | Callers handle `.gz` and `.zip` with the same code, extraction included | A separate stream-only API; `open_stream` exists as well, for callers who want the bytes |
| Name the member from the source's filename, not gzip's `FNAME` | It is the name the caller chose, it exists for every codec, and it is not attacker bytes | Using `FNAME` when present |
| Read the xz index and lzip trailers whenever the source is seekable (PR #232); narrowed by PR #732, below | Metadata must not depend on a flag about member-stream seeking | Gating them on `seekable_members` |
| Do not peek another archive's member stream that decompresses; peek a stored ZIP entry or an uncompressed TAR member (PR #732 excluded all member streams; davitf chose the per-stream signal on 2026-11-07) | A seek to the end of a deflated member decompresses it twice. The public `nearest_resume_offset` already says where a seek resumes, so a slice answers the target and a decoder an earlier offset; no new flag. The probe targets are the last 64 bytes, the middle and the current position, not the end, where a decoder may resume with nothing left to decode, and a resume up to 4 KiB early still counts as cheap (a cipher block, a small re-decode), but 0 for a later target does not: a member view clamps a resume point behind its start to 0 | A boolean "seek is cheap" flag on `ArchiveStream`; asking about the end itself |
| Decode one byte at open, on a seekable source (PR #461) | A file that is not the claimed codec fails where the caller opened it; otherwise a `.gz` full of zeros lists one member and fails only on the read | Checking nothing until the read; decoding more, which costs every open |
| The open-time byte is decoded with the standard library; the accelerator is only resolved (PR #1018) | rapidgzip runs in a child process, about 30 ms to start, and the read started a second one, so a `.gz` paid for two children. Resolving still raises what an `ON` open must raise at open (DR-15b); a child that fails to start is found only by starting one, so it stays on the first read | Probing through the accelerator; skipping the resolution, which moved a missing-package error to the first read |
| Arm truncation at end of input and raise on the next read (PR #183) | The caller gets every byte before the cut from a sized `read(n)`, and the error cannot be missed by a caller who never calls `close()`. A `read()` of everything raises and returns nothing: a short payload returned as if whole is worse than none | Raising inside the decode, which drops the decoded prefix; raising from `close()` (ADR 0014) |
| A truncation keeps raising after a seek back | The source did not change, so a second pass must not end cleanly | Clearing the error with the position (PR #491) |
| An absolute 1 MiB threshold for the rewind report (PR #232) | Wall time follows bytes re-decoded, not the ratio to the jump | A relative threshold, which goes quiet on the worst case |
| Read every stream to its end, then report non-zero bytes after it as `ARCHIVE_TRAILING_DATA`; zeros are padding | The payload is intact, so refusing it helps no one, and a diagnostic lets a caller who cares refuse through the policy. One rule for every codec, as for TAR | Refusing, as `xz` and `zstd` do; ignoring without a word, as the standard library's readers do |
| Zero bytes are padding only where they run to the end of the file; after them, the first non-zero byte is trailing data, a further stream too. Every codec but xz (maintainer rulings, 2026-10-10: gzip and bzip2 first, then zstd, LZ4 and LZMA Alone) | Match the official tools (DR-6): each codec's own tool stops at zeros between streams (`bzip2`, GNU `gzip`, `zstd`, `lz4`, `xz --format=lzma`), and so does 7-Zip for gzip, bzip2 and LZMA Alone (it opens neither zstd nor LZ4); no known writer puts zeros there. Zeros at the end stay silent although `zstd`, `lz4` and `xz --format=lzma` refuse them: tape, `dd` and `tar` pad files to a block size, GNU `gzip` and `bzip2` accept that padding, and one rule holds for every codec. xz defines Stream Padding between streams, so it keeps reading past it | Reading a stream after zeros, as Python's `gzip` and `lzma.LZMAFile` do; refusing zeros at the end, as `zstd`, `lz4` and `xz --format=lzma` do |
| Snappy (`.sz`): four or more zeros that run to the end of the file are padding; 1 to 3 are a chunk header cut short (`TruncatedError`); zeros followed by a non-zero byte, and any other bytes after the last chunk, raise `CorruptionError` (davitf chose "accept zeros at the end" on 2026-11-19, [#1666 r4626438018](https://github.com/archivey-dev/archivey/pull/1666#discussion_r4626438018); the four-zero threshold is the implementer's, not part of the ruling) | Snappy has no end mark and its bytes after the end are read as chunks, so a zero byte is the type of a compressed chunk and its length 0 was refused: a `.sz` padded by `dd` or a tape write failed where `.gz` or legacy LZ4 read. The zero-tail rule above holds here too. Four zeros are a compressed chunk of length 0, which no valid stream has, so they cannot be a cut; 1 to 3 zeros can be the start of a compressed chunk's header (its type is `0x00`), so they stay a truncation, which costs padding of 1 to 3 bytes. Non-zero bytes stay refused, as before, since they are read as chunks | Keeping the refusal, as Google's reference decoder does, with a row here saying why Snappy is the exception |
| Snappy (`.sz`): read Firefox's CRC form, the mask of the CRC-32C without its final inversion, and let the first data chunk fix the form for the whole input; no diagnostic (davitf, 2026-12-10, [#2017](https://github.com/archivey-dev/archivey/pull/2017#issuecomment-7589885592)) | Firefox writes it in Cache API bodies and IndexedDB blobs (`xpcom/io/SnappyFrameUtils.cpp`), and one backup scan found 1,057 such files, all refused. Their data is intact. Fixing the form keeps the check on later chunks as strict as before | Either form on any chunk; a diagnostic; refusing, as Google's reference decoder does |
| Bytes after a stream that hold its magic in at least half of the positions, but not all, raise `CorruptionError` (xz, lzip, zstd, LZ4, bzip2) | A damaged magic on a later stream otherwise reads as the first stream plus a warning, which can be 1% of the file. The rule is `lzip`'s own, and one helper states it for every codec | Reporting it as trailing data; a prefix-of-the-magic rule, which misses a damaged first byte; for bzip2 alone, ignoring it as `bzip2` does |
| After zero bytes, a damaged magic is trailing data like an intact one; only a run of zeros shorter than the magic is judged, with the bytes after it, as a damaged magic's first bytes (zstd, LZ4, bzip2; how the 2026-10-10 rulings meet the damaged-magic rule) | Nothing after zeros is read, so a stream there is not decoded, and a damaged one is no more an error than an intact one. A run shorter than the magic, with the bytes after it, is one magic wide: it reads as a stream right after the last with its first bytes damaged to zero, and such a stream would be read, so the damage is corruption | Judging the bytes after any run of zeros, which would make a damaged stream after padding an error and an intact one a warning; taking every short run for padding, which hides a first magic byte damaged to zero |
| Cap the seek table and thin it, rather than refuse (PR #420) | A seek table is an optimisation; nothing becomes unreadable | A `ListingLimits` field that fails the read |

## 7. Open questions

- **Whether gzip should refuse a damaged member magic too.** A second gzip member whose
  `1f 8b` is damaged reads as the first member plus `ARCHIVE_TRAILING_DATA`. `gzip -t`
  calls it trailing garbage too. The rule above would judge gzip on two magic bytes,
  where one chance byte is half, and the `rapidgzip` path finds the end its own way, so
  it needs its own check ([`gzip.md`](gzip.md) §2.3).

- **Whether to report the content size zstd and LZ4 frames declare.** It changes `size`
  from `None` to a number for most `.zst` files written from a file. A frame's declared
  size is checked by the library on decode (libzstd skips the check when the frame ends
  in an empty block, as `zstd -d` does), but a multi-frame file needs every frame's
  header read, and a frame written from a pipe has none.

## 8. Verify

```bash
./scripts/test.sh tests/test_single_file.py tests/test_open_stream.py \
    tests/test_seekable_streams.py tests/test_codecs.py tests/test_codec_descriptor.py
```

| Claim |
| --- |
| One backend, one member, names from the filename, `data` for a stream with none |
| Cost and archive info |
| Size from the xz index and lzip trailers on any seekable source whose end is cheap to reach: not a pipe or a deflated member stream |
| Only lzip reports a digest |
| Validation at open, one byte deep; on a pipe only when detection read all of it, else deferred to the first read |
| A pipe needs `open_pipe()` and gives one pass |
| Concurrent and re-entrant opens are independent |
| `password=` accepted and unused |
| `open_stream` is forward-only unless asked, and builds no index then |
| Bytes after the stream: payload, one report, zeros silent, strict raises, xz and lzip keep their index, containers silent |
| A damaged magic on a later stream raises on a read and a seek, also when a zero replaces its first bytes, in the middle of the file or at its end; other bytes and a tail shorter than the magic still report; the rule is lzip's; after a run of zeros as long as the magic nothing is judged, a damaged magic too |
| A new codec needs only a descriptor |
| Probe order, completion window, `format_unconfirmed` |

**Building fixtures.** Tests build streams with the standard library (`gzip`, `bz2`,
`lzma`, `zlib`) and the optional packages, or with the command-line tools where the
library cannot write the shape: `tests/streams_util.py` has the multi-block xz and lzip
builders. The §3 files come from the distribution's tools: `apt-get install pigz tabix
pbzip2 lbzip2 lzip plzip zstd lz4 brotli ncompress`.

## 9. References

- Pages: [`member-streams.md`](../topics/member-streams.md) ·
  [`seeking.md`](../topics/seeking.md) ·
  [`detection.md`](../topics/detection.md)
- Code: `internal/backends/single_file_reader.py` (the reader) · `internal/streams/codecs/`
  (codec descriptors, accelerators, probes) · `internal/streams/decompressor_stream.py`
  (the engine and seek table) · `internal/streams/archive_stream.py` (translation, rewind
  report) · `internal/detection.py` (probe order, inner-TAR probe)
- Decisions: [ADR 0008](../decisions/0008-single-accelerator-rapidgzip.md) (one
  accelerator library) · [ADR 0009](../decisions/0009-zstd-stdlib-backports.md) (zstd
  via the standard library) · [ADR 0010](../decisions/0010-no-silent-buffer-nonseekable.md)
  (no silent buffering of a pipe) · [ADR 0014](../decisions/0014-integrity-verdicts-from-reads-not-close.md)
  (integrity errors from reads)
- Registers: [`threat-model.md`](../threat-model.md) O10, O11, O17 ·
  [`known-issues.md`](../known-issues.md) (accelerator crashes)
- Handbook: [`tar.md`](tar.md) (the compressed TAR outer stream) · the codec pages above
- User-facing: [`docs/formats.md`](../../docs/formats.md#single-file-compressors)
