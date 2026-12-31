"""``git_tree_hash()`` and ``archivey hash --git-tree`` give what git gives."""

from __future__ import annotations

import gzip
import io
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest

import archivey
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_USAGE
from archivey.cli.main import main
from archivey.config import ArchiveyConfig, ListingLimits, SpoolLimits
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    LinkTargetNotFoundError,
    ResourceLimitError,
    UnsupportedFeatureError,
)
from archivey.hashing import git_tree_hash
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.measurement import enable_measurement
from archivey.internal.windows_reparse import IO_REPARSE_TAG_SYMLINK
from archivey.types import ArchiveMember
from tests.conftest import run_7z
from tests.test_sevenzip_surrogate_names import _surrogate_7z
from tests.test_windows_reparse import _reparse_buffer, _sevenzip_with_members

requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

# Paths whose order differs between "compare the names" and git's "compare a folder as
# if its name ended in a slash", a name outside ASCII, and content larger than one read.
REPO: dict[str, tuple[str, bytes]] = {
    "a-b": ("100644", b"dash\n"),
    "a/b/c/deep": ("100644", b"deep\n"),
    "a/b.txt": ("100644", b""),
    "a/b0": ("100644", b"zero\n"),
    "a.txt": ("100644", b"dot\n"),
    "a0": ("100755", b"#!/bin/sh\n"),
    "big": ("100644", bytes(range(256)) * 5000),
    "é/ü": ("100644", b"name\n"),
    "link": ("120000", b"a/b/c/deep"),
}


class _Git:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        self("init", "-q")

    def __call__(self, *args: str, stdin: bytes | None = None) -> str:
        done = subprocess.run(
            ["git", *args],
            cwd=self.folder,
            env=self.env,
            input=stdin,
            capture_output=True,
            check=True,
        )
        return done.stdout.decode().strip()

    def tree(self, files: dict[str, tuple[str, bytes]]) -> str:
        """The tree of ``files``, built in the index: no working folder, whose modes and
        symlinks Windows would lose."""
        lines = [
            f"{mode} {self('hash-object', '-w', '--stdin', stdin=data)}\t{path}\n"
            for path, (mode, data) in files.items()
        ]
        self("read-tree", "--empty")
        self("update-index", "--index-info", stdin="".join(lines).encode())
        return self("write-tree")


@pytest.fixture
def git(tmp_path: Path) -> _Git:
    folder = tmp_path / "repo"
    folder.mkdir()
    return _Git(folder)


class _Pipe(io.RawIOBase):
    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: bytearray) -> int:  # type: ignore[override]
        return self._data.readinto(buffer)


def _tar(*entries: tuple[str, bytes | str | None], mode: int = 0o644) -> io.BytesIO:
    """A TAR of ``(name, content)``: bytes are a file, ``None`` a directory, ``"=x"`` a
    hard link to ``x``, ``"@x"`` a symlink to it and ``"!"`` a FIFO."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", errors="surrogateescape") as tar:
        for name, content in entries:
            info = tarfile.TarInfo(name)
            info.mode = mode
            if isinstance(content, bytes):
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
                continue
            if content is None:
                info.type = tarfile.DIRTYPE
            elif content == "!":
                info.type = tarfile.FIFOTYPE
            else:
                info.type = tarfile.LNKTYPE if content[0] == "=" else tarfile.SYMTYPE
                info.linkname = content[1:]
            tar.addfile(info)
    out.seek(0)
    return out


def _hash(source: object, **options: object) -> str:
    with archivey.open_archive(source) as reader:  # type: ignore[arg-type]
        return git_tree_hash(reader, **options)  # type: ignore[arg-type]


@requires_git
@pytest.mark.parametrize("fmt", ["tar", "tar.gz", "zip"])
@pytest.mark.parametrize("prefix", ["", "project-1.0/"])
def test_git_archive_has_the_hash_of_its_tree(git: _Git, fmt: str, prefix: str) -> None:
    tree = git.tree(REPO)
    out = git.folder / f"out.{fmt}"
    git("archive", f"--format={fmt}", f"--prefix={prefix}", "-o", str(out), tree)
    count = 1 if prefix else 0
    assert _hash(out, strip_components=count) == tree
    with archivey.open_archive(out, streaming=True) as reader:
        assert git_tree_hash(reader, strip_components=count) == tree
    with archivey.open_pipe(_Pipe(out.read_bytes())) as reader:
        assert git_tree_hash(reader, strip_components=count) == tree


@requires_git
@pytest.mark.skipif(os.name == "nt", reason="Windows folders have no Unix modes")
def test_a_folder_and_a_7z_of_it(git: _Git, tmp_path: Path) -> None:
    tree = git.tree(REPO)
    git("checkout-index", "-a")
    with archivey.open_archive(git.folder) as reader:
        assert (
            git_tree_hash(reader, members=lambda m: not m.name.startswith(".git/"))
            == tree
        )
        with pytest.raises(UnsupportedFeatureError, match="Git cannot track"):
            git_tree_hash(reader)
    if shutil.which("7z") is None:
        pytest.skip("the 7z half needs 7z")
    packed = tmp_path / "packed.7z"
    run_7z(["a", "-snl", str(packed), ".", "-x!.git"], cwd=git.folder, check=True)
    assert _hash(packed) == tree
    unread = ArchiveyConfig(read_link_targets=False)
    for streaming in (False, True):
        with archivey.open_archive(
            packed, streaming=streaming, config=unread
        ) as reader:
            assert git_tree_hash(reader) == tree


@requires_git
def test_a_zip_written_to_a_pipe_and_read_from_one(git: _Git) -> None:
    """Such a ZIP gives no size before a file's data, and says only at its end that a
    member is a symlink."""

    class Unseekable(io.RawIOBase):
        def __init__(self) -> None:
            self.data = bytearray()

        def writable(self) -> bool:
            return True

        def write(self, data: bytes) -> int:  # type: ignore[override]
            self.data += data
            return len(data)

    out = Unseekable()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:  # type: ignore[arg-type]
        for name, (mode, data) in REPO.items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = int(mode, 8) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
    with archivey.open_pipe(_Pipe(bytes(out.data))) as reader:
        assert git_tree_hash(reader) == git.tree(REPO)


@requires_git
def test_links_and_replaced_copies(git: _Git) -> None:
    source = _tar(
        ("d", None),
        ("d/empty", None),
        ("f", b"old"),
        ("to-old", "=f"),
        ("s", "@f"),
        ("to-symlink", "=s"),
        ("to-link", "=to-old"),
        ("./f", b"new"),
        ("bad\udcff", b"raw"),
    )
    old, new = ("100644", b"old"), ("100644", b"new")
    symlink = ("120000", b"f")
    expected = {"to-old": old, "to-link": old, "f": new}
    expected |= {"s": symlink, "to-symlink": symlink}
    named = {**expected, "bad": ("100644", b"raw")}
    # The byte that is not UTF-8 goes to git as it is.
    git.tree(named)
    listing = subprocess.run(
        ["git", "ls-files", "-s", "-z"],
        cwd=git.folder,
        env=git.env,
        capture_output=True,
        check=True,
    ).stdout.replace(b"\tbad\0", b"\tbad\xff\0")
    git("read-tree", "--empty")
    git("update-index", "-z", "--index-info", stdin=listing)
    assert _hash(source) == git("write-tree")


@pytest.mark.parametrize(
    "entries", [[], [("d", None), ("d/e", None)]], ids=["no members", "folders"]
)
def test_no_files_is_the_empty_tree(
    entries: list[tuple[str, bytes | str | None]],
) -> None:
    with archivey.open_archive(_tar(*entries), format="tar") as reader:
        assert git_tree_hash(reader) == EMPTY_TREE


def test_only_the_owner_bit_makes_a_file_executable() -> None:
    plain = _hash(_tar(("f", b"x"), mode=0o644))
    assert _hash(_tar(("f", b"x"), mode=0o677)) == plain
    assert _hash(_tar(("f", b"x"), mode=0o700)) != plain


def test_a_path_with_more_folders_than_python_allows_calls() -> None:
    path = "/".join("d" * 5000)
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
        tar.addfile(tarfile.TarInfo(path))
    out.seek(0)
    assert len(_hash(out)) == 40


@pytest.mark.parametrize(
    ("entries", "match"),
    [
        ([("pipe", "!")], "a device"),
        ([("../f", b"")], "Git cannot track"),
        ([("/f", b"")], "Git cannot track"),
        ([("d/.GIT/config", b"")], "Git cannot track"),
        ([("a", b""), ("a.txt", b""), ("a/b", b"")], "'a' as a file and as a folder"),
        ([("a/b", b""), ("a", "@x")], "'a' as a file and as a folder"),
        ([("d", None), ("l", "=d")], "a hard link to a folder"),
        ([("p", "!"), ("l", "=p"), ("p", b"")], "a device"),
    ],
)
def test_what_git_cannot_hold_is_refused(
    entries: list[tuple[str, bytes | str | None]], match: str
) -> None:
    with pytest.raises(UnsupportedFeatureError, match=match):
        _hash(_tar(*entries))


def _git_takes(git: _Git, mode: str, name: str, expected: bool) -> str | None:
    """The hash of a tree with a file ``name`` that holds ``x``, or ``None`` when git
    refuses the name, as ``expected`` says.

    Git for Windows also refuses each name that Windows cannot hold, and a backslash
    separates folders there. ``git_tree_hash`` gives one answer on every system, so
    Windows is not asked.
    """
    if sys.platform == "win32":
        pytest.skip("Git for Windows has more rules")
    blob = git("hash-object", "-w", "--stdin", stdin=b"x")
    git("read-tree", "--empty")
    git(
        # The two settings have different defaults on macOS and Windows.
        *("-c", "core.protectNTFS=true", "-c", "core.protectHFS=false"),
        *("update-index", "--index-info"),
        stdin=f"{mode} {blob}\t{name}\n".encode(),
    )
    assert bool(git("ls-files")) is expected
    return git("write-tree") if expected else None


def _hash_or_none(source: io.BytesIO) -> str | None:
    try:
        return _hash(source)
    except UnsupportedFeatureError as error:
        assert "Git cannot track" in str(error)
        return None


_LIKE_DOT_GIT = [
    *((name, False) for name in (".git", ".GIT", ".git.", ".git ", "git~1")),
    *((name, False) for name in ("GIT~1. ", ".git:x", "x\\.git", "x:y\\.git")),
    *((name, True) for name in (".gitx", ".git~1", "git~2", " .git", ".git. x")),
    *((name, True) for name in ("x:.git", "...", "..\\x", "\\.git")),
]
_SYMLINKS_LIKE_DOT_GITMODULES = [
    *((name, False) for name in (".gitmodules", ".GitModules. ", ".gitmodules:x")),
    *((name, False) for name in (".gitmodules/x", "x\\.gitmodules", "gitmod~1")),
    *((name, False) for name in ("gitmod~4", "GI7EBA~9", "gi7eb~10", "~1000000")),
    *((name, True) for name in (".gitmodulesx", ".gitmodules\\x", "\\.gitmodules")),
    *((name, True) for name in ("gitmod~5", "gi7eba~0", "gi7eb~1")),
    *((name, True) for name in (".gitignore", ".gitattributes")),
]


@pytest.mark.parametrize(("name", "tracked"), _LIKE_DOT_GIT)
def test_names_like_dot_git_are_refused(name: str, tracked: bool) -> None:
    found = _hash_or_none(_tar((f"d/{name}", b"x")))
    assert (found is not None) is tracked


@pytest.mark.parametrize(("name", "tracked"), _SYMLINKS_LIKE_DOT_GITMODULES)
def test_symlinks_like_dot_gitmodules_are_refused(name: str, tracked: bool) -> None:
    symlink = _hash_or_none(_tar((f"d/{name}", "@x")))
    assert (symlink is not None) is tracked
    hard_link = _hash_or_none(_tar(("a", "@x"), (f"d/{name}", "=a")))
    assert (hard_link is not None) is tracked
    # Git tracks a regular file with any of these names.
    assert _hash_or_none(_tar((f"d/{name}", b"x"))) is not None


@requires_git
@pytest.mark.parametrize(("name", "tracked"), _LIKE_DOT_GIT)
def test_git_refuses_the_same_names(git: _Git, name: str, tracked: bool) -> None:
    path = f"d/{name}"
    assert _hash_or_none(_tar((path, b"x"))) == _git_takes(git, "100644", path, tracked)


@requires_git
@pytest.mark.parametrize(("name", "tracked"), _SYMLINKS_LIKE_DOT_GITMODULES)
def test_git_refuses_the_same_symlinks(git: _Git, name: str, tracked: bool) -> None:
    path = f"d/{name}"
    assert _hash_or_none(_tar((path, "@x"))) == _git_takes(git, "120000", path, tracked)
    assert _hash(_tar((path, b"x"))) == _git_takes(git, "100644", path, True)


def test_two_names_with_the_same_bytes_are_refused() -> None:
    # A 7z name is UTF-16, so it can hold the surrogates that stand for the bytes of é.
    archive = _surrogate_7z([("\udcc3\udca9", b"two"), ("é", b"one")])
    with pytest.raises(UnsupportedFeatureError, match="the same path"):
        _hash(io.BytesIO(archive))


@pytest.mark.parametrize("replaced", ["=missing", "@", "!"])
def test_a_replaced_copy_that_git_cannot_hold_does_not_count(replaced: str) -> None:
    assert _hash(_tar(("x", replaced), ("x", b"1"))) == _hash(_tar(("x", b"1")))


@pytest.mark.parametrize("replaced", ["=missing", "@"])
def test_a_link_to_a_replaced_copy_without_a_target_is_refused(replaced: str) -> None:
    with pytest.raises(LinkTargetNotFoundError):
        _hash(_tar(("x", replaced), ("l", "=x"), ("x", b"1")))


@pytest.mark.parametrize("streaming", [False, True])
def test_a_hard_link_is_what_its_own_target_is(streaming: bool) -> None:
    def hashed(source: io.BytesIO, members: Callable[[ArchiveMember], bool]) -> str:
        with archivey.open_archive(source, streaming=streaming) as reader:
            return git_tree_hash(reader, members=members)

    seen: list[str] = []

    def not_the_second(member: ArchiveMember) -> bool:
        seen.append(member.name)
        return len(seen) != 2

    replaced = _tar(("f", b"old"), ("f", b"new"), ("l", "=f"))
    with pytest.raises(UnsupportedFeatureError, match="members= leaves out"):
        hashed(replaced, not_the_second)
    folder = _tar(("f", b"old"), ("f", None), ("l", "=f"))
    with pytest.raises(UnsupportedFeatureError, match="a hard link to a folder"):
        hashed(folder, lambda member: member.name == "l" or member.is_file)


def _link_zip(data: bytes, *, windows: bool) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        info = zipfile.ZipInfo("link")
        info.create_system = 0 if windows else 3
        info.external_attr = 0x400 if windows else 0o120777 << 16
        zf.writestr(info, data)
        zf.writestr("f", b"x")
    return out.getvalue()


_REPARSE = _reparse_buffer(IO_REPARSE_TAG_SYMLINK, "base", "base")


@pytest.mark.parametrize("read_link_targets", [True, False])
@pytest.mark.parametrize("way", ["open", "stream", "pipe"])
@pytest.mark.parametrize(
    ("data", "windows", "expected"),
    [
        (b"base", False, "@base"),
        (b"", False, None),
        (b"x" * 4097, False, None),
        (_REPARSE, True, "@base"),
        (_reparse_buffer(IO_REPARSE_TAG_SYMLINK, "", ""), True, None),
        (b"", True, None),
        (b"some content", True, b"some content"),
        (_REPARSE + b"more", True, _REPARSE + b"more"),
    ],
)
def test_a_zip_symlink_is_the_same_however_it_is_read(
    data: bytes,
    windows: bool,
    expected: bytes | str | None,
    way: str,
    read_link_targets: bool,
) -> None:
    source = _link_zip(data, windows=windows)
    config = ArchiveyConfig(read_link_targets=read_link_targets)
    if way == "pipe":
        reader = archivey.open_pipe(_Pipe(source), config=config)
    else:
        reader = archivey.open_archive(
            io.BytesIO(source), streaming=way == "stream", config=config
        )
    with reader:
        if expected is None:
            with pytest.raises(LinkTargetNotFoundError, match="Link target is unknown"):
                git_tree_hash(reader)
        else:
            assert git_tree_hash(reader) == _hash(_tar(("link", expected), ("f", b"x")))


@pytest.mark.parametrize("read_link_targets", [True, False])
@pytest.mark.parametrize("streaming", [False, True])
def test_a_solid_7z_member_flagged_as_a_link_is_what_its_data_is(
    tmp_path: Path, streaming: bool, read_link_targets: bool
) -> None:
    archive = tmp_path / "odd.7z"
    content = b"some content" * 5000
    _sevenzip_with_members(
        archive,
        [
            ("a", 0x20, b"before"),
            ("file", 0x420, content),
            ("link", 0x420, _REPARSE),
            ("z", 0x20, b"after"),
        ],
    )
    config = ArchiveyConfig(read_link_targets=read_link_targets)
    expected = _tar(
        ("a", b"before"), ("file", content), ("link", "@base"), ("z", b"after")
    )
    total = len(b"before") + len(content) + len(_REPARSE) + len(b"after")
    with (
        enable_measurement(),
        archivey.open_archive(archive, streaming=streaming, config=config) as reader,
    ):
        assert git_tree_hash(reader) == _hash(expected)
        assert isinstance(reader, BaseArchiveReader)
        # One read: nothing is decoded again for the flagged members. A random-access
        # listing that reads link targets has decoded them before the pass.
        if streaming or not read_link_targets:
            assert reader.bytes_decompressed == total


def test_link_data_kept_from_a_pipe_counts_as_metadata() -> None:
    out = io.BytesIO()
    target = "x" * 4000
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for number in range(5):
            zf.writestr(
                str(number), _reparse_buffer(IO_REPARSE_TAG_SYMLINK, target, target)
            )
    with archivey.open_pipe(_Pipe(out.getvalue())) as reader:
        assert len(git_tree_hash(reader)) == 40
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=30_000))
    reader = archivey.open_pipe(_Pipe(out.getvalue()), config=config)
    with reader, pytest.raises(ResourceLimitError):
        git_tree_hash(reader)


@pytest.mark.parametrize("way", ["open", "stream", "pipe"])
def test_damage_in_a_symlink_target_is_reported_as_damage(way: str) -> None:
    source = _link_zip(b"base", windows=False).replace(b"base", b"bent", 1)
    if way == "pipe":
        reader = archivey.open_pipe(_Pipe(source))
    else:
        reader = archivey.open_archive(io.BytesIO(source), streaming=way == "stream")
    with reader, pytest.raises(CorruptionError):
        git_tree_hash(reader)


@pytest.mark.parametrize("way", ["open", "stream", "pipe"])
def test_damage_in_a_replaced_symlink_gives_no_hash(way: str) -> None:
    out = io.BytesIO(_link_zip(b"base", windows=False).replace(b"base", b"bent", 1))
    with zipfile.ZipFile(out, "a") as zf, pytest.warns(UserWarning, match="Duplicate"):
        zf.writestr("link", b"replacement")
    out.seek(0)
    if way == "pipe":
        reader = archivey.open_pipe(_Pipe(out.getvalue()))
    else:
        reader = archivey.open_archive(out, streaming=way == "stream")
    with reader, pytest.raises(CorruptionError):
        git_tree_hash(reader)


@pytest.mark.parametrize("read_link_targets", [True, False])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("fmt", ["zip", "7z"])
def test_a_file_flagged_as_a_link_is_held_to_the_ratio(
    tmp_path: Path, fmt: str, streaming: bool, read_link_targets: bool
) -> None:
    bomb = bytes(20 * 1024 * 1024)
    archive = tmp_path / f"bomb.{fmt}"
    if fmt == "7z":
        _sevenzip_with_members(archive, [("bomb", 0x420, bomb)], lzma2=True)
    else:
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
            info = zipfile.ZipInfo("bomb")
            info.create_system = 0
            info.external_attr = 0x400
            zf.writestr(info, bomb, zipfile.ZIP_DEFLATED)
    config = ArchiveyConfig(read_link_targets=read_link_targets)
    reader = archivey.open_archive(archive, streaming=streaming, config=config)
    with reader, pytest.raises(ResourceLimitError, match="ratio"):
        git_tree_hash(reader)


@pytest.mark.parametrize("way", ["open", "stream", "pipe"])
def test_an_empty_reparse_point_is_reported_once(way: str) -> None:
    source = _link_zip(b"", windows=True)
    if way == "pipe":
        reader = archivey.open_pipe(_Pipe(source))
    else:
        reader = archivey.open_archive(io.BytesIO(source), streaming=way == "stream")
    with reader:
        with pytest.raises(LinkTargetNotFoundError):
            git_tree_hash(reader)
        counts = reader.diagnostics.counts
    assert counts.get(DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE) == 1


def test_a_backslash_in_a_windows_zip_separates_folders() -> None:
    """``git archive`` marks its regular files as Windows ones too, so a literal
    backslash in its ZIP cannot be told from a separator (docs/cli.md says so)."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        info = zipfile.ZipInfo("x")
        info.filename = "src\\a.txt"
        info.create_system = 0
        zf.writestr(info, b"x")
    out.seek(0)
    assert _hash(out) == _hash(_tar(("src/a.txt", b"x")))


def test_strip_components_hides_no_file() -> None:
    inside = ("p/f", b"x")
    assert _hash(_tar(("p", None), inside), strip_components=1) == _hash(
        _tar(("f", b"x"))
    )
    with pytest.raises(UnsupportedFeatureError, match="leaves nothing of the path"):
        _hash(_tar(inside, ("beside", b"")), strip_components=1)
    with pytest.raises(UnsupportedFeatureError, match="leaves nothing of the path"):
        _hash(_tar(inside), strip_components=10**30)
    with pytest.raises(UnsupportedFeatureError, match="every file in one folder"):
        _hash(_tar(inside, ("q/g", b"")), strip_components=1)


def test_damage_and_missing_data_give_no_hash() -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("ok", b"fine")
        zf.writestr("bad", b"HELLOWORLD")
    damaged = out.getvalue().replace(b"HELLOWORLD", b"HELLOWORLE")
    with pytest.raises(CorruptionError):
        _hash(io.BytesIO(damaged))
    with pytest.raises(LinkTargetNotFoundError):
        _hash(_tar(("l", "=nowhere")))
    linked = _tar(("f", b"x"), ("l", "=f"))
    with pytest.raises(UnsupportedFeatureError, match="members= leaves out"):
        _hash(linked, members=["l"])


def test_a_file_of_unknown_size_is_held_to_the_spool_limit(tmp_path: Path) -> None:
    data = gzip.compress(b"hello")
    named = archivey.ArchiveyConfig(spool_limits=SpoolLimits(max_bytes=5))
    with archivey.open_archive(io.BytesIO(data), config=named) as reader:
        assert len(git_tree_hash(reader)) == 40
    small = archivey.ArchiveyConfig(spool_limits=SpoolLimits(max_bytes=4))
    archive = tmp_path / "f.gz"
    archive.write_bytes(data)
    with (
        archivey.open_archive(archive, config=small) as reader,
        pytest.raises(ResourceLimitError, match="git_tree_hash") as caught,
    ):
        git_tree_hash(reader)
    assert caught.value.archive_name == str(archive)


@pytest.mark.parametrize("count", [-1, True, "1"])
def test_a_wrong_strip_components_is_a_usage_error(count: object) -> None:
    with pytest.raises(ArchiveyUsageError, match="strip_components"):
        _hash(_tar(("f", b"")), strip_components=count)


def test_a_path_in_place_of_a_reader_is_a_usage_error() -> None:
    for wrong in ("a.zip", None):
        with pytest.raises(ArchiveyUsageError, match="ForwardArchiveReader"):
            git_tree_hash(wrong)  # type: ignore[arg-type]


def _run(*argv: str | Path) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(["hash", *map(str, argv)], out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_command_line(tmp_path: Path) -> None:
    path = tmp_path / "a.tar"
    path.write_bytes(_tar(("p/f", b"x"), ("p/.git/HEAD", b"y")).getvalue())
    expected = _hash(_tar(("f", b"x")))
    strip = ("--git-tree", "--strip-components", "1")
    assert _run(path, *strip, "--exclude", ".git") == (EXIT_OK, f"{expected}\n", "")
    assert _run(path, *strip, "p/f") == (EXIT_OK, f"{expected}\n", "")

    code, out, err = _run(path, *strip)
    assert (code, out) == (EXIT_FAIL, "")
    assert "Git cannot track a file at this path" in err
    code, out, err = _run(path, *strip, "nothing")
    assert (code, out) == (EXIT_FAIL, "")
    assert "matched no members" in err


@pytest.mark.parametrize(
    "options",
    [
        ("--git-tree", "--json"),
        ("--git-tree", "--tag"),
        ("--git-tree", "-a", "sha1"),
        ("--git-tree", "--strip-components", "x"),
        ("--strip-components", "1"),
    ],
)
def test_options_that_do_not_go_together(
    options: tuple[str, ...], tmp_path: Path
) -> None:
    path = tmp_path / "a.tar"
    path.write_bytes(_tar(("f", b"x")).getvalue())
    try:
        code = _run(path, *options)[0]
    except SystemExit as exc:  # argparse refused the value
        code = exc.code
    assert code == EXIT_USAGE
