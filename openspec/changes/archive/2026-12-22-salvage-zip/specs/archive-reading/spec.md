## MODIFIED Requirements

### Requirement: Salvage mode is opt-in, add-only and needs a seekable source

`ArchiveyConfig` SHALL take `salvage: SalvageLimits | None = None`; a `SalvageLimits`
turns salvage mode on under its caps, and `None` leaves it off, where nothing SHALL
change. `open_archive()` SHALL have no `salvage` keyword, and `open_stream()` SHALL not
read the field. A reader opened with `parent=` and no `config=` SHALL salvage as its
parent's config says.

`open_archive(streaming=True)` or `pipe=True` with a config that turns salvage on, the
caller's own or, with no `config=`, the one inherited from `parent=`, SHALL raise
`ArchiveyUsageError` before the source is read; the message SHALL say that salvage needs
a seekable file. On a random-access reader, `members()`, `stream_members()`,
`extract_all()` and `verify_all()` SHALL all see the salvage listing.

In salvage mode the reader SHALL list every member the default lists, in the same
order, with the same fields, data and diagnostics (`is_current` excepted, which an added
copy of the same name MAY change), and MAY list more members after
damage that the default cannot cross. Each added member SHALL carry
`MEMBER_FOUND_BY_SCAN` (or another salvage code a format defines, such as
`MEMBER_NAME_UNKNOWN`). Added members SHALL be listed
in archive order, between the default's members where their bytes are. The pass SHALL
still end in the error that ends the default pass. In an archive the default reads
without error, a format whose archives have an index (ZIP) MAY add the members the index
leaves out, each with `MEMBER_HIDDEN` in place of `MEMBER_FOUND_BY_SCAN`; the pass SHALL
raise nothing for them, and the archive SHALL otherwise read the same in salvage mode.

A nested reader archivey opens itself SHALL inherit its parent's `salvage`; a format
whose search cannot run on such a forward-only reader SHALL record `SALVAGE_UNAVAILABLE`
there, with `reason="forward_only_reader"`, and read as the default. A format without
salvage support SHALL read as the default and record `SALVAGE_UNAVAILABLE` once at open,
with `reason="no_salvage_search"`.

#### Scenario: the switch

| Case | Expected |
| --- | --- |
| `open_archive(path, streaming=True, config=ArchiveyConfig(salvage=SalvageLimits()))` | `ArchiveyUsageError`, source not read |
| `open_archive(stream, streaming=True, parent=salvaging_reader)` | `ArchiveyUsageError`, source not read |
| Intact TAR, salvage on | Same members, bytes and diagnostics as with salvage off |
| Damaged TAR, salvage on, `members()` | The default's members first, unchanged, then the found ones, each with `MEMBER_FOUND_BY_SCAN`; then the default's error |
| ZIP with a member its directory leaves out, salvage on | The default's members and that one, with `MEMBER_HIDDEN`; nothing raised |
| RPM, salvage on | One `SALVAGE_UNAVAILABLE`; listing as the default |
