# diagnostics — salvage stream segments delta

This delta modifies the requirement as the `salvage-mode`, `salvage-rar-search` and
`salvage-7z` changes leave it. It keeps every field and value they added, and only adds.

## MODIFIED Requirements

### Requirement: Salvage diagnostics

Salvage mode SHALL report with four codes, none of them in `ARCHIVE_INTEGRITY_CODES`,
so that `DiagnosticPolicy.STRICT` does not stop a salvage listing:

| Code | Context | Emitted | Default delivery |
| --- | --- | --- | --- |
| `MEMBER_FOUND_BY_SCAN` | `SalvageScanContext`: `kind="salvage_scan"`, `archive_name`, `member_name`, `member_id`, `format`, `method` ∈ `{"header_search","held_link","header_repair","next_volume","stream_segment"}` (`"stream_segment"`: a member the walk reached after a stream gap without a search), `offset` (of the member's header in its layer; from the segment's first byte when `decoded_offset_known` is false; for 7z, of the end header used), `volume_index` (0-based position in a multi-volume set; `None` for a single file), `segment` (int or `None`: the stream segment, counting the stream's start as 1; `None` on a layer without segments), `decoded_offset_known` (bool), `confirmed` (bool), `unchecked` (tuple of field names) | once per found member, at listing | warning |
| `MEMBER_NAME_UNKNOWN` | `SalvageScanContext` as above, `method="content"`, `offset` (where the content starts in its layer), `segment`, `decoded_offset_known`, `unchecked` always holding `"name"` | once per member listed from content without a header (a 7z packed stream, a later segment of a single-file stream), under a name archivey made, at listing | warning |
| `ARCHIVE_REGION_SKIPPED` | `RegionSkippedContext`: `kind="region_skipped"`, `archive_name`, `format`, `layer` (`"archive"` or the name of the codec whose decoded bytes `offset` counts in), `volume_index`, `segment`, `decoded_offset_known`, `offset`, `length` (`None` when unknown), `reason` ∈ `{"no_header","undecodable","search_limit","report_limit"}` (`"undecodable"`: compressed bytes from a unit that failed to the next unit that passed, in the layer of the codec's input; `"search_limit"`: `max_search_bytes` ran out, or a segment search's failed trial decodes reached their work bound, which the message names) | once per range a search stepped over or a codec could not decode, at listing | warning |
| `SALVAGE_UNAVAILABLE` | `SalvageUnavailableContext`: `kind="salvage_unavailable"`, `archive_name`, `format`, `reason` ∈ `{"no_salvage_search","forward_only_reader"}` | once at open, `salvage=True` on a format without salvage support, on a reader that reads forward only, or on a RAR archive whose headers are encrypted | info |

A member SHALL carry one of `MEMBER_FOUND_BY_SCAN` and `MEMBER_NAME_UNKNOWN`, never
both. `unchecked` SHALL hold `"position"` for a member whose header only its own parse
checked and for a segment member whose offset is unknown, and SHALL be empty for a 7z
member listed from an end header that a CRC-32 confirmed, a `"next_volume"` member and a
`"stream_segment"` member at a known offset (or at a hinted one once its header is
confirmed); a `"stream_segment"` member at a hinted offset not confirmed SHALL hold
`"position"`, with `decoded_offset_known=False`. The code–method table SHALL map
`MEMBER_FOUND_BY_SCAN` to its five methods and `MEMBER_NAME_UNKNOWN` to `"content"`.
`DiagnosticCodeStr` SHALL list the four codes. None SHALL be emitted when
`salvage=False`.

#### Scenario: salvage diagnostics

| Case | Expected |
| --- | --- |
| Damaged TAR, `salvage=True`, `STRICT` | Listing completes with the found members; the pass ends in the damage error |
| Found member whose next header passes | `MEMBER_FOUND_BY_SCAN` with `confirmed=True` |
| Found member whose next header fails | `confirmed=False`; the search continues inside its data |
| Cut 7z, `salvage=True` | Each content member carries `MEMBER_NAME_UNKNOWN`, `method="content"`, `segment=None` |
| RAR5 member found in volume 3 of a set | `method="header_search"`, `volume_index=2`, `segment=None` |
| `.tar.bz2`, one damaged block | One region record with `layer="archive"`, `reason="undecodable"`; members after it with `segment=2`, `decoded_offset_known=False` |
| `.tar.xz`, index intact, damage inside a member's data | The next member reached with `method="stream_segment"`, `unchecked=()`, `decoded_offset_known=True` |
| `data.bz2`, one damaged block | `data.segment-0002` with `MEMBER_NAME_UNKNOWN` only, `method="content"`, `segment=2` |
| Any reader, `salvage=False` | None of the four codes |
