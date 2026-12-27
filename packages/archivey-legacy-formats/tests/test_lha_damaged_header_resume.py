"""An LHA member header that fails its checksum no longer ends the listing.

The walk reads the damaged header from its fields and follows its stored size, as the
TAR and RAR walks do (``tests/test_tar_damaged_header_resume.py``). It goes on when
what is there is a header that passes its own check, or the end byte with only padding
after it. The damaged member is listed, each read of it reports
``MEMBER_HEADER_DAMAGED``, and the pass still ends in ``CorruptionError``.
"""

from __future__ import annotations

import io
import struct
from pathlib import Path

import pytest
from archivey_legacy_formats import LHA

from archivey import ArchiveyConfig, DiagnosticPolicy, open_archive
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import CorruptionError, DiagnosticRaisedError
from archivey.formats import MemberHeaderDamageContext
from tests.lha_util import Member, archive, member_bytes

_DATA = [b"first member\n" * 30, b"second member\n" * 40, b"third member\n" * 50]
_NAMES = ["a.txt", "b.txt", "c.txt"]
# Byte 15 is the DOS time (levels 0 and 1) or the Unix mtime (levels 2 and 3): a
# change there leaves the layout whole and fails only the header's own check.
_TIME_BYTE = 15


def _build(level: int, method: str = "-lh5-") -> tuple[bytes, list[int]]:
    members = [
        Member(name.encode(), data, method=method, level=level)
        for name, data in zip(_NAMES, _DATA, strict=True)
    ]
    offsets = []
    at = 0
    for member in members:
        offsets.append(at)
        at += len(member_bytes(member))
    return archive(members), offsets


def _flip(data: bytes, at: int) -> bytes:
    raw = bytearray(data)
    raw[at] ^= 0x01
    return bytes(raw)


def _open(raw: bytes, **kwargs: object):  # type: ignore[no-untyped-def]
    return open_archive(io.BytesIO(raw), format=LHA, **kwargs)  # type: ignore[arg-type]


def _damage_codes(reader: object) -> list[MemberHeaderDamageContext]:
    found = []
    for diagnostic in reader.diagnostics.retained:  # type: ignore[attr-defined]
        if diagnostic.code is DiagnosticCode.MEMBER_HEADER_DAMAGED:
            assert isinstance(diagnostic.context, MemberHeaderDamageContext)
            found.append(diagnostic.context)
    return found


@pytest.mark.parametrize("level", [0, 1, 2, 3])
@pytest.mark.parametrize("which", [0, 1, 2])
def test_a_damaged_header_is_followed_and_its_member_listed(
    level: int, which: int
) -> None:
    data, offsets = _build(level)
    damaged = _flip(data, offsets[which] + _TIME_BYTE)
    with _open(damaged) as reader:
        report = reader.members_report()
        assert [m.name for m in report.members] == _NAMES
        assert isinstance(report.error, CorruptionError)
        assert f"offset {offsets[which]}" in str(report.error)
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
    assert context.format == "LHA"


def test_each_read_of_the_damaged_member_reports_it() -> None:
    data, offsets = _build(2)
    damaged = _flip(data, offsets[1] + _TIME_BYTE)
    with _open(damaged) as reader:
        member = reader.members_report().members[1]
        reader.read(member)
        with reader.open(member) as stream:
            assert stream.read() == _DATA[1]
        assert len(_damage_codes(reader)) == 2


def test_a_damaged_name_is_listed_as_its_bytes_hold_it() -> None:
    data, offsets = _build(1)
    damaged = _flip(data, offsets[1] + 22)  # the name's first byte: "b" -> "c"
    with _open(damaged) as reader:
        report = reader.members_report()
    assert [m.name for m in report.members] == ["a.txt", "c.txt", "c.txt"]


def test_strict_refuses_the_damaged_member_only() -> None:
    data, offsets = _build(2)
    damaged = _flip(data, offsets[1] + _TIME_BYTE)
    strict = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with _open(damaged, config=strict) as reader:
        members = reader.members_report().members
        assert reader.read(members[0]) == _DATA[0]
        with pytest.raises(DiagnosticRaisedError):
            reader.read(members[1])
        assert reader.read(members[2]) == _DATA[2]


def test_extract_all_writes_every_member_then_raises(tmp_path: Path) -> None:
    data, offsets = _build(2)
    damaged = _flip(data, offsets[1] + _TIME_BYTE)
    with _open(damaged) as reader, pytest.raises(CorruptionError, match="went on"):
        reader.extract_all(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == _NAMES


def test_a_wrong_size_in_a_damaged_header_stops_the_walk_there() -> None:
    """A size that does not point at a header that checks, nor at the end, says the
    damage reached the layout: the walk stops at the damaged header, as before."""
    data, offsets = _build(1)
    raw = bytearray(data)
    stored = struct.unpack_from("<I", raw, offsets[1] + 7)[0]
    struct.pack_into("<I", raw, offsets[1] + 7, stored - 3)  # the sum fails too
    with _open(bytes(raw)) as reader:
        report = reader.members_report()
    assert [m.name for m in report.members] == ["a.txt"]
    assert isinstance(report.error, CorruptionError)
    assert "fails its checksum" in str(report.error)
    assert "went on" not in str(report.error)


def test_two_damaged_headers_both_list_and_the_error_names_the_first() -> None:
    data, offsets = _build(2)
    damaged = _flip(_flip(data, offsets[0] + _TIME_BYTE), offsets[2] + _TIME_BYTE)
    with _open(damaged) as reader:
        report = reader.members_report()
        assert [m.name for m in report.members] == _NAMES
        for member in report.members:
            reader.read(member)
        offsets_seen = [c.header_offset for c in _damage_codes(reader)]
    assert offsets_seen == [offsets[0], offsets[2]]
    assert f"offset {offsets[0]}" in str(report.error)


def test_a_damaged_last_header_needs_only_padding_after_the_end_byte() -> None:
    data, offsets = _build(2)
    damaged = _flip(data, offsets[2] + _TIME_BYTE)
    with _open(damaged + b"junk") as reader:
        report = reader.members_report()
    # Data after the end byte does not confirm the size: the walk stops at the header.
    assert [m.name for m in report.members] == _NAMES[:2]
    assert isinstance(report.error, CorruptionError)


def test_a_damaged_header_whose_size_runs_past_the_file_is_damage_not_a_cut() -> None:
    """The size is the damaged header's own field, so a size past the end says the
    damage, not a cut file: fetching the file again would not help (DR-4)."""
    data, offsets = _build(1)
    raw = bytearray(data)
    stored = struct.unpack_from("<I", raw, offsets[2] + 7)[0]
    struct.pack_into("<I", raw, offsets[2] + 7, stored + 100_000)  # the sum fails too
    with _open(bytes(raw)) as reader:
        report = reader.members_report()
    assert [m.name for m in report.members] == _NAMES[:2]
    assert type(report.error) is CorruptionError
    assert "fails its checksum" in str(report.error)


def test_padding_past_the_tail_scan_does_not_confirm_a_damaged_last_header() -> None:
    data, offsets = _build(2)
    damaged = _flip(data, offsets[2] + _TIME_BYTE)
    with _open(damaged + b"\0" * 70_000) as reader:
        report = reader.members_report()
    assert [m.name for m in report.members] == _NAMES[:2]
    assert "went on" not in str(report.error)


def test_a_damaged_header_after_a_damaged_header_does_not_confirm_it() -> None:
    """Only a header that passes its own check confirms a size: two damaged headers in
    a row stop the walk at the first."""
    data, offsets = _build(2)
    damaged = _flip(_flip(data, offsets[0] + _TIME_BYTE), offsets[1] + _TIME_BYTE)
    with _open(damaged) as reader:
        report = reader.members_report()
    assert list(report.members) == []
    assert f"offset {offsets[0]}" in str(report.error)
    assert "went on" not in str(report.error)
