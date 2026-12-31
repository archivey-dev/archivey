"""The steps extraction leaves out for a member whose folder and name need no answer.

A folder that an earlier member was let into is not resolved again
(``RunPaths.known_folder_of``), and a plain name skips the name steps
(``is_plain_file_name``). None of that may show: these tests change the destination
under a run, and compare runs with and without the skips over random archives.
"""

from __future__ import annotations

import contextlib
import io
import os
import random
import re
import shutil
import stat
import tarfile
import zipfile
from collections.abc import Callable
from dataclasses import fields
from pathlib import Path

import pytest

from archivey import ArchiveyError, ExtractionPolicy, open_archive
from archivey.internal import extraction as extraction_module
from archivey.internal.run_paths import RunPaths
from archivey.internal.spellings import KnownFolder, Spellings
from archivey.types import ExtractionProgress, ExtractionStatus, OverwritePolicy

_POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="known folders are POSIX only")


def _tar(names: list[str]) -> io.BytesIO:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tf:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = len(name)
            tf.addfile(info, io.BytesIO(name.encode()))
    out.seek(0)
    return out


def _extract_and_disturb(
    names: list[str], dest: Path, disturb: Callable[[], None]
) -> dict[str, ExtractionStatus]:
    """Extract files ``names``, calling ``disturb`` once the second is written."""

    def on_progress(progress: ExtractionProgress) -> None:
        if progress.members_done == 2:
            disturb()

    with open_archive(_tar(names)) as reader:
        report = reader.extract_all(
            dest, on_problem="continue", on_progress=on_progress
        )
    return {r.member.name: r.status for r in report.results}


@_POSIX_ONLY
@pytest.mark.parametrize("swapped", ["a", "a/b"])
def test_a_folder_swapped_for_a_symlink_is_not_written_through(
    tmp_path: Path, swapped: str
) -> None:
    """The folder of the next members, or one above it, becomes a symlink out of the
    destination while the run goes on: they are refused, as before the folder was
    known."""
    outside = tmp_path / "outside"
    (outside / "b").mkdir(parents=True)
    dest = tmp_path / "out"

    def swap() -> None:
        shutil.move(dest / swapped, tmp_path / "moved")
        (dest / swapped).symlink_to(outside)

    statuses = _extract_and_disturb(
        ["a/b/f1", "a/b/f2", "a/b/f3", "a/b/f4"], dest, swap
    )
    assert statuses["a/b/f3"] is ExtractionStatus.BLOCKED
    assert statuses["a/b/f4"] is ExtractionStatus.BLOCKED
    assert not [p for p in outside.rglob("*") if p.is_file()]


@_POSIX_ONLY
@pytest.mark.parametrize("swapped", ["a", "a/b", "a/b/c"])
def test_a_folder_moved_out_and_linked_back_is_not_written_through(
    tmp_path: Path, swapped: str
) -> None:
    """As above, but the symlink leads to the folder itself in its new place, so the
    folder found through it has the identity of the known one."""
    dest = tmp_path / "out"
    moved = tmp_path / "moved"

    def swap() -> None:
        shutil.move(dest / swapped, moved)
        (dest / swapped).symlink_to(moved)

    statuses = _extract_and_disturb([f"a/b/c/f{i}" for i in range(1, 5)], dest, swap)
    assert statuses["a/b/c/f3"] is ExtractionStatus.BLOCKED
    assert statuses["a/b/c/f4"] is ExtractionStatus.BLOCKED
    assert sorted(p.name for p in moved.rglob("f*")) == ["f1", "f2"]


@_POSIX_ONLY
def test_a_folder_removed_during_the_run_is_made_again(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    statuses = _extract_and_disturb(
        ["a/f1", "a/f2", "a/f3", "a/f4"], dest, lambda: shutil.rmtree(dest / "a")
    )
    assert set(statuses.values()) == {ExtractionStatus.EXTRACTED}
    assert sorted(p.name for p in (dest / "a").iterdir()) == ["f3", "f4"]


@_POSIX_ONLY
def test_a_known_folder_is_not_resolved_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What the skip is for: only the first file of a folder has its path resolved.
    checked: list[str] = []
    check = extraction_module.check_universal

    def counting(member, *args, **kwargs):  # type: ignore[no-untyped-def]
        checked.append(member.name)
        check(member, *args, **kwargs)

    monkeypatch.setattr(extraction_module, "check_universal", counting)
    with open_archive(_tar(["a/f1", "a/f2", "g1", "a/f3", "g2"])) as reader:
        reader.extract_all(tmp_path / "out")
    assert checked == ["a/f1", "g1"]


@_POSIX_ONLY
def test_a_deep_chain_of_known_folders_stays_small(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is held for each folder is a fixed number of strings as long as its path,
    not a path for every folder above it."""
    kept: dict[str, KnownFolder] = {}
    note = RunPaths.note_folder

    def noting(self: RunPaths, parent: Path) -> None:
        note(self, parent)
        kept.update(self.spellings.known)

    monkeypatch.setattr(RunPaths, "note_folder", noting)
    depth = 200
    with open_archive(_tar(["d/" * n + "f" for n in range(depth)])) as reader:
        reader.extract_all(tmp_path / "out")
    assert len(kept) == depth

    def characters(value: object) -> int:
        if isinstance(value, tuple):
            return sum(characters(item) for item in value)
        return len(value) if isinstance(value, str) else 0

    for spelled, folder in kept.items():
        held = sum(characters(getattr(folder, f.name)) for f in fields(folder))
        assert held <= len(os.fspath(tmp_path.resolve())) + len(spelled)


@pytest.mark.parametrize("policy", [ExtractionPolicy.STRICT, ExtractionPolicy.STANDARD])
@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_a_plain_file_still_loses_its_setuid_bit(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tf:
        for name in ("d/one", "d/two"):
            info = tarfile.TarInfo(name)
            info.mode = 0o6775
            tf.addfile(info)
    out.seek(0)
    with open_archive(out) as reader:
        reader.extract_all(tmp_path / "out", policy=policy)
    expected = 0o755 if policy is ExtractionPolicy.STRICT else 0o775
    for name in ("one", "two"):
        mode = (tmp_path / "out" / "d" / name).stat().st_mode
        assert stat.S_IMODE(mode) == expected


def test_a_write_the_system_cuts_short_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = os.write
    monkeypatch.setattr(
        extraction_module.os, "write", lambda fd, data: write(fd, bytes(data[:3]))
    )
    with open_archive(_tar(["a/some_file.txt"])) as reader:
        reader.extract_all(tmp_path / "out")
    monkeypatch.undo()
    written = (tmp_path / "out" / "a" / "some_file.txt").read_bytes()
    assert written == b"a/some_file.txt"


@pytest.mark.parametrize("overwrite", ["replace", "error"])
def test_a_link_to_its_own_folder_that_a_member_replaces_leads_nowhere_after(
    tmp_path: Path, overwrite: str
) -> None:
    """``a`` is the caller's symlink to ``.``, so the member ``a/a`` is written over the
    link it was reached through. What ``a/x`` resolved to before is no longer so."""
    dest = tmp_path / "out"
    dest.mkdir()
    try:
        (dest / "a").symlink_to(".", target_is_directory=True)
    except OSError:
        pytest.skip("no right to make a symlink")
    with open_archive(_tar(["a/a", "x", "a/x"])) as reader:
        report = reader.extract_all(
            dest,
            policy="standard",
            overwrite=OverwritePolicy(overwrite),
            on_problem="continue",
        )
    statuses = {r.member.name: r.status for r in report.results}
    assert statuses["x"] is ExtractionStatus.EXTRACTED
    assert (dest / "x").read_bytes() == b"x"
    if overwrite == "replace":
        # ``a`` is the file ``a/a`` now, so it is no folder for ``a/x``.
        assert statuses["a/x"] is ExtractionStatus.FAILED
        assert (dest / "a").read_bytes() == b"a/a"


def test_a_name_that_folds_to_an_earlier_one_is_left_to_settle() -> None:
    # A case-insensitive disk keeps both as one entry, so only the disk can answer.
    spellings = Spellings("out/", "out")
    folder = KnownFolder("out", (1, 1), spellings.names_in("out/"), 3)
    assert spellings.settled_in(folder, "File")
    assert spellings.settled_in(folder, "File")
    assert not spellings.settled_in(folder, "file")
    assert not spellings.settled_in(folder, "\u212a")


# --- with and without the skips ----------------------------------------------------

_ODD = ["..", ".", "", "D.", "e ", "nul", "con.txt", "x:y", "a%b", "a\\b", "É", "é"]
_ODD += ["K", "\u212a", "q\u200b", "n" * 256, "\x01z", "~a", "a\u202eb", "/abs"]
_FOLDERS = ["", "", "a/", "a/", "b/", "A/", "m/n/", "a/b/"]


def _random_name(rng: random.Random, few_names: bool = False) -> str:
    if few_names:
        return "/".join(rng.choice("aabxf") for _ in range(rng.choice([1, 2, 2, 3])))
    if rng.random() < 0.15:
        return "/".join(
            rng.choice([*_ODD, "a", "b", "f1"]) for _ in range(rng.randint(1, 3))
        )
    leaf = rng.choice(["f%d", "f%d", "F%d", "f%d.txt"]) % rng.randint(0, 25)
    return rng.choice(_FOLDERS) + leaf


def _random_archive(rng: random.Random, few_names: bool = False) -> bytes:
    names: list[str] = []
    out = io.BytesIO()
    if rng.random() < 0.4:
        with zipfile.ZipFile(out, "w") as zf:
            for i in range(rng.randint(3, 12 if few_names else 40)):
                info = zipfile.ZipInfo("x", (2001, 1, 1 + i % 28, 0, 0, 0))
                info.filename = _random_name(rng, few_names)
                info.create_system = 3
                mode = rng.choice([0, 0o644, 0o4755, 0o600])
                if info.filename.endswith("/"):
                    mode |= 0o700  # ``_tree`` has to look inside.
                info.external_attr = mode << 16
                zf.writestr(info, b"%d" % i * rng.choice([0, 1, 50]))
        return out.getvalue()
    with tarfile.open(fileobj=out, mode="w") as tf:
        for i in range(rng.randint(3, 12 if few_names else 40)):
            name = _random_name(rng, few_names)
            if names and rng.random() < 0.1:
                name = rng.choice(names)
            info = tarfile.TarInfo(name)
            info.mtime = 10**9 + i
            info.mode = rng.choice([0o644, 0o4755, 0o600])
            info.type = rng.choices(
                [tarfile.REGTYPE, tarfile.DIRTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE],
                [80, 8, 6, 6],
            )[0]
            if info.isdir() or name.endswith("/"):
                info.mode |= 0o700  # As above.
            data = b""
            if info.islnk() or info.issym():
                info.linkname = rng.choice([*names, "a", "b", "../x", "."])
            elif info.isreg():
                data = b"%d" % i * rng.choice([0, 1, 50])
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
            names.append(name)
    return out.getvalue()


def _prepare(dest: Path, rng: random.Random, few_names: bool = False) -> None:
    """``dest`` as a caller may have it: missing, or with entries of its own; with
    ``few_names``, links that lead to each other and to the folder they are in."""
    shutil.rmtree(dest, ignore_errors=True)
    if few_names:
        dest.mkdir()
        for name in ["a", "b", "x", "a/b", "b/a"]:
            with contextlib.suppress(OSError):
                if rng.random() < 0.5:
                    target = rng.choice([".", ".", "a", "b", "..", "a/b", "../out/b"])
                    (dest / name).symlink_to(target, target_is_directory=True)
                elif rng.random() < 0.4:
                    (dest / name).mkdir()
        return
    if rng.random() < 0.5:
        return
    dest.mkdir()
    for _ in range(rng.randint(0, 4)):
        path = dest / rng.choice(["a", "A", "b", "m", "f1", "f2"])
        if os.path.lexists(path):
            continue
        kind = rng.random()
        if kind < 0.4:
            path.write_bytes(b"old")
        elif kind < 0.7:
            path.mkdir()
        else:
            with contextlib.suppress(OSError):  # Windows without the right to
                path.symlink_to(rng.choice(["a", "b", "m", "..", "."]))


def _steady(text: str) -> str:
    """``text`` with the random part of a temporary name left out. One can stay behind:
    on Windows a member written over the link it was reached through removes the link,
    and then no longer finds its own temporary file."""
    return re.sub(r"archivey-tmp-[0-9a-f]+", "TMP", text)


def _tree(dest: Path) -> dict[str, tuple[object, ...]]:
    found: dict[str, tuple[object, ...]] = {}
    for root, dirs, files in os.walk(dest):
        for name in dirs + files:
            path = os.path.join(root, name)
            st = os.lstat(path)
            facts: tuple[object, ...] = (st.st_mode, st.st_nlink)
            if stat.S_ISLNK(st.st_mode):
                facts += (os.readlink(path),)
            elif stat.S_ISREG(st.st_mode):
                with open(path, "rb") as f:
                    facts += (f.read(), st.st_mtime if st.st_mtime < 1.5e9 else None)
            found[_steady(os.path.relpath(path, dest))] = facts
    return found


def _error(exc: BaseException | None) -> str:
    return _steady(f"{type(exc).__name__}: {exc}")


def _outcome(data: bytes, dest: Path, seed: int, few_names: bool) -> object:
    rng = random.Random(seed)
    _prepare(dest, rng, few_names)
    reports: list[tuple[object, ...]] = []

    def on_progress(p: ExtractionProgress) -> None:
        reports.append(
            (p.member.name, p.bytes_written, p.members_extracted, p.members_blocked)
        )

    try:
        with open_archive(io.BytesIO(data), streaming=rng.random() < 0.3) as reader:
            results = reader.extract_all(
                dest,
                policy=rng.choice(list(ExtractionPolicy)),
                overwrite=rng.choice(list(OverwritePolicy)),
                on_problem=rng.choice(["stop", "continue", "continue", "keep_partial"]),
                on_progress=on_progress,
            ).results
    except (ArchiveyError, OSError) as exc:
        return _error(exc), _tree(dest), reports
    listed = [
        (r.member.name, r.path, r.status, r.requested_path, r.collided_with)
        + (r.presented_name, r.rewrites, _error(r.error))
        for r in results
    ]
    return listed, _tree(dest), reports


@pytest.mark.parametrize("few_names", [False, True])
@pytest.mark.parametrize("block", range(8))
def test_the_skips_change_no_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, block: int, few_names: bool
) -> None:
    """Random archives, destinations and options: the same files, results, errors and
    progress reports as with every skip off."""
    dest = tmp_path / "out"
    hits = 0
    is_there = KnownFolder.is_there

    def counting(folder: KnownFolder) -> bool:
        nonlocal hits
        hits += 1
        return is_there(folder)

    monkeypatch.setattr(KnownFolder, "is_there", counting)
    for seed in range(block * 1000, block * 1000 + 25):
        data = _random_archive(random.Random(seed), few_names)
        skipping = _outcome(data, dest, seed, few_names)
        with monkeypatch.context() as mp:
            mp.setattr(extraction_module, "is_plain_file_name", lambda name: False)
            mp.setattr(RunPaths, "note_folder", lambda self, parent: None)
            assert skipping == _outcome(data, dest, seed, few_names), f"seed {seed}"
    # The comparison says nothing when no archive reaches the skips. With few names it
    # is about the links, and few folders are free of them.
    assert hits > 25 or few_names or os.name == "nt"
