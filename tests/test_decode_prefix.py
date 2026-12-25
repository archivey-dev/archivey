"""The bytes a damaged stream gives before its error.

``dev-docs/topics/member-streams.md`` §2: each decoder call is fed the compressed input
up to the next 64 KiB boundary from the decoder's start and asks for what the read asks,
at most 1 MiB on a file and 64 KiB on a pipe. On a source that can seek, a call that
raises is decoded again to the failing byte, so every bounded read size gets every byte
the decoder gives before its error. A pipe loses at most the call that failed. These
tests fail with read-size-scaled feeding (``read(n)`` fed ``min(n, 1 MiB)`` of input and
asked ``n`` bytes per call).
"""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import random
import tarfile
import zlib
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from archivey import open_archive, open_stream
from archivey.config import ProcessIsolation
from archivey.exceptions import ArchiveyError, TruncatedError
from archivey.internal.config import AcceleratorMode, StreamConfig
from archivey.internal.streams.codecs import (
    Codec,
    CodecParams,
    deflate_decoder,
    deps,
    open_codec_stream,
)
from archivey.internal.streams.codecs.bzip2_blocks import Bzip2BlockDecompressor
from archivey.internal.streams.codecs.deflate_decoder import GzipDecoder, ZlibDecoder
from archivey.internal.streams.decompressor_stream import probe_streams
from archivey.internal.streams.native_memory import ZLIB_COPY_LEAKS
from tests.conftest import importorskip, requires, requires_for
from tests.streams_util import NonSeekableBytesIO, ShortReadNonSeekable
from tests.test_salvage_segments_xz import _stream as _xz_blocks


def _text(size: int, seed: int) -> bytes:
    rng = random.Random(seed)
    words = [
        bytes(rng.choice(b"abcdefghij") for _ in range(rng.randint(2, 9)))
        for _ in range(500)
    ]
    out = bytearray()
    while len(out) < size:
        out += rng.choice(words) + b" "
    return bytes(out[:size])


PAYLOAD = _text(3_000_000, 1)


def _damage(data: bytes, at: float) -> bytes:
    pos = int(len(data) * at)
    junk = random.Random(7).randbytes(64)
    return data[:pos] + junk + data[pos + 64 :]


def _zstd(data: bytes) -> bytes:
    zstd = deps.zstd.load()
    if zstd is None:
        pytest.skip("no zstd module")
    return zstd.compress(data)


CODECS: dict[str, tuple[Codec, Callable[[bytes], bytes]]] = {
    "gzip": (Codec.GZIP, lambda d: gzip.compress(d, mtime=0)),
    "xz": (Codec.XZ, lambda d: lzma.compress(d, format=lzma.FORMAT_XZ)),
    # Level 1: 100 kB blocks, so damage halfway leaves whole blocks before it.
    "bzip2": (Codec.BZIP2, lambda d: bz2.compress(d, 1)),
    "zstd": (Codec.ZSTD, _zstd),
}

_CONFIG = StreamConfig(
    use_rapidgzip=AcceleratorMode.OFF, use_indexed_bzip2=AcceleratorMode.OFF
)


def _prefix(
    source: Any, codec: Codec, size: int, config: StreamConfig = _CONFIG
) -> tuple[int, str | None]:
    """Bytes read in ``read(size)`` steps before the stream raised, and the error type."""
    got = 0
    with open_codec_stream(codec, source, config=config) as stream:
        try:
            while chunk := stream.read(size):
                got += len(chunk)
        except ArchiveyError as exc:
            return got, type(exc).__name__
    return got, None


@pytest.mark.parametrize("name", list(CODECS))
def test_every_bounded_read_size_gets_the_same_prefix(name: str) -> None:
    codec, compress = CODECS[name]
    damaged = _damage(compress(PAYLOAD), 0.5)
    expected = _prefix(io.BytesIO(damaged), codec, 65536)
    assert expected[1] is not None, "the damage must surface as an error"
    for size in (61, 4096, 100_000, 1 << 20, 5 << 20):
        assert _prefix(io.BytesIO(damaged), codec, size) == expected, size


def _raw_deflate(data: bytes) -> bytes:
    compressor = zlib.compressobj(wbits=-15)
    return compressor.compress(data) + compressor.flush()


_DEFLATE_FAMILY: dict[str, tuple[Codec, Callable[[bytes], bytes]]] = {
    "gzip": CODECS["gzip"],
    "zlib": (Codec.ZLIB, zlib.compress),
    "deflate": (Codec.DEFLATE, lambda d: _raw_deflate(d)),
}


_DEFLATE_WBITS = {"gzip": 31, "zlib": zlib.MAX_WBITS, "deflate": -zlib.MAX_WBITS}


# Under PyPy the deflate decoders take no ``decompressobj.copy()`` on a pipe, because
# PyPy leaks part of every copy (dev-docs/known-issues.md §"PyPy: native decoder
# memory"): a pipe loses the failing call's bytes there, as with a decoder in a child.
_DEFLATE_COPIES = pytest.mark.skipif(
    ZLIB_COPY_LEAKS, reason="no zlib copies where copy() leaks (PyPy)"
)


@_DEFLATE_COPIES
@pytest.mark.parametrize("name", list(_DEFLATE_FAMILY))
@pytest.mark.parametrize("size", [512, 1 << 20])
def test_deflate_from_a_pipe_gets_every_byte_before_the_error(
    name: str, size: int
) -> None:
    """A pipe cannot be decoded again, but zlib's state can be copied before each
    call: the copy decodes the failing call's input again to the error."""
    codec, _ = _DEFLATE_FAMILY[name]
    good = PAYLOAD[:500_000]
    compressor = zlib.compressobj(wbits=_DEFLATE_WBITS[name])
    # A full flush ends on a byte boundary, so the next byte is a block header:
    # 0x07 is a final block of the reserved type 3, which every inflater refuses.
    # Damage at a random spot can decode on in raw deflate, which has no checksum,
    # and where it stops depends on the zlib build.
    damaged = (
        compressor.compress(good)
        + compressor.flush(zlib.Z_FULL_FLUSH)
        + b"\x07"
        + bytes(64)
    )
    expected = _prefix(io.BytesIO(damaged), codec, 1 << 20)
    # zlib, asked for one byte per call, can meet the bad header before it hands
    # out the last good byte; the file path decodes again that way too.
    assert expected[1] is not None
    assert len(good) - 1 <= expected[0] <= len(good)
    assert _prefix(NonSeekableBytesIO(damaged), codec, size) == expected


@_DEFLATE_COPIES
def test_a_second_gzip_member_from_a_pipe_gets_every_byte_before_the_error() -> None:
    first = _text(200_000, 2)
    data = gzip.compress(first, mtime=0) + _damage(
        gzip.compress(PAYLOAD[:500_000], mtime=0), 0.5
    )
    expected = _prefix(io.BytesIO(data), Codec.GZIP, 1 << 20)
    assert expected[0] > len(first)
    assert _prefix(NonSeekableBytesIO(data), Codec.GZIP, 1 << 20) == expected


@pytest.mark.parametrize("decoder_type", [ZlibDecoder, GzipDecoder])
def test_an_unbounded_inflate_step_is_not_replayed(
    decoder_type: type[ZlibDecoder | GzipDecoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unbounded read raises without the prefix, so the step takes no copy:
    replaying a high-ratio step one byte per call costs millions of calls."""
    if decoder_type is GzipDecoder:
        decoder: ZlibDecoder | GzipDecoder = GzipDecoder()
        good = gzip.compress(b"\0" * (8 << 20), mtime=0)
    else:
        decoder = ZlibDecoder(zlib.MAX_WBITS)
        good = zlib.compress(b"\0" * (8 << 20))
    damaged = good[:-1] + bytes([good[-1] ^ 1])  # the trailing checksum
    decoder.keep_output_before_errors()
    replays: list[int] = []
    monkeypatch.setattr(
        deflate_decoder,
        "_decode_to_error",
        lambda *args: replays.append(1) or b"",
    )
    with pytest.raises(ArchiveyError):
        decoder.feed(damaged, -1)
        decoder.flush()
    assert replays == []


class _CountsCopies:
    """A ``decompressobj`` that counts its ``copy()`` calls."""

    def __init__(self, inner: Any, copies: list[int]) -> None:
        self._inner = inner
        self._copies = copies

    def copy(self) -> Any:
        self._copies.append(1)
        return self._inner.copy()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _fed_in_pieces(
    decoder_type: type[ZlibDecoder | GzipDecoder],
    data: bytes,
    piece: int,
    copies: list[int],
    *,
    unbounded_at: int | None = None,
) -> tuple[bytes, int, int]:
    """What a decoder that keeps the output before errors gives from ``data`` fed in
    ``piece``-byte feeds of at most 64 KiB of output each, before it raises: the bytes,
    the feeds that returned, and the bytes the failing feed handed back. That feed meets
    the error, returns the bytes before it and keeps the error; the feed after it
    raises. The feed at offset ``unbounded_at`` asks for all its output."""
    decoder: ZlibDecoder | GzipDecoder = (
        GzipDecoder() if decoder_type is GzipDecoder else ZlibDecoder(zlib.MAX_WBITS)
    )
    decoder._decomp = _CountsCopies(decoder._decomp, copies)
    decoder.keep_output_before_errors()
    got = bytearray()
    steps = recovered = 0
    with pytest.raises(ArchiveyError):
        for i in range(0, len(data), piece):
            limit = -1 if i == unbounded_at else 1 << 16
            out = decoder.feed(data[i : i + piece], limit).data
            got += out
            steps += 1
            if decoder._raise_next is not None:
                recovered = len(out)
        decoder.flush()
    return bytes(got), steps, recovered


def _damaged_stream(decoder_type: type[ZlibDecoder | GzipDecoder]) -> bytes:
    if decoder_type is GzipDecoder:
        return _damage(gzip.compress(PAYLOAD[:30_000], mtime=0), 0.5)
    return _damage(zlib.compress(PAYLOAD[:30_000]), 0.5)


@pytest.mark.parametrize("decoder_type", [ZlibDecoder, GzipDecoder])
def test_one_byte_steps_share_a_copy(
    decoder_type: type[ZlibDecoder | GzipDecoder],
) -> None:
    """A source that returns one byte per read makes one step per byte. The steps share
    one ``decompressobj.copy()`` up to the replay bounds instead of taking one each:
    under PyPy each copy stays allocated, and part of it is never freed."""
    copies: list[int] = []
    got, steps, _ = _fed_in_pieces(
        decoder_type, _damaged_stream(decoder_type), 1, copies
    )
    assert got
    assert steps > 4 * deflate_decoder.REPLAY_MAX_STEPS
    assert len(copies) <= steps // deflate_decoder.REPLAY_MAX_STEPS + 1


@_DEFLATE_COPIES
@pytest.mark.parametrize("unbounded", [False, True], ids=["bounded", "one-unbounded"])
@pytest.mark.parametrize("decoder_type", [ZlibDecoder, GzipDecoder])
def test_the_replay_hands_back_what_a_copy_per_step_does(
    decoder_type: type[ZlibDecoder | GzipDecoder],
    unbounded: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failing step decodes again from the shared copy through every step since
    it, so it hands back the bytes a copy taken just before it would. An unbounded step
    in between moves the decoder without being recorded, so the next bounded step takes
    a fresh copy. The pieces are large enough that the failing step hands bytes back,
    so a replay from the wrong state shows in them."""
    damaged = _damaged_stream(decoder_type)
    piece = 64
    unbounded_at = (len(damaged) // 4) // piece * piece if unbounded else None
    copies: list[int] = []
    shared = _fed_in_pieces(
        decoder_type, damaged, piece, copies, unbounded_at=unbounded_at
    )
    assert shared[2] > 0
    assert len(copies) < shared[1] // 2
    monkeypatch.setattr(deflate_decoder, "REPLAY_MAX_STEPS", 1)
    per_step: list[int] = []
    assert (
        _fed_in_pieces(
            decoder_type, damaged, piece, per_step, unbounded_at=unbounded_at
        )
        == shared
    )


@pytest.mark.parametrize("decoder_type", [ZlibDecoder, GzipDecoder])
def test_under_pypy_a_pipe_takes_no_copy_and_loses_at_most_the_failing_call(
    decoder_type: type[ZlibDecoder | GzipDecoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under PyPy the decoders take no copy, and a damaged pipe hands back what the
    feeds before the failing one gave. Both interpreters run it with the flag patched;
    the reference keeps copies, which PyPy can take, only not without a leak."""
    damaged = _damaged_stream(decoder_type)
    monkeypatch.setattr(deflate_decoder, "ZLIB_COPY_LEAKS", False)
    kept = _fed_in_pieces(decoder_type, damaged, 64, [])
    monkeypatch.setattr(deflate_decoder, "ZLIB_COPY_LEAKS", True)
    copies: list[int] = []
    got, steps, recovered = _fed_in_pieces(decoder_type, damaged, 64, copies)
    assert copies == []
    assert recovered == 0
    assert steps == kept[1] - 1
    assert got == kept[0][: len(got)]
    assert len(kept[0]) - len(got) == kept[2]


@pytest.mark.parametrize("name", ["gzip", "xz"])
def test_a_pipe_loses_at_most_one_call(name: str) -> None:
    """A pipe cannot be decoded again: a read loses at most the decoder call that
    failed, which asks for what the read asks, up to 64 KiB. Short source reads give
    no fewer bytes than that bound allows."""
    codec, compress = CODECS[name]
    damaged = _damage(compress(PAYLOAD), 0.5)
    whole = _prefix(io.BytesIO(damaged), codec, 1 << 20)
    large = _prefix(NonSeekableBytesIO(damaged), codec, 1 << 20)
    small = _prefix(NonSeekableBytesIO(damaged), codec, 512)
    assert large[1] == small[1] == whole[1] is not None
    assert whole[0] - 65536 <= large[0] <= small[0] <= whole[0]
    assert whole[0] - 512 <= small[0]
    short = _prefix(ShortReadNonSeekable(damaged, 1000), codec, 512)  # type: ignore[arg-type]
    assert short[1] == whole[1]
    assert whole[0] - 512 <= short[0] <= whole[0]


_RAW: dict[Codec, Callable[[], Any]] = {
    Codec.GZIP: lambda: zlib.decompressobj(31),
    Codec.XZ: lzma.LZMADecompressor,
    # One block at a time, as the codec decodes it: a block's bytes come out only once
    # its CRC passed.
    Codec.BZIP2: Bzip2BlockDecompressor,
}


def _exact_prefix(data: bytes, codec: Codec) -> int:
    """Bytes a decoder gives before its error, asked for one output byte per call.

    A standard-library decoder is driven directly (one-byte reads through the stream
    stack take seconds per 100 kB); the others through the stream, under
    ``probe_streams`` so nothing is handed back or decoded again.
    """
    if codec in _RAW:
        return _raw_exact_prefix(data, _RAW[codec]())
    got = 0
    with (
        probe_streams(),
        open_codec_stream(codec, io.BytesIO(data), config=_CONFIG) as stream,
    ):
        try:
            while stream.read(1):
                got += 1
        except ArchiveyError:
            pass
    return got


def _raw_exact_prefix(data: bytes, decoder: Any) -> int:
    got = 0
    zlib_like = hasattr(decoder, "unconsumed_tail")
    pending = data
    try:
        while not decoder.eof:
            out = decoder.decompress(pending, 1)
            got += len(out)
            if zlib_like:
                pending = decoder.unconsumed_tail
                if not out and not pending:
                    break
            else:
                pending = b""
                if not out and decoder.needs_input:
                    break
    except (OSError, EOFError, zlib.error, lzma.LZMAError):
        pass
    return got


@pytest.mark.parametrize("name", list(CODECS))
def test_a_file_gets_every_byte_before_the_error(name: str) -> None:
    codec, compress = CODECS[name]
    damaged = _damage(compress(PAYLOAD[:300_000]), 0.5)
    got, error = _prefix(io.BytesIO(damaged), codec, 1 << 20)
    assert error is not None
    assert got == _exact_prefix(damaged, codec)


def test_damage_in_the_second_gzip_member_keeps_the_first_whole() -> None:
    first = _text(500_000, 2)
    data = gzip.compress(first, mtime=0) + _damage(gzip.compress(PAYLOAD, mtime=0), 0.5)
    expected = _prefix(io.BytesIO(data), Codec.GZIP, 65536)
    assert expected[1] is not None
    assert expected[0] > len(first)
    for size in (61, 1 << 20):
        assert _prefix(io.BytesIO(data), Codec.GZIP, size) == expected


def test_a_whole_stream_read_raises_without_a_prefix() -> None:
    damaged = _damage(gzip.compress(PAYLOAD, mtime=0), 0.5)
    source = io.BytesIO(damaged)
    with (
        open_codec_stream(Codec.GZIP, source, config=_CONFIG) as stream,
        pytest.raises(ArchiveyError),
    ):
        stream.read()


def test_rapidgzip_gives_the_same_prefix_as_the_standard_library() -> None:
    pytest.importorskip("rapidgzip")
    compressed = gzip.compress(PAYLOAD, mtime=0)
    rng = random.Random(8)
    at = rng.randrange(100_000, len(compressed) - 100_000)
    damaged = compressed[:at] + rng.randbytes(64) + compressed[at + 64 :]
    expected = _prefix(io.BytesIO(damaged), Codec.GZIP, 65536)
    assert expected[1] is not None, "the damage must surface as an error"
    on = replace(_CONFIG, use_rapidgzip=AcceleratorMode.ON)
    for size in (61, 65536, 1 << 20):
        assert _prefix(io.BytesIO(damaged), Codec.GZIP, size, on) == expected, size


@requires("archivey_compressors")
@pytest.mark.parametrize("size", [512, 1 << 20])
@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_lzop_hands_back_the_blocks_before_a_damaged_one(size: int, pipe: bool) -> None:
    """The in-house lzop decoder decodes the next block once a block's output is
    handed out; a damaged next block must not take the good block's tail with it."""
    from tests.lzop_build import make_lzop

    data = _text(600_000, 4)
    damaged = bytearray(make_lzop(data))  # stored 256 KiB blocks
    damaged[len(damaged) - 1000] ^= 0xFF  # inside the third block
    source = NonSeekableBytesIO(bytes(damaged)) if pipe else io.BytesIO(bytes(damaged))
    assert _prefix(source, Codec.LZOP, size) == (2 * 256 * 1024, "CorruptionError")


def _bad_code(data: bytes, at: float) -> bytes:
    """``data`` with eight bytes of set bits at ``at``: an LZW code past the table."""
    damaged = bytearray(data)
    pos = int(len(damaged) * at)
    damaged[pos : pos + 8] = b"\xff" * 8
    return bytes(damaged)


def _unix_compress(data: bytes) -> bytes:
    from tests.streams_util import make_unix_compress

    return make_unix_compress(data)


def _shrink(data: bytes) -> bytes:
    from tests.zip_legacy_build import shrink

    return shrink(data)[0]


@requires("archivey_legacy_formats")
@pytest.mark.parametrize(
    ("codec", "compress"),
    [
        pytest.param(Codec.UNIX_COMPRESS, _unix_compress, marks=requires("ncompress")),
        (Codec.SHRINK, _shrink),
    ],
    ids=["unix_compress", "shrink"],
)
@pytest.mark.parametrize("size", [512, 1 << 20])
def test_lzw_decoders_hand_back_every_byte_before_a_bad_code(
    codec: Codec, compress: Callable[[bytes], bytes], size: int
) -> None:
    """The in-house LZW decoders (.Z and ZIP Shrink) decode a whole input slice per
    call; a bad code in it must not take the bytes before it along, even from a pipe,
    where nothing can be decoded again."""
    damaged = _bad_code(compress(_text(300_000, 4)), 0.5)
    expected = _exact_prefix(damaged, codec)
    assert 0 < expected < 300_000
    pipe = _prefix(NonSeekableBytesIO(damaged), codec, size)
    assert pipe == (expected, "CorruptionError")


def test_an_interrupt_during_the_second_decode_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Ctrl-C while a failed call is decoded again is not held behind the bytes a
    large read already gathered."""
    from archivey.internal.streams.decompressor_stream import DecompressorStream

    real = DecompressorStream._redecode_step
    calls = 0

    def interrupt_on_third(self: Any, decoder: Any, max_length: int) -> Any:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise KeyboardInterrupt
        return real(self, decoder, max_length)

    monkeypatch.setattr(DecompressorStream, "_redecode_step", interrupt_on_third)
    damaged = _damage(gzip.compress(PAYLOAD, mtime=0), 0.5)
    with (
        open_codec_stream(Codec.GZIP, io.BytesIO(damaged), config=_CONFIG) as stream,
        pytest.raises(KeyboardInterrupt),
    ):
        while stream.read(5 << 20):
            pass
    assert calls == 3


def _bzip3(data: bytes) -> bytes:
    from bz3.backends import BZ3Compressor

    compressor = BZ3Compressor(65 << 10)
    return compressor.compress(data) + compressor.flush()


def _ppmd8(data: bytes) -> bytes:
    import pyppmd

    encoder = pyppmd.Ppmd8Encoder(6, 1 << 20, 0)
    return encoder.encode(data) + encoder.flush(True)


_PROBED: dict[str, tuple[Codec, Callable[[bytes], bytes]]] = {
    **CODECS,
    "bzip3": (Codec.BZIP3, _bzip3),
    "ppmd": (Codec.PPMD, _ppmd8),
}


def _probed_prefix(
    data: bytes, codec: Codec, size: int, config: StreamConfig
) -> tuple[int, str | None]:
    params = CodecParams()
    if codec is Codec.PPMD:
        params = CodecParams(ppmd_order=6, ppmd_mem_size=1 << 20, pack_size=len(data))
    got = 0
    with open_codec_stream(
        codec, io.BytesIO(data), config=config, params=params
    ) as stream:
        try:
            while chunk := stream.read(size):
                got += len(chunk)
        except ArchiveyError as exc:
            return got, type(exc).__name__
    return got, None


@pytest.mark.parametrize(
    "name",
    [
        *CODECS,
        pytest.param("bzip3", marks=requires("bz3")),
        pytest.param("ppmd", marks=requires("pyppmd")),
    ],
)
def test_probes_find_the_byte_one_byte_calls_find(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-decode searches for the failing byte with probes of many bytes; it hands
    back exactly the bytes a decode asking for one byte per call hands back, wherever
    the damage falls in the read."""
    from archivey.internal.streams import decompressor_stream

    codec, compress = _PROBED[name]
    # In process: one-byte calls to a child process take about 2 ms each.
    config = replace(_CONFIG, process_isolation=ProcessIsolation.NONE)
    packed = compress(PAYLOAD[:400_000])
    rng = random.Random(name)
    real_probe = decompressor_stream._redecode_probe
    for _ in range(4):
        at = rng.randrange(len(packed) // 10, len(packed) - 100)
        damaged = packed[:at] + rng.randbytes(16) + packed[at + 16 :]
        # The one-byte decode runs once, in 4096-byte reads, and every read size must
        # match it (on a seekable source each bounded read size gets the same bytes).
        # In 64 KiB reads it would make up to 64 Ki one-byte calls per damage, and
        # pyppmd hands each call to its own decoding thread: about 50 µs per call
        # idle, and past the 60 s test timeout on a loaded machine.
        monkeypatch.setattr(decompressor_stream, "_redecode_probe", lambda *_: 1)
        one_byte = _probed_prefix(damaged, codec, 4096, config)
        assert one_byte[1] is not None, "the damage must surface as an error"
        monkeypatch.setattr(decompressor_stream, "_redecode_probe", real_probe)
        for size in (4096, 65536):
            assert _probed_prefix(damaged, codec, size, config) == one_byte, (at, size)


def test_a_large_read_finds_the_failing_byte_in_few_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 1 MiB read that meets damage far into the read does not ask for one byte per
    call up to it: the probes take a few restarts and a few thousand calls. One byte
    per call cost about 1 µs each in process and 0.1 to 2 ms each to a child process
    (PPMd, bzip3)."""
    from archivey.internal.streams.decompressor_stream import DecompressorStream

    counts = {"restarts": 0, "calls": 0}
    restart, step = (
        DecompressorStream._redecode_restart,
        DecompressorStream._redecode_step,
    )

    def counting_restart(self: Any, *args: Any) -> Any:
        counts["restarts"] += 1
        return restart(self, *args)

    def counting_step(self: Any, *args: Any) -> Any:
        counts["calls"] += 1
        return step(self, *args)

    monkeypatch.setattr(DecompressorStream, "_redecode_restart", counting_restart)
    monkeypatch.setattr(DecompressorStream, "_redecode_step", counting_step)
    codec, compress = CODECS["xz"]
    damaged = _damage(compress(PAYLOAD), 0.5)
    got, error = _prefix(io.BytesIO(damaged), codec, 1 << 20)
    assert error is not None
    assert got % (1 << 20) > 100_000, "the damage must be far into the read"
    assert counts["restarts"] <= 8
    assert counts["calls"] <= 4096


_NO_RECOVERY = replace(_CONFIG, redecode_before_damage=False)


@pytest.mark.parametrize("name", list(CODECS))
def test_recovery_off_does_not_decode_again(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``redecode_before_damage=False``: the read that meets the damage raises the same
    error with no second decode, and the bytes the failing decoder call gave before
    it are lost."""
    from archivey.internal.streams.decompressor_stream import DecompressorStream

    codec, compress = CODECS[name]
    damaged = _damage(compress(PAYLOAD), 0.5)
    recovered = _prefix(io.BytesIO(damaged), codec, 1 << 20)
    restarts = 0
    real = DecompressorStream._redecode_restart

    def counting(self: Any, *args: Any) -> Any:
        nonlocal restarts
        restarts += 1
        return real(self, *args)

    monkeypatch.setattr(DecompressorStream, "_redecode_restart", counting)
    got, error = _prefix(io.BytesIO(damaged), codec, 1 << 20, _NO_RECOVERY)
    assert restarts == 0
    assert error == recovered[1]
    # The calls before the failing one still come back; the failing call's are lost.
    # bzip2 and zstd fail at a block or frame start, where that call gave nothing.
    assert recovered[0] - (1 << 20) <= got <= recovered[0]
    if name in ("gzip", "xz"):
        assert got < recovered[0]


@_DEFLATE_COPIES
def test_recovery_off_takes_no_deflate_copy_on_a_pipe() -> None:
    """On a pipe the deflate decoder keeps the bytes before an error by copying its
    state before each call; with recovery off it takes no copy, so the failing call's
    bytes are lost there too."""
    damaged = _damage(gzip.compress(PAYLOAD, mtime=0), 0.5)
    kept = _prefix(NonSeekableBytesIO(damaged), Codec.GZIP, 1 << 20)
    lost = _prefix(NonSeekableBytesIO(damaged), Codec.GZIP, 1 << 20, _NO_RECOVERY)
    assert lost[1] == kept[1] is not None
    assert lost[0] < kept[0]


def _lzop(data: bytes) -> bytes:
    from tests.lzop_build import make_lzop

    return make_lzop(data)


@requires_for("archivey_compressors", "lzop")
@requires_for("archivey_legacy_formats", "unix_compress", "shrink")
@pytest.mark.parametrize(
    ("codec", "compress"),
    [
        pytest.param(Codec.BZIP3, _bzip3, marks=requires("bz3")),
        (Codec.LZOP, _lzop),
        pytest.param(Codec.UNIX_COMPRESS, _unix_compress, marks=requires("ncompress")),
        (Codec.SHRINK, _shrink),
    ],
    ids=["bzip3", "lzop", "unix_compress", "shrink"],
)
def test_a_decoder_that_holds_back_errors_is_not_decoded_again(
    codec: Codec, compress: Callable[[bytes], bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    """These decoders hand out every byte before an error before they raise it, so a
    file gets those bytes with no second decode: it would find nothing more."""
    from archivey.internal.streams.decompressor_stream import DecompressorStream

    restarts = 0
    real = DecompressorStream._redecode_restart

    def counting(self: Any, *args: Any) -> Any:
        nonlocal restarts
        restarts += 1
        return real(self, *args)

    damaged = _bad_code(compress(_text(600_000, 4)), 0.6)
    expected = _exact_prefix(damaged, codec)
    assert 0 < expected < 600_000
    monkeypatch.setattr(DecompressorStream, "_redecode_restart", counting)
    for size in (4096, 1 << 20):
        assert _prefix(io.BytesIO(damaged), codec, size) == (
            expected,
            "CorruptionError",
        ), size
    assert restarts == 0


@requires("archivey_compressors")
@pytest.mark.parametrize("size", [4096, 1 << 20])
@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_damaged_second_stream_start_keeps_the_first_stream(
    size: int, pipe: bool
) -> None:
    """A second lzop stream whose magic is damaged raises only after the first
    stream's bytes are handed out, from a file and from a pipe: the decoder holds that
    error back too, so nothing decodes the file again for them."""
    first = _lzop(_text(200_000, 4))
    second = bytearray(_lzop(_text(200_000, 5)))
    second[8] ^= 0xFF  # the last byte of the 9-byte magic
    damaged = first + bytes(second)
    expected = _exact_prefix(damaged, Codec.LZOP)
    assert expected == 200_000
    source = NonSeekableBytesIO(damaged) if pipe else io.BytesIO(damaged)
    assert _prefix(source, Codec.LZOP, size) == (expected, "CorruptionError")


def test_small_reads_of_a_cut_lz4_frame_get_every_decoded_byte() -> None:
    """python-lz4 asks for input once it has taken what it was given, also while it
    holds output past ``max_length``. In a frame cut right after a block that output
    comes before the ``TruncatedError``, as it does for one large read."""
    lz4_frame = importorskip("lz4.frame")
    data = b"".join(b"line %d\n" % i for i in range(20_000))[:150_000]
    # Without a checksum the frame ends with a 4-byte end mark: cut before it.
    raw = lz4_frame.compress(data)[:-4]

    def delivered(n: int) -> int:
        got = b""
        with (
            open_stream(io.BytesIO(raw), format="lz4", seekable=True) as stream,
            pytest.raises(TruncatedError),
        ):
            while True:
                chunk = stream.read(n)
                assert chunk, "a cut frame ended with no error"
                got += chunk
        assert got == data[: len(got)]
        return len(got)

    assert delivered(1 << 20) == len(data)
    assert delivered(1000) == len(data)


def _flip(blob: bytes, at: int) -> bytes:
    return blob[:at] + bytes([blob[at] ^ 0x55]) + blob[at + 1 :]


@pytest.mark.parametrize("isolated", [False, True], ids=["in-process", "child"])
@pytest.mark.parametrize("check", [lzma.CHECK_NONE, lzma.CHECK_CRC32, lzma.CHECK_CRC64])
@pytest.mark.parametrize("damaged", ["block header", "index", "footer", "next stream"])
def test_an_intact_xz_block_before_the_damage_reads_whole(
    damaged: str, check: int, isolated: bool
) -> None:
    """liblzma writes a block's last byte and goes on to the header or index behind it
    in the same call, and that call's output is lost when what follows is damaged. The
    second decode gives it a block at a time, so the last byte is out first, wherever
    in the stream the read starts."""
    data, block = PAYLOAD[:200_000], 50_000
    blob, starts = _xz_blocks(data, check, block=block)
    whole = len(data)
    if damaged == "block header":
        blob = _flip(blob, starts[2][0] + 1)
        whole = 2 * block
    elif damaged == "index":
        index_size = (int.from_bytes(blob[-8:-4], "little") + 1) * 4
        blob = _flip(blob, len(blob) - 12 - index_size + 1)
    elif damaged == "footer":
        blob = _flip(blob, len(blob) - 10)
    else:
        blob = blob + _flip(blob, 8)
    config = replace(
        _CONFIG,
        process_isolation=(
            ProcessIsolation.NATIVE_DECODERS if isolated else ProcessIsolation.NONE
        ),
    )
    for size in (4096, whole, 1 << 20):
        got, error = _prefix(io.BytesIO(blob), Codec.XZ, size, config)
        assert (got, error) == (whole, "CorruptionError"), size
    with open_codec_stream(
        Codec.XZ, io.BytesIO(blob), config=config, seekable=True
    ) as stream:
        stream.seek(block + 10)
        assert stream.read(whole) == data[block + 10 : whole]
        with pytest.raises(ArchiveyError):
            stream.read(1)
        stream.seek(whole - 1)
        assert stream.read(1) == data[whole - 1 : whole]
        with pytest.raises(ArchiveyError):
            stream.read(1)


def _zstd_blocks(frame: bytes) -> list[int]:
    """Where each block of a zstd frame starts, and where the last one ends."""
    flags = frame[4]
    single = flags >> 5 & 1
    at = 5 + (1 - single) + (0, 1, 2, 4)[flags & 3] + (single, 2, 4, 8)[flags >> 6]
    starts = [at]
    while True:
        field = int.from_bytes(frame[at : at + 3], "little")
        at += 3 + (1 if field >> 1 & 3 == 1 else field >> 3)
        starts.append(at)
        if field & 1:
            return starts


def _lz4_blocks(frame: bytes) -> list[int]:
    """Where each block of an LZ4 frame starts, the end mark last."""
    at = 7 + (8 if frame[4] & 8 else 0)
    starts = [at]
    while size := int.from_bytes(frame[at : at + 4], "little") & 0x7FFFFFFF:
        at += 4 + size + (4 if frame[4] & 0x10 else 0)
        starts.append(at)
    return starts


def _framed_case(name: str, damaged: str) -> tuple[bytes, Codec, int, bytes]:
    """A damaged frame, its codec, the bytes before the damage, and the content."""
    kind, _, variant = name.partition(" ")
    if kind == "zstd":
        zstd = deps.zstd.load()
        if zstd is None:
            pytest.skip("no zstd module")
        block = 128 << 10
        data = {
            "compressed": PAYLOAD[: 3 * block],
            "raw": random.Random(3).randbytes(3 * block),
            "rle": b"a" * block * 3,
        }[variant]
        options = {zstd.CompressionParameter.checksum_flag: 1}
        blob = bytearray(zstd.compress(data, options=options))
        starts = _zstd_blocks(bytes(blob))
        codec = Codec.ZSTD
    else:
        frame = importorskip("lz4.frame")
        block = 64 << 10
        data = PAYLOAD[: 3 * block]
        blob = bytearray(
            frame.compress(
                data,
                block_size=frame.BLOCKSIZE_MAX64KB,
                block_linked=variant == "linked",
                block_checksum="checked" in variant,
                content_checksum=True,
            )
        )
        starts = _lz4_blocks(bytes(blob))
        if "empty" in variant:
            # A stored block of no bytes. Its header is not the end mark, a plain 0.
            empty = b"\0\0\0\x80"
            if variant == "empty checked":
                empty += (0x02CC5D05).to_bytes(4, "little")  # XXH32 of no bytes
            blob[starts[1] : starts[1]] = empty
            starts[1:] = [start + len(empty) for start in starts[1:]]
            assert frame.decompress(bytes(blob)) == data
        codec = Codec.LZ4
    if damaged == "content checksum":
        blob[-1] ^= 0x55
        return bytes(blob), codec, len(data), data
    at = starts[2]
    if kind == "zstd":
        blob[at] |= 6  # the reserved block type
    else:
        blob[at : at + 4] = b"\xff\xff\xff\x7f"  # over the frame's block size
    return bytes(blob), codec, 2 * block, data


@pytest.mark.parametrize("isolated", [False, True], ids=["in-process", "child"])
@pytest.mark.parametrize("damaged", ["block header", "content checksum"])
@pytest.mark.parametrize(
    "name",
    [
        "zstd compressed",
        "zstd raw",
        "zstd rle",
        "lz4 linked",
        "lz4 plain",
        "lz4 checked",
        "lz4 empty",
        "lz4 empty checked",
    ],
)
def test_an_intact_frame_block_before_the_damage_reads_whole(
    name: str, damaged: str, isolated: bool
) -> None:
    """libzstd and liblz4 go on to the header behind a block in the call that writes
    its last byte, as liblzma does, and the byte was lost with that call. Also behind
    an intact frame and a skippable one, where a new decompressor is built."""
    blob, codec, whole, data = _framed_case(name, damaged)
    config = replace(
        _CONFIG,
        process_isolation=(
            ProcessIsolation.NATIVE_DECODERS if isolated else ProcessIsolation.NONE
        ),
    )
    compress = _zstd if codec is Codec.ZSTD else _lz4_frame
    first = compress(b"first" * 1000) + b"\x50\x2a\x4d\x18\x03\0\0\0abc"
    for ahead, before in ((b"", b""), (first, b"first" * 1000)):
        content = before + data[:whole]
        for size in (4096, len(content), 1 << 20):
            with open_codec_stream(
                codec, io.BytesIO(ahead + blob), config=config
            ) as stream:
                got = b""
                with pytest.raises(ArchiveyError):
                    while chunk := stream.read(size):
                        got += chunk
            assert len(got) == len(content), (size, bool(ahead))
            assert got == content


def _lz4_frame(data: bytes) -> bytes:
    return importorskip("lz4.frame").compress(data)


def test_a_tar_member_that_ends_with_an_intact_xz_block_reads_whole() -> None:
    """Two members fill the first block of a ``.tar.xz`` exactly, and the second
    block's header is damaged: ``tar xJf`` extracts both, and so does archivey."""
    pieces = [_text(1024, seed) for seed in range(4)]
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for i, piece in enumerate(pieces):
            info = tarfile.TarInfo(f"f{i}")
            info.size = len(piece)
            tar.addfile(info, io.BytesIO(piece))
    # A header block and two data blocks per member.
    blob, starts = _xz_blocks(out.getvalue(), block=2 * 3 * 512)
    with open_archive(io.BytesIO(_flip(blob, starts[1][0] + 1))) as reader:
        members = {m.name: m for m in reader.members_report().members}
        assert [reader.read(members[f"f{i}"]) for i in range(2)] == pieces[:2]
