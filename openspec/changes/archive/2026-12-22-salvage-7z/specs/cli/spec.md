# cli — salvage step 5 delta

## MODIFIED Requirements

### Requirement: --salvage reads in salvage mode

`--salvage`, before or after the verb, SHALL open the archive of `list`, `test`,
`extract`, `info` and `cat` with `ArchiveyConfig(salvage=SalvageLimits())`.
`extract --salvage` SHALL extract with `on_problem="keep_partial"` (with
`--stop-on-error` it still stops). `list` SHALL mark each member salvage found
(`MEMBER_FOUND_BY_SCAN`, `MEMBER_NAME_UNKNOWN` or `MEMBER_HIDDEN`): the line ends in
`(found by salvage)`, and `list --details` adds a `found: by salvage (<method>)` line.
For `MEMBER_NAME_UNKNOWN` both add `, name unknown`.
The exit code SHALL be the one the damage gives without `--salvage`. `--salvage` on
stdin (`-`) or on a path that can be read only once (a pipe) SHALL fail with a usage
error that says to save the input to a file first. A reserved verb SHALL refuse as
reserved.

#### Scenario: salvage flag

| Case | Expected |
| --- | --- |
| `archivey list damaged.tar --salvage` | Members past the damage, marked; damage exit code |
| `archivey extract damaged.tar --salvage` | Found members written; a member whose read failed kept partial |
| `archivey list cut.7z --salvage` | `__salvaged__/7z-stream-0001.bin` and so on, marked `(found by salvage, name unknown)`; damage exit code |
| `archivey list intact.tar --salvage` | Same output and exit code as without the flag |
| `cat x.tar \| archivey list /dev/stdin --salvage` | Usage error |
| `archivey cat - --salvage` | Usage error |
