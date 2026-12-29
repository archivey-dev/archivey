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

    __slots__ = ("_parts", "error")

    def __init__(self) -> None:
        # In pieces: a read adds each chunk here as it comes and :meth:`take` is what
        # removes them, so an error or an interrupt between the two finds them kept.
        self._parts: list[bytes] = []
        # The error a sized read met after the kept bytes, which it returned
        # instead: the next read raises it, after any bytes still here.
        self.error: Exception | None = None

    @property
    def data(self) -> bytes:
        """The kept bytes as one piece."""
        parts = self._parts
        if len(parts) > 1:
            parts[:] = [b"".join(parts)]
        return parts[0] if parts else b""

    @data.setter
    def data(self, data: bytes) -> None:
        self._parts[:] = [data] if data else []

    @property
    def owed(self) -> bool:
        """Whether the next read owes kept bytes or a held error: it must then go
        through :func:`read_keeping`, not read below directly (a fast path)."""
        return bool(self._parts) or self.error is not None

    def take(self, n: int = -1) -> bytes:
        """The first ``n`` kept bytes, or all of them, which are then no longer kept.
        An interrupt before they are returned leaves them kept."""
        data = self.data
        rest = data[n:] if 0 <= n < len(data) else b""
        try:
            self.data = rest
            return data[:n] if rest else data
        except BaseException:
            self.data = data
            raise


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

    The chunks go into ``kept`` as they come, so ``read`` must not look there.
    """
    parts = kept._parts
    if parts or kept.error is not None:
        if _kept_alone_answer(kept, n):
            return kept.take(n)
        got = len(kept.data)
    else:
        got = 0
    # The chunk a read below returned, until it is in ``parts``: an interrupt (Ctrl-C)
    # between the two must not drop it, because the layer below counted it as given.
    # Whether it is there is told by the list's length, not by identity: CPython
    # shares one object between equal one-byte chunks.
    part = b""
    count = len(parts)
    try:
        if n >= 0:
            part = read(n - got)
            if not got:
                return part
            if part:
                parts.append(part)
        else:
            while True:
                count = len(parts)
                part = read(step)
                if not part:
                    break
                parts.append(part)
                part = b""
    except BaseException as exc:
        if part and len(parts) == count:
            parts.append(part)
        # The raise's traceback keeps the frame.
        part = b""
        if n < 0 or not got or not isinstance(exc, Exception):
            raise
        kept.error = exc
    part = b""
    return kept.take()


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
    parts = kept._parts
    if parts or kept.error is not None:
        if _kept_alone_answer(kept, n):
            return kept.take(n)
        got = len(kept.data)
    else:
        got = 0
    # The chunk that is not in ``parts`` yet, as in :func:`read_keeping`.
    part = b""
    count = len(parts)
    try:
        while got != n:
            count = len(parts)
            part = read_blocking(stream, -1 if n < 0 else n - got)
            if not parts and (n < 0 or len(part) == n):
                # One read is enough nearly always.
                return part
            if not part:
                break
            parts.append(part)
            if 0 <= n - got < len(part):
                raise OverReadError(
                    f"inner returned {len(part)} bytes for read({n - got}): {stream!r}"
                )
            got += len(part)
            part = b""
    except BaseException as exc:
        if part and len(parts) == count:
            parts.append(part)
        # As in :func:`read_keeping`: the raise's traceback keeps the frame.
        part = b""
        if (
            n < 0
            or not parts
            or holds is None
            or not isinstance(exc, Exception)
            # What was taken is then more than ``n`` bytes.
            or isinstance(exc, OverReadError)
            or not holds(exc)
        ):
            raise
        kept.error = exc
    return kept.take()


def _kept_alone_answer(kept: KeptBytes, n: int) -> bool:
    """Whether ``read(n)`` returns kept bytes only, as an empty read does. Raises the
    error ``kept`` holds when nothing is before it, and for a read to the end, whose
    caller expects every byte from that one call."""
    if n == 0:
        return True
    if kept.error is None:
        return 0 <= n <= len(kept.data)
    if n < 0 or not kept.data:
        _raise_held(kept)
    return True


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
