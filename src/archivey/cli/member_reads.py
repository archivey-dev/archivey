"""The parts of a pass over members' data that ``test`` and ``hash`` share: reading one
member with its progress, the totals the progress bar shows, and which errors are a
member's fault."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import BinaryIO

from archivey.cli.progress import ProgressCallback
from archivey.cli.sources import http_error_type
from archivey.exceptions import ArchiveyError
from archivey.types import ArchiveMember, ExtractionProgress


def indexed_totals(selected: Sequence[ArchiveMember]) -> tuple[int, int | None]:
    """How many of the ``selected`` members the pass will read data for, and their
    total size, or ``None`` when a size is unknown. They give the progress bar its
    goal and the summary its "not tested" count."""
    file_members = [m for m in selected if has_data(m)]
    sizes = [m.size for m in file_members if m.size is not None]
    total_bytes = sum(sizes) if len(sizes) == len(file_members) else None
    return len(file_members), total_bytes


@dataclass
class PassProgress:
    """The running totals the progress bar shows while the pass reads members."""

    members_total: int | None
    total_bytes: int | None
    bytes_done: int = 0
    files_done: int = 0

    def event(self, member: ArchiveMember, member_bytes: int) -> ExtractionProgress:
        """The progress event for ``member``, with ``member_bytes`` of it read."""
        return ExtractionProgress(
            member=member,
            bytes_written=self.bytes_done,
            total_bytes_estimated=self.total_bytes,
            members_done=self.files_done,
            members_total=self.members_total,
            member_bytes_written=member_bytes,
            members_extracted=0,
            members_blocked=0,
        )


def read_member(
    stream: BinaryIO,
    member: ArchiveMember,
    progress: PassProgress,
    on_progress: ProgressCallback | None,
    on_data: Callable[[bytes], object] | None = None,
) -> int:
    """Read ``stream`` to its end and close it, raising what the read raises; return
    the number of bytes read.

    ``on_data`` gets each chunk. Reading the whole stream is the test: the reader
    checks the member's digest as the last bytes go by. ``progress`` counts the bytes
    as they are read; the caller counts the member as done.
    """
    member_bytes = 0
    with stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            if on_data is not None:
                on_data(chunk)
            n = len(chunk)
            member_bytes += n
            progress.bytes_done += n
            if on_progress is not None:
                on_progress(progress.event(member, member_bytes))
    return member_bytes


def fault_types() -> tuple[type[BaseException], ...]:
    """The errors that fail a member, the pass or a link check rather than the run.

    Archivey's own, an ``OSError`` from the source, and aiohttp's for a URL (looked up
    on each call: aiohttp loads with the first HTTP read). Each handler lets a
    ``BrokenPipeError`` through first: a lost stderr or progress reader is not a
    member's fault, and ``main()`` exits 141 for it.
    """
    return (ArchiveyError, OSError, http_error_type())


def has_data(member: ArchiveMember) -> bool:
    """Whether a pass is expected to yield a stream for ``member``: a file, or a
    directory whose header declares data (``MEMBER_DATA_IGNORED``).

    A copy of ``archivey.internal.base_reader.pass_has_data``, which every backend
    pass calls; the CLI uses only the public API. Keep the two in step, or
    ``members_total`` mispredicts the pass and the summary shows a false "not tested".
    The indexed total it feeds never meets that function's one exception, a bit-3 ZIP
    directory from a pipe, because a pipe has no index.
    """
    return member.is_file or (member.is_dir and bool(member.size))


def same_fault(exc: BaseException, reported: BaseException) -> bool:
    """Whether ``exc`` reports the same fault as ``reported``, already printed.

    The member name is left out of the comparison: a pass that re-raises a member's
    fault builds its error without one.
    """
    if exc is reported:
        return True
    if type(exc) is not type(reported):
        return False
    if isinstance(exc, ArchiveyError) and isinstance(reported, ArchiveyError):
        return (exc.message, exc.archive_name, exc.source_format) == (
            reported.message,
            reported.archive_name,
            reported.source_format,
        )
    return str(exc) == str(reported)
