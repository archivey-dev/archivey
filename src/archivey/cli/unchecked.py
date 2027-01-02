"""The files that ``--salvage`` read whole, but that may have wrong contents.

A gzip stream has one checksum, at its end, and deflate often goes on decoding after
damage without an error. A TAR has no checksum of a file's data. So a ``.tar.gz``
damaged in the middle gives files with wrong bytes, and nothing fails for them.
"""

from __future__ import annotations

from collections.abc import Container
from typing import NamedTuple, TextIO

from archivey.cli.common import FOUND_CODES
from archivey.cli.format import escape_member_name
from archivey.diagnostics import Diagnostic, DiagnosticCode
from archivey.exceptions import StreamChecksumError, TruncatedError
from archivey.reader import ForwardArchiveReader
from archivey.types import ArchiveMember, StreamFormat, Verification

_HEADER_CODES = frozenset(
    {DiagnosticCode.MEMBER_HEADER_AMBIGUOUS, DiagnosticCode.MEMBER_HEADER_DAMAGED}
)


class DamageNotes:
    """What the diagnostics of a pass say about where the damage is. Give :meth:`note`
    every record of the reader's ``on_diagnostic``."""

    def __init__(self) -> None:
        #: The ids of the members that a search found first, after bytes that hold no
        #: header. The members before such a seam do not join up with those after it.
        self.seams: set[int] = set()
        #: Whether the walk ended at such bytes.
        self.ends_at_seam = False
        #: The ids of the members whose header was read, but is not as tools write it.
        self.odd_headers: set[int] = set()
        #: Whether the archive goes on after its end marker, which damage can have made.
        self.trailing_data = False

    def note(self, diagnostic: Diagnostic) -> None:
        code, context = diagnostic.code, diagnostic.context
        if code is DiagnosticCode.ARCHIVE_REGION_SKIPPED:
            fields = context.to_dict()
            # A layer that failed to decode says so itself, and a new segment after it
            # starts a new walk. Here the bytes decoded, and are not what belongs there.
            if fields["layer"] != "archive" and fields["segment"] is None:
                self.ends_at_seam = True
        elif code is DiagnosticCode.ARCHIVE_TRAILING_DATA:
            # Bytes after the compressed stream come after its checksum, which passed.
            if context.to_dict()["expected_marker"] != "end_of_stream":
                self.trailing_data = True
        elif context.member_id is None:
            return
        elif code in _HEADER_CODES:
            self.odd_headers.add(context.member_id)
        elif code in FOUND_CODES and self.ends_at_seam:
            self.seams.add(context.member_id)
            self.ends_at_seam = False


class UncheckedMembers(NamedTuple):
    """``located`` is false when nothing says where the damage is: then ``members`` is
    every file that no checksum confirmed, and most of them are probably right."""

    members: list[ArchiveMember]
    located: bool


def _was_read(member: ArchiveMember) -> bool:
    return member.is_file and member.verified >= Verification.LENGTH


def unchecked_members(
    reader: ForwardArchiveReader,
    found: Container[int],
    notes: DamageNotes,
    *,
    failed: bool,
) -> UncheckedMembers:
    """The files that a pass read whole, and that damage may have changed.

    ``reader`` has ended its pass, ``found`` holds the ids of the members that salvage
    found, ``notes`` saw the diagnostics of the pass, and ``failed`` says whether the
    read of some member failed.

    A file counts when a checksum covers it and has not confirmed it. In an archive that
    is compressed as a whole, one that no checksum covers counts too: damage there
    changes what the decoder gives for the bytes after it. Of those files, the ones
    before the damage are right. The damage is no later than the first member that
    the search found, or the end of the walk, and only the member just before that can
    hold it (the code below has two exceptions). An archive that is only cut short
    gives the right bytes up to the cut. When the walk reached the end and the checksum
    there failed, or damage can have made the end marker that the walk stopped at, the
    damage can be anywhere.

    Wrong bytes can also show later than in the next header. That takes damage as small
    as one bit, and is rare. Nothing tells those files from the ones before the damage.
    """
    listing = reader.members_report_if_available()
    if listing is None:
        return UncheckedMembers([], True)
    compressed = reader.format.stream != StreamFormat.UNCOMPRESSED
    members = list(listing)
    first_found = next(
        (i for i, member in enumerate(members) if member.member_id in found), None
    )
    unconfirmed = {
        i: member
        for i, member in enumerate(members)
        if member.is_file
        and member.size != 0
        and member.verified is Verification.LENGTH
        and (compressed or member.verifiable is Verification.CHECKSUM)
    }
    error = listing.error
    if isinstance(error, StreamChecksumError) or (error is None and failed):
        # With no error the check covers several members of a 7z and failed for the
        # last.
        return UncheckedMembers(list(unconfirmed.values()), False)
    ends_early = error is None and compressed and notes.trailing_data
    if not ends_early and (
        error is None or (first_found is None and isinstance(error, TruncatedError))
    ):
        return UncheckedMembers([], True)

    doubted: set[int] = set()
    # In a stream of several parts with a checksum each, a whole part can be missing,
    # doubled or out of place, and every part passes. Then the file right before a seam
    # has wrong bytes, whatever its checksums say.
    if compressed:
        seams = [
            i for i, member in enumerate(members) if member.member_id in notes.seams
        ]
        if notes.ends_at_seam or ends_early:
            seams.append(len(members))
        doubted.update(
            i - 1
            for i in seams
            if i and members[i - 1].size != 0 and _was_read(members[i - 1])
        )
    if ends_early:
        located = not unconfirmed
        doubted.update(unconfirmed)
    else:
        located = True
        # Of the members before the first one found, only the last can hold the damage,
        # or the one before a damaged header that was read all the same: a TAR header's
        # checksum is a plain sum. When the first header is odd too, the tool that made
        # the archive writes them so.
        start = len(members) if first_found is None else first_found
        odd = [
            i
            for i, member in enumerate(members[:start])
            if member.member_id in notes.odd_headers
        ]
        if compressed and odd and odd[0] > 0:
            start = odd[0]
            doubted.update(
                i
                for i in odd
                if members[i].verified is Verification.LENGTH and _was_read(members[i])
            )
        doubted.update(i for i in unconfirmed if i >= start - 1)
    return UncheckedMembers([members[i] for i in sorted(doubted)], located)


def warn_unchecked(unchecked: UncheckedMembers, *, err: TextIO) -> None:
    """Name the files that were read whole and may have wrong contents. A dry run reads
    them too, and names those that an extraction would write."""
    count = len(unchecked.members)
    if not count:
        return
    if not unchecked.located:
        files = "the one file" if count == 1 else f"any of {count} files"
        print(
            f"warning: {files} may have wrong contents: no checksum confirms them, "
            f"and nothing says where the damage is",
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
        f"wrong contents",
        file=err,
    )
