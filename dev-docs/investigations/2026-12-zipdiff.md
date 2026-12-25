# Archivey on the ZipDiff ZIPs

"My ZIP isn't your ZIP: Identifying and Exploiting Semantic Gaps Between ZIP Parsers"
(Yufan You, Jianjun Chen, Qi Wang and Haixin Duan, [USENIX Security
2025](https://www.usenix.org/conference/usenixsecurity25/presentation/you)) fuzzed 50
ZIP readers against each other. It sorts the ways they disagree into 14 types. An
attacker uses such a file to show a scanner one content and the victim another. The
paper's tool, [ZipDiff](https://github.com/ouuan/ZipDiff) (Apache-2.0), writes 5,927
ZIPs that show the types.

This page is the first run of archivey on those ZIPs, before any change made because of
them: archivey at `1ce9e5c` (main, 2026-12-24), ZipDiff at `7c427ed`. The current
results are the pins of `tests/test_zipdiff_corpus.py`, whose docstring says how to run
it.

## Results

- No ZIP made archivey write outside the destination, and none made it raise anything
  but its own errors.
- Where a read from a file and a read from a pipe both succeed, they give the same
  files, in all 5,927 ZIPs. One of the two may refuse a ZIP that the other reads.
- The strictest settings still read some ZIPs without a report although another tool
  reads other files from them: 180 from a file (types A2 to A4, B2, C1, C2, C4, C5) and
  309 from a pipe (A2 to A4, B2, C1). [Below](#read-without-a-report) says which shapes
  they are.

The counts, per type. "Read" is every member written with no error. "Trusted" is
`ExtractionPolicy.TRUSTED` with `overwrite=REPLACE`, the closest to a plain unzip.
"Defaults" is `extract_all()` given nothing. "Safest" is the defaults with
`DiagnosticPolicy.STRICT`. "Silent" counts the ZIPs that Safest reads and at least one
other tool also reads, with other files.

| Type | ZIPs | Trusted reads | Defaults read | Safest reads | Safest silent | Pipe, Safest reads | Pipe, Safest silent |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A1 compression method | 2 | 0 | 0 | 0 | 0 | 0 | 0 |
| A2 file size | 4,609 | 1,729 | 1,729 | 1,729 | 88 | 561 | 256 |
| A3 file name | 7 | 7 | 7 | 6 | 5 | 6 | 5 |
| A4 fake directory | 9 | 9 | 9 | 5 | 1 | 5 | 1 |
| A5 fake encryption | 3 | 0 | 0 | 0 | 0 | 0 | 0 |
| B1 duplicate files | 1 | 1 | 1 | 1 | 0 | 1 | 0 |
| B2 invalid characters | 1,182 | 1,151 | 900 | 899 | 46 | 899 | 46 |
| B3 path canonicalization | 20 | 16 | 10 | 2 | 0 | 2 | 0 |
| B4 case | 1 | 1 | 0 | 0 | 0 | 0 | 0 |
| C1 streaming | 7 | 4 | 4 | 4 | 3 | 1 | 1 |
| C2 end record | 3 | 3 | 3 | 2 | 2 | 0 | 0 |
| C3 entry count | 8 | 8 | 8 | 2 | 0 | 2 | 0 |
| C4 directory offset | 1 | 1 | 1 | 1 | 1 | 0 | 0 |
| C5 ZIP64 | 74 | 53 | 53 | 39 | 34 | 5 | 0 |

## Other tools

The same count for the tools here: ZIPs a tool reads with no error while another tool
reads other files from them. Archivey is not one of the tools the others are compared
with. These numbers describe this corpus, in which A2 has 78% of the ZIPs, and say
nothing about ordinary archives. The number of types is the better comparison.

| Reader | Silent ZIPs | of 14 types |
| --- | --- | --- |
| libzip 1.7.3 (PHP `ZipArchive`, consistency checks off) | 2,402 | 11 |
| Python 3.11 `zipfile` | 2,396 | 9 |
| Info-ZIP `unzip` 6.00 (Debian) | 1,958 | 10 |
| Java 21 `ZipFile` | 1,756 | 10 |
| libarchive `bsdtar` 3.7.2 | 1,598 | 9 |
| Java 21 `ZipInputStream` | 612 | 11 |
| Go 1.27 `archive/zip` | 478 | 9 |
| archivey, Trusted | 446 | 10 |
| 7-Zip 26.05 | 384 | 8 |
| archivey, Trusted, from a pipe | 613 | 10 |
| archivey, Defaults | 192 | 10 |
| archivey, Safest | 180 | 8 |
| archivey, Safest, from a pipe | 309 | 5 |

How it was counted: a tool reads a ZIP when it exits with 0 (`unzip` also with 1, its
warnings). As in the paper, directories are ignored and names that differ only in a
special character are equal. The Java and Go rows use a small program that reads every
entry. A diagnostic does not count as an error, so Trusted and Defaults include ZIPs
that archivey warned about.

## Read without a report

The shapes that Safest read silently in that first run, and what became of each.

| Shape | ZIPs | What archivey reads | What others read | Status |
| --- | --- | --- | --- | --- |
| The local header gives other sizes than the directory, or zeros, with no data descriptor (A2) | 88 from a file | The directory's sizes. Where the directory says 0 bytes and the local header 8, that is an empty file | `unzip` or Java's stream reader goes by the local header | Fixed by #2364: reported, as another name or method already was. A pipe refuses these |
| The data descriptor and the directory both say 0 bytes stored, and the member holds data (A2) | 256 from a pipe | The data | `zipfile` and libzip: an empty file | Fixed by #2364: a pipe refuses these, as a file read does |
| A Unicode Path extra field that a reader may skip or take: another version, a second one, a different one in the local header, or one beside a UTF-8 flag (A3-2, 3, 5, 6, 7) | 5 | The first field of the directory, if it is version 1 and matches the name, and no UTF-8 flag is set. 7-Zip agrees, except that it takes version 0 | Each tool has its own rule. Python, Java and Go read no such field | Fixed by #2364: reported. Real writers store the field for a name that is not ASCII, and here it replaces one ASCII name with another |
| A directory attribute from a macOS creator (A4-9) | 1 | A file | Only Go: a directory | Agrees with the seven others |
| Control characters (B2) | 46 | The name as stored | `unzip` drops the character | Names only |
| A local member the directory leaves out, or one inside another's data (C1-1, C1-4, C5-15, 16, 47, 48, 65) | 7 from a file | The directory's members | Java's stream reader: the local members. For C1-4, 7-Zip and libzip too | By design: a file read does not search for unlisted members. A pipe reports them, and so does salvage mode (#2208) |
| Data that looks like the end of the archive, inside a member (C1-2) | 1 | All three members, as every other tool | Java's stream reader stops early | Archivey is right |
| Several end records, each in the comment of another (C2-2, C2-3) | 2 from a file | The last | 7-Zip: the first. libzip: the most consistent one | Fixed by #2278 |
| Bytes in front of the directory, so that its stored offset and its position point at two directories (C4, C5-74) | 2 from a file | The one next to the end record, as `unzip` and Python do | Go and libzip: the one at the offset (C4). libarchive: a third content (C5-74) | Fixed by #2364: reported, with one small read at the stored offset |
| ZIP64 records that contradict an end record that does not defer to them (C5-1 to 14, 33 to 46) | 28 from a file | The ZIP64 records, as Python, libzip and libarchive do | `unzip`, 7-Zip and Go: the end record, for some of them. Java's stream reader: the local members | Fixed by #2364: reported. A real writer stores the same values, or marks the field as deferred |

With #2278 and #2364, Safest reads 55 ZIPs silently from a file (B2, C1, C5 and A4-9) and
48 from a pipe (B2, C1-2 and A4-9). A default read reports the fixed shapes and still
writes the files, except that a pipe now refuses the 256 with a wrong stored size.

None of the gaps let a file out of the destination or past a limit. They mattered to a
caller who checks a ZIP with archivey and then hands it to another tool.

A scan of 442 ZIP, JAR and wheel files on the build machine (145,100 members) found no
local size that contradicts the directory, no ASCII name replaced by a Unicode Path
field, and no contradicting ZIP64 record. Two files had a second directory at the stored
offset: Go's own test files for that shape.

## With the open pull requests

The same run on three ZIP branches that were open at the time:

- #2230 (nine read bugs, `89f2d63`): no change on these ZIPs.
- #2253 (salvage, on top of #2208, `6b23def`): the default reads do not change. Salvage
  mode lists the hidden members in C1, C2, C3, C4 and C5, and the second name in A3-1.
  It loses none of the members a default read gives.
- #2278 (end records, `c70d6c9`): Safest refuses all three C2 ZIPs, from a file and from
  a pipe. Nothing else changes in the default reads.
