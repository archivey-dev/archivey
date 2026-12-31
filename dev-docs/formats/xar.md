# XAR

Current maintainer truth for XAR: macOS installer packages (`.pkg`), `.xip` files, and
what Apple's `xar` and `bsdtar --format xar` write. A XAR archive keeps an XML index at
the start and each file's data, compressed on its own, in a heap after it, so archivey
reads it from a source that can seek. The reader is written against `archivey.formats`
and ships in
[`archivey-package-formats`](../../packages/archivey-package-formats/README.md), as
RPM's does ([RPM](rpm.md) says what archivey itself keeps).

## At a glance

| | |
| --- | --- |
| Read | Yes. `archivey_package_formats/xar.py`, a `XarHandler` (`IndexedFormatHandler`) and a `XarReader` (`IndexedReader`), named by the package's `archivey-manifest.toml` |
| Write | **Not shipped.** archivey writes ZIP, TAR and some single-file formats ([`topics/writing.md`](../topics/writing.md)) |
| Source | A file or a stream that can seek. Not a pipe: the index points at data anywhere after it |
| Listing cost | From the index, read whole at open |
| Access cost | `DIRECT`: each file's data is its own stream |
| Dependencies | archivey. zlib, bz2 and lzma from the standard library; the XML through `xml.parsers.expat` |
| Encryption | None read. Apple's `xar` can sign the TOC (`<signature>`), which is not checked |
| Name encoding | UTF-8 text in the XML, or base64 of raw bytes (`enctype="base64"`), then UTF-8 first, `fallback_encoding`, escaped |
| Checksums | The TOC's (SHA-1 by default, MD5, SHA-256, SHA-512, or a named algorithm), checked at open; each file's `extracted-checksum` as `member.hashes`, checked by the verifying stream. One whose style is not MD5, SHA-1, SHA-224, SHA-256, SHA-384 or SHA-512, or that names no style, is not a hash: the file reads unchecked and reports `DIGEST_UNVERIFIABLE` (`reason="unknown_algorithm_or_backend"`, the style in `algorithm`) |
| Refuses | Version other than 1; a DOCTYPE in the TOC; a pipe, with `StreamNotSeekableError` |
| Contract | [Guarantees](#guarantees) below, with the tests in §8 |

A macOS installer package or `.xip` is read as the format `"pkg"`, with its payloads
expanded (§2.2); `format="xar"` keeps the XAR members as they are.

Not here, though a reader might look for it: the `archived-checksum` over the encoded
bytes is not checked, since the decoded bytes' checksum and the decoder's own check
already cover them; extended attributes (`<ea>`) and Finder info are not read;
signatures are not verified.

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The contract is these rows and the exact rules a row links to by name: today
that is [Payload rules](#payload-rules) only. A link to a section for its reasoning does
not make that section binding, so the rest of the page describes how the reader behaves
today and may change. Rows also promised in the public docs (`docs/formats.md`, XAR and
macOS installer packages) change only together with that page. Behaviour every reader
shares (the reader API, archive order, `format=` spellings, limits, extraction rules,
when a failed check raises) is not repeated here, and neither is what the CPIO reader
promises for a payload's own bytes. The tests in the files §8 names explore each row's
cases.

**Reading a XAR**

| Guarantee | Why |
| --- | --- |
| Each `<file>` element is one member, named by its enclosing directories' names and its own joined with `/`, a directory listed before the files inside it | The table of contents nests files in their directories; joining the names gives the path every other format gives, and a caller walking the listing meets a folder before its contents |
| A file may be read from a file or a stream that can seek. A pipe (`open_pipe()`) raises `StreamNotSeekableError` | The table of contents points at data anywhere in the heap after it, so a forward-only read cannot serve it. Refusing at open says so before any work |
| The listing comes from the table of contents, read whole at open, and each file's data is its own stream (`DIRECT` access) | A caller can read one file without decoding the others, which is the reason to pick XAR's layout. The cost receipt is a declaration callers plan around (DR-10) |
| Data stored, or encoded as zlib (`application/x-gzip`), bzip2, LZMA Alone (`application/x-lzma`) or xz, reads with no optional dependency. Any other encoding lists, with `CompressionAlgorithm.UNKNOWN`, and raises `UnsupportedFeatureError` when read | These are the encodings Apple's `xar` and bsdtar write. A file archivey cannot decode is something it does not read, not damage, and the rest of the archive stays readable (DR-4) |
| A name stored as base64 (`enctype="base64"`) is decoded from base64 and then as any stored name: UTF-8 first, then `fallback_encoding`. `raw_name` holds the decoded bytes | Writers store names that are not UTF-8 this way, so the caller's `fallback_encoding` must reach them as it reaches every other format's byte names |
| A `<name>` given twice with the same text is one name. Two different names raise `CorruptionError` | Apple's `productbuild` writes each top-level name twice, so real installer packages need the first; picking one of two different names would be a guess (DR-1) |
| An entry listed under a name an earlier entry has, compared after normalization and without a directory's final `/`, is reported with `MEMBER_NAME_DUPLICATE_UNEXPECTED`, and `DiagnosticPolicy.STRICT` refuses the archive. Two directories are not reported. The entry listed last is the current one | No writer lists a name twice: Apple's `xar` finds the existing entry and bsdtar merges the two, and neither appends to an archive. The shape is damage or an attempt to show two tools different files, as in a cabinet. A repeated directory changes no file |
| Members carry the stored `mode`, `uid`, `gid`, `uname` and `gname`, and `mtime`, `atime` and `ctime` as `modified`, `accessed` and `ctime`, in UTC. `created` is `None`. A time with no zone, or not a date, is `None` with `MEMBER_TIMESTAMP_INVALID` | These are the fields a caller restores on extraction. XAR stores no birth time, and `ctime` is the change time. A time stored without its `Z` has no defined zone, and guessing one would give a wrong time rather than none (DR-1) |
| A `hardlink` marked `link="original"` is a `FILE`. Every other `hardlink` is a `HARDLINK` whose `link_target` is the member with the id it names, listed after that member even when the archive writes it first. An id that no entry has raises `CorruptionError` | A hard link resolves to an earlier member only, in every format. bsdtar can write a link before its original, and those archives still read |
| `fifo`, `character special`, `block special` and `socket` entries are `OTHER`, with `extra["special_file_type"]`. A type archivey does not know is a `FILE` when it has data and `OTHER` otherwise, with `MEMBER_TYPE_UNKNOWN` | Special files are not extracted as data. An unknown type loses no bytes and says why (DR-25) |
| `ArchiveInfo.format_version` is `"1"`, the header's version, for every XAR and package archivey reads | It is the format's own version field, so a caller can report it as for other formats |

**Checksums**

| Guarantee | Why |
| --- | --- |
| The table of contents' checksum (SHA-1, MD5, SHA-256, SHA-512, or an algorithm the header names) is checked at open; a mismatch raises `CorruptionError`. A named algorithm archivey does not compute raises `UnsupportedFeatureError` | The table of contents says where every file is and what its checksum is, so nothing listed from a damaged one can be trusted (DR-1). An algorithm archivey cannot compute is not damage (DR-4) |
| A file's `extracted-checksum` in MD5, SHA-1, SHA-224, SHA-256, SHA-384 or SHA-512 is in `member.hashes`. A full read checks the data against it: a match sets `verified` to `Verification.CHECKSUM`, and a mismatch raises `CorruptionError` at the point the shared rules for a failed check give | It is the archive's own record of each file, so bytes that differ from it must not pass as the file (DR-1) |
| A file checksum of another style, or with no style, gives no hash and reports `DIGEST_UNVERIFIABLE` (`reason="unknown_algorithm_or_backend"`). A file with no checksum reports nothing | The archive claims a check archivey cannot run, so the file reads unchecked and the caller is told, as for ZIP and 7z members nothing can check |

**Which archives are read**

| Guarantee | Why |
| --- | --- |
| A header version other than 1 raises `UnsupportedFeatureError` | Every writer emits version 1. A later version is something archivey does not read, which is not damage (DR-4) |
| An archive cut short in its heap still lists every member. A member whose data lies past the end raises `TruncatedError` when read | The table of contents is whole, so what it lists can be delivered, and files whose data is all there stay readable (DR-2) |
| Bytes after the last heap byte the table of contents names are reported as `ARCHIVE_TRAILING_DATA` when one of the first 1 MiB is not zero, and `DiagnosticPolicy.STRICT` refuses the archive. A notarization ticket stapled to a package, and the copy of the table of contents' first bytes that bsdtar leaves, are not counted | Something was appended to the archive, and the caller should hear of it (DR-3). Signed and stapled packages are what Apple's tools write, so they must open under `STRICT` |

**Limits on the table of contents**

| Guarantee | Why |
| --- | --- |
| The table of contents' stored and decoded sizes, as the header gives them, are checked against `ListingLimits.max_metadata_bytes` before any byte is decoded, and the files it lists count against `max_members` while it is parsed. Either raises `ResourceLimitError` at open, before any member is delivered | The header's sizes come from the archive and must not decide how much memory the open takes (DR-9). The public docs promise that XAR checks the limits before it gives any member |
| A table of contents that declares a document type raises `CorruptionError`, so no XML entity is ever expanded | Entity expansion turns a few bytes into gigabytes and can name outside files; XAR writers never declare a document type (DR-9) |
| A table of contents shaped to make the XML parser hold far more than its size (a tag of a huge number of attributes, deep nesting, or a text encoding that hides such a tag from the scan) raises `CorruptionError` at open | The parser builds a tag's attributes before any check can weigh them, and keeps a frame for each open element, so `max_metadata_bytes` alone does not bound the memory (DR-9). The tag bound is a maintainer ruling (§2, Open) |

**Installer packages (`PKG`)**

| Guarantee | Why |
| --- | --- |
| A XAR named `.pkg`, `.mpkg` or `.xip` (in any case) opens as the format `"pkg"`: each payload is replaced by the files of its CPIO, under a folder of the payload's name (`app.pkg/Payload/...`), and every other XAR member is listed as it is. [Payload rules](#payload-rules) has which members are payloads and when one is listed as a file instead | This is the tree `pkgutil --expand-full` unpacks, so a caller sees what a package installs and its scripts in one listing |
| `format="xar"` reads the same file as a plain XAR, each payload one file | A caller who wants a payload whole, to hand to another tool, can have it. An explicit `format=` is the caller's override of detection |
| Without a package extension, a XAR is a package when the start of its table of contents names a `Distribution` or `PackageInfo`, or both `Content` and `Metadata`, unless its name ends in `.xar` | A package downloaded into memory has no name, and should open as what it is. A `.xar` name is the caller's statement that it is a plain XAR |
| A payload compressed with gzip or pbzx, or not compressed, needs `archivey-package-formats` and no third-party library | These are the forms `pkgbuild`, `productbuild` and Xcode write |
| Listing reads through every payload and decodes the compressed ones, and the cost receipt says `REQUIRES_DECOMPRESSION` and `SOLID` access for every package. That is the most it can cost: an uncompressed payload needs only a scan, and a package with no payload lists from its table of contents. In one payload, `stream_members()` and `extract_all()` decode it once | A caller can tell before listing that a package is costly, and an in-order pass does not pay once per file (DR-10) |
| A payload whose XAR checksum is in a style archivey computes (Checksums, above) is checked as the listing reads it; a mismatch raises `CorruptionError`. Files from a payload have nothing in `member.hashes`; the other XAR files keep their XAR checksum there | The CPIO stores no checksum of its own, so the payload's is the only check on those files (DR-1). The archive picks the style, so this holds only for the styles archivey computes, as for any XAR file |
| A payload's files stay in the payload's folder, through hard links and the payload's symlinks, and no other member lands in that folder. A package that would break this raises `CorruptionError` during the listing. [Payload rules](#payload-rules) has the exact conditions | A caller who extracts a package, or writes files from `stream_members()`, must not have one member overwrite or write through another (DR-18) |

## 1. Shape

From Apple's `xar` sources (`include/xar.h.in`, `lib/archive.c`) and libarchive's
`archive_read_support_format_xar.c`:

- **Header**, big-endian, 28 bytes or more: `xar!`, its own size, version 1, the TOC's
  compressed and decoded sizes (64-bit each), and the checksum algorithm (0 none, 1
  SHA-1, 2 MD5, 3 named: the name follows the fixed header, NUL-padded; Apple's 3, with
  no name there, is SHA-256, and its 4 SHA-512).
- **TOC**, zlib-compressed XML: `<xar><toc>`, an optional `<creation-time>`, the TOC
  `<checksum style=…>` with the heap `<offset>` and `<size>` of the digest, and the
  `<file id=…>` elements, a directory's files nested inside it.
- **Heap**, right after the TOC: the TOC's digest (usually at offset 0), then file data.

Each `<file>` holds `<name>`, `<type>` (`file`, `directory`, `symlink`, `hardlink`,
`fifo`, `character special`, `block special`, `socket`), `<link>` for a symlink's target,
`<mode>` (octal), `<uid>`, `<gid>`, `<user>`, `<group>`, the times as
`YYYY-MM-DDTHH:MM:SS[.fff]Z`, and for one with data a `<data>` with `<length>` (stored),
`<offset>` (in the heap), `<size>` (decoded), `<encoding style=…>` and the two checksums.

Encodings: `application/octet-stream` (stored), `application/x-gzip` (a **zlib** stream,
not gzip), `application/x-bzip2`, `application/x-lzma` (LZMA Alone) and
`application/x-xz`.

## 2. The pipeline here

### 2.1 Identify

`xar!` at offset 0. Then the table of contents says whether the archive is an installer
package:

- **Detection.** XAR magic is refined to `PKG` (`ReadBackend.MAGIC_REFINEMENTS`) by the
  rule in [Guarantees](#guarantees). On a source that can seek, detection reads up to
  the first 64 KiB of the stored (compressed) table of contents for this, past the 4 KiB
  near window when the table is longer, and decodes at most 256 KiB of it. A
  forward-only source (a pipe) gives the check only what detection already holds, so a
  signed package there is answered `XAR`: waiting on the pipe could hold detection, and
  a package cannot be opened from a pipe in any case (`StreamNotSeekableError`). The
  extra read happens on XAR magic only: a signed package or `.xip` puts its certificate
  chain (`<signature>`, `<x-signature>`) before the first `<file>`, and base64
  certificates hardly compress, so the names often lie past the near window.

### 2.2 Open and list

- **Open.** The header's TOC sizes, stored and decoded, are checked against `max_metadata_bytes` before any byte
  is decoded; the TOC is decoded with a cap of that size plus one and must end exactly
  there. Before expat sees it, a TOC holding a NUL byte is refused with `CorruptionError`:
  expat switches to UTF-16 by itself at a BOM, a UTF-16 character can hold the bytes of
  `<`, `>` or a quote, and the scan below reads bytes, so a UTF-16 TOC could hide a long
  tag from it. Every UTF-16 document holds a NUL and no UTF-8 one does; Apple's xar and
  the other writers emit UTF-8. Then one regex pass (`_LONG_TAG`) refuses with `CorruptionError` any
  tag of more than 65 536 pieces, a piece being one character outside quotes or one whole
  quoted value: expat builds a tag's whole attribute dict before any handler runs, so a 13 MB
  TOC of one element with millions of attributes took 1.67 GB, beyond the TOC byte cap
  (maintainer ruling, 2026-11-11). The pass costs about a tenth of a listing. Expat parses
  it in one call with a `StartDoctypeDeclHandler` that raises: entity declarations only
  exist inside a document type, so none is expanded. The parser keeps
  one frame per open `<file>`, reserves the entry's slot when the element opens (so a
  directory is listed before its files) and computes its path when its `<name>` closes,
  from the enclosing frame's. A second `<name>` with the same text is the same name: Apple's
  productbuild writes each top-level file's name twice (seen in the Node.js, GitHub CLI and
  Miniconda installers), and bsdtar 3.7 joins the two into `DistributionDistribution`. A second
  name that differs raises `CorruptionError`. `max_members` is checked as each `<file>` opens. The TOC
  digest is then checked over the compressed TOC bytes, as Apple's `xar` computes it.
- **Numbers.** An offset, length, size, mode, uid or gid is ASCII digits (octal ones for
  a mode), with any white space around them dropped. Python's `int()` would also read a
  sign, underscores (`1_0`), a base prefix and the digits of other scripts, where xar's
  `strtoull` stops at the first such character: one file would then give different bytes
  in the two tools (DR-6). A data or checksum number that is anything else raises
  `CorruptionError` at open, and a mode, uid or gid that is anything else is left
  `None`.
- **Name codec report.** A base64 name is decoded one component at a time, and
  `raw_name` is the joined path, so `name_encoding` (and `MEMBER_NAME_FALLBACK_ENCODING`)
  is the codec of the deepest component of the member's name that went through the
  fallback, tracked as the TOC is parsed; a plain-text component goes through none. Under a
  fallback that does not read every ASCII byte as ASCII (UTF-16, UTF-7) that can differ
  from the codec for the whole path.
- **Hard links.** Apple's `xar` and bsdtar mark the entry that holds the data
  `<type link="original">hardlink</type>` (listed as a `FILE`) and every other name
  `<type link="ID">hardlink</type>`. bsdtar can write a link before its original, so a
  link whose id is not listed yet waits and is yielded right after it: hard links name an
  earlier member. A link to an id nothing holds raises `CorruptionError` at the end of
  the listing.
- **Unknown types.** A type the format does not define is a readable `FILE` when it has
  data and `OTHER` otherwise, with `MEMBER_TYPE_UNKNOWN` (DR-25).
- **Where the archive ends.** After the furthest range the TOC names in the heap: the
  TOC checksum, a `<signature>` or `<x-signature>`, a file's data or an extended
  attribute. Two things may follow. `xcrun stapler` appends a notarization ticket
  between two 16-byte trailers that start with `t8lr` (layout from apple-codesign's
  `stapling.rs`, checked on a python.org installer); up to 16 tickets of up to 1 MiB
  each are skipped, and so is zero padding after the last one.
  libarchive's writer copies as many bytes too many as the TOC checksum has (16 for MD5,
  20 for SHA-1), and they are the first bytes of the compressed TOC; exactly those are
  skipped. Seen with bsdtar 3.7.2, and in every archive of
  `tests/fixtures/external/xar_bsdtar`.
- **Ranges that say where the heap ends.** Only those of `<data>`, `<checksum>`, `<ea>`,
  `<signature>` and `<x-signature>`. Reads use only a `<file>`'s `<data>` and the TOC's
  own `<checksum>`, and raise when one runs past the end of the file. Any other range
  that does is left out: it would hide what is appended, unnoticed.

#### Installer packages (`PKG`)

`archivey_package_formats/pkg.py`: a `PkgHandler` and a `PkgReader` that subclasses
`XarReader`. §3 says how the packages are laid out.

- **Listing.** Payloads are found from the table of contents, before anything is
  listed, and each is replaced by its CPIO's files, the layout `pkgutil --expand-full`
  writes. [Payload rules](#payload-rules) below has the exact conditions, and [Why the
  payload rules are what they are](#why-the-payload-rules-are-what-they-are) the
  reasons. The format is told from the payload's first bytes, after its XAR encoding.
  The CPIO is read through `ReaderContext.open_nested(under=)`, so listing decodes every
  payload, and core holds the folder border for names, hard links and the payload's
  symlinks. The payload's XAR checksum is computed as the listing reads it, the rest of
  the payload drained after the CPIO ends.

#### Payload rules

Part of the guarantee: the [Guarantees](#guarantees) rows on installer packages link
here. Each rule is stated once, here.

1. A **payload** is a XAR `file` with data named `Payload` or `Scripts`, at the top or
   inside one top-level folder (`app.pkg/Payload`), or named `Content` at the top. The
   same names anywhere else are plain files.
2. A name that starts with a drive (`C:`), or that has a part, split at `/` or `\`,
   that is empty, `.` or `..`, names no payload: the member is the file it is.
3. A payload whose data, after its XAR encoding, starts as gzip, pbzx or a CPIO (`0707`)
   is expanded. One that starts otherwise, one stored with a XAR encoding archivey does
   not read or the configuration turns off (`FormatPolicy`: a codec, or an xz filter
   such as BCJ), and one whose first CPIO header cannot be read is listed as the file it
   is. Reading a payload listed for its XAR encoding raises `UnsupportedFeatureError`.
4. A payload that fails after its first CPIO member raises, since files are already
   listed.
5. An expanded payload's files are listed under a folder of the payload's name
   (`app.pkg/Payload/Applications/...`); the CPIO's `.` is that folder.
6. A payload's XAR checksum in a style archivey computes (MD5, SHA-1 or SHA-2) is
   checked over all its bytes; a mismatch raises `CorruptionError` once the listing has
   read that payload. A payload whose checksum has another style, or no style, expands
   unchecked, with the `DIGEST_UNVERIFIABLE` report any such XAR file gets (it names the
   payload, which the listing does not show). A payload with no checksum expands
   unchecked, with no report.
7. A payload file whose name leaves the payload's folder (`../Bom`,
   `a/../../Scripts/x`), or a hard link whose target does, raises `CorruptionError`.
8. A payload file under one of the payload's own symlinks raises `CorruptionError`,
   wherever the symlink points (`l -> ..`, then `l/Bom`; also `l -> a`, then `l/x`). The
   symlink itself lists.
9. A XAR member that is not a payload and would land in a payload's folder, compared as
   extraction compares names (`extracted_segments`, folded with `collision_key`, so
   `PAYLOAD/x` lands in `Payload/`), raises `CorruptionError`, whether the table of
   contents lists it before the payload or after.
10. Two payloads at one folder, or a payload inside another payload's folder, raise
    `CorruptionError` before any member is listed.

#### Why the payload rules are what they are

- **Where payloads are (1, 2).** These are the places `pkgbuild`, `productbuild` and
  Xcode put them, as §3 lists. Rule 2 keeps `open_nested(under=)` to a folder
  that is one: a name like `../Payload` stays a file, which the listing's name checks
  then refuse or rewrite.
- **Listed as a file rather than refused (3).** A payload archivey cannot expand is
  still a file of the package, and listing it keeps the rest of the package readable, as
  `format="xar"` would. A failure after the first member cannot fall back
  (4): the files are already delivered.
- **The checksum (6).** The CPIO stores none, so the payload's XAR checksum is the only
  check on its files; the drain makes the digest cover bytes the CPIO left unread.
- **The border (7 to 10).** A payload file that left its folder would replace another
  member of the package. Archivey's extraction refuses a path through a symlink it
  created, but a caller writing files from `stream_members()` would write through it, so
  the listing holds the border, as a `.deb` does. Core checks a payload's own names,
  hard links and symlinks (7, 8). A file under a symlink that stays inside the folder is
  refused too: where it lands would depend on whether the caller extracts the symlink,
  and so on which members they select. pkg knows every payload folder from the table of
  contents before it lists anything, so it refuses any other member that could land in
  one (9). Another payload is such a member too, since each payload's symlinks are
  checked against its own files only (10).

### 2.3 Member data

- **Data.** Stored data is a view of the heap and must be as long as its size; encoded
  data goes through archivey's codecs (`ReaderContext.decompress(..., one_stream=True)`)
  with the decoded size, so archivey's decoder limits and length checks apply. A
  member's data is one stream: any byte after its end, a second zlib stream, junk or
  zeros, raises `CorruptionError`, as in a ZIP member, where a `.zz` file only reports
  it as trailing data. The official readers disagree (§3): on macOS, Apple's `xar`
  writes the first stream and ignores the rest, and bsdtar hangs. On Linux, libarchive
  failed on a 24 MiB member ("XAR decompressor made no progress"). Under `rapidgzip`,
  which decodes every zlib stream as one, the Adler-32 at the end covers only the last
  stream, and the second decode that mismatch starts finds the first stream's end and
  raises; only a forged last trailer that matches every stream gets past (`gzip.md` §5).
  A bzip2 or LZMA Alone member is one stream too, as Apple's `xar` writes it and
  libarchive reads it (it ends its decoder at the first stream's end), so a further
  stream is refused, where a `.bz2` or `.lzma` file reads it on. xz keeps its further
  streams and stream padding, as in a ZIP xz member: the xz format defines its data as
  one or more streams. The extracted checksum is `member.hashes`, and the verifying
  stream checks it (`hashlib.new(..., usedforsecurity=False)`, so a FIPS OpenSSL still
  computes MD5 and SHA-1).
- **Shared heap data.** Several files may name one heap range: `xar --coalesce-heap`
  stores identical files once. Each is read as its own member, and each counts in the
  archive-wide ratio, so a TOC of many files over one range stops at `max_ratio` times
  the archive's size, on extraction and on `open()` reads. ZIP and CAB refuse
  overlapping members as damage; XAR cannot, since a writer makes them.
- **A file of an installer package.** `open_member` opens the payload again and calls
  `open_nested`, which yields the one span asked for ([an archive inside the
  archive](../topics/plugin-interface.md#2-an-archive-inside-the-archive)). The adapter
  mutes the inner reader's reports on the way, since the listing delivered them, and
  parks the inner walk when the member's stream closes, so `extract_all` and
  `stream_members()` read each payload once more, not once per file.
- **pbzx** (`archivey_package_formats/pbzx.py`, the stream format `"pbzx"`). `pbzx`, a
  64-bit chunk size (Apple writes 16 MiB), then per chunk a 64-bit decoded size, a
  64-bit stored length and the bytes: stored when the two sizes are equal, else one xz
  stream. A chunk shorter than the chunk size is the last, as the `pbzx` tools read it;
  a stream whose size is a multiple of the chunk size ends with the input. Each xz chunk
  decodes under `max_decoder_memory` (`new_capped_decompressor`) and notes the
  dictionary its first block declares to the usage record (`declared_memory.noting`), as
  plain xz does, so an archive read inside pbzx output gets the cap less it. Nothing is
  held whole.

### 2.4 Extract

Nothing here is format-specific. `OTHER` members (devices, FIFOs, sockets) are not
created.

### 2.5 Write

Not shipped.

## 3. In the wild

- **Installer packages.** A component package (`pkgbuild`) holds `Bom`, `PackageInfo`,
  `Payload` and often `Scripts`; a product archive (`productbuild`) holds a
  `Distribution` and one folder per component (`app.pkg/`) with those inside. A `.xip`
  holds `Content` and `Metadata`. `Payload` and `Scripts` are odc CPIOs, gzip-compressed
  (older packages, and `Scripts` today) or pbzx (`Payload` since about 10.10); `Content`
  is a pbzx CPIO.
- **bsdtar** (libarchive) can write a hard link before its original, and copies some
  bytes of the table of contents to the end of the file (§2.2). 7-Zip cannot list its
  archives.
- **Notarized packages** have a ticket after the archive (§2.2), and signed ones a
  certificate chain ahead of the first file (§2.1).

**What Apple's `xar` and bsdtar do with more than one stream.** They are compared by
hand: `scripts/investigations/xar_multistream_oracle.py` writes one-file archives whose
member holds one stream, two streams, or a stream followed by junk or zeros, for each
encoding, and extracts them with all three readers. The manual `xar-oracle` workflow
runs it on macOS, which ships both tools. On 2026-11-11 (Apple `xar` 1.8dev, bsdtar
3.5.3 with libarchive 3.7.4):

- Apple `xar` decodes only the first gzip or bzip2 stream and ignores the rest without
  an error, even when the declared checksum covers both streams. It cannot read xz (it
  writes the raw bytes) or LZMA ("not compiled in").
- bsdtar reads every xz stream and the stream padding, as archivey does, and ignores
  junk after an xz stream. It hangs on any byte after a gzip stream and fails on any
  byte after a bzip2 or LZMA stream.
- archivey refuses every byte after a gzip, bzip2 or LZMA stream (§2.3), and junk after
  xz.

## 4. Threat surface

Names, sizes and counts are archive-controlled, as in any format, and go through the
shared limits and extraction rules ([`threat-model.md`](../threat-model.md)). What is
XAR's own is that its index is compressed XML:

- **Memory.** The index's sizes are checked before a byte is decoded, and tags with very
  many attributes are refused before expat builds them (§2.2).
- **XML entities.** A document type is refused, so no entity is ever expanded, and none
  is fetched.
- **Two encodings of one text.** A UTF-16 index is refused, since the scan for long tags
  could not see into it.
- **One stored range, many files.** Each counts toward the archive's ratio (§2.3).
- **A payload of a package that reaches into the rest of it** is refused
  ([Payload rules](#payload-rules) 7 to 10).

## 5. Sharp edges

| What you see | Where | More |
| --- | --- | --- |
| A file reads with `DIGEST_UNVERIFIABLE` | **archivey** | Its checksum has a style archivey does not compute (At a glance, Checksums). When the checksum names no style, the cause is the file: no reader could check it |
| Bytes after a gzip, bzip2 or LZMA stream make a member fail, and Apple's `xar` extracts it | **archivey** | Apple's tool drops them without a word (§3) |
| A signed or stapled package opens with no word about the signature | **archivey** | It is not checked (At a glance) |
| Listing a package takes as long as decompressing it | **format** | The files are in compressed CPIO payloads; `format="xar"` lists the payloads as they are (§2.2) |
| A package read from a pipe can be named `XAR` | **archivey** | Detection does not wait for more of a pipe; neither can be opened from one (§2.1) |
| Extended attributes and Finder information are missing | **archivey** | Not read (At a glance) |

## 6. Decisions

- **A format of its own for packages:** the payloads are listed as a `.deb`'s tars are,
  and `format="xar"` keeps the view of the plain XAR.
- **Refuse an index with a tag of more than 65 536 pieces.** The limit on the index's
  size does not hold expat's memory.
- **One stream for each member**, xz apart, whose format allows several (§2.3).
  Apple's `xar` drops what follows without a word, and archivey says so.
- **Files that share stored bytes are read**, where ZIP and CAB refuse them as damage: a
  real writer makes them.
- **An unreadable payload is listed as a file**, not refused
  ([why](#why-the-payload-rules-are-what-they-are)).

## 7. Open questions

- **How a real `pkgbuild` package reads.** None is committed as a fixture. The tests
  build theirs, and real installers were only checked by hand. One small package that
  may be redistributed would answer it.

## 8. Verify

```bash
./scripts/test.sh packages/archivey-package-formats/tests/test_{xar,pkg,pbzx}.py
```

`tests/fixtures/external/xar_bsdtar` holds five archives that bsdtar wrote, one for each
compression. Everything else (each encoding and checksum, hard links in either order,
base64 names, packages, pbzx streams) is built by `tests/xar_util.py` and
`tests/pbzx_util.py`. The Atheris target `xar` opens mutated bsdtar archives. No second
reader runs in the test suite, since 7-Zip cannot list bsdtar's archives; the comparison
of §3 runs by hand, with the `xar-oracle` workflow.

## 9. References

- Apple's `xar` sources: `include/xar.h.in` and `lib/archive.c`.
- libarchive's `archive_read_support_format_xar.c`.
- apple-codesign's `stapling.rs`, for the notarization ticket.
