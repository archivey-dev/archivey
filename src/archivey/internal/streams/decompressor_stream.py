"""Seekable decompress *engine*: one stream class, many codec strategies.

:class:`DecompressorStream` owns the buffer, position, seek-point table, and seek
algorithm. Codecs plug in through the :class:`Decoder` protocol (feed / flush /
recreate / index discovery) — not by subclassing the stream.

The decoders live next to their codec in :mod:`archivey.internal.streams.codecs`, as
``<name>_decoder.py`` (``deflate_decoder``, ``ppmd_decoder``,
``xz_decoder``, ``lzip_decoder``, …), with ``framed_decoder`` for the one-shot
decompressors (bzip2, zstd, LZ4).

``codecs.StreamCodec.open`` wires those into an ``ArchiveStream``; this module is
only the shared engine underneath. One exception: above :class:`SeekPoint` sit the
DEFLATE family's shared helpers, the ``zlib.error`` translators, the truncation message
and the inflate step, used by the zlib, gzip, raw DEFLATE and resume decoders.

The file reads top to bottom as:

1. The shared errors and the DEFLATE helpers.
2. The codec contract: :class:`SeekPoint`, :class:`DecodeOut`, :class:`Decoder` and
   :class:`BaseDecoder`.
3. How the decoder is fed, and the caps on the seek table (:data:`MAX_SEEK_POINTS`,
   :data:`MAX_SNAPSHOT_BYTES`).
4. The index-scan helpers the codecs share (:func:`build_index_backwards`,
   :class:`SpacedCollector`, :class:`PrebuiltIndex`).
5. :class:`DecompressorStream` itself.
6. The trailing-data helpers, and the helpers that give back decoder processes.
"""

from __future__ import annotations

import bisect
import bz2
import io
import lzma
import math
import os
import zlib
from collections.abc import Callable, Container, Generator, Hashable, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Any,
    BinaryIO,
    Generic,
    NoReturn,
    Protocol,
    TypeVar,
    cast,
)

from archivey.diagnostics import DiagnosticCode, DiagnosticContext
from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    ReadError,
    StreamChecksumError,
    TruncatedError,
    UnsupportedFeatureError,
    exception_detail,
)
from archivey.internal.caller_stop import is_interrupt
from archivey.internal.diagnostic_contexts import (
    ArchiveEofContext,
    SeekIndexContext,
    SeekTableThinnedContext,
)
from archivey.internal.diagnostics_collector import (
    DiagnosticCollector,
    nothing_held,
    resolve_collector,
)
from archivey.internal.logs import streams as logger
from archivey.internal.overrides import override
from archivey.internal.streams.block_ahead import START_AFTER, InputAhead
from archivey.internal.streams.callers_source import (
    from_callers_source,
    from_source_callback,
    from_source_read,
)
from archivey.internal.streams.checked_spans import CheckedSpans
from archivey.internal.streams.child_process import is_no_verdict
from archivey.internal.streams.kept_errors import KeptError
from archivey.internal.streams.native_memory import end_lzma_decoder
from archivey.internal.streams.resume import (
    ResumeReachedStreamEnd,
    hold_for_planned_seek,
    planning_seek,
)
from archivey.internal.streams.streamtools import (
    ReadOnlyIOStream,
    ensure_bufferedio,
    resolve_seek,
)
from archivey.internal.streams.verification import (
    VerificationProofs,
    ask_verification_proofs,
)

if TYPE_CHECKING:
    from archivey.internal.streams.block_ahead import BlockFinder


class DataAfterEndError(CorruptionError):
    """Input left over in a container coder's compressed data after its codec's end.

    A ZIP member or a 7z coder declares its compressed size, so no honest writer leaves
    bytes there that the codec does not read; a zero byte counts too. 7-Zip reports
    them as a data error ("There are some data after the end of the payload data", or
    "Data Error"). Raised where a stream was opened with
    ``StreamConfig.refuse_input_after_end``, and by raw LZMA, which is container-only,
    whatever it was opened with (:func:`input_after_end_error`). A class of its own so
    a check that reads one byte past a coder's declared output, and discards a decoder
    error there, can still let this one through.
    """


def gzip_corruption(exc: Exception, label: str = "gzip") -> CorruptionError:
    """The error for a ``zlib.error`` from a gzip or zlib stream.

    zlib names a failed trailer check "incorrect data check" (the gzip CRC-32 or the
    zlib Adler-32) or "incorrect length check" (gzip ISIZE); both cover the whole
    member, so they are :class:`StreamChecksumError`. Anything else is damage to
    the deflate body itself, except running out of memory, which raises ``MemoryError``.
    """
    text = str(exc)
    if text.startswith("Error -4 "):  # Z_MEM_ERROR, which zlib raises as its own type.
        raise MemoryError(text) from exc
    if "incorrect data check" in text or "incorrect length check" in text:
        return StreamChecksumError(
            f"Error reading {label} stream: {exception_detail(exc)}"
        )
    return CorruptionError(f"Error reading {label} stream: {exception_detail(exc)}")


# zlib's gzip-window errors for a member header that gzip(1) refuses as unsupported,
# not as damaged: "unknown method 7 -- not supported" (CM other than 8 = deflate), and
# "has flags 0x80 -- not supported" / "is encrypted -- not supported" (a reserved FLG
# bit, which RFC 1952 says a decoder must refuse).
_GZIP_UNSUPPORTED_HEADER = ("unknown compression method", "unknown header flags set")


def input_after_end_error(name: str, output: int | None = None) -> DataAfterEndError:
    """The error for input after a codec's end, where the container refuses it.

    ``StreamConfig.refuse_input_after_end`` (DR-3). The decoders' check
    (``DecompressorStream``) and the bzip2 accelerator's end check both raise it.
    ``output`` is the stream's output before that end, when known. The bytes are
    either data the member carries after the stream or, for a codec that stops at a
    declared output size, the rest of a stream that size cuts short.
    """
    at = "" if output is None else f" after {output} bytes of output"
    return DataAfterEndError(
        f"{name} stream ends{at} before its input does: bytes are left after its end "
        "(data after the stream, or a declared size shorter than the stream)"
    )


def gzip_error(exc: Exception) -> CorruptionError | UnsupportedFeatureError:
    """The error for a ``zlib.error`` from a gzip stream.

    A member header gzip refuses as unsupported is :class:`UnsupportedFeatureError`;
    anything else is :func:`gzip_corruption`.
    """
    if any(text in str(exc) for text in _GZIP_UNSUPPORTED_HEADER):
        return UnsupportedFeatureError(
            f"Unsupported gzip member header: {exception_detail(exc)}; a damaged "
            "header reads the same way"
        )
    return gzip_corruption(exc)


def zlib_error(exc: Exception, label: str) -> CorruptionError | UnsupportedFeatureError:
    """The error for a ``zlib.error`` from a zlib (``label`` "zlib") or raw DEFLATE
    ("deflate") stream: :func:`gzip_corruption`, except for a zlib stream that needs a
    preset dictionary. That one is valid, and archivey has no way to be given the
    dictionary (DR-4).

    Unlike :func:`gzip_error`, a refused header is not unsupported. zlib refuses a zlib
    header whose method is not deflate ("unknown compression method"), but RFC 1950
    defines no method other than 8, so that header is damage, not a valid feature
    archivey cannot decode (DR-4).
    """
    if str(exc).startswith("Error 2 "):  # Z_NEED_DICT; no other failure has this code
        return UnsupportedFeatureError(
            "the zlib stream needs a preset dictionary, which archivey cannot supply"
        )
    return gzip_corruption(exc, label)


def truncated_message(label: str) -> str:
    """The message of the :class:`TruncatedError` a decoder gives a ``label`` stream
    that ends before its end marker."""
    return f"{label} stream is truncated"


class _Inflater(Protocol):
    """``zlib.decompressobj()``'s surface, in this process or a child."""

    def decompress(self, data: bytes, max_length: int = ..., /) -> bytes: ...

    def flush(self, length: int = ..., /) -> bytes: ...

    @property
    def unconsumed_tail(self) -> bytes: ...

    @property
    def eof(self) -> bool: ...


def _inflate(
    decomp: _Inflater,
    data: bytes,
    max_length: int,
    error: Callable[[zlib.error], Exception],
) -> bytes:
    """One inflate step: ``data`` to at most ``max_length`` output bytes, the rest kept
    in ``unconsumed_tail``. A negative ``max_length`` is no limit, and so is 0 (zlib's
    reading): ``DecompressorStream`` never asks for 0 bytes. A ``zlib.error`` leaves
    as ``error`` maps it."""
    try:
        if max_length < 0:
            return decomp.decompress(data)
        return decomp.decompress(data, max_length)
    except zlib.error as exc:
        raise error(exc) from exc


def _inflate_rest(decomp: _Inflater, error: Callable[[zlib.error], Exception]) -> bytes:
    """At the end of the input: the output of what ``decomp`` still holds.

    The caller checks ``decomp.eof`` after: when it is false, the stream is truncated.
    The end is reached with ``decompress`` (with no input when nothing is left over:
    zlib may still hold output that an earlier ``max_length`` cut short), not with
    ``flush``: PyPy's ``flush`` never sets ``eof``, so a stream that ended there would
    read as truncated. On CPython that ``decompress`` drains everything zlib holds, so
    the ``flush`` after it returns nothing; it stays for a binding whose ``decompress``
    holds output back, so a truncated stream still yields every byte decoded.
    """
    out = _inflate(decomp, decomp.unconsumed_tail, -1, error)
    if decomp.eof:
        return out
    try:
        return out + decomp.flush()
    except zlib.error as exc:
        raise error(exc) from exc


@dataclass(order=True, slots=True)
class SeekPoint:
    """A point from which decompression can resume.

    Ordered by ``decompressed_offset`` only, so ``bisect`` over a ``list[SeekPoint]``
    works without a ``key=`` argument.
    """

    decompressed_offset: int
    compressed_offset: int = field(compare=False)
    # Opaque per-codec resume token. Compared by identity, and by == where a
    # codec re-emits an equal-valued token for the same offset
    # (``_resolve_same_offset_collision``). Deliberately Any: object breaks
    # the assignment of a non-None value to ``_XzBlockBounds`` in
    # ``XzDecoder.from_point``, the block it hands to ``_XzBlockResume``; one Any
    # here vs a cast there.
    state: Any = field(default=None, compare=False)
    # The point came from the file's own index (a seek table, trailers, block sizes), or
    # from a decode that resumed at such a point and counted its offsets from it. Only
    # a decode from the origin, through points like it, proves an offset; the stream
    # drops every point that has this flag when the index and the decode disagree
    # (``DecompressorStream._drop_index``). One index source is left unmarked: xz's
    # per-stream scan during a forward read (``XzDecoder._progressive_stream_points``)
    # reads block records but emits them as decoded points. That is safe because no
    # check could find those points wrong. The offset check never fires for xz: a
    # block point's state holds its own output offset, so two xz points with the same
    # state are at the same offset. The end-total check cannot disagree either:
    # liblzma verifies each stream's index against its block headers at the stream's
    # end and raises when they differ, before a decode publishes a total. And the
    # scan runs only once the decode has crossed that stream and liblzma has checked
    # its index, so a resume at one of its points that fails before any output
    # (``DecompressorStream._drop_index_at_failed_point``) is damage the decode would
    # meet too, and raising it is right.
    from_index: bool = field(default=False, compare=False)


def _is_data_verdict(exc: Exception) -> bool:
    """Whether a decoder's exception is about the bytes it was fed.

    Not a verdict: an ``OSError`` (the caller's source), a ``MemoryError``, an error
    marked by ``child_process.mark_no_verdict`` (a decoder child ended from outside,
    most often by the out-of-memory killer, or one that could not start), a
    ``ReadError`` that is not a ``CorruptionError``, and any exception the caller's
    source or ``on_source_read`` raised (:func:`from_callers_source`,
    :func:`from_source_read`), whatever its type: a stop raised
    during the second decode of :meth:`DecompressorStream._redecode_to_error` must reach
    the caller as itself, not give way to the data error. A ``ResourceLimitError`` is
    otherwise a verdict: inside a decode it is a ``DecoderLimits`` refusal of a size a
    header declared (``check_decoder_memory``), and those bytes are what the index
    pointed at.

    Every other exception counts as a verdict, on purpose. The exception here is
    mostly the backend's own (``zstd.ZstdError``, ``zlib.error``, ``lzma.LZMAError``),
    not yet translated, and its type differs by codec and by backend; this stream
    holds no translator to ask (``StreamCodec.translate``). Reading an unknown
    exception as a verdict costs at most the index: the stream reports
    ``SEEK_INDEX_DEGRADED`` with the exception's text and decodes from the start,
    where an error that is not specific to the resume raises again.
    """
    if (
        isinstance(exc, (OSError, MemoryError))
        or is_no_verdict(exc)
        or from_callers_source(exc)
        or from_source_read(exc)
    ):
        return False
    return not isinstance(exc, ReadError) or isinstance(exc, CorruptionError)


# The arguments of the error ``bz2`` raises on damaged data: CPython's and PyPy 8's,
# then PyPy 7.3's.
_BZ2_DATA_ERRORS = (("Invalid data stream",), ("invalid data stream",))


def _may_recover(exc: Exception) -> bool:
    """Whether a decoder error is one to decode again up to (``_redecode_to_error``).

    A verdict on the data (:func:`_is_data_verdict`), and ``bz2``'s, a plain ``OSError``
    whose only argument is "Invalid data stream" (PyPy 7.3: "invalid data stream").
    Any other ``OSError`` raised inside a decode is the source's: reading the source
    again for it could fail the same way, or cost a second read of a remote file for
    nothing.
    """
    if (
        type(exc) is OSError
        and exc.errno is None
        and exc.args in _BZ2_DATA_ERRORS
        and not from_callers_source(exc)
        and not from_source_read(exc)
    ):
        return True
    return _is_data_verdict(exc)


@dataclass(frozen=True, slots=True)
class BlockState:
    """A seek point's state at a block a decompressor can start at: the
    :attr:`~archivey.formats.BlockStart.state` the block was reported with. Equal by
    that state, as two reports of the same block are, whatever their offsets counted
    from. It tells a block, whose state may be ``None``, from the start of a further
    stream, which needs no restart. Defined here, beside the seek table that compares
    two decoded block points (``_resolve_same_offset_collision``); a codec imports it
    from ``framed_decoder``. ``charge`` is the memory a plugin codec's state is charged
    against :data:`MAX_BLOCK_STATE_BYTES` (0 for core's own codecs); it is not part of
    the state, and two points compare equal whatever their charges."""

    state: Hashable
    charge: int = field(default=0, compare=False)


def _state_charge(state: object) -> int:
    """The memory a point's state is charged as a plugin block state; 0 for any other."""
    return state.charge if isinstance(state, BlockState) else 0


def _same_state(a: object, b: object) -> bool:
    """Whether two resume states are the same: by identity for shared objects, by value
    for re-emitted XZ block bounds (progressive enrichment and ``build_index`` build
    distinct instances)."""
    return a is b or a == b


def _as_index_point(point: SeekPoint) -> SeekPoint:
    """``point``, marked as an index's claim. A new object: index points are shared."""
    if point.from_index:
        return point
    return SeekPoint(
        point.decompressed_offset, point.compressed_offset, point.state, True
    )


@dataclass
class DecodeOut:
    """Bytes produced by a decoder step, plus any absolute seek points discovered.

    The rule every decoder keeps: for any output offset, every pass offers the same
    point, the latest compressed offset decoding can resume from there, whatever the
    feed sizes. The seek table keeps a later compressed offset offered at an output
    offset it has recorded (forward refinement), except between two decoded block points
    (``BlockState``), which must carry the same compressed offset and state or the
    stream raises; it reads an earlier one with resume state as damage, so a re-read
    that offers an earlier point than the first pass kept raises on an honest file.
    Decoders keep the rule two ways. lzip, xz, zstd and the framed decoders record a
    point only where a unit's output begins, never for a unit with no output, whose
    output offset is the next unit's or the end of the output. ``.Z`` records a point
    after each CLEAR and, of two at one output offset, keeps the later.
    """

    data: bytes
    points: list[SeekPoint] = field(default_factory=list)
    # Output ranges, as ``[start, end)`` offsets in the whole output, whose block or
    # frame check passed during this step: see ``checked_spans``.
    checked: list[tuple[int, int]] = field(default_factory=list)


class Decoder(Protocol):
    """Codec strategy for :class:`DecompressorStream`."""

    def recreate(self, point: SeekPoint, inner: BinaryIO) -> Decoder: ...

    def feed(self, chunk: bytes, max_length: int = -1) -> DecodeOut:
        """Decode ``chunk``, producing at most ``max_length`` output bytes when ≥ 0.

        When ``max_length`` limits output, unconsumed compressed input must be retained
        so a subsequent ``feed(b"", max_length=…)`` (while :attr:`needs_input` is false)
        can continue without the stream reading more from the source. ``max_length=-1``
        means unlimited (used by ``readall`` / flush-to-EOF).
        """
        ...

    def flush(self) -> DecodeOut:
        """Finalize at compressed EOF — the sole truncation-detection point.

        Called exactly once when the compressed source is exhausted. Implementations
        MUST arm :attr:`pending_error` with a :class:`~archivey.exceptions.TruncatedError`
        when the decode is incomplete (not :attr:`finished`, or finished alongside a
        known truncation such as unix-compress leftover bits), and MUST return any
        recoverable flush leftover rather than raising that truncation inline.
        :class:`~archivey.exceptions.CorruptionError` for trailing junk / hard
        corruption MAY still raise from ``flush``.
        """
        ...

    @property
    def finished(self) -> bool: ...

    @property
    def trailing_bytes(self) -> int | None:
        """How many of the bytes fed so far lie past the stream's end, once any do.

        ``None`` until the decoder has reached the end of its data and found a non-zero
        byte after it that starts no further stream. The count runs from that byte to
        the end of everything fed, so the stream can turn it into a source offset. A
        decoder that sets it is :attr:`finished` and ignores further input.
        """
        ...

    @property
    def input_after_end(self) -> bool:
        """True once any byte, a zero too, has been fed after the stream's end.

        Unlike :attr:`trailing_bytes` this counts zero padding, and the decoder may go
        on reading after it. A stream opened with ``refuse_input_after_end`` ends there
        and raises :class:`DataAfterEndError` once its output has been read (DR-3).
        """
        ...

    @property
    def needs_input(self) -> bool:
        """False when more output can be produced without reading new compressed bytes."""
        ...

    @property
    def drains_after_flush(self) -> bool:
        """True when ``flush`` returned output and more follows through ``feed(b"")``."""
        ...

    @property
    def holds_back_errors(self) -> bool:
        """True when a ``feed`` that meets bad data first returns every byte decoded
        before it, and raises only from a later call that returns nothing.

        A stream then gets every byte before an error from the calls themselves, so it
        does not decode again to find them (``_redecode_to_error``): a second decode
        would find nothing more.
        """
        ...

    @property
    def pending_error(self) -> BaseException | None: ...

    def clear_pending_error(self) -> None:
        """Clear :attr:`pending_error` after the stream has raised it (or on seek reset)."""
        ...

    def close(self) -> None:
        """Release decoder-owned native resources deterministically.

        A decoder whose native object lives in a child process gives the process
        back here, so it can serve the next decoder without waiting for GC. A
        decoder holding a native worker whose lifetime is unsafe under GC (PPMd)
        uses this to reach a clean state before it is dropped. Idempotent; never
        raises.
        """
        ...

    def build_index(
        self, inner: BinaryIO, last_known: SeekPoint
    ) -> tuple[list[SeekPoint], int | None]: ...

    @property
    def index_reads_whole_source(self) -> bool:
        """True when :meth:`build_index` reads the payload front to back.

        False when the scan reads only index/trailer structures, as the xz, lzip and
        zstd scans do, even when a file of many small streams makes those structures
        large. True for the BGZF walk, which reads every byte of the compressed source.
        A size query (:meth:`DecompressorStream.try_get_size`) must be cheap, so it does
        not build an index that reads the payload: the size stays unknown until a seek
        builds the index or a read reaches the end. A seek still builds it.
        """
        ...


class FrameChecks:
    """Whether the frames a decoder has started each carry a check it verifies.

    For a codec whose check is optional per frame or stream (xz, zstd, LZ4). The
    decoder notes each frame once its header says; the stream keeps what earlier
    decoders saw across a seek (``DecompressorStream._frame_checks``). One frame
    without a check is enough to keep the whole file below ``CHECKSUM``.
    """

    __slots__ = ("checked", "unchecked")

    def __init__(self) -> None:
        self.checked = False
        self.unchecked = False

    def note(self, checked: bool) -> None:
        if checked:
            self.checked = True
        else:
            self.unchecked = True

    def merge(self, other: FrameChecks | None) -> None:
        if other is not None:
            self.checked = self.checked or other.checked
            self.unchecked = self.unchecked or other.unchecked

    def all_checked(self, other: FrameChecks | None = None) -> bool:
        """At least one frame seen, here or in ``other``, and none without a check."""
        checked = self.checked or (other is not None and other.checked)
        unchecked = self.unchecked or (other is not None and other.unchecked)
        return checked and not unchecked


class BaseDecoder:
    """Default decoder behavior: empty points, no pending error, no-op index build.

    Subclasses that override :meth:`flush` own truncation detection: at compressed
    EOF, arm :attr:`pending_error` when the stream is incomplete and return any
    leftover bytes — do not raise :class:`~archivey.exceptions.TruncatedError` from
    ``flush`` itself (the stream raises it on the next empty ``read``, or from
    ``readall``).
    """

    _pending_error: BaseException | None = None
    _trailing_bytes: int | None = None
    _input_after_end = False
    # Set by a decoder of a codec whose check is optional per frame (xz, zstd, LZ4).
    frame_checks: FrameChecks | None = None
    # See Decoder.index_reads_whole_source. The xz, lzip and zstd scans read only
    # index/trailer structures, not the payload.
    index_reads_whole_source = False

    @property
    def pending_error(self) -> BaseException | None:
        return self._pending_error

    @property
    def holds_back_errors(self) -> bool:
        """See :attr:`Decoder.holds_back_errors`: False here. Subclasses that hold
        back their errors (such as ``.Z``) override it, and ``FramedDecoder`` takes it
        from its codec (``StreamCodec.holds_back_errors``: bzip2, bzip3, lzop, the
        legacy ZIP methods).
        """
        return False

    @property
    def trailing_bytes(self) -> int | None:
        return self._trailing_bytes

    @property
    def input_after_end(self) -> bool:
        return self._input_after_end

    def _past_end(self, data: bytes) -> bool:
        """Account for ``data``, fed after the stream's last byte; True once it is junk.

        Zeros are padding and pass, as they do after a TAR trailer: block devices, tape
        and ``dd`` pad files with them. The first non-zero byte sets
        :attr:`trailing_bytes`; the caller then stops decoding. Any byte, a zero too,
        sets :attr:`input_after_end`.
        """
        if data:
            self._input_after_end = True
        if self._trailing_bytes is None:
            rest = data.lstrip(b"\x00")
            if rest:
                self._trailing_bytes = len(rest)
        return self._trailing_bytes is not None

    def clear_pending_error(self) -> None:
        self._pending_error = None

    @property
    def needs_input(self) -> bool:
        return True

    @property
    def drains_after_flush(self) -> bool:
        """True when ``flush`` returned output and more follows through ``feed(b"")``.

        Only PPMd, which takes a truncated member's input whole at compressed EOF,
        sets it; every other decoder hands back all its remaining output from
        ``flush``.
        """
        return False

    def close(self) -> None:
        """Give back the decoder processes this decoder holds (see
        :meth:`Decoder.close`); overridden by PPMd. A subclass that knows it holds no
        child and no other native object to end may skip this walk, as an in-process
        ``ZlibDecoder`` does; one that adds a duty here must check those overrides."""
        release_decoder_children(self)

    def spoil_child(self) -> None:
        """The member failed a check above the decoder (a digest mismatch): a decoder
        whose child process must then not serve another member ends it at close. A
        no-op here; overridden by PPMd."""

    def keep_output_before_errors(self) -> None:
        """The source cannot be read again (a pipe): a decoder that can snapshot its
        state cheaply hands back every byte it decodes before an error, and raises the
        error from its next call. A no-op here; the deflate decoders override it."""

    def stop_at_units(self) -> None:
        """This decoder decodes again up to an error
        (:meth:`DecompressorStream._redecode_to_error`), and has been fed nothing yet:
        a decoder whose library reads past the end of a checked unit in the call that
        writes the unit's last byte, and loses the byte when what follows is damaged,
        gives it the input a unit at a time. A no-op here; xz, zstd and LZ4 override it."""

    def build_index(
        self, inner: BinaryIO, last_known: SeekPoint
    ) -> tuple[list[SeekPoint], int | None]:
        del inner, last_known
        return [], None


# How the decoder is fed. Each feed is the compressed input up to the next multiple of
# ``FEED_SLICE`` counted from where the decoder started, and each bounded call asks
# for what the read asks, at most ``_FEED_OUTPUT`` bytes on a pipe and
# ``_SEEKABLE_FEED_OUTPUT`` on a source that can seek. CPython's zlib, bz2, lzma and
# zstd wrappers drop a call's output when the call raises, so a call loses at most what
# it asked for: a TAR parser reading a header, then a member's data to its end, gets
# every member before the damaged one whole. On a source that can seek, a call that
# raises is decoded again to the failing byte (``_redecode_to_error``), so every read
# size gets every byte before the error, and a call there can be as large as 1 MiB:
# fewer calls keep a clean ``read(1 MiB)`` within a few percent of one call per read,
# where 64 KiB calls cost about 10% more (gzip, measured). On a pipe a read can get up
# to ``_FEED_OUTPUT`` fewer bytes before an error (``dev-docs/topics/member-streams.md``
# §2).
#
# 64 KiB of input is also the measured plateau for per-call overhead on ZIP members
# (``review/archive/2026-07-28-performance/residual-gap.md``).
FEED_SLICE = 65536
_FEED_OUTPUT = 65536
_SEEKABLE_FEED_OUTPUT = 1 << 20
# Set while a probe opens its codec stream (:func:`probe_streams`).
_PROBE_STREAM: ContextVar[bool] = ContextVar("archivey_probe_stream", default=False)


@contextmanager
def probe_streams() -> Generator[None]:
    """Streams built inside this block raise a decoder error from the read that met it.

    For probes: a detection probe or the open-time probe judges the source by whether
    its read raises, so its stream neither hands back the bytes before an error first
    (``_returns_before_spent``) nor decodes again to the failing byte
    (``_redecode_to_error``). No caller is handed these streams.
    """
    token = _PROBE_STREAM.set(True)
    try:
        yield
    finally:
        _PROBE_STREAM.reset(token)


# Set to ``StreamConfig.redecode_before_damage`` while a codec stream opens
# (:func:`redecoding_before_damage`).
_REDECODE_BEFORE_DAMAGE: ContextVar[bool] = ContextVar(
    "archivey_redecode_before_damage", default=True
)


@contextmanager
def redecoding_before_damage(recover: bool) -> Generator[None]:
    """Streams built inside this block decode again to hand back the bytes before an
    error only when ``recover`` is true (``StreamConfig.redecode_before_damage``: the
    caller's ``ArchiveyConfig.recover_partial_data`` is not ``OFF``).

    Without it, a stream does no extra work for those bytes: on a source that can seek
    it does not decode again to the failing byte (``_redecode_to_error``), and on a pipe
    a deflate decoder does not copy its state before each call
    (``keep_output_before_errors``). The read that meets the error raises, and the
    bytes its decoder call would have returned are lost. Bytes a decoder hands back
    before an error at no extra cost (the in-house decoders, bzip3) still come back.
    """
    token = _REDECODE_BEFORE_DAMAGE.set(recover)
    try:
        yield
    finally:
        _REDECODE_BEFORE_DAMAGE.reset(token)


def redecodes_before_damage() -> bool:
    """Whether a stream built here would recover the bytes before an error: what a
    stream built later, outside the :func:`redecoding_before_damage` block, re-enters it
    with (the accelerator's standard-library fallback)."""
    return _REDECODE_BEFORE_DAMAGE.get()


# The step of large bounded reads over a decompressed stream; this module does not
# use it. ``verify._SIZED_DRAIN_CHUNK`` and ``tar.parser.DATA_READ_STEP`` follow it,
# and the latter is TAR's stated allocation bound (``tar.md``, ``threat-model.md``
# O15 say 1 MiB): change those docs with it.
_LARGE_READ_STEP = 1 << 20
# Output budget when skipping forward during seek (unbounded skip would reintroduce
# the per-read amplification bomb on highly compressible spans).
_SEEK_OUTPUT_CHUNK = 65536
# From this size up, ``_read`` gathers a read behind buffered bytes in a list and copies
# out of ``_buffer`` through a ``memoryview``: one copy instead of two, which pays on a
# large read. Below it, the plain ``bytearray`` extend and slice cost less per call than
# the list, the join and the view, so small reads keep them.
_GATHER_FROM = 1 << 16
# Calls in a row with no output after which a re-decode gives up
# (``DecompressorStream._redecode_to_error``): far more than the empty calls a decoder
# makes between outputs (a header, a block's input), and still a bounded loop over a
# hostile stream. Giving up only hands back no bytes; the error still raises.
_REDECODE_IDLE_LIMIT = 4096
# How a re-decode searches for the failing byte (``_redecode_probe``). A probe that
# gives its bytes costs one call; one that raises costs a restart, a second decode from
# the seek point to where the search stands, unless it asked for one byte, which names
# the failing byte. So the probes follow the cost of a restart, counted in calls: about
# ``_REDECODE_RESTART_CALLS`` plus one call per ``_REDECODE_BYTES_PER_CALL`` bytes it
# decodes again. One byte per call while the search has covered less than that (the
# error is usually near the start of the failing call's output: a call is fed at most
# 64 KiB of compressed input) and over any bracket that small; otherwise probes of
# about the square root of twice the bracket, so a probe that raises leaves a bracket
# small enough to finish one byte per call. Measured on gzip, xz and PPMd with the
# damage 3 MB to 100 MB deep (``dev-docs/investigations/redecode-probe-strategies.md``):
# about half the extra time of the fixed 2 KiB stretch and 1/64 splits before it.
_REDECODE_RESTART_CALLS = 128
_REDECODE_BYTES_PER_CALL = 1024


def _redecode_probe(done: int, hi: int, met: bool, behind: int) -> int:
    """How many bytes the next probe of a re-decode asks for, from 1 to ``hi - done``.

    ``done`` bytes past the start of the failing call decoded; the error is at most
    ``hi`` bytes past it, and ``met`` says whether a probe has raised yet (before that,
    ``hi`` is only where the search gives up). ``behind`` is how far the seek point a
    restart decodes from lies before the start of the failing call.
    """
    left = hi - done
    if done == 0 or left <= 1:
        # A decoder that fails a whole block fails at the first byte: one call finds it.
        return 1
    restart = _REDECODE_RESTART_CALLS + (behind + done) // _REDECODE_BYTES_PER_CALL
    # The tail also takes the first square-root probe's size, so a probe that raises
    # always leaves a bracket the tail finishes one byte per call.
    if (not met and done < restart) or left <= restart + math.isqrt(2 * restart):
        return 1
    # ``left`` is at least 144 here, so this is at least 16 and less than ``left``.
    return math.isqrt(2 * left)


MakeDecoder = Callable[[SeekPoint, BinaryIO], Decoder]
# The last seek point of a source at or before a decoded offset, found without decoding
# (``DecompressorStream``'s ``find_point``).
FindPoint = Callable[[BinaryIO, int], SeekPoint | None]


# What ``_deferring_raises`` enters without a collector: nothing is ever held.
_NO_DEFERRAL: AbstractContextManager[Callable[[], BaseException | None]] = nullcontext(
    nothing_held
)


# Upper bound on a stream's seek table, in entries. A seek table is an optimisation, so
# passing the cap thins the table instead of failing: points are kept at least a spacing
# apart (in decompressed bytes) chosen so the table falls to half the cap, and later
# points keep that spacing. A seek then decodes at most about one spacing plus one unit
# further than it would with every point. Nothing becomes unreadable (unless a policy
# escalates the SEEK_INDEX_DEGRADED it reports), which is why this is a structural
# constant and not a ListingLimits field. Without it the table grows with the unit count
# the file declares: an lzip member can be 26 bytes, so a table cost ~9x the file's size.
# Real files stay far below it: xz -T0 writes 24 MiB blocks and ncompress checks for a
# CLEAR every 10 kB of input, so reaching it takes a multi-GiB file even at the densest.
MAX_SEEK_POINTS = 1 << 18

# Upper bound on the memory a stream's seek table holds in decoder snapshots, points
# whose state is a whole decoder (:class:`SnapshotState`, zlib's ``decompressobj.copy()``
# at about 40 KiB each). Only those points count. Passing it thins the snapshots alone,
# doubling their spacing until they hold half of it, and later snapshots keep that
# spacing. Silent, unlike the entry cap: the snapshots are this library's own
# accelerator, not an index the file carries, so a sparser set loses nothing the file
# offered. 32 MiB holds about 800 snapshots, one per MiB of output up to about 800 MiB.
MAX_SNAPSHOT_BYTES = 32 << 20

# The most memory the seek table holds in plugin codecs' block states
# (:attr:`BlockState.charge`). Each state is small (``framed_decoder``'s
# ``MAX_PLUGIN_BLOCK_STATE_BYTES``), but one per block across ``MAX_SEEK_POINTS`` points
# could still double what the table holds. Passing it thins those blocks alone, doubling
# their spacing until their states hold half of it, and later blocks keep that spacing.
# 16 MiB holds 65,536 of the largest states, or about 500,000 small ints.
MAX_BLOCK_STATE_BYTES = 16 << 20

# The most offsets a stream holds that its reader will seek to and no decode has
# reached (:meth:`DecompressorStream.expect_seek_to`). A TAR walk reports one member
# ahead, so it holds one or two; past this number a new one is dropped.
MAX_EXPECTED_SEEKS = 1024


class PlacesPoints(Protocol):
    """A decoder that can take a seek point between any two feeds, where the stream's
    reader will seek (:meth:`DecompressorStream.expect_seek_to`): zlib's two, through
    ``deflate_decoder._PlacedSnapshots``. A decoder that restarts only at its own
    blocks does not have these."""

    @property
    def places_points(self) -> bool:
        """Whether it takes such points now: some keep none (no seek demand)."""
        ...

    def expect_point(self, offset: int) -> None:
        """The feed that starts at output ``offset`` starts where the reader will
        seek: a point is wanted there, and at no later feed."""
        ...

    def expect_point_at(self, offset: int | None) -> None:
        """The next output offset a point is wanted at, or ``None`` for no more."""
        ...


def _placing(decoder: object) -> PlacesPoints | None:
    """``decoder`` when it places points now, else ``None``."""
    if getattr(decoder, "places_points", False) is True:
        return cast("PlacesPoints", decoder)
    return None


class SnapshotState(Protocol):
    """A :class:`SeekPoint` state that is a copy of a decoder's whole state.

    A decoder records these anywhere in its output, not only where a unit begins, so
    two passes can offer them at different offsets (the :class:`DecodeOut` rule does
    not hold for them). The stream keeps them apart instead: one closer than
    ``min_gap`` to a point it holds is dropped, and one at an output offset the table
    already has a point for yields to that point. ``held_bytes`` is what the snapshot
    holds in memory, counted against :data:`MAX_SNAPSHOT_BYTES`.
    """

    @property
    def held_bytes(self) -> int: ...

    @property
    def min_gap(self) -> int: ...


def _held_bytes(state: object) -> int:
    """The memory a point's state holds as a snapshot; 0 for any other state."""
    return getattr(state, "held_bytes", 0)


# ``SeekIndexContext.error_type`` (scan ``decode_check``) when the decode put a unit at
# another output offset than the index did, and the stream dropped the index.
SEEK_INDEX_CONTRADICTED = "SeekIndexContradicted"

# What each codec's seek index is read from, for the error or report that names it.
_INDEX_SOURCES = {
    "xz": "xz block index",
    "lzip": "lzip member trailers",
    "zstd": "zstd seek table",
    "gzip": "BGZF or mgzip block sizes",
    "bzip3": "bzip3 block headers",
}


def emit_index_thinned(
    collector: DiagnosticCollector | None,
    codec_name: str,
    scan: str,
    *,
    units: str = "entries",
    over_state_bytes: bool = False,
) -> None:
    """Report that an index scan kept a spaced subset of its ``units``: past the
    count cap, or (``over_state_bytes``) past :data:`MAX_BLOCK_STATE_BYTES` of plugin
    block states."""
    over = (
        f"passed {MAX_BLOCK_STATE_BYTES} bytes of block states"
        if over_state_bytes
        else f"has more than {MAX_SEEK_POINTS} {units}"
    )
    resolve_collector(collector).emit(
        code=DiagnosticCode.SEEK_TABLE_THINNED,
        message=(
            f"{codec_name} index {over}; kept a spaced subset, so seeks may decode "
            "further"
        ),
        context=SeekTableThinnedContext(codec=codec_name, scan=scan),
        logger=logger,
    )


@dataclass(frozen=True)
class IndexReport:
    """One diagnostic an index scan emitted, kept to be emitted again later.

    ``message`` is kept raw: the emit that replays it escapes it. Storing a
    :class:`Diagnostic` instead would escape it twice, because a ``Diagnostic``
    escapes its message when it is constructed.
    """

    code: DiagnosticCode
    message: str
    context: DiagnosticContext


@dataclass(frozen=True)
class PrebuiltIndex:
    """The result of a whole-source index scan, for another stream over the same bytes.

    The single-file reader scans the xz index at open to learn ``member.size``. Each
    member stream it opens takes this result as ``initial_index`` and uses it in place
    of its own scan. ``points`` and ``size`` are what :meth:`Decoder.build_index`
    returned. ``reports`` are the diagnostics the scan emitted (a thinned or unreadable
    index). The stream emits them into its own collector when it would have run the
    scan, so the caller sees each report once per stream, under its own policy, as if
    the stream had run the scan itself.

    Every stream that takes this index shares the same ``points`` objects, possibly
    on different threads. Nothing may mutate a point or its ``state`` in place.
    """

    points: tuple[SeekPoint, ...]
    size: int | None
    reports: tuple[IndexReport, ...] = ()


_T = TypeVar("_T")


def thinning_spacing(span: int) -> int:
    """The spacing that keeps points spread over ``span`` bytes to half the cap."""
    return max(1, -(-2 * span // MAX_SEEK_POINTS))


def spaced_subset(
    items: Sequence[_T], key: Callable[[_T], int], spacing: int
) -> list[_T]:
    """Keep the first item, then each item at least ``spacing`` past the last one kept.

    ``items`` must be in non-decreasing ``key`` order. Over a key span ``S`` at most
    ``S // spacing + 1`` items survive, whatever their count.
    """
    kept: list[_T] = []
    last = 0
    for item in items:
        k = key(item)
        if not kept or k - last >= spacing:
            kept.append(item)
            last = k
    return kept


class SpacedCollector(Generic[_T]):
    """Collect items with non-decreasing keys, thinning to stay within the cap.

    For the backward index scans, which cannot know their entry count up front: an
    lzip trailer names only the member before it, and xz streams are found one at a
    time. Keys are decompressed distances, so thinning keeps seek cost bounded.
    Memory stays at most :data:`MAX_SEEK_POINTS` items. The first item is always kept.
    With ``charge``, the items' charges also stay within ``charge_cap``, as the seek
    table keeps plugin block states within :data:`MAX_BLOCK_STATE_BYTES`.
    """

    def __init__(
        self,
        key: Callable[[_T], int],
        charge: Callable[[_T], int] | None = None,
        charge_cap: int = 0,
    ) -> None:
        self._key = key
        self._limit = MAX_SEEK_POINTS
        self._charge = charge
        self._charge_cap = charge_cap
        self._charged = 0
        self.items: list[_T] = []
        self.spacing = 0
        self.thinned = False
        # Whether the charge cap (not only the count cap) made it thin.
        self.charge_thinned = False

    def add(self, item: _T) -> None:
        k = self._key(item)
        if self.items and k - self._key(self.items[-1]) < self.spacing:
            return
        self.items.append(item)
        if self._charge is not None:
            self._charged += self._charge(item)
        if len(self.items) > self._limit:
            self._thin(
                max(self.spacing * 2, thinning_spacing(k - self._key(self.items[0])))
            )
        if self._charge is not None and self._charged > self._charge_cap:
            # Down to half the cap, as the table's _thin_charged does.
            self.charge_thinned = True
            while self._charged > self._charge_cap // 2 and len(self.items) > 1:
                self._thin(max(self.spacing * 2, 1))

    def _thin(self, spacing: int) -> None:
        self.thinned = True
        self.spacing = spacing
        self.items = spaced_subset(self.items, self._key, self.spacing)
        if self._charge is not None:
            self._charged = sum(map(self._charge, self.items))


class _IndexBlock(Protocol):
    """Fields ``build_index_backwards`` reads on a scanned block.

    Codec-specific extras (XZ ``uncompressed_size``, lzip CRC) stay on the
    concrete block type; ``include_block`` / ``to_point`` see that type via
    ``_B``, not this protocol.
    """

    @property
    def decompressed_start(self) -> int: ...

    @property
    def decompressed_end(self) -> int: ...


_B = TypeVar("_B", bound=_IndexBlock)


class _ScanFn(Protocol[_B]):
    """The backward index/trailer scan ``build_index_backwards`` calls.

    Parameter names in a callback protocol bind every implementation, so the
    first two are positional-only: a scanner may call them whatever it likes.
    This module only ever passes them positionally. A scanner that had to thin its
    entries to stay within :data:`MAX_SEEK_POINTS` calls ``on_thinned``.
    """

    def __call__(
        self,
        stream: BinaryIO,
        file_size: int,
        /,
        *,
        stop_at: int,
        start_decompressed_offset: int,
        on_thinned: Callable[[], None] | None = None,
    ) -> list[_B]: ...


def build_index_backwards(
    inner: BinaryIO,
    last_known: SeekPoint,
    scan_fn: _ScanFn[_B],
    to_point: Callable[[_B], SeekPoint],
    warning_msg: str,
    *,
    codec_name: str = "",
    collector: DiagnosticCollector | None = None,
    scan: str = "backwards_index",
    include_block: Callable[[_B], bool] | None = None,
    empty_is_whole: bool = False,
) -> tuple[list[SeekPoint], int | None]:
    """Backward scan → seek points + total decompressed size.

    ``scan_fn`` reads only index/trailer structures (no decompression). On a
    ``CorruptionError`` (e.g. valid-but-unparseable trailing data) it emits
    ``SEEK_INDEX_DEGRADED`` and returns an empty index so the stream falls back to
    sequential decoding.

    ``include_block``, when set, filters scanned bounds before they become seek
    points (e.g. XZ zero-``uncompressed_size`` blocks that share a decompressed
    offset with the next real block and are never useful resume targets). The
    total size still comes from the last bound's ``decompressed_end``, so a scanner
    that thins its entries always keeps the last one.

    ``empty_is_whole``: a scan that finds nothing and does not raise has read an index
    that lists no data, so the file ends where it started. Otherwise it means that there
    is no index, and the total is unknown.
    """
    file_size = inner.seek(0, io.SEEK_END)
    thinned = False

    def on_thinned() -> None:
        nonlocal thinned
        thinned = True

    try:
        bounds = scan_fn(
            inner,
            file_size,
            stop_at=last_known.compressed_offset,
            start_decompressed_offset=last_known.decompressed_offset,
            on_thinned=on_thinned,
        )
    except CorruptionError as e:
        message = warning_msg % (e,)
        resolve_collector(collector).emit(
            code=DiagnosticCode.SEEK_INDEX_DEGRADED,
            message=message,
            context=SeekIndexContext(
                codec=codec_name,
                scan=scan,
                error_type=type(e).__name__,
            ),
            logger=logger,
        )
        return [], None
    if thinned:
        emit_index_thinned(collector, codec_name, scan)
    points = [
        to_point(b)
        for b in bounds
        if b.decompressed_start > last_known.decompressed_offset
        and (include_block is None or include_block(b))
    ]
    total: int | None = None
    if bounds:
        total = bounds[-1].decompressed_end
    elif empty_is_whole:
        total = last_known.decompressed_offset
    return points, total


class DecompressorStream(ReadOnlyIOStream):
    """Seekable ``BinaryIO`` over compressed bytes, driven by a :class:`Decoder`.

    Owns: output buffer, logical position, seek-point table, and the seek algorithm
    (bisect to a point → recreate decoder → skip forward). Does **not** know codec
    formats — ``make_decoder`` supplies that.

    How the methods connect:

    - **Read.** :meth:`read` and :meth:`read_ahead` go through ``_read``;
      :meth:`readall` has its own loop. Each step is one decoder call,
      ``_read_decompressed_chunk``: feed the next slice of the source (or ``flush`` at
      its end). ``_decoding`` wraps the call and keeps an error it raises in
      ``_spent``. ``_ingest_decode`` adds the seek points the call found to the table
      (:meth:`add_seek_points`).
    - **Seek.** :meth:`seek` records the target when reaching it would decode
      (``SEEK_END`` may decode to find the size, in the seek itself). The next read
      first runs ``_settle``, which decodes there: ``_seek_to`` picks the nearest seek point
      (``_find_best_seek_point``), restarts the decoder there when that is closer than
      where it stands (``_reset_to_seek_point``), and decodes forward (``_skip_to``).
    - **Index.** A seek forward past every known point first asks the decoder for
      the file's own index (``_ensure_index_built``). Points from it are marked
      ``from_index`` and checked against what decoding finds. When the two disagree,
      ``_drop_index`` drops every index point and the stream goes on with decoded
      points only.
    - **End.** Bytes past the codec's end, or a truncation, end a bounded read's
      stream once the output before them has been read (``_end_at_trailing_data``,
      ``_raise_deferred``); :meth:`readall` raises at once and drops what it
      decoded.

    - **After a call that raised.** The next read gives the bytes at :meth:`tell`, or
      raises. A decoder's own error is kept (``_spent``). A failed feed read or index
      scan only moved the source, which goes back before the next feed
      (``_source_due``). After an interrupt, or a restart or an output lost on the way,
      nothing says where the decoder stands, and it is never called again
      (``_restart_due``, :meth:`_after_failure`): the next read replaces it from a seek
      point, and a source that cannot seek refuses every later read.

    ``seekable=False`` skips index/seek-point work (forward-only cheap path).
    ``file_index=False`` keeps the seek points a decode finds but never reads the file's
    own index (restart points without declared seek demand).
    ``find_point(source, target)`` finds the last seek point at or before a decoded
    offset without decoding, for data whose own framing shows them and has no index (raw
    LZMA2's chunk headers). It is asked before a seek the decoder does not already
    reach, may move the source, and may return a point the table holds already. Its
    points are as good as decoded ones: where the framing lies, a decode through it
    raises. ``readable``/``writable``/``write``/``readinto`` come from
    :class:`ReadOnlyIOStream`.

    A stream ``path`` is borrowed by default (``owns_inner=False``): the archive
    handle / ``SharedView`` stays with the caller. Pipeline stages that wrap a
    *private* inner (a later 7z ``_FilterStage`` over the previous coder's
    output, including the LZMA1 cap ``SlicingStream(owns_inner=True)``) pass
    ``owns_inner=True`` so that inner is closed with this stream. A first-stage
    BCJ (Copy+BCJ, BCJ-alone) leaves the default: the pack view is borrowed.
    ``ensure_bufferedio`` is non-closing, so ``_inner.close()`` would not reach
    that source — ``_owned_inner`` holds the object this stream is responsible
    for closing (the path we opened, or the stream we were handed with
    ``owns_inner=True``).

    A report the collector's policy escalates (``SEEK_INDEX_DEGRADED`` under
    ``STRICT``) is raised when the operation that met it has left the stream
    consistent, never from inside a decode or an index scan. ``read`` raises before it
    consumes: the bytes it decoded stay buffered and the position is unchanged, so the
    next read returns them. ``seek`` and a size query raise after they finish, with the
    position where they left it. Either way the handle stays usable.

    ``source_origin`` is where the source starts in the file
    (:attr:`~archivey.internal.config.StreamConfig.source_origin`): every compressed
    offset this stream names in a message adds it. The codec's decoder adds it to its
    own messages.

    ``refuse_input_after_end`` marks a source that is exactly one container coder's
    compressed data (a ZIP member's, a 7z coder's declared input). Any byte the decoder is fed
    after the end of its data, a zero byte too, is then :class:`DataAfterEndError`,
    raised after the output before that end has been delivered, as for a truncation.
    ``report_trailing_data`` does not apply to such a stream.
    """

    # What a call that raised left to do. Class defaults: only a seek, an index scan or
    # a failure sets one on the instance, so opening a stream costs nothing for them.
    #
    # The decoder and the source may stand anywhere: only a restart from a seek
    # point, at the next read, gets the stream going again (_after_failure).
    _restart_due = False
    # Where the source must be for the next feed, once a call that raised may have
    # left it elsewhere (_read_feed_slice, _scan_index).
    _source_due: int | None = None
    # The feed read raised, on its way to _after_failure: the decoder was not in it.
    _feed_failed = False
    # Output offsets the reader will seek to and no decode has reached, sorted
    # (:meth:`expect_seek_to`). ``None`` until the first one.
    _expected: list[int] | None = None

    def __init__(
        self,
        path: str | os.PathLike[str] | BinaryIO,
        *,
        make_decoder: MakeDecoder,
        collector: DiagnosticCollector | None = None,
        codec_name: str = "",
        seekable: bool = True,
        owns_inner: bool = False,
        report_trailing_data: bool = False,
        refuse_input_after_end: bool = False,
        initial_index: PrebuiltIndex | None = None,
        file_index: bool = True,
        source_origin: int = 0,
        find_point: FindPoint | None = None,
        block_finder: BlockFinder | None = None,
    ) -> None:
        super().__init__()
        # What this stream read of its source and has not fed yet, while its blocks are
        # decoded on threads (``streams.block_ahead``).
        self._ahead = None if block_finder is None else InputAhead(block_finder)
        # The output offset the decoder has to pass before that starts.
        self._ahead_from = START_AFTER
        self._find_point = find_point
        self._owned_inner: BinaryIO | None = None
        # Where the source starts in the file (StreamConfig.source_origin): added to
        # each compressed offset a message names.
        self._source_origin = source_origin
        # Whether the file's own index may be read (``_ensure_index_built``): on
        # declared seek demand only. Restart points alone
        # (``StreamConfig.restart_points``) keep only the points a decode finds, so a
        # crafted index cannot change what a default read returns (threat-model O17).
        self._file_index = seekable and file_index
        # A probe's stream raises where it meets an error (probe_streams).
        self._probe = _PROBE_STREAM.get()
        self._recover = _REDECODE_BEFORE_DAMAGE.get()
        # Used once, in place of the decoder's index scan (see _ensure_index_built).
        self._initial_index = initial_index
        self._refuse_input_after_end = refuse_input_after_end
        # The DataAfterEndError of a ``refuse_input_after_end`` stream, raised once the
        # output before the end has been read (see _end_error), until a seek restarts.
        self._surplus: DataAfterEndError | None = None
        self._diagnostics_collector = collector
        self._codec_name = codec_name
        self._report_trailing_data = report_trailing_data
        # Where the trailing data starts, once reported. Recorded once per stream: a
        # seek back reads to the same end.
        self._trailing_at: int | None = None
        # A seek after the report: the next read to the end is judged by the policy
        # again.
        self._trailing_due = False
        # How many layers above drop what reads return now (``drop_reads``).
        self._dropping = 0
        # Compressed bytes read from the start of the source, for the offset of
        # trailing data on a source that cannot tell() (a seek resets it).
        self._compressed_read = 0
        # Where the current decoder started, in compressed bytes: feeds end at
        # multiples of ``FEED_SLICE`` counted from here.
        self._feed_origin = 0
        # Declared seek demand: without it, skip seek-point tables / index scans, but
        # still allow O(n) seeks from the origin (compressed TAR needs that for random
        # access even when MemberStreams.SEEKABLE was not declared).
        self._index_enabled = seekable
        self._seek_points: list[SeekPoint] = [SeekPoint(0, 0)]
        self._index_built = False
        self._index_build_attempted = False
        # Minimum decompressed distance between points once the table has been thinned
        # (0 until then); see _thin_seek_table.
        self._min_spacing = 0
        self._table_thinned = False
        # Memory the table holds in decoder snapshots (SnapshotState), and the spacing
        # kept between snapshots once they passed MAX_SNAPSHOT_BYTES (_thin_snapshots).
        self._snapshot_bytes = 0
        self._snapshot_spacing = 0
        # The same for plugin block states (MAX_BLOCK_STATE_BYTES, _thin_block_states).
        self._block_state_bytes = 0
        self._block_state_spacing = 0
        # The table's points by compressed offset, kept while the table holds index
        # points, to find where the index and the decode disagree (_contradicts). It
        # holds only points the table holds (_note_kept), so it is bounded like the
        # table.
        self._claims: dict[int, SeekPoint] | None = None
        # The index was dropped (_drop_index): later index points are refused.
        self._index_dropped = False
        # The decoder resumed at an index point, so the offsets it counts are the
        # index's (see SeekPoint.from_index), and so is a size it reaches the end with.
        self._decode_from_index = False
        self._size_from_index = False
        # The index point the decoder resumed at, while it has given no output from it:
        # a decode that fails there drops the index (_drop_index_at_failed_point).
        self._fresh_index_point: SeekPoint | None = None
        # The index was dropped while the decoder counted from it: the operation
        # restarts it from a decoded point before it returns (_restart_at_position).
        self._restart_pending = False
        # The output offset of the decoder's next byte, whoever reads it: the size a
        # decode reaches the end with (_publish_size).
        self._decoder_pos = 0
        # The output that passed a block or frame check, for a decoder that hands out
        # only checked bytes (``checks_every_byte``): see ``checked_spans``.
        self.checked_spans = CheckedSpans()
        self._make_decoder = make_decoder
        # The frame checks seen by decoders this stream has since replaced (a seek).
        self._frame_checks = FrameChecks()
        try:
            if isinstance(path, (str, os.PathLike)):
                # The handle outlives this statement; its owner closes it.
                self._inner: BinaryIO = open(os.fspath(path), "rb")  # noqa: SIM115
                self._owned_inner = self._inner
            else:
                # typeshed keeps BufferedIOBase and BinaryIO apart; at runtime it is one.
                self._inner = cast("BinaryIO", ensure_bufferedio(path))
                if owns_inner:
                    self._owned_inner = path
            self._decoder: Decoder = make_decoder(self._seek_points[0], self._inner)
            seekable = self._inner.seekable()
            # The most output one bounded decoder call asks for (see _FEED_OUTPUT).
            self._call_output = _SEEKABLE_FEED_OUTPUT if seekable else _FEED_OUTPUT
            if not seekable and not self._probe and self._recover:
                # A pipe cannot be decoded again (_redecode_to_error): a decoder that
                # can snapshot its state keeps the bytes before an error itself.
                keep = getattr(self._decoder, "keep_output_before_errors", None)
                if keep is not None:
                    keep()
        except BaseException:
            # ``close()`` needs a decoder, and ``IOBase.__del__`` calls it on any
            # instance not marked closed, including one whose ``__init__`` raised.
            # Release what this stream already owns and mark it closed here, so the
            # finalizer has nothing left to do. A decoder constructor that raises
            # (``PpmdDecoder`` refuses PPMd7 without a pack or unpack size) or a path
            # that cannot be opened otherwise dies again there as ``AttributeError``.
            owned = self._owned_inner
            self._owned_inner = None
            # Each release is tried on its own: a decoder whose close fails still
            # leaves the source to close.
            try:
                # A decoder already made gives back what it holds (a child process).
                decoder = self.__dict__.get("_decoder")
                if decoder is not None:
                    decoder.close()
            except Exception:  # noqa: BLE001, S110 - the refusal below is the error to report
                pass
            try:
                if owned is not None:
                    owned.close()
            except Exception:  # noqa: BLE001, S110 - the refusal below is the error to report
                pass
            finally:
                super().close()
            raise
        self._buffer = bytearray()
        self._eof = False
        self._pos = 0
        # A seek's target that no decode has reached yet (see :meth:`seek`). While it
        # is set, ``tell()`` returns it and ``_pos`` is where the decoder stands.
        self._seek_target: int | None = None
        self._size: int | None = None
        # The deferred error this stream raised at its end (see _raise_deferred), or the
        # error the decoder raised (see _decoding), until a seek restarts the decoder.
        # Kept without its frames (``kept_errors``).
        self._spent: KeptError | None = None
        # What the last decoder that raised knew of the unit that failed (its
        # ``damaged_unit_bit`` and ``damaged_unit_offset``), taken before
        # :meth:`_redecode_to_error` or :meth:`release_failed_decoder` replaces it.
        self._failed_unit: tuple[int | None, int | None] | None = None
        # Whether to keep it at all (:meth:`keep_failed_units`): finding it can cost
        # a decode (an xz block decoded alone), which only salvage needs.
        self._keeps_failed_units = False

    @override
    def seekable(self) -> bool:
        return self._inner.seekable()

    def expect_seek_to(self, offset: int) -> None:
        """The reader of this stream will seek to ``offset`` (a TAR member's start):
        make the restart there cheap, where the decoder can.

        A decoder that can save its state between any two feeds (``places_points``:
        zlib's, see ``deflate_decoder._PlacedSnapshots``) is stopped at ``offset`` by a
        decode that reaches it in bounded steps, and told to take its snapshot at the
        next feed, which starts there. An offset the decoder is already past, and one
        a decode with no bound runs over, gets no snapshot. Any other decoder keeps the
        points it finds, and the call does nothing. So does a stream that keeps no seek
        points.

        Only where snapshots are taken changes. The bytes and errors of every read and
        seek are the same with and without the call
        (``dev-docs/topics/seeking.md``).
        """
        placing = _placing(self._decoder) if self._index_enabled else None
        # At the decoder's position the next feed still starts at ``offset``.
        if placing is None or offset < self._decoder_pos:
            return
        expected = self._expected
        if expected is None:
            expected = self._expected = []
        at = bisect.bisect_left(expected, offset)
        if (at < len(expected) and expected[at] == offset) or (
            len(expected) >= MAX_EXPECTED_SEEKS
        ):
            return
        expected.insert(at, offset)

    def _stop_at_expected(self, max_length: int) -> int:
        """``max_length`` for the next decoder call, cut so that a bounded call ends at
        the next offset the reader will seek to (:meth:`expect_seek_to`). The decoder
        is told when the call starts at such an offset."""
        expected = self._expected
        assert expected is not None
        position = self._decoder_pos
        placing = _placing(self._decoder)
        if placing is None:
            # The decoder was replaced by one that places no points (a DEFLATE decode
            # resumed at a bit offset).
            expected.clear()
            return max_length
        reached = bisect.bisect_right(expected, position)
        if reached:
            # A decode with no bound may have run over the offset: no point then.
            if expected[reached - 1] == position:
                placing.expect_point(position)
            del expected[:reached]
        placing.expect_point_at(expected[0] if expected else None)
        if expected and max_length >= 0:
            return min(max_length, expected[0] - position)
        return max_length

    def add_seek_points(self, points: Sequence[SeekPoint]) -> None:
        """Merge ``points`` into the sorted index, skipping duplicates.

        Pass points in ascending ``decompressed_offset`` order; the common in-order case
        is an O(1) append, out-of-order insertions fall back to bisect. No-ops when
        index construction was not declared (no seek-point table is built), except for
        refining the origin's ``compressed_offset`` / ``state`` (unix-compress header
        commit must apply even when the table is not built).

        Once the table has been thinned (:meth:`_thin_seek_table`), a point closer than
        ``_min_spacing`` to a neighbour is dropped before the collision rules below.

        While the table holds index points (``SeekPoint.from_index``), each point is
        first checked against the others at its ``compressed_offset``
        (:meth:`_contradicts`). The same resume data at another output offset proves the
        index wrong there, so the stream drops the index (:meth:`_drop_index`).

        A snapshot point (:class:`SnapshotState`) closer than its ``min_gap`` to a point
        the table holds is dropped too, and past :data:`MAX_SNAPSHOT_BYTES` the
        snapshots are thinned (:meth:`_thin_snapshots`).

        Same-``decompressed_offset`` collisions:
        - A snapshot and any other point: the one held is kept.
        - Origin (offset 0) may always be refined in place (unix-compress header commit),
          but never by an index point.
        - Where one side is an index point, the other a decoded one, with the same
          ``state``: the decoded point is kept. Two index points: the later
          ``compressed_offset`` is kept. Neither raises: both are valid where empty
          units lie between them (lzip), and an index that lies there is caught by the
          check above once the decode passes the next index point.
        - For other offsets, an exact duplicate is skipped; a *forward* refinement
          (same ``state``, ``compressed_offset`` moves forward) last-wins — unix-compress
          empty CLEAR segments legitimately re-emit the same decompressed offset at a
          later compressed resume point. A ``state=None`` placeholder yields to a richer
          non-``None`` resume state (XZ block bounds over a progressive stream-start).
          Divergent non-``None`` states raise :class:`CorruptionError` (never a raw
          ``AssertionError``) so hostile indexes cannot escape the ``ArchiveyError`` tree.
        """
        for point in points:
            if point.from_index and self._index_dropped:
                continue
            # Origin refinement always applies — resume must skip a committed header
            # even when seek-point indexing was not declared. Last-wins here is
            # intentional: unix-compress emits SeekPoint(0, HEADER_SIZE) to replace
            # the placeholder SeekPoint(0, 0).
            origin = self._seek_points[0]
            if (
                point.decompressed_offset == 0
                and origin.decompressed_offset == 0
                and not point.from_index
                and (
                    origin.compressed_offset != point.compressed_offset
                    or origin.state is not point.state
                )
            ):
                self._note_kept(origin, point)
                self._seek_points[0] = point
                continue
            if not self._index_enabled:
                continue
            held = self._contradicts(point)
            if held is not None:
                low, high = sorted(
                    (held.decompressed_offset, point.decompressed_offset)
                )
                self._drop_index(
                    "Compressed offset "
                    f"{self._source_origin + point.compressed_offset} starts at output "
                    f"offset {low} and also at output offset {high}."
                )
                if point.from_index:
                    continue
            if self._min_spacing and self._too_close(point, self._min_spacing):
                continue
            if _held_bytes(point.state) and self._too_close(
                point, max(point.state.min_gap, self._snapshot_spacing)
            ):
                continue
            if (
                self._block_state_spacing
                and _state_charge(point.state)
                and self._too_close(point, self._block_state_spacing)
            ):
                continue
            if point < self._seek_points[-1]:
                i = bisect.bisect_left(self._seek_points, point)
                if i < len(self._seek_points) and self._seek_points[i] == point:
                    self._resolve_same_offset_collision(i, point)
                    continue
                self._seek_points.insert(i, point)
                self._note_kept(None, point)
            elif self._seek_points[-1] == point:
                self._resolve_same_offset_collision(len(self._seek_points) - 1, point)
                continue
            else:
                self._seek_points.append(point)
                self._note_kept(None, point)
            if len(self._seek_points) > MAX_SEEK_POINTS:
                self._thin_seek_table()
            if self._snapshot_bytes > MAX_SNAPSHOT_BYTES:
                self._thin_snapshots()
            if self._block_state_bytes > MAX_BLOCK_STATE_BYTES:
                self._thin_block_states()

    def _contradicts(self, point: SeekPoint) -> SeekPoint | None:
        """The table's point that ``point`` proves the index wrong against, if any.

        Two points with the same ``compressed_offset`` and resume ``state`` resume the
        same decode, so they must be at the same output offset. When they are not, and
        either is an index point, the index is wrong: the unit before has another size
        than it says. Only points the table still holds are compared, so after a
        thinning a point dropped from the table, or refused as too close to another,
        is no longer compared with anything.
        """
        if self._claims is None:
            return None
        held = self._claims.get(point.compressed_offset)
        if (
            held is not None
            and _same_state(held.state, point.state)
            and held.decompressed_offset != point.decompressed_offset
            and (held.from_index or point.from_index)
        ):
            return held
        return None

    def _note_kept(self, old: SeekPoint | None, new: SeekPoint) -> None:
        """Keep ``_claims``, ``_snapshot_bytes`` and ``_block_state_bytes`` in step with
        the table: ``new`` was added, in place of ``old`` when one is given."""
        self._snapshot_bytes += _held_bytes(new.state) - (
            _held_bytes(old.state) if old is not None else 0
        )
        self._block_state_bytes += _state_charge(new.state) - (
            _state_charge(old.state) if old is not None else 0
        )
        claims = self._claims
        if claims is None:
            return
        if old is not None and claims.get(old.compressed_offset) is old:
            del claims[old.compressed_offset]
        claims[new.compressed_offset] = new

    def _drop_index(self, disagreement: str, *, lead: str | None = None) -> None:
        """Drop every index point and size, and say so: ``lead`` says what happened,
        by default that the decode contradicted the index, and ``disagreement`` how.

        The index is only an accelerator, and the file decodes: seeks go on from the
        points a decode from the origin records, and the size is the decoded one. A
        size the index gave is forgotten: :meth:`try_get_size` answers ``None`` again,
        and a seek that needs the size decodes to the end. A decoder that resumed at
        an index point is restarted before the operation returns
        (:meth:`_restart_at_position`).
        """
        self._claims = None
        self._index_dropped = True
        self._seek_points[:] = [p for p in self._seek_points if not p.from_index]
        self._forget_index_size()
        if self._decode_from_index:
            self._restart_pending = True
        if lead is None:
            lead = f"The {self._index_source()} and the data do not agree."
        resolve_collector(self._diagnostics_collector).emit(
            code=DiagnosticCode.SEEK_INDEX_DEGRADED,
            message=(
                f"{lead} {disagreement} The index is no longer used: seeks resume "
                "only from points found by decoding, and the size is the decoded one"
            ),
            context=SeekIndexContext(
                codec=self._codec_name,
                scan="decode_check",
                error_type=SEEK_INDEX_CONTRADICTED,
            ),
            logger=logger,
        )

    def _index_source(self) -> str:
        """What the index is, for a message, such as "zstd seek table"."""
        codec = self._codec_name or "compressed"
        return _INDEX_SOURCES.get(codec, f"{codec} seek index")

    def _forget_index_size(self) -> None:
        """Forget a size the index gave: :meth:`try_get_size` answers ``None`` again,
        and a seek that needs the size decodes to the end."""
        # _index_built is cleared too. Once the index has been tried its only reader is
        # xz's per-stream scan (the ``index_built`` closure in xz_decoder), which then
        # runs again; _ensure_index_built is gated by _index_build_attempted.
        if self._size_from_index:
            self._size = None
            self._size_from_index = False
            self._index_built = False

    def _too_close(self, point: SeekPoint, spacing: int) -> bool:
        """Whether ``point`` lands within ``spacing`` of a neighbour in the table."""
        points = self._seek_points
        i = bisect.bisect_left(points, point)
        if i < len(points) and points[i] == point:
            return False  # same offset: the collision rules decide
        # i >= 1: the origin sits at offset 0 and point is past it.
        if point.decompressed_offset - points[i - 1].decompressed_offset < spacing:
            return True
        return (
            i < len(points)
            and points[i].decompressed_offset - point.decompressed_offset < spacing
        )

    def _thin_seek_table(self) -> None:
        """Bring a table past :data:`MAX_SEEK_POINTS` down to at most half of it.

        Points are kept at least a spacing apart, and later points keep it. Any subset
        is safe: every point resumes on its own, whatever else the table holds.
        """
        span = self._seek_points[-1].decompressed_offset
        self._min_spacing = max(self._min_spacing * 2, thinning_spacing(span))
        self._seek_points[:] = spaced_subset(
            self._seek_points, lambda p: p.decompressed_offset, self._min_spacing
        )
        self._recount_after_thinning()
        self._report_thinned(
            f"{self._codec_name} seek table passed {MAX_SEEK_POINTS} entries; kept "
            "a spaced subset, so seeks may decode further"
        )

    def _report_thinned(self, message: str) -> None:
        """Report that the table dropped points the file offered: emitted once per
        stream, while the policy applies to every thinning."""
        context = SeekTableThinnedContext(codec=self._codec_name, scan="seek_table")
        collector = resolve_collector(self._diagnostics_collector)
        if self._table_thinned:
            # Recorded once per stream; the policy still applies to every thinning.
            collector.escalate_only(
                code=DiagnosticCode.SEEK_TABLE_THINNED,
                message=message,
                context=context,
            )
            return
        self._table_thinned = True
        collector.emit(
            code=DiagnosticCode.SEEK_TABLE_THINNED,
            message=message,
            context=context,
            logger=logger,
        )

    def _recount_after_thinning(self) -> None:
        """Bring ``_claims``, ``_snapshot_bytes`` and ``_block_state_bytes`` back in
        step with a thinned table."""
        if self._claims is not None:
            # The points the table dropped are no longer compared (_contradicts).
            self._claims = {p.compressed_offset: p for p in self._seek_points}
        self._snapshot_bytes = sum(_held_bytes(p.state) for p in self._seek_points)
        self._block_state_bytes = sum(_state_charge(p.state) for p in self._seek_points)

    def _thin_snapshots(self) -> None:
        """Bring the table's snapshots past :data:`MAX_SNAPSHOT_BYTES` down to half of it.

        Only snapshot points are dropped: each is kept when it is at least a spacing
        past the last snapshot kept, and the spacing doubles until they fit. Later
        snapshots keep it (``add_seek_points``). Every other point stays, and every
        point resumes on its own, so any subset is safe.
        """
        self._snapshot_spacing = self._thin_charged(
            _held_bytes, MAX_SNAPSHOT_BYTES, self._snapshot_spacing
        )

    def _thin_block_states(self) -> None:
        """Bring the table's plugin block states past :data:`MAX_BLOCK_STATE_BYTES`
        down to half of it, as :meth:`_thin_snapshots` does for snapshots, and report
        it like the entry cap: these are points the file offered."""
        self._block_state_spacing = self._thin_charged(
            _state_charge, MAX_BLOCK_STATE_BYTES, self._block_state_spacing
        )
        self._report_thinned(
            f"{self._codec_name} seek table passed {MAX_BLOCK_STATE_BYTES} bytes of "
            "block states; kept a spaced subset, so seeks may decode further"
        )

    def _thin_charged(
        self, charge: Callable[[object], int], cap: int, spacing: int
    ) -> int:
        """Drop points with a ``charge`` until their charges total at most half of
        ``cap``: each is kept when it is at least a spacing past the last one kept,
        and the spacing doubles until they fit. Points without a charge stay. Returns
        the spacing, which later charged points keep."""
        points = self._seek_points
        charged = [p for p in points if charge(p.state)]
        spacing = max(spacing, 1)
        kept = charged
        while sum(charge(p.state) for p in kept) > cap // 2:
            spacing *= 2
            kept = spaced_subset(charged, lambda p: p.decompressed_offset, spacing)
        keep = {id(p) for p in kept}
        points[:] = [p for p in points if not charge(p.state) or id(p) in keep]
        self._recount_after_thinning()
        return spacing

    def _resolve_same_offset_collision(self, index: int, point: SeekPoint) -> None:
        """Skip duplicates; allow forward refinement / richer-state merge; else error.
        Two decoded block points (``BlockState``) must agree exactly, with no
        refinement."""
        existing = self._seek_points[index]
        if _held_bytes(existing.state) or _held_bytes(point.state):
            # A snapshot (SnapshotState) at an offset the table already has a point
            # for: the point held resumes there, whatever it is.
            return
        if isinstance(existing.state, BlockState) and isinstance(
            point.state, BlockState
        ):
            # Two reports of the block at one output offset, from decodes or from an
            # index (a decode started at an index point reports its points as index
            # points too): the same block, same input offset and state, or the data
            # disagree. No refinement, as a pass offers only the later of two blocks
            # there (``_block_points``), and so does an index.
            if existing.compressed_offset == point.compressed_offset and (
                existing.state == point.state
            ):
                return
            self._raise_disagreement(existing, point)
        if _same_state(existing.state, point.state) and (
            existing.from_index or point.from_index
        ):
            # See add_seek_points: a decoded point beats an index one, and of two index
            # points the later one is kept.
            if existing.from_index and (
                not point.from_index
                or point.compressed_offset > existing.compressed_offset
            ):
                self._note_kept(existing, point)
                self._seek_points[index] = point
            return
        if existing.compressed_offset == point.compressed_offset and _same_state(
            existing.state, point.state
        ):
            return
        if point.compressed_offset >= existing.compressed_offset and _same_state(
            existing.state, point.state
        ):
            self._note_kept(existing, point)
            self._seek_points[index] = point
            return
        # Prefer a non-None resume state over a progressive placeholder (XZ: block
        # bounds beat a stream-start SeekPoint emitted before enrichment / after a
        # prior build_index). Same-offset with only one side carrying state is the
        # legitimate multi-stream path; keep the richer point.
        if existing.state is None and point.state is not None:
            self._note_kept(existing, point)
            self._seek_points[index] = point
            return
        if existing.state is not None and point.state is None:
            return
        # Two different resume states at one output offset (xz block records that the
        # backward index scan and a forward read's per-stream scan disagree on). Two
        # decode-discovered points cannot collide: by the rule on DecodeOut a pass never
        # offers an earlier point than one already kept, and snapshots, which that rule
        # does not cover, were settled first. Points without resume state
        # where one is the index's were settled above, without a raise.
        self._raise_disagreement(existing, point)

    def _raise_disagreement(self, existing: SeekPoint, point: SeekPoint) -> NoReturn:
        """Raise for two seek points at one output offset that cannot both hold."""
        where = (
            f"starts at compressed offset "
            f"{self._source_origin + existing.compressed_offset}"
        )
        if point.compressed_offset != existing.compressed_offset:
            where += (
                " and also at compressed offset "
                f"{self._source_origin + point.compressed_offset}"
            )
        else:
            # Same offsets: the states differ.
            where += " with one state and also with another state"
        raise CorruptionError(
            f"The {self._index_source()} and the data do not agree. Output offset "
            f"{point.decompressed_offset} {where}. "
            "The file is damaged or was made to mislead a seek. "
            f"Seek points: {existing!r} and {point!r}"
        )

    def _find_best_seek_point(self, pos: int) -> SeekPoint:
        """The last seek point with ``decompressed_offset <= pos``.

        It reads the table as it stands. Every point resumes on its own (an XZ block
        point carries its stream's bounds), so a table that progressive enrichment has
        only partly filled is safe to use.
        """
        i = bisect.bisect_right(self._seek_points, SeekPoint(pos, 0)) - 1
        return self._seek_points[i]

    def _verification_proofs(self) -> VerificationProofs:
        """Only a whole-content match from the source, doubt about its key, and the
        codec's per-frame checks.

        The source is compressed, so its end and length say nothing about the
        decoded bytes. A check over all of it does: the WinZip AES HMAC covers every
        ciphertext byte, and so every byte decoded from them. For a codec whose check
        is optional per frame, ``frames_checked`` says every frame seen so far carries
        a check and ``frame_unchecked`` that one does not: the stream above turns the
        first into a content proof only for a read from the start to the end, which
        decodes, and so checks, every frame.
        """
        below = ask_verification_proofs(self._inner)
        current = getattr(self._decoder, "frame_checks", None)
        return VerificationProofs(
            key_in_doubt=below.key_in_doubt,
            content=below.content,
            content_possible=below.content_possible,
            per_frame=current is not None,
            frames_checked=self._frame_checks.all_checked(current),
            frame_unchecked=self._frames_unchecked_now(),
        )

    def release_failed_decoder(self) -> None:
        """Give back what the decoder that raised holds (its buffers, its native
        object or child process), keeping the seek-point table.

        Only after a decode raised a verdict on the data (``_spent``): nothing feeds
        that decoder again, since every read after it raises the kept error until a
        seek, and a seek restarts from a seek point (:meth:`_seek_to`). The decoder
        left in its place is a fresh one at the stream's start, which that restart
        replaces before it decodes anything. :meth:`damaged_unit_bit` then answers
        from what the last decoder that raised knew (:meth:`keep_failed_units`). A
        salvage walk calls this for each stream segment that ended on damage, which
        it keeps open for later reads (``codecs.segmented``)."""
        spent = self._spent
        if spent is None or spent.callers_source:
            return
        old = self._decoder
        self._keep_failed_unit(old)
        old.close()
        self._frame_checks.merge(getattr(old, "frame_checks", None))
        self._decoder = old.recreate(self._seek_points[0], self._inner)

    def damaged_unit_bit(self) -> int | None:
        """After a decode raised on damage, the bit of this stream's source where the
        codec unit that failed starts, when the decoder knows it
        (``FramedDecoder.damaged_unit_bit``: the bytes after an ended stream whose
        further stream header is damaged, for any framed codec, or the failed block of a
        bzip2 stream); ``None`` otherwise, and before any damage. Salvage searches for
        the next segment from there
        (``codecs.segments``). When the decoder in place does not know it (a
        second decode, :meth:`_redecode_to_error`, ended on one that decoded to the
        error without raising), the answer is what the last decoder that raised
        knew, once :meth:`keep_failed_units` asked for it."""
        bit = getattr(self._decoder, "damaged_unit_bit", None)
        if bit is not None:
            return bit
        kept = self._failed_unit
        return None if kept is None else kept[0]

    def damaged_unit_offset(self) -> int | None:
        """With :meth:`damaged_unit_bit`, the offset in this stream's output where
        the unit that failed starts, when the decoder knows it (an xz block, from
        the blocks walked before it); ``None`` otherwise. Salvage turns it into a
        segment's known decoded offset when the stream's structure gives the failed
        unit's size (``codecs.segments``). From the same decoder as
        :meth:`damaged_unit_bit`."""
        if getattr(self._decoder, "damaged_unit_bit", None) is not None:
            return getattr(self._decoder, "damaged_unit_offset", None)
        kept = self._failed_unit
        return None if kept is None else kept[1]

    def clean_end(self) -> int | None:
        """The decoded size, once a decode reached the end without an error; ``None``
        otherwise. A seek to a size the index gives sets an end no decoder reached. For
        a stream read forward only: a seek may have passed over damage."""
        if not self._eof or self._spent is not None:
            return None
        decoder = self._decoder
        ended = decoder.finished or decoder.trailing_bytes is not None
        if not ended or self._end_error() is not None:
            return None
        return self._decoder_pos

    def _frames_unchecked_now(self) -> bool:
        """Whether a frame seen so far carries no check (``find_frame_watch``)."""
        if self._frame_checks.unchecked:
            return True
        current = getattr(self._decoder, "frame_checks", None)
        return current is not None and current.unchecked

    def nearest_resume_offset(self, target: int) -> int:
        """Decompressed offset the decoder must restart from to reach ``target``.

        The origin when no seek point lies closer, so a single-block ``.xz`` reports the
        same cost as a codec with no index at all. ``STREAM_REWIND_REDECOMPRESSES``
        keys on this offset, not on the codec's identity, for that reason.

        Deliberately reads the table **as it stands** and never calls
        ``_ensure_index_built()``: a diagnostic that built an index would change the cost
        it is reporting on. An index still being filled in reports a resume point further
        back than the finished one would, which errs toward telling the caller.

        The exception is a caller planning a seek (``ask_seek_resume_offset``): it is
        owed the resume point the seek will use, so the index a forward seek to
        ``target`` would build is built here (``_build_index_for_seek``).
        """
        if planning_seek():
            self._build_index_for_seek(target)
        # Not an index: the seek would find the same point, for a few header reads.
        self._find_point_for(target)
        return self._find_best_seek_point(target).decompressed_offset

    def _find_point_for(self, target: int) -> None:
        """Add the seek point ``find_point`` gives for ``target``, and no other: a stream
        that seeks once must not pay for every point there is. The source is put back
        where the decoder reads it."""
        find = self._find_point
        if find is None or not self._inner.seekable():
            return
        position = self._inner.tell()
        try:
            found = find(self._inner, target)
        finally:
            self._inner.seek(position)
        if found is not None:
            self.add_seek_points((found,))

    def _build_index_for_seek(self, target: int) -> None:
        """Build the index now when a forward seek to ``target`` would (see ``_seek_to``).

        A report the build escalates is held, as the seek holds it, and handed to the
        planning caller (``hold_for_planned_seek``), which raises it once its seek has
        moved, where it would have come from had the seek built the index itself.
        """
        if (
            target <= self._pos + len(self._buffer)
            or target <= self._seek_points[-1].decompressed_offset
            or not self._inner.seekable()
        ):
            return
        with self._deferring_raises() as pending:
            self._ensure_index_built()
            held = pending()
        if held is not None:
            hold_for_planned_seek(held)

    def _reset_to_seek_point(self, point: SeekPoint) -> None:
        """Replace the decoder with a new one that resumes at ``point``.

        The buffer, the kept errors and the end state go with the old decoder: the
        stream stands at ``point`` with nothing decoded yet. A kept stop from
        ``on_source_read`` stays: it holds for the whole file.
        """
        # Until this is through, the source and the decoder do not match: a raise on the
        # way (the seek, a decoder that cannot be made) leaves the restart due.
        self._restart_due = True
        self._stop_reading_ahead(point.decompressed_offset)
        self._inner.seek(point.compressed_offset)
        self._source_due = None
        self._compressed_read = point.compressed_offset
        self._feed_origin = point.compressed_offset
        # Dispose the outgoing decoder deterministically before dropping it: a PPMd
        # decoder retires its child process on close(), which __del__/GC timing would
        # delay (no-op for most other codecs). recreate() builds a fresh decoder from
        # the config, not from the old native state, so closing first is safe.
        old_decoder = self._decoder
        old_decoder.close()
        self._frame_checks.merge(getattr(old_decoder, "frame_checks", None))
        self._decoder = old_decoder.recreate(point, self._inner)
        self._decode_from_index = point.from_index
        self._fresh_index_point = point if point.from_index else None
        self._decoder_pos = point.decompressed_offset
        self._decoder.clear_pending_error()
        # A stop from ``on_source_read`` survives the restart: it holds for the whole
        # file, and the restarted decoder may be fed from a buffer below this stream
        # without a source read that would raise it again. Any other kept error (the
        # decoder's, or the caller's source failing) clears on a seek, and the
        # restarted decoder tries again.
        if self._spent is not None and not self._spent.source_callback:
            self._spent = None
        self._failed_unit = None
        self._surplus = None
        self._buffer.clear()
        self._eof = False
        self._pos = point.decompressed_offset
        self._restart_due = False

    def _ingest_decode(self, out: DecodeOut) -> bytes:
        """Account for one decoder call's output and return its bytes.

        Advances ``_decoder_pos`` and adds the call's seek points to the table, marked
        as the index's when the decoder resumed at an index point. Output also ends
        the window in which an error drops the index rather than sticking
        (``_fresh_index_point``, :meth:`_drop_index_at_failed_point`).
        """
        self._note_checked(out)
        if out.data:
            self._fresh_index_point = None
            if not self._decode_from_index and getattr(
                self._decoder, "checks_every_byte", False
            ):
                start = self._decoder_pos
                self.checked_spans.add(start, start + len(out.data))
        self._decoder_pos += len(out.data)
        if out.points:
            points = out.points
            if self._decode_from_index:
                points = [_as_index_point(p) for p in points]
            try:
                self.add_seek_points(points)
            except Exception as exc:
                # A point the data contradicts is a verdict on the data, kept like the
                # decoder's own (_decoding): this call's output is not handed out, so
                # only a restart gives the bytes from here on.
                self._spent = KeptError.of(exc)
                raise
        return out.data

    def _note_checked(self, out: DecodeOut) -> None:
        """Add the ranges that ``out`` says passed a check (``checked_spans``)."""
        # Offsets counted from an index point are the index's, not proved.
        if out.checked and not self._decode_from_index:
            for start, end in out.checked:
                self.checked_spans.add(start, end)

    def _publish_size(self, size: int) -> None:
        """Record the size a decode reached the end with (the index's, if it resumed at
        an index point).

        A size the index gave that differs is a contradiction like two points that
        disagree: it catches a lie in the last unit, which no index point follows.
        """
        if (
            self._size_from_index
            and not self._index_dropped
            and self._size is not None
            and self._size != size
        ):
            self._drop_index(
                f"The index gives the output size as {self._size}, and decoding to "
                f"the end gives {size}."
            )
        self._size = size
        self._size_from_index = self._decode_from_index

    def _restart_from_decoded_point(self) -> None:
        """Restart a decoder that counted its offsets from a dropped index point.

        It restarts at the nearest point before the position that the decode found, so
        its offsets are true again. A size it reached the end with is forgotten.
        """
        self._restart_pending = False
        self._forget_index_size()
        self._reset_to_seek_point(self._find_best_seek_point(self._pos))

    def _restart_at_position(self) -> None:
        """Restart as :meth:`_restart_from_decoded_point`, and decode back to the
        position. Undelivered output of the old decoder is dropped: its offsets were
        the index's."""
        target = self._pos
        kept_before = self._spent
        try:
            self._restart_from_decoded_point()
            self._skip_to(target)
        except BaseException:
            self._stay_at(target, kept_before)
            raise

    def _stay_at(self, target: int, kept_before: KeptError | None) -> None:
        """Leave the stream at ``target`` after a decode to it raised.

        A decode error in the bytes before ``target`` was kept (``_spent`` is no longer
        ``kept_before``): the next read raises it again. After any other error the next
        read tries again to reach ``target`` (:meth:`_settle`).
        """
        if self._spent is None or self._spent is kept_before:
            self._seek_target = target
        else:
            self._buffer.clear()
            self._pos = target
            self._seek_target = None

    def _after_failure(self, exc: BaseException) -> None:
        """Settle what the next read finds after a public call that raised ``exc``.

        The stream reads on as it is when ``exc`` is the error it keeps, and when only a
        feed read raised: the decoder had returned from every call, and all its output
        is buffered. On a source that cannot seek, that read took nothing or the source
        refuses the next one (``ArchiveSource._refuse_after``). Otherwise the decoder is
        not where this stream says: an interrupt can land in the middle of a decoder
        call, or between the call and the line that takes its output, and a
        ``MemoryError`` can lose output too. Then a source that can seek gets a restart
        at the next read, from the seek point nearest to the position. Any other source
        has given its bytes away, so every later read raises
        :class:`ArchiveyUsageError`, as the decoder processes do
        (``dev-docs/topics/process-isolation.md``); that includes an interrupted feed
        read, since nothing tells whether it came before or after the source gave its
        bytes.
        """
        feed_failed, self._feed_failed = self._feed_failed, False
        interrupted = is_interrupt(exc)
        spent = self._spent
        if spent is not None:
            if not interrupted or spent.callers_source:
                self._let_go_ahead()
                return
            # The error may wait behind buffered bytes, and the interrupt may have
            # stopped a read between taking some and moving the position: decode to
            # the error again.
            self._spent = None
            self._restart_due = True
        seekable = self._inner.seekable()
        if (
            not self._restart_due
            and not (interrupted and not (feed_failed and seekable))
            and self._decoder_pos == self._pos + len(self._buffer)
        ):
            return
        if seekable:
            self._restart_due = True
            if self._seek_target is None:
                self._seek_target = self._pos
            self._let_go_ahead()
            return
        self._buffer.clear()
        what = "was interrupted" if interrupted else "failed part-way"
        refusal = ArchiveyUsageError(
            f"this {self._codec_name or 'compressed'} stream cannot continue: a read of "
            f"it {what}, and its source cannot seek back to decode again what that "
            "read took"
        )
        refusal.__cause__ = exc
        self._spent = KeptError.of(refusal)

    def _let_go_ahead(self) -> None:
        """Drop what was read and decoded ahead: nothing needs it before a seek, and the
        caller may keep a stream that failed."""
        ahead = self._ahead
        if ahead is not None and ahead.active:
            self._source_due = self._compressed_read
            ahead.reset()

    def _read_feed_slice(self) -> bytes:
        """The compressed bytes up to the next ``FEED_SLICE`` boundary from the
        decoder's start, or what the source has now: a short source read is fed as it
        is, since a pipe held open must not wait for bytes nobody asked for
        (:meth:`read_ahead`). The next feed ends at the same boundary.

        A read that raises may have moved the source: the buffer over it drops what it
        took before the source's error. The next feed first puts the source back."""
        self._seek_if_due()
        ahead = self._ahead
        if ahead is not None and not getattr(self._decoder, "takes_blocks", True):
            ahead = None
        try:
            if ahead is not None and self._decoder_pos >= self._ahead_from:
                if not ahead.active:
                    ahead.start(self._compressed_read)
                if not ahead.waiting:
                    ahead.add(self._inner.read(self._feed_size(self._compressed_read)))
                self._read_ahead(ahead)
                return ahead.take()
            return self._inner.read(self._feed_size(self._compressed_read))
        except BaseException as exc:
            # A stop from ``on_source_read`` on this read, outside any decoder call:
            # kept, so a later read raises it before any bytes already decoded.
            if from_callers_source(exc):
                self._spent = KeptError.of(exc)
            self._feed_failed = True
            if getattr(self._decoder, "moved_source", False):
                # ``_compressed_read`` does not follow a source its decoder moved.
                self._restart_due = True
            elif self._inner.seekable():
                self._source_due = self._compressed_read
            if ahead is not None:
                # An interrupt can stop it between any two of its lines: start over.
                ahead.reset()
            raise

    def _feed_size(self, offset: int) -> int:
        return FEED_SLICE - (offset - self._feed_origin) % FEED_SLICE

    def _seek_if_due(self) -> None:
        if self._source_due is not None:
            self._inner.seek(self._source_due)
            self._source_due = None

    def _read_ahead(self, ahead: InputAhead) -> None:
        """Read the source past the decoder, until enough blocks wait for a thread.

        A read that raises stops this, and its error is dropped: the feed that comes to
        those bytes reads them again. A stop by the caller is raised at once."""
        while ahead.wants(want := self._feed_size(ahead.read_to)):
            try:
                self._seek_if_due()
                piece = self._inner.read(want)
            except Exception as exc:
                if from_source_callback(exc):
                    raise
                self._source_due = ahead.read_to
                ahead.stopped = True
                return
            ahead.add(piece)

    def _stop_reading_ahead(self, start: int) -> None:
        """The decoder was replaced by one that starts at output offset ``start``."""
        if self._ahead is not None:
            self._ahead.reset()
            # The one before is gone, and the new one says what it takes when it does.
            self._ahead.finder.jobs.decoder_takes(None)
            self._ahead_from = start + START_AFTER

    def _read_decompressed_chunk(self, max_length: int = -1) -> bytes:
        """One decoder call's output, at most ``max_length`` bytes when bounded, and
        never more than ``_call_output``."""
        if self._spent is not None:
            # An error kept in ``_spent``: a decoder error (after a re-decode handed
            # back the bytes before it, _redecode_to_error) until a seek; a failed
            # feed read until a seek; a stop from ``on_source_read`` for good.
            self._raise_spent()
        bounded = max_length >= 0
        if bounded:
            max_length = min(max_length, self._call_output)
        if self._expected:
            max_length = self._stop_at_expected(max_length)
        if not self._decoder.needs_input:
            out = self._decoding(
                lambda: self._decoder.feed(b"", max_length), bounded=bounded
            )
            if out is None:
                return b""
            drained = self._ingest_decode(out)
            if self._ended():
                return self._end_at_trailing_data(drained)
            if drained:
                return drained
            # Decoder claimed retained input but produced nothing (e.g. a stuck
            # lzma needs_input=False under a budget). Fall through to reading more
            # compressed bytes — or EOF — so the caller cannot spin forever.
        chunk = self._read_feed_slice()
        self._compressed_read += len(chunk)
        if not chunk:
            out = self._decoding(self._decoder.flush, bounded=bounded)
            if out is None:
                return b""
            leftover = self._ingest_decode(out)
            if self._ended():
                return self._end_at_trailing_data(leftover)
            if leftover and self._decoder.drains_after_flush:
                # The decoder took its input whole at compressed EOF and has more
                # output: keep pulling it through ``feed(b"")``. It reports False
                # once drained, and the next empty read calls ``flush`` again.
                return leftover
            self._eof = True
            # Incomplete EOF: decoder owns TruncatedError via pending_error (set in
            # flush). Deliver leftover now; bounded read raises on the next empty
            # read. Only publish a clean complete size when truly finished and not
            # truncated (pending_error alone is insufficient — unix-compress can be
            # finished=True with leftover-bits truncation).
            if self._decoder.pending_error is None and self._decoder.finished:
                self._publish_size(self._decoder_pos)
                self._index_built = True  # a forward scan to EOF is a complete index
            return leftover
        out = self._decoding(
            lambda: self._decoder.feed(chunk, max_length), bounded=bounded
        )
        if out is None:
            return b""
        data = self._ingest_decode(out)
        if self._ended():
            return self._end_at_trailing_data(data)
        return data

    def _decoding(
        self, call: Callable[[], DecodeOut], *, bounded: bool = False
    ) -> DecodeOut | None:
        """Make one decoder call, keeping an error it raises as this stream's verdict.

        A decoder that raised is left in a state nothing defines, and restarting it from
        a seek point is the only defined way back. Fed again, a standard-library decoder
        may refuse every later call or repeat its first error, and neither is a verdict
        this stream can read: on CPython 3.11.17, ``bz2`` answers with ``ValueError(
        "Decompressor is unusable after a previous error")``, and ``lzma`` with
        ``LZMAError("Internal error")``. So the error goes into ``_spent``, as a deferred
        one does (:meth:`_raise_deferred`): a bounded read hands back what is already
        buffered, then raises it again, and ``readall`` raises at once, as it does for a
        deferred error. After a seek, also one to the position the stream is already at,
        the next read restarts the decoder from a seek point (:meth:`_settle`).

        Every exception counts, not only a verdict on the data: an ``OSError`` from the
        caller's source raised inside a decode (xz's resume hand-off seeks the source)
        or a bug in the decoder leaves its state just as undefined, so it sticks until a
        seek too. ``ResumeReachedStreamEnd`` is not an error, and its caller replaces
        this stream. An interrupt is not kept either: it says nothing about the data,
        and :meth:`_after_failure` sees to the decoder it stopped.

        The one exception is a verdict on the data from a decoder that resumed at an
        index point and has given no output from it: that drops the index instead
        (:meth:`_drop_index_at_failed_point`), and the call returns ``None``, which
        hands back no output.

        A ``bounded`` call that raised a verdict on the data hands back the bytes the
        decoder gives before the error, found by decoding again
        (:meth:`_redecode_to_error`), with the error kept in ``_spent``: the next
        call raises it.
        """
        before = self._decoder_pos
        try:
            return call()
        except ResumeReachedStreamEnd:
            raise
        except BaseException as exc:
            if not isinstance(exc, Exception):
                # A ``KeyboardInterrupt`` from ``on_source_read`` on a read the
                # decoder made itself (Brotli's replay) is kept like any other stop;
                # an interrupt from elsewhere just raises.
                if from_callers_source(exc):
                    self._spent = KeptError.of(exc)
                raise
            if self._drop_index_at_failed_point(exc):
                return None
            self._spent = KeptError.of(exc)
            if bounded and _may_recover(exc):
                try:
                    recovered = self._redecode_to_error(before)
                except BaseException as stop:
                    # A stop from the caller's source or ``on_source_read`` during
                    # the second decode (a ``KeyboardInterrupt`` included) replaces
                    # the data error: the stream keeps raising it, as a stop on any
                    # other read would.
                    if from_callers_source(stop):
                        self._spent = KeptError.of(stop)
                    else:
                        # Any other error (a source read that failed once, an
                        # interrupt) is no verdict, and the bytes before the data
                        # error were not handed out: the next read decodes again.
                        self._spent = None
                        self._restart_due = True
                    raise
                if recovered:
                    return DecodeOut(recovered)
            raise

    def _redecode_to_error(self, before: int) -> bytes:
        """The output between ``before`` and the decoder's error, decoded again.

        A standard-library decoder drops the output of a call that raises, and a call
        asks for up to ``_call_output`` bytes, so the bytes just before damage would be
        lost to a large read. This restarts a decoder at the last seek point at or
        before ``before``, decodes to ``before`` in calls that stop there, then searches
        for the failing byte with probes (:func:`_redecode_probe`): a probe that gives
        all its bytes moves the search past them on the same decoder, and one that
        raises bounds where the error is and costs a restart from the seek point.
        It hands back what came before the error: the bytes a decode that asked for
        one output byte per call would give (and an intact block's last byte, which
        such a decode can lose: :meth:`BaseDecoder.stop_at_units`), given that a decoder
        call raises if and only if it asks past the failing byte, whatever sizes the
        calls before it asked for (``test_probes_find_the_byte_one_byte_calls_find``
        checks that for each codec family). A decoder whose failing byte moved with the
        call sizes would break it. The new decoder replaces the one that
        raised; the stream is spent either way, and a seek restarts it.

        Only on a source that can seek back, not in a probe's stream
        (:func:`probe_streams`), and not when the caller turned recovery off
        (:func:`redecoding_before_damage`). It returns ``b""`` when it cannot run or
        recovers nothing, and the error raises as it would have. The cost is a second
        decode from the seek point and one more per probe that raises, paid only on
        damaged data; in a salvage segment stream (:meth:`keep_failed_units`), for xz,
        also one decode alone of the blocks that may have failed, for each decoder that
        raised.
        """
        if (
            self._probe
            or not self._recover
            or self._decoder.holds_back_errors
            or not self._inner.seekable()
        ):
            return b""
        point = self._find_best_seek_point(before)
        behind = before - point.decompressed_offset
        got = bytearray()
        # The error is at an offset from ``before`` of at most ``hi``; ``hi`` stays
        # ``limit`` until a probe raises (``met``). Past ``_call_output`` bytes the
        # search gives up, as a decode that never meets the error again does.
        limit = self._call_output + 1
        hi = limit
        met = False
        self._decoder_pos = before
        try:
            while True:
                decoder = self._redecode_restart(point, before + len(got))
                if decoder is None:
                    return b""
                last_ask = 0
                try:
                    idle = 0
                    while len(got) < hi:
                        p = len(got)
                        want = p + _redecode_probe(p, hi, met, behind)
                        while len(got) < want and idle < _REDECODE_IDLE_LIMIT:
                            last_ask = want - len(got)
                            out = self._redecode_step(decoder, last_ask)
                            if out is None:
                                # The input ended. A ``flush`` that raises reaches the
                                # handler below as a one-byte probe at ``len(got)``, so
                                # the bytes so far come back; a clean end hands back
                                # nothing, as the second decode did not meet the error.
                                last_ask = 1
                                decoder.flush()
                                return b""
                            idle = 0 if out else idle + 1
                            got += out
                        if idle >= _REDECODE_IDLE_LIMIT:
                            return b""
                except Exception as exc:
                    if isinstance(exc, MemoryError) or not _may_recover(exc):
                        raise
                    # The call that raised asked for ``last_ask`` bytes at ``len(got)``.
                    hi = len(got) + last_ask - 1
                    met = True
                    if len(got) == hi:
                        return bytes(got)
                    continue
                # Every byte up to ``hi`` decoded. After a probe raised, the error is
                # the next byte; before, the search reached its limit.
                return bytes(got) if met else b""
        except Exception as exc:
            # Only the verdict met again is the error this hands bytes back before: a
            # failed source read or a MemoryError during the second decode is its own
            # error, and raises.
            if isinstance(exc, MemoryError) or not _may_recover(exc):
                raise
            return b""

    def _redecode_restart(self, point: SeekPoint, target: int) -> Decoder | None:
        """A new decoder from ``point``, decoded to ``target`` in calls that stop there.

        For :meth:`_redecode_to_error`; ``None`` when it cannot get there.
        """
        self._stop_reading_ahead(point.decompressed_offset)
        self._inner.seek(point.compressed_offset)
        old = self._decoder
        # The decoder this pass ends with may decode to the error without raising,
        # and then knows nothing of the unit that failed: keep what the last one that
        # raised knew.
        self._keep_failed_unit(old)
        old.close()
        self._frame_checks.merge(getattr(old, "frame_checks", None))
        decoder = self._decoder = old.recreate(point, self._inner)
        stop_at_units = getattr(decoder, "stop_at_units", None)
        if stop_at_units is not None:
            stop_at_units()
        self._decode_from_index = point.from_index
        self._compressed_read = self._feed_origin = point.compressed_offset
        pos = point.decompressed_offset
        idle = 0
        while pos < target and idle < _REDECODE_IDLE_LIMIT:
            out = self._redecode_step(decoder, min(self._call_output, target - pos))
            if out is None:
                return None
            idle = 0 if out else idle + 1
            pos += len(out)
        return decoder if pos == target else None

    def keep_failed_units(self) -> None:
        """Keep what a decoder that raised knows of the unit that failed when
        :meth:`_redecode_to_error` or :meth:`release_failed_decoder` replaces it, so
        :meth:`damaged_unit_bit` still answers. Off by default, since finding the unit
        can cost a decode; a salvage segment stream turns it on
        (``codecs.segmented``)."""
        self._keeps_failed_units = True

    def _keep_failed_unit(self, decoder: Decoder) -> None:
        """Keep what ``decoder`` knows of the unit that failed, when it knows it and
        :meth:`keep_failed_units` asked for it."""
        if not self._keeps_failed_units:
            return
        bit = getattr(decoder, "damaged_unit_bit", None)
        if bit is not None:
            self._failed_unit = (bit, getattr(decoder, "damaged_unit_offset", None))

    def _redecode_step(self, decoder: Decoder, max_length: int) -> bytes | None:
        """One call of :meth:`_redecode_to_error`; ``None`` at the end of the input."""
        if decoder.needs_input:
            chunk = self._read_feed_slice()
            if not chunk:
                return None
            self._compressed_read += len(chunk)
            out = decoder.feed(chunk, max_length)
        else:
            out = decoder.feed(b"", max_length)
        # The call that raised lost the checks that passed before the error in it.
        self._note_checked(out)
        return out.data

    def _drop_index_at_failed_point(self, exc: Exception) -> bool:
        """Drop the index when the decoder fails at an index point before any output.

        Bytes that start no unit at the offset the index gave contradict the index as
        two disagreeing points do (a zstd seek table whose sizes add up but put a frame
        start inside a frame). The index is only an accelerator: it is dropped with
        ``SEEK_INDEX_DEGRADED`` and the operation restarts the decoder from a decoded
        point (``_restart_pending``). That reaches the same place by decoding, or, when
        the data is damaged there and the index was right, raises the same error after
        decoding the prefix: this stream cannot tell the two apart.

        Only a verdict on the data counts (:func:`_is_data_verdict`). An ``OSError``
        from the source, a ``MemoryError``, a decoder child ended from outside (most
        often by the out-of-memory killer) or one that could not start, and a
        ``ReadError`` that is not a ``CorruptionError`` say nothing about the index,
        and keep the path every other error takes. A ``DecoderLimits`` refusal of a
        size the bytes at the point declare is a verdict. Returns whether it dropped
        the index.
        """
        point = self._fresh_index_point
        if point is None or self._index_dropped or not _is_data_verdict(exc):
            return False
        self._fresh_index_point = None
        self._drop_index(
            "Decoding from its point at compressed offset "
            f"{self._source_origin + point.compressed_offset} "
            f"(output offset {point.decompressed_offset}) failed, so the index is "
            f"wrong there or the data is damaged: {exc}",
            lead=f"The {self._index_source()} may not match the data.",
        )
        return True

    def _ended(self) -> bool:
        """Whether the decoder has been fed bytes past its end that end this stream.

        For a ``refuse_input_after_end`` stream that is any byte, a zero too (every
        codec a container member uses reports it through :attr:`Decoder.input_after_end`);
        otherwise the first byte that is not zero padding (:attr:`Decoder.trailing_bytes`).
        """
        if self._refuse_input_after_end:
            return self._decoder.input_after_end
        return self._decoder.trailing_bytes is not None

    def _end_error(self) -> BaseException | None:
        """The error this stream raises at its end, once its output has been read."""
        if self._surplus is not None:
            return self._surplus
        return self._decoder.pending_error

    def _end_at_trailing_data(self, data: bytes) -> bytes:
        """End the stream where the decoder found bytes past the codec's end.

        ``data`` is this call's output, all of it before that end. Nothing further is
        read from the source: the bytes past the end are not decoded, however many
        there are. In a ``refuse_input_after_end`` stream they are
        :class:`DataAfterEndError`, raised once ``data`` and what came before it have
        been read, and no size is
        published. Otherwise the stream is complete, so its size is published, and
        the bytes are reported once per stream, as ``ARCHIVE_TRAILING_DATA``, when the
        stream is one the caller was handed (``report_trailing_data``).
        """
        if self._refuse_input_after_end:
            if not self._eof:
                self._eof = True
                # Every byte the decoder produced, wherever it waits to be read:
                # ``_buffer``, or a list ``readall`` or ``_gather`` holds.
                self._surplus = input_after_end_error(
                    self._codec_name or "compressed", self._decoder_pos
                )
            return data
        if not self._eof:
            self._eof = True
            self._publish_size(self._decoder_pos)
            self._index_built = True
        if self._trailing_at is not None:
            self._judge_trailing_again()
        elif self._report_trailing_data:
            offset = self._source_origin + self._trailing_data_offset()
            self._trailing_at = offset
            report_trailing_data(
                self._diagnostics_collector, self._codec_name or "compressed", offset
            )
        return data

    def drop_reads(self, change: int) -> None:
        """See :func:`~archivey.internal.streams.streamtools.binaryio.drop_reads`. Not
        passed on: the bytes of the source are used."""
        self._dropping = max(0, self._dropping + change)

    def _judge_trailing_again(self) -> None:
        """Ask the policy again about the reported trailing data, once per seek: a read
        that repeats one the policy stopped gets the data, as after the first report. A
        read that belongs to a seek is not asked about."""
        if self._trailing_due and self._trailing_at is not None and not self._dropping:
            self._trailing_due = False
            report_trailing_data(
                self._diagnostics_collector,
                self._codec_name or "compressed",
                self._trailing_at,
                again=True,
            )

    def _trailing_data_offset(self) -> int:
        """The source offset of the first trailing byte the decoder found."""
        trailing = self._decoder.trailing_bytes or 0
        end = self._compressed_read
        ahead = self._ahead
        # Reading ahead moves the source past what was fed, and a seek can be due: a
        # scan for the index whose last seek failed left it elsewhere.
        if (
            self._inner.seekable()
            and self._source_due is None
            and not (ahead is not None and ahead.active)
        ):
            # A resuming decoder (xz's block hand-off) moves the source itself.
            end = self._inner.tell()
        return max(end - trailing, 0)

    def _deferring_raises(
        self,
    ) -> AbstractContextManager[Callable[[], BaseException | None]]:
        """Hold escalated reports until this operation's state is consistent.

        See the class docstring. Without a collector there is nothing to hold: the
        throwaway :func:`resolve_collector` builds runs the library default policy.
        """
        collector = self._diagnostics_collector
        if collector is None:
            return _NO_DEFERRAL
        return collector.deferring_raises()

    @override
    def readall(self) -> bytes:
        self._checkClosed()
        try:
            return self._read_to_end()
        except BaseException as exc:
            self._after_failure(exc)
            raise

    def _read_to_end(self) -> bytes:
        """The body of :meth:`readall`."""
        # A kept stop raises before ``_settle``, as in ``_read``.
        if self._spent is not None and self._spent.source_callback:
            self._raise_spent()
        self._settle()
        if self._spent is not None:
            # The caller asked for the whole stream, which cannot be had: raise now,
            # even with output buffered, as for a deferred error below.
            self._raise_spent()
        # Join a list of chunks rather than staging them through ``_buffer``: a
        # whole-stream read never needs the partial-read buffer, and the extend +
        # bytes(buffer) copy would cost a measurable share of a ZIP read-all.
        chunks: list[bytes] = []
        with self._deferring_raises() as pending:
            try:
                while True:
                    if self._restart_pending:
                        # Everything this call holds came from the restarted decoder.
                        chunks.clear()
                        self._restart_at_position()
                    if self._buffer:
                        chunks.append(bytes(self._buffer))
                        self._buffer.clear()
                    if self._eof:
                        if chunks and self._trailing_due:
                            self._judge_trailing_again()
                        break
                    chunk = self._read_decompressed_chunk()
                    if chunk:
                        chunks.append(chunk)
            except BaseException:
                # A read that raised (the source failing, Ctrl-C): the bytes decoded
                # before it are not delivered, so they go back, unconsumed, for the
                # next read, as below. Dropped, they would be lost for good: the
                # decoder has moved past them.
                self._buffer[:0] = b"".join(chunks)
                chunks.clear()
                raise
            held = pending()
            if held is not None:
                # Put back what was decoded, unconsumed. A decode that finished clean
                # has already published the true total: the EOF branches publish
                # _decoder_pos, which counts every byte the decoder produced.
                self._buffer[:0] = b"".join(chunks)
                raise held
        # A read(-1)/readall() caller expects the complete stream and will not call
        # again, so a deferred pending_error (e.g. truncated .Z) must raise here —
        # unlike chunked read(n), which returns bytes now and raises on the next empty
        # read. Partial bytes from this call are dropped: the caller asked for the
        # whole stream and it is incomplete. They are released before the raise, since
        # the recorded error's traceback keeps this frame, and its locals, alive. Gate
        # _size *before* raising so a caller that catches TruncatedError cannot then
        # read a clean prefix-as-complete size.
        if self._end_error() is not None:
            chunks.clear()
            self._raise_deferred()
        data = b"".join(chunks)
        if self._size is None or self._pos <= self._size:
            self._pos += len(data)
            self._publish_size(self._pos)
        return data

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        if n == 0:
            return b""
        if n is None or n < 0:
            return self.readall()
        try:
            return self._read(n, n)
        except BaseException as exc:
            self._after_failure(exc)
            raise

    def read_ahead(self, need: int, n: int, /) -> bytes:
        """At least ``need`` bytes, or fewer only at the end, and at most ``n``.

        Like ``read(need)``, errors included, but the feed that completes ``need``
        may give more, and up to ``n`` of it comes back too. No source read is made
        for bytes past ``need``. A buffer in front of this stream fills from it and
        does not wait for bytes nobody asked for yet: on a source that cannot seek,
        each feed is what has arrived (``BaseArchiveReader._codec_input``).
        """
        if need <= 0 or n < need:
            raise ValueError(f"read_ahead needs 0 < need <= n, got {need}, {n}")
        try:
            return self._read(need, n)
        except BaseException as exc:
            self._after_failure(exc)
            raise

    def _read(self, need: int, n: int) -> bytes:
        """At least ``need`` bytes, or fewer only at the end, and at most ``n``."""
        # A kept stop from ``on_source_read`` raises before ``_settle``: a seek target
        # waiting there would otherwise seek the source and restart the decoder on
        # every retry, only to raise the same stop. Inlined: every read pays for it.
        if self._spent is not None and self._spent.source_callback:
            self._raise_spent()
        self._settle()
        if self._spent is not None and (not self._buffer or self._spent.callers_source):
            # A decoder error waits behind the bytes buffered before it; the caller's
            # own exception (a stop from ``on_source_read``) does not.
            self._raise_spent()
        with self._deferring_raises() as pending:
            if not self._buffer and not self._eof:
                # Common case: nothing buffered and one decode fills the request. Hand
                # that chunk back as is, skipping the extend / slice / delete copies
                # through ``_buffer`` (each a full copy of the output). A short or
                # over-long chunk takes the buffered loop below, unchanged. So does a
                # chunk decoded while a raise was held: returning it would leave this
                # block and drop the raise, so the chunk stays buffered, unconsumed,
                # and the raise propagates below.
                chunk = self._read_decompressed_chunk(n)
                if (
                    need <= len(chunk) <= n
                    and pending() is None
                    and not self._restart_pending
                ):
                    self._pos += len(chunk)
                    return chunk
                if len(chunk) < need:
                    # A short chunk: gather the rest of ``need`` in a list and join
                    # it once, as ``readall`` does. Staging a large bounded read
                    # through ``_buffer`` costs two more full copies of the output
                    # (extend, then slice). The list holds the only reference, so a
                    # raise inside does not pin a second copy on this frame.
                    parts = [chunk]
                    chunk = b""
                    data = self._gather(parts, need, n, pending)
                    if data is not None:
                        self._pos += len(data)
                        return data
                else:
                    self._buffer.extend(chunk)
                # ``_buffer`` holds it now. A raise below keeps this frame alive on
                # its traceback, which must not pin a second copy of the bytes.
                chunk = b""
            elif (
                need >= _GATHER_FROM
                and not self._eof
                and len(self._buffer) < need
                and self._spent is None
                and not self._restart_pending
            ):
                # Some bytes are buffered, but fewer than ``need``: for example what a
                # decoder call gave past its count, which the ``.Z`` decoder does on
                # almost every call. On a read of at least ``_GATHER_FROM``, gather the
                # rest behind them in a list, as for a short first chunk above: the
                # join is one copy, where extending ``_buffer`` and slicing it out
                # makes two. The buffered bytes are copied once more here, and that
                # can be a whole decoded chunk (a decoder that ignores ``max_length``).
                parts = [bytes(self._buffer)]
                self._buffer.clear()
                data = self._gather(parts, need, n, pending)
                if data is not None:
                    self._pos += len(data)
                    return data
            # A decoder that raised mid-read is not fed again (see _decoding): what it
            # produced before the error is handed back, and the read after that raises.
            # An exception from the caller's source or ``on_source_read``
            # (``from_callers_source``) raises at once, before the buffered bytes.
            while True:
                if self._restart_pending:
                    self._restart_at_position()
                if len(self._buffer) >= need or self._eof or self._spent is not None:
                    break
                try:
                    self._buffer.extend(
                        self._read_decompressed_chunk(n - len(self._buffer))
                    )
                except Exception as exc:
                    if from_callers_source(exc) or not self._returns_before_spent():
                        raise
            if self._trailing_due and self._eof and 0 < len(self._buffer) <= n:
                # The last bytes, still buffered from the pass that found the end.
                self._judge_trailing_again()
            held = pending()
            if held is not None:
                raise held
        if n >= _GATHER_FROM:
            # One copy out of ``_buffer``: ``bytes(self._buffer[:n])`` makes two (the
            # slice, then the bytes), on reads that can be 16 MiB each. Both views are
            # released before ``del`` resizes ``_buffer``: the slice is a view too, and
            # under PyPy an unreleased one still holds the export until a collection.
            with memoryview(self._buffer) as view, view[:n] as head:
                data = bytes(head)
        else:
            data = bytes(self._buffer[:n])
        del self._buffer[:n]
        self._pos += len(data)
        if not data and self._end_error() is not None:
            self._raise_deferred()
        return data

    def _gather(
        self,
        parts: list[bytes],
        need: int,
        n: int,
        pending: Callable[[], BaseException | None],
    ) -> bytes | None:
        """Decode on from ``parts`` to ``need`` bytes; ``None`` leaves it to the loop.

        Returns the joined bytes, at most ``n`` of them, when the decode ran clean:
        no held raise, no restart, and something to give back. Otherwise everything
        decoded so far goes to ``_buffer``, as the buffered loop in :meth:`_read`
        would have left it, and that loop finishes the read. A decoder error raised
        on the way leaves the decoded bytes in ``_buffer`` too, for the next read.
        """
        got = sum(len(p) for p in parts)
        try:
            while (
                got < need
                and not self._eof
                and self._spent is None
                and not self._restart_pending
                and pending() is None
            ):
                more = self._read_decompressed_chunk(n - got)
                if more:
                    parts.append(more)
                    got += len(more)
                more = b""
        except BaseException as exc:
            self._stage(parts)
            # Only a decode error waits behind the bytes it gathered: an interrupt
            # (KeyboardInterrupt, SystemExit) and the caller's own exception (a stop
            # from ``on_source_read``) raise now.
            if (
                not isinstance(exc, Exception)
                or from_callers_source(exc)
                or not self._returns_before_spent()
            ):
                raise
            return None
        if not got or self._restart_pending or pending() is not None:
            self._stage(parts)
            return None
        if got > n:
            # Only the last part can go past ``n``: trim it before the join, so the
            # excess costs a copy of that part, not of the whole read.
            last = parts[-1]
            keep = len(last) - (got - n)
            self._buffer.extend(memoryview(last)[keep:])
            parts[-1] = last[:keep]
            last = b""
        data = b"".join(parts)
        parts.clear()
        return data

    def _returns_before_spent(self) -> bool:
        """Whether a read whose decoder call just raised returns its bytes first.

        The decoder's error is kept in ``_spent`` (:meth:`_decoding`), and the read
        after the buffered bytes raises it. Returning them now, rather than raising
        with them still buffered, gives a caller the same bytes before the error
        whatever its read size: the public stream repeats its first error on every
        later read, so bytes left buffered behind a raise never reach the caller. A
        source error from this stream's own feed read raises at once; one raised
        inside a decoder call (xz's resume hand-off seeks the source) is kept like
        the decoder's. An exception from the caller's source or ``on_source_read``
        (``from_callers_source``) raises at once too: the callers raise it before
        they ask this. Every error in a probe's stream raises at once
        (:func:`probe_streams`): a probe judges the source by whether its read raises.
        """
        return not self._probe and self._spent is not None and bool(self._buffer)

    def _stage(self, parts: list[bytes]) -> None:
        """Move ``parts`` into ``_buffer`` one at a time, dropping each as it goes."""
        parts.reverse()
        while parts:
            self._buffer.extend(parts.pop())

    def _raise_deferred(self) -> NoReturn:
        """Raise the decoder's deferred end-of-stream error, and keep raising it.

        The decoder has reached the end of its input, so a later read would otherwise
        return ``b""`` and a truncated stream would read as a short, clean one. Every
        later read that has no buffered bytes raises it again, and no size is
        published. A seek restarts the decoder at the read after it (:meth:`_settle`),
        which reaches the same error again at the same place.

        No frame keeps the error in a local as the raise leaves it: the callers ask
        :meth:`_end_error` without keeping the answer, and this frame drops its own,
        or the raise's traceback would hold this stream (``kept_errors``).
        """
        err = self._end_error()
        assert err is not None
        self._decoder.clear_pending_error()
        self._surplus = None
        try:
            raise err
        except BaseException as raised:
            self._spent = KeptError.of(raised)
            raise
        finally:
            del err

    def _raise_spent(self) -> NoReturn:
        """Raise the recorded error again: a fresh copy, caused by the first raise.

        Raising the stored instance would tie this stream into a cycle through the
        raise's frames (``kept_errors``), and append each raise's frames to one
        traceback that grows with every retry. A stop from ``on_source_read`` is the
        exception: it is the caller's own instance, raised with the traceback it had
        when it was kept (``KeptError.stop``), so it does not grow either.
        """
        assert self._spent is not None
        self._spent.raise_again()

    @override
    def close(self) -> None:
        # Close the decoder before dropping references, so a decoder-owned child
        # process (PPMd) is released now rather than at GC.
        if self.closed:
            return
        if self._ahead is not None:
            self._ahead.reset()
        try:
            self._decoder.close()
        finally:
            owned = self._owned_inner
            self._owned_inner = None
            try:
                if owned is not None:
                    owned.close()
            finally:
                super().close()

    def _ensure_index_built(self) -> None:
        """Add the file's own index to the seek table, once per stream.

        The index comes from the decoder's scan, or from ``initial_index`` when the
        caller passed one. Its points are marked ``from_index``, and a size it gives
        is kept as the stream's size until a decode contradicts it.
        """
        if not self._file_index or self._index_built or self._index_build_attempted:
            return
        # Marked before the scan: a scan that raises is not run again (one try per
        # stream).
        self._index_build_attempted = True
        initial = self._initial_index
        if initial is None:
            new_points, new_size = self._scan_index()
        else:
            # The scan made elsewhere, with what it emitted emitted here, in the same
            # order a scan here would (the caller's deferring block holds a raise).
            self._initial_index = None
            new_points, new_size = initial.points, initial.size
            for report in initial.reports:
                resolve_collector(self._diagnostics_collector).emit(
                    code=report.code,
                    message=report.message,
                    context=report.context,
                    logger=logger,
                )
        if new_points or new_size is not None:
            self._index_built = True
        if new_points:
            # Checked against what a decode already found, and against what it finds
            # later (_contradicts).
            self._claims = {p.compressed_offset: p for p in self._seek_points}
            self.add_seek_points([_as_index_point(p) for p in new_points])
        if self._index_dropped:
            self._index_built = False
        elif new_size is not None:
            self._size = new_size
            self._size_from_index = True

    def _scan_index(self) -> tuple[Sequence[SeekPoint], int | None]:
        # A source a failed call left elsewhere stays due: not where it stands now.
        inner_pos = self._source_due
        if inner_pos is None:
            inner_pos = self._inner.tell()
        self._source_due = inner_pos
        try:
            # Always scan from the absolute origin. Using a mid-stream last_known (from
            # progressive enrichment) as the baseline renumbers later streams'
            # decompressed offsets incorrectly. A full from-origin scan is cheap
            # (index/trailer only).
            return self._decoder.build_index(self._inner, SeekPoint(0, 0))
        finally:
            # build_index may have seeked _inner (e.g. lzip's backward trailer scan),
            # and may raise part-way: restore it either way, so the decompressor's
            # expected read position is still valid. When that raises, the next feed
            # does it (``_source_due``).
            if self._inner.tell() != inner_pos:
                self._inner.seek(inner_pos)
            self._source_due = None

    def scan_index(self) -> tuple[Sequence[SeekPoint], int | None] | None:
        """Run the decoder's whole-source index scan and return it, keeping nothing.

        ``None`` when this stream builds no index (seeking not declared, or a source
        that cannot seek). For a caller that hands the result to other streams as a
        :class:`PrebuiltIndex`; the diagnostics the scan emits go to this stream's
        collector.
        """
        if not self._file_index or not self._inner.seekable():
            return None
        return self._scan_index()

    def try_get_size(self) -> int | None:
        """The total decompressed size if cheaply available, else ``None``.

        Cheap means no data is decoded: the size is known already (a read reached the
        end, or an index scan gave it), or the decoder's index scan gives it. A scan
        that reads the payload (the BGZF walk,
        :attr:`Decoder.index_reads_whole_source`) is not cheap, so it is not run here;
        the size is then ``None`` until a seek or a read finds it.
        """
        if self._size is not None:
            return self._size
        if self.closed:
            # A closed stream does no I/O: its source may be shared and still open
            # (a single-file reader's), and a scan would move it under other streams.
            return None
        if not self._file_index or not self._inner.seekable():
            return None
        if self._decoder.index_reads_whole_source:
            return None
        with self._deferring_raises() as pending:
            self._ensure_index_built()
            held = pending()
            if held is not None:
                raise held
        return self._size

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        """Move to a position; decode nothing that the next read does not need.

        A seek only records its target when reaching it would decode: a seek back, or
        forward past the buffered output. The next read (or ``readall``) decodes to it
        first, so a seek followed by another seek, by ``close()``, or by nothing costs
        no decode. An error in the bytes between raises from that read. ``tell()``
        returns the target at once, and ``SEEK_CUR`` counts from it.

        Done at once, because they decode nothing: a seek within the buffered output,
        to the position the decoder is at, or at or past a size already known.
        ``SEEK_END`` needs the size, so finding it may decode the rest of the stream
        here, in the seek itself.
        """
        self._checkClosed()
        if not self._inner.seekable():
            raise io.UnsupportedOperation("seek")
        try:
            with self._deferring_raises() as pending:
                new_pos = resolve_seek(
                    offset, whence, pos=self.tell(), end=self._end_offset
                )
                if self._move_without_decode(new_pos):
                    self._seek_target = None
                else:
                    self._seek_target = new_pos
                held = pending()
                if held is not None:
                    raise held
        except BaseException as exc:
            # Any other error leaves the stream as it was (_end_offset settles its own).
            if is_interrupt(exc):
                self._after_failure(exc)
            raise
        self._trailing_due = self._trailing_at is not None
        return new_pos

    def _move_without_decode(self, new_pos: int) -> bool:
        """Move to ``new_pos`` if that decodes nothing; return whether it moved.

        A stream whose decoder raised (``_spent``) or was interrupted
        (``_restart_due``) never moves here: only a restart from a seek point gets it
        going again, and that waits for the next read. A restart does not clear a kept
        stop from ``on_source_read``.
        """
        if self._spent is not None or self._restart_due:
            return False
        # Within the buffer first: a seek that lands where the decoder stands must not
        # end the stream on the size. The last output byte can come before the decoder
        # reads the codec's trailer (lzip CRC32, zstd frame checksum), and the next
        # read still has to check it.
        if self._pos <= new_pos <= self._pos + len(self._buffer):
            del self._buffer[: new_pos - self._pos]
            self._pos = new_pos
            return True
        if self._at_known_end(new_pos):
            self._buffer.clear()
            self._eof = True
            self._pos = new_pos
            return True
        return False

    def _at_known_end(self, new_pos: int) -> bool:
        """Whether ``new_pos`` is at or past the size already known.

        Offset 0 never is on the word of the file's own index: a crafted index may give
        no output at all, and a read from the start decodes, whatever the index says.
        """
        return (
            self._size is not None
            and new_pos >= self._size
            and (new_pos > 0 or not self._size_from_index)
        )

    def _settle(self) -> None:
        """Decode to the target of the last seek, if no read has reached it yet.

        Raises what decoding to the target meets: a decode error in the gap, or a report
        the collector escalates. A decode error leaves the stream at the target with
        the error kept (``_spent``), so the next read raises it again and a seek
        restarts the decoder. Any other error (the source's own seek failing) keeps
        the target, and the next read tries again.
        """
        target = self._seek_target
        if target is None:
            return
        # The error the decoder kept before this settle, if it had raised: only a
        # different one, kept by a decode below, is a decode error in the gap.
        kept_before = self._spent
        with self._deferring_raises() as pending:
            try:
                self._seek_to(target)
                if self._restart_pending:
                    self._restart_at_position()
                self._seek_target = None
            except BaseException:
                self._stay_at(target, kept_before)
                raise
            held = pending()
            if held is not None:
                raise held

    def _end_offset(self) -> int:
        """Return the decompressed size; finding it may decode the rest of the stream."""
        try:
            return self._find_size()
        except BaseException as exc:
            self._after_failure(exc)
            raise

    def _find_size(self) -> int:
        """The body of :meth:`_end_offset`."""
        self._ensure_index_built()
        if self._size is None:
            if self._spent is not None:
                # This stream already raised an error (a truncation, or the decoder's
                # own): report the same error, not the generic unknown-size one below.
                self._raise_spent()
            # Building the index didn't reveal the size; scan to EOF to find it
            # without buffering all remaining data in RAM. From the last seek point
            # when it lies past the decoder: a seek whose target no read has reached
            # yet left the decoder where it was, and the bytes before the point are
            # not needed.
            last = self._seek_points[-1]
            if self._restart_due or last.decompressed_offset > self._pos + len(
                self._buffer
            ):
                self._reset_to_seek_point(last)
            self._pos += len(self._buffer)
            self._buffer.clear()
            while True:
                if self._restart_pending:
                    # The end this decoder would reach is the index's: start over.
                    self._restart_from_decoded_point()
                if self._eof:
                    break
                data = self._read_decompressed_chunk(_SEEK_OUTPUT_CHUNK)
                self._pos += len(data)
            # Truncated streams must not publish a clean complete size; surface
            # the deferred fault instead of asserting or treating the prefix as
            # the full stream.
            if self._end_error() is not None:
                self._raise_deferred()
            if self._size is None:
                raise TruncatedError(
                    "Cannot seek to end: decompressed size is unknown "
                    "(stream ended incompletely)"
                )
        return self._size

    def _seek_to(self, new_pos: int) -> int:
        """Decode to ``new_pos``: the seek :meth:`_settle` runs for :meth:`seek`."""
        if (
            new_pos > self._pos + len(self._buffer)
            and new_pos > self._seek_points[-1].decompressed_offset
        ):
            self._ensure_index_built()

        if not self._pos <= new_pos <= self._pos + len(self._buffer):
            self._find_point_for(new_pos)

        restarted = self._spent is not None or self._restart_due
        if restarted:
            # The decoder raised, at the end of a truncated input or mid-stream, or was
            # interrupted, so no position is reachable from where it stands: restart
            # from the nearest seek point, and let the decode below reach new_pos, or
            # the error again. The size short-circuit below cannot turn this back into a
            # clean end: a decode that raised never publishes a size (readall and
            # SEEK_END raise first), so a size here came from an index scan, and a seek
            # past the size the index claims is at the end. A seek to the size itself
            # decodes to it, as a seek in place would, so the next read still reaches
            # the trailer check after the last output byte (lzip CRC32, zstd frame
            # checksum) that may be what raised.
            self._reset_to_seek_point(self._find_best_seek_point(new_pos))

        if new_pos == self._pos:
            # Kept before the size check only so this path orders the two as
            # _move_without_decode does; that method already answers every in-place
            # seek on a stream that has not raised, so no trailer case reaches here.
            return self._pos

        if self._at_known_end(new_pos) and not (restarted and new_pos == self._size):
            self._buffer.clear()
            self._eof = True
            self._pos = new_pos
            return self._pos

        if new_pos < self._pos:
            self._reset_to_seek_point(self._find_best_seek_point(new_pos))
        elif new_pos <= self._pos + len(self._buffer):
            del self._buffer[: new_pos - self._pos]
            self._pos = new_pos
            return self._pos
        else:
            best = self._find_best_seek_point(new_pos)
            if best.decompressed_offset > self._pos:
                self._reset_to_seek_point(best)
            else:
                self._pos += len(self._buffer)
                self._buffer.clear()

        return self._skip_to(new_pos)

    def _skip_to(self, new_pos: int) -> int:
        """Decode forward from ``_pos``, with nothing buffered, to ``new_pos``."""
        assert not self._buffer
        if self._pos == new_pos:
            return self._pos

        while not self._eof:
            if self._restart_pending:
                # The index was dropped under this decode: go on from a decoded point.
                self._restart_from_decoded_point()
                continue
            decompressed = self._read_decompressed_chunk(_SEEK_OUTPUT_CHUNK)
            if self._pos + len(decompressed) >= new_pos:
                self._buffer.extend(decompressed[new_pos - self._pos :])
                self._pos = new_pos
                return self._pos
            self._pos += len(decompressed)

        self._pos = new_pos
        return self._pos

    @override
    def tell(self, /) -> int:
        self._checkClosed()
        target = self._seek_target
        return self._pos if target is None else target


# How far back from the end of the file the xz and lzip index scans look for the end
# of the data when the file does not end with it. The same bound as the TAR trailing
# scan: enough for any padding or appended signature seen in practice. Past it the
# index is reported unreadable (SEEK_INDEX_DEGRADED) and reads decode sequentially.
TRAILING_DATA_SEARCH = 1 << 20
# How many candidate ends those scans check before giving up the same way. Real
# appended data holds few: xz's two-byte footer magic turns up once every 64 KiB of
# random bytes, and lzip tries a few ends per run of zeros, however long the run. A tail
# crafted to be all candidates would otherwise cost a Python check per few bytes on
# every open.
TRAILING_DATA_CANDIDATES = 4096


def near_stream_magic(data: bytes, magic: bytes | Sequence[Container[int]]) -> bool:
    """Whether ``data``, the bytes after a complete stream, start like a damaged stream.

    The rule is lzip's: ``lzip`` refuses a file whose trailing data has two or three of
    the four ``LZIP`` magic bytes in place, as a "corrupt header in multimember file"
    (its ``--loose-trailing`` option turns that off). Here it is stated for a magic of
    any length: the first ``len(magic)`` bytes of ``data`` hold the magic's byte in at
    least half of the positions, and not in all of them. One rule serves every codec
    whose magic tells a further stream from appended bytes (xz, lzip, zstd, LZ4,
    bzip2), so they cannot disagree on what a damaged stream is.

    One damaged byte, or a few flipped bits in one byte, leaves a 4-byte magic three
    matches and xz's 6-byte one five, so the damage the rule exists for is always
    caught. Random appended bytes match a 4-byte magic about once in 11 000 tails,
    zstd's and LZ4's skippable-frame magic (16 values for its first byte) about once in
    1 300, and xz's magic about once in 850 000. A codec is judged against each magic
    it accepts after a stream, so its rate is the sum: about once in 1 160 tails for
    zstd (a frame or a skippable frame) and once in 1 050 for LZ4 (a frame, a legacy
    stream or a skippable frame). A tail shorter than the magic does not match:
    ``lzip`` also refuses a few bytes that begin like its magic, but a tail that short
    holds too little to tell damage from appended bytes, so it is reported as trailing
    data like any other.

    archivey has no option like lzip's ``--loose-trailing``. A file whose appended
    bytes match by chance fails to read past its last stream, with nothing a caller
    can set to get the rest of the data. Damage is not a policy choice in this
    layer: a damaged last footer also raises with no option.

    ``magic`` is the magic's bytes, or the bytes each position may hold (bzip2's
    block-size digit, zstd's skippable-frame range). A ``data`` that starts with the
    whole magic is a stream, not a near match.
    """
    if len(data) < len(magic):
        return False
    if isinstance(magic, bytes):
        matches = sum(a == b for a, b in zip(data, magic))
    else:
        matches = sum(byte in allowed for byte, allowed in zip(data, magic))
    return len(magic) <= 2 * matches < 2 * len(magic)


def damaged_stream_error(offset: int | None = None) -> CorruptionError:
    """The error for bytes after a stream that :func:`near_stream_magic` matches.

    ``offset`` is where the damaged stream starts in the file: the caller adds the
    source's origin (``StreamConfig.source_origin``). The xz and lzip decoders and their
    index searches know it and pass it. ``FramedDecoder`` (zstd, LZ4,
    bzip2) does not: it sees only the bytes it is fed, and only the
    ``DecompressorStream`` that feeds it knows their source offset. Its error still
    names the archive, member and format, from the error context.
    """
    where = "" if offset is None else f" at offset {offset}"
    return CorruptionError(
        f"Damaged stream header{where}: the bytes after a complete stream hold at "
        "least half of the stream magic, so a further stream starts there and is damaged"
    )


def report_trailing_data(
    collector: DiagnosticCollector | None,
    codec_name: str,
    offset: int,
    *,
    again: bool = False,
) -> None:
    """Report non-zero bytes at compressed ``offset``, past the end of a codec's data.
    ``again``: this stream reported them before, so only the policy is asked.

    ``offset`` counts from the file's first byte: the caller adds the source's origin
    (``StreamConfig.source_origin``).

    Shared by :class:`DecompressorStream` and the accelerator wrappers that find the
    same thing another way, so every path says it identically.
    """
    collector = resolve_collector(collector)
    code = DiagnosticCode.ARCHIVE_TRAILING_DATA
    message = (
        f"The {codec_name} stream ends before the file does: bytes that are not "
        f"part of it start at compressed offset {offset}. The data was read in "
        "full; the bytes after it were not decoded (something may have been "
        "appended to the file)."
    )
    context = ArchiveEofContext(
        format=codec_name,
        expected_marker="end_of_stream",
        expected_bytes=0,
        observed_bytes=offset,
        observed_kind="nonzero",
    )
    if again:
        collector.escalate_only(code=code, message=message, context=context)
    else:
        collector.emit(code=code, message=message, context=context, logger=logger)


_CODECS_PACKAGE = "archivey.internal.streams.codecs."


def release_decoder(decoder: object) -> None:
    """Give back the child process ``decoder`` holds now, and end it now when it is an
    in-process liblzma decoder (``native_memory.end_lzma_decoder``).

    For a native decoder, or a codec-layer wrapper of one, that its owner is done with
    while it goes on: CPython frees a dropped child proxy at once and its finalizer
    gives the child back then, but PyPy frees it at a later collection, and the child
    stays leased until that runs. A wrapper (the lz4 picker, the clamped Alone header)
    is looked through as :func:`release_decoder_children` does.
    """
    if getattr(type(decoder), "holds_decoder_child", False):
        cast(Any, decoder).close()
    elif type(decoder) is lzma.LZMADecompressor:
        end_lzma_decoder(decoder)
    elif type(decoder).__module__.startswith(_CODECS_PACKAGE):
        release_decoder_children(decoder)


def release_decoder_children(holder: object, depth: int = 3) -> None:
    """Give back every decoder process ``holder`` holds now, not when GC frees it.

    A decoder keeps its native object in an attribute, sometimes inside a small helper
    of its own (the xz and lzip state, the clamped Alone header, the lz4 picker), so
    this looks through the attributes of codec-layer helpers a few levels down for a
    child proxy (``holds_decoder_child``, codecs/isolated.py). An archive reader can
    sit in a reference cycle, and without this its decoders' child processes would
    stay leased until the cycle collector ran. It also ends the in-process liblzma
    decoders it finds, and lets go of the ``bz2`` ones, which nothing can end, by
    setting the attribute that holds them to ``None``. Both matter on PyPy only
    (``native_memory``). So ``holder`` must not decode after this.
    """
    for name, value in list(getattr(holder, "__dict__", {}).items()):
        if getattr(type(value), "holds_decoder_child", False):
            value.close()
        elif type(value) is lzma.LZMADecompressor:
            end_lzma_decoder(value)
        elif type(value) is bz2.BZ2Decompressor:
            setattr(holder, name, None)
        elif (
            depth > 0
            and type(value).__module__.startswith(_CODECS_PACKAGE)
            and not isinstance(value, io.IOBase)
        ):
            release_decoder_children(value, depth - 1)


def retire_decoder_children(stream: object) -> None:
    """Tell every decoder under ``stream`` that its member failed a check (see
    :meth:`BaseDecoder.spoil_child`), looking through the wrappers' ``_inner``, a
    slice's ``_stream`` (a solid member's is its folder), a buffered reader's ``raw``
    and the inputs a stream names in ``decoder_layers_below`` (a BCJ2 folder has four):
    a 7z coder chain stacks one decoder on another, and a solid folder's decoder serves
    all its members. The whole tree is walked, however many coders the archive
    declares; ``seen`` stops a cycle."""
    pending: list[object] = [stream]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, DecompressorStream):
            spoil = getattr(current._decoder, "spoil_child", None)
            if spoil is not None:
                spoil()
        pending.extend(_layers_below(current))


def _layers_below(stream: object) -> list[object]:
    """The streams directly under ``stream`` that :func:`retire_decoder_children` walks."""
    named = getattr(stream, "decoder_layers_below", None)
    if named is not None:
        return list(named())
    if isinstance(stream, io.BufferedReader):
        # A filter coder reads the coder below it through one (``ensure_bufferedio``).
        try:
            return [stream.raw]
        except ValueError:  # detached
            return []
    for name in ("_inner", "_stream"):
        below = getattr(stream, name, None)
        if below is not None:
            return [below]
    return []
