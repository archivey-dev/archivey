"""Compressed output in independent blocks, so that a reader can start in the middle.

Every form is an ordinary file of its format: a run of gzip members, xz streams or
zstd frames, which any tool decompresses as one. What a reader needs to jump
is what archivey's own reader looks for: the member size in a gzip extra field (BGZF for
blocks of up to 64 KiB, as ``bgzip`` writes, or mgzip's larger ones), the xz indexes,
and the Seekable Zstandard table.
"""

from __future__ import annotations

import struct
import zlib
from typing import TYPE_CHECKING, Final

from archivey.exceptions import _UsageTypeError, _UsageValueError
from archivey.internal.arg_checks import describe_value
from archivey.internal.overrides import override
from archivey.internal.writing.encoders import (
    DeflateEncoder,
    XzEncoder,
    ZstdEncoder,
    stream_level,
)
from archivey.types import StreamFormat

if TYPE_CHECKING:
    from collections.abc import Callable

    from archivey.internal.writing.encoders import Encoder

#: The most data ``bgzip`` puts in a block. It leaves room for data that does not
#: compress: a whole member must stay within 64 KiB.
_BGZF_MOST: Final = 0xFF00
#: The empty member that ends a BGZF file. Its absence tells ``bgzip`` of a cut.
_BGZF_END: Final = bytes.fromhex(
    "1f8b08040000000000ff0600424302001b0003000000000000000000"
)
#: The bounds of ``block_size=``. Smaller blocks are mostly headers; a zstd seek table
#: has 32 bits for a size.
_LEAST: Final = 4096
_MOST: Final = 1 << 30


class BlockEncoder:
    """Ends the inner compressor every ``size`` bytes and starts a new one.

    ``begin`` is the start of a block, for ``abandon``. Only one compressor exists at a
    time: xz's highest level takes 674 MB for each."""

    def __init__(self, make: Callable[[], Encoder], size: int, begin: bytes) -> None:
        self._make = make
        self._size = size
        self._begin = begin
        #: ``None`` between two blocks, and for good after a failure.
        self._inner: Encoder | None = make()
        self._taken = 0
        self._packed = 0
        self._blocks = 0

    def compress(self, data: bytes, /) -> bytes:
        out = []
        at = 0
        try:
            while at < len(data):
                # Ended only when more data comes, so that no empty block ends the file.
                if self._taken == self._size:
                    out.append(self._end_block())
                    self._inner = self._make()
                assert self._inner is not None
                piece = data[at : at + self._size - self._taken]
                at += len(piece)
                self._taken += len(piece)
                packed = self._inner.compress(piece)
                self._packed += len(packed)
                out.append(packed)
            return b"".join(out)
        except BaseException:
            # What ``out`` held is lost, so the compressor's state no longer says what
            # the output ends with.
            self._inner = None
            raise

    def _end_block(self) -> bytes:
        inner, self._inner = self._inner, None
        assert inner is not None
        packed = inner.finish()
        self._block_done(self._packed + len(packed), self._taken)
        self._blocks += 1
        self._taken = self._packed = 0
        return packed

    def _block_done(self, packed: int, raw: int) -> None:
        """A block of ``raw`` bytes became ``packed`` bytes."""

    def finish(self) -> bytes:
        return self._end_block() + self._trailer()

    def _trailer(self) -> bytes:
        return b""

    def abandon(self) -> bytes:
        # Without a begun block at its end, a run of whole ones would read as complete.
        # A compressor writes the start of its block at least.
        return self._begin if self._inner is None else self._inner.abandon()


class _SeekableZstdEncoder(BlockEncoder):
    """The blocks, then a table of their sizes in a frame that decoders skip."""

    def __init__(self, make: Callable[[], Encoder], size: int, begin: bytes) -> None:
        super().__init__(make, size, begin)
        self._table = bytearray()

    @override
    def _block_done(self, packed: int, raw: int) -> None:
        self._table += struct.pack("<II", packed, raw)

    @override
    def _trailer(self) -> bytes:
        footer = struct.pack("<IBI", self._blocks, 0, 0x8F92EAB1)
        size = len(self._table) + len(footer)
        return struct.pack("<II", 0x184D2A5E, size) + bytes(self._table) + footer


def _gzip_head(subfield: bytes) -> bytes:
    return (
        struct.pack("<2sBBIBBH", b"\x1f\x8b", 8, 4, 0, 0, 255, len(subfield)) + subfield
    )


def _gzip_begin(*, bgzf: bool) -> bytes:
    return _gzip_head(b"BC\x02\x00" if bgzf else b"MZ\x04\x00")


class _SizedGzipEncoder:
    """One gzip member that names its own size, so it is held until its end."""

    def __init__(self, level: int, *, bgzf: bool) -> None:
        self._bgzf = bgzf
        self._deflate = DeflateEncoder(level)
        # A BGZF block is small enough to compress in one go, which makes its bytes the
        # same however the data came: zlib-ng's depend on the size of each piece.
        self._held: list[bytes] = []
        self._crc = 0
        self._size = 0

    def compress(self, data: bytes, /) -> bytes:
        self._crc = zlib.crc32(data, self._crc)
        self._size += len(data)
        self._held.append(data if self._bgzf else self._deflate.compress(data))
        return b""

    def finish(self) -> bytes:
        if self._bgzf:
            raw = b"".join(self._held)
            body = self._deflate.compress(raw) + self._deflate.finish()
            # zlib-ng's level 1 makes 68,867 bytes of 65,280 random ones. Stored, they
            # fit.
            if len(body) > 0x10000 - 26:
                stored = DeflateEncoder(0)
                body = stored.compress(raw) + stored.finish()
            subfield = struct.pack("<2sHH", b"BC", 2, len(body) + 25)
            pieces = [body]
        else:
            pieces = [*self._held, self._deflate.finish()]
            subfield = struct.pack("<2sHI", b"MZ", 4, sum(map(len, pieces)))
        trailer = struct.pack("<II", self._crc, self._size)
        return b"".join([_gzip_head(subfield), *pieces, trailer])

    def abandon(self) -> bytes:
        return _gzip_begin(bgzf=self._bgzf)


class _BgzfEncoder(BlockEncoder):
    @override
    def finish(self) -> bytes:
        return (super().finish() if self._taken else b"") + _BGZF_END


def check_block_size(value: object, *, call: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise _UsageTypeError(
            f"{call} takes an int for block_size=, but got {describe_value(value)}."
        )
    if not _LEAST <= value <= _MOST:
        raise _UsageValueError(
            f"{call} takes a block_size= from {_LEAST} to {_MOST}, but got {value}."
        )
    return value


def block_encoder(
    stream: StreamFormat, level: object, block_size: int, *, call: str
) -> Encoder:
    """An encoder for ``stream`` in blocks of ``block_size`` bytes of data."""
    number = stream_level(stream, level, call=call)
    if stream == StreamFormat.GZIP:
        bgzf = block_size <= _BGZF_MOST
        kind = _BgzfEncoder if bgzf else BlockEncoder
        return kind(
            lambda: _SizedGzipEncoder(number, bgzf=bgzf),
            block_size,
            _gzip_begin(bgzf=bgzf),
        )
    if stream == StreamFormat.BZIP2:
        raise _UsageValueError(
            f"{call} takes no block_size= for bzip2, which always compresses in "
            f"independent blocks, of up to 900 kB each."
        )
    if stream == StreamFormat.XZ:
        return BlockEncoder(lambda: XzEncoder(number), block_size, XzEncoder.magic)
    if stream == StreamFormat.ZSTD:
        return _SeekableZstdEncoder(
            lambda: ZstdEncoder(number), block_size, ZstdEncoder.magic
        )
    raise _UsageValueError(f"{call} takes block_size= only with compression.")
