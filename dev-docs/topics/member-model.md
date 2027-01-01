# Members and formats as data

**In one minute.** Every reader hands out the same `ArchiveMember` whatever the format,
with `None` where the archive does not say. A member is a live object: archivey fills in
what it learns later. This page has what callers may rely on in these records, and the
rules a backend follows to fill them. Each field is described in its docstring in
`src/archivey/types.py`, which is the [API
reference](../../docs/api.md#members-and-archive-details). What a format puts
in each field is on its page in [`formats/`](../formats/README.md), and `verified` is in
[`verification.md`](verification.md).

## Guarantees

**Fields**

| Guarantee | Why |
| --- | --- |
| A field is `None` when the archive does not record it, and never a made-up default | `0` for an owner or 1980 for a date would be written to disk as if it were true |
| `name` keeps what makes a stored name dangerous: a leading `/` and `..` stay | Hiding them would hide the attack. Extraction refuses them instead |
| `raw_name` has the bytes as stored, so a name that was decoded wrongly can be decoded again | archivey has to guess for old archives |
| `created` is a birth time. The Unix change time is in `ctime`, in every format | A backup tool that takes one for the other sorts and restores wrongly |
| `fallback_encoding="auto"` guesses the encoding of the names that say none and are not valid UTF-8, by the rules in §2. Without it no name is guessed | A guess can be wrong, so the caller asks for it |
| Two entries with the same name are both listed, and `is_current` is `True` on the one that the archive makes current. An older version that the archive keeps as history is never current | Extraction and lookup need one answer, and an audit needs all of them |
| `info.is_encrypted` is about the member list, `member.is_encrypted` about its data | The first means "ask for a password before listing" |
| `member.is_encrypted` is `True` also when archivey could not rule it out, with a diagnostic | "Not encrypted" would be a wrong answer |
| Stored checksums are in `hashes` as `bytes`, under the name of their real algorithm | They can be compared with a computed value |
| `size`, `compressed_size`, `compression` and `hashes` describe the data that the member's own entry stores, in every format, plugins included ([Data fields](#data-fields)). A directory, a hard link, a device and an anti-item have none: `size` is 0, `compression` is empty and `hashes` has no digest. A symlink's `size` is the length in bytes of the `link_target` it lists, in UTF-8 (where the target is the member's data, the length the archive records for it) | The sizes of an archive add up without a check of each type, and `None` keeps one meaning: not known yet |
| Unknown compression methods and unknown keys in `extra` do not raise | An archive from a newer tool still lists |

**Kinds of member**

| Guarantee | Why |
| --- | --- |
| A device, FIFO or socket without data is `OTHER` in every format, and extraction never creates it | An empty file in its place would hide what the archive said |
| **An entry that has data is never hidden behind its type.** A "device" with data is a `FILE`, and a directory with data can be opened. Both are reported. The one exception is GNU tar's own list of a directory's contents (`tar -G`), which is no file data ([`tar.md`](../formats/tar.md)) | [DR-25](../design-rules.md#dr-25-type-follows-the-formats-own-type-field-contradictions-are-reported-and-lose-no-bytes) |
| The kind that the archive named stays readable in `extra["special_file_type"]` | The type alone no longer says it |
| Windows junctions and links are `SYMLINK`, with `is_junction` and `is_reparse_point` | Their targets are Windows paths |
| `link_target_unrecorded` is `True` only when the archive has no target. It is `False` for a target that could not be read | The first is a fact about the archive, the second may work with a password |

**Members are live objects**

| Guarantee | Why |
| --- | --- |
| Archivey completes a member in place: the object from a loop is the one that gets its size, link target and checks | A program can keep members and look again |
| Only `is_current`, `size`, and a link's fields (`link_target`, `link_target_member`, and the `type` of a Windows reparse point) change after a member is handed out, apart from `verified`, `verifiable` and `diagnostics` | A program must know what to wait for |
| `is_current` is right once the listing or the pass reaches the end of the archive. A loop that was left or failed does not update it, and damage can hide a later copy: `members_report().error` says so | The part that was not read could have changed the member |
| A `size` or `link_target` that archivey does not know is `None`, and only a read that finds it fills it in | A guess would look like a fact |
| `replace()` returns a copy and leaves the original as it is. The copy does not follow later changes, except that a link target read through it is filled in | It is an edit, not a second view |
| Members compare by their metadata. `hashes`, `extra`, `diagnostics`, `link_target_member` and the verification fields do not count. A size or link target that a read fills in later does. They cannot be hashed | Checking a member should not make it a different one. A record that changes is no safe key |

**Formats and names**

| Guarantee | Why |
| --- | --- |
| An `ArchiveFormat` is a container and the compression around it, and equal pairs are equal | `.tar.gz` is a TAR to one program and a gzip file to another |
| A container, compression or method name that archivey does not know can be written down, compared, copied and pickled. Using it in a call raises `ArchiveyUsageError` before the source is read | A settings file may name a plugin that is not loaded yet |
| The constants can be compared with `is`, also after `pickle` | They were enums, and programs do that |

## 1. How a name is normalised

`internal/naming.py` does this in one place, in this order:

1. `\` becomes `/` only where the format says that it separates (RAR, and ZIP written on
   DOS or Windows). On a TAR it is part of the name.
2. A leading `./` goes, and `/./` becomes `/`.
3. `//` becomes `/`.
4. A directory gets a `/` at the end.
5. A name is never empty: the root is `.`.

A change is reported with `MEMBER_NAME_NORMALIZED`, except for a leading `./`, the `/`
added to a directory, and the `/` that a ZIP stores after a directory link.
`tar czf a.tar.gz .` writes `./` on every member, and reporting that would make `STRICT`
refuse ordinary archives (maintainer, 2026-10-31).

`name_encoding` names the fallback codec when the stored bytes are not valid UTF-8 and
either declare no encoding or break the one they declare. The field is set whether or
not the matching report is kept. The two kinds of member that have the field and no
report are in its docstring.

## 2. Guessed names

These rules are part of the guarantee about `fallback_encoding="auto"`: each numbered
rule is a promise. How well the guess does, and how it is made, is in [the
investigation](../investigations/name-encoding-guess.md).

1. The guess takes the place of an encoding that the caller names, and only there. An
   encoding the archive declares, a name that is valid UTF-8, a ZIP Unicode Path field
   and the Joliet name of an ISO file all come first.
2. It is made for each archive from the bytes of its own member names and link targets,
   in the order they are stored, and from nothing else. So a limit, a second listing or
   the members that were asked for do not change a name. A pipe gives the names that a
   file gives.
3. Until there are enough names to settle an encoding, and for a name that the settled
   one cannot decode, the name is what the format gives without `fallback_encoding`.
   Earlier names are not changed afterwards. A character that is cut at the end of a
   name does not count as undecodable: its byte stays as a lone surrogate.
4. A guessed name is reported like one decoded with the caller's encoding:
   `name_encoding` and `MEMBER_NAME_FALLBACK_ENCODING` name the encoding, and `raw_name`
   has the bytes.
5. Comments, user and group names and an ISO volume name are never guessed, and neither
   is the name in a RAR 1.5-4 header whose checksum is wrong.
6. An archive inside an archive makes its own guess, from its own names.

## 3. When data and type disagree

The format's own type field decides, and bytes are never lost:

| Entry | Listed as |
| --- | --- |
| ZIP, 7z, RAR or ISO entry whose Unix mode is a device, FIFO or socket, without data | `OTHER` |
| The same with data (`zip -FI` on a pipe) | `FILE`, `MEMBER_SPECIAL_FILE_HAS_DATA` |
| TAR device or FIFO header with a size | `CorruptionError`: the type byte is the structure, and GNU tar ignores the size |
| TAR type byte that archivey does not know | `FILE` with data and `OTHER` without, `MEMBER_TYPE_UNKNOWN` |
| Directory with a size, or a body where an empty one is expected | `DIRECTORY`, `MEMBER_DATA_IGNORED`. Extraction makes the directory. A GNU dumpdir has a `size` of 0 and no report |
| ZIP or 7z entry with the reparse bit, and data that is no link | `FILE`, and `is_reparse_point` stays |

`open()` reads a directory that declares data where the bytes can be decoded, checked
like a file's. A directory with no data, an `OTHER` and an `ANTI` are usage errors.
`stream_members()` gives a stream for the same members.

Several of these shapes are written by no tool we have, so their tests build them: a
junction with its data in a ZIP, RAR5 Windows links, a TAR device, and a 7z delete
marker where the installed `7z` cannot write one. The tests say so.

### Data fields

`size`, `compressed_size`, `compression` and `hashes` say the same thing in every
format: they describe the data that the member's own entry stores.

| Member | `size` | `compression` | `hashes` |
| --- | --- | --- | --- |
| File | The length of its data, or `None` until a read finds it | The methods of its data | The stored digests of its data |
| Directory, device, FIFO, socket, anti-item, with no data | 0 | Empty | None |
| Directory that declares data | The declared length | As a file | As a file |
| Symlink | The length in bytes of the `link_target` it lists, in UTF-8. Where the target is the member's data and the index records its length (ZIP, 7z, RAR 1.5-4), the length the archive records for that data, which is known without a read of the data (a listing reads the data to fill `link_target` unless `read_link_targets=False`, and the size does not wait for it); for a Windows reparse point that is the reparse data. A plugin that gives a symlink a size keeps it | Empty when the target is in a header (TAR, RAR5, most formats). The method of the target's data when the target is data (ZIP, 7z, RAR 1.5-4) | As `compression` |
| Hard link | 0: its bytes are its target's | Empty | None |

- `compressed_size` is what the archive records for that data, and `None` in a format
  that records none per member (TAR, and a 7z member, which lists its folder's).
- `None` in `size` means only "not known yet" (§4). No type of member has it as its
  normal value.
- A file that is a stored copy of an earlier member (`extra["is_file_copy"]`, RAR5) is
  a file: it lists the size of the bytes it repeats.
- A plugin's members follow the rule without the plugin doing anything: archivey
  corrects the fields of each member a plugin lists, and raises nothing
  (`format_adapter._settle_data_fields`). A symlink that a plugin gave no size gets the
  length of its `link_target` in UTF-8. One that a plugin gave a size keeps that size:
  it is how a plugin whose target is the member's data lists the recorded length, and
  what a plugin written to the earlier guide gave for a target in another encoding.
- A symlink's size is counted on the listed text, not on the stored bytes, in every
  format that keeps the target in a header, and in CPIO, whose listing reads the
  target from the data. No reader measures it: TAR, RAR5 and the folder reader call
  `link_target_length`, and the adapter does for a plugin. So the
  size is what the link has once extracted, a caller can check it against
  `link_target`, and it follows the codec that read a target that is not UTF-8. A
  RAR5 Windows link does not count the `\??\` prefix that `link_target` drops.

## 4. What can still change

A member waits for one of three things:

- **The end of the listing.** Until then a later entry can have the same name, and links
  have no target member. `members()`, `members_report()`, `get()` and a pass that
  reached the end settle it. `members_report_if_available()` does not, since it resolves
  no links.
- **A link target stored as data** (ZIP, 7z, RAR 4). The default reads it while listing.
- **A size that only a full read finds** (`.gz`, `.bz2` and the other single files that
  record none, and a ZIP member from macOS whose size was stored modulo 2³²). A read
  from start to end without a skip sets it, and for that ZIP member only when the length
  and the CRC-32 agree.

A listing that ended on damage cannot say that `is_current` is right, since the lost
part could hold a later entry of the same name. `members_report().error` says so. The
public description is in [Members that change
later](../../docs/reading.md#members-that-change-later).

## 5. For who writes a backend

- `created` and `ctime`: a format with one slot (ZIP, RAR, 7z) fills at most one of the
  two, by who wrote the archive. Rock Ridge and libarchive's PAX records fill both.
- `is_current`: mark only your own history rows (`FILE;1` in RAR and ISO). The shared
  pass marks repeated names and leaves those rows alone.
- `compression` lists the methods in the order they were applied. An unknown one is
  `UNKNOWN`. RAR's own methods are `RAR` with the level.
- `extra`: each key has a constant that carries its type (`ZipExtra.COMPRESS_TYPE`), and
  is a plain string at run time. A shared key is an `EXTRA_*` constant.
- `member_count` is `None` when counting would need a scan of the archive, or when the
  index is damaged or over the listing limit.
- `is_solid` and `cost` hold from the open, since a caller may choose there to list an
  archive only when that is cheap. A reader that cannot rule out a costly part says the
  costly value. CPIO has an exception, for a compressed archive that the end of the file
  does not show ([Cost of several archives](../formats/cpio.md#cost-of-several-archives)).

### `data_layers()`

`reader.data_layers(member)` leads from the archive file to a member's data, one
`DataLayer` at a time. Only ZIP and plain TAR answer so far. `None` means that archivey
does not say, so a format can start to answer without a change for callers. The types
were settled for every format at once (maintainer, 2027-01-01), with a throwaway reader
that took the places out of each parser's records. A format that is added fills them
like this:

| Case | Layers |
| --- | --- |
| A file object or file with data in front | Offsets count from where the source starts, never from the archive's own start |
| An archive in several files | Offsets count in the files laid end to end |
| Compressed TAR | Two: the whole file with its compression, then the member's run in the TAR |
| 7z | The folder's packed stream with its coders, then the member's run in the folder's output. The second is left out when the member is the whole output |
| 7z with BCJ2 | The same, and the first layer has one run for each of the folder's packed streams. `methods` is `member.compression`, so it does not say how the side streams are packed |
| Solid RAR | One layer for each member, with `needs_earlier` on all but the first |
| A file in several pieces (ISO, a RAR across volumes) | One layer with several runs |
| A sparse file, or a UDF extent that was never recorded | One layer, with a run whose `offset` is `None` for each hole |
| A raw CD image | `None`, or one run for the data of each sector |
| Encrypted data | `is_encrypted` on the layer that holds it. AES is not in `methods`, as it is not in `compression` |

The view of a whole file needs no call of its own: members in one solid block have equal
first layers. A reader never decodes anything to answer, and it refuses what `open()`
refuses before it decodes.

## 6. Decisions

- **Members are mutable** ([ADR 0007](../decisions/0007-mutable-archive-member.md)). A
  streaming pass learns a member's size after it handed the member out.
- **`is_encrypted` of the archive means the list, in every format** (maintainer,
  2026-12-23). It used to differ by format.
- **The data fields describe the member's own data** (maintainer, 2026-12-29). Before, a
  directory listed `size` 0 in ZIP, RAR and 7z and `None` in TAR and every plugin
  format, a symlink listed its target's length everywhere but there, and a RAR 1.5-4
  directory listed a CRC-32 of zero. The other rule considered was `None` for everything
  that is not a file; it would break `sum(m.size for m in archive)` on the first
  directory and give `None` a second meaning. A symlink's size is the length of the
  target as listed, not as stored (maintainer, 2026-12-29, after three review rounds
  found readers that could not count stored bytes): the stored length needs each reader
  to keep raw bytes, and UDF, XAR and LHA hold none to count. A `raw_link_target` field
  was considered and left until someone asks. A hard link lists 0 by the same rule
  (maintainer, 2026-12-29, decision card): its bytes are counted once, on its target.
- **The cost is right at the open** (maintainer, 2026-12-23). A cost that rises while the
  members are listed comes too late for a caller that listed because it was cheap.

## 7. Where the tests are

`test_data_model.py`, `test_naming.py`, `test_open_names.py`,
`test_duplicates_is_current.py`, `test_late_member_fields.py`,
`test_single_file_size_fill.py`, `test_windows_reparse.py`,
`test_extra_key_inventory.py`, `test_member_data_fields.py`,
`test_invariants_data_fields_property.py` and `test_corpus_sweep.py`.
