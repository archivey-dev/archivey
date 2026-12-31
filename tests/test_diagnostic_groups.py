"""Every diagnostic code has exactly one group, and the groups agree with STRICT.

A code added without a group fails here, so each new code gets a deliberate choice of
what it tells the caller.
"""

from __future__ import annotations

import io
import re
import struct
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

import archivey
from archivey.diagnostics import (
    ARCHIVE_INTEGRITY_CODES,
    DiagnosticCode,
    DiagnosticGroup,
)
from archivey.exceptions import CorruptionError


@pytest.mark.parametrize("code", list(DiagnosticCode), ids=str)
def test_every_code_has_a_group(code: DiagnosticCode) -> None:
    assert isinstance(code.group, DiagnosticGroup)


def test_every_group_holds_a_code() -> None:
    assert {code.group for code in DiagnosticCode} == set(DiagnosticGroup)


def test_damage_codes_are_all_strict() -> None:
    damage = {code for code in DiagnosticCode if code.group is DiagnosticGroup.DAMAGE}
    assert damage <= ARCHIVE_INTEGRITY_CODES


def test_strict_codes_outside_damage_are_the_listed_exceptions() -> None:
    # STRICT also refuses three name codes, and an archive with no members whose
    # format only the file name gave. None of them means the listing is incomplete or
    # a member's data or fields are wrong.
    outside = {
        code
        for code in ARCHIVE_INTEGRITY_CODES
        if code.group is not DiagnosticGroup.DAMAGE
    }
    assert outside == {
        DiagnosticCode.MEMBER_NAME_NORMALIZED,
        DiagnosticCode.MEMBER_NAME_BIDI_CONTROL,
        DiagnosticCode.MEMBER_NAME_ZERO_WIDTH_CHARACTER,
        DiagnosticCode.EXTENSION_FORMAT_UNCONFIRMED,
    }


# The loop check under "Damaged or possibly incomplete" in
# docs/errors-and-diagnostics.md, run from the page.

PAGE = Path(__file__).resolve().parents[1] / "docs" / "errors-and-diagnostics.md"


def _recipe_code() -> str:
    section = PAGE.read_text(encoding="utf-8").split(
        "### Damaged or possibly incomplete\n", 1
    )[1]
    blocks = re.findall(r"```python\n(.*?)```", section, re.DOTALL)
    (loop_check,) = (block for block in blocks if "damaged = " in block)
    return loop_check


def _run_recipe(reader: archivey.ArchiveReader) -> bool:
    whole = reader.verify_all().ok
    namespace: dict[str, Any] = {"reader": reader}
    exec(compile(_recipe_code(), str(PAGE), "exec"), namespace)  # noqa: S102
    assert whole is not namespace["damaged"]
    return namespace["damaged"]


@pytest.fixture
def cut_tar(tmp_path: Path) -> Path:
    path = tmp_path / "cut.tar"
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as tf:
        for name in ("a.txt", "b.txt"):
            info = tarfile.TarInfo(name)
            info.size = 3
            tf.addfile(info, io.BytesIO(b"abc"))
    path.write_bytes(path.read_bytes()[:1024])  # header + data block of a.txt only
    return path


def test_recipe_flags_a_tar_cut_between_members(cut_tar: Path) -> None:
    with archivey.open_archive(cut_tar) as reader:
        assert _run_recipe(reader)


def test_recipe_flags_the_cut_after_an_earlier_listing(cut_tar: Path) -> None:
    with archivey.open_archive(cut_tar) as reader:
        reader.members()
        assert _run_recipe(reader)


def test_the_check_flags_the_cut_after_a_streaming_pass(cut_tar: Path) -> None:
    with archivey.open_archive(cut_tar, streaming=True) as reader:
        for _member, stream in reader.stream_members():
            if stream is not None:
                stream.read()
        assert any(
            code.group is DiagnosticGroup.DAMAGE for code in reader.diagnostics.counts
        )


def test_a_bad_checksum_raises_from_the_streaming_read(tmp_path: Path) -> None:
    # The page says a member whose data fails its check raises from its read in a
    # stream_members() pass rather than leaving a diagnostic, so the pass's error
    # counts as damage too.
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.txt", b"damaged\n" * 4000)
    raw = bytearray(path.read_bytes())
    for at in (raw.index(b"PK\x03\x04") + 14, raw.index(b"PK\x01\x02") + 16):
        (crc,) = struct.unpack_from("<I", raw, at)
        struct.pack_into("<I", raw, at, crc ^ 0xFFFFFFFF)
    path.write_bytes(bytes(raw))
    with archivey.open_archive(path, streaming=True) as reader:
        with pytest.raises(CorruptionError):
            for _member, stream in reader.stream_members():
                if stream is not None:
                    stream.read()
        assert not any(
            code.group is DiagnosticGroup.DAMAGE for code in reader.diagnostics.counts
        )


def test_recipe_passes_a_whole_archive_with_a_bidi_name(tmp_path: Path) -> None:
    path = tmp_path / "bidi.tar"
    with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as tf:
        info = tarfile.TarInfo("photo\u202egnp.exe")
        info.size = 3
        tf.addfile(info, io.BytesIO(b"abc"))
    with archivey.open_archive(path) as reader:
        assert not _run_recipe(reader)
        assert DiagnosticCode.MEMBER_NAME_BIDI_CONTROL in reader.diagnostics.counts
