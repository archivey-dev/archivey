"""The "Extract an upload" recipe in docs/recipes.md, run as written.

The test reads the code block from the page, so the page and the test cannot drift:
the destination gets a whole upload or nothing, and no staging folder is left behind.
"""

from __future__ import annotations

import io
import re
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from archivey import CorruptionError, ResourceLimitError
from archivey.exceptions import ExtractionError, FilterRejectionError

RECIPES = Path(__file__).resolve().parents[1] / "docs" / "recipes.md"


def _recipe() -> dict[str, Any]:
    page = RECIPES.read_text(encoding="utf-8")
    section = page.split("### Extract an upload\n", 1)[1]
    match = re.search(r"```python\n(.*?)```", section, re.DOTALL)
    assert match is not None
    namespace: dict[str, Any] = {}
    exec(compile(match.group(1), str(RECIPES), "exec"), namespace)  # noqa: S102
    return namespace


def _zip(path: Path, members: list[tuple[str, bytes]], *, damage: bytes = b"") -> Path:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in members:
            zf.writestr(name, data)
    data = bytearray(buf.getvalue())
    if damage:
        data[data.find(damage) + 10] ^= 0xFF
    path.write_bytes(bytes(data))
    return path


def _leftovers(parent: Path) -> list[str]:
    return sorted(p.name for p in parent.iterdir() if p.name.startswith(".upload-"))


def test_a_clean_upload_lands_whole(tmp_path: Path) -> None:
    extract_upload = _recipe()["extract_upload"]
    upload = _zip(tmp_path / "up.zip", [("a.txt", b"a"), ("dir/b.txt", b"b")])
    dest = tmp_path / "out" / "upload-1"
    dest.parent.mkdir()
    written = extract_upload(upload, dest)
    assert (dest / "a.txt").read_bytes() == b"a"
    assert (dest / "dir" / "b.txt").read_bytes() == b"b"
    assert _leftovers(dest.parent) == []
    # The paths returned are where the files are now, under ``dest``.
    assert dest / "a.txt" in written
    assert dest / "dir" / "b.txt" in written
    assert all(path.exists() for path in written)


_BIG = b"x" * 4096


@pytest.mark.parametrize(
    ("members", "damage", "error"),
    [
        (
            [("a.txt", b"a"), ("../evil.txt", b"e"), ("z.txt", b"z")],
            b"",
            FilterRejectionError,
        ),
        ([("a.txt", b"a"), ("big.bin", _BIG), ("z.txt", b"z")], _BIG, CorruptionError),
        # Names that differ only by case collide on every OS (ADR 0013).
        ([("a.txt", b"a"), ("A.txt", b"b")], b"", ExtractionError),
    ],
    ids=["refused", "damaged", "same-path"],
)
def test_a_bad_upload_leaves_nothing(
    tmp_path: Path, members: list[tuple[str, bytes]], damage: bytes, error: type
) -> None:
    extract_upload = _recipe()["extract_upload"]
    upload = _zip(tmp_path / "up.zip", members, damage=damage)
    parent = tmp_path / "out"
    parent.mkdir()
    dest = parent / "upload-1"
    with pytest.raises(error):
        extract_upload(upload, dest)
    assert not dest.exists()
    assert _leftovers(parent) == []


def test_an_upload_over_a_limit_leaves_nothing(tmp_path: Path) -> None:
    namespace = _recipe()
    upload = _zip(tmp_path / "up.zip", [(f"f{i}.txt", b"x") for i in range(10_001)])
    parent = tmp_path / "out"
    parent.mkdir()
    with pytest.raises(ResourceLimitError):
        namespace["extract_upload"](upload, parent / "upload-1")
    assert list(parent.iterdir()) == []


def test_an_empty_destination_is_replaced_except_on_windows(tmp_path: Path) -> None:
    extract_upload = _recipe()["extract_upload"]
    upload = _zip(tmp_path / "up.zip", [("a.txt", b"a")])
    dest = tmp_path / "upload-1"
    dest.mkdir()
    if sys.platform == "win32":
        with pytest.raises(OSError):
            extract_upload(upload, dest)
        assert list(dest.iterdir()) == []
    else:
        assert extract_upload(upload, dest) == [dest / "a.txt"]
        assert (dest / "a.txt").read_bytes() == b"a"
    assert _leftovers(tmp_path) == []


def test_an_existing_destination_is_not_touched(tmp_path: Path) -> None:
    extract_upload = _recipe()["extract_upload"]
    upload = _zip(tmp_path / "up.zip", [("a.txt", b"a")])
    dest = tmp_path / "upload-1"
    dest.mkdir()
    (dest / "mine.txt").write_bytes(b"mine")
    with pytest.raises(OSError):
        extract_upload(upload, dest)
    assert sorted(p.name for p in dest.iterdir()) == ["mine.txt"]
    assert _leftovers(tmp_path) == []


def test_a_failed_cleanup_keeps_the_extraction_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A staging folder that cannot be removed (a read-only file on Windows) leaves the
    # extraction's error as the one raised, with a note naming the folder.
    namespace = _recipe()
    upload = _zip(tmp_path / "up.zip", [("a.txt", b"a"), ("../evil.txt", b"e")])
    parent = tmp_path / "out"
    parent.mkdir()

    def refuse(path: object) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(namespace["shutil"], "rmtree", refuse)
    with pytest.raises(FilterRejectionError) as caught:
        namespace["extract_upload"](upload, parent / "upload-1")
    (note,) = caught.value.__notes__
    assert "was not removed" in note
    assert "PermissionError" in note
