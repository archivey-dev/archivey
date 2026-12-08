"""Extracting without ``-d``: the smart destination and the single-root hoist.

Cases the S80 sweep found (#1974): a symlink target spelled with ``\\`` on POSIX, a
top-level name with ``%``, and a root that holds a child of its own name.
"""

from __future__ import annotations

import io
import os
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from archivey.cli.exit_codes import EXIT_OK
from archivey.cli.main import main


def _tar(path: Path, entries: list[tarfile.TarInfo | tuple[str, bytes]]) -> Path:
    with tarfile.open(path, "w") as tf:
        for entry in entries:
            if isinstance(entry, tarfile.TarInfo):
                tf.addfile(entry)
            else:
                name, data = entry
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return path


def _dir(name: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    return info


def _symlink(name: str, target: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tarfile.SYMTYPE
    info.linkname = target
    return info


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX symlink target")
@pytest.mark.parametrize(
    "target",
    [r"\a/../../../pkg/secret", r"a\b\c/../../../pkg/secret"],
    ids=["leading-backslash", "embedded-backslash"],
)
@pytest.mark.parametrize("dry_run", [False, True], ids=["run", "dry-run"])
def test_the_hoist_keeps_a_link_whose_backslashes_are_not_separators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, dry_run: bool
) -> None:
    """On POSIX ``\\`` is a name character, so ``top/\\a/../../../pkg/secret`` climbs
    three levels from ``top/``. It stays in the wrapper ``pkg/``; moved up one level, it
    would point outside the working directory, so the tree stays in the wrapper."""
    monkeypatch.chdir(tmp_path)
    archive = _tar(tmp_path / "pkg.tar", [_dir("top"), _symlink("top/escape", target)])
    err = io.StringIO()
    args = ["extract", str(archive), "--policy", "trusted"]
    code = main([*args, "--dry-run"] if dry_run else args, out=io.StringIO(), err=err)
    assert code == EXIT_OK, err.getvalue()
    assert "keep in pkg/" in err.getvalue() or "kept in pkg/" in err.getvalue(), (
        err.getvalue()
    )
    if not dry_run:
        link = tmp_path / "pkg" / "top" / "escape"
        assert os.readlink(link) == target
        assert not (tmp_path / "top").exists()


def test_a_percent_top_level_name_never_replaces_its_escaped_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``100%/a?b`` is written as ``100%25/a%3Fb``: the policy escapes every ``%`` of a
    name once any of its characters needs escaping. The operator's ``100%25`` must
    survive ``--overwrite replace`` without ``-d``."""
    monkeypatch.chdir(tmp_path)
    victim = tmp_path / "100%25"
    victim.write_text("operator-owned")
    archive = tmp_path / "pkg.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("100%/a?b", b"archive-data")
    err = io.StringIO()
    code = main(
        ["extract", str(archive), "--overwrite", "replace"], out=io.StringIO(), err=err
    )
    assert code == EXIT_OK, err.getvalue()
    assert victim.read_text() == "operator-owned"


def test_a_percent_top_level_name_split_in_two_stays_in_one_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``100%/ok.txt`` is written as stored and ``100%/a?b`` as ``100%25/a%3Fb``: one
    top-level name in the archive, two on disk. They stay together in the wrapper."""
    monkeypatch.chdir(tmp_path)
    archive = tmp_path / "pkg.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("100%/ok.txt", b"a")
        zf.writestr("100%/a?b", b"b")
    err = io.StringIO()
    code = main(["extract", str(archive)], out=io.StringIO(), err=err)
    assert code == EXIT_OK, err.getvalue()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["pkg", "pkg.zip"]
    assert sorted(p.name for p in (tmp_path / "pkg").iterdir()) == ["100%", "100%25"]


@pytest.mark.parametrize("dry_run", [False, True], ids=["run", "dry-run"])
def test_the_hoist_lifts_a_root_that_holds_a_child_of_its_own_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """``foo.tar`` holding ``foo/a.txt`` and ``foo/foo/__init__.py``, the usual Python
    package layout: the wrapper ``foo/`` and its root ``foo/`` become one. The dry run
    predicted this before the fix too; its case keeps the two runs in step."""
    monkeypatch.chdir(tmp_path)
    archive = _tar(
        tmp_path / "foo.tar", [("foo/a.txt", b"a"), ("foo/foo/__init__.py", b"x")]
    )
    err = io.StringIO()
    args = ["extract", str(archive)]
    code = main([*args, "--dry-run"] if dry_run else args, out=io.StringIO(), err=err)
    assert code == EXIT_OK, err.getvalue()
    assert "remove wrapper; content at foo/" in err.getvalue() or (
        "removed wrapper; content at foo/" in err.getvalue()
    ), err.getvalue()
    if not dry_run:
        assert (tmp_path / "foo" / "a.txt").read_bytes() == b"a"
        assert (tmp_path / "foo" / "foo" / "__init__.py").read_bytes() == b"x"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["foo", "foo.tar"]
