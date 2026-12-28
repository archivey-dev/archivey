"""``CloseAlsoStream`` — a stream whose close also ends something it is read from."""

from __future__ import annotations

from collections.abc import Callable
from typing import BinaryIO

from archivey.internal.overrides import override
from archivey.internal.streams.streamtools.base import DelegatingStream
from archivey.internal.streams.streamtools.binaryio import ask_cheap_size, decode_to


class CloseAlsoStream(DelegatingStream):
    """``inner``, calling ``also`` once ``inner`` is closed.

    For what ``inner`` reads from and does not close itself: the member's stored bytes
    under a codec stream, which borrows them; a temporary archive on disk; a walk that
    the next member goes on from. ``also`` runs once, after ``inner``'s close, also when
    that raises.

    It changes no byte and adds nothing on a read, so it passes on the probes that the
    stream above asks of its inner: verification, ``nearest_resume_offset``,
    ``decode_to`` and ``try_get_size``.
    """

    forwards_resume_offset = True
    forwards_verification = True

    # close() reads it, even after a failed __init__.
    _also: Callable[[], object] | None = None

    def __init__(self, inner: BinaryIO, also: Callable[[], object]) -> None:
        # Before the base constructor, so close() calls it if that raises.
        self._also = also
        super().__init__(inner)

    def decode_to(self, target: int) -> int:
        # The inner's own move: a native decoder's decodes without handing bytes over.
        return decode_to(self._inner, target)

    def try_get_size(self) -> int | None:
        """The inner's cheap size, as ``ArchiveStreamImpl.size`` asks it."""
        return ask_cheap_size(self._inner)

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            super().close()
        finally:
            also, self._also = self._also, None
            if also is not None:
                also()
