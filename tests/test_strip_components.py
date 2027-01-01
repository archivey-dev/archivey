"""``archivey.paths.strip_components`` and ``extract --strip-components``."""

from __future__ import annotations

import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

from archivey import open_archive
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_POLICY, EXIT_USAGE
from archivey.cli.main import main
from archivey.exceptions import ArchiveyUsageError
from archivey.paths import strip_components
from archivey.types import ArchiveMember, MemberType


def _names(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


def _tar(path: Path, *entries: tuple[str, bytes | None]) -> Path:
    """A TAR of ``entries``: a file's name and data, or a folder's name and ``None``."""
    with tarfile.open(path, "w:gz") as archive:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                archive.addfile(info)
            else:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    return path


def _zip(path: Path, *names: str) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(name, name)
    return path


_PROJECT = (("proj/", None), ("proj/a.txt", b"a"), ("proj/src/b.py", b"b"))


@pytest.mark.parametrize(
    ("name", "n", "expected"),
    [
        ("proj/a.txt", 0, "proj/a.txt"),
        ("proj/a.txt", 1, "a.txt"),
        ("proj/src/", 1, "src/"),
        ("proj/src/b.py", 2, "b.py"),
        ("proj//b.py", 1, "b.py"),
        ("/proj/a.txt", 1, "a.txt"),
        ("../proj/a.txt", 1, "proj/a.txt"),
        ("proj/", 1, None),
        ("a.txt", 1, None),
        ("/a.txt", 1, None),
        ("proj/a.txt", 5, None),
    ],
)
def test_the_name_that_is_left(name: str, n: int, expected: str | None) -> None:
    kind = MemberType.DIRECTORY if name.endswith("/") else MemberType.FILE
    left = strip_components(n)(ArchiveMember(name=name, type=kind))
    assert (left and left.name) == expected


def test_a_leading_dot_folder_is_not_counted(tmp_path: Path) -> None:
    """``tar -C build -cf x.tar .`` stores ``./proj/a.txt``. GNU tar counts the ``.``;
    here the count goes by the name that the listing shows, which has none."""
    path = _tar(tmp_path / "dot.tar.gz", ("./proj/", None), ("./proj/a.txt", b"a"))
    with open_archive(path) as archive:
        archive.extract_all(tmp_path / "out", filter=strip_components(1))
    assert _names(tmp_path / "out") == ["a.txt"]


@pytest.mark.parametrize("n", [-1, None, True, 1.0, "1"])
def test_a_bad_count_is_refused_at_once(n: object) -> None:
    with pytest.raises(ArchiveyUsageError, match="strip_components"):
        strip_components(n)  # type: ignore[arg-type]


@pytest.mark.parametrize("streaming", [False, True])
def test_links_follow_the_files(tmp_path: Path, streaming: bool) -> None:
    path = tmp_path / "links.tar"
    with tarfile.open(path, "w") as archive:
        info = tarfile.TarInfo("proj/a.txt")
        info.size = 1
        archive.addfile(info, io.BytesIO(b"a"))
        for name, kind, target in [
            ("proj/hard", tarfile.LNKTYPE, "proj/a.txt"),
            ("proj/sub/soft", tarfile.SYMTYPE, "../a.txt"),
        ]:
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, target
            archive.addfile(info)
    out = tmp_path / "out"
    with open_archive(path, streaming=streaming) as archive:
        archive.extract_all(out, filter=strip_components(1))
    assert _names(out) == ["a.txt", "hard", "sub", "sub/soft"]
    assert (out / "hard").samefile(out / "a.txt")
    assert (out / "sub/soft").read_bytes() == b"a"


def test_what_is_left_is_checked_like_any_name(tmp_path: Path) -> None:
    """Dropping a folder can turn a safe name or link into one that leaves."""
    path = tmp_path / "x.tar"
    with tarfile.open(path, "w") as archive:
        archive.addfile(tarfile.TarInfo("proj/../../up.txt"))
        info = tarfile.TarInfo("proj/out")
        info.type, info.linkname = tarfile.SYMTYPE, "../secret"
        archive.addfile(info)
    out = tmp_path / "out"
    with open_archive(path) as archive:
        report = archive.extract_all(
            out, filter=strip_components(1), on_problem="continue"
        )
    assert [r.status.value for r in report] == ["blocked", "blocked"]
    assert not (tmp_path / "up.txt").exists()


def test_extract_into_a_named_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _tar(tmp_path / "p.tar.gz", *_PROJECT)
    assert main(["x", "p.tar.gz", "--strip-components", "1", "-d", "out"]) == EXIT_OK
    assert _names(tmp_path / "out") == ["a.txt", "src", "src/b.py"]


@pytest.mark.parametrize("kind", ["tar.gz", "zip"])
def test_extract_without_a_destination_does_not_scatter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The folder that would have kept the files together is gone, so they get one named
    after the archive, with an index and without."""
    monkeypatch.chdir(tmp_path)
    if kind == "zip":
        _zip(tmp_path / "p.zip", "proj/a.txt", "proj/src/b.py")
    else:
        _tar(tmp_path / "p.tar.gz", *_PROJECT)
    assert main(["x", f"p.{kind}", "--strip-components=1"]) == EXIT_OK
    assert _names(tmp_path) == sorted(
        [f"p.{kind}", "p", "p/a.txt", "p/src", "p/src/b.py"]
    )


@pytest.mark.parametrize("kind", ["tar.gz", "zip"])
def test_one_folder_that_is_left_goes_to_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.chdir(tmp_path)
    if kind == "zip":
        _zip(tmp_path / "p.zip", "proj/src/a", "proj/src/b")
    else:
        _tar(tmp_path / "p.tar.gz", ("proj/src/a", b"a"), ("proj/src/b", b"b"))
    assert main(["x", f"p.{kind}", "--strip-components", "1"]) == EXIT_OK
    assert _names(tmp_path) == sorted([f"p.{kind}", "src", "src/a", "src/b"])


def test_patterns_match_the_stored_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _tar(tmp_path / "p.tar.gz", *_PROJECT)
    argv = ["x", "p.tar.gz", "proj/src", "--strip-components", "1", "-d", "out"]
    assert main(argv) == EXIT_OK
    assert _names(tmp_path / "out") == ["src", "src/b.py"]


def test_a_file_with_nothing_left_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _tar(tmp_path / "p.tar.gz", *_PROJECT, ("README", b"r"))
    argv = ["x", "p.tar.gz", "--strip-components", "1", "-d", "out", "--json"]
    assert main(argv) == EXIT_OK
    captured = capsys.readouterr()
    # README, not the folder the option is there to drop.
    assert "skipped 1 member(s) with no name left" in captured.err
    records = [json.loads(line) for line in captured.out.splitlines()]
    assert [Path(r["path"]).as_posix() for r in records[:-1]] == [
        "out/a.txt",
        "out/src/b.py",
    ]


@pytest.mark.parametrize("dest", [[], ["-d", "out"]])
def test_nothing_left_at_all_fails_and_makes_no_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dest: list[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _tar(tmp_path / "p.tar.gz", *_PROJECT)
    assert main(["x", "p.tar.gz", "--strip-components", "3", *dest]) == EXIT_FAIL
    assert "--strip-components 3 leaves nothing to extract" in capsys.readouterr().err
    assert _names(tmp_path) == ["p.tar.gz"]


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]], ids=["real", "dry-run"])
def test_nothing_left_at_all_still_ends_the_json_with_a_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: list[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _zip(tmp_path / "p.zip", "file.txt")
    argv = ["x", "p.zip", "--strip-components", "1", "--json", "-d", "out", *dry_run]
    assert main(argv) == EXIT_FAIL
    (record,) = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    summary = record["summary"]
    assert (summary["ok"], summary["dest"]) == (False, "out")
    counts = ("extracted", "renamed", "skipped", "blocked", "failed")
    assert [summary[key] for key in counts] == [0] * 5


def test_a_count_far_past_the_depth_ends_at_once() -> None:
    """The work is bounded by the path, not by the count: this one would never end."""
    member = ArchiveMember(name="folder/file.txt", type=MemberType.FILE)
    assert strip_components(10**18)(member) is None


def test_a_dry_run_shows_the_new_places(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _tar(tmp_path / "p.tar.gz", *_PROJECT)
    argv = ["x", "p.tar.gz", "--strip-components", "1", "--dry-run", "--json"]
    assert main(argv) == EXIT_OK
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [Path(r["path"]).as_posix() for r in records[:-1]] == [
        "p/a.txt",
        "p/src/b.py",
    ]
    assert _names(tmp_path) == ["p.tar.gz"]


def test_two_folders_that_merge_follow_the_overwrite_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _zip(tmp_path / "p.zip", "a/x.txt", "b/x.txt")
    assert main(["x", "p.zip", "--strip-components", "1", "-d", "out"]) == EXIT_OK
    assert _names(tmp_path / "out") == ["x (1).txt", "x.txt"]


def test_a_refused_member_still_exits_with_the_policy_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _tar(tmp_path / "p.tar.gz", ("p/../../up", b""), ("p/ok", b""))
    argv = ["x", "p.tar.gz", "--strip-components", "1", "-d", "out"]
    assert main(argv) == EXIT_POLICY
    assert _names(tmp_path / "out") == ["ok"]


@pytest.mark.parametrize("value", ["-1", "x", "1.5", ""])
def test_a_bad_number_is_a_usage_error(
    value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["x", "a.zip", f"--strip-components={value}"]) == EXIT_USAGE
    assert "is not a number of folders" in capsys.readouterr().err
