## MODIFIED Requirements

### Requirement: Multi-volume and multi-source input

`open_archive()` SHALL accept a multi-volume archive either way and present one
logical `ArchiveReader`:

- **Single path in a volume set** (e.g. `name.7z.001`, `name.exe.001`,
  `name.tar.gz.part01`, `name.part1.rar`, `name.part1.sfx`, `name.rar` + `name.r00`…,
  or an old-scheme SFX first volume `name.exe` / `name.sfx` + `name.r00`): discover
  siblings in natural order. When two files carry the same part number in different
  zero padding (`q.part2.rar` and `q.part02.rar`, `x.7z.002` and `x.7z.0002`,
  `x.tar.part2` and `x.tar.part02`), or in different case on a case-sensitive filesystem (`Q.PART2.RAR`),
  discovery SHALL take one of them, as unrar and 7-Zip do by keeping the spelling
  and padding of the name opened (widened once the number outgrows the padding):
  the name opened, then the one padded like that predicted name, then the predicted
  name as spelled, then one spelling the base as opened, then (RAR) a `.rar` over an
  `.exe` / `.sfx`, then the lowest name — never directory listing order
- **Stub-only SFX** (`name.exe` / `name.sfx` with no archive magic) beside
  exactly one of `name.exe.001`, `name.7z.001`, `name.zip.001`: open that
  first volume's set, including when `format=` is set. Two of those names
  SHALL raise `UnsupportedFeatureError`. A stub that itself contains archive
  magic SHALL open as that archive (no redirect). If `format=` names a
  different container than the sibling, raise `ArchiveyUsageError`.
- **Explicit ordered `source` sequence**: use that order as volumes

A part found by discovery (a sibling, or the set a stub leads to) that is a symbolic
link SHALL raise `OpenError` naming it: archivey does not follow a link it found on
its own. The path the caller named and its directory may be links, and a sequence
that names a link reads it. `ArchiveyConfig(discover_volumes=False)` SHALL turn
discovery off for `open_archive()` and `detect_format()` alike: a path is read as
the one file it names, a stub does not lead to its set, the RAR reader does not
look for volumes beside the path either, and a lone numbered part is not refused as
a set with parts missing. The link check runs once, at discovery; a part swapped for
a link afterwards is not caught.

#### Scenario: discovery matrix

| Case | Expected |
| --- | --- |
| `x.zip.001` beside `x.zip.002`, a symlink to another file | `OpenError` naming `x.zip.002`; the same two passed as a list read |
| A set in a directory reached through a symlink | Read as before |
| `tinyvol.part1.rar` with `discover_volumes=False` | `TruncatedError` (volume 2 is missing); the set passed as a list reads |
| A stub `vol.exe` beside `vol.zip.001` with `discover_volumes=False` | `FormatDetectionError` from `open_archive()` and `detect_format()` |
| A stub `vol.exe` beside `vol.zip.001`, a symlink | `OpenError` naming `vol.zip.001` |
| `l.zip.001`, a symlink the caller named, beside a regular `l.zip.002` | Read as before |
| `x.zip.001` with `discover_volumes=False`, `x.zip.002` beside it | Read alone as the start of the ZIP that was cut, not "part 2 missing" |
| `x.zip.002` with `discover_volumes=False` | Refused by its name as a ZIP split segment with nothing opened |
| `x.7z.001` with `discover_volumes=False`, `x.7z.002` beside it | Opened alone; the 7z reader refuses what it finds (`TruncatedError`), not "part 2 missing" |

Joining depends on the naming scheme. Numbered parts (`name.EXT.NNN`, three digits or
more, `EXT` one of `7z` / `zip` / `exe`) and split parts (`name.EXT.partN`, any
`EXT`, one digit or more, the marker ending the name: what `split
--numeric-suffixes=1 … name.EXT.part` and download sites write) are byte slices of
one file: they SHALL be concatenated, and the result SHALL be read as the file it
is, in any format, with `ArchiveInfo.is_multivolume = True`. A RAR file cut that way
is one RAR file, not RAR volumes. A split set SHALL be read under its base name
(`lean.tar.gz` for `lean.tar.gz.part01` …), so detection by extension and a
single-file member's name see the file that was cut; a numbered set keeps its first
part's name. A list of two or more sources that are not named parts of one
byte-slice set SHALL be read only as a multi-volume format (7z, RAR, ZIP), and any
other detected format SHALL raise `UnsupportedFeatureError`, since nothing says the
sources are one file. RAR parses self-describing volumes in order and stitches
boundary-spanning members. Incomplete/out-of-order sets SHALL raise
`UnsupportedFeatureError` or a truncated/corrupt error — never a partial result
presented as complete. A RAR set with volumes missing (first, middle or last) lists
the members the volumes present hold and then raises `TruncatedError`, the channel a
cut file uses (`format-rar`).

An explicitly passed sequence gets no discovery, so it SHALL be required to name the
parts of one archive, and a sequence mixing two sets SHALL raise
`ArchiveyUsageError` naming both. Part numbers alone cannot detect this —
`alpha.zip.001` and `beta.zip.002` are a valid `1, 2` — and the result would be
bytes belonging to neither archive. All four volume naming schemes SHALL be covered,
by three rules:

- parts carrying a number SHALL all be in the same scheme, the parts of one set being
  all named the same way;
- within that scheme their bases SHALL agree, compared case-insensitively against the
  base that scheme reads;
- a name carrying no part number but shaped like a first volume (`<base>.rar` /
  `.exe` / `.sfx`) SHALL be required to share its stem with the old-scheme parts
  present (any name ending in one non-digit and two digits, the shape discovery
  walks: `.r00` … `.r99`, `.s00` … and on),
  and SHALL be refused beside parts of another scheme — except that an `.exe` /
  `.sfx` beside a numbered set is the 7-Zip stub, whose name is not derived from
  theirs, and is allowed.

A `<base>.partN.rar` names both a `.partN` part and an old-scheme first volume based
on `<base>.partN`, so it SHALL be read as the latter when the sequence carries
old-scheme parts on that base, which is the reading discovery produces from those
names.

A sequence in which no name carries a part number SHALL NOT be subject to these rules,
nothing in it saying that any of the names is a volume.

The check is on names only: parts of one set in different directories remain valid, an
item whose name matches none of the above is passed through in the position given (and
suspends the completeness check for that sequence), an unrelated item whose extension
is one non-digit and two digits (`readme.p12`) SHALL count as an old-scheme part, the
name alone not separating it from `beta.s00`, and a sequence containing an open
stream is not checked, a stream having no name to compare. Completeness (numbered
`1..N` with no gaps, or `0..N-1` for a split set that has a part 0, as `split -d`
numbers it) applies to the numbered and split schemes only, RAR volumes being
self-describing. A split set numbered from 0 with its part 0 missing cannot be told by
name from a set numbered from 1, so it is joined and fails when read
(`CorruptionError`), not as truncated. Missing last parts cannot be told by name
either, since `1..k` is complete numbering for any `k`: the joined file ends early.
Where its format shows the cut (a stream or member cut short, a missing directory),
reading it SHALL raise `TruncatedError`. A format whose valid prefix is a whole file,
such as gzip cut between concatenated members, cannot show it, and reads short.
For a TAR, whose walk would otherwise warn of a missing end-of-archive marker, the
walk of a joined byte-slice set that ends with no marker SHALL raise `TruncatedError`
naming the last part; members listed before it stay readable.

With discovery on, a lone first part (`.001`, `.part1`, or `.part0` as `split -d`
numbers) SHALL be read as the start of the file that was cut (maintainer ruling,
2026-12-20): the members it holds are listed, and reading past its end raises as for
any archive cut there, such as `TruncatedError` from a TAR walk with no end-of-archive
marker (naming the part), a ZIP with no central directory or a cut gzip stream. A
format whose index is at the end (7z) fails at open. A file merely named like a first
part then reads with no error. A lone later part, with discovery on and no sibling
found, SHALL raise `TruncatedError` naming the missing parts before anything is read:
a numbered part unless `format=` names a format other than ZIP or 7z, a split part
unless `format=` names any format, which is then honoured and the one file read as
that format. With discovery off a part is read as the one file it is, under its own
name. A lone remote (`OpenFile`) part, never searched, is refused the same way even
when it is the first, with the advice to pass the parts as a list.

#### Scenario: volume input matrix

| Case | Expected |
| --- | --- |
| `open_archive("disc.7z.001")` with siblings present | One reader for the whole set |
| `open_archive("vol.zip.001")` (or `.tar.gz.part01`) with no siblings | Read as the start of the cut file: its whole members listed, then `TruncatedError` where it ends; a whole archive under the name reads with no error |
| `open_archive("vol.7z.003")` (or `.zip.002` / `.tar.gz.part05`) with no siblings | `TruncatedError` names the missing parts |
| `open_archive("lean.tar.gz.part05")` beside `.part01` … `.part14` | One `TAR_GZ` reader over the joined bytes, read as `lean.tar.gz`; same from a list of the parts, local or `OpenFile` |
| `open_archive("x.tar.gz.part1", format=TAR_GZ)` with no siblings | The one file read as `TAR_GZ` |
| `open_archive("x.rar.part1")` beside `x.rar.part2`, or `x.exe.001` + `.002` cut from a RAR SFX | One RAR archive, not a RAR volume set |
| `open_archive([BytesIO(...), BytesIO(...)])` holding a cut `.tar.gz` | `UnsupportedFeatureError`: unnamed sources are not known to be one file |
| `open_archive("q.part1.rar")` (or `x.7z.001`) beside its set and a stray `q.part02.rar` (`x.7z.0002`) | The set `q.part1`, `q.part2`, `q.part3`; the stray is not read |
| `open_archive("archive.exe")` with `archive.r00` siblings | One logical RAR archive; `.exe` / `.sfx` is volume 1 |
| `open_archive("vol.exe")` with a stub-only exe and `vol.exe.001` / `vol.7z.001` / `vol.zip.001` | One reader for that set |
| `open_archive("vol.exe", format=ZIP)` with a stub-only exe and a zip first volume | One reader for that set |
| `open_archive("vol.exe", format=SEVEN_Z)` beside a zip first volume | `ArchiveyUsageError` |
| `open_archive("vol.exe", format=ZIP)` with embedded ZIP SFX and a sibling volume | Opens the stub; no redirect |
| `open_archive("vol.exe")` with two of those first-volume names | `UnsupportedFeatureError` |
| `open_archive([vol1, vol2, vol3])` in order | One archive in that order |
| `open_archive([alpha.zip.001, beta.zip.002])` | `ArchiveyUsageError` naming both bases |
| `open_archive([alpha.part1.rar, beta.part2.rar])`, or `[alpha.rar, beta.r00]`, or `[alpha.tar.part1, beta.tar.part2]` | `ArchiveyUsageError` naming both bases |
| `open_archive([x.zip.001, x.zip.part2])` | `ArchiveyUsageError`: two schemes |
| `open_archive([alpha.rar, alpha.r00, …, alpha.r99, beta.s00])` | `ArchiveyUsageError` naming both bases; the old scheme is checked past `.r99` |
| `open_archive([alpha.rar, alpha.r00, readme.p12])`, or `[alpha.zip.001, alpha.zip.002, notes.e01]` | `ArchiveyUsageError`: the stray has the old-scheme part shape |
| `open_archive([alpha.rar, alpha.r00, readme.bak])` | Joins in that order; `readme.bak` matches no scheme and is passed through |
| `open_archive([movie.part1.rar, movie.part2.rar, readme.rar])`, or `[alpha.zip.001, beta.part1.rar]` | `ArchiveyUsageError`: two sets |
| `open_archive([stub.exe, vol.7z.001, vol.7z.002])` | One archive in that order; the stub is not a second set |
| `open_archive([Show.part1.rar, Show.part1.r00, Show.part1.r01])` | One archive in that order; volume 1 of the old-scheme set |
| `open_archive([Show.part1.rar, Show.part2.rar, Show.part1.r00])` | `ArchiveyUsageError`: two sets |
| `open_archive([alpha.rar, beta.rar])` | One stream over both; no part number, so no set to check |
| `open_archive([a/alpha.zip.001, b/alpha.zip.002])` across directories | One archive in that order |
| Missing volume | Raise at open or first dependent read; no partial member list presented as complete |
| RAR set missing a volume (first, middle or last) | Members in the volumes present listed, from any of them, then `TruncatedError`; a member with data in a missing volume raises `TruncatedError` when read |
