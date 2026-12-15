# RPM packages: what a listed file costs

A measurement recorded on the RPM handbook page ([`formats/rpm.md`](../formats/rpm.md)
§4) until that page's spec was retired, moved here so the page carries the rules and
not the numbers. It was taken before 2026-12-10, on one machine.

While the walk lists a package, each file of the header costs about 400 bytes: about
100 MiB at the default `ListingLimits.max_members` of 262,144. A header listing more
files than `max_members` is refused before any per-file list is built, so this is the
most a listing can hold at the default limits.
