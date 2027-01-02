"""Zoo archives: what zoo 2.10 wrote, and made and damaged ones."""

from __future__ import annotations

import io
import random
import struct
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from archivey_legacy_formats import ZOO, ZooExtra, ZooOptions

import archivey
from archivey import ContainerFormat
from archivey.config import (
    DecoderLimits,
    ListingLimits,
)
from archivey.cost import AccessCost, ListingCost
from archivey.detection import DetectionConfidence
from archivey.diagnostics import DiagnosticCode, DiagnosticPolicy
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    DiagnosticRaisedError,
    ResourceLimitError,
    StreamChecksumError,
    StreamNotSeekableError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.testing import (
    SAMPLE_CHECKS,
    FormatSample,
    check_extraction_stays_inside,
    check_not_detected,
)
from archivey.types import (
    CompressionAlgorithm,
    CreateSystem,
    ExtractionStatus,
    Verification,
)
from tests.lha_util import crc16
from tests.zoo_util import Entry, build_single_file_zoo, build_zoo, lzw_random_codes

SAMPLES = Path(__file__).parents[3] / "tests" / "fixtures" / "external" / "zoo_210"


def _expected_multiblock() -> tuple[bytes, bytes]:
    rng = random.Random(12345)
    vocab = [f"word{i:03d}_".encode() for i in range(400)]
    lzw_big = b"".join(rng.choice(vocab) for _ in range(7000))
    lzh_big = bytearray()
    for i in range(24):
        lzh_big.extend(bytes([i * 11 % 256]) * (40 + (i % 9)))
        lzh_big.extend(f"block-{i:02d}-payload-".encode() * 30)
        lzh_big.extend(bytes((j * 7 + i) % 256 for j in range(128)))
    lzh_big.extend(bytes(range(256)))
    lzh_big.extend(b"Z" * 10000)
    return lzw_big, bytes(lzh_big)


def test_methods_sample_metadata_comments_and_contents(tmp_path: Path) -> None:
    arc = SAMPLES / "methods.zoo"
    info = archivey.detect_format(arc)
    assert info.format == ZOO
    assert info.confidence is DetectionConfidence.CERTAIN
    assert info.provider == "archivey-legacy-formats"

    with archivey.open_archive(arc) as reader:
        assert reader.info.format == ZOO
        assert reader.info.format_version == "2.0"
        assert reader.info.is_solid is False
        assert reader.info.comment == "Sample archive comment\nLine two\n"
        assert reader.info.cost.listing_cost is ListingCost.REQUIRES_SCANNING
        assert reader.info.cost.access_cost is AccessCost.DIRECT

        members = reader.members()
        assert reader.info.extra[ZooExtra.DELETED_COUNT] == 0
        assert [m.name for m in members] == [
            "stored.txt",
            "lzw.txt",
            "lzh.txt",
            "empty.txt",
            "sub/nested/very_long_filename_beyond_dos_8_3_limit.txt",
        ]

        by_name = {m.name: m for m in members}
        expected_mtime = datetime(2024, 6, 15, 14, 30, 20, tzinfo=UTC)

        assert by_name["stored.txt"].compression[0].algo == CompressionAlgorithm.STORED
        assert by_name["stored.txt"].mode == 0o644
        assert by_name["stored.txt"].comment == "Comment for stored.txt\n"
        assert by_name["stored.txt"].modified == expected_mtime
        assert by_name["stored.txt"].create_system is CreateSystem.UNIX
        assert by_name["stored.txt"].verifiable is Verification.CHECKSUM
        assert by_name["stored.txt"].verified is Verification.UNLOCKED

        assert by_name["lzw.txt"].compression[0].algo == CompressionAlgorithm("lzw")
        assert by_name["lzw.txt"].mode == 0o640
        assert by_name["lzw.txt"].compressed_size < by_name["lzw.txt"].size

        assert by_name["lzh.txt"].compression[0].algo == CompressionAlgorithm("lzh")
        assert by_name["lzh.txt"].mode == 0o755
        assert by_name["lzh.txt"].compressed_size < by_name["lzh.txt"].size

        assert by_name["empty.txt"].size == 0
        assert by_name["empty.txt"].compressed_size == 0

        long_m = by_name["sub/nested/very_long_filename_beyond_dos_8_3_limit.txt"]
        assert long_m.mode == 0o600
        assert long_m.compression[0].algo == CompressionAlgorithm("lzh")

        assert reader.read("stored.txt") == b"Hello stored world!\n"
        assert (
            reader.read("lzw.txt")
            == b"The quick brown fox jumps over the lazy dog.\n" * 40
        )
        assert reader.read("lzh.txt") == (
            b"Zoo LZH method 2 sample line 0123456789.\n" * 50
        ) + bytes(range(64))
        assert reader.read("empty.txt") == b""
        assert reader.read(long_m) == b"Nested long filename payload.\n" * 20

        for m in members:
            assert m.verified is Verification.CHECKSUM

        verify = reader.verify_all()
        assert verify.ok
        assert reader.diagnostics.total_count == 0

        report = reader.extract_all(tmp_path)
        assert all(r.status is ExtractionStatus.EXTRACTED for r in report.results)
        assert (
            tmp_path / "sub/nested/very_long_filename_beyond_dos_8_3_limit.txt"
        ).read_bytes() == b"Nested long filename payload.\n" * 20


def test_multiblock_lzw_and_lzh_seeking_and_concurrency() -> None:
    expected_lzw, expected_lzh = _expected_multiblock()
    arc = SAMPLES / "multiblock.zoo"

    with archivey.open_archive(
        arc, seekable_members=True, concurrent_operations=True
    ) as reader:
        assert reader.read("lzw_13bit.dat") == expected_lzw
        assert reader.read("lzh_multi.dat") == expected_lzh

        with reader.open("lzw_13bit.dat") as s1, reader.open("lzh_multi.dat") as s2:
            assert s1.read(200) == expected_lzw[:200]
            assert s2.read(200) == expected_lzh[:200]
            s1.seek(40000)
            assert s1.read(300) == expected_lzw[40000:40300]
            s1.seek(17)
            assert s1.read(50) == expected_lzw[17:67]
            s2.seek(-128, 2)
            assert s2.read() == expected_lzh[-128:]

        assert reader.verify_all().ok


def test_generations_and_deleted_default_vs_opt_in(tmp_path: Path) -> None:
    arc = SAMPLES / "generations_deleted.zoo"

    # Default: active generations listed (latest is_current=True), deleted hidden
    with archivey.open_archive(arc) as reader:
        members = reader.members()
        assert reader.info.extra[ZooExtra.DELETED_COUNT] == 2
        assert [m.name for m in members] == [
            "notes.txt",
            "notes.txt",
            "notes.txt",
            "kept.txt",
        ]
        assert [m.is_current for m in members] == [False, False, True, True]
        assert [m.extra.get(ZooExtra.GENERATION) for m in members] == [1, 2, 3, 1]
        assert all(ZooExtra.DELETED not in m.extra for m in members)

        # Older generations can be opened directly; name lookup gets latest
        assert reader.read(members[0]) == b"notes generation 1 content\n" * 8
        assert reader.read(members[1]) == b"notes generation 2 content (LZH)\n" * 10
        assert reader.read("notes.txt") == b"notes generation 3 latest content\n" * 12
        assert reader.read("kept.txt") == b"this file remains active\n"

        # extract_all writes only current generation and skips deleted entries
        report = reader.extract_all(tmp_path)
        statuses = [(r.member.name, r.status) for r in report.results]
        assert statuses == [
            ("notes.txt", ExtractionStatus.SUPERSEDED),
            ("notes.txt", ExtractionStatus.SUPERSEDED),
            ("notes.txt", ExtractionStatus.EXTRACTED),
            ("kept.txt", ExtractionStatus.EXTRACTED),
        ]
        assert (tmp_path / "notes.txt").read_bytes() == (
            b"notes generation 3 latest content\n" * 12
        )
        assert not (tmp_path / "removed.txt").exists()
        assert DiagnosticCode.MEMBER_NAME_DUPLICATE in reader.diagnostics.counts

    # Opt-in: ZooOptions(include_deleted=True) exposes deleted entries for recovery
    cfg = archivey.ArchiveyConfig(format_options=[ZooOptions(include_deleted=True)])
    with archivey.open_archive(arc, config=cfg) as reader:
        members = reader.members()
        assert [m.name for m in members] == [
            "notes.txt",
            "notes.txt",
            "notes.txt",
            "notes.txt",
            "removed.txt",
            "kept.txt",
        ]
        assert [m.is_current for m in members] == [False] * 3 + [True, False, True]
        assert members[0].extra.get(ZooExtra.DELETED) is True
        assert reader.read(members[0]) == (
            b"notes pre-generation (will be deleted on replace)\n" * 5
        )
        assert members[4].extra.get(ZooExtra.DELETED) is True
        assert reader.read(members[4]) == b"this file was deleted with zoo D\n"


def test_empty_active_archive() -> None:
    arc = SAMPLES / "empty.zoo"
    with archivey.open_archive(arc) as reader:
        assert reader.members() == []
        assert reader.info.extra[ZooExtra.DELETED_COUNT] == 1

    cfg = archivey.ArchiveyConfig(format_options=[ZooOptions(include_deleted=True)])
    with archivey.open_archive(arc, config=cfg) as reader:
        members = reader.members()
        assert len(members) == 1
        assert members[0].name == "temp.txt"
        assert members[0].extra.get(ZooExtra.DELETED) is True
        assert reader.read(members[0]) == b"temporary"


def test_format_policies() -> None:
    arc = SAMPLES / "methods.zoo"

    # exclude container
    no_zoo = archivey.ArchiveyConfig(
        formats=archivey.FormatPolicy(exclude={ContainerFormat("zoo")})
    )
    with pytest.raises(UnsupportedFeatureError):
        archivey.open_archive(arc, config=no_zoo)

    # exclude compression algorithms per member
    no_lzw = archivey.ArchiveyConfig(
        formats=archivey.FormatPolicy(exclude={CompressionAlgorithm("lzw")})
    )
    with archivey.open_archive(arc, config=no_lzw) as reader:
        assert reader.read("stored.txt") == b"Hello stored world!\n"
        with pytest.raises(UnsupportedFeatureError):
            reader.read("lzw.txt")

    no_lzh = archivey.ArchiveyConfig(
        formats=archivey.FormatPolicy(exclude={CompressionAlgorithm("lzh")})
    )
    with archivey.open_archive(arc, config=no_lzh) as reader:
        assert reader.read("stored.txt") == b"Hello stored world!\n"
        with pytest.raises(UnsupportedFeatureError):
            reader.read("lzh.txt")


def test_a_pipe_is_refused() -> None:
    raw = io.BytesIO((SAMPLES / "methods.zoo").read_bytes())
    with pytest.raises(StreamNotSeekableError, match="directory entries and comments"):
        archivey.open_pipe(raw)


def test_every_one_bit_damage_is_refused_or_harmless() -> None:
    """A flipped bit in the compressed data either raises or changes nothing."""
    data = (SAMPLES / "methods.zoo").read_bytes()
    with archivey.open_archive(io.BytesIO(data)) as reader:
        good = {m.name: reader.read(m) for m in reader.members()}
    rng = random.Random(3)
    for _ in range(150):
        damaged = bytearray(data)
        damaged[rng.randrange(42, len(data))] ^= 1 << rng.randrange(8)
        try:
            with archivey.open_archive(io.BytesIO(damaged)) as reader:
                for member in reader.members():
                    try:
                        read = reader.read(member)
                    except ArchiveyError:
                        continue
                    assert read == good[member.name]
        except ArchiveyError:
            continue


def _recompute_type2_dir_crc(buf: bytearray, entry_pos: int) -> None:
    (var_len,) = struct.unpack_from("<H", buf, entry_pos + 51)
    buf[entry_pos + 54 : entry_pos + 56] = b"\x00\x00"
    crc = crc16(buf[entry_pos : entry_pos + 56 + var_len])
    struct.pack_into("<H", buf, entry_pos + 54, crc)


def test_zoo_type0_header_and_type1_entry() -> None:
    data = build_zoo(
        [
            Entry(
                name=b"OLDFILE.TXT",
                data=b"legacy zoo 1.x content",
                dtype=1,
                use_long_name=False,
            )
        ],
        header_type=0,
    )
    with archivey.open_archive(io.BytesIO(data)) as reader:
        assert reader.info.format_version == "1.0"
        assert reader.info.comment is None
        members = reader.members()
        assert len(members) == 1
        m = members[0]
        assert m.name == "OLDFILE.TXT"
        assert m.mode is None
        assert m.create_system is None
        assert m.modified == datetime(2024, 6, 15, 14, 30, 20)
        assert m.modified.tzinfo is None
        assert reader.read(m) == b"legacy zoo 1.x content"


def test_timezones_and_invalid_timestamps() -> None:
    # The zone counts quarters of an hour west of UTC, and 127 means none.
    data = build_zoo(
        [
            Entry(name=b"west.txt", data=b"w", tz=20),
            Entry(name=b"east.txt", data=b"e", tz=-8),
            Entry(name=b"naive.txt", data=b"n", tz=127),
            Entry(name=b"badtz.txt", data=b"b", tz=100),
            Entry(
                name=b"baddate.txt",
                data=b"d",
                dos_date=((2024 - 1980) << 9) | (13 << 5) | 1,  # month 13
                tz=0,
            ),
            Entry(name=b"notime.txt", data=b"z", dos_date=0, dos_time=0, tz=0),
        ]
    )
    with archivey.open_archive(io.BytesIO(data)) as reader:
        by_name = {m.name: m for m in reader.members()}
        assert by_name["west.txt"].modified == datetime(
            2024, 6, 15, 14, 30, 20, tzinfo=timezone(timedelta(hours=-5))
        )
        assert by_name["east.txt"].modified == datetime(
            2024, 6, 15, 14, 30, 20, tzinfo=timezone(timedelta(hours=2))
        )
        assert by_name["naive.txt"].modified == datetime(2024, 6, 15, 14, 30, 20)
        assert by_name["naive.txt"].modified.tzinfo is None

        # Out-of-range tz leaves naive time and records MEMBER_TIMESTAMP_INVALID
        assert by_name["badtz.txt"].modified == datetime(2024, 6, 15, 14, 30, 20)
        assert by_name["badtz.txt"].modified.tzinfo is None
        assert any(
            d.code is DiagnosticCode.MEMBER_TIMESTAMP_INVALID
            for d in by_name["badtz.txt"].diagnostics
        )

        # Invalid DOS date leaves modified None and records MEMBER_TIMESTAMP_INVALID
        assert by_name["baddate.txt"].modified is None
        assert any(
            d.code is DiagnosticCode.MEMBER_TIMESTAMP_INVALID
            for d in by_name["baddate.txt"].diagnostics
        )

        # Zero DOS stamp means unset (no diagnostic)
        assert by_name["notime.txt"].modified is None
        assert by_name["notime.txt"].diagnostics == ()


def test_fallback_encoding_and_system_ids() -> None:
    data = build_zoo(
        [
            Entry(
                name=b"caf\xe9.txt",
                dirname=b"r\xe9p",
                data=b"hi",
                comment=b"r\xe9sum\xe9",
                system_id=0,
            ),
            Entry(
                name=b"dos.txt",
                dirname=b"dir\\sub",
                data=b"dos",
                system_id=1,
                fattr=0,
            ),
            Entry(name=b"port.txt", data=b"p", system_id=2, fattr=0),
            Entry(name=b"unk.txt", data=b"u", system_id=99, fattr=0),
        ],
        archive_comment=b"archive \xe9",
    )
    cfg = archivey.ArchiveyConfig(fallback_encoding="latin-1")
    with archivey.open_archive(io.BytesIO(data), config=cfg) as reader:
        assert reader.info.comment == "archive é"
        by_name = {m.name: m for m in reader.members()}
        m_cafe = by_name["rép/café.txt"]
        assert m_cafe.name_encoding == "latin-1"
        assert m_cafe.comment == "résumé"
        assert m_cafe.create_system is CreateSystem.UNIX
        assert DiagnosticCode.MEMBER_NAME_FALLBACK_ENCODING in reader.diagnostics.counts

        assert by_name["dir/sub/dos.txt"].create_system is CreateSystem.FAT
        assert by_name["dir/sub/dos.txt"].mode is None
        assert by_name["port.txt"].create_system is None
        assert by_name["unk.txt"].create_system is CreateSystem.UNKNOWN


def test_trailing_data_vs_zero_padding() -> None:
    zero_padded = build_zoo([Entry(name=b"a.txt", data=b"ok")], trailing=b"\x00" * 32)
    with archivey.open_archive(io.BytesIO(zero_padded)) as reader:
        assert reader.read("a.txt") == b"ok"
        assert reader.diagnostics.total_count == 0

    with_junk = build_zoo([Entry(name=b"a.txt", data=b"ok")], trailing=b"\x00\x00EXTRA")
    with archivey.open_archive(io.BytesIO(with_junk)) as reader:
        assert reader.read("a.txt") == b"ok"
        assert reader.diagnostics.counts[DiagnosticCode.ARCHIVE_TRAILING_DATA] == 1
        # Listing a second time must not duplicate the diagnostic
        reader.members()
        assert reader.diagnostics.counts[DiagnosticCode.ARCHIVE_TRAILING_DATA] == 1

    strict = archivey.ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with (
        archivey.open_archive(io.BytesIO(with_junk), config=strict) as reader,
        pytest.raises(DiagnosticRaisedError),
    ):
        reader.members()


def test_hostile_header_corruption() -> None:
    good = bytearray(build_zoo([Entry(name=b"a.txt", data=b"hello")]))

    # Bad zoo_minus consistency field
    bad_minus = bytearray(good)
    struct.pack_into("<I", bad_minus, 28, 0x12345678)
    with pytest.raises(CorruptionError):
        archivey.open_archive(io.BytesIO(bad_minus), format="zoo")

    # zoo_start inside header
    bad_start = bytearray(good)
    struct.pack_into("<II", bad_start, 24, 10, (-10) & 0xFFFFFFFF)
    with pytest.raises(CorruptionError):
        archivey.open_archive(io.BytesIO(bad_start), format="zoo")

    # zoo_start between 34 and 42
    mid_start = bytearray(good)
    struct.pack_into("<II", mid_start, 24, 38, (-38) & 0xFFFFFFFF)
    with pytest.raises(CorruptionError):
        archivey.open_archive(io.BytesIO(mid_start), format="zoo")

    # Unsupported header_type
    bad_htype = bytearray(good)
    bad_htype[34] = 9
    with pytest.raises(UnsupportedFeatureError):
        archivey.open_archive(io.BytesIO(bad_htype), format="zoo")

    # Archive comment pointing inside header
    bad_acmt = bytearray(good)
    struct.pack_into("<IH", bad_acmt, 35, 10, 5)
    with pytest.raises(CorruptionError):
        archivey.open_archive(io.BytesIO(bad_acmt), format="zoo")

    # Archive comment truncated past EOF
    trunc_acmt = bytearray(good)
    struct.pack_into("<IH", trunc_acmt, 35, len(good), 20)
    with pytest.raises(TruncatedError):
        archivey.open_archive(io.BytesIO(trunc_acmt), format="zoo")


def test_hostile_directory_cycles_and_bad_fields() -> None:
    base = build_zoo(
        [
            Entry(name=b"a.txt", data=b"aaa"),
            Entry(name=b"b.txt", data=b"bbb"),
        ]
    )

    # Self-loop: entry 0 next -> 42 (itself)
    self_loop = bytearray(base)
    struct.pack_into("<I", self_loop, 42 + 6, 42)
    _recompute_type2_dir_crc(self_loop, 42)
    with (
        archivey.open_archive(io.BytesIO(self_loop)) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.members()

    # 2-node cycle: entry 1 next -> 42
    (entry1_pos,) = struct.unpack_from("<I", base, 42 + 6)
    two_cycle = bytearray(base)
    struct.pack_into("<I", two_cycle, entry1_pos + 6, 42)
    _recompute_type2_dir_crc(two_cycle, entry1_pos)
    with (
        archivey.open_archive(io.BytesIO(two_cycle)) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.members()

    # Bad directory entry CRC-16
    bad_dcrc = bytearray(base)
    bad_dcrc[42 + 54] ^= 0xFF
    with (
        archivey.open_archive(io.BytesIO(bad_dcrc)) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.members()

    # Oversized var_dir_len
    huge_vlen = bytearray(base)
    struct.pack_into("<H", huge_vlen, 42 + 51, 50000)
    with (
        archivey.open_archive(io.BytesIO(huge_vlen)) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.members()

    # Slash in base filename
    slash_name = build_zoo([Entry(name=b"bad/name.txt", data=b"x")])
    with (
        archivey.open_archive(io.BytesIO(slash_name)) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.members()

    # Empty filename
    empty_name = build_zoo([Entry(name=b"", data=b"x", use_long_name=False)])
    with (
        archivey.open_archive(io.BytesIO(empty_name)) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.members()

    # Unsupported compression method
    bad_method = build_zoo([Entry(name=b"m.txt", data=b"abc", method=7)])
    with archivey.open_archive(io.BytesIO(bad_method)) as reader:
        assert len(reader.members()) == 1
        with pytest.raises(UnsupportedFeatureError):
            reader.read("m.txt")

    # Unsupported file structure: that member alone is refused
    bad_struc = build_zoo(
        [Entry(name=b"s.txt", data=b"abc", struc=2), Entry(name=b"t.txt", data=b"t")]
    )
    with archivey.open_archive(io.BytesIO(bad_struc)) as reader:
        assert [m.name for m in reader.members()] == ["s.txt", "t.txt"]
        assert reader.read("t.txt") == b"t"
        with pytest.raises(UnsupportedFeatureError, match="file structure 2"):
            reader.read("s.txt")

    # Invalid deleted flag
    bad_del = build_zoo([Entry(name=b"d.txt", data=b"abc", deleted=2)])
    with (
        archivey.open_archive(io.BytesIO(bad_del)) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.members()


def test_many_deleted_entries_bounded_by_max_members() -> None:
    entries = [
        Entry(name=f"del_{i}.txt".encode(), data=b"x", deleted=1) for i in range(10)
    ]
    data = build_zoo(entries)
    cfg = archivey.ArchiveyConfig(listing_limits=ListingLimits(max_members=5))
    with (
        archivey.open_archive(io.BytesIO(data), config=cfg) as reader,
        pytest.raises(ResourceLimitError),
    ):
        reader.members()


def test_data_crc_mismatch_and_size_errors() -> None:
    # Bad CRC-16 on stored data
    bad_crc = build_zoo([Entry(name=b"a.txt", data=b"hello", file_crc=0x1234)])
    with (
        archivey.open_archive(io.BytesIO(bad_crc)) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.read("a.txt")

    # Stored entry where org_size != size_now
    size_mismatch = build_zoo([Entry(name=b"a.txt", data=b"hello", org_size=10)])
    with (
        archivey.open_archive(io.BytesIO(size_mismatch)) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.read("a.txt")

    # Data offset pointing past EOF
    past_eof = bytearray(build_zoo([Entry(name=b"a.txt", data=b"hello")]))
    struct.pack_into("<I", past_eof, 42 + 10, len(past_eof) + 100)
    _recompute_type2_dir_crc(past_eof, 42)
    with (
        archivey.open_archive(io.BytesIO(past_eof)) as reader,
        pytest.raises(TruncatedError),
    ):
        reader.read("a.txt")


@pytest.mark.parametrize(
    ("end", "error"), [([], TruncatedError), ([400, 257], CorruptionError)]
)
def test_damaged_lzw_gives_the_same_bytes_for_every_read_size(
    end: list[int], error: type[CorruptionError]
) -> None:
    codes = [256, *b"ABCDE", *end]
    bits = sum(code << (9 * at) for at, code in enumerate(codes))
    packed = bits.to_bytes((9 * len(codes) + 7) // 8, "little")
    raw = build_zoo([Entry(name=b"cut.txt", data=packed, method=1, org_size=10)])
    for size in (1, 3, 10):
        got = b""
        with (
            archivey.open_archive(io.BytesIO(raw)) as reader,
            reader.open("cut.txt") as stream,
        ):
            with pytest.raises(error):
                while chunk := stream.read(size):
                    got += chunk
            with pytest.raises(error):
                stream.read(1)
        assert got == b"ABCDE"


@pytest.mark.parametrize("error_type", [CorruptionError, StreamChecksumError])
def test_lzw_raises_the_error_of_the_stream_it_reads(
    error_type: type[CorruptionError],
) -> None:
    """Damage of the archive that a Zoo archive is stored in: the error is not taken for
    damage of the LZW data, and keeps what it says."""
    from archivey_legacy_formats.lzh_decoder import LzhStream, decompressor

    error = error_type("outer", member_name="outer.zoo")

    class Fails(io.BytesIO):
        def read(self, n: int | None = -1, /) -> bytes:
            data = super().read(n)
            if not data:
                raise error
            return data

    codes = [256, *b"ABCDE", *b"ABC"]  # 9 bits each, so whole bytes: 72 bits
    packed = sum(code << 9 * i for i, code in enumerate(codes)).to_bytes(11, "little")
    stream = LzhStream(Fails(packed[:9]), "zoo_lzw", 100, decompressor)
    got = stream.read(100)
    assert b"ABCDEABC".startswith(got)
    assert got
    for _ in range(2):
        with pytest.raises(error_type) as raised:
            stream.read(100)
        assert raised.value is error


def test_lzw_damage_raises_before_the_source_is_read_again() -> None:
    """Damage met after output that one read returned raises from the next read, which
    does not read the source first: its error would hide the damage."""
    from archivey_legacy_formats.lzh_decoder import LzhStream, decompressor

    class OneRead(io.BytesIO):
        def read(self, n: int | None = -1, /) -> bytes:
            data = super().read(n)
            if not data:
                raise OSError("read after the damage")
            return data

    packed = sum(code << 9 * i for i, code in enumerate((256, 65, 400)))
    stream = LzhStream(
        OneRead(packed.to_bytes(4, "little")), "zoo_lzw", 9, decompressor
    )
    assert stream.read(9) == b"A"
    for _ in range(2):
        with pytest.raises(CorruptionError, match="code 400"):
            stream.read(9)


def test_an_lzw_read_goes_on_after_its_source_raised_an_interrupt() -> None:
    """A read of the source that raised took nothing from the decoder."""
    from archivey_legacy_formats.lzh_decoder import LzhStream, decompressor

    class Interrupted(io.BytesIO):
        armed = True

        def read(self, n: int | None = -1, /) -> bytes:
            if self.armed:
                self.armed = False
                raise KeyboardInterrupt
            return super().read(n)

    source = Interrupted(_packed("methods.zoo", "lzw.txt"))
    content = METHODS_FILES["lzw.txt"]
    stream = LzhStream(source, "zoo_lzw", len(content), decompressor)
    with pytest.raises(KeyboardInterrupt):
        stream.read(5)
    got = b""
    while piece := stream.read(1000):
        got += piece
    assert got == content


@pytest.mark.parametrize("read_size", [1, 1000, 1 << 16])
def test_lzw_reads_random_codes_as_a_plain_table_does(read_size: int) -> None:
    """A full table, clears at any point and a code for the entry it makes itself, which
    zoo's own files seldom have."""
    rng = random.Random(5)
    for codes in (1, 30, 300, 9000):
        packed, content = lzw_random_codes(rng, codes)
        entry = Entry(
            name=b"a",
            data=packed,
            method=1,
            org_size=len(content),
            file_crc=crc16(content),
        )
        if read_size == 1:
            content = content[:5000]
        with (
            archivey.open_archive(io.BytesIO(build_zoo([entry]))) as reader,
            reader.open("a") as stream,
        ):
            got = b""
            while len(got) < len(content):
                piece = stream.read(read_size)
                assert piece
                got += piece
            assert got == content


def test_hostile_lzw_streams() -> None:
    def _pack_lzw_codes(codes: list[tuple[int, int]]) -> bytes:
        acc = 0
        bits = 0
        out = bytearray()
        for code, width in codes:
            acc |= code << bits
            bits += width
            while bits >= 8:
                out.append(acc & 0xFF)
                acc >>= 8
                bits -= 8
        if bits:
            out.append(acc & 0xFF)
        return bytes(out)

    # 1. Missing EOF code -> TruncatedError
    no_eof = _pack_lzw_codes([(256, 9), (ord("A"), 9)])
    arc1 = build_zoo([Entry(name=b"a.txt", data=no_eof, method=1, org_size=1)])
    with archivey.open_archive(io.BytesIO(arc1)) as r, pytest.raises(TruncatedError):
        r.read("a.txt")

    # 2. Invalid initial code (>= 256 and not CLEAR/EOF) -> CorruptionError
    bad_init = _pack_lzw_codes([(256, 9), (300, 9), (257, 9)])
    arc2 = build_zoo([Entry(name=b"a.txt", data=bad_init, method=1, org_size=5)])
    with archivey.open_archive(io.BytesIO(arc2)) as r, pytest.raises(CorruptionError):
        r.read("a.txt")

    # 3. Code out of table bounds -> CorruptionError
    bad_code = _pack_lzw_codes([(256, 9), (ord("A"), 9), (400, 9), (257, 9)])
    arc3 = build_zoo([Entry(name=b"a.txt", data=bad_code, method=1, org_size=5)])
    with archivey.open_archive(io.BytesIO(arc3)) as r, pytest.raises(CorruptionError):
        r.read("a.txt")

    # 4. Stream produces more bytes than org_size -> CorruptionError
    overrun = _pack_lzw_codes(
        [(256, 9), (ord("A"), 9), (ord("B"), 9), (ord("C"), 9), (257, 9)]
    )
    arc4 = build_zoo(
        [
            Entry(
                name=b"a.txt",
                data=overrun,
                method=1,
                org_size=2,
                file_crc=crc16(b"AB"),
            )
        ]
    )
    with archivey.open_archive(io.BytesIO(arc4)) as r, pytest.raises(CorruptionError):
        r.read("a.txt")

    # 5. Empty 0-byte LZW stream (CLEAR + EOF) works cleanly
    empty_lzw = _pack_lzw_codes([(256, 9), (257, 9)])
    arc5 = build_zoo(
        [Entry(name=b"e.txt", data=empty_lzw, method=1, org_size=0, file_crc=0)]
    )
    with archivey.open_archive(io.BytesIO(arc5)) as r:
        assert r.read("e.txt") == b""


def test_hostile_lzh_streams_and_bomb_protection() -> None:
    def _pack_msb(items: list[tuple[int, int]]) -> bytes:
        acc = 0
        bits = 0
        out = bytearray()
        for val, width in items:
            acc = (acc << width) | (val & ((1 << width) - 1))
            bits += width
            while bits >= 8:
                bits -= 8
                out.append((acc >> bits) & 0xFF)
                acc &= (1 << bits) - 1
        if bits:
            out.append((acc << (8 - bits)) & 0xFF)
        return bytes(out)

    # 1. Valid 0-byte LZH stream (16-bit blocksize=0)
    arc_empty = build_zoo(
        [Entry(name=b"e.txt", data=b"\x00\x00", method=2, org_size=0, file_crc=0)]
    )
    with archivey.open_archive(io.BytesIO(arc_empty)) as r:
        assert r.read("e.txt") == b""

    # 2. Truncated LZH (1 byte only) -> TruncatedError
    arc_trunc = build_zoo(
        [Entry(name=b"t.txt", data=b"\x00", method=2, org_size=1, file_crc=0)]
    )
    with (
        archivey.open_archive(io.BytesIO(arc_trunc)) as r,
        pytest.raises(TruncatedError),
    ):
        r.read("t.txt")

    # 3. A match before the first byte of output copies spaces, as for LHA, and the
    # CRC-16 refuses the result
    # Blocksize=1, T=const(0), C=const(256 => match len 3), P=const(0 => dist 0)
    bad_backref = _pack_msb(
        [
            (1, 16),  # blocksize = 1
            (0, 5),
            (0, 5),  # T table: n=0, const=0
            (0, 9),
            (256, 9),  # C table: n=0, const=256 (match len 3)
            (0, 4),
            (0, 4),  # P table: n=0, const=0 (dist 0)
            (0, 16),  # blocksize = 0
        ]
    )
    arc_backref = build_zoo(
        [Entry(name=b"b.txt", data=bad_backref, method=2, org_size=3, file_crc=0)]
    )
    with (
        archivey.open_archive(io.BytesIO(arc_backref)) as r,
        pytest.raises(CorruptionError),
    ):
        r.read("b.txt")

    # 4. Crafted 0-bit constant-symbol LZH decompression bomb:
    # ~10 bytes expanding to 10 MiB of 'A's -> stopped by DecoderLimits.max_ratio!
    # Block 1: 1 literal 'A' (65); Block 2: 65535 matches of len 256 (16 MiB)
    bomb_blocks = _pack_msb(
        [
            (1, 16),
            (0, 5),
            (0, 5),
            (0, 9),
            (ord("A"), 9),
            (0, 4),
            (0, 4),
            (65535, 16),
            (0, 5),
            (0, 5),
            (0, 9),
            (509, 9),  # match_len = 509 - 256 + 3 = 256
            (0, 4),
            (0, 4),  # dist = 0
            (0, 16),
        ]
    )
    arc_bomb = build_zoo(
        [
            Entry(
                name=b"bomb.bin",
                data=bomb_blocks,
                method=2,
                org_size=10_000_000,
                file_crc=0,
            )
        ]
    )
    cfg = archivey.ArchiveyConfig(
        decoder_limits=DecoderLimits(max_ratio=100.0, ratio_activation_threshold=4096)
    )
    with (
        archivey.open_archive(io.BytesIO(arc_bomb), config=cfg) as r,
        pytest.raises(ResourceLimitError),
    ):
        r.read("bomb.bin")

    # 5. The same with size 100: the blocks go on after the member's end.
    arc_overrun = build_zoo(
        [
            Entry(
                name=b"over.bin",
                data=bomb_blocks,
                method=2,
                org_size=100,
                file_crc=crc16(b"A" * 100),
            )
        ]
    )
    with (
        archivey.open_archive(io.BytesIO(arc_overrun)) as r,
        pytest.raises(CorruptionError, match="goes on after"),
    ):
        r.read("over.bin")

    # A last block with more commands than the member has bytes, all of no bits
    long_block = _pack_msb(
        [(200, 16), (0, 5), (0, 5), (0, 9), (ord("A"), 9), (0, 4), (0, 4), (0, 16)]
    )
    arc_long = build_zoo(
        [
            Entry(
                name=b"long.bin",
                data=long_block,
                method=2,
                org_size=100,
                file_crc=crc16(b"A" * 100),
            )
        ]
    )
    with (
        archivey.open_archive(io.BytesIO(arc_long)) as r,
        pytest.raises(CorruptionError, match="goes on after"),
    ):
        r.read("long.bin")

    # 6. Invalid Huffman table (incomplete code lengths: n=2, len=[2, 2] -> sum 0.5 != 1.0)
    bad_huf = _pack_msb(
        [
            (1, 16),  # blocksize = 1
            (2, 5),  # T table: n=2
            (2, 3),
            (2, 3),  # lengths [2, 2] -> incomplete!
        ]
    )
    arc_huf = build_zoo(
        [Entry(name=b"h.txt", data=bad_huf, method=2, org_size=1, file_crc=0)]
    )
    with (
        archivey.open_archive(io.BytesIO(arc_huf)) as r,
        pytest.raises(CorruptionError),
    ):
        r.read("h.txt")


def _packed(sample: str, name: str) -> bytes:
    """The stored bytes of a member of a sample."""
    archive = (SAMPLES / sample).read_bytes()
    at = struct.unpack_from("<I", archive, 24)[0]
    # A name that DOS allows is 38 bytes into its entry, and a longer one 58.
    while not any(archive.startswith(name.encode() + b"\0", at + n) for n in (38, 58)):
        at = struct.unpack_from("<I", archive, at + 6)[0]
        assert at, name
    offset = struct.unpack_from("<I", archive, at + 10)[0]
    stored = struct.unpack_from("<I", archive, at + 24)[0]
    return archive[offset : offset + stored]


@pytest.mark.parametrize("method", [1, 2], ids=["lzw", "lzh"])
@pytest.mark.parametrize(
    ("extra", "clean"),
    [
        (b"", True),
        (b"\0", True),
        (bytes(200_000), True),
        (b"\x01", False),
        (b"\x80", False),
        (b"\0\0\x01\0\0", False),
        (bytes(200_000) + b"\x01", False),
    ],
    ids=["none", "zero", "zeros", "low_bit", "high_bit", "inside_zeros", "far"],
)
def test_bytes_after_the_end_of_packed_data(
    method: int, extra: bytes, clean: bool
) -> None:
    """Only zero bytes may follow the end of LZW and LZH data inside a member's stored
    size (DR-3), though the content and its CRC-16 are right."""
    name = {1: "lzw_13bit.dat", 2: "lzh_multi.dat"}[method]
    content = _expected_multiblock()[method - 1]
    entry = Entry(
        name=b"a",
        data=_packed("multiblock.zoo", name) + extra,
        method=method,
        org_size=len(content),
        file_crc=crc16(content),
    )
    archive = build_zoo([entry])
    with archivey.open_archive(io.BytesIO(archive)) as reader:
        assert reader.verify_all().ok is clean
        if clean:
            assert reader.read("a") == content
            return
        with pytest.raises(CorruptionError, match="goes on after"):
            reader.read("a")
        # The error comes once the content is out, and again on a second read.
        with reader.open("a") as stream:
            assert stream.read(len(content) - 1) == content[:-1]
            for _ in range(2):
                with pytest.raises(CorruptionError, match="goes on after"):
                    stream.read()


@pytest.mark.parametrize("method", [1, 2], ids=["lzw", "lzh"])
def test_every_changed_bit_after_the_last_code_is_refused(method: int) -> None:
    """The end of the data is found to the bit, not to the byte."""
    # LZW: "A", then the end code. LZH: one block of one command, "A" with no bits.
    # Each leaves the bits from ``used`` on unset.
    if method == 1:
        used, order = 18, "little"
        packed = (ord("A") | 257 << 9).to_bytes(4, "little")
    else:
        used, order = 52, "big"
        packed = ((1 << 36 | ord("A") << 8) << 20).to_bytes(9, "big")
    for bit in range(used, 8 * len(packed)):
        damaged = bytearray(packed)
        damaged[bit // 8] ^= 1 << (bit % 8) if order == "little" else 0x80 >> bit % 8
        for data, clean in ((packed, True), (bytes(damaged), False)):
            entry = Entry(
                name=b"a", data=data, method=method, org_size=1, file_crc=crc16(b"A")
            )
            with archivey.open_archive(io.BytesIO(build_zoo([entry]))) as reader:
                assert reader.verify_all().ok is clean, bit


@pytest.mark.parametrize("method", [1, 2], ids=["lzw", "lzh"])
@pytest.mark.parametrize("cut", [1, 2, 10, 39, 200])
def test_data_that_decodes_past_the_member_size_is_refused(
    method: int, cut: int
) -> None:
    """Also when only the last command, a match, runs past the size."""
    name = {1: "lzw.txt", 2: "lzh_multi.dat"}[method]
    sample = {1: "methods.zoo", 2: "multiblock.zoo"}[method]
    content = {1: METHODS_FILES["lzw.txt"], 2: _expected_multiblock()[1]}[method]
    short = content[:-cut]
    entry = Entry(
        name=b"a",
        data=_packed(sample, name),
        method=method,
        org_size=len(short),
        file_crc=crc16(short),
    )
    with (
        archivey.open_archive(io.BytesIO(build_zoo([entry]))) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.read("a")


@pytest.mark.parametrize("extra", [b"", b"\x01"])
def test_an_empty_lzh_member_is_checked_too(extra: bytes) -> None:
    entry = Entry(name=b"e", data=b"\0\0" + extra, method=2, org_size=0, file_crc=0)
    with archivey.open_archive(io.BytesIO(build_zoo([entry]))) as reader:
        assert reader.verify_all().ok is (not extra)


def test_deleted_entry_after_active_one_does_not_replace_it(tmp_path: Path) -> None:
    data = build_zoo(
        [
            Entry(name=b"a.txt", data=b"active"),
            Entry(name=b"a.txt", data=b"deleted", deleted=1),
            Entry(name=b"gone.txt", data=b"gone", deleted=1),
        ]
    )
    cfg = archivey.ArchiveyConfig(format_options=[ZooOptions(include_deleted=True)])
    with archivey.open_archive(io.BytesIO(data), config=cfg) as reader:
        assert [reader.read(m) for m in reader.members()] == [
            b"active",
            b"deleted",
            b"gone",
        ]
        assert reader.info.extra[ZooExtra.DELETED_COUNT] == 2
        assert reader.read("a.txt") == b"active"
        reader.extract_all(tmp_path)
    assert (tmp_path / "a.txt").read_bytes() == b"active"
    assert not (tmp_path / "gone.txt").exists()


METHODS_FILES = {
    "stored.txt": b"Hello stored world!\n",
    "lzw.txt": b"The quick brown fox jumps over the lazy dog.\n" * 40,
    "lzh.txt": (b"Zoo LZH method 2 sample line 0123456789.\n" * 50) + bytes(range(64)),
    "empty.txt": b"",
    "sub/nested/very_long_filename_beyond_dos_8_3_limit.txt": (
        b"Nested long filename payload.\n" * 20
    ),
}

SYNTHETIC_FILES = {
    "a.txt": b"hello",
    "docs/b.bin": bytes(range(256)) * 2,
}


@pytest.mark.parametrize("check", SAMPLE_CHECKS.values(), ids=list(SAMPLE_CHECKS))
def test_real_zoo_sample(check: Callable[[FormatSample], None]) -> None:
    data = (SAMPLES / "methods.zoo").read_bytes()
    check(FormatSample(data, "zoo", METHODS_FILES))


@pytest.mark.parametrize("check", SAMPLE_CHECKS.values(), ids=list(SAMPLE_CHECKS))
def test_synthetic_zoo_sample(check: Callable[[FormatSample], None]) -> None:
    data = build_zoo(
        [
            Entry(name=b"a.txt", data=SYNTHETIC_FILES["a.txt"]),
            Entry(name=b"b.bin", dirname=b"docs", data=SYNTHETIC_FILES["docs/b.bin"]),
        ]
    )
    check(FormatSample(data, "zoo", SYNTHETIC_FILES))


def test_other_files_are_not_zoo() -> None:
    check_not_detected("zoo")


def test_extraction_stays_inside() -> None:
    check_extraction_stays_inside(build_single_file_zoo, "zoo")
