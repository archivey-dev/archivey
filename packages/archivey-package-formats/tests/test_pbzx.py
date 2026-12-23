"""The built-in pbzx codec: Apple's chunked xz framing, the ``Payload`` of a macOS
``.pkg`` and the ``Content`` of a ``.xip``.

Test data comes from ``tests/pbzx_util.py``, which lays the chunks out as Apple's
``pkgbuild`` writes them: a 64-bit chunk size after the magic, then each chunk's
decoded size, stored length and bytes.
"""

from __future__ import annotations

import io
import lzma
import os
import struct
import zlib

import pytest
from archivey_package_formats import PBZX
from archivey_package_formats.pbzx import PbzxHandler

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    ContainerFormat,
    DiagnosticPolicy,
    StreamFormat,
    detect_format,
    open_archive,
    open_stream,
)
from archivey.config import DecoderLimits, ProcessIsolation
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    DiagnosticRaisedError,
    ResourceLimitError,
    TruncatedError,
)
from archivey.formats import CodecCall, CodecHandler, Decompressor
from archivey.internal.streams.codecs import decoder_child
from archivey.internal.streams.codecs.registry import single_file_codec
from tests.pbzx_util import make_pbzx, odc_cpio

_CHUNK = 1 << 12


def _sample(size: int) -> bytes:
    """Half random, half repeated: some chunks shrink under xz and some do not."""
    half = size // 2
    return os.urandom(half) + b"pbzx" * ((size - half) // 4 + 1)


def _read(blob: bytes) -> bytes:
    with open_stream(io.BytesIO(blob)) as stream:
        return stream.read()


@pytest.mark.parametrize(
    "size",
    [0, 1, _CHUNK - 1, _CHUNK, 3 * _CHUNK, 3 * _CHUNK + 5],
    ids=["empty", "one-byte", "short-chunk", "one-chunk", "chunks", "chunks-and-tail"],
)
@pytest.mark.parametrize("store", [None, True, False], ids=["mixed", "stored", "xz"])
def test_streams_read_back(size: int, store: bool | None) -> None:
    """A stream whose size is a multiple of the chunk size ends with the input; any
    other ends at its short chunk."""
    data = _sample(size)[:size]
    assert _read(make_pbzx(data, chunk=_CHUNK, store=store)) == data


def test_detected_by_its_magic() -> None:
    blob = make_pbzx(b"hello", chunk=_CHUNK)
    assert detect_format(io.BytesIO(blob)).format == PBZX


def test_a_cpio_inside_lists_as_a_cpio() -> None:
    """A ``.pkg`` Payload taken out of its package opens as the CPIO it holds."""
    payload = make_pbzx(odc_cpio([("./a", b"A" * 9000), ("./b", b"b")]), chunk=_CHUNK)
    with open_archive(io.BytesIO(payload)) as archive:
        assert archive.format == ArchiveFormat(
            ContainerFormat("cpio"), StreamFormat("pbzx")
        )
        assert [m.name for m in archive.members()] == ["a", "b"]
        assert archive.read("a") == b"A" * 9000


def test_a_seekable_member_seeks_back_and_forward() -> None:
    data = _sample(5 * _CHUNK + 17)
    blob = make_pbzx(data, chunk=_CHUNK)
    with (
        open_archive(io.BytesIO(blob), seekable_members=True) as archive,
        archive.open(archive.members()[0]) as stream,
    ):
        stream.seek(4 * _CHUNK + 3)
        assert stream.read(50) == data[4 * _CHUNK + 3 :][:50]
        stream.seek(10)
        assert stream.read(5) == data[10:15]


def test_bytes_after_the_short_chunk_are_trailing_data() -> None:
    """The ``pbzx`` tools stop after the short chunk, so what follows is not read."""
    blob = make_pbzx(b"x" * 100, chunk=_CHUNK) + b"junk"
    with open_stream(io.BytesIO(blob)) as stream:
        assert stream.read() == b"x" * 100
    strict = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with (
        pytest.raises(DiagnosticRaisedError) as caught,
        open_stream(io.BytesIO(blob), config=strict) as stream,
    ):
        stream.read()
    assert caught.value.diagnostic.code is DiagnosticCode.ARCHIVE_TRAILING_DATA


def _header(chunk: int = _CHUNK) -> bytes:
    return b"pbzx" + struct.pack(">Q", chunk)


def _chunk(decoded: int, body: bytes) -> bytes:
    return struct.pack(">QQ", decoded, len(body)) + body


_DAMAGE = {
    "chunk size 0": (_header(0) + _chunk(1, b"a"), CorruptionError, "chunk size of 0"),
    "chunk larger than the chunk size": (
        _header(4) + _chunk(5, b"abcde"),
        CorruptionError,
        "5 decoded bytes, with a chunk size of 4",
    ),
    "chunk of no decoded bytes": (
        _header() + _chunk(0, b""),
        CorruptionError,
        "0 decoded bytes",
    ),
    "xz chunk shorter than declared": (
        _header() + _chunk(10, lzma.compress(b"abc")),
        CorruptionError,
        "decodes to 3 bytes, not the 10",
    ),
    "xz chunk longer than declared": (
        _header() + _chunk(2, lzma.compress(b"abcdefgh" * 10)),
        CorruptionError,
        "more than the 2 bytes",
    ),
    "bytes after the xz stream in its chunk": (
        _header() + _chunk(3, lzma.compress(b"abc") + b"\0\0\0\0"),
        CorruptionError,
        "after its xz stream",
    ),
    "a chunk that is not xz": (
        _header() + _chunk(3, b"not xz at all"),
        CorruptionError,
        "xz stream: Input format not supported",
    ),
    "cut inside the header": (_header()[:7], TruncatedError, "inside its header"),
    "cut inside a chunk head": (
        _header() + _chunk(_CHUNK, b"a" * _CHUNK) + b"\0" * 9,
        TruncatedError,
        "inside a chunk",
    ),
    "cut inside a stored chunk": (
        (_header() + _chunk(_CHUNK, b"a" * _CHUNK))[:-1],
        TruncatedError,
        "inside a chunk",
    ),
    "cut inside an xz chunk": (
        (_header() + _chunk(_CHUNK, lzma.compress(b"a" * _CHUNK)))[:-3],
        TruncatedError,
        "inside a chunk",
    ),
}


@pytest.mark.parametrize(
    ("blob", "error", "message"), list(_DAMAGE.values()), ids=list(_DAMAGE)
)
def test_damage(blob: bytes, error: type[Exception], message: str) -> None:
    with pytest.raises(error, match=message):
        _read(blob)


def _declare_dictionary(xz: bytes) -> bytes:
    """``xz`` with its block header declaring a 64 MiB LZMA2 dictionary (code 28),
    its CRC repaired. Rewritten, not encoded: PyPy's liblzma binding fails to encode
    with a dictionary that large."""
    out = bytearray(xz)
    block = 12  # after the stream header
    size = (out[block] + 1) * 4
    assert out[block + 2 : block + 4] == b"\x21\x01", "not a lone LZMA2 filter"
    out[block + 4] = 28
    crc_at = block + size - 4
    out[crc_at : crc_at + 4] = struct.pack("<L", zlib.crc32(bytes(out[block:crc_at])))
    return bytes(out)


def test_each_xz_chunk_is_held_to_the_decoder_memory_cap() -> None:
    """xz declares its dictionary; a chunk whose dictionary is over the cap is refused
    before liblzma allocates it."""
    big_dictionary = _declare_dictionary(lzma.compress(b"abc", format=lzma.FORMAT_XZ))
    blob = _header() + _chunk(3, big_dictionary)
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=8 << 20))
    with (
        pytest.raises(ResourceLimitError),
        open_stream(io.BytesIO(blob), config=config) as stream,
    ):
        stream.read()


def test_an_xz_chunk_notes_its_declared_dictionary() -> None:
    """Each xz chunk's first block header declares its LZMA2 dictionary, and the
    reader's usage record notes it as it does for plain xz: an archive nested inside
    pbzx output gets ``max_decoder_memory`` less it."""
    blob = make_pbzx(odc_cpio([("./a", b"abc" * 1000)]), store=False)
    with open_archive(io.BytesIO(blob)) as reader:
        reader.members()
        assert reader._resource_usage().decoder_memory == 8 << 20  # xz preset 6


def test_the_registered_codec_declares_what_the_handler_does() -> None:
    """The entry archivey looks pbzx up by holds what the handler says."""
    entry = single_file_codec(StreamFormat("pbzx"))
    assert entry is not None
    assert issubclass(PbzxHandler, CodecHandler)
    assert entry.stream_format == StreamFormat("pbzx")
    assert [(m.offset, m.magic) for m in entry.magic] == [
        (m.offset, m.data) for m in PbzxHandler.magic
    ]
    assert entry.concatenated is PbzxHandler.concatenated
    assert entry.restart_points is PbzxHandler.restart_points
    assert entry.holds_back_errors is PbzxHandler.holds_back_errors


def _decode_all(decompressor: Decompressor, data: bytes) -> bytes:
    out = decompressor.decompress(data)
    while not decompressor.eof and not decompressor.needs_input:
        out += decompressor.decompress(b"")
    return out


def test_a_core_xz_decompressor_decodes_one_stream() -> None:
    """A call built by hand, as a plugin's own tests build one, gives core's xz
    decoder: one stream, with bytes after it in ``unused_data``."""
    xz = lzma.compress(b"abc" * 100, format=lzma.FORMAT_XZ)
    decompressor = CodecCall().core_decompressor(StreamFormat.XZ)
    assert _decode_all(decompressor, xz + b"tail") == b"abc" * 100
    assert decompressor.eof
    assert decompressor.unused_data == b"tail"
    # As liblzma's own decoder: any call after the end raises, so a caller looping
    # on ``needs_input`` alone cannot spin.
    with pytest.raises(EOFError):
        decompressor.decompress(b"")


def test_a_core_xz_decompressor_raises_archiveys_own_errors() -> None:
    """Damage is ``CorruptionError``, not liblzma's ``LZMAError``, so a handler's
    ``translate_exception`` need not know liblzma."""
    decompressor = CodecCall().core_decompressor(StreamFormat.XZ)
    with pytest.raises(CorruptionError, match="xz stream: Input format not supported"):
        decompressor.decompress(b"not xz at all")


def test_a_core_xz_decompressor_keeps_to_the_calls_limits() -> None:
    """A dictionary over the call's ``max_decoder_memory`` is refused, naming the cap."""
    big_dictionary = _declare_dictionary(lzma.compress(b"abc", format=lzma.FORMAT_XZ))
    call = CodecCall(limits=DecoderLimits(max_decoder_memory=8 << 20))
    decompressor = call.core_decompressor(StreamFormat.XZ)
    with pytest.raises(ResourceLimitError, match="max_decoder_memory=8388608"):
        _decode_all(decompressor, big_dictionary)


@pytest.mark.parametrize("fmt", [StreamFormat.GZIP, StreamFormat("pbzx")])
def test_a_core_decompressor_serves_xz_only(fmt: StreamFormat) -> None:
    with pytest.raises(ArchiveyUsageError, match="StreamFormat.XZ only"):
        CodecCall().core_decompressor(fmt)


def test_a_chunk_decoder_child_is_given_back_with_the_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under ``NATIVE_DECODERS`` each xz chunk decodes in a child. A stream closed
    part-way gives the child back then, not when the collector frees it: each child is
    kept referenced here, as PyPy keeps a dropped one until a collection."""
    made: list[decoder_child.DecoderChild] = []
    init = decoder_child.DecoderChild.__init__

    def keep(self: decoder_child.DecoderChild, *args: object, **kwargs: object) -> None:
        made.append(self)
        init(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(decoder_child.DecoderChild, "__init__", keep)
    blob = make_pbzx(_sample(3 * _CHUNK + 5), chunk=_CHUNK, store=False)
    config = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    with open_stream(io.BytesIO(blob), config=config) as stream:
        stream.read(10)
        assert any(child._lease.process is not None for child in made)
    assert made
    assert all(child._lease.process is None for child in made)


def test_a_finished_chunk_gives_its_child_back_before_the_next_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chunk's xz decoder gives its child back when the chunk ends, not when the
    collector frees it: each child is kept referenced here, as PyPy keeps a dropped
    one until a collection, so at most the chunk decoding now holds one."""
    made: list[decoder_child.DecoderChild] = []
    init = decoder_child.DecoderChild.__init__

    def keep(self: decoder_child.DecoderChild, *args: object, **kwargs: object) -> None:
        made.append(self)
        init(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(decoder_child.DecoderChild, "__init__", keep)
    data = _sample(5 * _CHUNK)
    blob = make_pbzx(data, chunk=_CHUNK, store=False)
    config = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    with open_stream(io.BytesIO(blob), config=config) as stream:
        out = b""
        while piece := stream.read(_CHUNK // 2):
            out += piece
            assert sum(c._lease.process is not None for c in made) <= 1
        assert out == data
    assert len(made) >= 2
