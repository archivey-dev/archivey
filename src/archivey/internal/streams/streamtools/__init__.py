"""Generic binary-stream plumbing — adapt, classify, and slice arbitrary ``BinaryIO``.

This subpackage is the codec- and format-agnostic core of the stream layer: it knows
nothing about archivey's error hierarchy or any codec, only about stdlib binary streams.
That independence is deliberate — it could be lifted out as a standalone library — so
nothing here may import from the rest of ``archivey``, except the ``override`` decorator
shim (``archivey.internal.overrides``), which stands in for ``typing.override``.
``tests/test_streamtools_boundary.py`` enforces the import rule; concept leaks count
too. Do not put archivey types, the error hierarchy, or codec internals in the *API*
of this package (call-site examples in "when to use" comments can stay).

Named exception: the resume-offset query (``nearest_resume_offset``: from where a seek
to a target would decode). ``ask_resume_offset`` in ``binaryio`` is the duck-typing
helper that asks a stream for it. A layer that does not move offsets passes the inner's
answer on unchanged: ``DelegatingStream.nearest_resume_offset``, for a subclass that
sets ``forwards_resume_offset``. ``SlicingStream.nearest_resume_offset`` translates its
contiguous window into the inner's offset space and back. That is generic offset
arithmetic, not the seek-point table: the table stays outside this package. The method
name is archivey-specific; this may move later if the package is lifted out.

Module map:

- :mod:`.base` — ``ReadOnlyIOStream`` / ``DelegatingStream`` (wrapper bases)
- :mod:`.binaryio` — classify/coerce sources (``is_seekable``, ``ensure_binaryio``, …)
  plus ``ask_resume_offset`` (duck-typed resume query; see the named exception above)
  and ``decode_to`` (a forward move that reports where the data ends)
  and ``resolve_seek`` / ``check_seek_args`` / ``check_read_size`` (``io.BytesIO``
  seek-target and argument rules)
- :mod:`.slice` — ``SlicingStream`` / ``SharedView`` bound views + ``fix_stream_start_position``
- :mod:`.shared` — ``SharedSource`` (concurrent independent views over one handle)
- :mod:`.fullcount` — ``FullCountStream`` (full-count reads with no buffer)
- :mod:`.close_also` — ``CloseAlsoStream`` (a close that also ends what is read from)
- :mod:`.locked` — ``LockedStream`` (whole-op lock wrapper)
- :mod:`.kept` — ``KeptBytes`` / ``read_keeping`` / ``read_exact_keeping`` (a failed
  read's bytes, kept for the retry)
- :mod:`.solid` — ``SolidBlockReader`` (forward-only solid demux)
- :mod:`.sparse` — ``SparseStream`` (a sparse file's logical bytes, holes as zeros)

When to use which concurrency helper:

- ``LockedStream`` — one shared handle; hold a lock across each call on it (a
  ``seek``, a ``read``), not across a pair of them: another consumer can move the
  handle between this one's ``seek`` and ``read``. For a library operation that
  seeks and reads inside one call (TAR/ISO). A consumer that needs its own
  position across calls uses a ``SharedView``.
- ``SharedSource`` + ``SharedView`` — each consumer has its own logical
  position; a read seeks under the lock when the handle is not already there
  (ZIP-style shared file).
- ``SolidBlockReader`` — one forward decode; hand out consecutive member slices
  (7z folder / RAR pipe). Not seekable.

Import from this package root rather than the individual modules.
"""

from __future__ import annotations

from archivey.internal.streams.streamtools.base import (
    DelegatingStream,
    ReadOnlyIOStream,
)
from archivey.internal.streams.streamtools.binaryio import (
    DEFAULT_UNKNOWN_LENGTH_READ_STEP,
    BinaryIOWrapper,
    OneReadEachStream,
    OverReadError,
    ReadableStream,
    check_read_size,
    check_seek_args,
    ensure_binaryio,
    ensure_bufferedio,
    is_closed_file_error,
    is_filename,
    is_seekable,
    is_stream,
    raise_if_text_stream,
    raise_if_write_only_stream,
    read_arrived,
    read_exact,
    read_within_reach,
    readinto_or_read,
    readinto_via_read,
    reject_source,
    require_source,
    resolve_seek,
    source_byte_size,
    source_name,
    source_size_fact,
    underlying_stream,
)
from archivey.internal.streams.streamtools.close_also import CloseAlsoStream
from archivey.internal.streams.streamtools.fullcount import FullCountStream
from archivey.internal.streams.streamtools.locked import HandleLock, LockedStream
from archivey.internal.streams.streamtools.shared import SharedSource
from archivey.internal.streams.streamtools.slice import (
    SharedView,
    SlicingStream,
    fix_stream_start_position,
)
from archivey.internal.streams.streamtools.solid import (
    SolidBlockReader,
    skip_forward,
)
from archivey.internal.streams.streamtools.sparse import SparseStream

__all__ = [
    "DEFAULT_UNKNOWN_LENGTH_READ_STEP",
    "BinaryIOWrapper",
    "CloseAlsoStream",
    "DelegatingStream",
    "FullCountStream",
    "HandleLock",
    "LockedStream",
    "OneReadEachStream",
    "OverReadError",
    "ReadOnlyIOStream",
    "ReadableStream",
    "SharedSource",
    "SharedView",
    "SlicingStream",
    "SolidBlockReader",
    "SparseStream",
    "check_read_size",
    "check_seek_args",
    "ensure_binaryio",
    "ensure_bufferedio",
    "fix_stream_start_position",
    "is_closed_file_error",
    "is_filename",
    "is_seekable",
    "is_stream",
    "raise_if_text_stream",
    "raise_if_write_only_stream",
    "read_arrived",
    "read_exact",
    "read_within_reach",
    "readinto_or_read",
    "readinto_via_read",
    "reject_source",
    "require_source",
    "resolve_seek",
    "skip_forward",
    "source_byte_size",
    "source_name",
    "source_size_fact",
    "underlying_stream",
]
