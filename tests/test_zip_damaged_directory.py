"""A ZIP whose directory or end records are missing or damaged: which members are
listed, from the directory or from their local headers, the error the listing ends on,
and what still reads and extracts (``dev-docs/formats/zip.md``)."""

from __future__ import annotations

import contextlib
import io
import struct
import zipfile
import zlib
from collections.abc import Iterator
from pathlib import Path

import pytest

import archivey
from archivey.config import ArchiveyConfig, ListingLimits
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import ArchiveyError, CorruptionError, ResourceLimitError
from archivey.internal.backends.zip.reader import ZipReader
from archivey.types import ArchiveMember, HashAlgorithm
from tests.zip_descriptors import NonSeekableSink


def _members_zip(*, bit3: bool) -> bytes:
    """Three deflated members, sized when written to a file, bit 3 when written to a
    sink that cannot seek."""
    out: io.BytesIO | NonSeekableSink = NonSeekableSink() if bit3 else io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for n in range(3):
            zf.writestr(f"m{n}.txt", bytes(range(256)) * (n + 2))
    return bytes(out.getvalue())


def _no_end_record_params() -> Iterator[pytest.ParameterSet]:
    """A ZIP cut at each kind of place before its end record, or with bytes that are
    no ZIP record where the directory or the end record should be, and how many of
    its members read whole: a bit-3 member followed by junk is not one, as nothing
    says where it ends."""
    for kind, data in (
        ("sized", _members_zip(bit3=False)),
        ("bit3", _members_zip(bit3=True)),
    ):
        directory = data.index(b"PK\x01\x02")
        second = data.index(b"PK\x03\x04", 4)
        end = data.rindex(b"PK\x05\x06")
        shapes = {
            "before-the-directory": data[:directory],
            "inside-the-directory": data[: directory + 30],
            "before-the-end-record": data[:end],
            "inside-a-local-header": data[: second + 10],
            "inside-a-member": data[: second + 60],
            "junk-after-the-members": data[:directory] + b"junk" * 16,
            "junk-after-the-directory": data[:end] + b"junk" * 16,
            "junk-past-the-search-window": data[:directory] + b"\x01" * (1 << 20),
        }
        for shape, cut in shapes.items():
            whole = 1 if shape.startswith("inside-a-") else 3
            if kind == "bit3" and shape in (
                "junk-after-the-members",
                "junk-past-the-search-window",
            ):
                whole = 2
            yield pytest.param(cut, whole, id=f"{kind}-{shape}")


def _report(data: bytes) -> tuple[list[ArchiveMember], ArchiveyError | None]:
    with archivey.open_archive(io.BytesIO(data)) as reader:
        report = reader.members_report()
    return list(report.members), report.error


def _written(data: bytes, dest: Path) -> dict[str, bytes]:
    """What an extraction that goes on past problems writes, by path."""
    with (
        archivey.open_archive(io.BytesIO(data)) as reader,
        contextlib.suppress(ArchiveyError),
    ):
        reader.extract_all(dest, on_problem="continue")
    return {
        path.relative_to(dest).as_posix(): path.read_bytes()
        for path in dest.rglob("*")
        if path.is_file()
    }


def _member_data(n: int) -> bytes:
    """What member ``m{n}.txt`` of :func:`_members_zip` holds."""
    return bytes(range(256)) * (n + 2)


@pytest.mark.parametrize(("data", "whole"), list(_no_end_record_params()))
def test_a_zip_with_no_end_record_lists_what_its_local_headers_hold(
    data: bytes, whole: int, tmp_path: Path
) -> None:
    """The members its local headers hold are listed, then the error the walk met is
    raised; each member before it reads, and extracts."""
    members, error = _report(data)
    assert [m.name for m in members][:whole] == [f"m{n}.txt" for n in range(whole)]
    assert error is not None
    if whole == 2:
        assert "member #2" in str(error)
    assert _written(data, tmp_path) == {
        f"m{n}.txt": _member_data(n) for n in range(whole)
    }


def _lying_descriptor(field: str, value: int) -> bytes:
    """One bit-3 deflated member with 8-byte descriptor sizes, its descriptor's
    ``field`` (``"size"`` or ``"crc"``) set to ``value``, cut inside the directory."""
    out = NonSeekableSink()
    with (
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf,
        zf.open("a.txt", "w", force_zip64=True) as member,
    ):
        member.write(b"hello world")
    data = bytearray(out.getvalue())
    at = data.index(b"PK\x07\x08")
    if field == "size":
        struct.pack_into("<Q", data, at + 16, value)
    else:
        struct.pack_into("<L", data, at + 4, value)
    return bytes(data[: data.index(b"PK\x01\x02") + 30])


@pytest.mark.parametrize(
    ("field", "value"),
    [("size", 2**62), ("size", 2**64 - 1), ("crc", 0xDEADBEEF)],
)
def test_a_descriptor_that_lies_is_listed_as_it_states_and_refuses_the_data(
    field: str, value: int, tmp_path: Path
) -> None:
    """Nothing is decoded at open, so a deflated bit-3 member's size and CRC32 are
    listed as its descriptor states them, as a directory's are. The data is refused,
    the cut raised, and nothing written."""
    data = _lying_descriptor(field, value)
    with archivey.open_archive(io.BytesIO(data)) as reader:
        report = reader.members_report()
        (member,) = report.members
        with pytest.raises(ArchiveyError):
            reader.read(member)
    stated_crc = value if field == "crc" else zlib.crc32(b"hello world")
    assert (member.size, member.hashes) == (
        value if field == "size" else 11,
        {HashAlgorithm.CRC32: struct.pack(">I", stated_crc)},
    )
    assert report.error is not None
    assert _written(data, tmp_path) == {}


def _stream_past_the_limit(data: bytes) -> tuple[list[str], object]:
    config = ArchiveyConfig(listing_limits=ListingLimits(max_members=2))
    yielded = []
    with archivey.open_archive(
        io.BytesIO(data), streaming=True, config=config
    ) as reader:
        with pytest.raises(ResourceLimitError):
            for member, stream in reader.stream_members():
                assert stream is not None
                stream.read()
                yielded.append(member.name)
        return yielded, reader.members_report_if_available()


@pytest.mark.parametrize("bit3", [False, True], ids=["sized", "bit3"])
def test_a_zip_with_no_end_record_streams_to_the_limit(bit3: bool) -> None:
    """Streamed, the members before ``max_members`` come out and then it is raised;
    there is no report to give without a scan."""
    data = _members_zip(bit3=bit3)
    data = data[: data.index(b"PK\x01\x02")]
    assert _stream_past_the_limit(data) == (["m0.txt", "m1.txt"], None)


def test_a_whole_zip_streamed_past_its_directory_limit_has_no_report_to_peek() -> None:
    """The same rule one case over: a ZIP whose directory crosses ``max_members``.
    Its end record declares one entry, so the open does not refuse the count before
    the directory is walked."""
    data = bytearray(_members_zip(bit3=False))
    end = data.rindex(b"PK\x05\x06")
    struct.pack_into("<HH", data, end + 8, 1, 1)
    assert _stream_past_the_limit(bytes(data)) == (["m0.txt", "m1.txt"], None)


def _with_zip64_records(data: bytes, *, saturated: bool, damage: str) -> bytes:
    """``data`` with ZIP64 end records added before its classic one, damaged:
    ``"record"`` (no ZIP64 signature where the locator points), ``"locator"`` (the
    locator names an offset past itself), ``"into-members"`` (it names offset 5),
    ``"lone-locator"`` (no record, the locator naming offset 5, so the directory ends
    at the locator) or ``"no-directory"`` (``"record"`` with the classic record's
    directory size one byte longer than the directory, so no place it names starts at
    a central header and the classic record cannot stand in). ``saturated`` puts the
    ZIP64 sentinel in the count, size and offset fields of the classic record, so only
    the ZIP64 record holds them."""
    eocd = data.rindex(b"PK\x05\x06")
    _sig, _disk, _cd_disk, _here, entries, cd_size, cd_offset, _comment = struct.unpack(
        "<4s4H2LH", data[eocd : eocd + 22]
    )
    record = struct.pack(
        "<4sQ2H2L4Q",
        b"PK\x06\x06",
        44,
        45,
        45,
        0,
        0,
        entries,
        entries,
        cd_size,
        cd_offset,
    )
    record_at = {"locator": 1 << 40, "into-members": 5, "lone-locator": 5}.get(
        damage, eocd
    )
    if damage in ("record", "no-directory"):
        record = b"XXXX" + record[4:]
    if damage == "lone-locator":
        record = b""
    locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, record_at, 1)
    classic = bytearray(data[eocd:])
    if damage == "no-directory":
        struct.pack_into("<L", classic, 12, cd_size + 1)
    if saturated:
        struct.pack_into(
            "<4HLL", classic, 4, 0, 0, 0xFFFF, 0xFFFF, 2**32 - 1, 2**32 - 1
        )
    return data[:eocd] + record + locator + bytes(classic)


def _damaged_zip64_params() -> Iterator[pytest.ParameterSet]:
    for kind, bit3 in (("sized", False), ("bit3", True)):
        for saturated in (False, True):
            for damage in (
                "record",
                "locator",
                "into-members",
                "lone-locator",
                "no-directory",
            ):
                if saturated and damage not in ("record", "locator"):
                    continue
                data = _with_zip64_records(
                    _members_zip(bit3=bit3), saturated=saturated, damage=damage
                )
                label = "saturated" if saturated else "classic"
                raised = "ZIP64" if saturated or damage == "no-directory" else None
                yield pytest.param(data, raised, id=f"{kind}-{label}-{damage}")
        # A directory that would start before the file: no ZIP64 records at all.
        data = bytearray(_members_zip(bit3=bit3))
        struct.pack_into("<I", data, data.rindex(b"PK\x05\x06") + 12, 0x7FFF_FFF0)
        yield pytest.param(
            bytes(data), "Bad offset for central directory", id=f"{kind}-bad-offset"
        )


@pytest.mark.parametrize(("data", "raised"), list(_damaged_zip64_params()))
def test_damaged_end_records(data: bytes, raised: str | None, tmp_path: Path) -> None:
    """A classic end record that needs none of the ZIP64 fields stands in for them,
    reported; end records that cannot be used (a saturated classic record, no place
    that fits the directory's end, a directory before the file's start) list the
    members the local headers hold, then raise."""
    members, error = _report(data)
    assert len(members) == 3
    if raised is not None:
        assert error is not None and raised in str(error)
    else:
        assert error is None
        with archivey.open_archive(io.BytesIO(data)) as reader:
            counts = reader.members_report().diagnostics.counts
        assert DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING in counts
    assert _written(data, tmp_path) == {f"m{n}.txt": _member_data(n) for n in range(3)}


def _with_modes(*, bit3: bool) -> bytes:
    """Three members whose directory entries give mode 0o751, which their local
    headers cannot hold."""
    out: io.BytesIO | NonSeekableSink = NonSeekableSink() if bit3 else io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for n in range(3):
            info = zipfile.ZipInfo(f"m{n}.txt", (2020, 1, 1, 0, 0, 0))
            info.external_attr = 0o751 << 16
            info.create_system = 3
            zf.writestr(info, bytes(range(256)) * (n + 2))
    return bytes(out.getvalue())


def _damaged_directory_params() -> Iterator[pytest.ParameterSet]:
    for kind, bit3 in (("sized", False), ("bit3", True)):
        data = bytearray(_with_modes(bit3=bit3))
        first = data.index(b"PK\x01\x02")
        second = data.index(b"PK\x01\x02", first + 4)
        data[second : second + 4] = b"XXXX"
        yield pytest.param(bytes(data), id=f"{kind}-second-entry")


@pytest.mark.parametrize("data", list(_damaged_directory_params()))
def test_a_damaged_directory_lists_the_rest_from_the_local_headers(
    data: bytes, tmp_path: Path
) -> None:
    """An unreadable directory entry: the entries before it list from the directory
    (its mode with them), the members after it from their local headers, then the
    damage is raised."""
    members, error = _report(data)
    assert [(m.name, m.mode) for m in members] == [
        ("m0.txt", 0o751),
        ("m1.txt", None),
        ("m2.txt", None),
    ]
    assert error is not None and "Bad magic number for central directory" in str(error)
    assert _written(data, tmp_path) == {f"m{n}.txt": _member_data(n) for n in range(3)}


def _length_overrun_params() -> Iterator[pytest.ParameterSet]:
    for kind, bit3 in (("sized", False), ("bit3", True)):
        base = _with_modes(bit3=bit3)
        first = base.index(b"PK\x01\x02")
        second = base.index(b"PK\x01\x02", first + 4)
        for at, field in ((28, "name"), (30, "extra"), (32, "comment")):
            for grow, how in ((second - first, "swallows-next"), (0x8000, "past-end")):
                data = bytearray(base)
                old = struct.unpack_from("<H", data, first + at)[0]
                struct.pack_into("<H", data, first + at, old + grow)
                yield pytest.param(bytes(data), id=f"{kind}-{field}-{how}")
        data = bytearray(base)
        struct.pack_into("<H", data, first + 28, 4)  # "m0.txt" listed as "m0.t"
        yield pytest.param(bytes(data), id=f"{kind}-name-shortened")
        # The swallow leaves the count agreeing with the entries that remain.
        data = bytearray(base)
        struct.pack_into("<H", data, first + 28, 6 + second - first)
        eocd = data.rindex(b"PK\x05\x06")
        struct.pack_into("<HH", data, eocd + 8, 2, 2)
        yield pytest.param(bytes(data), id=f"{kind}-name-swallows-next-count-agrees")


@pytest.mark.parametrize("data", list(_length_overrun_params()))
def test_a_damaged_length_lists_every_member(data: bytes, tmp_path: Path) -> None:
    """The first entry's name, extra or comment length grown past the next entry or
    past the directory's end, or its name length cut short. Cutting the field listed
    a member named ``m0.txtPK\\x01\\x02...`` (or ``m0.t``) and lost the entries
    it swallowed, with only a count warning. Every member is listed under its local
    header's name, then the damage raised."""
    members, error = _report(data)
    assert [m.name for m in members] == ["m0.txt", "m1.txt", "m2.txt"]
    assert type(error) is CorruptionError
    assert _written(data, tmp_path) == {f"m{n}.txt": _member_data(n) for n in range(3)}


@pytest.mark.parametrize("bit3", [False, True], ids=["sized", "bit3"])
def test_a_signature_in_a_name_with_a_wrong_count_loses_no_member(bit3: bool) -> None:
    """A name holding ``PK\\x01\\x02`` in a directory whose end record declares one
    entry too many: nothing was swallowed, so both members list with the
    directory's mode and the count is reported, as for any other wrong count."""
    out: io.BytesIO | NonSeekableSink = NonSeekableSink() if bit3 else io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name in ("a\x01PK\x01\x02.txt", "b.txt"):
            info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o640 << 16
            zf.writestr(info, b"data")
    data = bytearray(out.getvalue())
    eocd = data.rindex(b"PK\x05\x06")
    struct.pack_into("<HH", data, eocd + 8, 3, 3)
    members, error = _report(bytes(data))
    assert error is None
    assert [(m.name, m.mode) for m in members] == [
        ("a\x01PK\x01\x02.txt", 0o640),
        ("b.txt", 0o640),
    ]
    with archivey.open_archive(io.BytesIO(bytes(data))) as reader:
        reader.members()
        assert list(reader.diagnostics.counts) == [
            DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING
        ]


@pytest.mark.parametrize("bit3", [False, True], ids=["sized", "bit3"])
def test_a_shortened_comment_is_not_listed_cut(bit3: bool) -> None:
    """Entry 0's comment length cut from 13 to 8: its name agrees with its local
    header, so it lists from the directory, but no central header follows it, so its
    lengths are wrong and its comment may be cut: ``hello-co`` is not listed."""
    out: io.BytesIO | NonSeekableSink = NonSeekableSink() if bit3 else io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name in ("m0.txt", "m1.txt"):
            info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            info.comment = b"hello-comment"
            zf.writestr(info, b"data")
    data = bytearray(out.getvalue())
    first = data.index(b"PK\x01\x02")
    struct.pack_into("<H", data, first + 32, 8)
    members, error = _report(bytes(data))
    assert [(m.name, m.comment) for m in members] == [
        ("m0.txt", None),
        ("m1.txt", None),
    ]
    assert type(error) is CorruptionError


@pytest.mark.parametrize("bit3", [False, True], ids=["sized", "bit3"])
def test_many_signatures_in_names_and_comments_are_not_damage(bit3: bool) -> None:
    """An intact archive of 120 members, each with ``PK\\x01\\x02`` once in its
    name and twice in its comment. Each signature fails within a header, so following
    them never spends the walk's budget: every member lists with its mode and
    comment, with no error and no diagnostic."""
    out: io.BytesIO | NonSeekableSink = NonSeekableSink() if bit3 else io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for i in range(120):
            info = zipfile.ZipInfo(f"m{i}PK\x01\x02.txt", (2020, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o640 << 16
            info.comment = b"PK\x01\x02PK\x01\x02"
            zf.writestr(info, b"data")
    data = bytes(out.getvalue())
    with archivey.open_archive(io.BytesIO(data)) as reader:
        members = reader.members()
        assert reader.diagnostics.total_count == 0
    assert len(members) == 120
    assert {m.mode for m in members} == {0o640}
    assert {m.comment for m in members} == {"PK\x01\x02PK\x01\x02"}


def _three_stored(names: tuple[str, ...]) -> bytearray:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in names:
            info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o644 << 16
            zf.writestr(info, name.encode() * 3)
    return bytearray(buf.getvalue())


def _central_header(data: bytearray, nth: int) -> int:
    at = data.index(b"PK\x01\x02")
    for _ in range(nth):
        at = data.index(b"PK\x01\x02", at + 4)
    return at


@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_a_name_on_both_sides_of_a_damaged_entry_has_one_current_copy() -> None:
    """The members kept from their local headers past the damage take part in which
    copy of a name is current."""
    data = _three_stored(("a.txt", "a.txt", "c.txt"))
    second = _central_header(data, 1)
    data[second : second + 4] = b"XXXX"
    members, _error = _report(bytes(data))
    assert [m.is_current for m in members] == [False, True, True]


def test_a_damaged_directory_is_the_error_over_an_entry_before_it_that_fails(
    tmp_path: Path,
) -> None:
    """An entry before the damage that points at no local header fails that member
    only; the listing's error is the damage. The local header that entry missed is
    listed too, so every file is written."""
    data = _three_stored(("a.txt", "b.txt", "c.txt"))
    struct.pack_into("<I", data, _central_header(data, 0) + 42, 0x1000)
    third = _central_header(data, 2)
    data[third : third + 4] = b"XXXX"
    _members, error = _report(bytes(data))
    assert error is not None and "Bad magic number" in str(error)
    assert sorted(_written(bytes(data), tmp_path)) == ["a.txt", "b.txt", "c.txt"]


@pytest.mark.parametrize("cd_offset", [7, 0xFFFF_FFF0], ids=["by-7", "huge"])
def test_a_directory_offset_past_the_directory_reads_the_stored_offsets(
    cd_offset: int, tmp_path: Path
) -> None:
    """A stored directory offset larger than where the directory is moves every
    member offset back by the difference, onto bytes that are no local header. That
    shift is what a stub sliced off the source gives (``start_offset``), so it is not
    refused. Each member's stored offset holds a local header with its name, method,
    CRC-32 and sizes, so it is read from there, and ``MEMBER_LOCAL_HEADER_DIFFERS`` is
    reported for each. Info-ZIP unzip makes the same second try
    but then refuses the archive as overlapped; 7-Zip reports header errors."""
    data = bytearray(_members_zip(bit3=False))
    eocd = data.rindex(b"PK\x05\x06")
    (real,) = struct.unpack_from("<I", data, eocd + 16)
    struct.pack_into("<I", data, eocd + 16, min(real + cd_offset, 0xFFFF_FFF0))
    with archivey.open_archive(io.BytesIO(bytes(data))) as reader:
        for _member, stream in reader.stream_members():
            assert stream is not None
            stream.read()
        reported = [
            getattr(d.context, "field", None)
            for d in reader.diagnostics.retained
            if d.code is DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS
        ]
    assert reported == ["offset"] * 3
    assert _written(bytes(data), tmp_path) == {
        f"m{n}.txt": _member_data(n) for n in range(3)
    }


def _stored_members(*sizes: int) -> bytearray:
    """Stored members ``m000.bin``, ``m001.bin``... of ``sizes`` bytes."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for index, size in enumerate(sizes):
            zf.writestr(f"m{index:03}.bin", bytes([index]) * size)
    return bytearray(buf.getvalue())


def _local_header_offsets(data: bytes) -> list[int]:
    found, at = [], data.find(b"PK\x03\x04")
    while at >= 0:
        found.append(at)
        at = data.find(b"PK\x03\x04", at + 4)
    return found


def test_several_members_before_byte_0_all_read_from_their_stored_offsets(
    tmp_path: Path,
) -> None:
    """The sixth of seven members is cut out whole, and it was as long as three of the
    members before it, so the directory puts the first three before byte 0 and the
    next two inside earlier data. Each of the five reads from its stored offset, and
    the last member where the directory puts it. Fails if the overlap guard clamps
    every negative offset to one value (``_bound_offset``
    with ``max(offset, -1)``): they then share one bound, and the later ones are
    refused."""
    record = 30 + len("m000.bin") + 200
    data = _stored_members(200, 200, 200, 200, 200, 3 * record - record + 200, 300)
    at = _local_header_offsets(bytes(data))
    assert at[6] - at[5] == 3 * record
    damaged = bytes(data[: at[5]] + data[at[6] :])
    assert set(_written(damaged, tmp_path)) == {
        *(f"m{index:03}.bin" for index in range(5)),
        "m006.bin",
    }


def test_a_stored_offset_inside_a_shifted_members_data_refuses_it(
    tmp_path: Path,
) -> None:
    """The third of four members is cut out whole, and its directory entry's stored
    offset points inside the second member's data. The first member reads from its
    stored offset. The second member's stored offset holds its local header, but its
    data would run past that next stored offset, so it is not
    used, and the header where the directory puts it is the first member's:
    it fails. The first and the last member are written. Fails if the read drops the
    bound (``_shifted_bound``)."""
    data = _stored_members(200, 200, 200, 300)
    _a_at, b_at, c_at, d_at = _local_header_offsets(bytes(data))
    struct.pack_into("<I", data, _central_header(data, 2) + 42, b_at + 60)
    damaged = bytes(data[:c_at] + data[d_at:])
    assert set(_written(damaged, tmp_path)) == {"m000.bin", "m003.bin"}


def test_unusable_end_records_behind_trailing_bytes_walk_the_members_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Behind more trailing bytes than the search window, the tail search walks the
    local headers to find the end record; when that record cannot be used, the
    members listed are the ones that walk found, not a second walk's."""
    data = _with_zip64_records(
        _members_zip(bit3=False), saturated=True, damage="locator"
    ) + b"\x01" * (1 << 20)
    walks = []
    walk = ZipReader._walk_past_members

    def counted(self: ZipReader) -> int | None:
        walks.append(self)
        return walk(self)

    monkeypatch.setattr(ZipReader, "_walk_past_members", counted)
    members, error = _report(data)
    assert len(walks) == 1
    assert [m.name for m in members] == ["m0.txt", "m1.txt", "m2.txt"]
    assert error is not None and "ZIP64" in str(error)


def test_a_saturated_zip64_locator_naming_member_data_writes_the_members(
    tmp_path: Path,
) -> None:
    """A locator naming an offset among the members' data, with nothing in the
    classic record to stand in: no ZIP64 record there matches it. The
    members the local headers hold are listed and written, then it raises."""
    data = _with_zip64_records(
        _members_zip(bit3=False), saturated=True, damage="into-members"
    )
    members, error = _report(data)
    assert len(members) == 3
    assert error is not None
    assert "Corrupt ZIP64 end of central directory record" in str(error)
    assert _written(data, tmp_path) == {f"m{n}.txt": _member_data(n) for n in range(3)}


@pytest.mark.parametrize("count_first", [False, True], ids=["listed", "counted"])
@pytest.mark.parametrize("change", [8, 1000, -7], ids=["added-8", "added-1000", "lost"])
def test_members_before_a_shift_are_listed_once_past_a_damaged_entry(
    change: int, count_first: bool
) -> None:
    """Bytes added before the fourth of five members, or lost from the end of the
    third's data, and the directory's third entry damaged. The first two members sit
    at their stored offsets, where the walk over the local headers meets them too:
    each is listed once, in data order, and reads. ``counted``: the index pass that
    ``member_count`` runs meets the damage before the listing does."""
    data = _stored_members(20, 30, 40, 50, 60)
    fourth = _local_header_offsets(bytes(data))[3]
    entry = _central_header(data, 2)
    data[entry : entry + 4] = b"XXXX"
    if change > 0:
        data[fourth:fourth] = b"J" * change
    else:
        del data[fourth + change : fourth]
    with archivey.open_archive(io.BytesIO(bytes(data))) as reader:
        if count_first:
            assert reader.info.member_count is None
        report = reader.members_report()
        names = [member.name for member in report.members]
        assert names[:3] == ["m000.bin", "m001.bin", "m002.bin"]
        assert len(set(names)) == len(names)
        assert isinstance(report.error, CorruptionError)
        for index, size in ((0, 20), (1, 30)):
            assert reader.read(report.members[index]) == bytes([index]) * size
        if change > 0:
            assert reader.read(report.members[2]) == bytes([2]) * 40


def test_a_shift_by_a_whole_member_past_a_damaged_entry_lists_each_member_once() -> (
    None
):
    """The bytes added are as long as a member, so the directory puts each of the first
    two entries over the local header of the member after its own."""
    data = _stored_members(20, 20, 20, 20, 20)
    starts = _local_header_offsets(bytes(data))
    stride = starts[1]
    entry = _central_header(data, 2)
    data[entry : entry + 4] = b"XXXX"
    data[starts[3] : starts[3]] = b"J" * stride
    with archivey.open_archive(io.BytesIO(bytes(data))) as reader:
        members = reader.members_report().members
        names = [member.name for member in members]
        assert names[:3] == ["m000.bin", "m001.bin", "m002.bin"]
        assert len(set(names)) == len(names)
        for index in range(3):
            assert reader.read(members[index]) == bytes([index]) * 20


def test_shifted_entries_over_one_local_header_read_it_once_past_damage() -> None:
    """Three entries share the stored offset of one local header, and the directory is
    damaged after them: one of them reads, as when each is listed at its own place
    (the overlap guard)."""
    data = _stored_members(20, 20, 20, 20, 20)
    first = bytes(data[_central_header(data, 0) : _central_header(data, 1)])
    for index in (1, 2):
        at = _central_header(data, index)
        data[at : at + len(first)] = first
    damaged = _central_header(data, 3)
    data[damaged : damaged + 4] = b"XXXX"
    at = _local_header_offsets(bytes(data))[4]
    data[at:at] = b"J" * 7
    with archivey.open_archive(io.BytesIO(bytes(data))) as reader:
        copies = [m for m in reader.members_report().members if m.name == "m000.bin"]
        assert len(copies) == 3
        read = []
        for copy in copies:
            try:
                read.append(reader.read(copy))
            except CorruptionError as exc:
                assert "Overlapped" in str(exc)
    assert read == [bytes(1) * 20]
