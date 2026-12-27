"""A cabinet inside a program: Microsoft's IExpress and update packages, WiX bundles.

The layouts follow real installers. IExpress keeps the cabinet as one resource among
others, Microsoft's update packages put it in the resource section after the last
resource, with a checksum after it, and a WiX bundle appends it to the program and more
cabinets after it.
"""

from __future__ import annotations

import io
import re
import struct

import pytest
from archivey_package_formats import CAB

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    CorruptionError,
    DiagnosticCode,
    DiagnosticPolicy,
    FormatDetectionError,
    TruncatedError,
    detect_format,
    open_archive,
)
from archivey.exceptions import DiagnosticRaisedError
from archivey.formats import DEFAULT_TRAILING_SCAN
from tests.cab_util import CabFile, CabFolder, write_cab
from tests.pe_build import elf_file, pe_file, pe_with_resources
from tests.test_signed_sfx import _payload

_STRICT = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
_FILES = {"setup.inf": b"[Version]\r\n" * 40, "data\\app.bin": bytes(range(256)) * 200}
_CAB = write_cab(
    [CabFile(name, data) for name, data in _FILES.items()], [CabFolder("mszip")]
)
_READ = {name.replace("\\", "/"): data for name, data in _FILES.items()}
_ICON = b"\x89PNG" + b"\x5a" * 300
_RELOC = b"\x00\x30" + b"\x77" * 60
_MAGIC = b"MSCF\0\0\0\0"

_forced = pytest.mark.parametrize("forced", [False, True], ids=["detected", "forced"])


def _read(
    data: bytes, *, forced: bool, config: ArchiveyConfig | None = None
) -> tuple[dict[str, bytes], list[int]]:
    """The files, and the ``observed_bytes`` of each trailing-data report."""
    with open_archive(
        io.BytesIO(data), format=CAB if forced else None, config=config
    ) as reader:
        assert reader.format == CAB
        files = {member.name: reader.read(member) for member in reader.members()}
        return files, [
            d.context.observed_bytes  # type: ignore[union-attr]
            for d in reader.diagnostics.retained
            if d.code is DiagnosticCode.ARCHIVE_TRAILING_DATA
        ]


@_forced
@pytest.mark.parametrize("signed", [False, True], ids=["unsigned", "signed"])
def test_a_cabinet_in_a_resource(forced: bool, signed: bool) -> None:
    data, extents = pe_with_resources(
        [_ICON, _CAB, b"<None>\0", b"TITLE"],
        after_resources=_RELOC,
        certificate_size=0x400 if signed else None,
    )
    assert _read(data, forced=forced, config=_STRICT) == (_READ, [])
    info = detect_format(io.BytesIO(data))
    assert info.prefixed
    assert info.payload_offset == extents[1][0]


@_forced
def test_a_cabinet_in_the_resource_section_after_the_last_resource(
    forced: bool,
) -> None:
    data, _ = pe_with_resources(
        [_ICON],
        in_section=b"PADDINGXXPADDING" + _CAB + b"\x59\xab\xe5\xaa",
        after_resources=_RELOC,
        certificate_size=0x400,
    )
    assert _read(data, forced=forced, config=_STRICT) == (_READ, [])


@_forced
@pytest.mark.parametrize("signed", [False, True], ids=["unsigned", "signed"])
@pytest.mark.parametrize("in_resource", [False, True], ids=["section", "resource"])
@pytest.mark.parametrize("before", [False, True], ids=["after", "before-certificate"])
def test_bytes_after_the_program_are_reported(
    before: bool, in_resource: bool, signed: bool, forced: bool
) -> None:
    """The program's own bytes after its cabinet are not data after the archive, and
    what follows the program is, whether its certificate comes before it or after."""

    def build(overlay: bytes) -> bytes:
        return pe_with_resources(
            [_ICON, _CAB] if in_resource else [_ICON],
            in_section=b"" if in_resource else _CAB + b"\x59\xab\xe5\xaa",
            after_resources=_RELOC,
            overlay=overlay,
            certificate_size=0x400 if signed else None,
        )[0]

    clean = build(bytes(8))
    padded = clean + bytes(600)
    data = build(b"\0\0\0JUNK\0") if before else padded + b"JUNK"
    at = data.index(b"JUNK") - (data.index(_CAB) + len(_CAB))
    assert _read(clean, forced=forced, config=_STRICT) == (_READ, [])
    assert _read(padded, forced=forced, config=_STRICT) == (_READ, [])
    assert _read(data, forced=forced) == (_READ, [at])


def test_bytes_after_a_long_program_are_reported() -> None:
    """More of the program follows the cabinet than one scan for trailing data reads."""
    more = b"\x77" * (DEFAULT_TRAILING_SCAN + 1000)
    data, _ = pe_with_resources([_ICON, _CAB], after_resources=more, overlay=b"JUNK")
    at = data.index(b"JUNK") - (data.index(_CAB) + len(_CAB))
    assert at > DEFAULT_TRAILING_SCAN
    assert _read(data, forced=False) == (_READ, [at])


@_forced
def test_a_cabinet_after_the_program_reports_what_follows(forced: bool) -> None:
    """A WiX bundle: the first cabinet is read, as 7-Zip does, and the report says that
    the file holds more."""
    second = write_cab([CabFile("payload.msi", b"p" * 99)])
    program, _ = pe_with_resources([_ICON])
    data = program + _CAB + bytes(4) + second
    assert _read(data, forced=forced) == (_READ, [4])
    with pytest.raises(DiagnosticRaisedError):
        _read(data, forced=forced, config=_STRICT)


@_forced
def test_bytes_after_the_cabinet_inside_its_resource_are_reported(forced: bool) -> None:
    data, _ = pe_with_resources([_CAB + bytes(8) + b"junk", _ICON])
    assert _read(data, forced=forced) == (_READ, [8])


@_forced
@pytest.mark.parametrize(
    "program",
    [
        pe_file(),
        pe_file(plus=True),
        elf_file(),
        b"#!/bin/sh\nexit 0\n",
        b"\xff" * 999,
        _MAGIC[:4] + b"\x01\x02\x03\x04" + b"\x55" * 200,
    ],
    ids=["pe32", "pe64", "elf", "script", "other-bytes", "half-a-signature"],
)
def test_a_cabinet_after_other_bytes(program: bytes, forced: bool) -> None:
    assert _read(program + _CAB, forced=forced, config=_STRICT) == (_READ, [])


def _header(**changes: int) -> bytes:
    """A cabinet's first bytes with a field changed, then filler."""
    fields = {
        "size": 200,
        "files_at": 44,
        "minor": 3,
        "major": 1,
        "folders": 1,
        "files": 1,
        "flags": 0,
        "data_at": 80,
        "folder": 0,
        "name": 0x61,
    } | changes
    header = struct.pack(
        "<8sIIIIBBHHHHH",
        _MAGIC,
        fields["size"],
        0,
        fields["files_at"],
        0,
        fields["minor"],
        fields["major"],
        fields["folders"],
        fields["files"],
        fields["flags"],
        0,
        0,
    )
    folder = struct.pack("<IHH", fields["data_at"], 1, 0)
    record = struct.pack("<IIHHHH", 5, 0, fields["folder"], 0x5A21, 0x6000, 0x20)
    body = header + folder + record + bytes([fields["name"], 0])
    return body.ljust(300, b"\x90")


_DECOYS = {
    "magic-in-code": _MAGIC + b"\x8b\x45" * 40,
    "version": _header(minor=2),
    "no-folder": _header(folders=0),
    "no-file": _header(files=0),
    "table-inside-the-header": _header(files_at=20),
    "table-past-the-end": _header(files_at=190),
    "data-past-the-end": _header(data_at=201),
    "data-inside-the-header": _header(data_at=8),
    "folder-out-of-range": _header(folder=1),
    "no-name": _header(name=0),
}


@_forced
@pytest.mark.parametrize("decoy", _DECOYS.values(), ids=_DECOYS)
def test_a_program_that_only_names_the_signature_is_not_a_cabinet(
    decoy: bytes, forced: bool
) -> None:
    if not forced:
        program, _ = pe_with_resources([decoy, _ICON])
        with pytest.raises(FormatDetectionError):
            _read(program, forced=False)
    # The scan goes past it to the real one.
    data, _ = pe_with_resources([decoy, _CAB, _ICON])
    assert _read(data, forced=forced) == (_READ, [])


@pytest.mark.parametrize(
    "data",
    [pe_with_resources([_ICON])[0], bytes(4096), b"hello world " * 50],
    ids=["program", "zeros", "text"],
)
def test_bytes_with_no_cabinet_forced_to_cab(data: bytes) -> None:
    with pytest.raises(CorruptionError, match="Not a CAB archive: no signature"):
        _read(data, forced=True)


def test_a_cabinet_with_its_reserved_field_set_is_read_when_forced() -> None:
    """Detection asks for the zeros after ``MSCF``; ``format=`` says it is a cabinet."""
    data = _MAGIC[:4] + b"\x01\x00\x00\x00" + _CAB[8:]
    with pytest.raises(FormatDetectionError):
        _read(data, forced=False)
    assert _read(data, forced=True) == (_READ, [])


def test_the_decoys_differ_from_a_header_the_scan_takes() -> None:
    program, extents = pe_with_resources([_header(), _ICON])
    info = detect_format(io.BytesIO(program))
    assert (info.format, info.payload_offset) == (CAB, extents[0][0])


@_forced
def test_a_program_cut_inside_its_cabinet(forced: bool) -> None:
    """A download that stopped: the files are listed, and the error names an offset in
    the file, not in the cabinet."""
    data = pe_file() + _CAB[:-10]
    with open_archive(io.BytesIO(data), format=CAB if forced else None) as reader:
        members = reader.members()
        assert [member.name for member in members] == list(_READ)
        with pytest.raises(TruncatedError, match=r"at offset \d+") as caught:
            reader.read(members[-1])
    offset = re.search(r"at offset (\d+)", str(caught.value))
    assert offset is not None
    assert len(pe_file()) < int(offset[1]) < len(data)


def test_a_message_counts_from_the_start_of_the_file() -> None:
    program, _ = pe_with_resources([_ICON])
    with open_archive(io.BytesIO(program + _CAB + b"junk")) as reader:
        (report,) = reader.diagnostics.retained
    end = len(program) + len(_CAB)
    assert f"ends at byte {end}, and a non-zero byte at {end} " in report.message


def test_the_archive_after_the_program_wins_over_a_cabinet_inside_it() -> None:
    """The overlay start is judged first, for a cabinet in the image as for any other
    archive there."""
    program, _ = pe_with_resources([_CAB, _ICON])
    for fmt in (ArchiveFormat.ZIP, ArchiveFormat.SEVEN_Z, ArchiveFormat.RAR):
        info = detect_format(io.BytesIO(program + _payload(fmt)))
        assert (info.format, info.payload_offset) == (fmt, len(program))
