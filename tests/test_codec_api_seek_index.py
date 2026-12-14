"""A plugin codec's seek points beyond the blocks a decode passes: the starts of
further streams (``CodecHandler.further_stream_restarts``, lz4's frames) and the
blocks its headers give without decoding (``CodecHandler.seek_index``, bzip3's
block headers).

The toy is the block codec of ``test_codec_api_restart``: ``BLK1``, then blocks of a
length byte and that many bytes, then ``0xFF``. Its headers index themselves: a walk
from length byte to length byte finds every block."""

from __future__ import annotations

import io
from collections.abc import Iterator
from typing import BinaryIO, ClassVar

import pytest

from archivey import ArchiveyUsageError, CorruptionError, open_stream
from archivey.formats import BlockStart, CodecCall, SeekIndex, register_codec
from archivey.internal.format_adapter import registration_scope
from tests.test_codec_api_restart import (
    _MAGIC,
    BlockDecompressor,
    BlockHandler,
    blk_compress,
)

_BLOCKS = [bytes([65 + i]) * (10 + i) for i in range(8)]
_DATA = b"".join(_BLOCKS)
_OUT = [sum(len(b) for b in _BLOCKS[:i]) for i in range(len(_BLOCKS))]
_IN = [len(_MAGIC) + sum(1 + len(b) for b in _BLOCKS[:i]) for i in range(len(_BLOCKS))]


def _walk(source: BinaryIO) -> SeekIndex:
    data = source.read()
    blocks, at, out = [], len(_MAGIC), 0
    while at < len(data) and data[at] != 0xFF:
        size = data[at]
        blocks.append(BlockStart(at, out, len(blocks)))
        at, out = at + 1 + size, out + size
    return SeekIndex(tuple(blocks), out if at < len(data) else None)


class _IndexedHandler(BlockHandler):
    walks: ClassVar[int] = 0
    index: ClassVar[object] = None

    def seek_index(self, source: BinaryIO) -> SeekIndex | None:
        type(self).walks += 1
        if type(self).index is not None:
            made = type(self).index
            if isinstance(made, Exception):
                raise made
            return made  # type: ignore[return-value]  # a bad index, on purpose
        return _walk(source)

    def translate_exception(self, exc: Exception):  # type: ignore[no-untyped-def]
        if isinstance(exc, KeyError):
            return CorruptionError("bad header")
        return None


def _reads() -> list[CodecCall]:
    """The calls of the read itself, not of detection's probes."""
    return [call for call in BlockHandler.calls if call.probe_bound is None]


@pytest.fixture
def indexed() -> Iterator[None]:
    BlockHandler.calls.clear()
    _IndexedHandler.walks = 0
    _IndexedHandler.index = None
    with registration_scope():
        register_codec(_IndexedHandler)
        yield


def test_a_forward_seek_starts_at_an_indexed_block_without_decoding(
    indexed: None,
) -> None:
    with open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream:
        target = _OUT[5] + 3
        stream.seek(target)
        assert stream.read(4) == _DATA[target : target + 4]
    assert _IndexedHandler.walks == 1
    # The decompressor opened at the start, then one at block 5: nothing between.
    assert [call.restart for call in _reads()] == [
        None,
        BlockStart(_IN[5], _OUT[5], 5),
    ]


def test_the_index_gives_the_size(indexed: None) -> None:
    with open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream:
        assert stream.seek(0, io.SEEK_END) == len(_DATA)


def test_without_seek_demand_the_headers_are_not_walked(indexed: None) -> None:
    with open_stream(io.BytesIO(blk_compress(*_BLOCKS))) as stream:
        assert stream.read() == _DATA
    assert _IndexedHandler.walks == 0


@pytest.mark.parametrize(
    "error", [CorruptionError("bad"), KeyError("mapped")], ids=["archivey", "mapped"]
)
def test_a_damaged_index_gives_no_points(indexed: None, error: Exception) -> None:
    _IndexedHandler.index = error
    with open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream:
        stream.seek(_OUT[5])
        assert stream.read() == _DATA[_OUT[5] :]
    assert _reads()[0].restart is None


def test_an_unmapped_error_from_the_index_propagates(indexed: None) -> None:
    _IndexedHandler.index = LookupError("a bug in the hook")
    with (
        pytest.raises(LookupError, match="a bug"),
        open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream,
    ):
        stream.seek(_OUT[5])
        stream.read(1)


@pytest.mark.parametrize(
    ("index", "match"),
    [
        (SeekIndex((BlockStart(9, 0, 1), BlockStart(9, 5, 2))), "in order"),
        (SeekIndex((BlockStart(9, 5, 1), BlockStart(19, 4, 2))), "in order"),
        (SeekIndex((BlockStart(-1, 0, 1),)), "0 or more"),
        (SeekIndex((BlockStart(9, 0, object()),)), "state"),  # type: ignore[arg-type]  # bad on purpose
        (SeekIndex((BlockStart(9, 50, 1),), size=10), "past its size"),
        ([BlockStart(9, 0, 1)], "SeekIndex"),
    ],
    ids=["input-order", "output-order", "negative", "state", "past-size", "not-index"],
)
def test_a_bad_index_is_a_usage_error(indexed: None, index: object, match: str) -> None:
    _IndexedHandler.index = index
    with (
        pytest.raises(ArchiveyUsageError, match=match),
        open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream,
    ):
        stream.seek(_OUT[5])
        stream.read(1)


# --- further streams -----------------------------------------------------------------


class _QuietDecompressor(BlockDecompressor):
    """Reports no blocks: only stream starts are points."""

    def block_starts(self) -> list[BlockStart]:
        super().block_starts()
        return []


class _StreamsHandler(BlockHandler):
    concatenated = True
    asked: ClassVar[list[bytes]] = []

    def decompressor(self, call: CodecCall) -> _QuietDecompressor:
        BlockHandler.calls.append(call)
        return _QuietDecompressor(call.restart)

    def further_stream_restarts(self, head: bytes) -> bool:
        type(self).asked.append(head)
        return head.startswith(_MAGIC)


@pytest.fixture
def streams() -> Iterator[None]:
    BlockHandler.calls.clear()
    _StreamsHandler.asked.clear()
    with registration_scope():
        register_codec(_StreamsHandler)
        yield


def test_a_further_stream_start_is_a_seek_point(streams: None) -> None:
    first, second = _BLOCKS[:4], _BLOCKS[4:]
    data = blk_compress(*first) + blk_compress(*second)
    with open_stream(io.BytesIO(data), seekable=True) as stream:
        assert stream.read() == _DATA
        assert len(_reads()) == 2
        stream.seek(_OUT[6])
        assert stream.read() == _DATA[_OUT[6] :]
    assert _StreamsHandler.asked and _StreamsHandler.asked[0].startswith(_MAGIC)
    # One more decompressor, built at the second stream's start, not two from the
    # first stream.
    assert len(_reads()) == 3
    assert _reads()[-1].restart is None


def test_a_decode_that_disagrees_with_the_index_is_corruption(indexed: None) -> None:
    good = _walk(io.BytesIO(blk_compress(*_BLOCKS)))
    lying = list(good.blocks)
    lying[5] = BlockStart(_IN[5], _OUT[5], 99)
    _IndexedHandler.index = SeekIndex(tuple(lying), good.size)
    with (
        pytest.raises(CorruptionError, match="seek index and the data do not agree"),
        open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream,
    ):
        stream.seek(_OUT[2])
        stream.read()
