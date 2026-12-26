"""``ReaderContext.inflate``: a deflate block a reader decodes itself, which may be cut
short, followed by other bytes, or continue the block before it."""

from __future__ import annotations

import zlib
from unittest.mock import patch

import pytest

from archivey import ArchiveyConfig, CorruptionError
from archivey.config import ProcessIsolation
from archivey.exceptions import PluginError
from tests.test_format_api_limits import _context

_PLAIN = b"a compressed table of contents " * 40


def _raw(data: bytes, zdict: bytes = b"") -> bytes:
    made = zlib.compressobj(wbits=-15, zdict=zdict)
    return made.compress(data) + made.flush()


def test_the_start_of_a_stream_and_whether_it_ended() -> None:
    context = _context()
    stored = zlib.compress(_PLAIN)
    assert context.inflate(stored, len(_PLAIN) + 1) == (_PLAIN, True)
    # Bytes after the stream's end are not its concern.
    assert context.inflate(stored + b"next block", 1 << 20) == (_PLAIN, True)
    # A cap below the size, and an input cut short: no error.
    assert context.inflate(stored, 10) == (_PLAIN[:10], False)
    start, ended = context.inflate(stored[:20], 1 << 20)
    assert _PLAIN.startswith(start) and not ended


def test_a_raw_block_that_refers_back_to_the_one_before() -> None:
    context = _context()
    second = _raw(_PLAIN[:100], zdict=_PLAIN)
    done = context.inflate(second, 1000, wbits=-15, dictionary=_PLAIN)
    assert done == (_PLAIN[:100], True)


@pytest.mark.parametrize("isolation", list(ProcessIsolation))
def test_damage_is_corruption(isolation: ProcessIsolation) -> None:
    context = _context(config=ArchiveyConfig(process_isolation=isolation))
    with pytest.raises(CorruptionError, match="deflate data does not decode"):
        context.inflate(b"not a zlib stream", 100)


def test_no_native_decoder_runs_here_when_the_caller_asked_for_none() -> None:
    config = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    context = _context(config=config)
    stored = zlib.compress(_PLAIN)
    with patch.object(zlib, "decompressobj", side_effect=AssertionError("in process")):
        assert context.inflate(stored, 1 << 20) == (_PLAIN, True)


@pytest.mark.parametrize("size", [0, -1, True, 1.5])
def test_the_size_must_be_a_whole_number_of_1_or_more(size: object) -> None:
    with pytest.raises(PluginError, match="max_size of 1 or more"):
        _context().inflate(zlib.compress(b""), size)  # type: ignore[arg-type]
