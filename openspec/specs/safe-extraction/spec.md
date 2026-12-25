# Safe Extraction

## Purpose

Safe extraction writes archive members to a destination directory while enforcing
non-bypassable path safety, link safety, overwrite rules, permission transforms,
decompression-bomb limits, progress callbacks, diagnostics, and per-member
results. It is the caller-facing path for putting archive contents on disk.

## Related specs

| Spec | Relationship |
| --- | --- |
| `archive-reading` | `open_archive()`, `ArchiveReader`, selectors, reader diagnostics, access methods |
| `access-mode-and-cost` | `extract_all()` as a forward-pass method and streaming legality |
| `diagnostics` | Diagnostic values, retention budgets, watermarks, extraction outcome codes |
| `error-handling` | Exception classes and ordered diagnostic/exception behavior |
| TAR handbook page (`dev-docs/formats/tar.md`, Guarantees) | How many passes over a TAR the hardlinks of an extraction cost |
## Requirements
### Requirement: Per-Reader Extract-All Helper

`ArchiveReader.extract_all()` SHALL expose per-reader extraction with optional
member selection and filtering:

```python
def extract_all(
    dest: str | Path,
    *,
    members: MemberSelector | None = None,
    filter: MemberFilter | None = None,
    policy: ExtractionPolicy = ExtractionPolicy.STRICT,
    overwrite: OverwritePolicy = OverwritePolicy.ERROR,
    on_problem: OnProblem = OnProblem.FINISH,
    on_progress: Callable[[ExtractionProgress], None] | None = None,
    limits: ExtractionLimits | None = None,
    dry_run: bool = False,
    # Deprecated in 0.6.0, removed in 0.7.0: see "One problem setting".
    on_error: OnError | None = None,
    on_blocked: OnBlocked | None = None,
    abort_on: Collection[AbortOn] | None = None,
) -> ExtractionReport: ...
```

The helper SHALL count the diagnostics its own call emits, on its own thread, and
return a report whose summary contains exact counts and retained entries for this
extraction call only, even when other threads use the reader meanwhile.
`reader.diagnostics` remains cumulative. The call SHALL run under the reader's
open config — its collector, diagnostic policy, callback and retention maximum —
and SHALL NOT take a `config=`; `limits=` overrides only the extraction limits.

Selection, filter ordering, one-pass selected extraction, reader-config
inheritance, and per-call limits precedence retain their existing contracts.
There is no single-member `reader.extract()` method, and no top-level
`archivey.extract()`: opening the archive and calling `extract_all()` is the one way to
extract (ADR 0019).

#### Scenario: extract_all matrix

| Case | Expected |
| --- | --- |
| Reader emitted a diagnostic before `extract_all()` and another during extraction | Report summary includes only the extraction occurrence; `reader.diagnostics` includes both |
| `reader.extract_all(dest, members=["a", "b"])` on a solid archive | Only selected members are extracted in one decompression pass |
| Caller wants one file | Uses `reader.extract_all(dest, members=[name])`; no separate single-member API |

### Requirement: Extraction reads limits and strictness from the configuration object

`ArchiveReader.extract_all()` SHALL accept `limits: ExtractionLimits | None`. Per-call
`limits` takes precedence over the reader's `config.extraction_limits`, then the
library default. `ExtractionLimits.UNLIMITED` disables the byte and entry-count
guards. The ratio guards (per-member, archive-wide and live) take their fields from
the reader's `config.decoder_limits`, which no per-call argument changes. Policy, overwrite,
`on_problem`, progress, and member-selection/filter arguments remain operational
arguments outside config.

`extract_all()` always returns `ExtractionReport` with an accumulated immutable result
tuple on success; there is no no-tracking mode.

#### Scenario: limits/config matrix

| Case | Expected |
| --- | --- |
| `extract_all(limits=...)` on an existing reader | Limits apply to this extraction; the report holds only this call's own diagnostics, from the existing collector |
| `open_archive(..., config=ArchiveyConfig(extraction_limits=ExtractionLimits(max_extracted_bytes=10 * 2**30)))` then `extract_all(dest)` | Cumulative byte limit is 10 GiB |
| Reader config has limits, call passes `limits=ExtractionLimits(max_extracted_bytes=50 * 2**20)` | 50 MiB governs this run; later calls without `limits` revert to reader config |
| `limits=ExtractionLimits.UNLIMITED` | Archives that would trip only the byte or entry guards complete; the ratio guards still apply |
| `ExtractionLimits.UNLIMITED` and `DecoderLimits(max_ratio=None)` in the reader's config | Archives that would trip default guards complete without bomb-guard error |
| Reader opened with custom config and `extract_all(dest)` | Reader config, including extraction limits, governs the run |

### Requirement: Non-Bypassable Universal Path-Safety Constraints

The system SHALL run universal safety checks on the member about to be written:
after the policy transform, the absolute-name re-root below, and the user `filter`,
and before any filesystem write. `ExtractionPolicy.TRUSTED` does not bypass them. The
filter therefore sees every selected member, unsafe ones included, and can rename one
to a safe name; the checks run on whatever it returns. The default path-safety behavior
is reject/raise, with one rewrite:

- **Absolute names are re-rooted under `STANDARD` and `TRUSTED`.** Before the filter
  runs, a rooted name (a leading `/` or `\`, which covers UNC, or a drive letter
  followed by `/` or `\`) loses that root, repeatedly (`/etc/x` → `etc/x`, `C:\x` →
  `x`), and the member extracts inside `dest`. A drive-relative name (`C:x`) is not
  rooted: it is also an ordinary POSIX name (`a:b`), so it is not rewritten and the
  check below refuses it. Link targets are not re-rooted: a SYMLINK target is a
  filesystem path, and a HARDLINK target names a member, which is re-rooted on its own
  turn (see "Hardlink Two-Pass Extraction"). `STRICT` does not re-root, so the check
  below refuses the member. This
  matches GNU tar, bsdtar, unzip, 7-Zip and Python's `tarfile` `data` filter, which
  all strip the root. A re-root is a name rewrite: `AbortOn.NAME_SANITIZED` raises
  `NameRewrittenError` on it and `presented_name` records it, unless the filter
  dropped the member or renamed it.
- **`archivey.paths.sanitize_names`** is a public `MemberFilter` that rewrites instead of
  refusing, at any policy: it strips a root, resolves `..` against the segment before
  it and drops a `..` with nothing to climb out of (`a/../b` → `b`, `../x` → `x`),
  removes bidi override/isolate characters, appends `_` to a Windows-reserved stem
  (`CON.txt` → `CON_.txt`), and replaces `:` and NUL with `_`. It leaves a HARDLINK
  target as stored: the target is a member name, and rewriting it would name another
  member. A SYMLINK target gets the character and segment rewrites only (`file:stream` →
  `file_stream`); its root and its `..` components are kept, and one with a drive or
  UNC root stays refused. A SYMLINK target read only after the filter ran (see
  `archive-reading`, "Link targets stored as member data are read only when
  configured") gets the same rewrite, because `extract_all` calls the filter again once
  the target is read. It returns the member unchanged when nothing needs rewriting.
  It does not rewrite a `\`, a control character 0x01–0x1F, a non-UTF-8 byte or a lone
  surrogate, so it does not rescue a name `STRICT` refuses for one ("Names other readers
  take differently"); `STANDARD`, or a caller filter, writes those.

The implementation SHALL enforce defense in depth: first a string check rejects
absolute paths, Windows drive/UNC roots, any `..` component split on `/` or `\`,
null bytes, and names/symlink targets the platform filesystem encoding cannot represent;
then `(dest / member.name).parent.resolve()` must remain within `dest.resolve()` to
catch symlinked intermediate components without following a final-component symlink;
symlink targets are rechecked as described in the symlink requirement. A HARDLINK
target string gets none of these checks; the hardlink requirement says when a link is
refused. These
string checks SHALL raise `FilterRejectionError`, never a raw
`UnicodeEncodeError`/`ValueError`.

| Constraint | Violation type | Condition |
| --- | --- | --- |
| Path traversal | `FilterRejectionError` | Any `..` component, escaping or internal |
| Absolute path | `FilterRejectionError` | Leading `/`, Windows drive path, or UNC path |
| Null byte | `FilterRejectionError` | `member.name` contains `\x00` |
| Unrepresentable name | `FilterRejectionError` | `member.name` cannot be encoded by the platform filesystem encoding |
| Link-target NUL / unrepresentable | `FilterRejectionError` | SYMLINK `link_target` contains `\x00` or cannot be encoded by the platform filesystem encoding |
| Symlink escape | `FilterRejectionError` | SYMLINK whose fully resolved target escapes `dest`. Under `TRUSTED` only, a target that starts with `/` is exempt (see "Symlink Escape Re-Validated at Extraction Time") |
| Link-target Windows root | `FilterRejectionError` | SYMLINK whose `link_target` starts with a drive letter (`C:`, `C:/x`, `C:x`) or a UNC root (two separators, `//server/share`), on every OS. Named exception: a target rooted by a single `\` (`\foo`) |
| Refused hardlink source | `FilterRejectionError` | HARDLINK whose source (`link_target_member`, the end of its chain) was refused (see "Hardlink Two-Pass Extraction") |
| Special file | `FilterRejectionError` | `MemberType.OTHER` device/FIFO/socket/etc. |

**A symlink target with a Windows root is refused on every OS.** Windows resolves a
drive or UNC target outside `dest` and refuses it as an escape; POSIX would create it as
a relative link into a directory named `C:`. The maintainer ruled on 2026-10-06 to
refuse it on POSIX too, for the portability rule: the same archive SHALL give the same
outcome on any OS, and Windows already refuses drive paths. The rule applies to every
format, because it reads the target string. It is a SYMLINK rule: a HARDLINK target is
a member name, never a path, so a link to the member `C:/x` or `C:x` gets what that
member gets (see "Hardlink Two-Pass Extraction").

The rule has one named exception. A SYMLINK target rooted by a single `\` (`\foo`)
SHALL extract on POSIX, where it is a relative link to a file named `\foo`, although
Windows resolves it to the drive root and refuses it as an escape. On POSIX a backslash
is an ordinary filename character, so refusing the target would block an archive that
is valid there, and ADR 0013 rules that extracting beats refusing. The exception holds
only where the `\` stays literal: `STRICT` and `STANDARD` write a TAR `\` as `/` (see
Portable-name enforcement), so there `\foo` is the rooted `/foo` and is refused as an
escape, as `..\x` is; `TRUSTED` keeps it. A HARDLINK target rooted by a single `\`
names a member, so it gets what that member gets. A Windows symlink or junction's
target is normalized before this check in ZIP, 7z and RAR5 alike (`\` to `/`, the
`\??\` prefix dropped, `UNC\` to `//`), so `\??\C:\Windows` is checked as
`C:/Windows`. A name that is neither a drive path nor `UNC\` after that prefix, such as
a mounted volume's (`\??\Volume{guid}\`), keeps it as `//?/`, so it is refused too.

**Bidi overrides are rejected by the *policy*, not universally.** Every other
constraint in this requirement meets one of two criteria: the **write itself** is
dangerous or impossible — it escapes the destination, carries a NUL the OS truncates on,
or names a device — or the **outcome would differ by OS**, as for a link target with a
Windows root. A bidi override meets neither: the member lands inside `dest` under
exactly its stored bytes, and what is compromised is the name a person **reads back
afterwards**. That is a presentation property, and presentation is the axis
`ExtractionPolicy` owns.

The rejection therefore lives in the portable-name policy below, which means
`ExtractionPolicy.TRUSTED` — defined as *faithful bytes, no name rejection or rewrite* —
SHALL extract such a member unchanged, while `STRICT` (the default) and `STANDARD` SHALL
reject it with `FilterRejectionError`. Running after the caller filter also means a filter
that renames the member rescues it, which is the natural remedy for a name that is a lie.

Without this split a caller who wants the bytes — a mirroring tool, a format converter, a
forensic extract — has no route at *any* policy. That is the outcome ADR 0013 rejected for
unrepresentable names ("extracting beats refusing"), and it would couple two unrelated
axes. See ADR 0017.

**The rejected set is the reordering controls only.** Unicode bidi controls are not one
category, and the difference is load-bearing:

| Subset | Codepoints | Extraction |
| --- | --- | --- |
| Overrides and isolates — reorder *surrounding* text; what a `…gnp.exe` disguise requires | U+202A–U+202E, U+2066–U+2069 | **Rejected** |
| Directional marks — set the direction of one neutral character, reorder nothing, and occur in legitimate Arabic and Hebrew filenames | U+061C, U+200E, U+200F | **Accepted**; `MEMBER_NAME_BIDI_CONTROL` already reported it at listing |

The reject set SHALL be defined by enumerating those two ranges, and MUST NOT be derived
by subtracting from the library's broader advisory set: a subtraction leaves the three
marks one editing mistake away from rejecting legitimate RTL filenames.

Right-to-left **script** is unaffected: an Arabic or Hebrew filename takes its direction
from its own letters' properties, and contains no bidi control at all.

Listing and reading SHALL continue to present the name exactly as stored. Rejection
belongs to extraction, which is where a name becomes a filesystem path a person will
read back.

#### Scenario: universal safety matrix

| Case | Expected |
| --- | --- |
| `"../evil"` or `"../../etc/passwd"` | `FilterRejectionError`; no write; all policies |
| `"foo/../bar"` | `FilterRejectionError` under reject/raise behavior even if it would stay in root |
| Leading `/`, Windows drive, UNC path under `STRICT` | `FilterRejectionError`; no write |
| `"/etc/x"` or `"C:/etc/x"` under `STANDARD` / `TRUSTED` | Extracted at `dest/etc/x`; `result.member.name` keeps the stored name |
| HARDLINK `"/b"` → `"/a"` under `STANDARD` / `TRUSTED` | Both members re-rooted; `b` linked to the extracted `a` |
| Absolute name, `abort_on={NAME_SANITIZED}`, `STANDARD` | `NameRewrittenError`; no report |
| The same, with a filter that drops or renames the member | No error; the filter's outcome stands |
| `"/etc/x"` under `STANDARD` | `presented_name="/etc/x"`; `rewrites == {REROOTED}` |
| `"/a/what?.txt"` under `STANDARD` | Written `a/what%3F.txt`; `presented_name="/a/what?.txt"`; `rewrites == {REROOTED, PORTABLE_NAME}` |
| `"a:b"` (drive-relative) at any policy | `FilterRejectionError`; never re-rooted to `b` |
| Caller filter returns an absolute or `..` name | `FilterRejectionError`; the check runs on the filter's output |
| `"../evil"` with `filter=sanitize_names` | Extracted at `dest/evil`, all policies |
| `"a/../b"` with `filter=sanitize_names` | Extracted at `dest/b`, all policies |
| Earlier member creates symlink `foo` outside `dest`; later member writes `foo/x` | Parent resolution rejects `foo/x` with `FilterRejectionError` |
| Name with a lone surrogate outside U+DC80–U+DCFF (`hi\ud800`) | `STRICT`: `FilterRejectionError`, `BLOCKED`; `STANDARD`: `hi%ED%A0%80`; under `TRUSTED` POSIX writes `hi` + `ed a0 80`, Windows the exact name; never raw `UnicodeEncodeError` |
| SYMLINK `link_target` with `\x00` | `FilterRejectionError`; never raw `ValueError` |
| SYMLINK `link_target` `C:/Windows`, `C:/abs/y`, `t:stream` or `//srv/share`, any policy, any OS | `FilterRejectionError` ("Symlink target is a Windows drive or UNC path"); no link written |
| SYMLINK `link_target` `\foo`, any policy, POSIX | Extracted: a link to the file `\foo` beside it |
| HARDLINK `hl` → `\x`, `C:/x` or `/x` beside a member of that name, any OS | `STRICT`: both `FilterRejectionError` (`hl`: "Hardlink target was refused"); `STANDARD`/`TRUSTED`: the member re-rooted, `hl` linked to it |
| HARDLINK `hl` → `C:x` beside a member `C:x`, any policy, any OS | Both `FilterRejectionError` (`hl`: "Hardlink target was refused") |
| SYMLINK `link_target` `file:stream` or `sub/NUL` with `filter=sanitize_names`, `STANDARD` | Extracted, pointing at `file_stream` or `sub/NUL_`; `C:/x` is still refused; the same with `read_link_targets=False` on a ZIP |
| Windows symlink or junction stored as `\??\C:\Windows`, `\??\UNC\srv\share` or `..\up\x` (ZIP, 7z, RAR5) | Lists as `C:/Windows`, `//srv/share`, `../up/x`; the first two refused as above, the third as an escape |
| Name using only `surrogateescape` round-trip low surrogates (`\udc80`–`\udcff`) | Accepted when otherwise safe (representable on disk) |
| `MemberType.OTHER` | `FilterRejectionError`; all policies |

#### Scenario: bidi name matrix

| Case | Expected |
| --- | --- |
| `"invoice‮cod.exe"` extracted under `STRICT` / `STANDARD` | `apply_name_policy` raises `FilterRejectionError`; a `BLOCKED` result and no write |
| The same member extracted under `TRUSTED` | **Extracts**, under the stored name, unmodified — faithful bytes |
| `"a⁦b⁩.txt"` (isolates) extracted | Same split |
| Symlink whose `link_target` contains U+202E | Same split |
| A caller filter renames it to a clean name | Extracts at every policy — the check runs on the final name, after the filter |
| `"‏דוח.pdf"` (RLM, a directional mark) extracted | Extracts; `MEMBER_NAME_BIDI_CONTROL` was reported at listing |
| `"فهرس.txt"` (Arabic script, no controls) extracted | Extracts; no diagnostic, no rejection |
| Any of the above listed rather than extracted | Name presented exactly as stored |
| Bidi-override rejection under either `OnError` | `BLOCKED` result, like any other `FilterRejectionError`; extraction proceeds unless `AbortOn.BLOCKED_MEMBER` is set |

### Requirement: Filesystem refusal of a member name is a typed error

A member name can pass `check_universal` (it encodes via `os.fsencode`, e.g. undecodable
archive bytes carried as `surrogateescape` low surrogates) and still be refused by the
destination filesystem at write time — a UTF-8-enforcing filesystem (APFS) rejects the
byte sequence with `EILSEQ`, and any filesystem rejects a component, whole path or
symlink target longer than it allows with `ENAMETOOLONG`. Extraction SHALL translate
either refusal into a typed
`ExtractionError` (carrying the member name and the original `OSError` as cause) rather
than letting the raw `OSError` escape. Under `OnError.CONTINUE` it is an ordinary
per-member failure result. On filesystems that accept arbitrary bytes (typical Linux),
the member extracts normally; the refusal is an environment outcome, not a property of
the archive.

Windows reports the same two refusals as `winerror` 123 (`ERROR_INVALID_NAME`) and 206
(`ERROR_FILENAME_EXCED_RANGE`); extraction SHALL type those the same way. Windows also
refuses to create a symlink with `winerror` 1314 (`ERROR_PRIVILEGE_NOT_HELD`) when the
process lacks the privilege; that SHALL be a typed `ExtractionError` as well, with its own
message naming the missing privilege.

**Paths past `MAX_PATH`.** Win32 refuses a path of 260 characters or more unless the
machine enables long paths, and reports it as a missing path. On Windows, extraction SHALL
pass each path under the destination that is that long to the filesystem in the extended
form (`\\?\C:\...`, `\\?\UNC\server\share\...`), so a deep member is written as it is
on POSIX. The extended form SHALL NOT appear in results, errors, diagnostics or CLI
output: they name the path as the caller would write it. The path-safety checks SHALL
resolve a long path through the extended form and compare the result without the
prefix, so a symlink deep in the tree is followed as for a short path. A path that a
call still takes without the prefix and that fails as missing (`winerror` 3) while being
at least `MAX_PATH` long SHALL be typed as too long, like `winerror` 206; a component
longer than the filesystem allows stays the typed error above.

`EINVAL` is deliberately not auto-translated: it is a broad errno that can arise from
unrelated syscalls during extraction. The Windows codes are matched on `winerror`, not
on the errno CPython maps them to (`EINVAL`, `ENOENT`).

Renaming the member to a representable name instead of failing is deliberately not part
of this requirement — it belongs to the future opt-in `SANITIZE` extraction policy
(post-v1, see `dev-docs/IDEAS.md`), not to a bespoke option.

#### Scenario: UTF-8-enforcing filesystem refuses a surrogateescape name

- **WHEN** a member whose name carries undecodable bytes (`surrogateescape`) is extracted
  under `TRUSTED` to a filesystem that enforces valid UTF-8 names
- **THEN** extraction raises a typed `ExtractionError` whose cause is the filesystem's
  `OSError` with `EILSEQ` (never a raw `OSError`), or records a failure result under
  `OnError.CONTINUE`

#### Scenario: byte-preserving filesystem extracts the same member

- **WHEN** the same member is extracted on a filesystem that accepts arbitrary name bytes
- **THEN** the member extracts successfully with its bytes preserved

### Requirement: Lone surrogates in a member name

A member name or link target can hold a surrogate without its partner (U+D800–U+DFFF):
7z names, RAR 1.5-4 UTF-16 names and Joliet names are UTF-16 code units, and NTFS allows
any unit in a name. Listing and reading keep the unit in the name under every policy, and
the rule below is the same for every format.

Such a name is not portable. Under `STRICT` it SHALL be refused with
`FilterRejectionError` ("Names other readers take differently"). Under `STANDARD` the
portable-name rule (O7) SHALL escape it as it escapes undecodable bytes: each lone surrogate outside
U+DC80–U+DCFF is taken as its three UTF-8 bytes (`surrogatepass`) and each byte is
written `%XX`, so `hi\ud800` is written `hi%ED%A0%80` on every OS and
`presented_name` records the stored name. Under `TRUSTED` extraction SHALL write the
name as 7-Zip 23.01 does: on POSIX each such surrogate as its three-byte UTF-8 form
(U+D800 becomes the bytes `ed a0 80`), on Windows the exact name. That on-disk spelling
is not a rename, so `presented_name` stays unset for it. A link target is written the
`TRUSTED` way under every policy, as O7 does not rewrite link targets. Under
`STANDARD` a link to a member whose name was escaped therefore points at the
unescaped spelling and dangles, as it already does for undecodable bytes; on a
filesystem that accepts only UTF-8, such as APFS, creating that link fails.

U+DC80–U+DCFF SHALL keep its `surrogateescape` meaning, one undecodable byte, for every
format: it is written as that byte, refused under `STRICT`, or percent-escaped by the
portable-name rule. The
path checks run on the name the disk spelling gives, before the portable-name rule, and
a rejection by them names the stored member name. An error raised while writing the
member, a deferred hardlink included, names the name from before the disk spelling:
the stored name under `TRUSTED`, the escaped one under `STANDARD`. Every
error names a link target as stored, never in its disk spelling. The collision key and
the overwrite policy see the spelling that reaches disk. Under every policy a lone
U+D800 and a name whose undecodable bytes are `ed a0 80` are therefore one file: both
are `hi%ED%A0%80` under `STANDARD` (both refused under `STRICT`), and both are the
bytes under `TRUSTED`. A name that cannot be encoded even so is a `FilterRejectionError`, never a
raw `UnicodeEncodeError`.

#### Scenario: lone surrogate matrix

`tests/test_sevenzip_surrogate_names.py` compares both policies with the `7z` tool;
`tests/test_utf16_surrogate_names.py` checks that RAR 1.5-4 and Joliet names extract to
the same tree.

| Case | Expected |
| --- | --- |
| `hi\ud800.txt` under `STRICT`, any OS | `FilterRejectionError`; `BLOCKED`; nothing written |
| `hi\ud800.txt` under `STANDARD`, any OS | Written `hi%ED%A0%80.txt`; `EXTRACTED`; `presented_name == "hi\ud800.txt"` |
| `hi\ud800.txt` under `TRUSTED` on POSIX | Written as `hi` + `ed a0 80` + `.txt`, as 7-Zip writes it; `presented_name` unset |
| `hi\ud800.txt` under `TRUSTED` on Windows | Written under the exact name |
| `hi\ud800` and `hi\udced\udca0\udc80` in one archive, `STANDARD` or `TRUSTED` | One file; the second goes through the `OverwritePolicy` |
| `lo\udc80.txt` | Refused under `STRICT`; `lo%80.txt` under `STANDARD`; the byte `0x80` under `TRUSTED`, where 7-Zip writes `ed b2 80` |
| `\ud800/../x` | `FilterRejectionError` whose `member_name` is `\ud800/../x` |

### Requirement: Skip non-current members by default

`extract` / `extract_all` SHALL skip members with `is_current is False` by default
(`ExtractionStatus.SUPERSEDED`; no write; no bomb-limit counting for the skip). This
is **hardwired coordinator behavior**, not the policy `filter` / `MemberFilter`
pipeline: the skip happens after the optional user `filter` runs so callers can
inspect or rewrite non-current members, then the coordinator still skips writing
them unless a future explicit opt-in lands. `SUPERSEDED` is distinct from
`ExtractionStatus.NOT_OVERWRITTEN` (an existing destination left in place under
`OverwritePolicy.SKIP`).

How surfaces interact:

| Surface | Non-current members |
| --- | --- |
| `members()` / `__iter__` / `get` | Visible (metadata + `is_current=False`) |
| `members=` selector | May select them; they still participate in the extract walk |
| User `filter` (`MemberFilter`) | **Invoked** on them (same as current members) |
| Default extract write | Skipped after filter; `SUPERSEDED` result |
| `open`/`read` on superseded `FILE` | Still allowed (payload exists); not gated by `is_current` |

There is no extract-all flag to force writing non-current revisions; callers that need those bytes use `open`/`read` (or a future opt-in).

A streaming pass learns that a member is shadowed only when the later same-name member
arrives. So does a random-access TAR extraction, which is one forward pass too
(TAR's handbook page); everything below about a streaming pass holds for it, except that
it can read a hardlink's source again. At that point it SHALL report the earlier member
`SUPERSEDED`, before the later member reaches the filter, and stop counting it against
`max_entries` and `max_extracted_bytes`. Its bytes stay counted while a hardlink written
in between still holds them, and the archive-wide ratio still counts its decoded bytes.
What the earlier member wrote in this run SHALL stay in place until the later member is
done, so a later member that lands at the same path replaces it atomically under any
overwrite policy; if the later member does not land there, the earlier member's entry
SHALL then be removed. If the filesystem refuses that removal, a warning is logged and
the entry stays the run's own: other names still collide with it, and the next member of
the same name may replace it. A directory that other members were written into stays, as
their parent.

Results and the tree on disk then match random access, except where something that
happened before the later member arrived depended on the earlier member. A streaming pass
cannot undo that:

- A selection that excludes the later member: the pass never sees it, so the earlier
  member stays `EXTRACTED`.
- An entry of the caller's that the earlier member replaced under `REPLACE`: it is not
  restored when the later member does not land.
- A member between the two that met the earlier member's write: a different name that
  collides with it (a case variant outside `TRUSTED`), a member written under it as a
  directory, or a hardlink to it when it was not written (random access reads that
  source again; a streaming pass cannot).

#### Scenario: non-current skip matrix

| Case | Expected |
| --- | --- |
| Content superseded by later same-name or anti | `SUPERSEDED` on extract; path absent on fresh dest |
| Streaming TAR holding `a.txt` twice, default overwrite policy | `SUPERSEDED`, then `EXTRACTED`; `a.txt` holds the later bytes, as in random access |
| User `filter` receives non-current member | Filter is called; returning the member does not force a write |
| `open` superseded content `FILE` | Bytes returned (random access still works) |

### Requirement: Anti-item extraction is delete-only-if-written

For `is_anti` members, extraction SHALL NOT write payload. It SHALL delete the
destination only if this same extraction wrote that path (file or empty dir via
`lstat`/`unlink`); otherwise it is a success no-op. Pre-existing, populated, or
out-of-root paths MUST NOT be deleted. `MemberType.ANTI` SHALL NOT raise
`FilterRejectionError` (only `OTHER` does).

A delete SHALL also release the destination's collision claim, so a later member
resolving to the same key does not collide against content that no longer exists.
The claim and the on-disk entry are two records of the same fact and SHALL be
cleared together; a stale claim would otherwise abort under `AbortOn.NAME_COLLISION`
with the destination empty, or revise an already-deleted member to `OVERWRITTEN`.

#### Scenario: anti extraction matrix

| Case | Expected |
| --- | --- |
| Anti path missing / pre-existing not written this run | Success no-op; pre-existing untouched |
| Earlier member this run wrote the path, then anti | Just-created file/empty dir removed |
| Same case, then a later member with the same collision key | No collision: the delete released the claim |
| Anti no-op (nothing written this run at that path) | Unrelated claims untouched |
| `check_universal` on `ANTI` | No `FilterRejectionError` for type alone |
| `MemberType.OTHER` | Still `FilterRejectionError` under all policies |

### Requirement: Symlink Escape Re-Validated at Extraction Time

The system SHALL validate a SYMLINK member after `os.symlink(link_target,
dest_path)` creates the link on disk. It resolves the created link target through
the real filesystem and, if the resolved path escapes `dest`, immediately unlinks the
new link and raises `FilterRejectionError`. Any failure to resolve the created link
(`OSError`, such as `ELOOP` or its platform equivalent) SHALL fail safe the same way:
unlink the just-created link and reject the member. A symlink loop SHALL be detected
on every supported Python version.

This post-creation check SHALL catch chained symlink attacks where earlier archive
members influence later target resolution, without allowing writes through an
escaping link.

A *later* member can change what an earlier link resolves to (`l -> a/../x`, then
`a -> .`). The system SHALL record which destination paths each created link's
resolution depended on and, before the next member is handled, recheck every link
whose dependency a member created as a symlink, or removed or replaced as a symlink or
directory. A link that now escapes SHALL be unlinked and its result revised in place to
`BLOCKED` with a `FilterRejectionError`. A `..` target that stays inside `dest` SHALL
NOT be refused. Rechecks count against `max_entries`; once it is spent, the links still
waiting are removed unresolved and the run stops with `ResourceLimitError`. Tests:
`tests/test_symlink_recheck.py`; rationale: `dev-docs/threat-model.md` O22.

Under `TRUSTED` only, a SYMLINK whose stored target starts with `/` SHALL be written as
stored, wherever it resolves, and is neither refused at creation nor rechecked, as GNU
tar, cpio and unsquashfs write it: a root filesystem or initramfs image holds hundreds
(`usr/bin/pwsh -> /opt/microsoft/powershell/7/pwsh`). `STRICT` and `STANDARD` SHALL keep
refusing one that escapes. A drive or UNC target stays refused under every policy, and a
target that starts with a single `\` is not one of these. Such a link is not rechecked:
when a later member changes where its target resolves, it stays. No member SHALL be
written outside `dest` through such a link under any policy: a later member whose parent
resolves through it to outside is refused by the parent check, a link whose own
resolution runs through it to outside is refused as an escape (one made after it when it
is made, one made before it by the recheck that the rooted link's creation starts), a
hard link to a file under it is refused with its source, and a member that lands on the
link's own name replaces the link or is refused by `overwrite`, never written through
it. A member under such a link is refused even when its target leads back into `dest`,
as under any symlink the run created (below). The
`archivey://` tree under `TRUSTED` lists such a link as `"other"` and follows nothing
through it, since it has no destination path. Tests:
`tests/test_rooted_symlinks.py`.

#### Scenario: symlink revalidation matrix

| Case | Expected |
| --- | --- |
| Created symlink resolves outside `dest` | Link is unlinked; `FilterRejectionError`; no later data written through it |
| `TRUSTED`; SYMLINK `etc -> /etc` (or any target from `/`), then `etc/passwd`, `etc/x/`, HARDLINK `h -> etc/passwd`, SYMLINK `r -> etc/passwd` | `etc` `EXTRACTED`, pointing at `/etc`; the four others `BLOCKED`; nothing outside `dest` changes |
| `TRUSTED`; SYMLINK `r -> x/passwd`, then SYMLINK `x -> /etc` | `x` `EXTRACTED`; `r` `BLOCKED` by the recheck and removed |
| `STRICT` or `STANDARD`; SYMLINK `etc -> /etc` | `BLOCKED`, as any escape |
| Chained symlink attack through earlier member | Post-creation resolution catches the escape and raises `FilterRejectionError` |
| Cyclic links (`d -> d`; `a -> b`, `b -> a`; longer loops) | The link that closes the loop is unlinked; `FilterRejectionError` with the message "Symlink target is part of a symlink loop", not the escape message; no uncaught OS/runtime error; same on every Python version |

### Requirement: No member is written through a symlink the run created

A member whose parent path runs through a symlink that a member of this extraction
created SHALL be refused, under every policy (`TRUSTED` included), in both access modes
and in a dry run: `BLOCKED`, with a `FilterRejectionError` whose message is "Path goes
through a symlink this extraction created", unless the path already resolves outside
`dest`, which is refused as an escape first. A symlink is the run's while the entry the
member's path meets is still that link (the same device and inode, or where the
filesystem reports inode 0 the same place, with case folded), however the member spells
it: a case variant or a name Windows trims reaches the link too (in a dry run, only
where the temp directory's filesystem folds case as `dest`'s does; see the dry-run
requirement). A symlink the caller had in `dest` before the run is followed, subject to
the parent resolution check, until a member replaces it, except where its own resolution
goes through a symlink of the run: the caller's `c -> s/sub` after the archive's
`s -> e` leads where the archive decides, so `c/x` is refused as `s/sub/x` is. That
resolution is followed through the caller's symlinks, up to the 64 follows of the
symlink recheck, and the run's links on it are matched as on the member's own path; a
run link made later at a name it passed through is seen. A member that replaces the
run's link with a directory makes a directory, which later members are written into.
Only a member's own path is checked: a symlink's target may run through another symlink
of the run. A held-back hard link is refused before its placeholder is made.

GNU tar and Python's `tarfile` write through such a link; bsdtar refuses. The shape was
found in none of 82,635 release tarballs (tar-minefield's `tree.through-symlink` scan),
so it is refused (maintainer decision, 2026-11-17, under the scope of design rule DR-6).
A member's path is then fixed by its name and the caller's destination, never by a link
the archive made. The `archivey://` tree leaves such a member out. Tests:
`tests/test_extraction.py::test_no_member_is_written_through_a_symlink_the_run_created`.

#### Scenario: write-through matrix

| Case | Expected |
| --- | --- |
| `e/`, SYMLINK `s -> e`, then `s/x` | `s` `EXTRACTED`; `s/x` `BLOCKED`; nothing written in `e` |
| `e/`, SYMLINK `s -> e`, then `e/x` | `e/x` `EXTRACTED` |
| `d/x`, SYMLINK `s -> d`, then SYMLINK `t -> s/x` | Both links `EXTRACTED` |
| `TRUSTED`; SYMLINK `etc -> /etc`, then `etc/passwd` | `etc/passwd` `BLOCKED` as an escape ("Member resolves outside the destination root") |
| `e/`, SYMLINK `s -> e`, then HARDLINK `s/h` to a source left out of the selection | `s/h` `BLOCKED`; no placeholder |
| The caller's `s -> e` in `dest`; `e/`, `f/`, SYMLINK `s -> f` under `REPLACE`, then `s/x` | `s` `EXTRACTED`; `s/x` `BLOCKED` |
| The caller's `s -> e` in `dest`, then `s/x` | Written at `e/x` |
| The caller's `c -> s/sub` in `dest`; `e/sub/`, SYMLINK `s -> e`, then `c/x` | `c/x` `BLOCKED`; nothing written in `e` |
| The caller's `c -> s/sub` in `dest`; `e/sub/`, SYMLINK `q -> e`, `c/x` (fails: `c` dangles), SYMLINK `s -> e`, then `c/y` | `c/y` `BLOCKED` |
| The caller's `c -> e/sub` in `dest`; `e/sub/`, SYMLINK `s -> e`, then `c/x` | Written at `e/sub/x` |
| `e/`, SYMLINK `s -> e`, DIRECTORY `s/` under `REPLACE`, then `s/x` | `s` `OVERWRITTEN`; `s/x` `EXTRACTED` in the new directory `s` |

### Requirement: Hardlink Two-Pass Extraction

The system SHALL support TAR-style hardlinks through the extraction coordinator as
a pull-based sink over reader streams. Ordinary FILE/DIR/SYMLINK members are
written as reached; each written FILE path is recorded under its source. A
HARDLINK whose source already has recorded paths tries `os.link()` against them,
newest first. If all fail with cross-device `EXDEV`, or one fails with `EMLINK` at the
filesystem's link-count limit, the coordinator falls back to a copy and records the copy
for later links. The search stops at the first path at the limit, so the cost of a link
does not grow with the number of links before it.

When a selected HARDLINK's source was excluded by `members` or `filter`, the
system MUST NOT materialize the excluded source at its own destination. It SHALL
make the source content available only through selected link destinations: write
the bytes to the first selected link path allowed by `OverwritePolicy`, record
`NOT_OVERWRITTEN` links under `SKIP`, link further selected links to the
materialized path, and write nothing if no selected link takes the bytes (each is
skipped or fails on its own, as below). The
materialized file gets the selected link's transformed metadata. An equivalent
hidden temp inside `dest` is permitted.

Two kinds of failure are the source's: the refusal of the source's recorded size
under the per-member ratio limit, which every link would meet, and any failure once
the copy of the source's bytes into the link's temp file begins (reading or decoding
the source, a bomb limit, writing or placing the file). The bytes cannot then be
offered to another link, so that link and every later one fail as one group; links
before it keep their own results. Every other failure is the link's own: a destination
that `ERROR` refuses, one that `REPLACE` cannot remove (a directory with entries), or a
directory that refuses the temp file fails that link alone, governed by `OnError`, and
under `CONTINUE` the content moves to the next selected link.

Recovering orphaned links SHALL take at most one extra pass and no speculative upfront
scan to find them: a seekable source gets one conditional second pass after the main
pass, and a forward-only source makes the orphaned link unrecoverable and therefore a
per-member failure governed by `OnError`. When a free member list exists
(`members_report_if_available()`), the coordinator MAY plan recovery into the first
pass instead, writing the excluded source's bytes at the first selected link's path;
archivey does not, so recovering an orphan in a solid archive decodes the solid stream a
second time. A hardlink that merely precedes its selected source is linked after the
source is written, with one read and one bomb-limit count for the source bytes.

A link held back for the second pass SHALL be made at its place in archive order as an
empty placeholder file, which the second pass fills with the source's bytes, so the
outcome is the one a link made there would give. The placeholder is a regular file at
the link's name, made as any file is: the overwrite policy and the parent directories
apply to it there, and every later member meets it on disk as it would meet the made
link, under every policy, through a caller's symlink and on a filesystem that folds case
or not. A later link to the same source is made to the placeholder, so it shares the
filled file. A placeholder that a later member replaces or supersedes is not filled, and
its link's result is the one that member gives it. The second pass fills a placeholder
only while its name still holds that empty file (the same device, inode and size), and
writes it where it was physically made, so a later member that replaces a symlink of the
caller's on its way does not move it. A placeholder that the second pass cannot
fill is removed: no empty file stands for a link that failed, and the run stops or goes
on as `OnError` says. If the first pass stops on an error (not an interrupt), the
placeholders made before the stop are filled, as the links made there would have been,
and the error is raised after; a failure of that fill is attached to the error as a
note, and any placeholder left empty is removed.

A forward-only stream SHALL apply the overwrite policy at a held link's name before it
fails the link for its unrecoverable source, except under `REPLACE`: a link that random
access would skip or refuse at a taken name is skipped or refused in both modes.
Otherwise the two modes differ for a link whose source was selected but has no written
copy (the source failed, was skipped or refused, was superseded and its copy taken
back, or a later member replaced its copy): random access reads the source again and
makes the link, and a forward-only stream cannot, so the link fails.

**A HARDLINK's target SHALL name an earlier member, and the member the link gets its
bytes from SHALL NOT have been refused** (maintainer decision, 2026-10-07). That is the
whole rule for the target: the target string is a member name, never a path, so it
gets no path check (no containment join, no drive, UNC or rooted-`\` refusal, no NUL or
encoding check), and the link is made to the file its source was written to. A caller
filter that changes a HARDLINK's `link_target` changes nothing; the link follows the
stored name. A link whose source was refused SHALL be refused with
`FilterRejectionError` ("Hardlink target was refused"), so `BLOCKED`, in both access
modes, at every policy and on every OS: otherwise the second pass would write the
refused member's bytes under the link's name.

Which member counts is the source, `link_target_member`: the end of the link chain, the
member the link is made to or whose bytes the second pass reads. A link in the middle of
the chain that was refused for its own name does not refuse the links after it, since
they do not use that name: `h2` → `../h1` → `a` links to `a` when `a` was written. A
refused source refuses every link whose chain ends at it, whatever the names in between.
A HARDLINK whose chain ends at a SYMLINK is written as that symlink (a second name for
it, as GNU tar makes) and copies no bytes, so it gets the SYMLINK checks on its own name
and the symlink's target instead of this rule. A symlink with no target (a TAR symlink
with an empty `linkname`) cannot be written that way, and copies no bytes either: the
link fails, whether or not the symlink was refused for its own name. Only TAR, RAR5 and
a directory list hard links, and all three carry a symlink's target in the header or the
filesystem, so `read_link_targets` does not change these outcomes. When the run recorded
a result for the source, the result decides: `BLOCKED` is a refusal, anything else is
not, after the caller's filter. A filter that renames the source to an unsafe name
therefore refuses its links as well, and one that renames an unsafe source to a safe one
lets them through. A source the `members` selector or the `filter` excluded has no
result; for it the policy's own steps (the absolute-name re-root, the universal checks
and the name policy) run on the source as listed, without the filter. A refused one
refuses its links; any other is recovered as above.

#### Scenario: hardlink matrix

| Case | Expected |
| --- | --- |
| HARDLINK reached after its source was extracted | Try `os.link()` against recorded source paths; fallback to copy on all-`EXDEV` or all-`EMLINK` |
| Selected hardlink source was excluded but recoverable | Source content appears at selected link path(s); excluded source path is never created |
| First selected link destination exists under `OverwritePolicy.SKIP` | That link result is `NOT_OVERWRITTEN`; content moves to the next allowed link; all skipped means no write |
| First selected link destination refused under `OverwritePolicy.ERROR`, or a directory with entries under `REPLACE`, with `OnError.CONTINUE` | That link alone is `FAILED`, with no failure group; content moves to the next allowed link |
| Every selected link destination refused under `OverwritePolicy.ERROR`, with `OnError.CONTINUE` | Each link is `FAILED` on its own, with no failure group; nothing is written |
| The directory of the first selected link refuses the temp file, with `OnError.CONTINUE` | That link alone is `FAILED`, with no failure group; content moves to the next allowed link |
| Reading the excluded source fails while writing it at a later link, an earlier link skipped | The skipped link stays `NOT_OVERWRITTEN`; that link and the ones after it are `FAILED` as one failure group |
| Excluded source on a forward-only stream | Per-member failure: `STOP` raises; `CONTINUE` records `FAILED` and proceeds |
| HARDLINK appears before its also-selected source | After the pass it links to the extracted source inode; source bytes read and counted once |
| HARDLINK whose resolved source is not a FILE (e.g. a DIRECTORY member) | Per-member `ExtractionError` naming the source's type (for a directory: a hard link to one cannot be created); the source itself still extracts |
| HARDLINK to a member refused by the policy (`../x` at any policy, `/x` under `STRICT`), selected or excluded, either mode | `BLOCKED` with `FilterRejectionError` ("Hardlink target was refused"); nothing written for the link |
| HARDLINK `h` → `m` → `../x`: a safe middle name, a refused source, selected or excluded | `h` (and `m`, when selected) `BLOCKED` ("Hardlink target was refused") |
| HARDLINK `h2` → `../h1` → `a`, `a` extracted | `../h1` `BLOCKED` for its own name; `h2` linked to `a` |
| HARDLINK `hl` → SYMLINK `/s` → `t`, `STRICT` | `/s` `BLOCKED` for its own name; `hl` written as a symlink to `t` |
| HARDLINK `hl` → SYMLINK with no target (`/s` under `STRICT`, or `s`) | `hl` `FAILED`, not refused for `/s`'s name: `ExtractionError` naming the source's type when the listing was read first, else `LinkTargetNotFoundError` |
| HARDLINK whose target names no earlier member (`../x`, `C:x`, `/abs` with no such member) | `LinkTargetNotFoundError`, a failure; the target string is never refused as a path |
| Caller filter rewrites a HARDLINK's `link_target` | Ignored; the link is made to the member the stored target names |
| `S`, `s` (not written: same key as `S` under `STRICT`), HARDLINK `h` → `s` (held back), then `H`, seekable | `h` written with `s`'s bytes in the second pass; `H` meets `h` as an existing link: `FAILED` under `ERROR`, `NOT_OVERWRITTEN` under `SKIP`, `H (1)` under `RENAME` |
| HARDLINK `H` → an excluded source (held back), then a file `h`, `REPLACE` | `h` replaces the held-back link: `H` `OVERWRITTEN`, never made; `h` `EXTRACTED` |
| File `h/x` after a held-back HARDLINK `h` | `h/x` `FAILED`, as `h` is a non-directory already extracted; `h` written in the second pass |
| Directory `e/`, HARDLINK `d/X` to an excluded source (held back), then SYMLINK `d` → `e` | `d/X` creates the directory `d` at its place; the symlink `d` meets it (`FAILED` under `ERROR` and `REPLACE`, `NOT_OVERWRITTEN` under `SKIP`, `d (1)` under `RENAME`); `d/X` is made in `d`, never through a symlink |
| Directory `H/` after a held-back HARDLINK `h` | `H/` meets `h` as it meets the made link, under every policy and on either kind of filesystem |
| Directory `b/`, SYMLINK `a` → `b`, HARDLINK `a/x/y` to an excluded source, then directory `a/`, `REPLACE` | `a/x/y` made at `b/x/y` at its place and filled there; `a/` replaces the symlink |
| A held-back HARDLINK's source fails in the second pass | Its placeholders are removed; its links `FAILED` as one failure group |
| The first pass stops on an error (`OnError.STOP`, a limit, an abort) after a held-back HARDLINK was placed | The placeholder is filled before the error is raised |
| Directory `b/`, file `b`, HARDLINK `b` → `b`, forward-only stream, `SKIP` | The link `NOT_OVERWRITTEN`, as in random access, not `FAILED` for its source |
| HARDLINKs `ab` then `AB` to an excluded source (both held back), then a file `Ab`, `REPLACE` | `ab` and `AB` `OVERWRITTEN`, neither made; `Ab` `EXTRACTED` |
| `REPLACE` routes a HARDLINK onto a path that holds its own source's content: `a`, then `A` → `a` under `STRICT`/`STANDARD`, either mode; or, in the seekable second pass, two links `L`, `l` whose source was excluded | The earlier member `OVERWRITTEN`, the link `EXTRACTED` at that path; the file is left as it is, content intact. On a forward-only stream the `L`, `l` links fail as the "Excluded source on a forward-only stream" row says |

### Requirement: Policy-Specific Metadata Transforms

The system SHALL apply policy-specific permission and ownership transforms to one
transient `ArchiveMember` copy before the universal checks and I/O. The
copy receives the policy transform, the absolute-name re-root (`STANDARD` /
`TRUSTED`) and the user `filter` in that order and supplies
the on-disk identity (`name`, mode, timestamps, destination path). The original
mutable member is used for `BombTracker.start_member()` and recorded in
`ExtractionResult`, so late-bound size/CRC/source metadata remain accurate.

```python
class ExtractionPolicy(Enum):
    STRICT = "strict"
    STANDARD = "standard"
    TRUSTED = "trusted"
```

Policies SHALL parallel Python `tarfile`'s `data` / `tar` / `fully_trusted`
mental model while applying uniformly to all formats and retaining Archivey's
non-bypassable safety checks.

| Behavior | `STRICT` default | `STANDARD` | `TRUSTED` |
| --- | --- | --- | --- |
| Path, absolute-path, link-escape, special-file rejection | Always | Always | Always |
| SYMLINK whose target starts with `/` and leads out of `dest` | Refused | Refused | Written as stored; nothing written outside `dest` through it |
| Missing file/dir mode | File `0o644`, dir `0o755` | File `0o644`, dir `0o755` | Apply as stored |
| Permission normalization | Files masked with `0o755` (execute kept when the owner has it; without owner execute, group/other execute are cleared too; group/other write stripped); dirs `0o755` | Preserve ordinary execute bits | Apply as stored |
| setuid/setgid/sticky | Strip all | Strip all | Preserve |
| uid/gid/uname/gname on the transformed member (what a `filter` sees) | Cleared to `None` | Kept as stored | Kept as stored |
| Ownership applied on disk (`chown`) | Never | Never | Only when running as root; otherwise skipped silently |

A DIRECTORY member's ownership, mode and times SHALL be applied after the last member of
the run is written, and not when the directory is created, in the same way in streaming
and random-access mode. Directories SHALL be done deepest first, so a parent's mode never
stops the run from reaching a directory inside it. This SHALL also happen when the run
stops early (`OnError.STOP`, an `abort_on` trigger, a limit), for the directories written
before it stopped. A directory is changed only when the entry at its path is still the
directory the member wrote: a symlink, or another entry, that a later member put there
SHALL NOT be changed, and the change SHALL NOT follow a symlink. A directory that a
member reaches through a directory symlink of the caller's SHALL be taken by where it
physically is, with its parents resolved: that place sets its depth, and the change
reaches it from the root through that place only. Where several members reach one
directory, the one written last SHALL be applied last. A later member that removes the
directory SHALL drop its pending metadata under any spelling that reaches it, under
every policy: through such a symlink, or a case variant on a case-insensitive
filesystem. GNU tar, bsdtar and Python's `tarfile` order these changes the same way.
With the mode applied at once, a stored mode without owner write or search permission
refused every member inside the directory to a non-root user, and each member written
inside changed the directory's modification time. One consequence, which GNU tar shares:
under `TRUSTED`, the only policy that keeps setgid, a setgid directory gets the bit only
after its members are written, so a non-root run does not give them the directory's
group.

#### Scenario: metadata policy matrix

| Case | Expected |
| --- | --- |
| FILE `mode=0o755` under `STRICT` | Written as `0o755` |
| FILE `mode=0o777` or `0o4755` under `STRICT` | Written as `0o755` |
| FILE `mode=0o660` under `STRICT` | Written as `0o640`: a bit the file did not store is never added |
| FILE `mode=0o011` or `0o655` under `STRICT` | Written as `0o000` / `0o644`: without the owner execute bit, group and other execute are cleared too, as `tarfile`'s `data` filter does |
| FILE `mode=0o755` under `STANDARD` | Execute bits preserved; setuid/setgid/sticky stripped |
| FILE with uid/gid under `TRUSTED` as root | uid/gid applied |
| FILE with uid/gid under `STANDARD` | A `filter` sees the stored uid/gid; nothing is chowned |
| Any policy, unsafe path/link/special file | Universal safety rejection still applies |
| DIRECTORY `d/` stored `0o555` or `0o644` under `STANDARD`, then `d/f`, non-root user | `d/f` `EXTRACTED`; `d` ends with the stored mode |
| DIRECTORY `d/` with a stored mtime, then `d/f` | `d` ends with the stored mtime |
| DIRECTORY `d/`, then `d/f`, then a member that stops the run | `d` ends with its stored mode and mtime |
| DIRECTORY `d/` replaced under `REPLACE` by a symlink `d -> t` | `t` keeps its own mode and mtime |
| `s -> .`, DIRECTORY `s/d/` `0o700`, then `REPLACE` removes `d` for a refused symlink `d -> d`, then `d/x` | `d` is a plain parent: it does not get `0o700` or the stored mtime |
| DIRECTORY `t/`, DIRECTORY `a/b/c/` `0o000`, `a/b/c/s -> ../../../t`, DIRECTORY `a/b/c/s/u/` `0o750`, non-root user | `t/u` ends with `0o750` and its stored mtime |
| `s -> .`, FILE `s/d/f`, then DIRECTORY `d/` `0o700` | `d` ends with `0o700` and the stored mtime; `kept_mode` is `None` |
| `s -> .`, DIRECTORY `d/` `0o700`, then DIRECTORY `s/d/` `0o750` | `d` ends with `0o750`, the member written last |

### Requirement: Overwrite Policy

The system SHALL enforce `OverwritePolicy` whenever a destination entry already
exists at the transformed member path:

```python
class OverwritePolicy(Enum):
    ERROR = "error"
    SKIP = "skip"
    REPLACE = "replace"
    RENAME = "rename"
```

`ERROR` raises a per-member `ExtractionError` governed by `OnError`; `SKIP`
records a `NOT_OVERWRITTEN` result and is not a failure. Existence checks SHALL use
`lstat` semantics so dangling symlinks count as existing entries. `REPLACE` SHALL
be atomic wherever the platform permits, and SHALL never write through a symlink.

On Windows, a junction already in `dest` SHALL be treated as a symlink to a directory:
the policy meets the link and not what it points to, `REPLACE` removes the junction
alone, and a DIRECTORY member does not merge through it. A volume mounted in a folder
is stored as a junction too, and is a directory, as a mount point is on POSIX. So is an
entry stored as a junction whose target cannot be read.

`dest` itself MAY be a symlink or a junction to a directory. No member replaces, renames
or clashes with it: a `./` member merges into the directory it leads to, under every
policy.

FILE and HARDLINK replacement SHALL be atomic: the new entry is built beside the
destination (a temp file for FILE data, a temp link for HARDLINK), metadata is
applied to it, and `os.replace()` moves it onto the destination. A failure part-way
through preserves the existing entry and discards only the temp. `os.replace()`
moves the entry itself, so a destination symlink is replaced rather than followed.
Windows moves no file over a directory symlink or a junction, so there `REPLACE` removes
that link once the temp is complete, just before the move: a member that fails while it
is read or checked leaves the link.

Under `ERROR`, `SKIP` and `RENAME`, a FILE or HARDLINK whose name the existence check
found free SHALL land only while the name is still free, so an entry another writer
creates there after the check (a second extraction into the same folder) is never
replaced: on POSIX by `link()` then removing the temp name, on Windows by `os.rename()`,
both of which refuse a taken name. `ERROR` then raises its clash and `SKIP` records
`NOT_OVERWRITTEN`, as if the entry had been there at the check. `RENAME` lands on the
next free derived name instead, without decoding the member again, and the result
reports that name as `path`; after 100 names taken in a row the member fails. A SYMLINK
or DIRECTORY whose name is taken after the check gets the same outcome under `ERROR` and
`SKIP`, and under `RENAME` fails with `ExtractionError` "Destination already exists": it
is created at its final name, and the entry there SHALL NOT be removed. Where `link()`
fails for another reason (a filesystem without hard links, the link-count limit), the
landing SHALL fall back to `os.replace()`, which does not see such a writer.

SYMLINK replacement of a file or a symlink SHALL leave the existing entry in place until
the new link has passed the escape re-validation and been created. The check is made
from the link's folder before the entry is removed, and a walk that reaches the entry
being replaced is refused as a loop, as it would reach the link itself once it lands
(`sym A -> a` over the file `a` on a case-insensitive filesystem, or `sym a -> a/../b`
over the file `a`, whose walk passes through `a` before `..`). The link is then created
under a temporary name beside the destination, so a platform that refuses to create it
(Windows without the symlink privilege) fails the member with the entry intact, and
moved onto the destination: by `os.replace()`, or on Windows, where the new link or the
entry is a directory link, by removing the entry and renaming the link. The check runs
again once the link has landed. On Windows the check before landing cannot follow every
walk (the platform resolves links itself); a link the second check refuses is removed,
and archivey tries to create again a symlink it replaced, at the destination's spelling
(on a case-insensitive filesystem, the new member's). If that fails, the old symlink
stays absent and a warning is logged; the refused member still reports `BLOCKED`, and an
earlier member that wrote the old symlink reports `OVERWRITTEN`. DIRECTORY replacement
SHALL remove the existing entry and create fresh, as a directory cannot be renamed over
a non-directory, and a SYMLINK landing on an empty directory removes the directory
first, as a FILE does. `RENAME` is the exception for a DIRECTORY member: when its
destination holds a file or a symlink (a symlink to a directory included, as it is never
written through), that entry SHALL NOT be removed, and the directory SHALL be written
under a derived name (see the cross-platform name-safety requirement). Every later member
whose destination lies inside the directory's requested path SHALL follow it: `dd/f` is
written at `dd (1)/f`, and reports `requested_path` `dd/f` and `path` `dd (1)/f`. A later
DIRECTORY member with the directory's own name merges into `dd (1)/`, as directories
merge. A non-directory member with that name is not inside the directory: it resolves its
own collision from the name it asked for (`dd (2)`, not `dd (1) (1)`).

A member also implies a directory for each parent of its destination, whether or not the
archive lists a directory entry for it. Where such a parent holds an entry that was there
before the run and is not a directory (a file, a dangling symlink, or a symlink to a
non-directory), that parent SHALL meet `OverwritePolicy` as an explicit DIRECTORY entry
at that path would, and the member SHALL get the outcome that entry would get: `ERROR`
fails the member with an `ExtractionError` naming the parent ("Destination already
exists"), governed by `OnError`; `SKIP` records `NOT_OVERWRITTEN` and leaves the entry;
`REPLACE` removes the entry and writes the member under a new directory there; `RENAME`
leaves the entry and writes the member under a derived name for the parent (`foo/x` at
`foo (1)/x`, `requested_path` `foo/x`), which later members inside it follow as above.
The entry already there SHALL NOT cause a raw `OSError` to leave the library; a
filesystem failure creating the parent (no space, no permission) still propagates as an
`OSError`, recorded as `FAILED` under `OnError.CONTINUE`. The same applies to the
members inside an explicit DIRECTORY entry that `ERROR` or `SKIP` left out. The entry is
not a collision event, so `collided_with` stays `None`. A symlink of the caller's that
resolves to a directory is a directory here and is followed, subject to the parent
resolution check. A parent that is a non-directory this run wrote is not covered: the
member fails as the `OnError` matrix states. That holds however the archive spelled the
earlier member: `s/f` written through the caller's symlink `s -> e` is the run's
file at `e/f`, so a later `e/f/x` fails against it under every policy.

Replacing an existing directory with any member type removes the directory first, and
only an **empty** one: a directory that holds entries SHALL NOT be removed, and the
replacing member SHALL fail with an `ExtractionError` governed by `OnError` (as GNU tar
does without `--recursive-unlink`). Removing a tree would take the members this run wrote
into it, which would still report `EXTRACTED`, and the caller's own files when the
directory was already there. When a member of this run wrote the removed directory, under
any spelling that reaches it (through a directory symlink of the caller's, under every
policy, or a case variant on a case-insensitive filesystem, under `STRICT` and `STANDARD`),
that member's result SHALL be revised to `OVERWRITTEN`, and so SHALL it under `TRUSTED`
for a case variant that the filesystem makes the same directory. Outside
`TRUSTED`, the replacing member collided with that directory (see the O2 collision
requirement), so its `collided_with` names it and `AbortOn.NAME_COLLISION` fires before
the directory is removed. Under `TRUSTED` there is no collision event: `collided_with`
stays `None` and the abort does not fire, while the earlier result is still revised.

A DIRECTORY member whose destination is a directory that was there before the run (the
destination root, for a `./` member, when the call did not create it, or any directory
this run neither wrote nor created as a parent) SHALL leave that directory's mode,
ownership and times unchanged. When the member's effective mode differs from the
directory's, the result SHALL carry the mode the directory kept in
`ExtractionResult.kept_mode`; otherwise `kept_mode` is `None`, and the times were still
left alone. On Windows a mode sets only the read-only attribute, so the member's mode is
compared as Windows would store it (`0o777`, or `0o555` without owner write): a `0o755`
member over a writable directory reports no `kept_mode`. A directory this run wrote or
created is recognized under any spelling that reaches it, under every policy: through a
directory symlink of the caller's, and a case variant on a case-insensitive
filesystem.

A HARDLINK is made against the path its source member was written to only while that
path still holds the source's content. Once a later member replaces that path, the path
SHALL no longer serve as the source: a re-readable source is re-read by the second pass,
as an excluded one is, and a forward-only one fails the link. A source path that is not
a regular file when the link is made (a symlink put there) SHALL NOT be linked.

A HARDLINK whose target member is a SYMLINK, directly or through other hard links, SHALL
be written as a symlink with that member's target, read from the hardlink's own
directory, and checked like any symlink: it is a second name for the symlink, as GNU tar
creates it. When that member has no target, the HARDLINK SHALL fail instead, and SHALL
NOT be refused because the symlink was. The caller's filter SHALL see the HARDLINK as
listed, and the member on its `ExtractionResult` stays that HARDLINK; only what is
written is a symlink.

A HARDLINK SHALL resolve only to a member listed before it, in every format and in both
modes: a link whose only target comes later fails in random access as in a streaming
pass. This matches the format's own tool: `tar(1)` and `unrar` link to what they have
already written, and `unrar` refuses a link whose target comes later. ZIP, 7z and ISO
store no hard-link record (7-Zip writes two full copies to a `.7z`), so their readers
list no HARDLINK.

Where `REPLACE` removes an existing entry that a **member of this same run** wrote,
and the replacing write then fails, that earlier member's content is gone. Its
`ExtractionResult` SHALL be revised to `ExtractionStatus.OVERWRITTEN` even though no
member ended up holding the destination — a result SHALL NOT report `EXTRACTED` for
content that no longer exists.

`RENAME` writes a colliding entry under a deterministic derived name (`name (1)`,
inserted before the final suffix) rather than overwriting — see the cross-platform
name-safety requirement.

#### Scenario: overwrite matrix

| Case | Expected |
| --- | --- |
| Existing path under `ERROR` | `ExtractionError`; existing entry unmodified |
| Existing path under `SKIP` | `ExtractionResult.status == NOT_OVERWRITTEN`, `path=None`, no exception |
| Symlink for which the archive records no target | `ExtractionResult.status == LINK_TARGET_UNAVAILABLE`, `path=None`, no exception, under either `OnError` |
| Under `ERROR`, another writer creates the member's free name after the existence check (FILE or HARDLINK) | `ExtractionError` "Destination already exists"; the other writer's file stays |
| The same under `SKIP` | `NOT_OVERWRITTEN`, `path=None`; the other writer's file stays |
| The same under `RENAME` | `EXTRACTED` at the next free `name (N)`, reported as `path`; the other writer's file stays |
| A SYMLINK or DIRECTORY whose free name another writer takes after collision resolution, under `RENAME` | `ExtractionError` "Destination already exists"; the other writer's file stays |
| Same, POSIX filesystem whose `link()` fails with `EPERM` | Lands with `os.replace()`; the member is written |
| Existing file under `REPLACE` | Fresh file is written via temp file + `os.replace()` |
| Existing entry replaced by a HARDLINK under `REPLACE` | Link is built at a temp sibling and `os.replace()`d in; a failure leaves the existing entry intact |
| Existing symlink under `REPLACE` | Symlink entry itself is replaced; bytes never follow the old link |
| `REPLACE` fails mid-stream | Existing file remains unchanged; temp is discarded |
| `REPLACE` clears a this-run destination and then fails | The earlier member is revised to `OVERWRITTEN`; no result claims `EXTRACTED` at the emptied path |
| `REPLACE` removes an empty directory this run wrote | The directory member is revised to `OVERWRITTEN`; outside `TRUSTED` the replacing member's `collided_with` names the directory, and under `TRUSTED` it is `None` |
| Dangling symlink under `ERROR` or `SKIP` | Treated as existing; no write-through to target |
| `foo/x` with no `foo/` entry, the caller's file at `foo`, under `ERROR` | `foo/x` `FAILED` with `ExtractionError` ("Destination already exists"); the file is kept |
| The same under `SKIP` | `foo/x` `NOT_OVERWRITTEN`; the file is kept |
| The same under `REPLACE` | The file is removed; `foo/x` `EXTRACTED` under a new directory `foo/` |
| The same under `RENAME` | The file is kept; `foo/x` `EXTRACTED` at `foo (1)/x`, and later members under `foo/` follow it there |

### Requirement: Extraction as a Composable Module

The system SHALL implement safe extraction in a dedicated coordinator module
separate from reader backends and format detection. `ArchiveReader.extract_all()`
delegates to `ExtractionCoordinator`, which drives one unified forward pass over
`(member, stream)` pairs in streaming and random-access modes.

The coordinator SHALL own member selection, transient metadata transforms, user
filter application, `BombTracker` calls, progress callbacks, result accumulation,
and extraction diagnostics. Reader generators yield original mutable members so
backend late-bound updates remain visible; copy-producing transforms/filters do
not detach streamed members from backend updates.

#### Scenario: coordinator matrix

| Case | Expected |
| --- | --- |
| `extract_all()` in random-access mode | Uses `ExtractionCoordinator.run()` forward pass |
| `extract_all()` in streaming mode | Uses the same coordinator pass and consumes the streaming pass per `access-mode-and-cost` |
| Backend fills late-bound fields while streaming | Original member in `ExtractionResult` and `BombTracker` sees the final source metadata |

### Requirement: Enforce Cumulative Max-Extracted-Bytes Limit

The system SHALL track total bytes written across a single
`extract_all()` call and raise `ResourceLimitError` at the chunk boundary where
the total exceeds `max_extracted_bytes`. The default is 2 GiB
(2,147,483,648 bytes). Callers override it through `ExtractionLimits`; `None` via
`ExtractionLimits.UNLIMITED` disables this guard.

The limit SHALL be tracked by one `BombTracker` per extraction call. It is a
global resource guard: when it trips, extraction halts and no later members are
processed regardless of `OnError`.

Bytes a hard link writes as a copy (across a device boundary, or past the filesystem's
link-count limit) SHALL count toward the limit. A declared link count can drive real
writes, one copy per limit's worth of links, so the bytes copied past the link-count
limit SHALL also count toward the archive-wide `max_ratio` guard: a small archive must
not write far more than its size by declaring many links to one member. A cross-device
copy SHALL NOT count toward either ratio, because it depends on where the caller extracts
to, not on the archive, and neither copy counts toward the per-member ratio.

A copy that a streaming pass takes back as superseded SHALL stop counting toward the
limit once no entry on disk holds its bytes ("Skip non-current members by default"). The
written-byte total that progress reports still includes it.

#### Scenario: cumulative byte limit matrix

| Case | Expected |
| --- | --- |
| Running written-byte total crosses `max_extracted_bytes` | Immediate `ResourceLimitError`; extraction halts |
| `ExtractionLimits(max_extracted_bytes=10 * 2**30)` | Enforced cumulative limit is 10 GiB |
| `ExtractionLimits.UNLIMITED` | Cumulative byte guard is disabled |

### Requirement: Enforce Per-ArchiveMember Max Decompression Ratio

The system SHALL raise `ResourceLimitError` when a single member's output exceeds
`max_ratio * member.compressed_size` after that member's output crosses
`ratio_activation_threshold`. The fields are `DecoderLimits`'; defaults are
`max_ratio=800.0` and threshold 5 MiB. 800 sits below Deflate's ceiling of about
1032:1, so zero-filled Deflate data (about 1003 to 1032:1) is refused every time, as
it is in every other codec, rather than by a few bytes. The ratio is per-member output, not cumulative output, and is checked only
when `member.compressed_size` is known and greater than zero. The original member
is used so late-bound compressed-size metadata remains accurate.

This guard SHALL be independent of cumulative bytes and archive-wide ratio
guards. A ratio violation for one member is member-scoped and may be continued
under `OnError.CONTINUE`; global guards remain always-stop.

#### Scenario: per-member ratio matrix

| Case | Expected |
| --- | --- |
| Member output exceeds ratio after threshold | `ResourceLimitError` while processing that member |
| Tiny highly-compressible member stays below threshold | No ratio error; threshold prevents false positive |
| `compressed_size is None` or `0` | Per-member ratio skipped; cumulative/global guards still apply |
| `DecoderLimits(max_ratio=100)` in the config | Members over 100:1 trip this guard |

### Requirement: A recorded size decides the per-member ratio before decoding

A member stream never yields more than the member's recorded `size` (a byte past it
is `CorruptionError`), so a recorded size bounds the member's output. When a FILE
member is about to be decoded (`BombTracker.check_recorded_size()`, called at the
start of every FILE write, after the selector, the filter, the policy checks and the
overwrite policy have accepted it), the system SHALL refuse it with the per-member
`ResourceLimitError` when its `size` exceeds both `ratio_activation_threshold` and
`max_ratio * compressed_size` (only when both are known and `compressed_size` is
greater than zero). The refusal is member-scoped, as the measured per-member check's
is, and the member has no temp file and adds no bytes to any counter. When the orphan pass
writes an excluded hard-link source's content at a link's path, the source's sizes are
the ones checked.

For a member that delivers its whole recorded `size`, this is the verdict the measured
check would reach after decoding past the threshold. A member whose data stops short
of its recorded `size` is refused here as over the ratio, where the measured check
might not trip and the read would fail as damaged instead; either way only that member
fails.

The archive-wide ratios SHALL NOT be checked from recorded sizes. A recorded size is
unverified until the member is decoded, and refusing the archive-wide (always-stop)
ratio on it would stop the run on one damaged member and lose the intact members after
it. The measured archive-wide checks stop at the chunk that crosses the limit, so an
earlier check would save little. Members without a recorded `size` or
`compressed_size` are left to the measured checks, which still run on every chunk.

#### Scenario: recorded-size ratio matrix

| Case | Expected |
| --- | --- |
| Member whose recorded sizes are over the per-member ratio after the threshold | Per-member `ResourceLimitError` before any byte of it is written; under `OnError.CONTINUE` the rest are extracted |
| Member whose recorded sizes overstate its data | Only that member fails, whichever error names it |

### Requirement: Bomb Protection Scope

The system SHALL apply `max_extracted_bytes` and `max_entries` only during
`ArchiveReader.extract_all()`. The system SHALL apply `max_ratio` to every member
stream a caller reads as well: `ArchiveReader.open()`, `ArchiveReader.read()` and the
streams `stream_members()` yields (Requirement: A member read is held to the ratio),
to every decode of a container inside a compression stream, listing included
(Requirement: A compressed container's decode is held to the archive-wide ratio), and
to the stream `open_stream()` returns, by the archive-wide rule against the compressed
source (its trusted size, or the compressed bytes it has consumed when the size is not
known), as a member read of the same bytes through `open_archive()` is held.
Extraction's own passes are held by its tracker, to the limits the `extract_all` call
was given. Listing materialization caps are separate (`ListingLimits` in
`archive-reading`).

#### Scenario: bomb-scope matrix

| Case | Expected |
| --- | --- |
| `reader.read(member)` on a member past `max_ratio` of its compressed size | `ResourceLimitError` for that member, before the whole member is held in memory |
| `reader.open(member)` read past the ratio | The read that crosses it raises `ResourceLimitError` |
| `reader.read(member)` on a large member under the ratio | All bytes returned; no byte cap applies to a read |
| `reader.members()` on a metadata bomb | `ListingLimits` / `ResourceLimitError` per `archive-reading`, not `ExtractionLimits` |
| `reader.members()` on a container inside a compression stream past `max_ratio` | `ResourceLimitError` from the archive-wide ratio |
| `open_stream(p)` read past `max_ratio` of the compressed file, `p` a bare `.gz` or `.bz2` | The read or seek that crosses it raises `ResourceLimitError`, as `open_archive(p)` then `read()` of its member does |
| `open_stream(pipe)` read past `max_ratio` of the bytes taken from the pipe | `ResourceLimitError` once the output passes `live_ratio_activation_threshold` |

### Requirement: A member read is held to the ratio

A caller that reads member data (to scan, hash or test an archive) pays for the decode
whether or not anything is written, and some codecs (bzip2, xz, zstd) expand a few
bytes into gigabytes. The system SHALL hold each member stream that `open()` returns or
`stream_members()` yields to the reader's `decoder_limits.max_ratio` by the two
rules extraction applies to what it writes:

- **Per member.** Once the furthest offset the stream has decoded passes
  `ratio_activation_threshold`, and its ratio to the member's recorded
  `compressed_size` (when the archive records a non-zero one) passes `max_ratio`, the
  read or seek that crosses it SHALL raise `ResourceLimitError` for that member. It is
  not the always-stop kind, so a pass can go on to the next member.
- **Across the reader.** The output of all the reader's member reads together, each
  member the caller reads counted once at the furthest offset any read of it reached, is
  judged by the archive-wide rule (`archive_ratio_refusal`: the static denominator, or
  the live one past `live_ratio_activation_threshold`). Crossing it SHALL raise the
  always-stop `ResourceLimitError`. Where neither denominator exists (an archive read
  from a non-seekable stream that is not inside a compression stream: no trusted size,
  and no counter installed), this rule does not apply to reads, as it does not to
  extraction; extraction keeps `max_extracted_bytes` there, and a read keeps only the
  per-member rule.

A member whose data is a run of the archive stream's own bytes, as every TAR member's is
except a sparse one's (a TAR is compressed as a whole, if at all), SHALL NOT be held:
it cannot pass 1:1, and where the stream is compressed its decode is already held to the
archive-wide ratio. It SHALL be counted toward the archive-wide total at its recorded
size when its stream is handed out, read or not, so a member that is held (a sparse
one) is judged with it. Counting more than was read can only refuse sooner.

A link that `open()` follows (a hard link or symlink) and a RAR file copy hand out
another member's data. The per-member rule SHALL judge them as that member, against its
`compressed_size`. The archive-wide total SHALL count them as the member the caller
asked for, so N members that hand out one member's data count N times: their output is
N times those bytes, and each costs the archive only a small record. Where that data is
the archive stream's own bytes, the read SHALL be judged at its recorded size when the
stream is handed out, since no guard sees those bytes again. The read
that crosses a limit SHALL NOT return the bytes it decoded. Reads and forward seeks
reach the decoder in steps of at most 1 MiB, so a `read()` of a whole member stops
within a step of the limit instead of first holding all of it in memory. A decoder
error raises from the call that meets it, as without the guard. `max_ratio=None`
turns it off.

#### Scenario: member read matrix

| Case | Expected |
| --- | --- |
| ZIP member of 200 MiB of zeros (Deflate, about 1030:1) | `open()` + read and `stream_members()` raise `ResourceLimitError` once the ratio passes 800:1 |
| `.bz2` of 200 MiB of zeros | `read()` raises after about 5 MiB decoded |
| `stream_members()` over an archive whose second member is over the ratio | The second member's read raises; the pass yields the third |
| Archive of many members under 5 MiB each, together past the ratio of the archive's size | The read that crosses the archive-wide ratio raises the always-stop error |
| The same member read twice | Counted once toward the archive-wide total |
| Many hard links or symlinks to one TAR or RPM file, each read with `read()`, together past the ratio of the archive's size | The `open()` that crosses the archive-wide ratio raises the always-stop error |
| Many XAR files naming one heap range, or ISO records naming one extent, each read | The read that crosses the archive-wide ratio raises the always-stop error |
| `DecoderLimits(max_ratio=None)` in the reader's config | Reads, lists and extracts unchanged |

### Requirement: Progress Reporting via on_progress Callback

The system SHALL accept optional `on_progress` callbacks on both extraction APIs
and report progress with `ExtractionProgress`:

```python
@dataclass
class ExtractionProgress:
    member: ArchiveMember
    bytes_written: int
    total_bytes_estimated: int | None
    members_done: int
    members_total: int | None
    member_bytes_written: int
    members_extracted: int
    members_blocked: int
```

`bytes_written` is cumulative for the operation. `member_bytes_written` is the
output bytes written for the **current** member so far. `total_bytes_estimated`
is `None` when the format lacks uncompressed size information; `members_total` is
`None` when the attempted member count cannot be known without a scan. When a
free member list exists and a `members` selector is provided, totals SHALL cover
only selected members. `members_done` counts every selected member processed,
including user-filter skips and failures, so it reaches `members_total`;
selector-excluded members are invisible. `members_extracted` / `members_blocked`
are completed-outcome tallies of `EXTRACTED` / `BLOCKED` results so far (on
intra-member reports they exclude the in-flight member); other statuses advance
`members_done` without incrementing either. Predicate selectors evaluated against
an upfront index MUST be pure functions of the member.

For a ZIP read from a non-seekable source ("A ZIP extracted from a non-seekable source
is settled at the end of the pass"), a member's reports SHALL be made while its data is
staged, its intra-member reports and terminal report together, so `members_done` counts
the members staged and can count one that is then not placed. `members_extracted` and
`members_blocked` count placed outcomes: they stay 0 during the pass, and placement
SHALL make one more report when it ends, naming the last member it handled, with the
final tallies.

For a FILE member with a streamed body, the callback MAY be invoked **more than
once** as bytes are written: intra-member reports carry `member` = the current
member, `members_done` = the number of members fully completed *before* this one,
and a non-decreasing `member_bytes_written` that has not yet reached the member's
size. Each processed member SHALL additionally produce a terminal report in which
`member_bytes_written` equals the member's `size` (or, when `size` is unknown,
the final observed byte count), and no report before it SHALL say so, so a consumer can
always complete a per-member progress bar. Members without a streamed body (directories,
symlinks, hardlinks) SHALL produce a single report with `member_bytes_written == 0`. The
reporting frequency is bounded by the extraction copy chunk size; when `on_progress` is
`None`, no additional per-chunk work is performed beyond existing byte counting.

#### Scenario: progress matrix

| Case | Expected |
| --- | --- |
| `extract_all(..., on_progress=cb)` | `cb` called with cumulative bytes, per-member bytes, and counters |
| Large FILE member streamed | `cb` invoked multiple times with non-decreasing `member_bytes_written`, ending at the member `size` |
| A member of exactly two copy chunks, its size stored or unknown | Two reports; only the last gives the full size |
| FILE member smaller than one copy chunk | `cb` invoked once with `member_bytes_written == size` |
| Directory / symlink / hardlink member | Single report with `member_bytes_written == 0` |
| Member with unknown `size` (late-bound / streaming) | `member_bytes_written` still reported; terminal report equals final observed byte count |
| Format cannot provide uncompressed sizes | `total_bytes_estimated is None` |
| Free list + selector | Totals cover selected members only; filter skips/failures still advance `members_done` |
| Terminal report after `EXTRACTED` / `BLOCKED` | `members_extracted` / `members_blocked` match completed outcome tallies |
| `on_progress is None` | No callback; no extra per-chunk work beyond byte counting |
| ZIP from a pipe, three members, the directory drops the second | Each member's reports made in order while staged; one more report after placement with the final tallies |

### Requirement: Per-ArchiveMember ExtractionResult with Status

`ExtractionReport.results` SHALL contain one `ExtractionResult` for every
selected member the coordinator processes when the operation completes, including
members blocked by universal/policy checks. Selector
exclusions are outside the operation and have no result; a user `filter` that
returns `None` likewise drops the member with **no** `ExtractionResult` (it is a
caller-elected exclusion, not an extraction outcome).

```python
@dataclass(frozen=True)
class ExtractionResult:
    member: ArchiveMember
    path: Path | None
    status: ExtractionStatus
    error: ArchiveyError | OSError | None = None
    requested_path: Path | None = None
    presented_name: str | None = None
    rewrites: frozenset[NameRewrite] = frozenset()
    failure_group_id: str | None = None
    failure_group_size: int | None = None
    collided_with: Path | None = None

class ExtractionStatus(StrEnum):
    EXTRACTED = "extracted"
    NOT_OVERWRITTEN = "not_overwritten"
    SUPERSEDED = "superseded"
    OVERWRITTEN = "overwritten"
    BLOCKED = "blocked"
    FAILED = "failed"
    LINK_TARGET_UNAVAILABLE = "link_target_unavailable"

class NameRewrite(StrEnum):
    REROOTED = "rerooted"
    PORTABLE_NAME = "portable_name"
```

`ExtractionReport.results` SHALL be the **sole authoritative record** of per-member
extraction outcomes. No per-member extraction fact SHALL additionally be reported
through the diagnostics channel.

Statuses SHALL mean: `EXTRACTED` created an entry (`path` set, `error=None`);
`NOT_OVERWRITTEN` left an existing destination in place because
`OverwritePolicy.SKIP` found one (`path=None`, `error=None`); `SUPERSEDED` is a
non-current duplicate skipped by the hardwired last-entry-wins rule (`path=None`,
`error=None`); `OVERWRITTEN` was written and then had its destination replaced by a
later member under `OverwritePolicy.REPLACE` (`path=None`, `error=None`);
`BLOCKED` is a continued `FilterRejectionError` (a universal path-safety check or a
policy filter blocked the member); `FAILED` is a continued non-rejection per-member
`ArchiveyError` or permitted filesystem `OSError`; `LINK_TARGET_UNAVAILABLE` is a member the archive
describes but does not carry enough information to write — a symlink for which it
records no target at all (`path=None`, `error=None`, `requested_path` set). `NOT_OVERWRITTEN`,
`SUPERSEDED`, `OVERWRITTEN` and `LINK_TARGET_UNAVAILABLE` are not failures.

A symlink for which **the archive records no target** SHALL be recorded
`LINK_TARGET_UNAVAILABLE` rather than raised as a per-member failure, under either `OnError`
value, and SHALL NOT disturb an existing destination: the check happens before overwrite resolution, so `OverwritePolicy.REPLACE`
does not unlink an entry for a member that is not going to be written. The archive's
omission is reported through the diagnostics channel
(`SYMLINK_TARGET_UNAVAILABLE`, an archive-integrity code), which is where an anomaly in
the archive's own metadata belongs; the extraction result records only what extraction
did about it. This is not confined to one cause: a writer that discarded the target
(7-Zip records none for a directory reparse point), a reparse buffer that names nothing,
a member carrying no data at all and a stored target that is the empty string leave
extraction with the same nothing to write. No filesystem accepts an empty link target, so
the reader SHALL list such a link with `link_target=None` and report it as it reports the
other causes, rather than presenting `""`.

What the archive records is the condition, not whether this read produced a target.
An unset `link_target` has two other causes, and in both the archive carries a target
this read could not produce: **not resolved yet** — a ZIP, 7z or RAR 4 link carries its
target in the member's data, which a streaming pass under `read_link_targets=False`, or
a RAR pass, has already passed when it reads the target — and
**resolved but out of reach**, where the reader looked and the bytes were compressed,
split across volumes or encrypted. Recording either `LINK_TARGET_UNAVAILABLE` would
report success while dropping a member the archive describes in full, so both SHALL
stay a per-member failure. The reader SHALL therefore report which of the two an empty
lookup was, rather than leaving extraction to infer it from the lookup having run.

"Not resolved yet" is about the target's *bytes*, so it SHALL NOT be reached for a
member whose absent target the header already states. Where a reader can tell from
metadata alone that the archive records no target — a reparse point a writer stored no
data for is the case that exists — it SHALL settle that while typing the member, not in
a lookup that reads data. Otherwise the two paragraphs above disagree in a streaming
pass whose lookup runs late (at EOF, or only when extraction reads the link): the
member the first one names would take the second one's per-member failure, and the
library default would abort the archive on exactly the entry this outcome was added
for.

That is also the bound on the read modes. `LINK_TARGET_UNAVAILABLE` holds in a
streaming pass exactly for the members a reader settles from metadata; where the
archive's omission is legible only in the member's *data* — a reparse buffer that names
nothing, bytes that are not a link buffer at all, a RAR3/4 link carrying none — a
streaming pass that reads targets late (a RAR pass, or any pass under
`read_link_targets=False`) does not learn it until the member has already been written
or not. Those SHALL take the per-member failure that an unresolved target
takes, and the library default aborts the archive there. Settling them in a streaming
pass would mean holding a reparse point's data until the member is written, which is a
different guarantee and is not required here. ZIP and 7z passes do learn it at the
member: under `read_link_targets=True` each reads a reparse-flagged member's data as it reaches
it, so a member whose bytes are not a link buffer is a file by the time extraction sees
it, and is written as one. A directory-shaped entry is the exception: it stays a link
with no target (`archive-reading`, "Link targets stored as member data are read only
when configured").

`requested_path` carries the destination the coordinator intended before
overwrite/rename resolution; it equals `path` for an ordinary write, one that landed
under an earlier spelling of the same entry included (see "one spelling for each
entry"), and `requested_path != path and status == EXTRACTED` marks a member that
`OverwritePolicy.RENAME` moved (see the cross-platform name-safety requirement): either
the member was renamed itself, or it lies inside a DIRECTORY member that was, and kept
its path relative to that directory. An anti-item inside a renamed directory reports the
same pair. Its `path` is where it deleted, not a rename. On an `OVERWRITTEN` result it
retains the destination the member did write to, so a caller can join it to the
replacing member's `path`.

`presented_name` SHALL carry the member's full relative name **before** a safety
rewrite, and SHALL be `None` when no safety rewrite reached disk. The safety rewrites
are the portable-name rewrite and the absolute-name re-root. After a re-root it is the
stored name, even if a portable rewrite followed. A re-root the caller's `filter`
replaced with a name of its own is not a rewrite. `presented_name` is distinct from
`path` (the final on-disk spelling) and, except after a re-root, from `member.name`
(the archive's spelling): a caller `filter` rename followed by a portable rewrite
produces three spellings, and only `presented_name` records the middle one.

`rewrites` SHALL name each safety rewrite that reached disk, one `NameRewrite` value per
source: `REROOTED` for the absolute-name re-root and `PORTABLE_NAME` for the
portable-name rewrite. It SHALL be empty exactly when `presented_name` is `None`, and
SHALL hold both values when a re-root and a portable rewrite both ran. A caller reads
the kind of rewrite from it, not from the shape of `presented_name`.

`collided_with` SHALL carry the already-written destination this member collided
with, and SHALL be `None` when nothing this run held the name. It SHALL be set under
exactly the condition that constitutes a collision *event* — a destination claimed by
a member of this same run, under a non-`TRUSTED` policy — and therefore for **every**
resolution: `SKIP`, `ERROR`, a `REPLACE` merge, and `RENAME` alike. An obstacle that
was already on disk before extraction started is not a collision event and SHALL
leave the field `None`; the destination is recorded in `requested_path` regardless.

This is what makes the collision *cause* a property of the result rather than an
inference over the report: without it, a member blocked by another member of this run
and a member blocked by a pre-existing file produce identical results under every
policy. Callers MAY join to the blocking member by plain path equality against another
result's `path`, or its `requested_path` when that member was itself later revised to
`OVERWRITTEN` and no longer holds a live path.

`failure_group_id` / `failure_group_size` SHALL both be set only when one failed
hardlink source causes `N` `FAILED` link results, which SHALL share one group id and
`failure_group_size=N`; otherwise both are `None`. The id SHALL be a `str` generated
as `uuid.uuid4().hex` — the shape and generation the field carried on the diagnostics
channel before it moved here; relocating it did not change its type. It is opaque:
callers MAY compare ids for equality to join a group, and SHALL NOT rely on ordering,
format, or cross-run stability.

`ExtractionResult` has no diagnostics field; `status`, `error` and the fields above
are the per-result outcome.

#### Scenario: collision cause is recorded on the result

| Case | `collided_with` |
| --- | --- |
| Blocked by a member of this run (`SKIP` / `ERROR` / `REPLACE` / `RENAME`) | the prior member's written path |
| A non-directory member blocked by a directory this run wrote, or created as a parent of an earlier member | that directory's path |
| Blocked by an entry already on disk before extraction | `None` |
| No collision at all | `None` |
| Any collision under `ExtractionPolicy.TRUSTED` | `None` (no collision event) |

#### Scenario: result/status matrix

| Case | Expected |
| --- | --- |
| User filter returns `None` | No `ExtractionResult`; no result-count impact (like a selector exclusion) |
| User filter returns anything but an `ArchiveMember` or `None` | `TypeError` naming what it returned; the call ends (a caller bug, not a member outcome) |
| `extract_all()` on a directory source with `dest` inside that directory | `ExtractionError` before anything is created (the pass would read its own output) |
| `extract_all()` with `dest` under a symlink loop, any format | `OSError` (`ELOOP`), as `mkdir` raises it, before anything is created |
| `extract_all()` with `dest` itself a symlink loop, any format | `ExtractionError`, as for any `dest` that exists and is not a directory; nothing created |
| Selector excludes member | No `ExtractionResult`; no result-count impact |
| Member blocked by `FilterRejectionError` under `CONTINUE` | Result is `BLOCKED` with matching error; no diagnostic emitted |
| Member write raises `OSError` under `CONTINUE` | Result is `FAILED` with matching error; no diagnostic emitted |
| Member written successfully | Result is `EXTRACTED`, `path` points to created entry |
| Existing destination under `OverwritePolicy.SKIP` | Result is `NOT_OVERWRITTEN`, `path=None` |
| One failed source causes three hardlink results to fail | Three `FAILED` results sharing one `failure_group_id` with `failure_group_size=3` |

#### Scenario: replaced-member matrix

| Case | Expected |
| --- | --- |
| `A.txt` then `a.txt` under `REPLACE` (non-`TRUSTED`) | `A.txt` revised to `OVERWRITTEN` (`path=None`, `requested_path` kept); `a.txt` is `EXTRACTED` at that path |
| Same pair under `SKIP` | `A.txt` stays `EXTRACTED`; `a.txt` is `NOT_OVERWRITTEN` with `requested_path` set |
| Same pair under `RENAME` | Both `EXTRACTED`; second has `requested_path != path` |
| Same pair under `ERROR` | `A.txt` stays `EXTRACTED`; `a.txt` is `FAILED` with the error |
| Same pair under `TRUSTED` | No collision event; local OS behavior. Where the filesystem makes both names one file and `REPLACE` applies, `A.txt` is revised to `OVERWRITTEN` and `a.txt` is `EXTRACTED` with `path` and `requested_path` `A.txt` |
| Result ordering after a retroactive revision | Results stay in member-processing order; only the revised member's fields change |

### Requirement: One problem setting (on_problem)

`extract_all()` SHALL take one setting, `on_problem=` (`OnProblem`), for what a
**problem** does: a member that failed (the `OnError` requirement below) or was refused
(`BLOCKED`). Its values SHALL map onto the internal switches the requirements below
describe:

| `on_problem` | Same as | Call ends |
| --- | --- | --- |
| `"stop"` | `OnError.STOP`, `AbortOn.BLOCKED_MEMBER` | The first problem raises at once; no report |
| `"finish"` (default) | `OnError.CONTINUE`, `OnBlocked.SKIP` | Every member is tried; when one had a problem, the first one in member order raises with the full report as its `report` attribute (a refusal raises the summary `FilterRejectionError` of "A refused member raises once the rest are extracted") |
| `"continue"` | `OnError.CONTINUE`, `OnBlocked.SKIP` | Returns the report |
| `"keep_partial"` | `OnError.KEEP_PARTIAL`, `OnBlocked.SKIP` | Returns the report |

Always-stop errors (limits, a halting diagnostic, damage that ends the member list) stop
the run under every value. So does an exception that the caller's `on_progress` or
`on_source_read` raises: it is the caller's own and says nothing about a member, so it
is raised as itself, also under the old keywords. `on_error=`, `on_blocked=` and
`abort_on=` SHALL otherwise keep their 0.5 meaning and defaults through 0.6, each with a
`DeprecationWarning` naming `on_problem=`; passing one with `on_problem=` SHALL raise
`ArchiveyUsageError`.

#### Scenario: on_problem values

| Case | Expected |
| --- | --- |
| Damaged member, then a good one, default | The good one is written; the damaged member's error raises with `report` set |
| Refused member, then a good one, `"stop"` | `FilterRejectionError` at the refused member; the good one is not written |
| Damaged member, `"continue"` | Report returned; the member is `FAILED` |
| `on_error="continue"` alone | `DeprecationWarning`; behaves as in 0.5 |
| `on_problem="continue"` with `on_blocked="skip"` | `ArchiveyUsageError` |
| `on_progress` raises `OSError` while the first member is copied, default | That `OSError` raises at once; no later member is written |

### Requirement: Error Policy (OnError) for extraction failures

This requirement describes the three switches that `on_problem` sets (see "One problem
setting"): `"stop"` is `OnError.STOP` with `AbortOn.BLOCKED_MEMBER`, `"finish"` and
`"continue"` are `OnError.CONTINUE`, and `"keep_partial"` is `OnError.KEEP_PARTIAL`. A
caller reaches `OnError`, `on_blocked` and `AbortOn` directly only through the
deprecated `on_error=`, `on_blocked=` and `abort_on=` keywords.

`OnError.STOP`, `OnError.CONTINUE` and `OnError.KEEP_PARTIAL` SHALL govern per-member
**failures** only — a non-rejection member-scoped `ArchiveyError`, a permitted
read/write `OSError`, or a per-member ratio violation. A policy **block** (a
`FilterRejectionError` from a universal path-safety check or a policy filter) is NOT a
failure: it SHALL always be recorded as a `BLOCKED` `ExtractionResult`, have its partial
output removed, and let extraction proceed — under **every** `OnError` value.
`OnError.STOP` therefore never stops at a blocked member. What the call does once every
member is processed is `on_blocked`'s ("A refused member raises once the rest are
extracted"). Aborting the whole extraction on the first unsafe member (fail-closed
strict security) SHALL be expressed through `AbortOn.BLOCKED_MEMBER`, not through
`OnError`.

Under `CONTINUE`, a member-scoped failure records `FAILED`, removes partial output,
and proceeds.

`KEEP_PARTIAL` SHALL act as `CONTINUE`, except for a FILE whose data fails while it is
copied (damaged data, a check at the end of the data, a write error): its file SHALL
land at its destination as a complete one would, under the same overwrite policy,
holding the bytes the member's data gave before the failure, and its result SHALL be
`FAILED` with the error and `path` set to where it landed. The member SHALL be read at
`recover_partial_data=ALL` whatever the config says, so the read whose check of the
member's own verifier (its CRC, digest or declared size) fails returns its bytes into
the kept file, and so a member whose only damage is
that check keeps every byte; a check made inside a decoder (gzip's trailer CRC) can
still lose the decoder's last output. The kept file SHALL get none of the member's
metadata (no stored mode, owner or times). It SHALL count as written for later members:
a later member meets it as an entry this run wrote, and one that replaces it under
`REPLACE` leaves its result `FAILED` with `path=None`. Nothing SHALL be kept when no
byte was written, when the failure came before the copy, when the failure is a refusal,
a resource limit or a diagnostic that halts, in a dry run, when the landing itself
fails, or for a HARDLINK (written, linked or copied from its source). A kept file SHALL
NOT be a source for later hard links or file copies. From a ZIP read from a non-seekable
source, the bytes staged before the failure SHALL be kept until placement, where the
member lands with them as from a file. When the run raises with no report (the same
damage ends the listing, an abort, a halting error), a note on the raised error SHALL
name each file kept before it.

Under `STOP`, a genuine member failure raises immediately and is not converted to a
continued result. Logging-handler and diagnostic-callback exceptions propagate
unchanged.

Diagnostic disposition SHALL remain authoritative for the diagnostics that still fire
during extraction. Per-member extraction *outcomes* are no longer diagnostics, but
reading an archive while extracting still emits reading diagnostics (invalid
timestamps, unresolvable symlinks, unverifiable digests, stream rewinds); a `RAISE`
disposition on any of those SHALL emit `DiagnosticRaisedError` and halt immediately,
even under `OnError.CONTINUE`, returning no report. Global resource guards (`ResourceLimitError` for cumulative bytes,
archive-wide/live ratio, and max entries), `KeyboardInterrupt`, `MemoryError`, and
unexpected programming exceptions are always-stop and are not swallowed.

#### Scenario: OnError matrix

| Case | Expected |
| --- | --- |
| Member blocked by policy/path-safety under `STOP` | `BLOCKED` result; partial output removed; extraction does **not** halt; later members continue |
| Member blocked by policy/path-safety under `CONTINUE` | `BLOCKED` result; partial output removed; later members continue |
| First member blocked, remaining members extractable, under `STOP` | Run completes; `BLOCKED` + later `EXTRACTED` recorded; no exception at the blocked member; the call ends as `on_blocked` says |
| Corrupt member under `CONTINUE` | Partial output removed; `FAILED` result; later members continue |
| Member failure (e.g. `CorruptionError`) under `STOP` | Original error propagates immediately; failing partial file removed; earlier outputs remain (from a ZIP read from a pipe, less the files that could still be links: `format-zip`) |
| Filesystem `OSError` while writing under `CONTINUE` | Partial output removed; `FAILED` result; extraction proceeds |
| A member under a non-directory this run extracted (file `d`, then `d/f` or directory `d/y`) | Per-member `ExtractionError` naming `d`, not a raw `OSError`, under every `OverwritePolicy` |
| A member under a non-directory already in `dest` before the run (`d/f` over the caller's file `d`) | `d` meets `OverwritePolicy` as an explicit `d/` entry would (see the overwrite requirement); under `ERROR` a per-member `ExtractionError`, not a raw `OSError` |
| Cumulative bytes/live ratio/max entries exceed limit under any `OnError` | `ResourceLimitError` propagates and halts; no later member processed |
| Corrupt member under `KEEP_PARTIAL` | `FAILED` result with the error and `path`; the bytes given before the failure stay at `path`; later members continue |
| Cut member (truncated `.tar.gz`) under `KEEP_PARTIAL`, either access mode | The member's prefix stays at its path; the walk then raises the damage, as under `CONTINUE`, with a note naming the kept file |
| Corrupt member under `KEEP_PARTIAL` whose existing destination `OverwritePolicy.ERROR` refuses | `FAILED`, `path=None`; the existing entry is untouched |
| Member over `DecoderLimits.max_ratio` under `KEEP_PARTIAL` | `FAILED` with `ResourceLimitError`; nothing kept |
| Corrupt member under `KEEP_PARTIAL`, dry run | `FAILED`, `path=None`; nothing written |
| Mixed good/corrupt/blocked archive under `CONTINUE` | Extractable members written; report includes `EXTRACTED` plus `FAILED`/`BLOCKED`; no per-member exception escapes; the call ends as `on_blocked` says |
| Reading diagnostic resolves to `RAISE` under `CONTINUE` (e.g. `MEMBER_TIMESTAMP_INVALID`) | `DiagnosticRaisedError` halts; no report returned |

### Requirement: A ZIP extracted from a non-seekable source is settled at the end of the pass

A ZIP read from a non-seekable source (`pipe=True`) gives each member's type, mode,
host and comment, and the order that decides `is_current`, only in its central
directory, after the last member. During the pass, `extract_all` SHALL write the data of
each member the selection may take into one staging directory, named `.archivey-tmp-`
and a random suffix, directly under the destination root, and SHALL write nothing else
into the destination. Once the directory has been read, it SHALL place the members in
listing order, as the extraction of the same archive from a file places them, each read
from its staged data:

- The selection, the caller's `filter`, the policy's checks, the overwrite policy, name
  collisions and `abort_on` SHALL each act on the member as the directory describes
  it, when the member is placed. A symlink that escapes the destination is therefore
  refused from a pipe as from a file, and nothing is written through a link before
  every member is known.
- During the pass, the universal path-safety checks and the name policy SHALL also run
  on each member as its local header names it, before its data is staged. A member
  they refuse SHALL NOT be staged, and `AbortOn.BLOCKED_MEMBER` and
  `AbortOn.NAME_SANITIZED` SHALL act on that refusal at once, as on a refusal at
  placement. A refusal blocks the member, so under `OnError.STOP` alone the run goes
  on, as at placement. A member's data failure while it is staged SHALL stop an
  `OnError.STOP` run at once. So a hostile archive is refused under `abort_on`, and a
  damaged one under `OnError.STOP`, without decoding the rest of it.
- Five things are known only once the directory has been read, and each SHALL fail
  the member it names, under "Error Policy (OnError)" above: a size or CRC from a
  data descriptor that differs from the central entry; a local header whose CRC, sizes
  or encryption flag the central entry contradicts; two same-name members whose
  directory order reverses their file order (the current one fails, the other becomes
  `SUPERSEDED`); a directory entry with no local entry; and a local header and
  directory entry that store different names. The member's result SHALL be the one
  the extraction from a file gives it, or `FAILED` with `CorruptionError` where that
  result needs bytes the pass did not stage; the overwrite policy decides first. Under
  `OnError.STOP` the first such failure SHALL raise `CorruptionError` when placement
  reaches it.
- A local entry no directory entry points to SHALL NOT be placed, and SHALL be reported
  as `ARCHIVE_UNLISTED_DATA`.
- A run that stops before placement begins SHALL leave nothing it wrote in the
  destination. One that stops during placement SHALL keep the members already placed,
  as an extraction from a file keeps the members before its stop. The staging directory
  SHALL be removed when the run ends, whatever the outcome; one the filesystem refuses
  to remove stays, with a warning.
- The bomb limits SHALL count staged data as decoded output, and each staged file
  toward `max_entries`, when it is staged: a staged file is an entry on disk. One the
  overwrite policy (`SKIP`, `ERROR`) looks set to keep out, as the destination holds an
  entry at the name its local header gives, SHALL count toward `max_entries` only when
  it is placed after all, and at most `max_entries` such members SHALL go uncounted: the
  staging directory never holds more than twice `max_entries` files. So a second
  extraction into the same folder counts only what it writes, as from a file. A staged
  member that is not placed SHALL stop counting toward `max_extracted_bytes` and
  `max_entries`, and SHALL still count toward the archive-wide ratio. Placing a member
  counted while it was staged adds nothing to any count; a member placed with no staged
  data (a directory, a link, an empty file) SHALL count toward `max_entries` when it is
  placed.

Where the two reads MAY differ (DR-5a, shapes only crafted archives have): the
descriptor mismatch and the reversed pair fail a member the extraction from a file
writes; a refusal on the local header's name, or a data failure, can stop a run for a
member the directory then does not select or does not list; a member refused on the
local header's name and accepted on the directory's fails, its data not staged; so
does a member whose local name ends in a backslash, which the pass takes for a folder,
when the directory makes it a file with data; and the bomb limits count what the pass
stages, so a member staged and then not placed can still stop a run under
`max_extracted_bytes`, or under `max_entries` unless the destination already held its
name, a member the filter skips included.

#### Scenario: ZIP from a pipe, settled at the end of the pass

| Case | Expected |
| --- | --- |
| The directory types a member staged as a file as a symlink to `../../etc/passwd` | Refused when placed, as from a file; nothing of it reaches the destination |
| Two same-name members `M1`, `M2` in file order, the directory makes `M1` current, `OnError.CONTINUE` | `M1` `FAILED` with `CorruptionError`, `M2` `SUPERSEDED`; the path is empty |
| A STORED bit-3 member whose data embeds a descriptor for a prefix of itself | `FAILED` with `CorruptionError`; nothing placed for it; under `OnError.STOP` raised when placement reaches it |
| A directory entry with no local entry, selected | A `FAILED` result is added for it |
| A local entry the directory does not list | Not placed; `ARCHIVE_UNLISTED_DATA` |
| The run stops before the directory is read (`abort_on`, `on_error="stop"`, a limit) | The destination holds nothing the run wrote; the caller's entries are as they were |
| First member `../../etc/passwd`, `abort_on={BLOCKED_MEMBER}` | `FilterRejectionError` at that member, before any later member is decoded |
| `overwrite="replace"` over a caller's file, for a member the selection drops once the directory is read | The caller's file is untouched |
| The staging directory cannot be removed at the end of the run | It stays, named `.archivey-tmp-…`, with a warning |

### Requirement: A listing that ends in damage extracts its prefix, then raises

When an archive's listing ends in terminal damage (`CorruptionError` / `TruncatedError`
after a recovered prefix, per `archive-reading`), `extract_all()` SHALL
write the members listed before the damage, in either access mode and for every format,
and then raise the listing's own error, under either `OnError`. No report is returned, so
the members after the damage, which were never listed, have no result. This is the order
`stream_members()` gives (the prefix, then the error), and what unrar and 7-Zip do.
Ruled by the maintainer (davitf, 2026-10-03); the rationale and the rejected
alternatives are in `dev-docs/formats/rar.md` §6.

The listing limits SHALL still be checked before a member over them is written. A format
whose listing is one index checks them before anything is written. A format whose listing
is a scan of the data (TAR, a sequential format added through `archivey.formats`) checks
each member as the pass registers it, in either access mode, so the members listed before
the one that crosses a limit are written and then `ResourceLimitError` is raised: a
streaming pass cannot do otherwise, and random access ends up the same on disk (DR-5). A
hardlink in the
prefix whose source was not selected SHALL still be completed by the second pass before
the raise; a hardlink only points back, so its source is in the prefix. A member
selection that the prefix satisfies SHALL NOT stop the pass before the damage, and its
entries that match nothing in the prefix SHALL NOT be reported unmatched.

#### Scenario: damaged listing matrix

Pinned by `tests/test_extraction_damaged_listing.py`. A 7z or ZIP listing is one index
read at open, so damage there fails the open.

| Case | Expected |
| --- | --- |
| RAR4 / RAR5 / TAR listing cut or corrupt after N members, random access or streaming, listed first or not | The N members written, then the listing's error; no report |
| Same, `members=` naming one prefix member | That member written, then the listing's error |
| Same, `members=` naming a prefix hardlink whose source is not selected | The link written with the source's bytes, then the listing's error |
| Same, `members=` naming a prefix member and an entry that matches nothing, `MEMBER_SELECTOR_UNMATCHED` set to `RAISE` | The prefix member written, then the listing's error; no `MEMBER_SELECTOR_UNMATCHED` |
| Same, prefix over a listing limit | The members before the one over the limit written, then `ResourceLimitError` |

### Requirement: ExtractionReport is an immutable operation result

The system SHALL define:

```python
@dataclass(frozen=True)
class ExtractionReport:
    results: tuple[ExtractionResult, ...]
    diagnostics: DiagnosticSummary
```

The report SHALL preserve fixed result outcomes and a point-in-time diagnostic
summary with exact operation counts after retention is exhausted. It does not
duplicate the cumulative reader collector or retain beyond the shared budget.
Immutability is structural, not deep: `ExtractionResult.member` is the original
mutable, caller-read-only `ArchiveMember`, whose documented late-bound metadata
and diagnostics may still change; `error` may be an ordinary exception object.

The report iterates, indexes and sizes as `results`. Testing its truth SHALL raise
`TypeError`, as for `VerifyReport` and `MemberListReport`: a sequence's truth is
whether it is empty, so a failed extraction would read as true and an empty archive's
clean one as false. `ok` and `raise_for_failure()` answer whether it succeeded.

#### Scenario: report immutability matrix

| Case | Expected |
| --- | --- |
| Caller keeps a report and reader later does more work | Result tuple/outcomes and diagnostic summary stay unchanged; referenced member may receive documented late-bound updates |

#### Scenario: report refuses a truth test

| Case | Expected |
| --- | --- |
| `bool(report)` / `if report:`, the report empty or not | `TypeError` naming `ok` |

### Requirement: Archive-wide decompression ratio for solid containers

The system SHALL evaluate a static archive-wide ratio during extraction when a
member's `compressed_size` is unknown/zero and the reader exposes a cheap
`compressed_source_size`. The denominator is the archive source byte size: path
`stat`, trusted integer `size`, `try_get_size()` from Archivey streams, or an
O(1)-safe `SEEK_END`/restore probe for real files, `BytesIO`, and `mmap`.
Anything that would decompress or scan payload to answer (for example foreign
decompressor streams) yields `None`. A `size` is taken on a seekable source and
on an Archivey member stream, seekable or not. On a caller's non-seekable stream a
`size` attribute is an unchecked claim, and an inflated one would disable both
archive-wide guards, so it yields `None` and the live ratio applies. A member
stream's `size` is the length its container declares, and that declaration is
unchecked too: the container is untrusted input, and a member shorter than its
declaration is refused (`TruncatedError`) by the container's end-of-member check
only after its payload is decoded. An inflated declaration therefore disables
both archive-wide guards for a nested archive, and `max_extracted_bytes` is the
bound that holds there. For compressed containers this is compressed
size; for uncompressed containers the resulting ratio is about 1:1 and harmless.

The ratio SHALL be `archive_output / compressed_source_size`, where
`archive_output` is the decoded output plus the bytes a hard link writes as a
copy past the filesystem's link-count limit ("Enforce Cumulative
Max-Extracted-Bytes Limit"); a cross-device copy is not part of it. It is
checked in `BombTracker.count()` and, for those copies, in
`BombTracker.count_copy()`, using the same `max_ratio` and cumulative
`ratio_activation_threshold` as other ratio guards. When copies are part of it,
the error message gives the decoded and copied bytes separately. If `compressed_source_size`
is absent, the static archive-wide check is skipped. Per-member and archive-wide
ratios are independent; either may trip first. A tripped archive-wide ratio
SHALL raise `ResourceLimitError`.

#### Scenario: static archive-wide ratio matrix

| Case | Expected |
| --- | --- |
| Small `.tar.gz` file with known source size expands past `max_ratio` after threshold | `ResourceLimitError` during extraction |
| Compressed tar from non-seekable pipe, with or without a `size` attribute | Static archive-wide ratio skipped; live ratio and cumulative byte limit still apply |
| Plain `.tar` from a path or a seekable stream with a cheap size | No meaningful compressed denominator; archive-wide ratio does not trip, except on copies of a hard-link source written past the filesystem's link-count limit |
| Uncompressed container (plain tar, ZIP, CPIO, ar) from a non-seekable stream, with or without a `size` attribute | Static archive-wide ratio skipped; the live ratio counts the bytes taken from the stream, and the cumulative byte limit still applies |
| ZIP member has known `compressed_size` | Per-member ratio applies; archive-wide ratio does not replace it |
| Nested archive opened from an Archivey member/codec stream with cheap size | Cheap source size may serve as archive-wide denominator; it is the container's unchecked declaration, so `max_extracted_bytes` is the bound that holds |

### Requirement: A compressed container's decode is held to the archive-wide ratio

Listing a container inside a compression stream (a `.tar.gz`, or a sequential format
handler's `.cpio.xz`) decodes the whole stream, member data included, before
extraction writes a byte. The system SHALL hold that decoded stream to the
archive-wide ratio of the reader's `decoder_limits` in every use (listing, a
member read, a pass, `extract_all`): once the furthest offset decoded passes
`ratio_activation_threshold`, and its ratio to the archive's size (the static
denominator), or to the compressed bytes read so far past
`live_ratio_activation_threshold` (the live one), passes `max_ratio`, the read or
seek that crosses it SHALL raise `ResourceLimitError`, the same type an extraction's
archive-wide check raises, and SHALL NOT return the bytes it decoded. The rule is the
one that check applies (`archive_ratio_refusal`). A backward seek that decodes again
does not count again. Reads and forward seeks, a seek to the end included, reach the
decoder in steps of at most 1 MiB, so the decode stops within a step of the limit. A
decoder error after a read already returned bytes in the same call is held for the
next read, so the prefix of a cut stream is kept; a seek, even a refused one, drops
it. `max_ratio=None` turns it off. An `extract_all` call's decodes SHALL be held to the
same reader limits: `limits=` holds no ratio field, so no call lifts or tightens it.
The bounded look at what follows a TAR's trailer (at most 4 MiB and one read more) SHALL
NOT count: a tape's padding is zeros, which compress about 1000:1, so counting it
refused intact archives (DR-1, DR-4).

#### Scenario: compressed container decode matrix

| Case | Expected |
| --- | --- |
| 868-byte `.tar.bz2` holding 1 GiB of zeros, from a path | `members()` raises `ResourceLimitError` after about 5 MiB decoded |
| The same archive from a pipe | Refused once 256 MiB are decoded (the live floor) |
| The same archive with `DecoderLimits(max_ratio=None)` | Lists, as before |
| A `.tar.gz` under the ratio | Lists, reads and extracts unchanged |
| A `.tar.gz` of 4 MiB of zeros, `DecoderLimits(max_ratio=10)` in the reader's config, `extract_all()` | `ResourceLimitError`, from a seekable source and in streaming mode |
| The same with `DecoderLimits(max_ratio=None)` | Extracts, from a seekable source and in streaming mode |

### Requirement: Enforce Maximum Entry Count

The system SHALL count members actually written to disk during one extraction call
and raise `ResourceLimitError` once the count exceeds `max_entries`. The default is
`262_144`; callers override through `ExtractionLimits`, and `None` disables the
guard. The counter protects against inode/per-directory/syscall bombs made of many
tiny entries and is independent of byte and ratio limits.

Only members that will create disk entries SHALL count: selector exclusions, user
filter skips, and members dropped before writing, those that `SKIP` or `ERROR` keeps out
because the destination exists included, do not increment the counter. The
exception is a ZIP read from a pipe, whose pass stages a file for each member the
selection may take before the filter runs ("A ZIP extracted from a non-seekable source
is settled at the end of the pass"): each staged file counts while it is on disk, and
stops counting if its member is not placed. One whose name the destination already
holds under `SKIP` or `ERROR` counts only if it is placed, up to `max_entries` of them.
Every written FILE, DIR, SYMLINK, and HARDLINK counts. This is a global resource
guard and halts even under `OnError.CONTINUE`. The same limit separately bounds the
symlink rechecks of "Symlink Escape Re-Validated at Extraction Time".

#### Scenario: entry-count matrix

| Case | Expected |
| --- | --- |
| More than `max_entries` members are written | `ResourceLimitError` once the count crosses the limit; extraction halts under any `OnError` |
| `ExtractionLimits(max_entries=100)` | Error after the 100th written member when the 101st would be written |
| Selector chooses one member from many | Extraction can complete with `max_entries=1` because only selected written entries count; every member the pass walks still counts against `ListingLimits` (`archive-reading`), in both access modes |
| Many tiny files stay below byte/ratio limits but exceed entry count | Entry-count guard still raises |

### Requirement: Symlink extraction is target-independent and fails safe on unsupported filesystems

The system SHALL create SYMLINK members as symbolic references via
`os.symlink()` without requiring the target to exist, to be selected, or to be
inside the archive. A symlink may dangle and no target data is copied; the
universal resolved-target escape check remains the only safety constraint on the
link target.

If the platform or destination filesystem cannot create symlinks and
`os.symlink()` raises `OSError` or `NotImplementedError`, the member SHALL be a
per-member failure governed by `OnError`. Archivey does not silently copy target
data as Python `tarfile` may do on symlink-unsupported platforms.

#### Scenario: symlink extraction matrix

| Case | Expected |
| --- | --- |
| SYMLINK target member is excluded by selector/filter and resolved target stays in `dest` | Symlink is created and may dangle; target data is not copied |
| SYMLINK target appears later or outside the archive but stays in `dest` | Symlink is created as stored; no target materialization |
| `os.symlink` unsupported raises `OSError`/`NotImplementedError` | `STOP` raises; `CONTINUE` records `FAILED`; no copy fallback |
| On Windows, a SYMLINK whose target is a directory when the link is created, or that the archive's listing shows is a directory (a directory member, or a name other members are inside) | Created as a directory link (`target_is_directory=True`) |
| On Windows, a SYMLINK whose target is not known when the link is created (a later member with no listing up front, as in a TAR or a streaming pass) | Created as a file link; at the end of the run, a link still in place whose target is then a directory is remade as a directory link, and a directory link whose target is not a directory is remade as a file link |
| On POSIX | One kind of link; no flag and no end-of-run pass |

### Requirement: Live archive-wide decompression ratio for unknown-size streams

The system SHALL evaluate a live archive-wide ratio during extraction when no
per-member `compressed_size` and no cheap static `compressed_source_size` is
available, but the reader can expose `compressed_bytes_consumed`.
This covers archives from non-seekable pipes, a pipe that carries a
`size` attribute included, and seekable opaque compressed streams whose size is not
cheaply knowable. A backend that decompresses a stream source wraps it in
the counting reader exactly when the static denominator is absent; an archive read
straight from a pipe with no such counter (an uncompressed container: a plain TAR, a
ZIP, a sequential format such as CPIO or ar) counts the bytes its source has taken
from the pipe instead. A 7z cannot be read from a pipe, so it has no such case.

The ratio SHALL be `archive_output / compressed_bytes_consumed`, with
`archive_output` as in the static archive-wide requirement (decoded output plus
link-count-limit copies), checked after it crosses both `ratio_activation_threshold`
and `live_ratio_activation_threshold` (default 256 MiB), using the same `max_ratio`.
The second, larger floor exists because the live denominator is only what has been
read so far: an honest archive whose data starts with a long blank run (a disk image,
a preallocated file) reads far above `max_ratio` until the data after that run
arrives, while the same archive from a file passes the static check. A blank start
shorter than the live floor therefore gives the same outcome from a pipe as from a
file; a longer one can still be refused from a pipe, and a bomb from a pipe can write
up to the live floor before this guard stops it. Once a pipe has been read to
its end, `compressed_bytes_consumed` is the whole compressed size and the live ratio
equals the static one; on a seekable source, codec-layer re-reads can only make the
live denominator larger. `max_extracted_bytes` stays the absolute bound. It is a
cumulative global guard: if it trips, extraction halts even
under `OnError.CONTINUE` with `ResourceLimitError`. The live path complements
static checks and is not used when member compressed sizes or a cheap outer
source size provide a denominator; whichever available guard trips first wins.
Codec-layer seeks may re-read counted bytes, inflating the denominator and
weakening the guard, but never causing a false positive.

#### Scenario: live archive-wide ratio matrix

| Case | Expected |
| --- | --- |
| Highly compressible `.tar.gz` from non-seekable pipe has no static denominator | Live ratio raises `ResourceLimitError` after both floors, before absolute byte cap |
| `.tar.gz` from a pipe whose member is 64 MiB of zeros then 8 MiB of data, default limits | Extracts, as it does from a file; the blank start is under `live_ratio_activation_threshold` |
| Same shape with a blank start longer than `live_ratio_activation_threshold` | Live ratio may raise `ResourceLimitError` from a pipe though the file passes; the documented trade-off |
| Live ratio exceeded under `OnError.CONTINUE` | `ResourceLimitError` propagates and extraction halts |
| Uncompressed container (plain `.tar`, ZIP, CPIO, ar) from a pipe | The bytes the source has taken from the pipe are the live denominator, so a sparse member or many small compressed ZIP members past `max_ratio` raise `ResourceLimitError` after both floors |
| `.tar.gz` has cheap `compressed_source_size` | Static archive-wide ratio is used; live path is not engaged/double-counted |
| Seekable opaque compressed stream has no cheap size/`size`/`try_get_size()`/O(1) end seek | Source is counted live; archive is not left with only the byte cap |

### Requirement: Cross-platform name safety is deterministic across policy levels

Extraction SHALL handle destination-name hazards deterministically on every platform,
keyed off `ExtractionPolicy`, so the same archive yields the same logical outcome
(collision events, rejections, normalized spellings) regardless of the runner OS. These
rules compose with — and never bypass — the non-bypassable path-safety constraints.

**Collision determinism (O2).** Under `STRICT` and `STANDARD`, the coordinator SHALL track
a key per written destination that ignores case and Unicode normalization
(`NFC(casefold(NFD(path)))`), with a trailing dot or space dropped
from each segment that has other characters (Win32 trims it, so `foo.` and `foo` are one
file there), and treat a second member resolving to the same key as an existing
destination on **all** platforms. The key is taken on where
the entry physically lands (its parent resolved), so a member written through a
directory symlink of the caller's (`s/f` with `s -> d`) collides with `d/f`. A member
whose destination holds an entry that no member of this run claimed by key, but that is
the same file (`st_dev`, `st_ino`) as a file this run claimed, collides with that member
as a case variant does: on Windows this is an 8.3 short name (`LONGFI~1.TXT` after
`longfilename.txt`) on a volume that makes them. This does not apply under `TRUSTED`,
and not on a filesystem that reports inode 0. The key and the location are fixed when
the earlier member is written, and a collision SHALL be resolved at that location, so a
member that later replaces `s` with a link of its own does not move it. Such a collision
SHALL apply `OverwritePolicy` deliberately and record the outcome on both members'
`ExtractionResult`. DIRECTORY members are not claimed in the map, as a directory merges
into one already there. The coordinator looks a DIRECTORY member up in the map when its
destination holds a non-directory entry. If a member of this run claimed that entry, the
DIRECTORY member collides with it under every `OverwritePolicy`, as a file member
would: `collided_with`, `AbortOn.NAME_COLLISION` and the `REPLACE` revision of the
earlier member to `OVERWRITTEN` all apply. The same holds the other way: a non-directory
member whose destination is a directory this run wrote, or created as the parent of an
earlier member (`x/f` and then `x`), collides with that directory under every
`OverwritePolicy`. `collided_with` names the directory (the directory member's `path`
when one wrote it), `AbortOn.NAME_COLLISION` fires, and the policy then meets the
directory where it is: `ERROR` fails the member, `SKIP` records `NOT_OVERWRITTEN`,
`REPLACE` removes it only when it is empty, and `RENAME` writes the member under a
derived name. A directory that was there before the run is not a collision event, even
when a DIRECTORY member of this run merged into it. On a
case-sensitive filesystem a file `Foo` and a
directory `foo/` do not share an entry, so they do not collide. `REPLACE`
SHALL NOT silently merge distinct members on case-insensitive filesystems: the earlier
member's result SHALL be revised to `ExtractionStatus.OVERWRITTEN` so the merge is
observable in `results`. Under `TRUSTED` the coordinator SHALL key on the exact `Path`
and defer to the local OS (today's behavior), so genuinely distinct files on a
case-sensitive filesystem both extract. `a\x` and `a/x` are distinct there on POSIX. A
member whose entry a later one replaces under `REPLACE` is still revised to
`OVERWRITTEN`, as a directory is, with no collision event: at the same path (`/a`,
re-rooted, then `a`), or under another name the filesystem gives that entry (a case
variant, an 8.3 short name).

**One spelling for each entry.** Under every policy, when the filesystem makes two
spellings of a name one entry (case, Unicode normalization, or both, by the rule of the
directory it is in), the coordinator SHALL use, for each component of a member's path,
the spelling by which this run first named that entry, for as long as the entry exists.
Every member written there is reported in that spelling: `Docs/a`, then `docs/b`, land
at `Docs/a` and `Docs/b`. It SHALL ask the filesystem, not infer the rule from the
platform, and two names the filesystem keeps apart SHALL keep their own spellings. An
entry that was there before the run keeps the spelling it has on disk, which a result
can spell differently. A member that lands under an earlier spelling is not a rename, so
its `requested_path` equals its `path`. A name `RENAME` derives is made from the
member's own spelling (`README`, then `readme`: `readme (1)`). Finding the spelling
SHALL cost a fixed number of lookups for each new name, however many names of one
directory fold alike.

`OverwritePolicy` SHALL add a `RENAME` member that extracts a colliding entry under a
deterministic derived name, using the same collision key, for archives with intentional
duplicates. The derived name SHALL insert ` (N)` (`N` = 1, 2, …) **before the final suffix**
(`Path.stem` + `Path.suffix` semantics): `photo.jpg` → `photo (1).jpg`; a name with no
suffix → `photo (1)`; a leading-dot dotfile (`.bashrc`) → `.bashrc (1)` (the leading dot is
not treated as a suffix); a multi-suffix name (`archive.tar.gz`) → `archive.tar (1).gz`
(single final suffix); a directory appends to the whole segment. `N` SHALL increment to the
first name free **both on disk and in the collision map**, in member-processing order.

**Portable-name enforcement (O3/O4).** Windows-reserved device names (`CON`, `PRN`, `AUX`,
`NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`, `COM¹`–`COM³`, `LPT¹`–`LPT³`, `CONIN$`, `CONOUT$`;
case-insensitive, with or without extension) and `:` within a segment are **unsafe**
(device capture / NTFS alternate data stream) and SHALL be rejected under `STRICT` and
`STANDARD` on **every** platform, in each segment of the member name and in each segment
of a SYMLINK's `link_target` (on Windows a link to `file:stream` names an alternate data
stream, and one to `NUL` the device). `TRUSTED` checks neither. A trailing dot or space
is a legitimate macOS/Linux name that Win32 merely trims; rejecting it would halt a
legitimate archive, so under `STRICT` each path segment's trailing dot/space SHALL be
**stripped** to its portable spelling (`stuff_etc.` → `stuff_etc`) deterministically on
every platform,
collision-tracked as above, and recorded as `ExtractionResult.presented_name`; a
segment that is entirely dots/spaces (e.g. `...`) has no portable spelling and SHALL be
rejected under `STRICT` and `STANDARD` (Win32 would merge `a/.../b` into `a/b`). Under
`STRICT` a symlink's target SHALL lose each segment's trailing dot/space too, so a link
to a stripped name reaches it on every platform (`l -> notes.` reaches `notes`); a
target segment of only dots/spaces keeps its spelling.
`STANDARD` and `TRUSTED` SHALL otherwise keep the trailing dot/space faithful (written
if the OS allows). On Windows, where Win32 trims it when the file is written, the run
SHALL record, check and report the trimmed name the disk holds (`notes.` lands and is
reported as `notes`; Windows report #2121, finding 4), and SHALL trim a symlink's target
the same way, since the kernel follows a link without trimming it. The OS trims the
name, not the name policy, so it records no `NameRewrite` and `AbortOn.NAME_SANITIZED`
does not stop on it.

**Names other readers take differently (STRICT).** Under `STRICT`, a member name holding
a `\`, a control character 0x01–0x1F, a byte that is not UTF-8 (a surrogateescape char
U+DC80–U+DCFF) or a lone surrogate SHALL be refused with `FilterRejectionError`
(`BLOCKED`), in every format and on every platform. Each names a different file on
another OS or in another reader: `\` is a separator on Windows and a character on POSIX,
a newline splits a listing line, and undecodable bytes have no spelling every OS shares.
The message names the character and says `STANDARD` writes a portable spelling. A link
target is not refused for these; it is rewritten as below. This reverses, for `STRICT`
only, ADR 0013's choice to rewrite these names (maintainer ruling 2026-10-31, from the
tar-minefield corpus, which rejects them).

**Separators.** Under `STANDARD`, a `\` that a member name keeps as a
literal character (TAR) SHALL be written as `/` on every platform, as Windows writes it, and
recorded as `ExtractionResult.presented_name`. Under `STRICT` and `STANDARD`, a link target
with a `\` gets the same rewrite, so a
symlink to another member names the path that member was written at, and a target such as
`..\x` is checked as the `../x` it becomes. A hard link still resolves to the member the
reader matched to its stored target; the rewrite does not change which member that is. The
path-safety checks SHALL run again on a member the policy rewrote, so a rewrite that changes
the directories a path passes through cannot bypass them. `TRUSTED` writes the `\` as the
local OS does. On Windows, under every policy, a symlink's target SHALL be created with
each `/` written as `\`, so a relative target such as `sub/file` resolves there as it does
on POSIX; errors still name the target as stored.

**Read-only files.** A member whose stored mode has no write permission leaves a file
Windows will not replace or delete, or a directory it will not remove. On Windows, when a
later member of the run replaces or an anti-item removes a regular file or an empty
directory this run wrote read-only, extraction SHALL clear the read-only attribute first,
so `REPLACE` gives the result it gives on POSIX. The attribute is put back on a file's other
hard links. A read-only entry that was in the destination before the run is not changed.

**Portable-name representability (O7).** Under `STRICT` and `STANDARD`, a name carrying
bytes that cannot be represented portably on the destination filesystem SHALL be normalized
to a deterministic, reversible portable spelling — each non-UTF-8 byte (a surrogateescape
char U+DC80–U+DCFF mapping to raw byte 0x80–0xFF) percent-escaped as `%XX` (uppercase hex),
and a literal `%` escaped as `%25` — applied on **every** platform, collision-tracked as
above, and recorded as `ExtractionResult.presented_name`. The characters Win32 refuses in a
name, `<`, `>`, `"`, `|`, `?`, `*` and the controls 0x01–0x1F, SHALL be escaped the same
way, as `%XX` of their code point (`a?b` → `a%3Fb`), so a name POSIX could store gives the
tree Windows gives. Under `STRICT` only `<>"|?*` reach this rule; a `\`, a control
character 0x01–0x1F, a non-UTF-8 byte and a lone surrogate are refused instead ("Names
other readers take differently"). Everything else in this paragraph, the `%25` escape,
`presented_name` and the NFC/NFD exclusion, applies under both. A `%` is escaped only in a name the scheme rewrites. The scheme SHALL
touch nothing else; valid-but-non-portable Unicode (NFC/NFD forms) SHALL NOT be rewritten
(its cross-platform folding is the O2 collision concern). `TRUSTED` SHALL attempt the
faithful bytes and let the OS decide. The reversibility SHALL be a documented property; a
public un-escape API is out of scope. Either way the outcome SHALL be deterministic and
typed (never a bare `OSError`). A lone surrogate outside U+DC80–U+DCFF is escaped as
its three UTF-8 bytes (`hi\ud800` → `hi%ED%A0%80`); "Lone surrogates in a member name"
has the detail and the `TRUSTED` spelling.

`ExtractionResult.requested_path` carries the destination the coordinator intended before
overwrite/rename resolution. A rename SHALL be observable as `requested_path != path and
status == EXTRACTED`; a collision resolved by `SKIP`/`ERROR` SHALL set `requested_path`
with `path=None`. `presented_name` SHALL NOT be expressed through `requested_path`: the
two signals are independent, and a member MAY carry both (a portable rewrite whose
rewritten name then collides and is renamed).

#### Scenario: cross-platform name matrix

| Case | `STRICT` / `STANDARD` | `TRUSTED` |
| --- | --- | --- |
| `README` and `readme` in one archive | Second is a collision event on all platforms; `OverwritePolicy` applied; `requested_path` recorded | Local OS behavior (both extract on a case-sensitive FS; elsewhere the second meets a file already there, and under `REPLACE` the first is revised to `OVERWRITTEN`) |
| `Docs/a`, then `docs/b` | Written as named on a case-sensitive FS; `Docs/a` and `Docs/b` on a case-insensitive one | Same |
| `longfilename.txt`, then `LONGFI~1.TXT`, on a Windows volume with 8.3 names | Second is a collision event with the first (same file identity); under `REPLACE` the first is revised to `OVERWRITTEN` | Local OS behavior (the second meets a file already there; under `REPLACE` the first is revised to `OVERWRITTEN`) |
| NFC `café` and NFD `café` | Treated as a collision on all platforms | Local OS behavior |
| Member named `NUL` / `COM1` / `COM¹` / `CONIN$` | Rejected on all platforms (typed error) | Written if the OS allows |
| Trailing dot/space (`foo.`, `foo `) | `STRICT` strips to portable spelling (`foo`), `presented_name="foo."`, `rewrites == {PORTABLE_NAME}`; `STANDARD` keeps faithful; either way `foo.` beside `foo` is a collision event on all platforms | Written if the OS allows |
| Segment of only dots/spaces (`.../x`) | Rejected on all platforms (no portable spelling) | Written if the OS allows |
| Name containing `:` (`file:hidden`) | Rejected on all platforms | Local OS behavior (NTFS ADS) |
| TAR name `a\b` | `STRICT`: `FilterRejectionError`, `BLOCKED`; `STANDARD`: written as directory `a` and file `b`, `presented_name="a\b"` | Local OS behavior (a file `a\b` on POSIX) |
| SYMLINK whose `link_target` has a segment with `:` (`file:stream`) or a reserved name (`sub/NUL`) | Rejected on all platforms | Local OS behavior |
| Surrogateescape `caf\udce9.txt` | `STRICT`: `FilterRejectionError`, `BLOCKED`; `STANDARD`: sanitized to `caf%E9.txt`, `presented_name` keeps the pre-rewrite spelling, collision-tracked | Faithful bytes attempted; OS decides |
| `what?.txt`, `a*b` | Written as `what%3F.txt`, `a%2Ab`; `presented_name` keeps the stored name | Written if the OS allows (refused on Windows) |
| A name with a control byte (`line\nbreak`) | `STRICT`: `FilterRejectionError`, `BLOCKED`; `STANDARD`: `%XX` per control (`line%0Abreak`), `presented_name` keeps the stored name | Written if the OS allows (refused on Windows) |
| Symlink `l -> sub/file` (on Windows) | Created with target `sub\file`; resolves as on POSIX | Same |
| A member stored `0o444`, then a later member of the same name under `REPLACE` | Replaced on every OS | Same |
| `REPLACE` with a casefold collision | Not a silent merge; earlier member revised to `OVERWRITTEN` | The same where the filesystem makes both names one file, with no collision event; otherwise both extract |
| `RENAME` with a collision (case/NFC or exact) | Second entry written as `name (1)` before the suffix; `requested_path` = intended name | Same |
| Filter rename, then a portable rewrite | `member.name`, `presented_name`, and `path.name` are all three spellings | Faithful bytes attempted |

### Requirement: Abort-on-event opt-in for extraction

`extract_all()` SHALL accept `abort_on: Collection[AbortOn] = ()`,
halting the whole extraction the first time a named event occurs. `abort_on=` is
deprecated in 0.6.0 and removed in 0.7.0 ("One problem setting"); `on_problem="stop"`
covers `BLOCKED_MEMBER`, and the two name events have no `on_problem` value.

```python
class AbortOn(StrEnum):
    BLOCKED_MEMBER = "blocked_member"
    NAME_COLLISION = "name_collision"
    NAME_SANITIZED = "name_sanitized"
```

| Member | Fires when | Raises |
| --- | --- | --- |
| `BLOCKED_MEMBER` | a member is blocked by a universal path-safety check or a policy filter | the underlying `FilterRejectionError` |
| `NAME_COLLISION` | a second member resolves to an already-written collision key (non-`TRUSTED`) | `NameCollisionError` |
| `NAME_SANITIZED` | a name is rewritten to its portable spelling, or an absolute name is re-rooted | `NameRewrittenError` |

`NAME_SANITIZED` is deliberately unlike the other two: it fires on a **successful**
safety rewrite rather than on a refusal or an ambiguity. It SHALL be documented as a
narrow escape hatch for callers who refuse any on-disk name differing from the archive's — mirroring tools, forensic extracts, byte-fidelity
checks — and SHALL NOT be presented as part of ordinary strict extraction or implied
by any preset or policy level. A caller wanting to *audit* rewrites reads
`presented_name`; only a caller who wants them to be **fatal** sets this.

`NAME_COLLISION` SHALL fire on **every** non-`TRUSTED` collision event, whatever
`OverwritePolicy` resolution follows — replaced, skipped, errored or renamed. The
trigger is the collision itself, not its outcome. `TRUSTED` keys on the exact path and
produces no collision event, so it never aborts.

`NameCollisionError` and `NameRewrittenError` SHALL subclass `ExtractionError`.
`BLOCKED_MEMBER` SHALL propagate the original rejection unchanged, matching
`OnError.STOP`'s propagate-the-original behaviour.

Abort SHALL be immediate: partial output for the triggering member is removed, no
later member is processed, and no `ExtractionReport` is returned. `abort_on` SHALL be
independent of `OnError` and of `DiagnosticPolicy` — a blocked member aborts under
either `OnError` value when `BLOCKED_MEMBER` is set, and never aborts when it is not.

Output written for **earlier** members SHALL remain on disk, matching `OnError.STOP`:
abort stops the run, it does not roll it back. For a collision abort this means the
first member's bytes are typically still present at the contested path, since that
member completed normally before the collision was detected. A ZIP read from a pipe
places its members only once the central directory has been read ("A ZIP extracted
from a non-seekable source is settled at the end of the pass"): an abort during its
pass leaves nothing in the destination, and an abort during placement keeps the members
placed before it, in listing order, as above.

Because no report is returned, an abort SHALL have no observable result-side effect:
in particular the earlier member is not revised to `OVERWRITTEN` anywhere the caller
can see. `OVERWRITTEN` is a property of a completed report, and `abort_on` and
`OVERWRITTEN` are therefore mutually exclusive for the same collision.

`AbortOn` SHALL NOT carry a member for extraction *failures*: `OnError.STOP` already
expresses "raise on the first failure".

#### Scenario: abort-on matrix

| Case | Expected |
| --- | --- |
| Absolute-path member, `abort_on={BLOCKED_MEMBER}`, `OnError.CONTINUE` | `FilterRejectionError` raised at that member; no report; later members untouched |
| Same archive, `abort_on=()` | `BLOCKED` result; extraction completes; `FilterRejectionError` carrying the report (`on_blocked="skip"`: report returned) |
| `REPLACE` collision, `abort_on={NAME_COLLISION}` | `NameCollisionError` at the second member; no report; first member's bytes remain on disk |
| `SKIP` collision, `abort_on={NAME_COLLISION}` | Aborts — the trigger is the collision, not the resolution |
| `RENAME` collision, `abort_on={NAME_COLLISION}` | Aborts, even though the rename loses nothing; parity with the escalation this replaces |
| `ERROR` collision, `abort_on={NAME_COLLISION}` | Aborts with `NameCollisionError`, not the overwrite error |
| Any aborted collision | No result is observable; the earlier member is never seen as `OVERWRITTEN` |
| Trailing-dot name under `STRICT`, `abort_on={NAME_SANITIZED}` | `NameRewrittenError` at that member; no report |
| Collision under `TRUSTED`, `abort_on={NAME_COLLISION}` | No collision event, so no abort |
| `abort_on={BLOCKED_MEMBER}` with `OnError.STOP` and a corrupt member | Failure still raises via `OnError`; abort applies only to blocks |
| ZIP from a pipe, `abort_on={NAME_COLLISION}`, two members colliding | `NameCollisionError` when the second is placed; the first stays placed |

### Requirement: A refused member raises once the rest are extracted

`extract_all()` SHALL take `on_blocked: OnBlocked = OnBlocked.RAISE`:

```python
class OnBlocked(StrEnum):
    RAISE = "raise"
    SKIP = "skip"
```

A refused member never stops the pass (`OnError` above). Once the pass ends and the
report is built, under `RAISE`, if any result is `BLOCKED`, the call SHALL raise a
`FilterRejectionError` whose `report` attribute is that report, whose `member_name` is
the first `BLOCKED` member's, whose message counts the other refused members, and
whose `__cause__` is the first refusal's own error. Under `SKIP` it SHALL return the
report. `FilterRejectionError.report` SHALL be `None` on every other
`FilterRejectionError`: the one a `BLOCKED` result holds, and the one
`AbortOn.BLOCKED_MEMBER` raises. A dry run SHALL follow the same rule. The raised error
SHALL survive pickle, copy and deepcopy with its report.

`ExtractionReport.ok` SHALL be `True` when no result is `BLOCKED` or `FAILED`, and
`raise_for_failure()` SHALL raise the first such result's error, in report order, and
do nothing when `ok`. Diagnostics SHALL NOT count toward `ok`.

The CLI passes `OnBlocked.SKIP`: it reports refused members itself.

#### Scenario: on_blocked matrix

| Case | Expected |
| --- | --- |
| `good1`, `../escape`, `good2`, defaults | both good members written; `FilterRejectionError` naming `../escape`, `report` holding all three results |
| Same archive, `on_blocked="skip"` | report returned; `ok` is `False`; `raise_for_failure()` raises the `BLOCKED` result's error |
| Same archive, `abort_on={BLOCKED_MEMBER}` | `FilterRejectionError` at `../escape`, `report` is `None`; `good2` not written |
| Same archive, `dry_run=True` | `FilterRejectionError` with the report; nothing kept |
| No refused member | report returned under either value |

### Requirement: Dry-run extraction

`extract_all()` SHALL accept `dry_run: bool = False`, refusing a value that is not a
`bool` as the other boolean flags do (`error-handling`).

With `dry_run=True`, the extraction SHALL run the same pass as a real extraction into
a private scratch directory, and SHALL NOT create or change anything under `dest`.
Directories, symlinks and hardlinks SHALL be created in the scratch directory, so every
check that consults the filesystem behaves as in a real extraction. Every FILE body
SHALL be read, decompressed, verified and counted against the extraction limits; its
bytes SHALL be discarded and the file created empty. What `dest` already holds SHALL
be copied into the scratch directory before the pass looks at it: the entry at each
component of a member's path, link target or hardlink source, the names a RENAME would
try in its place, and one entry of a directory the path names. A file SHALL be copied
as an empty file with its mode, a directory with its mode and a symlink with its
target, so the overwrite policy and an entry in the way meet them as in `dest`. The
dry run SHALL NOT copy every entry of a directory it enters: it reads the directory's
listing once and copies the entries the pass names.

The returned report SHALL equal the report of a real extraction with the same
arguments into the same `dest`, with every path in it (`path`, `requested_path`,
`collided_with`) under `dest`. An absolute link target that names a path under `dest`
SHALL be checked as naming the same path under the scratch directory. Two cases are
exempt, because the scratch directory cannot reproduce them: a link target that leaves
`dest` and comes back into it through a symlink outside `dest`, or by climbing above
the directory that holds `dest`, MAY be refused where a real extraction accepts it; and
bytes a real extraction counts for copying a hardlink across a filesystem boundary
inside `dest` are not counted. And a directory of `dest` gains its owner's read,
write and search bits in the scratch directory, so a refusal that comes from its
permissions MAY appear only in a real extraction; a link that `dest`'s filesystem will
not create (exFAT, a network share that refuses symlinks) MAY fail only in a real
extraction, as nothing is created there to find out; a symlink of `dest` that the OS
will not create in the scratch directory is copied as an empty file (a junction whose
target is a path on a drive is copied as a junction, which needs no privilege; any other
junction is copied as a symlink, with the same exemption); an entry that cannot be
copied (the scratch filesystem is full, or the name is too long there) is left out; and
a path whose links expand past `PATH_MAX` cannot be resolved and is refused, so where
the scratch directory's path and `dest`'s differ in length, a member whose resolution
passes that limit in only one of them MAY be refused in only one of the two runs. The
scratch directory is on the temp directory's filesystem, so where that filesystem folds
case and `dest`'s does not, or the other way round, a name in another case MAY meet a
different entry in the two runs: under `TRUSTED` another member's name, and under every
policy a symlink the run created, whose refusal then holds in only one of them. A
`dest` that exists and is not a directory SHALL be refused as a real extraction
refuses it. A `dest` that does not exist SHALL be refused with the error a real
extraction gets creating it when the nearest part of its path that exists cannot be
resolved, is not a directory, or cannot be written to. Whether it can be written to is a
prediction made with `access(2)`, which checks the real user and group ids rather than
the effective ones, and on Windows it is not made; so a refusal that comes from a
process whose real and effective ids differ, from a change after the check, or on
Windows, MAY appear only in a real extraction. File names in errors raised, recorded or
logged SHALL be the ones a real extraction's errors give, spelled from `dest` as given,
as `os.path.abspath` spells it, or resolved (a symlink loop already in `dest`), and
never the scratch directory's, except in the warning that the scratch directory itself
could not be removed. The scratch directory SHALL be removed before the call returns or
raises, including when the archive stored modes that make its directories unwritable or
its files read-only.

#### Scenario: dry-run matrix

| Case | Expected |
| --- | --- |
| Any archive, any policy, overwrite and access mode | Report equals that of a real extraction into the same `dest`, empty or not |
| A member whose data fails its digest | `FAILED`, as in a real extraction |
| Output over `max_extracted_bytes` | `ResourceLimitError`, as in a real extraction |
| `dest` holds a file of the same name as a member | The overwrite policy's outcome, as in a real extraction (`FAILED` under `ERROR`); the existing file is unchanged |
| `dest` holds a symlink where a member lands, or on a member's path | Replaced, renamed around, written through or refused as in a real extraction; the symlink is unchanged |
| `dest` is a regular file | `ExtractionError`; nothing created |
| `dest`'s parent is a regular file | `OSError`, as in a real extraction; nothing created |
| `dest`'s parent is a directory the caller cannot write to, or a symlink loop | The `OSError` a real extraction raises; nothing created |
| `dest` is relative, or reached through a symlink, or spelled with `..`, and a member fails with an `OSError` | Its file names match a real extraction's, spelled as those are |
| A symlink whose absolute target names a file under `dest` | `EXTRACTED`, as in a real extraction |
| A symlink at the top of `dest` whose target is `../<dest name>/<file>` | `EXTRACTED`, as in a real extraction |
| `dest` does not exist | Not created |
| Archive stores a directory with mode `0o555` or `0o000` under `TRUSTED` | Scratch directory still removed |
| `abort_on` fires | The error names paths under `dest`; scratch directory removed |

### Requirement: Extraction restores member times where the system allows it

When extraction sets a file's or a folder's modification time from
`ArchiveMember.modified` (for a file once it is written, for a folder in the deferred
pass of "Policy-Specific Metadata Transforms"), it SHALL also set its birth time from
`ArchiveMember.created` on systems that let a program set one: Windows (`SetFileTime`)
and macOS (`setattrlist`). The birth time SHALL be set after the modification time,
because macOS moves a birth time later than a new modification time back to it. A file's
birth time SHALL be set on the temporary file before the rename that lands it, which
keeps it (measured on Windows, where tunnelling does not apply to a rename).
`ArchiveMember.ctime` SHALL NOT be used for either.
Both SHALL be best effort, under every extraction policy: a member with no stored time
keeps the time it was written, and a time the system refuses or cannot represent SHALL
NOT fail the member.

#### Scenario: member time matrix

| Case | Expected |
| --- | --- |
| A file and a folder with `created` and `modified`, on Windows or macOS | Both times on disk |
| The same on Linux | The modification time; the birth time is when it was written |
| A member with `created = None` | No birth time call |
| On Windows, a file with `created` extracted over an existing file | The member's birth time, not the replaced file's |
| The system refuses the birth time | The member is extracted; no error |

### Requirement: A nest's decoded bytes are held to one total

`DecoderLimits.max_nest_decoded_bytes: int | None` SHALL cap the bytes every reader of
a nest (archive-reading, "A reader opened inside another joins its nest")
decodes, summed across its levels and its threads; `None` disables it.

- **Bytes.** Every byte a member stream delivers (a read, `stream_members()`, an
  extraction's writes) SHALL count, and so SHALL the gap a forward seek skips past the
  furthest offset reached, and the byte a compressed single file's open-time check
  decodes. The part of a gap past the stream's end is not decoded and SHALL NOT count.
  On a stream whose size is known, a seek SHALL be refused before the decoder moves when
  the gap does not fit. On one whose size is not known yet (a compressed member not read
  to its end), the seek SHALL read through the gap in steps, counted and held to the cap
  as a read is, before the decoder itself seeks, and stop at the stream's end; a seek to
  the end SHALL do the same. Damage a seek to a position meets on the way is raised by
  the next read, as with no cap. A read that would cross the cap SHALL ask its decoder
  for at most one byte past what is left, then raise the always-stop
  `ResourceLimitError`, so an extraction stops at that member. A buffer's read-ahead
  over a source that cannot seek SHALL be capped the same way. In a nest of one level,
  the crossing read SHALL decode at most one byte past the cap. In a deeper nest, the
  bytes an outer level decodes to fill an inner read count too, after the inner read has
  sized itself. So under a cap a read SHALL be served in steps of at most 64 KiB, each
  sized against what is left, and on one thread reads SHALL pass the cap by at most one
  step, at any depth. Stepping SHALL NOT change what the caller sees: a read returns its
  full count, from a source that cannot seek too, and a decoder that fails after some
  bytes gives those bytes short and fails on the next read, as without a cap. A step
  that decodes in one go (a forward seek's gap, the start of a solid RAR, a 7z header
  stored compressed) MAY pass the cap by what the outer levels decode for it, so the
  count SHALL stay at or under about twice the cap. That cap is the one the outer
  readers size their reads against: a child that sets a stricter cap SHALL stop its own
  reads at it, and the bytes its outer readers decode for it MAY reach their own cap.
  Readers on several threads MAY each overshoot by one step. Once spent, the nest SHALL
  refuse every later read before it decodes.
- **Skipped bytes.** Bytes a decoder produces to get past a member nobody reads SHALL
  count where they are decoded, in every format (a compressed TAR's listing included): a
  compressed TAR's, cpio's or RPM payload's skipped members and headers, a CAB folder's
  output before the member read, the part of a streaming ZIP member the pass decodes,
  the solid prefix `unrar` or `unar` decodes and does not emit, and a 7z header stored
  compressed. A member that is read SHALL count once. A step that decodes all at once (a
  RAR prefix, a 7z header) SHALL be counted before it runs, and refused, counting
  nothing, when it does not fit. A sparse TAR member's holes SHALL count as they are
  read. Other metadata a format decodes into memory (SquashFS metadata blocks, XAR's
  table of contents) is held by the listing limits, not by this total.
- A byte decoded again (a member read twice, a backward seek in compressed data, the
  same archive opened twice in one nest) SHALL count again.
- A reader whose cap, the stricter of its own and the outermost reader's, is `None`
  SHALL count nothing, so its reads pay for no counting: a child that sets a cap the
  outermost reader does not set counts only the bytes of the readers that set one.
- The counter SHALL NOT refill while the nest lives, so on a reader kept open for long
  (an `ArchiveyFileSystem`, a reader shared by a server) the cap bounds every read it
  ever serves; the field's documentation SHALL say so.

#### Scenario: decoded-bytes matrix

- **WHEN** a nest decodes as each row says
- **THEN** the total is counted and held as the row's Expected column says

| Case | Expected |
| --- | --- |
| `max_nest_decoded_bytes=350_000`, ZIP of five 100 000-byte members, two read by the outer reader and two by the same ZIP opened a second time with `parent=outer` | The fourth read raises `ResourceLimitError` naming `max_nest_decoded_bytes=350000`; 350 001 bytes counted |
| `max_nest_decoded_bytes=10**12`, `.tar.gz` of three 100 000-byte members, `stream_members()` reads only the third | At least 300 000 bytes counted; reading all three counts no more than the decoded tar's size |
| `max_nest_decoded_bytes=2 * 100_000 + 10`, `extract_all` on the ZIP | Raises; two members written whole, no later member opened |
| One config, two separate `open_archive` calls with no `parent=` | Each counts from zero |
| `max_nest_decoded_bytes=300_000`, `seekable_members=True`, a ZIP of two 100 000-byte members, stored, deflated or bzip2: the first is sought to 250 000, to 1 000 000 or to 500 000 past its end, then read | The seek succeeds and the read returns `b""`; the second member then reads whole |
| `max_nest_decoded_bytes=500_000`, a deflated ZIP holding a stored ZIP of one 4 000 000-byte member, the inner member read in 65 536-byte steps with `parent=outer` | Raises `ResourceLimitError` naming `max_nest_decoded_bytes=500000`; more than 500 000 and at most 500 000 + 65 536 + 1 bytes counted |
| `max_nest_decoded_bytes=500_000`, a deflated ZIP holding a stored ZIP holding a stored ZIP of one 8 000 000-byte member, each opened with `parent=` and `streaming=True`, the innermost member read with one `read()` or one `read(8_000_000)` | Raises `ResourceLimitError`; more than 500 000 and at most 500 000 + 65 536 + 1 bytes counted |
| `max_nest_decoded_bytes=10**9`, a member whose data is damaged after 100 000 decoded bytes, `read(1_000_000)` | The bytes before the damage, short; the next read raises `CorruptionError`, as with no cap |

