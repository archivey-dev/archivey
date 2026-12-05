"""Native RAR metadata parser (RAR 1.5 / 2.x / 3.x through RAR5).

Parses archive headers into :class:`RarArchive` / :class:`RarMemberInfo` without
decompressing member data and without importing ``rarfile``. Header encryption uses
:mod:`archivey.internal.streams.crypto` (never ``cryptography`` directly).

On-disk layout this module walks::

    [ optional SFX stub ][ magic ]
        RAR 1.5–3.x:  b"Rar!\\x1a\\x07\\x00"      → RarArchive.version == 4
        RAR5:         b"Rar!\\x1a\\x07\\x01\\x00"  → RarArchive.version == 5
    [ block sequence … until ENDARC ]
        RAR3 family: MARK / MAIN / FILE / … / ENDARC
          each: CRC16 | type | flags | header_size | [body] | [packed add_size]
        RAR5: vint-framed MAIN / FILE / SERVICE / ENCRYPTION / ENDARC
          optional encryption block before encrypted headers
          optional MAIN locator extra → QO SERVICE (FILE header copies after the members)
    FILE rows point at packed bytes after the header (``data_offset``).
    When a stored unencrypted QO is reachable from the locator, listing parses
    those copies, seeks back to after MAIN, and walks. A FILE whose offset is
    in QO is emitted from the copy and skipped (consecutive cached spans chain
    in memory, then one seek). ``CMT`` after MAIN is a normal SERVICE on that
    walk. FILE after QO is kept.

``RarArchive.version`` uses **4 for the whole RAR3-on-disk family** (1.5/2.x/3.x) and
**5 for RAR5** — not "RAR 4.x product version". Multi-volume sets are merged by
:func:`parse_rar_volumes` (split sizes/CRC; offsets rebased for
:class:`~archivey.internal.volumes.ConcatenatedFile`). Member **payload** decode is
``unrar`` via :mod:`.unrar` / :mod:`.reader`.

The walks themselves live in :mod:`.rar3` (RAR 1.5-4) and :mod:`.rar5`; what they share
(the member and archive records, damage bookkeeping, low-level readers) is in
:mod:`.headers`. This module picks the walk for each volume, merges a volume set, and
opens the forward walk a pipe reads.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator, Sequence
from typing import TYPE_CHECKING, BinaryIO

from archivey.exceptions import (
    CorruptionError,
    EncryptionError,
    UnsupportedFeatureError,
)
from archivey.internal.backends.rar.crypto import (
    RarKdfCache,
)
from archivey.internal.backends.rar.headers import (
    _DEFAULT_MAX_MEMBERS,
    _DEFAULT_MAX_METADATA_BYTES,
    _OFFSET_IN_VOLUME,
    _PRIVATE_WALK_ERRORS,
    NEED_FIRST_VOLUME_MSG,
    RAR5_ID,
    RAR_ID,
    ForwardMember,
    ForwardWalk,
    RarArchive,
    _add_damage,
    _append_damaged_service_header,
    _append_member,
    _emit_walked_member,
    _find_sfx_header,
    _flags_without_main,
    _mark_next_volume,
    _public_walk_error,
    _RarSalvage,
    _rebase_member_offsets,
    _require_exact,
    mark_missing_next_volume,
)
from archivey.internal.backends.rar.rar3 import (
    _parse_rar3,
    _Rar3Walk,
)
from archivey.internal.backends.rar.rar5 import (
    _parse_rar5,
    _Rar5Walk,
)
from archivey.internal.excluded_libraries import NO_EXCLUSIONS
from archivey.internal.password import wrong_password_error
from archivey.types import OptionalLibrary

if TYPE_CHECKING:
    from archivey.internal.salvage import SalvageState


# ---------------------------------------------------------------------------
# Magics / limits
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Public dataclasses
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def parse_rar_archive(
    source: BinaryIO,
    *,
    password: str | bytes | None = None,
    use_qo: bool = True,
    max_members: int | None = _DEFAULT_MAX_MEMBERS,
    max_metadata_bytes: int | None = _DEFAULT_MAX_METADATA_BYTES,
    kdf_cache: RarKdfCache | None = None,
    excluded: frozenset[OptionalLibrary] = NO_EXCLUSIONS,
    name_encoding: str | None = None,
    salvage: SalvageState | None = None,
) -> RarArchive:
    """Parse from current position (archive start). Source must be seekable.

    ``use_qo=False`` forces the FILE-header walk even when MAIN's locator
    points at a usable QO. Tests compare the two listings; production always
    leaves the default.

    ``max_members`` is ``ListingLimits.max_members`` from the reader config
    (``None`` = ``ListingLimits.UNLIMITED``). Omitting it uses the same default
    as ``ListingLimits()``; pass ``None`` to lift the bound. RAR has no
    header-size analogue, so ``None`` can walk until memory is exhausted.

    ``kdf_cache`` holds the header-key derivations. ``RarReader`` passes its own,
    so a member's PswCheck reuses the header's; without one the parse makes a
    fresh cache.

    ``name_encoding`` is the caller's ``fallback_encoding``, for RAR 1.5-4 names stored
    as 8-bit bytes that are not valid UTF-8 (``_decode_rar3_8bit_name``). RAR5
    names are UTF-8.

    ``salvage`` is the reader's salvage state when it was opened with
    ``salvage=True``: where the walk stops on damage it searches on for the next
    header (:class:`_RarSalvage`). ``None``, or a state that does not salvage, reads
    as the default.
    """
    archive = _parse_rar_volume(
        source,
        password=password,
        kdf_cache=kdf_cache if kdf_cache is not None else RarKdfCache(),
        excluded=excluded,
        volume_index=0,
        use_qo=use_qo,
        max_members=max_members,
        max_metadata_bytes=max_metadata_bytes,
        name_encoding=name_encoding,
        salvage=(
            _RarSalvage(salvage, None)
            if salvage is not None and salvage.enabled
            else None
        ),
    )
    _settle_rar15_solid(archive)
    return archive


def parse_rar_volumes(
    volumes: Sequence[BinaryIO],
    *,
    password: str | bytes | None = None,
    use_qo: bool = True,
    max_members: int | None = _DEFAULT_MAX_MEMBERS,
    max_metadata_bytes: int | None = _DEFAULT_MAX_METADATA_BYTES,
    kdf_cache: RarKdfCache | None = None,
    excluded: frozenset[OptionalLibrary] = NO_EXCLUSIONS,
    name_encoding: str | None = None,
    volume_numbers: Sequence[int] | None = None,
    salvage: SalvageState | None = None,
) -> RarArchive:
    """Parse an ordered multi-volume RAR set, merging split members across volumes.

    Each volume is an independent seekable stream positioned at its start. Member
    ``header_offset`` / ``data_offset`` values are adjusted to a concatenated byte
    space (volume 0 at 0, volume 1 after volume 0's size, …) so a
    :class:`~archivey.internal.volumes.ConcatenatedFile` can serve stored reads.

    ``max_members`` is the same listing budget as :func:`parse_rar_archive`.
    Each volume is capped independently, and the merged table is capped again
    so two volumes that are each under the budget cannot together exceed it.

    Every volume shares one ``kdf_cache`` (the caller's, or a fresh one): each
    volume of a header-encrypted set carries its own encryption record, normally
    with the same salt, and would otherwise derive the same keys again.

    ``volume_numbers`` gives each volume's 1-based position in its set, when the
    set has gaps (volume 1 missing, or one in the middle); omitted, the volumes are
    ``1..N``. Ruled 2026-10-06: everything in the volumes present is listed, and
    the listing then ends with ``TruncatedError`` naming the missing volumes
    (``RarArchive.truncated``). Across a gap nothing is merged: the member that ran
    into it keeps ``split_after``, and a continuation that opens the volume after
    it is listed on its own with ``split_before`` (unrar warns "You need to start
    extraction from a previous volume" for it). Either flag left on a merged member
    means part of its data is missing, which is what the reader refuses on.

    ``salvage`` is as for :func:`parse_rar_archive`. Each volume is its own layer
    for the search. A volume whose walk ends in damage does not end the set: the
    walk goes on into every later volume given (``method="next_volume"``), the next
    one read as after a gap, whatever the last member said. The exception is a
    volume the default follows into the next and where salvage listed nothing past
    the default's stop: the set goes on as the default's does. A later volume whose
    start is lost is searched from its offset 0 with the earlier volumes' version
    and flags. A volume only salvage reads that cannot be read counts as one that
    ended in damage, and the listing ends in the default's error
    (:attr:`RarArchive.default_stop`). So does a first volume whose read ends in
    damage (a ``CorruptionError``, as for a volume with no header): the set goes on
    at the first later volume that reads, on that volume's own MAIN header, the
    error naming each volume before it, and when none reads, the first volume's
    error is raised. A first volume cut short, or one that is a later volume of its
    set, raises as the default does.
    """
    if not volumes:
        raise ValueError("at least one RAR volume is required")
    if volume_numbers is None:
        volume_numbers = range(1, len(volumes) + 1)
    if (
        len(volume_numbers) != len(volumes)
        or any(
            later <= earlier for earlier, later in itertools.pairwise(volume_numbers)
        )
        or volume_numbers[0] < 1
    ):
        raise ValueError("volume numbers must be increasing, from 1 up")
    if kdf_cache is None:
        kdf_cache = RarKdfCache()

    merged: RarArchive | None = None
    base_offset = 0
    password_proven = False
    if salvage is not None and not salvage.enabled:
        salvage = None
    # Set once a volume's walk ended in damage, or read its end block with lost
    # bytes before it that no member claims: every later volume is one only
    # salvage goes on to, and the next one is read as after a gap.
    past_damaged_volume = False
    # Set once salvage listed a member of a volume past damage: the default walk
    # reaches no later volume, so each member of one is flagged (``next_volume``).
    salvage_reached = False
    # Whether the default would still be reading volumes: it stops after a volume
    # whose walk ends with no member continuing into the next one. While it reads,
    # what it ends in so far: a cut, or damage (a cut outranks damage, as the reader
    # raises them).
    default_reading = True
    default_cut = default_damage = False
    # Set once a volume's walk searched: salvage read past where the default stops.
    searched = False
    # In salvage mode, the error of the first volume when it is damage salvage can
    # read past (a plain ``CorruptionError``, as for a volume with no header): the
    # default fails there, and salvage goes on to the first later volume that
    # reads, as after a volume that ended in damage. ``unread`` names each volume
    # before that one, with its error.
    first_error: CorruptionError | None = None
    unread: list[tuple[int, str]] = []
    # A lone volume is a set too when its number says it is a later one.
    in_set = len(volumes) > 1 or volume_numbers[0] != 1
    missing: list[int] = list(range(1, volume_numbers[0]))
    previous = volume_numbers[0] - 1
    for volume, number in zip(volumes, volume_numbers):
        gap = number != previous + 1
        if gap and previous:
            missing.extend(range(previous + 1, number))
        previous = number
        # The walk's byte offsets are within this volume, not the concatenated space
        # the member offsets below use, so a message that gives one names the volume.
        where = (
            f" (volume {number} of the set; the offset is within that volume)"
            if len(volumes) > 1
            else ""
        )
        # A volume only salvage reads: one the default never reaches. A failure to
        # read it ends nothing the default lists.
        salvage_only = merged is not None and (past_damaged_volume or salvage_reached)
        try:
            part = _parse_rar_volume(
                volume,
                password=password,
                kdf_cache=kdf_cache,
                excluded=excluded,
                volume_index=number - 1,
                use_qo=use_qo,
                max_members=max_members,
                max_metadata_bytes=max_metadata_bytes,
                name_encoding=name_encoding,
                password_proven=password_proven,
                salvage=(
                    _RarSalvage(salvage, number - 1 if in_set else None)
                    if salvage is not None
                    else None
                ),
                first_volume=merged,
            )
            if salvage_only and merged is not None and part.version != merged.version:
                raise CorruptionError(
                    f"RAR volume version mismatch: {merged.version} vs {part.version}"
                )
        except EncryptionError as exc:
            if not where or not getattr(exc, _OFFSET_IN_VOLUME, False):
                raise
            # Still the wrong-password error, so a password list moves on.
            located = wrong_password_error(exc.raw_message + where)
            raise located.with_traceback(exc.__traceback__) from exc.__cause__
        except (CorruptionError, UnsupportedFeatureError) as exc:
            if (
                merged is None
                and salvage is not None
                and len(volumes) > 1
                and (first_error is not None or type(exc) is CorruptionError)
            ):
                # A first volume cut short (``TruncatedError``) or that is a later
                # one (``UnsupportedFeatureError``) raises as the default does.
                if first_error is None:
                    assert isinstance(exc, CorruptionError)
                    first_error = exc
                unread.append((number, exc.raw_message))
                if volume is volumes[-1]:
                    raise first_error from None
                # No volume read yet: the next one is read on its own MAIN
                # header, its members flagged as past a damaged volume.
                pos = volume.tell()
                base_offset += volume.seek(0, 2)
                volume.seek(pos)
                past_damaged_volume = True
                continue
            if not salvage_only or merged is None:
                raise
            # Salvage mode: the members listed so far stay, and the volume counts
            # as one that ended in damage. A limit or an I/O error still raises.
            merged.damaged = _add_damage(
                merged.damaged,
                f"volume {number} of the set, which only salvage reads, could not be "
                f"read: {exc.raw_message}",
            )
            pos = volume.tell()
            base_offset += volume.seek(0, 2)
            volume.seek(pos)
            past_damaged_volume = True
            continue
        password_proven = part.password_proven

        if volume is not volumes[-1]:
            # Before the offsets join the volumes: a packed span past this file's
            # end would read the next volume's bytes as its own.
            here = volume.tell()
            volume_size = volume.seek(0, 2)
            volume.seek(here)
            for member in part.members:
                if member.data_offset + member.compress_size > volume_size:
                    member.packed_cut = True
        if past_damaged_volume or salvage_reached:
            _mark_next_volume(part, number, after_damage=past_damaged_volume)
        _rebase_member_offsets(part, base_offset)
        if where:
            if part.truncated is not None:
                part.truncated += where
            if part.damaged is not None:
                part.damaged += where
            if part.open_error is not None:
                part.open_error = type(part.open_error)(
                    part.open_error.raw_message + where
                )

        if merged is None:
            merged = part
            if first_error is not None:
                # The default failed at open on the first volume: that is where it
                # stops, in damage, and salvage alone reads this volume on.
                damaged: str | None = None
                for unread_number, message in unread:
                    damaged = _add_damage(
                        damaged,
                        f"volume {unread_number} of the set could not be read: "
                        f"{message}",
                    )
                assert damaged is not None
                merged.damaged = (
                    damaged
                    if part.damaged is None
                    else _add_damage(damaged, part.damaged)
                )
                default_reading = False
                default_damage = True
                salvage_reached = True
        else:
            _merge_volume(
                merged,
                part,
                after_gap=gap or past_damaged_volume,
                max_members=max_members,
                max_metadata_bytes=max_metadata_bytes,
            )

        # Size of this volume for absolute offset adjustment.
        pos = volume.tell()
        end = volume.seek(0, 2)
        volume.seek(pos)
        base_offset += end

        merged.needs_next_volume = part.needs_next_volume
        if salvage is not None:
            listed_past_damage = any(
                member.found is not None for member in part.members
            )
            salvage_reached = salvage_reached or listed_past_damage
            searched = searched or part.default_needs_next is not None
            default_next = (
                part.needs_next_volume
                if part.default_needs_next is None
                else part.default_needs_next
            )
            if default_reading:
                stop = part.default_stop
                if part.default_needs_next is None:
                    # Not searched: the volume reads as the default reads it.
                    stop = (
                        "truncated"
                        if part.truncated is not None
                        else "damaged"
                        if part.damaged is not None
                        else None
                    )
                default_cut = default_cut or stop == "truncated" or gap
                default_damage = default_damage or stop == "damaged"
                default_reading = default_next
            # The default goes on into the next volume here, and salvage listed
            # nothing it does not: the set goes on as the default's does, whatever
            # the search's budget or end.
            follows_default = default_reading and not listed_past_damage
            if salvage.limit_reached and not follows_default:
                # The search budget ran out: nothing after it is listed.
                break
            if part.salvage_ended_in_damage and not follows_default:
                # The walk reached no end of this volume that says what follows,
                # so salvage walks every later volume given.
                past_damaged_volume = True
                continue
            # An end block read with lost bytes before it that no member claims:
            # the next volume's first member may continue the member those bytes
            # held, not the last one listed, so it joins nothing (after a gap).
            past_damaged_volume = part.salvage_lost_at_end and not follows_default
        if not part.needs_next_volume:
            # Archive is complete; ignore trailing unused volume paths if any were listed.
            break

    assert merged is not None
    mark_missing_next_volume(merged, volumes_read=previous, missing=missing)
    if salvage is not None and (searched or salvage_reached):
        # Salvage read past where the default stops: the listing ends in the
        # default's error, whatever salvage met after it. A default that still
        # reads after the last volume given ends missing the next one.
        default_cut = default_cut or default_reading
        merged.default_stop = (
            "truncated" if default_cut else "damaged" if default_damage else None
        )
    _settle_rar15_solid(merged)
    return merged


def _merge_volume(
    merged: RarArchive,
    part: RarArchive,
    *,
    after_gap: bool,
    max_members: int | None,
    max_metadata_bytes: int | None,
) -> None:
    """Fold one later volume's listing into ``merged``, the set's listing so far.

    Archive-wide flags combine, the per-volume lists and maps are merged, the first
    ``truncated`` / ``damaged`` reason is kept, and a member that continues from the
    volume before is folded into its first part. With
    ``after_gap`` the volume before is missing, so its first member is listed on
    its own instead.
    """
    if part.version != merged.version:
        raise CorruptionError(
            f"RAR volume version mismatch: {merged.version} vs {part.version}"
        )
    merged.is_solid = merged.is_solid or part.is_solid
    merged.has_header_encryption = (
        merged.has_header_encryption or part.has_header_encryption
    )
    if part.comment and not merged.comment:
        merged.comment = part.comment
    merged.is_volume = True
    # Damaged SERVICE headers are recorded per volume, so each volume's are carried
    # over here; otherwise a damaged header past volume 1 would go unreported. The
    # cap applies to the merged list for the same reason it applies to one
    # volume's, and passes QO unmatched-copies entries through as it does there.
    for damaged in part.damaged_service_headers:
        if not _append_damaged_service_header(merged.damaged_service_headers, damaged):
            merged.damaged_service_headers_omitted += 1
    merged.damaged_service_headers_omitted += part.damaged_service_headers_omitted
    merged.truncated = merged.truncated or part.truncated
    merged.damaged = merged.damaged or part.damaged
    merged.password_proven = merged.password_proven or part.password_proven
    merged.end_block_missing_volumes.extend(part.end_block_missing_volumes)
    merged.end_block_damaged_volumes.update(part.end_block_damaged_volumes)
    merged.trailing_data_volumes.update(part.trailing_data_volumes)
    merged.rar5_header_crypt.update(part.rar5_header_crypt)
    merged.open_error = merged.open_error or part.open_error
    merged.default_stop = merged.default_stop or part.default_stop
    for position, member in enumerate(part.members):
        if position == 0 and not after_gap:
            # The one place a member continues the volume before: the same rule
            # as a walk's, so lost bytes or an unconfirmed member end the split.
            _emit_walked_member(
                merged.members,
                member,
                max_members=max_members,
                max_metadata_bytes=max_metadata_bytes,
            )
        else:
            # After a gap, the first member's earlier parts are in the missing
            # volume: listed on its own. Every later member was already joined, or
            # left on its own, by the volume's walk.
            _append_member(
                merged.members,
                member,
                max_members=max_members,
                max_metadata_bytes=max_metadata_bytes,
            )


def _settle_rar15_solid(archive: RarArchive) -> None:
    """Set ``file_solid`` on the members of a solid archive that RAR 1.3-1.5 wrote.

    Those writers never set the per-file solid flag (``0x10`` exists from RAR 2.0
    on): only the MAIN header says the archive is solid. ``unrar`` decodes a member
    whose ``UNP_VER`` is 15 or lower on top of the earlier members when the archive
    is solid and the member is not the first file it processes, and directories do
    not count (``extract.cpp``: ``DoUnpack(15, FileCount>1 && Arc.Solid)``). Setting
    the flag here keeps one meaning for ``file_solid`` in every consumer: the member
    decodes on top of the members before it. Runs after the volumes merge, because
    the count goes on across volumes.

    The count includes a file with no packed data, as ``unrar``'s does. The
    synthetic chain holds only members with packed data
    (:func:`~archivey.internal.backends.rar.synthetic.has_packed_data`), so when the
    first file of such an archive has none, the second is the first member of the
    synthetic archive and ``unrar`` decodes it with fresh tables, where against the
    original it would continue from an ``Unpack`` that has decoded nothing. Modern
    ``rar`` stores 8 packed bytes even for an empty file; no RAR 1.5 archive of
    that shape is known.
    """
    if archive.version != 4 or not archive.is_solid or archive.main_lost:
        # Without the main header (a lost start in salvage mode) nothing says the
        # archive is solid, so a RAR 1.3-1.5 member reads as not solid.
        return
    seen_file = False
    for member in archive.members:
        if member.is_directory:
            continue
        version = member.extract_version
        if seen_file and version is not None and version <= 15:
            member.file_solid = True
        seen_file = True


def _parse_rar_volume(
    source: BinaryIO,
    *,
    password: str | bytes | None,
    kdf_cache: RarKdfCache,
    excluded: frozenset[OptionalLibrary] = NO_EXCLUSIONS,
    volume_index: int,
    use_qo: bool = True,
    max_members: int | None,
    max_metadata_bytes: int | None,
    name_encoding: str | None = None,
    password_proven: bool = False,
    salvage: _RarSalvage | None = None,
    first_volume: RarArchive | None = None,
) -> RarArchive:
    """Parse one volume — one seekable source — into a :class:`RarArchive`.

    ``parse_rar_archive`` calls this for a single-file archive (volume index 0).
    ``parse_rar_volumes`` calls it once per volume and merges split members.
    ``volume_index`` is the 0-based position in that set, not a RAR format
    version: RAR3-on-disk is ``archive.version == 4``, RAR5 is ``5``.
    A ``split_before`` member on the first volume is refused ("Need first
    volume") rather than listed as a fragment, when its header is intact; on a
    header that failed its CRC the flag is cleared.
    ``password_proven`` carries an earlier RAR 1.5-4 volume's proof of the header
    password into this volume's walk (:attr:`RarArchive.password_proven`).

    ``salvage``: search past damage (:class:`_RarSalvage`). With it, a volume with no
    signature is searched from its start when the archive's start may be lost
    (``SalvageState.lost_start``), or when it is a later volume of a set, whose
    version and flags ``first_volume`` (the set's listing so far) gives.
    """
    start = source.tell()
    try:
        version, sfx_offset = _find_sfx_header(source, start)
    except CorruptionError as exc:
        if salvage is None or not (salvage.state.lost_start or first_volume):
            raise
        return _parse_lost_start(
            source,
            exc,
            salvage=salvage,
            first_volume=first_volume,
            start=start,
            password=password,
            kdf_cache=kdf_cache,
            excluded=excluded,
            volume_index=volume_index,
            max_members=max_members,
            max_metadata_bytes=max_metadata_bytes,
            name_encoding=name_encoding,
            password_proven=password_proven,
        )
    source.seek(start + sfx_offset)
    try:
        if version == 5:
            archive = _parse_rar5(
                source,
                password=password,
                kdf_cache=kdf_cache,
                excluded=excluded,
                sfx_offset=sfx_offset,
                volume_index=volume_index,
                use_qo=use_qo,
                max_members=max_members,
                max_metadata_bytes=max_metadata_bytes,
                salvage=salvage,
            )
        else:
            archive = _parse_rar3(
                source,
                password=password,
                kdf_cache=kdf_cache,
                excluded=excluded,
                sfx_offset=sfx_offset,
                volume_index=volume_index,
                max_members=max_members,
                max_metadata_bytes=max_metadata_bytes,
                name_encoding=name_encoding,
                password_proven=password_proven,
                salvage=salvage,
            )
    except _PRIVATE_WALK_ERRORS as exc:
        raise _public_walk_error(exc) from None
    if archive.main_lost:
        _flags_without_main(archive, first_volume)
    # RAR5 normally refuses a later volume earlier, from MAIN's volume number;
    # this check covers RAR 1.5-4, which records none, and a RAR5 MAIN without one.
    # The emit rule appends a split_before member only to an empty list, so
    # members[0] is the only place a continuation can show on volume 1.
    if (
        volume_index == 0
        and archive.members
        and archive.members[0].split_before
        and not archive.main_lost
    ):
        if archive.members[0].damaged_header is None:
            raise UnsupportedFeatureError(NEED_FIRST_VOLUME_MSG)
        # A damaged header's flag: the first volume holds no continuation.
        archive.members[0].split_before = False
    return archive


# ---------------------------------------------------------------------------
# Salvage mode
# ---------------------------------------------------------------------------


def _parse_lost_start(
    source: BinaryIO,
    error: CorruptionError,
    *,
    salvage: _RarSalvage,
    first_volume: RarArchive | None,
    start: int,
    password: str | bytes | None,
    kdf_cache: RarKdfCache,
    excluded: frozenset[OptionalLibrary],
    volume_index: int,
    max_members: int | None,
    max_metadata_bytes: int | None,
    name_encoding: str | None,
    password_proven: bool,
) -> RarArchive:
    """Salvage a volume that has no signature: search it from ``start``.

    A later volume of a set has the version of the volumes before it, and its walk
    searches from its start. Otherwise both finders run: the first confirmed header
    decides the version, a RAR5 header that is not a quick-open copy or a RAR 1.5-4
    header whose next position confirms. Unconfirmed RAR 1.5-4 candidates before it
    are listed first when the version is RAR 1.5-4, and dropped when it is RAR5.
    When the search ends with candidates and no confirmed header, they are listed
    as RAR 1.5-4 (recall first). The buffer of candidates holds at most
    ``max_members + 1`` of them: one more than the listing could take, so a listing
    of them still fails as one of more members would. ``error`` is what the default
    raised; with no header found it is raised again here, and otherwise after the
    listing (:attr:`RarArchive.open_error`).

    Each search starts where the one before found its candidate, in the bytes that
    one read (``_RarSalvage``'s lookahead), and the finder keeps what it learned of
    them (``LostStartFinder``): the probe reads and scans each byte a bounded number
    of times.
    """
    from archivey.internal.backends.rar import search as rar_search

    salvage.bind(source)

    def rar3_walk() -> _Rar3Walk:
        return _Rar3Walk(
            source,
            password=password,
            kdf_cache=kdf_cache,
            excluded=excluded,
            sfx_offset=0,
            volume_index=volume_index,
            max_members=max_members,
            max_metadata_bytes=max_metadata_bytes,
            name_encoding=name_encoding,
            password_proven=password_proven,
            salvage=salvage,
        )

    version: int | None = None
    found_first: list[int] = []
    last_confirmed = True
    if first_volume is not None:
        version = first_volume.version
    else:
        prober = rar3_walk()
        finder = rar_search.LostStartFinder()
        search = rar_search.lost_start_search(finder)

        def not_qo_copy(offset: int) -> bool:
            # A RAR5 header a quick-open cache record holds is a copy, not a
            # member: passed over inside the same skipped range.
            return finder.last_kind != 5 or not rar_search.is_rar5_qo_copy(
                salvage.read_at, offset
            )

        pos = start
        while True:
            found = salvage.search(search, pos, accept=not_qo_copy)
            if found is None:
                if not found_first:
                    raise error
                # Only unconfirmed RAR 1.5-4 candidates: listed, recall first.
                version = 4
                last_confirmed = False
                break
            if finder.last_kind == 5:
                version = 5
                found_first = [found]
                break
            confirms = prober.found_confirms(found)
            if confirms or max_members is None or len(found_first) <= max_members:
                found_first.append(found)
            if confirms:
                version = 4
                break
            pos = found + 1
    try:
        if version == 5:
            walk5 = _Rar5Walk(
                source,
                password=password,
                kdf_cache=kdf_cache,
                excluded=excluded,
                sfx_offset=0,
                volume_index=volume_index,
                use_qo=False,
                max_members=max_members,
                max_metadata_bytes=max_metadata_bytes,
                salvage=salvage,
            )
            walk5.lose_main(start, found_first[0] if found_first else None)
            archive = walk5.run()
        else:
            walk3 = rar3_walk()
            walk3.lose_main(start, found_first, last_confirmed=last_confirmed)
            archive = walk3.run()
    except _PRIVATE_WALK_ERRORS as exc:
        raise _public_walk_error(exc) from None
    archive.open_error = error
    if archive.main_lost:
        _flags_without_main(archive, first_volume)
    return archive


# ---------------------------------------------------------------------------
# SFX detection
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Header decrypt stream (AES-CBC via crypto module)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# RAR3 SHA-1 / string-to-key (ported from rarfile 4.3)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# RAR3 Unicode filename decompressor (ported from rarfile)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# RAR3 / RAR4 parser
# ---------------------------------------------------------------------------


def open_forward_walk(
    source: BinaryIO,
    *,
    password: str | bytes | None,
    kdf_cache: RarKdfCache,
    excluded: frozenset[OptionalLibrary] = NO_EXCLUSIONS,
    max_members: int | None,
    max_metadata_bytes: int | None,
    name_encoding: str | None = None,
) -> tuple[int, ForwardWalk]:
    """``(version, walk)`` for an archive read front to back from ``source``.

    ``source`` is at the signature (a self-extracting stub already skipped) and
    seeks only forward, or back within what it still holds (``rar.forward``). The
    walk yields each FILE member before its data (:meth:`_Rar5Walk.walk`) and
    never reads a quick-open record. Its errors are the public ones.
    """
    start = source.tell()
    version, sfx_offset = _find_sfx_header(source, start)
    source.seek(start + sfx_offset)
    walk: _Rar5Walk | _Rar3Walk
    try:
        if version == 5:
            _require_exact(source, len(RAR5_ID), "RAR5 signature")
            walk = _Rar5Walk(
                source,
                password=password,
                kdf_cache=kdf_cache,
                excluded=excluded,
                sfx_offset=sfx_offset,
                volume_index=0,
                use_qo=False,
                max_members=max_members,
                max_metadata_bytes=max_metadata_bytes,
            )
        else:
            _require_exact(source, len(RAR_ID), "RAR3 signature")
            walk = _Rar3Walk(
                source,
                password=password,
                kdf_cache=kdf_cache,
                excluded=excluded,
                sfx_offset=sfx_offset,
                volume_index=0,
                max_members=max_members,
                max_metadata_bytes=max_metadata_bytes,
                name_encoding=name_encoding,
                password_proven=False,
            )
    except _PRIVATE_WALK_ERRORS as exc:
        raise _public_walk_error(exc) from None
    walk.yield_files = True
    return version, walk


def public_walk_errors(walk: Iterator[ForwardMember]) -> Iterator[ForwardMember]:
    """``walk`` with its private errors translated, as :func:`_parse_rar_volume` does."""
    try:
        yield from walk
    except _PRIVATE_WALK_ERRORS as exc:
        raise _public_walk_error(exc) from None
