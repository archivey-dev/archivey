"""A plugin codec's seek points beyond the blocks a decode passes: the starts of
further streams (``CodecHandler.further_stream_restarts``, lz4's frames) and the
blocks its headers give without decoding (``CodecHandler.seek_index``, bzip3's
block headers).

The toy is the block codec of ``test_codec_api_restart``: ``BLK1``, then blocks of a
length byte and that many bytes, then ``0xFF``. Its headers index themselves: a walk
from length byte to length byte finds every block."""

from __future__ import annotations

import io
from collections.abc import Generator, Iterable, Iterator
from typing import BinaryIO, ClassVar

import pytest

from archivey import (
    ArchiveyConfig,
    CorruptionError,
    DiagnosticCode,
    DiagnosticPolicy,
    open_stream,
)
from archivey.exceptions import DiagnosticRaisedError, PluginError
from archivey.formats import BlockStart, CodecCall, register_codec
from archivey.internal.codec_adapter import handler_seek_points
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.plugin_registration import registration_scope
from archivey.internal.streams import decompressor_stream
from archivey.internal.streams.decompressor_stream import BlockState, SeekPoint
from tests.memory_util import traced_peak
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


def _walk(source: BinaryIO) -> Generator[BlockStart, None, int | None]:
    data = source.read()
    at, out, number = len(_MAGIC), 0, 0
    while at < len(data) and data[at] != 0xFF:
        size = data[at]
        yield BlockStart(at, out, number)
        at, out, number = at + 1 + size, out + size, number + 1
    return out if at < len(data) else None


def _index(
    blocks: Iterable[BlockStart],
    size: int | None = None,
    error: Exception | None = None,
) -> Generator[BlockStart, None, int | None]:
    """An index of ``blocks`` returning ``size``, or raising ``error`` after them."""
    yield from blocks
    if error is not None:
        raise error
    return size


class _IndexedHandler(BlockHandler):
    walks: ClassVar[int] = 0
    index: ClassVar[object] = None

    def seek_index(self, source: BinaryIO) -> Generator[BlockStart, None, int | None]:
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


@pytest.mark.parametrize("during_walk", [False, True], ids=["at-call", "mid-walk"])
@pytest.mark.parametrize(
    "error", [CorruptionError("bad"), KeyError("mapped")], ids=["archivey", "mapped"]
)
def test_a_damaged_index_gives_no_points(
    indexed: None, error: Exception, during_walk: bool
) -> None:
    """The index is dropped, and reported: it was dropped with no trace."""
    good = list(_walk(io.BytesIO(blk_compress(*_BLOCKS))))
    _IndexedHandler.index = _index(good[:6], error=error) if during_walk else error
    config = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.PEDANTIC)
    with (
        pytest.raises(DiagnosticRaisedError, match="index could not be read") as raised,
        open_stream(
            io.BytesIO(blk_compress(*_BLOCKS)), seekable=True, config=config
        ) as stream,
    ):
        stream.seek(_OUT[5])
        stream.read()
    assert raised.value.diagnostic.code == DiagnosticCode.SEEK_INDEX_DEGRADED
    _IndexedHandler.index = _index(good[:6], error=error) if during_walk else error
    BlockHandler.calls.clear()
    with open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream:
        stream.seek(_OUT[5])
        assert stream.read() == _DATA[_OUT[5] :]
    assert _reads()[0].restart is None
    assert all(call.restart is None for call in _reads())


def test_an_error_of_the_source_is_not_a_damaged_index(indexed: None) -> None:
    """The source raises, once, a type that the handler maps for its own headers."""

    class FailsOnce(io.BytesIO):
        error: KeyError | None = None

        def read(self, size: int | None = -1, /) -> bytes:
            error, self.error = self.error, None
            if error is not None:
                raise error
            return super().read(size)

    source = FailsOnce(blk_compress(*_BLOCKS))
    with open_stream(source, seekable=True) as stream:
        source.error = error = KeyError("the source")
        with pytest.raises(KeyError) as info:
            stream.seek(_OUT[5])
            stream.read()
        assert info.value is error
        assert DiagnosticCode.SEEK_INDEX_DEGRADED not in stream.diagnostics.counts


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
        (_index([BlockStart(9, 0, 1), BlockStart(9, 5, 2)]), "in order"),
        (_index([BlockStart(9, 5, 1), BlockStart(19, 4, 2)]), "in order"),
        (_index([BlockStart(-1, 0, 1)]), "0 or more"),
        (_index([BlockStart(9, 0, object())]), "state"),  # type: ignore[arg-type]  # bad on purpose
        (_index([BlockStart(9, 50, 1)], size=10), "past its size"),
        (_index([BlockStart(9, 5, 1)], size=-1), "bad size"),
        ([BlockStart(9, 0, 1)], "generator"),
    ],
    ids=[
        "input-order",
        "output-order",
        "negative",
        "state",
        "past-size",
        "bad-size",
        "not-generator",
    ],
)
def test_a_bad_index_is_a_usage_error(indexed: None, index: object, match: str) -> None:
    _IndexedHandler.index = index
    with (
        pytest.raises(PluginError, match=match),
        open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream,
    ):
        stream.seek(_OUT[5])
        stream.read(1)


@pytest.mark.parametrize(
    ("hook", "match"),
    [
        (lambda self, source: None, "generator"),
        (lambda self, source: iter([None]), "not a BlockStart"),
    ],
    ids=["returns-none", "yields-none"],
)
def test_a_none_from_the_index_is_a_usage_error(
    indexed: None, monkeypatch: pytest.MonkeyPatch, hook: object, match: str
) -> None:
    """``None`` is not how a hook says its index is damaged: that is an error."""
    monkeypatch.setattr(_IndexedHandler, "seek_index", hook)
    with (
        pytest.raises(PluginError, match=match),
        open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream,
    ):
        stream.seek(_OUT[5])
        stream.read(1)


def test_a_hook_that_raised_is_not_called_again_on_a_retry(indexed: None) -> None:
    """The index is tried at most once per stream, even when the try raised."""
    _IndexedHandler.index = LookupError("a bug in the hook")
    with open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream:
        stream.seek(_OUT[5])
        with pytest.raises(LookupError, match="a bug"):
            stream.read(1)
        assert stream.read(4) == _DATA[_OUT[5] : _OUT[5] + 4]
    assert _IndexedHandler.walks == 1


@pytest.mark.parametrize("sized", [False, True], ids=["no-size", "size"])
@pytest.mark.parametrize(
    "offset",
    [len(blk_compress(*_BLOCKS)), 10**6, 2**62, 2**63 + 5, 2**64],
    ids=["at-end", "past-end", "2**62", "past-2**63", "2**64"],
)
def test_an_index_block_past_the_end_of_the_source_drops_the_index(
    indexed: None, offset: int, sized: bool
) -> None:
    """A block copied from a damaged header can lie where the source has no bytes. The
    seek went there: the source's own ``ValueError`` ("cannot fit 'int' into an
    offset-sized integer") from 2**63 up, and "File is empty" below."""

    def index() -> Generator[BlockStart, None, int | None]:
        blocks = list(_walk(io.BytesIO(blk_compress(*_BLOCKS))))[:6]
        blocks[5] = BlockStart(offset, _OUT[5], 5)
        return _index(blocks, len(_DATA) if sized else None)

    data = blk_compress(*_BLOCKS)
    _IndexedHandler.index = index()
    with open_stream(io.BytesIO(data), seekable=True) as stream:
        stream.seek(_OUT[5] + 3)
        assert stream.read() == _DATA[_OUT[5] + 3 :]
        assert stream.diagnostics.counts[DiagnosticCode.SEEK_INDEX_DEGRADED] == 1
        assert stream.seek(0, io.SEEK_END) == len(_DATA)

    _IndexedHandler.index = index()
    config = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with open_stream(io.BytesIO(data), seekable=True, config=config) as stream:
        with pytest.raises(DiagnosticRaisedError, match="at or past the end") as raised:
            stream.seek(_OUT[5] + 3)
            stream.read()
        assert raised.value.diagnostic.code == DiagnosticCode.SEEK_INDEX_DEGRADED
        # The stream reads on from where it stands.
        at = stream.tell()
        assert stream.read() == _DATA[at:]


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
    lying = list(_walk(io.BytesIO(blk_compress(*_BLOCKS))))
    lying[5] = BlockStart(_IN[5], _OUT[5], 99)
    _IndexedHandler.index = _index(lying, len(_DATA))
    with (
        pytest.raises(CorruptionError, match="seek index and the data do not agree"),
        open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream,
    ):
        stream.seek(_OUT[2])
        stream.read()


# --- an empty block, and very many blocks ------------------------------------------


@pytest.mark.parametrize("target", [40, 5])
def test_an_empty_block_in_the_index_is_not_corruption(
    indexed: None, target: int
) -> None:
    """An honest file with an empty block gives two index blocks at one output
    offset; the seek table took both, then called the file corrupt: "Output offset 21
    starts at compressed offset 27 and also at compressed offset 28"."""
    blocks = [b"A" * 10, b"B" * 11, b"", b"C" * 12, b"D" * 13, b"E" * 14]
    data = b"".join(blocks)
    with open_stream(io.BytesIO(blk_compress(*blocks)), seekable=True) as stream:
        stream.seek(target)
        assert stream.read() == data[target:]


class _LargeSource(io.BytesIO):
    """An empty source that says it is large, so that no block is past its end."""

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        return 2**40 if whence == io.SEEK_END else super().seek(offset, whence)


def _points(
    count: int, monkeypatch: pytest.MonkeyPatch, collector: DiagnosticCollector
) -> tuple[list[SeekPoint], int | None]:
    def blocks() -> Generator[BlockStart, None, int]:
        for number in range(count):
            yield BlockStart(1 + 2 * number, number, None)
        return count

    monkeypatch.setattr(_IndexedHandler, "seek_index", lambda self, source: blocks())
    return handler_seek_points(
        _IndexedHandler(), _LargeSource(), SeekPoint(0, 0), collector, "blk"
    )


def test_a_large_index_is_thinned_and_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails without the ``emit_index_thinned`` call: past the seek-table cap the
    index keeps a spaced subset, and says so."""
    monkeypatch.setattr(decompressor_stream, "MAX_SEEK_POINTS", 1000)
    collector = DiagnosticCollector()
    points, size = _points(5000, monkeypatch, collector)
    assert size == 5000
    assert len(points) <= 1000
    assert points[-1].decompressed_offset > 4000
    assert collector.snapshot().counts[DiagnosticCode.SEEK_TABLE_THINNED] == 1


def test_a_large_index_costs_memory_up_to_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The blocks are taken as the handler yields them: the walk's memory stays at
    the seek-table cap, however many blocks the headers name. A tuple of every block
    grew with the file (about 168 bytes per block)."""
    monkeypatch.setattr(decompressor_stream, "MAX_SEEK_POINTS", 1000)
    small = traced_peak(lambda: _points(10_000, monkeypatch, DiagnosticCollector()))
    large = traced_peak(lambda: _points(100_000, monkeypatch, DiagnosticCollector()))
    assert large < small * 1.5 + 50_000


# --- proof pass: where the walk starts, a raise mid-walk, a lying offset --------------

_MANY = [bytes([65 + i % 26]) * 200 for i in range(2000)]
_MANY_DATA = b"".join(_MANY)


def test_a_seek_after_a_read_walks_the_index_from_the_start(indexed: None) -> None:
    """The hook's source starts at offset 0 of the data, wherever the decode has
    reached. It was handed at the decode's position: the walk's offsets came out
    shifted, and an honest file was called corrupt."""
    with open_stream(io.BytesIO(blk_compress(*_MANY)), seekable=True) as stream:
        assert stream.read(10) == _MANY_DATA[:10]
        target = len(_MANY_DATA) // 2
        stream.seek(target)
        assert stream.read(64) == _MANY_DATA[target : target + 64]


def test_a_hook_that_raises_mid_walk_leaves_the_stream_reading_right(
    indexed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The walk moves the source; a raise from it must not leave the decode reading
    from where the walk stopped (65,190 wrong bytes, with no error)."""

    def bad_walk(self: object, source: BinaryIO) -> Generator[BlockStart, None, None]:
        source.read()
        raise LookupError("a bug in the hook")
        yield  # pragma: no cover  # a generator

    monkeypatch.setattr(_IndexedHandler, "seek_index", bad_walk)
    with open_stream(io.BytesIO(blk_compress(*_MANY)), seekable=True) as stream:
        assert stream.read(10) == _MANY_DATA[:10]
        with pytest.raises(LookupError, match="a bug"):
            stream.seek(len(_MANY_DATA) - 5)
            stream.read()
        stream.seek(10)
        assert stream.read(100_000) == _MANY_DATA[10:100_010]


@pytest.mark.parametrize("shift", [1, -1])
def test_an_index_block_at_another_input_offset_is_corruption(
    indexed: None, shift: int
) -> None:
    """Same state, other input offset: the index lies about where the block starts."""
    lying = list(_walk(io.BytesIO(blk_compress(*_BLOCKS))))
    lying[5] = BlockStart(_IN[5] + shift, _OUT[5], 5)
    _IndexedHandler.index = _index(lying, len(_DATA))
    with (
        pytest.raises(CorruptionError, match="seek index and the data do not agree"),
        open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream,
    ):
        stream.seek(_OUT[2])
        stream.read()


def test_the_walk_keeps_block_states_within_their_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thinned on count only, the walk held about 4.5 times the 16 MiB the table
    keeps of plugin block states."""
    monkeypatch.setattr(decompressor_stream, "MAX_BLOCK_STATE_BYTES", 64 << 10)

    def blocks() -> Generator[BlockStart, None, int]:
        for number in range(5000):
            yield BlockStart(1 + 2 * number, number, bytes(200) + number.to_bytes(4))
        return 5000

    monkeypatch.setattr(_IndexedHandler, "seek_index", lambda self, source: blocks())
    collector = DiagnosticCollector()
    points, _size = handler_seek_points(
        _IndexedHandler(), _LargeSource(), SeekPoint(0, 0), collector, "blk"
    )
    states = [p.state for p in points]
    assert all(isinstance(s, BlockState) for s in states)
    charged = sum(s.charge for s in states if isinstance(s, BlockState))
    assert 0 < charged <= 32 << 10  # thinned to half the cap, as the table does
    assert points[-1].decompressed_offset > 4000
    (report,) = collector.snapshot().retained
    assert report.code == DiagnosticCode.SEEK_TABLE_THINNED
    assert "bytes of block states" in report.message


def test_a_seek_in_place_after_a_disagreement_decodes_again() -> None:
    """The disagreement is kept like a decoder's own error: a read after it raises it
    again, and a seek, also to the position, restarts the decoder."""
    blocks = [bytes((i * 7 + j) % 251 for j in range(200)) for i in range(1500)]
    data = b"".join(blocks)
    raw = blk_compress(*blocks)
    lying = list(_walk(io.BytesIO(raw)))
    block = lying[600]
    lying[600] = BlockStart(block.input_offset, block.output_offset, 99)
    with registration_scope():
        register_codec(_IndexedHandler)
        _IndexedHandler.index = _index(lying, len(data))
        with open_stream(io.BytesIO(raw), seekable=True) as stream:
            at = stream.seek(1000)
            with pytest.raises(CorruptionError, match="do not agree"):
                while chunk := stream.read(5000):
                    assert chunk == data[at : at + len(chunk)]
                    at += len(chunk)
            with pytest.raises(CorruptionError, match="do not agree"):
                stream.read(3000)
            assert stream.tell() == at
            assert stream.seek(at) == at
            # The seek point before the block that disagrees gives the bytes up to it.
            with pytest.raises(CorruptionError, match="do not agree"):
                while chunk := stream.read(3000):
                    assert chunk == data[at : at + len(chunk)]
                    at += len(chunk)
