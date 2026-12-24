"""Bug-finding sweep S84 for the package-formats plugin (AREA = PKGF).

Each test asserts the promised behaviour from the format handbook pages, docs, or
invariants and stays ``xfail(strict=True)`` until its bug is fixed. Recorded against
branch ``claude/project-thread-pl8y2y-compressors`` at commit
``15c222acd896d5896420850eb486ebec784b6250`` (``15c222a``).
"""

from __future__ import annotations

import io

import pytest

import archivey
from archivey.config import ArchiveyConfig, SalvageLimits
from archivey.exceptions import CorruptionError
from archivey.types import MemberType, Verification
from tests.conftest import requires
from tests.cpio_samples import REGULAR, TRAILER

pytestmark = requires("archivey_package_formats")


def _newc_entry(
    name: bytes,
    data: bytes = b"",
    *,
    magic: bytes = b"070701",
    ino: int = 1,
    mode: int = REGULAR,
    nlink: int = 1,
    check: int = 0,
) -> bytes:
    """Build one newc (``070701``) or crc (``070702``) CPIO entry."""
    stored = name + b"\0"
    fields = (ino, mode, 0, 0, nlink, 0, len(data), 0, 0, 0, 0, len(stored), check)
    header = magic + b"".join(b"%08X" % value for value in fields) + stored
    header += b"\0" * (-len(header) % 4)
    return header + data + b"\0" * (-len(data) % 4)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S84-PKGF-1: crc CPIO hard-linked empty file drops its checksum in _flush()",
)
def test_s84_PKGF_1_cpio_crc_hardlinked_empty_file_checks_digest() -> None:
    """S84-PKGF-1 (🟡 important, CONFIRMED).

    What goes wrong: In a ``crc`` (``070702``) CPIO archive, a hard-linked empty
    file (``nlink > 1``, ``size == 0``) is held in ``group.held`` during ``walk()``
    and emitted at the trailer by ``CpioReader._flush()`` via ``_listed_link()``,
    which yields ``MemberSpan(first, 0)`` with no digests. As a result, its header's
    32-bit ``check`` value is dropped: a mismatched non-zero checksum reads cleanly
    without raising ``CorruptionError``, and a valid zero checksum verifies as
    ``Verification.LENGTH`` instead of ``Verification.CHECKSUM``.

    Rule broken: ``dev-docs/formats/cpio.md``, section "Guarantees" -> "Checksums"
    ("In a crc archive, a ``FILE`` member's data is checked against the header's
    32-bit sum on a full read. A mismatch raises ``CorruptionError``; a match sets
    ``verified`` to ``Verification.CHECKSUM``.").

    Where: ``CpioReader._flush`` and ``_listed_link`` in
    ``packages/archivey-package-formats/src/archivey_package_formats/cpio.py:616-636``
    (and ``cpio.py:309-319``, ``cpio.py:497-508``).

    Suggested fix: Store the header's digests with each entry in ``group.held`` and
    pass the first entry's digests to ``MemberSpan`` when ``_flush()`` yields it as
    a ``FILE``.
    """
    bad_crc_archive = (
        _newc_entry(b"a.txt", b"", magic=b"070702", ino=1, nlink=2, check=0x12345678)
        + _newc_entry(b"b.txt", b"", magic=b"070702", ino=1, nlink=2, check=0x12345678)
        + _newc_entry(TRAILER, b"", magic=b"070702", ino=0, mode=0, nlink=1)
    )
    with archivey.open_archive(io.BytesIO(bad_crc_archive)) as archive:
        first, second = archive.members()
        assert first.type is MemberType.FILE
        assert second.type is MemberType.HARDLINK
        assert second.link_target == first.name
        try:
            archive.read(first)
        except CorruptionError:
            pass
        else:
            raise AssertionError(
                "Expected CorruptionError for a crc CPIO hard-linked empty file "
                "with a non-zero checksum"
            )

    good_crc_archive = (
        _newc_entry(b"a.txt", b"", magic=b"070702", ino=1, nlink=2, check=0)
        + _newc_entry(b"b.txt", b"", magic=b"070702", ino=1, nlink=2, check=0)
        + _newc_entry(TRAILER, b"", magic=b"070702", ino=0, mode=0, nlink=1)
    )
    with archivey.open_archive(io.BytesIO(good_crc_archive)) as archive:
        first = archive.members()[0]
        with archive.open(first) as stream:
            assert stream.read() == b""
            assert stream.verified is Verification.CHECKSUM


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "S84-PKGF-2: salvage lets an unconfirmed empty newc link become a "
        "hard-link group's FILE"
    ),
)
def test_s84_PKGF_2_cpio_salvage_unconfirmed_empty_link_not_group_file() -> None:
    """S84-PKGF-2 (🟡 important, CONFIRMED).

    What goes wrong: In salvage mode on a ``newc`` (or ``crc``) CPIO archive, an
    unconfirmed empty hard-link header (``nlink > 1``, ``size == 0``, followed by
    damage so ``confirmed=False``) hits ``elif size == 0 and
    self._defers_link_data(header):`` before ``elif unconfirmed:``, so it is placed
    first in ``group.held``. At the trailer, ``_flush()`` promotes that unconfirmed
    member to the group's ``FILE`` and turns a later confirmed member with the same
    ``(dev, ino)`` into a ``HARDLINK`` pointing to the unconfirmed member.

    Rule broken: ``dev-docs/formats/cpio.md``, section "Salvage rules", rule 3
    ("An unconfirmed member is listed with ``confirmed=False`` in its record, does
    not claim its data (the search goes on inside it), and changes nothing for the
    members after it: not the variant, not the alignment, and it does not become
    the ``FILE`` of a hard-link group.").

    Where: ``CpioReader.walk`` in
    ``packages/archivey-package-formats/src/archivey_package_formats/cpio.py:497-510``
    (and ``_flush`` at ``cpio.py:626-636``).

    Suggested fix: Check ``unconfirmed`` before appending an empty ``newc``/``crc``
    link to ``group.held``, so an unconfirmed header is yielded standalone and never
    becomes a hard-link group's ``FILE``.
    """
    archive_bytes = (
        _newc_entry(b"first.txt", b"hi", ino=1, nlink=1)
        + b"XXXX" * 4
        + _newc_entry(b"fake.txt", b"", ino=42, nlink=2)
        + b"YYYY" * 4
        + _newc_entry(b"real.txt", b"", ino=42, nlink=2)
        + _newc_entry(TRAILER, b"", ino=0, mode=0, nlink=1)
    )
    config = ArchiveyConfig(salvage=SalvageLimits())
    with archivey.open_archive(io.BytesIO(archive_bytes), config=config) as archive:
        report = archive.members_report()
        by_name = {member.name: member for member in report.members}
        assert "real.txt" in by_name
        assert by_name["real.txt"].type is MemberType.FILE
        assert by_name["real.txt"].link_target is None
