"""Sweep S88, area 2 (writing, converting, pipes): one failing test per bug found.

Each test asserts what the docs promise and is marked ``xfail(strict=True)`` with the
exception it raises today. A fix removes the mark.
"""

from __future__ import annotations

import io
import random
import tarfile
import zipfile

import pytest

import archivey
from archivey import ArchiveMember, MemberType
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import CorruptionError
from archivey.writing import create_archive


def _text(seed: int, length: int = 6000) -> bytes:
    """Text that deflate packs to about half, so a member has a middle to damage."""
    rng = random.Random(seed)
    return "".join(rng.choice("abcdefghij \n") for _ in range(length)).encode()


def _zip_with_a_member_damaged_in_the_middle() -> bytes:
    """A ZIP of three small deflated files; 16 bytes in the middle of ``b.txt`` are flipped.

    The decoder gives the bytes before the damage and then fails, which is how a
    damaged deflate or LZMA member usually shows: not as a wrong checksum at the end.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for index, name in enumerate(("a.txt", "b.txt", "c.txt")):
            archive.writestr(name, _text(index))
        info = archive.getinfo("b.txt")
    data = bytearray(buffer.getvalue())
    middle = info.header_offset + 30 + len(info.filename) + info.compress_size // 2
    for offset in range(middle, middle + 16):
        data[offset] ^= 0xFF
    return bytes(data)


@pytest.mark.parametrize("output_format", ["tar", "zip"])
@pytest.mark.xfail(
    strict=True,
    raises=CorruptionError,
    reason="a small member that fails part-way through its data ends the whole archive",
)
def test_s88_2_continue_leaves_out_a_small_member_damaged_in_the_middle(
    output_format: str,
) -> None:
    """Severity: important.

    Promise: docs/writing.md §"Converting an archive": "`on_problem="continue"` leaves
    out a member that can't be read, as it does for a file. Damage in a member of more
    than 1 MiB shows only after part of it was written, and then the new archive can't
    be finished." docs/cli.md §"Creating and converting archives" says the same of
    ``archivey convert`` ("such as a damaged member over 1 MB"), and
    src/archivey/cli/create_cmd.py:363 says "Smaller members are left out".

    Today: a 6000-byte member whose compressed data is damaged in the middle raises
    ``CorruptionError`` out of ``add_members``, the writer is dead and no archive is
    written. ``archivey convert`` prints "No archive was written". A member of the
    same size with only a wrong checksum is left out as promised.

    Bug: src/archivey/internal/writing/writer.py:203. ``MemberWriter.add`` reads one
    piece (``next(chunks)``) before it writes the header and takes that as proof that
    the source can be read. ``stream_chunks`` (writer.py:59) yields whatever one
    ``read()`` returns, and the member's stream returns the bytes before the damage
    first and raises on the next call. So the header is written (writer.py:219), the
    second read fails, and ``_fail`` ends the archive. The 1 MiB rule holds only when
    the first read returns the whole member or raises.
    """
    source = _zip_with_a_member_damaged_in_the_middle()
    output = io.BytesIO()
    with (
        archivey.open_archive(io.BytesIO(source)) as reader,
        create_archive(output, output_format) as archive,
    ):
        archive.add_members(reader, on_problem="continue")
        left_out = [
            diagnostic.context.member_name  # ty: ignore[unresolved-attribute]
            for diagnostic in archive.diagnostics.retained
            if diagnostic.code is DiagnosticCode.MEMBER_NOT_WRITTEN
        ]

    assert left_out == ["b.txt"]
    with archivey.open_archive(io.BytesIO(output.getvalue())) as written:
        assert {member.name: written.read(member) for member in written} == {
            "a.txt": _text(0),
            "c.txt": _text(2),
        }


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="a TAR stores 0644 for a symbolic link added with no mode; a ZIP stores 0777",
)
def test_s88_2_symlink_with_no_mode_gets_the_same_mode_in_tar_as_in_zip() -> None:
    """Severity: minor.

    Promise: no page states the mode of a link added with no mode, so this is two
    modes that should agree and do not. The call is the example in docs/writing.md
    §"Adding data from your code": ``add_member(ArchiveMember(type=MemberType.SYMLINK,
    name="current", link_target="v2"))``. In a ZIP the link gets 0777
    (src/archivey/internal/writing/zip.py:267), and with ``reproducible=True`` it gets
    0777 in both formats (src/archivey/internal/writing/writer.py:337). In a plain TAR
    it gets 0644, which GNU tar lists as ``lrw-r--r--``; ``tar`` and ``tarfile``
    themselves write 0777 for a link.

    Bug: src/archivey/internal/writing/tar.py:170. ``_stored("mode", None)`` gives
    0644 for every type, and ``_header`` (tar.py:261) sets a default only for a
    folder.
    """
    link = ArchiveMember(type=MemberType.SYMLINK, name="current", link_target="v2")

    as_zip = io.BytesIO()
    with create_archive(as_zip, "zip") as archive:
        archive.add_member(link)
    as_tar = io.BytesIO()
    with create_archive(as_tar, "tar") as archive:
        archive.add_member(link)

    with zipfile.ZipFile(io.BytesIO(as_zip.getvalue())) as written:
        zip_mode = written.getinfo("current").external_attr >> 16 & 0o7777
    with tarfile.open(fileobj=io.BytesIO(as_tar.getvalue())) as written:
        tar_mode = written.getmember("current").mode

    assert zip_mode == 0o777
    assert tar_mode == zip_mode
