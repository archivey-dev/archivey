## ADDED Requirements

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
`MEMBER_HIDDEN` with `method="unlisted_header"`. A found copy of a listed member's name
SHALL be current only when the listed copy that would be current cannot be read. Found
members SHALL count against `max_members`, and their names and extra fields against
`max_metadata_bytes`. `ArchiveInfo.member_count` SHALL be `None`.

An archive the default refuses at open for damage SHALL open when it holds a local header
anywhere; its listing SHALL end in that error.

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
| Local headers overlapping under long names, `max_metadata_bytes` crossed | `ResourceLimitError` |

## MODIFIED Requirements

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
damaged SHALL be listed and passed as a forward read passes it. `ArchiveInfo.member_count` SHALL be
`None`. With no member before the walk's error, `open_archive` SHALL raise it. A walk
that meets more local headers than `max_members` SHALL stop there and the archive
SHALL open; the listing then raises `ResourceLimitError` as when the directory's
entries cross the limit: a streaming pass, from a file as from a pipe, yields the
members before it first, and a random-access listing lists none.
After that streaming pass, `members_report_if_available()` SHALL return `None`, as for
a pipe read.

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
