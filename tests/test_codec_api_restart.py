"""A plugin codec whose stream is a run of blocks (``CodecHandler.restart_points``): a
seek starts a new decompressor at a block it reported, through ``CodecCall.restart``.

The codec here is a toy: ``BLK1``, then blocks of a length byte and that many bytes,
stored, then a ``0xFF`` byte. Each block's state is its number, so the test can see
which block a restart was built at.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from typing import ClassVar

import pytest

from archivey import ArchiveyUsageError, open_stream
from archivey.formats import (
    BlockStart,
    CodecCall,
    CodecHandler,
    Magic,
    RestartableDecompressor,
    register_codec,
)
from archivey.internal.format_adapter import registration_scope
from archivey.types import PluginStream

_MAGIC = b"BLK1"
_END = 0xFF


class BlockStream(PluginStream):
    BLK = "blk"


def blk_compress(*blocks: bytes) -> bytes:
    out = bytearray(_MAGIC)
    for block in blocks:
        out += bytes([len(block)]) + block
    return bytes(out + bytes([_END]))


class BlockDecompressor:
    """The toy's decompressor: a stream from its magic, or from a block a restart
    names, reporting every block it begins."""

    def __init__(self, restart: BlockStart | None) -> None:
        self._in = bytearray()
        self._started = restart is not None
        self._number = 0 if restart is None else restart.state
        assert isinstance(self._number, int)
        # Offsets from this decompressor's first input and output byte.
        self._consumed = 0
        self._decoded = 0
        self._starts: list[BlockStart] = []
        self.eof = False
        self.unused_data = b""

    @property
    def needs_input(self) -> bool:
        return not self.eof

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        del max_length
        self._in += data
        out = bytearray()
        if not self._started:
            if len(self._in) < len(_MAGIC):
                return b""
            if self._in[:4] != _MAGIC:
                raise ValueError("not a BLK stream")
            del self._in[:4]
            self._consumed = len(_MAGIC)
            self._started = True
        while self._in and not self.eof:
            size = self._in[0]
            if size == _END:
                self.eof = True
                self.unused_data = bytes(self._in[1:])
                break
            if len(self._in) < 1 + size:
                break
            self._starts.append(BlockStart(self._consumed, self._decoded, self._number))
            out += self._in[1 : 1 + size]
            del self._in[: 1 + size]
            self._consumed += 1 + size
            self._decoded += size
            self._number += 1
        return bytes(out)

    def block_starts(self) -> list[BlockStart]:
        starts, self._starts = self._starts, []
        return starts


class BlockHandler(CodecHandler):
    stream_format = BlockStream.BLK
    magic = (Magic(0, _MAGIC),)
    concatenated = False
    restart_points = True
    # Each decoder's call, newest last.
    calls: ClassVar[list[CodecCall]] = []

    def decompressor(self, call: CodecCall) -> RestartableDecompressor:
        BlockHandler.calls.append(call)
        return BlockDecompressor(call.restart)


@pytest.fixture
def blk() -> Iterator[None]:
    BlockHandler.calls.clear()
    with registration_scope():
        register_codec(BlockHandler)
        yield


_BLOCKS = [bytes([65 + i]) * (10 + i) for i in range(8)]
_DATA = b"".join(_BLOCKS)
# Each block's output offset and input offset in the file.
_OUT = [sum(len(b) for b in _BLOCKS[:i]) for i in range(len(_BLOCKS))]
_IN = [len(_MAGIC) + sum(1 + len(b) for b in _BLOCKS[:i]) for i in range(len(_BLOCKS))]


def test_a_backward_seek_starts_at_the_block_it_lands_in(blk: None) -> None:
    with open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream:
        assert stream.read() == _DATA
        target = _OUT[5] + 3
        stream.seek(target)
        assert stream.read(4) == _DATA[target : target + 4]
    assert BlockHandler.calls[0].restart is None
    assert BlockHandler.calls[-1].restart == BlockStart(_IN[5], _OUT[5], 5)


def test_without_seek_demand_no_block_is_kept(blk: None) -> None:
    with open_stream(io.BytesIO(blk_compress(*_BLOCKS))) as stream:
        assert stream.read() == _DATA
    assert all(call.restart is None for call in BlockHandler.calls)


class _Plain:
    """A decompressor with no ``block_starts``."""

    def __init__(self) -> None:
        self._inner = BlockDecompressor(None)
        self.decompress = self._inner.decompress

    eof = property(lambda self: self._inner.eof)
    needs_input = property(lambda self: self._inner.needs_input)
    unused_data = property(lambda self: self._inner.unused_data)


class _SilentHandler(BlockHandler):
    def decompressor(self, call: CodecCall) -> _Plain:  # type: ignore[override]
        return _Plain()


class _UndeclaredHandler(BlockHandler):
    restart_points = False


@pytest.mark.parametrize("handler", [_SilentHandler, _UndeclaredHandler])
def test_a_decompressor_that_does_not_match_restart_points_is_refused(
    handler: type[CodecHandler],
) -> None:
    with registration_scope():
        register_codec(handler)
        with (
            pytest.raises(ArchiveyUsageError, match="restart_points"),
            open_stream(
                io.BytesIO(blk_compress(*_BLOCKS)), format="blk", seekable=True
            ) as stream,
        ):
            stream.read()


class _NotBool(BlockHandler):
    restart_points = 1  # type: ignore[assignment]


def test_a_flag_that_is_not_a_bool_is_refused_at_registration() -> None:
    with (
        registration_scope(),
        pytest.raises(ArchiveyUsageError, match="restart_points must be True or False"),
    ):
        register_codec(_NotBool)


class _HoldsBackDecompressor(BlockDecompressor):
    """Returns the blocks before a block that starts with ``!``, then raises on the
    next call, as a decoder that holds back its error does."""

    def __init__(self, restart: BlockStart | None) -> None:
        super().__init__(restart)
        self._damaged = False

    @property
    def needs_input(self) -> bool:
        # Past the good blocks it has more to say: the error.
        return not self.eof and not self._damaged

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self._damaged:
            raise ValueError("damaged block")
        self._in += data
        bang = self._in.find(b"!")
        if bang >= 0:
            # Decode the blocks before the damaged one (whose length byte is just
            # before its ``!``), and keep that block back.
            del self._in[bang - 1 :]
            out = super().decompress(b"")
            self._damaged = True
            if not out:
                raise ValueError("damaged block")
            return out
        return super().decompress(b"")


class _HoldsBackHandler(BlockHandler):
    holds_back_errors = True

    def decompressor(self, call: CodecCall) -> RestartableDecompressor:
        BlockHandler.calls.append(call)
        return _HoldsBackDecompressor(call.restart)


class _DoesNotHoldBackHandler(_HoldsBackHandler):
    holds_back_errors = False


@pytest.mark.parametrize(
    ("handler", "decoders"), [(_HoldsBackHandler, 1), (_DoesNotHoldBackHandler, 2)]
)
def test_a_codec_that_holds_back_its_errors_is_not_decoded_again(
    handler: type[CodecHandler], decoders: int
) -> None:
    """With ``holds_back_errors``, the bytes before the damage come from the one
    decode; without it, archivey decodes up to the damage again to find them."""
    BlockHandler.calls.clear()
    raw = blk_compress(b"good", b"more", b"!bad", b"tail")
    with registration_scope():
        register_codec(handler)
        with (
            open_stream(io.BytesIO(raw), format="blk", seekable=True) as stream,
            pytest.raises(ValueError, match="damaged block"),
        ):
            stream.read()
    assert len(BlockHandler.calls) == decoders


class _BadReportDecompressor(BlockDecompressor):
    """Reports its second block as ``bad`` says."""

    bad: ClassVar[dict[str, object]] = {}

    def block_starts(self) -> list[BlockStart]:
        starts = super().block_starts()
        return [
            BlockStart(**{**vars(s), **self.bad}) if s.state == 1 else s  # type: ignore[arg-type]
            for s in starts
        ]


class _BadReportHandler(BlockHandler):
    def decompressor(self, call: CodecCall) -> RestartableDecompressor:
        return _BadReportDecompressor(call.restart)


@pytest.mark.parametrize(
    "bad",
    [
        {"input_offset": -50},
        {"output_offset": -1},
        {"input_offset": "a"},
        {"output_offset": 1.5},
        {"input_offset": True},
        {"input_offset": 10_000},
        {"output_offset": 10_000},
    ],
    ids=repr,
)
def test_a_block_start_that_is_not_in_the_data_is_refused(
    bad: dict[str, object],
) -> None:
    """A ``BlockStart`` must name offsets of the data fed and decoded so far."""
    _BadReportDecompressor.bad = bad
    with registration_scope():
        register_codec(_BadReportHandler)
        with (
            pytest.raises(ArchiveyUsageError, match=r"blk: block_starts\(\) reported"),
            open_stream(
                io.BytesIO(blk_compress(*_BLOCKS)), format="blk", seekable=True
            ) as stream,
        ):
            stream.read()
