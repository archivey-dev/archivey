# CAB

Current maintainer truth for Microsoft cabinets: what `makecab`, `gcab` and the Windows
packaging tools write. A cabinet keeps its file table at the start and its data in
folders, each one compressed stream, so archivey reads it from a source that can seek.
The reader is written against `archivey.formats` and ships in
[`archivey-package-formats`](../../packages/archivey-package-formats/README.md), as
RPM's does ([RPM](rpm.md) says what archivey itself keeps).

## At a glance

| | |
| --- | --- |
| Read | Yes. `archivey_package_formats/cab.py`, a `CabHandler` (`IndexedFormatHandler`) and a `CabReader` (`IndexedReader`), named by the package's `archivey-manifest.toml` |
| Write | **Not shipped**, for any format ([writing design](../investigations/archive-writing-design.md)) |
| Source | A file or a stream that can seek. Not a pipe: the file table points at folders anywhere in the file |
| Listing cost | From the index (the `CFFILE` table) |
| Access cost | `SOLID` when any folder is compressed, else `DIRECT` |
| Dependencies | archivey. MSZIP through stdlib `zlib`; LZX through the package's own `lzx_decoder.py`, in Python, or `archivey-speedups`' port of it when installed |
| Encryption | None in the format |
| Name encoding | Bytes. UTF-8 first, then `fallback_encoding`, then escaped, as in every format. The `_A_NAME_IS_UTF` attribute adds nothing: valid UTF-8 already wins |
| Checksums | A 32-bit XOR checksum per data block, over its stored bytes, two size fields and reserve area; 0 means none |
| Self-extracting | A cabinet inside a program, or behind other leading bytes, is found in the first 2 MiB ([§2.1](#a-cabinet-inside-a-program)) |
| Volumes | A set split over several cabinets reads as one archive, from any one path of it or from a list ([Set rules](#set-rules)) |
| Refuses | Quantum folders and unknown methods when a member is read; a pipe, with `StreamNotSeekableError` |
| Contract | [Guarantees](#guarantees) below, with the tests in §8. No OpenSpec spec |

Not here, though a reader might look for it: the header reserve area (where Authenticode
signatures of signed cabinets are placed from) is read only to find where a signature
sits, and the signature is not checked.

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The contract is these rows and the exact rules a row links to by name: [Member
order rules](#member-order-rules), [File layout rules](#file-layout-rules) and [Set
rules](#set-rules). A link to a section for its reasoning does not make that section
binding, so the rest of §2 and §6, which hold the longer reasoning and the rejected
alternatives, describe how the reader behaves today and may change, as does anything
else on this page. Rows also promised in the public docs (`docs/formats.md`, CAB) change
only together with that page. Behaviour every reader shares (the reader API, `format=`
spellings, detection, limits, invalid timestamps, how `verifiable` settles, extraction
rules) is not repeated here. The tests in the files §8 names explore each row's cases.

**Reading a cabinet**

| Guarantee | Why |
| --- | --- |
| Every listed member is a `FILE`, one for each file record. Its name is the stored name decoded, then with `\` turned into `/`, so a name in a double-byte code page such as cp932 stays whole | A cabinet stores paths, not folders, and has no directory or link entry, so extraction never makes one the cabinet chose. Turning `\` into `/` before decoding would split cp932 characters whose second byte is `0x5C` |
| A cabinet needs a source that can seek. A pipe raises `StreamNotSeekableError` at the open | The file table points at folders anywhere in the file (§1), so no forward-only pass exists. The caller learns at once that a copy to a file or a `BytesIO` is the fix |
| Stored, MSZIP and LZX folders (LZX windows 2^15 to 2^21 bytes) read with no optional dependency | These are the methods `makecab` and `gcab` write. Windows updates and installer payloads are read by tools that should not need an extra install |
| A set of cabinets reads as one archive, each member once, as the [Set rules](#set-rules) say. With a cabinet missing, the members of the ones there are listed, then the listing raises `TruncatedError` naming the missing one | `makecab` splits its output for disks and downloads, and a file cut between two cabinets is in neither alone. 7-Zip and cabextract join them too (DR-6). What is there stays readable (DR-2) |
| A cabinet stored inside a program, or after one, is found by detection and by `format=CAB`, when it starts in the first 2 MiB. When a file holds several, the archive is the one right after the program if there is one, else the first; bytes after it that are not the program's are reported as trailing data | Installers made with IExpress and WiX, and Microsoft's own, are programs with a cabinet in them, and 7-Zip opens them so (DR-6). A WiX bundle's payload is in a later cabinet than the one read, so the caller must hear that the file holds more (DR-3) |
| A Quantum member, or one of a method archivey does not know, is listed, and reading it raises `UnsupportedFeatureError` | A valid feature archivey cannot decode is not damage (DR-4). Listing the Quantum member lets a caller see what the cabinet holds and read the members of its other folders |
| `ArchiveInfo.is_solid` is true and the access cost is `SOLID` when any folder is compressed; otherwise the access cost is `DIRECT`. The listing comes from the file table | Reaching a member of a compressed folder decodes the folder from its start, so a caller who reads many members should read them in listed order. Callers choose between a pass and lookups by these values |
| `windows_attrs` is the record's attribute word without the cabinet-only bits `0x40` (`_A_EXEC`) and `0x80` (`_A_NAME_IS_UTF`) | In a Windows attribute mask those two bits mean `FILE_ATTRIBUTE_DEVICE` and `FILE_ATTRIBUTE_NORMAL`, so passing them on would give a wrong value (DR-1) |
| `ArchiveInfo.format_version` is `"major.minor"` from the header (`"1.3"` for every cabinet the known writers make) | It is the format's own version field, so a caller can report it |

**Member order and repeated names**

| Guarantee | Why |
| --- | --- |
| Members come in the order the [Member order rules](#member-order-rules) give: the table's order unless that order would decode a block twice. Reading the members in listed order, as `stream_members()` and `extract_all` do, decodes each block at most twice, and once when no name repeats | A table out of data order would otherwise make a pass decode a folder from its start for each member, a cost that grows with the square of the member count. Keeping table order whenever it costs nothing keeps the writer's order for every cabinet a known writer makes (§6) |
| A name stored twice, byte for byte, is reported with `MEMBER_NAME_DUPLICATE_UNEXPECTED` on each entry after the first in the table, and `DiagnosticPolicy.STRICT` refuses the cabinet. Two stored names that are one only after normalization (`.\a` and `.\.\a`) are an ordinary `MEMBER_NAME_DUPLICATE`. Either way, the entry the table lists last is the current one | A cabinet has no append or update, so a name listed twice has no meaning in the format, and is most often a sign of a crafted or damaged table. A known writer lists one file under two spellings (§6). The last entry wins as it does in every format that can repeat a name (§6) |

**Checksums and the file table**

| Guarantee | Why |
| --- | --- |
| Each data block's checksum, when not 0, is checked as the block is read, and a mismatch raises `CorruptionError`. When the whole file table reads, a member read to its end is `Verification.CHECKSUM` when every block from its folder's start through its last byte has a checksum, else `LENGTH`, and the listing gives `verifiable == CHECKSUM` for each non-empty member of a stored, MSZIP or LZX folder. When it does not, [File layout rules](#file-layout-rules) rule 2 applies | Bytes that differ from what the writer checksummed must not pass as the member (DR-1). An LZX member depends on the decoder history of every earlier block in its folder, so a block with no checksum before the member leaves damage unchecked |
| The file records must lay each folder's files out exactly, as the [File layout rules](#file-layout-rules) say. A cabinet that breaks them raises `CorruptionError` | No checksum covers a file record. A moved offset would make a member read other bytes of its folder, which pass every block checksum, so the layout is the only check that a member's bytes are its own (DR-1) |

**Damage and limits**

| Guarantee | Why |
| --- | --- |
| A damaged or cut folder fails only the members whose bytes reach the damage: the members before it in the folder still read. A cut cabinet raises `TruncatedError` for what the cut removes | A caller keeps every intact member (DR-2) |
| Bytes after the end the header declares are reported as `ARCHIVE_TRAILING_DATA` when one of the first 1 MiB is not zero, and `DiagnosticPolicy.STRICT` refuses the cabinet. The signature of a signed cabinet is not counted, nor is what follows a cabinet inside a program and belongs to the program: the rest of its sections and its certificate table. Bytes after the program are counted, apart from that table | Something was appended to the cabinet, or it was cut out of a larger file, and the caller should hear of it (DR-3). Signed cabinets are ordinary, so they must open under `STRICT` |
| LZX streams decode as libmspack's `lzxd.c` decodes them (what cabextract reads), and one that `lzxd.c` refuses raises `CorruptionError` or `TruncatedError`. The one exception: a tree that overfills its code space with a code longer than `lzxd.c`'s first table level is refused, where `lzxd.c` decodes on | No other LZX reference is widely available, so agreeing with it is how a cabinet reads the same everywhere (DR-6). Past such a tree `lzxd.c`'s output is wrong, and no encoder writes one (§2.3) |
| The block tables the reader keeps count against `ListingLimits.max_metadata_bytes` as they are read, and an LZX window larger than `DecoderLimits.max_decoder_memory` raises `ResourceLimitError` before a member of its folder opens | Folders may all name one run of block headers, so a small cabinet could otherwise ask for unbounded memory. Both costs need a public limit a caller can raise (DR-9) |

## 1. Shape

From the Microsoft Cabinet Format specification (MS-CAB) and libmspack's `cabd.c`:

- **`CFHEADER`**, 36 bytes: `MSCF`, four reserved zero bytes, the cabinet size, the offset
  of the first `CFFILE`, version 1.3, the folder and file counts, flags and set fields.
  With flag 4, three reserve sizes and a header reserve area follow; with flags 1 and 2,
  the names of the previous and next cabinets in a set.
- **`CFFOLDER`** per folder: where its first data block starts, how many blocks, and the
  compression type (low nibble the method, bits 8-12 the LZX window or Quantum level),
  then the folder reserve.
- **`CFFILE`** per file, at `coffFiles`: size, offset in its folder's output, folder index
  (`0xFFFD`-`0xFFFF` continue a file across cabinets), DOS date and time, attributes, then
  a NUL-terminated name with `\` separators. Two attribute bits are the cabinet's own
  (`_A_EXEC`, `_A_NAME_IS_UTF`); the **Reading a cabinet** rows of Guarantees say what
  that means for the member.
- **`CFDATA`** blocks per folder: checksum, stored size, decoded size (at most 32 KiB),
  the data reserve, then the stored bytes. The checksum covers all of it from the stored
  size on, as MS-CAB says and 7-Zip, libarchive and Wine do; libmspack leaves the
  reserve out, so it refuses a cabinet whose reserve bytes are not zero. A decoded size
  of 0 marks a block split across cabinets: the first data block of the folder in the
  next cabinet holds the rest of its stored bytes and the decoded size of the whole.
  Each piece has its own checksum. archivey raises `CorruptionError` for such a block
  anywhere but at the end of a folder that goes on in another cabinet, and for one over
  the size limits. As in libmspack, which reads each header only
  when it needs that block, the error comes when a read reaches the block: the members
  before it still read.

The methods are 0 stored, 1 MSZIP, 2 Quantum and 3 LZX.

- **MSZIP:** each block is `CK` and a complete raw deflate stream, which may reference the
  previous block's output as its dictionary (`zlib.decompressobj(-15, zdict=…)`).
- **LZX:** one bit stream across all the folder's blocks (16-bit little-endian words, most
  significant bit first), in 32 KiB frames that realign to a word; Huffman trees whose code
  lengths are sent as deltas from the previous block's; three repeated offsets; verbatim,
  aligned-offset and uncompressed blocks; an optional x86 `E8` call translation. The
  window is 2^15 to 2^21 bytes; no reset interval in a cabinet.

## 2. The pipeline here

### 2.1 Identify

`MSCF\0\0\0\0` at offset 0 is exact magic (`file` uses the same eight bytes). The
extension is `.cab`.

#### A cabinet inside a program

Three layouts, each checked on a Microsoft installer (December 2026, archivey's members
against 7-Zip's):

| Installer | Where the cabinet is | What follows it |
| --- | --- | --- |
| IExpress (the DirectX web setup, Visual C++ 2005) | A resource named `CABINET` in `.rsrc`, about 60 KB in | More resources, the certificate |
| Microsoft's update packages (Visual C++ 2008, 2010) | `.rsrc`, after the last resource and in none | A 4-byte checksum, zeros, the certificate |
| A WiX bundle (Visual C++ 2022) | Right after the program: the setup screens | The payload's cabinet, the certificate |

Detection's stub scan finds it (`hint_checks.cabinet_header`, which core runs whether or
not the package is installed, [prefixed archives](../topics/prefixed-archives.md)), and
archivey runs the same scan for a forced `format=`. When that finds none and the file
starts with `MSCF`, a forced open reads from byte 0: a cabinet whose reserved field is
not zero, which detection does not take. No checksum covers a cabinet's header, so the
check is on its fields: version 1.3, a folder and a file at least, the first record of
each inside the size the header gives, and a file name. A cabinet cut after the name of
its first file is taken, since its table comes first and lists; one cut before that is
not found by detection. The bytes after the cabinet are the program's when
`ProgramResources` says so. The trailing-data check then goes on after the program, so
bytes appended to an installer are reported; its certificate table is not.

A WiX bundle's payload cabinets are not joined to the first one: the program's own
`.wixburn` section says where each is, and archivey does not read it, as 7-Zip does not.
The trailing-data report tells the caller.

### 2.2 Open and list

`CabReader.__init__` reads the header, skips the reserve area and reads the folder
records, and does the same for each further cabinet of a set ([Set rules](#set-rules)).
`iter_members` then reads the file table from `coffFiles`, 64 KiB at a
time: each record, then a name that must end within 256 bytes and not be empty, as
`cabd.c`'s `cabd_read_string` requires. A folder index past the folders, or one of the
"continued" values in a cabinet that is not in a set, is `CorruptionError`. The name's
`\` become `/` after decoding, so a code page whose second byte can be `0x5C` (cp932)
stays whole. `modified` is the DOS date and time, naive, as in every format that stores
DOS times; an invalid one gives `None` with `MEMBER_TIMESTAMP_INVALID`.
`compression` is `STORED`, `DEFLATE` (MSZIP), `LZX` or `QUANTUM`. The other fields
follow the **Reading a cabinet** rows of [Guarantees](#guarantees).

The member order is set by the [Member order rules](#member-order-rules) below. To apply
rule 1, `iter_members` reads the whole table before the first member comes (at most 65
535 records, each read once from the table; the peak memory this adds is in
[CAB measurements](../investigations/cab-measurements.md)) and replays the kept decoder
(§2.3) over it (`_decodes_twice`). When a table that
lists one name twice is sorted, the entries a later record supersedes come first, in
data order, and then the others, in data order, which meets rule 3 and keeps each block
to two decodes; §6 says why. A damaged table yields
the members before the damage, sorted by the same rules, then the error: one
bad record at the end of a crafted table does not turn the sort off.

#### Set rules

**This subsection is part of the guarantee** on sets ([Guarantees](#guarantees)): each
numbered rule is a promise, and a change to one needs the decision a Guarantees row
needs. This is the one place that lists the conditions.

1. A path ending in `.cab` whose header has the `PREV` or `NEXT` flag finds its set in
   its own folder. Each header gives the file name of the next cabinet and of an earlier
   one. Only the last component of such a name is used, whatever its case, and the file
   counts when it is a cabinet with the same set id, in the place its header claims.
   A file found this way that is a symbolic link raises `OpenError`, as for every volume
   set. `ArchiveyConfig(discover_volumes=False)` turns the search off.
2. Cabinets whose files were renamed are not found, and are read from a list, in order.
   So is a remote set. A list out of order, or with a cabinet of another set, raises
   `CorruptionError` at the open. Zeros between two cabinets are passed over, and so is
   a cabinet's signature; other bytes before a signature are reported as
   `ARCHIVE_TRAILING_DATA`.
3. The last folder of a cabinet goes on as the first folder of the next one when a file
   of either is marked as crossing over. A file that crosses is in the table of each
   cabinet it touches and is listed once, where it first comes.
4. With cabinets missing, every file in the tables there is listed, then the listing
   raises `TruncatedError` naming the cabinet next to the gap. A file whose folder
   starts in a missing cabinet raises `TruncatedError` when read, and so does one whose
   data runs into a missing cabinet. A file with all of its folder's blocks up to its
   end there reads.

`volumes.py`'s `_cab_set` finds the files and the reader gets them back to back, as for
ARJ. `CabReader._join` then makes one `_Folder` of the parts, and the block table makes
one block of a split block's pieces. The name of the earlier cabinet is of the one where
the file continued into this cabinet starts, which can be several back (MS-CAB,
`szCabinetPrev`), so `_cab_set` goes back by it and then forward again.

#### Member order rules

**This subsection is part of the guarantee** on member order
([Guarantees](#guarantees)): each numbered rule is a promise, and a change to one needs
the decision a Guarantees row needs. This is the one place that lists the conditions; §6
gives the reasons.

1. The members come in the order of the file table when reading them in that order
   decodes no block of a compressed folder twice. The reader keeps one folder stream
   (§2.3). A member goes on from it only when it is in the same folder and starts at or
   after where the kept stream stopped; any other non-empty member of a folder
   archivey reads takes the kept stream's place, a member of a stored folder included,
   so a stored member between two members of one compressed folder makes the second
   start that folder again. An empty member, and one whose folder archivey refuses to
   read (Quantum, an unknown method, an LZX window out of range), opens no stream and
   leaves the kept one in place.
2. Otherwise they come sorted by folder index and then by offset in the folder, except
   as rule 3 allows.
3. When the table lists a name twice and is sorted, the entry the table lists last
   still comes after every entry with its name, so it stays the current one. Reading
   the sorted members in order decodes each block at most twice. Where the entries it
   supersedes go is not promised beyond that.

### 2.3 Member data

The first open of a member in a folder reads that folder's `CFDATA` headers (one 8-byte
read per block, seeking past the data) into a block table: where each block's bytes are
and where its output starts. A block over 38 912 stored or 32 768 decoded bytes
(`CAB_INPUTMAX`, `CAB_BLOCKMAX`) is `CorruptionError`. A cabinet cut before the last header
keeps the blocks it has, so a file in them still reads. The tables are kept for the
reader's life and weighed against `max_metadata_bytes` as they are read (256 bytes a
block, about twice what one measures): folders may all name the same run of block
headers, so without the weighing a 2.5 MB cabinet could ask for hundreds of GiB of them.

A member's stream reads its folder's output from its offset. Stored folders start at the
block holding the offset and skip whole blocks unread. MSZIP and LZX start at the folder's
first block. Each block's checksum, when not 0, is checked as the block is read. MSZIP
must end its deflate stream with exactly the decoded size. LZX decodes 32 KiB frames,
the last one up to the folder's total, whatever size each block says.

When a member stream closes, the reader keeps its folder decoder; the next member of the
same folder, at or after where that one stopped, continues from it. Any other member of a
compressed folder decodes the folder again from its first block. Writers list files in
data order, so `stream_members()` and `extract_all` decode each folder once; other
tables are sorted first ([Member order rules](#member-order-rules)). Only one decoder is
kept: memory stays at one LZX window (at most 2 MiB), and the window is checked against
`max_decoder_memory` before a member of the folder opens. A member of
size 0 reads as empty and decodes nothing.

Which members end at `Verification.CHECKSUM`, and what the listing estimates, is the
checksum row of [Guarantees](#guarantees). The first open of a member reads its folder's
block table, so that is where an estimate of `CHECKSUM` settles at `LENGTH`.

The block checksums cover the folder's bytes, not the file table: nothing checks a
`CFFILE` record's offset or size. A damaged offset would make a file read other bytes of
its folder, which pass every block checksum. So the reader checks the layout against the
[File layout rules](#file-layout-rules): rules 1 and 2 at open (`_check_file_layout`),
and rule 3 when a folder's block table is read. Every writer lays a folder's files back
to back from byte 0, in some order, so no cabinet a writer makes breaks them. cabextract
checks none of them. The check is its own step so that a salvage read can skip it later
and return the members marked damaged.

#### File layout rules

**This subsection is part of the guarantee** on the file table
([Guarantees](#guarantees)): each numbered rule is a promise, and a change to one needs
the decision a Guarantees row needs. This is the one place that lists the conditions.

1. The non-empty files of a folder, sorted by offset, start at byte 0 and each starts
   where the one before ends. A gap or an overlap raises `CorruptionError` at the open,
   for the whole cabinet: the damage does not show which record is wrong (maintainer
   ruling, 2026-11-11). An empty file may sit at any offset.
2. When the file table ends early or holds a bad record, the listing raises at that
   record, after the members before it. Those records are still refused for an overlap,
   which no later record can undo. A gap is not judged, since a record past the bad one
   could fill it, and the members before the bad record are listed (`verifiable`) and
   read at `LENGTH`, not `CHECKSUM`: nothing vouched for their offsets.
3. The last file of a folder must end where the folder's decoded output ends. When it
   ends before, reading a member of that folder raises `CorruptionError`. Rule 2's
   members are not judged by this rule either.

#### The LZX decoder

`lzx_decoder.py` follows libmspack's `lzxd.c` wherever the format leaves a choice, so the
two agree on every stream but one kind; its docstring lists those choices (code-length
runs that spill past their range, code lengths a delta wraps out of range, which trees may
be empty, matches that cross a frame or reach before the start, the E8 limits). The
exception: a tree whose codes no longer than `lzxd.c`'s first table level (6 bits for the
pretree, 7 for the aligned tree, 12 for the others) already fill the code space, and that
also has a code longer than that level, is refused as overfull. `lzxd.c` stops building
once the first level is full and never sees the longer code, so cabextract decodes on, but
no encoder writes such a tree and the bytes after it come out wrong (maintainer ruling,
2026-11-10). Each tree decodes through a two-level table: a root as wide as the longest
code, at most 10 bits, and a sub-table under each root entry whose codes are longer. A
block may be empty and still carry up to six trees, so a table's cost follows its tree: a
stream of nothing but block headers, with the deepest pretrees the format allows, decodes
several times faster than with one 65 536-entry table per tree ([CAB
measurements](../investigations/cab-measurements.md)). No byte comes out, so
`ExtractionLimits` does not see it (threat model, §No CPU or wall-clock bound). Past the
end of the input come two zero bytes, as in `lzxd.c`, and the decoder refuses a stream
(`TruncatedError`) that `lzxd.c` would *read* further for. That counts its look-ahead,
not just the bits the stream uses: 16 bits ahead of each Huffman symbol, and one more
word to realign at the end of a frame. So a stream whose last frame ends inside the zero
bytes can still be refused. Stored bytes may read the two zero bytes too: in a folder
without block checksums, an uncompressed block up to 2 bytes short decodes with zeros
for the missing bytes, as cabextract 1.11 does, and 3 bytes short is refused. Its speed
is in [CAB measurements](../investigations/cab-measurements.md).

The reader asks `ReaderContext.speedup("lzx")` for archivey-speedups' Rust port of this
decoder, which it gets when that is installed and allowed (in the decoder child under
`NATIVE_DECODERS`). Otherwise it uses `lzx_decoder.Decompressor`, the Python twin with
the same API, which runs `LzxDecoder` in push mode. Both take input pushed to them and
keep their place when it runs out inside a frame, so `_FolderStream._lzx_frame` gives
the decoder the next block only when it has used all it was given, where the pull
decoder would ask for it. A block whose checksum fails raises from the same frame with
either. The tests compare the two on clean, cut and damaged cabinets.

### 2.4 Extract

Nothing here is format-specific.

### 2.5 Write

Not shipped.

## 3. In the wild

- **Microsoft's `makecab`** writes stored, MSZIP and LZX cabinets, and lists files in
  data order.
- **Signed cabinets** (Windows updates such as `wsusscn2.cab`) have an Authenticode
  signature after the cabinet, and a header field that says where (§6).
- **Cabinet sets** are one archive cut over several files, as on install disks ([Set
  rules](#set-rules)).
- **Installers** hold a cabinet inside a program ([three
  layouts](#a-cabinet-inside-a-program)). Microsoft's Visual C++ 2010 one lists a name
  twice (§6).
- **Reserve areas that are not zero.** libmspack leaves them out of the block checksum
  and so refuses such a cabinet. MS-CAB, 7-Zip, libarchive, Wine and archivey count them
  (§1).

## 4. Threat surface

Names, sizes and counts are archive-controlled, as in any format, and go through the
shared limits and extraction rules ([`threat-model.md`](../threat-model.md)). What is
CAB's own:

- **A file table in the wrong order** would decode a folder once for each member. The
  members are sorted then ([Member order rules](#member-order-rules)).
- **A header names other files,** the rest of its set. Only the last component of such a
  name is used, the file must be a cabinet of the same set, and a symbolic link is
  refused ([Set rules](#set-rules)).
- **Many folders can name one run of data blocks,** so their block tables are weighed
  against `max_metadata_bytes` (§2.3).
- **Nothing checks the file table.** A changed offset would give another file's bytes
  with every checksum right, so the layout is checked ([File layout
  rules](#file-layout-rules)).
- **LZX blocks with no output** cost up to six tables each and the ratio limits do not
  see them (§2.3; threat model, §No CPU or wall-clock bound).

## 5. Sharp edges

| What you see | Where | More |
| --- | --- | --- |
| A set whose files were renamed is not found | **format** | Each cabinet names the next one. Pass a list, in order ([Set rules](#set-rules)) |
| A WiX bundle lists only its first cabinet, with `ARCHIVE_TRAILING_DATA` | **archivey** | The program's own table says where the others are, and it is not read ([§2.1](#a-cabinet-inside-a-program)) |
| A member lists as `QUANTUM` and cannot be read | **archivey** | Quantum is not decoded |
| The listing is not in the order of the file table | **archivey** | Only where that order would decode a block twice ([Member order rules](#member-order-rules)) |
| A cabinet with a gap between two files is refused whole | **archivey** | Nothing shows which record is wrong; cabextract does not check ([File layout rules](#file-layout-rules)) |
| One damaged block fails every later file of its folder | **format** | A compressed folder is one stream |
| A signed cabinet opens with no word about the signature | **archivey** | It is not checked (At a glance) |

## 6. Decisions

- **Data order over table order, only when table order would decode a block twice.**
  The maintainer's call (2026-11-08), the same rule as for SquashFS fragments
  ([SquashFS §6](squashfs.md#6-decisions)). A file table in reverse data order made
  `stream_members()` and `extract_all` decode the folder from its start for each
  member, so the cost grew with the square of the member count; sorted, a reversed table
  reads as fast as a forward one ([CAB
  measurements](../investigations/cab-measurements.md)). Table order is kept whenever
  the replay of the one kept decoder says each block decodes once, which is every
  cabinet whose writer lists files in data order, and any table that keeps each
  compressed folder's members together and in order, whatever the order of the folders.
  Like SquashFS, the order changes for `members()` too: there is one member order, and
  it is the one the stream pass reads. A cabinet that lists a name twice is sorted too:
  see the next decision. Rejected: keeping more than one decoder (a crafted table
  interleaves one folder more), and sorting every table (it changes the order of
  cabinets that read well as they are). 7z needs no such rule: its parser assigns a
  folder's members in data order. Reopen if a writer is found whose table order matters
  to its users and still decodes a block twice.

- **A name listed twice: the entry listed last stays current, and the sort stays on.**
  The maintainer's call (2026-11-08), on round 1 of the review of this order, is that
  the entry the table lists last is the current one. Until 2026-11-17 the reader kept
  table order for such a cabinet to honour it, and paid for that: a crafted table that
  repeats one name and is out of data order decoded its folder again for each member
  (found in a sweep of the reader; [CAB
  measurements](../investigations/cab-measurements.md)). Now the table is sorted in two
  groups (§2.2). The entry the table lists last comes after every entry it supersedes,
  so the generic last-entry-wins rule picks it, and each block decodes at most twice.
  With three or more copies of a name, the superseded copies come in data order among
  themselves, not table order, so the generic `MEMBER_NAME_DUPLICATE` (walk order) can
  land on another superseded copy than `MEMBER_NAME_DUPLICATE_UNEXPECTED` (table order);
  the current copy carries both. Ordering the first group by table position was
  rejected: one name repeated many times would bring back a decode per member. The
  listing order of such a cabinet changes; one known writer makes one (next decision).
  Rejected: keeping table order (the cost above), plain data order (another entry
  becomes current), and marking the superseded entries not current in the reader (the
  generic `MEMBER_NAME_DUPLICATE` then stops, since it compares only current members).
  The one known writer that repeats a name stores the same bytes under both spellings,
  so either entry is right there. Reopen if a writer is found whose copies differ.

- **Bytes after the cabinet are reported, a signature is not.** The maintainer's call
  (davi, 2026-12-23), so that CAB follows DR-3 as ZIP, 7z, RAR, TAR and ISO do. A signed
  cabinet has a 20-byte header reserve area holding the marker `0x00100000`, the offset
  of the signature and its length (osslsigncode's `cab.c`; checked on Microsoft's
  `wsusscn2.cab`), and the signature follows `cbCabinet`. The reader skips exactly that
  span, so bytes before or after the signature are still reported. Rejected: skipping
  everything after a signed cabinet, which would hide what is appended to one.
  `cbCabinet` is otherwise used only to find the next cabinet of a set, so it is checked
  where a wrong one would mislead: past the end of the file, or before a non-zero byte.
  The end is then that of the last folder's data blocks. A `cbCabinet` that is too large
  but inside the file is believed: finding it wrong would read every block header of the
  folder on each listing.
- **A set is found by the names in its headers.** The maintainer's call to read sets is
  of 2026-12-23. Until then a cabinet of a set was refused at the open. `makecab` lets
  the author name each cabinet freely, so no pattern in the names finds the others, and
  the headers do. The names come from the archive, so they pick only among the files of
  the same folder, and only a cabinet of the same set. Rejected: guessing from numbers
  in the names when no file has the name in the header, since nothing then says which
  file is meant; the caller's list says it.
- **A name stored twice is reported as unexpected, and `STRICT` refuses it.** The
  maintainer's call (davi, 2026-11-11; narrowed to names stored with the same bytes on
  2026-12-23). A cabinet has no append, update or file versions, so a repeat has no
  meaning in it, unlike TAR (`tar -r`) or cabal sdists, where the generic
  `MEMBER_NAME_DUPLICATE` stays advisory and out of `STRICT`. The reader compares the
  stored bytes of each name with the earlier ones (`CabReader._repeated_names`) and
  reports `MEMBER_NAME_DUPLICATE_UNEXPECTED` on each later entry, as the **Member order
  and repeated names** rows of Guarantees say. That code is in
  `ARCHIVE_INTEGRITY_CODES`, which is how `STRICT` comes to refuse the cabinet; the
  default policy lists it. Each such entry also reports `MEMBER_NAME_DUPLICATE`, from
  the check every format runs: accepted, since that code carries the earlier member's id
  and a caller who already raises on it keeps working.
  `MEMBER_NAME_DUPLICATE_UNEXPECTED` is not CAB's own: XAR reports it too. Rejected:
  dropping the generic report for CAB (its spec says every format reports it), and
  putting `MEMBER_NAME_DUPLICATE` itself in `STRICT` (that refuses appended tarballs).
  Until 2026-12-23 the names were compared after normalization, since no writer was
  known to repeat one. Microsoft's Visual C++ 2010 installer does: it lists
  `.\.\.\UiInfo.xml` and `.\.\.\.\UiInfo.xml`, with the same data, and `STRICT` refused
  it. Such a pair still reports `MEMBER_NAME_DUPLICATE`.

## 7. Open questions

None are open. The first two decisions of §6 say what would reopen them.

## 8. Verify

```bash
./scripts/test.sh packages/archivey-package-formats/tests/test_cab.py \
    packages/archivey-package-formats/tests/test_cab_sets.py \
    packages/archivey-package-formats/tests/test_cab_sfx.py tests/test_kernels.py
```

`test_cab_sets.py` is for sets, which `7z` reads too, and `test_cab_sfx.py` for a
cabinet inside a program.

Cabinets are written at test time by `tests/cab_util.py`, which holds the only LZX
encoder available here, since no Linux tool writes LZX: greedy matching, the repeated
offsets, all three block types, the E8 translation, and code-length runs. `cabextract`
reads every cabinet the tests write, checked whenever it is installed, so the decoder is
not checked only against its own reading. `tests/fixtures/external/cab_libarchive/`
holds four cabinets from libarchive's test suite, written by `makecab.exe`: stored,
MSZIP, LZX and a cp932 name.

## 9. References

- The Microsoft Cabinet Format specification (MS-CAB).
- libmspack: `cabd.c` and `lzxd.c`. osslsigncode's `cab.c`, for the signature.
- [CAB measurements](../investigations/cab-measurements.md).
