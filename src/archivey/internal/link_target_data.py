"""Reading a link's target from member data: the size cap, and Windows reparse buffers.

ZIP and 7z store a symlink's target as the member's data, and a Windows reparse point's
buffer the same way. The functions here are the parts of that which need no reader:
how many bytes such a read may take, and what a reparse buffer says about a member.
A finding is reported through the reader's :class:`MemberReports`. The read itself,
and the lock it runs under, stay on ``BaseArchiveReader`` (``_read_link_target_data``,
``_link_target_from_data``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from archivey.internal.streams.streamtools import ReadableStream, read_exact
from archivey.internal.windows_reparse import (
    REPARSE_HEADER_BYTES,
    parse_reparse_data,
    reparse_payload_length,
)
from archivey.terminal import quoted
from archivey.types import (
    EXTRA_IS_JUNCTION,
    EXTRA_SPECIAL_FILE_TYPE,
    ArchiveMember,
    MemberType,
)

if TYPE_CHECKING:
    from archivey.internal.member_reports import MemberReports

MAX_LINK_TARGET_BYTES = 4096
"""Longest symlink target, in stored bytes, that a reader accepts from member data.

ZIP, 7z and RAR4 store a symlink's target as the member's *data*, which can be
compressed, so without a bound a few hundred KiB of archive decode to gigabytes inside
``members()``. A target is a path: ``PATH_MAX`` is 4096 on Linux and 1024 on macOS, so
no symlink a POSIX system wrote is longer. A longer one is treated as corrupt or
malicious — left unset with a ``SYMLINK_TARGET_UNAVAILABLE`` diagnostic, never
truncated, since a shortened path would point somewhere the archive did not say.

On Windows the number is a policy, not a consequence of ``PATH_MAX``: an extended-length
path runs to 32 767 UTF-16 units, so a genuine Windows symlink could carry a longer
target, and the same cap applied to a reparse buffer's target refuses it. That is
deliberate. The maintainer's ruling is about target length whatever format carries it —
a target over 4096 bytes is rejected as corrupt or malicious — so it is not a bug on
Windows input.

Targets stored in a header (TAR's ``linkname``, RAR5's redirection record, Rock Ridge)
are not read through this cap: the header parser has already allocated them, and
``ListingLimits.max_metadata_bytes`` weighs them at registration.
"""


def link_target_length(target: str) -> int:
    """The length in bytes of a symlink target held as text: its ``size``, where the
    format keeps the target in a header and not as data (member-model.md §Data fields).

    UTF-8, with a byte that was not UTF-8 when stored (kept as a lone low surrogate by
    ``surrogateescape``) counted as the one byte it was. A target that holds any other
    lone surrogate (a UTF-16 name with half a pair) has no such byte behind it, so its
    surrogates count as the three bytes each takes when written out.
    """
    try:
        return len(target.encode("utf-8", "surrogateescape"))
    except UnicodeEncodeError:
        return len(target.encode("utf-8", "surrogatepass"))


def link_data_refused_by_size(member: ArchiveMember, *, is_reparse_point: bool) -> bool:
    """Whether ``_read_link_target_data`` refuses ``member`` without opening it."""
    declared = member.size
    return (
        not is_reparse_point
        and declared is not None
        and declared > MAX_LINK_TARGET_BYTES
    )


def read_bounded_link_data(stream: ReadableStream, *, is_reparse_point: bool) -> bytes:
    """The bytes ``_read_link_target_data`` reads from an opened link member.

    Split out so a backend that reads a link's bytes ahead of its resolution (7z,
    from a shared folder decode) reads exactly what a direct read would, and the
    later resolution over those bytes answers the same.
    """
    if is_reparse_point:
        header = read_exact(stream, REPARSE_HEADER_BYTES)
        return header + read_exact(stream, reparse_payload_length(header) + 1)
    return read_exact(stream, MAX_LINK_TARGET_BYTES + 1)


def settle_empty_reparse_point(
    reports: MemberReports,
    member: ArchiveMember,
    *,
    reparse_fallback: MemberType | None,
    member_id: int,
) -> None:
    """Settle, while it is typed, a reparse point the writer stored no data for."""
    if reparse_fallback is not None and member.size == 0:
        # A writer that stores no data for a reparse point has recorded no target
        # for it, and that is knowable from the header alone — no read, and so no
        # dependence on this being a seekable pass. Deciding it here rather than in
        # the link-target hook is what makes streaming agree: under
        # `read_link_targets=False` that hook runs only when extraction reads the
        # link, and a RAR pass runs it at EOF, after extraction has already decided
        # what to do with the member, which left a 7-Zip junction raising instead
        # of taking the recorded outcome. Here it needs no read at all.
        apply_reparse_data(
            reports, member, b"", fallback_type=reparse_fallback, member_id=member_id
        )


def apply_reparse_data(
    reports: MemberReports,
    member: ArchiveMember,
    data: bytes,
    *,
    fallback_type: MemberType,
    member_id: int | None = None,
) -> None:
    """Set ``link_target`` (and ``is_junction``) from a Windows reparse buffer.

    This answers the target question outright — it either produces a target or
    records that the archive holds none — so it marks the lookup done. A backend
    that already has the buffer, or already knows there is none, can therefore call
    it while the member is being typed, and ``_resolve_link_target`` will not run
    the hook again later. That matters wherever the hook runs late: at EOF in a
    RAR pass, or under ``read_link_targets=False`` only when the link is read, after
    extraction has decided what to do with the member. A ZIP or 7z pass under the
    default runs it when it reaches the member. When a report raises, the lookup is
    not done and the member keeps the type it was listed with, so a later lookup
    answers the same and raises again.

    The reparse tag that separates a junction from a symlink is the first field of
    that buffer, and the buffer is the member's *data*, so this is the same
    listing-from-data path a symlink target already takes — see
    :mod:`archivey.internal.windows_reparse`.

    The attribute bit that gets a member here says it *was* a reparse point on the
    source filesystem. It does not promise the archive carries the buffer, and it
    does not promise the tag named a link at all — Windows sets the same bit for
    deduplication stubs, cloud placeholders and WSL entries, whose data is ordinary
    content. So a member whose data is present but is not a link buffer goes back to
    ``fallback_type`` and keeps that content: the bytes are what we know, the link
    type is what we inferred, and discarding the former for the latter would cost
    the caller a readable member.

    That trade only pays when ``fallback_type`` is a FILE. Re-typing to DIRECTORY buys
    nothing and costs twice over:
    :meth:`ArchiveReader.open <archivey.reader.ArchiveReader.open>` refuses a directory,
    so the data this exists to preserve becomes unreachable anyway, and the entry has
    already lost the trailing slash that made it a directory in the first place (the
    backend suppresses that rename's diagnostic because a *link* stored with the
    directory convention is the format's own spelling). A directory-shaped entry
    therefore stays a targetless link, which is what the archive said it was.

    A member with no data at all has nothing to reinterpret and stays a link with no
    target. That is the case every Windows archiver actually produces for a junction:
    7-Zip writes no data for the directory reparse point that every junction is, so
    the target and the tag are both simply gone, and a member whose target we
    invented would be worse than one that says it has none.
    """
    listed_as = member.type
    try:
        _apply_parsed_reparse_data(
            reports, member, data, fallback_type=fallback_type, member_id=member_id
        )
    except BaseException:
        member.type = listed_as
        raise
    member._link_target_resolved = True


def _apply_parsed_reparse_data(
    reports: MemberReports,
    member: ArchiveMember,
    data: bytes,
    *,
    fallback_type: MemberType,
    member_id: int | None,
) -> None:
    """What :func:`apply_reparse_data` sets and reports, before the lookup is
    marked done."""
    parsed = parse_reparse_data(data)
    if parsed is not None and parsed.is_junction:
        # The tag is the buffer's first field, so a junction is established as soon
        # as the buffer parses — independently of whether a target came out of it.
        member.extra[EXTRA_IS_JUNCTION] = True
    if parsed is not None and parsed.target:
        # Held to the same cap as a plain target. Measured in UTF-8, the form every
        # other data-stored target arrives in, since the buffer's UTF-16 byte count
        # is not what a POSIX path limit is written against.
        encoded_size = len(parsed.target.encode("utf-8", errors="surrogatepass"))
        if encoded_size > MAX_LINK_TARGET_BYTES:
            reports.link_target_too_long(member, member_id=member_id)
            return
        member.link_target = parsed.target
        return

    # `data` may be only the prefix `_read_link_target_data` read, so the message
    # names the size the archive declares for the member instead. Without one, all
    # it can say is that there are at least this many bytes.
    data_size = str(member.size) if member.size is not None else f"at least {len(data)}"
    if parsed is None and data and fallback_type is not MemberType.DIRECTORY:
        member.type = fallback_type
        if fallback_type is MemberType.FILE and EXTRA_SPECIAL_FILE_TYPE in member.extra:
            # The entry's mode named a device, FIFO or socket and it was typed a
            # link provisionally, so the backend's own emit (gated on FILE while
            # the member is typed) did not run. It is a data-bearing FILE from
            # here, and every one of those reports the advisory with the key.
            reports.special_file_has_data(
                member,
                member_id if member_id is not None else member._member_id,
            )
        reason = "reparse_data_unrecognized"
        message = (
            f"{quoted(member.name)} is flagged as a Windows reparse point, but its "
            f"{data_size} bytes of data are not a symlink or junction buffer; "
            f"presenting it as a {fallback_type.value} with that data as its content."
        )
    elif parsed is None and data:
        reason = "reparse_data_unrecognized"
        message = (
            f"{quoted(member.name)} is flagged as a Windows reparse point, but its "
            f"{data_size} bytes of data are not a symlink or junction buffer; "
            f"it is stored as a directory, whose content is not readable either "
            f"way, so it stays a link with no target."
        )
    else:
        if not data:
            detail = "the writer stored no reparse data for it"
            reason = "reparse_data_absent"
        else:
            detail = "its reparse data names no target"
            reason = "reparse_data_nameless"
        message = (
            f"Cannot read the link target of {quoted(member.name)}: {detail}; "
            f"leaving link_target unset."
        )
    # Every branch above is the archive recording no target: no data, a buffer that
    # names nothing, or bytes that are not a link buffer at all. None of them is a
    # target this reader merely failed to reach.
    reports.link_target_unavailable(
        member,
        reason=reason,
        message=message,
        target_in_archive=False,
        member_id=member_id,
    )
