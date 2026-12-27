"""One incremental compressor per codec, and what each ``level=`` means to it.

An encoder's output depends on the data, the level and the compression library alone:
no header holds a time, a file name or the operating system.
"""

from __future__ import annotations

import bz2
import contextlib
import lzma
import struct
import zlib
from typing import TYPE_CHECKING, Final, Literal, Protocol

from archivey.exceptions import (
    UnsupportedFeatureError,
    _UsageTypeError,
    _UsageValueError,
)
from archivey.internal.arg_checks import describe_value
from archivey.internal.overrides import override
from archivey.internal.streams.codecs import deps
from archivey.types import CompressionAlgorithm, StreamFormat

if TYPE_CHECKING:
    from collections.abc import Mapping
    from types import ModuleType

    from archivey.internal.writing.destination import Destination

LevelName = Literal["fast", "default", "max"]


class Encoder(Protocol):
    """Bytes in, compressed bytes out. ``finish`` ends the stream for good."""

    def compress(self, data: bytes, /) -> bytes: ...

    def finish(self) -> bytes: ...

    def abandon(self) -> bytes:
        """What to write instead of ``finish`` when the data is incomplete: enough that
        the output is not empty and every decompressor finds it cut short."""
        ...


class StoredEncoder:
    """No compression."""

    def compress(self, data: bytes, /) -> bytes:
        return data

    def finish(self) -> bytes:
        return b""

    def abandon(self) -> bytes:
        return b""


class DeflateEncoder:
    """Raw deflate, as a ZIP member holds it."""

    def __init__(self, level: int) -> None:
        self._z = zlib.compressobj(level, zlib.DEFLATED, -zlib.MAX_WBITS)

    def compress(self, data: bytes, /) -> bytes:
        return self._z.compress(data)

    def finish(self) -> bytes:
        return self._z.flush()

    def abandon(self) -> bytes:
        return self._z.flush(zlib.Z_SYNC_FLUSH)


class GzipEncoder:
    """A gzip file with one member.

    The header is written here rather than by zlib, which stores the operating system
    it was built for: the same data would give other bytes on Windows.
    """

    def __init__(self, level: int) -> None:
        extra_flags = {1: 4, 9: 2}.get(level, 0)
        # Magic, deflate, no flags, no time, the flags above, system "unknown".
        self._head = struct.pack("<2sBBIBB", b"\x1f\x8b", 8, 0, 0, extra_flags, 255)
        self._deflate = DeflateEncoder(level)
        self._crc = 0
        self._size = 0

    def _with_head(self, data: bytes) -> bytes:
        head, self._head = self._head, b""
        return head + data

    def compress(self, data: bytes, /) -> bytes:
        self._crc = zlib.crc32(data, self._crc)
        self._size += len(data)
        return self._with_head(self._deflate.compress(data))

    def finish(self) -> bytes:
        trailer = struct.pack("<II", self._crc, self._size & 0xFFFFFFFF)
        return self._with_head(self._deflate.finish() + trailer)

    def abandon(self) -> bytes:
        return self._with_head(self._deflate.abandon())


class _MagicOnAbandon:
    """For a compressor that holds its header back until it has a block to write: an
    abandoned stream with no output yet gets the magic alone, since some tools take an
    empty file for an empty stream."""

    magic = b""

    def __init__(self) -> None:
        self._begun = False

    def _count(self, data: bytes) -> bytes:
        self._begun = self._begun or bool(data)
        return data

    def abandon(self) -> bytes:
        return b"" if self._begun else self.magic


class Bzip2Encoder(_MagicOnAbandon):
    magic = b"BZh9"

    def __init__(self, level: int) -> None:
        super().__init__()
        self._bz2 = bz2.BZ2Compressor(level)

    def compress(self, data: bytes, /) -> bytes:
        return self._count(self._bz2.compress(data))

    def finish(self) -> bytes:
        return self._bz2.flush()


class XzEncoder(_MagicOnAbandon):
    magic = b"\xfd7zXZ\x00"

    def __init__(self, level: int) -> None:
        super().__init__()
        self._lzma = lzma.LZMACompressor(
            lzma.FORMAT_XZ, check=lzma.CHECK_CRC64, preset=level
        )

    def compress(self, data: bytes, /) -> bytes:
        return self._count(self._lzma.compress(data))

    def finish(self) -> bytes:
        return self._lzma.flush()


class ZipLzmaEncoder:
    """LZMA as ZIP method 14 holds it: a version, the size of the properties and the
    properties, then a raw LZMA1 stream with an end marker."""

    def __init__(self, level: int) -> None:
        filters = [{"id": lzma.FILTER_LZMA1, "preset": level}]
        # Private, and what ``zipfile`` itself uses for this header.
        props = getattr(lzma, "_encode_filter_properties")(filters[0])  # noqa: B009
        self._head = struct.pack("<BBH", 9, 4, len(props)) + props
        self._lzma = lzma.LZMACompressor(lzma.FORMAT_RAW, filters=filters)

    def compress(self, data: bytes, /) -> bytes:
        head, self._head = self._head, b""
        return head + self._lzma.compress(data)

    def finish(self) -> bytes:
        return self.compress(b"") + self._lzma.flush()

    def abandon(self) -> bytes:
        return b""


class ZstdEncoder(_MagicOnAbandon):
    """One zstd frame with a checksum, which the module leaves out by default and the
    ``zstd`` tool writes."""

    magic = b"\x28\xb5\x2f\xfd"

    def __init__(self, level: int) -> None:
        super().__init__()
        zstd = _zstd_module()
        self._zstd = zstd.ZstdCompressor(
            options={
                zstd.CompressionParameter.compression_level: level,
                zstd.CompressionParameter.checksum_flag: 1,
            }
        )

    def compress(self, data: bytes, /) -> bytes:
        return self._count(self._zstd.compress(data))

    def finish(self) -> bytes:
        return self._zstd.flush(self._zstd.FLUSH_FRAME)

    @override
    def abandon(self) -> bytes:
        return (
            self._count(self._zstd.flush(self._zstd.FLUSH_BLOCK)) or super().abandon()
        )


def _zstd_module() -> ModuleType:
    zstd = deps.zstd.load()
    if zstd is None:
        from archivey.exceptions import PackageNotInstalledError
        from archivey.internal.streams.codecs.zstd_codec import ZstdCodec

        component = ZstdCodec.requirement
        assert component is not None
        raise PackageNotInstalledError(
            component.message("writing zstd", note=ZstdCodec.missing_note),
            missing=(component,),
        )
    return zstd


#: Each method's levels: the lowest and highest number, then what the names mean.
#: ``"default"`` is the method's own tool's default. zstd's ``"max"`` is 19, not 22,
#: because a file from 20 up needs more memory to read than ``zstd -d`` allows.
_LEVELS: Final[Mapping[CompressionAlgorithm, tuple[int, int, dict[str, int]]]] = {
    CompressionAlgorithm.DEFLATE: (0, 9, {"fast": 1, "default": 6, "max": 9}),
    CompressionAlgorithm.BZIP2: (1, 9, {"fast": 1, "default": 9, "max": 9}),
    CompressionAlgorithm.LZMA: (0, 9, {"fast": 1, "default": 6, "max": 9}),
    CompressionAlgorithm.XZ: (0, 9, {"fast": 1, "default": 6, "max": 9}),
    CompressionAlgorithm.ZSTD: (-7, 22, {"fast": 1, "default": 3, "max": 19}),
}


def resolve_level(method: CompressionAlgorithm, level: object, *, call: str) -> int:
    """``level=`` as the number ``method``'s library takes, or a usage error."""
    if method == CompressionAlgorithm.STORED:
        if level in ("fast", "default", "max") and isinstance(level, str):
            return 0
        raise _UsageValueError(f"{call} got level={level!r}, but nothing is compressed")
    low, high, names = _LEVELS[method]
    if isinstance(level, str):
        if level in names:
            return names[level]
    elif isinstance(level, int) and not isinstance(level, bool):
        if low <= level <= high:
            return level
    else:
        raise _UsageTypeError(
            f'{call} takes "fast", "default", "max" or a number for level=, but got '
            f"{describe_value(level)}."
        )
    raise _UsageValueError(
        f'{call} takes "fast", "default", "max" or a number from {low} to {high} for '
        f"level= with {method.value}, but got {level!r}."
    )


_STREAM_METHODS: Final[Mapping[StreamFormat, CompressionAlgorithm]] = {
    StreamFormat.UNCOMPRESSED: CompressionAlgorithm.STORED,
    StreamFormat.GZIP: CompressionAlgorithm.DEFLATE,
    StreamFormat.BZIP2: CompressionAlgorithm.BZIP2,
    StreamFormat.XZ: CompressionAlgorithm.XZ,
    StreamFormat.ZSTD: CompressionAlgorithm.ZSTD,
}
#: The whole-file compressions that can be written.
WRITABLE_STREAMS: Final = tuple(
    s for s in _STREAM_METHODS if s != StreamFormat.UNCOMPRESSED
)


def stream_level(stream: StreamFormat, level: object, *, call: str) -> int:
    """``level=`` as a number, for a whole file compressed as ``stream``. Refuses a
    compression that archivey can't write."""
    method = _STREAM_METHODS.get(stream)
    if method is None:
        raise UnsupportedFeatureError(
            f"archivey cannot write {stream.value} compression. It can write "
            f"{', '.join(WRITABLE_STREAMS)}."
        )
    return resolve_level(method, level, call=call)


def stream_encoder(stream: StreamFormat, level: object, *, call: str) -> Encoder:
    """An encoder for a whole file compressed as ``stream``."""
    number = stream_level(stream, level, call=call)
    if stream == StreamFormat.GZIP:
        return GzipEncoder(number)
    if stream == StreamFormat.BZIP2:
        return Bzip2Encoder(number)
    if stream == StreamFormat.XZ:
        return XzEncoder(number)
    if stream == StreamFormat.ZSTD:
        return ZstdEncoder(number)
    return StoredEncoder()


class EncodedOutput:
    """A destination with a compressor in front of it."""

    def __init__(self, destination: Destination, encoder: Encoder) -> None:
        self.destination = destination
        self._encoder = encoder
        #: The bytes given to ``write``, counted before each write: when this has not
        #: moved, nothing went out.
        self.taken = 0

    def write(self, data: bytes, /) -> None:
        self.taken += len(data)
        self._put(self._encoder.compress(data))

    def _put(self, data: bytes) -> None:
        if data:
            self.destination.write(data)

    def finish(self) -> None:
        """End the compressed stream and put the output in place."""
        try:
            end = self._encoder.finish()
        except BaseException:
            # What is out can be a run of whole blocks, which reads as complete.
            self.abandon()
            raise
        try:
            self._put(end)
        except BaseException:
            self.destination.discard()
            raise
        self.destination.commit()

    def abandon(self) -> None:
        """Leave a path as it was, and a stream with output no decompressor takes for
        complete. Raises no ``Exception``: the destination's or the compressor's own
        failure is likely why the write is abandoned. A compressor that fails here too,
        before any output went out, leaves the stream empty."""
        try:
            with contextlib.suppress(Exception):
                if not self.destination.vanishes:
                    self._put(self._encoder.abandon())
        finally:
            self.destination.discard()
