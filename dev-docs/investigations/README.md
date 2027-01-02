# Investigations

Finished evidence: what was measured, on what, and what it settled. A page here is a
record of its date. It is not rewritten when the code changes, so for what archivey does
today read the [handbook page](../formats/README.md) of the format or topic. Most pages
open with their status, and one that has been overtaken says so there.

Scripts that only backed a finished page are in the git history, not in the tree:
[What left the tree](../history/records.md) lists them.

Add a line here when you add a page.

## Containers: ZIP, 7z, RAR, CAB, deb, RPM

| Page | What it answers |
| --- | --- |
| [Alternative RAR decompressors](alternative-rar-decompressors.md) | Which programs besides `unrar` can supply RAR data; the measurements behind the `unar` option |
| [RAR corpus sweep](rar-corpus-sweep-diagnosis.md) | Why the RAR column of the test corpus ran nowhere |
| [CAB measurements](cab-measurements.md) | What the member order and archivey's own LZX decoder cost |
| [deb separation measurements](deb-separation-measurements.md) | What the symlink checks between a package's two tars cost, and why that work is capped |
| [RPM measurements](rpm-measurements.md) | What one listed file costs in memory |
| [ZIP member replacement](zip-member-replacement-2026-12.md) | How ZIP writers replace a member, and which copy of a duplicate name readers take |
| [Where listing time goes](listing-speed.md) | A profile of listing large archives of small members |
| [ZIP listing: shared attributes](zip-listing-sharing-2026-12.md) | What the December 2026 listing speedup bought, and how to measure it again |
| [ZipDiff's ambiguous ZIPs](2026-12-zipdiff.md) | What archivey and eight other readers read from the 5,927 ZIPs of the "My ZIP isn't your ZIP" paper |

## What real archives and writers do

| Page | What it answers |
| --- | --- |
| [Backup-drive scan](2026-10-backup-scan.md) | What went wrong when archivey read every archive on a real backup drive |
| [Writer timestamp slots](writer-timestamp-slots.md) | Which time ZIP, 7z and TAR writers store as "creation" |
| [Names that break their encoding](name-encoding-mismatch-writers.md) | Which writers store a name that is not valid in the encoding they declare |
| [Device-flag and directory data](device-flag-and-directory-data.md) | What to do with a device or a directory entry that carries data |
| [Two archive-inventory apps](archive-inventory-apps-2026-12.md) | Where two apps written against the public API got a plausible but wrong answer |

## Detection

| Page | What it answers |
| --- | --- |
| [Detection algorithm](archive-format-detection-algorithm.md) | How to weigh the evidence for each format, and when to stop looking |
| [Brotli probe: the question](brotli-content-probe-brief.md) and [the results](brotli-content-probe-results.md) | Why the Brotli probe accepted arbitrary data |
| [Brotli meta-block shapes](brotli-uncompressed-block-runs.md) | Why two shortcuts proposed for that probe are unsound |

## Codec libraries and accelerators

| Page | What it answers |
| --- | --- |
| [cramjam and unpackio](codec-libraries-cramjam-unpackio.md) | Whether either could replace archivey's codec or format backends |
| [Snappy packages and compress-utils](codec-libraries-snappy-compress-utils.md) | The same question for the Snappy packages and compress-utils |
| [Snappy framing](snappy-framing-backends.md) | cramjam against compress-utils under archivey's own Snappy framing |
| [LZO1X](lzo-compress-utils-vs-python-lzo.md) | compress-utils against python-lzo; why the first replaced the second |
| [The `lzfse` package](lzfse-package.md) | Why archivey does not use it for disk images |
| [libarchive as an accelerator](libarchive-accelerator.md) | Whether libarchive could speed up archivey's Python decoders; not pursued |
| [Re-decode probe strategies](redecode-probe-strategies.md) | The cheapest way to find the failing byte when a damaged file is decoded again |

## Crashes and isolation

| Page | What it answers |
| --- | --- |
| [Process isolation overhead](process-isolation-overhead.md) | What decoding in a child process costs |
| [rapidgzip worker deaths](rapidgzip-worker-deaths.md) | Why test workers died without a message, and the fix |
| [Linux heap-corruption soak](linux-heap-corruption-soak.md) | How CI works around the intermittent crash of the full suite, and how to reproduce it |

## Upstream reports

Defects in other projects' libraries, written up. The Status line of each page says
whether it was filed.

| Page | Library |
| --- | --- |
| [rapidgzip](rapidgzip-upstream-report.md) | Truncated gzip read as a clean end, and related aborts |
| [pybcj](pybcj-upstream-report.md) | Three defects in the branch-filter decoders |
| [py7zr](py7zr-upstream-report.md) | LZMA1 with the IA64 filter never returns |

## Reader behaviour and the API

| Page | What it answers |
| --- | --- |
| [`close()` while threads read](close-under-concurrency/README.md) | Whether `close()` should wait, refuse or return at once |
| [Parallel-safe reader](parallel-reader.md) | The early exploration; superseded by [`topics/concurrency.md`](../topics/concurrency.md) |
| [Parallel extraction](parallel-extraction-2026-12.md) | What decoding on several threads buys, and four shapes for it; nothing is built |
| [ADR 0014 background](adr-0014-investigation.md) | The trade-offs behind reporting integrity from reads, not from `close()` |
| [Capability declaration vs behaviour](capability-declaration-vs-behaviour.md) | Whether each reader does what its declared capabilities say |

## Designs kept for later

| Page | What it is |
| --- | --- |
| [Salvage design](salvage-design.md) | The design for reading damaged archives, with where each step went, and the [prototypes](salvage-prototypes/README.md) behind its numbers |
| [Archive writing](archive-writing-design.md) | An early design for writing archives, kept for its history. Writing was built to another one: [`topics/writing.md`](../topics/writing.md) |
