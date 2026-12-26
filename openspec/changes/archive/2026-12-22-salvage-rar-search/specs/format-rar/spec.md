# format-rar — salvage step 4 delta

The finders, where each search starts, the confirming checks and the measurements are in
`dev-docs/formats/rar.md` §2.7.

## ADDED Requirements

### Requirement: The RAR5 walk refuses a header-size field longer than 3 bytes

The RAR5 walk SHALL refuse a header whose size vint is longer than 3 bytes with
`CorruptionError`: the RAR5 technical note allows no more.

#### Scenario: header-size vint width

| Case | Expected |
| --- | --- |
| A FILE header whose size vint is 3 bytes (non-minimal) | Listed |
| The same with 4 or 10 bytes | `CorruptionError` |

### Requirement: Salvage mode searches past RAR header damage

In salvage mode, where the default walk stops on damage, the reader SHALL search the
volume for the next header that passes the format's own check (RAR5: its CRC-32; RAR
1.5-4: its CRC16), list each member it finds after the default's, and go on. A RAR 1.5-4
header SHALL be `confirmed` when what follows its data confirms it; an unconfirmed one
SHALL be listed with `confirmed=False`, and the search SHALL go on inside its data. A
copy in a quick-open record SHALL NOT be listed. The search's work SHALL be bounded by
the bytes searched, not by what they declare, and found members SHALL count against
`ListingLimits`.

When the start is lost (`archive-reading`), or the main header is damaged, the first
confirmed header SHALL decide the version, and the found members' own flags whether the
archive is solid. When a volume ends in damage, every later volume SHALL still be read:
its members carry `method="next_volume"`, `confirmed=True` and nothing `unchecked`. A
member SHALL be joined to its part in the volume before only when nothing between them is
lost.

The pass SHALL end in the error the default ends in, naming the same first damage. With
encrypted headers (`-hp`) nothing SHALL be searched, and `SALVAGE_UNAVAILABLE` SHALL be
recorded once.

#### Scenario: RAR salvage

| Case, salvage on | Expected |
| --- | --- |
| RAR5, 4 KiB zeroed at 50 % | The members before it, unchanged; every member whose header follows it, `confirmed=True`; one `ARCHIVE_REGION_SKIPPED`; `CorruptionError` at the end |
| RAR 1.5-4, a found header whose next header fails | Listed with `confirmed=False` |
| First 4 KiB deleted, `.rar` name | The members whose headers follow; `ARCHIVE_REGION_SKIPPED` from 0 |
| Five volumes, 1 KiB zeroed inside `part3` | `part3`'s members after the damage, found; `part4` and `part5` with `method="next_volume"` |
| `-hp`, a header damaged | As with salvage off; one `SALVAGE_UNAVAILABLE` |
| Intact | As with salvage off |

### Requirement: Salvage mode reads a found RAR member only where its bytes are known

A found member whose solid stream crosses lost bytes SHALL raise `CorruptionError` that
names the lost range, before any program runs, unless it is stored: a stored member SHALL
be read and checked by its CRC. Any other found member SHALL be read from a synthetic
archive, never by a pass over the original; under `rar_decompressor="unar"`, one that
needs a program SHALL raise `UnsupportedFeatureError` naming `unrar`. Its `verifiable`
SHALL be what the same member has without damage.

#### Scenario: reading found members

| Case | Expected |
| --- | --- |
| Solid (`-s`), compressed, 4 KiB zeroed | Members before the damage read; every found member raises `CorruptionError` naming the skipped region |
| Solid groups (`-s10`), 4 KiB zeroed | A found member whose group starts after the damage reads its own bytes |
| Solid and stored, 4 KiB zeroed | Every found member reads, checked by its CRC |
