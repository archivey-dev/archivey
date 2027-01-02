# TAR

Current maintainer truth for the TAR backend, plain and compressed. A tar file is a run of
512-byte headers, each followed by that member's data, ended by zero blocks. There is no
index, no per-member compression and no checksum over data. archivey parses it with its
own header walker (`tar/parser.py`), reading either the source itself or a decompressor
archivey built. Most of what is peculiar here follows from those two facts. Registers
keep the status; this page states the behaviour and links the row.

## At a glance

| | |
| --- | --- |
| Read | Yes, with archivey's own header parser and walker (`internal/backends/tar/parser.py`), in random access and with `streaming=True`. It reads the source for a plain tar and archivey's own decompressor for a compressed one |
| Write | `archivey.writing.create_archive()`, experimental: plain or with gzip, bzip2, xz or zstd ([`topics/writing.md`](../topics/writing.md)) |
| Source | Seekable for random access. Any source, a pipe included, with `open_pipe()` |
| Listing cost | `REQUIRES_SCANNING` for a plain tar, `REQUIRES_DECOMPRESSION` for a compressed one |
| Access cost | `DIRECT` for a plain tar. `SOLID` for a compressed one, with `is_solid=True` and `solid_block_count=1` |
| Stream capability | `SEEKABLE` or `FORWARD_ONLY`, taken from the source |
| Core dependencies | None. Plain, gzip, bzip2, xz, lzma-alone, zlib, lzip and `.Z` read on a zero-dependency install |
| Optional | `[recommended]`: Zstd (`backports.zstd`, stdlib on 3.14+), LZ4 (`lz4`), Brotli (`brotli`; archivey-speedups first when installed). `[seekable]`: `rapidgzip`, a seek index for gzip and bzip2 |
| Encryption | None in the format. A password is accepted in every form and never consulted; a concrete one emits `PASSWORD_ARGUMENT_UNUSED` |
| Refuses | Random access on a non-seekable source · a start offset, so no prefixed or self-extracting tar · writing. Device, FIFO and socket members list as `OTHER` and are blocked at extraction by the shared filter |
| Contract | [Guarantees](#guarantees) below |

**Four things a reader might expect and will not find.** `ArchiveInfo.member_count` is
always `None`, because nothing short of the walk knows it (§1). Listing a `.tar.gz`
decompresses the whole stream, members included, and opening a member after that seeks
backwards in the decompressor (§2.3). A plain tar has no checksum over member data, so a
flipped byte in a member comes back as a wrong byte with no error (§4). And a pre-POSIX
"v7" tar has no magic at all, so detection finds it by its first header's checksum
(`PROBABLE`, §2.1).

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The contract is these rows, and the rules they link to by name: [Number
rules](#number-rules), [Member type rules](#member-type-rules), [Declared size
rules](#declared-size-rules), [PAX rules](#pax-rules), [Name rules](#name-rules),
[Ambiguous header shapes](#ambiguous-header-shapes), [End rules](#end-rules), [Damaged
header rules](#damaged-header-rules), [Salvage rules](#salvage-rules) and [Sparse
rules](#sparse-rules). Rows also promised in the
public docs (`docs/formats.md`, TAR; the `DiagnosticCode` reference) change only
together with them. Anything else on this page describes how the reader behaves today
and may change. Behaviour every reader shares (how a listing that ends in an error
delivers its members, listing limits, path safety, `OnProblem`, which member a hard link
names and how it is extracted, concurrent reads) is not repeated here. "Both modes"
means random access and a streaming pass, from a file or a pipe. The rows describe the
default listing, except the one on salvage mode.

**Cost and access**

| Guarantee | Why |
| --- | --- |
| A plain tar reports `REQUIRES_SCANNING` and `DIRECT`; a compressed one, whatever its compressor, `REQUIRES_DECOMPRESSION` and `SOLID` | The caller chooses by cost before reading. There is no index, and compression wraps the whole archive (§1) |
| `stream_members()` and `extract_all()`, called before the archive was listed, decode a compressed tar once. Opening members one by one can decode earlier bytes again | A listing before the pass would decode it twice |
| `extract_all()` writes every hard link in that one pass. Only a selection that takes a link and leaves out its source costs a second one, however many such links there are | The source always comes before the link, so nothing has to be planned. A compressed tar is then decoded twice at most |
| On a compressed tar, `MemberStreams.CONCURRENT` gains no speed | There is one decompressor, so there is nothing to run in parallel |
| `header_offset()` gives the first block of a member's headers (a global PAX header is no member's), and `data_layers()` its data area, as offsets in the file that was opened. Both answer `None` for a compressed tar and for a tar in several files, and `data_layers()` also for a sparse member ([member-model.md §5](../topics/member-model.md#data_layers)). A member with no data of its own has no layers. Once the members are listed neither reads anything, except that `data_layers()` of a member whose data the walk of a damaged tar did not get past (the last one, or one salvage went on inside of) reads the last byte of its data when the source does not know its size (a decompressing file object), and so refuses, as `open()` does, while a member stream is open on a reader without `concurrent_operations`. Neither ever gives a place that is past the archive. `data_layers()` reports `MEMBER_HEADER_DAMAGED` where a read would, so a policy that refuses the read refuses the answer | A caller can use the bytes without archivey (maintainer, 2027-01-01, for 0.9.0). An offset in the decompressed tar would look like one in the `.tar.gz`, with nothing in the answer to tell them apart; a caller who wants it opens the decompressed tar. |

**Members**

| Guarantee | Why |
| --- | --- |
| Headers in the v7, POSIX ustar and old GNU forms read, with GNU long names, PAX records, and numbers in octal or base 256 ([Number rules](#number-rules)). The same archive gives the same members and bytes on every supported Python version | These are what `tar` programs write. The standard library's `tarfile` answers differently between Python releases (§6) |
| A PAX record wins over a GNU long name, and that over the header's field. PAX records combine as GNU tar combines them ([PAX rules](#pax-rules)) | The later layers exist because the field is too small. A name or a size taken from another record than GNU tar takes would show another archive (DR-6) |
| The typeflag decides a member's type, and for a few of them the final name or the size does ([Member type rules](#member-type-rules)) | GNU tar and 7-Zip read them so (DR-25) |
| A folder or a link whose header declares a size is reported, and `STRICT` refuses the report. What follows the header decides whether there is data. Nothing is reported only when the walk has read everything that the size could hide ([Declared size rules](#declared-size-rules)) | Two readers can make two archives of such a header, or lose the members after it (DR-3) |
| A header shape that no known writer makes, and that other readers read differently, is read as GNU tar reads it and reported with `MEMBER_HEADER_AMBIGUOUS`, which `STRICT` refuses ([Ambiguous header shapes](#ambiguous-header-shapes)) | It can hide a member from a scanner that uses another reader (DR-3) |
| Names, link names and owner names read as UTF-8 when their bytes are UTF-8, whatever the machine's locale is ([Name rules](#name-rules)). `raw_name` is the stored bytes of whatever supplied the name, and is never `None` | An old TAR header does not say which encoding it uses. A listing must not depend on the machine (DR-5) |
| `modified` is the PAX `mtime` with its fraction, else the header's, in UTC. `accessed`, `ctime` and `created` come only from the PAX records `atime`, `ctime` and `LIBARCHIVE.creationtime`, and are `None` without them. `ctime` never fills `created` | The header has one time. `ctime` is when the file's metadata changed, not when the file was made |
| A header `mtime` in which no digit is read, such as only NULs and blanks, gives `modified=None` with no report. A time that is no number, or that `datetime` cannot hold, gives `None` and `MEMBER_TIMESTAMP_INVALID`. A PAX time is a number only as GNU tar reads one: digits, a sign `-` before them, a fraction after them | The first records no time, and 1970 would be a guess (DR-1). The second had one |
| `mode` is the header's lower 12 bits. `uid`, `gid`, `uname` and `gname` come from the PAX record, else the header. A PAX `uid` or `gid` that is no number or is over 2³² - 1 is ignored, and the header's is kept | The higher bits repeat the type. GNU tar keeps the header's id too |
| A hard link's target is normalized as a member name: `./b` lists as `b`, and `./` alone as `.`. A final `/` stays. A symlink's target stays as stored | The first names a member, which lists as `b`. The second is text for the file system |
| `extra["tar.type"]` is the stored typeflag byte. `extra["tar.pax_headers"]` holds the PAX records in force for the member, the global ones included. Changing it raises `TypeError`; `json.dumps` takes it, and a copy or a pickle gives a plain `dict` | Callers read keywords that archivey does not. Members share one copy, since a copy for each cost the global records again for every 512-byte header |
| The headers in front of one member can be a chain of any length. Each is counted against `ListingLimits.max_metadata_bytes` at its declared size before it is read | A few bytes of header can declare gigabytes (DR-9) |

**The end of the archive and damage**

| Guarantee | Why |
| --- | --- |
| Both modes give the same members, and end in the same error or report, for the same bytes, except where a row or a rule names a forward-only limit | One archive gives one answer (DR-5) |
| A header that does not parse, and that [Damaged header rules](#damaged-header-rules) do not follow, ends the listing with `CorruptionError` after the members before it, whatever the diagnostic policy and whatever comes after it. What counts as such a header: [End rules](#end-rules) 1 | A complete tar never has one there, so a quiet end would hide the members behind it (DR-1). The members before it are whole (DR-2) |
| An archive with no trailer, or with part of one, lists and reads, and reports `ARCHIVE_EOF_MARKER_MISSING`; `STRICT` refuses it, and so does `extract_all(on_problem="discard")` ([Extraction](../topics/extraction.md)) | A complete tar written without a trailer and a tar cut exactly between two members are the same bytes, so neither "fine" nor "damaged" can be proved |
| A zero block followed by a block that is not zero, after at least one member, is the same report with `expected_marker="second_zero_block"` | The members ended at the zero block, so the listing is whole. GNU tar and 7-Zip list it with a warning (DR-6; §6) |
| A tar cut inside a header or inside member data raises `TruncatedError` when the walk or a read reaches the cut, whatever the policy. A read with a size returns the bytes before the cut, and the next read raises; a read with no size raises and returns nothing | The caller can keep what the archive has, and never takes part of a member for the whole |
| The first non-zero byte after the trailer, up to 1 MiB past it (4 MiB inside a compressor that can carry a checksum), is reported as `ARCHIVE_TRAILING_DATA`, and nothing after it is listed. Zeros there are silent. `STRICT` refuses the archive | Zeros are the padding every `tar` writes. Other bytes can be a second archive, which the caller should know about (DR-3; §6). The limit keeps the check from decoding a tail of any size (DR-9) |
| When the bytes after the trailer are zeros, or there are none, a failed checksum of the compressed stream is never passed over in silence: the reader raises `CorruptionError`, or reports `DIGEST_UNVERIFIABLE` when it cannot tell whether the check passed ([End rules](#end-rules) 4 to 6) | On a compressed tar it is the only check over the members' data, and it can come after the last member is read |
| A header that fails only its checksum is followed when the block that its size points at confirms it. The member lists, each read of it reports `MEMBER_HEADER_DAMAGED`, the members after it list, and the pass ends in `CorruptionError` ([Damaged header rules](#damaged-header-rules)) | One changed byte in a name should not cost every later member (DR-2). The report says that the header's other fields can be wrong too |
| In salvage mode, a walk that meets damage looks for the next header and goes on there. What it finds is marked, what it passed over is reported, and the pass still ends in the error ([Salvage rules](#salvage-rules)) | The caller asked for what is left, and must be able to tell it from a whole listing (DR-1, DR-2) |

**Sparse files**

| Guarantee | Why |
| --- | --- |
| A sparse member reads as its logical bytes, with zeros in the holes, in the old GNU form and in PAX 0.0, 0.1 and 1.0 | The caller gets the file that was archived |
| A map that is damaged raises `CorruptionError`; a sound map that archivey does not serve, with chunks out of order or overlapping, raises `UnsupportedFeatureError`. Neither error comes after some of the member's bytes ([Sparse rules](#sparse-rules)) | Wrong bytes in the right place look like a good file (DR-1). GNU tar reads the second kind, so it is not damage (DR-4; §6) |

## 1. Shape

Four properties generate most of this page.

```
[ header ][ data, padded to 512 ] [ header ][ data … ] … [ 512 zeros ][ 512 zeros ][ padding? ]
    │                                                         └────── end of archive ──────┘
    ├── name[100] mode uid gid size[12] mtime[12] chksum typeflag linkname[100]
    └── "ustar" at offset 257 · uname gname devmajor devminor prefix[155]

typeflag  0 file · 1 hardlink · 2 symlink · 3/4 device · 5 dir · 6 FIFO
          x PAX record for the next header · g global PAX record
          L / K GNU long name / long link name · S old GNU sparse
```

**There is no index; each header sits in front of its own data.** Listing is a walk from
the first header to the end, and each header's `size` field is the only way to find the
next one. Everything about cost follows. Nobody knows how many members there are until the
walk ends, so `member_count` is `None` and `members_report_if_available()` returns `None`
before a pass. A plain tar's member data sits at a fixed offset once the walk has found
it, so random opens are `DIRECT`. The walk works forward-only, so `open_pipe()` works on
a pipe and hands out each member as its header goes past. A hardlink names an earlier
member, so unfiltered extraction resolves every hardlink in one pass. Appending
(`tar -r`, `tar -u`) adds a later member with the same name rather than editing the old
one, so duplicate names are ordinary and the last one is current.

**The end is two zero blocks.** A walk stops on a zero block, on a block that is not a
header, or where the source runs out, and the walker says which (§2.2). The result has
three outcomes: a header that does not parse is corruption; a missing, short or damaged
trailer is a warning, because a complete tar written without a trailer and a tar truncated
exactly at a member boundary are the same bytes, and a zero block followed by a damaged
one still ends a whole listing; bytes after a good trailer are trailing data. An empty
tar is nothing but zeros, so a zero-filled file of any block-aligned length is a valid
empty archive ([ADR 0015](../decisions/0015-zero-filled-files-are-valid-empty-tars.md)).
Two tars joined with `cat` list as the first one plus a trailing-data diagnostic,
because the first one's trailer ends the walk.

**Compression wraps the whole archive, never a member.** A `.tar.gz` is one gzip stream
whose output is a tar. So every compressed tar is solid: listing means decompressing
every byte, including the member data between headers (`REQUIRES_DECOMPRESSION`), and a
random open is a seek in the decompressed stream (§2.3). Detection has to decompress a
prefix to know it is a tar at all (§2.1). The tar layer itself stores data as-is, which
is why `member.compression` is `(STORED,)` for a file, and for a directory that declares
data, and `()` for everything else. The only data integrity check is the compressor's,
and a plain tar has none.

**Metadata comes in three layers, and the later ones override the earlier.** The ustar
header has fixed-width fields: a 100-byte name with a 155-byte prefix, 12-byte octal
sizes and times. GNU extensions add long names and link names (`L`, `K`), base-256
numbers for sizes and times that do not fit in octal, and sparse files. PAX adds
key-value records, per member (`x`) or for the rest of the archive (`g`), that replace
any field. The walker applies all three before it hands out a member, which has three
consequences here. It keeps the name's stored bytes and where they came from, which
decides how they are decoded; `raw_name` is those bytes (§2.2). `extra["tar.pax_headers"]`
holds the merged records, global ones included, not the member's own block; it is
read-only, and members with no records of their own share one copy (§2.2). And
access time and inode-change time exist only as PAX records, so a member without them
has neither.

## 2. The pipeline here

Each stage: who does the work, what is TAR-specific rather than general, what is refused.

### 2.1 Identify

One magic, `ustar` at offset 257, which covers both the POSIX spelling (`ustar\x0000`)
and the GNU one (`ustar  \x00`). Extensions: `.tar`, the compound forms `.tar.gz`,
`.tar.bz2`, `.tar.xz`, `.tar.zst`, `.tar.lz`, `.tar.lz4`, `.tar.lzma`, `.tar.br`,
`.tar.zz` and `.tar.Z`, the short aliases `.tgz`, `.tbz`, `.tbz2`, `.txz`, `.tzst` and
`.tlz`, and `.cbt` for comic books.

A compressed tar carries only its compressor's magic. Detection first finds the
compressed stream, then runs the **inner-TAR probe** (`_probe_inner_container` in
`internal/detection.py`): decompress 512 bytes, from at most 1 MiB of compressed input,
and look for `ustar` at 257, or a first header that passes the header check below. A hit
upgrades `GZ` to `TAR_GZ` and reports it as `PROBABLE`, because a structural check is
weaker than an exact magic. If the codec is not installed or the probe's budget does not
cover it, detection reports the bare compressor, and a `.tar.gz` extension over a bare
`GZ` result is treated as the expected deferral rather than a mismatch.

A **v7 tar**, written before POSIX added the magic (`tar --format=v7`, old bsdtar,
star), has none. Detection finds it by its first header instead
(`TarReadBackend.HEADER_CHECKS`, `tar.parser.starts_with_header`): the first 512 bytes
must parse as the walker parses a header, so the stored checksum equals the block's
unsigned or signed sum and every numeric field is a number, and the name must be
non-empty. A hit is `PROBABLE` / `content_probe`, from any source, named or not, and the
inner-TAR probe accepts it too, so a gzipped v7 tar is `TAR_GZ`.
[`topics/detection.md`](../topics/detection.md) §2.5 has why it runs on nameless sources
when the content probes do not. Before this check, a v7 tar with no `.tar` name raised
`FormatDetectionError`, and inside a compressor it opened as the bare compressor.

The magic cannot tell one more thing. A **zero-filled file** named `.tar` opens as an
empty archive by extension, while `detect_format()` on the same bytes refuses it,
because an empty tar has no header to carry the magic
([`docs/formats.md`](../../docs/formats.md)). A **compressed empty tar** follows the
same rule (ADR 0015): when the name says compressed TAR (`.tar.gz`, `.tgz`) and the
first decompressed block is 512 zeros, it is `TAR_GZ` by `extension`, as `GUESS`, and
lists empty with `EXTENSION_FORMAT_UNCONFIRMED`. With no such name it stays `GZ`.
conda-forge publishes them: a package with only metadata holds an empty `pkg-*.tar.zst`
of 1,024 zeros (`robotframework-robocop-with-all` 9.6.0, seen 2026-12-30).

TAR takes no part in the prefixed-archive scan. `open_read` calls `reject_start_offset`,
so a tar behind a stub is not found or opened.

### 2.2 Open and list

**archivey parses the headers itself.** `TarWalker` (`internal/backends/tar/parser.py`)
reads one 512-byte block at a time and returns one member per call, with the extended
headers before it (`x`, `X`, `g`, `L`, `K`) applied, or a `TarEnd` that says why the
walk stopped. It is a loop, so a chain of extended headers cannot recurse. It reads v7,
ustar and old GNU headers, base-256 numbers, PAX records and the four GNU sparse
encodings, and joins the ustar `prefix` to the name only under the ustar magic, as GNU
tar does. Where GNU tar and `tarfile` read a malformed archive differently, it follows
GNU tar (DR-6) unless a comment there says otherwise. `tar/reader.py` maps each
`TarEntry` to an `ArchiveMember`, which keeps only the entry's `TarSpan` (where its data
is), and owns the end-of-archive policy. Nothing in the walk depends on the
Python version, so the listing is the same on every supported one.

**Plain headers.** Most headers are plain: a file or a folder under the ustar or GNU
magic, with a clean ASCII name of at most 100 bytes, an octal size and no extended
header. `plain_member` (`tar/plain.py`) builds such a member from the 512 bytes alone,
and `TarWalker.plain_run` takes them until a header is anything else, which
`next_entry` then reads as always. The short path reports nothing and raises nothing of
its own. A listing of a plain tar takes them in runs of up to 256
(`BaseArchiveReader._register_run`); a pass, a streaming walk and a compressed tar take
one at a time. In a run, headers of a tar that is a file on disk are read by position
(`os.pread` on the `file_region`), so the listing neither moves nor locks the shared
stream; on Windows, with `on_source_read`, and for any other source they are read
through the walk's stream. A salvage walk and a `tar -M` set never use the short path. A
name that starts with `./`, a ustar `prefix` and a PAX header (which
`tar --format=pax` and Python's `tarfile.add()` write for every file) are not plain.
`tests/test_tar_plain_headers.py` compares both paths over every field, so a new field
or report added to `_to_member` for a plain header fails there.

**What the walker reads.** For a plain tar, the `ArchiveSource` itself. For a compressed
tar, archivey's own codec stream; a path source goes to the codec as a path, so the codec
can use an accelerator and a static ratio. A random-access walk reads through a buffered
`SharedView` of its own, with a fixed 8 KiB read-ahead so listing cost does not change
with Python's default buffer size. The view seeks the shared stream before a read when
the handle is not already there, so a member read never moves the walk. A streaming walk
is the only reader of the forward stream, buffered, and member data is read through it.
The buffer is a `ReadAheadStream` too (`BaseArchiveReader._buffered_forward_source`): an
`io.BufferedReader` drops the bytes it took when a later read of the source raises, and
the caller's next read would then start past them.
On a plain tar from a pipe, that buffer fills from what has arrived
(`ArchiveSource.arrived_view`), while its own reads still gather a whole block. So a
short tar whose writer keeps the pipe open opens at once, and its members can be read.
The listing still waits at its end: the trailing-data scan reads up to 1 MiB past the
trailer (4 MiB through gzip, bzip2, xz, zstd, LZ4, lzip or zlib), so it waits for more
bytes or for the end of the source
([`docs/formats.md`](../../docs/formats.md#tar-and-compressed-tar)). A compressed tar
from a pipe fills the same buffer from what the codec has decoded of what has arrived
(`fill_arrived`, through the codec stream's `read_ahead`), so it opens at once too
([`detection.md`](../topics/detection.md) §5 lists the waits left). The reader closes
every stream it built.

**Every buffer over a codec stream reads it at most once per read.** It is a
`ReadAheadStream`, not `io.BufferedReader`, which asks again after a short read. A
decoder over a cut stream returns the bytes it could decode and raises
`TruncatedError` on the next read, so asking again in the same read would drop those
bytes. The walker makes one exception, where the bytes would be dropped anyway: after a
short header read (a header block or an extended header) and in its skip over member
data, it reads once more, so that a codec's held error raises as itself instead of
reading as a cut (`TarWalker._read_header_bytes`, `_discard`). For the same reason the
random-access codec stream does not repeat its first
error after a seek (`open_codec_stream(repeat_verdict=False)`): its views seek before
a read when the handle is not already there. Each member stream keeps its own. What a cut
member's reads return is in the Guarantees.

**A random-access member view stops at the end of the archive** and then returns no
bytes. `MemberDataView` (`internal/walk_handoff.py`, shared with the sequential
adapter's handoff view) sits on it and knows the member's stored length, so a read that
ends short raises `TruncatedError` under the same contract. A read with no size asks
again after a short read before it raises, so a codec's held error comes out as itself. It does not need the source
size, so a seekable source with no cheap size gets the same errors as a file.

**The first header is parsed at open**, so a file that is not a tar fails there (DR-15b):
a first block that does not parse is `CorruptionError`, and an empty file or one shorter
than a block is `TruncatedError`.

**Reads whose size the archive chooses are bounded.** An extended header is charged to the
member's `max_metadata_bytes` budget at its declared size before it is read, then read with
`read_within_reach` in 64 KiB steps, so the allocation follows the bytes that exist, not
the size field ([`threat-model.md`](../threat-model.md) O15). A member's data area is
skipped with one seek on a seekable stream. A forward-only walk skips it in 64 KiB steps
and raises `TruncatedError` at the first empty read (after a short one it reads again,
so a codec's held error raises as itself), so the skip costs the bytes present: a 2 KiB archive declaring a 2**45-byte member fails at once instead of looping
on the declared size. Member data a caller reads through a forward-only walk is read in
1 MiB steps (`DATA_READ_STEP`, the piece the member verifier reads), so a size field
there causes at most a 1 MiB allocation. On a seekable stream a seek past the end succeeds, so when
the walk finds nothing where the next header should start, it checks that the last byte
of the previous member's data area exists: a member cut short is `TruncatedError`, not a
clean end.

**How the end is classified.** The walk ends with a `TarEnd` whose `kind` says why:
`ZERO_BLOCK` (the first trailer block), `REJECTED` (a block, or a chain of headers, that
does not parse; `reason` says what), `ABSENT` (the stream ended where a header should
start) or `SHORT` (it ended inside a header block). The reason is the same in both access
modes and needs no extra read, so both modes run the same check (`_verify_tar_eof`).

#### End rules

These rules are part of the guarantees about the end of the archive: each numbered rule
is a promise.

1. These do not parse as a header: a block with a bad checksum; a `mode`, `uid`, `gid`,
   `size`, `mtime` or checksum field that is no number; a negative size; PAX records
   whose lengths do not land on their newlines; an old GNU sparse map or real size with
   a number that is none, or is out of range; and an extended header followed by a block
   that is not a header. A zero block right after an `x`, `X`, `g`, `L` or `K` header is
   the trailer, as GNU tar reads it.
2. Damage inside one member's headers raises where the walk meets it: `TruncatedError`
   when the stream ends inside a header, inside an extended header's data or right after
   an extended header, and `CorruptionError` for a PAX `size`, `GNU.sparse.size` or
   `GNU.sparse.realsize` that is no number or is past 2**63 - 1. A size that puts the
   next header past the largest file that the filesystem can hold is `TruncatedError`,
   on every OS.
3. A block that is not zero after a zero block, with no member before them, is
   `CorruptionError`. The report on the end marker says what was seen: in
   `expected_marker`, `"two_zero_blocks"` or `"second_zero_block"`, and in
   `observed_kind`, `"absent"`, `"short"` or `"nonzero"`. A header refused by rule 1
   raises `CorruptionError` even when the policy ignores that report or raises on it.
4. The bytes after the trailer are read only when the trailer was whole or only its
   second block was damaged. On a compressed tar this decodes them, and a checksum over
   the members that fails there raises `CorruptionError`. When the tail does not decode
   for another reason, the listing stands and no error is raised.
   A compressor that fails before the trailer's second block has been read raises its own
   error: with no record padding, a checksum over the members is reached there.
5. When the scan has met no byte that is not zero, and on a compressor whose format can
   hold a checksum of the whole stream or of its blocks, `DIGEST_UNVERIFIABLE` says why
   the check over the members is not known to have passed: `trailing_scan_limit` (the 4
   MiB ended first; `tar -b 4096` pads up to 2 MiB), `trailing_stream_truncated` (the
   stream was cut before its end) or `trailing_decode_failed` (the tail does not decode,
   and it cannot be told whether the bytes that failed belong to the members' stream).
   bzip2 and xz give a failed check and junk the same error, so on them a failed check
   that is met after the trailer is the last of these.
   When the listing itself ends on damage before the stream's end, the members before
   it came out of a stream whose check was never reached, and a damaged compressed byte
   can decode to wrong bytes for a while before anything notices. `members()` and a pass
   raise the listing's error. A call that finds its member by name returns it (DR-2:
   what is recoverable is delivered), so the first such call reports
   `DIGEST_UNVERIFIABLE` with `listing_ended_early`, once (DR-1: bytes that nothing
   vouches for are not handed out in silence). Where the policy or the caller's
   callback refuses that report, every later by-name lookup is refused too.
   The report is only for a stream the walk had not read to its end when it stopped,
   which the codec stream is asked at that moment: a TAR that was cut and then
   compressed whole ends its listing at the stream's end, where the stream's check ran
   and passed, so nothing is reported. The listing error's type does not tell the two
   apart, since both can be `TruncatedError`. A sequential plugin format inside a
   compressed stream (`.cpio.xz`) reports the same way, and so does a stream that a
   plugin's walk starts part-way with `ForwardStream.decompress`. That stream's report
   is for the members read from it only: a member stored before the switch never passed
   through it, so a lookup of that member reports nothing and `STRICT` reads it. A
   link counts by every member its chain passes through, not only the one it ends at:
   a link inside the stream chooses which file a read returns, so a stored link that
   goes through it is reported too (DR-1). A
   whole stream is still reported where the listing stopped before its end: an early
   header error in the archive inside it leaves the stream's check unreached. An RPM is
   not such a case: its listing comes from its header, not from a walk of the payload.
6. A check that the compressor reaches while the last member is read raises
   `CorruptionError` from that read. When the scan stops at a byte that is not zero,
   nothing is said about the checksum: the bytes can belong to a second compressed file
   whose predecessor was already checked (§6). Junk after the compressed stream itself
   is reported under the compressor's name in `format`.

#### How the end rules are applied

- When the last member parsed is a `DIRTYPE` header with a size (not an old-style
  directory, whose blocks the walker skipped by size) and the walk stopped on a zero
  block inside the span that size declares, the directory is reported with
  `MEMBER_DATA_IGNORED` before the block is read (`_report_directory_span`): the zero
  block is either its declared span, read as the marker, or the trailer after blocks
  never written. A stop at or past the span's end (an extended-header chain filled it)
  reports nothing. The trailer is then reported as above.
- GNU tar calls the damaged second block "A lone zero block" (maintainer ruling,
  2026-10-06).
- On a compressed tar the first non-zero byte ends the scan on every codec: past it the
  scan cannot tell whether it is still in the listed members' compressed stream (§6).
- The checksums that can fail in the scan are gzip CRC-32 and ISIZE, zlib Adler-32, zstd
  and lz4 content checksums and lzip CRC-32. With `tar -b128` padding (64 KiB) the scan
  is where they are reached. A plain `.gz` cut before its footer raises `TruncatedError`
  on its read instead. An xz check fails with liblzma's generic "Corrupt input data",
  and a bzip2 block CRC with the same "Invalid data stream" as any bad input.
- Whether the scan or the last member's read meets a check depends on the codec's input
  chunking, so on member size.
- The digit count of a PAX number is checked before it is converted, so a value of
  thousands of digits is the same refusal as rule 2's.

#### Damaged header rules

These rules are part of the guarantee about a header that fails its checksum: each
numbered rule is a promise.

1. A header is followed only when its checksum does not match or is no number, all its
   other fields parse, and it has the `ustar` magic (POSIX or old GNU). A v7 tar has no
   magic, so it is never followed: member data could pass for such a header. A
   compressed tar follows these rules too.
2. The block where the next header should start must confirm it: a header that passes
   its checksum and has the magic, or the trailer with only zeros after it to the end of
   the archive, up to 1 MiB.
3. An extended header (`x`, `g`, `L`, `K`) is followed in the same way. Up to 8 damaged
   headers in a row are followed, confirmed by the block after the last one.
4. When anything in the chain does not hold, the walk stops at its first damaged header,
   with the error it gives without these rules. The bytes are not searched for another
   header: that is what salvage mode does.
5. Listing such a member reports nothing; every read of it reports
   `MEMBER_HEADER_DAMAGED` with the header's offset. `STRICT` refuses that member and
   reads the others. The error at the end names the first four followed headers and
   counts the rest.
6. A forward-only walk holds the member's data to look at the block after it, at most 4
   MiB. Past that it stops at the damage, and the error says how to read the rest: from
   a pipe, save the archive to a file; from a file opened with `streaming=True`, open it
   without `streaming=True`.

#### Salvage rules

These rules are part of the guarantee about salvage mode: each numbered rule is a
promise. What salvage mode does in every format is in
[`salvage.md`](../topics/salvage.md).

1. The search starts where the default walk ends on damage: at a header that fails its
   checksum and is not followed, a block that is not a header, or a chain that is not
   confirmed. It goes forward in steps of 512 bytes, counted from the start of the
   archive. A clean end starts no search: the end marker, then zeros or nothing.
2. A block is taken as a header when its checksum passes and it has the `ustar` magic,
   POSIX or old GNU. One with no magic is taken when it can be a v7 header: its checksum
   is octal text between 0o400 and 0o377000, and its `mode`, `uid`, `gid`, `size` and
   `mtime` are octal numbers.
3. A header that is found is read as any other, with the extended headers in front of
   it. Its member lists with `MEMBER_FOUND_BY_SCAN`.
4. It is confirmed when the block after its data is again a header by rule 2, or the
   clean end. The normal walk then goes on from it, and later damage starts a new
   search. Otherwise the member lists with `confirmed=False`, and the search goes on at
   the block after its header.
5. A name that fills its field, with no long name in front of it, can be cut. The report
   then has `"name"` in `unchecked`.
6. Each range with no header in it is reported once, with `ARCHIVE_REGION_SKIPPED`.
7. A compressed tar is searched in its decoded bytes. Where the compressed stream itself
   is damaged, the walk goes on in the next part of it that decodes, for the compressors
   that salvage mode can restart: gzip, lzip, zstd, LZ4, bzip2 and xz. For any other
   compressor the walk ends there. What such a part is, and when its place counts as
   known, is on [`salvage-segments.md`](../topics/salvage-segments.md).
8. When the place of the next header is known or confirmed, the walk goes on there, and
   searches by rule 2 when there is none. The member's report then has
   `method="stream_segment"`, or `"header_search"` after a search.
9. When it is not, a header can start at any byte. Every byte is tried, and only a
   header with the `ustar` magic is taken; from there the walk goes in steps of 512
   bytes again. The report has `decoded_offset_known=False`. gzip, lzip, zstd and LZ4
   can give a wrong number of bytes before their check fails, so there every byte is
   tried at any damage.
10. A PAX `x` header or a GNU long name that such a gap separates from its member is
    dropped, and the member lists by its own header.

#### Number rules

These rules are part of the guarantee about the header forms: each numbered rule is a
promise.

1. An octal field is read as GNU tar 1.35 reads it: one leading NUL and leading blanks
   are skipped, then come digits up to the first NUL or blank. The bytes after that are
   not read. A field with no digits is 0, `mtime` aside. The checksum field is read in
   the same way.
2. A field whose first byte is `0x80` or `0xFF` is a base-256 number.
3. The checksum may be the unsigned sum or the signed one.
4. The `prefix` field is joined to the name only under the ustar magic. A GNU
   incremental archive has a time in its place, and its names come out without it.
5. `devmajor` and `devminor` are read only for a character or block device in a ustar or
   GNU header. When one is no number, the device lists without them and
   `MEMBER_HEADER_RECORD_SKIPPED` is reported. A v7 header has no `uname` and `gname`.
6. A PAX `size`, `GNU.sparse.size` or `GNU.sparse.realsize` of more than 20 digits,
   leading zeros aside, and a number of more than 20 digits in a PAX 1.0 sparse map,
   raise `CorruptionError`. A PAX `uid` or `gid` that long is ignored.

#### Member type rules

These rules are part of the guarantee about a member's type: each numbered rule is a
promise. They hold in both modes.

1. `5` is a directory, and so is GNU's `D`, whose list of contents is skipped with no
   `size` and no report. `2` is a symlink and `1` a hard link. `0`, NUL, `7` and the old
   GNU sparse `S` are files.
2. A header with the typeflag `0`, NUL or `7` whose final name ends in `/` is a
   directory. The final name is the one after a PAX `path` or a GNU long name. An `S`
   with such a name stays a file.
3. `3`, `4` and `6` are `OTHER`, and `extra["special_file_type"]` says `"char_device"`,
   `"block_device"` or `"fifo"`. A size on such a header, its own or from a PAX record,
   a global one included, raises `CorruptionError` at that header.
4. GNU's volume header `V` and its multi-volume `M` are `OTHER`. Their data is skipped
   by its size, with no report.
5. A typeflag that archivey does not know is a file of the declared size, which reads
   and extracts. With a size of 0 it is `OTHER`, with a `size` of 0, and is not
   extracted. Both report `MEMBER_TYPE_UNKNOWN` once at listing, which `STRICT` reads.
6. The types in rules 4 and 5 have no `extra["special_file_type"]`.

#### Declared size rules

These rules are part of the guarantee about a folder or a link that declares a size:
each numbered rule is a promise. They hold in both modes. Each report comes once, at
listing.

1. A directory by type rule 2 with a size keeps that `size`, and `MEMBER_DATA_IGNORED`
   is reported. `open()` and the stream of `stream_members()` give the bytes. Extraction
   creates the directory only. The same holds for a `5` header whose size comes from a
   PAX record, its own or a global one.
2. For a `5`, `2` or `1` header with a size in its own field, the next block decides.
   When it is a header, the size names no data: the member lists the `size` its type has
   without data (0, or a symlink's target length), that header is read next, and
   `MEMBER_HEADER_AMBIGUOUS` says `size_on_no_data`.
3. When it is not, and the header is a `5`: if the walk ends on a zero block inside the
   declared span, the directory lists with a `size` of 0 and `MEMBER_DATA_IGNORED` is
   reported. It has no data to open, and the end of the archive is judged as after a
   file. A walk that ends at the end of the span or later reports nothing. A block that
   is neither a header nor zero right after the directory raises `CorruptionError`,
   which names it.
4. When it is not, and the header is a link: the declared blocks are skipped, so a zero
   block among them does not end the listing. The link lists the `size` every link has,
   `MEMBER_DATA_IGNORED` is reported, and extraction creates the link and writes the
   bytes nowhere. The declared span is read at most once, to its end and no further.
   Blocks that the archive cuts short raise `TruncatedError` after the link is listed.
5. One case of rule 4 is different: all the declared bytes that the archive holds are
   zeros, and no header comes after them. Then the first of these blocks ends the walk,
   and the end of the archive is judged from there. So a link that declares 600 bytes in
   front of an ordinary trailer gives the report about the link alone.
6. A link whose size comes from a PAX record, its own or a global one, has its blocks
   skipped whatever comes after the header, and `MEMBER_DATA_IGNORED` is reported. Rules
   2 and 5 do not apply to it: blocks that the archive cuts short raise
   `TruncatedError`, and an archive that ends where the span does reports
   `ARCHIVE_EOF_MARKER_MISSING`.

#### PAX rules

These rules are part of the guarantee about how PAX records combine: each numbered rule
is a promise.

1. A global (`g`) header replaces the records of any earlier one, and does not merge
   with them. Only `hdrcharset` carries over.
2. A later `x` header for one member replaces an earlier one, its sparse map included. A
   `g` header between them does not drop it.
3. A key repeated in one header keeps its last value in an `x` header and its first in a
   `g` header. This holds for `hdrcharset` too, and the one kept decides how the names
   of that header are decoded.
4. An empty value sets `linkpath`, `uname` and `gname` to empty. A link with an empty
   `linkpath` has no target: `SYMLINK_TARGET_UNAVAILABLE` at listing, and at extraction
   `LINK_TARGET_UNAVAILABLE`, after which the run goes on. An empty `size` raises
   `CorruptionError`. An empty `path`, `mtime`, `atime`, `ctime`, `uid`, `gid` or
   `hdrcharset` is skipped, so the earlier record of the same header, the global record
   or the header's field stays in force. Any other empty value is kept in
   `extra["tar.pax_headers"]`.
5. A `path`, `GNU.sparse.name`, `linkpath`, `uname` or `gname` ends at its first NUL.
   The cut comes before rule 4.

#### Name rules

These rules are part of the guarantee about names: each numbered rule is a promise. How
`fallback_encoding="auto"` guesses is in [`member-model.md`](../topics/member-model.md)
§2.

1. The fields of a ustar, v7 or GNU header, long names included, declare no encoding.
   When their bytes are not UTF-8, they are decoded with `fallback_encoding`, and
   without one as UTF-8. Both use `surrogateescape`, so a byte that the codec leaves
   undefined stays as a lone surrogate. Under `"auto"` a name and a link's target take
   the guessed codec when it decodes them, and `uname` and `gname` are decoded as with
   no `fallback_encoding`.
2. A PAX record is UTF-8. When its bytes are not, rule 1 applies to it. Under
   `hdrcharset=BINARY`, in its own header or in the global header in force, it declares
   no encoding, and rule 1 applies from the start.
3. A member whose name went through a fallback reports `MEMBER_NAME_FALLBACK_ENCODING`
   with the codec: the caller's, or `"surrogateescape"`.
4. A codec that raises even with `surrogateescape`, such as `idna`, or `utf-16` over an
   odd number of bytes, fails neither the open nor the listing: the field is decoded as
   with no `fallback_encoding`. A codec that would read ASCII as something else, such as
   `cp037`, never sees an ASCII field.
5. The values in `extra["tar.pax_headers"]` are decoded as the names are.

#### Header fields and member metadata

**Header numbers** ([Number rules](#number-rules)). GNU tar's reader is `from_header`.
It skips one leading NUL because an old writer put it there when the previous field
overflowed. So `644\0XYZ\0` is 0644 and `12 34\0` is 012; a byte other than a NUL or a
blank right after the digits refuses the header. The checksum match is what guards the
block. A field of only blanks is 0 here and in `tarfile`; GNU tar reports it and reads
-1. GNU tar lists a device whose number does not parse with a garbage number. An old GNU
sparse real size that is negative or past 2**63 - 1 refuses the header and stops the
walk, where GNU tar reads on (§5, §6). The limit of 20 digits is GNU tar's buffer for a
sparse map's numbers. The digits are counted before `int()` sees them, so its own limit
on long numbers never shows.

**The walk stops at the listing caps.** Listing pulls one header per call and registers
the member, counting it against `ListingLimits`, before the next header is parsed, so a
header bomb stops at the member that crosses `max_members` or `max_metadata_bytes`. The
walker takes a budget for each member's headers: what is left of `max_metadata_bytes`,
in every walk, streaming included. An extended header is charged its
declared size before it is read, and the headers of one member's chain draw from one
budget, so four 300 KB PAX headers under a 1 MiB cap raise `ResourceLimitError` before
the fourth is read. Each distinct keyword of a PAX header is charged 256 bytes more as
it is parsed (`PAX_KEYWORD_BYTES`), since a short keyword keeps about 30 times its
bytes in objects; a repeated keyword, such as a sparse 0.0 map's offset records, is
not charged again. A sparse map is charged 24 bytes per entry from its entry count
before its entries are parsed: a 0.0 map by its offset records, a 0.1 map by its commas,
a 1.0 map by its count line and an old GNU map block by block. A few kilobytes of
compressed map can hold millions of entries, so the member keeps the map in two arrays
of 8-byte numbers, and registration counts it against `max_metadata_bytes` as listing
text. PAX global records are held once per global header: members with no records of
their own share one read-only snapshot, which is why `extra["tar.pax_headers"]` is
read-only, and each member is still charged for them as if copied: 96 bytes per entry
plus its keyword and value (`TEXT_ENTRY_BYTES` in `internal/listing_limits.py`). A
member with records of its own does get a copy, so the walker charges that copy, 96
bytes per global record, before it makes it. When the walk raises
partway, the members already registered stay, so `members_report()` keeps its salvaged
prefix. The walker keeps nothing behind the listing, so a pass holds one list of
members. On a streaming reader, `members_report()` counts members against the cap as
they arrive and raises at the one past it. `stream_members()` and
forward-only iteration are not capped, by design, and their list grows for the whole
pass.

**Member metadata** is mapped in `_to_member`:

| Field | From |
| --- | --- |
| `type` | By [Member type rules](#member-type-rules) and [Declared size rules](#declared-size-rules); the text after this table says how. `extra["tar.type"]` holds the typeflag byte |
| `name` | The name the walker resolved: a PAX `GNU.sparse.name` or `path` record, else a GNU long name, else the header's `name` (with `prefix` joined under the ustar magic only). Decoded as below and normalized with `backslash_is_separator=False`, since a backslash is a legal POSIX filename character. `./` prefixes go and a directory gets a trailing `/`, with `MEMBER_NAME_NORMALIZED` for other changes (`//`, a `/./` inside the name, a trailing `/` on a link). A leading `./` alone is not reported (maintainer ruling 2026-10-31): `tar czf a.tar.gz .` writes it on every member, and every reader strips it |
| `link_target` | The link name (a PAX `linkpath`, else a GNU long link name, else the header's `linkname`), decoded as below, for symlinks and hardlinks; the walker drops a link name on any other type before keeping it. A symlink's target stays as stored. A hardlink's target names a member, so it is normalized as a member name at registration (`normalize_hardlink_target`; maintainer ruling 2026-11-11): a tar made from `./d` stores `./d/b` and lists it as `d/b`, the `name` of the member it links to. A final `/` stays, so the target names only a directory, and a root-only target (`./`, `/`) lists as `.` and names no member. `link_target_member` is the resolved one |
| `size` | The logical size for a file, which for a sparse member is the size its sparse records declare, not the bytes stored. A symlink: the length in bytes of its `link_target` in UTF-8. 0 for a directory without data, a hard link, a device and every other type ([Data fields](../topics/member-model.md#data-fields)). `compressed_size` is never set, and `compression` is `STORED` for a file and for a directory with data, and empty for the rest |
| `modified` | As the Guarantees say. The PAX record is parsed once, with its fraction. `HeaderBlock.mtime` is `None` when no digit is read before the byte that ends the number (`records_no_time`), as in a field of NULs and blanks, which GNU tar 1.35 and `tarfile` read as 0 when it is all NULs (maintainer ruling 2026-10-30; §6). An octal zero stays the epoch |
| `accessed`, `created`, `ctime` | PAX records only. A number is `-?digits(.digits*)?`, as in GNU tar 1.35. Python's wider float syntax (`+1000`, `1e3`, `1_000`, blanks, `.5`, `inf`) is not one. The report quotes the first 40 characters of the value |
| `created` | libarchive writes `LIBARCHIVE.creationtime` when the source OS has a birth time. No other TAR writer is known to store one, so `created` is `None` for most archives |
| `mode`, `uid`, `gid`, `uname`, `gname` | As the Guarantees say. 2³² - 1 is the end of `uid_t` and `gid_t` on every platform GNU tar ships on. GNU tar also reports an id past it ("out of range", exit 2); archivey says nothing. `mode` is masked before `stat.S_IMODE`, so a negative or wider-than-32-bit base-256 mode cannot fail the listing |
| `is_sparse` | True for an `S` typeflag in an old GNU header and for all three PAX sparse encodings. Sparse records on a link, device, FIFO or directory make no sparse member |
| `extra` | `tar.type` always; `special_file_type` on device and FIFO members; `tar.pax_headers` when there are any (a read-only `dict` subclass; members with no records of their own share one per set of global records); `tar.devmajor` / `tar.devminor` for a character or block device (`3`, `4`) in a ustar or GNU header, the only headers GNU tar reads them from; a FIFO or a v7 header has none, and bytes in those fields there are not read. A device whose field is not a number has none either, and carries `MEMBER_HEADER_RECORD_SKIPPED` |

**How the types and declared sizes are decided.** `TarWalker._resolve` decides on an
old-style directory, once the final name is known. GNU tar 1.35 sends `0`, NUL and `7`
to `extract_dir` on a trailing slash (`extract.c`), and an old GNU sparse `S` to a file.
7-Zip agrees for NUL and `0`. It lists a contiguous `d/` as the file `d` and then fails
to extract `d/f` under it, so GNU tar decides: DR-25's ruling names NUL and `0`, and `7`
follows from the "When consistency and the official tool disagree" factors in
`design-rules.md`. An unknown typeflag that declares data is extracted by GNU tar 1.35
("Unknown file type '9', extracted as normal file") and listed and extracted by 7-Zip
23.01, both measured on `9` and `z` (DR-25; maintainer ruling 2026-10-17). GNU tar and
libarchive ignore the size field of a device or FIFO header; §6 says why archivey
refuses it. GNU tar 1.35 skips the bytes that a PAX `size` declares after a folder or a
link (measured 2026-10-30), and a member stored in them is no member to it.

A `5`, `1` or `2` header is in `NO_DATA_TYPES`, so the walker reads the next header
straight after it, as GNU tar, bsdtar and 7-Zip do for a `5`. `_verify_tar_eof` reports
the directory whose declared span the walk ended in: nothing tells whether the zero
block is its data, read as the marker, with members hidden behind it, or the trailer
after blocks that were never written. For a link `TarWalker._place_link_data` decides at
its header where the next one starts, and reads the span at most once. GNU tar and
`tarfile` skip no blocks after a link: a zero span ends their listing, and other bytes
are "Skipping to next header" (exit 2). 7-Zip skips a symlink's blocks but not a hard
link's, so it loses a member that follows a symlink header at once.
`_directory_has_data` and `LinkData.FRAMED` are the cases with a PAX `size` (§6).

A pass that is the listing (a streaming pass, or a random-access pass with no listing
call before it) yields each member before the walk has seen the rest, since TAR has no
index. A later copy of the name makes the member `is_current=False`, and a link gets its
`link_target_member`, when the pass reaches the end of the archive. A pass left early,
or one that fails, updates nothing; a later `members()` on a random-access reader
updates the same objects. After damage (a truncated archive, salvage mode) a later copy
may be in the lost part. A pass after `members()` yields members already updated. A TAR
link target is in the header, so nothing else is late: no TAR member changes type, name
or mode after it is yielded.

**How names are decoded** ([Name rules](#name-rules)). Names keep their bytes until
`_to_member` decodes them, once, knowing where each came from. UTF-8 comes first for an
undeclared name in every format (design rules, ruled 2026-10-07). UTF-8 is tried before
the codec for ASCII too, so an ASCII name never reaches it: `cp037` read `abc` as `/ÂÄ`,
and `utf-16` failed the open. Codecs that can fail on a name are `utf-16` on an odd byte
count, `utf-32` on a code point out of range, `utf-7` on a bad `+` shift, and `idna`,
which has no `surrogateescape`. The report on a fallback shows that another
`fallback_encoding` could change that name and no other. With `fallback_encoding="auto"`
the codec is guessed from the names and link targets so far
(`internal/name_encoding.py`); `uname` and `gname` are neither guessed nor evidence.

**How PAX records combine** ([PAX rules](#pax-rules)). GNU tar 1.35 combines them so
(measured 2026-10-30), which is not quite what POSIX says or what `tarfile` does. Each
difference would frame or name a member differently from GNU tar (DR-6):

- POSIX and `tarfile` merge global headers. That `hdrcharset` carries over is archivey's
  reading: a listing cannot show what GNU tar does with it.
- Merging two `x` headers, as archivey did, let a dropped `size` frame the next member
  as data. GNU tar cannot read a 0.0 map split across `x` headers either ("excess
  GNU.sparse.offset").
- POSIX deletes the header's field on an empty value. GNU tar calls an empty `size`
  malformed, and keeps an empty `path` from naming anything. For an empty hard link
  target it substitutes `.`, and fails that link. The keywords that are skipped when
  empty are `_EMPTY_VALUE_SKIPPED`.
- GNU tar writes an empty `SCHILY.xattr.<name>` for an empty extended attribute, and the
  record is the only trace that the attribute exists (maintainer ruling 2026-10-31).
- The cut at a NUL is in `parse_pax_records`. A header field and an `L` or `K` name end
  there too.

#### Ambiguous header shapes

The list of `MEMBER_HEADER_AMBIGUOUS` shapes below is part of the guarantee about header
shapes that no known writer makes. Which header makes each shape is a promise. What
other programs do with it is background.

Where a difference that the PAX rules settle, or a shape like it, comes from no known
writer, the member is reported with `MEMBER_HEADER_AMBIGUOUS` (`HeaderAmbiguityContext`,
in `ARCHIVE_INTEGRITY_CODES`; maintainer request 2026-10-30: match GNU tar, and report
what no real writer writes), once per shape. `TarWalker._next_entry` collects them as
`TarEntry.ambiguities` (`Ambiguity`), one entry per shape and field, and the reader folds
the entries of one shape into one report: `field` is the first, `more_fields` counts the
others, and the message names at most three of them; a global header's are reported on the member
after it, and a global header with no member after it frames and names nothing, so it is
not reported.

The tar-minefield cases cited below are in [`../tar-minefield-results.md`](../tar-minefield-results.md),
with every case's result under each policy.

- `global_replaced`: a `g` header that drops a key an earlier `g` header set (one entry per dropped key, folded into one report, `hdrcharset` aside). GNU tar writes one
  `g` header; `tarfile` and POSIX merge them.
- `repeated`: one field set twice for one member: two `L` or two `K` headers (GNU tar
  keeps the last, `tarfile` the first), a PAX key twice in one `x` or `g` header, or two `x` headers for one member (field `x`: GNU tar drops
  all but the last, `tarfile` merges them). The sparse 0.0 map's `GNU.sparse.offset` and
  `GNU.sparse.numbytes` repeat by design and are not reported.
- `nul_in_value`: a NUL inside a `path`, `GNU.sparse.name`, `linkpath`, `uname` or
  `gname` value (PAX rule 5); `tarfile` keeps the bytes after it. Or a NUL in any PAX
  keyword: archivey uses the whole keyword, and a reader that cuts it
  at the NUL reads another key (`path\0junk=evil` as `path=evil`).
- `both_families`: a GNU `L` (or `K`) header whose name a PAX record overrode, as
  `_resolve` decided it (`name_source`/`linkname_source` is `PAX`): the member's own or a
  global `path`, its `GNU.sparse.name`, or a `linkpath` on a link. GNU tar uses the PAX
  record; `tarfile` uses whichever comes first. A PAX `path` that the NUL cut leaves empty,
  or a `linkpath` on a typeflag with no link, overrides nothing and is not reported.
- `global_member_field`: a `g` header carrying `path`, `linkpath` or `size`, which then
  names or frames every later member.
- `mixed_chain` (field `x`): `L` or `K` headers and an `x` header in one member's chain,
  in either order, when `both_families` (on `path` or `linkpath`) is not reported, which
  already names the mix. GNU tar applies both to the
  member. To a reader that knows only PAX an `L` header is a member of an unknown type,
  so an `x` header before it, and its `size`, applies to the `L` header (tar-minefield F10 and N23).
- `global_in_chain` (field `g`): a `g` header between an `x` or `L` header and its
  member. GNU tar applies the `x` or `L` header to the member; a reader that applies it to
  the `g` header names the member by its header (tar-minefield F19).
- `empty_value`: an `x` record whose empty value PAX rule 4 skips: `path` (a reader
  that follows POSIX's "delete" literally can drop the header name too) or a number (GNU
  tar reports it as invalid and exits 2). Not in a `g` header, where an empty value is
  how POSIX unsets a global record (tar-minefield N22). Only `path`, `mtime`, `atime`,
  `ctime`, `uid` and `gid` count (`_EMPTY_VALUE_REPORTED`): GNU tar writes an empty
  `SCHILY.xattr.<name>` record for an empty extended attribute with `--xattrs`, and
  other keywords name and frame nothing. Only the key's last record in the header
  counts: `path=` then `path=foo` names the member `foo` and is `repeated`. A value
  empty only after the NUL cut is `nul_in_value` alone.
- `leading_zero` (field `size`, `GNU.sparse.size` or `GNU.sparse.realsize`): an `x`
  header number such as `0777`. It is decimal (777), as GNU tar and POSIX read it; a
  reader using `strtoul(s, NULL, 0)` reads 511 (tar-minefield F26). These are the
  numbers that frame a member or give its listed size. A sparse map's offsets and
  lengths are not checked: the walk requires the chunks to sum to the stored size, so a
  map read as octal frames nothing differently.
- `field_tail` (field `size`, `name`, `prefix` or `linkname`, or `x size`, `g size`,
  `L size` or `K size` for an extended header's own size): the field has a tail after
  the byte that ends it. For a size that is bytes other than NULs and blanks after the
  digits; for a name field (`prefix` only under the ustar magic, the one that joins
  it) it is any byte after the first NUL, the NUL padding aside, a blank included,
  since a blank is a byte of a name. They are ignored, as GNU tar ignores them. Two
  times in the last 24 bytes of `prefix` are not a tail (`_STAR_TIMES`): star stores the
  access and change times there, and so does node-tar, which packs npm's packages. Nor
  is the end of `././@LongLink` behind a name of up to 11 bytes in a GNU header
  (`_LONG_LINK_NAME`), at its own place in the field and with nothing after it: rattler,
  which builds conda packages, fills the name field with that text and writes the real
  name and a NUL over its start (`bin/yt\0ngLink`; conda-forge's memray, yt and upv,
  2026-12-30). A size field of `000000 1000` is 0 to GNU tar and 512 to a reader that
  skips the blank, which then reads the next header as data (tar-minefield F12, N14); in
  an extended header that reader also reads other records or another long name. The walk
  checks the member fields inline for every member and calls `_field_tails` only when
  that check trips. A member field that an extended header overrode (a PAX `size`, an
  `L`, `K` or PAX name) is not reported.
- `size_on_no_data` (field `size`): a `5`, `1` or `2` header with a size of its own,
  when the block after it is a header, member or extended, which the walk reads next
  (no PAX `size`, and for a link, `link_data` is `None`). A reader that skips the size
  reads that header as data (tar-minefield F33, F34).
- `signed_checksum` (field `chksum`): a header whose checksum matches only the signed
  sum of its bytes (`HeaderBlock.signed_checksum`), as SunOS 4 and Ultrix tars wrote
  it. GNU tar and `tarfile` accept it; a reader that takes only the POSIX unsigned
  sum refuses the header, or skips ahead and frames every later member differently
  (tar-minefield F06). No current writer produces it, and the corpus's scan of real
  tarballs found none.
- `magic_version` (field `version`): the POSIX magic `ustar\0` with a version other
  than `00` or NULs (`_USTAR_VERSIONS`; some Java archivers write NULs). GNU tar reads
  it as ustar and joins the prefix; a reader that takes it as v7 drops the prefix
  (tar-minefield F11).
- `newline_in_value` (field: the PAX keyword): a value holding a newline and then text
  that looks like a record, `12 size=512` (`_RECORD_AFTER_NEWLINE`), outside
  `_NEWLINE_ALLOWED_PREFIXES` (`SCHILY.xattr.`, `LIBARCHIVE.xattr.`, `SCHILY.acl.`,
  whose values are arbitrary bytes or lines). A newline with no such text after it is
  not reported: GNU tar 1.35 `--format=pax` and `tarfile` write one for a file whose
  name holds it (measured 2026-12-27). Records are framed by their length, so the
  newline is a byte of the value, as POSIX and GNU tar read it; a reader that splits
  records on lines reads another record, a `path` or a `size`, even from a `comment`
  (tar-minefield F13, F28). A newline in the keyword is reported too, whatever the
  keyword: it is the same smuggled record one byte earlier (`k\n12 size=512`).

An empty value is not reported for `uname`, `gname` or `linkpath`, where
it is stored: an empty `uname` or `linkpath` is how a writer clears a global value
(an empty link target is reported as `SYMLINK_TARGET_UNAVAILABLE`), and an empty `size`
is already `CorruptionError`. A ustar or GNU header field that differs from the PAX record
overriding it is not reported either: writers put a cut name or a capped size there on
purpose.

#### Shapes that readers disagree on

Shapes that real writers produce, and that other readers make another tree of, are read
as GNU tar reads them and reported with `MEMBER_READERS_DISAGREE`
(`ReaderDisagreementContext`, attached to the member; advisory, out of
`ARCHIVE_INTEGRITY_CODES` and logged at INFO: maintainer request 2026-10-31, so a caller
checking an archive that another tool will extract can refuse them with `PEDANTIC` or
`raise_on=`). `_to_member` emits the TAR ones:

- `file_named_as_directory`: an old-style directory, a regular-file header whose final
  name ends in `/` (tar-minefield K01; v7 tars of sendmail and tcp_wrappers).
- `link_name_on_file`: a regular file whose header field or PAX `linkpath` stores a link
  name (K02; bgen 1.1.7 writes the header field).
- `star_prefix`: a ustar header with star's `tar\0` at 508 whose prefix runs past star's
  131 bytes (N10; star's archives of berkeley-db and ncurses). `parse_header_block` sets
  `HeaderBlock.prefix_shape`; only a name taken from the header counts.
- `gnu_prefix_bytes`: an old GNU header, not `S`, with a byte at 345, where GNU tar's
  incremental archives keep atime (N11). `tarfile` joins the prefix for that magic.

The base reader reports two shapes every format can hold, in `_register_member`: a hard
link whose target is a symlink listed before it (`hardlink_to_symlink`, S06), and a
member with the name of an earlier one, with or without a final `/`, when the two are not
both directories (`MEMBER_NAME_DUPLICATE`, S04, S07 to S10).

### 2.3 Member data

**A member's stream is a view of its data area.** In random access it is a `SharedView`
over the reader's byte stream (the source, or the codec stream), from the member's
`data_offset` for its `stored_size` bytes, and seeks the shared stream before a read
when the handle is not already there. On a compressed tar the view has an 8 KiB buffer
above it, so small reads do not each reach the decoder. A seek past the end returns the
target and the next read returns `b""`, as in every other format. In a streaming pass,
and in a random-access pass whose walk is still running, the member is read through the
walk's own stream (`TarWalker.open_data`). A sparse member is a `SparseStream` over
either: it serves the logical bytes, zeros in the holes, and reads the stored stream only
inside a chunk. A sparse member cut in its stored data is a cut member as in the
Guarantees, wherever the cut lands (inside a chunk, at a chunk's first byte, or in the
hole before one): the bytes before the cut are the logical ones, holes included.

#### Sparse rules

These rules are part of the guarantees about sparse files: each numbered rule is a
promise.

1. Every map is parsed while the archive is listed, and counted against
   `max_metadata_bytes` before its entries are kept: one over the limit raises
   `ResourceLimitError`.
2. A PAX map that does not parse raises `CorruptionError` during the listing: a value
   that is no decimal number or is past 2**63 - 1, a 0.0 record with more than one
   number, an odd count of numbers in a 0.1 map, or a number of more than 20 digits in a
   1.0 map. An old GNU map that does not parse is a header that does not parse ([End
   rules](#end-rules) 1).
3. A member whose own `GNU.sparse.major` is 1 or more is read as 1.0, whatever its minor
   version and whatever 0.x records it has too. A major of 0, or one that is no number,
   with no 0.x map raises `CorruptionError`.
4. The map is compared with the member's sizes before any of its data is returned: when
   it is opened, or on the first read in a streaming pass, so skipping the member costs
   nothing. A negative entry, a chunk (an empty one too) that ends past the logical
   size, a logical size past 2**63 - 1, or chunks that do not add up to exactly the
   bytes stored raise `CorruptionError`.
5. Chunks out of order or overlapping raise `UnsupportedFeatureError`, when rule 4 finds
   nothing. Empty chunks are not held to an order.

#### How the sparse rules are applied

**Rule 4's exact sum.** `validate_sparse_map` makes the check. The walker knows the
stored size exactly, so a map that names 1 to 511 bytes fewer than the member stores is
refused too: bytes inside a member that nothing names are damage (DR-3), and GNU tar
1.26 to 1.35 and bsdtar write the exact sum in every encoding (maintainer decision,
2026-10-10). GNU tar 1.35 extracts such a member without the unnamed bytes. An empty
entry past the logical size loses no bytes; it is refused because the map contradicts
its own declared size (DR-1). GNU tar 1.35 refuses a chunk past the logical size in old
GNU and PAX 1.0, and reads it in PAX 0.0 and 0.1.

**Rule 5's unsupported maps.** GNU tar 1.35 reads both, writing each chunk at the offset
the map gives. Serving the chunks in logical order on the streaming path would mean
buffering up to the member's logical size (DR-9). Only crafted archives are known to
hold such a map, and there is no plan to support it; revisit if a real archive appears
(§6). Empty entries are exempt from the order check, since GNU tar ends a map with
`(realsize, 0)` and the old GNU header pads its slots with `(0, 0)`. One function makes
all of these checks for the four encodings (old GNU and PAX 0.0, 0.1, 1.0), since the
walker turns each into the same `SparseMap` of offsets and lengths.

**Rule 3, the major version chooses a PAX sparse encoding.** A
member's own `GNU.sparse.realsize` with a global major of 1 or more counts as its own
major. GNU tar 1.35 reads it so: with a `GNU.sparse.size`
it lists the realsize, and with a `GNU.sparse.map` it warns and still reads the 1.0 map.
Without such a major, the 0.x records choose: `GNU.sparse.map` is 0.1, then
`GNU.sparse.size` or `GNU.sparse.offset`/`numbytes` is 0.0. A 1.0 member with no
`GNU.sparse.realsize` ends at its greatest chunk end, which is what GNU tar 1.35 extracts
(it lists the stored size, the header's or a PAX `size` record's, map blocks included); a
chunk ending past the stored size is damage, as GNU tar calls it malformed. A realsize of
0 is kept, so a chunk ends past it and the member fails, as in GNU tar. An empty
`GNU.sparse.realsize` is damage, as GNU tar and `tarfile` both refuse it.

#### How the bytes are read

**Only an old GNU header holds sparse slots.** Typeflag `S` under ustar or v7 magic is a
regular file of its stored size, with the ustar prefix joined to its name: in a ustar header
bytes 345.. are the prefix. GNU tar 1.35 reads it so; `tarfile` reads the slots whatever
the magic says.

**A seek the filesystem refuses reads as the end of the data.** The walker seeks to
offsets it adds up from size fields, and a PAX or base-256 size can put one anywhere. An
offset past 2**63 - 1 is refused before the seek, with `CorruptionError`: no file has a byte
there. A smaller one can still be past the largest file the filesystem holds: ext4
(about 16 TiB) refuses the seek with `EINVAL` or `EOVERFLOW`, while APFS and a `BytesIO`
accept it and the next read finds the end. The archive is shorter than any file that
filesystem can hold, so the offset is past its end either way, and the reader raises
`TruncatedError` naming the offset. One archive then gives one error from every source
on every OS (DR-5), and it is GNU tar's answer for the same bytes (`Unexpected EOF in
archive`). The `except` holds one absolute seek to an archive-chosen offset, which is
why `EINVAL` is an archive fact here though extraction deliberately does not translate
it ([`extraction.md`](../topics/extraction.md) §3).

**A plain tar reads the member's bytes from the source**, at the offset the walk found.
Random opens cost one seek each, and members can be read in any order.

**A compressed tar seeks in the decompressed stream.** Forward is decode-and-discard.
Backward goes to the nearest resume point before the target and decodes forward from
there. A random-access reader asks its codec stream for restart points whether or not
`seekable_members=True` was passed (`StreamConfig.restart_points`, maintainer ruling
2026-11-10, fsspec-integration task 3.6): a zlib snapshot about every MiB for gzip and
zlib (none under PyPy, [`gzip.md`](gzip.md) §2.3), and every gzip member, zstd frame,
bzip3 block, xz block and lzip member start and every `compress` CLEAR code a decode
passes. The listing decodes the whole stream, so it passes them all. These are only
points a decode found: the file's own index (the xz index, lzip trailers, a zstd seek
table, a BGZF, mgzip or bzip3 walk) is read on declared seek demand only (maintainer
ruling 2026-11-10, after a crafted xz index made a default read return another member's
bytes). xz finds its blocks from the block and LZMA2 chunk headers as it decodes, and
keeps them once liblzma has decoded the stream to its end and the stream's index lists
the same blocks (`_XzBlockWalker`). The gzip snapshots are capped at
`MAX_SNAPSHOT_BYTES` (32 MiB). The walk tells the codec stream where each member's
header starts, one member ahead (`TarReader._expect_member_at`), and gzip and zlib then
take snapshots at member headers; [`gzip.md`](gzip.md) §2.3 has the spacing, the
snapshots a large member still gets inside it, and the measured memory. In return a
member read after the listing resumes near the member instead of decoding the archive
again from its first byte. Accelerator `AUTO` still resolves as for a stream read once,
since only `seekable_members=True` declares seek demand. Plain bzip2 has no restart
point but the start, unless the `rapidgzip` accelerator is engaged and brings its own
index. A streaming reader keeps none: its walk never seeks back. Each backward seek that
discards 1 MiB or more reports `STREAM_REWIND_REDECOMPRESSES` with the byte count; the
first on a stream logs, later ones only escalate, and a caller who wants a rewind to
fail sets that code to `RAISE`. A listing ends at the far end of the stream, so the
first `open()` after `members()` is already a backward seek. `stream_members()` decodes
the stream once and is the path `docs/formats.md` tells callers to use. On a
random-access reader whose walk has not ended it is one pass through the walk
(`_iter_with_data`): the walk parses one header at a time, registers the member as it
arrives (so `members()` afterwards serves the same list), and the member's data is read
from where its header left the stream, before the next header. On a plain tar that read
is clamped to the file's length and issued once, and a read larger than the 8 KiB buffer
rewinds the prefetched tail so the file's own buffer is what comes back. A compressed
tar keeps stepped reads: rewinding a codec would decode the tail again. After a full
listing it reads the members' data in archive order, one forward sweep after a single
seek back to the first member. `extract_all()` takes the one-pass path too (§2.4).

**A small compressed tar keeps what its walk decodes** (`KeptStart`): the listing has
those bytes anyway, and a read of a file of up to 1 MiB is then a slice of them. Small
means at most 8 MiB, the file and its decoded bytes both. Past that everything kept is
dropped, and also when `SpoolLimits.max_seek_bytes`, which the bytes are charged to, has
no room. Only the one step for small files reads them ([member
streams](../topics/member-streams.md#small-files-in-one-step)). The walk and the
ordinary streams read the codec stream as if nothing was kept, so every error and check
still comes from there. On 6,000 files of 40 to 900 bytes, a listing and a `read()` of
each took 162 µs a file and takes 64; `read()` in random order took 550 µs and takes 8.

**`streaming=True` hands each member out as the pass reaches it.** A member's stream is
good only until the pass moves on, because the walk reads through whatever the consumer
left and then reads the next header from the same stream; keeping one and reading it
later raises `ValueError` on a closed file. A hardlink or symlink in a streaming pass
resolves against members already seen.

**A hardlink resolves to an earlier member only, in both modes.** A hardlink is a
reference to a file already archived: tarfile's `_find_link_target` searches only the
members before the link and takes the last match, and `tar(1)` links to what it has
already written. The base reader never looks forward for a hardlink's target, for any
format, so a hardlink whose only same-named member comes after it has no
`link_target_member`. A symlink is a path, not a reference, and resolves
to the last member of that name either way.

**`MemberStreams.CONCURRENT`** puts one lock around every read of the shared byte
stream: each read the walk's buffer makes, each member read with the seek it makes
when the handle is elsewhere, and the end-of-archive reads. A member's `seek` and `tell`
change only its view's own position. The lock makes interleaved reads correct. It does
not make them parallel, and on a compressed tar they still share one decompressor.
A streaming reader takes the same lock, uncontended, so both modes have one
critical-section shape.

**Nothing verifies member data.** The format has a checksum over each header and none
over data. On a compressed tar the compressor's own check catches a corrupted byte when
decoding reaches the end of the stream; gzip's CRC32 and xz's block checks are what a
tar reader relies on. A plain tar has no such check.

### 2.4 Extract

Path safety, collisions, limits and the extraction filter are the shared machinery
([`extraction.md`](../topics/extraction.md)). Three things are
TAR's own.

**Hardlinks are resolved by a pull-based coordinator.** The source always comes first in
a tar (a hardlink with no earlier source has no target, §2.3), so an unfiltered
`extract_all()` links every hardlink in one pass with `os.link()`. A `members` selector or `filter` can select a link and exclude its source.
Then a seekable reader makes the second pass of the Guarantees. When `os.link()` cannot
link ([`extraction.md`](../topics/extraction.md) §4), the coordinator tries the paths
already written newest first, and copies when each fails with `EXDEV` (another device),
or at the first that fails with `EMLINK` (the link-count limit; Windows `winerror` 1142,
1024 names on NTFS), so chained links on another device link to the first copy there. It
never lists the archive to plan ahead.

**A hardlink gets what its source gets.** The `linkname` is a member name, never a path:
extraction links to the file the end of the link chain was written to, and does not
check the string (maintainer decision, 2026-10-07). A link whose source the policy
refuses (`../x`, or `/x` under `STRICT`) is refused with it, selected or not, so the
second pass never writes a refused member's bytes under the link's name. A middle link
refused for its own name does not refuse the links after it, and a hardlink to a
symlink is written as that symlink. A hardlink to a symlink with an empty `linkname`
fails as a link to a non-file, refused symlink or not. A filter's change to a link's
`link_target` does nothing.

**Special files are blocked.** A device, FIFO or socket member is `OTHER`, and the
default filter records it as `BLOCKED` with `FilterRejectionError` rather than creating it.

**A sparse member is written dense and its holes count as output.** Extraction copies the
member's logical bytes, so every hole becomes zeros on disk and in the decompression-ratio
count. Counting the holes is a decision (§6): written out, they fill the disk like any
other output. The consequence is in §5.

Where the ratio check draws its numbers from depends on the source. A compressed tar
opened from a path is checked against the file's size; one read from a stream is checked
live against compressed bytes consumed, once `live_ratio_activation_threshold` (256 MiB)
has been written, which is why a piped `.tar.gz` bomb stops mid-pass. The floor exists
because a disk image whose data starts with a long blank run reads as a bomb until the
data after that run arrives; from a path the same file passes on the whole-file ratio.
The padding after the end-of-archive marker is left out of the number, as far as the
trailing scan reads it, and the walk's buffer does not read into it when that would pass
the limit, so padding does not change the verdict. A plain tar has nothing to decompress
and is checked against the archive size. A member read through `open()` or
`stream_members()` gets a ratio guard of its own only when it is sparse; every other
member's data is its own bytes of the stream, and is counted toward the archive-wide
total at its size (§6). The exception is the last member of a listing that ended on
damage: the archive can end, or stop decoding, inside its data, so its recorded size can
pass the bytes it has. It is left out of the total, a size counted for it before the
walk ended is dropped (`BaseArchiveReader._end_walk`), and a link to it gets a guard
that counts what is read, so a later read of another member is not refused as a bomb for
bytes the archive never held. A guard on the member itself would judge it against the
sizes counted for the others, which a well compressed archive alone puts past the ratio.

**`extract_all` is one forward pass in both modes.** Random access does not list the
archive first: `TarReader._list_before_extraction` leaves the listing to the pass,
which enforces `ListingLimits` as members arrive (`ResourceLimitError` at the member
that crosses a cap, before it is written), so a `.tar.gz` is decoded once and no rewind
is reported. What that gives up is
knowledge of the future, the same as a streaming pass: a corrupt header raises after the
members before it are written (no longer fails closed), and the duplicate-name cases
[`extraction.md`](../topics/extraction.md) §5 lists as differing in a streaming pass
differ here too. A hardlink source is always earlier (§2.3), so every source is written
or excluded by the time its link arrives; one a selector excluded is read again in the
orphan second pass.

### 2.5 Write

`create_archive()` writes a TAR, plain or compressed with gzip, bzip2, xz or zstd.
`archivey.writing` is experimental. What it promises and how it works:
[`topics/writing.md`](../topics/writing.md).

Tests build fixtures with stdlib `tarfile` and, where the
shape matters, with GNU `tar` (§8).

## 3. In the wild

**GNU tar writes `--format=gnu` by default.** Measured on GNU tar 1.35 here
(`tar --show-defaults` prints `--format=gnu -b20`): long names go in `L` records, a
sparse file under `--sparse` gets the old `S` typeflag, and every archive is padded to a
10 240-byte record. Under `--format=pax` or `--format=posix`, which the GNU manual names as
its future default, the same sparse file is a plain `0` member plus `GNU.sparse.*` PAX
records. Measured: `truncate -s 10M f; tar cf x.tar --format=pax --sparse f` is 10 240
bytes.

**Hardlink targets are stored with the path as given.** `tar cf x.tar ./d` stores member
names and hardlink targets with the `./` prefix. archivey normalizes both, so a hardlink's
`link_target` equals the `name` of the member it links to (§2.2). A symlink's target
stays as stored.

**Writers disagree on the size of an empty archive.** Python's `tarfile` writes 10 240
zero bytes, Go's `archive/tar` 1 024, and GNU `tar -b N` any multiple of 512 × N. That
disagreement is why a length rule cannot tell an empty tar from a zero-filled file
([ADR 0015](../decisions/0015-zero-filled-files-are-valid-empty-tars.md)).

**Concatenated tars are common and mostly accidental.** `cat a.tar b.tar` produces one
file with a trailer in the middle (`tar -A` does not: it overwrites the first trailer). GNU `tar -i` reads past it;
archivey lists the first archive and reports `ARCHIVE_TRAILING_DATA`.

**macOS `tar` writes AppleDouble sidecars.** bsdtar on macOS (through `copyfile`)
stores the extended attributes, ACL and resource fork of a file that has any as a
`._name` member just before `name`, unless `COPYFILE_DISABLE=1` is set; a file with
none gets no sidecar. This is from bsdtar's documented behaviour, not a test on macOS
here. archivey lists the sidecar as a plain file (the ZIP handbook §3 has the Finder and
`ditto` shapes, tested on macOS; §6 has why there is no key).

**An ISO 9660 image opened as TAR lists empty.** Its first 32 KiB are zeros, which reads
as an empty tar, and the first non-zero byte after them is reported as trailing data.

## 4. Threat surface

TAR-specific only. Path traversal, absolute names and link escapes are the shared
extraction checks (§2.4).

- **Header fields size reads.** An extended header's size field is charged to the
  listing budget before the read, and the read is stepped, so a 10 KiB archive cannot
  allocate 6 GiB ([`threat-model.md`](../threat-model.md) O15).
- **Every header is a member to keep.** Headers compress to a few bytes each: 300 000
  empty headers gzip to 1.8 MB. The walk stops at the member that crosses either listing
  cap (§2.2), in every mode, and holds no header behind the member list (O1).
- **A sparse member is a ratio claim.** A few hundred bytes of sparse map can declare a
  logical size of terabytes. Extraction writes the logical bytes, so what stops it is the
  decompression-ratio guard, the same one that stops a gzip bomb (from a pipe, only
  after 256 MiB of output; `max_extracted_bytes` bounds the rest); `ExtractionLimits`
  with `max_ratio=None` removes it.
- **Nothing authenticates data.** Only the header has a checksum, and it is a byte sum
  over 512 bytes, not a digest. A plain tar with altered member data lists and reads
  cleanly. Anything that needs integrity has to come from the compressor or from outside
  the archive.
- **A corrupt header could pass for the end of the archive.** A header after the first
  that does not parse ends the walk, and archivey raises `CorruptionError` for it in
  both access modes (§2.2). What stays a warning is a missing trailer. A caller who
  needs a provably complete listing sets `ARCHIVE_EOF_MARKER_MISSING` to `RAISE`, as
  `DiagnosticPolicy.STRICT` does.
- **Link targets are header text.** A symlink or hardlink target costs no decode to read,
  so resolving links at listing is free here, unlike 7z ([`7z.md`](7z.md) §2.2). It is
  still attacker text and is counted against `max_metadata_bytes`.

## 5. Sharp edges

*Where it lives*: **format**, inherent and no implementation fixes it · **archivey**,
ours.

| What you see | Where it lives | More |
| --- | --- | --- |
| `member_count` is `None`, even after listing | **format** | No index (§1). `len(reader.members())` after the walk is the count |
| Listing a `.tar.gz` takes as long as extracting it | **format** | Headers are spread through the compressed stream, so finding them decodes everything (§1). The decode is held to `decoder_limits.max_ratio` (`DecodeRatioGuard`, ruling in [DR-9](../design-rules.md)), so a tiny bomb is refused within a few MiB instead of listing for minutes |
| Reading members of a `.tar.gz` by name is slow, and reports `STREAM_REWIND_REDECOMPRESSES` | **format** / **archivey** | Not for the small files of an archive of up to 8 MiB, which are kept decoded (§2.3). Otherwise each backward seek decodes from the nearest resume point: with random access, about 1 MiB before the member for gzip (more past about 800 MiB of output, where the snapshots are thinned to fit `MAX_SNAPSHOT_BYTES`; rapidgzip's own index when `AUTO` engages it), the block before the member for multi-block xz, the start for plain bzip2 and single-block xz. `stream_members()` decodes once. `[seekable]` adds resume points for bzip2 |
| A tar with no trailer warns `ARCHIVE_EOF_MARKER_MISSING` and still lists | **format** | Complete-without-trailer and truncated-at-a-boundary are the same bytes. Set the code to `RAISE` when completeness matters |
| Two tars joined with `cat` list as one archive's members plus `ARCHIVE_TRAILING_DATA` | **format** / **archivey** | The first trailer ends the walk. archivey does not read past it the way `tar -i` does (§6) |
| A byte more than 1 MiB past the trailer goes unreported | **archivey** | The trailing-data scan is an effort bound, not a guarantee (§2.2). On a compressed tar that also leaves the stream checksum unchecked, reported as `DIGEST_UNVERIFIABLE` |
| A `.tar` of nothing but zeros opens as an empty archive | **format** | That is what an empty tar is ([ADR 0015](../decisions/0015-zero-filled-files-are-valid-empty-tars.md)). `detect_format()` still refuses it |
| A hardlink placed before the only member it names does not extract | **format** | A hardlink refers to an earlier member, as tarfile and `tar(1)` read it; `LinkTargetNotFoundError` in both modes (§2.3) |
| Extracting a sparse file refuses with a ratio error, or fills the disk with zeros | **archivey** | Holes are written as zeros and counted as output (§2.4). Measured: a 10 MiB sparse file with one byte of data is a 10 240-byte tar, and `extract_all()` refuses it at 1024:1. By design (§6); raise `max_ratio` for an archive known to hold sparse files |
| GNU tar extracts a sparse file and archivey refuses it with `UnsupportedFeatureError` | **archivey** | The sparse map is out of order or overlapping. Serving its chunks in logical order would buffer up to the member's logical size in a streaming pass, so archivey refuses the map (§2.3). Only crafted archives are known to hold one. By design (§6); there is no plan to support it, and it is revisited if a real archive appears |
| A PAX 1.0 sparse member with no `GNU.sparse.realsize` lists smaller than in `tar -tvf` | **archivey** | archivey lists the greatest chunk end, which is what GNU tar 1.35 extracts; GNU tar and `tarfile` list the stored size (header or PAX `size`), map blocks included. A chunk past the stored size fails in archivey and GNU tar; `tarfile` lists the stored size and serves that many bytes (§2.2) |
| A plain member after a global PAX header carrying `GNU.sparse.realsize` or `GNU.sparse.size` lists its stored bytes; GNU tar 1.35 and `tarfile` list it at the global size | **archivey** | Only a member's own `x` records choose its sparse encoding, so a global sparse size makes no member sparse. For `[g: GNU.sparse.realsize=20][a: 3 bytes "abc"]` GNU tar and `tarfile` list `a` as 20 bytes, `abc` padded with NULs; archivey lists the 3 stored bytes. A global `GNU.sparse.major` is ignored by all three |
| A directory lists with a `size` and `MEMBER_DATA_IGNORED` | **format** / **archivey** | An old-style (NUL, `0` or `7`) `d/` header declared data blocks (§2.2), or a `DIRTYPE` header came with a PAX `size`, which GNU tar 1.35 skips. GNU tar creates the directory and drops them without a word, as 7-Zip does for NUL and `0`; archivey does the same and says so. `read()` on the directory, and the stream `stream_members()` yields for it, deliver the bytes |
| A member lists as a `FILE` with `MEMBER_TYPE_UNKNOWN` | **format** | Its typeflag is one archivey does not know, and the header declares data (§2.2). GNU tar extracts it as a regular file with a warning; archivey lists, reads and extracts it the same way. With no data it is `OTHER` and is not extracted, where GNU tar writes an empty file |
| A symlink or hardlink lists with `MEMBER_DATA_IGNORED`, and GNU tar lists fewer members after it | **format** / **archivey** | The link header declared data blocks. GNU tar and `tarfile` read the next header right after a link, so a zero block there ends their listing; archivey skips the declared blocks and lists on (§2.2, §6). A PAX `size` on a link is skipped by GNU tar too, and by archivey whatever follows it |
| GNU tar extracts a device or FIFO whose PAX header carries a `size`, and archivey refuses it with `CorruptionError` | **archivey** | GNU tar 1.35 skips the bytes a PAX `size` declares after such a header and extracts the entry. archivey refuses any size on a device or FIFO header (§6). Only a crafted archive has the shape |
| A member's data changed and nothing noticed | **format** | No data checksum in a plain tar (§4) |
| A streaming pass over millions of members uses memory in proportion | **archivey** | The pass keeps one list of members for `members_report()`; the walker keeps nothing behind it (§2.2) |
| `fallback_encoding` has no effect on some names | **archivey** | PAX names are UTF-8 by definition, and a ustar or GNU name whose bytes are valid UTF-8 is read as UTF-8 too; `fallback_encoding` decodes only bytes that are not valid UTF-8 (§2.2) |
| `fallback_encoding` is accepted and changes nothing at all (`utf-16`, `idna`) | **archivey** | Where the codec cannot decode a field's stored bytes, the field decodes as with no `fallback_encoding`, with no diagnostic, as ZIP and ISO do; a codec that cannot read ASCII as ASCII fails on most names (§2.2) |
| A tar that GNU tar lists to the end stops listing at an old GNU sparse header, with `CorruptionError` | **archivey** | The header's real size is negative or past 2**63 - 1. GNU tar 1.35 reports it ("out of off_t range"), lists the member with size 0 and reads on; archivey refuses the header, as for an old GNU sparse map slot it cannot read (§6) |
| A member GNU tar dates 1970-01-01 lists with no `modified` | **archivey** | Its header `mtime` field holds only NULs or blanks, so it records no time; GNU tar 1.35 and `tarfile` read it as 0 (§2.2, §6). A PAX `mtime` record, when there is one, still gives the time |

## 6. Decisions

| Choice | Why | Rejected |
| --- | --- | --- |
| Parse headers with archivey's own walker (`tar/parser.py`) | `tarfile` does not say why a walk stopped, overwrites a sparse member's stored size with its logical size, decides on directories before it knows the final name with a check that differs between Python patch releases; about a third of the backend worked around it. The walker reports why it stopped, keeps exact sizes and name bytes, and lists the same on every Python version ([ADR 0021](../decisions/0021-native-tar-reader.md), [design][native-tar-reader/design.md]) | Keeping `tarfile` behind overrides of its private methods and copies of its function bodies |
| Detect a tar with no magic by its first header's checksum, on any source (davi chose it 2026-10-28, thread "Compare with Apache Commons Compress") | 6 of Apache Commons Compress's 86 `.tar` test files have no `ustar`, two of them from users' bug reports; `tarfile.is_tarfile`, Commons Compress and GNU tar all accept them. The check is arithmetic over the window, and a scan of 200 333 local files found no block outside a real tar that passes it | Extension-only, which refused these tars from a pipe and opened them gzipped as bare `GZ`; running the check only for a `.tar` name, as the content probes run, which would leave nameless sources where they were |
| Read a compressed tar through archivey's own codec stream | One codec layer for every format: the same seek points, accelerators, ratio guard, diagnostics and error translation as a bare `.gz` | A decompression path of the TAR backend's own |
| Follow a header that fails its checksum by its size, when it has the `ustar` magic and the block its size points at confirms it: an intact header with the magic, or the trailer with only zeros to the end of the archive (maintainer, 2026-11-07, "for consistency with the rar behavior"; `salvage-step-2-tar`). The member is listed with `MEMBER_HEADER_DAMAGED` on each read and the pass ends in `CorruptionError`. Up to 8 in a row; a forward-only walk (a pipe, or a file opened with `streaming=True`) looks ahead at most 4 MiB, the RAR pipe's span (2026-11-21) | A flipped name byte lost every later member. The magic on the damaged header keeps member data out: a data block where a header was expected also fails its checksum, and its NUL numeric fields parse as zeros. So a v7 archive is never followed. Any failure inside the damaged chain stops the walk at its first damaged header with today's reason | GNU tar's block scan for the next header that passes ("Skipping to next header"), which does not list the damaged member: a deliberate DR-6 departure. The scan is salvage mode's (`ArchiveyConfig(salvage=SalvageLimits())`, `salvage-mode` design decision 6): it starts where this walk stops, checks the checksum and the `ustar` magic, or, on a block with no magic, that it is a plausible v7 header, and lists each member it finds flagged with `MEMBER_FOUND_BY_SCAN` |
| Classify the end by the walker's `TarEnd`, then by the block after the stop | The walker knows why it stopped at the block it stopped on. That is the same answer in both access modes and needs no backward seek, which on a compressed tar would mean decoding again | Computing the next header's offset from `offset_data + size`, which is wrong for sparse members; treating every early end as a warning |
| A rejected header is `CorruptionError` whatever the policy; a missing trailer is a warning | A complete tar never stops on a rejected header, so that one is certain. A missing trailer is ambiguous by construction | One disposition for both, which is either too loud for ordinary trailer-less tars or silent about corruption |
| A zero block followed by a non-null one is a warning, not corruption (maintainer ruling, 2026-10-06) | The zero block ends the members, so the listing is whole and only the marker is damaged. GNU tar and 7-Zip list such an archive with a warning and exit 0; a damaged RAR end-of-archive block is handled the same way. `STRICT` refuses it | `CorruptionError`, as before the ruling, which in random access threw away a whole listing |
| A zero-filled file is a valid empty tar | It is byte-identical to one, at every block-aligned length ([ADR 0015](../decisions/0015-zero-filled-files-are-valid-empty-tars.md)) | Refusing zero-member tars; a length rule |
| Report trailing data, do not read past it | Two archives in one file is a fact worth reporting, and listing both would present members from an archive the caller did not name | `ignore_zeros=True`, which is how `tar -i` reads concatenated archives |
| Past trailing data, claim nothing about the compressed stream's checksum | The scan cannot tell where the listed members' compressed stream ends. In `cat a.tar.gz b.tar.gz` the trailing bytes are a second gzip member: the first member's CRC-32 was already checked, and the second's covers no listed member. So the first non-zero byte ends the scan, and `ARCHIVE_TRAILING_DATA` is the whole report. Junk inside the same gzip member as the members can therefore leave its CRC-32 unchecked with no `DIGEST_UNVERIFIABLE`. Reopen with a codec signal for where each compressed member ends, which every decoder (gzip with and without the accelerators, zstd and lz4 frames, lzip, bzip2 and xz streams) would have to give | Reading on to the bound to reach the checksum (tried in PR 851, round 1): it reported a false `trailing_scan_limit` on a valid concatenated `.tar.gz`, raised for damage in the second archive while listing the first, and made random access rewind across up to 1 MiB |
| A tail that fails to decode is reported as "whether the checksum passed cannot be told", not "never reached" | The scan cannot tell whether the bytes that failed are in the members' own compressed stream or in a further member after it (`cat a.tar.gz b.gz` with `b.gz` damaged), whose predecessor's checksum was already checked; the row above gives the reason. A further member's bytes before its failure come back whatever its size (on a seekable source the stream decodes again to the failing byte), so that case gives `ARCHIVE_TRAILING_DATA`; a failure with no output past the marker gives `DIGEST_UNVERIFIABLE` | "Never reached", which is false for the concatenated case (PR 851, round 2). Reading in smaller pieces to catch the further member's first bytes: a small read still feeds the codec its default compressed chunk, so the output lost with a failing feed does not shrink |
| A compressed stream cut or undecodable after the trailer is `DIGEST_UNVERIFIABLE` (davi, 2026-10-16, project thread) | Every member was read whole, so the listing stands either way. For a cut stream the checksum over them was never reached; for a tail that does not decode, whether it passed cannot be told, for the reason the row above gives. Both are what `DIGEST_UNVERIFIABLE` reports; bzip2 and xz already said so, and a plain `.gz` cut the same way raises `TruncatedError` on read. `STRICT` refuses these archives | Ending the scan quietly, the rule from 2026-09-23 to 2026-10-16: it was chosen so a footer-cut archive would still list, before `DIGEST_UNVERIFIABLE` existed on this path, and left `.tar.gz` silent where `.tar.bz2` and `.tar.xz` reported |
| Bound the trailing-data scan at 1 MiB, as a constant | On a compressed tar the tail must be decoded to be read. A constant can become a config field later; a field cannot become a constant | Scanning to EOF; a `ListingLimits` field whose `None` would mean "unbounded", the reverse of every other field there |
| Count a sparse member's holes as output (maintainer ruling, 2026-09-25) | Extraction writes them as zeros, so they cost the disk what any decompressed byte costs, and the ratio guard is what protects the disk. Revisit if extraction ever preserves holes, as `tar -x` does, since the disk would then hold only the data | Counting only the data blocks, which would let a few hundred bytes of sparse map fill the disk |
| Refuse an out-of-order or overlapping sparse map with `UnsupportedFeatureError` (maintainer decision, 2026-10-10) | GNU tar 1.35 reads such a map, so it is valid data that archivey does not serve, and DR-4 types that as unsupported. To serve it, the sparse stream would place chunks out of order, and the streaming path would buffer up to the member's logical size (DR-9). No real writer is known to produce such a map; only crafted archives hold one. Reopen if a real producer writes such maps | Reading the map as GNU tar does, which needs that placement and buffering. `CorruptionError`, as the first version of the check raised, dropped because DR-4 types a layout the reference tool reads as unsupported |
| Refuse a sparse map whose chunks name 1 to 511 bytes fewer than the member stores (maintainer decision, 2026-10-10) | Bytes inside a member that nothing names are damage (DR-3), and every writer checked (GNU tar 1.26 to 1.35 in all five forms, bsdtar 3.7.2) writes the exact sum. Revisit if a writer is found that leaves such slack | Reading the slack silently, as GNU tar does (DR-6) |
| Hold only a sparse member's read to the ratio; count every other member at its size (thread "Plan the 0.3.0 release", 2026-11-01, davi: "tar is either compressed or not as a whole") | A member's data is a slice of the archive stream: it cannot pass 1:1, and a compressed tar's stream is already held to the archive-wide ratio by `DecodeRatioGuard`. The per-member guard cost about 20 µs a member for nothing (`tar_read_all` 1.24x 0.2.1's time). A sparse member's holes are not stored, so it keeps the guard, and the total it is judged by counts the other members at their recorded size when their stream is handed out, which can only refuse sooner | A guard on every member, as #1143 shipped; dropping the other members from the total, which would let a sparse member pass with up to one archive-wide limit's worth of output uncounted |
| A backslash is part of the name | TAR is a POSIX format, and `a\b` is a legal filename there. Extraction under `STRICT` refuses it, since Windows reads it as `a/b` and POSIX as one file (maintainer ruling 2026-10-31, ADR 0013 amendment; the tar-minefield corpus rejects it, case N13). `STANDARD` writes it as `a/b`, the tree Windows would create, and both rewrite a link target the same way so a link to that member follows it; the result is the same on every OS | Treating it as a separator in `name` the way the ZIP and 7z backends do |
| A `DIRTYPE` header with a non-zero size lists when the next header parses, reported with `MEMBER_HEADER_AMBIGUOUS` (`size_on_no_data`; maintainer ruling 2026-10-30, reversing the silent listing of PR 763); when the walk ends on a zero block inside the declared span it is listed with a `size` of 0 and reported with `MEMBER_DATA_IGNORED`, and a block that is neither a header nor zero where the data would begin is `CorruptionError` naming the directory. All of this is about the header's own size field: a PAX `size` frames a data area (§2.2) | A directory has no data area, and GNU tar, bsdtar and 7-Zip all read the next header straight after the header, listing an archive whose size field is set but whose blocks are absent (a writer carrying `st_size`). The walker does the same (`NO_DATA_TYPES`), so archivey lists it too, with a `size` of 0. When the declared blocks are present they are read as the next header by every reader: non-zero ones do not parse, zero ones read as the end-of-archive marker (a lone block, or a complete marker when the span is two blocks or more), and GNU tar drops the later members either way ("Skipping to next header", "A lone zero block", or no word at all). A zero block inside the declared span has two readings nobody can tell apart: a zero span hiding the members behind it, or blocks never written before the trailer and whatever follows it (junk, or a concatenated archive, which GNU tar lists past with exit 0). So `_report_directory_span` says what the header declares and what the walk saw, with the weight DR-3 gives a directory's declared data in every format (a warning; `STRICT` refuses), and the marker and trailing-data checks report the trailer as after a file. A walk that stops at or past the span's end (an extended-header chain filled it) read everything the size could hide, so nothing is reported. The device row below refuses at the header instead | Refusing at the header like a device: it would call an archive the reference tools read whole damaged (DR-1, DR-6). Refusing when a member header sits right after the declared span (rounds 3 and 4 of PR 763's review): the same bytes are a concatenated archive after a directory whose blocks were never written, which GNU tar lists and archivey warns about after a file, and no condition on unreadable bytes can hold both readings; a report needs no inference about them |
| A symlink or hardlink header with a non-zero size: when the block right after it parses as a member header, nothing is skipped and the link is reported with `MEMBER_HEADER_AMBIGUOUS` (`size_on_no_data`; maintainer ruling 2026-10-30, reversing "nothing reported"); otherwise the declared blocks are skipped and `MEMBER_DATA_IGNORED` reports the link; when the declared blocks are all zeros (as many as the archive holds) and no member header follows them, the walk ends on their first block, the trailer checks run from it and the link is reported; other cut-short blocks are `TruncatedError` after the link is listed. All of this is about the header's own size field: a PAX `size` frames the blocks whatever follows, with no all-zero exception (§2.2) | Maintainer ruling (2026-10-17, "skip and report"): a link has no data area, and GNU tar 1.35 and `tarfile` read the next header right after it, so declared zero blocks read as the end-of-archive marker and every later member disappears with only `ARCHIVE_TRAILING_DATA` (GNU tar exits 0); declared non-zero blocks are "Skipping to next header" (exit 2), and 7-Zip skips a symlink's blocks but not a hard link's. POSIX pax lets a hard link carry data. A member header right after the link header is the `DIRTYPE` clean case of PR 763: a writer carried `st_size` and wrote no blocks, which GNU tar, `tarfile` and bsdtar list whole, and skipping by the size there would hide real members, as 7-Zip hides one behind a symlink. That disagreement is why the shape is reported since 2026-10-30: no real writer was found to write it (none of tar-minefield's 82,586 scanned tarballs), so a caller checking an archive for another tool is told. The block after the header is read once at the link header and kept for the next step, so a forward-only walk needs no read-back. The all-zero span case keeps a last link whose size was never backed by blocks from turning a whole archive into a truncated one, or an intact trailer into `ARCHIVE_EOF_MARKER_MISSING` (round 1 of PR 874's review: a link declaring 600 bytes before a 1024-byte trailer had both trailer blocks skipped as its data). The span is read once at the link, to its end and no further, in both access modes, and the bytes the walk read past are replayed from memory rather than seeked back to (round 2: on a `.tar.gz` a seek back decodes the stream again and reports `STREAM_REWIND_REDECOMPRESSES`). The decision waits until the next header is read, as `_verify_tar_eof` decides a `DIRTYPE` zero span at the end of the walk; scanning to the end of the archive at each link would read a crafted all-zero archive once per link. A new code, `MEMBER_DATA_IGNORED`, mirrors `MEMBER_DATA_IGNORED` (in `ARCHIVE_INTEGRITY_CODES`, attached to the member); the bytes stay unreachable, since `open()` on a link reads its target | Reading the next header right after the link, as GNU tar does: zero data hides every later member. Skipping by the size always, as 7-Zip does for a symlink: a size with no blocks behind it hides the next member. Widening `MEMBER_DATA_IGNORED` to links: its name and `DirectoryDataContext` say directory |
| A device, FIFO or socket header with a non-zero size, its own or a PAX one, is `CorruptionError` at the header | The typeflag is the structure, so the entry has no data. The reader refuses the header. Ignoring the size and reading the next header right after this one, as GNU tar and libarchive do, would parse non-zero declared bytes as a header, and an all-zero payload would look like the end-of-archive marker and drop every later member without a word. Refusing makes both shapes the same damage. A PAX `size` is refused too, although GNU tar 1.35 skips the bytes it declares and extracts the entry (measured 2026-10-30): only a crafted archive puts one there, and one rule for the typeflag keeps the reader simple (DR-5a) | Reporting the size and resyncing at the next header, as GNU tar does ("Skipping to next header", exit 2) and as DR-1 would prefer. Not done for a crafted-only shape |
| An unknown typeflag that declares data is a `FILE` of that size; one with no data stays `OTHER`; both report `MEMBER_TYPE_UNKNOWN` (davi, 2026-10-17, project thread decision card; the diagnostic at his request the same day) | GNU tar 1.35 extracts such a member as a regular file, 7-Zip 23.01 lists and extracts it as a file (both measured on `9` and `z`) and `tarfile` keeps its size; listed as `OTHER` with no size, its bytes were unreachable, since `open()` refuses an `OTHER` member. The data area is the structure (DR-25). The type byte stays in `extra["tar.type"]`, and the report says what was not understood, as GNU tar's warning does. Advisory: `STRICT` would refuse an archive GNU tar extracts. `V` and `M` are known GNU types; the next row covers them | `OTHER` with the data skipped, as the native reader shipped (its design's "unknown typeflags stay `OTHER`", superseded by this row); an empty `FILE` for a sized-0 header, as GNU tar writes, which would make an empty file of an entry nothing says is one |
| A `V` (volume header) or `M` (multi-volume continuation) header stays `OTHER` with a `size` of 0; data its size declares is skipped by size and not reported | The typeflag says what the data is, so the data does not decide the type as it does for an unknown typeflag (DR-25). GNU tar knows both and extracts neither. A `V` names the volume; GNU tar writes it with size 0 and skips data declared on one without a word. An `M` holds the tail of a file whose start is in an earlier volume; GNU tar refuses to extract it ("Cannot extract -- file is continued from another volume", exit 2). A volume opened alone is read alone, so an `M` listed as a `FILE` would deliver a fragment as a whole file, a wrong answer (DR-1). No writer is known to put data on a `V`; an `M` with data is the tail of a real file, and its bytes go unreported (measured 2026-10-17: GNU tar 1.35 and 7-Zip 23.01 on a 5-byte `V` and `M`) | Listing them as `FILE`, as 7-Zip 23.01 does (it extracts both): an `M` file would be a fragment. Reporting the declared bytes, as DR-3 reports a directory's data, needs a maintainer ruling and is not done here. Reopen if the maintainer rules that their bytes are reported |
| Read a GNU `tar -M` set given as volumes (a list, or `x.tar.partN` names) as one archive: drop each later volume's `V` label and `M` continuation header, and check each join during the walk (`tar/multivolume.py` `StitchedTar`; maintainer request, 2026-12-18) | Dropped, they leave the archive GNU tar wrote, so the TAR reader reads it with no change. Each `M` header becomes a join: where its volume starts in the joined archive, its `offset` and its `size`. The reader's `_step` checks every member it walks against the joins inside it: in its data, `offset + size` is the member's size and `size` the bytes left from the join (for a sparse `S` member the offset counts logical bytes, the size stored bytes, so both still hold); among its headers (an `L` record cut by the boundary, a header that is the last block of a volume) the offset is 0. Strictly inside a member with data the `M` name must also equal the member's name cut to 100 bytes, as GNU tar checks ("is not continued on this volume"): offset 0 alone cannot tell `header-last` from a boundary volume after a gap (`same-size`, `cut-chain`, review round 3). At a member boundary the name is not checked (the `M` names the next member with data, after a directory or link), but the offset must be 0: a missing volume that ended inside a member whose data holds a TAR header at the cut, such as a TAR inside the TAR, would otherwise list the inner files as the outer archive's (`nested`, review round 4; GNU tar 1.35 lists them). In a labelled set the offset is not checked there: GNU 1.35 with `-V` sometimes writes a non-zero offset at a boundary and reads the set back (fuzz seed, 2026-12-18), and the labels already number the volumes. A failing join in a set with no `M` header and no label anywhere (a plain TAR cut by `split` under other names, given as a list) raises the generic `UnsupportedFeatureError`, not `TruncatedError`. A volume join among headers that do not parse is a gap. GNU tar writes no `M` until it has started a member with data, which depends on where its record ends: a volume can start with a link's or directory's own header (`links`), inside the long-name record of a link or directory (`link-chain`, `link-chain-data`), with the long-name record of a member with data after a member with none (`dir-long`), or with the end-of-archive marker, whatever follows; from a member-with-data's own header on, it writes one. So a volume with no `M` joins among headers before the header of a member with data (anywhere before the data of a sparse one, whose map sits between), or continues nothing, and one that joins at the header of a member with data, or inside its data, is a gap (review round 5: a TAR inside a plain TAR cut by `split`, with a part missing, would otherwise list the inner files; this still holds where the cut lands on an inner member's own header, not where it lands on an inner `L` record, see below). Until 2026-12-22 a member with data walked anywhere after a volume with no `M` was refused, which refused real sets GNU reads back (a random sample of 224 multi-volume sets: 19 refused before, 2 after, both ones GNU tar 1.35 cannot read back either). Not seen, as GNU tar 1.35 does not see them: a missing volume that both started and ended between members or among the headers before a member's data (its `M`, if any, names a later member), and one that ended inside a member's data where the next volume, with no `M`, opens on bytes that read as the long-name record of a member with data, such as an inner `L` record of a TAR stored inside the TAR (the walk then lists the inner members after the cut as the outer archive's; nothing in the bytes tells it from `dir-long`, `test_a_gap_ending_inside_a_tar_in_the_tar_at_a_long_name_is_not_seen`); `-V` labels ("LABEL Volume N") number the volumes and catch both. Before a sparse member that starts a volume, GNU 1.35 writes the `M` offset as the logical size less the stored size, not 0 (`sparse-boundary`); that offset is accepted at a boundary when offset plus size is the member's size and size its stored size. It writes the same offset when a directory or a link opens the volume and the next member with data is sparse (`sparse-after-dir`), also inside the link's long-name record (`sparse-after-link`); a sparse member that is all hole counts here too, with size 0 (`hole-after-dir`). The walk then keeps that `M` and compares its name, size and offset with the members up to the next one with data (`PendingJoins`; a random sample of 695 sets (`-S -M`), 2026-12-22: 35 that GNU tar reads back were refused before, none after; with a volume left out or two swapped, no set is read that was refused before). GNU tar names a member in one `M` only, so once a volume has announced a member with data, a later volume that opens at that member's own header has no `M` (`sparse-named`, also for a member that is not sparse; `named-in-long-name`, where the `M` stands inside that member's own `L` record), and one that opens among its headers may name the member after it (`sparse-named-next`): `PendingJoins.announced` keeps the `M` headers passed since the last member's data, and only a member named there gets this (1,000 random sets of many directories between members, 2026-12-22: none that GNU tar reads back is refused). Parts named as one cut file (`x.tar.partN`) with no `M` header and no label are read as plain byte slices (the same bytes): a `split` of a plain TAR can start a part anywhere. Measured on about 690 fuzzed GNU tar 1.35 sets (long names on files, links and directories, sparse members, `-V`), each read whole and with volumes dropped or swapped (2026-12-18): every set archivey reads, GNU tar 1.35 reads too. GNU tar 1.35 with `-V` sometimes writes an `M` with offset 0 in the middle of a member (it then refuses its own set, "This volume is out of sequence"); archivey refuses it as well. A first volume that starts with an `M` is missing the ones before. A last volume after which the walk meets no end-of-archive marker is missing the ones after, where GNU tar would ask for the next volume: a cheap tail check at open, and the reader raising `TruncatedError` instead of `ARCHIVE_EOF_MARKER_MISSING` for a stitched set (zero member data can fill the tail). A plain `split` cut never starts a volume with a checksummed `M` header, so byte slices are not mistaken for volumes. A second volume with no `M` header joins only if the first ends without a whole end-of-archive marker; zero blocks ending the first may be a member's data instead (a zero-filled file ending on the volume boundary, as GNU 1.35 writes it; Codex review, 2026-12-20), so its headers tell: open reads at most 16 of them, and past them the set is stitched with that end unsure and the reader's walk refuses the list (`StitchedTar.check_end`) if it meets a whole marker inside the first volume. So two whole TARs in a list are refused at open when the first has fewer than 16 members, otherwise when the members are listed, after `extract_all` has written the first one's files | Checking each `M` at open against the header its offset points back to (the first version): it refused complete sets with long names, dataless members and sparse members, and missed a gap before an offset-0 volume. Teaching the walker to read an `M` header in the middle of member data: every TAR read would pay for a case only volume sets have. Reading GNU tar's POSIX-format sets (`g` headers with `GNU.volume.*` records): refused with `UnsupportedFeatureError` until a real one is seen. Walking every first-volume header at open to tell zero data from an end marker: work at open in proportion to the archive (DR-15b; Codex review) |
| AppleDouble sidecars (`._name`, `__MACOSX/`) stay ordinary members with no marking key (davi, 2026-10-16, project thread) | Marked by name alone, a key adds nothing over the name filter in `docs/formats.md` and also marks a real file named `._x` | `extra["macos.resource_of"]` set from the name (#839, closed). Reopen with a mark that checks the AppleDouble magic (`00 05 16 07`) in the data, if someone needs it |
| Walk one header per pull | Each member is registered, and counted against the caps, before the next header is parsed, so the caps bound what the walker parses, not only what archivey keeps | Batches of headers per lock hold, which come back only if the listing benchmark needs them |
| An old GNU sparse real size that is negative or past 2**63 - 1 refuses the header and stops the walk | The real size is the member's listed size, and there is no honest one to list. The walk already stops on an old GNU sparse map slot it cannot read, so every old GNU sparse number is treated alike. The shape is crafted (no writer stores such a value), and DR-5a allows the stricter rule for it. Read as it stands, a negative size with an empty map lists as an empty file with no error | Listing the member with size 0 and reading on, as GNU tar 1.35 does, which serves a size the archive does not hold. Listing it with no size and a diagnostic, which would be the same change for every number field whose damage ends the walk |
| A header `mtime` field of only NULs and blanks lists no `modified`, with no report (maintainer ruling 2026-10-30, thread "Compare our TAR reader with tar-codec") | The field records no time, and 1970 would be a guess presented as a fact (DR-1). Nothing else in the header is wrong, so there is nothing to report | Read it as 0, as GNU tar 1.35 and `tarfile` both do for all NULs (measured 2026-10-30; GNU tar reports an all-blank field and lists -1) |

## 7. Open questions

- **Whether to salvage past a rejected header.** The walker validates each header at its
  offset, so a listing could resync past a bad one, as GNU tar does ("Skipping to next
  header"), instead of raising `CorruptionError` after the members before it. It would
  not settle the missing-trailer ambiguity, which is in the bytes. Answered: the
  default still raises, and `ArchiveyConfig(salvage=SalvageLimits())` does this search
  ([salvage design](../investigations/salvage-design.md) §11, step 3).

## 8. Verify

```bash
./scripts/test.sh tests/test_tar.py tests/test_listing_limits.py \
    tests/test_review_simplicity_consistency.py tests/test_extraction.py \
    tests/test_detection.py tests/test_concurrent_multithread.py
```

| Claim |
| --- |
| A member seek past its end returns the target, as in every other format |
| A sized read of a cut compressed member gives its whole readable prefix before `TruncatedError`, in any chunk size, streaming or random access |
| A `read()` with no size on a cut member raises and returns nothing, plain or compressed, in every mode |
| After a listing of a small compressed tar, a read of a small file asks the source nothing, and gives what the ordinary stream gives; the kept bytes are charged to `max_seek_bytes` and given back (`tests/test_small_members_whole.py`) |
| A plain tar member cut by the end of the archive raises `TruncatedError` through `read` and `open`, with no listing first, on a file and on a seekable source with no cheap size |
| Cost matrix, plain and compressed |
| No member count and no report peek before a pass |
| Random access needs a seekable source; streaming works on a pipe, plain and compressed |
| Metadata mapping, PAX `mtime`, PAX `atime` and `ctime`, libarchive birth time |
| `raw_name` for PAX and ustar names under a non-UTF-8 `encoding` |
| ustar and GNU names, link targets, `uname` and `gname` are UTF-8 by default, not the locale's codec; `fallback_encoding` decodes only bytes that are not valid UTF-8; a PAX record that is not UTF-8 falls back to that same codec |
| Out-of-range `mtime` degrades |
| A bad PAX `mtime`, `atime`, `ctime` or `LIBARCHIVE.creationtime` is `None` and reported, each once; a PAX `mtime` of `0` stays the epoch |
| An all-NUL or all-blank header `mtime` is `None` with no report, an octal zero the epoch, and a PAX `mtime` fills an all-NUL field |
| Old GNU and PAX 0.0, 0.1 and 1.0 sparse members list as sparse and read back logically |
| A sparse member cut in its stored data, inside a chunk or at a chunk's first byte, delivers its prefix, then raises `TruncatedError`, in every encoding and both modes |
| A PAX size past `int()`'s digit limit is `CorruptionError`, not `ValueError`; such a `uid` or `gid` is ignored |
| A PAX member with a major of 1 or more is 1.0 whatever 0.x records it carries |
| A size field past what the filesystem can seek to is `TruncatedError` naming the offset, from a path, a `BytesIO` and a stream that refuses the seek as ext4 does; another errno propagates |
| End classification: good, minimal and padded trailers stay silent |
| Missing trailer warns, and raises under `RAISE` |
| Rejected header, mid-archive and last block, plain, gzip and sparse |
| A zero block then a damaged block lists and reads every member, warns, extracts everything, and raises under `STRICT`, in both modes |
| After a damaged second block the trailing scan still runs: a bad gzip CRC raises and junk is trailing data |
| A rejected header raises in both modes whatever follows it: members, nothing, a zero block; a negative PAX or base-256 size; a malformed PAX header as the last thing in the file |
| A device or FIFO header declaring data is `CorruptionError` at the header, in both modes, and a sized header over a null payload no longer ends the listing early |
| Rejected header wins over `IGNORE` and `RAISE` |
| `extract_all` writes the salvageable members, then raises, in both modes |
| `extract_all` on `.tar.gz`/`.bz2`/`.xz` decodes once; limits still bind |
| Truncation inside member data raises during iteration |
| Trailing data reported, bounded, no error on an undecodable tail; zeros pass |
| Zero-filled files are empty tars; detection refuses them, and a compressed one is a TAR by its name alone |
| A PAX header's size does not drive an allocation (O15); a chain of extended headers draws on one budget, charged before each read |
| The parser reads each header encoding and refuses each damaged one; the walk ends cleanly on an extended header before the end marker and with `TruncatedError` on one at the end of the stream |
| On well-formed archives written by `tarfile` and GNU tar, the walker lists the same members and bytes as `tarfile`. Where it follows GNU tar on purpose (no `prefix` outside the ustar magic, a GNU dumpdir as a directory, a PAX `uid` that is not a number ignored), the two differ |
| A sparse member serves its logical bytes, holes as zeros, over seekable and forward-only stored streams; each map is checked against exact sizes |
| The listing stops reading headers at `max_members` and `max_metadata_bytes`, and keeps its prefix when the walk fails; a pass keeps no parsed entry or header block, only each member's data span |
| A link header with a size: declared blocks skipped and reported, later members kept, in both modes and on a compressed tar; a member header right after it lists whole with no report; an all-zero span with no member header after it is read as the trailer, with the report (10 and 600 bytes before a 1024-byte trailer included); other cut-short blocks are truncation; extraction makes the link; `STRICT` refuses |
| Links: relative, `..`, absolute, archive-relative hardlinks, duplicate names, cycles |
| Hardlink extraction: one pass, orphans, cross-device, past the link-count limit |
| `\` in a name or link target under `STRICT`/`STANDARD` |
| A hardlink resolves backward only, in both modes |
| `stream_members()` on a random-access compressed tar decodes once |
| Ratio guard: static for a path, live for a piped `.tar.gz`, no live check on a plain tar |
| Concurrent reads through the handle lock |
| Inner-TAR detection over each codec, and its budget |
| Passwords accepted and never consulted |
| A sparse member's extraction and its ratio (holes count, §6) |
| Pre-1970 times, on every platform |

**Building fixtures.** Most TAR tests build their archives with stdlib `tarfile` in
memory, and corrupt them by hand: a header checksum byte, a truncation, a block of junk
where the trailer belongs. Stdlib cannot write sparse members, so the old GNU sparse
fixture is assembled byte by byte (`_tar_sparse_gnu`), the PAX 1.0 one is a `tarfile`
member carrying the `GNU.sparse.*` records and the map as data (`_tar_sparse_pax_1_0`),
and the PAX 0.0 and 0.1 extended headers are written by hand (`_tar_sparse_pax_0_x`),
since 0.0 repeats keys a `pax_headers` dict cannot hold.
GNU `tar` writes the real thing; BSD and Windows `tar` refuse
`--sparse`, which is why no test shells out for it. The sparse-extraction measurement in §5:

```bash
truncate -s 10M f && printf x | dd of=f bs=1 seek=5000000 conv=notrunc
tar cf sparse.tar --sparse f     # 10 240 bytes; add --format=pax for the PAX encoding
python -c "import archivey; archivey.open_archive('sparse.tar').extract_all('out')"
# AlwaysStopResourceLimitError: Archive-wide decompression ratio 1024:1 exceeds limit max_ratio=800:1
```

## 9. References

- POSIX.1-2017, [`pax` utility](https://pubs.opengroup.org/onlinepubs/9699919799/utilities/pax.html):
  §ustar Interchange Format (the 512-byte header, the `ustar` magic, the two zero
  blocks) and §pax Interchange Format (`x` and `g` records, `path`, `linkpath`,
  `mtime`, `atime`, `ctime`, `hdrcharset`)
- GNU tar manual, [Basic Tar Format](https://www.gnu.org/software/tar/manual/html_node/Standard.html)
  (the GNU header, `L`/`K`/`S` typeflags, base-256) and
  [Sparse Formats](https://www.gnu.org/software/tar/manual/html_node/Sparse-Formats.html)
  (old GNU, PAX 0.0, 0.1 and 1.0)
- Python [`tarfile`](https://docs.python.org/3/library/tarfile.html), the fixture writer
  and the differential test's second reader
- Handbook: [`extraction.md`](../topics/extraction.md) ·
  [`member-streams.md`](../topics/member-streams.md)
- Registers: [`threat-model.md`](../threat-model.md) O1, O15 ·
  [ADR 0015](../decisions/0015-zero-filled-files-are-valid-empty-tars.md)
- Code: `internal/backends/tar/parser.py` (header parser and walker) ·
  `internal/backends/tar/reader.py` (members, member streams, the end-of-archive checks)
  · `internal/backends/tar/salvage.py` (salvage's walk past damage)
  · `internal/streams/streamtools/sparse.py` (`SparseStream`) · `internal/detection.py`
  (`_probe_inner_container`) · `internal/streams/codecs/` (the decompressors the walker
  reads) · `internal/extraction.py` (hardlinks) · `internal/bomb_tracker.py` (the
  ratio guard) · `internal/naming.py`
- Handbook: [`7z.md`](7z.md) (link targets as member data, for contrast) ·
  [`zip.md`](zip.md) · [`rar.md`](rar.md) ·
  [`topics/stream-ownership.md`](../topics/stream-ownership.md)
- User-facing: [`docs/formats.md`](../../docs/formats.md#tar-and-compressed-tar) ·
  [`docs/formats.md`](../../docs/formats.md)

[native-tar-reader/design.md]: https://github.com/archivey-dev/archivey/blob/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/openspec/changes/archive/2026-10-10-native-tar-reader/design.md
