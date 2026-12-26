"""``archivey hash``: the lines ``sha256sum`` prints, for the files in an archive."""

from __future__ import annotations

import gc
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import warnings
import weakref
import zipfile
import zlib
from pathlib import Path
from typing import Any, BinaryIO

import pytest

from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_USAGE
from archivey.cli.main import main
from archivey.exceptions import CorruptionError
from archivey.internal.base_reader import BaseArchiveReader
from tests.conftest import requires_unrar_cli


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Run:
    """One ``main()`` call with a stdout that has a byte layer, as a file or pipe has."""

    def __init__(
        self,
        *argv: str | Path,
        stdin: bytes | BinaryIO | None = None,
        tty: bool = False,
    ) -> None:
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="utf-8", newline="\n")
        if tty:
            out.isatty = lambda: True  # type: ignore[method-assign]
        err = io.StringIO()
        saved = sys.stdin
        if isinstance(stdin, bytes):
            sys.stdin = io.TextIOWrapper(io.BufferedReader(_Pipe(stdin)))
        elif stdin is not None:
            sys.stdin = io.TextIOWrapper(stdin)
        try:
            self.code = main(["hash", *map(str, argv)], out=out, err=err)
        finally:
            sys.stdin = saved
        out.flush()
        self.out = raw.getvalue()
        self.err = err.getvalue()

    @property
    def records(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.out.splitlines()]


class _Pipe(io.RawIOBase):
    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: bytearray) -> int:  # type: ignore[override]
        return self._data.readinto(buffer)


def _tar(path: Path, entries: list[tuple[str, bytes | str | None]]) -> Path:
    """A TAR of ``(name, content)``: bytes are a file, ``None`` a directory, ``"=x"`` a
    hard link to ``x`` and ``"@x"`` a symlink to it."""
    mode = "w:gz" if path.name.endswith(".gz") else "w"
    with tarfile.open(path, mode, errors="surrogateescape") as tar:
        for name, content in entries:
            info = tarfile.TarInfo(name)
            if isinstance(content, bytes):
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
                continue
            if content is None:
                info.type = tarfile.DIRTYPE
            else:
                info.type = tarfile.LNKTYPE if content[0] == "=" else tarfile.SYMTYPE
                info.linkname = content[1:]
            tar.addfile(info)
    return path


def _zip(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


@pytest.fixture
def damaged_zip(tmp_path: Path) -> Path:
    path = _zip(
        tmp_path / "bad.zip", {"ok": b"fine", "bad": b"HELLOWORLD", "after": b"z"}
    )
    path.write_bytes(path.read_bytes().replace(b"HELLOWORLD", b"HELLOWORLE"))
    return path


def _lines(*pairs: tuple[str, bytes]) -> bytes:
    return "".join(f"{_sha256(data)}  {name}\n" for name, data in pairs).encode()


def test_prints_the_files_in_archive_order(tmp_path: Path) -> None:
    path = _tar(
        tmp_path / "t.tar.gz",
        [("d", None), ("d/z.txt", b"zz"), ("soft", "@d/z.txt"), ("é.txt", b"")],
    )
    run = _Run(path)
    assert (run.code, run.err) == (EXIT_OK, "")
    assert run.out == _lines(("d/z.txt", b"zz"), ("é.txt", b""))
    assert _Run(path, "-v").err == "skip d/\nskip soft\n"


@pytest.mark.skipif(
    shutil.which("sha256sum") is None or os.name == "nt",
    reason="needs sha256sum",
)
@pytest.mark.parametrize("options", [[], ["--tag"]])
def test_sha256sum_checks_the_extracted_files(
    options: list[str], tmp_path: Path
) -> None:
    """The use the format is for, with the names that need an escape or exact bytes."""
    version = subprocess.run(
        ["sha256sum", "--version"], capture_output=True, check=True
    ).stdout
    # Ubuntu 26.04 has the uutils sha256sum, in a version that refuses an escaped name
    # in a plain line, its own output included. Later uutils versions read it.
    escaped: list[tuple[str, bytes | str | None]] = (
        [("back\\slash", b"1"), ("new\nline", b"2")] if b"GNU" in version else []
    )
    # APFS takes no name that is not valid UTF-8 (EILSEQ).
    not_utf8: list[tuple[str, bytes | str | None]] = (
        [] if sys.platform == "darwin" else [("bad\udcff", b"4")]
    )
    path = _tar(
        tmp_path / "t.tar",
        [
            ("a.txt", b"old"),
            *escaped,
            ("esc\x1b[31m", b"3"),
            *not_utf8,
            ("dir/é (x) = y", b"5"),
            ("a.txt", b"new"),
            ("hard", "=a.txt"),
            ("-", b"6"),
        ],
    )
    dest = tmp_path / "out"
    # By the system's rules rather than extract's, which refuses such names.
    with tarfile.open(path, errors="surrogateescape") as tar:
        for info in tar:
            data = tar.extractfile(info)
            assert data is not None
            target = dest / info.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data.read())
    run = _Run(path, *options)
    assert run.code == EXIT_OK, run.err
    assert run.out.count(b"\n") == 5 + len(escaped) + len(not_utf8)
    # Apple's sha256sum has no long options, and reads the lines only from a named file.
    strict = [] if sys.platform == "darwin" else ["--strict"]
    sums = tmp_path / "SUMS"
    sums.write_bytes(run.out)
    check = subprocess.run(
        ["sha256sum", *strict, "-c", str(sums)],
        cwd=dest,
        capture_output=True,
        check=False,
    )
    assert check.returncode == 0, check.stdout + check.stderr


def test_a_file_called_dash(tmp_path: Path) -> None:
    """``sha256sum -c`` reads its standard input for ``-``."""
    path = _tar(tmp_path / "t.tar", [("-", b"x")])
    digest = _sha256(b"x")
    assert _Run(path).out == f"{digest}  ./-\n".encode()
    assert _Run(path, "--tag").out == f"SHA256 (./-) = {digest}\n".encode()
    assert _Run(path, "--json").records[0]["name"] == "-"


def test_a_terminal_gets_no_control_codes(tmp_path: Path) -> None:
    path = _tar(tmp_path / "t.tar", [("a\x1b[2K\nb", b"x"), ("c\x07", b"y")])
    assert (
        _Run(path, tty=True).out
        == (f"\\{_sha256(b'x')}  a\\x1b[2K\\nb\n{_sha256(b'y')}  c\\x07\n").encode()
    )
    assert b"a\x1b[2K\\nb\n" in _Run(path).out


@pytest.mark.parametrize("name", ["t.tar", "t.tar.gz"])
def test_only_the_copy_that_extraction_leaves_gets_a_line(
    name: str, tmp_path: Path
) -> None:
    path = _tar(tmp_path / name, [("a", b"old"), ("b", b"b"), ("a", b"new")])
    expected = _lines(("b", b"b"), ("a", b"new"))
    assert _Run(path).out == expected
    assert _Run("-", stdin=path.read_bytes()).out == expected


@pytest.mark.parametrize("unlisted", [0, 1, 2])
def test_a_file_the_zip_directory_does_not_list_gets_no_line(
    unlisted: int, tmp_path: Path
) -> None:
    """A pipe offers the file before the directory, at the end, leaves it out."""
    files = [("a", b"one"), ("a", b"two"), ("b", b"three")]
    path = tmp_path / "t.zip"
    with zipfile.ZipFile(path, "w") as zf, warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile's own, about the second "a"
        for name, data in files:
            zf.writestr(name, data)
        del zf.filelist[unlisted]
    from_file = _Run(path)
    assert from_file.code == EXIT_OK
    kept = files[:unlisted] + files[unlisted + 1 :]
    assert from_file.out == _lines(*dict(kept).items())
    piped = _Run("-", stdin=path.read_bytes())
    assert (piped.code, piped.out) == (EXIT_OK, from_file.out)
    assert "the central directory does not list" in piped.err


def test_a_hard_link_has_the_checksum_of_its_file(tmp_path: Path) -> None:
    path = _tar(
        tmp_path / "t.tar.gz", [("a", b"data"), ("b", "=a"), ("c", "=b"), ("d", b"")]
    )
    expected = _lines(("a", b"data"), ("b", b"data"), ("c", b"data"), ("d", b""))
    assert _Run(path).out == expected
    # The patterns leave the file out: it is read again for the link, in its place.
    assert _Run(path, "c", "d").out == _lines(("c", b"data"), ("d", b""))
    piped = _Run("-", "c", "d", stdin=path.read_bytes())
    assert (piped.code, piped.out) == (EXIT_FAIL, _lines(("d", b"")))
    assert piped.err.startswith(
        "FAIL c: the file this hard link points to was not read"
    )


def test_a_hard_link_to_a_symlink_is_a_symlink(tmp_path: Path) -> None:
    """Extraction makes it one, which reads what is at its target at the end."""
    path = _tar(
        tmp_path / "t.tar",
        [("a", b"old"), ("s", "@a"), ("h", "=s"), ("h2", "=h"), ("file", "=a")]
        + [("a", b"new"), ("s", b"s"), ("h3", "=s")],
    )
    expected = _lines(("file", b"old"), ("a", b"new"), ("s", b"s"), ("h3", b"s"))
    for run in (_Run(path, "-v"), _Run("-", "-v", stdin=path.read_bytes())):
        assert (run.code, run.out) == (EXIT_OK, expected)
        skipped = [line for line in run.err.splitlines() if line.startswith("skip")]
        assert skipped == ["skip s", "skip h", "skip h2"]
    # Also when the patterns leave the symlink out.
    run = _Run(path, "h")
    assert (run.code, run.out) == (EXIT_OK, b"")


def test_a_directory_can_replace_a_symlink_a_hard_link_names(tmp_path: Path) -> None:
    """The link is then to the directory, which extraction refuses, not a symlink."""
    path = tmp_path / "t.tar"
    with tarfile.open(path, "w") as tar:
        for name, kind, target in (
            ("a", tarfile.REGTYPE, ""),
            ("s", tarfile.SYMTYPE, "a"),
            ("s", tarfile.DIRTYPE, ""),
            ("h", tarfile.LNKTYPE, "s"),
        ):
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, target
            tar.addfile(info)
    for run in (_Run(path, "h"), _Run("-", "h", stdin=path.read_bytes())):
        assert (run.code, run.out) == (EXIT_FAIL, b"")
        assert "FAIL h: the hard link points to s/, a directory\n" in run.err


def test_a_redirect_from_a_file_reads_again_for_a_hard_link(tmp_path: Path) -> None:
    path = _tar(tmp_path / "t.tar", [("a", b"data"), ("b", "=a")])
    with open(path, "rb") as stdin:
        run = _Run("-", "b", stdin=stdin)
    assert (run.code, run.out) == (EXIT_OK, _lines(("b", b"data")))


@pytest.mark.parametrize("patterns", [["hidden"], ["--exclude", "listed"]])
def test_patterns_are_judged_on_what_the_zip_lists(
    patterns: list[str], tmp_path: Path
) -> None:
    path = tmp_path / "t.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("hidden", b"1")
        zf.writestr("listed", b"2")
        del zf.filelist[0]
    warning = "matched no members" if patterns[0] == "hidden" else "no members selected"
    for run in (_Run(path, *patterns), _Run("-", *patterns, stdin=path.read_bytes())):
        assert (run.code, run.out) == (EXIT_FAIL, b"")
        assert warning in run.err


@pytest.mark.parametrize(
    "patterns, hashed, unread",
    [
        ([], ["hidden", "listed"], []),
        (["hidden"], [], ["hidden"]),
        (["hidden", "listed"], ["listed"], ["hidden"]),
        (["--exclude", "xxxxxx"], ["listed"], ["hidden"]),
        (["listed", "xxxxxx"], ["listed"], []),
    ],
)
def test_a_name_the_zip_directory_changes_is_never_left_out_in_silence(
    patterns: list[str], hashed: list[str], unread: list[str], tmp_path: Path
) -> None:
    """The pass from a pipe matches the patterns with the name before the data."""
    path = _zip(tmp_path / "t.zip", {"hidden": b"1", "listed": b"2"})
    path.write_bytes(path.read_bytes().replace(b"hidden", b"xxxxxx", 1))
    data = {"hidden": b"1", "listed": b"2"}

    run = _Run(path, *patterns)
    assert run.code == EXIT_OK
    assert run.out == _lines(*((n, data[n]) for n in data if n in hashed + unread))

    run = _Run("-", *patterns, stdin=path.read_bytes())
    assert run.code == (EXIT_FAIL if unread else EXIT_OK)
    assert run.out == _lines(*((n, data[n]) for n in hashed))
    for name in unread:
        assert f"FAIL {name}: " in run.err
    if unread:
        run = _Run("-", "--json", *patterns, stdin=path.read_bytes())
        assert [r["name"] for r in run.records if r["error"]] == unread


def test_a_zip_symlink_has_no_line_from_a_pipe(tmp_path: Path) -> None:
    """Only the directory, at the end of the ZIP, says that it is one."""
    path = tmp_path / "t.zip"
    link = zipfile.ZipInfo("link")
    link.create_system = 3
    link.external_attr = 0o120777 << 16
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(link, "a")
        zf.writestr("a", b"1")
    for run in (_Run(path, "-v"), _Run("-", "-v", stdin=path.read_bytes())):
        assert (run.code, run.out) == (EXIT_OK, _lines(("a", b"1")))
        assert "skip link\n" in run.err


def test_a_hard_link_to_no_file_fails_alike_from_a_pipe(tmp_path: Path) -> None:
    path = _tar(tmp_path / "t.tar", [("a", b"data"), ("b", "=nope"), ("c", "=b")])
    runs = [_Run(path, "--json"), _Run("-", "--json", stdin=path.read_bytes())]
    for run in runs:
        assert run.code == EXIT_FAIL
        errors = {record["name"]: record["error"] for record in run.records}
        assert errors["a"] is None
        for name in "bc":
            assert errors[name]["type"] == "LinkTargetNotFoundError"
    # The target of "c" is there, so its line must not say that it is missing.
    assert "FAIL c: The hard link leads to no file in the archive" in runs[1].err


def test_a_failed_file_keeps_no_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows are kept to the end, and the traceback of an exception would keep the
    buffers of the read with them: 200 KB for each damaged file."""
    raised: list[weakref.ref[CorruptionError]] = []

    def damaged(*args: Any) -> None:
        gc.collect()
        # Only the last one can still be in use, by the loop that reported it.
        assert [ref() for ref in raised[:-1]] == [None] * len(raised[:-1])
        exc = CorruptionError("damaged data")
        raised.append(weakref.ref(exc))
        raise exc

    monkeypatch.setattr("archivey.cli.hash_cmd.read_member", damaged)
    path = _tar(tmp_path / "t.tar", [(name, b"data") for name in "abcd"])
    assert _Run(path).code == EXIT_FAIL
    assert len(raised) == 4


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The names given to ``ArchiveReader.open``, as they are opened."""
    names: list[str] = []
    real_open = BaseArchiveReader.open

    def spy(self: BaseArchiveReader, member: Any, *args: Any, **kwargs: Any) -> Any:
        names.append(member.name)
        return real_open(self, member, *args, **kwargs)

    monkeypatch.setattr(BaseArchiveReader, "open", spy)
    return names


def test_a_file_is_read_once_for_all_its_hard_links(
    tmp_path: Path, opened: list[str]
) -> None:
    links = [("l/0", "=a"), ("l/1", "=a"), ("l/2", "=l/1"), ("l/3", "=l/2")]
    path = _tar(tmp_path / "t.tar", [("a", b"data"), *links])
    run = _Run(path, "l/*")
    assert run.out == _lines(*((name, b"data") for name, _ in links))
    assert opened == ["l/0"]


@pytest.mark.parametrize(("patterns", "reopens"), [([], 0), (["l/*"], 1)])
def test_a_damaged_file_is_not_read_again_for_its_hard_links(
    patterns: list[str],
    reopens: int,
    tmp_path: Path,
    opened: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    links = [("l/0", "=a"), ("l/1", "=a"), ("l/2", "=l/1")]
    path = _tar(tmp_path / "t.tar", [("a", b"data"), *links])

    def damaged(*args: Any) -> None:
        raise CorruptionError("damaged data")

    monkeypatch.setattr("archivey.cli.hash_cmd.read_member", damaged)
    run = _Run(path, *patterns)
    assert (run.code, run.out) == (EXIT_FAIL, b"")
    names = [line.split(":")[0] for line in run.err.splitlines()]
    assert names == [
        *([] if patterns else ["FAIL a"]),
        *(f"FAIL {n}" for n, _ in links),
    ]
    assert len(opened) == reopens


def test_a_damaged_file_gets_no_line(damaged_zip: Path) -> None:
    run = _Run(damaged_zip)
    assert run.code == EXIT_FAIL
    assert run.out == _lines(("ok", b"fine"), ("after", b"z"))
    assert run.err.startswith("FAIL bad: ")
    assert run.err.count("\n") == 1


def test_damage_to_the_structure_stops_after_what_was_read(tmp_path: Path) -> None:
    path = _tar(
        tmp_path / "t.tar", [("a", b"1"), ("b", b"2"), ("a", b"3"), ("c", b"4")]
    )
    data = bytearray(path.read_bytes())
    data[3 * 1024 : 3 * 1024 + 512] = b"\xff" * 512  # c's header
    path.write_bytes(data)
    run = _Run(path)
    assert run.code == EXIT_FAIL
    # One line per path here too, although the listing never came to an end.
    assert sorted(run.out.splitlines()) == sorted(
        _lines(("a", b"3"), ("b", b"2")).splitlines()
    )
    assert "hash stopped; later members were not read" in run.err


def test_json(damaged_zip: Path) -> None:
    run = _Run(damaged_zip, "--json", "-a", "sha1", "-a", "crc32")
    assert run.code == EXIT_FAIL
    ok, bad, after = run.records
    assert (ok["name"], ok["error"]) == ("ok", None)
    crc = f"{zlib.crc32(b'fine'):08x}"
    assert ok["computed"] == {"sha1": hashlib.sha1(b"fine").hexdigest(), "crc32": crc}
    assert ok["hashes"] == {"crc32": crc}
    assert bad["computed"] is None
    assert bad["error"]["type"] == "CorruptionError"
    # The object names the member and the caller knows the archive.
    assert "bad.zip" not in bad["error"]["message"]
    assert after["error"] is None
    # Every object has the same keys.
    assert set(ok) == set(bad) == set(after)


def test_algorithms(tmp_path: Path) -> None:
    path = _zip(tmp_path / "z.zip", {"a": b"data"})
    for name in ("md5", "sha1", "sha224", "sha384", "sha512", "blake2b"):
        digest = hashlib.new(name, b"data").hexdigest()
        assert _Run(path, "-a", name).out == f"{digest}  a\n".encode()
    # Several: each line names its own, and a repeat counts once.
    both = _Run(path, "-a", "MD5", "-a", "sha256", "-a", "md5").out.decode()
    assert both == (
        f"MD5 (a) = {hashlib.md5(b'data').hexdigest()}\n"
        f"SHA256 (a) = {_sha256(b'data')}\n"
    )


def test_a_folder_and_an_archive_of_it_print_the_same(tmp_path: Path) -> None:
    folder = tmp_path / "f"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "x").write_bytes(b"x")
    (folder / "y").write_bytes(b"y")
    path = _zip(tmp_path / "z.zip", {"y": b"y", "sub/x": b"x"})
    assert sorted(_Run(folder).out.splitlines()) == sorted(_Run(path).out.splitlines())


@pytest.mark.parametrize("name", ["t.zip", "t.tar.gz"])
def test_patterns_that_select_nothing_fail(name: str, tmp_path: Path) -> None:
    make = (
        _zip(tmp_path / "t.zip", {"a": b""}),
        _tar(tmp_path / "t.tar.gz", [("a", b"")]),
    )
    path = next(p for p in make if p.name == name)
    run = _Run(path, "nope")
    assert (run.code, run.out) == (EXIT_FAIL, b"")
    assert "pattern matched no members" in run.err


@pytest.mark.parametrize(
    "options", [["--tag", "--json"], ["-a", "sha3"], ["--outer"]], ids=str
)
def test_usage_errors(options: list[str], tmp_path: Path) -> None:
    path = _zip(tmp_path / "z.zip", {"a": b""})
    assert _Run(path, *options).code == EXIT_USAGE


def test_a_text_only_stdout_gets_text(tmp_path: Path) -> None:
    out = io.StringIO()
    assert main(["hash", str(_zip(tmp_path / "z.zip", {"a": b"1"}))], out=out) == 0
    assert out.getvalue() == f"{_sha256(b'1')}  a\n"


def test_salvage_marks_what_it_found(tmp_path: Path) -> None:
    from tests.test_zip_salvage import _make

    path = tmp_path / "two.zip"
    path.write_bytes(_make({"first.txt": b"1"}) + _make({"second.txt": b"2"}))
    records = _Run(path, "--salvage", "--json").records
    assert {r["name"]: r["found_by_salvage"] is not None for r in records} == {
        "first.txt": True,
        "second.txt": False,
    }


@requires_unrar_cli()
@pytest.mark.parametrize(
    "name",
    [
        "basic_nonsolid__.rar",
        "basic_solid__rar4.rar",
        "encryption__.rar",
        "file_version__.rar",
        "hardlinks_solid__.rar",
        "links_before_data_solid__.rar",
        "stdin_vol_m3.part1.rar",
    ],
)
def test_rar_checksums_are_those_of_the_files_unrar_extracts(
    name: str, tmp_path: Path
) -> None:
    path = Path(__file__).parent / "fixtures" / "rar" / name
    subprocess.run(
        ["unrar", "x", "-y", "-ppassword", str(path), f"{tmp_path}{os.sep}"],
        check=True,
        capture_output=True,
    )
    extracted = {
        file.relative_to(tmp_path).as_posix(): _sha256(file.read_bytes())
        for file in tmp_path.rglob("*")
        if file.is_file() and not file.is_symlink()
    }
    assert extracted
    run = _Run(path, "--password", "password", "--json")
    assert run.code == EXIT_OK, run.err
    assert {
        record["name"]: record["computed"]["sha256"]
        for record in run.records
        if record["computed"] is not None
    } == extracted
