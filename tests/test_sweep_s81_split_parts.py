"""Bug-finding sweep S81 for split-part sets and GNU tar multi-volume sets (PARTS).

Each test asserts the promised behaviour from the specs or design rules and stays
``xfail(strict=True)`` until its fix lands. Every finding was verified against base
commit ``e6a5b697aa36ac1c7ae6135eba4b447ea2c91cd6``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import archivey
from archivey.exceptions import (
    ArchiveyError,
    TruncatedError,
    UnsupportedFeatureError,
)
from tests.tar_build import block, field, octal


def _continuation_header(name: bytes, *, offset: int, size: int) -> bytes:
    """Build a GNU tar ``M`` continuation header with ``offset`` at bytes 369..381."""
    return block(
        name,
        size=size,
        typeflag=b"M",
        patch=field(369, 381, octal(offset, 12)),
    )


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason=(
        "S81-PARTS-1: V label with skip > volume size makes ConcatenatedFile "
        "read negative length"
    ),
)
def test_s81_PARTS_1_v_label_skip_past_volume_end_raises_value_error(
    tmp_path: Path,
) -> None:
    """🔴 blocking (CONFIRMED): crafted V label with size > volume size crashes with ValueError.

    When a later volume in a GNU tar multi-volume set opens with a ``V`` volume label
    whose declared size makes ``skip`` exceed the volume's own byte length,
    ``_after_label`` reads past the volume boundary into the next volume and
    ``stitch_volumes`` records ``skip > size`` without rejecting it on non-``M``
    branches. ``ConcatenatedFile`` then computes non-monotonic volume offsets
    (``[0, 1024, 512, 3584]``), making ``available = vol_end - self._pos`` negative and
    passing a negative count to ``read_blocking``, which escapes ``open_archive`` as a
    bare ``ValueError`` instead of an ``ArchiveyError``.

    Breaks: ``dev-docs/invariants.md`` §Wrong answers (INV-3),
    ``dev-docs/design-rules.md`` §DR-15a ("Translate archive problems; let I/O problems
    through").

    Bug location: ``_after_label`` and ``stitch_volumes`` in
    ``src/archivey/internal/backends/tar/multivolume.py:222-235`` and ``421-452``
    (base commit ``e6a5b697aa36ac1c7ae6135eba4b447ea2c91cd6``).

    Suggested fix: bound ``_after_label`` reads to the volume's ``(start, size)`` and
    raise ``TruncatedError`` in ``stitch_volumes`` whenever ``skip > size`` on any
    branch.
    """
    v1 = tmp_path / "v1.tar"
    v2 = tmp_path / "v2.tar"
    v3 = tmp_path / "v3.tar"
    v1.write_bytes(block(b"a.txt", size=512) + b"X" * 512)
    # 512-byte volume declaring a 512-byte V-label payload -> skip=1024 > size=512.
    v2.write_bytes(block(b"lbl Volume 2", size=512, typeflag=b"V"))
    v3.write_bytes(b"Z" * 2048 + b"\x00" * 1024)

    with pytest.raises(ArchiveyError), archivey.open_archive([v1, v2, v3]) as reader:
        reader.members()


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="S81-PARTS-2: whole TAR + foreign GNU tar -M volume silently succeeds",
)
def test_s81_PARTS_2_whole_tar_with_foreign_continuation_volume_silently_succeeds(
    tmp_path: Path,
) -> None:
    """🔴 blocking (CONFIRMED): whole TAR plus a foreign ``M`` volume silently succeeds.

    Passing a complete TAR archive (ending with two zero blocks) followed by a GNU
    ``tar -M`` continuation volume from another set (opening with an ``M`` header at a
    non-zero offset and ending with two zero blocks) is accepted as a multi-volume set
    with ``is_multivolume=True``. The walk stops at the first volume's end-of-archive
    marker, and ``StitchedTar.check_end`` only checks ``self.unsure_end`` (which is
    ``None`` because volume 2 has an ``M`` header), so volume 2's join is never checked
    and ``members()`` silently returns only the first archive's members.

    Breaks: ``openspec/specs/archive-reading/spec.md`` §Requirement: Multi-volume and
    multi-source input ("Incomplete/out-of-order sets SHALL raise
    ``UnsupportedFeatureError`` or a truncated/corrupt error — never a partial result
    presented as complete").

    Bug location: ``StitchedTar.check_end`` in
    ``src/archivey/internal/backends/tar/multivolume.py:126-137``
    (base commit ``e6a5b697aa36ac1c7ae6135eba4b447ea2c91cd6``).

    Suggested fix: in ``StitchedTar.check_end``, reject any unreached ``VolumeJoin``
    after ``end.offset`` whose ``offset`` is not ``None`` with ``TruncatedError``.
    """
    whole = tmp_path / "whole.tar"
    whole.write_bytes(
        block(b"f1.bin", size=100) + b"1" * 100 + b"\x00" * 412 + b"\x00" * 1024
    )
    foreign_v2 = tmp_path / "other_v2.tar"
    foreign_v2.write_bytes(
        _continuation_header(b"f2.bin", offset=9728, size=512)
        + b"2" * 512
        + b"\x00" * 1024
    )

    with (
        pytest.raises((TruncatedError, UnsupportedFeatureError)),
        archivey.open_archive([whole, foreign_v2]) as reader,
    ):
        reader.members()


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="S81-PARTS-3: volume join inside member trailing block padding is never checked",
)
def test_s81_PARTS_3_join_inside_member_block_padding_skips_continuation_check(
    tmp_path: Path,
) -> None:
    """🟡 important (CONFIRMED): a join in a member's trailing 512-byte padding is unchecked.

    ``StitchedTar.check_member`` bounds its join scan at
    ``entry.data_offset + entry.stored_size`` rather than the 512-byte-padded end of
    the member. When volume 1 ends inside a member's trailing zero padding (e.g. a
    100-byte file cut at offset 800 instead of 1024), volume 2's join at 800 is missed
    by both that member (``end = 612``) and the next member (``start = 1024``), so a
    bogus ``M`` header naming an unrelated file at an invalid offset is never checked.

    Breaks: ``openspec/specs/archive-reading/spec.md`` §Requirement: Multi-volume and
    multi-source input ("When the members are listed, each ``M`` header strictly inside
    a member SHALL be checked against it ... a check that fails ... SHALL raise
    ``TruncatedError`` naming the volume").

    Bug location: ``StitchedTar.check_member`` in
    ``src/archivey/internal/backends/tar/multivolume.py:157-170``
    (base commit ``e6a5b697aa36ac1c7ae6135eba4b447ea2c91cd6``).

    Suggested fix: set
    ``end = entry.data_offset + -(-entry.stored_size // BLOCKSIZE) * BLOCKSIZE`` in
    ``StitchedTar.check_member``.
    """
    v1 = tmp_path / "pad1.tar"
    v2 = tmp_path / "pad2.tar"
    # 512B header + 100B data + 188B padding = 800B (224B short of the 1024B boundary).
    v1.write_bytes(block(b"a.txt", size=100) + b"A" * 100 + b"\x00" * 188)
    v2.write_bytes(
        _continuation_header(b"WRONG.bin", offset=9999, size=500)
        + b"\x00" * 224
        + block(b"b.txt", size=10)
        + b"B" * 10
        + b"\x00" * 502
        + b"\x00" * 1024
    )

    with pytest.raises(TruncatedError), archivey.open_archive([v1, v2]) as reader:
        reader.members()


@pytest.mark.xfail(
    strict=True,
    raises=TruncatedError,
    reason="S81-PARTS-4: _is_posix_continuation reads second_start instead of second_start + _skip",
)
def test_s81_PARTS_4_posix_continuation_after_v_label_raises_truncated_not_unsupported(
    tmp_path: Path,
) -> None:
    """🟡 important (CONFIRMED): POSIX ``g`` continuation behind a ``V`` label misses detection.

    In ``stitch_volumes``, ``_after_label(read_at, second_start)`` skips a leading ``V``
    volume label and returns ``_skip`` and the following ``g`` header, but the next line
    passes ``second_start`` instead of ``second_start + _skip`` to
    ``_is_posix_continuation``. That reads the ``g`` header block itself instead of its
    PAX payload, misses ``GNU.volume.``, and raises ``TruncatedError`` instead of
    ``UnsupportedFeatureError``.

    Breaks: ``openspec/specs/archive-reading/spec.md`` §Requirement: Multi-volume and
    multi-source input ("a set in GNU tar's POSIX format (``g`` headers with
    ``GNU.volume.*`` records) SHALL raise ``UnsupportedFeatureError``").

    Bug location: ``stitch_volumes`` in
    ``src/archivey/internal/backends/tar/multivolume.py:380-383`` (base commit
    ``e6a5b697aa36ac1c7ae6135eba4b447ea2c91cd6``).

    Suggested fix: pass ``second_start + _skip`` to ``_is_posix_continuation``.
    """
    g_data = b"25 GNU.volume.filename=x\n"
    g_hdr = block(b"pax", size=len(g_data), typeflag=b"g")
    v_hdr = block(b"myvol Volume 2", size=0, typeflag=b"V")
    v1 = tmp_path / "posix1.tar"
    v2 = tmp_path / "posix2.tar"
    v1.write_bytes(block(b"big.bin", size=2048) + b"A" * 1024)
    v2.write_bytes(
        v_hdr + g_hdr + g_data.ljust(512, b"\x00") + b"A" * 1024 + b"\x00" * 1024
    )

    with (
        pytest.raises(UnsupportedFeatureError),
        archivey.open_archive([v1, v2]) as reader,
    ):
        reader.members()


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="S81-PARTS-5: pipe=True drops byte-slice state on a lone cut .tar.part1",
)
def test_s81_PARTS_5_lone_first_split_tar_part_with_pipe_silently_succeeds(
    tmp_path: Path,
) -> None:
    """🟡 important (CONFIRMED): ``pipe=True`` on a lone cut ``.tar.part1`` does not raise.

    A lone first split part ``cut.tar.part1`` containing a TAR cut cleanly between
    members (no end-of-archive marker) raises ``TruncatedError`` naming the part under
    both default random access and ``streaming=True``. Under ``pipe=True``,
    ``ArchiveSource.read_as_pipe`` discards ``joined`` and ``is_byte_slices``, so
    ``TarReader`` leaves ``_last_slice = None`` and silently returns the partial member
    list with only an ``ARCHIVE_EOF_MARKER_MISSING`` warning.

    Breaks: ``openspec/specs/archive-reading/spec.md`` §Requirement: Multi-volume and
    multi-source input ("With discovery on, a lone first part (``.001``, ``.part1``, or
    ``.part0`` as ``split -d`` numbers) SHALL be read as the start of the file that was
    cut ... reading past its end raises as for any archive cut there, such as
    ``TruncatedError`` from a TAR walk with no end-of-archive marker (naming the
    part)"), ``dev-docs/invariants.md`` §Same input, same outcome (INV-1).

    Bug location: ``ArchiveSource.read_as_pipe`` in
    ``src/archivey/internal/source.py:750-771``
    (base commit ``e6a5b697aa36ac1c7ae6135eba4b447ea2c91cd6``).

    Suggested fix: preserve byte-slice / last-slice metadata across
    ``ArchiveSource.read_as_pipe`` so ``TarReader`` raises ``TruncatedError`` in pipe
    mode as well.
    """
    part1 = tmp_path / "cut.tar.part1"
    part1.write_bytes(block(b"a.txt", size=10) + b"0123456789" + b"\x00" * 502)

    # Confirm default mode raises TruncatedError as promised.
    with (
        pytest.raises(TruncatedError, match="cut.tar.part1"),
        archivey.open_archive(part1) as reader,
    ):
        reader.members()

    # Pipe mode on the same path must agree and raise TruncatedError.
    with (
        pytest.raises(TruncatedError, match="cut.tar.part1"),
        archivey.open_archive(part1, pipe=True) as reader,
    ):
        list(reader)
