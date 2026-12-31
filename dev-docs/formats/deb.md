# Debian packages

Current maintainer truth for `.deb` (and `.udeb`, `.ddeb`) packages. A package is an ar
archive of three members; archivey lists it as the files it installs, with the control
files under `DEBIAN/`, the tree `dpkg-deb -R` unpacks. The reader is written against
`archivey.formats` and ships in
[`archivey-package-formats`](../../packages/archivey-package-formats/README.md), as
RPM's does ([RPM](rpm.md) says what archivey itself keeps). It is the first user of the
nested-archive hook (`ForwardStream.take` and `ReaderContext.open_nested`): it reads
both tars with archivey's own TAR reader, in the one forward pass.

## At a glance

| | |
| --- | --- |
| Read | Yes. `archivey_package_formats/deb.py`, a `DebHandler` (`SequentialFormatHandler`) and a `DebReader` (`SequentialReader`), named by the package's `archivey-manifest.toml` |
| Write | **Not shipped.** archivey writes ZIP, TAR and some single-file formats ([`topics/writing.md`](../topics/writing.md)) |
| Source | A file, a stream that can seek, or a pipe (`open_pipe()`) |
| Listing cost | `REQUIRES_DECOMPRESSION`: listing reads both tars (`is_solid=True`) |
| Access cost | `SOLID`: a member is reached by walking the package, and its tar, from the start |
| Dependencies | archivey. Nothing more for xz, gzip, bzip2 and LZMA tars; a Zstandard tar needs what a `.zst` file needs |
| Encryption | None |
| Checksums | MD5 per installed file, from `DEBIAN/md5sums`, in `member.hashes` and checked on a full read |
| Name encoding | Bytes, as TAR's: UTF-8 first, then `fallback_encoding`, then escaped |
| Refuses | A format version other than 2.x (`UnsupportedFeatureError`); a member other than `_*` before the data tar, a data-tar member in `DEBIAN/`, or a control-tar member outside it (`CorruptionError`) |
| Contract | [Guarantees](#guarantees) below, with the tests in §8 |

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
TAR reader promise for their own bytes. The tests in the file §8 names explore each
row's cases.

**Reading a package**

| Guarantee | Why |
| --- | --- |
| A package lists as the files it installs: the data tar's members under their own names and the control tar's under `DEBIAN/`. `debian-binary` is not listed | This is the tree `dpkg-deb -R` unpacks, so a caller sees what the package installs and the scripts it runs in one listing, without opening a tar inside an ar by hand |
| A package can be read forward-only: from a file, a seekable stream or a pipe (`open_pipe()`). This promises the capability, not that every operation makes exactly one pass | Packages come from mirrors and build steps as streams. The control tar comes before the data tar (§1), so nothing later in the file is needed to list an earlier member |
| `format="ar"` reads the ar layer instead: every ar member as stored, which is `debian-binary`, the two tars, and any `_` or trailing member | A caller who wants a tar whole, to hand to another tool, can have it. An explicit `format=` is the caller's override of detection |
| Reading a package needs what its tars' compression needs, and nothing more. For the tar names in §1 that is no optional dependency for xz, gzip, bzip2 and LZMA, and what a `.zst` file needs for Zstandard | The deb reader has no decoder of its own. It reads the ar layer, which ships in the same package as this reader, and opens each tar with the decoders archivey uses for the same tar as a file. So a package cannot need an install that a `.tar.xz` or `.tar.zst` beside it would not |
| `ArchiveInfo.format_version` is the version in `debian-binary` (`"2.0"` for every package `dpkg-deb` writes today) | It is the format's own version field, so a caller can report it without reading the member that the listing hides |
| After a complete listing (`members()`) or a complete pass over the members, `ArchiveInfo.extra` has `deb.package`, `deb.version` and `deb.architecture`, each for the field of that name when the control file's first paragraph has it, on any source. The keys appear as soon as the listing or pass has read the control tar. Before that, at the open for example, they may be absent | A caller can name the package without parsing `control`. Reading it at the open would decompress the control tar there, and an open does no expensive work (DR-15b) |

**Checksums**

| Guarantee | Why |
| --- | --- |
| Each data-tar `FILE` that `DEBIAN/md5sums` lists has that MD5 in `member.hashes[HashAlgorithm.MD5]`. A full read checks the data against it. A mismatch raises `CorruptionError`, at the point the shared rules for a failed check give (`recover_partial_data` decides whether the bytes are delivered first). A match sets `verified` to `Verification.CHECKSUM` | `md5sums` is the package's own record of its files, the one `dpkg --verify` checks. Bytes that differ from it must not pass as the file (DR-1) |
| An `md5sums` line whose digest is not 32 hex digits gives no digest and does not stop the file it names from being listed. That file's data is read unchecked, and the file has a `DIGEST_UNVERIFIABLE` diagnostic (once per member, so each copy of a name the data tar has twice gets one), so it does not look like a file `md5sums` never names. A valid line for the same file counts instead, before or after, and then nothing is reported. A line with no name, or for a file the data tar does not have, is ignored | `dpkg` does not read `md5sums` to unpack a package, so the package installs and its files are real. Only `dpkg --verify` reads the file later. A line that cannot be read says nothing about the file, so the file is neither refused nor reported as checked. Packages with such lines have been published, for example with SHA digests in place of MD5, and a caller who relies on the checksums must be able to tell that the package meant to give one (maintainer, review of #2076 and its project thread, 2026-12-14). `DIGEST_UNVERIFIABLE` is the code other formats use for a stored checksum archivey cannot check, and `STRICT` raises on it |

**Which packages and members are read**

| Guarantee | Why |
| --- | --- |
| A `debian-binary` whose first line does not end, or is not digits, a dot and digits with nothing around them, raises `CorruptionError` | `dpkg-deb` refuses such a package ("archive has invalid format version", "archive has no newlines in header"), so a package archivey reads is one `dpkg-deb` reads (DR-6) |
| A format version whose major number is not 2 raises `UnsupportedFeatureError` | `dpkg-deb` reads 2.x and refuses the rest. A later format is something archivey does not read, which is not damage (DR-4) |
| A package raises `CorruptionError` when the control tar does not follow `debian-binary`, or when a member whose name does not start with `_` sits before the data tar. With `format="deb"`, a file whose first member is not `debian-binary` raises `CorruptionError` too. Without it, such a file is not detected as a package and reads as ar (§2.1) | This is the order `dpkg-deb` requires, so a package archivey reads is one `dpkg-deb` reads (DR-6) |
| After `debian-binary`, ar members whose names start with `_` are skipped while the reader looks for the control and data tars, and ar members after the data tar are ignored. This is about which members are read as the package, not about where a pipe is left | `dpkg-deb` does the same: signing tools add `_` members (§1), and a listing must not show bytes as installed files that the installer never looks at |

**The two tars stay apart**

| Guarantee | Why |
| --- | --- |
| The control tree and the data tree stay separate, through symlinks and hard links too, for every selection of members a caller extracts and every overwrite policy. A package that would join them is refused. [Separation rules](#separation-rules) has the exact conditions | A caller who reads or extracts `DEBIAN/postinst` gets the control tar's file, and installed files stay installed files, also when only part of a package is extracted |
| A package that breaks a separation rule raises `CorruptionError` when the listing or iteration reaches the offending member: after the members before it are delivered, and before that member is listed. The members after it are not listed. The error has the member's name in `member_name`, and the link's target in `link_target` when a link's target is the cause | A caller keeps the earlier members and can say what stopped the walk (DR-2). Raising before the member is listed means extraction has not written it. The listing stops there instead of going on without that member, for the reasons in [Why the separation rules are what they are](#why-the-separation-rules-are-what-they-are) |

**Limits**

| Guarantee | Why |
| --- | --- |
| The work the separation checks do for a package counts against `ListingLimits.max_members`, so a package cannot make them do more work than the limit the caller set allows. Crossing the limit raises `ResourceLimitError` naming `max_members`. What one unit of work is belongs to how the checks are built, and may change with them (§2.2 says what is counted today) | The checks can cost far more than the member count shows: each later symlink can move every earlier one, so a small crafted tar asks for links times links resolutions. That cost needs a public limit a caller can set (DR-9) |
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
spaces (or `debian-binary/`), is exact magic at offset 0, 24 bytes long. ar's
`!<arch>\n` matches a package too, and the first magic that matches wins, so detection
tries a built-in signature before a shorter one at the same offset that it starts with
(`BackendRegistry.magic_entries`): deb's wins whatever order core's table lists them in.
The extensions are `.deb`, `.udeb` and `.ddeb`. An explicit `format="ar"`
still reads the ar layer.

### 2.2 Open and list

`DebReader.walk` checks the ar magic, reads `debian-binary` (its size counted against
`max_metadata_bytes` before the read, since `dpkg-deb` allocates whatever the header
gives; its first line must end and be digits, a dot and digits with nothing else, or the
open raises `CorruptionError`, as `dpkg-deb` refuses `2.zz`, `2.0 junk` and a version
with no line end; the major version must be 2: `dpkg-deb` reads 2.x and refuses others,
and the digits are compared as bytes, since `int()` refuses more than 4300 of them),
skips `_` members, and hands each tar to `open_nested` through `stream.take(size)`:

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
- **After the data tar nothing is read.** Members or other bytes there are not reported,
  though DR-3 asks for a report: `dpkg-deb` stops at the data tar and installs the
  package, signing tools append `_gpg` members there, and the walk reads a package
  forward from a pipe, where looking on would mean reading what follows it.
- **The two tars stay apart.** A member, a hard link or a symlink that would put
  something from one tar into the other's tree stops the walk with `CorruptionError`.
  [Separation rules](#separation-rules) below has the exact conditions, and [Why the
  separation rules are what they are](#why-the-separation-rules-are-what-they-are) the
  reasons. Open does not reach these members: it takes only the first walk step.
- **After the data tar** the walk stops, as `dpkg-deb` does: ar members after it are not
  parsed or listed. Their bytes may still be consumed from the source, since a pipe is
  read through a buffer.

On a seekable source each tar is read with random access. The first open after a listing
still decodes up to its member: the listing's inner reader is not kept, because that
would hold every member twice in memory for a caller that only lists (a deliberate
trade-off). From then on a member opened out of order is reached through the
compression's restart points. Up to two walks are kept for
this (`_IDLE_DATA_WALKS`), so reading `DEBIAN/` files between installed ones drops
neither.

Every inner span is yielded, in order, so the inner reader's member numbers match the
outer listing (`open_nested`'s contract), and the outer listing checks every name once.

#### Separation rules

**This subsection is part of the guarantee** "the control tree and the data tree stay
separate" ([Guarantees](#guarantees)): each numbered rule is a promise, and a change to
one needs the decision a Guarantees row needs. This is the one place that lists the
conditions. The subsection after it gives the reasons and is not part of the guarantee.
The tests explore each rule's cases.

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
resolution follows before it gives up (40 today, as Linux does), and the structures that
hold the symlinks and find which targets to resolve again. That the work is bounded by
`ListingLimits.max_members` is a guarantee of its own ([Guarantees](#guarantees),
Limits). The unit the work is counted in is not: it follows how the checks are built
("Why the separation rules are what they are" says what it is today).

#### Why the separation rules are what they are

Reasons, rejected alternatives and where each decision came from. This subsection
explains the numbered rules above and does not restate their conditions: read a rule
there, and its reason here. The timings and memory figures behind the limits are in
[`investigations/deb-separation-measurements.md`](../investigations/deb-separation-measurements.md).

**What goes wrong without them (rules 4 and 5).** A data `DEBIAN/control` or
`DEBIAN/postinst` would supersede the control tar's file of that name in the listing and
in extraction, a control member would land in the data tree under `sanitize_names`, and
a hard link would read the other tar's bytes. `dpkg-deb -R` (checked against 1.22.6,
`src/deb/extract.c`) refuses the same packages by another route: it unpacks the data tar
first, then `mkdir`s `DEBIAN` for the control tar with `DPKG_TAR_CREATE_DIR` and fails
with "unexpected pre-existing pathname" if any path is there. GNU tar refuses a `..`
name in either tar, and finds no data `DEBIAN/control` for a data hard link to point at.

**Paths are read as extraction writes them (rules 1 to 3).** The checks share their path
handling with extraction (`filters.extracted_top_segment` and
`filters.extracted_top_key`), so the reader and the extractor cannot disagree about
where a name lands. That makes the data side stricter than `dpkg-deb -R`, because GNU
tar on Linux writes these names byte for byte under a literal directory while another
OS or an extraction option does not:
- a backslash: `sanitize_names`, and Windows, read it as a separator;
- a drive root: extraction drops it on every OS;
- a trailing dot or space: `STRICT`, the default policy, trims it, and so does Win32;
- another case spelling: a case-insensitive filesystem (Windows, and macOS by default)
  makes it one directory with `DEBIAN/`, and extraction's collision key already treats
  it so. **A package whose data tar installs a `debian/` directory is refused.**

Each factor in [`design-rules.md`](../design-rules.md) §"When consistency and the
official tool disagree" points to refusing these: listing them would break the promise
that the control files are the control tar's (DR-5), the lenient reading would weaken
the check, and only a crafted package holds such a name. The control side is exact for
the reason rule 3 gives.

**Symlinks are followed (rules 6 and 7).** The maintainer's call, 2026-11-17, on a sweep
finding against #1531: refuse those symlinks too. Extraction writes a member through a
symlink the archive made, so `foo -> DEBIAN` then `foo/control` overwrote
`DEBIAN/control` under `overwrite="replace"`, and a read of `x -> DEBIAN/control`
returned the control file. This is stricter than `dpkg-deb -R`, where such a symlink
points at nothing when it is made. The rejected alternative was to leave symlinks alone
and narrow the promise to names and hard links: the bypass writes a control file on
disk. Reopen if a real package ships a data symlink into `DEBIAN`.

The target is checked two ways (rule 6) because two things resolve it: the filesystem,
which follows the tree, and a read of the symlink, which resolves it lexically
(`resolve_link_target_name`). `y -> a/b`, then `x -> y/../DEBIAN/control` passes the
first and fails the second, and the read returned the control file.

Core makes the checks for any reader that asks
(`ReaderContext.open_nested(under=, keep_out=)`, `internal/nested_borders.py`). Its
`LinkTree` keeps the symlinks in a trie of folded names and resolves a path one segment
at a time, following a bounded number of targets as Linux does.

**The later symlink is the one refused (rule 8).** `x -> y/DEBIAN/control` names a data
path until `y -> .` arrives. Checking again at the end of the data tar would be too
late, because extraction has already written `x`. As extraction's `LinkWatch` does, the
tree keeps a dependency index (`internal/dependency_index.py`, shared with `LinkWatch`)
of the paths each target's resolution looked up, so a new symlink resolves again only
the targets that looked up its path.

**The listing stops at the refused member.** Other refusals in archivey leave the
listing whole: a ZIP member with an unsafe name is listed, and only its own extraction
is refused. Here the listing ends at the member that breaks a rule, and the members
after it are not listed. Three reasons:

- **The refusal has to come from the listing.** Whether a member is safe depends on
  which other members the caller extracts, so a refusal at extraction time cannot cover
  every selection (rules 10 to 12). The listing is the one place every caller passes.
- **`dpkg-deb -R` refuses the whole package** in these cases, so a caller gets no
  member here that the official tool would have unpacked.
- **Going on would list a tree nobody built.** The alternative is to drop the refused
  member, list the rest as if it were absent, and raise at the end. The members after a
  dropped symlink would then resolve without it, to paths that neither the package's
  author nor `dpkg` meant. The checks would also have to stay right for every package
  with one or more members removed, in the code that guards the control scripts, for
  packages that no packaging tool writes.

The maintainer confirmed this on 2026-12-14 (review of the Guarantees section). Revisit
it if a real package turns up that these rules refuse.

**The work is capped (Guarantees, Limits), and counted today in path steps.** Each later
symlink can move every earlier one, so a crafted tar asks for links times links
resolutions. The maintainer's call on #1607 was a re-check with a work cap, following
`LinkWatch`, which bounds its rechecks by `ExtractionLimits.max_entries`. The unit here
is a path step and not a resolution as in `LinkWatch`: one resolution can follow many
symlinks, so counting resolutions would allow that many times the work. Any resolution,
not only a recheck, is charged for the steps it takes inside a target it follows
(review K5 on #1607): otherwise a few long targets that many short symlinks route
through cost their length again for each of them, from a tar that compresses to almost
nothing. The walk over a path's own segments is free, so `libfoo.so -> libfoo.so.1`
costs nothing. No real package comes near the limit, because a recheck happens only when
a later symlink sits on an earlier target's path.

**Every selection, not only the whole tar (rules 10 to 12).** A caller can extract a
subset of the members, so a verdict on the whole tar in order is not enough. Two review
findings on #1607 showed it:
- `y -> a/b`, then `y/`, then `y/z -> ../DEBIAN`, then `y/z/control` was listed, and
  `y/z/control` overwrote `DEBIAN/control` under `overwrite="replace"`. Which of a
  directory and a symlink at one path extraction keeps depends on the policy.
- The same tar without the directory, extracted with `members=` leaving `y` out:
  extraction makes `y` a directory for `y/z`, which then points at `DEBIAN`.

So the rules keep every path's meaning independent of the selection and the policy. A
symlink left out of a selection then leaves nothing at its path, and the kernel fails a
path through it rather than sending it elsewhere. Real packages have none of the refused
shapes: `dpkg-deb` builds the tar from a tree, and tar records a symlinked directory as
the symlink. A file or hard link at a symlink's path is allowed (rule 11) because it
replaces the symlink under every policy when both are extracted, but not when the file
is left out, so the symlink has to stay in the checks; a path through a file fails on
disk too.

The rejected alternative was to track each possible selection in its own tree and
refuse when any lands in `DEBIAN`. A selection is any subset, so the views multiply, and
nothing real needs them. To see a symlink over a directory that only a member's parent
made (`y/f`, then `y -> a/b`), the tree keeps a node for every directory and member
parent, not only for symlinks.

**A hard link to a symlink is a symlink (rule 9).** Extraction writes it as a symlink
with the same target text, read from the hard link's own directory (`extraction.py`
`_as_written`, as GNU tar does), so the tree records it as one (review K4 on #1607:
`q/h` linked to `a/b/x -> ../DEBIAN` left `q/h -> ../DEBIAN` on disk).

#### Damage

- A cut package raises `TruncatedError` from the ar layer, or what the TAR reader or
  the decompressor raises inside a tar. A cut that the TAR reader sees no error at
  (between two members, or in the zeros after the last one) raises `TruncatedError`
  once that tar's members are listed.
- A wrong MD5 raises `CorruptionError` when a read reaches the member's end.
- A malformed `md5sums` line gives no digest, and the file it names is reported as
  unchecked (Guarantees, Checksums). `dpkg --verify` is stricter: it stops on such a
  file.
- With `ArchiveyConfig(salvage=SalvageLimits())`, a damaged ar header after
  `debian-binary` starts the ar search (`dev-docs/formats/ar.md` §2.2): a found
  `control.tar*` or `data.tar*` is read, and each of its members is listed with
  `MEMBER_FOUND_BY_SCAN`. The tars themselves are read as they are.

### 2.3 Member data

Nothing deb-specific: `open_nested` hands each inner member's decoded stream through as
`MemberSpan.data`. Random access walks the package again from the start
(`AccessCost.SOLID`).

### 2.4 Extract

Nothing here is format-specific. The control files land in `DEBIAN/`, beside the
installed files, as `dpkg-deb -R` puts them. Extracting does not install: no script is
run.

### 2.5 Write

Not shipped.

## 3. In the wild

- **`dpkg-deb`** writes xz, gzip or Zstandard tars, by version and distribution, and has
  written bzip2 and LZMA ones. It writes ar names with no slash at the end.
- **Signing tools** add members: `dpkg-sig` a `_gpgbuilder` before the data tar, debsigs
  a `_gpgorigin`, others `_gpg` members after it (§1, §2.2).
- **Related packages** have the same layout under other names: `.udeb` for the Debian
  installer, `.ddeb` for Ubuntu's debug symbols.

## 4. Threat surface

Names, sizes and counts are archive-controlled, as in any format, and go through the
shared limits and extraction rules ([`threat-model.md`](../threat-model.md)). What is
deb's own is that two archives land in one tree:

- **The data tar must not write a control file,** by name, by hard link or through a
  symlink, whichever members the caller extracts and in whatever order
  ([Separation rules](#separation-rules)).
- **Checking that costs work** that a crafted tar can multiply, so it is capped
  (Guarantees, Limits).
- **`control` and `md5sums` are read into memory,** so they count toward
  `max_metadata_bytes` first (§2.2).
- **The MD5 checksums find damage and not an attacker,** who can write a new `md5sums`.

## 5. Sharp edges

| What you see | Where | More |
| --- | --- | --- |
| A package that installs a `debian/` directory is refused | **archivey** | It would meet `DEBIAN/` on a disk that ignores case ([Separation rules](#separation-rules) 2) |
| `extra` has no `deb.*` keys right after the open | **archivey** | The open reads one step; the listing reads `control` (§2.2) |
| Members after the data tar are not listed or reported | **archivey** | `dpkg-deb` stops there too (§2.2) |
| Listing takes as long as decompressing both tars | **format** | There is no index |
| A read out of order decodes from the start once more after a listing | **archivey** | Keeping the listing's reader would hold every member twice (§2.2) |
| A file has no checksum | **format** | `md5sums` is optional and written by the packager's tools |

## 6. Decisions

- **In a package of archivey's own, not in core,** as ar is
  ([ar's decision](ar.md#6-decisions)).
- **Refuse what would mix the two trees, at the listing.** The reasons and what was
  rejected are with the rules: [why](#why-the-separation-rules-are-what-they-are).
- **Stop at the data tar without looking on.** A report of what follows would mean
  reading past it from a pipe (§2.2).
- **The listing's reader is not kept,** at the cost of one more decode for a later read
  (§2.2).

## 7. Open questions

None are open.

## 8. Verify

```bash
./scripts/test.sh packages/archivey-package-formats/tests/test_{deb,nested_random_access}.py
```

`tests/fixtures/deb/make-archives.sh` builds the fixtures with `dpkg-deb` (xz, gzip and
zstd). The other compressions and the packages that must be refused are built in the
tests.

## 9. References

- `deb(5)`, and `src/deb/extract.c` of dpkg 1.22.6.
- [Measurements behind the work
  limit](../investigations/deb-separation-measurements.md).
