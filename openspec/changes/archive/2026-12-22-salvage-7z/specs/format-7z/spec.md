# format-7z — salvage step 5 delta

The rules that find a header or a stream, and their measurements, are in
`dev-docs/formats/7z.md` §2.1 and §2.6.

## ADDED Requirements

### Requirement: Open a 7z whose start header is zero, as 7-Zip does

When bytes 8 to 31 of the start header are all zero, as an interrupted 7-Zip write
leaves them, the reader SHALL look for the end header where 7-Zip does (in the source's
last 512 bytes, running to its end), in the default mode, and open the archive from it.
It SHALL emit `ARCHIVE_STRUCTURE_INCONSISTENT` once at open, with
`structure="start_header"` and the offset of the end header used; the pass SHALL raise
nothing. When no end header is found there, and for any other start header that fails its
CRC, the open SHALL raise `CorruptionError` with salvage off.

#### Scenario: zeroed start header

| Case | Expected |
| --- | --- |
| 7-Zip archive with bytes 8–31 zeroed | Every member lists and reads; one `ARCHIVE_STRUCTURE_INCONSISTENT` |
| The same, a plain end header that starts before the last 512 bytes | `CorruptionError`, as 7-Zip refuses it |
| The same, one byte appended | `CorruptionError` |
| Zeroed, under `DiagnosticPolicy.STRICT` | `DiagnosticRaisedError` at open |
| Only the start header's CRC field damaged, salvage off | `CorruptionError`, as 7-Zip |

### Requirement: Salvage mode reads a 7z the default refuses at open

In salvage mode, when the default open fails on damage, the reader SHALL look for an end
header it can use: one that a repair of the start header leads to, one that fails its CRC
and still parses, one found in the source's tail, or the packed copy 7-Zip writes in
front of it. Every member of an end header it uses SHALL be listed by name, with
`MEMBER_FOUND_BY_SCAN` (`method="header_repair"` when the start header led to it, else
`"header_search"`; `offset` that of the end header; `confirmed=True` and nothing
`unchecked` when a CRC-32 or the archive's own layout confirms it, else
`unchecked=("position",)`), and be read and checked as in any 7z.

With no usable end header, each packed stream found that starts with an LZMA2 dictionary
reset, and an LZMA1 stream where the first one must be, SHALL be one member
`__salvaged__/7z-stream-NNNN.bin`, numbered from `0001` in archive order, with
`MEMBER_NAME_UNKNOWN` (`method="content"`; `unchecked` holds `"name"`, `"filters"` and,
when `size` is `None`, `"size"`). It SHALL have no times or attributes, and be
`UNLOCKED`. A cut stream SHALL be listed with `size=None`; its read SHALL deliver every
byte that decodes, then raise `TruncatedError`.

The pass SHALL end in the error the default raises at open, whose message SHALL say what
salvage did.

#### Scenario: 7z salvage

| Case, salvage on | Expected |
| --- | --- |
| One byte of the start header damaged | Every member, `confirmed=True`; `CorruptionError` at the end |
| The end header's 36 bytes cut or damaged, its packed copy intact | Every member by name; no content member |
| Non-solid LZMA2, cut at 50 % | One content member per file before the cut, byte-exact, the last with `size=None`; `TruncatedError` at the end |
| Solid LZMA2, cut at 50 % | One content member that holds the files before the cut, in order |
| AES-encrypted folders, cut | No member; one `ARCHIVE_REGION_SKIPPED` |
| Two start-header fields damaged, `max_search_bytes=0` | No member; the error names the limit |

### Requirement: Salvage mode reads a 7z whose start is lost

When the format came from `format=` or the source's name and no signature is found, the
reader in salvage mode SHALL use a start header that still passes its CRC, or else look
for an end header in the source's tail, and SHALL correct every stored offset by the
place that end header itself gives. The files of a folder with a packed stream that
starts in the lost bytes SHALL NOT be listed, and the error SHALL say how many there are.
With no usable end header, the LZMA2 streams found from offset 0 on SHALL be content
members. When nothing is found, the open SHALL raise.

#### Scenario: 7z lost start

| Case, salvage on | Expected |
| --- | --- |
| Non-solid 7z, first 4 KiB deleted, named `.7z` | The files of the folders after the lost bytes, by name; `ARCHIVE_REGION_SKIPPED` from 0 |
| The same named `.bin`, no `format=` | `FormatDetectionError` |
| Solid 7z, first 4 KiB deleted | No file with data; the error counts those left out |
| First 32 bytes zeroed | Every member |
| The end header lost too | One content member per stream that starts after the lost bytes |
| A text file named `.7z` | `CorruptionError` at open |
