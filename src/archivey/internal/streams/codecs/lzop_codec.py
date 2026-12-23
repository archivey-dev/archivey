"""lzop: the ``.lzo`` files ``lzop`` writes, LZO1X blocks behind a header.

The header and blocks are parsed and checked in ``lzo_decoder``. A block is decoded
by archivey-speedups' LZO1X kernel (``call.speedup("lzo1x")``) when it can run, else
by compress-utils (``call.native(optional=True)``, ``lzop_worker.LzoNative``) when it
is installed and built with LZO1X, else in Python. Every decoder gives the same bytes,
and a block one refuses is damaged for all of them
(``dev-docs/investigations/lzo-compress-utils-vs-python-lzo.md``).

This module uses public archivey names only, as a codec outside archivey would: it
leaves core with the compressors package (``openspec/changes/plugin-platform``). Until
the manifest exists, core's codec table names :class:`LzopHandler` and loads it on the
first decode (``internal/streams/codecs/core_handler.py``). Raw LZO1X as a member
method (a SquashFS block) is ``lzo_codec``, which picks its block decoder here.
"""

from __future__ import annotations

import datetime
import stat
import typing
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from archivey.exceptions import ArchiveyError, CorruptionError, ResourceLimitError
from archivey.formats import (
    CodecCall,
    CodecHandler,
    Magic,
    NativeError,
    StoredMetadata,
)
from archivey.internal.streams.codecs.lzo_decoder import (
    LZOP_BLOCK_SIZE,
    LZOP_MAGIC,
    LzoError,
    LzopDecompressor,
    lzo1x_decompress_python,
    parse_lzop_header,
)
from archivey.types import LzopExtra

if TYPE_CHECKING:
    from archivey.speedups import BlockDecompress

# ``typing.override`` (Python 3.12) where there is one. A codec written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

# lzop's F_CS_MASK and F_CS_LATIN1.
_F_CS_MASK = 0x00F00000
_F_CS_LATIN1 = 0x00100000
# The longest header lzop writes: the fixed fields, a 255-byte name and the checksum.
_HEADER_PEEK = 512
# What compress-utils says when its process-wide output cap, not the data, stops a
# decode (``CU_ERR_SIZE_LIMIT`` in 0.12.1).
_SIZE_LIMIT = "decompressed size exceeds configured limit"
_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
# The names a Rust panic's type has, in this process and from a decoder child.
_PANICS = frozenset({"PanicException", "ChildPanic"})


def _block_check(call: CodecCall) -> Callable[[int], None]:
    """What refuses an lzop block's declared size before it is decoded whole, and the
    header extra field's before it is read.

    A read checks it against ``DecoderLimits.max_decoder_memory``, as other codecs
    check a declared dictionary or window. A detection probe reads a few hundred bytes
    (``probe_bound``), so it also refuses a block over the size lzop writes, 256 KiB,
    as "can't tell"; the cap still applies under that.
    """
    bound = call.probe_bound
    ceiling = None if bound is None else max(bound, LZOP_BLOCK_SIZE)

    def check(size: int) -> None:
        if ceiling is not None and size > ceiling:
            raise ResourceLimitError(
                f"an lzop block or extra field declares {size} bytes, over the "
                f"{ceiling} a detection probe decodes"
            )
        call.check_decoder_memory(size, what="an lzop block or extra field")

    return check


def _panicked(exc: BaseException) -> bool:
    """Whether a Rust panic is in ``exc``'s cause chain: a kernel bug, never something
    the data could cause, which keeps its own error."""
    seen: set[int] = set()
    cause = exc.__cause__
    while cause is not None and id(cause) not in seen:
        if type(cause).__name__ in _PANICS:
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


def _kernel_decoder(kernel: BlockDecompress) -> Callable[[bytes, int], bytes]:
    """archivey-speedups' LZO1X kernel with the Python decoder's contract: at most
    ``limit`` bytes, and :class:`LzoError` with the same message on damage."""

    def decompress(data: bytes, limit: int) -> bytes:
        try:
            return kernel(data, max_size=limit)
        except CorruptionError as exc:
            if _panicked(exc):
                raise
            raise LzoError(str(exc)) from None

    return decompress


def _native_decoder(native: Any) -> Callable[[bytes, int], bytes]:
    """compress-utils' LZO1X decoder, here or in a decoder child, with the Python
    decoder's contract."""
    decode = native.decompress

    def decompress(data: bytes, limit: int) -> bytes:
        try:
            return decode(data, limit)
        except NativeError as exc:
            # compress-utils' words, not an archivey message.
            detail = exc.message or exc.type_name
            if _SIZE_LIMIT in detail:
                # compress-utils' process-wide output cap
                # (``set_max_decompressed_size``) is the host's setting, not a
                # verdict on the data: decode the block here, under ``limit``.
                return lzo1x_decompress_python(data, limit)
            raise LzoError(detail) from None

    return decompress


def _kernel(call: CodecCall) -> Callable[[bytes, int], bytes] | None:
    kernel = call.speedup("lzo1x")
    return None if kernel is None else _kernel_decoder(kernel)


def _native(call: CodecCall) -> Callable[[bytes, int], bytes] | None:
    native = call.native(optional=True)
    return None if native is None else _native_decoder(native)


def block_decoder(call: CodecCall) -> Callable[[bytes, int], bytes]:
    """The LZO1X block decoder for ``call``: archivey-speedups, else compress-utils,
    else Python."""
    return _kernel(call) or _native(call) or lzo1x_decompress_python


class _FirstBlock:
    """:func:`block_decoder`, chosen at the first compressed block: a file of stored
    blocks (``lzop -1`` keeps a block that does not shrink) starts no decoder child
    and lists no package it did not use."""

    def __init__(self, call: CodecCall) -> None:
        self._call = call
        self._decode: Callable[[bytes, int], bytes] | None = None

    def __call__(self, data: bytes, limit: int) -> bytes:
        decode = self._decode
        if decode is None:
            decode = self._decode = block_decoder(self._call)
        return decode(data, limit)


def _unix_time(seconds: int) -> datetime.datetime | None:
    """Unix seconds as an aware UTC datetime, the same on every platform, or ``None``
    outside ``datetime``'s range."""
    try:
        return _EPOCH + datetime.timedelta(seconds=seconds)
    except OverflowError:
        return None


class LzopHandler(CodecHandler):
    """The ``.lzo`` file format: one lzop file, or several back to back."""

    # No ``stream_format``: lzop keeps the built-in ``StreamFormat.LZOP``, which a
    # handler cannot declare and ``register_codec`` would refuse. Core's table gives
    # it (``core_handler``).
    magic = (Magic(0, LZOP_MAGIC),)
    extra_keys = (LzopExtra.ORIGINAL_FILENAME,)
    # A further file may follow the first's end block, as ``lzop -d`` reads it.
    concatenated = True
    # lzop compresses every block on its own: a decode can start at any block.
    restart_points = True
    holds_back_errors = True
    native = "archivey.internal.streams.codecs.lzop_worker:LzoNative"
    native_errors = ("CompressError",)
    speedups = ("compress_utils",)
    metadata_head = _HEADER_PEEK

    @override
    def decompressor(self, call: CodecCall) -> LzopDecompressor:
        return LzopDecompressor(
            _FirstBlock(call), _block_check(call), restart=call.restart
        )

    @override
    def stored_metadata(self, head: bytes) -> StoredMetadata | None:
        """The stored name, mtime and mode from the first file's header. A damaged
        header raises, and adds nothing; the read raises for it."""
        header = parse_lzop_header(head)
        if header is None:
            return None
        name = header.name or None
        # lzop's flags name the name's character set (F_CS_MASK). lzop itself never
        # sets them, so the name is in whatever encoding the system that wrote it
        # used: UTF-8 is read as UTF-8, and other bytes are kept as surrogates. A file
        # that says Latin-1 is read as Latin-1.
        latin1 = header.flags & _F_CS_MASK == _F_CS_LATIN1
        return StoredMetadata(
            name=name,
            name_encoding="latin-1" if name and latin1 else None,
            name_key=LzopExtra.ORIGINAL_FILENAME if name else None,
            # 0 is what lzop writes for standard input. lzop 0x0940 and later store
            # 64 bits.
            modified=_unix_time(header.mtime) if header.mtime > 0 else None,
            mode=(
                stat.S_IMODE(header.mode)
                if header.mode and stat.S_ISREG(header.mode)
                else None
            ),
        )

    @override
    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        # The decompressor raises ``CorruptionError`` itself.
        del exc
        return None
