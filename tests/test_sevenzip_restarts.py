"""An ``open()`` late in a solid 7z folder starts decoding at the last LZMA2 dictionary
reset before the member, not at the folder's first byte."""

from __future__ import annotations

import contextlib
import io
import lzma
import random
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from typing import BinaryIO, cast

import pytest

from archivey import ArchiveyConfig, DiagnosticCode, DiagnosticPolicy, open_archive
from archivey.config import DecoderLimits
from archivey.exceptions import ArchiveyError, CorruptionError
from archivey.internal.backends.sevenzip import reader as sevenzip_reader
from archivey.internal.backends.sevenzip.reader import SevenZipReader
from archivey.internal.config import StreamConfig
from archivey.internal.diagnostic_contexts import (
    SolidReopenContext,
    StreamRewindContext,
)
from archivey.internal.measurement import enable_measurement
from archivey.internal.streams.codecs import lzma2_restarts
from archivey.internal.streams.codecs.base import Codec, CodecParams
from archivey.internal.streams.codecs.lzma2_restarts import (
    MIN_RESTART_DISTANCE,
    Lzma2Restarts,
)
from archivey.internal.streams.codecs.registry import open_codec_stream
from archivey.internal.streams.decompressor_stream import SeekPoint
from tests.conftest import requires, run_7z
from tests.sevenzip_salvage_util import (
    PASSWORD,
    SEVEN_ZIP,
    lzma2_blocks,
    lzma2_stream,
    requires_7zip,
    write_7z,
)

_SIZE = 500_000
_BLOCK = 1_200_000  # A member can start in one block and end in the next.
_COUNT = 12
_NAMES = tuple(f"m{i:02}.bin" for i in range(_COUNT))
_FILES = {
    # Half random, so that some chunks are stored and some are LZMA.
    name: random.Random(name).randbytes(_SIZE // 2) + name[:1].encode() * (_SIZE // 2)
    for name in _NAMES
}


@pytest.fixture(scope="module")
def archive() -> bytes:
    return write_7z(_FILES, solid=True, block_size=_BLOCK)


@pytest.fixture
def not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave a small folder to its decoder, as a large one is, rather than to
    ``KeptBlock``."""
    monkeypatch.setattr(sevenzip_reader, "_KEPT_BLOCK_SIZE", 0)


def _restart(offset: int) -> int:
    return offset // _BLOCK * _BLOCK


def test_a_late_member_decodes_from_the_last_restart(archive: bytes) -> None:
    offset = 11 * _SIZE
    with enable_measurement(), open_archive(io.BytesIO(archive)) as reader:
        assert reader.read(_NAMES[11]) == _FILES[_NAMES[11]]
        decoded = cast(SevenZipReader, reader).bytes_decompressed
    assert decoded == offset - _restart(offset) + _SIZE


class _Failing(io.BytesIO):
    """A source that raises, once ``how`` is set: for a read that goes past ``bad``, or
    for one that takes that byte, each time or only the first."""

    how: str | None = None
    bad = 0

    def read(self, n: int | None = -1, /) -> bytes:
        at = self.tell()
        end = len(self.getbuffer()) if n is None or n < 0 else at + n
        if self.how and end > self.bad and (self.how == "past" or at <= self.bad):
            if self.how == "once":
                self.how = None
            raise OSError(5, "unreadable")
        return super().read(n)


@pytest.mark.parametrize(
    ("how", "bad", "errors"),
    [
        # Before the restart that the later members are read from.
        ("at", 40_000, {"m00"}),
        ("once", 40_000, {"m00"}),
        # In the 64 KiB slice that a decode from the folder's start reads last for
        # m03, and one from the restart does not read. The other way round for m08.
        ("past", 1_032_192, {"m08", "m11"}),
        ("past", 2_310_144, {"m08", "m11"}),
        # Just after a restart, in a slice that counted from the folder's start would
        # begin before it.
        ("once", 710_000, {"m03"}),
    ],
)
def test_a_failing_source_costs_what_a_decode_from_the_restart_reads(
    archive: bytes,
    how: str,
    bad: int,
    errors: set[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also where the folder is small enough to be decoded from its start and kept. In a
    pass, both decode it from its start."""

    def outcome() -> tuple[set[str], list[str]]:
        by_name: set[str] = set()
        passes: list[str] = []
        for name in (_NAMES[i] for i in (0, 3, 8, 11)):
            source = _Failing(archive)
            with open_archive(source) as reader:
                reader.members()
                source.how, source.bad = how, bad
                try:
                    assert reader.read(name) == _FILES[name]
                except OSError:
                    by_name.add(name[:3])
            source = _Failing(archive)
            with open_archive(source) as reader:
                reader.members()
                source.how, source.bad = how, bad
                try:
                    for _, stream in reader.stream_members([name]):
                        assert stream is not None
                        assert stream.read() == _FILES[name]
                except OSError:
                    passes.append(name[:3])
        return by_name, passes

    fast = outcome()
    if how != "past" or io.DEFAULT_BUFFER_SIZE <= 65_536:
        # Python 3.15 reads the source in slices of 128 KiB.
        assert fast[0] == errors
    monkeypatch.setattr(sevenzip_reader, "_KEPT_BLOCK_SIZE", 0)
    assert fast == outcome()


@pytest.mark.parametrize("seekable", [False, True])
@pytest.mark.parametrize("how", ["past", "at", "once"])
@pytest.mark.parametrize(
    ("first", "then", "bad", "fails"),
    [
        # The decoder of the read before goes on, in the slices it began: from the
        # folder's start, and from a restart.
        ((2,), 3, 1_033_192, True),
        ((2,), 4, 1_295_336, True),
        ((7,), 8, 2_311_144, False),
        ((5, 6, 7), 8, 2_311_144, False),
        # A read back, which the kept data serves, leaves a decoder of its own.
        ((7, 0), 8, 2_311_144, True),
    ],
)
def test_a_failing_source_costs_what_a_decoder_that_reads_on_reads(
    archive: bytes,
    how: str,
    first: tuple[int, ...],
    then: int,
    bad: int,
    fails: bool,
    seekable: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def outcome() -> bool:
        source = _Failing(archive)
        with open_archive(source, seekable_members=seekable) as reader:
            reader.members()
            for i in first:
                assert reader.read(_NAMES[i]) == _FILES[_NAMES[i]]
            source.how, source.bad = how, bad
            try:
                assert reader.read(_NAMES[then]) == _FILES[_NAMES[then]]
            except OSError:
                return True
            return False

    failed = outcome()
    if not seekable and io.DEFAULT_BUFFER_SIZE <= 65_536:
        # Python 3.15 reads the source in slices of 128 KiB.
        assert failed is fails
    monkeypatch.setattr(sevenzip_reader, "_KEPT_BLOCK_SIZE", 0)
    assert failed is outcome()


@pytest.mark.parametrize("seekable", [False, True])
@pytest.mark.parametrize("seed", range(4))
def test_every_order_reads_the_same_bytes(
    archive: bytes, seed: int, seekable: bool
) -> None:
    rng = random.Random(seed)
    with open_archive(io.BytesIO(archive), seekable_members=seekable) as reader:
        for name in rng.choices(_NAMES, k=8):
            with reader.open(name) as stream:
                assert stream.read(rng.choice((0, 9_999, -1))) in (
                    b"",
                    _FILES[name][:9_999],
                    _FILES[name],
                )
            assert reader.read(name) == _FILES[name]


def test_a_restart_past_the_kept_decoder_is_used(archive: bytes) -> None:
    with enable_measurement(), open_archive(io.BytesIO(archive)) as reader:
        reader.read(_NAMES[0])
        before = cast(SevenZipReader, reader).bytes_decompressed
        reader.read(_NAMES[11])
        decoded = cast(SevenZipReader, reader).bytes_decompressed - before
    assert decoded == 11 * _SIZE - _restart(11 * _SIZE) + _SIZE


def test_reading_in_order_reads_each_chunk_header_once(
    archive: bytes, monkeypatch: pytest.MonkeyPatch, not_kept: None
) -> None:
    walks: list[tuple[int, int]] = []
    real = lzma2_restarts._walk_on

    def spy(walk, source: BinaryIO, target: int):
        found = real(walk, source, target)
        walks.append((walk.compressed, found[0].compressed))
        return found

    monkeypatch.setattr(lzma2_restarts, "_walk_on", spy)
    with open_archive(io.BytesIO(archive)) as reader:
        for name in _NAMES:
            reader.read(name)
        assert walks
        assert all(a[1] == b[0] for a, b in pairwise(walks))
        before = len(walks)
        reader.read(_NAMES[6])
        reader.read(_NAMES[5])
        assert len(walks) == before


@pytest.mark.parametrize("before", [None, *range(8)])
def test_what_was_read_before_does_not_change_the_outcome(before: int | None) -> None:
    """Damage just before a restart, between it and a kept decoder close by."""
    files = {name: random.Random(name).randbytes(5000) * 100 for name in _NAMES[:8]}
    sizes = [len(data) for data in files.values()]
    assert sum(sizes[:2]) < _BLOCK < sum(sizes[:3])
    data = bytearray(write_7z(files, solid=True, block_size=_BLOCK))
    stream = lzma2_blocks(b"".join(files.values()), _BLOCK)
    restart = lzma2_blocks(b"".join(files.values())[:_BLOCK], _BLOCK)[:-1]
    at = bytes(data).index(stream) + len(restart)
    data[at - 40 : at - 8] = bytes(b ^ 0x55 for b in data[at - 40 : at - 8])
    with open_archive(io.BytesIO(bytes(data))) as reader:
        if before is not None:
            with contextlib.suppress(ArchiveyError):
                reader.read(_NAMES[before])
        assert reader.read(_NAMES[3]) == files[_NAMES[3]]


@pytest.mark.parametrize("seekable", [False, True])
def test_only_bytes_decoded_again_are_reported(
    archive: bytes, seekable: bool, not_kept: None
) -> None:
    policy = DiagnosticPolicy(raise_on={DiagnosticCode.SOLID_OPEN_REDECOMPRESSES})
    with open_archive(
        io.BytesIO(archive),
        config=ArchiveyConfig(diagnostic_policy=policy),
        seekable_members=seekable,
    ) as reader:
        # Each from a block of its own: nothing is decoded twice.
        for index in (11, 0, 3, 6):
            assert reader.read(_NAMES[index]) == _FILES[_NAMES[index]]
    with open_archive(io.BytesIO(archive), seekable_members=seekable) as reader:
        reader.read(_NAMES[11])
        reader.read(_NAMES[10])
        (diagnostic,) = reader.diagnostics.retained
        # Both start at 4.8 MB: the block's first 200 kB again, then the member, which
        # the first open skipped.
        context = cast(SolidReopenContext, diagnostic.context)
        assert context.bytes_again == 10 * _SIZE - _restart(10 * _SIZE) + _SIZE


def test_a_seekable_member_seeks_back_to_a_restart() -> None:
    whole = b"".join(_FILES.values())
    data = write_7z({"one.bin": whole}, block_size=_BLOCK)
    with (
        open_archive(io.BytesIO(data), seekable_members=True) as reader,
        reader.open("one.bin") as stream,
    ):
        stream.seek(5_000_000)
        assert stream.read(10) == whole[5_000_000:5_000_010]
        stream.seek(_BLOCK + 10)
        assert stream.read(10) == whole[_BLOCK + 10 : _BLOCK + 20]
        (diagnostic,) = reader.diagnostics.retained
    assert diagnostic.code == DiagnosticCode.STREAM_REWIND_REDECOMPRESSES
    assert cast(StreamRewindContext, diagnostic.context).to_offset == _BLOCK


def test_a_nest_limit_keeps_the_seekable_read_right(archive: bytes) -> None:
    limits = DecoderLimits(max_nest_decoded_bytes=20_000_000)
    with open_archive(
        io.BytesIO(archive),
        seekable_members=True,
        config=ArchiveyConfig(decoder_limits=limits),
    ) as reader:
        assert reader.read(_NAMES[11]) == _FILES[_NAMES[11]]


def _damaged(archive: bytes, at: int) -> bytes:
    data = bytearray(archive)
    data[at : at + 64] = bytes(b ^ 0xFF for b in data[at : at + 64])
    return bytes(data)


def test_damage_before_the_restart_does_not_fail_a_later_member(
    archive: bytes,
) -> None:
    """The member's own checksum still covers every byte it returns."""
    # Inside the first member's stored chunks: only its data is damaged.
    with open_archive(io.BytesIO(_damaged(archive, 32 + 1000))) as reader:
        assert reader.read(_NAMES[11]) == _FILES[_NAMES[11]]
        with pytest.raises(ArchiveyError):
            reader.read(_NAMES[0])


@pytest.mark.parametrize("seekable", [False, True])
def test_members_without_a_crc_are_decoded_from_the_start(seekable: bool) -> None:
    """A wrong chunk size before a restart moves its offset, and only a CRC can tell."""
    data = bytearray(write_7z(_FILES, solid=True, block_size=_BLOCK, crcs=False))
    with open_archive(io.BytesIO(bytes(data)), seekable_members=seekable) as reader:
        assert reader.read(_NAMES[11]) == _FILES[_NAMES[11]]
    packed = _packed(_FILES)
    header = next(at for at in _headers(packed) if at and packed[at] >= 0x80)
    data[bytes(data).index(packed) + header + 2] ^= 1
    with open_archive(io.BytesIO(bytes(data)), seekable_members=seekable) as reader:
        for name in _NAMES[5:]:
            with pytest.raises(CorruptionError):
                reader.read(name)


def _packed(files: dict[str, bytes]) -> bytes:
    return lzma2_blocks(b"".join(files.values()), _BLOCK)


def _headers(data: bytes) -> Iterator[int]:
    at = 0
    while data[at]:
        yield at
        if data[at] >= 0x80:
            size = int.from_bytes(data[at + 3 : at + 5], "big") + 1
            at += size + (6 if data[at] >= 0xC0 else 5)
        else:
            at += int.from_bytes(data[at + 1 : at + 3], "big") + 4


@pytest.mark.parametrize("seed", range(60))
def test_a_damaged_chunk_header_never_changes_the_bytes_read(seed: int) -> None:
    """With each header field changed: the bytes are those of a decode from the start,
    or the read raises, or the decode from the start raises before the member."""
    rng = random.Random(seed)
    data = bytearray(_packed(_FILES))
    at = rng.choice(list(_headers(data))) + rng.randrange(6)
    data[at] = rng.randrange(256)
    offset = rng.randrange(MIN_RESTART_DISTANCE, _COUNT * _SIZE)

    def read(restarts: Lzma2Restarts | None) -> bytes | None:
        params = CodecParams(
            filters=[{"id": 0x21, "dict_size": 1 << 20}], restarts=restarts
        )
        try:
            with open_codec_stream(
                Codec.LZMA2, io.BytesIO(data), params=params
            ) as stream:
                stream.seek(offset)
                return stream.read(1000)
        except ArchiveyError:
            return None

    plain = read(None)
    if plain is not None:
        assert read(Lzma2Restarts()) == plain
    # Not decodable from the start: a restart may read on, and must not crash.
    read(Lzma2Restarts())


def _points(data: bytes, target: int) -> list[int]:
    restarts = Lzma2Restarts()
    restarts.nearest(io.BytesIO(data), target)
    return [point.decompressed_offset for point in restarts._points]


def test_the_walk_stops_at_the_target() -> None:
    data = _packed(_FILES)
    assert _points(data, 3 * _BLOCK) == [_BLOCK, 2 * _BLOCK, 3 * _BLOCK]
    assert _points(data, 3 * _BLOCK - 1) == [_BLOCK, 2 * _BLOCK]
    assert _points(data, 1 << 40) == [_BLOCK * i for i in range(1, 5)]


def test_one_reset_gives_no_points() -> None:
    assert _points(lzma2_stream(bytes(5 * _BLOCK)), 5 * _BLOCK) == []


def test_a_chain_of_tiny_chunks_is_given_up_on() -> None:
    chunk = b"\x01\x00\x00x"

    class Source(io.BytesIO):
        seeks = 0

        def seek(self, *args) -> int:
            Source.seeks += 1
            return super().seek(*args)

    source = Source(chunk * 100_000 + b"\x00")
    restarts = Lzma2Restarts()
    assert restarts.nearest(source, 1 << 30) is None
    assert Source.seeks < 2000
    restarts.nearest(source, 1 << 30)
    assert Source.seeks < 2000


@pytest.mark.parametrize(
    "chunk",
    [
        pytest.param(b"\xff\xff\xff\x00\x00\x5d\x00", id="claims 2 MiB"),
        pytest.param(b"\xe0\x10\x00\x01\x2b\x5d" + bytes(300), id="306 bytes"),
        pytest.param(b"\x02\x00\xfc" + bytes(253), id="256 bytes, stored"),
    ],
)
def test_the_walk_costs_what_the_packed_bytes_allow(chunk: bytes) -> None:
    """Whatever the chunk headers claim to unpack to."""

    class Source(io.BytesIO):
        seeks = 0

        def seek(self, *args) -> int:
            self.seeks += 1
            return super().seek(*args)

    packed = chunk * (3_000_000 // len(chunk)) + b"\x00"
    source = Source(packed)
    restarts = Lzma2Restarts()
    restarts.nearest(source, 1 << 62)
    assert source.seeks <= 1100 + len(packed) // 4096
    assert len(restarts._points) <= source.seeks


# 4,102 packed bytes that claim 2 MiB: as many restarts as the packed bytes allow.
_CLAIMS = b"\xff\xff\xff\x0f\xff\x5d" + bytes(4096)
_CLAIMED = 2 << 20


def test_an_open_costs_the_same_however_many_restarts_there_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counts the offsets read from points, in walks and in lookups."""
    count = 5000
    source = io.BytesIO(_CLAIMS * count + b"\x00")
    reads = 0

    class Counted(SeekPoint):
        def __getattribute__(self, name: str) -> object:
            nonlocal reads
            reads += name == "decompressed_offset"
            return super().__getattribute__(name)

    monkeypatch.setattr(lzma2_restarts, "SeekPoint", Counted)
    restarts = Lzma2Restarts()
    for target in range(_CLAIMED, count * _CLAIMED, _CLAIMED):  # Each walks on.
        point = restarts.nearest(source, target)
        assert point is not None and point.decompressed_offset == target
    assert len(restarts._points) == count - 1
    assert reads < 30 * count

    reads = 0
    stream = open_codec_stream(
        Codec.LZMA2,
        source,
        params=CodecParams(
            filters=[{"id": lzma.FILTER_LZMA2, "dict_size": 1 << 20}],
            restarts=restarts,
        ),
        config=StreamConfig(seekable=True),
    )
    stream.seek((count - 1) * _CLAIMED)
    assert reads < 100


@pytest.mark.parametrize("stops", [[30], [3, 10, 11, 30], range(31)])
def test_the_points_are_capped_whatever_was_read_before(
    monkeypatch: pytest.MonkeyPatch, stops: list[int]
) -> None:
    monkeypatch.setattr(lzma2_restarts, "MAX_SEEK_POINTS", 10)
    source = io.BytesIO(_CLAIMS * 31 + b"\x00")
    restarts = Lzma2Restarts()
    for stop in stops:
        restarts.nearest(source, stop * _CLAIMED)
    first_ten = [SeekPoint(i * _CLAIMED, i * len(_CLAIMS)) for i in range(1, 11)]
    assert restarts._points == first_ten
    # Past the cap the decode starts at the last point; before it nothing changes.
    assert restarts.nearest(source, 30 * _CLAIMED) == first_ten[-1]
    assert restarts.nearest(source, 4 * _CLAIMED) == first_ten[3]


def test_threads_that_walk_at_once_agree() -> None:
    count = 2000
    data = _CLAIMS * count + b"\x00"
    restarts = Lzma2Restarts()

    def lookups(seed: int) -> None:
        source = io.BytesIO(data)
        rng = random.Random(seed)
        top = 1
        while top < count - 1:
            top = min(count - 1, top + rng.randrange(1, 40))
            index = rng.randrange(1, top + 1)
            for at in (top, index):
                point = restarts.nearest(source, at * _CLAIMED + 5)
                assert point == SeekPoint(at * _CLAIMED, at * len(_CLAIMS))

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(lookups, range(6)))
    assert len(restarts._points) == count - 1


@requires_7zip
@pytest.mark.parametrize(
    "flags",
    [
        ["-m0=LZMA2:d=1m:c=1m", "-mmt=4"],
        ["-m0=LZMA2:d=1m", "-mmt=1"],
        ["-m0=LZMA2:d=1m:c=1m", "-mmt=4", "-mf=BCJ"],
        ["-m0=Delta:4", "-m1=LZMA2:d=1m:c=1m", "-mmt=4"],
        pytest.param(
            ["-m0=LZMA2:d=1m:c=1m", "-mmt=4", f"-p{PASSWORD}"],
            marks=requires("cryptography"),
        ),
    ],
    ids=["threads", "one-thread", "bcj", "delta", "aes"],
)
def test_archives_7zip_writes(tmp_path, flags: list[str]) -> None:
    assert SEVEN_ZIP is not None
    for name, data in _FILES.items():
        (tmp_path / name).write_bytes(data)
    run_7z(["a", "-ms=on", *flags, "a.7z", *_NAMES], cwd=tmp_path, program=SEVEN_ZIP)
    password = PASSWORD if flags[-1].startswith("-p") else None
    with (
        enable_measurement(),
        open_archive(tmp_path / "a.7z", password=password) as reader,
    ):
        for name in (_NAMES[11], _NAMES[5], _NAMES[0]):
            before = cast(SevenZipReader, reader).bytes_decompressed
            assert reader.read(name) == _FILES[name]
            decoded = cast(SevenZipReader, reader).bytes_decompressed - before
            if name == _NAMES[11]:
                restarts = flags == ["-m0=LZMA2:d=1m:c=1m", "-mmt=4"]
                assert (decoded < 3 * _SIZE) == restarts
