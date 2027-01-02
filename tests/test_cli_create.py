"""``archivey create`` and ``archivey convert``."""

from __future__ import annotations

import functools
import gzip
import io
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

import archivey
from archivey import writing
from archivey.cli import create_cmd
from archivey.cli.create_cmd import archive_name, parse_max_size
from archivey.cli.errors import CliError
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_USAGE
from archivey.cli.main import main
from archivey.config import ArchiveyConfig, ExtractionLimits
from archivey.internal.writing import disk
from tests.conftest import requires_zstd


@pytest.fixture
def cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("a/README.md", "b/README.md", "a/skip.log"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(name)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("a/README.md", "a/README.md"),
        ("./a//b/", "a/b"),
        ("/etc/x", "etc/x"),
        ("../../x/y", "x/y"),
        ("a/../b", "b"),
        (".", ""),
        ("..", ""),
        ("/", ""),
    ],
)
def test_archive_name(path: str, name: str) -> None:
    assert archive_name(path) == name


def test_create_keeps_paths_as_typed(cwd: Path) -> None:
    argv = ["create", "x.zip", "a/README.md", "b", "./a/skip.log"]
    assert main(argv) == EXIT_OK
    with zipfile.ZipFile("x.zip") as z:
        assert z.namelist() == ["a/README.md", "b/", "b/README.md", "a/skip.log"]


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX owners")
def test_create_without_owners(cwd: Path) -> None:
    assert main(["create", "o.tar", ".", "--no-owners"]) == EXIT_OK
    with archivey.open_archive("o.tar") as reader:
        assert not any(m.uid or m.uname for m in reader)


def test_create_options(cwd: Path) -> None:
    argv = ["c", "x.tar.gz", "--exclude", "*/*.log", "--level", "max", "."]
    assert main([*argv, "--reproducible"]) == EXIT_OK
    with tarfile.open("x.tar.gz") as tar:
        assert tar.getnames() == ["a", "a/README.md", "b", "b/README.md"]
        assert {i.mtime for i in tar} == {315532800}
    argv = ["create", "y", "--format", "zip", "--compression", "bzip2", "a"]
    assert main([*argv, "--level", "3"]) == EXIT_OK
    with zipfile.ZipFile("y") as z:
        assert z.getinfo("a/README.md").compress_type == zipfile.ZIP_BZIP2


def test_create_exclude_matches_in_every_folder(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in (".git/config", "a/.git/config", "a/c/x.log", "a/c/keep"):
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        Path(name).write_text(name)
    argv = ["create", "x.zip", ".", "--exclude", "*.log", "--exclude", ".git/"]
    assert main(argv) == EXIT_OK
    with zipfile.ZipFile("x.zip") as z:
        files = [n for n in z.namelist() if not n.endswith("/")]
    assert files == ["a/README.md", "a/c/keep", "b/README.md"]
    assert "warning" not in capsys.readouterr().err

    # One with a "/" is a path from the top. One that did nothing is said so.
    argv = ["create", "y.zip", "a", "--exclude", "a/*.log", "--exclude", "c/*.log"]
    assert main(argv) == EXIT_OK
    with zipfile.ZipFile("y.zip") as z:
        assert "a/skip.log" not in z.namelist()
        assert "a/c/x.log" in z.namelist()
    err = capsys.readouterr().err
    assert "--exclude matched nothing: 'c/*.log'" in err
    assert "a/*.log" not in err


def test_create_help_has_no_reading_options(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for verb, shown in (("create", False), ("convert", True)):
        assert main([verb, "--help"]) == EXIT_OK
        out = capsys.readouterr().out
        for option in ("--password", "--salvage", "--probe-content"):
            assert (option in out) is shown, (verb, option)
        assert "--hide-progress" in out


def test_convert_names_the_damaged_member(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with zipfile.ZipFile("in.zip", "w") as z:
        z.writestr("bad", b"b" * 3_000_000)
        z.writestr("good", b"g")
    raw = bytearray(Path("in.zip").read_bytes())
    raw[100] ^= 1
    Path("in.zip").write_bytes(raw)
    assert main(["convert", "in.zip", "out.tar"]) == EXIT_FAIL
    err = capsys.readouterr().err
    assert "'bad'" in err
    assert "could not be left out. No archive was written. Pass --exclude" in err
    assert not Path("out.tar").exists()
    argv = ["convert", "in.zip", "out.tar", "--exclude", "bad"]
    assert main(argv) == EXIT_OK
    with tarfile.open("out.tar") as tar:
        assert tar.getnames() == ["good"]


def test_convert_over_its_source_keeps_what_it_cannot_read(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = Path(__file__).parent / "fixtures/rar/encryption__.rar"
    before = fixture.read_bytes()
    source = Path("enc.rar")
    source.write_bytes(before)
    argv = ["convert", "enc.rar", "enc.rar", "--format", "tar"]
    argv += ["--overwrite", "replace"]
    assert main(["--password", "wrong", *argv]) == EXIT_FAIL
    err = capsys.readouterr().err
    assert "Wrong password" in err
    assert "would lose it. Exclude it yourself, or write" in err
    assert source.read_bytes() == before

    assert main([*argv, "--salvage"]) == EXIT_USAGE
    assert "the command cannot replace an archive" in capsys.readouterr().err
    assert source.read_bytes() == before


@pytest.mark.parametrize("ending", ["tar", "tar.gz", "tar.xz"])
def test_convert_gives_no_advice_that_cannot_help(
    ending: str, cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in "ab":
        Path(name, "big").write_bytes(os.urandom(200_000))
    assert main(["create", f"in.{ending}", "a", "b"]) == EXIT_OK
    raw = Path(f"in.{ending}").read_bytes()
    Path(f"in.{ending}").write_bytes(raw[:300_000])
    assert main(["convert", f"in.{ending}", "out.zip"]) == EXIT_FAIL
    err = capsys.readouterr().err
    assert "truncated" in err
    assert "--exclude" not in err
    assert not Path("out.zip").exists()


def test_convert_warns_of_an_unsafe_name(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with zipfile.ZipFile("in.zip", "w") as z:
        z.writestr("../up", b"x")
    assert main(["convert", "in.zip", "out.tar"]) == EXIT_OK
    assert "../up" in capsys.readouterr().err


def test_convert_says_that_encryption_is_gone(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = Path(__file__).parent / "fixtures/zipcrypto/check_byte_collision.zip"
    argv = ["--password", "secret", "convert", str(source), "out.tar"]
    assert main(argv) == EXIT_OK
    assert "source is encrypted" in capsys.readouterr().err


def test_create_refuses_to_replace(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    Path("x.zip").write_bytes(b"old")
    assert main(["create", "x.zip", "a"]) == EXIT_FAIL
    err = capsys.readouterr().err
    assert "--overwrite replace" in err
    assert "overwrite=" not in err
    assert Path("x.zip").read_bytes() == b"old"
    assert main(["create", "x.zip", "a", "--overwrite", "replace"]) == EXIT_OK
    assert zipfile.is_zipfile("x.zip")


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["x.zip"], "nothing to pack"),
        (
            ["x.bin", "a"],
            "the command cannot tell the format from the name 'x.bin'. Pass --format,",
        ),
        (["x.zip", "a", "a"], "second time"),
        (["x.tar", "a", "--compression", "deflate"], "as a whole"),
        (["x.zip", "a", "--level", "11"], "from 0 to 9"),
        (["x.tar", "a", "--level", "9"], "--level 9, but nothing is compressed"),
        (["x.tar", "a", "--level=-1"], "--level -1, but"),
        (["x", "a", "--format", "bogus"], "--format 'bogus' is not"),
        (["x", "a", "--format", "rar"], "tar.zst, zip, 7z, gz, bz2, xz, zst."),
        (["-", "a"], "needs --format"),
        (["x.gz", "a"], "holds one file"),
        (["x.zip", "a", "--salvage"], "--salvage is for reading"),
        (["-", "a", "--format", "tar", "--salvage"], "--salvage is for reading"),
        (["x.zip", "a", "--probe-content"], "--probe-content"),
        (["x.zip", "a", "--password", "x"], "cannot encrypt"),
    ],
)
def test_create_usage_errors(
    argv: list[str], message: str, cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["create", *argv]) == EXIT_USAGE
    err = capsys.readouterr().err
    assert message in err
    # The words of the command line, not of a Python call.
    assert "()" not in err
    assert "=" not in err
    assert sorted(os.listdir(cwd)) == ["a", "b"]


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            ["y", "--format", "bogus"],
            "It can write tar, tar.gz, tar.bz2, tar.xz, tar.zst, zip, 7z.\n",
        ),
        (["y.gz"], "holds one file"),
        (["y", "--format", "gz"], "holds one file"),
        (["-", "missing"], "needs --format"),
    ],
)
def test_convert_usage_errors(
    argv: list[str], message: str, cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["create", "x.zip", "a"]) == EXIT_OK
    assert main(["convert", "x.zip", *argv]) == EXIT_USAGE
    err = capsys.readouterr().err
    assert message in err
    assert "()" not in err


def test_format_names_are_those_of_the_library() -> None:
    assert set(create_cmd._ARCHIVE_ENDINGS) == {
        fmt.file_extension() for fmt in writing._ARCHIVE_SUFFIXES.values()
    }
    assert set(create_cmd._STREAM_ENDINGS) == {
        s.lstrip(".") for s in writing._STREAM_SUFFIXES
    }


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(name, marks=requires_zstd() if "zst" in name else ())
        for name in create_cmd._ARCHIVE_ENDINGS
    ],
)
def test_create_takes_every_format_name(name: str, cwd: Path) -> None:
    assert main(["create", "x", "b", "--format", name.upper()]) == EXIT_OK
    with archivey.open_archive("x") as archive:
        assert "b/README.md" in [m.name for m in archive.members()]


@pytest.mark.parametrize("name", ["x.lz4", "x.tar.lz4"])
def test_create_names_what_it_can_write(
    name: str, cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["create", name, "a"]) == EXIT_FAIL
    assert "cannot write .lz4 files yet. It can write .tar," in capsys.readouterr().err


def test_create_goes_on_past_a_missing_file(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["create", "x.zip", "gone", "a"]) == EXIT_FAIL
    assert "gone" in capsys.readouterr().err
    with zipfile.ZipFile("x.zip") as z:
        assert "a/README.md" in z.namelist()
    argv = ["create", "y.zip", "gone", "a", "--stop-on-error"]
    assert main(argv) == EXIT_FAIL
    assert not Path("y.zip").exists()


def test_create_a_compressed_file(cwd: Path) -> None:
    assert main(["create", "r.gz", "a/README.md"]) == EXIT_OK
    assert gzip.decompress(Path("r.gz").read_bytes()) == b"a/README.md"


def test_create_to_stdout(cwd: Path) -> None:
    argv = ["-m", "archivey", "create", "-", "a", "--format", "tar.gz"]
    run = subprocess.run([sys.executable, *argv], check=True, capture_output=True)
    data = run.stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        assert "a/README.md" in tar.getnames()


def test_convert(cwd: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["create", "x.zip", "a", "b"]) == EXIT_OK
    assert main(["convert", "x.zip", "y.tar.xz"]) == EXIT_OK
    with tarfile.open("y.tar.xz") as tar:
        assert tar.getnames() == ["a", "a/README.md", "a/skip.log", "b", "b/README.md"]
    assert main(["convert", "y.tar.xz", "z.zip", "a", "nope"]) == EXIT_OK
    assert "pattern matched no members: 'nope'" in capsys.readouterr().err
    with zipfile.ZipFile("z.zip") as z:
        assert z.namelist() == ["a/", "a/README.md", "a/skip.log"]
    assert main(["convert", "x.zip", "w.zip", "nope"]) == EXIT_FAIL
    assert not Path("w.zip").exists()
    argv = ["convert", "x.zip", "e.zip", "--exact"]
    assert main([*argv, "a"]) == EXIT_FAIL
    assert "'a/' brings its contents" in capsys.readouterr().err
    assert main([*argv, "a/"]) == EXIT_OK
    assert main(["convert", "x.zip", "w.rar"]) == EXIT_FAIL
    assert "cannot write" in capsys.readouterr().err


def test_a_file_that_grew_makes_the_exit_code_1(
    cwd: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    opened = disk.DiskReader._open_listed_file

    def then_grow(self: Any, *args: Any) -> int:
        fd = opened(self, *args)
        with open("a/skip.log", "ab") as file:
            file.write(b"more")
        return fd

    monkeypatch.setattr(disk.DiskReader, "_open_listed_file", then_grow)
    assert main(["create", "x.zip", "a/skip.log"]) == EXIT_FAIL
    assert "grew after it was listed" in capsys.readouterr().err
    with zipfile.ZipFile("x.zip") as z:
        assert z.read("a/skip.log") == b"a/skip.log"


@pytest.mark.parametrize(
    ("text", "size"),
    [
        ("0", 0),
        ("123", 123),
        ("500M", 500 << 20),
        ("1.5g", 3 << 29),
        ("2TiB", 2 << 40),
        ("7kb", 7 << 10),
        ("none", None),
    ],
)
def test_parse_max_size(text: str, size: int | None) -> None:
    assert parse_max_size(text).bytes == size


def test_convert_max_size(
    cwd: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    Path("a/big").write_bytes(os.urandom(3000))
    assert main(["create", "x.zip", "a"]) == EXIT_OK
    assert main(["convert", "x.zip", "y.tar", "--max-size", "2K"]) == EXIT_FAIL
    err = capsys.readouterr().err
    assert "--max-size" in err
    assert "ExtractionLimits" not in err
    assert not Path("y.tar").exists()
    for wrong in ("", "2X", "-1", "1 G"):
        argv = ["convert", "x.zip", "y.tar", f"--max-size={wrong}"]
        assert main(argv) == EXIT_USAGE
    assert main(["convert", "x.zip", "y.tar", "--max-size", "4K"]) == EXIT_OK

    # The option replaces the default limit, and "none" removes it.
    small = ExtractionLimits(max_extracted_bytes=10)
    config = ArchiveyConfig(extraction_limits=small)
    options = create_cmd.OutputOptions(None, None, None, "replace", False, False)
    for max_size, code in ((None, None), ("none", EXIT_OK)):
        run = functools.partial(
            create_cmd.run_convert,
            archive="x.zip",
            output="y.tar",
            patterns=[],
            exclude=[],
            options=options,
            sink=None,
            password=None,
            max_size=None if max_size is None else parse_max_size(max_size),
            config=config,
        )
        if code is None:
            with pytest.raises(CliError, match="--max-size"):
                run()
        else:
            assert run() == code


@pytest.mark.parametrize("given", ["notes.zip", "./notes.zip"])
def test_create_does_not_lose_the_file_it_should_pack(
    given: str, cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    Path("notes.zip").write_bytes(b"mine")
    argv = ["create", "notes.zip", "a", given, "--overwrite", "replace"]
    assert main(argv) == EXIT_USAGE
    err = capsys.readouterr().err
    assert "contents would be lost" in err
    assert "()" not in err
    assert Path("notes.zip").read_bytes() == b"mine"
    assert main([*argv, "--exclude", "notes.zip"]) == EXIT_OK
    with zipfile.ZipFile("notes.zip") as z:
        assert z.namelist() == ["a/", "a/README.md", "a/skip.log"]
    # Found inside a folder, the old archive is only left out.
    assert main(["create", "notes.zip", ".", "--overwrite", "replace"]) == EXIT_OK
    with zipfile.ZipFile("notes.zip") as z:
        assert "notes.zip" not in z.namelist()


def _convert_to_stdout(*args: str) -> subprocess.CompletedProcess[bytes]:
    argv = ["-m", "archivey", "convert", "in.zip", "-", *args]
    return subprocess.run([sys.executable, *argv], check=False, capture_output=True)


@pytest.mark.parametrize("fmt", ["tar", "tar.gz", "zip"])
def test_convert_writes_nothing_when_no_pattern_matches(fmt: str, cwd: Path) -> None:
    assert main(["create", "in.zip", "a"]) == EXIT_OK
    done = _convert_to_stdout("--format", fmt, "missing")
    assert done.returncode == EXIT_FAIL
    assert done.stdout == b""
    assert done.stderr.count(b"pattern matched no members: 'missing'") == 1
    assert b"no member matches" in done.stderr


def test_convert_says_what_is_left_on_stdout(cwd: Path) -> None:
    with zipfile.ZipFile("in.zip", "w") as z:
        z.writestr("bad", b"b" * 3_000_000)
    raw = bytearray(Path("in.zip").read_bytes())
    raw[100] ^= 1
    Path("in.zip").write_bytes(raw)
    done = _convert_to_stdout("--format", "tar")
    assert done.returncode == EXIT_FAIL
    assert done.stdout
    assert b"Throw away what was written" in done.stderr
    assert b"No archive was written" not in done.stderr


@pytest.mark.parametrize("piped", [False, True])
def test_convert_reads_the_archive_from_stdin(cwd: Path, piped: bool) -> None:
    with tarfile.open("in.tar.gz", "w:gz") as tar:
        tar.add("a/README.md")
    argv = ["-m", "archivey", "convert", "-", "out.zip"]
    with open("in.tar.gz", "rb") as source:
        stdin: dict[str, Any] = {"input": source.read()} if piped else {"stdin": source}
        done = subprocess.run(
            [sys.executable, *argv], **stdin, capture_output=True, check=False
        )
    assert done.returncode == EXIT_OK, done.stderr
    with zipfile.ZipFile("out.zip") as z:
        assert z.namelist() == ["a/README.md"]
