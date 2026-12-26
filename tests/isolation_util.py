"""What the tests of ``ProcessIsolation.NATIVE_DECODERS`` share."""

from __future__ import annotations

import bz2
import lzma
import zlib

import pytest

from archivey import ArchiveyConfig
from archivey.config import ProcessIsolation

ISOLATED = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)


def refuse_decoders_in_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every ``zlib``, ``bz2`` and ``lzma`` decoder made in this process fails the test
    from here on. The decoder children are processes of their own, and keep theirs."""

    def refuse(*args: object, **kwargs: object) -> object:
        pytest.fail("a native decoder was made in the caller's process")

    for module, name in (
        (zlib, "decompressobj"),
        (zlib, "decompress"),
        (bz2, "BZ2Decompressor"),
        (bz2, "decompress"),
        (lzma, "LZMADecompressor"),
        (lzma, "decompress"),
    ):
        monkeypatch.setattr(module, name, refuse)
