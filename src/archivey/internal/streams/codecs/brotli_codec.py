"""Brotli: ``.br`` files and 7z Brotli coders, decoded by archivey-speedups when it can
run, else by the ``brotli`` package.

Brotli has no magic number, so detection recognizes it with a content probe
(:func:`probe_brotli`): a walk of the opening meta-block headers (``brotli_framing``),
then a bounded trial decode through the :class:`~archivey.formats.ProbeContext`.

archivey-speedups' decoder (``call.speedup("brotli")``) says where the stream ends. The
``brotli`` package does not, so :class:`BrotliDecompressor` finds the end for it.
Its ``brotli.Decompressor`` is the handler's native object
(``brotli_worker.BrotliNative``), so the caller's process isolation can put it in a
decoder child; the package is imported only there, because it re-enables the GIL on a
free-threaded build.

This module uses public archivey names only, as a codec outside archivey would: it
leaves core with the compressors package (``openspec/changes/plugin-platform``). Until
the manifest exists, core's codec table names :class:`BrotliHandler` and loads it on
the first decode or probe (``internal/streams/codecs/core_handler.py``).
"""

from __future__ import annotations

import typing
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, BinaryIO

from archivey.detection import DetectionConfidence
from archivey.exceptions import ArchiveyError, CorruptionError
from archivey.formats import (
    CodecCall,
    CodecHandler,
    Decompressor,
    NativeError,
    ProbeContext,
)
from archivey.internal.streams.codecs.brotli_framing import (
    CHAIN_DECODE_MARGIN,
    BrotliBlock,
    first_block_overruns_source,
    parse_metablock,
    walk_chain,
)

# ``typing.override`` (Python 3.12) where there is one. A codec written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

# Bytes handed to, and output taken from, the Brotli decoder per call while a replay
# rebuilds its state, and the most input handed over in one call otherwise, so a
# replay covers at most this much (see :class:`BrotliDecompressor`).
_REPLAY_CHUNK = 65536
# A complete Brotli stream with no output (``brotli.compress(b"")``).
_EMPTY_STREAM = b";"


def probe_brotli(prefix: bytes, *, context: ProbeContext) -> DetectionConfidence:
    """Recognize a raw Brotli stream, which has no magic, from its framing and a
    bounded trial decode.

    When the source's length is known, a first meta-block that *declares* more bytes
    than the source holds is no Brotli. The chain of stored and metadata blocks is
    then followed as far as the detection budget reaches, and the handed bytes must
    decode (with the whole source in hand, to the stream's end). When the chain stops
    at a compressed block the window decode did not reach, the source is decoded to
    just past that block's header: data whose first bytes parse as a long stored
    block (a ``.pyc``, a font, 1.2 % of random data over 64 KiB) passes the walk and
    the window decode, and a real decoder fails within a few hundred bytes of the
    compressed block's header.

    A match whose first block is compressed is ``PROBABLE``. One that opens with a
    stored or metadata block is the residual false-positive class, ``GUESS``, which
    detection raises to ``PROBABLE`` when the name says Brotli.
    """
    length = context.source_length
    if length is not None and first_block_overruns_source(prefix, length):
        return DetectionConfidence.REJECTED
    walk = walk_chain(
        prefix,
        length,
        read_at=context.read_at,
        read_available=context.read_available,
    )
    if walk.proves_invalid or not context.decodes():
        return DetectionConfidence.REJECTED
    if parse_metablock(prefix).outcome is BrotliBlock.COMPRESSED:
        grade = DetectionConfidence.PROBABLE
    else:
        grade = DetectionConfidence.GUESS
    if walk.compressed_at is None:
        return grade
    # A real stream keeps decoding or runs out of input, and both are a match; so is
    # a decode the budget does not reach (``None``).
    end = walk.compressed_at + CHAIN_DECODE_MARGIN
    if length is not None:
        end = min(end, length)  # a stream that ends before the margin still decodes
    if context.decodes(end) is False:
        return DetectionConfidence.REJECTED
    return grade


class BrotliDecompressor:
    """One raw Brotli stream's decoder (:class:`~archivey.formats.Decompressor`),
    on the ``brotli`` package's own incremental decoder, used when archivey-speedups'
    cannot run.

    Brotli 1.2.0 and later take an output limit per call (the CVE-2025-6176 fix). It is
    block-granular (observed floor ~32 KiB), not a hard byte cap, but it stops one call
    from materializing a multi-megabyte bomb on ``read(1)``; output past
    ``max_length`` is held for the next call.

    **Finding the end.** ``brotli`` says nothing about where a stream ends: a call whose
    input runs past the end fails outright ("decoder failed"), loses that call's output,
    and leaves the decoder unusable. The same failure is what damaged data gives, so
    the error cannot tell the two apart. The decompressor finds out by replaying: a
    fresh decoder is brought to the last point where everything handed over had been
    decoded and delivered (``_settled``), by decoding the input again from the start
    (:meth:`~archivey.formats.CodecCall.reopen_input`) with the output discarded, and
    the input from there to the failure is then handed over one byte at a time. If the
    stream finishes on one of those bytes, what follows is in :attr:`unused_data` and
    the output lost with the failed call is delivered; if not, the original error was
    damage and is raised. It costs one more decode up to the failure, paid only by a
    file with bytes after its stream or a damaged one.

    Input that cannot be read again (a pipe) cannot be replayed, so there the failure
    stays an error, and so do bytes that arrive after the end in a later call: the
    decompressor then holds :attr:`eof` back until :meth:`end_input`, and raises the
    error ``brotli`` gives the combined call for any byte fed before it. A pipe then
    gives one verdict however its writes arrive.
    """

    def __init__(self, new_native: Callable[[], Any], source: BinaryIO | None) -> None:
        self._new_native = new_native
        # The input again from its first byte, or ``None`` when it cannot be read twice.
        self._source = source
        self._native = new_native()
        self._limited = bool(self._native.limited())
        self._finished = False
        self._can_accept = True
        self._pending = b""
        # Output past a call's ``max_length``, returned first by the next call.
        self._held_out = b""
        # True while a prior budgeted process may still have output to drain via
        # an empty process call.
        self._drain_budgeted = False
        # Compressed bytes handed over so far, and the count at the last point where
        # all of them were decoded and their output returned, with the output
        # returned since then.
        self._handed = 0
        self._settled = 0
        self._out_since_settled = 0
        # During a replay: the bytes being handed over one at a time, the next one's
        # index, and how much of their output the caller already has.
        self._replay: bytes | None = None
        self._replay_at = 0
        self._replay_skip = 0
        self._replay_error: NativeError | None = None
        self._replay_draining = False
        # The stream ended; ``_unused`` holds the bytes fed after it. On input that
        # cannot be read again, ``_await_end`` holds ``eof`` back until ``end_input``.
        self._ended = False
        self._await_end = False
        self._unused = b""

    # --- the Decompressor interface ---------------------------------------------

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self._ended:
            if data and self._await_end:
                self._raise_after_end(data)
            elif data:
                self._unused += data
            return self._take_held(max_length)
        if self._held_out:
            # Decode nothing more while output is held: ``brotli``'s limit is
            # block-granular, so every small read would add a block to the pile, and
            # an error from the next call would drop what is held with it.
            self._pending += data
            return self._take_held(max_length)
        out = self._feed(data, max_length)
        if max_length >= 0 and len(out) > max_length:
            out, self._held_out = out[:max_length], out[max_length:]
        return out

    def end_input(self) -> None:
        """The input ended: a stream that ended on input that cannot be read again is
        whole. A stream that has not ended is left to archivey, which reports it
        truncated."""
        self._await_end = False

    @property
    def eof(self) -> bool:
        return self._ended and not self._await_end and not self._held_out

    @property
    def unused_data(self) -> bytes:
        return self._unused

    @property
    def needs_input(self) -> bool:
        if self._held_out:
            return False
        if self._ended:
            return True
        if self._replay is not None or self._pending:
            return False
        if self._limited and not self._can_accept:
            return False
        return not self._drain_budgeted

    # --- decoding ---------------------------------------------------------------

    def _take_held(self, max_length: int) -> bytes:
        out = self._held_out
        if max_length >= 0 and len(out) > max_length:
            out, self._held_out = out[:max_length], out[max_length:]
        else:
            self._held_out = b""
        return out

    def _call(self, native: Any, data: bytes, limit: int) -> bytes:
        """``native.process``, keeping where ``native`` stands when it is the
        decoder in use."""
        out, finished, can_accept = native.process(data, limit)
        if native is self._native:
            self._finished = finished
            self._can_accept = can_accept
        return out

    def _process(self, data: bytes, max_length: int) -> bytes:
        try:
            out = self._call(self._native, data, max_length)
        except NativeError as error:
            self._start_replay(self._handed + len(data), error)
            return b""
        self._handed += len(data)
        self._out_since_settled += len(out)
        # Even an unbounded call can hold output back; the decoder has caught up only
        # when a call returns nothing and it takes more input.
        if not self._limited or (not out and self._can_accept):
            self._settled = self._handed
            self._out_since_settled = 0
        return out

    def _feed(self, chunk: bytes, max_length: int) -> bytes:
        if self._replay is not None:
            self._pending += chunk
            return self._continue_replay(max_length)
        data = self._pending + chunk
        self._pending = b""
        if max_length < 0 or not self._limited:
            out = b""
            if self._limited and (self._drain_budgeted or not self._can_accept):
                # A budgeted call left output owed; take it before any new input,
                # which the decoder refuses until then.
                out = self._process(b"", -1)
            self._drain_budgeted = False
            if not data and not out and self._replay is None:
                return b""
            # A piece at a time, each drained until it settles, so a replay (below)
            # covers at most one piece.
            for start in range(0, len(data), _REPLAY_CHUNK):
                if self._replay is not None or self._finished:
                    self._pending = data[start:]
                    break
                produced = self._process(data[start : start + _REPLAY_CHUNK], -1)
                while produced and self._limited:
                    out += produced
                    produced = self._process(b"", -1)
                out += produced
        elif not self._can_accept:
            # Limit reached on a prior call: only an empty call is legal until the
            # decoder takes input again.
            self._pending = data
            out = self._process(b"", max_length)
        elif data:
            out = self._process(data, max_length)
        elif self._drain_budgeted:
            out = self._process(b"", max_length)
        else:
            return b""
        if self._replay is not None:
            remaining = max_length if max_length < 0 else max_length - len(out)
            return out + self._continue_replay(remaining)
        if self._finished:
            # Whatever is still waiting was read past the end. (Handing it to the
            # finished decoder would fail.)
            pending, self._pending = self._pending, b""
            self._end(pending)
        # Keep draining while output is flowing or the decoder refuses more input.
        self._drain_budgeted = (
            self._limited
            and max_length >= 0
            and not self._finished
            and (len(out) > 0 or not self._can_accept)
        )
        return out

    def _end(self, rest: bytes) -> None:
        """The stream ended, with ``rest`` fed after it."""
        self._ended = True
        self._drain_budgeted = False
        if self._source is None:
            if rest:
                self._raise_after_end(rest)
            self._await_end = True
        self._unused = rest

    def _raise_after_end(self, data: bytes) -> None:
        """Raise for ``data``, fed after the end of a stream on input that cannot be
        read again: the error of the combined call, from a fresh decoder handed an
        empty stream and the first byte after it."""
        native = self._new_native()
        try:
            native.process(_EMPTY_STREAM + data[:1], -1)
        except NativeError as error:
            # Its own cause, brotli's error, kept; not the call that raised it.
            raise error from error.__cause__
        finally:
            _close(native)
        # A brotli that took the byte: it is after the end, as on a source that can
        # be read again.
        self._await_end = False
        self._unused += data

    def _start_replay(self, failed_end: int, error: NativeError) -> None:
        """Rebuild the decoder at ``_settled`` and queue the bytes up to
        ``failed_end``."""
        source = self._source
        if source is None:
            raise error
        native = self._new_native()
        try:
            source.seek(0)
            remaining = self._settled
            while remaining:
                chunk = source.read(min(remaining, _REPLAY_CHUNK))
                if not chunk:
                    raise error
                remaining -= len(chunk)
                self._discard(native, chunk)
            # Read the whole region even when the source returns short reads. A short
            # region would end the replay early and report the original error for a
            # stream that only had bytes after it.
            parts: list[bytes] = []
            wanted = failed_end - self._settled
            while wanted:
                chunk = source.read(wanted)
                if not chunk:
                    break
                parts.append(chunk)
                wanted -= len(chunk)
            region = b"".join(parts)
        except BaseException:
            _close(native)
            raise
        _close(self._native)
        self._native = native
        self._finished = False
        self._can_accept = True
        self._replay = region
        self._replay_at = 0
        self._replay_skip = self._out_since_settled
        self._replay_error = error
        self._drain_budgeted = False

    def _discard(self, native: Any, chunk: bytes) -> None:
        """Hand ``chunk`` to ``native`` and drop the output, a bounded piece at a
        time, until it has taken it all: ``native`` then stands where the original
        did at ``_settled``."""
        if not self._limited:
            native.process(chunk, -1)
            return
        native.process(chunk, _REPLAY_CHUNK)
        while True:
            out, _finished, can_accept = native.process(b"", _REPLAY_CHUNK)
            if not out and can_accept:
                return

    def _continue_replay(self, max_length: int) -> bytes:
        assert self._replay is not None
        assert self._replay_error is not None
        region = self._replay
        limited = self._limited
        limit = _REPLAY_CHUNK if max_length < 0 else max_length
        out = bytearray()
        while max_length < 0 or len(out) < max_length:
            if limited and (self._replay_draining or not self._can_accept):
                # Output owed for bytes already in: take it before the next byte,
                # which may be the first one past the end.
                produced = self._call(self._native, b"", limit)
                self._replay_draining = bool(produced)
            elif self._finished:
                # The stream ended on the last byte handed over: the rest is not part
                # of it, nor is anything fed after it.
                self._replay = None
                rest = region[self._replay_at :] + self._pending
                self._pending = b""
                self._end(rest)
                break
            elif self._replay_at < len(region):
                byte = region[self._replay_at : self._replay_at + 1]
                self._replay_at += 1
                try:
                    produced = self._call(self._native, byte, limit if limited else -1)
                except NativeError:
                    # Damage before the stream could end: the original failure stands.
                    error = self._replay_error
                    raise error from error.__cause__
                self._replay_draining = limited and bool(produced)
            else:
                produced = self._call(self._native, b"", limit) if limited else b""
                if not produced:
                    # Every byte up to the failure went in and the stream did not
                    # end: the failure was damage, not bytes after the end.
                    raise self._replay_error
            if self._replay_skip:
                dropped = min(self._replay_skip, len(produced))
                self._replay_skip -= dropped
                produced = produced[dropped:]
            out.extend(produced)
        return bytes(out)


def _close(native: object) -> None:
    """Give back a native decoder no longer used, now rather than when the stream
    closes."""
    close = getattr(native, "close", None)
    if close is not None:
        close()


class BrotliHandler(CodecHandler):
    """Raw Brotli streams, with no magic and no checksum."""

    # No ``stream_format``: Brotli keeps the built-in ``StreamFormat.BROTLI``, which
    # a handler cannot declare and ``register_codec`` would refuse. Core's table gives
    # it, with the ``.brotli`` alias and the brotli requirement (``core_handler``).
    probe = probe_brotli
    # One stream: no magic tells a further one.
    concatenated = False
    native = "archivey.internal.streams.codecs.brotli_worker:BrotliNative"
    native_errors = ("error",)

    @override
    def decompressor(self, call: CodecCall) -> Decompressor:
        make = call.speedup("brotli")
        if make is not None:
            return make()
        return BrotliDecompressor(call.native, call.reopen_input())

    @override
    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        # brotli raises its own ``brotli.error`` on damage. A truncated stream raises
        # nothing (the decoder never reports finished), which archivey reports as
        # truncated on its own.
        if isinstance(exc, NativeError) and exc.type_name == "error":
            return CorruptionError(
                f"Error reading brotli stream: {exc.message or exc.type_name}"
            )
        return None


__all__ = ["BrotliDecompressor", "BrotliHandler", "probe_brotli"]
