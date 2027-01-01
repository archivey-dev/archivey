# LHA

Current maintainer truth for LHA (also called LZH): what LHarc, LHA for DOS, UNLHA32,
LHa for UNIX, Amiga LhA, LHARK, PMarc and LArc write. An LHA archive is a run of members,
each a header and then its data, ended by a zero byte. There is no index, and each member
is compressed on its own. The reader is written against `archivey.formats` and ships in
[`archivey-legacy-formats`](../../packages/archivey-legacy-formats/README.md), a package
of archivey's own that `[recommended]` installs. Without it archivey still recognises an
LHA archive, behind a self-extracting stub too, and refuses it with
`pip install archivey-legacy-formats`.

## At a glance

| | |
| --- | --- |
| Read | Yes. `archivey_legacy_formats/lha.py`, a `LhaHandler` (`IndexedFormatHandler`) and a `LhaReader` (`IndexedReader`), named by the package's `archivey-manifest.toml` |
| Write | **Not shipped.** archivey writes ZIP, TAR and some single-file formats ([`topics/writing.md`](../topics/writing.md)) |
| Source | A file or a stream that can seek, from its start or behind a self-extracting stub (§2.1). Not a pipe, for now: the listing seeks past each member's data to the next header |
| Listing cost | Header by header, one read per header and a seek past the data |
| Access cost | `DIRECT`: each member is its own stream |
| Dependencies | None but archivey. Every method through the package's `lzh_decoder.py` and `lharc_decoder.py`, in Python; with archivey-speedups, its `lzh` kernel (`speedup("lzh")`) decodes the same bytes in Rust |
| Encryption | None in the format |
| Name encoding | Bytes. UTF-8 first, then `fallback_encoding`, then escaped, as in every format |
| Checksums | A CRC-16/ARC of each member's data, checked by the read; an 8-bit header sum (levels 0 and 1) or a header CRC-16 (the common record, levels 1 to 3), checked when the header is read |
| Refuses | Methods it does not decode, when read; a header level past 3; a pipe, with `StreamNotSeekableError` |
| Contract | [Guarantees](#guarantees) below, with the tests in §8 |

Not here, though a reader might look for it: PMarc's `-pm1-` and `-pm2-`
methods are not decoded; MacLHA's resource fork, when the member has a data fork too, is
dropped as lhasa drops it; multi-volume archives (a `0x39` record) are
not joined; OS/2 extended attributes and MorphOS LhA's comment record (`0x71`) are not
read, as lhasa does not read them.

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The contract is these rows and the exact rules a row links to by name:
[Writer quirks](#writer-quirks) and [MacBinary rules](#macbinary-rules). A link to a
section for its reasoning does not make that section binding, so the rest of §2
describes how the reader behaves today and may change, as does anything else on this
page. Rows also promised in the public docs (`docs/formats.md`, LHA, and its pipe and
self-extracting sections) change only together with that page. Behaviour every reader
shares (the reader API, `format=` spellings, detection and its self-extractor scan,
`fallback_encoding`, limits, extraction rules) is not repeated here: in particular, a
forced `format="lha"` opens the archive detection finds, by the detection
rules, not by a rule of this page. The tests in the files §8 names explore each row's
cases.

**Reading an archive**

| Guarantee | Why |
| --- | --- |
| Header levels 0 to 3 are read. The listing has one member per header, in the order the headers sit in the file, up to the end byte or the end of the file | These are the levels LHA writers produce, level 3 last (LHA for OS/2). The format has no index, so the file's order is the only order a member has (§1) |
| Stored members (`-lh0-`, `-lz4-`, `-pm0-`) are read, and `-lh1-`, `-lh4-` to `-lh7-`, `-lhx-`, `-lk7-`, `-lzs-` and `-lz5-` are decoded, with no optional dependency | No Python library archivey could rely on reads LHA (`lhafile` decodes only `-lh0-` and `-lh5-` to `-lh7-`, and a 64-bit size record makes it allocate gigabytes), so archivey has its own decoders (§2.3) and needs none. These methods cover every member of lhasa's and libarchive's LHA test archives except PMarc's |
| A member of any other method (`-lh2-`, `-lh3-`, `-pm1-`, `-pm2-`, or an id archivey does not know) is listed like any other member, and reading it raises `UnsupportedFeatureError` | Why these are left out: `-lh2-` and `-lh3-` are experimental methods from LHA 2's development, which lhasa does not decode and no archive in the test corpora uses; PMarc's `-pm1-` and `-pm2-` are CP/M-era methods, rare in the corpora (7 of the 224 archives lhasa reads) and about 1 300 lines of decoder in lhasa, so they wait until someone asks. Listing such a member and refusing its read lets the caller see the whole archive and tell "needs another tool" from damage (DR-4) |
| Opening with `open_pipe()` raises `StreamNotSeekableError` at the open | Not a limit of the format: each header gives its member's stored size, as a TAR header does, so a forward reader could work. The reader was written against the indexed reader API, whose listing seeks past each member's data, and a forward reader (the sequential API that deb uses) was left until someone asks for it. Until then the error is the documented one, and the public docs tell callers to copy the source to a file or `io.BytesIO`. Reading from a pipe later would relax this row, not break a caller |
| The reported costs follow the shared cost model. Today: `REQUIRES_SCANNING` listing (one header at a time) and `DIRECT` access (each member is its own stream, opened in any order) | Callers choose between a pass and lookups by these values. Each member is compressed on its own (§1), so reaching one never decodes another |

**Names and metadata**

| Guarantee | Why |
| --- | --- |
| A member's name is its directory record and its name joined with `/`. `0xFF` and `\` separate parts. `\` is found after the name is decoded, so a `fallback_encoding="cp932"` character whose second byte is `0x5C` stays whole | DOS writers separate parts with `\`, and the directory record with `0xFF`. The public docs tell callers to read Japanese archives with `cp932`, and splitting the bytes first would cut those names |
| `modified` is the Unix mtime, in UTC, when the header stores one, and the DOS time, naive, when it does not. A Windows timestamps record (`0x41`) adds `created` and `accessed` | A DOS time is local time with no zone, so it stays naive, as in every format that stores one (DR-5). A Unix time counts from a fixed instant in UTC, so it stays aware |
| `mode`, `uid`, `gid`, `uname` and `gname` are set when the header stores them. `create_system` is the system the OS id names: `UNKNOWN` for an id archivey does not map, `None` when the header has no OS id | Callers restore or show ownership and permissions from the fields every format fills, not from LHA records (DR-5) |
| `extra["lha.method"]` and `extra["lha.header_level"]` are set on every member, and `extra["lha.os_id"]` when the header has an OS id | The method says why a member cannot be read; the raw OS id keeps what `create_system` cannot name. The keys are documented in `MemberExtra` |
| A comment record (`0x3F`), or an Amiga file note after a NUL in a level 0 or 1 name, is `member.comment`; the note, when the member has both. The name ends at the NUL | Callers find the note where every format puts a member's comment (DR-5), and a level 0 or 1 name does not carry the note as part of it |
| A `-lhd-` member is a `DIRECTORY`, or a `SYMLINK` when its mode says symlink, with the target after the first `\|` of its stored name. A symlink with no `\|` is listed with no target and `SYMLINK_TARGET_UNAVAILABLE` | The type comes from the field the format uses for it (DR-25). A missing target is reported, never guessed (DR-1) |
| Where writers disagree on what a header means, it is read as lhasa reads it. [Writer quirks](#writer-quirks) has the exact cases | lhasa (Debian's `lha`) is the reader this page takes as the reference for the format (§1). Following it where the writers split means an archive lhasa reads, archivey reads the same |

**Checksums and damage**

| Guarantee | Why |
| --- | --- |
| A member read to its end has its data checked against the stored CRC-16. A mismatch raises `CorruptionError`, at the point the shared rules for a failed check give. A match sets `verified` to `Verification.CHECKSUM` | Bytes that differ from the archive's record must not pass as the member (DR-1) |
| A header that has a level past 3, or a name or extended header that runs past it, raises `CorruptionError` when the listing reaches it | A header that does not hold together cannot say where the member's data is, so no member is made from it (DR-1) |
| A header that fails only its 8-bit sum (levels 0 and 1) or its common-record CRC-16 is read from its fields, and the listing goes on where its stored size points when a header that passes its own check is there, or the end byte with only padding after it to the end of the file. The member is listed, each read of it reports `MEMBER_HEADER_DAMAGED`, and the listing ends in `CorruptionError` naming the first such header. When nothing there confirms the size, the listing raises at the damaged header | One damaged byte in a header should not cost the members after it (DR-2): TAR and RAR resume the same way, under the shared rule for members listed from a damaged header. The header after it confirms the size, and the member's own CRC-16 still checks its data, but nothing checks its name, type or times, so each read reports it and `STRICT` refuses that member alone |
| A level-3 header over 1 MiB, or level-1 extended headers over 1 MiB together or longer than the member's stored size, raises `CorruptionError` before they are read | A damaged size field must not decide how much memory a header read takes. The cap is far above what a real header needs (DR-9) |
| A member whose data runs past the end of the source raises `TruncatedError` when the listing reaches it | The cut is found where it is, so a caller can fetch the file again (DR-4), and the members before it are delivered (DR-2) |
| A decoded member stops with `CorruptionError` at damage the decoder can see in the stream: a code length over 16 bits, a code table that over- or underfills its code space, a symbol past its table, a match from before the start of the window. A stream that ends before its data does raises `TruncatedError` when read | The CRC-16 is checked only at the end of the member, so refusing damage where it is found keeps bytes decoded from it from reaching the caller first (DR-1). The split between cut and damaged is the resume hint (DR-4) |

**The end of the archive**

| Guarantee | Why |
| --- | --- |
| An archive with no end byte after its last member lists every member and reports `ARCHIVE_EOF_MARKER_MISSING` with `expected_marker="end_of_archive_byte"` | The member data is whole, so the missing marker is damage outside it: a diagnostic, refused only under strict (DR-3) and by `extract_all(on_problem="discard")` ([Extraction](../topics/extraction.md)) |
| An archive that is only the end byte, with or without padding after it, is a valid empty archive: it lists no members and reports `EMPTY_ARCHIVE`, whether forced `format=` or the `.lzh` or `.lha` extension chose LHA. A file with no bytes raises `TruncatedError`. A file whose first byte is zero but whose bytes 2 to 6 are a method (a level-2 header whose size has a zero low byte, left unpadded) raises `CorruptionError` | No writer seen keeps one (LHa for UNIX deletes an archive it would leave this way), but lhasa and LHa for UNIX both list it as empty, with no error (DR-6), and an empty archive is legitimate in every format. A file with no bytes has not even the end byte, and an empty ZIP, TAR or 7z file raises `TruncatedError` too (DR-5). Bytes that name a method are a header, so reading them as no members would hide one (DR-1) |
| `0x00` and `0x1A` bytes after the end byte are padding and report nothing | Zero padding is silent (DR-3), and `0x1A`, the CP/M and DOS end-of-file byte, is what tools of that time padded a file to a record with (DR-6) |

**MacLHA members**

| Guarantee | Why |
| --- | --- |
| A member that passes the [MacBinary rules](#macbinary-rules) reads as its data fork, or as its resource fork when the data fork is empty. `size` is that fork's length, and `extra["lha.mac_type"]` and `extra["lha.mac_creator"]` are the Finder type and creator. Any other member reads whole | The public docs promise MacLHA files read as lhasa reads them: a Mac file's contents, not a MacBinary wrapper a modern system cannot use |
| For such a member, the CRC-16 is still checked over every decoded byte, the dropped ones too. The whole decoded size counts against `max_ratio` before the member is opened | The CRC covers bytes the caller never sees, and damage there is still damage (DR-1). The dropped bytes cost the same to decode as the ones returned (DR-9) |

**Self-extracting archives**

| Guarantee | Why |
| --- | --- |
| An archive behind a DOS, Windows, Amiga, Atari ST or X68000 self-extractor is read, from its first header | The public docs list these stubs. The program is never run, and the caller gets the archive it carries |
| When a stub holds a smaller archive of its own (Amiga LhASFX keeps its usage text so), and a later archive ends the file, the later one is read. When the stub's archive is the only one, it is read, with what follows it reported as `ARCHIVE_TRAILING_DATA` | The archive a caller handed over is the one that ends the file. A stub's own archive is still an archive, and the trailing bytes are reported as for any format (DR-3) |

## 1. Shape

From lhasa's `lha_file_header.c` and `ext_header.c` (the reference here) and the LHA
header notes in jca02266's LHa for UNIX:

- **Level 0** (LHarc, LHA 1.x): a 1-byte header size (counting from byte 2), an 8-bit sum
  of the header from byte 2, the method (`-lh5-`, five bytes at offset 2), stored and
  decoded sizes, a DOS date and time, an attribute byte, the level (byte 20), a
  length-prefixed name and the data's CRC-16. LHa for UNIX and OS-9/68k append a 12-byte
  area: OS id `U` or `K`, a zero, a Unix mtime, then mode, uid and gid in the last six
  bytes. OS-9's own LHA appends a 22-byte area with its permissions.
- **Level 1**: level 0, then an OS id and the size of the first extended header. The
  extended headers follow the base header, outside its sum, and count in the stored size.
  They count in the stored size of a `0x42` record too, as LHa for UNIX reads it
  (`get_header_level1` takes them off after it has read the records).
- **Level 2**: a 2-byte size of the whole header, a Unix mtime in place of the DOS time,
  the CRC-16, the OS id and the extended headers, all inside the header. OS-9/68k LHA
  writes two bytes more than its size counts. A writer pads a header whose size has a
  zero low byte by one zero byte, so that it does not read as the end marker, and counts
  the pad in the size: the reader needs nothing special for it.
- **Level 3** (LHA for OS/2): level 2 with a 4 in the size field, a 4-byte header size and
  4-byte extended header sizes.

Each extended header is a type byte, a body and the next header's size (0 ends the
chain). The types read: `0x00` common (the header CRC-16), `0x01` name, `0x02` directory
(parts split by `0xFF`), `0x3F` comment, `0x41` Windows FILETIMEs (created, modified,
accessed), `0x42` 64-bit stored and decoded sizes, `0x50` Unix mode, `0x51` gid and uid,
`0x52` group name, `0x53` user name, `0x54` Unix mtime, `0xCC` OS-9 permissions. The
others are skipped, as lhasa skips them.

The methods: `-lhd-` a directory (or a symlink), `-lh0-`, `-lz4-` and `-pm0-` stored,
`-lh1-` LZHUF (adaptive Huffman, 4 KiB), `-lh2-` and `-lh3-` (experimental methods from LHA 2's
development), `-lh4-` to `-lh7-` the static-Huffman LZ77 of LHA 2 (windows of 4,
8, 32 and 64 KiB), `-lhx-` UNLHA32's 512 KiB window, `-lk7-` LHARK's (written as `-lh7-`
with OS id `' '`), `-lzs-` and `-lz5-` LArc's, `-pm1-` and `-pm2-` PMarc's.

## 2. The pipeline here

### 2.1 Identify

Magic is the method at offset 2: one of the sixteen methods above, `-lh0-` to `-pm2-`.
Five bytes, but a dash, two letters, a character and a dash at that offset rule out
nearly everything else. The extensions are `.lzh` and `.lha`; `.lzs` and `.pma` files
are found by the magic.

#### Self-extracting archives

An LHA self-extractor is a program with the archive after it: DOS `.COM` and `.EXE`
stubs (LHarc, LHA, LArc, PMarc), Windows (LHMelt's WinSFX, ExpLzh's DECLHA), the Amiga
(LhASFX), the Atari ST and the X68000. The archive is found by its first header, as
lhasa finds it, but with the shared SFX scan (`internal/sfx.py`): the method at offset 2
of a header is the needle, and `lha_member` (`internal/hint_checks.py`) reads the header
there and checks its layout and, in levels 0 and 1, its 8-bit sum, so a stub that names
the methods in its code is passed over. A level-2 or level-3 header's CRC-16 is the
reader's to check: an archive whose first header fails it is still found, and read with
the damage reported. Detection runs the scan behind an executable cue, and as the
leading-bytes scan when nothing else matched: a `.COM`, Amiga hunk or Atari TOS stub has
no cue. When byte 2 is not a method, archivey runs the same scan before it opens the
reader (`IndexedReaderAdapter._past_a_stub`), so a forced `format="lha"` reads what
detection finds.

Where lhasa skips the first header after the names `LHA-SFX` and `LhASFX V1.2,`, the
validator walks the members after the first instead: an archive that ends, with more
than padding after its end byte, before the file does is `VALID_SHORT`, and the scan
looks on. Amiga LhASFX keeps its usage text as such an archive inside the stub. The walk
stops after `_LHA_WALK_MAX` (8) members and then grades the candidate `VALID`, so a
decoy of nine or more members is taken: a window of valid headers makes each one a
candidate, and an unbounded walk from each costs time quadratic in the window. A next
header that does not read grades the candidate `DAMAGED`, so a stub header that passes
its 8-bit sum by chance loses to the real archive; opening still falls back to it.
ExpLzh's DECLHA stubs carry no decoy, and lhasa's skip passes over their real archive
(it lists nothing); archivey reads it.

The scan is archivey's, not the package's: the row for LHA in core's hint table
(`internal/format_table.py`, `behind_stub` and `stub_validator`) turns it on, so a
self-extractor is recognised the same with the package and without it. The format API
gives a reader no start offset: `IndexedReaderAdapter` hands it the archive as its whole
source (`ReadBackend.open_read`'s promise), and the reader asks
`ReaderSource.file_offset` where that starts for the offsets in its messages. A manifest
cannot declare a stub scan, and an outside plugin's format still refuses an offset.

### 2.2 Open and list

`LhaReader.__init__` reads the first header, so a file that is not LHA fails at open; a
file that starts with the end byte opens with no first header, unless bytes 2 to 6 name
a method (the row on empty archives in [Guarantees](#guarantees)). Then `iter_members`
reads each header, yields the member and reads the next header after the member's data,
until a zero byte or the end of the file.

Each header is checked as it is read, with the checks [Guarantees](#guarantees) lists
under Checksums and damage. The common record's CRC-16 is computed over the whole
header with the CRC field zeroed. Whether a member's data runs past the file is known
from the source's size, or, when it cannot be had cheaply, by reading the member's last
byte.

#### Writer quirks

**This subsection is part of the guarantee** "where writers disagree, a header is read
as lhasa reads it" ([Guarantees](#guarantees)): each numbered case is a promise, and a
change to one needs the decision a Guarantees row needs. This is the one place that
lists them.

1. A level-1 `-lh7-` member with OS id `' '` is LHARK's, and is read as `-lk7-`.
2. An Amiga `-lh0-` member with no name and size 0 is a directory, named by its
   directory record.
3. An OS-9/68k level-2 header is two bytes longer than its size field says.
4. OS-9/68k's mode field and OS-9's permissions (the `0xCC` record, or level 0's 22-byte
   area) become a Unix mode: the owner's `rwx` from OS-9's owner bits, group and others
   from its public bits, `0x80` a directory.

Names: the parts join and split as the names row in Guarantees says. A symlink's
`raw_name` keeps the stored bytes before the `|`. The invalid DOS time of a header is
`None` with `MEMBER_TIMESTAMP_INVALID`, as in every format.

The end: after the end byte, the reader looks at the next 64 KiB for bytes other than
padding, and reports them as `ARCHIVE_TRAILING_DATA`.

`create_system` maps the OS id: `M` FAT, `2` OS/2, `U` Unix, `A` Amiga, `m` Macintosh,
`w` VFAT, `W` NTFS, `C` CP/M, `a` Atari ST, `' '` LHARK on DOS; others `UNKNOWN`.

#### MacBinary rules

MacLHA (OS id `m`) stores a Mac file as a MacBinary file, a 128-byte header (name,
Finder type and creator, fork lengths, Mac times) and then the data and resource forks,
padded to 128 bytes. The header has no magic, so the listing follows lhasa's
`macbinary.c` to tell one from a file that only starts like one.

**This subsection is part of the guarantee** on MacLHA members
([Guarantees](#guarantees)): each numbered rule is a promise, and a change to one needs
the decision a Guarantees row needs. This is the one place that lists them. A member
passes when all hold:

1. It is a `FILE` with OS id `m`, so a level-0 member, which has no OS id, never passes.
2. Its size is 128 bytes or more, and in its first 128 decoded bytes the version and
   reserved bytes are zero.
3. The name there is the member's own name: the last part of it, zero-padded to 63
   bytes.
4. The fork lengths plus 128, rounded up to a multiple of 128, are the member's size.
5. The modification time there is within 14 hours of the header's, a DOS time being
   read as UTC for this comparison.

Rule 5 allows for a time zone, since a Mac time is local. Rules 3 and 5 are what keep an
archived MacBinary file, which rarely matches both, whole. The check costs one decode
of 128 bytes per `m` member at listing (`LzhReads.read_head`), plus the decoder's
window, filled with spaces before the first byte: 1 MiB for `-lhx-`, 128 KiB or less
for the other methods. A member that fails to decode there is left as it is,
and its read fails as before. The decoded bytes count toward `max_nest_decoded_bytes`,
as the bytes a read drops do.

### 2.3 Member data

A stored member is a view of its data. An LZH member is decoded by `LzhDecoder`, which
reads the data 64 KiB at a time. Both check the CRC-16 as the read reaches the end, so a
member read whole is `Verification.CHECKSUM`. A MacBinary member is read through
`_MacBinaryStream`: it drops the 128-byte header, returns the fork, and with the fork's
last byte (at `recover_partial_data=ALL`, with the read after it) decodes the rest and
checks the CRC-16 itself (`checked=True`), since the CRC covers bytes the caller never
sees. The member handle's ratio guard never sees those bytes either, so `open_member`
refuses the member first when the header's whole size breaks `max_ratio` against its
stored size (the recorded-sizes check), as the unwrapped bytes would be refused. A
method archivey does not decode raises `UnsupportedFeatureError` when read; it is listed
like any other member, with `compression` `LZH` for any `-lh?-` method and `UNKNOWN` for
the rest.

#### The LZH decoder

`lzh_decoder.py` follows lhasa's `lh_new_decoder.c` wherever the format leaves a choice,
so the two agree on every stream lhasa reads; its docstring lists those choices (the
window starts as spaces, `-lh4-` uses `-lh5-`'s tables, a zero count is one symbol with
no bits, a count over the table is cut, decoding stops at the member's size). Where lhasa
decodes damage into bytes its CRC then refuses, the decoder raises `CorruptionError` at
once, at the damage [Guarantees](#guarantees) lists.

The decoder is pushed its input (`decompress`, then `flush()` at the member's end, the
`lzma.LZMADecompressor` interface), so the same reader drives it or the
archivey-speedups kernel through `LzhReads`. Two rules keep the two in step call by
call. Before `flush()`, a block header starts only with 2 KiB at hand (its longest form)
and a command only with 72 bits, so neither ever runs out of input midway. After
`flush()`, input past the end reads as zeros, and a block or command that starts past
the real input, or a call that ends past it, raises `TruncatedError`. A cut member
therefore raises at the first command past its data, where the old pull decoder read up
to 32 zero bytes and the CRC often refused it first.

Each table decodes through a two-level table, built as CAB's LZX decoder builds its own
(`lzh_decoder.py` has its own copy of that code): a root of at most 10 bits and
sub-tables under it. A block can carry up to 65 535 commands and three tables, so a run
of blocks with no commands costs three table builds each, as in LZX: with the fullest
tables the format allows, and produces nothing (threat model, §No CPU or wall-clock
bound). The hot loop keeps the bit buffer and both tables in locals and reads a whole
command without a call.

#### The older methods

`lharc_decoder.py` holds `-lh1-` (LHarc's LZHUF: one adaptive Huffman tree of 314
symbols, rebuilt with halved counts when its root reaches 32 768, and a fixed code for
the high part of each distance), and LArc's `-lzs-` (a 2 KiB ring, bit commands) and
`-lz5-` (a 4 KiB ring that starts with a fixed pattern, flag bytes). They follow lhasa's
`lh1_decoder.c`, `lzs_decoder.c` and `lz5_decoder.c`. None of their codes can name a byte
outside its window, so the only damage they see before the CRC is input that ends
early. They share `LzhDecoder`'s push interface, input and output (`LhaPushDecoder` in
`lzh_decoder.py`): a command starts only with as much input at hand as the longest reads
(42 bytes for `-lh1-`: a tree of 314 leaves is at most 313 deep, though the
0x8000 count cap keeps the real tree near 22), and past the input they
read zeros and refuse output that needed them (`TruncatedError`). `-lh1-` is the slowest
of them, since it updates its tree after every symbol.

### 2.4 Extract

Nothing here is format-specific.

### 2.5 Write

Not shipped.

## 3. In the wild

- **Many writers, one loose format.** LHarc, LHA for DOS, LHA for OS/2, LHa for UNIX,
  OS-9 and OS-9/68k LHA, MacLHA, LHARK, UNLHA32, LArc and PMarc each add to it, and none
  of their headers says which wrote it beyond an OS id. Where they disagree, archivey
  reads as lhasa does ([Writer quirks](#writer-quirks)).
- **Self-extractors** come from DOS, Windows, the Amiga, the Atari ST and the X68000
  (§2.1). Measured once (2026-11-09) on lhasa's 15 self-extractors: the 12 lhasa
  extracts read the same, auto-detected and forced; PMarc's is listed and its `-pm2-`
  member refused; the two DECLHA ones read the GPL text lhasa does not reach.
- **Against lhasa.** Measured once (2026-11-09) against lhasa 0.4.0 on lhasa's whole
  test suite and libarchive's LHA tests, 247 files: every member lhasa extracts with a
  method archivey decodes read byte for byte the same. The differences were the methods
  not decoded yet, self-extracting programs, MacBinary members (read with their wrapper
  then; since stripped, and lhasa's sixteen MacLHA 2.24 archives match its CRCs), and a
  few damaged archives: where lhasa stops quietly (a name past its header, a 4 GB
  level-3 header), archivey raises `CorruptionError`, and where lhasa stops at an empty
  name, archivey lists the members after it.

## 4. Threat surface

Names, sizes and counts are archive-controlled, as in any format, and go through the
shared limits and extraction rules ([`threat-model.md`](../threat-model.md)). What is
LHA's own:

- **Blocks with no commands** cost three table builds each and produce nothing, so the
  ratio limits do not see them (§2.3; threat model, §No CPU or wall-clock bound).
- **A MacLHA member decodes bytes the caller never sees,** so its whole size is held to
  the ratio before it opens (§2.3), and the listing decodes 128 bytes of each such
  member ([MacBinary rules](#macbinary-rules)).
- **A stub can hold many false headers.** The walk that tells them from the archive
  stops after eight members, so its cost stays in proportion to the window (§2.1).

## 5. Sharp edges

| What you see | Where | More |
| --- | --- | --- |
| A pipe is refused | **archivey** | The listing seeks past each member's data; the format would allow it |
| `-pm1-` and `-pm2-` members list and cannot be read | **archivey** | PMarc's methods are not decoded (At a glance) |
| A file from a Mac comes without its resource fork | **archivey** | MacLHA wraps the file with a 128-byte header and that fork. archivey gives the file's own bytes, as lhasa does ([MacBinary rules](#macbinary-rules)) |
| A self-extractor opens a small archive of usage text and not the real one | **archivey** | Only when that decoy has nine members or more, past the count archivey walks (§2.1) |
| A program that lhasa lists as empty has members here | **library** | lhasa skips the first header of some stubs, and there it is the real one (§2.1) |

## 6. Decisions

- **In a package of archivey's own, not in core,** with ARJ's, which shares the decoder.
  Core keeps the detection, behind a stub too, so that a caller without the package
  learns what to install.
- **Follow lhasa** where writers or the format leave a choice. Where lhasa lets damage
  through for the CRC to find, archivey raises at the damage (§2.3).
- **Its own copy of the two-level decode table,** which CAB's LZX decoder also builds:
  the two ship in different packages.

## 7. Open questions

None are open.

## 8. Verify

```bash
./scripts/test.sh packages/archivey-legacy-formats/tests/test_lha*.py tests/test_hint_checks.py
```

Archives are written at test time by `tests/lha_util.py`, which writes headers of every
level and holds an `-lh4-` to `-lh7-` encoder, since no Linux tool here writes LHA.
lhasa reads every one of them, checked whenever it is installed, so the decoder is not
checked only against its own reading. `tests/fixtures/external/lha_lhasa/` holds
twenty-two archives from lhasa's test suite, written by eleven tools and by hand: every
decoded method and header level, Unix and OS-9 modes, symlinks, directories, LHARK, and
one crafted to copy the whole starting ring of `-lz5-`. The Commons Compress corpus
harness compares the listing of its fifteen LHA archives.

## 9. References

- lhasa: `lha_file_header.c`, `ext_header.c`, `macbinary.c`, `lh_new_decoder.c`,
  `lh1_decoder.c`, `lzs_decoder.c` and `lz5_decoder.c`.
- The LHA header notes in jca02266's LHa for UNIX.
