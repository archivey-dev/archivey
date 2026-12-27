"""The findings a format reader reports about one member while it types it.

A reader meets these while it turns an archive's entry into a member: a timestamp it
cannot represent, a directory or a special file that stores data, a name whose
encoding was guessed or contradicts what the archive declares. Every format reports
them the same way, so the wording and the context of each are here, once.
:class:`MemberReports` holds the two things each report needs from its reader, the
diagnostics collector and the archive's name; a reader calls it as ``self._reports``.

Each report is attached to the member. ``member_id`` is the member's position in the
walk: the reader calls these before the member has its id.
"""

from __future__ import annotations

import logging
from dataclasses import replace

from archivey.diagnostics import DiagnosticCode
from archivey.internal.diagnostic_contexts import (
    DirectoryDataContext,
    MemberTimestampContext,
    NameEncodingContext,
    SpecialFileDataContext,
    raw_name_to_base64,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.logs import backends as logger
from archivey.internal.timestamps import TimestampIssue
from archivey.terminal import quoted
from archivey.types import EXTRA_SPECIAL_FILE_TYPE, ArchiveMember


def _special_file_has_data_report(
    member: ArchiveMember,
) -> tuple[DiagnosticCode, str, SpecialFileDataContext]:
    """The ``MEMBER_SPECIAL_FILE_HAS_DATA`` report for a ``FILE`` whose stored type is
    a device, FIFO or socket (``extra["special_file_type"]`` is set): its code, message
    and context, without the archive name or member id."""
    special = member.extra.get(EXTRA_SPECIAL_FILE_TYPE)
    assert isinstance(special, str)
    size = member.size
    stored = "data" if size is None else f"{size} bytes"
    # "unknown" stands for file-type bits no Unix type uses; the four named
    # kinds read as nouns.
    kind = (
        "an unrecognized file type"
        if special == "unknown"
        else f"a {special.replace('_', ' ')}"
    )
    return (
        DiagnosticCode.MEMBER_SPECIAL_FILE_HAS_DATA,
        (
            f"Member {quoted(member.name)} is listed as a file: the archive marks it "
            f"as {kind} and stores {stored} for it."
        ),
        SpecialFileDataContext(
            member_name=member.name, special_file_type=special, size=size
        ),
    )


class MemberReports:
    """Reports about a member, for the reader that owns ``collector``."""

    def __init__(self, collector: DiagnosticCollector, archive_name: str | None):
        self._collector = collector
        self._archive_name = archive_name

    def timestamp_invalid(
        self,
        member: ArchiveMember,
        member_id: int,
        issue: TimestampIssue,
        *,
        log: logging.Logger | None = logger,
    ) -> None:
        """Report one ``MEMBER_TIMESTAMP_INVALID`` finding, attached to ``member``.

        ``member_id`` is the walk position, as for
        ``BaseArchiveReader._emit_link_target_unavailable``: backends call this while
        typing the member. ``log=None`` uses the collector's own logger.
        """
        self._collector.emit(
            code=DiagnosticCode.MEMBER_TIMESTAMP_INVALID,
            message=issue.message,
            context=MemberTimestampContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                field=issue.field,
                source=issue.source,
                value_repr=issue.value_repr,
            ),
            member=member,
            attach_to_member=True,
            logger=log,
        )

    def directory_data_ignored(self, member: ArchiveMember, member_id: int) -> None:
        """Report one ``MEMBER_DATA_IGNORED`` finding, attached to ``member``.

        ``member`` is a ``DIRECTORY`` whose header declares a non-zero size, or whose
        body is larger than an empty one (a declared size of 0 over real bytes; the
        backend decides what an empty body takes, since the Java ``jar`` tool deflates
        one for every directory it writes). No format gives a directory entry content,
        and every official tool creates the directory and drops the bytes silently;
        archivey does the same on extraction but says so (DR-3). A declared size opens
        through ``open()``, and gets a stream from ``stream_members()``, where the
        backend can decode the body (RAR delivers stored data only); a declared size
        of 0 has nothing to read in either.
        """
        assert member.size or member.compressed_size, (
            "only a directory with a body is reported"
        )
        if member.size:
            what = f"declares {member.size} bytes of data"
            reach = "open() and stream_members() deliver them where they can be decoded"
        else:
            what = f"declares no data but stores a {member.compressed_size}-byte body"
            reach = "a declared size of 0 leaves nothing to read"
        self._collector.emit(
            code=DiagnosticCode.MEMBER_DATA_IGNORED,
            message=(
                f"Directory {quoted(member.name)} {what}; extraction creates the "
                f"directory and does not write them ({reach})."
            ),
            context=DirectoryDataContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                size=member.size or 0,
                compressed_size=member.compressed_size,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def special_file_has_data(
        self, member: ArchiveMember, member_id: int | None
    ) -> None:
        """Report ``MEMBER_SPECIAL_FILE_HAS_DATA`` for a ``FILE`` whose stored type is a
        device, FIFO or socket (``extra["special_file_type"]`` is set), attached to
        ``member``. ``member_id`` is the walk position, as for
        :meth:`timestamp_invalid`, or ``None`` when neither the caller nor the
        member has one (a re-type in ``BaseArchiveReader._apply_reparse_data``)."""
        code, message, context = _special_file_has_data_report(member)
        self._collector.emit(
            code=code,
            message=message,
            context=replace(
                context, archive_name=self._archive_name, member_id=member_id
            ),
            member=member,
            attach_to_member=True,
        )

    def name_fallback_encoding(
        self,
        member: ArchiveMember,
        member_id: int,
        *,
        codec: str,
        format_label: str,
        why: str = "is not valid UTF-8 and declares no encoding its bytes fit",
    ) -> None:
        """Report one ``MEMBER_NAME_FALLBACK_ENCODING`` finding, attached to ``member``:
        its name declares no encoding usable for its bytes and is not valid UTF-8, so
        ``codec`` (the caller's ``fallback_encoding``, a guess, the format's own
        fallback, or ``"surrogateescape"``) decoded it, and a different fallback could
        change it. ``why`` says why the name reached the fallback, for the message.
        ``member_id`` is the walk position, as for :meth:`timestamp_invalid`.
        """
        how = (
            "with surrogate escapes"
            if codec == "surrogateescape"
            else f"with the fallback encoding {codec!r}"
        )
        self._collector.emit(
            code=DiagnosticCode.MEMBER_NAME_FALLBACK_ENCODING,
            message=(
                f"{format_label} member name {why}; decoded {how}, so a different "
                f"fallback_encoding could change it: {quoted(member.name)}"
            ),
            context=NameEncodingContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                raw_name_base64=raw_name_to_base64(member.raw_name),
                fallback_encoding=codec,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )
        member.name_encoding = codec
        member._name_fallback_reported = True

    def name_encoding_mismatch(
        self,
        member: ArchiveMember,
        member_id: int,
        *,
        codec: str,
        declared: str = "ZIP member name has its UTF-8 flag set",
        how: str | None = None,
    ) -> None:
        """Report ``MEMBER_NAME_ENCODING_MISMATCH`` on ``member``: the archive declares
        its name UTF-8 (by default, a set ZIP UTF-8 flag), its bytes are not valid
        UTF-8, and ``codec`` decoded it. ``declared`` and ``how`` word the message;
        ``how`` defaults to ZIP's decode as an unflagged name. ``member_id`` is the walk
        position."""
        if how is None:
            how = f"decoded as an unflagged name with {codec!r}"
        self._collector.emit(
            code=DiagnosticCode.MEMBER_NAME_ENCODING_MISMATCH,
            message=(
                f"{declared}, but its bytes are not UTF-8; {how}: {quoted(member.name)}"
            ),
            context=NameEncodingContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                raw_name_base64=raw_name_to_base64(member.raw_name),
                fallback_encoding=codec,
                declared_encoding="utf-8",
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )
