# Debian packages

Current maintainer truth for `.deb` (and `.udeb`, `.ddeb`) packages. A package is an ar
archive of three members; archivey lists it as the files it installs, with the control
files under `DEBIAN/`, the tree `dpkg-deb -R` unpacks. The reader is a built-in written
against `archivey.formats`, and the first user of the nested-archive hook
(`ForwardStream.take` and `ReaderContext.open_nested`): it reads both tars with archivey's
own TAR reader, in the one forward pass.

## At a glance

| | |
| --- | --- |
| Read | Yes. `internal/backends/deb_reader.py`, a `DebHandler` (`SequentialFormatHandler`) and a `DebReader` (`SequentialReader`), registered from core's format table before ar |
| Write | **Not shipped**, for any format ([writing design](../investigations/archive-writing-design.md)) |
| Source | A file, a stream that can seek, or a pipe (`pipe=True`) |
| Listing cost | `REQUIRES_DECOMPRESSION`: listing reads both tars (`is_solid=True`) |
| Access cost | `SOLID`: a member is reached by walking the package, and its tar, from the start |
| Core dependencies | None for xz, gzip, bzip2 and LZMA tars; a Zstandard tar needs what a `.zst` file needs |
| Encryption | None |
| Checksums | MD5 per installed file, from `DEBIAN/md5sums`, in `member.hashes` and checked on a full read |
| Name encoding | Bytes, as TAR's: UTF-8 first, then `fallback_encoding`, then escaped |
| Refuses | A format version other than 2.x (`UnsupportedFeatureError`); a member other than `_*` before the data tar, a data-tar member in `DEBIAN/`, or a control-tar member outside it (`CorruptionError`) |
| Contract | [Guarantees](#guarantees) below, with the tests in §4. No OpenSpec spec |

Not here, though a reader might look for it: the old pre-ar format (`0.939000`), signature
checking (a `_gpgorigin` member is skipped, not verified), `conffiles` and the other
control files beyond `control` and `md5sums` (listed, not parsed), and a `.deb` inside a
compression stream (detected as `deb.gz` and so on, as any sequential format is, but no
tool writes one).

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The contract is these rows and the exact rules a row links to by name: today
that is [Separation rules](#separation-rules) only. A link to a section for its
reasoning does not make that section binding, so the rest of §2.2, which holds the
longer reasoning and the rejected alternatives, describes how the reader behaves today
and may change, as does anything else on this page. Rows also promised in the public
docs (`docs/formats.md`, Debian packages) change only together with that page. Behaviour
every reader shares (the reader API, `format=` spellings, detection, limits, extraction
rules) is not repeated here, and neither is what the ar layer ([`ar.md`](ar.md)) and the
TAR reader promise for their own bytes. The tests in the file §4 names explore each
row's cases.

**Reading a package**

| Guarantee | Why |
| --- | --- |
| A package lists as the files it installs: the data tar's members under their own names and the control tar's under `DEBIAN/`. `debian-binary` is not listed | This is the tree `dpkg-deb -R` unpacks, so a caller sees what the package installs and the scripts it runs in one listing, without opening a tar inside an ar by hand |
| A package can be read forward-only: from a file, a seekable stream or a pipe (`pipe=True`). This promises the capability, not that every operation makes exactly one pass | Packages come from mirrors and build steps as streams. The control tar comes before the data tar (§1), so nothing later in the file is needed to list an earlier member |
| `format=ArchiveFormat.AR` reads the ar layer instead: every ar member as stored, which is `debian-binary`, the two tars, and any `_` or trailing member | A caller who wants a tar whole, to hand to another tool, can have it. An explicit `format=` is the caller's override of detection |
| For the tar names in §1, a tar compressed with xz, gzip, bzip2 or LZMA needs no optional dependency. A Zstandard tar needs what a `.zst` file needs | Packaging and build tools read packages and should not need an extra install for the compressions `dpkg-deb` wrote for years |
| `ArchiveInfo.format_version` is the version in `debian-binary` (`"2.0"` for every package `dpkg-deb` writes today) | It is the format's own version field, so a caller can report it without reading the member that the listing hides |
| Once the listing or an iteration has read the control tar, `ArchiveInfo.extra` has `deb.package`, `deb.version` and `deb.architecture`, each for the field of that name when the control file's first paragraph has it, on any source. Before that the keys may be absent | A caller can name the package without parsing `control`. Reading it at the open would decompress the control tar there, and an open does no expensive work (DR-15b) |

**Checksums**

| Guarantee | Why |
| --- | --- |
| Each data-tar `FILE` that `DEBIAN/md5sums` lists has that MD5 in `member.hashes[HashAlgorithm.MD5]`. A full read checks the data against it. A mismatch raises `CorruptionError`, at the point the shared rules for a failed check give (`recover_partial_data` decides whether the bytes are delivered first). A match sets `verified` to `Verification.CHECKSUM` | `md5sums` is the package's own record of its files, the one `dpkg --verify` checks. Bytes that differ from it must not pass as the file (DR-1) |
| An `md5sums` line that is not 32 hex digits and a name is ignored: it gives no digest and does not stop the file it names from being listed. A valid line for the same file still counts | `dpkg --verify` skips such a line too. A line that cannot be read says nothing about the file, so the file is neither refused nor reported as checked (DR-6) |

**Which packages and members are read**

| Guarantee | Why |
| --- | --- |
| A format version whose major number is not 2 raises `UnsupportedFeatureError` | `dpkg-deb` reads 2.x and refuses the rest. A later format is something archivey does not read, which is not damage (DR-4) |
| A package raises `CorruptionError` when the control tar does not follow `debian-binary`, or when a member whose name does not start with `_` sits before the data tar. With `format=ArchiveFormat.DEB`, a file whose first member is not `debian-binary` raises `CorruptionError` too. Without it, such a file is not detected as a package and reads as ar (§2.1) | This is the order `dpkg-deb` requires, so a package archivey reads is one `dpkg-deb` reads (DR-6) |
| After `debian-binary`, ar members whose names start with `_` are skipped while the reader looks for the control and data tars, and ar members after the data tar are ignored. This is about which members are read as the package, not about where a pipe is left | `dpkg-deb` does the same: signing tools add `_` members (§1), and a listing must not show bytes as installed files that the installer never looks at |

**The two tars stay apart**

| Guarantee | Why |
| --- | --- |
| The control tree and the data tree stay separate, through symlinks and hard links too, for every selection of members a caller extracts and every overwrite policy. A package that would join them is refused. [Separation rules](#separation-rules) has the exact conditions | A caller who reads or extracts `DEBIAN/postinst` gets the control tar's file, and installed files stay installed files, also when only part of a package is extracted |
| A package that breaks a separation rule raises `CorruptionError` when the listing or iteration reaches the offending member: after the members before it are delivered, and before that member is listed. The error has the member's name in `member_name`, and the link's target in `link_target` when a link's target is the cause | A caller keeps the earlier members and can say what stopped the walk (DR-2). Raising before the member is listed means extraction has not written it |

**Limits**

| Guarantee | Why |
| --- | --- |
| The path steps the symlink checks take inside a target they follow, and every step of resolving earlier targets again, count against `ListingLimits.max_members`. Crossing it raises `ResourceLimitError` naming `max_members` | Each later symlink can move every earlier one, so a small crafted tar asks for links times links resolutions. The cost needs a public limit a caller can set (DR-9, §2.2) |
| `debian-binary`, the control file and `md5sums` are held whole, and together count against `ListingLimits.max_metadata_bytes`. Each is checked by its declared size before it is read | Their sizes come from the package. A declared size must not decide how much memory a read takes before the limit applies (DR-9) |

## 1. Shape

- **An ar archive, in a fixed order.** `debian-binary` (`"2.0\n"`), then
  `control.tar[.gz|.xz|.zst]`, then `data.tar[.gz|.xz|.zst|.bz2|.lzma]`. `dpkg-deb`
  writes short names with no slash; GNU ar would end them with `/`, and both read.
- **Members starting with `_`** may sit between them: `dpkg-sig` adds `_gpgbuilder`, and
  debsigs `_gpgorigin`. `dpkg-deb` skips them.
- **The control tar comes first**, so `md5sums` is known before any data file: the walk
  can attach each file's digest when it lists it, with no second pass.

## 2. The pipeline here

### 2.1 Identify

The ar magic followed by the first member's name field, `debian-binary` padded with
spaces (or `debian-binary/`), is exact magic at offset 0, 24 bytes long. The deb module is
imported before ar's in `internal/backends/__init__.py`, because the first magic that
matches wins and ar's `!<arch>\n` matches a package too. The extensions are `.deb`,
`.udeb` and `.ddeb`. An explicit `format=ArchiveFormat.AR` still reads the ar layer.

### 2.2 Open and list

`DebReader.walk` checks the ar magic, reads `debian-binary` (its size counted against
`max_metadata_bytes` before the read, since `dpkg-deb` allocates whatever the header
gives; the major version must be 2: `dpkg-deb` reads 2.x and refuses others, and the
digits are compared as bytes, since `int()` refuses more than 4300 of them), skips `_`
members, and hands each tar to `open_nested` through `stream.take(size)`:

- **Control tar.** Each member is renamed under `DEBIAN/`; the tar's `./` root becomes
  `DEBIAN/` itself. `control` and `md5sums` are read whole as they pass (their size first
  charged with `ReaderContext.charge_metadata`, so they count against
  `max_metadata_bytes` with `debian-binary` and the members listed so far, once, on the
  listing walk; a walk started over to reach a member read out of order charges nothing,
  and the charge comes off when the listing ends), and the span is yielded with those
  bytes as its data. `control`'s first paragraph gives `extra["deb.package"]`,
  `["deb.version"]` and `["deb.architecture"]`; `md5sums` gives a name-to-digest map,
  read a line at a time, each entry charged as it is added: its name at the width
  CPython stores it (1, 2 or 4 bytes a character, so one emoji makes a long name four
  times its UTF-8 bytes), its digest and its share of the dict.
  Open takes only the first walk step (the control tar's `./`), so the `deb.*` keys are
  missing on every source until the listing or iteration reaches `control`.
- **Data tar.** Members keep their names (the tar's `./` root lists as `.`, as reading the
  tar alone gives). A `FILE` whose normalized name is in the map gets
  `hashes[HashAlgorithm.MD5]`, which the read path checks as it checks any listed digest.
  A hard link's target is normalized, so it names the member the listing has.
- **The two tars stay apart.** A data member that extracts to `DEBIAN` or under it
  raises `CorruptionError` naming the member (`member_name`), and so does a data hard
  link whose target does (`member_name` and `link_target`). A control member whose
  prefixed name extracts outside `DEBIAN/` (`../usr/x` lists as `DEBIAN/../usr/x`)
  raises the same way, and so does a control hard link whose prefixed target does. The
  listing and iteration raise when they reach the member, after the members before it;
  open does not reach it. Without the refusal, a data `DEBIAN/control` or
  `DEBIAN/postinst` would supersede the control tar's file of that name in the listing
  and in extraction, a control member would land in the data tree under
  `sanitize_names`, and a hard link would read the other tar's bytes.

  `dpkg-deb -R` (checked against 1.22.6, `src/deb/extract.c`) unpacks the data tar into
  the target directory first, then `mkdir`s `DEBIAN` for the control tar with
  `DPKG_TAR_CREATE_DIR` and fails with "unexpected pre-existing pathname" if any path
  exists there: a file, a directory, a symlink. GNU tar refuses a `..` name in either
  tar, and finds no data `DEBIAN/control` for a data hard link to point at.

  The tests share their path handling with extraction. `filters.extracted_top_segment`
  gives the first segment of the path a name can extract to: the root is dropped (a
  drive root too), `..` is resolved as `sanitize_names` resolves it, and both `/` and
  `\` separate segments. The control side compares that segment with `DEBIAN` exactly.
  The data side compares `filters.extracted_top_key`, the same segment folded as the
  extraction collision key folds a name (NFC, case-folded, a trailing dot or space
  trimmed), with the folded `DEBIAN`. The control side is not folded, because folding
  would accept a control `../debian/x`, which is a data path on Linux. Only the first
  segment counts: `usr/DEBIAN/x` and `debianx/x` are ordinary data names.

  **Data symlinks are followed too** (maintainer's call, 2026-11-17, on a sweep finding
  against #1531: "Refuse those symlinks too"). Extraction writes a member through a
  symlink the archive made, so `foo -> DEBIAN` then `foo/control` overwrote
  `DEBIAN/control` under `overwrite="replace"`, and a read of `x -> DEBIAN/control`
  returned the control file. Core makes these checks for any reader that asks
  (`ReaderContext.open_nested(under=, keep_out=)`, `internal/nested_borders.py`; the
  deb port, plugin plan step 0). Its `LinkTree` keeps the data tar's symlinks in a
  trie of folded names and resolves each path one segment at a time: `..` climbs, a
  segment that names a symlink is replaced by its target (from the symlink's directory,
  or from the root when the target is rooted), and at most 40 targets are followed, as
  Linux does. A data symlink whose target lands in `DEBIAN` is refused
  (`member_name` and `link_target`), and so is a member or a hard link target that lands
  there through an earlier symlink (`d -> .`, then `d/DEBIAN/control`).

  A later symlink can move an earlier one's target: `x -> y/DEBIAN/control` names a
  data path until `y -> .` arrives. As extraction's `LinkWatch` does, the tree keeps a
  dependency index (`internal/dependency_index.py`, shared with `LinkWatch`) of the
  paths each target's resolution looked up, and a new symlink resolves again only the
  targets that looked up its path. The new symlink, the one that completes the crossing,
  is refused: re-checking at the end of the data tar would be too late, because
  extraction has already written `x`. Each later symlink can move every earlier one, so
  a crafted tar makes this links x links resolutions; the path steps count against
  `ListingLimits.max_members` and the walk raises `ResourceLimitError` when they cross
  it (maintainer's call on #1607: a re-check with a work cap, following `LinkWatch`,
  which bounds its rechecks by `ExtractionLimits.max_entries`). The unit is a path step,
  not a resolution as in `LinkWatch`: one resolution here can follow 40 symlinks, so
  counting resolutions would allow 40 times the work. Since a symlink may not replace
  another, the hostile shape is N symlinks through `a0/a1/.../aR`, then `a0 -> .`,
  `a1 -> .` and so on. Measured on the tree alone at the default limit (2026-11-17):
  600 x 600 stops in 0.98 s (21.9 s with no limit), 1,000 x 1,000 in 2.9 s. 20,000
  ordinary `usr/lib` symlinks list in 0.26 s with no recheck. No real package comes
  near the limit: a recheck happens only when a later symlink sits on an earlier
  target's path.

  Any resolution, not only a recheck, is charged for the steps it takes inside a target
  it follows (review K5 on #1607). Each of 40 follows pushes the whole target it
  follows, and every symlink routed through it walks it again, so N short symlinks
  through 40 long ones cost N x 40 x K steps from a tar of N + 40 K segments, which xz
  shrinks to almost nothing: an 11 KB package listed for 49 s. The walk over a path's
  own segments stays free, so `libfoo.so -> libfoo.so.1` costs nothing and a symlink
  that follows `lib -> usr/lib` costs 2. Measured (2026-11-17, `reader.members()`,
  default limits): that 11 KB package is refused in 0.25 s; 100,000 symlinks that each
  follow `lib -> usr/lib` list in 11.8 s, most of it tar parsing, using 200,000 of the
  262,144 steps. The index still costs memory per recorded path step, which is linear in
  the stored target text: 50,000 symlinks through a 40-symlink route take 4.9 s and 293
  MiB before the cap stops the rechecks.

  This is stricter than `dpkg-deb -R`, which unpacks the data tar first, so there such a
  symlink points at nothing and `DEBIAN` is made after it only if nothing is there. The
  other option, leaving symlinks alone and narrowing "the two tars stay apart" to names
  and hard links, was rejected: the bypass writes a control file on disk. Reopen if a
  real package ships a data symlink into `DEBIAN`.

  **Every selection, not only the whole tar.** A caller can extract a subset of the
  members, so the tree's verdict has to hold for each subset. Two review findings on
  #1607 showed it did not:
  - K2: `y -> a/b`, then `y/`, then `y/z -> ../DEBIAN`, then `y/z/control` was listed,
    and `y/z/control` overwrote `DEBIAN/control` under `overwrite="replace"`. Which of
    a directory and a symlink at one path extraction keeps depends on the policy:
    `replace` keeps the second, and `skip` and `rename` keep the first (measured
    2026-11-17, file and pipe sources).
  - The same tar without the directory, extracted with `members=` leaving `y` out:
    extraction makes `y` a directory for `y/z`, which then points at `DEBIAN`, and
    `replace` wrote `y/z/control` into `DEBIAN/control`.

  So the reader keeps every path's meaning independent of the selection and the
  policy. It refuses a member under a symlink of the same tar (real packages have
  none: `dpkg-deb` builds the tar from a tree, and tar records a symlinked directory
  as the symlink), and it refuses a symlink at the path of a directory, a member's
  parent or another symlink, and a directory at a symlink's path. A symlink left out
  of a selection then leaves nothing at its path, and the kernel fails a path through
  it rather than sending it elsewhere. A file or hard link at a symlink's path
  replaces the symlink under every policy when both are extracted, but not when the
  file is left out, so the tree keeps the symlink; a path through a file fails on disk
  too. A symlink's target is checked twice: through the tree, as the filesystem
  follows it, and lexically from the symlink's directory, as a read of the symlink
  resolves it (`resolve_link_target_name`). `y -> a/b`, then `x -> y/../DEBIAN/control`
  is refused on the second: the read returned the control file.

  A hard link whose target is a symlink, through any number of hard links, extracts as
  a symlink with the same target text, read from the hard link's own directory
  (`extraction.py` `_as_written`, as GNU tar does). The tree records it as that
  symlink, through the same `add_symlink` and recheck path (review K4 on #1607: `q/h`
  linked to `a/b/x -> ../DEBIAN` left `q/h -> ../DEBIAN`, and `s -> .`, `h` linked to
  `s`, then `h/DEBIAN/postinst` wrote a maintainer script under the default policy).

  The other option was to track each view in its own tree and refuse when any lands
  in `DEBIAN`. A caller's selection is any subset, so the views multiply, and nothing
  real needs them. To see a symlink over a directory that only a member's parent made
  (`y/f`, then `y -> a/b`), the tree keeps a node for every directory and member
  parent, not only for symlinks: on 10,000 directories of 10 files each that costs 1.9
  MiB and 0.49 s against 0.35 s for the walk alone (the tree only, 2026-11-17).

  Some data names are refused that `dpkg-deb -R` unpacks, because GNU tar on Linux
  writes them byte for byte, under a literal directory:
  - `usr\..\DEBIAN/x`: `sanitize_names`, and Windows, read the backslashes as
    separators and put it in `DEBIAN/`.
  - `C:/DEBIAN/x`: extraction drops the drive root on every OS.
  - `DEBIAN./x` and `DEBIAN /x`: `STRICT`, the default policy, trims the dot or space,
    and so does Win32.
  - `debian/x`, and any other case spelling: a case-insensitive filesystem (Windows,
    and macOS by default) makes it one directory with `DEBIAN/`, and extraction's
    collision key already treats it so. **A package whose data tar installs a
    `debian/` directory is refused.**

  Each factor in [`design-rules.md`](../design-rules.md) §"When consistency and the
  official tool disagree" points to refusing these: listing them would break the
  promise that the control files are the control tar's (DR-5: one archive extracts the
  same way on every OS, or is refused everywhere), the lenient reading would weaken
  this check, and only a crafted package holds such a name.
- **After the data tar** the walk stops, as `dpkg-deb` does: trailing members and bytes
  are not read.

Every inner span is yielded, in order, so the inner reader's member numbers match the
outer listing (`open_nested`'s contract), and the outer listing checks every name once.

#### Separation rules

**This subsection is part of the guarantee** "the control tree and the data tree stay
separate" ([Guarantees](#guarantees)): each numbered rule is a promise, and a change to
one needs the decision a Guarantees row needs. The bullet "The two tars stay apart"
above gives the reasons, the rejected alternatives and the measurements, and is not part
of it. The tests explore each rule's cases.

How a path is read, for every rule below:

1. A member's path is read as extraction can write it: the root is dropped (a drive root
   too), `..` is resolved, and `/` and `\` both separate segments. Only the first
   segment of the result is compared with `DEBIAN`, so a data tar that holds
   `usr\..\DEBIAN/x` or `C:/DEBIAN/x` is refused.
2. The data side folds that segment and `DEBIAN` as the extraction collision key folds a
   name (NFC, case-folded, a trailing dot or space trimmed) before comparing, so a data
   tar that holds `debian/x`, `DEBIAN./x` or `DEBIAN /x` is refused. Rules 1 and 2 are
   stricter than `dpkg-deb -R`: one package extracts the same way on every OS or is
   refused on all of them (DR-5).
3. The control side compares the segment of the `DEBIAN/`-prefixed path with `DEBIAN`
   exactly, with no folding: folding would accept a control `../debian/x`, which is a
   data path on Linux.

What is refused by name:

4. A data-tar member whose path lands in `DEBIAN` or under it, and a data-tar hard link
   whose target does.
5. A control-tar member whose prefixed path lands outside `DEBIAN/`, and a control-tar
   hard link whose prefixed target does.

What is refused through the data tar's symlinks:

6. A data-tar symlink whose target lands in `DEBIAN`. The target is checked two ways,
   and either refuses it: followed through the data tar's symlinks made so far (from the
   symlink's directory, or from the root when the target is rooted), and read from the
   symlink's own directory with its `..` taken lexically and no symlink followed.
7. A data-tar member, or a hard link's target, whose path lands in `DEBIAN` after
   following the data tar's symlinks made so far.
8. When a later symlink moves an earlier symlink's target into `DEBIAN`, the later one
   is the member refused: it completes the crossing, and the earlier one may already be
   on disk.
9. A data-tar hard link whose target is a data-tar symlink, through any number of hard
   links, is checked as that symlink with the same target text at the hard link's own
   path, as extraction writes it.

What is refused so that rules 4 to 9 hold for every selection and overwrite policy
(which of two entries at one path survives depends on the policy, and a symlink left out
of a selection changes what a path through it means):

10. In the data tar: a member whose path passes through a data-tar symlink; a symlink at
    the path of a directory member, of a member's parent or of another symlink; and a
    directory member at a symlink's path. The later of the two members is the one
    refused.
11. A file or a hard link at a data-tar symlink's path is not refused, and the symlink
    stays in the checks.
12. In the control tar: a member under a control-tar symlink; a symlink at the path of a
    directory or of another symlink; and a directory at a symlink's path.

What stays readable:

13. Everything rules 4 to 12 do not name. Among the data names that list and read:
    `usr/DEBIAN/x` and `debianx/x` (only the first segment counts), a symlink into
    `usr/`, a symlink loop, and a symlink chain that stays outside `DEBIAN`. Refusing is
    for what would join the trees (DR-17).

Not part of the guarantee, and free to change: how many symlink targets one path
resolution follows before it gives up (40 today, as Linux does), the structures that
hold the symlinks and find which targets to resolve again, and the unit the work is
counted in. The bound on that work is a guarantee of its own ([Guarantees](#guarantees),
Limits).

### 2.3 Member data

Nothing deb-specific: `open_nested` hands each inner member's decoded stream through as
`MemberSpan.data`. Random access walks the package again from the start
(`AccessCost.SOLID`).

## 3. Damage

- A cut package raises `TruncatedError` from the ar layer, or what the TAR reader or
  the decompressor raises inside a tar.
- A wrong MD5 raises `CorruptionError` when a read reaches the member's end.
- A malformed `md5sums` line (not 32 hex digits, a space and a name) is skipped:
  `dpkg --verify` skips it too, and the file it would cover is then listed with no digest.
- With `ArchiveyConfig(salvage=SalvageLimits())`, a damaged ar header after
  `debian-binary` starts the ar search (`dev-docs/formats/ar.md` §2.2): a found
  `control.tar*` or `data.tar*` is read, and each of its members is listed with
  `MEMBER_FOUND_BY_SCAN`. The tars themselves are read as they are.

## 4. Tests

`tests/test_deb.py`: the `dpkg-deb` fixtures (`fixtures/deb/make-archives.sh`, xz, gzip
and zstd) from a file and a pipe, random access and seeking, detection and the raw ar
view, every compression `dpkg-deb` reads (built in the test), the MD5 checks, and each
refusal, among them the data-tar names in `DEBIAN/` that `dpkg-deb -R` refuses and
the `DEBIAN` names it accepts.
