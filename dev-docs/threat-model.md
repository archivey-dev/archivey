# Threat model

This is a design document. It says who archivey defends against and what they control,
where trust stops, which property we promise at each boundary, the mechanism that
enforces it and the tests that pin it, and what we deliberately do not defend. An entry
here changes when the design changes. A bug in a mechanism belongs in
[`known-issues.md`](known-issues.md) until it is fixed; this page does not track defects.

The public half is [`docs/security.md`](../docs/security.md): §What archivey relies on,
§Where the guarantees stop and §Hardening. This page and that one must agree.
Disclosure and reporter scope are in [`SECURITY.md`](../SECURITY.md).

Older references use register ids (`O1` to `O22`, `C1` to `C4`). The
[index](#6-index-of-old-register-ids) maps each one to its section here.

## 1. Scope and attackers

### Who we defend against

- **Whoever wrote the archive.** Every byte is attacker-controlled: member names, link
  targets, declared sizes, timestamps, comments, header structures, key-derivation costs,
  indexes, and compressed and encrypted streams. Crafted archives are in scope for every
  guarantee, not only well-formed ones. So are sources that are not archives at all,
  since detection runs on whatever the caller hands in.
- **A process writing to a directory source while archivey reads it.** A caller may read
  a tree someone else can write to (an upload staging folder, a shared drop folder).
  That writer can swap files, directories and symlinks between listing and reading.
  Ruled in scope by davi on 2026-09-27 (PR #496's decision card).

### What is trusted

- **The local process**, including the caller's own configuration, filters, password
  providers and limit choices. A caller who raises a limit to `UNLIMITED` gets what they
  asked for.
- **Other local processes, for the extraction destination.** A local attacker racing
  extraction by modifying the destination is out of scope. If that changes,
  `O_NOFOLLOW` / `openat`-style extraction is the direction.
- **The destination at rest.** What was there before extraction is the caller's. What
  extraction itself produced is not trusted: an earlier member is untrusted input to
  the handling of every later one. The destination root is followed if it is a symlink,
  as `tar -C` and `unzip -d` do.
- **Optional libraries and external programs** (codec packages, the
  accelerators, `unrar` / `rar` / `unar`) are trusted not to be malicious, but not
  trusted to be robust on hostile input. Their failures should surface as typed errors;
  where that cannot hold, it is an [accepted non-guarantee](#4-accepted-non-guarantees).
- **An installed plugin package** is trusted code, as any dependency is. Its probe can
  run by default, on any file that core's signals leave unidentified and that has the
  plugin's extension. A caller bars it with `FormatPolicy(providers=)`, which
  `FormatPolicy.COMMON` sets, or for the process with `ARCHIVEY_PLUGIN_AUTOLOAD=0`. That
  a barred package runs no code, and that an allowed package's name runs only that
  package's files, is defended.

## 2. Trust boundaries

| Boundary | What crosses it | What holds there |
| --- | --- | --- |
| Source bytes to parsers | Archive structure | Pure-Python parsers for ZIP, 7z, RAR, TAR, SquashFS, XAR, CAB, LHA, ARJ, ar, deb, CPIO, RPM and makeself headers, the ISO 9660, Joliet, Rock Ridge and UDF trees, and DMG's encryption header, UDIF run tables, partition maps, HFS+ B-trees and APFS checkpoints, object maps and B-trees; every read a header field sizes goes through a bounded source ([resource use](#resource-use-is-bounded)) |
| Parsers to decoders | Compressed streams, declared decoder parameters; on POSIX, a read-only descriptor of the archive file for a rapidgzip child that reads a member's byte range itself (the child's copy outlives the parent's handle, so the parent checks before each call that its own source is still open) | `DecoderLimits` checked before allocation; crash-prone native decoders in a child process ([errors](#errors-are-typed-and-honest)) |
| archivey to external programs | Archive path, member selection, password | RARLAB `unrar` / `rar`, or `unar` under `"auto"`; fixed argv; a member name only inside an include-mask switch, or an entry index ([external programs](#external-programs-get-a-fixed-command-line)) |
| archivey to the destination | Names, link targets, modes, data | `check_universal` and the extraction coordinator ([extraction](#extraction-stays-in-the-destination), [names](#names-are-safe-on-the-target-filesystem)) |
| Installed packages to archivey | A plugin package's entry point, its manifest, and the module paths in it | Entry points are listed and the manifest read as a file, nothing imported. A module path runs only after the call's policy allows the package, from a file the package's own distribution lists, and only when no other distribution has the same top-level name (`internal/discovery.py`) |
| archivey to a terminal or log | Messages carrying archive-derived text | Escaped at construction ([terminal](#attacker-bytes-reaching-a-terminal-are-inert)) |
| Directory source to other processes | The tree between listing and reading | No-follow opens and identity checks ([directory sources](#directory-sources-changed-concurrently)) |
| Caller to fsspec, through `archivey://` | A `str` archive location given to `ArchiveyFileSystem`, which fsspec opens with whatever protocol it names; a URL chained on `::` | Not defended: the location is trusted caller input, unlike a `str` given to `open_archive`, which is only ever a local path. A member name belongs in the path given to `open()`, never formatted into a URL, where a `::` in it would name a protocol of its own (`ArchiveyFileSystem` docstring). The tree holds only paths extraction under the file system's policy writes |
| Remote store to archivey | Bytes of an `OpenFile` read by range, one request each, from an object that can be replaced between requests | Partly: a replacement shorter than the size taken at open raises `SourceChangedError` when a range comes back short, and over HTTP so does an answer that names another size (a `206` or `416` `Content-Range`, a whole answer's `Content-Length`) or another version (`ETag`, `Last-Modified`), and on S3 and Google Cloud Storage any replacement does (`ETag`, generation); where answers name no version, one the same length is not detected, nor a longer one on a store whose answers name no size, and only member checksums catch changed member bytes. `SOURCE_CHANGE_UNDETECTABLE` says so at open. Pinning an object version is the caller's remedy (`docs/remote.md`, fsspec-integration design D7) |
| Caller to archivey | Recursion into nested archives the caller opens, time budgets | Bounded when the caller links each level with `open_archive(parent=)`: the nest is held to one `max_members` total, `max_ratio` of the outermost archive's size (each reader's one-pass high-water mark, summed) and an optional `max_nest_decoded_bytes`, and each level keeps its own limits ([nested-archive amplification](#nested-archive-amplification)); not defended for archives the caller opens unlinked, nor for time |

## 3. Defended properties

Paths are under `src/archivey/` unless they start with `tests/`.

### Extraction stays in the destination

**Property.** No member writes, links or replaces anything outside the destination, and
no member replaces the destination itself. One link may point out: under `TRUSTED` only,
a symlink whose stored target starts at `/` is written as stored (maintainer ruling,
2026-11-11), as GNU tar, cpio and unsquashfs write it, so a root filesystem or an
initramfs image extracts. The link itself changes nothing outside, and nothing is
written outside the destination through it under any policy: the parent check below
refuses a member whose parent resolves through it to outside, and the escape check
refuses a link that resolves through it to outside. No member is written through it,
as through any symlink the same extraction made; another symlink's target may still
resolve through it back into the destination.

**Mechanism.**
- `internal/filters.py` `check_universal` runs on every member under every policy,
  `TRUSTED` included, after the caller's filter, on the name about to be written. Under
  `STANDARD` and `TRUSTED`, `reroot_absolute` first drops a rooted name's root (a
  leading `/` or `\`, or a drive letter with a separator after it), so the member
  lands inside the destination. It rejects `..` components
  (any separator), absolute paths including drive letters and UNC prefixes (every
  absolute name under `STRICT`; at any policy a drive-relative `C:x`, which has no
  root to drop, or an absolute name a filter returned), NUL bytes, names
  `os.fsencode` cannot represent once a lone surrogate is spelled as its UTF-8 bytes
  (`filters.disk_spelling`, which the coordinator applies first), special files
  (devices, FIFOs, sockets), and a non-directory member whose normalized name is
  `"."` or `""` (which would replace the destination root with a file). It resolves
  the parent and checks containment, and checks symlink targets lexically. The
  coordinator resolves the destination once per run; `parent_resolves_within_root`
  then walks only the member's own components below it, so the destination's
  ancestors are trusted to stay as they are for the run. A
  rejection names the member as listed, not its disk spelling. The resolution
  (`resolve_or_raise_on_loop`) is archivey's own walk on POSIX, one link at a time as
  the kernel goes: a component it cannot look at raises and the member is refused.
  `os.path.realpath` and non-strict `Path.resolve()` keep such a component as a name
  and go on, so a link chain whose expansion passes `PATH_MAX` (`ENAMETOOLONG`) looked
  inside to them while the kernel followed it outside (CVE-2025-4517 in `tarfile`).
- Under `TRUSTED`, `check_universal(rooted_link_targets=True)` and `_write_symlink` skip
  the escape check for a target that starts with `/` (`filters.is_rooted_link_target`),
  and the link is not tracked for recheck: it may point out already, and it stays even
  when a later member changes where its target resolves (the exception in "A later
  member cannot make an extracted symlink escape"). Its creation is still reported as a
  change (`LinkWatch.note_change`), so a link made before it whose walk runs through its
  path is rechecked, and removed if it now leads out. A drive or UNC target is still
  refused, and a single `\` target is a relative name on POSIX. The `archivey://` tree
  lists such a link and walks nothing through it.
- `internal/extraction.py` `ExtractionCoordinator._write_symlink` re-resolves a new
  symlink against the live tree after `os.symlink` and removes it if it escapes, which
  catches a chain staged by earlier members. That is the third layer after the lexical
  target check and the parent resolution. A later member that changes a path the link
  resolved through gets it rechecked
  ([below](#a-later-member-cannot-make-an-extracted-symlink-escape)).
- A hardlink target must name an earlier member, and the member the link gets its bytes
  from must not have been refused (maintainer decision, 2026-10-07). The target is a
  member name, never a path: it resolves to the latest earlier member of that name
  (`internal/naming.py` `resolve_link_target_name`, `..` and a leading `/` kept), so a
  duplicate name cannot redirect a link, and the link is made to the file its source,
  the end of the link chain (`link_target_member`), was written to (`_write_hardlink`,
  `_place_link`). `check_universal` therefore reads nothing of the target string, and a
  filter's change to it does nothing. `ExtractionCoordinator._source_refused` refuses a
  link whose source was refused: this run's result for the source when there is one,
  otherwise the policy's own checks on the source as listed (a selector or filter
  excluded it). Without that, the second pass would write a refused member's bytes, such
  as `../x`'s, under the link's name. A refused link in the middle of a chain refuses
  nothing after it, and a hardlink to a symlink is written as that symlink and gets the
  symlink checks (one to a symlink with no target fails, and is not refused for it). A
  RAR file copy is a `FILE`, so its source lookup keeps the escape test instead
  (`within_root`).
- Overwrites replace a symlink rather than follow it (`_prepare_destination`,
  `_place_link`), and file data is written to a `.archivey-tmp-<random>` sibling
  (`_temp_sibling`) and moved with `os.replace` (`_write_file_atomic`), so an
  interrupted run never leaves a half-written file. A ZIP from a pipe writes its
  members' data into one private `.archivey-tmp-<random>` directory under the
  destination and moves each file from there once the central directory is read
  (`_stage_then_place`); nothing else of the run is in the destination before then.
- `_apply_metadata` strips setuid, setgid and sticky except under `TRUSTED`, and applies
  ownership only under `TRUSTED` as root.
- A superseded copy is taken back where it was written, never where its name leads
  now (`_take_back_written`): a later member may have re-pointed a caller's symlink on
  that name, to a directory of the caller's or, under `TRUSTED`, one outside.
- A folder gets its mode, times and owner at the end of the run, and only when the entry
  at its path is still the folder the run made (`_apply_directory_metadata`: device and
  inode). On POSIX it is opened without following a symlink and changed through that
  descriptor, so a later member that put a link there cannot aim the change elsewhere.
- A hard link is made only from a path that still is the regular file this run wrote,
  asked just before `os.link` (`_source_path_current`), since `os.link` follows a
  symlink that a later member put there.
- An empty file that holds a hard link's place is filled only while it is still that
  file (`_holds_placeholder`: regular, empty, same device and inode), at the place where
  it was physically made. One that cannot be filled is removed (`_remove_placeholder`).

**Residual.** A local process racing the destination (out of scope, §1). A hard kill, or a removal the filesystem
refuses (logged), can leave `.archivey-tmp-*` files, or a pipe ZIP's staging directory of them,
which are safe to delete once no extraction is running.

**Tests.** `tests/test_extraction.py`: `test_check_universal_rejects_traversal`,
`test_check_universal_rejects_root_named_file`,
`test_check_universal_rejects_special_file`,
`test_check_universal_rejects_symlink_escape`,
`test_chained_symlink_attack_symlink_payload_rejected`,
`test_chained_symlink_attack_file_payload_rejected`,
`test_hardlink_duplicate_name_extraction_links_first_inode`,
`test_check_universal_names_a_symlink_escape_not_a_hardlink_target`,
`test_replace_symlink_no_write_through`,
`test_hardlink_replaces_a_destination_symlink_without_following_it`,
`test_error_when_dest_is_a_file_never_deletes_it`,
`test_dest_symlink_to_dir_is_followed_into_target`, `test_strict_strips_setuid`,
`test_resolve_or_raise_on_loop_raises_when_a_component_cannot_be_looked_up`,
`test_taking_back_a_copy_leaves_the_directory_its_name_leads_to_now`.
`tests/test_cve_regressions.py`: `test_cve_2025_4517_link_chain_past_path_max`,
`test_name_that_leads_out`, `test_link_that_leads_out`, `test_tar_link_that_leads_out`,
`test_link_planted_in_the_destination`.
`tests/test_hardlink_target_rule.py`: `test_a_hardlink_to_a_refused_member_is_refused`,
`test_a_hardlink_to_an_excluded_refused_member_is_refused`,
`test_a_hardlink_to_a_selector_excluded_member_is_materialized`,
`test_a_hardlink_to_a_later_member_still_fails`,
`test_a_filter_that_rewrites_a_hardlink_target_changes_nothing`,
`test_a_filter_that_makes_the_source_unsafe_refuses_its_links`,
`test_a_hardlink_with_a_rooted_or_drive_target_gets_what_its_member_gets`,
`test_a_hardlink_through_a_refused_middle_name_links_to_its_written_source`,
`test_a_hardlink_to_a_refused_symlink_is_written_as_a_symlink`,
`test_a_refused_source_refuses_links_through_a_safe_middle_name`,
`test_check_universal_does_not_read_a_hardlink_target`.
`tests/test_property_safety.py` covers `normalize_member_name`, `check_universal` and
`resolve_link_target_name` over arbitrary input, and the mutation harness asserts the
destination is still a directory after every successful extract.
`tests/test_cve_regressions_7z_rar.py` replays the traversal and link-chain advisories
against py7zr and WinRAR as 7z and RAR5 archives (7z `S_IFLNK` attribute records and
RAR5 redirect records, every policy, random and streaming), where the tests above use
TAR.

### A later member cannot make an extracted symlink escape

**Property.** No symlink the archive created is left on disk resolving outside the
destination at any point a later member could observe, in either streaming mode. The
one exception is a symlink whose stored target starts at `/`, which `TRUSTED` writes as
stored wherever it points ("Extraction stays in the destination"): it is not rechecked,
so it stays even when a later member makes its target resolve elsewhere. A relative
link that resolves through it is rechecked as any other.

A later member can change what an earlier link resolves to. Archive `l -> a/../secret`,
then `a -> .`: when `l` is created, `a` does not exist, so `l` resolves to
`<dest>/secret` and passes. `a -> .` is harmless on its own and passes too. On disk, `l`
then resolves through `a` to `<dest>/../secret`. The same happens when a later member
replaces a directory the resolution went through (`OverwritePolicy.REPLACE` removes it
and puts a symlink there), or removes a symlink it went through, so that its name is read
lexically again. Every file write resolves its real parent first, so nothing was ever
written through such a link; the risk was the link itself, for anything that reads or
copies the tree afterwards. Found by the 2026-09 extraction audit
(`review/archive/2026-09-29-extraction-audit/`, E1).

**Mechanism.** An incremental recheck (the maintainer's direction, 2026-09-28), not an
end-of-run sweep and not a refusal of `a/../x` targets.
- **What is recorded.** When a symlink is created and passes, `internal/link_watch.py`
  walks its target the way `os.path.realpath` does and records every destination path
  the walk `lstat`s: components that do not exist yet, directories it went through, and
  the components of every link it followed on the way (at most 64 follows, more than
  any kernel allows). An absolute target, the link's own or a followed one's, is walked
  from its anchor, so one that re-enters the destination by name is recorded there.
  Only the state of those paths decides where the link resolves. The index folds case
  and Unicode normalization, which can only cause extra rechecks; the record of which
  link sits at which path does not, so `L` and `l` under `TRUSTED` are both watched.
- **What counts as a change.** A symlink created at a path, and a symlink or directory
  removed or replaced there: `REPLACE` and `RENAME`'s directory case in
  `_prepare_destination`, a streaming pass replacing or dropping a superseded copy, a 7z
  anti-item, and a hardlink or file the orphan second pass places over one. A file or
  directory created where nothing was cannot move a resolution and is not reported. A
  change is reported at the path actually written, so `RENAME`'s `name (N)` is covered.
- **The recheck.** After each member, before the next one (and after each write of the
  orphan second pass), every link that depends on a changed path is resolved again
  against the live tree with the same `Path.resolve()` check that runs at creation. A
  link that escapes is unlinked and its result becomes `BLOCKED` with a
  `FilterRejectionError`. Its removal is itself a change, so a link that went through it
  is rechecked in turn. A link that passes gets its dependencies recorded again.
- **Results and progress.** The earlier member's result is revised in place, as a
  `REPLACE` collision revises one to `OVERWRITTEN`. A progress report already sent for
  that member is not sent again; the tallies of the next report (`members_extracted`,
  `members_blocked`) follow the revision. The revision is a policy block, so
  `on_problem="stop"` ends the run on it, and `"finish"` raises it at the end.

*Cost.* The walk costs one `lstat` per component, about what the creation check's
`resolve()` already costs, so a `node_modules`-shaped tree stays linear in link count.
Measured on that shape at 2,000 and 4,000 links: 94,013 and 188,013 `lstat` calls for
the whole extraction, against 73,013 and 146,013 with the index disabled, so about 29%
more, and exactly linear. Memory is one index node per distinct path that a live link's
last walk visited plus one entry per path per link, so it is proportional to the walk
work already done. The index (`internal/dependency_index.py`, shared with the Debian
reader's data tree) drops the nodes a recheck leaves behind, so a path changed many
times does not keep the nodes of every abandoned route. A hostile
archive can still make work quadratic: many links through one path, then many members
changing that path (a streaming pass does that with repeated copies of one name, under
the default policy). Rechecks are therefore bounded by `ExtractionLimits.max_entries`,
the bound on members. Once it is spent, the links still waiting are removed unresolved
and the run stops with `ResourceLimitError`, so nothing unverified stays on disk.

*Options considered and not taken* (2026-09-28): refusing `..` after a normal component
(refuses targets some build tools write, and `REPLACE` breaks its completeness
argument); re-validating every link at the end of the run (the escape stays live on disk
until then); analysing all targets before extracting (not available to a streaming
pass).

**Residual.**
- **Links that were in the destination before the run.** They are followed and their
  paths recorded when an archive link goes through them, but they are never rechecked
  or removed: they are the caller's. An archive member can still make such a link
  escape by creating a path it goes through.
- **Windows.** The walk splits targets on both separators, joins drive- and
  root-relative targets the way `pathlib` does, and follows what `os.readlink` returns,
  but it has not been run there: creating symlinks needs a privilege, and the tests skip
  on Windows. The creation check is unchanged and still runs.
- **A link the filesystem refuses to remove.** Its result says `BLOCKED` and a warning is
  logged, as for a link that escapes when it is created.

**Tests.**
`tests/test_audit_extraction.py::test_symlink_made_escaping_by_a_later_member_is_not_left_on_disk`
and `tests/test_symlink_recheck.py`, including a link reached through a chain, `REPLACE`
in both directions, a streaming pass's later copy, `RENAME`, the orphan second pass, a
7z anti-item, the order of rechecks inside one member, legitimate `a/../x` targets, the
bound, and `::test_symlink_heavy_extraction_stays_linear_in_link_count` (counts `lstat`
calls).

### Names are safe on the target filesystem

**Property.** Under `STRICT` and `STANDARD`, a member name cannot capture a device, write
an NTFS alternate data stream, silently merge with another member on a case-insensitive
or normalizing filesystem, or fail unpredictably because the filesystem refuses its
bytes. The outcome is the same on every platform. ADR
[0013](decisions/0013-cross-platform-name-safety-policies.md) is the design.

**Mechanism.** `internal/filters.py` `apply_name_policy`:
- Reserved device names (`_RESERVED_NAMES`: `CON`, `NUL`, `COM1`, ..., the ports
  spelled with a superscript digit such as `COM¹`, `CONIN$`, `CONOUT$`) and `:` are
  rejected on every platform. Both are unsafe, not merely non-portable.
- `STRICT` strips a trailing dot or space (`_strip_trailing_dot_space`), because Win32
  trims it silently and the reported path would differ from the real one. The rewrite is
  recorded as `ExtractionResult.presented_name`, the only record that survives a caller
  filter rename. An all-dots segment has no portable spelling and is rejected, under
  `STANDARD` too, since Win32 would merge `a/.../b` into `a/b`.
  `STANDARD` and `TRUSTED` otherwise keep the name. Under `STRICT` and `STANDARD` the collision key
  drops a trailing dot or space too, so `notes.` and `notes` collide on every platform, as
  Win32 would merge them.
- `STRICT` refuses a name holding a `\`, a control character 0x01 to 0x1F, a non-UTF-8
  byte or a lone surrogate (`_reject_unportable_name`): each reads as another name on
  another OS or in another reader (ADR 0013 amendment, 2026-10-31). It also refuses DEL
  and the C1 controls, U+007F to U+009F (maintainer ruling 2026-12-26): no listing shows
  them and U+009B is a CSI to a terminal that reads C1. Every file system stores them,
  so `STANDARD` has no portable spelling to write and keeps them, as `TRUSTED` does.
- Two classes of character are percent-escaped (`_sanitize_portable_name`: `%XX`,
  literal `%` as `%25`), a deterministic and reversible spelling: non-UTF-8 bytes, and
  the characters Win32 refuses in a name, `<>"|?*` and the controls 0x01 to 0x1F. Under
  `STRICT` only `<>"|?*` reach it; the rest were refused above.
- Under `STANDARD` a `\` in a name, which TAR keeps as a literal character, is written
  as `/`, as Windows writes it. Under both a symlink or hard link target gets the same
  rewrite. A hard
  link still resolves to the member the reader matched to its stored target.
- The coordinator (`ExtractionCoordinator._transform`) runs `check_universal` again on
  a member `apply_name_policy` rewrote. A rewrite can change which directories a path
  passes through (`foo\x` and `foo. /x` both become `foo/x`), and the first check saw
  only the stored spelling, so a `foo` symlink in the destination that leaves it was
  not checked on the path actually written.
- `collision_key` ignores case and Unicode normalization (`folded_name`) and trims a
  trailing dot or space from each segment. The coordinator (`_register_collision_key`,
  `_resolve_collision`, `_derive_free_name`) treats a collision as an event:
  `OverwritePolicy` applies, `RENAME` writes `photo (1).jpg`, and a `REPLACE` revises
  the clobbered member's result to `OVERWRITTEN` (`_mark_overwritten`) so the merge is
  visible. `ExtractionReport.results` is the only record: only
  `OverwritePolicy.ERROR` makes a collision a failure, and a rewritten name is never one.
- A name the filter accepted but the filesystem refuses at write (`EILSEQ` on APFS,
  `ENAMETOOLONG`, Windows `winerror` 123 and 206) is translated to a typed
  `ExtractionError` naming the member (`_typed_os_error` in `internal/extraction.py`).
  So is Windows `winerror` 1314, a symlink the process lacks the privilege to create.
- On Windows the coordinator creates a symlink's target with `\` for `/`
  (`_link_target_on_disk`), so a relative target resolves as on POSIX. It clears the
  read-only attribute on a regular file or empty directory this run wrote before a later
  member replaces it or an anti-item removes it (`_readonly_cleared`), and leaves a
  read-only entry the caller already had alone. A hard link past the filesystem's
  link-count limit is written as a copy (`_link_refused_here`), counted toward
  `max_extracted_bytes` and the archive-wide `max_ratio` (see
  [Extraction bombs](#extraction-bombs)).
- On Windows each filesystem call the extraction code (`internal/extraction.py`,
  `internal/dry_run.py`, `internal/link_watch.py`, `resolve_or_raise_on_loop`) makes
  under the destination or a dry run's scratch copy takes a path of 200 UTF-16 code
  units or more in the extended `\\?\` form (`internal/long_paths.py`), so a path past
  `MAX_PATH` is written without `LongPathsEnabled`.
  `test_filesystem_calls_take_the_long_path_form` holds the inventory
  of those calls. The CLI's own walks after a run (the hoist) take plain paths. The
  prefix is stripped from what comes back (`os.path.realpath`, `os.readlink`, `OSError`
  file names), so results, errors and the path-safety comparisons use the plain path.
  `resolve_or_raise_on_loop` resolves a long path through the extended form, so a
  symlink deep in the tree is followed by the checks as it is by the write; without
  that the checks would fall back to a lexical path there while the write followed the
  link.
- On Windows a symlink is created as a directory link when its target is a directory or
  the archive's listing shows one (`_link_to_directory`); a link whose kind turns out
  wrong is remade at the end of the run (`_settle_link_kinds`), only when it is still
  the link this run made. The target and its escape check do not change.
- A member whose destination holds an entry with no claim of its own, but which is the
  same file (`st_dev`, `st_ino`) as one this run claimed, collides with that claim
  (`_alias_claim`): an 8.3 short name on Windows. Under `TRUSTED` it stays a file
  already there.
- Bidi overrides and isolates (U+202A to U+202E, U+2066 to U+2069) in a name or link
  target are rejected under `STRICT` and `STANDARD` (`_reject_bidi_override`); directional
  marks are allowed. `TRUSTED` lifts this rule because nothing about the write is unsafe,
  only the name read back later (ADR
  [0017](decisions/0017-bidi-override-rejection-is-policy-keyed.md)). Listing always
  presents the stored name with `MEMBER_NAME_BIDI_CONTROL`. Other invisible format
  characters (Unicode Cf) are never rejected: U+200B, U+2060 and U+FEFF get
  `MEMBER_NAME_ZERO_WIDTH_CHARACTER` (raised under the `STRICT` diagnostic policy), the
  rest (joiners, soft hyphen, tags) get `MEMBER_NAME_INVISIBLE_CHARACTER`.

`TRUSTED` keys collisions on the exact path and writes faithful bytes; the local OS
decides.

Under every policy, `internal/spellings.py` maps each name on a member's path to the
spelling this run first used for that entry, where the disk makes the two one entry,
before anything looks at the path. The run's records (what it wrote, which directory it
renamed, what a hard link can link to) are by path, so without it a case variant would
be missed by each of them. Each name costs a fixed number of lookups, so an archive of
many variants of one name stays linear (`tests/test_spellings.py`).

**Residual.** Directories are not in the collision map, because they merge structurally,
so a file `Foo` against a directory `foo/` is OS-dependent (ADR 0013). The public
[policy list](../docs/extracting.md#what-each-policy-does-with-unusual-members) covers
two files whose names differ only in letter case, not a file against a directory. There
is no public un-escape helper for the percent spelling; it can be added without breaking
anything.

**Tests.** `tests/test_extraction.py`: the `test_o2_*` collision tests,
`test_o3_reserved_name_rejected`, `test_o3_reserved_name_written_under_trusted`,
`test_o4_colon_rejected_strict_and_standard`,
`test_o3_trailing_dot_space_stripped_strict_kept_standard`,
`test_o7_percent_escaped_when_sanitizing`,
`test_o7_sanitized_name_collides_with_literal_percent_name`,
`test_unrepresentable_name_oserror_is_translated`, and the `test_bidi_*` tests.
`tests/test_cross_os_extraction.py` covers the separator rewrite, the Win32 character
escapes, the further device names, the typed Windows errors, symlink targets on Windows,
read-only entries, the link-count copy, long paths, directory symlinks and 8.3 short
names; the re-check after a rewrite is
`::test_rewritten_name_is_checked_where_it_is_written`.

### Resource use is bounded

Each budget below is a byte, count or rounds budget. None of them bounds time; that is
[accepted](#no-cpu-or-wall-clock-bound).

#### Listing

**Property.** Listing a hostile archive costs at most the listing budget, not what the
archive declares; for a ZIP read from a pipe, the listing budget and the bound on the
data its pass keeps for link targets beside it.

**Mechanism.**
- `ListingLimits` (`max_members` 262,144, `max_metadata_bytes` 64 MiB; its third cap,
  `max_decoded_bytes`, bounds decode work and has its own bullet below) is enforced by
  `internal/listing_limits.py` `ListingLimitTracker` as members are registered into the
  reader's member walk (and as a plugin reader holds one back to yield later, through
  `ReaderContext.hold()`: CPIO's newc hard links waiting for their data), by every call that lists: `members()`, `members_report()`,
  `stream_members()`, `for member in reader` and `extract_all()`, in both access modes.
  Crossing a cap raises `ResourceLimitError` at the member that crosses it, before it
  is listed; a TAR walk parses no header after it. `None` (`ListingLimits.UNLIMITED`)
  disables it. ZIP, 7z, RAR and ISO also check `max_members` while parsing, at
  `open_archive` (ZIP, as it walks the directory when the end record understates the
  count; 7z and RAR weigh their header names against `max_metadata_bytes` there too).
  XAR checks `max_members` while it parses the table of contents, and weighs against
  `max_metadata_bytes` both the decoded table's size (from the header, before
  decoding) and every full path it builds there, since nested directories make the
  paths grow with the square of the depth before any member exists
  (`archivey_package_formats/xar.py`). ISO weighs the UDF tree's directory data and File
  Entries in its image-wide `max_metadata_bytes` sum, and every full UDF path as it
  builds it in a separate sum held to the same cap, for the same reason (`udf.py`,
  `archivey_disk_images/iso.py`). Before parsing, XAR refuses a table of contents that
  holds a NUL byte (so not UTF-8, such as UTF-16, which expat would read in a way the
  scan cannot see) and a tag of more than 65 536 pieces (characters outside quotes, or
  whole quoted values), since expat builds a tag's attributes before any handler can
  weigh them. makeself weighs its shell header against `max_metadata_bytes` as it reads
  it, at open, and refuses a header that lists more payloads than `max_members`; it
  parses the header in one pass and keeps only the variables it uses; the header is
  parsed, never run (`archivey_package_formats/makeself.py`). CAB weighs the block
  tables it keeps, one per folder read, against `max_metadata_bytes` as they are read,
  at 256 bytes a block: folders may all name one run of block headers, so the tables are
  not bounded by the file (`archivey_package_formats/cab.py`). A ZIP read from a pipe
  has no directory at open: its forward pass charges `max_members` on each local header
  as it yields the member, and again on the directory's entries after the last member,
  whose text it weighs against `max_metadata_bytes` as it arrives
  (`zip/forward_reader.py`). Until the directory says which members are links, the pass
  also keeps the data of every member short enough to be one (4096 bytes decoded, 8 KiB
  of an unread encrypted member's ciphertext, a reparse buffer's start of longer data).
  That is files' data, which a file read never holds, so it is bounded separately rather
  than inside the listing budget: at most `max_metadata_bytes` of it, the longest
  dropped first (`ZipForwardReader._hold`). A piped listing can therefore hold about
  twice `max_metadata_bytes`, 128 MiB at the defaults, plus one member's kept data while
  the drop runs. A link whose data was dropped is listed without its target
  (`SYMLINK_TARGET_UNAVAILABLE`, `reason="target_data_dropped"`). A ZIP file whose end
  record sits behind more trailing bytes than the end-record search reads is walked
  the same way at `open_archive`, which charges `max_members` on each local header
  before passing its data (`ZipReader._walk_past_members`). When no end record
  follows, the walk keeps each member's offset and descriptor fields (some 32 bytes a
  member) and the listing rebuilds each member from its local header, so the members'
  text is charged as they are listed, as from any directory.
  SquashFS walks its whole directory tree before it lists a member. The walk charges
  each path to `max_metadata_bytes` as it finds it (twice its length), and the first
  pass charges every symlink target as it keeps it, so the name and target bytes held
  before the members are made stay within the limit, even where directories share one
  listing or symlink inodes overlap (`SquashfsReader._charge`,
  [formats/squashfs.md](formats/squashfs.md) §2.2). For valid UTF-8 names or a
  one-byte `fallback_encoding`, the charge is at most the members' weight; a multibyte
  `fallback_encoding` that decodes to fewer characters
  than the stored bytes (UTF-16) can refuse a listing up to about twice early. The
  fixed cost per entry is bounded by `max_members` only (the residual below).
  A DMG image weighs its run tables at open, before any run is kept (256 bytes per table
  plus its name and 36 bytes per declared run, kept for the reader's life with what the
  listing holds against `max_metadata_bytes`; the property list at 64 MiB), and the
  first listing charges each HFS+ folder name, hard-link inode record and kept extended
  attribute as it keeps them, and the reader counts what APFS keeps for the archive's
  life (object maps, filesystem trees) against the same cap, with the APFS checkpoint
  scan bounded at 64 MiB read, decoded or served from zero-fill runs
  (`apfs.SCAN_BUDGET`); the open itself reads and decodes at most 64 MiB past the
  property list (`udif.OPEN_BUDGET`). Zero-fill runs make a large disk from a tiny file,
  so member reads count in the archive-wide ratio like ISO's. A volume whose listing
  order would decode a compressed run twice lists in data order, as CAB and SquashFS do;
  a run that a member stream or a pass in listing order decodes again counts in one
  total per image, held to `max_ratio` times the file size like the checksum pass below
  (the first decode of a run is free: [§5](#dmg-runs-decoded-once-are-free)). The
  in-house ADC, LZFSE and LZVN decoders are bounded by the run's sectors. Each run a
  listing decodes, a cache miss included, counts toward `max_decoded_bytes`
  (`ReaderContext._listing_draw`, from `UdifImage._decode_run`), so a catalog spread
  over more runs than the cache holds cannot decode without bound
  ([formats/dmg.md](formats/dmg.md) §4). `verify_all()`'s partition CRC-32 pass decodes
  runs no member read reaches (free space, metadata); its compressed and raw runs (which
  may share stored bytes) are held to the archive-wide ratio on their own total, and its
  zero-fill runs cost O(log n) without their bytes ([formats/dmg.md](formats/dmg.md)
  §2.4). The TAR walker keeps nothing beyond the member list, except in salvage
  mode on a walk that can read back (a plain file or a codec stream): there it keeps the
  offset of each header its first pass finds past a gap, and charges each to
  `max_metadata_bytes`. The caps bound memory, not work: a forward-only TAR walk reads
  through every member it skips, and a TAR walk in either mode reads the declared span
  of a link header whose first block is zero, each for the bytes present rather than the
  size a header declares (a member declaring more than the archive holds raises
  `TruncatedError` at the first short read), and that ZIP walk reads through the data of
  every member whose local header leaves its size to a data descriptor, up to one read
  of the file. The pipe pass also reads the entries its directory places in the bytes it
  kept after the walk stopped (a gap between members, a second archive appended). Every
  byte each attempt consumes there, a member read or a local header that fails to parse,
  is counted against the bytes held, and past that the next entry is `CorruptionError`
  before it is read (entries a writer laid out never overlap), so the attempts consume
  the kept bytes at most twice, not once per entry. What the pass keeps of an attempt
  whose local header does not parse is the parse error, without its traceback, about 1
  KB per entry, released when the pass completes and held by the reader when it raises
  (the residual below).
- 7z checks `max_members` while parsing, at `open_archive`
  (`internal/backends/sevenzip/parser.py`, the `max_members` checks on folders, unpack
  streams, their sum and `num_files`). Member-scaled counts are also checked against the
  header buffer size (`CorruptionError`), because some counts (`NumUnpackStreams` with
  no sizes or CRCs) read no bytes per entry, and a count of 2^40 would otherwise allocate
  until `MemoryError`. Pack streams keep the header-size bound only: a BCJ2 folder has
  four, and `max_members` would refuse a legitimate non-solid BCJ2 archive.
  Per-folder coder graphs are capped at 7-Zip's own limit of 64 coders and 64 in-streams
  (`k_Scan_NumCoders_MAX`, `k_Scan_NumCodersStreams_in_Folder_MAX` in 7-Zip 26.03's
  `CPP/7zip/Archive/7z/7zIn.cpp`), refused as `UnsupportedFeatureError`; out-streams
  keep the same 64. A larger cap let a small header drive the planner and the nested
  decode streams into a raw `RecursionError`.
- 7z decodes one encoded-header layer and raises `CorruptionError` if the result is
  another encoded header (`internal/backends/sevenzip/parser.py`
  `parse_decoded_header`); a COPY header that decodes to itself would otherwise loop.
  An encoded header must have exactly one folder, as in 7-Zip, and its unpack size is
  capped at `MAX_NEXT_HEADER_SIZE` (64 MiB) before any buffer is allocated.
- RAR checks `max_members` while parsing the member table at `open_archive`. It weighs
  each compressed RAR 1.5-4 comment by the larger of its declared size (the decode,
  one `unrar` spawn each) and its packed bytes (held until the decode), and checks the
  sum against `max_metadata_bytes` before decoding any. RAR5 quick-open records that
  are not FILE never become members; their bound is `_RAR5_QO_PAYLOAD_MAX` (16 MiB,
  `internal/backends/rar/rar5.py`) and their parse is linear.
- ISO checks both caps while its parsers build the trees, inside `open_archive`
  (`archivey_disk_images/iso9660.py`, `udf.py`). Every directory tree of the image is
  parsed there, several times its stored size in Python objects per record, so the
  post-open tracker came too late (with `pycdlib`, 3000 records under `max_members=10`
  peaked at about 18 times the image). The parser counts, per volume descriptor tree,
  every record but `.` and `..` against `max_members`, and, in one sum for the whole
  image, each directory record as stored plus each Rock Ridge continuation area every
  time it is read against `max_metadata_bytes`; records whose `CE` names one shared area
  each read it again, and each read is weighed. A directory is read 64 KiB at a time,
  each record weighed before the next chunk, and one tree's directories may together
  declare no more than the image holds, refused as `CorruptionError` whatever the limits
  ([Allocations sized by a header field](#allocations-sized-by-a-header-field)). Path
  tables are not read to list; a source that takes read hints reads at most 4 MiB of one
  per tree, which never raises.
- TAR has no member table, so the caps bind the header walk: `tar/reader.py` registers
  each member, PAX keywords and values included, before the walker
  (`internal/backends/tar/parser.py` `TarWalker`) parses the next header, so the walk
  stops at the member that crosses a cap. The walker charges each member's headers to a
  budget before it reads them: an extended header (PAX `x` or `g`, GNU `L` or `K`) at
  its declared size, each distinct keyword of a PAX header at 256 bytes more as it is
  parsed (`PAX_KEYWORD_BYTES`: a short keyword keeps about 270 bytes of objects for 9
  stored, so by bytes alone a header of millions of them under the cap keeps about 30
  times its size), and a sparse map at 24 bytes per entry from its entry count before
  its entries are parsed, or block by block for an old GNU map's extension blocks. The
  budget is what is left of `max_metadata_bytes`, in every walk, streaming included. The
  headers ahead of one member are one chain and draw on one budget. The PAX global
  records are held once per global header, not once per member: members with none of
  their own share one read-only snapshot. A member with records of its own gets a copy
  of the global ones, in the walker and as text in `extra["tar.pax_headers"]`, so the
  walker charges that copy 96 bytes per global record before it makes it. Registration
  weighs each `extra["tar.pax_headers"]` entry, copied or shared, at 96 bytes plus its
  keyword and value (`TEXT_ENTRY_BYTES`, `internal/listing_limits.py`), about what an
  entry keeps (70 to 93 bytes measured). An over-limit tar then costs about the cap for
  the registered members, plus the global records in force (at most the cap divided by
  `PAX_KEYWORD_BYTES` of them, about 270 bytes each) and one member's headers. Measured
  under the default 64 MiB cap: one global header of 200,000 keywords followed by 100
  members that each have an `x` header (a 1.9 MB archive) peaks at 86 MB RSS, and 1,500
  members that each have 10,000 keywords peak at 92 MB. About 39 MB of each figure is
  the interpreter's own.
- A symlink target stored as member data (ZIP, 7z, RAR3/4) is read with a cap of
  `MAX_LINK_TARGET_BYTES` (4096, Linux `PATH_MAX`; `internal/base_reader.py`). A member
  declaring more is not opened; a read with no declared size stops at 4097 bytes. An
  over-long target is left unset, never truncated, with `SYMLINK_TARGET_UNAVAILABLE`
  (`reason="target_too_long"`), per the maintainer's ruling that such a target is
  corrupt or malicious. Without the cap, a 400 KB ZIP whose target was 400 MiB of zeros
  peaked at 2,400 MiB inside `members()`. A target resolved after registration is added
  to the tracker as it arrives, so `max_metadata_bytes` sees it; the candidate data a
  ZIP pass from a pipe keeps to find it is bounded separately (the listing bullet
  above). A Windows reparse
  buffer is read only as far as its own header declares. `read_link_targets=False` stops
  listing from reading these targets at all.
- `ListingLimits.max_decoded_bytes` (4 GiB) caps the bytes one listing decodes on its
  own, where `max_members` and `max_metadata_bytes` bound memory, not work.
  `internal/listing_limits.py` `ListingDecodeCount` counts, on the listing's thread,
  every byte a listing decode stage produces (`BaseArchiveReader._budget_drawn` with
  `stage=True`: the archive's own codec stream, a `decompress()` layer, a stream opened
  during listing work) while listing work runs (`_listing_work`): a walk step, the first
  header a reader parses at open, a 7z encoded header, the link targets
  `_finalize_links` reads (a solid 7z folder up to its last link). A built-in reader
  that decodes outside a stage draws directly through `ReaderContext._listing_draw`
  (DMG's runs, in-house decoders included), under the same rule. A caller's member
  reads between steps do not count. A compressed TAR or cpio is decoded whole to list
  (an RPM lists from its header and decodes nothing); a ZIP read from a pipe decodes
  about 4 KiB of each compressed member it passes over. The error is an
  `AlwaysStopResourceLimitError`, so the ZIP pass's drain does not skip past it.

**Residual.** Format-local parser ceilings allocate up to their limit during
`open_archive` (7z: `max_members` or header size, whichever is tighter). The header-size
bound is measured on the *decoded* header, and header compression shrinks a uniform member
table to almost nothing: a 315-byte 7z declaring 1 000 000 directory entries costs about
858 MB and 16 s at open with `max_members` raised past that count (about 860 bytes and
16 µs per member, the fixed cost of a member object, so names add little and
`max_metadata_bytes` does not see it). The default `max_members` of 262,144 refuses that
file; by the same per-member figures, a header declaring just under the default costs
about 225 MB and 4 s. The cost is linear in the count the caller allowed, so lowering
`max_members` is the mitigation for a caller opening untrusted 7z, RAR or ISO.
SquashFS reaches the same residual from a small image through directories that share
one listing: its walk charges each path, and each symlink target it keeps, to
`max_metadata_bytes` before the members are made, but not the fixed cost per entry, so
a 9 KB image of one-byte names lists 1.75 M members with `max_members=None`
([formats/squashfs.md](formats/squashfs.md) §4). `max_members` bounds it too.

The default is 262,144 (decided 2026-10-07,
[DR-9](design-rules.md#dr-9-every-cost-is-bounded-by-a-public-raisable-limit), replacing
the 2026-10-01 decision to keep 1,048,576), and it is not lower, for these reasons:

- The cost per member is the same an honest archive of that many members pays, so a
  crafted header buys no amplification per member. Header compression makes the input
  small, not each member dearer.
- `max_members` bounds it linearly and is the caller's to set: the default caps it near
  225 MB.
- A lower default refuses real large archives for every caller, to protect only those
  opening untrusted input with default limits.
- A ratio check (declared entries per compressed header byte) needs a tuned threshold,
  and an honest header of similar names compresses well too, so it would refuse real
  archives.

Revisit this if a stricter safety-first configuration mode lands (it could carry a lower
default), if member records become lazy (removing most of the fixed cost), or if callers
are found to open untrusted 7z with default limits. ZIP reads its central directory as
members are listed (ADR [0020](decisions/0020-native-zip-reader.md)) and keeps a small
locator per member, so nothing is built at open; an end record declaring more entries
than `max_members` is refused at open, and the walk charges `max_members` in every mode,
so an end record that understates the count is refused when the walk passes the limit.
A ZIP read from a pipe charges the count on its local headers and its directory as it
goes (above). The one thing it holds per entry outside `max_metadata_bytes` is the
parse error of a local header its directory places after the walk's end that does not
parse, kept without its traceback for that entry's failure: about 1 KB each, bounded by
`max_members` (measured: 2 000 such entries hold about 1.9 MB more than as many entries
with no local header). A pass that completes releases them; one that raises leaves them
on the reader object until it is dropped. ZIP has no other part in this residual from any
source.
`max_metadata_bytes` counts retained metadata, not a transient decode buffer discarded
before any member exists. ISO's counts are a superset of the listing's: the extra
records of a multi-extent file and the Rock Ridge `rr_moved` scaffolding count as
members, and the bytes are records as stored, System Use areas included, not only the
text kept. An image right at a cap can therefore be refused at open. Below the caps
the parser still builds the whole tree, so memory at open stays linear in the records
the budget allows: about 0.8 KB per plain record measured with `pycdlib`, so roughly 210
MB per tree at the default `max_members`; the native parser's records are smaller. The
UDF tree, which archivey's own parser (`udf.py`) walks whole at open, listed or not, is
counted as one more tree: each File Identifier but the parent entry and deleted ones is
a member, and each directory's data, each File Entry (with the extended attributes and
allocation descriptors it declares, or the bytes its tag's CRC covers when that is more)
and each Indirect Entry (its tag and the bytes its CRC covers) is weighed against
`max_metadata_bytes`, a directory before it is read. Each entry is
parsed and weighed once, however many File Identifiers lead to it, so a hard link costs
only its File Identifier, and nothing a name does while listing walks the entry again.
Every tree is kept once parsed, so `max_metadata_bytes` is one sum for the whole image,
every tree together (ruled by davi, 2026-10-10; reasons and the reopen condition in
`dev-docs/formats/iso.md` §2.2). A budget per tree let an image carrying all three trees
peak near 2.6 GiB at the limits of the time (`max_members` 1,048,576): a PVD tree and a
Joliet tree at about 1 GiB each, plus a UDF tree, where a name with its own File Entry
weighs at least about 220 bytes (measured at about 2.1 KB retained when `pycdlib` parsed
it; archivey's parser keeps a few hundred bytes a name), stopped by 64 MiB near 300,000
names. A name that shares an entry (a hard link) weighs only its File Identifier, about
48 bytes, so 64 MiB would allow about 1.4 million of them; at the default `max_members`
the member cap binds first. `max_members` stays per tree, because a Joliet tree repeats
every file and one count would halve the cap for such an image. At the default
`max_members` of 262,144 the member cap per tree binds before the byte sum: two trees
hold at most 524,288 records, about 0.42 GB at 0.8 KB each (an estimate from the
per-record figure, not measured at this scale), while 64 MiB of minimal 34-byte records
would allow about 2 million. The byte sum binds first only when `max_members` is raised
past about a million per tree. Any UDF bytes come out of the same 64 MiB, and they cost
less per stored byte than a minimal ISO 9660 record.

**Tests.** `tests/test_listing_limits.py` (including
`test_tar_listing_stops_reading_headers_at_max_members`,
`test_streaming_members_report_enforces_listing_limits`,
`test_pass_raises_at_the_member_that_crosses_the_cap`);
`tests/test_sevenzip_reader.py::test_num_unpack_streams_count_is_bounded`,
`::test_num_unpack_streams_sum_across_folders_is_bounded`,
`::test_member_scaled_counts_respect_max_members`,
`::test_encoded_header_self_copy_is_typed_corruption`,
`::test_encoded_header_huge_unpack_size_is_typed_corruption`;
`tests/test_rar_reader.py::test_rar_parser_max_members_at_parse`,
`::test_rar3_compressed_comments_over_metadata_budget_refused_before_decode`,
`::test_rar5_qo_non_file_records_parse_in_linear_time`; `tests/test_link_target_cap.py`;
`tests/test_tar_header_memory.py`;
`packages/archivey-disk-images/tests/test_iso.py::test_listing_limits_count_records_as_the_trees_are_parsed`,
`::test_listing_limits_count_directory_record_bytes_at_open`;
`tests/test_audit2_iso_dir_detect.py::test_iso_listing_limits_bound_the_memory_spent_at_open`,
`::test_iso_shared_continuation_area_does_not_multiply_memory_at_open`,
`::test_iso_max_metadata_bytes_counts_a_shared_continuation_each_time`;
`packages/archivey-disk-images/tests/test_iso_metadata_bounds.py`;
`packages/archivey-disk-images/tests/test_iso9660_parser.py::test_directories_that_claim_more_than_the_image_are_refused_unread`,
`::test_a_large_directory_is_read_a_chunk_at_a_time`.

#### Allocations sized by a header field

**Property.** A size field in a header never sizes an allocation larger than the bytes
the source really has.

**Mechanism.** A TAR extended header (PAX record or GNU long name) and an ISO directory
extent both declare their own size, straight from the archive. Measured without a bound,
read with one `read(size)` as stdlib `tarfile` and `pycdlib` read them: a 10 KB tar
asked for 6 GiB and a 51 KB ISO for 4 GiB, both dying on a bare `MemoryError`.
archivey's TAR walker (`internal/backends/tar/parser.py` `TarWalker`) charges an
extended header's declared size to the member's `max_metadata_bytes` budget before it
reads anything ([Listing](#listing)), then reads it with
`streams/streamtools/binaryio.py` `read_within_reach` in 64 KiB steps. A forward-only
walk skips a member's data area in 64 KiB steps too, and stops with `TruncatedError` at
the first short read. Member data a caller reads through that walk is read in 1 MiB
steps (`DATA_READ_STEP`): a member that declares 3 GiB over 100 KB of data peaks at 1
MiB. The format adapter's walk (`internal/format_adapter.py` `_layer_forward`), the
`ForwardStream` every `SequentialReader` gets (ar, deb, RPM and CPIO, and a plugin's),
reads header bytes through `read_within_reach` in 64 KiB steps too
(`_HEADER_READ_STEP`): before that, a 1 KB ar, deb or RPM file that declared a 60 MiB
header peaked at 60 MiB from a `BytesIO` and 120 MiB from a pipe in streaming mode, and
now peaks under 0.2 MiB. The ISO parsers read through archivey's source
(`internal/source.py` `ArchiveSource`), which applies `read_within_reach` as well. Where
the remaining length is a fact (a path's `stat`, a `BytesIO` buffer, a regular file's
`fstat`) the read is clamped to it; otherwise it is served in bounded steps, so the peak
is the bytes that exist plus at most one step: the step is the granularity of the
overshoot a hostile size field can cause. An fsspec `size` attribute is a hint, not a
fact, and is stepped. A short read then fails: the TAR walker raises `TruncatedError`,
and the ISO parser `TruncatedError` or `CorruptionError` by the cut rule
(`dev-docs/formats/iso.md` §2.3). `open_archive` closes the source if the reader never
finishes constructing. Three ISO sizes are checked before the read rather than left to
the source, because the source bounds them only by the image: a directory must end
inside the image, and one tree's directories together may declare no more than the image
holds, so K directories that each claim the rest of the image cannot read K times the
image (15 GiB read from a 10 MiB image, measured in the parser's review); a Rock Ridge
`CE` entry's area must end inside its logical block, as the Linux kernel requires, so a
`CE` declaring 512 MiB in a sparse 600 MiB image is not read (545 MiB peak with
`pycdlib`), and so is each further link of a `CE` chain; the record lists from its other
entries. Path tables are not read to list. This bounds the reads; how many records the
parser builds from them is the listing budget's ([Listing](#listing)).

A flat metadata cap would be wrong here: member data goes through the same wrapper, so a
40 MiB member arrives as one 40 MiB request.

The xz footer's backward size is a third case, in archivey's own code: only the 12-byte
footer has to be valid for it to be believed, and it can claim an index as large as the
file. `xz_decoder.py` `_XzIndexSource` reads an index declared at most
`_INDEX_READ_CHUNK` (1 MiB) long once, and re-reads a larger one from the file a chunk at
a time for the CRC-32 check and for each record walk, so the peak is one chunk. Reading
it whole cost about twice the file: a 128 MiB sparse file grew peak RSS by 244 MiB at
open.

The format handlers' parsers charge a declared size to `max_metadata_bytes` before they
read the bytes it covers, so a size past the budget is refused with `ResourceLimitError`
before any read: RPM each header's index and data store
(`archivey_package_formats/rpm.py` `_read_header`), ar its GNU long-name table, deb its
`debian-binary` member and control files, XAR its table of contents, stored and decoded,
which it then reads whole, and CAB each block table it keeps, one block at a time.
Within the budget the source bounds the read: random access reads through
`ArchiveSource` and the format adapter's forward walk reads in 64 KiB steps, both as
above, so a streaming read of a header that declares more than the source holds stops at
the first short read.

**Tests.** `tests/test_tar.py::test_extended_header_size_does_not_drive_the_allocation`;
`tests/test_tar_parser.py::test_extended_header_is_charged_before_it_is_read`;
`packages/archivey-disk-images/tests/test_iso.py::test_directory_data_length_does_not_drive_the_allocation`,
`::test_a_path_source_refuses_the_same_image`,
`::test_a_refused_path_source_does_not_hold_its_handle`;
`packages/archivey-disk-images/tests/test_iso_metadata_bounds.py`:
`::test_a_continuation_area_past_its_block_is_not_read`,
`::test_a_chained_continuation_area_past_its_block_is_not_read`,
`::test_a_path_table_size_past_the_image_reads_nothing`;
`packages/archivey-disk-images/tests/test_iso9660_parser.py::test_directories_that_claim_more_than_the_image_are_refused_unread`;
`tests/test_seekable_streams.py::test_xz_index_scan_reads_a_huge_declared_index_in_chunks`,
`::test_xz_open_archive_with_a_huge_declared_index_stays_small`.

#### Decoder memory

**Property.** A codec never allocates a working set larger than
`DecoderLimits.max_decoder_memory` (2 GiB) because the archive declared one. A decoder
whose working set is not declared, but follows what the data decodes to, is held to the
same cap where it runs in its own process: the rapidgzip accelerator for gzip, zlib and
raw DEFLATE.

**Mechanism.** `internal/config.py` `check_decoder_memory` runs before the decoder is
built, on `open()` and `read()` as well as extraction. A 7z folder can hold several
decoders live at once: a BCJ2 folder runs all its branch decoders (three as 7-Zip writes
it, four if a crafted folder codes `rc`), and the stages of a linear chain are stacked
streams (`LZMA2 → Copy → LZMA2` keeps two dictionaries live). So for every folder with
more than one such decoder, `internal/backends/sevenzip/pipeline.py`
`open_folder_pipeline` checks their summed LZMA dictionaries, PPMd sizes and zstd windows
against the same cap before building any. A zstd window is in the frame header, not the
coder properties, so only the first frame's counts, and only when the zstd coder reads a
pack stream directly; each later frame is held to the cap on its own. Bytes decoded inside a branch
never reach the folder stream `ExtractionLimits` counts, so the end-of-output check reads
at most one byte from each branch.

RAR data is decoded by `unrar` or `unar` in another process, and the dictionary its
headers declare is checked the same way, before that process starts
(`internal/backends/rar/reader.py` `RarReader._check_dictionary_memory`). The count is
what the program that will run allocates, measured per program (rar.md §7): `unar`
touches the whole declared dictionary; `unrar` touches at most the unpacked bytes the
read decodes, including the earlier members a shared name mask makes it decode.

rapidgzip keeps whole decoded chunks in memory, so a small file of zeros can make it hold
gigabytes, and nothing in the stream declares that size. So the cap is enforced after the
allocation: the child process (`internal/streams/codecs/rapidgzip_worker.py`
`watch_memory` and `check_memory`) reads its own peak resident memory every millisecond
and before it answers each read, and exits with `MEMORY_LIMIT_EXIT` once the peak has
grown by more than the cap since the source was opened. The cap travels in the child's
`OPEN` frame, not in its environment. The parent treats that exit like a crash on the
data: the standard library reads the rest of the stream from the last index point, so
the caller gets the same bytes and no error.

Detection decodes under the same cap. Its probes reserve only what their bounded read
needs where the codec allows it (an LZMA dictionary of 4 to 64 KiB), and the cap is
checked against that reservation; a decoder that cannot shrink (a zstd window, a bzip3
block) and is over the cap is "can't tell", recorded as `CAPABILITY_UNAVAILABLE` and
reported as `DETECTION_DECODER_LIMITED` with the limit (`internal/detection.py`
`_report_probe_refused`; a probe's own ceiling is an INFO log instead). A
`.tar.zst` is then reported as a bare `.zst`, and the read refuses the same window. Two
probes also carry a fixed ceiling of their own under the cap: zstd's window at 128 MiB,
and a `.tar.bz3`'s block size at 16 MiB, about 163 MiB of libbzip3 state
(`bzip3_codec.py` `_PROBE_BLOCK_SIZE_MAX`).

**Residual.** Codecs whose memory their format bounds at 16 MiB or less (gzip, bzip2's
decoder state, Brotli, LZ4 frames) are not checked against the cap, in detection or on
read. bzip2 also holds one block's output until its CRC passes, at most 46.6 MB; that is
counted as it grows, and a block over the cap raises (`bzip2_blocks.py`). The RAR
counts rest on measurements of `unrar` 7.00 and `unar` 1.10.1; another version that
allocates differently is not measured. The rapidgzip child's peak can pass the cap by
what it allocates between two checks (about 17 MB measured on four cores; a check
delayed on a busy machine is caught by the one before the next read). Where the platform
does not report a process's peak memory
(`VmHWM` on Linux, `getrusage` on macOS and the BSDs, `GetProcessMemoryInfo` on
Windows), the child is not capped.

**Tests.**
`tests/test_sevenzip_bcj2.py::test_bcj2_folder_dictionaries_count_together_against_the_decoder_cap`;
for RAR, the tests after "the RAR dictionary counts against
DecoderLimits.max_decoder_memory" in `tests/test_audit_rar_iso_dir.py`; for the rapidgzip
child, `tests/test_accelerator_memory_limit.py`.

#### Key derivation

**Property.** The total password-to-key work one open archive can demand is bounded,
however many salts or candidates it involves.

**Mechanism.** 7z (`NumCyclesPower`) and RAR5 (`kdf_count`) store their derivation cost
in the archive, each capped at 2^24 per derivation. That bounds one derivation, not the
total: a crafted RAR can use a fresh salt per member at the maximum cost and a PswCheck
no password matches, which costs 4.4 s per member per candidate (0.013 s at the usual
2^15). So `DecoderLimits.max_key_derivation_rounds` (default `2**25`, maintainer,
2026-10-07; `2**27` from 2026-09-23) bounds summed declared rounds per open archive. `internal/config.py`
`KeyDerivationBudget.spend` charges a cache miss before the derivation runs, since the
derivation runs in `hashlib` and cannot be interrupted. The caches
(`internal/backends/sevenzip/aes.py` `SevenZipKeyCache`, `rar/crypto.py` `RarKdfCache`)
make an honest archive cost one or two derivations. RAR3 is charged its fixed `2**18`;
makeself openssl's fixed 10 000 PBKDF2 rounds are charged per payload, salt and
candidate, cached on the reader (`archivey_package_formats/makeself.py` `_derive`),
because a crafted header can name many payloads. An encrypted DMG states its PBKDF2
count in each key entry, with no cap in the format (macOS writes 370,370 to 454,545,
timed to the machine); each entry is charged per candidate before its derivation
(`archivey_dmg/encrypted_image.py` `Unlocker._unwrap`), and a header holds at most 16
entries, so the default budget admits about 70 candidates on a fixture. ZIP AES's fixed
1000 rounds and makeself's one `EVP_BytesToKey` round are not counted. The budget is in
rounds, not derivations, because a derivation count would either refuse honest
per-member salting or admit hostile archives depending on declared cost. A spent budget
raises `ResourceLimitError`, which the RAR header walks let through so candidate
iteration stops rather than reading it as a wrong password. `ArchiveyConfig.UNTRUSTED`
lowers the budget to `2**24`.

**Tests.** `tests/test_key_derivation_budget.py`.

#### 7z password confirmation

**Property.** Confirming a password on an encrypted 7z folder holds O(chunk) memory and,
for most folders, decodes a bounded prefix per candidate.

**Mechanism.** 7z AES has no check value, so a candidate is judged by decoding and
checking a CRC. `internal/password_confirm.py` plans the confirmation as a ladder: it
stops at the earliest CRC covering at least 4 bytes, so a solid folder's first member
decides. A chain holding a codec in `REJECTING_CODECS` (LZMA, LZMA2, BZip2, Deflate,
Deflate64, Zstandard, LZ4) stops its bounded probe at `PASSWORD_CONFIRM_PREFIX_BYTES`
(64 KiB of output), because that decoder settles most wrong keys inside the prefix, and
its compressed input is capped at `PASSWORD_CONFIRM_MAX_INPUT_BYTES` (1 MiB). A candidate
that survives the probe is not accepted outright: every remaining static candidate is
probed too (one key derivation each, bounded in total by
`DecoderLimits.max_key_derivation_rounds`, see [Key derivation](#key-derivation)), and
when more than one survives, each survivor in turn walks to the folder's end CRC
whatever the codec, with no input cap, until one matches. The decode streams in 64 KiB
chunks with a running CRC; holding the decoded folder instead cost about three times the
folder size (630 MB peak for a 200 MiB folder). ZIP and RAR3/4 run the same rule
(`password_confirm.attempt_with_confirm`): a ZIP member's probe walks to its CRC or
WinZip AES HMAC for survivors; a RAR3/4 member's probe is up to 64 KiB of `unrar p`
output, its full check the whole member through `unrar p` against the CRC, and a stored
RAR 2.9+ member's only check is a native AES decrypt of the whole member with a running
CRC.

**Residual.** Two shapes still walk a whole unit per candidate: a 7z Copy, PPMd, Brotli
or filter-only chain whose only CRC is at the folder end, and any ZIP, 7z or RAR3/4 unit
where several candidates survive the bounded probe (for RAR3/4 about one wrong password
in three does; a stored RAR4 member is walked for every candidate). That is time, not
memory, and is an [open gap](#7z-password-confirmation-on-a-late-crc).

**Tests.** `tests/test_password_confirm.py`, `tests/test_sevenzip_password_confirm.py`.

#### Spooling a stream source

**Property.** Copying a stream to a temp file for an external program is bounded.

**Mechanism.** RAR member data goes through a program that reads only files, so a RAR
opened from a stream is spooled (`internal/spool.py`), capped by `SpoolLimits.max_bytes`
(1 GiB) and checked before anything is written. A copy `unrar` 7.00 or later is fed as
rolling volumes (`rar/rolling.py`) charges one volume (16 MiB, or half the cap) before
the first write and keeps one volume file on disk; a RAR read from a pipe
(`rar/forward_reader.py`) is always fed that way, so it holds one volume, never the
archive. A path source is read in place, except the prefixed and unlinkable cases the
`SpoolLimits` docstring lists, which are capped the same way. The same cap holds the
file a solid RAR pass keeps file-copy sources in (`rar/copy_sources.py`); that keep is
charged from its first written byte until the pass has reached the last copy it counts
for every source in the file, and at the latest to the end of the pass. A `members=`
collection counts only the copies it selects, so one that selects none of a source's
copies never starts the charge; a predicate is asked only as each member comes, so every
copy counts. The keep is declined rather than refused when the cap has no room.

#### Extraction bombs

**Property.** `extract` stops a decompression bomb before it fills the disk.

**Mechanism.** `internal/bomb_tracker.py` `BombTracker` enforces `ExtractionLimits` and the
ratio fields of `DecoderLimits`: total
bytes (2 GiB), per-member ratio and archive-wide ratio (800, active after 5 MiB), a
live ratio for sources of unknown size (active after 256 MiB, so an honest blank start
read from a pipe is not judged before the data after it arrives), and an entry cap
(262,144). Where a member records its size and compressed size, `check_recorded_size()`
applies the per-member ratio to them before the member is decoded, since a member
stream never yields past its recorded size; the measured checks still run on every
chunk. The archive-wide ratio is not checked from recorded sizes: an unverified size
must not stop the whole run. A non-seekable
caller stream's `size` attribute counts as unknown size: nothing can check it, and an
inflated claim used as the static denominator would also switch off the live ratio
(`BaseArchiveReader._trusted_source_size`). The global guards
raise `AlwaysStopResourceLimitError`, so they halt even under `OnProblem.CONTINUE`.

**Residual.** The tracker is per archive and not aware of the nesting a caller does
([accepted](#nested-archive-amplification)); a format's own nesting (`open_nested`)
divides every level by the outermost archive's size. A nested archive the caller opens
from a member stream has a static denominator that is
the member length its container declares, and nothing checks that declaration first: an
inflated one switches off both archive-wide guards for the inner archive, and the
container refuses the short member (`TruncatedError`) only after the payload is decoded,
so `max_extracted_bytes` is the bound that holds there. `read()` and `open()` have no output bound
([accepted](#reads-have-no-output-bound)). A hard link the filesystem refuses at its
link-count limit is written as a copy, so a declared link count drives real writes: one
copy of the source per limit's worth of links (1024 names on NTFS, 65000 on ext4).
`BombTracker.count_copy` counts those copies toward `max_extracted_bytes` and the
archive-wide `max_ratio` (maintainer ruling, 2026-10-07), so a small archive declaring
many links to one member trips the ratio. An archive read from a non-seekable stream has
no trusted size: a compressed container counts what its decoder pulls, and a plain ZIP or
TAR counts what its source has taken from the pipe (`ArchiveSource.bytes_pulled`), so the
live ratio holds there too. A seekable stream whose size archivey does not know (no
`size`, not a file or a `BytesIO`) counts the furthest offset its source has reached
(`ArchiveSource.bytes_reached`), which never passes the archive's size. A cross-device
copy counts toward `max_extracted_bytes` only: it depends on the destination, not the
archive. From a source of unknown size the archive-wide ratio waits for
`live_ratio_activation_threshold` (256 MiB), so a bomb read from a pipe writes about that
much before the ratio refuses it, where it wrote about 5 MiB before that floor existed.
`max_extracted_bytes` still bounds the total, and a caller can lower the floor.

**Tests.** `tests/test_extraction.py::test_per_member_ratio`,
`::test_archive_wide_ratio`, `::test_archive_wide_ratio_live_denominator`,
`::test_zip_bomb_per_member_ratio`, `::test_streaming_targz_bomb_caught_by_live_ratio`,
`::test_streaming_live_ratio_halts_under_continue`,
`::test_pipe_size_claim_does_not_switch_off_live_ratio`,
`::test_live_ratio_waits_for_its_own_floor`,
`::test_live_ratio_default_floor`, `::test_piped_blank_start_passes_like_a_file`,
`::test_plain_tar_from_sized_pipe_counts_what_the_pipe_gave`,
`tests/test_member_read_ratio.py::test_a_piped_zip_pass_is_held_to_the_live_ratio`,
`::test_a_piped_zip_extraction_is_held_to_the_live_ratio`,
`::test_a_piped_sparse_tar_is_held_to_the_live_ratio`,
`::test_a_seekable_zip_of_unknown_size_is_held_to_the_live_ratio`,
`::test_a_seekable_source_counts_the_furthest_offset_once`,
`tests/test_extraction.py::test_forged_member_declaration_is_refused_only_after_the_decode`,
`::test_link_limit_copies_count_toward_the_archive_wide_ratio`,
`::test_recorded_size_refuses_a_member_before_its_data`,
`::test_recorded_size_leaves_the_archive_wide_ratio_to_count`,
`::test_zip_bomb_member_is_refused_before_any_byte_is_written`,
`::test_7z_and_rar_bomb_members_are_refused_before_any_byte_is_written`,
`::test_orphan_hardlink_source_is_refused_from_its_recorded_size`,
`::test_recorded_size_check_runs_on_a_dry_run`,
`::test_recorded_size_check_skips_members_the_run_does_not_decode`,
`::test_forged_recorded_size_fails_only_its_member`;
`tests/test_cross_os_extraction.py::test_link_limit_copies_trip_the_archive_wide_ratio`.
`tests/test_cve_regressions_7z_rar.py::test_py7zr_cve_2026_55195_decompression_bomb`
(7z, refused from the recorded sizes).

#### RAR reads by glob-named member

**Property.** Reading one RAR member never quietly decodes other members first.

**Mechanism.** `unrar` gets a synthetic archive holding the member under a placeholder
name (`m0`, and `m<k>` for the k-th member of a solid chain), so no stored name selects
anything. The original archive is read through a mask only for a plain name, one that
selects the member alone (`_plain_unrar_masks` in `internal/backends/rar/reader.py`):
every name decodes cleanly, and the target has no `*`, `?` or trailing `.`, is ASCII unless
`unrar` reads a UTF-8 mask back (Windows, or a UTF-8 locale), and no other name equals it or
lies below it, ignoring case. Anything else reads through a
synthetic archive, or is refused where none can be made. A solid read still decodes its
stream before the member; that is the cost `AccessCost.SOLID` announces, not a name's.

**Residual.** None from names. A listing whose walk stopped at a damaged header may miss
headers `unrar` finds past it, so such an archive reads no member in place by name.

**Tests.** `tests/test_rar_unrar_names.py::test_only_a_plain_name_selects_its_member_alone`,
`::test_every_rar5_member_reads_its_own_bytes`,
`tests/test_rar_reader.py::test_wildcard_member_name_reads_its_own_bytes`,
`tests/test_audit_rar_iso_dir.py::test_unrar_counts_only_the_member_a_duplicate_name_reads`.

### Integrity verdicts come from reads

**Property.** A member read from its start to its end with no seek verifies every
checksum or tag the archive stores, and raises if one does not match. A verdict is never
deferred to `close()` (ADR
[0014](decisions/0014-integrity-verdicts-from-reads-not-close.md)). A wrong password is
never reported as success. Public:
[errors-and-diagnostics.md §Damaged archives](../docs/errors-and-diagnostics.md#damaged-archives).

**Mechanism.**
- `internal/streams/verify.py` `MemberVerifier`, fused into `ArchiveStream`, hashes
  sequential reads and checks at the declared size or decoder end; a sized mismatch
  withholds the final chunk.
- xz and lzip forward reads never trust the file's index: liblzma checks every block
  against the stream index, and the lzip reader verifies every trailer field (CRC-32,
  `data_size`, `member_size`). Seek points a forward read records have already been
  checked. A cold seek is [accepted](#a-seek-trusts-the-files-own-index) to trust the
  index.
- 7z header encryption has no check value, so a wrong key is caught by the encoded-header
  folder CRC when the writer stored one (7-Zip does; py7zr does not), then by the parse
  failing. The decoded header must start with `HEADER` and end at its final `END`
  (`parse_decoded_header`), so a wrong key still parses as an empty archive only when it
  decodes to a `HEADER` block with no file records, such as exactly `HEADER`+`END`.
  Before those two checks, about 1 in 256 wrong keys decoded to a leading `END` or
  `HEADER`+`END` that parsed as empty (measured about 0.3% of py7zr salts); that figure
  is now an upper bound and has not been re-measured. Legitimate writers never encrypt an
  empty header, so `sevenzip.reader._decode_encoded_header_block` rejects a decoded
  header with zero file records as `EncryptionError`.
- A password only a weak check accepted, or none tested (RAR3/4 encrypted data has no
  check), is confirmed by the member's own CRC at EOF. Closing such a stream early emits
  `ENCRYPTED_MEMBER_UNVERIFIED`.

**Residual.** Wrong-key 7z header garbage survives in principle when it parses into a
non-empty plausible header that also ends exactly at the end of the decoded buffer.
py7zr writing the encoded-header CRC would narrow it further. Bytes returned before an
error are of unknown quality. A ZIP member with bit 3 set (sizes in a data descriptor
after its data) read from a pipe ends where its codec's stream ends, and the descriptor
found after it dates the member's end from its own position, so junk between the two
counts into the member's compressed size: refused from a file (DR-3), accepted from a
pipe (DR-5a; the native ZIP reader's `design.md`, "Where a member's data ends"). Only a
crafted archive has that shape; the decoded data is still checked against the CRC.
The mirror shape, a codec stream that runs on into its descriptor, is refused from a
file (`TruncatedError`) and read from a pipe, with the same CRC check
(`dev-docs/formats/zip.md` §2.2.2).

**Tests.**
`tests/test_codecs.py::test_verify_mismatch_raises_at_eof_without_losing_final_chunk`,
`::test_verify_sized_mismatch_withholds_on_reaching_read`;
`tests/test_seekable_streams.py::test_lzip_trailer_member_size_mismatch_raises_on_forward_read`;
`tests/test_sevenzip_reader.py::test_header_encrypted_empty_decoded_header_rejected`;
`tests/test_encrypted_member_unverified.py`.

### Errors are typed and honest

**Property.** A hostile archive produces an `ArchiveyError` subclass or success, never a
raw library exception, and never a silent wrong answer. Genuine I/O errors propagate
unchanged, and no handler swallows or reclassifies an unknown exception.

**Mechanism.** Each backend translates its library's exceptions. ISO has none to
translate: its parsers raise archivey's own errors, and a bit-flip campaign checks that
nothing else escapes (`packages/archivey-disk-images/tests/test_iso9660_parser.py`).
Advisories that are not errors are `Diagnostic` values with stable codes and a per-code
policy (`IGNORE` / `COLLECT` / `RAISE`), attached to the surface they concern, with
logging as the zero-configuration projection. Native decoders known to crash on crafted
input run in a child process: the rapidgzip accelerator for gzip, zlib, raw DEFLATE and
bzip2 (`internal/streams/codecs/rapidgzip_child.py`), and every PPMd member pyppmd
decodes (`internal/streams/codecs/ppmd_child.py`), unless `process_isolation` is `NONE`.
libbzip3 runs there too, as a precaution rather than for a known crash: it had seven
memory-safety CVEs in 2023, and archivey checks each block's framing before the native
call (`archivey-compressors`' `bzip3_codec.py`); `NATIVE_DECODERS` moves every other
native decoder there too (`internal/streams/codecs/decoder_child.py`). A fault signal
there becomes `CorruptionError` and costs only the member; a crash in a reused child is
re-run in a fresh one before it is charged. A rapidgzip child stopped at its memory cap
([Decoder memory](#decoder-memory)) raises no error to the caller: the standard library
reads the rest of the stream.

**Residual.** `MemoryError` passes through, and an in-process native decoder can still
abort the process ([accepted](#a-native-decoder-crash-or-memoryerror)). A plugin's
native decoder goes to a child only when the plugin declares it (`native` on its
`CodecHandler`). One it calls by itself runs in the caller's process under every
setting: archivey cannot see it, and a plugin is trusted code.

**Tests.** `tests/test_error_translation.py`, `tests/test_ppmd_crash_isolation.py`,
`tests/test_accelerator_truncation_abort.py`, and the fuzz layers below.

### Parsers survive hostile bytes

**Property.** Container and header parsing (the part of the defended surface archivey
writes itself) is exercised against mutated and coverage-guided input.

**Mechanism.** Three fuzz layers; the first two run with accelerators off:
1. `tests/test_mutation_fuzz.py` mutates every archive of the declarative test corpus
   (`tests/sample_archives.py` `CORPUS`: ZIP, 7z, RAR, TAR plain and compressed, ISO and
   the single-file compression formats) and committed solid, header-encrypted and
   first-volume RAR fixtures (truncations, bit flips, zeroed blocks, garbage prefixes
   and suffixes). The corpus has no SquashFS, XAR, CAB, LHA, ARJ, ar, deb, CPIO, RPM or
   makeself archive; the Atheris targets below cover all of those except deb, which has
   no fuzz layer. It drives open, list, read, extract and detection, asserting a typed
   error or success, no hang, and a destination that is still a directory.
   `ARCHIVEY_FUZZ_MUTATIONS` deepens it; `ARCHIVEY_FUZZ=1` enables
   `tests/fuzz_sevenzip_parser.py` for local runs.
2. `tests/test_property_safety.py` (Hypothesis) over the pure safety logic.
3. `tests/atheris_fuzz/` (Atheris, coverage-guided) over 7z and RAR header parse with CRC
   fix-up, 7z/RAR/ISO open with a bounded member read, `detect_format` with a
   cost-within-budget assertion and the ZIP/RAR/7z hit validators, ZIP open and bounded
   member read on a seekable source and on a pipe, TAR open with header-checksum fix-up
   and a bounded member read, SquashFS, XAR, CAB, LHA and ARJ open with a bounded member
   read, ar, CPIO, RPM and makeself walks (plain or inside a compression stream),
   auto-detect open (SFX payload offset, single-file readers, compressed tar, UDIF
   refusal), the BCJ2/ARM64/RISC-V/Delta/branch-filter decoders, and the
   standalone codecs.
   Four accelerator targets (`gzip_accel`, `zlib_accel`, `deflate_accel`,
   `bzip2_accel`) decode each input with the accelerator on and off and fail when the
   accelerated bytes differ, before or after a seek, or when it ends cleanly where the
   decode with it off raised. zlib and raw DEFLATE inputs carry a declared size, as a
   ZIP member or 7z coder does, since `AUTO` engages rapidgzip on them only with one.
   libFuzzer's own `-timeout` and `-rss_limit_mb` bound those targets: unlike a Python
   alarm, they fire while the main thread is inside native code. The full partition runs
   on a change-guarded nightly and on `workflow_dispatch`, which the release gates use
   (`.github/workflows/atheris-fuzz.yml`, `dev-docs/fuzzing.md`).
   `atheris` is in the `fuzz` dependency group only.

`pycdlib` before 1.22 looped forever when corrupt directory records formed a back-edge,
in any namespace it walked, UDF included, where it also allocated on every pass (a UDF
File Identifier naming an ancestor's ICB grew memory by about 65 MB a second under
default limits). archivey's own parsers (`iso9660.py`, `udf.py`) enter each directory
once and refuse one named again with `CorruptionError`, so a looping tree is refused at
open, in any tree.

Disclosure goes through GitHub private vulnerability reporting ([`SECURITY.md`](../SECURITY.md)).
OSS-Fuzz [waits until archivey has more users](#oss-fuzz).

**Tests.**
`packages/archivey-disk-images/tests/test_iso.py::test_a_directory_cycle_does_not_hang`
(plain, Rock Ridge and Joliet), `::test_a_udf_directory_cycle_is_refused_at_open` (UDF).
`tests/test_cve_regressions_7z_rar.py` replays published 7z and RAR reader advisories
on hand-built headers: a COPY folder short of its size, a cyclic coder graph, huge
declared counts (with an allocation bound), pack-stream counts that must parse in
linear time, and RAR headers too small to hold their own fields.

### Directory sources changed concurrently

**Property.** A directory source written by another process while archivey reads it
never lists or reads anything outside the root, never blocks on a swapped-in FIFO, and
never returns data the listing did not describe, except for the residuals below. This
is the one exception to "other local processes are trusted" (§1).

**Mechanism.** `internal/backends/directory_reader.py`:
- The walk lists with `lstat` and never follows a symlink or junction. On POSIX, where
  the descriptor walk is available (`_SCAN_BY_FD`), `_open_listed_directory` opens each
  subdirectory with `O_NOFOLLOW | O_DIRECTORY`, checks it against the
  `(st_dev, st_ino)` its parent's scan recorded, and scans and `lstat`s through that
  descriptor, so a directory swapped for a symlink before its scan, or reached through a
  swapped parent, fails the listing with `OSError(ESTALE)`. A directory listed with no
  identity is opened one component at a time from the root instead, each with
  `O_NOFOLLOW`, so a swapped parent fails there too.
- `_open_listed_file` opens each path component with `O_NOFOLLOW` relative to its
  parent's descriptor and the file with `O_NOFOLLOW | O_NONBLOCK`, so a symlink on the
  path fails with `ELOOP` and a FIFO does not block. It then `fstat`s the handle and
  raises `OSError(ESTALE)` (`_changed_since_listing`) for anything that is not a regular
  file with the listed identity and size, 0 included. A procfs or sysfs file lists with no
  size, so it reads to the end, bounded by `max_extracted_bytes` when extracted.
- A member with no identity (`st_ino` 0: some FUSE and network mounts, or a Windows
  path the identity stat could not reach) is checked on type and size, plus, on Windows,
  a reparse-point check on its final component.

**Residual.** A same-size rewrite in place, or a change after the open, reads the
listed file's new content inside the root. A same-size replacement of an identity-less
member could read a same-size hardlink to a file elsewhere on that mount, on a
filesystem with hard links but no stable inodes. Windows is weaker and
[accepted](#windows-directory-sources). Public:
[what archivey relies on](../docs/security.md#what-archivey-relies-on).

**Tests.**
`tests/test_directory.py::test_a_file_swapped_for_a_symlink_after_listing_is_refused`,
`::test_a_directory_swapped_for_a_symlink_after_listing_is_refused`,
`::test_a_file_replaced_after_listing_is_refused`,
`::test_a_file_swapped_for_a_fifo_after_listing_is_refused_without_blocking`,
`::test_a_file_resized_after_listing_is_refused`,
`::test_an_identityless_member_that_is_now_a_reparse_point_is_refused`,
`::test_every_directory_scan_refuses_a_swap` (a directory or a parent swapped before its
scan, with and without file identities). Handbook:
[`formats/directory.md`](formats/directory.md) §2.3, §4.

### Attacker bytes reaching a terminal are inert

**Property.** Archive-derived text in any archivey message or CLI output cannot move the
cursor, erase a line or otherwise author what the operator sees. A name like
`README\x1b[2K\rSUCCESS.txt` renders escaped. The one exception is the plain and `--tag`
lines of `archivey hash` when stdout is a file or a pipe (see Residual).

**Mechanism.** Text is escaped where it becomes a message, not where it is displayed.
`ArchiveyError`, `ArchiveyUsageError`, `PluginError` and `Diagnostic` escape `message`
at construction with `terminal.py` `escape_control_chars`. We escape there, not in a
logging formatter, because the likeliest route to a terminal has no handler: an uncaught
exception whose traceback ends in `str(exc)`, or `print(exc)` in embedding code. A
formatter would also double-escape an already escaped message.
- `escape_control_chars` delegates to `repr`, whose escape set is exactly
  `not str.isprintable()`, escapes backslash itself, and renders a surrogateescaped byte
  as its octet. The promise is inertness, not unique recovery: `U+009B` and byte `0x9B`
  both render `\x9b`.
- Escape exactly once. Message sites delimit names with `terminal.quoted()`, not `!r`,
  and embed a caught error with `raw_message_of()`. Library `logger.*` calls are the
  inverse: records are not escaped, so `%r` is what makes an interpolated name inert
  there and must stay.
- Paths in messages are rendered `/`-separated first (`terminal.display_path`), so the
  escape has no native separator to double.
- CLI print sites go through `cli/format.py` `escape_member_name`, `escape_path` or
  `format_error_detail`, which escapes only non-archivey exceptions, since archivey's
  arrive escaped. `archivey info` escapes every value, including a ZIP comment on
  stdout.
- Structured fields stay raw for callers acting on values: `archive_name`,
  `member_name`, `source_format`, `Diagnostic.context`, and library log records.

**Residual.** The print-site sweep follows a local name to its assignments and a
same-module helper to its returns. What it cannot follow (an attribute, a cross-module
call, a `str` parameter) passes only through `_CLI_PRINT_ALLOWED`, where the stated
reason is trusted. `cli/main.py` `_format_os_error` is checked only by its own tests,
and tqdm's `desc` (escaped) is outside the sweep.

`archivey hash` writes a member's name exactly to a file or a pipe, apart from the
backslash, line feed and carriage return that `sha256sum` escapes itself: with any other
change `sha256sum -c` could not find the file (maintainer, 2026-12-25, recorded in
[PR 2386](https://github.com/archivey-dev/archivey/pull/2386)). So
`archivey hash evil.tar | cat` can send a terminal the archive's control codes, as
`sha256sum` does. Line breaks are always escaped, so a name cannot add a checksum line.
On a terminal, and with `--json` everywhere, the output is inert.

**Tests.** `tests/test_escaping.py` (primitive, message sites,
`test_no_message_site_interpolates_an_archive_derived_name_with_repr`,
`test_library_log_sites_still_escape_interpolated_names`,
`test_cli_print_sites_escape_what_they_print`,
`test_cli_does_not_escape_a_native_path`); `tests/test_cli.py::test_extract_escapes_*`,
`test_extract_summary_escapes_*`, `test_hoist_escapes_*`, `test_info_escapes_*`,
`test_missing_archive_name_is_escaped_once`;
`tests/test_cli_hash.py::test_a_terminal_gets_no_control_codes`. The cross-platform CLI
tests use U+2028; the ANSI/CR spoof tests extract under `TRUSTED`, which writes the raw
bytes, so they are Unix-only, since NTFS refuses control bytes in names.
`tests/test_cve_regressions_7z_rar.py::test_unrar_cve_2024_33899_escape_sequences_in_names`
replays the unrar advisory over a RAR's member names through `list`, `test -v` and
`extract`. It runs on every platform: the default policy refuses each name with a control
byte, and `STANDARD` writes each one as `%XX` before the write.

### Detection is bounded and says when it guessed

**Property.** `detect_format` does a bounded amount of work per call, and a content
probe that cannot confirm what it found says so rather than presenting a fabricated
member as fact.

**Mechanism.**
- `detection_cost.py` `DetectionBudget` bounds prefix, far, scan and decode bytes per
  call. `max_decode_input` is one allowance every decoding tier draws on (content
  probes, their whole-source completion check, the inner-TAR probe); a tier the
  remaining allowance cannot cover does not run. Output is bounded per probe by the
  codec's drain. A per-candidate cap cannot bound the aggregate: 2 MiB of back-to-back
  gzip decoys holds 209,715 valid headers, and decoding each to 64 KiB is 1.3 s and
  683-fold amplification. `DetectionCostReceipt` reports what was spent.
- The candidate search is linear in the window: `internal/sfx.py` `_EarliestFinder`
  carries each needle's next position forward.
- Brotli has no magic, so it is found by a content probe, which without gates accepted
  about 8% of random data. `open_archive` and `detect_format` run that probe only for a
  `.br` or `.brotli` name unless `always_probe_content` is set; `open_stream` always runs
  it ([`topics/detection.md`](topics/detection.md) §2.6). The probe rejects a first meta-block larger than a
  known-length source, a fully visible source that does not decode to completion, and
  later overruns or trailing bytes found by a bounded block-chain walk, and decodes up
  to the first compressed block that walk reaches (within 1 MiB and the decode allowance),
  which rejects data that only declares a long uncompressed run. It decodes the
  whole 4 KiB prefix (256 bytes let 7 of 800 Perl modules through; 4,096 let none),
  and re-checks a hit against the whole source up to `completion_window_bytes` (64 KiB
  under `BALANCED`, off under `FAST`). Probe-only confidence is `GUESS` for the
  uncompressed or metadata-first class; a later decode failure sets
  `format_unconfirmed=True` and emits `PROBE_FORMAT_UNCONFIRMED`. OLE compound
  files are not probed: their signature stops the probes. LZMA Alone refuses a header followed by a
  zero run, so MP3s whose ID3 tag starts with padding are not claimed. Other structured
  look-alikes (COFF objects) can still be claimed, and stamp the same way.

**Residual.** Measured with the 256-byte sample on a 150,623-file `/usr` tree: 29
fabricated claims (0.019%), 0 of them without a signal. That is the baseline for the
next census. A fabricated listing is [accepted](#a-probe-can-fabricate-a-member).
One tier decodes a scan candidate: the compressed-stream needles behind a `#!` script
([prefixed archives](topics/prefixed-archives.md) §5). It decodes one, the hit the scan
chooses after header checks of at most 12 bytes, once, through the inner-container probe
and its `max_decode_input` charge, so the aggregate bound above holds. Measured on a 2
MiB script carpeted with gzip headers that pass the check, each followed by junk: the
probe reads 64 KiB of input and fails, and detection answers `GZ` in 3 ms.

**Tests.** `packages/archivey-compressors/tests/test_brotli_framing_gate.py`,
`tests/test_detection_workspace.py` (the `*budget*` and receipt tests), the Atheris
`detect_format` target. Investigation:
[`investigations/brotli-content-probe-results.md`](investigations/brotli-content-probe-results.md).

### External programs get a fixed command line

**Property.** No archive-controlled string reaches an external program as an option, and
the program that runs is one whose behaviour we have characterized.

**Mechanism.** `RarOptions(decompressor="auto")` (the default; maintainer 2026-09-26, "auto is
default") takes RARLAB `unrar` or `rar` when installed and `unar` otherwise, decided once
at open. A read `unar` refuses is not retried with `unrar`, and reads `unar` gets wrong
are refused before it runs; a read `unrar` refuses is not retried with `unar` either.
`unrar-free`, `7z` and `bsdtar` are never used: their
failures (empty files with a success exit, a missing plugin, gigabytes written for a
stored member) are invisible to the caller. A non-RARLAB `unrar` raises
`PackageNotInstalledError`. Both paths use a banner probe with a timeout and a
stat-keyed cache. `RarOptions(unrar_path=, unar_path=)` pins the program to one
absolute path: that file is the only one tried, under the same banner and version checks,
and `PATH` is not searched; a pinned program that fails them is refused naming the
setting, never replaced by one from `PATH`. `internal/backends/rar/unrar.py` passes a
member name only inside a `-n./<name>` include-mask switch, so a leading `-` cannot
become an option. The name is a placeholder or a plain name with no `*` or `?`, so
`unrar`'s matcher, which backtracks exponentially on a hostile mask, never sees a glob
(`unrar_member_refusal` refuses anything else before spawning). The password goes to
stdin. `unrar` reads only the files archivey parsed: it expands `*` and `?` anywhere in
the archive argument, `--` or not, and 6.x cuts a long one. On POSIX
`_unrar_archive_argument` always starts `unrar` in the archive's directory with the name
alone, so no part of a directory, the staging directory included, reaches argv, and
`RarSpool.choose_unrar_paths` stages only a file whose name `unrar` would misread
(`unrar_needs_staged_name`). The program is always an absolute path, so the working
directory never chooses it. On Windows `unrar` gets the whole path: a path holding a
wildcard or too long anywhere is staged, and the staged path goes over whole while 6.x
keeps it and is refused past that before any process starts
([`formats/rar.md`](formats/rar.md)). `internal/external/unar.py` ends
argv with `--` and the absolute archive path, names members by entry index, and puts the
password as its own item after `-p`. ADR
[0002](decisions/0002-native-rar-metadata-unrar-data.md),
[`investigations/alternative-rar-decompressors.md`](investigations/alternative-rar-decompressors.md).

The public `format_availability()` runs the same `unrar` banner probe with no archive
in play, whatever `RarOptions.decompressor` says, so `archivey --version -v` runs it too;
`check_programs=False` skips it.

**Residual.** Unless pinned, the program is found on the process `PATH` and is part of
the deployment's trust boundary. On Windows `shutil.which` also searches the current
directory, so the probe and a read can run a program from there. On POSIX it does the
same when `PATH` holds an empty entry (a leading, trailing or doubled `:`) or `.`: an
`./unrar` in the current directory is found as `unrar` (`internal/external/cli.py`
`find`). A pin (`RarOptions(unrar_path=, unar_path=)`) removes both. A pinned file is still
trusted: archivey checks what it reports, not who wrote it. `unar`'s password is
[visible to other users](#the-unar-password-is-on-its-command-line).

### Concurrent member streams are race-free where declared

**Property.** On a reader declaring `MemberStreams.CONCURRENT`, after random-access
materialization, concurrent `open()` and independent use of different member streams is
data-race-free without the GIL. Otherwise a second overlapping open raises
`ArchiveyUsageError`, so accidental sharing fails fast. Lookup calls share the reader's
one member walk, each at its own position, and every pull, cursor step and link
finalization holds the walk lock (`base_reader.py` `_walk_lock`). A pass
(`stream_members()`, `extract_all()`, `verify_all()`) has the reader to itself in both
modes: any other call beside it raises, so nothing moves the walk under a pass stream
that reads through it. A library-internal scope (an extraction's own opens, link-data
reads) is filed under that pass. `close()` only marks the reader closed: no inner
stream close and no teardown runs beside a call that may use it, in either mode. One
count of running reader calls (worker and pass tokens, `info`) holds the physical
cleanup back, and the last call out runs it once (`reader_state.py`). A member-stream
call holds its own stream's inner close back with the stream's call claim, and holds
teardown back with a hand-off lease that a close takes when it finds the stream busy
(`archive_stream.py` `_close_or_hand_off`). Everything else on
a reader without `CONCURRENT` stays single-owner. Stream leases defer backend teardown
until the last stream closes, because an accelerator must close before it is finalized
([`investigations/rapidgzip-upstream-report.md`](investigations/rapidgzip-upstream-report.md)
§6).

**Tests.** The required `free-threaded-concurrency` job (Linux CPython 3.13t,
`.github/workflows/ci.yml`), which runs `tests/test_concurrent_pass_refusals.py` among
the rest; optional backends are not claimed until a job runs them.
Scope: [`docs/install.md`](../docs/install.md) §Free-threaded Python; design:
[`investigations/parallel-reader.md`](investigations/parallel-reader.md) §4.

## 4. Accepted non-guarantees

Each of these was chosen, and each has a public line so it is not reported as a
vulnerability. Most are in
[security.md §Where the guarantees stop](../docs/security.md#where-the-guarantees-stop).

### No CPU or wall-clock bound

Every limit caps bytes, entries or key-derivation rounds, not time. Worst cases we know:
a 7z BCJ2 `main` stream made only of branch candidates decodes at 1.8 MB/s in pure
Python (26 MB/s on a real executable), and LZMA2 compresses that stream to almost
nothing; the key-derivation budget allows about ten seconds; a late-CRC 7z folder costs
folder size times candidates; a ZIP central directory whose comments are nothing but
central header signatures lists at about 155 ns a byte (2.0 s for 13 MB, CPython 3.11),
where an ordinary directory lists at about 5 ns, because each signature is checked for a
swallowed entry ([ZIP §2.2](formats/zip.md#22-open-and-list)). An LZX stream in a
cabinet made of nothing but block headers decodes at about 2 µs an input byte (0.5 MB/s),
producing nothing, since each header builds its trees
([CAB §2.3](formats/cab.md#the-lzx-decoder)); an LHA member made of blocks with no
commands and full tables does the same, at about 2 µs an input byte
([LHA §2.3](formats/lha.md#the-lzh-decoder)). A CPIO file made of nothing but
trailers with zero padding after them lists at about 30 ns a byte (50 MiB in 1.5 s,
CPython 3.13), because the padding is read in steps of one header; where a compressed
archive holds them that is about 20 ns a decoded byte, so a 208 KB file takes 4 s before
`max_ratio` stops it ([CPIO §4](formats/cpio.md#4-threat-surface)).
An xz stream made of one-byte LZMA2
chunks costs about 360 ns an input byte where a forward read walks its blocks for block
points (restart points, random access), one Python step per chunk header, against
liblzma's near-instant decode; a walk kept only to raise members from block checks gives
up on such a stream (`_XzBlockWalker._chunk`). The walk that looks for restarts in a 7z
LZMA2 folder costs the same Python step per chunk header, but gives up once chunks
average under 4 KiB packed ([7z restart rules](formats/7z.md#restart-rules)), so it
costs under 1 ns a packed byte, and an `open()` looks its restart up by bisection.
In salvage mode, an xz file of tiny blocks where every other block fails its check costs
about 300 s a MB to list or to read as a pass (32-byte blocks: 200 KB lists in about 60
s and 400 KB in about 130 s, CPython 3.11; 256-byte blocks: 200 KB in about 4 s). Each
salvage resume (`_XzSegmentResume.feed`) walks the whole call it is given before liblzma
fails at the next damaged block a few dozen bytes in, and the next resume walks most of
the same input again, so the cost is the segment count times the call size. It needs the
caller to opt into salvage; a file with one damaged block lists in well under a second.
A file cut into many tiny units costs
calls, not bytes, under `ProcessIsolation.NATIVE_DECODERS`, where each decoder call is a
round trip to the child. A plain decode makes about one call per 64 KiB of input. A
concatenated stream (gzip members, bzip2 or xz streams, zstd or lz4 frames) opens a new
decoder in the child for each unit and makes about three round trips a unit. One child
serves them all: a child is replaced after `MAX_DECODERS_PER_CHILD` (64) decoders, and
one stream's decoders count as one (`decoder_child.py`). 6 000 one-byte units, CPython
3.11: gzip (126 KB) 1.0 s isolated against 0.3 s or less in the parent, about 8 s a MB;
zstd (60 KB) 1.8 s against 0.3 s, about 30 s a MB; xz (360 KB) 1.7 s; lz4 (144 KB) 1.5
s; bzip2 streams (222 KB) 1.9 s. A normal 30 MB gzip member decodes isolated in 0.11 s.
Inside one bzip2 stream, one-byte blocks cost at least two `bz2` calls a block in the
standard library engine (the feed up to the block marker, which returns the block, and
one empty drain call; [bzip2 §2.3](formats/bzip2.md#23-member-data)), so 30 000 of them
(671 KB) decode isolated in 2.6 s, about 4 s a MB, against 0.15 s in the parent; a match
of the block magic inside block data costs the same feed and drain. A 7z salvage search
tries a decoder at each offset that could start a stream or a header, in one child for
the whole search. A file crafted of streams that fail costs about 0.7 ms each, 18 s a MB
against 0.8 s in the parent. A header is searched for in the last 1 MiB only, at about
0.16 ms for each zero byte that is not followed by four more. At most four bytes in five
are such a byte, so a file crafted for that costs at most about 135 s, against 6 s. All
of these are linear in the input and need the caller to opt into `NATIVE_DECODERS`. On
declared seek demand, a forward seek past the known points, a `SEEK_END` or a size query
reads a Seekable Zstandard seek table, and a forward seek past the known points or a
`SEEK_END` walks a BGZF file's members. Both scans are linear but run one Python step
per table entry or member, and the scan is paid before the table's final consistency
check can raise. A table whose entries each name a one-byte frame, or a file of empty
members, costs about 70-95 ns a byte, about 1.5 minutes a GB: a 4,000,000-entry table
(36 MB) parses in 3.36 s, and 1,000,000 empty BGZF members (28 MB) walk in 1.95 s.
Memory stays bounded, because the seek-point table is thinned at `MAX_SEEK_POINTS`
([single files §2.3](formats/single-file.md#23-member-data)), and the walk for 7z
restarts ends at that many points
([7z restart rules](formats/7z.md#restart-rules)). A zlib
snapshot point holds about 40 KiB, so those entries alone could reach
about 10 GiB under that cap; they are thinned at `MAX_SNAPSHOT_BYTES`, 32 MiB a stream,
instead ([gzip §2.3](formats/gzip.md#23-member-data)). A ZIP read from a pipe
consumes the stream once, and the entries its directory places in the bytes kept after
its members consume those at most twice more, however many it names there
([Resource use is bounded](#resource-use-is-bounded)). A "work per output byte" limit
for BCJ2 was considered and not added: no other codec has one, and `ExtractionLimits`
still bounds the amount, only the rate is lower. Detection of an unrecognised file with
no known extension scans up to 2 MiB for an archive behind leading bytes, and 2 MiB of
back-to-back ZIP local-header signatures costs about 2.4 s to reject, one validation each
([prefixed archives §3](topics/prefixed-archives.md#3-cost-is-what-tiers-this-not-false-positives)).
In salvage mode, the search for a TAR header in a later segment of a damaged compressed
tar runs at every byte offset (`tar_unaligned_header_search`), and so does every search
over a codec whose damage can shift the bytes after it, gzip first among them
(`salvage_segments.counts_exactly`, `tar_shifted_header_search`). It checks the header
at each `ustar` it meets. Bytes made of nothing but `ustar\0` repeated hold about 85 of
them in 512 bytes, so they search at about 5 MB/s (CPython 3.11), against about 1.5 GB/s
on random bytes or in the search at the walk's phase. bzip2 compresses such bytes to
almost nothing: a 125 KB file that decodes to 100 MB of them lists in about 12 s before
the default `max_ratio` refuses it, about 93 µs an input byte. The search counts one
byte for each offset it examines against `max_search_bytes`, not one block for each
header it checks. A CPIO or ar walk over such a stream searches at every byte too
(`HeaderSearch.unaligned`), as an `odc` CPIO and a lost start already do on a plain
file: bytes of nothing but `0707` (CPIO's magic prefix) or `` `\n `` (ar's header end)
search at about 6 to 8 MB/s (CPython 3.11), against about 70 MB/s on bytes that hold
them once in each header. The search for a 7z end header in the last 1 MiB (rule R4)
runs on a zeroed start header, and on any source named `.7z` or opened as 7z that has no
signature. It parses a header at each `01 04` and `17 06`, about 13 µs each, too short
to reach the cap on parse work: 1 MiB of nothing but those pairs costs about 7 s an open
(CPython 3.11), against about 0.1 s for 2 MiB of random bytes. Extraction resolves each
member's parent from the destination root before it writes the member, because an
earlier member can have changed the tree, and a dry run also walks each member's path
from the scratch root to copy in what dest holds there (`DryRun.bring_in`). Each is one
`lstat` per level, so a tree costs its members times its depth, and `PATH_MAX` is the
only bound on the depth. A tar listing `a`, `a/a`, … 1000 levels deep (14 KB gzipped at
800 levels) extracts in about 6 s and dry-runs in about 19 s (CPython 3.11). The
directories a run creates under one member are resolved from their parent's answer
instead, so a single member that deep costs about 0.2 s. Callers who need a time bound
run archivey in a worker they can kill. Public: [where the guarantees
stop](../docs/security.md#where-the-guarantees-stop).

### A native decoder crash or MemoryError

Under the default `process_isolation` the stdlib `zlib`, `bz2` and `lzma`, zstd, lz4,
brotli, inflate64 and compress-utils run in-process (`NATIVE_DECODERS` isolates them
too; under `NONE` pyppmd decodes in-process as well and rapidgzip is not used). So do
archivey-speedups' kernels, its PPMd decoder included: Rust, with `unsafe` only in one
allocation and in the generated Python bindings. A crash
nobody has found yet would abort the process. pyppmd runs in a child by default because
of a known pyppmd issue ([`known-issues.md`](known-issues.md) §`pyppmd` crashes on
damaged or crafted PPMd data). libbzip3 runs in a child by default too, as a precaution:
no crash is known, but it had seven memory-safety CVEs in 2023 (under `NONE` it decodes
in-process). compress-utils' LZO1X decoder stays in-process like python-lzo before it:
it is about 100 lines of C (`third_party/lzokay/lzokay.c` in 0.12.1) that checks every
read and write against the input and output ends, upstream fuzzes it under ASan and
UBSan on every pull request and nightly, and 700,000 fuzzed blocks found no crash
([`investigations/lzo-compress-utils-vs-python-lzo.md`](investigations/lzo-compress-utils-vs-python-lzo.md)).
Both rapidgzip decoders run in a child process;
`scripts/investigations/accelerator_crash_search.py` tells whether they still need to.
`MemoryError` is not translated, so running out of memory is never mistaken for a damaged archive; the limits above exist to
keep a hostile archive from getting that far. Public:
[where the guarantees stop](../docs/security.md#where-the-guarantees-stop).

### Accelerators on by default, and unbounded in time

`AcceleratorMode.AUTO` engages the `[seekable]` accelerators when installed and a caller
asks for seeking, and, for the DEFLATE family on Linux and macOS, on a large sequential
read too: 16 MiB or more that compresses 3:1 or less ([`formats/gzip.md`](formats/gzip.md)
§2.3). The sizes behind that choice come from the file (a ZIP or 7z member's declared
sizes, the gzip ISIZE trailer), so a hostile file picks which decoder a default open
gets. Either one is a decoder the caller accepted by installing `[seekable]`, and either
way the checks of [`docs/security.md`](../docs/security.md#where-the-guarantees-stop) apply:
the shapes that read differently under rapidgzip (DR-5a), and the crafted cut `.gz` it
can read short, are now on the default path of a plain open, not only of a declared
seek. They are third-party C++ that can busy-loop on crafted input, in a
thread no Python timeout can cleanly interrupt. The gzip-family decoder runs in a child
process, so an abort costs only the member, but a loop there has no read timeout. The
Atheris accelerator targets fuzz them ([Parsers survive hostile bytes](#parsers-survive-hostile-bytes))
under libFuzzer's timeout; a loop they have not found is still unbounded at run time. Callers
with a hard latency budget set them to `OFF`. Public:
[where the guarantees stop](../docs/security.md#where-the-guarantees-stop) and
[hardening](../docs/security.md#hardening).

### A seek trusts the file's own index

A cold seek into a `.xz`, `.lz`, seekable `.zst`, BGZF or mgzip `.gz`, or `.bz3` goes where
the file's index says (XZ block records, lzip member trailers, the zstd seek table, BGZF block
sizes, or mgzip `MZ` DEFLATE sizes, with the ISIZEs of both, or bzip3 block headers), and all
are attacker-controlled. An index consistent with itself
but not with the data serves bytes from the wrong unit, and `try_get_size()` /
`member.size` report the index's total, with no error. Accepted, ruled by davi on
2026-09-23 (PR #407 review round 1): a unit's real end is known only by decompressing
it, and avoiding that is the index's purpose. Decoding from the start before the first
cold seek would remove fast random access for every honest file, and xz's and lzip's
own tools trust their indexes the same way.

What the design still catches. For lzip, xz and a BGZF ISIZE that lies, a seek landing
inside the misdescribed region resumes from a checked point before it and raises when
the decode reaches the end of the lying unit (the member's trailer for lzip and BGZF, the
stream end for xz); bytes returned before that are correct for their offsets. A zstd
seek table, or a BGZF BSIZE, can misstate the output size of a unit whose data is
genuine, so nothing raises there. Instead the stream compares each unit start a decode
finds with the index. When the two put the same compressed offset (with the same resume
state) at different output offsets, the index is wrong, and the stream drops every point
the index gave and every point a decode counted from one, forgets a size the index gave,
and emits `SEEK_INDEX_DEGRADED` (scan `decode_check`, type `SeekIndexContradicted`).
A decode that reaches the end with another total than the index gave is the same
contradiction; it catches a lie in the last unit, which no index point follows. So is a
decoder that resumed at an index point and fails there before any output: a table whose
sizes add up but put a frame start inside a frame. Only a verdict on the data counts
there; an `OSError`, a `MemoryError`, a child decoder killed from outside or one that
could not start propagates as it would anywhere. A `DecoderLimits` refusal of a window
or dictionary the bytes at the point declare is a verdict: a lying point can land on
bytes that parse as such a header, and the file then still reads from the start. An
exception the stream does not know counts as a verdict too, on purpose: the decoder's
errors arrive untranslated and differ by backend, and misreading one costs only the
index, since the decode from the start raises it again unless it was specific to the
resume. The stream cannot tell that failure from damaged data at an honest
point, so damage there is reported as `SEEK_INDEX_DEGRADED` too and costs a decode of
the prefix before the `CorruptionError`. That is the cost side of treating the index as
an accelerator: the error is the same, only later. Later
seeks use only the points found by a decode from the start, and a size query decodes to
the end. A decode in progress that began at an index point restarts from such a point,
so the read, seek or size query that found the lie returns the right bytes and the right
position. Ruled by davi on 2026-10-20: the index is only an accelerator, and a file that
zstd or gzip decodes is not refused. A lie is caught once a decode passes the first unit
start the index lists after it, or reaches the end. Not caught: a cold seek past the lie
followed by a read to the end (every later unit is genuine, and the decode agrees with
the index's shifted offsets); the bytes a decode returned, and a size the index gave,
before the decode reached that unit start or the end; and, once a table over the cap
has been thinned, a lie at a unit start the table no longer holds (the check compares
only points the table holds, so it costs no more memory than the table), until the
decode reaches a start the table kept or the end. A size asked only after a decode
reached the end is the decoded one, and the index is then never read, so that order
reports nothing. Where the index and a decode put two different compressed offsets at
one output offset, nothing is proved (an empty lzip member makes that pair in an honest
file): the decoded point is kept, and the check above catches the lie at the next unit
start. A diagnostic for an ambiguous trailer walk was considered and not taken: an
attacker who controls the trailers can avoid it. Public:
[the integrity guarantee](../docs/errors-and-diagnostics.md#damaged-archives) and
[where the guarantees stop](../docs/security.md#where-the-guarantees-stop). Tests:
`tests/test_seekable_streams.py::test_lzip_cold_seek_trusts_a_self_consistent_trailer_chain`,
`::test_xz_cold_seek_trusts_a_self_consistent_block_index`,
`tests/test_zstd_seekable.py::test_cold_seek_trusts_a_self_consistent_table`,
`::test_a_forward_read_that_contradicts_the_table_drops_it`,
`::test_a_seek_into_a_misplaced_frame_drops_the_table_when_the_decode_reaches_it`,
`::test_a_point_where_the_decode_fails_drops_the_table`,
`::test_an_error_that_is_no_verdict_on_the_data_keeps_the_table`,
`tests/test_bgzf_seek.py::test_bgzf_cold_seek_trusts_the_block_sizes`,
`::test_a_forward_read_that_contradicts_the_walk_drops_it`,
`::test_damage_at_an_honest_block_raises_after_the_walk_is_dropped`.

### Windows directory sources

Windows has no `O_NOFOLLOW` and no descriptor-based `scandir`, so the walk scans
subdirectories by path: a subdirectory swapped for a junction or symlink between its
parent's scan and its own lists the target's entries. Reads are still refused where the
listing recorded an identity. For an identity-less member the reparse check covers only
the leaf and runs after the open, so a junction swapped in above it, or a swap racing
the check, reads a same-size file outside the root. Both inferred from the code, not
measured. Public: [where the guarantees stop](../docs/security.md#where-the-guarantees-stop).

### Nested-archive amplification

Two kinds of recursion into archives inside archives, with different answers.

**The caller recurses.** A caller that opens a member stream as an archive starts a new
reader, with its own limits. A zip quine loops only if the caller loops. Opened with
`open_archive(parent=outer)`, the reader joins the outer reader's nest
(`archivey.internal.nesting`): it keeps every limit it would have alone (its own ratio
against its own size, its own decoder memory, metadata, key derivation and spool), and
the nest's account adds three totals from the outermost reader's config. Members:
each `parent=` reader draws the members it registers against `max_members`. Ratio: each
outermost or `parent=` reader adds the growth of its one-pass high-water mark (the
largest of its container stream guard, its member read tally and its largest single
extraction), and the sum is held to `max_ratio` times the outermost archive's trusted
size, so a compressed archive of compressed archives cannot compound the ratio; a lone
reader is never judged by it, and re-reads add nothing. Decoded bytes: every byte any
reader decodes, against `max_nest_decoded_bytes` (default off). A child's config can
tighten the totals, never loosen them. Depth counts both kinds of nesting
(`MAX_NESTED_DEPTH`). Unlinked opens get none of this: the caller bounds depth and total
size. Public: [security.md §Hardening](../docs/security.md#hardening). Tests:
`tests/test_nest_limits.py`.

**A format recurses.** `ReaderContext.open_nested` lets a format reader read an archive
stored inside its own (a `.deb`'s data tar, a `.pkg`'s payload) as members of the outer
one, up to `MAX_NESTED_DEPTH` (8) levels, with no caller in the loop. These levels share
one budget for each limit (maintainer ruling, 2026-11-08: "charge across the nesting"),
so 8 levels cannot use 8 times the caps:

- `max_metadata_bytes`: what an inner level keeps beyond the members it hands out (held
  members, `charge_metadata` tables, archive comments, late link targets, sparse maps)
  counts with the outermost listing while that level is open. Its members count once,
  in the outermost listing.
- `max_decoder_memory`: an inner level's decoders get the cap less the largest working
  set each enclosing level declared by the time the inner archive's first byte was
  decoded, since the outer decoders run while the inner ones do. Reading that byte
  first makes a member decoder that reads its own header (xz, LZMA Alone, zstd from
  `ReaderContext.decompress`) declare before the inner cap is set. A level's largest
  declaration stands for the level, ended decoders included, so the count errs toward
  refusing. Within one level the cap is still one decoder's. xz, LZMA Alone and zstd
  declarations are recorded from the first block header, the stream header and each
  frame header, and a pbzx stream's from the first block header of each xz chunk; a
  later xz block with a larger dictionary is checked by liblzma against the level's cap
  alone.
- `max_decoded_bytes`: an inner level's listing count has the enclosing level's count as
  its parent (`ListingDecodeCount`). While the outer listing runs on the same thread,
  every byte an inner decode stage produces is drawn from the outer count, also when
  the outer walk drains an inner member's data, so one listing pass of the outermost
  archive decodes at most the cap across all its levels. The outer walk does not draw
  that member data again (`_PluginAdapter._decoded_stream`, `ReaderContext.read_nested`
  for the `.deb` control files it reads whole), so each byte counts once. A `.pkg` with many
  payloads otherwise decoded payload count times the cap, and a `.deb`'s tar headers
  went uncharged to the outer listing. An inner walk outside the outer listing (an
  `open_member` that reads a payload again) counts on its own count alone, as any
  reader's member read does. An inner reader over a seekable view of the outer
  source (a `.deb`'s tars on a plain file, `_view_of_taken`) reads the
  outer source's own bytes, not decoded ones: it charges what its codec decodes, and
  nothing for stored bytes, as a plain `.tar` does (maintainer ruling, 2026-11-22:
  bytes not read do not count). The outer walk does not drain that member data
  (`_NestedData.on_demand`), so a plain data.tar's stored bytes are read only when a
  caller reads them. The view is taken only when the source holds the bytes the ar
  header gives; otherwise `take()` reads them and raises `TruncatedError` at the cut.
- `max_ratio`: every level is held to the ratio of the outermost archive's compressed
  size (or the bytes taken from it so far, from a pipe), not of its own input, so a nest
  of `n` levels decodes at most `n` times the ratio of the caller's bytes, not the ratio
  to the `n`-th power. The members the walk yields count toward the outermost reader's
  own guards, which hold the total output as before.

`max_members` needs no change: every inner member reaches the outermost listing, which
counts it. These readers draw decoded bytes from the nest's account, and add nothing to
the nest ratio: their bytes are in the outer reader's number. Code:
`archivey.internal.nesting`, `ListingLimitTracker._charge_outward`,
`ListingDecodeCount` (its `parent`), `_PluginAdapter._nested_config`,
`BaseArchiveReader._trusted_source_size`, `_view_of_taken`,
`_NestedData.on_demand`.

### Reads have no output bound

`max_extracted_bytes` and `max_entries` apply to `extract` only, so by default a
`read()` of an honest 1 GiB member holds 1 GiB. A caller caps one call with
`read(member, max_bytes=)`, which raises `ResourceLimitError` for a larger member:
before decoding when the size is recorded, and at the first byte past the cap otherwise.
A stream from `open()` has no cap, as its caller chooses how much to read. `max_ratio`
does hold reads: each member stream is held to the per-member and archive-wide ratios
(`bomb_tracker.MemberRatioCheck`, one `ReadRatioTally` per reader), so a scan or hash of a
bzip2 or xz bomb stops within a step past 5 MiB. A member whose data is the archive
stream's own bytes (every TAR member but a sparse one) gets no guard: it cannot pass 1:1
and a compressed stream is held as a whole. It counts toward the archive-wide total at its
recorded size when its stream is handed out. The total counts each member the caller
reads, so a link `open()` follows and a RAR file copy count as themselves, not as the
member whose data they hand out: many hard links or symlinks to one file, many XAR files
over one heap range or many ISO records over one extent stop at the archive-wide ratio
together. A link to stream bytes is judged at its recorded size when its stream is
handed out. The archive-wide rule divides by the archive's size when it is known, and
otherwise by a live count (see [Extraction bombs](#extraction-bombs)): the bytes taken
from a pipe, or the furthest offset a seekable stream of unknown size has reached. The
live rule waits for `live_ratio_activation_threshold` (256 MiB), so before that only the
per-member rule holds reads from such a source. A container inside a compression stream
(a `.tar.gz`) holds its whole decode, listing included, to the archive-wide ratio
(`bomb_tracker.DecodeRatioGuard`), since listing it decodes everything, all but the
bounded look at a TAR's padding (`leave_out_padding`, about 4 MiB once); the stream
`open_stream()` returns gets the same guard against its source's size
(`core._hold_stream_to_ratio`: the size hint; else, when seeks are cheap, a seek to the
end; else the bytes the codec has taken, the furthest offset on a source whose seek may
re-decode or refuses the seek to its end, the bytes pulled from a pipe). A sequential
format handler's walk is held the same way to what it decodes by itself
(`format_adapter.SequentialReaderAdapter._ratio_guarded`): the layers that
`ForwardStream.decompress()` opens share one total, each layer counted at the furthest
offset it decoded, so nesting a payload in another does not multiply the bound; a
member's decoded data (`MemberSpan.data`), drained by listing too, counts toward a
second total keyed by the member's place in the walk, so a walk started over adds
nothing. **Residual:** each level is judged on its own, against the same denominator:
the outer compression stream, the `decompress()` layers, the decoded member data, and
member reads (`ReadRatioTally`). Their totals add up, so one archive can decode about
one `max_ratio` of its size per level, not one in all. Chunk untrusted payloads. Tests:
`tests/test_compressed_container_ratio.py`,
`tests/test_format_api_sequential.py::test_decompress_part_way_listing_is_held_to_the_ratio`,
`::test_decompress_part_way_layers_share_one_ratio_count`,
`::test_decoded_data_drained_by_listing_is_held_to_the_ratio`,
`::test_decoded_data_read_is_held_to_the_ratio`,
`::test_decoded_data_of_all_members_shares_one_total`,
`::test_decoded_data_listed_again_counts_once`,
`tests/test_member_read_ratio.py::test_a_seekable_zip_of_unknown_size_is_held_to_the_live_ratio`,
`tests/test_shared_data_total.py`. Public: [security.md §Where the guarantees
stop](../docs/security.md#where-the-guarantees-stop).

### Volume discovery trusts the folder

Opening one part of a set by path reads the other parts beside it
(`internal/volumes.py` `discover_volume_siblings`, and the RAR reader's own walk). A part
found that way that is a symlink is refused, so a user who can only add files to a
shared folder cannot point a planted `x.part2.rar` at a file the caller can read and they
cannot, and have its bytes come out inside an extracted member. The check is an `lstat`
at discovery; the parts are opened by name afterwards (`join_volumes` reopens them, and
`unrar` opens RAR volumes itself), so the same writer can swap a checked part for a link
before the read. That is the swapping writer of §1, here for the folder beside an archive
path rather than a directory source, and it is not defended. A hard link looks like any
file and passes; Linux's `protected_hardlinks` stops an unprivileged user making one to a
file they cannot read, macOS does not. `ArchiveyConfig(discover_volumes=False)` reads a
path as the one file it names. `unrar`, run on volume 1's path, may still open later
volumes by name, but a member that continues into a volume archivey was not given is
refused before `unrar` reads it. Public:
[security.md §Hardening](../docs/security.md#hardening).

### A probe can fabricate a member

When a content probe's identification is wrong (see
[detection](#detection-is-bounded-and-says-when-it-guessed)), the listing shows one
fabricated member, a full read raises, and up to 64 KiB of fabricated output may be
returned before the raise. It is never a silent success, and it carries
`PROBE_FORMAT_UNCONFIRMED`. Public: [`docs/formats.md`](../docs/formats.md) §Detection.

### The unar password is on its command line

`unar` takes a password only on argv, so under `unar` it is visible to other local users
in `ps` and `/proc/<pid>/cmdline` while the process runs. Accepted by the maintainer
(2026-09-26, "fine in most cases"). Because `"auto"` is the default, a caller without
RARLAB installed gets this without choosing it. `RarDecompressor.UNRAR` rules it out. A
caller *with* RARLAB never gets it: since 0.4.0 `"auto"` never reads with `unar` when a
RARLAB binary is found. A read that needs no password passes none
(`_member_needs_password`): the member and the headers are plaintext, and in a solid
archive no encrypted member comes before it.
Public: [hardening](../docs/security.md#hardening).

### A self-extracting archive's stub is not run

A self-extracting archive (a 7z, RAR or ZIP SFX, a makeself `.run`) holds an archive
behind a program: an executable stub, or a shell script. archivey reads the archive and
never runs the program, so what it lists is what the archive holds, not what running
the file would put on disk. A hostile stub can write other files, change or skip the
ones listed, or do anything else a program can do, and nothing in the archive tells.
Even a stub that only extracts can read its payload another way than archivey does: a
makeself script trusts its own `skip=` and `filesizes=` lines, which archivey parses but
does not execute. Accepted by the maintainer (2026-11-08): reading the payload is the
job, and judging the program is a malware scanner's. Public:
[security.md §Where the guarantees stop](../docs/security.md#where-the-guarantees-stop).

### A remote object replaced at the same length is not detected

An object can be replaced while archivey reads it through an fsspec range source, such
as an upload under the same name during a long extraction. Later fetches then return
bytes of another file. A fetch that comes back shorter than its range raises
`SourceChangedError`, so a shorter replacement is caught. Over HTTP, an answer that
names the object's size (a `206` or `416` `Content-Range`, a whole answer's
`Content-Length`) is checked against the size at open, so a longer replacement is caught
too. The `ETag` and `Last-Modified` of each answer are checked against the first ones
from the same address, after redirects: every one that both answers have must differ,
because mirrors and servers behind one address can give one file different `ETag`
values. So a replacement within the same second (one `Last-Modified`) is missed. So is
one behind a server that redirects each request to a new address, whose first answer
there has nothing to be compared with: the advisory below is recorded for any redirect.
The advisory is decided from the answer that gives the size, before any data is read, so
a server that names a version there, but whose range answers have no such header or are
redirected, is neither checked in full nor reported. On S3 (`s3fs`) and Google Cloud
Storage (`gcsfs` 2026.7 and later) each request is held to the version seen at open, so
no replacement is missed there. Without those headers, and on other stores, a
replacement of the same length returns full ranges and nothing in the requests shows it,
nor does a longer one on other stores: `cat_file` reports no total size, and a size
request per fetch would double the request count. Member data with a checksum is checked
when it is read to the end, so a change there most often raises `CorruptionError`; other
bytes, such as an index, a TAR member or a partly read member, may come from the new
file with no error. archivey records the advisory `SOURCE_CHANGE_UNDETECTABLE` at open,
so but for that server silence means "checked". Accepted by the maintainer (2026-10-25,
design §Decisions by the maintainer, item 3). Public: [remote.md §If the remote file
changes](../docs/remote.md#if-the-remote-file-changes).

### A file system's own error can carry a URL's credentials

archivey removes a URL's `user:password@`, and an http(s) query, from the names and
messages it writes itself (`display_url` in `internal/remote.py`). An I/O error the fsspec
file system raises propagates unchanged
([DR-15a](design-rules.md#dr-15a-translate-archive-problems-let-io-problems-through)), so
a missing object's `FileNotFoundError` can carry the URL as given, secrets included.
Contract: `docs/remote.md` §"Credentials in URLs". Accepted by the maintainer
(2026-11-11): rewriting another library's exceptions loses information. Public:
[remote.md §Credentials in URLs](../docs/remote.md#credentials-in-urls).

## 5. Open design gaps

### 7z password confirmation on a late CRC

The shapes [confirmation](#7z-password-confirmation) cannot settle early, all with
several candidates: a 7z Copy, PPMd, Brotli or filter-only chain whose only CRC is at the
folder end; any ZIP, 7z or RAR3/4 unit where more than one candidate survives the bounded
probe, which then walks to the end anchor once per survivor; and a stored RAR3/4 member,
decrypted in full once per candidate. Each costs time proportional to the unit, once per
candidate, and only when the caller passes a list. For 7z, an O(1) check on the AES
padding at the end of the packed stream settles a single static password for a folder
with 4 or more zero padding bytes, about three folders in four from 7-Zip or py7zr
([7z handbook](formats/7z.md)). With several candidates it only breaks a tie the anchor
leaves: the writer chooses the last block, so a crafted archive can make a wrong
candidate pass it. Those still walk once per candidate.

### DMG runs decoded once are free

A DMG member read decodes whole UDIF runs of up to 16 MiB. The reader lists in data
order when listing order would decode a run twice, and charges a run decoded again by
the same stream or the same pass in listing order against `max_ratio` times the file
size ([formats/dmg.md](formats/dmg.md) §2.3). The first decode of each run is free, so a
file of one-block extents, each in its own run, costs up to 4,096 times its output,
bounded by the run count (36 bytes a run against `max_metadata_bytes`). Reads in an
order the caller picks are charged within each stream only: re-decoding across members
there is the caller's own work. Charging every first decode would refuse honest images
(5,000 files of 200 bytes decode 519 MB from a 649 KB image in random order).

### OSS-Fuzz

Onboarding waits until archivey has more users, since OSS-Fuzz expects a project with a
real user base. The bar for calling archivey safe (threat model, adversarial corpus,
coverage-guided fuzzing, disclosure process) is met without it.

### Bounded recursion helper

"Index my backups", the founding use case, recurses into nested archives. A recipe exists
([`docs/recipes.md`](../docs/recipes.md) §"Checking uploaded archives"): a depth limit and one byte
nest shared across levels through `open_archive(parent=)`. A library helper for bounded
recursive processing does not exist yet.

### Metadata fidelity

PAX xattrs survive only in `extra["tar.pax_headers"]`; ACLs, macOS resource forks and
NTFS ADS are not read. Promoting them to first-class fields on read is additive.
Applying them at extraction interacts with the policies. Full fidelity binds when
writing lands (possibly after 1.0), and must be a day-one decision of the writing design
([`investigations/archive-writing-design.md`](investigations/archive-writing-design.md)).

## 6. Index of old register ids

| Old id | Title | Now |
| --- | --- | --- |
| O1 | Listing-time metadata bombs | [Listing](#listing); unbounded reads: [Reads have no output bound](#reads-have-no-output-bound); glob reads: [RAR reads by glob-named member](#rar-reads-by-glob-named-member) |
| O2 | Case and Unicode-normalization collisions | [Names are safe](#names-are-safe-on-the-target-filesystem) |
| O3 | Windows reserved names, trailing dots and spaces | [Names are safe](#names-are-safe-on-the-target-filesystem) |
| O4 | NTFS alternate data streams | [Names are safe](#names-are-safe-on-the-target-filesystem) |
| O5 | Fuzzing | [Parsers survive hostile bytes](#parsers-survive-hostile-bytes), [OSS-Fuzz](#oss-fuzz) |
| O5 (accelerator hang) | | [Accelerators on by default](#accelerators-on-by-default-and-unbounded-in-time) |
| O5 (ISO directory cycle) | | [Parsers survive hostile bytes](#parsers-survive-hostile-bytes) |
| O5 (`"."` root poisoning) | | [Extraction stays in the destination](#extraction-stays-in-the-destination) |
| O6 | Nested-archive amplification | [Nested-archive amplification](#nested-archive-amplification), [Bounded recursion helper](#bounded-recursion-helper) |
| O7 | Names the filesystem cannot represent | [Names are safe](#names-are-safe-on-the-target-filesystem) |
| O8 | 7z wrong header password gives an empty archive | [Integrity verdicts](#integrity-verdicts-come-from-reads) |
| O9 | Attacker bytes reaching the terminal | [Terminal](#attacker-bytes-reaching-a-terminal-are-inert) |
| O10 | Content probe fabricates a member | [Detection](#detection-is-bounded-and-says-when-it-guessed), [A probe can fabricate a member](#a-probe-can-fabricate-a-member) |
| O11 | Detection-time decode work | [Detection](#detection-is-bounded-and-says-when-it-guessed) |
| O12 | 7z password confirmation | [7z password confirmation](#7z-password-confirmation), [late CRC gap](#7z-password-confirmation-on-a-late-crc) |
| O13 | 7z `NumUnpackStreams` allocation | [Listing](#listing) |
| O14 | 7z encoded-header nesting | [Listing](#listing) |
| O15 | Tar extended header sized an allocation | [Allocations sized by a header field](#allocations-sized-by-a-header-field) |
| O16 | ISO directory record sized an allocation | [Allocations sized by a header field](#allocations-sized-by-a-header-field) |
| O17 | Seek trusts the xz/lzip/zstd/BGZF/mgzip/bzip3 index | [A seek trusts the file's own index](#a-seek-trusts-the-files-own-index) |
| O18 | Archive chooses the key-derivation cost | [Key derivation](#key-derivation) |
| O19 | Data-stored symlink target sized an allocation | [Listing](#listing) |
| O20 | 7z BCJ2 in pure Python | CPU: [No CPU or wall-clock bound](#no-cpu-or-wall-clock-bound); memory: [Decoder memory](#decoder-memory) |
| O21 | Directory source changed between listing and reading | [Directory sources](#directory-sources-changed-concurrently), [Windows directory sources](#windows-directory-sources) |
| O22 | A later member turns an extracted symlink into an escape | [A later member cannot make an extracted symlink escape](#a-later-member-cannot-make-an-extracted-symlink-escape) |
| C1 | RAR data through an external program | [External programs](#external-programs-get-a-fixed-command-line), [unar password](#the-unar-password-is-on-its-command-line) |
| C2 | Warnings that should be data | [Errors are typed and honest](#errors-are-typed-and-honest) |
| C3 | Metadata fidelity | [Metadata fidelity](#metadata-fidelity) |
| C4 | Free-threaded Python | [Concurrent member streams](#concurrent-member-streams-are-race-free-where-declared) |
