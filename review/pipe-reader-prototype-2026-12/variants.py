"""The designs compared, one opener each. A is PR 2238; E is ``pipe_reader``."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Self

from pipe_reader import PipeBase, PipeMember, ProvisionalPass, _Pairs, open_pipe

import archivey
from archivey.reader import ArchiveStream, ForwardArchiveReader, MemberPass
from archivey.types import ArchiveMember


def open_a(source: Any) -> ForwardArchiveReader:
    """The new opener alone."""
    return archivey.open_pipe(source)


@dataclass(frozen=True, slots=True)
class Named(PipeMember):
    """``PipeMember`` with a plain ``name``."""

    @property
    def name(self) -> str:
        return self.name_so_far


class _NamedPairs(Iterator[tuple[Named, ArchiveStream | None]]):
    def __init__(
        self, inner: MemberPass[tuple[ArchiveMember, ArchiveStream | None]]
    ) -> None:
        self._pairs = _Pairs(inner)

    def __next__(self) -> tuple[Named, ArchiveStream | None]:
        entry, stream = next(self._pairs)
        return Named(entry.member_id, entry.name_so_far), stream


class NewItem(PipeBase):
    """The old pass name, yielding members with a name and an id only."""

    def __enter__(self) -> Self:
        return self

    def stream_members(self) -> _NamedPairs:
        return _NamedPairs(self._reader.stream_members())


class NewName(PipeBase):
    """A new pass name, yielding ``ArchiveMember``."""

    def __enter__(self) -> Self:
        return self

    def stream_provisional_members(
        self,
    ) -> MemberPass[tuple[ArchiveMember, ArchiveStream | None]]:
        return self._reader.stream_members()


class _NamedPass(ProvisionalPass):
    def __enter__(self) -> Iterator[tuple[Named, ArchiveStream | None]]:
        return _NamedPairs(self._inner)


class NewBoth(PipeBase):
    """The new pass name and the new item, which keeps a plain ``name``."""

    def __enter__(self) -> Self:
        return self

    def stream_provisional_members(self) -> _NamedPass:
        return _NamedPass(self._reader.stream_members())


def open_b(source: Any) -> NewItem:
    return NewItem(archivey.open_pipe(source))


def open_c(source: Any) -> NewName:
    return NewName(archivey.open_pipe(source))


def open_d(source: Any) -> NewBoth:
    return NewBoth(archivey.open_pipe(source))


open_e = open_pipe
