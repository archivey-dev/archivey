"""``ReaderSource``'s helpers for a reader that addresses the archive by offset
(plugin-platform task 0.9, the ISO port): ``view_spans``, ``first_nonzero``,
``max_read_hints`` and ``will_read``, and ``read_progress``."""

from __future__ import annotations

import io
from typing import BinaryIO

import pytest

from archivey.exceptions import TruncatedError
from archivey.formats import DEFAULT_TRAILING_SCAN, ReaderSource
from archivey.internal.sfx import rebased_source
from archivey.internal.streams.streamtools.shared import SharedSource
from tests.streams_util import ShortReadBytesIO

_DATA = bytes(range(256)) * 4


def _source(data: bytes = _DATA) -> tuple[ReaderSource, list[BinaryIO]]:
    """A source over ``data`` that keeps every view it makes, to check they close."""
    views: list[BinaryIO] = []

    def view(start: int, length: int | None) -> BinaryIO:
        end = len(data) if length is None else start + length
        made = io.BytesIO(data[start:end])
        views.append(made)
        return made

    return ReaderSource(view, len(data), None, lambda o, n: data[o : o + n]), views


def test_view_spans_reads_each_span_in_turn_and_zeros_for_none() -> None:
    source, views = _source()
    with source.view_spans([(10, 4), (None, 3), (0, 2)]) as stream:
        assert stream.read() == _DATA[10:14] + bytes(3) + _DATA[0:2]
        stream.seek(5)
        assert stream.read(3) == b"\0\0" + _DATA[0:1]
    assert all(view.closed for view in views)


@pytest.mark.parametrize(
    ("spans", "expected"), [([], b""), ([(3, 5)], _DATA[3:8]), ([(None, 4)], bytes(4))]
)
def test_view_spans_with_no_span_or_one(
    spans: list[tuple[int | None, int]], expected: bytes
) -> None:
    source, _ = _source()
    with source.view_spans(spans) as stream:
        assert stream.read() == expected


def test_view_spans_closes_the_views_it_made_when_one_fails() -> None:
    source, views = _source()

    def failing(start: int, length: int | None) -> BinaryIO:
        if start == 99:
            raise OSError("no view")
        made = io.BytesIO(_DATA[start : start + (length or 0)])
        views.append(made)
        return made

    source = ReaderSource(failing, len(_DATA), None, source.read_at)
    with pytest.raises(OSError, match="no view"):
        source.view_spans([(0, 4), (8, 4), (99, 1)])
    assert len(views) == 2
    assert all(view.closed for view in views)


def test_first_nonzero_finds_the_first_byte_past_zeros() -> None:
    data = b"head" + bytes(5000) + b"x" + bytes(10)
    source, views = _source(data)
    assert source.first_nonzero(4) == 5004  # a position in the source
    assert source.first_nonzero(4, 5000) is None  # the limit stops short of it
    assert source.first_nonzero(5005) is None  # zeros to the end
    assert source.first_nonzero(len(data)) is None
    assert all(view.closed for view in views)


def test_first_nonzero_looks_one_mib_by_default() -> None:
    data = bytes(DEFAULT_TRAILING_SCAN) + b"x"
    source, _ = _source(data)
    assert source.first_nonzero(0) is None
    assert source.first_nonzero(1) == DEFAULT_TRAILING_SCAN


def test_first_nonzero_takes_where_the_archive_ends() -> None:
    """Which changes nothing for an archive that is not a resource of a program."""
    source, _ = _source(b"head" + bytes(10) + b"x")
    assert source.first_nonzero(4, archive_end=4) == 14
    assert source.first_nonzero(4, 10, archive_end=4) is None


def test_file_offset_counts_from_the_file_s_first_byte() -> None:
    source, _ = _source()
    assert source.file_offset(10) == 10
    # Behind a self-extracting stub the source starts at the archive.
    behind = rebased_source(rebased_source(source, 100), 20)
    assert behind.read_at(0, 4) == _DATA[120:124]
    assert behind.file_offset(10) == 130


def test_a_local_source_takes_no_read_hints() -> None:
    source, _ = _source()
    assert source.max_read_hints == 0
    source.will_read(0, 10)  # does nothing


def test_a_source_with_no_progress_callback_gives_no_reporter() -> None:
    source, _ = _source()
    assert source.read_progress("track.bin", 100) is None


@pytest.mark.parametrize("spans", [[(0, 8)], [(0, 2), (2, 6)]], ids=["one", "two"])
def test_view_spans_past_the_end_of_a_source_of_unknown_size_is_truncated(
    spans: list[tuple[int | None, int]],
) -> None:
    # The size is not known, so the short span shows only when it is read: one span
    # raises as two do, rather than ending at an ordinary EOF.
    shared = SharedSource(ShortReadBytesIO(b"ABC"))
    assert shared.size is None
    source = ReaderSource(shared.view, None, None, shared.read_at)
    with source.view_spans(spans) as stream, pytest.raises(TruncatedError):
        stream.read(8)


def test_view_spans_ends_where_a_span_runs_past_the_source() -> None:
    """A span past the end would otherwise move the later spans' bytes into its
    place: the stream ends there instead."""
    data = b"ABCDEFGH" + bytes(92) + b"wxyz"
    source, views = _source(data)
    with source.view_spans([(0, 3), (100, 10), (0, 2)]) as stream:
        assert stream.read() == b"ABCwxyz"
        stream.seek(7)
        assert stream.read(2) == b""
    with source.view_spans([(0, 3), (200, 4), (None, 2)]) as stream:
        assert stream.read() == b"ABC"
    assert all(view.closed for view in views)
