"""A :meth:`~archivey.formats.ForwardStream.take` whose bytes the reader also follows.

A reader that checks a digest over an inner archive's stored bytes (makeself) would wrap
the bytes to see them, and the inner archive's reader would then read the wrapper,
forward only. This keeps the bytes a ``take()`` of the archive's own source, which the
inner reader reads with random access, and shows the reader each of them once.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, BinaryIO, cast

if TYPE_CHECKING:
    from archivey.exceptions import CorruptionError
    from archivey.formats import ForwardStream, _TakenView


def take_watched(
    stream: ForwardStream,
    n: int,
    update: Callable[[bytes], object],
    *,
    unread: int = 0,
) -> tuple[BinaryIO, Callable[[], None]] | None:
    """A seekable view of what ``stream.take(n)`` would read, with ``update`` called on
    its bytes, each once and in order, as they are read; ``None``, with the stream left
    where it was, when ``stream`` reads forward only (a pipe, a streaming open, decoded
    bytes) or the archive ends inside the ``n`` bytes.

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


def over_taken(
    taken: BinaryIO,
    data: BinaryIO,
    damage: Callable[[], CorruptionError | None],
) -> BinaryIO:
    """``data``, to hand :meth:`~archivey.formats.ReaderContext.open_nested` so that
    the inner reader reads it with random access too.

    ``data`` is a seekable stream the reader built over ``taken``, the stream
    :func:`take_watched` returned: the bytes decrypted, say. The inner reader closes
    neither, so the reader can read ``data`` to its end afterwards; it closes ``taken``
    itself.

    ``data`` ends where it finds its own bytes damaged, and ``damage`` then returns the
    error. An error from reading a member's data is raised as that one; the reader
    raises it for the walk. ``data`` does not raise it, because a decompressor that reads
    with random access drops what it decoded before an error of its source.

    Reads raise ``PluginError`` once ``taken`` is closed or passed."""
    from archivey.formats import _TakenLayer

    return cast("BinaryIO", _TakenLayer(cast("_TakenView", taken), data, damage))
