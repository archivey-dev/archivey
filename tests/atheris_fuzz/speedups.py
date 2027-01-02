"""The ``speedups`` target: archivey-speedups' decoders (Rust), called directly.

The other targets reach these decoders through a reader, which cuts the input, checks
sizes first and turns every ``CodecError`` into an archivey error. Here the input goes
straight to the package, and three things fail the run:

- anything but a result or a ``CodecError``, a Rust panic above all;
- more output than the call, or the member's size, allows;
- a decoder whose output or verdict depends on how its input and output were split.

An input is a header of :data:`HEADER` bytes, then the data: the decoder (an index into
:data:`CASES`), an option of that decoder, a size (two bytes, little-endian) and the
seed of the splits.

With the package from PyPI, Atheris sees only this file's branches.
``scripts/ci/build_speedups_for_fuzzing.sh`` builds it from the checkout with coverage
counters, so Atheris follows the decoders' own, and with overflow checks.
"""

from __future__ import annotations

import io
import random
from collections.abc import Callable, Iterator
from typing import Any

try:
    import archivey_speedups as speedups
except ImportError:
    speedups = None  # type: ignore[assignment]

HEADER = 5
_MAX_INPUT = 64 * 1024
# The largest size a header can give, and the cap on a decoder that takes no size.
_MAX_OUTPUT = 0xFFFF
# For a decoder that ends where its data does, and gives a bounded run for each code.
_UNBOUNDED = 1 << 40
# More calls than any input needs: a decoder that is not done by then is stuck.
_MAX_STEPS = 400_000

LZH_METHODS: tuple[str, ...] = (
    *("-lh4-", "-lh5-", "-lh6-", "-lh7-", "-lhx-", "-lk7-"),
    *("arj", "-lh1-", "-lzs-", "-lz5-", "arj4"),
)
if speedups is not None and speedups.KERNELS["lzh"] >= 3:
    LZH_METHODS += ("zoo_lzw",)
ZIP_METHODS = (1, 2, 3, 4, 5, 6, 10)
_ZIP_FLAGS = (0, 2, 4, 6, 0x4000, 0x4006, 0x8000, 0x8006)
# (variant, order, memory size, restore method)
PPMD_MODELS = (
    *((7, 2, 1 << 11, 0), (7, 6, 1 << 16, 0), (7, 64, 1 << 20, 0)),
    *((8, 2, 1 << 20, 0), (8, 6, 1 << 20, 1)),
)

# The bytes given, and how the read ended: "" at the end of the stream, the error's
# class name, "unfinished" when the input ended first and no error said so, or "limit"
# when a decoder that takes no size was stopped.
Outcome = tuple[bytes, str]


def available() -> bool:
    return speedups is not None


def _rust(call: Callable[[], Any]) -> Any:
    """``call()``, with a Rust panic as an ``Exception``, which the runner reports.
    PyO3 raises a panic as a ``BaseException``."""
    try:
        return call()
    except BaseException as exc:
        if type(exc).__name__ == "PanicException":
            raise AssertionError(f"a Rust decoder panicked: {exc}") from exc
        raise


def _splits(seed: int) -> Iterator[tuple[int, int]]:
    """Endless (input bytes, ``max_length``) pairs: seed 0 takes everything at once."""
    if seed == 0:
        while True:
            yield _MAX_INPUT, -1
    rng = random.Random(seed)
    while True:
        yield (
            rng.choice((1, 2, 7, 100, 2047, 9000, _MAX_INPUT)),
            rng.choice((-1, 0, 1, 60, 5000, _MAX_OUTPUT)),
        )


def _push(
    make: Callable[[], Any], data: bytes, seed: int, limit: int, end: str
) -> Outcome:
    """Everything one push decoder gives for ``data``, fed in the splits of ``seed``.

    ``end`` is its call that says there is no more input: ``flush`` gives output too,
    ``end_input`` does not, and Brotli has none.
    """
    decoder = _rust(make)
    out = bytearray()
    fed = 0
    ended = False
    splits = _splits(seed)
    try:
        for _ in range(_MAX_STEPS):
            if decoder.eof:
                return bytes(out), ""
            size, cap = next(splits)
            if not end:
                # No size bounds this decoder's output, so each call does.
                room = limit + 1 - len(out)
                cap = room if cap < 0 else min(cap, room)
            if fed < len(data):
                piece, fed = data[fed : fed + size], fed + size
                got = _rust(lambda p=piece, c=cap: decoder.decompress(p, c))
            elif ended and end == "flush":
                got = _rust(lambda c=cap: decoder.flush(c))
            else:
                got = _rust(lambda c=cap: decoder.decompress(b"", c))
            assert cap < 0 or len(got) <= cap, "more output than max_length"
            out += got
            if not end and len(out) > limit:
                return bytes(out[:limit]), "limit"
            assert len(out) <= limit, "more output than the declared size"
            if decoder.eof or fed < len(data) or got or cap == 0:
                continue
            if ended or not end:
                assert ended or decoder.needs_input, "no output, and no input wanted"
                return bytes(out), "unfinished"
            ended = True
            if end == "end_input":
                _rust(decoder.end_input)
    except speedups.CodecError as exc:
        return bytes(out), type(exc).__name__
    raise AssertionError(f"not done after {_MAX_STEPS} calls")


def _agree(whole: Outcome, split: Outcome) -> None:
    """The same verdict and bytes. Before an error one read may give fewer bytes: the
    call that finds the damage can raise without what it decoded up to there."""
    assert split[1] == whole[1], f"{split[1]!r} in splits, {whole[1]!r} at once"
    short, long = sorted((whole[0], split[0]), key=len)
    assert long.startswith(short), "the splits changed the output"
    raised = split[1].endswith("Error")
    assert raised or len(short) == len(long), "the splits changed the length"


def _push_both(
    make: Callable[[], Any], data: bytes, seed: int, limit: int, end: str
) -> None:
    whole = _push(make, data, 0, limit, end)
    split = _push(make, data, seed or 1, limit, end)
    _agree(whole, split)


def _one_shot(name: str) -> Callable[[bytes, int, int, int], None]:
    def run(data: bytes, _option: int, size: int, _seed: int) -> None:
        decompress = getattr(speedups, name).decompress
        try:
            out = _rust(lambda: decompress(data, max_size=size))
        except speedups.CodecError:
            return
        assert len(out) <= size, "more output than max_size"
        assert _rust(lambda: decompress(data, out_size=len(out))) == out

    return run


def _lzh(data: bytes, option: int, size: int, seed: int) -> None:
    method = LZH_METHODS[option % len(LZH_METHODS)]
    _push_both(
        lambda: speedups.lzh.Decompressor(method, size), data, seed, size, "flush"
    )


def _zip_legacy(data: bytes, option: int, size: int, seed: int) -> None:
    method = ZIP_METHODS[option % len(ZIP_METHODS)]
    flags = _ZIP_FLAGS[option // len(ZIP_METHODS) % len(_ZIP_FLAGS)]
    # Shrink stops after the code that reaches the size, which gives up to a table's
    # worth of bytes more, and DCL Implode at its end code: the reader checks the size.
    limit = {1: size + (1 << 13), 10: _UNBOUNDED}.get(method, size)
    _push_both(
        lambda: speedups.zip_legacy.Decompressor(method, size, flags),
        *(data, seed, limit, "end_input"),
    )


def _ppmd(data: bytes, option: int, size: int, seed: int) -> None:
    variant, order, memory, restore = PPMD_MODELS[option % len(PPMD_MODELS)]

    def make() -> Any:
        return speedups.ppmd.Decompressor(
            variant, order, memory, restore_method=restore, size=size
        )

    _push_both(make, data, seed, size, "end_input")


def _lzx(data: bytes, option: int, size: int, seed: int) -> None:
    window = 15 + option % 7
    _push_both(
        lambda: speedups.lzx.Decompressor(window, output_size=size),
        *(data, seed, size, "flush"),
    )


def _lzw(data: bytes, option: int, size: int, seed: int) -> None:
    kwargs: dict[str, Any] = {}
    if option:
        # Without the three-byte header, as another container would store it.
        kwargs = {"max_width": 9 + option % 8, "block_mode": bool(option & 8)}
        kwargs["nine_bit_widens"] = (None, True, False)[option % 3]
    # A code is nine bits or more and gives at most a table's worth of bytes, so a
    # short run keeps the output small.
    data = data[: 1 + size % 4096]
    _push_both(
        lambda: speedups.lzw.Decompressor(**kwargs), data, seed, _UNBOUNDED, "flush"
    )


def _brotli(data: bytes, _option: int, _size: int, seed: int) -> None:
    _push_both(speedups.brotli.Decompressor, data, seed, _MAX_OUTPUT, "")


def _bcj2(data: bytes, _option: int, size: int, seed: int) -> None:
    # Six bytes give the lengths of the first three streams; the fourth has the rest.
    parts = []
    at = 6
    for i in range(0, 6, 2):
        end = at + int.from_bytes(data[i : i + 2], "little")
        parts.append(data[at:end])
        at = end
    parts.append(data[at:])

    def read(split: int) -> Outcome:
        streams = [io.BytesIO(part) for part in parts]
        decoder = speedups.bcj2.Decompressor(*streams, out_size=size)
        out = bytearray()
        try:
            for _size, cap in _splits(split):
                got = _rust(lambda c=cap: decoder.read(c))
                assert cap < 0 or len(got) <= cap, "more output than max_length"
                out += got
                assert len(out) <= size, "more output than out_size"
                if decoder.eof:
                    break
                assert got or cap == 0, "no output before the end"
        except speedups.CodecError as exc:
            return bytes(out), type(exc).__name__
        return bytes(out), ""

    _agree(read(0), read(seed or 1))


def _keeps_length(
    make: Callable[[int], Any], call: str
) -> Callable[[bytes, int, int, int], None]:
    """A transform that gives one byte for each it takes: a branch filter, ZipCrypto."""

    def run(data: bytes, option: int, size: int, seed: int) -> None:
        def read(split: int) -> bytes:
            decoder = _rust(lambda: make(size << 16 | option))
            out = b""
            at = 0
            for step, _cap in _splits(split):
                piece, at = data[at : at + step], at + step
                out += _rust(lambda p=piece: getattr(decoder, call)(p))
                if at >= len(data):
                    break
            if call == "decode":
                out += _rust(decoder.flush)
            return out

        whole = read(0)
        assert len(whole) == len(data), "the length changed"
        assert read(seed or 1) == whole, "the splits changed the output"

    return run


def _checksum(name: str) -> Callable[[bytes, int, int, int], None]:
    def run(data: bytes, _option: int, size: int, _seed: int) -> None:
        crc = getattr(speedups, name)
        head, tail = data[:size], data[size:]
        whole = _rust(lambda: crc(data))
        assert _rust(lambda: crc(tail, crc(head))) == whole

    return run


# Keyed by the kernel's name in ``archivey_speedups.KERNELS``. A seed names its decoder
# by its place here, so a new one goes at the end.
CASES: dict[str, Callable[[bytes, int, int, int], None]] = {
    "adc": _one_shot("adc"),
    "bcj2": _bcj2,
    "brotli": _brotli,
    "lzfse": _one_shot("lzfse"),
    "lzh": _lzh,
    "lzo1x": _one_shot("lzo1x"),
    "lzvn": _one_shot("lzvn"),
    "lzw": _lzw,
    "lzx": _lzx,
    "ppmd": _ppmd,
    "snappy": _one_shot("snappy"),
    "zip_legacy": _zip_legacy,
    "arm64": _keeps_length(lambda n: speedups.filters.Arm64Decoder(n), "decode"),
    "riscv": _keeps_length(lambda n: speedups.filters.RiscvDecoder(n), "decode"),
    "zipcrypto": _keeps_length(
        lambda n: speedups.zipcrypto.Decryptor(n.to_bytes(4, "little")), "decrypt"
    ),
    "crc16_arc": _checksum("crc16_arc"),
    "crc32c": _checksum("crc32c"),
}
_RUNS = tuple(CASES.values())


def speedups_one(data: bytes) -> None:
    if len(data) < HEADER:
        return
    size = int.from_bytes(data[2:4], "little")
    _RUNS[data[0] % len(_RUNS)](
        data[HEADER : HEADER + _MAX_INPUT], data[1], size, data[4]
    )


def _seed(name: str, data: bytes, size: int, option: int = 0) -> bytes:
    head = bytes([list(CASES).index(name), option])
    return head + size.to_bytes(2, "little") + b"\x07" + data


def speedups_seeds() -> list[bytes]:
    """A stream each decoder reads to its end, for each method or model it has, and a
    few bytes of noise for each decoder."""
    from tests.atheris_fuzz.seeds import _SAMPLE, brotli_seeds, unix_compress_seeds
    from tests.bcj2_util import bcj2_encode
    from tests.cab_util import LzxEncoder
    from tests.lha_util import compress
    from tests.zip_legacy_build import dcl_implode, implode, reduce, shrink

    text = _SAMPLE + b"and something else \xe8\x01\x02\x03\x04" * 3
    n = len(text)
    seeds = [_seed(name, bytes(range(64)), 300) for name in CASES]
    seeds += [
        # Three literal bytes, then matches of them.
        _seed("adc", b"\x82abc\x00\x02\x40\x00\x02", 300),
        _seed("lzo1x", bytes([17 + 30]) + text[:30] + b"\x11\x00\x00", 300),
        _seed("snappy", b"\x0b\x08abc\x11\x03", 300),
        # Literals, a match, then the end of the stream.
        _seed("lzvn", b"\xc8\x03abc\x06" + bytes(7), 300),
        _seed("lzfse", b"bvx-\x03\0\0\0abcbvx$", 300),
    ]
    seeds += [_seed("lzfse", run, _MAX_OUTPUT) for run in _lzfse_runs()]
    seeds += [_seed("brotli", data, 0) for data in brotli_seeds()]
    seeds += [_seed("lzw", data, 4095) for data in unix_compress_seeds()]

    # The methods with an encoder; ARJ's reads -lh6-'s layout, -lhx- reads -lh7-'s.
    writers = {"-lhx-": "-lh7-", "arj": "-lh6-"}
    for option, method in enumerate(LZH_METHODS):
        writer = writers.get(method, method)
        data = bytes(range(200))
        if writer in ("-lh4-", "-lh5-", "-lh6-", "-lh7-"):
            data = compress(text, writer)
        elif method == "zoo_lzw":
            # A clear, a byte, the code it makes itself, two bytes, then the end.
            codes = (256, 97, 258, 98, 99, 257)
            data = sum(code << 9 * at for at, code in enumerate(codes)).to_bytes(
                7, "little"
            )
        seeds.append(_seed("lzh", data, n, option))

    packed = {1: shrink(text)[0]}
    packed[6] = implode(text, large_window=False, literal_tree=False)[0]
    packed[10] = dcl_implode(text, coded=True, window_bits=4)[0]
    packed |= {1 + factor: reduce(text, factor=factor)[0] for factor in range(1, 5)}
    for option, method in enumerate(ZIP_METHODS):
        seeds.append(_seed("zip_legacy", packed[method], n, option))

    for blocks in (("verbatim",), ("aligned",), ("uncompressed",)):
        encoder = LzxEncoder(window_bits=15, blocks=blocks, e8_file_size=n)
        seeds.append(_seed("lzx", b"".join(encoder.encode(text)), n))

    streams = bcj2_encode(random.Random(1), 4000)
    lengths = b"".join(len(part).to_bytes(2, "little") for part in streams[:3])
    seeds.append(_seed("bcj2", lengths + b"".join(streams), 4000))
    seeds += _ppmd_seeds(text)
    return seeds


def _ppmd_seeds(text: bytes) -> list[bytes]:
    try:
        import pyppmd
    except ImportError:
        return []
    seeds = []
    for option, (variant, order, memory, restore) in enumerate(PPMD_MODELS):
        if variant == 7:
            encoder = pyppmd.Ppmd7Encoder(order, memory)
        else:
            encoder = pyppmd.Ppmd8Encoder(order, memory, restore)
        data = encoder.encode(text) + encoder.flush()
        seeds.append(_seed("ppmd", data, len(text), option))
    return seeds


def _lzfse_runs() -> list[bytes]:
    """The first LZFSE runs of an ``hdiutil`` image that are short enough to fuzz."""
    from tests.atheris_fuzz.seeds import _REPO_ROOT

    image = _REPO_ROOT / "tests/fixtures/external/dmg_hdiutil/hfs-ULFO.dmg"
    data = image.read_bytes()
    runs = []
    for magic in (b"bvx2", b"bvxn"):
        start = data.find(magic)
        end = data.find(b"bvx$", start) + 4
        if 0 <= start < end <= start + _MAX_INPUT:
            runs.append(data[start:end])
    return runs
