# ISO 9660

Current maintainer truth for the ISO backend. An ISO image is not an archive of members;
it is a filesystem laid out in 2048-byte sectors, with one data area and up to three
directory trees pointing into it. Most of what is peculiar here follows from that.
The reader ships in
[`archivey-disk-images`](../../packages/archivey-disk-images/README.md) with SquashFS's,
a package of archivey's own that `[recommended]` installs. Without it archivey still
recognises an image and refuses it with `pip install archivey-disk-images`. The package
parses every tree itself: `archivey_disk_images/iso9660.py` the ISO 9660, Joliet and
Rock Ridge trees (§2.2), `archivey_disk_images/udf.py` the UDF tree (§2.6). Until 0.6.0
the first three went through `pycdlib`, a library written to *author* images, behind
about 1,500 lines of hooks and a second parse of the raw bytes; §6 records why that
ended. Registers keep the status — this page states the behaviour and links the row.

## At a glance

| | |
| --- | --- |
| Read | Yes: the ISO 9660, Rock Ridge and Joliet trees (`iso9660.py`) and the UDF tree (`udf.py`, §2.6), all archivey's own parsers. A UDF-only image (most Blu-ray discs) can be read too |
| Write | **Not shipped**, for any format — no `archivey.create`, no writer module ([writing design](../investigations/archive-writing-design.md)) |
| Source | Seekable only, in both access modes. `start_offset` is refused: nothing precedes an image |
| Listing cost | `INDEXED`. Every tree the image has is parsed inside `open_archive()`; listing after that reads nothing, except the records a Rock Ridge link target that is not UTF-8 is followed through, which were parsed at open too (§2.2) |
| Access cost | `DIRECT` — every file is one extent (or one run of extents) at an absolute sector |
| Stream capability | `SEEKABLE` |
| Dependencies | None beside archivey: the package reads every tree |
| Contract | [Guarantees](#guarantees) below |
| Refuses | Non-seekable sources (`StreamNotSeekableError`) · raw CD sector images (`.bin`) other than Mode 1 / Mode 2 Form 1, by name, before the tree is parsed (the two data layouts are read through `cd_sectors.cooked_source`) · damaged directory records and descriptors (`CorruptionError`, §4) · a multi-extent file, or a UDF file, whose extents overlap each other (`CorruptionError`) · a UDF tree in a sparable or virtual partition, when the image has no ISO 9660 tree to list instead (`UnsupportedFeatureError`) · reading a zisofs2 member · reading a file stored interleaved, in units with gaps between them (`UnsupportedFeatureError`, §2.3) · writing |
| Accepts and ignores | `password=` (`PASSWORD_ARGUMENT_UNUSED`) |
| `fallback_encoding` | Applied to a Rock Ridge or plain name, or a Rock Ridge link target, whose bytes are not valid UTF-8; without it, such a Rock Ridge name takes its Joliet name when the two line up (§2.2) |

**Three things a reader might expect and will not find.** There is no integrity check
anywhere in the format, so a damaged image reads damaged bytes without an error. A
*truncated* one is caught only where the data runs out: sizes list as declared, and a file
cut by the end of the image reads what is there, then raises `TruncatedError` (§4); a cut
that reaches the descriptors, path tables or directories fails the open with
`TruncatedError` (§2.3). And the namespace archivey picks decides which *files* exist,
not only how they are named, because the trees are independent (§1): a Windows install
image keeps only a README in its ISO 9660 tree, and its real files in UDF.

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The contract is these rows, and the numbered rules they link to by name: [Raw
sector rules](#raw-sector-rules), [Cue sheet rules](#cue-sheet-rules), [Namespace
rules](#namespace-rules), [Parsing rules](#parsing-rules), [Listing limit
rules](#listing-limit-rules), [Record rules](#record-rules), [Name rules](#name-rules),
[System Use rules](#system-use-rules), [zisofs rules](#zisofs-rules), [Image end
rules](#image-end-rules), [Cut image rules](#cut-image-rules) and [UDF bound
rules](#udf-bound-rules). Rows also promised in `docs/formats.md` ("ISO 9660") change
only together with it. Anything else on this page describes how the reader behaves today
and may change. Behaviour every reader shares (duplicate names, the listing limits, how
extraction writes a lone surrogate, concurrent member streams) is not repeated here.

**Opening an image**

| Guarantee | Why |
| --- | --- |
| The source must be able to seek. Any other is refused at open, and archivey does not copy it to make it so | The descriptors and records sit at absolute offsets. A silent copy of a disc image could fill a disk |
| Listing costs `INDEXED` and reading a member `DIRECT` | Every directory tree is read at open, and each file is at a known place. A caller plans its reads by the cost |
| ISO 9660, Joliet, Rock Ridge and UDF need only the package `archivey-disk-images` | It is one install, in `[recommended]`, and brings no library of anyone else's |
| A raw CD sector image (the `.bin` of a `.bin`/`.cue` pair) reads as the ISO it holds, and lists the newest session of the disc ([Raw sector rules](#raw-sector-rules)) | It is how CDs are dumped, and the drive that mounts the disc shows that session |
| A `.cue` sheet reads as the disc it describes, and so does a `.bin` opened by its path when a sheet with the same stem beside it lists it ([Cue sheet rules](#cue-sheet-rules)) | The sheet holds what the `.bin` lost: which tracks are data and where the sessions start |

**Members**

| Guarantee | Why |
| --- | --- |
| One directory tree is listed: Rock Ridge, else UDF, else Joliet, else plain ISO 9660. `extra["iso.namespace"]` names it ([Namespace rules](#namespace-rules)) | Rock Ridge has the most metadata, then UDF. The trees can hold different files, so the caller must know which one it sees |
| Each directory record is one member. A name that holds `/`, or that another record has too, costs no other member ([Record rules](#record-rules)) | A lookup by name would lose the files with odd names (DR-2) |
| A stored name reads as UTF-8 when it can, and decoding never raises ([Name rules](#name-rules)) | Rock Ridge names have no declared encoding, and one name must not cost the image |
| The older versions of a file (`;1` beside `;2`) are listed and are not current | Extraction writes the newest, and nothing is missing from the listing |
| A file compressed with zisofs lists its real size and reads as its content ([zisofs rules](#zisofs-rules)) | On Linux the mounted disc shows the content |

**Damaged and cut images**

| Guarantee | Why |
| --- | --- |
| A malformed Rock Ridge entry costs its own record only ([System Use rules](#system-use-rules)) | One odd record would otherwise cost every file (DR-2) |
| A damaged descriptor or directory record is `CorruptionError` at open; an image cut there is `TruncatedError` ([Parsing rules](#parsing-rules), [Cut image rules](#cut-image-rules)) | A caller with a partial download sees the type that every format uses for a cut (DR-4) |
| An image that ends before the size it declares is reported at open as `ARCHIVE_EOF_MARKER_MISSING`, and reads as far as it goes ([Cut image rules](#cut-image-rules)). `STRICT` refuses it, and so does `extract_all(on_problem="discard")` ([Extraction](../topics/extraction.md)) | Without it, a partial download lists as if it were whole (DR-1, DR-3) |
| Non-zero bytes after the end of the image are reported as `ARCHIVE_TRAILING_DATA`. The EFI partition and the backup partition table of a hybrid image are part of it ([Image end rules](#image-end-rules)) | Hidden bytes must not go unnoticed, and a warning on every Linux installer would teach callers to ignore it (DR-3) |
| Non-zero bytes in the padding of a directory block do not fail the open. Each such block is reported as `ARCHIVE_TRAILING_DATA` (`expected_marker="directory_padding"`) with the offset of its first such byte, in every tree | A record whose length byte was damaged to zero is lost there. No member data is damaged, so it is a report and not an error (DR-3) |

**Limits**

| Guarantee | Why |
| --- | --- |
| The listing limits hold while the trees are read at open, over all trees together ([Listing limit rules](#listing-limit-rules)) | Every tree is kept in memory. A limit for each one would let an image cost it three times (DR-9) |
| The directories of one ISO 9660 or Joliet tree may not declare more bytes than the image holds. Past that, `CorruptionError` is raised before the directory that crosses it is read | Directories of an honest image do not overlap, and a crafted one could make the reader read the image once for each directory |
| The chains that UDF lets point anywhere have fixed bounds ([UDF bound rules](#udf-bound-rules)) | Real writers come nowhere near them (DR-9) |

## 1. Shape

Four properties generate most of this page.

```
sector 0-15    system area (32 KiB): zeros, or boot code / a hybrid MBR
sector 16      Primary Volume Descriptor  "\x01CD001"  ── root record ──┐  8.3 names
sector 17+     Supplementary VD (Joliet)  "\x02CD001"  ── root record ──┤  UTF-16BE names
               Boot record (El Torito), terminator                       │
               BEA01, NSR02/NSR03, TEA01 (UDF recognition)               │
sector 256     UDF anchor ─▶ UDF volume descriptors ─▶ file set ─▶ root  │  Unicode names
path tables, directory extents, UDF file entries and directories        │
file data  ◀──── each directory record: extent (sector no.) + 32-bit length
           ◀──── each UDF file entry: allocation descriptors (block + length)
```

A UDF-only image has no `CD001` descriptors: its recognition sequence starts at
sector 16.

**Every file is an extent at an absolute sector, and nothing checks it.** A directory
record names a starting sector and a byte length; the data is those bytes, stored, with
no header, no compression and no checksum. So random access is one seek (`DIRECT`), and
`compressed_size == size` for every file; a source must be seekable, since the tree is
read by jumping to extents; an image cannot start part-way through a file, because every
offset counts from byte 0 (`reject_start_offset`); and there is nothing to verify, so
`member.hashes` is empty and corruption in the data area is invisible. The length is a
32-bit field: a file of 4 GiB or more is stored as several records with one name, each
flagged *multi-extent* but the last, and a reader that stops at the first record reads
4 GiB and stops without an error (§2.3). Nothing stops two records from naming one
extent either — that is how writers store hardlinks — so two members can share bytes.

**One data area, up to three independent directory trees.** The Primary Volume
Descriptor carries a tree of plain ISO 9660 names; Rock Ridge, when present, lives inside
that same tree's records. A Joliet Supplementary Volume Descriptor carries a second tree
with UTF-16BE names. UDF, on DVD, Blu-ray and Windows install images, is a third, with
its own volume structure (ECMA-167) and Unicode names. The trees share file data but not
entries: `genisoimage -hide` drops a file from the first tree and `-hide-joliet` from the
second. So choosing a namespace (§2.2) chooses a file set. Measured on one genisoimage
image built with both flags: the Rock Ridge listing had `nojoliet.txt` and not `nopvd.txt`,
and the Joliet-only build of the same tree had the reverse.

**Directory records form a graph that only a correct writer makes a tree.** A
subdirectory is a record whose extent holds more records, including `.` and `..`. Nothing
in the format prevents a record from pointing back at an ancestor, and ISO 9660 caps depth
at eight levels, so Rock Ridge relocates deeper subtrees into a root-level `rr_moved`
directory and relinks them with `CL`/`PL`/`RE` records. Both show up in a reader: a cyclic
image hangs a naive walk (§4), and a listing that follows the physical tree shows the
relocation scaffolding instead of the tree someone archived (§2.2).

**Everything a POSIX user cares about is an optional extension record.** Plain ISO 9660
names are upper-case d-characters with a `;N` version suffix, and a record holds one
7-byte date. Rock Ridge adds, in the record's System Use area (with a `CE` continuation
when it overflows), the real name (`NM`), mode and owner (`PX`), times (`TF`), symlink
target (`SL`), relocation links, and compression (`ZF`). The name is bytes with no
charset. So metadata fidelity depends on the namespace; a record in a Rock Ridge image may
still lack its entries; and the name encoding is whatever the writer's locale was.

## 2. The pipeline here

Each stage: who does the work, what is ISO-specific rather than general, what is refused.

### 2.1 Identify

Two magics and one extension. `CD001` at offset 32 769 — the PVD's identifier, one byte
into sector 16 — is *far* magic: it ends past the default 4 KiB detection window, so the
detector takes an extended peek on demand. It runs before the content probes, because the
32 KiB in front of it is where a bootable or hybrid image keeps boot code, which is the
kind of data a probe accepts; before that order was fixed, a Brotli probe hit on a
bootable image opened a whole filesystem as one fabricated member. The peek is skipped for
a source known to be shorter than the span, and the far tier has its own byte budget. See
the module docstring of `internal/detection.py`.

The second magic is the 12-byte CD sync pattern at offset 0: a raw sector image (`.bin`).
A `.cue` sheet is claimed by its extension, since it has no magic. The extension of an
image is `.iso`.

A UDF-only image has `BEA01` at 32 769, where an ISO 9660 image has `CD001`: a third far
magic, matched the same way. The reader then checks for `NSR02` or `NSR03` after it, and
parses only the UDF tree when the descriptor set holds no primary volume descriptor. No
magic is validated past the match; there is no SFX scan and no validator,
because an image cannot sit behind a prefix. High Sierra has `CDROM` at 32 777 and is
not detected.

#### Raw sector rules

These rules are part of the guarantee about raw CD sector images: each numbered rule is
a promise.

1. A file that starts with the 12-byte sync pattern (`00 FF×10 00`) is a raw image, and
   `detect_format` gives `ISO`.
2. Mode 1 and Mode 2 Form 1 are read, with sectors of 2352 or 2448 bytes, which the
   second sync shows. Each sector counts for its 2048 bytes of user data. Any other
   layout, one sector alone included, raises `UnsupportedFeatureError`, which names it,
   before a directory is read. A replacement reader is refused every raw image.
3. A sector is checked when it is read: one without the sync or with another mode byte
   raises `CorruptionError`, and a Mode 2 Form 2 one `UnsupportedFeatureError`, for the
   read that reaches it. A sector read ahead and not asked for fails nothing. EDC and
   ECC are not checked.
4. With no sheet, the sessions come from the addresses in the sector headers. Data
   sectors whose address minus their place in the file is the same form a run, and runs
   that differ there by 4 500 sectors (a lead-in) or more are in different sessions. The
   first run of the last session is listed, each run read in its own mode.
5. That holds only when a volume is there: a primary volume descriptor in the first 4096
   sectors, from sector 16 on, whose root directory is at the sector it names and whose
   descriptors are all in data sectors. With no such volume, addresses that go
   backwards, more than 256 runs or no later session, the image is read from its first
   track.
6. Read from its first track, only the data sectors that continue the track count as
   bytes after the image, so the audio of a mixed disc is not reported. When one of them
   starts another volume, `ARCHIVE_UNREAD_SESSION` names that sector, in place of
   `ARCHIVE_TRAILING_DATA`, and the first track stays the listing.

#### Cue sheet rules

These rules are part of the guarantee about `.cue` sheets: each numbered rule is a
promise.

1. The tracks of a sheet are its `FILE`s with their `INDEX 01`, `PREGAP` and
   `REM SESSION` lines. The data modes are `MODE1/2352`, `MODE2/2352` and `MODE1/2048`.
   Files follow each other on the disc, and a later session starts after the gap that
   recorders leave: 11 400 sectors after the first session, 6 900 after the others.
2. The first data track of the last session that has one is listed, with its volume
   descriptors read from that track's start plus 16 sectors. When the root
   directory is not at the sector it names, the first 4096 sectors of the track are
   searched for it, and the session moves there.
3. A read of a sector in no data track raises `CorruptionError`. A track file that ends
   early raises `TruncatedError`, and so does one that is missing.
4. A `FILE` name must be a plain name beside the sheet. A path separator, `..`, an
   absolute name or a drive raises `UnsupportedFeatureError` before any file is opened.
5. A sheet over 64 KiB, one with no data track and one with an unknown track mode raise
   `UnsupportedFeatureError`. A malformed `TRACK`, `INDEX` or time, a track, index
   or session number over 99, a `REM SESSION 0`, a track with no
   `INDEX 01`, a `FILE` with no `TRACK` after it, track numbers that do not increase,
   and more than 99 tracks raise `CorruptionError`. Both come before any file is opened.
6. The files are looked for on local disk only. A sheet with no local path (a file
   object, `fsspec`, `file://` too) raises `UnsupportedFeatureError`, unless it holds
   `CD001` or `BEA01` at offset 32 769 and so is an image. Its data track file, given
   the same way (a file object or `fsspec`), reads as a raw image without a sheet.
7. When a later data track's sector addresses jump by a session gap that the sheet does
   not have, and a volume there passes Raw sector rule 5, `ARCHIVE_UNREAD_SESSION` names
   the address of its descriptor. The listing follows the sheet. With no such volume
   nothing is reported.
8. The search for trailing data covers only the rest of the chosen track.

#### How raw images and sheets are read

`cd_sectors.cooked_source` is a `ReaderSource` that strips each sector and maps read
hints back to raw sectors; the backend wraps the source at open, so the parser sees a
plain image. The hints name the raw sectors that hold a member, and a span over two runs
has none.

The sessions of an image with no sheet come from `cd_sessions.py` (davitf 2026-11-17: a
stream lists what the path with its sheet lists). Each data sector names its address
(BCD minutes, seconds, frames, from 150 sectors before sector 0), and a `.bin` holds the
tracks back to back without the gaps between sessions, so address minus file position is
constant inside a track and jumps by the session gap at a session boundary.
`last_session_source` reads sector 0 and the last 32 sectors first, which is all that an
image of one session costs, and all that a mixed-mode disc (audio to the end) costs.
Otherwise it follows each run by probes at doubling distances and bisection, and reads
only non-data sectors (audio, a Form 2 postgap) in turn, in batches of 64. A pregap kept
in the file puts the volume descriptors 150 sectors later, which is why they are
searched for (`cue_sheet.find_volume`: two sector reads per candidate, so 4 096 crafted
candidates cost about 8 200 sector reads). The result is a `DiscSource` over the `.bin`
itself (`DiscSource.file_range` maps hints). A volume that the headers did not place is
what a `.bin` built by joining two dumps made from `.iso` files holds: the addresses
restart at 0.

A sheet is read through `cue_sheet.disc_source`. The `DiscSource` places every data
track's sectors at its absolute address, and the chosen track is the one a mount picks.
`FILE` lines that name one file, by device and inode, share one handle. Members have no
read hints, since the opened file is the sheet.
A 64 KiB sheet of bare `FILE` lines held about 5 000 files open at once, which is why
such a line is refused. The chosen track is found by number, so a repeated number picked
the first session's track, which is why numbers must increase.
`cue_sheet._hidden_session` looks for the session a sheet lacks, at two header reads per
track. Without the sheet the image lists that session.

A source that cannot seek is refused with `StreamNotSeekableError`.

### 2.2 Open and list

#### Namespace rules

These rules are part of the guarantee about which tree is listed: each numbered rule is
a promise.

1. The first of these that the image has is listed, and is the value of
   `extra["iso.namespace"]`: `"rock_ridge"`, `"udf"`, `"joliet"`, `"iso9660"`.
2. A UDF tree in a sparable or virtual partition, or with extended allocation
   descriptors, is passed over when the image has an ISO 9660 tree. An image with only
   such a tree raises `UnsupportedFeatureError` at open.
3. An image with UDF only, as most Blu-ray discs are, is an ISO image too.
4. A tree is Rock Ridge when its records carry System Use entries and an `ER` entry
   names RRIP (`RRIP_1991A` or `IEEE_P1282`).
5. A UDF tree in a metadata partition (UDF 2.50 and later) lists and reads, and so do
   Extended File Entries, data inside the File Entry, continued allocation extents and
   unrecorded extents. An unrecorded extent reads as zeros.

#### Parsing rules

These rules are part of the guarantee about damaged images: each numbered rule is a
promise. What they call damaged is `CorruptionError` at open unless [Cut image
rules](#cut-image-rules) make it `TruncatedError`.

1. The volume descriptors are read from sector 16 up to the first sector that is not
   one. An image with no UDF volume and no primary descriptor is damaged, and so is a
   set of ISO 9660 descriptors with no terminator.
2. So is a primary or Joliet descriptor whose version, zero fields or two byte orders do
   not hold, or whose logical block is not 512, 1024 or 2048 bytes.
3. So is a directory record that is shorter than its fixed fields or runs past its
   directory, and one whose extent or volume sequence number differs between its two
   byte orders.
4. So is a directory tree that loops, in any of the trees.

#### Listing limit rules

These rules are part of the guarantee about the listing limits: each numbered rule is a
promise. A limit that is crossed raises `ResourceLimitError`, which names it, from
`open_archive`.

1. `max_metadata_bytes` holds the sum over every tree of the image: each ISO 9660 and
   Joliet record as stored, before more of its directory is read; each Rock Ridge
   continuation area each time it is read; and each UDF directory, File Entry and
   Indirect Entry. A UDF entry is read and counted once, however many names lead to it.
2. `max_members` is counted for each tree, since a Joliet tree repeats every file.
3. The full paths of a UDF tree are held to `max_metadata_bytes` in a sum of their own,
   by the rule the listing uses for a name plus the stored bytes. So a tree whose names
   normalization shortens can be refused at open although its listing would fit.

#### Record rules

These rules are part of the guarantee about directory records: each numbered rule is a
promise.

1. Each directory extent is entered once.
2. A Rock Ridge mode gives the type. A device, FIFO or socket is `OTHER` with a `size`
   of 0 when its extent is empty. Over data it is a `FILE` with those bytes, and
   `MEMBER_SPECIAL_FILE_HAS_DATA` is reported. `extra["special_file_type"]` names the
   kind in both cases.
3. In plain ISO 9660 and Joliet, a file loses its `;N` and the dot of an empty extension
   (`FOO.;1` is `FOO`), and `extra["iso.version"]` has the number. A directory keeps a
   `;N`, in its own name and in its children's paths. A file whose name before the `;N`
   is empty or only dots (`;1`, `...;1`) keeps its stored spelling. These have no
   `iso.version`.
4. Of several versions of one name in a directory, the highest has the bare name. The
   others list under their stored identifier with `is_current=False`, a repeated one
   too. In Joliet the versions of a name list together, the highest last, and the other
   files keep their order.
5. A file record with the multi-extent flag goes on in the next record when that has the
   same identifier and is a file record of the same kind (associated file or not). These
   are one file. Any other record is a member of its own, whatever other record has its
   identifier.
6. In a Rock Ridge tree, a record with no Rock Ridge entries, and one whose name entries
   spell an empty name, list under the ISO 9660 identifier, without the version and the
   dot of an empty extension. `MEMBER_HEADER_RECORD_SKIPPED` says so (`record="NM"` for
   the second).
7. A relocated directory lists at its logical place, and the root-level directory that
   holds only relocated directories is not listed. A directory whose `..` says that it
   was relocated, but that no `CL` entry the listing reaches points at, lists where it
   is stored. A `CL` that can be reached only through that directory does not count.
8. A `CL` entry has this effect in a Rock Ridge tree only.

#### Name rules

These rules are part of the guarantee about names: each numbered rule is a promise. How
`fallback_encoding="auto"` guesses is in [`member-model.md`](../topics/member-model.md)
§2.

1. Rock Ridge names, plain ISO 9660 identifiers, Rock Ridge link targets and the volume
   identifier read as UTF-8 when their bytes are valid UTF-8. Otherwise they are decoded
   with `fallback_encoding`, and without one, or when it raises on the bytes, as UTF-8.
   Both use `surrogateescape`, so no byte is lost.
2. Without a `fallback_encoding`, or when it raises on the bytes, a Rock Ridge name
   first takes the name that the same file or directory has in the Joliet tree. It is
   the same when its data is (a directory is known by a file under it), and when the
   ASCII parts of the two names agree. Under `"auto"` the guess comes after this.
3. A relative link target that is not UTF-8 is followed from the link's directory, and
   each component that names a record there reads as that record's name does. Under
   `"auto"` it is guessed a component at a time.
4. A member whose stored path is not UTF-8 reports `MEMBER_NAME_FALLBACK_ENCODING`. The
   report and `name_encoding` name the codec of the deepest component that a fallback
   decoded (`"surrogateescape"` for rule 1's last step). When Joliet gave every such
   component, the report's codec is empty and `name_encoding` is `None`.
5. Joliet names are UTF-16BE, whatever `fallback_encoding` says. A surrogate without its
   partner stays in the name, and an odd byte at the end becomes U+FFFD.
6. `raw_name` is the stored bytes in the Rock Ridge and plain namespaces.
7. The volume identifier takes nothing from Joliet, and it is never guessed.

#### System Use rules

These rules are part of the guarantee about malformed Rock Ridge entries: each numbered
rule is a promise.

1. A malformed entry ends the System Use area of its record. The member lists from the
   entries before it, and reports `MEMBER_HEADER_RECORD_SKIPPED` with
   `list_truncated=True` and an empty `record`. The other members are not affected.
2. Malformed is: a length under 4 or past the area; a version other than 1 on a SUSP or
   RRIP entry (a `ZF` of version 2 is zisofs2, [zisofs rule](#zisofs-rules) 4); an `NM`
   with more than one of CONTINUE, CURRENT and PARENT; a `PX` that is not 36 or 44 bytes
   or whose byte orders disagree; an `SL` component with bad flags or cut short; a `TF`
   with fewer times than its flags say; a short `CE`, `CL` or `PL`; an `SP` without its
   check bytes; and a `CE` whose area runs past its logical block or past the end of a
   full-length image. A chain of `CE` entries is followed at most 32 times.
3. A symlink cut this way has `link_target=None` and reports
   `SYMLINK_TARGET_UNAVAILABLE`. A name cut this way gives way to the ISO 9660
   identifier.
4. An entry of an unknown type is skipped, as SUSP says. The skip count in the root's
   `SP` entry applies to every other area, from its start, so in a CD-ROM XA image it
   covers the XA record there (`genisoimage -R -xa` writes 14, that record's size).

#### zisofs rules

These rules are part of the guarantee about zisofs: each numbered rule is a promise.

1. A file with a `ZF` entry lists `size` from that entry, `compressed_size` as its
   stored length, and one `DEFLATE` entry in `compression`.
2. Reading gives the decoded bytes, one block at a time and never past the block size,
   and can seek by block.
3. A block that decodes past its size, a damaged block, and a header that disagrees with
   the `ZF` entry raise `CorruptionError`. Data cut by the end of the image raises
   `TruncatedError`.
4. zisofs2 (`ZF` version 2, or a `Z2` entry), a `ZF` or `Z2` entry too short for its
   fields, an algorithm other than `pz`, a header size other than 16 bytes and a block
   size outside 32 to 128 KiB list with `CompressionAlgorithm.UNKNOWN`. Reading such a
   member raises `UnsupportedFeatureError`, and the others read.

#### Image end rules

These rules are part of the guarantee about bytes after the image: each numbered rule is
a promise.

1. The image ends at the furthest of the end of its volume space (the size in the
   primary volume descriptor), of its UDF volume (§2.6), of every partition that its MBR
   lists, and of what its GPT lists.
2. The MBR counts with its signature (`0x55AA`). Its empty entries and its protective
   one (`0xEE`) do not. It has no checksum, so its entries are taken as written.
3. The GPT counts, with its backup header, when the CRC of its header and of its entries
   both match, its entries are 128 bytes times a power of two, and their array is at
   most 512 KiB.
4. A partition or backup header that goes past the end of the file counts. So a hybrid
   image cut inside its EFI partition reports nothing here.
5. At most 1 MiB past the end is looked at. The first non-zero byte there is reported
   once (`expected_marker="zeros_to_eof"`, `observed_kind="nonzero"`, `observed_bytes`
   its distance from the end), which `STRICT` refuses. Zeros are silent.

#### How the trees are read

**Every tree is parsed at open.** `IsoReader.__init__` builds an `iso9660.IsoVolume`
over the source's `read_at`, so every read is bounded by the image and takes the
source's lock. The volume reads the volume descriptors from sector 16 (at most 256
sectors, to the terminator), checks the fixed fields of the primary and Joliet
descriptors (version, zero fields, both-endian copies, a block size of 512, 1024 or
2048), and walks the primary tree and then the first Joliet tree, breadth first, each
directory extent once. A second primary or Joliet descriptor is ignored, and a record's
data length is read little-endian only. Rock Ridge is parsed in the primary tree only; a
Joliet record's System Use area is not read. Path tables are not read to list, as
Linux's isofs and 7-Zip do not, so an image lists when they are damaged.

Over a remote source (a URL) the volume reads the directories before the walk, in disc
order (`_read_directories_ahead`), and the walk takes them from memory. Some CD-writing
programs store each directory beside its files, all over the disc, and the walk goes
level by level through one tree and then the other: on a 1997 disc of 1,127 directories
that cost 1,299 requests, and disc order costs 53. The little-endian path table of each
tree says where the directories are; those at most 1 MiB apart (or `max_read_through`,
when less) are read as one span of at most 8 MiB. It changes no result: the walk uses a
directory read ahead only where a record gives that place and length, a damaged table or
sector there is no error, and past 16 MiB (or `max_metadata_bytes`, when less) the walk
reads for itself. The pass stops at the first place the table names that holds no
directory, so a table that lies costs one span and not the image.
`max_read_through=0` turns it off, and a raw image of several sessions does not use it.

`udf.UdfVolume` parses the UDF tree right after, whole, under the same budget (§2.6).

That is where the cost is, so `ListingLimits` are checked there, as the parser reads,
rather than only when members are registered (`IsoBudget`, implemented by the reader's
`_ParseBudget`). Each record but `.` and `..` counts against `max_members`, per tree.
Each directory record is weighed as stored against `max_metadata_bytes` before the
parser reads further into its directory, which it reads 64 KiB at a time, and each Rock
Ridge continuation area is weighed every time it is read. The bytes are one sum for the
whole image, every tree together, because every tree is kept once parsed; a budget per
tree let one image retain it once per tree (ruled by davi, 2026-10-10). Members stay
counted per tree: an image with a Joliet tree has every file twice, and one count would
halve its member cap. Crossing either raises `ResourceLimitError` from `open_archive`,
before any member is listed or streamed. The counts are a superset of the listing's (a
multi-extent file's extra records and `rr_moved` count), so an image right at a cap can
be refused at open; `ListingLimits.UNLIMITED` turns the budget off. One tree's
directories may together declare no more than the image holds, whatever the limits: they
never overlap in an honest image, and without the bound each of K directories could
claim the rest of the image and be read whole, K times the image in reads (§4). The UDF
tree counts as one more tree, listed or not: each File Identifier but the parent entry
and deleted ones counts against the UDF tree's own `max_members` count, and each
directory's data (weighed before it is read), each File Entry (its fixed part plus the
extended-attribute and allocation-descriptor lengths it declares, or the bytes its tag's
CRC covers when that is more) and each Indirect Entry (its tag plus the bytes its CRC
covers) add to the image's `max_metadata_bytes` sum. Each ICB is parsed and weighed
once, however many File Identifiers name it or a point on its indirect chain. Every full
UDF path is built at open too, so each one, its text by the listing's rule for a name
plus its stored bytes, is weighed as it is built against `max_metadata_bytes` in a sum
of its own, as the XAR reader weighs its paths: nested directories make the paths grow
with the square of the depth (24,000 levels in a 50 MB image took 1.2 GB before). The
sum weighs the paths the parser keeps, and the listing weighs the same paths as
normalized member names (a directory's gains a `/`, a `.` or empty segment is dropped),
so an ordinary tree's listing weighs at least as much, and only a tree whose names
normalization shortens can be refused at open first. The ISO 9660 and Joliet trees keep
no paths: the listing joins each one as it yields it, so a wide directory under a long
path is weighed a path at a time. After it, listing touches only
records already in memory.

**The namespace is picked once for the image: Rock Ridge, then UDF, then Joliet, then
plain** (davi, 2026-11-18, decision card in the thread "Add UDF reading to ISO images").
`ArchiveInfo.extra["iso.namespace"]` reports which. Rock Ridge counts as present when
the parser saw Rock Ridge entries in the PVD tree and an `ER` record naming RRIP;
entries without the `ER` are treated as a false positive. From then on every name comes
from that namespace and that tree (§1). 7-Zip and Windows prefer UDF, then Joliet, over
Rock Ridge, so the tools can list different names — and, on an image built with `-hide`
or `-hide-joliet`, different files. Rock Ridge stays first because only Linux writers
put it beside UDF (`genisoimage -R -udf`), and there it carries the same long names plus
modes and symlinks, which genisoimage's UDF tree drops. After the walk,
`_report_files_in_other_trees` compares the trees not listed (Joliet, unless it is the
listed one; the plain ISO 9660 tree when Joliet is listed, or when UDF is listed and
there is no Joliet, since Rock Ridge rides the plain records; and UDF unless it is
listed) with the listed one by the image offset of the data each non-empty file points
at, not by name (Joliet cuts names at 64 characters, plain ISO 9660 names are 8.3), and
reports a file only another tree holds as `MEMBER_READERS_DISAGREE`
(`file_only_in_joliet`, `file_only_in_iso9660`, `file_only_in_udf`), named by its path
in that tree (a UDF name decoded by its own compression ID, UTF-16BE or Latin-1), with
no member id, at most 16 per tree. A file whose data sits inside its UDF File Entry has
no offset and always counts as unlisted. Empty files share one extent and are not
compared. The reverse shape, a listed file another tree lacks, is not reported:
everything archivey lists is in view. Every tree was parsed at open, so the comparison
reads nothing; on a 20 100-file Rock Ridge + Joliet image (xorriso) it costs about 0.5%
of open and list, and 1.1% with a UDF tree as well (2026-10-31).

**The walk follows records, not names** (`_walk_entries`). Each entry of the parsed
tree is one member, and its path is a rendering of the entry, so a Rock Ridge name that
holds `/`, or two entries that share a name, costs no other member. Each directory
extent is entered once. Within a directory, subdirectories come first, then files, each
sorted by identifier bytes (`_sorted_children`, the order `pycdlib` gave and the
listing keeps), except that plain ISO 9660 files sort by (name, version). In the Rock
Ridge namespace a relocated directory is skipped where it is parked and listed where
its `CL` placeholder stands (`_children`, `_is_parked`, `_relocated`). A directory
counts as parked only when its `..` carries `PL` and a `CL` that the listing reaches
points at its extent (`_unrelinked`): one with a `PL` and no such `CL` lists where it
is stored, since hiding it would lose its files without a word. A `CL` that the
listing can reach only through that directory, such as one inside its own subtree,
does not count. Linux hides an entry by its own `RE` entry instead. The `CL` is
followed to the directory at its extent for its contents and attributes, and the member
keeps the placeholder's own `NM` name, as Linux's `readdir` does. pycdlib instead took
the first entry of that directory's parent with the placeholder's name, which listed one
of two same-named relocated directories in both places. A placeholder that points at no
directory lists as the file record it is.

What is ISO-specific in turning a record into a member:

- **Names** ([Name rules](#name-rules)). Nothing in the image names the charset, and a
  name that is valid UTF-8 is far more likely UTF-8 than Latin-1 that happens to parse,
  so `fallback_encoding` cannot turn a valid UTF-8 name into mojibake. It is the rule
  TAR applies to a PAX `path`. The Joliet match (`_joliet_name`) goes through the data,
  because the trees are separate: a file by its extent, a directory as the Joliet parent
  of a non-empty file found in the first 64 records under it. The check of the ASCII
  runs (`_ascii_runs_match`) rejects a Joliet name cut at 64 characters and singles out
  one of several empty files sharing an extent. Joliet files are indexed by extent and
  ASCII runs together, because every empty file of a genisoimage image shares one
  extent: matching each name against all of them made listing quadratic. A directory
  with no such file under it, or a multi-byte legacy name whose trail bytes are ASCII
  (Shift-JIS), stays escaped unless it is guessed. A link target is followed
  (`_decode_link_target`) so that it keeps naming its target's member; an absolute
  target points outside the image and stays escaped. The walk carries each component's
  provenance (`_entry_name`). RRIP allows a record with no `NM`, and an area cut before
  its `NM` leaves one (`_iso_ident_name` gives its name). An `NM` that spells an empty
  name falls back as in Linux's isofs: joined into a path, the empty component would
  list the directory's children one level up. When the ISO 9660 identifier is empty too,
  no name is left and the empty component collapses as `a//b` does in any format, with
  `member_name_normalized`. Joliet decodes with `surrogatepass` (`_decode_joliet`), as
  7z names do, for the Joliet namespace and for a Rock Ridge name that borrows it; 7-Zip
  23.01 writes such a name as it does a 7z name. Neither shape emits
  `MEMBER_NAME_ENCODING_MISMATCH`, though Joliet declares UCS-2 and
  both break it. A lone surrogate is an NTFS name that Windows-side mastering copies as
  it is, so a well-intentioned writer makes it. For the odd trailing byte no writer was
  found that makes one, which the rule would allow to emit; it stays silent (a maintainer
  decision of 2026-12) because no evidence either way was found, Linux isofs drops the
  byte without a message, and emitting would make `STRICT` refuse such an image. The
  choice is open to revisit if a real image or writer turns up. The writer survey is in
  [`investigations/name-encoding-mismatch-writers.md`](../investigations/name-encoding-mismatch-writers.md).
  Decoding never raises. Backslash is an ordinary character. `raw_name` is the stored
  bytes in the Rock Ridge and plain namespaces, and the UTF-8 of the decoded path in
  Joliet (a lone surrogate as its three `surrogatepass` bytes).
- **System Use entries** ([System Use rules](#system-use-rules)). The parser reads `PX`,
  `NM`, `SL`, `TF`, `CE`, `CL`, `PL`, `RE`, `ZF` and `Z2`, `ER` and `SP`. A malformed
  entry ends the area because every later entry would be read at an untrusted offset.
  Linux's `rock_continue` refuses a `CE` area past its block too. A cut symlink loses
  its target because the target may have run on past the cut; `isoinfo` and `xorriso`
  stop at the same place but show the cut target. Writers record 0 in `SP`.
- **Directory padding.** A zero length byte starts the padding that fills the rest of a
  directory's logical block. The parser skips it, as the Linux kernel does
  (`do_isofs_readdir`). `pycdlib` refused the whole image on non-zero padding, in any
  tree; one damaged byte in a Joliet directory's padding refused an image whose 40 files
  all read.
- **Versions** ([Record rules](#record-rules) 3 and 4). Joliet inherits the syntax, and
  Windows-era writers put `;1` on Joliet names; Windows and Linux's isofs drop it, and
  so does archivey. A Joliet directory's record order is not the sort of its names, so
  only the versions of one name are brought together there; plain files are sorted by
  (name, version). Old versions have the RAR file-history shape. ECMA-119 gives a
  version only to a file identifier, which is why a directory keeps its `;N`. Removing
  the version of `..;1` would make up `..`.
- **`rr_moved`** is recognised by its contents, not by its name (Record rule 7).
- **Type.** An `SL` record makes a symlink, the directory flag a directory. genisoimage
  and xorriso write a device or FIFO with an empty extent; a mode over data is DR-25.
  Everything else is a `FILE`. There is no `HARDLINK`: records sharing an extent are
  independent files. Records with the hidden flag are listed like any other.
- **Size.** The sum of the lengths of every extent record of the file. `compression` is
  one `STORED` entry. A directory has `size` 0 and no `compression`; a symlink has the
  length of its target in UTF-8 ([Data fields](../topics/member-model.md#data-fields)).
- **zisofs** ([zisofs rules](#zisofs-rules)). The file stores a 16-byte header, one
  32-bit pointer per block plus one, then each block as its own zlib stream, with two
  equal pointers standing for a block of zeros. `_ZisofsStream` inflates one block at a
  time through
  `ReaderContext.decompress_block(..., StreamFormat.ZLIB, max_size=, one_stream=True)`
  (archivey's limits and process isolation), so a crafted block cannot inflate further.
  The block call checks the block's length (32 to 128 KiB) against `max_decoder_memory`
  before it decodes, and raises a cut stream, bytes after its end and an over-long block
  as `CorruptionError` (`zisofs block N: ...`); a block that decodes short of its length
  is checked here. Each block's zlib stream must end, checksum included, exactly at the
  next pointer; a pointer span longer than zlib's bound for the block size is refused
  before it is read. libisofs offers the `Z2` tag for kernels that misread `ZF` version
  2 (`xorriso -zisofs version_2=on -set_filter_r --zisofs /`). A cut file raises where
  its stored data runs out, so the declared-length check other files get is off.
- **Times.** `modified` is the Rock Ridge `TF` modification time when there is one, else
  the record's 7-byte date; `TF` also supplies `accessed`. The parser reads the `TF`
  flag bits in RRIP 1.12 order (bit 1 the modification time, bit 2 the access time), as
  Linux does; `pycdlib` 1.x swapped the two names. `TF` long-form dates (17 bytes,
  hundredths of a second) are read; MagicISO's out-of-range hundredths become 0. A date
  that is all zeros is unset and `None`. Any other date that is not a date (a month of
  13, or 0001-01-01 at a positive GMT offset, whose UTC form is before year 1) is `None`
  plus `MEMBER_TIMESTAMP_INVALID`, as in ZIP, TAR and 7z, rather than an error.
  `created` is set only from a `TF` creation time, which few writers record; the `TF`
  attribute-change time (POSIX `st_ctime`) goes to `ctime` and never to `created`. That
  is the rule after PR #470; before it, `created` fell back to the attribute-change time.
- **POSIX fields.** `mode` (permission bits only), `uid` and `gid` come from `PX`, and
  `link_target` is the `SL` path. A UDF tree has all of them too (§2.6). In Joliet and
  plain ISO 9660 they are `None`. genisoimage and xorriso
  store the empty component of a `//` as a ROOT component, so one that is not the first
  adds a `/` and drops nothing, as in Linux.
- **Archive info.** `comment` is the volume identifier of the primary descriptor,
  without its trailing spaces, in every namespace. The standard allows only d-characters
  there, but xorriso 1.5.6 stores `-V` as UTF-8. The Joliet descriptor's copy is not
  read, because xorriso writes each non-ASCII byte of it as `_` and it holds 16
  characters to the primary's 32 bytes. `format_version` is `None`: ISO 9660 stores no
  interchange level. `member_count` is `None`.

A bootable image's **El Torito boot catalog** (`boot.catalog`, `BOOT.CAT`) is listed as
an ordinary 2048-byte file, as 7-Zip lists it. archivey does not add 7-Zip's synthetic
`[BOOT]/…` entries for the boot images themselves; a boot image that is also a file in the
tree is listed there.

### 2.3 Member data

#### Cut image rules

These rules are part of the guarantees about cut images: each numbered rule is a
promise.

1. An image is cut when the file ends before its volume space does, or, when a volume
   descriptor itself runs past the end of the file, before the end of that descriptor. A
   UDF volume is cut when the file ends before the partitions it declares.
2. An open that fails because a read of the image's structures ran into the end of a cut
   image raises `TruncatedError`, when the read started at or before the end that rule 1
   declares. The structures are the volume descriptors, the ISO 9660 and Joliet records
   with their System Use and continuation areas, and the UDF anchor, descriptors, File
   Entries and directories.
3. In a full-length image, a structure that points past the end is a wrong pointer:
   `CorruptionError`. So it is when the read started past the end of the volume space.
4. When the directories survive, the image opens, and each file lists its declared
   length. A read that reaches the cut raises `TruncatedError`, and a file wholly before
   it reads.
5. `ARCHIVE_EOF_MARKER_MISSING` is reported at open for an image that ends before its
   volume space (`expected_marker="end_of_volume_space"`, `observed_kind="short"`,
   `expected_bytes` the declared size, `observed_bytes` the file's), which `STRICT`
   refuses. Up to 150 missing blocks are silent when no file of the primary tree runs
   past the end. A raw sector image, a `.cue` sheet and an image with UDF only are not
   checked.

#### How member data is read

Reading a file is a view of the archive source over the file's extent
(`ReaderSource.view`), or one view per extent joined into one stream
(`ReaderSource.view_spans`) for a multi-extent file (`_data_spans`). A view cannot
return more than the file's bytes, so the member promises `bounded=True`. There is no
decoding apart from zisofs, no password and nothing to verify. Seeking is supported when
`seekable_members=True`.

- **Where the data starts.** A record's extent may begin with an Extended Attribute
  Record, whose length in blocks is the record's second byte. The data, of a file or a
  directory, starts after it, and the data length does not count it (ECMA-119 9.1.2 to
  9.1.4; Linux and `xorriso` do the same, `isoinfo` does not). genisoimage and xorriso
  write none.
- **An interleaved file.** A record with an interleave gap size stores its data in units
  with gaps between them, which hold other files' blocks. No writer is known to make
  one, so the member lists and its read raises `UnsupportedFeatureError`, as `xorriso`
  refuses such an image. A file unit size without a gap is contiguous.
- **A multi-extent file.** The parser joins records into one file only where the flag
  says so: a file record with the multi-extent flag continues into the next record when
  that one has the same identifier and is a file record of the same kind (associated
  file or not), and the first record without the flag ends the file. A directory is
  never part of a file. archivey sums the extents and reads each where its record puts
  it, in record order. Writers put the extents back to back (xorriso and libarchive's
  fixture both do), but the ISO 9660 standard does not require it, and the Linux kernel
  reads each section where it is, so a gap between extents is read, not refused.
  Extents that overlap each other are refused with `CorruptionError`: no writer makes
  them, and they would let a small image list a file many times its size. In a cut
  image, the read stops at the first extent the cut reaches, with `TruncatedError` from
  that offset on: a later extent that sits earlier on disc and survives is not read in
  its place.
- **Records that share an identifier but are not one file.** Each lists as its own
  member: a directory and a file, two directories, an associated file (flag bit 2, such
  as a resource fork) and its data file, or file records whose flags do not join them.
  Two members with one name then follow the shared duplicate-name rule, as two ZIP or
  TAR members with one name do: both list, and the later one is current, so extraction
  writes it; ECMA-119 §9.3 stores an associated file before its data file, so the data
  file is the current one. A superseded plain-ISO version keeps `is_current=False` even
  when it is repeated: the shared rule leaves a row the backend marked not current
  alone. 7-Zip lists every record of such an image too. `pycdlib` refused a directory
  that followed a file or a directory of the same identifier, and hid the records it
  linked into a chain, so archivey used to re-read such directories to work the entries
  out; the parser keeps every record, so nothing is re-read.
- **Streaming passes.** The shared rule above stamps `is_current` when the pass ends
  (not when it is left early or fails), and links get `link_target_member` then. A Rock
  Ridge link target is in the directory record, so no link waits on a
  data read.
- **The boot catalog** is an ordinary record and reads from its extent like any other
  file, as far as the image goes (§4).
- **A file cut by the end of the image** lists the length its record declares. Reading
  it returns the bytes the image holds, and the adapter's size check then raises
  `TruncatedError`.
- **An image cut inside its metadata.** A read at open that comes back short is
  `TruncatedError` when the file ends before the end the image declares and the read
  started inside that end, and `CorruptionError` otherwise (`IsoVolume._read`). The
  declared end is the descriptor being read until the primary descriptor is found,
  then its volume space. A full-length image whose pointer runs past the end stays
  `CorruptionError`, since its own size says nothing is missing. A raw sector image
  names its raw sectors in the message (`describe_cut`). The UDF parser applies the rule
  to its own reads (§2.6).

`MemberStreams.CONCURRENT` puts the adapter's per-reader lock around every call into the
reader and every read and seek of a member stream. Member reads go through views, which
take the source's lock per read and need no lock of the reader's own, but the adapter
takes its lock anyway, since it cannot tell a view from a library's stream. Correctness
only: the lock serialises parallel reads of one image.

### 2.4 Extract

Nothing here is ISO-specific. Path safety, link handling, collisions and limits are the
shared extraction machinery
([`extraction.md`](../topics/extraction.md)). Three ISO facts reach
it through member fields rather than code: `OTHER` members (device nodes, FIFOs, sockets)
are skipped; superseded plain-ISO versions are not current and are not written; and
records that share an extent are written once each, as separate files.

### 2.5 Write

Not shipped, for any format. `pycdlib` can author images and the test suite uses it to
build most ISO fixtures, but nothing in archivey writes one.

### 2.6 The UDF tree

#### UDF bound rules

These rules are part of the guarantee about UDF chains: each numbered rule is a promise.
They are bounds on the structure, and no limit setting changes them.

1. Past any of these the image is refused at open with `CorruptionError`: 16 extents of
   volume descriptors with 256 descriptors in them, 64 partition maps, 64 indirect
   entries or 64 continued allocation extents for one File Entry, and a symlink target
   of 64 KiB.
2. A UDF descriptor after the first 64 of the volume recognition area is not seen, and
   the image is not read as UDF.
3. An extent that a metadata partition splits over its runs costs one step for each run
   it covers, where runs that follow each other on disc count as one. Each run after the
   first counts 16 bytes against `max_metadata_bytes`.

#### How UDF is read

`archivey_disk_images/udf.py` is a read-only parser of ECMA-167 and OSTA UDF 1.02 to
2.60, in pure Python. It came first (0.5.0), because `pycdlib` could not open an image
without a primary volume descriptor, read only the first partition, and could not follow
a metadata partition (UDF 2.50 and later, which Blu-ray discs use).

**What it reads.** The Volume Recognition Sequence (`BEA01`, then `NSR02` or `NSR03`,
after any `CD001` descriptors), one descriptor every 2048 bytes, or every 4096 on a
volume with blocks that large. The anchor at block 256, trying 2048-, 512-, 1024- and
4096-byte blocks, then at the image's last block and 256 before it for 2048. The main
Volume Descriptor Sequence (the reserve one alone when the main one does not parse),
following Volume Descriptor Pointers, keeping the descriptor with the highest sequence
number: Primary (the volume name), Partition, and Logical Volume (block size, partition
maps, where the File Set Descriptor is). Type 1 partition maps and the type 2 metadata
partition, whose blocks are the data of the metadata file (an Extended File Entry in the
physical partition). File Entries and Extended File Entries, of ICB strategy 4 and 4096.
After a strategy-4096 entry the reader looks at the next block, as Linux does: an
Indirect Entry there names the ICB of the file's newer version, which is the one read;
any other block makes this entry the newest. An Indirect Entry at the ICB address itself
is followed too (Linux refuses that layout). At most 64 entries are followed for one
file. Short and long allocation descriptors; continued allocation
extents; data inside the File Entry; and extents allocated but not recorded, which read
as zeros. Every descriptor's tag checksum, identifier, recorded location (but a File
Identifier's) and CRC must hold, or the image is `CorruptionError`.

**Refused.** Sparable and virtual partitions (rewritable and incrementally written
discs; `mkudffs --media-type=bdr` writes a virtual one), and extended allocation
descriptors (UDF 2.01 2.3.10 allows only short and long ones, and Linux refuses them),
and a File Entry of an ICB strategy other than 4 and 4096 (Linux refuses it too), raise
`UnsupportedFeatureError`. On a bridge image the reader then lists the ISO 9660
trees instead; on a UDF-only image there is nothing else. A damaged UDF tree is
`CorruptionError` even when Rock Ridge is the listed tree:
a loop, a File Identifier and File Entry that disagree on whether it is a directory,
extents holding less than the declared length, a directory with zeros where a File
Identifier should start and more after them.

**The member.** The name is the File Identifier decoded by its compression ID: 8 or 254
is one byte per character (Latin-1), 16 or 255 UTF-16BE, a lone surrogate kept as in a
Joliet name. `raw_name` is the stored bytes without the compression ID, joined by `/`.
`fallback_encoding` does not apply. The ICB file type gives the member type: a directory, a file
(type 5, or 0, 248 or 249 as in Linux: a real-time file, a recorder's stream, is 249,
and is a file when it is empty too), a symlink (12), or `OTHER` with
`extra["special_file_type"]` for a device, FIFO or socket with no data. `mode` is the
permission bits: UDF keeps execute 1, write 2 and read 4 for other, group and owner at
bits 0, 5 and 10, the POSIX order. setuid, setgid and sticky are bits 6, 7 and 8 of the
ICB tag's flags (ECMA-167 4/14.6.8). A uid or gid of `0xFFFFFFFF` ("not specified") is
`None`. The times are the File Entry's modification, access and attribute times
(`ctime`), plus the creation time of an Extended File Entry; an invalid one is `None`
with `MEMBER_TIMESTAMP_INVALID`. A symlink's target is its path components, read at open
(at most 64 KiB). A root component after other components restarts the target at `/`,
and a type-1 component that carries an identifier (a root agreed between writer and
reader) is stepped over, both as in Linux. A component of an unknown type, or one cut
short, costs that link its target and nothing else: the member lists as a symlink with
`link_target=None` and reports `SYMLINK_TARGET_UNAVAILABLE`, as a Rock Ridge target that
cannot be trusted does (DR-2). Hidden File Identifiers are listed; deleted ones and the
parent entry are not. Two File Identifiers naming one File Entry (a hard link) list as
two files with the same data, as ISO 9660 records sharing an extent do.

**The walk** is depth first: a directory's entries in their stored order, then each
subdirectory's. Each directory File Entry is entered once; one named again is a loop
and refused. The whole tree is walked at open, so the limits refuse it there and listing
reads nothing more.

**Reads.** A member is its extents joined, as image views, with a zero stream for an
unrecorded extent; inline data is a `BytesIO`. Recorded extents that overlap are
`CorruptionError` when the member is read, as for a multi-extent ISO 9660 file. An
extent past the end of the image reads what is there, and the adapter's size check makes
it `TruncatedError`.

**A cut image.** A read at open that comes back short is `TruncatedError` when it
started inside the file before the partitions were known, or when the partitions the
volume declares end past the file and the read stays inside them; any other short read
followed a wrong pointer and is `CorruptionError`. Nothing at open reads the anchor in
the last block, so a UDF image cut in file data opens.

**Where the volume ends**, for the trailing-data check (§2.2): the furthest of the ISO
9660 volume space, the UDF partitions, the volume descriptor sequences, the integrity
sequence, and an anchor at the image's last block or 256 before it.

## 3. In the wild

**Most of the corpus is `pycdlib`'s output.** Most ISOs in `tests/` are written by
`pycdlib` (`sample_archives._iso_build` and the builders in
`packages/archivey-disk-images/tests/test_iso.py`);
`packages/archivey-disk-images/tests/test_iso9660_parser.py` also builds images with
genisoimage and xorriso, and compares the parser's tree with `pycdlib`'s on every image
both open. Real producers differ. Measured on genisoimage 1.1.11 and xorriso 1.5.6, and
on the ISO images in libarchive's test directory:

| Image | archivey |
| --- | --- |
| genisoimage and xorriso, plain / Joliet / Rock Ridge / both, with a symlink, a hardlink, a FIFO, a hidden file, a 10-level tree | Reads. The FIFO lists as `OTHER` under Rock Ridge and as an empty `FILE` elsewhere; the plain and Joliet trees stop where genisoimage stopped writing them (depth 8 without `-D`) |
| Bootable (`-b … -no-emul-boot`), either tool | Reads, boot catalog included |
| A 4 400 MiB file, `xorriso -as mkisofs -iso-level 3` | Reads all of it, in two extents (§2.3) |
| libarchive `test_read_format_iso_multi_extent` | Reads 262 280 bytes from three extents |
| libarchive Joliet, Rock Ridge, `rr_moved`, `CE`, Nero Joliet, xorriso images | Read |
| zisofs: `mkzftree` + `genisoimage -R -z`, `xorriso -zisofs default -set_filter_r --zisofs /`, libarchive `test_read_format_iso_zisofs` | Reads, decoded. A file `mkzftree` could not shrink is stored plain and has no `ZF` |
| zisofs2: `xorriso -zisofs version_2=on -set_filter_r --zisofs /`, with `:susp_z2=on` for the `Z2` tag | Lists with the decoded sizes; reading a compressed member raises `UnsupportedFeatureError` |
| genisoimage `-R`, a symlink target of 12 × 30-character components | Opens. genisoimage writes the continuation area's `SL` entry with its length wrapped past 255 (293 bytes stored as 37), so the next "entry" starts inside the target text. The link lists with `link_target` unset and two diagnostics. `isoinfo` and `xorriso` show the target cut to four components |
| Ubuntu 4.10 install CD (Rock Ridge), Debian 12.0 netinst (Rock Ridge, hybrid), a Windows 98 games CD (Joliet), read by URL | The same members, sizes, modes, times and diagnostics as through `pycdlib` (2026-11-20), in fewer HTTP requests (Debian: 7 against 13) |
| libarchive's `rockridge_ce_loop` | Opens. The chain stops at 32 continuation areas, and the record lists from the entries before, with `MEMBER_HEADER_RECORD_SKIPPED` (`pycdlib` refused the image) |

**Every installer image is bootable**, which is why the boot catalog is not a corner: until
it was read from its extent, opening it raised `CorruptionError` and `extract_all()`
stopped on it.

**DVD-era images often carry UDF next to ISO 9660** (`genisoimage -udf`, DVD-Video
discs, Windows install images), and Blu-ray discs often carry only UDF. Measured on
genisoimage 1.1.11: `-udf` and `-udf -J` images list their UDF names, long and in their
case, and `-udf -R -J` lists Rock Ridge, whose symlink genisoimage's UDF tree drops.
`mkudffs` (udftools 2.3) file systems open empty, at 2048- and 512-byte blocks; its BD-R
layout uses a virtual partition and is refused. The suite's UDF-only images, metadata
partitions included, come from `tests/udf_builder.py`, which 7-Zip 23.01 lists the same
way for the shapes it reads (it refuses continued allocation extents, unrecorded
extents, symlinks and indirect entries). The Sintel Blu-ray image (UDF 2.50, UDF only)
and a Windows 11 install image (a bridge whose ISO 9660 tree holds only a README) list
their UDF trees (2026-11-19).

**A `.bin`/`.cue` pair is a raw sector dump**, not an ISO. Mode 1 and Mode 2 Form 1
images are read with each sector stripped to its user data, and a `.cue` beside the
`.bin`, or without one the sector addresses, choose the session (§2.1). Other layouts
are refused by name.

**Rock Ridge names follow the writer's locale.** `genisoimage -input-charset iso8859-1`
stores `café.txt` as `caf\xe9.txt` in the Rock Ridge `NM` record and as proper UTF-16 in
Joliet; archivey lists `caf\udce9.txt`, and `café.txt` with `fallback_encoding="latin-1"` (§2.2).

## 4. Threat surface

ISO-specific only. General extraction and name hazards are §2.4.

- **The directory graph can close a cycle.** A record that points back at an ancestor
  closes a loop in the directory tree; the mutation harness found one with one flipped
  bit. A UDF File Identifier that names an ancestor's ICB does the same in the UDF tree.
  Both parsers enter each directory once and refuse one named again with
  `CorruptionError`, at open, also when the loop is only in a tree archivey does not
  list from, such as UDF or Joliet under Rock Ridge. No tool writes a cyclic tree, so
  only a crafted or damaged image is refused. A Rock Ridge `CL` placeholder is not
  entered: the directory it points at is entered where it is stored. The
  mutation-harness finding is in [`threat-model.md`](../threat-model.md).
- **Directory lengths are attacker-chosen.** Each directory record declares its
  directory's length, up to 4 GiB. A directory that runs past the image is refused
  before it is read, and one tree's directories may together declare no more than the
  image holds, so reads at open stay within one image per tree; each of K directories
  claiming the rest of the image would otherwise read K times the image (round 1 of the
  parser's review measured 15 GiB read from a 10 MiB image). A directory is read 64 KiB
  at a time, each record weighed before the next chunk, so one large directory is
  refused by `max_metadata_bytes` before it is held whole.
- **Records multiply what the parser builds at open.** Each record becomes a Python
  object, several times its size on disc, and records whose Rock Ridge `CE` entries name
  one shared continuation area each parse it again. Bounded by the budget (§2.2), so an
  over-limit image costs about the budget, not the image.
- **Path tables are not read to list.** `pycdlib` read the size the volume descriptor
  declares and parsed it into one object per record, about 29 times the size, which took
  three hooks to bound. The parser reads a path table only to read a remote image's
  directories in disc order, at most 4 MiB of it, and a damaged one is left out.
- **A Rock Ridge `CE` entry names its area's length.** An area that runs past its
  logical block is not read (Linux's `rock_continue` refuses the same entry); the record
  lists from its other entries, with `MEMBER_HEADER_RECORD_SKIPPED`. A chain stops at 32
  areas. Each area read is weighed against `max_metadata_bytes`. Not gated on
  `ListingLimits`.
- **The parser raises only archivey's errors.** Every check names what it found, as
  `CorruptionError` or `TruncatedError`; a 300-image bit-flip campaign checks that
  nothing else escapes. An `OSError` from the source is not translated, and propagates
  unchanged.
- **Records that share an extent multiply output.** N records naming one extent extract
  N copies, and the per-member ratio stays 1 because each is `STORED`. Each record still
  counts in the archive-wide ratio, on extraction and on `open()` reads, so the copies
  together stop at `max_ratio` times the image's size; extraction also has
  `ExtractionLimits.max_extracted_bytes`.
- **Nothing authenticates the data; truncation shows only where the data runs out.**
  With no checksum there is no way to tell a damaged file from an intact one. A cut image
  opens as long as its directories survive, lists the sizes its records declare, and
  raises `TruncatedError` when a read reaches the cut (§2.3). A file wholly before the
  cut reads normally, which is what a partial download can still offer. The image-level
  signal, a volume space size larger than the source, is reported at open as
  `ARCHIVE_EOF_MARKER_MISSING` (§6), and labels an open that fails: `TruncatedError`
  when the failing read ran into the end of a cut image, `CorruptionError` otherwise
  (§2.3).
- **A UDF File Entry's allocation descriptors and lengths are attacker-chosen.** Each
  read the UDF parser makes is one block, or a directory's or symlink's declared data,
  weighed against `max_metadata_bytes` first; a symlink is also capped at 64 KiB, which
  no system comes near. Chains (volume descriptor pointers, indirect entries, allocation
  extents) stop at 16 or 64 links: structural bounds, not policy limits ([UDF bound
  rules](#udf-bound-rules)). An extent split over a metadata partition's runs costs one
  step per run it covers, and each run covered after the first is weighed as a 16-byte
  descriptor; runs that follow each other on disc are merged into one first.
  Extents that overlap are refused on read; unrecorded extents are zeros the member's
  size already counts, so they amplify as a sparse file does, under the same extraction
  limits.
- **Rock Ridge names and link targets are attacker-chosen bytes.** A name can hold `/`,
  `..` or control characters, and a target can be absolute. The record walk keeps a `/`
  in a name from costing the listing; everything else is the shared name normalisation and
  link policy.

## 5. Sharp edges

*Where it lives*: **format** — inherent, no implementation fixes it · **library** — an
upstream library's behaviour, fixable only there or by replacing it · **archivey** — ours.

| What you see | Where it lives | More |
| --- | --- | --- |
| A truncated image (an interrupted download) opens and lists, and only the files the cut reaches fail, with `TruncatedError` after the bytes that survive | **format** | Only the volume space size says how long the image should be: a shorter file is reported at open (`ARCHIVE_EOF_MARKER_MISSING`; §6 has the exceptions), and files before the cut read normally (§4). A cut that reaches the metadata fails the open, with `TruncatedError` |
| A damaged image returns damaged bytes | **format** | No checksum exists anywhere in ISO 9660 (§4) |
| A zisofs2 member raises `UnsupportedFeatureError` on read | **archivey** | Only zisofs version 1 is decoded (§2.2) |
| A symlink from genisoimage with a long target lists with `link_target=None` | **format** | genisoimage wraps the `SL` length; what follows the cut cannot be trusted (§3) |
| A Rock Ridge name written in Latin-1 lists with `\udcXX` escapes | **format** | Rock Ridge names have no charset field, and this image has no Joliet name that lines up with it (none, cut at 64 characters, or a directory with no file under it). Pass `fallback_encoding` (§2.2) |
| A file exists in the listing of one tool and not another | **format** | The trees are independent (§1). archivey picks Rock Ridge first, then UDF; 7-Zip and Windows UDF first, then Joliet |
| An image whose UDF tree uses a sparable or virtual partition lists its Joliet or plain names, or is refused when it has no ISO 9660 tree | **archivey** | Neither partition type is read (§2.6) |
| A multi-extent file whose extents overlap each other raises `CorruptionError` on read | **archivey** | Its `size` lists; no writer makes overlapping extents, and reading them would let a small image produce a huge file (§2.3) |
| Two members share their bytes, and extraction writes both | **format** | Hardlinks are records sharing an extent; there is no hardlink record to map to `HARDLINK` |
| Two members have one name and different bytes, and one of them is a resource fork | **format** | An associated file (flag bit 2) shares its data file's identifier; both records list, in on-disc order, and the later one is current (§2.3). Nothing on the member marks which is the fork |
| Opening a large image takes longer than listing it | **archivey** | Every tree is parsed at open, so the limits refuse a hostile one there (§2.2). The cost class `INDEXED` is still right: nothing is decoded |
| An image whose UDF or Joliet tree loops is refused at open, although the tree archivey lists from is intact | **archivey** | Every tree is parsed at open, and a loop in any of them is refused (§4). No tool writes a looping tree |
| `password=` is accepted and has no effect | **archivey** | Dropped with `PASSWORD_ARGUMENT_UNUSED` — shared behaviour, not ISO's own |

## 6. Decisions

| Choice | Why | Rejected |
| --- | --- | --- |
| Read ISO 9660, Joliet and Rock Ridge with archivey's own parser (0.6.0) | `pycdlib` was written to author images. Reading damaged ones safely took about 1,500 lines of hooks on its private methods, a second parse of the raw directories, and a version floor for its loop check, and it still refused images Linux and 7-Zip open (a directory and a file with one name, damaged path tables or padding, an odd System Use entry). A parser shaped like `udf.py` parses each tree once under the budget, keeps each record's image offset for salvage, and needs no library. Its tree matches `pycdlib`'s on every image both open (differential tests, real images by URL). davi, 2026-11-19 and 2026-11-20; tracked internally for 0.6.0 | Keeping `pycdlib` behind its hooks; `libarchive` bindings, which are native code outside the defended surface |
| Pick one namespace per image, Rock Ridge then UDF then Joliet then plain | Rock Ridge carries the most: long names, POSIX metadata, links. UDF next: long Unicode names, permissions and owners, and on a Windows install image the only tree with the files. Ruled by davi, 2026-11-18 (decision card, thread "Add UDF reading to ISO images"). Reporting the choice lets a caller reason about fidelity | Merging the trees, which have different file sets; UDF or Joliet first, as Windows and 7-Zip do, which loses modes and links on a `genisoimage -R -udf` image |
| Read UDF with archivey's own parser | `pycdlib` could not open a UDF-only image, read one partition, and had no metadata partition; one parser, weighed by the budget as it reads (2026-11-18) | `pycdlib`'s UDF tree, which left Blu-ray discs out; a separate UDF format, which would split one disc image across two formats and two detections |
| Walk records, not names | A name that does not round-trip through a path lookup cost the whole listing, and a duplicated directory name re-walked its subtree | `pycdlib`'s `walk()` plus `get_record()` per name |
| Hide `rr_moved` by its contents | The name is a writer convention, and a real directory may carry it | Hiding by name |
| List old plain-ISO versions under their stored identifier, not current | Same shape as RAR file history, so extraction writes the newest and nothing is lost from the listing | Dropping old versions; listing all under one name |
| Read each extent of a multi-extent file where it is, joined; refuse overlapping extents | ECMA-119 does not require the extents to be back to back, and the kernel reads each section where it is. Maintainer, 2026-10-27, thread "Implement the plugin API" ("yes please", to joining per-extent views): this reverses the earlier call to read one run and refuse a gap, made when reading went through `pycdlib`'s inode; once reads became views of the source, the chained stream was a few lines. Reopen if an image needs overlapping extents | One run with a gap refused (the earlier call) |
| List the boot catalog as an ordinary file, read from its extent | It is a file in the tree, and 7-Zip lists it the same way; its bytes are on disc | Hiding it; synthesising 7-Zip's `[BOOT]` entries |
| `format_version` is `None` | ISO 9660 stores no level; `pycdlib`'s inference read 3 on nearly every image | Inferring a level |
| A System Use entry that does not parse ends its record's area, and only that record loses entries | One odd record otherwise costs every member, and zisofs is a valid image. Linux's isofs stops a record's area the same way | Refusing the image, as `pycdlib` did on any entry body it could not parse |
| Decode zisofs version 1 in archivey | It is zlib per block, in the stdlib, and seekable from the pointer table | Refusing zisofs members as unsupported. zisofs2 is not decoded: only `xorriso` writes it, and only when asked |
| `fallback_encoding` applies only to bytes that are not valid UTF-8 | The TAR PAX rule; a caller who passes a legacy encoding for one image still gets UTF-8 names right on the next | Applying `fallback_encoding` to every Rock Ridge name, which turns valid UTF-8 into mojibake |
| Without `fallback_encoding`, a non-UTF-8 Rock Ridge name takes its Joliet name when the ASCII runs line up | The Joliet tree usually holds the name converted correctly when the image was written; matching by extent plus the ASCII check never borrows another file's name | Escaping and leaving it to `fallback_encoding`, which needs the caller to know the charset; matching by position or by name, which the separate trees do not support |
| Refuse a looping directory tree in any tree, at open | The parser enters each directory extent once; a loop in a tree archivey does not list (Joliet, UDF) fails the whole open, where DR-2 would hand back the intact ISO 9660 tree. One flipped bit makes that shape. Reopen if a real producer writes a looping tree | Listing the intact tree with a diagnostic |
| `created` holds only a `TF` creation time | `created` never holds `st_ctime`; the attribute-change time goes to `ctime` | Falling back to the attribute-change time, as before PR #470 |
| Bytes after the image's end are `ARCHIVE_TRAILING_DATA`, and the end counts the partitions the MBR or GPT lists | Ruled by davitf, 2026-10-10 ("count partitions"). DR-3 reports bytes outside an archive. A hybrid installer image appends an EFI partition and a GPT backup header after the volume space (`xorriso -append_partition`, measured); they belong to the disk image, and a warning on every distro ISO would teach callers to ignore it. A GPT counts only when both its CRCs match, so damage in transfer, or `EFI PART` alone, widens nothing; a protective MBR entry (`0xEE`, often spanning the whole medium) is skipped. An MBR has no checksum, so a crafted MBR or a crafted valid GPT can cover appended bytes, but whoever writes the image can already hide them by declaring a larger volume space. A partition or backup header reaching past the end of the file still counts: a hybrid cut inside its EFI partition would otherwise report its own partition bytes. UEFI allows GPT entry sizes of 128 times a power of two, all accepted; the array read is bounded at 512 KiB | Ending the image at the volume space, as 7-Zip does (it warns on hybrid images); no check; trusting `EFI PART` without its CRCs |
| An image that ends before its volume space reports `ARCHIVE_EOF_MARKER_MISSING` at open and goes on; up to 150 missing blocks are silent while every listed file is whole; raw images, `.cue` sheets and UDF-only images are not checked | Ruled by davi, 2026-12-23, as part of the comparison of format guarantees: without it a partial download lists whole, and only a read of a lost file shows the cut. Isolyzer, the preservation tool for this check, also takes a file smaller than its volume space as incomplete. The 150 blocks are the padding mkisofs and genisoimage add and count in the volume space, because the end of a disc written track-at-once often cannot be read; a copy that lost only padding lost nothing, and `STRICT` should not refuse it. A data track of a mixed disc may declare the whole disc, which was not checked on real ones. Reopen if a real, whole image declares more than it holds | Refusing at open; no tolerance; checking the UDF partitions, which nobody has measured on real images |
| A file cut by the end of the image lists its declared length and fails its read at the cut | A partial download keeps every file before the cut readable, and the listing says what the file should hold | `size=None` for cut files; refusing at open when the volume space size exceeds the source, which also refuses the files that survived |
| An open that fails because a read ran into the end of a cut image is `TruncatedError`; a cut image is one whose volume space, or descriptor set, goes past the end of the file | TAR, RAR and 7z raise `TruncatedError` for a cut header, so a caller handling a partial download sees one type across formats (error-handling spec). A full-length image whose pointer runs past the end stays `CorruptionError`, since its own size says nothing is missing | `TruncatedError` for every read past the end of the file, which would label a wrong pointer in a whole image as a cut |

## 7. Open questions

- **Sparable and virtual UDF partitions.** Images of rewritable and incrementally
  written discs; refused today. A sparable partition reads as a physical one once its
  sparing table is applied, and a virtual one needs the Virtual Allocation Table read
  from the last written block.
- **What `raw_name` holds when a path borrows Joliet names.** ZIP follows the rule that
  `name` is `raw_name` decoded and normalized: a member named by its 0x7075 Unicode Path
  field gets those bytes as `raw_name` and keeps the header bytes in
  `extra["alternate_raw_name"]`. ISO does not yet. Its `raw_name` is a path of
  per-record names, and the Joliet fallback can borrow a single component, so taking
  each component "as stored" would mix UTF-16BE and Rock Ridge bytes in one value. The
  candidate fix is to make the whole path UTF-16BE whenever any component is borrowed,
  with the Rock Ridge path in `alternate_raw_name`. For now `raw_name` stays the Rock
  Ridge path bytes, a documented exception (maintainer, 2026-10-01).

## 8. Verify

```bash
./scripts/test.sh packages/archivey-disk-images/tests/test_iso9660_parser.py packages/archivey-disk-images/tests/test_iso.py \
    packages/archivey-disk-images/tests/test_iso_metadata_bounds.py packages/archivey-disk-images/tests/test_iso_raw_sectors.py packages/archivey-disk-images/tests/test_iso_udf.py \
    packages/archivey-disk-images/tests/test_iso_other_trees.py tests/test_corpus_sweep.py -k "iso or ISO or udf"
```

| Claim |
| --- |
| Detection by far magic; a bootable image is not taken by a probe; a short source falls through |
| Raw sector images refused by name, before the tree is parsed |
| A `.bin` of two or three data sessions lists its last session by path (with or without its `.cue`) and from a file object; sectors between sessions and a pregap in the file are skipped; one session costs two reads (`packages/archivey-disk-images/tests/test_iso_sessions.py`) |
| A `.bin` whose later volume the addresses do not place lists its first track and reports `ARCHIVE_UNREAD_SESSION`; so does a sheet with no `REM SESSION` over a disc whose addresses jump |
| Bytes after the volume space reported, zeros silent, strict refuses, 1 MiB bound; MBR and GPT partitions after the volume space (hand-built, and `xorriso` hybrids; `xorriso` is installed by `setup-dev-env.sh` and on the Linux `all` CI legs) are part of the image; a GPT with a bad CRC or out-of-range fields, a protective MBR entry, or an MBR without its signature widens nothing; a valid GPT partition reaching past the file (entry sizes 128, 1024, 4096) still counts, the test that fails if such a partition is dropped |
| Cost, seekable-only, write refused, password unused |
| Unknown System Use entries skipped; zisofs lists and reads decoded, seeks, refuses zisofs2 under `ZF` or `Z2` and a too-short entry (listing `UNKNOWN`) and damaged, over-long or unterminated blocks, and a member cut by the image end raises `TruncatedError`; a malformed entry costs its own member only, a cut symlink withholds its target, strict refuses |
| Names that are not UTF-8 take `fallback_encoding`, else their Joliet name when it lines up, and a relative link target follows the members it names; UTF-8 names ignore it; `raw_name` is the stored bytes |
| Namespace selection and metadata per namespace |
| Record walk: `/` in a name, duplicate names, cycles, `rr_moved`, a record without Rock Ridge or without `NM` |
| Device node is `OTHER`; plain versions keep the newest current; a directory keeps a `;N` suffix |
| `TF` long-form dates; `TF` wins over the record date |
| Boot catalog reads and extracts, and one declared past the image end reads short |
| Multi-extent size and data; a gap read around, overlapping extents refused, a cut extent never filled by a later one; a repeated identifier without the on-disc flag starts a member of its own, also after a real multi-extent file and when two records share an extent; a repeated superseded version stays not current; a directory and a file with one identifier both list, and so do an associated file and a file in either order |
| No interchange-level guess |
| A loop refused at open, in the primary and Joliet trees, and in the UDF walk |
| UDF tree counted against `max_members` and `max_metadata_bytes` at open, bridge and UDF-only |
| Namespace order Rock Ridge, UDF, Joliet, plain; a UDF tree in a sparable partition passed over for Joliet |
| UDF-only images detected by `BEA01` and read: File Entries and Extended File Entries, long allocation descriptors, a metadata partition, inline data, continued allocation extents, unrecorded extents, indirect entries, symlinks, a FIFO, permissions, owners, times; genisoimage bridge images and mkudffs file systems; a virtual partition refused |
| A UDF file only the ISO 9660 tree holds is reported when UDF is listed |
| Damaged UDF descriptors, extents shorter than the length, overlapping extents, cut UDF images |
| A path table past the image is not read, and one that fills `max_members` does not refuse an image; a `CE` area past its block is not read, for the record's own `CE` and a chained one, and one ending at the block end is read; a `CE` in the Joliet tree is not followed (`packages/archivey-disk-images/tests/test_iso_metadata_bounds.py`) |
| Directories that together claim more than the image refused before they are read; a large directory read a chunk at a time; small directories weighed by their records (`packages/archivey-disk-images/tests/test_iso9660_parser.py`); handles released on failure |
| Corrupt input is `CorruptionError`, and a 300-image bit-flip campaign raises nothing else; a source `OSError` is not translated |
| An image cut inside its descriptors, path tables, directories, System Use areas or the UDF structures read at open is `TruncatedError` at open; a UDF image cut after them opens |
| A cut image whose failing read started past its volume space is `CorruptionError`; a full-length image whose volume space size is damaged upwards reads as cut |
| Listing reads nothing after open |
| Concurrent reads under the lock |
| Cross-format equivalence (`basic`, `encoding`, `symlinks`, Rock Ridge and Joliet-only) |
| A truncated image lists declared sizes and raises `TruncatedError` at the cut, in the ISO 9660 and Joliet trees |

**Building fixtures.** The suite builds most images with `pycdlib`, a test-only
dependency now (`PyCdlib.new`, `add_fp`, `add_directory`, `add_symlink`,
`add_eltorito`), and shapes `pycdlib` will not write are made by patching bytes: the
multi-extent tests split one directory record into several (`_split_into_extents`), and
the zisofs tests replace a 26-byte `TF` entry with a 16-byte `ZF` and a 10-byte unknown
entry, over data built by `_zisofs`. To check against real producers, `genisoimage` and
`xorriso` install from the distribution (`apt-get install genisoimage xorriso`), and
`mkzftree` comes with genisoimage for zisofs. A file over 4 GiB needs no disk: make it
sparse with `truncate`, pipe `xorriso -as mkisofs -iso-level 3 -o -` into a writer that
seeks over zero blocks, and the image is sparse too. libarchive's ISO fixtures live in
`libarchive/test/*iso*.uu` (uuencoded, most also `.Z`-compressed); the suite reads them
only as nested `.Z` streams, not as ISO.

## 9. References

- ECMA-119 (ISO 9660), 4th edition: §8.4 Primary Volume Descriptor, §9.1 directory
  record (§9.1.6 file flags, bit 7 multi-extent), §7.5 file identifier and version, and
  the eight-level directory depth limit
- IEEE P1281 (SUSP) and P1282 (Rock Ridge, RRIP 1.12): `CE`, `NM`, `PX`, `TF`, `SL`, `CL`,
  `PL`, `RE`
- Joliet specification (Microsoft, 1995): the Supplementary Volume Descriptor escape
  sequences and UCS-2 names
- El Torito Bootable CD-ROM Format Specification 1.0: the boot catalog and its
  validation entry
- zisofs: the `ZF` entry, documented in the zisofs-tools and libisofs sources
- ECMA-167 3rd edition (the UDF volume and file structure) and OSTA UDF 2.60: the
  anchor, partition maps, the metadata partition, File Entries and File Identifiers
- [`pycdlib`](https://github.com/clalancette/pycdlib), the reader until 0.6.0 and the
  suite's image writer
- Specs: [`topics/detection.md`](../topics/detection.md)
- Code: `archivey_disk_images/iso.py` (reader, raw-sector refusal) ·
  `archivey_disk_images/iso9660.py` (the ISO 9660, Joliet and Rock Ridge parser) ·
  `archivey_disk_images/udf.py` (the UDF parser) · `archivey_disk_images/cd_sectors.py`
  (raw sectors) · `archivey_disk_images/cd_sessions.py` (sessions from sector addresses)
  · `archivey_disk_images/cue_sheet.py` (`.cue` sheets) · `internal/detection.py` (far
  magic)
- ECMA-130 §14: the sector header and its address in BCD minutes, seconds and frames
- Registers: [`threat-model.md`](../threat-model.md) O16 and the cycle finding
- Handbook: [`zip.md`](zip.md) · [`7z.md`](7z.md) · [`rar.md`](rar.md) (the file-history
  shape plain ISO versions borrow)
- User-facing: [`docs/formats.md`](../../docs/formats.md#iso-9660)
