"""The "Hash an archive from a pipe" recipe in docs/recipes.md, run as written.

The test reads the code block from the page, so the page and the test cannot drift. The
TAR holds an earlier copy of a name a later member replaces, whose hash the loop takes
before it can know that, and a symlink, which has no data to hash.
"""

from __future__ import annotations

import hashlib
import io
import re
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from archivey import CorruptionError

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

RECIPES = Path(__file__).resolve().parents[1] / "docs" / "recipes.md"


def _recipe_code() -> str:
    page = RECIPES.read_text(encoding="utf-8")
    section = page.split("### Hash an archive from a pipe\n", 1)[1]
    match = re.search(r"```python\n(.*?)```", section, re.DOTALL)
    assert match is not None
    return match.group(1)


class _Pipe(io.RawIOBase):
    """A forward-only byte stream, as ``sys.stdin.buffer`` is when a pipe feeds it."""

    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: WriteableBuffer, /) -> int:
        return self._data.readinto(buffer)


def _run(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    stdin = io.TextIOWrapper(io.BufferedReader(_Pipe(data)))
    monkeypatch.setattr(sys, "stdin", stdin)
    exec(compile(_recipe_code(), str(RECIPES), "exec"), {})  # noqa: S102


def _tar() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in (("a.txt", b"old"), ("b.txt", b"b"), ("a.txt", b"new")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
            if name == "b.txt":
                link = tarfile.TarInfo("link")
                link.type = tarfile.SYMTYPE
                link.linkname = "a.txt"
                tf.addfile(link)
    return buf.getvalue()


def test_prints_the_current_files(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(monkeypatch, _tar())

    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        f"{hashlib.sha256(b'b').hexdigest()} b.txt",
        f"{hashlib.sha256(b'new').hexdigest()} a.txt",
    ]


def test_a_zip_prints_its_files_and_not_its_links(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", b"a")
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        zf.writestr(link, b"a.txt")
    _run(monkeypatch, buf.getvalue())

    lines = capsys.readouterr().out.splitlines()
    assert lines == [f"{hashlib.sha256(b'a').hexdigest()} a.txt"]


def test_a_cut_archive_raises_instead_of_printing_a_partial_list(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _tar()
    with pytest.raises(CorruptionError):
        _run(monkeypatch, data[: data.index(b"new") + 2])
    assert capsys.readouterr().out == ""
