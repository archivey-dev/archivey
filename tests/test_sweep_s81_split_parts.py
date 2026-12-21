"""Bug-finding sweep S81 for split-part sets and GNU tar multi-volume sets (PARTS).

Each test pins the behaviour a sweep finding showed was missing; the findings were
verified against base commit ``e6a5b697aa36ac1c7ae6135eba4b447ea2c91cd6``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import archivey
from archivey.exceptions import (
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


def test_s81_PARTS_1_a_label_past_its_volume_end_is_truncated(
    tmp_path: Path,
) -> None:
    """S81-PARTS-1: a later volume whose ``V`` label claims more bytes than the
    volume holds raises ``TruncatedError`` naming that volume (INV-3), not a raw
    ``ValueError`` from reading past it into the next volume."""
    v1 = tmp_path / "v1.tar"
    v2 = tmp_path / "v2.tar"
    v3 = tmp_path / "v3.tar"
    v1.write_bytes(block(b"a.txt", size=512) + b"X" * 512)
    # 512-byte volume declaring a 512-byte V-label payload -> skip=1024 > size=512.
    v2.write_bytes(block(b"lbl Volume 2", size=512, typeflag=b"V"))
    v3.write_bytes(b"Z" * 2048 + b"\x00" * 1024)

    with (
        pytest.raises(TruncatedError, match="v2.tar ends inside its volume label"),
        archivey.open_archive([v1, v2, v3]) as reader,
    ):
        reader.members()


def test_s81_PARTS_2_a_volume_after_a_whole_tar_is_refused(
    tmp_path: Path,
) -> None:
    """S81-PARTS-2: a whole TAR (its end marker included) followed by a continuation
    volume from another set is refused, not listed as the first TAR alone: a volume
    after the archive's end belongs to no archive the walk read."""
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
        pytest.raises(TruncatedError),
        archivey.open_archive([whole, foreign_v2]) as reader,
    ):
        reader.members()


@pytest.mark.parametrize("continued", [True, False], ids=["m-header", "plain-header"])
def test_s81_PARTS_2_a_volume_after_a_lone_zero_block_is_refused(
    tmp_path: Path, continued: bool
) -> None:
    """S81-PARTS-2: a first volume that ends with one zero block (not a whole
    marker) and a second volume that starts with a member is refused, not read as
    the first volume alone: only the rest of a marker may follow the walk's end."""
    first = tmp_path / "v1.tar"
    first.write_bytes(block(b"a.txt", size=512) + b"A" * 512 + bytes(512))
    second = tmp_path / "v2.tar"
    head = (
        _continuation_header(b"b.bin", offset=1000, size=1024)
        if continued
        else block(b"b.bin", size=1024)
    )
    second.write_bytes(head + b"B" * 1024 + bytes(1024))
    with (
        pytest.raises((TruncatedError, UnsupportedFeatureError)),
        archivey.open_archive([first, second]) as reader,
    ):
        reader.members()


def test_s81_PARTS_3_a_volume_cut_inside_block_padding_is_truncated(
    tmp_path: Path,
) -> None:
    """S81-PARTS-3: a volume whose size is not whole 512-byte blocks (here cut
    inside a member's padding, where the join could not be checked) raises
    ``TruncatedError``: GNU tar writes whole records, so such a volume was cut or is
    not one."""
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


def test_s81_PARTS_4_a_posix_set_behind_a_label_is_unsupported(
    tmp_path: Path,
) -> None:
    """S81-PARTS-4: a POSIX-format continuation (a ``g`` header with
    ``GNU.volume.`` records) behind a ``V`` label is refused as unsupported, as it is
    without the label."""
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
