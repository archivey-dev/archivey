"""``ArchiveyConfig.process_isolation``: every value decodes the same bytes.

Each fixture is read under the default (``KNOWN_CRASHES``) and ``NONE`` (everything in
this process), and the member contents must match byte for byte. The corpus covers the
stream formats and the containers; archives written by the ``7z`` binary add the codecs
the corpus builders cannot write (Deflate64, PPMd, BCJ filters).
"""

from __future__ import annotations

import gzip
import warnings
from dataclasses import replace
from pathlib import Path

import pytest

from archivey import MemberType, open_archive
from archivey.config import (
    AcceleratorMode,
    ArchiveyConfig,
    DecoderLimits,
    ProcessIsolation,
)
from archivey.exceptions import ArchiveyUsageError
from archivey.internal.config import StreamConfig
from archivey.internal.streams.codecs.bzip2_codec import _bzip2_wanted
from archivey.internal.streams.codecs.decoder_child import POOL
from archivey.internal.streams.codecs.rapidgzip_select import _rapidgzip_wanted
from tests.conftest import importorskip, requires_binary, run_7z
from tests.sample_archives import CORPUS, corpus_archive_path, skip_unless_runnable

_ENTRIES = {"basic", "zip-compression-methods", "large", "compressed", "single-file"}
_PARAMS = [
    pytest.param(entry, key, id=f"{entry.id}-{key}")
    for entry in CORPUS
    if entry.id in _ENTRIES
    for key in entry.formats
    if key != "dir"
]
_PAYLOAD = (b"process-isolation payload\n" * 4000) + bytes(range(256)) * 64


@pytest.fixture(autouse=True)
def _empty_pool():
    POOL.close_idle()
    yield
    POOL.close_idle()


def _contents(
    path: Path,
    isolation: ProcessIsolation,
    decoder_limits: DecoderLimits | None = None,
) -> dict[str, bytes]:
    config = ArchiveyConfig(
        process_isolation=isolation, decoder_limits=decoder_limits or DecoderLimits()
    )
    with open_archive(path, config=config) as ar:
        return {m.name: ar.read(m) for m in ar.members() if m.type is MemberType.FILE}


def _assert_same_under_every_value(path: Path) -> None:
    expected = _contents(path, ProcessIsolation.KNOWN_CRASHES)
    assert expected
    assert _contents(path, ProcessIsolation.NONE) == expected


@pytest.mark.parametrize(("entry", "key"), _PARAMS)
def test_corpus_reads_the_same_under_every_value(entry, key, tmp_path: Path) -> None:
    skip_unless_runnable(entry, key)
    _assert_same_under_every_value(corpus_archive_path(entry, key, tmp_path))


def _7z_write(tmp_path: Path, archive_type: str, switches: list[str]) -> Path:
    src = tmp_path / "payload.bin"
    src.write_bytes(_PAYLOAD)
    (tmp_path / "second.txt").write_bytes(b"second member\n" * 500)
    archive = tmp_path / f"out.{archive_type}"
    result = run_7z(
        ["a", f"-t{archive_type}", *switches, str(archive), src.name]
        + ["second.txt", "-y"],
        cwd=tmp_path,
        text=True,
    )
    if result.returncode != 0 or not archive.is_file():
        pytest.skip(f"7z cannot write {archive_type} {switches}: {result.stderr}")
    return archive


@requires_binary("7z")
@pytest.mark.parametrize(
    ("archive_type", "switches"),
    [
        ("zip", ["-mm=Deflate64"]),
        ("zip", ["-mm=PPMd"]),
        ("zip", ["-mm=BZip2"]),
        ("zip", ["-mm=LZMA"]),
        ("7z", ["-m0=PPMd"]),
        ("7z", ["-m0=Deflate64"]),
        ("7z", ["-m0=BZip2"]),
        ("7z", ["-m0=LZMA"]),
        ("7z", ["-m0=BCJ", "-m1=LZMA2"]),
        ("7z", ["-m0=Delta:4", "-m1=LZMA2", "-ms=off"]),
    ],
    ids=lambda v: v if isinstance(v, str) else "_".join(v),
)
def test_7z_written_archives_read_the_same_under_every_value(
    tmp_path: Path, archive_type: str, switches: list[str]
) -> None:
    if "Deflate64" in str(switches):
        importorskip("inflate64")
    if "PPMd" in str(switches):
        importorskip("pyppmd")
    _assert_same_under_every_value(_7z_write(tmp_path, archive_type, switches))


def test_none_with_rapidgzip_on_is_refused() -> None:
    # A ValueError too, as every refused argument value is (DR-15).
    with pytest.raises(
        ValueError, match=r"use_rapidgzip=ON\).*rapidgzip runs only in a child"
    ) as caught:
        ArchiveyConfig(
            process_isolation=ProcessIsolation.NONE, use_rapidgzip=AcceleratorMode.ON
        )
    assert isinstance(caught.value, ArchiveyUsageError)


@pytest.mark.parametrize("which", ["gzip", "bzip2"])
def test_none_never_picks_rapidgzip_under_auto(which: str) -> None:
    """A stream past the ``AUTO`` size gate, with its size known, would use rapidgzip
    under the default; under ``NONE`` it uses the standard library, and no warning
    says so (``NONE`` is the caller's choice, not a fallback)."""
    big = 1 << 40
    base = StreamConfig(
        seekable=True,
        compressed_input_size=big,
        expected_decompressed_size=big,
    )
    none = replace(base, process_isolation=ProcessIsolation.NONE)
    wanted = _rapidgzip_wanted if which == "gzip" else _bzip2_wanted
    assert wanted(base, available=True)
    assert not wanted(none, available=True)


def test_gzip_under_none_reads_with_no_warning(tmp_path: Path) -> None:
    path = tmp_path / "data.bin.gz"
    path.write_bytes(gzip.compress(_PAYLOAD))
    config = ArchiveyConfig(process_isolation=ProcessIsolation.NONE)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with open_archive(path, config=config) as ar:
            (member,) = ar.members()
            assert ar.read(member) == _PAYLOAD
