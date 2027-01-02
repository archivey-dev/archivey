"""The Atheris target callables, run on their seeds without libFuzzer.

A seed that raises outside ``ArchiveyError`` would fail every fuzz run on its
first iteration. These tests are that check, plus the paths the new targets
exist to reach: an SFX payload, a ZIP with no directory, a UDIF refusal, a filter
decode.
"""

from __future__ import annotations

import gzip
import io
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyError,
    ContainerFormat,
    StreamFormat,
    open_archive,
)
from archivey.config import ListingLimits
from archivey.internal.streams.codecs import is_codec_available
from tests.atheris_fuzz import (
    TARGET_NAMES,
    salvage as fuzz_salvage,
    seeds as fuzz_seeds,
    speedups as fuzz_speedups,
)
from tests.atheris_fuzz.oracles import (
    ORACLE_TARGETS,
    _compare,
    _extract,
    _make_accessible,
    extract_diff_one,
    oracle_seeds,
)
from tests.atheris_fuzz.salvage import (
    _SALVAGE_CONFIG,
    SALVAGE_TARGETS,
    SalvageTarget,
    _listing,
    make_salvage_one,
)
from tests.atheris_fuzz.seeds import (
    _compressed_tar_seeds,
    _koly_block,
    _uncompressed_header_sevenzip_archives,
    filter_seeds,
    open_detected_seeds,
    uncompressed_header_spec_names,
)
from tests.atheris_fuzz.speedups import (
    CASES as SPEEDUPS_CASES,
    speedups_one,
    speedups_seeds,
)
from tests.atheris_fuzz.targets import (
    filters_one,
    open_detected_one,
    sevenzip_open_one,
    zip_open_one,
)
from tests.conftest import has_package, requires, requires_zstd, zstd_backend

_PAYLOAD = b"sfx-member\n"


def _stored_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("member.txt", _PAYLOAD)
    return buf.getvalue()


def test_open_detected_reads_a_zip_behind_a_stub() -> None:
    data = b"MZ" + b"\x00" * 128 + _stored_zip()
    open_detected_one(data)
    with open_archive(io.BytesIO(data)) as arc:
        members = [member for member in arc if member.is_file]
        assert [member.name for member in members] == ["member.txt"]
        with arc.open(members[0]) as stream:
            assert stream.read() == _PAYLOAD


@requires("archivey_dmg")
def test_open_detected_refuses_a_udif_image() -> None:
    data = _koly_block()
    open_detected_one(data)
    with (
        pytest.raises(ArchiveyError, match="UDIF"),
        open_archive(io.BytesIO(data)) as arc,
    ):
        list(arc)


def test_open_detected_reads_a_compressed_tar_and_the_gzip_around_it() -> None:
    data = _compressed_tar_seeds()[0]
    open_detected_one(data)
    with open_archive(io.BytesIO(data)) as arc:
        names = [member.name for member in arc if member.is_file]
    assert any(name.endswith("file.txt") for name in names)
    with open_archive(io.BytesIO(data), format="gz") as arc:
        assert any(member.is_file for member in arc)


def test_zip_target_reads_a_stored_archive_both_ways() -> None:
    zip_open_one(_stored_zip())


def test_sevenzip_open_reads_an_uncompressed_header(tmp_path: Path) -> None:
    """A clear next header plus a bounded read must return the member bytes.

    Header compression would hide a coder-field mutation behind a failed
    decompress. These seeds are the ones that keep the coder graph reachable,
    and the open target has to actually decode them. A spec names the package
    its decode needs (``pyppmd``, ``cryptography``). The seed is built either
    way, and the decode below runs only when that package imports. ARM64 is
    required only when this ``7z`` lists the filter.
    """
    built = _uncompressed_header_sevenzip_archives(tmp_path)
    if not built and shutil.which("7z") is None:
        pytest.skip("7z CLI is not on PATH")
    assert [name for name, _blob, _package in built] == uncompressed_header_spec_names()
    for _name, blob, package in built:
        sevenzip_open_one(blob)
        if package is not None and not has_package(package):
            continue
        with open_archive(
            io.BytesIO(blob),
            format=ArchiveFormat.SEVEN_Z,
            password=["", "password"],
        ) as arc:
            files = [member for member in arc if member.is_file]
            assert files
            with arc.open(files[0]) as stream:
                assert stream.read(64)


def test_an_arm64_switch_is_skipped_when_7z_omits_the_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row is gated by ``-m0=ARM64`` in its switches, and the skip is printed.

    ``renamed`` carries that switch under another name. A ``7z`` that does not
    list ARM64 leaves the row out and says so.
    """
    if shutil.which("7z") is None:
        pytest.skip("7z CLI is not on PATH")
    monkeypatch.setattr(fuzz_seeds, "sevenzip_lists_arm64", lambda: False)
    monkeypatch.setattr(
        fuzz_seeds,
        "_UNCOMPRESSED_HEADER_SPECS",
        (
            ("copy", ("-mhc=off", "-m0=Copy"), "one", None),
            ("renamed", ("-mhc=off", "-m0=ARM64", "-m1=Copy"), "one", None),
        ),
    )
    built = _uncompressed_header_sevenzip_archives(tmp_path)
    assert [name for name, _blob, _package in built] == ["copy"]
    assert uncompressed_header_spec_names() == ["copy"]
    assert (
        "7z seed renamed skipped: this 7z does not list the ARM64 filter"
        in capsys.readouterr().err
    )


def test_a_7z_probe_that_does_not_finish_is_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A ``7z i`` that raises is written to stderr and answers false."""
    from tests import conftest

    monkeypatch.setattr(conftest.shutil, "which", lambda _name: "7z")

    def fail(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["7z", "i"], timeout=30)

    monkeypatch.setattr(conftest, "run_7z", fail)
    conftest.sevenzip_lists_arm64.cache_clear()
    try:
        assert conftest.sevenzip_lists_arm64() is False
    finally:
        conftest.sevenzip_lists_arm64.cache_clear()
    assert "7z i did not finish" in capsys.readouterr().err


def test_filter_seeds_stay_inside_the_typed_error_contract() -> None:
    for seed in filter_seeds():
        filters_one(seed)


@requires("archivey_speedups")
def test_the_speedups_target_has_every_kernel_and_reads_its_seeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import archivey_speedups

    assert set(SPEEDUPS_CASES) == set(archivey_speedups.KERNELS)
    seeds = speedups_seeds()
    # The decoders read through ``_push``: each has a seed it reads to the end.
    push = fuzz_speedups._push
    finished = set()

    def recorded(*args: object) -> tuple[bytes, str]:
        outcome = push(*args)  # type: ignore[arg-type]
        if outcome[0] and not outcome[1]:
            finished.add(list(SPEEDUPS_CASES)[seed[0]])
        return outcome

    monkeypatch.setattr(fuzz_speedups, "_push", recorded)
    for seed in seeds:
        speedups_one(seed)
    # Three of them need a package that makes their seeds.
    encoders = {"brotli": "brotli", "lzw": "ncompress", "ppmd": "pyppmd"}
    made = {name for name, package in encoders.items() if find_spec(package)}
    assert finished == {"lzh", "lzx", "zip_legacy"} | made


def test_the_speedups_target_reports_a_panic_and_a_change_with_the_splits() -> None:
    class PanicException(BaseException):
        pass

    def panic() -> None:
        raise PanicException("index out of bounds")

    with pytest.raises(AssertionError, match="panicked: index out of bounds"):
        fuzz_speedups._rust(panic)
    agree = fuzz_speedups._agree
    agree((b"ab", "CorruptDataError"), (b"a", "CorruptDataError"))
    for whole, split in (
        ((b"ab", ""), (b"a", "")),
        ((b"ab", "unfinished"), (b"a", "unfinished")),
        ((b"ab", "CorruptDataError"), (b"b", "CorruptDataError")),
        ((b"ab", "TruncatedDataError"), (b"ab", "")),
    ):
        with pytest.raises(AssertionError):
            agree(whole, split)


def test_the_speedups_target_bounds_a_decoder_that_takes_no_size() -> None:
    """Brotli has no size to stop at, and a small input can ask for gigabytes."""
    asked = []

    class Endless:
        eof = False
        needs_input = False

        def decompress(self, data: bytes, max_length: int) -> bytes:
            asked.append(max_length)
            return bytes(max_length)

    for seed in range(20):
        outcome = fuzz_speedups._push(Endless, b"x", seed, 5000, "")
        assert outcome == (bytes(5000), "limit")
    assert 0 <= min(asked)
    assert max(asked) <= 5001


def test_open_detected_seeds_stay_inside_the_typed_error_contract() -> None:
    for seed in open_detected_seeds():
        open_detected_one(seed)


def test_workflow_sets_a_budget_for_every_atheris_target() -> None:
    text = (
        Path(__file__).resolve().parents[1] / ".github/workflows/atheris-fuzz.yml"
    ).read_text(encoding="utf-8")
    missing = [
        name
        for name in TARGET_NAMES
        if f"ARCHIVEY_FUZZ_BUDGET_{name.upper()}" not in text
    ]
    assert missing == []


def test_soak_workflow_runs_every_accelerator_target() -> None:
    text = (
        Path(__file__).resolve().parents[1]
        / ".github/workflows/accelerator-fuzz-soak.yml"
    ).read_text(encoding="utf-8")
    matrix = next(line for line in text.splitlines() if "target: [" in line)
    accel = [name for name in TARGET_NAMES if name.endswith("_accel")]
    assert accel
    assert [name for name in accel if name not in matrix] == []


@pytest.mark.parametrize("name", sorted(ORACLE_TARGETS))
def test_oracle_targets_agree_on_every_seed(name: str) -> None:
    # Each oracle reads a seed two to four ways; a seed they disagree on would fail
    # every run on its first iteration.
    target = ORACLE_TARGETS[name]
    for seed in oracle_seeds():
        target(seed)


def test_oracle_targets_are_registered() -> None:
    assert set(ORACLE_TARGETS) <= set(TARGET_NAMES)


@pytest.mark.parametrize("spec", SALVAGE_TARGETS, ids=lambda spec: spec[0])
def test_salvage_targets_reach_a_later_segment_and_agree_on_every_seed(
    spec: SalvageTarget,
) -> None:
    name, codec, stream, seeds = spec
    if not is_codec_available(codec):
        pytest.skip(f"{codec.value} is not available")
    assert name in TARGET_NAMES
    target = make_salvage_one(stream)
    format = ArchiveFormat(ContainerFormat.RAW_STREAM, stream)
    later = 0
    for seed in seeds():
        target(seed)
        listing = _listing(seed, format, _SALVAGE_CONFIG)
        later += listing is not None and any(
            "segment-" in name for name, _type, _data in listing[0]
        )
    # The seed with a damaged second unit and the one without its first header.
    assert later >= 2


def test_a_salvage_target_fails_when_salvage_changes_a_default_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    changed = replace(_SALVAGE_CONFIG, listing_limits=ListingLimits(max_members=1))
    monkeypatch.setattr(fuzz_salvage, "_SALVAGE_CONFIG", changed)
    with pytest.raises(AssertionError):
        make_salvage_one(StreamFormat.GZIP)(gzip.compress(_two_member_tar()))


@requires_zstd()
def test_a_salvage_target_allows_a_search_ended_by_the_decoder_memory_limit() -> None:
    """A frame after the damage whose window is over ``max_decoder_memory`` ends
    salvage's search with that error, where the default listing never reaches it."""
    damaged = bytearray(_zstd_frame(b"first" * 100))
    damaged[-1] ^= 1  # its content checksum
    # A checksum flag, a 128 MiB window, and one empty block.
    wide = b"\x28\xb5\x2f\xfd\x04" + bytes([17 << 3]) + b"\x01\0\0" + bytes(4)
    data = bytes(damaged) + wide
    format = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat.ZSTD)
    assert _listing(data, format, _SALVAGE_CONFIG) is None
    make_salvage_one(StreamFormat.ZSTD)(data)


def _zstd_frame(data: bytes) -> bytes:
    zstd = zstd_backend()
    return zstd.compress(data, options={zstd.CompressionParameter.checksum_flag: 1})


def _two_member_tar() -> bytes:
    return _tar_with_modes(("a", 0o644), ("b", 0o644))


def _tar_with_modes(*entries: tuple[str, int]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, mode in entries:
            info = tarfile.TarInfo(name)
            info.mode = mode
            if name.endswith("/"):
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = 1
                tar.addfile(info, io.BytesIO(b"x"))
    return buf.getvalue()


@pytest.mark.parametrize(
    "entries",
    [
        (("{n}", 0o000),),
        (("{n}/", 0o500), ("{n}/f", 0o644)),
    ],
    ids=["unreadable-file", "read-only-dir"],
)
def test_extract_diff_reads_and_removes_restrictive_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entries: tuple[tuple[str, int]]
) -> None:
    # As a user that is not root (CI), a member at mode 000 could not be read, and a
    # read-only directory could not be emptied, so it leaked into the next input.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    # The first byte, the first member name's first letter, picks the policy:
    # ord("a") % 3 == 1, "b" 2, "c" 0, so the three names run all three.
    for n in "abc":
        data = _tar_with_modes(*((name.format(n=n), mode) for name, mode in entries))
        tree, error = _extract(
            data,
            ContainerFormat.TAR,
            streaming=False,
            dest=tmp_path / "check",
            policy="standard",
        )
        assert error is None
        assert tree
        _make_accessible(tmp_path / "check")
        shutil.rmtree(tmp_path / "check")
        extract_diff_one(data)
    assert list(tmp_path.iterdir()) == []


_ROW = (("a", "FILE", None), "0123456789abcdef:1")
_ERR_ROW = (("a", "FILE", None), "ERR:CorruptionError")


def test_compare_flags_a_member_that_fails_in_one_mode_only() -> None:
    with pytest.raises(AssertionError, match="differ at member 0"):
        _compare(
            "t", ContainerFormat.TAR, ([_ROW], True, None), ([_ERR_ROW], True, None)
        )
    with pytest.raises(AssertionError, match="differ at member 0"):
        _compare(
            "t",
            ContainerFormat.TAR,
            ([_ERR_ROW], True, None),
            ([_ROW], True, None),
            second_may_fail=True,
        )
    # A pipe may fail where the seekable read has the bytes.
    _compare(
        "t",
        ContainerFormat.TAR,
        ([_ROW], True, None),
        ([_ERR_ROW], True, None),
        second_may_fail=True,
    )
