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

__all__ = ["KeptBytes", "read_keeping"]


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
    error = kept.error
    if error is not None:
        kept.error = None
        try:
            raise error
        finally:
            # Else the raise's traceback holds this frame and the frame the error.
            del error
    held = kept.data
    if held:
        if 0 <= n <= len(held):
            kept.data = held[n:]
            return held[:n]
        kept.data = b""
        parts = [held]
        want = n - len(held) if n >= 0 else -1
    else:
        parts = []
        want = n
    try:
        if want >= 0:
            try:
                parts.append(read(want))
            except Exception as exc:
                if not held:
                    raise
                kept.error = exc
                # The error's traceback keeps this frame: it must not hold the
                # bytes returned, which the caller may drop before the next read.
                del held
                return parts.pop()
        else:
            while part := read(step):
                parts.append(part)
    except BaseException:
        kept.data = b"".join(parts)
        # The frame's own list goes first: the raise's traceback keeps the frame.
        parts.clear()
        raise
    if len(parts) == 1:
        return parts[0]
    return b"".join(parts)
