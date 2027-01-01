# Extracting to disk

**In one minute.** `extract_all()` writes an archive's members into a folder. The
archive may be hostile, the folder may hold things already, and the disk may treat two
names as one, and still nothing may land outside the folder, nothing may be lost without
a word, and the same archive should give the same files on every system. One class does
it for every format, `ExtractionCoordinator` in `internal/extraction.py`, in one pass
over the members. The name checks are in `internal/filters.py` and the limits in
`internal/bomb_tracker.py`. Users read [`docs/extracting.md`](../../docs/extracting.md),
and how each protection works, what stays open and which test holds it is in
[`threat-model.md`](../threat-model.md#extraction-stays-in-the-destination).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows are the
contract. Rows also stated in `docs/` change only together with it. Everything else on
this page describes how it works today and may change.

**Where it writes**

| Guarantee | Why |
| --- | --- |
| **No member is written outside the destination, under any policy**, and none replaces the destination itself. A name with `..` in it, a device, a pipe or a socket is refused | It is the reason to call this and not a loop over `read()` |
| **Nothing is written through a symlink that the same extraction made**, wherever it leads, also under `TRUSTED` and in a dry run. A symlink that was in the destination before is followed while it stays inside, unless its own way goes through one that the extraction made | An archive must not choose where a later member lands. The caller's own links are the caller's choice |
| **Nothing outside the destination is changed through a link that the same extraction made**: no mode, time or owner is set there, and no hard link is made to a file there | A later member could turn a finished folder into a link, and the folder's mode would land on the caller's files |
| A symlink that leads out of the destination is refused, and one that a later member makes lead out is removed, before the next member is written. One exception: under `TRUSTED` a target that starts with `/` is written as stored | Programs that copy or read the tree afterwards follow it. A root filesystem image is full of absolute links, and its caller asks for `TRUSTED` |
| A symlink to a Windows drive or network path is refused on every system | Windows would follow it out. The same archive gives the same result everywhere |
| A hard link gets the content of the earlier member it names, wherever that was written. When that member was refused, so is the link | Or a refused file would come in under the link's name |
| The checks run after the caller's `filter`, on the name it returned | A filter can save a member by renaming it, and cannot turn the checks off |

**Names**

| Guarantee | Why |
| --- | --- |
| Under `STRICT` and `STANDARD` a name gives the same result on every system: written, rewritten or refused. One exception: a dot or space at the end under `STANDARD`, which Windows drops. The list is in [`docs/extracting.md`](../../docs/extracting.md#what-each-policy-does-with-unusual-members). `TRUSTED` writes the name as stored and lets the system decide | A name that works on the developer's machine must not fail, or open a device, on a user's |
| A rewritten name shows in the result, with the name before it (`presented_name`) and what was done (`rewrites`), and an escaped one can be turned back | A program that looks for the stored name has to find its file |
| Under `STRICT` and `STANDARD`, two names that differ only in case, in how Unicode writes a letter, or in a dot or space at the end count as one file on every system | On macOS and Windows the second would replace the first without a word |
| When the disk makes two spellings one entry (`Docs` and `docs`), every member written there is reported in the spelling that this run used first, under every policy: `Docs/a`, then `docs/b`, gives `Docs/a` and `Docs/b`. An entry that was there before the run keeps the spelling it has on disk, and a result can spell it otherwise | The paths in the report name the same folder the same way, and nothing looks renamed |
| Names in Arabic, Hebrew and other right-to-left scripts are not refused, and neither are direction marks. Only characters that reorder the text around them are | The first are ordinary names. The others can show `.exe` as `.png` |
| A name that the filesystem refuses fails that member with an `ExtractionError` | It is about this disk and one member, and `on_problem` decides |

**What is already there**

| Guarantee | Why |
| --- | --- |
| `overwrite` decides for every kind of member and for a file in place of a folder on the way to one: `ERROR` fails the member, `SKIP` leaves it out, `REPLACE` puts the new one there, `RENAME` finds a free name. Folders merge. Later members of a renamed folder follow it. A file that the same run wrote, on the way to a later member, fails that member with `ExtractionError` under every value | One setting for every way of being in the way |
| **A folder that holds something is never removed**, also under `REPLACE` | It can hold the caller's files, or members that were just written |
| `REPLACE` of a file or a link swaps it in one step, except that Windows needs a link to a folder removed just before. When writing fails, the old one is still there | Half a file is worse than an old one |
| Under the other three, a file that another program puts there during the run is not replaced, on a filesystem with hard links | Two extractions into one folder must not eat each other's files |
| On Windows a junction counts as a symlink to a folder: `overwrite` decides about the junction, and never about what it points to. A volume mounted in a folder counts as a folder. The destination itself may be a link or a junction | Going through it would change files somewhere else |
| A folder that was there before keeps its mode and its times, and `kept_mode` says so when the archive wanted another mode | The caller's folder is not the archive's to change |

**Repeated names and deletions**

| Guarantee | Why |
| --- | --- |
| **Of members with one name, only the current one is left on disk.** The others are `SUPERSEDED`, which is no failure | An archive that was added to holds the old versions too |
| An anti-item (7z's "this was deleted") deletes only what the same extraction wrote | An archive must not delete the caller's files |

**Problems, and the report**

| Guarantee | Why |
| --- | --- |
| Each member that was tried has one result, in order, and its `status` says what became of it: on disk, left out by a rule the caller chose, refused, or failed with its error. An `OSError` from the filesystem while a member is written is that member's failure too, under every `on_problem` but `"stop"` and `"discard"`, which raise it. A member that `members=` or the filter left out has none | It is the only record of what is on disk. Nothing about a member's outcome is only in the diagnostics |
| A result does not say `EXTRACTED` for content that a later member removed. It becomes `OVERWRITTEN` | The list has to match the disk when the call ends |
| `path` is where the member is, `None` when nothing was written, and `requested_path` is where its name would have put it. When both are set, they differ only when `RENAME` moved it, or a folder it is in, or when its path went through a symlink that the caller had in the destination and a later member replaced that link, or a folder on the link's way: the entry is still in the folder the link named, and `path` says so. That later member can be the one itself: with the link `a -> .`, `REPLACE` writes `a/a` over the link, at `a` | A caller that renames can still join each file to its member |
| **By default every member is tried and the call then raises the first problem**, with the whole report as `error.report`. `"stop"` and `"discard"` raise at once, `"continue"` and `"keep_partial"` return the report | One bad name should not cost the rest, and a caller who looks at nothing must still hear of it |
| No part of a member that failed is left on disk, except under `"keep_partial"`, where the result has the path and the error | A short file looks like a good one. Somebody who saves what they can wants it |
| A limit, a diagnostic that the policy raises on, damage that ends the member list, and an exception from the caller's own `on_progress` or `on_source_read` end the run under every value. What was written stays, except under `"discard"`. | None of these is about one member |
| **Under `"discard"`, an exception leaves the destination as it was before the call**: missing, or an empty folder. A destination that holds anything is refused before the first write, whatever `overwrite` says | Undoing a run in a folder with other files would mean telling the two apart, and putting replaced files back. A process that is killed can leave the staging folder, never half the output in place |
| **`"discard"` raises `TruncatedError` when the archive's end marker was reported missing** (`ARCHIVE_EOF_MARKER_MISSING`, unless the policy ignores it). The other values do not | A TAR cut between two members shows it in no other way, and this value promises the whole archive. The others keep to what GNU tar does, as some writers leave the marker out |
| When the member list is damaged and the archive could be opened, the members before the damage are extracted, and then the damage is raised | As `stream_members()`, `unrar` and 7-Zip do |
| `report.ok` and `report.raise_for_failure()` say whether anything was refused or failed. Testing the report for truth raises `TypeError` | An empty archive's clean report would be false, and a failed one true |

**Permissions, owner, times**

| Guarantee | Why |
| --- | --- |
| setuid, setgid and sticky are dropped and the owner is not set, except under `TRUSTED`. `STRICT` also drops write permission for group and others, and never adds a permission to a file that stores its own. A folder that stores a mode keeps its group and other bits under the same limit, so one stored `0700` stays `0700`, and its owner always gets `rwx`, so that the extracting user can read, refill and delete it (`0555` becomes `0755`, `0644` becomes `0744`). A folder that stores none gets `0755` under `STRICT` and `STANDARD` | An archive from a stranger must not install a program that runs as its owner |
| A folder gets its mode and its times once everything in it is written, also when the run stops early | A read-only folder can still be filled, and writing into it would change its time |
| A folder that no member names, made for a member under it, gets the mode that the umask gives a new folder, under every policy | No member stored a mode for it, so it is made like any folder the caller makes |
| Times are restored as far as the system can, and never fail a member | A date is not worth a file |

**Limits**

| Guarantee | Why |
| --- | --- |
| The run stops with `ResourceLimitError` once it writes more than `ExtractionLimits.max_extracted_bytes`, or more than `max_entries` files, folders and links. A folder that no member names, made for a member under it, counts once, by whatever path a later member reaches it, and is refused before it is made and, under `REPLACE`, before anything is removed to make room for it. Copies that the disk forces for hard links count | A small archive can fill a disk, or use up its inodes |
| A member over `DecoderLimits.max_ratio` fails alone, before any of it is written when the archive records its sizes. The ratio of the whole archive stops the run. The rules are [below](#6-what-the-ratio-is-measured-against) | One odd member should not cost the others. An archive that is a bomb as a whole should |

**Dry run and progress**

| Guarantee | Why |
| --- | --- |
| **`dry_run=True` changes nothing in the destination, reads and checks everything, and gives the report that the real run would give** into the folder as it is now, paths included. A few refusals that only the real disk can give are missing ([below](#7-dry-run)) | It answers "what would this do" and not "is this archive all right", which is `verify_all()` |
| `on_progress` is called at least once for each member that was tried. A large file gives several calls, and only the last has its full size. `members_total` and `total_bytes_estimated` are `None` when nobody can know them | A bar for each file can always be completed |

## 1. The order of the checks

For each member: the selector, the policy's permissions, the root of an absolute name
dropped (`STANDARD`, `TRUSTED`), the caller's `filter`, the checks that no policy lifts
(`check_universal`), the name policy, the first checks again when a name was rewritten,
a collision with a member of this run, `overwrite`, and then the write. The filter works
on a copy, so the member in the result keeps what the archive says. A member that is not
current goes through the filter too and is then left out.

**Two of these are skipped when an earlier step answers them.** A file whose name is
plain (`is_plain_file_name`: ASCII, no segment that any system treats specially) goes
past the name steps, which would each pass it as it is; a filter, `TRUSTED` and every
other kind of member get them all. A folder that a member of this run was let into, with
no symlink on its way, is a *known folder* (`RunPaths.note_folder`): the next plain name
in it is not resolved again. For each member, one `lstat` per folder below the
destination still asks that the same folder is there, by device and inode, and that no
folder on the way is a symlink. The identity alone would miss a folder above it that was
moved out and replaced by a symlink to where it went. So a folder of the destination
swapped for a symlink during the run is refused as before. The destination itself is
resolved for each member that is resolved, so a swap of that is followed, with or
without the skip. Any symlink the run makes or removes, and any folder it removes,
forgets them all. Known folders are POSIX only, and a dry run has none.
`tests/test_extraction_known_folders.py` compares runs with and without both skips.

`archivey.paths.sanitize_names` is a filter that repairs a name where the checks would
refuse it: it drops a root, resolves `..` and drops one with nothing left to climb,
removes reordering characters, adds `_` to a Windows device name, and writes `_` for `:`
and NUL. It leaves a hard link's target alone, because that is a member's name. It does
not touch what `STRICT` alone refuses (a backslash, a control character, bytes that are
no text). `STRICT` refuses DEL and the C1 controls (U+007F to U+009F) as well;
`STANDARD` keeps those, where it rewrites the controls 0x01 to 0x1F.

## 2. Names

- **`C:x` is refused under every policy** and not taken for `x`: it is also an ordinary
  name on Linux.
- **A link target of `\foo` is written on Linux and macOS under `TRUSTED`**, where it
  names a file called `\foo`. The other policies turn it into `/foo`, which leads out.
- **Escaping writes `%XX`** for a byte that is no text and for a character that Windows
  does not allow, and then `%25` for a `%` in the same name. Names that need no escape
  are not touched, so a stored `%E9` stays.
- **Half of a UTF-16 pair** (NTFS allows it) becomes its three bytes: escaped under
  `STANDARD`, as they are under `TRUSTED` on POSIX, which is what 7-Zip writes. A link
  target gets the bytes under every policy, so a link to an escaped name dangles.
- **`STANDARD` keeps a dot or space at the end.** Windows drops it, and the result then
  has the name that is on disk. The system did that and not the policy, so `rewrites` is
  empty.
- **Under `TRUSTED` no two names collide.** Two that the disk joins meet as they would in
  any program, and under `REPLACE` the first one's result becomes `OVERWRITTEN`.
- **Which spellings the disk joins is asked of the disk**, folder by folder, and not
  taken from the system's name. It takes a fixed number of lookups for each new name.
  `RENAME` starts from the member's own spelling: `README`, then `readme (1)`.
- **Windows** gets paths over `MAX_PATH`, read-only files that a later member replaces,
  and links to folders as it needs them. None of that shows in results or messages.

The decisions are [ADR 0013](../decisions/0013-cross-platform-name-safety-policies.md)
and [ADR 0017](../decisions/0017-bidi-override-rejection-is-policy-keyed.md), and the
code for each is in
[`threat-model.md`](../threat-model.md#names-are-safe-on-the-target-filesystem).

## 3. How an entry lands

**A file** is written under a temporary name beside its place, gets its metadata, and is
then moved. Under `REPLACE` the move is `os.replace()`. Otherwise it is a step that the
system refuses when the name is taken (`link()` on POSIX, `rename()` on Windows). When
it is refused, `RENAME` takes the next free name without decoding again, up to 100
times. Without hard links it falls back to `os.replace()`.

**A symlink** is checked first, made under a temporary name and moved, and checked
again. On Windows the first check cannot follow every path. When the second refuses,
archivey tries to put the old link back. **A folder** cannot be moved over a file, so
the old entry goes first. Under `RENAME`, a folder that meets a file or a link gets a
derived name.

**What the disk refuses** is an `ExtractionError` when it is about the name (`EILSEQ`,
`ENAMETOOLONG` and the Windows codes for the same) or about the Windows right to make
symlinks. `EINVAL` is not translated, because it can come from calls that have nothing
to do with a name.

**A free name** is `name (1).ext`: the number goes before the last extension, a dot at
the start is no extension, and it counts up until the name is free on disk and in this
run.

**`collided_with`** is set when a member of the same run holds the name, and only then:
it tells "the archive has two of these" from "something was there before". A member
that an entry on disk kept out under `skip` or `error` holds its name too, without a
file: a later member with the same key gets that entry as `collided_with`, and the
holder is the result whose `requested_path` equals it, with `path` `None`. Under
`TRUSTED` it stays `None`.

**Folders that were there** are recognised however the path reaches them, through the
caller's links too. Several members can name one folder, and the last one written
decides its mode.

## 4. Hard links

A link is made to the file its source was written to. Across devices, and when a file
has as many names as the disk allows, it becomes a copy, and later links use the copy.

**When the source was not selected**, its content goes to the first selected link, with
the link's own mode and times, and never to the source's own name. The archive is read a
second time for that, once for all of them. The link's place is held by an empty file,
so that later members meet it as they would meet the link. A one-pass reader cannot go
back, so there the link fails, after `overwrite` has had its say.

**When the source cannot be read**, all links that wanted it fail together and share a
`failure_group_id`. When only the link's own place is refused, only that link fails, and
the content goes to the next.

**A link to a symlink** is written as that symlink and checked as one. **A chain**
counts by its end: a refused name in the middle refuses nothing after it. A filter that
changes `link_target` of a hard link changes nothing.

A source that a later member replaced is read again, and a one-pass reader fails the
link.

## 5. One pass, and what it learns late

A TAR and every one-pass reader learn that a member is not current when the next one of
that name comes. The earlier copy stays on disk until then, and its result is changed.
This cannot be undone afterwards: a file or symlink of the caller's that the earlier
copy replaced, and what a member in between made of the earlier copy. When the selection
leaves the later copy out, the earlier one stays `EXTRACTED`.

**A symlink whose target the archive does not have** is `LINK_TARGET_UNAVAILABLE`. That
is no failure, and it does not touch what is at its place. A target that exists and
could not be read is a failure. Where only the member's data shows which it is, a RAR
pass, and any one-pass read with `read_link_targets=False`, treat it as a failure.

## 6. What the ratio is measured against

A member's output against its compressed size, when the archive records one. The whole
output against the size of the archive. When that size is not known, against the bytes
read from it so far. Each starts only after a floor (`ratio_activation_threshold`, and
`live_ratio_activation_threshold` for the last), because small or blank beginnings
compress very well.

- **Reading is held too.** `open()`, `read()`, `stream_members()` and `open_stream()`
  use the same two rules. The read that crosses a limit gives none of its bytes, and
  stops within 1 MiB of it. Reading a member twice counts once, and two links to one
  member count twice.
- **A compressed TAR is held as it decodes**, when it is only listed as well.
- **Sizes that the archive records** decide for one member only. They can be wrong, and
  must not stop the run.
- **A size that a pipe claims to have** is not believed. The size of a member that is
  itself an archive is, so an outer archive that lies about it turns the ratio off for
  the inner one, and `max_extracted_bytes` is what holds. Opening it with
  [`parent=`](nested-archives.md) closes that.
- **Not counted:** a TAR member is part of the archive's own bytes, so it has no ratio
  of its own unless it is sparse. A copy for a hard link across devices counts as bytes
  written and not toward the ratio, since the archive did not cause it. What follows a
  TAR's trailer (at most 4 MiB and one read more) does not count either: a tape's
  padding is zeros, which compress about 1000:1.

## 7. Dry run

It is the real run, into a private folder in the system's temporary folder. Files are
read and checked and stay empty there, and links are really made. Before the run looks
at something in the destination, an empty copy of it is made: only what a member's path
meets, and never the whole folder. Paths in results and errors are those of the
destination.

It cannot show what depends on the real disk: permissions and full disks, a filesystem
without links or with other rules for upper and lower case than the temporary one, a
hard link across devices inside the destination, and links that leave the destination
and come back. A link in the destination that the system will not make again in the
temporary folder is an empty file there, and an entry that cannot be copied is missing.

## 8. Progress

`members_done` counts what was tried, also what failed or the filter dropped, so it
reaches `members_total`. `members_extracted` and `members_blocked` count results.

## 9. Decisions

- **Only `reader.extract_all()`.** There is no function to extract an archive in one
  call and none for a single member ([ADR
  0019](../decisions/0019-no-top-level-extract.md)).
- **A refused member does not stop the run.** One stray absolute path is common in
  honest archives.
- **Refuse writing through the run's own links**, although GNU tar and Python's
  `tarfile` do it. None of 82,635 release archives needed it (maintainer, 2026-11-17).
- **A symlink is never replaced by a copy of its target**, as `tarfile` does where links
  are not supported. It fails, and says so.
- **Old revisions cannot be extracted.** `open()` reads them.
- **`"discard"` works only on a missing or empty folder** (maintainer, 2026-12-27; it
  replaces "extract into a new folder and move it" as advice). It stages the run in a
  private folder on the destination's filesystem (`internal/discard.py`). A new
  destination is one rename. An empty one keeps its folder, as it may be a mount point,
  a temporary directory with its own mode, or the current directory, so its entries are
  renamed in one by one. Each move refuses a name that was taken meanwhile. Where
  the filesystem has no rename that refuses a taken name, another program's new empty
  folder that appears at the moment of the move can be replaced, and so can its new
  file where the filesystem has no hard links either. An absolute symlink
  target under the destination is refused, as nothing is there when the link is checked.
  So is a relative one that climbs two or more levels above the destination and comes
  back through its parents' names: the staging folder repeats only the destination's own
  name. When the destination is a symlink to a folder of another name beside it, that is
  the folder's name, so a relative target that comes back through the symlink's name
  (`../link/x`) is refused too, where the other modes create it. No archive is known to
  have one, as it would need to know the name of the caller's own symlink.

## 10. Verify

```bash
./scripts/test.sh tests/test_extraction.py tests/test_cross_os_extraction.py \
    tests/test_symlink_recheck.py tests/test_rooted_symlinks.py \
    tests/test_hardlink_target_rule.py tests/test_extraction_damaged_listing.py \
    tests/test_extraction_keep_partial.py tests/test_extraction_discard.py \
    tests/test_extraction_dry_run.py \
    tests/test_extract_on_blocked.py \
    tests/test_member_read_ratio.py tests/test_cve_regressions.py
```
