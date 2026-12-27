"""The first examples a user copies, run as written.

They are the "Read a member" and "Read everything in one pass" blocks of docs/index.md,
the main block of docs/cheat-sheet.md and the README's. Each block runs on its own, in a
folder holding the archives it names, because a reader copies one block: a block that
uses an archive an earlier one opened fails here.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import re
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

BEACH = b"beach"
VIDEO = b"video" * 1000
NOTES = b"notes"


def _blocks(page: str, start: str, end: str) -> list[str]:
    """The Python blocks of ``page`` after the line ``start`` (from the top when it is
    empty) and before ``end``."""
    text = (ROOT / page).read_text(encoding="utf-8")
    after = text.split(start + "\n", 1)[1] if start else text
    section = after.split(end, 1)[0]
    blocks = re.findall(r"```python\n(.*?)```", section, re.DOTALL)
    assert blocks, f"{page} has no Python block under {start!r}"
    return blocks


def _run(code: str) -> None:
    # The page imports archivey in its first block, and a section can leave it out.
    exec(compile("import archivey\n" + code, "<docs>", "exec"), {})  # noqa: S102


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The working folder, holding every file the examples open."""
    files = {
        "holiday/beach.jpg": BEACH,
        "holiday/video.mp4": VIDEO,
        "notes.txt": NOTES,
    }
    for name in ("photos.zip", "download.zip", "untrusted.zip"):
        with zipfile.ZipFile(tmp_path / name, "w") as zf:
            for member, data in files.items():
                zf.writestr(member, data)
    for name in ("photos.tar.gz", "backup.tar.gz"):
        with tarfile.open(tmp_path / name, "w:gz") as tf:
            folder_info = tarfile.TarInfo("holiday")
            folder_info.type = tarfile.DIRTYPE
            tf.addfile(folder_info)
            for member, data in files.items():
                info = tarfile.TarInfo(member)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    (tmp_path / "notes.txt.gz").write_bytes(gzip.compress(NOTES))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _hash_lines() -> list[str]:
    return [
        f"{name} {hashlib.sha256(data).hexdigest()}"
        for name, data in (
            ("holiday/beach.jpg", BEACH),
            ("holiday/video.mp4", VIDEO),
            ("notes.txt", NOTES),
        )
    ]


def test_home_page_read_a_member(folder: Path) -> None:
    for block in _blocks("docs/index.md", "## Read a member", "\n## "):
        _run(block)
    assert (folder / "video.mp4").read_bytes() == VIDEO


def test_home_page_read_everything(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for block in _blocks("docs/index.md", "## Read everything in one pass", "\n## "):
        _run(block)
    assert capsys.readouterr().out.splitlines() == _hash_lines()


@pytest.mark.parametrize(
    ("page", "start", "end"),
    [
        ("docs/cheat-sheet.md", "## The main calls", "\n## "),
        ("README.md", "", "\n## Documentation"),
    ],
)
def test_main_block(
    folder: Path,
    capsys: pytest.CaptureFixture[str],
    page: str,
    start: str,
    end: str,
) -> None:
    for block in _blocks(page, start, end):
        _run(block)
    out = capsys.readouterr().out.splitlines()
    assert [line for line in out if line in _hash_lines()] == _hash_lines()
    assert (folder / "out" / "notes.txt").read_bytes() == NOTES
