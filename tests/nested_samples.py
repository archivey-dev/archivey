"""What the tests of nested members opened out of order share: the files, a source that
counts what is read of it, and the reads."""

from __future__ import annotations

import io
import random
from typing import Any

from archivey import open_archive

_random = random.Random(20261222)
# 60 files of 40 KB that do not compress, so an inner stream holds many restart points
# and a decoder that starts over reads most of the archive again.
FILES = {f"d/f{i:02}": _random.randbytes(40_000 + i) for i in range(60)}


def members(files: dict[str, bytes]) -> list[tuple[str, bytes | None]]:
    return [("d/", None), *files.items()]


class CountingBytesIO(io.BytesIO):
    """Counts the bytes read, and how often each is."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.total = 0

    def _count(self, data: bytes) -> bytes:
        self.total += len(data)
        return data

    def read(self, n: int | None = -1) -> bytes:
        return self._count(super().read(n))

    def read1(self, n: int | None = -1) -> bytes:
        return self._count(super().read1(n))

    def readinto(self, buffer: Any) -> int:
        got = super().readinto(buffer)
        self.total += got
        return got


def shuffled(names: list[str], seed: int) -> list[str]:
    names = list(names)
    random.Random(seed).shuffle(names)
    return names


def jump_reads(data: bytes, prefix: str = "", **options: Any) -> list[int]:
    """The source bytes each of a few jumps back reads, once the last file was read."""
    source = CountingBytesIO(data)
    names = list(FILES)
    read: list[int] = []
    with open_archive(source, **options) as reader:
        reader.members()
        reader.read(prefix + names[-1])
        for at in (50, 30, 45, 10):
            before = source.total
            assert reader.read(prefix + names[at]) == FILES[names[at]]
            read.append(source.total - before)
    return read
