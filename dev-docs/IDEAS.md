# Ideas

This page lists what we are thinking about for archivey beyond the work already in
progress. It is here so that users can see where the library may go, and so that
contributors can find something to work on.

**An idea is not a commitment.** Nothing here is scheduled unless its status says so.
Work that is committed has an OpenSpec change under `openspec/changes/`. Decided
out-of-scope items for v1 (async, in-place modification, and others) are in
`openspec/project.md` §"Deferred / out of scope (v1)".

**To pick one up**, open a GitHub issue that names the idea and says how you would
approach it, before you write code. Most ideas here touch a contract, so the shape is
worth agreeing first. **To propose a new idea**, open an issue too. If it is accepted, it
is added here.

Each idea carries a status:

- *In progress* — a pull request or an OpenSpec change named with it carries the work.
- *Needs design* — we want it, but the shape is not settled. Start with a proposal.
- *Open idea* — worth doing if someone needs it. Not planned.
- *Parked* — built or started, then set aside.
- *Measured, not pursued* — tried and measured; the evidence is linked and the idea
  stays closed unless that evidence changes.

**Good first contribution** marks an idea that is small and self-contained.

## Formats

- **List a ZIP whose central directory is lost.** *Needs design.* The native ZIP
  reader (the `native-zip-reader` OpenSpec change) already lists a damaged central
  directory up to the damage and the local headers past it. It reads a ZIP from a pipe
  or socket by walking the local headers forward, and walks them when the end record is
  not in the file's tail (which lists a ZIP cut before its directory). See
  [`formats/zip.md`](formats/zip.md) §5.
- **Verify raw CD sectors' EDC/ECC.** *Open idea.* Raw `.bin` images and `.cue` discs
  are read (`backends/cd_sectors.py`, `backends/cue_sheet.py`) checking each sector's
  sync and mode only. The EDC is a CRC-32 with another polynomial (not `zlib.crc32`), so
  checking it in Python costs about as much as reading; an accelerator or opt-in flag
  would be the shape. Other dump formats (`.ccd`/`.img`/`.sub`, `.mds`/`.mdf`, `.toc`)
  could map onto the same `DiscSource`.
- **Opt-in legacy name-encoding detection.** *Needs design (post-1.0).* Names with no
  Unicode marker that are not valid UTF-8 decode via `surrogateescape` today: honest and
  lossless, but garbled. Codepages have no oracle and filenames are too short for a
  statistical detector, so a wrong guess would be plausible and silently wrong. If built:
  off by default, behind an extra, one guess per archive over all such names, with a
  diagnostic. **The first step is a good first contribution**: a way for users to report
  names archivey could not decode (a docs note, a one-line CLI hint, or a helper that
  prints the raw-name samples), with no guessing. That is how we would collect the corpus
  a detector needs.
- **`unar` for formats archivey does not decode.** *Open idea.* `unar` reads StuffIt,
  ACE, old Mac archives and codecs that have no Python library. (CAB is read natively,
  and native LHA and ARJ readers are in progress.) The process
  layer (`internal/external/unar.py`) is already format-agnostic, so a backend would add
  its own refusals and entry mapping, as `rar/unar.py` does for RAR.
- **libarchive backend.** *Parked.* A separate plugin package that reads LHA through the
  system libarchive, in a child process, was built and parked: LHA is its only real use,
  and a native LHA reader is preferred.
- **libarchive as an accelerator for the Python decoders.** *Measured, not pursued
  (2026-11-09).* As fast as a native port, but it accepts damaged `.Z` and LZX streams
  that archivey refuses and needs a child process;
  [`investigations/libarchive-accelerator.md`](investigations/libarchive-accelerator.md).
- **Decode RAR without `unrar`.** *Open idea (research).* Feed a minimal one-file RAR
  stream to libarchive's RAR decoder, as `rarfile` does. archivey already builds such a
  stream for `unrar` (`backends/rar/synthetic.py`), so the open part is the decoder. It
  could drop the `unrar` requirement for common cases, but RAR decode correctness is
  hard, and `unrar` stays the reference.
- **Subprocess decompressor streams.** *Open idea.* One reusable stream that pipes data
  through a system binary (`zstd`, `xz`, `brotli`, `lz4`), for environments where C
  extensions will not install but the CLI tools are on `PATH`. Forward-only, the same
  pattern archivey already uses for `unrar`.

## Detection

- **Extension-first detection, and stopping early on agreement.** *Needs design.* Try the
  formats a filename suggests first, then fall back to the full sweep, so a misnamed file
  is still found. Content probes already follow the name: by default only the probe the
  extension names runs ([`topics/detection.md`](topics/detection.md) §2.6). A second step is to stop as soon as the extension and the content agree, which
  saves the later scan tiers; the sound version may skip the expensive tiers but never a
  cheap exact-magic check. On `/usr`, near magic already settles almost every file, so the
  saving needs a Brotli-heavy corpus to show (the detection-algorithm
  [investigation](investigations/archive-format-detection-algorithm.md)).
- **Archive role: tell the caller whether to look inside.** *Needs design (post-1.0).*
  `open_archive()` reads a photo backup, a `.docx`, a `.jar` and a wheel the same way.
  A recognizer for container markers (`META-INF/MANIFEST.MF`, a stored `mimetype` first
  entry, `*.dist-info/WHEEL`) would let a backup indexer skip packaging files. It must
  say "not recognized" rather than "this is data", and rules need an order (an APK is
  also a JAR). See [`formats/zip.md`](formats/zip.md) §3.
- **Volume-shaped names: detect first, then explain.** *Open idea.* Today a `.zNN` name
  whose set is not found beside it is refused before detection runs. Running detection
  first, and only turning a failure into "parts missing" when the name looks like a
  volume, would keep odd but valid archives openable. It should replace the early
  refusal, not sit on top of it ([`formats/zip.md`](formats/zip.md) §3).
- **Raise on a tie instead of choosing by registry order.** *Needs design.* When two
  formats are equally well supported by the evidence, detection should raise a dedicated
  error. Later, opening could try each tied candidate; that needs limits on cumulative
  work and a rule for when several succeed.
- **Makeself-aware payload location.** *In progress* (a makeself reader that parses
  the stub). A makeself `.run` stub states where
  its payload starts (`SKIP`) and how it is compressed (`COMPRESS`). Reading that would
  replace a 2 MiB scan with one seek and would name compressors archivey does not read.
  It needs a corpus of current and old installers first
  ([`topics/prefixed-archives.md`](topics/prefixed-archives.md)).
- **Bound the SFX search when the overlay start holds no archive.** *Open idea.*
  A PE, ELF or Mach-O program whose layout parses is judged at its overlay start first
  (`pe-aware-sfx-location`), so a 7z SFX with data after it stops there when the 7z
  starts exactly at the overlay start. A program with something before the archive (a
  `7zS.sfx` config block), and a stub with no layout (a bare `MZ`, or a Mach-O whose load
  commands run past the prefix), still read the whole window for a 7z with data after
  the archive. Parsing the `7zS` config block would bound the first. The current cost
  for a bare stub is pinned by
  `test_short_7z_hit_scan_cost_is_bounded_by_the_window`
  ([`topics/detection.md`](topics/detection.md) §2.2).
- **Price detection in round trips, not bytes.** *Needs design.* A range-request source
  and a local file look the same to detection, so its byte budgets are in the wrong
  currency for remote sources. Needs a measurement on a real range-request source.

## Reading and verification

- **Check one member without handing out its bytes.** *Open idea.* `stream.verify()`
  reads a stream until it reaches `verifiable`, and `reader.verify_all()` does that for
  every member. A `reader.verify(member)` for one member does not exist
  ([`topics/verification.md`](topics/verification.md)). Retiring
  `ENCRYPTED_MEMBER_UNVERIFIED` in favour of the level is a separate call.
- **Say when a WinZip AES seek re-reads the ciphertext.** *Open idea.* **Good first
  contribution.** To keep the HMAC across seeks, the read that returns an AES member's last
  byte first reads the ciphertext the seeks skipped. The user docs don't state this, and
  nothing reports it at run time. A diagnostic past about a megabyte would match
  `STREAM_REWIND_REDECOMPRESSES`.
- **Confirm a stored encrypted 7z folder from its smallest member.** *Open idea.* For a
  `Copy` chain, any member's bytes are addressable, so the cheapest member of at least 4
  bytes with a CRC could confirm a password instead of the earliest one.
- **Tell a real LZMA dictionary size from decrypted garbage.** *Open idea.* A wrong
  ZipCrypto password that passes the check byte can decrypt LZMA properties to a huge
  dictionary, which surfaces as a resource limit. Real encoders write only a few sizes, so
  an off-grid size could be reported as a wrong password. Measure what real writers emit
  first.
- **Investigate whether a source's `EOFError` should stay untranslated.** *Open idea.*
  Every codec maps an `EOFError` to `TruncatedError` (`StreamCodec.eof_truncation`).
  Python file objects, pipes and sockets return `b""` at the end, so an `EOFError` is
  normally the decoder's. A few source libraries raise it for a dropped connection
  (paramiko does for SSH/SFTP), and that I/O failure then reads as a truncated archive
  (DR-15a). Only the accelerator paths mark an exception from the caller's source
  (`from_callers_source`), so that it passes through unchanged. Marking source reads on
  every path would do the same everywhere. It is not clear cut: for a member cut short
  inside a truncated archive, `TruncatedError` is the right answer, so first find out
  which sources raise it, and when.
- **Salvage mode.** *In progress* (the OpenSpec changes `salvage-mode`,
  `salvage-zip`, `salvage-rar-search`, `salvage-7z` and `salvage-stream-segments`). The
  design and the maintainer rulings of 2026-11-20 are in
  [`investigations/salvage-design.md`](investigations/salvage-design.md), whose §11 says
  which steps are built. Backups are full of truncated and corrupt archives. Reads
  already return the readable prefix and then raise, and a member's data error already
  leaves `stream_members()` running wherever the next member is reachable (ZIP, 7z, RAR,
  ISO, plain TAR; `archive-reading` spec). A RAR header that fails its CRC is followed
  by its own sizes when the next header confirms them, and its member is listed with
  `MEMBER_HEADER_DAMAGED` (`salvage-step-1`). For damage a size cannot cross,
  `ArchiveyConfig(salvage=SalvageLimits())` searches for the next valid header in TAR,
  CPIO, ar, RAR and 7z and lists every member it finds, flagged. In gzip, lzip, zstd,
  LZ4, bzip2 and xz streams it also restarts the decoder past a damaged member or block:
  a TAR, CPIO or ar walk goes on in the segments after it, and a single-file stream
  lists each as a member (`data.txt.segment-0002`). Not built yet: segments for other
  compressed streams, and the later steps.

## Performance

- **Batch small members into one `unrar` call.** *Open idea.* A non-solid
  `stream_members()` pass spawns one `unrar` per member, about 5 ms each. Small adjacent
  members could share a process and be split by size, as the solid path already does.
  This needs a measured threshold and a spec change, because `format-rar` forbids
  multiple member paths per call today.
- **zstd frame index from frame headers.** *Open idea.* zstd seeks from frame starts a
  forward read has reached, and from the seekable format's seek table. A multi-frame file
  with no table (`pzstd`) could have its frames found by walking frame and block headers,
  without decoding. It helps only multi-frame files, so measure how common they are first
  ([`formats/zstd-lz4.md`](formats/zstd-lz4.md) §7).
- **LZ4 restart points inside a frame.** *Open idea.* LZ4 seeks from the start of
  each frame a forward read has reached, so a backward seek in a one-frame file, such as
  a large `.tar.lz4`, decodes again from byte zero. The blocks inside a frame could be
  restart points too. The `lz4` command writes independent 4 MiB blocks by default, and
  `python-lz4`'s linked 64 KiB blocks can resume from the 64 KiB of output before them.
  A decode that starts inside a frame has to decode blocks itself with `lz4.block`,
  which does not check the frame's xxHash32 checksums. Archivey has no xxHash32. So it
  needs either the optional `xxhash` package, with the running checksum kept in each
  point, or a decode from the start of the frame whenever a resumed decode reaches the
  frame's end ([`formats/zstd-lz4.md`](formats/zstd-lz4.md) §2.3). Not pursued for now
  because LZ4 decodes fast, so a rewind is cheap. Measured on 2026-11-18 in a cloud
  container, reading a 27 MB `lz4.frame` file of base64 text (hard to compress) through
  `open_archive`: about 500 MB/s, so a 1 GB rewind costs about 2 s. Compressible data
  decodes faster.
- **Lazy `ArchiveMember` derivation.** *Needs design.* The one known lever for faster ZIP
  open-and-list (`benchmarks/RESULTS.md`), and for the per-member memory that
  `max_members` has to account for (about 1 KB per 7z member). Measure the target
  workload first (time to first page, one lookup, hashing everything) with
  `benchmarks/archive_workloads.py`; the 2026-12 numbers are in
  [`investigations/zip-listing-sharing-2026-12.md`](investigations/zip-listing-sharing-2026-12.md).
- **Parallel extraction.** *Open idea.* Extract independent members, or independent
  solid blocks of a 7z, in parallel. Measured on 2026-12-24 with a prototype: 2.4 to 3
  times faster on 4 cores for large members and 7z archives, nothing for many small
  files. Shapes and open questions:
  [`investigations/parallel-extraction-2026-12.md`](investigations/parallel-extraction-2026-12.md).
  Pairs with independent file handles per view (below) and with a position on
  free-threaded Python.
- **Independent handles for a file source.** *Open idea.* A path source reaches the codecs
  by being turned back into a path in three places, because a path is what gives a fresh
  descriptor. `ArchiveSource.open_independent()` would remove those branches and let
  concurrent views avoid sharing one locked handle. Measure the lock contention first.

## API and usability

- **A stricter `DecoderLimits` preset for untrusted input.** *Needs design.* A preset for
  servers: 256 MiB decoder memory (enough for every 7-Zip preset), `2**24` key-derivation
  rounds, and possibly a lower `max_members`. The name is open (`UNTRUSTED` is the
  suggestion). It may also want to be a mode, for example refusing a decode that could
  take the process down.
- **Predefined `ArchiveyConfig` objects for safety and for speed.** *Needs design.* Like
  `DiagnosticPolicy.STRICT`: one tuned for safety (accelerators `OFF`, so results do not
  depend on the machine, and possibly the stricter limits above) and one for speed
  (accelerators `AUTO`). Until then, "The same result everywhere" in
  `docs/reading.md` shows the settings by hand. Not to be built yet (maintainer,
  2026-10-26).
- **Resource usage against the limits, as data.** *Open idea.* A caller cannot ask how
  close an archive came to each limit. A usage record on the reader and on the extraction
  report would help tune limits against a real corpus. `scripts/investigations/scan_archives.py` shows
  what can be read from public results today.
- **Opt-in free-space check before extraction.** *Open idea.* **Good first contribution.**
  Sum the declared sizes of the selected members and compare against
  `shutil.disk_usage(dest).free`, failing before anything is written. Advisory only: it
  trusts declared sizes, so it is a convenience against honest mistakes, not a bomb
  defense. Skip it when the total cannot be known.
- **`SANITIZE` extraction policy.** *Needs design (post-v1).* An opt-in policy that rewrites
  names instead of refusing them: unsafe paths, and names the destination file system
  cannot represent.
- **Configurable symlink extraction.** *Open idea.* What to do when a symlink member cannot
  be created as a symlink (FAT, Windows without the privilege). Today it fails that member.
  An option such as `copy` must not reintroduce a path escape.
- **Mark macOS AppleDouble sidecars.** *Open idea.* Set a key such as
  `extra["macos.resource_of"]` on a `._name` file (next to `name` in a macOS TAR, under
  `__MACOSX/` in a Finder or `ditto` ZIP) so callers can skip them. Marking by name
  alone was tried and dropped: it adds nothing over a name filter (`docs/formats.md`)
  and also marks a real file called `._x`. A version worth having checks the AppleDouble
  magic (`00 05 16 07`) at the start of the data. That costs a read of the first bytes
  of each `._` file: buffered before a forward pass yields it, and an extra member open
  per `._` file in a listing that otherwise reads no data (a seekable ZIP). Also requiring the
  described file to exist costs more in a TAR, where the sidecar comes before its file:
  the pass would hold the small sidecar back until it has seen the next member.
- **Pathlib-like navigation.** *Open idea.* An `ArchivePath` with `/`, `iterdir()`,
  `glob()` and `read_bytes()`, as `zipfile.Path` does.
- **fsspec integration.** *Built* (the `fsspec-integration` OpenSpec change). An fsspec
  `OpenFile` opens as a remote source, and `ArchiveyFileSystem` (`archivey://`) lets
  pandas, dask and pyarrow read members by path. Batched fetches for whole-archive
  passes were dropped. Later work, each on its own evidence, is listed in the change's
  `tasks.md` §7.
- **A persisted member index.** *Open idea.* Save the member offsets a listing found, so
  a later open of the same archive (a remote one above all) lists with no walk. It needs
  a way to tell that the archive has not changed since.
- **Best available digest without decompression.** *Open idea.* **Good first
  contribution.** A helper that returns the strongest digest an archive already stores
  for a member, and says whether it was stored or computed. The recipe is in
  `docs/formats.md`.
- **A cheaper `ArchiveStream.verify()`.** *Open idea.* `verify()` (0.3.0) reads and
  discards until the target is reached (`verifiable`, or `UNLOCKED` with
  `password_only=True`). Some levels could cost less: `UNLOCKED` from decoding only the
  start of a self-checking stream, and `CHECKSUM` without a full decode where a format allows
  it (`reports/partial-crc-candidates-2026-10-22.md`). The result and the errors must stay
  the same, so each can land in a patch release.
- **A stable plugin interface.** *Needs design.* Third-party formats and codecs plug in
  through the experimental `archivey.formats` interface (the `plugin-api` OpenSpec
  change, [Adding a format](../docs/adding-a-format.md)). Which of its names become stable,
  and what 1.0 promises for them, is a decision to make before 1.0, since it constrains
  how freely the reader contract can change.
- **A lifecycle rule: a refused `open()` leaves nothing behind.** *Open idea.* Today this
  is specified for one case only. Before writing the general rule, audit each backend for
  the gap between creating a resource and the object that owns it.

## CLI

- **Read the archive from stdin in every verb.** *Open idea.* `archivey cat -` reads a
  piped archive, and the other verbs read one through `/dev/stdin` on Linux and macOS.
  They still refuse the `-` argument, and Windows has no `/dev/stdin`.
- **`--json` output.** *Needs design.* Waits for a designed member schema. The flag name
  is `--json`.
- **`--raw` names.** *Open idea.* An escape hatch that prints exact names, for scripts that
  need them before `--json` exists.

## Writing

- **Writing, designed in from the start.** *Open idea (possibly post-1.0).* Writing comes
  after reading. When it is specified, two things belong in the first version:
  reproducible output (`SOURCE_DATE_EPOCH`, stable ordering, normalized metadata) and the
  metadata-fidelity boundary (xattrs, ACLs, owners), because both shape the writer API
  ([`investigations/archive-writing-design.md`](investigations/archive-writing-design.md)).
- **Copy compressed data through without recompressing.** *Open idea.* When the source
  and destination use the same codec and parameters (deflate to deflate), copy the
  compressed bytes instead of decoding and encoding again.

## Tooling and CI

- **Commit the remaining live `rar a` fixtures.** *Open idea.* Four tests still run the
  `rar` writer at test time and skip on every CI leg. Generate their archives once and
  commit them, as ADR 0016 did for the corpus. Inventory: `tests/fixtures/rar/README.md`
  §"Tests that still need the `rar` writer at runtime".
- **Move the `unrar` finder onto `CliToolFinder`.** *Open idea.* `find_rarlab_unrar` repeats
  the policy in `internal/external/cli.py`, so a probe or cache fix lands twice. About
  sixty test sites patch the finder's internals, so do it as its own change, with those
  tests rewritten against the finder object.
- **Join RAR sets at the source boundary.** *Open idea.* Numbered parts are joined in
  `resolve_source`, but a RAR set is rediscovered and joined inside `RarReader`. Joining it
  at the source boundary would delete the RAR branch in `core.py` and the double
  discovery. Check the SFX stub follower and explicit part lists first.
