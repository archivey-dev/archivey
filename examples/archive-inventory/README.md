# Archive Inventory

See what is inside an archive and what changed between two copies without extracting
their files. Archive Inventory reads ZIP, TAR, 7z, RAR and other formats through
[Archivey](https://archivey-dev.github.io/archivey/). Use SHA-256 to compare a backup
before and after repackaging, keep a JSON inventory for later, or find which files
changed between two software releases. If a scan recovers only part of an archive,
the inventory shows what it found and which conclusions remain uncertain.

## Install and try it

From this directory, with Python 3.11 or later:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install .
python examples/make_fixtures.py /tmp/archive-demo

archive-inventory scan /tmp/archive-demo/release.zip
archive-inventory scan /tmp/archive-demo/release.zip --output /tmp/release.json
archive-inventory compare /tmp/release.json /tmp/archive-demo/release.tar.gz --content-only
archive-inventory compare /tmp/release.json /tmp/archive-demo/updated.zip --json
cat /tmp/archive-demo/release.zip | archive-inventory scan - --json
archive-inventory scan /tmp/archive-demo/nested.zip --recursive --max-depth 2
```

The first comparison reports identical contents. The second reports one changed
file and a possible move from `assets/logo.dat` to `docs/logo.dat`. Comparison reads
each side as an archive, except for paths ending in `.json`. Override inference
with `--left-kind` or `--right-kind`, including an inventory on stdin. A saved JSON
inventory can be compared after the original archive is gone.

The app is pinned to Archivey 0.6.0 while it uses verification levels that Archivey
marks experimental. Some formats and methods require extra packages or external
programs. The output identifies missing components when Archivey supplies them.
For example, compressed RAR members may require RARLAB `unrar`. Encrypted members
that need a password are reported as unreadable. The CLI does not prompt.

## How scans and comparisons work

- JSON keeps every occurrence the reader yielded, plus rows discovered in its
  final listing. Use `scan --current` for the terminal view of current members
  and uncertain candidates. In JSON, `current: true` selects the current view.
  Archivey chooses the winner for duplicate names. A ZIP central directory can
  choose a winner that occurred earlier in the physical stream.
- Comparison uses Archivey's normalized names and ignores order. A directory's
  terminal slash is ignored for matching. Names stay case-sensitive and the app
  uses the names Archivey supplies without further Unicode normalization. With
  `--content-only`, an explicit directory is equivalent to an implicit parent of
  another entry. Explicit empty
  directories remain distinct from absence. An empty file has the SHA-256 of
  zero bytes.
- File content equality uses a SHA-256 computed by reading through EOF. Links
  compare by member type and Archivey's reported link target spelling. Symlinks
  retain their recorded spelling. Hardlinks compare by normalized target name,
  without following the target to compare bytes. Special member subtypes remain
  uncertain. A file and directory colliding at one logical name are ambiguous.
- Default comparison also checks Unix mode and modification time. Two available
  times compare at the precision Archivey returned. Zoned values compare by
  instant and naive values by wall time. A zoned time versus a naive time, or one
  missing value versus one present value, is uncertain. Two absent values give
  no observed metadata difference. `--content-only` ignores mode and time, and
  neither mode compares codecs, compressed size, filename encodings or stored
  checksums. A possible rename pairs a unique added and removed file with the
  same digest and preserves both changes. Nested scans provide child inventories.
  Comparison uses the outer member's bytes, including for a nested archive.
- The scan keeps member metadata and hashes in memory and reads payloads in
  1 MiB chunks. JSON is published after reconciliation. A piped ZIP can reveal
  a symlink, directory, or winning duplicate only when its central directory
  arrives. Some physical ZIP records can appear only on a pipe. A truncated
  input can leave file identities or checksum coverage unconfirmed.
- ZIP and TAR can be read from stdin. Formats that need seeking can be scanned
  from a file. The app never stages the entire input archive. A named empty TAR
  can still be unconfirmed, and compressed empty TAR can look like raw gzip.
  Use `scan --format tar` or `scan --format tar.gz` when the format is known.
  Compare accepts `--left-format` and `--right-format` for the same purpose.
- `--recursive` explicitly opts in to staging per member. The scanner retains
  up to `--max-nested-mib` (64 MiB by default) of each candidate while hashing
  once. The first 1 MiB is held in memory, with larger candidates spilling to a
  temporary file. Staging can be active at each nesting level. The app opens a
  recognized child from the staged bytes and keeps its lifetime inside the parent
  pass. Ordinary files also incur staging and probing. A size cap can make the
  nested search uncertain even when the containing file has a valid SHA-256.
  Recursion defaults to two levels. A value of zero probes for children and
  reports recognized children as skipped.

## Results and tests

| Exit | Meaning |
| --- | --- |
| 0 | Scan complete or collections identical under the requested comparison. |
| 1 | The comparison established differences. |
| 2 | Partial scan or inconclusive comparison. JSON can still contain differences. |
| 3 | Input could not be opened, saved JSON was invalid, or output failed. |
| 130 | Interrupted. A scan interrupted during traversal publishes what it retained if output can finish. |

JSON and terminal results go to stdout unless `--output` writes a JSON file.
Errors about unusable CLI inputs and output failures go to stderr. See
[Schema](schema.md) and the generated [examples](examples/).

```sh
python -m pip install -e '.[test,dev]'
pytest
pytest experiments
mypy --warn-unused-ignores src experiments
ruff check src tests experiments examples benchmarks
```

`py7zr` is a test fixture writer. Tests that need the `zip` or `ar` commands skip
when those commands are unavailable. All application reads use Archivey.

## Run the benchmarks

On Linux, generate the workloads and run one operation per process:

```sh
python examples/make_fixtures.py /tmp/archive-bench --scale 10000 --large-mib 12
python benchmarks/measure.py /tmp/archive-bench/small-10000.zip archivey
python benchmarks/measure.py /tmp/archive-bench/small-10000.zip projection
python benchmarks/measure.py /tmp/archive-bench/small-10000.zip zipfile
python benchmarks/measure.py /tmp/archive-bench/small-10000.zip pipe
```

The full scan emits the app's inventory to the null device. Projection modes
emit a reduced list of file names, sizes and hashes for an equivalent comparison
with `zipfile`, `tarfile` or an uncompressed directory.
