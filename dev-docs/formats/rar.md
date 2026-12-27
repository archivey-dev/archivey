# RAR

Current maintainer truth for the RAR backend. RAR is the only format whose read path
crosses a **process boundary**: archivey parses every header itself and hands member
bytes to a separate `unrar` process. Most of what is peculiar here follows from that.
Registers keep the status — this page states the behaviour and links the row.

## At a glance

| | |
| --- | --- |
| Read | Yes — metadata natively, member data through RARLAB `unrar` or `rar` |
| Write | **Not shipped**, for any format — no `archivey.create`, no writer module ([writing design](../investigations/archive-writing-design.md)) |
| Source | Seekable in both access modes; non-seekable with `open_pipe()` and RARLAB `unrar` 7.00 or later, one volume only (§2.6) |
| Listing cost | `REQUIRES_SCANNING` — a header-to-header walk cached at open (§1). RAR5 with QO: read the copies, skip matching FILE headers on the walk (§1.1) |
| Access cost | `SOLID` for a solid archive, `DIRECT` otherwise. `solid_block_count` is always `None` (§1) |
| Stream capability | `FORWARD_ONLY` — of the source, which a pass reads front to back (§2.6). Member streams are a separate question (§5) |
| Core dependencies | None to list an unencrypted archive. Compressed member data needs RARLAB `unrar` or `rar` **6.0 or later** on `PATH` (§1), or, by default, `unar` 1.10+ when no RARLAB binary is found (§3). Stored encrypted members need `cryptography` instead |
| Optional | `[recommended]` (`cryptography`): header decryption, RAR3/RAR4 and RAR5 alike. BLAKE2sp needs nothing — stdlib `hashlib` |
| Refuses | Non-seekable sources without RARLAB `unrar` 7.00 or later, and a volume set from one (§2.6) · a non-RARLAB `unrar`/`rar` (no fallback to `7z` / `bsdtar` / `unrar-free`; `unar` when no RARLAB binary is found, unless `RarOptions(decompressor="unrar")`) · with `unar`: encrypted RAR 2.x-4.x data and, in a solid archive, compressed members after it in the same solid stream, a non-ASCII password, a header-encrypted RAR5 volume set, RAR5 solid members after an empty entry, RAR 1.5 compression, a prefixed multi-volume set · a RARLAB binary older than 6.0, or one whose banner version cannot be parsed · a later volume opened without its first · a member that can only be read in place in the original archive (a RAR4 member past 4 GiB, a solid chain with unreachable data) when its name is not plain enough to select it alone (§2.3); a large member on a path source whose name is not plain is copied instead, and refused (`ResourceLimitError`) only when that copy is over `SpoolLimits.max_bytes` · a member whose dictionary, as the chosen program allocates it, is over `DecoderLimits.max_decoder_memory` (`ResourceLimitError`, §7) · writing |
| Contract | [Guarantees](#guarantees) below |

**Two things a reader might expect and will not find.** Nothing amortizes repeated
random reads of a solid archive: there is no `unrar x` anywhere in `src/`, so every
out-of-order solid `open()` is its own whole-archive decode (§2.4). RARLAB `rar`
(the trialware writer) is accepted when `unrar` is missing; `unrar` wins when both
exist. Reads still spawn only `p` (§3).

The 6.0 floor is the **banner probe**, not archive open. Missing or too-old `unrar`
does not fail `open_archive` or stored reads; compressed comments stay
`None` (§1, §2.2). The public `format_availability()` also runs the probe, and reports
RAR `PARTIAL` with the probe's refusal as the `unrar` hint; `check_programs=False`
skips it.

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The contract is these rows, and the numbered rules they link to by name:
[Name rules](#name-rules), [Comment text rules](#comment-text-rules),
[Link target rules](#link-target-rules), [File copy rules](#file-copy-rules), [Missing
volume rules](#missing-volume-rules), [Temporary file rules](#temporary-file-rules),
[Pipe rules](#pipe-rules), [Program password rules](#program-password-rules),
[`unar` rules](#unar-rules), [Dictionary rules](#dictionary-rules), [Compression version
rules](#compression-version-rules), [Cut rules](#cut-rules), [End block
rules](#end-block-rules), [Damaged header rules](#damaged-header-rules) and [Extra
record rules](#extra-record-rules). Rows also
promised in the public docs (`docs/formats.md`, RAR) change only together with them.
Anything else on this page describes how the reader behaves today and may change.
Behaviour every reader shares (detection behind a program, listing limits, the order in
which passwords are tried, extraction) is not repeated here. The rows hold for RAR 1.5-4
and RAR5, in random access and in a streaming pass.

**Opening**

| Guarantee | Why |
| --- | --- |
| An archive that starts later in the file is read in place, with every offset counted from its own first byte. With `format=RAR`, the reader looks for that start in the first 2 MiB, and raises `CorruptionError` when there is none | Self-extractors are a program with an archive after it |
| That search passes over a marker whose main header does not check out while a later one may. When none does, the first one found is opened, so that the error names its damage. The work is bounded, and a search that reaches the bound raises `CorruptionError` | The marker's bytes can occur in the program. A file full of them must not cost more than an honest one (DR-9) |
| An archive with encrypted headers lists with its password and `cryptography`, and needs no `unrar` for it. `ArchiveInfo.is_encrypted` is true only for such an archive. With no password, the open raises `EncryptionError`; with a password and no `cryptography`, `PackageNotInstalledError` | The member names are inside the headers. Archivey decrypts them itself |
| A wrong password for the headers raises `EncryptionError` at open, also in an archive that stores no password check, where the garbage looks like damage | The next password in a list must still be tried |
| The listing comes from the archive's headers alone: no member data is decoded, and `cost.listing_cost` is `REQUIRES_SCANNING`. The one thing a program may decode for it is a compressed RAR 1.5-4 comment | Listing should work where no program is installed. RAR has no index: each header says where the next one is |
| The quick-open record of a RAR5 archive, a second copy of the headers, adds no member. A member lists only when the headers before it lead to it, as in `unrar`. Copies that match no header are reported once, with `MEMBER_HEADER_RECORD_SKIPPED` and their number, when the archive is whole up to its end block. The record is read at most once for each volume | The copies save seeks. One that disagrees with the archive is damage or was put there. Many headers could point at one record, and make a small archive cost a lot (DR-9) |
| What lies inside the data of a RAR 1.5-4 member is never listed, also when the flag that announces data is off and only the packed size says there is some | A crafted archive would show other members here than in `unrar` (DR-6) |
| From a pipe, a RAR in one volume lists and reads with `unrar` 7.00 or later, and gives the members and the bytes that it gives from a file ([Pipe rules](#pipe-rules)) | A download can be read as it arrives. Versions before 7.00 cannot wait for the next volume |

**Members**

| Guarantee | Why |
| --- | --- |
| A name lists as the text that the archive declares for it. Where it declares none, or the bytes do not fit, the [Name rules](#name-rules) say how it is read. `raw_name` is the stored bytes | RAR 1.5-4 can store a name as bytes of an unnamed code page. A caller can decode those again |
| How a name is decoded never changes which member a read returns | Two names can look the same once decoded, and `unrar` decodes them in its own way (§2.3) |
| RAR5 times are aware, in UTC. RAR 1.5-4 times are naive, in local time. This holds for `modified`, `accessed`, `created` and `ctime`, and one that the archive does not store is `None` | That is what each version stores. RAR 1.5-4 records no time zone |
| The creation time that RAR stores is in `created` when the member comes from Windows, and in RAR 1.5-4 also from DOS, OS/2, Mac OS or BeOS. From Unix or a system that archivey does not know, it is in `ctime` | On Unix `rar` stores the time of the last inode change there, and `created` is never that (`archive-data-model`) |
| The owner that `rar -ow` stores is in `uname`, `gname`, `uid` and `gid`, each only when the archive has it: RAR5 stores names or numbers, RAR 1.5-4 only names. An owner record that cannot be read gives no owner, and is reported with `MEMBER_HEADER_RECORD_SKIPPED` | `rar` 7.00 stores numbers only for an owner with no name. A missing owner is no reason to refuse the member (DR-2) |
| A RAR5 member that stores a BLAKE2sp and no CRC-32 has only `hashes["blake2sp"]` | A checksum that the archive does not store should not look like one that it does |
| A RAR5 link or file copy has no checksum in `hashes`. A RAR 1.5-4 symlink has the CRC-32 of its target | A RAR5 link has no data, and its field is 0 in every archive: a caller who looks for duplicates by checksum would take all of them for one file. In RAR 1.5-4 the target is the data |
| A directory whose header declares data still lists as a directory. Data that is stored and not encrypted can be read. For any other, the read raises `UnsupportedFeatureError` before any program runs | `rar` writes no such thing, and `unrar` gives nothing for it, which would read as empty data |
| Earlier versions of a file, kept by `rar -ver`, are listed as `path;n`, with the number in `extra["rar.file_version"]` and `is_current=False`. The current one has its plain name. Reading a version gives that version's bytes, alone or in a pass | They are in the archive, so a listing without them hides data. `unrar` uses the same names |
| A member whose compression method is not one that RAR has lists, with `CompressionAlgorithm.UNKNOWN` and no level | One member's method says nothing about the others (DR-2) |
| An archive is not refused at open for being old: RAR 1.5 and 2.x archives list | `unrar` reads them (DR-6) |
| A compressed member of a version that `unrar` 7.00 cannot decode lists. Reading it raises `UnsupportedFeatureError` before any program runs, with `unrar` and with `unar`, and so does reading the members that need it decoded first ([Compression version rules](#compression-version-rules)) | `unrar` writes nothing for it, which would read as a cut archive. The archive is sound (DR-4) |

**Links and file copies**

| Guarantee | Why |
| --- | --- |
| The target of a RAR5 link comes from the header, so it lists with no program and no further password. That of a Windows symlink or junction is written as in a ZIP or 7z: with `/`, and without the `\??\` in front of a drive or a server. A Unix symlink's is as stored | The same link should list alike whatever the format, and extraction judges the target by one set of rules. In a Unix target `\` is a character of the name |
| A RAR 1.5-4 symlink lists with its target when archivey can read it without a program, encrypted ones included. When it tries and cannot, the archive still lists, and `SYMLINK_TARGET_UNAVAILABLE` says why ([Link target rules](#link-target-rules)) | The target is the member's data there. One that is out of reach must not hide the other members (DR-2), nor pass unseen (DR-1) |
| A RAR5 file copy (`rar -oi`) lists as a `FILE` with `extra["is_file_copy"]`, and with its source in `link_target_member`. Reading it gives the source's bytes, and extraction writes it as a file of its own ([File copy rules](#file-copy-rules)) | It was a file of its own when it was packed; that its bytes are stored once is a matter of compression. `unrar` does the same (DR-6) |
| A RAR5 link record of a type that RAR does not define lists as `MemberType.OTHER` with no `size` and no `link_target`, and is reported with `MEMBER_TYPE_UNKNOWN`. It gives no data, and the members after it read whole. Type 0 is read as no link at all | A later RAR may add a type. `unrar` creates nothing for one either, and reads type 0 the same way (DR-6) |

**Comments**

| Guarantee | Why |
| --- | --- |
| A comment is decoded as [Comment text rules](#comment-text-rules) say. A byte that does not decode stays as a lone surrogate. Decoding a comment reports nothing, through a fallback or not | No byte is lost (DR-1). A comment is not a name, so no file depends on it |
| `comment` is set only when the text matches the checksum that the archive stores for it. Otherwise it is `None`, as in `unrar`, and the archive opens | A wrong comment is worse than none (DR-1), and nothing else depends on it (DR-2) |
| A compressed RAR 1.5-4 comment is decoded by the program that reads the members. It is `None` when there is no program, and when it declares more than 256 KiB, the most that `rar` writes | It is compressed with RAR's own method. A comment is no reason to refuse the archive |
| A comment that archivey would use (whole in the file, in one part, and within the 256 KiB above when compressed) raises `ResourceLimitError` when it is over `ListingLimits.max_metadata_bytes`, before it is read or decoded. A compressed one counts as the larger of its declared size and its packed size | A small archive can declare a large comment, and each one is decoded by its own process (DR-9) |
| In an archive with encrypted headers, the comment is decrypted with their password. In any other, an encrypted comment is `None`, and no password is asked for it | `rar` encrypts the comment only together with the headers. Opening an archive that lists without a password should not ask for one |
| A damaged header of a comment or of the quick-open record is reported with `MEMBER_HEADER_RECORD_SKIPPED`, in every volume. The message says what archivey does without, and names no member. When the header does not show whether the data is encrypted, the data is not used. For many such headers, a fixed number are reported one by one and the rest as a count. `STRICT` refuses the archive | They are not in the listing, so nothing else would tell of the damage. Encrypted bytes would come out as a comment or as members (DR-1). A small file can hold any number of them (DR-9) |

**Volume sets**

| Guarantee | Why |
| --- | --- |
| The volumes that RAR writes read as one archive: `name.part1.rar`, `.part2.rar` …, and `name.rar`, `.r00`, `.r01` …. Volume 1 can be a self-extractor, `.exe` or `.sfx`. A member split between volumes lists once and reads whole | How a set is found from any part, and what a list of volumes may hold, is the same for every format ([volumes](../topics/volumes.md)) |
| A list of volume paths is read from those files, in that order, also when `unrar` would look for others. When `unrar` could not follow the list where the files are, archivey gives it a temporary directory of links to them, and copies them, within `SpoolLimits`, only where the file system refuses a link | The caller chose the files. `unrar` finds each next volume by its name, and could read a file that is not in the list |
| With volumes missing, at the start, in the middle or at the end, the members in the others list, those that need no missing data read, and the listing ends in `TruncatedError` ([Missing volume rules](#missing-volume-rules)) | What is there can be read (DR-2), and a listing with no error would pass for the full one (DR-1). `unrar` reads such a set as far as it goes |
| A member whose size `rar` did not know when it began (`rar a -v -si`) lists with the size that its last part gives. When no part gives one, a stored member that is not encrypted has the size of its packed data, and any other lists `size=None` until a read to its end finds it | Each earlier part holds a placeholder. Taken as a size, it made every read look cut short |

**Reading data, with and without a program**

Which program runs, and what it must be, is in [`packaging.md`](../topics/packaging.md),
under "Which program reads RAR data".

| Guarantee | Why |
| --- | --- |
| A stored member that is not encrypted is read from the archive itself, with no program, also when it is split between volumes or lies in a solid archive | Its bytes are there. A program would have to be installed, and in a solid archive would decode all that comes before |
| A stored, encrypted member in one part (RAR 2.9 and later) is decrypted by archivey when `cryptography` is installed. Otherwise the program reads it, and with neither, the `PackageNotInstalledError` names both. The bytes are checked against the member's own checksum in both cases | The same: the bytes are there. When it is split, each part is encrypted on its own, and the program reads it |
| With `RarOptions(decompressor="none")` no program starts for that reader, not even to identify one or to decode a comment. Listing works. A member that needs a program raises `UnsupportedFeatureError` before anything is copied, which says why it needs one and names the setting that reads it. A stored, encrypted member without `cryptography` raises `PackageNotInstalledError`. When the archive has a member that this setting refuses, `ar.cost.notes` says so at open | The caller has ruled out running programs. The note comes before the first read fails |
| With `RarOptions(unrar_path=)` or `unar_path=`, that file is the only one tried, by reads and by `format_availability(config=)`. It must pass the same checks. When it is missing or refused, `PackageNotInstalledError` names the setting, and neither `PATH` nor the WinRAR folder is searched. A value that is not a path, is empty, has a NUL or is not absolute raises `ArchiveyUsageError` when the options are made | The caller chose one program, and must not get another that was put on `PATH` later. A relative path would depend on the current directory |
| A read gives the bytes of its own member, or an error, whatever the member is called. A name is never read as a switch, a pattern or the name of a file to open | Whoever made the archive chose the names. `unrar` would take `-inul` as a switch, and `@list` as a file to read |
| A program gets a password only when what it reads needs one ([Program password rules](#program-password-rules)). `unrar` gets it on its standard input. `unar` takes it only on its command line, where other users of the machine can see it; when `"auto"` picks `unar`, `ar.cost.notes` says so at open, and names the setting that avoids it | A password should go no further than it has to. The maintainer accepted the exposure with `unar` on condition that it is documented |
| What `unar` is known to read wrong is refused with `UnsupportedFeatureError` before it runs ([`unar` rules](#unar-rules)). What it does read is checked against the member's size and checksum | `unar` can write nothing and report success (DR-1) |
| Each password in a list is tried on data that has no password check, and the read gives bytes only with one that the member's checksum allows ([Program password rules](#program-password-rules) 4 to 7) | RAR 1.5-4 stores no check, and a wrong password can decode to bytes for a while |
| `open()` in an archive that is not solid decodes that member alone. In a solid one it decodes from the start of the member's solid stream, each time | The second is how RAR compresses. Nothing is kept on disk to avoid it, since that would hide the cost: `cost.access_cost` is `SOLID`, and a pass avoids it |
| A pass (`stream_members()`, `extract_all()`) decodes each solid stream once. Only a member with no checksum or no known size is decoded once more, by itself. `extract_all()` makes a second pass when a selected hard link's source was not selected. In an archive that is not solid, the small compressed members are decoded many to a run | Opening the members one by one decodes the start again for each. With no checksum or size nothing shows where the member ends in the output. Starting a program costs more than a small member does |
| The solidity of an archive is a property of the whole: `cost.solid_block_count` is always `None` | The archive has one flag for it, and no list of its solid streams |
| Data goes to temporary files only when a program reads it, within `SpoolLimits.max_bytes`, and `ar.cost.notes` warns of it at open for an archive that was not opened from a path ([Temporary file rules](#temporary-file-rules)) | `unrar` and `unar` read only files. The caller should know before the first read what it costs |
| A member raises `ResourceLimitError` when the program would need more than `DecoderLimits.max_decoder_memory` for the dictionary. The error comes before a program is started for the member, and before a stream source is copied for it ([Dictionary rules](#dictionary-rules)) | The limit is for the memory that a header can ask for, in whichever process (DR-9) |

**Damage and the end of the archive**

How a listing that ends in an error delivers its members is the same for every format
and is not repeated here. The rows describe the default, unless they name salvage mode,
which goes on past damage. With encrypted headers, each row holds once the header
password is proven; before that, damage, or a cut past the first cipher block of a
header, raises `EncryptionError` at open ([Cut rules](#cut-rules) 4 and 5).

| Guarantee | Why |
| --- | --- |
| An archive that ends inside a header lists the members before that header, and then raises `TruncatedError` ([Cut rules](#cut-rules)) | They are whole (DR-2), and a listing that ended without an error would pass for the full one (DR-1). `unrar` does the same |
| A RAR5 archive that ends right after a header or a member's data, with no end block, lists, and reports `ARCHIVE_EOF_MARKER_MISSING`. A RAR 1.5-4 archive lists with no report | Every RAR5 writer ends with that block. Old writers leave it out, so its absence proves nothing there |
| A damaged end block takes nothing away: every member lists and reads, and `ARCHIVE_EOF_MARKER_MISSING` reports it after them. `STRICT` refuses the archive ([End block rules](#end-block-rules)) | The damage is after the last member. `unrar` tests every member of such an archive as good (DR-6) |
| The first non-zero byte after the end block, up to 1 MiB past it, is reported as `ARCHIVE_TRAILING_DATA`, once for each volume, after the members. Zeros are silent, and so are the padding of an encrypted end block and the certificate of a signed Windows program. In a set the message names the volume. `STRICT` refuses the archive | The caller should know about data that nothing lists (DR-3). `rar` fills volumes up with zeros. The program's own header explains the certificate ([`7z.md`](7z.md) §6) |
| A damaged header after the main header does not hide the members before it. When the headers after it confirm its sizes, a damaged file header lists too, each read of it reports `MEMBER_HEADER_DAMAGED`, and the members after it list. The pass ends in `CorruptionError`, or in `TruncatedError` when a volume it needs is missing ([Damaged header rules](#damaged-header-rules)) | One changed byte should not cost the rest of the archive (DR-2). `unrar` goes on in the same way, without the check |
| A stored member that is not encrypted, and whose size differs from its packed size, raises `CorruptionError` when it is read. The members after it read whole | One of the two sizes is wrong, and nothing says which (DR-1) |
| A damaged main header raises `CorruptionError` at open | Nothing comes before it, and what it says is needed to read everything after it |
| In salvage mode, the members past the damage list too, each flagged, and the pass still ends in the error of the default ([Salvage rules](#salvage-rules)) | The caller asked for what is there (DR-2). The flags and the error keep it from passing for a whole archive (DR-1) |
| A RAR5 member with a damaged optional record lists without the field that the record held, and reports `MEMBER_HEADER_RECORD_SKIPPED`. The field is absent, never wrong. `STRICT` refuses the archive ([Extra record rules](#extra-record-rules)) | A missing checksum or time is no reason to refuse the member (DR-2) |
| A RAR5 member whose encryption record cannot be parsed, or may be in a part of the header that was not read, is never presented as a plain one. If the record is there and cannot be parsed, only that member's data is refused, the other members list, and the listing ends in `CorruptionError` ([Extra record rules](#extra-record-rules) 5 to 7) | Its bytes would be handed out as the file's content (DR-1), and one damaged record should not cost the other members (DR-2) |

## 1. Shape

Several properties generate most of this page.

```
  [ SFX stub? ]  [ magic ]  [ MAIN ]  [ FILE hdr | packed data ] × n  [ QO? ]  [ ENDARC ]
                     │          │            │
   Rar!\x1a\x07\x00 ─┤          │            └── data_offset ─┐
   Rar!\x1a\x07\x01\x00         │                             │
        version 4 / 5      each header states                 │
                           its own size                       │
  ─────────────────────────────────────────────────────────── │ ───────────────
   archivey's parser reads everything above                    │
                                                    ╔══════════▼═══════════╗
                                                    ║  unrar  (subprocess) ║
                                                    ╚══════════════════════╝
```

| Block | RAR5 type | What it is |
| --- | --- | --- |
| **marker** | — | The magic itself, and the only thing found by position. `Rar!\x1a\x07\x00` is the RAR3 family (7 bytes), `Rar!\x1a\x07\x01\x00` is RAR5 (8) |
| **MAIN** | 1 | One per volume, immediately after the marker. Archive-wide flags — solid, volume, recovery — and, in RAR5, the **volume number** the parser checks the set against. It carries no member data, which is why identifying an archive means parsing this one block (§2.1) |
| **FILE** | 2 | One per member, followed immediately by that member's packed bytes. Name, sizes, mtime, attributes, host OS, CRC32, compression info, and in RAR5 an *extra area* of typed records: the redirect (symlink/hardlink/copy), the hash, the file times, the per-file encryption record, the version number |
| **SERVICE** | 3 | Same layout as FILE, but the payload is archive metadata rather than a member — comments (`CMT`), recovery records, NTFS streams, and the **quick-open record** (`QO`): copies of FILE headers stored after the members (§1.1) |
| **ENCRYPTION** | 4 | Present only in a header-encrypted RAR5, and *first* if so: the KDF count, salt and optional password-check value needed to decrypt every block after it. RAR3 has no equivalent block — it encrypts the header stream directly, which is why it has no check value and why a wrong password there is only visible as a structural failure |
| **ENDARC** | 5 | Terminates the walk. Its flags (zero when the header stops before them, §6) say whether another volume follows, which is what marks a set as missing its last volume (§2.2) |

RAR3's blocks carry the same *ideas* under a fixed 7-byte header — CRC16, type, flags,
header size — where RAR5 frames everything with variable-length integers and a CRC32.

**The metadata is ours; the bytes are another program's.** The two halves of the format are
documented very differently. RARLAB **publishes the metadata layout** — the RAR 5.0
technote, §9 — so the header parser is written against a specification rather than guessed;
the *compression* is proprietary, documented nowhere, and the UnRAR licence forbids using
its source to re-create a compressor. So archivey parses headers natively while `unrar`
decodes payloads (ADR [0002](../decisions/0002-native-rar-metadata-unrar-data.md), threat-model C1).
Everything about that boundary is a consequence:

- **Listing completes without `unrar`** — names, sizes, timestamps, modes, flags, hashes,
  link targets and header decryption come out of the parser (§2.2). Stored old-style
  comments do too; compressed RAR 1.5-4 comments (RAR 1.5 / 2.x COMMENT subblocks and
  compressed RAR 2.9-4 `CMT` headers) are filled when the binary is available and
  otherwise stay `None`. A stored, unencrypted member is read by slicing
  the source, whatever its solid flag, and a split one by joining its parts, so an
  archive of those reads end to end with no subprocess (§2.3). A stored, encrypted
  member in one part is decrypted from the same slice.
- **`unrar` seeks the archive, so it cannot be piped one** — which is why a stream source
  is copied to temp files: the packed bytes of the member read, or of its solid stream
  up to it (§2.3). `CostReceipt.notes` states that caveat at open. There is no
  "stream it through" option and never was; the only question a stream source poses is
  *where* the seekable copy lives and *how much* of the archive it holds (§2.3, §7).
- **A member name becomes an argv token**, which makes the name a parsing surface for a
  program that was never told the name is untrusted (§2.3, §4).
- **Two numbers cross back.** `unrar` is run with `-inul` and its stderr goes to
  `DEVNULL`, so its own diagnostic text is discarded: the only signals are the exit code
  and how many bytes arrived. Every RAR data error archivey reports is reconstructed from
  those two.
- **A member stream is a pipe**, so a rewind on a named `unrar` open is a respawn and a
  full re-decode (solid: from the archive start), reported as `STREAM_REWIND_REDECOMPRESSES`
  once the solid prefix plus discarded member progress meets the 1 MiB floor. The unnamed
  ALL-pipe used by `stream_members()` stays forward-only (§2.3, §5). Opening a member of
  a solid archive by name decodes again what an earlier open decoded of its solid prefix
  (the archive's for `unrar`, the member's solid stream for `unar`), which records
  `SOLID_OPEN_REDECOMPRESSES` once per reader, logged at INFO on `archivey.backends`
  (`_solid_run`).
- **Identity of the binary costs a process.** `find_rarlab_unrar` looks up `unrar`
  first, then `rar`, runs the candidate with only `-cfg-` (so `~/.unrarrc` cannot inject
  `-idq` and empty the banner), and sniffs the banner.
  Major.minor is parsed from that same text (`UNRAR 6.02` / `UNRAR 7.00` /
  `RAR 7.00`) and cached with the probe — not re-read per member. A `RAR` token
  does not match inside `UNRAR`. Below 6.0, or a RARLAB banner whose version cannot be
  parsed, is still cached as RARLAB (`is_rarlab=True`) and still refused
  (`PackageNotInstalledError` names the floor and the version found). A lookalike
  or too-old `unrar` does not hide a usable `rar`. The `PATH` search
  (`archivey.internal.external.which`) keeps a miss for at most 5 seconds, and only
  while `PATH`, `PATHEXT`, the working directory, `NoDefaultCurrentDirectoryInExePath`
  and the modification time of each folder on `PATH` are unchanged, so installing
  `unrar` into a directory already on `PATH` is visible on the next call without editing
  the string. An install that changes no folder on `PATH` (a file that only gains its
  execute bit, a symlink whose target appears elsewhere) is visible once the miss
  expires. A hit is searched again on every call and stats no folder. Without the kept
  miss, each RAR open on a Windows runner spent about 50 ms searching (#1872). The
  banner verdict is cached for the resolved (absolute) candidate together with its stat
  identity (`st_dev` / `st_ino` / `st_mtime_ns` / `st_size`); a hit, a durable "not
  RARLAB" answer, or a too-old RARLAB answer is reused only while that identity is
  unchanged. A probe that times out (10 s) is cached as "not RARLAB" with a
  `timed_out` mark, so a hung binary costs one timeout per process rather than one per
  member read; the refusal names the binary and says it did not answer, on every lookup.
  The trade is that a one-off slow start stays refused until the binary changes on disk
  or the process restarts. A probe that cannot *run* the binary (`OSError`, e.g.
  `EMFILE`) is not cached. There is one entry per resolved absolute path, so
  alternating two `PATH`s does not re-probe. The lookup does not key cwd or `PATHEXT`.

**Blocks chain forward and each header states its own size.** Without a usable RAR5 `QO`
the walk reads a header, uses its declared size to find the next, and stops at `ENDARC`.
In RAR 1.5-4 a FILE or SUB header's data size is its PACK_SIZE (plus HIGH_PACK_SIZE),
whether or not the header sets LONG_BLOCK (0x8000), as `unrar` reads it; other blocks
have data only with LONG_BLOCK. Skipping nothing when a FILE header cleared the flag
parsed the member's data as headers, so a crafted member could carry extra members that
`unrar` does not list (measured, `unrar` 7.00). So:
a seekable source's walk seeks past each member's data (a non-seekable one is walked by
the forward reader, §2.6); the whole member table is built at open — walking every
header, or reading `QO` and skipping the FILE headers it already holds (§1.1) — which is
why `listing_limits.max_members` is applied at parse (`ResourceLimitError`; `None` /
`ListingLimits.UNLIMITED` lifts it) — and
every length is a variable-length integer whose byte count the input chooses, so bounds
have to be on **bytes consumed**, not on the decoded value — the one place that was
violated was a quadratic pre-read loop in front of the capped decoder
([`hostile-input.md`](../../review/archive/2026-07-16-rar-reader/hostile-input.md) F2, fixed);
a member split across a volume boundary is rejoined from continuation *flags*, which needs
an identity check or a crafted flag folds an unrelated member into the previous one (F6,
fixed); and a volume set is *discovered* by naming convention rather than by a recorded
disk number, unlike a spanned ZIP — though discovery is where the resemblance ends. RAR5
records a volume number in MAIN and the parser checks the set against it, refusing a
headless set (`Need first volume`) or an out-of-order one. RAR 1.5-4 MAIN records only
flags; RAR 3.0 and later also write the volume's number into its end block, which the
parser reads only to refuse a lone later volume. For ordering, there the name really is
the whole chain.

**Listing is a walk unless RAR5 `QO` is present.** With no `QO`
(all RAR3/4; small RAR5; `-qo-`; header-encrypted RAR5) the parser starts at MAIN and
visits each header in turn, using the declared packed size to seek over the data to the
next one. That is O(members) seeks — the same shape `ListingCost.REQUIRES_SCANNING` names,
which is what `tar/reader.py` reports for uncompressed tar, and what RAR reports too:
the value names the work, not when it is paid (here, at open). With a usable `QO`,
listing reads those copies first, seeks back to after MAIN, and skips matching FILE
headers on the walk (§1.1).

### Damage and the end of the archive

#### Cut rules

These rules are part of the guarantee about an archive that ends inside a header: each
numbered rule is a promise.

1. A cut is a file that ends after the first byte of a header and before its last. In
   RAR5 the header includes its CRC and its size field. A size that is invalid while its
   bytes are there is damage, not a cut ([Damaged header rules](#damaged-header-rules)
   2).
2. Data that runs past the end of the file, a member's or a comment's, gives the same
   listing and the same error. A comment that is cut is `None`.
3. In a volume set the message names the volume.
4. With encrypted headers, a cut inside a salt or IV, or before the first whole cipher
   block of a header, is a cut. After that block it is a cut only when the password is
   proven: in RAR5 by the archive's password check value, in RAR 1.5-4 by an earlier
   encrypted header whose checksum matched.
5. Without that proof the open raises `EncryptionError`, because a wrong password also
   gives a size that runs past the end. When the file ended inside that header, and only
   then, the message also names a cut or damage there as the cause if the password is
   right, and in a volume set the volume.

#### How the cut rules are applied

Measured 2026-10-01 on unrar 7.00 with `basic_nonsolid__rar4.rar` cut to 140 or 190
bytes: `unrar` lists the members before the cut, prints "Unexpected end of archive" and
exits nonzero. The sizes that rule 1 calls invalid are a RAR3 size below 7 and a RAR5
size vint over 3 bytes, the RAR5 note's limit, which keeps a header under 2 MiB. A cut
exactly at a header boundary lists the members before the cut, then warns: RAR5 writers
always close a volume with `ENDARC`, so a RAR5 walk that reaches end of file without one
emits `ARCHIVE_EOF_MARKER_MISSING` (`expected_marker="end_of_archive_block"`,
`format="rar"`, `observed_kind="absent"`) once per archive after the members, naming the
volumes that lacked it. That is TAR's missing-trailer rule: the listing completes, and
`DiagnosticPolicy.STRICT` refuses it after delivery. A volume in a set needs the block
too — its flags are what say another volume follows — so a set whose volumes all end in
`ENDARC` emits nothing. RAR 1.5-4 is left alone: old writers may omit the end block, so
its absence there is not evidence of a cut. With header encryption (`-hp`), each header
is a salt (RAR3, 8 bytes) or IV (RAR5, 16 bytes) and then whole 16-byte cipher blocks,
and a writer never stops part-way through one (rule 4). RAR3 has no password check
value, so the first encrypted header whose CRC16 matches is the proof: the walk already
takes a mismatch there as a wrong password, and the same test acquits as well as
convicts. A set has one password, so `parse_rar_volumes` carries the proof into each
later volume's walk. Rule 5's `EncryptionError` moves a password list on to the next
candidate. Its message adds the second reading: "if the password is right, the file ends
inside the encrypted header that starts at byte N, or that header is damaged". It comes
second because a wrong key on a small, whole archive also decrypts a size that runs to
the end of the file and gets the same message. It names damage too because damage in a
whole header garbles the size the same way. A header whose read did not run out of
ciphertext (a size under the minimum, refused inside the read, or a CRC16 mismatch over
a whole header) gets no such clause. The cut wording is one helper, shared with the
proven cut's `TruncatedError`. In a set the clause's offset is within one volume, so the
raised error names that volume, as the returned cut and damage strings do. RAR5 does not
take a CRC32 match as proof the way RAR3 takes a CRC16 one: RARLAB's `rar` writes the
check value with `-hp`, so an archive without one is crafted, and the walk keeps one
proof per format rather than add a second that only crafted input reaches. Each RAR3
header has its own salt, so the proof covers the password and not a later header's key:
a damaged later salt decrypts a garbage header, which is `CorruptionError`, or a cut
when its garbage size runs to the end of the file. The boundary cases keep their
plain-walk meaning: an `-hp` RAR5 that ends exactly where the next IV would start gets
the RAR5 warning above, and a skip past the end of the file is the packed-data
`TruncatedError`. An `-hp` RAR3 that ends exactly where the next salt would start is a
clean end, as in a plain RAR3 walk.

**Why a cut exactly between RAR 1.5-4 headers is not reported** (measured 2026-10-01,
unrar 7.00, on `basic_nonsolid__rar4.rar` and `encrypted_header__rar4.rar` cut at every
length). At each header boundary, plain and `-hp` alike, `unrar l` and `unrar t` list
the members before the cut and exit 0; every other cut length fails. Reading does not
catch it either: each member listed is whole, so its read succeeds, and the members
after the cut are never asked for. Since these writers may omit `ENDARC`, no reader can
tell "cut here" from "ended here". archivey follows unrar. Until this was settled the
`-hp` RAR3 case raised `CorruptionError` at open, which refused a file whose members
were all intact when only its 24-byte end block was gone, while the same cut on a plain
RAR3 file listed silently. RAR5 differs only because its writers always close with
`ENDARC`, which is what makes the warning above possible there.

#### End block rules

These rules are part of the guarantee about a damaged end block: each numbered rule is a
promise.

1. The report comes once for each volume whose end block is damaged. Its fields, and the
   way it names the volume, are in the docstring of
   `ArchiveEofContext`. `members_report().error` is
   `None`.
2. A header that fails its checksum is taken for the end block only when its type says
   so, it has the shape of one, and nothing but zeros comes after it, as far as the 1
   MiB of the check for trailing data. Any other is a damaged header ([Damaged header
   rules](#damaged-header-rules)). A damaged main header that passes for an end block
   gives an empty listing, with this report and `EMPTY_ARCHIVE`.
3. What a damaged end block says about a next volume is not believed. The set goes on
   when the volume's last member says that its data continues in the next one, and ends
   there when it does not. When it does and the next volume is not there, the listing
   ends in `TruncatedError`, as for any set with a missing volume.
4. With encrypted headers, rules 4 and 5 of the [Cut rules](#cut-rules) decide between
   damage and a wrong password.

#### How the end block rules are applied

The report (maintainer ruling 2026-10-03) reuses the missing-block diagnostic on
purpose: the damage is after the last member, where TAR also reports a bad trailer block
as `"nonzero"`. Measured 2026-10-03 on unrar 7.00, one CRC byte of the end block flipped
in `basic_nonsolid__rar4.rar` and `basic_nonsolid__.rar`: `unrar l` lists all six
members and exits 0 (RAR5 also prints "Corrupt header is found"), and `unrar t` tests
every member OK, then prints "Total errors" and exits 3. The parser records each damaged
volume and the block's offset in `RarArchive.end_block_damaged_volumes`; RAR5 signals
the block through `_RarEndBlockCrcError`, raised by `_read_rar5_block` in place of the
generic CRC error.

*Which header counts as the end block.* The type field is read from the same bytes
whose CRC failed, so it is not proof on its own: one flipped byte turns a MAIN or FILE
header's type into `ENDARC` (RAR5 `5`, RAR3 `0x7b`). A CRC-failed header is taken as
the end block only when its type reads as `ENDARC`, its shape is an end block's (RAR5:
no extra or data area, nothing after the end-of-archive flags; RAR3: no `LONG_BLOCK`
flag, header at most 20 bytes), and nothing but zero bytes follows it, as far as the
trailing-data scan's 1 MiB looks; a non-zero byte past that is unseen, as after an
intact block. A FILE header fails the shape. A MAIN header with no extra and no data
area passes it and is kept out only by the blocks after it, so a damaged one at the end
of the file lists as an empty archive with `ARCHIVE_EOF_MARKER_MISSING`; `rar` 7.00's
MAIN headers carry a locator record, which fails the shape. Anything else is a damaged
header (the rule after this one), including a damaged end block followed by a non-zero
byte. Zeros count as nothing because `rar` pads a volume with them (§2.2, trailing
data), so the same damage gives the same outcome on a padded and an unpadded volume.
What that adds to the window is the tail, not a shape: the damaged MAIN case above now
also holds when only zeros follow it. unrar 7.00 is laxer here: with the second FILE
header's type byte flipped to `ENDARC` in either `basic_nonsolid__` fixture, `unrar l`
lists only `file1.txt` and `unrar t` tests it OK and exits 3, dropping the other five
members. These checks bound accidental damage, not a crafted file, and that is enough:
a RAR 1.5-4 file cut at a block boundary already lists the same prefix with no
diagnostic at all, since writers may omit `ENDARC`, so spoofing a damaged end block
only adds a warning.

*Volume sets* (rule 3). `needs_next_volume` is whatever the volume's member headers
said, exactly as for a volume with no end block. When the set ends at the damaged
volume, later volumes the caller passed are not read, and the diagnostic names that
volume. This is stricter than `unrar t` on a set: on `tinyvol.part1.rar` with a damaged
end block, `unrar t` follows the split member into volume 2 and exits 0 without checking
volume 1's end block, while `unrar l` reports "Corrupt header is found" and exits 3.
archivey reports it, as `unrar l` does.

*Encrypted headers* (rule 4). The password is unproven in a RAR 1.5-4 `-hp` archive
whose end block is the first encrypted header (no members), and in any RAR5 `-hp`
archive whose encryption record has no check value. A damaged block whose type byte is
itself the damaged byte is not recognised as `ENDARC`, so it falls under the
damaged-header rule below.

*Bytes after an intact end block.* The walk looks up to 1 MiB past the block (past any
data area it declares, as for every other block, and past its AES padding under `-hp`,
as the walk's `data_offset` is a ciphertext offset) and keeps the first non-zero byte's
offset in `RarArchive.trailing_data_volumes`. The reader reports each volume's as
`ARCHIVE_TRAILING_DATA` (`expected_marker="zeros_to_eof"`) after the members, DR-3.
Zeros pass. The walk reads a single volume through a view that ends at the payload end,
so a signed PE self-extractor's certificate table is not reported ([`7z.md`](7z.md) §6),
nor is the rest of a PE program that holds a lone archive as a resource
([`topics/prefixed-archives.md`](../topics/prefixed-archives.md) §7);
`unrar` still reads the real file. An end block declaring a data area past the seekable range is
`CorruptionError`, as a FILE header's is. `unrar t` 7.00 exits 0 on such a file; 7-Zip
warns, for zeros too. Measured on the committed `rar` 7.00 sets
(`tests/fixtures/rar/README.md`): a volume that comes out at exactly the `-v` size is
padded with zeros up to it, and one that overshoots carries none. `tinyvol_hp.part1-3`
(`-v900b -hp`, 900 bytes) has 142 zero bytes after its end block and
`tinyvol_cut.part1-3` (`-v1500b`, 1 500 bytes) has 77; `tinyvol`, `tinyvol_m3` and
`tinyvol_cut_solid` overshoot (917, 917, 923 bytes) and have none. So the zero rule is
what keeps an untouched padded set clean. The 9 zero bytes at the end of
`tinyvol_rnn.rar` (RAR 1.5-4) are inside its end block, not after it.

*Ordering with a cut.* When the merged listing is also truncated (a later volume cut),
the reader raises `TruncatedError` before it reaches this diagnostic, as it does for the
missing-block one. That is deliberate: under a strict policy, emitting first would
replace the `TruncatedError` with a `DiagnosticRaisedError` about lesser damage.

#### Damaged header rules

These rules are part of the guarantee about a damaged header: each numbered rule is a
promise.

1. A header is damaged when it fails its checksum, or gives a header size that cannot be
   one (in RAR5, also a size field longer than 3 bytes), and rule 2 of the [End block
   rules](#end-block-rules) does not take it for the end block. A header whose checksum
   matches and whose fields are still invalid raises `CorruptionError` at open.
2. After a size that cannot be one, there is no place to go on from: the listing ends
   there.
3. Otherwise the next header is looked for where the damaged header's own sizes put it,
   and only when all its fields parse and its type is a file or a service record. The
   bytes are not searched for another header: that is what salvage mode does.
4. That place counts only when it is confirmed. In RAR5 the header there must pass its
   checksum, its fields must parse, and its type must be one that can follow. In RAR
   1.5-4, whose checksum is short, the one after it must pass too, or be the clean end
   of the volume; a damaged one in that place counts when its own sizes are confirmed in
   the same way.
5. Up to 8 damaged headers in a row are followed, confirmed by the header after the last
   one. When they are not confirmed, the listing ends at the first of them.
6. A damaged file header lists with the fields it holds. Listing it reports nothing;
   every read of it reports `MEMBER_HEADER_DAMAGED` before any of its bytes, so `STRICT`
   refuses that member and reads the others. Its data is still checked by the checksum
   it holds, and path safety, link and type rules apply to its fields as to any
   member's.
7. A damaged service header is not listed, and is reported as
   `MEMBER_HEADER_RECORD_SKIPPED`.
8. In a solid stream, a member with no checksum of its own raises `CorruptionError`,
   naming the damaged header, when it comes after a damaged service header with data.
   When it comes after a damaged member, it reports `DIGEST_UNVERIFIABLE` with
   `reason="after_damaged_header"`.
9. The set goes on to the next volume when a member with an intact header, or a listed
   damaged one, continues there, and the error comes after the members of all the
   volumes. When that volume is not there, the error is `TruncatedError`. Its message,
   like that of `CorruptionError`, names the first damaged header and in a set its
   volume.
10. From a pipe the same members list as long as the damaged member's data and the
    header that confirms it fit in 4 MiB. Past that the listing ends at the damage, and
    the error says that the archive read from a file would go on.
11. With encrypted headers, nothing after a damaged header lists. Rules 4 and 5 of the
    [Cut rules](#cut-rules) decide between damage and a wrong password.

#### How the damaged header rules are applied

**A damaged header after MAIN is followed by its sizes** (salvage step 1, maintainer
rulings 2026-11-07 and 2026-11-21;
`openspec/changes/archive/2026-11-21-salvage-step-1`). `unrar` does not
search past a damaged header, whatever the old text here said. `arcread.cpp`
(`ReadHeader50`, `ReadHeader15`) reports "the file header is corrupt", parses the
damaged header anyway and sets the next block's position from its own sizes. Measured
on unrar 7.00 with the third FILE header of `basic_nonsolid__.rar` (and its RAR 1.5-4
twin) changed: its last byte flipped, `unrar lb` lists all six members and exits 3; a
name byte flipped, it lists and `unrar x` writes `suXdir/file2.txt`; the size vint
damaged, it parses garbage and loses everything after ("Unexpected end of archive").

archivey does the same, with one check that `unrar` lacks. When a plain header after
MAIN fails its CRC (the walks catch the private `_RarHeaderCrcError`), the walk computes
the next position from the damaged header's data offset and data size (RAR 1.5-4: its
packed size, as `unrar` reads it). It goes there only when the header there passes its
CRC and may follow MAIN (FILE, SERVICE, ENDARC). In RAR5 that one CRC32 is the
confirmation (2⁻³² odds of a false match). In RAR 1.5-4 the header CRC is 16 bits, so
the header after it must pass too, or be the clean end of the volume (2⁻³²). The clean
end is exactly the end of the file, or an intact end block with only zeros after it. A
position past the end of the file does not count, although the read there is empty too:
a landing that passes its CRC16 by chance holds a random packed size, which points past
the end of almost any file, so counting it would make the odds 2⁻¹⁶. The cost is that
a damaged header followed by an intact last member that the file cuts short is not
followed, and that member is not listed (`_Rar3Walk._probe`). A second
header that is itself damaged confirms once its own sizes are confirmed, so damage two
headers apart is followed in both versions. A run of damaged headers is followed the
same way, up to `_MAX_DAMAGED_HEADER_CHAIN` (8) damaged headers per check (rule 5). One
that reads as MAIN, ENDARC, RAR5 `CRYPT` or anything else stops the walk (rule 3).

The check proves the landing is a header, not that it is the *next* one. A damaged size
that points at a real later header passes it, and the intact members between are
skipped with nothing to say so: in `basic_nonsolid__rar4.rar`, HEAD_SIZE 127 (was 53) on
the third header lands on `subdir/`, and `implicit_subdir/file3.txt` drops out. `unrar
lb` 7.00 and `lsar` list the same five, since they take the next position from the same
sizes. The pass still ends in `CorruptionError`. The damage text names the first four
followed headers and counts the rest.

A damaged FILE header is listed with the fields it holds (`RarMemberInfo.damaged_header`
records where it is), as `unrar` lists it. Its data is still checked by the CRC it
holds. Its name, type, mode, times and flags are checked by nothing, so every read of
it emits `MEMBER_HEADER_DAMAGED`: `open()` before the member opens, and a
`stream_members()` or extraction pass on its stream's first read
(`BaseArchiveReader._report_member_read`). Listing it emits nothing, so `STRICT` gives
the same listing and refuses only that member's read. A damaged SERVICE header is
skipped, as `unrar` and `lsar` skip it, and reported as a damaged service header
(`MEMBER_HEADER_RECORD_SKIPPED`, `record="header CRC"`). In a solid archive a member
with no digest after the damage has nothing to check its bytes: after a skipped SERVICE
header with data the solid state is known to be wrong (`unrar p` does not decode that
data), so its read raises `CorruptionError`; after a listed damaged member it reads
with `DIGEST_UNVERIFIABLE` (`reason="after_damaged_header"`). That ends at the first
compressed member with a clear solid flag, which restarts the decoder. A stored member
with a clear flag is itself in no doubt, but restarts nothing (`walk_solid_start`), so
the members after it stay marked. A synthetic archive for
`unrar` writes a damaged member's stored fields under a fresh CRC
(`read_stored_header(damaged=True)`), so `unrar` decodes it as from the original.

The pass still ends in `CorruptionError` after every member the walk reached, naming
the first damaged header (`RarArchive.damaged`), as `RarArchive.truncated` ends it in
`TruncatedError`. When the check fails, the walk stops at the damaged header as it did
before this change: the members before it list, then the same error. Damage after the
last member and a damaged MAIN header are unchanged (the end block rule above, and
`CorruptionError` at open).

*From a pipe* (rule 10; maintainer, 2026-11-21). The 4 MiB are what the forward source
keeps for a seek back (`rar.forward.KEEP_BYTES`); `_forward_hold_note` words the error.

*Fields parsed before the CRC.* RAR 1.5-4 parses a FILE header's fields before the CRC
check, because they give the bytes the CRC covers, so a parse error in a header whose
CRC also fails counts as the same damage. With the fields unparsed the true CRC range is
unknown, so that check uses the whole header, a deliberate approximation: it is exact
except for a header with old comment subblocks (`FILE_COMMENT`), whose CRC stops before
them. An invalid field under a matching CRC still fails the open.

*A RAR 1.5-4 block the walk does not read* (an old recovery or sub block, a standalone
old comment, any unknown type) is stepped over by its sizes only after its CRC16 passes
(rule 1; `_Rar3Walk._check_skipped_block`). The type byte is read from the same
unchecked bytes, so a FILE header with one damaged bit in it arrives here: until
2026-12-26 it was stepped over with its data, and the member was lost with no error,
where `unrar t` exits 3. Its type is not one that rule 3 follows, so the listing ends
there. The three exceptions are `unrar`'s (`ReadHeader15`): an old AV (0x76) or
signature (0x79) block is not checked, because old writers left its CRC16 unset; an old
Unix-owner block (0x77 with sub type `UO_HEAD`, 0x101, from RAR 2.x) is not checked,
because its CRC16 also covers the owner and group names, which follow the header outside
its size; and a standalone old comment's CRC16 covers its 13 fixed bytes. A FILE header
whose type byte turned into 0x76 is therefore still stepped over, as in `unrar`.
The data of an old sub block (0x77) or recovery record (0x78) is stepped over by the
size its header declares even with `LONG_BLOCK` clear, since `unrar` reads that size
without looking at the flag.

*A header size that cannot be one* (RAR 1.5-4: under 7 bytes, or too small for the
packed size its flags declare; RAR5: a size vint over 3 bytes) is read before the CRC
that covers it, so it is the same damage: the members before it list, then the
`CorruptionError` follows (`_RarHeaderSizeError`). There is no size to follow, so the
walk stops there. Until 2026-12-22 it failed the open, though `unrar lb` 7.00 lists the
members before it and a size one bit away, too large for the file, listed them as a cut.
In a main header it still fails the open.

*Volume sets.* The damaged header's size is not needed to find the next volume: its
first header is at offset 0 of a separate file. So `needs_next_volume` is whatever the
member headers the walk read said (CRCs intact, or a listed damaged member whose sizes
were confirmed), as for a damaged end block: a
member whose data continues chains the walk to the next volume, whose members are
listed, and the `CorruptionError` follows the whole listing and names the first damaged
volume. This is the missing-middle-volume ruling (DR-2: "read past the gap. list
everything in all available parts, then raise at the end"), and a damaged end block
then lists the same set whichever of its bytes was hit; only the report differs. In
practice such a header is the volume's end block, since a member that continues is the
volume's last. With no continuing member the set ends at the damaged volume. When the
next volume is also missing, the reader raises the usual `TruncatedError` and its
message names the damaged header as well.

*Split flags and names* (`_damaged_split_continues`). One damaged byte can set a
followed header's `SPLIT_BEFORE` or `SPLIT_AFTER` flag or change its name. The split
merge used to trust all three: `Mismatched RAR split continuation` then failed the open
with nothing listed, the same flag on the first volume's first member gave "Need first
volume", and a wrong `SPLIT_AFTER` ended the read pass at that member with
`TruncatedError`. When either header of a possible merge is damaged, the walk decides
instead. A continuation is never in the volume of the part it continues, so inside one
volume a damaged header's `SPLIT_BEFORE` is cleared and the member is listed on its own,
and a damaged header's `SPLIT_AFTER` is cleared when another member follows it. The same
`SPLIT_BEFORE` on the first volume's first member is cleared, and a damaged last
member's `SPLIT_AFTER` is cleared when the volume's intact end block says no volume
follows (`_settle_damaged_split_after`). An intact header's `SPLIT_BEFORE` is not
cleared, so one after a damaged member in the same volume is still refused. (A member
merged from a damaged first part and an intact last one carries `damaged_header`, so its
last part's `SPLIT_AFTER` is cleared when another member follows it in that volume,
where it is false anyway.) Across a volume boundary the intact header's flag decides
(both damaged: both flags must agree), and the names are not compared. The merged member
keeps its first part's name and its `damaged_header`, and its data is still checked by
the last part's digest. Whether the walk goes on to the next volume is the volume's last
member's `SPLIT_AFTER`, which an intact end block overrides. So with no end block, or a
damaged one, a damaged last member's `SPLIT_AFTER` still decides, as the *Volume sets*
paragraph says, and a damaged flag on an earlier member does not. Measured with `unrar`
7.00: `SPLIT_BEFORE` set on the second header of `basic_nonsolid__rar4.rar` or
`basic_nonsolid__.rar` lists all six members, and one damaged name byte in either part
of `tinyvol` tests `payload.bin` OK under the first part's name. archivey lists and
reads the same.

*Encrypted headers* (rule 11). A damaged encrypted header is not followed because the
next header's IV or salt would come from a size no CRC checked, and `unrar` stops there
too.

#### Extra record rules

A RAR5 file header ends in an *extra area*: a list of optional records (checksum, times,
link target, encryption, version), each with its size. These rules are part of the
guarantees about a damaged record: each numbered rule is a promise.

1. The area is the last bytes of the header, as many as the header says. Bytes between
   it and the fields before it are skipped and reported. A size as large as the whole
   header, its CRC and size field included, or larger, raises `CorruptionError`. An area
   that would overlap those fields is not read, and the member is treated as in rule 4.
2. A record of a type that archivey does not know is skipped with no report. One that it
   knows and cannot parse is dropped and reported, and the records after it are read.
3. The number of dropped records is bounded for each member, so that a crafted area
   cannot cost one report for each of its bytes.
4. Past that bound, or after a record whose size cannot be used (it cannot be read, it
   is zero, or it runs past the header), the rest of the area is not read. The report
   says so, and names which of these it was.
5. A member whose encryption record does not parse lists as encrypted, with a report.
   Each read of it raises `CorruptionError` that names the damaged record. The other
   members list, and the listing then ends in `CorruptionError`. A later compressed
   member of the same solid stream raises `CorruptionError` too, because it needs data
   that nobody can decrypt. No read or pass reports a password as wrong that a check
   value confirmed. In a pass from a pipe, a later member with data is refused.
6. A member whose area was not read to its end lists as encrypted, because the record
   may be in the rest. The archive does not list as encrypted for that reason alone.
7. When a member of rule 6 is stored without compression, its bytes are checked against
   the checksum that is left before any of them is returned, with no `unrar`. A
   mismatch, or no checksum left, raises `CorruptionError`, and the second names the
   damaged header.
8. No writer stores two records of one kind. Of two link records the last decides, as
   in `unrar`, also when it is of type 0 and so makes the member a plain file with
   data (DR-6). A file version record with the number 0 changes nothing. A second
   version number is dropped and reported under rule 2: `unrar` writes both into the
   name (`a.txt;1;2`).

The reasons and the measurements are in §6.

### 1.1 Quick Open (QO)

RAR5 can store a SERVICE named `QO` after the FILE stream (before recovery records and
`ENDARC`). MAIN extra 0x01 is the locator: the distance from MAIN to that SERVICE. Each
QO record is a CRC'd copy of a FILE header plus an offset back to the original header,
so `data_offset` is `QOHeaderPos - Offset + header_size`. The payload is stored bytes
(`compress_type` 0x30); we do not run the unpacker on it. Packed member data is not
stored twice.

```
  MAIN  [CMT?]  FILE | packed   FILE | packed   …   QO   [RR?]  ENDARC
                       ▲                 ▲               ▲
                       not in QO         in QO           └── MAIN locator
```

WinRAR's switch is `-qo-` none, `-qo+` every FILE header, default **AUTO**
(`QOPEN_AUTO`): copies **only for relatively large files**, local headers for the
rest ([`-qo` docs](https://documentation.help/WinRAR/HELPSwQO.htm)). Measured
(RAR 7.00): `rar a -m0` with a 240-byte file and a 10 KiB file wrote a 55-byte QO
containing only the 10 KiB name; `-qo+` wrote all three (including the directory).
`rar a` onto an existing archive **rewrites** QO at the new end with the new member
included — it does not leave FILE after the old QO.

**Listing:**

1. Follow the locator and parse QO into FILE copies keyed by `header_offset`.
   Only the first MAIN of a volume is asked. `unrar` 7.00 accepts a repeated MAIN
   (`unrar lb` lists past it), and each try reads a QO payload of up to 16 MiB, so
   following every MAIN's locator let a crafted archive buy that read again with
   each 17-byte MAIN (13 bytes at the format minimum): measured at about 50 ms of
   parse per extra MAIN (DR-9a).
2. Seek back to after MAIN and walk. `CMT` is a normal SERVICE. When `tell()`
   is a FILE in the map, emit those copies in order and seek to the end of
   the consecutive run (the chain is in memory; one seek). AUTO holes — small
   files QO omitted — are not in the map, so their local headers are parsed.
3. After QO, keep walking — recovery records, `ENDARC`, and any FILE a writer
   left past QO. A QO copy whose `header_offset` the walk never hits is not a
   member: `unrar` too substitutes a copy only for a header it reaches (pinned by
   an `unrar lb` oracle). When the walk ends at an end block read whole, the QO
   header reports such copies as `MEMBER_HEADER_RECORD_SKIPPED` with their count,
   and the listing stays as the walk found it. `rar` writes one copy per header it
   caches, so a leftover copy means a damaged or crafted QO, and a strict policy
   can refuse it. A walk that was cut or stopped at a damaged header leaves copies
   unreached for that reason alone, so it reports nothing. A damaged end block with
   only zeros after it stops nothing, but it already makes the archive corrupt, and
   the claim would rest on a header whose CRC failed, so it reports nothing either.
   The report goes on the damaged-service-header channel (`_qo_unmatched_copies`)
   but stays out of that channel's cap: there is at most one per volume, it
   retains nothing attacker-sized, and the cap's overflow message says each header
   it counts was not read to the end, which is not true of this one.

When `-qo+` copied every FILE, the first FILE after MAIN (or after `CMT`) is
in the map and the chain is one seek to QO. UnRAR (`qopen.cpp`) does the same
work the other way around: it walks FILE headers and substitutes the QO copy
on a hit. We start from QO and skip the hits. The win is seeks, not local CPU:
parsing the copies is a bit slower than a FILE walk on a local disk (per-record
`BytesIO`, two CRCs) and cheaper when the source is high-latency.

Member `-p` encryption does not encrypt the QO SERVICE; the FILE
copies still carry encryption extras, and listing uses them. Header-encrypted
(`-hp`) archives put ENCRYPTION first, so the plaintext QO name is absent and we
skip QO (`hdr_enc is not None`); even after decrypt the copies are IV+ciphertext
and `data_offset` misses AES padding. Packed, split, encrypted, CRC-bad, or
locator-field-0 QO also falls back to walking every FILE header. §6.

Measured on `rar a -qo+` (RAR 7.00): every `RarMemberInfo` field `_to_member`
and the stored-read path use matches the FILE walk, extras included (xtime, hash,
redir, encryption, version, owner). Forced QO is stored even at `-m3`/`-m5`;
RAR 7.00 did not emit a packed QO.

**Two on-disk generations hide behind one magic.** `Rar!\x1a\x07\x00` is the RAR3 family —
which is RAR 1.5, 2.x and 3.x, all one block layout, reported as `format_version == "4"` —
and `Rar!\x1a\x07\x01\x00` is RAR5. They disagree about nearly every metadata question, so
the reader is version-conditional almost everywhere:

| | RAR3 family (`version 4`) | RAR5 (`version 5`) |
| --- | --- | --- |
| Timestamps | DOS wall clock → **naive** `datetime` | Unix/FILETIME → **aware UTC**, sub-second |
| Symlink target | stored as the **member's data** | a **header redirect**, no data stream |
| Symlink digest | a genuine CRC32 of the target string | **none surfaced** — the field covers zero bytes (§2.2) |
| Names | dual fields: a compressed UTF-16 name plus an 8-bit name | one UTF-8 field |
| Data encryption | AES-128-CBC from RAR 3.x on, keyed by 2¹⁸ rounds of WinRAR's variant of SHA-1 (§3); RAR 1.5 and 2.x members use older proprietary ciphers. Only `unrar` decrypts member data. No check value | AES-256-CBC, keyed by PBKDF2-HMAC-SHA256 at `1 << kdf_count` rounds (a `kdf_count` above 24 is refused as corrupt). The encryption record usually carries a 64-bit password check |
| Header encryption | no check value — a wrong password is only visible as a structural failure | `ENCRYPTION` block usually carries a check value |
| Encrypted-member digests | plain | key-**tweaked** MACs when `XENC_TWEAKED` is set (§2.2) |

The absent RAR3 check value is why a wrong header password used to surface as
`CorruptionError` and abort a whole candidate list on the first wrong entry
(F1, fixed — candidate iteration works on RAR3 today, §8).

#### Link target rules

These rules are part of the guarantee about RAR 1.5-4 symlinks: each numbered rule is a
promise. They say what a read of the target does; `read_link_targets`, for every format,
says whether there is one ([Link targets stored as
data](../topics/reading-members.md#1-link-targets-stored-as-data)).

1. A target that is stored without compression is read from the archive itself. No
   program runs for it, also in a solid archive.
2. When it is also encrypted, in one part, archivey decrypts it with `cryptography`. The
   password is the one that a read of the member would use, so a password provider can
   be asked. The target is set only when it matches the member's CRC-32.
3. When an encrypted target cannot be had, `link_target` stays unset, the listing goes
   on, and `SYMLINK_TARGET_UNAVAILABLE` gives the reason: `password_required` when there
   was no password, `password_or_damage` when the CRC-32 does not match, and
   `target_data_encrypted` when archivey cannot decrypt it (compressed, split between
   volumes, RAR 2.0's cipher, or no `cryptography`).

#### Why link targets can be out of reach

Storing the target as data means a RAR3/4 symlink can arrive with its target out of
reach, where a RAR5 redirect never can — the redirect is in the header, which the reader
has already parsed by the time anyone asks. Rule 2 gives the same listing with a
password as a plain archive gives, as in ZIP and 7z (maintainer decision 2026-10-16).
RAR 2.9-4 has no password check, so a wrong password and damage look the same. All the
reasons:

| `reason` | When | Archive records a target |
| --- | --- | --- |
| `password_required` | Link target rule 3 | yes |
| `password_or_damage` | Link target rule 3 | yes |
| `target_data_encrypted` | Link target rule 3 | yes |
| `target_data_split_across_volumes` | the target is split across volumes and a part was not found (a complete split target is joined and read) | yes |
| `target_data_compressed` | the target is LZ-compressed rather than stored M0 | yes |
| `no_target_data` | an unencrypted member's declared and packed sizes are both zero | no |
| `target_empty` | an encrypted member's sizes are both zero: it goes through the decrypting read, which returns no bytes, and the shared empty-target report names it | no |

The code is in `ARCHIVE_INTEGRITY_CODES`, so a strict `DiagnosticPolicy` refuses such
an archive; a lenient one lists the member as a link with no target. The last column is
what extraction does with it: `no_target_data` and `target_empty` are the archive's own
omission and report `ExtractionStatus.LINK_TARGET_UNAVAILABLE` (`docs/extracting.md`);
the other five are targets the archive carries and this read could not reach, so they
stay per-member failures governed by `OnProblem`. `password_required` is kept for a target
this read can decrypt, as in the ZIP and 7z readers, so a password really is what is
missing; a target it cannot decrypt is `target_data_encrypted`, because a correct
password does not change that answer.

A target the direct read does reach is checked twice before it is used. Its declared
size must equal its packed size, since a stored target is its packed bytes; a header
that declares more would have the read run into the next header. Then the bytes are held
to the member's data CRC32, since the header CRC does not cover the data. On either
mismatch the read raises `CorruptionError`, and it is reported as ZIP and 7z report a
damaged target (`_report_unreadable_link_target`): by the listing, or by a
`stream_members()` pass when it reaches the link (solid or not; the read goes straight
to the archive, not through the `unrar` pipe), and once only. The link stays
listed with `link_target` unset, `SYMLINK_TARGET_UNAVAILABLE` carries
`reason="target_data_damaged"` (so a strict policy refuses the archive), and opening or
extracting the link raises the fault. A RAR5 redirect needs no such check, since its
target is a header field covered by the header CRC.

The RARLAB writer produces only the encrypted case in practice — it stores every
symlink target M0, which is why `target_data_compressed` has no fixture.

**Solidity is archive-wide and its blocks are invisible.** RAR exposes no per-solid-block
boundaries, so `ArchiveInfo.is_solid` is one flag and `CostReceipt.solid_block_count` is
`None` by construction rather than by omission. Consequences: a whole streaming pass is
**one** `unrar` process whose stdout is an undelimited concatenation of payload members;
splitting that back apart relies entirely on the archive's own declared sizes *and* on
knowing exactly which member kinds `unrar` emits bytes for, which is version-dependent —
get it wrong for one kind and every later member is offset (tracked internally); and a
random open of a solid member is a **fresh whole-archive decode** inside `unrar`, one
process per open, because there is no earlier point to resume from.

## 2. The pipeline here

Each stage: who does the work, what is RAR-specific rather than general, what is refused —
and, for the stage that delegates, what crosses the boundary.

### 2.1 Identify

Two magics at offset 0 and two extensions, `.rar` and `.cbr`. Comic-book aliases
across containers are `.cbr` → RAR, `.cbz` → ZIP, `.cbt` → TAR, `.cb7` → 7z.
Magic still wins; a ZIP named `.cbr` (the usual mislabel) opens as ZIP and emits
`FORMAT_EXTENSION_CONFLICT`. Same for the other aliases. Both magics are also
the scan needles for a prefixed archive, deliberately rather than their shared
`Rar!\x1a\x07` prefix: matching each id separately resolves RAR4 vs RAR5 at the
hit instead of re-reading to disambiguate.

The hit validator (`internal/backends/rar/detect.py`) is the **main header that follows
the marker**, and it is checksummed, which makes it a stronger validator than ZIP's
field-range checks:

- **RAR5** — read the first block's declared length (capped at 64 KiB for identity, well
  under the parser's 2 MiB header cap), verify its CRC32, then require the block type to be
  `MAIN` or `ENCRYPTION`. A CRC failure after a plausible header is `DAMAGED`, not
  `NOT_THIS_FORMAT`: the payload was identified and is broken, which a later evidence
  ledger can use.
- **RAR3** — require block type `0x73` (`MAIN`), a header size between the structural
  minimum and 64 KiB, and a matching 16-bit header CRC.

Everything else about finding an archive behind a stub — the cue tiers, the 2 MiB
`SFX_MAX`, why validation is the correctness gate and the cue only a cost gate — is shared
and lives on [`topics/prefixed-archives.md`](../topics/prefixed-archives.md). RAR's own
residue is the two-needle choice above, the CRC-checked validator, and the fact that
`SFX_MAX` is shared with the parser's *own* stub scan (`rar.headers`) so the parser and
the detector cannot disagree about how far to look.

A self-extracting **and** split RAR set (`rv.part1.sfx`, `rv.part2.rar`, …) is joined
from any part — the `.sfx` (or `.exe`) first volume shares the `partN` stem with later
`.rar` volumes. 7-Zip's stub-only `vol.exe` (no archive magic) follows the split first
volume beside it, including under `format=`. An old-scheme SFX first volume (`name.exe` /
`name.sfx` beside `.r00`) is discovered the same way as `name.rar` + `.r00` — prefer
`.rar` when both exist. A 7-Zip numbered split (`vol.exe` + `vol.exe.001`, no `.r00`)
is still not an old-scheme set; stub-follow owns that shape.

### 2.2 Open and list

`rar/rar5.py` parses RAR5 `QO` copies then walks, skipping FILE headers already
in the map; no `unrar`, no `rarfile`. `reader.get()` and name lookup are served
from that table. FILE headers QO omitted are parsed. §1.1.

**Volumes are resolved before parsing.** `name.partN.rar` (RAR5 and newer RAR4), an SFX
first volume `name.part1.sfx` / `name.part1.exe` beside later `.partN.rar` parts, and
`name.rar` (or an old-scheme SFX `name.exe` / `name.sfx`) + `name.r00`, `name.r01`, …
(older RAR4) are all discovered from any member of the set — the old scheme by walking
names from volume 1 under unrar's rule (one added to the letter's character code, so
`.r99` → `.s00` and `.z99` → `.{00`) until a name is missing, then the rest of the
listing's old-scheme names by number (`rar_volume_number`), taken only when the file starts
with a RAR signature, since the shape also matches Info-ZIP's `backup.z01`. Every old-scheme name, volume 1's included, is matched
case-insensitively from one directory listing, except that an SFX stub is an entry
point only when `<stem>.r00` or `<stem>.R00` exists with the stub's own base spelling
(a fast reject that avoids a listing on every `.exe` open). Of two `.partN` files with one
number in different padding (`q.part2.rar` and a stray `q.part02.rar`) or, on a
case-sensitive filesystem, in different case (`Q.PART2.RAR`), discovery takes the name
opened as spelled, then the one padded like the name unrar
predicts, then that name as spelled, then one spelling the base as the opened name does,
then a `.rar` over an `.exe` / `.sfx`, then the lowest name. That is unrar's rule: it goes
back to volume 1 keeping the opened name's spelling and padding and adds one to the number
for each next name, widening the padding once the number outgrows it (from `q.part1.rar`,
part 10 is `q.part10.rar`, not a stray `q.part010.rar`), so measured on unrar 7.00
`unrar t q.part1.rar` is All OK beside the stray and never opens it, and from `q.part02.rar`
it looks for `q.part03.rar`. It took the first match in directory listing order before, which
read the stray as volume 2. A set renamed to mixed widths (`q.part1`, `q.part02`, `q.part03`)
still joins, where unrar stops at "Cannot find volume q.part2.rar". A discovered volume that is
a symlink is refused (`OpenError`), and `ArchiveyConfig.discover_volumes=False` reads only the
named file, in `resolve_source` and in the reader's own `RarSpool.open_shared` walk;
`unrar`, run on volume 1's path, can still open later volumes by name (threat model
"Volume discovery trusts the folder"). Headers are then read across the volumes
in order with split members stitched into one logical member.
`ArchiveInfo.is_multivolume` is `True` and `ArchiveInfo.extra["rar.volume_count"]`
carries the count.

#### Missing volume rules

These rules are part of the guarantee about sets with volumes missing: each numbered
rule is a promise.

1. A volume is missing when the last one read says that another follows and there is
   none, or when the volumes were found by name and a number is absent, 1 included. A
   list of volumes is taken as numbered from 1, with no gap.
2. Every member with a header in the volumes present lists, and the listing is the same
   from whichever of them is opened. It then ends in `TruncatedError`, which names the
   missing volumes.
3. A member that is whole in the volumes present reads, with `unrar` and with `unar`.
   One with data in a missing volume raises `TruncatedError` when it is read, before any
   program runs. In a solid archive so does every member after the missing volume. No
   data is joined across a gap.
4. `extract_all()` writes the members that read, and ends in `TruncatedError` whatever
   `on_problem` says. With `"stop"` it stops at the first member that does not read;
   otherwise, by default too, it goes on past the gap.
5. One volume of a set, opened alone, is such a set. The exception is a later volume
   passed as a stream, which has no name to number it: it raises
   `UnsupportedFeatureError` when its headers mark it as a later one. In RAR 1.5 and 2.x
   they do so only when its first member began in an earlier volume; without that mark
   it lists as a first volume.
6. What only volume 1 holds, such as the archive comment, is absent when it is missing.

#### How a missing volume is handled

The error uses the channel of a cut file (`RarArchive.truncated`, set by
`mark_missing_next_volume`): "list everything in all available parts, then raise at the
end" (ruled by davitf, 2026-10-06, for a missing volume 1 too). `unrar t` does the same
for a missing last volume: every complete member OK, then "Cannot find volume". When the
names number the volumes with a gap, the reader passes those numbers to
`parse_rar_volumes`, which checks each RAR5 volume against its own number. The member
that ran into the gap keeps `split_after`; the continuation that opens the volume after
it is listed on its own with `split_before`, as `lsar` lists it, and `unrar` warns "You
need to start extraction from a previous volume" for it. Either flag left on after the
merge refuses the read (`_missing_data_error`). Past a gap in a solid archive `unrar`
gives checksum errors.

**A member whose packed data the file cuts is refused before `unrar` runs.** The listing
already raises `TruncatedError` for such a file, but `members_report()` and a pass still
list the member, so a read reaches it. `unrar` cannot say why it fails there: it exits 3,
which for an encrypted member with no output is also the RAR4 wrong-password answer
(§5), and the bytes it writes for the gap can fail the digest as corruption before
the exit code is read, which depends on timing. So a member that a
program would decode, and whose data ends past the end of the source, raises
`TruncatedError` from the listing's numbers (`_cut_data_error`), as a missing volume
does. A stored plaintext member archivey slices itself still reads up to the cut and
then raises `TruncatedError`, as TAR, ZIP and ISO members do. A stored encrypted member
reads differently in the two modes: `open()` decrypts it with `cryptography` and reads
up to the cut, but a solid pass hands it to `unrar` and so refuses it before any byte,
since what `unrar` writes for the gap cannot be verified (DR-1). Measured with
`unrar 7.00` on `encryption__.rar` cut to 260 bytes, inside its second member: `unrar t`
prints that member's checksum error and "Unexpected end of archive". Before, the same cut read as
`EncryptionError` (wrong password) or as a digest `CorruptionError`, depending on the
access mode and on timing. A member past a gap is read by
pointing `unrar` at the first volume after the gap (`RarSpool.unrar_path_for`), the way
`unrar` reads such a set opened there; for that a gapped set is always staged, under
names that keep each volume's number, and so is `unar`'s private directory. For rule 5,
a later volume is recognised by RAR5 MAIN's volume number, by the RAR 3.0+ end block's
volume number (`EARC_VOLNUMBER`, flag `0x0008`), or by a first member that continues an
earlier volume; the path case catches that refusal ("Need first volume") and parses the
volume again under its name's number. `unrar` lists an unmarked RAR 1.5 / 2.x one as
volume 1 too. (RAR 3.0+ also sets MAIN flag `0x0100` on volume 1, measured on the RAR
6.24 `tinyvol_rnn` fixtures; its absence does not mark a later volume, since RAR 1.5 /
2.x predate it.) Explicit sequences are still read as `1..N`. An explicit sequence of
volume *paths* is used as given, with no discovery: headers are read
from those files in that order. For a discovered set and an explicit one alike, `unrar` is
pointed at the first file in place only when its own next-volume rule, run from it, finds
exactly the files parsed and nothing past the last, and no volume path holds `*` or `?`
(§"The argv is constructed defensively" below). That rule follows the MAIN header's naming
flag, not the names on disk: an old-scheme set renamed `x.part1.rar`, `x.part2.rar` is
continued from `x.part1.r00`, a file archivey never parsed. Otherwise, on the first read
that needs `unrar`, the files are symlinked — hard-linked where a symlink is
refused — into a temp directory under the set's own names, and copied within
`SpoolLimits` only where neither link works. `unar` always gets such a directory. An old-scheme
set is staged as `.rar`, `.r00` … `.z99` and then on past `z` (`.{00`, `.|00` …), because
unrar's next-volume rule adds one to the letter's character code and never switches to
`partN` for an old-scheme set: measured, unrar 7.00 reads 1 500 volumes named that way,
and stopped at 901 when the 902nd was staged as `partN`. `unar` 1.10 reads 901 old-scheme
volumes whatever their names and calls the member damaged, so a longer set is refused
for it (`UnsupportedFeatureError` naming unrar). Stream
volumes are copied into a temp directory named `…partN.rar` so `unrar` can walk the set
later (P11 again) — and the **names** are the point, not just the seekability: `unrar`
discovers later volumes by filename on disk, so neither a `memfd` nor a byte-concatenation
serves them. Measured on the two-part `tinyvol` fixture, where the whole payload is 1 600
bytes: part 1 on disk beside its sibling gives rc 0 and all 1 600, part 1 as an anonymous
`memfd` gives **rc 3 after 839**, and the two volumes concatenated into one file give the
same **rc 3 after 839** — both stop at the volume-1 boundary.

**Header encryption is archivey's own work**, on both generations (`rar/crypto.py`).

**Data encryption is `unrar`'s, and `unrar` takes one password.** A list is therefore
resolved before the spawn. A RAR5 member's encryption record carries the same PswCheck
the header block does, so the reader tries the candidates against it (known-good, then
the list, then the provider, per [`passwords.md`](../topics/passwords.md)) and hands
`unrar` the one it accepts. The winner is cached per salt, KDF cost and check; `rar`
writes one salt per run, so an archive usually costs two key derivations per candidate
tried (PswCheck, then HashKey; three when archivey decrypts a stored member itself), not
two per member. The cost of each derivation is the archive's `kdf_count`, and an archive
that salts every member defeats the cache; `DecoderLimits.max_key_derivation_rounds`
bounds the total (threat-model O18). The tweaked-digest HashKey comes from the
password the member is decoded with (`_digest_password`), so a pass makes a member's
digest checks only once its process has started, when a provider has answered. A pass
(`stream_members`, one `unrar p` for the whole archive) and a plain member of a solid
archive use the first RAR5 member's winner. **RAR3/4 data has no check value**, so a
candidate list is judged by decoding, under the shared rule in
`password_confirm.attempt_with_confirm`: each candidate runs a bounded probe (`unrar p`
of the member, read to at most 64 KiB, then stopped), a candidate the probe confirms (a
member that fits the prefix, CRC matched) wins at once, and when several survive, each
in order is decoded to the member's CRC. A stored member's probe is native instead, and
so is its read: AES-CBC with the member's key, CRC over the plaintext (BLAKE2sp for a
member with no CRC32; a RAR5 tweaked digest after `ConvertHashToMAC`), no `unrar`
(`_stored_check`). In a non-solid archive each encrypted member is judged on
its own data; a solid archive, and the pass over a whole archive, judge once on the first
encrypted member (solid) or the smallest (non-solid). One distinct password still goes to
`unrar` unjudged, and so does an `-hp` archive's header password. A RAR5 member whose
record has no check value, or whose check fails its own SHA-256 checksum, is handled the
same way in a non-solid archive. In a solid one it takes the solid rule above: the winner
of the first member whose check can judge a candidate, and the decode rule only when no
member has one.

**A partial read of a member no check vouched for emits `ENCRYPTED_MEMBER_UNVERIFIED`**
(`check="no_password_check"`). RAR3/4 data has no check to accept a password on at all:
a wrong one shows up only as `unrar`'s exit code or a digest mismatch (table below), both
at the member's end, and `unrar` streams what the wrong key decoded before either.
Measured on unrar 7.00 with `unrar p -inul -p<wrong>`:

- **Stored:** every wrong password returns the member's full length of garbage, then exit
  3. Measured on a scratch copy of the archivey-dev `encryption_with_symlinks__rar4.rar`
  fixture, whose stored encrypted symlinks were retyped as regular files (the attribute
  word and header CRC16 changed, nothing else); not committed.
- **Compressed:** 63 of 200 wrong passwords (`wrong0`..`wrong199`) returned bytes for the
  14-byte `secret.txt` in `encryption__rar4.rar`, and 55 of 200 for the solid
  `a.txt` in `tests/fixtures/external/rar4_solid_encrypted_libarchive.rar`. The rest
  emit nothing and exit 3. The "a compressed one trips the decompressor first" guess held
  for two thirds of wrong keys, not all: a small member's garbage can decode to a
  plausible LZ or PPMd block.

So a caller who reads a prefix and closes got the wrong key's bytes with no signal, the
ZipCrypto shape. The reader wraps the member stream in the same
`UnverifiedPasswordReadWatch` ZIP and 7z use, on every data path (named `unrar`, `unar`,
and both solid passes). What is not watched: a RAR5 member whose own record carries a
usable PswCheck (64 bits, strong enough to accept a password on), and any member of a
header-encrypted archive, whose headers the password already decrypted past one CRC
after another. A RAR5 member with no usable check of its own is watched, even in a solid
archive whose password another member's check picked; that record is hostile or damaged,
and over-reporting an advisory code costs less than a silent wrong-key prefix. With the
`unar` program the question does not arise for RAR3/4: it refuses that data outright (§3).

A wrong key read **to EOF** on a member that did emit bytes fails the fused length or
CRC check. Where the watch above applies, nothing confirmed the password, so the read
raises an `EncryptionError` that says the password may be wrong or the data damaged, as
ZipCrypto, 7z and ARJ do (`RarReader._content_error`; maintainer, 2026-12-23). On a 100
000-byte member most wrong keys stop the decoder early, so the length check matters as
much as the CRC. The price is that damage under the right password reads the same way.
Where the password is confirmed, the mismatch stays `CorruptionError`.

Each encrypted header is its own AES-CBC message (RAR3: 8-byte salt; RAR5: 16-byte IV)
padded to a 16-byte block. `_HeaderDecryptStream.tell()` is the **ciphertext** cursor,
including that padding — that is the correct `data_offset`, because packed data and the
next header's salt/IV start after the padded ciphertext, not after the logical
`header_size`. The walk reads it, and the raw handle's `tell()`, through
`_archive_offset`, which names what both mean. Leftover bytes in `_buf` are the unread
tail of the last decrypted block. Mid-header that tail is still-owed plaintext; after `header_size` it is AES padding.
Either way, subtracting `len(_buf)` from `tell()` is wrong: on the committed
`encrypted_header__.rar` / `encrypted_header__rar4.rar` fixtures every FILE
`header_size % 16 != 0`, and that counterfactual fails the parse
(`CorruptionError` / `EncryptionError`). The decrypt stream has no `seek`; packed-data
skips go through the underlying `source` after the wrapper is discarded. CBC *can*
reposition by taking the preceding ciphertext block as the IV — `AesDecryptStream`
does — but the parser never needs it, and this wrapper's `tell` is the ciphertext
cursor rather than a plaintext offset.

The decrypt *stage* (`open_aes_decrypt_stage`) is shared with 7z; the pull stream
(`AesDecryptStream` in `streams/crypto.py`) is not a replacement. That class is
the 7z member-data wrapper: `owns_inner` (default borrow), plaintext `tell`/`seek`,
unbounded `read(-1)`. Header parsing still needs a `tell()` that is archive offset
for both arms of the walk (`header_fd` is either the raw handle or the decrypt
stream) and a wrapper that must not report seekable on an unbounded mid-file
handle. Ownership is no longer a divergence — both borrow. Keep the header stream.

``_HeaderDecryptStream.read`` has no 8 KiB cap. Per-header size is the
caller's: RAR5 refuses `hdrlen > _RAR5_MAX_HEADER` (2 MiB) before the body
read; RAR3 `header_size` is a 16-bit field. A tighter cap here used to reject
a well-formed encrypted header as `EncryptionError("…wrong password?")`.
Unbounded `read(-1)` is still refused. The encrypted wrong-password path
decrypts at most one garbage-sized header (then CRC fails and the walk
rewrites that as `EncryptionError`); that is strictly less work than the
unencrypted walk already allows.

#### Name rules

These rules are part of the guarantee about names: each numbered rule is a promise. How
`fallback_encoding="auto"` guesses is in [`member-model.md`](../topics/member-model.md)
§2, and how extraction writes a lone surrogate is in
[`extraction.md`](../topics/extraction.md) §2.

1. A RAR5 name is UTF-8. Bytes that are not stay as lone surrogates (`surrogateescape`),
   in a link's target too. Two names that differ only in such bytes stay two members.
   `name_encoding` is then `"surrogateescape"`, and `fallback_encoding` does not apply.
2. Such a RAR5 name reports `MEMBER_NAME_ENCODING_MISMATCH`, which `STRICT` refuses. Two
   forms that RAR itself writes are not reported: a lone surrogate in three bytes
   (`ED A0..BF xx`), and a value from U+110000 to 0x1FFFFF in four bytes. A surrogate
   pair in two times three bytes, an overlong form and a lead byte from `F8` are.
3. A RAR 1.5-4 name with a UTF-16 field is that text. A surrogate without its partner
   stays in the name, and the member still reads.
4. A RAR 1.5-4 name with only 8-bit bytes reads as UTF-8 when the bytes are valid UTF-8,
   whatever the Unicode flag says. If not, it is decoded with `fallback_encoding`, or
   under `"auto"` with the guessed codec when it decodes the name. Otherwise it is cp437
   when the member comes from DOS, OS/2 or Windows, and windows-1252 from any other
   system. A byte that the codec leaves undefined stays as a lone surrogate.
5. A name that went through that fallback reports `MEMBER_NAME_FALLBACK_ENCODING` with
   the codec.
6. 8-bit bytes are never read as UTF-16.

#### Comment text rules

These rules are part of the guarantee about comments: each numbered rule is a promise.

1. A RAR5 comment is UTF-8, and `fallback_encoding` does not apply.
2. A RAR 2.9-4 comment with the Unicode flag is UTF-16LE. A surrogate without its
   partner stays.
3. Any other RAR 1.5-4 comment ends at its first NUL. It reads as UTF-8 when the bytes
   are valid UTF-8, else with `fallback_encoding`, else as windows-1252. It is never
   guessed: under `"auto"` it is windows-1252. It is never read as UTF-16 either.

#### How names and comments are decoded

`_rar5_name_is_utf8` decides what rule 2 of the names reports. RARLAB's `WideToUtf`
writes one shortest-form sequence of one to four bytes for each value below 0x200000.
WinRAR stores a lone surrogate for an NTFS name that holds one. RAR 7.30 for Linux keeps
a value above U+10FFFF (`F4 90 80 80` up to `F7 BF BF BF`) when glibc's UTF-8 locale
decodes a name's bytes that way. No RARLAB writer stores the other bytes: RAR for Unix
maps bytes that its locale refuses to U+E000 plus the byte. So `fallback_encoding` has
no code page to recover in RAR5. Evidence:
[`investigations/name-encoding-mismatch-writers.md`](../investigations/name-encoding-mismatch-writers.md).
Such names used to decode with `replace`, so `a\xffq.txt` and `a\xfeq.txt` both listed
as `a\ufffdq.txt` and the second superseded the first. `unrar` 7.00 reads both as `a`
(it stops at the first bad byte), and each still reads its own bytes, because no stored
name reaches `unrar` (§2.3).

UTF-8 is tried first for an undeclared name in every format (design rules, ruled
2026-10-07). The guess of `"auto"` is made in `internal/name_encoding.py`. §7 has the
evidence for cp437 and windows-1252. Almost any even-length byte
string decodes as UTF-16LE: `caf\xe9.txt` used to list as `慣琮瑸`, and a comment
`caf\xe9 ok!` as CJK. A UTF-16 name decodes with `surrogatepass`, as 7z names do (7z.md
§2). It used to decode with `replace`, which also left the U+D800–U+DFFF arm of
`_fix_rar3_astral_truncation` unreachable. 7-Zip 23.01 writes such a name as 7z's.
`unrar` 7.00 holds the field as UTF-16 code units, one `wchar_t` each, so a valid pair
is two characters to its `-n` matcher (`-n./pair??.txt` selects `pair` U+1F600 `.txt`,
`-n./pair?.txt` does not), and `unrar x` on Linux writes the name cut at its first
surrogate unit (`hi\ud800.txt` → `hi`); both measured. None of that matters to a read,
which gives `unrar` a placeholder name (§2.3).

Comments follow `unrar`. The Unicode flag is bit 0 of the attribute field of a `CMT`
SERVICE header (`SUBHEAD_FLAGS_CMT_UNICODE`). The text is read in whole 2-byte units (an
odd trailing byte is dropped, as `unrar` reads `CmtSize / 2` units) and cut at the first
U+0000. The last fallback of an 8-bit comment is `unrar`'s windows-1252 rather than the
host's OEM code page, which a name takes. A compressed `CMT` SERVICE header (what `rar`
2.9-6.x writes for a comment that shrinks, so most real ones) is decoded the way a
compressed old-style comment is: the parser keeps its packed bytes as a `_Rar3Comment`
with the header's CRC32 and unicode bit, the listing budget weighs the larger of its
declared size and its packed bytes, and `_resolve_rar3_comment` wraps the bytes in a
one-file archive for the selected program. The decoded bytes are used only when their
CRC32 matches, and then decoded as a stored `CMT` is. One that declares more than 256
KiB (`RAR3_MAX_COMMENT_SIZE`, the most `rar` writes), or whose packed data is larger
than that, is dropped by the walk without its bytes being read or weighed; a split `CMT`
is skipped, stored or compressed. A stored `CMT` is used only when its header's digest
matches (CRC32, or a RAR5 BLAKE2sp); there is no diagnostic for a comment dropped so,
compressed or stored. `rar a -hp -z` encrypts the `CMT` data under the header password
with a salt of its own, so the walk decrypts it with the password that read the headers.
With `-p` alone `rar` leaves the comment plain; an encrypted `CMT` behind plain headers
is crafted, and is skipped with no password asked. A `CMT` is read from the span the
walk skips after its header, which is its PACK_SIZE whether or not LONG_BLOCK is set, as
`unrar` reads it. So no byte is read both as comment data and as a later header; a read
that could overlap the next headers would let a stack of 35-byte `CMT` headers each
re-read the rest of the archive (DR-9a). A `CMT` whose PACK_SIZE runs past the end of
the file is a cut, with LONG_BLOCK set or clear, and so is a RAR5 `CMT` whose data does:
the comment is not read and stays `None`, the walk skips its span as it skips any packed
data, and the members before it list, then `TruncatedError` (DR-2). `unrar` 7.00 lists
those members and reports "Unexpected end of archive". Until this was fixed the comment
read raised `CorruptionError` out of the walk at open, which discarded the members
already listed. The comment gets no diagnostic of its own: the archive-level
`TruncatedError` already says the file is damaged, and a withheld comment is one of the
things a cut file lacks. That differs from a damaged service header on an otherwise
clean archive, which has no archive-level error and so carries a diagnostic of its own
(§6). A comment the walk reads (its bytes in the file, within the 256 KiB compressed
cap, not split, and plain or under encrypted headers) whose packed bytes alone are over
`listing_limits.max_metadata_bytes` is refused with `ResourceLimitError` before
it is read (DR-9); a cut comment is a cut as above, and one the walk skips is not
weighed: a stored comment has no size cap of its own, and the read holds every packed
byte, so a 1 KiB budget used to hold the whole comment before refusing.

**Metadata mapping.** Everything comes out of the native parser; there is no library in
between to blame or to defer to.

| `ArchiveMember` field | Source | Absent when |
| --- | --- | --- |
| `name` | Decoded header name, normalized (backslash is a separator); a file-version row is presented as `path;n`, matching WinRAR and `unrar` | — |
| `raw_name` | Stored name bytes, verbatim — including RAR3's `path;n` bytes, which are not rewritten | — |
| `size` / `compressed_size` | Header sizes; RAR3 `FILE_LARGE` extends both to 64 bits, and the packed skip is extended with them so the walk does not misparse past a >4 GiB member (F5, fixed). A RAR5 part with the "unpacked size unknown" file flag (`0x0008`) holds the placeholder `0x7FFFFFFF7FFFFFFF`, not a size, and a RAR 1.5-4 part says the same with a size of all ones (32 bits, or 64 with `FILE_LARGE`; `unrar lt` prints `?`): `rar a -v -si` writes it on every part of a member read from stdin but the last, which carries the size, so `_merge_split_member` takes the size from the first part that knows it, and a plaintext stored member that no part sizes takes its whole packed size (`_settle_unknown_stored_size`; not an unmerged continuation part, and not ciphertext, which is padded to the AES block), as `unrar` reads to the end of the packed data. Listing the placeholder made every read `TruncatedError` and extraction a ratio-limit refusal (`stdin_vol*.rar`) | A compressed or encrypted member with the flag on its last part lists `size=None` and `member_state_final == False` (`_size_left_unknown`); no known writer leaves one. `unrar` and `unar` decode it to the end of its data, and a verified full read fills the size in (`fill_size`), as for ZIP and single-file members. A pass that splits one program's output by sizes (the solid pass, nonsolid batches, the `unar` run) has no length to skip that member's bytes by: it serves the member by its own run, as `open()` does, and places the members after it once that read has filled the size (`_measured_size`). That costs one more decode of the solid stream per such member, not one per later member. A stored encrypted one is not decrypted natively, since the AES padding hides where its plaintext ends; `unrar` 7.00 prints the padding too and fails the CRC, and so does the read. A hard link or file copy with the flag packs no bytes, so its packed size does not settle it and it lists no size; a file copy lists its source's size when that is known, and none when the source's is unknown (`_share_unknown_copy_size`). The dictionary-memory estimates keep the header value, which makes them the declared dictionary |
| `modified` | RAR4 DOS time → naive local; RAR5 Unix/FILETIME → aware UTC. A stored value that is not a date (a DOS month of 13, a FILETIME past `datetime`'s range) is `None` plus `MEMBER_TIMESTAMP_INVALID`, as in ZIP, TAR and 7z; it is not clamped to a nearby date. The same rule covers `accessed` and the creation slot | The header carries none, the DOS word is zero (unset, as in ZIP), or the stored value was invalid |
| `accessed` / `created` / `ctime` | RAR5 `0x03` time extra (`HAS_ATIME` / `HAS_CTIME`); RAR3 EXTTIME after mtime (ctime then atime; arctime is unused). Same tz convention as that generation's `modified`. No ZIP-style extra-field precedence. The RARLAB writer emits one time extra; a later extra without `HAS_CTIME` / `HAS_ATIME` does not wipe earlier values. The creation slot is `created` from a birth-time host (Win32, and RAR3 MS-DOS / OS2 / Mac / BeOS) and `ctime` from any other. A Unix RARLAB writer fills the slot from `st_ctime` (inode change), which `created` never holds, so a Unix member's slot is `ctime`, and so is an unknown host's | The extra or slot is absent; `created` also when `host_os` is Unix or unknown |
| `mode` | Unix host: `S_IMODE` of the stored attributes, masked before the C helper so a hostile vint cannot raise `OverflowError` mid-listing | Non-Unix host. A Win32 host puts its attribute word in `windows_attrs`; a FAT, OS/2, Macintosh or BeOS host gets **neither** field |
| `uid` / `gid` / `uname` / `gname` | Owner record from `rar -ow`. RAR5: the file header's owner record (`0x06`): each field its flags announce. RAR 7.00 on Linux stores the names when the system resolves them and the numeric ids otherwise, never both. Names decode as UTF-8 with other bytes kept as lone surrogates. A record too short for what its flags announce is dropped with `MEMBER_HEADER_RECORD_SKIPPED`, like the other optional records. RAR 1.5-4 keeps the owner in a `UOW` service header right after the file (after a split member's last part, in the last volume): its data, between the name and any salt, is the user name and the group name, each ended by a NUL or the data's end, as `unrar`'s `ExtractUnixOwner30` reads it. Data with no NUL gives no owner, as `unrar` applies none, and is reported once as `MEMBER_HEADER_RECORD_SKIPPED` on the file it follows unless another `UOW` header after it names an owner, like the RAR5 record too short for its flags. A `UOW` header with no file before it is ignored without a report: there is no member to own it, and `unrar` applies it to nothing. RAR 6.23 writes names only, and no `UOW` header when there are none | No owner record, or the flag for that field is clear; `uid` / `gid` always on RAR 1.5-4 |
| `create_system` | RAR3 `host_os` 0–5 → FAT / OS2 / Win32 / Unix / Mac / BeOS. RAR5 stores only Windows or Unix and the parser maps those to Win32 / Unix | Never — unknown `host_os` is `CreateSystem.UNKNOWN`. Whether the creation slot is a birth time is decided from `host_os` directly, not from this field |
| `type` | Directory flag; RAR5 `file_redir` gives `HARDLINK` for hard links, `FILE` for a file copy (`rar -oi`, "file reference"; below), `SYMLINK` for Unix/Windows symlinks and junctions (a Windows one also sets `extra["is_reparse_point"]`, and a junction `extra["is_junction"]`). A redirect of a type outside 0 to 5 (no RAR version writes one) is `OTHER` with no `size` or `link_target`, and `MEMBER_TYPE_UNKNOWN`: `unrar` 7.00 lists it as a file (as a directory under the directory flag), warns "Unknown extra field", creates nothing and emits nothing for it in `unrar p`, so `is_payload_file()` leaves it out of the solid demux (counting it shifted the pipe and the next member read short; `redirect_unknown_solid__.rar`; the directory case measured on a copy with the flag set). Type 0 is `unrar`'s `FSREDIR_NONE`: the parser drops such a record, and `unrar` lists and extracts the member as a plain file. A directory flag over a non-zero unpacked size (`rar` never writes one; unrar's `ReadHeader50` accepts it and its `extract.cpp` directory branch returns before the data) stays a directory and emits `MEMBER_DATA_IGNORED` (also for an unpacked size of 0 over a non-empty packed body, which `open()` then refuses as having no data). `open()` slices stored, unencrypted directory data itself; compressed or encrypted directory data raises `UnsupportedFeatureError` before any spawn, since `unrar p` emits nothing for a directory. `stream_members()` yields a stream for the same directories that opens the same way on its first read; in a solid pass it is served outside the `unrar p` pipe and takes no offset there. A Unix-host FIFO, device or socket mode makes `OTHER` only when the unpacked size is 0; with data it is a `FILE` with `MEMBER_SPECIAL_FILE_HAS_DATA` (`unrar` extracts the bytes as a regular file), DR-25. Both carry `extra["special_file_type"]`. `rar` skips such files when archiving, so only a rewritten header produces either | — |
| `link_target` | RAR5: the redirect's target string, at list time; on a file copy, the source's stored path. A Windows symlink or junction (redirect types 2 and 3) holds a Windows path, so it goes through the normalizer ZIP and 7z reparse buffers use (`windows_reparse.normalize_windows_link_target`): `\` becomes `/`, as `unrar`'s `DosSlashToUnix` does, and a leading `\??\` or RAR 5.1's `/??/` is dropped (`\??\C:\Windows` lists as `C:/Windows`, `\??\UNC\srv\share` as `//srv/share`, `..\up\x` as `../up/x`; a volume's `\??\Volume{guid}\` keeps the prefix, as `//?/Volume{guid}/`). Extraction refuses a drive or UNC target on every OS ([`extraction.md`](../topics/extraction.md)); `unrar` on Linux refuses the prefixed ones and `../up/x` and creates `C:/abs/y` as a relative link, measured on 7.00. A hard link (type 4) names a member, so its `\` becomes `/` as in a member name (`_rar5_redirect_target`), and archivey then normalizes it as a name at registration: it equals the `name` of the member it links to (maintainer ruling 2026-11-11). A Unix symlink (type 1) and a file copy keep the stored string. RAR4: the member's **data**, read directly when it is stored and unencrypted | An encrypted or compressed RAR4 target with no direct bytes — left unset; listing still succeeds |
| `compression` | Method id → `CompressionMethod`. Stored members report `STORED`; M1–M5 report `CompressionAlgorithm.RAR` with `level` 1–5 (method byte − 0x30). A method byte outside M0–M5 stays `UNKNOWN` with `level` omitted. Unpack version is `extra["rar.extract_version"]`, not `level` | — |
| `hashes` | `crc32` and/or `blake2sp` as bytes | A RAR5 **redirect** (see below), an encrypted member whose digests are tweaked, or one whose encryption record is damaged (the flag that says so is lost) |
| `is_encrypted` | Per-member encryption flag | — |
| `is_current` | `False` for a file-version history row, `True` for the live revision. Stamped for duplicate names when the walk ends, and members settle (`member_state_final`) when links are resolved: a streaming pass, and a random-access pass over a solid archive with no listing call before it, yield each member with `member_state_final=False` until the pass ends (and for good if the pass is left early or fails); a pass after `members()` yields settled members. A RAR4 symlink whose target is unread (`read_link_targets=False`) also reads `False` until it is read. No other field changes after a member is yielded, unlike a ZIP read from a pipe ([`zip.md`](zip.md) §2.2.2) | — |
| `extra` | `is_file_copy` on a file copy; `is_junction` on a Windows junction, `is_reparse_point` on a Windows symlink or junction (redirect types 2 and 3) — RAR is the one format that names the kind in a header field, so both are set while listing with nothing read; `rar.file_version` on a history row; `rar.tweaked_crc32` / `rar.tweaked_blake2sp` on a tweaked-digest member; `rar.extract_version` when the FILE header recorded one (stored and compressed) — RAR3 `UNP_VER` as stored (unvalidated), RAR5 reports 50. The RAR5 compression-info version (0 for RAR 5.0 data, 1 for RAR 7.0) is read only to refuse one `unrar` cannot decode, and is deliberately kept internal: `rar.extract_version` stays 50 for both because the `rarfile` parity oracle compares it, and a second key waits for a caller who needs it | — |
| `comment` | RAR3 CMT SERVICE when the solid flag is set (attaches to the preceding member) and RAR 1.5 / 2.x FILE COMMENT subblocks. Stored comments decode natively; compressed ones (old-style or `CMT`) decode through RARLAB `unrar` when available | No member comment block, a RAR5 `CMT` (archive-only, below), a compressed comment without `unrar` / with an invalid CRC, an encrypted old-style comment (known limitation, §5), or an encrypted `CMT` behind plain headers |

**Archive comments are `ArchiveInfo.comment`.** RAR5 `CMT` is archive-only — it never
becomes a member comment. `rar` 7.00 never stores a byte in it that is not UTF-8: it
writes a comment file's undecodable byte as U+FFFE followed by U+E000 plus the byte,
which is valid UTF-8, and `unrar l` prints `??` for the pair. RAR3
`CMT` without the solid flag is the archive comment; with it, the preceding member (row
above). RAR 1.5 / 2.x COMMENT subblocks on MAIN are the archive comment. Stored archive
comments decode natively; a compressed one (old-style or `CMT`) without `unrar` stays
`None` and listing still succeeds.

#### File copy rules

These rules are part of the guarantee about RAR5 file copies: each numbered rule is a
promise.

1. `link_target` is the stored path of the source, and `link_target_member` is the
   latest `FILE` before the copy that this path names, from the root of the archive. A
   path that climbs out of the root with `..` names no source.
2. A copy with no source lists. Reading it raises `LinkTargetNotFoundError`.
3. Extraction writes the copy under its own name from its source's bytes, also when the
   source itself was refused. A hard link is not written then ([Hard
   links](../topics/extraction.md#4-hard-links)). Under `on_problem="stop"` the refusal
   of the source ends the run before the copy.
4. From a pipe a copy lists, and reading it raises `UnsupportedFeatureError`: its source
   has gone by.
5. A pass over a solid archive does not decode a source again for its copies. It keeps
   the source's bytes until the last copy that the pass gives, also when the caller
   skips the source: up to 8 MiB in memory for the whole pass, and more in a temporary
   file within `SpoolLimits`. A source for which the limit has no room is not kept. Its
   copies then decode it again, and nothing is refused.
6. Kept bytes pass the source's checksum, as they would from the source, and count
   toward `ExtractionLimits` once for each copy.
7. When extraction has written the source, it writes the copies from that file, as long
   as it is the file that it wrote, unchanged. Otherwise the bytes come from the
   archive. A file that took the source's place is never copied.

#### How file copies are read

`rar -oi` stores a second identical file as a redirect of type 5 (`FILE_COPY`;
`unrar lt` says "File reference") naming an earlier member, with no data of its own:
packed size 0, unpacked size the source's, CRC32 `0x00000000`. `unrar x` writes it as an
independent file. Reading it (`open()`, `stream_members()`, `extract`, on `unrar` and
`unar`, solid or not) returns the source's bytes, verified by the source's digest;
`unrar p` with no member names and `unar` emit nothing for a copy, so the copy has no
place in a solid pass's pipe. A solid pass (`stream_members()`, extraction) keeps each
source a later copy reads as its pipe passes it, read by the caller or not, and serves
the copies from that (`rar/copy_sources.py`): a named open of the source would decode
the solid stream again from its start, so fifty copies of a 1 KiB file behind 100 MiB of
solid data decoded about 5 GiB in 51 decompressor runs, and now decode 100 MiB in one.
Up to 8 MiB per pass is kept in memory (a tuning constant, not a caller limit) and the
rest in a temporary file charged to `SpoolLimits.max_bytes` from the source's first
decoded byte, so a pass that reads nothing writes nothing and the pass's own copy of a
stream source is charged first. A source is let go at the member after its last copy:
its memory is freed, and once no source in the file still waits for a copy, the file is
deleted and its charge given back; what is left goes when the pass ends. Only copies the
pass will yield count: a `members=` collection is asked up front (`FileCopyPass.wanted`,
recording nothing), so a source whose copies it leaves out is not kept; a predicate is
asked once per member, in order, as each comes, so every copy counts, except under
extraction, which turns a predicate into a collection over the listing first when the
reader has one. Members are still yielded in archive order. A source with no room left,
or one the pass does not emit (a `unar` refusal), falls back to the named open, which is
also what `open()` and a non-solid archive use (there a named open decodes only the
source). Extraction keeps none of the sources it writes from the pass: the pass asks
(`FileCopyPass.keep_source`) at a source's first decoded byte, and the coordinator says
no for a member whose stream it is writing. Each later copy is then copied from that
file, after checking on the opened file that it is still the one written (device, inode,
size and mtime); if not, or if the source was never written, the copy reads its stream,
which serves kept bytes or decodes the source again. A dry run writes empty files, so it
keeps sources as a plain pass does. `stream_members(file_copy_streams=False)` yields
`None` for each copy and the pass keeps nothing. A copy of a copy stands for the first
source. A copy whose declared size differs from its source's raises `CorruptionError`. A
RAR5 hard link (`rar -oh`, type 4) stays `HARDLINK`.

Two digest rules are worth stating because they look like missing data and are not:

- **A RAR5 redirect surfaces no digest.** A symlink, hard link or file copy keeps its
  target in a header field and stores no data stream, so its CRC32 field covers zero bytes
  and RARLAB writes `crc32(b"") == 0`. That value describes nothing and is identical for
  every redirect in every archive, so a de-duplicating caller reading `member.hashes` would
  see every link as the same content. Measured against the other formats: ZIP `0x2d212004`
  over 9 stored bytes, 7z `0x2b4106af` over 45, TAR none, RAR5 `0x00000000` over **zero**
  ([`rar-corpus-sweep-diagnosis.md`](../investigations/rar-corpus-sweep-diagnosis.md)). The
  rule keys on the *redirect*, never on the member type — **RAR3/4 stores the target as
  member data**, so its CRC32 is a genuine digest and is kept.
  A link member's digest, where one exists, is a digest of the **target string** — the bytes
  the format stores for that member — not of whatever the link resolves to. That is true of
  ZIP and 7z as well, so it is a property of `hashes` rather than of RAR: for a link, the
  field answers "what path is recorded here", not "what content is there". Kept, because the
  value is real and dropping it in one format only would trade this for a worse
  inconsistency; said out loud, because `hashes` otherwise implies content.
- **Tweaked digests are kept out of `hashes`.** With RAR5's tweaked-encryption flag set, the
  stored CRC32 and BLAKE2sp are key-derived MACs (`ConvertHashToMAC`), not checksums of the
  plaintext — the format transforms them precisely so a stored digest is not an oracle for
  guessing encrypted content. Comparing one to a plaintext digest would report corruption on
  a good archive. They are exposed under `extra` and verified by applying the same forward
  transform once a password is available; without one, and with no provider to ask, each
  emits `DIGEST_UNVERIFIABLE(reason="tweaked_checksum")`.

**How a file version is told from a name with `;` in it.** RAR 1.5-4 stores `path;n` as
the name, and RAR5 a record with the number. The `;n` split only fires when the suffix
after the last `;` is one to ten ASCII digits and only when the version flag is set, so
an ordinary `a;b.txt` is not misattributed. `str.isdigit()` alone let `a;²` and a
5000-digit suffix through to `int()`, which raised a bare `ValueError` from
`open_archive`.

### 2.3 Member data

This is the boundary. Three routes, and which one a member takes is decided entirely from
its header:

| Route | When | Cost |
| --- | --- | --- |
| **Direct slice** — no subprocess | Stored (`-m0`, or `-ms<ext>` inside a solid archive), unencrypted; a member split across volumes has its parts joined | A read of the source range. Measured: reading every member of `basic_nonsolid__.rar` spawns **zero** processes |
| **Decrypted slice** — no subprocess | Stored, encrypted, in one part: RAR 2.9-4 (AES-128, key and IV from the password and the 8-byte header salt) or RAR5 (AES-256, PBKDF2 key, IV from the encryption record); `cryptography` installed | `AesDecryptStream` over the slice of `compress_size` bytes (padded to 16), cut to `file_size`, digest-checked, seekable. Password chosen as for `unrar` (below). A split member is not decrypted here: each part carries its own encryption record (measured, `rar` 7.00), so it goes to the program. Without `cryptography` the program reads it; with neither, the error names both |
| **Named `unrar p`** | Any member the row above does not cover — which in a solid archive is normally all of them, since `rar -s` compresses them | One process per open, and in a solid archive each decodes from the archive start. Concurrent opens do not share that work: three overlapping reads are three live processes and three full decodes. A read the single-live-stream gate refuses costs nothing, the slot being reserved before the spawn (§5). With `seekable_members=True`, a backward `seek()` closes that process; the next `read()` respawns it and skips to the offset. The rewind diagnostic's cost includes the solid prefix, not just the bytes already read from this member |
| **One unnamed `unrar p` pipe** | A streaming pass over a solid archive | One process for the whole pass. Measured on `basic_solid__.rar`: one streaming pass = 1 spawn; opening each of its 4 members = 4 |

The pipe is spawned on the **first read into the pass**, not at pass start, so listing a
solid archive through `stream_members()` — or an extraction whose selector matches nothing —
never starts `unrar` and is never asked for a password.

**A solid archive can mix stored and compressed members.** RAR picks the method per
file: `rar -s -m3 -msbin` compresses most files and stores the `.bin` ones as they are.
A stored member still gets its own solid flag (`file_solid`: the header bit, or for
a RAR 1.3-1.5 member the archive-wide rule in §3), which on a compressed
member means "continue from the previous member's decoder state". Its bytes are
plaintext in the archive all the same, so the direct slice reads them and ignores the
flag. `unrar` decodes every compressed member ahead of it to reach those bytes, which is
why a stored member read through `unrar` is charged the window ahead of it (§7,
"A stored member of a solid archive"). `stored_solid_member__.rar` is that shape: a
compressed `first.txt`, then a stored `second.bin` with the flag set.

The flag of a stored member may also be clear with the stream going on past it: `rar`
7.00 writes `a.txt` compressed, `g.bin` stored and clear, `b.txt` compressed and clear
for `rar a -se -msbin`, and after `rar d` of `b.txt` the `c.txt` behind it continues
`a.txt`. So only a compressed member with a clear flag restarts the decoder
(`restarts_decoder`). A named argument (`unrar x a.rar c.txt`) makes `unrar` 7.00 start
at the stored member and fail `c.txt`; a mask does not, and archivey uses masks only.

#### Compression version rules

These rules are part of the guarantee about compression versions: each numbered rule is
a promise. A solid stream runs from a compressed member that starts afresh to the last
one that continues it, by the members' own solid flags.

1. The versions that can be read are 0 and 1 in RAR5, and 13 to 29 in RAR 1.5-4.
2. A stored member reads, whatever version it declares.
3. In a solid archive, a compressed member after one with an unknown version in the same
   solid stream raises `UnsupportedFeatureError` too, and the message names the member
   with the unknown version.
4. A member of a later solid stream reads, with one exception. When `unrar` has to read
   the original archive with an include mask (below), and the archive's main header has
   the solid bit, `unrar` decodes from the archive's start, so every later compressed
   member raises `UnsupportedFeatureError`. That message names the mask as the cause,
   and does not say that the member needs the unknown one.

Why these versions, and what `unrar` does with the others, is in §6.

#### Program password rules

These rules are part of the guarantee about when a program gets a password: each
numbered rule is a promise.

1. A program that is started to read one member gets a password when the archive's
   headers are encrypted, when the member is encrypted or its header does not show
   whether it is, and in a solid archive when such a member comes before it. Otherwise
   it gets none, whatever the caller gave.
2. A program that is started to decode a whole solid archive gets one when any member is
   encrypted.
3. A RAR5 password is tried first against the check that the archive stores, when it has
   one, so a wrong one raises `EncryptionError` before any byte. RAR 1.5-4 stores none.
   There, a member whose length or checksum does not match raises an `EncryptionError`
   that names both causes, a wrong password and damage, unless something else confirmed
   the password. Then it is damage: `CorruptionError` or `TruncatedError`.
4. One password, and the password of encrypted headers, is used as it is given. From a
   list or a provider, where the archive has no check for the member, each candidate
   decodes at most 64 KiB of a member first. When more than one is left, each of those
   decodes the whole member, until the checksum matches. When none is left,
   `EncryptionError` is raised.
5. Outside a solid archive, each encrypted member is judged by its own data. In a solid
   one, one member decides for all: the first encrypted one.
6. A stored member in one part (RAR 2.9 and later) with a checksum is judged by
   archivey, with no program.
7. In a pass, members are decoded together only with a password that is proven to be
   theirs. Each member still reads with its own password, and a wrong one fails only the
   members that need it.
8. A member whose password its own checksum has confirmed does not report
   `ENCRYPTED_MEMBER_UNVERIFIED` when its read is closed early.

#### Temporary file rules

These rules are part of the guarantee about temporary files: each numbered rule is a
promise. [Pipe rules](#pipe-rules) has what is different for a pipe, and [`unar`
rules](#unar-rules) 5 the one case of an archive on disk that is copied for `unar`.

1. Opening, listing, a read that needs no program, and a pass in which nothing is read
   write no member data to disk. A compressed RAR 1.5-4 comment is written to a small
   file for the program at open.
2. A copy for `unrar` holds the packed data that the read or the pass needs, not the
   archive: of the member, or in a solid archive of its solid stream up to the member.
   `ar.cost.notes` names the cases in which the whole archive is copied. For `unar` an
   archive that was not opened from a path is always copied whole.
3. A solid stream is copied once for each reader, and a later read further in adds what
   is missing. It is copied again when its file had to make room under the limit, or is
   in use by another read.
4. All copies that exist at the same time count toward `SpoolLimits.max_bytes`. One that
   has no room raises `ResourceLimitError`, which names the field, before anything is
   written or a program starts. When the size is not known before, the copy stops at the
   limit and what it wrote is removed. A member whose own copy fits still reads.
5. With `unrar` 7.00 or later, a copy from a source that is not a path, and that is
   large or has no room, is written as volumes instead, one on disk at a time. What
   cannot be written so falls under rule 4.
6. For an archive that was not opened from a path, `ar.cost.notes` has the warning at
   open, whatever is read later. It names the limit, or says that such reads will be
   refused when that is already known. An archive opened from a path has no such note.
7. Only the current user can read the files, and closing the reader removes them. A
   copy of a member's data leaves encrypted data encrypted, and does not hold the
   member's name.
8. Each header that is copied for `unrar` is checked against the one the listing read.
   When they differ, as in a file that changed after `open()`, the read raises
   `CorruptionError` before `unrar` starts.

#### `unar` rules

These rules are part of the guarantee about what `unar` reads wrong: each numbered rule
is a promise. Every error in rules 2 to 4 is `UnsupportedFeatureError`, raised before
`unar` starts. Section 3 has the measurements.

1. A stored member that archivey reads itself reads the same with `unar` selected, and
   `unar` does not run for it. The one exception is a pass over a solid RAR 1.5-4
   archive, which refuses an encrypted member that `open()` decrypts. A stored member
   that a program has to read falls under rule 2.
2. These members are refused, alone and in a pass:
   - an encrypted RAR 1.5-4 member that archivey does not decrypt itself, and every
     compressed member after it in the same solid stream;
   - a member compressed with the RAR 1.5 algorithm;
   - in a solid RAR5 archive, a member with data that comes after an empty file, a
     directory or a junction;
   - every member that `unar` would have to read in a RAR5 volume set with encrypted
     headers, in a volume set with something in front of the RAR, and in an old-style
     set (`.rar`, `.r00`) of more than 901 volumes.
3. A read that needs a password with a character outside ASCII, or a NUL, is refused.
   Without a password check in the archive, encrypted data for which `unar` writes
   nothing raises `EncryptionError`.
4. A pass over a solid archive reads the members that are not refused, those before a
   refused one included. When it has to leave some out, it reads at most 4000 members
   and refuses the rest; each of those still opens on its own. With encrypted RAR 1.5-4
   headers it refuses every member.
5. A single archive with something in front of the RAR is copied from where the RAR
   starts, within `SpoolLimits`, and `ar.cost.notes` says so at open, also when the copy
   will be refused.
6. A read that `unar` refuses is not tried with `unrar`.

#### Dictionary rules

These rules are part of the guarantee about the memory of the dictionary: each numbered
rule is a promise. §7 has the measurements behind the counts.

1. The count is what the program that will run uses, so with `"auto"` it follows the one
   that was picked.
2. With `unar` it is the largest dictionary that the members of the solid stream
   declare, up to and including the one read.
3. With `unrar` it is no more than the data that is decoded. Outside a solid archive it
   is the smaller of the dictionary and the size of the member. In a solid archive it is
   the smaller of the largest dictionary declared so far and the total size so far. The
   archive's main header decides whether it is solid, as for `unrar`, not a member's own
   flag.
4. A stored member, a directory and a RAR5 link or file copy add nothing. Under `unrar`,
   one that the program reads in a solid archive still has the count of what comes
   before it.
5. A pass over a solid archive makes the check at the first read of each member, with
   the largest count up to there. A pass that lists or skips a member is not refused for
   it.
6. The message names the member that declares the dictionary when it is not the one
   read, and gives the declared size when the count is smaller.

#### How the programs are run

**The argv is constructed defensively, because the member name is attacker-controlled.**
`unrar p -inul -cfg- [-ver] (-p | -p-) [-n./<member>] -- <archive>`:

- **The archive path follows `--`.** The caller chooses it, and a relative path such as
  `-inul.rar` was otherwise parsed as a switch: `unrar` exited 7 with no output and every
  compressed member read as truncated. `--` is RARLAB's documented end-of-switches marker;
  measured on `unrar` 7.00 and `rar` 7.00. An `@` prefix needs no guard in this position:
  `unrar` reads the first non-switch argument as the archive, and only later file-name
  arguments as list-files (also measured on 7.00). `--` does not stop wildcard
  expansion: `unrar` expands `*` and `?` in the archive name even after it (only those
  two; `[` and `{` are literal on 7.00, and Windows skips a `\\?\` prefix first). In
  place, `rep*.rar` also opened a planted `rep-a.rar` beside it, mixing that archive's
  members into the output, and blocked forever on a FIFO of a matching name. So the
  reader stages such a name under fixed names in a private temp directory
  (`unrar_needs_staged_name`; on Windows, where `unrar` gets the whole path, any
  wildcard or over-long path counts).

- **On POSIX no directory reaches the argv.** `unrar` expands `*` and `?` in the
  directories of the archive path too (measured on 7.00: `t*p/a.rar` also read
  `t!p/a.rar`, first, in directory order). The staged files sit in the system temp
  directory or a directory made in it, so a `TMPDIR` holding a wildcard brought the
  problem back, and a long one brought back the 6.x cut (§4). So on POSIX `unrar` always
  starts in the archive's directory with the name alone, for every read, and only the
  name decides staging: a long or wildcard directory is read in place
  (`_unrar_archive_argument`, `unrar_needs_staged_name`; maintainer, 2026-11-12). A bare
  relative name sets no working directory: the child inherits it, and a `chdir` to it
  could fail past `PATH_MAX`. The path is split as given, never normalised, so
  `link/../a.rar` through a symlink names the file the system opens. `unrar` opens the
  name relative to its working directory, and the system resolves that with no length to
  cut. A name that would be expanded is staged first, under a name that is fixed or made
  by `mkstemp`, and `unrar` finds a set's next volume beside it. `unrar p` writes only
  to stdout, so the working directory moves no output. Windows names cannot hold a
  wildcard, and a directory long enough to be cut is past what `CreateProcess` takes as
  a working directory, so there the staged path goes over whole, with no working
  directory, while 6.x keeps it (2047 UTF-16 units less 16 for the longest staged volume
  name; the 1024 margin is for paths archivey did not make). Past that it is refused
  with `ReadError` before any process starts (a configuration fact, like a command line
  the system refuses, not a shortage a retry clears). A directory the child cannot enter
  is `ReadError`, not the "install unrar" error.

- **The member is never positional.** It is the value of the `-n` include mask, prefixed
  `./`. Passed positionally, a member literally named `-inul` is parsed by `unrar` as a
  *switch* — which drops the filter, so `unrar` prints **every** member's data concatenated
  and exits 0, and the caller asking for one member receives another's bytes; and a member
  named `@atfile` is parsed as a **list-file**, making `unrar` open an attacker-chosen local
  path. Both were confirmed end to end against committed fixtures
  ([`unrar-boundary.md`](../../review/archive/2026-07-16-rar-reader/unrar-boundary.md) F3).
  A `--` end-of-switches guard fixes the first and **not** the second — `@` expansion still
  happened after `--` — which is why the include mask is the fix: inside `-n`, a leading `-`
  is not a switch, and a value starting with `.` is not a list-file. `./` also anchors the
  mask to the exact archive path, though `unrar` still selects everything *below* that path
  (`ab` selects `ab/x`).
- **The mask is a placeholder, or a plain name.** A read of a synthetic archive names its
  target `m0` (`m<k>;<n>` for a history row of a solid chain), so no stored name reaches
  `unrar`. The original archive is read with a mask only for a *plain* name
  (`_plain_unrar_masks`): every name in the archive decodes cleanly (valid UTF-8 for RAR5,
  ASCII for an 8-bit RAR 1.5-4 name, no lone surrogate in a Unicode one) with no `\` (RAR5;
  a RAR 1.5-4 `\` is a separator), NUL, `:`, leading `/`, or empty, `.` or `..` component,
  and none is longer than `unrar` keeps whole (`unrar_plain_name_max`), so `unrar`'s
  reading of each name is archivey's. `unrar` cuts a stored name to a fixed buffer but
  compares it with the full mask, so a longer name matches no mask, and two names that
  share the kept prefix match one. 6.x keeps 2047 wide units of a name and of a mask
  (`FileName[NM]`, `CurMask[NM]`, unrarsrc 6.2.12), less the mask's `./`: 2045 units.
  7.00 keeps 65 536 characters (measured on Linux), but the mask must also pass as one
  argument (32 767 units for a whole Windows command line, 128 KiB per argument on
  Linux), so the bound there is 16 384 units. The version comes from the banner probe;
  without one the 6.x bound applies. The target has no `*` or `?`,
  no component ending in `.`, is ASCII unless `unrar_mask_carries_non_ascii()` (Windows,
  or a UTF-8 locale for the child on POSIX), and no other name equal to it or starting with it plus
  `/`, compared after NFC and `upper().casefold()` (Windows `unrar` converts a Unix-host
  name to NFC before it compares it, and folds case with `towupper`, under which `ı` and `i`
  are equal though `casefold()` keeps them apart). Where `unrar_matches_names_as_windows()`,
  a name that is not NFC is not plain either (the NFD name `unrar` sees is not the mask);
  and once any name in the archive has a directory that is not printable ASCII, no name with
  a directory is plain (`unrar` compares the directory part with `CompareStringW`, which
  ignores some code points and joins canonical equivalents, so `ab` and `a` U+00AD `b` can be
  one directory). Such a mask selects the target alone, with no wildcard and no dot rule,
  so the pipe holds the member and nothing else. History rows count only against the rows
  `-ver` lists. Every other read gets a synthetic archive whatever its size, within the
  spool limit; where none can be made (a RAR 1.5-4 member past 4 GiB with no 64-bit sizes,
  a solid chain with data out of reach) a name that is not plain raises
  `UnsupportedFeatureError`. This replaced a port of `unrar`'s name reading and matcher
  (`UtfToWide`, `CharToWide`, `ConvertPath`, `CmpName`), the dot-rule probe for unrar 7.30
  beta 2, a skip past the members a mask selected before the target, the
  glob-concatenation refusal and the `AUTO` fallback to `unar` for names `unrar` could not
  be given; all were removed with the synthetic route (0.4.0).
- **`-ver` is added** when the target is a history row, or when a solid pass contains any
  versioned payload FILE, because the mask excludes history rows otherwise and the demux
  would go out of alignment.
- **The password goes to stdin**, not into argv: the switch is a bare `-p` and the secret is
  written to the child's stdin, so it never appears in `/proc/<pid>/cmdline`. With no
  password the switch is `-p-`, which disables the interactive prompt so `unrar` cannot
  block on stdin. What is written is the first 127 UTF-16 units, the part the native key
  derivation hashes; `unrar` 7.00 cuts a RAR5 password there too (127 characters plus
  100 000 more decrypted). That bound is also what makes writing it all before reading
  stdout safe: a 200 KB password once filled the stdin pipe while `unrar` filled stdout,
  and both processes waited. A password with a line break or a NUL is refused with
  `UnsupportedFeatureError`, because `unrar` ends the password there: measured,
  `"password\x00zz"` decrypts a RAR4 member whose password is `password`.
  A password whose 127-unit cut falls inside a surrogate pair has no UTF-8 form to
  write. On RAR5 it is a wrong password (`EncryptionError`), as on the native path,
  because RAR5 hashes UTF-8. On RAR 1.5-4 the native path hashes the UTF-16 units as
  they are, so it accepts exactly this password and a header CRC can prove it right;
  there the limit is `unrar`'s stdin, and the read raises `UnsupportedFeatureError`.
  `rar` 6.23 and `unrar` 7.00 on Linux derive a RAR 2.9-4 key from the low 16 bits of a
  character above U+FFFF (U+1F600 as `F600`), as they cut a RAR3 name; a program with
  16-bit characters would use the two UTF-16 units (Windows; not measured). The native
  path tries both forms for such a password: the first encrypted header's CRC16 picks
  one for the headers, and each stored member's CRC32 picks its own
  (`RarKdfCache.rar3_for`).
- **`unrar` runs under a UTF-8 locale.** Its child environment sets `LC_ALL` to the
  first of `C.UTF-8`, `C.utf8`, `en_US.UTF-8`, `en_US.utf8` that the C library loads
  (asked once per process with `newlocale`, which touches no global state), so a
  non-ASCII archive path reaches it intact. Windows keeps its environment.
- **Only placeholders and plain names are sent.** `unrar_member_refusal` refuses any mask
  that holds a NUL, `*` or `?`, does not encode as UTF-8, or is not ASCII where no UTF-8
  locale reaches the child, before the spawn; no read builds one.

**A path is required, and a stream source pays for it.** The requirement is stronger than
"prefers a file": `unrar` *seeks* the archive and refuses every non-seekable input. Worth
measuring rather than assuming, because the binary's own switch list invites the opposite
conclusion — `-si[name]` is documented as "Read data from standard input", and it is a
`rar` **compressor** switch that on `unrar` is a command-line error
(`scripts/investigations/exploration/rar_unrar_input_matrix.py`, RARLAB unrar 7.00):

| Handed the archive as | |
| --- | --- |
| `unrar p -si` with no path, archive on stdin | **rc 7** — command-line error |
| `unrar p -` | **rc 7** — `-` is not stdin to `unrar` |
| `unrar p /dev/stdin` with a **pipe** behind fd 0 | **rc 2** — fatal, non-seekable |
| `unrar p <a FIFO path>` | **rc 2** — same |
| `unrar p /dev/stdin` with a **seekable file** behind fd 0 | rc 0 |
| `unrar p /proc/self/fd/N`, N an inherited **memfd** | rc 0 |

An anonymous seekable `memfd` is therefore the one door left open, and it does not survive
multi-volume (§2.2); bounding the copy rather than relocating it is §7.

So a member that cannot be read directly is copied to a synthetic archive in a temp file
(mode `0600`): its packed bytes, or those of its solid stream up to it. The **entire
archive** is copied only in the cases `CostReceipt.notes` lists, and for `unar`. For a
non-path stream those notes state the caveat **at open** (§7), including when only
stored members are read and nothing is copied. There is still no diagnostic. Measured
over a source that counts reads (a 3.9 MB solid RAR of six members): the first member
read 14 % of the archive, the third 47 %, the last all of it.

**Explicit stream volumes wait for the same trigger.**
`RarSpool._materialize_stream_volumes()` runs from `RarSpool.ensure_archive_path()` too,
so a list of open volume streams is copied on the first member read `unrar` has to
serve, not at `open()`. The header walk reads the originals: `parse_rar_volumes` needs
each volume as its own stream positioned at its start, which the concatenation cannot
be, so the reader mints one bounded `SharedSource` view per volume from
`ConcatenatedFile.volume_ranges`. A caller who only lists writes nothing. When the copy
does happen it writes the **whole set**, because `unrar` resolves siblings by name; only
its timing changed. It used to run from `RarReader.__init__`, which cost the two-volume
`tinyvol` fixture 1757 bytes at open, 100% of both volumes, with no `read()` on the
reader.

**What crosses back is an exit code and a byte count.** `-inul` suppresses `unrar`'s
messages and its stderr is discarded, so archivey reconstructs every data error from those
two signals:

| Signal | Mapped to | Note |
| --- | --- | --- |
| exit 11 | `EncryptionError` | RARLAB's bad-password code |
| exit 2, 3 or 11 of a pass over an archive that lists a member with a damaged encryption record | pass | `unrar` fails there whatever the password: 7.00 exits 11, 7.23 exits 2. The listing reports the damage, and each member is still checked on its own |
| exit 2 or 3, zero bytes out, password that nothing confirmed | `EncryptionError` | RAR4 reports a wrong password this way rather than as 11. A genuinely corrupt encrypted member that also emits nothing is mislabelled; the bias is deliberate, since a caller cannot make progress on either without the right password |
| exit 2 or 3, some bytes out, no hash, password that nothing confirmed | `EncryptionError` | It names both causes, as a digest mismatch does |
| exit 2 or 3 | `CorruptionError` | **Only when archivey has no hash of its own.** A member with a CRC32 or BLAKE2sp is verified here, and that check is authoritative — `unrar`'s code is suppressed to avoid legacy-format false positives |
| exit 10, named open | `CorruptionError` | "no files matched" — **also suppressed** when archivey has a hash, and the read then fails from the fused length check as `TruncatedError` instead, which is the observable difference |
| exit 8 | `ResourceUnavailableError` | `unrar` could not allocate, most often the dictionary: no verdict on the data, so it holds with or without a hash, and on a close before end of file |
| exit 0 or 1 | pass | |
| 255 after end of file | `ReadError` | `unrar` caught SIGINT or SIGTERM: something outside archivey stopped it |
| negative (a signal) before end of file | pass | archivey terminated the process on an early close |
| negative (a signal) after end of file | `ResourceUnavailableError` for SIGKILL, else `ReadError` | Something outside ended `unrar`, or it crashed (`signal_exit_error`) |

Mapping runs on the completing (empty) read as well as on close, so a fault surfaces from
`read()` rather than only from `close()`. Independently of the exit code, every RAR member
read is bounded by its declared size and checked against its digest in one fused stage:
over-long is `CorruptionError` at the boundary, short is `TruncatedError`. That is what
covers the members `unrar`'s exit code cannot speak for — a hash-less member, a partial read,
or an empty stream that reaches EOF cleanly.

**Without the binary**, a compressed read, or an encrypted one archivey does not decrypt
(above), raises `PackageNotInstalledError` naming RARLAB `unrar` or `rar` and naming
the lookalikes that are *not* accepted. A RARLAB binary older than 6.0 (or whose banner version cannot be parsed) raises the same
exception at the banner probe, once, cached with the probe, naming the floor and the
version found. Open, listing, and stored reads still succeed: a missing or too-old
binary is caught when resolving compressed comments, and those stay `None`
(§2.2). With the default `RarOptions(decompressor="auto")`, `unar` is used instead when no
RARLAB program is found; `7z` and `unrar-free` never are (§3, threat-model C1).

### 2.4 Extract

Path traversal, symlink escape, name collisions, cross-platform name safety and the
byte/ratio/member caps are the shared extraction spine —
[`extraction.md`](../topics/extraction.md) and
[`threat-model.md`](../threat-model.md). A blocked member does not end the run.

Three things are RAR's own. File-version history rows are skipped by default and recorded
as `SUPERSEDED`, through the spine's existing `is_current=False` behaviour — their `path;n`
names are unique, so the shared last-entry-wins pass leaves them alone. Extracting a solid
archive rides the single streaming pipe rather than opening members one at a time. Repeated
random `open()` of a solid member is a fresh whole-archive decode each time — by design,
not a gap: amortizing via `unrar x` into a temp directory was considered and rejected
because it hides decode work behind later reads (`VISION.md`; §6).

**A RAR5 hard link resolves to an earlier member only, in both modes.**
`unrar` extracts one from what it has already written: when the target comes later it
fails with "You need to unpack the link target first" (exit 9), and a hard link to a
symlink becomes a second name for the symlink on Linux. On macOS `link(2)` follows the
symlink, so `unrar` links its target file there; archivey writes the symlink everywhere,
as GNU tar does. The base reader never looks forward for a hard link's target, so
random access and a streaming pass agree with each other and with `unrar`, as TAR does
(`tar.md`). `unar` differs: it writes every RAR hard link as a
symlink to the target name, which is why a forward one appears to work there.

**A listing cut part-way extracts its prefix, then raises.** `extract_all` writes the
members listed before the damage, runs the hard-link second pass over them, and raises
the listing's own `TruncatedError` or `CorruptionError`, in both modes and under either
`OnProblem`, with no report — as TAR does and as `unrar x` does on the same cuts. Before
that ruling (davitf, 2026-10-03; §6) a random-access extraction listed first and refused
before writing anything, while a streaming one wrote the prefix.

### 2.5 Write

Not shipped, and not RAR-specific: no format has a writer. RAR would be the least likely
candidate regardless — the compressor is the half of the format nobody outside RARLAB has
reimplemented, and the UnRAR licence forbids using its source to try.

### 2.6 From a non-seekable source

#### Pipe rules

These rules are part of the guarantee about reading from a pipe: each numbered rule is a
promise. What holds for every format read so is in
[`reading-members.md`](../topics/reading-members.md).

1. A volume of a set, `unar`, and an `unrar` that is missing or older than 7.00 raise
   `StreamNotSeekableError` at open.
2. The data passes through volumes in temporary files, one on disk at a time, and one
   counts toward `SpoolLimits.max_bytes`. A listing with no pass (`members_report()`)
   writes none.
3. The whole pass has one password. From a list or a provider it is the one that opens
   the headers, or the one that the first listed RAR5 member with a password check
   accepts. A member that it does not fit raises `UnsupportedFeatureError` when it is
   read. So does every encrypted RAR 1.5-4 member when there is more than one candidate.
4. When archivey can no longer tell where in the output a member starts, that member and
   every later one with data raise an error when read. This happens after a member that
   is cut short, that has a wrong password or no size, that is RAR 1.5-4 and larger than
   4 GiB, or that in a solid archive has an unknown compression version.
5. After a compressed or encrypted member that fails its checksum, a later member with
   data gives its bytes only when its own CRC-32 matches. The first one that does not
   match, or has none, raises `UnsupportedFeatureError`, and so does every later one
   with data. An empty member still reads. A member that the caller skips is not
   checked: when it was damaged, a later member can raise an error for it.
6. A member that has no checksum gives its last bytes only when the output is known to
   end there. Otherwise it raises `TruncatedError`.
7. A member that the end of the source cuts raises `TruncatedError`. What was read
   before it is from the member.
8. A member with `member_state_final` false can still get its owner or its comment: RAR
   1.5-4 stores them after the data. They are there when the next member lists, or when
   the pass ends.
9. `close()` returns within about a second, also when the source has stopped sending. A
   read of the source may then still be waiting, and closing the source waits for it.

#### How a pipe is read

`RarReadBackend.open_read` hands a source that cannot seek to `RarForwardReader`
(`internal/backends/rar/forward_reader.py`); only `streaming=True` gets there. It reuses
the seekable reader's member building, verification and solid-pass demultiplexing
(`_drive_solid_pass`), and replaces the open and the data path:

- **The walk is the same code.** `_Rar5Walk.walk()` and `_Rar3Walk.walk()` are
  generators that yield each FILE member before its data is skipped; `run()` drains them
  for the seekable parse. The source is `ForwardSource` (`rar/forward.py`): a seek
  forward reads and drops, a seek back lands in the last 4 MiB read, anything else
  raises. Every committed fixture is walked from a pipe in `tests/test_rar_forward.py`
  against the seekable walk.
- **Open reads up to the first member**, so the version, the solid flag, a header
  password and an archive comment are known there. A header password from several
  candidates is found by starting the walk again, in the bytes the source still holds. A
  volume of a set, `unar`, and a missing or older `unrar` are refused with
  `StreamNotSeekableError`.
- **One `unrar` run per pass, fed rolling volumes** (§2.3, `rar/rolling.py`). Volume 1
  is written on the caller's thread; `unrar` starts on the first member read, or when
  the listing needs a member past volume 1. From then on the feeder thread writes the
  volumes, and the walk runs on it. A member is queued to the caller once the walk has
  read the next header (a RAR 1.5-4 `UOW` or `CMT` after it then reaches it), or when
  a volume that ends inside it is written: a member split across volumes is listed
  before `unrar` prints it, so the caller can drain it. Only a member larger than a
  volume is split (`RollingVolumes`), so this is rare at the default 16 MiB volume. A
  `UOW` or `CMT` after such a member is written into it when the next member is listed
  or the pass ends (`_add_late_records`); the member is not final until then
  (`member_state_final`), and extraction places it after the pass. The caller builds a
  member listed early, and the walk reads the next header, each under one lock
  (`_ForwardPass.building`), so nothing changes the parsed header during the build. The
  walk never waits for the caller to list a member: the caller may be inside the read
  of an earlier member that decoded short, waiting for output that `unrar` writes only
  after the volume the walk is writing. A wait there was a deadlock, fixed 2026-11. While
  waiting for the next member, the caller reads past `unrar`'s output of the members it
  was given, so `unrar` never blocks on a full pipe while the walk waits for its prompt.
- **Listing without a pass** (`members_report()`) walks with the data skipped and writes
  no volume.
- **What a pipe cannot do.** No file-copy source is kept (the later copies are not
  known), so a copy is refused. `unrar` gets one password: an `-hp` archive's, the one
  candidate, or the one that the first listed RAR5 member with a PswCheck accepts; an
  encrypted member it does not fit, or a RAR 1.5-4 encrypted member with several
  candidates, is refused. A member with no size, a member past 4 GiB in RAR 1.5-4, or in
  a solid archive a member of an unknown compression version stops the volumes; every
  later member with data is refused, as is every member after one whose output did not
  line up. A compressed or encrypted member whose read fails a check (`CorruptionError`)
  may have decoded to another length than its header says, and the next member would
  then be read from the wrong place and reported as cut short. So each member with
  output placed after it is checked against its CRC32 before the verifier sees its last
  bytes (`_LineCheck`): a match ends the doubt, and a mismatch, a slice that ends early,
  or a member with no CRC32 is refused (`UnsupportedFeatureError`), and every member
  after it too. An empty member is read with no check and leaves the doubt, since an
  empty slice matches its CRC32 wherever it starts. A member the caller does not read is
  not checked, so its failure is not seen, and a later member may then raise the error
  of a member read from the wrong place. A stored member whose two sizes differ is
  refused as the seekable reader refuses it, and its output is placed by the smaller
  size, which is what `unrar` copies. A stored member's failed digest leaves no doubt:
  its output is a copy of its packed bytes. A RAR5 member with no digest gets a marker
  behind it: a stored member of 16 random bytes in the volumes. Its last bytes are given
  out only when the marker follows them in the output, so it never ends in the next
  member's bytes unnoticed. A member cut short is refused as `TruncatedError` when the
  source ends inside the 4 MiB the forward source reads ahead. A longer one is padded
  with zeros to the end of the volume being written, so the members before it in that
  volume still decode. The next volume is not written: the feeder stops `unrar`, and the
  listing raises `TruncatedError` after the members before the cut. Padding the whole
  declared size cost time in proportion to a size the archive chooses (a 63-byte stream
  that declares 16 GiB ran for minutes), fixed 2026-11. The feeder sets the cut flag
  before writing any padding. The member's stream checks that flag after each read and
  raises `TruncatedError` before those zeros can pass a size or digest check.
- **Closing** sets a flag the walk checks before each read of the source, closes
  `unrar`'s stdin (it ignores a terminate signal while it waits for a volume prompt's
  answer, but exits at the end of its input), and waits up to a second for the feeder
  thread: it reads the caller's source, which may never answer. A thread still blocked
  then removes the volumes when its read returns (`VolumeFeeder.close_after`). That read
  holds the source's own lock, so the caller's close of a buffered source waits for it
  too; the user docs say how to bound that wait. An `OSError` reading the source reaches
  the caller as it is (`SourceReadError` carries it out of the volume write).
- **A RAR 1.5-4 symlink's target** is its data. One of at most 4096 bytes is kept as
  the walk passes it, for `_ensure_link_target`, and counts toward `max_metadata_bytes`;
  a longer one is only reported.

### 2.7 Salvage mode

#### Salvage rules

These rules are part of the guarantee about salvage mode: each numbered rule is a
promise. What salvage mode does in every format (the limits, when it applies, how the
error is raised) is in [`salvage.md`](../topics/salvage.md).

1. Where the default's listing stops on damage, the volume is searched for the next
   header that passes its own checksum. The members found list after those of the
   default, and the listing goes on from there. The error at the end names the same
   first damage as the default's. An intact archive reads the same.
2. In RAR 1.5-4, whose checksum is short, a found member is `confirmed` only when what
   follows its data confirms it. One that is not still lists, with `confirmed=False`,
   and the search goes on inside its data.
3. The copies of headers that a quick-open record holds do not list as members.
4. The work of the search depends on the bytes searched, not on the sizes that they
   declare. Found members count against `ListingLimits`.
5. When the start of the archive is lost or its main header is damaged, the first
   confirmed header decides the RAR version, and the flags of the found members whether
   the archive is solid.
6. When a volume ends in damage, every later volume is still read. Its members report
   `method="next_volume"`, `confirmed=True`, and nothing `unchecked`. A member is joined
   to its part in the volume before only when nothing between the two is lost.
7. With encrypted headers nothing is searched, and `SALVAGE_UNAVAILABLE` is reported
   once.
8. A found member whose solid stream runs through lost bytes raises `CorruptionError`
   naming those bytes, before any program runs. A stored member still reads, and is
   checked by its checksum.
9. Any other found member reads from a small archive made for it, never by a pass over
   the original. When `unar` is the program and the member needs one, the read raises
   `UnsupportedFeatureError`, which names `unrar`.
10. The `verifiable` of a found member is what it would be without the damage.

#### How the salvage rules are applied

`ArchiveyConfig(salvage=SalvageLimits())`
(`openspec/changes/archive/2026-12-22-salvage-rar-search/design.md`). Where the walk
stops on damage, `rar.search` searches forward through the shared driver
(`internal/salvage.search_forward`) and the walk reads on from the header it finds.

- **Finders.** RAR5: a header that passes its CRC-32. Headers over 4 KiB get their CRC
  from prefix CRCs of the window, so crafted input is hashed about once per byte. RAR
  1.5-4: a `FILE` or `SUB` header that passes its CRC16, confirmed by the header after
  its data (an unconfirmed one is listed, `confirmed=False`). Quick-open copies are not
  members.
- **Where it starts.** RAR5 right after the bad header. RAR 1.5-4 at the data offset
  of the last header read, since that header's sizes may be the damage.
- **Lost start.** No signature, under a `.rar` name or `format="rar"`: both finders,
  and the first confirmed header sets the version. A damaged MAIN is read past the same
  way. Without MAIN, the flags come from the file headers (and, for a later volume,
  from volume 1). No comment is read past damage, except the one right after a MAIN
  that a lost start's search finds first: that MAIN is the archive's own.
- **Volumes.** Each volume is its own search layer (`volume_index` in the contexts).
  After a volume that ends in damage the walk goes on to every later volume given;
  members there are `method="next_volume"`.
- **Reading.** A found member always reads through a synthetic archive (no include
  mask, no pass over the original). A found solid member whose stream runs through lost
  bytes raises `CorruptionError` before any program runs; stored members read anyway.
  `unar` refuses found members that need a program. `-hp` archives are not searched
  (`SALVAGE_UNAVAILABLE`).
- **Measured** (15 damage kinds each, members read back byte-exact; pinned in
  `tests/test_rar_salvage.py`): `many_list_store_nonsolid__.rar` 2 607 default, 2 608
  `unrar x`, 3 356 salvage; `many_list_store__.rar` 10 442 / 10 443 / 14 484; the same
  256 files as RAR 2.9, 2 445 / 2 586 / 3 342.

## 3. In the wild

**The format is defined by one vendor's tool, and that tool is not redistributable.** RAR
compression is proprietary with no published decompressor specification; RARLAB `unrar` is
freeware, and the `rar` *writer* is trialware. So the same archivey code path works or
fails depending on what the host has installed, and listing and reading have different
requirements. That asymmetry is the whole reason for the native-metadata split.

**Nothing else on a normal machine is a safe substitute**, which is why the fallback is
refused rather than merely discouraged. RARLAB `rar` (the trialware writer) is the
*same vendor's decompressor under a different name*: Ubuntu's `rar` package Suggests
`unrar` and does not put `unrar` on `PATH`, so `apt install rar` alone used to miss.
On 7.00, `rar p` matched `unrar p` on the extract argv; the finder now accepts a
`RAR x.yy … Alexander Roshal` banner when `unrar` is missing or unusable, still
preferring `unrar`, still spawning only `p`. Windows `Rar.exe` banner is
unmeasured. Measured across the other candidates
([`alternative-rar-decompressors.md`](../investigations/alternative-rar-decompressors.md)):

| Candidate | Verdict |
| --- | --- |
| **`unar` / MacPaw XADMaster** | **Shipped as the second program (default `"auto"` uses it when no RARLAB binary is found), gated** — see the paragraph after this table. Before the gate: **silently wrong**. On a RAR5 **solid** archive containing any empty FILE, reading a *non-empty* member fails — Debian's 1.10.1 SIGSEGVs with 0 bytes, and the newer 1.10.7/1.10.8 lineage (what Homebrew ships) exits **0 with empty output**, on stdout *and* on extract-to-disk. The newer behaviour is the dangerous one, and skipping the empty members in the argv does not help; the solid decoder still walks that slot. Debian's 1.10.1 also drops a compressed RAR5 member when a Huffman lookup peeks past its packed data, solid or not, with exit 0 (a Debian patch, also in Debian's 1.10.8 packages before 1.10.8+ds1-10). `find_unar` runs every `unar` once on such a member and does not use a build that drops it; for a build that passes, the per-member size and digest check still turns a short member into an error, and the solid pass reads a member with no digest through a run of its own. Apart from those it matches `unrar p` on what was measured, which is why it is not closed — see below. [`known-issues.md`](../known-issues.md) |
| **`7z`** | A codec lottery, and short of what this backend needs even when it wins. Ubuntu's `7zip` advertises RAR under *Formats* while the *Codecs* list has no `Rar5` until `7zip-rar` is installed — so it lists and extracts stored members, then says `Unsupported Method` on anything solid or typically compressed. With the plugin the ALL-pipe matches `unrar p` on our fixtures, but it takes the password **on argv**, reports a **missing member as rc=0**, and cannot address **`path;n`** — the three things §2.3, §4 and file-version reads depend on. And it is still a RARLAB-derived non-free codec under another name. Homebrew's `7zz` compiles it out entirely |
| **`bsdtar`** | No solid, no password — and on a stored non-solid fixture, `--to-stdout` wrote **~7 GB** before the probe harness capped it, from an archive of a few KiB |
| **`unrar-free` 0.1.3** | Extract-to-disk only; no stdout at all |

**Update 2026-09-26: `unar` shipped as the second program**
(`RarOptions(decompressor="unar")`), at the maintainer's request. The gate is
wider than the one proposed below: RAR5 solid members after an empty file *or a
directory*, RAR 1.5 compression, encrypted RAR 2.x-4.x data, non-ASCII passwords and
header-encrypted RAR5 volume sets are refused before `unar` runs; a prefixed single file
is copied first, from where the RAR starts. That copy is bounded by `SpoolLimits` like a
stream source's (maintainer decision 2026-09-28): the size is known for a path, so
`cost.notes` says at open whether it will be refused, and an archive over the limit is
refused before the temp file exists, with `ResourceLimitError` naming
`RarOptions(decompressor='unrar')`, which reads a prefixed archive in place. Encrypted
RAR5 data is read with the password on `unar`'s argv (visible to local users; the
maintainer accepted that and asked for it to be documented), and `"auto"`, the default
since the maintainer chose it on 2026-09-26, picks RARLAB `unrar` when installed, `unar`
otherwise, once per reader. So the "never a probe of `PATH`" line in the reasoning below
no longer holds for `unar`. Measurements and the reasons are in
[`alternative-rar-decompressors.md`](../investigations/alternative-rar-decompressors.md)
§2026-09-26 measurements, and the upstream defect in
[`known-issues.md`](../known-issues.md) §MacPaw `unar`; the process layer is
`internal/external/`, the RAR policy `internal/backends/rar/unar.py`. CI's macOS leg now
runs the fixture parity test against the Homebrew bottle. The upstream report is still
not filed. The rest of this paragraph is the 2026-09-01 reasoning.

`7z`, `bsdtar`, `unrar-free` and Homebrew's `7zz` are **closed**. **`unar` is not** — it is
the one candidate still on the table, because Homebrew dropping the `rar` cask made macOS
the hard install (below) and `brew install unar` is easy. Three things would have to happen
before it could ship, and none has: an **early-fail gate** in the backend, refusing
`format == RAR and info.is_solid and any FILE with size == 0` from the native listing alone
before `unar` is ever spawned (gating RAR4 too, conservatively); the fixture matrix run
against a **Homebrew bottle**, since the measurements above are apt and a local build; and
the XADMaster bug **filed upstream**. The gate's predicate is generalized from one fixture
family, and ANTI members and packed-nonzero/unpacked-zero empties are untested — so it may
be under-inclusive. What is not on the table under any of that is a silent fallback: a
second engine would be an explicit opt-in, never a probe of `PATH` (threat-model C1).

**Writing RAR4 needs an old binary.** RAR 7 dropped `-ma4`, so `scripts/fixtures/gen_rar_fixtures.py`
downloads Ubuntu's rar 6.23 package from archive.ubuntu.com (SHA-256 pinned from Ubuntu's
signed package index; rarlab.com is not reachable from every build environment), unpacks
only the binary into the user cache and uses it purely to build the RAR4 fixtures.
`--only GLOB` writes just the matching fixtures, so new ones can be added without
rewriting the rest.
Any RAR4 archive in the wild today was written by something older than a current WinRAR.

**RAR3 header/file encryption KDF is not stock SHA-1.** WinRAR mutates its SHA-1 block
buffer in place after hashing it. `hashlib.sha1` does not, so `_Rar3Sha1` hashes
correctly and then corrupts a reused `bytearray` seed so the next of the 0x4000×16
rounds matches WinRAR. Seed ≤ 64 bytes (a password of 28 UTF-16 code units plus the
8-byte salt) never hits it. Ported from `rarfile` 4.3 `Rar3Sha1`. The committed `-hp`
fixtures use `header_password` (UTF-16LE plus salt is 38 bytes), so listing them never
reaches the mutation.

**The writer being trialware is also why the corpus fixtures are committed.** The declarative corpus builds each entry
in every format it declares, and eight entries declare `rar`. All eight ran **nowhere**:
building them needs the trialware writer, which CI does not install, so `skip_unless_runnable`
skipped the whole column while the sweep reported green. When the writer was finally installed
and the column run, four of the eight failed, in two shapes — and the instructive part is that the
first diagnosis was wrong. Both shapes looked like stale assertions; one was, and the other
was the assertion finally doing its job and catching a reader bug (the RAR5 redirect digest,
§2.2). With both corrected the suite went from 2 284 passed / 65 skipped to **2 326 / 23** —
42 tests that had previously run nowhere. The archives are now committed under
`tests/fixtures/corpus/rar/` and pinned by a manifest, against the corpus's own
generate-everything design, because the alternative made the test matrix a licensing
decision (ADR [0016](../decisions/0016-committed-rar-corpus-fixtures.md)).

**macOS is the hard install.** Homebrew disabled the `rar` cask over Gatekeeper: RARLAB's
own macOS `unrar` is ad-hoc signed on ARM and unsigned on Intel, with no notarization ticket,
so a quarantined download is blocked. Homebrew core will not ship an `unrar` formula either
— that removal was the licence, in 2020, and is independent of Gatekeeper. Published user
guidance is [`docs/install.md`](../../docs/install.md#getting-rarlab-unrar-or-rar); CI compiles a
pinned RARLAB source tree instead of trusting a third-party tap.

**Old archives are still readable and still surprising.** RAR 1.5 and 2.x archives (extract
version ≤ 20) share the RAR3 block layout, so they list and read; extract version alone is
never a rejection. `rar15-comment.rar` and `rar202-comment-nopsw.rar` are borrowed from
`rarfile`'s own corpus because modern `rar` cannot emit them. RAR 1.3-1.5 writers never set
the per-file solid flag: only the MAIN header says the archive is solid, and `unrar` decodes
every file with extract version 15 or lower after the first file on top of the ones before
it (`extract.cpp`, `FileCount>1 && Arc.Solid`). The parser sets `file_solid` on those
members (`_settle_rar15_solid`), so the synthetic chain, the stream-source pass and `unar`'s
solid runs start at the right member. Neither borrowed fixture is solid; the test patches
the headers of `basic_solid__rar4.rar` instead. RAR3's two name fields are the
other legacy trap: the compressed name is UTF-16, which truncates a non-BMP character to a
single code unit — an emoji arrives as a private-use `U+F600` — and the 8-bit field is
preferred where it recovers the real character, without overriding a private-use character
that is genuinely present in both. `unrar` does no such recovery, so the read mask is the
truncated `U+F600` form (`RarMemberInfo.rar3_unicode_name` keeps it), not the name
archivey lists.

`rarfile`'s full test corpus can be run against the native parser as an oracle by pointing
`ARCHIVEY_RARFILE_TEST_FILES` at its `test/files` directory; it is opt-in and skips by
default.

## 4. Threat surface

RAR-specific only. General extraction and name hazards are §2.4.

- **The member name is an argument to another program.** This is the format's distinguishing
  hazard and the one no other backend has: CWE-88 argument injection reachable by anyone who
  can hand over an archive, with two outcomes — the wrong member's bytes returned at exit 0,
  and an arbitrary local-file read driven by a `@`-prefixed name. Closed by the `-n./`
  include mask, and since 0.4.0 no stored name reaches `unrar` at all except a plain one
  that selects its member alone (§2.3). Worth remembering how the hole survived a rule written to prevent
  it: the backend did control the argv it intended to build, and the hostile-name axis
  was simply not one anybody had enumerated.
- **Listing is attacker-controlled work with no decompression.** A small file can declare an
  enormous member table; `listing_limits.max_members` bounds the walk at parse
  (`ResourceLimitError`; `ListingLimits.UNLIMITED` disables it). [`threat-model.md`](../threat-model.md) O1.
- **Per-member comments expand after the parse-time bound.** RAR 1.5/2.x FILE `COMM`
  subblocks and compressed RAR 2.9-4 `CMT` headers hold *compressed* bytes at parse, and
  `_resolve_rar3_comment` unpacks each one in the reader once the walk has returned
  (§2.2), so `max_members` never weighs them. A `COMM` subblock is `uint16`-bounded at
  64 KiB, a compressed `CMT` at 256 KiB unpacked and packed (`RAR3_MAX_COMMENT_SIZE`).
  **The sum is bounded:** the header walk weighs each member's comment with its names as it
  appends the member, by the larger of the declared `unpacked_size` (the decode) and the
  packed bytes (what the listing holds until the decode; a header can declare 1 byte over
  256 KiB of them), and before decoding any the reader weighs the final list again with
  the archive comment, raising `ResourceLimitError` past
  `listing_limits.max_metadata_bytes`, so a refused archive spawns nothing. **The spawn
  count is not:** every compressed comment still forks its own `unrar`, and comments that
  each declare a few bytes pass the byte budget, so the process cost remains open —
  decoding all of them in one `unrar` call is tracked internally. The path is inert
  without the binary, which drops comments.
- **RAR3 names are themselves compressed.** The *retained* name bytes are roughly 1:1 with
  header bytes on a successful decode. Before #292 the transient cost was the lever: the
  decoder continued past a failed 8-bit read with `?`, so an empty 8-bit field plus
  RLE-heavy encoding built ~100 characters per input byte — about **11 s of CPU and
  13.5 MB** at the `uint16` `name_size` ceiling — then discarded the buffer before any
  member existed. Closed by `_decode_rar3_unicode_name`: overrun returns `None` and the
  caller falls back to the 8-bit field; every output unit costs a `std_name` or `encdata`
  byte, so amplification is impossible by construction (shipped decode of that ceiling
  vector is microseconds).
- **Variable-length integers are a CPU bomb, not a memory one.** The input chooses how many
  continuation bytes to supply, so a decoder that re-copies its accumulated bytes each
  iteration is quadratic in a length the attacker picks — a few megabytes of `0x80` burned CPU
  proportional to the square of a length the attacker picked, with nothing allocated and
  nothing obviously malformed to reject. Bounding
  the decoded *value* does not help; the bound has to be on bytes consumed. Fixed; the
  mutation and Atheris harnesses would not have found it, because a multi-kilobyte run of one
  byte is not a shape bit-flip mutation produces.
- **The solid pipe is demultiplexed from the archive's own numbers, against a policy that
  is in no field.** A crafted size, or a member kind whose emission behaviour archivey
  models wrongly, shifts every subsequent member. The uncomfortable part is that no stored
  size predicts what `unrar p` prints, and the two generations fail in opposite directions —
  measured on the `symlinks_solid__` pair, where every link emits **zero** bytes:

  | | RAR5 link | RAR4 link |
  | --- | --- | --- |
  | packed size | **0** | 6–12 |
  | unpacked size | 6–12 | 6–12 |
  | bytes `unrar p` emits | 0 | 0 |

  So keying the demux on `packed > 0` is wrong for RAR4 and keying it on `unpacked > 0` is
  wrong for RAR5; the only correct predictor is `unrar`'s own semantic rule — print
  regular-file data, skip directories, links and copies — which `is_payload_file()`
  re-implements. Per-member digest verification is the backstop, so a desync surfaces as a
  checksum failure rather than as silent wrong data; a member with no digest is not read
  from the pipe but on its own (`_output_room`; §2.6 for a non-seekable source). The
  `__rar4` archive is RAR3-family (`-ma4`); only its stored link members declare extract
  version 20 (RAR 2.0). The RARLAB writer stores those targets M0 — it does not
  produce a compressed (LZ-data) RAR3 symlink target, which is why that case is
  not in the fixtures. `FILE_COPY` (RAR5 redirect type 5) is pinned with
  archives `rar -oi` writes at test time. Windows symlinks and junctions (types 2 and 3)
  are pinned with `winlinks_solid__.rar`, written on Windows by WinRAR 7.23 `rar -ol`
  (`scripts/investigations/exploration/probe_rar_windows_links.py`; run once on a
  GitHub Windows runner, then dropped from CI so no `rar` writer runs there, ADR
  0016): with `unrar` 7.23 on Windows, Linux and macOS, a
  relative or absolute file symlink, a directory symlink and a junction each print
  nothing, and a solid pass prints exactly the regular files. They list with size 0,
  unlike a Unix link. `rar` stores directories, directory links and junctions after the
  files of a run, and keeps them last when a later run appends files, so only the file
  links have data after them in an archive `rar` wrote. The residual is future kinds
  whose emission `is_payload_file()` gets wrong.
- **A stream source puts packed bytes on disk.** The temp file is `0600` and the temp
  volume directory `0700`, and both are removed on close; the exposure is disk space and
  lifetime, not readability by other users. `CostReceipt.notes` carries the caveat at open
  (§7).
- **The password is kept off the process table** by going to `unrar`'s stdin (§2.3), which is
  otherwise inherent to delegating to a CLI.
- **Encrypted members expose no plaintext digest**, by design of the format rather than by
  our choice — the tweaked MAC exists so the stored value cannot confirm a guess about the
  content (§2.2).

## 5. Sharp edges

*Where it lives*: **format** — inherent, no implementation fixes it · **library** — the
`unrar` binary's behaviour, fixable only upstream or by replacing it · **archivey** — ours.

| What you see | Where it lives | More |
| --- | --- | --- |
| Past a damaged header, an intact member can be missing from the listing | **format** | A damaged size that points at a real later header passes the check, and the members between are skipped, as `unrar` skips them (§1). The pass ends in `CorruptionError`; only salvage mode, which searches, can find them |
| Listing an archive works on a machine where reading it fails | **format** | The compressor is proprietary and its reference tool is non-free, so no distribution installs it by default and no pip extra can ship it (§1, §3). `PackageNotInstalledError` names it and names the lookalikes that will not be accepted |
| `seekable_members=True` on a sequential solid pass is still a pipe | **archivey** | Random `open()` of an `unrar`-backed member respawns the process on a backward seek, the same reopen the other backends use. `stream_members()` is never seekable by design: those handles are a single-pass decode, and seeking would break it. The `seekable_members=True` you declared still holds — it promises what random `open()` can do |
| Reading one member of a solid archive out of order decodes the whole archive, and doing it twice decodes it twice | **format** / **archivey** | No per-block boundaries to resume from (§1), and nothing caches the decode (§2.4). `AccessCost.SOLID` is the signal |
| Handing over **any non-path stream** — a `BytesIO`, a file object, a network-backed reader — writes the packed bytes of the members `unrar` reads to `/tmp`; `cost.notes` says so at open | **archivey** | The RARLAB decompressor needs a path (§1). The copy waits for the first member `unrar` has to read, so listing writes nothing and a stored member (decrypted by archivey, if encrypted) is free; the next member the program has to read, such as a compressed one, is not. A read copies that member, or its solid stream up to it, and the whole archive only in the fallbacks §2.3 lists and for `unar`. How the copy got small is §7 |
| A corrupt encrypted member can be reported as a wrong password | **format** / **library** / **archivey** | RAR 1.5-4 has no password check, so a mismatch in the output raises an `EncryptionError` that names both causes. A RAR5 check value, encrypted headers or a member's own CRC32 confirm the password, and then the read is `CorruptionError` or `TruncatedError`. With no output, `unrar` reports both as exit 2/3 with empty output on RAR4 and exposes no signal to separate them — that half is upstream's. Resolving the ambiguity toward `EncryptionError` is ours and is reversible (§2.3) |
| A 7-Zip SFX stub sitting beside a numbered split (`vol.exe` next to `vol.exe.001` / `vol.7z.001` / `vol.zip.001`) | **archivey** | Opening the stub follows that first volume. The stub is still not a sibling. An old-scheme SFX first volume (`name.exe` + `.r00`) is discovered as volume 1 of that `.rNN` set |
| A RAR from a pipe or socket needs RARLAB `unrar` 7.00 or later, one volume, and one password for the pass; a RAR5 file copy is refused, and a failed member ends the data of the pass | **archivey** | §2.6: the source is read once, so nothing can be read again; nothing is buffered for you (ADR [0010](../decisions/0010-no-silent-buffer-nonseekable.md)) |
| A RAR 1.5-4 name stored only as 8-bit bytes can list in the wrong code page | **format** | The header records none. Archivey guesses strict UTF-8, then cp437 for a DOS or Windows host and windows-1252 otherwise; `fallback_encoding` overrides the guess, as in ZIP. Reading is unaffected (§2.2) |
| A member whose name is not plain raises `UnsupportedFeatureError` on the `unrar` path, and reads with `RarOptions(decompressor='unar')` | **archivey** | Only when no synthetic archive can hold it: a RAR 1.5-4 member split past 4 GiB with no 64-bit sizes, or a solid chain with data out of reach. The original archive is then read through a mask, which is trusted only for a plain name (§2.3) |
| `unrar` given an archive path in place can open a file other than the one archivey parsed | **library** / **archivey** | Two causes. `unrar` 6.x keeps only a prefix of a long archive path and opens the file that prefix names: on POSIX it cuts at 2047 bytes of the multibyte name (`File::Open`; measured on 6.24), on Windows at 2047 wide units (from the 6.2.12 source, not run). And every version expands `*` and `?` in the archive name, even after `--`, so `rep*.rar` also opens a `rep-a.rar` beside it, or blocks forever on a FIFO of that name. Archivey's answer: on POSIX `unrar` is always started in the archive's directory and given the name alone, so no directory reaches it, and a volume whose name holds `*` or `?` is linked under a fixed name in a private directory (`unrar_needs_staged_name`, `RarSpool.choose_unrar_paths`). On Windows `unrar` gets the whole path, so a volume path holding a wildcard or longer than 1024 UTF-16 units is staged, and a staged path past what 6.x keeps is refused (§2.2) |
| Every RAR5 symlink and hard link has no `hashes` entry, where ZIP and 7z have one | **format** | The stored field covers zero bytes, so the only honest answer is no digest (§2.2). RAR3/4 keeps its digest, which is genuine — but note what it covers: the **target string**, not anything the link points at, the same as ZIP's and 7z's (§2.2, §6) |
| Opening several members of a solid archive at once runs one whole-archive decode **per open**, concurrently | **format** / **archivey** | There are no block boundaries to share (§1), so `concurrent_operations=True` makes overlapping reads correct without making them cheap: measured, three open streams are three live `unrar` processes, each decoding from the start, all reaped on close. `AccessCost.SOLID` is the only signal and it does not scale with the number of open streams. Without the flag the second `open()` is refused with `ArchiveyUsageError` and spawns nothing — the live-stream slot is reserved before the member is opened (#293), where it used to be taken after |
| A compressed RAR 1.5 / 2.x old-style comment is `None` without RARLAB `unrar` | **archivey** | Listing and stored old-style comments stay native; the proprietary compressed blob is decoded only when the optional binary is available (§2.2) |
| An encrypted RAR 1.5 / 2.x old-style comment (PASSWORD or SALT flag) is `None`, with or without `unrar` or a password | **archivey** | Known limitation, because it cannot be tested: RARLAB `rar` 7.00 writes no old-style comment subblocks and no repo fixture carries either flag. The parser (`_parse_rar3_old_comment_subblocks`) drops the comment when either flag is set, stored (`M0`) comments included, so nothing is decoded or spawned. `decompress_rar3_blob` repeats the check as a second guard for direct callers: the comment subblock keeps no salt, so the synthetic FILE header it builds could not carry one (§2.2) |
| A member read has no time bound | **archivey** | `open_unrar_p` hands the caller a pipe with no read timeout; the only timeouts are the version probe and the teardown. A wall-clock cap refuses legitimately long members, and an idle or first-byte deadline kills valid solid reads, where `unrar` emits nothing while it decodes the members ahead of the target. Documented rather than bounded for 0.2.0; a caller-supplied timeout was the alternative and was not taken |

## 6. Decisions

| Choice | Why | Rejected |
| --- | --- | --- |
| Refuse any name whose `unrar` mask selects earlier members with data, glob or not, behind `rar_allow_glob_member_concatenation` (2026-10-29) (superseded in 0.4.0: no read builds a mask from a name that is not plain, §2.3) | *Historical, before 0.4.0:* A duplicate name, or two names `unrar` reads alike, makes `unrar` decode the earlier members exactly as a glob does, and the 09-20 ruling refuses that decode on both shapes. Under `auto` an accepted `unar` reads the member by index instead, as for a glob. The flag keeps its name: renaming a public field is a separate call | *Historical:* Keeping the refusal for globs only; a second flag for shared plain names |
| Native metadata parser; `unrar` for member data only | Listing works with no binary and no `rarfile` dependency, and archivey's cost and streaming model is not bent to another library's | `rarfile`, which couples listing to its own decompressor stack — kept as a test oracle (ADR [0002](../decisions/0002-native-rar-metadata-unrar-data.md)) |
| RARLAB `unrar` **or** `rar`, no silent fallback to other tools | The alternatives are measurably worse in ways a caller cannot see: `unar` returns empty files with a success exit on a whole archive class, `7z` depends on a plugin that may or may not be installed, `bsdtar` writes gigabytes on a stored member. A degraded backend chosen behind the caller's back is the failure mode `PackageNotInstalledError` exists to prevent. Accepting RARLAB `rar` is the same vendor's `p` command, not a second engine | Probing `PATH` the way `rarfile` does (threat-model C1, [`alternative-rar-decompressors.md`](../investigations/alternative-rar-decompressors.md)) |
| Refuse RARLAB `unrar` older than **6.0** at the banner probe | `-n` glob demux and `-ver` were checked from 6.02 up. 5.91 passed those RAR data tests but hangs on an anonymous-fd multi-volume probe that 6.12+ exits 3 on — a path archivey does not use. Floor 6.0 so Debian 12 / Ubuntu 22.04 apt packages work. Parsed from the same identification banner as the RARLAB sniff, cached with the probe, not re-read per member. Open and stored reads do not require it; compressed old-style comments stay `None` | Floor 7.0, which would refuse those distro packages; checking per member; treating a RARLAB banner with no parseable version as 6.0 |
| Pass the member as `-n./<name>`, never positionally | It is the only construction that neutralizes both hostile prefixes; `--` handles the switch case and leaves `@listfile` expansion intact | `--` alone as the member guard; shell quoting (there is no shell — argv is a list). `--` *is* passed, before the archive path, where the only hostile prefix is `-` |
| Honour `seekable_members=True` on named `unrar` by respawning the process | A flag that seeks on stored members and raises on compressed ones is a broken contract, and buffering the decoded member would hide the cost VISION forbids | Buffering the member in memory; teaching `ArchiveStream` to reopen every non-seekable inner (the blast radius is every backend for one pipe) |
| Declare a `RewindWarning` cost floor for the solid prefix | The member stream's `tell()` is only this member; named `unrar` of a solid member re-decodes everything before it. Maxing the predicate against that prefix keeps one diagnostic path | Lowering the global 1 MiB threshold; emitting the diagnostic from the RAR wrapper |
| Pass a basename glob as the `-n./` mask and skip other matches from the parsed list; refuse a glob in a directory component or a backslash (superseded in 0.4.0: no read builds a mask from a name that is not plain, §2.3) | *Historical, before 0.4.0:* The refusal was the conservative half of this; the list needed to demux a basename glob is already in archive order. Directory-glob and literal-backslash matching is not the matcher we reimplemented, and guessing there reported a valid archive as truncated | *Historical:* Demuxing those names from a guessed skip; treating CRC mismatch as the only safety net |
| Narrow every `*` to `?` in the `-n` mask (`_unrar_mask_for`), and match the result with a fixed-length walk (superseded in 0.4.0: no read builds a mask from a name that is not plain, §2.3) | *Historical, before 0.4.0:* A member whose stored name contains `*` becomes a glob the moment it is handed to `unrar -n`, so **both operands come from the archive** — the member name is the mask and a sibling is the subject, and a hostile name picks them. Two matchers backtracked exponentially on that. Archivey's spelled `*` as `.*` in a regex: `"a" + "*a"*n + "b.txt"` against `"a"*60 + ".txt"` cost 0.039 s at n=5 and 18.2 s at n=8, about 8x per added `*`, in a name with room for hundreds; a 271-byte two-member archive spent 32.9 s inside `reader.open()` **before `unrar` was spawned**, so no subprocess timeout applied. Replacing it with a two-pointer walk fixed archivey's half and left `unrar` 7.00's own, which has the same defect and is not reachable from here: `unrar p -inul -cfg- -p- '-n./a*a*a*a*a*a*a*a*ab.txt'` alone took 15.6 s against 0.007 s for a plain mask, so the archive still cost 15.6 s end to end. `?` consumes exactly one character (measured against unrar 7.00: it does not match empty, and there is no DOS-style extension case), so substituting it for `*` keeps the mask the same length as the name — the member always still matches itself. It usually narrows the match set; `unrar`'s DOS rule for a `*.` mask means it can also select a name the `*` mask would not (`?.` selects `..`, `*.` does not), which is harmless because the skip is computed from the mask actually passed. With no `*` left, neither matcher has anything to backtrack on: the subprocess went to 0.009 s with byte-identical output, the archive reads end to end in 0.018 s, and the demux matcher collapses to a length check plus a per-character walk, taking the arm-ordering hazard with it (a wildcard arm tested *after* character equality matched a mask `*` against a literal `*` in the name and under-matched — the bug the two-pointer walk shipped with). Narrowing is visible in `wildcard_ver__.rar`: mask `data*` became `data?`, so `data.bin` no longer matches and the pipe carries 8202 bytes instead of 24605. The skip in `_unrar_selection` must be sized against the substituted mask, not the presented name, or it steps past bytes the pipe never carried | *Historical:* Keeping the two-pointer walk, which leaves `unrar`'s 15.6 s untouched; bounding the wildcard count, which fixes both halves but refuses archives that read today; assuming a subprocess timeout covers the `unrar` half, when the cost is inside a process we wait on |
| Refuse a glob member name whose mask also matches earlier members; a config flag is the escape hatch (superseded in 0.4.0: no read builds a mask from a name that is not plain, §2.3) | *Historical, before 0.4.0:* Names like this are almost always constructed. The read is correct — the skip returns the member's own bytes — but on a nonsolid archive `unrar` has already decompressed everything ahead of it, and nothing bounds that: `ExtractionLimits` stop at extraction. On a solid archive those matching members are already inside the solid prefix `AccessCost.SOLID` advertises, so what the mask adds there is not the decode but only the *emit*; they are refused anyway. Measured before [#371](https://github.com/archivey-dev/archivey/pull/371) landed, when the mask still carried the stored `*`: a 120 KB member named `*.bin` cost 2,000,000 bytes of `data.bin` first on a nonsolid archive, and a member named `*` cost the archive. #371 has since narrowed every `*` to `?` in the mask, so a nonzero prefix now needs a **same-length** sibling agreeing on every literal position — `*.bin` becomes `?.bin` and no longer reaches `data.bin` at all. That narrows the set sharply without bounding the worst case, since one same-length sibling can be any size, so it does not make this refusal redundant: the committed `a*.txt` fixture masks to `a?.txt`, its `aY.txt` sibling is the same length, and the refusal still fires. Reading such a name by default is not worth the DOS risk, and the config flag is what turns it back on. The solid *emit* is a bounded transfer cost on work already owed rather than new work (measurement below), and solid is not carved out: refusing both shapes keeps the modes consistent with each other and keeps one meaning on the config flag. Whether the refusal earns its keep at all is §7 | *Historical:* A diagnostic instead of a refusal, which reports a cost already paid; refusing with no flag, which would reject a real `report*.pdf` beside `report1.pdf`; a byte budget, which is a limit on work already done by the time it trips. Note what this does **not** cover: a name with no sibling it can match has a zero prefix, is not refused, and still reaches `unrar` as a mask. Mask-matching cost is a separate narrowing, which is what #371 is for; neither fix subsumes the other |
| Trust archivey's own digest over `unrar`'s exit code | Two authorities disagreeing about corruption produce false positives on legacy archives; the one that checks the bytes we actually returned wins. Exit codes stay the fallback for members with no hash | Mapping every non-zero exit unconditionally |
| Password on stdin, not in argv | Command-line arguments are world-readable through the process table for the life of the subprocess | `-p<password>`, which is what the CLI documents |
| Both stream shapes copy on first read, not at `open()` | `unrar` needs a path only for member **data**; archivey's own header walk reads whatever bytes it is given, so a list-only caller has no reason to pay for a copy. Measured before the change: the two-volume `tinyvol` fixture wrote 1757 of 1757 bytes at `open()` with no `read()`. Parsing the originals needs each volume as its own stream positioned at its start, which one `ConcatenatedFile` cannot be, so the walk reads one bounded `SharedSource` view per volume — non-owning and under the shared lock, so the caller's stream positions are untouched. The copy still writes the whole volume set when it happens, because `unrar` resolves siblings by name | Keeping the constructor copy and specifying around the inconsistency; copying only the volume holding the member, which `unrar` cannot use; reopening the caller's streams |
| A stream source gets a temp **file**, not a pipe | `unrar` seeks the archive and refuses every non-seekable input, so there is no streaming option to prefer — the only real choices are where the seekable copy lives and how much of the archive it holds (§1) | Piping the archive, or piping a synthesized header plus one member's compressed block — both refused before a byte is read. `rarfile`'s own version of that trick is a small temp *file* for the same reason, and it falls back to a whole-archive temp file exactly where we do |
| Spawn the solid pipe on first read, not at pass start | A pass nobody reads from — listing through `stream_members()`, an extraction whose selector matches nothing — should cost no process and should never prompt for a password | Opening the pipe when the pass begins |
| Solidity is one archive-level flag, `solid_block_count = None` | RAR exposes no block boundaries, so any number would be invented. `None` says "unknown", which is true | Reporting 1, which reads as "one small block" |
| A RAR5 redirect surfaces no digest; RAR3/4's is kept | Keying on the storage shape rather than the member type keeps a genuine digest where one exists and drops a constant that describes nothing. The value dropped is exactly the one a de-duplicating caller would read | Keying on member type, which would have thrown away RAR3/4's real digest; surfacing `crc32(b"")` for symmetry |
| Surface a link member's digest where the format stores one, and say what it covers | It is a real digest of the bytes the format stores for that member — which for a link is the target *string*, not the content it resolves to. ZIP and 7z store and surface exactly the same thing, so dropping RAR3/4's alone would buy consistency inside RAR at the cost of a worse one across formats. The fix for the misreading is documenting the field, not emptying it (§2.2) | Dropping link digests everywhere, which loses information ZIP and 7z genuinely store; keeping them and saying nothing, which leaves `hashes` implying content |
| Commit the RAR corpus archives, pinned by a manifest | Otherwise the corpus's RAR column is a licensing decision and runs on Linux only, while the release headlines a native RAR reader | Installing the trialware writer on CI; reworking digest expectations for a platform dependence that measurement showed does not exist (ADR [0016](../decisions/0016-committed-rar-corpus-fixtures.md)) |
| Read QO, seek back, skip matching FILE headers on the walk | Same table extract uses. Consecutive cached spans chain in memory (one seek per run). AUTO omits small files from QO; those still list from their local headers. `CMT` after MAIN is a normal SERVICE on that walk. Packed QO / `-hp` fall back to a full FILE walk. Wrapping QO for `unrar` at list time would violate listing-without-unrar | Validating QO against a full FILE walk *at list time* (pays the seeks QO exists to avoid). Build-time `use_qo=False` comparison is the standing pin |
| An unknown compression version is `UnsupportedFeatureError` on read, decided from the header ([Compression version rules](#compression-version-rules)) | `unrar` 7.00 decodes RAR5 compression-info versions 0 and 1 and RAR 1.5-4 `UNP_VER` 13-29; outside them it prints "Unknown method … You may need a newer version of RAR" and writes nothing, which archivey reported as `TruncatedError` "ended after 0 of N". The data is not short, so this is the lzip-version-0 ruling (#567). Measured on 7.00 with every `UNP_VER` from 0 to 99 on a compressed RAR4 member: below 13 and above 29 is "Unknown method", **36 included**. A value in 13-28 selects an older algorithm, and data written for another one fails its checksum; that stays a checksum error here. A stored member is copied whatever it declares, in `unrar` and here. The check runs in `_open_member` and in both solid-pass plans, so no process is spawned; the `unrar` pass gives the member no room in the pipe, because `unrar p` writes nothing for it. Rule 3 is decided from the headers (`solid_after_undecodable`). The streams follow the members' solid flags, as `unar_dictionary_costs` walks them, not the archive bit. Under `unrar` the refusal reaches further. `unrar` stops at the unknown member and `unrar p` writes nothing after it, and a read addressed with the `-n` include mask archivey uses decodes a solid archive from its start, so a member in a later solid group (`rar -s<N>`) fails as well. Its message points to `unar`. Measured on 7.00 with `solid_groups__.rar`; only a name given as an argument skips to its group. With the archive's solid bit cleared, the masked read of `c.txt` reads, so that extension keys on the bit. `unar` reads a later stream: measured on 1.10.1 with `a.txt`'s data garbled, `unar -i` writes `c.txt` and `d.txt` whole and nothing for `b.txt`. So its policy refuses only the stream. The refusals used to be `TruncatedError`, which reported an archive that is not damaged as damaged. A stored member archivey reads itself still reads; in a pass, a refused member is served as `open()` serves it, since the output holds nothing for it | Leaving it to the decompressor's exit; refusing at open, which loses every member that does decode; the set 15/20/26/29/36, which `unrar` does not use |
| The RAR5 extra area is the header's last `extra_size` bytes | `unrar`'s `ProcessExtra50` places it there, and the MAIN locator walk already did. Walking on from the end of the name instead read any bytes between the two as records: measured, a fixture `unrar` lists as a plain file listed here as a symlink. Bytes between the fixed fields and the declared area are skipped, as `unrar` skips them without a word, but they carry `MEMBER_HEADER_RECORD_SKIPPED` here: a conforming writer leaves no room there, so they mean the header is damaged or crafted, and a strict policy refuses it. If a later RAR adds a fixed field this parser does not read, that diagnostic fires on every such header, and the parser is the place to teach it the field. An extra size not smaller than the whole header, its CRC and size vint included, is `CorruptionError`, as `unrar` reports "Corrupt header" for it (it checks `ExtraSize >= HeadSize` when it reads the size; measured on 7.00 at the whole header and one byte under it, which is the band where the body length and the whole header disagree). An area that reaches back over the fixed fields is ignored by `unrar`, which then lists the member from those fields; here it is left unread through the stop reason, so the member carries `MEMBER_HEADER_RECORD_SKIPPED` and is `encryption_unknown` rather than plaintext on the strength of a header that did not say | Walking from the end of the name; refusing the overlap, which `unrar` reads; skipping the gap silently, as `unrar` does, which hides a damaged header from a strict policy |
| `CompressionAlgorithm.RAR` for M1–M5 (`level` 1–5); extract version in `extra["rar.extract_version"]` | The header identifies the algorithm, so `UNKNOWN` claimed we could not tell. `ContainerFormat.RAR` and `CompressionAlgorithm.RAR` are homonyms (container vs codec), not a reason to invent `RAR_COMPRESSION` / `RARLAB` | Putting 15/20/29/50 in `level`; dropping M1–M5 from `level` |
| No `unrar x` tempdir cache for solid random `open()` | `AccessCost.SOLID` and per-open decode are the honest signals; a tempdir extraction amortizes work the caller cannot see or bound, which `VISION.md` rules out | `unrar x` into a managed temp directory to serve later random reads from disk |
| Encrypted-header `tell()` is the ciphertext cursor; leftover `_buf` is AES padding | `data_offset` must skip the padded ciphertext so the next salt/IV is aligned. Subtracting leftover plaintext lands in padding — measured on both `encrypted_header__*.rar` fixtures, where every FILE `header_size % 16 != 0` | Reporting a logical plaintext offset from `tell()` |
| No 8 KiB cap on `_HeaderDecryptStream.read`; callers use the format's own header limit | RAR5 already refuses `hdrlen > _RAR5_MAX_HEADER` (2 MiB) before the body read; RAR3 `header_size` is a uint16. The encrypted wrong-password path decrypts one garbage header then raises `EncryptionError` — strictly less than the unencrypted walk already allows. A tighter cap rejected a legitimate header as wrong-password. Unbounded `read(-1)` stays refused. | Keep 8 KiB and split the error (`CorruptionError` would abort password iteration); a second cap of 2 MiB inside `read` |
| Keep `_HeaderDecryptStream`; share only the AES *stage* with `crypto.py` | The header walk binds `header_fd` to either the raw archive handle or the decrypt stream and calls `.tell()` for `header_offset` / `data_offset` — archive offset, not a ciphertext cursor vs plaintext (closed since: `_archive_offset` and `cipher_tell()` name the two). The wrapper also sits mid-file unbounded, so `AesDecryptStream` would advertise seekable over the rest of the archive. Both streams borrow (`owns_inner`). A short last block now raises `TruncatedError` on the 7z pull stream; the header stream still never calls `finalize`. **Re-measured 2026-11-05** after `_archive_offset` and `cipher_tell()` landed (the fold's gate was at most one new constructor argument). Three header-only behaviours remain, two pinned by tests and the third structural (the class has no `seek`): `read(-1)` raises `CorruptionError("Unbounded read…")` (#332); a source cut sets `hit_eof` and returns short, which `_header_failure` reads to word a wrong-password-or-cut error, where `AesDecryptStream` calls `finalize` (a clean short read at a block-aligned end gives no signal); and no seek on the shared handle. A `SlicingStream` bound by the format's header limit (2 MiB RAR5, 64 KiB RAR3) would make seek safe without a re-bound, but still leaves the first two. An exact `[data_start, data_start + header_size)` bound needs a two-phase re-bound (the size vint is read byte at a time) and still leaves the same two, so it fails the gate too. Counted by reading the code, not prototyped. | Wrapping headers in `open_aes_decrypt_stream`; replacing `_Readable` with `BinaryIO` / a streamtools base |
| Derive each RAR5 key output (AES key, HashKey, PswCheck) with its own `hashlib.pbkdf2_hmac` run, and charge each to the key-derivation budget | UnRAR reads all three from one PBKDF2 chain at `n`, `n+16` and `n+32` rounds, but `pbkdf2_hmac` returns only a chain's end. Measured at `2**20` rounds on Python 3.13: one `hashlib` run 0.28 s, two runs 0.55 s, a Python loop walking the chain once (precomputed SHA-256 pad states) 0.78 s. So a `-p` read through `unrar` costs two derivations, a stored member archivey decrypts three, and the budget charges what actually runs (maintainer, 2026-10-20) | One Python chain, which halves the charge but makes every encrypted RAR5 read about 40% slower; running the two `hashlib` calls in parallel threads, which halves wall time on two cores but not the work; charging one chain while running two, which lets the budget understate CPU |
| Compressed RAR 1.5-4 comments are budgeted against `max_metadata_bytes` in the reader, before any is decoded, and an over-budget archive raises `ResourceLimitError` | Ruled by davitf (2026-09-19, on #353 F12): the comments expand after the parse, so the parser cannot see them (row below), and `max_metadata_bytes` means retained metadata on every format, so an over-budget listing raises here as it does everywhere. Each comment's `unpacked_size` is in its header and `decompress_rar3_blob` reads no more than that, so the sum is exact and checked up front: a refused archive spawns no `unrar`. A comment whose packed bytes are more than its `unpacked_size` counts those instead, since the listing holds them until the decode: a header can declare 1 byte over 256 KiB of packed data, and 200 such solid `CMT` headers held 52 MB under a 10 KB budget when only the declared size counted. **This bounds bytes, not spawns** — comments declaring a few bytes each still cost one `unrar` apiece; one `unrar` call for every comment is tracked separately (§4). Stored comments, which the parser has already decoded, count in the same total by their length. Since the parse-time byte budget (row below), the member comments are weighed as the walk appends their members, with the names (a RAR 1.5-4 `CMT` comment, which attaches to the member before it, as it attaches). The reader's check then weighs every member of the final list again and adds the archive comment; it recomputes rather than reusing the walk's running total, which is kept per list and misses a comment that reached a member after the member was weighed. The parser reads one by its **packed** size (a RAR5 `CMT` was read by its unpacked size, which put the next header's bytes in the comment) and in 1 MiB pieces, so a size past the end of the file raises `CorruptionError` having held no more than the file, where one read of a declared 1 TiB raised a bare `MemoryError` | Dropping the remaining comments to `None` (silently loses data on honest archives); capping the number of comments decoded; a running total after each decode, which pays the forks before refusing |
| The parser holds each member list to `max_members` and `max_metadata_bytes` as it appends | The table is built at open, so both bounds belong at parse. `max_metadata_bytes` was first left out of the parser on the reasoning that follows, and added once the 2026-10-10 code sweep showed the gap it left (tracked internally): an archive under `max_members` whose names are long keeps them all until registration, up to 64 KiB per RAR 1.5-4 name and 2 MiB per RAR5 header, times `max_members`. `_append_member` now adds `header_metadata_bytes` (name and raw name, RAR5 redirection target, comment, a compressed one by declared or packed size, whichever is larger) to a running total kept on the list (`_MemberList`), the same per-list rule as the count: per volume, then for the merged set, where a split member's later parts merge and are not weighed again. The weight is registration's for the same fields, with the stored name standing for the normalized one, so an archive whose names normalization leaves alone opens under any cap its listing fits. The original reasoning: Measured retained/wire is ~9×, dominated by the fixed `RarMemberInfo` object, which `max_members` already caps **for the members**; a damaged SERVICE header is retained too and is not a member, so it has its own bound (`_MAX_DAMAGED_SERVICE_HEADERS`) rather than being counted here — measured, 200 000 damaged 17-byte SERVICE headers in a 3.4 MB file retained 80 MB under no bound at all, and counting them as members would refuse an archive `unrar` lists; names are within ~4× of the header bytes (RAR3 UCS-4 worst case), typically ~1:1. A parse-time byte budget would guard the minor term, and a fixed header-bytes ceiling would reject archives `ListingLimits` permits — the `_MAX_ARCHIVE_MEMBERS` bug this exists to fix. The one listing path with real expansion is per-member compressed comments, which unpack in the reader after parse, where no parse-time guard can see them (§4) | A parser-local header-bytes constant; one running total shared by every volume, which weighs a split member's name once per volume |
| A malformed **optional** RAR5 extra record drops the record, not the archive | The extra area is a list of optional records, and the walk has always ignored a record type it does not implement. A type it *does* implement but cannot parse is the same amount of missing information, so refusing every member that parsed — over a checksum record — was an inconsistency rather than a posture. `unrar` 7.00 lists such an archive; measured on a one-byte edit to a BLAKE2sp record's `xsize`. Each branch commits its value on its own last statement, so a dropped record leaves its field **absent, never wrong**. Not silent: `MEMBER_HEADER_RECORD_SKIPPED`, which is in `ARCHIVE_INTEGRITY_CODES`, so `DiagnosticPolicy.STRICT` still refuses. **The line is a record's framing against its body** (davitf, on #371): a body the reader cannot parse costs one record and leaves the next record's offset known, so the walk goes on; a size vint it cannot use costs every later record, so the walk stops and says so. Unusable means unreadable, running past the header, or **below one byte** — a body opens with its type vint, so one byte (a type, no payload) is the smallest legal record and a declared size of zero names nothing while still advancing the cursor. That last case is what made one attacker byte cost one retained record. **`unrar` 7.00 is not the oracle here.** Measured on `encryption__.rar` with only the first member's extras corrupted and the second as a control, all four shapes behave alike: `unrar l` exits 0 and lists both members, but the corrupted member loses its encryption marker *and* its timestamp, while the second is untouched. The lost timestamp is the tell — that TIME record sits after the injected junk, so losing it shows unrar abandoned the rest of the extra area rather than skipping one record. It does that even for a record whose framing is sound and whose body merely will not parse (`01 80`), which is where **archivey is now more lenient than unrar**: the next record's offset is known, so we drop that one record and recover the TIME and CRYPT records unrar throws away. Its listing is wrong — plaintext, exit 0 — but not silently wrong end to end: `unrar t` on the same member reports `checksum error` and exits nonzero, because it cannot actually decrypt. So the damage is per-member and surfaces on extraction, which is why the oracle argument covers a malformed record body and stops there. The skip list is also capped (`_MAX_SKIPPED_HEADER_RECORDS`, 16 — arbitrary; the format's own bound is six, one per FILE extra type) for the records that *are* framed correctly, since one of those costs two attacker bytes apiece. It bounds only the expensive path, not record count: 2 MiB of well-formed records of an unimplemented type is a million ignored records in 0.49 s, linear in the input and not amplified. `max_members` cannot see any of this — it is one member. After the cap the extra-area walk stops, reported once via `list_truncated` on the diagnostic's context rather than once per record — a capped listing must not read as a complete one, since how far to trust the member's metadata turns on whether the header was read to the end. CRC-32 on the enclosing header is an integrity check, not an authenticity one; the cap is the hostile-input bound. Same leniency-vs-refusal question [`tar.md`](tar.md) §7 asks about tar's stdlib EOF handling — answered here for one record type, not there | Keeping the refusal; dropping the record silently, which would make the archive look intact; leaving the skip list unbounded |
| A RAR5 **encryption** record that cannot be read costs its member, and the listing ends in an error | The sole exception to the row above. Dropping it silently would leave `file_encryption` unset, and a member with no encryption parameters is presented as plaintext — a wrong answer rather than a missing one, which is the failure class this library ranks worst. So the member lists as encrypted (`RarMemberInfo.encryption_damaged`), its data is refused, the other members list, and the listing then raises `CorruptionError` (`RarArchive.damaged`). Refusing the archive, the rule until 2026-12-23, lost every other member (DR-2; maintainer, 2026-12-23). In a solid archive the members after it need a solid state nobody can make: a read of one in its solid stream is refused as damage before any program runs (`solid_after_undecodable`), since `unrar` stops at the damaged member and its exit code can say that the password is wrong. **A member whose extra-area walk stopped early fails closed and lists as encrypted**, since the walk may have stopped in front of the record and "not encrypted" would be the same wrong answer reached by omission — measured, four crafted prefixes reach it and the cheapest is one byte. **"Encrypted" and "could not tell" stay separate inside the backend** (`RarMemberInfo.encryption_unknown`), because they are acted on differently: the fail-closed answer is what the *member* reports, while the archive-level flag stays the aggregate of members *known* to be encrypted. Conflating them let one damaged member report a wholly plaintext archive as encrypted, which also hands the caller's password to every `unrar` spawn for it and relabels an empty read as a wrong password. The cost of failing closed is **one extra pass** over an already-damaged member: a stored member is normally sliced from the source with no binary at all, and a cut-short one is sliced only after its bytes have been checked, because they would be ciphertext presented as plaintext if the record never reached was the encryption record. The first version of this branch routed such a member to `unrar` instead, on the belief that `unrar` settles the question. **It does not**, and that is worth stating because it is the obvious wrong inference. Measured on unrar 7.00 with one `00` byte prepended to each fixture's extra area: `unrar l` drops the encrypted marker, so it reached the same wrong conclusion from the same damaged header. What separated the two runs was **which digest survived**, which is the writer's choice and not ours — RAR5 keeps CRC32 in the fixed header and BLAKE2sp in the extra area, so the cut destroys one and not the other. `blake2sp.rar`'s member carries BLAKE2sp, lost it, and unrar returned the bytes at exit 0 marked unverified (`?`); `encryption__.rar`'s members carry CRC32, kept it, and unrar checked the ciphertext against it, failed, emitted **zero bytes and exited 3** (archivey surfaces that as `TruncatedError`; the undamaged sibling still reads). Had that encrypted member used BLAKE2sp, unrar would have handed back ciphertext at exit 0 with nothing said. So unrar's rule is "return the bytes unless a surviving digest says no", and **archivey holds the same surviving digest**. Ruled by davitf: apply that test here, and refuse when no digest survived — *"I think it matches how we deal with encrypted stored members where we're not sure the password is correct"*, which is the ZipCrypto stored path (`_open_stored_confirmed`). So the bytes are verified against the surviving digest **before** any of them is returned and the member reads on any install, `unrar` or not; with no digest left it is unreadable and the refusal names the **cut-short header**, not the missing package — measured, reporting `PackageNotInstalledError` there named a way out rather than the cause, for a member that reads fine on `main`. The check is up front rather than at EOF for ZipCrypto's reason: nothing in a stored member's framing rejects wrong bytes incrementally, so a caller that stops reading early would never reach the end-of-stream verdict. It costs one extra pass over an already-damaged member and nothing on the happy path. An encrypted member's digests are key-tweaked whenever the writer sets that flag and are the plaintext digest when it does not, so ciphertext matches neither — measured on a stored `-ppassword` fixture, refused, and on the plaintext `-m0` one, read correctly with no binaries on `PATH`. The diagnostic also names which of the four faults ended the walk, since it is the only thing explaining why the member reads as encrypted. **All of that is the sliceable member**; a cut-short member that needs `unrar` (compressed, solid, split, spanned) is decoded by it as before, with any surviving digest checked at end of stream and nothing checking one that has none — unchanged, still reported encrypted, still carrying the diagnostic. **SERVICE headers (`CMT`, `QO`) get the same walk and are not members**, so nothing listed them and nothing reported them: a cut-short `CMT` had its payload sliced and decoded into `ArchiveInfo.comment` with no diagnostic at all, which is the one place the leniency-is-not-silent argument did not hold. Both slice gates now refuse on `encryption_unknown` and the reader emits from `RarArchive.damaged_service_headers`, in every volume — the volume merge is field by field, so a new field is silent past volume 1 until it is added there. That list is retained per damaged header and nothing lists a SERVICE header, so it is capped and the remainder reported as a count (see the `max_members` row). The diagnostics do not call the header a member: it is in no listing, so naming `CMT` as one sent a reader looking for something that is not there and never mentioned the comment it had withheld. Note the walk allows one byte of trailing padding (as rarfile does), so a one-byte extra area is never walked — grafting one to build a repro changes nothing | Skipping it for consistency; refusing the whole archive; leaving a cut-short header to answer the question from what it happened to read; letting the fail-closed answer reach the archive-level flag; **routing the member to `unrar`**, which costs it on a core-only install and buys no better answer; refusing outright, which loses a member `main` reads and that its own checksum vouches for; verifying at end of stream, which a partial read never reaches |
| `extract_all` on a listing that ends in damage writes the members listed before it, then raises the listing's error (§2.4) | **Ruled by davitf, 2026-10-03**, for every format: it is what TAR already did, the order `stream_members()` gives, and what `unrar` and 7-Zip do — measured with unrar 7.00 and p7zip 16.02 on cut archives, both write the members before the cut and exit nonzero | Refusing before any write when the listing was walked first, which is what RAR did until then and made the outcome depend on whether the caller had listed; returning an `ExtractionReport` for the prefix alongside the error, which no public shape does today and the ruling did not take — a caller who needs the prefix's names reads `members_report()`, whose members are the prefix the pass was offered |
| Read a RAR5 MAIN or end block whose header stops before its flags, or inside them (however many continuation bytes run to its end), as having no flags; the same for a MAIN volume number | unrar's `RawRead::GetV` reads a field past the header's end as zero: unrar 7.00 lists every such shape. libarchive's `test_read_format_rar5_redir_varint_2byte.rar` ends with such an end block. `_rar5_end_block_shaped` accepts the same shapes, so a CRC-failed one is taken for a damaged end block | Refusing the archive at open, which loses every member already listed. 7-Zip 23.01 refuses the MAIN shapes, and lists the end-block ones with an error |

### Solid glob-emit measurement (2026-09-20)

unrar 7.00, `p -inul -n./`, two-member archive, first member unpacks to 66 MB,
output read in-process and dropped, median of 15. Highly compressible vs
incompressible is that first member.

| Shape | no-glob | with glob mask | factor |
| --- | --- | --- | --- |
| solid, compressible | 0.035 s | 0.109 s | 3.1× |
| solid, incompressible | 0.380 s | 0.432 s | 1.14× |
| nonsolid, same pair | 0.005 s | 0.118 s | 23× |

The solid extra is a transfer cost of roughly 1 ms/MB: `unrar` still decodes
the excluded member (the dictionary needs it) and only skips emitting it.
Nonsolid 23× is decode that would not otherwise happen.

**To re-run it**, since §7 parks the ruling for revisiting. Build a two-member
archive with `rar a -s -m3 arc.rar big.bin target.bin`, where `big.bin` is
66,000,000 bytes and `target.bin` is 65,536 bytes of `os.urandom`; fill
`big.bin` from a repeating string for the compressible row and from
`os.urandom` for the incompressible one, and drop `-s` for the nonsolid row.
Then time `unrar p -inul -n./target.bin arc.rar` against
`unrar p -inul -n./*.bin arc.rar`, reading stdout in-process and discarding it
— a `/dev/null` consumer hides the effect entirely.

Re-run that way on 2026-09-20: 0.053 s → 0.157 s (2.95×), 0.407 s → 0.475 s
(1.17×), and nonsolid 0.006 s → 0.105 s (16.4×). The absolute times and both
solid factors reproduce. The nonsolid factor is a ratio of two sub-10 ms
numbers and swings with load, so read that row as an order of magnitude rather
than as 23 exactly. The original archive is not in `tests/fixtures/` and the
glob name it used was not recorded, so the table above stays the original
measurement and these are a reproduction of it.

## 7. Open questions

Gaps in what *we* know — each would change something here if answered, and none can be
settled by reading more code. Distinct from §5, which is behaviour a caller already sees.

- **Settled (2026-09-29): members `unrar` addresses by a shared or cut name, and how an
  8-bit RAR3 name lists.** Three cases used to go wrong on the `unrar` path. A RAR5 name
  that is not valid UTF-8 could serve a sibling's bytes. Duplicate names failed with
  `CorruptionError`. An 8-bit RAR3 name listed as UTF-16LE (`b"caf\xe9.txt"` as
  `'慣琮瑸'`). The first two were fixed by computing the selection `unrar` makes, and
  since 0.4.0 by giving `unrar` a placeholder name (§2.3); the third by the decoding in
  §2.2. The measurements
  behind the fix, on Linux with `unrar` 7.00 (`unrar p -inul -n./<mask> -- archive`):

  | Stored name | UTF-8 text as mask | Stored bytes as mask |
  |---|---|---|
  | RAR3/4 8-bit (`caf\xe9.txt`) | fails in every locale | matches in every locale (C, POSIX, C.UTF-8) |
  | RAR5, or RAR3 Unicode-flagged, non-ASCII | matches only under a UTF-8 locale | same bytes, same result |
  | RAR5 invalid UTF-8 (`\xff`, `ab\xffcd.txt`) | fails | fails; `unrar vb` lists the name cut at the first bad byte (`""`, `ab`) |
  | two members with the same name | matches both | matches both |
  | RAR3 emoji, UTF-16 field `emoji_\uf600.txt` | the real emoji fails; `U+F600` matches | — |

  **Code page evidence for the 8-bit listing.** Windows `unrar` reads a RAR 1.5-4 8-bit
  name as the OEM code page (`arcread.cpp`, `ArcCharToWide(..., ACTW_OEM)` then `OemToCharBuffA`), which is what
  WinRAR writes; the Windows CI runner's OEM 437 turns `\xe9` into `Θ`. `unrar` on
  Linux keeps the bytes and maps them to private-use characters (`unrar lb` prints
  `caf\xef\xbf\xbe\xee\x83\xa9.txt`), 7-Zip on Linux prints the raw bytes, and
  `lsar` guesses per archive (windows-1252 for `caf\xe9`, IBM866 or windows-1251 for
  Cyrillic). No tool decodes the field as UTF-16. So archivey takes cp437, the OEM code
  page of the US and western European installs, for DOS, OS/2 and Win32 hosts, and
  windows-1252 for any other host, after strict UTF-8. That guess is wrong for other
  OEM code pages (cp850, cp866, cp932), which is what `fallback_encoding` is for.
- **Settled (0.4.0): the per-member `unar` fallback and the name model are gone.** Every
  `unrar` read gets a synthetic archive with a placeholder name, except a large member of
  a source on disk whose name is plain (§2.3), so no read needs `unar` to address a name
  `unrar` cannot be given, and no read needs a model of how `unrar` on this OS reads names.
  The open Windows and macOS questions about that model (case folding, `CompareStringW`,
  OEM code pages, `UtfToWide` on macOS) no longer affect reads.
- **Settled (2026-09-30): a RAR dictionary size counts against `DecoderLimits`.** Every
  in-process codec checks the dictionary or window its header declares against
  `max_decoder_memory`, and RAR now does too, although `unrar` or `unar` decodes it in
  another process. The reader checks it before it spawns the program, on a named
  `open()` and on the first read of each member of a solid pass, with
  `check_decoder_memory` and its message. The number counted is what the program that
  will run allocates, so under `RarOptions(decompressor="auto")` it is the rule of the program
  `auto` picked. Maintainer decision (2026-09-30): check it, per program.

  Measured on Linux with `rar`/`unrar` 7.00 and `unar` 1.10.1, peak RSS of the child
  (the Python parent stayed at 41–43 MiB in every case). *small*: a 64 KiB member;
  *crafted*: the same member with its header patched to declare D.

  | D | unrar small | unrar crafted | unar small | unar crafted |
  | --- | --- | --- | --- | --- |
  | 1 MiB | 9 MiB | 9 MiB | 21 MiB | 22 MiB |
  | 256 MiB | 8 MiB | 8 MiB | 20 MiB | 276 MiB |
  | 1 GiB | 8 MiB | 9 MiB | 21 MiB | 1045 MiB |
  | 4 GiB | 9 MiB | 8 MiB | 21 MiB | 1045 MiB |

  | Shape | unrar | unar |
  | --- | --- | --- |
  | Solid, 2 × 64 KiB, first header declares 4 GiB | 9 MiB | 4116 MiB |
  | Solid, 64 KiB + 512 MiB, honest 128 KiB dictionary | 9 MiB | 21 MiB |
  | The same, first header declares 1 GiB | 521 MiB | 1044 MiB |
  | Solid `-s2`: 64 KiB + 300 MB in one stream, then a member that starts a second stream; the first header declares 1 GiB; the second-stream member is read | 308 MiB ¹ | — |
  | Solid `-s2 -md128k`: 2 × 64 KiB in one stream, then 300 MB in a second; the first header declares 1 GiB; the 300 MB member is read | — ¹ | 19 MiB |

  ¹ `unrar` exited 3 (a CRC error) on both patched `-s2` archives. On the first it had
  already decoded the 300 MB; on the second the figure (8 MiB) says nothing, so it is
  left out. The last two rows were measured on 2026-09-30 with `posix_spawn` and
  `wait4`; the rest come from the investigation behind this decision.

  - **`unar` allocates up front and touches every page.** One mapping of the declared
    size, resident even for 64 KiB of output. So the count is the declared size. In a
    solid archive `unar` keeps one dictionary per solid stream (a new stream starts at
    a compressed member without the solid flag), and the count is the largest one
    declared in the stream up to and including the member. Only the stream's first
    declaration was allocated when later ones were patched, so this is an upper bound.
    A member in a later stream does not pay for an earlier one (last row).
  - **`unrar` is lazy and bounded by its output.** For a nonsolid member it reserves
    min(declared, unpacked size), and pages fill only as output is written, so a
    declaration alone costs nothing. The count is min(declared, unpacked size). In a
    solid archive it keeps the largest window it has seen, and it decodes every earlier
    member, across solid streams too (second-to-last row: reading the member of the
    second stream paid for the first). The count is min(largest dictionary declared up to and
    including the member, total unpacked size of those members). That is wider than
    "the member's own stream", on purpose.
  - **A mask on the original archive.** It names a plain name, which selects the target
    alone (§2.3), so only the target's own count applies.
  - **Not counted.** A stored member, a directory, and a RAR5 redirect (hardlink, file
    copy, symlink), which carry no data to decode (`uses_no_dictionary` in
    `rar/unar.py`; stored headers from `rar -m0` declare 0 anyway). They add nothing to
    the window or the decoded bytes. A RAR3 symlink does count: its target is compressed
    data. A compressed RAR 1.5-4 comment, which `unrar` or `unar` decodes at open:
    RAR3/4 dictionaries top out at 4 MiB (the 3-bit field over a 64 KiB base), and
    `rar -ma4` is gone from rar 7.00.
  - **A stored member of a solid archive.** `rar -s` sets the member's own solid flag
    on it (`file_solid`). The reader slices a stored member itself whatever that flag
    says (since 2026-10-07), so such a member goes to the program only inside a solid
    pass, where the count below applies. Measured 2026-09-30 with a
    300 MB member declaring 1 GiB (patched) ahead of a stored 64 KiB member: `unrar p`
    of the stored member peaked at 314 MiB, the same as reading the 300 MB member
    (309 MiB), so `unrar` decodes the prefix and the stored member counts the window
    ahead of it. `unar -i` of the stored member stayed at 41 MiB, against 1044 MiB for
    the 300 MB member, so under `unar` it counts 0. (Peaks include the 41–47 MiB
    Python parent; `unrar` exited 3 on the patched archives, as in the table.)
  - **Which solid flag.** `unrar` decides from the MAIN header's solid flag
    (`RarArchive.is_solid`), not the member's. With the MAIN flag set and the stored
    member's own flag cleared, `unrar p` still peaked at 314 MiB; with the MAIN flag
    cleared and the member's flag set, it stayed at 47 MiB (the parent). So the
    `unrar` solid walk keys on `is_solid`. `unar` stayed at 47 MiB in all four
    combinations for the stored member.
  - **The refusal message** gives the count and, when the count is capped below it, the
    declared dictionary. When the dictionary was declared by another member (solid, a
    pass) and the member read does not declare that size itself, the
    message names that member, so a caller knows which header to look at. A declarer
    with the same name as the member read (a duplicate) is named by its archive
    index.
  - **Not signalled at open.** Every count is known from the parse, so `ar.cost.notes`
    could say at `open_archive` that a read will be refused, as it does for a
    `SpoolLimits` refusal. Left out: the refusal is per member, and `ar.cost.notes` is
    one open-time caveat for the archive, not a per-member list. A note would have to
    say "some members" or name them, which does not scale.
  - **What honest archives declare.** rar 7.00 declares the data size rounded up to a
    power of two (10 MB → 16 MiB, 300 MB → 512 MiB), so a real archive over-declares by
    at most 2×, and small members declare 128 KiB whatever `-md` says. Under the 2 GiB
    default the check refuses only a member that asks for 4 GiB, which is what `rar`
    writes for `-md4g` on data over 2 GiB, and under `unrar` only when that much data is
    actually decoded.
  - **Above 4 GiB.** RAR 7.0 (algorithm 1) declares up to 64 GiB. `rar -md64g` needs
    more input than the dictionary, and no real 8 GiB+ archive was built; patched
    headers above 4 GiB did not decode (`unrar` exited 1–3, `unar` stayed near 21 MiB).
    The parser sizes them as `unrar` 7.00 does (5 exponent bits plus 1/32 steps), so
    they are refused under the default. Unmeasured beyond that.
  - **Not adopted: `unrar -mdx<n>`.** It makes `unrar` refuse a member whose effective
    window exceeds `n` (a power of two). It would be a second net for `unrar` only;
    `unar`, the tool that touches the whole dictionary, has no equivalent, and its
    refusal (exit 2, "No files to extract") would need mapping to
    `ResourceLimitError`.

  Code: `RarMemberInfo.dictionary_size` (parser), `unar_dictionary_costs`
  (`rar/unar.py`), `_unrar_dictionary_costs` and `RarReader._check_dictionary_memory`
  (`rar/reader.py`).

- **Settled (0.4.0): the glob-concatenation refusal.** No read builds a mask that selects
  other members, so there is no concatenation to refuse; the refusal and its config flag
  (deprecated, no effect) went with the name model. An out-of-order solid `open()` still
  decodes the stream ahead of the member, which `AccessCost.SOLID` advertises.

- **A solid pass after a stream that decodes short (2026-12-26).** The solid pass cuts
  one `unrar p` output by the sizes in the headers. For a damaged solid stream `unrar`
  can write another length (measured: 22 bytes for two members of 840), and every later
  member was then read from the wrong place and failed, though `open()` read it and
  `unrar t` passed it. Once a member placed in the output fails its check, the members
  left in its stream are still read from the output, where they fail as they would
  anyway. At the next solid stream the pass leaves that output and starts a new one
  there, cut from offset 0 by the same rules (agent decision, from the reading-members
  guarantee "the next block reads"). From then on it reads the streams left as runs of
  whole solid streams, each run its own output (`_RestOutputs`), so a run that decodes
  short moves no member of a later run. So each later stream is still decoded once: with
  four streams of two members and the first two damaged, the pass started 4 `unrar`
  runs, where one run for each later member took 7. A sound pass pays nothing. **What
  damage costs stays linear** (`hostile-bytes`: every stream can be made to fail). A run
  is copied when a member is read from it. The first run after a failure is one stream,
  and each run read without a failure lets the next hold as many packed bytes as all the
  runs since that failure together, up to `_pass_run_bytes` (`_rest_run`). A failure
  therefore makes the pass copy again less than it read soundly since the one before,
  and all these outputs together copy at most twice the packed bytes of their streams.
  The streams are listed once, at the first failure, so a move scans no member. A run
  starts at the stream of the member the pass reads next, found by that member's own
  archive index: a stream that holds only a member `unrar p` writes nothing for though
  it has packed data (a redirect of an unknown type, a RAR 1.5-4 symlink) is stepped
  over: taking the next run in order would cut the member read next from an output that
  does not hold its stream. Measured on 2,000 one-member streams (489 KiB): every stream
  damaged copied 473 KiB in 14 s (2,000 `unrar` starts, one for each damaged stream);
  with one output over all the streams left at each move it copied 477 MiB in 82 s, and
  1,000 streams took 119 MiB, so that grew with the square. One stream damaged: 14
  `unrar` starts for the 1,999 sound streams, in 0.3 s. Each new output is a synthetic
  archive, charged to the spool limit, for a source on disk too. A file copy whose
  source is read from it is not kept from it, so the copy reads its source by its own
  run. Not covered: a pass that does not read the damaged member to its end sees no
  failure, so the members it reads from the next solid stream can still fail from the
  wrong place (the stream after that one reads). And where a synthetic archive cannot
  hold the streams left (a member of an unknown compression version, data out of reach,
  a RAR 1.5-4 member past 4 GiB), the pass stays in the output it has, and the later
  members fail from it, as they did before. The members salvage found have their own
  output, which is not moved this way. The pipe reader has its own check (`_LineCheck`).

- **Batches of encrypted members (2026-12-22).** A nonsolid pass reads consecutive
  encrypted members that share a password with one `unrar` run, as it does plaintext
  ones (`_nonsolid_pass_batches`). `rar` writes one salt per archiving run, and `unrar`
  derives the key once per salt and process, so 200 members of 27 KB took 6.2 s one at a
  time and 0.27 s in one run (RAR 1.5-4: 3.5 s and 0.21 s). A run given a wrong password
  prints nothing or garbage, which only a member's own read can tell from damage, so a
  run starts only with a proven password. The proof is the RAR5 PswCheck, an `-hp`
  archive's headers, or, in RAR 1.5-4, the CRC32 of the batch's smallest member, decoded
  once. Without it the members are read one at a time and fail as `open()` does. A RAR5
  record with no usable PswCheck is never batched. `unrar` prints plaintext, so a
  tweaked RAR5 CRC32 is compared after `ConvertHashToMAC`.
- **A password with a line break stays refused (maintainer, 2026-12-22, decision card in
  the project thread of PR 2236).** `unrar` reads the password as one line. Decrypting
  the packed bytes natively before writing the synthetic archive would read these
  members, and any other. Measured, it is faster only for many small RAR5 members opened
  one by one (100 members: 2.7 s to 0.7 s). It gains nothing from about 20 MB up, and
  RAR 1.5-4 is slower, as the native key derivation takes about 110 ms. That is too
  little for a second decryption path. A user with such a password, or another use for
  decrypting first, would reopen it.
- **Settled (0.4.0): the stream-source copy is small.** A read copies the member's
  packed bytes (nonsolid) or its solid stream up to the member into a synthetic archive
  with placeholder names (`internal/backends/rar/synthetic.py`); a pass copies batches
  or runs of streams, and the whole archive only in the fallbacks §2.3 lists. Each
  header is read again right before its data is copied: reading all the headers first
  made a remote source fetch the archive twice. Every copy is charged to
  `SpoolLimits.max_bytes`. Design and measurements:
  `openspec/changes/archive/2026-11-27-rar-synthetic-archives` (PR 1151). With `unrar`
  7.00 or later, the copies that would be whole (over 64 MiB, a member or solid chain
  the limit has no room for, a stream-source solid pass of several runs or whose whole
  copy does not fit) are written as rolling volumes instead
  (`internal/backends/rar/rolling.py`): `unrar -vp` prompts before each next volume and
  holds none open at the prompt, so one volume is on disk at a time. A non-last part
  carries no checksum (`MergeArchive` checks a part only against one its header holds),
  every part is at least a quarter of a volume (one decoder read takes bytes from one
  part only), and a member that fits in one volume, or is too small for two parts, is
  not split: it starts the next volume. 6.x has the same `-vp` code but no 6.x binary
  was run, so it keeps the whole copies. Decoding every RAR 1.5-4 compressed comment in
  one run with the same writer is still tracked internally.

- ~~**Does `ListingCost.INDEXED` mean "cheap" or "already paid"?**~~ Neither: it names
  how the member list is read on the source, so RAR reports `REQUIRES_SCANNING` like TAR
  (maintainer ruling 2026-10-15; general form under DR-10 in
  [`design-rules.md`](../design-rules.md)). Reasons: the receipt says what listing costs,
  and for RAR that is a header walk; a later change may make the walk lazy, as TAR's is.
  The quick-open case is the next question.
- **Should a RAR5 archive whose `QO` covers every header report `INDEXED`?** The record
  saves the seeks (12 reads and 11 seeks instead of 6,011 reads and 3,007 seeks for 3,001
  members), not the parse. The maintainer chose to keep one value for every RAR and leave
  this open (2026-10-16), rather than close it or make the receipt depend on the archive.
- ~~**Should `unar` become an opt-in second engine?**~~ Yes, shipped 2026-09-26 as the
  fallback under the default `"auto"` (§3). It was the one candidate the
  decompressor matrix left open, and Homebrew dropping the `rar` cask is what keeps it open
  (§3). Blocked on three things nobody has done: the fixture matrix against a Homebrew
  bottle rather than apt and a local build, an upstream XADMaster report, and a judgement on
  whether the early-fail gate predicate is under-inclusive — it is generalized from one
  fixture family, and ANTI members and packed-nonzero/unpacked-zero empties are untested.
  None of that is answerable by reading code.
- ~~**What does a partial read of a RAR3/4 member return under a wrong password?**~~
  The wrong key's bytes, measured on unrar 7.00: always for a stored member, and for
  about three wrong passwords in ten on a compressed one, which the guess that the
  decompressor trips first had missed. RAR now emits `ENCRYPTED_MEMBER_UNVERIFIED` on
  that close (§2.2 has the numbers and what is not watched). The stored measurement used
  a retyped scratch copy, since RAR 6.24 was still not downloadable here; a real
  `-ma4 -m0 -p` fixture from it would pin the stored case in CI too.
- **Is the wrong-password-versus-corruption bias measurable, or only plausible?** The exit-2/3
  mapping for an encrypted member that emits nothing assumes wrong passwords vastly outnumber
  corrupt encrypted members. That is a reasonable prior and it is untested: no archive has
  turned up in our corpora where a genuinely corrupt encrypted member produced this shape, so
  the cost of the mislabel is unknown.

## 8. Verify

```bash
./scripts/test.sh tests/test_rar_reader.py tests/test_rar_oracle.py \
    tests/test_rarfile_corpus.py tests/test_volumes.py tests/test_sfx.py
```

About 24 of the ~140 tests those five files hold are `unrar`-gated, and they **skip
quietly**. The parser, detection and SFX tests all still run, so a container without the
binary reports green with the entire data path untested — which is the trap, not the count
(`AGENTS.md` §Session setup).

Two claims here are about the **external binary** rather than about archivey, so no test can
hold them — they are probes instead, re-runnable when a new `unrar` lands:

```bash
python3 scripts/investigations/exploration/rar_unrar_input_matrix.py       # §2.3 input modes, §2.2 volumes, §4 emission
python3 scripts/investigations/exploration/rar_decompressor_matrix.py      # §3 the decompressor table
```

| Claim |
| --- |
| A member whose packed data the file cuts is `TruncatedError` when `unrar` would decode it, encrypted or not, solid or not, in random access and in a pass; a cut stored plaintext one raises `TruncatedError` too (the bytes before the cut are not asserted) |
| Cost receipt: `DIRECT` for a nonsolid archive, `SOLID` with `solid_block_count is None` for a solid one |
| Listing and stored reads with **no binary on `PATH` at all**, and a compressed read there naming RARLAB `unrar` |
| A stored nonsolid archive is read end to end with zero subprocesses (the §2.3 measurement) |
| The finder rejects a missing or non-RARLAB binary, and the message names the lookalikes |
| A non-RARLAB binary on `PATH` is rejected, and the one we run is RARLAB's 6.0+ |
| Identification parses major.minor from the probe banner; below 6.0 (or unparseable RARLAB) is refused once and cached as RARLAB |
| The finder caches hits and misses for one `PATH`, then re-probes after `PATH` changes or a cached binary vanishes |
| A solid pass spawns `unrar` only on the first read |
| Hostile member names (`-inul`, `@atfile`) read **their own** bytes, RAR4 and RAR5 |
| An archive path starting with `-` or `@` reads its members; `--` sits directly before the path |
| A probe that times out is cached for that binary, the next name is still tried, a replaced binary is re-probed, and every refusal names the timeout |
| A wildcard member name reads its own bytes, including the solid prefix-skip case |
| Listing a stream-volume set writes nothing; the first compressed read writes the whole set once and close removes it |
| A glob name, a duplicate name, a directory-component glob and a backslash each read their own bytes through a synthetic archive, in random access and in a pass |
| Hostile prefixes become a `-n./` mask value; only placeholders and plain names with no glob reach it |
| `seekable_members=True` respawns named `unrar` on a backward seek; stored direct-slice does not; default route stays a pipe |
| A solid later-member rewind is loud without lowering the global threshold; a live `unrar` survives close+respawn |
| The password reaches `unrar` on stdin, not in argv |
| A NUL in a password or a member name is a typed refusal; a password past the pipe buffer does not deadlock the spawn |
| `unrar` runs under a UTF-8 locale; an 8-bit RAR3 name in any code page reads |
| Each read returns its own member's bytes whatever `unrar` would make of the name; only a plain name takes the mask route (`_plain_unrar_masks`) |
| An 8-bit RAR 1.5-4 name lists in its writer's code page, honours `fallback_encoding`, and still reads; RAR5 names ignore `fallback_encoding` |
| An explicit volume list in separate directories reads as given |
| An invalid DOS date or out-of-range FILETIME is `None` plus `MEMBER_TIMESTAMP_INVALID`; a crafted `;n` suffix is not a bare `ValueError` |
| Exit-code mapping: 11, 2/3, 10, hash-present suppression, solid-pipe suppression, negative rc |
| A missing stdout pipe is a typed error, not a `RuntimeError` |
| Header-encrypted listing with a password, and a wrong password as `EncryptionError` on both generations |
| Encrypted member data requires a password |
| A partial read of RAR3/4 encrypted data emits `ENCRYPTED_MEMBER_UNVERIFIED` (named open, seek, solid pass); a read to EOF, a RAR5 member with a PswCheck, and a header-encrypted RAR4 archive do not |
| Tweaked digests kept out of `hashes`, and BLAKE2sp verified / cross-checked against `unrar` |
| RAR5 redirect digests dropped without losing RAR4's genuine ones |
| RAR5 Windows symlink and junction targets list as ZIP's and 7z's do, and a drive or UNC target is refused at extraction |
| A RAR5 name that is not UTF-8, and an 8-bit RAR 1.5-4 name with a byte windows-1252 leaves undefined, list as distinct names, read their own bytes through `unrar`, and extract escaped |
| Solid symlink / hardlink demux does not consume pipe bytes |
| Solid Windows symlink and junction demux (WinRAR-written, measured on Windows, Linux and macOS) does not consume pipe bytes |
| Solid link emission per generation: RAR5 packed 0 / unpacked > 0, RAR4 packed > 0 / unpacked > 0, both emit 0; `is_payload_file()` is False |
| A RAR5 file copy lists as `FILE` with `is_file_copy` and its source, reads and extracts as an independent file (both programs, solid and not); a dangling or wrong-size copy raises; a hard link stays `HARDLINK` |
| A solid pass decodes a file copy's source once for all its copies (both programs; the source read or skipped, extracted or filtered out); kept in the spool past the memory allowance, decoded again when the spool limit has no room; the spool charge starts at the first kept byte, after a stream source's own copy, and ends once the pass has reached the last counted copy of every source in the file, at the latest with the pass; a `members=` collection counts only the copies it selects, so one that selects none of a source's copies never starts it, while under a predicate every copy counts; a pass that reads nothing writes nothing; the kept bytes are checked against the source's digest and count toward extraction limits |
| Extraction copies a file copy from its written source and keeps nothing for it (random access and streaming, both programs); a replaced source file falls back to decoding; a dry run keeps sources; `stream_members(file_copy_streams=False)` yields `None` for copies, solid or not, and keeps nothing |
| File-version rows list, read, stay out of `extract_all`, and keep solid demux aligned |
| M0 is `STORED`; M1–M5 is `RAR` with `level` 1–5; unpack version in `extra["rar.extract_version"]` (stored included; RAR3 `UNP_VER` unvalidated, RAR5 reports 50); method bytes outside M0–M5 stay `UNKNOWN` with no `level` |
| Volume sets (`partN` and `.rNN`, including an SFX `.exe`/`.sfx` first volume), stream volumes, a stray `partN` of another padding, and a set with a volume missing at its start, middle or end |
| Stub-only `vol.exe` follows `vol.exe.001` / `vol.7z.001` / `vol.zip.001`; a real SFX is not redirected |
| RAR 1.5 / 2.x list and read; extract version ≤ 20 is not a rejection |
| RAR 1.5 / 2.x archive and member comments match `rarfile`; stored old-style comments need no binary; RAR3 CMT reaches `member.comment`; RAR5 CMT stays archive-only |
| An encrypted old-style comment is `None` and spawns nothing |
| Stored names over `max_metadata_bytes` refuse at open (RAR4, RAR5, and a volume set weighing a split member's name once) |
| Compressed RAR 1.5-4 comments (old-style subblocks and `CMT` headers) over `max_metadata_bytes` (member and archive comments, each weighed by the larger of its declared size and its packed bytes, summed with the names) refuse at open before any decode |
| A compressed RAR 2.9-4 `CMT` comment is decoded by the selected program and `None` without one; its CRC32 and unicode bit are honoured; one declaring more than 256 KiB, or packing more than that, is dropped unread; an encrypted one behind plain headers spawns nothing; its packed bytes count toward the budget when larger than its declared size |
| A `CMT` comment whose data runs past the end of the file, stored or compressed, is a cut: RAR 1.5-4 and RAR5 list the members before it, then `TruncatedError`, and the comment is `None`, as `unrar` lists them; a `CMT` the walk reads (its bytes in the file, within the 256 KiB compressed cap, not split, and plain or under encrypted headers) whose packed bytes alone are over `max_metadata_bytes` is refused before it is read |
| RAR3 non-BMP name recovery from the 8-bit field |
| Listing without QO is a header-to-header walk; with QO, FILE headers already in it are not read (§1.1) |
| QO listing matches the FILE-header walk field-for-field |
| QO listing serves stored reads and keeps the archive comment; unreadable QO falls back to the walk |
| QO payload of non-FILE records parses in linear time; overlapping QO spans are refused |
| AUTO still lists small files QO omitted; `rar a` rewrites QO; FILE after QO is still listed |
| A QO copy no header the walk reaches matches is reported on a clean end, refused under `STRICT`, kept past the damaged-service-header cap, not reported after a cut, a damaged header, a damaged end block or without QO, and not listed, as in `unrar` |
| A malformed optional RAR5 extra record drops the record, not the archive; an unreadable encryption record costs its member and ends the listing in an error; a zeroed extra area does not retain one skip per byte; the extra area is placed by its declared size |
| An unknown compression version is `UnsupportedFeatureError` on read, for both decompressors and the solid pass; a stored member reads. In a solid archive so is a later member of its solid stream, and under `unrar` a later solid group too, worded by cause; `unar` reads a later group; a stored one reads |
| Bounded hostile parsing: the header-size vint, hostile packed sizes, hostile modes, out-of-range timestamps |
| RAR5/RAR3 `accessed`/`created` from the time extra, and `None` when the extra or slot is absent |
| RAR3 compressed-name decode fails closed on overrun; long RLE stays bounded (§4) |
| The >4 GiB RAR3 packed skip, and split-continuation identity checks |
| Member-table ceiling at parse via `listing_limits.max_members` |
| The SFX needle validator, its `DAMAGED` verdict, and a decoy skipped for the real payload |
| Metadata and bytes match `rarfile` on our fixtures and on the corpus |
| Mutation and coverage-guided fuzzing of the header walk |
| `extract_all` over a listing cut part-way writes the members before the cut, then raises the listing's error, in both modes, under any `OnProblem`, with no report; a selected hard link in the prefix still gets its source's bytes; an entry unmatched in the prefix is not reported; listing limits still refuse before any write |

**Building fixtures.** `uv run python scripts/fixtures/gen_rar_fixtures.py` regenerates most of
`tests/fixtures/rar/`; it needs the RARLAB `rar` writer, and because RAR 7 dropped `-ma4` it
downloads a checksum-pinned RAR 6.23 into the user cache for the RAR4 variants. The corpus
archives under `tests/fixtures/corpus/rar/` are committed and manifest-pinned instead
(ADR 0016), so the corpus RAR column runs everywhere `unrar` exists. The two RAR 1.5 / 2.0
comment archives are borrowed from `rarfile` and cannot be regenerated. The hostile-argv
fixtures were built by `make_hostile_fixtures.py` in the review folder and pushed by the
maintainer, since the review container had no writer. Live `rar a` tests skip without
the writer — three SFX tests, a multi-volume roundtrip, and the QO listing pins that
need `-qo+` or live AUTO; the gap and what would close it are in
[`tests/fixtures/rar/README.md`](../../tests/fixtures/rar/README.md).

## 9. References

- [RAR 5.0 archive format](https://www.rarlab.com/technote.htm) — RARLAB's own metadata
  reference, and what the RAR5 parser is written against: §1 data types (the vint encoding
  every length uses) · §2 general archive structure (the signature, and the block header
  whose own size field drives the walk) · §3 archive blocks (MAIN, FILE, ENCRYPTION, ENDARC,
  and the FILE extra records — redirect, hash, file times, encryption, version) · §4 service
  headers. It covers **RAR 5.0 only**, naming the RAR 4.x signature once for contrast; older
  technotes are linked from the [Library of Congress RAR entry](https://www.loc.gov/preservation/digital/formats/fdd/fdd000450.shtml).
  The compression algorithms are documented nowhere. The parser here also drew on
  [`rarfile`](https://github.com/markokr/rarfile), on reading the UnRAR source, and on the
  `archivey-dev` `rar-native-metadata-reader` exploration; the RAR3 SHA-1 string-to-key and
  Unicode filename decompression are adapted from `rarfile` 4.3 under the ISC licence
- Specs and pages: [`access-modes.md`](../topics/access-modes.md) ·
  [`extraction.md`](../topics/extraction.md) ·
  [`packaging.md`](../topics/packaging.md)
- Code: `internal/backends/rar/parser.py` (picks the walk, volumes) · `rar/rar3.py` and
  `rar/rar5.py` (the two header walks) · `rar/headers.py` (what both walks share) ·
  `rar/crypto.py` (header crypto) · `rar/diagnostics.py` (the reader's diagnostic
  emitters) · `rar/reader.py` (member mapping, solid demux, temp materialization, exit
  mapping) · `rar/unrar.py` (binary discovery, argv construction) ·
  `internal/backends/rar/detect.py` (SFX hit validator) · `internal/volumes.py`
  (sibling discovery, shared with 7z and ZIP)
- Decisions: ADR [0002](../decisions/0002-native-rar-metadata-unrar-data.md) (native
  metadata, `unrar` data) · ADR [0016](../decisions/0016-committed-rar-corpus-fixtures.md)
  (committed corpus fixtures) · ADR [0003](../decisions/0003-member-streams-opt-in.md)
  (member streams opt-in) · ADR [0010](../decisions/0010-no-silent-buffer-nonseekable.md)
  (no silent buffering)
- Review: [`2026-07-16-rar-reader`](../../review/archive/2026-07-16-rar-reader/SUMMARY.md)
  — F1–F6 with
  [`unrar-boundary.md`](../../review/archive/2026-07-16-rar-reader/unrar-boundary.md) and
  [`hostile-input.md`](../../review/archive/2026-07-16-rar-reader/hostile-input.md)
- Investigations:
  [`alternative-rar-decompressors.md`](../investigations/alternative-rar-decompressors.md)
  (the decompressor matrix, macOS install) ·
  [`rar-corpus-sweep-diagnosis.md`](../investigations/rar-corpus-sweep-diagnosis.md)
  (why the RAR column ran nowhere; the cross-format symlink digest table)
- Probes: `scripts/investigations/exploration/rar_unrar_input_matrix.py` (input modes, volume discovery,
  emission policy) · `scripts/investigations/exploration/rar_decompressor_matrix.py` (the §3 table). The
  input-mode and emission questions were first investigated in
  [PR #101](https://github.com/archivey-dev/archivey/pull/101), which was never merged; its
  conclusions are stated here and its measurements are what the first script re-runs, so the
  PR is provenance rather than a live reference
- Registers: [`threat-model.md`](../threat-model.md) O1, C1 · [`known-issues.md`](../known-issues.md)
  (MacPaw `unar` silent-wrong)
- Topic: [`prefixed-archives.md`](../topics/prefixed-archives.md) (the shared SFX machinery)
- User-facing: [`docs/formats.md`](../../docs/formats.md#rar) ·
  [`docs/install.md`](../../docs/install.md#getting-rarlab-unrar-or-rar) ·
  [`docs/formats.md`](../../docs/formats.md)
