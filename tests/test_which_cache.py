"""``which`` for external tools: a miss, confirmed by a second search, is remembered
for up to ``MISS_SECONDS`` and only while ``PATH`` and its folders are unchanged, so an
archive open without the tool installed does not search ``PATH`` again each time
(issue #1872: about 950 file checks per search on a Windows runner)."""

from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from archivey.internal.backends.rar.unrar import _unrar_finder
from archivey.internal.external import which as which_module
from archivey.internal.external.cli import CliToolFinder
from archivey.internal.external.unar import _finder as _unar_finder
from archivey.internal.external.which import which


@pytest.fixture
def searches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = shutil.which

    def counting(name: str, mode: int = os.F_OK | os.X_OK, path: str | None = None):
        calls.append(name)
        return real(name, mode=mode, path=path)

    monkeypatch.setattr(which_module.shutil, "which", counting)
    which_module.clear_cache()
    return calls


def _install(folder: Path, name: str) -> Path:
    target = folder / (f"{name}.exe" if sys.platform == "win32" else name)
    target.write_bytes(b"")
    target.chmod(target.stat().st_mode | stat.S_IXUSR)
    return target


def test_a_miss_is_not_searched_again_on_the_same_path(
    tmp_path: Path, searches: list[str]
) -> None:
    path_env = os.pathsep.join([str(tmp_path / "a"), str(tmp_path / "b")])
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert which("archivey-test-tool", path_env) is None
    assert searches == ["archivey-test-tool"] * 2  # the miss, then its confirmation
    assert which("archivey-test-tool", path_env) is None
    assert len(searches) == 2  # kept: not searched again


def test_a_tool_installed_after_a_miss_is_found(
    tmp_path: Path, searches: list[str]
) -> None:
    folder = tmp_path / "bin"
    folder.mkdir()
    # Windows stamps folder times from a clock that ticks every few milliseconds:
    # an install in the same tick as the mkdir leaves the folder time unchanged
    # (the kept miss then holds until MISS_SECONDS). Backdate the folder so the
    # install is a visible change, as it is for any folder older than one tick.
    os.utime(folder, ns=(0, 0))
    assert which("archivey-test-tool", str(folder)) is None
    installed = _install(folder, "archivey-test-tool")
    found = which("archivey-test-tool", str(folder))
    assert found is not None
    assert os.path.samefile(found, installed)


def test_a_folder_created_after_a_miss_is_searched(
    tmp_path: Path, searches: list[str]
) -> None:
    folder = tmp_path / "later"
    assert which("archivey-test-tool", str(folder)) is None
    folder.mkdir()
    _install(folder, "archivey-test-tool")
    assert which("archivey-test-tool", str(folder)) is not None


def test_another_path_is_searched(tmp_path: Path, searches: list[str]) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert which("archivey-test-tool", str(tmp_path / "a")) is None
    assert which("archivey-test-tool", str(tmp_path / "b")) is None
    assert searches == ["archivey-test-tool"] * 4


def test_a_hit_is_searched_each_time(tmp_path: Path, searches: list[str]) -> None:
    _install(tmp_path, "archivey-test-tool")
    assert which("archivey-test-tool", str(tmp_path)) is not None
    assert which("archivey-test-tool", str(tmp_path)) is not None
    assert len(searches) == 2


def test_a_change_of_working_directory_is_searched_with_a_relative_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, searches: list[str]
) -> None:
    """An empty ``PATH`` entry is the working directory: ``shutil.which`` looks
    there, so a miss in one directory says nothing about another."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    _install(tmp_path / "b", "archivey-test-tool")
    path_env = str(tmp_path / "bin") + os.pathsep
    monkeypatch.chdir(tmp_path / "a")
    assert which("archivey-test-tool", path_env) is None
    monkeypatch.chdir(tmp_path / "b")
    assert which("archivey-test-tool", path_env) == shutil.which(
        "archivey-test-tool", path=path_env
    )
    assert which("archivey-test-tool", path_env) is not None


@pytest.mark.parametrize("finder", [_unar_finder, _unrar_finder], ids=["unar", "unrar"])
def test_a_tool_finder_searches_once_after_a_miss(
    tmp_path: Path,
    searches: list[str],
    monkeypatch: pytest.MonkeyPatch,
    finder: CliToolFinder,
) -> None:
    """``CliToolFinder`` goes through the cached ``which``: it fails if ``cli.py``
    calls ``shutil.which`` itself again."""
    monkeypatch.setenv("PATH", str(tmp_path))
    assert list(finder._candidates(None)) == []
    assert sorted(searches) == sorted(finder._names * 2)
    assert list(finder._candidates(None)) == []
    assert len(searches) == 2 * len(finder._names)  # kept: not searched again


def test_a_kept_miss_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, searches: list[str]
) -> None:
    """Folder times miss some installs (a tool behind a symlink whose target appears
    outside ``PATH``, a file that only gains its execute bit), so a kept miss is
    searched again after ``MISS_SECONDS``."""
    now = [1000.0]
    monkeypatch.setattr(which_module.time, "monotonic", lambda: now[0])
    folder = tmp_path / "bin"
    folder.mkdir()
    assert which("archivey-test-tool", str(folder)) is None
    now[0] += which_module.MISS_SECONDS / 2
    assert which("archivey-test-tool", str(folder)) is None
    assert len(searches) == 2
    now[0] += which_module.MISS_SECONDS
    assert which("archivey-test-tool", str(folder)) is None
    assert len(searches) == 4


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges")
def test_a_symlink_target_installed_outside_path_is_found_once_the_miss_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, searches: list[str]
) -> None:
    now = [1000.0]
    monkeypatch.setattr(which_module.time, "monotonic", lambda: now[0])
    folder = tmp_path / "bin"
    folder.mkdir()
    target = tmp_path / "opt" / "archivey-test-tool"
    (folder / "archivey-test-tool").symlink_to(target)
    assert which("archivey-test-tool", str(folder)) is None
    target.parent.mkdir()
    _install(target.parent, "archivey-test-tool")
    now[0] += which_module.MISS_SECONDS + 1
    assert which("archivey-test-tool", str(folder)) is not None


def test_a_change_of_the_current_directory_policy_is_searched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, searches: list[str]
) -> None:
    """``NoDefaultCurrentDirectoryInExePath`` decides whether Windows searches the
    working directory, so a miss seen under one setting says nothing about the
    other."""
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    assert which("archivey-test-tool", str(tmp_path)) is None
    monkeypatch.setenv("NoDefaultCurrentDirectoryInExePath", "1")
    assert which("archivey-test-tool", str(tmp_path)) is None
    assert len(searches) == 4


def test_a_hit_does_not_stat_the_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, searches: list[str]
) -> None:
    """A tool in the first folder costs what ``shutil.which`` costs: the folders
    later on ``PATH`` are not looked at."""
    stamped: list[list[str]] = []
    real = which_module._stamp
    monkeypatch.setattr(
        which_module, "_stamp", lambda folders: stamped.append(folders) or real(folders)
    )
    first = tmp_path / "first"
    first.mkdir()
    _install(first, "archivey-test-tool")
    path_env = os.pathsep.join([str(first), str(tmp_path / "later")])
    assert which("archivey-test-tool", path_env) is not None
    assert stamped == []


def test_a_tool_installed_between_the_search_and_the_stamp_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, searches: list[str]
) -> None:
    """The folder times are taken after a miss; a tool that appears between the
    search and that stamp must not be hidden by it on the next call."""
    folder = tmp_path / "bin"
    folder.mkdir()
    real = which_module._stamp
    installed: list[Path] = []

    def install_then_stamp(folders: list[str]) -> tuple[int | None, ...]:
        if not installed:
            installed.append(_install(folder, "archivey-test-tool"))
        return real(folders)

    monkeypatch.setattr(which_module, "_stamp", install_then_stamp)
    first = which("archivey-test-tool", str(folder))
    assert first is not None or which("archivey-test-tool", str(folder)) is not None
