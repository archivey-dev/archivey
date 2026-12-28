"""The temporary copy behind ``open_pipe(allow_temp_copy=True)``.

A format whose reader must seek (RAR, 7z, ISO) cannot be read from a pipe, and a ZIP can
only with fields that are unknown until its end. When the
caller allows it, :func:`copy_to_temporary_file` writes the rest of the pipe to a file,
and the open goes on over that file as over any path.
"""

from __future__ import annotations

import io
import tempfile
from pathlib import Path
from typing import BinaryIO, cast

from archivey.config import SpoolLimits
from archivey.internal.overrides import override
from archivey.internal.source import ArchiveSource
from archivey.internal.spool import SpoolBudget
from archivey.types import ArchiveFormat


class _TemporaryDirectory(io.RawIOBase):
    """A temporary directory whose removal is this object's ``close``, so a source can
    own it as it owns a file. Collected without a close, it is removed all the same."""

    # None when making it failed: ``close`` still runs, from ``IOBase.__del__``.
    _directory: tempfile.TemporaryDirectory[str] | None = None

    def __init__(self) -> None:
        super().__init__()
        self._directory = tempfile.TemporaryDirectory(
            prefix="archivey-pipe-", ignore_cleanup_errors=True
        )
        self.path = Path(self._directory.name)

    @override
    def close(self) -> None:
        if not self.closed and self._directory is not None:
            self._directory.cleanup()
        super().close()


def copy_to_temporary_file(
    source: ArchiveSource,
    *,
    limits: SpoolLimits,
    format: ArchiveFormat,
    streams_if_named: bool = False,
) -> ArchiveSource:
    """Read ``source`` to its end into a temporary file, and return a source over it.

    The result has a path, ``source``'s name, and removes the file when it closes.
    ``source`` stays open, for the caller to close. The file is alone in a directory of
    its own, so no reader takes a neighbour for another volume of the archive.

    Raises ``ResourceLimitError``, with nothing left on disk, when the archive is larger
    than ``limits.max_bytes``. An error of the source's own is raised as it is.
    ``streams_if_named`` says that ``format`` needs no copy when the caller names it,
    and the refusal then says so.
    """
    remedy = (
        "Raise the limit (None removes it), or save the archive to a file and "
        "open that with open_archive()."
    )
    if streams_if_named:
        remedy += (
            " The start of a disk image can look the same; if this is none, pass "
            f"format={format!r} to read it without a copy."
        )
    budget = SpoolBudget(
        limits,
        what="open_pipe(allow_temp_copy=True) copies this archive to a temporary file",
        archive_name=source._name,
        source_format=format,
        remedy=remedy,
    )
    directory = _TemporaryDirectory()
    try:
        # ``unrar`` adds ``.rar`` to a name with no extension, so it has one.
        path = directory.path / "archive.tmp"
        with path.open("xb") as out:
            budget.copy(cast("BinaryIO", source), out)
        return ArchiveSource.for_temporary_file(
            path, name=source._name, directory=cast("BinaryIO", directory)
        )
    except BaseException:
        directory.close()
        raise
