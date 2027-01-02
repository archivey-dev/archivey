"""The small streams behind ``archivey.formats``' stream helpers.

``prefixed_stream``, ``read_at_stream`` and ``decoder_stream`` return these. Core uses
the first two as well (a nested archive whose first bytes were read to detect it, the
xz index walk), so a plugin and core share one implementation of each.

:class:`ReadAtStream` and :class:`DecoderStream` keep the full-count rule of archivey's
streams: ``read(n)`` returns ``n`` bytes unless the stream ends.
:class:`PrefixedStream` does not, on purpose, and the plugin adapter knows
(``format_adapter._type_reads_full``).
"""

from __future__ import annotations

import io
from collections.abc import Callable
from typing import Any, NoReturn, Protocol

from archivey.exceptions import (
    ArchiveyUsageError,
    PluginError,
    TruncatedError,
)
from archivey.internal.caller_stop import is_interrupt
from archivey.internal.overrides import override
from archivey.internal.streams.kept_errors import KeptError, is_failed_check
from archivey.internal.streams.streamtools import ReadOnlyIOStream, resolve_seek
from archivey.internal.streams.streamtools.binaryio import (
    OverReadError,
    read_blocking,
)
from archivey.internal.streams.streamtools.kept import KeptBytes, read_keeping

# The most one step of a read to the end asks for.
_READ_STEP = 1 << 20
# The stored bytes a decoder is fed at a time.
_INPUT_CHUNK = 1 << 16
_ENDS_INSIDE = "the data ends inside its compressed stream"


class _Reads(Protocol):
    def read(self, n: int = -1, /) -> bytes: ...


class _Closes(_Reads, Protocol):
    def close(self) -> object: ...


class PrefixedStream(ReadOnlyIOStream):
    """``head``, then what is left of ``data``, whose first bytes ``head`` was.

    Forward only. A read returns what one read of ``data`` gave, so it may be short
    before the end, as a raw stream's may. Closing it closes ``data`` only when it
    is given ``close``, the call that closes it.
    """

    # close() reads it, even after a failed __init__.
    _close_data: Callable[[], object] | None = None

    def __init__(
        self,
        head: bytes,
        # A ``BinaryIO`` or a ``ForwardStream``: anything with a ``read(n)``.
        data: Any,
        *,
        close: Callable[[], object] | None = None,
    ) -> None:
        super().__init__()
        self._head = head
        self._close_data = close
        # What a read to the end took before a read of ``data`` raised.
        self._kept = KeptBytes()
        # One read of the source's own, as a raw stream does it. A buffered
        # ``read(n)`` loops until ``n`` bytes or the end. It would reach a cut
        # payload's missing end before the bytes ahead of it were handed on.
        self._read_rest: Callable[[int], bytes | None] = getattr(
            data, "read1", data.read
        )
        self._data = data

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        if n is None:
            n = -1
        if n == 0:
            return b""  # a held error is for the next read that asks for bytes
        if n < 0 or self._kept.owed:
            return read_keeping(self._kept, n, self._read_one, _READ_STEP)
        return self._read_one(n)

    def _read_one(self, n: int) -> bytes:
        head = self._head
        if head:
            self._head = head[n:]
            return head[:n]
        try:
            return self._read_rest(n) or b""
        except io.UnsupportedOperation:
            read = self._data.read
            if self._read_rest == read:
                raise
            # ``io.BufferedIOBase`` has a ``read1`` that only raises this, and a class
            # built on it need not write one of its own.
            self._read_rest = read
            return read(n) or b""

    def decoder_layers_below(self) -> tuple[Any]:
        """``data``, for ``retire_decoder_children``."""
        return (self._data,)

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            if self._close_data is not None:
                self._close_data()
        finally:
            super().close()


class ReadAtStream(ReadOnlyIOStream):
    """A seekable stream over ``read_at(offset, n)``, which is ``size`` bytes long.

    ``read_at`` may return fewer bytes than asked; it is asked again for the rest, and
    ``b""`` from it ends the read. More bytes than asked raise ``OverReadError``.
    Nothing is read past ``size``. The stream owns nothing, so closing it closes nothing
    else.
    """

    def __init__(self, read_at: Callable[[int, int], bytes], size: int) -> None:
        super().__init__()
        self._read_at = read_at
        self._size = size
        self._pos = 0

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        # The position moves once, after the last ``read_at``: a read that raises
        # leaves the stream where it started, so a retry reads the same bytes.
        pos = self._pos
        left = max(0, self._size - pos)
        want = left if n is None or n < 0 else min(n, left)
        parts = []
        while want:
            data = self._read_at(pos, want)
            if not data:
                break
            if len(data) > want:
                raise OverReadError(
                    f"read_at returned {len(data)} bytes for {want} at offset {pos}"
                )
            parts.append(data)
            pos += len(data)
            want -= len(data)
        self._pos = pos
        return parts[0] if len(parts) == 1 else b"".join(parts)

    @override
    def readinto(self, b: Any, /) -> int:
        self._checkClosed()
        # Straight into the caller's buffer: a buffered reader over this stream
        # passes its own for a large read, and joining the parts first would copy
        # them twice. The views are released before the return, since the caller
        # may resize the buffer next.
        with memoryview(b) as outer, outer.cast("B") as view:
            pos = self._pos
            want = min(len(view), max(0, self._size - pos))
            filled = 0
            while filled < want:
                data = self._read_at(pos, want - filled)
                if not data:
                    break
                if len(data) > want - filled:
                    raise OverReadError(
                        f"read_at returned {len(data)} bytes for {want - filled} at "
                        f"offset {pos}"
                    )
                view[filled : filled + len(data)] = data
                pos += len(data)
                filled += len(data)
        self._pos = pos
        return filled

    @override
    def seekable(self) -> bool:
        return True

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        self._pos = resolve_seek(offset, whence, pos=self._pos, end=lambda: self._size)
        return self._pos

    @override
    def tell(self) -> int:
        self._checkClosed()
        return self._pos


class DecoderStream(ReadOnlyIOStream):
    """The output of ``decompressor`` (``archivey.formats.Decompressor``) fed from
    ``data``, read forward. It owns both.

    A read decodes no more output than it returns, so nothing is decoded for a caller
    that stops early.

    A read of ``data`` that raises an ordinary error took nothing from the decoder,
    so the next read goes on, and returns first what the failed one had decoded. Once
    the decompressor raises, or its data ends early, or an interrupt or a
    ``MemoryError`` lands anywhere in a read, every later read raises (:meth:`_fail`).
    When the data is what failed, a sized read returns what it had decoded before that,
    and the next read raises. A failed checksum (:func:`is_failed_check`) raises at
    once, unless :meth:`return_failed_chunks` was called.
    """

    # close() reads these, even after a failed __init__.
    _data: _Closes | None = None
    _decompressor: Any = None

    def __init__(self, data: _Closes, decompressor: Any) -> None:
        super().__init__()
        self._data = data
        self._decompressor = decompressor
        # Set once ``data`` returned nothing and the decompressor was told so.
        self._input_ended = False
        # Output a read decoded before it raised: the next read returns it first.
        self._kept = b""
        # Set once the decoder cannot go on: what every later read raises.
        self._spent: KeptError | None = None
        self._returns_failed = False

    def return_failed_chunks(self) -> None:
        """Read at ``PartialDataRecovery.ALL``: a failed checksum waits for the next
        read too."""
        self._returns_failed = True

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        if n == 0:
            return b""
        if self._spent is not None:
            self._spent.raise_again()
        try:
            return self._read(-1 if n is None else n)
        except BaseException as exc:
            # Every way out of a failed read passes here. An interrupt or a
            # ``MemoryError`` can land between a decoder call and the line that
            # takes its output, in a read of ``data`` after it gave its bytes, or
            # while the output is put together.
            if self._spent is None and (
                is_interrupt(exc) or isinstance(exc, MemoryError)
            ):
                self._fail(exc)
            raise

    def _read(self, n: int) -> bytes:
        kept = self._kept
        parts = [kept] if kept else []
        got = len(kept)
        try:
            while n < 0 or got < n:
                data = self._decode(_READ_STEP if n < 0 else n - got)
                if not data:
                    break
                parts.append(data)
                got += len(data)
        except Exception as exc:
            if self._spent is None:
                # An ordinary error from the read of ``data``.
                self._kept = b"".join(parts)
                raise
            if (
                n < 0
                or not parts
                or isinstance(exc, MemoryError)
                or (is_failed_check(exc) and not self._returns_failed)
            ):
                raise
            # Else the bytes before the damage, and the next read raises.
        out = parts[0] if len(parts) == 1 else b"".join(parts)
        rest = b""
        if 0 <= n < len(out):
            # More was kept than this read asks for.
            out, rest = out[:n], out[n:]
        self._kept = rest
        return out

    def _decode(self, want: int) -> bytes:
        """Between 1 and ``want`` bytes of output, or ``b""`` at the stream's end."""
        decompressor = self._decompressor
        while not decompressor.eof:
            if not decompressor.needs_input:
                out = self._decompress(b"", want)
                if not out and not decompressor.eof:
                    if self._input_ended:
                        self._raise_truncated()
                    if not decompressor.needs_input:
                        # It would be asked the same again, without end.
                        raise PluginError(
                            f"{type(decompressor).__name__} returned no output and "
                            "neither ended nor asked for input"
                        )
            elif self._input_ended:
                self._raise_truncated()
            else:
                assert self._data is not None
                chunk = read_blocking(self._data, _INPUT_CHUNK)
                if chunk:
                    out = self._decompress(chunk, want)
                else:
                    out = self._end_input(want)
            if out:
                return out
        return b""

    def _decompress(self, chunk: bytes, want: int) -> bytes:
        try:
            return self._decompressor.decompress(chunk, want)
        except BaseException as exc:
            self._fail(exc)
            raise

    def _fail(self, exc: BaseException) -> None:
        """Keep what every later read raises, after ``exc`` from the decompressor, or
        an interrupt or a ``MemoryError`` anywhere in a read.

        The chunk the decompressor was given has left ``data``, and nothing tells how
        much of it the decompressor used or whether its output was taken, so decoding
        on would return output from after a gap. The decompressor's own error is
        raised again. An interrupt or a ``MemoryError`` says nothing about the data,
        so later reads raise :class:`ArchiveyUsageError`, as a ``DecompressorStream``
        over a source that cannot seek does (``_after_failure``).
        """
        self._kept = b""
        interrupted = is_interrupt(exc)
        if interrupted or isinstance(exc, MemoryError):
            what = "was interrupted" if interrupted else "failed part-way"
            refusal = ArchiveyUsageError(
                f"this stream cannot continue: a read of it {what}, and what its "
                "decoder had taken cannot be decoded again"
            )
            refusal.__cause__ = exc
            exc = refusal
        self._spent = KeptError.of(exc)

    def _end_input(self, want: int) -> bytes:
        """Tell the decompressor that the input ended, and return what it then has."""
        self._input_ended = True
        end_input = getattr(self._decompressor, "end_input", None)
        if end_input is None:
            # Only a format with no end mark can end where its input does, and its
            # decompressor has an ``end_input()`` to say so.
            self._raise_truncated()
        try:
            end_input()
        except BaseException as exc:
            self._fail(exc)
            raise
        if self._decompressor.eof:
            # It had nothing left, and is asked for no more once it has ended.
            return b""
        out = self._decompress(b"", want)
        if not out and not self._decompressor.eof:
            self._raise_truncated()
        return out

    def _raise_truncated(self) -> NoReturn:
        exc = TruncatedError(_ENDS_INSIDE)
        self._fail(exc)
        raise exc

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            close = getattr(self._decompressor, "close", None)
            if close is not None:
                close()
        finally:
            try:
                if self._data is not None:
                    self._data.close()
            finally:
                super().close()
