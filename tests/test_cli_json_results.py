"""``extract --json`` and ``test --json``, and ``-`` for stdin in every command."""

from __future__ import annotations

import dataclasses
import errno
import gzip
import io
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import IO, Any

import pytest

from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_POLICY
from archivey.cli.main import main
from archivey.exceptions import ArchiveyUsageError, CorruptionError
from archivey.internal.base_reader import BaseArchiveReader
from archivey.types import ExtractionResult


def _run(*argv: str) -> tuple[int, list[dict[str, Any]], dict[str, Any] | None]:
    """The exit code, the member objects and the summary."""
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), out=out, err=err)
    records = [json.loads(line) for line in out.getvalue().splitlines()]
    if not records:
        return code, [], None
    (summary,) = (r for r in records if "summary" in r)
    assert records[-1] is summary
    assert list(summary) == ["summary"]
    return code, records[:-1], summary["summary"]


def _redirected(*argv: str, stdin: IO[bytes]) -> subprocess.CompletedProcess[bytes]:
    """Run ``archivey`` with an open file as its stdin, which can seek."""
    return subprocess.run(
        [sys.executable, "-m", "archivey", *argv],
        stdin=stdin,
        capture_output=True,
        check=False,
    )


def _piped(*argv: str, stdin: Path, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    """Run with ``stdin``'s bytes on a real pipe."""
    return subprocess.run(
        [sys.executable, "-m", "archivey", *argv],
        input=stdin.read_bytes(),
        capture_output=True,
        cwd=cwd,
        check=False,
    )


@pytest.fixture
def cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return work


@pytest.fixture
def two_tops(tmp_path: Path) -> Path:
    path = tmp_path / "two.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("a.txt", b"one")
        zf.writestr("sub/", b"")
        zf.writestr("../evil.txt", b"no")
    return path


@pytest.fixture
def one_top(tmp_path: Path) -> Path:
    path = tmp_path / "one.tar.gz"
    with tarfile.open(path, "w:gz") as tf:
        for name in ("top/a.txt", "top/b.txt"):
            info = tarfile.TarInfo(name)
            info.size = 3
            tf.addfile(info, io.BytesIO(b"abc"))
    return path


def _damage_first(path: Path) -> Path:
    raw = path.read_bytes()
    path.write_bytes(raw.replace(b"one", b"0ne", 1))
    return path


def test_extract_json_says_what_happened_to_each_member(
    cwd: Path, two_tops: Path
) -> None:
    code, members, summary = _run("extract", "--json", str(two_tops))
    assert code == EXIT_POLICY
    status = {m["name"]: (m["status"], m["path"]) for m in members}
    assert status == {
        "a.txt": ("extracted", str(Path("two/a.txt"))),
        "sub/": ("extracted", str(Path("two/sub"))),
        "../evil.txt": ("blocked", None),
    }
    assert members[-1]["error"]["type"] == "FilterRejectionError"
    assert summary is not None
    assert (summary["ok"], summary["dest"]) == (False, "two")
    assert (summary["extracted"], summary["blocked"], summary["failed"]) == (2, 1, 0)


def test_every_public_result_field_is_a_key(cwd: Path, two_tops: Path) -> None:
    _, members, _ = _run("extract", "--json", str(two_tops))
    fields = {f.name for f in dataclasses.fields(ExtractionResult)} - {"member"}
    listed = io.StringIO()
    main(["list", "--json", str(two_tops)], out=listed, err=io.StringIO())
    of_member = json.loads(listed.getvalue().splitlines()[0]).keys()
    assert members[0].keys() == of_member | fields


def test_the_paths_are_those_after_the_move_out_of_the_new_folder(
    cwd: Path, one_top: Path
) -> None:
    code, members, summary = _run("extract", "--json", str(one_top))
    assert code == EXIT_OK
    assert summary is not None and summary["dest"] == "."
    for member in members:
        assert Path(member["path"]).read_bytes() == b"abc"
        assert member["path"] == member["requested_path"]

    # A second run finds the names taken, so its files get others.
    _, members, summary = _run("extract", "--json", str(one_top))
    assert summary is not None and summary["renamed"] == 2
    for member in members:
        assert Path(member["path"]).read_bytes() == b"abc"
        assert member["requested_path"] == str(Path(member["name"]))
        assert member["path"] != member["requested_path"]


def test_a_dry_run_says_where_the_files_would_go(cwd: Path, two_tops: Path) -> None:
    _, members, summary = _run("extract", "--json", "--dry-run", str(two_tops))
    assert members[0]["path"] == str(Path("two/a.txt"))
    assert summary is not None and summary["dry_run"]
    assert list(cwd.iterdir()) == []


@pytest.mark.parametrize(
    ("stored", "mine", "expected"),
    [
        pytest.param(
            ["foo/a (1).txt", "foo/a.txt", "foo/b.txt", "foo/sub/c.txt"],
            ["foo/a.txt", "foo/sub"],
            ["foo/a (1).txt", "foo/a (2).txt", "foo/b.txt", "foo/sub (1)/c.txt"],
            id="taken-names",
        ),
        # ``a`` takes the name ``a (1)``, and the archive's own ``a (1)`` then merges
        # into it.
        pytest.param(
            ["foo/a/x.txt", "foo/a (1)/x.txt"],
            ["foo/a"],
            ["foo/a (1)/x.txt", "foo/a (1)/x (1).txt"],
            id="merge-into-a-renamed-folder",
        ),
    ],
)
def test_a_dry_run_names_the_files_as_the_real_run_does(
    cwd: Path, tmp_path: Path, stored: list[str], mine: list[str], expected: list[str]
) -> None:
    """The archive's one folder merges into the user's own, whose files ``mine`` have
    names it needs."""
    archive = tmp_path / "foo.tar"
    with tarfile.open(archive, "w") as tar:
        for name in stored:
            info = tarfile.TarInfo(name)
            info.size = 3
            tar.addfile(info, io.BytesIO(b"abc"))
    (cwd / "foo").mkdir()
    for name in mine:
        (cwd / name).write_bytes(b"MINE")

    _, dry, dry_summary = _run("extract", "--json", "--dry-run", str(archive))
    _, real, real_summary = _run("extract", "--json", str(archive))
    paths = [member["path"] for member in real]
    assert [member["path"] for member in dry] == paths
    assert paths == [str(Path(p)) for p in expected]
    assert dry_summary is not None and real_summary is not None
    assert dry_summary["renamed"] == real_summary["renamed"] == 2


def test_every_command_gives_a_file_from_stdin_one_name(
    cwd: Path, tmp_path: Path
) -> None:
    """A name that ``list`` shows works as a pattern for ``extract``."""
    source = tmp_path / "plain.gz"
    source.write_bytes(gzip.compress(b"abc", mtime=0))
    for argv in (("list",), ("test",), ("test", "--outer"), ("hash",), ("extract",)):
        with source.open("rb") as stdin:
            done = _redirected(*argv, "--json", "-", stdin=stdin)
        assert json.loads(done.stdout.splitlines()[0])["name"] == "data", argv
    assert (cwd / "data").read_bytes() == b"abc"


def test_a_stopped_extraction_prints_the_summary_alone(
    cwd: Path, two_tops: Path
) -> None:
    code, members, summary = _run("extract", "--json", "--stop-on-error", str(two_tops))
    assert code == EXIT_FAIL
    assert members == []
    assert summary is not None
    assert summary["error"]["type"] == "FilterRejectionError"
    assert summary["failed"] is None


def test_test_json(two_tops: Path) -> None:
    code, members, summary = _run("test", "--json", str(two_tops))
    assert code == EXIT_OK
    assert [m["status"] for m in members] == ["ok", "no_data", "ok"]
    assert summary is not None
    assert (summary["ok"], summary["passed"], summary["failed"]) == (True, 2, 0)


def test_test_json_names_the_damaged_member(two_tops: Path) -> None:
    code, members, summary = _run("test", "--json", str(_damage_first(two_tops)))
    assert code == EXIT_FAIL
    (failed,) = (m for m in members if m["status"] == "failed")
    assert failed["name"] == "a.txt"
    assert failed["error"]["type"] == "CorruptionError"
    assert summary is not None
    assert (summary["ok"], summary["passed"], summary["failed"]) == (False, 1, 1)


@pytest.fixture
def dmg(tmp_path: Path) -> Path:
    """One bit differs in the partition's free space: every file still reads, and the
    checksum of the partition does not match."""
    pytest.importorskip("archivey_dmg")
    fixture = Path(__file__).parent / "fixtures/external/dmg_hdiutil/hfs-UDRO.dmg"
    data = bytearray(fixture.read_bytes())
    data[357532] ^= 0x01
    path = tmp_path / "flipped.dmg"
    path.write_bytes(data)
    return path


def test_test_fails_a_dmg_whose_partition_checksum_fails(dmg: Path) -> None:
    code, members, summary = _run("test", "--json", str(dmg))
    assert code == EXIT_FAIL
    members = [m for m in members if m["status"] != "no_data"]
    assert [m["status"] for m in members] == ["ok"] * 5 + ["failed"] * 5
    assert [m["name"] for m in members[:5]] == [m["name"] for m in members[5:]]
    assert all("CRC-32" in m["error"]["message"] for m in members[5:])
    assert summary is not None
    assert (summary["passed"], summary["failed"], summary["ok"]) == (0, 5, False)

    err = io.StringIO()
    assert main(["test", str(dmg)], out=io.StringIO(), err=err) == EXIT_FAIL
    # One failed check, so one line.
    (line,) = (li for li in err.getvalue().splitlines() if li.startswith("FAIL"))
    assert line.startswith("FAIL 5 members: ")
    assert "0 OK, 5 failed" in err.getvalue()


def test_test_counts_only_the_selected_members_of_a_damaged_dmg(dmg: Path) -> None:
    code, members, summary = _run("test", "--json", str(dmg), "hello.txt")
    assert code == EXIT_FAIL
    assert [(m["name"], m["status"]) for m in members] == [
        ("hello.txt", "ok"),
        ("hello.txt", "failed"),
    ]
    assert summary is not None
    assert (summary["passed"], summary["failed"]) == (0, 1)


def test_test_passes_an_intact_dmg() -> None:
    pytest.importorskip("archivey_dmg")
    fixture = Path(__file__).parent / "fixtures/external/dmg_hdiutil/hfs-UDRO.dmg"
    code, members, summary = _run("test", "--json", str(fixture))
    assert code == EXIT_OK
    assert {m["status"] for m in members} == {"ok", "no_data"}
    assert summary is not None
    assert (summary["passed"], summary["failed"], summary["ok"]) == (5, 0, True)


@pytest.mark.parametrize(
    ("error", "failed", "not_verified"),
    [(ArchiveyUsageError("one pass only"), 0, 5), (CorruptionError("cut"), 5, 0)],
)
def test_test_does_not_pass_members_whose_last_check_did_not_run(
    error: Exception, failed: int, not_verified: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("archivey_dmg")

    def refuse(self: object) -> None:
        raise error

    monkeypatch.setattr(BaseArchiveReader, "verify_all", refuse)
    fixture = Path(__file__).parent / "fixtures/external/dmg_hdiutil/hfs-UDRO.dmg"
    code, _, summary = _run("test", "--json", str(fixture))
    assert code == EXIT_FAIL
    assert summary is not None
    assert (summary["failed"], summary["not_verified"]) == (failed, not_verified)


def test_test_says_that_the_last_checks_run() -> None:
    # The bar has ended by then, and a large image takes a while.
    pytest.importorskip("archivey_dmg")
    pytest.importorskip("tqdm")
    fixture = Path(__file__).parent / "fixtures/external/dmg_hdiutil/hfs-UDRO.dmg"

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    for args, shown in ([], True), (["--hide-progress"], False):
        err = Terminal()
        assert main(["test", *args, str(fixture)], out=io.StringIO(), err=err) == 0
        assert ("cover more than one file" in err.getvalue()) is shown


def test_test_json_of_a_tar_cut_between_members(tmp_path: Path) -> None:
    # No member is to blame, so only the summary can say it.
    path = tmp_path / "cut.tar"
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as tf:
        for name in ("a", "b"):
            info = tarfile.TarInfo(name)
            info.size = 3
            tf.addfile(info, io.BytesIO(b"abc"))
    path.write_bytes(path.read_bytes()[:1024])
    code, members, summary = _run("test", "--json", str(path))
    assert code == EXIT_FAIL
    assert [m["status"] for m in members] == ["ok"]
    assert summary is not None
    assert (summary["ok"], summary["damage_signs"]) == (False, 1)
    assert [d["code"] for d in summary["diagnostics"]] == ["archive_eof_marker_missing"]


def test_test_json_of_a_tar_cut_inside_a_member(tmp_path: Path) -> None:
    path = tmp_path / "cut.tar"
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as tf:
        info = tarfile.TarInfo("a")
        info.size = 5000
        tf.addfile(info, io.BytesIO(b"x" * 5000))
    path.write_bytes(path.read_bytes()[:2000])
    code, members, summary = _run("test", "--json", str(path))
    assert code == EXIT_FAIL
    assert [m["status"] for m in members] == ["failed"]
    assert summary is not None
    assert summary["failed"] == 1
    assert summary["error"]["type"] == "TruncatedError"


@pytest.mark.parametrize("verb", ["extract", "test"])
def test_no_summary_when_no_member_matches(
    cwd: Path, two_tops: Path, verb: str
) -> None:
    assert _run(verb, "--json", str(two_tops), "nope") == (EXIT_FAIL, [], None)


def _tar(path: Path, *names: str) -> Path:
    with tarfile.open(path, "w") as tf:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 3
            tf.addfile(info, io.BytesIO(b"abc"))
    return path


@pytest.mark.parametrize("moved", [False, True])
def test_a_failed_move_out_of_the_new_folder_is_in_the_summary(
    cwd: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    """``foo.tar`` holds ``foo/``, and the move into an existing ``foo/`` is refused, at
    the first file or after one has moved."""
    (cwd / "foo").mkdir()
    archive = _tar(tmp_path / "foo.tar", "foo/a.txt", "foo/b.txt")
    refused = "b.txt" if moved else "a.txt"
    real_rename = Path.rename

    def rename(self: Path, target: str | os.PathLike[str]) -> Path:
        if self.name == refused:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    code, members, summary = _run("extract", "--json", str(archive))
    assert code == EXIT_FAIL
    assert summary is not None
    assert summary["ok"] is False
    assert summary["failed"] == 0
    assert summary["error"]["type"] == "PermissionError"
    assert "Permission denied" in summary["error"]["message"]
    assert summary["dest"] == "foo (1)"
    first = "foo/a.txt" if moved else "foo (1)/foo/a.txt"
    paths = [m["path"] for m in members]
    assert paths == [str(Path(first)), str(Path("foo (1)/foo/b.txt"))]
    assert all(Path(path).read_bytes() == b"abc" for path in paths)


def test_a_collision_that_stops_the_move_is_in_the_summary(
    cwd: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The working directory changed after the check that comes before the move."""
    from archivey.cli import hoist

    (cwd / "foo").mkdir()
    (cwd / "foo" / "a.txt").write_bytes(b"mine")
    monkeypatch.setattr(hoist, "_first_clash", lambda *args: None)
    archive = _tar(tmp_path / "foo.tar", "foo/a.txt")
    code, _, summary = _run("extract", "--json", "--overwrite", "error", str(archive))
    assert code == EXIT_FAIL
    assert summary is not None
    assert summary["error"]["type"] == "FileExistsError"
    assert summary["dest"] == "foo (1)"
    assert (cwd / "foo" / "a.txt").read_bytes() == b"mine"


_AFTER_A_PREFIX = """
import sys
from archivey.cli.main import main

assert sys.stdin.buffer.read(7) == b"header\\n"
code = main(sys.argv[1:])
assert not sys.stdin.buffer.closed
raise SystemExit(code)
"""


@pytest.mark.parametrize("piped", [False, True])
@pytest.mark.parametrize("verb", ["list", "test", "extract", "cat", "hash"])
def test_stdin_after_the_caller_read_its_start(
    cwd: Path, tmp_path: Path, verb: str, piped: bool
) -> None:
    """The caller's buffer holds the archive by then, and the descriptor is at its end."""
    path = tmp_path / "in.bin"
    path.write_bytes(b"header\n" + gzip.compress(b"abc"))
    argv = ["-c", _AFTER_A_PREFIX, verb, "-"]
    with path.open("rb") as source:
        stdin: dict[str, Any] = {"input": source.read()} if piped else {"stdin": source}
        run = subprocess.run(
            [sys.executable, *argv], **stdin, capture_output=True, check=False
        )
    assert run.returncode == EXIT_OK, run.stderr
    if verb == "cat":
        assert run.stdout == b"abc"
    elif verb == "extract":
        assert (cwd / "data").read_bytes() == b"abc"
    elif verb != "test":
        assert b"data" in run.stdout


@pytest.mark.parametrize("verb", ["list", "test", "info"])
def test_a_pipe_on_stdin(cwd: Path, one_top: Path, verb: str) -> None:
    piped = _piped(verb, "-", stdin=one_top, cwd=cwd)
    assert piped.returncode == EXIT_OK, piped.stderr
    if verb != "info":
        named = _run_text(verb, str(one_top))
        assert (piped.stdout + piped.stderr).decode().splitlines() == named


def _run_text(*argv: str) -> list[str]:
    out, err = io.StringIO(), io.StringIO()
    assert main(list(argv), out=out, err=err) == EXIT_OK
    return (out.getvalue() + err.getvalue()).splitlines()


def test_extract_a_pipe_on_stdin(cwd: Path, one_top: Path) -> None:
    piped = _piped("extract", "-", stdin=one_top, cwd=cwd)
    assert piped.returncode == EXIT_OK, piped.stderr
    assert sorted(os.listdir(cwd / "top")) == ["a.txt", "b.txt"]
    assert os.listdir(cwd) == ["top"]


def test_a_new_folder_for_stdin_is_called_stdin(cwd: Path, tmp_path: Path) -> None:
    path = tmp_path / "x.tar"
    with tarfile.open(path, "w") as tf:
        for name in ("a", "b"):
            tf.addfile(tarfile.TarInfo(name))
    piped = _piped("extract", "-", stdin=path, cwd=cwd)
    assert piped.returncode == EXIT_OK, piped.stderr
    assert sorted(os.listdir(cwd / "stdin")) == ["a", "b"]


@pytest.mark.parametrize("redirected", [False, True])
def test_a_compressed_file_on_stdin_gets_a_plain_name(
    cwd: Path, tmp_path: Path, redirected: bool
) -> None:
    path = tmp_path / "x.gz"
    path.write_bytes(gzip.compress(b"abc"))
    if redirected:
        with path.open("rb") as stdin:
            run = _redirected("extract", "-", stdin=stdin)
    else:
        run = _piped("extract", "-", stdin=path, cwd=cwd)
    assert run.returncode == EXIT_OK, run.stderr
    (written,) = cwd.iterdir()
    assert written.name == "data"
    assert written.read_bytes() == b"abc"


@pytest.mark.parametrize("verb", ["list", "test", "info", "extract"])
def test_a_file_redirected_to_stdin_can_seek(
    cwd: Path, two_tops: Path, verb: str
) -> None:
    with two_tops.open("rb") as stdin:
        run = _redirected(verb, "-", *_dest(verb), stdin=stdin)
    expected = EXIT_POLICY if verb == "extract" else EXIT_OK
    assert run.returncode == expected, run.stderr
    if verb == "extract":
        assert (cwd / "out" / "a.txt").read_bytes() == b"one"


def _dest(verb: str) -> list[str]:
    return ["-d", "out"] if verb == "extract" else []


def test_test_outer_of_a_redirected_file(one_top: Path) -> None:
    with one_top.open("rb") as stdin:
        run = _redirected("test", "--outer", "-", stdin=stdin)
    assert run.returncode == EXIT_OK, run.stderr
