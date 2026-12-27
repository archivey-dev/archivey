"""ZIP's numbers: compression method ids, what archivey maps them to, and the
general-purpose flag bits.

A leaf module: it imports nothing else from the ZIP backend.
"""

from __future__ import annotations

import zlib

from archivey.internal.streams.codecs import Codec
from archivey.internal.streams.codecs.base import RAW_DEFLATE_WBITS
from archivey.types import CompressionAlgorithm, CompressionMethod

# ZIP general-purpose bit 3: data descriptor follows the member; verification byte is
# then the high byte of the DOS time rather than of the CRC-32.
_ZIP_MASK_USE_DATA_DESCRIPTOR = 0x8
# ZIP general-purpose bit 11: the name and comment are UTF-8.
_ZIP_MASK_UTF8 = 0x800


# ZIP general-purpose bit 0: the member is encrypted.
_ZIP_MASK_ENCRYPTED = 0x1
# ZIP general-purpose bit 1 on an LZMA (method 14) member: the stream ends with an
# end-of-stream marker. When it is clear there is no marker, and APPNOTE 4.4.4 says the
# decoder stops at the declared uncompressed size.
_ZIP_MASK_LZMA_EOS_MARKER = 0x2
# ZIP general-purpose bit 5: the body is PKWARE "compressed patched data", a patch
# against some other file rather than the file itself. Nothing implements it; stdlib
# zipfile refuses it too.
_ZIP_MASK_COMPRESSED_PATCHED_DATA = 0x20
# PKWARE Strong Encryption (APPNOTE §7): general-purpose bit 6 on an encrypted member
# (bit 0 is set with it), with the algorithm in extra field 0x0017. Either marks the
# member; archivey does not implement the algorithm.
_ZIP_MASK_STRONG_ENCRYPTION = 0x40


# ZIP compression-method id -> our codec algorithm. Unknown ids map to UNKNOWN rather
# than raising, matching the open-ended CompressionAlgorithm contract.
_ZIP_COMPRESSION_ALGOS: dict[int, CompressionAlgorithm] = {
    0: CompressionAlgorithm.STORED,
    1: CompressionAlgorithm("shrink"),
    2: CompressionAlgorithm("reduce"),
    3: CompressionAlgorithm("reduce"),
    4: CompressionAlgorithm("reduce"),
    5: CompressionAlgorithm("reduce"),
    6: CompressionAlgorithm("implode"),
    8: CompressionAlgorithm.DEFLATE,
    9: CompressionAlgorithm.DEFLATE64,
    10: CompressionAlgorithm("dcl_implode"),
    12: CompressionAlgorithm.BZIP2,
    14: CompressionAlgorithm.LZMA,
    # 20: Zstandard's id in APPNOTE 6.3.7, deprecated for 93 in 6.3.8; same data.
    20: CompressionAlgorithm.ZSTD,
    93: CompressionAlgorithm.ZSTD,
    95: CompressionAlgorithm.XZ,
    98: CompressionAlgorithm.PPMD,
}


# Shared compression tuples for the common ZIP methods — avoid per-member
# CompressionMethod construction on the open+list hot path.
_ZIP_COMPRESSION_TUPLES: dict[int, tuple[CompressionMethod, ...]] = {
    method_id: (CompressionMethod(algo=algo),)
    for method_id, algo in _ZIP_COMPRESSION_ALGOS.items()
}
# A method id archivey does not know.
_UNKNOWN_COMPRESSION = (CompressionMethod(algo=CompressionAlgorithm.UNKNOWN),)


# ZIP method id -> shared codec-layer Codec for member decode, after any decrypt stage.
_ZIP_METHOD_CODECS: dict[int, Codec] = {
    0: Codec.STORED,
    1: Codec.SHRINK,
    2: Codec.REDUCE,  # methods 2 to 5 are compression factors 1 to 4
    3: Codec.REDUCE,
    4: Codec.REDUCE,
    5: Codec.REDUCE,
    6: Codec.IMPLODE,  # settings from general-purpose bits 1 and 2
    8: Codec.DEFLATE,
    9: Codec.DEFLATE64,
    10: Codec.DCL_IMPLODE,
    12: Codec.BZIP2,
    14: Codec.LZMA,  # after peeling the ZIP LZMA header (see _open_codec_member)
    20: Codec.ZSTD,  # APPNOTE 6.3.7's id, deprecated for 93
    93: Codec.ZSTD,
    95: Codec.XZ,
    98: Codec.PPMD,  # after peeling the ZIP PPMd8 header
}


# Compressed size of an *empty* body per method, as ``zipfile`` writes one for a
# directory ``ZipInfo`` given no data (the Java ``jar`` tool deflates every directory's
# empty body: 2 bytes). ``tests/test_zip.py`` checks the table against ``zipfile``.
# The sizes are those of a known, unencrypted method: an encrypted entry's body also
# carries the cipher's framing (12 bytes for ZipCrypto, salt plus verifier plus auth
# code for WinZip AES, under method 99), and DEFLATE64, zstd and PPMd have no 0-byte
# empty frame, so a directory entry in either shape errs toward being reported. No
# writer measured (zip, 7-Zip, zipfile) encrypts or compresses a directory's body.
_ZIP_EMPTY_BODY_SIZES: dict[int, int] = {
    0: 0,  # STORED
    8: 2,  # DEFLATE
    12: 14,  # bzip2
    14: 19,  # LZMA
}


#: WinZip AES: the real method sits in the 0x9901 extra field.
_WINZIP_AES_METHOD = 99
_METHOD_STORED = 0
_METHOD_DEFLATE = 8


# The largest member, in decoded bytes, that ``open()`` on a file and the pipe reader
# decode whole, in one call, in place of opening the codec layer for it
# (``inflate_whole``). Its stored size may be ``DEFLATE_GROWTH`` more. Bounds the memory
# one open member stream holds, and what a member that falls back reads twice (from a
# file) or holds while the codec layer replays it (from a pipe). A read that asks for
# the whole member goes up to ``BaseArchiveReader._SMALL_MEMBER_SIZE``.
SMALL_MEMBER_MAX = 64 * 1024
#: How much longer than its content the DEFLATE data of a member read whole may be.
DEFLATE_GROWTH = 1024


def inflate_whole(raw: bytes, method: int, file_size: int) -> bytes | None:
    """A small STORED or DEFLATE member's content from all of its data, or ``None``
    on any doubt, for the codec layer to decode it from scratch.

    Checked as the codec layer checks it: a deflate stream that ends exactly at the
    data's end, and the declared size. The CRC is left to the reader's verifier."""
    if method == _METHOD_STORED:
        data = raw
    else:
        decoder = zlib.decompressobj(RAW_DEFLATE_WBITS)
        try:
            data = decoder.decompress(raw, file_size + 1)
        except zlib.error:
            return None
        if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            return None
    return data if len(data) == file_size else None
