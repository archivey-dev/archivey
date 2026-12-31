# ARJ

Current maintainer truth for ARJ: what ARJ for DOS (Robert Jung, 1990 to 2002), ARJ32 and
ARJ for Unix (open-source ARJ 3.x, the `arj` package in Debian and Ubuntu) write. An ARJ
archive is a run of headers, each followed by its member's data, ended by an empty
header. There is no index, and each member is compressed on its own. The reader is
written against `archivey.formats` and ships in
[`archivey-legacy-formats`](../../packages/archivey-legacy-formats/README.md) with
LHA's, a package of archivey's own that `[recommended]` installs. Without it archivey
still recognises an ARJ archive, behind a self-extracting stub too, and refuses it with
`pip install archivey-legacy-formats`.

## At a glance

| | |
| --- | --- |
| Read | Yes. `archivey_legacy_formats/arj.py`, an `ArjHandler` (`IndexedFormatHandler`) and an `ArjReader` (`IndexedReader`), named by the package's `archivey-manifest.toml` |
| Write | **Not shipped.** archivey writes ZIP, TAR and some single-file formats ([`topics/writing.md`](../topics/writing.md)) |
| Source | A file or a stream that can seek, from its start or behind a self-extracting stub (§2.1). Not a pipe, for now: the listing seeks past each member's data to the next header |
| Listing cost | Header by header, one read per header and a seek past the data |
| Access cost | `DIRECT`: each member is its own stream |
| Dependencies | None but archivey. Methods 1 to 3 through `lzh_decoder.py` (LHA's decoder), method 4 through `arj_fast_decoder.py`, both archivey's own, in Python; with archivey-speedups, its `lzh` kernel (`speedup("lzh")`, `"arj"` and `"arj4"`) decodes the same bytes in Rust |
| Encryption | "Garbling" (`-g`): listed with `is_encrypted`, read with `password=` (§2.3). ARJ's later GOST cipher (encryption version 2 and later) is refused when read |
| Name encoding | Bytes. UTF-8 first, then `fallback_encoding` (DOS archives are usually cp437 or cp866), then escaped, as in every format |
| Checksums | A CRC-32 of each basic header and each extended header, checked when it is read; a CRC-32 of each member's data, checked by the read |
| Volume sets | `.arj`, `.a01` … found beside the path, or given as a list (§2.2) |
| Refuses | GOST-encrypted members, when read; methods past 4, when read; a pipe, with `StreamNotSeekableError` |
| Contract | [Guarantees](#guarantees) below, with the tests §8 names |

Not here, though a reader might look for it: ARJ's security envelope is not checked,
only skipped (§2.2); chapter archives (backups that keep several versions of a file) get
no special handling, and their chapter labels list as `OTHER`.

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The contract is these rows and the exact rules a row links to by name: today
those are [Password rules](#password-rules) and [Volume rules](#volume-rules). A link to
a section for its reasoning does not make that section binding, so the rest of this page
describes how the reader behaves today and may change. Rows also promised in the public
docs (`docs/formats.md`, ARJ, and its pipe and self-extracting sections) change only
together with that page. Behaviour every reader shares (the reader API, `format=`
spellings, detection and its self-extractor scan, `fallback_encoding`, limits,
extraction rules, how passwords and providers are asked, `MEMBER_DATA_IGNORED`) is not
repeated here. The tests in the files §8 names explore each row's cases.

**Reading an archive**

| Guarantee | Why |
| --- | --- |
| The listing has one member per header after the main header, in the order the headers sit in the file, up to the end header or the end of the file. Only a member split across volumes has several headers, one for each part ([Volume rules](#volume-rules)) | The format has no index, so the file's order is the only order a member has |
| Members stored or compressed with methods 1 to 4 are read, with no dependency but `archivey-legacy-formats` | These are all the methods ARJ writes. Archivey has its own decoders for them (§2.3) |
| A member of another method, and a garbled one in an archive that names ARJ's GOST cipher (encryption version 2 or later) are listed like any other. Reading one raises `UnsupportedFeatureError` | The caller sees the whole archive and can tell "needs another tool" from damage (DR-4) |
| An archive is read from a file or a stream that can seek. `open_pipe()` raises `StreamNotSeekableError` at the open | Not a limit of the format: each header gives its member's stored size. The reader's listing seeks past each member's data, and the public docs tell callers to copy the source first. Reading from a pipe later would relax this row, not break a caller |
| Without `archivey-legacy-formats`, an ARJ archive is detected the same, behind a stub too, and opening it raises `PackageNotInstalledError` with `pip install archivey-legacy-formats` | The caller learns what the file is and what to install, not that archivey knows no such format |
| The reported costs follow the shared cost model. Today: `REQUIRES_SCANNING` listing (one header at a time) and `DIRECT` access | Callers choose between a pass and lookups by these values (DR-10). Each member is compressed on its own, so reaching one never decodes another |
| An archive behind a self-extracting stub is read from its main header. `60 EA` in the stub's own bytes is not taken for it: the archive starts where a whole main header does, with every CRC-32 right | The public docs list ARJ's own self-extractors. Any program can hold those two bytes, so the header's CRC-32 has to tell the archive from them (§2.1) |

**Names and metadata**

| Guarantee | Why |
| --- | --- |
| `\` in a stored name becomes `/` when the header's host is MS-DOS, OS/2 or Windows, and is kept for any other host. It is found after the name is decoded, so a `fallback_encoding="cp932"` character whose second byte is `0x5C` stays whole | Those hosts write `\` between the parts of a path. On Unix it is an ordinary character of a name |
| File types 0 (binary) and 1 (text) are `FILE`, with the bytes as stored, and 3 is `DIRECTORY`. Type 6 with a Unix special header (`U`) is a `SYMLINK` or `HARDLINK` with its target, or `OTHER` for a FIFO or a device. Volume labels (4), chapter labels (5) and type 6 without that header are `OTHER` | The type comes from the field the format uses for it (DR-25). A label or a device has no contents to deliver, and listing it hides nothing |
| `modified` is a Unix time in UTC when the host is Unix or NeXT, and a naive DOS time for any other host. `accessed` and `created` follow the same rule when the header has them | ARJ for Unix stores Unix times in the fields where DOS versions store local time with no zone (DR-5) |
| `mode` is set when the host is Unix or NeXT, and `windows_attrs` for any other host. `create_system` is the system the host byte names, `UNKNOWN` for one archivey does not map | The same header field holds a Unix mode or DOS attributes, and only the host byte says which. Callers read them where every format puts them (DR-5) |
| `extra["arj.method"]` and `extra["arj.file_type"]` are set on every member | The method says why a member cannot be read, and the file type tells a text file or a label from the other members of its type. The keys are documented in `MemberExtra` |

**Checksums and damage**

| Guarantee | Why |
| --- | --- |
| The CRC-32 of each basic header and each extended header is checked when the header is read. A mismatch raises `CorruptionError` for a main header: at the open for the first one, and when the listing reaches it for a later volume's. The next row says what one in a member's header does | Nothing after a main header can be placed without it, so its damage ends the reading there (DR-1) |
| A member header that fails only a CRC-32 (its own or an extended header's) is read from its fields, and the listing goes on where its stored size points when a header that passes its own checks is there, or the end header. The member is listed, each read of it reports `MEMBER_HEADER_DAMAGED`, and the listing ends in `CorruptionError` naming the first such header. When nothing there confirms the size, the listing raises at the damaged header | One damaged byte in a header should not cost the members after it (DR-2; maintainer, 2026-12-23): LHA, TAR and RAR resume the same way (DR-5). The header after it confirms the size, and the member's own CRC-32 still checks its data, but nothing checks its name, type or times, so each read reports it and `STRICT` refuses that member alone |
| `CorruptionError` is also raised for a header that does not start with `60 EA`, is larger than ARJ's 2600 bytes or smaller than its fixed part, has a name with no end, or has a Unix special header cut short, for an archive whose first header is not a main header, for a main header anywhere but at the start of a volume, and for a forced `format="arj"` on a file that holds no ARJ header | None of these can be read as what the format describes, and the size check comes before the header is read, so a damaged size does not decide how much is (DR-1, DR-9) |
| A member read to its end has its data checked against the CRC-32 in its header. A match sets `verified` to `Verification.CHECKSUM`. A mismatch raises `CorruptionError`, at the point the shared rules for a failed check give; for a garbled member, [Password rules](#password-rules) say when it is `EncryptionError` instead. A split member has a CRC-32 for each part, and all of them are checked ([Volume rules](#volume-rules)) | Bytes that differ from the archive's record must not pass as the member (DR-1) |
| A file that ends inside a header or a member's data, garbled or not, raises `TruncatedError`: at the open for the main header, and when the listing reaches it for a member. A cut inside the main header behind a stub leaves nothing for detection to find, so there this holds for a forced `format="arj"`, when the stub has no earlier `60 EA` of its own | The cut is found where it is, so a caller can fetch the file again (DR-4), and no password is asked for data that is not there |

**The end of the archive**

| Guarantee | Why |
| --- | --- |
| A file that ends right after its last member's data lists every member and reports `ARCHIVE_EOF_MARKER_MISSING` with `expected_marker="end_of_archive_header"` | The members are whole, so the missing end header is damage outside them: a diagnostic, refused only under strict (DR-3) and by `extract_all(on_problem="discard")` ([Extraction](../topics/extraction.md)) |
| `0x00` and `0x1A` bytes after the end header (in a set, the last volume's) are padding and report nothing. Any other byte in the 64 KiB after it reports `ARCHIVE_TRAILING_DATA` | Zero padding is silent (DR-3), and `0x1A` is the end-of-file byte DOS tools add. Other bytes may be something the caller wants to know about, and a bounded search keeps the check cheap |
| An ARJ-SECURITY envelope that starts right after the end header, where the main header places it, is skipped and not checked. The row above then counts from the envelope's end | The envelope is a part of a signed archive, not stray data. Archivey does not claim that a signature holds (§2.2) |

**Volume sets**

| Guarantee | Why |
| --- | --- |
| A volume set (`.arj`, `.a01`, `.a02` …) opens as one archive, from the path of any one volume when they are in one folder, or from a list of them in order. A member split across volumes is one member, and reads whole. [Volume rules](#volume-rules) say which files are in the set and how the parts are joined | The caller has one archive that was cut to fit its disks, and should not have to join it |
| With volumes missing, the members of the volumes that are there are listed and those with all their parts read. Then `members()` raises `TruncatedError` (also when a header was damaged too), and so does reading a member with a part missing. [Volume rules](#volume-rules) name the one gap that nothing shows | The caller gets everything the volumes hold and still learns that something is missing (DR-2) |

**Garbled members**

| Guarantee | Why |
| --- | --- |
| A garbled member is listed with `is_encrypted`, and read with `password=`. Without one, reading it raises `EncryptionError`. `reader.info.is_encrypted` stays false | ARJ garbles member data only, so the listing never needs a password, and the archive-level field is about the listing |
| A wrong password is caught by the member's CRC-32, the only check ARJ stores, or by the decoder failing before it. [Password rules](#password-rules) has the exact cases | The caller learns that the password may be wrong, and does not blame a good archive (DR-1, DR-4) |

## 1. Shape

From the ARJ 2.x technical notes (`TECHNOTE.DOC`), Robert Jung's public UNARJ 2.43 and
open-source ARJ 3.10:

- Every header starts with `60 EA` and a 2-byte size. A size of 0 is the end header. Up
  to 2600 bytes of *basic header* follow (UNARJ's `HEADERSIZE_MAX`), then its CRC-32,
  then *extended headers*: a 2-byte size, the bytes, their CRC-32, until a size of 0.
- The basic header opens with a fixed part whose first byte is its size: 30 bytes in
  ARJ 1, 34 with the position a split member starts at, 46 with access and creation
  times (ARJ 2.62 and later). Then the name and a comment, each ended by a NUL.
- The fixed part holds the host OS, flags (`0x01` garbled, `0x04` continues in the next
  volume, `0x08` continued from the last one), the method, the file type, the garble
  modifier, the modification time, the stored and original sizes, the data's CRC-32, and
  the file mode (DOS attributes, or a Unix mode when the host is Unix).
- The first header is the archive's main header (file type 2); it has no data. Its flag
  `0x04` says another volume follows this one (§2.2).

**Unix special files.** ARJ for Unix writes a type-6 member with a `U` extended header:
a flags byte, then a byte whose top three bits say what it is (0 FIFO, 1 hard link, 2
symlink, 3 character device, 4 block device) and whose low five bits are the length of
the data that follows, 31 meaning a 2-byte length comes next. A symlink's data is its
target, and a hard link's the name of the earlier member that holds the data (ARJ stores
the data once, under the first name it meets).

## 2. The pipeline here

### 2.1 Identify

The two magic bytes at offset 0. That is weak, as for `.Z`; the main header's size,
CRC-32 and file type then confirm it at the open.

**Self-extracting archives.** ARJ's `-je` writes a program with the archive after it:
ARJSFX, ARJSFXV or ARJSFXJR, DOS `MZ` programs (no PE header) from ARJ for DOS, ELF ones
from ARJ for Unix. No DOS ARJ module is a `.COM`. The needle is `60 EA` at offset 0, and
`arj_main_header` (`internal/hint_checks.py`) the check: the header there must pass its
size bounds and its CRC-32, have a fixed part that fits and a name that ends, and be
file type 2, and each extended header after it must pass its CRC-32: a header that the
reader would refuse must not end the scan ahead of a whole archive. The CRC-32 leaves a
stub's stray `60 EA` a chance of 1 in 2^32, so, unlike LHA's, the check does not walk on
to the members. A main header the source ends inside is `DAMAGED`. The scan is
archivey's, not the package's, as for [LHA](lha.md#self-extracting-archives): when
byte 0 is not `60 EA`, archivey runs it (overlay start first) before it opens the
reader, so `format="arj"` opens what detection finds; a scan that finds only decoys
falls back to the first, as RAR and 7z do, and the error names what is wrong there.

### 2.2 Open and list

The open reads the main header, and the listing then reads each header and seeks past
its member's data to the next one, until the end header or the end of the file.

The end header is `60 EA 00 00`: a header whose size is 0.

**ARJ-SECURITY envelope.** A registered ARJ can sign an archive (`-hk`): main-header flag
`0x40`, and the envelope right after the end header. The main header's size field (offset
16, the archive's size) is then where the envelope starts, and its mode field (offset 26)
the envelope's length. The size field counts from the main header, so past a
self-extracting stub too; the CRC field (offset 20) holds the same position counted from
the start of the file, stub included (`arj241a.exe` below: 206 777 and 223 736, main
header at 16 959; open-source ARJ 3.10 writes them the same way, `arj_user.c`). When the
flag is set and the size field is the end header's end, the trailing-data check starts
past the envelope.

The envelope is not checked. Nothing in it changes what the members hold.

#### Volume sets

`arj a -v<size>` writes `name.arj`, `name.a01` … `name.a99`, then `name.100` on
(measured with ARJ 3.10, which takes no volume under 10 240 bytes). Each volume is a
whole archive: main header, members, end header. Flag `0x04` in a main header says
another volume follows; the last one has none. A member that does not fit goes on as the
first member of the next volume, under the same name: flag `0x04` on every part but the
last, `0x08` on every part but the first. Each part is compressed on its own, may use
another method, has its own garble modifier and its own CRC-32, and its header's bytes
30 to 33 say where in the member it starts. Nothing holds the whole member's size or
CRC-32.

#### Volume rules

These rules are part of the guarantees for volume sets. Each numbered rule is a promise.

1. A path finds its set among the files beside it with the same base and a volume's
   suffix (`.arj`, `.a01` to `.a99`, `.100` to `.999`, in any case) that start with
   `60 EA`. They are taken in the order of their numbers, up to the first whose main
   header says that no volume follows. A number with no such file is passed over, the
   `.arj` included. The shared rules for `discover_volumes` and for a volume that is a
   link apply.
2. A list is read in the order given. In either case, the listing goes on from a
   volume's end header to the next volume's main header, as long as the main headers say
   that a volume follows. A next volume whose first header is not a main header raises
   `CorruptionError`.
3. A split member is listed once, with the metadata of its first part, the sizes of its
   parts added up, and no CRC-32 in `hashes`, since none covers the member. Its parts
   are read in order, each held to its own size and CRC-32 and degarbled with its own
   modifier. A part that fails its CRC-32 or holds more than its size raises
   `CorruptionError`, one that ends before its size raises `TruncatedError`, and a read
   to the end sets `Verification.CHECKSUM`. Rule 1 of [Password rules](#password-rules)
   applies to a garbled one.
4. A part continues a member only as the first member of the next volume, with the same
   name and, when its header says where in the member it starts, only where the parts
   so far end.
5. A member with a part missing is listed with no size, and once for each run of parts
   that is there. `members()` raises after the listing when a part starts or goes on in
   a volume that is not there, when the last volume there says that another follows, or
   when the volume names in the main headers do not run on from the `.arj` one by one.
   The last volume alone, when no member goes on into it, shows none of these and reads
   as a whole archive.

#### How the set is found and joined

`volumes._arj_set` finds the set and joins the files back to back. Stopping at the first
volume with no flag keeps out a stray `name.a07` past the last volume, or beside an
archive with no flag. The names in the main headers are the ones `arj` gave the volumes,
which is how a gap that falls between two whole members shows. `_SplitStream` reads the
parts. A set whose first volume is a self-extracting program (ARJ for DOS had one,
ARJSFXV) opens from any other volume as a set with its first one missing; a list of its
volumes is read whole.

### 2.3 Member data

- **0**, stored.
- **1 to 3**: the static-Huffman LZ77 of Haruhiko Okumura's `ar002`, which LHA's `-lh5-`
  to `-lh7-` also use. ARJ's dictionary is 26 624 bytes and its offset table has up to
  17 codes (UNARJ's `NP`), so `lzh_decoder.py` reads it as the method `"arj"`: a 32 KiB
  window and 5-bit offset counts, like `-lh6-`. The three methods differ only in how
  hard the encoder searches.
- **4**, "fastest": LZ77 with no tables, `arj_fast_decoder.py`, after UNARJ's
  `decode_f`. A length is a unary width (0 to 7) and that many bits, 0 meaning a literal
  byte follows; a distance is a unary width (9 to 13) and that many bits.

Both decoders stop at the member's size and ignore input after it, as UNARJ does. A copy
from before the first byte of output reads ARJ's uninitialised buffer; method 4 refuses
it as `CorruptionError`, and methods 1 to 3 copy the spaces LHA's window starts with. No
ARJ writer makes one, and the CRC-32 then fails.

#### Garbled members

ARJ's original garble (`arj a -g<password>`, open-source ARJ 3.10's only one) XORs each
stored byte with `(password[i % len] + modifier) & 0xFF`, `i` counted from the member's
first stored byte and `modifier` the file header's byte 7. The main header's byte 7 is
the encryption version: 0 and 1 are this garble, 2 and later ARJ's GOST 28147-89 cipher
(the ARJCRYPT module), which archivey refuses.

#### Password rules

These rules are part of the guarantee that a wrong password is caught. Each numbered
rule is a promise, and this is the one place that lists them.

1. One password and no provider: the member is decoded once, by the caller's own read. A
   wrong password raises an `EncryptionError` that names both causes, a wrong password
   and damaged data, whether the decoder or the CRC-32 is what fails. An empty password
   is always wrong.
2. Several passwords, or a provider: each candidate is tried by decoding the member to
   its CRC-32 before the caller gets any bytes (a split member: its parts in order, up
   to the first of 4 bytes or more). A mismatch or a decoder failure rejects
   the candidate. When none is left, the read raises `EncryptionError`.
3. A match over 4 bytes or more confirms the password, so a later member is not a reason
   to ask a provider again, and damage the caller's read then meets is
   `CorruptionError`. A match over fewer is too weak to confirm it, and that read fails
   as in rule 1.
4. A source that fails or ends inside the member's stored bytes raises its own error
   from a trial, never a password error.
5. Trials are under the caller's limits. A member whose recorded sizes, the compressed
   one not 0, break `max_ratio` raises `ResourceLimitError` before any password is
   tried, and the bytes a trial decodes count toward `max_nest_decoded_bytes`.

#### How the reader applies them

`open_member` returns a `NeedsPassword` whose check passes any non-empty password
(`INCONCLUSIVE`) and whose `full_check` makes the trial decode, so a garbled member read
under rule 2 costs two decodes. The trials run outside the member handle, whose ratio
guard never sees them; `_check_ratio` stands in for it, with the error an extraction's
size check raises. A recorded compressed size of 0 skips that check: the decoder then
stops on the empty input.

### 2.4 Extract

Nothing here is format-specific. `OTHER` members (labels, FIFOs, devices) are not
created.

### 2.5 Write

Not shipped.

## 3. In the wild

- **ARJ for DOS** (Robert Jung, 1990 to 2002) writes DOS times and attributes, and can
  sign an archive. **ARJ for Unix** (open-source ARJ 3.10, what Debian and Ubuntu
  package) writes Unix times, modes and links, and no GOST cipher. Its volumes are at
  least 10 240 bytes.
- **Unix times in other tools.** The `7z` on the test image (p7zip) reads every time as
  DOS and shows ARJ for Unix's times in 2033; archivey follows ARJ, which looks at the
  host.
- **ARJ's own distribution** is a signed self-extractor. Measured once (2026-11-11): ARJ
  2.41a's own distribution, `arj241a.exe` (a DOS ARJSFX stub, the archive at byte 16
  959, an ARJ-SECURITY envelope after it, from the IF Archive), lists its 25 members,
  detected and forced, with no diagnostic, and each member's bytes match 7-Zip's. ARJ
  for Unix's `-je` and `-je1` programs (ELF) read the same way.
- **The envelope in other tools.** ARJ 3.10 for Unix cannot check ARJ 2.41a's own (it
  reports it damaged), and 7-Zip ignores it with a warning.

## 4. Threat surface

Names, sizes and counts are archive-controlled, as in any format, and go through the
shared limits and extraction rules ([`threat-model.md`](../threat-model.md)). What is
ARJ's own:

- A header states its own size, so the size is checked against ARJ's 2600 bytes before
  the header is read (Guarantees, Checksums and damage).
- The garble is not encryption by today's measure: a password keeps nobody out. The
  CRC-32 is the only check on one ([Password rules](#password-rules)).
- A trial of a password decodes a whole member, so trials are under the caller's ratio
  and total limits ([Password rules](#password-rules) 5).
- The self-extractor scan can meet many stray `60 EA`. Each candidate costs one header,
  and never a walk over the members (§2.1).

## 5. Sharp edges

| What you see | Where | More |
| --- | --- | --- |
| A pipe is refused | **archivey** | The listing seeks past each member's data; the format would allow it (Guarantees, Reading an archive) |
| A member garbled with the GOST cipher lists and cannot be read | **archivey** | Not implemented; ARJ's own ARJCRYPT module does it (§2.3) |
| The last volume of a set, opened alone, reads as a whole archive | **format** | Nothing in it says that others came before, unless a member goes on into it ([Volume rules](#volume-rules) 5) |
| The self-extracting first volume of a set is not found from another volume | **archivey** | The set's names are `.arj`, `.a01` and on; pass the volumes as a list (§2.2) |
| Chapter and volume labels are in the listing | **format** | They are entries of the archive. Their type is `OTHER` (Guarantees, Names and metadata) |
| A signed archive opens with no word about the signature | **archivey** | The envelope is skipped, not checked (§2.2) |

## 6. Decisions

- **In a package of archivey's own, not in core,** with LHA's, whose decoder methods 1
  to 3 share. Core keeps the detection, so that a caller without the package learns what
  to install.
- **A damaged member header does not end the listing** when a header after it confirms
  where its data ends, as in LHA, TAR and RAR. Without that, the listing raises there,
  since the damaged size could point anywhere.
- **The signature is skipped, not claimed.** No reader at hand can check every ARJ's
  envelope (§3), and an unchecked signature must not look like a good one.

## 7. Open questions

None are open.

## 8. Verify

```bash
./scripts/test.sh packages/archivey-legacy-formats/tests/test_arj*.py tests/test_hint_checks.py
```

`tests/fixtures/external/arj_310` was written by ARJ 3.10 for Linux: each method, links,
a FIFO, a directory, garbled members, a `-je1` self-extractor and a two-volume set,
plain and garbled. Two archives come from Commons Compress, one of them from ARJ for
Windows, and its corpus harness compares the listing of its three. Damaged archives and
sets with a volume missing are built in the tests by a writer of stored members. The
Atheris target `arj` fuzzes the reader.

## 9. References

- The ARJ 2.x technical notes (`TECHNOTE.DOC`), Robert Jung's public UNARJ 2.43, and
  open-source ARJ 3.10 (`arj_user.c` for the envelope).
- Haruhiko Okumura's `ar002`, the source of methods 1 to 3.
