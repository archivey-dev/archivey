# Security

Archivey treats everything in an archive as untrusted: names, link targets, sizes and the
compressed data itself. Whatever an archive contains, extraction writes only inside the
destination folder, the limits cap how much an extraction writes and how much memory a decoder
may ask for, and damaged data raises an `ArchiveyError`. This page covers what archivey assumes
about everything else, and where those guarantees stop.

## What archivey relies on

Archivey checks each path in the destination right before writing to it, so a folder that another
program swaps for a link between two files is caught. A program that swaps a folder at exactly the
right moment could still redirect a write outside the destination, so the guarantee holds fully only
for a folder that untrusted programs can't write to.

If the archive changes while it's open, reads may fail or return a mix of old and new data, but the
guarantees at the top of this page still hold.

A folder opened as a source gets extra checks, because its entries can be replaced by other kinds of
file. A read never follows a link out of the folder or hangs on a pipe put in a file's place, and a
file that was replaced or changed size since the listing is refused. On a filesystem that doesn't
report file identities, such as some network and FUSE mounts, a file replaced by another of the same
size isn't caught, and the replacement can be a hard link to a file elsewhere on that filesystem.
Everywhere else, the most you get is content written after the folder was listed.

Archivey also trusts the optional packages and programs it uses, such as `unrar` for RAR data, not
to be malicious. It doesn't count on them to handle every input: when one fails, you get an
`ArchiveyError` like any other damaged data, except in the cases below.

## Where the guarantees stop

- **A crash in native code can take your process with it.** Decoders written in C, such as the
  standard library's zlib, bz2 and lzma, run inside your process. Archivey runs the decoders known
  to crash in a child process: rapidgzip, pyppmd for every member compressed with PPMd, a method
  some 7z and ZIP archives use, and libbzip3 for every `.bz3` file. A crash nobody has found yet in
  another decoder would still abort yours, unless you [run every decoder in a child
  process](#decoders-in-a-child-process).

    ??? note "Why every PPMd member?"
        pyppmd, the PPMd decoder, had a known issue that could crash it on damaged or crafted data.
        pyppmd 1.3.2 fixes it, and `archivey[recommended]` requires 1.3.3. Until the fix has been
        tested against archivey's crash cases, archivey still decodes every PPMd member in a child
        process, where a crash becomes a `CorruptionError` for that member. Archivey reuses the
        processes, so each PPMd member costs about 1.4 to 2 ms more than decoding in your process. A
        solid PPMd folder is decoded as one, so it pays that once, plus about 0.1 to 0.35 ms for
        each 4 KiB member read from it.

        With [archivey-speedups](install.md#faster-decoders-archivey-speedups) installed, archivey
        decodes PPMd with its own Rust decoder instead, in your process and without that cost. Every
        access to the decoder's memory is checked, so damaged data ends in an error, not a crash.

- **Running out of memory raises `MemoryError`, not an `ArchiveyError`,** so it's never mistaken for
  a damaged archive. PPMd is the exception: an archive declares how much memory each PPMd member's
  model takes, and when the system can't allocate it, the read raises `ResourceUnavailableError`,
  which says so. `DecoderLimits` caps the memory an archive can ask one decoder for, 2 GiB by
  default. Everything else needs memory on top of that: the rest of your program, archivey itself,
  other archives open at the same time, and other members read at once, each with its own decoder.
  If memory is tight, such as in a container or on a server that opens many archives, a lower limit
  makes an archive that asks for too much raise `ResourceLimitError` instead.
- **Nothing limits how long an operation takes.** The limits cap bytes, entries and
  password-hashing work, not time. Raising an exception from `on_progress` stops an extraction, but
  the callback only runs between chunks of written data, so a decompressor that's slow to produce
  the next chunk can't be interrupted. If you need a hard time limit, run archivey in a process you
  can stop. Archivey's exceptions can be pickled, so an error raised in that process comes back
  with its details. For a scan that has to return data, such as member names or hashes, [Stop a
  scan that takes too long](recipes.md#stop-a-scan-that-takes-too-long) runs it in a worker
  process. When only the outcome matters, the simplest way is the command line in a subprocess with
  a timeout:

    ```python
    import subprocess
    import sys

    try:
        subprocess.run(
            [sys.executable, "-m", "archivey", "extract", "archive.7z", "-d", "out"],
            check=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        ...  # the subprocess was killed; "out" may hold some of the files
    except subprocess.CalledProcessError:
        ...  # archivey refused the archive or stopped part-way; it said why on stderr
    ```
- **Reading a member has no byte cap.** `read()` returns the whole decompressed member as bytes in
  memory. A stream from `open()` decodes only as much as you ask for, so `stream.read(n)` holds
  about `n` bytes however large the member is, but a `stream.read()` with no size returns the rest
  of the member. `DecoderLimits` is the main limit that applies to a read. It caps the decoder's own
  memory, so the data you read takes additional memory on top. The byte and entry caps in
  `ExtractionLimits` cover only what `extract_all` writes to disk, but `decoder_limits.max_ratio` holds
  every read too: a member that decodes to more than 800 times its compressed size raises
  `ResourceLimitError` from the read that crosses the limit, and so do the reads of one reader
  together past 800 times the archive's size. When archivey doesn't know the archive's size (a
  pipe, or a seekable stream that doesn't report one), that second check divides by the bytes
  read from it so far. A `read()` stops there rather than first holding the
  whole member in memory. A container inside a compression stream (a `.tar.gz`, a format handler's
  `.cpio.xz`) is held to it whenever it's decoded, listing included, since listing one decodes all
  of it. So is what a format handler's walk decodes by itself: a compressed payload it opens
  part-way through the archive, and a member's decoded data. When `unrar` reads a member of a RAR
  archive, archivey copies that member's packed bytes to a temporary file, or for a solid archive
  its solid stream up to that member, once per stream; a pass copies members in batches, or whole
  solid streams a few at a time, or the whole archive when that would be one run, a member has an
  unknown compression version, a volume is missing, or a RAR 1.5-4 member passes 4 GiB. A RAR
  archive opened from a file object rather than a path is copied whole for `unar`.
  `spool_limits.max_bytes` caps those copies, along with the few other
  temporary files archivey makes for RAR archives, listed in the table below. When the archive
  records a member's size in `member.size`, archivey never decodes more than that, and a member
  holding more raises `CorruptionError`.
- **A self-extracting archive's program is not checked.** A self-extracting archive, such as a 7z
  or RAR `.exe` or a makeself `.run` installer, is a program with an archive inside. Archivey reads
  the archive and never runs the program, so it lists what the archive holds, not what running the
  file would do. A malicious program can install other files, or anything else, whatever the
  archive lists. Treat a self-extracting file you would not run as you would any program you would
  not run.
- **A pass that reads members as it goes checks the listing limits as it goes.** On a TAR,
  `stream_members()` yields members up to the limit and then raises, and `extract_all` leaves the
  files it wrote before then on disk. 7z, RAR, ISO and XAR archives check the limits before they
  give you any member, with or without `streaming=True`. A SquashFS image checks the member count
  and its paths before any member, and weighs the rest of each member's text as it lists it, so with
  `streaming=True`, text that crosses `max_metadata_bytes` gives you members up to that point before
  the error. ar and CPIO archives check the limits as they go, like a TAR. An RPM checks the member
  count and the size its headers declare before any member, and weighs the names as it lists them,
  so names that cross `max_metadata_bytes` give you members up to that point before the error. A ZIP
  read from a file checks the member count its end record declares before any member, and the rest
  as it reads its index, so an index holding more members than its end record says gives you members
  up to the limit before the error, as a TAR does. A ZIP read from a pipe is checked like a TAR as
  its members arrive, and again on its index at the end.
- **A ZIP extracted from a pipe is checked on what it stages before its index arrives.** The pass
  writes each member's data into a private `.archivey-tmp-` folder in the destination, and only the
  index at the end says which members the extraction keeps. The extraction limits count what's
  staged while it's there, so a member that's then not extracted, one your `filter` drops
  included, can still stop the extraction under `max_entries` or `max_extracted_bytes`, where the
  same archive read from a file completes. Files that "skip" or "error" keeps out because they
  already exist don't use up `max_entries`, up to that many of them. The name checks and
  `on_problem="stop"` run on each member's name as the pass meets it, so a hostile archive is
  refused before the rest of it is decoded, and the extraction can stop for a member the index would
  have left out. A run that stops before the index leaves nothing of its own in the destination.
- **An archive you open on its own has its own limits.** A small archive can hold archives that each
  expand up to the limit, and those can hold more, so the total grows with every level you open.
  Open an archive found inside another with `outer.open_nested(member)`, or with `parent=` set to
  the outer reader, and the levels count against the upload's totals together
  ([Hardening](#hardening)). An archive that a format reads inside its own, such as the data
  archive of a `.deb` package, always shares the outer archive's limits.
- **Accelerators are on by default for large streams.** If you open an archive with
  `seekable_members=True` and the `seekable` extra is installed, archivey reads bzip2 data of 1 MiB
  or more compressed, and DEFLATE data of 16 MiB or more, through rapidgzip. On Linux and macOS it
  also reads DEFLATE data of 16 MiB or more through rapidgzip without that option, when the file can
  seek and the data compresses 3:1 or less, because rapidgzip decompresses in parallel. DEFLATE is
  the compression in gzip files and in most ZIP members. rapidgzip marks places in the stream it can
  restart from as it reads, so a seek jumps to the nearest one instead of decompressing from the
  start. rapidgzip can crash on some damaged data, so it runs in a separate process, for bzip2 too,
  and if it crashes, the standard library's decoder takes over and reports what it finds. To avoid
  it, pass `config=archivey.ArchiveyConfig(use_rapidgzip=archivey.config.AcceleratorMode.OFF)`.

    rapidgzip gives the same results as the standard library except for three crafted shapes. The
    first is a ZIP member or 7z coder holding two DEFLATE streams, with a size and CRC that cover
    both. With rapidgzip you may get both streams when the second is long. It depends on the data,
    on how many cores the machine has and on the platform, so the same member may read on one
    machine and be refused on another. Without rapidgzip you get `CorruptionError`, and 7-Zip and
    unzip read the first stream and report a bad CRC. No known tool writes such a member. The second
    is a `.zz` file holding several zlib streams whose last checksum covers them all, opened with
    `use_rapidgzip=ON`: reading it to the end, or seeking there, returns every stream, where the
    standard library returns the first and reports the rest as trailing data. The third is a `.gz`
    file whose second or later member sets a header flag bit the format reserves: it reads with no
    error, where the standard library raises `UnsupportedFeatureError`. On macOS, where rapidgzip is
    built without ISA-L, the same goes for a later member whose header checksum does not match (the
    standard library raises `CorruptionError`). Each member's data is still checked against its
    CRC-32. Turn rapidgzip off if your code must refuse the first or third
    shape, or read only the first stream of the second (add `DiagnosticPolicy.STRICT` to refuse the
    second).

    ??? note "Why not check for it?"
        rapidgzip doesn't say where a DEFLATE stream ends. Archivey checks the end of the data
        from the last place rapidgzip can restart from, which catches a cut stream and any bytes
        after the last one. Finding where an earlier
        stream ended would mean decompressing the member again from the start, which costs as much
        as reading it without rapidgzip.

    ??? note "Why a separate process, and why those sizes?"
        The crashes seen so far are in rapidgzip's DEFLATE decoder. Its bzip2 decoder hasn't been
        seen to crash, but it runs in a separate process too as a precaution, since it's part of the
        same library. Archivey's fuzz tests run both and compare their output with the standard
        decoders. Starting that process takes about 45 ms; on Linux, later members of the same archive file reuse it and skip that cost. On a full read, rapidgzip saves about 3.4
        ms per MB of compressed DEFLATE data, so it pays for itself from about 13 MB, and 16 MiB
        keeps it safely past that point. The standard library decodes bzip2 much more slowly, so
        there the process pays for itself between about 0.6 and 2 MiB, depending on how many cores
        you have, and 1 MiB sits between the two.

- **After a seek, a crafted `.xz`, `.lz`, seekable `.zst`, BGZF or mgzip `.gz`, or `.bz3` file can
  return different data at a position you've already read.** A seek restarts at the block the
  file's own index names, and a crafted index can name the wrong one, so reading again after a
  seek back can give different bytes from the first read, with no error.

    ??? note "Why trust the index?"
        Where a block really ends is known only by decompressing it, and not having to decompress is
        why the index exists. Checking the index first would make every seek decompress from the
        start, on every honest file too.

- **On Windows, a folder source is less protected.** Windows can't open a path without following
  links, so a subfolder swapped for a link during the listing can list files from outside the
  folder. Reading a file still checks it's the one listed where the filesystem reports file
  identities. Where it doesn't, only the last part of the path is checked, after the file is opened,
  so a folder above it swapped for a link can serve a same-size file from outside.
- **Use salvage mode (`ArchiveyConfig(salvage=SalvageLimits())`) only to recover data from an
  archive you already trust.** Never use it to decide what an archive holds or whether it's safe.
  Past damage, a format with salvage support lists any bytes that pass as one of its headers, so the
  same file gives you members that other tools and archivey's default reading don't list. A header
  of an archive stored inside a member passes too, and a crafted file can put one anywhere.
  Extraction checks every found member as it checks any other, so the guarantees at the top of this
  page still hold. In an undamaged ZIP, salvage also lists what the archive's index leaves out. TAR
  (compressed or not), ZIP, CPIO, ar (a `.deb` package's outer layer among them), RAR, 7z, and
  single `.gz`, `.lz`, `.zst`, `.lz4`, `.bz2` and `.xz` files have salvage support; every other
  format reads as it does without salvage and records `SALVAGE_UNAVAILABLE`. A search has no cap by
  default and can cover the whole file, and everything it decompresses to. If a file you salvage may
  be hostile, cap it with `SalvageLimits(max_search_bytes=...)`.

## Decoders in a child process

`ArchiveyConfig(process_isolation=...)` says which decoders run in a child process, where a crash
costs only the member being read:

- **`ProcessIsolation.KNOWN_CRASHES`**, the default, isolates the decoders that have crashed on
  some input: rapidgzip and pyppmd (not used when
  [archivey-speedups](install.md#faster-decoders-archivey-speedups) decodes PPMd), and libbzip3
  (`.bz3`), which fixed several memory-safety bugs in 2023. The decoders it leaves in your process
  cost nothing extra; each PPMd member, or each solid PPMd folder, costs about 1.4 to 2 ms more, and
  each 4 KiB member read from a solid PPMd folder about 0.1 to 0.35 ms, with the copying of larger
  members on top ([why every PPMd member](#where-the-guarantees-stop)). Where no child process can
  start, such as in a frozen application, a PPMd member raises `ResourceUnavailableError`, and
  rapidgzip gives way to the standard library's decoder with one warning; a `.bz3` file raises
  `ResourceUnavailableError` too.
- **`ProcessIsolation.NATIVE_DECODERS`** also isolates zlib, bz2, lzma, zstd, lz4, brotli,
  inflate64 (Deflate64), compress-utils (LZO and Snappy), and Snappy's cramjam, google-crc32c and
  crc32c, detection's trial decodes included. Without these packages, archivey decodes LZO and
  Snappy in Python, in your process. For now, [five small
  decodes](https://github.com/archivey-dev/archivey/blob/main/dev-docs/known-issues.md) run there
  too: Deflate members of a ZIP up to 64 KiB, the tables of contents of XAR and pkg files, the MSZIP
  blocks of a CAB, and the LZMA trials of a 7z salvage. Reads take longer. Measured on one Linux
  machine, a single stream took about 1.05 to 1.5 times as long for bzip2, 1.1 to 1.6 times for xz,
  1.4 to 2 times for gzip and deflate, and 2 to 6 times for zstd, mostly copying data
  between processes. Each member with a decoder of its own also costs about 0.6 to 1 ms (1.4 to
  2 ms for PPMd), which is most of the cost for an archive of many small members; a solid 7z
  folder is one decoder, plus about 0.1 to 0.3 ms for each 4 KiB member read from it, with the
  copying of larger members on top. Each process
  holds about 9 MB while it waits to be reused. Where no child process can start, reading raises
  `ResourceUnavailableError`; nothing is decoded in your process instead.
  [`scripts/investigations/bench_process_isolation.py`](https://github.com/archivey-dev/archivey/blob/main/scripts/investigations/bench_process_isolation.py)
  in the repository measures these costs on your machine.
- **`ProcessIsolation.NONE`** decodes everything in your process. It's for trusted files, tests,
  and places that can't start processes. A damaged or crafted PPMd member can crash your process
  when pyppmd decodes it, and so can a crafted `.bz3` file; rapidgzip isn't used.

AES decryption and checksums always run in your process. A child that crashes raises
`CorruptionError`, and one killed from outside raises `ResourceUnavailableError` (SIGKILL, most
often the out-of-memory killer) or `ReadError`. No setting limits how long a decoder takes; for that, see
the time-limit recipe [above](#where-the-guarantees-stop).

??? note "Why are processes reused, and what if a member damages one?"
    Starting a process costs 12 to 18 ms, which on an archive of thousands of small members
    would be minutes, so a process that finished a member cleanly decodes the next one. One that
    reported an error, or a PPMd member that didn't end cleanly, isn't reused. A crash in a reused process
    isn't blamed on the member being read, since an earlier member may have caused it: that member
    is decoded again in a new process, and only a crash there counts. A process decodes at most 64
    members before it's replaced.

## Hardening

RAR data is decompressed by an external program found on your `PATH`: `unrar` or `rar`, or `unar`
when neither is installed. On Windows, archivey also looks in WinRAR's folder under Program Files.
To run a binary you chose instead, pass its absolute path as `RarOptions(unrar_path=...)` (or
`unar_path=`) in `ArchiveyConfig(format_options=[...])`: archivey then runs that file and
searches nowhere else. Like the optional packages, it's
[trusted not to be malicious](#what-archivey-relies-on), and archivey checks only that it runs and
that archivey works with its version, which can be several years old. Older versions can have
security bugs that later ones fixed, so an up-to-date version is safer. `unar` receives the password
on its command line, where other users on the same machine can see it while it runs. If you set
`RarOptions(decompressor=RarDecompressor.UNRAR)` in `format_options`, archivey never runs `unar`.
With
`RarDecompressor.NONE` it runs no external program at all, so stored RAR members can still be read
(archivey decrypts an encrypted one itself if `cryptography` is installed, and raises
`PackageNotInstalledError` if it isn't), and the rest raise `UnsupportedFeatureError`.

The same goes for the optional packages. The `[recommended]` extra sets minimum versions,
such as brotli 1.2.1 for a decoder buffer overflow that version fixed, but archivey uses a package
that's already installed whatever its version. If one came from somewhere else, such as a system
package, upgrade it, for example with `pip install -U brotli`.

To see what actually ran, read `reader.backends_used` once you've read what you need. It lists the
format reader, each optional package as it decodes something, and each external program with its
path, for example `BackendUse("program", "unrar", "RAR", "/usr/bin/unrar")`. What a plugin reads
through a nested archive is listed too. The standard library's codecs aren't listed, except zstd,
which names the module in use (`compression.zstd` on Python 3.14 and later). It's experimental, so
its entries may change in a later release.

Every limit has a default that lets large legitimate archives through. A higher limit lets a
malicious archive use more memory, disk space or processing time before it's stopped, so if you know
what your archives look like, lower the limits to fit them. They're set in `ArchiveyConfig`, and
`extract_all` also takes `limits=` for one call.
[`scripts/investigations/measure_limit_costs.py`](https://github.com/archivey-dev/archivey/blob/main/scripts/investigations/measure_limit_costs.py)
in the repository measures what each limit costs in time and memory on your machine.

- **`extraction_limits.max_extracted_bytes`**, default 2 GiB, caps the bytes one extraction writes.
  It costs disk space, plus 5-10 ms per MiB written, 10-20 s at the default.
- **`extraction_limits.max_entries`**, default 262,144, caps the members one extraction writes. It
  costs about 0.6 ms per file written, under 3 minutes at the default.
- **`decoder_limits.max_ratio`**, default 800, caps how much a member, or the whole archive,
  expands. It's checked as data is written or read, and for a member whose size and compressed size
  the archive records, before any of it is written. Outputs under 5 MiB, or 256 MiB for a whole
  archive read from a pipe, aren't checked. It has no cost of its own. A compressed tar is held to it
  whenever archivey decodes it, listing included, since listing one decodes all of it, and so is the
  stream `open_stream()` returns. The default sits below DEFLATE's ceiling of about 1032:1, so a
  gzip of zeros (1003 to 1032:1) is refused every time rather than by a few bytes. It used to be
  `extraction_limits.max_ratio`, which 0.4.0 removed.
- **`listing_limits.max_members`**, default 262,144, caps the members an archive can list. It costs
  about 25-50 µs and 1.5 KiB of memory per member, under 15 s and 384 MiB at the default.
- **`listing_limits.max_metadata_bytes`**, default 64 MiB, is a weighted budget for the metadata a
  listing keeps: names, comments, link targets and the text in `extra`. It's a safety weight against
  hostile archives, not a memory cap; for a hard ceiling, set a memory limit on the process or
  container. It weighs what the archive controls, plus a fixed weight, mostly measured, for each
  small record an archive can repeat without adding a member, but not the overhead of ordinary text
  or the fixed cost of each member. Some formats also hold a total of their own to the same amount:
  ISO for the UDF paths it builds at open, CAB for the block tables it reads when a member is
  opened. A ZIP read from a pipe also keeps up to this much of its small members' data, in case they
  are links; past that it drops the longest, and a link whose data was dropped reports
  `SYMLINK_TARGET_UNAVAILABLE`. Memory held can be more or less than the weight, by format and
  metadata: a ZIP of 1,000-byte names holds about 1.7 MiB per MiB weighed, member objects included,
  so about 110 MiB at the default.
- **`listing_limits.max_decoded_bytes`**, default 4 GiB, caps what one listing decodes before you
  read anything: listing a `.tar.gz` decodes all of it. For an archive that holds archives, such as
  a `.pkg`'s payloads or a `.deb`'s tars, it caps all of them together. Member data you read doesn't
  count. It costs the decoding itself: measured with the standard library's decoders on 4 cores,
  gzip about 110-145 MiB/s, xz 55-65 MiB/s and bzip2 23-26 MiB/s, so about 30 s, 70 s and 3 minutes
  at the default. A ZIP read from a pipe counts much less, about 4 KiB per compressed member it
  passes over, the start it keeps in case the member is a link. A solid 7z counts its folder up to
  the last symlink whose target the listing reads; `read_link_targets=False` skips that.
- **`decoder_limits.max_decoder_memory`**, default 2 GiB, caps the memory an archive can ask a
  decoder for, and the memory of rapidgzip's process for gzip, zlib and DEFLATE. It costs the memory
  itself. Detection's trial decodes are held to the same cap. A stream whose decoder is over it is
  reported as the bare compressed format (a `.tar.zst` as `.zst`), with the diagnostic
  `DETECTION_DECODER_LIMITED`, and the read refuses the same decoder.
- **`decoder_limits.max_key_derivation_rounds`**, default 2^25, caps the password-hashing work per
  open archive. It costs 0.2-0.7 µs per round, 7-25 s at the default.
- **`decoder_limits.max_ppmd_held_input`**, default 16 MiB, caps the largest PPMd member
  that's held and handed to the decoder whole. A larger one is fed in pieces, which
  `process_isolation` keeps in a child process. It costs up to twice the limit in memory
  while a PPMd member decodes, 32 MiB at the default. With archivey-speedups installed nothing is
  held, so the limit isn't used.
- **`spool_limits.max_bytes`**, default 1 GiB, caps the temporary disk space for RAR archives.
  `unrar` and `unar` need the archive as a file. Each `unrar` read of a member of an archive that
  is not solid copies that member's packed bytes into a small RAR file (mode 0600, removed when
  the member stream closes; for a header-encrypted archive it holds the member's decrypted header,
  but not its name). A pass over such an archive copies its compressed members in batches of up
  to 64 MiB of packed bytes, one file per batch, made when one of its members is read and removed when the pass
  moves to the next batch; reading one member of a batch decodes the members before it in that batch. A solid
  member's read copies its solid stream up to it into one such file
  per stream, grown by later reads and removed when the reader closes. With `unrar` 7.00 or later, a
  copy from a stream source over 64 MiB or over what the limit has room for, and a pass over a solid
  RAR from a stream source that would otherwise take several runs or a whole copy over the limit,
  are written as RAR volumes instead, one on disk at a time (16 MiB, or half the limit). A RAR read
  from a pipe is always written that way. Otherwise a
  pass over a solid RAR copies whole solid streams a few at a time, up to 64 MiB of packed bytes or
  one larger stream, or the whole archive when that would be one run, a member has an unknown
  compression version, a volume is missing, or a RAR 1.5-4 member passes 4 GiB. A RAR opened from a
  file object is copied whole for `unar`, and so are volumes archivey can't link into its temporary
  folder and, for `unar`, an archive with data before it. A pass over a solid RAR also keeps the
  members that later file copies repeat. It costs the disk space itself.

The costs were measured on one 2.8 GHz core.

??? note "Why 2^25 rounds?"
    An archive made by the usual tools costs, per password, 2^19 rounds for 7z, 2^18 for RAR3 (a
    fixed cost the archive does not choose), and 2^16 to 2^17 for RAR5. RAR5 asks for 2^15, and
    archivey runs that derivation two or three times: once for the password check, and once each
    for the key checksums are verified with and the key archivey decrypts with, when it needs
    them. A crafted 7z or RAR5 archive can ask for up to 2^24 rounds and repeat that work for each
    member. Two such 7z members use the whole default and a third is refused; one such RAR5
    member already goes over it. Each password you try costs the same work again.

Going over a limit raises `ResourceLimitError`.

These limits hold for each reader. When you find an archive inside another, open it with
`open_nested` on the reader you found it in, or pass that reader as `parent=` when you open a copy
yourself:

```python
with archivey.open_archive("upload.zip", config=config) as upload:
    ...
    with upload.open_nested("inner.zip") as inner:
        ...
    with archivey.open_archive(inner_copy, parent=upload) as inner:
        ...
```

`open_nested` reads the member in place. When the inner archive seeks back in a member that has to
be decoded, it keeps the decoded bytes, in memory and then in a temporary file, up to
`SpoolLimits.max_seek_bytes` for the whole nest; past that, a seek back decodes the member again.

The inner reader keeps every limit it would have on its own, and it joins the upload's nest: the
upload and every archive opened inside it, at any depth. The whole nest is then held to three
totals from the outermost reader's config:

- `ListingLimits.max_members`, counting the members of every level together.
- `DecoderLimits.max_ratio` times the size of the upload. Each reader counts the most it has decoded
  of its archive in one pass, so reading a member again adds nothing, while an archive inside an
  archive can't multiply the ratio at every level.
- `DecoderLimits.max_nest_decoded_bytes`, if you set it: a fixed amount of decoding work for the
  whole upload, whatever its size. It counts every byte decoded, again each time it is decoded
  again, including bytes decoded only to get past a member, and it never refills. It is off by
  default. On one thread, reads pass it by at most 64 KiB, however deep the nest goes. A forward
  seek, the start of a solid RAR, or a 7z header stored compressed decodes in one go: it is refused
  when it doesn't fit, but what the outer archives decode for it can bring the total to about twice
  the cap. In a member whose size is not known yet, a seek reads the gap in 64 KiB steps instead, so
  one that doesn't fit uses up the cap, as a read does. A cap set on an inner reader stops that
  reader's reads, but the outer readers decode for it up to their own cap.

Going over a total raises `ResourceLimitError`, and an extraction stops there. The parent can
already be closed, so you can extract an upload first and open what you find afterwards. With no
`config`, the inner reader uses its parent's; a config you give it can make the totals stricter,
never looser. A nest holds at most nine archives in a chain.

An archive opened without `parent=` starts a nest of its own, so one config can serve every request.
Archives that aren't inside each other, such as a batch read on several threads, share no total:
bound those by the upload size and the number of archives, and run the job in a process you can
stop, which also bounds time and memory. See the [archives inside the
upload](recipes.md#archives-inside-the-upload) recipe.

For files you didn't make, `ArchiveyConfig(formats=FormatPolicy.COMMON)` opens only the formats
people send today (ZIP, TAR, RAR, 7z, and gzip, bzip2, xz and zstd) and refuses ZIP members in the
methods only PKZIP 1.x and earlier wrote, so the readers and pure-Python decoders for everything
else never run on them ([Configuration](opening.md#configuration)). It narrows which code runs,
not how long it runs: a 7z member's BCJ2 filter and ZipCrypto still decode in Python, so a time
bound still needs a worker you can stop.

`ArchiveyConfig.UNTRUSTED` starts from that policy and adds the rest of the settings for
uploads: `DiagnosticPolicy.STRICT`, every native decoder in a child process, lower listing,
decoder and extraction limits, and rapidgzip off. The
[upload recipes](recipes.md#list-hash-and-test-an-upload) start from it and say what each
setting does.

If you know which formats you accept, a [`FormatPolicy`](opening.md#configuration) with an
`only=` list refuses the rest before any reader runs on them, including formats a later archivey
release adds and plugin formats that another library registers. An `exclude=` list refuses only
what it names, so a format added later opens. Both lists decide which reader runs, not
what detection reads: detection still looks for every format, within `detection_budget`, and that
can run the detection code of each plugin, registered or installed. To keep plugin code from running
at all, add `providers={"archivey"}`, which `FormatPolicy.COMMON` already has.

A [plugin package](adding-a-format.md#a-package-archivey-finds-by-itself) is found because it's
installed, with no call in your program. Its code is trusted like any other dependency's: archivey
can't confine it. Three settings decide whether it runs. `providers=` decides for one call.
`ARCHIVEY_PLUGIN_AUTOLOAD=0` turns the finding off for the whole process. And archivey runs only the
files that belong to the package, so another package can't pass for it by using the same import
name.

An optional package that's installed is used whenever a file needs it, even one installed system-wide
that your program doesn't depend on. If you'd rather a package didn't parse your input, for
example because of a bug reported against it, list it in the policy's
[`exclude_libraries=`](opening.md#configuration). Calls made with that config then neither decode
with the package nor import it, and `import archivey` alone doesn't import it either. To allow only
the packages you chose, and none that a later archivey release adds, list them in `only_libraries=`
instead. The package can still end up loaded in your program: by a call whose config allows it, by
your own code, or by a plugin that imports it without declaring it. Python itself may import
`compression.zstd`. The standard library's `zlib`, `bz2` and `lzma` can't be excluded; refuse the
formats that carry them with `only=` or `exclude=` instead.

Opening one part of a multi-volume set by path, such as `x.part1.rar` or `x.7z.001`, also reads
the other parts in the same folder. A part found that way that is a symbolic link is refused with
`OpenError`, so someone who can only add files to a shared folder can't link a planted part to a
file you can read and they can't. That check runs once, when the parts are found, and the parts are
opened by name later, so it doesn't stop someone who swaps a part for a link in between. A hard link
also gets past it, and some systems, macOS among them, let any user make one. If others can write to
the folder, set `ArchiveyConfig(discover_volumes=False)`: a path is then read as the one file it
names, and you pass a set's volumes as a list.

For archives from strangers, the default `policy="strict"` refuses or rewrites every kind of unsafe
member archivey knows of. The [policy
table](extracting.md#what-each-policy-does-with-unusual-members) on the Extracting page shows what
each policy does. Untrusted archives should be extracted into an empty folder that nothing else
uses, so you can check what came out before moving it anywhere else.

## Known attacks on other archive tools

Archivey's test suite replays published vulnerabilities of other archive readers that could also
apply to it: path traversal, link and hard link escapes, header parsing bugs, decompression bombs,
structures built to make a reader hang, member names that drive the terminal, and permissions that
leave extracted files writable by others. They come from GNU tar, libarchive, Info-ZIP, 7-Zip,
unrar and WinRAR, py7zr, rarfile, Apache Commons Compress, the Rust `zip` crate, and Python's
`tarfile` and `zipfile`.
Each test builds the archive the advisory describes and checks that archivey refuses it, keeps it
inside the destination, ends it with a typed error rather than a hang, or reads it as the format
defines without allocating more than the archive's size pays for. The decompression libraries
archivey calls have published bugs too: in brotli, zlib, CPython's decompressors and pyppmd. Those
bugs are the libraries' to fix, so the tests for them check archivey's side: how much output one
call may produce, that a decoder that failed is not called again, which decoders run in a child
process, and that archivey's own CRC-32 combining ends for any length. Each test names the advisory
it replays:

- [`tests/test_cve_regressions.py`](https://github.com/archivey-dev/archivey/blob/main/tests/test_cve_regressions.py)
- [`tests/test_cve_regressions_7z_rar.py`](https://github.com/archivey-dev/archivey/blob/main/tests/test_cve_regressions_7z_rar.py)
- [`tests/test_cve_regressions_libarchive.py`](https://github.com/archivey-dev/archivey/blob/main/tests/test_cve_regressions_libarchive.py)
- [`tests/test_cve_regressions_codecs.py`](https://github.com/archivey-dev/archivey/blob/main/tests/test_cve_regressions_codecs.py)
- [`tests/test_cve_regressions_zip2.py`](https://github.com/archivey-dev/archivey/blob/main/tests/test_cve_regressions_zip2.py)
- [`tests/test_cve_parsing.py`](https://github.com/archivey-dev/archivey/blob/main/tests/test_cve_parsing.py)

## Reporting a vulnerability

Please report security problems privately through
[GitHub's private vulnerability reporting](https://github.com/archivey-dev/archivey/security/advisories/new),
not in a public issue. [SECURITY.md](https://github.com/archivey-dev/archivey/blob/main/SECURITY.md) says
what's in scope and what happens after you report. The limits on this page are known and accepted.
If you find one that does more harm than this page describes, please report it.
