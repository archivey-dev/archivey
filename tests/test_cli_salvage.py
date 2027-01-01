"""``--salvage``: the CLI's verbs read in salvage mode
(``ArchiveyConfig(salvage=SalvageLimits())``).

``list``, ``test``, ``extract``, ``info`` and ``cat`` take the flag before or after
the verb. ``list`` marks each member salvage found; ``extract`` keeps the bytes of a
member whose data fails part-way (``on_problem="keep_partial"``). The exit code is
the one the damage gives without the flag. A pipe is refused: salvage needs a file
that can seek.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import random
import sys
import tarfile
from pathlib import Path

import pytest

from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_USAGE
from archivey.cli.main import main
from tests.conftest import requires_zstd, zstd_backend
from tests.sevenzip_salvage_util import source_files, write_7z
from tests.test_sevenzip_verification_levels import _copy_folder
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


def test_extract_salvage_keeps_a_partial_file(tmp_path: Path) -> None:
    """A TAR cut 100 bytes into its last member's data: ``extract --salvage`` keeps
    those 100 bytes on disk; without the flag the file is removed,
    and so it is under ``--stop-on-error``, which stops the run there."""
    tar = _build(12)
    name = tar.names[-1]
    path = tmp_path / "cut.tar"
    path.write_bytes(tar.data[: tar.offsets[-1] + 512 + 100])
    salvaged_code, _, _ = _run(
        ["extract", str(path), "--salvage", "-d", str(tmp_path / "a")]
    )
    plain_code, _, _ = _run(["extract", str(path), "-d", str(tmp_path / "b")])
    stopped = ["--salvage", "--stop-on-error", "-d", str(tmp_path / "c")]
    assert _run(["extract", str(path), *stopped])[0] == EXIT_FAIL
    assert not (tmp_path / "c" / name).exists()
    assert salvaged_code == plain_code != EXIT_OK
    assert (tmp_path / "a" / name).read_bytes() == tar.contents[name][:100]
    assert not (tmp_path / "b" / name).exists()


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


def test_create_refuses_salvage(tmp_path: Path) -> None:
    path = tmp_path / "intact.tar"
    path.write_bytes(_build(2).data)
    out = tmp_path / "out.zip"
    code, _, err = _run(["create", str(out), str(path), "--salvage"])
    assert code == EXIT_USAGE
    assert "--salvage is for reading an archive" in err
    assert not out.exists()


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


def _text(size: int, seed: int) -> bytes:
    """Words in random order, which deflate compresses to long runs of short codes."""
    rng = random.Random(seed)
    words = [bytes(rng.choices(range(97, 123), k=6)) for _ in range(400)]
    return b" ".join(rng.choices(words, k=size // 7))


def _tar(files: dict[str, bytes], mode: str) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode=mode) as tar:  # type: ignore[call-overload]
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


TEXTS = {f"dir/file{i:02}.txt": _text(6000 + 400 * i, i) for i in range(16)}
MAY_BE_WRONG = "warning: may have wrong contents: "


def _extract(archive: Path, dest: Path, *options: str) -> tuple[int, str, set[str]]:
    """The exit code, what was printed, and the files whose contents differ."""
    code, _, err = _run(["extract", str(archive), "-d", str(dest), *options])
    return (
        code,
        err,
        {
            name
            for name, data in TEXTS.items()
            if (dest / name).exists() and (dest / name).read_bytes() != data
        },
    )


def _named(err: str) -> set[str]:
    return {
        line.removeprefix(MAY_BE_WRONG)
        for line in err.splitlines()
        if line.startswith(MAY_BE_WRONG)
    }


def test_extract_salvage_names_every_file_that_damage_made_wrong(
    tmp_path: Path,
) -> None:
    """Deflate decodes on past the damage, so these files are wrong and raise nothing."""
    data = _tar(TEXTS, "w:gz")
    rng = random.Random(1)
    path = tmp_path / "x.tar.gz"
    seen_wrong = 0
    for trial in range(8):
        raw = bytearray(data)
        at = rng.randrange(len(raw) // 5, len(raw) * 4 // 5)
        raw[at : at + 64] = bytes(b ^ 0xA5 for b in raw[at : at + 64])
        path.write_bytes(raw)
        code, err, wrong = _extract(path, tmp_path / f"out{trial}", "--salvage")
        assert code == EXIT_FAIL
        if "any of " in err:
            continue
        assert wrong <= _named(err)
        # The files well before the damage are right, and not named.
        assert next(iter(TEXTS)) not in _named(err)
        seen_wrong += len(wrong)
    assert seen_wrong


def test_extract_salvage_names_wrong_files_past_a_second_damage(tmp_path: Path) -> None:
    """Salvage goes on with the gzip members past the first damage. No checksum covers
    the files there any more, and one that the second damage made wrong is named."""
    data = _tar(TEXTS, "w")
    step = 20_000
    whole = b"".join(
        gzip.compress(data[i : i + step]) for i in range(0, len(data), step)
    )
    path = tmp_path / "x.tar.gz"
    rng = random.Random(1)
    seen_wrong = 0
    for trial in range(12):
        raw = bytearray(whole)
        half = len(raw) // 2
        for at in (rng.randrange(half // 2, half), rng.randrange(half, half * 8 // 5)):
            raw[at : at + 64] = bytes(b ^ 0xA5 for b in raw[at : at + 64])
        path.write_bytes(raw)
        dest = tmp_path / f"out{trial}"
        _, err, differ = _extract(path, dest, "--salvage")
        if "any of " in err:
            continue
        # A file that was cut short is reported as damaged instead.
        wrong = {n for n in differ if (dest / n).stat().st_size == len(TEXTS[n])}
        assert wrong <= _named(err)
        seen_wrong += len(wrong)
    assert seen_wrong


def test_extract_salvage_says_when_any_file_may_be_wrong(tmp_path: Path) -> None:
    """Only the checksum at the end fails, which does not say where the damage is."""
    raw = bytearray(_tar(TEXTS, "w:gz"))
    raw[-8] ^= 1
    path = tmp_path / "x.tar.gz"
    path.write_bytes(raw)
    code, err, _ = _extract(path, tmp_path / "out", "--salvage")
    assert code == EXIT_FAIL
    assert f"warning: any of {len(TEXTS)} files may have wrong contents" in err
    assert not _named(err)


@pytest.mark.parametrize("mode", ["w:gz", "w:xz", "w:bz2", "w"])
def test_extract_salvage_trusts_the_files_before_a_cut(
    mode: str, tmp_path: Path
) -> None:
    data = _tar(TEXTS, mode)
    path = tmp_path / "x.tar"
    path.write_bytes(data[: len(data) * 7 // 10])
    code, err, _ = _extract(path, tmp_path / "out", "--salvage")
    assert code == EXIT_FAIL
    assert "wrong contents" not in err


def test_extract_without_salvage_and_without_damage_warns_of_nothing(
    tmp_path: Path,
) -> None:
    path = tmp_path / "x.tar.gz"
    path.write_bytes(_tar(TEXTS, "w:gz"))
    code, err, wrong = _extract(path, tmp_path / "whole", "--salvage")
    assert (code, wrong) == (EXIT_OK, set())
    assert "wrong contents" not in err
    raw = bytearray(path.read_bytes())
    raw[-8] ^= 1
    path.write_bytes(raw)
    code, err, _ = _extract(path, tmp_path / "plain")
    assert code == EXIT_FAIL
    assert "wrong contents" not in err


def test_extract_salvage_warns_only_of_files_it_wrote(tmp_path: Path) -> None:
    raw = bytearray(_tar(TEXTS, "w:gz"))
    raw[-8] ^= 1
    path = tmp_path / "x.tar.gz"
    path.write_bytes(raw)
    _, err, _ = _extract(path, tmp_path / "out", "--salvage", max(TEXTS))
    assert "warning: the one file may have wrong contents" in err


def test_extract_salvage_warns_when_a_7z_folder_checksum_fails(tmp_path: Path) -> None:
    """The last file's read fails, and the ones before it share the checksum."""
    path = tmp_path / "x.7z"
    files = {"a": b"first", "b": b"second", "c": b"third"}
    path.write_bytes(_copy_folder(files, folder_crc=1))
    code, err, _ = _extract(path, tmp_path / "out", "--salvage")
    assert code == EXIT_FAIL
    assert "warning: any of 2 files may have wrong contents" in err


def _damaged_in_the_middle() -> bytes:
    raw = bytearray(_tar(TEXTS, "w:gz"))
    at = len(raw) // 2
    raw[at : at + 64] = bytes(b ^ 0xA5 for b in raw[at : at + 64])
    return bytes(raw)


def test_extract_salvage_names_only_the_file_right_before_the_damage(
    tmp_path: Path,
) -> None:
    """A file well before the damage is right, also when it is the last one read."""
    path = tmp_path / "x.tar.gz"
    path.write_bytes(_damaged_in_the_middle())
    _, err, _ = _extract(path, tmp_path / "all", "--salvage")
    assert _named(err)
    first = min(TEXTS)
    _, err, wrong = _extract(path, tmp_path / "one", "--salvage", first)
    assert (tmp_path / "one" / first).read_bytes() == TEXTS[first]
    assert not wrong
    assert "wrong contents" not in err


@requires_zstd()
def test_a_file_that_the_disk_refuses_is_no_sign_of_damage(tmp_path: Path) -> None:
    """Nothing confirms a file in a ``.tar.zst`` without a checksum, and nothing here
    says that one is wrong."""
    zstd = zstd_backend()
    path = tmp_path / "x.tar.zst"
    path.write_bytes(
        zstd.compress(
            _tar({**TEXTS, "x" * 300: b"long name"}, "w"),
            options={zstd.CompressionParameter.checksum_flag: 0},
        )
    )
    code, err, _ = _extract(path, tmp_path / "out", "--salvage")
    assert code == EXIT_FAIL
    assert "1 failed" in err
    assert "wrong contents" not in err


def test_a_dry_run_names_the_files_that_may_be_wrong(tmp_path: Path) -> None:
    path = tmp_path / "x.tar.gz"
    path.write_bytes(_damaged_in_the_middle())
    _, written, _ = _extract(path, tmp_path / "out", "--salvage")
    _, err, _ = _extract(path, tmp_path / "dry", "--salvage", "--dry-run")
    assert "nothing was written" in err
    assert _named(err) == _named(written)
