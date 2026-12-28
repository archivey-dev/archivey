# Format and topic handbook

Living pages, rewritten in place: what archivey does for one format, or for one
cross-cutting topic, and why. Read the page for the format or topic you are changing.
The **Guarantees** of these pages, the promises in `docs/` and the tests are the
contract.

**Create a page when a change needs one**, not before: `dev-docs/formats/<format>.md` or
`dev-docs/topics/<topic>.md`, **in that same PR**. Do not add empty pages or directories.
For a format or topic that has no page yet, point briefs at
[`code-map.md`](../code-map.md), the threat model, and the best ADR or investigation.

## The pages

Formats:

- [`zip.md`](zip.md) — the first page, and the worked example for the shape below.
- [`rar.md`](rar.md) — the only format whose read path runs an external program.
- [`7z.md`](7z.md) — the format whose header is a decode program.
- [`tar.md`](tar.md) — no index, archivey's own header walker, and how archivey decides
  why a walk ended.
- [`iso.md`](iso.md) — ISO 9660, UDF and raw CD images, read by archivey's own parser in
  `archivey-disk-images`.
- [`squashfs.md`](squashfs.md) — a compressed filesystem image, its index after the
  data, its blocks decoded by archivey's codecs.
- [`cpio.md`](cpio.md) — initramfs and RPM payloads, four header variants, and hard
  links whose data, in newc and crc, comes with the last name.
- [`ar.md`](ar.md) — static libraries and `.deb`, read by
  `archivey-package-formats`.
- [`arj.md`](arj.md) — ARJ archives: methods 0 to 4 (1 to 3 share LHA's decoder),
  Unix links, garbled and split members refused.
- [`zoo.md`](zoo.md) — Zoo archives: a chain of directory entries, stored, LZW and LZH
  members, generations and deleted members.
- [`lha.md`](lha.md) — LHA and LZH archives: header levels 0 to 3, stored members and
  the static-Huffman LZ77 methods, with archivey's own decoder.
- [`cab.md`](cab.md) — Microsoft cabinets: stored, MSZIP and LZX folders, with
  archivey's own LZX decoder.
- [`deb.md`](deb.md) — Debian packages: an ar layer, and two tars read through the
  nested-archive hook.
- [`xar.md`](xar.md) — XAR and macOS `.pkg`: a zlib-compressed XML index, read with
  expat, and per-file encoded data.
- [`makeself.md`](makeself.md) — makeself `.run` installers: a shell header parsed, never
  run, then one or more compressed TARs.
- [`rpm.md`](rpm.md) — RPM packages: the file list from the header, the data from a
  CPIO payload in newc or the stripped form.
- [`dmg.md`](dmg.md) — macOS disk images: the runs of a UDIF file as a virtual disk, the
  partitions on it, and the HFS+ and APFS volumes they hold.
- [`single-file.md`](single-file.md) — the stream codecs as one-member archives, with a
  page per codec: [gzip](gzip.md), [bzip2](bzip2.md), [bzip3](bzip3.md), [xz, lzip and LZMA
  Alone](xz.md), [zstd and LZ4](zstd-lz4.md), [Brotli](brotli.md), [`.Z`](unix-compress.md),
  [uuencode and base64](uu-base64.md).
- [`directory.md`](directory.md) — a live tree behind the archive API, read at walk time
  and again at open.

Topics, on opening and reading:

- [`detection.md`](../topics/detection.md) — how a source's format is decided, in what
  order, and at what cost.
- [`format-support.md`](../topics/format-support.md) — what an install can read, what
  `format=` takes, and what a `FormatPolicy` decides.
- [`access-modes.md`](../topics/access-modes.md) — the three ways to read, what archivey
  does with a source, and the cost receipt.
- [`reading-members.md`](../topics/reading-members.md) — opening an archive, listing and
  finding members, links, and passes.
- [`member-model.md`](../topics/member-model.md) — `ArchiveMember`, `ArchiveInfo` and
  `ArchiveFormat`: what each field promises, and when a member is final.
- [`member-streams.md`](../topics/member-streams.md) — reading bytes: damage, short
  reads, checksums and what an error leaves behind.
- [`passwords.md`](../topics/passwords.md) — where a password comes from, when it is
  tried, and what a wrong one raises.
- [`volumes.md`](../topics/volumes.md) — archives in several files, found or listed.
- [`nested-archives.md`](../topics/nested-archives.md) — an archive opened inside
  another, and the limits they share.
- [`prefixed-archives.md`](../topics/prefixed-archives.md) — archives that do not start
  at byte 0.
- [`concurrency.md`](../topics/concurrency.md) — threads, passes, closing and the
  caller's own functions.
- [`remote-archives.md`](../topics/remote-archives.md) — archives read by range through
  fsspec, and an archive shown as an fsspec file system.

Topics, on safety and damage:

- [`extraction.md`](../topics/extraction.md) — writing to disk: the checks no option
  turns off, the policies, links, and the report.
- [`limits.md`](../topics/limits.md) — every limit and the config object, and what a
  limit counts.
- [`errors.md`](../topics/errors.md) — what to catch, what an error carries, and how
  wrong arguments are refused.
- [`diagnostics.md`](../topics/diagnostics.md) — what archivey reports without raising,
  how a policy decides, and what every report carries.
- [`verification.md`](../topics/verification.md) — what `verified` and `verifiable`
  mean, which check raises them in each format, and how `verify()` and `verify_all()`
  behave.
- [`salvage.md`](../topics/salvage.md) — reading past damage on request: what is
  searched, and how a found member is marked.
- [`salvage-segments.md`](../topics/salvage-segments.md) — how salvage mode goes on past
  damage inside a compressed stream.
- [`writing.md`](../topics/writing.md) — writing ZIP, TAR and compressed files: what is
  promised when a write fails, and what each format can't hold.
- [`process-isolation.md`](../topics/process-isolation.md) — which native decoders run
  in a child process, how the children are reused, and what a caller sees when one dies.

Topics, on the inside of the library:

- [`stream-ownership.md`](../topics/stream-ownership.md) — which wrapper closes its
  inner.
- [`seeking.md`](../topics/seeking.md) — seek points, seek indexes and the accelerator.
- [`exception-handlers.md`](../topics/exception-handlers.md) — when a blind
  `except Exception` is right in `src/`, and which shape it takes.
- [`decode-ahead.md`](../topics/decode-ahead.md) — the threads a pass can decode ahead
  on (`decode_threads`): what they may touch, and how errors stay the same.
- [`codec-kernels.md`](../topics/codec-kernels.md) — the archivey-speedups Rust kernels,
  their Python twins with the same API, and the one switch that picks between them.
- [`logging.md`](../topics/logging.md) — the `archivey` loggers, and how a diagnostic
  becomes a log record.

Topics, on packages, the command and the project:

- [`packaging.md`](../topics/packaging.md) — what an install brings, what a missing or
  turned-off package does, and what can be imported.
- [`plugin-packages.md`](../topics/plugin-packages.md) — how formats and plugin packages
  are found, and whose code runs.
- [`plugin-interface.md`](../topics/plugin-interface.md) — what a reader or codec
  written on `archivey.formats` declares, and what archivey does for it.
- [`cli.md`](../topics/cli.md) — the `archivey` command: exit codes, where `extract`
  puts the files, and text from outside.
- [`testing.md`](../topics/testing.md) — what the test suite must cover, layer by layer.
- [`docs-site.md`](../topics/docs-site.md) — the rules and checks of the user docs site.

## Format page structure

Settled by writing [`zip.md`](zip.md) first and taking the shape the material actually
had. Sections are numbered so a brief can cite `zip.md` §2.3.

| Section | Holds |
| --- | --- |
| **At a glance** | Support, costs, dependencies, refusals. Also **anything a reader would reasonably expect and will not find** — a capability the user docs imply, a guarantee the code does not actually enforce, an optimization the shape of the format suggests and nobody built. State it as behaviour ("we do Y") |
| **Guarantees** | Unnumbered, so §1-§9 keep their numbers. What callers may rely on, one row per rule, each with why it is worth keeping (a "Why" column). Everything else on the page is current behaviour. Every page has it, or points at the page that does (a codec's page points at [`single-file.md`](single-file.md#guarantees)); [`ar.md`](ar.md) was the first. Rules for this section follow the table |
| **1. Shape** | The two to four structural properties that generate everything else, each with its consequences attached in the same breath. Not a spec reproduction; the altitude specs skip |
| **2. The pipeline here** | Fixed subsections — identify · open and list · member data · extract · write. Each says *who does the work*, *what is format-specific rather than general*, and *what is refused*. "Nothing here is format-specific" is a legitimate and useful answer. Member-metadata mapping lives under *open and list*. A stage that hands work to a **separate process** answers a fourth question — *what crosses the boundary*, in both directions — because none of the first three reach it: [`rar.md`](rar.md) §2.3 is argv construction one way and an exit code plus a byte count the other, and that is the page |
| **3. In the wild** | Variants, producers and what they get wrong, files that are secretly this format, corpus evidence with its provenance |
| **4. Threat surface** | Format-specific attack surface only; link the [`threat-model.md`](../threat-model.md) property or non-guarantee section |
| **5. Sharp edges** | *Symptoms someone observes*, each tagged **format** (inherent) / **library** (upstream or replace the library) / **archivey** (ours), so a reader can stop thinking about what they cannot fix. Details and fix plans stay behind the register link. **One table, not two**: a reader arrives with a symptom and does not yet know whether it is a bug or the format, so the tag sorts each row after they have found it rather than making them pick the right list first |
| **6. Decisions** | Choice → why → rejected alternative. Light bullets, not ADRs |
| **7. Open questions** | What we do not know and cannot settle by reading the code — each with what it would change and what would answer it. When there is nothing honest to put in it, keep the heading with one line saying none are open, so the numbers of §8 and §9 stay what briefs cite |
| **8. Verify** | The command that runs this format's tests, and how to build or regenerate its fixtures. No list of the tests that pin each claim: tests are found by their folder and file name |
| **9. References** | External spec sections *with numbers*, our investigations, upstream issues |

Three kinds of information, three homes. A **guarantee** is the smallest useful
statement of a rule ("a BSD name over 64 KiB raises `CorruptionError` before its bytes
are read") and goes in Guarantees. The **decision** behind it (the bound is structural,
so it is a constant) goes in §6. A **concrete case** (a fixture declaring a 65,537-byte
name) is a test. So:

- **A row only for a promise.** Keep a row when a reasonable caller could build on the
  behaviour and changing it should need a conscious compatibility decision.
- **Every row says why, on its own.** The Why column says why the behaviour is worth
  keeping, in a sentence a maintainer can judge without the discussion that set it. A
  format fact shows only that the behaviour is possible or valid; say why callers need
  it. Link §6, a DR or a §9 reference when the reasoning needs more.
- **Authority in the PR, reasons on the page.** The PR that adds or changes a row shows
  who or what made it a promise (CONTRIBUTING §"Show the basis for a guarantee"): a
  ruling, a shared contract, or a promise already in `docs/`. A format property alone is
  not one. When a spec is retired, its requirements are not authority for a row: a row
  whose only source was that spec needs a maintainer ruling first. A merged PR counts
  when its body stated the rule as a decision the maintainer made or accepted; spec text
  that the PR only added does not. Who ruled and which
  retired spec row a row replaces stay in the PR and the commit history, not the page.
  For a consequential or surprising ruling, §6 may add a short reference such as
  "(PR #2062, 2026-12-12)"; its explanation must still stand without it.
- **§6 for reasoning that needs more than a sentence**: competing readings, trade-offs,
  rejected alternatives, and when to reconsider. A simple reason in the table is not
  repeated there. The page explains the design as it stands; the history explains how
  it got there.
- **Short rows; exact rules behind a link when they interact.** State each guarantee
  briefly enough that a caller can understand it on its own. When several conditions or
  exceptions interact, link the row to a named subsection that holds the exact rules,
  and label that subsection as part of the guarantee
  ([`deb.md`](deb.md) "Separation rules" is the worked example). The page's Guarantees
  introduction says that the rows and the rules they link to by name form the contract;
  a link to a section for its reasoning does not make that section binding. Keep each
  rule in one place, explain consequential choices where the page records decisions,
  and put individual cases in tests. A simple guarantee needs no separate subsection.
- **One authoritative description of each detailed rule.** The test: a change in
  behaviour should need an edit to exactly one description of the rule it changes. A
  rationale may summarize a rule to explain it, and should point at the rule by name or
  number, but it never lists all of the rule's conditions and exceptions again. If a
  change to one rule would need edits in two places on the page, merge them before
  adding more. This is how to check that moving a spec to a page lowered the cost of
  keeping it true.
- **No copies of shared guarantees.** A format page inherits what every reader promises
  and lists only its own additions and departures.
- **No scenario inventories.** Another fixture for the same rule is a test, not a row.
- **Keep the scope words.** A row that condenses a requirement keeps its qualifiers:
  which reads (a file, a streaming read of a file, a pipe), which member types, which
  inputs (complete or cut short). For each row, find its strongest reasonable reading
  and the existing test most likely to contradict it, from a file and from a pipe where
  the format reads both, and narrow the row until no test does.
- **One home, and every restatement follows it.** When a row changes, search for the
  rule's key words and their synonyms (other pages, the page's own §2 and §5,
  `dev-docs/invariants.md`, docstrings) and update or point each restatement in the
  same PR.

Moving spec requirements to a page (the specs and the last open deltas are gone, so this
is for a pull request opened before that):

- **Map every requirement and scenario** in the PR body to a row, a test, or a drop, and
  say why for each drop.
- **Dropping is a decision too.** A requirement that becomes current behaviour, neither
  a row nor a test-backed case of a row, needs the maintainer's ruling, as a new row
  does. A requirement that copies a shared rule, or is one case of another row, needs
  none. **For the specs shared by all formats, one ruling covers the internals**
  (maintainer, 2026-12-24, option picked on a decision card): outside behaviour a user
  would actually depend on stays a guarantee, and how the code works becomes plain
  description on the page. The PR body still lists each requirement that was downgraded,
  so the maintainer can object to one.
- **Group rows when there are several topics**, under a bold label per topic, so a
  reader finds the right rows as the section grows.
- **§6 attributions already on a page** (a name and a date in brackets) stay until
  that §6 is next rewritten; new rows and §6 entries follow the rule above.

Four rules the shape depends on:

- **Never separate a structural fact from its consequence.** The strongest grouping force
  in the ZIP material was causal — one property generated eight downstream behaviours. A
  separate "consequences" section breaks the chain and makes the reader re-derive it.
- **No performance numbers.** They are the most volatile thing on the page and they rot
  into a fourth disagreeing source. Verify carries the command instead.
- **Behaviour here, status behind the link.** The page says what a caller sees and how
  fixable it is; `known-issues.md` keeps live defects, and the format's threat surface
  links the `threat-model.md` design.
- **State the rule, not the tests that pin it.** A page names no test paths or test
  names, in §8 or anywhere else: tests are found by their folder and file name, so a list
  is a second copy that drifts. This replaces the test links that step 1 of
  [`discussions/2026-09-specs-to-handbook-and-tests.md`](../discussions/2026-09-specs-to-handbook-and-tests.md)
  asked for.

Stream formats (brotli, lzma, …) get one page each and may need a different shape; take
this as the starting point, not a template to satisfy.

## Topic pages

Topic pages are **not** format pages with the nouns swapped, and
[`prefixed-archives.md`](../topics/prefixed-archives.md) — written alongside `zip.md` and
shaped by it — came out looser: shapes in the wild, the mechanism and its tiers, the cost
argument, *where the formats differ*, sharp edges, decisions, references. Take the
conventions rather than the section list: the where-it-lives tags, no performance
numbers, status behind the register link. Every topic page opens with an **In one
minute** paragraph in plain words, for a reader who lands there cold, and links the
[internals guide](../guide/README.md) page that sets it in context.

The split that matters is the same one in both directions. **A format page keeps what the
format's own structure decides; the topic page keeps the shared machinery.** For prefixed
archives that put the cue set, the scan bound, the budget tiers and the validation argument
on the topic page, and left ZIP with its needle, its validator and its two offset
conventions — because those follow from ZIP locating itself from the end, and no other
format has them.

A topic page may name format behaviour freely where that is what explains the mechanism;
what it must not do is restate a format page or a register. The reverse is also true — a
format page links the topic and keeps the residue, which is why the pipeline subsections in
§2 are where those links naturally sit.

**Docs with code:** if a PR makes a handbook or published-doc **claim false**, update that
page in the **same PR**. Do not mint a new ADR or OpenSpec essay just to record the
change of mind.
