"""Extraction under ``STRICT`` and ``STANDARD`` gives the same tree on every OS.

The rule of ``dev-docs/topics/extraction.md`` that a name gives the same result on every
system: an archive extracted on Linux into an NTFS volume ends up as it would on
Windows on that volume. Each test here pins one place where the two used to differ.
The tests run on POSIX and exercise the shared rule; the Windows-only parts either run
only on Windows or simulate the Windows error with monkeypatch.
"""

from __future__ import annotations

import builtins
import errno
import io
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import cast

import pytest

from archivey import ArchiveyConfig, ExtractionPolicy
from archivey.config import DecoderLimits
from archivey.exceptions import (
    ExtractionError,
    FilterRejectionError,
    LinkTargetNotFoundError,
    ResourceLimitError,
)
from archivey.internal import (
    dry_run as dry_run_module,
    extraction,
    filters as filters_module,
    long_paths,
    placements as placements_module,
)
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.filters import apply_name_policy
from archivey.internal.link_watch import LinkWatch
from archivey.types import (
    ArchiveMember,
    ExtractionStatus,
    MemberType,
    OverwritePolicy,
)
from tests.conftest import case_sensitive
from tests.extract_util import (
    lock_directories_at_once,
    open_and_extract,
    windows_unlink,
)

_PORTABLE = pytest.mark.parametrize(
    "policy", [ExtractionPolicy.STRICT, ExtractionPolicy.STANDARD]
)
# STRICT refuses a name holding a backslash or a control character, so only STANDARD
# writes the portable spelling these tests check.
_REWRITES = pytest.mark.parametrize("policy", [ExtractionPolicy.STANDARD])
_POSIX_SYMLINKS = pytest.mark.skipif(os.name == "nt", reason="needs POSIX symlinks")


def _tar(specs: list[tuple[str, str, bytes | str | None]]) -> bytes:
    """A tar from ``(kind, name, payload)``: kind ``file`` or ``ro`` (a read-only file;
    bytes), ``dir`` or ``rodir`` (a read-only directory), ``sym`` or ``hard`` (link
    target)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for kind, name, payload in specs:
            info = tarfile.TarInfo(name)
            if kind in ("file", "ro"):
                assert isinstance(payload, bytes)
                info.size = len(payload)
                info.mode = 0o644 if kind == "file" else 0o444
                tf.addfile(info, io.BytesIO(payload))
                continue
            if kind in ("dir", "rodir"):
                info.type = tarfile.DIRTYPE
                info.mode = 0o755 if kind == "dir" else 0o555
            else:
                assert isinstance(payload, str)
                info.type = tarfile.SYMTYPE if kind == "sym" else tarfile.LNKTYPE
                info.linkname = payload
            tf.addfile(info)
    return buf.getvalue()


def _member(
    name: str, *, type: MemberType = MemberType.FILE, link_target: str | None = None
) -> ArchiveMember:
    return ArchiveMember(
        type=type, name=name, raw_name=name.encode(), link_target=link_target
    )


def _tree(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


# --- A backslash in a TAR name is a separator --------------------------------------


@_REWRITES
def test_tar_backslash_is_written_as_a_separator(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """Windows writes ``a\\b`` as directory ``a`` and file ``b``; so does every OS."""
    report = open_and_extract(
        io.BytesIO(_tar([("file", "a\\b", b"x")])), tmp_path / "out", policy=policy
    )
    result = report.results[0]
    assert result.status is ExtractionStatus.EXTRACTED
    assert _tree(tmp_path / "out") == ["a", "a/b"]
    assert (tmp_path / "out" / "a" / "b").read_bytes() == b"x"
    # The rewrite is recorded like any other portable rewrite.
    assert result.presented_name == "a\\b"
    assert result.member.name == "a\\b"


@pytest.mark.skipif(os.name == "nt", reason="Windows writes '\\' as a separator")
def test_tar_backslash_is_literal_under_trusted(tmp_path: Path) -> None:
    open_and_extract(
        io.BytesIO(_tar([("file", "a\\b", b"x")])),
        tmp_path / "out",
        policy=ExtractionPolicy.TRUSTED,
    )
    assert _tree(tmp_path / "out") == ["a\\b"]


@_REWRITES
def test_tar_backslash_meets_a_file_of_the_same_name_as_a_slash_does(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """``a`` then ``a\\b``: the outcome is the one ``a`` then ``a/b`` gets."""

    def outcome(name: str, dest: Path) -> list[tuple[ExtractionStatus, str | None]]:
        report = open_and_extract(
            io.BytesIO(_tar([("file", "a", b"1"), ("file", name, b"2")])),
            dest,
            policy=policy,
            on_problem="continue",
        )
        return [
            (r.status, type(r.error).__name__ if r.error else None)
            for r in report.results
        ]

    slash = outcome("a/b", tmp_path / "slash")
    backslash = outcome("a\\b", tmp_path / "backslash")
    assert backslash == slash
    assert slash[1][0] is ExtractionStatus.FAILED


@_PORTABLE
def test_link_target_backslash_becomes_a_separator(policy: ExtractionPolicy) -> None:
    for type in (MemberType.HARDLINK, MemberType.SYMLINK):
        member = _member("h", type=type, link_target="d\\f")
        assert apply_name_policy(member, policy).link_target == "d/f"


@_REWRITES
def test_hardlink_target_backslash_becomes_a_separator(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """The member names hold a ``\\`` too, which STRICT refuses."""
    archive = _tar([("file", "d\\f", b"data"), ("hard", "h\\g", "d\\f")])
    report = open_and_extract(io.BytesIO(archive), tmp_path / "out", policy=policy)
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 2
    assert (tmp_path / "out" / "h" / "g").read_bytes() == b"data"


@_PORTABLE
def test_hardlink_resolves_by_its_stored_target(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """The target rewrite does not change which member a hard link names.

    The reader matches a hard link to a member by the stored spelling, before any
    policy runs, so ``d\\f`` does not name the member stored ``d/f`` on any OS. The
    rewrite only puts the target on the path the universal check sees.
    """
    archive = _tar([("file", "d/f", b"data"), ("hard", "h", "d\\f")])
    report = open_and_extract(
        io.BytesIO(archive), tmp_path / "out", policy=policy, on_problem="continue"
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.FAILED,
    ]
    assert isinstance(report.results[1].error, LinkTargetNotFoundError)


@_POSIX_SYMLINKS
@_REWRITES
def test_symlink_to_a_member_named_with_a_backslash_resolves(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """The file ``a\\b`` is written at ``a/b``, so the link to it must follow."""
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("file", "a\\b", b"x"), ("sym", "l", "a\\b")])),
        dest,
        policy=policy,
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 2
    assert (dest / "l").read_bytes() == b"x"
    # The member still records the target as stored.
    assert report.results[1].member.link_target == "a\\b"


@_PORTABLE
def test_symlink_target_backslash_cannot_climb_out(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """``..\\x`` is ``../x`` once rewritten, which leaves the destination."""
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("sym", "l", "..\\x")])),
        dest,
        policy=policy,
        on_problem="continue",
    )
    result = report.results[0]
    assert result.status is ExtractionStatus.BLOCKED
    assert isinstance(result.error, FilterRejectionError)
    assert result.error.link_target == "..\\x"
    assert not (dest / "l").is_symlink()


@_POSIX_SYMLINKS
@pytest.mark.parametrize("name", ["foo\\x", "foo. /x"])
def test_rewritten_name_is_checked_where_it_is_written(
    tmp_path: Path, name: str
) -> None:
    """The universal check runs again on the rewritten name.

    ``foo\\x`` and ``foo. /x`` name no directory ``foo`` until the policy rewrites them
    to ``foo/x``. A ``foo`` symlink already in the destination that leaves it must
    refuse the member, as it refuses ``foo/x``.
    """
    dest = tmp_path / "out"
    outside = tmp_path / "outside"
    dest.mkdir()
    outside.mkdir()
    (dest / "foo").symlink_to(outside)
    report = open_and_extract(
        io.BytesIO(_tar([("file", name, b"x")])),
        dest,
        policy=ExtractionPolicy.STRICT,
        on_problem="continue",
    )
    result = report.results[0]
    assert result.status is ExtractionStatus.BLOCKED
    assert isinstance(result.error, FilterRejectionError)
    assert result.error.member_name == name
    assert list(outside.iterdir()) == []


# --- Characters Windows refuses are escaped ----------------------------------------


@pytest.mark.parametrize(
    "name,written",
    [
        ("a?b", "a%3Fb"),
        ('q"u<o>t|e*', "q%22u%3Co%3Et%7Ce%2A"),
        ("tab\there", "tab%09here"),
        ("line\nbreak\x1f", "line%0Abreak%1F"),
        ("bell\x01", "bell%01"),
        # A '%' in a name the escape rewrites is escaped too, so it reads back.
        ("50%?", "50%25%3F"),
        # Each segment, directories included.
        ("d?r/f*le", "d%3Fr/f%2Ale"),
    ],
)
@_PORTABLE
def test_windows_invalid_characters_are_escaped(
    name: str, written: str, policy: ExtractionPolicy
) -> None:
    if policy is ExtractionPolicy.STRICT and any(c < " " for c in name):
        with pytest.raises(FilterRejectionError, match="control character"):
            apply_name_policy(_member(name), policy)
        return
    out = apply_name_policy(_member(name), policy)
    assert out.name == written


@_PORTABLE
def test_windows_invalid_characters_are_escaped_on_disk(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("file", "what?.txt", b"x"), ("file", "a|b", b"y")])),
        dest,
        policy=policy,
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 2
    assert _tree(dest) == ["a%7Cb", "what%3F.txt"]
    assert [r.presented_name for r in report.results] == ["what?.txt", "a|b"]


def test_plain_names_and_percent_are_not_escaped() -> None:
    for name in ["50%.txt", "café", "a b", "#&;'"]:
        member = _member(name)
        assert apply_name_policy(member, ExtractionPolicy.STRICT) is member
    # DEL is legal on every file system, so STANDARD has no escape for it; STRICT
    # refuses it (test_strict_blocks_a_name_with_del_or_a_c1_control).
    member = _member("x\x7fy")
    assert apply_name_policy(member, ExtractionPolicy.STANDARD) is member


@pytest.mark.skipif(os.name == "nt", reason="Windows refuses these names")
def test_windows_invalid_characters_are_written_under_trusted(tmp_path: Path) -> None:
    open_and_extract(
        io.BytesIO(_tar([("file", "what?.txt", b"x")])),
        tmp_path / "out",
        policy=ExtractionPolicy.TRUSTED,
    )
    assert _tree(tmp_path / "out") == ["what?.txt"]


@_PORTABLE
def test_hardlink_to_an_escaped_name_links_to_what_was_written(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("file", "a?b", b"x"), ("hard", "l", "a?b")])),
        dest,
        policy=policy,
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 2
    assert _tree(dest) == ["a%3Fb", "l"]
    assert (dest / "l").read_bytes() == b"x"


# --- Windows device names beyond CON/NUL/COMn/LPTn ----------------------------------


_MORE_DEVICES = ["COM¹", "com².txt", "LPT³", "lpt¹.log", "CONIN$", "conout$.txt"]


@pytest.mark.parametrize("name", _MORE_DEVICES)
@_PORTABLE
def test_more_windows_device_names_are_rejected(
    tmp_path: Path, name: str, policy: ExtractionPolicy
) -> None:
    """Win32 reads ¹²³ as port digits and opens the console for ``CONIN$``/``CONOUT$``,
    so these are refused on every OS, as ``COM1`` is."""
    report = open_and_extract(
        io.BytesIO(_tar([("file", f"d/{name}", b"x")])),
        tmp_path / "out",
        policy=policy,
        on_problem="continue",
    )
    result = report.results[0]
    assert result.status is ExtractionStatus.BLOCKED
    assert isinstance(result.error, FilterRejectionError)
    assert "Windows-reserved device name" in result.error.message


def test_similar_names_are_not_devices() -> None:
    for name in ["COM⁴", "COM0", "COM10", "CONIN", "CONOUT$x", "LPT¹x"]:
        member = _member(name)
        assert apply_name_policy(member, ExtractionPolicy.STRICT) is member


@pytest.mark.skipif(os.name == "nt", reason="these are devices on Windows")
def test_more_windows_device_names_are_written_under_trusted(tmp_path: Path) -> None:
    open_and_extract(
        io.BytesIO(_tar([("file", n, b"x") for n in _MORE_DEVICES])),
        tmp_path / "out",
        policy=ExtractionPolicy.TRUSTED,
    )
    assert _tree(tmp_path / "out") == sorted(_MORE_DEVICES)


# --- Windows name errors are typed --------------------------------------------------


def _win_error(winerror: int, err: int = errno.EINVAL) -> OSError:
    """An ``OSError`` as Windows raises it: ``winerror`` set beside a mapped errno."""
    exc = OSError(err, "simulated")
    setattr(exc, "winerror", winerror)  # noqa: B010 - POSIX OSError has no such slot
    return exc


@pytest.mark.parametrize(
    "winerror,err,message",
    [
        (123, errno.EINVAL, "cannot be represented"),
        (206, errno.ENOENT, "too long"),
        (1314, errno.EINVAL, "privilege"),
    ],
)
def test_windows_name_errors_are_typed(winerror: int, err: int, message: str) -> None:
    exc = _win_error(winerror, err)
    typed = extraction._typed_os_error(exc, "m")
    assert isinstance(typed, ExtractionError)
    assert message in typed.message
    assert typed.member_name == "m"
    assert typed.__cause__ is exc


def test_other_windows_errors_stay_raw() -> None:
    for exc in [
        _win_error(5, errno.EACCES),
        _win_error(87),
        OSError(errno.EINVAL, "x"),
    ]:
        assert extraction._typed_os_error(exc, "m") is exc


@pytest.mark.parametrize("on_problem", ["continue", "stop"])
def test_symlink_privilege_refusal_is_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_problem: str
) -> None:
    """Windows without Developer Mode or elevation refuses every symlink with 1314."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise _win_error(1314)

    monkeypatch.setattr(os, "symlink", refuse)
    archive = io.BytesIO(_tar([("file", "f", b"x"), ("sym", "l", "f")]))
    if on_problem == "stop":
        with pytest.raises(ExtractionError, match="privilege") as info:
            open_and_extract(archive, tmp_path / "out", on_problem=on_problem)
        assert info.value.member_name == "l"
        return
    report = open_and_extract(archive, tmp_path / "out", on_problem=on_problem)
    result = report.results[1]
    assert result.status is ExtractionStatus.FAILED
    assert isinstance(result.error, ExtractionError)
    assert "Developer Mode" in result.error.message


# --- Symlink targets use Windows separators on Windows ------------------------------


@_POSIX_SYMLINKS
def test_symlink_target_gets_windows_separators_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulated on POSIX: the link is created with ``\\``, which Windows resolves.

    On POSIX the resulting link dangles (``sub\\file`` is one name there), which is
    enough to see what target was written.
    """
    monkeypatch.setattr(extraction, "_WINDOWS", True)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(
            _tar(
                [
                    ("dir", "sub", None),
                    ("file", "sub/file", b"x"),
                    ("sym", "l", "sub/file"),
                ]
            )
        ),
        dest,
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 3
    assert os.readlink(dest / "l") == "sub\\file"
    # The member still records the target as stored.
    assert report.results[2].member.link_target == "sub/file"


@pytest.mark.skipif(os.name != "nt", reason="Windows symlink resolution")
def test_symlink_with_slash_target_resolves_on_windows(tmp_path: Path) -> None:
    probe = tmp_path / "probe"
    try:
        probe.symlink_to("x")
    except OSError:
        pytest.skip("this process may not create symlinks")
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(
            _tar(
                [
                    ("dir", "sub", None),
                    ("file", "sub/file", b"x"),
                    ("sym", "l", "sub/file"),
                ]
            )
        ),
        dest,
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 3
    assert (dest / "l").read_bytes() == b"x"


# --- An existing directory keeps its mode only where a mode can differ ------------


@pytest.mark.skipif(os.name == "nt", reason="simulates Windows modes with chmod")
def test_existing_directory_keeps_its_mode_only_where_windows_can_tell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulated on POSIX: Windows reports a writable directory as ``0o777``, and a
    mode applied there sets only the read-only attribute. A ``0o755`` member over an
    existing writable directory changes nothing, so nothing was kept; a ``0o555``
    member would have made it read-only, so its mode was kept. The ``0o755`` one
    used to report ``kept_mode=0o777`` on every existing directory."""
    monkeypatch.setattr(extraction, "_WINDOWS", True)
    dest = tmp_path / "out"
    for name in ("w", "ro"):
        (dest / name).mkdir(parents=True)
        os.chmod(dest / name, 0o777)
    report = open_and_extract(
        io.BytesIO(_tar([("dir", "w/", None), ("rodir", "ro/", None)])),
        dest,
        policy=ExtractionPolicy.STANDARD,
    )
    kept = {r.member.name: r.kept_mode for r in report.results}
    assert kept == {"w/": None, "ro/": 0o777}
    assert stat.S_IMODE(os.stat(dest / "ro").st_mode) == 0o777


# --- A read-only file this run wrote can be replaced --------------------------------


def _refuse_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make POSIX refuse to replace or unlink a read-only file, or remove a read-only
    directory, as Windows does."""
    real_replace, real_unlink, real_rmdir = os.replace, os.unlink, os.rmdir

    def check(path: str | Path) -> None:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        kept = stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)
        if kept and not st.st_mode & stat.S_IWRITE:
            raise PermissionError(errno.EACCES, "Access is denied", str(path))

    def replace(src: str | Path, dst: str | Path) -> None:
        check(dst)
        real_replace(src, dst)

    def unlink(path: str | Path, *, dir_fd: int | None = None) -> None:
        if dir_fd is None:
            check(path)
        real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(extraction, "_WINDOWS", True)
    monkeypatch.setattr(os, "replace", replace)

    def rmdir(path: str | Path, *, dir_fd: int | None = None) -> None:
        if dir_fd is None:
            check(path)
        real_rmdir(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "rmdir", rmdir)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize("second", ["file", "sym"])
@_PORTABLE
def test_replace_over_a_read_only_file_this_run_wrote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: ExtractionPolicy,
    second: str,
) -> None:
    """``README`` stored read-only, then ``readme``: the collision replaces it on every
    OS, by an atomic replace (a file) or an unlink first (a symlink)."""
    if second == "sym" and os.name == "nt":
        pytest.skip("needs POSIX symlinks")
    _refuse_read_only(monkeypatch)
    dest = tmp_path / "out"
    payload = b"new" if second == "file" else "elsewhere"
    report = open_and_extract(
        io.BytesIO(_tar([("ro", "README", b"old"), (second, "readme", payload)])),
        dest,
        policy=policy,
        overwrite=OverwritePolicy.REPLACE,
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.EXTRACTED,
    ]
    if second == "file":
        assert (dest / "README").read_bytes() == b"new"
    else:
        assert os.readlink(dest / "README") == "elsewhere"


def test_streaming_duplicate_of_a_read_only_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A streaming pass writes the first copy before it sees the second."""
    _refuse_read_only(monkeypatch)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("ro", "f", b"old"), ("ro", "f", b"new")])),
        dest,
        streaming=True,
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.EXTRACTED,
    ]
    assert (dest / "f").read_bytes() == b"new"
    assert _mode(dest / "f") == 0o444


def test_streaming_duplicate_that_is_refused_still_removes_the_read_only_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The later copy is blocked, so the parked earlier copy is removed, not replaced:
    random access would never have written it."""
    _refuse_read_only(monkeypatch)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("ro", "f", b"old"), ("sym", "f", "../../outside")])),
        dest,
        streaming=True,
        on_problem="continue",
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.BLOCKED,
    ]
    assert _tree(dest) == []


def test_anti_item_removes_a_read_only_file_this_run_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Driven on the coordinator, as the anti-item tests in test_extraction.py are: no
    test archive of ours carries an anti-item after a read-only file."""
    from archivey.internal.bomb_tracker import BombTracker
    from archivey.internal.extraction import (
        ExtractionCoordinator,
        _Claim,
        _RunState,
    )
    from archivey.internal.placements import Placements

    _refuse_read_only(monkeypatch)
    dest = tmp_path / "out"
    dest.mkdir()
    written = dest / "f"
    written.write_bytes(b"x")
    os.chmod(written, 0o444)
    coordinator = ExtractionCoordinator(policy=ExtractionPolicy.STRICT)
    coordinator._state = _RunState(
        dest=dest,
        dest_root=dest.resolve(),
        tracker=BombTracker(None, None),
        # An anti-item does not read the reader.
        reader=cast("BaseArchiveReader", SimpleNamespace()),
        links=LinkWatch(dest.resolve(), None),
        written_paths={written},
        placements=Placements(by_key={"f": _Claim(written, 0, written, "f")}),
    )
    anti = ArchiveMember(type=MemberType.ANTI, name="f")
    result = coordinator._apply_anti_item(anti, written)
    assert result.status is ExtractionStatus.EXTRACTED
    assert not written.exists()


def test_replace_over_a_read_only_directory_this_run_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory stored ``0o555`` (kept under ``STANDARD``), then a file of the same
    name. Simulated: POSIX removes such a directory, so the refusal is patched in.
    What this shows is that the coordinator clears the mode before ``os.rmdir``, not
    that Windows refuses the call. The run applies directory modes when it ends, so
    the mode is applied at once here to make the directory read-only in time."""
    lock_directories_at_once(monkeypatch)
    _refuse_read_only(monkeypatch)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("rodir", "d", None), ("file", "d", b"x")])),
        dest,
        policy=ExtractionPolicy.STANDARD,
        overwrite=OverwritePolicy.REPLACE,
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.EXTRACTED,
    ]
    assert (dest / "d").read_bytes() == b"x"


@_POSIX_SYMLINKS
def test_replace_over_a_read_only_directory_first_created_as_a_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``d`` is created as the parent of ``d/x``, emptied when the streaming pass
    removes the parked ``d/x`` for a blocked duplicate, then given ``0o555`` by a
    ``d`` directory member (applied at once here, as in the test above). It is in
    ``created_dirs``, never ``written_paths``, and the later file ``d`` still replaces
    it."""
    lock_directories_at_once(monkeypatch)
    _refuse_read_only(monkeypatch)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(
            _tar(
                [
                    ("file", "d/x", b"x"),
                    ("sym", "d/x", "../../outside"),
                    ("rodir", "d", None),
                    ("file", "d", b"y"),
                ]
            )
        ),
        dest,
        policy=ExtractionPolicy.STANDARD,
        streaming=True,
        on_problem="continue",
        overwrite=OverwritePolicy.REPLACE,
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.BLOCKED,
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.EXTRACTED,
    ]
    assert (dest / "d").read_bytes() == b"y"


def test_anti_item_removes_a_read_only_directory_this_run_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Driven on the coordinator, as the file case above is."""
    from archivey.internal.bomb_tracker import BombTracker
    from archivey.internal.extraction import (
        ExtractionCoordinator,
        _RunState,
    )

    _refuse_read_only(monkeypatch)
    dest = tmp_path / "out"
    written = dest / "d"
    written.mkdir(parents=True)
    os.chmod(written, 0o555)
    coordinator = ExtractionCoordinator(policy=ExtractionPolicy.STANDARD)
    coordinator._state = _RunState(
        dest=dest,
        dest_root=dest.resolve(),
        tracker=BombTracker(None, None),
        # An anti-item does not read the reader.
        reader=cast("BaseArchiveReader", SimpleNamespace()),
        links=LinkWatch(dest.resolve(), None),
        written_paths={written},
    )
    anti = ArchiveMember(type=MemberType.ANTI, name="d")
    result = coordinator._apply_anti_item(anti, written)
    assert result.status is ExtractionStatus.EXTRACTED
    assert not written.exists()


def test_read_only_flag_stays_on_other_hard_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clearing the flag clears it on the file, so the other names get it back."""
    _refuse_read_only(monkeypatch)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(
            _tar([("ro", "a", b"old"), ("hard", "B", "a"), ("file", "b", b"new")])
        ),
        dest,
        policy=ExtractionPolicy.STRICT,
        overwrite=OverwritePolicy.REPLACE,
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.EXTRACTED,
    ]
    assert (dest / "B").read_bytes() == b"new"
    assert (dest / "a").read_bytes() == b"old"
    assert _mode(dest / "a") == 0o444


def test_read_only_file_already_in_the_destination_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only what this run wrote is opened up; the caller's read-only file still
    refuses the replace, as it does on Windows."""
    _refuse_read_only(monkeypatch)
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "f").write_bytes(b"mine")
    os.chmod(dest / "f", 0o444)
    report = open_and_extract(
        io.BytesIO(_tar([("file", "f", b"theirs")])),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    assert report.results[0].status is ExtractionStatus.FAILED
    assert (dest / "f").read_bytes() == b"mine"
    assert _mode(dest / "f") == 0o444


@pytest.mark.skipif(
    os.name != "nt", reason="Windows refuses to replace read-only files"
)
def test_replace_over_a_read_only_file_on_windows(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("ro", "README", b"old"), ("file", "readme", b"new")])),
        dest,
        overwrite=OverwritePolicy.REPLACE,
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.EXTRACTED,
    ]
    assert (dest / "README").read_bytes() == b"new"


# --- More hard links than NTFS allows ----------------------------------------------


def _is_landing(src: str | Path) -> bool:
    """Whether an ``os.link`` call is the ERROR landing of a staged temp (POSIX), not
    the link a HARDLINK member makes to its source. The link-limit fakes leave it to
    the real call."""
    return os.path.basename(os.fspath(src)).startswith(".archivey-tmp-")


@pytest.mark.parametrize("refusal", ["emlink", "winerror"])
def test_hard_link_past_the_link_limit_is_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """NTFS allows 1024 names for one file; simulated here with a limit of 2 names.

    The next link is a copy, and the links after it link to the copy.
    """
    real_link = os.link

    def link(src: str | Path, dst: str | Path, **kwargs: bool) -> None:
        if _is_landing(src):
            real_link(src, dst, **kwargs)
            return
        if os.stat(src).st_nlink >= 2:
            if refusal == "emlink":
                raise OSError(errno.EMLINK, "Too many links")
            raise _win_error(1142)
        real_link(src, dst)

    monkeypatch.setattr(os, "link", link)
    dest = tmp_path / "out"
    specs: list[tuple[str, str, bytes | str | None]] = [("file", "f", b"data")]
    specs += [("hard", f"h{i}", "f") for i in range(3)]
    report = open_and_extract(io.BytesIO(_tar(specs)), dest)
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 4
    assert all((dest / n).read_bytes() == b"data" for n in ["f", "h0", "h1", "h2"])
    same = os.stat(dest / "f").st_ino
    assert os.stat(dest / "h0").st_ino == same
    assert os.stat(dest / "h1").st_ino != same
    assert os.stat(dest / "h2").st_ino == os.stat(dest / "h1").st_ino


def test_links_past_the_limit_cost_one_attempt_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every older name of a full file is full too, so none is tried again. Trying
    them made the number of ``os.link`` calls quadratic in the archive's link count."""
    real_link = os.link
    calls = 0

    def link(src: str | Path, dst: str | Path, **kwargs: bool) -> None:
        nonlocal calls
        if _is_landing(src):
            real_link(src, dst, **kwargs)
            return
        calls += 1
        if os.stat(src).st_nlink >= 4:
            raise OSError(errno.EMLINK, "Too many links")
        real_link(src, dst)

    monkeypatch.setattr(os, "link", link)
    links = 40
    specs: list[tuple[str, str, bytes | str | None]] = [("file", "f", b"data")]
    specs += [("hard", f"h{i}", "f") for i in range(links)]
    report = open_and_extract(io.BytesIO(_tar(specs)), tmp_path / "out")
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * (
        links + 1
    )
    assert calls == links
    assert len({os.stat(p).st_ino for p in (tmp_path / "out").iterdir()}) == 11


def test_link_limit_copies_trip_the_archive_wide_ratio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copies made because a file ran out of link slots count toward ``max_ratio``: a
    small archive declaring many links to one member must not write far more than its
    size just because the byte cap is high. A cross-device copy is not counted, since
    it depends on the destination, not the archive."""
    real_link = os.link

    def link(src: str | Path, dst: str | Path, **kwargs: bool) -> None:
        if _is_landing(src):
            real_link(src, dst, **kwargs)
            return
        if os.stat(src).st_nlink >= 2:
            raise OSError(errno.EMLINK, "Too many links")
        real_link(src, dst)

    payload = bytes(64 * 1024)
    specs: list[tuple[str, str, bytes | str | None]] = [("file", "f", payload)]
    specs += [("hard", f"h{i}", "f") for i in range(40)]
    data = _tar(specs)
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(
            max_ratio=len(payload) * 20 / len(data), ratio_activation_threshold=0
        )
    )
    monkeypatch.setattr(os, "link", link)
    with pytest.raises(
        ResourceLimitError,
        match=r"Archive-wide decompression ratio .* bytes copied for hard links past "
        "the filesystem's link-count limit",
    ):
        open_and_extract(io.BytesIO(data), tmp_path / "out", config=config)

    def cross_device(src: str | Path, dst: str | Path, **kwargs: bool) -> None:
        if _is_landing(src):
            real_link(src, dst, **kwargs)
            return
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", cross_device)
    report = open_and_extract(io.BytesIO(data), tmp_path / "out2", config=config)
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 41


def test_other_link_errors_still_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def link(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", link)
    report = open_and_extract(
        io.BytesIO(_tar([("file", "f", b"data"), ("hard", "h", "f")])),
        tmp_path / "out",
        on_problem="continue",
    )
    assert report.results[1].status is ExtractionStatus.FAILED
    assert not (tmp_path / "out" / "h").exists()


@pytest.fixture
def win32_trimming(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trim names as Win32 does on every OS; on Windows the disk trims them anyway."""
    monkeypatch.setattr(filters_module, "_TRIMS_NAMES", True)


@pytest.mark.usefixtures("win32_trimming")
@pytest.mark.parametrize(
    "policy", [ExtractionPolicy.STANDARD, ExtractionPolicy.TRUSTED]
)
@pytest.mark.parametrize("name", ["notes.", "notes ", "dir./notes. "])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_trailing_dot_or_space_is_reported_as_the_disk_holds_it(
    tmp_path: Path, policy: ExtractionPolicy, name: str, dry_run: bool
) -> None:
    """Win32 drops a trailing dot or space when it writes a name, so the result
    names ``notes``, the file the disk holds (Windows report, finding 4)."""
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("file", name, b"dot")])),
        dest,
        policy=policy,
        dry_run=dry_run,
    )
    result = report.results[0]
    assert result.status is ExtractionStatus.EXTRACTED
    expected = "dir/notes" if "/" in name else "notes"
    assert result.path == dest / expected
    if not dry_run:
        assert sorted(
            p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()
        ) == [expected]
        assert (dest / expected).read_bytes() == b"dot"


@pytest.mark.usefixtures("win32_trimming")
@pytest.mark.parametrize(
    "policy", [ExtractionPolicy.STANDARD, ExtractionPolicy.TRUSTED]
)
def test_a_symlink_to_a_trailing_dot_name_reaches_the_trimmed_file(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """The symlink's target is trimmed as its name is, so ``l -> notes.`` reaches
    ``notes``."""
    if os.name == "nt":
        pytest.skip("the Windows test below runs this against the real disk")
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("file", "notes.", b"dot"), ("sym", "l", "notes.")])),
        dest,
        policy=policy,
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 2
    assert os.readlink(dest / "l") == "notes"
    assert (dest / "l").read_bytes() == b"dot"


@_POSIX_SYMLINKS
@pytest.mark.parametrize("trims", [False, True])
def test_strict_strips_a_symlink_target_as_it_strips_the_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trims: bool
) -> None:
    """STRICT writes ``notes.`` as ``notes`` on every OS, so ``l -> notes.`` reaches
    it on every OS, not only where the disk trims the target too."""
    monkeypatch.setattr(filters_module, "_TRIMS_NAMES", trims)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("file", "notes.", b"dot"), ("sym", "l", "notes.")])),
        dest,
        policy=ExtractionPolicy.STRICT,
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 2
    assert os.readlink(dest / "l") == "notes"
    assert (dest / "l").read_bytes() == b"dot"


@pytest.mark.skipif(os.name != "nt", reason="the disk trims the name on Windows only")
@pytest.mark.parametrize(
    "policy", [ExtractionPolicy.STANDARD, ExtractionPolicy.TRUSTED]
)
@pytest.mark.parametrize("name", ["notes.", "notes ", "dir./notes. "])
def test_a_trailing_dot_or_space_on_windows_matches_the_disk(
    tmp_path: Path, policy: ExtractionPolicy, name: str
) -> None:
    """The same as above against the real disk, with no stand-in."""
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("file", name, b"dot")])), dest, policy=policy
    )
    result = report.results[0]
    assert result.status is ExtractionStatus.EXTRACTED
    assert result.path is not None
    on_disk = [p for p in dest.rglob("*") if p.is_file()]
    assert [p.relative_to(dest) for p in on_disk] == [result.path.relative_to(dest)]
    assert [p.name for p in on_disk[0].parent.iterdir()] == [result.path.name]


@pytest.mark.skipif(os.name != "nt", reason="the disk trims the name on Windows only")
def test_a_symlink_to_a_trailing_dot_name_on_windows_reaches_the_file(
    tmp_path: Path,
) -> None:
    """Against the real disk: the kernel follows the link without trimming it."""
    probe = tmp_path / "probe"
    try:
        probe.symlink_to("x")
    except OSError:
        pytest.skip("this process cannot make symlinks")
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("file", "notes.", b"dot"), ("sym", "l", "notes.")])),
        dest,
        policy=ExtractionPolicy.STANDARD,
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 2
    assert (dest / "l").read_bytes() == b"dot"
    # Why the target is trimmed: a link to the untrimmed name reaches nothing.
    os.symlink("notes.", dest / "raw")
    assert not (dest / "raw").exists()


def _fail_landing_on(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Make ``os.replace`` onto ``name`` fail, as when another process holds the
    destination open on Windows."""
    real = os.replace

    def replace(src: object, dst: object, *args: object, **kwargs: object) -> None:
        if os.path.basename(os.fspath(dst)) == name:  # type: ignore[arg-type]
            raise PermissionError(errno.EACCES, "Access is denied", src, None, dst)
        real(src, dst, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", replace)


@pytest.mark.parametrize(
    "specs,name",
    [
        ([("ro", "f", b"data")], "f"),
        # The link's temp is a second name of ``f``'s read-only file.
        ([("ro", "f", b"data"), ("hard", "h", "f")], "h"),
    ],
    ids=["file", "hard-link"],
)
def test_a_failed_landing_of_a_read_only_member_leaves_no_temp_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    specs: list[tuple[str, str, object]],
    name: str,
) -> None:
    """The member's mode makes its temp read-only before the landing. When the
    landing fails, the temp is removed all the same, and a file the temp shared
    keeps its mode (Windows report, finding 2)."""
    windows_unlink(monkeypatch)
    _fail_landing_on(monkeypatch, name)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar(specs)),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    assert report.results[-1].status is ExtractionStatus.FAILED
    assert sorted(p.name for p in dest.iterdir()) == sorted(
        n for _, n, _ in specs if n != name
    )
    if name == "h":
        assert not os.stat(dest / "f").st_mode & stat.S_IWUSR


# --- Paths past MAX_PATH ------------------------------------------------------------


def test_long_windows_path_gets_the_extended_prefix() -> None:
    deep = "C:\\" + "\\".join(["d" * 50] * 6) + "\\file.txt"
    assert long_paths.extended(deep) == "\\\\?\\" + deep
    # Win32 would normalize these; the extended form must name the same file.
    assert long_paths.extended(deep.replace("\\", "/")) == "\\\\?\\" + deep
    unc = "\\\\server\\share\\" + "\\".join(["d" * 50] * 6)
    assert long_paths.extended(unc) == "\\\\?\\UNC\\" + unc[2:]
    # Short paths, and paths already in a device namespace, are left as given.
    assert long_paths.extended("C:\\short\\f") == "C:\\short\\f"
    assert long_paths.extended("\\\\?\\" + deep) == "\\\\?\\" + deep
    assert long_paths.extended("\\\\.\\" + deep[3:]) == "\\\\.\\" + deep[3:]


def test_the_extended_prefix_starts_at_two_hundred_characters() -> None:
    # The limit is measured on the absolute, normalized path: 199 characters stay
    # as given, 200 get the prefix, and a long spelling of a short path stays too.
    at_limit = "C:\\" + "d" * 197
    assert len(at_limit) == 200
    assert long_paths.extended(at_limit[:-1]) == at_limit[:-1]
    assert long_paths.extended(at_limit) == "\\\\?\\" + at_limit
    roundabout = "C:\\" + "x\\..\\" * 60 + "f"
    assert len(roundabout) >= 200
    assert long_paths.extended(roundabout) == roundabout


def test_the_extended_prefix_limit_counts_utf16_code_units() -> None:
    # Win32 measures MAX_PATH in UTF-16 code units, and a character past U+FFFF (an
    # emoji) takes two: this path is 152 characters to Python and 267 units to Windows.
    path = "C:\\" + "a" * 29 + "\\" + "\U0001f4f7" * 115 + ".txt"
    assert len(path) < 200
    assert long_paths.extended(path) == "\\\\?\\" + path
    # A character inside the BMP takes one unit, as an ASCII one does.
    bmp = "C:\\" + "\u00e9" * 150
    assert long_paths.extended(bmp) == bmp


def test_extended_prefix_is_stripped_for_display() -> None:
    assert long_paths.plain("\\\\?\\C:\\a\\b") == "C:\\a\\b"
    assert long_paths.plain("\\\\?\\UNC\\server\\share\\a") == "\\\\server\\share\\a"
    assert long_paths.plain("C:\\a") == "C:\\a"
    assert long_paths.plain("/tmp/a") == "/tmp/a"


@pytest.mark.skipif(os.name == "nt", reason="the no-op is the POSIX branch")
def test_long_path_is_a_no_op_off_windows() -> None:
    path = Path("/" + "d" * 400)
    assert long_paths.long_path(path) is path


def _fake_long_paths(monkeypatch: pytest.MonkeyPatch, *, at: int = 0) -> list[str]:
    """Take the Windows long-path route on POSIX, for every path of ``at`` characters
    or more once absolute (every path, by default).

    A second leading ``/`` names the same file on Linux, so the run still works, and
    pathlib keeps it (POSIX leaves two leading slashes to the implementation), so a
    ``Path`` built from a returned path keeps the prefix as one built from ``\\\\?\\``
    does on Windows. Any path that shows it leaked out of the filesystem calls. Returns
    the paths the helper extended.
    """
    seen: list[str] = []

    def fake(path: str) -> str:
        if path.startswith("//") or len(os.path.abspath(path)) < at:
            return path
        seen.append(path)
        return "/" + os.path.abspath(path)

    monkeypatch.setattr(long_paths, "_ENABLED", True)
    monkeypatch.setattr(long_paths, "_PREFIXES", (("//", "/"),))
    monkeypatch.setattr(long_paths, "extended", fake)
    return seen


# The filesystem calls the extraction code makes, by module, for the routing inventory.
_ROUTED_CALLS: list[tuple[object, str]] = [
    *(
        (os, name)
        for name in (
            "open",
            "lstat",
            "stat",
            "replace",
            "rename",
            "unlink",
            "rmdir",
            "link",
            "symlink",
            "makedirs",
            "mkdir",
            "chmod",
            "utime",
            "readlink",
            "scandir",
            "walk",
            "access",
        )
    ),
    *((os.path, name) for name in ("lexists", "exists", "isdir", "islink")),
    (shutil, "rmtree"),
    (builtins, "open"),
]


def _spy_on_paths(monkeypatch: pytest.MonkeyPatch, root: Path) -> list[str]:
    """Record each path under ``root`` that archivey's own code hands to a filesystem
    call in ``_ROUTED_CALLS``, as "<call> <path>". Calls the standard library makes
    inside those (``os.makedirs`` calling ``os.mkdir``) are not archivey's and are left
    out: the caller's module decides."""
    seen: list[str] = []
    prefix = os.fspath(root)

    def under_root(value: object) -> str | None:
        if not isinstance(value, (str, os.PathLike)):
            return None
        text = os.fspath(value)
        if not isinstance(text, str):
            return None
        plain = text[1:] if text.startswith("//") else text
        return text if plain.startswith(prefix) else None

    for module, name in _ROUTED_CALLS:
        real = getattr(module, name)

        def spy(
            *args: object, _real: object = real, _name: str = name, **kwargs: object
        ) -> object:
            caller = sys._getframe(1).f_globals.get("__name__", "")
            if caller.startswith("archivey."):
                for value in args:
                    path = under_root(value)
                    if path is not None:
                        seen.append(f"{_name} {path}")
            return _real(*args, **kwargs)  # type: ignore[operator]

        monkeypatch.setattr(module, name, spy)
    return seen


@_POSIX_SYMLINKS
@pytest.mark.parametrize(
    "streaming,dry_run,policy",
    [
        (False, False, ExtractionPolicy.STRICT),
        (True, False, ExtractionPolicy.STRICT),
        (False, True, ExtractionPolicy.STRICT),
        (False, False, ExtractionPolicy.TRUSTED),
    ],
)
@pytest.mark.parametrize("link_limit", [False, True])
def test_filesystem_calls_take_the_long_path_form(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming: bool,
    dry_run: bool,
    policy: ExtractionPolicy,
    link_limit: bool,
) -> None:
    """Each path under the destination (or a dry run's scratch copy) that archivey
    hands to one of ``_ROUTED_CALLS`` is in the long-path form, and no result shows
    that form. A new call site that forgets the helper fails here. ``link_limit``
    refuses every hard link, so the copy fallback runs too."""
    seen = _fake_long_paths(monkeypatch)
    if link_limit:

        def refuse(*_args: object, **_kwargs: object) -> None:
            raise OSError(errno.EMLINK, "Too many links")

        monkeypatch.setattr(os, "link", refuse)
    calls = _spy_on_paths(monkeypatch, Path(tempfile.gettempdir()).resolve())
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(
            _tar(
                [
                    ("dir", "d", None),
                    ("file", "d/f", b"1"),
                    ("ro", "d/ro", b"2"),
                    ("sym", "d/l", "f"),
                    ("hard", "d/h", "d/f"),
                    ("file", "D/F", b"3"),
                    ("dir", "d/sub", None),
                    # ``d/x`` makes ``d/e`` escape, so the recheck removes ``d/e``.
                    ("sym", "d/e", "x/../../secret"),
                    ("sym", "d/x", "."),
                ]
            )
        ),
        dest,
        streaming=streaming,
        dry_run=dry_run,
        policy=policy,
        overwrite=OverwritePolicy.REPLACE,
    )
    assert seen
    statuses = [r.status for r in report.results]
    # The recheck blocks ``d/e`` under every policy.
    assert statuses[-2:] == [ExtractionStatus.BLOCKED, ExtractionStatus.EXTRACTED]
    if policy is ExtractionPolicy.TRUSTED and case_sensitive(tmp_path):
        # No case-only collision: D/F is its own file.
        assert statuses[:-2] == [ExtractionStatus.EXTRACTED] * 7, report.results
    else:
        assert statuses.count(ExtractionStatus.EXTRACTED) == 7, report.results
    if dry_run:
        # One top-level directory, so its links were walked and recorded.
        assert report._dry_run_links == (("d/l", "f"), ("d/x", "."))
    else:
        assert (dest / "d" / "h").read_bytes() == b"1"
        assert os.readlink(dest / "d" / "l") == "f"
        assert not os.path.lexists(dest / "d" / "e")
    assert calls
    unrouted = [call for call in calls if not call.split(" ", 1)[1].startswith("//")]
    assert unrouted == []
    for result in report.results:
        for path in (result.path, result.requested_path, result.collided_with):
            assert path is None or not str(path).startswith("//")


@_POSIX_SYMLINKS
def test_a_dry_run_reaches_a_long_name_in_a_short_scratch_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dry run's scratch walks (``scratch_links``, ``remove_scratch``) list a
    folder, then act on the entries they find in it. A folder short enough to pass as
    given can hold an entry whose path is past the limit, so each entry's path must go
    through the helper itself rather than take the folder's form. On Windows with long
    paths off, the link read failed and the scratch copy was left behind. The path walk
    is the one Windows takes."""
    monkeypatch.setattr(dry_run_module, "_FD_WALK", False)
    scratch_root = Path(tempfile.gettempdir()).resolve()
    # The scratch folder, ``d`` and ``d/e`` stay under the limit; the link in ``d``
    # and the file in ``d/e`` are past it.
    at = len(os.path.join(scratch_root, "archivey-dry-run-xxxxxxxx", "out", "d")) + 20
    _fake_long_paths(monkeypatch, at=at)
    calls = _spy_on_paths(monkeypatch, scratch_root)
    report = open_and_extract(
        io.BytesIO(
            _tar(
                [
                    ("file", "d/f", b"1"),
                    ("sym", "d/" + "l" * 40, "f"),
                    ("file", "d/e/" + "g" * 40, b"2"),
                ]
            )
        ),
        tmp_path / "out",
        dry_run=True,
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 3
    assert report._dry_run_links == (("d/" + "l" * 40, "f"),)
    unrouted = [
        call
        for call in calls
        if not call.split(" ", 1)[1].startswith("//")
        and len(call.split(" ", 1)[1]) >= at
    ]
    assert unrouted == [], "\n".join(unrouted)


@pytest.mark.skipif(os.name == "nt", reason="the stand-in prefix is POSIX-only")
def test_long_path_errors_name_the_plain_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OS error raised on the long form names the path as the caller gave it."""
    _fake_long_paths(monkeypatch)
    dest = tmp_path / "out"
    dest.mkdir()
    real_mkdir = os.mkdir

    def refuse_taken(name: str, *args: object, **kwargs: object) -> None:
        # The filesystem refuses the folder, as a read-only one would refuse a
        # caller that is not root. ``name`` is the long form.
        if str(name).endswith("/taken"):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), name)
        real_mkdir(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "mkdir", refuse_taken)
    report = open_and_extract(
        io.BytesIO(_tar([("file", "taken/f", b"x")])),
        dest,
        on_problem="continue",
    )
    result = report.results[0]
    assert result.status is ExtractionStatus.FAILED
    error = result.error
    assert isinstance(error, OSError)
    assert error.filename is not None
    assert not str(error.filename).startswith("//")


def test_too_long_path_without_long_path_support_is_typed() -> None:
    """Win32 reports a path past MAX_PATH as missing (winerror 3); it is a name error."""
    exc = _win_error(3, errno.ENOENT)
    exc.filename = "C:\\" + "d" * 300
    typed = extraction._typed_os_error(exc, "m")
    assert isinstance(typed, ExtractionError)
    assert "too long" in typed.message
    # A short path that is really missing stays what it is, and so does a long path
    # in the extended form, which MAX_PATH does not limit.
    short = _win_error(3, errno.ENOENT)
    short.filename = "C:\\short"
    assert extraction._typed_os_error(short, "m") is short
    extended = _win_error(3, errno.ENOENT)
    extended.filename = "\\\\?\\C:\\" + "d" * 300
    assert extraction._typed_os_error(extended, "m") is extended
    # Win32 counts UTF-16 units: 152 characters, 267 units.
    emoji = _win_error(3, errno.ENOENT)
    emoji.filename = "C:\\" + "a" * 29 + "\\" + "\U0001f4f7" * 115 + ".txt"
    typed = extraction._typed_os_error(emoji, "m")
    assert isinstance(typed, ExtractionError)
    assert "too long" in typed.message


@pytest.mark.skipif(os.name != "nt", reason="MAX_PATH is a Win32 limit")
def test_path_past_max_path_is_written_on_windows(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    deep = "/".join(["d" * 60] * 5) + "/file.txt"
    assert len(str(dest / deep)) > 300
    report = open_and_extract(
        io.BytesIO(_tar([("file", deep, b"x"), ("sym", deep + ".lnk", "file.txt")])),
        dest,
        on_problem="continue",
    )
    result = report.results[0]
    assert result.status is ExtractionStatus.EXTRACTED, result.error
    assert result.path is not None
    assert not str(result.path).startswith("\\\\?\\")
    assert result.path == dest / deep
    with open("\\\\?\\" + str(result.path), "rb") as f:
        assert f.read() == b"x"
    link = report.results[1]
    assert link.path is None or not str(link.path).startswith("\\\\?\\")


# --- A symlink to a directory gets the directory flag on Windows ---------------------


def _record_symlinks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, bool]]:
    """Take the Windows symlink route on POSIX; record each ``os.symlink`` call as
    (target, link name, target_is_directory)."""
    monkeypatch.setattr(extraction, "_DIRECTORY_LINKS", True)
    calls: list[tuple[str, str, bool]] = []
    real = os.symlink

    def spy(src: str, dst: str, target_is_directory: bool = False) -> None:
        calls.append((os.fspath(src), os.path.basename(dst), target_is_directory))
        real(src, dst)

    monkeypatch.setattr(os, "symlink", spy)
    return calls


def _zip(specs: list[tuple[str, str, bytes | str | None]]) -> bytes:
    """A ZIP from ``(kind, name, payload)`` as for ``_tar``: ``file``, ``dir`` or
    ``sym``. A ZIP has a central directory, so the run has its listing up front."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for kind, name, payload in specs:
            if kind == "dir":
                info = zipfile.ZipInfo(name + "/")
                info.create_system = 3
                info.external_attr = (stat.S_IFDIR | 0o755) << 16
                zf.writestr(info, b"")
                continue
            info = zipfile.ZipInfo(name)
            # Unix, so the mode in external_attr counts: on Windows ZipInfo defaults
            # to MS-DOS, and the link would read back as a file.
            info.create_system = 3
            if kind == "sym":
                assert isinstance(payload, str)
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, payload.encode())
            else:
                assert isinstance(payload, bytes)
                info.external_attr = (stat.S_IFREG | 0o644) << 16
                zf.writestr(info, payload)
    return buf.getvalue()


_LINK_BEFORE_DIR: list[tuple[str, str, bytes | str | None]] = [
    ("sym", "l", "d"),
    ("dir", "d", None),
    ("file", "d/f", b"x"),
]


@_POSIX_SYMLINKS
def test_symlink_to_a_directory_member_listed_later_is_a_directory_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The archive's listing shows ``d`` is a directory before it is written."""
    calls = _record_symlinks(monkeypatch)
    dest = tmp_path / "out"
    report = open_and_extract(io.BytesIO(_zip(_LINK_BEFORE_DIR)), dest)
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 3
    assert calls == [("d", "l", True)]


@_POSIX_SYMLINKS
@pytest.mark.usefixtures("win32_trimming")
@pytest.mark.parametrize(("target", "listed"), [("d.", "d"), ("d", "d."), ("d.", "d ")])
def test_a_listed_directory_matches_a_link_target_trimmed_as_windows_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, listed: str
) -> None:
    """Win32 trims both the target and the listed name, so ``l -> d.`` finds the
    directory ``d`` the listing shows, and the link is made a directory link."""
    calls = _record_symlinks(monkeypatch)
    specs: list[tuple[str, str, bytes | str | None]] = [
        ("sym", "l", target),
        ("dir", listed, None),
        ("file", listed + "/f", b"x"),
    ]
    open_and_extract(io.BytesIO(_zip(specs)), tmp_path / "out")
    assert calls == [("d", "l", True)]


@_POSIX_SYMLINKS
def test_symlink_to_an_implied_directory_is_a_directory_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``x/f`` shows ``x`` is a directory even without a member for it."""
    calls = _record_symlinks(monkeypatch)
    open_and_extract(
        io.BytesIO(_zip([("sym", "a/l", "../x"), ("file", "x/f", b"1")])),
        tmp_path / "out",
    )
    assert calls == [("../x", "l", True)]


@_POSIX_SYMLINKS
def test_symlink_whose_target_turns_out_a_directory_is_recreated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A streaming pass has no listing: the link is fixed once the run is done."""
    calls = _record_symlinks(monkeypatch)
    dest = tmp_path / "out"
    report = open_and_extract(io.BytesIO(_tar(_LINK_BEFORE_DIR)), dest, streaming=True)
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 3
    assert calls[0] == ("d", "l", False)
    assert len(calls) == 2
    assert calls[1][0] == "d" and calls[1][2] is True
    assert os.readlink(dest / "l") == "d"
    assert sorted(os.listdir(dest)) == ["d", "l"]
    assert report.results[0].path == dest / "l"


@_POSIX_SYMLINKS
def test_link_read_back_with_the_extended_prefix_is_still_remade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows reads an absolute link target back with the extended prefix; the
    end-of-run pass compares it plain, so the link is still known as this run's."""
    calls = _record_symlinks(monkeypatch)
    _fake_long_paths(monkeypatch)
    real_readlink = os.readlink

    def readlink(path: object) -> str:
        target = real_readlink(path)  # type: ignore[arg-type]
        return "/" + target if target.startswith("/") else target

    monkeypatch.setattr(os, "readlink", readlink)
    dest = tmp_path / "out"

    def absolute(member: ArchiveMember) -> ArchiveMember:
        if member.name == "l":
            return member.replace(link_target=str(dest / "d"))
        return member

    report = open_and_extract(
        io.BytesIO(_tar(_LINK_BEFORE_DIR)), dest, streaming=True, filter=absolute
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 3
    assert [flag for _, _, flag in calls] == [False, True]
    assert real_readlink(dest / "l") == str(dest / "d")


@_POSIX_SYMLINKS
def test_symlink_to_an_existing_directory_is_a_directory_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _record_symlinks(monkeypatch)
    open_and_extract(
        io.BytesIO(_tar([("dir", "sub/d", None), ("sym", "sub/l", "../sub/d")])),
        tmp_path / "out",
        streaming=True,
    )
    assert calls == [("../sub/d", "l", True)]


@_POSIX_SYMLINKS
@pytest.mark.parametrize("streaming", [False, True])
def test_file_and_dangling_symlinks_stay_file_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    calls = _record_symlinks(monkeypatch)
    open_and_extract(
        io.BytesIO(
            _tar([("sym", "a", "f"), ("file", "f", b"x"), ("sym", "b", "missing")])
        ),
        tmp_path / "out",
        streaming=streaming,
    )
    assert calls == [("f", "a", False), ("missing", "b", False)]


@_POSIX_SYMLINKS
def test_posix_symlinks_take_no_directory_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[object, ...]] = []
    real = os.symlink

    def spy(*args: object, **kwargs: object) -> None:
        calls.append((*args, *kwargs.items()))
        real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "symlink", spy)
    open_and_extract(io.BytesIO(_tar(_LINK_BEFORE_DIR)), tmp_path / "out")
    assert len(calls) == 1
    assert calls[0][0] == "d"
    assert len(calls[0]) == 2


def _can_symlink(tmp_path: Path) -> bool:
    probe = tmp_path / "probe"
    try:
        probe.symlink_to("x")
    except OSError:
        return False
    probe.unlink()
    return True


@pytest.mark.skipif(os.name != "nt", reason="Windows symlink kinds")
@pytest.mark.parametrize(
    "build,streaming", [(_zip, False), (_tar, False), (_tar, True)]
)
def test_symlink_to_a_later_directory_is_traversable_on_windows(
    tmp_path: Path,
    build: Callable[[list[tuple[str, str, bytes | str | None]]], bytes],
    streaming: bool,
) -> None:
    """With a listing (ZIP) the link is made a directory link at once; without one
    (TAR) it is remade as one when the run ends."""
    if not _can_symlink(tmp_path):
        pytest.skip("this process may not create symlinks")
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(build(_LINK_BEFORE_DIR)), dest, streaming=streaming
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 3
    assert (dest / "l").is_dir()
    assert (dest / "l" / "f").read_bytes() == b"x"


# --- An 8.3 short name aliases a file this run wrote ---------------------------------


def _alias_after_first(
    dest: Path, first: str, alias: str, monkeypatch: pytest.MonkeyPatch
) -> Callable[[ArchiveMember], ArchiveMember]:
    """A filter that makes ``alias`` a second name of ``first`` just before ``alias``
    is written, as an 8.3 short name is on a volume that has them.

    The stand-in is a hard link, which a short name is not: the file's entry count
    leaves it out, as a real short name adds no link."""

    def make_alias(member: ArchiveMember) -> ArchiveMember:
        # On a Windows volume that makes 8.3 names the alias is there already.
        if member.name == alias and not os.path.lexists(dest / alias):
            os.link(dest / first, dest / alias)
            monkeypatch.setattr(
                placements_module, "_entry_count", lambda st: st.st_nlink - 1
            )
        return member

    return make_alias


@pytest.mark.parametrize(
    "overwrite",
    [
        OverwritePolicy.ERROR,
        OverwritePolicy.SKIP,
        OverwritePolicy.REPLACE,
        OverwritePolicy.RENAME,
    ],
)
def test_short_name_alias_collides_with_the_member_it_names(
    tmp_path: Path, overwrite: OverwritePolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``LONGFI~1.TXT`` after ``longfilename.txt`` is a collision, not a file that was
    already there: the second name reaches the file this run just wrote."""
    dest = tmp_path / "out"
    first = dest / "longfilename.txt"
    report = open_and_extract(
        io.BytesIO(
            _tar([("file", "longfilename.txt", b"1"), ("file", "LONGFI~1.TXT", b"2")])
        ),
        dest,
        filter=_alias_after_first(
            dest, "longfilename.txt", "LONGFI~1.TXT", monkeypatch
        ),
        overwrite=overwrite,
        on_problem="continue",
    )
    one, two = report.results
    assert two.collided_with == first
    if overwrite is OverwritePolicy.REPLACE:
        assert one.status is ExtractionStatus.OVERWRITTEN
        assert two.status is ExtractionStatus.EXTRACTED
        assert two.path == first
        assert first.read_bytes() == b"2"
    elif overwrite is OverwritePolicy.RENAME:
        assert one.status is ExtractionStatus.EXTRACTED
        assert two.status is ExtractionStatus.EXTRACTED
        assert two.path is not None and two.path.read_bytes() == b"2"
        assert first.read_bytes() == b"1"
    else:
        assert one.status is ExtractionStatus.EXTRACTED
        assert first.read_bytes() == b"1"
        assert two.status in (
            ExtractionStatus.FAILED,
            ExtractionStatus.NOT_OVERWRITTEN,
        )


@pytest.mark.skipif(os.name == "nt", reason="the alias is simulated with a hard link")
@pytest.mark.parametrize(
    "policy", [ExtractionPolicy.STANDARD, ExtractionPolicy.TRUSTED]
)
def test_short_name_of_a_hard_linked_file_does_not_reach_its_other_link(
    tmp_path: Path, policy: ExtractionPolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``other.txt`` is a hard link of ``longfilename.txt``, so one file has two
    claimed entries, and the file alone cannot tell which of them ``LONGFI~1.TXT``
    names. The write goes where the member asked, and ``other.txt`` keeps its
    content and its result."""
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(
            _tar(
                [
                    ("file", "longfilename.txt", b"1"),
                    ("hard", "other.txt", "longfilename.txt"),
                    ("file", "LONGFI~1.TXT", b"2"),
                ]
            )
        ),
        dest,
        filter=_alias_after_first(
            dest, "longfilename.txt", "LONGFI~1.TXT", monkeypatch
        ),
        policy=policy,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    _one, link, three = report.results
    assert link.status is ExtractionStatus.EXTRACTED
    assert (dest / "other.txt").read_bytes() == b"1"
    assert three.status is ExtractionStatus.EXTRACTED
    assert three.path == dest / "LONGFI~1.TXT"
    assert three.path.read_bytes() == b"2"


@pytest.mark.skipif(os.name == "nt", reason="the alias is simulated with a hard link")
@pytest.mark.parametrize(
    "policy", [ExtractionPolicy.STANDARD, ExtractionPolicy.TRUSTED]
)
def test_short_name_of_a_hard_linked_file_revises_the_result_of_the_entry_it_names(
    tmp_path: Path, policy: ExtractionPolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows expands ``LONGFI~1.TXT`` to ``longfilename.txt``, so the short name
    reaches that entry and not ``other.txt``, a hard link of the same file. Under
    ``REPLACE`` the write revises the first member's result, as it does when the file
    has one entry. ``TRUSTED`` reports no collision, and writes at the name given."""
    dest = tmp_path / "out"
    first = dest / "longfilename.txt"
    monkeypatch.setattr(
        placements_module,
        "_long_name",
        lambda path: "longfilename.txt" if path.name == "LONGFI~1.TXT" else None,
    )
    report = open_and_extract(
        io.BytesIO(
            _tar(
                [
                    ("file", "longfilename.txt", b"1"),
                    ("hard", "other.txt", "longfilename.txt"),
                    ("file", "LONGFI~1.TXT", b"2"),
                ]
            )
        ),
        dest,
        filter=_alias_after_first(
            dest, "longfilename.txt", "LONGFI~1.TXT", monkeypatch
        ),
        policy=policy,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    one, link, three = report.results
    assert one.status is ExtractionStatus.OVERWRITTEN
    assert three.status is ExtractionStatus.EXTRACTED
    if policy is ExtractionPolicy.TRUSTED:
        assert three.collided_with is None
        assert three.path == dest / "LONGFI~1.TXT"
    else:
        assert three.collided_with == first
        assert three.path == first
        assert first.read_bytes() == b"2"
    assert link.status is ExtractionStatus.EXTRACTED
    assert (dest / "other.txt").read_bytes() == b"1"


@pytest.mark.skipif(os.name != "nt", reason="8.3 short names are a Windows feature")
def test_a_real_short_name_of_a_hard_linked_file_revises_its_entry_s_result(
    tmp_path: Path,
) -> None:
    """The same, with the short name the volume made, where it makes them."""
    short = _short_name_made_for(tmp_path / "probe", "longfilename.txt")
    dest = tmp_path / "out"
    first = dest / "longfilename.txt"
    report = open_and_extract(
        io.BytesIO(
            _tar(
                [
                    ("file", "longfilename.txt", b"1"),
                    ("hard", "other.txt", "longfilename.txt"),
                    ("file", short, b"2"),
                ]
            )
        ),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    one, link, three = report.results
    assert one.status is ExtractionStatus.OVERWRITTEN
    assert three.status is ExtractionStatus.EXTRACTED
    assert first.read_bytes() == b"2"
    assert link.status is ExtractionStatus.EXTRACTED
    assert (dest / "other.txt").read_bytes() == b"1"


def _short_name_made_for(directory: Path, name: str) -> str:
    """The 8.3 short name the volume gives ``name`` as the only file in a new
    directory; skips the test where the volume makes none."""
    if sys.platform != "win32":
        pytest.skip("8.3 short names are a Windows feature")
    import ctypes
    from ctypes import wintypes

    directory.mkdir()
    (directory / name).write_bytes(b"")
    buf = ctypes.create_unicode_buffer(1024)
    # pyrefly: ignore[missing-attribute]  # Windows-only; pyrefly ignores the guard
    get_short = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
    get_short.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    get_short.restype = wintypes.DWORD
    if not get_short(str(directory / name), buf, len(buf)):
        pytest.skip("the volume reports no short name")
    short = os.path.basename(buf.value)
    if short.casefold() == name.casefold():
        pytest.skip("the volume makes no 8.3 short names")
    return short


@pytest.mark.parametrize("overwrite", [OverwritePolicy.ERROR, OverwritePolicy.REPLACE])
def test_short_name_alias_is_a_file_already_there_under_trusted(
    tmp_path: Path, overwrite: OverwritePolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``TRUSTED`` defers to the local OS: the alias meets an entry already there, so
    there is no collision event. Where it replaces that entry, the earlier member's
    result says so."""
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(
            _tar([("file", "longfilename.txt", b"1"), ("file", "LONGFI~1.TXT", b"2")])
        ),
        dest,
        filter=_alias_after_first(
            dest, "longfilename.txt", "LONGFI~1.TXT", monkeypatch
        ),
        policy=ExtractionPolicy.TRUSTED,
        overwrite=overwrite,
        on_problem="continue",
    )
    one, two = report.results
    assert two.collided_with is None
    if overwrite is OverwritePolicy.REPLACE:
        assert one.status is ExtractionStatus.OVERWRITTEN
        assert two.status is ExtractionStatus.EXTRACTED
        assert two.path == dest / "LONGFI~1.TXT"
    else:
        assert two.status is ExtractionStatus.FAILED
        assert isinstance(two.error, ExtractionError)
        assert "already exists" in two.error.message
        assert one.status is ExtractionStatus.EXTRACTED
        assert (dest / "longfilename.txt").read_bytes() == b"1"


def test_hard_link_the_caller_already_had_is_not_a_collision(tmp_path: Path) -> None:
    """A second name of a file this run did not write stays a pre-existing file."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "mine").write_bytes(b"caller's")
    os.link(dest / "mine", dest / "alias")
    report = open_and_extract(
        io.BytesIO(_tar([("file", "other", b"1"), ("file", "alias", b"2")])),
        dest,
        on_problem="continue",
    )
    assert report.results[1].status is ExtractionStatus.FAILED
    assert report.results[1].collided_with is None


@pytest.mark.skipif(os.name != "nt", reason="8.3 short names are a Windows feature")
def test_short_name_alias_on_windows(tmp_path: Path) -> None:
    probe = tmp_path / "probe"
    probe.mkdir()
    (probe / "longfilename.txt").write_bytes(b"")
    if not (probe / "LONGFI~1.TXT").exists():
        pytest.skip("this volume does not make 8.3 short names")
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(
            _tar([("file", "longfilename.txt", b"1"), ("file", "LONGFI~1.TXT", b"2")])
        ),
        dest,
        overwrite=OverwritePolicy.REPLACE,
    )
    one, two = report.results
    assert one.status is ExtractionStatus.OVERWRITTEN
    assert two.status is ExtractionStatus.EXTRACTED
    assert two.collided_with == dest / "longfilename.txt"
    assert (dest / "longfilename.txt").read_bytes() == b"2"


# --- A name another writer creates first clashes as the existence check would -------


_OTHER_WRITER = b"other writer"


def _another_writer_takes(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Simulate another writer (a second extraction into the same folder) creating
    ``name`` as a file between the existence check and the landing, and the landing
    refused with access denied, as Windows refuses it (seen with two extractions into
    one folder) and POSIX does in a sticky directory. ``os.symlink`` and
    ``os.mkdir`` refuse a taken name on every OS. Under ERROR a FILE or HARDLINK
    lands with ``os.rename`` on Windows, whose refusal is the clash; on POSIX with
    ``os.link``, whose access-denied refusal hands the landing to ``os.replace``, whose
    refusal is the clash. A plain taken-name refusal (``FileExistsError``) is
    ``_another_writer_takes_before_the_landing``'s case."""
    real_replace = os.replace
    real_mkdir = os.mkdir
    real_link = os.link
    real_rename = os.rename

    def link(src: str, dst: str, **kwargs: bool) -> None:
        if os.path.basename(str(dst)) == name:
            take(dst)
            raise PermissionError(errno.EACCES, "Access is denied", str(dst))
        # Forwarded only when given: Windows refuses an explicit follow_symlinks.
        real_link(src, dst, **kwargs)

    def rename(src: str, dst: str) -> None:
        if os.path.basename(str(dst)) == name:
            take(dst)
            raise PermissionError(errno.EACCES, "Access is denied", str(dst))
        real_rename(src, dst)

    def take(dst: str) -> None:
        Path(dst).write_bytes(_OTHER_WRITER)

    def replace(src: str, dst: str) -> None:
        if os.path.basename(str(dst)) == name:
            take(dst)
            raise PermissionError(errno.EACCES, "Access is denied", str(dst))
        real_replace(src, dst)

    def symlink(src: str, dst: str, target_is_directory: bool = False) -> None:
        take(dst)
        raise FileExistsError(errno.EEXIST, "File exists", str(dst))

    def mkdir(path: str, mode: int = 0o777, **kwargs: object) -> None:
        if os.path.basename(str(path)) == name:
            take(path)
            raise FileExistsError(errno.EEXIST, "File exists", str(path))
        real_mkdir(path, mode, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "symlink", symlink)
    monkeypatch.setattr(os, "mkdir", mkdir)
    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr(os, "rename", rename)


# What each landing raises when nothing maps it: the other policies.
_UNMAPPED = {
    "file": PermissionError,
    "hard": PermissionError,
    "sym": FileExistsError,
    "dir": FileExistsError,
}


@pytest.mark.parametrize(
    "kind",
    ["file", "hard", pytest.param("sym", marks=_POSIX_SYMLINKS), "dir"],
)
@pytest.mark.parametrize(
    "overwrite",
    [OverwritePolicy.ERROR, OverwritePolicy.SKIP, OverwritePolicy.REPLACE],
)
def test_landing_on_a_name_taken_after_the_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    overwrite: OverwritePolicy,
) -> None:
    """Another writer takes ``b.txt`` between the existence check and the landing.
    Under ERROR that is the clash the check reports, for every member kind, and under
    SKIP the member is skipped as the check would skip it; REPLACE does not handle it,
    and the landing's own error goes out as it is. (RENAME is
    ``test_a_landing_under_rename_takes_the_next_free_name``'s.)"""
    dest = tmp_path / "out"
    _another_writer_takes(monkeypatch, "b.txt")
    second: tuple[str, str, bytes | str | None] = {
        "file": ("file", "b.txt", b"ours"),
        "hard": ("hard", "b.txt", "a.txt"),
        "sym": ("sym", "b.txt", "a.txt"),
        "dir": ("dir", "b.txt", None),
    }[kind]
    archive = _tar([("file", "a.txt", b"first"), second])
    if overwrite is OverwritePolicy.SKIP:
        report = open_and_extract(io.BytesIO(archive), dest, overwrite=overwrite)
        assert [(r.status, r.path) for r in report.results] == [
            (ExtractionStatus.EXTRACTED, dest / "a.txt"),
            (ExtractionStatus.NOT_OVERWRITTEN, None),
        ]
    else:
        raised = (
            ExtractionError if overwrite is OverwritePolicy.ERROR else _UNMAPPED[kind]
        )
        with pytest.raises(raised) as excinfo:
            open_and_extract(io.BytesIO(archive), dest, overwrite=overwrite)
        if raised is ExtractionError:
            assert "Destination already exists" in str(excinfo.value)
    assert (dest / "b.txt").read_bytes() == _OTHER_WRITER
    assert _tree(dest) == ["a.txt", "b.txt"]


def _another_writer_takes_before_the_landing(
    monkeypatch: pytest.MonkeyPatch, *names: str
) -> None:
    """Another writer creates each of ``names`` just before the landing call, which
    then runs for real: unlike ``_another_writer_takes``, ``os.replace`` is not
    patched, so on POSIX it would replace the other writer's file without a word."""
    real_link = os.link
    real_rename = os.rename
    real_replace = os.replace

    def take_first(real: Callable[..., None]) -> Callable[..., None]:
        def call(src: str, dst: str, **kwargs: object) -> None:
            if os.path.basename(str(dst)) in names:
                Path(dst).write_bytes(_OTHER_WRITER)
            real(src, dst, **kwargs)

        return call

    monkeypatch.setattr(os, "link", take_first(real_link))
    monkeypatch.setattr(os, "rename", take_first(real_rename))
    monkeypatch.setattr(os, "replace", take_first(real_replace))


_SECOND = {
    "file": ("file", "b.txt", b"ours"),
    "hard": ("hard", "b.txt", "a.txt"),
}


@pytest.mark.parametrize("kind", ["file", "hard"])
@pytest.mark.parametrize("overwrite", [OverwritePolicy.ERROR, OverwritePolicy.SKIP])
def test_a_landing_never_replaces_another_writers_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    overwrite: OverwritePolicy,
) -> None:
    """Under ERROR and SKIP a FILE or HARDLINK lands only on a free name, so a file
    another writer put there after the existence check is the clash, or a skip, on
    POSIX too, where a rename would replace it."""
    dest = tmp_path / "out"
    _another_writer_takes_before_the_landing(monkeypatch, "b.txt")
    archive = _tar([("file", "a.txt", b"first"), _SECOND[kind]])
    if overwrite is OverwritePolicy.ERROR:
        with pytest.raises(ExtractionError, match="Destination already exists"):
            open_and_extract(io.BytesIO(archive), dest, overwrite=overwrite)
    else:
        report = open_and_extract(io.BytesIO(archive), dest, overwrite=overwrite)
        assert report.results[1].status is ExtractionStatus.NOT_OVERWRITTEN
    assert (dest / "b.txt").read_bytes() == _OTHER_WRITER
    assert _tree(dest) == ["a.txt", "b.txt"]


@pytest.mark.parametrize("kind", [pytest.param("sym", marks=_POSIX_SYMLINKS), "dir"])
@pytest.mark.parametrize("window", ["before_prepare", "at_creation"])
def test_a_symlink_or_folder_under_rename_never_removes_another_writers_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, window: str
) -> None:
    """A SYMLINK or DIRECTORY is created at its final name, so under RENAME a name
    another writer takes after collision resolution fails the member as the ERROR
    clash, whether the entry appears before the policy check or at the creation call.
    The other writer's file is never removed."""
    dest = tmp_path / "out"
    if window == "before_prepare":
        prepare = extraction.ExtractionCoordinator._prepare_destination

        def take_then_prepare(
            self: extraction.ExtractionCoordinator,
            member: ArchiveMember,
            dest_path: Path,
            **kwargs: bool,
        ) -> bool:
            if dest_path.name == "b.txt":
                dest_path.write_bytes(_OTHER_WRITER)
            return prepare(self, member, dest_path, **kwargs)

        monkeypatch.setattr(
            extraction.ExtractionCoordinator, "_prepare_destination", take_then_prepare
        )
    else:
        _another_writer_takes(monkeypatch, "b.txt")
    second: tuple[str, str, str | None] = (
        ("sym", "b.txt", "a.txt") if kind == "sym" else ("dir", "b.txt", None)
    )
    archive = _tar([("file", "a.txt", b"first"), second])
    with pytest.raises(ExtractionError, match="Destination already exists"):
        open_and_extract(io.BytesIO(archive), dest, overwrite=OverwritePolicy.RENAME)
    assert (dest / "b.txt").read_bytes() == _OTHER_WRITER
    assert _tree(dest) == ["a.txt", "b.txt"]


@pytest.mark.parametrize("taken", [("h1",), ("h1", "h2"), ("h1", "h2", "h3")])
def test_an_orphan_link_skipped_at_the_landing_hands_its_content_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, taken: tuple[str, ...]
) -> None:
    """The second pass reads an excluded source into its first link's temp file. When
    another writer takes that link's name before it lands, under SKIP, the link is
    skipped and the file it read goes to the next link, rather than the spent stream
    (which wrote an empty file)."""
    dest = tmp_path / "out"
    _another_writer_takes_before_the_landing(monkeypatch, *taken)
    archive = _tar(
        [
            ("file", "s", b"data"),
            ("hard", "h1", "s"),
            ("hard", "h2", "s"),
            ("hard", "h3", "s"),
        ]
    )
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        members=["h1", "h2", "h3"],
        overwrite=OverwritePolicy.SKIP,
    )
    statuses = {r.member.name: r.status for r in report.results}
    for name in ("h1", "h2", "h3"):
        if name in taken:
            assert statuses[name] is ExtractionStatus.NOT_OVERWRITTEN
            assert (dest / name).read_bytes() == _OTHER_WRITER
        else:
            assert statuses[name] is ExtractionStatus.EXTRACTED
            assert (dest / name).read_bytes() == b"data"
    if not taken[1:]:
        assert os.path.samefile(dest / "h2", dest / "h3")
    assert _tree(dest) == ["h1", "h2", "h3"]


@pytest.mark.parametrize("kind", ["file", "hard"])
@pytest.mark.parametrize("streaming", [False, True])
def test_a_landing_under_rename_takes_the_next_free_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, streaming: bool
) -> None:
    """Under RENAME a FILE or HARDLINK whose free name another writer takes first lands
    on the next free name, numbered from the name the member asked for, and the result
    reports where it went."""
    dest = tmp_path / "out"
    _another_writer_takes_before_the_landing(monkeypatch, "b.txt", "b (1).txt")
    archive = _tar([("file", "a.txt", b"first"), _SECOND[kind]])
    report = open_and_extract(
        io.BytesIO(archive), dest, streaming=streaming, overwrite=OverwritePolicy.RENAME
    )
    result = report.results[1]
    assert (result.status, result.requested_path, result.path) == (
        ExtractionStatus.EXTRACTED,
        dest / "b.txt",
        dest / "b (2).txt",
    )
    assert result.collided_with is None
    assert (dest / "b.txt").read_bytes() == _OTHER_WRITER
    assert (dest / "b (1).txt").read_bytes() == _OTHER_WRITER
    assert (dest / "b (2).txt").read_bytes() == (
        b"ours" if kind == "file" else b"first"
    )
    if kind == "hard":
        assert os.path.samefile(dest / "a.txt", dest / "b (2).txt")
    assert _tree(dest) == ["a.txt", "b (1).txt", "b (2).txt", "b.txt"]


def test_a_renamed_member_landing_on_a_taken_name_goes_on_counting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member already given ``b (1).txt`` by a collision that finds it taken at the
    landing takes ``b (2).txt``, not ``b (1) (1).txt``."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "b.txt").write_bytes(b"callers")
    _another_writer_takes_before_the_landing(monkeypatch, "b (1).txt")
    report = open_and_extract(
        io.BytesIO(_tar([("file", "b.txt", b"ours")])),
        dest,
        overwrite=OverwritePolicy.RENAME,
    )
    assert report.results[0].path == dest / "b (2).txt"
    assert (dest / "b (2).txt").read_bytes() == b"ours"
    assert _tree(dest) == ["b (1).txt", "b (2).txt", "b.txt"]


def test_a_rename_landing_gives_up_after_its_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another writer that takes every name first fails the member after
    ``_LANDING_ATTEMPTS`` names, rather than holding the extraction forever."""
    monkeypatch.setattr(extraction, "_LANDING_ATTEMPTS", 3)
    _another_writer_takes_before_the_landing(
        monkeypatch, "b.txt", "b (1).txt", "b (2).txt"
    )
    dest = tmp_path / "out"
    with pytest.raises(ExtractionError, match="No free name found"):
        open_and_extract(
            io.BytesIO(_tar([("file", "b.txt", b"ours")])),
            dest,
            overwrite=OverwritePolicy.RENAME,
        )
    assert _tree(dest) == ["b (1).txt", "b (2).txt", "b.txt"]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows lands with os.rename")
def test_a_filesystem_without_hard_links_lands_with_a_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where ``link`` fails for another reason than a taken name (FAT, some network
    mounts: ``EPERM``), the landing falls back to the rename and the member is
    written."""
    real_link = os.link

    def link(src: str, dst: str, **kwargs: object) -> None:
        if os.path.basename(str(dst)) == "b.txt":
            raise PermissionError(errno.EPERM, "Operation not permitted", str(dst))
        real_link(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", link)
    dest = tmp_path / "out"
    archive = _tar([("file", "a.txt", b"first"), ("file", "b.txt", b"ours")])
    open_and_extract(io.BytesIO(archive), dest)
    assert (dest / "b.txt").read_bytes() == b"ours"
    assert _tree(dest) == ["a.txt", "b.txt"]


@_POSIX_SYMLINKS
def test_a_symlink_landing_on_a_parked_name_taken_again_is_a_clash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlink removes the parked copy of its name before it lands, so a name taken
    after that is another writer's, as for a free name."""

    def symlink(src: str, dst: str, target_is_directory: bool = False) -> None:
        Path(dst).write_bytes(_OTHER_WRITER)
        raise FileExistsError(errno.EEXIST, "File exists", str(dst))

    monkeypatch.setattr(os, "symlink", symlink)
    archive = _tar([("file", "a.txt", b"first"), ("sym", "a.txt", "x")])
    with pytest.raises(ExtractionError, match="Destination already exists"):
        open_and_extract(
            io.BytesIO(archive),
            tmp_path / "out",
            streaming=True,
            overwrite=OverwritePolicy.ERROR,
        )


def test_a_refused_landing_on_a_parked_copy_is_not_a_clash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A streaming pass parks the earlier ``a.txt`` and the later one replaces it under
    any policy. A rename refused there is not the caller's entry in the way, so ERROR
    does not report it as one: the refusal goes out as it is. (The first ``a.txt``
    lands on a free name, which under ERROR is not a rename; the second is.)"""
    real_replace = os.replace
    landings = 0

    def replace(src: str, dst: str) -> None:
        nonlocal landings
        if os.path.basename(str(dst)) == "a.txt":
            landings += 1
            raise PermissionError(errno.EACCES, "Access is denied", str(dst))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    archive = _tar([("file", "a.txt", b"first"), ("file", "a.txt", b"second")])
    with pytest.raises(PermissionError):
        open_and_extract(
            io.BytesIO(archive),
            tmp_path / "out",
            streaming=True,
            overwrite=OverwritePolicy.ERROR,
        )
    assert landings == 1


# --- A hard link onto its source's name under another spelling ----------------------


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_a_hard_link_onto_its_source_in_another_case_keeps_the_first_spelling(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool
) -> None:
    """``hard A -> a`` lands on ``a``'s own entry where the disk makes the two one, so
    the result names ``a``, as the disk does, under every policy. On Windows the disk
    kept ``a`` while the result named ``A`` (Windows report, finding 7)."""
    dest = tmp_path / "out"
    dest.mkdir()
    if case_sensitive(dest):
        pytest.skip("needs a case-insensitive filesystem, where a and A are one entry")
    report = open_and_extract(
        io.BytesIO(_tar([("file", "a", b"x"), ("hard", "A", "a")])),
        dest,
        streaming=streaming,
        overwrite=OverwritePolicy.REPLACE,
        policy=policy,
    )
    link = report.results[1]
    assert link.status is ExtractionStatus.EXTRACTED
    assert link.path is not None
    assert link.path.name == "a"
    assert os.listdir(dest) == ["a"]
    assert (dest / "a").read_bytes() == b"x"


def test_a_directory_link_replacing_a_file_lands_by_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the Windows route, a directory link under REPLACE over the caller's file
    ``a``: ``os.replace`` cannot move a directory link onto a name there, so the file
    is removed once the link is made, and the link renamed into place."""
    calls = _record_symlinks(monkeypatch)
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "a").write_bytes(b"caller")
    report = open_and_extract(
        io.BytesIO(_tar([("dir", "d", None), ("sym", "a", "d")])),
        dest,
        overwrite=OverwritePolicy.REPLACE,
    )
    assert [r.status for r in report] == [ExtractionStatus.EXTRACTED] * 2
    assert os.readlink(dest / "a") == "d"
    assert [(target, kind) for target, _name, kind in calls] == [("d", True)]
    assert sorted(os.listdir(dest)) == ["a", "d"]


def test_a_directory_link_whose_rename_fails_marks_the_file_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same route, with the rename into place failing: the file ``README`` the
    link replaces was removed first, so its member stops reporting EXTRACTED, and the
    temporary link is not left behind."""
    _record_symlinks(monkeypatch)
    real_rename = os.rename

    def rename(src: str, dst: str) -> None:
        if os.path.basename(str(dst)) == "README":
            raise PermissionError(errno.EACCES, "Access is denied", str(dst))
        real_rename(src, dst)

    monkeypatch.setattr(os, "rename", rename)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(
            _tar([("file", "README", b"A"), ("dir", "d", None), ("sym", "readme", "d")])
        ),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    first, directory, link = report.results
    assert link.status is ExtractionStatus.FAILED
    assert directory.status is ExtractionStatus.EXTRACTED
    assert first.status is ExtractionStatus.OVERWRITTEN
    assert first.path is None
    assert sorted(os.listdir(dest)) == ["d"]


def test_a_symlink_the_platform_refuses_keeps_a_directory_link_it_would_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows without the symlink privilege: the caller's directory link ``a -> d``,
    then ``sym a -> e`` under REPLACE. The old link stays until the new one is made,
    so a creation that fails leaves it."""
    dest = tmp_path / "out"
    (dest / "d").mkdir(parents=True)
    os.symlink("d", dest / "a")
    monkeypatch.setattr(
        extraction,
        "_is_windows_directory_link",
        lambda path, st: stat.S_ISLNK(st.st_mode),
    )

    def no_symlinks(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(errno.EPERM, "A required privilege is not held")

    monkeypatch.setattr(os, "symlink", no_symlinks)
    report = open_and_extract(
        io.BytesIO(_tar([("sym", "a", "e")])),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    assert [r.status for r in report] == [ExtractionStatus.FAILED]
    assert os.readlink(dest / "a") == "d"


def test_a_link_refused_after_landing_puts_back_the_symlink_it_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows the check before landing cannot follow the old symlink as the new
    link: the caller's ``current -> stable``, then ``sym current -> current`` under
    REPLACE, is refused only once it has landed. The symlink it replaced is put back."""
    monkeypatch.setattr(extraction, "_WINDOWS", True)
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "stable").write_bytes(b"x")
    os.symlink("stable", dest / "current")
    report = open_and_extract(
        io.BytesIO(_tar([("sym", "current", "current")])),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    assert [r.status for r in report] == [ExtractionStatus.BLOCKED]
    assert os.readlink(dest / "current") == "stable"
    assert sorted(os.listdir(dest)) == ["current", "stable"]


def test_a_file_link_replacing_a_directory_link_lands_by_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the Windows route, the caller's directory link ``a -> d``, then
    ``sym a -> f`` (a file link) under REPLACE: Windows will not move anything over a
    directory link, so the old link is removed once the new one is made, and the new
    one renamed into place."""
    _record_symlinks(monkeypatch)
    monkeypatch.setattr(
        extraction,
        "_is_windows_directory_link",
        lambda path, st: stat.S_ISLNK(st.st_mode),
    )
    real_replace = os.replace

    def replace(src: str, dst: str) -> None:
        if os.path.islink(dst):
            raise PermissionError(errno.EACCES, "Access is denied", str(dst))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    dest = tmp_path / "out"
    (dest / "d").mkdir(parents=True)
    (dest / "f").write_bytes(b"x")
    os.symlink("d", dest / "a")
    report = open_and_extract(
        io.BytesIO(_tar([("sym", "a", "f")])),
        dest,
        overwrite=OverwritePolicy.REPLACE,
    )
    assert [r.status for r in report] == [ExtractionStatus.EXTRACTED]
    assert os.readlink(dest / "a") == "f"
    assert sorted(os.listdir(dest)) == ["a", "d", "f"]


@pytest.mark.parametrize("fails", [False, True], ids=["lands", "fails"])
@pytest.mark.parametrize("kind", ["file", "hard"])
def test_a_directory_link_goes_only_once_the_new_entry_is_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, fails: bool
) -> None:
    """On the Windows route, the caller's directory link ``a -> d``, then a file or a
    hard link ``a`` under REPLACE. The old link was removed before the new entry was
    read, so a member that failed its CRC left nothing at the name."""
    monkeypatch.setattr(
        extraction,
        "_is_windows_directory_link",
        lambda path, st: stat.S_ISLNK(st.st_mode),
    )
    real_replace = os.replace

    def replace(src: str, dst: str) -> None:
        if os.path.islink(dst):
            raise PermissionError(errno.EACCES, "Access is denied", str(dst))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    dest = tmp_path / "out"
    (dest / "d").mkdir(parents=True)
    os.symlink("d", dest / "a")
    if kind == "file":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a", b"PAYLOAD")
        blob = buf.getvalue()
        if fails:
            blob = blob.replace(b"PAYLOAD", b"PAYLOAX", 1)
    else:
        blob = _tar([("file", "f", b"PAYLOAD"), ("hard", "a", "f")])
        if fails:

            def no_space(*_args: object, **_kwargs: object) -> None:
                raise OSError(errno.ENOSPC, "No space left on device")

            monkeypatch.setattr(os, "link", no_space)
    report = open_and_extract(
        io.BytesIO(blob),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    names = ["a", "d"] if kind == "file" else ["a", "d", "f"]
    assert sorted(os.listdir(dest)) == names
    if fails:
        assert report.results[-1].status is ExtractionStatus.FAILED
        assert os.readlink(dest / "a") == "d"
    else:
        assert report.results[-1].status is ExtractionStatus.EXTRACTED
        assert not (dest / "a").is_symlink()
        assert (dest / "a").read_bytes() == b"PAYLOAD"
    assert os.listdir(dest / "d") == []


def test_a_refused_move_onto_a_free_name_keeps_its_own_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``PermissionError`` from the landing's move asks whether a Windows directory link
    is in the way. With nothing at the name, that question fails with "not found",
    which must not replace the refusal."""

    def refuse(src: str, dst: str) -> None:
        raise PermissionError(errno.EACCES, "Access is denied", str(dst))

    monkeypatch.setattr(os, "replace", refuse)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar([("file", "a", b"x")])),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    (result,) = report.results
    assert result.status is ExtractionStatus.FAILED
    assert result.error is not None
    cause = result.error.__cause__ or result.error
    assert isinstance(cause, PermissionError)
    assert os.listdir(dest) == []


def test_a_symlink_that_cannot_be_put_back_is_reported_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The caller's ``current -> stable``, then ``sym current -> current`` refused once
    it has landed (Windows), with the put-back of ``current`` failing: the link is
    gone, and the run says so."""
    monkeypatch.setattr(extraction, "_WINDOWS", True)
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "stable").write_bytes(b"x")
    os.symlink("stable", dest / "current")
    real_symlink = os.symlink

    def symlink(src: str, dst: str, target_is_directory: bool = False) -> None:
        if os.path.basename(dst) == "current":
            raise PermissionError(errno.EPERM, "A required privilege is not held")
        real_symlink(src, dst)

    monkeypatch.setattr(os, "symlink", symlink)
    with caplog.at_level("WARNING"):
        report = open_and_extract(
            io.BytesIO(_tar([("sym", "current", "current")])),
            dest,
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
        )
    assert [r.status for r in report] == [ExtractionStatus.BLOCKED]
    assert sorted(os.listdir(dest)) == ["stable"]
    shown = repr(str(dest / "current"))
    expected = f"Could not put back symlink {shown}: [Errno 1] A required privilege"
    assert [r.getMessage() for r in caplog.records if "put back" in r.getMessage()] == [
        f"{expected} is not held"
    ]


def test_a_recorded_path_is_matched_by_spelling_in_one_lookup() -> None:
    """A Windows path finds ``a`` as ``A``; the recorded spelling tells them apart, in
    one lookup however many names the source has (else n case-variant links cost n²)."""
    eq_calls = 0

    class Counted(PureWindowsPath):
        def __eq__(self, other: object) -> bool:
            nonlocal eq_calls
            eq_calls += 1
            return super().__eq__(other)

        __hash__ = PureWindowsPath.__hash__

    recorded = {Counted(f"l{i}"): f"l{i}" for i in range(10_000)}
    recorded[Counted("a")] = "a"
    eq_calls = 0
    assert extraction._recorded_as_spelled(Counted("a"), recorded)  # type: ignore[arg-type]
    assert not extraction._recorded_as_spelled(Counted("A"), recorded)  # type: ignore[arg-type]
    assert not extraction._recorded_as_spelled(Counted("b"), recorded)  # type: ignore[arg-type]
    assert eq_calls <= 6
