# Zoo

Current maintainer truth for Zoo: what Rahul Dhesi's `zoo` (1.x and 2.x, 1986 to 1991,
for Unix, DOS, VMS and the Amiga) writes. A Zoo archive is a header and a chain of
directory entries, each naming the offset of the next. There is no index, and each
member is compressed on its own. The reader is written against `archivey.formats` and
ships in [`archivey-legacy-formats`](../../packages/archivey-legacy-formats/README.md).
Without the package archivey still recognises a Zoo archive, and refuses it with
`pip install archivey-legacy-formats`. `ZOO`, `ZooExtra` and `ZooOptions` are names of
that package, not of `archivey.types`
([DR-13](../design-rules.md#dr-13-a-public-name-earns-its-place)).

It was first written as a plugin outside this repository, from the
[plugin guide](../../docs/adding-a-format.md) alone, as a test of the guide.

## At a glance

| | |
| --- | --- |
| Read | Yes. `archivey_legacy_formats/zoo.py`, a `ZooHandler` (`IndexedFormatHandler`) and a `ZooReader` (`IndexedReader`) |
| Write | **Not shipped.** archivey writes ZIP, TAR and some single-file formats ([`topics/writing.md`](../topics/writing.md)) |
| Source | A file or a stream that can seek, from its start. Not a pipe: entries and comments can be anywhere in the file |
| Listing cost | Entry by entry: two or three small reads each |
| Access cost | `DIRECT`: each member is its own stream |
| Dependencies | None but archivey. LZW through `zoo_lzw_decoder.py`, and LZH through LHA's `lzh_decoder.py`, both in Python; with archivey-speedups 0.3.0 or later, its `lzh` kernel (`speedup("lzh")`) decodes both |
| Encryption | None in the format |
| Name encoding | Bytes. UTF-8 first, then `fallback_encoding`, then escaped, as in every format |
| Checksums | A CRC-16 of each type 2 directory entry, checked when it is read; a CRC-16 of each member's data, checked by the read |
| Refuses | Methods past 2 and file structures other than 0, when read; an archive header or a directory entry of a later type |
| Contract | [Guarantees](#guarantees) below, with the tests §5 names. No OpenSpec spec |

Not here, though a reader might look for it: self-extracting programs, which archivey
does not look for a Zoo archive in; and resuming past a damaged directory entry (§4).

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The rest of this page describes how the reader behaves today and may change.
Rows also promised in the public docs (`docs/formats.md`, Zoo, and its pipe section)
change only together with that page. Behaviour every reader shares is not repeated here.

| Guarantee | Why |
| --- | --- |
| The listing has one member per directory entry not marked deleted, in the order of the chain | The chain's order is the only order a member has |
| An entry marked deleted is left out, and counted in `info.extra["zoo.deleted_count"]` once the archive is listed. `ZooOptions(include_deleted=True)` lists it, with `extra["zoo.deleted"]` and `is_current` false, wherever it sits in the chain | A user deleted it, so by default it is not a member (DR-6, `zoo` does the same), and the count keeps it from being hidden. `is_current` keeps `extract_all()` from writing it over the live file of its name (DR-1) |
| When an archive holds several generations of a name, all are listed with their number in `extra["zoo.generation"]`, and only the last in the chain is current | The same rule as every format with repeated names (DR-5). `zoo` adds the newest last |
| Stored, LZW and LZH members are read, with no dependency but `archivey-legacy-formats`. A member of another method, or of a file structure other than 0, is listed, and reading it raises `UnsupportedFeatureError` | These are all the methods `zoo` 2.10 writes. The caller can tell "needs another tool" from damage (DR-4) |
| `modified` has the zone the entry names, and none when it names none. A zone a day or more from UTC is dropped and reported as `MEMBER_TIMESTAMP_INVALID` | Zoo stores local time and, since 2.0, the zone (DR-1: no zone is made up) |
| `mode` is set only when the entry says it holds Unix permissions. `\` becomes `/` in the names of a DOS entry alone | On Unix `\` is an ordinary character of a name |
| A directory entry with a wrong tag, a failed CRC-16, a place inside the header, names that run past it or an unusable name raises `CorruptionError`, after the members before it. So does a chain that comes back to an entry it has passed | Only the entry says where the next one is (DR-1, DR-9) |
| Entries marked deleted count toward `max_members` even when they are left out | A long chain of them would otherwise have no bound (DR-9) |
| A member read to its end has its data checked against its CRC-16. A match sets `verified` to `Verification.CHECKSUM`, a mismatch raises `CorruptionError` | Bytes that differ from the archive's record must not pass as the member (DR-1) |
| A set bit after the end of a member's LZW or LZH data, inside its stored size, raises `CorruptionError` once the content is read, though the CRC-16 matches. Zero bits there report nothing | Leftover input in a member is damage, and zeros are the end block and padding `zoo` writes (DR-3) |
| A non-zero byte after the last byte the directory uses reports `ARCHIVE_TRAILING_DATA` | Something the listing does not account for (DR-3) |

## 1. Structures

From `zoo` 2.10's `zoo.h`, and checked on the sample files. All fields are
little-endian.

**The archive header.** 20 bytes of text (`ZOO 2.10 Archive.`, then `0x1A` and zeros),
the tag `DC A7 C4 FD` that detection looks for, the first entry's offset and its
negative as a check, and the version needed to read the archive: 34 bytes. When the
first entry is not at 34, a second part follows: a type, the archive comment's offset
and size, and a byte with the generation settings (`0x80` on, the low four bits how many
to keep).

**A directory entry.** 51 bytes: the tag, the entry's type, the method, the next entry's
offset, the data's offset, a DOS date and time, the data's CRC-16, the original and
stored sizes, a version, the deleted mark, the file structure (0), the comment's offset
and size, and a DOS name of 13 bytes. A type 2 entry adds the variable part's size, a
time zone, the entry's own CRC-16 (over the entry with those two bytes as zeros) and the
variable part: the sizes of the long name and the directory, both strings, the system (0
Unix, 1 DOS, 2 portable), three bytes of attributes, a byte of generation flags and the
generation number. A field is there only when the variable part is long enough.

The last entry has a next offset of 0 and names no member.

**The time zone** counts quarters of an hour west of UTC, as a signed byte; 127 is none.

**Attributes** hold Unix permissions in their low nine bits when their top two of 24 are
`01`.

## 2. Methods

- **0**, stored.
- **1**, LZW: codes of 9 to 13 bits, least significant bit first, 256 to clear the
  table, 257 at the end. `.Z`'s decoder cannot read it: that one has no end code, starts
  its table one code earlier and pads its codes to groups of eight. About 7 MB/s in
  Python and 180 MB/s with archivey-speedups, whose `lzh` kernel has it as the method
  `"zoo_lzw"`: it has the interface that kernel already had, where the `lzw` kernel's is
  `.Z`'s.
- **2**, LZH: the layout of LHA's `-lh5-`, which `lzh_decoder.py` reads as it is. Zoo
  ends it with an empty block, 16 zero bits and the padding of its byte. A match before
  the first byte of output copies spaces; no writer makes one, and the CRC-16 refuses
  the result. About 10 MB/s in Python and 220 MB/s with archivey-speedups.

A member that decodes to more than its size is `CorruptionError`. So is one with a set
bit after its end (the LZW end code, or the last LZH block) inside its stored size,
found by the read past the last byte. Both decoders, the Python one and the kernel, tell
it with `ends_clean`, which covers the input they were given; `_ZooPackedStream` checks
the stored bytes they did not ask for.

## 3. Generations and deleted members

`zoo` does not rewrite an archive to change a member. It adds an entry at the end, and
marks the one it replaces as deleted, or keeps it as an older generation when
generations are on (`zoo gA+`). `zoo P` packs the archive and drops the deleted ones.

## 4. Damage

The entry's CRC-16 fails, and the listing stops there: the next offset is in the damaged
bytes, and nothing else in the file confirms it. ARJ and LHA go on in the same case
([ARJ](arj.md#guarantees)), where a sound header at the place the size points to
confirms the size. Zoo could do the same with the next entry's tag and CRC-16. Not done
yet.

## 5. Tests and fixtures

- `tests/test_zoo.py` in `packages/archivey-legacy-formats`:
  `tests/fixtures/external/zoo_210`, written by `zoo` 2.10; archives from a test-only
  writer (`tests/zoo_util.py`) with each field damaged; and `archivey.testing`'s checks.
- Fuzz target `zoo` (`tests/atheris_fuzz`).
