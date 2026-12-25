"""``--salvage``: the CLI's verbs read in salvage mode
(``ArchiveyConfig(salvage=SalvageLimits())``).

``list``, ``test``, ``extract``, ``info`` and ``cat`` take the flag before or after
the verb. ``list`` marks each member salvage found; ``extract`` keeps the bytes of a
member whose data fails part-way (``on_problem="keep_partial"``). The exit code is
the one the damage gives without the flag. A pipe is refused: salvage needs a file
that can seek.
"""

from __future__ import annotations

import io
import json
import os
import sys
import warnings
from pathlib import Path

import pytest

from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_USAGE
from archivey.cli.extract_cmd import _problem_handling
from archivey.cli.main import main
from tests.sevenzip_salvage_util import source_files, write_7z
from tests.test_tar_salvage import _build, _zeroed

FOUND = "(found by salvage)"


@pytest.fixture
def damaged(tmp_path: Path) -> tuple[Path, list[str], int]:
    """A TAR whose fifth header is zeroed: the default lists four members, salvage
    finds the ones after the zeroed range. Returns the path, every member name and
    the count of members the default lists."""
    tar = _build(12)
    path = tmp_path / "damaged.tar"
    path.write_bytes(_zeroed(tar.data, tar.offsets[4]))
    return path, tar.names, 4


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(argv, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def _listed(out: str) -> list[str]:
    return [line for line in out.splitlines() if "dir/file" in line]


@pytest.mark.parametrize("before_verb", [False, True], ids=["after", "before"])
def test_list_salvage_lists_and_marks_found_members(
    damaged: tuple[Path, list[str], int], before_verb: bool
) -> None:
    path, names, default_count = damaged
    default_code, default_out, _ = _run(["list", str(path)])
    argv = (
        ["--salvage", "list", str(path)]
        if before_verb
        else ["list", str(path), "--salvage"]
    )
    code, out, err = _run(argv)
    assert code == default_code == EXIT_FAIL
    assert len(_listed(default_out)) == default_count
    lines = _listed(out)
    assert len(lines) > default_count
    # The default's members come first and unmarked; every later one is marked.
    assert lines[:default_count] == _listed(default_out)
    assert all(FOUND not in line for line in lines[:default_count])
    assert all(line.endswith(FOUND) for line in lines[default_count:])
    assert lines[-1].startswith("f") and names[-1] in lines[-1]
    assert "salvage mode searched past it" in err


def test_list_long_salvage_marks_found_members(
    damaged: tuple[Path, list[str], int],
) -> None:
    path, _, default_count = damaged
    code, out, _ = _run(["list", "--long", str(path), "--salvage"])
    assert code == EXIT_FAIL
    lines = _listed(out)
    assert all(FOUND not in line for line in lines[:default_count])
    assert all(line.endswith(FOUND) for line in lines[default_count:])
    assert len(lines) > default_count


def test_list_details_salvage_marks_found_members(
    damaged: tuple[Path, list[str], int],
) -> None:
    path, names, _ = damaged
    code, out, _ = _run(["list", "--details", str(path), "--salvage", names[-1]])
    assert code == EXIT_FAIL
    [line] = [line for line in out.splitlines() if line.startswith("found:")]
    assert line.split(None, 1)[1] == "by salvage (header_search)"


def test_list_salvage_marks_a_zip_member_its_directory_leaves_out(
    tmp_path: Path,
) -> None:
    from tests.test_zip_salvage import _make

    path = tmp_path / "two.zip"
    path.write_bytes(_make({"first.txt": b"1"}) + _make({"second.txt": b"2"}))
    code, out, _ = _run(["list", str(path), "--salvage"])
    assert code == EXIT_OK
    assert [FOUND in line for line in out.splitlines() if ".txt" in line] == [
        True,
        False,
    ]


def test_list_salvage_says_which_names_archivey_made_up(tmp_path: Path) -> None:
    """A 7z cut before its end header: its files are listed under made-up names."""
    archive = write_7z(source_files(3))
    path = tmp_path / "cut.7z"
    path.write_bytes(archive[: len(archive) * 9 // 10])
    code, out, _ = _run(["list", str(path), "--salvage"])
    assert code == EXIT_FAIL
    assert "__salvaged__/7z-stream-0001.bin" in out.splitlines()[0]
    assert all(
        line.endswith("(found by salvage, name unknown)") for line in out.splitlines()
    )
    _, out, _ = _run(["list", "--details", str(path), "--salvage"])
    found = {line for line in out.splitlines() if line.startswith("found:")}
    assert {line.split(None, 1)[1] for line in found} == {
        "by salvage (content), name unknown"
    }


def test_list_json_salvage_says_how_each_member_was_found(
    damaged: tuple[Path, list[str], int],
) -> None:
    path, _, default_count = damaged
    code, out, _ = _run(["list", "--json", str(path), "--salvage"])
    assert code == EXIT_FAIL
    found = [json.loads(line)["found_by_salvage"] for line in out.splitlines()]
    assert found[:default_count] == [None] * default_count
    assert len(found) > default_count
    assert all(
        entry == {"method": "header_search", "name_unknown": False}
        for entry in found[default_count:]
    )


def test_salvage_on_an_intact_archive_changes_nothing(tmp_path: Path) -> None:
    path = tmp_path / "intact.tar"
    path.write_bytes(_build(5).data)
    assert _run(["list", str(path), "--salvage"]) == _run(["list", str(path)])
    assert _run(["list", str(path), "--salvage"])[0] == EXIT_OK


def test_extract_salvage_writes_found_members(
    damaged: tuple[Path, list[str], int], tmp_path: Path
) -> None:
    path, names, default_count = damaged
    default_code, _, _ = _run(["extract", str(path), "-d", str(tmp_path / "plain")])
    code, _, _ = _run(
        ["extract", str(path), "--salvage", "-d", str(tmp_path / "salvaged")]
    )
    assert code == default_code
    assert code != EXIT_OK
    plain = sorted(p.name for p in (tmp_path / "plain" / "dir").iterdir())
    salvaged = sorted(p.name for p in (tmp_path / "salvaged" / "dir").iterdir())
    assert len(plain) == default_count
    assert set(plain) < set(salvaged)
    assert Path(names[-1]).name in salvaged


@pytest.mark.parametrize(
    "abort_on", [[], ["--abort-on", "name-collision"]], ids=["default", "abort-on"]
)
def test_extract_salvage_keeps_a_partial_file(
    abort_on: list[str], tmp_path: Path
) -> None:
    """A TAR cut 100 bytes into its last member's data: ``extract --salvage`` keeps
    those 100 bytes on disk; without the flag the file is removed. The deprecated
    ``--abort-on name-*`` path keeps it too (``OnError.KEEP_PARTIAL``)."""
    tar = _build(12)
    name = tar.names[-1]
    path = tmp_path / "cut.tar"
    path.write_bytes(tar.data[: tar.offsets[-1] + 512 + 100])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        salvaged_code, _, _ = _run(
            ["extract", str(path), "--salvage", *abort_on, "-d", str(tmp_path / "a")]
        )
        plain_code, _, _ = _run(
            ["extract", str(path), *abort_on, "-d", str(tmp_path / "b")]
        )
    assert salvaged_code == plain_code != EXIT_OK
    assert (tmp_path / "a" / name).read_bytes() == tar.contents[name][:100]
    assert not (tmp_path / "b" / name).exists()


def test_stop_on_error_still_stops_under_salvage() -> None:
    err = io.StringIO()
    assert _problem_handling(True, None, err=err, keep_partial=True)[0] == "stop"


def test_test_salvage_tests_found_members(
    damaged: tuple[Path, list[str], int],
) -> None:
    path, _, _ = damaged
    default_code, _, default_err = _run(["test", "-v", str(path)])
    code, _, err = _run(["test", "-v", str(path), "--salvage"])
    assert code == default_code == EXIT_FAIL
    assert err.count("OK   ") > default_err.count("OK   ")


def test_info_salvage_opens_in_salvage_mode(
    damaged: tuple[Path, list[str], int],
) -> None:
    path, _, _ = damaged
    code, out, _ = _run(["info", str(path), "--salvage"])
    assert code == _run(["info", str(path)])[0]
    assert "format:      tar" in out


def test_cat_salvage_reads_a_found_member(
    damaged: tuple[Path, list[str], int], capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    path, names, _ = damaged
    tar = _build(12)
    code = main(["cat", str(path), names[-1], "--salvage"])
    assert capfdbinary.readouterr().out == tar.contents[names[-1]]
    # The damage still ends the run, as it does for a member before it.
    assert code == EXIT_FAIL


@pytest.mark.parametrize("verb", ["list", "test", "extract", "info", "cat", "hash"])
def test_salvage_refuses_stdin(verb: str) -> None:
    code, _, err = _run([verb, "-", "--salvage"])
    assert code == EXIT_USAGE
    assert "--salvage needs a file that can seek" in err
    assert "save the input to a file first" in err


@pytest.mark.skipif(sys.platform == "win32", reason="os.mkfifo is Unix-only")
def test_salvage_refuses_a_named_pipe(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.tar"
    os.mkfifo(fifo)
    code, _, err = _run(["list", str(fifo), "--salvage"])
    assert code == EXIT_USAGE
    assert "--salvage needs a file that can seek" in err


def test_a_reserved_verb_with_salvage_stays_reserved(tmp_path: Path) -> None:
    path = tmp_path / "intact.tar"
    path.write_bytes(_build(2).data)
    code, _, err = _run(["convert", str(path), "--salvage"])
    assert code == EXIT_USAGE
    assert "--salvage" not in err


def test_salvage_lists_and_extracts_the_segments_of_a_damaged_bz2(
    tmp_path: Path,
) -> None:
    from tests.test_single_file_salvage import DATA, _bz2_damaged

    path = tmp_path / "data.txt.bz2"
    path.write_bytes(_bz2_damaged(3))
    code, out, _ = _run(["list", str(path), "--salvage"])
    assert code == EXIT_FAIL
    first, second = [line for line in out.splitlines() if "data.txt" in line][-2:]
    assert FOUND not in first
    assert second.endswith("data.txt.segment-0002  (found by salvage, name unknown)")

    dest = tmp_path / "out"
    code, _, _ = _run(["extract", str(path), "--salvage", "-d", str(dest)])
    assert code == EXIT_FAIL
    [segment] = dest.rglob("data.txt.segment-0002")
    assert DATA.endswith(segment.read_bytes())
