"""``on_problem="discard"``: the whole archive, or nothing."""

from __future__ import annotations

import errno
import gzip
import io
import os
import shutil
import stat
import sys
import tarfile
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest

import archivey
from archivey import (
    ArchiveyConfig,
    ArchiveyUsageError,
    CorruptionError,
    DiagnosticPolicy,
    ResourceLimitError,
)
from archivey.config import ExtractionLimits
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ExtractionError,
    FilterRejectionError,
    TruncatedError,
)
from archivey.internal import discard
from archivey.internal.writing import exclusive_rename
from archivey.types import ExtractionProgress, ExtractionStatus, OnProblem

FILES = {"a.txt": b"first", "d/b.txt": b"second", "d/e/c.txt": b"third"}


@pytest.fixture
def good(tmp_path: Path) -> Path:
    path = tmp_path / "good.zip"
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in FILES.items():
            zf.writestr(name, data)
    return path


@pytest.fixture
def damaged(good: Path) -> Path:
    path = good.with_name("damaged.zip")
    path.write_bytes(good.read_bytes().replace(b"third", b"thirD"))
    return path


@pytest.fixture(params=["missing", "empty", "missing parents"])
def dest(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    if request.param == "missing parents":
        return tmp_path / "work" / "x" / "y" / "out"
    (tmp_path / "work").mkdir()
    path = tmp_path / "work" / "out"
    if request.param == "empty":
        path.mkdir()
    return path


def _tree(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


@pytest.fixture
def unchanged(tmp_path: Path, dest: Path) -> Callable[[], None]:
    """Checks that a failed call left the work folder as it was, or never made it."""
    work = tmp_path / "work"
    before = _tree(work) if work.exists() else None

    def check() -> None:
        assert (_tree(work) if work.exists() else None) == before

    return check


def test_a_good_archive_lands_whole(good: Path, dest: Path) -> None:
    with archivey.open_archive(good) as reader:
        report = reader.extract_all(dest, on_problem="discard")
    assert report.ok
    assert _tree(dest) == {**FILES, "d": None, "d/e": None}
    assert [r.path for r in report] == [dest / name for name in FILES]
    assert [r.requested_path for r in report] == [dest / name for name in FILES]
    assert [p.name for p in dest.parent.iterdir()] == ["out"]


@pytest.mark.parametrize("streaming", [False, True])
def test_a_damaged_member_leaves_nothing(
    damaged: Path, dest: Path, unchanged: Callable[[], None], streaming: bool
) -> None:
    with (
        archivey.open_archive(damaged, streaming=streaming) as reader,
        pytest.raises(CorruptionError) as caught,
    ):
        reader.extract_all(dest, on_problem=OnProblem.DISCARD)
    assert caught.value.member_name == "d/e/c.txt"
    unchanged()


def test_a_refused_member_leaves_nothing(
    tmp_path: Path, dest: Path, unchanged: Callable[[], None]
) -> None:
    path = tmp_path / "evil.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("a.txt", b"x")
        zf.writestr("../evil.txt", b"x")
    with archivey.open_archive(path) as reader, pytest.raises(FilterRejectionError):
        reader.extract_all(dest, on_problem="discard")
    unchanged()


def test_a_limit_leaves_nothing(
    good: Path, dest: Path, unchanged: Callable[[], None]
) -> None:
    limits = ExtractionLimits(max_extracted_bytes=12)
    with archivey.open_archive(good) as reader, pytest.raises(ResourceLimitError):
        reader.extract_all(dest, on_problem="discard", limits=limits)
    unchanged()


def test_a_cut_member_list_leaves_nothing(
    tmp_path: Path, dest: Path, unchanged: Callable[[], None]
) -> None:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tf:
        for name in ("a", "b"):
            info = tarfile.TarInfo(name)
            info.size = 2000
            tf.addfile(info, io.BytesIO(b"x" * 2000))
    path = tmp_path / "cut.tar"
    path.write_bytes(out.getvalue()[:3500])
    with archivey.open_archive(path) as reader, pytest.raises(CorruptionError):
        reader.extract_all(dest, on_problem="discard")
    unchanged()


@pytest.fixture(params=["tar", "tar.gz"])
def cut_between(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """A TAR cut exactly between two members: nothing in it fails a check."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tf:
        for name in ("a", "b"):
            info = tarfile.TarInfo(name)
            info.size = 512
            tf.addfile(info, io.BytesIO(b"x" * 512))
    data = out.getvalue()[:1024]
    path = tmp_path / f"cut.{request.param}"
    path.write_bytes(gzip.compress(data) if request.param == "tar.gz" else data)
    return path


@pytest.mark.parametrize("listed_before", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("members", [None, ["a"]])
def test_an_archive_with_no_end_marker_leaves_nothing(
    cut_between: Path,
    dest: Path,
    unchanged: Callable[[], None],
    listed_before: bool,
    dry_run: bool,
    members: list[str] | None,
) -> None:
    with archivey.open_archive(cut_between) as reader:
        if listed_before:
            assert [m.name for m in reader.members()] == ["a"]
        with pytest.raises(TruncatedError, match="end-of-archive marker") as caught:
            reader.extract_all(
                dest, members=members, on_problem="discard", dry_run=dry_run
            )
    assert caught.value.archive_name == str(cut_between)
    unchanged()


def test_an_archive_with_no_end_marker_leaves_nothing_when_streamed(
    cut_between: Path, dest: Path, unchanged: Callable[[], None]
) -> None:
    with (
        archivey.open_archive(cut_between, streaming=True) as reader,
        pytest.raises(TruncatedError),
    ):
        reader.extract_all(dest, on_problem="discard")
    unchanged()


def test_ignoring_the_missing_end_marker_accepts_the_archive(
    cut_between: Path, dest: Path
) -> None:
    config = ArchiveyConfig(
        diagnostic_policy=DiagnosticPolicy(
            ignore=[DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING]
        )
    )
    with archivey.open_archive(cut_between, config=config) as reader:
        assert reader.extract_all(dest, on_problem="discard").ok
    assert _tree(dest) == {"a": b"x" * 512}


@pytest.mark.parametrize(
    "on_problem", [p for p in OnProblem if p is not OnProblem.DISCARD]
)
def test_the_other_values_accept_an_archive_with_no_end_marker(
    cut_between: Path, dest: Path, on_problem: OnProblem
) -> None:
    with archivey.open_archive(cut_between) as reader:
        report = reader.extract_all(dest, on_problem=on_problem)
    assert report.ok
    assert _tree(dest) == {"a": b"x" * 512}


@pytest.mark.parametrize("exception", [RuntimeError, KeyboardInterrupt])
def test_an_exception_from_a_callback_leaves_nothing(
    good: Path,
    dest: Path,
    unchanged: Callable[[], None],
    exception: type[BaseException],
) -> None:
    def on_progress(progress: ExtractionProgress) -> None:
        if progress.members_done == 2:
            raise exception("stop")

    with archivey.open_archive(good) as reader, pytest.raises(exception):
        reader.extract_all(dest, on_problem="discard", on_progress=on_progress)
    unchanged()


def test_closing_the_reader_on_the_last_member_leaves_nothing(
    good: Path, dest: Path, unchanged: Callable[[], None]
) -> None:
    with archivey.open_archive(good) as reader:

        def on_progress(progress: ExtractionProgress) -> None:
            if progress.members_done == len(FILES):
                reader.close()

        with pytest.raises(ArchiveyUsageError):
            reader.extract_all(dest, on_problem="discard", on_progress=on_progress)
    unchanged()


def test_nothing_is_at_its_final_path_until_the_end(good: Path, tmp_path: Path) -> None:
    dest = tmp_path / "out"
    seen: list[bool] = []
    with archivey.open_archive(good) as reader:
        reader.extract_all(
            dest, on_problem="discard", on_progress=lambda _: seen.append(dest.exists())
        )
    assert seen
    assert not any(seen)
    assert dest.exists()


@pytest.mark.parametrize("overwrite", ["error", "skip", "replace", "rename"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_destination_with_anything_in_it_is_refused(
    good: Path, tmp_path: Path, overwrite: str, dry_run: bool
) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "mine.txt").write_bytes(b"mine")
    with (
        archivey.open_archive(good) as reader,
        pytest.raises(ExtractionError, match="not empty"),
    ):
        reader.extract_all(
            dest,
            on_problem="discard",
            overwrite=overwrite,  # type: ignore[arg-type]
            dry_run=dry_run,
        )
    assert _tree(dest) == {"mine.txt": b"mine"}


def test_a_file_as_the_destination_is_refused(good: Path, tmp_path: Path) -> None:
    dest = tmp_path / "out"
    dest.write_bytes(b"mine")
    with (
        archivey.open_archive(good) as reader,
        pytest.raises(ExtractionError, match="not a directory"),
    ):
        reader.extract_all(dest, on_problem="discard")
    assert dest.read_bytes() == b"mine"
    assert not list(tmp_path.glob(".archivey-tmp-*"))


def test_a_dry_run_writes_nothing_and_raises_the_problem(
    good: Path, damaged: Path, dest: Path, unchanged: Callable[[], None]
) -> None:
    with archivey.open_archive(good) as reader:
        report = reader.extract_all(dest, on_problem="discard", dry_run=True)
        assert [r.path for r in report] == [dest / name for name in FILES]
    unchanged()
    with archivey.open_archive(damaged) as reader, pytest.raises(CorruptionError):
        reader.extract_all(dest, on_problem="discard", dry_run=True)
    unchanged()


def test_an_existing_folder_is_kept_and_not_replaced(
    good: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "out"
    dest.mkdir(mode=0o700)
    before = dest.stat()
    monkeypatch.chdir(dest)
    with archivey.open_archive(good) as reader:
        report = reader.extract_all(".", on_problem="discard")
    after = dest.stat()
    assert (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode)
    assert report[0].path == Path("a.txt")
    assert Path("a.txt").read_bytes() == b"first"


def test_the_copies_of_a_repeated_name_are_settled_as_usual(tmp_path: Path) -> None:
    path = tmp_path / "a.tar"
    with tarfile.open(path, "w") as tf:
        for data in (b"old", b"new"):
            info = tarfile.TarInfo("README" if data == b"old" else "readme")
            info.size = 3
            tf.addfile(info, io.BytesIO(data))
    dest = tmp_path / "out"
    with archivey.open_archive(path) as reader:
        report = reader.extract_all(dest, on_problem="discard", overwrite="replace")
    assert [r.status for r in report] == [
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.EXTRACTED,
    ]
    assert report[1].collided_with == dest / "README"


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes and symlinks")
@pytest.mark.parametrize("existing", [False, True])
def test_links_and_locked_folders_move_with_the_rest(
    tmp_path: Path, existing: bool
) -> None:
    path = tmp_path / "a.tar"
    with tarfile.open(path, "w") as tf:
        folder = tarfile.TarInfo("locked")
        folder.type = tarfile.DIRTYPE
        folder.mode = 0o555
        folder.mtime = 1_000_000_000
        tf.addfile(folder)
        info = tarfile.TarInfo("locked/f")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"x"))
        for name, target in (("near", "locked/f"), ("round", "../out/locked/f")):
            link = tarfile.TarInfo(name)
            link.type = tarfile.SYMTYPE
            link.linkname = target
            tf.addfile(link)
    dest = tmp_path / "out"
    if existing:
        dest.mkdir()
    with archivey.open_archive(path) as reader:
        reader.extract_all(dest, on_problem="discard", policy="standard")
    assert (dest / "near").read_bytes() == b"x"
    assert (dest / "round").read_bytes() == b"x"
    locked = (dest / "locked").stat()
    assert stat.S_IMODE(locked.st_mode) == 0o555
    assert locked.st_mtime == 1_000_000_000


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink targets")
@pytest.mark.parametrize("policy", ["strict", "standard", "trusted"])
@pytest.mark.parametrize("existing", [False, True])
def test_a_dry_run_judges_an_absolute_target_as_the_real_run_does(
    tmp_path: Path, policy: str, existing: bool
) -> None:
    dest = tmp_path / "out"
    if existing:
        dest.mkdir()
    path = tmp_path / "a.tar"
    with tarfile.open(path, "w") as tf:
        info = tarfile.TarInfo("f")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"x"))
        link = tarfile.TarInfo("link")
        link.type = tarfile.SYMTYPE
        link.linkname = str(dest / "f")
        tf.addfile(link)

    def outcome(dry_run: bool) -> object:
        with archivey.open_archive(path) as reader:
            try:
                report = reader.extract_all(
                    dest,
                    on_problem="discard",
                    policy=policy,  # type: ignore[arg-type]
                    dry_run=dry_run,
                )
            except FilterRejectionError as exc:
                return str(exc)
        return [(r.status, r.path) for r in report]

    predicted = outcome(True)
    assert predicted == outcome(False)
    assert isinstance(predicted, list) == (policy == "trusted")


@pytest.mark.parametrize("name", ["a.txt", "d"])
@pytest.mark.parametrize("hard_links", [True, False])
def test_a_move_never_replaces_an_entry_that_appears_in_between(
    good: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    hard_links: bool,
) -> None:
    """Another writer takes the name after the scan that found the folder empty."""
    dest = tmp_path / "out"
    dest.mkdir()
    real = discard._move_to_free_name

    def move(source: Path, target: Path) -> None:
        if target.name == name:
            target.write_bytes(b"theirs")
        real(source, target)

    monkeypatch.setattr(discard, "_move_to_free_name", move)
    if not hard_links:

        def no_link(*args: object, **kwargs: object) -> None:
            raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(os, "link", no_link)
    with (
        archivey.open_archive(good) as reader,
        pytest.raises(ExtractionError, match="Something else was written"),
    ):
        reader.extract_all(dest, on_problem="discard")
    assert _tree(dest) == {name: b"theirs"}


def test_a_failed_move_takes_back_what_was_moved(
    good: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    real = discard._rename_to_free_name

    def rename(source: Path, target: Path) -> None:
        if target == dest / "d":
            raise PermissionError(13, "Permission denied", str(source))
        real(source, target)

    monkeypatch.setattr(discard, "_rename_to_free_name", rename)
    with archivey.open_archive(good) as reader, pytest.raises(PermissionError) as e:
        reader.extract_all(dest, on_problem="discard")
    assert e.value.filename == str(dest / "d")
    assert _tree(dest) == {}


@pytest.mark.skipif(os.name == "nt", reason="a file is moved by one rename there")
@pytest.mark.parametrize("error", [PermissionError, KeyboardInterrupt])
def test_a_file_that_keeps_its_old_name_is_taken_back(
    good: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: type[BaseException],
) -> None:
    """A file moves in two steps, a new hard link and the loss of the old name. The
    second one failing leaves nothing in the destination."""
    dest = tmp_path / "out"
    dest.mkdir()
    real = os.unlink
    failed: list[object] = []

    def unlink(path: Path, *, dir_fd: int | None = None) -> None:
        if not failed and Path(path).name == "a.txt" and Path(path).parent != dest:
            failed.append(path)
            raise error("no")
        real(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", unlink)
    with archivey.open_archive(good) as reader, pytest.raises(error):
        reader.extract_all(dest, on_problem="discard")
    assert failed
    assert _tree(dest) == {}


@pytest.mark.parametrize("existing", [False, True])
def test_a_file_that_appears_meanwhile_is_kept(
    good: Path, tmp_path: Path, existing: bool
) -> None:
    dest = tmp_path / "out"
    if existing:
        dest.mkdir()

    def on_progress(progress: ExtractionProgress) -> None:
        dest.mkdir(exist_ok=True)
        (dest / "a.txt").write_bytes(b"theirs")

    with (
        archivey.open_archive(good) as reader,
        pytest.raises(ExtractionError, match="Something else was written"),
    ):
        reader.extract_all(dest, on_problem="discard", on_progress=on_progress)
    assert _tree(dest) == {"a.txt": b"theirs"}
    assert not list(tmp_path.glob(".archivey-tmp-*"))


def test_an_empty_folder_that_appears_meanwhile_is_kept(
    good: Path, tmp_path: Path
) -> None:
    """A rename would replace it without an error on POSIX."""
    dest = tmp_path / "out"
    seen: list[int] = []

    def on_progress(progress: ExtractionProgress) -> None:
        if not seen:
            dest.mkdir()
            seen.append(dest.stat().st_ino)

    with (
        archivey.open_archive(good) as reader,
        pytest.raises(ExtractionError, match="Something else was written"),
    ):
        reader.extract_all(dest, on_problem="discard", on_progress=on_progress)
    assert dest.stat().st_ino == seen[0]
    assert _tree(dest) == {}
    assert not list(tmp_path.glob(".archivey-tmp-*"))


def test_an_empty_folder_that_takes_an_entrys_name_is_kept(
    good: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    real = discard._move_to_free_name

    def move(source: Path, target: Path) -> None:
        if target.name == "d":
            target.mkdir()
        real(source, target)

    monkeypatch.setattr(discard, "_move_to_free_name", move)
    with (
        archivey.open_archive(good) as reader,
        pytest.raises(ExtractionError, match="Something else was written"),
    ):
        reader.extract_all(dest, on_problem="discard")
    assert list(dest.iterdir()) == [dest / "d"]
    assert not list((dest / "d").iterdir())


@pytest.mark.skipif(os.name == "nt", reason="needs the right to create symlinks")
def test_a_link_through_the_parents_names_is_refused(tmp_path: Path) -> None:
    """The staging folder repeats the destination's own name, not its parents', so a
    link that comes back through one level resolves there and one through two does not.
    """
    dest = tmp_path / "home" / "out"
    for target, allowed in (("../out/x", True), ("../../home/out/x", False)):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            info = tarfile.TarInfo("x")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"1"))
            link = tarfile.TarInfo("l")
            link.type, link.linkname = tarfile.SYMTYPE, target
            tar.addfile(link)
        buffer.seek(0)
        with archivey.open_archive(buffer) as reader:
            if allowed:
                reader.extract_all(dest, on_problem="discard")
                assert (dest / "l").read_bytes() == b"1"
                shutil.rmtree(dest)
            else:
                with pytest.raises(FilterRejectionError):
                    reader.extract_all(dest, on_problem="discard")
                assert not dest.exists()


@pytest.mark.skipif(os.name == "nt", reason="needs the right to create symlinks")
def test_a_link_through_a_symlinked_destinations_name_is_refused(
    tmp_path: Path,
) -> None:
    """The staging folder has the name of the folder the destination leads to, so a
    folder of the same name elsewhere is no problem."""
    source = tmp_path / "a.tar"
    with tarfile.open(source, "w") as tar:
        tar.addfile(tarfile.TarInfo("x"))
        link = tarfile.TarInfo("l")
        link.type, link.linkname = tarfile.SYMTYPE, "../out/x"
        tar.addfile(link)
    (tmp_path / "real").mkdir()
    (tmp_path / "out").symlink_to("real")

    with archivey.open_archive(source) as reader, pytest.raises(FilterRejectionError):
        reader.extract_all(tmp_path / "out", on_problem="discard")
    assert _tree(tmp_path / "real") == {}
    with archivey.open_archive(source) as reader:
        reader.extract_all(tmp_path / "out")
    assert set(_tree(tmp_path / "real")) == {"l", "x"}

    (tmp_path / "out").unlink()
    (tmp_path / "other" / "out").mkdir(parents=True)
    (tmp_path / "out").symlink_to("other/out")
    with archivey.open_archive(source) as reader:
        reader.extract_all(tmp_path / "out", on_problem="discard")
    assert set(_tree(tmp_path / "other" / "out")) == {"l", "x"}


def _no_such_call(src: object, dst: object) -> None:
    raise OSError(errno.EOPNOTSUPP, "not here")


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
@pytest.mark.parametrize("exclusive", [True, False])
@pytest.mark.parametrize("existing", [True, False])
def test_a_folder_that_cannot_get_its_mode_back_is_taken_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exclusive: bool,
    existing: bool,
) -> None:
    """A folder without the owner's write bit is moved with the bit set, and gets its
    own mode at its new name. When that fails, the move is undone. In a new destination
    the folder that moves is the destination itself, with the mode of a ``./`` member."""
    path = tmp_path / "a.tar"
    with tarfile.open(path, "w") as tf:
        for name in ("locked" if existing else "./", "z"):
            folder = tarfile.TarInfo(name)
            folder.type = tarfile.DIRTYPE
            folder.mode = 0o555 if name != "z" else 0o755
            tf.addfile(folder)
    dest = tmp_path / "new" / "out"
    if existing:
        dest.mkdir(parents=True)
    if not exclusive:
        monkeypatch.setattr(exclusive_rename, "rename_exclusive", _no_such_call)
    real = os.chmod
    failed: list[Path] = []

    def chmod(path: str | int | Path, mode: int, **kwargs: bool) -> None:
        if mode == 0o555 and path in (dest, dest / "locked"):
            failed.append(Path(str(path)))
            raise PermissionError(1, "Operation not permitted", str(path))
        real(path, mode, **kwargs)

    monkeypatch.setattr(os, "chmod", chmod)
    with archivey.open_archive(path) as reader, pytest.raises(PermissionError) as e:
        reader.extract_all(dest, on_problem="discard", policy="standard")
    assert failed
    assert e.value.filename == str(failed[0])
    if existing:
        assert _tree(dest) == {}
    else:
        assert not (tmp_path / "new").exists()


@pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"), reason="no such call elsewhere"
)
@pytest.mark.parametrize("existing", [True, False])
def test_an_empty_folder_made_at_the_moment_of_the_move_is_kept(
    good: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    probe = tmp_path / "probe"
    probe.mkdir()
    try:
        exclusive_rename.rename_exclusive(str(probe), str(tmp_path / "probed"))
    except OSError as error:
        pytest.skip(f"no exclusive rename here: {error}")
    dest = tmp_path / "out"
    if existing:
        dest.mkdir()
    taken = dest / "d" if existing else dest
    real = exclusive_rename.rename_exclusive
    seen: list[int] = []

    def rename(src: str, dst: str) -> None:
        taken.mkdir()
        seen.append(taken.stat().st_ino)
        real(src, dst)

    monkeypatch.setattr(exclusive_rename, "rename_exclusive", rename)
    with (
        archivey.open_archive(good) as reader,
        pytest.raises(ExtractionError, match="Something else was written"),
    ):
        reader.extract_all(dest, on_problem="discard")
    assert [taken.stat().st_ino] == seen
    assert _tree(taken) == {}


@pytest.mark.skipif(os.name == "nt", reason="Windows resolves ``..`` in the text")
@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("relative", [True, False])
def test_a_destination_through_a_symlink_and_its_parent(
    good: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing: bool,
    relative: bool,
) -> None:
    """``alias/..`` is the parent of the folder that ``alias`` points to."""
    (tmp_path / "real" / "inner").mkdir(parents=True)
    (tmp_path / "alias").symlink_to("real/inner")
    if existing:
        (tmp_path / "real" / "new" / "out").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    dest = ("" if relative else f"{tmp_path}/") + "alias/../new/out"
    with archivey.open_archive(good) as reader:
        report = reader.extract_all(dest, on_problem="discard")
    assert [r.path for r in report] == [Path(dest) / name for name in FILES]
    assert _tree(tmp_path / "real" / "new" / "out") == {**FILES, "d": None, "d/e": None}
    assert {p.name for p in tmp_path.iterdir()} == {"real", "alias", "good.zip"}


def test_a_parent_that_cannot_be_made_leaves_nothing(
    good: Path, tmp_path: Path
) -> None:
    dest = tmp_path / "new" / "deeper" / ("n" * 300) / "out"
    with archivey.open_archive(good) as reader, pytest.raises(OSError):
        reader.extract_all(dest, on_problem="discard")
    assert _tree(tmp_path) == {"good.zip": good.read_bytes()}


def test_a_missing_folder_and_its_parent(
    good: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``new/..`` names the current directory, which is there, so it is checked too."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    (work / "mine.txt").write_bytes(b"mine")
    with archivey.open_archive(good) as reader, pytest.raises(ExtractionError):
        reader.extract_all("new/..", on_problem="discard")
    assert _tree(work) == {"mine.txt": b"mine"}


@pytest.mark.parametrize("existing", [True, False])
def test_a_callback_that_changes_the_current_directory(
    good: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    """The output lands in the destination that was checked, and the report spells it as
    the caller did."""
    here, elsewhere = tmp_path / "here", tmp_path / "elsewhere"
    for folder in (here, elsewhere):
        folder.mkdir()
        if existing:
            (folder / "out").mkdir()
    monkeypatch.chdir(here)
    with archivey.open_archive(good) as reader:
        report = reader.extract_all(
            "out", on_problem="discard", on_progress=lambda _: os.chdir(elsewhere)
        )
    assert [r.path for r in report] == [Path("out") / name for name in FILES]
    assert _tree(here / "out") == {**FILES, "d": None, "d/e": None}
    assert _tree(elsewhere) == ({"out": None} if existing else {})


@pytest.mark.skipif(os.name == "nt", reason="a plain rename refuses a taken name there")
@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("code", [errno.EIO, errno.EOPNOTSUPP])
def test_only_a_missing_exclusive_rename_is_replaced_by_a_plain_one(
    good: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing: bool,
    code: int,
) -> None:
    monkeypatch.chdir(tmp_path)
    dest = Path("out")
    if existing:
        dest.mkdir()

    def fail(src: str, dst: str) -> None:
        raise OSError(code, os.strerror(code), src, None, dst)

    monkeypatch.setattr(exclusive_rename, "rename_exclusive", fail)
    with archivey.open_archive(good) as reader:
        if code == errno.EOPNOTSUPP:
            reader.extract_all(dest, on_problem="discard")
            assert _tree(dest) == {**FILES, "d": None, "d/e": None}
            return
        with pytest.raises(OSError) as caught:
            reader.extract_all(dest, on_problem="discard")
    moved = str(dest / "d" if existing else dest)
    assert caught.value.errno == errno.EIO
    assert (caught.value.filename, caught.value.filename2) == (moved, moved)
    assert _tree(tmp_path) == {
        "good.zip": good.read_bytes(),
        **({"out": None} if existing else {}),
    }
