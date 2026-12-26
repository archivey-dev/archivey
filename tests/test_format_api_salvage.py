"""A format from outside archivey that goes on past damage: ``ReaderContext.salvage``,
``HeaderSearch`` and ``SequentialFormatHandler.supports_salvage``, through the reader
the plugin guide shows."""

from __future__ import annotations

import gzip
import io
import re
import struct
import typing
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from archivey import ArchiveFormat, ArchiveyConfig, CorruptionError, open_archive
from archivey.config import SalvageLimits
from archivey.diagnostics import (
    DiagnosticCode,
    RegionSkippedContext,
    SalvageScanContext,
)
from archivey.exceptions import PluginError
from archivey.formats import (
    ForwardStream,
    HeaderSearch,
    Magic,
    MemberSpan,
    ReaderContext,
    SalvageWalk,
    SequentialFormatHandler,
    SequentialReader,
    register_format,
)
from archivey.internal.format_adapter import registration_scope
from tests.streams_util import NonSeekableBytesIO

_GUIDE = Path(__file__).parents[1] / "docs" / "adding-a-format.md"
_FILES = {f"f{i}.txt": bytes([65 + i]) * (10 + i) for i in range(5)}
SALVAGE = ArchiveyConfig(salvage=SalvageLimits())


def _guide_readers() -> dict[str, Any]:
    """The names of the guide's one-pass reader and of the one that salvages."""
    blocks = re.findall(
        r"^```python\n(.*?)^```$",
        _GUIDE.read_text(encoding="utf-8"),
        re.MULTILINE | re.DOTALL,
    )
    space: dict[str, Any] = {}
    for has in ("class ToysReader(", "class SalvagingToysReader("):
        (block,) = [block for block in blocks if has in block]
        exec(block, space)  # noqa: S102
    return space


_READERS = _guide_readers()


def _record(code: bytes, name: bytes, body: bytes) -> bytes:
    head = struct.pack("<2scHII", b"TS", code, len(name), len(body), zlib.crc32(body))
    return head + name + body + bytes(-len(body) % 4)


def _toys() -> tuple[bytearray, list[int]]:
    """An archive of ``_FILES``, and where each member's header starts."""
    data = bytearray()
    starts = []
    for name, body in _FILES.items():
        starts.append(len(data))
        data += _record(b"F", name.encode(), body)
    return data + _record(b"E", b"", b""), starts


def _register(
    make: Callable[[ReaderContext], SequentialReader], *, salvages: bool = True
) -> None:
    class ToysHandler(SequentialFormatHandler):
        format = ArchiveFormat("toys")
        extensions = (".toys",)
        magic = (Magic(0, b"TSF"), Magic(0, b"TSE"))
        uses_encoding = True
        supports_salvage = salvages

        def open_sequential(self, context: ReaderContext) -> SequentialReader:
            return make(context)

    register_format(ToysHandler)


@pytest.fixture(autouse=True)
def _scope() -> Iterator[None]:
    with registration_scope():
        yield


def _list(
    data: bytes, config: ArchiveyConfig | None = SALVAGE, **kwargs: Any
) -> tuple[dict[str, bytes], list[tuple[DiagnosticCode, Any]], str | None]:
    """Each member's data, the diagnostics, and the error that ended the listing."""
    with open_archive(io.BytesIO(data), config=config, **kwargs) as archive:
        report = archive.members_report()
        members = {m.name: archive.read(m) for m in report.members}
        found = [(d.code, d.context) for d in archive.diagnostics.retained]
    error = report.error
    return (
        members,
        found,
        None if error is None else f"{type(error).__name__}: {error}",
    )


def test_the_guide_s_salvaging_reader_works_as_written() -> None:
    _register(_READERS["SalvagingToysReader"])
    data, starts = _toys()
    whole = _list(bytes(data))
    assert whole == (_FILES, [], None)
    data[starts[2]] ^= 0xFF
    plain = _list(bytes(data), None)
    assert list(plain[0]) == ["f0.txt", "f1.txt"]
    members, diagnostics, error = _list(bytes(data))
    assert members == {name: body for name, body in _FILES.items() if name != "f2.txt"}
    # The same first error ends the listing, with or without salvage.
    assert error is not None and error == plain[2]
    (skipped,) = [c for _, c in diagnostics if isinstance(c, RegionSkippedContext)]
    assert (skipped.offset, skipped.length) == (starts[2], starts[3] - starts[2])
    found = [c for _, c in diagnostics if isinstance(c, SalvageScanContext)]
    assert [(c.member_name, c.offset, c.confirmed) for c in found] == [
        ("f3.txt", starts[3], True),
        ("f4.txt", starts[4], True),
    ]


def test_a_member_nothing_confirms_does_not_hide_the_ones_in_its_data() -> None:
    """A header found by chance, whose size reaches over real members."""
    _register(_READERS["SalvagingToysReader"])
    data, starts = _toys()
    size = starts[4] - 20 - starts[2] - 14  # ends inside f3.txt
    data[starts[1]] ^= 0xFF
    data[starts[2] : starts[2] + 14] = (
        struct.pack("<2scHII", b"TS", b"F", 1, size, 0) + b"x"
    )
    members, diagnostics, _ = _list_names(bytes(data))
    assert members == ["f0.txt", "x", "f3.txt", "f4.txt"]
    confirmed = {
        c.member_name: c.confirmed
        for _, c in diagnostics
        if isinstance(c, SalvageScanContext)
    }
    assert confirmed == {"x": False, "f3.txt": True, "f4.txt": True}


def _list_names(data: bytes) -> tuple[list[str], list[tuple[Any, Any]], object]:
    with open_archive(io.BytesIO(data), config=SALVAGE) as archive:
        report = archive.members_report()
        found = [(d.code, d.context) for d in archive.diagnostics.retained]
    return [m.name for m in report.members], found, report.error


def test_a_lost_header_in_a_compressed_archive_is_searched_for_too() -> None:
    _register(_READERS["SalvagingToysReader"])
    data, starts = _toys()
    data[starts[1]] ^= 0xFF
    members, _, error = _list(gzip.compress(bytes(data)))
    assert list(members) == ["f0.txt", "f2.txt", "f3.txt", "f4.txt"]
    assert error is not None


def test_a_search_limit_is_named_in_the_walk_s_own_error() -> None:
    """The walk raises the error it kept; archivey adds that a limit stopped it."""
    _register(_READERS["SalvagingToysReader"])
    data, starts = _toys()
    data[starts[1]] ^= 0xFF
    limits = SalvageLimits(max_search_bytes=4)
    members, diagnostics, error = _list(bytes(data), ArchiveyConfig(salvage=limits))
    assert list(members) == ["f0.txt"]
    assert error is not None and "SalvageLimits.max_search_bytes (4)" in error
    assert error.count("max_search_bytes") == 1
    assert [c.reason for _, c in diagnostics] == ["search_limit"]


def test_regions_past_the_report_cap_are_counted_when_the_walk_ends() -> None:
    _register(_READERS["SalvagingToysReader"])
    data, starts = _toys()
    data[starts[1]] ^= 0xFF
    data[starts[3]] ^= 0xFF
    config = ArchiveyConfig(salvage=SalvageLimits(max_reported_regions=1))
    _, diagnostics, _ = _list(bytes(data), config)
    reasons = [c.reason for _, c in diagnostics if isinstance(c, RegionSkippedContext)]
    assert reasons == ["no_header", "report_limit"]


def _asking(asked: list[SalvageWalk | None]) -> type[SequentialReader]:
    class Asking(_READERS["ToysReader"]):  # type: ignore[misc]
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            asked.append(self._context.salvage(stream))
            yield from super().walk(stream)

    return Asking


def test_there_is_no_search_without_the_setting_or_on_data_read_once() -> None:
    asked: list[SalvageWalk | None] = []
    _register(_asking(asked))
    data = bytes(_toys()[0])
    _list(data, None)
    assert asked and set(asked) == {None}
    asked.clear()

    class Box(SequentialReader):
        """An archive of this format inside another one, read through a wrapper."""

        def __init__(self, context: ReaderContext) -> None:
            self._context = context

        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            wrapped = NonSeekableBytesIO(stream.read(len(data) + 3)[3:])
            yield from self._context.open_nested(wrapped, ArchiveFormat("toys"))

    class BoxHandler(SequentialFormatHandler):
        format = ArchiveFormat("toybox")
        magic = (Magic(0, b"BOX"),)
        supports_salvage = True

        def open_sequential(self, context: ReaderContext) -> SequentialReader:
            return Box(context)

    register_format(BoxHandler)
    assert _list(b"BOX" + data)[0] == _FILES
    assert asked and set(asked) == {None}
    asked.clear()
    _list(data)
    assert asked and None not in asked


def test_a_format_without_salvage_support_gets_none_and_reports_it() -> None:
    asked: list[SalvageWalk | None] = []
    _register(_asking(asked), salvages=False)
    members, diagnostics, _ = _list(bytes(_toys()[0]))
    assert members == _FILES
    assert set(asked) == {None}
    assert [code for code, _ in diagnostics] == [DiagnosticCode.SALVAGE_UNAVAILABLE]


def test_lost_start_is_true_only_when_a_name_chose_the_format() -> None:
    asked: list[SalvageWalk | None] = []
    _register(_asking(asked))
    data = bytes(_toys()[0])
    _list(data)
    assert {each.lost_start for each in asked if each} == {False}
    asked.clear()
    _list(data, format="toys")
    assert {each.lost_start for each in asked if each} == {True}


def _searching(search: HeaderSearch, **kwargs: int) -> type[SequentialReader]:
    class Searching(_READERS["ToysReader"]):  # type: ignore[misc]
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            salvage = self._context.salvage(stream)
            assert salvage is not None
            salvage.search(search, **kwargs)
            yield from super().walk(stream)

    return Searching


@pytest.mark.parametrize(
    ("find", "start", "base", "problem"),
    [
        (lambda window, start, stop: stop, 0, 0, "is not a place it was asked about"),
        (lambda window, start, stop: start + 1, 0, 0, "every 4 from 0"),
        (lambda window, start, stop: None, 0, 4, "0 <= base <= start"),
        (lambda window, start, stop: None, -1, 0, "0 <= base <= start"),
    ],
)
def test_a_search_archivey_cannot_run_is_a_plugin_error(
    find: Callable[[bytes, int, int], int | None], start: int, base: int, problem: str
) -> None:
    search = HeaderSearch(find, step=4, max_header_size=13)
    _register(_searching(search, start=start, base=base))
    with pytest.raises(PluginError, match=re.escape(problem)):
        _list(bytes(_toys()[0]))


@pytest.mark.parametrize(("step", "size"), [(0, 4), (8, 4)])
def test_a_header_search_checks_its_own_numbers(step: int, size: int) -> None:
    with pytest.raises(PluginError, match="1 <= step <= max_header_size"):
        HeaderSearch(lambda window, start, stop: None, step, size)


def test_the_error_is_the_walk_s_own_when_no_limit_stopped_the_search() -> None:
    _register(_READERS["SalvagingToysReader"])
    data, starts = _toys()
    data[starts[1]] ^= 0xFF
    with (
        open_archive(io.BytesIO(bytes(data)), config=SALVAGE) as archive,
        pytest.raises(CorruptionError, match=f"no header at offset {starts[1]} "),
    ):
        archive.members()


if typing.TYPE_CHECKING:
    from archivey.internal.salvage import WalkSalvage

    def _walk_salvage_keeps_the_public_shape(walk: WalkSalvage) -> SalvageWalk:
        return walk
