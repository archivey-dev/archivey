"""bzip2: the codec, and the checks it adds around rapidgzip's bzip2 decoder (empty
results, stream gaps, resume points).
"""

from __future__ import annotations

import io
import itertools
import os
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, BinaryIO

from archivey.config import INDEXED_BZIP2_AUTO_MIN_COMPRESSED_SIZE, ProcessIsolation
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    DiagnosticRaisedError,
    PackageNotInstalledError,
    TruncatedError,
    exception_detail,
)
from archivey.formats import Decompressor
from archivey.internal.config import (
    AcceleratorMode,
    StreamConfig,
)
from archivey.internal.cpus import usable_cpus
from archivey.internal.dataclass_copy import copy_with
from archivey.internal.excluded_libraries import LibrariesOff
from archivey.internal.overrides import override
from archivey.internal.streams.archive_stream import (
    ExceptionTranslator,
    RewindWarning,
)
from archivey.internal.streams.block_ahead import BlockFinder, block_jobs
from archivey.internal.streams.callers_source import from_callers_source
from archivey.internal.streams.codecs import deps, speedups
from archivey.internal.streams.codecs.base import (
    BZIP2_HEADER,
    Codec,
    CodecParams,
    CodecSource,
    StreamCodec,
)
from archivey.internal.streams.codecs.bzip2_ahead import Bzip2BlockFinder
from archivey.internal.streams.codecs.bzip2_blocks import (
    Bzip2BlockDecompressor,
    Bzip2BlockStart,
    rotate_combined,
)
from archivey.internal.streams.codecs.framed_decoder import (
    BlockState,
    StreamStart,
    stream_magic,
)
from archivey.internal.streams.codecs.natives import bz2_decompressor
from archivey.internal.streams.codecs.rapidgzip_child import (
    crashed_on_data,
    rapidgzip_child_unavailable_reason,
    reported_by_child,
)
from archivey.internal.streams.codecs.rapidgzip_select import (
    _SEQUENTIAL_PLATFORM,
    _bound_rapidgzip_source,
    _open_rapidgzip,
    _rapidgzip_present,
    _rapidgzip_unused_reason,
    _refuse_forward_only_accelerator,
    _require_rapidgzip_child,
    _StdlibSeekContract,
    _translate_rapidgzip_shared,
    _warn_child_fallback,
    rapidgzip_requirement,
)
from archivey.internal.streams.codecs.script_payload import check_bzip2
from archivey.internal.streams.codecs.stdlib_takeover import (
    _accelerator_backstop_source,
    _EndCheckStream,
    _seek_reached_end,
    _SourceViews,
    _StdlibOnAcceleratorError,
)
from archivey.internal.streams.decompressor_stream import (
    SeekPoint,
    input_after_end_error,
    near_stream_magic,
    report_trailing_data,
    truncated_message,
)
from archivey.internal.streams.streamtools.slice import file_region
from archivey.types import (
    ArchiveFormat,
    MagicSignature,
    MissingComponent,
    StreamFormat,
)

if TYPE_CHECKING:
    from archivey.config import ArchiveyConfig


def _bzip2_wanted(config: StreamConfig, *, available: bool) -> bool:
    """Resolve ``use_indexed_bzip2`` including the ``AUTO`` size gate
    (:data:`~archivey.config.INDEXED_BZIP2_AUTO_MIN_COMPRESSED_SIZE`), before asking
    whether a child process can run the decoder. ``process_isolation=NONE`` never
    uses it: rapidgzip runs only in a child process."""
    if config.process_isolation is ProcessIsolation.NONE:
        return False
    return config.use_indexed_bzip2.enabled_for(
        seekable=config.seekable or _bzip2_sequential_read_pays(config),
        available=available,
        input_size=config.compressed_input_size,
        min_size=INDEXED_BZIP2_AUTO_MIN_COMPRESSED_SIZE,
    )


def _bzip2_sequential_read_pays(config: StreamConfig) -> bool:
    """Whether ``AUTO`` takes a bzip2 read with no declared seek demand through rapidgzip.

    rapidgzip decodes bzip2 blocks in parallel, and the standard library decodes them
    one after the other. Measured on Linux, 4 cores, text that compresses about 7:1, a
    full read under ``ON`` took 0.62 of the standard library's time at 0.6 MiB
    compressed and 0.40 at 2.3 MiB; on 2 cores 0.86 and 0.63. On one core it was
    slower (1.24 and 1.05), so a single usable CPU keeps the standard library.

    Only on Linux and macOS (the platforms where the DEFLATE rule was measured to pay,
    ``_SEQUENTIAL_PLATFORM``), for a source that can seek, at or above the same size
    gate as declared seeking
    (:data:`~archivey.config.INDEXED_BZIP2_AUTO_MIN_COMPRESSED_SIZE`), and only for a
    file on disk (``source_is_file``). rapidgzip reads its bzip2 input about twice (2.5
    times a 3 MiB ``.tar.bz2``, against 1.3 for the standard library, detection
    included): from the page cache that costs nothing, but a caller's stream, remote
    above all, would serve it all twice.
    """
    if not (_sequential_gates_pass(config) and config.source_is_file):
        return False
    return usable_cpus() >= 2


def _sequential_gates_pass(config: StreamConfig) -> bool:
    """The gates of :func:`_bzip2_sequential_read_pays` that read only the config: an
    ``AUTO`` read with no seek demand, the platform, a source that can seek, and the
    size."""
    if (
        config.use_indexed_bzip2 is not AcceleratorMode.AUTO
        or config.seekable
        or not (_SEQUENTIAL_PLATFORM and config.source_seekable)
    ):
        return False
    size = config.compressed_input_size
    return size is not None and size >= INDEXED_BZIP2_AUTO_MIN_COMPRESSED_SIZE


def _bzip2_auto_without_child(config: StreamConfig) -> str | None:
    """Why an ``AUTO`` bzip2 open that wants rapidgzip cannot have it here (no child
    process can run it: :func:`rapidgzip_child_unavailable_reason`), or ``None``."""
    if config.use_indexed_bzip2 is not AcceleratorMode.AUTO:
        return None
    if not _bzip2_wanted(config, available=_rapidgzip_present(config)):
        return None
    return rapidgzip_child_unavailable_reason()


def _bzip2_uses_accelerator(config: StreamConfig) -> bool:
    """Whether bzip2 opens through rapidgzip for this config.

    rapidgzip's bzip2 decoder runs in a child process, as the DEFLATE family's does
    (:func:`_open_rapidgzip`), so this process never imports rapidgzip. ``AUTO`` stays
    on the standard library where no child process can run it, and falls back to it
    when a child cannot be started at open. This is a query: the warning for the first
    case is logged by :meth:`Bzip2Codec.open`.
    """
    available = _rapidgzip_present(config)
    if not available or not _bzip2_wanted(config, available=available):
        return False
    return _bzip2_auto_without_child(config) is None


# What may start a further stream after one ends, so a concatenated file reads whole.
# ``base.BZIP2_HEADER`` must accept the same bytes: the end handover and the layout walk
# rely on the two agreeing.
_BZIP2_MAGIC = (b"B", b"Z", b"h", b"123456789")
_BZIP2_STREAMS = stream_magic(_BZIP2_MAGIC)
# The bytes a stream header takes, one per ``_BZIP2_MAGIC`` position.
_BZIP2_HEADER_LEN = len(_BZIP2_MAGIC)


# Nothing starts a further stream: what follows the first one is past the data.
_NO_FURTHER_STREAM = stream_magic()


class _Bzip2EmptyStreamCheck(_EndCheckStream):
    """Hand a silent empty result from rapidgzip's bzip2 decoder to the stdlib engine.

    The bundled bzip2 decoder ends the stream with no output and no error when the input is
    not bzip2 at all: forty thousand zero bytes, a zero-byte file and a bare ``BZh9`` read as
    an empty stream. Its ``size()``, ``tell_compressed()`` and block offsets read the same
    for that garbage as for a valid empty stream, so nothing the accelerator reports can
    tell them apart.

    The stdlib path raises on the same inputs, and an accelerator must not change whether a
    corrupt source raises. So the first read that comes back empty, before any byte was
    delivered, retargets the stream at ``bz2`` over a fresh view of the source. That engine
    raises the translated error for garbage and reads a genuinely empty stream (one or more
    header-plus-end-of-stream records) as ``b""``. The fallback costs nothing on a stream
    with content: the first non-empty read disarms the check. It costs at most one stdlib
    decode of an input that produced nothing, which for a valid stream is a few bytes per
    concatenated empty record.

    A caller ``seek`` that lands away from offset 0 before the first read disarms the
    check, as it does for the takeover's ``empty_to_stdlib``: the stream has shown it
    has content there. That cannot hide garbage. For input it reads as empty, the
    decoder clamps every seek to 0 (measured on rapidgzip 0.16: ``seek(100)`` over
    40 000 zero bytes returns 0), so the check stays armed, and that seek, landing short
    of its target at the decoder's end, falls back there: the error arrives at the seek,
    as it would at a read.

    The decoder also skips what it cannot read between blocks. It finds blocks by their
    magic, so junk between a stream header at the start of the file and the first block,
    a stream whose header is damaged, or one whose block and end-of-stream magics are
    both damaged is passed over with no error, and the output goes on with the next
    block it recognises: measured on rapidgzip 0.16, ``BZh9`` and forty zero bytes
    before a stream read as that stream, and three streams with two bytes flipped in the
    second read as the first and the third. The combined CRC check below does not see
    it, since nothing of the skipped region is in the index. Before a read returns,
    :class:`_Bzip2Layout` checks the index built so far: each stream starts where the
    one before it ended, after nothing but empty streams, which the standard library
    also reads. At the first place that does not hold, the read stops, and the standard
    library takes over there and gives the verdict, as with the accelerator off. The
    index is fetched again only when a read ends past the entries already walked and the
    decoder has read further into the source. Each fetch copies rapidgzip's whole index,
    so the cost grows with the square of the block count (``dev-docs/formats/bzip2.md``
    §2.3).

    At the end, the decoder can also stop short: it leaves a cut or damaged stream
    right after the last one alone, where the standard library decodes it and raises.
    So when another stream header follows the last stream, with nothing but empty
    streams before it, the standard library takes over at the end and gives the
    verdict. After zero bytes, both engines stop: what follows them is trailing data, a
    valid stream too. A container coder's data is one stream
    (``CodecParams.single_stream``): a further stream is trailing data there, as with
    the accelerator off, and where the decoder read on into one, the read hands over at
    its start (:class:`_Bzip2Layout`). When the coder's input must end with its stream
    (``StreamConfig.refuse_input_after_end``), any byte after it is refused at the end
    (:meth:`_refuse_input_after_end`).

    A seek gets the same verdicts as a read. A seek past a skipped region hands over
    at it, and a seek that reaches the decoder's end runs the end check, or, when the
    decoder read the stream as empty, the first-empty fallback. The standard library
    then seeks, and raises where it does with the accelerator off, so a caller sizing
    the stream with ``seek(0, SEEK_END)`` gets the error rather than a wrong size.
    """

    # Side-effecting read() (first-empty fallback); disable passthrough so readinto does
    # not skip it.
    readinto_passthrough = False

    def __init__(
        self,
        inner: BinaryIO,
        *,
        views: _SourceViews,
        config: StreamConfig,
        single_stream: bool,
        open_stdlib: Callable[[CodecSource], BinaryIO],
    ) -> None:
        super().__init__(inner)
        self._views = views
        self._config = config
        # The standard library's decode of a source (``Bzip2Codec.open_framed``). It
        # must use the same ``single_stream`` as this check: every engine that decodes
        # a coder's data, the fallbacks too, must agree on what follows its stream
        # (DR-5).
        self._open_stdlib = open_stdlib
        # A container coder's data is one stream (CodecParams.single_stream): a stream
        # after it is not decoded at the end, as the standard library would not.
        self._single_stream = single_stream
        self._armed = True
        # The accelerator is still the decoder, and has not reached the end yet.
        self._end_unchecked = True
        # Where the trailing data starts, once reported, and the output position of a
        # seek since then: a read on from there to the end asks the policy again.
        self._trailing_at: int | None = None
        self._rewound_to: int | None = None
        self._layout = _Bzip2Layout(single_stream=single_stream)
        # The decoder's compressed position when the layout was last checked.
        self._layout_checked_at: int | None = None

    @override
    def _read(self, size: int, /) -> bytes:
        self._checkClosed()
        if size == 0:
            return b""  # an explicit read(0) is not EOF; it must not trip the check
        takeover = self._takeover()
        before = takeover.position if takeover is not None else 0
        data = self._inner.read(size)
        try:
            return self._after_read(takeover, before, data, size)
        except BaseException as exc:
            # The bytes this read took are not returned. After a verdict on the data
            # they stay lost. Otherwise (the source, memory, Ctrl-C, and the strict
            # policy, which stops one read) the decoder goes back to where it was, and a
            # retry reads them again. If the standard library took over in this read and
            # its stream made the first report, this seek makes it ask the policy once
            # more, so the retry can stop too; the one after it gets the bytes.
            if takeover is not None and (
                isinstance(exc, DiagnosticRaisedError)
                or not isinstance(exc, ArchiveyError)
            ):
                try:
                    takeover.seek(before)
                except Exception:  # noqa: BLE001, S110 - the read's error is raised
                    pass
            raise

    def _after_read(
        self,
        takeover: _StdlibOnAcceleratorError | None,
        before: int,
        data: bytes,
        size: int,
    ) -> bytes:
        """What a read of ``size`` returns, once the checks that ``data``, read from
        output position ``before``, calls for have run."""
        if takeover is not None:
            data = self._stop_at_layout_gap(takeover, before, data, size)
        if not self._armed:
            if self._end_unchecked and (not data or size < 0) and self._check_end():
                data += self._inner.read(size)
            elif (
                self._rewound_to is not None
                # After a takeover the standard library judges the end of each pass.
                and self._takeover() is not None
                and (not data or size < 0)
                and before + len(data) > self._rewound_to
                and not self._dropping
            ):
                self._report_trailing(again=True)
            return data
        self._armed = False
        if data:
            if size < 0 and self._check_end():
                data += self._inner.read(size)
            return data
        self._fall_back_to_stdlib()
        return self._inner.read(size)

    def _takeover(self) -> _StdlibOnAcceleratorError | None:
        """The takeover stream while the accelerator is still the decoder, else ``None``."""
        inner = self._inner
        if isinstance(inner, _StdlibOnAcceleratorError) and not inner.switched:
            return inner
        return None

    def _stop_at_layout_gap(
        self, takeover: _StdlibOnAcceleratorError, before: int, data: bytes, size: int
    ) -> bytes:
        """``data``, read from output position ``before``, cut where the decoder skipped
        part of the source; the standard library takes over from there.

        An empty read is checked too: after a seek to or past the end of the output, the
        read comes back empty, and a skipped region before that position is only found
        here. A gap right at the end of a non-empty read is left to the next read."""
        end = before + len(data)
        gap = self._layout_gap(end, bool(data))
        if gap is None or gap > end or (gap == end and data):
            return data
        # A seek can have landed past the skipped region already; then nothing from
        # this read is kept, and the standard library decodes up to ``before``.
        kept = data[: max(0, gap - before)]
        takeover.switch_to_stdlib(before + len(kept))
        if kept and size >= 0:
            return kept
        return kept + self._inner.read(size)

    def _layout_gap(self, end: int, nonempty: bool) -> int | None:
        """Where in the output the decoder's index first skips part of the source, or
        ``None``, as far as a read ending at output offset ``end`` needs to know.

        The index lists entries in source order, and their output offsets never go
        down, so an entry not walked yet cannot be at an output offset below the
        highest one walked (``covered``). A read that ends below it, or at it with
        output (a gap at the end of a read is the next read's), needs no new entries.
        Otherwise the index is asked again, and only when the decoder has read further
        into the source, which holds the fetches to one per batch of blocks the decoder
        reads ahead. The ``covered`` test saves a fetch only for a read that stays
        below the entries already walked, such as a repeat read after a backward seek;
        a forward read usually ends past ``covered``, which lags the output by up to a
        block. Each fetch copies the whole index; the walk itself takes only the new
        entries (:meth:`_Bzip2Layout.first_gap`)."""
        layout = self._layout
        if layout.gap is None and (
            end < layout.covered or (nonempty and end == layout.covered)
        ):
            return None
        accelerator = self._accelerator()
        position = getattr(accelerator, "compressed_position", lambda: None)()
        if position is not None and position == self._layout_checked_at:
            return self._layout.gap
        offsets = getattr(accelerator, "available_block_offsets", dict)()
        gap = self._layout.first_gap(offsets, self._views.view)
        # Only once the walk returned: a walk that raised checked nothing.
        self._layout_checked_at = position
        return gap

    def _accelerator(self) -> BinaryIO | None:
        """The accelerator, while it is still the decoder; ``None`` after a takeover,
        where the standard library checks the end itself. After this class's own
        fallback it is the standard library's stream, which has neither probe, and the
        end check is already off."""
        inner = self._inner
        if isinstance(inner, _StdlibOnAcceleratorError):
            return inner.accelerator
        return inner

    def _check_end(self) -> bool:
        """Check the combined CRCs, then what follows the last stream. Return whether
        the standard library took over at the end to decode a further stream."""
        self._end_unchecked = False
        inner = self._inner
        try:
            first_end = self._check_combined_crcs()
            if self._config.refuse_input_after_end:
                self._refuse_input_after_end(first_end)
            return self._check_trailing_data()
        except ArchiveyError:
            raise  # a verdict, or the standard library's own after a handover
        except BaseException:
            # No verdict (the source, memory, Ctrl-C): the read that met the end seeks
            # back to where it started, so the check stays armed for the retry.
            if self._inner is inner and not getattr(inner, "switched", False):
                self._end_unchecked = True
            raise

    def _refuse_input_after_end(self, first_end: int | None) -> None:
        """Raise when any byte, a zero too, follows the first stream.

        ``StreamConfig.refuse_input_after_end`` (a ZIP member, a 7z coder), as the
        standard library path refuses it. ``first_end`` is where the first end-of-stream
        marker ends, from :meth:`_check_combined_crcs`; without an index, the decoder's
        compressed position. The accelerator reads a second stream as data, so the check is from
        the first stream's end, not the last one's.
        """
        if first_end is None:
            position = getattr(self._accelerator(), "compressed_position", None)
            first_end = position() if position is not None else None
        if first_end is None:
            return
        with self._views.view() as view:
            view.seek(first_end)
            if view.read(1):
                raise input_after_end_error("bzip2")

    def _check_combined_crcs(self) -> int | None:
        """Check each stream's combined CRC, which the accelerator does not.

        rapidgzip's bzip2 decoder checks every block's CRC against its data, but not the
        stream's combined CRC in the end-of-stream marker, and that is the one check
        that covers the sequence of blocks: a stream with a whole block cut out reads
        short with no error. The combined CRC is built from the block CRCs, each stored
        in its block's header, so the decoder's index (where every block and every
        end-of-stream marker starts) and 80 bits of the source at each of those places
        are enough to check it, without decoding anything again.

        Returns the byte offset where the first stream's end-of-stream marker ends, or
        ``None`` when there is no index or no marker in it.
        """
        offsets_fn = getattr(self._accelerator(), "block_offsets", None)
        offsets = offsets_fn() if offsets_fn is not None else None
        if not offsets:
            return None
        first_end: int | None = None
        with self._views.view() as view:
            combined = 0
            stream_end = -1
            for bit in sorted(offsets):
                if bit == stream_end:
                    # The byte-aligned end of the last end-of-stream marker. What
                    # follows is the next stream's header, or trailing bytes (which
                    # _check_trailing_data reports), and neither is checked here.
                    continue
                marker = _bzip2_marker_at(view, bit)
                if marker is None:
                    continue
                magic, crc = marker
                if magic == _BZIP2_BLOCK_MAGIC:
                    combined = ((combined << 1) | (combined >> 31)) & 0xFFFFFFFF
                    combined ^= crc
                elif magic == _BZIP2_EOS_MAGIC:
                    if crc != combined:
                        raise CorruptionError(
                            "bzip2 stream is corrupt: the combined CRC in the "
                            f"end-of-stream marker at bit {bit} is {crc:#010x}, but "
                            f"the stream's blocks combine to {combined:#010x}"
                        )
                    combined = 0
                    stream_end = -(-(bit + 80) // 8) * 8
                    if first_end is None:
                        first_end = stream_end // 8
        return first_end

    def _check_trailing_data(self) -> bool:
        """Find the first byte after the last stream that is neither part of an empty
        stream nor zero padding that runs to the end of the source. The accelerator
        skips such bytes. Report it, or, when a stream header starts there with no zero
        bytes before it, hand the read to the standard library.

        rapidgzip's bzip2 decoder reads empty streams after the last stream with data,
        but does not count them in its compressed position: after the last read, that
        position is the end of the last stream that produced data (see
        ``compressed_position``). It stops at zero bytes and at junk, with a warning on
        stderr and no exception. The bytes from there to the end of the source are read
        (a fresh view, so the decoder's cursor does not move) by
        :meth:`_first_trailing_byte`, which accepts what the standard-library path
        accepts. Where a stream header or a damaged one follows with no zeros before
        it, or a run of zeros shorter than the magic starts a damaged one, the standard
        library decodes that stream or raises on it, and the decoder here stopped
        before it, so the standard library takes over at the end and decides (class
        docstring). For a container coder's single stream the standard library would not
        read a further stream either, so that stream is reported as trailing bytes
        instead. Return whether the standard library took over.
        """
        end = getattr(self._accelerator(), "compressed_position", lambda: None)()
        if end is None:
            return False
        found = self._first_trailing_byte(end)
        if found is None:
            return False
        offset, starts_stream = found
        takeover = self._takeover()
        if starts_stream and takeover is not None and not self._single_stream:
            takeover.switch_to_stdlib()
            return True
        if self._config.report_trailing_data:
            self._trailing_at = self._config.source_origin + offset
            self._report_trailing()
        return False

    def _report_trailing(self, *, again: bool = False) -> None:
        if self._trailing_at is not None:
            self._rewound_to = None
            report_trailing_data(
                self._config.collector, "bzip2", self._trailing_at, again=again
            )

    def _first_trailing_byte(self, end: int) -> tuple[int, bool] | None:
        """The offset of the first byte from ``end`` that is not part of a run of empty
        streams right after ``end`` and not a zero, and whether the standard library
        decodes or refuses what starts there; ``None`` when there is no such byte.

        The standard-library path accepts the same: empty streams, as part of the
        data, then zeros, as padding only when nothing follows them. With no zero
        before it, a stream header (``BZh`` and a block-size digit) or a damaged one
        (:func:`near_stream_magic`) goes to the standard library. After zeros, the
        first non-zero byte is reported, as for any bytes after zero padding, unless
        the zeros are fewer than the magic and start a damaged one with the bytes after
        them: the standard library refuses that too (``FramedDecoder``)."""
        with self._views.view() as view:
            view.seek(end)
            # ``held`` is what the previous chunk left undecided: at most a magic's
            # length of zeros, then the start of an empty stream or a header that the
            # chunk cut. ``offset`` is the source offset of ``data[0]``.
            offset = end
            held = b""
            padded = False
            while True:
                chunk = view.read(_TRAILING_SCAN_CHUNK)
                data = held + chunk
                if not padded:
                    skipped = _run_end(_EMPTY_BZIP2_STREAM_RUN, data)
                    rest = data[skipped:]
                    if rest[:1] != b"\x00":
                        # A short ``rest`` that could begin an empty stream, or is
                        # shorter than a stream header, waits for the next chunk. An
                        # empty ``chunk`` means the end of the source: ``rest`` cannot
                        # become a whole stream, so it is reported.
                        short = len(rest) < _BZIP2_HEADER_LEN
                        if chunk and (short or _starts_empty_bzip2_stream(rest)):
                            held = rest
                            offset += skipped
                            continue
                        if not rest:
                            return None
                        header = BZIP2_HEADER.match(rest) is not None
                        damaged = near_stream_magic(rest, _BZIP2_MAGIC)
                        return offset + skipped, header or damaged
                    padded = True
                    offset += skipped
                    data = rest
                # ``data`` starts with the zeros after the last stream, or with no more
                # than a magic's length of them kept from the chunk before.
                zeros = _run_end(_ZERO_RUN, data)
                width = len(_BZIP2_MAGIC)
                if zeros < len(data):
                    # A run shorter than the magic can hold a damaged magic's first
                    # bytes, as in ``FramedDecoder``: it waits for a magic's length.
                    if chunk and zeros < width and len(data) < width:
                        held = data
                        continue
                    damaged = zeros < width and near_stream_magic(data, _BZIP2_MAGIC)
                    return offset + zeros, damaged
                if not chunk:
                    return None
                keep = min(zeros, width)
                held = data[zeros - keep :]
                offset += zeros - keep

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        result = super().seek(offset, whence)
        if result != 0:
            self._armed = False
        self._rewound_to = None if self._trailing_at is None else result
        if _seek_reached_end(offset, whence, result):
            # The seek reached the decoder's end, which can be short or wrong: settle
            # it before a position is handed out, as a read at the end would.
            if self._settle_end_for_seek(result):
                # The standard library holds the stream now; it seeks to the real
                # place, or raises as it does with the accelerator off.
                return super().seek(offset, whence)
        else:
            takeover = self._takeover()
            if takeover is not None and self._hand_over_at_layout_gap(takeover, result):
                return super().seek(offset, whence)
        return result

    def _settle_end_for_seek(self, position: int) -> bool:
        """Run the checks a read at the decoder's end runs, for a seek that reached it
        at output ``position``; return whether the standard library took over.

        An armed check means the decoder read the stream as empty: the standard library
        decides, as on the first read. Otherwise a skipped region before ``position``
        hands over at it, then the end check runs (combined CRCs, and what follows the
        last stream)."""
        if self._armed:
            self._fall_back_to_stdlib()
            return True
        takeover = self._takeover()
        if takeover is None:
            return False
        if self._hand_over_at_layout_gap(takeover, position):
            return True
        return self._end_unchecked and self._check_end()

    def _hand_over_at_layout_gap(
        self, takeover: _StdlibOnAcceleratorError, position: int
    ) -> bool:
        """Hand over at the first skipped region at or before output ``position``, so
        a seek past it gets the standard library's verdict; return whether it did."""
        gap = self._layout_gap(position, False)
        if gap is None or gap > position:
            return False
        takeover.switch_to_stdlib(gap)
        return True

    def _fall_back_to_stdlib(self) -> None:
        """Replace a decoder that read the stream as empty with the standard library,
        from the start; a read and a seek fall back here alike. The seek is why this is
        not ``empty_to_stdlib`` of :class:`_StdlibOnAcceleratorError`, which acts on a
        read only. Both callers come armed; an open that fails leaves the stream armed,
        so a retry falls back again (and raises again what the open raised)."""
        try:
            stdlib = self._open_stdlib(self._views.for_stdlib())
        except BaseException:
            self._armed = True  # the read cleared it before the call
            raise
        self._armed = False
        self._end_unchecked = False  # the stdlib engine reports its own end
        self._replace_inner(stdlib)


# The 48-bit magic numbers that start a bzip2 block and an end-of-stream marker. Each
# is followed by a 32-bit CRC: the block's, or the stream's combined CRC.
_BZIP2_BLOCK_MAGIC = 0x314159265359
_BZIP2_EOS_MAGIC = 0x177245385090

# How many blocks a bzip2 takeover keeps as resume points: the newest at or before the
# reader, which it starts from, and those before it, which make a later seek back
# cheap. A block point is a few bytes (no window), but each costs one read to check.
_BZIP2_RESUME_POINTS = 8


def _bzip2_marker_at(view: BinaryIO, bit: int) -> tuple[int, int] | None:
    """The 48-bit magic and the 32-bit CRC after it, at bit offset ``bit`` of ``view``;
    ``None`` when the source ends first."""
    view.seek(bit // 8)
    raw = view.read(11)
    shift = bit % 8
    if len(raw) * 8 < shift + 80:
        return None
    field = (int.from_bytes(raw, "big") >> (len(raw) * 8 - shift - 80)) & (
        (1 << 80) - 1
    )
    return field >> 32, field & 0xFFFFFFFF


# The most bytes between two streams that :class:`_Bzip2Layout` reads to check they are
# empty streams. A longer stretch counts as skipped, which only hands the read to the
# standard library: it then decodes that stretch itself. ``dev-docs/formats/bzip2.md``
# states this bound.
_BZIP2_LAYOUT_MAX_BETWEEN = 1 << 20


class _Bzip2Layout:
    """Check that rapidgzip's bzip2 index covers the source with nothing skipped.

    The index (``available_block_offsets``) maps the bit offset of each block, of each
    end-of-stream marker of a stream with data, and of the end of the last such marker,
    to its offset in the output. A block's end is not in it, so blocks inside a stream
    are not checked here (the combined CRC covers them); what is checked is where each
    stream starts. The first starts at offset 0. Each later one starts where the end of
    the one before it is rounded up to a byte, after any empty streams, which the
    standard library also accepts there. A zero byte there is not accepted, because
    the standard library ends the data at it. That rejection is a guard: rapidgzip 0.16
    has not been seen to index a block after a zero byte. After a stream it stops at
    the zeros, and a file that starts with zeros fails its header check, which hands
    the read to the standard library (``dev-docs/formats/bzip2.md`` §2.3). A stream
    starts with its four-byte header, and its first block follows the header.

    :meth:`first_gap` is called with the index as it grows; entries already walked are
    not read again. rapidgzip lists the index in ascending bit order and only appends to
    it, so the new entries are the ones after the count already walked, found without
    sorting or scanning the whole index from Python. Fetching the index from rapidgzip
    still copies all of it, so each walk costs time linear in the blocks indexed so far
    (see ``dev-docs/formats/bzip2.md`` §2.3 for the measured cost). An index that is not
    in that order, or that lists an entry behind the ones walked, which rapidgzip has
    not been seen to do, restarts the walk over the whole index.

    For a container coder's single stream (``single_stream``), no further stream may
    start, after an empty one either: the standard library ends the data at the first
    one, so a block after it counts as skipped, and the read hands over there.
    """

    def __init__(self, *, single_stream: bool = False) -> None:
        self._single_stream = single_stream
        # The magic read at each bit offset walked (``None`` for the end entry).
        self._kinds: dict[int, int | None] = {}
        self._last_bit = -1
        # How many index entries, in the index's own order, have been walked.
        self._walked = 0
        # Between streams: the byte where the next stream, or an empty one, may start.
        self._next_stream: int | None = 0
        # The output offset where the index first skips part of the source, once found.
        self.gap: int | None = None
        # The highest output offset of the entries walked; -1 before the first.
        self.covered = -1

    def _restart(self) -> None:
        self._last_bit = -1
        self._walked = 0
        self.covered = -1
        self._next_stream = 0

    def first_gap(
        self, offsets: dict[int, int], open_view: Callable[[], BinaryIO]
    ) -> int | None:
        """The output offset of the first skipped part of the source, or ``None``."""
        if self.gap is not None:
            return self.gap
        if len(offsets) <= self._walked:
            return None
        new = list(itertools.islice(offsets, self._walked, None))
        if new[0] <= self._last_bit or any(a >= b for a, b in itertools.pairwise(new)):
            self._restart()
            new = sorted(offsets)
        self._walked = len(offsets)
        try:
            return self._walk(new, offsets, open_view)
        except BaseException:
            # A walk that raised (the source, memory, Ctrl-C) forgets what it walked,
            # so the next one walks every block again and finds the same gap.
            self._restart()
            raise

    def _walk(
        self, new: list[int], offsets: dict[int, int], open_view: Callable[[], BinaryIO]
    ) -> int | None:
        """The walk of :meth:`first_gap` over the entries ``new``: call that."""
        with open_view() as view:
            for bit in new:
                if self._next_stream is not None:
                    if bit == self._next_stream * 8:
                        # The end of the last end-of-stream marker, rounded to a byte.
                        self._kinds[bit] = None
                        self._last_bit = bit
                        self.covered = offsets[bit]
                        continue
                    # Under single_stream the first entry must be the first block of a
                    # stream at byte 0, at bit 32 after its header. A first block
                    # anywhere else follows empty streams, and is a further stream too.
                    if (
                        self._single_stream and bit != _BZIP2_HEADER_LEN * 8
                    ) or not _bzip2_stream_starts(view, self._next_stream, bit):
                        self.gap = offsets[bit]
                        return self.gap
                    self._next_stream = None
                kind = self._kinds.get(bit)
                if bit not in self._kinds:
                    marker = _bzip2_marker_at(view, bit)
                    kind = self._kinds[bit] = marker[0] if marker else None
                if kind == _BZIP2_EOS_MAGIC:
                    self._next_stream = -(-(bit + 80) // 8)
                self._last_bit = bit
                self.covered = offsets[bit]
        return None


def _bzip2_stream_starts(view: BinaryIO, start: int, bit: int) -> bool:
    """Whether a stream whose first block (or end-of-stream marker) is at bit ``bit``
    begins at byte ``start``, after nothing but empty streams."""
    if bit % 8:
        return False
    header = bit // 8 - _BZIP2_HEADER_LEN
    if header < start or header - start > _BZIP2_LAYOUT_MAX_BETWEEN:
        return False
    view.seek(start)
    between = view.read(header - start + _BZIP2_HEADER_LEN)
    if len(between) != header - start + _BZIP2_HEADER_LEN:
        return False
    return (
        _run_end(_EMPTY_BZIP2_STREAM_RUN, between[: header - start]) == header - start
        and BZIP2_HEADER.fullmatch(between[header - start :]) is not None
    )


def _bzip2_resume_points(
    accelerator: BinaryIO, position: int, open_view: Callable[[], BinaryIO]
) -> list[SeekPoint]:
    """The blocks rapidgzip's bzip2 decoder had indexed before its error, at or before
    ``position``, as points ``Bzip2BlockDecompressor`` resumes at.

    Only the accelerator's index knows where a block's output starts. Scanning the
    source for the block magic would find where blocks are, but the decompressed offset
    of each is known only by decoding everything before it, which is the decode from
    the start a resume point saves. So with no indexed block before ``position`` the
    takeover starts at the origin.

    The index also lists each end-of-stream marker; the magic read at each offset keeps
    only blocks. Offset 0 is left out, since the origin is already a point. Each point
    carries its stream's level digit, read from the header before the stream's first
    indexed block, and the combined CRC of the blocks the index lists before it in its
    stream, read from their headers, so a decode from it checks the end-of-stream CRC
    itself. The index was not checked block by block here, so a mismatch hands back to
    a decode from the start, which decides (``Bzip2BlockStart.from_index``). A stream
    whose header is not right before its first indexed block resumes as level 9, which
    accepts a block of any level, with no combined CRC: its end hands back too. Every
    indexed block is read, one 11-byte read each, once per takeover.
    """
    offsets = getattr(accelerator, "available_block_offsets", None)
    if offsets is None:
        return []
    index = sorted(offsets().items())
    points: list[SeekPoint] = []
    if not any(0 < decoded <= position for _bit, decoded in index):
        return points
    with open_view() as view:
        # The stream the walk is in: its level, and its blocks' combined CRC so far;
        # ``None`` before its first block.
        level: int | None = None
        combined: int | None = None
        for bit, decoded in index:
            if decoded > position:
                break
            marker = _bzip2_marker_at(view, bit)
            if marker is None:
                break
            magic, crc = marker
            if magic == _BZIP2_EOS_MAGIC:
                level = combined = None
                continue
            if magic != _BZIP2_BLOCK_MAGIC:
                continue  # the end of the last end-of-stream marker
            if level is None:
                level = _bzip2_level_before(view, bit)
                combined = 0 if level is not None else None
            if decoded > 0:
                state = Bzip2BlockStart(
                    bit % 8, level=level or 9, combined=combined, from_index=True
                )
                points.append(SeekPoint(decoded, bit // 8, BlockState(state)))
            if combined is not None:
                combined = rotate_combined(combined, crc)
    # Points share an output offset where a block's stream ends at it; the later one
    # in the source is the block after the end.
    kept: dict[int, SeekPoint] = {p.decompressed_offset: p for p in points}
    return list(kept.values())[-_BZIP2_RESUME_POINTS:]


def _bzip2_level_before(view: BinaryIO, bit: int) -> int | None:
    """The level digit of the stream header right before the block at ``bit``, the
    first of its stream; ``None`` when no header ends there."""
    if bit % 8 or bit < 32:
        return None
    view.seek(bit // 8 - _BZIP2_HEADER_LEN)
    header = view.read(_BZIP2_HEADER_LEN)
    if BZIP2_HEADER.fullmatch(header) is None:
        return None
    return header[3] - 0x30


# Bytes read per step while looking past an accelerator's end for the first byte that is
# neither zero padding nor part of an empty stream (``_first_trailing_byte``).
_TRAILING_SCAN_CHUNK = 1 << 16

# A bzip2 stream with no blocks: the ``BZh`` header and block-size digit, the
# end-of-stream magic, and a combined CRC of zero. The header is byte-aligned and the
# two fields after it fill whole bytes, so the stream has no padding bits. This is what
# ``bzip2 -c /dev/null`` writes (with the digit ``9``).
#
# The pattern is also the guard: bytes that only look like such a stream are not
# skipped, and so are still reported. The CRC must be zero, because the combined CRC of
# no blocks is zero; the standard-library engine refuses any other value as corrupt.
# The digit must be 1 to 9: with any other, the standard-library engine does not start
# a stream there either (``_BZIP2_STREAMS``); it refuses the bytes as a damaged stream
# header (``near_stream_magic``), and the end check hands over to it there.
_EMPTY_BZIP2_TEMPLATE = b"BZh9\x17\x72\x45\x38\x50\x90\x00\x00\x00\x00"
_EMPTY_BZIP2_STREAM_LEN = len(_EMPTY_BZIP2_TEMPLATE)
_EMPTY_BZIP2_STREAM_BYTES = (
    re.escape(_EMPTY_BZIP2_TEMPLATE[:3])
    + rb"[1-9]"
    + re.escape(_EMPTY_BZIP2_TEMPLATE[4:])
)
_EMPTY_BZIP2_STREAM = re.compile(_EMPTY_BZIP2_STREAM_BYTES)
_EMPTY_BZIP2_STREAM_RUN = re.compile(rb"(?:" + _EMPTY_BZIP2_STREAM_BYTES + rb")*")
_ZERO_RUN = re.compile(rb"\x00*")


def _run_end(pattern: re.Pattern[bytes], data: bytes) -> int:
    """How many bytes at the start of ``data`` the run ``pattern`` matches."""
    match = pattern.match(data)
    # Both run patterns are repetitions, so they match at least the empty string.
    assert match is not None
    return match.end()


def _starts_empty_bzip2_stream(data: bytes) -> bool:
    """Whether ``data`` is shorter than an empty bzip2 stream and could begin one."""
    if len(data) >= _EMPTY_BZIP2_STREAM_LEN:
        return False
    completed = data + _EMPTY_BZIP2_TEMPLATE[len(data) :]
    return _EMPTY_BZIP2_STREAM.fullmatch(completed) is not None


class Bzip2Codec(StreamCodec):
    codec = Codec.BZIP2
    checks_content = True
    # A block carries no state from the blocks before it: a decode can start at any
    # block, and with declared seek demand or restart points every block it checks is
    # a seek point (the default ``stream_index``). Nothing in the file indexes the
    # blocks without decoding them. A failed block raises only once every byte before
    # it is handed out.
    restart_points = True
    holds_back_errors = True
    stream_format = StreamFormat.BZIP2
    magic = (MagicSignature(0, b"BZh", ArchiveFormat.BZ2),)
    script_payload_check = staticmethod(check_bzip2)

    @override
    def missing_speedups(
        self, excluded: LibrariesOff, config: ArchiveyConfig
    ) -> tuple[MissingComponent, ...]:
        return speedups.missing_rapidgzip(excluded, config.use_rapidgzip, config)

    @override
    def prepare_config(self, source: CodecSource, config: StreamConfig) -> StreamConfig:
        """Note a source that is a file on disk (``source_is_file``), for the
        sequential rule; asked only when its other gates pass, so a member open that
        cannot take the rule does no ``fstat``."""
        if config.source_is_file or not _sequential_gates_pass(config):
            return config
        if isinstance(source, (str, os.PathLike)) or file_region(source) is not None:
            return copy_with(config, source_is_file=True)
        return config

    @override
    def open(
        self, source: CodecSource, params: CodecParams, config: StreamConfig
    ) -> BinaryIO:
        # Without the accelerator, a rewind re-decompresses from the start; the outer
        # ArchiveStream warns about that (see rewind_warning). The [seekable]
        # accelerator gives real random access.
        if self._use_accelerator(config):
            stream = self._open_accelerated(source, params, config)
            if stream is not None:
                return stream
        return super().open(source, params, config)

    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Decompressor:
        if config.probe_read_bound is not None:
            # A detection probe reads a few hundred bytes that never reach the
            # caller, so it takes them before the block's CRC is checked. Holding them
            # would decode and hold the whole first block's output, up to 46.6 MB for
            # a crafted block (dev-docs/formats/bzip2.md §2.3), and the open after
            # detection decodes that block again. That open checks every block, so a
            # damaged first block raises there.
            return bz2_decompressor()
        # One block at a time, each block's output held until its CRC passes
        # (``bzip2_blocks``).
        return Bzip2BlockDecompressor(
            bz2_decompressor,
            memory_cap=config.decoder_limits.max_decoder_memory,
            restart=params.restart,
        )

    @override
    def block_finder(self, config: StreamConfig) -> BlockFinder | None:
        jobs = block_jobs(config, dictionaries=False)
        return None if jobs is None else Bzip2BlockFinder(jobs)

    @override
    def stream_start(self, params: CodecParams) -> StreamStart:
        # The whole stream header, block-size digit included, not ``magic`` alone.
        # Every engine that decodes a coder's data, the accelerator's fallbacks too,
        # must agree on what follows its stream (DR-5): see ``open_framed``.
        return _NO_FURTHER_STREAM if params.single_stream else _BZIP2_STREAMS

    @override
    def check_accelerator(self, source: CodecSource, config: StreamConfig) -> None:
        if config.use_indexed_bzip2 is not AcceleratorMode.ON:
            return
        if self._use_accelerator(config):
            _refuse_forward_only_accelerator(source, "use_rapidgzip", "bzip2")
            _require_rapidgzip_child("bzip2", config)

    def _use_accelerator(self, config: StreamConfig) -> bool:
        """Whether this open decodes through rapidgzip. Raises where ``ON`` asks for it
        and rapidgzip is absent."""
        why = _bzip2_auto_without_child(config)
        if why is not None:
            _warn_child_fallback(why, "use_rapidgzip", bzip2=True)
        if _bzip2_uses_accelerator(config):
            return True
        if config.use_indexed_bzip2 is AcceleratorMode.ON:
            requirement = rapidgzip_requirement(config.excluded_libraries)
            raise PackageNotInstalledError(
                requirement.message("bzip2 random access"), missing=(requirement,)
            )
        return False

    def _open_accelerated(
        self, source: CodecSource, params: CodecParams, config: StreamConfig
    ) -> BinaryIO | None:
        """Open ``source`` through rapidgzip's bzip2 decoder in a child process, or
        ``None`` for an ``AUTO`` open whose child could not start
        (:func:`_open_rapidgzip`)."""
        _refuse_forward_only_accelerator(source, "use_rapidgzip", "bzip2")
        # rapidgzip's bundled bzip2 decoder, not the separate indexed_bzip2 package
        # (ADR 0008). Bound the input: an AES pad after the end-of-stream marker is
        # trailing garbage, which rapidgzip would read as such.
        accel_source, views = _accelerator_backstop_source(
            _bound_rapidgzip_source(source, params, config)
        )
        # _refuse_forward_only_accelerator has refused a source that cannot seek.
        assert views is not None

        # Every fallback below decodes with the accelerator off.
        def open_stdlib(fallback: CodecSource) -> BinaryIO:
            return self.open_framed(fallback, params, config)

        try:
            child = _open_rapidgzip(accel_source, "bzip2", config)
        except Exception as exc:
            if not crashed_on_data(exc):
                raise
            # The child may have moved the source: a fresh view reads from its start.
            return open_stdlib(views.for_stdlib())
        if child is None:
            return None

        # A data error hands the read to the standard library, which delivers what it
        # delivers with the accelerator off and raises its error; see
        # _StdlibOnAcceleratorError.
        takeover = _StdlibOnAcceleratorError(
            child,
            views=views,
            open_stdlib=open_stdlib,
            label="bzip2",
            takes_over=self._accelerator_data_error,
            resume_points=_bzip2_resume_points,
        )
        # The decoder reads garbage as an empty stream; see _Bzip2EmptyStreamCheck.
        return _StdlibSeekContract(
            _Bzip2EmptyStreamCheck(
                takeover,
                views=views,
                config=config,
                single_stream=params.single_stream,
                open_stdlib=open_stdlib,
            )
        )

    @override
    def translate(self, exc: Exception) -> ArchiveyError | None:
        # CPython and PyPy 8 say "Invalid data stream", PyPy 7.3 "invalid data stream".
        if isinstance(exc, OSError) and "invalid data stream" in str(exc).lower():
            return CorruptionError(f"bzip2 stream is corrupt: {exception_detail(exc)}")
        return None

    @override
    def translator(self, config: StreamConfig) -> ExceptionTranslator:
        if _bzip2_uses_accelerator(config):
            return self._translate_accelerator
        return self.translate

    @override
    def rewind_warning(self, config: StreamConfig) -> RewindWarning | None:
        # An engaged accelerator does not suppress the report: its index can be sparse
        # enough that a backward seek still re-decodes megabytes. The distance decides.
        unused_reason = _rapidgzip_unused_reason(config)
        return RewindWarning(
            "bzip2",
            accelerator="rapidgzip",
            suggest_install=not _bzip2_uses_accelerator(config)
            and not deps.rapidgzip.available()
            and not unused_reason,
            unused_reason=unused_reason,
        )

    def _accelerator_data_error(self, exc: Exception) -> bool:
        """Whether ``exc`` is the bzip2 accelerator's verdict on the data, which the
        standard library takes over from.

        Not an ``EOFError`` or ``OSError``: they are mapped for the standard-library
        engine behind the accelerator (``OSError`` by :meth:`_translate_accelerator`,
        ``EOFError`` by :meth:`eof_truncation`), and from the accelerator they would be
        an I/O fault, not a verdict. Not an error from the caller's own source either.
        A decoder process that crashed on the data (``crashed_on_data``) is a verdict.
        """
        if crashed_on_data(exc):
            return True
        if isinstance(exc, (EOFError, OSError)) or from_callers_source(exc):
            return False
        return isinstance(
            self._translate_accelerator(exc), (CorruptionError, TruncatedError)
        )

    def _translate_accelerator(self, exc: Exception) -> ArchiveyError | None:
        """Translate the rapidgzip bzip2 accelerator's exceptions to the library's error types."""
        if from_callers_source(exc):
            return None  # the caller's source raised it (``from_callers_source``)
        # A message rapidgzip could not decode to text (it quotes a non-UTF-8 input
        # byte) arrives readable, as a RuntimeError: see ``_error_payload`` in
        # ``rapidgzip_worker.py``.
        text = str(exc)
        if isinstance(exc, ValueError) and "Truncated bzip2 stream" in text:
            # 0.17 raises this where 0.16 read to the end of the input without an error.
            return TruncatedError(
                f"{truncated_message('bzip2')} (rapidgzip bzip2): {exception_detail(exc)}"
            )
        if isinstance(exc, RuntimeError) and "Calculated CRC" in text:
            return CorruptionError(
                f"Error reading bzip2 stream (rapidgzip bzip2): {exception_detail(exc)}"
            )
        if "[BZip2 block" in text:
            # Corrupt block data or block header (e.g. "[BZip2 block header] Invalid Huffman
            # coding group count"); surfaced as ValueError or RuntimeError depending on where.
            return CorruptionError(
                f"Error reading bzip2 stream (rapidgzip bzip2): {exception_detail(exc)}"
            )
        if isinstance(exc, (ValueError, RuntimeError)) and (
            "Huffman" in text
            or "magic" in text  # "Input header is not BZip2 magic string 'BZh'…"
            or "Blocksize must be one of" in text  # stream header's level byte
            or "bit string" in text
            or "bad optional access" in text  # accelerator read past a corrupt block
        ):
            # Corrupt Huffman tables, stream header, block magic, or internal state,
            # outside a "[BZip2 block]"-tagged context (e.g. "Constructing a Huffman
            # coding … failed!" or "bad optional access") — found by the corpus
            # mutation harness, apart from the header's block-size byte.
            return CorruptionError(
                f"Error reading bzip2 stream (rapidgzip bzip2): {exception_detail(exc)}"
            )
        shared = _translate_rapidgzip_shared(
            exc,
            "bzip2 stream (rapidgzip bzip2)",
            "the rapidgzip bzip2 accelerator",
        )
        if shared is not None:
            return shared
        if isinstance(exc, RuntimeError) and reported_by_child(exc):
            # Any other RuntimeError the decoder raised, as for the DEFLATE family
            # (_translate_rapidgzip): its data errors are not a stable list, and the
            # mark tells them from a RuntimeError of the caller's own source.
            return CorruptionError(
                f"Error reading bzip2 stream (rapidgzip bzip2): {exception_detail(exc)}"
            )
        if isinstance(exc, OSError):
            # The stdlib engine that _Bzip2EmptyStreamCheck falls back to raises it.
            # This does not widen translation: translate maps only an OSError
            # saying "Invalid data stream" (any case); any other OSError comes back
            # None and propagates. Its EOFError is left to eof_truncation.
            return self.translate(exc)
        return None
