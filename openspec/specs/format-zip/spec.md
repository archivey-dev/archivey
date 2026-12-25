# ZIP Format Behavior

## Purpose

ZIP archives are read through the unified `ArchiveReader` API using archivey's
own parser for the end record, central directory and local headers
(`internal/backends/zip/parser.py`) and archivey's shared codec layer for
member data. ZIP listing is indexed, member access is direct, and a seekable
source is read through its central directory. A source under `pipe=True` is read in
one forward pass over the local headers. Read-only: writing is
not shipped for any format.

Everything else about ZIP is not in this spec: the Guarantees section of
`dev-docs/formats/zip.md` is the contract for it. What is left here is how names and
comments are decoded, and an archive whose end record is missing.

## Related specs

| Spec | Relationship |
| --- | --- |
| `archive-reading` | `fallback_encoding`, member names and their diagnostics |
| `diagnostics` | The codes that the requirements here name |

## Requirements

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
