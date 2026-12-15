"""The "Hash an archive from a pipe" recipe in docs/recipes.md, run as written.

The test reads the code block from the page, so the page and the test cannot drift. The
ZIP holds the three members a hash taken inside the loop gets wrong: a symlink that
looks like a file until the index, an earlier copy of a name a later member replaces,
and a member the index does not list.
"""

from __future__ import annotations

import hashlib
import io
import re
import sys
import warnings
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


def _zip() -> bytes:
    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter(
            "ignore", UserWarning
        )  # zipfile warns on the repeated name
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a.txt", b"old")
            link = zipfile.ZipInfo("link")
            link.create_system = 3
            link.external_attr = 0o120777 << 16
            zf.writestr(link, b"a.txt")
            zf.writestr("unlisted.txt", b"not in the index")
            zf.writestr("a.txt", b"new")
            # Leave one member's data in place but drop its central directory entry.
            dropped = next(i for i in zf.filelist if i.filename == "unlisted.txt")
            zf.filelist.remove(dropped)
    return buf.getvalue()


def test_prints_the_current_files_after_the_index_settles_them(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(monkeypatch, _zip())

    lines = capsys.readouterr().out.splitlines()
    assert lines == [f"{hashlib.sha256(b'new').hexdigest()} a.txt"]


def test_a_cut_archive_raises_instead_of_printing_a_partial_list(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _zip()
    with pytest.raises(CorruptionError):
        _run(monkeypatch, data[: data.rindex(b"PK\x01\x02")])
    assert capsys.readouterr().out == ""


def test_a_file_the_pass_gave_as_a_directory_is_reported_not_hashed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The local header names a directory ``d/``; the central directory makes it a file.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(zipfile.ZipInfo("d/"), b"")
        entry = zf.filelist[0]
        entry.filename = "d"
        entry.create_system = 3
        entry.external_attr = 0o100644 << 16
    _run(monkeypatch, buf.getvalue())

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == ["not hashed: d"]
