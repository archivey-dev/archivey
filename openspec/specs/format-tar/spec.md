# TAR Format Behavior

## Purpose

TAR archives (`.tar`, `.tar.gz`, `.tar.bz2`, `.tar.xz`, `.tar.zst`) are read
through the unified archive APIs with archivey's own header parser, over the source
or archivey's decompressor for the codec. TAR has no central directory: listing walks
headers sequentially, and compressed variants are solid streams.

This spec covers member metadata, member names, the header encodings and salvage mode.
Cost, the end of the archive, trailing bytes, damaged headers and sparse files have
their contract on the handbook page (`dev-docs/formats/tar.md`, Guarantees).

## Related specs

| Spec | Relationship |
| --- | --- |
| `archive-reading` | Reader API, link-following semantics, declared member-stream capabilities |
| `access-mode-and-cost` | Cost axes and streaming vs random-access method rules |
| `safe-extraction` | Pull-based extraction coordinator, `OnError`, hardlink outcomes |
| `diagnostics` | Timestamp and archive-EOF diagnostic values / policy |
| `dev-docs/topics/concurrency.md` | `MemberStreams.CONCURRENT`, operation ownership, lock boundaries |

## Requirements

### Requirement: Map TAR member metadata to ArchiveMember

The TAR backend SHALL map each parsed member (its header, with the PAX records and GNU
long names in force applied) to `ArchiveMember` with these field rules:

| Field | Mapping |
| --- | --- |
| `mode` | The header's `mode`, lower 12 bits |
| `modified` | The header's `mtime` as timezone-aware UTC. A field of only NUL bytes and blanks records no time: `modified` SHALL be `None`, with no diagnostic, where GNU tar and `tarfile` read 0 (maintainer ruling 2026-10-30) |
| PAX `mtime` | Overrides the header's `mtime`, preserving sub-second precision / timezone information |
| `uname`, `gname`, `uid`, `gid` | From the header; a PAX record of the same name overrides it (a PAX `uid` or `gid` that is not a number, or is past 2**32 - 1, the range of `uid_t` and `gid_t`, is ignored and the header's value kept, as GNU tar 1.35 keeps it; GNU tar also reports such an id, and archivey keeps the header's value silently) |
| `type` | TAR type byte (`REGTYPE`, `DIRTYPE`, `SYMTYPE`, `LNKTYPE`, etc.) to `MemberType`. GNU's dumpdir `D` is a `DIRECTORY` whose contents list, structure GNU tar defines and reads, is skipped with no `size` and no report |
| device, FIFO or socket (`CHRTYPE`, `BLKTYPE`, `FIFOTYPE`) | `MemberType.OTHER` with `extra["special_file_type"]` naming the kind (`"char_device"`, `"block_device"`, `"fifo"`), the cross-format key of design rule DR-25; other `OTHER` typeflags (a volume header, an unknown typeflag with no data) carry no such key. A header of these typeflags with a non-zero `size` SHALL raise `CorruptionError` at that header, in both access modes: the typeflag is the structure, so the entry has no data. GNU tar and libarchive ignore the header's size field and read the next header where the data would start. A PAX `size`, the member's own or a global one, SHALL be refused the same way, although GNU tar 1.35 skips the bytes it declares and extracts the entry: only a crafted archive has the shape (DR-5a) |
| unknown typeflag | A typeflag the reader does not know, that is none of NUL, `0` to `7`, `S`, `D`, `M`, `V` and the extended-header types (for example `9`, `z`, or the obsolete GNU `N`), SHALL be a `MemberType.FILE` of the declared `size` when that `size` is non-zero: it SHALL read through `open()` and `read()` and extract as a regular file, in both access modes, as GNU tar 1.35 extracts it ("Unknown file type '9', extracted as normal file") and 7-Zip 23.01 lists and extracts it. The data area is the structure (design rule DR-25; maintainer ruling 2026-10-17). With a `size` of 0 it SHALL stay `MemberType.OTHER` with no `size`, and extraction skips it. Either way `extra["tar.type"]` is the stored byte, no `extra["special_file_type"]` is set, and `MEMBER_TYPE_UNKNOWN` SHALL be reported once at listing with `UnknownMemberTypeContext` (advisory, so `STRICT` reads the archive). GNU's volume header `V` and multi-volume continuation `M` are known: they stay `OTHER` with their data skipped and are not reported |
| hardlink target | `LNKTYPE` maps to `MemberType.HARDLINK`; `link_target` from the PAX `linkpath`, else the GNU long link name, else the header's `linkname`, then normalized as a member name (`archive-reading`, target-name resolution) |
| link that declares data | A `SYMTYPE` or `LNKTYPE` header whose size (the header's, or a PAX `size`) is non-zero has no data area, and the link SHALL list with no `size`. A PAX `size`, the member's own or a global one, SHALL frame the declared blocks: they SHALL be skipped whatever the block after the header is, and the link reported with `MEMBER_DATA_IGNORED`, as GNU tar 1.35 skips them (measured 2026-10-30). A PAX-framed span that the archive cuts short SHALL raise `TruncatedError`, as a file's data does; the all-zero exception below does not apply to it, so an archive that ends right at the span's end reports `ARCHIVE_EOF_MARKER_MISSING`. The rest of this row is about the header's own size field. When the block right after the header parses as a member header, the size names no data: the walk SHALL read that header next, as GNU tar, `tarfile` and bsdtar read it, and SHALL report the link with `MEMBER_HEADER_AMBIGUOUS` (`size_on_no_data`), as a reader that skips by the size, 7-Zip on a symlink, loses that member (maintainer ruling 2026-10-30: GNU tar's reading, with a warning, since only a crafted archive has one). Otherwise the declared blocks SHALL be skipped, in both access modes, so that a zero block among them does not end the listing, and the link SHALL be reported with `MEMBER_DATA_IGNORED` once at listing (in `ARCHIVE_INTEGRITY_CODES`, so `STRICT` refuses the archive); extraction SHALL create the link and write the bytes nowhere (maintainer ruling, 2026-10-17). Declared blocks that the archive cuts short SHALL raise `TruncatedError` after the link is listed, as a file's data does. The exception is a declared span whose bytes are all zero (as many of them as the archive holds) with no member header after it, because the archive ends inside it or because the block at its end is not a member header: then the span's first block SHALL end the walk, the end-of-archive checks SHALL run from it as after a file, and the link SHALL be reported with `MEMBER_DATA_IGNORED`, since the bytes are either zero data or the trailer after a header whose blocks were never written. A link declaring 10 or 600 bytes before an ordinary 1024-byte trailer SHALL therefore report the link alone, with no `ARCHIVE_EOF_MARKER_MISSING`. The span SHALL be read at most once, to its end and no further. GNU tar and `tarfile` skip no blocks after a link: a zero span ends their listing and drops the later members (GNU tar exits 0), and other bytes are "Skipping to next header" (exit 2). 7-Zip skips a symlink's declared blocks but not a hard link's, so it hides a member that follows a symlink header at once |
| old-style directory | A regular-file header, typeflag NUL (`AREGTYPE`), `0` (`REGTYPE`) or `7` (`CONTTYPE`), whose final name (after a PAX `path` or a GNU long name) ends in `/` is a `DIRECTORY`, on every Python version, as GNU tar reads it (7-Zip agrees for NUL and `0`). An old GNU sparse `S` header named `d/` stays a `FILE`, as GNU tar extracts it. `extra["tar.type"]` is the stored byte. When its `size` is non-zero the member SHALL keep that `size`, SHALL be reported with `MEMBER_DATA_IGNORED` once at listing, SHALL be created as a directory by extraction with the data blocks skipped, as GNU tar does, and SHALL deliver the blocks through `open()` and through the stream `stream_members()` yields for it, in both access modes (the data-model spec's rule for a directory that declares data). A `DIRTYPE` header whose size is a PAX `size` record (its own or a global one) SHALL keep that size as a data area, read by size, listed, reported and delivered as an old-style directory's is, because GNU tar 1.35 skips those bytes (measured 2026-10-30) and a member stored in them is no member to it. A `DIRTYPE` header that declares a size in its own size field has no data area, so the next header is read straight after it: when that header parses, the directory SHALL list with no `size`, as GNU tar, bsdtar and 7-Zip read it, and SHALL be reported with `MEMBER_HEADER_AMBIGUOUS` (`size_on_no_data`) (maintainer ruling 2026-10-30: GNU tar's reading, with a warning, since only a crafted archive has one). When the walk ends instead on a zero block inside the span the size declares, in both access modes, the directory SHALL list with no `size` and SHALL be reported with `MEMBER_DATA_IGNORED` naming it (in `ARCHIVE_INTEGRITY_CODES`, so `STRICT` refuses the archive): the bytes have two readings nobody can tell apart, a zero span read as the end-of-archive marker that hides the members behind it, or blocks never written before the trailer and whatever follows it, so the report says what the header declares and what the walk saw, `open()` refuses the directory for declaring no data and `stream_members()` yields no stream for it, and the end-of-archive checks report the trailer as they would after a file. A block that is neither a member header nor zero where the data would begin SHALL raise `CorruptionError` naming the directory header. A walk that stops at or past the span's end (an extended-header chain filled the span) has read everything the size could hide and SHALL report nothing for the directory. GNU tar reports "Skipping to next header" on that shape and "A lone zero block" on a one-block zero span, and lists the directory alone with no word on a longer zero span, dropping the later members; 7-Zip stops |
| `extra["tar.pax_headers"]` | The member's PAX records, the global (`g`) records in force included. Read-only: a change raises `TypeError`. Members with no records of their own share one per set of global records: one copy per member cost the global records again for every 512-byte member header. Read-only so the sharing cannot be seen: a change through one member could otherwise show on the others. It is a `dict` subclass, so `json.dumps` takes it, and a copy, deep copy or pickle round trip gives a plain `dict` |
| how PAX records combine | As GNU tar 1.35 combines them (measured 2026-10-30), so that no member is framed or named differently from GNU tar. A global (`g`) header SHALL replace the global records of any earlier one, not merge with them; `hdrcharset` alone SHALL carry over (archivey's reading: a listing cannot show what GNU tar does with it). A later `x` header for one member SHALL replace an earlier one, records and PAX sparse 0.0 map alike, and a `g` header between them SHALL NOT drop it. A key repeated in one header SHALL keep its last value in an `x` header and its first in a `g` header, `hdrcharset` included, and the `hdrcharset` kept SHALL decide how the header's names decode. An empty value SHALL set `linkpath`, `uname` and `gname` to empty (a symlink or hard link with an empty `linkpath` has no target: `SYMLINK_TARGET_UNAVAILABLE` at listing and `LINK_TARGET_UNAVAILABLE` at extraction, which goes on; GNU tar substitutes `.` for an empty hard link target and fails that link), an empty `size` SHALL raise `CorruptionError` (GNU tar reports it as malformed, and the size frames the next header), an empty `path`, `mtime`, `atime`, `ctime`, `uid`, `gid` or `hdrcharset` SHALL be skipped, leaving the global record or the header field in force, and any other empty value SHALL be stored empty, so that a key archivey does not interpret, such as an empty extended attribute's `SCHILY.xattr.<name>`, stays in `extra["tar.pax_headers"]`. A `path`, `GNU.sparse.name`, `linkpath`, `uname` or `gname` value SHALL end at its first NUL, as a header field and a GNU long name do, before the empty-value rule applies: a `path` that is empty after the cut SHALL be skipped, leaving the earlier record of its header, the global record or the header field in force. POSIX and `tarfile` merge global headers, and POSIX deletes the header field on an empty value |
| header shapes no known writer produces | Read as the row above says, and reported with `MEMBER_HEADER_AMBIGUOUS` (`HeaderAmbiguityContext`, attached to the member, once per shape: a shape that holds for several fields SHALL be one report, whose `field` is the first, whose `more_fields` counts the others and whose message names at most three of them; a global header's shape on the member after it, and a global header with no member after it not at all): a GNU long name or link name that a PAX record overrides, the member's own or a global `path`, its `GNU.sparse.name` or a `linkpath` on a link (`both_families`; the PAX record SHALL win, and a PAX value that overrides nothing SHALL NOT be reported), one field set twice for one member or in one header (`repeated`: two `L` or two `K` headers, the last SHALL win; two `x` headers, with `field` `"x"`; or a PAX key twice in one header, apart from the sparse 0.0 map's `GNU.sparse.offset` and `GNU.sparse.numbytes`), a global header carrying `path`, `linkpath` or `size` (`global_member_field`), a NUL inside a PAX string value or a PAX keyword (`nul_in_value`, `field` the keyword; a keyword SHALL be used whole), a global header that drops a key an earlier one set (`global_replaced`, `hdrcharset` aside), `L` or `K` headers and an `x` header extending one member when `both_families` is not reported (`mixed_chain`, `field` `"x"`), a global header between an `x` or `L` header and its member (`global_in_chain`, `field` `"g"`; the extended header SHALL apply to the member), an `x` header whose last `path`, `mtime`, `atime`, `ctime`, `uid` or `gid` record is empty and skipped (`empty_value`; an empty vendor record such as GNU tar's `SCHILY.xattr.<name>` for an empty extended attribute SHALL NOT be reported), an `x` `size`, `GNU.sparse.size` or `GNU.sparse.realsize` with a leading zero, read as decimal (`leading_zero`), a member header's `size` field with bytes other than NULs and blanks after its digits, or its `name`, `linkname` or (under the ustar magic) `prefix` field with any byte after its first NUL other than the NUL padding, each only when no extended header overrode it, or an extended header's own size field with such a tail (`field_tail`, `field` `"x size"`, `"g size"`, `"L size"` or `"K size"` for the latter; the bytes SHALL be ignored), a size in a directory or link header that another header (member or extended) follows at once, with no PAX `size` (`size_on_no_data`), a header checksum that matches only the signed sum (`signed_checksum`, `field` `"chksum"`; the header SHALL be read), the POSIX magic with a version other than `00` or NULs (`magic_version`, `field` `"version"`; the header SHALL be read as ustar), and a newline in a PAX keyword, or in a PAX value other than a `SCHILY.xattr.`, `LIBARCHIVE.xattr.` or `SCHILY.acl.` one (`newline_in_value`; the newline SHALL be part of the keyword or value). Other readers, `tarfile` among them, can list such a member under another name, size or time. A header field that differs from the PAX record overriding it SHALL NOT be reported |
| `raw_name` | The stored bytes of whatever supplied the name: the PAX `GNU.sparse.name` or `path` record, else the GNU long name, else the header's `name` (with the `prefix` field joined, under the ustar magic only). Never `None` |

If the header's `mtime` cannot be represented as a Python `datetime`, `modified`
SHALL be `None` and `MEMBER_TIMESTAMP_INVALID` SHALL be emitted with typed,
JSON-safe member identity and source/value context. Under default policy it is
collected/logged and may attach to the member; under `RAISE`, listing halts with
`DiagnosticRaisedError`. The same SHALL hold for a PAX `mtime`, `atime`, `ctime` or
`LIBARCHIVE.creationtime` record that is not a number or is out of range: the field it
fills SHALL be `None` and `MEMBER_TIMESTAMP_INVALID` SHALL be emitted. Its `field`
SHALL name the member attribute (`modified`, `accessed`, `ctime`, `created`), as
in every format; the record name appears only in the message.

#### Scenario: TAR metadata matrix

| Case | Expected |
| --- | --- |
| PAX `mtime` present | `member.modified` derives from PAX value, overriding the header's `mtime` |
| No PAX `mtime` | `member.modified` is timezone-aware UTC from the header's `mtime`, or `None` when that field holds only NULs and blanks |
| PAX `ctime` present | `ctime` is timezone-aware UTC; it never fills `created` |
| PAX `LIBARCHIVE.creationtime` present (bsdtar, where the OS has a birth time) | `created` is timezone-aware UTC |
| Neither PAX record | `created is None` and `ctime is None` |
| `LNKTYPE` entry | `member.type=MemberType.HARDLINK`; `member.link_target` is the PAX `linkpath`, else the GNU long link name, else `linkname`, normalized as a member name (`./b` lists as `b`; a final `/` kept; a root-only `./` or `/` lists as `.`) |
| `AREGTYPE`, `REGTYPE` or `CONTTYPE` entry `d/` with 15 bytes of data, then a file | `d/` is a `DIRECTORY` with `size` 15, `MEMBER_DATA_IGNORED` is reported, `read()` returns the 15 bytes and so does the stream `stream_members()` yields for it, extraction creates the directory alone; the file after it lists and reads, in both access modes. The same holds when the slash comes from a PAX `path` or a GNU long name |
| `AREGTYPE`, `REGTYPE` or `CONTTYPE` entry `d/` with size 0, then a file or the file `d/f` | `d/` is a `DIRECTORY` with no `size` and nothing is reported; extraction writes `d/f` inside it, in both access modes, as GNU tar 1.35 does |
| Typeflag `9`, `z` or `N` entry `f` with 5 bytes of data, then a file; the same with size 0; typeflag `V` or `M` with 5 bytes | `f` is a `FILE` of `size` 5 that reads and extracts; with size 0, `OTHER` with no `size`, skipped by extraction; both report `MEMBER_TYPE_UNKNOWN`. `V` and `M` are `OTHER` with no `size` and no report. The file after it lists and reads, in both access modes |
| `SYMTYPE` or `LNKTYPE` entry declaring 600 bytes, followed by 600 bytes of data or by 1024 zero bytes, then a file | The link lists with no `size`, the file after it lists and extracts, `MEMBER_DATA_IGNORED` is reported once, extraction creates the link; in both access modes. `STRICT` refuses the archive |
| `SYMTYPE` or `LNKTYPE` entry declaring 600 bytes with no blocks behind it, then a file | Both members list; the link is reported with `MEMBER_HEADER_AMBIGUOUS` (`size_on_no_data`) |
| `SYMTYPE` entry declaring 64 KiB as the last member, then a 1024-byte trailer | The archive lists through the link, `MEMBER_DATA_IGNORED` is reported, no `TruncatedError` |
| `SYMTYPE` or `LNKTYPE` entry declaring 10 or 600 bytes as the last member, then a 1024-byte trailer | The archive lists through the link and only `MEMBER_DATA_IGNORED` is reported, in both access modes |
| PAX name `日本語.txt`, `fallback_encoding="latin-1"` | Lists; `raw_name` is the UTF-8 bytes the PAX record holds |
| ustar name, `fallback_encoding="latin-1"` | `raw_name` is the latin-1 bytes |
| PAX `path` holding the non-UTF-8 bytes `caf\xe9.txt`, `fallback_encoding="latin-1"` | `raw_name == b"caf\xe9.txt"` |
| Old GNU or v7 header with bytes at offsets 345 to 500 (GNU incremental `tar -G` fills `atime` there) | Not joined to the name: `d/f.txt`, not `15262452373/d/f.txt` |
| PAX global header, then members with no records of their own | Each member's `extra["tar.pax_headers"]` holds the global records, and a later global header does not change it. Changing it raises `TypeError` |
| PAX sparse 1.0 map holding a number longer than 20 digits | `CorruptionError` while the header is parsed. GNU tar reads each number into a 20-digit buffer and refuses a longer one; this structural bound keeps a number with no newline from growing one buffer for the rest of the archive |
| PAX `size`, `GNU.sparse.size` or `GNU.sparse.realsize` of more than 20 significant digits (thousands included, past what Python's `int()` reads) | `CorruptionError` while the header is parsed, never the builtin `ValueError` of `int()`; the digits are counted before conversion, whatever `sys.get_int_max_str_digits()` is. Leading zeros do not count. A PAX `uid` or `gid` that long is ignored, as in the `uid`/`gid` row |
| Out-of-range `mtime` | `modified is None`; `MEMBER_TIMESTAMP_INVALID` counted and may attach |
| PAX `atime`, `ctime` or `LIBARCHIVE.creationtime` not a number or out of range | That field is `None`; `MEMBER_TIMESTAMP_INVALID` counted with `field` set to the member attribute it would have filled |
| PAX `mtime` not a number | `modified is None`, not the Unix epoch; `MEMBER_TIMESTAMP_INVALID` counted |
| PAX time in a syntax GNU tar 1.35 refuses (`+1000`, `1e3`, `1_000`, blanks, `.5`, `inf`) | Not a number: the field is `None` and `MEMBER_TIMESTAMP_INVALID` counted. A number is `-?digits(.digits*)?`, as GNU tar reads it |
| Timestamp diagnostic resolves to `RAISE` | Listing halts with `DiagnosticRaisedError` |

### Requirement: Decode TAR member names as UTF-8 by default

When the caller does not pass `fallback_encoding`, the TAR backend SHALL decode ustar and GNU
long-name fields, and the other header strings (`uname`, `gname`, `linkname`), as UTF-8
with `errors="surrogateescape"`. The result MUST NOT depend on the process locale or
`sys.getfilesystemencoding()`. These fields do not declare an encoding, so a field whose
bytes are valid UTF-8 SHALL be decoded as UTF-8
whatever `fallback_encoding` says, and a caller-passed `fallback_encoding` SHALL replace the
surrogate-escaped UTF-8 decode, with the same error handler, only for a field whose bytes
are not valid UTF-8. A member whose name is not valid UTF-8, and so went through that
fallback, SHALL carry `MEMBER_NAME_FALLBACK_ENCODING` naming the codec used: the caller's
encoding, or `"surrogateescape"`. Under `fallback_encoding="auto"` a name or `linkname`
SHALL decode with the guessed codec (`archive-reading` "Guess an undeclared name
encoding on request"), and `uname` and `gname` as with no `fallback_encoding`. A PAX
record SHALL be decoded strictly as UTF-8 first; when that fails it SHALL be decoded
with the same archive codec and error handler, so `fallback_encoding`
(or the UTF-8 default) applies to a PAX record only when its bytes are not UTF-8. A PAX
record under `hdrcharset=BINARY`, in its own header or in a global header before it that
no later global header reset, declares no encoding and is decoded as a ustar field is.
A field of ASCII bytes is valid UTF-8, so `fallback_encoding` never applies to it. A
caller-passed codec that cannot decode a field's bytes (`utf-16` on an odd byte count,
`utf-32` on a code point out of range, `utf-7` on a `+` shift that ends badly, `idna`,
which has no `surrogateescape`) SHALL
NOT fail the open or the listing: the field SHALL decode as with no `fallback_encoding`, as in ZIP,
RAR and ISO. `extra["tar.pax_headers"]` SHALL decode each record value by the same rule
as the member's name.

#### Scenario: TAR default name decoding

| Case | Expected |
| --- | --- |
| ustar or GNU long name stored as UTF-8 `café.txt`, no `fallback_encoding`, filesystem encoding Latin-1 or ASCII | `name == "café.txt"`; `raw_name` is the UTF-8 bytes |
| ustar name stored as Latin-1 `caf\xe9.txt`, no `fallback_encoding`, any locale | `name == "caf\udce9.txt"`; `raw_name == b"caf\xe9.txt"` |
| ustar or GNU long name stored as UTF-8 `café.txt`, `fallback_encoding="latin-1"` | `name == "café.txt"`; `raw_name` is the UTF-8 bytes; no `MEMBER_NAME_FALLBACK_ENCODING` |
| ustar name stored as Latin-1 `caf\xe9.txt`, `fallback_encoding="latin-1"` | `name == "café.txt"`; `raw_name == b"caf\xe9.txt"`; one `MEMBER_NAME_FALLBACK_ENCODING` naming `latin-1` |
| ustar `linkname`, `uname` or `gname` stored as UTF-8, `fallback_encoding="latin-1"` | Decoded as UTF-8 |
| PAX `path` record holding the non-UTF-8 bytes `caf\xe9\xe9.txt`, no `fallback_encoding`, any locale | `name == "caf\udce9\udce9.txt"`; `raw_name == b"caf\xe9\xe9.txt"` |
| The same PAX record, `fallback_encoding="latin-1"` | `name == "caféé.txt"` |
| A global header with `hdrcharset=BINARY`, then a member whose PAX `path` holds UTF-8 `café.txt`, `fallback_encoding="latin-1"` | `name == "café.txt"`, as under the member's own `hdrcharset=BINARY`; no `MEMBER_NAME_FALLBACK_ENCODING` |
| ustar or GNU name, link target and owner stored as ASCII `abc`, `fallback_encoding="cp037"`, `"utf-16"` or `"utf-32"` | `name == "abc"`, the others as stored; no diagnostic; never `UnicodeDecodeError` |
| GNU name stored as Latin-1 `a+caf\xe9.tx` (odd length), `fallback_encoding="utf-16"`, `"utf-32"`, `"utf-7"` or `"idna"` | `name == "a+caf\udce9.tx"`, as with no `fallback_encoding` |
| ustar or GNU name stored as UTF-8 `café.txt`, `fallback_encoding="utf-16"` or `"idna"` | `name == "café.txt"`; no diagnostic; never an exception |

### Requirement: Parse TAR headers natively

The TAR backend SHALL parse headers with archivey's own parser, one header at a time
and without recursion, and SHALL NOT read through stdlib `tarfile`. It SHALL read the
encodings below, and SHALL give the same listing on every supported Python version.
The `prefix` field SHALL be joined to the name only under the ustar magic, as GNU tar
reads it.

| Encoding | Read |
| --- | --- |
| v7, POSIX ustar (with `prefix`), old GNU | Header fields; checksum as unsigned or signed sum |
| Numbers | Octal as GNU tar 1.35 reads it: one leading NUL skipped, leading blanks, digits up to the first NUL or blank (bytes after it are not read), no digits is 0; and base-256 with a first byte of `0x80` or `0xFF`. The checksum field is read the same way. `devmajor` and `devminor` are read only for a ustar or GNU character or block device, where one that is not a number leaves the device listed with no device numbers and `MEMBER_HEADER_RECORD_SKIPPED`; a v7 header has no `uname`, `gname` or device numbers |
| PAX `x` / `X` / `g` | Length-validated records; globals persist, an empty global value deletes the key |
| GNU `L` / `K` | Long name and long link name |
| GNU sparse | Old GNU `S` with extension blocks; PAX 0.0, 0.1 and 1.0 |

#### Scenario: native parse matrix

| Case | Expected |
| --- | --- |
| The same archive on Python 3.11 to 3.15, any patch release | Same members, same bytes |
| A chain of extended headers | Read in a loop; each header is charged to the member's `max_metadata_bytes` budget before it is read |
| A GNU incremental archive (`tar -G`), whose old GNU headers hold `atime` where ustar has `prefix` | Members listed under their own names |

### Requirement: Salvage mode searches past damage for the next TAR header

In salvage mode, where the default walk ends on damage (a header that fails its
checksum and is not followed, a block that is not a header, a chain that does not
confirm), the walk SHALL search forward from the damaged block, one 512-byte block at a
time relative to the start of the archive, for a block whose checksum passes and whose
magic is `ustar\0` or `ustar  \0`, or, with no magic, that is a plausible v7 header: its
checksum field octal text (not base-256) with a value from 0o400 to 0o377000, and its
mode, uid, gid, size and mtime fields octal numbers. The search SHALL take both kinds
wherever it runs, a lost start included. A clean end (the end marker, then zeros or the
end of the source) SHALL NOT start a search.

A found header SHALL be parsed and walked as any header, extended headers and their
chain included, and its member listed with `MEMBER_FOUND_BY_SCAN`. It is **confirmed**
when the block after its data is a header that passes the search's checks (either kind),
or the clean end; a confirmed member's walk SHALL go on as the normal walk, and later
damage SHALL start a new search. An unconfirmed member SHALL be listed with
`confirmed=False`, and the search SHALL go on at the block after its header. A found
header with a full name field and no long-name record before it SHALL list `"name"` in
`unchecked`. Each range with no passing header SHALL be one `ARCHIVE_REGION_SKIPPED`.
The pass SHALL end in the default's error.

On a compressed TAR the search SHALL run on the decoded stream. Damage in the codec
SHALL move the walk to the next segment of the stream, where one is found
(`dev-docs/topics/salvage-segments.md`).

#### Scenario: TAR header search

| Case | Expected |
| --- | --- |
| 4 KiB zeroed inside the header region | Every member after the zeroed region, flagged and confirmed; one `ARCHIVE_REGION_SKIPPED`; `CorruptionError` at the end |
| 64 KiB deleted from the middle | Every member whose header follows the gap, flagged; GNU tar's member set |
| Damaged size field, salvage off | As today |
| Outer `.tar` member holding an inner `.tar`, outer header damaged and not followed | The inner members listed, flagged (Q12); the outer member after them listed |
| Intact archive with data after the end marker | Nothing added |
