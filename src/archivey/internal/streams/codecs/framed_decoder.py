"""The decoder for a codec whose library decodes one stream at a time
(:class:`archivey.formats.Decompressor`): bzip2, zstd, LZ4, LZMA Alone, raw LZMA (a
container's LZMA coder with no declared size), Shrink, Implode and every plugin codec.
It ends a stream at its end mark, or where the input
ends for one with none (``end_input()``), and tells a following stream from trailing
data by its start (:data:`StreamStart`).
"""

from __future__ import annotations

import io
import math
import os
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, BinaryIO

from archivey.exceptions import TruncatedError
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.overrides import override
from archivey.internal.plugin_errors import codec_plugin_error
from archivey.internal.streams.codecs.framed_blocks import (
    BlockwiseFrameDecompressor,
)
from archivey.internal.streams.decompressor_stream import (
    BaseDecoder,
    BlockState,
    DecodeOut,
    Decoder,
    DecompressorStream,
    FindPoint,
    FrameChecks,
    SeekPoint,
    damaged_stream_error,
    near_stream_magic,
    release_decoder,
)
from archivey.internal.streams.streamtools.binaryio import resolve_seek
from archivey.types import BlockStart

if TYPE_CHECKING:
    from archivey.formats import Decompressor
    from archivey.internal.streams.block_ahead import BlockFinder


# A stream's magic, as the bytes each position may hold; a codec lists one per kind of
# stream that may follow the first (zstd: a frame or a skippable frame).
StreamMagic = tuple[tuple[frozenset[int], ...], ...]
# Given the bytes after a stream: True when they start another, None when more bytes are
# needed to tell, False when they do not. It may also refuse the stream by raising, as
# the LZMA Alone check does for a dictionary over ``max_decoder_memory`` and a magic
# check does for a damaged magic, so its result must not be cached or its call skipped.
StreamStart = Callable[[bytes], bool | None]

# The most output one ``FramedDecoder.flush`` call drains from a decompressor that held
# some back until the end of its input; the stream calls ``flush`` again for the rest.
_FLUSH_DRAIN_CHUNK = 65536


def stream_magic(*alternatives: tuple[bytes | range, ...]) -> StreamStart:
    """A :data:`StreamStart` matching any of ``alternatives``, per-position bytes or ranges."""
    return MagicStart(
        tuple(
            tuple(frozenset(position) for position in alternative)
            for alternative in alternatives
        )
    )


def never_starts(data: bytes) -> bool:
    """The :data:`StreamStart` of a codec that reads one stream: nothing starts another."""
    del data
    return False


def offset0_start(
    magic: Iterable[tuple[int, bytes]], concatenated: bool
) -> StreamStart:
    """How a further stream starts for a codec that declares ``magic`` as
    ``(offset, data)`` pairs: one of its offset-0 magics, or nothing when it is not
    ``concatenated`` or has none. Plugin and built-in codecs share this rule."""
    starts = [data for offset, data in magic if offset == 0]
    if not concatenated or not starts:
        return never_starts
    return stream_magic(*(tuple(bytes([b]) for b in data) for data in starts))


@dataclass(frozen=True, slots=True)
class FrameCheck:
    """A codec's test of whether a frame carries a check (``StreamCodec.frame_check``).

    ``judge`` gets the frame's first ``head`` bytes: ``True`` when the frame carries a
    check its library verifies, ``False`` when it carries none, ``None`` for a frame
    that holds no content (a zstd or LZ4 skippable frame).
    """

    head: int
    judge: Callable[[bytes], bool | None]


@dataclass(frozen=True)
class StreamIndex:
    """How a codec's further streams become seek points (zstd frames).

    Every stream after the first starts with a fresh decompressor, so its start is a
    point a seek can resume from. ``resumes_at`` is given the bytes that start such a
    stream and says whether to record its start (zstd: not a skippable frame, which
    holds no output). ``build`` reads a whole-file index without decoding (the zstd
    seek table), as :meth:`Decoder.build_index` does.
    """

    resumes_at: Callable[[bytes], bool]
    build: Callable[[BinaryIO, SeekPoint], tuple[list[SeekPoint], int | None]]


def no_file_index(
    inner: BinaryIO, last_known: SeekPoint
) -> tuple[list[SeekPoint], int | None]:
    """The :attr:`StreamIndex.build` of a codec with no index in the file: no points,
    no size."""
    del inner, last_known
    return [], None


# The :class:`StreamIndex` of a codec whose seek points are the blocks its
# decompressor reports as a decode passes them (bzip2, lzop, legacy LZ4, Snappy): no
# stream start is kept, since a further stream's first block is a point, and nothing
# indexes the blocks without decoding them.
BLOCKS_ONLY = StreamIndex(resumes_at=lambda data: False, build=no_file_index)


class MagicStart:
    """The :data:`StreamStart` that :func:`stream_magic` makes: a check of ``magic``.

    :class:`FramedDecoder` also asks it whether bytes that begin inside a short run of
    zeros are a damaged stream (:meth:`damaged`), since a damaged byte can be a zero.
    """

    def __init__(self, magic: StreamMagic) -> None:
        self.magic = magic
        # The longest alternative. A run of this many zeros is padding, not the start
        # of a damaged magic.
        self.width = max((len(alternative) for alternative in magic), default=0)

    def __call__(self, data: bytes) -> bool | None:
        return _magic_state(data, self.magic)

    def damaged(self, data: bytes) -> bool:
        """Whether ``data`` starts like a damaged stream (:func:`near_stream_magic`)."""
        return any(near_stream_magic(data, alternative) for alternative in self.magic)


def _magic_state(data: bytes, magic: StreamMagic) -> bool | None:
    """True when ``data`` starts a stream, False when it does not, None when the bytes
    so far cannot tell.

    ``None`` comes for a ``data`` that is a prefix of a magic, and also for any
    ``data`` shorter than an alternative that it does not start: such bytes cannot
    start that stream, but bytes that start like a damaged stream
    (:func:`near_stream_magic`) raise :class:`CorruptionError`, and that test needs a
    whole magic. So a short ``data`` is waited on; at the end of the source it is
    trailing data (``flush``).
    """
    for alternative in magic:
        seen = min(len(data), len(alternative))
        if all(data[i] in alternative[i] for i in range(seen)):
            return True if seen == len(alternative) else None
    undecided = False
    for alternative in magic:
        if len(data) < len(alternative):
            undecided = True
            continue
        if near_stream_magic(data, alternative):
            raise damaged_stream_error()
    return None if undecided else False


# The most blocks a decoder holds that output has not yet passed (``_block_points``).
# A decoder may report blocks ahead of its output; past this many, a further block is
# not held and is no seek point, so what core keeps does not grow with the reports.
MAX_HELD_BLOCKS = 64

# The most memory a plugin codec's block state may take
# (``weigh_plugin_block_state``). The seek table also charges the states it holds
# against ``MAX_BLOCK_STATE_BYTES`` in total, so what it keeps for a codec's states
# stays bounded whatever the data.
MAX_PLUGIN_BLOCK_STATE_BYTES = 256
# What CPython (64-bit) spends on each kind of value, before its contents; ``None``
# and the bools are shared objects and cost only the slot that holds them. Constants,
# not ``sys.getsizeof``, which PyPy does not support.
_TUPLE_BYTES = 40
_SLOT_BYTES = 8
_STR_BYTES = 49
# A str that is not ASCII: CPython stores 1, 2 or 4 bytes a character behind a larger
# header; charged as the widest, 4, so the check need not scan the characters.
_WIDE_STR_BYTES = 80
_BYTES_BYTES = 33
_INT_BYTES = 28
_FLOAT_BYTES = 24


def weigh_plugin_block_state(state: object) -> int | str:
    """The memory a plugin codec's ``BlockStart.state`` is charged, or why it is
    refused.

    The state must be ``None``, a ``bool``, ``int``, ``float``, ``str`` or ``bytes``, or
    a tuple of those (nested tuples too), taking at most
    :data:`MAX_PLUGIN_BLOCK_STATE_BYTES` of memory, charged at least as CPython spends
    it: a tuple 40 bytes and 8 a slot, an ASCII ``str`` 49 plus its length, any other
    ``str`` 80 plus 4 a character, a ``bytes`` 33 plus its length, an ``int`` 28 plus 4
    per 30 bits, a ``float`` 24, ``None`` and the bools nothing. A NaN ``float`` is
    refused, since it is not equal to itself. A tuple's slots are
    charged before its items are looked at, so a long one is refused at once. Plain
    values pickle and copy, as ``CodecCall`` must, and the bound keeps what core retains
    for a plugin's blocks small, since the seek table cannot see inside a state. The
    seek table charges the weight against ``MAX_BLOCK_STATE_BYTES`` too.
    """
    weight = 0
    pending = [state]
    while pending:
        value = pending.pop()
        # Exact types: a subclass could carry anything.
        kind = type(value)
        if isinstance(value, tuple) and kind is tuple:
            weight += _TUPLE_BYTES + _SLOT_BYTES * len(value)
            if weight <= MAX_PLUGIN_BLOCK_STATE_BYTES:
                pending.extend(value)
        elif isinstance(value, str) and kind is str:
            weight += (
                _STR_BYTES + len(value)
                if value.isascii()
                else _WIDE_STR_BYTES + 4 * len(value)
            )
        elif isinstance(value, bytes) and kind is bytes:
            weight += _BYTES_BYTES + len(value)
        elif isinstance(value, bool) or value is None:
            pass
        elif isinstance(value, int) and kind is int:
            weight += _INT_BYTES + 4 * -(-value.bit_length() // 30)
        elif isinstance(value, float) and kind is float:
            # A NaN is not equal to itself, so two decodes of one block would
            # disagree and the seek table would call an honest file corrupt.
            if math.isnan(value):
                return "state must not hold a NaN float"
            weight += _FLOAT_BYTES
        else:
            return (
                "state must be None, a bool, int, float, str or bytes, or a tuple "
                f"of those, not {kind.__name__}"
            )
        if weight > MAX_PLUGIN_BLOCK_STATE_BYTES:
            return (
                f"state must take at most {MAX_PLUGIN_BLOCK_STATE_BYTES} bytes of "
                "memory"
            )
    return weight


class FramedDecoder(BaseDecoder):
    """Decode a codec whose library decompressor stops at the end of one stream.

    ``bz2``, ``lzma`` (Alone), ``zstd`` and ``lz4.frame`` each have a one-stream
    decompressor with ``decompress(data, max_length)``, ``eof``, ``unused_data`` and
    ``needs_input``. Their file readers decide on their own what may follow a stream,
    and disagree: ``bz2.open`` ignores anything that does not decode, zstd and lz4
    raise on it. This adapter decides it the same way for all of them. Bytes that start
    ``magic`` right after a stream begin another stream (a concatenated file); bytes
    there that hold at least half of the magic, but not all, are a damaged stream and
    raise :class:`CorruptionError` (:func:`near_stream_magic`). Zeros that run to the
    end of the input are padding. Anything else ends the data and sets
    :attr:`trailing_bytes`. That includes any byte after zeros, a further stream's
    magic too: the first non-zero byte after them is where the trailing bytes start.
    One exception: a run of zeros shorter than the magic is judged with the bytes after
    it as the start of a damaged stream, since the damaged byte can be a zero.
    With an ``index`` (:class:`StreamIndex`), each further stream's start is a seek
    point, and ``start`` is the point this decoder resumes from. A codec whose stream is
    a run of independent blocks (bzip3) adds a point at each block its decompressor
    reports (``restart_points``, :class:`~archivey.formats.RestartableDecompressor`).
    Its offsets count from that decompressor's start, which this adds. Of two blocks at
    one output offset the later is kept, and a block is a point only once output follows
    it. A ``start`` at such a block (a :class:`BlockState`) builds the decompressor
    there: ``new_decompressor`` gets the block as a :class:`BlockStart`, and ``None`` at
    a stream's start. Each codec's own tool stops at zeros between streams too:
    ``bzip2``, ``zstd``, ``lz4`` and ``xz --format=lzma``, and 7-Zip for bzip2 and LZMA
    Alone. ``zstd``, ``lz4`` and ``xz --format=lzma`` also refuse zeros at the end of
    the file, which archivey accepts on purpose, as for every codec
    (``dev-docs/formats/single-file.md`` §6). A codec with no magic (LZMA Alone) passes
    a :data:`StreamStart` check of the header instead, which may raise to refuse the
    next stream. ``zero_padding=False`` hands zeros to that check too (raw LZMA, where
    7-Zip refuses any byte after the end marker).

    The first stream is handed to the library as it comes, so a file that is not this
    codec at all fails with the library's own error. An empty source, or one that ends
    inside a stream, is truncated. A decompressor with an ``end_input()`` is told where the
    input ends, which lets a stream with no end mark (legacy LZ4, Shrink with no size)
    end there. Output it held back until then comes from ``decompress(b"",
    max_length)``, called again until it sets ``eof``; asking for input instead, or
    producing nothing, leaves the stream truncated.
    """

    def __init__(
        self,
        new_decompressor: Callable[[BlockStart | None], Decompressor],
        *,
        magic: StreamStart,
        zero_padding: bool = True,
        index: StreamIndex | None = None,
        start: SeekPoint | None = None,
        frame_check: FrameCheck | None = None,
        restart_points: bool = False,
        holds_back_errors: bool = False,
        checks_before_output: bool = False,
        codec_name: str = "codec",
        plugin_states: bool = False,
        source: BinaryIO | None = None,
        block_finder: BlockFinder | None = None,
    ) -> None:
        self._new = new_decompressor
        # Finds the blocks to decode on threads (``block_ahead``), for a decompressor
        # that takes them (``read_ahead``).
        self._block_finder = block_finder
        # The data this decodes, which a handler's decompressor may read again
        # (``CodecCall.reopen_input``): only with ``plugin_states``, a handler's codec.
        self._source = source if plugin_states else None
        self._codec_name = codec_name
        self._plugin_states = plugin_states
        self._restart_points = restart_points
        self._holds_back_errors = holds_back_errors
        self._checks_before_output = checks_before_output
        # The codec's per-frame check test and what it found (``frame_checks``): the
        # first ``frame_check.head`` bytes of each stream, collected as they are fed.
        self._frame_check = frame_check
        self.frame_checks = FrameChecks() if frame_check is not None else None
        self._head = b""
        # Whether this decoder saw the current stream's start, so it can judge it: not
        # one built at a block inside a stream.
        starts_a_stream = start is None or not isinstance(start.state, BlockState)
        self._head_pending = frame_check is not None and starts_a_stream
        self._judging = self._head_pending
        # The head is judged only once its bytes are known to be the stream's own:
        # when the stream has taken all its input and still runs (``feed``), or at its
        # end when it is at least ``head`` long (``_end_stream_check``). A stream
        # shorter than that is never judged. ``_verdict`` is then the judge's answer,
        # ``None`` when it cannot tell; ``False`` is noted at once, ``True`` at the end.
        self._judged = False
        self._verdict: bool | None = None
        self._magic = magic
        self._index = index
        # Source offset just past every byte fed, and output offset just past every
        # byte produced: the bytes a feed holds are always the last ones fed, so a
        # further stream's start is at ``_fed_end`` minus what is left of them. Every
        # reassignment of ``data`` in ``feed`` must keep it a suffix: ``_held`` plus
        # the chunk, ``_next_stream`` dropping zeros from the front, and
        # ``unused_data`` at a stream's end. One that broke it would give seek points
        # the wrong source offset, which serves wrong bytes rather than raising.
        self._fed_end = start.compressed_offset if start is not None else 0
        self._produced = start.decompressed_offset if start is not None else 0
        # Where the current stream's decompressor started, in the source and in the
        # output: a ``RestartableDecompressor`` counts its blocks from there.
        self._stream_comp = self._fed_end
        self._stream_dec = self._produced
        # A block that starts here or before is the point this decoder started from.
        self._start_dec = self._produced
        # The current stream's start, recorded once the stream has output: a stream
        # with none shares its offset with the next one, and the point is the next's,
        # as in an index that lists both.
        self._pending_point: SeekPoint | None = None
        # The blocks reported that output has not yet passed, in output order, one per
        # output offset: a later block at the same offset replaces the earlier one
        # (``_block_points``). More than one when a capped call reported blocks past
        # the output it returned; at most ``MAX_HELD_BLOCKS``.
        self._held_blocks: deque[SeekPoint] = deque()
        # The furthest output offset a block of the current stream was reported at,
        # kept or not: past the stream's output at its end, the report was wrong.
        self._reported_end = 0
        # The offsets of the current stream's last reported block: a later report
        # must start further in the input, and not earlier in the output.
        self._last_block: tuple[int, int] | None = None
        # The magic-based codecs only (not LZMA Alone): they also judge a short run of
        # zeros as the start of a damaged magic.
        self._magic_start = magic if isinstance(magic, MagicStart) else None
        self._zero_padding = zero_padding
        self._blockwise = False
        restart = None
        if start is not None and isinstance(start.state, BlockState):
            restart = BlockStart(
                start.compressed_offset, start.decompressed_offset, start.state.state
            )
        self._decomp = self._build(restart, self._fed_end)
        # Looked up once per decompressor, not on every call (a plugin's decompressor
        # sits behind a wrapper whose lookups cost more): its blocks and whether it
        # checks every byte it returns (``checks_output``, a class constant).
        self._report = getattr(self._decomp, "block_starts", None)
        self._checks_output = self._checks_before_output or bool(
            getattr(self._decomp, "checks_output", False)
        )
        self._fed = False
        # Past a stream's end, looking for the next one.
        self._between = False
        # Past a stream's end, zeros have been skipped; no stream follows them.
        self._padded = False
        # Input not yet handed on: kept when an output budget ran out, or bytes after a
        # stream, fewer than a magic, waiting for the rest (``_need_more``).
        self._held = b""
        self._need_more = False
        # An error a decompressor raised after this ``feed`` already had output: the
        # output is handed back, and the next ``feed`` raises this.
        self._raise_next: Exception | None = None
        self._done = False
        # The last ``feed``'s output budget, which bounds the output ``flush`` drains.
        self._max_length = -1
        # Set once a decompressor with an ``end_input()`` has been told the input ended;
        # ``_draining`` while its held-back output is still coming (``flush``).
        self._told_end = False
        self._draining = False
        # A decode raised, or the input ended inside a stream (``damaged_unit_bit``).
        self._failed = False
        # Past a stream's end: the source offset of the bytes after it, which a
        # damaged further stream's header starts in (``damaged_unit_bit``).
        self._after_stream: int | None = None

    @override
    def stop_at_units(self) -> None:
        """Give each zstd or LZ4 frame to its library a block at a time
        (:class:`BlockwiseFrameDecompressor`, which passes any other stream's input on
        uncut). Called before the first ``feed``."""
        self._blockwise = True
        self._decomp = BlockwiseFrameDecompressor(self._decomp)

    def _build(self, restart: BlockStart | None, start: int) -> Decompressor:
        """A decompressor whose first input byte is at ``start`` in the source, built
        at ``restart`` when that is set (:meth:`_build_plain`), and given its input a
        block at a time after :meth:`stop_at_units`."""
        built = self._build_plain(restart, start)
        return BlockwiseFrameDecompressor(built) if self._blockwise else built

    def _build_plain(self, restart: BlockStart | None, start: int) -> Decompressor:
        """The codec's own decompressor. A handler's is given ``reopen_input``, which
        reads the source again from ``start`` when it can seek."""
        if not self._plugin_states:
            built: Any = self._new(restart)
            if self._block_finder is not None:
                built.read_ahead(self._block_finder, start)
            return built
        source = self._source
        new: Any = self._new
        if source is None or not source.seekable():
            return new(restart, reopen_input=None)
        return new(restart, reopen_input=lambda: _ReopenedInput(source, start))

    def recreate(self, point: SeekPoint, inner: BinaryIO) -> Decoder:
        return FramedDecoder(
            self._new,
            magic=self._magic,
            zero_padding=self._zero_padding,
            index=self._index,
            start=point,
            frame_check=self._frame_check,
            restart_points=self._restart_points,
            holds_back_errors=self._holds_back_errors,
            checks_before_output=self._checks_before_output,
            codec_name=self._codec_name,
            plugin_states=self._plugin_states,
            source=inner,
            block_finder=self._block_finder,
        )

    def _take_head(self, data: bytes) -> None:
        """Collect the current stream's first bytes, up to the check's head. They are
        judged later, once they are known to be all the stream's own."""
        check = self._frame_check
        assert check is not None
        self._head += data[: check.head - len(self._head)]
        if len(self._head) >= check.head:
            self._head_pending = False

    def _judge_head(self) -> None:
        """Judge the collected head: the caller knows it is the stream's own."""
        check = self._frame_check
        assert check is not None
        self._judged = True
        self._verdict = check.judge(self._head)

    def _end_stream_check(
        self, output_end: int, unused: bytes
    ) -> list[tuple[int, int]]:
        """Note the verdict on the stream that just ended, and return the output range
        that its check covers (``DecodeOut.checked``), if it has one. A stream shorter
        than the check's head was judged on bytes past its end, or not at all: one with
        output counts as without a check. Else its head was all its own, and its verdict
        stands. Called at every stream end, in ``feed`` and in ``flush``, so
        the verdict depends neither on how the stream ended nor on where reads fell."""
        check = self._frame_check
        if check is None or not self._judging or self.frame_checks is None:
            return []
        checked: list[tuple[int, int]] = []
        length = self._fed_end - len(unused) - self._stream_comp
        if length < check.head:
            if output_end > self._stream_dec:
                self.frame_checks.note(False)
        else:
            if not self._judged:
                self._judge_head()
            if self._verdict is not None:
                self.frame_checks.note(self._verdict)
            if self._verdict:
                checked.append((self._stream_dec, output_end))
        self._head_pending = self._judging = self._judged = False
        self._verdict = None
        return checked

    def _next_stream(self, data: bytes) -> bytes:
        """Resolve ``data`` past a stream's end: the next stream's input, or ``b""``.

        A further stream continues the output only where ``magic`` accepts it; a
        container coder that is one stream (``CodecParams.single_stream``) accepts
        none, so a further stream there is input after the end, like any other byte
        that starts no stream.
        """
        rest = data.lstrip(b"\x00") if self._zero_padding else data
        if len(rest) < len(data):
            # Zero padding is input after a stream's end, which a
            # ``refuse_input_after_end`` stream refuses (``input_after_end``).
            self._input_after_end = True
            self._padded = True
        width = self._magic_start.width if self._magic_start is not None else 0
        # A run of ``width`` zeros or more is padding whatever its length, so no more
        # than ``width`` of them are kept: the decision then does not depend on where
        # the source's chunks end.
        zeros = len(data) - len(rest)
        data = data[max(0, zeros - width) :]
        if not rest:
            self._held = data
            self._need_more = bool(data)
            return b""
        if self._padded:
            # After zeros no stream is read. Only a run shorter than the magic is still
            # judged, as a damaged magic's first bytes, which needs a magic's length.
            if 0 < zeros < width and len(data) < width:
                self._held = data
                self._need_more = True
                return b""
            self._judge_zero_run(data, zeros)
            self._past_end(rest)
            self._done = True
            return b""
        state = self._magic(rest)
        if state is None:
            self._held = data
            self._need_more = True
            return b""
        if state:
            release_decoder(self._decomp)
            self._decomp = self._build(None, self._fed_end - len(rest))
            self._report = getattr(self._decomp, "block_starts", None)
            self._checks_output = self._checks_before_output or bool(
                getattr(self._decomp, "checks_output", False)
            )
            self._between = False
            if self._frame_check is not None:
                self._head = b""
                self._head_pending = self._judging = True
                self._judged = False
            return rest
        self._past_end(rest)
        self._done = True
        return b""

    def _judge_zero_run(self, data: bytes, zeros: int) -> None:
        """Raise when ``data``, past a stream's end, starts with ``zeros`` zeros that
        begin a damaged stream.

        A damaged first byte can be a zero, which the padding strip takes for padding.
        So a run shorter than the magic is also judged as its start. ``_next_stream``
        and ``flush`` both ask, so the end of the input judges the bytes as the middle
        of the file does.
        """
        magic = self._magic_start
        if magic is not None and 0 < zeros < magic.width and magic.damaged(data):
            raise damaged_stream_error()

    def feed(self, chunk: bytes, max_length: int = -1) -> DecodeOut:
        if self._raise_next is not None:
            raise self._raise_next
        if self._done:
            return DecodeOut(b"")
        data = self._held + chunk
        self._held = b""
        self._need_more = False
        self._max_length = max_length
        self._fed = self._fed or bool(data)
        self._fed_end += len(chunk)
        # The pieces are joined once at the end: ``b"".join`` hands a lone piece back
        # as it is, and most feeds are one piece of up to a megabyte, so staging them
        # in a ``bytearray`` would cost two more passes over those bytes.
        parts: list[bytes] = []
        got = 0
        points: list[SeekPoint] = []
        checked: list[tuple[int, int]] = []
        while True:
            if max_length >= 0 and got >= max_length:
                self._held = data
                break
            limit = max_length - got if max_length >= 0 else -1
            try:
                if self._between:
                    self._after_stream = self._fed_end - len(data)
                    data = self._next_stream(data)
                    if self._between or self._done:
                        break
                    self._stream_comp = self._fed_end - len(data)
                    self._stream_dec = self._produced + got
                    if self._index is not None and self._index.resumes_at(data):
                        self._pending_point = SeekPoint(
                            self._produced + got, self._fed_end - len(data)
                        )
                if self._head_pending and data:
                    self._take_head(data)
                produced = self._decomp.decompress(data, limit)
                ended = self._decomp.eof
                if (
                    not ended
                    and self._judging
                    and not self._judged
                    and not self._head_pending
                    and (
                        self._decomp.needs_input
                        or (limit >= 0 and len(produced) >= limit)
                    )
                ):
                    # The stream still runs after taking every byte fed, or after a
                    # read it filled: its head is its own. Output alone says nothing:
                    # a decoder may report its stream's end on the next call, still
                    # holding the next stream's bytes. ``False`` is noted now, not
                    # at its end: a lower level is never wrong, should a seek drop this
                    # decoder first.
                    self._judge_head()
                    if self._verdict is False:
                        assert self.frame_checks is not None
                        self.frame_checks.note(False)
            except Exception as exc:
                self._failed = True
                # Bytes decoded before an error are handed back, not lost with it
                # (``dev-docs/topics/member-streams.md`` §2): the next feed raises. That
                # covers a damaged next stream's start too, after an earlier stream's
                # output. A check that passed in this call is handed back the same way,
                # also when its stream's output was handed out before.
                if not got and not checked:
                    raise
                self._raise_next = exc
                break
            if produced and self._pending_point is not None:
                points.append(self._pending_point)
                self._pending_point = None
            if produced:
                if type(produced) is not bytes:
                    # Count what is handed on: a view of wider items has more bytes
                    # than items. ``join`` would copy such a piece anyway.
                    produced = memoryview(produced).tobytes()
                parts.append(produced)
                got += len(produced)
            points += self._block_points(self._produced + got)
            data = b""
            if ended:
                # lz4 reports no leftover as None rather than b"".
                data = self._decomp.unused_data or b""
                checked += self._end_stream_check(self._produced + got, data)
                self._end_held_blocks(self._produced + got)
                self._between = True
                continue
            if self._decomp.needs_input or not produced:
                break
        self._produced += got
        return DecodeOut(b"".join(parts), points, checked)

    def flush(self) -> DecodeOut:
        # An error held back behind earlier output raises here too, should the input end
        # before the next feed.
        if self._raise_next is not None:
            raise self._raise_next
        if self._done:
            return DecodeOut(b"")
        if self._between:
            # The file ends inside the bytes held after this stream. A short run of
            # zeros and the bytes after it can still be a magic wide, and a damaged
            # stream (as in ``_next_stream``). The width counts from the first zero:
            # ``\x00Zh9`` is a bzip2 magic wide and raises. Fewer bytes than that,
            # zeros included, are too short to tell, so they are what follows this
            # one. ``_held`` keeps at most ``width`` zeros (``_next_stream``), so the
            # capped count decides ``zeros < width`` exactly as the uncapped one does.
            held = self._held
            self._after_stream = self._fed_end - len(held)
            if self._zero_padding:
                self._judge_zero_run(held, len(held) - len(held.lstrip(b"\x00")))
            self._past_end(held)
            self._held = b""
            self._done = True
            return DecodeOut(b"")
        if not self._told_end:
            self._end_input()
        output = self._drain() if self._told_end else b""
        points = self._block_points(self._produced + len(output))
        self._draining = False
        checked: list[tuple[int, int]] = []
        if self._decomp.eof:
            checked = self._end_stream_check(
                self._produced + len(output), self._decomp.unused_data or b""
            )
            self._end_held_blocks(self._produced + len(output))
            # A stream with no end mark ended with its input, so no stream follows
            # it: any byte it did not use is after its end.
            self._past_end(self._decomp.unused_data or b"")
            self._done = True
        elif output and not self._decomp.needs_input:
            # More held-back output follows: the stream calls ``flush`` again.
            self._draining = True
        elif self._pending_error is None:
            self._pending_error = TruncatedError(
                "File is truncated" if self._fed else "File is empty"
            )
        self._failed = self._failed or self._pending_error is not None
        self._produced += len(output)
        return DecodeOut(output, points, checked)

    def _block_points(self, output_end: int) -> list[SeekPoint]:
        """Seek points at the blocks the decompressor reported since the last call, for
        a codec with ``restart_points`` when the stream keeps seek points (an
        ``index``). ``output_end`` is the output offset just past every byte decoded.

        A block is a point once output passes its start: until then it is held, and a
        later block at the same output offset replaces it. A capped call may report
        several blocks past the output it returned; each waits for its own output, up
        to ``MAX_HELD_BLOCKS`` held at once, past which a block is no seek point. Every
        pass then offers the same point at an output offset, the later block, whichever
        call reported each (``DecodeOut``). A block at or before the point this decoder
        started from is not offered again. Every report is checked, kept or not: a block
        whose offsets are not ``int`` offsets in what this decompressor was fed, or, for
        a plugin codec, whose state is not a small plain value
        (:func:`weigh_plugin_block_state`), is the codec's bug, and raises
        ``ArchiveyUsageError`` here rather than a confusing error at a later seek.
        """
        # A detection probe's decompressor may report none
        # (``StreamCodec.checked_decompressor``).
        report = self._report
        if not self._restart_points or report is None:
            return []
        # Drained even without an index, so a read that keeps no points holds none.
        starts: list[BlockStart] = report()
        if not isinstance(starts, list):
            raise codec_plugin_error(
                f"{self._codec_name}: block_starts() must return a list of "
                f"BlockStart, not {type(starts).__name__}"
            )
        charges = []
        for block in starts:
            charges.append(self._check_block(block))
            self._reported_end = max(
                self._reported_end, self._stream_dec + block.output_offset
            )
        if self._index is None:
            return []
        points: list[SeekPoint] = []
        held = self._held_blocks
        for block, charge in zip(starts, charges, strict=True):
            point = SeekPoint(
                self._stream_dec + block.output_offset,
                self._stream_comp + block.input_offset,
                BlockState(block.state, charge),
            )
            if point.decompressed_offset <= self._start_dec:
                continue
            if held and held[-1].decompressed_offset == point.decompressed_offset:
                # The same output offset (reports come in input order, and output
                # offsets do not go back: _check_block): the later block wins.
                held[-1] = point
                continue
            # A held block that output has passed, before this one's offset, can no
            # longer be replaced: it is a point now, and frees its slot.
            while (
                held
                and held[0].decompressed_offset < output_end
                and held[0].decompressed_offset < point.decompressed_offset
            ):
                points.append(held.popleft())
            if len(held) < MAX_HELD_BLOCKS:
                held.append(point)
            # Else the block is not held: no seek point, which a later pass may
            # still offer, as a missing point never disagrees with a kept one.
        while held and held[0].decompressed_offset < output_end:
            points.append(held.popleft())
        return points

    def _end_held_blocks(self, stream_end: int) -> None:
        """At a stream's end, drop the blocks still held: one at ``stream_end`` is
        where the next stream or the end of the output starts, and gets no point.
        A block reported past it, held or not and whether or not the read keeps
        blocks, lies outside any output this stream gave: a report the codec got
        wrong, refused here."""
        reported_end, self._reported_end = self._reported_end, 0
        self._last_block = None
        if reported_end > stream_end:
            raise codec_plugin_error(
                f"{self._codec_name}: block_starts() reported a bad block: "
                "output_offset is past the stream's output"
            )
        self._held_blocks.clear()

    def _check_block(self, block: BlockStart) -> int:
        """Refuse a reported block whose input offset is not in the input fed so far,
        whose output offset is not a non-negative ``int`` (a block may start past the
        output a capped call returned), that is out of order (its input offset not past
        the last block's, or its output offset before it), or, for a plugin codec, whose
        state is not a small plain value. Returns what the seek table charges for the
        state: its
        weight for a plugin codec, else 0."""
        fed = self._fed_end - self._stream_comp
        problem = None
        charge = 0
        # Only the field and the rule go in the message: a rejected value's repr may
        # be long, or raise.
        if type(block) is not BlockStart:
            problem = f"it is a {type(block).__name__}, not a BlockStart"
        elif type(block.input_offset) is not int or not 0 <= block.input_offset <= fed:
            problem = (
                f"input_offset must be an int from 0 to {fed}, the bytes this "
                "decompressor has been fed"
            )
        elif type(block.output_offset) is not int or block.output_offset < 0:
            problem = "output_offset must be a non-negative int"
        elif self._last_block is not None and (
            block.input_offset <= self._last_block[0]
            or block.output_offset < self._last_block[1]
        ):
            problem = (
                "blocks must come in order: each input_offset past the last block's, "
                "and each output_offset at or past it"
            )
        elif self._plugin_states:
            weight = weigh_plugin_block_state(block.state)
            if isinstance(weight, str):
                problem = weight
            else:
                charge = weight
        if problem is not None:
            raise codec_plugin_error(
                f"{self._codec_name}: block_starts() reported a bad block: {problem}"
            )
        self._last_block = (block.input_offset, block.output_offset)
        return charge

    def _end_input(self) -> None:
        """Tell the decompressor, when it has an ``end_input()``, that the input ended.

        ``end_input()`` returns nothing: output it held back until the end comes from
        ``decompress(b"", max_length)`` (``_drain``), bounded like any other. Its error
        is the decoder's pending error.
        """
        end_input = getattr(self._decomp, "end_input", None)
        if end_input is None:
            return
        self._told_end = True
        try:
            if end_input():
                raise codec_plugin_error(
                    f"{self._codec_name}: end_input() returned output; it returns none"
                )
        except Exception as exc:  # noqa: BLE001 - the codec's error, raised later
            self._pending_error = exc

    def _drain(self) -> bytes:
        """The next piece of the output a decompressor held back until the end of its
        input, at most ``_FLUSH_DRAIN_CHUNK`` bytes and the last ``feed``'s budget."""
        if self._pending_error is not None or self._decomp.eof:
            return b""
        limit = _FLUSH_DRAIN_CHUNK
        if self._max_length > 0:
            limit = min(limit, self._max_length)
        return self._decomp.decompress(b"", limit)

    @property
    @override
    def drains_after_flush(self) -> bool:
        return self._draining

    @property
    def damaged_unit_bit(self) -> int | None:
        """Once a decode raised, the source bit where the unit that failed starts:
        for a damaged further stream header (any codec this decodes), the bytes after
        the ended stream; within a stream, the failed unit's start where the
        decompressor knows it (``unit_start``: bzip2 one block at a time), or the
        stream's start for a codec whose streams are frames (zstd, LZ4). Else
        ``None``, as once the stream ended cleanly. Salvage starts its search for
        the next segment there (``codecs.segments``)."""
        if self._done:
            return None
        if self._between:
            # Raised past a stream's end: a further stream's header is damaged, so
            # the unit that failed starts with the bytes after the stream.
            at = self._after_stream
            return None if at is None else 8 * at
        unit = getattr(self._decomp, "unit_start", None)
        if unit is not None:
            return 8 * self._stream_comp + unit
        return 8 * self._stream_comp if self._failed_in_frame else None

    @property
    def damaged_unit_offset(self) -> int | None:
        """The output offset where the frame :attr:`damaged_unit_bit` names starts;
        ``None`` for a codec whose units are not frames."""
        if self._between and not self._done and self._frame_check is not None:
            return self._produced
        return self._stream_dec if self._failed_in_frame else None

    @property
    def _failed_in_frame(self) -> bool:
        """Whether a decode failed inside a frame, of a codec that has them: one whose
        streams each say whether they carry a check (``frame_check``)."""
        return (
            self._failed
            and self._frame_check is not None
            and not self._between
            and not self._done
        )

    @property
    def checks_every_byte(self) -> bool:
        """Whether every byte this decoder hands out has passed a block check: its
        codec says so (``checks_before_output``), or its decompressor
        (``checks_output``: bzip2 one block at a time)."""
        return self._checks_output

    @property
    @override
    def holds_back_errors(self) -> bool:
        # A raise here comes only after the bytes earlier calls gave (``_raise_next``),
        # a damaged next stream's start included, so the decoder holds back errors
        # when its codec declares that its decompressors do.
        return self._holds_back_errors

    @property
    def finished(self) -> bool:
        return self._done

    @property
    @override
    def needs_input(self) -> bool:
        if self._raise_next is not None:
            return False
        if self._done or self._draining:
            return True
        if self._held:
            return self._need_more
        return self._between or self._decomp.needs_input

    @override
    def build_index(
        self, inner: BinaryIO, last_known: SeekPoint
    ) -> tuple[list[SeekPoint], int | None]:
        if self._index is None:
            return [], None
        return self._index.build(inner, last_known)


class _ReopenedInput(io.RawIOBase):
    """:meth:`archivey.formats.CodecCall.reopen_input`: ``source`` read again from
    ``start``, as a reader of its own at offset 0. Each read puts ``source`` back where
    it was, so the decode that holds it does not move."""

    def __init__(self, source: BinaryIO, start: int) -> None:
        super().__init__()
        self._source = source
        self._start = start
        self._position = 0

    def _check_open(self) -> None:
        if self.closed:
            raise ValueError("I/O operation on closed file.")

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return True

    @override
    def tell(self) -> int:
        self._check_open()
        return self._position

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._check_open()
        self._position = resolve_seek(
            offset, whence, pos=self._position, end=self._length
        )
        return self._position

    def _length(self) -> int:
        source = self._source
        back = source.tell()
        try:
            return source.seek(0, io.SEEK_END) - self._start
        finally:
            source.seek(back)

    @override
    def readinto(self, buffer: Any) -> int:
        self._check_open()
        source = self._source
        # Released before returning: under PyPy a view left to the collector keeps
        # ``read()``'s bytearray from shrinking to what arrived (``BufferError``).
        with memoryview(buffer) as raw, raw.cast("B") as view:
            back = source.tell()
            try:
                source.seek(self._start + self._position)
                data = source.read(len(view))
            finally:
                source.seek(back)
            n = len(data)
            view[:n] = data
        self._position += n
        return n


def FramedDecompressorStream(
    path: str | os.PathLike[str] | BinaryIO,
    new_decompressor: Callable[[BlockStart | None], Decompressor],
    *,
    codec_name: str,
    magic: StreamStart,
    zero_padding: bool = True,
    index: StreamIndex | None = None,
    collector: DiagnosticCollector | None = None,
    report_trailing_data: bool = False,
    refuse_input_after_end: bool = False,
    frame_check: FrameCheck | None = None,
    restart_points: bool = False,
    holds_back_errors: bool = False,
    checks_before_output: bool = False,
    plugin_states: bool = False,
    file_index: bool = True,
    source_origin: int = 0,
    find_point: FindPoint | None = None,
    owns_inner: bool = False,
    block_finder: BlockFinder | None = None,
) -> DecompressorStream:
    """Decode a one-stream library decompressor's codec.

    Forward-only with an O(n) rewind, unless ``index`` makes its streams seek points or
    ``find_point`` finds one (:class:`DecompressorStream`).
    ``source_origin`` is ``StreamConfig.source_origin``, for the offsets messages name.
    """
    return DecompressorStream(
        path,
        make_decoder=lambda point, inner: FramedDecoder(
            new_decompressor,
            magic=magic,
            zero_padding=zero_padding,
            index=index,
            start=point,
            frame_check=frame_check,
            restart_points=restart_points,
            holds_back_errors=holds_back_errors,
            checks_before_output=checks_before_output,
            codec_name=codec_name,
            plugin_states=plugin_states,
            source=inner,
            block_finder=block_finder,
        ),
        collector=collector,
        codec_name=codec_name,
        report_trailing_data=report_trailing_data,
        refuse_input_after_end=refuse_input_after_end,
        file_index=file_index,
        source_origin=source_origin,
        find_point=find_point,
        owns_inner=owns_inner,
        block_finder=block_finder,
    )
