# ZIP Format Behavior

## Purpose

ZIP archives are read through the unified `ArchiveReader` API using archivey's
own parser for the end record, central directory and local headers
(`internal/backends/zip/parser.py`) and archivey's shared codec layer for
member data. ZIP listing is indexed, member access is direct, and a seekable
source is read through its central directory. A non-seekable source is read under
`streaming=True` in one forward pass over the local headers. Read-only: writing is
not shipped for any format.

Four topics are not in this spec: the order members are listed in, a member whose local
header disagrees with its central directory entry, encrypted members, and damaged
directories and end records (a missing end record stays here). Their contract is the
Guarantees section of `dev-docs/formats/zip.md`.

## Related specs

| Spec | Relationship |
| --- | --- |
| `archive-reading` | Reader API, password candidates, weak-check confirmation, bounded storage |
| `access-mode-and-cost` | Random-access vs streaming rules; non-seekable random-access failure; the forward pass's cost receipt |
| `diagnostics` | Timestamp and symlink-target diagnostic values / policy |
| `backend-registry` | `format_availability(ZIP)` FULL/PARTIAL from optional member codecs |
| `compressed-streams` | ZIP member-data decode path (method id → `StreamCodec`) |

## Requirements

### Requirement: Report ZIP format properties

The ZIP backend SHALL expose these properties for every opened ZIP archive:

| Property | Value |
| --- | --- |
| Backend dependency | None: archivey's parser for the structure (no `zipfile` import); shared codec layer for member data |
| Listing cost | `ListingCost.INDEXED` — end record read at open, central directory walked as members are listed; the local header of a file or link (not WinZip AE-2) whose central CRC-32 is 0 over data is read too (`dev-docs/formats/zip.md` §5) |
| Access cost | `AccessCost.DIRECT` — independent local file offsets |
| Stream capability | `StreamCapability.SEEKABLE`; `FORWARD_ONLY` for a non-seekable source |
| Read source | Seekable in both access modes; non-seekable under `pipe=True` only; no implicit buffering/spooling |
| Write support | No — writing is not shipped for any format (`dev-docs/investigations/archive-writing-design.md`) |

`reader.get()` and other name lookups SHALL use the central-directory-derived
member map without extra archive I/O. Unencrypted ZIP member data SHALL decode
through the shared `compressed-streams` codec layer (bounded local-header parse
+ slice + method-id dispatch), including XZ (method 95, `.xz` data, decoded in core
with stdlib `lzma`), the PKZIP 1.x methods Shrink (method 1) and Implode (method 6,
its window size and tree count from general-purpose bits 1 and 2), decoded in core in
pure Python and ended at the member's declared size since neither has an end marker,
the PKZIP 0.9x method Reduce (methods 2 to 5, compression factors 1 to 4), decoded and
ended the same way, PKWARE DCL Implode (method 10), decoded in core in pure Python and
ended by its own end code, and extended codecs when their backends are
installed: Deflate64 (method 9, via `[recommended]`/`inflate64`), ZSTD (method 93, and
20 from APPNOTE 6.3.7), PPMD (method 98, ZIP PPMd8 framing via
`archivey-speedups` or `[recommended]`/`pyppmd`). A missing optional backend SHALL raise
`PackageNotInstalledError`. An unknown/unsupported method id SHALL
raise `UnsupportedFeatureError`. `format_availability(ZIP)` SHALL report FULL
when every optional ZIP member codec is installed, else PARTIAL with the missing
components listed. Encrypted members (ZipCrypto / WinZip AE) SHALL decode the same
methods through the same codec layer, after a decrypt stage.

#### Scenario: ZIP property matrix

| Case | Expected |
| --- | --- |
| Open valid ZIP | `cost.listing_cost=INDEXED`, `cost.access_cost=DIRECT`, `cost.stream_capability=SEEKABLE` |
| `reader.get("some/member.txt")` | Satisfied from the in-memory central-directory name map; no additional archive I/O |
| Member uses unknown method id | Listing succeeds; reading raises `UnsupportedFeatureError` |
| Shrink (1) or Implode (6) member | Decodes in core; `compression` is `SHRINK` or `IMPLODE` |
| Shrink or Implode member from a pipe whose size is only in a data descriptor (bit 3) | `UnsupportedFeatureError`: neither method marks its end |
| Reduce (2 to 5) or DCL Implode (10) member | Decodes in core; `compression` is `REDUCE` or `DCL_IMPLODE` |
| Reduce member from a pipe whose size is only in a data descriptor (bit 3) | `UnsupportedFeatureError`: Reduce does not mark its end; a DCL Implode member reads |
| Shrink stream whose code table fills with no partial clear | `CorruptionError` (`unzip` and 7-Zip 26.05 refuse it too) |
| Deflate64/Zstd/PPMd member, backend present | Decodes via the shared codec layer |
| Deflate64/Zstd/PPMd member, backend absent | `PackageNotInstalledError` |
| Optional ZIP codecs all installed | `format_availability(ZIP)` is FULL |

### Requirement: Decode ZIP member bodies through the shared codec layer

The ZIP backend SHALL decode unencrypted member data through the shared
`compressed-streams` codec layer rather than stdlib `zipfile`'s internal
decoders. It SHALL locate a member's raw compressed bytes via a bounded
local-file-header parse (fixed header + local name/extra lengths, with an
absurd data-offset cap) and a slice over the source, then dispatch by ZIP
method id to the codec's default backend.

Member reads SHALL verify `member.hashes["crc32"]` through the shared
`VerifyingStream` when a CRC is surfaced. A corrupt member body SHALL raise
`CorruptionError` (or `TruncatedError` when the payload is cut short) via the
shared translation.

Codec settings 7-Zip writes or names but this reader cannot decode SHALL raise
`UnsupportedFeatureError`, not `CorruptionError`. An LZMA (method 14) member whose
properties byte is a valid `lc`/`lp`/`pb` triple with `lc + lp` over 4 (`7z a -tzip
-mm=LZMA:lc=8`; liblzma decodes up to 4) is one, decided by the same check as a 7z LZMA
coder; a properties byte of 225 or more stays `CorruptionError`. A PPMd (method 98)
member with restore method 2 is another (7-Zip: "Unsupported Method"); a restore method
above 2 SHALL raise `CorruptionError` (7-Zip: "Data Error"). Under ZipCrypto these
settings are decrypted data, so the Password rules of `dev-docs/formats/zip.md` say what
they raise.

A member's compressed data SHALL be one stream of its codec and nothing else, as 7-Zip
23.01 reads it (DR-3). A byte of it the codec leaves after the stream's end, a zero byte
too, and a further stream there, SHALL raise `CorruptionError` (`DataAfterEndError`)
once the output before it is read, whatever the declared size and CRC cover, for every
method and for encrypted members too, with an accelerator on or off, except as
`compressed-streams` allows for rapidgzip on a DEFLATE member (a second stream that
holds the last point of rapidgzip's index, with a size and CRC that cover both, reads as
both). The exception is a Zstd member: RFC 8878 defines Zstd data as one or more frames,
so every frame, skippable ones too, SHALL be read as a `.zst` file's are
(`compressed-streams`), and only bytes after the last frame that start no frame SHALL
raise. An LZMA member without the end-marker flag (general-purpose bit 1) and a PPMd
member end at their declared size: their input SHALL end there too (after an end marker
right at that size for LZMA, and after PPMd8's end mark, which a member SHALL carry), so
a declared size short of the stream's data SHALL raise `CorruptionError`, not
`TruncatedError`. One zero byte after LZMA data without an end marker reads, as 7-Zip's
encoder sometimes flushes it past the decoder's last read.

#### Scenario: ZIP codec-layer decoding

| Case | Expected |
| --- | --- |
| STORED / DEFLATE / BZIP2 / LZMA member, unencrypted | Decodes via the shared codec layer; CRC verified through `VerifyingStream` |
| LZMA member with compressed data after its end marker (a second stream, or one zero byte), whatever the declared size covers | `CorruptionError`, as 7-Zip reports "Data Error" |
| LZMA member without an end marker (bit 1 clear), with junk after its data or a declared size 1000 bytes short of it | `CorruptionError`, not `TruncatedError` (7-Zip: "Data Error") |
| PPMd member with junk or zero bytes after its end mark, a declared size 1000 bytes short of its data, or no end mark | `CorruptionError`, not `TruncatedError` (7-Zip: "Data Error") |
| DEFLATE, Deflate64, BZIP2 or Zstd member with junk or zero bytes after its stream (after its last frame for Zstd), or a DEFLATE, Deflate64 or BZIP2 member with a second stream, accelerator off or on | `CorruptionError` (7-Zip: "There are some data after the end of the payload data") |
| DEFLATE member with a second stream that holds the last rapidgzip index point, declared size and CRC covering both, `use_rapidgzip=ON` | Decodes both streams; with the accelerator off, `CorruptionError` |
| Zstd member with a second frame or a skippable frame after its first, declared size and CRC covering all of it | Decodes every frame, as a `.zst` file does; a declared size or CRC that stops at the first frame raises `CorruptionError` |
| DEFLATE64 (method 9) member, `inflate64` backend present | Decodes; absent backend → `PackageNotInstalledError` |
| ZSTD (method 93 or 20) / PPMD (method 98) member, backend present | Decodes; absent backend → `PackageNotInstalledError` |
| XZ (method 95) member, as 7-Zip writes it with `-mm=XZ` | Decodes in core; lists `CompressionAlgorithm.XZ` |
| XZ member with a second xz stream, or stream padding (groups of four zero bytes) between or after its streams, declared size and CRC covering all of it | Decodes every stream, as an `.xz` file does (7-Zip reads it too) |
| XZ member with junk, or zero bytes that do not fill a group of four, after its last stream | `CorruptionError` (7-Zip: "Data Error", or "There are some data after the end of the payload data") |
| Unsupported/unknown method id | `UnsupportedFeatureError`; no guessed output |
| Corrupt member body | `CorruptionError` / `TruncatedError` |
| LZMA member, `lc + lp` over 4 (`-mm=LZMA:lc=8`) | `UnsupportedFeatureError` naming `lc` and `lp` |
| PPMd member, restore method 2 / 3–15 | `UnsupportedFeatureError` / `CorruptionError` |

### Requirement: Read a non-seekable ZIP source in one forward pass

A ZIP read from a non-seekable source SHALL be read under `pipe=True` in one forward
pass over the local headers, with the central directory read after the last member.
Without `pipe=True` (under `streaming=False` or `streaming=True`) it SHALL raise
`StreamNotSeekableError` at open, naming `pipe=True`. Under `pipe=True` a seekable
source SHALL be read the same way, by its local headers (`access-mode-and-cost`). The
library MUST NOT buffer, spool, or copy the source into seekable storage. The member
data `extract_all` stages in the destination (`safe-extraction`) is
extraction output, not a copy of the source. What the pass keeps SHALL be bounded: the
directory and end records by the listing limits, and the member data it keeps (a
password-confirmation prefix, a short member that may turn out to be a link) by fixed
caps.

Each member's data ends where its local header says, or, when bit 3 defers the sizes to
a data descriptor, where its codec's end marker is (DEFLATE, Deflate64, bzip2,
Zstandard, LZMA with the end-of-stream marker, PPMd with its end mark), followed by the
descriptor; a STORED bit-3 member ends at a descriptor whose CRC and size match the
bytes before it and that a ZIP signature follows. A bit-3 codec member the pass reads
past (nobody read it to its end) SHALL be decoded no further than the byte past the
symlink target cap, then the reparse prefix a file read reads (a Windows reparse buffer
and one byte), and one byte past that prefix, since only a decode that returns nothing
tells bit-3 data it has ended there; the two reads stop at the same place. Where its
codec has not ended by then, it ends as a STORED one does, matched on its size and the
signature after the descriptor: decoding the rest costs what no limit bounds. A bit-3
member nobody reads that is encrypted under a codec ends the same way, so passing it
needs no key. A bit-3 LZMA member without the end-of-stream marker has no end its codec
can find: its read SHALL raise `UnsupportedFeatureError`. A bit-3 PPMd member without an
end mark fails its decode, as from a file. A bit-3 codec member whose decode fails or
cannot find its end SHALL be passed by the same scan for its descriptor on its stored
bytes, with no key. The scan starts at the last 4 MiB the decode read and counts the
bytes before them into the size it matches; a decode that read more than that past the
data's end leaves the descriptor behind the scan's start, and the pass SHALL then end
with the scan's error. A bit-3 PPMd member that `pyppmd` decodes runs in a child
process, like every such PPMd member, except under `process_isolation=NONE`, which SHALL
decode it in-process, fed in pieces. Several password candidates SHALL be confirmed on a
kept prefix of the member's data (`archive-reading`, "A unit read once").

`stream_members()` SHALL yield each member with what its local header gives: `mode`,
`create_system` and `comment` are `None`, `uid` and `gid` are `None` even when the local
extra field carries them, the type is `FILE` or `DIRECTORY` from the name (a name ending
in `\` is a `DIRECTORY`), and `member_state_final` is `False` (`archive-data-model`).
Once the directory has been read, before the pass ends, each member SHALL be updated in
place from its directory entry, matched by offset, as the same archive read from a file
lists it, and `is_current` SHALL follow the directory order; member ids
stay those the pass gave at the yield (an unlisted local entry's id is not reused), and
the listing stays in data order. A local entry no directory entry points to SHALL be
dropped from the listing and reported as `ARCHIVE_UNLISTED_DATA`. The walk SHALL stop at
the first bytes after a member that are no local header and keep the rest of the stream;
a directory entry that points into the kept bytes (bytes a writer left between two
members, or a second archive appended with `cat`) SHALL be read from them at that offset
and yielded before the pass ends, and no other local header there SHALL be read. One
whose bytes the listing limits dropped SHALL end the pass with `ResourceLimitError`.
Every byte each attempt there consumes, a member read or a local header that fails to
parse, SHALL be counted, and an entry reached once the count equals the bytes the pass
holds SHALL end the pass with `CorruptionError` before it is read. A local header there
that does not parse SHALL fail its entry at the end of the pass with the parse error as
its cause. A stub with no local header within `SFX_MAX`, the stream ending there on an
end record, SHALL be read as the tail, so an archive with no local header behind a stub
lists as from a file. A file-shaped member flagged as a Windows reparse point whose
data is not a reparse buffer stays a file; a directory-shaped one stays a link with no
target, as from a file. The cost receipt SHALL be `REQUIRES_SCANNING`, `DIRECT`,
`FORWARD_ONLY`; `member_count` and `comment` SHALL be `None` and
`members_report_if_available()` SHALL return `None` until the directory has been read.

Four things SHALL fail the member they name once the directory has been read: a size or
CRC from a data descriptor that differs from the central entry; a local header whose
CRC, sizes or encryption flag the central entry contradicts (a central CRC-32 of 0 over
data against a non-zero local one is none: a file or link takes the local value, and a
directory keeps no digest, as from a file); two same-name members whose directory order
reverses their file order; and a directory entry with no local entry. `stream_members()`
SHALL raise `CorruptionError` at the end of the pass for each but the reversed pair,
which only updates the members. A local header that stores another name than the
directory entry SHALL NOT fail the member: the member takes the directory's name, and a
file or link reports `MEMBER_LOCAL_HEADER_DIFFERS`, as a file read reports it
(`dev-docs/formats/zip.md`, Guarantees). Nor SHALL one that names another compression
method, unless one of the two is WinZip AES (99): the pass decoded by the local method,
as a file read decodes, and a file or link reports `MEMBER_LOCAL_HEADER_DIFFERS`, as a
file read reports it once the member's local header passes its checks, before the data
is decoded: so also when the data then fails on a CRC or size the directory contradicts
(a size the overlap guard refuses aside, below). Method 99 in both headers SHALL fail
the member when the two AES records differ in any field (version, strength, real method)
or one is missing or unparseable; the message names the fields, or the side that lacks a
record. `extract_all` settles them as `safe-extraction` states. A directory entry
pointing at a local header an earlier entry already took SHALL end the pass with
`CorruptionError`.

The pass MAY differ from a file read on crafted archives (DR-5a): the descriptor
mismatch (a STORED member's, or a descriptor planted in the data of a bit-3 codec member
the pass reads past) and the reversed pair fail a member the file read writes; bytes
between a bit-3 codec member's end and its descriptor, refused from a file, are counted
into the member; the first of several inconclusive password candidates wins; WinZip AES
in the directory over another local method fails with `EncryptionError` where a file
read raises `CorruptionError`; so does a local AES strength other than the directory's,
and an AE-1 local record over an AE-2 one fails on its CRC-32 and a missing local record
with `UnsupportedFeatureError`, each during the pass, where a file read raises
`CorruptionError` on the records; a member whose directory names another method and a
compressed size the file read's overlap guard refuses reports
`MEMBER_LOCAL_HEADER_DIFFERS` from the pass, which keeps no such bound, and nothing from
a file (both raise `CorruptionError`; under `STRICT` the pass raises the report). It MAY
also differ in these: a damaged bit-3 codec member can fail with another
`CorruptionError` subclass, and ends the pass, losing the members after it, if its
decode read more than 4 MiB past the data's end; a bit-3 codec member whose stream runs
on into its descriptor reads, where a file read raises `TruncatedError` at the stated
compressed size; a bit-3 LZMA member without the end-of-stream marker is refused where a
file read reads it; a bit-3 member followed by bytes that are no ZIP record ends the
pass (`UnsupportedFeatureError` when STORED) where a file read reads it; in
`extract_all`, a link member the pass wrote as a file keeps the error its data read gave
(no password: `EncryptionError`, where the file read reports `LinkTargetNotFoundError`);
and an archive-wide refusal the directory or end record makes is raised by a file read
before anything is written and by the pass after every member is written. A policy that
raises on `MEMBER_LOCAL_HEADER_DIFFERS` or `MEMBER_LOCAL_CRC_USED` is the same: a file
read raises when it lists or opens the member, the pass once it has read the directory.
A run that stops before the end of the pass, for these or any other reason, places no
member (`safe-extraction`), so no link is left on disk as a file holding its target.

The data the pass keeps of short members until the directory says which are links SHALL
NOT be charged to the listing limits: an archive a file read lists within them SHALL
list from a pipe too, however many small files it holds, except that a link whose own
data was dropped (below) is listed without its target. The pass SHALL hold at most
`max_metadata_bytes` of that data, dropping the longest first; a link whose data was
dropped SHALL be listed with `link_target` unset and `SYMLINK_TARGET_UNAVAILABLE` with
reason `"target_data_dropped"`, unless the member is flagged as a reparse point and its
dropped data is no buffer as a file read reads one, which is re-typed as from a file.
The rest of the listing SHALL stand, except under `DiagnosticPolicy.STRICT`, which
refuses the archive on that integrity code. This differs from a file read only for a
target at least as long as `max_metadata_bytes` of short members' data before it, and
for an encrypted reparse point nobody read, whose dropped ciphertext the pass does not
decrypt: it stays a link with no target where a file read with the password may
re-type it. The archive comment SHALL be weighed against
`max_metadata_bytes` once the pass reads the end record, as a file read weighs it.

#### Scenario: non-seekable read matrix

| Case | Expected |
| --- | --- |
| Non-seekable ZIP with default `streaming=False` | `StreamNotSeekableError` at open, naming `pipe=True`; no reader |
| Non-seekable ZIP with `pipe=True` | Opens; `stream_members()` and `extract_all()` read every member in one pass; after the pass the members equal the file read's |
| Implementation lacks seekable source | No implicit seekable-copy, temp-file, or spool fallback of the source; the member data `extract_all` stages is not one |
| `stream_members()` from a pipe, a Unix symlink member | Yielded as `FILE`, `member_state_final` false; after the pass `SYMLINK` with its target |
| Same, pass left (or reader closed) before the central directory | Stays `FILE` with `member_state_final` false, also after its data was read to the end |
| A pipe, many small files whose data passes `max_metadata_bytes`, a symlink after them | Lists every member and the link's target, as a file read does |
| `extract_all()` from a pipe, a Unix symlink member | The link is made when the member is placed, after the directory is read; the filter sees it once, as a symlink |
| `extract_all()` from a pipe that stops before the end of the pass (`abort_on`, `on_error="stop"`, a limit, a `STRICT` refusal at the directory, or any other reason) | No member is placed; the destination holds nothing the run wrote |
| Bit-3 STORED members (stdlib `zipfile` writing to a pipe) | Each ends at its descriptor; contents as from a file |
| Bit-3 LZMA member without the end-of-stream marker | `UnsupportedFeatureError` at that member |
| Bit-3 PPMd member, `process_isolation=NONE` | Decoded in-process |
| Two same-name members whose directory order reverses their file order | `is_current` from the directory order; `stream_members()` raises nothing |
| A data descriptor that understates a STORED member, `stream_members()` | `CorruptionError` at the end of the pass |
| A local entry the directory does not list | Dropped from the listing; `ARCHIVE_UNLISTED_DATA` |
| Bytes between a sized member and the next | Every member read, as from a file |
| `cat first.zip second.zip` | The second archive's members, as from a file; the first's yielded, then dropped with `ARCHIVE_UNLISTED_DATA` |
| A member the directory places in bytes the listing limits dropped | `ResourceLimitError` |
| Entries placed in the kept bytes whose data or headers overlap, at any listing limits | `CorruptionError` once they have consumed the bytes held |
| A stub, then an archive with no local header (an empty one), `format=ZIP` | Opens with what the directory lists, as from a file |
| `reader.info` during the pass, then after it | `member_count` and `comment` `None`, then the directory's |

### Requirement: Map ZIP member metadata to ArchiveMember

The ZIP backend SHALL map each `ZipInfo` to `ArchiveMember` with these field
rules:

| Field | Mapping |
| --- | --- |
| `mode` | The permission bits of `external_attr >> 16`, only for Unix entries whose high word is non-zero; otherwise `None` (a Unix entry with DOS attribute bits only has no mode, as unzip 6.00 reads it) |
| timestamps | DOS `date_time` base (naive local wall-clock, 2s granularity, 1980 sentinel → `None`); NTFS extra `0x000A` UTC FILETIMEs override present fields; the access and modification times of a PKWARE Unix `0x000d` or Info-ZIP old Unix `0x5855` field override those, unless the blob holds an Extended Timestamp with data or the field follows a `0x7855` or `0x7875` (as unzip 6.00 reads them), the last such field winning; Extended Timestamp `0x5455` UTC Unix times override present fields |
| `type` | Infer from Unix mode when available (a device, FIFO or socket mode is `OTHER` when the entry stores no data, `FILE` with `MEMBER_SPECIAL_FILE_HAS_DATA` when it does, `extra["special_file_type"]` whatever the type, a directory-marked or reparse-flagged entry over such a mode included); otherwise directory marker and symlink hints. The directory marker is a trailing `/` on the decoded name that `name` comes from, or a trailing `\` when the entry is DOS/Windows-origin, so the type is the same on every host OS and Python version. A directory marker with `file_size > 0`, or with `file_size == 0` and a body larger than an empty one of its method (0 stored, 2 deflated, 14 bzip2, 19 LZMA; any body for another method), stays `DIRECTORY` and emits `MEMBER_DATA_IGNORED` with both sizes; one declaring data carries its stored CRC-32 in `hashes` (the central directory's, or the local header's on a listing from local headers) and `open()` on it, or the stream `stream_members()` yields for it (from a pipe too, unless the entry is bit 3: see "Two shapes read differently from a pipe"), decodes and verifies the data like a file's, unless the CRC field is 0, in which case it carries no digest: where that CRC was the entry's only check (unencrypted, ZipCrypto) `DIGEST_UNVERIFIABLE` (`reason="no_integrity_anchor"`) is reported and the bytes are delivered unchecked, while a WinZip AES entry (AE-1 with a zeroed field, or AE-2, which stores 0 by design) is verified by its HMAC, with no digest and no report |
| `uid`, `gid` | From the owner extra fields in blob order, as unzip 6.00 reads them: each `0x7875` (Info-ZIP new Unix, version 1, ids of 2, 4 or 8 bytes) or `0x7855` (Info-ZIP Unix type 2, exactly 4 bytes) decides afresh, readable or not, a `0x7855` after a `0x7875` being ignored; `0x000d` (PKWARE Unix) and `0x5855` (Info-ZIP old Unix) count only when neither came before, the last one holding ids winning. An empty `0x7855` or an 8-byte `0x000d` or `0x5855` holds no ids and is not damage. `stream_members()` yields `None` for both until the directory is read |
| `uname`, `gname` | Always `None`: no ZIP extra field records them |
| `compression` | `compress_type` mapped to `CompressionMethod` |
| `is_encrypted` | `flag_bits & 0x1 != 0`, or `compress_type == 99` (WinZip AES) whatever bit 0 says |
| `extra["zip.extra_fields"]` | The central directory extra fields no value was taken from, as `{tag: data}`, the first of several with one tag; a tag any copy of which gave a value, and the ZIP64, WinZip AES and Strong Encryption fields, are left out. Absent when nothing is left |

Invalid DOS or NTFS timestamp values SHALL fall through to the next valid
precedence layer or `None` and emit `MEMBER_TIMESTAMP_INVALID`, whose `field`
SHALL name the member attribute: `modified` for the DOS stamp and the NTFS
modification time, `accessed` for the NTFS access time, and `created` or `ctime`
for the NTFS creation time, by the same host rule that fills those fields. With
`read_link_targets=True` (the default), if listing cannot read an encrypted
symlink target because no correct password is available, `link_target` SHALL
remain unset and `SYMLINK_TARGET_UNAVAILABLE` SHALL be emitted with reason
`"password_required"`. When a ZipCrypto target's data fails its integrity check
under a password only the verification byte vouched for (rule 1 of the Password rules in
`dev-docs/formats/zip.md`), the reason SHALL be `"password_or_damage"` and the message
SHALL name both causes. With `read_link_targets=False`, listing reads no symlink target
and emits nothing for it (`archive-reading`, "Link targets stored as member data are
read only when configured"). Diagnostic payloads SHALL not include passwords,
candidates, provider returns, key material, or decrypted target bytes. Under `RAISE`,
listing halts with `DiagnosticRaisedError`.

#### Scenario: ZIP metadata matrix

| Case | Expected |
| --- | --- |
| Unix entry with non-zero `external_attr >> 16` | `member.mode` is its permission bits (`0o644 << 16` gives `0o644`) |
| Unix entry whose `external_attr` holds only DOS bits (`0x20`) | `member.mode is None`, never `0` |
| Non-Unix entry or missing attrs | `member.mode is None` |
| Only an Info-ZIP old Unix `0x5855` field (macOS `ditto`) | `modified` and `accessed` are timezone-aware UTC from it |
| A vendor extra field archivey does not read | `extra["zip.extra_fields"]` maps its tag to its data |
| Extended Timestamp carries modification time | `member.modified` is timezone-aware UTC from `0x5455`, overriding DOS / NTFS |
| NTFS FILETIMEs present, no Extended Timestamp, DOS-attribute host | Present `modified` / `accessed` / `created` fields are timezone-aware UTC from `0x000A` |
| Creation time stored (NTFS or Extended Timestamp third time), FAT / OS2 / NTFS / VFAT host | `created` holds it (the Extended Timestamp wins); `ctime is None` |
| Creation time stored, Unix or any other host | `created is None`; `ctime` holds it (7-Zip and libarchive on Linux and macOS store `st_ctime`) |
| Written by Info-ZIP `zip` on Unix (extra field `0x7875`) | `uid` and `gid` are the file's owner ids; `uname` and `gname` are `None` |
| Owner field in the local header only, read from a pipe | The pass yields `uid` and `gid` `None`, as a file read lists them, and `TRUSTED` as root leaves the same owner on disk from both |
| `0x000d` with ids, then a `0x7855` of 2 bytes | `uid` and `gid` `None`, `MEMBER_HEADER_RECORD_SKIPPED` for the `0x7855`, as unzip 6.00 gives no owner |
| Deciding owner field cut short, too short for its ids, a `0x7855` neither empty nor exactly 4 bytes, or a `0x7875` with an id size other than 2, 4 or 8 bytes | `uid` and `gid` `None`; `MEMBER_HEADER_RECORD_SKIPPED` with `record="unix_owner"` and `record_id` the tag |
| `flag_bits & 0x1`, or method 99 with bit 0 clear | `member.is_encrypted is True` |
| Unix-origin entry named `a\` | `FILE` named `a\` on every host OS |
| DOS-origin entry named `a\` | `DIRECTORY` named `a/` on every host OS; any data it declares is not reachable (no `open()`, extraction writes an empty directory) and `size` still reports it |
| Header name without a trailing `/`, Unicode Path field `dir/` | `DIRECTORY` named `dir/` on every Python version |
| Out-of-range NTFS or DOS timestamp | Fallback value used; `MEMBER_TIMESTAMP_INVALID` counted and may attach to member |
| Timestamp diagnostic resolves to `RAISE` | Listing halts with `DiagnosticRaisedError` |
| Encrypted symlink target unavailable | Listing continues with `link_target=None`; `SYMLINK_TARGET_UNAVAILABLE` contains no secret |
| ZipCrypto symlink target fails its integrity check under an unconfirmed password | Listing continues with `link_target=None`; `SYMLINK_TARGET_UNAVAILABLE` with reason `"password_or_damage"` |
| Encrypted symlink, `read_link_targets=False` | Listing reads no target data; `link_target=None`; no diagnostic |

### Requirement: Join split and spanned ZIP sets

7-Zip's `-v` byte-splits one finished single-disk ZIP into
`name.zip.001 … name.zip.00N`, exactly as it splits `name.7z.NNN`. An SFX split
names the same slices `name.exe.001 … name.exe.00N` (stub `name.exe` is not a
sibling). Windows 7-Zip keeps the archive extension (`name.zip.001`) and writes
the stub as `name.exe`. With every
part `1..N` present beside the one named, `open_archive` SHALL concatenate them
and read the result as the ordinary ZIP it is, from any part **or from a
stub-only `name.exe` that has no archive magic** (including under an explicit
`format=ZIP`; a `format=` naming a different container is `ArchiveyUsageError`),
reporting
`ArchiveInfo.is_multivolume = True` and `ArchiveInfo.extra["zip.volume_count"] = N`
(not `ArchiveMember.extra`, which stays empty).
A gap in the numbering SHALL raise `TruncatedError`. A lone `.zip.NNN` (or
SFX `.exe.NNN`) part whose siblings are not on disk SHALL raise the same
`TruncatedError`, naming the missing parts. A named part that is not on disk itself
SHALL raise `FileNotFoundError`, like any other missing path.

Info-ZIP's `zip -s` (and WinZip) writes a spanned set, `name.z01 … name.zNN`
(`name.z100` and on past 99 parts) and last `name.zip`, whose end record names the
last disk and whose entries are addressed by `(disk, offset-within-disk)`. When
`name.zip`'s end record names more than one disk (the ZIP64 locator's disk count when
there is one) and every part it names is beside the one named, `open_archive` SHALL
join the parts in order, from any part, and read every `(disk, offset)` pair, the
directory's and the ZIP64 record's included, as that part's start in the join plus
the offset, reporting `is_multivolume` and `zip.volume_count` as for a split set. A
part it names that is missing SHALL raise `TruncatedError` naming it. A `name.zip`
whose end record names one disk SHALL be read alone, whatever `.zNN` sits beside it.

Every other split/spanned signal SHALL raise `TruncatedError` rather than mis-read
data: a `.zNN` or `.zip.NNN` name read alone (no set found beside it, or volume
discovery off), an end record or ZIP64 locator naming more disks than the parts given
(a `.zip` read alone, or an explicit list of the wrong length; a classic `0xFFFF` is
the ZIP64 sentinel, not a disk number). An end record placing the directory on a disk
after its own, or an entry on a disk the set does not have, SHALL raise
`CorruptionError`.

#### Scenario: multi-volume ZIP join and refusal

| Source | Expected |
| --- | --- |
| A complete 7-Zip `.zip.NNN` or SFX `.exe.NNN` set, named at any part | Lists and reads every member, data across a part boundary included |
| A complete `zip -s` set, named at the `.zip` or any `.zNN`, or listed in order | Lists and reads every member; `zip.volume_count` is the part count |
| A `zip -s` set with a ZIP64 end record and locator | Same |
| A `zip -s` set with a `.zNN` missing | `TruncatedError` naming it |
| The `.zip` of a `zip -s` set alone | `TruncatedError` saying how many parts the set has |
| A `.zNN` with no `.zip` beside it | `TruncatedError` |
| A `.zip` naming one disk beside a stray `.z01` | Read alone |
| An incomplete `.zip.NNN` set | `TruncatedError` |

### Requirement: List a ZIP whose end record is missing

When neither the search nor the step over the directory finds an end record, the
reader SHALL list the members the local-header walk found and then raise the error the
walk met, in the words a read from a pipe uses for the same bytes, as a cut TAR lists
and raises: `members()` raises, `members_report()` returns the members with the error,
iteration yields them and then raises, and `extract_all()` writes them and then raises.
Each member SHALL be what its local header says, as a pipe read lists it before its
directory: no `mode`, `create_system` or comment; a bit-3 member takes its CRC and
sizes from its data descriptor, and a read checks the data against them. A member whose
data the file cuts, or whose descriptor the walk does not find, SHALL be listed last,
and reading it SHALL raise the walk's error. A member whose local signature alone is
damaged SHALL be listed and passed as a forward read passes it.
`ArchiveInfo.member_count` SHALL be `None`. With no member before the walk's error,
`open_archive` SHALL raise it. A walk that meets more local headers than `max_members`
SHALL stop there and the archive SHALL open; the listing then raises
`ResourceLimitError` as when the directory's entries cross the limit: a streaming pass,
from a file as from a pipe, yields the members before it first, and a random-access
listing lists none. After that streaming pass, `members_report_if_available()` SHALL
return `None`, as for a pipe read.

Two shapes read differently from a pipe, which decodes each member as it passes:

- A deflated or encrypted bit-3 member whose descriptor states a size or CRC its data
  does not have. The file read decodes nothing at open, as it does not check a
  directory's sizes either, so it lists the member's size and CRC32 as the descriptor
  states them; the pipe read lists the size it measured, and no CRC32 when its data did
  not match the descriptor's. Both refuse the member's data, in different words: from
  a file by the size, digest or declared ratio check, from a pipe at the end of its
  data.
- A bit-3 directory that declares data. The pipe read reaches the directory before
  its data descriptor, so it has no size for it, and `stream_members()` yields `None`
  for it where the file read, and a pass over a seekable source, yield a stream of the
  bytes. Telling a bit-3 directory with data from an empty one would mean decoding its
  data before the pass yields it, which for an encrypted entry asks for a password the
  caller may never need; so the pass does not, and the data goes past unread.
  `MEMBER_DATA_IGNORED`, reported when the central directory arrives (on any
  listing, not only a pass), says that a pass over a source that cannot seek yields no
  stream for it and that `open()` from a seekable source delivers the bytes. In a ZIP
  with no central directory, the file read lists the CRC32 the data descriptor states,
  as for a file; the pipe read lists none for the directory.
- Junk after a bit-3 member: the two raise in different words.

Both write the same files.

#### Scenario: ZIP with no end record

| Archive, three members | Expected |
| --- | --- |
| Cut where the directory starts | Three members listed and read, then `TruncatedError` naming the end after 3 members |
| Cut inside the directory, or right before the end record | Three members, then `TruncatedError`: the stream ends inside the central directory |
| Cut inside the third member's data | Three members, then `TruncatedError` naming member #2, which its read raises too; the first two read |
| Cut where the directory starts, the second member's local signature damaged | Three members, then `TruncatedError`; the second one's read raises `CorruptionError` |
| Cut inside the second local header | One member, then `TruncatedError` naming local header #1 |
| `JUNK` where the directory should start | Three members, then `CorruptionError`: the bytes after member #2 are not a ZIP header |
| `JUNK` after a whole directory, where the end record should be | Three members, then `CorruptionError` naming the bytes after the central directory |
| Cut inside the first local header | `TruncatedError` at open |
| Any of these with bit-3 members | The same members, each with its descriptor's CRC and sizes; a pipe read lists and extracts the same, and for a cut raises in the same words (junk after a member raises in different words, as above) |
| A deflated bit-3 member whose descriptor states an uncompressed size of 2^62 or 2^64 − 1, or a wrong CRC, cut inside the directory | Listed with that size and CRC32; its read and its extraction fail; from a pipe it is listed with the 11 bytes it holds, without the wrong CRC32, and its read fails; both listings raise the same `TruncatedError`; nothing is written |

### Requirement: Read members past 4 GiB of a macOS Archive Utility ZIP

macOS Archive Utility stores a member's sizes modulo 2³², as it does the offsets
(`dev-docs/formats/zip.md`, Directory rules). An entry carries its marks
when its version made by is `0x0315` (Unix, 2.1), general-purpose bit 3 is set and
bit 0 (encryption) clear, and its central extra field is one old Info-ZIP Unix (`UX`,
`0x5855`) field and nothing else. Anyone can copy the marks, so they SHALL only gate
the corrections below, each checked against the archive's own bytes; under a ZIP64
end record nothing is corrected.

- **Compressed size.** When the directory starts past 4 GiB, the walk SHALL hold back
  each marked entry until it has corrected the next entry's offset, and SHALL measure
  the marked entry's data from its local header's data start to the next entry's
  local header, or to the directory for the last entry, less the 16-byte signed data
  descriptor. When that length exceeds the stored compressed size by a positive
  multiple of 2³², the entry SHALL take it. The entry after a marked one SHALL look
  for its local header at its stored offset plus each multiple of 2³² in turn, from the
  first not below the end of the members before it, and keep the first whose name
  matches; the data start SHALL come from the same local header read. A read from a
  pipe measures from the local headers its pass met.
- **Size, stored members.** The size SHALL be the compressed size when the two agree
  modulo 2³².
- **Size, deflated members.** The size is the stored size plus a multiple of 2³² that
  is at most 1032 times the compressed size (a 258-byte match takes two bits at the
  least). No lower bound applies, since empty stored blocks pad a valid stream without
  bound. When only the stored size fits, it SHALL be the member's size. When several
  fit, `size` SHALL be `None`, with `extra["size_mod_2_32"]` holding the stored size;
  the key SHALL stay after a read fills `size` in. An entry with no CRC-32 SHALL keep
  the stored size instead of `None`, since nothing can check a read against it. When none fits (a damaged entry),
  the stored size SHALL stay, and the read fails on it.
- A member whose sizes were corrected or left unknown SHALL emit `MEMBER_SIZE_WRAPPED`
  with `SizeWrapContext` (advisory, as `ARCHIVE_OFFSET_WRAPPED`). Its message SHALL say
  the archive was written past 4 GiB only for a corrected size, not an unknown one.
- **Reading a member of unknown size.** A read from a file SHALL decode the member
  with no declared size, under the usual limits. Once a read reaches the end, the
  length SHALL be refused with `CorruptionError` unless it equals the stored size
  modulo 2³² and is at most 1032 times the compressed size, then the CRC-32 SHALL be
  checked, and only then SHALL `member.size` take the length. A pipe pass that decoded
  the member to its end with the directory's CRC-32 SHALL keep the size it counted
  when the directory leaves it unknown; for a bit-3 member it reads past, that is one
  whose codec ended within the symlink target cap, and one whose data runs past the
  cap keeps `size` `None`, as from a file. Until its size is filled in, such a member's
  `member_state_final` SHALL be `False`; it SHALL be `True` once the size is filled
  in, and stay `False` when a `streaming=True` pass ends or the reader closes without
  filling it: they stop the read without establishing the size (`archive-data-model`).

#### Scenario: members past 4 GiB with Archive Utility's marks

| Archive (a sparse layout; every entry marked) | Expected |
| --- | --- |
| A short member, a stored member of 2³² + 2²⁹ zero bytes, a short member | From a file and a pipe: the large member's size and compressed size are 2³² + 2²⁹, the members after it read, one `MEMBER_SIZE_WRAPPED` and the offset corrections |
| The same without the `UX` fields | The stored sizes stay and the last member's read fails, as in the previous requirement |
| A deflated member of 2³² + 100 zero bytes, about 4 MiB compressed | `size` is `None` and `extra["size_mod_2_32"]` 100 at listing; `DiagnosticPolicy.STRICT` lists it; a read to the end yields 2³² + 100 bytes and fills in `size`, and the key stays |
| A deflated member of 100 bytes padded with empty stored blocks to about 10 MB, stored size 100 | `size` is `None`, not 2³² + 100, and `member_state_final` `False`; a read yields 100 bytes and fills in `size`, and the flag reads `True`; with no read, it still reads `False` after the reader closes |
| The same, one pass | After the pass, from a pipe (`pipe=True`), the member reads `True` with the size the pass counted; from a seekable source under `streaming=True` the caller did not read, `False` with `size` `None` |
| The same with 5000 bytes, past the symlink target cap, `pipe=True` from a pipe, not read | After the pass the member reads `False` with `size` `None`, as from a file: the pass decoded it only to the byte past the cap |
| A deflated member whose stored size is over 1032 times its compressed size | The stored size stays; the read raises `TruncatedError` |
| A stream decoding to 101 bytes against a stored 100 | `size` is `None`; the read raises `CorruptionError` and `size` stays `None` |
| A stream of unknown size with a wrong CRC-32 | The read raises `CorruptionError` and `size` stays `None` |
| A stored entry `d/` with no CRC-32 and 2³² + 2²⁹ bytes of data | Its sizes come from the layout, with one `MEMBER_SIZE_WRAPPED`; the member after it reads |
| A small deflated member | Untouched: no diagnostic, no `size_mod_2_32` |

### Requirement: Apply max_members while reading a ZIP directory

`ListingLimits.max_members` SHALL be charged as the central directory is walked, in
every access mode and by every walk (the listing, and the index pass `member_count`
runs when it comes first), so `stream_members()` and iteration are not
an escape hatch. An end record that declares more entries than `max_members`, in a
directory at least 46 bytes per declared entry long, SHALL be refused at
`open_archive` with `ResourceLimitError`. A declared count the directory cannot hold is
a wrong field (reported as a count mismatch: `dev-docs/formats/zip.md`, Guarantees), and
the walk charges the entries really there: past `max_members` it SHALL raise
`ResourceLimitError`. The members listed before the limit SHALL read, also when they are
opened before the listing reaches it. The listing holds the directory's entries until
the walk ends, to list in data order; how their text is weighed is in the Guarantees
section of `dev-docs/formats/zip.md`.

A forward pass over a non-seekable source has no directory to read first: it SHALL
charge `max_members` on the local headers as it yields members, and again on the
directory's entries as it reads them, and SHALL weigh the directory's names, extra
fields and comments against `max_metadata_bytes` as they arrive, raising
`ResourceLimitError` past either.

#### Scenario: ZIP member limit

| Archive, `max_members=2` | Expected |
| --- | --- |
| Three entries, end record declares 3 | `ResourceLimitError` at open |
| Three entries, end record declares 1 | Opens; the listing, iteration or `stream_members()` raises `ResourceLimitError` at the third entry |
| The same, `streaming=True`, each stream read as `stream_members()` yields it | The first two members read in full, then `ResourceLimitError` |
| Three entries from a non-seekable source, `pipe=True` | The first two members yielded, then `ResourceLimitError` at the third local header |
| Three entries from a file, then 1 MiB of other bytes (the end record past the search window) | Opens without reading the third member's data or the tail; the listing raises `ResourceLimitError`, as at the third directory entry |

### Requirement: Decode unflagged ZIP member names by UTF-8-validity sniff

The ZIP backend SHALL decode a member name whose general-purpose bit 11 (UTF-8/EFS flag) is
**clear** by first attempting UTF-8, and only when the bytes are not valid UTF-8 falling
back to the caller's `fallback_encoding` when one is set, else to cp437, per APPNOTE.
Under `fallback_encoding="auto"` the guessed codec takes its place, for the names it can
decode (`archive-reading`, "Guess an undeclared name encoding on request"). The caller's
codec SHALL decode with `surrogateescape`; a codec that refuses that handler (`idna`)
gives way to cp437, which decodes every byte. This sniff SHALL apply only in the absence
of an authoritative encoding signal: a set bit 11 SHALL be honored as UTF-8 when the
bytes are valid UTF-8. A name whose bit 11 is set over bytes that are not valid UTF-8
SHALL decode as an unflagged name that is not valid UTF-8 does, with no Unicode Path
field consulted. Every name that went past UTF-8 to that fallback, flagged or not, SHALL
emit `MEMBER_NAME_FALLBACK_ENCODING` on its member, naming the codec used, so the
decision is observable and escalatable via `DiagnosticPolicy`; a name read as UTF-8
emits none, since no setting could change it. A name whose bit 11 its bytes refute SHALL
also emit `MEMBER_NAME_ENCODING_MISMATCH`, which `DiagnosticPolicy.STRICT` refuses: the
header contradicts itself. A valid UTF-8 name with bit 11 clear SHALL NOT emit it.
Decoding SHALL NOT raise a bare `UnicodeDecodeError`.

An Info-ZIP Unicode Path extra field (`0x7075`) in the central directory outranks both the
sniff and the fallback for an unflagged name: when the field is version 1, its
CRC-32 equals the CRC-32 of the stored name bytes, and its name is non-empty valid UTF-8,
the member name SHALL be that UTF-8 name, `raw_name` SHALL be its UTF-8 bytes, and
`extra["alternate_raw_name"]` SHALL hold the stored header bytes. No fallback diagnostic
is emitted, since the field declares the encoding. A field whose CRC does not match or
whose version is not 1 SHALL be ignored, and the name decoded as above. A malformed field
SHALL be dropped, the name decoded as above, and `MEMBER_HEADER_RECORD_SKIPPED` emitted on
the member with `record="unicode_path"` and `record_id=0x7075`: a field shorter than its
version byte and CRC (5 bytes), whatever its first byte, since neither its version nor
its CRC can be read; or a version-1 field with a matching CRC whose name is
empty or not valid UTF-8. A version-1 field whose CRC matches but whose declared name runs
past the end of the extra field is malformed too. The outcome SHALL be the same on every
supported Python version: the archive SHALL open, and no Python `warnings` warning SHALL
be raised for the field. A
field in the local header only SHALL be ignored, and so SHALL the field of a name whose
UTF-8 flag is set. `name` is always `raw_name` decoded and normalized.

#### Scenario: UTF-8 bytes without the flag

- **WHEN** an archive stores a member name as valid UTF-8 bytes (e.g. `Español.txt`,
  `emoji_😀.txt`) with bit 11 **clear**, with or without a `fallback_encoding`
- **THEN** the member name is decoded as UTF-8 (`Español.txt`, `emoji_😀.txt`), not cp437
  or `fallback_encoding` mojibake, and no `MEMBER_NAME_FALLBACK_ENCODING` is emitted

#### Scenario: Legacy bytes without the flag

- **WHEN** an unflagged member name is not valid UTF-8
- **THEN** it is decoded with the caller's `fallback_encoding` when one is set, else with
  cp437, `MEMBER_NAME_FALLBACK_ENCODING` names the codec used, and no bare
  `UnicodeDecodeError` escapes

#### Scenario: Authoritative signal disables the sniff

- **WHEN** bit 11 is set and the name is valid UTF-8
- **THEN** the name is decoded as UTF-8, with no sniff and no override diagnostic

#### Scenario: A set flag the bytes refute

- **WHEN** bit 11 is set and the name is not valid UTF-8 (`caf\xe9.txt`), from a file or
  from a pipe
- **THEN** the archive lists every member, the name decodes as `cafΘ.txt` (cp437), or
  as `café.txt` under `fallback_encoding="cp1252"`, `raw_name` keeps the stored bytes,
  and `MEMBER_NAME_FALLBACK_ENCODING` records the codec used, its message naming the set
  flag; `MEMBER_NAME_ENCODING_MISMATCH` is emitted too, so `DiagnosticPolicy.STRICT`
  refuses the archive

#### Scenario: Unicode Path extra field

| Case | Expected |
| --- | --- |
| Unflagged cp866 name `Привет.txt`, central `0x7075` version 1 with a matching CRC | `name == "Привет.txt"`; `raw_name` is its UTF-8 bytes; `extra["alternate_raw_name"]` is the cp866 bytes; no diagnostic |
| The same, `fallback_encoding="latin-1"` | The same: the field outranks `fallback_encoding` |
| The field's CRC does not match the stored bytes, or its version is not 1 | Field ignored: cp437 decode (or `fallback_encoding`), `raw_name` is the stored bytes, no `alternate_raw_name` |
| The field in the local header only | Field ignored |
| The field is 0 to 4 bytes long, whatever its first byte, or the CRC matches and the name is empty, not valid UTF-8, or cut short by the end of the extra field | The archive opens on every Python version; field dropped: the name decoded as above, no `alternate_raw_name`, `MEMBER_HEADER_RECORD_SKIPPED` attached to that member only, no Python warning; `DiagnosticPolicy.STRICT` refuses |
| The same malformed field on a name with the UTF-8 flag set | Field not consulted: no diagnostic |

### Requirement: Decode ZIP comments as unflagged names are decoded

APPNOTE puts a member comment under the same bit 11 as its name, and gives the archive
comment no flag. A member comment whose bit 11 is clear or set over a name that is not
valid UTF-8 (a flag the name's bytes refute), and the archive comment, SHALL decode as
an unflagged name does: UTF-8 when the bytes are valid UTF-8, else the caller's
`fallback_encoding`, else cp437. The fallback steps SHALL be the ones a name uses,
except that a comment is never guessed: under `fallback_encoding="auto"` it takes cp437.
A byte the chosen codec leaves undefined SHALL survive as a lone surrogate, as it does
in a name. Any other member comment whose bit 11 is set SHALL decode as UTF-8, with
cp437 for bytes that are not valid UTF-8, and SHALL ignore `fallback_encoding`. A
comment is not a name, so decoding it SHALL NOT emit `MEMBER_NAME_FALLBACK_ENCODING`.

An Info-ZIP Unicode Comment extra field (`0x6375`) in the central directory SHALL be
read for a member comment whose bit 11 is clear, by the Unicode Path field's rules: when
the field is version 1, its CRC-32 equals the CRC-32 of the stored comment bytes, and
its text is non-empty valid UTF-8, the comment SHALL be that text, ahead of the sniff
and of `fallback_encoding`, as 7-Zip reads it. A field whose CRC does not match or whose
version is not 1 SHALL be ignored. A malformed field (shorter than 5 bytes, or with a
matching CRC and text that is empty, not valid UTF-8 or cut short by the end of the
extra field) SHALL be dropped, the comment decoded as above, and
`MEMBER_HEADER_RECORD_SKIPPED` emitted on the member with `record="unicode_comment"` and
`record_id=0x6375`. As for a name, the field SHALL be consulted only when bit 11 is
clear: a comment under a set bit 11, trusted or refuted by the name, SHALL NOT read it.
A field the comment used SHALL NOT appear in `extra["zip.extra_fields"]`.

#### Scenario: A Unicode Comment field gives the member comment

| Case | Expected |
| --- | --- |
| Comment `caf\x82` (cp437), field version 1 with its CRC and `café ü` | `comment == "café ü"`, with or without `fallback_encoding="cp1252"`; no diagnostic |
| The same field with the CRC of other bytes, or version 2 | Field ignored: `comment == "café"` (cp437) |
| Field of 3 bytes, or matching CRC and invalid UTF-8 text | `comment == "café"`; `MEMBER_HEADER_RECORD_SKIPPED`, `record="unicode_comment"`; `DiagnosticPolicy.STRICT` refuses |
| Bit 11 set over a valid UTF-8 name, malformed field | Field not consulted: no diagnostic |
| Bit 11 set over the name `caf\xe9.txt`, which refutes it, good or malformed field | Field not consulted: `comment == "café"`; only the name's `MEMBER_NAME_FALLBACK_ENCODING` and `MEMBER_NAME_ENCODING_MISMATCH` |

#### Scenario: A flagged member comment ignores `fallback_encoding`

- **WHEN** a member with bit 11 set and a valid UTF-8 name has a comment whose bytes are
  not valid UTF-8, and the archive is opened with `fallback_encoding="cp1251"`
- **THEN** the comment is the cp437 reading of the bytes, not the cp1251 one

#### Scenario: A flag the name refutes does not cover the comment

- **WHEN** a member with bit 11 set has the name `caf\xe9.txt` and the comment
  `caf\xe9ine`, and the archive is opened with `fallback_encoding="cp1252"`
- **THEN** the name is `café.txt` and the comment `caféine`, both decoded as unflagged

### Requirement: A forward read SHALL go past a local header whose signature alone is damaged

In a forward read, when the four bytes after a member's data are not a ZIP signature,
the walk SHALL read them as a local header when the other 26 bytes pass the checks the
detector makes on a local header, bit 3 is clear, and the four bytes where that
header's data ends are a signature that may follow a member (a local header, a central
directory header, an end record, or the archive extra data record), with the header
and data no longer than 4 MiB. The member SHALL be listed, and every read of it SHALL
raise `CorruptionError` ("Bad magic number for file header"), as a read of the same
member from a file does; the walk SHALL go on to the members after it, and the central
directory at the end SHALL check it as any other member. Otherwise the walk SHALL stop
there as before. This does not apply before the first member. It applies only when the
member before the damaged header records its sizes in its local header (bit 3 clear):
after a member whose sizes are in a data descriptor, the walk accepts that descriptor only
when an intact signature follows it (for a STORED member this is also how it finds the
data's end), so it SHALL stop at that member as before, and the pipe lists less than a
file does.

#### Scenario: a damaged local signature from a pipe

- **WHEN** the signature of the third of five local headers is damaged and the
  archive is read from a pipe
- **THEN** all five members are listed, the third one's read raises `CorruptionError`,
  the other four read, and the pass ends with no error, as from a file

#### Scenario: a damaged local signature after a data-descriptor member, from a pipe

- **WHEN** the signature of the third of five local headers is damaged, the second
  member keeps its sizes in a data descriptor (bit 3 set, as `zip -` writes to stdout),
  and the archive is read from a pipe
- **THEN** the pass ends at the second member with an error, as it did before this
  rule (`UnsupportedFeatureError` for a STORED member, `CorruptionError` "no data
  descriptor after member #1" for a compressed one); a file read still lists all five

### Requirement: Salvage mode lists the ZIP members nothing else accounts for

In salvage mode a ZIP read from a seekable source SHALL list, besides the default's
members, each local header in the bytes that no listed member, the central directory or
the end records account for: past damage, in front of or after the listed archive, or
between its members. A listed member accounts for its local header, data and data
descriptor; one whose data nothing confirms, or whose offset points at no local header,
accounts for its header alone or for nothing. A header counts when it passes the checks
detection makes and fits in those bytes.

A found member SHALL be what its local header says, as in a ZIP with no end record, and
be listed in data order among the others. It SHALL be `confirmed` when a ZIP record that
may follow a member comes after its data (for bit 3, after a data descriptor that states
the distance from its start), when its data ends where the searched bytes do, or when
stored data matches its CRC-32. The search SHALL go on after a confirmed member and
inside any other. A bit-3 member with no such descriptor SHALL be listed with no size,
and its read SHALL raise `CorruptionError`. No read of a found member SHALL run into the
next header found or the bytes a listed member accounts for.

When the default's listing raises, or a directory entry's local header cannot be read,
found members SHALL carry `MEMBER_FOUND_BY_SCAN` with `method="header_search"`; else
`MEMBER_HIDDEN` with `method="unlisted_header"`. A local header that disagrees with its
directory entry on the name, CRC-32, a size or the encryption SHALL be listed too, as
what it says, next to the listed member and with the same codes, `method="second_copy"`;
one that another entry over it agrees with SHALL NOT, nor SHALL one whose member both
headers mark with strong encryption, since that can mask the local fields. A found copy
of a listed member's name SHALL be current only when the listed copy that would be
current cannot be read. Found members SHALL count against `max_members`, and their names
and extra fields against `max_metadata_bytes`. `ArchiveInfo.member_count` SHALL be
`None`.

An archive the default refuses at open for damage SHALL open when it holds a local
header anywhere; its listing SHALL end in that error.

#### Scenario: ZIP salvage

| Archive, salvage on | Expected |
| --- | --- |
| Intact, every byte in a member, the directory or the end records | As without salvage; no salvage code |
| Intact, with other bytes that hold no local header | As without salvage, plus one `ARCHIVE_REGION_SKIPPED` per range |
| An entry deleted from the directory alone | Listed in its place and read, `MEMBER_HIDDEN`; nothing raised |
| A ZIP appended to another | Both archives' members; a name in both is current in the appended one |
| A stored member that is itself a ZIP | Its own members are not listed |
| No directory, one local header zeroed | The members after it with `MEMBER_FOUND_BY_SCAN`, then the default's error |
| An entry whose offset points at no header, or whose data overlaps the next member | Its read fails; a header found under its name is the current copy |
| Two listed copies of a name, the last unreadable, no copy found | The last stays current, as without salvage |
| Bit-3 member found, its descriptor destroyed | Listed with `size=None`, `confirmed=False`; its read raises; the members after it read |
| A local header that names its member otherwise than the directory | Both names, the same data; the local one `MEMBER_HIDDEN`, `method="second_copy"` |
| A directory entry with a damaged CRC-32, the local header holding its own | The listed member's read fails; its second copy reads, and is not current |
| A directory entry whose damaged size overlaps the next member, the local header holding its own | The listed member's read fails; its second copy reads, and is current |
| A bit-3 member's directory entry with a damaged CRC-32 | The listed member's read fails; no second copy, since its local header holds no CRC-32 |
| Local headers overlapping under long names, `max_metadata_bytes` crossed | `ResourceLimitError` |
