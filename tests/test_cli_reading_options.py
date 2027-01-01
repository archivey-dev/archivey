"""``--password-file`` and ``--max-ratio``, which every command that reads takes."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_USAGE
from archivey.cli.main import main
from archivey.cli.password import read_password_file

ENCRYPTED = Path(__file__).parent / "fixtures" / "sevenzip" / "encrypted_link.zip"


@pytest.fixture
def blank_zip(tmp_path: Path) -> Path:
    path = tmp_path / "blank.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("blank.img", bytes(6 << 20))
    return path


@pytest.mark.parametrize(
    ("data", "passwords"),
    [
        (b"secret", [b"secret"]),
        (b"secret\n", [b"secret"]),
        (b"one\r\ntwo\r\n", [b"one", b"two"]),
        (b"\n\none\n\ntwo\n", [b"one", b"two"]),
        (b"  two words \n", [b"  two words "]),
        (b"\xef\xbb\xbfone\n", [b"one"]),
        ("é\r\ntwo\r\n".encode("utf-16"), ["é".encode(), b"two"]),
        (b"caf\xe9\n", [b"caf\xe9"]),
    ],
)
def test_the_passwords_in_a_file(
    tmp_path: Path, data: bytes, passwords: list[bytes]
) -> None:
    path = tmp_path / "pw"
    path.write_bytes(data)
    assert read_password_file(str(path)) == passwords


@pytest.mark.parametrize("verb", ["list", "test", "extract", "info", "cat", "hash"])
def test_each_line_is_tried(
    verb: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    passwords = tmp_path / "pw"
    passwords.write_text("wrong\n\nSECRET\n")
    assert main([verb, str(ENCRYPTED), "--password-file", "pw"]) == EXIT_OK
    assert main(["--password-file=pw", verb, str(ENCRYPTED)]) == EXIT_OK


def test_a_git_tree_hash_takes_the_file_too(tmp_path: Path) -> None:
    (tmp_path / "pw").write_text("wrong\nSECRET\n")
    argv = ["hash", "--git-tree", str(ENCRYPTED), "--password-file"]
    assert main([*argv, str(tmp_path / "pw")]) == EXIT_OK


def test_convert_takes_the_file_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pw").write_text("SECRET\n")
    argv = ["convert", str(ENCRYPTED), "out.zip", "--password-file", "pw"]
    assert main(argv) == EXIT_OK


def test_no_line_is_right(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "pw").write_text("hunter2\nhunter3\n")
    argv = ["test", str(ENCRYPTED), "--password-file", str(tmp_path / "pw")]
    assert main(argv) == EXIT_FAIL
    captured = capsys.readouterr()
    assert "hunter" not in captured.out + captured.err


@pytest.mark.parametrize("text", ["", "\n\r\n"])
def test_a_file_with_no_password_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    (tmp_path / "pw").write_bytes(text.encode())
    argv = ["list", str(ENCRYPTED), "--password-file", str(tmp_path / "pw")]
    assert main(argv) == EXIT_USAGE
    assert "no password in" in capsys.readouterr().err


def test_a_missing_password_file_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["list", str(ENCRYPTED), "--password-file", str(tmp_path / "nope")]
    assert main(argv) == EXIT_USAGE
    err = capsys.readouterr().err
    assert "cannot read --password-file" in err and "nope" in err


def test_a_password_file_cut_inside_a_utf_16_character_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "pw").write_bytes(b"\xff\xfea")
    argv = ["list", str(ENCRYPTED), "--password-file", str(tmp_path / "pw")]
    assert main(argv) == EXIT_USAGE
    assert "not valid UTF-16" in capsys.readouterr().err


def test_password_and_password_file_together_are_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "pw").write_text("SECRET\n")
    pw = str(tmp_path / "pw")
    argv = ["--password", "x", "list", str(ENCRYPTED), "--password-file", pw]
    assert main(argv) == EXIT_USAGE
    assert "cannot be used together" in capsys.readouterr().err


@pytest.mark.parametrize("verb", ["test", "extract", "cat", "hash"])
def test_a_blank_file_needs_a_higher_ratio(
    verb: str,
    blank_zip: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfdbinary: pytest.CaptureFixture[bytes],
) -> None:
    monkeypatch.chdir(blank_zip.parent)
    assert main([verb, str(blank_zip)]) == EXIT_FAIL
    err = capfdbinary.readouterr().err
    # The option, not the Python name of the limit.
    assert b"raise --max-ratio (none turns the check off)" in err
    assert b"DecoderLimits" not in err
    assert main([verb, str(blank_zip), "--max-ratio", "2000"]) == EXIT_OK
    assert main(["--max-ratio", "NONE", verb, str(blank_zip)]) == EXIT_OK


def test_convert_takes_a_higher_ratio(
    blank_zip: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = blank_zip.with_name("out.tar")
    assert main(["convert", str(blank_zip), str(out)]) == EXIT_FAIL
    assert "raise --max-ratio" in capsys.readouterr().err
    argv = ["convert", str(blank_zip), str(out), "--max-ratio", "none"]
    assert main(argv) == EXIT_OK


@pytest.mark.parametrize("value", ["0", "-5", "lots", "", "inf", "1e3", "9" * 400])
def test_a_bad_ratio_is_a_usage_error(
    value: str, blank_zip: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["test", str(blank_zip), f"--max-ratio={value}"]) == EXIT_USAGE
    assert "is not a ratio" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("option", "message"),
    [
        ("--password-file=pw", "cannot encrypt"),
        ("--max-ratio=none", "--max-ratio is for reading an archive"),
    ],
)
def test_create_refuses_the_options_for_reading(
    option: str,
    message: str,
    blank_zip: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = blank_zip.with_name("new.zip")
    assert main(["create", str(out), str(blank_zip), option]) == EXIT_USAGE
    assert message in capsys.readouterr().err
    assert not out.exists()
