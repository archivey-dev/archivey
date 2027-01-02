"""Members of a compressed TAR rise to ``CHECKSUM`` as soon as the block checks of
the codec cover their data (``checked_spans``), not only when a walk reaches the
stream's end.

``dev-docs/topics/verification.md`` §2.5 ("can prove files before its end").
"""

from __future__ import annotations

import bz2
import functools
import gzip
import io
import lzma
import random
import struct
import subprocess
import sys
import tarfile
import zlib
from types import FrameType
from typing import Any

import pytest

import archivey
from archivey.exceptions import CorruptionError
from archivey.internal.config import AcceleratorMode, StreamConfig
from archivey.internal.streams import checked_spans, decompressor_stream
from archivey.internal.streams.checked_spans import CheckedRangeLevels, CheckedSpans
from archivey.internal.streams.codecs import Codec, open_codec_stream
from archivey.internal.streams.codecs.deflate_decoder import GzipDecoder
from archivey.internal.streams.decompressor_stream import DecompressorStream
from archivey.types import ArchiveMember, MemberType, Verification
from tests.conftest import requires, requires_binary, requires_zstd, zstd_backend
from tests.streams_util import NonSeekableBytesIO, open_archive_or_pipe, open_mode


def test_spans_merge_where_they_touch_or_overlap() -> None:
    spans = CheckedSpans()
    spans.watch()
    spans.add(10, 20)
    spans.add(30, 40)
    assert spans.covers(10, 20)
    assert not spans.covers(10, 30)
    spans.add(20, 30)
    assert spans.covers(10, 40)
    spans.add(5, 12)
    assert spans.covers(5, 40)
    assert not spans.covers(4, 6)
    spans.add(7, 7)  # empty: nothing
    assert spans.take_new() == [(10, 20), (30, 40), (20, 30), (5, 12)]
    assert spans.take_new() == []


def test_an_empty_file_rises_with_the_checked_range_it_touches() -> None:
    """A newly checked range reaches an empty file at its start or its end, not only
    the files that hold some of its bytes."""

    def member(name: str) -> ArchiveMember:
        return ArchiveMember(name=name, type=MemberType.FILE)

    for first, second in [((0, 100), (100, 200)), ((100, 200), (0, 100))]:
        spans = CheckedSpans()
        levels = CheckedRangeLevels(spans)
        before, empty, after = member("before"), member("empty"), member("after")
        levels.track(before, 0, 100, spanning=True)
        levels.track(empty, 100, 100, spanning=True)
        levels.track(after, 100, 200, spanning=True)
        spans.add(*first)
        levels.refresh()
        assert empty.verified is Verification.CHECKSUM
        spans.add(*second)
        levels.refresh()
        assert before.verified is after.verified is Verification.CHECKSUM


def test_an_interrupted_listing_lists_every_file_when_called_again() -> None:
    """A Ctrl-C at any line of ``CheckedRangeLevels.track`` leaves no half-kept file
    behind: the next ``members()`` lists them all, and ``verify_all()`` passes."""
    names = [name for name, _ in _members()]
    # Checks that pass part-way through the listing, so a later one looks at the files
    # kept before the interrupt.
    data = _gzip_members(_tar())

    def interrupt_at(nth: int) -> None:
        """Interrupt the ``nth`` line the listing runs in ``track``, then list again."""
        lines = 0

        def on_line(frame: FrameType, event: str, arg: object) -> Any:
            nonlocal lines
            if event == "line":
                lines += 1
                if lines == nth:
                    sys.settrace(None)
                    raise KeyboardInterrupt
            return on_line

        def on_call(frame: FrameType, event: str, arg: object) -> Any:
            return (
                on_line if frame.f_code is CheckedRangeLevels.track.__code__ else None
            )

        with archivey.open_archive(io.BytesIO(data)) as reader:
            previous = sys.gettrace()
            sys.settrace(on_call)
            try:
                with pytest.raises(KeyboardInterrupt):
                    reader.members()
            finally:
                sys.settrace(previous)
            levels = reader._checked_levels  # type: ignore[attr-defined]
            if levels._lock.locked():
                # Only a trace can interrupt the line that leaves the ``with``: a real
                # signal is not handled between it and the release.
                levels._lock.release()
            assert [m.name for m in reader.members()] == names
            assert reader.verify_all().ok

    # Every line for the first few files.
    for nth in range(1, 41):
        interrupt_at(nth)


def test_new_ranges_that_follow_each_other_are_one_range() -> None:
    spans = CheckedSpans()
    spans.watch()
    spans.add(0, 5)
    spans.add(5, 9)
    assert spans.take_new() == [(0, 9)]


def test_past_the_span_limit_the_first_span_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checked_spans, "MAX_SPANS", 2)
    spans = CheckedSpans()
    for start in (0, 10, 20):
        spans.add(start, start + 5)
    assert not spans.covers(0, 5)
    assert spans.covers(10, 15)
    assert spans.covers(20, 25)


_COUNT = 30


def test_unwatched_spans_log_no_new_ranges() -> None:
    spans = CheckedSpans()
    for start in range(0, 100, 10):
        spans.add(start, start + 5)
    assert spans.covers(20, 25)
    spans.watch()
    assert spans.take_new() == []


def test_the_new_range_log_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checked_spans, "MAX_SPANS", 3)
    spans = CheckedSpans()
    spans.watch()
    for start in range(0, 100, 10):
        spans.add(start, start + 5)
    assert spans.take_new() == [(70, 75), (80, 85), (90, 95)]


@requires("bz3")
def test_bytes_decoded_from_an_index_point_are_not_checked_spans() -> None:
    """A seek to a point the file's own block headers named counts nothing: its
    offsets are the index's. A decode from the start, past the same blocks, does."""
    block = 65 << 10
    data = random.Random(3).randbytes(block * 4)
    with open_codec_stream(
        Codec.BZIP3, io.BytesIO(_bz3(data)), config=StreamConfig(seekable=True)
    ) as stream:
        engine = stream
        while not isinstance(engine, DecompressorStream):
            engine = engine._inner
        spans = engine.checked_spans
        assert stream.seek(0, io.SEEK_END) == len(data)  # the index walk
        stream.seek(2 * block)
        assert stream.read(block) == data[2 * block : 3 * block]
        assert not spans.covers(2 * block, 2 * block + 1)
        stream.seek(0)
        assert stream.read(block) == data[:block]
        assert spans.covers(0, block)


def _members(count: int = _COUNT) -> list[tuple[str, bytes]]:
    rng = random.Random(1)
    return [
        (
            f"f{i}",
            bytes(rng.choice(b"abcdefgh ") for _ in range(rng.randint(1000, 60000))),
        )
        for i in range(count)
    ]


@functools.cache
def _tar() -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        for name, data in _members():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def _bz3(data: bytes) -> bytes:
    from bz3.backends import BZ3Compressor

    compressor = BZ3Compressor(65 << 10)
    return compressor.compress(data) + compressor.flush()


def _levels_while_streaming(
    blob: bytes, source: object = None, config: object = None
) -> dict[str, Verification]:
    """Each file's level when the walk hands out the last member, before it reaches
    the stream's end."""
    files: list[archivey.ArchiveMember] = []
    levels: dict[str, Verification] = {}
    source = NonSeekableBytesIO(blob) if source is None else source
    with open_archive_or_pipe(
        source,
        **open_mode(source, streaming=True),
        config=config,
    ) as archive:
        for member, stream in archive.stream_members():
            if member.is_file:
                files.append(member)
            if member.name == f"f{_COUNT - 1}":
                levels = {m.name: m.verified for m in files}
            if stream is not None:
                stream.read()
    return levels


@pytest.mark.parametrize(
    "compress",
    [
        pytest.param(lambda data: bz2.compress(data, 1), id="bzip2"),
        pytest.param(_bz3, id="bzip3", marks=requires("bz3")),
    ],
)
def test_a_member_is_checksum_verified_once_its_blocks_pass(compress) -> None:
    levels = _levels_while_streaming(compress(_tar()))
    # The last member is still being walked, and its data may end in the stream's
    # last block. Every earlier one, small members listed after the check of their
    # block passed among them, is in checked blocks.
    names = [name for name, _ in _members()]
    early = {name: levels[name] for name in names[:-1]}
    assert set(early.values()) == {Verification.CHECKSUM}, early


def _xz_blocks(data: bytes, *options: str) -> bytes:
    """``data`` as one xz stream of 50 KiB blocks."""
    return subprocess.run(
        ["xz", "-c", "-1", "--block-size=50KiB", *options],
        input=data,
        capture_output=True,
        check=True,
    ).stdout


def _xz_streams(data: bytes) -> bytes:
    """``data`` as xz streams of 100 kB each, one block each."""
    step = 100_000
    return b"".join(
        lzma.compress(data[i : i + step], preset=1) for i in range(0, len(data), step)
    )


def _gzip_members(data: bytes) -> bytes:
    """``data`` as gzip members of 50 kB each, as ``bgzip`` and ``cat a.gz b.gz`` do."""
    step = 50_000
    return b"".join(
        gzip.compress(data[i : i + step]) for i in range(0, len(data), step)
    )


def _zstd_frames(data: bytes, *, checksum: bool = True) -> bytes:
    """``data`` as zstd frames of 50 kB each, as ``pzstd`` does."""
    zstd = zstd_backend()
    options = {zstd.CompressionParameter.checksum_flag: int(checksum)}
    step = 50_000
    return b"".join(
        zstd.compress(data[i : i + step], options=options)
        for i in range(0, len(data), step)
    )


def _lz4_frames(data: bytes, *, checksum: bool = True) -> bytes:
    """``data`` as LZ4 frames of 50 kB each."""
    import lz4.frame

    step = 50_000
    return b"".join(
        lz4.frame.compress(data[i : i + step], content_checksum=checksum)
        for i in range(0, len(data), step)
    )


@pytest.mark.parametrize(
    "compress",
    [
        pytest.param(_xz_blocks, id="xz-blocks", marks=requires_binary("xz")),
        pytest.param(_xz_streams, id="xz-streams"),
        pytest.param(_gzip_members, id="gzip-members"),
        pytest.param(_zstd_frames, id="zstd-frames", marks=requires_zstd()),
        pytest.param(_lz4_frames, id="lz4-frames", marks=requires("lz4")),
    ],
)
def test_a_member_is_checksum_verified_once_later_checks_pass(compress) -> None:
    levels = _levels_while_streaming(compress(_tar()))
    names = [name for name, _ in _members()]
    # A block is checked once the decode is past its end, so the files in the last
    # block wait for the end of the stream.
    early = {name: levels[name] for name in names[:-5]}
    assert set(early.values()) == {Verification.CHECKSUM}, early


@pytest.mark.parametrize(
    "blob",
    [
        pytest.param(lambda: gzip.compress(_tar()), id="gzip"),
        pytest.param(lambda: lzma.compress(_tar(), preset=1), id="xz-one-block"),
        pytest.param(
            lambda: _xz_blocks(_tar(), "-C", "none"),
            id="xz-no-check",
            marks=requires_binary("xz"),
        ),
        pytest.param(
            lambda: _zstd_frames(_tar(), checksum=False),
            id="zstd-no-check",
            marks=requires_zstd(),
        ),
        pytest.param(
            lambda: _lz4_frames(_tar(), checksum=False),
            id="lz4-no-check",
            marks=requires("lz4"),
        ),
    ],
)
def test_without_block_checks_nothing_rises_before_the_end(blob) -> None:
    levels = _levels_while_streaming(blob())
    assert Verification.CHECKSUM not in set(levels.values())


@pytest.mark.parametrize(
    "compress",
    [
        pytest.param(lambda data: bz2.compress(data, 1), id="bzip2"),
        pytest.param(_xz_blocks, id="xz-blocks", marks=requires_binary("xz")),
        pytest.param(_gzip_members, id="gzip-members"),
        pytest.param(_zstd_frames, id="zstd-frames", marks=requires_zstd()),
        pytest.param(_lz4_frames, id="lz4-frames", marks=requires("lz4")),
    ],
)
def test_the_members_before_a_damaged_block_are_checksum_verified(compress) -> None:
    blob = bytearray(compress(_tar()))
    blob[len(blob) * 3 // 4] ^= 0x55
    seen: list[archivey.ArchiveMember] = []
    source = NonSeekableBytesIO(bytes(blob))
    with (
        pytest.raises(CorruptionError),
        archivey.open_pipe(source) as archive,
    ):
        for member, stream in archive.stream_members():
            seen.append(member)
            if stream is not None:
                stream.read()
    files = [m for m in seen if m.is_file]
    # The first blocks hold well over the first member.
    assert files[0].verified is Verification.CHECKSUM
    assert files[-1].verified is not Verification.CHECKSUM
    # The whole-stream check did not pass, so verify_all() returns the raised ones.
    with archivey.open_archive(io.BytesIO(bytes(blob))) as archive:
        report = archive.verify_all()
        raised = [
            m
            for m in archive._listed
            if m.is_file and m.verified is Verification.CHECKSUM
        ]
    assert raised
    assert {id(m) for m in raised} <= {id(m) for m, _ in report.failures}


def _without_block(blob: bytes, index: int) -> bytes:
    """``blob``, a bzip2 stream, with its block ``index`` cut out whole: every other
    block and the end marker intact, so each block left passes its CRC and only the
    combined CRC at the end shows the gap."""
    bits = "".join(f"{byte:08b}" for byte in blob)
    magic = f"{0x314159265359:048b}"
    starts = [i for i in range(len(bits) - 47) if bits.startswith(magic, i)]
    cut = bits[: starts[index]] + bits[starts[index + 1] :]
    cut += "0" * (-len(cut) % 8)
    return bytes(int(cut[i : i + 8], 2) for i in range(0, len(cut), 8))


def test_verify_all_fails_the_files_a_cut_out_block_leaves_unconfirmed() -> None:
    """The file that straddles the gap passed every block check, with the next
    block's bytes in place of its own; only the whole-stream check, which the damage
    keeps from running, would catch it. verify_all() returns every file the block
    checks raised; their level stays."""
    blob = _without_block(bz2.compress(_tar(), 1), 2)
    contents = dict(_members())
    with archivey.open_archive(io.BytesIO(blob)) as archive:
        report = archive.verify_all()
    assert report.structure_error is not None
    failed = {m.name for m, _ in report.failures}
    raised = {
        m.name: m
        for m in archive._listed
        if m.is_file and m.verified is Verification.CHECKSUM
    }
    assert raised, "the blocks before the gap raise their files"
    assert set(raised) <= failed
    # Among them, a file whose data the gap changed.
    wrong = []
    with (
        pytest.raises(CorruptionError),
        archivey.open_archive(io.BytesIO(blob)) as archive,
    ):
        for member, stream in archive.stream_members(lambda m: m.name in raised):
            if stream is not None and stream.read() != contents[member.name]:
                wrong.append(member.name)
    assert wrong


def test_verify_all_of_an_intact_archive_fails_nothing() -> None:
    with archivey.open_archive(io.BytesIO(bz2.compress(_tar(), 1))) as archive:
        report = archive.verify_all()
        assert report.failures == ()
        assert {m.verified for m in archive.members() if m.is_file} == {
            Verification.CHECKSUM
        }


@pytest.mark.parametrize(
    "compress",
    [
        pytest.param(lambda data: bz2.compress(data, 1), id="bzip2"),
        pytest.param(gzip.compress, id="gzip"),
    ],
)
def test_verify_all_of_an_intact_archive_from_a_pipe_fails_nothing(compress) -> None:
    """A streaming walk over a source that cannot seek reads the codec's tail through
    the walk buffer's read-ahead; its end still counts as reached, so the whole-stream
    check passes and no file is left unconfirmed."""
    source = NonSeekableBytesIO(compress(_tar()))
    with archivey.open_pipe(source) as archive:
        report = archive.verify_all()
        files = [m for m in archive._listed if m.is_file]
    assert report.failures == ()
    assert {m.verified for m in files} == {Verification.CHECKSUM}


def test_listing_then_random_access_keeps_checksum() -> None:
    blob = bz2.compress(_tar(), 1)
    with archivey.open_archive(io.BytesIO(blob)) as archive:
        members = [m for m in archive.members() if m.is_file]
        assert {m.verified for m in members} == {Verification.CHECKSUM}
        with archive.open(members[10]) as stream:
            assert stream.read() == dict(_members())["f10"]
        assert members[10].verified is Verification.CHECKSUM


@requires("rapidgzip")
def test_bzip2_the_accelerator_decodes_raises_only_at_the_end(tmp_path) -> None:
    """The accelerator's bytes carry no block checks of archivey's: its files wait
    for the end of the stream, as the docs say."""
    path = tmp_path / "a.tar.bz2"
    path.write_bytes(bz2.compress(_tar(), 1))
    config = archivey.ArchiveyConfig(use_rapidgzip=AcceleratorMode.ON)
    levels = _levels_while_streaming(b"", source=path, config=config)
    assert Verification.CHECKSUM not in set(levels.values())


def _mbi(v: int) -> bytes:
    out = bytearray()
    while v >= 0x80:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v)
    return bytes(out)


def _tiny_chunk_xz(data: bytes) -> bytes:
    """One xz stream (CRC32 check, one block) storing ``data`` as one-byte LZMA2
    uncompressed chunks: a Python walk step for every four input bytes."""
    flags = b"\x00\x01"  # CRC32
    header = b"\xfd7zXZ\x00" + flags + struct.pack("<I", zlib.crc32(flags))
    # block header: size byte, flags (1 filter), filter LZMA2 id 0x21, props size 1,
    # dict byte Block header: size byte, flags (one filter), LZMA2 (0x21) with its
    # dictionary property, padding, CRC32.
    content = bytes([0x00]) + b"\x21" + b"\x01" + b"\x16"
    raw = b"\x00" + content  # size byte placeholder
    total = len(raw) + 4
    total += -total % 4
    size_byte = total // 4 - 1
    hdr = bytes([size_byte]) + content
    hdr += b"\x00" * (total - 4 - len(hdr))
    hdr += struct.pack("<I", zlib.crc32(hdr))
    chunks = bytearray()
    for i, b in enumerate(data):
        chunks += bytes([1 if i == 0 else 2, 0, 0, b])
    chunks += b"\x00"
    block = hdr + bytes(chunks)
    unpadded = len(block) + 4
    block += b"\x00" * (-len(block) % 4)
    block += struct.pack("<I", zlib.crc32(data))
    index = b"\x00" + _mbi(1) + _mbi(unpadded) + _mbi(len(data))
    index += b"\x00" * (-len(index) % 4)
    index += struct.pack("<I", zlib.crc32(index))
    back = struct.pack("<I", len(index) // 4 - 1)
    footer = struct.pack("<I", zlib.crc32(back + flags)) + back + flags + b"YZ"
    return header + block + index + footer


def test_a_walk_over_tiny_xz_chunks_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stream of one-byte chunks would make the walk for block checks a Python step
    per few input bytes; it stops early, and the decode is unchanged."""
    from archivey.internal.streams.codecs import xz_decoder

    steps = 0
    chunk = xz_decoder._XzBlockWalker._chunk

    def counting(self: object, field: bytes) -> None:
        nonlocal steps
        steps += 1
        chunk(self, field)

    monkeypatch.setattr(xz_decoder._XzBlockWalker, "_chunk", counting)
    data = random.Random(1).randbytes(50_000)
    blob = _tiny_chunk_xz(data)
    assert lzma.decompress(blob) == data
    with open_codec_stream(Codec.XZ, io.BytesIO(blob)) as stream:
        assert stream.read() == data
    assert steps < 1000


@pytest.mark.parametrize("step", [1, 7000, 1 << 20])
@pytest.mark.parametrize(
    "compress",
    [
        pytest.param(_gzip_members, id="gzip"),
        pytest.param(_zstd_frames, id="zstd", marks=requires_zstd()),
    ],
)
def test_a_damaged_frame_is_the_only_one_not_checked(compress, step: int) -> None:
    """Whatever the size of the reads, each frame counts when its own check passed.
    The largest read meets the damage in one call, and the second decode of it must
    keep the checks before the damage."""
    data = random.Random(3).randbytes(120_000)
    blob = bytearray(compress(data))
    codec = Codec.GZIP if compress is _gzip_members else Codec.ZSTD
    blob[len(blob) - 30] ^= 0xFF  # in the third frame
    stream = open_codec_stream(codec, io.BytesIO(bytes(blob)), config=StreamConfig())
    spans = checked_spans.find_checked_spans(stream)
    assert spans is not None
    with pytest.raises(CorruptionError):
        # A few small reads only: the whole file byte by byte is slow.
        stream.read(49_900)
        for _ in range(200):
            stream.read(step)
        while stream.read(1 << 20):
            pass
    assert spans.covers(0, 100_000)
    assert not spans.covers(0, 100_001)


@pytest.mark.parametrize(
    ("codec", "compress"),
    [
        pytest.param(Codec.GZIP, gzip.compress, id="gzip"),
        pytest.param(Codec.ZSTD, _zstd_frames, id="zstd", marks=requires_zstd()),
        pytest.param(Codec.LZ4, _lz4_frames, id="lz4", marks=requires("lz4")),
    ],
)
def test_a_pipe_keeps_the_check_that_passed_in_the_call_that_fails(
    codec: Codec, compress, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first frame's output is read before the end of its checksum comes. That end
    and a damaged frame then reach the decoder in one call."""
    data = random.Random(3).randbytes(50_000)
    good = compress(data)
    bad = bytearray(compress(b"x"))
    bad[-5 if codec is Codec.GZIP else -1] ^= 0xFF
    monkeypatch.setattr(decompressor_stream, "FEED_SLICE", len(good) - 1)
    source = NonSeekableBytesIO(good + bad)
    with open_codec_stream(codec, source, config=StreamConfig()) as stream:
        spans = checked_spans.find_checked_spans(stream)
        assert spans is not None
        assert stream.read(50_000) == data
        assert not spans.covers(0, 1)
        with pytest.raises(CorruptionError):
            while stream.read(50_000):
                pass
        assert spans.covers(0, 50_000)
        assert not spans.covers(0, 50_001)


def test_a_pipe_gives_the_output_of_a_member_before_a_damaged_one() -> None:
    """Both members reach the decoder in one call, and the pipe cannot go back."""
    data = random.Random(3).randbytes(5_000)
    bad = bytearray(gzip.compress(b""))
    bad[-5] ^= 0xFF
    source = NonSeekableBytesIO(gzip.compress(data) + bad)
    with open_codec_stream(Codec.GZIP, source, config=StreamConfig()) as stream:
        assert stream.read(50_000) == data
        with pytest.raises(CorruptionError):
            stream.read(1)


def test_a_flush_gives_the_member_before_a_damaged_one() -> None:
    """The input that a bounded call left over holds the end of the good member too."""
    data = random.Random(3).randbytes(5_000)
    bad = bytearray(gzip.compress(b""))
    bad[-5] ^= 0xFF
    decoder = GzipDecoder()
    first = decoder.feed(gzip.compress(data) + bad, 100)
    rest = decoder.flush()
    assert first.data + rest.data == data
    assert list(rest.checked) == [(0, 5_000)]
    assert isinstance(decoder.pending_error, CorruptionError)
