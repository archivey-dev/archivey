"""An ARJ member header that fails its CRC-32 no longer ends the listing.

The walk reads the damaged header from its fields and follows its stored size, as the
LHA, TAR and RAR walks do (``test_lha_damaged_header_resume.py``). It goes on
when what is there is a header that passes its own checks, or the end header. The
damaged member is listed, each read of it reports ``MEMBER_HEADER_DAMAGED``, and the
pass still ends in ``CorruptionError``.
"""

from __future__ import annotations

import io
import struct
import zlib
from pathlib import Path

import pytest
from archivey_legacy_formats import ARJ

from archivey import (
    ArchiveyConfig,
    DiagnosticPolicy,
    MemberType,
    open_archive,
)
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import CorruptionError, DiagnosticRaisedError, TruncatedError
from archivey.formats import MemberHeaderDamageContext
from tests.arj_util import archive as _archive, header as _header
from tests.streams_util import ShortReadBytesIO

_FIXTURES = Path(__file__).parents[3] / "tests" / "fixtures" / "external" / "arj_310"
_END_HEADER = b"\x60\xea\0\0"
_DATA = [b"first member\n" * 30, b"second member\n" * 40, b"third member\n" * 50]
_NAMES = ["a.txt", "b.txt", "c.txt"]
# Where a header's fields sit, from its ``60 EA``: 4 bytes of magic and size first.
_TIME = 4 + 8
_STORED = 4 + 12
_NAME = 4 + 30


def _build() -> tuple[bytes, list[int]]:
    """An archive of three stored members, and where each member's header starts."""
    data = _archive(*((n.encode(), d) for n, d in zip(_NAMES, _DATA, strict=True)))
    offsets, at = [], 0
    for _ in _NAMES:
        at = data.index(b"\x60\xea", at + 2)
        offsets.append(at)
    return data, offsets


def _flip(data: bytes, at: int) -> bytes:
    raw = bytearray(data)
    raw[at] ^= 0x01
    return bytes(raw)


def _open(raw: bytes, **kwargs: object):  # type: ignore[no-untyped-def]
    return open_archive(io.BytesIO(raw), format=ARJ, **kwargs)  # type: ignore[arg-type]


def _damage_codes(reader: object) -> list[MemberHeaderDamageContext]:
    found = []
    for diagnostic in reader.diagnostics.retained:  # type: ignore[attr-defined]
        if diagnostic.code is DiagnosticCode.MEMBER_HEADER_DAMAGED:
            assert isinstance(diagnostic.context, MemberHeaderDamageContext)
            found.append(diagnostic.context)
    return found


@pytest.mark.parametrize("which", [0, 1, 2])
def test_a_damaged_header_is_followed_and_its_member_listed(which: int) -> None:
    data, offsets = _build()
    damaged = _flip(data, offsets[which] + _TIME)
    with _open(damaged) as reader:
        report = reader.members_report()
        assert [m.name for m in report.members] == _NAMES
        assert type(report.error) is CorruptionError
        assert f"offset {offsets[which]} fails its CRC" in str(report.error)
        assert "went on" in str(report.error)
        # Listing reports nothing; only a read of the damaged member does.
        assert _damage_codes(reader) == []
        for index, member in enumerate(report.members):
            assert reader.read(member) == _DATA[index]
            assert len(_damage_codes(reader)) == (1 if index >= which else 0)
        (context,) = _damage_codes(reader)
    assert context.member_name == _NAMES[which]
    assert context.header_offset == offsets[which]
    assert context.volume_index is None
    assert context.format == "ARJ"


def test_a_real_archive_lists_every_member() -> None:
    data = (_FIXTURES / "method1.arj").read_bytes()
    with open_archive(io.BytesIO(data)) as reader:
        names = [m.name for m in reader.members()]
        contents = [reader.read(m) for m in reader.members() if m.is_file]
    first = data.index(b"\x60\xea", 2)
    with _open(_flip(data, first + _TIME)) as reader:
        report = reader.members_report()
        assert [m.name for m in report.members] == names
        assert [reader.read(m) for m in report.members if m.is_file] == contents
        assert isinstance(report.error, CorruptionError)


def test_a_damaged_extended_header_is_followed() -> None:
    """The extended headers have a CRC-32 each; one that fails damages its header."""
    # Flags, then the kind (2, a symlink) with the length of its target.
    target = bytes([0, 2 << 5 | 5]) + b"a.txt"
    link = _header(b"link", file_type=6, extended=(b"U" + target,))
    main = _header(b"t.arj", file_type=2)
    after = _header(b"after", file_type=0)
    raw = main + link + after + _END_HEADER
    damaged = raw.replace(b"a.txt", b"b.txt")
    with _open(damaged) as reader:
        report = reader.members_report()
        assert [m.name for m in report.members] == ["link", "after"]
        assert report.members[0].link_target == "b.txt"
        assert isinstance(report.error, CorruptionError)
        assert "extended header" in str(report.error)


def test_a_damaged_extended_header_that_no_longer_parses_is_followed() -> None:
    """A target length past the extended header's end: the member loses its special
    type, and the listing goes on."""
    extended = b"U\0" + bytes([2 << 5 | 5]) + b"a.txt"
    raw = (
        _header(b"t.arj", file_type=2)
        + _header(b"link", file_type=6, extended=(extended,))
        + _header(b"after", file_type=0)
        + _END_HEADER
    )
    damaged = raw.replace(extended, b"U\0" + bytes([2 << 5 | 9]) + b"a.txt")
    with _open(damaged) as reader:
        report = reader.members_report()
        assert [m.name for m in report.members] == ["link", "after"]
        assert report.members[0].type is MemberType.OTHER
        assert isinstance(report.error, CorruptionError)


def test_two_damaged_headers_apart_are_both_followed() -> None:
    data, offsets = _build()
    damaged = _flip(_flip(data, offsets[0] + _TIME), offsets[2] + _TIME)
    with _open(damaged) as reader:
        report = reader.members_report()
        assert [m.name for m in report.members] == _NAMES
        assert f"offset {offsets[0]} fails" in str(report.error)


def test_two_damaged_headers_in_a_row_end_the_listing() -> None:
    """Nothing confirms the first one's size."""
    data, offsets = _build()
    damaged = _flip(_flip(data, offsets[1] + _TIME), offsets[2] + _TIME)
    with _open(damaged) as reader:
        report = reader.members_report()
        assert [m.name for m in report.members] == _NAMES[:1]
        assert f"offset {offsets[1]} fails its CRC" in str(report.error)


@pytest.mark.parametrize("wrap", [io.BytesIO, ShortReadBytesIO])
@pytest.mark.parametrize("stored", [3, 10_000_000], ids=["inside", "past the end"])
def test_a_damaged_size_ends_the_listing(stored: int, wrap: type) -> None:
    data, offsets = _build()
    raw = bytearray(data)
    struct.pack_into("<I", raw, offsets[1] + _STORED, stored)
    with open_archive(wrap(bytes(raw)), format=ARJ) as reader:
        report = reader.members_report()
        assert [m.name for m in report.members] == _NAMES[:1]
        assert type(report.error) is CorruptionError
        assert "went on" not in str(report.error)


def test_a_damaged_header_at_the_end_of_the_file_ends_the_listing() -> None:
    """With no end header after it, nothing confirms the last member's size."""
    data, offsets = _build()
    cut = _flip(data, offsets[2] + _TIME)[: -len(_END_HEADER)]
    with _open(cut) as reader:
        report = reader.members_report()
        assert [m.name for m in report.members] == _NAMES[:2]
        assert type(report.error) is CorruptionError


def test_a_damaged_name_is_listed_as_its_bytes_hold_it() -> None:
    data, offsets = _build()
    with _open(_flip(data, offsets[1] + _NAME)) as reader:
        report = reader.members_report()
    assert [m.name for m in report.members] == ["a.txt", "c.txt", "c.txt"]


def test_strict_refuses_the_damaged_member_only() -> None:
    data, offsets = _build()
    strict = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with _open(_flip(data, offsets[1] + _TIME), config=strict) as reader:
        members = reader.members_report().members
        assert reader.read(members[0]) == _DATA[0]
        with pytest.raises(DiagnosticRaisedError):
            reader.read(members[1])
        assert reader.read(members[2]) == _DATA[2]


def test_extract_all_writes_every_member_then_raises(tmp_path: Path) -> None:
    data, offsets = _build()
    with (
        _open(_flip(data, offsets[1] + _TIME)) as reader,
        pytest.raises(CorruptionError, match="went on"),
    ):
        reader.extract_all(tmp_path)
    for name, content in zip(_NAMES, _DATA, strict=True):
        assert (tmp_path / name).read_bytes() == content


def test_a_damaged_main_header_is_refused_at_open() -> None:
    data, _ = _build()
    with pytest.raises(CorruptionError, match="fails its CRC"):
        _open(_flip(data, _TIME))


def _volumes() -> tuple[list[io.BytesIO], list[bytes]]:
    first, second = b"one " * 50, b"two " * 50
    parts = []
    for number, (data, flags) in enumerate([(first, 0x04), (second, 0x08)]):
        main = _header(
            b"set.arj" if number == 0 else b"set.a01",
            file_type=2,
            flags=0x04 if number == 0 else 0,
        )
        parts.append(
            main
            + _header(
                b"split.txt",
                file_type=0,
                flags=flags,
                stored=len(data),
                size=len(data),
                crc=zlib.crc32(data),
                part_start=0 if number == 0 else len(first),
            )
            + data
            + _END_HEADER
        )
    return [io.BytesIO(p) for p in parts], [first, second]


@pytest.mark.parametrize("volume", [0, 1])
def test_a_damaged_header_of_a_split_members_part(volume: int) -> None:
    """The parts are joined and read whole, and the read says one header is damaged."""
    streams, data = _volumes()
    raw = streams[volume].getvalue()
    at = raw.index(b"\x60\xea", 2)
    streams[volume] = io.BytesIO(_flip(raw, at + _TIME))
    with open_archive(streams) as reader:
        report = reader.members_report()
        (member,) = report.members
        assert type(report.error) is CorruptionError
        assert "went on" in str(report.error)
        assert reader.read(member) == b"".join(data)
        (context,) = _damage_codes(reader)
        # The offset is in the volume's own file.
        assert (context.volume_index, context.header_offset) == (volume, at)


def test_a_missing_volume_outranks_a_damaged_header() -> None:
    """The caller can get the missing volume, so the error stays ``TruncatedError``; it
    names the damage too."""
    streams, _ = _volumes()
    raw = streams[0].getvalue()
    at = raw.index(b"\x60\xea", 2)
    with open_archive(io.BytesIO(_flip(raw, at + _TIME))) as reader:
        report = reader.members_report()
    assert isinstance(report.error, TruncatedError)
    assert "fails its CRC" in str(report.error)
    assert "missing" in str(report.error)
