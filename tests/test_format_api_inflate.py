"""``ReaderContext.inflate``: a deflate block a reader decodes itself, which may be cut
short, followed by other bytes, or continue the block before it."""

from __future__ import annotations

import zlib
from typing import Any
from unittest.mock import patch

import pytest

from archivey import ArchiveyConfig, CorruptionError
from archivey.config import ProcessIsolation
from archivey.exceptions import PluginError
from archivey.internal.streams.codecs import decoder_child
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


@pytest.mark.parametrize("isolation", list(ProcessIsolation))
def test_a_size_past_what_zlib_takes(isolation: ProcessIsolation) -> None:
    """A reader may pass a 64-bit size a header states."""
    context = _context(config=ArchiveyConfig(process_isolation=isolation))
    assert context.inflate(zlib.compress(_PLAIN), 2**64) == (_PLAIN, True)


def _chain(blocks: int, seed: bytes) -> tuple[list[bytes], list[bytes]]:
    """Raw deflate blocks, each referring back to the output before it, and that output
    before each one."""
    made, before = [], []
    history = b""
    for number in range(blocks):
        plain = seed + b" block %d " % number * 9
        made.append(_raw(plain, zdict=history))
        before.append(history)
        history = (history + plain)[-32768:]
    return made, before


@pytest.fixture
def streams_counted(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many streams each decoder child had served, at each block given back."""
    counts: list[int] = []
    give_back = decoder_child._Pool.give_back

    def counting(pool: Any, process: Any, stream: object | None = None) -> None:
        give_back(pool, process, stream)
        counts.append(process.served)

    monkeypatch.setattr(decoder_child._Pool, "give_back", counting)
    decoder_child.POOL.close_idle()
    return counts


def test_a_decoder_child_counts_the_blocks_of_one_stream_as_one(
    streams_counted: list[int],
) -> None:
    config = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    context = _context(config=config)
    for seed in (b"a", b"b"):
        for block, before in zip(*_chain(5, seed), strict=True):
            context.inflate(block, 1000, wbits=-15, dictionary=before or None)
    assert streams_counted == [1] * 5 + [2] * 5


def test_a_decoder_child_never_counts_two_streams_as_one(
    streams_counted: list[int],
) -> None:
    """Unrelated blocks count each, and so do the blocks of streams read in turn."""
    config = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    context = _context(config=config)
    for _ in range(3):
        context.inflate(zlib.compress(_PLAIN), 1 << 20)
    assert streams_counted == [1, 2, 3]
    first, second = _chain(3, b"a"), _chain(3, b"b")
    for number in range(3):
        for blocks, before in (first, second):
            context.inflate(
                blocks[number], 1000, wbits=-15, dictionary=before[number] or None
            )
    assert streams_counted == list(range(1, 10))


@pytest.mark.parametrize("size", [0, -1, True, 1.5])
def test_the_size_must_be_a_whole_number_of_1_or_more(size: object) -> None:
    with pytest.raises(PluginError, match="max_size of 1 or more"):
        _context().inflate(zlib.compress(b""), size)  # type: ignore[arg-type]
