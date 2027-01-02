"""The findings a format reader reports about one member while it types it.

A reader meets these while it turns an archive's entry into a member: a timestamp it
cannot represent, a directory or a special file that stores data, a name whose
encoding was guessed or contradicts what the archive declares, a link whose target could
not be read. Every format reports them the same way, so the wording and the context of
each are here, once. :class:`MemberReports` holds the two things each report needs from
its reader, the diagnostics collector and the archive's name; a reader calls it as
``self._reports``.

Each report is attached to the member. ``member_id`` is the member's position in the
walk: the reader calls these before the member has its id.
"""

from __future__ import annotations

from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import EncryptionError
from archivey.internal.diagnostic_contexts import (
    DirectoryDataContext,
    MemberTimestampContext,
    NameEncodingContext,
    SpecialFileDataContext,
    SymlinkTargetContext,
    raw_name_to_base64,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.link_target_data import MAX_LINK_TARGET_BYTES
from archivey.internal.logs import backends as logger
from archivey.internal.password import is_unverified_data_error
from archivey.internal.timestamps import TimestampIssue
from archivey.terminal import quoted
from archivey.types import EXTRA_SPECIAL_FILE_TYPE, ArchiveMember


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
    ) -> None:
        """Report one ``MEMBER_TIMESTAMP_INVALID`` finding, attached to ``member``.

        ``member_id`` is the walk position, as for
        ``link_target_unavailable``: backends call this while
        typing the member.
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
            logger=logger,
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
        member has one (a re-type in ``link_target_data.apply_reparse_data``)."""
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
        self._collector.emit(
            code=DiagnosticCode.MEMBER_SPECIAL_FILE_HAS_DATA,
            message=(
                f"Member {quoted(member.name)} is listed as a file: the archive marks "
                f"it as {kind} and stores {stored} for it."
            ),
            context=SpecialFileDataContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                special_file_type=special,
                size=size,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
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

    def link_target_unavailable(
        self,
        member: ArchiveMember,
        *,
        reason: str,
        message: str,
        target_in_archive: bool,
        member_id: int | None = None,
    ) -> None:
        """Report that a link's target could not be read, and why.

        Every path that *looks* for a link's target and leaves ``link_target`` unset
        goes through here. That is the whole guarantee ``dev-docs/topics/extraction.md``
        and ``docs/extracting.md`` make about the ``LINK_TARGET_UNAVAILABLE`` outcome:
        it says only that extraction wrote nothing, so the *reason* has to reach the
        caller on the diagnostics channel, and ``SYMLINK_TARGET_UNAVAILABLE`` is in
        ``ARCHIVE_INTEGRITY_CODES`` so a strict policy refuses the archive outright.
        A backend that returns quietly instead makes that guarantee false.

        One path leaves the target unset without looking and does not come here:
        ``ArchiveyConfig.read_link_targets=False``, under which listing and a pass
        skip data-stored targets (``_finalize_links``). Nothing was read and nothing
        failed, and an integrity code there would have a strict policy refuse an
        archive over a setting the caller chose. A read the caller then asks for
        (``extract_all`` on an accepted link, ``open()`` following one) does look, and
        reports here like any other. Likewise a ZIP read from a pipe says nothing of a
        link whose data went past unread (``ZipPipeReader._link_data``).

        ``target_in_archive`` says whether the archive carries a target this reader
        could not reach — compressed, split across volumes, encrypted — as against
        recording none at all. Extraction turns the first into a per-member failure and
        only the second into ``LINK_TARGET_UNAVAILABLE``, because a member the archive
        describes in full must not go missing from the output under a status that reads
        as success. The caller decides it because the caller is the only place that
        knows; inferring it downstream from "the lookup finished" is what this
        parameter replaced.

        ``member_id`` is for a backend calling this while the member is still being
        *typed*, before ``BaseArchiveReader._register_member`` has stamped it: the
        member's position in the walk, which is the id registration will stamp, so the
        report names the member the caller will see.
        """
        member._link_target_absent = not target_in_archive
        self._collector.emit(
            code=DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE,
            message=message,
            context=SymlinkTargetContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member._member_id
                if member._member_id is not None
                else member_id,
                reason=reason,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def link_target_too_long(
        self, member: ArchiveMember, *, member_id: int | None = None
    ) -> None:
        """Report a data-stored link target over :data:`MAX_LINK_TARGET_BYTES`.

        The archive does carry a target, so ``target_in_archive`` is true: extraction
        fails the member rather than reporting it as a link the archive left empty, and
        ``SYMLINK_TARGET_UNAVAILABLE`` being an integrity code makes a strict policy
        refuse the whole archive.
        """
        self.link_target_unavailable(
            member,
            reason="target_too_long",
            message=(
                f"The symlink target of {quoted(member.name)} is longer than "
                f"{MAX_LINK_TARGET_BYTES} bytes; treating it as corrupt and leaving "
                f"link_target unset."
            ),
            target_in_archive=True,
            member_id=member_id,
        )


def locked_link_target_report(
    member: ArchiveMember, exc: EncryptionError
) -> tuple[str, str]:
    """The ``(reason, message)`` for a link target its encryption kept unread."""
    if is_unverified_data_error(exc):
        # Nothing confirmed the password before the data failed its check: a wrong
        # password or a damaged member, and nothing here can say which.
        return "password_or_damage", (
            f"The symlink target of {quoted(member.name)} failed its integrity "
            f"check; the password may be wrong or the member may be corrupt. "
            f"Leaving link_target unset."
        )
    return "password_required", (
        f"Cannot read the symlink target of {quoted(member.name)} without the "
        f"correct password; leaving link_target unset."
    )
