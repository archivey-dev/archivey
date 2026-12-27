# Ideas

This page lists what we are thinking about for archivey beyond the work already in
progress. It is here so that users can see where the library may go, and so that
contributors can find something to work on.

**An idea is not a commitment.** Nothing here is scheduled unless its status says so.
Work that is committed has an OpenSpec change under `openspec/changes/`. Decided
out-of-scope items for v1 (async, in-place modification, and others) are in
`openspec/project.md` §"Deferred / out of scope (v1)". An idea leaves this page once it
is built or turned down; `git log -p dev-docs/IDEAS.md` has the old ones.

**To pick one up**, open a GitHub issue that names the idea and says how you would
approach it, before you write code. Most ideas here touch a contract, so the shape is
worth agreeing first. **To propose a new idea**, open an issue too. If it is accepted, it
is added here.

Each idea carries a status:

- *In progress*: a pull request or an OpenSpec change named with it carries the work.
- *Needs design*: we want it, but the shape is not settled. Start with a proposal.
- *Open idea*: worth doing if someone needs it. Not planned.

**Good first contribution** marks an idea that is small and self-contained.

## In progress

- **Parallel extraction.** An opt-in `decode_threads` setting decodes ahead on several
  cores: [PR 2357](https://github.com/archivey-dev/archivey/pull/2357), measured in
  [`investigations/parallel-extraction-2026-12.md`](investigations/parallel-extraction-2026-12.md).
- **Writing archives.** [PR 2384](https://github.com/archivey-dev/archivey/pull/2384)
  and
  [`investigations/archive-writing-design.md`](investigations/archive-writing-design.md).
  Two things belong in the first version, because both shape the API: reproducible
  output, and whether extended attributes, ACLs and owners are kept. A later step is to
  copy compressed data through unchanged when the source and the destination use the
  same codec and parameters.

## Reading

- **Decode RAR without `unrar`.** *Open idea (research).* Feed a minimal one-file RAR
  stream to libarchive's RAR decoder, as `rarfile` does. archivey already builds such a
  stream for `unrar` (`backends/rar/synthetic.py`), so the open part is the decoder. It
  could drop the `unrar` requirement for common cases, but RAR decode correctness is
  hard, and `unrar` stays the reference.
- **Let the Rust LZH decoder report where its input ended.** *Open idea.* Zoo refuses
  bytes left after a member's compressed data, so it decodes LZH in Python (about 10
  MB/s against 230, on 18 KB compressed 2.6 times), because archivey-speedups' `lzh`
  kernel does not say where it stopped. A property for that, passed on by the decoder
  child too, would give Zoo the kernel back, and would let LHA and ARJ, which ignore
  such bytes, make the same check.
- **Lazy `ArchiveMember` derivation.** *Needs design.* The one known lever for faster ZIP
  open-and-list (`benchmarks/RESULTS.md`), and for the per-member memory that
  `max_members` has to account for (about 1 KB per 7z member). Measure the target
  workload first (time to first page, one lookup, hashing everything) with
  `benchmarks/archive_workloads.py`; the 2026-12 numbers are in
  [`investigations/zip-listing-sharing-2026-12.md`](investigations/zip-listing-sharing-2026-12.md).
- **Pathlib-like navigation.** *Open idea.* An `ArchivePath` with `/`, `iterdir()`,
  `glob()` and `read_bytes()`, as `zipfile.Path` does.

## Extraction

- **Opt-in free-space check before extraction.** *Open idea.* **Good first contribution.**
  Sum the declared sizes of the selected members and compare against
  `shutil.disk_usage(dest).free`, failing before anything is written. Advisory only: it
  trusts declared sizes, so it is a convenience against honest mistakes, not a bomb
  defense. Skip it when the total cannot be known.
- **Configurable symlink extraction.** *Open idea.* What to do when a symlink member cannot
  be created as a symlink (FAT, Windows without the privilege). Today it fails that member.
  An option such as `copy` must not reintroduce a path escape.

## API

- **A stable plugin interface.** *Needs design.* Third-party formats and codecs plug in
  through the experimental `archivey.formats`
  ([Adding a format](../docs/adding-a-format.md)). Which of its names become stable, and
  what 1.0 promises for them, must be decided before 1.0, since it constrains how freely
  the reader contract can change.

## CLI

- **Read the archive from stdin in every verb.** *Open idea.* `archivey cat -` and
  `archivey hash -` read a piped archive, and the other verbs read one through
  `/dev/stdin` on Linux and macOS. They still refuse the `-` argument, and Windows has
  no `/dev/stdin`.
- **`--json` for `extract`.** *Open idea.* One object per member with what happened to
  it and its final path, in the form that `list --json` has.
- **Check an archive against a list of checksums.** *Open idea.*
  `archivey hash --check SUMS`, without extracting. A `diff` with the output of
  `archivey hash` does most of it today.
