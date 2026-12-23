## 1. The question the field answers

> Has archivey completed all pending resolution of this member's metadata, so that the
> caller can rely on what it reports without waiting for more archive processing?

Rule: **an event that only prevents further resolution never establishes finality.**
Completing a resolution may. Once `True`, the field stays `True` and the fields it
covers do not change.

| Situation | Finality |
| --- | --- |
| The format never records the field, or it does not apply to this member | Known absence: does not hold it back |
| More of the archive, or the member's data, would establish the field | Pending: `False` |
| The operation that would establish it was abandoned | Unresolved: `False`, for good |
| The operation completed and established a value, or that there is none | Resolved |
| The operation failed before establishing either | Unresolved: `False` |

The field stays independent of `verified` / `verifiable`, of whether the data was read,
of diagnostics, and of whether the reader is open.

## 2. Audit: every transition that clears pending state

Three private flags make up the public property (`ArchiveMember.member_state_final`
returns `not (_listing_pending or _link_target_unread or _size_unread)`). Classes: (1)
successful resolution, (2) successful establishment of absence, (3) disposal because no
further operation is possible, (4) failure or abandonment, (5) other.

| Where | Clears | Why | Class | Now |
| --- | --- | --- | --- | --- |
| `_publish_materialized` (`_settle_listing`) | `_listing_pending` | links resolved, walk ended | 1 when the walk reached the end; 5 when it ended on damage | kept for an undamaged walk only (Q1) |
| same, `sizes_too=self._streaming` | `_size_unread` | a streaming pass ended, no read can reach the member | 3 | removed |
| `_drop_listed` | `_listing_pending` | the index (pipe ZIP's directory) says the member is not in it | 1 | kept |
| same, `links_too=True` | `_link_target_unread`, `_size_unread` | — | 3 (never set on these members in practice) | removed |
| `_abandon_walk` (streaming or poisoned walk) | `_listing_pending`, `_size_unread` | the pass failed and cannot be walked again | 4 | removed |
| `_maybe_teardown` | all three | the reader closed | 3 | removed |
| `_resolve_link_target_locked`, success | `_link_target_unread` | target read, found empty, or the archive records none (`_link_target_absent`) | 1 / 2 | kept |
| same, reported unreachable (`_emit_link_target_unavailable` with `target_in_archive` true) | `_link_target_unread` | ZIP/7z/RAR 1.5-4 encrypted with no usable password, PKWARE strong encryption, RAR 1.5-4 compressed or split across volumes, too long, pipe-ZIP data dropped under `max_metadata_bytes` | 4 | removed |
| same, `UNREADABLE_LINK_TARGET_ERRORS` | `_link_target_unread` | damaged data, undecodable method | 4 | removed |
| `_finalize_links` weighing refused | restores the old value | the target was not kept | — | unchanged |
| `MemberVerifier._note_end_seen`, `_check_digests_now` | `_size_unread` | a clean full read counted the size | 1 | kept |
| ZIP pipe `_keep_counted_size` | `_size_unread` | the pass decoded the member to its end with the directory's CRC-32 | 1 | kept |
| ZIP pipe directory update (`_KEPT_ON_UPDATE` leaves `_size_unread` out) | `_size_unread` from the directory's member | the index decides | 1 | kept |
| `ArchiveMember.replace` | `_listing_pending`, `_size_unread` | "no listing holds a copy" | 5 | removed: a copy is a snapshot |
| `extract_all` filter copy | sets `_listing_pending` from the original | to undo `replace` | 5 | removed: `replace` keeps it now |

Lifecycle bookkeeping that is *not* the public flag already lives apart:
`_link_target_resolved` (the read memo), `_link_target_unreadable` (reported once),
`_link_target_absent` (the archive records no target). Nothing read the three public
flags for lifecycle purposes except `RarReader._payload_verify_args`, which used
`_size_unread` to decide whether to verify a length and fill a size; see §3.

## 3. Copies

`replace()` used to clear `_listing_pending` and `_size_unread`, so a copy of any
provisional member read `True` unless it was an unread link. It now keeps all three:
the copy reads what its member read when copied, whatever field the copy replaces
(the caller set it; archivey resolved nothing). Nothing settles a copy afterwards,
except reading an unread link target through it, which fills the copy in place as
before. No synchronization between a copy and its original is added: a copy of a
provisional member may stay provisional for good, which the contract allows.

A read fills a late size into the reader's own member. `open()` now hands the backend
the listed member a copy stands for (`_level_member`, after the type refusals, which
judge and name the copy). That also fixes a bug on `main` the review found (K1): RAR
keeps per-member state keyed by its own member objects (solid runs, dictionary costs,
synthetic files), so a program read of a copy raised a bare `KeyError`.

`extract_all` hands its filter a policy copy (`policy_transform`, always a `replace`):
the copy now carries the original's flags by itself. The selector predicate during a
pipe ZIP pass (`_final_members_only`) reads the original, unchanged.

## 4. Damaged listings (Q1: maintainer chose A, 2026-12-12)

A walk that ends on terminal damage still resolves links and publishes a report with
`error` set. Until now it settled every member. The part it lost can hold a later member
of the same name (`is_current`), or a pipe ZIP's directory (type, mode, name).

- **A (chosen):** a listing whose report carries an error leaves every
  member it listed provisional. One rule, no per-format reasoning. Cost: little where it
  matters, since a seekable ZIP or 7z reads its index first and damage to member data
  does not put an error on the listing.
- **B:** keep settling on damage (old behaviour for this case only).
- **C:** per format: settle when the index was read whole before the damage. More code
  and spec rows, for the few formats with an index whose listing can still end on
  damage.

Salvage mode keeps the damage error on the report (`tests/test_tar_salvage.py`), so A
leaves a salvage listing provisional too: the region it skipped is exactly where a later
same-name member could have been.

Not covered by A: a TAR whose last block is cut short (fewer than 512 bytes) ends
without an error, as GNU tar does, with `ARCHIVE_EOF_MARKER_MISSING`; its members read
`True`. Treating that warning as damage is a separate question.

## 5. Performance and memory

No field added and no reference from a member to its reader; the property is the same
three attribute reads. The change only removes work (four `_settle_listing` calls or
arguments, two assignments in `replace`, one in extraction). `RarReader` calls
`_level_member` (an O(1) position check) only for a member of unknown size. Retaining a
provisional member keeps nothing alive: no flag holds an object.
