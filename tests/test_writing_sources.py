"""``ArchiveWriter.add_path()`` and ``add_members()``: members from disk and from other
archives."""

from __future__ import annotations

import contextlib
import io
import os
import random
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

import archivey
from archivey import (
    ArchiveMember,
    ArchiveyConfig,
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    MemberType,
    ResourceLimitError,
    UnsupportedFeatureError,
)
from archivey.config import ExtractionLimits, SalvageLimits
from archivey.diagnostics import DiagnosticCode, DiagnosticPolicy
from archivey.exceptions import DiagnosticRaisedError, LinkTargetNotFoundError
from archivey.internal.writing import disk
from archivey.internal.writing.destination import _same_entry
from archivey.writing import ArchiveWriter, create_archive
from tests.conftest import run_7z

if TYPE_CHECKING:
    from collections.abc import Callable

posix = pytest.mark.skipif(os.name == "nt", reason="needs POSIX files")
FORMATS = ["tar", "zip", "7z"]


def _build(
    fmt: str, fill: Callable[[ArchiveWriter], object], **kwargs: Any
) -> tuple[bytes, ArchiveWriter]:
    out = io.BytesIO()
    with create_archive(out, fmt, **kwargs) as archive:
        fill(archive)
    return out.getvalue(), archive


def _read(data: bytes) -> dict[str, tuple[MemberType, object]]:
    """Each member's type, and its data or its link target."""
    with archivey.open_archive(io.BytesIO(data)) as reader:
        assert reader.verify_all().ok
        return {
            m.name: (m.type, reader.read(m) if m.is_file else m.link_target)
            for m in reader.members()
        }


def _skipped(archive: ArchiveWriter) -> dict[str, str]:
    return {
        d.context.member_name: d.context.reason  # ty: ignore[unresolved-attribute]
        for d in archive.diagnostics.retained
        if d.code is DiagnosticCode.MEMBER_NOT_WRITTEN
    }


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "sub/deep").mkdir(parents=True)
    (root / "b.txt").write_bytes(b"bbb")
    (root / "a.txt").write_bytes(b"a" * 10)
    (root / "sub/c").write_bytes(b"")
    (root / "sub/deep/d").write_bytes(b"d" * 2_500_000)
    return root


# -- from disk --------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", FORMATS)
def test_folder(fmt: str, tree: Path) -> None:
    data, archive = _build(fmt, lambda a: a.add_path(tree))
    read = _read(data)
    assert list(read) == [
        "proj/",
        "proj/a.txt",
        "proj/b.txt",
        "proj/sub/",
        "proj/sub/c",
        "proj/sub/deep/",
        "proj/sub/deep/d",
    ]
    assert read["proj/sub/deep/d"][1] == b"d" * 2_500_000
    assert not _skipped(archive)
    with archivey.open_archive(io.BytesIO(data)) as reader:
        member = reader.get("proj/a.txt")
        assert member is not None
        assert member.modified is not None
        assert member.modified_utc().timestamp() == pytest.approx(  # ty: ignore[unresolved-attribute]
            (tree / "a.txt").stat().st_mtime, abs=1
        )


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("name", ["b.txt", "sub/c", "sub/deep/d"])
def test_a_file_that_grows_is_cut_and_reported(
    fmt: str, name: str, tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = (tree / name).read_bytes()
    opened = disk.DiskReader._open_listed_file

    def then_grow(self: Any, member: str, *args: Any) -> int:
        fd = opened(self, member, *args)
        if member == name:
            with open(tree / name, "ab") as file:
                file.write(b"more")
        return fd

    monkeypatch.setattr(disk.DiskReader, "_open_listed_file", then_grow)
    data, archive = _build(fmt, lambda a: a.add_path(tree, name="p"))
    assert _read(data)[f"p/{name}"][1] == old
    (record,) = [
        d
        for d in archive.diagnostics.retained
        if d.code is DiagnosticCode.MEMBER_SOURCE_GREW
    ]
    assert record.context.to_dict() == {
        "kind": "member_source_grew",
        "archive_name": None,
        "member_name": f"p/{name}",
        "stored_size": len(old),
    }


def test_a_file_that_changes_before_it_is_opened(tree: Path) -> None:
    def grow(member: ArchiveMember) -> ArchiveMember:
        if member.name == "p/b.txt":
            with open(tree / "b.txt", "ab") as file:
                file.write(b"more")
        return member

    old = (tree / "b.txt").read_bytes()
    assert old
    data, archive = _build("tar", lambda a: a.add_path(tree, name="p", filter=grow))
    assert _read(data)["p/b.txt"][1] == old
    assert archive.diagnostics.counts == {DiagnosticCode.MEMBER_SOURCE_GREW: 1}

    def cut(member: ArchiveMember) -> ArchiveMember:
        if member.name == "p/b.txt":
            os.truncate(tree / "b.txt", 0)
        return member

    with pytest.raises(OSError, match="changed size"):
        _build("tar", lambda a: a.add_path(tree, name="p", filter=cut))

    # None of it is written yet, so it is left out like a file that can't be read.
    (tree / "b.txt").write_bytes(old)
    data, archive = _build(
        "tar",
        lambda a: a.add_path(tree, name="p", filter=cut, on_problem="continue"),
    )
    assert "p/b.txt" not in _read(data)
    assert list(_skipped(archive)) == ["p/b.txt"]


def test_names(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def names(fill: Callable[[ArchiveWriter], object]) -> list[str]:
        return list(_read(_build("tar", fill)[0]))

    assert names(lambda a: a.add_path(tree / "a.txt")) == ["a.txt"]
    assert names(lambda a: a.add_path(tree / "a.txt", name="x/y")) == ["x/y"]
    assert names(lambda a: a.add_path(tree / "sub", name="z"))[0] == "z/"
    assert names(lambda a: a.add_path(tree / "sub", name=""))[:2] == ["c", "deep/"]
    monkeypatch.chdir(tree / "sub")
    assert names(lambda a: a.add_path("."))[0] == "sub/"
    assert names(lambda a: a.add_path("c")) == ["c"]
    with pytest.raises(ArchiveyUsageError, match="'..' part"):
        names(lambda a: a.add_path("c", name="../c"))
    with pytest.raises(ArchiveyUsageError, match="names nothing"):
        names(lambda a: a.add_path("c", name=""))
    with pytest.raises(FileNotFoundError):
        names(lambda a: a.add_path("gone"))
    with pytest.raises(ArchiveyUsageError, match="second time"):
        names(lambda a: [a.add_path("c"), a.add_path("c")])


@posix
def test_links_and_special_files(tree: Path) -> None:
    (tree / "link").symlink_to("a.txt")
    (tree / "to_folder").symlink_to("sub")
    os.link(tree / "a.txt", tree / "z_hard")
    os.mkfifo(tree / "pipe")

    data, archive = _build("tar", lambda a: a.add_path(tree, name="p"))
    read = _read(data)
    assert read["p/link"] == (MemberType.SYMLINK, "a.txt")
    assert read["p/to_folder"] == (MemberType.SYMLINK, "sub")
    assert read["p/z_hard"] == (MemberType.HARDLINK, "p/a.txt")
    assert read["p/pipe"][0] is MemberType.OTHER
    assert not _skipped(archive)

    data, archive = _build("zip", lambda a: a.add_path(tree, name="p"))
    read = _read(data)
    assert read["p/link"] == (MemberType.SYMLINK, "a.txt")
    assert read["p/z_hard"] == (MemberType.FILE, b"a" * 10)
    assert "p/pipe" not in read
    assert list(_skipped(archive)) == ["p/pipe"]

    # The link itself, or what it leads to when the path goes into it.
    data, _ = _build("tar", lambda a: a.add_path(tree / "to_folder"))
    assert _read(data) == {"to_folder": (MemberType.SYMLINK, "sub")}
    data, _ = _build("tar", lambda a: a.add_path(f"{tree}/to_folder/", name="s"))
    assert "s/deep/d" in _read(data)


@posix
def test_hard_link_whose_first_name_is_left_out(tree: Path) -> None:
    os.link(tree / "a.txt", tree / "y_hard")
    os.link(tree / "a.txt", tree / "z_hard")

    def keep(member: ArchiveMember) -> ArchiveMember | None:
        return None if member.name.endswith("a.txt") else member

    data, _ = _build("tar", lambda a: a.add_path(tree, name="", filter=keep))
    read = _read(data)
    assert read["y_hard"] == (MemberType.FILE, b"a" * 10)
    assert read["z_hard"] == (MemberType.HARDLINK, "y_hard")


def test_filter(tree: Path) -> None:
    seen = []

    def change(member: ArchiveMember) -> ArchiveMember | None:
        seen.append(member.name)
        if member.name == "p/sub/":
            return None
        return member.replace(name=member.name.replace("b.txt", "B.TXT"))

    data, _ = _build("zip", lambda a: a.add_path(tree, name="p", filter=change))
    assert list(_read(data)) == ["p/", "p/a.txt", "p/B.TXT"]
    assert "p/sub/c" not in seen  # A folder left out is not even entered.


@pytest.mark.parametrize("fmt", ["tar", "tar.gz", "zip", "7z"])
@pytest.mark.parametrize("exists", [False, True])
def test_the_archive_does_not_pack_itself(tree: Path, fmt: str, exists: bool) -> None:
    path = tree / f"out.{fmt}"
    if exists:
        path.write_bytes(b"old")
    with create_archive(path, overwrite="replace") as archive:
        archive.add_path(tree, name="")
    names = set(_read(path.read_bytes()))
    assert not any("out" in name for name in names)
    assert set(_skipped(archive).values()) == {"it is the archive being written"}
    # The same through a stream that is a file, as a shell's redirection is.
    path.unlink()
    with path.open("wb") as raw, create_archive(raw, fmt) as archive:
        archive.add_path(tree, name="")
    assert "out" not in "".join(_read(path.read_bytes()))


@pytest.mark.parametrize("on_problem", ["stop", "continue"])
def test_a_named_file_is_not_replaced_by_its_own_archive(
    on_problem: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    notes = tmp_path / "notes.zip"
    notes.write_bytes(b"mine")
    for path in ("notes.zip", "./notes.zip", notes):
        with (
            pytest.raises(ArchiveyUsageError, match="would be lost"),
            create_archive("notes.zip", overwrite="replace") as archive,
        ):
            archive.add_bytes("a", b"a")
            archive.add_path(path, on_problem=on_problem)
        assert notes.read_bytes() == b"mine"
    # Not when the caller's own filter leaves it out.
    with create_archive(notes, overwrite="replace") as archive:
        archive.add_path(notes, filter=lambda member: None)
    assert _read(notes.read_bytes()) == {}
    # The unfinished archive's own file is left out: it is nobody's to lose.
    with create_archive(notes, overwrite="replace") as archive:
        (unfinished,) = tmp_path.glob(".notes.zip.*")
        archive.add_path(unfinished)
    assert set(_skipped(archive)) == {unfinished.name}
    # So is a stream's, which is the new archive too.
    with notes.open("wb") as raw, create_archive(raw, "zip") as archive:
        archive.add_path(notes)
    assert set(_skipped(archive)) == {"notes.zip"}


@posix
@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("from_reader", [False, True])
def test_the_archive_does_not_pack_its_second_name(
    tree: Path, fmt: str, from_reader: bool
) -> None:
    out = tree / "a_out"
    with out.open("wb") as raw, create_archive(raw, fmt) as archive:
        os.link(out, tree / "z_second")
        if from_reader:
            with archivey.open_archive(tree) as reader:
                archive.add_members(reader)
        else:
            archive.add_path(tree, name="")
    assert set(_skipped(archive)) == {"a_out", "z_second"}
    assert "b.txt" in _read(out.read_bytes())


@posix
@pytest.mark.parametrize("other", ["a_kept", "z_kept", "sub/out.zip", "OUT.ZIP"])
def test_a_second_name_of_the_replaced_archive_is_a_file(
    tree: Path, other: str
) -> None:
    out = tree / "out.zip"
    out.write_bytes(b"old")
    try:
        os.link(out, tree / other)
    except FileExistsError:
        pytest.skip("the file system ignores case")
    with create_archive(out, overwrite="replace") as archive:
        archive.add_path(tree, name="")
    names = set(_skipped(archive))
    assert "out.zip" in names and other not in names
    assert _read(out.read_bytes())[other] == (MemberType.FILE, b"old")


def test_the_replaced_archive_is_found_where_case_does_not_matter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed, typed = str(tmp_path / "Out.zip"), str(tmp_path / "out.zip")
    Path(listed).write_bytes(b"")
    assert _same_entry(listed, typed)
    monkeypatch.setattr(os, "listdir", lambda path: ["Out.zip", "out.zip"])
    assert not _same_entry(listed, typed)
    assert _same_entry(listed, listed)


@posix
def test_a_hard_link_swapped_after_the_listing_is_refused(tree: Path) -> None:
    os.link(tree / "a.txt", tree / "z_hard")
    (tree.parent / "spare").write_bytes(b"swapped")

    def swap(member: ArchiveMember) -> ArchiveMember:
        if member.name == "z_hard":
            os.replace(tree.parent / "spare", tree / "z_hard")
        return member

    data, archive = _build(
        "zip",
        lambda a: a.add_path(tree, name="", filter=swap, on_problem="continue"),
    )
    assert "z_hard" not in _read(data)
    assert "was replaced since" in _skipped(archive)["z_hard"]


@posix
@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads every file"
)
def test_unreadable_files(tree: Path) -> None:
    (tree / "a.txt").chmod(0)
    (tree / "sub/deep").chmod(0)
    try:
        with pytest.raises(PermissionError):
            _build("tar", lambda a: a.add_path(tree))
        data, archive = _build(
            "tar", lambda a: a.add_path(tree, name="", on_problem="continue")
        )
    finally:
        (tree / "sub/deep").chmod(0o755)
    assert list(_read(data)) == ["b.txt", "sub/", "sub/c", "sub/deep/"]
    assert set(_skipped(archive)) == {"a.txt", "sub/deep/"}


def test_problems_can_be_passed_over(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What test_unreadable_files does, for a machine where the tests run as root.
    real = disk.DiskReader.data
    walk = disk.DirectoryReader._scan_level

    def data(self: Any, member: ArchiveMember, on_grown: Any) -> Any:
        if member.name == "a.txt":
            raise PermissionError("no")
        return real(self, member, on_grown)

    def scan(self: Any, directory: Any, prefix: str, *args: Any) -> Any:
        if prefix == "sub/deep/":
            raise PermissionError("no")
        yield from walk(self, directory, prefix, *args)

    monkeypatch.setattr(disk.DiskReader, "data", data)
    monkeypatch.setattr(disk.DirectoryReader, "_scan_level", scan)
    with pytest.raises(PermissionError):
        _build("tar", lambda a: a.add_path(tree))
    out, archive = _build(
        "tar", lambda a: a.add_path(tree, name="", on_problem="continue")
    )
    assert list(_read(out)) == ["b.txt", "sub/", "sub/c", "sub/deep/"]
    assert set(_skipped(archive)) == {"a.txt", "sub/deep/"}


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_file_that_changes_while_it_is_read(
    fmt: str, tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = tree / "sub/deep/d"
    real = disk._Pieces

    def change(size: int) -> Callable[..., Any]:
        def pieces(file: Any, left: int | None, on_grown: Any) -> Any:
            os.truncate(big, size)
            return real(file, left, on_grown)

        return pieces

    monkeypatch.setattr(disk, "_Pieces", change(5_000_000))
    data, _ = _build(fmt, lambda a: a.add_path(big))
    assert len(_read(data)["d"][1]) == 2_500_000  # ty: ignore[invalid-argument-type]

    big.write_bytes(b"d" * 2_500_000)
    monkeypatch.setattr(disk, "_Pieces", change(1_500_000))
    archive = create_archive(io.BytesIO(), fmt)
    with pytest.raises(OSError, match="ended after 1500000 of the 2500000"):
        archive.add_path(big, on_problem="continue")
    with pytest.raises(ArchiveyUsageError, match="failed while writing"):
        archive.close()


@pytest.mark.parametrize("name", [None, "", "p"])
@pytest.mark.parametrize("ending", ["", "/", "/."])
def test_a_path_that_is_not_there(name: str | None, ending: str, tree: Path) -> None:
    gone = f"{tree}/gone{ending}"
    if name == "" and not ending:
        name = "p"  # A file needs a name.
    archive = create_archive(io.BytesIO(), "tar")
    with pytest.raises(FileNotFoundError):
        archive.add_path(gone, name=name)
    archive.add_path(gone, name=name, on_problem="continue")
    assert list(_skipped(archive)) == [name or gone]
    archive.close()


@posix
@pytest.mark.parametrize("fmt", FORMATS)
def test_owners_can_be_left_out(fmt: str, tree: Path) -> None:
    os.link(tree / "a.txt", tree / "z.txt")
    for owners in (True, False):
        data, archive = _build(fmt, lambda a, o=owners: a.add_path(tree, owners=o))
        with archivey.open_archive(io.BytesIO(data)) as reader:
            members = reader.members()
        assert len(members) == 8
        if fmt == "tar":
            uid = os.getuid() if owners else 0
            assert {m.uid for m in members} == {uid}
            assert any(m.uname for m in members) == owners
        else:
            assert {m.uid is not None for m in members} == {owners and fmt == "zip"}
            # An archive that is not given a user name has none to lose.
            assert owners or not any(
                "uname" in str(d.context) for d in archive.diagnostics.retained
            )


@pytest.mark.parametrize("fmt", ["tar.gz", "zip", "7z"])
def test_reproducible_across_trees(fmt: str, tree: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    shutil.copytree(tree, other, copy_function=shutil.copyfile)
    for path in other.rglob("*"):
        os.utime(path, (1, 1))
    packed = [
        _build(fmt, lambda a, r=root: a.add_path(r, name="p"), reproducible=True)[0]
        for root in (tree, other)
    ]
    assert packed[0] == packed[1]


def _on_disk(root: Path) -> dict[str, str | bytes | None]:
    """What each path under ``root`` holds: a link's target, a file's bytes, or ``None``
    for a directory."""
    return {
        path.relative_to(root).as_posix(): os.readlink(path)
        if path.is_symlink()
        else None
        if path.is_dir()
        else path.read_bytes()
        for path in root.rglob("*")
    }


@posix
@pytest.mark.skipif(not shutil.which("tar"), reason="needs tar")
def test_gnu_tar_unpacks_the_same_tree(tree: Path, tmp_path: Path) -> None:
    (tree / "link").symlink_to("a.txt")
    (tree / ("n" * 150)).write_bytes(b"long")
    with create_archive(tmp_path / "x.tar") as archive:
        archive.add_path(tree)
    out = tmp_path / "out"
    out.mkdir()
    subprocess.run(["tar", "-xf", tmp_path / "x.tar", "-C", out], check=True)
    assert _on_disk(out / "proj") == _on_disk(tree)


# -- from another archive ---------------------------------------------------------------


@pytest.fixture
def source_tar(tmp_path: Path) -> Path:
    path = tmp_path / "in.tar.gz"
    with create_archive(path) as archive:
        archive.add_member(ArchiveMember(type=MemberType.DIRECTORY, name="d"))
        archive.add_bytes("d/a", b"one", mode=0o600)
        archive.add_member(
            ArchiveMember(type=MemberType.HARDLINK, name="h", link_target="d/a")
        )
        archive.add_member(
            ArchiveMember(type=MemberType.SYMLINK, name="s", link_target="d/a")
        )
        archive.add_bytes("big", b"x" * 3_000_000)
    return path


def _convert(source: Path, fmt: str, streaming: bool = False, **kwargs: Any) -> Any:
    with archivey.open_archive(source, streaming=streaming) as reader:
        return _build(fmt, lambda a: a.add_members(reader, **kwargs))


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_source_never_raises_a_usage_error(fmt: str, tmp_path: Path) -> None:
    path = tmp_path / "source.tar"
    with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as tar:
        for name, kind in (("d", tarfile.DIRTYPE), ("h", tarfile.LNKTYPE)):
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, "d" if name == "h" else ""
            tar.addfile(info)
        tar.addfile(tarfile.TarInfo("ok"))
    with pytest.raises(ArchiveyError):
        _convert(path, fmt)
    data, archive = _convert(path, fmt, on_problem="continue")
    assert set(_read(data)) == {"d/", "ok"}
    assert set(_skipped(archive)) == {"h"}

    # As a 7z can hold, whose names are UTF-16.
    def half(member: ArchiveMember) -> ArchiveMember | None:
        if member.name == "h":
            return None
        return member.replace(name="\ud800") if member.name == "ok" else member

    data, archive = _convert(path, fmt, on_problem="continue", filter=half)
    assert set(_read(data)) == {"d/"}
    assert set(_skipped(archive)) == {"\ud800"}


def test_tar_to_tar_and_zip(source_tar: Path) -> None:
    original = _read(source_tar.read_bytes())
    for streaming in (False, True):
        data, archive = _convert(source_tar, "tar", streaming)
        assert _read(data) == original
        assert not archive.diagnostics.counts

    data, archive = _convert(source_tar, "zip")
    expected = original | {"h": (MemberType.FILE, b"one")}
    assert _read(data) == expected
    # In one pass the link's data has gone by.
    with pytest.raises(UnsupportedFeatureError, match="has gone by"):
        _convert(source_tar, "zip", streaming=True)
    data, archive = _convert(source_tar, "zip", True, on_problem="continue")
    assert set(_read(data)) == set(original) - {"h"}
    assert set(_skipped(archive)) == {"h"}


@pytest.mark.skipif(not shutil.which("7z") and not shutil.which("7zz"), reason="7z")
@posix
def test_7z_symlinks_keep_their_targets(tree: Path, tmp_path: Path) -> None:
    (tree / "link").symlink_to("a.txt")
    seven = shutil.which("7zz") or shutil.which("7z") or ""
    run_7z(["a", "-snl", str(tmp_path / "x.7z"), str(tree)], check=True, program=seven)
    for fmt in FORMATS:
        data, _ = _convert(tmp_path / "x.7z", fmt)
        assert _read(data)["proj/link"] == (MemberType.SYMLINK, "a.txt")
        with pytest.raises(UnsupportedFeatureError, match="target of the link"):
            _convert(tmp_path / "x.7z", fmt, streaming=True)


class _Pipe(io.RawIOBase):
    """A stream that can only be read forward."""

    def __init__(self, data: Any) -> None:
        self._data = data

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        return self._data.readinto(buffer)


def test_zip_to_tar(tmp_path: Path) -> None:
    path = tmp_path / "in.zip"
    with create_archive(path) as archive:
        archive.add_member(
            ArchiveMember(type=MemberType.SYMLINK, name="s", link_target="a")
        )
        archive.add_bytes("a", b"1")
    data, _ = _convert(path, "tar")
    assert _read(data) == {
        "s": (MemberType.SYMLINK, "a"),
        "a": (MemberType.FILE, b"1"),
    }
    with (
        path.open("rb") as raw,
        archivey.open_pipe(raw) as reader,
        pytest.raises(UnsupportedFeatureError, match="from a pipe"),
    ):
        _build("tar", lambda a: a.add_members(reader))
    with (
        path.open("rb") as raw,
        archivey.open_pipe(io.BufferedReader(_Pipe(raw)), allow_temp_copy=True) as copy,
    ):
        copied, _ = _build("tar", lambda a: a.add_members(copy))
    assert _read(copied) == _read(data)


def test_a_size_that_is_not_known(tmp_path: Path) -> None:
    import gzip

    path = tmp_path / "log.gz"
    path.write_bytes(gzip.compress(b"hello"))
    assert _read(_convert(path, "zip")[0]) == {"log": (MemberType.FILE, b"hello")}
    with pytest.raises(UnsupportedFeatureError, match="not known before"):
        _convert(path, "tar", streaming=True)


@pytest.mark.parametrize("size", [5000, 3_000_000])
@pytest.mark.parametrize("fmt", FORMATS)
def test_damaged_member_never_reads_as_good(
    fmt: str, size: int, tmp_path: Path
) -> None:
    path = tmp_path / "in.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("bad", b"b" * size)
        z.writestr("good", b"g")
    raw = bytearray(path.read_bytes())
    raw[100] ^= 1
    path.write_bytes(raw)
    out = tmp_path / f"out.{fmt}"
    with pytest.raises(CorruptionError):
        _convert(path, fmt)
    if size == 5000:
        # The damage shows before the member is begun, so it can be left out.
        data, archive = _convert(path, fmt, on_problem="continue")
        assert _read(data) == {"good": (MemberType.FILE, b"g")}
        assert set(_skipped(archive)) == {"bad"}
        return
    with (
        archivey.open_archive(path) as reader,
        pytest.raises(CorruptionError),
        create_archive(out) as archive,
    ):
        archive.add_members(reader, on_problem="continue")
    assert not out.exists()


def test_limits(source_tar: Path) -> None:
    for limits in (
        ExtractionLimits(max_extracted_bytes=1_000_000),
        ExtractionLimits(max_entries=3),
    ):
        for fmt in FORMATS:
            with pytest.raises(ResourceLimitError):
                _convert(source_tar, fmt, limits=limits, on_problem="continue")


def test_hard_link_copies_count_toward_the_limit(tmp_path: Path) -> None:
    path = tmp_path / "in.tar"
    with create_archive(path) as archive:
        archive.add_bytes("a", b"x" * 1_000_000)
        for i in range(20):
            archive.add_member(
                ArchiveMember(type=MemberType.HARDLINK, name=str(i), link_target="a")
            )
    limits = ExtractionLimits(max_extracted_bytes=5_000_000)
    _convert(path, "tar", limits=limits)
    with pytest.raises(ResourceLimitError):
        _convert(path, "zip", limits=limits)


def _linked_tar(path: Path, *entries: tuple[str, bytes | str | None]) -> Path:
    """A TAR of files (their data), hard links (the name they give) and folders."""
    with tarfile.open(path, "w") as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif isinstance(data, str):
                info.type, info.linkname = tarfile.LNKTYPE, data
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return path


def _contents(data: bytes) -> list[tuple[str, MemberType, str | None, bytes]]:
    with archivey.open_archive(io.BytesIO(data)) as reader:
        return [
            (m.name, m.type, m.link_target, b"" if m.is_dir else reader.read(m))
            for m in reader.members()
        ]


def _dropped(archive: ArchiveWriter) -> list[str | None]:
    return [
        d.context.member_name  # ty: ignore[unresolved-attribute]
        for d in archive.diagnostics.retained
        if d.code is DiagnosticCode.MEMBER_METADATA_DROPPED
    ]


@pytest.mark.parametrize("streaming", [False, True])
def test_a_hard_link_that_names_a_hard_link(streaming: bool, tmp_path: Path) -> None:
    path = _linked_tar(tmp_path / "in.tar", ("f", b"data"), ("h1", "f"), ("h2", "h1"))
    data, _ = _convert(path, "tar", streaming)
    file, link = MemberType.FILE, MemberType.HARDLINK
    assert _contents(data) == [
        ("f", file, None, b"data"),
        ("h1", link, "f", b"data"),
        ("h2", link, "f", b"data"),
    ]
    data, _ = _convert(
        path, "tar", streaming, filter=lambda m: None if m.name == "h1" else m
    )
    assert _contents(data)[1:] == [("h2", link, "f", b"data")]
    if not streaming:
        data, archive = _convert(path, "zip")
        assert _dropped(archive) == ["h1", "h2"]
        data, _ = _convert(path, "tar", filter=lambda m: None if m.name == "f" else m)
        assert _contents(data) == [
            ("h1", file, None, b"data"),
            ("h2", link, "h1", b"data"),
        ]


@pytest.mark.parametrize("streaming", [False, True])
def test_a_hard_link_keeps_its_data_when_names_repeat(
    streaming: bool, tmp_path: Path
) -> None:
    path = _linked_tar(
        tmp_path / "in.tar", ("f", b"v1"), ("h1", "f"), ("f", b"v2"), ("h2", "f")
    )
    names = iter("ab")
    data, _ = _convert(
        path,
        "tar",
        streaming,
        filter=lambda m: m.replace(name=next(names)) if m.name == "f" else m,
    )
    file, link = MemberType.FILE, MemberType.HARDLINK
    assert _contents(data) == [
        ("a", file, None, b"v1"),
        ("h1", link, "a", b"v1"),
        ("b", file, None, b"v2"),
        ("h2", link, "b", b"v2"),
    ]


@pytest.mark.parametrize("streaming", [False, True])
def test_a_hard_link_whose_first_name_is_taken_by_another_file(
    streaming: bool, tmp_path: Path
) -> None:
    path = _linked_tar(
        tmp_path / "in.tar", ("f", b"v1"), ("h1", "f"), ("f", b"v2"), ("h2", "h1")
    )
    data, archive = _convert(path, "tar", streaming)
    # A link to "f" would now give the second one's data.
    assert _contents(data)[3] == ("h2", MemberType.HARDLINK, "h1", b"v1")
    assert not _dropped(archive)
    path = _linked_tar(path, ("f", b"v1"), ("x", "f"), ("f", b"v2"), ("h2", "x"))
    data, archive = _convert(
        path,
        "tar",
        streaming,
        filter=lambda m: None if m.name == "x" else m,
        on_problem="continue",
    )
    # No name holds the first one's data any more.
    if streaming:
        assert set(_skipped(archive)) == {"h2"}
    else:
        assert _contents(data)[2] == ("h2", MemberType.FILE, None, b"v1")
        assert _dropped(archive) == ["h2"]


@pytest.mark.parametrize("streaming", [False, True])
def test_a_hard_link_whose_first_name_is_taken_by_a_folder(
    streaming: bool, tmp_path: Path
) -> None:
    path = _linked_tar(
        tmp_path / "in.tar", ("a", b"data"), ("b", "a"), ("a", None), ("c", "b")
    )
    data, _ = _convert(path, "tar", streaming)
    assert _contents(data)[3] == ("c", MemberType.HARDLINK, "b", b"data")


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_copied_hard_link_does_not_take_a_name_back(fmt: str, tmp_path: Path) -> None:
    def no_f(member: ArchiveMember) -> ArchiveMember | None:
        return None if member.name == "f" else member

    path = _linked_tar(tmp_path / "in.tar", ("f", b"v1"), ("h", "f"), ("h", b"v2"))
    data, archive = _convert(path, fmt, filter=no_f)
    assert _contents(data) == [("h", MemberType.FILE, None, b"v2")]
    assert set(_skipped(archive)) == {"h"}
    # The other way round, the link is the member that counts.
    _linked_tar(path, ("f", b"v1"), ("h", b"v2"), ("h", "f"))
    data, archive = _convert(path, fmt, filter=no_f)
    assert _contents(data)[-1] == ("h", MemberType.FILE, None, b"v1")
    assert not _skipped(archive)
    # A later member that is left out takes no name.
    _linked_tar(path, ("h", b"v0"), ("f", b"v1"), ("h", "f"), ("h", b"later"))
    data, archive = _convert(
        path, fmt, filter=lambda m: None if m.size == 5 else no_f(m)
    )
    assert _contents(data)[-1] == ("h", MemberType.FILE, None, b"v1")
    assert not _skipped(archive)


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_filter_sees_the_source_order(fmt: str, tmp_path: Path) -> None:
    path = _linked_tar(
        tmp_path / "x.tar", ("first", b"1"), ("alias", "first"), ("last", b"2")
    )
    seen: list[str] = []

    def number(member: ArchiveMember) -> ArchiveMember:
        seen.append(member.name)
        return member.replace(name=f"{len(seen)}-{member.name}")

    data, _ = _convert(path, fmt, filter=number)
    assert seen == ["first", "alias", "last"]
    assert {(name, got) for name, _, _, got in _contents(data)} == {
        ("1-first", b"1"),
        ("2-alias", b"1"),
        ("3-last", b"2"),
    }


def test_selection_and_duplicates(tmp_path: Path) -> None:
    path = tmp_path / "in.tar"
    with tarfile.open(path, "w") as tar:
        for name, data in (("a", b"1"), ("../up", b"2"), ("a", b"3"), ("c", b"4")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    for fmt in FORMATS:
        data, archive = _convert(path, fmt, members=lambda m: m.name != "c")
        with archivey.open_archive(io.BytesIO(data)) as reader:
            assert [m.name for m in reader.members()] == ["a", "../up", "a"]
        reports = list(archive.diagnostics.retained)
        if fmt == "7z":  # It has no place for the source's owners, which are 0.
            lost = reports.pop(0)
            assert lost.code is DiagnosticCode.MEMBER_METADATA_DROPPED
        unsafe, twice = reports
        assert unsafe.code is DiagnosticCode.MEMBER_NAME_UNSAFE
        assert unsafe.context.member_name == "../up"
        assert "'..'" in unsafe.context.reason
        assert twice.code is DiagnosticCode.MEMBER_NAME_DUPLICATE
        assert twice.context.member_name == "a"


def test_a_name_that_is_kept_can_be_refused(source_tar: Path) -> None:
    config = ArchiveyConfig(
        diagnostic_policy=DiagnosticPolicy(
            raise_on={DiagnosticCode.MEMBER_NAME_DUPLICATE}
        )
    )
    with (
        archivey.open_archive(source_tar) as reader,
        create_archive(out := io.BytesIO(), "tar", config=config) as archive,
    ):
        archive.add_members(reader)
        # A folder that comes twice is one folder. The first file is not.
        with pytest.raises(DiagnosticRaisedError, match="more than once"):
            archive.add_members(reader)
    assert _read(out.getvalue()) == _read(source_tar.read_bytes())


@pytest.mark.parametrize("fmt", FORMATS)
def test_an_index_that_says_too_much_stops_before_any_work(
    fmt: str, tmp_path: Path
) -> None:
    path = tmp_path / "in.zip"
    with create_archive(path) as archive:
        for i in range(4):
            archive.add_bytes(str(i), b"x" * 1000)
    limits = ExtractionLimits(max_extracted_bytes=2500)
    out = io.BytesIO()
    with (
        archivey.open_archive(path) as reader,
        create_archive(out, fmt) as archive,
    ):
        with pytest.raises(ResourceLimitError, match="hold 4000 bytes"):
            archive.add_members(reader, limits=limits)
        # A choice can bring it under the limit.
        archive.add_members(reader, ["0", "1"], limits=limits)
    assert set(_read(out.getvalue())) == {"0", "1"}


@pytest.mark.parametrize("fmt", FORMATS)
def test_an_ordinary_folder_loses_nothing(fmt: str, tmp_path: Path) -> None:
    folder = tmp_path / "in"
    folder.mkdir()
    for i in range(300):
        (folder / f"{i:03}").write_bytes(b"x")

    def fill(archive: ArchiveWriter) -> None:
        archive.add_path(folder)

    data, archive = _build(fmt, fill)
    # A 7z has no place for an owner, which Windows doesn't give. It says so once.
    lost = fmt == "7z" and os.name != "nt"
    assert sum(archive.diagnostics.counts.values()) == lost
    with archivey.open_archive(io.BytesIO(data)) as reader:
        for member in reader.members():
            assert member.accessed is None
            if fmt != "tar":  # It always has an owner, and 0 when none is known.
                assert (member.uid is None) == (fmt == "7z" or os.name == "nt")
            # Where files have a creation time, ZIP and 7z hold it in the field that
            # readers take for ``ctime`` in an archive with Unix permissions.
            if fmt == "tar" or not hasattr(folder.stat(), "st_birthtime"):
                assert member.ctime is None
    # Reading a file does not change the next archive.
    os.utime(folder / "000", (1, (folder / "000").stat().st_mtime))
    assert _build(fmt, fill)[0] == data


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_hard_link_to_nothing_is_one_members_problem(
    fmt: str, tmp_path: Path
) -> None:
    source = tmp_path / "s.tar"
    with tarfile.open(source, "w") as tar:
        link = tarfile.TarInfo("link")
        link.type, link.linkname = tarfile.LNKTYPE, "gone"
        tar.addfile(link)
        tar.addfile(tarfile.TarInfo("file"))
    data, archive = _convert(source, fmt, on_problem="continue")
    assert list(_read(data)) == ["file"]
    assert set(_skipped(archive)) == {"link"}
    with pytest.raises(LinkTargetNotFoundError):
        _convert(source, fmt)
    # A filter that leaves it out never opens it.
    data, archive = _convert(
        source, fmt, filter=lambda m: None if m.name == "link" else m
    )
    assert list(_read(data)) == ["file"]
    lost = [DiagnosticCode.MEMBER_METADATA_DROPPED] if fmt == "7z" else []  # Owner 0.
    assert [d.code for d in archive.diagnostics.retained] == lost


def test_converting_a_folder_into_itself(tree: Path) -> None:
    out = tree / "out.tar"
    with archivey.open_archive(tree) as reader, create_archive(out) as archive:
        archive.add_members(reader)
    assert not any("out.tar" in name for name in _read(out.read_bytes()))
    assert len(_skipped(archive)) == 1


@pytest.mark.parametrize("fmt", FORMATS)
def test_names_a_filter_chooses(fmt: str, tree: Path) -> None:
    def rename(old: str, new: str) -> Callable[[ArchiveMember], ArchiveMember]:
        return lambda m: m.replace(name=new) if m.name == old else m

    data, _ = _build(fmt, lambda a: a.add_path(tree, filter=rename("proj/", "p")))
    assert next(iter(_read(data))) == "p/"
    for bad in ("../a", "/a", "a\0b"):
        archive = create_archive(io.BytesIO(), fmt)
        with pytest.raises(ArchiveyUsageError, match="refuses the name"):
            archive.add_path(tree, filter=rename("proj/a.txt", bad))
        archive.abort()

    # A name from another archive may be unsafe, but not one that reads as another.
    with archivey.open_archive(tree) as reader:
        data, _ = _build(
            fmt, lambda a: a.add_members(reader, filter=rename("sub/", "../sub"))
        )
        assert "../sub/" in _read(data)
        archive = create_archive(io.BytesIO(), fmt)
        with pytest.raises(UnsupportedFeatureError, match="NUL"):
            archive.add_members(reader, filter=rename("a.txt", "a\0b"))
        archive.abort()


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_a_refused_file_is_closed(tree: Path) -> None:
    with create_archive(io.BytesIO(), "tar") as archive:
        archive.add_path(tree)
        before = len(os.listdir("/proc/self/fd"))
        refusals = []
        for _ in range(5):
            with pytest.raises(ArchiveyUsageError) as caught:
                archive.add_path(tree / "a.txt", name="proj/a.txt")
            refusals.append(caught)
        assert len(os.listdir("/proc/self/fd")) == before


@posix
def test_replacing_a_private_file_is_private_from_the_start(tmp_path: Path) -> None:
    out = tmp_path / "a.tar"
    out.touch()
    out.chmod(0o600)
    with create_archive(out, overwrite="replace"):
        modes = {p.stat().st_mode & 0o777 for p in tmp_path.iterdir()}
    assert modes == {0o600}
    assert out.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("name", ["..\\up", "a\\..\\..\\up", "\\up"])
def test_a_name_that_climbs_on_windows_is_reported(name: str, tmp_path: Path) -> None:
    path = tmp_path / "in.tar"
    with tarfile.open(path, "w") as tar:
        tar.addfile(tarfile.TarInfo(name))
        tar.addfile(tarfile.TarInfo("a\\b"))  # an ordinary name on Linux
    for fmt in ("tar", "zip"):
        _, archive = _convert(path, fmt)
        (report,) = archive.diagnostics.retained
        assert report.code is DiagnosticCode.MEMBER_NAME_UNSAFE
        assert report.context.member_name == name


def _text(seed: int, length: int) -> bytes:
    rng = random.Random(seed)
    return bytes(rng.choices(b"abcdefghij \n", k=length))


@pytest.mark.parametrize("size", [6_000, 1 << 20])
@pytest.mark.parametrize("fmt", FORMATS)
def test_a_member_damaged_in_the_middle_is_left_out(fmt: str, size: int) -> None:
    source = io.BytesIO()
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
        for index, name in enumerate(("a", "b", "c")):
            archive.writestr(name, _text(index, size))
        info = archive.getinfo("b")
    # The decoder returns the bytes before this place, and raises on the next read.
    middle = info.header_offset + 31 + info.compress_size // 2
    source.getbuffer()[middle : middle + 16] = b"\xff" * 16
    with archivey.open_archive(io.BytesIO(source.getvalue())) as reader:
        out, written = _build(
            fmt, lambda a: a.add_members(reader, on_problem="continue")
        )
    assert list(_skipped(written)) == ["b"]
    assert {name: data for name, (_, data) in _read(out).items()} == {
        "a": _text(0, size),
        "c": _text(2, size),
    }


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_small_file_that_shrinks_is_left_out(
    fmt: str, tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = disk._Pieces

    def pieces(file: Any, left: int | None, on_grown: Any) -> Any:
        if left == 1:
            os.truncate(tree / "a.txt", 0)
        return real(file, left, on_grown)

    (tree / "a.txt").write_bytes(b"1")
    monkeypatch.setattr(disk, "_Pieces", pieces)
    out, archive = _build(
        fmt, lambda a: a.add_path(tree, name="", on_problem="continue")
    )
    assert list(_read(out)) == ["b.txt", "sub/", "sub/c", "sub/deep/", "sub/deep/d"]
    assert list(_skipped(archive)) == ["a.txt"]


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_wrong_name_for_a_path_is_a_usage_error(fmt: str, tree: Path) -> None:
    archive = create_archive(io.BytesIO(), fmt)
    with pytest.raises(ArchiveyUsageError, match="takes a str name"):
        archive.add_path(tree / "a.txt", name=123)  # ty: ignore[invalid-argument-type]
    with pytest.raises(ArchiveyUsageError, match="only a folder's name ends in '/'"):
        archive.add_path(tree / "a.txt", name="x/")
    archive.add_path(tree, name="x/")
    archive.close()


def _damage(path: Path, name: str) -> None:
    """Flip a byte of a stored ZIP member."""
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo(name)
    data = bytearray(path.read_bytes())
    data[info.header_offset + 30 + len(name) + 5] ^= 1
    path.write_bytes(data)


def _damaged_zip(path: Path) -> bytes:
    with zipfile.ZipFile(path, "w") as archive:
        for name in ("a", "b", "c"):
            archive.writestr(name, name * 100)
    _damage(path, "b")
    return path.read_bytes()


@pytest.mark.parametrize(
    "opened", ["path", "relative", "file", "raw", "symlink", "fsspec", "fsspec-file"]
)
def test_a_member_left_out_does_not_replace_the_archive_it_is_in(
    opened: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "x.zip"
    before = _damaged_zip(path)
    with contextlib.ExitStack() as stack:
        source: Any = path
        if opened == "relative":
            source = "./x.zip"
        elif opened == "symlink":
            source = tmp_path / "link"
            try:
                source.symlink_to(path)
            except OSError:
                pytest.skip("no symlinks here")
        elif opened.startswith("fsspec"):
            source = pytest.importorskip("fsspec").open(str(path), "rb")
            if opened == "fsspec-file":
                source = stack.enter_context(source)
        elif opened != "path":
            source = stack.enter_context(
                path.open("rb", buffering=0 if opened == "raw" else -1)
            )
        with (
            pytest.raises(UnsupportedFeatureError, match="'b'.*would lose it"),
            archivey.open_archive(source) as reader,
            create_archive(path, overwrite="replace") as archive,
        ):
            archive.add_members(reader, on_problem="continue")
    assert path.read_bytes() == before
    assert not list(tmp_path.glob(".*"))


@pytest.mark.skipif(os.name == "nt", reason="an open file cannot be replaced")
def test_what_the_caller_leaves_out_can_be_replaced(tmp_path: Path) -> None:
    path = tmp_path / "x.zip"
    _damaged_zip(path)
    with (
        archivey.open_archive(path) as reader,
        create_archive(path, overwrite="replace") as archive,
    ):
        archive.add_members(
            reader, lambda member: member.name != "b", on_problem="continue"
        )
    assert list(_read(path.read_bytes())) == ["a", "c"]


@posix
def test_another_name_of_the_replaced_archive_keeps_its_members(tmp_path: Path) -> None:
    path = tmp_path / "x.zip"
    before = _damaged_zip(path)
    os.link(path, tmp_path / "other.zip")
    with (
        archivey.open_archive(tmp_path / "other.zip") as reader,
        create_archive(path, overwrite="replace") as archive,
    ):
        archive.add_members(reader, on_problem="continue")
    assert list(_skipped(archive)) == ["b"]
    assert (tmp_path / "other.zip").read_bytes() == before


@pytest.mark.parametrize("on_problem", ["stop", "continue"])
def test_a_member_the_format_cannot_hold_does_not_replace_its_archive(
    on_problem: Any, tmp_path: Path
) -> None:
    path = tmp_path / "x"
    with tarfile.open(path, "w") as tar:
        pipe = tarfile.TarInfo("pipe")
        pipe.type = tarfile.FIFOTYPE
        tar.addfile(pipe)
    before = path.read_bytes()
    with (
        pytest.raises(UnsupportedFeatureError, match="'pipe'.*would lose it"),
        archivey.open_archive(path) as reader,
        create_archive(path, "zip", overwrite="replace") as archive,
    ):
        archive.add_members(reader, on_problem=on_problem)
    assert path.read_bytes() == before


@pytest.mark.parametrize("copied", [False, True])
@pytest.mark.parametrize("opened", ["path", "file", "fsspec"])
def test_a_piped_member_left_out_does_not_replace_its_archive(
    copied: bool, opened: str, tmp_path: Path
) -> None:
    path = tmp_path / ("x.zip" if copied else "x.tar")
    if copied:
        _damaged_zip(path)
    else:
        with tarfile.open(path, "w") as tar:
            link = tarfile.TarInfo("b")
            link.type, link.linkname = tarfile.LNKTYPE, "nothing"
            tar.addfile(link)
    before = path.read_bytes()
    source: Any = path
    if opened == "fsspec":
        source = pytest.importorskip("fsspec").open(str(path), "rb")
    with (
        path.open("rb") as raw,
        pytest.raises(UnsupportedFeatureError, match="'b'.*would lose it"),
        archivey.open_pipe(
            raw if opened == "file" else source, allow_temp_copy=copied
        ) as reader,
        create_archive(path, "zip", overwrite="replace") as archive,
    ):
        archive.add_members(reader, on_problem="continue")
    assert path.read_bytes() == before


@pytest.mark.parametrize("listed", ["", "paths", "fsspec"])
def test_no_volume_is_replaced_while_a_member_of_the_set_is_left_out(
    listed: str, tmp_path: Path
) -> None:
    whole = _damaged_zip(tmp_path / "whole.zip")
    parts = [tmp_path / f"x.zip.{n:03}" for n in (1, 2, 3)]
    third = len(whole) // 3 + 1
    for index, part in enumerate(parts):
        part.write_bytes(whole[index * third : (index + 1) * third])
    source: Any = parts if listed else parts[0]
    if listed == "fsspec":
        fsspec = pytest.importorskip("fsspec")
        source = [fsspec.open(str(part), "rb") for part in parts]
    with (
        pytest.raises(UnsupportedFeatureError, match="'b'.*would lose it"),
        archivey.open_archive(source) as reader,
        create_archive(parts[1], "zip", overwrite="replace") as archive,
    ):
        archive.add_members(reader, on_problem="continue")
    assert b"".join(part.read_bytes() for part in parts) == whole


@pytest.mark.parametrize("opened", ["path", "list"])
def test_no_rar_volume_is_replaced_while_a_member_is_left_out(
    opened: str, tmp_path: Path
) -> None:
    """The RAR reader finds the other volumes itself, when it is given the first."""
    parts = [tmp_path / f"tinyvol_enc.part{n}.rar" for n in (1, 2)]
    for part in parts:
        shutil.copy(Path(__file__).parent / "fixtures/rar" / part.name, part)
    before = [part.read_bytes() for part in parts]
    with (
        pytest.raises(UnsupportedFeatureError, match="payload.bin.*would lose it"),
        archivey.open_archive(parts if opened == "list" else parts[0]) as reader,
        create_archive(parts[1], "zip", overwrite="replace") as archive,
    ):
        archive.add_members(reader, on_problem="continue")
    assert [part.read_bytes() for part in parts] == before


def test_a_nested_member_left_out_does_not_replace_the_outer_archive(
    tmp_path: Path,
) -> None:
    path = tmp_path / "outer.zip"
    with zipfile.ZipFile(path, "w") as outer:
        outer.writestr("inner.zip", _damaged_zip(tmp_path / "inner.zip"))
    before = path.read_bytes()
    with (
        pytest.raises(UnsupportedFeatureError, match="'b'.*would lose it"),
        archivey.open_archive(path) as outer_reader,
        outer_reader.open_nested("inner.zip") as reader,
        create_archive(path, overwrite="replace") as archive,
    ):
        archive.add_members(reader, on_problem="continue")
    assert path.read_bytes() == before


def test_a_salvaged_archive_is_not_replaced(tmp_path: Path) -> None:
    path = tmp_path / "x.zip"
    before = _damaged_zip(path)
    config = archivey.ArchiveyConfig(salvage=SalvageLimits())
    with archivey.open_archive(path, config=config) as reader:
        with (
            pytest.raises(ArchiveyUsageError, match="would be lost"),
            create_archive(path, overwrite="replace") as archive,
        ):
            archive.add_members(reader, on_problem="continue")
        with create_archive(tmp_path / "new.zip") as archive:
            archive.add_members(reader, on_problem="continue")
    assert path.read_bytes() == before


def _tar_with_a_pipe(path: Path, *, ending: str = "") -> bytes:
    """A file, then a member that a ZIP cannot hold."""
    with tarfile.open(path, f"w:{ending}") as tar:
        tar.addfile(tarfile.TarInfo("a"), io.BytesIO())
        pipe = tarfile.TarInfo("pipe")
        pipe.type = tarfile.FIFOTYPE
        tar.addfile(pipe)
    return path.read_bytes()


@pytest.mark.parametrize("piped", [False, True])
def test_a_script_before_the_archive_does_not_hide_which_file_it_is(
    piped: bool, tmp_path: Path
) -> None:
    path = tmp_path / "install.sh"
    before = b"#!/bin/sh\ntail -n +4 $0 | tar xz\nexit 0\n" + _tar_with_a_pipe(
        path, ending="gz"
    )
    path.write_bytes(before)
    opener: Any = archivey.open_pipe if piped else archivey.open_archive
    with (
        pytest.raises(UnsupportedFeatureError, match="'pipe'.*would lose it"),
        opener(path) as reader,
        create_archive(path, "zip", overwrite="replace") as archive,
    ):
        archive.add_members(reader, on_problem="continue")
    assert path.read_bytes() == before


def test_a_copied_pipe_with_no_name_is_still_its_file(tmp_path: Path) -> None:
    path = tmp_path / "x.zip"
    before = _damaged_zip(path)
    raw = os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)), "rb")
    with archivey.open_pipe(raw, allow_temp_copy=True) as reader:
        # The copy is all that is read from here on.
        raw.close()
        with (
            pytest.raises(UnsupportedFeatureError, match="'b'.*would lose it"),
            create_archive(path, overwrite="replace") as archive,
        ):
            archive.add_members(reader, on_problem="continue")
    assert path.read_bytes() == before


def test_a_copied_stream_is_not_the_file_that_its_name_says(tmp_path: Path) -> None:
    path = tmp_path / "x.zip"
    source: Any = io.BytesIO(_damaged_zip(path))
    source.name = str(path)
    with (
        archivey.open_pipe(source, allow_temp_copy=True) as reader,
        create_archive(path, overwrite="replace") as archive,
    ):
        archive.add_members(reader, on_problem="continue")
    assert list(_skipped(archive)) == ["b"]
    assert list(_read(path.read_bytes())) == ["a", "c"]


def test_a_file_that_fsspec_decompresses_is_not_replaced(tmp_path: Path) -> None:
    fsspec = pytest.importorskip("fsspec")
    path = tmp_path / "x.tar.gz"
    before = _tar_with_a_pipe(path, ending="gz")
    with (
        pytest.raises(UnsupportedFeatureError, match="'pipe'.*would lose it"),
        archivey.open_archive(fsspec.open(str(path), "rb", compression="gzip")) as r,
        create_archive(path, "zip", overwrite="replace") as archive,
    ):
        archive.add_members(r, on_problem="continue")
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "problem", ["member", "listing", "salvage", "filter", "on_problem", "limits"]
)
@pytest.mark.parametrize("ending", ["close", "with"])
def test_catching_the_error_does_not_finish_an_archive_over_its_source(
    ending: str, problem: str, tmp_path: Path
) -> None:
    path = tmp_path / "x.tar"
    before = _tar_with_a_pipe(path)
    if problem == "listing":
        # In the second header, which its checksum then refuses.
        before = before[:600] + b"\1" + before[601:]
        path.write_bytes(before)

    def broken(member: archivey.ArchiveMember) -> archivey.ArchiveMember:
        if member.name == "pipe":
            raise ZeroDivisionError
        return member

    config = archivey.ArchiveyConfig(
        salvage=SalvageLimits() if problem == "salvage" else None
    )
    options: dict[str, Any] = {
        "filter": {"filter": broken},
        "on_problem": {"on_problem": "bad"},
        "limits": {"limits": "bad"},
    }.get(problem, {})
    with archivey.open_archive(path, config=config) as reader:
        archive = create_archive(path, "zip", overwrite="replace")
        with pytest.raises(
            (archivey.ArchiveyError, ArchiveyUsageError, ZeroDivisionError)
        ):
            archive.add_members(reader, **options)
        with pytest.raises(ArchiveyUsageError, match="cannot be completed"):
            if ending == "with":
                with archive:
                    pass
            else:
                archive.close()
    assert path.read_bytes() == before
    assert os.listdir(tmp_path) == ["x.tar"]


@pytest.mark.parametrize("piped", [False, True])
@pytest.mark.parametrize("problem", ["joined", "no end marker"])
def test_an_archive_that_may_hold_more_is_not_replaced(
    problem: str, piped: bool, tmp_path: Path
) -> None:
    path = tmp_path / "x.tar"
    with tarfile.open(path, "w") as tar:
        tar.addfile(tarfile.TarInfo("a"), io.BytesIO())
    whole = path.read_bytes()
    before = whole + whole if problem == "joined" else whole[:512]
    path.write_bytes(before)
    opener: Any = archivey.open_pipe if piped else archivey.open_archive
    with (
        opener(path) as reader,
        pytest.raises(UnsupportedFeatureError, match="would be lost"),
        create_archive(path, "zip", overwrite="replace") as archive,
    ):
        archive.add_members(reader, on_problem="continue")
    assert path.read_bytes() == before


def _tar_of(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return out.getvalue()


@pytest.mark.parametrize("problem", ["joined", "salvage"])
@pytest.mark.parametrize("around", ["the file", "the middle"])
def test_an_archive_around_a_nested_one_that_may_hold_more_is_not_replaced(
    around: str, problem: str, tmp_path: Path
) -> None:
    """Three archives in each other. Only the innermost is converted, over the file."""
    path = tmp_path / "x.tar"
    lost = _tar_of({"lost": b"lost"}) if problem == "joined" else b""
    middle = _tar_of({"inner": _tar_of({"a": b"a"})})
    before = _tar_of({"middle": middle + (lost if around == "the middle" else b"")})
    before += lost if around == "the file" else b""
    path.write_bytes(before)
    plain = archivey.ArchiveyConfig()
    salvage = (
        archivey.ArchiveyConfig(salvage=SalvageLimits())
        if problem == "salvage"
        else plain
    )
    error = ArchiveyUsageError if problem == "salvage" else UnsupportedFeatureError
    with (
        archivey.open_archive(
            path, config=salvage if around == "the file" else plain
        ) as outer,
        outer.open_nested(
            "middle", config=salvage if around == "the middle" else plain
        ) as middle_reader,
        middle_reader.open_nested("inner", config=plain) as reader,
        pytest.raises(error, match="would be lost"),
        create_archive(path, "zip", overwrite="replace") as archive,
    ):
        archive.add_members(reader)
    assert path.read_bytes() == before


@pytest.mark.parametrize("ending", ["close", "with"])
def test_an_archive_around_a_nested_one_that_reports_later_is_not_replaced(
    ending: str, tmp_path: Path
) -> None:
    """The outer pass gets to the data after the end only once ``add_members()`` is
    over."""
    path = tmp_path / "x.tar"
    before = _tar_of({"inner": _tar_of({"a": b"a"})}) + _tar_of({"lost": b"lost"})
    path.write_bytes(before)
    archive = create_archive(path, "zip", overwrite="replace")
    with archivey.open_archive(path, streaming=True) as outer:
        for _, stream in outer.stream_members():
            assert stream is not None
            with archivey.open_pipe(stream, parent=outer) as reader:
                archive.add_members(reader)
    with pytest.raises(UnsupportedFeatureError, match="would be lost"):
        if ending == "with":
            with archive:
                pass
        else:
            archive.close()
    with pytest.raises(ArchiveyUsageError, match="cannot be completed"):
        archive.close()
    assert path.read_bytes() == before
    assert os.listdir(tmp_path) == ["x.tar"]


@pytest.mark.parametrize("ending", ["close", "abort", "error"])
def test_a_replaced_archive_is_checked_once_and_not_held(
    ending: str, tmp_path: Path
) -> None:
    """However often its reader is added, and only until the writer is done."""
    path = tmp_path / "x.tar"
    path.write_bytes(_tar_of(dict.fromkeys("abc", b"")))
    archive = create_archive(path, "zip", overwrite="replace")
    with archivey.open_archive(path) as reader:
        for name in "abc":
            archive.add_members(reader, [name])
        assert len(archive._replaced) == 1
        if ending == "error":
            with pytest.raises(ArchiveyUsageError):
                archive.add_members(reader, on_problem=cast(Any, "bad"))
    if ending == "close":
        archive.close()
        assert list(_read(path.read_bytes())) == ["a", "b", "c"]
    elif ending == "abort":
        archive.abort()
    assert not archive._replaced


def test_a_refused_close_does_not_drop_the_check(tmp_path: Path) -> None:
    """A diagnostic comes from inside a call, where ``close()`` and ``abort()`` are
    refused. The archive is still checked after it."""
    path = tmp_path / "x.tar"
    before = _tar_of({"../a": b"a"}) + _tar_of({"lost": b"lost"})
    path.write_bytes(before)
    refused = []

    def on_diagnostic(_: object) -> None:
        for end in (archive.close, archive.abort):
            with pytest.raises(ArchiveyUsageError, match="busy"):
                end()
            refused.append(end)

    archive = create_archive(
        path, "zip", overwrite="replace", on_diagnostic=on_diagnostic
    )
    with (
        archivey.open_archive(path) as reader,
        pytest.raises(UnsupportedFeatureError, match="would be lost"),
        archive,
    ):
        archive.add_members(reader)
    assert refused
    assert path.read_bytes() == before


@pytest.mark.skipif(os.name == "nt", reason="an open file cannot be replaced")
def test_a_parent_that_reads_another_file_does_not_count(tmp_path: Path) -> None:
    """``parent=`` only shares limits here: the parent's archive is not replaced."""
    other = tmp_path / "other.tar"
    other.write_bytes(_tar_of({"b": b"b"}) + _tar_of({"c": b"c"}))
    path = tmp_path / "x.tar"
    path.write_bytes(_tar_of({"a": b"a"}))
    with archivey.open_archive(other) as parent:
        assert len(parent.members()) == 1
        with (
            archivey.open_archive(path, parent=parent) as reader,
            create_archive(path, "zip", overwrite="replace") as archive,
        ):
            archive.add_members(reader)
    assert _read(path.read_bytes()) == {"a": (MemberType.FILE, b"a")}


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize(
    "first_kept",
    [
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                os.name == "nt", reason="an open file cannot be replaced"
            ),
        ),
        False,
    ],
)
def test_a_link_whose_name_is_taken_is_left_out_only_when_its_data_stays(
    first_kept: bool, fmt: Any, tmp_path: Path
) -> None:
    path = tmp_path / "x"
    with tarfile.open(path, "w") as tar:
        for name, data in (("first", b"one"), ("alias", b""), ("alias", b"two")):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            if not data:
                member.type, member.linkname = tarfile.LNKTYPE, "first"
            tar.addfile(member, io.BytesIO(data))
    before = path.read_bytes()

    def convert() -> None:
        with (
            archivey.open_archive(path) as reader,
            create_archive(path, fmt, overwrite="replace") as archive,
        ):
            archive.add_members(
                reader,
                lambda member: first_kept or member.name != "first",
                on_problem="continue",
            )

    if first_kept:
        convert()
        assert _read(path.read_bytes())["first"] == (MemberType.FILE, b"one")
    else:
        with pytest.raises(UnsupportedFeatureError, match="'alias'.*would lose it"):
            convert()
        assert path.read_bytes() == before


@pytest.mark.parametrize("root", ["./", ".", "/"])
def test_the_root_entry_of_a_tar_is_not_put_in_a_zip(root: str, tmp_path: Path) -> None:
    """``tar cf x.tar .`` stores one. As ``.`` in a ZIP it is a file, which
    ``zipfile`` cannot extract."""
    source = io.BytesIO()
    with tarfile.open(fileobj=source, mode="w") as tar:
        for name in (root, "./sub/"):
            folder = tarfile.TarInfo(name)
            folder.type, folder.mode = tarfile.DIRTYPE, 0o700
            tar.addfile(folder)
        tar.addfile(tarfile.TarInfo("./sub/a"), io.BytesIO())
    with archivey.open_archive(io.BytesIO(source.getvalue())) as reader:
        data, written = _build("zip", lambda a: a.add_members(reader))
    assert not written.diagnostics.retained
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.namelist() == ["sub/", "sub/a"]
        archive.extractall(tmp_path)
    assert (tmp_path / "sub/a").is_file()


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize(
    ("root", "kind"),
    [("./", tarfile.SYMTYPE), (".", tarfile.REGTYPE), ("./", tarfile.LNKTYPE)],
)
def test_a_file_or_link_named_as_the_root_is_reported(
    root: str, kind: bytes, fmt: str
) -> None:
    source = io.BytesIO()
    with tarfile.open(fileobj=source, mode="w") as tar:
        tar.addfile(tarfile.TarInfo("a"), io.BytesIO())
        member = tarfile.TarInfo(root)
        member.type, member.linkname = kind, "" if kind == tarfile.REGTYPE else "a"
        tar.addfile(member)
    with archivey.open_archive(io.BytesIO(source.getvalue())) as reader:
        data, written = _build(fmt, lambda a: a.add_members(reader))
    assert _skipped(written) == {".": "its name names no file"}
    assert list(_read(data)) == ["a"]


def test_a_filter_that_names_a_folder_as_the_root_adds_nothing_to_a_zip(
    tree: Path,
) -> None:
    def to_root(member: ArchiveMember) -> ArchiveMember | None:
        return member.replace(name=".") if member.is_dir else None

    with archivey.open_archive(tree) as reader:
        data, _ = _build("zip", lambda a: a.add_members(reader, filter=to_root))
        assert _read(data) == {}
        data, _ = _build("tar", lambda a: a.add_members(reader, filter=to_root))
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        assert set(tar.getnames()) == {"."}


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_link_named_as_the_root_does_not_replace_its_archive(
    fmt: Any, tmp_path: Path
) -> None:
    path = tmp_path / "x"
    with tarfile.open(path, "w") as tar:
        link = tarfile.TarInfo("./")
        link.type, link.linkname = tarfile.SYMTYPE, "a"
        tar.addfile(link)
    before = path.read_bytes()
    with (
        pytest.raises(UnsupportedFeatureError, match="names no file.*would lose it"),
        archivey.open_archive(path) as reader,
        create_archive(path, fmt, overwrite="replace") as archive,
    ):
        archive.add_members(reader, on_problem="continue")
    assert path.read_bytes() == before
