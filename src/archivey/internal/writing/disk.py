"""Files and folders of this machine as members to write.

The walk and every open are the folder reader's own, so links are not followed, and a
file swapped for another between the two is refused, as when a folder is read.
"""

from __future__ import annotations

import dataclasses
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from archivey.config import ListingLimits
from archivey.internal.backends.directory_reader import (
    DirectoryReader,
    _changed_since_listing,
    _Identity,
)
from archivey.internal.open_request import OpenRequest
from archivey.internal.overrides import override
from archivey.internal.source import ArchiveSource
from archivey.internal.unix_mode import special_file_type
from archivey.internal.windows_reparse import FILE_ATTRIBUTE_REPARSE_POINT
from archivey.internal.writing.writer import CHUNK
from archivey.types import EXTRA_SPECIAL_FILE_TYPE, ArchiveFormat, MemberType

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from typing import BinaryIO

    from archivey.config import ArchiveyConfig
    from archivey.internal.diagnostics_collector import DiagnosticCollector
    from archivey.types import ArchiveMember


class DiskReader(DirectoryReader):
    """The folder reader, able to leave a folder out and to go past one it cannot read."""

    def __init__(
        self,
        root: str,
        config: ArchiveyConfig,
        collector: DiagnosticCollector,
        *,
        owners: bool,
    ) -> None:
        super().__init__(
            OpenRequest(
                source=ArchiveSource.for_directory(Path(root), name=root),
                format=ArchiveFormat.DIRECTORY,
                streaming=True,
                # These are the caller's own files, not an archive that may lie.
                config=dataclasses.replace(
                    config, listing_limits=ListingLimits.UNLIMITED
                ),
                archive_name=root,
                collector=collector,
            )
        )
        self._owners = owners
        #: Folders the walk must not enter, by the name it gave them.
        self.left_out: set[str] = set()
        self.on_unreadable: Callable[[str, OSError], None] | None = None

    @override
    def _make_member(self, *args: Any, **kwargs: Any) -> ArchiveMember:
        member = super()._make_member(*args, **kwargs)
        # Reading a file changes one of these times and no tool can restore the other.
        # GNU tar leaves both out too. Stored, they would make the bytes of two archives
        # of the same folder differ.
        member = member.replace(accessed=None, ctime=None)
        if self._owners:
            return member
        return member.replace(uid=None, gid=None, uname=None, gname=None)

    @override
    def _scan_level(self, directory, rel_prefix, expected, pending, first_names):
        if rel_prefix in self.left_out:
            return
        try:
            yield from super()._scan_level(
                directory, rel_prefix, expected, pending, first_names
            )
        except OSError as exc:
            if self.on_unreadable is None:
                raise
            self.on_unreadable(rel_prefix, exc)

    def single(self, name: str) -> ArchiveMember | None:
        """The one entry ``name`` of this folder, or ``None`` for a folder."""
        path = os.path.join(self._root, name)
        st = os.lstat(path)
        if stat.S_ISDIR(st.st_mode):
            attributes = getattr(st, "st_file_attributes", 0)
            if not attributes & FILE_ATTRIBUTE_REPARSE_POINT:
                return None
        if stat.S_ISREG(st.st_mode):
            return self._make_member(
                name, st, MemberType.FILE, None, identity=_Identity.of(st)
            )
        if stat.S_ISLNK(st.st_mode) or stat.S_ISDIR(st.st_mode):
            target = self._read_link_target(path, name, None)
            return self._make_member(
                name,
                st,
                MemberType.SYMLINK,
                target,
                is_junction=stat.S_ISDIR(st.st_mode),
            )
        member = self._make_member(name, st, MemberType.OTHER, None)
        special = special_file_type(st.st_mode)
        if special is not None:
            member.extra[EXTRA_SPECIAL_FILE_TYPE] = special
        return member

    def root_member(self) -> ArchiveMember:
        return self._make_member("./", os.stat(self._root), MemberType.DIRECTORY, None)

    def data(
        self, member: ArchiveMember, on_grown: Callable[[int], None]
    ) -> tuple[int | None, _Pieces]:
        """Open a file, or a hard link's own name, and give its size and its pieces.

        A file that grows after it was listed, as a log does, is cut at the size it had
        then, and ``on_grown`` gets that size. One that shrank is refused."""
        identity = member._raw if isinstance(member._raw, _Identity) else None
        # With no listed size, which would refuse a file that grew.
        fd = self._open_listed_file(member.name, None, identity)
        file = os.fdopen(fd, "rb", buffering=0)
        size, now = member.size, os.fstat(fd).st_size
        if member.type is MemberType.HARDLINK:
            size = now  # The listing gives a hard link 0: its bytes are its target's.
        elif size is not None and now < size:
            file.close()
            raise _changed_since_listing(
                member.name, f"changed size ({size} to {now} bytes)"
            )
        return size, _Pieces(file, size, on_grown)


class _Pieces:
    """What a file holds. ``close`` works before the first piece too, which a
    generator's does not: a member the writer refuses is never read."""

    def __init__(
        self, file: BinaryIO, size: int | None, on_grown: Callable[[int], None]
    ) -> None:
        self._file = file
        self._pieces = self._read(size, on_grown)

    def _read(
        self, size: int | None, on_grown: Callable[[int], None]
    ) -> Iterator[bytes]:
        left = size
        while left is None or left:
            data = self._file.read(CHUNK if left is None else min(CHUNK, left))
            if not data:
                return
            if left is not None:
                left -= len(data)
            yield data
        if size is not None and self._file.read(1):
            on_grown(size)

    def __iter__(self) -> Iterator[bytes]:
        return self._pieces

    def close(self) -> None:
        self._file.close()


def identity_of(member: ArchiveMember) -> tuple[int, int] | None:
    raw = member._raw
    return (raw[0], raw[1]) if isinstance(raw, _Identity) else None


def split_path(path: str) -> tuple[str, str | None]:
    """``path`` as the folder it is in and its name there, or as a folder to walk.

    A path that ends in a separator, ``.`` or ``..`` names a folder by going into it."""
    folder, name = os.path.split(path)
    if name in ("", ".", ".."):
        return path, None
    return folder or ".", name


def default_name(path: str) -> str:
    """The last part of ``path``: what ``add_path()`` calls it without ``name=``."""
    name = split_path(path)[1]
    return name if name is not None else os.path.basename(os.path.abspath(path))
