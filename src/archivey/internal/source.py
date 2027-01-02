"""``ArchiveSource`` — the one object every archive source becomes at the boundary.

``open_archive`` and ``detect_format`` build one of these from whatever the caller
passed — a path, a stream, an fsspec ``OpenFile`` or a volume list — through
:func:`~archivey.internal.volumes.resolve_source`, and hand it to detection and then to
the backend. ``open_stream`` uses ``resolve_source`` for an ``OpenFile`` and calls
:meth:`ArchiveSource.for_path` or :meth:`ArchiveSource.for_stream` otherwise.
It **is** the stream they read (third-party parsers get it directly), and it carries
every guarantee the raw source must give:

- **Full-count.** ``read(n)`` returns ``n`` bytes unless the source is exhausted. A raw
  ``read(n)`` may legally return short, and header parsers — archivey's and the stdlib's —
  issue one ``read(n)`` and treat a short as EOF. ``None`` from the caller's ``read`` is
  not exhaustion: a non-blocking stream returns it when nothing is ready, and this object
  raises ``BlockingIOError`` rather than handing that on as a short read or as EOF. That
  holds for a raw source and for one that is already buffered. How the guarantee is
  supplied is chosen once, at construction: an already-buffered source
  (``BytesIO``, an ``open()`` handle, a path's own handle) passes through; a seekable raw
  source gets a fixed-size read buffer this object builds and owns; a non-seekable raw
  source is gathered by re-asking for the missing bytes, with no read-ahead. Off the
  fact-length fast path, a read re-asks after a short return whatever the shape,
  because a non-blocking buffered stream hands back what has arrived short and only
  answers ``None`` on the next read.
- **Ownership.** It closes what archivey opened or built — a path's handle, a joined
  volume set, its own read buffer — and never the caller's object. The buffer is
  detached rather than closed, so the caller's raw stream survives it.
- **Bounded reads.** No ``read(n)`` asks the source for more than it can still supply:
  clamped when the remaining length is a fact, served in steps when it is not
  (:func:`read_within_reach`). A third-party parser calls ``read(n)`` with a size read
  out of the archive and will never call an archivey method, so this is the ordinary
  ``read``, not a separate one. The bound runs over the full-count strategy, never over
  the raw inner: ``read_within_reach`` takes one ``read`` as final.
- **Cheap facts.** ``path`` when a real file exists, ``volume_paths`` for a joined set of
  files, ``size`` when it is a fact, ``size_hint``, ``name``, ``seek_is_expensive``,
  all settled at construction.

Two reads are not full-count, on purpose, and both exist only on a non-seekable
source. :meth:`ArchiveSource.read_arrived` (and the raw view over it,
:meth:`ArchiveSource.arrived_view`) returns what has arrived, so a buffer that gathers
its own full-count reads can fill without waiting for a writer that keeps a pipe open.
:meth:`ArchiveSource.peek_arrived` does the same for the detection replay prefix.

A non-seekable source also holds the **detection replay prefix**: :meth:`peek` fills it
without consuming, and ``read`` drains it before reaching the source. Detection and the
backend therefore see the same object, and nothing is swapped in between.

A seekable caller stream needs no replay prefix: detection seeks it back to where it
found it. The archive may start past offset 0 there, wherever the caller left the
stream. Before a backend
reads it, :meth:`ArchiveSource.rebase_to_current_position` **rebases** the source so
that position reads as offset 0.

Only a size that is a **fact** clamps a read — ``stat`` on a path, a ``BytesIO``'s buffer,
``fstat`` on a regular file, a joined set's measured parts. An integer ``size`` attribute
on a caller's object (the fsspec convention) is a hint: it only steps a read, because
clamping on a hint that understates would truncate a legitimate read. :attr:`size` is the
fact alone, so every slice or shared view built over this object — which asks
``source_byte_size``, and that reads ``size`` first — clamps on a fact or steps too. The
hint survives as :attr:`size_hint` for the questions that want the cheap answer and
bound no read: detection's cost receipt takes it as the total size, and the reader's
``_trusted_source_size`` filters it for extraction's archive-wide ratio, where it is both
``compressed_source_size`` (the denominator) and the complement that decides whether a
live byte counter stands in. ``on_source_read``'s reports show it as the size when there
is no fact, without taking it for the source's end. ``_trusted_source_size`` does not
take a caller's non-seekable stream's hint: nothing can check a pipe's claim, and an
inflated one would switch off both ratio guards. A member stream's hint is its
container's declared length (:attr:`seek_is_expensive`) and is taken, seekable or not;
that declaration is unchecked too until the container's end-of-member check runs, after
the payload is decoded.

What stays outside, as wrappers over this object that keep its guarantees: measurement
(``SeekCountingStream``), and ZIP's start offset (a ``SlicingStream``). Member-level
streams — slices, shared views, decompressors — sit above the source and have their own
ownership rules (``dev-docs/topics/stream-ownership.md``).
"""

from __future__ import annotations

import bz2
import contextlib
import gzip
import io
import lzma
import os
import stat
import sys
import zipfile
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol, cast

from archivey.exceptions import ArchiveyError, ArchiveyUsageError, TruncatedError
from archivey.internal.arg_checks import raise_if_text_stream
from archivey.internal.caller_stop import (
    is_archiveys_own,
    raise_as_source_failure,
    raise_recarried,
)
from archivey.internal.overrides import override
from archivey.internal.read_progress import LocalPartsReporter, SourceReadReporter

# ``archive_stream`` imports nothing back from the source boundary (this module, the
# detection workspace, ``volumes``), so :func:`seek_is_expensive` can type-test it here
# without a lazy import.
from archivey.internal.streams.archive_stream import (
    ArchiveStreamImpl,
    raise_if_closed_source,
)
from archivey.internal.streams.callers_source import (
    from_source_callback,
    mark_source_read,
)
from archivey.internal.streams.kept_errors import KeptError
from archivey.internal.streams.streamtools import (
    DEFAULT_UNKNOWN_LENGTH_READ_STEP,
    ReadOnlyIOStream,
    SlicingStream,
    ensure_bufferedio,
    is_seekable,
    read_within_reach,
    source_byte_size,
    source_name,
    source_size_fact,
    underlying_stream,
)
from archivey.internal.streams.streamtools.binaryio import (
    OverReadError,
    ask_resume_offset,
    ask_seek_is_expensive,
    is_stall_of,
    read_arrived,
    read_blocking,
    readinto_via_read,
    try_readinto,
)

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

    from archivey.internal.backends.tar.multivolume import StitchedTar
    from archivey.internal.remote import FsspecDecompressed, RangeSource
    from archivey.types import OnSourceRead


def raise_if_source_ended_early(exc: BaseException) -> None:
    """Raise :class:`TruncatedError` from ``exc`` when it is an ``EOFError`` that the
    caller's source raised; return otherwise.

    A file, pipe or socket ends with ``b""``. The sources that raise ``EOFError``
    instead are decompressors over data that is cut short (``gzip.GzipFile``,
    ``bz2.BZ2File``, ``lzma.LZMAFile``), so the archive they hold is cut too. Decided
    here, where the source is read, so opening, listing and reading a member agree
    whatever the format. A caller's stop (``from_source_callback``) keeps its type."""
    if isinstance(exc, EOFError) and not from_source_callback(exc):
        raise TruncatedError(
            f"The source ended early: {str(exc) or type(exc).__name__}"
        ) from exc


class JoinedVolumes(Protocol):
    """What :meth:`ArchiveSource.for_volumes` needs from a joined set.

    ``ConcatenatedFile`` in ``volumes.py`` is the one implementation. It is named by shape
    here because ``volumes.py`` builds sources and this module must not import it back.
    """

    @property
    def size(self) -> int: ...
    @property
    def volume_count(self) -> int: ...
    @property
    def volume_paths(self) -> list[Path]: ...
    @property
    def volume_ranges(self) -> list[tuple[int, int]]:
        """``(start, size)`` of each volume in the concatenated byte space."""
        ...

    @property
    def volume_items(self) -> list[Path | BinaryIO]: ...
    @property
    def stitched_tar(self) -> StitchedTar | None: ...
    @property
    def seek_is_expensive(self) -> bool: ...
    def read(self, n: int = -1, /) -> bytes: ...
    def seek(self, offset: int, whence: int = 0, /) -> int: ...
    def tell(self) -> int: ...
    def close(self) -> None: ...


class _GatheringReader:
    """Full-count ``read(n)`` over a source that may return short, with no buffer.

    ``BufferedReader`` would also be full-count, but it reads *ahead*, and from a pipe that
    over-read cannot be given back. This re-asks for the bytes still missing instead
    (:func:`read_exact`), so ``read(n)`` takes exactly ``n`` bytes from the source.
    Every full-count read of a non-seekable raw source goes through one.
    :meth:`ArchiveSource.read_arrived` and :meth:`ArchiveSource.peek_arrived` do not:
    they read the caller's object directly, for what has arrived. The other shapes use one
    for every read off :meth:`ArchiveSource.read`'s fact-length fast path. A blocking
    buffered inner is already full-count, so a sized read costs one extra read at EOF
    there, and a drain costs one Python-level read per ``drain_chunk`` plus the join.
    A non-blocking buffered inner returns short with what has arrived before it ever
    returns ``None``, which is why the re-ask is needed there at all.

    The inner is the caller's object or a path's handle, un-normalised. The one
    assumption made about it is that ``read(n)`` for ``n > 0`` returns at most ``n``
    bytes, and ``b""`` only at EOF; more than ``n`` raises. ``read(0)`` is answered
    without asking it, since ``read(0)`` is not free on every source. ``None`` —
    nothing ready on a non-blocking stream, which is not EOF — raises
    ``BlockingIOError``, including when it follows a short chunk. The first refusal
    has taken nothing, so the caller can read again. A refusal after a short chunk
    has already taken those bytes out of the source; they go to ``give_back``, which
    puts them in front of the next read (:meth:`ArchiveSource._give_back`).

    There is no ``read(-1)``: an inner may have no ``readall``
    (``io.BufferedRWPair``, ``GzipFile`` over a pipe), and a non-blocking buffered
    one hands back the arrived prefix rather than ``None``. A drain
    (:meth:`ArchiveSource._drain`) is full-count reads of ``drain_chunk`` bytes
    instead, gathered there so a failed one can give them back. A raw inner drains in
    ``io.DEFAULT_BUFFER_SIZE`` steps, because a raw ``read(n)`` allocates ``n``
    bytes on every call whatever arrives; a buffered one takes larger steps, since
    it fills each request itself.
    """

    __slots__ = ("_inner", "drain_chunk", "give_back")

    def __init__(
        self, inner: BinaryIO, *, drain_chunk: int = io.DEFAULT_BUFFER_SIZE
    ) -> None:
        self._inner = inner
        #: The size of each read a drain makes.
        self.drain_chunk = drain_chunk
        #: Takes the bytes a read gathered before a re-ask raised, so the next read
        #: returns them (:meth:`ArchiveSource._give_back`); ``None`` drops them.
        self.give_back: Callable[[bytes], None] | None = None

    def read(self, n: int = -1, /) -> bytes:
        if n <= 0:
            if n == 0:
                return b""
            raise ValueError("a drain reads in drain_chunk steps; see the docstring")
        data = read_blocking(self._inner, n)
        got = len(data)
        if got == n:
            return data  # common case: no copy
        if got > n:
            raise OverReadError(
                f"inner returned {got} bytes for read({n}): {self._inner!r}"
            )
        if got == 0:
            return b""
        # Re-ask for the rest. A re-ask that raises (``None``, an error, Ctrl-C) has
        # these bytes already out of the source: they go to ``give_back``.
        parts = [data]
        try:
            while got < n:
                more = read_blocking(self._inner, n - got)
                if not more:
                    break
                if len(more) > n - got:
                    raise OverReadError(
                        f"inner returned {len(more)} bytes for read({n - got}): "
                        f"{self._inner!r}"
                    )
                parts.append(more)
                got += len(more)
        except BaseException:
            if self.give_back is not None:
                self.give_back(b"".join(parts))
            parts.clear()
            raise
        return b"".join(parts)


# See _readinto_or_stall: PyPy's BufferedRandom.readinto over-reports at the end. The
# flag covers every stream, not a type: ``tempfile.NamedTemporaryFile`` and a spilled
# ``SpooledTemporaryFile`` wrap the broken file without being ``io.BufferedRandom``.
_UNDER_PYPY = sys.implementation.name == "pypy"


def _readinto_or_stall(reader: object, view: memoryview) -> int | None:
    """On CPython, :func:`try_readinto` with a 0 into a non-empty buffer confirmed by
    ``read``; under PyPy, ``read`` alone.

    A non-blocking stream with nothing ready answers ``readinto`` with ``None``, which
    raises. A caller's own object can answer 0 instead, the same as at the end (PyPy's
    buffered reader does, but under PyPy this path is not taken), so a 0 is asked again
    with ``read``: ``b""`` is the end, ``None`` a stall (which raises), and bytes that
    arrived in between are copied in. On CPython that is one more ``read`` each time
    the inner answers 0 into a non-empty buffer: two at the end of a stream of unknown
    length, none on the fact-length path, whose clamp answers the end without I/O.

    The check sits at this boundary because :class:`ArchiveSource` is the only wrapper
    placed directly over a caller's stream; every other ``try_readinto`` caller reads
    a stream that has already come through here, where a 0 is already the end.

    Under PyPy the caller's ``readinto`` is not called for a non-empty buffer. PyPy
    3.11's ``io.BufferedRandom.readinto`` (a ``w+b`` or ``r+b`` file, also under
    ``tempfile.NamedTemporaryFile`` and a spilled ``SpooledTemporaryFile``) returns
    more than it filled on the last partial fill: 16 for the 8 bytes left. ``read`` is
    right. Each call then costs a ``bytes`` and a copy, and a stall still raises, since
    ``read`` answers it with ``None``. A caller whose ``read`` returns more than it was
    asked for is refused with ``ValueError`` there, even when its ``readinto`` is right.
    """
    if _UNDER_PYPY and len(view):
        return readinto_via_read(cast(BinaryIO, reader), view)
    got = try_readinto(reader, view, not_a_refusal=from_source_callback)
    if got != 0 or not len(view):
        return got
    return readinto_via_read(cast(BinaryIO, reader), view)


class _ArrivedView(ReadOnlyIOStream):
    """:meth:`ArchiveSource.arrived_view`: reads are :meth:`ArchiveSource.read_arrived`.

    Not seekable, like the source it reads. Closing it does not close the source,
    but the view refuses reads after it is closed, as the other views do.
    """

    def __init__(self, source: ArchiveSource) -> None:
        super().__init__()
        self._source = source

    @override
    def read(self, n: int = -1, /) -> bytes:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        if n < 0:
            # A drain has to reach the end; the source's own read does that.
            return self._source.read(-1)
        return self._source.read_arrived(n)

    def read_ahead(self, need: int, n: int, /) -> bytes:
        """At least ``need`` bytes, up to ``n``, of what has arrived; fewer only at the
        end. A read that raises after an earlier one took bytes puts them back, so the
        retry returns them."""
        self._checkClosed()
        data = self._source.read_arrived(n)
        if len(data) >= need or not data:
            return data
        parts = [data]
        got = len(data)
        try:
            while got < need and (part := self._source.read_arrived(n - got)):
                parts.append(part)
                got += len(part)
        except BaseException:
            self._source._put_back(b"".join(parts))
            # The frame's own list goes first: the raise's traceback keeps it.
            parts.clear()
            raise
        return b"".join(parts)


class PipeView(ReadOnlyIOStream):
    """A forward-only view of a stream, for ``open_pipe()``:
    ``seekable()`` is ``False``, ``seek`` and ``tell`` raise (``RawIOBase``'s
    defaults, which :class:`ReadOnlyIOStream` keeps), and reads start where ``inner``
    is.

    It gives no ``size`` or ``fileno()``, as a pipe of the same bytes would not, so
    nothing that measures it seeks ``inner`` or decodes ahead. It keeps ``name``, the
    one hint a pipe can carry, so that detection sees the same name whether the
    caller's object could seek or not. ``read`` goes through ``read_blocking``, so a
    stall raises rather than passing for EOF; ``readinto`` is the base class's, which
    fills the buffer from ``read``.

    Not a :class:`DelegatingStream`: that class owns its inner and forwards seeking,
    and this one borrows a caller's stream (``owns=False``) and refuses to seek.
    Closing it closes ``inner`` only when ``owns`` is set.
    """

    # Class defaults, so that ``close()``, which ``IOBase``'s finalizer calls, runs on
    # an instance whose ``__init__`` did not.
    _inner: BinaryIO | None = None
    _owns: bool = False

    def __init__(self, inner: BinaryIO, *, owns: bool, name: str | None) -> None:
        super().__init__()
        self._inner = inner
        self._owns = owns
        self._name = name

    @property
    @override
    def name(self) -> str:  # pyrefly: ignore[bad-override]  # ty: ignore[invalid-property-type-override]  # base is Never; this returns the name the inner carried
        """The name ``inner`` carried, for detection's hints; never opened as a path.

        Raises :exc:`AttributeError` when there is none, as the
        :class:`ReadOnlyIOStream` contract asks.
        """
        if self._name is None:
            raise AttributeError("name")
        return self._name

    def _open_inner(self) -> BinaryIO:
        inner = self._inner
        if inner is None or self.closed:
            raise ValueError("read from a closed pipe view")
        return inner

    @override
    def read(self, n: int = -1, /) -> bytes:
        return read_blocking(self._open_inner(), n)

    @override
    def close(self) -> None:
        if self.closed:
            return
        inner, self._inner = self._inner, None
        try:
            if inner is not None and self._owns:
                inner.close()
        finally:
            super().close()


def _read_directly(reader: BinaryIO) -> BinaryIO | None:
    """The stream an :class:`ArchiveSource` over ``reader`` reads, under the view that
    ``open_pipe()`` puts on it."""
    return reader._inner if isinstance(reader, PipeView) else reader


class ArchiveSource(ReadOnlyIOStream):
    """A read-only stream over one archive source, carrying every source guarantee.

    Build one with :meth:`for_path`, :meth:`for_stream` or :meth:`for_volumes`; the
    constructor itself is private. See the module docstring for what each guarantee
    means and where it comes from.

    Which private fields are set depends only on the shape it was built from:

    ============================  ==========  ============  ===========  ========
    shape                         ``size``    replay        gatherer     seekable
    ============================  ==========  ============  ===========  ========
    path (regular file)           fact        none          none         yes
    path (block device)           ``None``    none          none         yes
    path (FIFO, device, socket)   ``None``    yes           none         no
    fsspec ``OpenFile``           fact        none          none         yes
    directory                     ``None``    yes (unused)  none         no
    buffered caller stream        fact/None   none          none         yes
    seekable raw caller stream    fact/None   none          none         yes
    non-seekable buffered stream  ``None``    yes           none         no
    non-seekable raw stream       ``None``    yes           yes          no
    joined volume set             fact        none          none         yes
    ============================  ==========  ============  ===========  ========

    So a fact length exists only on a seekable source, and replay and gathering only on
    a non-seekable one. ``__init__`` asserts both, and :meth:`read`'s inlined clamp
    relies on them: a fact length alone proves there is nothing to replay or gather.
    A new shape or strategy must keep that true, or change ``read``, ``readinto``,
    ``_read_all``, :meth:`peek`, :meth:`read_arrived`, :meth:`peek_arrived`,
    :meth:`arrived_view` and :meth:`close` together.
    """

    # ``is_seekable`` takes :meth:`seekable` at its word for this class instead of also
    # asking ``fileno()`` whether the object is a pipe: the answer was settled at
    # construction — by ``is_seekable`` itself on a caller's stream, and by ``stat``'s
    # file type on a path — and asking again would open a path source's handle only to
    # learn what ``stat`` already said.
    _SEEKABLE_IS_SETTLED = True

    # The step an unknown-length read is served in. What the number buys is documented
    # once, on :data:`DEFAULT_UNKNOWN_LENGTH_READ_STEP`.
    _UNKNOWN_LENGTH_READ_STEP = DEFAULT_UNKNOWN_LENGTH_READ_STEP

    # Class-level defaults, so that ``close()`` — which ``IOBase``'s finalizer calls — can
    # run on an instance whose construction failed partway. Every one of these is
    # replaced per instance before it matters.
    _owned: BinaryIO | JoinedVolumes | None = None
    _buffer: io.BufferedIOBase | None = None
    _replay: bytearray | None = None
    _full_count: _GatheringReader | None = None
    _close_callbacks: tuple[Callable[[], None], ...] = ()
    _remote: tuple[RangeSource, ...] = ()
    # The file that ``_path`` named before :meth:`start_at`.
    _wrapped_path: Path | None = None
    # What a temporary copy was made of (:meth:`for_temporary_file`).
    _copied_from: tuple[Path | tuple[int, int], ...] | None = None
    # Other volumes that the reader found beside ``path`` (:meth:`note_volumes`).
    _found_volumes: tuple[Path, ...] = ()
    # The ``on_source_read`` reporter for the bytes this source takes from a local
    # file or stream; ``None`` when unset, and for a range source, which reports its
    # requests itself (:meth:`report_reads`).
    _progress: SourceReadReporter | LocalPartsReporter | None = None
    # The reporter for a local source or for the range sources under it. This
    # source's own reads check a stop through this one, not ``_progress``, which
    # is ``None`` for a source made only of range sources.
    _reporter: SourceReadReporter | None = None
    _owned_beneath: BinaryIO | None = None
    _fsspec_decompressed: FsspecDecompressed | None = None
    # Whether the stream is archivey's own, so that an ``ArchiveyError`` from it is a
    # verdict on the data (:meth:`_is_verdict`).
    _archiveys_own = False
    # The size ``on_source_read`` reports for a source read as a pipe
    # (:meth:`read_as_pipe`): it has no length to clamp to and no size hint, which
    # detection would read, yet the file it reads has a size worth showing.
    _report_size: int | None = None
    # Whether this source reads, as a pipe, an object that could seek
    # (``open_pipe()`` over a file or a seekable stream). A refusal then
    # says to open it with ``open_archive()``; from a real pipe that would not help.
    piped_from_seekable: bool = False
    # Where the reader's first byte sits in the file: the offset of a compressed stream
    # behind a ``#!`` script (``open_at_script_payload``), else 0. A codec adds it to
    # the offsets its messages name (``StreamConfig.source_origin``).
    payload_origin: int = 0

    def __init__(
        self,
        *,
        path: Path | None,
        reader: BinaryIO | None,
        seekable: bool,
        size: int | None,
        length: int | None,
        name: str | None,
        caller_stream: BinaryIO | None = None,
        owned: BinaryIO | JoinedVolumes | None = None,
        gatherer: _GatheringReader | None = None,
        buffer: io.BufferedIOBase | None = None,
        volume_paths: Sequence[Path] = (),
        volume_count: int = 1,
        joined: JoinedVolumes | None = None,
        byte_slices: bool = False,
        is_directory: bool = False,
        position: int = 0,
        open_path: Path | None = None,
        seek_is_expensive: bool = False,
    ) -> None:
        super().__init__()
        self._path = path
        # What a lazy handle opens. The same as ``path`` except for a path naming a pipe
        # or device, which has no ``path`` to offer (see :meth:`for_path`).
        self._open_path = path if open_path is None else open_path
        # ``None`` for a path source until its first read (the handle opens lazily), and
        # for a directory, which has no stream at all.
        self._reader = reader
        self._seekable = seekable
        self._size = size
        # The total length when it is a fact, which is all the clamp may use; ``_size``
        # can be a hint.
        self._length = length
        self._name = name
        self._caller_stream = caller_stream
        self._seek_is_expensive = seek_is_expensive
        self._owned = owned
        self._buffer = buffer
        self._volume_paths = list(volume_paths)
        self._volume_count = volume_count
        self._joined = joined
        # A joined set that is one file cut into byte slices (:meth:`for_volumes`).
        self._byte_slices = byte_slices
        self._is_directory = is_directory
        # Logical position, kept here rather than asked of the reader on every read: the
        # clamp needs it, and it is only ever moved through this object. A caller's
        # seekable stream starts wherever the caller left it.
        self._pos = position
        # The furthest position a read of a seekable source has ended at, as of its last
        # seek (``bytes_reached``). Reads only move forward, so that and ``_pos`` hold
        # the furthest position reached, and a read does not pay to keep it. A seek
        # target is not counted until a read moves past it: a seek may land past the
        # end, and only a read proves the bytes exist.
        self._reached = position
        # Where the last seek landed; ``_pos`` still equal to it means no read has
        # returned bytes since.
        self._seek_target = position
        # A read raised and may have left the reader past ``_pos``: the next read
        # sends it back first (:meth:`_resync`).
        self._resync_due = False
        # Set once a read of a non-seekable source raised and may have taken bytes:
        # every later read raises this (:meth:`_refuse_after`).
        self._refusal: KeptError | None = None
        # Only a non-seekable source replays a prefix; a seekable one is rewound instead.
        self._replay = None if seekable else bytearray()
        # Whether a peek met the end of a non-seekable source: the replay prefix then
        # holds every byte not yet read (:meth:`held_rest`).
        self._peek_met_end = False
        # Set for a non-seekable raw source, whose full-count reads all go through it.
        # ``_reader`` is then the caller's object. Only ``read_arrived`` and
        # ``peek_arrived`` read it directly, because a gatherer waits for a full count.
        self._gatherer = gatherer
        if gatherer is not None:
            gatherer.give_back = self._give_back
        # The full-count reader every read off the fact-length fast path shares: the
        # gatherer itself for a non-seekable raw source, else built over ``_stream()`` on
        # first use, since a path source's handle opens lazily (:meth:`_full_count_reader`).
        self._full_count = gatherer
        # The two implications the class docstring's table states and ``read`` relies on.
        assert length is None or seekable, "a fact length on a non-seekable source"
        assert gatherer is None or not seekable, "a gatherer on a seekable source"

    # --- construction --------------------------------------------------------------------

    @classmethod
    def for_directory(cls, path: Path, *, name: str) -> ArchiveSource:
        """A source that names the directory ``path``, kept as given. Nothing checks it
        here: the walk of a directory that cannot be read raises."""
        return cls(
            path=path,
            reader=None,
            seekable=False,
            size=None,
            length=None,
            name=name,
            is_directory=True,
        )

    @classmethod
    def for_path(cls, path: Path, *, volume_count: int = 1) -> ArchiveSource:
        """A source over a file or directory named by ``path``; nothing is opened yet.

        The file's handle opens on the first read, seek or ``fileno()``. A backend that
        needs only the path — the directory reader, ``unrar`` — therefore leaves no handle
        open on the archive, which matters on Windows, where an open handle blocks deleting
        or renaming it. ``volume_count`` is the size of the set ``path`` is the first volume
        of, when discovery found siblings the path does not join (RAR's naming schemes).

        :attr:`path` is absolute (:func:`absolute_path`); the name stays as given.
        """
        if path.is_dir():
            return cls.for_directory(absolute_path(path), name=str(path))
        size: int | None
        seekable = True
        try:
            st = os.stat(path)
        except OSError:
            # Let the first read raise the real error with its own errno; detection and
            # the backends expect ``open()``'s ``FileNotFoundError`` and friends.
            size = None
            absolute = path  # as given, for the name in that error
        else:
            absolute = absolute_path(path)
            size = st.st_size if stat.S_ISREG(st.st_mode) else None
            # The rule ``is_seekable`` applies to an open handle: a pipe, a character
            # device or a socket cannot reposition (a Windows pipe claims it can and
            # then does not); a block device can.
            mode = st.st_mode
            seekable = not (
                stat.S_ISFIFO(mode) or stat.S_ISCHR(mode) or stat.S_ISSOCK(mode)
            )
        return cls(
            # A pipe's path is no file a backend could reopen and re-read: reading it
            # again consumes different bytes. It goes on as a stream archivey opened,
            # through the one handle this source owns.
            path=absolute if seekable else None,
            open_path=absolute,
            reader=None,
            seekable=seekable,
            size=size,
            length=size,
            name=str(path),
            volume_count=volume_count,
        )

    @classmethod
    def for_temporary_file(
        cls, path: Path, *, original: ArchiveSource, directory: BinaryIO
    ) -> ArchiveSource:
        """A source over ``path``, a copy archivey made of ``original``, under the name
        that source had. Closing it closes its own handle on the file, then
        ``directory``, which removes the file."""
        source = cls.for_path(path)
        source._name = original._name
        # Asked now: the caller may close a stream that was copied.
        source._copied_from = tuple(original.files())
        source._owned_beneath = directory
        return source

    @classmethod
    def for_stream(
        cls, stream: BinaryIO, *, pipe: bool = False, length: int | None = None
    ) -> ArchiveSource:
        """Borrow a caller's stream: full-count, never closed by archivey.

        ``length``, from archivey's own code only, is the stream's length when it is
        a fact that :func:`source_size_fact` cannot see: a view of an inner archive's
        bytes that the outer source was checked to hold (``_view_of_taken``).

        Under ``pipe`` a seekable ``stream`` is read through a :class:`PipeView`,
        wrapped before anything here measures it: measuring would seek it to the end
        and back, or make a decompressor decode ahead, to learn a size that pipe mode
        does not use. The result is marked ``piped_from_seekable``. The view
        borrows ``stream``, an :class:`ArchiveSource` included, so the caller's
        object stays open when the archive closes. Without ``pipe`` an
        :class:`ArchiveSource` is returned as it is.
        """
        # A file object closed before the open is the caller's mistake: the caller
        # gets the usage error that a read of a closed source gives, not what
        # measuring the object would raise.
        raise_if_closed_source(stream)
        return cls._for_stream(stream, pipe=pipe, length=length)

    @classmethod
    def _for_stream(
        cls, stream: BinaryIO, *, pipe: bool, length: int | None
    ) -> ArchiveSource:
        raise_if_text_stream(stream)
        if pipe and is_seekable(stream):
            view = PipeView(stream, owns=False, name=source_name(stream))
            piped = cls.for_stream(cast("BinaryIO", view))
            piped.piped_from_seekable = True
            return piped
        if isinstance(stream, ArchiveSource):
            return stream
        size = source_byte_size(stream)
        fact = source_size_fact(stream) if length is None else length
        name = source_name(stream)
        seekable = is_seekable(stream)
        # Where the caller left it: the archive starts there (see
        # :meth:`rebase_to_current_position`), and the clamp counts from it.
        position = stream.tell() if seekable else 0
        expensive = seek_is_expensive(stream)
        if isinstance(stream, io.BufferedIOBase):
            # Already full-count when the stream blocks: ``BufferedIOBase.read(n)``
            # keeps asking its raw until it has ``n`` or reaches EOF. No second
            # buffer, and ``fileno()`` still forwards. A non-blocking one returns
            # short with what has arrived, then ``None``; the reads off the sized
            # fast path re-ask after a short return (:meth:`_full_count_reader`), so
            # that ``None`` raises instead of the short read passing for EOF.
            return cls(
                path=None,
                reader=stream,
                seekable=seekable,
                size=size,
                length=fact,
                name=name,
                caller_stream=stream,
                position=position,
                seek_is_expensive=expensive,
            )
        if not seekable:
            return cls(
                path=None,
                reader=stream,
                gatherer=_GatheringReader(stream),
                seekable=False,
                size=size,
                length=None,
                name=name,
                caller_stream=stream,
                seek_is_expensive=expensive,
            )
        # A seekable raw source: a fixed-size buffer is full-count and its read-ahead is
        # recoverable by seeking. It is archivey's, so it closes with this object — by
        # detaching, so the caller's raw stays open.
        buffer = ensure_bufferedio(stream)
        return cls(
            path=None,
            # typeshed keeps BufferedIOBase and BinaryIO apart; at runtime it is one.
            reader=cast("BinaryIO", buffer),
            seekable=True,
            size=size,
            length=fact,
            name=name,
            caller_stream=stream,
            buffer=buffer,
            position=position,
            seek_is_expensive=expensive,
        )

    @classmethod
    def for_fsspec_decompressed(
        cls,
        decoded: BinaryIO,
        raw: BinaryIO,
        origin: FsspecDecompressed,
        *,
        pipe: bool = False,
    ) -> ArchiveSource:
        """Own the two files archivey opened for an fsspec ``OpenFile`` with a
        ``compression``: fsspec's decompressor ``decoded``, read as :meth:`for_stream`
        reads a caller's stream, and fsspec's file ``raw`` under it. Both close with
        this source, ``decoded`` first, since a decompressor leaves the file it was
        handed open. ``origin`` names the object for ``SOURCE_CHANGE_UNDETECTABLE``.
        Under ``pipe`` the decompressor is read through a :class:`PipeView`, so that
        measuring it decodes nothing ahead."""
        source = cls.for_stream(decoded, pipe=pipe)
        source._owned = decoded
        source._owned_beneath = raw
        source._fsspec_decompressed = origin
        return source

    @classmethod
    def for_range_source(cls, ranged: RangeSource) -> ArchiveSource:
        """Own a :class:`~archivey.internal.remote.RangeSource` built from an fsspec
        ``OpenFile``.

        Its size is a fact (``fs.size`` at open), its reads are full-count, and a seek
        may cost a request, so it is marked ``seek_is_expensive``. A seek decodes
        nothing (:meth:`nearest_resume_offset` answers the target), so the tail reads
        run as on a path, one request each (design D1). It has no path: a
        backend that needs one spools, as for any stream. Closing this source closes the
        range source, which drops its fetched windows; nothing of the caller's is
        closed, since no file object was ever opened.
        """
        source = cls(
            path=None,
            # A RawIOBase whose read is full-count; typeshed keeps it apart from
            # BinaryIO.
            reader=cast("BinaryIO", ranged),
            seekable=True,
            size=ranged.size,
            length=ranged.size,
            name=ranged.name,
            owned=cast("BinaryIO", ranged),
            seek_is_expensive=True,
        )
        source.adopt_remote((ranged,))
        return source

    @classmethod
    def for_volumes(
        cls,
        joined: JoinedVolumes,
        *,
        name: str | None = None,
        byte_slices: bool = False,
    ) -> ArchiveSource:
        """Own a joined volume set.

        The joined set's ``read`` already gathers across volumes, re-asking each one until
        the request or the volume ends, so it passes through, and its caller-stream parts
        need no full-count strategy of their own; it never closes them either. Its size is
        a fact: the sum of ``stat`` sizes for file volumes, and for stream volumes the
        lengths it measured to place its offsets.

        ``byte_slices``: the parts are one file cut into pieces (``x.7z.001``,
        ``x.tar.gz.part01``), or a GNU ``tar -M`` set whose headers between volumes
        ``joined`` drops, so once joined they are that file. Such a source has no
        :attr:`volume_paths`, which name a format's own volumes (a RAR set unrar
        walks), and :attr:`is_byte_slices` tells a backend not to read the parts as
        those.
        """
        return cls(
            path=None,
            # ConcatenatedFile, the one implementation, is a BinaryIO; the protocol only
            # names the facts read off it here.
            reader=cast("BinaryIO", joined),
            seekable=True,
            size=joined.size,
            length=joined.size,
            name=name,
            owned=joined,
            volume_paths=() if byte_slices else joined.volume_paths,
            volume_count=joined.volume_count,
            joined=joined,
            byte_slices=byte_slices,
            seek_is_expensive=joined.seek_is_expensive,
        )

    @classmethod
    def read_as_pipe(cls, source: ArchiveSource) -> ArchiveSource:
        """Own ``source`` and read it as a pipe: once, front to back, from where it is.

        For ``open_pipe()`` over a source archivey opened that can seek: a
        path or an fsspec ``OpenFile`` read by range. (A caller's stream is wrapped in a
        :class:`PipeView` before it is measured, so that nothing seeks it.) The result
        is the non-seekable raw shape, so it has no path, no volume paths and no size,
        and detection and the backend read it as they read a pipe that carries the same
        bytes and the same name. What a pipe-mode read gives therefore never depends on
        whether the object the caller passed can seek. The range sources stay recorded,
        so a change to the remote object is still reported and each request still
        reaches ``on_source_read``. Closing the result closes ``source``.
        """
        view = PipeView(cast("BinaryIO", source), owns=True, name=source._name)
        piped = cls.for_stream(cast("BinaryIO", view))
        piped._owned = cast("BinaryIO", view)
        if source._remote:
            piped.adopt_remote(source._remote)
        piped._fsspec_decompressed = source._fsspec_decompressed
        piped._report_size = source._length
        piped.piped_from_seekable = True
        return piped

    @property
    def caller_closed(self) -> bool:
        """Whether the caller closed the file object it passed in, or one of a volume
        list. A read served from bytes kept in memory asks this, so that it is refused
        as any other."""
        if self._joined is not None:
            return any(
                getattr(item, "closed", False) is True
                for item in self._joined.volume_items
            )
        return getattr(self._caller_stream, "closed", False) is True

    def adopt_remote(self, ranges: tuple[RangeSource, ...]) -> None:
        """Record the range sources this source reads (one, or a volume list's)."""
        self._remote = ranges

    def note_volumes(self, paths: Sequence[Path]) -> None:
        """Record the volumes a reader found itself beside :attr:`path` and reads
        without this source, for :meth:`files`."""
        self._found_volumes = tuple(paths)

    def report_reads(
        self,
        callback: OnSourceRead,
        step: int = 1 << 20,
        nest_level: int = 0,
        *,
        after: SourceReadReporter | None = None,
    ) -> None:
        """Call ``callback`` (``on_source_read``) as this source is read.

        ``after`` reported the reads made to put a volume list together, before this
        source existed: its totals go on.

        A range source reports each request; any other source reports the bytes taken
        from it, about once per MiB (:mod:`archivey.internal.read_progress`).
        """
        name = self._name
        decompressed = self._fsspec_decompressed
        if not name and decompressed is not None:
            # fsspec's decompressing file has no name; the object's URL is the file.
            name = decompressed.url
        # A source with no size fact reports its size hint, so a caller can still draw
        # a percentage: a member stream under a nested reader (the member's declared
        # size), or a caller's stream with an fsspec-style ``size``. The hint only
        # fills in ``SourceProgress.size``; the reporter takes the source's end from a
        # fact alone, so a wrong hint cannot change how often reports come.
        fact = self._length
        hint = self._size if self._report_size is None else self._report_size
        size = fact if fact is not None else hint
        reporter = SourceReadReporter(
            callback, name, size, step, nest_level, size_is_fact=fact is not None
        )
        if after is not None:
            reporter.take_over(after)
        self._reporter = reporter
        self._progress = report_parts(reporter, self._joined, self._remote)

    @property
    def reporter(self) -> SourceReadReporter | None:
        """What this source's reads report to (:meth:`report_reads`), if anything."""
        return self._reporter

    def report_reads_like(
        self, other: ArchiveSource, *, after: SourceReadReporter | None = None
    ) -> None:
        """Report this source's reads to the callback ``other`` reports to, if any:
        for a source that takes over from ``other`` (a split set beside a stub).
        ``after`` is :meth:`report_reads`'s."""
        reporter = other._reporter
        if reporter is not None:
            reporter.raise_if_stopped()
            self.report_reads(
                reporter.callback, reporter.step, reporter.nest_level, after=after
            )

    def progress_reporter(
        self, name: str | None, size: int | None
    ) -> SourceReadReporter | None:
        """A reporter for another file that holds this archive's bytes (a ``.cue``
        sheet's track), or ``None`` when this source does not report."""
        reporter = self._reporter
        return None if reporter is None else reporter.successor(name, size)

    def _raise_if_stopped(self) -> None:
        """Raise what ``on_source_read`` raised before the next source I/O, so a read
        after a stop never waits on or reads the caller's source. The same for the
        refusal after a read that lost its place (:meth:`_refuse_after`)."""
        if self._reporter is not None:
            self._reporter.raise_if_stopped()
        if self._refusal is not None:
            self._refusal.raise_again()

    def flush_progress(self) -> None:
        """Deliver an ``on_source_read`` report that came due while archivey's own
        thread read this source; called on a caller's thread. Nothing when unset."""
        if self._reporter is not None:
            self._reporter.flush()

    def will_read(self, start: int, end: int) -> None:
        """Say that ``[start, end)`` of this source is read next.

        A remote source (an ``fsspec`` ``OpenFile``) then fetches that span in one
        request, up to the maximum fetch, when the read comes; any other source
        ignores it. A hint never changes the bytes a read returns. Offsets are this
        source's own. A volume list is not hinted: its offsets span several range
        sources.
        """
        if self.is_lone_remote:
            self._remote[0].will_read(start, end)

    # --- cheap facts ---------------------------------------------------------------------

    @property
    def is_lone_remote(self) -> bool:
        """Whether this source reads one ``fsspec`` ``OpenFile`` by range, not a
        volume list."""
        return len(self._remote) == 1 and self._joined is None

    @property
    def remote_sources(self) -> tuple[RangeSource, ...]:
        """The range sources an ``fsspec`` ``OpenFile`` source reads; else empty."""
        return self._remote

    @property
    def fsspec_decompressed(self) -> FsspecDecompressed | None:
        """The ``OpenFile`` read through fsspec's decompressing file; else ``None``."""
        return self._fsspec_decompressed

    @property
    def path(self) -> Path | None:
        """The file this source reads, when there is one; ``None`` for a stream or a set.

        Also ``None`` for a path naming a pipe or a device: such a path is read once,
        through this source, and never handed to a backend to reopen.
        """
        return self._path

    @property
    def codec_path(self) -> Path | None:
        """:attr:`path` for a codec to open itself, or ``None`` to read through this
        source.

        ``None`` while ``on_source_read`` is reporting this source's reads
        (:meth:`report_reads`): a codec that opened the path would read past the
        reporter. Reading through the source gives the same bytes and result.
        """
        return None if self._progress is not None else self._path

    @property
    def is_directory(self) -> bool:
        """Whether this source names a directory; it then has no stream at all."""
        return self._is_directory

    @property
    def volume_paths(self) -> list[Path]:
        """The files of a joined set, in order, when every volume is a file; else empty."""
        return list(self._volume_paths)

    @property
    def volume_count(self) -> int:
        """How many volumes this source spans (``1`` for a single file or stream)."""
        return self._volume_count

    @property
    def is_byte_slices(self) -> bool:
        """Whether the joined set is one file cut into byte slices, not a format's own
        volumes (:meth:`for_volumes`)."""
        return self._byte_slices

    @property
    def joined(self) -> JoinedVolumes | None:
        """The joined set this source reads, for a volume list; else ``None``."""
        return self._joined

    def files(self) -> Iterator[Path | tuple[int, int]]:
        """The files of this machine that the bytes come from, one for each volume: the
        path, or the ``(st_dev, st_ino)`` of an open file, whose name may be another
        file's by now or not a path at all. The view that ``open_pipe()`` puts on a
        source, a temporary copy, fsspec and a script before the archive hide none
        of them."""
        if self._copied_from is not None:
            yield from self._copied_from
            return
        if self._remote:
            from archivey.internal.remote import protocol_of

            for ranged in self._remote:
                if protocol_of(ranged.fs) in ("file", "local"):
                    yield Path(ranged.path)
        if self._joined is not None:
            for item in self._joined.volume_items:
                yield from (item,) if isinstance(item, Path) else _open_file(item)
        elif self._fsspec_decompressed is not None and self._owned_beneath is not None:
            yield from _open_file(self._owned_beneath)
        elif (path := self._path or self._wrapped_path) is not None:
            yield path
            yield from self._found_volumes
        else:
            stream = self._caller_stream
            if isinstance(stream, PipeView):
                stream = stream._inner
            if isinstance(stream, ArchiveSource):
                yield from stream.files()
            elif stream is not None:
                yield from _open_file(stream)

    @property
    def size(self) -> int | None:
        """The source's total length when it is a fact, else ``None``.

        The one length anything may clamp a read to. ``source_byte_size`` reads it first,
        so a slice or shared view over this source clamps on a fact or not at all.
        """
        return self._length

    @property
    def size_hint(self) -> int | None:
        """The source's total length when cheaply known, a caller's claim included.

        What ``source_byte_size`` said of the caller's object, measured once: an fsspec
        ``size`` attribute counts here and not in :attr:`size`. Read by detection's total
        size and by ``compressed_source_size`` (which skips it on a caller's non-seekable
        stream) and its complement, the choice of whether a byte counter stands in,
        and by ``on_source_read``'s reports when there is no fact (``report_reads``);
        never for bounding a read.
        """
        return self._size

    @property
    def bytes_pulled(self) -> int | None:
        """How many bytes this source has taken from a non-seekable stream so far, or
        ``None`` for a seekable source and for a directory, which has no stream.

        What was consumed plus the replay prefix detection peeked and nothing has read
        yet: every byte the pipe has given up. The live ratio denominator of an archive
        read straight from a pipe, where no codec input counter stands in
        (``BaseArchiveReader.compressed_bytes_consumed``). A forward-only source never
        re-reads, so this is exactly the archive bytes read, and at the end of the
        source it is the whole size.
        """
        replay = self._replay
        if replay is None or self._is_directory:
            return None
        return self._pos + len(replay)

    @property
    def bytes_reached(self) -> int | None:
        """The furthest offset a read of a seekable source has ended at, or ``None``
        for a non-seekable source and for a directory.

        The live ratio denominator of an archive read from a seekable stream whose
        size archivey does not know (``BaseArchiveReader.compressed_bytes_consumed``),
        as :attr:`bytes_pulled` is for a pipe. It never passes the bytes the archive
        has, since a read stops at the end and a seek counts only once a read returns
        bytes after it; reading again what was read adds nothing.
        """
        if self._replay is not None or self._is_directory:
            return None
        pos = self._pos
        if pos == self._seek_target:
            return self._reached
        return max(self._reached, pos)

    @property
    def seek_is_expensive(self) -> bool:
        """Whether a seek on this source may re-decode what it skips.

        True when the caller's stream is archivey's own member stream
        (``ArchiveStreamImpl``) or a standard-library decompressing file object, under
        any pass-through buffer (see :func:`seek_is_expensive`), and for a joined set
        with such a stream among its volumes: a read near the end of the set seeks that
        volume. A path, and a caller stream that is a file or a ``BytesIO``, answer
        ``False``. Whether a given seek is still cheap is
        :meth:`nearest_resume_offset`'s answer: a member stored as-is is a slice.
        """
        return self._seek_is_expensive

    def nearest_resume_offset(self, target: int) -> int | None:
        """The offset, at or before ``target``, that a seek to ``target`` decodes from.

        ``target`` itself on a seekable source whose seek is a pointer move: a path, a
        file, a ``BytesIO``. A source that borrows a stream whose seek may re-decode
        (:attr:`seek_is_expensive`) passes the question to that stream, under any
        pass-through buffer: a stored ZIP entry or an uncompressed TAR member, a slice
        of its archive's bytes, answers ``target``, and a decoder answers where it
        would restart. A remote source (a ``RangeSource``) answers ``target``: a
        range request starts anywhere. A joined set asks the volume that holds
        ``target``.
        ``None`` when nothing answers (a stream with no such method) and on a source
        that cannot seek. Offsets are the borrowed stream's own, as :meth:`seek`'s
        are.
        """
        if not self._seekable:
            return None
        if not self._seek_is_expensive:
            return target
        return ask_resume_offset(underlying_stream(self._reader), target)

    @property
    @override
    def name(self) -> str:  # pyrefly: ignore[bad-override]  # ty: ignore[invalid-property-type-override]  # base is Never; a source has a path when the caller gave one
        """The source's path, or raise :exc:`AttributeError` if it has none.

        Raising keeps ``hasattr(..., "name")`` false for a nameless stream, the
        :class:`ReadOnlyIOStream` contract.
        """
        if self._name is None:
            raise AttributeError("name")
        return self._name

    # --- stream surface ------------------------------------------------------------------

    @override
    def seekable(self) -> bool:
        return self._seekable

    def _stream(self) -> BinaryIO:
        """The stream reads go to, opening a path source's handle on first use.

        Raises once the source is closed, and for a directory, which has no stream.
        """
        reader = self._reader
        if reader is not None:
            return reader
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        if self._is_directory:
            raise io.UnsupportedOperation(f"{self._path} is a directory, not a stream")
        assert self._open_path is not None
        # The handle outlives this statement; its owner closes it.
        handle = open(self._open_path, "rb")  # noqa: SIM115
        self._owned = handle
        self._reader = handle
        # A size that ``stat`` could not answer at construction (the file appeared since,
        # or is not a regular file) stays a non-fact: reads step.
        return handle

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        self._checkClosed()
        try:
            if self._resync_due:
                self._seek_back()
            if n is None or n < 0:
                return self._read_all()
            # The common case, inlined: a sized read of a source whose length is a fact
            # — which proves there is nothing to replay and no gathering (the class
            # docstring's table). This is ``read_within_reach``'s clamp branch; every
            # read of an archive pays for this method's frames, so the rest of the
            # dispatch is kept off it.
            reader = self._reader
            length = self._length
            if length is not None and reader is not None:
                # A fact length skips replay and gathering. It does not promise the
                # inner's ``read`` returns bytes: ``None`` is still a stall. Nothing
                # left, or nothing asked, is answered without I/O. A short return is
                # taken as final with no re-ask: a fact length comes only from a regular
                # file, a memory buffer or a joined set (``source_size_fact``,
                # ``for_volumes``), each full-count by construction, so a short here is
                # the inner breaking its own contract, not a stall.
                reporter = self._reporter
                if reporter is not None:
                    # A stop ``on_source_read`` raised holds before any I/O, and at the
                    # end too, where the read that took the last bytes lost them.
                    reporter.raise_if_stopped()
                avail = min(n, length - self._pos)
                if avail <= 0:
                    return b""
                data = read_blocking(reader, avail)
                if len(data) > avail:
                    # The excess is already consumed and cannot be given back, so this
                    # refuses rather than clamps, as the gathering reader does. Measured
                    # in this method on a ``BytesIO``: 3-10 ns a read (1-2% at 64 B and
                    # 4 KiB), inside run-to-run noise.
                    raise OverReadError(
                        f"inner returned {len(data)} bytes for read({avail}): {reader!r}"
                    )
                self._pos += len(data)
                if self._progress is not None and data:
                    self._progress.read(self._pos, len(data))
                return data
            if n == 0:
                # As on the fast path: a stop holds for an empty read too.
                self._raise_if_stopped()
                return b""
            if self._replay:
                head = self._take_replayed(n)
                if len(head) == n:
                    return head
                try:
                    rest = self._read_source(n - len(head))
                except BaseException:
                    self._put_back(head)
                    raise
                return head + rest
            return self._read_source(n)
        except BaseException as exc:
            self._raise_failed(exc)
            raise

    def _take_replayed(self, n: int) -> bytes:
        """Consume up to ``n`` bytes of the replay prefix; non-seekable only.

        Every read that serves the prefix before the source goes through here, so the
        prefix and ``_pos`` move together.
        """
        replay = self._replay
        assert replay is not None
        # Replayed bytes are not reported, but a stop holds for them too.
        self._raise_if_stopped()
        if n >= len(replay):
            # The whole prefix: one copy, where a slice would copy it twice.
            head = bytes(replay)
            replay.clear()
        else:
            head = bytes(replay[:n])
            del replay[:n]
        self._pos += len(head)
        return head

    def _full_count_reader(self) -> _GatheringReader:
        """The one full-count, ``None``-refusing reader off the fact-length fast path.

        ``read_within_reach`` and :meth:`peek` take one short ``read`` as final, so the
        reader under them re-asks; see :class:`_GatheringReader` for what that costs on
        each shape. Built on first use and dropped when ``_stream()`` changes
        (:meth:`rebase_to_current_position`, :meth:`close`).
        """
        reader = self._full_count
        if reader is None:
            reader = self._full_count = _GatheringReader(
                self._stream(), drain_chunk=self._UNKNOWN_LENGTH_READ_STEP
            )
            if self._replay is not None:
                reader.give_back = self._give_back
        return reader

    def _read_source(self, n: int) -> bytes:
        self._raise_if_stopped()
        remaining = None if self._length is None else self._length - self._pos
        data = read_within_reach(
            self._full_count_reader(),
            n,
            remaining=remaining,
            step=self._UNKNOWN_LENGTH_READ_STEP,
            give_back=None if self._replay is None else self._give_back_before,
        )
        self._pos += len(data)
        if self._progress is not None:
            self._progress.read(self._pos, len(data), at_end=len(data) < n)
        return data

    def _put_back(self, taken: bytes) -> None:
        """Undo :meth:`_take_replayed`, or :meth:`read_arrived`, for ``taken``, when the
        source read after it raised: a read that raises returns nothing, so the retry
        starts with them."""
        replay = self._replay
        assert replay is not None
        replay[:0] = taken
        self._pos -= len(taken)

    def _read_all(self) -> bytes:
        if self._length is not None:
            # A fact length is a seekable source's, which has no replay prefix.
            return self._read_source(max(self._length - self._pos, 0))
        replay = self._replay
        head = self._take_replayed(len(replay)) if replay else b""
        try:
            rest = self._drain()
        except BaseException:
            if head:
                self._put_back(head)
            raise
        self._pos += len(rest)
        if self._progress is not None:
            self._progress.read(self._pos, len(rest), at_end=True)
        return head + rest if head else rest

    def _drain(self) -> bytes:
        """The source to its end, in full-count sized reads (the inner may have no
        ``readall``), so a stall after a short chunk raises.

        A step that raises after earlier ones returned bytes gives those back for
        the retry: into the replay prefix of a source that cannot seek. A seekable
        one is sent back to ``_pos`` instead (:meth:`_resync`).
        """
        self._raise_if_stopped()
        reader = self._full_count_reader()
        step = reader.drain_chunk
        parts: list[bytes] = []
        try:
            while part := reader.read(step):
                parts.append(part)
        except BaseException:
            if self._replay is not None:
                self._give_back_before(b"".join(parts))
            # The frame's own list goes first: the raise's traceback keeps it.
            parts.clear()
            raise
        return b"".join(parts)

    def _give_back(self, taken: bytes) -> None:
        """Keep ``taken``, bytes a read that raised took from a source that cannot
        seek, at the end of the replay prefix: the next read returns them where they
        were. They count toward ``on_source_read`` now, as a peek's do, since the
        replay that serves them later reports nothing.

        The gathering reader gives back here, the first to raise; the readers above
        it, whose earlier bytes come before those, give back with
        :meth:`_give_back_before`.
        """
        replay = self._replay
        assert replay is not None
        if not taken:
            return
        replay.extend(taken)
        self._report_given_back(len(taken))

    def _give_back_before(self, taken: bytes) -> None:
        """:meth:`_give_back` for bytes taken before the ones given back already:
        they go in front of the prefix's bytes from the source, which are all from
        the failed read (it started with the prefix empty, or put its part back)."""
        replay = self._replay
        assert replay is not None
        if not taken:
            return
        replay[:0] = taken
        self._report_given_back(len(taken))

    def _report_given_back(self, n: int) -> None:
        if self._progress is not None:
            # A stop the report raises holds for the next read; the read's own error
            # is the one that propagates.
            with contextlib.suppress(Exception):
                assert self._replay is not None
                self._progress.read(self._pos + len(self._replay), n)

    def _raise_failed(self, exc: BaseException) -> None:
        """Settle the source after a read or seek that raised ``exc``, and raise what it
        becomes: a caller's stop in a new carrier, an ``EOFError`` as
        ``TruncatedError``. Returns for anything else, for the caller to re-raise.

        It is marked first (:func:`~.streams.callers_source.from_source_read`), so the
        error boundaries raise it as itself. That includes what the source raises for a
        seek to an offset read from the archive, which the readers guard. Two kinds are
        not marked, because the readers may translate them: an ``ArchiveyError`` that is
        a verdict on the data (:meth:`_is_verdict`), and ``io.UnsupportedOperation``,
        which becomes ``StreamNotSeekableError``. Any other ``ArchiveyError`` is raised
        as a :class:`~.caller_stop.SourceFailure`, an ``OSError``, until it reaches the
        caller."""
        try:
            raise_if_source_ended_early(exc)
        except TruncatedError as ended:
            self._resync(ended)
            raise
        self._resync(exc)
        if isinstance(exc, Exception):
            raise_recarried(exc)
            if self._is_verdict(exc):
                return
            raise_as_source_failure(exc)
            if not isinstance(exc, io.UnsupportedOperation):
                mark_source_read(exc)

    def reads_archiveys_own(self) -> None:
        """Say that the stream under this source is archivey's own, not the caller's: an
        ``ArchiveyError`` from it is a verdict on the data."""
        self._archiveys_own = True

    def _is_verdict(self, exc: BaseException) -> bool:
        """Whether ``exc``, from a read or seek of the source, says that the data is
        damaged: an ``ArchiveyError`` that archivey's own code raised below this source,
        in a stream of its own or under the caller's wrapper around one."""
        return isinstance(exc, ArchiveyError) and (
            self._archiveys_own or is_archiveys_own(exc)
        )

    def _resync(self, exc: BaseException) -> None:
        """After a read that raised ``exc``, have the next read put a seekable source
        back at ``_pos`` first (:meth:`_seek_back`).

        Every read assumes the source is at ``_pos``, which moves only once a read
        returns. A read that raised may have moved it anyway: steps of a drain that
        returned, or a buffer's raw reads before the one that failed. The seek waits
        for the next read: on a decompressing source a seek back decodes again up to
        ``_pos``, which an interrupt on its way to the caller, or a read nobody
        retries, must not pay for. A source that cannot seek refuses to read on
        (:meth:`_refuse_after`). A stop from ``on_source_read`` is left alone: no call
        after it touches the caller's source.
        """
        if not self._seekable:
            self._refuse_after(exc)
        elif self._reader is not None and not from_source_callback(exc):
            self._resync_due = True

    def _refuse_after(self, exc: BaseException) -> None:
        """After a read of a source that cannot seek raised ``exc``, refuse every later
        read, unless the read is known to have taken nothing that is not given back.

        The source may have moved before it raised. A stream over a socket can raise
        with part of a read consumed, and an ``io.BufferedReader`` drops the pieces of a
        read whose next piece raised. Nothing tells how far it moved, so a read that
        went on could return bytes from the wrong place.

        A read goes on after the source answered ``None``, which says that nothing was
        ready (:class:`_GatheringReader` gives back what came before it), and over
        archivey's own stream, whose next read starts at its position or raises. Not
        after a ``BlockingIOError`` that the source raised: a buffer over a raw stream
        that raised it has dropped what it had gathered.

        A verdict on the data is raised again as it is. It comes from archivey's own
        stream under this one (a nested archive's data that ends early), and says more
        than that this source cannot be read on.
        """
        if self._refusal is not None or self._reader is None:
            return
        read = _read_directly(self._reader)
        if (
            is_stall_of(exc, read)
            or from_source_callback(exc)
            or isinstance(read, ArchiveStreamImpl)
        ):
            return
        if self._is_verdict(exc):
            self._refusal = KeptError.of(exc)
            return
        refusal = ArchiveyUsageError(
            "this source cannot be read on: a read of it failed and may have taken "
            "bytes, and it cannot seek back to them"
        )
        refusal.__cause__ = exc
        self._refusal = KeptError.of(refusal)

    def _seek_back(self) -> None:
        """Send the reader back to ``_pos`` before a read, after one that raised. A
        seek that raises leaves the flag set, so the next read tries again rather than
        read from the wrong place."""
        reader = self._reader
        assert reader is not None
        reader.seek(self._pos)
        self._resync_due = False

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        # The caller already allocated ``b``, so only the clamp matters here, not the
        # step. A replayed prefix or the gathering strategy goes through ``read``.
        self._checkClosed()
        try:
            if self._resync_due:
                self._seek_back()
            if self._replay or self._gatherer is not None or self._reader is None:
                return super().readinto(b)
            # A stop holds before any I/O, and at the end too, as in ``read`` (inlined,
            # as there: every read of an archive pays for this method's calls).
            reporter = self._reporter
            if reporter is not None or self._refusal is not None:
                self._raise_if_stopped()
            # Views released on return: see try_readinto.
            with memoryview(b) as outer, outer.cast("B") as whole:
                limit = len(whole)
                if self._length is not None:
                    limit = min(limit, max(self._length - self._pos, 0))
                if not limit:
                    # Nothing asked, or nothing left: answered without I/O, as ``read``
                    # is.
                    return 0
                with whole[:limit] as view:
                    return self._fill(b, view)
        except BaseException as exc:
            self._raise_failed(exc)
            raise

    def _fill(self, b: WriteableBuffer, view: memoryview) -> int:
        """:meth:`readinto` of ``view``, the part of ``b`` the length leaves."""
        # ``None`` from ``readinto`` is a stall. A missing or refused
        # ``readinto`` falls back to ``read``, which refuses ``None`` too.
        reader = self._reader
        got = _readinto_or_stall(reader, view)
        if got is None:
            return super().readinto(b)
        # Full-count, as ``read`` is: a short fill is asked again, so a non-blocking
        # buffered stream's next ``None`` raises instead of the short fill passing
        # for EOF. A blocking one is short only at EOF, where this costs one call.
        # ``try_readinto`` answers ``None`` only for an object with no usable
        # ``readinto``, a property of its type: once the first call has filled
        # bytes, a later ``None`` would be the object contradicting itself.
        # The buffer bounds what the inner writes, not the count it returns, and
        # that count moves ``_pos``: a count past the buffer is refused, not
        # clamped, as ``read`` refuses an over-read.
        if got > len(view):
            raise OverReadError(
                f"inner returned {got} bytes for readinto({len(view)}): {reader!r}"
            )
        total = got
        try:
            while 0 < got and total < len(view):
                want = len(view) - total
                with view[total:] as rest:
                    got = _readinto_or_stall(reader, rest)
                assert got is not None, f"readinto refused after serving: {reader!r}"
                if got > want:
                    raise OverReadError(
                        f"inner returned {got} bytes for readinto({want}): {reader!r}"
                    )
                total += got
        except BaseException:
            if self._replay is not None and total:
                # Already out of a source that cannot seek, and the prefix is empty
                # here (``readinto`` checks): the next read returns them.
                self._give_back(bytes(view[:total]))
            raise
        self._pos += total
        if self._progress is not None:
            self._progress.read(self._pos, total, at_end=total < len(view))
        return total

    def peek(self, n: int, start: int = 0) -> bytes:
        """The first ``n`` unconsumed bytes, without consuming them; non-seekable only.

        Fills the replay prefix detection reads from. Fewer than ``n`` bytes come back
        only when the source ends first. With ``start``, only the bytes from ``start``
        to ``n`` come back, so a caller that keeps what it peeked before does not copy
        the whole prefix again; the prefix itself keeps every byte. ``None`` from the
        source raises ``BlockingIOError`` rather than coming back as an empty prefix. A
        seekable source is rewound instead of replayed, so this refuses there rather
        than growing a buffer nobody drains.
        """
        _check_peek_range(n, start)
        replay = self._replay
        if replay is None:
            raise io.UnsupportedOperation("peek: the source is seekable; rewind it")
        try:
            # A stop holds for bytes the prefix already holds, as in ``_take_replayed``.
            self._raise_if_stopped()
            missing = n - len(replay)
            if missing > 0:
                # One full-count read: a short return is EOF. ``None`` is a stall, so
                # it raises instead of leaving this prefix short or empty. Not bounded
                # by the step — ``n`` is detection's own window, never a number read
                # out of the archive.
                chunk = self._full_count_reader().read(missing)
                replay.extend(chunk)
                if self._progress is not None:
                    self._progress.read(
                        self._pos + len(replay), len(chunk), at_end=len(chunk) < missing
                    )
                if len(chunk) < missing:
                    self._peek_met_end = True
            return bytes(replay[start:n])
        except BaseException as exc:
            self._raise_failed(exc)
            raise

    def read_arrived(self, n: int) -> bytes:
        """Up to ``n`` bytes of what has arrived; ``b""`` only at the end. Non-seekable only.

        Not full-count, like :meth:`peek_arrived`. Bytes still in the replay prefix
        come back without reading the source. Otherwise this makes one
        :func:`read_arrived` of the source, which waits only while nothing has
        arrived. A buffer whose own ``read`` gathers until it has what its caller
        asked for can fill from this (:meth:`arrived_view`) and not wait for a
        writer that keeps a pipe open. ``None`` from the source raises
        ``BlockingIOError``, as :meth:`read` does.
        """
        if n < 0:
            raise ValueError("read size must be non-negative")
        replay = self._replay
        if replay is None:
            raise io.UnsupportedOperation(
                "read_arrived: the source is seekable; read() is already complete"
            )
        try:
            self._raise_if_stopped()
            if n == 0:
                return b""
            if replay:
                return self._take_replayed(n)
            data = read_arrived(self._stream(), n, not_a_refusal=from_source_callback)
            self._pos += len(data)
            if self._progress is not None:
                self._progress.read(self._pos, len(data), at_end=not data)
            return data
        except BaseException as exc:
            self._raise_failed(exc)
            raise

    def arrived_view(self) -> io.RawIOBase:
        """A raw stream over :meth:`read_arrived`, for a buffer to fill from.

        Non-seekable only. The view does not own this source: closing it leaves
        the source open. A buffer over it (``ReadAheadStream`` with ``fill_arrived``)
        keeps its full-count ``read(n)``, because :meth:`_ArrivedView.read_ahead`
        gathers until it has ``n`` bytes or reaches the end. Only its fills stop
        waiting for bytes nobody asked for yet.
        """
        if self._replay is None:
            raise io.UnsupportedOperation("arrived_view: the source is seekable")
        return _ArrivedView(self)

    def peek_arrived(self, n: int, start: int = 0) -> bytes:
        """Like :meth:`peek`, but makes one read that returns what has arrived.

        When the replay prefix holds fewer than ``n`` bytes, this makes one
        :func:`read_arrived` of the bytes still missing. That read waits only
        while nothing has arrived. So the result is longer than the prefix was
        before the call, or no longer only at the end of the source. A pipe whose
        writer sent less than ``n`` bytes and keeps the pipe open therefore
        answers with what it sent, where :meth:`peek` would wait for the writer
        to close. ``None`` from the source raises ``BlockingIOError``, as it does
        for :meth:`peek`. ``start`` is :meth:`peek`'s, and must not run past the prefix
        already held: past it the answer is empty, and a caller cannot tell that from
        the end of the source.
        """
        _check_peek_range(n, start)
        replay = self._replay
        if replay is None:
            raise io.UnsupportedOperation("peek: the source is seekable; rewind it")
        try:
            self._raise_if_stopped()
            missing = n - len(replay)
            if missing > 0:
                chunk = read_arrived(
                    self._stream(), missing, not_a_refusal=from_source_callback
                )
                if not chunk:
                    self._peek_met_end = True
                replay.extend(chunk)
                if self._progress is not None:
                    self._progress.read(
                        self._pos + len(replay), len(chunk), at_end=not chunk
                    )
            return bytes(replay[start:n])
        except BaseException as exc:
            self._raise_failed(exc)
            raise

    def held_rest(self) -> bytes | None:
        """Every byte of a non-seekable source not yet read, when a peek already holds them.

        That is when a peek met the end of the source: the replay prefix is then the
        rest of the stream, and this copies it without reading the source. ``None``
        otherwise, and on a seekable source.
        """
        if self._replay is None or not self._peek_met_end:
            return None
        return bytes(self._replay)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        if not self._seekable:
            # Before the ``try``: the source is not touched, so it can be read on.
            raise io.UnsupportedOperation("seek")
        pos = self._pos
        try:
            if pos != self._seek_target:
                self._reached = max(self._reached, pos)
            if self._resync_due and whence == io.SEEK_CUR:
                # From where the caller is, not where a failed read left the reader:
                # an absolute seek, with no seek back first. One before the start
                # goes back first, so the caller's stream applies its own rule.
                if pos + offset >= 0:
                    offset, whence = pos + offset, io.SEEK_SET
                else:
                    self._seek_back()
            self._pos = self._seek_target = self._stream().seek(offset, whence)
            self._resync_due = False
            return self._pos
        except BaseException as exc:
            # A seek that raised may have moved the source part of the way. For the
            # caller it did not happen, and an ``io.BufferedReader`` over this source
            # goes on from there: the next read is at the position before it.
            self._pos = pos
            self._raise_failed(exc)
            raise

    @override
    def tell(self, /) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        if not self._seekable:
            # Forward-only: the seek-required refusals rely on ``tell`` raising here, as
            # it does on the pipe itself.
            raise io.UnsupportedOperation("tell")
        # Tracked, not asked of the reader: a path source nobody has read yet sits at 0,
        # and answering that must not open it.
        return self._pos

    @override
    def fileno(self) -> int:
        """Forward ``fileno`` for a file or a caller's buffered stream.

        A gathered raw source does not forward it: the object this reads is not the one
        the descriptor would describe to a caller that bypasses it.
        """
        if self._gatherer is not None or self._joined is not None:
            raise io.UnsupportedOperation("fileno")
        return self._stream().fileno()

    def file_region_inner(self) -> BinaryIO | None:
        """The stream this source reads with no change to bytes or offsets, or ``None``.

        :func:`~archivey.internal.streams.streamtools.slice.file_region` asks for it, to
        find the file under a member's view. A seekable source that neither gathers nor
        joins volumes reads its reader at its own offsets (a rebased one through a
        :class:`SlicingStream`). ``None`` before the handle opens: nothing is opened to
        answer.

        While ``on_source_read`` reports this source's reads (:meth:`report_reads`), a
        reader of the region reads past this source, so it reports what it read
        through :meth:`file_region_report`.
        """
        if not self._seekable or self._gatherer is not None or self._joined is not None:
            return None
        if self._progress is not None and self.file_region_report() is None:
            # Reports that a region reader cannot give (only the local parts of a
            # mixed volume list, which is joined and returned above): the reads go
            # through this source.
            return None
        return self._reader

    def file_region_report(self) -> SourceReadReporter | None:
        """Where a reader of :meth:`file_region_inner`'s file reports its reads, or
        ``None`` when this source does not report.

        Its ``read(position, n)`` takes ``position`` in this source's offsets, as the
        source's own reads give it; its ``raise_if_stopped`` raises again what the
        callback raised.
        """
        progress = self._progress
        return progress if isinstance(progress, SourceReadReporter) else None

    def rebase_to_current_position(self) -> None:
        """Make the current position this source's offset 0.

        A caller's seekable stream is taken to hold the archive starting wherever it was
        positioned. Detection peeks from there and restores it; this then makes every
        backend see ``tell() == 0`` at the first archive byte. The offset arithmetic stays
        in :class:`SlicingStream`, which this puts between itself and its reader.
        """
        if not self._seekable or self._pos == 0:
            return
        start = self._pos
        # The slice borrows its inner, so closing this object still closes exactly what
        # it closed before: its own buffer and nothing of the caller's. It is told the
        # fact length rather than probing its inner, which could answer with a hint.
        self._full_count = None
        self._reader = SlicingStream(
            self._stream(),
            start=start,
            source_size=self._length,
            probe_source_size=False,
        )
        if self._size is not None:
            self._size = max(self._size - start, 0)
        if self._length is not None:
            self._length = max(self._length - start, 0)
        self._reached = max(self._reached - start, 0)
        # Reads move ``_pos`` forward from the last seek, so the target is at or before
        # ``start``: it stays equal to ``_pos`` exactly when no read has
        # returned bytes since.
        self._seek_target -= start
        self._pos = 0
        if self._progress is not None:
            # Reports keep counting from the file's start.
            self._progress.shift(start)

    def start_at(self, offset: int) -> None:
        """Make byte ``offset`` of a seekable source its offset 0, and stop naming the
        file.

        For a compressed stream behind a ``#!`` script: the reader must see the stream
        alone. The path still names the whole file, script included, so a reader that
        reopened it would read the script; :attr:`path` turns ``None`` and the reader
        reads through this source's own handle, as for a caller's stream.
        """
        self.seek(offset)
        self.rebase_to_current_position()
        self._wrapped_path, self._path = self._path, None

    def on_close(self, callback: Callable[[], None]) -> None:
        """Call ``callback`` when this source closes (at once if it already has). It
        must not raise. The rapidgzip child pool ends its idle children this way:
        they hold a copy of this source's descriptor.

        Best effort: a callback added while another thread closes the source may not
        run. The pool also ends its children when the source is collected, so that
        case only delays it."""
        if self.closed:
            callback()
            return
        self._close_callbacks = (*self._close_callbacks, callback)

    @override
    def close(self) -> None:
        if self.closed:
            return
        callbacks, self._close_callbacks = self._close_callbacks, ()
        try:
            # Inside the try: a callback that raises (it must not) still leaves the
            # source closed, with its readers dropped.
            for callback in callbacks:
                callback()
        finally:
            try:
                buffer = self._buffer
                self._buffer = None
                if buffer is not None:
                    # A ``_NonClosingBufferedReader``: it detaches, so the caller's raw
                    # stays open. Before the owned stream closes, as detaching a buffer
                    # whose raw is closed raises.
                    buffer.close()
            finally:
                try:
                    try:
                        owned = self._owned
                        self._owned = None
                        if owned is not None:
                            owned.close()
                    finally:
                        beneath = self._owned_beneath
                        self._owned_beneath = None
                        if beneath is not None:
                            beneath.close()
                finally:
                    # ``read``, ``readinto``, ``seek`` and ``tell`` check ``closed``
                    # first (about 50 ns a call), so a closed ``read(0)`` raises as any
                    # ``io`` stream does. Dropping the readers still refuses the paths without that
                    # check (``peek``, ``peek_arrived``): they reach ``_stream()``, which
                    # checks ``closed``. A borrowed caller stream would otherwise go on
                    # serving bytes to whatever still holds this source.
                    self._reader = None
                    self._gatherer = None
                    self._full_count = None
                    try:
                        super().close()
                    finally:
                        if self._replay is not None:
                            self._replay.clear()

    @override
    def __repr__(self) -> str:
        if self._is_directory:
            return f"ArchiveSource(directory={self._path!r})"
        if self._path is not None:
            return f"ArchiveSource(path={self._path!r})"
        if self._open_path is not None:
            return f"ArchiveSource(pipe={self._open_path!r})"
        if self._joined is not None:
            return f"ArchiveSource(volumes={self._volume_count})"
        return f"ArchiveSource({self._caller_stream!r})"


def _check_peek_range(n: int, start: int) -> None:
    if n < 0:
        raise ValueError("peek size must be non-negative")
    if start < 0:
        raise ValueError("peek start must be non-negative")


# Streams whose seek decodes what it skips: archivey's own member stream, and the
# standard library's decompressing file objects, whose backward seek decodes again from
# the start and whose seek to the end decodes everything (``ZipExtFile`` rewinds the
# same way, stored or not).
_DECODING_STREAMS: tuple[type, ...] = (
    ArchiveStreamImpl,
    gzip.GzipFile,
    bz2.BZ2File,
    lzma.LZMAFile,
    zipfile.ZipExtFile,
)


def _open_file(stream: BinaryIO) -> Iterator[tuple[int, int]]:
    """The ``(st_dev, st_ino)`` of the file ``stream`` reads, when it is one."""
    try:
        st = os.fstat(stream.fileno())
    except (AttributeError, OSError, ValueError, TypeError):
        return  # Not a file of this machine.
    if st.st_ino:
        yield st.st_dev, st.st_ino


def absolute_path(path: Path) -> Path:
    """``path`` as it leads from the current directory now.

    A reader opens its file, folder or volumes again for a read (or gives ``unrar`` the
    path), and a program that has changed directory since would otherwise read another
    file of the same relative path. ``..`` stays, since the part before it may be a
    symlink, except on Windows, which drops it before it looks at the disk."""
    if path.is_absolute():
        return path
    try:
        return Path(os.path.abspath(path)) if os.name == "nt" else path.absolute()
    except OSError:
        return path  # the current directory is gone, or may not be named


def report_parts(
    reporter: SourceReadReporter,
    joined: JoinedVolumes | None,
    remote: Sequence[RangeSource],
) -> SourceReadReporter | LocalPartsReporter | None:
    """Make the range sources ``remote`` report their requests to ``reporter``; return
    what the reads of the source over them (a volume list ``joined``, or one of them)
    report to, or ``None`` when the requests are all of its reads."""
    if not remote:
        return reporter
    # In a volume set a range source reads at its own offsets; its reports add where it
    # starts in the set, so ``position`` means the same as for a local set.
    bases: dict[int, int] = {}
    local: list[tuple[int, int]] = []
    if joined is not None:
        ids = {id(ranged) for ranged in remote}
        pairs = zip(joined.volume_items, joined.volume_ranges, strict=True)
        for item, (start, length) in pairs:
            bases[id(item)] = start
            if id(item) not in ids:
                local.append((start, start + length))
    for ranged in remote:
        ranged.progress = reporter
        ranged.progress_base = bases.get(id(ranged), 0)
    # A list mixing local parts and URLs: the source reports the local parts' bytes, the
    # range sources their requests.
    return LocalPartsReporter(reporter, local) if local else None


def seek_is_expensive(stream: BinaryIO) -> bool:
    """Whether repositioning ``stream`` may cost a re-decode rather than a pointer move.

    True for archivey's own member stream (``ArchiveStreamImpl``): many codecs serve a
    backward seek by decoding again from the start, and a seek to the end decodes
    everything before it. True too for the standard library's ``GzipFile``,
    ``BZ2File``, ``LZMAFile`` and ``ZipExtFile``, which do the same.
    The same holds under a pass-through layer (a ``BufferedReader``, a seek counter),
    which :func:`underlying_stream` peels the way :func:`source_byte_size` does. True as
    well for an :class:`ArchiveSource` that borrows one, which is how ``open_archive``
    hands a member stream to detection, and for a joined set with such a volume. Those
    two record the fact when they are built, so they are asked for it first, before
    any type test: a join handed to ``for_stream`` or passed here directly is neither
    peeled nor a member stream, and must still give the answer it gives itself. The
    peel is the fallback for everything else. Detection reads this to keep its trailer
    and probe reads off such a stream (``dev-docs/topics/detection.md`` §4.2).
    """
    # ``ArchiveSource`` and ``JoinedVolumes`` both carry the fact as a bool property;
    # anything else that does not is answered by the peel.
    own = getattr(stream, "seek_is_expensive", None)
    if isinstance(own, bool):
        return own
    under = underlying_stream(stream)
    return ask_seek_is_expensive(under) or isinstance(under, _DECODING_STREAMS)


# How far before a probe's target a resume point may sit and still count as cheap: a
# cipher block or a small buffer to read again, not a decode.
_RESUME_TOLERANCE = 4096
# How far before the end the tail probes start reading: the gzip ISIZE, the xz stream
# footer and the lzip member trailer all sit in the last 32 bytes.
_TAIL_WINDOW = 64


def seeks_to_end_are_cheap(stream: BinaryIO) -> bool:
    """Whether a probe may read ``stream``'s tail and seek back without decoding.

    True when the stream can seek and the seek is a pointer move
    (:func:`seek_is_expensive` is false). A stream whose seek may re-decode still
    qualifies when it says a seek resumes at, or within
    a few KiB before, each place the probes go (``ArchiveStream.nearest_resume_offset``):
    the last bytes, where the trailers sit; the middle, which an index walk may cross;
    and the current position, which the probe restores. A stored ZIP entry or an
    uncompressed TAR member, a slice of its archive's bytes, answers every target
    itself, and so does a remote source, whose tail costs one range request
    (fsspec-integration design D1). A member of a compressed TAR is a slice of decoded
    data and answers its decoder's resume point. A resume at 0 for a later target is
    not cheap, since a member view clamps a point behind its own start to 0. The end itself is not
    asked: a decoder can resume there, with nothing left to decode, and still decode
    everything before it. A stream that has no cheap length or does not answer is not
    cheap.
    """
    if not is_seekable(stream):
        return False
    if not seek_is_expensive(stream):
        return True
    end = getattr(stream, "size_hint", None)
    if not isinstance(end, int):
        end = source_byte_size(stream)
    if end is None:
        return False
    return all(
        _resumes_near(stream, target)
        for target in (max(end - _TAIL_WINDOW, 0), end // 2, stream.tell())
    )


def seek_to_is_cheap(stream: BinaryIO, target: int) -> bool:
    """Whether a probe may seek the seekable ``stream`` to ``target`` without decoding.

    For a place :func:`seeks_to_end_are_cheap` does not ask about: a decoder with few
    resume points can be cheap at the end and the middle and not in between."""
    return not seek_is_expensive(stream) or _resumes_near(stream, target)


def _resumes_near(stream: BinaryIO, target: int) -> bool:
    """Whether ``stream`` says a seek to ``target`` resumes there or just before."""
    resume = ask_resume_offset(stream, target)
    if resume is None or resume < target - _RESUME_TOLERANCE:
        return False
    # A member view clamps a resume point behind its own start to 0
    # (``SlicingStream.nearest_resume_offset``): a small member of a ``.tar.xz``
    # answers 0, and reaching it decodes the outer stream from its origin. So 0
    # for a later target is no answer.
    return resume > 0 or target == 0


__all__ = [
    "ArchiveSource",
    "JoinedVolumes",
    "absolute_path",
    "report_parts",
    "seek_is_expensive",
    "seek_to_is_cheap",
    "seeks_to_end_are_cheap",
]
