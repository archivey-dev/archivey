"""``FullCountStream`` — full-count reads over a stream that may return short, unbuffered."""

from __future__ import annotations

import io
from collections.abc import Callable
from typing import BinaryIO

from archivey.internal.overrides import override
from archivey.internal.streams.streamtools.base import DelegatingStream
from archivey.internal.streams.streamtools.binaryio import read_blocking
from archivey.internal.streams.streamtools.kept import (
    KeptBytes,
    read_exact_keeping,
    read_keeping,
)

# The most one step of a read to the end asks for.
_READ_STEP = 1 << 20


class FullCountStream(DelegatingStream):
    """``inner``, with ``read(n)`` returning ``n`` bytes unless the stream ends.

    For an inner whose short read is not its end, as ``io.RawIOBase`` allows: a short
    return is followed by more reads for the bytes still missing.
    Unlike ``io.BufferedReader`` it reads nothing ahead, so each ``read(n)`` takes
    exactly ``n`` bytes from ``inner`` and copies only when a read was short.

    A read that raises loses nothing it took: the next one returns those bytes first,
    and ``tell()`` is not past them. ``holds`` picks the errors that wait instead, such
    as damage in the data: a sized read that took bytes before one returns them, and
    the next read raises it. So a reader in chunks gets every byte before the damage,
    whatever its chunk size. A read to the end raises at once, as its caller expects
    every byte from that one call. ``drops`` picks the errors that say the bytes read so
    far are wrong, such as a failed checksum, whatever ``holds`` says of them: a read
    that meets one raises it at once, and the bytes it took are not returned later.
    After :meth:`return_failed_chunks` these errors wait too. ``inner`` must raise such
    an error again. A seek drops the bytes kept and an error held.

    Owns ``inner``, as every :class:`DelegatingStream` does.
    """

    # ``readinto`` goes through ``read``, which is where the re-asking happens.
    readinto_passthrough = False

    def __init__(
        self,
        inner: BinaryIO,
        *,
        holds: Callable[[Exception], bool] | None = None,
        drops: Callable[[Exception], bool] | None = None,
    ) -> None:
        super().__init__(inner)
        self._holds = holds
        self._drops = drops
        self._kept = KeptBytes()
        self._returns_failed = False
        # Bytes a ``drops`` error threw away: ``inner`` is past them, the caller not.
        self._dropped = 0

    def return_failed_chunks(self) -> None:
        """Read at ``PartialDataRecovery.ALL``: a sized read that meets a ``drops``
        error returns the bytes it took, and the next read raises the error."""
        self._returns_failed = True

    def _waits(self, exc: Exception) -> bool:
        if self._drops is not None and self._drops(exc):
            return self._returns_failed
        return self._holds is not None and self._holds(exc)

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        kept = self._kept
        try:
            if n is None or n < 0:
                # In steps, not ``inner.read(-1)``: ``io.RawIOBase``'s drops what it
                # gathered when a later step raises.
                return read_keeping(kept, -1, self._read_inner, _READ_STEP)
            return read_exact_keeping(kept, self._inner, n, holds=self._waits)
        except Exception as exc:
            if (
                self._drops is not None
                and not self._returns_failed
                and self._drops(exc)
            ):
                self._dropped += len(kept.take())
            raise

    def _read_inner(self, n: int) -> bytes:
        return read_blocking(self._inner, n)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        kept = self._kept
        if not kept.owed and not self._dropped:
            return self._inner.seek(offset, whence)
        # ``inner`` is past the caller by the bytes kept or dropped.
        ahead = len(kept.data) + self._dropped
        before = self._inner.tell()
        try:
            position = self._inner.seek(
                offset - ahead if whence == io.SEEK_CUR else offset, whence
            )
            self._drop_kept()
            return position
        except BaseException:
            if self._inner.tell() != before:
                # They, and the error, are no longer what comes next.
                self._drop_kept()
            raise

    def _drop_kept(self) -> None:
        self._kept.data = b""
        self._kept.error = None
        self._dropped = 0

    @override
    def tell(self, /) -> int:
        self._checkClosed()
        return self._inner.tell() - len(self._kept.data) - self._dropped
