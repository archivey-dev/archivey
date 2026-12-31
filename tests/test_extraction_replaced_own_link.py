"""A member that replaces the very link its path leads through.

With the caller's link ``a -> .`` in the destination, ``a/a`` is the link ``a`` itself.
``REPLACE`` puts the member there, and from then on ``a/a`` leads nowhere: the member is
at ``a``, and the result, the later members and a later copy have to find it there.
"""

from __future__ import annotations

import io
import os
import random
import shutil
import tarfile
import warnings
import zipfile
from contextlib import suppress
from pathlib import Path

import pytest

from archivey import open_archive
from archivey.types import ArchiveMember, ExtractionResult, ExtractionStatus

_EXTRACTED = ExtractionStatus.EXTRACTED


def _link(path: Path, target: str) -> None:
    try:
        path.symlink_to(Path(target), target_is_directory=True)
    except OSError:
        pytest.skip("no right to make a symlink")


def _tar(files: list[tuple[str, bytes]]) -> io.BytesIO:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tf:
        for name, data in files:
            info = tarfile.TarInfo(name)
            if name.endswith("/"):
                info.type, info.mode = tarfile.DIRTYPE, 0o755
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    out.seek(0)
    return out


def _extract(
    files: list[tuple[str, bytes]],
    dest: Path,
    *,
    overwrite: str = "replace",
    streaming: bool = False,
    dry_run: bool = False,
) -> list[ExtractionResult]:
    with open_archive(_tar(files), streaming=streaming) as reader:
        report = reader.extract_all(
            dest,
            policy="standard",
            overwrite=overwrite,
            on_problem="continue",
            dry_run=dry_run,
        )
    return list(report.results)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("links", "name"),
    [
        ({"a": "."}, "a/a"),
        ({"a": ".", "b": "a"}, "b/a"),
        ({"a": "d/..", "b": "."}, "b/a/a"),
    ],
)
def test_the_result_says_where_the_member_is(
    tmp_path: Path, links: dict[str, str], name: str, dry_run: bool
) -> None:
    dest = tmp_path / "out"
    (dest / "d").mkdir(parents=True)
    for link, target in links.items():
        _link(dest / link, target)
    (result,) = _extract([(name, b"new")], dest, dry_run=dry_run)
    assert result.status is _EXTRACTED
    assert result.path == dest / "a"
    assert result.requested_path == dest / name
    if not dry_run:
        assert not (dest / "a").is_symlink()
        assert (dest / "a").read_bytes() == b"new"
    # No temporary file stays (Windows could not find it once the link was gone).
    assert {p.name for p in dest.iterdir()} == {"d", *links}


def test_a_later_member_does_not_take_the_file_for_a_folder(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    _link(dest / "a", ".")
    first, second = _extract([("a/a", b"one"), ("a/x", b"two")], dest)
    assert first.status is _EXTRACTED
    assert (dest / "a").read_bytes() == b"one"
    # As for the members ``a`` and ``a/x`` in an empty folder.
    assert second.status is ExtractionStatus.FAILED


def test_a_later_member_at_the_real_name_replaces_it(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    _link(dest / "a", ".")
    first, second = _extract([("a/a", b"one"), ("a", b"two")], dest)
    assert first.status is ExtractionStatus.OVERWRITTEN
    assert second.status is _EXTRACTED
    assert second.path == dest / "a"
    assert (dest / "a").read_bytes() == b"two"


@pytest.mark.parametrize("streaming", [False, True])
def test_a_later_copy_of_the_name_goes_to_the_same_place(
    tmp_path: Path, streaming: bool
) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    _link(dest / "a", ".")
    copies = [("a/a", b"one"), ("a/a", b"two"), ("a/a", b"three")]
    *earlier, last = _extract(copies, dest, streaming=streaming)
    assert {r.status for r in earlier} == {ExtractionStatus.SUPERSEDED}
    assert last.status is _EXTRACTED
    assert last.path == dest / "a"
    assert (dest / "a").read_bytes() == b"three"


def _zip(names: list[str]) -> io.BytesIO:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf, warnings.catch_warnings():
        warnings.simplefilter("ignore")  # the duplicate names
        for name in names:
            zf.writestr(name, b"")
    out.seek(0)
    return out


@pytest.mark.parametrize("copies", [2, 3])
@pytest.mark.parametrize("kind", ["zip", "tar", "tar pass"])
def test_a_later_copy_of_a_directory_goes_to_the_same_place(
    tmp_path: Path, kind: str, copies: int
) -> None:
    """A ZIP reader knows the last copy before it writes; a TAR's finds it later."""
    dest = tmp_path / "out"
    dest.mkdir()
    _link(dest / "a", ".")
    names = ["a/a/"] * copies
    archive = _zip(names) if kind == "zip" else _tar([(name, b"") for name in names])
    with open_archive(archive, streaming=kind == "tar pass") as reader:
        report = reader.extract_all(dest, policy="standard", overwrite="replace")
    *earlier, last = report.results
    assert {r.status for r in earlier} == {ExtractionStatus.SUPERSEDED}
    assert last.status is _EXTRACTED
    assert last.path == dest / "a"
    assert [p.name for p in dest.rglob("*")] == ["a"]


@pytest.mark.parametrize("name", ["a/a/", "a/a"])
@pytest.mark.parametrize("kind", ["zip", "tar", "tar pass"])
def test_the_place_is_kept_past_a_copy_the_filter_drops(
    tmp_path: Path, kind: str, name: str
) -> None:
    """The dropped second copy takes the first one back and leaves its place empty."""
    dest = tmp_path / "out"
    dest.mkdir()
    _link(dest / "a", ".")
    archive = _zip([name] * 3) if kind == "zip" else _tar([(name, b"")] * 3)
    calls = 0

    def drop_the_second(member: ArchiveMember) -> ArchiveMember | None:
        nonlocal calls
        calls += 1
        return None if calls == 2 else member

    with open_archive(archive, streaming=kind == "tar pass") as reader:
        report = reader.extract_all(
            dest, policy="standard", overwrite="replace", filter=drop_the_second
        )
    assert calls == 3
    last = report.results[-1]
    assert last.status is _EXTRACTED
    assert last.path == dest / "a"
    assert [p.name for p in dest.rglob("*")] == ["a"]


@pytest.mark.parametrize("streaming", [False, True])
def test_a_free_place_is_not_used_when_the_name_leads_elsewhere(
    tmp_path: Path, streaming: bool
) -> None:
    """The first ``b/a/a`` is at ``s/a``. ``b`` is a directory of the archive after
    that and ``s`` its symlink, which nothing may be written through."""
    dest = tmp_path / "out"
    (dest / "s").mkdir(parents=True)
    (dest / "d").mkdir()
    _link(dest / "b", "s")
    _link(dest / "s" / "a", ".")
    out = _tar([("b/a/a", b"one"), ("b/a/a", b"two"), ("b/", b"")])
    with tarfile.open(fileobj=out, mode="a") as tf:
        info = tarfile.TarInfo("s")
        info.type, info.linkname = tarfile.SYMTYPE, "d"
        tf.addfile(info)
        info = tarfile.TarInfo("b/a/a")
        info.size = 5
        tf.addfile(info, io.BytesIO(b"three"))
    out.seek(0)
    calls = 0

    def drop_the_second(member: ArchiveMember) -> ArchiveMember | None:
        nonlocal calls
        calls += 1
        return None if calls == 2 else member

    with open_archive(out, streaming=streaming) as reader:
        report = reader.extract_all(
            dest, policy="standard", overwrite="replace", filter=drop_the_second
        )
    assert (dest / "s").is_symlink()
    assert list((dest / "d").iterdir()) == []
    assert report.results[-1].path == dest / "b" / "a" / "a"
    assert (dest / "b" / "a" / "a").read_bytes() == b"three"


@pytest.mark.parametrize("kind", ["zip", "tar", "tar pass"])
def test_a_later_copy_of_a_directory_leaves_the_place_another_member_took(
    tmp_path: Path, kind: str
) -> None:
    """``a/`` is another member's directory by then, so the later ``a/a/`` is in it."""
    dest = tmp_path / "out"
    dest.mkdir()
    _link(dest / "a", ".")
    names = ["a/a/", "a/", "a/a/"]
    archive = _zip(names) if kind == "zip" else _tar([(name, b"") for name in names])
    with open_archive(archive, streaming=kind == "tar pass") as reader:
        report = reader.extract_all(dest, policy="standard", overwrite="replace")
    assert [r.path for r in report.results] == [None, dest / "a", dest / "a" / "a"]
    assert (dest / "a" / "a").is_dir()


@pytest.mark.parametrize("streaming", [False, True])
def test_a_later_copy_of_a_directory_replaces_what_its_name_leads_to_now(
    tmp_path: Path, streaming: bool
) -> None:
    """The first ``a/a/`` is at ``a`` and holds the archive's symlink, so it stays, and
    the second one replaces that symlink."""
    dest = tmp_path / "out"
    dest.mkdir()
    _link(dest / "a", ".")
    out = _tar([("a/a/", b"")])
    with tarfile.open(fileobj=out, mode="a") as tf:
        info = tarfile.TarInfo("a/a")
        info.type, info.linkname = tarfile.SYMTYPE, "d"
        tf.addfile(info)
        info = tarfile.TarInfo("a/a/")
        info.type, info.mode = tarfile.DIRTYPE, 0o755
        tf.addfile(info)
        tf.addfile(tarfile.TarInfo("a/a/p"))
    out.seek(0)
    with open_archive(out, streaming=streaming) as reader:
        report = reader.extract_all(
            dest, policy="standard", overwrite="replace", on_problem="continue"
        )
    assert [r.status for r in report.results] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.OVERWRITTEN,
        _EXTRACTED,
        _EXTRACTED,
    ]
    assert not (dest / "a" / "a").is_symlink()
    assert (dest / "a" / "a" / "p").is_file()


def test_members_of_a_directory_put_there_do_not_follow_it(tmp_path: Path) -> None:
    """The directory ``a/a/`` is at ``a`` then, so ``a/a/x`` makes an ``a`` in it."""
    dest = tmp_path / "out"
    dest.mkdir()
    _link(dest / "a", ".")
    directory, file = _extract([("a/a/", b""), ("a/a/x", b"x")], dest)
    assert directory.status is file.status is _EXTRACTED
    assert directory.path == dest / "a"
    assert file.path == dest / "a" / "a" / "x"
    assert (dest / "a" / "a" / "x").read_bytes() == b"x"


def test_a_result_moves_when_a_folder_on_its_links_way_is_replaced(
    tmp_path: Path,
) -> None:
    """``a -> d/..`` is still there after ``d`` replaced the folder ``d``, but leads
    nowhere, so ``a/x`` is found at ``x`` only."""
    dest = tmp_path / "out"
    (dest / "d").mkdir(parents=True)
    _link(dest / "a", "d/..")
    first, second = _extract([("a/x", b"one"), ("d", b"two")], dest)
    assert first.status is second.status is _EXTRACTED
    assert second.path == dest / "d"
    assert first.requested_path == dest / "a" / "x"
    if os.name != "nt":  # Windows drops ``d/..`` by its text, and ``a/x`` still leads.
        assert first.path == dest / "x"
    assert first.path is not None
    assert first.path.read_bytes() == b"one"


def test_a_link_the_path_does_not_lead_through_keeps_the_path(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    (dest / "real").mkdir(parents=True)
    _link(dest / "alias", "real")
    _link(dest / "real" / "f", "..")
    (result,) = _extract([("alias/f", b"new")], dest)
    assert result.path == result.requested_path == dest / "alias" / "f"
    assert (dest / "real" / "f").read_bytes() == b"new"


@pytest.mark.parametrize("block", range(4))
def test_a_file_reported_extracted_is_there(tmp_path: Path, block: int) -> None:
    """Random archives over links that lead to each other and to their own folder."""
    dest = tmp_path / "out"
    for seed in range(block * 1000, block * 1000 + 75):
        rng = random.Random(seed)
        shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir()
        for name in ["a", "b", "x", "a/b", "b/a"]:
            with suppress(OSError):
                if rng.random() < 0.5:
                    target = rng.choice(
                        [".", ".", "a", "b", "..", "a/b", "a/..", "x/.."]
                    )
                    (dest / name).symlink_to(target, target_is_directory=True)
                elif rng.random() < 0.4:
                    (dest / name).mkdir()
        files = [
            (
                "/".join(rng.choice("aabxf") for _ in range(rng.choice([1, 2, 2, 3]))),
                b"%d" % i,
            )
            for i in range(rng.randint(2, 8))
        ]
        overwrite = rng.choice(["replace", "replace", "rename", "skip"])
        streaming = rng.random() < 0.4
        results = _extract(files, dest, overwrite=overwrite, streaming=streaming)
        for (name, data), result in zip(files, results, strict=True):
            if result.status is _EXTRACTED:
                assert result.path is not None
                assert not os.path.islink(result.path), (seed, name)
                assert result.path.read_bytes() == data, (seed, name)
