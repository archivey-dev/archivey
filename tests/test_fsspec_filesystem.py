"""``archivey.fsspec.ArchiveyFileSystem``, the ``archivey://`` protocol.

The tree is the extraction view of the member names
(``dev-docs/topics/remote-archives.md``, DR-23a): these tests check it against what
``extract_all`` writes, and the file system's lifetime, pickling, links, errors and the
consumers that motivate it.
"""

from __future__ import annotations

import contextlib
import gc
import io
import os
import pickle
import subprocess
import sys
import tarfile
import threading
import warnings
import weakref
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar

import pytest

fsspec = pytest.importorskip("fsspec")

import archivey.fsspec as fsspec_module  # noqa: E402
from archivey import (  # noqa: E402
    ArchiveyConfig,
    ArchiveyUsageError,
    DiagnosticCode,
    DiagnosticPolicy,
    ExtractionPolicy,
    open_archive,
)
from archivey.exceptions import CorruptionError, DiagnosticRaisedError  # noqa: E402
from archivey.fsspec import ArchiveyFileSystem  # noqa: E402
from archivey.internal.reader_state import LifecycleState  # noqa: E402
from tests.conftest import case_sensitive  # noqa: E402
from tests.memory_util import assert_costs_at_most, assert_linear, traced_peak  # noqa: E402

T = TypeVar("T")


def _collect() -> None:
    """Collect garbage. PyPy can need more than one collection to free a cycle that
    holds an object with a finalizer (a member stream), and to clear the weak
    references to it."""
    for _ in range(3):
        gc.collect()


def _made_with_no_garbage_around(make: Callable[[], T]) -> T:
    """``make()``, once the garbage other tests left is collected.

    A collection that starts while ``make()`` runs calls their finalizers from its
    frame. When one raises, pytest keeps the exception until the test ends, and its
    traceback keeps ``make()``'s frame with every local in it, so what ``make()``
    dropped would never be collected."""
    _collect()
    return make()


@pytest.fixture
def memfs() -> Iterator[Any]:
    fs = fsspec.filesystem("memory")
    yield fs
    fs.store.clear()
    fs.pseudo_dirs.clear()
    fs.pseudo_dirs.append("")


def _zip_bytes(members: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with warnings.catch_warnings(), zipfile.ZipFile(buf, "w") as zf:
        warnings.simplefilter("ignore", UserWarning)  # "Duplicate name", on purpose
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


def _tar_bytes(
    files: dict[str, bytes], symlinks: dict[str, str] | None = None
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 1_700_000_000
            tf.addfile(info, io.BytesIO(data))
        for name, target in (symlinks or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tf.addfile(info)
    return buf.getvalue()


HOSTILE_ZIP = [
    ("a/b", b"first"),
    ("a/../../x", b"escape"),
    ("/etc/y", b"absolute"),
    ("a/b", b"second"),
    ("c.txt", b"plain"),
]


@pytest.fixture
def hostile(memfs: Any) -> str:
    memfs.pipe("/d/hostile.zip", _zip_bytes(HOSTILE_ZIP))
    return "memory://d/hostile.zip"


def test_entry_point_registers_the_protocol() -> None:
    assert fsspec.get_filesystem_class("archivey") is ArchiveyFileSystem


def test_strict_tree_shows_current_entries_and_reports_refusals(hostile: str) -> None:
    with ArchiveyFileSystem(hostile) as fs:
        assert fs.find("", withdirs=True) == ["a", "a/b", "c.txt"]
        assert fs.cat("a/b") == b"second"
        refused = [
            d
            for d in fs.reader.diagnostics.retained
            if d.code is DiagnosticCode.MEMBER_PATH_REFUSED
        ]
        assert sorted(d.context.member_name for d in refused) == [
            "/etc/y",
            "a/../../x",
        ]
        assert {d.context.policy for d in refused} == {"strict"}


def test_a_chained_url_takes_on_diagnostic_as_an_option(hostile: str) -> None:
    """``on_diagnostic`` is a keyword of the file system, as of ``open_archive``, so a
    chained URL's options carry it without the deprecated config field."""
    seen: list[DiagnosticCode] = []
    with (
        warnings.catch_warnings(),
        fsspec.open(
            f"archivey://etc/y::{hostile}",
            archivey={
                "policy": "standard",
                "on_diagnostic": lambda d: seen.append(d.code),
            },
        ) as f,
    ):
        warnings.simplefilter("error", DeprecationWarning)
        assert f.read() == b"absolute"
    assert DiagnosticCode.MEMBER_PATH_REFUSED in seen


def test_a_chained_url_takes_its_options_by_protocol_name(
    hostile: str, caplog: pytest.LogCaptureFixture
) -> None:
    """``fsspec.open`` (and pandas' ``storage_options``) hand each layer of a chained
    URL the options under its protocol name: a policy and a config reach the file
    system, and a refusal reaches ``on_diagnostic`` and the log."""
    seen: list[DiagnosticCode] = []
    config = ArchiveyConfig(max_retained_diagnostic_references=0)
    with fsspec.open(
        f"archivey://etc/y::{hostile}",
        archivey={
            "policy": "standard",
            "config": config,
            "on_diagnostic": lambda d: seen.append(d.code),
        },
    ) as f:
        assert f.read() == b"absolute"  # rerooted under STANDARD, refused under STRICT
    assert DiagnosticCode.MEMBER_PATH_REFUSED in seen
    assert "'a/../../x' is not in the archivey:// tree" in caplog.text


def test_standard_tree_reroots_absolute_names(hostile: str) -> None:
    with ArchiveyFileSystem(hostile, policy="standard") as fs:
        assert fs.find("") == ["a/b", "c.txt", "etc/y"]
        assert fs.cat("etc/y") == b"absolute"


@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_tree_matches_what_extract_all_writes(
    memfs: Any, tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """DR-23a: the tree and extraction share their name code, so they agree."""
    data = _zip_bytes(
        [
            ("/abs/one", b"1"),
            ("dir/CON.txt", b"reserved"),
            ("dir/ok:name", b"colon"),
            ("x/./y", b"dot"),
            ("x\\back", b"backslash"),
            ("plain", b"p"),
        ]
    )
    memfs.pipe("/d/names.zip", data)
    with ArchiveyFileSystem("memory://d/names.zip", policy=policy) as fs:
        tree = {p: fs.cat(p) for p in fs.find("")}
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(data)) as reader:
        reader.extract_all(dest, policy=policy, on_problem="continue")
    written = {
        p.relative_to(dest).as_posix(): p.read_bytes()
        for p in dest.rglob("*")
        if p.is_file()
    }
    if os.name == "nt" and policy is ExtractionPolicy.TRUSTED:
        # TRUSTED keeps names Windows treats otherwise: a colon names a stream of the
        # file, and a reserved name or a backslash depends on the Windows version.
        # What becomes of them depends on the destination, which the tree does not
        # model, so each is left out of both sides.
        assert tree.pop("dir/ok:name") == b"colon"
        for name in ("dir/CON.txt", "x\\back", "x/back"):
            tree.pop(name, None)
            written.pop(name, None)
    assert tree == written


def _tar_entries(entries: list[tuple[str, str, bytes | str]]) -> bytes:
    """A TAR of ``(kind, name, data or link target)`` entries, in order."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for kind, name, payload in entries:
            info = tarfile.TarInfo(name)
            if kind == "file":
                assert isinstance(payload, bytes)
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
                continue
            assert isinstance(payload, str)
            info.type = {"dir": tarfile.DIRTYPE, "sym": tarfile.SYMTYPE}.get(
                kind, tarfile.LNKTYPE
            )
            info.linkname = payload
            if kind == "dir":
                # TarInfo's default 0o644 leaves a directory unsearchable to anyone
                # but root once extraction applies the mode.
                info.mode = 0o755
            tf.addfile(info)
    return buf.getvalue()


# Every case where extraction decides from the members before one, or from a link.
LINKS_AND_COLLISIONS = [
    ("file", "A.txt", b"upper"),
    ("file", "a.txt", b"lower"),  # collides with A.txt under STRICT and STANDARD
    ("file", "x", b"plain"),
    ("file", "/x", b"abs"),  # its re-root collides with x
    ("file", "f", b"plain f"),
    ("file", "f.", b"dot"),  # its portable spelling collides with f
    ("file", "dup", b"first"),
    ("file", "dup", b"second"),  # the current entry wins
    ("file", "/etc/y", b"SECRET"),
    ("hard", "h", "/etc/y"),  # a hard link to a member STRICT refuses
    ("sym", "s", "/etc/y"),  # a symlink with an absolute target
    ("sym", "ok", "x"),
    ("dir", "d", ""),
    ("sym", "dl", "d"),  # a symlink to a directory
    ("file", "p", b"file p"),
    ("file", "p/q", b"under a file"),
    # Paths through the archive's own symlinks: extraction refuses each of them, and
    # the tree leaves each out.
    ("file", "dl/y", b"through dl"),
    ("dir", "dl/sub", ""),
    ("file", "dl/new/z", b"new dir"),  # a new directory under the link
    ("sym", "chain", "dl"),
    ("file", "chain/w", b"two links"),
    ("dir", "s2", ""),
    ("sym", "s2/up", "../d"),
    ("file", "s2/up/v", b"up and over"),
    ("file", "d/y", b"collides"),  # d/y was written through dl
    ("sym", "dead", "nothere"),
    ("file", "dead/u", b"dangling"),  # refused: the link leads to no directory
    ("sym", "tofile", "x"),
    ("file", "tofile/u", b"under a file"),  # refused
    ("sym", "loop1", "loop2"),
    ("sym", "loop2", "loop1"),  # refused: a loop
    ("sym", "dot", "."),
    ("sym", "s2/out", "../dot/.."),  # refused: leaves through a link
    ("sym", "m/n/self", "self"),  # refused: a loop; its parents m and m/n stay
    # Hard links extraction does not make: no source, a later one, a directory.
    ("hard", "hmissing", "nothere"),
    ("hard", "hforward", "later"),
    ("file", "later", b"after its link"),
    ("hard", "hdir", "d"),
    ("hard", "hsym", "ok"),  # a hard link to a symlink is written as that symlink
    # Case: directories and link targets are exact names, as on a case-sensitive
    # disk; only files and links collide by the policy's key.
    ("file", "c", b"lower c"),
    ("dir", "C", ""),  # written beside c
    ("sym", "Q", "q"),  # dangling, not a loop through itself
    ("hard", "hc", "c"),
    ("file", "HC", b"collides"),  # refused under STRICT and STANDARD: hc has its key
    # A hard link extraction makes in its second pass keeps its name from a later
    # member: k is made from r's bytes, and K, after it, collides with it.
    ("file", "R", b"first R"),
    ("file", "r", b"lost r"),  # not written under STRICT and STANDARD: R has its key
    ("hard", "k", "r"),  # its source is not on disk: made in the second pass
    ("file", "K", b"later K"),  # refused under STRICT and STANDARD: k has its key
    # A symlink reads what its target text leads to among the written paths, not the
    # member stored under that name.
    ("sym", "told", "d/y"),  # "through dl": the stored d/y lost its name to dl/y
    ("sym", "viachain", "dl/w"),  # "two links": no member is named dl/w
    ("sym", "toa", "a.txt"),  # dangling under STRICT and STANDARD: a.txt lost
    (
        "sym",
        "tof",
        "f.",
    ),  # reaches f under STRICT, which writes both f. and the target as f
    ("sym", "toetc", "etc/y"),  # "SECRET" where /etc/y is re-rooted
]


def _written(dest: Path) -> dict[str, tuple[Any, ...]]:
    out: dict[str, tuple[Any, ...]] = {}
    for path in dest.rglob("*"):
        rel = path.relative_to(dest).as_posix()
        if path.is_symlink():
            # What the link reads on disk: the bytes of the file it leads to, or
            # nothing for a directory, a dangling link or a loop.
            out[rel] = ("link", path.read_bytes() if path.is_file() else None)
        elif path.is_dir():
            out[rel] = ("dir",)
        else:
            out[rel] = ("file", path.read_bytes())
    return out


def _listed(fs: ArchiveyFileSystem) -> dict[str, tuple[Any, ...]]:
    out: dict[str, tuple[Any, ...]] = {}
    for path, info in fs.find("", withdirs=True, detail=True).items():
        # Written as a symlink: a symlink, or a hard link to one. A hard link that
        # stays one has a file as its source, so a hard link that is not a file, or
        # whose destination is not its source's name, is a symlink's second name.
        if info.get("islink") and (
            info["member"].type.value == "symlink"
            or info["type"] != "file"
            or info["destination"] != info["member"].link_target
        ):
            out[path] = ("link", fs.cat(path) if info["type"] == "file" else None)
        elif info["type"] == "directory":
            out[path] = ("dir",)
        else:
            out[path] = ("file", fs.cat(path))
    return out


def _tree_paths(fs: ArchiveyFileSystem) -> set[str]:
    """Every path in the file system's tree, each one ``info`` answers by its exact
    name: a node's path is its parents' components."""
    out: set[str] = set()
    stack = [("", fs._get_tree().root)]
    while stack:
        prefix, node = stack.pop()
        for part, child in (node.children or {}).items():
            out.add(prefix + part)
            stack.append((f"{prefix}{part}/", child))
    return out


def test_a_hard_link_to_a_symlink_reads_its_target_from_its_own_directory(
    memfs: Any, tmp_path: Path
) -> None:
    """Extraction writes ``x`` as a symlink with ``d/l``'s target text, ``t``, which
    then leads to the root ``t`` from ``x``'s directory, not to ``d/t``."""
    data = _tar_entries(
        [
            ("file", "t", b"root t"),
            ("dir", "d", ""),
            ("file", "d/t", b"d t"),
            ("sym", "d/l", "t"),
            ("hard", "x", "d/l"),
        ]
    )
    memfs.pipe("/d/hs.tar", data)
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(data)) as reader:
        reader.extract_all(dest)
    if (dest / "x").is_symlink():
        assert (dest / "x").read_bytes() == b"root t"
    with ArchiveyFileSystem("memory://d/hs.tar") as fs:
        assert fs.cat("x") == b"root t"
        assert fs.cat("d/l") == b"d t"
        assert fs.info("x")["destination"] == "t"


# Symlinks whose target text names a member the policy wrote elsewhere, or not at
# all: on disk the target resolves among the written paths, not the stored names.
_SYMLINKS_BY_WRITTEN_PATH = {
    "loser through a link": (
        [
            ("dir", "d", ""),
            ("file", "d/y", b"A"),
            ("sym", "l", "d"),
            ("file", "l/y", b"B"),  # written as d/y: loses to the d/y before it
            ("sym", "s", "l/y"),
        ],
        ExtractionPolicy.STRICT,
    ),
    "renamed loser": (
        [("file", "data", b"Y"), ("file", "data.", b"X"), ("sym", "s", "data.")],
        ExtractionPolicy.STRICT,
    ),
    "case loser": (
        [("file", "README", b"A"), ("file", "readme", b"B"), ("sym", "s", "readme")],
        ExtractionPolicy.STRICT,
    ),
    "renamed target": (
        [("file", "data.", b"A"), ("sym", "s", "data.")],
        ExtractionPolicy.STRICT,
    ),
    "target named as written": (
        [("file", "data.", b"A"), ("sym", "s", "data")],
        ExtractionPolicy.STRICT,
    ),
    "target through a link": (
        [
            ("dir", "d", ""),
            ("file", "d/f", b"A"),
            ("sym", "l", "d"),
            ("sym", "s", "l/f"),
        ],
        ExtractionPolicy.STRICT,
    ),
    "re-rooted target": (
        [("file", "/abs/f", b"A"), ("sym", "s", "abs/f")],
        ExtractionPolicy.STANDARD,
    ),
    "hard link to a symlink, case loser": (
        [
            ("file", "README", b"A"),
            ("file", "readme", b"B"),
            ("sym", "s", "readme"),
            ("hard", "h", "s"),
        ],
        ExtractionPolicy.STRICT,
    ),
    # A ``..`` does not take back a step the disk cannot make: into a name nothing
    # wrote, or into a file. A trailing ``/`` or ``/.`` asks for a directory.
    "back from a missing name": (
        [("file", "f", b"A"), ("sym", "s", "gone/../f")],
        ExtractionPolicy.STRICT,
    ),
    "back from a name written later": (
        [
            ("sym", "s", "later/../f"),
            ("sym", "via", "s"),
            ("file", "f", b"A"),
            ("dir", "later", ""),
        ],
        ExtractionPolicy.STRICT,
    ),
    "back from a file": (
        [("file", "f", b"A"), ("sym", "s", "f/../f")],
        ExtractionPolicy.STRICT,
    ),
    "through a broken link": (
        [
            ("file", "f", b"A"),
            ("sym", "s", "f/../f"),
            ("sym", "t", "gone/../f"),
            ("sym", "via-s", "s"),
            ("sym", "via-s-again", "s"),
            ("sym", "via-t", "t"),
        ],
        ExtractionPolicy.STRICT,
    ),
    "back from a link to a file": (
        [("file", "f", b"A"), ("sym", "l", "f"), ("sym", "s", "l/../f")],
        ExtractionPolicy.STRICT,
    ),
    "a file named as a directory": (
        [
            ("file", "f", b"A"),
            ("sym", "slash", "f/"),
            ("sym", "dot", "f/."),
            ("sym", "via", "slash"),
        ],
        ExtractionPolicy.TRUSTED,
    ),
    "a directory named as one": (
        [
            ("file", "d/f", b"A"),
            ("sym", "slash", "d/"),
            ("sym", "dot", "d/."),
            ("sym", "back", "d/../d/f"),
        ],
        ExtractionPolicy.TRUSTED,
    ),
}


@pytest.mark.skipif(os.name == "nt", reason="a Windows disk trims a trailing dot")
@pytest.mark.parametrize("shape", list(_SYMLINKS_BY_WRITTEN_PATH))
def test_a_symlink_reads_what_its_target_reaches_on_disk(
    memfs: Any, tmp_path: Path, shape: str
) -> None:
    entries, policy = _SYMLINKS_BY_WRITTEN_PATH[shape]
    if "case" in shape and not case_sensitive(tmp_path):
        pytest.skip("a disk that folds case reaches the winner under another case")
    data = _tar_entries(entries)
    memfs.pipe("/d/sl.tar", data)
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(data)) as reader:
        reader.extract_all(dest, policy=policy, on_problem="continue")
    links = [p.name for p in dest.iterdir() if p.is_symlink()]
    assert links
    with ArchiveyFileSystem("memory://d/sl.tar", policy=policy) as fs:
        for name in links:
            if (dest / name).is_dir():
                assert fs.info(name)["type"] == "directory"
            elif (dest / name).exists():
                assert fs.info(name)["type"] == "file"
                assert fs.cat(name) == (dest / name).read_bytes()
            else:
                assert fs.info(name)["type"] == "other"
                with pytest.raises(FileNotFoundError):
                    fs.cat(name)


def test_a_symlink_to_a_directory_lists_and_reads_through(memfs: Any) -> None:
    data = _tar_entries(
        [
            ("dir", "d", ""),
            ("file", "d/f", b"A"),
            ("sym", "d/up", ".."),  # back to the root: listed, not walked into
            ("sym", "s", "d"),
        ]
    )
    memfs.pipe("/d/sd.tar", data)
    with ArchiveyFileSystem("memory://d/sd.tar") as fs:
        assert fs.isdir("s")
        assert fs.ls("s", detail=False) == ["s/f", "s/up"]
        assert fs.cat("s/f") == b"A"
        assert fs.info("s/f")["name"] == "s/f"
        assert fs.info("s/up")["islink"]
        assert fs.cat("s/up/d/f") == b"A"
        assert sorted(fs.find("", withdirs=True)) == ["d", "d/f", "d/up", "s"]


def test_a_symlink_to_the_root_is_a_directory(memfs: Any, tmp_path: Path) -> None:
    data = _tar_entries(
        [
            ("file", "f", b"A"),
            ("sym", "s", "."),
            ("dir", "d", ""),
            ("sym", "d/up", ".."),
        ]
    )
    memfs.pipe("/d/sr.tar", data)
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(data)) as reader:
        reader.extract_all(dest)
    with ArchiveyFileSystem("memory://d/sr.tar") as fs:
        for link in ("s", "d/up"):
            assert (dest / link).is_dir()
            assert fs.info(link)["type"] == "directory"
            listed = sorted(
                name.rpartition("/")[2] for name in fs.ls(link, detail=False)
            )
            assert listed == sorted(os.listdir(dest / link))
            assert fs.cat(f"{link}/f") == b"A"


def _zip_with_a_symlink_with_no_target() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("docs/readme.txt", b"hello")
        for name in ("docs/link", "deep/sub/link"):
            link = zipfile.ZipInfo(name)
            link.create_system = 3
            link.external_attr = 0o120777 << 16
            archive.writestr(link, b"")
    return buffer.getvalue()


def _tar_with_a_symlink_with_no_target() -> bytes:
    return _tar_entries(
        [("file", "docs/readme.txt", b"hello"), ("sym", "docs/link", "")]
        + [("sym", "deep/sub/link", "")]
    )


_JUNCTIONS = Path(__file__).parent / "fixtures" / "external" / "junction"


@pytest.mark.parametrize(
    "archive",
    [
        _zip_with_a_symlink_with_no_target,
        _tar_with_a_symlink_with_no_target,
        # Written by 7-Zip on Windows: a directory symlink and a junction, each with
        # no target recorded.
        (_JUNCTIONS / "junction_7zip_snl.7z").read_bytes,
        (_JUNCTIONS / "junction_7zip_snl.zip").read_bytes,
    ],
    ids=["zip", "tar", "7zip-7z", "7zip-zip"],
)
def test_a_symlink_with_no_target_is_left_out_as_extraction_leaves_it(
    tmp_path: Path, archive: Callable[[], bytes]
) -> None:
    """Extraction writes nothing for it, not even its parents. The tree once read
    the missing target as an empty one, which names the link's own directory, and
    listed the link as that directory."""
    data = archive()
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(data)) as reader:
        unrecorded = [
            member.name for member in reader.members() if member.link_target_unrecorded
        ]
        reader.extract_all(dest)
    assert unrecorded
    with ArchiveyFileSystem(io.BytesIO(data)) as fs:
        assert _listed(fs) == _written(dest)
        assert _tree_paths(fs) == set(_written(dest))
        for name in unrecorded:
            assert not fs.exists(name)
            with pytest.raises(FileNotFoundError):
                fs.ls(name)


def test_a_symlink_whose_target_was_not_read_is_not_called_refused(
    tmp_path: Path,
) -> None:
    """With ``read_link_targets=False`` a ZIP symlink's target stays unread in the
    listing. Extraction reads it and writes the link, so the tree, which leaves the
    link out, must not say that extraction would not write it."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("d/f.txt", b"hello")
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        archive.writestr(link, b"d/f.txt")
    data = buffer.getvalue()
    config = ArchiveyConfig(read_link_targets=False)
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(data), config=config) as reader:
        reader.extract_all(dest)
    # Windows writes the target with its own separator.
    assert os.readlink(dest / "link").replace("\\", "/") == "d/f.txt"
    with ArchiveyFileSystem(io.BytesIO(data), config=config) as fs:
        assert not fs.exists("link")
        assert fs.cat("d/f.txt") == b"hello"
        [report] = [
            d
            for d in fs.reader.diagnostics.retained
            if d.code is DiagnosticCode.MEMBER_PATH_REFUSED
        ]
    assert "read_link_targets" in report.message
    assert "would not write" not in report.message


@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_tree_matches_extraction_on_links_and_collisions(
    memfs: Any, tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """Red with any of these rules removed: the collision key (the plain name in its
    place), the hard-link source check, the symlink target check, the refusal of a
    path under a file or under one of the archive's own links, or following a
    symlink's target through the archive's links (its loop and way-out checks)."""
    data = _tar_entries(LINKS_AND_COLLISIONS)
    memfs.pipe("/d/lc.tar", data)
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(data)) as reader:
        reader.extract_all(dest, policy=policy, on_problem="continue")
    with ArchiveyFileSystem("memory://d/lc.tar", policy=policy) as fs:
        written = _written(dest)
        listed = _listed(fs)
        cached = _tree_paths(fs)
        folded: list[str] = []
        if not case_sensitive(tmp_path):
            # A disk that folds case (Windows, macOS) cannot hold these beside the
            # member before them: the directory C beside the file c under every
            # policy, and under TRUSTED, which keys on the exact name, the files
            # too. Q -> q names itself there, a loop extraction refuses, and a link
            # to a lost name reaches the winner. The tree does not model the disk.
            folded += ["C", "Q", "toa"]
            if policy is ExtractionPolicy.TRUSTED:
                folded += ["a.txt", "HC", "r", "k", "K"]
        for name in folded:
            assert name in listed
            del listed[name]
            cached.discard(name)
            written.pop(name, None)
        if os.name == "nt":
            # Windows collapses ``..`` before following links, so ``../dot/..`` from
            # s2 names the destination itself and extraction keeps the link. The
            # tree follows links as POSIX does and refuses it.
            assert "s2/out" not in listed
            written.pop("s2/out", None)
        assert listed == written
        # Every path ``info`` answers, not only those ``find`` walks to: ``find``
        # does not descend into a file, so it alone misses ``p/q``.
        assert cached == set(written)


@pytest.mark.parametrize("policy", list(ExtractionPolicy))
@pytest.mark.parametrize("kind", ["sym", "hard"])
def test_a_symlink_target_is_checked_from_the_stored_name_too(
    memfs: Any, tmp_path: Path, policy: ExtractionPolicy, kind: str
) -> None:
    r"""``c\d -> ../x`` leaves the destination from the name ``c\d``, and not from
    the ``c/d`` that ``STANDARD`` writes it as. Extraction refuses it for the first.
    On Windows both names are ``c/d``, so only ``STRICT``, which takes no backslash,
    refuses it."""
    entries: list[tuple[str, str, bytes | str]] = [("file", "x", b"hi")]
    if kind == "sym":
        entries.append(("sym", "c\\d", "../x"))
    else:
        entries += [("sym", "e/s", "../x"), ("hard", "c\\d", "e/s")]
    data = _tar_entries(entries)
    memfs.pipe("/d/bs.tar", data)
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(data)) as reader:
        reader.extract_all(dest, policy=policy, on_problem="continue")
    with ArchiveyFileSystem("memory://d/bs.tar", policy=policy) as fs:
        assert _listed(fs) == _written(dest)
        kept = os.name == "nt" and policy is not ExtractionPolicy.STRICT
        assert fs.exists("c") == kept


@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_a_backslash_in_a_name_or_a_target_is_read_as_the_disk_reads_it(
    memfs: Any, tmp_path: Path, policy: ExtractionPolicy
) -> None:
    data = _tar_entries(
        [("file", "p\\q", b"hi"), ("file", "p/r", b"r"), ("sym", "l", "p\\q")]
    )
    memfs.pipe("/d/sep.tar", data)
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(data)) as reader:
        reader.extract_all(dest, policy=policy, on_problem="continue")
    with ArchiveyFileSystem("memory://d/sep.tar", policy=policy) as fs:
        assert _listed(fs) == _written(dest)


def test_a_name_nested_far_past_the_recursion_limit_is_listed(memfs: Any) -> None:
    name = "a/" * 1200 + "f"
    memfs.pipe("/d/deep.tar", _tar_entries([("file", name, b"deep")]))
    with ArchiveyFileSystem("memory://d/deep.tar") as fs:
        assert fs.info(name)["size"] == 4
        assert fs.cat(name) == b"deep"
        assert fs.ls("a/a", detail=False) == ["a/a/a"]
        assert fs.find("") == [name]
        assert fs.du("") == 4


def test_the_tree_grows_with_the_names_not_with_their_depth() -> None:
    """The tree holds one node per component, never a path string per directory, so
    a name 8000 components deep in a 20 KB TAR costs memory in proportion to its
    length: 132 MB with a full path for every ancestor (S48-K4)."""
    data = _tar_entries([("file", "a/" * 8000 + "f", b"deep")])
    with ArchiveyFileSystem(io.BytesIO(data)) as fs:
        fs.reader.members()  # the reader's own listing is not the tree's
        peak = traced_peak(lambda: fs.ls(""))
        assert fs.find("") == ["a/" * 8000 + "f"]
    # Measured: under 6 MB.
    assert peak < 32 * 2**20


def test_finding_a_deep_name_walks_each_directory_once() -> None:
    """``find`` lists each directory from its node, not from its path, so its time grows
    with a name's depth, not with the square of it."""

    def listed(depth: int) -> ArchiveyFileSystem:
        data = _tar_entries([("file", "a/" * depth + "f", b"deep")])
        fs = ArchiveyFileSystem(io.BytesIO(data))
        fs.ls("")  # builds the tree
        return fs

    assert_linear(listed, lambda fs: fs.find(""), small=1000)


def test_a_target_longer_than_a_symlink_can_hold_is_refused_unwalked() -> None:
    """A target over 4096 bytes is refused before it is walked, as ``symlink()``
    refuses it once extraction has made the parents: a target of 60 000 ``./``
    components took 8 s to list, and was listed (S48-K5)."""

    def archive(target: str) -> bytes:
        return _tar_entries(
            [("dir", "d", ""), ("sym", "p/s", target), ("sym", "t", "d")]
        )

    with ArchiveyFileSystem(io.BytesIO(archive("./" * 60_000 + "d"))) as fs:
        fs.reader.members()
        assert fs.find("", withdirs=True) == ["d", "p", "t"]
        (refusal,) = [
            d
            for d in fs.reader.diagnostics.retained
            if d.code is DiagnosticCode.MEMBER_PATH_REFUSED
        ]
        assert refusal.context.member_name == "p/s"
        assert "longer than 4096 bytes" in refusal.context.reason

    def found(data: bytes) -> Callable[[], None]:
        def run() -> None:
            with ArchiveyFileSystem(io.BytesIO(data)) as fs:
                fs.find("", withdirs=True)

        return run

    # Against a target just over the limit, which is refused too.
    assert_costs_at_most(
        20, found(archive("./" * 60_000 + "d")), found(archive("./" * 2_100 + "d"))
    )


def test_a_target_of_4096_bytes_resolves() -> None:
    target = "./" * 2047 + "d"  # 4095 bytes, as long as Linux writes
    data = _tar_entries([("dir", "d", ""), ("sym", "s", target), ("file", "d/f", b"F")])
    with ArchiveyFileSystem(io.BytesIO(data)) as fs:
        assert fs.info("s")["type"] == "directory"
        assert fs.cat("s/f") == b"F"


@contextlib.contextmanager
def _counting_target_walks(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """Count the walks of a link's target inside the block: ``_Tree._walk`` calls
    with ``hops`` above 0. The count is the yielded list's one item."""
    walks = [0]
    real_walk = fsspec_module._Tree._walk

    def counting_walk(self: Any, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("hops"):
            walks[0] += 1
        return real_walk(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(fsspec_module._Tree, "_walk", counting_walk)
        yield walks


@pytest.mark.parametrize("end", ["nope", "f"], ids=["missing", "file"])
def test_a_link_whose_walk_ends_on_no_directory_is_walked_once(
    end: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk that ends on a missing name or on a file, or is refused, is held until
    a member makes a name it found missing. Here 2000 links go through a chain of
    20 links, each 2400 components long (``d/..`` cannot be skipped unwalked: ``d``
    could be a link), which ends on ``end``.

    Counted, not timed: a walk of a link's target is one ``_Tree._walk`` call with
    ``hops`` above 0. The held walks take about 2100 of them; walking every link's
    target again for each of the 2000 links through the chain takes over 40 000.
    A wall-time bound (2 s against 0.3 s measured) failed on a slow Windows runner."""
    entries: list[tuple[str, str, bytes | str]] = [
        ("dir", "d", ""),
        ("file", "f", b"F"),
    ]
    entries += [("sym", f"l{n}", "d/../" * 800 + f"l{n + 1}") for n in range(19)]
    entries.append(("sym", "l19", "d/../" * 800 + end))
    entries += [("sym", f"x{n}", "l0") for n in range(2000)]
    data = _tar_entries(entries)
    with ArchiveyFileSystem(io.BytesIO(data)) as fs:
        fs.reader.members()
        with _counting_target_walks(monkeypatch) as walks:
            assert fs.info("x1999")["type"] == ("file" if end == "f" else "other")
    assert 0 < walks[0] < 5000


@pytest.mark.parametrize(
    "entries",
    [
        # A's check holds K's walk, which finds p missing; p/z then makes p.
        [("sym", "K", "p"), ("sym", "A", "K/z"), ("file", "p/z", b"Z")],
        # J's held walk follows K's: making p drops both.
        [
            ("sym", "K", "p"),
            ("sym", "J", "K"),
            ("sym", "A", "J/z"),
            ("file", "p/z", b"Z"),
        ],
    ],
    ids=["made-later", "through-a-held-link"],
)
def test_a_held_walk_is_dropped_when_its_missing_name_is_made(
    entries: list[tuple[str, str, bytes | str]],
) -> None:
    data = _tar_entries([*entries, ("sym", "M", "K/z")])
    with ArchiveyFileSystem(io.BytesIO(data)) as fs:
        assert fs.cat("M") == b"Z"
        if any(name == "A" for _, name, _ in entries):
            assert fs.cat("A") == b"Z"


def test_a_link_that_many_paths_go_through_is_walked_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A link's walk is kept once it met no missing component: 2000 links through a
    link to a directory 400 deep took 5 s to list when each walked the target
    again.

    Counted, not timed: a walk of a link's target is one ``_Tree._walk`` call with
    ``hops`` above 0. With the walk kept there is 1; walking ``l``'s target again
    for each link through it takes 4000. A wall-time bound (2 s against 0.15 s
    measured) failed on a slow Windows runner.

    400 deep, not deeper: the strict check resolves the link's target as a path,
    and on macOS (``PATH_MAX`` 1024) a longer one cannot be looked up, so
    extraction there refuses the link."""
    deep = "d/" * 400
    entries: list[tuple[str, str, bytes | str]] = [
        ("dir", deep, ""),
        ("sym", "l", deep),
    ]
    entries += [("file", f"{deep}{n}", b"%d" % n) for n in range(2000)]
    entries += [("sym", f"x{n}", f"l/{n}") for n in range(2000)]
    data = _tar_entries(entries)
    with ArchiveyFileSystem(io.BytesIO(data)) as fs:
        fs.reader.members()
        with _counting_target_walks(monkeypatch) as walks:
            assert fs.info("x1999")["type"] == "file"
        assert fs.cat("x7") == b"7"
        assert fs.cat(deep + "1999") == b"1999"
    assert 0 < walks[0] < 100


def test_a_walk_kept_for_a_refused_link_is_dropped() -> None:
    """``p/n`` is refused (``d/L`` leads it out), and the directory ``p`` made for it
    is removed. Its target went through ``K -> p``, which then reached that ``p``:
    a walk kept from there would make ``M -> K/z`` miss the ``p`` made later."""
    data = _tar_entries(
        [
            ("dir", "d", ""),
            ("sym", "d/L", ".."),
            ("sym", "K", "p"),
            ("sym", "p/n", "../K/../d/L/.."),
            ("file", "p/z", b"Z"),
            ("sym", "M", "K/z"),
        ]
    )
    with ArchiveyFileSystem(io.BytesIO(data)) as fs:
        assert fs.find("", withdirs=True) == ["K", "M", "d", "d/L", "p", "p/z"]
        assert fs.cat("M") == b"Z"


def test_a_closed_file_system_lists_nothing(hostile: str) -> None:
    """``close`` drops the tree, so a listing made before it is not served after it
    (S48-K6): ``ls`` and ``info`` raise as they do when nothing listed first."""
    fs = ArchiveyFileSystem(hostile)
    assert fs.ls("", detail=False)
    fs.close()
    with pytest.raises(ArchiveyUsageError):
        fs.ls("")
    with pytest.raises(ArchiveyUsageError):
        fs.info("c.txt")
    assert fs._tree is None


def test_an_error_of_the_callers_source_is_handed_over_as_itself() -> None:
    """fsspec gives some errors to the caller as values, not raised."""

    class RaisesOnce(io.BytesIO):
        error: Exception | None = None

        def read(self, n: int | None = -1, /) -> bytes:
            if self.error is not None:
                error, self.error = self.error, None
                raise error
            return super().read(n)

        def readinto(self, buffer: Any, /) -> int:
            data = self.read(len(buffer))
            buffer[: len(data)] = data
            return len(data)

    # Too large to be read whole at ``open()``, which reads a small member again after
    # a failure: a source that fails once then costs the caller nothing.
    raw = _tar_bytes({"a.txt": b"1" * 100_000, "b.txt": b"2" * 100_000})
    error = CorruptionError("the caller's object")

    source = RaisesOnce(raw)
    with ArchiveyFileSystem(source) as fs:
        source.error = error
        seen: list[BaseException] = []
        assert list(fs.walk("", on_error=seen.append)) == []
        assert seen == [error]

        assert [len(files) for _, _, files in fs.walk("")] == [2]
        source.error = error
        found = fs.cat(["a.txt", "b.txt"], on_error="return")
        assert found["a.txt"] is error
        assert found["b.txt"] == b"2" * 100_000

        source.error = error
        first, second = fs.cat_ranges(["a.txt", "b.txt"], 0, 9)
        assert first is error
        assert second == b"2" * 9


def test_no_carrier_is_in_an_error_given_as_a_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a group and as a cause too, as when a read raises it."""
    from archivey.internal.caller_stop import SourceFailure

    error, other = CorruptionError("the caller's"), OSError("other")
    with ArchiveyFileSystem(io.BytesIO(_tar_bytes({"a.txt": b"1"}))) as fs:

        def raises(exc: Exception) -> Callable[..., Any]:
            def fail(*_args: Any, **_kwargs: Any) -> Any:
                raise exc

            return fail

        group = ExceptionGroup("closing", [SourceFailure(error), other])
        monkeypatch.setattr(fs, "cat_file", raises(group))
        shown = fs.cat(["a.txt"], on_error="return")["a.txt"]
        assert shown.exceptions == (error, other)
        (shown,) = fs.cat_ranges(["a.txt"], 0, 1)
        assert shown.exceptions == (error, other)

        caused = OSError("caused")
        caused.__cause__ = SourceFailure(error)
        monkeypatch.setattr(fs, "ls", raises(caused))
        seen: list[BaseException] = []
        assert list(fs.walk("", on_error=seen.append)) == []
        assert seen == [caused]
        assert caused.__cause__ is error


def test_walk_matches_fsspecs_own(memfs: Any) -> None:
    """The stack-based ``walk`` yields what fsspec's recursive one does."""
    from fsspec.spec import AbstractFileSystem

    names = {"a/b/c.txt": b"1", "a/d.txt": b"2", "e/f/g/h.txt": b"3", "i.txt": b"4"}
    memfs.pipe("/d/w.tar", _tar_bytes(names))
    with ArchiveyFileSystem("memory://d/w.tar") as fs:
        for kwargs in (
            {},
            {"maxdepth": 1},
            {"maxdepth": 2},
            {"topdown": False},
            {"topdown": False, "maxdepth": 2},
            {"detail": True},
        ):
            ours = list(fs.walk("", **kwargs))
            theirs = list(AbstractFileSystem.walk(fs, "", **kwargs))
            assert ours == theirs, kwargs
        assert list(fs.walk("a")) == list(AbstractFileSystem.walk(fs, "a"))
        # ``ls`` lists one directory's entries, sorted, each as ``info`` gives it.
        for path, expected in (
            ("", ["a", "e", "i.txt"]),
            ("a", ["a/b", "a/d.txt"]),
            ("a/", ["a/b", "a/d.txt"]),
            ("a/b", ["a/b/c.txt"]),
            ("e/f", ["e/f/g"]),
        ):
            assert fs.ls(path, detail=False) == expected
            assert fs.ls(path, detail=True) == [fs.info(name) for name in expected]
        # A file lists as itself, as current fsspec's ``ls`` does; the oldest
        # fsspec CI installs lists nothing, so this is not compared with it.
        for path in ("a/b/c.txt", "i.txt"):
            assert fs.ls(path) == [fs.info(path)]
            assert fs.ls(path, detail=False) == [path]
        with pytest.raises(FileNotFoundError):
            fs.ls("missing")


def test_info_carries_size_mtime_and_member(memfs: Any) -> None:
    memfs.pipe("/d/t.tar", _tar_bytes({"f.txt": b"hello"}))
    with ArchiveyFileSystem("memory://d/t.tar") as fs:
        info = fs.info("f.txt")
        assert info["type"] == "file"
        assert info["size"] == 5
        assert info["mtime"] == 1_700_000_000
        assert info["member"].name == "f.txt"
        assert fs.info("")["type"] == "directory"


def test_links_open_their_target_and_unresolved_ones_are_other(memfs: Any) -> None:
    memfs.pipe(
        "/d/l.tar",
        _tar_bytes({"a/f.txt": b"data"}, symlinks={"link": "a/f.txt", "dead": "nope"}),
    )
    with ArchiveyFileSystem("memory://d/l.tar") as fs:
        link = fs.info("link")
        assert link["type"] == "file"
        assert link["islink"] is True
        assert link["destination"] == "a/f.txt"
        assert fs.cat("link") == b"data"
        assert fs.info("dead")["type"] == "other"
        with pytest.raises(FileNotFoundError):
            fs.open("dead")


def test_errors(hostile: str) -> None:
    with ArchiveyFileSystem(hostile) as fs:
        with pytest.raises(FileNotFoundError):
            fs.open("missing")
        with pytest.raises(FileNotFoundError):
            fs.info("a/../../x")
        with pytest.raises(IsADirectoryError):
            fs.open("a")
        with pytest.raises(NotImplementedError):
            fs.open("c.txt", "wb")
        for write in (
            lambda: fs.rm("c.txt"),
            lambda: fs.mkdir("n"),
            lambda: fs.pipe_file("n", b"x"),
            lambda: fs.touch("n"),
            lambda: fs.mv("c.txt", "d"),
        ):
            with pytest.raises(NotImplementedError):
                write()


def test_text_mode_reads_through_rb(hostile: str) -> None:
    with fsspec.open("archivey://c.txt::" + hostile, "r") as f:
        assert f.read() == "plain"


def test_bad_policy_is_a_usage_error(hostile: str) -> None:
    with pytest.raises(ArchiveyUsageError):
        ArchiveyFileSystem(hostile, policy="lenient")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]


def test_seekable_member_stream(memfs: Any) -> None:
    payload = bytes(range(256)) * 400
    memfs.pipe("/d/s.zip", _zip_bytes([("p.bin", payload)]))
    with ArchiveyFileSystem("memory://d/s.zip") as fs, fs.open("p.bin") as f:
        f.seek(-10, io.SEEK_END)
        assert f.read() == payload[-10:]
        f.seek(5)
        assert f.read(5) == payload[5:10]


def test_pickles_as_its_arguments(hostile: str) -> None:
    fs = ArchiveyFileSystem(hostile, policy="standard")
    clone = pickle.loads(pickle.dumps(fs))
    try:
        assert clone.reader is not fs.reader
        assert clone.policy is ExtractionPolicy.STANDARD
        assert clone.find("") == fs.find("")
    finally:
        fs.close()
        clone.close()


def test_pickles_an_open_file_fo(hostile: str) -> None:
    fs = ArchiveyFileSystem(fsspec.open(hostile))
    clone = pickle.loads(pickle.dumps(fs))
    try:
        assert clone.cat("c.txt") == b"plain"
    finally:
        fs.close()
        clone.close()


def test_get_mapper_reads_members_and_pickles_as_itself(hostile: str) -> None:
    """The mapper reads members, answers a missing key with ``KeyError``, and pickles
    to a mapper of the same class, which keeps raising a caller's stop as itself."""
    fs = ArchiveyFileSystem(hostile)
    try:
        mapper = fs.get_mapper()
        assert mapper["c.txt"] == b"plain"
        assert "c.txt" in mapper
        with pytest.raises(KeyError):
            mapper["missing.txt"]
        assert mapper.get("missing.txt") is None
        clone = pickle.loads(pickle.dumps(mapper))
        assert type(clone) is type(mapper)
        assert clone["c.txt"] == b"plain"
        clone.fs.close()
    finally:
        fs.close()


def test_a_file_object_fo_refuses_to_pickle() -> None:
    fs = ArchiveyFileSystem(io.BytesIO(_zip_bytes([("c.txt", b"x")])))
    try:
        with pytest.raises(TypeError, match="file object"):
            pickle.dumps(fs)
    finally:
        fs.close()


def test_close_closes_the_reader(hostile: str) -> None:
    fs = ArchiveyFileSystem(hostile)
    fs.close()
    with pytest.raises(ArchiveyUsageError):
        fs.reader.members()
    fs.close()  # a second close does nothing


@pytest.mark.usefixtures("no_old_garbage")
def test_dropped_urls_leave_no_reader_open(memfs: Any) -> None:
    """``cachable = False`` and the finalizer: fsspec's instance cache would otherwise
    keep every reader for the life of the process (design D3, DR-9a)."""
    data = _zip_bytes([("m", b"x")])
    file_systems: list[weakref.ref[Any]] = []
    readers: list[Any] = []
    for n in range(1000):
        memfs.pipe(f"/many/a{n}.zip", data)
        of = fsspec.open(f"archivey://m::memory://many/a{n}.zip")
        with of as f:
            assert f.read() == b"x"
        file_systems.append(weakref.ref(of.fs))
        readers.append(of.fs.reader)
        del of, f
    _collect()
    assert all(ref() is None for ref in file_systems)
    assert all(reader._closed for reader in readers)


def test_a_stream_keeps_its_file_system_alive(hostile: str) -> None:
    stream = fsspec.open("archivey://c.txt::" + hostile).open()
    _collect()
    try:
        assert stream.read() == b"plain"
    finally:
        stream.close()


def test_two_threads_read_two_members(memfs: Any) -> None:
    left, right = b"L" * 300_000, b"R" * 300_000
    memfs.pipe("/d/two.zip", _zip_bytes([("l", left), ("r", right)]))
    results: dict[str, bytes] = {}
    with ArchiveyFileSystem("memory://d/two.zip") as fs:
        barrier = threading.Barrier(2)

        def read(name: str) -> None:
            with fs.open(name) as f:
                barrier.wait()
                chunks = []
                while chunk := f.read(4096):
                    chunks.append(chunk)
                results[name] = b"".join(chunks)

        threads = [threading.Thread(target=read, args=(n,)) for n in ("l", "r")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert results == {"l": left, "r": right}


def test_nested_chain(memfs: Any) -> None:
    inner = _zip_bytes([("deep.txt", b"inside")])
    memfs.pipe("/d/outer.tar", _tar_bytes({"inner.zip": inner}))
    with fsspec.open(
        "archivey://deep.txt::archivey://inner.zip::memory://d/outer.tar"
    ) as f:
        assert f.read() == b"inside"


def test_pandas_reads_a_member(memfs: Any) -> None:
    pd = pytest.importorskip("pandas")
    memfs.pipe("/d/t.zip", _zip_bytes([("d/t.csv", b"x,y\n1,2\n3,4\n")]))
    frame = pd.read_csv("archivey://d/t.csv::memory://d/t.zip")
    assert frame.to_dict("list") == {"x": [1, 3], "y": [2, 4]}


def test_pyarrow_reads_parquet(memfs: Any) -> None:
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    table = pa.table({"n": list(range(1000))})
    buf = io.BytesIO()
    pq.write_table(table, buf)
    memfs.pipe("/d/p.zip", _zip_bytes([("t.parquet", buf.getvalue())]))
    with ArchiveyFileSystem("memory://d/p.zip") as fs:
        assert pq.read_table("t.parquet", filesystem=fs).equals(table)


_WORKER = """
import pickle, sys
fs = pickle.loads(sys.stdin.buffer.read())
try:
    sys.stdout.buffer.write(fs.cat("w.txt"))
finally:
    fs.close()
"""


def test_another_process_reads_through_a_pickled_file_system(tmp_path: Path) -> None:
    """dask sends the file system to worker processes by pickling it (design D3)."""
    archive = tmp_path / "w.zip"
    archive.write_bytes(_zip_bytes([("w.txt", b"worker")]))
    with ArchiveyFileSystem(str(archive)) as fs:
        payload = pickle.dumps(fs)
    done = subprocess.run(
        [sys.executable, "-c", _WORKER],
        input=payload,
        capture_output=True,
        check=True,
        timeout=120,
    )
    assert done.stdout == b"worker"


def test_dask_bag_reads_members(tmp_path: Path) -> None:
    db = pytest.importorskip("dask.bag")
    archive = tmp_path / "t.zip"
    archive.write_bytes(_zip_bytes([("a.txt", b"1\n2\n"), ("b.txt", b"3\n")]))
    bag = db.read_text(f"archivey://*.txt::{archive.as_posix()}")
    assert sorted(bag.compute(scheduler="threads")) == ["1\n", "2\n", "3\n"]


_DASK_IN_PROCESSES = """
import multiprocessing, sys
from concurrent.futures import ProcessPoolExecutor

import dask.bag as db
import dask.dataframe as dd

outer, flat = sys.argv[1:]
# spawn starts each worker from nothing, so a task reaches it only pickled, as on a
# dask cluster.
with ProcessPoolExecutor(2, mp_context=multiprocessing.get_context("spawn")) as pool:
    bag = db.read_text(f"archivey://*.txt::archivey://inner.zip::{outer}")
    lines = sorted(bag.compute(scheduler="processes", pool=pool))
    assert lines == ["1\\n", "2\\n", "3\\n"], lines
    frame = dd.read_csv(f"archivey://p/*.csv::{flat}")
    assert frame.npartitions == 2, frame.npartitions
    total = frame["n"].sum().compute(scheduler="processes", pool=pool)
    assert total == 6, total
print("ok")
"""


def test_pandas_reads_through_a_nested_chain(memfs: Any) -> None:
    pd = pytest.importorskip("pandas")
    inner = _zip_bytes([("t.csv", b"x\n5\n6\n")])
    memfs.pipe("/d/outer.tar", _tar_bytes({"inner.zip": inner}))
    frame = pd.read_csv("archivey://t.csv::archivey://inner.zip::memory://d/outer.tar")
    assert frame["x"].tolist() == [5, 6]


def test_dask_worker_processes_read_through_the_file_system(tmp_path: Path) -> None:
    """dask's process scheduler pickles each task's file system into a worker.

    It runs in its own interpreter: the pool's resource tracker would otherwise stay a
    child of the test process for the rest of the session. ``memory://`` is per
    process, so the archives are local files.
    """
    pytest.importorskip("dask.bag")
    pytest.importorskip("dask.dataframe")
    outer = tmp_path / "outer.tar"
    inner = _zip_bytes([("a.txt", b"1\n2\n"), ("b.txt", b"3\n")])
    outer.write_bytes(_tar_bytes({"inner.zip": inner}))
    flat = tmp_path / "t.zip"
    flat.write_bytes(_zip_bytes([("p/a.csv", b"n\n1\n2\n"), ("p/b.csv", b"n\n3\n")]))
    done = subprocess.run(
        [sys.executable, "-c", _DASK_IN_PROCESSES, outer.as_posix(), flat.as_posix()],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"


def test_close_beside_a_cold_listing_returns_at_once(
    memfs: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``fs.close()`` while another thread builds the tree for its first ``ls()``
    returns at once; that listing then raises the closed error and keeps no tree."""
    memfs.pipe("/d/cold.zip", _zip_bytes([("a", b"x"), ("b", b"y")]))
    fs = ArchiveyFileSystem("memory://d/cold.zip")
    entered, release = threading.Event(), threading.Event()
    real_build = fs._build_tree

    def slow_build() -> Any:
        entered.set()
        assert release.wait(10)
        return real_build()

    monkeypatch.setattr(fs, "_build_tree", slow_build)
    outcome: list[BaseException | None] = []

    def listing() -> None:
        try:
            fs.ls("")
            outcome.append(None)
        except BaseException as exc:  # noqa: BLE001 - checked below
            outcome.append(exc)

    lister = threading.Thread(target=listing)
    lister.start()
    assert entered.wait(10)
    closer = threading.Thread(target=fs.close)
    closer.start()
    closer.join(2)
    try:
        assert not closer.is_alive(), "fs.close() waited for the listing"
    finally:
        release.set()
        lister.join(10)
        closer.join(10)
    assert len(outcome) == 1 and isinstance(outcome[0], ArchiveyUsageError), outcome
    assert fs._tree is None
    with pytest.raises(ArchiveyUsageError):
        fs.ls("")


def test_close_after_the_tree_is_built_keeps_no_tree(
    memfs: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``fs.close()`` after another thread's first ``ls()`` has built the tree, but
    before that listing stores it: the listing raises the closed error, and the
    closed filesystem keeps no tree to answer later listings from."""
    memfs.pipe("/d/late.zip", _zip_bytes([("a", b"x"), ("b", b"y")]))
    fs = ArchiveyFileSystem("memory://d/late.zip")
    built, release = threading.Event(), threading.Event()
    real_build = fs._build_tree

    def build_then_wait() -> Any:
        tree = real_build()
        built.set()
        assert release.wait(10)
        return tree

    monkeypatch.setattr(fs, "_build_tree", build_then_wait)
    outcome: list[BaseException | None] = []

    def listing() -> None:
        try:
            fs.ls("")
            outcome.append(None)
        except BaseException as exc:  # noqa: BLE001 - checked below
            outcome.append(exc)

    lister = threading.Thread(target=listing)
    lister.start()
    closer = threading.Thread(target=fs.close)
    try:
        assert built.wait(10)
        closer.start()
        closer.join(2)
        assert not closer.is_alive(), "fs.close() waited for the listing"
    finally:
        release.set()
        lister.join(10)
        if closer.ident is not None:
            closer.join(10)
    assert len(outcome) == 1 and isinstance(outcome[0], ArchiveyUsageError), outcome
    assert fs._tree is None
    with pytest.raises(ArchiveyUsageError):
        fs.ls("")


def test_close_beside_a_pass_on_another_thread_returns_at_once(memfs: Any) -> None:
    """``fs.close()`` while a pass on ``fs.reader`` runs on another thread returns at
    once; the pass raises the closed error at its next step, and once it has ended
    the reader's teardown has run."""
    memfs.pipe("/d/pass.zip", _zip_bytes([("a", b"x"), ("b", b"y")]))
    fs = ArchiveyFileSystem("memory://d/pass.zip")
    in_loop, release = threading.Event(), threading.Event()
    outcome: list[BaseException | None] = []

    def run() -> None:
        try:
            for _member, _stream in fs.reader.stream_members():
                in_loop.set()
                assert release.wait(10)
            outcome.append(None)
        except BaseException as exc:  # noqa: BLE001 - checked below
            outcome.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    assert in_loop.wait(10)
    closer = threading.Thread(target=fs.close)
    closer.start()
    closer.join(2)
    try:
        assert not closer.is_alive(), "fs.close() waited for the pass"
    finally:
        release.set()
        worker.join(10)
        closer.join(10)
    assert len(outcome) == 1 and isinstance(outcome[0], ArchiveyUsageError), outcome
    # Teardown has run, from the close or from the pass's own end, whichever came
    # last. It fails when teardown never runs (``_maybe_teardown`` made a no-op).
    state = fs.reader._state  # type: ignore[attr-defined]
    assert state.lifecycle is LifecycleState.TEARDOWN_COMPLETE, state.lifecycle


def test_a_second_close_returns_with_the_reader_closed(
    memfs: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two threads close at once. The second ``fs.close()`` does not return before
    the reader is closed, even while the first is still inside the reader's close:
    after it returns, a call on ``fs.reader`` and a read on an open stream raise."""
    memfs.pipe("/d/two.zip", _zip_bytes([("a", b"x" * 10), ("b", b"y" * 10)]))
    fs = ArchiveyFileSystem("memory://d/two.zip")
    stream = fs.reader.open("a")
    state = fs.reader._state  # type: ignore[attr-defined]
    real_mark = state.mark_reader_closed
    entered, release = threading.Event(), threading.Event()
    first = threading.Lock()

    def mark_then_wait() -> bool:
        if first.acquire(blocking=False):
            entered.set()
            assert release.wait(10)
        return real_mark()

    monkeypatch.setattr(state, "mark_reader_closed", mark_then_wait)
    closer_a = threading.Thread(target=fs.close)
    closer_a.start()
    try:
        assert entered.wait(10)
        fs.close()  # closer B
        with pytest.raises(ArchiveyUsageError):
            fs.reader.members()
        with pytest.raises(ValueError, match="closed file"):
            stream.read(1)
    finally:
        release.set()
        closer_a.join(10)
    assert not closer_a.is_alive()


def test_a_listing_after_the_close_raises_at_once_beside_a_build(
    memfs: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first listing is still building the tree when ``fs.close()`` returns. A new
    ``ls()`` then raises the closed error at once: it does not wait for that build,
    and it starts no build of its own."""
    memfs.pipe("/d/wait.zip", _zip_bytes([("a", b"x"), ("b", b"y")]))
    fs = ArchiveyFileSystem("memory://d/wait.zip")
    entered, release = threading.Event(), threading.Event()
    real_build = fs._build_tree
    builds: list[int] = []

    def slow_build() -> Any:
        builds.append(1)
        if len(builds) == 1:
            entered.set()
            assert release.wait(10)
        return real_build()

    monkeypatch.setattr(fs, "_build_tree", slow_build)
    first: list[BaseException | None] = []

    def first_listing() -> None:
        try:
            fs.ls("")
            first.append(None)
        except BaseException as exc:  # noqa: BLE001 - checked below
            first.append(exc)

    lister = threading.Thread(target=first_listing)
    outcome: list[BaseException | None] = []

    def late_listing() -> None:
        try:
            fs.ls("")
            outcome.append(None)
        except BaseException as exc:  # noqa: BLE001 - checked below
            outcome.append(exc)

    late = threading.Thread(target=late_listing)
    lister.start()
    try:
        assert entered.wait(10)
        fs.close()
        late.start()
        late.join(2)
        assert not late.is_alive(), "a listing after the close waited for the build"
        assert len(outcome) == 1 and isinstance(outcome[0], ArchiveyUsageError), outcome
    finally:
        release.set()
        lister.join(10)
        if late.ident is not None:
            late.join(10)
    assert len(first) == 1 and isinstance(first[0], ArchiveyUsageError), first
    with pytest.raises(ArchiveyUsageError):
        fs.ls("")
    assert builds == [1]


def test_a_build_overtaken_by_close_reports_no_more_refusals(
    memfs: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close that lands while the tree is built from the listed members stops the
    build at the next member: no refusal reaches ``on_diagnostic`` after the close,
    and the listing raises the closed error, not a diagnostic."""
    memfs.pipe("/d/late-refusal.zip", _zip_bytes([("ok", b"x"), ("../up", b"y")]))
    seen: list[DiagnosticCode] = []
    fs = ArchiveyFileSystem(
        "memory://d/late-refusal.zip", on_diagnostic=lambda d: seen.append(d.code)
    )
    real_view = fs._view

    def close_on_first(member: Any, *args: Any) -> Any:
        if member.name == "ok":
            fs.close()  # what another thread's close does at this point
        return real_view(member, *args)

    monkeypatch.setattr(fs, "_view", close_on_first)
    with pytest.raises(ArchiveyUsageError):
        fs.ls("")
    assert DiagnosticCode.MEMBER_PATH_REFUSED not in seen, seen


def test_a_close_at_the_refusal_reports_nothing_and_raises_the_closed_error(
    memfs: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close that lands after the build checked the member, before it reports that
    member's refusal: nothing reaches ``on_diagnostic``, and a policy that raises
    on the refusal does not turn the listing's closed error into its own."""
    memfs.pipe("/d/at-refusal.zip", _zip_bytes([("ok", b"x"), ("../up", b"y")]))
    seen: list[DiagnosticCode] = []
    config = ArchiveyConfig(
        diagnostic_policy=DiagnosticPolicy(
            raise_on={DiagnosticCode.MEMBER_PATH_REFUSED}
        ),
    )
    fs = ArchiveyFileSystem(
        "memory://d/at-refusal.zip",
        config=config,
        on_diagnostic=lambda d: seen.append(d.code),
    )
    real_view = fs._view

    def close_inside_view(member: Any, *args: Any) -> Any:
        if member.name == "../up":
            fs.close()  # after the per-member check, before the refusal
        return real_view(member, *args)

    monkeypatch.setattr(fs, "_view", close_inside_view)
    with pytest.raises(ArchiveyUsageError):
        fs.ls("")
    assert DiagnosticCode.MEMBER_PATH_REFUSED not in seen, seen


def test_a_close_during_a_refusal_raises_the_closed_error(memfs: Any) -> None:
    """A close that lands while a refusal is being reported (here from the
    ``on_diagnostic`` callback itself): the listing raises the closed error, also
    when the policy raises on that refusal."""
    memfs.pipe("/d/in-refusal.zip", _zip_bytes([("ok", b"x"), ("../up", b"y")]))
    holder: list[ArchiveyFileSystem] = []

    def close_on_refusal(d: Any) -> None:
        if d.code is DiagnosticCode.MEMBER_PATH_REFUSED:
            holder[0].close()

    config = ArchiveyConfig(
        diagnostic_policy=DiagnosticPolicy(
            raise_on={DiagnosticCode.MEMBER_PATH_REFUSED}
        ),
    )
    holder.append(
        ArchiveyFileSystem(
            "memory://d/in-refusal.zip", config=config, on_diagnostic=close_on_refusal
        )
    )
    with pytest.raises(ArchiveyUsageError):
        holder[0].ls("")


def test_a_close_just_after_the_refusals_closed_check_raises_the_closed_error(
    memfs: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close that lands after the refusal's closed check passed, before the
    policy raises on that refusal (on another thread, in use): the listing still
    raises the closed error, not the policy's ``DiagnosticRaisedError``."""
    memfs.pipe("/d/after-check.zip", _zip_bytes([("ok", b"x"), ("../up", b"y")]))
    config = ArchiveyConfig(
        diagnostic_policy=DiagnosticPolicy(
            raise_on={DiagnosticCode.MEMBER_PATH_REFUSED}
        ),
    )
    fs = ArchiveyFileSystem("memory://d/after-check.zip", config=config)
    real_check = fs._raise_if_closed

    def check_then_close() -> None:
        real_check()
        fs.close()  # the check passed; the policy's raise comes next

    monkeypatch.setattr(fs, "_raise_if_closed", check_then_close)
    with pytest.raises(ArchiveyUsageError):
        fs.ls("")


def test_a_callbacks_own_error_is_not_replaced_by_the_closed_error(memfs: Any) -> None:
    """An ``on_diagnostic`` callback closes its file system, then lists another one
    that raises on the same refusal. That other file system's error comes out of the
    first listing unchanged: only this file system's own escalation of the refusal
    becomes the closed error."""
    memfs.pipe("/d/outer.zip", _zip_bytes([("ok", b"x"), ("../up", b"y")]))
    memfs.pipe("/d/inner.zip", _zip_bytes([("../in", b"z")]))
    inner = ArchiveyFileSystem(
        "memory://d/inner.zip",
        config=ArchiveyConfig(
            diagnostic_policy=DiagnosticPolicy(
                raise_on={DiagnosticCode.MEMBER_PATH_REFUSED}
            )
        ),
    )
    holder: list[ArchiveyFileSystem] = []

    def close_then_list_inner(d: Any) -> None:
        if d.code is DiagnosticCode.MEMBER_PATH_REFUSED:
            holder[0].close()
            inner.ls("")

    holder.append(
        ArchiveyFileSystem(
            "memory://d/outer.zip",
            on_diagnostic=close_then_list_inner,
        )
    )
    with pytest.raises(DiagnosticRaisedError) as caught:
        holder[0].ls("")
    assert caught.value.diagnostic.context.member_name == "../in"
    inner.close()


def test_a_callbacks_own_raise_of_its_diagnostic_is_not_replaced(memfs: Any) -> None:
    """An ``on_diagnostic`` callback closes its file system, then raises a
    ``DiagnosticRaisedError`` of its own that carries the diagnostic it received.
    That exact error comes out of the listing: a callback's error propagates
    unchanged, even when it looks like the policy's escalation."""
    memfs.pipe("/d/own.zip", _zip_bytes([("ok", b"x"), ("../up", b"y")]))
    holder: list[ArchiveyFileSystem] = []
    mine: list[DiagnosticRaisedError] = []

    def close_then_raise(d: Any) -> None:
        if d.code is DiagnosticCode.MEMBER_PATH_REFUSED:
            holder[0].close()
            mine.append(DiagnosticRaisedError("the callback's own", diagnostic=d))
            raise mine[0]

    holder.append(
        ArchiveyFileSystem(
            "memory://d/own.zip",
            on_diagnostic=close_then_raise,
        )
    )
    with pytest.raises(DiagnosticRaisedError) as caught:
        holder[0].ls("")
    assert caught.value is mine[0]


@pytest.mark.usefixtures("no_old_garbage")
def test_a_file_system_closed_during_a_read_and_held_by_its_callback_is_collected(
    memfs: Any,
) -> None:
    """A file system whose ``on_diagnostic`` callback refers to it, closed once
    while a member read runs on another thread, so that the read's end runs the
    teardown. Then it is dropped: collection frees it."""
    memfs.pipe("/d/reading.zip", _zip_bytes([("a", b"x" * 10)]))

    def make() -> tuple[weakref.ref[ArchiveyFileSystem], Any]:
        # Returns the reader's state, not the reader: the reader's config holds the
        # callback, which holds the file system.
        box: dict[str, ArchiveyFileSystem] = {}
        fs = ArchiveyFileSystem("memory://d/reading.zip", on_diagnostic=lambda _d: box)
        box["fs"] = fs  # the callback now keeps the file system alive
        stream = fs.reader.open("a")
        reading, release = threading.Event(), threading.Event()

        checkpoint = stream._checkpoint

        def held() -> None:  # the read waits here until released
            reading.set()
            assert release.wait(10)
            if checkpoint is not None:
                checkpoint()

        stream._checkpoint = held

        def read(target: Any) -> None:
            with contextlib.suppress(ArchiveyUsageError, ValueError):
                target.read(1)

        worker = threading.Thread(target=read, args=(stream,))
        worker.start()
        assert reading.wait(10)
        fs.close()  # the read still runs: its end runs the teardown
        release.set()
        worker.join(10)
        assert not worker.is_alive()
        return weakref.ref(fs), fs.reader._state  # type: ignore[attr-defined]

    fs_ref, state = _made_with_no_garbage_around(make)
    assert state.lifecycle is LifecycleState.TEARDOWN_COMPLETE
    _collect()
    assert fs_ref() is None


@pytest.mark.usefixtures("no_old_garbage")
def test_a_closed_file_system_held_by_its_callback_is_collected(memfs: Any) -> None:
    """A file system whose ``on_diagnostic`` callback refers to it, closed, then
    dropped: collection frees it. The close leaves nothing that keeps it alive."""
    memfs.pipe("/d/cycle.zip", _zip_bytes([("a", b"x")]))

    def make() -> weakref.ref[ArchiveyFileSystem]:
        box: dict[str, ArchiveyFileSystem] = {}
        fs = ArchiveyFileSystem("memory://d/cycle.zip", on_diagnostic=lambda _d: box)
        box["fs"] = fs  # the callback now keeps the file system alive
        fs.close()
        return weakref.ref(fs)

    fs_ref = _made_with_no_garbage_around(make)
    _collect()
    assert fs_ref() is None


@pytest.mark.usefixtures("no_old_garbage")
def test_an_interrupted_close_still_closes_the_reader_on_collection(
    memfs: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``fs.close()`` interrupted inside the reader's close (``KeyboardInterrupt``),
    then the file system is collected: its reader is closed, as for a file system
    collected without a close."""
    memfs.pipe("/d/interrupted.zip", _zip_bytes([("a", b"x")]))
    fs = ArchiveyFileSystem("memory://d/interrupted.zip")
    reader = fs.reader
    state = reader._state  # type: ignore[attr-defined]
    real_mark = state.mark_reader_closed
    calls: list[int] = []

    def interrupt_first() -> bool:
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real_mark()

    monkeypatch.setattr(state, "mark_reader_closed", interrupt_first)
    with pytest.raises(KeyboardInterrupt):
        fs.close()
    del fs
    _collect()
    with pytest.raises(ArchiveyUsageError):
        reader.members()


@pytest.mark.usefixtures("no_old_garbage")
def test_a_close_beside_a_peers_unfinished_close_keeps_the_finalizer(
    memfs: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second ``fs.close()`` while a peer's close still owns the stream shutdown,
    with a member stream open, returns before teardown. If that peer is then
    interrupted and the file system collected, collection closes the stream and
    tears the reader down."""
    memfs.pipe("/d/peer.zip", _zip_bytes([("a", b"x")]))
    fs = ArchiveyFileSystem("memory://d/peer.zip")
    reader = fs.reader
    stream = reader.open("a")  # its lease holds teardown back
    inside, release = threading.Event(), threading.Event()

    def hold_then_interrupt() -> None:
        inside.set()
        release.wait(5)
        raise KeyboardInterrupt

    monkeypatch.setattr(reader, "_close_public_streams", hold_then_interrupt)
    # The exception's type only: its traceback would keep the file system alive.
    outcome: list[type[BaseException]] = []

    def first_close(target: ArchiveyFileSystem) -> None:
        try:
            target.close()
        except BaseException as exc:  # noqa: BLE001 - the interrupt is the expected outcome
            outcome.append(type(exc))

    closer = threading.Thread(target=first_close, args=(fs,))
    closer.start()
    try:
        assert inside.wait(5)
        fs.close()  # the peer still owns the shutdown: the stream stays open
        assert fs._finalizer.alive  # type: ignore[attr-defined]
    finally:
        release.set()
        closer.join(5)
    assert not closer.is_alive()
    assert outcome == [KeyboardInterrupt]
    monkeypatch.undo()
    del fs
    _collect()
    assert reader._state.lifecycle is LifecycleState.TEARDOWN_COMPLETE  # type: ignore[attr-defined]
    with pytest.raises(ValueError, match="closed file"):
        stream.read(1)


@pytest.mark.usefixtures("no_old_garbage")
def test_a_close_retried_after_an_interrupt_past_teardown_frees_the_file_system(
    memfs: Any,
) -> None:
    """``fs.close()`` interrupted after the reader's teardown completed, before the
    finalizer was dropped, then called again: the file system, which its
    ``on_diagnostic`` callback refers to, is freed on collection."""
    memfs.pipe("/d/late.zip", _zip_bytes([("a", b"x")]))

    def make() -> weakref.ref[ArchiveyFileSystem]:
        box: dict[str, ArchiveyFileSystem] = {}
        fs = ArchiveyFileSystem("memory://d/late.zip", on_diagnostic=lambda _d: box)
        box["fs"] = fs  # the callback now keeps the file system alive

        def interrupt() -> None:  # lands after teardown completed, before the detach
            raise KeyboardInterrupt

        fs.reader._after_teardown.insert(0, interrupt)  # type: ignore[attr-defined]
        try:
            fs.close()
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("the close was not interrupted")
        state = fs.reader._state  # type: ignore[attr-defined]
        assert state.lifecycle is LifecycleState.TEARDOWN_COMPLETE
        fs.close()  # the retry
        return weakref.ref(fs)

    fs_ref = _made_with_no_garbage_around(make)
    _collect()
    assert fs_ref() is None


def test_close_under_open_streams_makes_their_reads_raise(memfs: Any) -> None:
    """``fs.close()`` with member streams still open closes them: their next read
    raises the closed-file ``ValueError``."""
    memfs.pipe("/d/held.zip", _zip_bytes([("a", b"x" * 10), ("b", b"y" * 10)]))
    fs = ArchiveyFileSystem("memory://d/held.zip")
    first, second = fs.open("a"), fs.open("b")
    fs.close()
    for f in (first, second):
        with pytest.raises(ValueError, match="closed file"):
            f.read(1)


@pytest.mark.parametrize(
    ("policy", "trims"), [("standard", True), ("strict", True), ("strict", False)]
)
def test_the_tree_drops_a_trailing_dot_as_windows_extraction_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str, trims: bool
) -> None:
    """On Windows the tree holds ``notes``, as extraction writes it there, and a
    symlink to ``notes.``, and a hard link to that symlink, reach it. Win32 trimming is
    switched on here, so this runs on every OS. STRICT strips the name and the
    target on every OS, so there it holds with trimming off too."""
    import archivey.internal.filters as filters_module

    monkeypatch.setattr(filters_module, "_TRIMS_NAMES", trims)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo("notes.")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"a"))
        link = tarfile.TarInfo("l")
        link.type = tarfile.SYMTYPE
        link.linkname = "notes."
        tf.addfile(link)
        # A hard link to the symlink is a second name for it (GNU tar).
        hard = tarfile.TarInfo("h")
        hard.type = tarfile.LNKTYPE
        hard.linkname = "l"
        tf.addfile(hard)
    path = tmp_path / "a.tar"
    path.write_bytes(buf.getvalue())
    with ArchiveyFileSystem(str(path), policy=policy) as fs:
        assert sorted(fs.ls("", detail=False)) == ["h", "l", "notes"]
        assert fs.cat_file("notes") == b"a"
        assert fs.cat_file("l") == b"a"
        assert fs.cat_file("h") == b"a"
