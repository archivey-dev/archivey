"""Unix ``compress`` (``.Z``, LZW) as a :class:`~archivey.formats.CodecHandler`.

The format has no end marker: the stream ends where its input ends. Each CLEAR code
starts a new dictionary, so a decode can start at one, given the header's parameters:
the handler sets ``restart_points``, and its decompressor reports each CLEAR as a
:class:`~archivey.formats.BlockStart`. A backward seek then decodes from the nearest
CLEAR archivey kept, not from the start of the file.

This module uses public archivey names only, as a codec outside archivey would: it
leaves core with the legacy formats (``openspec/changes/plugin-platform``). Until the
manifest exists, core's codec table names :class:`UnixCompressHandler` and loads it on
the first decode (``internal/streams/codecs/core_handler.py``).
"""

from __future__ import annotations

import typing
from typing import TYPE_CHECKING, cast

from archivey.exceptions import TruncatedError
from archivey.formats import BlockStart, CodecCall, CodecHandler, Magic
from archivey.internal.streams.codecs.unix_compress_decoder import (
    Decompressor as PythonLzw,
)
from archivey.speedups import LzwDecompressor, LzwFactory

# ``typing.override`` (Python 3.12) where there is one. A codec written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

_NINE_BITS = 9
# The most CLEARs a 9-bit stream keeps from before its table first fills
# (UnixCompressDecompressor). compress writes a CLEAR only once the table is full, so a
# real stream has none. Past this many, such a CLEAR is no seek point, except one at the
# output offset of the last CLEAR kept, which takes its place.
_MAX_CLEARS_BEFORE_FILL = 64
# Before the first fill every code is 9 bits and a CLEAR pads to a group of 8 codes (9
# bytes). The table fills at 256 codes after a CLEAR (or the header), so the stretch
# from one CLEAR to the next filled it if it spans 257 codes or more: 33 groups.
_FILLING_STRETCH_BYTES = 33 * 9
_HEADER_SIZE = 3


class UnixCompressHandler(CodecHandler):
    """``.Z``: archivey-speedups' ``lzw`` kernel, else the Python decoder."""

    # No ``stream_format``: ``.Z`` keeps the built-in ``StreamFormat.UNIX_COMPRESS``,
    # which a handler cannot declare and ``register_codec`` would refuse. Core's table
    # gives it (``core_handler``).
    magic = (Magic(0, b"\x1f\x9d"),)
    # The stream ends with its input, so nothing can follow it.
    concatenated = False
    restart_points = True
    # A bad code raises only once the bytes before it are handed out.
    holds_back_errors = True

    @override
    def decompressor(self, call: CodecCall) -> UnixCompressDecompressor:
        make: LzwFactory = call.speedup("lzw") or PythonLzw
        return UnixCompressDecompressor(make, call.restart)


class UnixCompressDecompressor:
    """One ``.Z`` stream's decoder, from the start or from a CLEAR
    (:class:`~archivey.formats.RestartableDecompressor`).

    A block's ``state`` is the header's maximum code width and block mode, and, for a
    9-bit stream, the layout the stream took when its table filled. Only a 9-bit
    stream has two layouts (``unix_compress_decoder``, ``_NINE_BIT_PROBE_BYTES``); the
    decoder settles it from the bytes after the first fill and keeps it. A decoder
    restarted after that fill must be given it, as it would probe again at its own first
    fill and could settle another way; one restarted before the fill settles it the same
    way either way. Every decode must report an equal state for a block, and a call can
    pass a CLEAR before the layout is known. So a 9-bit stream holds each CLEAR until
    the layout is settled, and reports it then, a call or more later, with the layout
    as its state (``None`` for a stream whose table never fills). Of the CLEARs before
    the first fill it keeps the first ``_MAX_CLEARS_BEFORE_FILL``
    (``_hold_nine_bit_clear``), and a block's state ends with how many it has kept,
    this one included (``None`` past the fill), so a decoder restarted there keeps
    counting.
    """

    __slots__ = (
        "_before_fill",
        "_d",
        "_ended",
        "_error",
        "_fed",
        "_filled",
        "_last_clear",
        "_last_kept",
        "_pending",
        "_ready",
        "_unsettled",
    )

    def __init__(self, make: LzwFactory, restart: BlockStart | None) -> None:
        # Where the last CLEAR (or the header) ended, in this decoder's input, whether
        # the table has filled since, and the CLEARs kept before the fill.
        self._last_clear = _HEADER_SIZE
        self._filled = False
        self._before_fill = 0
        # The output offset of the last CLEAR kept before the fill, reported or not.
        self._last_kept: int | None = None
        if restart is None:
            self._d: LzwDecompressor = make()
        else:
            # The state this decoder's blocks report (``_note_clears``).
            max_width, block_mode, widens, before_fill = cast(
                "tuple[int, bool, bool | None, int | None]", restart.state
            )
            self._d = make(
                max_width=max_width, block_mode=block_mode, nine_bit_widens=widens
            )
            self._last_clear = 0
            self._filled = before_fill is None
            self._before_fill = before_fill or 0
            if before_fill is not None:
                self._last_kept = 0
        self._ended = False
        self._error: TruncatedError | None = None
        self._fed = 0
        # A 9-bit stream's CLEARs while its layout is not known: input and output
        # offsets, and the CLEARs kept before the fill (``None`` past it).
        self._unsettled: list[tuple[int, int, int | None]] = []
        # CLEARs whose padding runs past the input fed so far, then those to report.
        self._pending: list[BlockStart] = []
        self._ready: list[BlockStart] = []

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self._error is not None:
            raise self._error
        d = self._d
        if self._ended:
            out = d.flush(max_length)
        else:
            self._fed += len(data)
            out = d.decompress(data, max_length)
        self._note_clears()
        if self._ended and d.eof and (cut := d.truncation) is not None:
            error = TruncatedError(f"unix-compress (.Z) stream is truncated ({cut})")
            if not out:
                raise error
            self._error = error  # raised once its bytes are read
        return out

    def end_input(self) -> None:
        """The input ended: the next calls return what the decoder still holds."""
        self._ended = True

    def block_starts(self) -> list[BlockStart]:
        ready, self._ready = self._ready, []
        return ready

    @property
    def eof(self) -> bool:
        return self._d.eof and self._error is None and self._d.truncation is None

    @property
    def needs_input(self) -> bool:
        # After the input ends, output is owed until ``eof`` (or the error) comes.
        return not self._ended and self._d.needs_input

    @property
    def unused_data(self) -> bytes:
        return b""

    def close(self) -> None:
        self._d.close()

    def _note_clears(self) -> None:
        """Queue the CLEARs the last call passed as blocks; see the class docstring
        for the 9-bit rule. A CLEAR's realignment padding can run past the input fed
        so far, and a block may not start there yet: it waits for the input."""
        d = self._d
        clears = d.clear_offsets
        params = d.header_params
        if params is not None:
            max_width, block_mode = params
            if max_width != _NINE_BITS:
                state = (max_width, block_mode, None, None)
                self._pending += [BlockStart(i, o, state) for i, o in clears]
            else:
                for clear in clears:
                    self._hold_nine_bit_clear(clear)
                widens = d.nine_bit_widens
                if widens is not None or (self._ended and d.eof):
                    unsettled = self._unsettled
                    self._pending += [
                        BlockStart(i, o, (max_width, block_mode, widens, kept))
                        for i, o, kept in unsettled
                    ]
                    unsettled.clear()
        fed = self._fed
        pending = self._pending
        n = 0
        while n < len(pending) and pending[n].input_offset <= fed:
            n += 1
        if n:
            self._ready += pending[:n]
            del pending[:n]

    def _hold_nine_bit_clear(self, clear: tuple[int, int]) -> None:
        """Hold a 9-bit CLEAR until the layout is settled. Of the CLEARs before the
        table first fills, keep the first ``_MAX_CLEARS_BEFORE_FILL``. The fill is
        found from the CLEARs' own offsets, so every way of feeding the input keeps
        the same ones."""
        unsettled = self._unsettled
        i, o = clear
        if not self._filled:
            self._filled = i - self._last_clear >= _FILLING_STRETCH_BYTES
        self._last_clear = i
        if self._filled:
            unsettled.append((i, o, None))
        elif self._before_fill < _MAX_CLEARS_BEFORE_FILL:
            self._before_fill += 1
            self._last_kept = o
            unsettled.append((i, o, self._before_fill))
        elif o == self._last_kept:
            # Core keeps the later of two blocks at one output offset, so every pass
            # reports this one, wherever it starts and however its calls fall: in place
            # of the last one held, or after it was reported.
            if unsettled and unsettled[-1][1] == o:
                unsettled[-1] = (i, o, self._before_fill)
            else:
                unsettled.append((i, o, self._before_fill))


__all__ = ["UnixCompressDecompressor", "UnixCompressHandler"]
