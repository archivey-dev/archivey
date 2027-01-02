# ruff: noqa: B023 - every lambda here runs at once, inside its loop iteration
"""Kernel-level timings: each Rust kernel against its Python twin, run by the same
code through the kernels' one API.

Prints one row per kernel: input size, Python MB/s, Rust MB/s, speed-up.
"""

from __future__ import annotations

import random
import sys
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))

import archivey_speedups
from archivey_compressors.lzo_decoder import lzo1x_decompress_python
from archivey_dmg.lzfse_decoder import lzfse_decompress
from archivey_legacy_formats.lzh_decoder import decompressor as lzh_decompressor
from archivey_package_formats import lzx_decoder as lzx

from archivey.internal.kernels.python import filters, zipcrypto

PYTHON = types.SimpleNamespace(
    filters=filters,
    # These two in the call shape of the Rust kernels.
    lzfse=types.SimpleNamespace(
        decompress=lambda data, *, out_size: lzfse_decompress(data, out_size)
    ),
    lzo1x=types.SimpleNamespace(
        decompress=lambda data, *, out_size: lzo1x_decompress_python(data, out_size)
    ),
    lzh=types.SimpleNamespace(Decompressor=lzh_decompressor),
    lzx=lzx,
    zipcrypto=zipcrypto,
)
RUST = archivey_speedups


def both(fn, py_repeat=1):
    """``fn`` timed with each side: (Python, Rust)."""
    return best(lambda: fn(PYTHON), py_repeat), best(lambda: fn(RUST))


def best(fn, repeat=3):
    times = []
    for _ in range(repeat):
        t = time.perf_counter()
        fn()
        times.append(time.perf_counter() - t)
    return min(times)


def filtered(decoder, buf: bytes) -> bytes:
    return decoder.decode(buf) + decoder.flush()


def row(name, size, py, rs, extra=""):
    mb = size / 1e6
    print(
        f"{name:34} {mb:7.1f} MB  py {mb / py:8.1f} MB/s"
        f"  rust {mb / rs:8.1f} MB/s  x{py / rs:6.1f} {extra}"
    )


def corpus(size: int) -> bytes:
    # Real text and code: the CPython stdlib sources, repeated to size.
    import sysconfig

    out = bytearray()
    for p in sorted(Path(sysconfig.get_paths()["stdlib"]).glob("*.py")):
        out += p.read_bytes()
        if len(out) >= size:
            break
    while len(out) < size:
        out += out[: size - len(out)]
    return bytes(out[:size])


def zoo_stored(path: Path, name: str) -> bytes:
    """The stored bytes of a member with an 8.3 name or a long one."""
    archive = path.read_bytes()
    at = int.from_bytes(archive[24:28], "little")
    while name.encode() not in archive[at : at + 90]:
        at = int.from_bytes(archive[at + 6 : at + 10], "little")
    offset = int.from_bytes(archive[at + 10 : at + 14], "little")
    size = int.from_bytes(archive[at + 24 : at + 28], "little")
    return archive[offset : offset + size]


def main() -> None:
    rng = random.Random(0)
    text = corpus(16 << 20)

    # LZO1X, as SquashFS uses it: 128 KiB blocks.
    import lzo

    sizes = [len(text[i : i + 131072]) for i in range(0, len(text), 131072)]
    blocks = [
        lzo.compress(text[i : i + 131072], 1, False)
        for i in range(0, len(text), 131072)
    ]
    py, rs = both(
        lambda c: [
            c.lzo1x.decompress(b, out_size=k)
            for b, k in zip(blocks, sizes, strict=True)
        ]
    )
    c = best(lambda: [lzo.decompress(b, False, 131072) for b in blocks])
    row(
        "LZO1X (128 KiB blocks)",
        len(text),
        py,
        rs,
        f"(python-lzo/liblzo2 {len(text) / 1e6 / c:.0f} MB/s)",
    )

    # LZFSE, as DMG runs hold it: 1 MiB chunks (bvx2 blocks), and 4 KiB chunks, which
    # the encoder writes as LZVN (bvxn blocks).
    import lzfse as lzfse_package

    for label, chunk in (
        ("LZFSE (1 MiB runs)", 1 << 20),
        ("LZFSE as LZVN (4 KiB)", 4096),
    ):
        data = text[: 8 << 20]
        pieces = [data[i : i + chunk] for i in range(0, len(data), chunk)]
        streams = [lzfse_package.compress(p) for p in pieces]
        sizes = [len(p) for p in pieces]
        py, rs = both(
            lambda c: [
                c.lzfse.decompress(z, out_size=k) for z, k in zip(streams, sizes)
            ]
        )
        c = best(lambda: [lzfse_package.decompress(z) for z in streams])
        row(label, len(data), py, rs, f"(lzfse package {len(data) / 1e6 / c:.0f} MB/s)")

    # ZipCrypto.
    data = text[: 8 << 20]
    py, rs = both(lambda c: c.zipcrypto.Decryptor(b"secret").decrypt(data))
    row("ZipCrypto decrypt", len(data), py, rs)

    # Zoo's two methods: the largest members of zoo 2.10's sample.
    from archivey import open_archive

    zoo = Path(__file__).resolve().parents[3] / "tests/fixtures/external/zoo_210"
    with open_archive(zoo / "multiblock.zoo", concurrent_operations=True) as reader:
        for name, method in (("lzw_13bit.dat", "zoo_lzw"), ("lzh_multi.dat", "-lh5-")):
            member = reader.get(name)
            content = reader.read(member)
            stored = zoo_stored(zoo / "multiblock.zoo", name)

            def decode(c):
                d = c.lzh.Decompressor(method, len(content))
                out = d.decompress(stored) + d.flush()
                assert out == content

            py, rs = both(decode)
            row(f"Zoo {method}", len(content), py, rs)

    # Snappy's Python side lives with its codec.
    import compress_utils
    from archivey_compressors import snappy_framed
    from archivey_speedups import crc32c, snappy

    blocks = [data[i : i + 65536] for i in range(0, len(data), 65536)]
    stored_blocks = [compress_utils.compress(b, "snappy", 1) for b in blocks]
    native = compress_utils.Algorithm.snappy
    py = best(
        lambda: [snappy_framed.decode_raw_python(b, 65536) for b in stored_blocks]
    )
    rs = best(lambda: [snappy.decompress(b, max_size=65536) for b in stored_blocks])
    c = best(
        lambda: [
            compress_utils.decompress(b, native, expected_size=65536)
            for b in stored_blocks
        ]
    )
    note = f"(compress-utils {len(data) / 1e6 / c:.0f} MB/s)"
    row("Snappy blocks", len(data), py, rs, note)
    py = best(lambda: [snappy_framed.crc32c_python(b) for b in blocks])
    rs = best(lambda: [crc32c(b) for b in blocks])
    row("CRC-32C", len(data), py, rs)

    # PPMd has no Python twin: pyppmd is the other side.
    import pyppmd
    from archivey_speedups import ppmd

    ppmd7 = pyppmd.Ppmd7Encoder(6, 16 << 20)
    stored = ppmd7.encode(data) + ppmd7.flush()
    c = best(lambda: pyppmd.Ppmd7Decoder(6, 16 << 20).decode(stored, len(data)))

    def rust_ppmd7():
        decoder = ppmd.Decompressor(7, 6, 16 << 20, size=len(data))
        out = decoder.decompress(stored)
        decoder.end_input()
        assert out + decoder.decompress(b"") == data

    rs = best(rust_ppmd7)
    mb = len(data) / 1e6
    print(
        f"{'PPMd7 (order 6, 16 MiB)':34} {mb:7.1f} MB  pyppmd {mb / c:.1f} MB/s"
        f"  rust {mb / rs:8.1f} MB/s  x{c / rs:6.1f}"
    )

    # Brotli has none either: the brotli package is the other side.
    import brotli as brotli_package
    from archivey_speedups import brotli

    stored = brotli_package.compress(text, quality=5)
    c = best(lambda: brotli_package.decompress(stored))
    rs = best(lambda: brotli.Decompressor().decompress(stored))
    mb = len(text) / 1e6
    print(
        f"{'Brotli (quality 5)':34} {mb:7.1f} MB  brotli {mb / c:.1f} MB/s"
        f"  rust {mb / rs:8.1f} MB/s  x{c / rs:6.1f}"
    )

    # Branch filters on an executable and on text (few candidates).
    elf = Path(sys.executable).resolve().read_bytes()
    lib = max(
        Path("/usr/lib/x86_64-linux-gnu").glob("libpython3*.so*"),
        key=lambda p: p.stat().st_size,
        default=None,
    )
    exe = (elf + (lib.read_bytes() if lib else b""))[: 16 << 20]
    hot = bytes(
        rng.choice(b"\x94\x95\x90\xb0") if rng.random() < 0.25 else rng.randrange(256)
        for _ in range(4 << 20)
    )
    for label, buf in (("x86 binary", exe), ("dense candidates", hot), ("text", text)):
        py, rs = both(lambda c: filtered(c.filters.Arm64Decoder(0), buf), 2)
        row(f"ARM64 filter, {label}", len(buf), py, rs)
    hot = bytes(
        rng.choice(b"\xef\x17\x97") if rng.random() < 0.25 else rng.randrange(256)
        for _ in range(4 << 20)
    )
    for label, buf in (("x86 binary", exe), ("dense candidates", hot), ("text", text)):
        py, rs = both(lambda c: filtered(c.filters.RiscvDecoder(0), buf), 2)
        row(f"RISC-V filter, {label}", len(buf), py, rs)

    # LZX: a stream from the test suite's encoder (Python, so kept small).
    from cab_util import LzxEncoder

    for label, layout, sample in (
        ("LZX verbatim, text", ("verbatim",), text[: 3 << 20]),
        ("LZX aligned, x86 binary", ("aligned",), exe[: 3 << 20]),
    ):
        frames = LzxEncoder(window_bits=21, blocks=layout).encode(sample)

        def run(c):
            d = c.lzx.Decompressor(21, output_size=len(sample))
            out = b"".join(d.decompress(f) for f in frames) + d.flush()
            assert out == sample

        py, rs = both(run)
        row(label, len(sample), py, rs)


if __name__ == "__main__":
    main()
