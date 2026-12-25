# diagnostics — salvage steps 4 and 5 delta

## MODIFIED Requirements

### Requirement: Salvage diagnostics

Salvage mode SHALL report with these codes, none of them in `ARCHIVE_INTEGRITY_CODES`,
so that `DiagnosticPolicy.STRICT` does not stop a salvage listing:

| Code | Context | Emitted | Default delivery |
| --- | --- | --- | --- |
| `MEMBER_FOUND_BY_SCAN` | `SalvageScanContext`: `kind="salvage_scan"`, `archive_name`, `member_name`, `member_id`, `format`, `method` (`"header_search"`; `"header_repair"`: a 7z end header the damaged start header still led to; `"next_volume"`: read by the normal walk of a later RAR volume that only salvage goes on to; `"held_link"`: a CPIO hard link held before the damage), `offset` (of the member's header in its layer; for 7z, of the end header), `volume_index` (0-based position in the set, `None` for a single file), `confirmed` (bool), `unchecked` (tuple of field names; holds `"position"` except for `"next_volume"` and a confirmed 7z end header) | once per found member, at listing | warning |
| `MEMBER_NAME_UNKNOWN` | `SalvageScanContext` with `method="content"`, `offset` where the content starts, `unchecked` holding `"name"` | once per member listed from content no header names, under a name archivey made up, at listing, in place of `MEMBER_FOUND_BY_SCAN` | warning |
| `MEMBER_HIDDEN` | `SalvageScanContext` with `method="unlisted_header"` | once per member that the index of an archive the default reads whole leaves out, at listing, in place of `MEMBER_FOUND_BY_SCAN` | warning |
| `ARCHIVE_REGION_SKIPPED` | `RegionSkippedContext`: `kind="region_skipped"`, `archive_name`, `format`, `layer` (`"archive"` or a codec name), `volume_index`, `offset` (in its layer, and in its volume), `length` (`None` when unknown), `reason` ∈ `{"no_header","search_limit","report_limit"}` | once per range the search stepped over, at listing | warning |
| `SALVAGE_UNAVAILABLE` | `SalvageUnavailableContext`: `kind="salvage_unavailable"`, `archive_name`, `format`, `reason` ∈ `{"no_salvage_search","forward_only_reader"}` | once at open, salvage on, on a format without salvage support or a RAR archive with encrypted headers (`"no_salvage_search"`) or on a forward-only nested reader its search cannot run on (`"forward_only_reader"`) | info |

`DiagnosticCodeStr` SHALL list the codes. None SHALL be emitted with
salvage off.

#### Scenario: salvage diagnostics

| Case | Expected |
| --- | --- |
| Damaged TAR, salvage on, `STRICT` | Listing completes with the found members; the pass ends in the damage error |
| Found member whose next header passes | `MEMBER_FOUND_BY_SCAN` with `confirmed=True` |
| Found member whose next header fails | `confirmed=False`; the search continues inside its data |
| Intact ZIP with an entry deleted from its directory alone, salvage on | `MEMBER_HIDDEN` for it; no `MEMBER_FOUND_BY_SCAN` |
| Cut 7z, salvage on | Each content member carries `MEMBER_NAME_UNKNOWN` and not `MEMBER_FOUND_BY_SCAN` |
| Member of volume 4, walked after a damaged volume 3 | `method="next_volume"`, `volume_index=3`, `unchecked=()` |
| Any reader, salvage off | None of the codes |
