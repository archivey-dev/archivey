"""The rules core keeps for a codec whose decompressors start again at blocks
(``restart_points``): what it does with the blocks a decompressor reports, and what it
refuses.

The codec here is a toy: each block is a length byte and that many bytes, stored, and
a ``0xFF`` byte ends the stream. A block may be empty, so two blocks can start at one
output offset, as two CLEAR codes in a row do in a ``.Z`` file. Each block's state is
its number, so the test can tell which of two such blocks a seek point keeps.
"""

from __future__ import annotations

import io
from typing import Any, ClassVar

import pytest

from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import ArchiveyUsageError, CorruptionError
from archivey.internal.config import StreamConfig
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.overrides import override
from archivey.internal.streams import decompressor_stream
from archivey.internal.streams.codecs.base import Codec, CodecParams, StreamCodec
from archivey.internal.streams.codecs.framed_decoder import (
    MAX_HELD_BLOCKS,
    BlockState,
    FramedDecoder,
)
from archivey.internal.streams.decompressor_stream import DecompressorStream
from archivey.types import BlockStart

_END = 0xFF


def _blocks(*parts: bytes) -> bytes:
    out = bytearray()
    for part in parts:
        assert len(part) < _END
        out += bytes([len(part)]) + part
    return bytes(out + bytes([_END]))


class _BlockDecompressor:
    """The toy format's decompressor. ``state`` is the block's number; the stream's
    first block is number 0, and a restart goes on from the number it is given."""

    def __init__(
        self, restart: BlockStart | None, *, reports: bool = True, numbered: bool = True
    ) -> None:
        self._input = bytearray()
        self._consumed = 0
        self._decoded = 0
        # Unnumbered blocks report ``None`` as their state.
        self._numbered = numbered
        self._number = 0 if restart is None or not numbered else restart.state
        assert isinstance(self._number, int)
        self._starts: list[BlockStart] = []
        self.eof = False
        self.unused_data = b""
        self.needs_input = True
        if not reports:
            self.block_starts = None  # type: ignore[assignment]

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        del max_length
        self._input += data
        out = bytearray()
        while self._input and not self.eof:
            size = self._input[0]
            if size == _END:
                self.eof = True
                self.unused_data = bytes(self._input[1:])
                break
            if len(self._input) < 1 + size:
                break
            state = self._number if self._numbered else None
            self._starts.append(BlockStart(self._consumed, self._decoded, state))
            out += self._input[1 : 1 + size]
            del self._input[: 1 + size]
            self._consumed += 1 + size
            self._decoded += size
            self._number += 1
        self.needs_input = not self.eof
        return bytes(out)

    def block_starts(self) -> list[BlockStart]:
        starts, self._starts = self._starts, []
        return starts


class _ToyCodec(StreamCodec):
    codec = Codec.LZOP
    codec_name = "toy blocks"
    concatenated = False
    restart_points = True
    made: ClassVar[list[BlockStart | None]] = []
    reports = True
    numbered = True

    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Any:
        del config
        type(self).made.append(params.restart)
        return _BlockDecompressor(
            params.restart, reports=self.reports, numbered=self.numbered
        )


def _open(codec: StreamCodec, raw: bytes, **config: Any) -> DecompressorStream:
    stream = codec.open_framed(
        io.BytesIO(raw), CodecParams(), StreamConfig(seekable=True, **config)
    )
    assert isinstance(stream, DecompressorStream)
    return stream


def _points(stream: DecompressorStream) -> list[tuple[int, int, object]]:
    return [
        (p.decompressed_offset, p.compressed_offset, p.state)
        for p in stream._seek_points
    ]


def test_every_block_with_output_after_it_is_a_seek_point() -> None:
    raw = _blocks(b"abc", b"defg", b"hi")
    with _open(_ToyCodec(), raw) as stream:
        assert stream.read() == b"abcdefghi"
        assert _points(stream) == [
            (0, 0, None),
            (3, 4, BlockState(1)),
            (7, 9, BlockState(2)),
        ]


def test_of_two_blocks_at_one_output_offset_the_later_is_kept() -> None:
    """An empty block shares its output offset with the block after it. The seek
    point there is the later block, on every pass, so a read after a seek back to the
    start does not find a second point that disagrees with the first."""
    raw = _blocks(b"abc", b"", b"", b"def", b"")
    with _open(_ToyCodec(), raw) as stream:
        assert stream.read() == b"abcdef"
        assert _points(stream) == [(0, 0, None), (3, 6, BlockState(3))]
        stream.seek(0)
        assert stream.read() == b"abcdef"
        stream.seek(4)
        assert stream.read() == b"ef"
        assert _points(stream) == [(0, 0, None), (3, 6, BlockState(3))]


class _OneByteReads(io.BytesIO):
    """A source that gives one byte per read, so each block arrives in its own
    calls."""

    @override
    def read(self, size: int | None = -1, /) -> bytes:
        return super().read(1 if size is None or size < 0 else min(size, 1))

    @override
    def readinto(self, buffer: Any, /) -> int:
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)


def test_blocks_reported_in_separate_calls_keep_the_later_too() -> None:
    """An empty block reported in a call that has no output, and the block after it
    in a later call: the point is still the later one."""
    raw = _blocks(b"abc", b"", b"def")
    stream = _ToyCodec().open_framed(
        _OneByteReads(raw), CodecParams(), StreamConfig(seekable=True)
    )
    assert isinstance(stream, DecompressorStream)
    with stream:
        assert stream.read() == b"abcdef"
        assert _points(stream) == [(0, 0, None), (3, 5, BlockState(2))]


def test_a_seek_starts_a_decompressor_at_the_block() -> None:
    """The new decompressor is built at the block, with its offsets from the start
    of the data and the state it was reported with."""
    raw = _blocks(b"abc", b"defg", b"hi")
    _ToyCodec.made.clear()
    with _open(_ToyCodec(), raw) as stream:
        assert stream.read() == b"abcdefghi"
        stream.seek(8)
        assert stream.read() == b"i"
    assert _ToyCodec.made[0] is None
    assert _ToyCodec.made[-1] == BlockStart(9, 7, 2)


class _UnnumberedCodec(_ToyCodec):
    made: ClassVar[list[BlockStart | None]] = []
    numbered = False


def test_a_block_whose_state_is_none_still_restarts_inside_the_stream() -> None:
    """A block reported with ``None`` as its state is a block, not the start of a
    further stream: the new decompressor is told where it starts."""
    raw = _blocks(b"abc", b"defg", b"hi")
    _UnnumberedCodec.made.clear()
    with _open(_UnnumberedCodec(), raw) as stream:
        assert stream.read() == b"abcdefghi"
        assert _points(stream)[-1] == (7, 9, BlockState(None))
        stream.seek(8)
        assert stream.read() == b"i"
    assert _UnnumberedCodec.made[-1] == BlockStart(9, 7, None)


def test_a_restart_counts_the_blocks_it_reports_from_its_own_start() -> None:
    """A decompressor built at a block reports offsets from that block; the points
    it adds are offsets in the whole data."""
    raw = _blocks(b"abc", b"defg", b"hi", b"jk")
    _ToyCodec.made.clear()
    stream = _ToyCodec().open_framed(
        _OneByteReads(raw), CodecParams(), StreamConfig(seekable=True)
    )
    assert isinstance(stream, DecompressorStream)
    with stream:
        assert stream.read(7) == b"abcdefg"
        assert [p[0] for p in _points(stream)] == [0, 3]
        stream.seek(4)
        assert stream.read() == b"efghijk"
        assert _ToyCodec.made[-1] == BlockStart(4, 3, 1)
        assert _points(stream) == [
            (0, 0, None),
            (3, 4, BlockState(1)),
            (7, 9, BlockState(2)),
            (9, 12, BlockState(3)),
        ]


class _SilentCodec(_ToyCodec):
    reports = False


class _UndeclaredCodec(_ToyCodec):
    restart_points = False


@pytest.mark.parametrize(
    "codec", [_SilentCodec(), _UndeclaredCodec()], ids=["silent", "undeclared"]
)
def test_a_decompressor_that_does_not_match_restart_points_is_refused(
    codec: StreamCodec,
) -> None:
    """A codec with ``restart_points`` whose decompressor reports no blocks, or one
    without it whose decompressor does, is a programming error: its blocks would
    never be seek points."""
    with pytest.raises(ArchiveyUsageError, match="restart_points"):
        _open(codec, _blocks(b"abc")).read()


def test_a_detection_probe_may_use_a_decompressor_that_reports_nothing() -> None:
    raw = _blocks(b"abc", b"def")
    with _open(_SilentCodec(), raw, probe_read_bound=4) as stream:
        assert stream.read(4) == b"abcd"


class _ShiftingDecompressor(_BlockDecompressor):
    """Reports its blocks one input byte later on every decode after the first."""

    decodes: ClassVar[int] = 0

    def __init__(self, restart: BlockStart | None, **kwargs: Any) -> None:
        super().__init__(restart, **kwargs)
        type(self).decodes += 1
        self._shift = 0 if type(self).decodes == 1 else 1

    def block_starts(self) -> list[BlockStart]:
        return [
            BlockStart(s.input_offset + self._shift, s.output_offset, s.state)
            if s.input_offset
            else s
            for s in super().block_starts()
        ]


class _ShiftingCodec(_UnnumberedCodec):
    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Any:
        del config
        return _ShiftingDecompressor(params.restart, numbered=False)


def test_two_decodes_that_put_a_block_at_different_input_offsets_raise() -> None:
    """A block that a second decode reports at another input offset, with the same
    state, is not a refinement: the seek table and the data disagree."""
    raw = _blocks(b"abc", b"defg", b"hi")
    _ShiftingDecompressor.decodes = 0
    with _open(_ShiftingCodec(), raw) as stream:
        assert stream.read() == b"abcdefghi"
        stream.seek(0)
        with pytest.raises(CorruptionError, match="do not agree"):
            stream.read()


def test_without_seek_demand_no_block_is_kept() -> None:
    """A forward read keeps no block as a seek point: the blocks it reports are
    checked and dropped."""
    raw = _blocks(b"abc", b"defg", b"hi")
    stream = _ToyCodec().open_framed(
        io.BytesIO(raw), CodecParams(), StreamConfig(seekable=False)
    )
    assert isinstance(stream, DecompressorStream)
    with stream:
        assert stream.read() == b"abcdefghi"
        assert not any(isinstance(p.state, BlockState) for p in stream._seek_points)


class _BufferingDecompressor(_BlockDecompressor):
    """Decodes every block it is fed at once and reports them all, but returns at
    most ``max_length`` bytes a call, keeping the rest for later calls."""

    def __init__(self, restart: BlockStart | None) -> None:
        super().__init__(restart)
        self._out = bytearray()
        self._ended = False

    @override
    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if not self._ended:
            self._out += super().decompress(data)
            self._ended = self.eof
        size = len(self._out) if max_length < 0 else max_length
        out = bytes(self._out[:size])
        del self._out[:size]
        # The stream ends once its last output is handed back.
        self.eof = self._ended and not self._out
        self.needs_input = not self._ended and not self._out
        return out


def test_a_block_reported_ahead_of_the_output_waits_for_it() -> None:
    """A capped call can report blocks past the output it returned; none is a seek
    point until output passes its start."""
    raw = _blocks(b"a", b"b", b"c", b"d")
    decoder = FramedDecoder(
        lambda restart: _BufferingDecompressor(restart),
        magic=_ToyCodec().stream_start(CodecParams()),
        index=_ToyCodec().stream_index(CodecParams(), StreamConfig(seekable=True)),
        restart_points=True,
    )
    first = decoder.feed(raw, 1)
    assert first.data == b"a"
    assert [p.decompressed_offset for p in first.points] == []
    second = decoder.feed(b"", 2)
    assert second.data == b"bc"
    assert [p.decompressed_offset for p in second.points] == [1, 2]


def test_blocks_reported_far_ahead_of_the_output_are_held_up_to_a_bound() -> None:
    """However many blocks a decoder reports ahead of its output, core holds a
    bounded number of them; the rest are not seek points, and the bytes are right."""
    parts = [bytes([65 + i % 26]) for i in range(5000)]
    raw = _blocks(*parts)
    decoder = FramedDecoder(
        lambda restart: _BufferingDecompressor(restart),
        magic=_ToyCodec().stream_start(CodecParams()),
        index=_ToyCodec().stream_index(CodecParams(), StreamConfig(seekable=True)),
        restart_points=True,
    )
    out = decoder.feed(raw, 1)
    assert len(decoder._held_blocks) <= MAX_HELD_BLOCKS
    data = bytearray(out.data)
    offsets = []
    while len(data) < len(parts):
        step = decoder.feed(b"", 7)
        data += step.data
        offsets += [p.decompressed_offset for p in step.points]
        assert len(decoder._held_blocks) <= MAX_HELD_BLOCKS
    assert bytes(data) == b"".join(parts)
    assert offsets == list(range(1, MAX_HELD_BLOCKS + 1))


def test_blocks_whose_output_came_in_the_same_call_are_not_capped() -> None:
    """The hold bounds blocks that output has not reached; blocks whose output a call
    already returned all become points, however many."""
    parts = [bytes([65 + i % 26]) for i in range(3 * MAX_HELD_BLOCKS)]
    decoder = FramedDecoder(
        lambda restart: _BlockDecompressor(restart),
        magic=_ToyCodec().stream_start(CodecParams()),
        index=_ToyCodec().stream_index(CodecParams(), StreamConfig(seekable=True)),
        restart_points=True,
    )
    out = decoder.feed(_blocks(*parts))
    assert out.data == b"".join(parts)
    assert [p.decompressed_offset for p in out.points] == list(range(1, len(parts)))


class _RenumberingDecompressor(_BlockDecompressor):
    """Numbers its blocks from 100 on every decode after the first: the same blocks,
    at the same offsets, with other states."""

    decodes: ClassVar[int] = 0

    def __init__(self, restart: BlockStart | None, **kwargs: Any) -> None:
        super().__init__(restart, **kwargs)
        type(self).decodes += 1
        if type(self).decodes > 1:
            self._number += 100


class _RenumberingCodec(_ToyCodec):
    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Any:
        del config
        return _RenumberingDecompressor(params.restart)


def test_two_decodes_that_give_a_block_another_state_say_so() -> None:
    """A block that a second decode reports at the same offsets with another state
    raises, and the message names the state, not the offsets, as what differs."""
    raw = _blocks(b"abc", b"defg", b"hi")
    _RenumberingDecompressor.decodes = 0
    with _open(_RenumberingCodec(), raw) as stream:
        assert stream.read() == b"abcdefghi"
        stream.seek(0)
        with pytest.raises(CorruptionError, match="another state") as caught:
            stream.read()
    assert "also at compressed offset" not in str(caught.value)


class _PluginStateCodec(_ToyCodec):
    """The toy codec with its block states checked and charged as a plugin's are."""

    plugin_block_states = True


def test_plugin_block_states_in_the_seek_table_stay_within_a_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The seek table charges a plugin's block states against a fixed total, keeps a
    spaced subset of their blocks past it, reports that once, and seeks still give
    the right bytes."""
    monkeypatch.setattr(decompressor_stream, "MAX_BLOCK_STATE_BYTES", 20 * 32)
    parts = [bytes([65 + i % 26]) for i in range(200)]
    expected = b"".join(parts)
    seen: list[Any] = []
    collector = DiagnosticCollector(on_diagnostic=seen.append)
    with _open(_PluginStateCodec(), _blocks(*parts), collector=collector) as stream:
        assert stream.read() == expected
        degraded = [d for d in seen if d.code is DiagnosticCode.SEEK_INDEX_DEGRADED]
        assert len(degraded) == 1
        assert "bytes of block states" in degraded[0].message
        charged = [p.state for p in stream._seek_points if p.state is not None]
        assert sum(s.charge for s in charged) <= 20 * 32
        assert 0 < len(charged) < len(parts) - 1
        for pos in (199, 150, 7, 120, 0, 63):
            stream.seek(pos)
            assert stream.read(5) == expected[pos : pos + 5]
