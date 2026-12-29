"""Sweep S88, security: resource limits and hostile input in code new since v0.7.0.

Found on base commit ``b489c3f4d401df062dcc9687fd8c40c9b099effa``. Each test asserts
the promised behaviour and is marked ``xfail(strict=True)`` until the bug is fixed.
"""

from __future__ import annotations

import io
import random
import tracemalloc
import zipfile

import pytest

import archivey

_MIB = 1 << 20


class _WriteOnly(io.RawIOBase):
    """An output that cannot seek, so ``zipfile`` puts each size after the data."""

    def __init__(self) -> None:
        super().__init__()
        self.data = io.BytesIO()

    def writable(self) -> bool:
        return True

    def write(self, data: object, /) -> int:
        return self.data.write(data)  # type: ignore[arg-type]


class _ReadOnly(io.RawIOBase):
    """A pipe: read once, front to back, with no copy made for each read."""

    def __init__(self, data: bytes) -> None:
        super().__init__()
        self._data = memoryview(data)
        self._at = 0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: object, /) -> int:
        view = memoryview(buffer)  # type: ignore[arg-type]
        n = min(len(view), len(self._data) - self._at)
        view[:n] = self._data[self._at : self._at + n]
        self._at += n
        return n


def _piped_zip(member_size: int) -> bytes:
    """A ZIP as ``zipfile`` writes it to a pipe: one deflated member that does not
    compress, with its size after its data, and a small one after it."""
    out = _WriteOnly()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        zf.writestr("big.bin", random.Random(88).randbytes(member_size))
        zf.writestr("small.txt", b"hi")
    return out.data.getvalue()


def _peak_of_pass(archive: bytes, *, read: bool) -> int:
    tracemalloc.start()
    try:
        with archivey.open_pipe(_ReadOnly(archive)) as reader:
            for _member, stream in reader.stream_members():
                if read and stream is not None:
                    while stream.read(1 << 16):
                        pass
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S88-SEC-1: a skipped member of a piped ZIP is held in memory whole",
)
def test_s88_sec_1_skipping_a_piped_zip_member_holds_little_memory() -> None:
    """S88-SEC-1, medium (memory grows with the input, no limit applies).

    Promise: ``open_pipe()``'s docstring, "Archivey does not copy the whole of it to
    disk or memory", and ``docs/security.md``, where the limits bound what a hostile
    archive can make a reader hold.

    Bug: ``ZipPipeReader._reach_end`` (``backends/zip/pipe_reader.py``) decodes a
    member that nobody read, to prove where its data ends. It opens the member with
    ``super()._open_member()``, which goes past the override that calls
    ``_EntryData.settle_start()``. ``_EntryData.read`` then keeps every stored byte
    in ``_start`` until the member ends. So a pass that lists names, or selects some
    members, holds each skipped member's compressed bytes whole: 8 MiB here, and
    as many GiB as the largest member of a hostile or simply large upload has.
    0.7.0 held about 14 MiB for a 48 MiB member; this code holds 56 MiB.

    Measured against a pass that reads the member, which holds a few MiB at most:
    the test tools hold memory of their own, the same in both passes.
    """
    archive = _piped_zip(8 * _MIB)
    when_read = _peak_of_pass(archive, read=True)
    when_skipped = _peak_of_pass(archive, read=False)
    assert when_skipped < when_read + 2 * _MIB
