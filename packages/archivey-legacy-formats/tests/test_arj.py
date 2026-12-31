"""ARJ archives (``archivey_legacy_formats.ARJ``).

The fixtures in ``tests/fixtures/external/arj_310`` were written by ARJ 3.10 for Linux
(``arj`` in Debian and Ubuntu), plus two of Commons Compress's archives, one from ARJ
for DOS. The damaged archives come from :func:`_archive`, a test-only writer of stored
members.
"""

from __future__ import annotations

import hashlib
import io
import random
import re
import struct
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from archivey_legacy_formats import ARJ
from archivey_legacy_formats.arj import ArjReader, _Location

import archivey
from archivey import (
    ArchiveMember,
    ArchiveyConfig,
    MemberType,
    detect_format,
    open_archive,
)
from archivey.config import PasswordRequest
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    EncryptionError,
    OpenError,
    ResourceLimitError,
    StreamNotSeekableError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.formats import PasswordConfirmVerdict
from archivey.internal.bomb_tracker import RAISE_RATIO_HINT
from archivey.internal.measurement import enable_measurement
from archivey.internal.password import is_unverified_data_error
from archivey.types import CompressionAlgorithm, CreateSystem, Verification
from tests.arj_util import archive as _archive, block as _block, header as _header
from tests.pe_build import elf_file, pe_file
from tests.streams_util import NonSeekableBytesIO, ShortReadBytesIO

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

_FIXTURES = Path(__file__).parents[3] / "tests" / "fixtures" / "external" / "arj_310"

# The files the ARJ 3.10 fixtures hold: (size, SHA-256).
_CONTENTS = {
    "words.txt": (
        15_995,
        "1d653119304bf9bfc381f8ec11bcbeb298744d27c1ce7f44a916815082d2d82d",
    ),
    "runs.bin": (
        37_353,
        "f2e85b931ab8960e45f84f4e12a404cf8c28c38eda3f55176a0e2471ccd5df31",
    ),
    "small.txt": (
        10,
        "8987a3f53737783a18f86ec5f268a51549bb0d677384bb8442eac2fdb178877e",
    ),
    "empty": (0, hashlib.sha256(b"").hexdigest()),
}


def _read_all(path: Path | io.BytesIO) -> dict[str, bytes]:
    with open_archive(path) as reader:
        return {
            member.name: stream.read() if stream is not None else b""
            for member, stream in reader.stream_members()
        }


@pytest.mark.parametrize("method", [1, 2, 3, 4])
def test_each_method_decodes(method: int) -> None:
    path = _FIXTURES / f"method{method}.arj"
    with open_archive(path) as reader:
        assert reader.format == ARJ
        members = {m.name: m for m in reader.members()}
        for name, member in members.items():
            data = reader.read(member)
            size, digest = _CONTENTS[name]
            assert (len(data), hashlib.sha256(data).hexdigest()) == (size, digest)
            assert member.extra["arj.method"] in (0, method)
            assert member.create_system is CreateSystem.UNIX
            assert member.mode == 0o644
            assert member.verified is Verification.CHECKSUM
        words = members["words.txt"]
        expected = (
            CompressionAlgorithm("arj_fast")
            if method == 4
            else CompressionAlgorithm("lzh")
        )
        assert words.compression[0].algo == expected
        # ARJ for Unix stores Unix times.
        assert words.modified is not None
        assert words.modified.tzinfo is not None
        assert words.modified.year == 2026


def test_small_reads_and_a_seek_inside_a_member() -> None:
    with open_archive(_FIXTURES / "method1.arj") as reader:
        member = reader.get("runs.bin")
        with reader.open(member) as stream:
            parts = []
            while chunk := stream.read(997):
                parts.append(chunk)
        whole = b"".join(parts)
        assert hashlib.sha256(whole).hexdigest() == _CONTENTS["runs.bin"][1]


def test_unix_links_and_special_files() -> None:
    with open_archive(_FIXTURES / "links.arj") as reader:
        members = {m.name: m for m in reader.members()}
    assert members["link"].type is MemberType.SYMLINK
    assert members["link"].link_target == "small.txt"
    # ARJ stores the data once, under the first name, and the later one as a link.
    assert members["small.txt"].type is MemberType.FILE
    assert members["hard.txt"].type is MemberType.HARDLINK
    assert members["hard.txt"].link_target == "small.txt"
    assert members["fifo"].type is MemberType.OTHER
    assert members["fifo"].extra["special_file_type"] == "fifo"
    assert members["dir/sub/"].type is MemberType.DIRECTORY


def test_links_extract(tmp_path: Path) -> None:
    with open_archive(_FIXTURES / "links.arj") as reader:
        # The archive holds a FIFO, which extraction refuses; the rest is written.
        reader.extract_all(tmp_path, on_problem="continue")
    assert (tmp_path / "small.txt").read_bytes() == b"hello arj\n"
    assert (tmp_path / "hard.txt").read_bytes() == b"hello arj\n"
    assert (tmp_path / "link").is_symlink()
    assert (tmp_path / "dir" / "sub").is_dir()


@pytest.mark.parametrize(
    ("name", "system", "hour"),
    [
        # ARJ for Windows (host 11) stores a DOS time (local time, read as is); ARJ
        # for Unix a Unix time. Commons Compress's two archives hold the same files.
        ("cc_bla_dos.arj", CreateSystem.WINDOWS_NTFS, 23),
        ("cc_bla_unix.arj", CreateSystem.UNIX, 21),
    ],
)
def test_commons_compress_archives(name: str, system: CreateSystem, hour: int) -> None:
    with open_archive(_FIXTURES / name) as reader:
        members = reader.members()
        assert [m.name for m in members] == ["test1.xml", "test2.xml"]
        for member in members:
            assert member.create_system is system
            assert member.modified is not None
            assert member.modified.hour == hour
            assert reader.read(member).startswith(b"<?xml")


def test_a_garbled_member_reads_with_the_password() -> None:
    with open_archive(_FIXTURES / "garbled.arj", password="secret") as reader:
        (member,) = reader.members()
        assert member.is_encrypted
        assert not reader.info.is_encrypted  # the listing is not garbled
        data = reader.read(member)
    assert hashlib.sha256(data).hexdigest() == _CONTENTS["small.txt"][1]


def test_a_garbled_member_needs_a_password() -> None:
    with (
        open_archive(_FIXTURES / "garbled.arj") as reader,
        pytest.raises(EncryptionError, match="pass password= to read it"),
    ):
        reader.read(reader.members()[0])


@pytest.mark.parametrize("name", ["garbled_m1.arj", "garbled_m4.arj"])
def test_garbled_members_of_each_method(name: str) -> None:
    with open_archive(_FIXTURES / name, password=["wrong", "secret"]) as reader:
        got = {m.name: reader.read(m) for m in reader.members()}
    assert {n: hashlib.sha256(d).hexdigest() for n, d in got.items()} == {
        n: _CONTENTS[n][1] for n in ("words.txt", "small.txt")
    }


@pytest.mark.parametrize("name", ["garbled_m1.arj", "garbled_m4.arj"])
def test_a_lone_wrong_password_names_both_causes(name: str) -> None:
    """One password and no provider: nothing is checked before the read, so the
    decoder or the CRC-32 is what fails, and the error names both causes."""
    with open_archive(_FIXTURES / name, password="wrong") as reader:
        for member in reader.members():
            with pytest.raises(EncryptionError, match="the password may be wrong"):
                reader.read(member)


def test_every_listed_password_wrong() -> None:
    with (
        open_archive(_FIXTURES / "garbled_m1.arj", password=["a", "b"]) as reader,
        pytest.raises(
            EncryptionError, match="Wrong password for 'words.txt'"
        ) as caught,
    ):
        reader.read("words.txt")
    assert is_unverified_data_error(caught.value)


def test_a_garbled_member_over_the_ratio_is_refused_before_any_full_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The full check decodes outside the member handle's ratio guard, once per
    candidate, so the recorded sizes are checked before it runs."""
    full_checks: list[str] = []
    original = ArjReader._full_check

    def counting(
        self: ArjReader, member: ArchiveMember, locator: _Location, password: bytes
    ) -> tuple[bytes | None, PasswordConfirmVerdict]:
        full_checks.append(member.name)
        return original(self, member, locator, password)

    monkeypatch.setattr(ArjReader, "_full_check", counting)
    limits = archivey.config.DecoderLimits(max_ratio=2, ratio_activation_threshold=0)
    config = archivey.ArchiveyConfig(decoder_limits=limits)
    with (
        open_archive(
            _FIXTURES / "garbled_m1.arj", password=["secret", "other"], config=config
        ) as reader,
        pytest.raises(ResourceLimitError, match="max_ratio=2:1") as caught,
    ):
        reader.read("words.txt")  # 15,995 bytes from 6,080
    assert RAISE_RATIO_HINT in str(caught.value)
    assert full_checks == []


@pytest.mark.parametrize("name", ["garbled_m1.arj", "garbled_m4.arj"])
def test_the_full_checks_draw_the_decoded_byte_budget(name: str) -> None:
    """Each candidate's full check decodes the member, and those bytes count toward
    the nest's cap as the caller's own read does: one read fits, two do not."""
    size = 15_995  # words.txt
    limits = archivey.config.DecoderLimits(max_nest_decoded_bytes=size + 100)
    config = archivey.ArchiveyConfig(decoder_limits=limits)
    with open_archive(_FIXTURES / name, password="secret", config=config) as reader:
        assert len(reader.read("words.txt")) == size
    with (
        open_archive(
            _FIXTURES / name, password=["wrong", "secret"], config=config
        ) as reader,
        pytest.raises(ResourceLimitError, match="max_nest_decoded_bytes"),
    ):
        reader.read("words.txt")


@pytest.mark.parametrize("name", ["garbled_m1.arj", "garbled_m4.arj"])
def test_the_full_checks_count_as_decoded_bytes(name: str) -> None:
    """Under measurement, the full check's decoded bytes count in
    ``io_stats().bytes_decompressed`` as the member read's do: a wrong password tried
    first decodes the member twice."""
    size = 15_995  # words.txt
    with (
        enable_measurement(),
        open_archive(_FIXTURES / name, password=["wrong", "secret"]) as reader,
    ):
        assert len(reader.read("words.txt")) == size
        stats = reader.io_stats()
    assert stats is not None
    assert stats.bytes_decompressed > size


def test_extract_all_asks_the_provider_once(tmp_path: Path) -> None:
    """The CRC-32 confirms the first member's password, so it is known-good and the
    second member reads with no prompt."""
    asked: list[str] = []

    def provider(request: PasswordRequest) -> bytes | None:
        assert request.member is not None
        asked.append(request.member.name)
        return {1: b"wrong", 2: b"secret"}.get(request.attempt)

    with open_archive(_FIXTURES / "garbled_m1.arj", password=provider) as reader:
        reader.extract_all(tmp_path)
    assert len(asked) == 2  # the first member: a wrong answer, then the right one
    assert len(set(asked)) == 1
    for name in ("words.txt", "small.txt"):
        digest = hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        assert digest == _CONTENTS[name][1]


def test_skipped_garbled_members_never_prompt() -> None:
    asked: list[str] = []

    def provider(request: PasswordRequest) -> bytes | None:
        assert request.member is not None
        asked.append(request.member.name)
        return b"secret"

    with open_archive(_FIXTURES / "garbled_m1.arj", password=provider) as reader:
        for member, stream in reader.stream_members():
            if member.name == "small.txt" and stream is not None:
                assert stream.read() == b"hello arj\n"
    assert asked == ["small.txt"]


@pytest.mark.parametrize(("size", "asked_twice"), [(3, True), (4, False)])
def test_a_match_under_four_bytes_does_not_confirm_a_password(
    size: int, asked_twice: bool
) -> None:
    plain = b"wxyz"[:size]
    garbled = bytes(b ^ k for b, k in zip(plain, b"secret", strict=False))
    member = {"flags": 0x01, "stored": size, "size": size, "crc": zlib.crc32(plain)}
    out = _header(b"test.arj", file_type=2)
    for name in (b"a", b"b"):
        out += _header(name, file_type=0, **member) + garbled
    asked: list[str] = []

    def provider(request: PasswordRequest) -> bytes:
        assert request.member is not None
        asked.append(request.member.name)
        return b"secret"

    with open_archive(io.BytesIO(out + b"\x60\xea\0\0"), password=provider) as reader:
        assert [reader.read(m) for m in reader.members()] == [plain, plain]
    assert asked == (["a", "b"] if asked_twice else ["a"])


@pytest.mark.parametrize("name", ["garbled.arj", "garbled_m1.arj"])
@pytest.mark.parametrize("error", [OSError, CorruptionError])
def test_a_source_that_fails_in_a_trial_is_not_a_wrong_password(
    name: str, error: type[Exception]
) -> None:
    # A source that is a member of a damaged archive raises CorruptionError, as a
    # decoder fed the wrong password's bytes does.
    class Failing(io.BytesIO):
        broken = False

        def readinto(self, buffer: WriteableBuffer, /) -> int:
            if self.broken:
                raise error("the source went away")
            return super().readinto(buffer)

        def read(self, size: int | None = -1, /) -> bytes:
            if self.broken:
                raise error("the source went away")
            return super().read(size)

    source = Failing((_FIXTURES / name).read_bytes())
    with open_archive(source, password=["wrong", "secret"]) as reader:
        member = reader.members()[0]
        source.broken = True
        with pytest.raises((OSError, ArchiveyError)) as caught:
            reader.read(member)
    assert not isinstance(caught.value, EncryptionError)
    assert "the source went away" in str(caught.value)


def test_a_cut_garbled_member_is_truncated_not_a_wrong_password() -> None:
    """The listing sees a member cut short, so no password is tried on it."""
    data = (_FIXTURES / "garbled_m1.arj").read_bytes()
    with (
        open_archive(io.BytesIO(data[:3000]), password=["a", "secret"]) as reader,
        pytest.raises(TruncatedError, match="ends inside the data"),
    ):
        reader.members()


def test_the_gost_cipher_is_refused() -> None:
    data = bytearray((_FIXTURES / "garbled.arj").read_bytes())
    # The main header's byte 7, the encryption version; then its CRC-32 again.
    (size,) = struct.unpack_from("<H", data, 2)
    data[4 + 7] = 2
    struct.pack_into("<I", data, 4 + size, zlib.crc32(data[4 : 4 + size]))
    with (
        open_archive(io.BytesIO(bytes(data)), password="secret") as reader,
        pytest.raises(UnsupportedFeatureError, match="GOST"),
    ):
        reader.read(reader.members()[0])


def test_detection_by_content() -> None:
    data = (_FIXTURES / "method1.arj").read_bytes()
    assert detect_format(io.BytesIO(data)).format == ARJ
    # Anything else that starts with the two magic bytes fails at open.
    with pytest.raises(CorruptionError):
        open_archive(io.BytesIO(b"\x60\xea" + bytes(60)))


def test_a_pipe_is_refused() -> None:
    data = (_FIXTURES / "stored.arj").read_bytes()
    with pytest.raises(StreamNotSeekableError):
        open_archive(NonSeekableBytesIO(data), format=ARJ)


# --- damaged archives, from a test-only writer --------------------------------------


def test_the_writer_makes_a_readable_archive() -> None:
    data = _archive((b"a.txt", b"alpha"), (b"dir\\b.txt", b"beta"))
    assert _read_all(io.BytesIO(data)) == {"a.txt": b"alpha", "dir/b.txt": b"beta"}
    with open_archive(io.BytesIO(data)) as reader:
        member = reader.get("a.txt")
        assert member.modified == datetime(2025, 3, 14, 10, 0, 0)
        assert member.mode is None
        assert member.windows_attrs == 0x20


def test_a_header_crc_failure_is_corruption() -> None:
    data = bytearray(_archive((b"a.txt", b"alpha")))
    first = data.index(b"a.txt")
    data[first] ^= 1
    with pytest.raises(CorruptionError, match="fails its CRC"):
        _read_all(io.BytesIO(bytes(data)))


def test_a_data_crc_failure_is_corruption() -> None:
    data = _archive((b"a.txt", b"alpha"))
    with pytest.raises(CorruptionError):
        _read_all(io.BytesIO(data.replace(b"alpha", b"alphb")))


def test_a_compressed_member_that_is_damaged_or_cut() -> None:
    data = bytearray((_FIXTURES / "method1.arj").read_bytes())
    data[400] ^= 0xFF
    with pytest.raises(CorruptionError):
        _read_all(io.BytesIO(bytes(data)))
    cut = (_FIXTURES / "method4.arj").read_bytes()[:3000]
    with pytest.raises(TruncatedError):
        _read_all(io.BytesIO(cut))


def test_a_missing_header_is_corruption() -> None:
    data = _archive((b"a.txt", b"alpha"))
    end = data.rindex(b"\x60\xea\0\0")
    with pytest.raises(CorruptionError, match="no header"):
        _read_all(io.BytesIO(data[:end] + b"junk" + data[end:]))


def test_an_oversized_header_is_corruption() -> None:
    data = bytearray(_archive((b"a.txt", b"alpha")))
    second = data.index(b"\x60\xea", 2)
    struct.pack_into("<H", data, second + 2, 3000)
    with pytest.raises(CorruptionError, match="size 3000"):
        _read_all(io.BytesIO(bytes(data)))


def test_a_second_main_header_is_corruption() -> None:
    data = _archive()
    main = data[: data.rindex(b"\x60\xea\0\0")]
    with pytest.raises(CorruptionError, match="second main header"):
        _read_all(io.BytesIO(main + main + b"\x60\xea\0\0"))


@pytest.mark.parametrize(
    "wrap", [io.BytesIO, ShortReadBytesIO], ids=["sized", "size-unknown"]
)
def test_an_archive_cut_inside_a_member_is_truncated(wrap) -> None:
    # ShortReadBytesIO is a stream archivey cannot size cheaply, so the reader has to
    # ask the source whether the member's last byte is there. A compressed member
    # shows it: without that check the decoder meets the cut first and calls it damage.
    data = _archive((b"a.txt", b"alpha" * 100), method=1)
    with pytest.raises(TruncatedError):
        _read_all(wrap(data[:-200]))


# ── Volume sets ──────────────────────────────────────────────────────────────────

# What ``volumes.arj`` and ``volumes_garbled.arj`` hold: (size, SHA-256). ``noise.bin``
# is split across the two volumes.
_VOLUME_CONTENTS = {
    "noise.bin": (
        12_000,
        "42ce7722fb02d3ee9fd3928d9ffed178037bb7c17ce75f478a4e2259f8c0461e",
    ),
    "words.txt": _CONTENTS["words.txt"],
    "small.txt": _CONTENTS["small.txt"],
}
_VOLUMES = sorted(
    _FIXTURES.glob("volumes.a*"), key=lambda path: (path.suffix != ".arj", path.suffix)
)


def _digests(source: Any, **options: Any) -> dict[str, tuple[int, str]]:
    with open_archive(source, **options) as reader:
        assert reader.info.is_multivolume
        return {
            member.name: (len(data), hashlib.sha256(data).hexdigest())
            for member in reader.members()
            for data in [reader.read(member)]
        }


@pytest.mark.parametrize("named", _VOLUMES, ids=lambda path: path.suffix)
def test_a_volume_set_opens_from_any_volume(named: Path) -> None:
    assert _digests(named) == _VOLUME_CONTENTS


def test_a_volume_set_opens_from_a_list_of_streams() -> None:
    streams = [io.BytesIO(path.read_bytes()) for path in _VOLUMES]
    assert _digests(streams) == _VOLUME_CONTENTS


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
def test_a_failed_read_of_a_later_volume_loses_no_bytes(
    error: type[BaseException],
) -> None:
    """The read has the end of the first part when the second volume fails: the next
    read starts with those bytes again."""
    armed = False

    class FailsOnce(io.BytesIO):
        def read(self, n: int | None = -1, /) -> bytes:
            nonlocal armed
            if armed:
                armed = False
                raise error("once")
            return super().read(n)

    first, *others = (path.read_bytes() for path in _VOLUMES)
    streams = [io.BytesIO(first), *map(FailsOnce, others)]
    with open_archive(_VOLUMES[0]) as reader:
        data = reader.read("noise.bin")
    with open_archive(streams) as reader, reader.open("noise.bin") as stream:
        assert stream.read(100) == data[:100]
        armed = True
        with pytest.raises(error, match="once"):
            stream.read(20_000)
        assert stream.tell() == 100
        # More than one read serves the kept bytes, and the first ends inside them.
        assert stream.read(50) == data[100:150]
        assert stream.read(20_000) == data[150:]


def test_a_split_member_lists_the_sizes_of_all_its_parts() -> None:
    with open_archive(_VOLUMES[0]) as reader:
        member = reader.get("noise.bin")
        assert member.size == 12_000
        # ARJ compresses each part on its own; noise does not shrink.
        assert member.compressed_size is not None and member.compressed_size >= 12_000
        # Each part has a CRC-32 of its own, and none covers the member.
        assert member.hashes == {}
        # A read checks each part's, so the listing says CHECKSUM before any read.
        assert member.verifiable is Verification.CHECKSUM
        data = reader.read(member)
        with reader.open(member) as stream:
            assert stream.read(11_000) == data[:11_000]
            assert stream.read() == data[11_000:]
        assert member.verified is Verification.CHECKSUM
        assert reader.verify_all().ok


@pytest.mark.parametrize(
    ("method", "garbled", "modifier"),
    [(7, 0, 0), (0, 0x01, 2)],
    ids=["unknown-method", "gost"],
)
def test_a_split_member_no_read_decodes_does_not_list_a_checksum(
    method: int, garbled: int, modifier: int
) -> None:
    """A part in a method archivey does not decode, or ARJ's GOST cipher: no read
    reaches the parts' CRC-32, so the listing does not say one will."""
    parts = [(b"abc", 0), (b"defg", method)]
    volumes = []
    for number, (data, part_method) in enumerate(parts):
        volumes.append(
            _header(
                b"x.a%02d" % number if number else b"x.arj",
                file_type=2,
                flags=0 if number else 0x04,
                modifier=modifier,
            )
            + _header(
                b"cut",
                file_type=0,
                method=part_method,
                flags=garbled | (0x08 if number else 0x04),
                stored=len(data),
                size=len(data),
                crc=zlib.crc32(data),
                part_start=3 * number,
            )
            + data
            + b"\x60\xea\0\0"
        )
    with open_archive(
        [io.BytesIO(volume) for volume in volumes], password="secret"
    ) as reader:
        member = reader.get("cut")
        assert member.size == 7
        assert member.verifiable is Verification.LENGTH
        with pytest.raises(UnsupportedFeatureError):
            reader.read(member)


@pytest.mark.parametrize(
    "password", ["secret", ["wrong", "secret"]], ids=["one", "two"]
)
def test_a_garbled_volume_set_reads(password: Any) -> None:
    source = _FIXTURES / "volumes_garbled.arj"
    assert _digests(source, password=password) == _VOLUME_CONTENTS


def test_a_garbled_volume_set_refuses_a_wrong_password() -> None:
    with (
        open_archive(_FIXTURES / "volumes_garbled.arj", password="wrong") as reader,
        pytest.raises(EncryptionError),
    ):
        reader.read("noise.bin")


def _volume(
    number: int,
    *parts: tuple[bytes, bytes, int, int],
    last: bool = False,
    crc: int | None = None,
) -> bytes:
    """A volume of stored ``parts``: (name, data, flags, start in the member)."""
    ext = "arj" if number == 0 else f"a{number:02d}" if number < 100 else str(number)
    out = _header(f"x.{ext}".encode(), file_type=2, flags=0 if last else 0x04)
    for name, data, flags, start in parts:
        out += _header(
            name,
            file_type=0,
            flags=flags,
            stored=len(data),
            size=len(data),
            crc=zlib.crc32(data) if crc is None else crc,
            part_start=start,
        )
        out += data
    return out + b"\x60\xea\0\0"


_FIRST = _volume(0, (b"whole", b"one", 0, 0), (b"cut", b"abc", 0x04, 0))
_MIDDLE = _volume(1, (b"cut", b"defg", 0x0C, 3))
_LAST = _volume(2, (b"cut", b"hi", 0x08, 7), (b"end", b"two", 0, 0), last=True)


def _write_set(folder: Path, **volumes: bytes) -> Path:
    for ext, data in volumes.items():
        (folder / f"x.{ext}").write_bytes(data)
    return folder / "x.arj"


def test_a_member_over_three_volumes(tmp_path: Path) -> None:
    path = _write_set(tmp_path, arj=_FIRST, a01=_MIDDLE, a02=_LAST)
    # Past the last volume, which says none follows: not in the set.
    (tmp_path / "x.a03").write_bytes(b"stray")
    assert _contents(path) == {"whole": b"one", "cut": b"abcdefghi", "end": b"two"}


def _contents(source: Any) -> dict[str, bytes]:
    with open_archive(source) as reader:
        return {member.name: reader.read(member) for member in reader.members()}


def _partial(source: Any) -> dict[str, bytes | type[Exception]]:
    """What a set with a volume missing gives: ``members()`` raises after the whole
    listing, and a member with a part in the missing volume raises when read."""
    out: dict[str, bytes | type[Exception]] = {}
    with open_archive(source) as reader:
        with pytest.raises(TruncatedError, match="volume before or after"):
            reader.members()
        for member in reader.members_report().members:
            try:
                data = reader.read(member)
            except TruncatedError as exc:
                assert member.size is None
                out[member.name] = type(exc)
            else:
                out[member.name] = data
    return out


def test_a_missing_last_volume(tmp_path: Path) -> None:
    path = _write_set(tmp_path, arj=_FIRST, a01=_MIDDLE)
    assert _partial(path) == {"whole": b"one", "cut": TruncatedError}


def test_a_missing_first_volume(tmp_path: Path) -> None:
    _write_set(tmp_path, a02=_LAST)
    alone = {"cut": TruncatedError, "end": b"two"}
    assert _partial(tmp_path / "x.a02") == alone
    # Every volume there is read, from any of them.
    _write_set(tmp_path, a01=_MIDDLE)
    assert _partial(tmp_path / "x.a01") == alone
    assert _partial(tmp_path / "x.a02") == alone


def test_a_missing_middle_volume(tmp_path: Path) -> None:
    path = _write_set(tmp_path, arj=_FIRST, a02=_LAST)
    streams = [io.BytesIO(_FIRST), io.BytesIO(_LAST)]
    for source in (path, tmp_path / "x.a02", streams):
        with open_archive(source) as reader:
            with pytest.raises(TruncatedError):
                reader.members()
            listed = reader.members_report().members
            assert [member.name for member in listed] == ["whole", "cut", "cut", "end"]
            for member in listed[1:3]:
                with pytest.raises(TruncatedError, match="is missing"):
                    reader.read(member)


@pytest.mark.parametrize(
    ("last_start", "names"),
    [(5, ["cut"]), (7, ["cut", "cut"])],
    ids=["contiguous", "gap"],
)
def test_parts_after_a_missing_first_volume_join_only_where_they_meet(
    last_start: int, names: list[str]
) -> None:
    """Without the first volume, a member's parts still join only where one ends and
    the next starts: past another missing volume it is listed again."""
    volumes = [
        io.BytesIO(_volume(1, (b"cut", b"de", 0x0C, 3))),
        io.BytesIO(_volume(3, (b"cut", b"hi", 0x08, last_start), last=True)),
    ]
    with open_archive(volumes, format="arj") as reader:
        listed = reader.members_report().members
        assert [member.name for member in listed] == names
        for member in listed:
            assert member.size is None
            with pytest.raises(TruncatedError, match="is missing"):
                reader.read(member)


@pytest.mark.parametrize("seed", range(40))
def test_any_volumes_of_a_set_read_what_they_hold(tmp_path: Path, seed: int) -> None:
    """A random set with random volumes missing: every member with all its parts there
    reads, every other raises, and the listing raises unless the set is whole. A gap
    between two whole members shows in the volumes' names alone."""
    rng = random.Random(seed)
    volumes: list[list[tuple[bytes, bytes, int, int]]] = [[]]
    whole: dict[str, tuple[bytes, set[int]]] = {}
    for index in range(rng.randrange(3, 9)):
        name, start, held = f"m{index}", 0, set()
        cuts = rng.choice([1, 1, 2, 3])
        parts = [rng.randbytes(rng.randrange(1, 40)) for _ in range(cuts)]
        for number, part in enumerate(parts):
            if number or (volumes[-1] and rng.random() < 0.3):
                volumes.append([])
            flags = (0x08 if number else 0) | (0x04 if number < cuts - 1 else 0)
            volumes[-1].append((name.encode(), part, flags, start))
            held.add(len(volumes) - 1)
            start += len(part)
        whole[name] = b"".join(parts), held
    count = len(volumes)
    kept = sorted(rng.sample(range(count), rng.randrange(1, count + 1)))
    for number in kept:
        data = _volume(number, *volumes[number], last=number == count - 1)
        ext = "arj" if number == 0 else f"a{number:02d}"
        (tmp_path / f"x.{ext}").write_bytes(data)
    paths = sorted(tmp_path.iterdir(), key=lambda path: (path.suffix != ".arj", path))
    # The last volume alone, when no member goes on into it, looks like a whole archive.
    looks_whole = kept == [count - 1] and not volumes[-1][0][2] & 0x08
    for source in (*paths, list(paths)):
        with open_archive(source) as reader:
            if kept == list(range(count)) or looks_whole:
                reader.members()
            else:
                with pytest.raises(TruncatedError, match="volume before or after"):
                    reader.members()
            listed = reader.members_report().members
            assert {member.name for member in listed} == {
                name for name, (_, held) in whole.items() if held & set(kept)
            }
            for member in listed:
                data, held = whole[member.name]
                if held <= set(kept):
                    assert reader.read(member) == data
                else:
                    with pytest.raises(TruncatedError):
                        reader.read(member)


def test_one_volume_alone_without_discovery(tmp_path: Path) -> None:
    path = _write_set(tmp_path, arj=_FIRST, a01=_MIDDLE, a02=_LAST)
    config = ArchiveyConfig(discover_volumes=False)
    with open_archive(path, config=config) as reader:
        assert not reader.info.is_multivolume
        with pytest.raises(TruncatedError):
            reader.members()


def test_a_neighbour_that_is_no_volume_is_left_out(tmp_path: Path) -> None:
    """``x.arj`` says no volume follows it, so ``x.a01`` is another file."""
    path = _write_set(tmp_path, arj=_archive((b"a", b"alpha")), a01=_MIDDLE)
    assert _contents(path) == {"a": b"alpha"}
    assert _partial(tmp_path / "x.a01") == {"cut": TruncatedError}


def test_numbered_slices_from_100_on_are_no_arj_set(tmp_path: Path) -> None:
    """``x.7z.100`` has the shape of an ARJ volume's name: the bytes tell."""
    for number in (100, 101):
        (tmp_path / f"x.7z.{number}").write_bytes(bytes(range(64)))
    with pytest.raises(TruncatedError, match="missing parts 1, 2, 3"):
        open_archive(tmp_path / "x.7z.100")


def test_a_volume_that_is_a_link_is_refused(tmp_path: Path) -> None:
    path = _write_set(tmp_path, arj=_FIRST, a02=_LAST)
    (tmp_path / "other").write_bytes(_MIDDLE)
    try:
        (tmp_path / "x.a01").symlink_to(tmp_path / "other")
    except OSError:
        pytest.skip("cannot make a symlink here")
    with pytest.raises(OpenError, match="symbolic link"):
        open_archive(path)


def test_volume_names_go_on_past_99(tmp_path: Path) -> None:
    """``.a99`` is followed by ``.100``, and DOS wrote the names in upper case."""
    first = _volume(0, (b"m", b"0", 0x04, 0))
    (tmp_path / "X.ARJ").write_bytes(first)
    for number in range(1, 102):
        data = _volume(
            number,
            (b"m", b"%d" % (number % 10), 0x0C if number < 101 else 0x08, number),
            last=number == 101,
        )
        ext = f"A{number:02d}" if number < 100 else str(number)
        (tmp_path / f"X.{ext}").write_bytes(data)
    expected = b"".join(b"%d" % (number % 10) for number in range(102))
    assert _contents(tmp_path / "X.ARJ") == {"m": expected}
    assert _contents(tmp_path / "X.A07") == {"m": expected}
    assert _contents(tmp_path / "X.101") == {"m": expected}


def test_a_set_behind_a_stub_opens_as_a_list() -> None:
    parts = [io.BytesIO(pe_file() + _FIRST), io.BytesIO(_MIDDLE), io.BytesIO(_LAST)]
    assert _contents(parts) == {"whole": b"one", "cut": b"abcdefghi", "end": b"two"}


def test_a_damaged_part_is_corruption() -> None:
    middle = _volume(1, (b"cut", b"defg", 0x0C, 3), crc=1)
    with open_archive([io.BytesIO(part) for part in (_FIRST, middle, _LAST)]) as reader:
        with pytest.raises(CorruptionError, match="part 2 fails its CRC-32"):
            reader.read("cut")
        # The sound part comes, and no read returns bytes of the damaged one: "defg".
        with reader.open("cut") as stream:
            for _ in range(2):
                with pytest.raises(CorruptionError, match="part 2 fails its CRC-32"):
                    stream.read(9)
            assert stream.tell() == 0
        with reader.open("cut") as stream:
            assert stream.read(3) == b"abc"
            for _ in range(2):
                with pytest.raises(CorruptionError, match="part 2 fails its CRC-32"):
                    stream.read(4)
            assert stream.tell() == 3
        assert reader.read("end") == b"two"


@pytest.mark.parametrize("size", [1, 4, 7, 9, -1])
def test_a_damaged_part_s_bytes_on_request(size: int, tmp_path: Path) -> None:
    """``recover_partial_data="all"``, and extraction that keeps partial files, give
    the bytes that failed the check too. The parts after them are not read."""
    middle = _volume(1, (b"cut", b"defg", 0x0C, 3), crc=1)
    volumes = [_FIRST, middle, _LAST]
    config = ArchiveyConfig(recover_partial_data="all")
    with (
        open_archive([io.BytesIO(part) for part in volumes], config=config) as reader,
        reader.open("cut") as stream,
    ):
        got = b""
        with pytest.raises(CorruptionError, match="part 2 fails its CRC-32"):
            while chunk := stream.read(size):
                got += chunk
        assert got == b"abcdefg"
        with pytest.raises(CorruptionError, match="part 2 fails its CRC-32"):
            stream.read(1)
    with open_archive([io.BytesIO(part) for part in volumes]) as reader:
        reader.extract_all(tmp_path, on_problem="keep_partial", members=["cut"])
    (partial,) = tmp_path.iterdir()
    assert partial.read_bytes() == b"abcdefg"


@pytest.mark.parametrize("damage", ["crc", "longer"])
def test_a_damaged_last_part_is_corruption(damage: str) -> None:
    """archivey reads one past the member's size, so the last part is checked too."""
    if damage == "crc":
        last = _volume(2, (b"cut", b"hi", 0x08, 7), last=True, crc=1)
    else:
        # Two bytes stored that its size does not count.
        header = _header(
            b"cut",
            file_type=0,
            flags=0x08,
            stored=4,
            size=2,
            crc=zlib.crc32(b"hi"),
            part_start=7,
        )
        last = _header(b"x.a02", file_type=2) + header + b"hi!!" + b"\x60\xea\0\0"
    with open_archive([io.BytesIO(part) for part in (_FIRST, _MIDDLE, last)]) as reader:
        with pytest.raises(CorruptionError, match="part 3"):
            reader.read("cut")
        with (
            reader.open("cut") as stream,
            pytest.raises(CorruptionError, match="part 3"),
        ):
            stream.read()
        failed = [member.name for member, _error in reader.verify_all().failures]
        assert failed == ["cut"]


@pytest.mark.parametrize(
    "second",
    [
        pytest.param([(b"other", b"defg", 0x08, 3)], id="another-name"),
        pytest.param([(b"cut", b"defg", 0x08, 2)], id="another-start"),
        pytest.param(
            [(b"mid", b"m", 0, 0), (b"cut", b"defg", 0x08, 3)], id="not-first"
        ),
    ],
)
def test_a_part_that_does_not_continue_the_member_is_not_joined(
    second: list[tuple[bytes, bytes, int, int]],
) -> None:
    volumes = [_volume(0, (b"cut", b"abc", 0x04, 0)), _volume(1, *second, last=True)]
    found = _partial([io.BytesIO(volume) for volume in volumes])
    assert found.pop("mid", b"m") == b"m"
    assert found and set(found.values()) == {TruncatedError}


def test_two_parts_in_one_volume_are_not_joined() -> None:
    both = _volume(0, (b"cut", b"abc", 0x04, 0), (b"cut", b"defg", 0x08, 3), last=True)
    with open_archive(io.BytesIO(both)) as reader:
        listed = reader.members_report().members
    assert [(member.name, member.size) for member in listed] == [("cut", None)] * 2


def test_a_gap_between_whole_members_shows_in_the_volume_names() -> None:
    first = _volume(0, (b"a", b"alpha", 0, 0))
    third = _volume(2, (b"c", b"gamma", 0, 0), last=True)
    found = _partial([io.BytesIO(first), io.BytesIO(third)])
    assert found == {"a": b"alpha", "c": b"gamma"}


def test_a_next_volume_with_no_main_header_is_corruption() -> None:
    first = _volume(0, (b"a", b"alpha", 0, 0))
    headless = _header(b"b", file_type=0) + b"\x60\xea\0\0"
    with (
        open_archive([io.BytesIO(first), io.BytesIO(headless)]) as reader,
        pytest.raises(CorruptionError, match="has no main header"),
    ):
        reader.members()


def test_a_part_shorter_than_its_size_is_truncated() -> None:
    header = _header(b"cut", file_type=0, flags=0x08, stored=2, size=5, part_start=7)
    last = _header(b"x.a02", file_type=2) + header + b"hi" + b"\x60\xea\0\0"
    with (
        open_archive([io.BytesIO(part) for part in (_FIRST, _MIDDLE, last)]) as reader,
        pytest.raises(TruncatedError, match="part 3 ends 3 bytes before"),
    ):
        reader.read("cut")


def test_a_split_member_is_tried_up_to_a_part_that_confirms_the_password() -> None:
    """The first part is 1 byte, so a wrong password with the same first letter gives
    it right. Only the second part tells them apart."""
    parts = [b"a", b"bcdefgh"]
    volumes = []
    for number, part in enumerate(parts):
        garbled = bytes(b ^ k for b, k in zip(part, b"secretsecret", strict=False))
        volumes.append(
            _header(
                b"x.a%02d" % number if number else b"x.arj",
                file_type=2,
                flags=0 if number else 0x04,
            )
            + _header(
                b"cut",
                file_type=0,
                flags=0x01 | (0x08 if number else 0x04),
                stored=len(part),
                size=len(part),
                crc=zlib.crc32(part),
                part_start=number,
            )
            + garbled
            + b"\x60\xea\0\0"
        )
    with open_archive(
        [io.BytesIO(volume) for volume in volumes], password=["swrong", "secret"]
    ) as reader:
        assert reader.read("cut") == b"abcdefgh"


def test_an_unknown_method_is_listed_and_refused() -> None:
    data = _archive((b"a.txt", b"alpha"), method=9)
    with open_archive(io.BytesIO(data)) as reader:
        member = reader.get("a.txt")
        assert member.compression[0].algo is CompressionAlgorithm.UNKNOWN
        with pytest.raises(UnsupportedFeatureError, match="ARJ method 9"):
            reader.read(member)


def test_data_after_the_end_header_is_reported() -> None:
    data = _archive((b"a.txt", b"alpha"), tail=b"\0\0garbage")
    with open_archive(io.BytesIO(data)) as reader:
        reader.members()
        (diagnostic,) = reader.diagnostics.retained
    assert diagnostic.code is DiagnosticCode.ARCHIVE_TRAILING_DATA
    assert diagnostic.context.observed_bytes == 2


def test_zero_padding_after_the_end_header_is_not_reported() -> None:
    data = _archive((b"a.txt", b"alpha"), tail=b"\0\0\x1a")
    with open_archive(io.BytesIO(data)) as reader:
        reader.members()
        assert not reader.diagnostics.retained


@pytest.mark.parametrize(
    "extended",
    [
        pytest.param(b"U\x00" + bytes([0x45]) + b"ab", id="target"),
        pytest.param(b"U\x00", id="no-kind"),
        pytest.param(b"U", id="only-tag"),
    ],
)
def test_a_unix_special_header_cut_short_is_corruption(extended: bytes) -> None:
    out = _header(b"test.arj", file_type=2)
    # A symlink header that says its target is 5 bytes but holds 2, or that ends before
    # it says so.
    out += _header(b"link", file_type=6, extended=(extended,))
    out += b"\x60\xea\0\0"
    with pytest.raises(CorruptionError, match="cut short"):
        _read_all(io.BytesIO(out))


def test_utc_times_for_a_unix_host() -> None:
    with open_archive(_FIXTURES / "links.arj") as reader:
        member = reader.get("small.txt")
    assert member.modified is not None
    assert member.modified.tzinfo == UTC


@pytest.mark.parametrize("unix", [False, True])
def test_access_and_creation_times(unix: bool) -> None:
    """A header of 46 bytes or more holds both, in the host's own kind of time."""
    if unix:
        accessed, created = 1_600_000_100, 1_600_000_200
        expected = (
            datetime.fromtimestamp(accessed, tz=UTC),
            datetime.fromtimestamp(created, tz=UTC),
        )
    else:
        # DOS date (year - 1980, month, day) then time (hour, minute, second / 2).
        accessed = (41 << 9 | 6 << 5 | 20) << 16 | (18 << 11 | 30 << 5 | 2)
        created = (39 << 9 | 3 << 5 | 7) << 16 | (9 << 11 | 15 << 5 | 1)
        expected = (datetime(2021, 6, 20, 18, 30, 4), datetime(2019, 3, 7, 9, 15, 2))
    data = _header(b"test.arj", file_type=2) + _header(
        b"a.txt",
        file_type=0,
        host=2 if unix else 0,
        mode=0o100644,
        part_start=0,
        # The original size of a split member follows the times.
        times=struct.pack("<III", accessed, created, 0),
    )
    with open_archive(io.BytesIO(data + b"\x60\xea\0\0")) as reader:
        member = reader.get("a.txt")
    assert (member.accessed, member.created) == expected


def test_a_missing_end_header_is_reported() -> None:
    data = _archive((b"a.txt", b"alpha"))
    with open_archive(io.BytesIO(data[:-4])) as reader:
        assert [m.name for m in reader.members()] == ["a.txt"]
        (diagnostic,) = reader.diagnostics.retained
    assert diagnostic.code is DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING
    assert diagnostic.context.expected_marker == "end_of_archive_header"


def test_a_dos_name_splits_on_backslash_after_decoding() -> None:
    # In cp932 the second byte of 表 is 0x5C, the byte of "\": a replace on the bytes
    # would split the character.
    stored = "表\\a.txt".encode("cp932")
    data = _archive((stored, b"alpha"))
    with open_archive(
        io.BytesIO(data), config=ArchiveyConfig(fallback_encoding="cp932")
    ) as reader:
        (member,) = reader.members()
    assert member.name == "表/a.txt"
    assert member.raw_name == stored


def _raw_header(body: bytes) -> bytes:
    return b"\x60\xea" + _block(body) + b"\0\0"


def _fixed(first: int = 30) -> bytes:
    fixed = bytearray(_header(b"a", file_type=0)[4 : 4 + 30])
    fixed[0] = first
    return bytes(fixed)


def test_a_name_with_no_end_is_corruption() -> None:
    data = _header(b"test.arj", file_type=2) + _raw_header(_fixed() + b"a.txt")
    with pytest.raises(CorruptionError, match="has no end"):
        _read_all(io.BytesIO(data + b"\x60\xea\0\0"))


def test_a_fixed_part_size_out_of_range_is_corruption() -> None:
    body = _fixed(first=29) + b"\0" * 10
    data = _header(b"test.arj", file_type=2) + _raw_header(body)
    with pytest.raises(CorruptionError, match="fixed part of 29 bytes"):
        _read_all(io.BytesIO(data + b"\x60\xea\0\0"))


def test_an_extended_header_crc_failure_is_corruption() -> None:
    member = bytearray(_header(b"a.txt", file_type=0, extended=(b"Xdata",)))
    member[-3] ^= 1  # the extended header's CRC, before the closing 0 length
    data = _header(b"test.arj", file_type=2) + bytes(member) + b"\x60\xea\0\0"
    with pytest.raises(CorruptionError, match="extended header .* fails its CRC"):
        _read_all(io.BytesIO(data))


def test_a_unix_special_header_with_a_two_byte_length() -> None:
    target = b"t" * 40
    ext = b"U\x00" + bytes([(2 << 5) | 0x1F]) + struct.pack("<H", len(target)) + target
    out = _header(b"test.arj", file_type=2)
    out += _header(b"link", file_type=6, extended=(ext,)) + b"\x60\xea\0\0"
    with open_archive(io.BytesIO(out)) as reader:
        (member,) = reader.members()
    assert member.type is MemberType.SYMLINK
    assert member.link_target == "t" * 40


# --- method 4 on hand-built bit streams ----------------------------------------------


def _bits(*fields: str) -> bytes:
    """Bits written most significant first, zero-padded to whole bytes."""
    text = "".join(fields)
    text += "0" * (-len(text) % 8)
    return int(text, 2).to_bytes(len(text) // 8, "big") if text else b""


def _fast(stream: bytes, size: int) -> bytes:
    from archivey_legacy_formats.arj_fast_decoder import ArjFastDecoder

    decoder = ArjFastDecoder(size)
    return decoder.decompress(stream) + decoder.flush()


# A literal: length code "0", then 8 bits. A match of 3 bytes: length code "100"
# (width 1, value 1); distance less one 0: "0" then 9 bits.
_LITERAL_A = ("0", format(ord("a"), "08b"))
_MATCH_3_BACK_1 = ("100", "0", "0" * 9)


def test_method4_literal_and_match() -> None:
    assert _fast(_bits(*_LITERAL_A, *_MATCH_3_BACK_1), 4) == b"aaaa"


def test_method4_last_match_is_cut_at_the_size() -> None:
    assert _fast(_bits(*_LITERAL_A, *_MATCH_3_BACK_1), 3) == b"aaa"


def test_method4_match_before_the_output_is_corruption() -> None:
    with pytest.raises(CorruptionError, match="before the start of the output"):
        _fast(_bits(*_MATCH_3_BACK_1), 3)


# --- shared member fields ------------------------------------------------------------


def _one(*headers: bytes) -> list:
    out = _header(b"test.arj", file_type=2) + b"".join(headers) + b"\x60\xea\0\0"
    with open_archive(io.BytesIO(out)) as reader:
        members = reader.members()
        codes = [d.code for d in reader.diagnostics.retained]
        # A file, or a directory that declares data: what open() reads.
        reads = [reader.read(m) if m.is_file or m.size else None for m in members]
    return [members, codes, reads]


@pytest.mark.parametrize(
    ("kind", "expected"),
    [(0, "fifo"), (3, "char_device"), (4, "block_device"), (5, "unknown")],
)
def test_a_unix_special_uses_the_shared_type_names(kind: int, expected: str) -> None:
    ext = b"U\x00" + bytes([kind << 5])
    (members, _codes, _reads) = _one(_header(b"dev", file_type=6, extended=(ext,)))
    assert members[0].type is MemberType.OTHER
    assert members[0].extra["special_file_type"] == expected


def test_a_directory_that_declares_data_keeps_it_and_says_so() -> None:
    body = b"SECRET"
    header = _header(
        b"dir",
        file_type=3,
        stored=len(body),
        size=len(body),
        crc=zlib.crc32(body),
    )
    (members, codes, reads) = _one(header + body)
    assert members[0].type is MemberType.DIRECTORY
    assert members[0].size == len(body)
    assert codes == [DiagnosticCode.MEMBER_DATA_IGNORED]
    assert reads == [body]


def test_the_header_crc_is_a_stored_digest() -> None:
    from archivey.types import HashAlgorithm

    data = _archive((b"a.txt", b"alpha"))
    with open_archive(io.BytesIO(data)) as reader:
        member = reader.get("a.txt")
        assert member.hashes[HashAlgorithm.CRC32] == zlib.crc32(b"alpha").to_bytes(
            4, "big"
        )


def test_the_listing_is_a_header_walk() -> None:
    from archivey.cost import AccessCost, ListingCost

    with open_archive(_FIXTURES / "method1.arj") as reader:
        assert reader.cost.listing_cost is ListingCost.REQUIRES_SCANNING
        assert reader.cost.access_cost is AccessCost.DIRECT


def test_a_unix_time_of_zero_is_the_epoch() -> None:
    header = _header(b"a", file_type=0, host=2, modified=0)
    (members, _codes, _reads) = _one(header)
    assert members[0].modified == datetime(1970, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("host", "system"),
    [(10, CreateSystem.VFAT), (11, CreateSystem.WINDOWS_NTFS)],
)
def test_windows_hosts(host: int, system: CreateSystem) -> None:
    (members, _codes, _reads) = _one(_header(b"a", file_type=0, host=host))
    assert members[0].create_system is system


def test_an_unmapped_host_is_unknown() -> None:
    (members, _codes, _reads) = _one(_header(b"a", file_type=0, host=99))
    assert members[0].create_system is CreateSystem.UNKNOWN
    assert members[0].windows_attrs == 0x20


def test_a_unix_host_keeps_a_backslash_in_a_name() -> None:
    (members, _codes, _reads) = _one(_header(b"a\\b", file_type=0, host=2))
    assert members[0].name == "a\\b"


@pytest.mark.parametrize(
    ("file_type", "expected"),
    [
        (0, MemberType.FILE),
        (1, MemberType.FILE),  # text
        (3, MemberType.DIRECTORY),
        (4, MemberType.OTHER),  # a volume label
        (5, MemberType.OTHER),  # a chapter label
        (6, MemberType.OTHER),  # a Unix special file with no ``U`` header
    ],
)
def test_file_types(file_type: int, expected: MemberType) -> None:
    (members, _codes, _reads) = _one(_header(b"x", file_type=file_type))
    assert members[0].type is expected
    assert members[0].extra["arj.file_type"] == file_type
    assert members[0].extra["arj.method"] == 0


def test_an_archive_that_starts_with_a_member_header_is_corruption() -> None:
    data = _header(b"a.txt", file_type=0) + b"\x60\xea\0\0"
    with pytest.raises(CorruptionError, match="no main header"):
        open_archive(io.BytesIO(data), format=ARJ)


def test_a_garbled_flag_marks_any_member_encrypted() -> None:
    (members, _codes, _reads) = _one(_header(b"d", file_type=3, flags=0x01))
    assert members[0].is_encrypted


# --- self-extracting archives -------------------------------------------------------


def test_a_self_extractor_from_arj_for_unix() -> None:
    # ``arj a -je1``: ARJ's ARJSFXJR stub, an ELF program, then the archive.
    path = _FIXTURES / "sfx_junior"
    info = detect_format(path)
    assert info.format == ARJ
    assert info.payload_offset == 23_104
    for fmt in (None, ARJ):
        with open_archive(path, format=fmt) as reader:
            (member,) = reader.members()
            data = reader.read(member)
            assert not reader.diagnostics.retained
        assert member.name == "small.txt"
        assert hashlib.sha256(data).hexdigest() == _CONTENTS["small.txt"][1]


def _decoys() -> bytes:
    # Stub code with the two magic bytes in it, as any stub has: once bare, once with
    # a size the header allows but no CRC to match, once with the main header's bytes
    # behind a CRC that fails, once as a main header that holds but whose extended
    # header fails its CRC, and once as a whole member header, whose CRC holds but whose
    # file type is not the main header's.
    main = _header(b"test.arj", file_type=2)
    broken = main[:-8] + bytes([main[-8] ^ 1]) + main[-7:]
    extended = _header(b"test.arj", file_type=2, extended=(b"\0\0note",))
    extended = extended[:-3] + bytes([extended[-3] ^ 1]) + extended[-2:]
    member = _header(b"x", file_type=0)
    return (
        b"\x60\xea\x90\x90"
        + (b"\x60\xea\x40\x00" + bytes(64))
        + (broken + extended + member)
    )


# Stubs: a DOS program (``MZ`` with no PE header, as ARJ's own DOS modules are), a PE,
# an ELF, and bytes with no executable cue, which detection scans last.
_STUBS = {
    "dos": b"MZ" + bytes(0x3E) + _decoys() + bytes(range(256)) * 4,
    "pe": pe_file(0x1000, payload=_decoys()),
    "elf": elf_file(0x1000, payload=_decoys()),
    "none": b"\xe9\x10\x02" + _decoys() + bytes(range(256)) * 4,
}


@pytest.mark.parametrize("stub", sorted(_STUBS))
@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
def test_an_archive_behind_a_stub(stub: str, forced: bool) -> None:
    head = _STUBS[stub]
    data = head + _archive((b"a.txt", b"alpha"))
    if not forced:
        info = detect_format(io.BytesIO(data))
        assert info.format == ARJ
        assert info.payload_offset == len(head)
    fmt = ARJ if forced else None
    with open_archive(io.BytesIO(data), format=fmt) as reader:
        assert {m.name: reader.read(m) for m in reader.members()} == {"a.txt": b"alpha"}
        assert not reader.diagnostics.retained


def test_a_forced_open_of_a_file_with_no_archive_is_corruption() -> None:
    with pytest.raises(CorruptionError, match="Not an ARJ archive"):
        open_archive(io.BytesIO(b"MZ" + bytes(512)), format=ARJ)
    # With only decoys, the scan falls back to the first, as the RAR and 7z scans do,
    # and the error names what is wrong there.
    with pytest.raises(CorruptionError, match="ARJ header"):
        open_archive(io.BytesIO(b"MZ" + _decoys() + bytes(512)), format=ARJ)


def test_a_stub_cut_inside_the_main_header_is_truncated() -> None:
    main = _header(b"test.arj", file_type=2)
    data = b"MZ" + bytes(0x3E) + main[:20]
    with pytest.raises(TruncatedError):
        open_archive(io.BytesIO(data), format=ARJ)


def _secured(envelope: bytes, *, at_end: bool = True, stub: bytes = b"") -> bytes:
    """An archive with an ARJ-SECURITY envelope after its end header, as a registered
    ARJ writes one: the main header's flag, the envelope's start in its size field and
    its length in its mode field.

    The size field counts from the main header and the CRC field holds the same
    position counted from the start of the file, ``stub`` included: ARJ 2.41a's own
    self-extracting ``arj241a.exe`` has 206 777 and 223 736 there, with its main
    header at byte 16 959."""
    member = _header(b"a.txt", file_type=0, stored=5, size=5, crc=zlib.crc32(b"alpha"))
    plain_main = _header(b"test.arj", file_type=2)
    end = len(plain_main) + len(member) + 5 + 4
    main = _header(
        b"test.arj",
        file_type=2,
        flags=0x40,
        size=end if at_end else end + 1,
        crc=len(stub) + end,
        mode=len(envelope),
    )
    return stub + main + member + b"alpha" + b"\x60\xea\0\0" + envelope


def test_a_security_envelope_after_the_end_header_is_not_trailing_data() -> None:
    data = _secured(bytes(8) + b"\xa5\x63" * 56)
    with open_archive(io.BytesIO(data)) as reader:
        assert [m.name for m in reader.members()] == ["a.txt"]
        assert not reader.diagnostics.retained


@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
def test_a_security_envelope_behind_a_stub_is_not_trailing_data(forced: bool) -> None:
    # Behind a stub, the size field still counts from the main header, and only the
    # CRC field counts from the start of the file.
    data = _secured(b"\xa5" * 120, stub=_STUBS["dos"])
    fmt = ARJ if forced else None
    with open_archive(io.BytesIO(data), format=fmt) as reader:
        assert [m.name for m in reader.members()] == ["a.txt"]
        assert not reader.diagnostics.retained


def test_data_after_a_security_envelope_is_reported() -> None:
    data = _secured(b"\xa5" * 16) + b"more"
    with open_archive(io.BytesIO(data)) as reader:
        reader.members()
        (diagnostic,) = reader.diagnostics.retained
    assert diagnostic.code is DiagnosticCode.ARCHIVE_TRAILING_DATA


def test_an_envelope_the_main_header_does_not_place_there_is_trailing_data() -> None:
    data = _secured(b"\xa5" * 16, at_end=False)
    with open_archive(io.BytesIO(data)) as reader:
        reader.members()
        (diagnostic,) = reader.diagnostics.retained
    assert diagnostic.code is DiagnosticCode.ARCHIVE_TRAILING_DATA


def _offset_in(exc: pytest.ExceptionInfo[BaseException]) -> int:
    match = re.search(r"at offset (\d+)", str(exc.value))
    assert match is not None, str(exc.value)
    return int(match.group(1))


@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
def test_an_error_behind_a_stub_names_the_offset_in_the_file(forced: bool) -> None:
    # The reader sees the archive alone, from its main header; a person reads the
    # file from its first byte, stub included, so the message counts from there.
    head = _STUBS["pe"]
    cut = _archive((b"a.txt", b"alpha"))[:-6]
    with pytest.raises(TruncatedError) as plain:
        open_archive(io.BytesIO(cut)).members()
    fmt = ARJ if forced else None
    with pytest.raises(TruncatedError) as behind:
        open_archive(io.BytesIO(head + cut), format=fmt).members()
    assert _offset_in(behind) == _offset_in(plain) + len(head)


def test_a_damaged_header_behind_decoys_is_named_where_it_is_in_the_file() -> None:
    # The scan falls back to the first candidate, the bare magic right after ``MZ``.
    with pytest.raises(CorruptionError) as exc:
        open_archive(io.BytesIO(b"MZ" + _decoys() + bytes(512)), format=ARJ)
    assert _offset_in(exc) == 2
