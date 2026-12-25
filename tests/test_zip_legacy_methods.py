"""ZIP methods 1 (Shrink) and 6 (Implode), the PKZIP 1.x methods.

The archives come from the test-only encoders in ``tests/zip_legacy_build.py``. Where
Info-ZIP ``unzip`` and 7-Zip are installed, each archive is first checked with them, so
the encoders stand for a real writer. Commons Compress's archives from real PKZIP
writers are read by ``tests/test_commons_compress_corpus.py`` when its clone is given.
"""

from __future__ import annotations

import io
import random
import shutil
import struct
import subprocess
import time
import types
from pathlib import Path
from typing import Any

import pytest

from archivey import ArchiveyConfig, open_archive
from archivey.config import DecoderLimits
from archivey.exceptions import (
    CorruptionError,
    EncryptionError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.formats import CodecCall
from archivey.internal.streams.codecs import zip_legacy_codec
from archivey.internal.streams.codecs.framed_decoder import FramedDecoder
from archivey.internal.streams.codecs.zip_legacy_decoder import (
    IMPLODE_EARLY,
    EarlyImplodeDecompressor,
    ImplodeDecompressor,
    ShrinkDecompressor,
    decompressor,
)
from archivey.types import CompressionAlgorithm
from tests.conftest import run_7z
from tests.memory_util import traced_peak
from tests.streams_util import NonSeekableBytesIO
from tests.zip_legacy_build import (
    BitWriter,
    LegacyEntry,
    build_zip,
    dcl_implode_entry,
    implode,
    implode_entry,
    reduce_entry,
    shrink,
    shrink_entry,
    unshrink_reference,
)
from tests.zipcrypto import build_zipcrypto_zip

_README = (Path(__file__).parent.parent / "README.md").read_bytes()

_DATA = {
    "empty": b"",
    "one-byte": b"x",
    "text": _README * 3,
    "zeros": bytes(20_000),
    "random": random.Random(1).randbytes(5_000),
    # A small alphabet fills the Shrink table, so it widens to 13 bits and clears.
    "letters": bytes(random.Random(1).choices(b"abcd", k=80_000)),
}

_IMPLODE_VARIANTS = [
    pytest.param(False, False, id="4k-2trees"),
    pytest.param(False, True, id="4k-3trees"),
    pytest.param(True, False, id="8k-2trees"),
    pytest.param(True, True, id="8k-3trees"),
]


def _shrink_decoder(size: int | None) -> FramedDecoder:
    """A Shrink decompressor behind the decoder the stream drives."""
    return FramedDecoder(
        lambda _restart: ShrinkDecompressor(size),
        magic=lambda _data: False,
        holds_back_errors=True,
    )


def _entries() -> list[LegacyEntry]:
    entries = []
    for key, data in _DATA.items():
        entries.append(shrink_entry(f"shrink/{key}", data))
        for large in (False, True):
            for literal in (False, True):
                entries.append(
                    implode_entry(
                        f"implode-{int(large)}{int(literal)}/{key}",
                        data,
                        large_window=large,
                        literal_tree=literal,
                    )
                )
    return entries


@pytest.fixture(scope="module")
def legacy_zip(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict]:
    entries = _entries()
    path = tmp_path_factory.mktemp("legacy") / "legacy.zip"
    path.write_bytes(build_zip(entries))
    return path, {e.name: e.data for e in entries}


def test_the_encoders_exercise_every_feature() -> None:
    """The fixtures reach what the decoders must handle, so the tests below cover it."""
    _, stats = shrink(_DATA["letters"])
    assert stats.max_width == 13
    assert stats.partial_clears >= 2
    assert stats.orphans >= 1
    for large in (False, True):
        for literal in (False, True):
            _, istats = implode(
                _DATA["zeros"], large_window=large, literal_tree=literal
            )
            assert istats.long_lengths > 0
            assert istats.before_start > 0


@pytest.mark.skipif(shutil.which("unzip") is None, reason="needs Info-ZIP unzip")
def test_unzip_reads_the_fixtures(legacy_zip: tuple[Path, dict]) -> None:
    path, expected = legacy_zip
    for name, data in expected.items():
        out = subprocess.run(
            ["unzip", "-p", str(path), name], capture_output=True, check=True
        ).stdout
        assert out == data, name


_SEVEN_ZIP = next((p for p in ("7zz", "7z") if shutil.which(p)), None)


@pytest.mark.skipif(_SEVEN_ZIP is None, reason="needs the 7-Zip CLI")
def test_7zip_reads_the_fixtures(legacy_zip: tuple[Path, dict]) -> None:
    path, _ = legacy_zip
    assert _SEVEN_ZIP is not None
    result = run_7z(["t", str(path)], text=True, program=_SEVEN_ZIP)
    assert "Everything is Ok" in result.stdout, result.stdout


def test_members_decode_from_a_file(legacy_zip: tuple[Path, dict]) -> None:
    path, expected = legacy_zip
    seen = {}
    with open_archive(path) as reader:
        for member, stream in reader.stream_members():
            assert stream is not None
            seen[member.name] = stream.read()
            algo = member.compression[0].algo
            if member.name.startswith("shrink/"):
                assert algo is CompressionAlgorithm.SHRINK
            else:
                assert algo is CompressionAlgorithm.IMPLODE
    assert seen == expected


def test_members_decode_from_a_pipe(legacy_zip: tuple[Path, dict]) -> None:
    path, expected = legacy_zip
    seen = {}
    with open_archive(NonSeekableBytesIO(path.read_bytes()), pipe=True) as reader:
        for member, stream in reader.stream_members():
            assert stream is not None
            seen[member.name] = stream.read()
    assert seen == expected


def test_random_access_and_small_reads(legacy_zip: tuple[Path, dict]) -> None:
    path, expected = legacy_zip
    with open_archive(path) as reader:
        for name in ("implode-11/text", "shrink/letters", "implode-00/zeros"):
            with reader.open(reader.get(name)) as stream:
                parts = []
                while chunk := stream.read(7):
                    parts.append(chunk)
            assert b"".join(parts) == expected[name]


def _read_one(entry: LegacyEntry, compressed: bytes) -> bytes:
    data = build_zip(
        [LegacyEntry(entry.name, entry.data, entry.method, compressed, entry.flags)]
    )
    with open_archive(io.BytesIO(data)) as reader:
        return reader.read(reader.get(entry.name))


def _one_of_each() -> list:
    data = _README
    return [
        pytest.param(shrink_entry("x", data), id="shrink"),
        *(
            pytest.param(
                implode_entry("x", data, large_window=large, literal_tree=literal),
                id=f"implode-{int(large)}{int(literal)}",
            )
            for large in (False, True)
            for literal in (False, True)
        ),
    ]


@pytest.mark.parametrize("entry", _one_of_each())
def test_cut_data_is_truncated(entry: LegacyEntry) -> None:
    with pytest.raises(TruncatedError):
        _read_one(entry, entry.compressed[:-10])


@pytest.mark.parametrize("entry", _one_of_each())
@pytest.mark.parametrize("extra", [b"\x00", b"\x01\x02"], ids=["zero", "junk"])
def test_bytes_after_the_end_are_refused(entry: LegacyEntry, extra: bytes) -> None:
    """The member's size ends the data; a whole byte after it is not padding (DR-3)."""
    with pytest.raises(CorruptionError, match="left after its end"):
        _read_one(entry, entry.compressed + extra)


def test_a_full_shrink_table_that_is_not_cleared_is_refused() -> None:
    """unzip ("invalid compressed data to unshrink") and 7-Zip 26.05 refuse it too."""
    data = _DATA["letters"]
    compressed, stats = shrink(data, clear=False)
    assert stats.full_table_codes > 0
    with pytest.raises(CorruptionError, match="table is full"):
        _read_one(LegacyEntry("x", data, 1, compressed), compressed)


def _codes(*pairs: tuple[int, int]) -> bytes:
    """Shrink codes as (code, width) pairs."""
    out = BitWriter()
    for code, width in pairs:
        out.write(code, width)
    return out.getvalue()


_A, _B, _X = ord("a"), ord("b"), ord("x")


@pytest.mark.parametrize(
    ("compressed", "message"),
    [
        pytest.param(
            _codes((_A, 9), (256, 9), (3, 9), (_B, 9)),
            "unknown control code 3",
            id="unknown-control",
        ),
        pytest.param(
            _codes((256, 9), (1, 9)), "starts with a control code", id="control-first"
        ),
        pytest.param(_codes((300, 9)), "starts with an undefined code", id="undefined"),
        # One literal, then a widening at each width from 9: the one at 13 goes past.
        pytest.param(
            _codes((_A, 9), *((c, w) for w in range(9, 14) for c in (256, 1))),
            "past 13 bits",
            id="widen-past-13",
        ),
        pytest.param(_codes((_A, 9), (300, 9)), "names the free code 300", id="free"),
        # 257 and 258 are leaves when the clear frees them, so the next entry takes
        # slot 257 with the freed 257 (the previous code) as its parent: a loop.
        pytest.param(
            _codes((_A, 9), (_B, 9), (257, 9), (256, 9), (2, 9), (_X, 9), (257, 9)),
            "links to a free code or loops",
            id="loop",
        ),
        # The clear frees 258 and 259; the next code takes 258 back with the freed 258
        # (the previous code) as its parent, and names it: a KwKwK code on a loop.
        pytest.param(
            _codes((_A, 9), (_B, 9), (257, 9), (258, 9), (256, 9), (2, 9), (258, 9)),
            "links to a free code or loops",
            id="loop-kwkwk",
        ),
    ],
)
def test_bad_shrink_codes_are_refused(compressed: bytes, message: str) -> None:
    with pytest.raises(CorruptionError, match=message):
        _read_one(LegacyEntry("x", bytes(100), 1, b""), compressed)


def test_shrink_input_that_ends_inside_a_control_code_is_truncated() -> None:
    with pytest.raises(TruncatedError, match="inside a control code"):
        _read_one(LegacyEntry("x", b"ab", 1, b""), _codes((_A, 9), (256, 9)))


def test_a_shrink_entry_past_the_declared_size_is_refused() -> None:
    """Shrink stops after the code that reaches the size, so its last entry can run
    past it; the member's size check refuses the surplus."""
    # "a", "b", then 257 ("ab"): four bytes against a declared three.
    compressed = _codes((_A, 9), (_B, 9), (257, 9))
    with pytest.raises(CorruptionError, match="exceeds its declared size"):
        _read_one(LegacyEntry("x", b"aba", 1, b""), compressed)


def _all_16_bit_tree() -> bytes:
    """64 lengths of 16 bits: only codes 0 to 63 of 65536 are defined."""
    return bytes([3]) + bytes([0xFF]) * 4


def _undefined_implode_code() -> bytes:
    out = BitWriter()
    for byte in _all_16_bit_tree() * 2:
        out.write(byte, 8)
    out.write(0, 1)  # a copy
    out.write(0, 6)  # its low distance bits
    out.write(0xFFFF, 16)  # a distance code past the defined ones
    return out.getvalue()


@pytest.mark.parametrize(
    ("compressed", "message"),
    [
        # Two trees of one run of 16 lengths each (64 expected).
        pytest.param(bytes([0, 0xF5, 0, 0xF5]) + bytes(8), "expected 64", id="count"),
        # 64 lengths of one bit.
        pytest.param(
            bytes([3, 0xF0, 0xF0, 0xF0, 0xF0]) + bytes(8),
            "over-subscribe",
            id="over-subscribed",
        ),
        pytest.param(
            _undefined_implode_code(), "code its tree does not define", id="undefined"
        ),
    ],
)
def test_bad_implode_trees_and_codes_are_refused(
    compressed: bytes, message: str
) -> None:
    with pytest.raises(CorruptionError, match=message):
        _read_one(LegacyEntry("x", b"abc", 6, b""), compressed)


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param(shrink_entry("a.txt", _README), id="shrink"),
        pytest.param(
            implode_entry("a.txt", _README, large_window=True, literal_tree=True),
            id="implode",
        ),
    ],
)
def test_an_encrypted_member_reads(entry: LegacyEntry) -> None:
    """ZipCrypto around either method, with the right and a wrong password."""
    data = build_zipcrypto_zip(
        b"pw",
        b"a.txt",
        entry.data,
        compression=entry.method,
        extra_flags=entry.flags,
        compressed=entry.compressed,
    )
    with open_archive(io.BytesIO(data), password=b"pw") as reader:
        assert reader.read(reader.get("a.txt")) == _README
    with (
        open_archive(io.BytesIO(data), password=b"wrong") as reader,
        pytest.raises(EncryptionError),
    ):
        reader.read(reader.get("a.txt"))


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        pytest.param(shrink_entry("x", _README), "Shrink", id="shrink"),
        pytest.param(
            implode_entry("x", _README, large_window=True, literal_tree=True),
            "Implode",
            id="implode",
        ),
    ],
)
def test_a_pipe_member_with_a_data_descriptor_is_refused(
    entry: LegacyEntry, message: str
) -> None:
    """With bit 3 the size is only after the data, and neither method marks its end,
    so a pipe cannot find where the data stops. From a file, the central directory
    gives the size and the member reads."""
    data = build_zip([entry], descriptor=True)
    with (
        open_archive(NonSeekableBytesIO(data), pipe=True) as reader,
        pytest.raises(UnsupportedFeatureError, match=message),
    ):
        for _, stream in reader.stream_members():
            assert stream is not None
            stream.read()
    with open_archive(io.BytesIO(data)) as reader:
        assert reader.read(reader.get("x")) == _README


def _read_everywhere(entry: LegacyEntry) -> None:
    """``entry`` reads the same from a file, in small reads, and from a pipe."""
    data = build_zip([entry])
    with open_archive(io.BytesIO(data), seekable_members=True) as reader:
        assert reader.read(entry.name) == entry.data
        with reader.open(entry.name) as stream:
            assert b"".join(iter(lambda: stream.read(777), b"")) == entry.data
            stream.seek(1_000)
            assert stream.read(50) == entry.data[1_000:1_050]
    with open_archive(NonSeekableBytesIO(data), pipe=True) as reader:
        for _, stream in reader.stream_members():
            assert stream is not None
            assert stream.read() == entry.data


@pytest.mark.parametrize("key", list(_DATA))
@pytest.mark.parametrize("early", [False, True], ids=["appnote", "pkzip101"])
@pytest.mark.parametrize(("large", "literal"), _IMPLODE_VARIANTS)
def test_both_rules_for_the_shortest_match_read(
    large: bool, literal: bool, early: bool, key: str
) -> None:
    """PKZIP 1.01 and 1.02 took the shortest match (2 or 3 bytes) from the window
    flag, not from the literal-tree flag as APPNOTE says. Three of the 13 members of
    PKZIP 1.01's own archive (``pkz101.exe``) are such data."""
    _read_everywhere(
        implode_entry(
            "x", _DATA[key], large_window=large, literal_tree=literal, early=early
        )
    )


def test_a_last_match_cut_to_the_size_does_not_choose_the_early_rule() -> None:
    """Read by the early rule, each match of this APPNOTE member is a byte longer, and
    its long last match would take up the difference when cut to the size: other bytes
    with the right size and all the input used."""
    data = b"abcabX" + b"Q" * 60
    entry = implode_entry("x", data, large_window=True, literal_tree=False)
    early = ImplodeDecompressor(
        len(data), large_window=True, literal_tree=False, early=True
    )
    out = early.decompress(entry.compressed)
    assert (early.eof, early.unused_data, len(out)) == (True, b"", len(data))
    assert out != data
    assert _read_one(entry, entry.compressed) == data


@pytest.mark.parametrize(
    ("large", "literal"), [(False, True), (True, False)], ids=["4k-3trees", "8k-2trees"]
)
def test_damaged_early_data_gives_what_the_ordinary_decoder_gives(
    large: bool, literal: bool
) -> None:
    """Data that neither rule reads whole gets the output and the error of the APPNOTE
    decoder, as with no second rule."""

    def run(decoder: EarlyImplodeDecompressor | ImplodeDecompressor) -> tuple:
        out = bytearray()
        try:
            for i in range(0, len(cut), 700):
                piece = cut[i : i + 700]
                while True:
                    out += decoder.decompress(piece, 900)
                    piece = b""
                    if decoder.eof or decoder.needs_input:
                        break
            if not decoder.eof:
                decoder.end_input()
            while not decoder.eof:
                more = decoder.decompress(b"", 900)
                if not more:
                    break
                out += more
        except (CorruptionError, TruncatedError) as exc:
            return bytes(out), type(exc), str(exc)
        return bytes(out), decoder.eof, decoder.unused_data

    data = _README
    whole = implode(data, large_window=large, literal_tree=literal)[0]
    rng = random.Random(5)
    cases = [whole, whole[:-1], whole[: len(whole) // 2], whole + b"\0\1", b""]
    for _ in range(25):
        broken = bytearray(whole)
        broken[rng.randrange(len(broken))] ^= 1 << rng.randrange(8)
        cases.append(bytes(broken))

    def standard() -> ImplodeDecompressor:
        return ImplodeDecompressor(len(data), large_window=large, literal_tree=literal)

    for cut in cases:
        both = _either_rule(len(data), large=large, literal=literal)
        assert run(both) == run(standard())


def _either_rule(
    size: int, *, large: bool, literal: bool, **kwargs: int
) -> EarlyImplodeDecompressor:
    """The decoder of a member with one flag set, over the Python decoders."""
    flags = (0x2 if large else 0) | (0x4 if literal else 0)
    return EarlyImplodeDecompressor(
        lambda rule: decompressor(6, size, flags | rule), **kwargs
    )


def test_a_member_appnote_reads_whole_reads_by_appnote() -> None:
    """With a literal tree a literal can be as short as 2 bits, so the early rule, a
    byte short, can take one from the last byte's padding and end exactly too. No
    writer is known to leave bits set there."""
    rng = random.Random(2)
    both = 0
    for _ in range(12):
        data = bytes(rng.choices(b"opqrstuvwil", k=rng.randrange(20, 40)))
        data += data[:3] + bytes(rng.choices(b"rstuvwil", k=3))
        entry = implode_entry("x", data, large_window=False, literal_tree=True)
        for padding in range(256):
            compressed = entry.compressed[:-1] + bytes([entry.compressed[-1] | padding])
            decoder = _either_rule(len(data), large=False, literal=True)
            appnote = decoder._decode_exactly(0, compressed)
            if appnote is None:
                continue
            both += decoder._decode_exactly(IMPLODE_EARLY, compressed) is not None
            decoder.decompress(compressed)
            decoder.end_input()
            assert decoder.decompress(b"") == appnote
    assert both


@pytest.mark.parametrize(("large", "literal"), _IMPLODE_VARIANTS)
def test_one_zero_coded_after_the_data_is_its_end(large: bool, literal: bool) -> None:
    """A ZIP writer of 1991 coded one more literal, a zero, after each member's last
    byte: 11 of the 17 members of ``DSKUTL11.ZIP`` have a byte or two left by it, and
    ``unzip`` reads them with a warning."""
    left = set()
    for size in range(1_000, 1_030):
        data = _README[:size]
        plain, entry = (
            implode_entry(
                "x", data, large_window=large, literal_tree=literal, after=after
            )
            for after in ((), (0,))
        )
        left.add(len(entry.compressed) - len(plain.compressed))
        assert _read_one(entry, entry.compressed) == data
        # The same wherever the input is split.
        decoder = ImplodeDecompressor(size, large_window=large, literal_tree=literal)
        out = b"".join(decoder.decompress(bytes([b])) for b in entry.compressed)
        if not decoder.eof:
            decoder.end_input()
        assert (out, decoder.eof, decoder.unused_data) == (data, True, b"")
        for split in range(1, 4):
            decoder = ImplodeDecompressor(
                size, large_window=large, literal_tree=literal
            )
            decoder.decompress(entry.compressed[:-split])
            decoder.decompress(entry.compressed[-split:])
            if not decoder.eof:
                decoder.end_input()
            assert (decoder.eof, decoder.unused_data) == (True, b"")
    assert left & {1, 2}
    _read_everywhere(entry)


@pytest.mark.parametrize(("large", "literal"), _IMPLODE_VARIANTS)
def test_any_other_byte_after_implode_data_is_refused(
    large: bool, literal: bool
) -> None:
    """Only the one zero literal is taken: another literal, a second one, a whole byte
    after it, or a part of it is input after the end."""
    for size in range(1_000, 1_012):
        data = _README[:size]

        def packed(*after: int, data: bytes = data) -> bytes:
            return implode(data, large_window=large, literal_tree=literal, after=after)[
                0
            ]

        plain = packed()
        zero = packed(0)
        entry = implode_entry("x", data, large_window=large, literal_tree=literal)
        cases = [packed(1), packed(0, 0), zero + b"\0", zero + b"\xff", plain + b"\0\0"]
        if len(zero) - len(plain) == 2:
            cases.append(zero[:-1])
        for compressed in cases:
            with pytest.raises(CorruptionError, match="bytes are left after its end"):
                _read_one(entry, compressed)


def test_what_is_held_stays_under_the_decoder_memory_cap() -> None:
    """A member is held only where a quarter of ``max_decoder_memory`` holds it. Under
    a tighter cap it reads by the APPNOTE rule alone."""
    data = _DATA["letters"]
    appnote, early = (
        build_zip(
            [implode_entry("x", data, large_window=True, literal_tree=False, early=old)]
        )
        for old in (False, True)
    )

    def read(archive: bytes, cap: int) -> bytes:
        config = ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=cap))
        with open_archive(io.BytesIO(archive), config=config) as reader:
            return reader.read("x")

    assert read(early, 4 * len(data)) == data
    assert read(appnote, 4 * len(data)) == data
    assert read(appnote, 4 * len(data) - 4) == data
    with pytest.raises(CorruptionError):
        read(early, 4 * len(data) - 4)


def test_a_large_member_is_not_held() -> None:
    """Held input is capped: past it, the ordinary decoder takes over at once."""
    entry = implode_entry("x", _DATA["random"], large_window=True, literal_tree=False)
    decoder = _either_rule(len(entry.data), large=True, literal=False, max_held=1_000)
    assert decoder.decompress(entry.compressed[:900]) == b""
    first = decoder.decompress(entry.compressed[900:2_000])
    assert first and entry.data.startswith(first)
    assert first + decoder.decompress(entry.compressed[2_000:]) == entry.data
    assert decoder.eof


def _zip64_entry(method: int, flags: int, payload: bytes, size: int) -> bytes:
    """One member whose ZIP64 extra field declares ``size`` over ``payload``."""
    name = b"a.txt"
    extra = struct.pack("<HHQQ", 1, 16, size, len(payload))
    fields = struct.pack(
        "<HHHHHIIIHH", 45, flags, method, 0, 0x21, 0, 0xFFFFFFFF, 0xFFFFFFFF,
        len(name), len(extra),
    )  # fmt: skip
    local = b"PK\x03\x04" + fields + name + extra + payload
    central = (
        b"PK\x01\x02" + struct.pack("<H", 45) + fields
        + struct.pack("<HHHII", 0, 0, 0, 0, 0) + name + extra
    )  # fmt: skip
    eocd = b"PK\x05\x06" + struct.pack(
        "<HHHHIIH", 0, 0, 1, 1, len(central), len(local), 0
    )
    return local + central + eocd


@pytest.mark.parametrize(
    ("method", "flags"),
    [
        pytest.param(1, 0, id="shrink"),
        pytest.param(6, 0, id="implode-4k-2trees"),
        pytest.param(6, 6, id="implode-8k-3trees"),
    ],
)
def test_a_huge_declared_size_allocates_nothing(
    method: int, flags: int, tmp_path: Path
) -> None:
    """GHSA-9hj8-73fh-9963 (Rust ``zip`` before 9.0.0): a Shrink member whose ZIP64
    size is 2**64 - 1 over a one-byte payload made the decoder reserve the declared
    size up front and abort; the advisory says Implode had the same pattern. Here
    the size only says where the data ends: a read finds the data cut short, and
    extraction refuses the ratio before decoding."""
    data = _zip64_entry(method, flags, b"\x41", 2**64 - 1)

    def reads() -> None:
        with open_archive(io.BytesIO(data)) as reader:
            with pytest.raises(TruncatedError):
                reader.read(reader.get("a.txt"))
            with pytest.raises(ResourceLimitError, match="ratio"):
                reader.extract_all(tmp_path / "out")
        with (
            open_archive(NonSeekableBytesIO(data), pipe=True) as reader,
            pytest.raises(TruncatedError),
        ):
            for _, stream in reader.stream_members():
                assert stream is not None
                stream.read()

    # Once first, so lazy imports and their bytecode (about 8 MB on a cold cache) stay
    # out of the window. About 1.5 MB measured.
    reads()
    assert traced_peak(reads) < 4 << 20


def test_a_run_of_partial_clears_costs_little() -> None:
    """A clear makes no output, so neither the ratio guard nor a read budget sees it.
    Each costs the slots it frees, not a walk over the 8k-slot table: 60,000 clears
    (135 KB) took about 28 s with the walk."""
    out = BitWriter()
    out.write(ord("A"), 9)
    for _ in range(60_000):
        out.write(256, 9)
        out.write(2, 9)
    data = out.getvalue()
    decoder = _shrink_decoder(10**9)
    start = time.perf_counter()
    assert decoder.feed(data).data == b"A"
    elapsed = time.perf_counter() - start
    assert elapsed < 5, (
        f"60,000 partial clears took {elapsed:.1f}s: a clear is walking the table again"
    )


def test_long_shrink_entries_are_stored_not_walked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Long entries are looked up, not rebuilt by walking their parents.

    KwKwK codes grow a chain of zeros to 1,791 bytes at 11 bits; then two of its longest
    codes alternate until the table is full, 6,144 codes of about 1,790 bytes each: 11
    MB from 11 KB. Each of those is a stored link, rebuilt by ``_expand`` (the count
    below; restoring the parent walk makes it 0). Stored flat, the strings would hold
    the whole output; as links the table stays small.
    """
    from archivey.internal.streams.codecs import zip_legacy_decoder

    expands = 0
    real_expand = zip_legacy_decoder._expand

    def counting_expand(*args: object) -> bytes:
        nonlocal expands
        expands += 1
        return real_expand(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(zip_legacy_decoder, "_expand", counting_expand)
    out = BitWriter()
    width = 9
    total = 0

    def write(code: int, length: int) -> None:
        nonlocal width, total
        if code >= 1 << width:
            out.write(256, width)
            out.write(1, width)
            width += 1
        out.write(code, width)
        total += length

    write(0, 1)
    for code in range(257, 2048):
        write(code, code - 255)
    for i in range(8192 - 2048):
        write(2046 + i % 2, 2047 - 255 - 1 + i % 2)
    data = out.getvalue()

    def decode() -> None:
        decoder = _shrink_decoder(total)
        got = 0
        chunk = decoder.feed(data, 1 << 16).data
        while chunk:
            assert not chunk.strip(b"\0")
            got += len(chunk)
            chunk = decoder.feed(b"", 1 << 16).data
        assert got == total
        assert not decoder.flush().data

    decode()
    assert expands >= 8192 - 2048 - 1, "long entries were walked, not looked up"
    # About 2.3 MB measured; stored flat, about 13 MB.
    assert traced_peak(decode) < 4 << 20


def _clears_among_long_links(
    top: int = 2048, rounds: int = 6, codes: int = 300
) -> bytes:
    """A zero chain up to code ``top - 1`` (11 bits by default), then ``rounds`` of a
    literal, a partial clear, and ``codes`` codes alternating between two of the
    chain's longest live codes: every lookup is a stored link, and each clear frees
    slots while links are live. By default 4.8 KB, decoding to 4.8 MB."""
    out = BitWriter()
    width = 9

    def write(code: int) -> None:
        nonlocal width
        while code >= 1 << width:
            out.write(256, width)
            out.write(1, width)
            width += 1
        out.write(code, width)

    write(0)
    for code in range(257, top):
        write(code)
    for r in range(rounds):
        write(1 + r)  # so the clear frees none of the long codes just read
        out.write(256, width)
        out.write(2, width)
        for i in range(codes):
            write(top - 1 - r - i % 2)
    return out.getvalue()


def _decode_or_error(data: bytes, chunk: int, budget: int) -> bytes | None:
    """``ShrinkDecompressor`` output with no declared size, or None if it refused it."""
    decoder = _shrink_decoder(None)
    out = bytearray()
    try:
        for i in range(0, len(data), chunk):
            out += decoder.feed(data[i : i + chunk], budget).data
            while not decoder.needs_input:
                out += decoder.feed(b"", budget).data
        out += decoder.flush().data
    except CorruptionError:
        return None
    return bytes(out)


def _reference_or_error(data: bytes) -> bytes | None:
    try:
        return unshrink_reference(data, 2**62)
    except ValueError:
        return None


def test_partial_clears_among_long_links_match_a_plain_decoder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clear never frees a stored link's base (it is an ancestor of a live slot),
    so the lookups after each clear give what a decoder that walks every code gives."""
    from archivey.internal.streams.codecs import zip_legacy_decoder

    expands = 0
    real_expand = zip_legacy_decoder._expand

    def counting_expand(*args: object) -> bytes:
        nonlocal expands
        expands += 1
        return real_expand(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(zip_legacy_decoder, "_expand", counting_expand)
    data = _clears_among_long_links()
    expected = unshrink_reference(data, 2**62)
    assert _decode_or_error(data, 1 << 20, -1) == expected
    assert expands == 6 * 300


def test_mutated_shrink_streams_match_a_plain_decoder() -> None:
    """Bit flips and cuts in streams with long links, clears and orphans: the decoder's
    stored strings, heap and leaf set give what the plain decoder's walks and scans
    give, or both refuse, whatever the chunk and read sizes."""
    rng = random.Random(1144)
    bases = [
        _clears_among_long_links(top=1024, rounds=3, codes=60),
        shrink(_DATA["letters"])[0],
        shrink(bytes(20_000) + _DATA["letters"][:10_000] + bytes(20_000))[0],
    ]
    for _ in range(60):
        data = bytearray(rng.choice(bases))
        for _ in range(rng.randint(1, 4)):
            data[rng.randrange(len(data))] ^= 1 << rng.randrange(8)
        if rng.random() < 0.2:
            data = data[: rng.randrange(1, len(data))]
        expected = _reference_or_error(bytes(data))
        chunk = rng.choice([1, 100, 1 << 20])
        budget = rng.choice([-1, 997, 1 << 16])
        got = _decode_or_error(bytes(data), chunk, budget)
        if expected is None or got is None:
            assert got is None and expected is None
        else:
            # The plain decoder has no end checks: a cut stream ends where it ends.
            assert got == expected


def test_an_orphan_reads_its_parent_slot_as_it_is_now() -> None:
    """An orphan's string is its parent slot's string when it is read, not when it was
    added, so the decoder walks it instead of storing it.

    a, b, c, 257 ("ab", adds 259 "ca"), 259 ("ca", adds 260 "abc"); the clear frees
    258, 259 and 260, the previous code 259 among them. x adds the orphan 258 under
    the free 259; y takes 259 back as "xy"; 258 then reads "xyx", where a string
    stored when 258 was added would read "cax". ``unzip`` and 7-Zip 26.05 read "xyx".
    """
    data = _codes(
        (_A, 9), (_B, 9), (ord("c"), 9), (257, 9), (259, 9), (256, 9), (2, 9),
        (_X, 9), (ord("y"), 9), (258, 9),
    )  # fmt: skip
    assert _decode_or_error(data, 1 << 20, -1) == b"abcabcaxyxyx"
    assert unshrink_reference(data, 2**62) == b"abcabcaxyxyx"


# --- the handlers, as a package's codec sees the call -----------------------------------


@pytest.mark.parametrize("pipe", [False, True])
def test_the_call_carries_the_zip_method_and_flags(
    monkeypatch: pytest.MonkeyPatch, pipe: bool
) -> None:
    """Reduce takes its factor from ``CodecCall.method_id``, Implode its settings from
    ``method_flags``: the number and the bits the ZIP headers hold."""
    data = b"the quick brown fox jumps over the lazy dog\n" * 20
    entries = [
        shrink_entry("a", data),
        reduce_entry("b", data, factor=4),
        implode_entry("c", data, large_window=True, literal_tree=False),
        implode_entry("d", data, large_window=False, literal_tree=True),
    ]
    seen: list[CodecCall] = []
    make = zip_legacy_codec._decompressor

    def spy(call: CodecCall, *args: Any) -> Any:
        # A member with one Implode flag tries both rules, each with its own decoder.
        if call not in seen:
            seen.append(call)
        return make(call, *args)

    monkeypatch.setattr(zip_legacy_codec, "_decompressor", spy)
    raw = build_zip(entries)
    source = NonSeekableBytesIO(raw) if pipe else io.BytesIO(raw)
    with open_archive(source, pipe=pipe) as reader:
        for _, stream in reader.stream_members():
            assert stream is not None
            assert stream.read() == data
    # Bits 1 and 2 only: the others say nothing to these codecs.
    assert [(c.method_id, c.method_flags & 0x6) for c in seen] == [
        (1, 0),
        (5, 0),
        (6, 0x2),
        (6, 0x4),
    ]
    assert [c.size for c in seen] == [len(data)] * 4
    assert not any(c.input_runs_on for c in seen)


def test_the_call_says_that_a_pipe_goes_on_after_the_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DCL Implode ends its own data, so it reads either way: the field says what the
    input is, not what the codec needs."""
    data = b"the quick brown fox jumps over the lazy dog\n" * 20
    entry = dcl_implode_entry("a", data, coded=False, window_bits=6)
    raw = build_zip([entry], descriptor=True)
    seen: list[CodecCall] = []
    make = zip_legacy_codec._decompressor

    def spy(call: CodecCall, *args: Any) -> Any:
        seen.append(call)
        return make(call, *args)

    monkeypatch.setattr(zip_legacy_codec, "_decompressor", spy)
    for source in (NonSeekableBytesIO(raw), io.BytesIO(raw)):
        with open_archive(source, pipe=isinstance(source, NonSeekableBytesIO)) as zf:
            assert [s.read() for _, s in zf.stream_members() if s] == [data]
    assert [c.input_runs_on for c in seen] == [True, False]


@pytest.mark.parametrize("method", [8, 12, 14, 93, 98])
def test_every_members_params_have_its_method(method: int) -> None:
    """Each branch that sets a method's own settings, and the ones with none."""
    from archivey.internal.backends.zip.reader import ZipReader

    reader = object.__new__(ZipReader)
    bodies = {
        14: b"\x09\x14\x05\x00" + bytes((0x5D,)) + (1 << 16).to_bytes(4, "little")
    }
    bodies[98] = ((8 - 1) | (1 << 4)).to_bytes(2, "little")
    loc = types.SimpleNamespace(flags=0x2)
    params = reader._member_codec_params(
        loc, io.BytesIO(bodies.get(method, b"")), method=method, size=10, keyed=False
    )
    assert (params.method_id, params.method_flags) == (method, 0x2)


@pytest.mark.parametrize("method", [None, 1, 6])
def test_reduce_needs_its_method_number(method: int | None) -> None:
    with pytest.raises(UnsupportedFeatureError, match="method number"):
        zip_legacy_codec.ReduceHandler().decompressor(
            CodecCall(size=10, method_id=method)
        )


def test_shrink_without_a_size_needs_an_input_that_ends() -> None:
    handler = zip_legacy_codec.ShrinkHandler()
    assert handler.decompressor(CodecCall(method_id=1)) is not None
    with pytest.raises(UnsupportedFeatureError, match="no end marker"):
        handler.decompressor(CodecCall(method_id=1, input_runs_on=True))
