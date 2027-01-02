"""The pieces every codec shares: the :class:`Codec` ids, :class:`CodecParams`, the
:class:`StreamCodec` base class, helpers that read a source without moving it, and the
format values several codecs must agree on (the zlib ``wbits``, the gzip magic, the bzip2
stream header).

Every ``<name>_codec`` module subclasses :class:`StreamCodec` from here, and the
registry (``registry.py``) holds one instance of each.
"""

from __future__ import annotations

import io
import lzma
import os
import re
import zlib
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, BinaryIO, ClassVar

from archivey.config import ProcessIsolation
from archivey.exceptions import (
    ArchiveyError,
    PackageNotInstalledError,
    ResourceLimitError,
    TruncatedError,
    exception_detail,
)
from archivey.internal.config import (
    DEFAULT_STREAM_CONFIG,
    DecoderLimits,
    StreamConfig,
)
from archivey.internal.detection_workspace import DETECTION_LIMIT
from archivey.internal.excluded_libraries import (
    NO_EXCLUSIONS,
    LibrariesOff,
    as_excluded,
)
from archivey.internal.overrides import override
from archivey.internal.plugin_errors import codec_plugin_error
from archivey.internal.probe_verdict import PROBE_REJECTED, ProbeVerdict
from archivey.internal.streams.archive_stream import (
    ExceptionTranslator,
    RewindWarning,
)
from archivey.internal.streams.callers_source import (
    from_callers_source,
    from_source_callback,
)
from archivey.internal.streams.codecs.arm64_filter import FILTER_ARM64
from archivey.internal.streams.codecs.framed_decoder import (
    BLOCKS_ONLY,
    FrameCheck,
    FramedDecompressorStream,
    StreamIndex,
    StreamStart,
    never_starts,
    offset0_start,
)
from archivey.internal.streams.codecs.riscv_filter import FILTER_RISCV
from archivey.internal.streams.decompressor_stream import (
    release_decoder,
    truncated_message,
)
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
    BackendKindStr,
    BlockStart,
    ContainerFormat,
    MagicSignature,
    MissingComponent,
    OptionalLibrary,
    StreamFormat,
)

if TYPE_CHECKING:
    from archivey.config import ArchiveyConfig
    from archivey.formats import Decompressor
    from archivey.internal.sfx import HitValidator
    from archivey.internal.streams.block_ahead import BlockFinder
    from archivey.internal.streams.codecs.lzma2_restarts import Lzma2Restarts
    from archivey.internal.streams.decompressor_stream import DecompressorStream

CodecSource = str | os.PathLike[str] | BinaryIO


class Codec(Enum):
    """The codecs the stream layer can decompress.

    Single-file/TAR stream formats and 7z/ZIP folder coders both resolve to these.
    Filter-only entries (Delta, the BCJ family) are not opened standalone — they compose
    into a raw-LZMA filter chain (built by the 7z reader); their LZMA filter ids
    are recorded in :data:`LZMA_FILTER_IDS`.
    """

    STORED = "stored"
    GZIP = "gzip"
    BZIP2 = "bzip2"
    XZ = "xz"
    LZIP = "lzip"
    LZMA_ALONE = "lzma_alone"  # legacy LZMA Alone file format (FORMAT_ALONE)
    LZMA = "lzma"  # raw LZMA1 (FORMAT_RAW + properties)
    LZMA2 = "lzma2"  # raw LZMA2 (FORMAT_RAW + properties)
    DEFLATE = "deflate"  # raw deflate (zlib -15)
    ZLIB = "zlib"  # zlib-wrapped deflate
    ZSTD = "zstd"
    LZ4 = "lz4"
    BROTLI = "brotli"
    UNIX_COMPRESS = "unix_compress"  # LZW (.Z)
    PPMD = "ppmd"
    DEFLATE64 = "deflate64"
    SHRINK = "shrink"  # ZIP method 1 (LZW)
    IMPLODE = "implode"  # ZIP method 6 (LZ77 + Shannon-Fano)
    REDUCE = "reduce"  # ZIP methods 2 to 5 (follower sets + LZ77)
    DCL_IMPLODE = "dcl_implode"  # ZIP method 10 (PKWARE DCL, as zlib's blast.c reads)
    LZOP = "lzop"  # the .lzo file format
    MOZLZ4 = "mozlz4"  # Firefox's mozLz40 files: one raw LZ4 block
    BZIP3 = "bzip3"  # the .bz3 files the bzip3 tool writes
    SNAPPY = "snappy"  # Snappy's framing format (.sz)
    PBZX = "pbzx"  # Apple's chunked xz framing (a .pkg Payload, a .xip Content)
    UU = "uu"  # uuencoded files, and their begin-base64 variant
    BASE64 = "base64"  # bare base64 text
    LZO = "lzo"  # raw LZO1X (a SquashFS block)
    LZ4_BLOCK = "lz4_block"  # a raw LZ4 block, no frame (a SquashFS block)
    # Filter-only (composed with raw LZMA; see LZMA_FILTER_IDS).
    DELTA = "delta"
    BCJ_X86 = "bcj_x86"
    BCJ_ARM = "bcj_arm"
    BCJ_ARMT = "bcj_armt"
    BCJ_PPC = "bcj_ppc"
    BCJ_SPARC = "bcj_sparc"
    BCJ_IA64 = "bcj_ia64"
    BCJ_ARM64 = "bcj_arm64"
    BCJ_RISCV = "bcj_riscv"


# What names a codec: a built-in :class:`Codec`, or the stream format of a codec a
# plugin registered (``archivey.formats.register_codec``), which has no ``Codec``.
CodecId = Codec | StreamFormat


# liblzma raw-filter ids for the filter-only codecs. Each one but ARM64 and RISC-V can
# join a 7z raw liblzma chain; those two are decoded in Python (see sevenzip.pipeline).
LZMA_FILTER_IDS: dict[Codec, int] = {
    Codec.DELTA: lzma.FILTER_DELTA,
    Codec.BCJ_X86: lzma.FILTER_X86,
    Codec.BCJ_ARM: lzma.FILTER_ARM,
    Codec.BCJ_ARMT: lzma.FILTER_ARMTHUMB,
    Codec.BCJ_PPC: lzma.FILTER_POWERPC,
    Codec.BCJ_SPARC: lzma.FILTER_SPARC,
    Codec.BCJ_IA64: lzma.FILTER_IA64,
    # liblzma's ids; Python's lzma refuses them, so archivey decodes them in Python.
    Codec.BCJ_ARM64: FILTER_ARM64,
    Codec.BCJ_RISCV: FILTER_RISCV,
}


@dataclass(frozen=True)
class CodecParams:
    """Per-open parameters that vary by container/coder.

    - ``filters`` — the ``lzma`` raw filter chain (required for raw LZMA1/LZMA2; this is
      where Delta/BCJ stages and the coder properties enter).
    - ``properties`` — raw coder properties blob (e.g. 7z PPMd var.H parameters).
    - ``ppmd_order`` / ``ppmd_mem_size`` / ``ppmd_restore_method`` — ZIP method-98 PPMd8
      parameters (mutually exclusive with 7z ``properties`` for :class:`PpmdCodec`).
    - ``unpack_size`` — known uncompressed output length (7z folder unpack size). Passed
      to PPMd as ``max_length`` so PPMd7 cannot overshoot without an end mark. Raw
      LZMA1/LZMA2 stop reading at it; pass it only for a stream that may have no end
      marker (ZIP LZMA with bit 1 clear, a 7z LZMA1 chain), since it also hides output
      past that size. An end marker found right at it is still checked. Raw
      DEFLATE under rapidgzip hands over to zlib at it, when the container sets no
      ``StreamConfig.expected_decompressed_size`` (a 7z coder).
    - ``pack_size`` — known compressed length for the PPMd coder input (7z pack stream /
      ZIP compressed size / sized view). Raw LZMA reads no input past it, so a 7z AES
      pad after it is not input after the end marker. Must match the bytes passed to
      ``PpmdDecoder.feed`` (not an enclosing member size). Gates post-eof empty
      drains; when omitted, PPMd recovery stays conservative (single capped NUL only).
    - ``method_id`` / ``method_flags`` — a ZIP member's method number and its
      general-purpose flags, which the ZIP reader sets for every member. Only a codec
      written on the public interface reads them (``CodecCall.method_id``,
      ``CodecCall.method_flags``): Reduce serves ZIP methods 2 to 5, one per compression
      factor, and Implode reads bits 1 and 2. The built-in codecs get their settings
      from the named fields.
    - ``single_stream`` — the coder's data is one stream of its codec: a bzip2 ZIP
      member or 7z coder, or a bzip2 or LZMA Alone XAR member. The decoder ends at the
      first stream's end rather than reading a further stream as a concatenated file's,
      so a further stream is input after the end, which a ``refuse_input_after_end``
      stream refuses. Under the bzip2 accelerator, which reads on into a further stream,
      the read hands over to the standard library where one starts
      (``bzip2_codec._Bzip2Layout``). A Zstd ZIP member and a 7z Zstd or LZ4 coder do
      not set it: there concatenated frames count together against the declared size, as
      RFC 8878 defines Zstd data as one or more frames and the LZ4 frame format lets
      frames be appended. Raw LZMA1/LZMA2 needs no flag: it is container-only and always
      ends at its first end marker, refusing any input after it.
    - ``restart`` — the block a codec with ``restart_points`` starts this decompressor
      at, inside its stream (:class:`BlockStart`); ``None`` at a stream's start. Set
      only by :class:`FramedDecoder`, for a seek.
    - ``restarts`` — where a seek in raw LZMA2 with no other filter and no
      ``unpack_size`` may resume (:class:`Lzma2Restarts`), found from its chunk headers
      and shared by the decoders of one stream. ``None``: a seek decodes from the start.
    """

    filters: list[dict] | None = None
    properties: bytes | None = None
    ppmd_order: int | None = None
    ppmd_mem_size: int | None = None
    ppmd_restore_method: int = 0
    method_id: int | None = None
    method_flags: int = 0
    unpack_size: int | None = None
    pack_size: int | None = None
    single_stream: bool = False
    restart: BlockStart | None = None
    restarts: Lzma2Restarts | None = None


_DEFAULT_PARAMS = CodecParams()

# The packages archivey-speedups decodes in place of. ``[recommended]`` brings that
# package and not these, wherever it has a wheel (pyproject.toml). The requirement still
# names these: a policy's reason (``excluded_by``) is about that name.
_REPLACED_BY_SPEEDUPS = (OptionalLibrary.PYPPMD, OptionalLibrary.BROTLI)


def put_back(source: BinaryIO, position: int) -> None:
    """Seek ``source`` back to ``position`` after a look elsewhere.

    A seek that fails raises, since the next read would start where the look ended: at
    the source's end, an intact file reads as a cut one. So call this outside any
    handler that takes an error for "unknown". Where the look itself failed and
    ``source`` still answers ``position``, a failure here is dropped: the source goes
    back by itself before its next read (``ArchiveSource._resync``), and that read
    raises what it meets.
    """
    moved = source.tell() != position
    try:
        source.seek(position)
    except _LOOK_ERRORS as exc:
        if moved or from_source_callback(exc):
            raise


# What a look elsewhere in a source answers "unknown" to: a seek it refuses or fails.
# Never a ``MemoryError``.
_LOOK_ERRORS = (OSError, ValueError, TypeError, TruncatedError)


@contextmanager
def _restoring_position(source: CodecSource) -> Generator[None, None, None]:
    """Put a stream source back at its position on exit. A path has no position."""
    if isinstance(source, (str, os.PathLike)):
        yield
        return
    start = source.tell()
    try:
        yield
    finally:
        source.seek(start)


@contextmanager
def _peeking(source: CodecSource) -> Generator[BinaryIO, None, None]:
    """Read ``source`` without moving it: a path is opened afresh, and a stream's position
    is put back on exit."""
    if isinstance(source, (str, os.PathLike)):
        with open(os.fspath(source), "rb") as f:
            yield f
        return
    with _restoring_position(source):
        yield source


def _source_tail(
    source: CodecSource, *, size: int, min_length: int
) -> tuple[int | None, bytes | None]:
    """``(source_byte_length, last size bytes)`` of ``source``, without moving it.

    ``(length, None)`` when the source is shorter than ``min_length``, and
    ``(None, None)`` when it cannot be read: a stream without ``seek``, ``tell`` or
    ``read``, one that says it cannot seek, or one whose seek to the end fails. A read
    that fails raises, as any read of the source does. So does a seek back that fails:
    the next read would start at the end and take an intact file for a cut one.
    """
    if isinstance(source, (str, os.PathLike)):
        try:
            opened = open(os.fspath(source), "rb")  # noqa: SIM115 - closed below
        except OSError:
            return None, None
        with opened as f:
            return _read_tail(f, size=size, min_length=min_length)
    if any(getattr(source, name, None) is None for name in ("seek", "tell", "read")):
        return None, None
    try:
        seekable = getattr(source, "seekable", None)
        if seekable is not None and not seekable():
            return None, None
        start = source.tell()
    except _LOOK_ERRORS as exc:
        if from_source_callback(exc):
            raise
        return None, None
    try:
        return _read_tail(source, size=size, min_length=min_length)
    finally:
        put_back(source, start)


def _read_tail(
    f: BinaryIO, *, size: int, min_length: int
) -> tuple[int | None, bytes | None]:
    """:func:`_source_tail` of an open stream, which this leaves moved."""
    try:
        length = f.seek(0, io.SEEK_END)
        if length < min_length:
            return length, None
        f.seek(-size, io.SEEK_END)
    except _LOOK_ERRORS as exc:
        if from_source_callback(exc):
            raise
        return None, None
    return length, f.read(size)


def _stream_prefix(source: CodecSource, size: int) -> bytes:
    """The first ``size`` bytes of ``source`` (fewer when it is shorter), read without
    moving it."""
    with _peeking(source) as f:
        f.seek(0)
        return f.read(size)


# zlib's ``wbits`` for raw DEFLATE (no header or trailer; ZIP, 7z and the resume
# decoders) and for a gzip member (header, then CRC-32 and ISIZE checked at its end).
RAW_DEFLATE_WBITS = -zlib.MAX_WBITS
GZIP_WBITS = 16 + zlib.MAX_WBITS
# The first two bytes of every gzip member (RFC 1952 ID1 and ID2).
GZIP_MAGIC = b"\x1f\x8b"
# A bzip2 stream header: ``BZh`` and the block-size digit 1 to 9. It must accept the same
# bytes as ``bzip2_codec._BZIP2_MAGIC`` (the ``_BZIP2_STREAMS`` magic that decides whether
# the standard library reads a further stream): the end handover
# (``_first_trailing_byte``) and the layout walk (``_bzip2_stream_starts``) rely on the
# two agreeing. The rapidgzip format gate in ``zlib_codec`` reads it too, so a change
# made for that gate moves what the two walks accept.
BZIP2_HEADER = re.compile(rb"BZh[1-9]")

# The skippable-frame magic (0x184D2A50 to 0x184D2A5F, little-endian), as the bytes
# allowed at each of its four positions. zstd and LZ4 share it, and either format's
# further stream may start with one, so both stream-start tests include it.
_SKIPPABLE_FRAME = (range(0x50, 0x60), b"\x2a", b"\x4d", b"\x18")

# Bytes a content probe decodes when the source is not fully visible: the sample is
# clamped to this whatever the caller peeked, because the false-positive measurement is
# for 4096 specifically; it equals ``DETECTION_LIMIT`` and, on every shipping budget,
# ``max_prefix_bytes``. A fully visible source (including the whole-source re-run in
# detection's ``_probe_completes``) is fed whole and drained to
# ``_PROBE_COMPLETENESS_OUTPUT``. A shorter sample let text through: 256 bytes of a Perl
# module starting ``package`` decode as a Brotli meta-block that only turns invalid
# further in (measured: 7 of 800 ``/usr/share/perl`` modules detected as Brotli at 256,
# none at 4096).
_PROBE_PREFIX = DETECTION_LIMIT
# Output drain when the whole source is visible and completeness is checked. Caps
# expansion bomb cost (a 4 KiB zlib sample can expand to ~4 MiB); large enough to
# catch the small/medium truncations that dominate measured fabrications.
_PROBE_COMPLETENESS_OUTPUT = 64 * 1024

# Optional bounded read-at callback for probes that follow a self-describing block chain
# past the peeked prefix (``dev-docs/formats/brotli.md`` §2.1). ``None`` means the
# caller declined.
ProbeReadAt = Callable[[int, int], bytes | None]
ProbeReadAvailable = Callable[[int, int], tuple[bytes, bool] | None]


@dataclass(frozen=True)
class ProbeReadAccess:
    """Range reads with a separate observation of available bytes and source EOF.

    Calling the object keeps the full-read callback contract. ``available`` may
    return fewer bytes without EOF, so a probe must not infer truncation from a
    short observation. This lets a pipe keep its writer open after a complete stream.
    """

    read_at: ProbeReadAt
    available: ProbeReadAvailable | None

    def __call__(self, offset: int, length: int) -> bytes | None:
        return self.read_at(offset, length)


# Optional hook for a probe that decodes more than the sample it was handed (the Brotli
# chain decode): ``charge_decode(n)`` asks to read and decode the total ``[0, n)`` of
# the source, and is called before the read, which it also bounds. ``True`` means the
# caller's budget covers it and ``n`` is charged; ``False`` means it does not, and the
# probe must keep the verdict it has without reading or decoding.
ProbeChargeDecode = Callable[[int], bool]


@dataclass(frozen=True)
class MetadataContext:
    """The reader-side hooks a codec's metadata extractor may call.

    Lets a codec's ``extract_metadata`` read what it needs from the source without the codec
    layer depending on the single-file reader. ``peek_header(n)`` returns the leading ``n``
    bytes of the compressed source without consuming it; ``probe_decompressed_size()``
    returns the decompressed size from the stream index/trailer when cheaply available
    (else ``None``); ``probe_lzip_index()`` returns
    ``(decompressed_size, combined_crc32)`` from one seekable lzip index scan when
    available (else ``None``); ``peek_trailer(n)`` returns the last ``n`` bytes of the
    compressed source when it can reach its end cheaply (else ``None``, also for a
    source shorter than ``n``).
    """

    peek_header: Callable[[int], bytes]
    probe_decompressed_size: Callable[[], int | None]
    probe_lzip_index: Callable[[], tuple[int, int] | None]
    peek_trailer: Callable[[int], bytes | None]


class _ProbeSample(io.BytesIO):
    """A probe's sample, served at most ``_PROBE_PREFIX`` bytes per read.

    It stays seekable, so the Brotli decoder can still tell bytes after a stream's end
    from damage: on a decode error it replays from the start and then hands over, one
    byte at a time, the input of the call that failed. The smaller reads bound that
    byte-at-a-time stretch to one read. With the decoder's own 64 KiB reads, a 1 MiB
    chain-decode sample that fails took a second to reject; 4 KiB reads take a few
    milliseconds.
    """

    @override
    def read(self, size: int | None = -1, /) -> bytes:
        if size is None or size < 0 or size > _PROBE_PREFIX:
            size = _PROBE_PREFIX
        return super().read(size)


class ForwardProbeSample(io.BufferedIOBase, BinaryIO):
    """A bounded, replayable view of a source still arriving (a pipe), that fetches
    arrived bytes only as decoding needs them: what ``ProbeContext.decodes(end)``
    decodes there.

    The workspace retains every fetched byte, so a decoder that reads its input again
    (``CodecCall.reopen_input``) can seek inside this view. BufferedIOBase keeps the
    codec from adding a fill-count buffering layer: each arrived chunk must reach the
    decoder before another source read. Once the decompressor reaches the end of its
    stream (:meth:`watching`), the view ends without an optional pipe read.
    """

    def __init__(self, read_available: ProbeReadAvailable, end: int) -> None:
        super().__init__()
        self._read_available = read_available
        self._end = end
        self._position = 0
        self.finished: Callable[[], bool] = lambda: False

    def watching(
        self, factory: Callable[..., Decompressor]
    ) -> Callable[..., Decompressor]:
        """``factory``, whose last decompressor ends this view when it reaches the
        end of its stream."""

        def build(*args: object, **kwargs: object) -> Decompressor:
            decompressor = factory(*args, **kwargs)
            self.finished = lambda: bool(decompressor.eof)
            return decompressor

        return build

    @override
    def close(self) -> None:
        # Do not keep the decompressor alive through ``finished`` after the trial.
        self.finished = lambda: False
        super().close()

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return True

    @override
    def tell(self) -> int:
        return self._position

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_CUR:
            offset += self._position
        elif whence != io.SEEK_SET:
            raise io.UnsupportedOperation("The probe source length is unknown")
        if offset < 0:
            raise ValueError("negative probe seek")
        self._position = offset
        return offset

    @override
    def read(self, size: int | None = -1, /) -> bytes:
        if self._position >= self._end or self.finished() or size == 0:
            return b""
        if size is None or size < 0:
            size = DETECTION_LIMIT
        wanted = min(size, DETECTION_LIMIT, self._end - self._position)
        observed = self._read_available(self._position, wanted)
        if observed is None:
            return b""
        data, _ended = observed
        self._position += len(data)
        return data


# --- the codec descriptors -------------------------------------------------------------


class StreamCodec:
    """One single-stream codec: its behavior, detection signals, and requirement.

    Subclasses override the behavior methods (:meth:`decompressor` or :meth:`open`,
    :meth:`translate`, optionally :meth:`translator` / :meth:`extract_metadata` /
    :meth:`content_probe`) and declare the
    detection data as class attributes (``stream_format`` / ``magic``) plus an
    optional-dependency ``requirement``. The standalone single-file ``ArchiveFormat`` and its
    file extension are *derived* from ``stream_format`` (see the properties below). Instances
    are collected in the codec registry (``registry.stream_codecs()``), which the detector
    and the single-file reader read — so a new standalone codec is a single subclass, with
    no edits to those consumers. Container-only / filter-only codecs
    override just :meth:`decompressor`, or ``open`` + ``translate``.

    A codec whose library decodes one stream at a time, with the interface of
    ``bz2.BZ2Decompressor`` (:class:`~archivey.formats.Decompressor`), overrides
    :meth:`decompressor` instead of :meth:`open`: the default :meth:`open` decodes
    through :class:`FramedDecoder`, which applies the same rules for padding, further
    streams, trailing data and truncation to every such codec, a plugin's
    (:class:`~archivey.formats.CodecHandler`) included. :meth:`stream_start` and
    :meth:`stream_index` tune those rules, and an override of :meth:`open` that decodes
    another way (an accelerator) still calls the default for the plain decode.
    """

    codec: ClassVar[CodecId]
    # The single-file/TAR StreamFormat this codec decodes, when it is a stream format at all
    # (raw container coders such as DEFLATE/LZMA have none). This drives the derived
    # single-file format + extension below.
    stream_format: ClassVar[StreamFormat | None] = None
    # Exact magic signals for the standalone format, aggregated by the detector.
    magic: ClassVar[tuple[MagicSignature, ...]] = ()
    # The optional-dependency requirement (package / extra / hint + unlocked capability);
    # ``None`` for codecs served by the stdlib, which are always available.
    requirement: ClassVar[MissingComponent | None] = None
    # Other extensions files of this format are commonly given, besides the canonical one.
    # They matter most for the formats only a content probe recognises, whose probe runs
    # only for a name that claims the format.
    extension_aliases: ClassVar[tuple[str, ...]] = ()
    # Whether the decoder checks every byte it decodes against a checksum the format
    # requires (gzip's CRC-32, bzip2's CRCs, lzip's CRC-32, zlib's Adler-32), raising on
    # a mismatch before it reports the end. Formats whose checksum is optional per
    # frame (xz, zstd, LZ4) leave it False: their decoders report, per frame, whether
    # one was present (``frame_check``, ``FrameChecks``). Read by a stream's
    # verification level.
    checks_content: ClassVar[bool] = False
    # Whether the format's check is optional per frame (xz, zstd, LZ4): its decoder
    # reports, per frame, whether one was present. A read can check every byte until it
    # finds a frame without one, so a single-file member of the codec is listed at
    # ``CHECKSUM`` (``ArchiveMember._listing_checksum``).
    checks_frames: ClassVar[bool] = False
    # The name diagnostics and messages give the stream (:attr:`stream_name`), when not
    # ``codec.value``.
    codec_name: ClassVar[str | None] = None
    # More install advice for the error a missing ``requirement`` raises.
    missing_note: ClassVar[str] = ""
    # Whether a further stream after the first one continues the output, for the
    # default :meth:`stream_start`.
    concatenated: ClassVar[bool] = True
    # The check a ``magic`` hit behind a ``#!`` script must pass before detection
    # claims the stream there (a CPack ``.sh`` installer, a hand-rolled one): the
    # header fields past the magic, enough that a script's text cannot pass by chance.
    # ``None`` keeps the codec out of that scan (a two-byte magic such as Unix
    # compress, or a format no installer writes). Wrap it in ``staticmethod``.
    script_payload_check: ClassVar[HitValidator | None] = None
    # Whether the codec's stream is a run of blocks a decompressor can start at: its
    # :meth:`decompressor` returns a ``RestartableDecompressor``, built at
    # ``params.restart`` when that is set, and every block it reports is a seek point
    # once the stream keeps them (default :meth:`stream_index`). Not
    # ``StreamConfig.restart_points``, which asks the stream to keep its points: this
    # says the codec has them.
    restart_points: ClassVar[bool] = False
    # Whether a decompressor that meets bad data first returns every byte decoded
    # before it and raises only on a later call (``Decoder.holds_back_errors``): the
    # stream then does not decode again to find those bytes. A detection probe's
    # decompressor may not hold back errors (bzip2's): a probe stream never decodes
    # again to find the bytes before an error.
    holds_back_errors: ClassVar[bool] = False
    # Whether every byte a decompressor hands out has passed a check already
    # (``CodecHandler.checks_before_output``). A decompressor of core's own that only
    # does so at times says it itself (``checks_output``: bzip2 one block at a time).
    checks_before_output: ClassVar[bool] = False
    # A plugin's codec (``codec_adapter.PluginCodec``): its block states are checked
    # to be small plain values (``framed_decoder.weigh_plugin_block_state``). Core's
    # own codecs report their internal records.
    plugin_block_states: ClassVar[bool] = False

    @property
    def stream_name(self) -> str:
        """The stream's name in messages and diagnostics."""
        return self.codec_name or self.codec.value

    # --- derived single-file identity ---

    @property
    def single_file_format(self) -> ArchiveFormat | None:
        """The standalone single-file ``ArchiveFormat`` (``RAW_STREAM`` + ``stream_format``).

        ``None`` for a container-only codec (no ``stream_format``) and for ``STORED`` (a bare
        uncompressed stream is not a standalone single-file format).
        """
        sf = self.stream_format
        if sf is None or sf is StreamFormat.UNCOMPRESSED:
            return None
        return ArchiveFormat(ContainerFormat.RAW_STREAM, sf)

    @property
    def extensions(self) -> tuple[str, ...]:
        """Standalone file extension(s): the canonical one, derived from the format (e.g.
        ``GZIP`` → ``.gz``) by ``ArchiveFormat.file_extension()``, then ``extension_aliases``.
        """
        fmt = self.single_file_format
        if fmt is None:
            return ()
        return (f".{fmt.file_extension()}", *self.extension_aliases)

    # --- behavior (overridden by subclasses) ---

    def open(
        self, source: CodecSource, params: CodecParams, config: StreamConfig
    ) -> BinaryIO:
        """Decode ``source``. Default: through :meth:`decompressor`, one stream at a
        time (:meth:`open_framed`)."""
        return self.open_framed(source, params, config)

    def open_framed(
        self,
        source: CodecSource,
        params: CodecParams,
        config: StreamConfig,
        *,
        owns_inner: bool = False,
    ) -> DecompressorStream:
        """Decode ``source`` through :meth:`decompressor` (:class:`FramedDecoder`),
        after checking that the codec's library is installed and not excluded.

        A codec whose plain decode is this one and whose :meth:`open` tries another
        engine first (bzip2's accelerator) opens its fallback here too, so both agree
        on the stream rule (DR-5). They agree on where the data ends only when the
        caller hands both engines the same extent of ``source``."""
        excluded = config.excluded_libraries
        if not self.available(excluded) or not self._library_loads(config):
            raise self._missing(
                f"{self.stream_name} streams", note=self.missing_note, excluded=excluded
            )
        factory = self.decompressor_factory(params, config)
        if isinstance(source, ForwardProbeSample):
            factory = source.watching(factory)
        return FramedDecompressorStream(
            source,
            factory,
            codec_name=self.stream_name,
            magic=self.stream_start(params),
            index=self.stream_index(params, config),
            collector=config.collector,
            report_trailing_data=config.report_trailing_data,
            refuse_input_after_end=config.refuse_input_after_end,
            frame_check=self.frame_check(),
            restart_points=self.restart_points,
            holds_back_errors=self.holds_back_errors,
            checks_before_output=self.checks_before_output,
            plugin_states=self.plugin_block_states,
            # The file's own index (a zstd seek table, a bzip3 header walk) only on
            # declared seek demand; restart points alone keep the points a decode finds.
            file_index=config.seekable,
            source_origin=config.source_origin,
            owns_inner=owns_inner,
            block_finder=self.block_finder(config),
        )

    def block_finder(self, config: StreamConfig) -> BlockFinder | None:
        """What finds the blocks this stream decodes on threads (``block_ahead``), or
        ``None`` for a codec that has none or a config that asks for no threads."""
        del config
        return None

    def frame_check(self) -> FrameCheck | None:
        """How to tell, from a frame's first bytes, whether it carries a check, for a
        codec whose check is optional per frame (zstd, LZ4). ``None`` for the others."""
        return None

    def decompressor(self, params: CodecParams, config: StreamConfig) -> Decompressor:
        """A new decoder for one stream, for the default :meth:`open`. Called for each
        stream: reach the library through ``codecs.deps``, which imports it once and
        lazily, rather than importing it here."""
        raise NotImplementedError

    def decompressor_factory(
        self, params: CodecParams, config: StreamConfig
    ) -> Callable[[BlockStart | None], Decompressor]:
        """What :class:`FramedDecoder` builds each stream's decompressor with, at a
        restart block or at the stream's start: :meth:`restartable_decompressor`. A
        codec whose decompressors share setup across the streams of one decode (a
        handler's call, read once for a file of many small frames) overrides it.
        ``reopen_input``, which ``FramedDecoder`` passes a codec with plugin restart
        states, is for a handler's call only (``CodecCall.reopen_input``)."""
        return lambda restart, reopen_input=None: self.restartable_decompressor(
            params, config, restart
        )

    def restartable_decompressor(
        self, params: CodecParams, config: StreamConfig, restart: BlockStart | None
    ) -> Decompressor:
        """:meth:`decompressor` for :class:`FramedDecoder`, built at ``restart`` when
        that is set, and checked by :meth:`checked_decompressor`."""
        if restart is not None:
            params = replace(params, restart=restart)
        return self.checked_decompressor(self.decompressor(params, config), config)

    def checked_decompressor(
        self, decompressor: Decompressor, config: StreamConfig
    ) -> Decompressor:
        """``decompressor``, checked against :attr:`restart_points`.

        A codec with ``restart_points`` must return a decompressor that reports its
        blocks, and one without must not, or its blocks would never be seek points:
        either raises ``PluginError``, after releasing ``decompressor``. A
        detection probe is exempt, since it keeps no seek points (bzip2 probes with
        the standard library's decompressor).
        """
        if config.probe_read_bound is None:
            reports = callable(getattr(decompressor, "block_starts", None))
            if reports != self.restart_points:
                release_decoder(decompressor)
                raise codec_plugin_error(
                    f"{self.stream_name}: a codec "
                    + ("with" if self.restart_points else "without")
                    + " restart_points returned a decompressor "
                    + ("without" if self.restart_points else "with")
                    + " block_starts()"
                )
        return decompressor

    def stream_start(self, params: CodecParams) -> StreamStart:
        """How a further stream starts, for the default :meth:`open`: one of ``magic``
        at offset 0, or nothing for a coder that is one stream
        (``params.single_stream``) or a codec that is not ``concatenated``. Override
        for a test stricter than ``magic``."""
        if params.single_stream:
            return never_starts
        return offset0_start(
            ((m.offset, m.magic) for m in self.magic), self.concatenated
        )

    def stream_index(
        self, params: CodecParams, config: StreamConfig
    ) -> StreamIndex | None:
        """Further streams as seek points, for the default :meth:`open`. Default:
        for a codec with :attr:`restart_points`, the blocks its decompressor reports
        (:data:`BLOCKS_ONLY`), once the stream keeps seek points; else none."""
        del params
        if self.restart_points and config.records_restart_points:
            return BLOCKS_ONLY
        return None

    def check_accelerator(self, source: CodecSource, config: StreamConfig) -> None:
        """For an accelerator set to ``ON``, raise what :meth:`open` raises before
        decoding because it cannot run: its package is absent, ``source`` cannot seek, or
        no child process can run it (:func:`rapidgzip_child_unavailable_reason`). Starts
        no process; it reads ``source`` only where :meth:`open` would decide on its first
        bytes to leave it to the standard library (a gzip header zlib refuses), and then
        raises nothing, as :meth:`open` does. A child that fails to start is not
        known until one is started, so that error stays with :meth:`open`. ``AUTO`` is
        not resolved here: the open resolves it against the config the registry
        prepares, which this caller does not have, and logs its own fallback.
        Default: the codec has no accelerator."""
        return

    def translate(self, exc: Exception) -> ArchiveyError | None:
        """Map a raw decoder exception to an ``ArchiveyError`` subclass, or ``None``.

        An ``EOFError`` needs no arm here: :meth:`eof_truncation` maps the one a
        translator leaves, for every codec."""
        return None

    def eof_truncation(self, exc: Exception) -> TruncatedError | None:
        """The :class:`TruncatedError` for an ``EOFError`` from this codec's decoder, or
        ``None`` for any other exception.

        :func:`~archivey.internal.streams.codecs.registry.resolve_codec` asks it after
        :meth:`translator`, so every codec words a truncation the same way and none
        repeats the arm. An ``EOFError`` from the caller's own source
        (``from_callers_source``) is not the decoder's: it reaches the caller as itself,
        as an accelerator translator leaves it."""
        if isinstance(exc, EOFError) and not from_callers_source(exc):
            return TruncatedError(
                f"{truncated_message(self.stream_name)}: {exception_detail(exc)}"
            )
        return None

    def translator(self, config: StreamConfig) -> ExceptionTranslator:
        """The translator matching the backend chosen for ``config``.

        Default is the static :meth:`translate`; codecs whose backend varies by config (the
        gzip/bzip2 accelerators have a different exception taxonomy) override this.
        """
        return self.translate

    def member_name(self, ctx: MetadataContext, source_name: str | None) -> str | None:
        """The name of the file inside one called ``source_name``, or ``None`` for the
        reader's own rule. Default: ``None``."""
        del ctx, source_name
        return None

    def extract_metadata(self, ctx: MetadataContext, member: ArchiveMember) -> None:
        """Fill ``ArchiveMember`` fields from the source. Default: no extra metadata."""
        return

    def replaced_member_name(
        self, ctx: MetadataContext, source_name: str | None
    ) -> str | None:
        """:meth:`member_name` for a file another codec decodes, asked when that codec
        gives no name; see :meth:`extract_replaced_metadata`."""
        return self.member_name(ctx, source_name)

    def extract_replaced_metadata(
        self, ctx: MetadataContext, member: ArchiveMember
    ) -> None:
        """:meth:`extract_metadata` for a file another codec decodes (a call chose one in
        ``FormatPolicy.replace``). A plugin's codec overrides it: its own failure must
        not refuse the file."""
        self.extract_metadata(ctx, member)

    def content_probe(
        self,
        prefix: bytes,
        *,
        source_length: int | None = None,
        read_at: ProbeReadAt | None = None,
        charge_decode: ProbeChargeDecode | None = None,
        isolation: ProcessIsolation = ProcessIsolation.KNOWN_CRASHES,
        decoder_limits: DecoderLimits = DecoderLimits(),
    ) -> ProbeVerdict:
        """The verdict on ``prefix`` as this codec's stream: ``REJECTED`` when it is
        not, ``GUESS`` for a weak match, ``PROBABLE`` for a match.

        Default: this codec has no content probe (it is identified by exact magic). Codecs
        without a usable magic (Brotli; zlib's too-unspecific header; LZMA Alone) override
        this. ``source_length`` is optional: when detection knows the cheap byte size of
        the source it is passed through so a probe can reject declared framing that
        cannot fit, or an incomplete decode when the whole source is visible; ``None``
        means "unknown — do not reject on that basis." ``read_at`` is an optional bounded
        read facility for probes that follow a self-describing block chain past the
        peeked prefix; absent by default. ``charge_decode`` meters a decode past the
        sample (see ``ProbeChargeDecode``); absent means the probe is not metered.
        """
        return PROBE_REJECTED

    def magic_behind_prefix(self, prefix: bytes) -> bool:
        """Whether this codec's exact magic sits behind a structural prefix it defines.

        Default: this codec's magic, if it has one, starts at the offset the magic table
        declares. zstd and LZ4 override this: a run of skippable frames may legally
        precede their first real frame, and their declared sizes make the walk exact
        arithmetic over already-peeked bytes (see ``skippable_frames``). A hit is an
        exact magic match, so detection reports it as one; it is not a magic-table entry
        because the structural prefix alone must not be claimed as the format.
        """
        return False

    def header_check(self, prefix: bytes) -> bool:
        """Whether the source opens with this codec's own self-checking first block.

        For a codec with no magic whose first lines or block still prove the format
        when built to (uuencode's ``begin`` line and first body line, base64 lines
        whose decoded bytes hold a known magic). It runs on every source, with or
        without a name, as ``ReadBackend.HEADER_CHECKS`` does, and a hit is reported as
        ``PROBABLE``, ``content_probe``: it is a test of the contents, not a magic.
        Arithmetic over the already-peeked prefix only. Default: no check.
        """
        del prefix
        return False

    def rewind_warning(self, config: StreamConfig) -> RewindWarning | None:
        """How to phrase ``STREAM_REWIND_REDECOMPRESSES`` for this codec.

        It does not decide *whether* to report: that is the seek's measured re-decode
        distance, computed by ``ArchiveStream`` against the live seek-point table (a
        format that can carry an index does not always have a useful one — a single-block
        ``.xz`` re-decodes from byte zero like a codec with none). This only supplies the
        codec name and, where one exists, the accelerator to mention.

        ``None`` means "a backward seek here re-decodes nothing" — true only of
        ``STORED``. The default names the codec and no accelerator; ``suggest_install``
        is meaningless without one.
        """
        return RewindWarning(self.stream_name, suggest_install=False)

    def prepare_config(self, source: CodecSource, config: StreamConfig) -> StreamConfig:
        """Fill in what this codec can learn from ``source`` before it is resolved.

        :func:`open_codec_stream` calls it before :func:`resolve_codec`, so the
        translator and the rewind warning see the same config as ``open``. The default
        changes nothing.
        """
        return config

    # --- availability ---

    def available(self, excluded: LibrariesOff = NO_EXCLUSIONS) -> bool:
        """Whether this codec's decompression backend is installed (not imported), and
        ``excluded`` (a call's ``FormatPolicy._libraries_off``) does not turn it
        off."""
        return self.requirement is None or (
            not self.excluded_by(excluded) and self._backend_present()
        )

    def _backend_present(self) -> bool:
        """Whether the optional backing package is installed (optional codecs override)."""
        return True

    def _library_loads(self, config: StreamConfig) -> bool:
        """Whether the package, which :meth:`available` found without importing it, also
        imports. Asked when a stream opens, after the policy has allowed the package:
        one that fails to import counts as missing."""
        del config
        return True

    def _library(self) -> OptionalLibrary | str | None:
        """The package the decoder uses, when ``requirement`` may not name it (zstd: the
        standard library's module on 3.14+, else the backport), or ``None`` to go by
        ``requirement``, which is also what an absent package's error names."""
        return None

    def backend_uses(
        self, config: StreamConfig
    ) -> tuple[tuple[BackendKindStr, str], ...]:
        """What :attr:`~archivey.ArchiveReader.backends_used` lists for a decode with
        ``config``, as ``(kind, name)`` pairs: the optional package in use, or nothing
        for the standard library (zstd names its module, ``compression.zstd`` on
        3.14+)."""
        del config
        library = self._excludable()
        return () if library is None else (("library", str(library)),)

    def _excludable(self) -> OptionalLibrary | str | None:
        """The package ``FormatPolicy._libraries_off`` turns off: the one in use, or
        ``requirement``'s when none is installed, so an excluded package that is
        absent is reported as excluded, not as one to install."""
        if self.requirement is None:
            return None
        return self._library() or self.requirement.name

    def excluded_by(self, excluded: LibrariesOff) -> bool:
        """Whether ``excluded`` names the package this codec decodes with."""
        library = self._excludable()
        return library is not None and library in excluded

    def requirement_under(self, excluded: LibrariesOff) -> MissingComponent | None:
        """The ``requirement`` as a call with ``excluded`` reports it: with the policy as
        its ``reason``, and the package in use as its name, when ``excluded`` turns the
        package off."""
        requirement = self.requirement
        if requirement is None:
            return None
        if not self.excluded_by(excluded):
            if (
                requirement.name in _REPLACED_BY_SPEEDUPS
                and OptionalLibrary.ARCHIVEY_SPEEDUPS in excluded
            ):
                # ``[recommended]`` would bring archivey-speedups, which this call
                # turns off, in place of the package.
                return replace(
                    requirement, install_hint=f"pip install {requirement.name}"
                )
            return requirement
        library = self._excludable()
        assert library is not None
        return as_excluded(replace(requirement, name=library))

    def missing_speedups(
        self, excluded: LibrariesOff, config: ArchiveyConfig
    ) -> tuple[MissingComponent, ...]:
        """The optional packages this codec decodes faster with that are absent, or
        that ``excluded`` turns off (``codecs/speedups.py``).

        ``()`` when no package would speed it up, when every one it can use is here,
        and when ``config`` would not use one even if it were installed (an
        accelerator set to ``OFF``). Without them the codec still decodes, in Python
        or with the standard library, so ``format_availability`` reports them in
        ``faster_with``, not ``missing``.
        """
        del excluded, config
        return ()

    def _missing(
        self,
        purpose: str,
        *,
        note: str = "",
        excluded: LibrariesOff = NO_EXCLUSIONS,
    ) -> PackageNotInstalledError:
        """The error to raise from ``open()`` when this codec's backend is absent, or
        ``excluded`` turns it off.

        Built from the declared ``requirement`` so the install advice matches what
        ``format_availability()`` reports for the same codec. ``note`` is install
        advice, so it is left out for an excluded package.
        """
        requirement = self.requirement_under(excluded)
        assert requirement is not None, (
            f"{type(self).__name__} raises PackageNotInstalledError but declares no requirement"
        )
        if self.excluded_by(excluded):
            note = ""
        return PackageNotInstalledError(
            requirement.message(purpose, note=note), missing=(requirement,)
        )

    @property
    def probes_content(self) -> bool:
        """Whether this codec overrides the no-op base content probe (the detector uses it)."""
        return type(self).content_probe is not StreamCodec.content_probe

    @property
    def walks_magic_prefix(self) -> bool:
        """Whether this codec overrides the no-op base :meth:`magic_behind_prefix`."""
        return type(self).magic_behind_prefix is not StreamCodec.magic_behind_prefix

    @property
    def checks_header(self) -> bool:
        """Whether this codec overrides the no-op base :meth:`header_check`."""
        return type(self).header_check is not StreamCodec.header_check

    # --- shared probe primitive ---

    def _decodes_sample(
        self,
        prefix: bytes,
        *,
        source_length: int | None = None,
        require_output: bool = False,
        sample_bytes: int = _PROBE_PREFIX,
        isolation: ProcessIsolation = ProcessIsolation.KNOWN_CRASHES,
        decoder_limits: DecoderLimits = DecoderLimits(),
        excluded: LibrariesOff = NO_EXCLUSIONS,
    ) -> bool:
        """Whether a bounded ``prefix`` decodes cleanly through this codec (the probe primitive).

        A valid stream decodes some output (or runs out of the bounded prefix →
        ``TruncatedError``), while non-matching data raises a corruption error. Returns
        ``False`` when the backend is absent, so detection falls through to the extension
        guess. Operates on already-peeked bytes, so it consumes nothing from the source.

        **Completeness (bounded):** when ``source_length`` is known and does not exceed
        ``len(prefix)``, the probe holds the whole source. A decode that still wants more
        input after a bounded output drain (``_PROBE_COMPLETENESS_OUTPUT``) is then a
        rejection — a complete valid stream that finishes within that drain terminates.
        Streams whose full expansion exceeds the drain without hitting "needs more input"
        are not rejected here (the check is bounded, not a full drain). When the source is
        larger than the prefix, ``TruncatedError`` remains a match (there genuinely is more
        input). ``require_output`` rejects an empty successful read (LZMA Alone).
        ``sample_bytes`` widens the bounded sample past the detection window for a probe
        that has already read further (the Brotli chain decode); the output drain grows
        with it. ``decoder_limits`` is the caller's: a decoder over its
        ``max_decoder_memory`` raises ``ResourceLimitError`` ("can't tell") rather than
        returning ``False`` ("not this format"). ``excluded`` is what the caller's
        policy turns off.
        """
        if not self.available(excluded):
            return False
        fully_visible = source_length is not None and source_length <= len(prefix)
        # Feed the whole source when it is fully visible so "needs more input" means
        # incomplete; otherwise keep the bounded probe sample.
        sample = prefix[:source_length] if fully_visible else prefix[:sample_bytes]
        out_budget = (
            _PROBE_COMPLETENESS_OUTPUT
            if fully_visible
            else max(len(sample), _PROBE_PREFIX)
        )
        return self._decodes_probe_stream(
            _ProbeSample(sample),
            out_budget=out_budget,
            fully_visible=fully_visible,
            require_output=require_output,
            isolation=isolation,
            decoder_limits=decoder_limits,
            excluded=excluded,
        )

    def _decodes_probe_stream(
        self,
        source: BinaryIO,
        *,
        out_budget: int,
        fully_visible: bool = False,
        require_output: bool = False,
        isolation: ProcessIsolation = ProcessIsolation.KNOWN_CRASHES,
        decoder_limits: DecoderLimits = DecoderLimits(),
        excluded: LibrariesOff = NO_EXCLUSIONS,
    ) -> bool:
        """Decode bounded probe output with the normal limits and error translation."""
        # The registry imports every codec module, and so this one: import it here.
        from archivey.internal.streams.codecs.registry import open_codec_stream

        # Held to the caller's ``DecoderLimits``: a probe that reserved more than
        # ``max_decoder_memory`` would let detection allocate what the caller ruled
        # out, and the read that follows would refuse it anyway. ``probe_read_bound``
        # keeps the reservation to what the read needs where the codec allows it: the
        # LZMA family builds its decoder with only the dictionary the read needs, and
        # the cap is checked against that dictionary, not the declared one. zstd
        # cannot shrink a window, so a frame over the cap (or over libzstd's default,
        # whichever is smaller) is "can't tell".
        # The most output read below: the budget, then one byte past it.
        config = replace(
            DEFAULT_STREAM_CONFIG,
            decoder_limits=decoder_limits,
            probe_read_bound=out_budget + 1,
            excluded_libraries=excluded,
            process_isolation=isolation,
        )
        try:
            with open_codec_stream(self.codec, source, config=config) as stream:
                if fully_visible:
                    # Drain up to the budget in chunks. A truncated high-ratio stream
                    # often yields its whole expansion on the first large read without
                    # raising; the next read is what surfaces TruncatedError.
                    #
                    # After filling the budget without a clean EOF, one extra byte
                    # distinguishes three outcomes: TruncatedError (reject — including
                    # a stream that ends *exactly* on the budget), more output (accept —
                    # complete stream larger than the drain), or empty (accept —
                    # terminated on the last budgeted byte). ``produced`` alone is
                    # enough; only Alone's ``require_output`` cares that any bytes
                    # came out.
                    produced = 0
                    while produced < out_budget:
                        chunk = stream.read(min(8192, out_budget - produced))
                        if not chunk:
                            break
                        produced += len(chunk)
                    if produced >= out_budget:
                        more = stream.read(1)
                        if more:
                            produced += len(more)
                    out_len = produced
                else:
                    out_len = len(stream.read(out_budget))
            if require_output:
                return out_len > 0
            return True
        except TruncatedError:
            # With the whole file in hand, the stream did not terminate; otherwise it
            # decoded fine and just ran out of the bounded prefix.
            return not fully_visible
        except ResourceLimitError:
            # The decoder this probe needs is over the caller's ``max_decoder_memory``
            # (or a probe ceiling), or its child could not run: "can't tell", which
            # detection records and logs.
            raise
        except ArchiveyError:
            return False
        except MemoryError:
            # A decoder the bound did not shrink (Brotli's window, up to 16 MiB) under
            # a tight memory limit: "can't tell", not a failed detection.
            return False
