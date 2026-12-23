"""A :meth:`~archivey.formats.ForwardStream.take` whose bytes the reader also follows.

A reader that checks a digest over an inner archive's stored bytes (makeself) would wrap
the bytes to see them, and the inner archive's reader would then read the wrapper,
forward only. This keeps the bytes a ``take()`` of the archive's own source, which the
inner reader reads with random access, and shows the reader each of them once.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from archivey.formats import ForwardStream


def take_watched(
    stream: ForwardStream,
    n: int,
    update: Callable[[bytes], object],
    *,
    unread: int = 0,
) -> tuple[BinaryIO, Callable[[], None]] | None:
    """``stream.take(n)``, with ``update`` called on its bytes, each once and in
    order, as they are read; ``None``, with the stream left where it was, when
    ``stream`` reads forward only (a pipe, a streaming open, decoded bytes) or the
    archive ends inside the ``n`` bytes.

    ``unread`` steps back over that many bytes first, which the walk read while
    looking for the end of a header. Returns the stream to hand
    :meth:`~archivey.formats.ReaderContext.open_nested`, and a function to call once
    the inner archive is read, before the walk moves on: it reads what nothing had
    read yet, or had only read out of order, and gives ``update`` that.

    It is the one place a reader reaches this, so that readers bound for a plugin
    package read no private attribute of ``ForwardStream``, as
    :func:`archivey.internal.salvage.walk_salvage` is for salvage.
    """
    return stream._take_watched(n, update, unread=unread)
