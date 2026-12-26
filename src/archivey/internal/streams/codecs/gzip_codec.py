"""gzip: the codec, and the check it adds around rapidgzip (the first header's CRC and
reserved flags, which rapidgzip accepts).
"""

from __future__ import annotations

import gzip
import os
import zlib
from dataclasses import replace
from typing import BinaryIO, cast

from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    exception_detail,
)
from archivey.internal.config import StreamConfig
from archivey.internal.overrides import override
from archivey.internal.source import seeks_to_end_are_cheap
from archivey.internal.streams.codecs.base import (
    GZIP_MAGIC,
    GZIP_WBITS,
    Codec,
    CodecParams,
    CodecSource,
    MetadataContext,
    _peeking,
    _source_tail,
)
from archivey.internal.streams.codecs.deflate_decoder import GzipDecompressorStream
from archivey.internal.streams.codecs.deflate_family_codec import _DeflateFamilyCodec
from archivey.internal.streams.codecs.isolated import IN_PROCESS, Natives
from archivey.internal.streams.codecs.script_payload import check_gzip
from archivey.internal.streams.decompressor_stream import gzip_error, release_decoder
from archivey.internal.timestamps import unix32_to_datetime
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
    GzipExtra,
    MagicSignature,
    StreamFormat,
)


def _gzip_isize_and_length(source: CodecSource) -> tuple[int | None, int | None]:
    """Capture ``(source_byte_length, ISIZE_trailer)`` in one pass, for AUTO's gate.

    - ``(length, isize)`` — a readable seekable source ≥ 18 bytes.
    - ``(length, None)`` with ``length < 18`` — too short for a complete gzip member.
    - ``(None, None)`` — a source that cannot seek, or whose seek to the end fails.

    A read of the trailer that fails raises.

    ISIZE is uncompressed size mod 2**32 and covers only the *last* member of a multi-member
    file; callers needing a hard bound still prefer a container-declared size. Restores the
    source position for a caller-owned stream.
    """
    length, trailer = _source_tail(source, size=4, min_length=18)
    if trailer is None:
        return length, None
    return length, int.from_bytes(trailer, "little")


def _gzip_header_refused(source: CodecSource, natives: Natives = IN_PROCESS) -> bool:
    """Whether zlib refuses the first gzip member's header, which rapidgzip accepts.

    rapidgzip (0.17 included) ignores a header CRC (FHCRC) that does not match and the
    reserved FLG bits that RFC 1952 says must make a decoder fail; zlib's gzip window,
    which the standard-library path uses, raises "header crc mismatch" and "unknown
    header flags set". The header is fed to zlib until the first byte of output, the end
    of the member, or an error. Any error counts, so a first member that zlib cannot
    start is left to the engine whose verdict the accelerator must keep. Restores the
    source position for a caller-owned stream. Only the first member's header is
    checked: the accelerator does not say where later members start.
    """

    def refused(view: BinaryIO) -> bool:
        decoder = natives.zlib_decompressobj(GZIP_WBITS)
        try:
            while chunk := view.read(1 << 16):
                try:
                    if decoder.decompress(chunk, 1) or decoder.eof:
                        return False
                except zlib.error:
                    return True
            return False
        finally:
            release_decoder(decoder)

    with _peeking(source) as f:
        f.seek(0)
        return refused(f)


def _gzip_isize_from_source(source: CodecSource) -> int | None:
    """The gzip ISIZE trailer when cheaply readable, else ``None`` (see the tri-state helper)."""
    return _gzip_isize_and_length(source)[1]


def _config_with_gzip_isize(source: CodecSource, config: StreamConfig) -> StreamConfig:
    """Mark gzip ISIZE as available for AUTO, and keep its value for AUTO's ratio gate
    (``gzip_isize``).

    Does **not** set ``expected_decompressed_size`` from ISIZE: that field is an exact
    bound for ``VerifyingStream``, but ISIZE is mod 2**32 and multi-member gzip's
    trailer covers only the last member.
    """
    if (
        config.gzip_isize_backstop
        or config.expected_decompressed_size is not None
        # A detection probe needs no ISIZE: it never selects the accelerator, and the
        # standard library checks any trailer the probe reaches. Its source may be a
        # window whose end is not the file's, so seeking there would pull the whole
        # window (up to 1 MiB) and read four bytes from the wrong place.
        or config.probe_read_bound is not None
    ):
        return config
    # Reading the trailer seeks to the end of the source. On a member stream that
    # decompresses, that decodes all of it, and the restore decodes it again. Without
    # declared seeking that is paid only so AUTO might pick rapidgzip, so it is skipped
    # and the read stays on the standard library. With declared seeking the open needs
    # an index anyway, and the decode that reaches the end builds the source's own.
    if (
        not config.seekable
        and not isinstance(source, (str, os.PathLike))
        and not seeks_to_end_are_cheap(cast(BinaryIO, source))
    ):
        return config
    isize = _gzip_isize_from_source(source)
    if isize is None:
        return config
    return replace(config, gzip_isize_backstop=True, gzip_isize=isize)


def _stdlib_gzip(source: CodecSource, config: StreamConfig) -> BinaryIO:
    return GzipDecompressorStream(
        source,
        collector=config.collector,
        report_trailing_data=config.report_trailing_data,
        natives=config.natives,
        index=config.records_restart_points,
        # A BGZF or mgzip walk reads the file's own sizes: declared seek demand only.
        file_index=config.seekable,
        source_origin=config.source_origin,
    )


# How many gzip header bytes to peek for cheap metadata (FNAME/mtime). Longer stored names
# beyond this are simply not surfaced.
_GZIP_HEADER_PEEK = 512
# Header (10) + CRC-32 and ISIZE (8): a floor below which a file cannot hold a gzip
# trailer. Only the last 4 bytes (ISIZE) are used. The smallest real member is 20
# bytes, since a deflate stream is never empty.
_GZIP_MIN_MEMBER = 18


class GzipCodec(_DeflateFamilyCodec):
    codec = Codec.GZIP
    checks_content = True
    stream_format = StreamFormat.GZIP
    magic = (MagicSignature(0, GZIP_MAGIC, ArchiveFormat.GZ),)
    script_payload_check = staticmethod(check_gzip)
    # gzip is only a standalone stream format, never a 7z or ZIP coder, so no container
    # declares a pack size to clip it to and no AES pad follows its data.
    _bounds_source = False

    @override
    def prepare_config(self, source: CodecSource, config: StreamConfig) -> StreamConfig:
        # A readable ISIZE lets AUTO select rapidgzip. Do not promote ISIZE into
        # expected_decompressed_size (mod 2**32 / multi-member).
        return _config_with_gzip_isize(source, config)

    @override
    def open(
        self, source: CodecSource, params: CodecParams, config: StreamConfig
    ) -> BinaryIO:
        # Prefer a container-declared size; otherwise note a readable ISIZE so AUTO can
        # still select rapidgzip (not VerifyingStream). rapidgzip 0.17 checks every
        # member's CRC-32 and ISIZE and raises on a cut stream itself.
        return super().open(source, params, _config_with_gzip_isize(source, config))

    @override
    def _open_stdlib(self, source: CodecSource, config: StreamConfig) -> BinaryIO:
        # Stdlib path: gzip-window DecompressorStream (not gzip.GzipFile). CRC/ISIZE
        # outcomes come from zlib's gzip window; members with nothing between them
        # chain, and NULs end the data as in GNU gzip (GzipDecoder). With declared seek
        # demand, a backward seek resumes at the nearest member or BGZF block start, or
        # zlib snapshot. Otherwise it decodes again from the start, and warns once the discarded
        # progress reaches REWIND_REDECODE_WARN_BYTES.
        return _stdlib_gzip(source, config)

    @override
    def _leaves_to_stdlib(self, source: CodecSource, config: StreamConfig) -> bool:
        # The standard-library engine raises zlib's own error on the first read, as
        # it does with the accelerator off.
        return _gzip_header_refused(source, config.natives)

    @override
    def translate(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, gzip.BadGzipFile):
            return CorruptionError(
                f"Error reading gzip stream: {exception_detail(exc)}"
            )
        if isinstance(exc, zlib.error):
            # Corruption inside the deflate body (a valid gzip header, then bad data) is
            # raised by zlib's gzip window as a raw zlib.error. zlib does not flag
            # truncation distinctly here (a short stream surfaces as TruncatedError via
            # the decompressor engine), so any zlib.error at this point is corruption,
            # and a failed CRC-32/ISIZE check a whole-stream one; a member header gzip
            # refuses as unsupported stays unsupported (:func:`gzip_error`).
            return gzip_error(exc)
        return None

    @override
    def extract_metadata(self, ctx: MetadataContext, member: ArchiveMember) -> None:
        """Surface gzip's stored filename (FNAME), mtime and trailer ISIZE.

        RFC 1952 specifies the FNAME field as ISO-8859-1 (Latin-1), so the decoded value in
        ``extra`` uses that encoding; ``raw_name`` keeps the verbatim stored bytes.

        **ISIZE goes in** ``extra["gzip.isize"]``, **never in** ``member.size``. It is
        the last four bytes of the file, read only where the end is cheap to reach. In a
        file of one gzip member with nothing after it, that is the size modulo 2**32. It
        is not the size of a file of several members (it covers the last one only: a
        bgzip file ends with an empty member, so it reads 0), nor of a file with bytes
        after its last member. Like the CRC below, nothing short of a scan of the whole
        file tells those cases apart. ``member.size`` comes from the first full read
        instead (the reader's late fill-in).

        **The trailer CRC-32 is deliberately never put in** ``member.hashes``: a settled
        decision, recorded in ``dev-docs/formats/gzip.md`` §6, for these reasons:

        - A digest is worth having for two things: skipping a decompression because an
          equal file was already processed (it must be known *before* the read), or
          verifying a read (it must come from somewhere the decoder does not already
          check).
        - The trailer CRC covers only the **last** member. It equals the digest of the
          whole content only when the file holds exactly one member, and nothing in the
          header says so.
        - Proving single-memberness at open means scanning the whole compressed file:
          O(file size) on every open (a full download for a remote source), and on large
          files the 3-byte member magic ``1f 8b 08`` matches by chance (about once per
          16 MiB), so the scan would usually conclude "multi-member" and drop the CRC
          anyway.
        - Adding the CRC after a full read gains nothing: by then the decoder has
          already checked every member's CRC and raised on a mismatch, so the digest
          serves neither purpose. It also could not be made uniform, since
          the rapidgzip accelerator hides member boundaries.

        A caller that wants a digest of a gzip's content computes one while reading.
        """
        header = ctx.peek_header(_GZIP_HEADER_PEEK)
        if len(header) < 10 or not header.startswith(GZIP_MAGIC):
            return
        # A file shorter than header + trailer has no trailer to read.
        trailer = ctx.peek_trailer(_GZIP_MIN_MEMBER)
        if trailer is not None:
            member.extra[GzipExtra.ISIZE] = int.from_bytes(trailer[-4:], "little")
        flg = header[3]
        mtime = int.from_bytes(header[4:8], "little")
        if mtime != 0:
            member.modified = unix32_to_datetime(mtime)

        pos = 10
        if flg & 0x04:  # FEXTRA: 2-byte length + data
            if pos + 2 <= len(header):
                xlen = int.from_bytes(header[pos : pos + 2], "little")
                pos += 2 + xlen
            else:
                pos = len(header) + 1  # stop optional-field walk
        if flg & 0x08 and pos <= len(header):
            # FNAME: null-terminated stored filename (Latin-1 per RFC 1952)
            end = header.find(b"\x00", pos)
            if end != -1:
                name_bytes = header[pos:end]
                member.raw_name = name_bytes
                member.extra[GzipExtra.ORIGINAL_FILENAME] = name_bytes.decode("latin-1")
