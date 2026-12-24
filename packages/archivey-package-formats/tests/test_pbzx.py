"""The built-in pbzx codec: Apple's chunked xz framing, the ``Payload`` of a macOS
``.pkg`` and the ``Content`` of a ``.xip``.

Test data comes from ``tests/pbzx_util.py``, which lays the chunks out as Apple's
``pkgbuild`` writes them: a 64-bit chunk size after the magic, then each chunk's
decoded size, stored length and bytes.
"""

from __future__ import annotations

import copy
import io
import lzma
import os
import struct
import zlib
from dataclasses import replace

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
    UnsupportedFeatureError,
)
from archivey.format_policy import FormatPolicy
from archivey.formats import CodecCall, CodecHandler, Decompressor
from archivey.internal.kernels import CallSpeedups
from archivey.internal.streams.codecs import decoder_child
from archivey.internal.streams.codecs.registry import single_file_codec
from archivey.types import CompressionAlgorithm
from tests.pbzx_util import make_pbzx, odc_cpio
from tests.test_format_policy_methods import _one_stream, _xz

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


_X86 = [{"id": lzma.FILTER_X86}, {"id": lzma.FILTER_LZMA2}]
_NO_BCJ = ArchiveyConfig(formats=FormatPolicy(exclude={CompressionAlgorithm.BCJ}))


@pytest.mark.parametrize("isolation", list(ProcessIsolation))
def test_a_filter_the_policy_excludes_does_not_run_in_a_chunk(
    isolation: ProcessIsolation,
) -> None:
    """An xz chunk whose block declares x86 BCJ is refused under
    ``FormatPolicy(exclude={BCJ})``, as the same stream in a ``.xz`` file is; the chunk
    before it, with no such filter, reads."""
    plain, filtered = b"a" * _CHUNK, b"archivey" * 100
    blob = _header()
    blob += _chunk(len(plain), lzma.compress(plain))
    blob += _chunk(len(filtered), _xz(filtered, _X86))
    config = replace(_NO_BCJ, process_isolation=isolation)
    with open_stream(io.BytesIO(blob), config=config) as stream:
        assert stream.read(len(plain)) == plain
        with pytest.raises(UnsupportedFeatureError, match=r"BCJ.*0x04"):
            stream.read(1)


@pytest.mark.parametrize("step", [1, 7, 1 << 16])
def test_a_core_xz_decompressor_stops_at_an_excluded_filter(step: int) -> None:
    """The blocks before the refused one decode, however the input is cut, and the
    refusal is raised without more input. A copy of the call keeps the policy."""
    data = b"archivey" * 200
    call = CodecCall(
        _speedups=CallSpeedups(
            frozenset(), excluded_methods=frozenset({CompressionAlgorithm.BCJ})
        )
    )
    blob = _one_stream(_xz(data), _xz(data, _X86), _xz(data))
    for one in (call, copy.deepcopy(call)):
        decompressor = one.core_decompressor(StreamFormat.XZ)
        got = bytearray()

        def decode(
            decompressor: Decompressor = decompressor, got: bytearray = got
        ) -> None:
            for at in range(0, len(blob), step):
                got += decompressor.decompress(blob[at : at + step], 100)
                while not decompressor.needs_input:
                    got += decompressor.decompress(b"", 100)

        with pytest.raises(UnsupportedFeatureError, match="BCJ"):
            decode()
        assert got == data
    # A stream with no such filter reads whole, and its end is where it was.
    decompressor = call.core_decompressor(StreamFormat.XZ)
    out = b"".join(
        decompressor.decompress(bytes([byte])) for byte in _one_stream(_xz(data))
    )
    assert (out, decompressor.eof) == (data, True)


def _unknown_check(xz: bytes) -> bytes:
    """``xz``, written with a CRC32 check, declaring check ID 2, which liblzma cannot
    compute and whose field is as long as a CRC32."""
    flags = b"\x00\x02"
    footer = xz[-8:-4] + flags
    return (
        xz[:6]
        + flags
        + struct.pack("<I", zlib.crc32(flags))
        + xz[12:-12]
        + struct.pack("<I", zlib.crc32(footer))
        + footer
        + b"YZ"
    )


def test_a_chunk_with_a_check_liblzma_cannot_compute_is_reported() -> None:
    """The data reads, and the reader reports that nothing checked it as often as for
    the same stream in a ``.xz`` file: not once per chunk or per seek. A policy that
    raises on it stops the read."""
    piece = b"a" * _CHUNK
    xz = _unknown_check(lzma.compress(piece, check=lzma.CHECK_CRC32))
    blob = _header() + _chunk(_CHUNK, xz) * 3 + _chunk(1, b"a")

    def reported(data: bytes, content: bytes) -> list[DiagnosticCode]:
        with (
            open_archive(io.BytesIO(data), seekable_members=True) as reader,
            reader.open(reader.members()[0]) as stream,
        ):
            assert stream.read() == content
            stream.seek(0)
            assert stream.read(10) == content[:10]
            return [d.code for d in reader.diagnostics.retained]

    codes = reported(blob, piece * 3 + b"a")
    assert DiagnosticCode.DIGEST_UNVERIFIABLE in codes
    assert codes == reported(xz, piece)
    strict = ArchiveyConfig(
        diagnostic_policy=DiagnosticPolicy(
            raise_on={DiagnosticCode.DIGEST_UNVERIFIABLE}
        )
    )
    with (
        pytest.raises(DiagnosticRaisedError),
        open_stream(io.BytesIO(blob), config=strict) as stream,
    ):
        stream.read(1)
