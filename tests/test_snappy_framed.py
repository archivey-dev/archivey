"""The built-in Snappy framed (``.sz``) codec, with each raw-block backend.

The framing is archivey's own (``snappy_framed``). These tests check it the same way for
the raw-block backends (compress-utils, cramjam, archivey-speedups and Python), the
selection between them, and that they agree on the raw blocks the study kept as repros
(``scripts/investigations/snappy_compress_utils/repros``). Compressed test data comes
from a small encoder below, so the Python backend's cases need no package; only the
cases named after a package's own writer need that package.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import random
import sys
import tarfile
import types
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    Diagnostic,
    open_archive,
    open_stream,
)
from archivey.config import ProcessIsolation
from archivey.exceptions import CorruptionError, TruncatedError
from archivey.formats import CodecCall
from archivey.internal import codec_adapter, native_codec
from archivey.internal.kernels import CallSpeedups, _select
from archivey.internal.resource_usage import ResourceUsageRecorder
from archivey.internal.streams.codecs import deps
from archivey.internal.streams.codecs.decoder_child import POOL
from archivey.internal.streams.codecs.snappy_codec import SnappyHandler
from archivey.internal.streams.codecs.snappy_framed import (
    MAX_CHUNK_DATA,
    STREAM_IDENTIFIER,
    ChunkDecoder,
    LocalChunks,
    NativeChunks,
    SnappyFormatError,
    SnappyFramedDecompressor,
    chunk_decoder,
    crc32c_python,
    decode_raw_chunk,
    decode_raw_python,
    masked_crc,
)
from archivey.internal.streams.codecs.snappy_worker import CRCS, DECODERS, SnappyNative
from archivey.types import OptionalLibrary
from tests.conftest import importorskip
from tests.streams_util import NonSeekableBytesIO
from tests.test_lzop import use_compress_utils_without_lzo_or_snappy

_REPROS = (
    Path(__file__).parent.parent
    / "scripts"
    / "investigations"
    / "snappy_compress_utils"
    / "repros"
)

_BACKENDS: dict[str, str | None] = {
    "compress-utils": "compress_utils",
    "cramjam": "cramjam",
    "python": None,
    "speedups": "archivey_speedups",
}


@pytest.fixture(autouse=True)
def _speedups_only_where_named(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """archivey-speedups looks absent, except to a test that runs on it: it would
    decode where these tests expect Python to."""
    named = "backend" in request.fixturenames
    if named and request.getfixturevalue("backend") == "speedups":
        return
    absent = deps.LazyOptional(OptionalLibrary.ARCHIVEY_SPEEDUPS, present=False)
    monkeypatch.setattr(deps, "archivey_speedups", absent)


@pytest.fixture(params=sorted(_BACKENDS))
def backend(request: pytest.FixtureRequest) -> str:
    library = _BACKENDS[request.param]
    if library is not None:
        importorskip(library)
    return request.param


@pytest.fixture
def decode(backend: str) -> Callable[[bytes, int], bytes]:
    """The backend's raw decoder alone, without the Python check of its refusals."""
    library = _BACKENDS[backend]
    if library is None:
        return decode_raw_python
    if backend == "speedups":
        kernel = CodecCall().speedup("snappy")
        assert kernel is not None

        def decode_kernel(block: bytes, size: int) -> bytes:
            try:
                return kernel(block, out_size=size)
            except CorruptionError as exc:
                raise SnappyFormatError(str(exc)) from None

        return decode_kernel
    native = SnappyNative((library,))
    assert native.libraries_used() == [library]

    def decode_native(block: bytes, size: int) -> bytes:
        reply = native.chunk(block, size)
        if reply is None:
            raise SnappyFormatError(f"{library} refused the raw block")
        return reply[0]

    return decode_native


def _hide(monkeypatch: pytest.MonkeyPatch, *libraries: str) -> None:
    """archivey reads ``.sz`` as if ``libraries`` were not installed."""
    _use(monkeypatch, *(n for n in SnappyHandler.speedups if n not in libraries))


def _use(monkeypatch: pytest.MonkeyPatch, *libraries: str) -> None:
    """archivey reads ``.sz`` with ``libraries`` alone, in this order."""
    # An empty tuple is a handler with no speed-ups, which may not ask for one.
    names = libraries or ("no_such_snappy_package",)
    monkeypatch.setattr(SnappyHandler, "speedups", names)
    # archivey keeps what it read from the handler class at its first decode.
    monkeypatch.setattr(codec_adapter, "_NATIVE_TARGETS", weakref.WeakKeyDictionary())


@pytest.fixture
def selected(backend: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """archivey reads ``.sz`` with ``backend``: the other native packages look absent."""
    _hide(monkeypatch, *(lib for lib in DECODERS if lib != _BACKENDS[backend]))
    if backend == "speedups":
        _hide(monkeypatch, *CRCS)
    return backend


def _chunks(
    isolation: str = "NONE",
    excluded: frozenset[str] = frozenset(),
    usage: ResourceUsageRecorder | None = None,
) -> tuple[ChunkDecoder, CallSpeedups]:
    """What ``SnappyHandler`` decodes chunks with, for a caller with ``isolation``
    and ``excluded`` libraries; release the second item's lease after use."""
    state = CallSpeedups(
        excluded,  # type: ignore[arg-type]  # module names, as a policy holds them
        isolation=isolation,
        native=native_codec.NativeTarget(
            str(SnappyHandler.native),
            "native_decoders",
            frozenset(),
            SnappyHandler.speedups,
        ),
        usage=usage,
        label="snappy",
    )
    call = CodecCall(_speedups=state)
    return chunk_decoder(call), state


# --- building streams -------------------------------------------------------------------


def _varint(value: int) -> bytes:
    out = bytearray()
    while value >= 0x80:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _literal(data: bytes) -> bytes:
    n = len(data) - 1
    if n < 60:
        return bytes([n << 2]) + data
    width = (n.bit_length() + 7) // 8
    return bytes([(59 + width) << 2]) + n.to_bytes(width, "little") + data


def _raw(data: bytes) -> bytes:
    """A raw Snappy block: greedy 4-byte matches as 2-byte-offset copies of 4 to 64
    bytes, the rest as literals. A run gives a copy whose offset is shorter than its
    length, which the decoder must expand byte by byte."""
    out = bytearray(_varint(len(data)))
    last: dict[bytes, int] = {}
    pos = start = 0
    while pos + 4 <= len(data):
        key = data[pos : pos + 4]
        candidate = last.get(key)
        last[key] = pos
        if candidate is None or pos - candidate > 0xFFFF:
            pos += 1
            continue
        length = 4
        while (
            length < 64
            and pos + length < len(data)
            and data[candidate + length] == data[pos + length]
        ):
            length += 1
        if start < pos:
            out += _literal(data[start:pos])
        out += bytes([(length - 1) << 2 | 2]) + (pos - candidate).to_bytes(2, "little")
        pos += length
        start = pos
    if start < len(data):
        out += _literal(data[start:])
    return bytes(out)


def written_frame(data: bytes) -> bytes:
    """A ``.sz`` file of compressed chunks written by :func:`_raw`."""
    return _frame(
        *(
            _data_chunk(data[i : i + MAX_CHUNK_DATA])
            for i in range(0, len(data), MAX_CHUNK_DATA)
        )
    )


def _chunk(kind: int, body: bytes) -> bytes:
    return bytes([kind]) + len(body).to_bytes(3, "little") + body


def _data_chunk(
    data: bytes, *, compressed: bool = True, crc: int | None = None
) -> bytes:
    stored = masked_crc(crc32c_python(data)) if crc is None else crc
    payload = stored.to_bytes(4, "little") + (_raw(data) if compressed else data)
    return _chunk(0x00 if compressed else 0x01, payload)


def _frame(*chunks: bytes) -> bytes:
    return STREAM_IDENTIFIER + b"".join(chunks)


def _sample(size: int, seed: int = 1) -> bytes:
    rng = random.Random(seed)
    words = [b"archive", b"member", b"snappy", b"chunk", b"\n", b" ", b"data"]
    out = bytearray()
    while len(out) < size:
        out += rng.choice(words) if rng.random() < 0.8 else rng.randbytes(16)
    return bytes(out[:size])


def _read_all(
    decode: Callable[[bytes, int], bytes], data: bytes, step: int, max_length: int
) -> bytes:
    """Drive the decompressor as archivey's stream reader does."""
    d = SnappyFramedDecompressor(LocalChunks(decode))
    out = bytearray()
    pos = 0
    while not d.eof:
        if d.needs_input:
            if pos >= len(data):
                d.end_input()
                if d.needs_input:
                    break
            else:
                out += d.decompress(data[pos : pos + step], max_length)
                pos += step
                continue
        out += d.decompress(b"", max_length)
    return bytes(out)


# --- CRC-32C ----------------------------------------------------------------------------


def test_python_crc32c_matches_the_check_value() -> None:
    assert crc32c_python(b"123456789") == 0xE3069283
    assert crc32c_python(b"") == 0


def test_python_crc32c_matches_google_crc32c() -> None:
    google = importorskip("google_crc32c").value
    for size in [*range(40), 4095, 4096, 65535, 65536, 65537]:
        for data in (os.urandom(size), bytes(size), b"\xff" * size):
            assert crc32c_python(data) == google(data)
            # A memoryview that does not start at offset 0 of its buffer.
            assert crc32c_python(memoryview(b"x" + data)[1:]) == google(data)


# --- reading through archivey -----------------------------------------------------------


def stored_frame(data: bytes) -> bytes:
    """A ``.sz`` file of uncompressed chunks, which needs no Snappy package to write."""
    return _frame(
        *(
            _data_chunk(data[i : i + MAX_CHUNK_DATA], compressed=False)
            for i in range(0, len(data), MAX_CHUNK_DATA)
        )
    )


def test_a_seekable_member_seeks_back_and_forward() -> None:
    data = _sample(5 * MAX_CHUNK_DATA + 17)
    with (
        open_archive(io.BytesIO(stored_frame(data)), seekable_members=True) as archive,
        archive.open(archive.members()[0]) as stream,
    ):
        stream.seek(4 * MAX_CHUNK_DATA + 3)
        assert stream.read(50) == data[4 * MAX_CHUNK_DATA + 3 :][:50]
        stream.seek(10)
        assert stream.read(5) == data[10:15]


@pytest.mark.parametrize(
    ("data", "repetitive"),
    [
        (b"", False),
        (b"a", False),
        (os.urandom(70), False),
        (_sample(MAX_CHUNK_DATA), False),
        (bytes(MAX_CHUNK_DATA), True),
        (b"ab" * 30_000, True),
        (bytes(range(256)) * 250, True),
    ],
    ids=["empty", "one", "random", "text", "zeros", "pairs", "ramp"],
)
def test_the_test_encoder_round_trips(
    decode: Callable[[bytes, int], bytes], data: bytes, repetitive: bool
) -> None:
    block = _raw(data)
    assert decode_raw_chunk(decode, block) == data
    if repetitive:
        # Copies, and for the runs overlapping ones, carried most of the block.
        assert len(block) < len(data) // 10


@pytest.mark.parametrize("size", [1, 1000, MAX_CHUNK_DATA, 5 * MAX_CHUNK_DATA + 17])
def test_a_written_file_reads_back(selected: str, size: int) -> None:
    data = _sample(size)
    with open_archive(io.BytesIO(written_frame(data))) as reader:
        assert reader.format == ArchiveFormat.SNAPPY
        (member,) = reader.members()
        assert reader.read(member) == data


# cramjam writes nothing at all, not even an identifier, for empty input.
@pytest.mark.parametrize("size", [1, 1000, MAX_CHUNK_DATA, 5 * MAX_CHUNK_DATA + 17])
def test_a_cramjam_written_file_reads_back(selected: str, size: int) -> None:
    cramjam = importorskip("cramjam")
    data = _sample(size)
    sz = bytes(cramjam.snappy.compress(data))
    with open_archive(io.BytesIO(sz)) as reader:
        assert reader.format == ArchiveFormat.SNAPPY
        (member,) = reader.members()
        assert reader.read(member) == data


def test_a_tar_sz_lists_its_members(selected: str, tmp_path: Path) -> None:
    raw = io.BytesIO()
    files = {"a.txt": _sample(100_000), "b/c.bin": os.urandom(70_000)}
    with tarfile.open(fileobj=raw, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    path = tmp_path / "x.tar.sz"
    path.write_bytes(written_frame(raw.getvalue()))
    with open_archive(path) as reader:
        assert {m.name: reader.read(m) for m in reader.members()} == files


def test_open_stream_reads_concatenated_streams(selected: str) -> None:
    a, b = _sample(70_000, 1), _sample(3000, 2)
    sz = _frame(_data_chunk(a[:60000]), _data_chunk(a[60000:])) + _frame(
        _data_chunk(b, compressed=False)
    )
    with open_stream(io.BytesIO(sz), format="sz") as stream:
        assert stream.read() == a + b


# --- driving the decompressor directly --------------------------------------------------


@pytest.mark.parametrize(
    ("step", "max_length"), [(1, 1), (3, 7), (1 << 20, -1), (5, 65536)]
)
def test_feeding_pattern_does_not_change_the_output(
    decode: Callable[[bytes, int], bytes], step: int, max_length: int
) -> None:
    data = _sample(200_000)
    sz = _frame(
        _data_chunk(data[:65536]),
        _chunk(0xFE, b"\0" * 300),
        _data_chunk(data[65536:70000], compressed=False),
        _chunk(0x80, b"skip me"),
        STREAM_IDENTIFIER,
        _data_chunk(data[70000:135536]),
        _data_chunk(b""),
        _data_chunk(data[135536:]),
    )
    assert _read_all(decode, sz, step, max_length) == data


def test_a_skippable_chunk_is_not_held(decode: Callable[[bytes, int], bytes]) -> None:
    d = SnappyFramedDecompressor(LocalChunks(decode))
    big = _chunk(0xFE, b"\0" * (4 << 20))
    stream = _frame(big, _data_chunk(b"after"))
    out = bytearray()
    for i in range(0, len(stream), 1 << 16):
        out += d.decompress(stream[i : i + (1 << 16)])
        assert len(d._input) <= 1 << 16
    d.end_input()
    assert bytes(out) == b"after"
    assert d.eof


def test_an_impossible_chunk_length_is_refused_before_its_bytes_arrive(
    decode: Callable[[bytes, int], bytes],
) -> None:
    d = SnappyFramedDecompressor(LocalChunks(decode))
    header = b"\x00" + (0xFFFFFF).to_bytes(3, "little")
    d.decompress(STREAM_IDENTIFIER)
    with pytest.raises(SnappyFormatError, match="outside"):
        d.decompress(header)


def test_a_declared_size_over_64k_never_reaches_the_backend() -> None:
    calls: list[int] = []

    def spy(block: bytes, size: int) -> bytes:
        calls.append(size)
        return b""

    # varint 65537 then nothing
    with pytest.raises(SnappyFormatError, match="more than the 65536"):
        decode_raw_chunk(spy, b"\x81\x80\x04")
    with pytest.raises(SnappyFormatError, match="varint"):
        decode_raw_chunk(spy, b"\xff\xff\xff\xff\xff\x01")
    with pytest.raises(SnappyFormatError, match="varint"):
        decode_raw_chunk(spy, b"")
    assert calls == []


def test_a_backend_that_returns_the_wrong_length_is_refused() -> None:
    with pytest.raises(SnappyFormatError, match="decodes to 1 bytes, not the 5"):
        decode_raw_chunk(lambda block, size: b"x", b"\x05")


# --- damage, one test per kind, both backends -------------------------------------------

_GOOD = _sample(5000, 3)

_FIREFOX_BODY = Path(__file__).parent / "fixtures/snappy/firefox-cache-body.final"


def test_a_firefox_cache_body_reads() -> None:
    """A file Firefox 161 wrote, whose CRC leaves out the final inversion."""
    sz = _FIREFOX_BODY.read_bytes()
    assert hashlib.sha256(sz).hexdigest() == (
        "9331452635d142a4bf6b27b9b3901f6dd662629e9b75054eb34906298d242617"
    )
    with open_stream(io.BytesIO(sz), format="sz") as stream:
        assert stream.read() == b"hello snappy " * 1000


def _firefox_chunk(data: bytes, *, compressed: bool = True) -> bytes:
    crc = masked_crc(crc32c_python(data) ^ 0xFFFFFFFF)
    return _data_chunk(data, compressed=compressed, crc=crc)


@pytest.mark.parametrize(
    "first, second", [(_firefox_chunk, _data_chunk), (_data_chunk, _firefox_chunk)]
)
def test_the_first_chunk_fixes_the_crc_form(
    first: Callable[[bytes], bytes], second: Callable[[bytes], bytes]
) -> None:
    same = _frame(first(_GOOD), first(_GOOD))
    with open_stream(io.BytesIO(same), format="sz") as stream:
        assert stream.read() == _GOOD * 2
    mixed = _frame(first(_GOOD), second(_GOOD))
    with (
        pytest.raises(CorruptionError, match="CRC-32C mismatch"),
        open_stream(io.BytesIO(mixed), format="sz") as stream,
    ):
        stream.read()


def test_a_firefox_crc_off_by_one_bit_is_refused() -> None:
    crc = masked_crc(crc32c_python(_GOOD) ^ 0xFFFFFFFF) ^ 1
    sz = _frame(_data_chunk(_GOOD, compressed=False, crc=crc))
    with (
        pytest.raises(CorruptionError, match="CRC-32C mismatch"),
        open_stream(io.BytesIO(sz), format="sz") as stream,
    ):
        stream.read()


_DAMAGED: dict[str, tuple[Callable[[], bytes], type[Exception], str]] = {
    "bad CRC": (
        lambda: _frame(_data_chunk(_GOOD, crc=1)),
        CorruptionError,
        "CRC-32C mismatch",
    ),
    "bad CRC uncompressed": (
        lambda: _frame(_data_chunk(_GOOD, compressed=False, crc=1)),
        CorruptionError,
        "CRC-32C mismatch",
    ),
    "unknown mandatory chunk": (
        lambda: _frame(_chunk(0x02, b"abcd"), _data_chunk(_GOOD)),
        CorruptionError,
        "unskippable chunk type 0x02",
    ),
    "uncompressed chunk over 64 KiB": (
        lambda: _frame(_data_chunk(b"a" * (MAX_CHUNK_DATA + 1), compressed=False)),
        CorruptionError,
        "outside",
    ),
    "compressed chunk over 64 KiB": (
        lambda: _frame(_data_chunk(b"a" * (MAX_CHUNK_DATA + 1))),
        CorruptionError,
        "more than the 65536",
    ),
    "chunk shorter than its CRC": (
        lambda: _frame(_chunk(0x00, b"ab")),
        CorruptionError,
        "outside",
    ),
    "bad identifier body": (
        lambda: _frame(b"\xff\x06\x00\x00sNaPpZ"),
        CorruptionError,
        "bad stream identifier",
    ),
    "trailing garbage": (
        lambda: _frame(_data_chunk(_GOOD)) + b"TRAILING",
        CorruptionError,
        "unskippable chunk type 0x54",
    ),
    "trailing zeros then a non-zero byte": (
        lambda: _frame(_data_chunk(_GOOD)) + b"\0" * 8 + b"\x01",
        CorruptionError,
        "neither padding nor a chunk",
    ),
    "trailing zeros then another stream": (
        lambda: _frame(_data_chunk(_GOOD)) + b"\0" * 512 + _frame(_data_chunk(_GOOD)),
        CorruptionError,
        "neither padding nor a chunk",
    ),
    "trailing zeros cut short then a non-zero byte": (
        lambda: _frame(_data_chunk(_GOOD)) + b"\0\0\x01",
        TruncatedError,
        "ends inside a chunk",
    ),
    "one to three zeros at the end, a header cut short": (
        lambda: _frame(_data_chunk(_GOOD)) + b"\0\0\0",
        TruncatedError,
        "ends inside a chunk",
    ),
    "cut inside a chunk": (
        lambda: _frame(_data_chunk(_GOOD))[:-5],
        TruncatedError,
        "ends inside a chunk",
    ),
    "cut inside a header": (
        lambda: _frame(_data_chunk(_GOOD), _data_chunk(_GOOD))[
            : -len(_data_chunk(_GOOD)) + 2
        ],
        TruncatedError,
        "ends inside a chunk",
    ),
    "cut inside a skippable chunk": (
        lambda: _frame(_data_chunk(_GOOD), _chunk(0xFE, b"\0" * 100))[:-1],
        TruncatedError,
        "skippable chunk",
    ),
    "raw block with junk after its output": (
        lambda: _frame(
            _chunk(
                0x00,
                masked_crc(crc32c_python(b"A")).to_bytes(4, "little")
                + b"\x01\x00\x41\x00\x42",
            )
        ),
        CorruptionError,
        "refused the raw block",
    ),
    "copy with offset 0": (
        lambda: _frame(
            _chunk(
                0x00,
                masked_crc(crc32c_python(b"\0" * 4)).to_bytes(4, "little")
                + b"\x04\x01\x00",
            )
        ),
        CorruptionError,
        "refused the raw block",
    ),
}


@pytest.mark.parametrize("case", sorted(_DAMAGED))
def test_damage_is_refused(selected: str, case: str) -> None:
    make, error, message = _DAMAGED[case]
    with (
        pytest.raises(error, match=message),
        open_stream(io.BytesIO(make()), format="sz") as stream,
    ):
        stream.read()


@pytest.mark.parametrize("zeros", [4, 5, 512, 70_000])
@pytest.mark.parametrize("isolated", [False, True])
def test_zeros_to_the_end_are_padding(
    selected: str, zeros: int, isolated: bool
) -> None:
    """Zero bytes that run to the end of the file are padding, the zero-tail rule
    of the other codecs (tape, ``dd`` and ``tar`` pad to a block size). A zero
    byte reads as the type of a compressed chunk, and its length 0 was refused.
    Four zeros are needed, since fewer may be a header cut short."""
    data = _frame(_data_chunk(_GOOD)) + b"\0" * zeros
    diagnostics: list[Diagnostic] = []
    isolation = ProcessIsolation.NATIVE_DECODERS if isolated else ProcessIsolation.NONE
    config = ArchiveyConfig(
        process_isolation=isolation, on_diagnostic=diagnostics.append
    )
    with open_stream(io.BytesIO(data), format="sz", config=config) as stream:
        assert stream.read() == _GOOD
    with open_stream(NonSeekableBytesIO(data), format="sz", config=config) as stream:
        assert b"".join(iter(lambda: stream.read(7), b"")) == _GOOD
    assert diagnostics == []


@pytest.mark.parametrize("zeros", [600, 70_000])
def test_a_padded_stream_seeks_to_the_end_and_the_middle(
    selected: str, zeros: int
) -> None:
    """A seek to the end finds the size by reading through the padding; a seek to the
    middle resumes at a chunk boundary and meets the zeros in a fresh decoder."""
    payload = _sample(5 * 60_000, 7)
    data = written_frame(payload) + b"\0" * zeros
    with open_stream(io.BytesIO(data), format="sz", seekable=True) as stream:
        assert stream.seek(0, io.SEEK_END) == len(payload)
        middle = len(payload) // 2 + 123
        assert stream.seek(middle) == middle
        assert stream.read() == payload[middle:]
        assert stream.seek(0, io.SEEK_END) == len(payload)


def test_a_stream_without_its_identifier_is_refused(selected: str) -> None:
    with (
        pytest.raises(CorruptionError, match="does not start with a stream identifier"),
        open_stream(io.BytesIO(_data_chunk(_GOOD)), format="sz") as stream,
    ):
        stream.read()


def test_an_empty_input_is_truncated(selected: str) -> None:
    with (
        pytest.raises(TruncatedError, match="before its stream identifier"),
        open_stream(io.BytesIO(b""), format="sz") as stream,
    ):
        stream.read()


def test_an_identifier_alone_is_an_empty_stream(selected: str) -> None:
    with open_stream(io.BytesIO(STREAM_IDENTIFIER), format="sz") as stream:
        assert stream.read() == b""


# --- the study's repro files ------------------------------------------------------------

_FRAMED_REPROS = {
    "bad-crc.sz": CorruptionError,
    "missing-identifier.sz": CorruptionError,
    "oversized-uncompressed-chunk.sz": CorruptionError,
    "partial-header.sz": TruncatedError,
    "partial-identifier.sz": TruncatedError,
    "unknown-mandatory.sz": CorruptionError,
    "skippable.sz": None,
}


@pytest.mark.parametrize("name", sorted(_FRAMED_REPROS))
def test_study_framed_repros(selected: str, name: str) -> None:
    data = (_REPROS / name).read_bytes()
    error = _FRAMED_REPROS[name]
    if error is None:
        with open_stream(io.BytesIO(data), format="sz") as stream:
            assert stream.read()
        return
    with pytest.raises(error), open_stream(io.BytesIO(data), format="sz") as stream:
        stream.read()


# Raw blocks: what Google Snappy 1.2.2 does with each (the study's table). Both
# backends must do the same.
_RAW_REPROS = {
    "copy-zero-invalid.bin": None,
    "copy4-valid.bin": b"AAAAA",
    "literal-then-junk.bin": None,
    "empty-raw-missing-length.bin": None,
    "zero-length-with-junk.bin": None,
}


@pytest.mark.parametrize("name", sorted(_RAW_REPROS))
def test_study_raw_repros(decode: Callable[[bytes, int], bytes], name: str) -> None:
    block = (_REPROS / name).read_bytes()
    expected = _RAW_REPROS[name]
    if expected is None:
        with pytest.raises(SnappyFormatError):
            decode_raw_chunk(decode, block)
    else:
        assert decode_raw_chunk(decode, block) == expected


# --- picking the backend ----------------------------------------------------------------


class _Refused(Exception):
    pass


def _fake_compress_utils(snappy: bool = True) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        is_available=lambda algorithm: snappy and algorithm == "snappy",
        decompress=lambda block, algorithm, expected_size: b"cu",
        Algorithm=types.SimpleNamespace(snappy="snappy"),
        CompressError=_Refused,
    )


def _fake_cramjam() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        snappy=types.SimpleNamespace(decompress_raw=lambda block: b"cj"),
        DecompressionError=_Refused,
    )


def test_the_first_usable_native_decoder_is_picked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "compress_utils", _fake_compress_utils())
    monkeypatch.setitem(sys.modules, "cramjam", _fake_cramjam())
    native = SnappyNative(DECODERS)
    assert native.libraries_used() == ["compress_utils"]
    assert native.chunk(b"", 2) == (b"cu", -1)
    # The handler's order, not the worker's, decides.
    assert SnappyNative(("cramjam", "compress_utils")).libraries_used() == ["cramjam"]
    # A compress-utils build without Snappy is passed over.
    monkeypatch.setitem(sys.modules, "compress_utils", _fake_compress_utils(False))
    assert SnappyNative(DECODERS).libraries_used() == ["cramjam"]


def test_python_decodes_when_no_native_package_can() -> None:
    chunks, state = _chunks(excluded=frozenset(SnappyHandler.speedups))
    assert isinstance(chunks, LocalChunks)
    assert chunks.decode is decode_raw_python
    assert chunks.crc32c is crc32c_python
    state.lease.release()


def _crc_installed() -> bool:
    return any(native_codec.module_installed(name) for name in CRCS)


def test_isolated_runs_the_native_packages_in_a_child(selected: str) -> None:
    chunks, state = _chunks("NATIVE_DECODERS")
    try:
        if selected == "python" and not _crc_installed():
            assert isinstance(chunks, LocalChunks)
            return
        if selected != "speedups":
            assert isinstance(chunks, NativeChunks)
            assert isinstance(chunks._native, native_codec.ChildNative)
        data = _sample(MAX_CHUNK_DATA)
        assert chunks(True, _raw(data)) == (data, crc32c_python(data))
        assert chunks(False, data) == (data, crc32c_python(data))
        # A block a native package refuses is decided in Python here too.
        for block, expected in _LONG_TAG_LITERALS.items():
            assert chunks(True, block) == (expected, crc32c_python(expected))
        with pytest.raises(SnappyFormatError):
            chunks(True, b"\x05\x09\xff\xff")
    finally:
        state.lease.release()


@pytest.mark.parametrize("error", ["ImportError", "RuntimeError"])
@pytest.mark.parametrize("isolation", ["NONE", "NATIVE_DECODERS"])
def test_a_package_that_cannot_be_imported_is_skipped(
    isolation: str,
    error: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A package that is found but fails to import, however (a missing shared library
    raises ImportError, a broken wheel anything), is skipped and logged, as
    ``LazyOptional.load`` does in core. Only found packages reach the import, so an
    ImportError there never means "not installed"."""
    (tmp_path / "cramjam.py").write_text(f'raise {error}("broken cramjam")\n')
    POOL.close_idle()
    try:
        # Children inherit PYTHONPATH when they start: the idle ones are closed
        # before and after.
        monkeypatch.setenv("PYTHONPATH", str(tmp_path))
        monkeypatch.syspath_prepend(str(tmp_path))
        monkeypatch.delitem(sys.modules, "cramjam", raising=False)
        _use(monkeypatch, "cramjam")
        # The parent caches find_spec per process: an earlier test may have found
        # no cramjam.
        monkeypatch.setattr(native_codec, "module_installed", lambda name: True)
        monkeypatch.setattr(native_codec, "_FAILED", {})
        offered: list[tuple[str, ...]] = []
        real = native_codec.usable_speedups

        def spy(
            names: tuple[str, ...], excluded: frozenset[str], *, in_child: bool
        ) -> tuple[str, ...]:
            offered.append(real(names, excluded, in_child=in_child))
            return offered[-1]

        monkeypatch.setattr(native_codec, "usable_speedups", spy)
        with caplog.at_level(logging.WARNING, logger="archivey.streams"):
            for _ in range(2):  # the second open is not offered cramjam
                usage = ResourceUsageRecorder()
                chunks, state = _chunks(isolation, usage=usage)
                try:
                    assert isinstance(chunks, LocalChunks)
                    assert usage.backends() == ()
                finally:
                    state.lease.release()
        # Warned here, in both places, once.
        assert caplog.text.count("broken cramjam") == 1
        assert [name for name, _ in native_codec._FAILED] == ["cramjam"]
        assert offered == [("cramjam",), ()]
    finally:
        monkeypatch.undo()
        POOL.close_idle()


@pytest.mark.parametrize("isolated", [False, True])
def test_a_compress_utils_built_without_snappy_is_not_used(
    isolated: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """compress-utils was picked whenever it imported. A build without Snappy refused
    every block, so each was decoded twice and the usage record named the wrong
    package; cramjam, when installed, was never tried."""
    POOL.close_idle()
    try:
        use_compress_utils_without_lzo_or_snappy(tmp_path, monkeypatch)
        _hide(monkeypatch, "cramjam", *CRCS)
        usage = ResourceUsageRecorder()
        chunks, state = _chunks("NATIVE_DECODERS" if isolated else "NONE", usage=usage)
        assert isinstance(chunks, LocalChunks)
        state.lease.release()
        assert usage.backends() == ()
        data = _sample(MAX_CHUNK_DATA + 5)
        isolation = (
            ProcessIsolation.NATIVE_DECODERS if isolated else ProcessIsolation.NONE
        )
        config = ArchiveyConfig(process_isolation=isolation)
        with open_stream(
            io.BytesIO(written_frame(data)), format="sz", config=config
        ) as stream:
            assert stream.read() == data
    finally:
        monkeypatch.undo()
        POOL.close_idle()


@pytest.mark.parametrize("isolation", ["NONE", "NATIVE_DECODERS"])
def test_the_packages_used_are_noted(isolation: str) -> None:
    usage = ResourceUsageRecorder()
    _, state = _chunks(isolation, usage=usage)
    state.lease.release()
    used = [
        name for name in SnappyHandler.speedups if native_codec.module_installed(name)
    ]
    # At most one per job, the first installed of each.
    expected = [
        names[0]
        for names in (
            [n for n in used if n in DECODERS],
            [n for n in used if n in CRCS],
        )
        if names
    ]
    assert [(u.name, u.used_for) for u in usage.backends()] == [
        (name, "snappy") for name in expected
    ]


def test_open_stream_reads_through_the_child(selected: str) -> None:
    data = _sample(3 * MAX_CHUNK_DATA + 5)
    config = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    with open_stream(io.BytesIO(written_frame(data)), format="sz", config=config) as s:
        assert s.read() == data


# cramjam refuses a one- or two-byte literal at the end of a block written with a
# longer length tag than it needs; Google Snappy and the Python decoder accept it.
_LONG_TAG_LITERALS = {
    bytes.fromhex("01f40000 00"): b"\x00",
    bytes.fromhex("01f000 41"): b"A",
    bytes.fromhex("02f001 4142"): b"AB",
}


class _FakeNative:
    """A native object whose decoder refuses every block, or returns ``out``."""

    def __init__(self, out: bytes | None, used: list[str]) -> None:
        self._out = out
        self._used = used

    def libraries_used(self) -> list[str]:
        return self._used

    def chunk(self, body: bytes, size: int) -> tuple[bytes, int] | None:
        return None if self._out is None else (self._out, -1)


@pytest.mark.parametrize("block", sorted(_LONG_TAG_LITERALS))
@pytest.mark.parametrize("out", [None, b"wrong length"], ids=["refused", "wrong"])
def test_a_block_a_native_package_refuses_is_decided_in_python(
    block: bytes, out: bytes | None
) -> None:
    expected = _LONG_TAG_LITERALS[block]
    chunks = NativeChunks(_FakeNative(out, ["compress_utils"]), LocalChunks())
    assert chunks(True, block) == (expected, crc32c_python(expected))
    with pytest.raises(SnappyFormatError, match="Python decoder"):
        chunks(True, b"\x04\x01\x00")


class PanicException(BaseException):
    """What PyO3 raises for a Rust panic, found by its module and name."""


PanicException.__module__ = "pyo3_runtime"


class _FakeSpeedups:
    """``archivey_speedups`` with its two Snappy kernels, in Python, and their calls."""

    KERNELS: ClassVar[dict[str, int]] = {"crc32c": 1, "snappy": 1}

    class CodecError(ValueError): ...

    class CorruptDataError(CodecError): ...

    class TruncatedDataError(CodecError): ...

    class UnsupportedDataError(CodecError): ...

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.block_error: BaseException | None = None
        self.crc_error: BaseException | None = None
        self.snappy = types.SimpleNamespace(decompress=self._block)

    def _block(self, block: bytes, *, out_size: int) -> bytes:
        self.calls.append("snappy")
        if self.block_error is not None:
            raise self.block_error
        return decode_raw_python(block, out_size)

    def crc32c(self, data: bytes, value: int = 0, /) -> int:
        self.calls.append("crc32c")
        if self.crc_error is not None:
            raise self.crc_error
        return crc32c_python(data)


@pytest.fixture
def fake_speedups(monkeypatch: pytest.MonkeyPatch) -> _FakeSpeedups:
    module = _FakeSpeedups()
    package = deps.LazyOptional(OptionalLibrary.ARCHIVEY_SPEEDUPS, present=True)
    package._module = module  # type: ignore[assignment]
    monkeypatch.setattr(deps, "archivey_speedups", package)
    monkeypatch.setattr(_select, "_too_old_logged", set())
    return module


@pytest.mark.parametrize(
    ("packages", "expected"),
    [
        ((), ["snappy", "crc32c"]),
        (("compress_utils",), ["crc32c"]),
        (("google_crc32c",), ["snappy"]),
        (("compress_utils", "google_crc32c"), []),
    ],
)
def test_speedups_does_the_jobs_no_package_does(
    packages: tuple[str, ...],
    expected: list[str],
    fake_speedups: _FakeSpeedups,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in packages:
        importorskip(name)
    _use(monkeypatch, *packages)
    data = _sample(1000)
    with open_stream(io.BytesIO(written_frame(data)), format="sz") as stream:
        assert stream.read() == data
    assert fake_speedups.calls == expected
    usage = ResourceUsageRecorder()
    _, state = _chunks(usage=usage)
    state.lease.release()
    used = {use.name for use in usage.backends()}
    assert used == {*packages, *(["archivey_speedups"] if expected else [])}


@pytest.mark.parametrize("case", ["excluded", "an old kernel"])
def test_python_reads_where_the_speedups_cannot_run(
    case: str, fake_speedups: _FakeSpeedups, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch)
    excluded: frozenset[str] = frozenset()
    if case == "excluded":
        excluded = frozenset({"archivey_speedups"})
    else:
        monkeypatch.setattr(fake_speedups, "KERNELS", {"crc32c": 0}, raising=False)
    chunks, state = _chunks(excluded=excluded)
    state.lease.release()
    assert isinstance(chunks, LocalChunks)
    assert chunks.decode is decode_raw_python
    assert chunks.crc32c is crc32c_python


@pytest.mark.parametrize(
    "error", [_FakeSpeedups.CorruptDataError("damaged"), PanicException("bug")]
)
def test_a_block_the_speedup_refuses_is_decided_in_python(
    error: BaseException, fake_speedups: _FakeSpeedups, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As for the native packages, so a fault of the speedup's own costs no data."""
    _use(monkeypatch)
    fake_speedups.block_error = error
    data = _sample(1000)
    with open_stream(io.BytesIO(written_frame(data)), format="sz") as stream:
        assert stream.read() == data
    bad = _frame(_chunk(0x00, bytes(4) + b"\x04\x01\x00"))
    with (
        pytest.raises(CorruptionError, match="the Python decoder refused"),
        open_stream(io.BytesIO(bad), format="sz") as stream,
    ):
        stream.read()


def test_a_panic_in_the_crc_speedup_is_corruption(
    fake_speedups: _FakeSpeedups, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch)
    fake_speedups.crc_error = PanicException("index out of bounds")
    with (
        pytest.raises(CorruptionError, match="CRC-32C decoder failed"),
        open_stream(io.BytesIO(written_frame(b"abc")), format="sz") as stream,
    ):
        stream.read()


def test_the_speedups_crc32c_matches_python() -> None:
    package = importorskip("archivey_speedups")
    for size in (0, 1, 15, 16, 17, 4096, 65536):
        data = os.urandom(size)
        assert package.crc32c(data) == crc32c_python(data)


def test_every_backend_reads_the_long_tag_literals(selected: str) -> None:
    for block, data in _LONG_TAG_LITERALS.items():
        crc = masked_crc(crc32c_python(data)).to_bytes(4, "little")
        stream = _frame(_chunk(0x00, crc + block))
        with open_stream(io.BytesIO(stream), format="sz") as reader:
            assert reader.read() == data


@pytest.mark.parametrize("library", CRCS)
def test_each_native_crc32c_matches_python(library: str) -> None:
    importorskip(library)
    native = SnappyNative((library,))
    assert native.libraries_used() == [library]
    for size in (0, 1, 9, 4096, 65536):
        data = os.urandom(size)
        assert native.chunk(data, -1) == (b"", crc32c_python(data))


def test_google_crc32c_without_its_c_extension_is_not_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # google-crc32c imports without its C extension and then runs its own Python CRC,
    # slower than archivey's: that module must fall through to the next choice.
    def value(data: bytes) -> int:
        raise AssertionError("google-crc32c's Python fallback was used")

    fallback = types.SimpleNamespace(implementation="python", value=value)
    monkeypatch.setitem(sys.modules, "google_crc32c", fallback)
    assert SnappyNative(("google_crc32c",)).libraries_used() == []
