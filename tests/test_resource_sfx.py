"""An archive stored as a resource of a PE program, the way Squirrel's setup program
holds its ZIP.

Other resources, other sections and the certificate table follow the archive. They
belong to the program, so the ZIP, 7z and RAR readers do not report them as data after
the archive, whether the format was detected or forced (``ProgramResources``). A
non-zero byte inside the archive's own resource, after the archive, is still reported,
and so is one after the program.
"""

from __future__ import annotations

import io
import struct
from collections.abc import Callable

import pytest

from archivey import open_archive
from archivey.config import ArchiveyConfig
from archivey.diagnostics import DiagnosticCode, DiagnosticPolicy
from archivey.exceptions import DiagnosticRaisedError
from archivey.internal.pe_resources import ProgramResources
from archivey.types import ArchiveFormat
from tests.memory_util import assert_costs_at_most
from tests.pe_build import pe_file, pe_with_resource_tables, pe_with_resources
from tests.test_signed_sfx import _payload

_STRICT = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
_FORMATS = [ArchiveFormat.ZIP, ArchiveFormat.SEVEN_Z, ArchiveFormat.RAR]
_IDS = ["zip", "7z", "rar"]
_ICON = b"\x89PNG" + b"\x5a" * 300
_RELOC = b"\x00\x30" + b"\x77" * 60


def _trailing(
    data: bytes,
    fmt: ArchiveFormat,
    *,
    forced: bool,
    config: ArchiveyConfig | None = None,
) -> list[int]:
    """List the members; the ``observed_bytes`` of each trailing-data report."""
    with open_archive(
        io.BytesIO(data), format=fmt if forced else None, config=config
    ) as reader:
        assert reader.format is fmt
        assert [member.name for member in reader.members()]
        return [
            d.context.observed_bytes  # type: ignore[union-attr]
            for d in reader.diagnostics.retained
            if d.code is DiagnosticCode.ARCHIVE_TRAILING_DATA
        ]


@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
@pytest.mark.parametrize("fmt", _FORMATS, ids=_IDS)
@pytest.mark.parametrize("signed", [False, True], ids=["unsigned", "signed"])
def test_bytes_after_the_archive_resource_are_not_reported(
    fmt: ArchiveFormat, forced: bool, signed: bool
) -> None:
    data, _ = pe_with_resources(
        [_payload(fmt), _ICON],
        after_resources=_RELOC,
        certificate_size=0x400 if signed else None,
    )
    assert _trailing(data, fmt, forced=forced) == []
    assert _trailing(data, fmt, forced=forced, config=_STRICT) == []


@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
@pytest.mark.parametrize("fmt", _FORMATS, ids=_IDS)
@pytest.mark.parametrize("signed", [False, True], ids=["unsigned", "signed"])
@pytest.mark.parametrize("before", [False, True], ids=["after", "before-certificate"])
def test_bytes_after_the_program_are_reported(
    before: bool, signed: bool, fmt: ArchiveFormat, forced: bool
) -> None:
    """What follows the program is data after the archive, whether its certificate
    table comes before it or after. Zero padding there is silent."""
    payload = _payload(fmt)

    def build(overlay: bytes) -> bytes:
        return pe_with_resources(
            [payload, _ICON],
            after_resources=_RELOC,
            overlay=overlay,
            certificate_size=0x400 if signed else None,
        )[0]

    padded = build(bytes(8)) + bytes(600)
    data = build(b"\0\0\0JUNK\0") if before else padded + b"JUNK"
    at = data.index(b"JUNK") - (data.index(payload) + len(payload))
    assert _trailing(padded, fmt, forced=forced, config=_STRICT) == []
    assert _trailing(data, fmt, forced=forced) == [at]


@pytest.mark.parametrize("fmt", _FORMATS, ids=_IDS)
def test_a_certificate_table_past_the_file_hides_nothing(fmt: ArchiveFormat) -> None:
    """The program's headers name a table larger than the file: it is no table."""
    # Built once: a ZIP built again in a later second holds another time.
    payload = _payload(fmt)
    program, _ = pe_with_resources(
        [payload, _ICON], after_resources=_RELOC, certificate_size=8
    )
    end = len(program) - 8
    data = bytearray(program[:end] + b"\0\0JUNK")
    entry = data.index(struct.pack("<II", end, 8))
    struct.pack_into("<I", data, entry + 4, 10**9)
    (at,) = _trailing(bytes(data), fmt, forced=True)
    assert data[data.index(payload) + len(payload) + at :] == b"JUNK"


@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
@pytest.mark.parametrize("fmt", _FORMATS, ids=_IDS)
def test_bytes_after_an_archive_outside_the_resources_are_reported(
    fmt: ArchiveFormat, forced: bool
) -> None:
    """In the resource section and in no resource: only Microsoft's cabinets are known
    to sit there, so only the CAB reader takes what follows for the program's."""
    data, _ = pe_with_resources(
        [_ICON], in_section=_payload(fmt) + b"JUNK", after_resources=_RELOC
    )
    assert _trailing(data, fmt, forced=forced) == [0]


@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
@pytest.mark.parametrize("fmt", _FORMATS, ids=_IDS)
def test_zero_padding_inside_the_resource_is_silent(
    fmt: ArchiveFormat, forced: bool
) -> None:
    data, _ = pe_with_resources(
        [_payload(fmt) + bytes(64), _ICON], after_resources=_RELOC
    )
    assert _trailing(data, fmt, forced=forced) == []


@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
@pytest.mark.parametrize("fmt", _FORMATS, ids=_IDS)
def test_bytes_inside_the_archive_resource_are_reported(
    fmt: ArchiveFormat, forced: bool
) -> None:
    """The program is skipped from the resource's end: junk after the archive and
    before the resource's end is data after the archive, as for any other file."""
    data, _ = pe_with_resources(
        [_payload(fmt) + bytes(8) + b"junk", _ICON], after_resources=_RELOC
    )
    assert _trailing(data, fmt, forced=forced) == [8]
    with pytest.raises(DiagnosticRaisedError):
        _trailing(data, fmt, forced=forced, config=_STRICT)


@pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])
@pytest.mark.parametrize("fmt", _FORMATS, ids=_IDS)
def test_an_appended_archive_still_reports_what_follows(
    fmt: ArchiveFormat, forced: bool
) -> None:
    """An archive in the overlay is in no resource: bytes after it are reported, even
    when the program has resources of its own."""
    program, _ = pe_with_resources([_ICON])
    data = program + _payload(fmt) + b"appended"
    assert _trailing(data, fmt, forced=forced) == [0]


def test_extents_are_the_resources_data() -> None:
    data, extents = pe_with_resources([b"first", b"second!"], after_resources=_RELOC)
    resources = ProgramResources(io.BytesIO(data), len(data))
    assert sorted(resources.extents()) == sorted(extents)
    start, end = extents[0]
    assert data[start:end] == b"first"
    assert resources.data_after(end, end) is None
    assert resources.data_after(end - 2, len(data) - 1) is None
    assert resources.data_after(end - 2, end - 1) == end - 1
    assert resources.data_after(start, end) == end


def test_reads_nothing_until_asked_and_keeps_the_position() -> None:
    data, _ = pe_with_resources([b"payload"])
    source = io.BytesIO(data)
    source.seek(17)
    resources = ProgramResources(source, len(data))
    assert source.tell() == 17
    assert resources.extents()
    assert source.tell() == 17


@pytest.mark.parametrize(
    "data",
    [
        b"not a program at all",
        pe_file(0x1000, payload=b"x" * 100),
        b"MZ" + bytes(4094),
    ],
    ids=["not-pe", "no-resource-directory", "dos-only"],
)
def test_no_resources(data: bytes) -> None:
    resources = ProgramResources(io.BytesIO(data), len(data))
    assert resources.extents() == ()
    assert resources.data_after(10, 20) == 20


def _table(entries: list[int]) -> bytes:
    """A resource directory table whose numbered entries point at ``entries``
    (offsets in the section; ``_SUBDIR`` marks a subdirectory)."""
    table = struct.pack("<IIHHHH", 0, 0, 0, 0, 0, len(entries))
    return table + b"".join(
        struct.pack("<II", index + 1, target) for index, target in enumerate(entries)
    )


_SUBDIR = 0x80000000


def test_a_carpet_of_self_pointing_entries_is_cut_by_the_entry_bound() -> None:
    """A root of many entries that all point back at the root would visit n + n**2 +
    n**3 entries before the depth bound stops it (27 million for 300, 8000 for 20). The
    entry bound stops it after a few thousand."""

    def extents(entries: int) -> Callable[[], None]:
        data = pe_with_resource_tables(_table([_SUBDIR] * entries))

        def run() -> None:
            assert ProgramResources(io.BytesIO(data), len(data)).extents() == ()

        return run

    assert_costs_at_most(20, extents(300), extents(20))


@pytest.mark.parametrize("hops", [2, 3], ids=["depth-2-found", "depth-3-ignored"])
def test_a_data_entry_deeper_than_the_tree_is_not_a_resource(hops: int) -> None:
    """Type, name, language, then data: a data entry reached through a third
    subdirectory hop is not a resource."""
    # Tables at 0, 24, 48, 72 (one entry each), then the data entry, then the data.
    tables = [24 * (index + 1) | _SUBDIR for index in range(hops)]
    entry_at = 24 * (hops + 1)
    data_at = entry_at + 16
    rsrc = b"".join(_table([target]) for target in tables)
    rsrc += _table([entry_at])
    rsrc += struct.pack("<IIII", 0x2000 + data_at, 8, 0, 0) + b"resource"
    data = pe_with_resource_tables(rsrc)
    resources = ProgramResources(io.BytesIO(data), len(data))
    if hops == 2:
        start = _rsrc_offset(data) + data_at
        assert resources.extents() == ((start, start + 8),)
    else:
        assert resources.extents() == ()


def test_a_resource_past_the_file_is_dropped() -> None:
    data, _ = pe_with_resources([b"payload"])
    # The tables are 88 bytes, then the data: cut the data short.
    truncated = data[: _rsrc_offset(data) + 90]
    resources = ProgramResources(io.BytesIO(truncated), len(truncated))
    assert resources.extents() == ()


def _rsrc_offset(data: bytes) -> int:
    """The ``.rsrc`` section's file offset: the second section's raw pointer."""
    (e_lfanew,) = struct.unpack_from("<I", data, 0x3C)
    (optional_size,) = struct.unpack_from("<H", data, e_lfanew + 4 + 16)
    sections = e_lfanew + 4 + 20 + optional_size
    (pointer,) = struct.unpack_from("<I", data, sections + 40 + 20)
    return pointer
