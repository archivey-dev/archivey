"""PPMd has no Python twin (without this package archivey decodes it with pyppmd), so
these tests check the decoder against stored streams and against itself.
``tests/test_kernels.py`` in archivey compares it with pyppmd."""

from __future__ import annotations

import base64
import os
import random

import pytest

if os.environ.get("SPEEDUPS_REQUIRED") == "1":
    import archivey_speedups  # CI: a missing build must fail, not skip
else:
    archivey_speedups = pytest.importorskip("archivey_speedups")

from archivey_speedups import CorruptDataError, TruncatedDataError, ppmd

CASES = int(os.environ.get("SPEEDUPS_PARITY_CASES", "300"))

DATA = b"archivey reads PPMd: " * 6 + bytes(range(40))
MODEL = 1 << 20
# DATA as pyppmd writes it (order 6): PPMd7, and PPMd8 with its end mark.
PPMD7 = base64.b85decode(
    "0AUjhK1v+b)8z9)vhtM~MT9iHT1(rv4KSkge>$lv-d+R_`LL&%TMYgq9<-XXb|+0x6{XkiVhBM(=Ao0a"
    "-iK^hv}7*;"
)
PPMD8 = base64.b85decode(
    "VG|4v^=D*fRU$6z%rH2Ug%qAOc=-YdC-ku}dcSB$v%Rz{8A%-c+5(OEKtz9ZJn%acSN&bq-i>&+5kLsw)"
    "{EnkAwJvy"
)
STREAMS = {7: PPMD7, 8: PPMD8}


def decode(
    variant: int, stored: bytes, size: int | None, *, order: int = 6, model: int = MODEL
) -> tuple[bytes, bytes, bool]:
    """The output, ``unused_data`` and ``eof``, from one call and the drain after it."""
    decoder = ppmd.Decompressor(variant, order, model, size=size)
    out = decoder.decompress(stored)
    decoder.end_input()
    while not decoder.eof and (piece := decoder.decompress(b"")):
        out += piece
    return out, decoder.unused_data, decoder.eof


@pytest.mark.parametrize("variant", [7, 8])
def test_a_whole_stream(variant: int) -> None:
    assert decode(variant, STREAMS[variant], len(DATA)) == (DATA, b"", True)


def test_ppmd8_ends_at_its_end_mark_without_a_size() -> None:
    assert decode(8, PPMD8, None) == (DATA, b"", True)
    assert decode(8, PPMD8 + b"the next member", None) == (
        DATA,
        b"the next member",
        True,
    )


@pytest.mark.parametrize("variant", [7, 8])
def test_input_after_the_end_is_unused_data(variant: int) -> None:
    assert decode(variant, STREAMS[variant] + b"junk", len(DATA)) == (
        DATA,
        b"junk",
        True,
    )
    # A size short of the data: what the range coder holds counts as unused.
    out, unused, eof = decode(variant, STREAMS[variant], len(DATA) - 5)
    assert out == DATA[:-5]
    assert unused
    assert eof


@pytest.mark.parametrize("variant", [7, 8])
def test_a_cut_stream_gives_its_bytes_then_the_error(variant: int) -> None:
    decoder = ppmd.Decompressor(variant, 6, MODEL, size=len(DATA))
    out = decoder.decompress(STREAMS[variant][:40])
    decoder.end_input()
    out += decoder.decompress(b"")
    assert out
    assert DATA.startswith(out)
    for _ in range(2):
        with pytest.raises(TruncatedDataError, match="cut short"):
            decoder.decompress(b"")


def test_ppmd8_without_its_end_mark_is_corrupt() -> None:
    decoder = ppmd.Decompressor(8, 6, MODEL, size=len(DATA))
    out = decoder.decompress(PPMD8[:-1])
    decoder.end_input()
    with pytest.raises(CorruptDataError, match="no end mark"):
        while True:
            out += decoder.decompress(b"")
    assert out == DATA


@pytest.mark.parametrize("size", [0, 1])
@pytest.mark.parametrize("given", range(4))
def test_ppmd8_cut_in_its_start_is_truncated(given: int, size: int) -> None:
    decoder = ppmd.Decompressor(8, 6, MODEL, size=size)
    assert decoder.decompress(PPMD8[:given]) == b""
    decoder.end_input()
    with pytest.raises(TruncatedDataError, match="cut short"):
        decoder.decompress(b"")


def test_an_empty_ppmd7_stream() -> None:
    for stored in (b"", bytes(5)):
        assert decode(7, stored, 0) == (b"", b"", True)
    assert decode(7, bytes(4) + b"x", 0)[1] == bytes(4) + b"x"


def test_arguments() -> None:
    with pytest.raises(ValueError, match="needs the stream's size"):
        ppmd.Decompressor(7, 6, MODEL)
    for args in ((6, 6, MODEL), (9, 6, MODEL), (8, 1, MODEL), (8, 17, MODEL)):
        with pytest.raises(ValueError):
            ppmd.Decompressor(*args, size=1)
    for args in ((7, 65, MODEL), (7, 6, 2047), (7, 6, 1 << 32), (7, 6, -1)):
        with pytest.raises(ValueError):
            ppmd.Decompressor(*args, size=1)
    with pytest.raises(ValueError, match="restore_method"):
        ppmd.Decompressor(8, 6, MODEL, restore_method=2)
    with pytest.raises(ValueError, match="below 0"):
        ppmd.Decompressor(8, 6, MODEL, size=-1)
    with pytest.raises(TypeError):
        ppmd.Decompressor(8, 6.0, MODEL)  # type: ignore[arg-type]


def run(
    rng: random.Random, make: object, stored: bytes, pieces: bool
) -> tuple[bytes, tuple[type, str] | None, bytes | None]:
    """All the output, the error and ``unused_data``: given whole, or in random pieces
    with random ``max_length``."""
    decoder = make()  # type: ignore[operator]
    out = bytearray()
    pos = 0
    ended = False
    for _ in range(200_000):
        if decoder.eof:
            return bytes(out), None, decoder.unused_data + stored[pos:]
        run = b""
        if pos < len(stored) and (decoder.needs_input or rng.random() < 0.3):
            end = pos + (
                rng.choice((1, 2, 7, 159, 161, 5000)) if pieces else len(stored)
            )
            run, pos = stored[pos:end], end
        elif pos >= len(stored) and not ended:
            decoder.end_input()
            ended = True
        limit = rng.choice((-1, 0, 1, 5, 1000, 70_000)) if pieces else -1
        try:
            piece = decoder.decompress(run, limit)
        except archivey_speedups.CodecError as exc:
            return bytes(out), (type(exc), str(exc)), None
        assert limit < 0 or len(piece) <= limit
        out += piece
    raise AssertionError("the decoder did not finish")


@pytest.mark.parametrize("variant", [7, 8])
def test_pieces_do_not_change_the_result(variant: int) -> None:
    """Random, damaged and whole streams: the same output, error and unused input
    whether the input comes at once or in pieces, and no panic."""
    rng = random.Random(40 + variant)
    for case in range(CASES):
        kind = rng.randrange(4)
        stored = STREAMS[variant]
        if kind == 0:
            head = b"\0" if variant == 7 else b""
            stored = head + rng.randbytes(rng.choice((0, 3, 4, 50, 3000)))
        elif kind == 1:
            stored = stored[: rng.randrange(len(stored) + 1)] + rng.randbytes(30)
        elif kind == 2:
            damaged = bytearray(stored)
            damaged[rng.randrange(len(damaged))] ^= 1 << rng.randrange(8)
            stored = bytes(damaged)
        size: int | None = rng.choice((0, 1, len(DATA), 20_000))
        if variant == 8 and rng.random() < 0.3 and kind != 0:
            size = None
        order = rng.choice((2, 6, 16))
        model = rng.choice((4096, 1 << 16))
        restore = rng.randrange(2) if variant == 8 else 0

        def make(
            order: int = order, model: int = model, restore: int = restore, size=size
        ):
            return ppmd.Decompressor(
                variant, order, model, restore_method=restore, size=size
            )

        whole = run(rng, make, stored, False)
        assert run(rng, make, stored, True) == whole, (case, kind, size, order, model)
