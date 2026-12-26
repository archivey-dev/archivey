"""What a landing did on disk decides what the run records about the old entry.

A failed atomic replacement leaves the old file in place, so the run still offers it as
a hardlink source, and a held link's placeholder there stays to be filled. A held
link that fails in the second pass keeps the facts its first pass recorded: the path
it asked for and the entry it collided with.
"""

from __future__ import annotations

import errno
import io
import os
import tarfile
from pathlib import Path

import pytest

from archivey.internal import extraction as extraction_module
from archivey.internal.extraction import ExtractionCoordinator
from archivey.types import ExtractionStatus
from tests.extract_util import open_and_extract


def _add_file(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def _add_hardlink(tar: tarfile.TarFile, name: str, target: str) -> None:
    info = tarfile.TarInfo(name)
    info.type = tarfile.LNKTYPE
    info.linkname = target
    tar.addfile(info)


@pytest.mark.parametrize("selected_source", [True, False])
def test_failed_replace_keeps_hardlink_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected_source: bool
) -> None:
    """A REPLACE whose write fails leaves the old file, and the run still links to it.

    Streaming with the source selected: ``last-link`` links to ``source``, which the
    failed replacement left in place. Random access with the source excluded:
    ``first-link`` is a placeholder the second pass fills, and ``last-link`` names it.
    """
    archive = tmp_path / "links.tar"
    with tarfile.open(archive, "w") as tar:
        _add_file(tar, "source", b"data")
        if not selected_source:
            _add_hardlink(tar, "first-link", "source")
        _add_file(tar, "replacement", b"new")
        _add_hardlink(tar, "last-link", "source")

    target = "source" if selected_source else "first-link"

    def rename(member):
        return member.replace(name=target) if member.name == "replacement" else member

    write = ExtractionCoordinator._write_file_data

    def fail_replacement(self, original, transformed, stream, destination):
        if original.name == "replacement":
            raise OSError(errno.EIO, "injected write failure")
        return write(self, original, transformed, stream, destination)

    monkeypatch.setattr(ExtractionCoordinator, "_write_file_data", fail_replacement)
    dest = tmp_path / "out"
    report = open_and_extract(
        archive,
        dest,
        streaming=selected_source,
        members=None if selected_source else ["first-link", "replacement", "last-link"],
        filter=rename,
        overwrite="replace",
        on_problem="continue",
    )
    results = {result.member.name: result for result in report.results}
    assert results["replacement"].status is ExtractionStatus.FAILED
    assert results["last-link"].status is ExtractionStatus.EXTRACTED
    assert (dest / target).read_bytes() == b"data"
    assert os.path.samefile(dest / target, dest / "last-link")


def test_held_link_failure_keeps_requested_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held link renamed to ``link (1)`` that fails on its own in the second pass
    still reports the path it asked for."""
    archive = tmp_path / "links.tar"
    with tarfile.open(archive, "w") as tar:
        _add_file(tar, "source", b"data")
        _add_hardlink(tar, "link", "source")

    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "link").write_bytes(b"existing")

    def fail_before_copy(self, stream, path, member, **kwargs):
        raise PermissionError(errno.EACCES, "injected temp creation failure")

    monkeypatch.setattr(ExtractionCoordinator, "_write_file_atomic", fail_before_copy)
    report = open_and_extract(
        archive, dest, members=["link"], overwrite="rename", on_problem="continue"
    )
    (result,) = report.results
    assert result.status is ExtractionStatus.FAILED
    assert result.path is None
    assert (dest / "link").read_bytes() == b"existing"
    assert not (dest / "link (1)").exists()
    assert result.requested_path == dest / "link"


def _collided_link_archive(tmp_path: Path) -> Path:
    """``0_src``, then ``1_A``, then ``2_a``, a hardlink to ``0_src``. The filter in
    ``_extract_collided_link`` names the last two ``A`` and ``a``, which collide."""
    archive = tmp_path / "links.tar"
    with tarfile.open(archive, "w") as tar:
        _add_file(tar, "0_src", b"secret")
        _add_file(tar, "1_A", b"hello")
        _add_hardlink(tar, "2_a", "0_src")
    return archive


def _extract_collided_link(archive: Path, dest: Path):
    def rename(member):
        if member.name == "1_A":
            return member.replace(name="A")
        if member.name == "2_a":
            return member.replace(name="a")
        return member

    report = open_and_extract(
        archive,
        dest,
        members=["1_A", "2_a"],
        filter=rename,
        policy="standard",
        overwrite="rename",
        on_problem="continue",
    )
    return {result.member.name: result for result in report.results}


def test_held_link_source_failure_keeps_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held link whose source fails in the second pass (a failure group) keeps the
    collision and the requested path its first pass recorded."""
    write = ExtractionCoordinator._write_file_atomic

    def fail_source(self, stream, path, member, **kwargs):
        copy_begins = kwargs.get("copy_begins")
        if copy_begins is None:
            return write(self, stream, path, member, **kwargs)
        # Only the second pass passes ``copy_begins``: a failure from here on is
        # the source's.
        copy_begins()
        raise OSError(errno.EIO, "injected source read failure")

    monkeypatch.setattr(ExtractionCoordinator, "_write_file_atomic", fail_source)
    dest = tmp_path / "out"
    by_name = _extract_collided_link(_collided_link_archive(tmp_path), dest)
    link = by_name["2_a"]
    assert link.status is ExtractionStatus.FAILED
    assert link.failure_group_id is not None
    assert link.path is None
    assert link.collided_with == dest / "A"
    assert link.requested_path == dest / "a"


def test_held_link_own_failure_keeps_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held link that fails on its own in the second pass (before the copy begins)
    keeps the collision and the requested path its first pass recorded."""
    write = ExtractionCoordinator._write_file_atomic

    def fail_link(self, stream, path, member, **kwargs):
        if kwargs.get("copy_begins") is None:
            return write(self, stream, path, member, **kwargs)
        raise PermissionError(errno.EACCES, "injected temp creation failure")

    monkeypatch.setattr(ExtractionCoordinator, "_write_file_atomic", fail_link)
    dest = tmp_path / "out"
    by_name = _extract_collided_link(_collided_link_archive(tmp_path), dest)
    link = by_name["2_a"]
    assert link.status is ExtractionStatus.FAILED
    assert link.failure_group_id is None
    assert link.path is None
    assert link.collided_with == dest / "A"
    assert link.requested_path == dest / "a"


def test_held_link_linked_in_second_pass_keeps_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held link that the second pass links to the filled file, not fills, keeps
    the collision and the requested path its first pass recorded when that link
    fails."""
    archive = tmp_path / "links.tar"
    with tarfile.open(archive, "w") as tar:
        _add_file(tar, "0_src", b"secret")
        _add_file(tar, "1_A", b"hello")
        _add_hardlink(tar, "2_b", "0_src")
        _add_hardlink(tar, "3_a", "0_src")

    calls: list[str] = []
    place = ExtractionCoordinator._place_link

    def fail_second_link(self, source_id, path, *args, **kwargs):
        # `a`, renamed `a (1)`, is linked to the placeholder at `b` in the first
        # pass, and to the filled file in the second.
        calls.append(path.name)
        if path.name == "a (1)" and calls.count("a (1)") == 2:
            raise OSError(errno.EIO, "injected link failure")
        return place(self, source_id, path, *args, **kwargs)

    monkeypatch.setattr(ExtractionCoordinator, "_place_link", fail_second_link)

    def rename(member):
        if member.name == "1_A":
            return member.replace(name="A")
        if member.name == "3_a":
            return member.replace(name="a")
        return member.replace(name=member.name[2:])

    dest = tmp_path / "out"
    report = open_and_extract(
        archive,
        dest,
        members=["1_A", "2_b", "3_a"],
        filter=rename,
        policy="standard",
        overwrite="rename",
        on_problem="continue",
    )
    by_name = {result.member.name: result for result in report.results}
    assert calls.count("a (1)") == 2
    assert by_name["2_b"].status is ExtractionStatus.EXTRACTED
    link = by_name["3_a"]
    assert link.status is ExtractionStatus.FAILED
    assert link.failure_group_id is None
    assert link.path is None
    assert link.collided_with == dest / "A"
    assert link.requested_path == dest / "a"


def test_failure_after_a_placeholder_replaced_a_file_overwrites_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under REPLACE a held link's placeholder lands over an earlier member's file,
    and the link then fails. The earlier file is gone, so its result is OVERWRITTEN,
    as when a write removes the file first and then fails."""
    archive = tmp_path / "links.tar"
    with tarfile.open(archive, "w") as tar:
        _add_file(tar, "s", b"src")
        _add_file(tar, "x", b"old")
        _add_hardlink(tar, "h", "s")

    hold = ExtractionCoordinator._hold

    def failing_hold(self, *args):
        def lstat(path, *a, **kw):
            raise OSError(errno.EIO, "injected")

        with monkeypatch.context() as m:
            m.setattr(extraction_module.os, "lstat", lstat)
            return hold(self, *args)

    monkeypatch.setattr(ExtractionCoordinator, "_hold", failing_hold)

    def rename(member):
        return member.replace(name="x") if member.name == "h" else member

    dest = tmp_path / "out"
    report = open_and_extract(
        archive,
        dest,
        members=["x", "h"],
        filter=rename,
        overwrite="replace",
        on_problem="continue",
    )
    by_name = {result.member.name: result for result in report.results}
    assert by_name["x"].status is ExtractionStatus.OVERWRITTEN
    assert by_name["h"].status is ExtractionStatus.FAILED
    assert by_name["h"].collided_with == dest / "x"
    assert list(dest.iterdir()) == []


def _relinked_placeholder_archive(tmp_path: Path) -> Path:
    """``source``, then two hardlinks to it, ``link`` (mode 0644) and ``link2``
    (mode 0600). The filter in the tests below names ``link2`` ``link``."""
    archive = tmp_path / "links.tar"
    with tarfile.open(archive, "w") as tar:
        _add_file(tar, "source", b"data")
        for name, mode, mtime in (
            ("link", 0o644, 1_000_000),
            ("link2", 0o600, 2_000_000),
        ):
            info = tarfile.TarInfo(name)
            info.type = tarfile.LNKTYPE
            info.linkname = "source"
            info.mode = mode
            info.mtime = mtime
            tar.addfile(info)
    return archive


def _extract_relinked(archive: Path, dest: Path):
    def rename(member):
        return member.replace(name="link") if member.name == "link2" else member

    report = open_and_extract(
        archive,
        dest,
        members=["link", "link2"],
        filter=rename,
        overwrite="replace",
        on_problem="continue",
    )
    return {result.member.name: result for result in report.results}


def test_a_link_replacing_a_placeholder_of_its_source_takes_it_over(
    tmp_path: Path,
) -> None:
    """Under REPLACE a second held link to the same source lands on the first one's
    placeholder. The first link is OVERWRITTEN, and the second pass fills the name
    with the second link's metadata."""
    dest = tmp_path / "out"
    by_name = _extract_relinked(_relinked_placeholder_archive(tmp_path), dest)
    assert by_name["link"].status is ExtractionStatus.OVERWRITTEN
    assert by_name["link2"].status is ExtractionStatus.EXTRACTED
    assert (dest / "link").read_bytes() == b"data"
    st = (dest / "link").stat()
    assert st.st_mtime == 2_000_000
    if os.name != "nt":
        assert st.st_mode & 0o777 == 0o600


def test_a_taken_over_placeholder_stays_out_of_its_sources_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the source then fails in the second pass, only the link that owns the
    name fails with it; the overwritten link keeps its result."""
    write = ExtractionCoordinator._write_file_atomic

    def fail_source(self, stream, path, member, **kwargs):
        copy_begins = kwargs.get("copy_begins")
        if copy_begins is None:
            return write(self, stream, path, member, **kwargs)
        copy_begins()
        raise OSError(errno.EIO, "injected source read failure")

    monkeypatch.setattr(ExtractionCoordinator, "_write_file_atomic", fail_source)
    dest = tmp_path / "out"
    by_name = _extract_relinked(_relinked_placeholder_archive(tmp_path), dest)
    assert by_name["link"].status is ExtractionStatus.OVERWRITTEN
    assert by_name["link2"].status is ExtractionStatus.FAILED
    assert by_name["link2"].failure_group_size == 1


def _aliased_links_archive(tmp_path: Path, first: str) -> Path:
    """``source``, then hardlinks ``first`` (mtime 1e6) and ``real/f`` (mtime 2e6) to
    it."""
    archive = tmp_path / "links.tar"
    with tarfile.open(archive, "w") as tar:
        _add_file(tar, "source", b"data")
        for name, mtime in ((first, 1_000_000), ("real/f", 2_000_000)):
            info = tarfile.TarInfo(name)
            info.type = tarfile.LNKTYPE
            info.linkname = "source"
            info.mtime = mtime
            tar.addfile(info)
    return archive


def _extract_aliased(tmp_path: Path, first: str):
    """Extract into a destination holding the caller's ``alias -> real``, so
    ``alias/f`` and ``real/f`` are two spellings of one entry."""
    dest = tmp_path / "out"
    (dest / "real").mkdir(parents=True)
    (dest / "alias").symlink_to("real", target_is_directory=True)
    report = open_and_extract(
        _aliased_links_archive(tmp_path, first),
        dest,
        members=[first, "real/f"],
        policy="standard",
        overwrite="replace",
        on_problem="continue",
    )
    return dest, list(report.results)


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize(
    ("first", "earlier_status"),
    [
        ("alias/f", ExtractionStatus.OVERWRITTEN),
        # The control: the same name twice, so the first copy is not current.
        ("real/f", ExtractionStatus.SUPERSEDED),
    ],
)
def test_a_link_taking_over_a_placeholder_by_another_spelling_ends_it(
    tmp_path: Path, first: str, earlier_status: ExtractionStatus
) -> None:
    """A held link that replaces an earlier held link's placeholder under another
    spelling of the same entry takes it over: the second pass fills the entry with
    the later link's metadata, as for the same spelling."""
    dest, results = _extract_aliased(tmp_path, first)
    assert [r.status for r in results] == [earlier_status, ExtractionStatus.EXTRACTED]
    assert (dest / "real" / "f").read_bytes() == b"data"
    assert (dest / "real" / "f").stat().st_mtime == 2_000_000


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_placeholder_taken_over_by_another_spelling_stays_out_of_the_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the source then fails, only the link that owns the entry fails with it."""
    write = ExtractionCoordinator._write_file_atomic

    def fail_source(self, stream, path, member, **kwargs):
        copy_begins = kwargs.get("copy_begins")
        if copy_begins is None:
            return write(self, stream, path, member, **kwargs)
        copy_begins()
        raise OSError(errno.EIO, "injected source read failure")

    monkeypatch.setattr(ExtractionCoordinator, "_write_file_atomic", fail_source)
    _dest, (earlier, later) = _extract_aliased(tmp_path, "alias/f")
    assert earlier.status is ExtractionStatus.OVERWRITTEN
    assert later.status is ExtractionStatus.FAILED
    assert later.failure_group_size == 1


def test_a_rename_landing_without_hard_links_keeps_the_avoided_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under RENAME on a filesystem without hard links, a member that avoids a held
    link's placeholder lands on a free name by ``os.replace``. The placeholder it
    avoided is still the held link's, and the second pass fills it."""
    archive = tmp_path / "links.tar"
    with tarfile.open(archive, "w") as tar:
        _add_file(tar, "s", b"data")
        _add_hardlink(tar, "F", "s")
        _add_file(tar, "f", b"bbb")

    # The free-name landing hands back to os.replace, as where os.link fails.
    monkeypatch.setattr(
        ExtractionCoordinator, "_land_on_free_name", lambda self, tmp, dest, m: None
    )
    dest = tmp_path / "out"
    report = open_and_extract(
        archive,
        dest,
        members=["F", "f"],
        policy="standard",
        overwrite="rename",
        on_problem="continue",
    )
    by_name = {result.member.name: result for result in report.results}
    assert by_name["F"].status is ExtractionStatus.EXTRACTED
    assert (dest / "F").read_bytes() == b"data"
    assert by_name["f"].status is ExtractionStatus.EXTRACTED
    assert by_name["f"].path is not None
    assert by_name["f"].path.read_bytes() == b"bbb"


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "case-probe"
    probe.write_bytes(b"")
    try:
        return (directory / "CASE-PROBE").exists()
    finally:
        probe.unlink()


@pytest.mark.parametrize("fail_source", [False, True])
def test_a_case_variant_takeover_under_trusted_ends_the_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_source: bool
) -> None:
    """On a case-insensitive filesystem under TRUSTED, a held link ``f`` that
    replaces held link ``F``'s placeholder takes it over: the second pass fills the
    entry with ``f``'s metadata, and a failing source fails ``f`` alone. TRUSTED
    reports no collision, so ``f`` lands under its own spelling, and the claim it
    replaced names the entry as ``F``."""
    if not _case_insensitive(tmp_path):
        pytest.skip("needs a case-insensitive filesystem")
    archive = tmp_path / "links.tar"
    with tarfile.open(archive, "w") as tar:
        _add_file(tar, "s", b"data")
        for name, mtime in (("F", 1_000_000), ("f", 2_000_000)):
            info = tarfile.TarInfo(name)
            info.type = tarfile.LNKTYPE
            info.linkname = "s"
            info.mtime = mtime
            tar.addfile(info)
    if fail_source:
        write = ExtractionCoordinator._write_file_atomic

        def failing(self, stream, path, member, **kwargs):
            copy_begins = kwargs.get("copy_begins")
            if copy_begins is None:
                return write(self, stream, path, member, **kwargs)
            copy_begins()
            raise OSError(errno.EIO, "injected source read failure")

        monkeypatch.setattr(ExtractionCoordinator, "_write_file_atomic", failing)
    dest = tmp_path / "out"
    report = open_and_extract(
        archive,
        dest,
        members=["F", "f"],
        policy="trusted",
        overwrite="replace",
        on_problem="continue",
    )
    earlier, later = report.results
    if fail_source:
        assert earlier.status is not ExtractionStatus.FAILED
        assert later.status is ExtractionStatus.FAILED
        assert later.failure_group_size == 1
    else:
        assert later.status is ExtractionStatus.EXTRACTED
        assert (dest / "f").stat().st_mtime == 2_000_000


@pytest.mark.skipif(os.name == "nt", reason="needs a symlink to a directory")
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_result_follows_its_file_when_the_callers_link_it_went_through_is_replaced(
    tmp_path: Path, dry_run: bool
) -> None:
    """The caller's ``l -> d`` is followed, so ``l/x`` and ``l/sub/`` are written
    into ``d``. A directory member ``l`` then replaces the link, and ``l/x`` no longer
    names anything. The entries are where they were, so each result's ``path`` says
    that place; ``requested_path`` keeps the name the member asked for."""
    archive = tmp_path / "a.tar"
    with tarfile.open(archive, "w") as tar:
        _add_file(tar, "l/x", b"data")
        sub = tarfile.TarInfo("l/sub")
        sub.type = tarfile.DIRTYPE
        tar.addfile(sub)
        top = tarfile.TarInfo("l")
        top.type = tarfile.DIRTYPE
        tar.addfile(top)
        _add_file(tar, "l/y", b"more")
    dest = tmp_path / "out"
    (dest / "d").mkdir(parents=True)
    os.symlink("d", dest / "l")

    report = open_and_extract(archive, dest, overwrite="replace", dry_run=dry_run)

    by_name = {r.member.name.rstrip("/"): r for r in report.results}
    assert all(r.status is ExtractionStatus.EXTRACTED for r in report.results)
    assert by_name["l/x"].path == dest / "d" / "x"
    assert by_name["l/x"].requested_path == dest / "l" / "x"
    assert by_name["l/sub"].path == dest / "d" / "sub"
    assert by_name["l"].path == dest / "l"
    assert by_name["l/y"].path == dest / "l" / "y"
    if not dry_run:
        assert not os.path.islink(dest / "l")
        for result in report.results:
            assert result.path is not None
            assert os.path.lexists(result.path), result.member.name


@pytest.mark.skipif(os.name == "nt", reason="needs a symlink to a directory")
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("shape", ["link-to-link", "link-in-target"])
def test_a_result_follows_its_file_when_a_link_its_path_leads_through_is_replaced(
    tmp_path: Path, dry_run: bool, shape: str
) -> None:
    """A result can depend on a replaced link without spelling it. With the caller's
    ``l -> d`` and ``m -> l``, ``m/x`` is written to ``d/x``, and a directory member
    ``l`` leaves ``m/x`` naming nothing. With ``l -> d`` and ``d/k -> ../e``, ``l/k/x``
    is written to ``e/x``, and a directory member ``d/k`` does the same. Each result's
    ``path`` says where the file is."""
    dest = tmp_path / "out"
    (dest / "d").mkdir(parents=True)
    os.symlink("d", dest / "l")
    if shape == "link-to-link":
        os.symlink("l", dest / "m")
        written, replaced, place = "m/x", "l", dest / "d" / "x"
    else:
        (dest / "e").mkdir()
        os.symlink("../e", dest / "d" / "k")
        written, replaced, place = "l/k/x", "d/k", dest / "e" / "x"
    archive = tmp_path / "a.tar"
    with tarfile.open(archive, "w") as tar:
        _add_file(tar, written, b"data")
        top = tarfile.TarInfo(replaced)
        top.type = tarfile.DIRTYPE
        tar.addfile(top)

    report = open_and_extract(archive, dest, overwrite="replace", dry_run=dry_run)

    by_name = {r.member.name.rstrip("/"): r for r in report.results}
    assert all(r.status is ExtractionStatus.EXTRACTED for r in report.results)
    assert by_name[written].path == place
    assert by_name[written].requested_path == dest / written
    if not dry_run:
        assert place.read_bytes() == b"data"
