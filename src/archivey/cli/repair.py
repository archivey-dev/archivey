"""``convert --salvage``: which members of a damaged archive go into the new one.

The archive is read twice. The first pass, here, reads every selected member and writes
nothing. Only after it is it known which members can be read whole, and which of those
may be wrong: that depends on how the whole walk ended
(:func:`~archivey.cli.unchecked.unchecked_members`). The second pass writes the rest.
"""

from __future__ import annotations

from collections.abc import Container
from typing import NamedTuple, TextIO

from archivey.cli.common import DAMAGE_CODES
from archivey.cli.errors import CliError
from archivey.cli.filters import MemberSelection
from archivey.cli.format import escape_member_name, format_error_detail
from archivey.cli.unchecked import unchecked_members, warn_unchecked
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    DiagnosticRaisedError,
    ResourceLimitError,
)
from archivey.reader import ArchiveReader, ArchiveStream
from archivey.types import ArchiveMember, MemberType

_PIECE = 1 << 20


class RepairPlan(NamedTuple):
    """What the first pass found."""

    keep: frozenset[int]
    #: Whether the archive is damaged and no file is kept: a new archive of folders
    #: alone would look like a repaired one.
    nothing_left: bool
    #: The damage that ended the walk over the archive.
    error: CorruptionError | None
    #: Whether a diagnostic says that the archive is damaged, though nothing failed,
    #: such as a TAR without its end marker.
    has_signs: bool
    damaged: int
    unchecked: int
    #: Older copies of a name that also has a current copy, kept or not.
    older: int
    #: Whether some members that are kept may be wrong.
    keeps_unchecked: bool

    def keeps(self, member: ArchiveMember) -> bool:
        return member.member_id in self.keep

    @property
    def is_clean(self) -> bool:
        return not (
            self.error
            or self.has_signs
            or self.damaged
            or self.unchecked
            or self.keeps_unchecked
        )

    def summary(self, written: int) -> str:
        """What the new archive holds, for the command's last line."""
        parts = [f"wrote {written} {'member' if written == 1 else 'members'}"]
        if self.damaged:
            parts.append(f"left out {self.damaged} damaged")
        if self.unchecked:
            parts.append(f"left out {self.unchecked} that may be wrong")
        if self.older:
            parts.append(
                f"left out {self.older} older "
                f"{'copy' if self.older == 1 else 'copies'} of a file"
            )
        return ", ".join(parts)


class _Reads:
    """Reads members to their end, and keeps what failed."""

    def __init__(self, most: int | None) -> None:
        self._most = most
        self._bytes = 0
        self.failed: dict[int, ArchiveyError] = {}

    def read(self, member: ArchiveMember, stream: ArchiveStream) -> None:
        try:
            while piece := stream.read(_PIECE):
                self._bytes += len(piece)
                if self._most is not None and self._bytes > self._most:
                    raise CliError(
                        f"The members hold more than {self._most} bytes together. "
                        f"Pass --max-size to allow more."
                    )
        except (DiagnosticRaisedError, ResourceLimitError):
            raise
        except ArchiveyError as exc:
            self.failed[member.member_id] = exc


def holds_file(member: ArchiveMember) -> bool:
    """Whether the new archive gets a file for ``member``. A hard link whose target was
    not found has no data to write."""
    return member.is_file or (
        member.type is MemberType.HARDLINK and member.link_target_member is not None
    )


def plan_repair(
    reader: ArchiveReader,
    found: Container[int],
    bad_headers: Container[int],
    *,
    selection: MemberSelection,
    most_bytes: int | None,
    keep_unchecked: bool,
    err: TextIO,
) -> RepairPlan:
    """Read every selected member, and say what is left out and why.

    The reader's ``on_diagnostic`` fills ``found``, with what salvage found, and
    ``bad_headers``, with the members whose header failed its checksum
    (``MEMBER_HEADER_DAMAGED``), as the members are read.
    """
    reads = _Reads(most_bytes)
    selected: set[int] = set()
    read: set[int] = set()
    links: list[ArchiveMember] = []
    error: CorruptionError | None = None
    try:
        for member, stream in reader.stream_members(selection.predicate):
            selected.add(member.member_id)
            if stream is not None:
                read.add(member.member_id)
                reads.read(member, stream)
            elif member.type is MemberType.HARDLINK:
                links.append(member)
    except CorruptionError as exc:
        error = exc
    for link in links:
        target = link.link_target_member
        # The patterns left the target out, so the link's copy of its data is the one
        # that is written.
        if target is not None and target.member_id not in read:
            read.add(target.member_id)
            try:
                with reader.open(link) as stream:
                    reads.read(target, stream)
            except ArchiveyError as exc:
                reads.failed[target.member_id] = exc

    listing = reader.members_report()
    # Another failure, such as a method archivey can't decode, is no sign of damage.
    unchecked = unchecked_members(
        reader,
        found,
        failed=any(isinstance(e, CorruptionError) for e in reads.failed.values()),
    )
    doubted = {member.member_id for member in unchecked.members}
    if error is not None:
        print(f"archivey: {format_error_detail(error)}", file=err)
    if keep_unchecked:
        warn_unchecked(unchecked, err=err)

    current = {member.name for member in listing if member.is_current}
    keep: list[ArchiveMember] = []
    damaged = left_unchecked = left_unlocated = older = 0
    may_be_wrong = False
    for member in listing:
        if member.member_id not in selected:
            continue
        data = member
        if member.type is MemberType.HARDLINK and member.link_target_member is not None:
            data = member.link_target_member
        name = escape_member_name(member.name)
        failure = reads.failed.get(member.member_id) or reads.failed.get(data.member_id)
        if failure is not None:
            damaged += 1
            print(f"warning: left out {name}: {format_error_detail(failure)}", file=err)
            continue
        if (
            member.member_id in found
            and not member.is_current
            and member.name in current
        ):
            older += 1
            print(
                f"warning: left out an older copy of {name}, which salvage found",
                file=err,
            )
            continue
        bad_header = member.member_id in bad_headers or data.member_id in bad_headers
        if bad_header or data.member_id in doubted:
            if keep_unchecked:
                may_be_wrong = True
            else:
                left_unchecked += 1
                if bad_header:
                    print(
                        f"warning: left out {name}: its header failed its checksum, "
                        f"so its name or type may be wrong",
                        file=err,
                    )
                elif unchecked.located:
                    print(
                        f"warning: left out {name}: it may have wrong contents, "
                        f"because it is near or past the damage and no checksum "
                        f"confirms it",
                        file=err,
                    )
                else:
                    left_unlocated += 1
                continue
        keep.append(member)

    # An archive can also list older copies, which are written as without --salvage. But
    # without the current copy, the old contents would look like the current ones.
    written = {member.name for member in keep if member.is_current}
    stale = current - written
    for member in keep:
        if member.name in stale:
            older += 1
            print(
                f"warning: left out an older copy of {escape_member_name(member.name)}, "
                f"because the current one is left out",
                file=err,
            )
    keep = [member for member in keep if member.name not in stale]

    if left_unlocated:
        members = (
            "the one member" if left_unlocated == 1 else f"{left_unlocated} members"
        )
        print(
            f"warning: left out {members} that may have wrong contents: the checksum "
            f"over all of them failed, and it doesn't say where the damage is. Pass "
            f"--keep-unchecked to write them.",
            file=err,
        )

    has_signs = any(reader.diagnostics.counts.get(code) for code in DAMAGE_CODES)
    return RepairPlan(
        keep=frozenset(member.member_id for member in keep),
        nothing_left=bool(damaged or left_unchecked or error or has_signs)
        and not any(holds_file(member) for member in keep),
        error=error,
        has_signs=has_signs,
        damaged=damaged,
        unchecked=left_unchecked,
        older=older,
        keeps_unchecked=may_be_wrong,
    )
