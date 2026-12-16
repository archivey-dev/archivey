# CAB: what the member order and the LZX decoder cost

Measurements taken while the CAB reader was written and swept (November 2026), moved
here from [`formats/cab.md`](../formats/cab.md) so the handbook page carries the rules
and the reasons, not the numbers. They are a record of those days, on one machine, with
CPython 3.11 and archivey's own Python LZX decoder. They explain why the member order
rules and the LZX tree tables are what they are.

## A table out of data order (2026-11-08)

Before the [Member order rules](../formats/cab.md#member-order-rules), a file table in
reverse data order made `stream_members()` and `extract_all` decode the folder from its
start for each member.

| Cabinet | Forward table | Reversed table | Reversed, sorted |
| --- | --- | --- | --- |
| 400 files of 32 KiB, one LZX folder | 0.1 s | 12.6 s | 0.1 s |
| 400 files of 32 KiB, one MSZIP folder | 0.05 s | 2.0 s | not measured |

## A name listed twice (2026-11-17)

Until 2026-11-17 the reader kept table order for a cabinet that lists a name twice. A
crafted table of 1200 MSZIP members of 32 KiB that repeats one name, reversed, 95 KB on
disk, streamed in 18.2 s. Sorted in the two groups that `formats/cab.md` §2.2
describes, the same cabinet streams in 0.16 s.

## Reading the whole table first

Reading the whole file table before the first member comes adds about 6 MiB to the peak
memory of listing a cabinet of 65 535 files, the most a table can hold.

## LZX decoder speed

- Ordinary LZX: about 5-10 MB/s of output.
- A stream of nothing but block headers, with the deepest pretrees the format allows:
  about 2 µs an input byte (0.5 MB/s) with the two-level tables, against 12 µs with one
  65 536-entry table per tree.
