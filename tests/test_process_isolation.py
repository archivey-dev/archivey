"""``ArchiveyConfig.process_isolation``: under ``NONE`` rapidgzip, the one decoder that
runs in a child process, is not used."""

from __future__ import annotations

import gzip
import warnings
from dataclasses import replace
from pathlib import Path

import pytest

from archivey import open_archive
from archivey.config import (
    AcceleratorMode,
    ArchiveyConfig,
    ProcessIsolation,
)
from archivey.exceptions import ArchiveyUsageError
from archivey.internal.config import StreamConfig
from archivey.internal.streams.codecs.bzip2_codec import _bzip2_wanted
from archivey.internal.streams.codecs.rapidgzip_select import _rapidgzip_wanted

_PAYLOAD = (b"process-isolation payload\n" * 4000) + bytes(range(256)) * 64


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
