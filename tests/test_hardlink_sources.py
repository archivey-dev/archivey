"""``HardlinkSources`` on its own: which paths hold each hardlink source's content.
The extraction tests cover it through whole runs; these hold its own rules with a
temporary folder and a bomb tracker."""

from __future__ import annotations

from pathlib import Path

import pytest

from archivey.internal.bomb_tracker import BombTracker
from archivey.internal.hardlink_sources import HardlinkSources, HeldLink
from archivey.types import ArchiveMember, MemberType


def _sources() -> tuple[HardlinkSources, BombTracker]:
    tracker = BombTracker(max_bytes=None, max_ratio=None)
    return HardlinkSources(tracker), tracker


def _file(path: Path, data: bytes = b"data") -> Path:
    path.write_bytes(data)
    return path


def _refunded(tracker: BombTracker) -> int:
    return tracker._refunded_bytes


def test_paths_are_kept_oldest_first(tmp_path: Path) -> None:
    sources, _ = _sources()
    a, b = _file(tmp_path / "a"), _file(tmp_path / "b")
    assert not sources.has_path(1)
    assert list(sources.paths_of(1)) == []
    sources.record(1, a)
    sources.record(1, b)
    assert sources.has_path(1)
    assert list(sources.paths_of(1)) == [a, b]
    # Recorded again, a path moves to the newest place.
    sources.record(1, a)
    assert list(sources.paths_of(1)) == [b, a]
    assert sources.source_at(a) == 1
    assert set(sources.all_paths()) == {a, b}


def test_a_path_belongs_to_one_source(tmp_path: Path) -> None:
    sources, _ = _sources()
    a = _file(tmp_path / "a")
    sources.record(1, a)
    sources.record(2, a)
    assert not sources.has_path(1)
    assert list(sources.paths_of(2)) == [a]
    assert sources.source_at(a) == 2


def test_a_forgotten_path_remembers_its_source_until_recorded_again(
    tmp_path: Path,
) -> None:
    sources, _ = _sources()
    a = _file(tmp_path / "a")
    sources.record(1, a)
    sources.forget(a)
    assert not sources.has_path(1)
    assert sources.source_at(a) is None
    assert sources.forgotten_source_at(a) == 1
    sources.record(1, a)
    assert sources.forgotten_source_at(a) is None


def test_a_file_replaced_under_the_same_name_is_not_current(tmp_path: Path) -> None:
    sources, _ = _sources()
    a, b = _file(tmp_path / "a"), _file(tmp_path / "b")
    sources.record(1, a)
    sources.record(1, b)
    assert sources.is_current(b)
    # Another file takes ``b``'s name without ``forget`` being told. The old file is
    # kept under another name, so the new one cannot reuse its inode number.
    b.rename(tmp_path / "kept")
    _file(b, b"other")
    assert not sources.is_current(b)
    sources.drop_replaced(1)
    assert list(sources.paths_of(1)) == [a]


def test_a_directory_at_the_name_is_not_current(tmp_path: Path) -> None:
    sources, _ = _sources()
    a = _file(tmp_path / "a")
    sources.record(1, a)
    a.unlink()
    a.mkdir()
    assert not sources.is_current(a)


def test_superseded_bytes_count_while_a_path_holds_them(tmp_path: Path) -> None:
    sources, tracker = _sources()
    a = _file(tmp_path / "a")
    sources.record(1, a)
    sources.supersede(1, 100, counted=True)
    # The last path going refunds the bytes.
    sources.forget(a)
    assert _refunded(tracker) == 100
    # A path that holds them again counts them again.
    sources.record(1, a)
    assert _refunded(tracker) == 0
    # Dropped, they are no longer followed.
    sources.drop_superseded(1)
    sources.forget(a)
    assert _refunded(tracker) == 0


def _held_link(path: Path) -> HeldLink:
    member = ArchiveMember(name="link", type=MemberType.HARDLINK)
    st = path.lstat()
    return HeldLink(0, 1, member, member, path, path, (st.st_dev, st.st_ino))


def test_a_placeholder_ends_when_something_else_goes_to_its_name(
    tmp_path: Path,
) -> None:
    sources, _ = _sources()
    place = _file(tmp_path / "link", b"")
    link = _held_link(place)
    sources.record(1, place)
    sources.note_placeholder(link)
    assert link.live and link.is_placeholder_file()
    sources.forget(place)
    assert not link.live


def test_a_stale_placeholder_whose_file_is_intact_stays_live(tmp_path: Path) -> None:
    sources, _ = _sources()
    place = _file(tmp_path / "link", b"")
    link = _held_link(place)
    sources.record(1, place)
    sources.note_placeholder(link)
    sources.forget_stale(place)
    assert not sources.has_path(1)
    assert link.live


def test_a_filled_file_is_not_a_placeholder(tmp_path: Path) -> None:
    place = _file(tmp_path / "link", b"")
    link = _held_link(place)
    place.write_bytes(b"filled")
    assert not link.is_placeholder_file()


def test_the_paths_of_a_source_are_a_live_view_that_cannot_be_written(
    tmp_path: Path,
) -> None:
    sources, _ = _sources()
    a, b = _file(tmp_path / "a"), _file(tmp_path / "b")
    sources.record(1, a)
    view = sources.paths_of(1)
    sources.record(1, b)
    assert list(view) == [a, b]
    assert list(reversed(view)) == [b, a]
    for write in (lambda: view.clear(), lambda: view.pop(a)):  # type: ignore[attr-defined]
        with pytest.raises(AttributeError):
            write()
    with pytest.raises(TypeError):
        view[a] = "x"  # type: ignore[index]
    # The record is whole: the path is still found, and can be forgotten.
    assert sources.source_at(a) == 1
    sources.forget(a)
    assert list(sources.paths_of(1)) == [b]
