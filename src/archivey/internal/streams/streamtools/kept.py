"""``KeptBytes``: what a forward-only stream's failed read took and still owes.

A read that raises returns nothing. When a stream's own read gathers several reads
from below (a read to the end in steps) and a later one raises, the earlier ones have
already left the stream below. Dropped there, a retry starts past them and returns
short data, or an empty end. :func:`read_keeping` keeps them instead and returns them
first on the next read, so the retry returns every byte or raises again.

It suits a forward-only stream whose reads below never hand bytes back. A layer below
that drops bytes and goes on (a caller's stop) must raise again on every later read,
so no read past the kept bytes returns data from after a gap.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import NoReturn

from archivey.internal.streams.streamtools.binaryio import (
    OverReadError,
    ReadableStream,
    read_blocking,
)

__all__ = ["KeptBytes", "read_exact_keeping", "read_keeping"]


class KeptBytes:
    """The bytes a failed read took from below and did not return, in order.

    The stream that owns it counts them as not read yet: its ``tell()`` is not past
    them.
    """

    __slots__ = ("data", "error")

    def __init__(self) -> None:
        self.data = b""
        # The error a sized read met after the kept bytes, which it returned
        # instead: the next read raises it.
        self.error: Exception | None = None

    @property
    def owed(self) -> bool:
        """Whether the next read owes kept bytes or a held error: it must then go
        through :func:`read_keeping`, not read below directly (a fast path)."""
        return bool(self.data) or self.error is not None


def read_keeping(
    kept: KeptBytes, n: int, read: Callable[[int], bytes], step: int
) -> bytes:
    """``read(n)`` that returns ``kept`` first, and keeps what it took if it raises.

    ``read(k)`` (``k >= 0``) is one read from below. ``n < 0`` reads in ``read(step)``
    calls until one returns nothing. A bounded ``n`` that ``kept`` cannot fill alone
    asks ``read`` for the rest in one call, so a short result still means the end. When
    a call raises, every byte this call holds (``kept`` included) is kept for the next
    one, and the error propagates. The exception is a bounded read that held kept
    bytes: an ``Exception`` from below returns them, and the next read raises it, as a
    sized read before an error returns the bytes before it (full count). So a reader
    in sized steps reaches every byte before the error.
    """
    if kept.error is not None:
        _raise_held(kept)
    held = kept.data
    if held:
        if 0 <= n <= len(held):
            try:
                kept.data = held[n:]
                return held[:n]
            except BaseException:
                kept.data = held
                raise
        parts = [held]
        want = n - len(held) if n >= 0 else -1
    else:
        parts = []
        want = n
    # The chunk a read below returned, until it is in ``parts``: an interrupt (Ctrl-C)
    # between the two must not drop it, because the layer below counted it as given.
    # Whether it is there is told by the list's length, not by identity: CPython
    # shares one object between equal one-byte chunks.
    part = b""
    count = len(parts)
    try:
        # Inside the guard: ``parts`` has them, and an interrupt puts them back.
        kept.data = b""
        if want >= 0:
            part = read(want)
            parts.append(part)
            part = b""
        else:
            while True:
                count = len(parts)
                part = read(step)
                if not part:
                    break
                parts.append(part)
                part = b""
        # Inside the guard: an interrupt after the last read keeps what was taken.
        return parts[0] if len(parts) == 1 else b"".join(parts)
    except BaseException as exc:
        # ``parts`` is still only the kept bytes: the read below raised.
        failed_below = isinstance(exc, Exception) and not part and len(parts) == 1
        if want >= 0 and held and failed_below:
            kept.error = exc
            # The error's traceback keeps this frame: it must not hold the
            # bytes returned, which the caller may drop before the next read.
            del held
            return parts.pop()
        if part and len(parts) == count:
            parts.append(part)
        kept.data = b"".join(parts)
        # The frame's own list goes first: the raise's traceback keeps the frame.
        parts.clear()
        del part
        raise


def read_exact_keeping(
    kept: KeptBytes,
    stream: ReadableStream,
    n: int,
    *,
    holds: Callable[[Exception], bool] | None = None,
) -> bytes:
    """:func:`~.binaryio.read_exact` of ``stream``, or for ``n < 0`` its read to the end,
    that returns ``kept`` first and keeps the chunks it took when a later read raises.

    Without ``holds``, a short result means the end, as :func:`read_exact`'s does:
    unlike a bounded :func:`read_keeping`, an error is never held back behind the bytes
    before it. So it suits a stage that transforms its input, whose next read must start
    where the last one it transformed ended.

    ``holds``, when given, picks the errors that are held back: a bounded read that
    took bytes before one returns them, short, and the next read raises the error.
    """
    if kept.error is not None:
        _raise_held(kept)
    # The chunk that is not in ``parts`` yet, as in :func:`read_keeping`: first the
    # kept bytes, then each one a read returned. All that takes bytes is inside the
    # guard, so an interrupt on any line of it puts them back.
    part = kept.data
    if 0 <= n <= len(part):
        try:
            kept.data = part[n:]
            return part[:n]
        except BaseException:
            kept.data = part
            raise
    parts: list[bytes] = []
    got = count = 0
    try:
        if part:
            kept.data = b""
        else:
            # One read is enough nearly always, and one that raises took nothing.
            part = read_blocking(stream, n)
            if n < 0 or len(part) == n or not part:
                return part
        while part:
            if 0 <= n - got < len(part):
                raise OverReadError(
                    f"inner returned {len(part)} bytes for read({n - got}): {stream!r}"
                )
            parts.append(part)
            got += len(part)
            part = b""
            if got == n:
                break
            count = len(parts)
            part = read_blocking(stream, -1 if n < 0 else n - got)
        return b"".join(parts)
    except BaseException as exc:
        if part and len(parts) == count:
            parts.append(part)
        data = b"".join(parts)
        # As in :func:`read_keeping`: the raise's traceback keeps the frame.
        parts.clear()
        del part
        if (
            n >= 0
            and data
            and holds is not None
            and isinstance(exc, Exception)
            # What was taken is then more than ``n`` bytes.
            and not isinstance(exc, OverReadError)
            and holds(exc)
        ):
            kept.error = exc
            try:
                return data
            finally:
                # The held error's traceback has this frame.
                del data
        kept.data = data
        del data
        raise


def _raise_held(kept: KeptBytes) -> NoReturn:
    """Raise the error ``kept`` holds, which it then holds no more."""
    error = kept.error
    assert error is not None
    kept.error = None
    try:
        raise error
    finally:
        # Else the raise's traceback holds this frame and the frame the error.
        del error
