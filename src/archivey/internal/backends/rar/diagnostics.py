"""Diagnostics the RAR reader reports, as plain functions.

Each takes the reader's diagnostic collector and archive name, plus only the reader
state it reads (the parsed archive, whether it is a volume set, the salvage request,
whether trailing bytes belong to a PE program):
header records a walk dropped or stopped on, damaged service headers, end-of-archive
blocks that are damaged or missing, trailing data, salvage findings, an unknown RAR5
redirect, and a member read in a solid archive after damage, which
:func:`report_unchecked_after_damage` refuses with ``CorruptionError`` when the damage
is unconfirmed or in a service header and reports as unverifiable otherwise.
:class:`~.reader.RarReader` calls them while it lists and reads.
"""

from __future__ import annotations

from archivey.diagnostics import (
    ArchiveEofContext,
    DiagnosticCode,
    DigestContext,
    MemberHeaderRecordContext,
    SalvageScanContext,
    SalvageUnavailableContext,
    UnknownMemberTypeContext,
)
from archivey.exceptions import (
    CorruptionError,
)
from archivey.internal.backends.rar.headers import (
    RAR3_UOW_NAME,
    RAR5_ENCRYPTION_RECORD,
    RAR5_QO_UNMATCHED_COPIES,
    RAR_SERVICE_HEADER_CRC,
    DamagedServiceHeader,
    RarArchive,
    RarFound,
    RarMemberInfo,
)
from archivey.internal.backends.rar.rar5 import (
    RAR5_UNPLACED_BYTES,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.logs import backends as logger, integrity as integrity_logger
from archivey.internal.salvage import SalvageState
from archivey.terminal import quoted
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
)

# What ``MEMBER_FOUND_BY_SCAN`` says confirmed a member a header search reached, by
# ``RarFound.check``.
_FOUND_CHECK_TEXT = {
    "crc32": "its header passes its own CRC-32",
    "after_data": (
        "the position after its data confirms it (a header that passes its CRC16, "
        "an end block, or the end of the volume)"
    ),
    "followed": (
        "its header fails its CRC, and the walk followed its sizes to a position "
        "that confirms them, as the default walk does"
    ),
    "none": "nothing after its data confirms it, so its sizes are unchecked",
}


# What a service header's payload would have answered, for the diagnostic that
# reports one whose walk stopped: the payload is then refused, because a header
# nobody finished reading may be hiding the record that says it is ciphertext.
_SERVICE_PAYLOAD_LOST = {
    "CMT": "the archive comment",
    "QO": "the quick-open index",
}


def emit_header_record_diagnostics(
    collector: DiagnosticCollector,
    archive_name: str | None,
    info: RarMemberInfo | DamagedServiceHeader,
    name: str,
    member: ArchiveMember | None,
    member_id: int | None = None,
) -> None:
    """Report what a RAR5 extra-area walk dropped, and why it stopped, a
    RAR 1.5-4 ``UOW`` owner header that held no owner, and a ``QO`` header whose
    FILE copies matched no header the walk reached.

    ``member`` is ``None`` for a SERVICE header (``CMT``, ``QO``), which is not
    a listed member and so has nothing to attach to. It still comes through
    here: the same leniency applies to its header, and the argument for
    dropping a record rather than refusing the archive is that the diagnostic
    is emitted and ``ARCHIVE_INTEGRITY_CODES`` makes a strict policy refuse.
    A service header that said nothing was the one place that argument did not
    hold.

    The two cases do not get the same words. A member's is about a member that
    was listed; a service header's is about a header that is in no listing, and
    what a reader wants to know is which of the archive's own answers went
    missing with it. Sharing the wording named ``CMT`` as a member the caller
    could then not find, and never mentioned the comment it had withheld. The
    context follows the same split: ``member_name`` is empty and ``member_id``
    is ``None`` for a service header, because there is no member to name. For a
    member, ``member_id`` is its position in the walk, the id registration stamps.
    """
    emit_skipped_records(
        collector, archive_name, info.skipped_header_records, name, member, member_id
    )
    stop_reason = info.header_walk_stop_reason
    if stop_reason is not None:
        emit_header_walk_stopped(
            collector, archive_name, name, member, member_id, stop_reason
        )


def emit_skipped_records(
    collector: DiagnosticCollector,
    archive_name: str | None,
    records: tuple[tuple[str, int | None, str], ...],
    name: str,
    member: ArchiveMember | None,
    member_id: int | None = None,
) -> None:
    """One diagnostic for each of ``records``, a header's dropped records
    (``emit_header_record_diagnostics``)."""
    attach = member is not None
    context_name = name if member is not None else ""
    for record, record_id, reason in records:
        named = record if record_id is None else f"{record} ({record_id})"
        if record == RAR5_UNPLACED_BYTES:
            message = (
                f"This RAR5 member's header has {reason}, which no writer "
                "leaves; they were not read, as unrar does not read them."
                if member is not None
                else f"This archive's {name} service header has {reason}, "
                "which no writer leaves; they were not read."
            )
        elif record == RAR_SERVICE_HEADER_CRC:
            message = (
                f"This archive's {name} service header has {reason}. The walk "
                "went past it by its sizes, which the next header confirmed, and "
                "nothing in it was read, as unrar skips it."
            )
        elif record == RAR5_QO_UNMATCHED_COPIES:
            message = (
                f"This archive's {name} quick-open service header holds "
                f"{reason}. rar writes no copy that matches no header, so this "
                "record is damaged or crafted. The listing comes from the "
                "headers the walk read, which is what unrar lists too."
            )
        elif record == RAR3_UOW_NAME:
            message = (
                f"This member's RAR 1.5-4 UOW owner header has {reason}, so "
                "unrar applies no owner from it; the member is listed without one."
            )
        elif member is not None and record == RAR5_ENCRYPTION_RECORD:
            message = (
                f"RAR5 extra record {named} is malformed ({reason}); the member is "
                "encrypted and is listed as such, but its data cannot be decrypted."
            )
        elif member is not None:
            message = (
                f"RAR5 extra record {named} is malformed and was dropped "
                f"({reason}); the member is listed without what it carried."
            )
        else:
            message = (
                f"RAR5 extra record {named} in this archive's {name} "
                f"service header is malformed and was dropped ({reason}); "
                f"the header was read without what it carried."
            )
        collector.emit(
            code=DiagnosticCode.MEMBER_HEADER_RECORD_SKIPPED,
            message=message,
            context=MemberHeaderRecordContext(
                archive_name=archive_name,
                member_name=context_name,
                member_id=member_id,
                record=record,
                record_id=record_id,
                reason=reason,
            ),
            member=member,
            attach_to_member=attach,
            logger=logger,
        )


def emit_header_walk_stopped(
    collector: DiagnosticCollector,
    archive_name: str | None,
    name: str,
    member: ArchiveMember | None,
    member_id: int | None,
    stop_reason: str,
) -> None:
    """Report a header whose extra-area walk stopped before its end."""
    attach = member is not None
    context_name = name if member is not None else ""
    # One diagnostic saying the header was abandoned, rather than one per
    # record past the cap — emitting per record is the cost the cap exists
    # to avoid. Without this a caller sees the capped list and cannot tell
    # it is the whole story. ``list_truncated`` is what they read.
    #
    # The reason comes from the walk because four different faults end it
    # and only one of them is the cap. It is also the only thing that
    # explains why the member may be reported encrypted when nothing in
    # its listing says so, so naming a fault that did not happen costs
    # more here than it would on an ordinary skip.
    collector.emit(
        code=DiagnosticCode.MEMBER_HEADER_RECORD_SKIPPED,
        message=(
            f"This RAR5 member's header was not read to the end because "
            f"{stop_reason}; it is listed from what was read before that."
            if member is not None
            else f"This archive's {name} service header was not read to "
            f"the end because {stop_reason}, so "
            f"{_SERVICE_PAYLOAD_LOST.get(name, 'its payload')} was not used."
        ),
        context=MemberHeaderRecordContext(
            archive_name=archive_name,
            member_name=context_name,
            member_id=member_id,
            record="",
            record_id=None,
            reason=stop_reason,
            list_truncated=True,
        ),
        member=member,
        attach_to_member=attach,
        logger=logger,
    )


def emit_unknown_redirect(
    collector: DiagnosticCollector,
    archive_name: str | None,
    info: RarMemberInfo,
    member: ArchiveMember,
    member_id: int,
) -> None:
    """Report ``MEMBER_TYPE_UNKNOWN`` for a RAR5 redirect of a type this reader
    does not know. ``unrar`` warns too ("Unknown extra field") and skips it."""
    assert info.file_redir is not None
    stored_type = str(info.file_redir[0])
    collector.emit(
        code=DiagnosticCode.MEMBER_TYPE_UNKNOWN,
        message=(
            f"RAR member {quoted(member.name)} is a redirect of the unknown type "
            f"{stored_type}: it holds no data, so it is listed as OTHER and not "
            "extracted, as unrar skips it."
        ),
        context=UnknownMemberTypeContext(
            archive_name=archive_name,
            member_name=member.name,
            member_id=member_id,
            stored_type=stored_type,
            size=member.size,
        ),
        member=member,
        attach_to_member=True,
    )


def emit_service_header_diagnostics(
    collector: DiagnosticCollector, archive_name: str | None, archive: RarArchive
) -> None:
    """Report the SERVICE headers (``CMT``, ``QO``) whose walk did not finish,
    and a ``QO`` header whose copies matched no header the walk reached.

    Emitted after the members, so the two kinds are not interleaved in file
    order: a strict policy raises at emit time, so it refuses on a member's
    fault first even where the damaged service header came earlier in the file
    — a ``CMT`` sits right after MAIN, so that is the usual layout. Real file
    order would need each header's offset, which ``DamagedServiceHeader``
    deliberately does not keep.

    The parser caps how many unfinished headers it keeps, so the count of the rest is
    reported too: a cap that silently swallowed the remainder would reopen the hole this
    reporting exists to close.
    """
    for damaged in archive.damaged_service_headers:
        emit_header_record_diagnostics(
            collector, archive_name, damaged, damaged.name, None
        )
    omitted = archive.damaged_service_headers_omitted
    if omitted:
        collector.emit(
            code=DiagnosticCode.MEMBER_HEADER_RECORD_SKIPPED,
            message=(
                f"{omitted} further RAR5 service header(s) in this archive "
                f"were not read to the end and are not described "
                f"individually; an archive with this many damaged service "
                f"headers is crafted rather than merely damaged."
            ),
            context=MemberHeaderRecordContext(
                archive_name=archive_name,
                member_name="",
                member_id=None,
                record="",
                record_id=None,
                reason="too many damaged service headers to describe",
                # Not ``list_truncated``: that flag marks the diagnostic
                # reporting that one header's own record list was cut short,
                # and this one is behind no header at all. What was cut short
                # here is the list of headers, which the message says.
                list_truncated=False,
            ),
            logger=logger,
        )


def emit_end_block_damaged(
    collector: DiagnosticCollector,
    archive_name: str | None,
    archive: RarArchive,
    in_set: bool,
) -> None:
    """Report each volume whose end-of-archive block failed its header CRC.

    The block sits after the last member, so the listing keeps every member and
    they read normally; this is reported after them, once per damaged block,
    and a ``RAISE`` disposition refuses after delivery. ``observed_bytes`` is
    where the block starts in its volume. The walk did not follow the damaged
    block's next-volume flag, so a set continued past that volume only where a
    member's own header said its data continues.
    """
    for index, offset in sorted(archive.end_block_damaged_volumes.items()):
        if in_set:
            detail = (
                f"the end-of-archive block of volume {index + 1}, at byte "
                f"{offset}, fails its header CRC. Its flags were not used, so "
                f"its next-volume flag was not followed."
            )
        else:
            detail = f"the end-of-archive block at byte {offset} fails its header CRC."
        collector.emit(
            code=DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING,
            message=f"RAR archive is damaged after its last member: {detail}",
            context=ArchiveEofContext(
                archive_name=archive_name,
                format="rar",
                expected_marker="end_of_archive_block",
                expected_bytes=0,
                observed_bytes=offset,
                observed_kind="nonzero",
            ),
            logger=logger,
        )


def emit_trailing_data(
    collector: DiagnosticCollector,
    archive_name: str | None,
    archive: RarArchive,
    in_set: bool,
    program_tail: bool,
) -> None:
    """Report each volume with a non-zero byte after its end-of-archive block.

    ``ARCHIVE_TRAILING_DATA`` with ``expected_marker="zeros_to_eof"``, as after a
    TAR trailer or a 7z next header: a warning by default, refused under
    ``DiagnosticPolicy.STRICT`` (DR-3), once per volume. Zero padding is silent,
    since ``rar`` pads volumes with zeros. ``unrar`` says nothing about these
    bytes; 7-Zip warns "There are data after the end of archive" for any tail,
    zeros included. ``observed_bytes`` counts from the end of that volume's end
    block. Not reported for a lone archive stored as a PE program resource when
    the byte follows that resource (``program_tail``, decided by
    ``RarReader._trailing_in_program``): it is the rest of the program.
    """
    for index, trailing in sorted(archive.trailing_data_volumes.items()):
        if program_tail:
            continue
        offset = trailing.offset
        where = f"volume {index + 1} of the set" if in_set else "RAR archive"
        collector.emit(
            code=DiagnosticCode.ARCHIVE_TRAILING_DATA,
            message=(
                f"{where[0].upper()}{where[1:]} continues past its end-of-archive "
                f"block: a non-zero byte appears {offset} bytes after it. The "
                "listing does not account for it (this file may hold something "
                "appended to the archive)."
            ),
            context=ArchiveEofContext(
                archive_name=archive_name,
                format="rar",
                expected_marker="zeros_to_eof",
                expected_bytes=0,
                observed_bytes=offset,
                observed_kind="nonzero",
            ),
            logger=logger,
        )


def emit_end_block_missing(
    collector: DiagnosticCollector,
    archive_name: str | None,
    archive: RarArchive,
    in_set: bool,
) -> None:
    """Report RAR5 volumes that end without their end-of-archive block.

    RAR5 writers always close a volume with that block, so a walk that reaches
    end of file without it most likely stopped at a cut on a header boundary: the
    bytes list as a shorter, complete-looking archive. Emitted once, after the
    members, the way TAR reports a missing trailer, so the listing still
    completes and a ``RAISE`` disposition refuses it after delivery.
    """
    missing = archive.end_block_missing_volumes
    if not missing:
        return
    if in_set:
        where = "volume(s) " + ", ".join(str(index + 1) for index in missing)
    else:
        where = "the archive"
    collector.emit(
        code=DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING,
        message=(
            f"RAR archive may be truncated: {where} ended without the "
            f"end-of-archive block RAR5 writers always write."
        ),
        context=ArchiveEofContext(
            archive_name=archive_name,
            format="rar",
            expected_marker="end_of_archive_block",
            expected_bytes=0,
            observed_bytes=0,
            observed_kind="absent",
        ),
        logger=logger,
    )


def emit_rar_salvage_unavailable(
    collector: DiagnosticCollector,
    archive_name: str | None,
    salvage_mode: SalvageState,
    why: str,
    *,
    whole: bool = True,
) -> None:
    """Record ``SALVAGE_UNAVAILABLE`` for an archive salvage cannot search, or
    (``whole=False``) for the part of a set it cannot search."""
    if salvage_mode.repeat:
        # A repeat reader: the first reader of this archive recorded it.
        return
    effect = "has no effect" if whole else "has only part of its effect"
    collector.emit(
        code=DiagnosticCode.SALVAGE_UNAVAILABLE,
        message=f"Salvage mode {effect} on this RAR archive: {why}.",
        context=SalvageUnavailableContext(
            archive_name=archive_name,
            format=ArchiveFormat.RAR.display_name,
            # The closest reason: archivey has no search for encrypted headers.
            reason="no_salvage_search",
        ),
        logger=logger,
    )


def emit_member_found(
    collector: DiagnosticCollector,
    archive_name: str | None,
    in_set: bool,
    salvage_mode: SalvageState,
    info: RarMemberInfo,
    found: RarFound,
    member: ArchiveMember,
    index: int,
) -> None:
    """``MEMBER_FOUND_BY_SCAN`` for a member salvage listed past damage."""
    if salvage_mode.repeat:
        # A repeat reader (``SalvageRequest.repeat``): the first reader of this
        # archive flagged the member.
        return
    volume_index = info.volume_index if in_set else None
    where = f"byte {found.offset}"
    if volume_index is not None:
        where += f" of volume {volume_index + 1}"
    if found.method == "next_volume":
        message = (
            f"Salvage listed RAR member {quoted(member.name)} from its header at "
            f"{where}: the walk reached that volume only because salvage read on "
            "past damage in an earlier volume."
        )
        unchecked: tuple[str, ...] = ()
    else:
        check = _FOUND_CHECK_TEXT[found.check]
        message = (
            f"Salvage found RAR member {quoted(member.name)} by a header search, "
            f"at {where}; {check}. Nothing says it belongs at this level of the "
            "archive (it may be a member of an archive stored inside another "
            "member)."
        )
        unchecked = ("position",)
    collector.emit(
        code=DiagnosticCode.MEMBER_FOUND_BY_SCAN,
        message=message,
        context=SalvageScanContext(
            archive_name=archive_name,
            member_name=member.name,
            member_id=index,
            format=ArchiveFormat.RAR.display_name,
            method=found.method,
            offset=found.offset,
            confirmed=found.confirmed,
            unchecked=unchecked,
            volume_index=volume_index,
        ),
        member=member,
        attach_to_member=True,
        logger=integrity_logger,
    )


def report_unchecked_after_damage(
    collector: DiagnosticCollector,
    archive_name: str | None,
    member: ArchiveMember,
    raw: RarMemberInfo,
) -> None:
    """See :meth:`.reader.RarReader._report_member_read`."""
    if raw.after_damaged_header == "unconfirmed":
        raise CorruptionError(
            f"RAR member {quoted(member.name)} has no checksum and follows, in a "
            "solid archive, a member salvage listed from a header nothing "
            "confirms: that header may be a false one, so this member's bytes may "
            "come out wrong.",
            archive_name=archive_name,
            member_name=member.name,
            source_format=ArchiveFormat.RAR,
        )
    if raw.after_damaged_header == "service":
        raise CorruptionError(
            f"RAR member {quoted(member.name)} has no checksum and follows a "
            "damaged service header, or a member whose encryption record is damaged, "
            "in a solid archive: unrar does not decode that header's data, so this "
            "member's bytes would come out wrong.",
            archive_name=archive_name,
            member_name=member.name,
            source_format=ArchiveFormat.RAR,
        )
    collector.emit(
        code=DiagnosticCode.DIGEST_UNVERIFIABLE,
        message=(
            f"RAR member {quoted(member.name)} has no checksum and follows, in a "
            "solid archive, a member listed from a damaged header or found by "
            "salvage past damage, so nothing checks that its bytes decoded right."
        ),
        context=DigestContext(
            archive_name=archive_name,
            member_name=member.name,
            member_id=member.member_id,
            algorithm="",
            reason="after_damaged_header",
        ),
        member=member,
        logger=integrity_logger,
    )
