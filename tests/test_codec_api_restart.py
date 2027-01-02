"""A plugin codec whose stream is a run of blocks (``CodecHandler.restart_points``): a
seek starts a new decompressor at a block it reported, through ``CodecCall.restart``.

The codec here is a toy: ``BLK1``, then blocks of a length byte and that many bytes,
stored, then a ``0xFF`` byte. Each block's state is its number, so the test can see
which block a restart was built at.
"""

from __future__ import annotations

import io
import pickle
import tarfile
from collections.abc import Callable, Iterator
from typing import ClassVar

import pytest

from archivey import ArchiveFormat, ArchiveyUsageError, open_archive, open_stream
from archivey.exceptions import PluginError, TruncatedError
from archivey.formats import (
    BlockStart,
    CodecCall,
    CodecHandler,
    Magic,
    RestartableDecompressor,
    register_codec,
)
from archivey.internal.plugin_registration import registration_scope
from archivey.internal.salvage_segments import counts_exactly
from archivey.types import StreamFormat, Verification
from tests.memory_util import traced_peak

_MAGIC = b"BLK1"
_END = 0xFF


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
    stream_format = StreamFormat("blk")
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
            pytest.raises(PluginError, match="restart_points"),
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


class _DamageDecompressor(BlockDecompressor):
    """Decodes the blocks before a block that starts with ``!``, the damage, and
    gives at most ``max_length`` bytes a call. A call that asks past the good bytes
    raises and gives none of them, as a standard-library decoder does; with
    ``holds_back`` the good bytes come first and the call after them raises."""

    def __init__(self, restart: BlockStart | None, *, holds_back: bool) -> None:
        super().__init__(restart)
        self._holds_back = holds_back
        self._out = bytearray()
        self._damaged = False

    @property
    def needs_input(self) -> bool:
        return not self.eof and not self._damaged and not self._out

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        self._in += data
        if not self._damaged:
            bang = self._in.find(b"!")
            if bang >= 0:
                # The damaged block's length byte is just before its ``!``.
                del self._in[bang - 1 :]
                self._damaged = True
            self._out += super().decompress(b"")
        asks_past = max_length < 0 or max_length > len(self._out)
        if self._damaged and asks_past and (not self._holds_back or not self._out):
            raise ValueError("damaged block")
        want = len(self._out) if max_length < 0 else max_length
        out = bytes(self._out[:want])
        del self._out[:want]
        return out


class _HoldsBackHandler(BlockHandler):
    holds_back_errors = True

    def decompressor(self, call: CodecCall) -> RestartableDecompressor:
        BlockHandler.calls.append(call)
        return _DamageDecompressor(call.restart, holds_back=self.holds_back_errors)


class _DoesNotHoldBackHandler(_HoldsBackHandler):
    holds_back_errors = False


@pytest.mark.parametrize(
    ("handler", "decoders"), [(_HoldsBackHandler, 1), (_DoesNotHoldBackHandler, 2)]
)
def test_the_good_bytes_before_damage_come_back_once_or_by_a_second_decode(
    handler: type[CodecHandler], decoders: int
) -> None:
    """Both codecs hand back every byte before the damage, then raise. With
    ``holds_back_errors`` they come from the one decoder; without it, a decoder that
    drops a failing call's output, archivey decodes up to the damage again."""
    BlockHandler.calls.clear()
    raw = blk_compress(b"good", b"more", b"!bad", b"tail")
    got = bytearray()
    with registration_scope():
        register_codec(handler)
        with (
            open_stream(io.BytesIO(raw), format="blk", seekable=True) as stream,
            pytest.raises(ValueError, match="damaged block"),
        ):
            while chunk := stream.read(3):
                got += chunk
    assert got == b"goodmore"
    assert len(BlockHandler.calls) == decoders


class _ChecksAtTheEndHandler(BlockHandler):
    checks_content = True


class _ChecksBlocksHandler(_ChecksAtTheEndHandler):
    checks_before_output = True


@pytest.mark.parametrize("handler", [_ChecksAtTheEndHandler, _ChecksBlocksHandler])
def test_what_a_codec_checked_before_it_returned_it_is_verified(
    handler: type[CodecHandler],
) -> None:
    """A member of a TAR in the codec's stream, cut inside its second member: only the
    codec that checks each block first has verified the member by then. A salvage
    search trusts such a codec's offsets after damage too."""
    tar = io.BytesIO()
    with tarfile.open(fileobj=tar, mode="w") as made:
        for name in ("a", "b"):
            info = tarfile.TarInfo(name)
            info.size = 600
            made.addfile(info, io.BytesIO(name.encode() * 600))
    data = tar.getvalue()
    raw = blk_compress(*(data[i : i + 200] for i in range(0, len(data), 200)))[:2500]
    checked = handler.checks_before_output
    with registration_scope():
        register_codec(handler)
        with open_archive(
            io.BytesIO(raw), format=ArchiveFormat("tar", "blk")
        ) as archive:
            report = archive.members_report()
            assert isinstance(report.error, TruncatedError)
            member = report.members[0]
            assert archive.read(member) == b"a" * 600
            assert (member.verified is Verification.CHECKSUM) is checked
        assert counts_exactly(StreamFormat("blk")) is checked


def test_a_codec_that_checks_first_has_to_say_it_checks() -> None:
    class Contradicts(BlockHandler):
        checks_before_output = True

    with (
        registration_scope(),
        pytest.raises(ArchiveyUsageError, match="needs checks_content = True"),
    ):
        register_codec(Contradicts)


class _Opaque:
    """Hashable, but not a plain value."""


class _NoRepr:
    """Hashable, not a plain value, and fails to print."""

    def __repr__(self) -> str:
        raise RuntimeError("no repr")


class _BadReportDecompressor(BlockDecompressor):
    """Reports its second block as ``bad`` says."""

    bad: ClassVar[dict[str, object]] = {}

    def __init__(self, restart: BlockStart | None) -> None:
        if restart is not None and restart.state == self.bad.get("state", 1):
            # Built at the block it reported with the substituted state.
            restart = BlockStart(restart.input_offset, restart.output_offset, 1)
        super().__init__(restart)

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
        {"state": _Opaque()},
        {"state": frozenset({1})},
        {"state": b"x" * 224},
        {"state": (1.5,) * 31},
        {"state": _NoRepr()},
        {"state": "\U0001f600" * 60},
        {"state": (1, ("x" * 300,))},
        {"state": float("nan")},
        {"state": (1, (float("nan"),))},
        {"input_offset": 0},
    ],
    ids=[
        "negative input",
        "negative output",
        "str input",
        "float output",
        "bool input",
        "input past the fed bytes",
        "object state",
        "frozenset state",
        "long bytes state",
        "many floats state",
        "state that fails to print",
        "non-BMP str state",
        "long nested state",
        "NaN state",
        "nested NaN state",
        "input going back",
    ],
)
@pytest.mark.parametrize("seekable", [True, False], ids=["seekable", "forward"])
def test_a_block_start_that_is_not_in_the_data_is_refused(
    bad: dict[str, object], seekable: bool
) -> None:
    """A ``BlockStart`` must name offsets of the data fed and decoded so far, and a
    small state of plain values, whether or not the read keeps it."""
    _BadReportDecompressor.bad = bad
    with registration_scope():
        register_codec(_BadReportHandler)
        with (
            pytest.raises(PluginError, match=r"blk: block_starts\(\) reported"),
            open_stream(
                io.BytesIO(blk_compress(*_BLOCKS)), format="blk", seekable=seekable
            ) as stream,
        ):
            stream.read()


@pytest.mark.parametrize(
    "state",
    [None, True, -(2**64), 1.5, "a" * 100, b"b" * 223, (1, (b"c", None), 2.5)],
)
def test_a_state_of_plain_values_restarts_and_its_call_pickles(
    state: object,
) -> None:
    _BadReportDecompressor.bad = {"state": state}
    calls: list[CodecCall] = []

    class Handler(_BadReportHandler):
        def decompressor(self, call: CodecCall) -> RestartableDecompressor:
            calls.append(call)
            return _BadReportDecompressor(call.restart)

    with registration_scope():
        register_codec(Handler)
        with open_stream(
            io.BytesIO(blk_compress(*_BLOCKS)), format="blk", seekable=True
        ) as stream:
            assert stream.read() == _DATA
            stream.seek(_OUT[1] + 2)
            assert stream.read(3) == _DATA[_OUT[1] + 2 : _OUT[1] + 5]
    assert calls[-1].restart == BlockStart(_IN[1], _OUT[1], state)
    assert pickle.loads(pickle.dumps(calls[-1])) == calls[-1]


def test_a_seek_into_the_first_block_starts_from_the_stream_start(blk: None) -> None:
    """The first block is where the stream starts, so its seek point is the stream
    start, with no ``restart``."""
    with open_stream(io.BytesIO(blk_compress(*_BLOCKS)), seekable=True) as stream:
        assert stream.read() == _DATA
        stream.seek(3)
        assert stream.read(4) == _DATA[3:7]
    assert BlockHandler.calls[-1].restart is None
    assert len(BlockHandler.calls) > 1


def test_a_long_tuple_state_is_refused_before_its_items_are_walked() -> None:
    """A tuple whose slots alone pass the limit is refused without copying them."""
    from archivey.internal.streams.codecs.framed_decoder import (
        weigh_plugin_block_state,
    )

    state = (None,) * 1_000_000
    assert isinstance(weigh_plugin_block_state(state), str)
    assert traced_peak(lambda: weigh_plugin_block_state(state)) < 100_000


@pytest.mark.parametrize(
    ("state", "fits"),
    [
        ("a" * 207, True),
        ("a" * 208, False),
        ("\u00e9" * 44, True),
        ("\u00e9" * 45, False),
        ((1 << 30) - 1, True),
    ],
    ids=[
        "ascii at the limit",
        "ascii past it",
        "non-ascii at the limit",
        "non-ascii past it",
        "one-digit int",
    ],
)
def test_a_str_state_is_weighed_by_its_widest_storage(
    state: object, fits: bool
) -> None:
    from archivey.internal.streams.codecs.framed_decoder import (
        weigh_plugin_block_state,
    )

    assert isinstance(weigh_plugin_block_state(state), int) is fits


class _NotBlockStartDecompressor(BlockDecompressor):
    def block_starts(self) -> list[BlockStart]:
        return [(0, 0, None)] if super().block_starts() else []  # type: ignore[list-item]


class _NotBlockStartHandler(BlockHandler):
    def decompressor(self, call: CodecCall) -> RestartableDecompressor:
        return _NotBlockStartDecompressor(call.restart)


def test_a_report_that_is_not_a_block_start_is_refused() -> None:
    with registration_scope():
        register_codec(_NotBlockStartHandler)
        with (
            pytest.raises(PluginError, match="tuple, not a BlockStart"),
            open_stream(io.BytesIO(blk_compress(*_BLOCKS)), format="blk") as stream,
        ):
            stream.read()


class _BackwardDecompressor(BlockDecompressor):
    """Reports its third block at output offset 1: before the second block's."""

    def block_starts(self) -> list[BlockStart]:
        return [
            BlockStart(s.input_offset, 1, s.state) if s.state == 2 else s
            for s in super().block_starts()
        ]


class _BackwardHandler(BlockHandler):
    def decompressor(self, call: CodecCall) -> RestartableDecompressor:
        return _BackwardDecompressor(call.restart)


@pytest.mark.parametrize("seekable", [True, False], ids=["seekable", "forward"])
def test_a_block_reported_before_the_last_in_the_output_is_refused(
    seekable: bool,
) -> None:
    """Blocks come in order: one whose output offset goes back is the codec's bug,
    refused rather than held out of order."""
    with registration_scope():
        register_codec(_BackwardHandler)
        with (
            pytest.raises(PluginError, match="blocks must come in order"),
            open_stream(
                io.BytesIO(blk_compress(*_BLOCKS)), format="blk", seekable=seekable
            ) as stream,
        ):
            stream.read()


class _NotListReportDecompressor(BlockDecompressor):
    """Returns its report as ``wrap`` makes it."""

    wrap: ClassVar[Callable[[list[BlockStart]], object]] = list

    def block_starts(self) -> list[BlockStart]:
        return type(self).wrap(super().block_starts())  # type: ignore[return-value]


class _NotListReportHandler(BlockHandler):
    def decompressor(self, call: CodecCall) -> RestartableDecompressor:
        return _NotListReportDecompressor(call.restart)


@pytest.mark.parametrize(
    ("wrap", "kind"),
    [(lambda starts: None, "NoneType"), (tuple, "tuple")],
    ids=["None", "tuple"],
)
@pytest.mark.parametrize("seekable", [True, False], ids=["seekable", "forward"])
def test_a_report_that_is_not_a_list_is_refused(
    wrap: Callable[[list[BlockStart]], object], kind: str, seekable: bool
) -> None:
    """``block_starts()`` returns a list; anything else is the codec's bug, refused
    with its name rather than a ``TypeError`` from core."""
    _NotListReportDecompressor.wrap = wrap
    with registration_scope():
        register_codec(_NotListReportHandler)
        with (
            pytest.raises(
                PluginError,
                match=r"blk: block_starts\(\) must return a list of BlockStart, "
                f"not {kind}",
            ),
            open_stream(
                io.BytesIO(blk_compress(*_BLOCKS)), format="blk", seekable=seekable
            ) as stream,
        ):
            stream.read()


class _FarAheadDecompressor(BlockDecompressor):
    """Reports every block's output offset 10**9 too far: past any output."""

    def block_starts(self) -> list[BlockStart]:
        return [
            BlockStart(s.input_offset, s.output_offset + 10**9, s.state)
            for s in super().block_starts()
        ]


class _FarAheadHandler(BlockHandler):
    def decompressor(self, call: CodecCall) -> RestartableDecompressor:
        return _FarAheadDecompressor(call.restart)


@pytest.mark.parametrize("seekable", [True, False], ids=["seekable", "forward"])
def test_a_block_past_the_streams_output_is_refused_at_its_end(seekable: bool) -> None:
    """A block reported past any output the stream produces is the codec's bug,
    found when the stream ends, whether or not the read keeps blocks."""
    with registration_scope():
        register_codec(_FarAheadHandler)
        with (
            pytest.raises(PluginError, match="past the stream's output"),
            open_stream(
                io.BytesIO(blk_compress(*_BLOCKS)), format="blk", seekable=seekable
            ) as stream,
        ):
            stream.read()


class _LateDecompressor(BlockDecompressor):
    """Reports no block until the stream ends, then every one: each in a later call
    than the one that returned its output, as a codec does whose block state is known
    only after the block (a 9-bit ``.Z`` stream's layout)."""

    def block_starts(self) -> list[BlockStart]:
        return super().block_starts() if self.eof else []


class _LateHandler(BlockHandler):
    def decompressor(self, call: CodecCall) -> RestartableDecompressor:
        BlockHandler.calls.append(call)
        return _LateDecompressor(call.restart)


def test_a_block_reported_after_its_output_is_still_a_seek_point() -> None:
    BlockHandler.calls.clear()
    with registration_scope():
        register_codec(_LateHandler)
        with open_stream(
            io.BytesIO(blk_compress(*_BLOCKS)), format="blk", seekable=True
        ) as stream:
            assert stream.read() == _DATA
            target = _OUT[5] + 3
            stream.seek(target)
            assert stream.read(4) == _DATA[target : target + 4]
    assert BlockHandler.calls[-1].restart == BlockStart(_IN[5], _OUT[5], 5)
