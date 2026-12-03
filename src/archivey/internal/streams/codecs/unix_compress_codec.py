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
# The most input a call passes to the decoder while the header or a 9-bit stream's
# layout is not known (UnixCompressDecompressor).
_SETTLING_SLICE = 512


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
    fill and could settle another way. Every decode must report an equal state for a
    block, so a 9-bit stream reports a CLEAR only from a call that began with the layout
    settled: such a CLEAR is surely past the fill, while one in the call that settled it
    may lie before the fill or after. Those CLEARs are left out. To keep that call
    short, the decoder takes at most ``_SETTLING_SLICE`` bytes a call until it knows the
    header and the layout, so only a CLEAR within about that many bytes of the first
    fill is lost; ``compress`` writes one only once the table is full.
    """

    __slots__ = ("_d", "_ended", "_error", "_fed", "_held", "_pending", "_ready")

    def __init__(self, make: LzwFactory, restart: BlockStart | None) -> None:
        if restart is None:
            self._d: LzwDecompressor = make()
        else:
            # The state this decoder's blocks report (``_note_clears``).
            max_width, block_mode, widens = cast(
                "tuple[int, bool, bool | None]", restart.state
            )
            self._d = make(
                max_width=max_width, block_mode=block_mode, nine_bit_widens=widens
            )
        self._ended = False
        self._error: TruncatedError | None = None
        self._fed = 0
        # Input taken and not yet passed to the decoder (``_SETTLING_SLICE``).
        self._held = bytearray()
        # CLEARs whose padding runs past the input fed so far, then those to report.
        self._pending: list[BlockStart] = []
        self._ready: list[BlockStart] = []

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self._error is not None:
            raise self._error
        d = self._d
        settled = d.nine_bit_widens
        held = self._held
        self._fed += len(data)
        if self._ended and not held:
            out = d.flush(max_length)
        elif not held and not self._settling():
            out = d.decompress(data, max_length)
        else:
            held += data
            n = len(held)
            if self._settling():
                n = min(n, _SETTLING_SLICE) if d.needs_input else 0
            feed = bytes(held[:n])
            del held[:n]
            out = d.decompress(feed, max_length)
        self._note_clears(settled)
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
        return not self._ended and not self._held and self._d.needs_input

    @property
    def unused_data(self) -> bytes:
        return b""

    def close(self) -> None:
        self._d.close()

    def _settling(self) -> bool:
        """Whether the decoder does not know the header yet, or the layout of a 9-bit
        stream."""
        params = self._d.header_params
        return params is None or (
            params[0] == _NINE_BITS and self._d.nine_bit_widens is None
        )

    def _note_clears(self, settled: bool | None) -> None:
        """Queue the CLEARs the last call passed as blocks; see the class docstring
        for the 9-bit rule. A CLEAR's realignment padding can run past the input fed
        so far, and a block may not start there yet: it waits for the input."""
        clears = self._d.clear_offsets
        params = self._d.header_params
        if clears and params is not None:
            max_width, block_mode = params
            if max_width != _NINE_BITS:
                state = (max_width, block_mode, None)
                self._pending += [BlockStart(i, o, state) for i, o in clears]
            elif settled is not None:
                state = (max_width, block_mode, settled)
                self._pending += [BlockStart(i, o, state) for i, o in clears]
        fed = self._fed
        pending = self._pending
        n = 0
        while n < len(pending) and pending[n].input_offset <= fed:
            n += 1
        if n:
            self._ready += pending[:n]
            del pending[:n]


__all__ = ["UnixCompressDecompressor", "UnixCompressHandler"]
