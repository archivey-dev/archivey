"""``which`` for external tools: a miss is remembered until ``PATH`` or a folder on
it changes, so an archive open without the tool installed does not search ``PATH``
again each time (issue #1872: about 950 file checks per search on a Windows runner)."""

from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from archivey.internal.external import which as which_module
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
    assert which("archivey-test-tool", path_env) is None
    assert searches == ["archivey-test-tool"]


def test_a_tool_installed_after_a_miss_is_found(
    tmp_path: Path, searches: list[str]
) -> None:
    folder = tmp_path / "bin"
    folder.mkdir()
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
    assert searches == ["archivey-test-tool", "archivey-test-tool"]


def test_a_hit_is_searched_each_time(tmp_path: Path, searches: list[str]) -> None:
    _install(tmp_path, "archivey-test-tool")
    assert which("archivey-test-tool", str(tmp_path)) is not None
    assert which("archivey-test-tool", str(tmp_path)) is not None
    assert len(searches) == 2


def test_rar_and_unar_lookups_use_it() -> None:
    """The finders that run at each RAR open go through the cached ``which``."""
    from archivey.internal.backends import rar_unrar
    from archivey.internal.external import cli

    for module in (rar_unrar, cli):
        assert "shutil.which(" not in Path(module.__file__).read_text(encoding="utf-8")
