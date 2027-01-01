"""LHA archives: header levels 0 to 3, stored members and the LZH methods."""

from __future__ import annotations

import hashlib
import io
import random
import re
import shutil
import struct
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from archivey_legacy_formats import LHA, lha
from archivey_legacy_formats.lharc_decoder import DECODERS
from archivey_legacy_formats.lzh_decoder import LzhDecoder

import archivey
from archivey import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    DiagnosticCode,
    MemberType,
    TruncatedError,
    UnsupportedFeatureError,
    detect_format,
    open_archive,
)
from archivey.config import ArchiveyConfig, FormatPolicy
from archivey.cost import ListingCost
from archivey.exceptions import StreamChecksumError
from archivey.formats import ReaderContext
from archivey.internal import hint_checks
from archivey.internal.bomb_tracker import RAISE_RATIO_HINT
from archivey.internal.sfx import PeekSource
from archivey.types import (
    CompressionAlgorithm,
    CreateSystem,
    OptionalLibrary,
    Verification,
)
from tests.lha_util import (
    BitWriter,
    Member,
    archive,
    compress,
    crc16,
    member_bytes,
    write_block,
)
from tests.pe_build import pe_file
from tests.streams_util import ShortReadBytesIO

LHASA = Path(__file__).parents[3] / "tests" / "fixtures" / "external" / "lha_lhasa"
_RNG = random.Random(11)
TEXT = b"".join(
    b"line %d: %s\n" % (i, bytes(_RNG.choice(b"abcdefgh ") for _ in range(i % 40)))
    for i in range(3000)
)
BLOB = _RNG.randbytes(40001)
RUNS = b"a" * 70000 + b"ab" * 5000
FILES = {"text.txt": TEXT, "blob.bin": BLOB, "runs": RUNS, "empty": b""}
METHODS = ["-lh0-", "-lh4-", "-lh5-", "-lh6-", "-lh7-"]


def _members(method: str, level: int) -> list[Member]:
    return [
        Member(name.encode(), data, method=method, level=level, unix_area=level == 0)
        for name, data in FILES.items()
    ]


def _open(raw: bytes, **kwargs: object) -> archivey.ArchiveReader:
    return open_archive(io.BytesIO(raw), format=LHA, **kwargs)  # type: ignore[arg-type]


def _one(member: Member, **kwargs: object) -> bytes:
    with _open(archive([member]), **kwargs) as reader:
        return reader.read(member.name.decode())


# ── Reading what the test writer writes ─────────────────────────────────────────────


@pytest.mark.parametrize("level", [0, 1, 2, 3])
@pytest.mark.parametrize("method", METHODS)
def test_every_method_and_level_reads(method: str, level: int) -> None:
    raw = archive(_members(method, level))
    with open_archive(io.BytesIO(raw)) as reader:
        assert reader.format == LHA
        assert reader.info.is_solid is False
        read = {}
        for member, stream in reader.stream_members():
            assert stream is not None
            # The header's CRC-16 is checked by the read, so the listing says so.
            assert member.verifiable is Verification.CHECKSUM
            read[member.name] = stream.read()
            assert member.verified is Verification.CHECKSUM
            assert member.extra["lha.method"] == method
            assert member.extra["lha.header_level"] == level
            algo = member.compression[0].algo
            expected = (
                CompressionAlgorithm.STORED
                if method == "-lh0-"
                else CompressionAlgorithm("lzh")
            )
            assert algo == expected
        assert read == FILES
        assert not reader.diagnostics.retained


@pytest.mark.skipif(shutil.which("lhasa") is None, reason="needs lhasa")
@pytest.mark.parametrize("level", [0, 1, 2, 3])
@pytest.mark.parametrize("method", METHODS[1:])
def test_lhasa_reads_what_the_test_writer_writes(
    method: str, level: int, tmp_path: Path
) -> None:
    # The encoder is ours too: lhasa keeps the decoder honest.
    path = tmp_path / "t.lzh"
    path.write_bytes(archive(_members(method, level)))
    out = tmp_path / "out"
    out.mkdir()
    subprocess.run(["lhasa", f"xfq2w={out}", str(path)], check=True)
    assert {p.name: p.read_bytes() for p in out.iterdir()} == FILES


def test_members_open_in_any_order_and_seek() -> None:
    raw = archive(_members("-lh5-", 2))
    with _open(raw, seekable_members=True) as reader:
        assert reader.read("runs") == RUNS
        assert reader.read("text.txt") == TEXT
        with reader.open("blob.bin") as stream:
            stream.seek(30000)
            assert stream.read(10) == BLOB[30000:30010]
            stream.seek(5)
            assert stream.read(10) == BLOB[5:15]


def test_a_large_member_reads_in_pieces() -> None:
    data = TEXT * 30  # several output pieces and blocks of 65 535 commands
    raw = archive([Member(b"big", data, method="-lh7-")])
    with _open(raw) as reader, reader.open("big") as stream:
        parts = []
        while chunk := stream.read(100_000):
            parts.append(chunk)
    assert b"".join(parts) == data


def test_a_call_cut_short_by_another_exception_leaves_the_decoder_refusing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exception other than a decode error (a KeyboardInterrupt, a signal
    handler's) can stop a call with the decoder's state half written back; every
    later call refuses instead of decoding from it."""
    stored = compress(TEXT[:20000], "-lh5-")
    decoder = LzhDecoder("-lh5-", 20000)
    real = LzhDecoder._decode

    def interrupted(self: LzhDecoder, want: int) -> None:
        monkeypatch.setattr(LzhDecoder, "_decode", real)
        raise KeyboardInterrupt

    monkeypatch.setattr(LzhDecoder, "_decode", interrupted)
    with pytest.raises(KeyboardInterrupt):
        decoder.decompress(stored)
    for call in (lambda: decoder.decompress(b""), lambda: decoder.flush()):
        with pytest.raises(ArchiveyUsageError, match="interrupted"):
            call()


@pytest.mark.parametrize("block_size", [1, 7, 1000])
def test_many_small_blocks(block_size: int) -> None:
    stored = compress(TEXT[:20000], "-lh5-", block_size=block_size)
    assert _one(Member(b"t", TEXT[:20000], stored=stored)) == TEXT[:20000]


def test_one_symbol_tables_use_no_bits() -> None:
    # One literal and no matches: the command and offset tables are one symbol each.
    stored = compress(b"z" * 500, "-lh5-", matches=False)
    assert _one(Member(b"z", b"z" * 500, stored=stored)) == b"z" * 500


def test_a_match_before_the_first_byte_copies_spaces() -> None:
    # As lhasa: the window starts filled with spaces.
    bits = BitWriter()
    write_block(bits, [(5, 10), (ord("x"), 0)], 4)
    assert _one(Member(b"s", b"     x", stored=bits.getvalue())) == b"     x"


def test_a_level_2_header_whose_size_ends_in_a_zero_byte() -> None:
    # LHA pads such a header by a byte so that it does not start with an end byte.
    for pad in range(300):
        member = Member(b"n" * pad, b"data", method="-lh0-")
        raw = member_bytes(member)
        if len(raw) - 4 == 257:
            break
    else:
        pytest.fail("no name length gives a 256-byte header")
    with _open(archive([member])) as reader:
        assert reader.read(member.name.decode()) == b"data"


# ── Fixtures from lhasa's test suite ────────────────────────────────────────────────


_LHASA_EXPECTED: dict[str, dict[str, str]] = {
    "larc333_lz4.lzs": {"GPL-2.GZ": "5c423e9bdf915d23"},
    "lh2_222_eas.lzh": {
        "EAS/hello.txt": "9852fc81e3476696",
        "hello.txt": "0d74c782a0fd7503",
        "Apply-Ea.Cmd": "a4c66230678086f4",
    },
    "generated_lzs.lzs": {"GPL-2": "8177f97513213526"},
    "larc333_initial.lzs": {"initial.bin": "9ca4f11d7f7f42b5"},
    "larc333_lz5.lzs": {"GPL-2": "8177f97513213526"},
    "lha_amiga_122_lh1.lzh": {"gpl-2": "8177f97513213526"},
    "lharc113_lh1.lzh": {"GPL-2": "8177f97513213526"},
    "lha_amiga_122_lh4.lzh": {"gpl-2": "8177f97513213526"},
    "lha_amiga_122_subdir.lzh": {"subdir/subdir2/hello.txt": "a948904f2f0f479b"},
    "lha_os2_208_h3_lh5.lzh": {"GPL-2": "8177f97513213526"},
    "lha_os2_208_h3_subdir.lzh": {
        "subdir/": "directory",
        "subdir/subdir2/": "directory",
        "subdir/subdir2/HELLO.TXT": "13dd7774cadfb09f",
    },
    "lha_osk_201_h2_lh0.lzh": {"gpl-2.gz": "5c423e9bdf915d23"},
    "lha_unix114i_h0_lh5.lzh": {"gpl-2": "8177f97513213526"},
    "lha_unix114i_h1_lh6.lzh": {"gpl-2": "8177f97513213526"},
    "lha_unix114i_h1_symlink.lzh": {"symlink": "-> target"},
    "lha_unix114i_h2_lh7.lzh": {"gpl-2": "8177f97513213526"},
    "lha_unix114i_h2_subdir.lzh": {
        "subdir/": "directory",
        "subdir/subdir2/": "directory",
        "subdir/subdir2/hello.txt": "a948904f2f0f479b",
    },
    "lha_unix114i_h2_symlink2.lzh": {"symlink": "-> path/to/target"},
    # MacLHA 2.24: the MacBinary wrapper stripped, except at level 0, which has no
    # OS id (lhasa keeps it there too).
    "maclha_224_l0_lh5.lzh": {"gpl-2": "08b05120143644fa"},
    "maclha_224_l1_lh0.lzh": {"gpl-2.gz": "5c423e9bdf915d23"},
    "maclha_224_l1_lh1.lzh": {"gpl-2": "8177f97513213526"},
    "maclha_224_l1_nm_lh5.lzh": {"gpl-2": "8177f97513213526"},
    "maclha_224_l1_subdir.lzh": {"subdir/subdir2/hello.txt": "b94d27b9934d3e08"},
    "maclha_224_l2_full_subdir.lzh": {
        "/Untitled/subdir/subdir2/hello.txt": "b94d27b9934d3e08"
    },
    "maclha_224_l2_lh5.lzh": {"gpl-2": "8177f97513213526"},
    "lhark04d_lh7.lzh": {"GPL-2": "8177f97513213526"},
    "morphos_lha_2717_h2_metadata.lzh": {"metadata.txt": "23b17d47b897a5d8"},
    "pmarc2_pm0.pma": {"GPL-2.GZ": "0cb1a4b3dbb909a8"},
    "unlha32_h2_lhx.lzh": {"GPL-2": "8177f97513213526"},
}
"""Each fixture's members: a file's SHA-256 prefix (what lhasa extracts), a symlink's
target, or the member type."""

# Hand-made by lhasa's author, without the end byte.
_NO_END_BYTE = frozenset({"generated_lzs.lzs", "larc333_initial.lzs"})


@pytest.mark.parametrize("fixture", sorted(_LHASA_EXPECTED))
def test_lhasa_fixtures(fixture: str) -> None:
    got: dict[str, str] = {}
    with open_archive(LHASA / fixture) as reader:
        assert reader.format == LHA
        for member in reader.members():
            if member.type is MemberType.FILE:
                try:
                    data = reader.read(member)
                except UnsupportedFeatureError:
                    got[member.name] = "UnsupportedFeatureError"
                else:
                    got[member.name] = hashlib.sha256(data).hexdigest()[:16]
                    assert member.verified is Verification.CHECKSUM
            elif member.type is MemberType.SYMLINK:
                got[member.name] = f"-> {member.link_target}"
            else:
                got[member.name] = member.type.name.lower()
        codes = [d.code for d in reader.diagnostics.retained]
    assert codes == (
        [DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING] if fixture in _NO_END_BYTE else []
    )
    assert got == _LHASA_EXPECTED[fixture]


def test_unix_metadata() -> None:
    with open_archive(LHASA / "lha_unix114i_h2_subdir.lzh") as reader:
        directory, inner, file = reader.members()
    assert (directory.mode, inner.mode, file.mode) == (0o700, 0o555, 0o644)
    assert (file.uid, file.gid) == (1000, 1000)
    assert file.modified == datetime(2010, 1, 1, tzinfo=UTC)
    assert file.create_system is CreateSystem.UNIX
    assert file.extra["lha.os_id"] == "U"


def test_a_level_0_unix_area() -> None:
    with open_archive(LHASA / "lha_unix114i_h0_lh5.lzh") as reader:
        (member,) = reader.members()
    assert (member.mode, member.uid, member.gid) == (0o444, 1000, 1000)
    assert member.modified == datetime(2010, 1, 1, tzinfo=UTC)


def test_os9_permissions_become_a_unix_mode() -> None:
    # OS-9/68k LHA: owner read, write and execute, public execute (lhasa's --e--ewr).
    with open_archive(LHASA / "lha_osk_201_h2_lh0.lzh") as reader:
        (member,) = reader.members()
    assert member.mode == 0o711
    assert member.extra["lha.os_id"] == "K"
    assert lha._os9_mode(0x80 | 0x01 | 0x08) == 0o40444


def test_lhark_reads_as_its_own_method() -> None:
    with open_archive(LHASA / "lhark04d_lh7.lzh") as reader:
        (member,) = reader.members()
    assert member.extra["lha.method"] == "-lk7-"


# ── MacBinary ─────────────────────────────────────────────────────────────────────

_MAC_EPOCH = 2082844800
_HELLO = b"Hello, Mac!\n" * 30


def _macbinary(
    name: bytes = b"hello.txt",
    data: bytes = _HELLO,
    resource: bytes = b"",
    modified: int = 1_600_000_000,
) -> bytes:
    """A MacBinary file as MacLHA stores it: the header, then the forks, the whole
    padded to 128 bytes."""
    head = bytearray(128)
    head[1] = len(name)
    head[2 : 2 + len(name)] = name
    head[0x41:0x49] = b"TEXTttxt"
    struct.pack_into(
        ">IIII",
        head,
        0x53,
        len(data),
        len(resource),
        modified + _MAC_EPOCH,
        modified + _MAC_EPOCH,
    )
    body = bytes(head) + data + resource
    return body + bytes(-len(body) % 128)


def _mac_member(wrapped: bytes, **fields: object) -> Member:
    fields.setdefault("os_id", b"m")
    return Member(b"hello.txt", wrapped, **fields)  # type: ignore[arg-type]


def test_a_maclha_member_reads_as_its_data_fork() -> None:
    with open_archive(LHASA / "maclha_224_l1_subdir.lzh") as reader:
        (member,) = reader.members()
        assert member.size == 11
        assert member.compressed_size == 256
        assert reader.read(member) == b"hello world"
        assert member.verified is Verification.CHECKSUM
    assert member.create_system is CreateSystem.MACINTOSH
    assert (member.extra["lha.mac_type"], member.extra["lha.mac_creator"]) == (
        b"TEXT",
        b"ttxt",
    )


def test_a_level_0_maclha_member_keeps_its_wrapper() -> None:
    # Level 0 has no OS id, so nothing marks the member as MacLHA's; lhasa keeps
    # the wrapper too.
    with open_archive(LHASA / "maclha_224_l0_lh5.lzh") as reader:
        (member,) = reader.members()
        assert member.size == 18304
        assert reader.read(member)[2:7] == b"gpl-2"
    assert "lha.mac_type" not in member.extra


@pytest.mark.parametrize("method", ["-lh0-", "-lh5-"])
@pytest.mark.parametrize("level", [1, 2])
def test_the_macbinary_wrapper_is_stripped(method: str, level: int) -> None:
    raw = archive([_mac_member(_macbinary(), method=method, level=level)])
    with open_archive(io.BytesIO(raw)) as reader:
        (member,) = reader.members()
        assert member.size == len(_HELLO)
        assert member.verifiable is Verification.CHECKSUM
        assert reader.read(member) == _HELLO
        assert member.verified is Verification.CHECKSUM
        # Small reads cross the end of the fork the same way.
        with reader.open(member) as stream:
            assert b"".join(iter(lambda: stream.read(7), b"")) == _HELLO


def test_a_macbinary_member_that_fails_its_crc_returns_no_bytes() -> None:
    data = bytes(range(256)) * 400
    wrapped = _macbinary(data=data)
    raw = archive([_mac_member(wrapped, method="-lh5-", crc=crc16(wrapped) ^ 1)])
    with open_archive(io.BytesIO(raw)) as reader:
        (member,) = reader.members()
        with reader.open(member) as stream:
            for _ in range(2):
                with pytest.raises(CorruptionError, match="crc16"):
                    stream.read(len(data))
            assert stream.tell() == 0

    # A caller that asks for the failed bytes gets all of them, then the error.
    config = ArchiveyConfig(recover_partial_data="all")
    for size in (40_000, len(data), -1):
        with (
            open_archive(io.BytesIO(raw), config=config) as reader,
            reader.open("hello.txt") as stream,
        ):
            got = b""
            with pytest.raises(CorruptionError, match="crc16"):
                while chunk := stream.read(size):
                    got += chunk
            assert got == data


@pytest.mark.parametrize("level", ["before_damage", "all"])
@pytest.mark.parametrize("method", ["-lh0-", "-lh5-"])
def test_damage_after_a_macbinary_fork_leaves_its_bytes_to_the_level(
    method: str, level: str
) -> None:
    """The fork is whole, but the member ends inside the other one, so the CRC-16 over
    both cannot run. That is a failed check: the read that takes the fork's last byte
    returns nothing, or, at ``all``, every byte."""
    data = bytes(range(256)) * 240
    wrapped = _macbinary(data=data, resource=random.Random(1).randbytes(40_000))
    cut = compress(wrapped[:70_000], method) if method == "-lh5-" else wrapped[:70_000]
    raw = archive([_mac_member(wrapped, method=method, stored=cut)])
    config = ArchiveyConfig(recover_partial_data=level)  # type: ignore[arg-type]
    for size in (1000, len(data), 1 << 20):
        with (
            open_archive(io.BytesIO(raw), config=config) as reader,
            reader.open("hello.txt") as stream,
        ):
            got = b""
            with pytest.raises(CorruptionError):
                while chunk := stream.read(size):
                    got += chunk
            kept = len(data) if level == "all" else (len(data) - 1) // size * size
            assert got == data[:kept]
            with pytest.raises(CorruptionError):
                stream.read(size)
    with open_archive(io.BytesIO(raw)) as reader, pytest.raises(CorruptionError):
        reader.read("hello.txt")


@pytest.mark.parametrize(
    "error", [CorruptionError, StreamChecksumError, TruncatedError]
)
@pytest.mark.parametrize("level", ["before_damage", "all"])
def test_a_source_s_own_corruption_error_after_a_macbinary_fork_is_raised(
    level: str, error: type[CorruptionError]
) -> None:
    """The source fails once, with the type that damage has too. The error is not
    swallowed by a retry that works, and it is no damage: the next read goes on."""
    data = bytes(range(256)) * 240
    raw = archive(
        [_mac_member(_macbinary(data=data, resource=b"r" * 40_000), method="-lh0-")]
    )
    fork_end = raw.index(data) + len(data)

    class FailsOnce(io.BytesIO):
        armed = False

        def read(self, n: int | None = -1, /) -> bytes:
            if self.armed and self.tell() >= fork_end:
                self.armed = False
                raise error("the source's own")
            return super().read(n)

        def readinto(self, buffer: Any, /) -> int:
            got = self.read(len(buffer))
            buffer[: len(got)] = got
            return len(got)

    source = FailsOnce(raw)
    config = ArchiveyConfig(recover_partial_data=level)  # type: ignore[arg-type]
    with (
        open_archive(source, config=config) as reader,
        reader.open("hello.txt") as stream,
    ):
        assert stream.read(1) == data[:1]
        source.armed = True
        with pytest.raises(CorruptionError, match="the source's own"):
            stream.read(len(data))
        assert stream.read() == data[1:]


def test_a_source_error_after_a_macbinary_fork_costs_none_of_its_bytes() -> None:
    wrapped = _macbinary(resource=b"r" * 500)

    class FailsOnce(io.BytesIO):
        failed = False

        def read(self, n: int | None = -1, /) -> bytes:
            if self.tell() >= 128 + len(_HELLO) and not self.failed:
                self.failed = True
                raise OSError("stalled")
            return super().read(n)

    stream = _mac_stream(FailsOnce(wrapped), wrapped)
    with pytest.raises(OSError, match="stalled"):
        stream.read(len(_HELLO))
    assert stream.read(10) == _HELLO[:10]
    assert stream.read(len(_HELLO)) == _HELLO[10:]
    assert stream.read(1) == b""


def test_a_damaged_member_gives_the_same_bytes_for_every_read_size() -> None:
    rng = random.Random(3)
    data = b"".join(
        bytes([97 + rng.randrange(26)]) * rng.randrange(1, 4) for _ in range(150_000)
    )
    packed = bytearray(archive([Member(b"a.bin", data, method="-lh5-")]))
    at = len(packed) // 2  # damage that the decoder meets, not only the CRC
    packed[at : at + 200] = b"\xff" * 200

    def before_damage(size: int) -> bytes:
        got = b""
        with (
            open_archive(io.BytesIO(packed)) as reader,
            reader.open("a.bin") as stream,
            pytest.raises(CorruptionError, match="code length tree"),
        ):
            while chunk := stream.read(size):
                got += chunk
        return got

    small = before_damage(1000)
    assert small
    assert before_damage(65_536) == before_damage(1 << 20) == small


def test_an_empty_data_fork_reads_the_resource_fork() -> None:
    raw = archive([_mac_member(_macbinary(data=b"", resource=b"rsrc" * 50))])
    with open_archive(io.BytesIO(raw)) as reader:
        (member,) = reader.members()
        assert reader.read(member) == b"rsrc" * 50


def test_a_macbinary_time_a_time_zone_away_still_matches() -> None:
    raw = archive([_mac_member(_macbinary(modified=1_600_000_000 + 14 * 3600))])
    with open_archive(io.BytesIO(raw)) as reader:
        (member,) = reader.members()
        assert reader.read(member) == _HELLO


@pytest.mark.parametrize(
    "wrapped",
    [
        pytest.param(_macbinary(name=b"other.txt"), id="another-name"),
        pytest.param(_macbinary(modified=1_600_000_000 + 15 * 3600), id="time"),
        pytest.param(b"\1" + _macbinary()[1:], id="version"),
        pytest.param(_macbinary() + bytes(128), id="size"),
        pytest.param(_macbinary()[:127], id="short"),
    ],
)
def test_a_wrapper_that_does_not_match_is_kept(wrapped: bytes) -> None:
    # An archived MacBinary file, or bytes that only look like one, read whole.
    raw = archive([_mac_member(wrapped)])
    with open_archive(io.BytesIO(raw)) as reader:
        (member,) = reader.members()
        assert member.size == len(wrapped)
        assert reader.read(member) == wrapped
    assert "lha.mac_type" not in member.extra


def test_a_wrapper_from_another_os_is_kept() -> None:
    raw = archive([_mac_member(_macbinary(), os_id=b"U")])
    with open_archive(io.BytesIO(raw)) as reader:
        (member,) = reader.members()
        assert reader.read(member) == _macbinary()


@pytest.mark.parametrize("method", ["-lh0-", "-lh5-"])
def test_the_crc_covers_the_whole_wrapper(method: str) -> None:
    wrapped = _macbinary()
    # A damaged byte in the padding after the fork, which the read drops.
    damaged = wrapped[:-1] + b"\1"
    raw = archive([_mac_member(damaged, method=method, crc=crc16(wrapped))])
    with open_archive(io.BytesIO(raw)) as reader:
        (member,) = reader.members()
        assert member.size == len(_HELLO)
        with pytest.raises(CorruptionError, match="crc16"):
            reader.read(member)


@pytest.mark.parametrize("method", ["-lh0-", "-lh5-"])
@pytest.mark.parametrize("read_size", [-1, 0, 7])
def test_the_crc_covers_a_wrapper_with_two_empty_forks(
    method: str, read_size: int
) -> None:
    # The member reads as no bytes, and the 128-byte header is still checked.
    wrapped = _macbinary(data=b"")
    for crc, error in ((crc16(wrapped), None), (crc16(wrapped) ^ 1, CorruptionError)):
        raw = archive([_mac_member(wrapped, method=method, crc=crc)])
        with open_archive(io.BytesIO(raw)) as reader:
            (member,) = reader.members()
            assert member.size == 0
            assert "lha.mac_type" in member.extra
            if error is None:
                assert reader.read(member) == b""
                assert member.verified is Verification.CHECKSUM
            else:
                with (
                    pytest.raises(error, match="crc16"),
                    reader.open(member) as stream,
                ):
                    stream.read(read_size)
                    stream.read()


def _one_literal_block(method: str) -> bytes:
    """One block of 65 535 commands that each write ``A``, with every table a single
    symbol coded with no bits: a few bytes that decode to 64 KiB, then end."""
    bits = BitWriter()
    bits.write(0xFFFF, 16)
    bits.write(0, 5)
    bits.write(0, 5)
    bits.write(0, 9)
    bits.write(ord("A"), 9)
    offset_bits = 4 if method == "-lh5-" else 5
    bits.write(0, offset_bits)
    bits.write(0, offset_bits)
    return bits.getvalue() + bytes(8)


@pytest.mark.parametrize("method", ["-lh5-", "-lhx-"])
def test_the_macbinary_probe_decodes_only_the_header(
    method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The listing reads each MacLHA member's first 128 bytes to look for a wrapper.
    # Each member here decodes to 64 KiB, so the probe must stop near 128 bytes and
    # not decode a whole output chunk per member.
    decoded: list[int] = []
    real = LzhDecoder._decode

    def counting(self: LzhDecoder, want: int) -> None:
        before = len(self._out) - self._start
        try:
            real(self, want)
        finally:
            decoded.append(len(self._out) - self._start - before)

    monkeypatch.setattr(LzhDecoder, "_decode", counting)
    stream = _one_literal_block(method)
    members = [
        Member(b"f%d" % i, method=method, os_id=b"m", stored=stream, size=1 << 30)
        for i in range(3)
    ]
    # The Python decoder: archivey-speedups' kernel follows the same rules (its
    # parity tests compare each call).
    off = ArchiveyConfig(
        formats=FormatPolicy(exclude_libraries={OptionalLibrary.ARCHIVEY_SPEEDUPS})
    )
    with open_archive(io.BytesIO(archive(members)), config=off) as reader:
        assert len(reader.members()) == 3
    # A member's input is a few bytes, less than a block header waits for, so each
    # decodes at flush(): one call that decodes nothing, then one that decodes.
    assert len(decoded) == 6
    # In -lh5- and -lhx- a command writes at most 256 bytes, so the probe can pass 128
    # by that much (-lk7-'s commands write up to 514).
    assert max(decoded) <= 128 + 256
    assert decoded.count(0) == 3


def _unused(*args: Any) -> Any:
    raise AssertionError("not used by a member stream")


def _cut_stream(cut: int) -> io.RawIOBase:
    wrapped = _macbinary()
    return _mac_stream(io.BytesIO(wrapped[:cut]), wrapped)


def _mac_stream(inner: io.BytesIO, wrapped: bytes) -> io.RawIOBase:
    locator = lha._Location(
        0, len(wrapped), "-lh0-", crc16(wrapped), len(wrapped), len(_HELLO)
    )
    context = ReaderContext(
        encoding=None,
        archive_name="t",
        config=ArchiveyConfig(),
        decompress=_unused,
        report=_unused,
        link_target_unavailable=_unused,
        hold=_unused,
        charge_metadata=_unused,
    )
    return lha._MacBinaryStream(inner, locator, context)


def test_a_macbinary_fork_does_not_report_its_wrapper_offset() -> None:
    # Its bytes are not at the offsets of the wrapped stream under it.
    stream = _cut_stream(1 << 20)
    assert stream.read(3) == _HELLO[:3]
    assert not stream.seekable()
    with pytest.raises(io.UnsupportedOperation):
        stream.tell()


@pytest.mark.parametrize(
    ("cut", "message"),
    [
        (100, "inside its MacBinary header"),
        (128 + len(_HELLO) + 4, "inside its MacBinary wrapper"),
    ],
)
def test_a_wrapper_cut_outside_the_fork_raises(cut: int, message: str) -> None:
    # The listing refuses a cut archive first, so the stream is cut by hand.
    stream = _cut_stream(cut)
    with pytest.raises(TruncatedError, match=message):
        while stream.read(len(_HELLO)):
            pass


def test_a_wrapper_cut_inside_the_fork_ends_short() -> None:
    # The member handle turns the short fork into TruncatedError.
    stream = _cut_stream(128 + len(_HELLO) - 1)
    assert stream.read(len(_HELLO)) == _HELLO[:-1]
    assert stream.read(len(_HELLO)) == b""


@pytest.mark.parametrize("os_id", [b"U", b"m"])
def test_the_dropped_fork_counts_against_the_ratio_limit(os_id: bytes) -> None:
    # A one-byte data fork and 20 MB of zeros in the resource fork: the dropped bytes
    # are decoded too, so the member is refused as the same bytes unwrapped are.
    zeros = bytes(20_000_000)
    wrapped = _macbinary(data=b"x", resource=zeros)
    raw = archive([_mac_member(wrapped, os_id=os_id, method="-lh5-")])
    with open_archive(io.BytesIO(raw)) as reader:
        (member,) = reader.members()
        with pytest.raises(archivey.ResourceLimitError, match="max_ratio"):
            reader.read(member)


@pytest.mark.parametrize("os_id", [b"U", b"m"])
def test_the_dropped_fork_honours_the_reader_ratio_limit(os_id: bytes) -> None:
    wrapped = _macbinary(data=b"x", resource=bytes(2_000_000))
    raw = archive([_mac_member(wrapped, os_id=os_id, method="-lh5-")])
    limits = archivey.config.DecoderLimits(max_ratio=10, ratio_activation_threshold=0)
    config = archivey.ArchiveyConfig(decoder_limits=limits)
    with open_archive(io.BytesIO(raw), config=config) as reader:
        (member,) = reader.members()
        with pytest.raises(archivey.ResourceLimitError, match="max_ratio") as caught:
            reader.read(member)
    assert RAISE_RATIO_HINT in str(caught.value)


@pytest.mark.parametrize("method", ["-lh0-", "-lh5-"])
def test_the_dropped_bytes_draw_the_decoded_byte_budget(method: str) -> None:
    """The wrapper's header, which the listing decodes too, and the other fork count
    toward the nest's cap as the returned fork does."""
    wrapped = _macbinary(data=b"0123456789", resource=b"A" * 10_000)
    raw = archive([_mac_member(wrapped, method=method)])

    def config(cap: int) -> ArchiveyConfig:
        return ArchiveyConfig(
            decoder_limits=archivey.config.DecoderLimits(max_nest_decoded_bytes=cap)
        )

    with open_archive(io.BytesIO(raw), config=config(len(wrapped) + 128)) as reader:
        assert reader.read("hello.txt") == b"0123456789"
    match = "max_nest_decoded_bytes"
    with (
        open_archive(io.BytesIO(raw), config=config(len(wrapped) + 127)) as reader,
        pytest.raises(archivey.ResourceLimitError, match=match),
    ):
        reader.read("hello.txt")
    with (
        pytest.raises(archivey.ResourceLimitError, match=match),
        open_archive(io.BytesIO(raw), config=config(127)) as reader,
    ):
        reader.members()


def test_an_amiga_directory_is_an_empty_nameless_member() -> None:
    members = [
        Member(b"", b"", method="-lh0-", level=2, os_id=b"A", directory=b"dir\xff"),
        Member(b"f", b"x", method="-lh0-", level=2, os_id=b"A", directory=b"dir\xff"),
    ]
    with _open(archive(members)) as reader:
        directory, file = reader.members()
    assert directory.type is MemberType.DIRECTORY
    assert directory.name == "dir/"
    assert file.name == "dir/f"
    assert file.create_system is CreateSystem.AMIGA


def test_extended_headers() -> None:
    member = Member(
        b"name.txt",
        b"hello",
        method="-lh0-",
        level=2,
        directory=b"a\xffb\xff",
        mode=0o100640,
        uid=7,
        gid=8,
        user=b"alice",
        group=b"staff",
        comment=b"a note",
        windows_times=(132_000_000_000_000_000, 0, 133_000_000_000_000_000),
        sizes64=True,
    )
    with _open(archive([member])) as reader:
        (got,) = reader.members()
        assert reader.read(got) == b"hello"
    assert got.name == "a/b/name.txt"
    assert (got.mode, got.uid, got.gid) == (0o640, 7, 8)
    assert (got.uname, got.gname) == ("alice", "staff")
    assert got.comment == "a note"
    assert got.created is not None and got.created.year == 2019
    assert got.accessed is not None and got.accessed.year == 2022
    assert got.modified == datetime.fromtimestamp(1_600_000_000, UTC)


def test_an_amiga_note_follows_the_name() -> None:
    member = Member(b"file\0a note", b"x", method="-lh0-", level=0)
    with _open(archive([member])) as reader:
        (got,) = reader.members()
    assert (got.name, got.comment) == ("file", "a note")


@pytest.mark.parametrize(
    ("name", "comment"),
    [(b"file\0", "a record"), (b"file\0a note", "a note"), (b"file", "a record")],
)
def test_a_nul_that_only_ends_the_name_keeps_the_comment_record(
    name: bytes, comment: str
) -> None:
    member = Member(name, b"x", method="-lh0-", level=1, comment=b"a record")
    with _open(archive([member])) as reader:
        (got,) = reader.members()
    assert (got.name, got.comment) == ("file", comment)


def test_a_symlink_without_a_target() -> None:
    member = Member(b"link", method="-lhd-", level=2, mode=0o120777)
    with _open(archive([member])) as reader:
        (got,) = reader.members()
        assert got.type is MemberType.SYMLINK
        assert got.link_target is None
        codes = [d.code for d in reader.diagnostics.retained]
    assert DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE in codes


def test_a_symlink_splits_at_its_bar() -> None:
    member = Member(b"dir/link|../target", method="-lhd-", level=2, mode=0o120777)
    with _open(archive([member])) as reader:
        (got,) = reader.members()
    assert got.type is MemberType.SYMLINK
    assert (got.name, got.link_target) == ("dir/link", "../target")
    assert got.raw_name == b"dir/link"


def test_a_symlink_bar_in_the_directory_record() -> None:
    # lhasa's parse_symlink splits the joined path: the bar can sit in the directory.
    member = Member(
        b"etc", method="-lhd-", level=2, mode=0o120777, directory=b"etc|..\xff..\xff"
    )
    with _open(archive([member])) as reader:
        (got,) = reader.members()
    assert (got.name, got.link_target) == ("etc", "../../etc")
    assert got.raw_name == b"etc"


def test_a_cp932_symlink_keeps_its_stored_name() -> None:
    # The second byte of ポ is 0x7C, so the bytes cannot be cut where the name was.
    stored = "ポ|t".encode("cp932")
    member = Member(stored, method="-lhd-", level=2, mode=0o120777)
    with _open(
        archive([member]), config=archivey.ArchiveyConfig(fallback_encoding="cp932")
    ) as reader:
        (got,) = reader.members()
    assert (got.name, got.link_target) == ("ポ", "t")
    assert got.raw_name == stored


def test_a_dos_name_uses_backslashes() -> None:
    member = Member(b"dir\\file", b"x", method="-lh0-", level=0)
    with _open(archive([member])) as reader:
        assert [m.name for m in reader.members()] == ["dir/file"]


def test_the_os_id_names_the_system_only_when_stored() -> None:
    members = [
        Member(b"dos", b"x", method="-lh0-", level=0),
        Member(b"odd", b"x", method="-lh0-", level=1, os_id=b"Z"),
    ]
    with _open(archive(members)) as reader:
        dos, odd = reader.members()
    assert dos.create_system is None
    assert "lha.os_id" not in dos.extra
    assert odd.create_system is CreateSystem.UNKNOWN
    assert odd.extra["lha.os_id"] == "Z"


def test_a_dos_time() -> None:
    member = Member(b"f", b"x", method="-lh0-", level=0)
    with _open(archive([member])) as reader:
        (got,) = reader.members()
    assert got.modified == datetime(2025, 1, 12, 12, 0)


def test_an_invalid_dos_time_is_reported() -> None:
    member = Member(
        b"f", b"x", method="-lh0-", level=0, dos_time=0x5BE10000
    )  # month 15
    with _open(archive([member])) as reader:
        (got,) = reader.members()
        assert got.modified is None
        codes = [d.code for d in got.diagnostics]
    assert codes == [DiagnosticCode.MEMBER_TIMESTAMP_INVALID]


def test_a_name_decodes_with_encoding() -> None:
    member = Member("表.txt".encode("cp932"), b"x", method="-lh0-", level=1)
    with _open(
        archive([member]), config=archivey.ArchiveyConfig(fallback_encoding="cp932")
    ) as reader:
        assert [m.name for m in reader.members()] == ["表.txt"]


def test_detection() -> None:
    raw = archive(_members("-lh5-", 1))
    assert detect_format(io.BytesIO(raw)).format == LHA


def test_listing_is_a_header_walk() -> None:
    with _open(archive(_members("-lh0-", 1))) as reader:
        assert reader.cost.listing_cost is ListingCost.REQUIRES_SCANNING
        assert reader.members_report_if_available() is None
        reader.members()
        assert reader.members_report_if_available() is not None


def test_format_is_listed() -> None:
    assert LHA in archivey.core.list_supported_formats()


def test_a_pipe_is_refused() -> None:
    class Pipe(io.RawIOBase):
        def __init__(self, data: bytes) -> None:
            self._data = io.BytesIO(data)

        def readable(self) -> bool:
            return True

        def readinto(self, b: bytearray) -> int:  # type: ignore[override]
            chunk = self._data.read(len(b))
            b[: len(chunk)] = chunk
            return len(chunk)

    with pytest.raises(archivey.exceptions.StreamNotSeekableError):
        open_archive(Pipe(archive(_members("-lh5-", 2))), format=LHA)


# ── Self-extracting archives ───────────────────────────────────────────────────────

# Stubs with no executable cue, as DOS .COM, Atari TOS and Amiga hunk files start:
# detection finds the archive by the scan it runs when every other step declined.
_STUBS = {
    "pe": pe_file(0x1000),
    "com": b"\xe9\x10\x02" + bytes(range(256)) * 4,
    "tos": b"\x60\x1a" + b"\x4e\x75" * 300,
    "amiga": b"\x00\x00\x03\xf3" + b"\x4e\x71" * 300,
}


def _sfx_archive() -> bytes:
    return archive(_members("-lh5-", 1))


@pytest.mark.parametrize("stub", sorted(_STUBS))
@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
def test_an_archive_behind_a_stub(stub: str, forced: bool) -> None:
    head = _STUBS[stub]
    data = head + _sfx_archive()
    if not forced:
        info = detect_format(io.BytesIO(data))
        assert info.format == LHA
        assert info.payload_offset == len(head)
    fmt = LHA if forced else None
    with open_archive(io.BytesIO(data), format=fmt) as reader:
        assert {m.name: reader.read(m) for m in reader.members()} == FILES
        assert not reader.diagnostics.retained


def test_method_text_in_the_stub_is_skipped() -> None:
    # A stub that names the methods, as a DOS self-extractor's code does, with no
    # header around them: the header sum turns each one down.
    head = b"MZ" + b"stub -lh5- -lh0- -lhd- stub" * 20
    data = head + _sfx_archive()
    assert detect_format(io.BytesIO(data)).payload_offset == len(head)
    with _open(data) as reader:
        assert len(reader.members()) == len(FILES)


@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
def test_an_archive_inside_the_stub_is_passed_over(forced: bool) -> None:
    # Amiga LhASFX carries its usage text as a small archive inside the stub. It ends
    # before the file does, so the scan looks on and takes the one that ends it.
    inner = archive([Member(b"usage.txt", b"usage", method="-lh0-", level=0)])
    head = b"\x00\x00\x03\xf3" + b"\x4e\x71" * 50 + inner + b"\x4e\x71" * 50
    data = head + _sfx_archive()
    if not forced:
        assert detect_format(io.BytesIO(data)).payload_offset == len(head)
    fmt = LHA if forced else None
    with open_archive(io.BytesIO(data), format=fmt) as reader:
        assert [m.name for m in reader.members()] == list(FILES)


def test_an_archive_inside_the_stub_is_read_when_it_is_the_only_one() -> None:
    inner = archive([Member(b"usage.txt", b"usage", method="-lh0-", level=0)])
    data = b"\x00\x00\x03\xf3" + inner + b"\x4e\x71" * 50
    with _open(data) as reader:
        assert [m.name for m in reader.members()] == ["usage.txt"]
        (diagnostic,) = reader.diagnostics.retained
    assert diagnostic.code is DiagnosticCode.ARCHIVE_TRAILING_DATA


@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
def test_a_header_whose_next_header_does_not_read_is_passed_over(forced: bool) -> None:
    # A level-0 header in stub code can pass its 8-bit sum by chance; the header after
    # it almost never reads. That grades the candidate damaged, so the scan looks on.
    lone = archive([Member(b"a", b"x", method="-lh0-", level=0)], end=b"")
    head = b"\x00\x00\x03\xf3" + lone + b"\x4e\x71" * 50
    data = head + _sfx_archive()
    if not forced:
        assert detect_format(io.BytesIO(data)).payload_offset == len(head)
    fmt = LHA if forced else None
    with open_archive(io.BytesIO(data), format=fmt) as reader:
        assert [m.name for m in reader.members()] == list(FILES)


def test_a_window_of_headers_costs_a_bounded_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every header in a chain is a candidate. Walking each to the chain's end costs
    # time quadratic in the window; the validator stops after a few members.
    chain = archive(
        [Member(b"%d" % i, b"", method="-lh0-", level=0) for i in range(5000)]
    )
    data = b"X" * 16 + chain + b"text " * 100
    calls = 0
    member_end = hint_checks._lha_member_end

    def counted(source: PeekSource, at: int) -> int | None:
        nonlocal calls
        calls += 1
        return member_end(source, at)

    monkeypatch.setattr(hint_checks, "_lha_member_end", counted)
    assert detect_format(io.BytesIO(data)).payload_offset == 16
    assert 0 < calls <= 2 * (hint_checks._LHA_WALK_MAX + 1)


def test_a_stub_with_no_archive_is_refused() -> None:
    with pytest.raises(CorruptionError, match="Not an LHA archive"):
        _open(b"MZ" + b"\x90" * 5000)


@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize("level", [2, 3])
def test_a_first_header_that_fails_its_crc_is_found_behind_a_program(
    level: int, forced: bool
) -> None:
    """The check of a scan hit does not compute the CRC-16 of these levels: the reader
    does, and says what is damaged."""
    members = _members("-lh0-", level)
    data = bytearray(archive(members))
    data[data.index(members[0].name)] ^= 0x20
    program = pe_file(0x1000, payload=bytes(data))
    info = detect_format(io.BytesIO(program))
    start = info.payload_offset
    assert (info.format, start) == (LHA, program.index(bytes(data)))
    with open_archive(io.BytesIO(program), format=LHA if forced else None) as reader:
        report = reader.members_report()
    assert f"header at offset {start} fails its CRC" in str(report.error)


@pytest.mark.parametrize("level", [2, 3])
def test_bytes_with_no_method_are_not_an_archive(level: int) -> None:
    """The header of these levels has no sum, so any bytes with that level read."""
    header = bytearray(b"\x1a\0ABCDE" + bytes(25))
    header[20] = level
    if level == 3:
        header[0], header[24] = 4, 32
    with pytest.raises(CorruptionError, match="Not an LHA archive"):
        _open(bytes(header) + b"\0" + b"junk" * 4)


# ── The end of the archive ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("end", [b"\0", b"\0\0\0", b"\0\x1a\x1a"])
def test_the_end_byte_and_padding(end: bytes) -> None:
    with _open(archive(_members("-lh0-", 1), end=end)) as reader:
        reader.members()
        assert not reader.diagnostics.retained


@pytest.mark.parametrize("raw", [b"\0", b"\0\0\x1a", b"\0" * 100])
def test_an_archive_of_only_the_end_byte_is_empty(raw: bytes) -> None:
    # lhasa and LHa for UNIX list nothing for it, and report no error.
    with _open(raw) as reader:
        assert reader.members() == []
        codes = [d.code for d in reader.diagnostics.retained]
    assert DiagnosticCode.EMPTY_ARCHIVE in codes
    assert DiagnosticCode.ARCHIVE_TRAILING_DATA not in codes


def test_an_empty_archive_reports_data_after_its_end_byte() -> None:
    with _open(b"\0\0junk") as reader:
        assert reader.members() == []
        codes = [d.code for d in reader.diagnostics.retained]
    assert DiagnosticCode.ARCHIVE_TRAILING_DATA in codes


def test_a_first_header_that_reads_as_the_end_byte_is_refused() -> None:
    # A level-2 header of 256 bytes that its writer did not pad: byte 0 is zero, but
    # bytes 2 to 6 are a method, so it is a header, not an empty archive.
    with pytest.raises(CorruptionError, match="zero low byte"):
        _open(b"\x00\x01-lh0-" + b"A" * 300)


def test_an_empty_file_is_truncated() -> None:
    with pytest.raises(TruncatedError):
        _open(b"")


def test_an_lzh_file_of_only_the_end_byte_opens_by_its_extension(
    tmp_path: Path,
) -> None:
    path = tmp_path / "empty.lzh"
    path.write_bytes(b"\0")
    with open_archive(path) as reader:
        assert reader.members() == []
        codes = [d.code for d in reader.diagnostics.retained]
    assert DiagnosticCode.EMPTY_ARCHIVE in codes


def test_a_missing_end_byte_is_reported() -> None:
    with _open(archive(_members("-lh0-", 1), end=b"")) as reader:
        assert len(reader.members()) == len(FILES)
        (diagnostic,) = reader.diagnostics.retained
    assert diagnostic.code is DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING
    assert diagnostic.context.expected_marker == "end_of_archive_byte"


def test_data_after_the_end_byte_is_reported() -> None:
    with _open(archive(_members("-lh0-", 1), end=b"\0\0junk")) as reader:
        reader.members()
        (diagnostic,) = reader.diagnostics.retained
    assert diagnostic.code is DiagnosticCode.ARCHIVE_TRAILING_DATA
    assert diagnostic.context.observed_bytes == 2


# ── Refusals ────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("method", "algo"),
    [("-lh2-", CompressionAlgorithm("lzh")), ("-pm1-", CompressionAlgorithm.UNKNOWN)],
)
def test_an_unknown_method_lists_but_does_not_read(
    method: str, algo: CompressionAlgorithm
) -> None:
    member = Member(b"f", b"x", method=method, stored=b"\0" * 4)
    with _open(archive([member])) as reader:
        (got,) = reader.members()
        assert got.compression[0].algo == algo
        with pytest.raises(UnsupportedFeatureError, match=method):
            reader.read(got)


def test_a_bad_data_crc_fails_the_read() -> None:
    member = Member(b"f", TEXT, method="-lh5-", crc=crc16(TEXT) ^ 1)
    with _open(archive([member])) as reader, pytest.raises(CorruptionError):
        reader.read("f")


@pytest.mark.parametrize("level", [0, 1])
def test_a_bad_header_sum_is_refused(level: int) -> None:
    raw = bytearray(archive([Member(b"f", b"x", method="-lh0-", level=level)]))
    raw[1] ^= 1
    # The size points at the end byte, which confirms it: the member is listed, and
    # the listing ends in the error (tests/test_lha_damaged_header_resume.py).
    with _open(bytes(raw)) as reader, pytest.raises(CorruptionError, match="checksum"):
        reader.members()


@pytest.mark.parametrize("level", [2, 3])
def test_a_bad_header_crc_is_refused(level: int) -> None:
    raw = bytearray(archive([Member(b"f", b"x", method="-lh0-", level=level)]))
    raw[raw.index(b"f")] = ord("g")
    with _open(bytes(raw)) as reader, pytest.raises(CorruptionError, match="CRC"):
        reader.members()


def test_a_bad_level_1_common_record_crc_is_refused() -> None:
    # Level 1's 8-bit sum covers the base header only; the common record's CRC-16
    # covers the extended headers too.
    member = Member(
        b"f", b"x", method="-lh0-", level=1, extra_records=[(0x00, b"\x01\x00")]
    )
    with (
        _open(archive([member])) as reader,
        pytest.raises(CorruptionError, match="CRC"),
    ):
        reader.members()


def _resum(raw: bytearray) -> bytearray:
    """Fix a level-0 or level-1 header's 8-bit sum after an edit."""
    raw[1] = sum(raw[2 : raw[0] + 2]) & 0xFF
    return raw


def _level_1(*records: tuple[int, bytes]) -> bytearray:
    member = Member(b"f", b"x", method="-lh0-", level=1, extra_records=list(records))
    return bytearray(archive([member]))


@pytest.mark.parametrize(("level", "length"), [(0, 21), (1, 24)])
def test_a_header_shorter_than_its_level_is_refused(level: int, length: int) -> None:
    raw = bytearray(archive([Member(b"f", b"x", method="-lh0-", level=level)]))
    raw[0] = length
    with pytest.raises(CorruptionError, match=f"is {length} bytes long"):
        _open(bytes(_resum(raw)))


def test_a_name_past_its_header_is_refused() -> None:
    raw = bytearray(archive([Member(b"f", b"x", method="-lh0-", level=0)]))
    raw[21] = 200
    with pytest.raises(CorruptionError, match="name .* runs past the header"):
        _open(bytes(_resum(raw)))


def test_a_level_1_extended_header_under_3_bytes_is_refused() -> None:
    raw = _level_1((0x3F, b"note"))
    struct.pack_into("<H", raw, raw[0], 2)  # the first extended header's size
    with pytest.raises(CorruptionError, match="extended header .* is 2 bytes long"):
        _open(bytes(_resum(raw)))


def test_level_1_extended_headers_longer_than_the_data_are_refused() -> None:
    raw = _level_1((0x3F, b"a longer note"))
    struct.pack_into("<I", raw, 7, 1)  # the stored size, which counts them
    with pytest.raises(CorruptionError, match="longer"):
        _open(bytes(_resum(raw)))


def test_a_level_1_sizes_record_counts_the_extended_headers() -> None:
    # The 64-bit sizes record replaces the base header's sizes, and in level 1 the
    # stored size counts the extended headers: LHa for UNIX reads the records, then
    # takes their length off (``get_header_level1`` in its header.c).
    raw = _level_1((0x42, bytes(16)))
    (stored,) = struct.unpack_from("<I", raw, 7)
    record = raw.index(b"\x42" + bytes(16), raw[0] + 2)
    struct.pack_into("<QQ", raw, record + 1, stored, 1)
    with _open(bytes(raw)) as reader:
        (member,) = reader.members()
        assert member.size == 1
        assert reader.read(member) == b"x"


def test_a_level_1_chain_over_the_cap_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lha, "_HEADER_MAX", 16)
    raw = _level_1((0x3F, b"note one"), (0x3F, b"note two"))
    with pytest.raises(CorruptionError, match="pass 16 bytes"):
        _open(bytes(raw))


def test_a_header_level_past_3_is_refused() -> None:
    raw = bytearray(archive([Member(b"f", b"x", method="-lh0-", level=2)]))
    raw[20] = 4
    with pytest.raises(CorruptionError, match="level 4"):
        _open(bytes(raw))


def test_a_huge_level_3_header_is_refused() -> None:
    raw = bytearray(archive([Member(b"f", b"x", method="-lh0-", level=3)]))
    struct.pack_into("<I", raw, 24, 1 << 30)
    with pytest.raises(CorruptionError, match="bytes long"):
        _open(bytes(raw))


def test_an_extended_header_past_the_header_is_refused() -> None:
    raw = bytearray(archive([Member(b"f", b"x", method="-lh0-", level=2)]))
    struct.pack_into("<H", raw, 24, 200)
    with pytest.raises(CorruptionError, match="past the header"):
        _open(bytes(raw))


def test_a_cut_archive_is_truncated() -> None:
    raw = archive(_members("-lh5-", 2))
    with pytest.raises(TruncatedError), _open(raw[: len(raw) // 2]) as reader:
        reader.members()


def _outcome(source: object) -> object:
    try:
        with open_archive(source, format=LHA) as reader:  # type: ignore[arg-type]
            return [m.name for m in reader.members()]
    except archivey.ArchiveyError as exc:
        return type(exc)


def test_a_cut_archive_reads_the_same_when_its_size_is_unknown() -> None:
    # A source archivey cannot size cheaply still finds the cut: a member whose data
    # runs past the end is truncated, not listed as whole.
    raw = archive(
        [
            Member(b"a.txt", b"first member " * 20, method="-lh5-", level=level)
            for level in (0, 1, 2)
        ]
    )
    for n in range(7, len(raw)):
        cut = raw[:n]
        unsized = ShortReadBytesIO(cut, max_chunk=64)
        assert _outcome(unsized) == _outcome(io.BytesIO(cut)), n


def test_the_fuzz_cut_with_an_unknown_size() -> None:
    # A level-2 header that declares 0x1a00 stored bytes, with none after it.
    raw = (
        b"\x1a\x00-lh5-\x00\x00\x1a\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        b"\x00\x02\x00\x00\x00\x00\x00"
    )
    assert _outcome(ShortReadBytesIO(raw)) is TruncatedError


def test_a_file_that_is_not_lha() -> None:
    # Zeros are an empty archive (the end byte, then padding); text is not LHA.
    with pytest.raises(ArchiveyError):
        _open(b"x" * 64)


@pytest.mark.parametrize("seed", range(40))
def test_damaged_lzh_raises_an_archivey_error(seed: int) -> None:
    rng = random.Random(seed)
    member = Member(b"f", TEXT[:30000], method="-lh6-")
    raw = bytearray(archive([member]))
    start = len(member_bytes(member)) - len(member.payload())
    for _ in range(1 + seed % 4):
        raw[rng.randrange(start, len(raw) - 1)] ^= 1 << rng.randrange(8)
    with _open(bytes(raw)) as reader:
        try:
            reader.read("f")
        except ArchiveyError:
            pass


# ── Decoder guards ──────────────────────────────────────────────────────────────────


def _decode(stored: bytes, size: int, method: str = "-lh5-") -> bytes:
    decoder = LzhDecoder(method, size)
    return decoder.decompress(stored) + decoder.flush()


def test_decoder_a_match_past_the_window_is_damage() -> None:
    # -lh5-'s 16 KiB ring; offset symbol 15 reaches up to 32 KiB back.
    bits = BitWriter()
    write_block(bits, [(3, 20000)], 4)
    with pytest.raises(CorruptionError, match="window"):
        _decode(bits.getvalue(), 3)


def test_decoder_a_cut_stream_is_truncated() -> None:
    stored = compress(TEXT[:5000], "-lh5-")
    with pytest.raises(TruncatedError):
        _decode(stored[: len(stored) // 2], 5000)


def test_decoder_a_code_length_over_16_bits_is_damage() -> None:
    bits = BitWriter()
    bits.write(1, 16)  # one command
    bits.write(3, 5)  # temp table: three lengths
    bits.write(7, 3)
    for _ in range(10):  # 7 and ten 1 bits: 17
        bits.write(1, 1)
    bits.write(0, 1)
    bits.write(0, 64)
    with pytest.raises(CorruptionError, match="over 16 bits"):
        _decode(bits.getvalue(), 1)


def test_decoder_a_table_that_overfills_its_code_space_is_damage() -> None:
    bits = BitWriter()
    bits.write(1, 16)
    bits.write(3, 5)  # temp table: lengths 1, 1, 1
    for _ in range(3):
        bits.write(1, 3)
        # the 2-bit skip follows the third length
    bits.write(0, 2)
    bits.write(0, 64)
    with pytest.raises(CorruptionError, match="overfills"):
        _decode(bits.getvalue(), 1)


def test_decoder_a_table_that_underfills_its_code_space_is_damage() -> None:
    bits = BitWriter()
    bits.write(1, 16)
    bits.write(3, 5)  # temp table: lengths 1, 2, 0 fill three quarters of the space
    for length in (1, 2, 0):
        bits.write(length, 3)
        # the 2-bit skip follows the third length
    bits.write(0, 2)
    bits.write(0, 64)
    with pytest.raises(CorruptionError, match="does not fill"):
        _decode(bits.getvalue(), 1)


def test_decoder_a_command_past_its_table_is_damage() -> None:
    # A one-symbol command table naming symbol 511, past -lh5-'s 510.
    bits = BitWriter()
    bits.write(1, 16)
    bits.write(0, 5)
    bits.write(0, 5)
    bits.write(0, 9)
    bits.write(511, 9)
    bits.write(0, 4)
    bits.write(0, 4)
    bits.write(0, 32)
    with pytest.raises(CorruptionError, match="no such code"):
        _decode(bits.getvalue(), 1)


def test_decoder_stops_at_the_size() -> None:
    # A match that runs past the member's size is cut; input after it is ignored.
    stored = compress(b"abc" * 100, "-lh5-")
    assert _decode(stored + b"\xff" * 10, 10) == b"abcabcabca"


# ── -lh1-, -lzs- and -lz5- ─────────────────────────────────────────────────────────


def _old(method: str, stored: bytes, size: int) -> bytes:
    decoder = DECODERS[method](size)
    return decoder.decompress(stored) + decoder.flush()


def _stored(fixture: str) -> tuple[bytes, int]:
    """The one member's stored bytes and size, from a level-0 header."""
    with open_archive(LHASA / fixture) as reader:
        (member,) = reader.members()
    assert member.extra["lha.header_level"] == 0
    raw = (LHASA / fixture).read_bytes()
    start = raw[0] + 2
    return raw[start : start + (member.compressed_size or 0)], member.size or 0


@pytest.mark.parametrize(
    ("fixture", "method"),
    [
        ("lharc113_lh1.lzh", "-lh1-"),
        ("generated_lzs.lzs", "-lzs-"),
        ("larc333_lz5.lzs", "-lz5-"),
    ],
)
@pytest.mark.parametrize("cut", [1, 2, 3, "half"])
def test_old_methods_cut_streams_are_truncated(
    fixture: str, method: str, cut: int | str
) -> None:
    """Past the end of the input the stream reads as zeros. A stream a few bytes short
    may decode its last commands from them; only the over-read check at the end of the
    call refuses it (a no-op ``_check_overread`` fails the short cuts). A stream cut
    in half reaches a command that starts past the input first."""
    stored, size = _stored(fixture)
    assert hashlib.sha256(_old(method, stored, size)).hexdigest()[:16] == (
        "8177f97513213526"
    )
    keep = len(stored) // 2 if cut == "half" else len(stored) - int(cut)
    with pytest.raises(TruncatedError):
        _old(method, stored[:keep], size)


@pytest.mark.parametrize("seed", range(20))
@pytest.mark.parametrize(
    "fixture", ["lharc113_lh1.lzh", "generated_lzs.lzs", "larc333_lz5.lzs"]
)
def test_damaged_old_methods_raise_an_archivey_error(fixture: str, seed: int) -> None:
    rng = random.Random(seed)
    raw = bytearray((LHASA / fixture).read_bytes())
    for _ in range(1 + seed % 4):
        raw[rng.randrange(60, len(raw) - 1)] ^= 1 << rng.randrange(8)
    with open_archive(io.BytesIO(bytes(raw)), format=LHA) as reader:
        try:
            reader.read(reader.members()[0])
        except ArchiveyError:
            pass


def test_lzs_copies_from_a_ring_of_spaces() -> None:
    bits = BitWriter()
    bits.write(1, 1)
    bits.write(ord("x"), 8)
    bits.write(0, 1)
    bits.write(0, 11)  # ring position 0: still spaces
    bits.write(1, 4)  # three bytes
    bits.write(0, 7)
    assert _old("-lzs-", bits.getvalue(), 4) == b"x   "


def test_lz5_copies_from_its_starting_pattern() -> None:
    # Position 13 * 65 holds thirteen "A" bytes in the starting ring.
    pos = 13 * 65
    stream = bytes([0b10, pos & 0xFF, (pos >> 4) & 0xF0 | 2, ord("!")])
    assert _old("-lz5-", stream, 6) == b"AAAAA!"


@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
def test_an_error_behind_a_stub_names_the_offset_in_the_file(forced: bool) -> None:
    # The reader sees the archive alone, from its first header; a person reads the
    # file from its first byte, stub included, so the message counts from there.
    # The first member runs past the bytes the scan's validator reads, so detection
    # finds the archive whose second member is cut.
    head = _STUBS["pe"]
    big = Member(b"big.bin", random.Random(1).randbytes(140 * 1024), method="-lh0-")
    cut = archive([big, Member(b"a.txt", b"alpha", method="-lh0-")])[:-6]

    def offset(exc: pytest.ExceptionInfo[BaseException]) -> int:
        match = re.search(r"at offset (\d+)", str(exc.value))
        assert match is not None, str(exc.value)
        return int(match.group(1))

    with pytest.raises(archivey.TruncatedError) as plain:
        open_archive(io.BytesIO(cut), format=LHA).members()
    fmt = LHA if forced else None
    with pytest.raises(archivey.TruncatedError) as behind:
        open_archive(io.BytesIO(head + cut), format=fmt).members()
    assert offset(behind) == offset(plain) + len(head)
