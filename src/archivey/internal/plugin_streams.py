"""A plugin's stream as archivey reads it: every read full, and told what to do with
bytes that fail the plugin's own check."""

from __future__ import annotations

import functools
import io
from typing import BinaryIO, cast

from archivey.exceptions import (
    ArchiveyUsageError,
)
from archivey.formats import (
    ReadStream,
    WrapperStream,
)
from archivey.internal.plugin_nests import NestedData
from archivey.internal.streams.callers_source import (
    from_callers_source,
    from_source_read,
)
from archivey.internal.streams.helper_streams import PrefixedStream
from archivey.internal.streams.kept_errors import is_failed_check
from archivey.internal.streams.streamtools import (
    DelegatingStream,
    FullCountStream,
)

_STDLIB_IO_MODULES = frozenset({"io", "_io", "_pyio"})


# Cached by type: the ABC ``issubclass`` and the module-name check otherwise run on
# every member open (about 190-250 ns, against 70 cached). A process meets few stream
# types; past 64 the oldest is evicted and costs the plain check again.
@functools.lru_cache(maxsize=64)
def _type_reads_full(cls: type) -> bool:
    # A buffered stream from the ``io`` module itself only: a plugin's own
    # ``BufferedIOBase`` subclass inherits no promise about the ``read`` it wrote.
    module = cls.__module__
    # Two of archivey's own do not read full: a ``ReadStream`` is a base for a plugin's
    # raw stream (a ``WrapperStream`` used as it is reads what its inner one does), and
    # a ``prefixed_stream()`` hands on one read of its source at a time.
    if issubclass(cls, (ReadStream, PrefixedStream)):
        return False
    return module.startswith("archivey.") or (
        module in _STDLIB_IO_MODULES and issubclass(cls, io.BufferedIOBase)
    )


def reads_full(stream: object) -> bool:
    """Whether ``stream.read(n)`` returns ``n`` bytes unless it ends, so a plugin's
    member stream needs no :class:`FullCountStream` in front of it.

    A buffered stream of the ``io`` module does (``io.BufferedReader``,
    ``io.BytesIO``); a plugin's own ``io.BufferedIOBase`` subclass is checked like any
    other stream. So does every stream archivey made, a
    ``ReaderSource.view()`` or a ``ReaderContext.decompress()`` result: the stream layer
    keeps that rule, and a short read from one is its end. Anything else may be an
    ``io.RawIOBase`` that stops a read early (at a block boundary, say), and the
    wrapper's cost when it does not is one call per read and no copy.
    """
    return _type_reads_full(type(stream))


def _wrapped(stream: object) -> object | None:
    """The stream that one of the wrappers archivey gives a plugin reads, or that an
    inner member's data reads, or ``None``."""
    if isinstance(stream, WrapperStream):
        return getattr(stream, "inner", None)
    if isinstance(stream, PrefixedStream):
        return stream._data
    if isinstance(stream, DelegatingStream):
        return stream._inner
    if isinstance(stream, NestedData):
        return stream._stream
    return None


class FailedChecks:
    """What the streams of one member's data do with bytes that failed the reader's own
    check: withhold them, or, once :meth:`return_failed` is called
    (``MemberStreamParts.return_failed``), return them and raise on the next read. A
    respawn's new stream is told too."""

    __slots__ = ("_returned", "_streams")

    def __init__(self) -> None:
        self._returned = False
        self._streams: tuple[object, ...] = ()

    def watch(self, *streams: object) -> None:
        """Tell ``streams``, which replace the ones watched before, from now on."""
        self._streams = streams
        if self._returned:
            self.return_failed()

    def return_failed(self) -> None:
        self._returned = True
        for outer in self._streams:
            stream: object = outer
            while stream is not None:
                # Optional on a plugin's stream (docs/adding-a-format.md).
                tell = getattr(stream, "return_failed_chunks", None)
                if tell is not None:
                    tell()
                stream = _wrapped(stream)


def full_count(
    data: BinaryIO | io.RawIOBase, checks: FailedChecks | None = None
) -> BinaryIO:
    """``data`` as archivey reads a reader's stream: full-count. ``checks`` is told of
    the streams, when they give a member's data."""
    stream = cast(BinaryIO, data)
    full = stream
    if not reads_full(stream):
        full = FullCountStream(stream, holds=_may_wait, drops=is_failed_check)
    if checks is not None:
        checks.watch(*((stream,) if full is stream else (stream, full)))
    return full


def _may_wait(exc: Exception) -> bool:
    """Whether ``exc``, from a reader's stream, may wait behind the bytes read before
    it: every error except one from the caller's own source or callback, a stream with
    nothing ready, and a stream that cannot go on after an interrupt. The caller is told
    of those at once."""
    return not (
        isinstance(exc, (BlockingIOError, ArchiveyUsageError))
        or from_source_read(exc)
        or from_callers_source(exc)
    )
