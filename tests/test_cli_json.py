"""``archivey list --json`` and ``info --json``: the objects scripts read, and
``--exact``, which takes a listed name back.

Conventions: a key is always there, ``null`` is unknown, and stdout holds nothing but
JSON.
"""

from __future__ import annotations

import dataclasses
import io
import json
import sys
import tarfile
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from archivey import open_archive
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_USAGE
from archivey.cli.filters import MemberSelection
from archivey.cli.json_output import archive_record, json_value, member_record
from archivey.cli.main import main
from archivey.detection import FormatInfo
from archivey.exceptions import CorruptionError
from archivey.internal.base_reader import BaseArchiveReader
from archivey.types import ArchiveInfo, ArchiveMember, MemberType


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(argv, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def _list(path: Path, *args: str) -> list[dict[str, Any]]:
    code, out, err = _run(["list", "--json", str(path), *args])
    assert code == EXIT_OK, err
    return [json.loads(line) for line in out.splitlines()]


def _tar(path: Path, members: list[tarfile.TarInfo], **kwargs: Any) -> Path:
    with tarfile.open(path, "w", **kwargs) as tar:
        for info in members:
            tar.addfile(info, io.BytesIO(b"x" * info.size))
    return path


def _info(name: str, *, size: int = 0, **fields: Any) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.size = size
    for key, value in fields.items():
        setattr(info, key, value)
    return info


@pytest.fixture
def sample_zip(tmp_path: Path) -> Path:
    path = tmp_path / "z.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in (("a[1].txt", b"one"), ("a1.txt", b"two"), ("é.txt", b"3")):
            entry = zipfile.ZipInfo(name, (2024, 7, 2, 10, 15, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(entry, data)
    return path


def test_list_json_prints_one_object_per_member(sample_zip: Path) -> None:
    first = _list(sample_zip)[0]
    assert first == {
        "name": "a[1].txt",
        "raw_name": b"a[1].txt".hex(),
        "name_encoding": None,
        "type": "file",
        "size": 3,
        "compressed_size": 5,
        # A ZIP's DOS time has no zone, so there is no "Z".
        "modified": "2024-07-02T10:15:00",
        "accessed": None,
        "created": None,
        "ctime": None,
        "mode": "0644",
        "uid": None,
        "gid": None,
        "uname": None,
        "gname": None,
        "link_target": None,
        "compression": ["deflate"],
        "is_encrypted": False,
        "is_current": True,
        "is_sparse": False,
        "comment": None,
        "create_system": "unix",
        "windows_attrs": None,
        "hashes": {"crc32": "7a6c86f1"},
        "extra": {"zip.compress_type": 8},
        "diagnostics": [],
        "found_by_salvage": None,
    }


# Fields a script gets another way or has no use for; a new public field must go into
# the object or be added here on purpose.
_LEFT_OUT = {
    "link_target_member",  # an object of its own; link_target names it
}


def test_every_public_member_field_is_a_key() -> None:
    keys = set(member_record(ArchiveMember(type=MemberType.FILE, name="a")))
    fields = {f.name for f in dataclasses.fields(ArchiveMember) if f.name[0] != "_"}
    assert fields - keys == _LEFT_OUT
    assert keys - fields == {"diagnostics", "found_by_salvage"}


def test_every_public_archive_field_is_a_key(sample_zip: Path) -> None:
    with open_archive(sample_zip) as reader:
        detected = reader.format_info
        assert detected is not None
        record = archive_record("z.zip", detected, reader.info, ())
        cost = record["cost"]
        assert isinstance(cost, dict)
        assert set(cost) == {f.name for f in dataclasses.fields(reader.info.cost)}
    fields = {
        f.name
        for cls in (ArchiveInfo, FormatInfo)
        for f in dataclasses.fields(cls)
        if f.name[0] != "_"
    }
    # ``corroborated`` is not part of detect_format's contract, and the other two are
    # about what detection itself did.
    assert fields - set(record) == {"corroborated", "cost_receipt", "unavailable_tiers"}


def test_the_output_is_ascii_and_holds_no_control_codes(tmp_path: Path) -> None:
    name = "é\x1b[2K\x7f\u202e\n.txt"
    path = _tar(tmp_path / "t.tar", [_info(name)])
    code, out, err = _run(["list", "--json", str(path)])
    assert code == EXIT_OK, err
    line = out.removesuffix("\n")
    assert all(" " <= ch <= "~" for ch in line)
    assert json.loads(line)["name"] == name


def test_a_name_that_is_not_text_keeps_its_bytes_in_raw_name(tmp_path: Path) -> None:
    path = _tar(
        tmp_path / "t.tar",
        [_info("bad\udcff")],
        format=tarfile.GNU_FORMAT,
        encoding="utf-8",
        errors="surrogateescape",
    )
    (record,) = _list(path)
    # A lone surrogate is not valid JSON text to every parser.
    assert record["name"] == "bad\ufffd"
    assert record["raw_name"] == b"bad\xff".hex()
    assert record["name_encoding"] == "surrogateescape"
    (diagnostic,) = record["diagnostics"]
    assert set(diagnostic) == {"code", "message"}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC), "2024-01-02T03:04:05Z"),
        (datetime(2024, 1, 2, 3, 4, 5, 60, UTC), "2024-01-02T03:04:05.000060Z"),
        (
            datetime(2024, 1, 2, 3, tzinfo=timezone(timedelta(hours=-3))),
            "2024-01-02T03:00:00-03:00",
        ),
        (datetime(2024, 1, 2, 3), "2024-01-02T03:00:00"),
        (b"\x00\xff", "00ff"),
        ({"b": (1, b"\x01"), "a": {"n": None}}, {"a": {"n": None}, "b": [1, "01"]}),
        (True, True),
        (float("nan"), None),
        (Path("x"), "x"),
    ],
)
def test_json_value(value: object, expected: object) -> None:
    assert json_value(value) == expected
    assert type(json_value(value)) is type(expected)


def test_a_damaged_listing_prints_what_it_found_then_fails(tmp_path: Path) -> None:
    path = _tar(tmp_path / "t.tar", [_info("a", size=600), _info("b", size=600)])
    data = bytearray(path.read_bytes())
    data[1536:2048] = b"\xff" * 512  # b's header
    path.write_bytes(data)
    code, out, err = _run(["list", "--json", str(path)])
    assert code == EXIT_FAIL
    assert [json.loads(line)["name"] for line in out.splitlines()] == ["a"]
    assert "\narchivey: " in err


@pytest.mark.parametrize("flag", ["--long", "--details", "--digests"])
def test_json_is_a_layout_of_its_own(
    flag: str, sample_zip: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(["list", "--json", flag, str(sample_zip)])
    assert code == EXIT_USAGE
    assert out == ""
    assert "--json" in err + capsys.readouterr().err


def test_patterns_select_the_objects(sample_zip: Path) -> None:
    assert [r["name"] for r in _list(sample_zip, "a?.txt")] == ["a1.txt"]


def test_info_json(sample_zip: Path) -> None:
    code, out, err = _run(["info", "--json", str(sample_zip)])
    assert code == EXIT_OK, err
    record = json.loads(out)
    assert out.count("\n") == 1
    assert record["path"] == sample_zip.as_posix()
    assert (record["format"], record["container"], record["stream"]) == (
        "zip",
        "zip",
        "uncompressed",
    )
    assert record["member_count"] == 3
    assert record["cost"]["listing_cost"] == "indexed"


def test_info_json_of_an_archive_that_does_not_open(tmp_path: Path) -> None:
    """Detection recognised it, so the object says so, and the rest is ``null``."""
    path = tmp_path / "cut.7z"
    path.write_bytes(b"7z\xbc\xaf\x27\x1c\x00\x04" + b"\xff" * 40)
    code, out, err = _run(["info", "--json", str(path)])
    assert code == EXIT_FAIL
    record = json.loads(out)
    assert record["format"] == "7z"
    assert record["is_solid"] is None
    assert record["cost"] is None
    assert "open:" in err


def test_info_json_when_the_open_archive_refuses_its_info(
    sample_zip: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The object says what the open detected, on a pipe too, where nothing can be
    detected a second time."""

    def refuse(self: BaseArchiveReader) -> ArchiveInfo:
        raise CorruptionError("damaged index")

    monkeypatch.setattr(BaseArchiveReader, "info", property(refuse))
    monkeypatch.setattr("archivey.cli.info_cmd._can_reread", lambda path: False)
    code, out, err = _run(["info", "--json", str(sample_zip)])
    assert code == EXIT_FAIL
    record = json.loads(out)
    assert (record["format"], record["cost"]) == ("zip", None)
    assert "damaged index" in err


@pytest.mark.skipif(sys.platform == "win32", reason="os.mkfifo is Unix-only")
def test_info_json_of_a_format_that_a_pipe_cannot_open(
    tmp_path: Path, named_fifo_with_writer: Callable[[Path, bytes], None]
) -> None:
    """The pipe can't be read again, so the format is all that is known."""
    path = tmp_path / "pipe"
    named_fifo_with_writer(path, b"7z\xbc\xaf\x27\x1c\x00\x04" + b"\0" * 4000)
    code, out, err = _run(["info", "--json", str(path)])
    assert code == EXIT_FAIL
    record = json.loads(out)
    assert (record.pop("path"), record.pop("format")) == (str(path), "7z")
    assert (record.pop("container"), record.pop("stream")) == ("7z", "uncompressed")
    assert set(record.values()) == {None}
    assert "open:" in err


def test_info_json_of_an_unknown_file_prints_nothing(tmp_path: Path) -> None:
    path = tmp_path / "x.bin"
    path.write_bytes(b"nothing here")
    code, out, _ = _run(["info", "--json", str(path)])
    assert (code, out) == (EXIT_FAIL, "")


def test_json_keys_that_become_the_same_all_stay() -> None:
    """Two extended attributes whose names differ in a byte that is not text."""
    keys = ["z", "k\udcfe", "k\udcff", "k\ufffd", "k\ufffd (2)", "a"]
    result = json_value({key: ascii(key) for key in keys})
    assert isinstance(result, dict)
    assert list(result) == sorted(result)
    assert result == {
        "a": "'a'",
        "k\ufffd": ascii("k\ufffd"),
        "k\ufffd (2)": ascii("k\ufffd (2)"),
        "k\ufffd (3)": ascii("k\udcfe"),
        "k\ufffd (4)": ascii("k\udcff"),
        "z": "'z'",
    }


# --- --exact ---------------------------------------------------------------------------


def _selected(names: list[str], include: list[str], *, windows: bool) -> list[str]:
    selection = MemberSelection(
        include, None, exact=True, backslash_is_separator=windows
    )
    members = [
        ArchiveMember(
            type=MemberType.DIRECTORY if name.endswith("/") else MemberType.FILE,
            name=name,
        )
        for name in names
    ]
    return [m.name for m in members if selection(m)]


@pytest.mark.parametrize("windows", [False, True])
def test_exact_selects_each_listed_name_and_no_other(windows: bool) -> None:
    names = ["a[1].txt", "a1.txt", "s*.md", "st.md", "q?", "qq", "[!a]", "**", "b\\c"]
    for name in names:
        assert _selected(names, [name], windows=windows) == [name]


def test_exact_takes_the_names_that_list_json_prints(tmp_path: Path) -> None:
    names = ["b\\c", "esc\x1b", "new\nline", "s*.md", "st.md", "[!a]", "é", "bad\udcff"]
    path = _tar(tmp_path / "t.tar", [_info(n) for n in names], errors="surrogateescape")
    listed = [r["name"] for r in _list(path)]
    assert listed == [*names[:-1], "bad\ufffd"]
    for name in names[:-1]:
        assert [r["name"] for r in _list(path, "--exact", name)] == [name]
    # The documented exception: the name in the JSON is not the one in the archive.
    assert _list(path, "--exact", listed[-1]) == []


def test_exact_brings_a_folders_contents() -> None:
    names = ["d[1]/", "d[1]/x", "d1/", "d1/x", "/abs/x"]
    assert _selected(names, ["d[1]/"], windows=False) == ["d[1]/", "d[1]/x"]
    # An archive need not have an entry for the folder.
    assert _selected(names, ["/abs/"], windows=False) == ["/abs/x"]


def test_exact_tells_a_file_from_a_folder_of_the_same_name(tmp_path: Path) -> None:
    path = tmp_path / "same.zip"
    with zipfile.ZipFile(path, "w") as zf:
        for name in ("d", "d/", "d/child"):
            zf.writestr(name, "" if name == "d/" else f"in {name}")
    names = lambda *argv: [r["name"] for r in _list(path, "--exact", *argv)]  # noqa: E731
    assert names("d") == ["d"]
    assert names("d/") == ["d/", "d/child"]
    assert names("--exclude", "d") == ["d/", "d/child"]
    assert names("--exclude", "d/") == ["d"]


def test_exact_root_folder(tmp_path: Path) -> None:
    infos = [_info(n) for n in ("./a", "./s/b", "../up", "/abs")]
    dot = tarfile.TarInfo(".")
    dot.type = tarfile.DIRTYPE
    path = _tar(tmp_path / "root.tar", [dot, *infos])
    assert [r["name"] for r in _list(path, "--exact", "./")] == [".", "a", "s/b"]
    code, out, err = _run(["list", "--json", str(path), "--exact", "."])
    assert (code, out.count("\n")) == (EXIT_OK, 1)
    assert "with --exact, './' brings its contents" in err


def test_exact_takes_a_file_called_dot(tmp_path: Path) -> None:
    path = tmp_path / "dots.zip"
    with zipfile.ZipFile(path, "w") as zf:
        for name in (".", "..", "item"):
            zf.writestr(name, name)
    for argv, expected in (
        (["."], ["."]),
        ([".."], [".."]),
        (["./"], ["item"]),
        (["--exclude", "."], ["..", "item"]),
    ):
        code, out, err = _run(["list", "--json", str(path), "--exact", *argv])
        assert (code, err) == (EXIT_OK, "")
        assert [json.loads(line)["name"] for line in out.splitlines()] == expected


def test_exact_says_that_a_name_is_a_folder(tmp_path: Path) -> None:
    """Also for an exclude, which would otherwise do nothing in silence."""
    path = _tar(tmp_path / "t.tar", [_info("d/x"), _info("y")])
    hint = "warning: 'd' is a folder here; with --exact, 'd/' brings its contents\n"
    code, _, err = _run(["test", str(path), "--exact", "d"])
    assert (code, hint in err) == (EXIT_FAIL, True)
    code, _, err = _run(["test", str(path), "--exact", "--exclude", "d"])
    assert (code, hint in err) == (EXIT_OK, True)
    assert "folder" not in _run(["test", str(path), "--exact", "d/"])[2]


def test_exact_refuses_an_empty_name(sample_zip: Path) -> None:
    assert _run(["list", str(sample_zip), "--exact", ""])[0] == EXIT_USAGE


def test_exact_applies_to_exclude_and_to_every_verb(
    sample_zip: Path, tmp_path: Path
) -> None:
    names = [r["name"] for r in _list(sample_zip, "--exact", "--exclude", "a[1].txt")]
    assert names == ["a1.txt", "é.txt"]
    code, _, err = _run(["test", str(sample_zip), "--exact", "a[1].txt"])
    assert (code, err) == (EXIT_OK, "1 OK, 0 failed\n")
    dest = tmp_path / "out"
    code, _, err = _run(
        ["extract", str(sample_zip), "-d", str(dest), "--exact", "a[1].txt"]
    )
    assert code == EXIT_OK, err
    assert [p.name for p in dest.iterdir()] == ["a[1].txt"]
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    assert main(["cat", str(sample_zip), "--exact", "a[1].txt"], out=out) == EXIT_OK
    out.flush()
    assert out.buffer.getvalue() == b"one"  # type: ignore[attr-defined]
