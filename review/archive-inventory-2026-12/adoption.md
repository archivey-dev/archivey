# Adoption

The clearest audience is someone moving or revalidating a collection and
keeping inventories as records. Comparing a ZIP backup to a TAR.GZ copy by
payload hash gives that user a result that archive listings cannot provide.
Preservation teams can transfer JSON into their own records without needing
the original input for the next comparison. Release engineers can find changes
to wheels and source distributions that happen to use the same layout. Most
wheels and source distributions have different layouts, so a raw cross-package
comparison should expose those differences instead of implying equivalence.

| Existing tool | Shared job | Where this app fits |
| --- | --- | --- |
| `7z l`, `7z t`, `bsdtar -tf`, `archivey list` and `archivey test` | List and test individual archives | Compare normalized logical views and save computed hashes |
| `diffoscope` | Diagnose distribution and nested archive differences | Use it when a developer needs detailed byte or semantic diffs. Use this CLI for a compact inventory and report for automation. |
| DROID and Siegfried | Identify and characterize formats for preservation | Inventory member payloads and show changes across a repackaging |
| `sha256sum` | Create inventories of ordinary files | Compute the same digest without writing each member out |

The standard library can do ZIP and TAR scans. It takes separate code to
handle method differences, member identity, link metadata and failures, and
has no 7z or RAR reader. The most useful demonstration is therefore a cross-
format check with independently generated input and a deliberate failure,
rather than a simple ZIP listing.

**Recommendation.** Keep it as an installable example for the first review
round. It is useful enough for a standalone release after the verification
API stabilizes and more users test the schema and incomplete-result semantics.
Keep the existing name until then. The work belongs outside Archivey's main
CLI because its versioned inventory, comparison rules, release cadence, and
output compatibility have their own owners. Audience prevalence and willingness
to adopt the JSON were not measured.

## Five-minute demonstration

1. Generate the demo inputs with `examples/make_fixtures.py`.
2. Scan `release.zip` into JSON and show one payload SHA-256 and its ZIP CRC.
3. Compare the saved inventory with `release.tar.gz --content-only`. Show exit
   0. Compare against `updated.zip` and show the edited file and possible move.
4. Pipe that ZIP into `scan -`, then scan `nested.zip --recursive` and follow
   one embedded inventory.
5. Run `gzip -dc release.tar.gz | head -c 512 > cut.tar` in the demo directory.
   The first member is empty and needs no payload block. Scan `cut.tar` and show
   its recovered SHA-256. Comparing the incomplete document with itself exits 2.

The [README introduction](../../examples/archive-inventory/README.md) is written
for a potential standalone release. No package was published.
