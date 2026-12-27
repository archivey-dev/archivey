"""``RunPaths`` on its own: where a path physically is, and which paths go through a
symlink the run made. The extraction tests cover it through whole runs; these hold its
own rules with nothing but a temporary folder."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from archivey.internal.link_watch import LinkWatch
from archivey.internal.run_paths import RunPaths

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="makes symlinks without asking for the privilege"
)


def _paths(dest: Path) -> RunPaths:
    root = dest.resolve()
    return RunPaths(dest, root, LinkWatch(root, None))


def test_a_plain_path_is_where_it_is_spelled(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "d").mkdir()
    path = tmp_path / "d" / "f"
    assert paths.physical_rel(path) == "d/f"
    # The common case hands back the same object, not an equal one.
    assert paths.physical_path(path) is path
    assert paths.rel_name(path) == "d/f"


def test_a_callers_symlink_in_the_parent_is_resolved(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "d").mkdir()
    os.symlink("d", tmp_path / "s")
    assert paths.physical_path(tmp_path / "s" / "f") == tmp_path / "d" / "f"
    assert paths.physical_key(tmp_path / "s" / "f") == paths.physical_key(
        tmp_path / "d" / "f"
    )
    # The last component is not followed: the link's own place is its name.
    assert paths.physical_path(tmp_path / "s") == tmp_path / "s"


def test_a_parent_outside_the_destination_has_no_physical_place(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    (tmp_path / "outside").mkdir()
    os.symlink(tmp_path / "outside", dest / "out")
    paths = _paths(dest)
    path = dest / "out" / "f"
    assert paths.physical_rel(path) is None
    assert paths.physical_path(path) is path


def test_a_cached_parent_is_kept_until_a_symlink_changes(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    os.symlink("a", tmp_path / "s")
    assert paths.physical_rel(tmp_path / "s" / "f") == "a/f"
    os.unlink(tmp_path / "s")
    os.symlink("b", tmp_path / "s")
    # Still the cached answer: the caller of ``RunPaths`` reports each link change.
    assert paths.physical_rel(tmp_path / "s" / "g") == "a/g"
    paths.resolutions_changed()
    assert paths.physical_rel(tmp_path / "s" / "g") == "b/g"


def test_a_path_through_a_symlink_the_run_made(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "e").mkdir()
    assert not paths.has_run_symlinks()
    os.symlink("e", tmp_path / "s")
    paths.resolutions_changed(created=True)
    paths.record_run_symlink(tmp_path / "s")
    assert paths.has_run_symlinks()
    assert paths.goes_through_run_link(os.fspath(tmp_path / "s"))
    assert paths.goes_through_run_link(os.fspath(tmp_path / "s" / "deeper"))
    assert not paths.goes_through_run_link(os.fspath(tmp_path / "e"))


def test_a_callers_symlink_is_not_the_runs(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "e").mkdir()
    os.symlink("e", tmp_path / "callers")
    os.symlink("e", tmp_path / "s")
    paths.record_run_symlink(tmp_path / "s")
    assert not paths.goes_through_run_link(os.fspath(tmp_path / "callers"))


def test_a_run_symlink_moved_away_no_longer_counts(tmp_path: Path) -> None:
    """The link keeps its inode at the new name, but is no longer where the run made
    it, so a path through the new name is not through the run's link."""
    paths = _paths(tmp_path)
    (tmp_path / "e").mkdir()
    os.symlink("e", tmp_path / "s")
    paths.record_run_symlink(tmp_path / "s")
    assert paths.goes_through_run_link(os.fspath(tmp_path / "s"))
    os.rename(tmp_path / "s", tmp_path / "t")
    paths.resolutions_changed()
    assert not paths.goes_through_run_link(os.fspath(tmp_path / "t"))
    assert not paths.goes_through_run_link(os.fspath(tmp_path / "t" / "deeper"))


def test_a_directory_at_the_run_symlinks_name_is_not_a_run_link(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "e").mkdir()
    os.symlink("e", tmp_path / "s")
    paths.record_run_symlink(tmp_path / "s")
    os.unlink(tmp_path / "s")
    (tmp_path / "s").mkdir()
    paths.resolutions_changed()
    assert not paths.goes_through_run_link(os.fspath(tmp_path / "s"))
