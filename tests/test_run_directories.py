"""``RunDirectories`` on its own: which directories a run made, under any spelling,
and the directory metadata that waits for the end of the run."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from archivey.internal.link_watch import LinkWatch
from archivey.internal.run_directories import RunDirectories
from archivey.internal.run_paths import RunPaths
from archivey.types import ArchiveMember, MemberType

needs_symlinks = pytest.mark.skipif(
    sys.platform == "win32", reason="makes symlinks without asking for the privilege"
)


def _dirs(dest: Path) -> RunDirectories:
    root = dest.resolve()
    return RunDirectories(RunPaths(dest, root, LinkWatch(root, None)))


def _member(name: str) -> ArchiveMember:
    return ArchiveMember(type=MemberType.DIRECTORY, name=name)


def _is_ours(dirs: RunDirectories, path: Path) -> bool:
    return dirs.is_ours(path, os.lstat(path))


def test_only_a_noted_directory_is_the_runs(tmp_path: Path) -> None:
    dirs = _dirs(tmp_path)
    (tmp_path / "made").mkdir()
    (tmp_path / "callers").mkdir()
    assert not dirs.made_any_like(tmp_path / "made")
    dirs.note(tmp_path / "made")
    assert dirs.made_any_like(tmp_path / "made")
    assert _is_ours(dirs, tmp_path / "made")
    assert not dirs.made_any_like(tmp_path / "callers")
    assert not _is_ours(dirs, tmp_path / "callers")


@needs_symlinks
def test_a_run_directory_is_known_through_a_callers_symlink(tmp_path: Path) -> None:
    dirs = _dirs(tmp_path)
    (tmp_path / "real").mkdir()
    os.symlink("real", tmp_path / "link")
    (tmp_path / "link" / "d").mkdir()
    dirs.note(tmp_path / "link" / "d")
    assert _is_ours(dirs, tmp_path / "real" / "d")


def test_a_case_variant_is_another_directory_where_the_disk_says_so(
    tmp_path: Path,
) -> None:
    dirs = _dirs(tmp_path)
    (tmp_path / "d").mkdir()
    dirs.note(tmp_path / "d")
    try:
        (tmp_path / "D").mkdir()
    except FileExistsError:
        # One directory under both spellings: it is the run's under either.
        assert _is_ours(dirs, tmp_path / "D")
        return
    # Two directories share the folded key; the one the run did not make is not its.
    assert dirs.made_any_like(tmp_path / "D")
    assert not _is_ours(dirs, tmp_path / "D")


def test_deferred_metadata_comes_back_deepest_first(tmp_path: Path) -> None:
    dirs = _dirs(tmp_path)
    for name in ("a", "a/b", "a/b/c", "x"):
        (tmp_path / name).mkdir()
    members = {name: _member(name) for name in ("a", "a/b/c", "x", "a/b")}
    for name, member in members.items():
        dirs.defer_metadata(tmp_path / name, member)
    pending = dirs.pending_deepest_first()
    # Equal depths keep the order they were written in.
    assert [member.name for _, _, member in pending] == ["a/b/c", "a/b", "a", "x"]
    path, identity, _ = pending[0]
    st = os.lstat(tmp_path / "a" / "b" / "c")
    assert path == tmp_path / "a" / "b" / "c"
    assert identity == (st.st_dev, st.st_ino)
    dirs.clear_pending()
    assert dirs.pending_deepest_first() == []


def test_a_directory_that_is_not_there_defers_nothing(tmp_path: Path) -> None:
    dirs = _dirs(tmp_path)
    dirs.defer_metadata(tmp_path / "missing", _member("missing"))
    assert dirs.pending_deepest_first() == []


def test_a_directory_written_again_takes_the_later_member(tmp_path: Path) -> None:
    dirs = _dirs(tmp_path)
    (tmp_path / "a").mkdir()
    first, later = _member("a"), _member("a")
    dirs.defer_metadata(tmp_path / "a", first)
    dirs.defer_metadata(tmp_path / "a", later)
    ((_, _, kept),) = dirs.pending_deepest_first()
    assert kept is later


def test_case_variants_come_back_in_the_order_last_written(tmp_path: Path) -> None:
    dirs = _dirs(tmp_path)
    (tmp_path / "d").mkdir()
    try:
        (tmp_path / "D").mkdir()
    except FileExistsError:
        pytest.skip("the filesystem folds case: one directory, one entry")
    dirs.defer_metadata(tmp_path / "d", _member("d"))
    dirs.defer_metadata(tmp_path / "D", _member("D"))
    dirs.defer_metadata(tmp_path / "d", _member("d"))
    assert [member.name for _, _, member in dirs.pending_deepest_first()] == ["D", "d"]
    # Removing one leaves the other, which is still on disk.
    os.rmdir(tmp_path / "D")
    dirs.drop_pending(tmp_path / "D")
    assert [member.name for _, _, member in dirs.pending_deepest_first()] == ["d"]


def test_a_removed_directory_drops_its_metadata(tmp_path: Path) -> None:
    dirs = _dirs(tmp_path)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    dirs.defer_metadata(tmp_path / "a", _member("a"))
    dirs.defer_metadata(tmp_path / "b", _member("b"))
    dirs.drop_pending(tmp_path / "a")
    dirs.drop_pending(tmp_path / "never deferred")
    assert [member.name for _, _, member in dirs.pending_deepest_first()] == ["b"]


def test_handing_over_changes_the_member_and_nothing_else(tmp_path: Path) -> None:
    dirs = _dirs(tmp_path)
    (tmp_path / "a").mkdir()
    (tmp_path / "callers").mkdir()
    dirs.defer_metadata(tmp_path / "a", _member("a"))
    ((path, identity, _),) = dirs.pending_deepest_first()
    heir = _member("a")
    dirs.hand_pending_to(tmp_path / "a", heir)
    assert dirs.pending_deepest_first() == [(path, identity, heir)]
    # A directory with nothing waiting is the caller's: it gets none.
    dirs.hand_pending_to(tmp_path / "callers", _member("callers"))
    assert len(dirs.pending_deepest_first()) == 1
