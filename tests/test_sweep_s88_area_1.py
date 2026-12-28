"""Correctness regressions in the S88 area 1 sweep."""

from __future__ import annotations

import io
from typing import BinaryIO, cast

import pytest

from archivey.formats import prefixed_stream
from tests.sevenzip_salvage_util import write_7z


@pytest.mark.xfail(
    strict=True,
    raises=io.UnsupportedOperation,
    reason="prefixed_stream calls the inherited read1 stub on a readable stream",
)
def test_s88_1_prefixed_stream_reads_a_buffered_source_without_read1() -> None:
    """Medium severity: replaying a probe must return the whole archive.

    Promise: src/archivey/formats.py, prefixed_stream docstring.
    Bug: src/archivey/internal/streams/helper_streams.py:72.
    """

    class BufferedSource(io.BufferedIOBase):
        def __init__(self, source: io.BytesIO) -> None:
            self._source = source

        def readable(self) -> bool:
            return True

        def read(self, n: int | None = -1, /) -> bytes:
            return self._source.read(n)

    archive = write_7z({"hello.txt": b"hello"})
    with io.BytesIO(archive) as data, BufferedSource(data) as source:
        head = source.read(6)
        with prefixed_stream(head, cast(BinaryIO, source)) as replay:
            assert replay.read() == archive
