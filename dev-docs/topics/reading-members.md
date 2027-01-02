# Opening an archive and reading its members

**In one minute.** `open_archive()` gives a reader, and the reader gives members and
their data in the same way whatever the format. Three rules hold everywhere. A list of
members is complete or says that it is not. An error in one member's data belongs to
that member, and the rest can still be read. And a link is followed only inside the
archive. The guide's [life of an open](../guide/03-life-of-an-open.md) and [readers and
members](../guide/04-readers-and-members.md) pages walk through the code, and users read
[`docs/opening.md`](../../docs/opening.md) and
[`docs/reading.md`](../../docs/reading.md).

Neighbouring pages, each with its own Guarantees: [passwords](passwords.md),
[volumes](volumes.md), [limits](limits.md), [archives inside
archives](nested-archives.md), [salvage mode](salvage.md) and
[verification](verification.md), and [`access-modes.md`](access-modes.md) (one pass or
any order), [`concurrency.md`](concurrency.md) (threads, passes, closing),
[`member-model.md`](member-model.md) (what a member's fields mean) and
[`member-streams.md`](member-streams.md) (what a stream's `read()` promises).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows are the
contract. Rows also stated in `docs/` change only together with it. Everything else on
this page describes how it works today and may change.

**Opening**

| Guarantee | Why |
| --- | --- |
| **An argument that says something about the archive is refused when it cannot be true. One that offers something is not.** `format=` for a directory, or `DIRECTORY` for a file, raises `ArchiveyUsageError`. A `password=` that the format has no use for is reported as a diagnostic, and a password function not even that | Overruling "this is a ZIP" would give the caller another tree than the one they asked for. One list of passwords can serve a folder of archives |
| A `format=` skips detection. The same archive is read whether its format was named or found, for a self-extracting archive too, under the default detection budget | What an archive holds must not depend on how it was opened |
| A type checker sees the access mode: `streaming=True` or `open_pipe()` gives a `ForwardArchiveReader`, which has no `members()`, `get()`, `open()` or `read()`. At run time every reader is an `ArchiveReader`, and those four raise | The mistake shows in the editor. The two classes are not for `isinstance` |
| A file object that the caller passes in is never closed by archivey. When the caller closes it too early, the next read raises `ArchiveyUsageError` | It is the caller's. Damage would be a wrong answer |
| A reader keeps the `config=` it was opened with. The one setting that a call can replace is `extract_all(limits=)` | A limit cannot change under a listing that was already checked against it |

**Listing**

| Guarantee | Why |
| --- | --- |
| **`members()` returns the whole list or raises.** `members_report()` returns what could be listed, with the damage in `error`. A loop over the reader gives those members and then raises | A short list looks like a full one |
| `members_report()` keeps back only damage to the archive (`CorruptionError` and its subclasses). A limit, a password, a diagnostic the policy raises on and an I/O error raise from it | They are not something the archive says about itself |
| The members found before damage can be opened. After damage `get()`, `open()` and `read()` find a recovered member by its name too, and raise the damage for any other name | "Absent" would be a guess, since the name may be in the part that was lost. For a name that repeats, a later copy may be lost as well |
| When the damage is a failed checksum over the archive's whole compressed stream (the gzip trailer of a `.tar.gz`), `get()`, `open()` and `read()` raise it for every name. A member from `members_report()` still opens | That checksum covers the members that were listed, and nothing says which of them, so a name lookup that answered would hand out bytes that failed their only check, with nothing said (DR-1; [TAR](../formats/tar.md) Guarantees, the row on a failed checksum of the compressed stream; `verify_all()` fails every file for the same reason) |
| Each member is one object, and every call and pass of a reader gives that same object, in the archive's order. Its diagnostics are counted once, whatever was called and in what order | A program can keep members, and `counts` can be trusted |
| Repeated names are all listed. A name given to `get()`, `open()` or `read()` means the current one, the one that extraction leaves on disk | One name, one answer |
| `get()` returns its default for a name the archive does not have. `open()` and `read()` raise `KeyError` | As a dictionary does |
| A name matches exactly. A folder's name ends in `/`, so `"dir"` does not find `dir/` | A guess would open the wrong one of `x` and `x/` |
| `member in reader` asks whether this reader made the member, reads nothing and works in every mode. A name there raises `TypeError` | Without this, Python would answer `in` with a loop, and use up a pass |
| A reader has no `len()` and no index, and testing a report for truth raises `TypeError`: `report.ok` is the question | Python calls these behind the caller's back. An incomplete list with members in it would pass `if report:` |

**Choosing members** (`members=` of `stream_members()` and `extract_all()`)

| Guarantee | Why |
| --- | --- |
| It takes a function, or any iterable of names and members. A name selects every member that has it, and a member selects itself only | Two copies of a name can both matter to an audit |
| A function is asked about the members in archive order, and can be asked before the pass reaches them: `extract_all()` does it when it has the listing, and `stream_members()` when it [decodes ahead](decode-ahead.md) | Only a choice known up front lets a pass prepare just the members it needs. A caller that must decide at each member can skip it in the loop |
| An entry that matched nothing is reported once as `MEMBER_SELECTOR_UNMATCHED`. It is not reported by a pass that the caller left early or that ended on damage | A misspelt name would look like an empty archive. A member further on might have matched |
| A member that was not selected is not opened, not decoded and asks for no password. Two exceptions: in a solid block it is decoded on the way to a later one, and link targets that are stored as data are read by default ([below](#1-link-targets-stored-as-data)) | The caller pays for what they chose |

**Reading data**

| Guarantee | Why |
| --- | --- |
| `stream_members()` gives each member with its stream, in the archive's order, and keeps no decoded member. A member without data comes with `None`. Of the members that are no links, exactly those that `open()` reads have a stream | A solid archive of any size is read once, in fixed memory |
| **Damage that the format can detect in one member's data raises from that member**: from its stream, or from `open()` in a solid block. The pass goes on, and gives the members after it.  In a solid block they fail too, each from its own read, and the next block reads. Only damage to the archive's structure ends a pass. A format with no checksum on member data (TAR, ISO, ar) hands out damaged bytes without an error | One bad sector should cost one file. The caller learns which |
| A stream from `stream_members()` lives until the pass moves on, and cannot seek, on any format | It would work on some formats only |
| With `seekable_members=True` every stream from `open()` can seek, back too. It may decode again to do so | `reader.cost` tells the price, and code tested on one format works on all |
| `read()` returns all of a member or raises, never part of it. `max_bytes=` is the caller's cap: a member over it raises `ResourceLimitError`, before the member opens when its size is recorded (so also before a password is asked for or a solid block is judged), and at the first byte past the cap otherwise. Without it only the [ratio](limits.md) holds the read | Cut data that looks whole is worse than an error. No default cap: `read()` would fail on ordinary large files |
| A folder without data, a device and an anti-item raise `ArchiveyUsageError` from `open()`, with the kind in `refused_member_type` | Empty bytes would say that the file is empty |
| A stream's `name` is its member's name, and `open_stream()`'s stream has none | Detection uses it when the stream is opened as an archive |

**Links**

| Guarantee | Why |
| --- | --- |
| `open()` and `read()` follow symlinks and hard links inside the archive, in any number of steps, and never outside it. An absolute target and one that climbs out of the archive are left alone, with no target member | A reader must not read the caller's disk |
| A link that leads to no data raises `LinkTargetNotFoundError`, a loop included. `reason` says which: the archive has no target (`NOT_RECORDED`), it could not be read (`UNREADABLE`), or it leads nowhere (`UNRESOLVED`) | The second can work with a password or a package. The others cannot |
| **A hard link means the last member of that name before it.** One that names only a later member has no target | It is what TAR writes and what `tar` and `unrar` do, and it is the same in every format and mode |
| A symlink means the current member of its target's name, seen from the link's own folder. During a one-pass read, `link_target_member` is filled in when the pass ends | A symlink is a path, looked up when it is used. A target can come later than its link |
| **A link whose target cannot be read costs only that target.** It is listed with `link_target` `None` and a `SYMLINK_TARGET_UNAVAILABLE` that says why, and the rest of the listing goes on. A diagnostic policy that raises on that code, and a spent listing limit, still stop it | One bad link must not hide an archive |
| A hard link's `link_target` is written the way member names are, so it equals the `name` of its target. A symlink's is as stored | The first is a reference, the second is content |

**While it reads** (`on_source_read=`)

| Guarantee | Why |
| --- | --- |
| It is called in the caller's thread, about once for each `source_read_step` bytes that archivey reads from the archive's file, and for every read when that is `0`. For an `OpenFile` it is called before and after each request | A progress bar during detection and listing too, where nothing else moves |
| `bytes_read` never goes down, and can pass the size of the file, since some parts are read twice. `position` is where the read ended in the file | Which of the two to show is the caller's choice |
| What `unrar` reads itself is not reported | archivey does not see it |
| An exception that it raises stops the call and reaches the caller, and every later read of the file raises it again, also when an extraction goes on past failed members | It is a way to cancel |
| A `StopIteration` that it raises, or that `on_diagnostic` or a password provider raises, arrives as a `RuntimeError` with the original as its cause | Out of a member iterator it would end the caller's loop as if there were no more members (DR-1, as in PEP 479) |

## 1. Link targets stored as data

ZIP, 7z and RAR 1.5 to 4 keep a symlink's target as the member's data.
`ArchiveyConfig.read_link_targets` decides when archivey reads it.

- **`True`, the default:** a listing, and a pass that reaches its end, read every such
  target, selected or not. That can decode data nobody asked for and ask for a password.
  The answer is then the same in every mode. One limit: in RAR 1.5 to 4 archivey reads
  only a target that is stored uncompressed, that it can decrypt itself, and whose
  volumes were all found. The others are reported as `target_data_compressed`,
  `target_data_encrypted` and `target_data_split_across_volumes`.
- **`False`:** archivey reads none by itself, and reports nothing. `open()` on a link
  reads the target it follows. `extract_all()` calls `filter` and `members` first, with
  `link_target` still `None`, reads the target only for a link that both accept, and
  then calls `filter` once more with the target.

**A target that cannot be read** costs that link its target and nothing else. The link
is listed with `link_target` `None` and one `SYMLINK_TARGET_UNAVAILABLE`, whose `reason`
says why. The ones that every format can give:

| `reason` | What happened | `open()` on the link raises |
| --- | --- | --- |
| `password_required` | It is encrypted, and no password fits | `EncryptionError` |
| `target_too_long` | Over 4096 bytes. It is not cut short, and a declared size over that is not decoded at all | `LinkTargetNotFoundError` |
| `target_data_damaged` | The data failed its check, was cut, or outran its declared size | `CorruptionError` or `TruncatedError` |
| `target_data_unsupported` | A method or a flag archivey does not decode | `UnsupportedFeatureError` |
| `package_not_installed` | The method needs a package | `PackageNotInstalledError` |
| `resource_unavailable` | The system had no memory or process for it | The same error, while the shortage lasts |
| `reparse_data_unrecognized` | A Windows link whose data is no link | Nothing: a file is listed as a file with that data. A folder stays a link without a target |

A ZIP read from a pipe also gives `target_not_kept`, for a target that is not one line
of text, and `target_over_ratio_limit`, for one whose data is past `max_ratio`
([zip.md](../formats/zip.md) §5). A link whose data the pass went past unread gets no
report.

The code is in `STRICT`, also for a package that is missing: under `STRICT` every member
can be vouched for, and this one cannot. Opening the link reads the target again. A
one-pass read reports it at the link, before it gives the link out, so a pass left early
has still reported what it met.

**A Windows link** is stored as a buffer with its own header, which says how long it is.
archivey reads that much and one byte more. A member that has the link bit and other
data, or data past the buffer, is a file: `stream_members()` finds that out when it
reaches the member, and gives the stream with all of it. With `read_link_targets=False`
it cannot, so a one-pass extraction fails that member rather than write an empty link.

## 2. One listing for a reader

The format's walk over the archive runs once. Every call shares its result: members are
registered as they come (their id, their checks, their share of the limits), links are
resolved once the walk ends, and only then is the list published. `is_current` is set at
the same moment, also when the walk ended on damage, so the recovered members have their
final value for what was found. A ZIP on disk whose index lists two copies out of order
sets it before the first member, from the index.

A walk that stopped for a reason other than damage (a limit, Ctrl-C, a policy) publishes
nothing. In random access the next call walks again, and does not repeat the diagnostics
it gave before. A one-pass reader cannot walk again, and later calls raise.

**The end of the walk is not the end of a pass.** A pass resolves links when its own
caller has passed the last member. A `break` before that leaves them open, and
`members_report()` then finishes the pass.

**What `file_copy_streams=False` does.** RAR can store a file as "the same as an earlier
one". `stream_members()` gives the bytes again by default. With `False` it gives `None`,
and keeps nothing for them. The source is `link_target_member`.

## 3. Keeping what a seek decoded

A stream opened with `seekable_members=True` over a member that has to be decoded keeps
nothing until its first step back. From then on it keeps what it decodes, the first 8
MiB in memory and the rest in one temporary file, so moving around in it decodes each
part once. The bytes count against `SpoolLimits.max_seek_bytes`, one allowance for the
reader and all archives opened inside it, and are given back when the stream closes.
When there is no room, or the disk is full, it stops keeping and decodes again. Nothing
raises. A member stored without compression is not kept, except in a compressed TAR,
where a step back would decode the whole stream again. Which streams have cheaper ways
to seek is in [`seeking.md`](seeking.md).

## 4. Decisions

- **A name in a selection means every member with that name**, while `get()` gives one.
  A selection answers "does this one belong", and leaving out the earlier copies
  without a word would surprise a caller who reads or extracts them.
- **A pass hands out a member before its link is resolved**, when the target comes
  later. Rejected: holding such members back to the end, which changes the order and
  keeps them in memory. `scan_members()` finishes the pass for who needs them resolved.
- **The config is an argument, never ambient.** Rejected: a context variable, which a
  worker thread does not see and which nobody finds at the call.
- **`get()`, not `reader["name"]`.** Names repeat, and Python calls the container
  methods by itself.
- **Following by name for symlinks, by order for hard links**
  ([DR-19](../design-rules.md#dr-19-prefer-one-structural-invariant-over-many-string-checks)).
- **Link targets are read by default**
  ([DR-8](../design-rules.md#dr-8-defaults-are-complete-and-consistent-laziness-is-an-explicit-opt-in)).
- **Two booleans for costly things** ([ADR
  0003](../decisions/0003-member-streams-opt-in.md)). There is no attribute that tells
  which were passed.
- **`ArchiveStream` and `MemberPass` cannot be built by callers.** They are names for
  annotations and `isinstance`, so how a stream is built can change.

## 5. Verify

```bash
./scripts/test.sh tests/test_member_stream_contract.py tests/test_report_truth.py \
    tests/test_damaged_member_pass.py tests/test_member_selector.py \
    tests/test_link_target_cap.py tests/test_damaged_link_target.py \
    tests/test_link_parity_property.py tests/test_source_read_progress.py
```
