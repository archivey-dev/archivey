"""LZ4: the frame format and the legacy format, as ``.lz4`` files and 7z coders.

``lz4.frame`` decodes frames and ``lz4.block`` the blocks of a legacy stream
(``lz4_legacy``), both driven one stream at a time by ``FramedDecoder``.
"""

from __future__ import annotations

from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    UnsupportedFeatureError,
    exception_detail,
)
from archivey.formats import Decompressor
from archivey.internal.config import StreamConfig
from archivey.internal.overrides import override
from archivey.internal.streams.codecs import deps
from archivey.internal.streams.codecs.base import (
    _SKIPPABLE_FRAME,
    Codec,
    CodecParams,
    StreamCodec,
)
from archivey.internal.streams.codecs.framed_decoder import (
    FrameCheck,
    StreamIndex,
    StreamStart,
    no_file_index,
    stream_magic,
)
from archivey.internal.streams.codecs.lz4_legacy import LEGACY_MAGIC, Lz4Decompressor
from archivey.internal.streams.codecs.script_payload import check_lz4
from archivey.internal.streams.decompressor_stream import StreamChecksumError
from archivey.types import (
    ArchiveFormat,
    MagicSignature,
    MissingComponent,
    OptionalLibrary,
    StreamFormat,
)

# LZ4 also takes a legacy stream (``lz4 -l``), which the ``lz4`` command reads after a
# frame and a frame after it.
_LZ4_STREAMS = stream_magic(
    (b"\x04", b"\x22", b"\x4d", b"\x18"),
    tuple(bytes([b]) for b in LEGACY_MAGIC),
    _SKIPPABLE_FRAME,
)


# What an LZ4 stream or block needs, shared with the SquashFS reader's LZ4 blocks.
LZ4_REQUIREMENT = MissingComponent(
    OptionalLibrary.LZ4,
    "pip install archivey[recommended]",
    ("lz4",),
    reason=deps.unused_reason(OptionalLibrary.LZ4),
)


_LZ4_FRAME_MAGIC = b"\x04\x22\x4d\x18"


def _lz4_frame_has_checksum(head: bytes) -> bool | None:
    """Whether an LZ4 frame checks every byte: its FLG byte (after the magic) sets the
    content checksum (bit 2) or the block checksum (bit 4), which then covers every
    block. liblz4 checks both when set. A legacy stream carries no checksum; a
    skippable frame holds no content (``None``)."""
    if head[:4] == _LZ4_FRAME_MAGIC:
        return bool(head[4] & 0x14)
    if head[:4] == LEGACY_MAGIC:
        return False
    return None


_LZ4_FRAME_CHECK = FrameCheck(head=5, judge=_lz4_frame_has_checksum)
# A further stream is a point when it is a frame; a legacy stream's first block is one
# already, and a skippable frame has no output.
_LZ4_INDEX = StreamIndex(
    resumes_at=lambda data: data.startswith(_LZ4_FRAME_MAGIC), build=no_file_index
)


class Lz4Codec(StreamCodec):
    codec = Codec.LZ4
    checks_frames = True
    stream_format = StreamFormat.LZ4
    magic = (
        MagicSignature(0, b"\x04\x22\x4d\x18", ArchiveFormat.LZ4),
        # The legacy stream ``lz4 -l`` writes, and Linux kernel images use.
        MagicSignature(0, LEGACY_MAGIC, ArchiveFormat.LZ4),
    )
    script_payload_check = staticmethod(check_lz4)
    requirement = LZ4_REQUIREMENT
    # A legacy stream's blocks: every block is compressed on its own, so a decode can
    # start at any block. A frame reports none.
    restart_points = True

    @override
    def _backend_present(self) -> bool:
        return deps.lz4_frame is not None and deps.lz4_block is not None

    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Decompressor:
        # A frame or a legacy stream, whichever the data starts with.
        return Lz4Decompressor(config.natives, restart=params.restart)

    @override
    def stream_index(
        self, params: CodecParams, config: StreamConfig
    ) -> StreamIndex | None:
        del params
        # Declared seek demand or restart points only, as bzip2 and zstd: every block
        # of a legacy stream that a decode passes is a seek point
        # (``Lz4LegacyDecompressor.block_starts``), and so is the start of every
        # further frame. A frame's blocks are not: a decode that starts inside a frame
        # could not check its xxHash32 checksums.
        if not config.records_restart_points:
            return None
        return _LZ4_INDEX

    @override
    def frame_check(self) -> FrameCheck:
        return _LZ4_FRAME_CHECK

    @override
    def stream_start(self, params: CodecParams) -> StreamStart:
        # Every frame is content, in a .lz4 file and in a 7z coder alike: the LZ4
        # frame format lets frames be appended. A skippable frame may come between
        # them, which ``magic`` does not match.
        del params
        return _LZ4_STREAMS

    @override
    def translate(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, RuntimeError) and str(exc).startswith("LZ4"):
            if "headerVersion_wrong" in str(exc):
                # The frame's version bits are not 01, the only version the LZ4 frame
                # format defines; the lz4 CLI's decoder refuses it the same way.
                return UnsupportedFeatureError(
                    f"Unsupported lz4 frame version: {exception_detail(exc)}; a "
                    "damaged header reads the same way"
                )
            if "contentChecksum" in str(exc):
                # The frame's content checksum, over everything the frame decoded; a
                # block checksum covers one block and stays a plain corruption.
                return StreamChecksumError(
                    f"Error reading lz4 stream: {exception_detail(exc)}"
                )
            return CorruptionError(f"Error reading lz4 stream: {exception_detail(exc)}")
        if deps.lz4_block is not None and isinstance(exc, deps.lz4_block.LZ4BlockError):
            # A block of a legacy stream; it has no checksum to fail.
            return CorruptionError(f"Error reading lz4 stream: {exception_detail(exc)}")
        return None
