"""``brotli.Decompressor`` against the ``brotli`` package, which has no way to say where a
stream ends."""

from __future__ import annotations

import random

import brotli as reference
import pytest
from archivey_speedups import CorruptDataError, brotli

TEXT = b"".join(b"line %d of the text\n" % (i * i % 997) for i in range(20_000))
SAMPLES = {
    "empty": b"",
    "text": TEXT,
    "random": random.Random(1).randbytes(100_000),
    "run": bytes(1_000_000),
}


def _decode(
    data: bytes, piece: int, max_length: int
) -> tuple[bytes, brotli.Decompressor]:
    """Decode ``data`` in pieces, giving input only when it is asked for."""
    decoder = brotli.Decompressor()
    out = bytearray()
    pos = 0
    while not decoder.eof:
        chunk = b""
        if decoder.needs_input:
            if pos >= len(data):
                break
            chunk = data[pos : pos + piece]
            pos += len(chunk)
        got = decoder.decompress(chunk, max_length)
        assert max_length < 0 or len(got) <= max_length
        out += got
    if decoder.eof:
        assert decoder.decompress(data[pos:]) == b""
    return bytes(out), decoder


@pytest.mark.parametrize("piece, max_length", [(1 << 30, -1), (997, 65536), (7, -1)])
@pytest.mark.parametrize("tail", [b"", bytes(8), b"after the end"])
@pytest.mark.parametrize("name", SAMPLES)
def test_decodes_and_finds_the_end(
    name: str, tail: bytes, piece: int, max_length: int
) -> None:
    stored = reference.compress(SAMPLES[name], quality=5)
    out, decoder = _decode(stored + tail, piece, max_length)
    assert out == SAMPLES[name]
    assert decoder.eof
    assert decoder.unused_data == tail
    assert not decoder.needs_input


@pytest.mark.parametrize("quality", [0, 1, 4, 9, 11])
@pytest.mark.parametrize("lgwin", [10, 16, 24])
def test_every_kind_of_stream(quality: int, lgwin: int) -> None:
    data = TEXT[:60_000] + SAMPLES["random"][:5_000]
    stored = reference.compress(data, quality=quality, lgwin=lgwin)
    assert _decode(stored, 1 << 30, -1)[0] == data


def test_a_cut_stream_gives_its_bytes_and_asks_for_more() -> None:
    stored = reference.compress(TEXT, quality=5)
    for cut in (0, 1, 100, len(stored) // 2, len(stored) - 1):
        package = reference.Decompressor()
        expected = package.process(stored[:cut])
        while more := package.process(b""):
            expected += more
        out, decoder = _decode(stored[:cut], 1000, -1)
        assert out == expected
        assert decoder.needs_input and not decoder.eof
        assert decoder.unused_data == b""


def test_damage_raises_after_the_bytes_before_it() -> None:
    compressor = reference.Compressor()
    good = compressor.process(TEXT) + compressor.flush()
    decoder = brotli.Decompressor()
    out = bytearray()
    # All in one call, which makes the brotli package drop what it decoded.
    chunk = good + b"\xff" * 8
    with pytest.raises(CorruptDataError, match="^the Brotli stream is damaged$"):
        while True:
            got = decoder.decompress(chunk, 5000)
            chunk = b""
            assert 0 < len(got) <= 5000
            out += got
    assert bytes(out) == TEXT
    assert not decoder.needs_input and not decoder.eof
    with pytest.raises(CorruptDataError):
        decoder.decompress(b"more")


def test_damaged_streams_end_as_the_package_ends_them() -> None:
    """Good, cut or damaged: the same answer, and at least the same bytes."""
    rng = random.Random(5)
    seen = set()
    for _ in range(600):
        stored = bytearray(
            reference.compress(
                TEXT[: rng.randrange(1, 3000)], quality=rng.choice([1, 5])
            )
        )
        for _ in range(rng.randrange(1, 4)):
            stored[rng.randrange(len(stored))] ^= 1 << rng.randrange(8)
        data = bytes(stored)
        try:
            out, decoder = _decode(data, rng.choice([1, 50, 1 << 20]), -1)
            ended = "end" if decoder.eof else "cut"
            if decoder.eof and decoder.unused_data:
                data = data[: -len(decoder.unused_data)]
        except CorruptDataError:
            out, ended = b"", "damaged"
        package = reference.Decompressor()
        try:
            expected = package.process(data)
            while more := package.process(b""):
                expected += more
            assert ended == ("end" if package.is_finished() else "cut")
            assert out == expected
        except reference.error:
            assert ended == "damaged"
        seen.add(ended)
    assert seen == {"end", "cut", "damaged"}
