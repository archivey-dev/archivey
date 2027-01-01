"""Zstandard: ``.zst`` files and Zstd member data in ZIP and 7z.

The decoder is the standard library's ``compression.zstd`` on Python 3.14+, else
``backports.zstd``, driven one frame at a time by ``FramedDecoder``. Under seek demand
every regular frame is a seek point, and a Seekable Zstandard table at the end of the
file lists them all without decoding (``zstd_seek_table``). Detection also finds a
frame behind a run of skippable frames (``skippable_frames``).
"""

from __future__ import annotations

from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    UnsupportedFeatureError,
    exception_detail,
)
from archivey.formats import Decompressor
from archivey.internal.config import (
    DecoderLimits,
    StreamConfig,
    decoder_cap_error,
)
from archivey.internal.overrides import override
from archivey.internal.streams.archive_stream import (
    ExceptionTranslator,
)
from archivey.internal.streams.codecs import deps
from archivey.internal.streams.codecs.base import (
    _SKIPPABLE_FRAME,
    Codec,
    CodecParams,
    StreamCodec,
)
from archivey.internal.streams.codecs.declared_memory import noting
from archivey.internal.streams.codecs.framed_decoder import (
    FrameCheck,
    StreamIndex,
    StreamStart,
    stream_magic,
)
from archivey.internal.streams.codecs.script_payload import check_zstd
from archivey.internal.streams.codecs.skippable_frames import (
    magic_behind_skippable_frames,
)
from archivey.internal.streams.codecs.zstd_framing import (
    FRAME_MAGIC as ZSTD_FRAME_MAGIC,
    MAX_FRAME_HEADER_SIZE,
    frame_window_size,
)
from archivey.internal.streams.codecs.zstd_seek_table import build_seek_table_index
from archivey.internal.streams.decompressor_stream import StreamChecksumError
from archivey.types import (
    ArchiveFormat,
    MagicSignature,
    MissingComponent,
    OptionalLibrary,
    StreamFormat,
)

_ZSTD_STREAMS = stream_magic(
    tuple(bytes([b]) for b in ZSTD_FRAME_MAGIC), _SKIPPABLE_FRAME
)


def _zstd_frame_has_checksum(head: bytes) -> bool | None:
    """Whether a frame's header sets Content_Checksum_flag (RFC 8878 §3.1.1.1.1.6).

    Bit 2 of the Frame_Header_Descriptor, the byte after the magic. libzstd checks the
    checksum whenever the flag is set. A skippable frame holds no content: ``None``.
    """
    if head[:4] != ZSTD_FRAME_MAGIC:
        return None
    return bool(head[4] & 0x04)


_ZSTD_FRAME_CHECK = FrameCheck(head=5, judge=_zstd_frame_has_checksum)


# libzstd's text for ZSTD_error_frameParameter_windowTooLarge: the frame header
# declares a window over the decoder's ``window_log_max``.
_ZSTD_WINDOW_REFUSED = "Frame requires too much memory for decoding"


def _zstd_window_log_max(limits: DecoderLimits) -> tuple[int, bool]:
    """The ``window_log_max`` to decode with, and whether a refusal means the cap.

    A zstd frame header declares its window, and the decoder keeps that much of the
    output. libzstd refuses a window over ``2**27`` by default. That default is not
    the caller's choice, so it is replaced with ``max_decoder_memory``.

    ``window_log_max`` is a power of two, so the cap is rounded down to one: a window
    between that power of two and a cap that is not one is refused. The rounding
    goes toward refusal, so no window over the cap is decoded. libzstd bounds the
    value (``2**10`` to ``2**31`` on a 64-bit build) and it is clamped to those
    bounds. Below the lower bound a cap acts as 1 KiB. At or above the upper bound, or
    with no cap, a refused window is over libzstd's own ceiling, which no cap can
    lift, and the second value is ``False``. The default cap, 2 GiB, is exactly that
    ceiling, so under the default a refusal is always the ceiling's.
    """
    zstd = deps.zstd.load()
    assert zstd is not None
    low, high = zstd.DecompressionParameter.window_log_max.bounds()
    cap = limits.max_decoder_memory
    if cap is None:
        return high, False
    wanted = max(cap.bit_length() - 1, 0)
    return max(low, min(wanted, high)), cap < 1 << high


# The largest window a detection probe decodes (``StreamConfig.probe_read_bound``):
# libzstd's own default ``window_log_max``, which is what ``zstd -d`` decodes without
# ``--long`` or ``--memory``. Unlike LZMA, a zstd window cannot be shrunk to what the
# read needs: libzstd refuses a frame whose window is over ``window_log_max``, and a
# frame that does not declare its content size has the whole window reserved when
# its header is read (measured: a 2 GiB window under a 256 MiB ``RLIMIT_AS`` fails
# with libzstd's "Allocation error"). So a probe reserves at most this, and a frame
# over it is refused, which the probe reads as "can't tell".
_PROBE_WINDOW_LOG = 27


def _probe_window_log_max(window_log_max: int, probe_bound: int | None) -> int:
    """``window_log_max`` lowered to :data:`_PROBE_WINDOW_LOG` for a detection probe."""
    if probe_bound is None:
        return window_log_max
    return min(window_log_max, _PROBE_WINDOW_LOG)


def _zstd_window_refusal(exc: Exception, limits: DecoderLimits) -> ArchiveyError:
    """Map libzstd's window refusal to the cap that caused it, or to its own ceiling."""
    window_log_max, is_cap = _zstd_window_log_max(limits)
    if is_cap:
        cap = limits.max_decoder_memory
        assert cap is not None
        bound = (
            "the largest power of two within the cap"
            if 1 << window_log_max <= cap
            else "the smallest window libzstd can be limited to"
        )
        return decoder_cap_error(
            f"Decoder limit reached: max_decoder_memory={cap} (a zstd frame declares "
            f"a window over {1 << window_log_max} bytes, {bound}; libzstd refused it "
            f"before allocating). The archive chose this number; raise "
            f"DecoderLimits.max_decoder_memory if the archive is trusted.",
            cap=cap,
            needed=None,
        )
    return UnsupportedFeatureError(
        f"A zstd frame declares a window over {1 << window_log_max} bytes, the "
        f"largest window this libzstd can decode: {exc}"
    )


class ZstdCodec(StreamCodec):
    codec = Codec.ZSTD
    checks_frames = True
    stream_format = StreamFormat.ZSTD
    magic = (MagicSignature(0, ZSTD_FRAME_MAGIC, ArchiveFormat.ZST),)
    script_payload_check = staticmethod(check_zstd)
    requirement = MissingComponent(
        OptionalLibrary.BACKPORTS_ZSTD, "pip install archivey[recommended]", ("zstd",)
    )
    # The backport is only relevant below 3.14; on 3.14+ the stdlib module is used,
    # so the bare hint alone would send such a caller installing a no-op.
    missing_note = "On Python 3.14+ the stdlib compression.zstd module is used instead."

    @override
    def _backend_present(self) -> bool:
        return deps.zstd.available()

    @override
    def _library(self) -> str | None:
        # The module in use: the standard library's on 3.14+, else the backport.
        return deps.zstd.name if deps.zstd.available() else None

    @override
    def _library_loads(self, config: StreamConfig) -> bool:
        # Also when a child decodes: its options and errors need the module here.
        del config
        return deps.zstd.load() is not None

    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Decompressor:
        zstd = deps.zstd.load()
        assert zstd is not None
        window_log_max, _ = _zstd_window_log_max(config.decoder_limits)
        window_log_max = _probe_window_log_max(window_log_max, config.probe_read_bound)
        options = {zstd.DecompressionParameter.window_log_max: window_log_max}
        return noting(
            config.natives.zstd_decompressor(options),
            None if config.probe_read_bound is not None else config.usage,
            header_size=MAX_FRAME_HEADER_SIZE,
            declared=frame_window_size,
            what="a zstd frame's window",
        )

    @override
    def frame_check(self) -> FrameCheck:
        return _ZSTD_FRAME_CHECK

    @override
    def stream_start(self, params: CodecParams) -> StreamStart:
        # Every frame is content, in a .zst file and in a ZIP or 7z coder alike:
        # RFC 8878 defines Zstd data as one or more frames. A skippable frame may
        # come between them, which ``magic`` does not match.
        del params
        return _ZSTD_STREAMS

    @override
    def stream_index(
        self, params: CodecParams, config: StreamConfig
    ) -> StreamIndex | None:
        del params
        if not config.records_restart_points:
            return None
        # Declared seek demand or restart points only
        # (``dev-docs/topics/seeking.md``): each regular frame starts a seek point,
        # and the seekable format's table lists them all without decoding.
        collector = config.collector
        origin = config.source_origin
        return StreamIndex(
            resumes_at=lambda data: data.startswith(ZSTD_FRAME_MAGIC),
            build=lambda inner, last: build_seek_table_index(
                inner, last, collector, origin
            ),
        )

    @override
    def translator(self, config: StreamConfig) -> ExceptionTranslator:
        limits = config.decoder_limits

        def translate(exc: Exception) -> ArchiveyError | None:
            zstd = deps.zstd.loaded()
            if (
                zstd is not None
                and isinstance(exc, zstd.ZstdError)
                and _ZSTD_WINDOW_REFUSED in str(exc)
            ):
                own, _ = _zstd_window_log_max(limits)
                if _probe_window_log_max(own, config.probe_read_bound) < own:
                    return UnsupportedFeatureError(
                        "A zstd frame declares a window over "
                        f"{1 << _PROBE_WINDOW_LOG} bytes, more than a detection "
                        f"probe reserves: {exc}"
                    )
                return _zstd_window_refusal(exc, limits)
            return self.translate(exc)

        return translate

    @override
    def translate(self, exc: Exception) -> ArchiveyError | None:
        zstd = deps.zstd.loaded()
        if zstd is not None and isinstance(exc, zstd.ZstdError):
            if "Allocation error" in str(exc):
                # The other decoders raise this type themselves when memory runs out.
                # It is not translated: the file may be sound.
                raise MemoryError(str(exc)) from exc
            if "Dictionary mismatch" in str(exc):
                # The frame names a dictionary (its Dictionary_ID), and archivey has no
                # way to be given one. zstd reports the same "Dictionary mismatch".
                return UnsupportedFeatureError(
                    "zstd frame needs a dictionary, which is not supported: "
                    f"{exception_detail(exc)}; a damaged header reads the same way"
                )
            if "checksum" in str(exc):
                # The frame's content checksum ("Restored data doesn't match
                # checksum"), over everything the frame decoded.
                return StreamChecksumError(
                    f"Error reading zstd stream: {exception_detail(exc)}"
                )
            message = f"Error reading zstd stream: {exception_detail(exc)}"
            if "corruption detected" in str(exc):
                # A dictionary with no ID (``zstd -D`` with a plain file) leaves no
                # trace in the frame, so its data fails the way damage does.
                message += (
                    "; a frame made with a plain file as its dictionary (zstd -D) "
                    "reads the same way, and dictionaries are not supported"
                )
            return CorruptionError(message)
        return None

    @override
    def magic_behind_prefix(self, prefix: bytes) -> bool:
        return magic_behind_skippable_frames(prefix, (ZSTD_FRAME_MAGIC,))
