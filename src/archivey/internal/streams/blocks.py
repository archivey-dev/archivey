"""``BlockStream``: a file stored as fixed-size blocks, each decoded on its own.

SquashFS, CAB, WIM, CSO and seekable zstd store a file this way, so a reader can
start at any block. The plugin API hands it out as ``archivey.formats.block_stream``:
the plugin decodes one block, and this stream does the seeking, keeps the block it is
in, and checks each block's length.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from typing import BinaryIO

from archivey.exceptions import ArchiveyUsageError, CorruptionError
from archivey.internal.overrides import override
from archivey.internal.streams.callers_source import from_source_read
from archivey.internal.streams.read_hints import read_span_hint
from archivey.internal.streams.streamtools import (
    ReadOnlyIOStream,
    check_read_size,
    read_exact,
    resolve_seek,
)

__all__ = ["BlockStream"]


class BlockStream(ReadOnlyIOStream):
    """The ``size`` bytes of a file in blocks of ``block_size``, the last one shorter.

    ``read_block(i)`` returns block ``i`` decoded, as bytes or as a stream. From a
    stream, archivey asks for one byte more than the block's length (asking again after
    a short read, as an ``io.RawIOBase`` may give), then closes it, and a block that
    holds that byte is refused. How much the stream decodes to answer is its own: a
    decoder that buffers rounds that ask up to its buffer, so a block that decodes to
    far more costs the block and about one buffer. ``read_block`` is called when a read
    first needs the block, and again after a read has moved to another block: only the
    current block is kept. A block of another length than the file needs there raises
    ``CorruptionError``. Seekable; a seek decodes nothing until the next read.
    """

    def __init__(
        self,
        size: int,
        block_size: int,
        read_block: Callable[[int], bytes | BinaryIO],
    ) -> None:
        super().__init__()
        if size < 0 or block_size <= 0:
            raise ValueError(f"size {size} or block size {block_size} out of range")
        self._size = size
        self._block_size = block_size
        self._read_block = read_block
        self._pos = 0
        self._index = -1
        self._block = b""

    @property
    def size(self) -> int:
        """The file's length."""
        return self._size

    @override
    def seekable(self) -> bool:
        return True

    @override
    def tell(self) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        return self._pos

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        self._pos = resolve_seek(offset, whence, pos=self._pos, end=lambda: self._size)
        return self._pos

    def _block_at(self, index: int) -> bytes:
        """Block ``index``, decoded and length-checked; the last one is kept.

        A block streamed back is read for one byte more than it should hold, so a
        block that decodes too long is caught as well as one that decodes too short.
        """
        if index != self._index:
            start = index * self._block_size
            expected = min(self._block_size, self._size - start)
            block = self._read_block(index)
            if isinstance(block, (bytes, bytearray, memoryview)):
                data = bytes(block)
            else:
                # A view, or a decoder over one: its span is read next, all of it.
                hint = read_span_hint(block)
                if hint is not None:
                    hint()
                with block:
                    data = read_exact(block, expected + 1)
            if len(data) != expected:
                raise CorruptionError(
                    f"block {index} holds {len(data)} bytes, not the {expected} the "
                    "file needs there"
                )
            self._index, self._block = index, data
        return self._block

    @override
    def read(self, n: int = -1, /) -> bytes:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        n = check_read_size(n)
        remaining = self._size - self._pos
        if remaining <= 0 or n == 0:
            return b""
        # The position moves once every block is in, so an error leaves the read where
        # it started. A sized read returns the blocks before a damaged one, and the next
        # read decodes that one again and raises: a reader in chunks gets the same bytes
        # whatever its chunk size. Only a verdict on a block's data waits like that. An
        # error that says nothing about the data is raised at once: a failed read of the
        # source, a ``MemoryError``, a source with nothing ready (``BlockingIOError``)
        # or a usage error.
        whole = n < 0
        if whole or n > remaining:
            n = remaining
        start = pos = self._pos
        chunks: list[bytes] = []
        while n:
            index, within = divmod(pos, self._block_size)
            try:
                block = self._block_at(index)
            except Exception as exc:
                if (
                    whole
                    or not chunks
                    or isinstance(
                        exc, (BlockingIOError, MemoryError, ArchiveyUsageError)
                    )
                    or from_source_read(exc)
                ):
                    raise
                break
            chunk = block[within : within + n]
            chunks.append(chunk)
            pos += len(chunk)
            n -= len(chunk)
        try:
            self._pos = pos
            return chunks[0] if len(chunks) == 1 else b"".join(chunks)
        except BaseException:
            # An interrupt (Ctrl-C) before the bytes are returned: they are not read.
            self._pos = start
            raise

    def nearest_resume_offset(self, target: int) -> int:
        """The start of the block ``target`` is in: each block decodes on its own, so
        reaching ``target`` decodes only that block's bytes before it."""
        return target - target % self._block_size
