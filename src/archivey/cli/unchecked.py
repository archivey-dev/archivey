"""The files that ``--salvage`` read whole, but that may have wrong contents.

A gzip stream has one checksum, at its end, and deflate often goes on decoding after
damage without an error. A TAR has no checksum of a file's data. So a ``.tar.gz``
damaged in the middle gives files with wrong bytes, and nothing fails for them.
"""

from __future__ import annotations

from collections.abc import Container
from typing import NamedTuple, TextIO

from archivey.cli.format import escape_member_name
from archivey.exceptions import StreamChecksumError, TruncatedError
from archivey.reader import ForwardArchiveReader
from archivey.types import ArchiveMember, StreamFormat, Verification


class UncheckedMembers(NamedTuple):
    """``located`` is false when nothing says where the damage is: then ``members`` is
    every file that no checksum confirmed, and most of them are probably right."""

    members: list[ArchiveMember]
    located: bool


def unchecked_members(
    reader: ForwardArchiveReader, found: Container[int], *, failed: bool
) -> UncheckedMembers:
    """The files that a pass read whole, and that damage may have changed.

    ``reader`` has ended its pass, ``found`` holds the ids of the members that salvage
    found, and ``failed`` says whether the read of some member failed.

    A file counts when a checksum covers it and has not confirmed it. In an archive that
    is compressed as a whole, one that no checksum covers counts too: damage there
    changes what the decoder gives for the bytes after it. Of those files, the ones
    before the damage are right. The damage is no later than the first member that
    the search found, or the end of the walk, and only the member just before that can
    hold it. An archive that is only cut short gives the right bytes up to the cut. When
    the walk reached the end and the checksum there failed, the damage can be anywhere.

    Wrong bytes can also show later than in the next header. That takes damage as small
    as one bit, and is rare. Nothing tells those files from the ones before the damage.
    """
    listing = reader.members_report_if_available()
    if listing is None:
        return UncheckedMembers([], True)
    compressed = reader.format.stream != StreamFormat.UNCOMPRESSED
    before: list[ArchiveMember] = []
    after: list[ArchiveMember] = []
    any_found = last_counts = False
    for member in listing:
        any_found = any_found or member.member_id in found
        counts = (
            member.is_file
            and member.size != 0
            and member.verified is Verification.LENGTH
            and (compressed or member.verifiable is Verification.CHECKSUM)
        )
        if counts:
            (after if any_found else before).append(member)
        if not any_found:
            last_counts = counts
    error = listing.error
    if isinstance(error, StreamChecksumError) or (error is None and failed):
        # With no error the check covers several members of a 7z and failed for the
        # last.
        return UncheckedMembers(before + after, False)
    if error is None or (not any_found and isinstance(error, TruncatedError)):
        return UncheckedMembers([], True)
    # ``before[-1]`` can be an earlier file than the one just before the damage: that one
    # may be a folder or a link, or not have been read.
    return UncheckedMembers((before[-1:] if last_counts else []) + after, True)


def warn_unchecked(unchecked: UncheckedMembers, *, err: TextIO) -> None:
    """Name the files that were read whole and may have wrong contents. A dry run reads
    them too, and names those that an extraction would write."""
    count = len(unchecked.members)
    if not count:
        return
    if not unchecked.located:
        files = "the one file" if count == 1 else f"any of {count} files"
        print(
            f"warning: {files} may have wrong contents: the checksum over all of them "
            f"failed, and it doesn't say where the damage is",
            file=err,
        )
        return
    for member in unchecked.members:
        print(
            f"warning: may have wrong contents: {escape_member_name(member.name)}",
            file=err,
        )
    print(
        f"{count} {'file' if count == 1 else 'files'} near or past the damage may have "
        f"wrong contents: no checksum confirms them",
        file=err,
    )
