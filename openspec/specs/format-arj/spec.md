# ARJ Archive Support

## Purpose

ARJ archives (`.arj`; what ARJ for DOS, ARJ32 and ARJ for Unix write) are read through
the unified `ArchiveReader` API. The reader is written against `archivey.formats` and
ships in the package `archivey-legacy-formats` (`packaging-and-extras`), with its own
decoders for methods 1 to 4, in Python. The format handbook is
`dev-docs/formats/arj.md`.

## Related specs

| Spec | Relationship |
| --- | --- |
| `archive-reading` | Reader API and member metadata |
| `access-mode-and-cost` | Listing header by header, direct access, seekable source required |
| `format-detection` | `60 EA` at offset 0, and behind a self-extracting stub |
| `format-plugins` | The handler and reader API the backend is written against; `FormatPolicy(replace=)` accepts `"arj"` |
| `archive-data-model` | `CompressionAlgorithm.LZH` and `ARJ_FAST` |
| `diagnostics` | `ARCHIVE_EOF_MARKER_MISSING` with `expected_marker="end_of_archive_header"` |
| (LHA, `dev-docs/formats/lha.md`) | Shares the LZH decoder: ARJ methods 1 to 3 are its `"arj"` method |

## Requirements

### Requirement: Read an ARJ archive's members from a seekable source

The ARJ backend SHALL read the main header, then list one member per header, in archive
order, until the end header or the end of the file, checking the CRC-32 of each basic
and extended header. A member SHALL be named by its stored name, with `\` separators
turned into `/` when the host is MS-DOS, OS/2 or Windows. It SHALL carry the stored and
original sizes, the modification time (a Unix time in UTC when the host is Unix or NeXT,
a naive DOS time otherwise), `accessed` and `created` when the header has them, the Unix
mode (Unix hosts) or `windows_attrs` (other hosts), the host as `create_system`, and
`extra["arj.method"]` and `extra["arj.file_type"]`. File types 0 and 1 SHALL be files, 3
a `DIRECTORY`, and 6 with a `U` extended header a `SYMLINK` or `HARDLINK` with its
target, or `OTHER` for a FIFO or device; types 4, 5 and a type 6 without the header
SHALL be `OTHER`. The backend SHALL read stored members and decode methods 1 to 4, check
each member's CRC-32 and report a member read to its end as `Verification.CHECKSUM`. A
pipe SHALL be refused with `StreamNotSeekableError`.

#### Scenario: ARJ listings

| Case | Expected |
| --- | --- |
| ARJ 3.10's archives of each method | The same bytes the files had; `LZH` for methods 1 to 3, `ARJ_FAST` for 4 |
| ARJ 3.10 symlink, hard link, FIFO and directory | `SYMLINK`, `HARDLINK` to the first name, `OTHER`, `DIRECTORY` |
| Commons Compress's three ARJ archives | The same listing and bytes as Commons Compress |
| A DOS-host member with `\` separators | `/` separators; DOS time; `windows_attrs` |
| No end header after the last member | Every member listed; `ARCHIVE_EOF_MARKER_MISSING` |
| `0x00` or `0x1A` padding after the end header | No diagnostic |
| Other bytes within 64 KiB after the end header | `ARCHIVE_TRAILING_DATA` |
| An ARJ-SECURITY envelope right after the end header, as the main header places it | No diagnostic; the envelope is not checked |
| Bytes after that envelope | `ARCHIVE_TRAILING_DATA` |

### Requirement: Read an ARJ archive behind a self-extracting stub

archivey SHALL look for `60 EA` behind a self-extracting stub, whether the package that
reads ARJ is installed or not. It SHALL read the header at each candidate and accept it
only when its size, CRC-32, fixed part and name hold, its file type is the main header's
(2), and each of its extended headers passes its CRC-32, so that a header the reader
refuses does not hide an archive after it. A main header the source ends inside SHALL be
graded `DAMAGED`. When the source does not start with `60 EA`, an open SHALL run the
same scan over the shared SFX window, so a forced `format="arj"` opens the archive
detection would.

#### Scenario: ARJ self-extractors

| Source | Result |
| --- | --- |
| ARJ for Unix's `arj a -je1` (an ELF stub) | Detected as ARJ by the SFX scan, `payload_offset` at the main header; members read |
| A DOS `MZ`, PE or ELF stub, then an archive | The same |
| Bytes with no executable cue, then an archive | Found by the leading-bytes scan; members read |
| The same, with `format="arj"` | The same archive is found |
| Any of these, `archivey-legacy-formats` missing | Detected the same; opening raises `PackageNotInstalledError` with `pip install archivey-legacy-formats` |
| A PE with an archive in its sections and another at its overlay start | The one at the overlay start (`format-detection`, *Overlay start first*), detected and with `format="arj"` |
| `60 EA` in the stub, bare or with a header whose CRC-32 fails | The candidate is passed over |
| A stub and no `60 EA`, with `format="arj"` | `CorruptionError` ("Not an ARJ archive") |
| A stub cut inside the main header, with `format="arj"` | `TruncatedError` |

### Requirement: Refuse what the ARJ reader cannot read

The backend SHALL raise `CorruptionError` for a header without `60 EA`, a basic header
over 2600 bytes or under its fixed part, a basic or extended header that fails its
CRC-32, a name with no NUL, a second main header, a Unix special header cut short, and a
member whose data fails its CRC-32 when the member is not garbled or its password was
`CONFIRMED`. A garbled member read under an `INCONCLUSIVE` password (one password, no
full check) whose data fails its CRC-32 or its decoder SHALL raise the
wrong-password-or-damage `EncryptionError` instead. It SHALL raise `TruncatedError` for
a file that ends inside a header or a member's data, garbled or not. A method past 4,
and a garbled member of an archive whose main header names the GOST cipher (encryption
version 2 or later) SHALL raise `UnsupportedFeatureError` when read.

#### Scenario: ARJ refusals

| Case | Expected |
| --- | --- |
| A header byte changed | `CorruptionError` (CRC) |
| A member's data changed | `CorruptionError` |
| The file cut inside a member | `TruncatedError` |
| A garbled member, encryption version 2 | Listed, `is_encrypted`; `UnsupportedFeatureError` on read |
| Method 9 | Listed as `UNKNOWN`; `UnsupportedFeatureError` on read |

### Requirement: Read an ARJ volume set as one archive

Volumes back to back SHALL be read as one archive: where a volume's main header has flag
`0x04`, the listing SHALL go on at the main header after its end header. A member split
across volumes (flag `0x04` on a part that goes on, `0x08` on one that continues) SHALL
be listed once, with the first part's metadata, the parts' sizes added up and no CRC-32,
and read as its parts in order, each held to its own size and CRC-32 and degarbled with
its own modifier. A part continues a member only as the first member of the next volume,
with the same name and, where the header has it, the start the parts so far add up to.

A part that is not there SHALL leave the member listed with no size, and reading it
SHALL raise `TruncatedError`. A set with a volume or a part missing SHALL raise
`TruncatedError` after the members of the volumes there are listed.

A path `name.arj`, `name.a01` … `name.a99` or `name.100` … `name.999` SHALL find its set
beside it (`archive-reading`): the files with those names that start as an ARJ archive
does, in the order of their numbers, up to the first whose main header says no volume
follows. A number with no file, the `.arj` included, SHALL be passed over. A gap between
two whole members SHALL be told from the volume names in the main headers.

Basis: the maintainer's request for ARJ volume sets; DR-2 (a missing volume: list
everything in the volumes present, then raise); the format, which stores no CRC-32 of a
whole split member.

#### Scenario: an ARJ set that cannot say it is incomplete

- **WHEN** the last volume of a set is opened alone and no member goes on into it
- **THEN** its members are listed with no error, since nothing in it says that it is a
  volume

### Requirement: Read garbled members with the caller's password

A garbled member (flag `0x01`) of an archive with encryption version 0 or 1 SHALL be
listed with `is_encrypted` and read with the caller's `password=` through a
`NeedsPassword` request (`format-plugins`). The garble XORs each stored byte, counted
from the member's first stored byte, with a password byte plus the header's modifier
(byte 7), modulo 256, the password repeating. The check SHALL say `INCONCLUSIVE` for any
non-empty password, since nothing before the data tells a wrong one; the full check
SHALL decode the member to its CRC-32 in bounded chunks and say `REJECTED` on a mismatch
or a decoder failure over the complete stored bytes, `CONFIRMED` on a match over at
least 4 bytes, and `INCONCLUSIVE` on a match over fewer. A source that fails or ends
inside the stored bytes SHALL raise its own error. Under an unconfirmed password, a
decoder failure while the caller reads SHALL raise the wrong-password-or-damage
`EncryptionError`. `ReaderArchiveInfo.is_encrypted` SHALL stay false: the listing is not
garbled.

#### Scenario: Garbled ARJ members

| Case | Expected |
| --- | --- |
| `password="secret"`, the right one | The member reads; its CRC-32 is checked |
| No password | `EncryptionError`, "pass password= to read it" |
| `password=["wrong", "secret"]` | Both pass the check; the full check rejects `wrong`; the member reads |
| `password="wrong"` alone, no provider | The read raises the wrong-password-or-damage `EncryptionError` |
| `password=["a", "b"]` | Both rejected by the full check: the wrong-password-or-damage `EncryptionError` |
| Provider only, two members, one password, `extract_all()` | The provider is asked for the first member only; the CRC-32 confirms and promotes the answer |
| Provider only, `stream_members()`, the first member skipped | The provider is asked only for the member read |
