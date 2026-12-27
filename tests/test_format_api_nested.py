"""The plugin API's nested archives: ``ForwardStream.take`` and
``ReaderContext.open_nested``.

The test format, BOXES, holds archives one after another: an 8-digit length and a
one-letter kind (``T`` a tar, ``X`` a tar.xz, ``Z`` a ZIP, ``7`` a 7z), then that many bytes of the
inner archive. A length of 0 ends it. The walk lists inner archive ``n``'s members under
``n/``. Each test registers it on a registry restored afterwards (``boxes`` fixture).
"""

from __future__ import annotations

import builtins
import gzip
import inspect
import io
import lzma
import random
import struct
import tarfile
import warnings
import zipfile
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveMember,
    ArchiveyConfig,
    ContainerFormat,
    CorruptionError,
    DiagnosticPolicy,
    FormatPolicy,
    MemberType,
    ResourceLimitError,
    StreamFormat,
    TruncatedError,
    UnsupportedFeatureError,
    open_archive,
)
from archivey.config import DecoderLimits, ListingLimits
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import DiagnosticRaisedError, PluginError
from archivey.formats import (
    ForwardStream,
    IndexedFormatHandler,
    IndexedReader,
    Magic,
    MemberData,
    MemberRecord,
    MemberSpan,
    ReaderContext,
    ReaderSource,
    SequentialFormatHandler,
    SequentialReader,
    register_format,
)
from archivey.internal import base_reader, format_adapter
from archivey.internal.diagnostic_contexts import NameDuplicateContext
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.format_adapter import (
    MAX_NESTED_DEPTH,
    _NestedData,
    _outer_copy,
    _Primed,
    registration_scope,
)
from archivey.internal.listing_limits import ListingLimitTracker
from archivey.internal.nesting import NestAccount, NestDraws
from archivey.types import CompressionAlgorithm, SourceProgress
from tests.streams_util import (
    NonSeekableBytesIO,
    hold_views,
    lzma_alone_with_filter,
    open_mode,
)

_KINDS = {
    b"T": ArchiveFormat.TAR,
    b"X": ArchiveFormat(ContainerFormat.TAR, StreamFormat.XZ),
    b"Z": ArchiveFormat.ZIP,
    b"7": ArchiveFormat.SEVEN_Z,
}


class BoxesReader(SequentialReader):
    # Whether each box's members list under a ``<box>/`` folder; without it, every
    # box lists into one namespace.
    prefix = True
    # ``rename(box, place, name)``: the name a box's member at ``place`` lists under,
    # or ``None`` to drop it from the listing.
    rename: Callable[[int, int, str], str | None] | None = None
    # ``"first2"``: take each box's first two spans, then close the iterator;
    # ``"buffer"``: take all of a box's spans before yielding any.
    consume: str | None = None

    def __init__(self, context: ReaderContext) -> None:
        self._context = context

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        if stream.read_exact(5) != b"BOXES":
            raise CorruptionError("not BOXES")
        box = 0
        while True:
            size = int(stream.read_exact(8))
            if not size:
                return
            kind = _KINDS[stream.read_exact(1)]
            spans: Iterator[MemberSpan] = iter(
                self._context.open_nested(stream.take(size), kind)
            )
            if self.consume == "buffer":
                spans = iter(list(spans))
            elif self.consume == "first2":
                spans = _first_two(spans)
            for place, span in enumerate(spans):
                member = span.member
                rename = type(self).rename
                if rename is not None:
                    name = rename(box, place, member.name)
                    if name is None:
                        continue
                    member.name = name
                    yield span
                    continue
                if not self.prefix:
                    yield span
                    continue
                member.name = f"{box}/{member.name}"
                if member.type is MemberType.HARDLINK and member.link_target:
                    # As the inner archive stores it: archivey normalizes it.
                    member.link_target = f"{box}/{member.link_target}"
                yield span
            box += 1


def _first_two(spans: Iterator[MemberSpan]) -> Iterator[MemberSpan]:
    """The first two of ``spans``, then ``spans`` closed (``open_nested``: stop
    early by closing the iterator)."""
    try:
        for place, span in enumerate(spans):
            yield span
            if place == 1:
                return
    finally:
        close = getattr(spans, "close", None)
        if close is not None:
            close()


class BoxesHandler(SequentialFormatHandler):
    format = ArchiveFormat(ContainerFormat("boxes"), StreamFormat.UNCOMPRESSED)
    magic = (Magic(0, b"BOXES"),)

    def open_sequential(self, context: ReaderContext) -> BoxesReader:
        return BoxesReader(context)


@pytest.fixture
def boxes() -> Iterator[None]:
    with registration_scope():
        register_format(BoxesHandler)
        yield


def _tar(
    members: list[tuple[str, bytes]], *, xz: bool = False, raw: bool = False
) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            if name.endswith("@link"):
                info.name = name.removesuffix("@link")
                info.type = tarfile.LNKTYPE
                info.linkname = data.decode()
                tar.addfile(info)
                continue
            info.size = len(data)
            info.mtime = 1_700_000_000
            tar.addfile(info, io.BytesIO(data))
    data = out.getvalue()
    return lzma.compress(data) if xz else data


def _zip() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("z.txt", b"zip")
    return out.getvalue()


def _boxes(*inner: tuple[bytes, bytes], tail: bytes = b"00000000") -> bytes:
    return (
        b"BOXES"
        + b"".join(b"%08d" % len(data) + kind + data for kind, data in inner)
        + tail
    )


_TWO = _boxes(
    (b"T", _tar([("./etc/conf", b"conf"), ("./etc/hard@link", b"./etc/conf")])),
    (b"X", _tar([("./usr/bin/x", b"x" * 5000), ("./usr/share/y", b"y")], xz=True)),
)
_LISTED = {
    "0/etc/conf": (MemberType.FILE, b"conf"),
    "0/etc/hard": (MemberType.HARDLINK, None),
    "1/usr/bin/x": (MemberType.FILE, b"x" * 5000),
    "1/usr/share/y": (MemberType.FILE, b"y"),
}


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_inner_members_are_listed_and_read_in_one_pass(pipe: bool) -> None:
    source = NonSeekableBytesIO(_TWO) if pipe else io.BytesIO(_TWO)
    with open_archive(
        source, format=BoxesHandler.format, **open_mode(source, streaming=True)
    ) as reader:
        listed = {
            member.name: (member.type, stream.read() if stream else None)
            for member, stream in reader.stream_members()
        }
        assert not reader.diagnostics.retained
    assert listed == _LISTED


@pytest.mark.usefixtures("boxes")
def test_inner_members_open_in_any_order() -> None:
    """Random access: an inner member's data is reached again by walking the outer
    archive, and the inner one, from the start."""
    with open_archive(io.BytesIO(_TWO), format=BoxesHandler.format) as reader:
        members = reader.members()
        assert [m.name for m in members] == list(_LISTED)
        assert [m._member_id for m in members] == [0, 1, 2, 3]
        assert reader.read("1/usr/share/y") == b"y"
        assert reader.read("0/etc/conf") == b"conf"
        assert reader.read("1/usr/bin/x") == b"x" * 5000
        hard = members[1]
        assert hard.link_target == "0/etc/conf"


@pytest.mark.usefixtures("boxes")
def test_an_inner_report_names_the_member_as_the_outer_listing_numbers_it() -> None:
    """A TAR header with an unknown type flag, the third member listed: the inner
    reader counts it as its first, and the report says 2."""
    inner = bytearray(_tar([("odd", b"data")]))
    inner[156:157] = b"Q"
    checksum = sum(inner[:148]) + 8 * 32 + sum(inner[156:512])
    inner[148:156] = b"%06o\0 " % checksum
    data = _boxes((b"T", _tar([("a", b"a"), ("b", b"b")])), (b"T", bytes(inner)))
    with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
        members = reader.members()
        retained = reader.diagnostics.retained
    assert [m.name for m in members] == ["0/a", "0/b", "1/odd"]
    unknown = [d for d in retained if d.code is DiagnosticCode.MEMBER_TYPE_UNKNOWN]
    assert len(unknown) == 1
    assert unknown[0].context.member_id == 2  # type: ignore[attr-defined]
    assert unknown[0] in members[2].diagnostics


@pytest.mark.usefixtures("boxes")
def test_names_are_checked_once_by_the_outer_listing() -> None:
    """A duplicate inside one inner archive, and one across two: each reported once."""
    data = _boxes(
        (b"T", _tar([("a", b"1"), ("a", b"2")])),
        (b"T", _tar([("a", b"3")])),
    )
    with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
        reader.members()
        codes = [d.code for d in reader.diagnostics.retained]
    assert codes.count(DiagnosticCode.MEMBER_NAME_DUPLICATE) == 1


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_duplicate_inside_a_nested_zip_is_reported_once_with_outer_ids(
    pipe: bool,
) -> None:
    """S79-C16: a ZIP inside the archive holds two ``notes.txt``. The outer listing
    reports the duplicate once, by the names and ids the caller sees, from a file and
    from a pipe alike: the inner ZIP's superseded copy takes part (from a file it is
    marked not current before it is listed), and the inner reader's own late check
    (made once its names are final) does not report it a second time."""
    inner_zip = io.BytesIO()
    with zipfile.ZipFile(inner_zip, "w") as archive:
        archive.writestr("notes.txt", b"one")
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("notes.txt", b"two")
    data = _boxes(
        (b"T", _tar([("first.txt", b"first")])),
        (b"Z", inner_zip.getvalue()),
    )
    source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)

    with open_archive(source, format=BoxesHandler.format, pipe=pipe) as reader:
        for _, stream in reader.stream_members():
            if stream is not None:
                stream.read()
        code = DiagnosticCode.MEMBER_NAME_DUPLICATE
        duplicates = [
            item.context.to_dict()
            for item in reader.diagnostics.retained
            if item.code is code
        ]
        assert [
            (item["member_name"], item["earlier_member_id"], item["member_id"])
            for item in duplicates
        ] == [("1/notes.txt", 1, 2)]
        assert reader.diagnostics.counts[code] == 1


def _zip_with_one_name_patched(*, in_directory: bool) -> bytes:
    """Members ``aaaaa`` and ``bbbbb``, the second renamed ``aaaaa`` in the central
    directory only, or in its local header only."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("aaaaa", b"1")
        archive.writestr("bbbbb", b"2")
    raw = bytearray(data.getvalue())
    directory = raw.rfind(b"PK\x01\x02")
    at = (
        raw.find(b"bbbbb", directory)
        if in_directory
        else raw.find(b"bbbbb", raw.find(b"PK\x03\x04", 4), directory)
    )
    raw[at : at + 5] = b"aaaaa"
    return bytes(raw)


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize("in_directory", [True, False], ids=["directory", "local"])
@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_nested_duplicate_is_reported_by_the_names_the_listing_lists(
    pipe: bool, in_directory: bool
) -> None:
    """S79-C16 (review K1): the outer listing reports a duplicate exactly when two of
    the names it lists collide. A nested ZIP read from a pipe lists its local-header
    names (its central directory comes after the members are handed on, and the
    outer reader's own renaming of them cannot be redone), so a name the directory
    alone repeats is not a duplicate there, and one the local headers alone repeat
    is."""
    data = _boxes(
        (b"T", _tar([("first.txt", b"f")])),
        (b"Z", _zip_with_one_name_patched(in_directory=in_directory)),
    )
    source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
    with open_archive(source, format=BoxesHandler.format, pipe=pipe) as reader:
        names = [member.name for member, _ in reader.stream_members()]
        duplicates = []
        for item in reader.diagnostics.retained:
            if item.code is DiagnosticCode.MEMBER_NAME_DUPLICATE:
                context = item.context
                assert isinstance(context, NameDuplicateContext)
                duplicates.append((context.member_name, context.member_id))
    collide = names[1] == names[2]
    assert duplicates == ([(names[2], 2)] if collide else [])


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_nested_zip_reports_the_name_its_listing_keeps(pipe: bool) -> None:
    """A ZIP whose second member's local header says ``bbbbb`` and its directory
    ``aaaaa``. From a file the listing takes the directory's name and the report says
    so. Nested and read from a pipe, the outer listing has already named the member
    by its local header when the directory arrives, and keeps that name: the report
    names the member as listed and says the local header's name is kept."""
    data = _boxes(
        (b"T", _tar([("first.txt", b"f")])),
        (b"Z", _zip_with_one_name_patched(in_directory=True)),
    )
    source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
    with open_archive(source, format=BoxesHandler.format, pipe=pipe) as reader:
        names = []
        for member, stream in reader.stream_members():
            names.append(member.name)
            if stream is not None:
                stream.read()
        reports = [
            item
            for item in reader.diagnostics.retained
            if item.code is DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS
        ]
    assert len(reports) == 1
    listed = names[2].removeprefix("1/")
    assert reports[0].context.to_dict()["member_name"] == listed
    if pipe:
        assert listed == "bbbbb"
        assert "the local header's name is kept" in reports[0].message
        assert "read forward inside another archive" in reports[0].message
    else:
        assert listed == "aaaaa"
        assert "the central directory's name is used" in reports[0].message


def _zip_directory_reversed(copies: int) -> bytes:
    """``copies`` members all named ``a.txt``, the central directory listing them in
    the opposite order to their data."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for number in range(copies):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                archive.writestr("a.txt", b"copy %d" % number)
    raw = data.getvalue()
    end = raw.rindex(b"PK\x05\x06")
    size, offset = struct.unpack_from("<II", raw, end + 12)
    directory = raw[offset : offset + size]
    records: list[bytes] = []
    position = 0
    while position < len(directory):
        name_len, extra_len, comment_len = struct.unpack_from(
            "<HHH", directory, position + 28
        )
        length = 46 + name_len + extra_len + comment_len
        records.append(directory[position : position + length])
        position += length
    return raw[:offset] + b"".join(reversed(records)) + raw[offset + size :]


def _duplicate_pairs_of(reader: Any) -> list[tuple[int | None, int | None]]:
    """(earlier_member_id, member_id) of each ``MEMBER_NAME_DUPLICATE`` kept."""
    pairs: list[tuple[int | None, int | None]] = []
    for item in reader.diagnostics.retained:
        if item.code is DiagnosticCode.MEMBER_NAME_DUPLICATE:
            context = item.context
            assert isinstance(context, NameDuplicateContext)
            pairs.append((context.earlier_member_id, context.member_id))
    return pairs


def _duplicate_pairs(source: Any, **kwargs: Any) -> list[tuple[int, int]]:
    """(earlier_member_id, member_id) of each ``MEMBER_NAME_DUPLICATE``, in report
    order."""
    with open_archive(source, **kwargs) as reader:
        for _, stream in reader.stream_members():
            if stream is not None:
                stream.read()
        pairs: list[tuple[int, int]] = []
        for item in reader.diagnostics.retained:
            if item.code is DiagnosticCode.MEMBER_NAME_DUPLICATE:
                context = item.context
                assert isinstance(context, NameDuplicateContext)
                assert context.earlier_member_id is not None
                assert context.member_id is not None
                pairs.append((context.earlier_member_id, context.member_id))
        return pairs


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize("copies", [2, 3])
def test_a_nested_zip_out_of_data_order_reports_the_pairs_it_reports_alone(
    copies: int,
) -> None:
    """S79-C16 (proof P1): a ZIP whose directory lists its duplicate names in the
    opposite order to their data pairs them in listing order (data order), as every
    listing does. Nested, the same pairs are reported, by the outer ids."""
    inner = _zip_directory_reversed(copies)
    alone = _duplicate_pairs(io.BytesIO(inner))
    assert len(alone) == copies - 1
    data = _boxes((b"T", _tar([("first.txt", b"f")])), (b"Z", inner))
    nested = _duplicate_pairs(io.BytesIO(data), format=BoxesHandler.format)
    assert nested == [(earlier + 1, member + 1) for earlier, member in alone]


@pytest.mark.usefixtures("boxes")
def test_a_nested_zip_out_of_data_order_is_compared_with_the_other_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S79-C16 (review K4, proof P8): the members of a nested ZIP whose directory is
    out of data order are still compared by name with the members listed from
    elsewhere in one namespace, in listing order: a TAR's ``a.txt``, then the ZIP's
    two ``a.txt``: each collides with the one listed before it."""
    monkeypatch.setattr(BoxesReader, "prefix", False)
    data = _boxes((b"T", _tar([("a.txt", b"t")])), (b"Z", _zip_directory_reversed(2)))
    pairs = _duplicate_pairs(io.BytesIO(data), format=BoxesHandler.format)
    assert sorted(pairs) == [(0, 1), (1, 2)]

    # Two such ZIPs: one chain in listing order.
    data = _boxes(
        (b"Z", _zip_directory_reversed(2)), (b"Z", _zip_directory_reversed(2))
    )
    pairs = _duplicate_pairs(io.BytesIO(data), format=BoxesHandler.format)
    assert sorted(pairs) == [(0, 1), (1, 2), (2, 3)]

    # The ZIP, then a TAR's ``a.txt``: it names the ZIP copy listed last (proof
    # P12).
    data = _boxes((b"Z", _zip_directory_reversed(2)), (b"T", _tar([("a.txt", b"t")])))
    pairs = _duplicate_pairs(io.BytesIO(data), format=BoxesHandler.format)
    assert sorted(pairs) == [(0, 1), (1, 2)]


def _duplicate_reports(reader: Any) -> list[tuple[str, int | None]]:
    """(member_name, member_id) of each ``MEMBER_NAME_DUPLICATE`` ``reader`` kept."""
    reports: list[tuple[str, int | None]] = []
    for item in reader.diagnostics.retained:
        if item.code is DiagnosticCode.MEMBER_NAME_DUPLICATE:
            context = item.context
            assert isinstance(context, NameDuplicateContext)
            reports.append((context.member_name, context.member_id))
    return reports


@pytest.mark.usefixtures("boxes")
def test_a_reordered_nested_duplicate_is_not_reported_again_by_a_data_walk() -> None:
    """S79-C16 (proof P2): opening a member listed after a nested ZIP whose directory
    is out of data order walks the archive again; that walk reports the ZIP's pairs
    no second time (only the listing walk reports them)."""
    data = _boxes((b"Z", _zip_directory_reversed(2)), (b"T", _tar([("z.txt", b"z")])))
    with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
        members = reader.members()
        for _ in range(2):
            with reader.open(members[-1]) as stream:
                assert stream.read() == b"z"
        reports = _duplicate_reports(reader)
        assert reports == [("0/a.txt", 1)]
        assert reader.diagnostics.counts[DiagnosticCode.MEMBER_NAME_DUPLICATE] == 1


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_reordered_duplicate_two_levels_down_is_reported_on_the_callers_members(
    monkeypatch: pytest.MonkeyPatch, pipe: bool
) -> None:
    """S79-C16 (proof P3): a ZIP whose directory is out of data order, inside an
    archive that is itself nested: its pairs are reported by the names the caller
    sees and attached to the members the caller holds, as from one level down."""
    monkeypatch.setitem(_KINDS, b"B", BoxesHandler.format)
    middle = _boxes((b"T", _tar([("f.txt", b"f")])), (b"Z", _zip_directory_reversed(2)))
    data = _boxes((b"T", _tar([("g.txt", b"g")])), (b"B", middle))
    source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
    with open_archive(source, format=BoxesHandler.format, pipe=pipe) as reader:
        listed = [(member.name, member) for member, _ in reader.stream_members()]
        reports = _duplicate_reports(reader)
    assert [name for name, _ in listed][2:] == ["1/1/a.txt", "1/1/a.txt"]
    assert len(reports) == 1
    name, member_id = reports[0]
    assert name == "1/1/a.txt"
    assert member_id is not None
    attached = listed[member_id][1].diagnostics
    assert [d.code for d in attached] == [DiagnosticCode.MEMBER_NAME_DUPLICATE]


def _zip_reversed_with_names(*names: str, order: list[int] | None = None) -> bytes:
    """A ZIP of ``names``, its central directory in the opposite order to the data,
    or with ``order``, listing the data's entries in that order."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for number, name in enumerate(names):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                archive.writestr(name, b"copy %d" % number)
    raw = data.getvalue()
    end = raw.rindex(b"PK\x05\x06")
    size, offset = struct.unpack_from("<II", raw, end + 12)
    directory = raw[offset : offset + size]
    records: list[bytes] = []
    position = 0
    while position < len(directory):
        name_len, extra_len, comment_len = struct.unpack_from(
            "<HHH", directory, position + 28
        )
        length = 46 + name_len + extra_len + comment_len
        records.append(directory[position : position + length])
        position += length
    listed = reversed(records) if order is None else [records[i] for i in order]
    return raw[:offset] + b"".join(listed) + raw[offset + size :]


_RENAMES: dict[str, Callable[[int, int, str], str | None]] = {
    # Two inner names that list as one: reported, though the ZIP pairs neither.
    "collide": lambda box, place, name: f"{box}/{name.lstrip('/')}",
    # Two inner duplicates listed apart: not reported.
    "apart": lambda box, place, name: f"{box}/{place}-{name}",
    # The second copy dropped: nothing left to collide with.
    "drop": lambda box, place, name: None if place else f"{box}/{name}",
}


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize("rename", sorted(_RENAMES))
def test_a_reordered_nested_zip_reports_by_the_names_the_listing_lists(
    monkeypatch: pytest.MonkeyPatch, rename: str
) -> None:
    """S79-C16 (proof P4, P5): the duplicates of a nested ZIP whose directory is out
    of data order are reported exactly when two names the outer listing lists
    collide, on members it lists, in listing order."""
    monkeypatch.setattr(BoxesReader, "rename", staticmethod(_RENAMES[rename]))
    names = ("/a.txt", "a.txt") if rename == "collide" else ("a.txt", "a.txt")
    data = _boxes(
        (b"T", _tar([("f.txt", b"f")])), (b"Z", _zip_reversed_with_names(*names))
    )
    with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
        listed = [member.name for member in reader.members()]
        pairs = _duplicate_pairs_of(reader)
    collide = len(listed) == 3 and listed[1] == listed[2]
    assert pairs == ([(1, 2)] if collide else [])
    assert all(None not in pair for pair in pairs)


_REORDERED_ZIP_THEN_TAR = _boxes(
    (b"T", _tar([("f", b"f")])),
    (b"Z", _zip_directory_reversed(2)),
    (b"T", _tar([("z", b"z")])),
)


@pytest.mark.usefixtures("boxes")
def test_a_reordered_nested_duplicate_refuses_again_on_every_listing() -> None:
    """S79-C16 (proof P6): a strict policy refuses a nested ZIP's duplicate (its
    directory out of data order) on every listing, as for a TAR's."""
    config = ArchiveyConfig(
        diagnostic_policy=DiagnosticPolicy(
            raise_on={DiagnosticCode.MEMBER_NAME_DUPLICATE}
        )
    )
    with open_archive(
        io.BytesIO(_REORDERED_ZIP_THEN_TAR), format=BoxesHandler.format, config=config
    ) as reader:
        for _ in range(2):
            with pytest.raises(DiagnosticRaisedError):
                reader.members()


@pytest.mark.usefixtures("boxes")
def test_a_reordered_nested_duplicate_is_paired_alike_after_a_restarted_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S79-C16 (proof P6): a listing walk started over after a failure while the
    ZIP's second copy is listed reports the pair the uninterrupted walk reports."""
    with open_archive(
        io.BytesIO(_REORDERED_ZIP_THEN_TAR), format=BoxesHandler.format
    ) as reader:
        reader.members()
        expected = _duplicate_pairs_of(reader)
    assert expected == [(1, 2)]
    failed: list[bool] = []

    def rename(box: int, place: int, name: str) -> str:
        if box == 1 and place == 1 and not failed:
            failed.append(True)
            raise OSError("transient")
        return f"{box}/{name}"

    monkeypatch.setattr(BoxesReader, "rename", staticmethod(rename))
    with open_archive(
        io.BytesIO(_REORDERED_ZIP_THEN_TAR), format=BoxesHandler.format
    ) as reader:
        with pytest.raises(OSError, match="transient"):
            reader.members()
        assert [member.name for member in reader.members()] == [
            "0/f",
            "1/a.txt",
            "1/a.txt",
            "2/z",
        ]
        assert _duplicate_pairs_of(reader) == expected


@pytest.mark.usefixtures("boxes")
def test_a_reordered_member_is_compared_by_its_exact_name_with_other_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S79-C16 (proof P7): in one namespace, a TAR's file ``a`` and then a ZIP (its
    directory out of data order) holding directory ``a/`` and file ``a``: the ZIP's
    file ``a`` carries a report of its own against the TAR's, as when the ZIP's
    directory is in data order."""
    monkeypatch.setattr(BoxesReader, "prefix", False)
    data = _boxes(
        (b"T", _tar([("a", b"t")])), (b"Z", _zip_reversed_with_names("a/", "a"))
    )
    with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
        members = reader.members()
        assert [member.name for member in members] == ["a", "a/", "a"]
        assert [d.code for d in members[2].diagnostics] == [
            DiagnosticCode.MEMBER_NAME_DUPLICATE
        ]


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize("order", [None, [2, 0, 1]], ids=["in-order", "reordered"])
def test_a_nested_member_has_one_duplicate_report_whatever_its_zips_order(
    monkeypatch: pytest.MonkeyPatch, order: list[int] | None
) -> None:
    """S79-C16 (proof P8): in one namespace, a TAR's file ``a``, then a ZIP holding
    directory ``a/``, file ``a`` and ``y``, its directory in data order or listing
    ``y`` first: each member carries one duplicate report, the same pairs."""
    monkeypatch.setattr(BoxesReader, "prefix", False)
    names = ("a/", "a", "y")
    inner = (
        _zip_reversed_with_names(*names, order=[0, 1, 2])
        if order is None
        else _zip_reversed_with_names(*names, order=order)
    )
    data = _boxes((b"T", _tar([("a", b"t")])), (b"Z", inner))
    with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
        members = reader.members()
        assert sorted(_duplicate_pairs_of(reader)) == [(0, 1), (1, 2)]
        assert [
            sum(d.code is DiagnosticCode.MEMBER_NAME_DUPLICATE for d in m.diagnostics)
            for m in members
        ] == [0, 1, 1, 0]


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize("consume", ["first2", "buffer"])
def test_a_reordered_nested_member_is_reported_however_the_walk_takes_spans(
    monkeypatch: pytest.MonkeyPatch, consume: str
) -> None:
    """S79-C16 (proof P9): a member of a nested ZIP whose directory is out of data
    order is reported against an earlier member of its name when the plugin closes
    the nest's iterator early, or takes all its spans before yielding them."""
    monkeypatch.setattr(BoxesReader, "prefix", False)
    monkeypatch.setattr(BoxesReader, "consume", consume)
    inner = _zip_reversed_with_names("a.txt", "b", "c", order=[1, 0, 2])
    data = _boxes((b"T", _tar([("a.txt", b"t")])), (b"Z", inner))
    with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
        names = [member.name for member in reader.members()]
        assert names[:2] == ["a.txt", "a.txt"]
        assert _duplicate_pairs_of(reader) == [(0, 1)]


@pytest.mark.usefixtures("boxes")
def test_the_walk_resumes_after_the_taken_bytes() -> None:
    """The inner tar ends before its box does: the rest of the box is skipped, and
    the walk reads the next box where it starts."""
    padded = _tar([("a", b"1")]) + b"\0" * 4096
    data = _boxes((b"T", padded), (b"T", _tar([("b", b"2")])))
    with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
        assert [m.name for m in reader.members()] == ["0/a", "1/b"]


@pytest.mark.usefixtures("boxes")
def test_a_cut_inner_archive_raises() -> None:
    data = _TWO[: len(_TWO) - 200]
    with (
        pytest.raises((TruncatedError, CorruptionError)),
        open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader,
    ):
        for _member, stream in reader.stream_members():
            if stream is not None:
                stream.read()


@pytest.mark.usefixtures("boxes")
def test_a_zip_inside_is_read_forward() -> None:
    data = _boxes((b"Z", _zip()))
    with open_archive(
        NonSeekableBytesIO(data), format=BoxesHandler.format, pipe=True
    ) as reader:
        listed = {m.name: s.read() for m, s in reader.stream_members() if s}
    assert listed == {"0/z.txt": b"zip"}


@pytest.mark.usefixtures("boxes")
def test_a_format_that_needs_seeking_is_refused() -> None:
    data = _boxes((b"7", b"7z\xbc\xaf\x27\x1c" + b"\0" * 32))
    with (
        pytest.raises(UnsupportedFeatureError, match="seekable"),
        open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader,
    ):
        reader.members()


def test_open_nested_outside_a_walk_is_refused() -> None:
    caught: list[BaseException] = []

    class Early(BoxesReader):
        def __init__(self, context: ReaderContext) -> None:
            super().__init__(context)
            try:
                context.open_nested(io.BytesIO(b""), ArchiveFormat.TAR)
            except PluginError as exc:
                caught.append(exc)

    class EarlyHandler(BoxesHandler):
        def open_sequential(self, context: ReaderContext) -> BoxesReader:
            return Early(context)

    with registration_scope():
        register_format(EarlyHandler)
        with open_archive(io.BytesIO(_TWO), format=BoxesHandler.format) as reader:
            reader.members()
    assert caught


def test_take_stream_ends_and_hands_back() -> None:
    data = io.BytesIO(b"0123456789")

    def skip(offset: int, n: int) -> None:
        data.read(n)

    forward = ForwardStream(data.read, skip)
    taken = forward.take(4)
    assert taken.read(2) == b"01"
    # The walk moves on: the rest of the taken bytes are skipped.
    assert forward.read(2) == b"45"
    assert forward.offset == 6
    with pytest.raises(PluginError, match="after the walk moved past"):
        taken.read()
    # A sized read after the walk moved on raises too, whatever an earlier read took.
    sized = forward.take(3)
    assert sized.read(1) == b"6"
    forward.read(1)
    with pytest.raises(PluginError, match="after the walk moved past"):
        sized.read(1)
    short = forward.take(10)
    with pytest.raises(TruncatedError):
        short.read()


def _nest(depth: int) -> bytes:
    """A tar inside ``depth`` BOXES layers, each naming BOXES as its inner kind."""
    data = _boxes((b"T", _tar([("a", b"a")])))
    for _ in range(depth - 1):
        data = _boxes((b"B", data))
    return data


@pytest.mark.usefixtures("boxes")
def test_nesting_is_bounded() -> None:
    """A walk that names its own format inside itself is refused past 8 levels of
    nesting, with an archivey error and not Python's recursion limit."""
    _KINDS[b"B"] = BoxesHandler.format
    try:
        # The tar is MAX_NESTED_DEPTH archives deep: read.
        with open_archive(io.BytesIO(_nest(MAX_NESTED_DEPTH))) as reader:
            names = [m.name for m in reader.members()]
        assert names == ["0/" * (MAX_NESTED_DEPTH - 1) + "0/a"]
        for depth in (MAX_NESTED_DEPTH + 1, 400):
            with (
                pytest.raises(UnsupportedFeatureError, match="nested more than 8"),
                open_archive(io.BytesIO(_nest(depth))) as reader,
            ):
                reader.members()
    finally:
        del _KINDS[b"B"]


def test_an_iterator_the_walk_keeps_is_closed_with_the_archive() -> None:
    kept: list[Iterator[MemberSpan]] = []

    class Keeper(BoxesReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            stream.read_exact(5 + 8 + 1)
            spans = self._context.open_nested(
                stream.take(len(_TAR_A)), ArchiveFormat.TAR
            )
            kept.append(spans)
            yield next(spans)

    class KeeperHandler(BoxesHandler):
        def open_sequential(self, context: ReaderContext) -> BoxesReader:
            return Keeper(context)

    with registration_scope():
        register_format(KeeperHandler)
        data = _boxes((b"T", _TAR_A))
        with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
            assert [m.name for m in reader.members()] == ["a"]
            assert inspect.getgeneratorstate(kept[0]) != inspect.GEN_CLOSED
    assert inspect.getgeneratorstate(kept[0]) == inspect.GEN_CLOSED


_TAR_A = _tar([("a", b"a"), ("b", b"b")])


def test_reports_made_while_data_is_read_reach_the_listed_member() -> None:
    """What the inner reader attaches to its member during a read is attached to the
    member the walk yielded, after the reports already there."""
    inner = ArchiveMember(name="x", type=MemberType.FILE, size=1)
    outer = _outer_copy(inner)
    earlier, later = object(), object()
    object.__setattr__(outer, "_diagnostics", (earlier,))

    class Reporting(io.BytesIO):
        def read(self, n: int | None = -1) -> bytes:
            if not inner._diagnostics:
                object.__setattr__(inner, "_diagnostics", (later,))
            return super().read(n)

    collector = DiagnosticCollector()
    data = _NestedData(Reporting(b"x"), collector, 0, inner, outer)  # type: ignore[arg-type]
    assert data.read() == b"x"
    data.close()
    assert outer._diagnostics == (earlier, later)


def test_a_zero_byte_read_or_skip_leaves_an_open_take_alone() -> None:
    data = io.BytesIO(b"0123456789")

    def skip(offset: int, n: int) -> None:
        data.read(n)

    forward = ForwardStream(data.read, skip)
    taken = forward.take(4)
    assert forward.read(0) == b""
    assert forward.read_exact(0) == b""
    forward.skip(0)
    assert forward.offset == 0
    assert taken.read() == b"0123"
    assert forward.read(1) == b"4"


@pytest.mark.parametrize("read_of_take", [0, 3, 10])
@pytest.mark.parametrize("one_pass", [False, True], ids=["random", "pass"])
def test_a_span_with_stored_data_inside_an_open_take_is_the_plugins_fault(
    read_of_take: int, one_pass: bool
) -> None:
    """A walk that yields stored bytes while its last ``take()`` still has bytes left
    has not said where the member's data is. Both ways to read refuse it alike."""
    magic = b"TAKE\0\1"

    class Reader(SequentialReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            assert stream.read(len(magic)) == magic
            taken = stream.take(10)
            taken.read(read_of_take)
            for name in "ab":
                member = ArchiveMember(type=MemberType.FILE, name=name, size=5)
                yield MemberSpan(member, 5)

    class Handler(SequentialFormatHandler):
        format = ArchiveFormat("openTake")
        magic = (Magic(0, b"TAKE\0\1"),)

        def open_sequential(self, context: ReaderContext) -> SequentialReader:
            return Reader()

    def read() -> list[tuple[str, bytes]]:
        with open_archive(io.BytesIO(magic + b"0123456789helloWORLD")) as archive:
            if one_pass:
                return [(m.name, s.read()) for m, s in archive.stream_members() if s]
            return [(m.name, archive.read(m)) for m in archive.members()]

    with registration_scope():
        register_format(Handler)
        if read_of_take == 10:
            # The take was read to its end: the walk stands where the data starts.
            assert read() == [("a", b"hello"), ("b", b"WORLD")]
        else:
            with pytest.raises(
                PluginError,
                match=r"take\(\) still holds \d+ bytes that the walk has not read",
            ):
                read()


@pytest.mark.parametrize(
    ("pipe", "one_pass"),
    # Random access needs a seekable source, so there is no pipe case of it.
    [(False, False), (False, True), (True, True)],
    ids=["random-file", "pass-file", "pass-pipe"],
)
def test_a_span_with_stored_data_after_a_nested_take_starts_at_the_takes_end(
    pipe: bool, one_pass: bool
) -> None:
    """A take handed to ``open_nested`` is finished as far as the plugin goes: it has
    no call left to end it. Stored bytes yielded next start after the taken bytes,
    whatever the inner reader left unread (a tar's end padding)."""
    magic = b"NEST\0\1"
    # Bytes after the tar's end, inside the take, that its reader on a pipe leaves
    # unread.
    inner = _tar([("in.txt", b"inner")]) + b"x" * 70_000

    class Reader(SequentialReader):
        def __init__(self, context: ReaderContext) -> None:
            self._context = context

        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            assert stream.read(len(magic)) == magic
            taken = stream.take(len(inner))
            yield from self._context.open_nested(taken, ArchiveFormat.TAR)
            member = ArchiveMember(type=MemberType.FILE, name="trailer", size=5)
            yield MemberSpan(member, 5)

    class Handler(SequentialFormatHandler):
        format = ArchiveFormat("nestedTake")
        magic = (Magic(0, b"NEST\0\1"),)

        def open_sequential(self, context: ReaderContext) -> SequentialReader:
            return Reader(context)

    data = magic + inner + b"TRAIL"
    with registration_scope():
        register_format(Handler)
        source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
        with open_archive(source, pipe=pipe) as archive:
            if one_pass:
                got = [(m.name, s.read()) for m, s in archive.stream_members() if s]
            else:
                got = [
                    (m.name, archive.read(m)) for m in archive.members() if m.is_file
                ]
    assert got == [("in.txt", b"inner"), ("trailer", b"TRAIL")]


@pytest.mark.parametrize(
    ("pipe", "one_pass"),
    [(False, False), (False, True), (True, True)],
    ids=["random-file", "pass-file", "pass-pipe"],
)
def test_a_span_with_stored_data_after_a_decoded_take_starts_at_the_takes_end(
    pipe: bool, one_pass: bool
) -> None:
    """A take given to ``context.decompress`` is the decoder's to read: the plugin
    cannot tell how much of it the decoder has used. When an inner reader stops before
    the decoder reached the end of its input (bytes after an inner tar's end), stored
    bytes yielded next start after the taken bytes, and the plugin is not blamed for
    what the file holds."""
    magic = b"DECT\0\1"
    # Bytes after the tar's end that do not compress: the inner reader stops before
    # the decoder has taken them all from the take.
    packed = lzma.compress(
        _tar([("in.txt", b"inner")]) + random.Random(3).randbytes(300_000),
        format=lzma.FORMAT_XZ,
    )

    class Reader(SequentialReader):
        def __init__(self, context: ReaderContext) -> None:
            self._context = context

        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            assert stream.read(len(magic)) == magic
            decoded = self._context.decompress(
                stream.take(len(packed)), StreamFormat.XZ
            )
            yield from self._context.open_nested(decoded, ArchiveFormat.TAR)
            member = ArchiveMember(type=MemberType.FILE, name="trailer", size=5)
            yield MemberSpan(member, 5)

    class Handler(SequentialFormatHandler):
        format = ArchiveFormat("decodedTake")
        magic = (Magic(0, b"DECT\0\1"),)

        def open_sequential(self, context: ReaderContext) -> SequentialReader:
            return Reader(context)

    data = magic + packed + b"TRAIL"
    with registration_scope():
        register_format(Handler)
        source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
        with open_archive(source, pipe=pipe) as archive:
            if one_pass:
                got = [(m.name, s.read()) for m, s in archive.stream_members() if s]
            else:
                got = [
                    (m.name, archive.read(m)) for m in archive.members() if m.is_file
                ]
    assert got == [("in.txt", b"inner"), ("trailer", b"TRAIL")]


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("call", ["decompress", "open_nested"])
def test_a_refused_hand_over_leaves_the_take_the_plugins_to_finish(
    pipe: bool, call: str
) -> None:
    """A take that archivey refused to read (``decompress`` or ``open_nested`` raised
    before anything read it) was not taken over: the walk still stands at its start,
    so a stored span yielded next is the plugin's bug, not data after the take."""
    magic = b"REFT\0\1"

    class Reader(SequentialReader):
        def __init__(self, context: ReaderContext) -> None:
            self._context = context

        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            assert stream.read(len(magic)) == magic
            taken = stream.take(10)
            with pytest.raises(UnsupportedFeatureError):
                if call == "decompress":
                    self._context.decompress(taken, StreamFormat.GZIP, one_stream=True)
                else:
                    list(self._context.open_nested(taken, ArchiveFormat.SEVEN_Z))
            member = ArchiveMember(type=MemberType.FILE, name="trailer", size=5)
            yield MemberSpan(member, 5)

    class Handler(SequentialFormatHandler):
        format = ArchiveFormat("refusedTake")
        magic = (Magic(0, b"REFT\0\1"),)

        def open_sequential(self, context: ReaderContext) -> SequentialReader:
            return Reader(context)

    data = magic + b"0123456789" + b"TRAIL"
    with registration_scope():
        register_format(Handler)
        source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
        with (
            pytest.raises(PluginError, match=r"take\(\) still holds 10 bytes"),
            open_archive(source, pipe=pipe) as archive,
        ):
            for _member, stream in archive.stream_members():
                if stream is not None:
                    stream.read()


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_damaged_member_of_a_nested_zip_does_not_end_the_pass(
    boxes: None, pipe: bool
) -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("one", b"first")
        archive.writestr("two", b"DAMAGED")
        archive.writestr("three", b"third")
    inner = out.getvalue().replace(b"DAMAGED", b"damaged")
    data = _boxes((b"Z", inner), (b"T", _tar([("four", b"fourth")])))
    source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
    read: dict[str, bytes | None] = {}
    with open_archive(source, format=BoxesHandler.format, pipe=pipe) as reader:
        for member, stream in reader.stream_members():
            assert stream is not None
            try:
                read[member.name] = stream.read()
            except CorruptionError:
                read[member.name] = None
    assert read == {
        "0/one": b"first",
        "0/two": None,
        "0/three": b"third",
        "1/four": b"fourth",
    }


def test_a_seek_back_in_a_nested_member_counts_the_members_before_it(
    boxes: None,
) -> None:
    """Inside a compressed layer the inner archive is read forward again to go back."""
    big = random.Random(5).randbytes(2 << 20)
    data = gzip.compress(_boxes((b"T", _tar([("big", big), ("small", b"s" * 1000)]))))
    fmt = ArchiveFormat(ContainerFormat("boxes"), StreamFormat.GZIP)
    with (
        open_archive(io.BytesIO(data), format=fmt, seekable_members=True) as reader,
        reader.open("0/small") as stream,
    ):
        stream.read(100)
        stream.seek(0)
        assert stream.read() == b"s" * 1000
        rewinds = [
            d
            for d in reader.diagnostics.retained
            if d.code is DiagnosticCode.STREAM_REWIND_REDECOMPRESSES
            and d.context.codec == "BOXES_GZIP"
        ]
    # The seek is 100 bytes back, which alone is too little to report.
    assert len(rewinds) == 1


def test_an_encrypted_member_of_a_nested_zip_does_not_end_a_pipes_listing(
    boxes: None,
) -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("locked", b"x" * 20)
        archive.writestr("open", b"text")
    inner = bytearray(out.getvalue())
    # The encryption flag of the first member, in both of its headers.
    inner[6] |= 1
    inner[inner.index(b"PK\1\2") + 8] |= 1
    source = NonSeekableBytesIO(_boxes((b"Z", bytes(inner))))
    with open_archive(source, format=BoxesHandler.format, pipe=True) as reader:
        assert [m.name for m in reader.members_report().members] == [
            "0/locked",
            "0/open",
        ]


def test_a_streaming_pass_over_a_file_reads_nested_archives_once(boxes: None) -> None:
    """The walk moves past an inner archive its reader has read, and does not read the
    bytes again."""
    noise = random.Random(1).randbytes(400_000)
    data = _boxes((b"T", _tar([("a", noise)])), (b"T", _tar([("b", noise)])))
    read = 0

    def count(progress: SourceProgress) -> None:
        nonlocal read
        read = progress.bytes_read

    with open_archive(
        io.BytesIO(data),
        format=BoxesHandler.format,
        streaming=True,
        on_source_read=count,
    ) as reader:
        got = {m.name: s.read() for m, s in reader.stream_members() if s is not None}
    assert got == {"0/a": noise, "1/b": noise}
    assert len(data) <= read < len(data) * 1.5


class LinksInDataBoxesReader(BoxesReader):
    """BOXES, but a symlink's target is its data, as CPIO stores it."""

    link_target_in_data = True


class LinksInDataBoxesHandler(BoxesHandler):
    format = ArchiveFormat(
        ContainerFormat("links-in-data-boxes"), StreamFormat.UNCOMPRESSED
    )
    magic = ()

    def open_sequential(self, context: ReaderContext) -> BoxesReader:
        return LinksInDataBoxesReader(context)


def _tar_with_empty_symlink() -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        link = tarfile.TarInfo("sym")
        link.type = tarfile.SYMTYPE
        tar.addfile(link)
        after = tarfile.TarInfo("after.txt")
        after.size = 5
        tar.addfile(after, io.BytesIO(b"after"))
    return out.getvalue()


def test_an_inner_symlink_with_no_target_does_not_end_the_inner_walk() -> None:
    """An outer format whose links keep their target in the data, and an inner TAR
    symlink with an empty target: the span has no data to read the target from, and
    the walk goes on to the inner archive's next member."""
    data = _boxes((b"T", _tar_with_empty_symlink()), (b"T", _tar([("b", b"b")])))
    with registration_scope():
        register_format(LinksInDataBoxesHandler)
        with open_archive(
            io.BytesIO(data), format=LinksInDataBoxesHandler.format
        ) as reader:
            listed = {
                member.name: (member.type, member.link_target, s.read() if s else None)
                for member, s in reader.stream_members()
            }
            retained = reader.diagnostics.retained
    assert listed == {
        "0/sym": (MemberType.SYMLINK, None, None),
        "0/after.txt": (MemberType.FILE, None, b"after"),
        "1/b": (MemberType.FILE, None, b"b"),
    }
    empty = [d for d in retained if d.code is DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE]
    assert len(empty) == 1


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize(
    ("inner", "what"),
    [
        (BoxesHandler.format, "ContainerFormat"),
        # Refused before the reader lookup, so the codec need not be registered.
        (
            ArchiveFormat(ContainerFormat.TAR, StreamFormat("nested-codec")),
            "StreamFormat",
        ),
    ],
    ids=["container", "codec"],
)
def test_a_barred_provider_inside_is_refused(
    monkeypatch: pytest.MonkeyPatch, inner: ArchiveFormat, what: str
) -> None:
    """``providers=`` holds for nested archives. No built-in reader calls open_nested
    yet, so the outer BOXES stands in for one: the open's own check passes it, and the
    plugin format or codec inside it is refused."""
    refusal = FormatPolicy._refusal

    def outer_allowed(self: FormatPolicy, fmt: ArchiveFormat) -> str | None:
        return None if fmt == BoxesHandler.format else refusal(self, fmt)

    monkeypatch.setattr(FormatPolicy, "_refusal", outer_allowed)
    monkeypatch.setitem(_KINDS, b"B", inner)
    data = _boxes((b"B", _boxes((b"T", _tar([("a", b"a")])))))
    if inner == BoxesHandler.format:
        with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
            assert [m.name for m in reader.members()] == ["0/0/a"]
    config = ArchiveyConfig(formats=FormatPolicy(providers={"archivey"}))
    with (
        pytest.raises(
            UnsupportedFeatureError, match=f"plugin for {what}.*no provider="
        ),
        open_archive(io.BytesIO(data), format=BoxesHandler.format, config=config) as r,
    ):
        r.members()


# One nest of archives has one budget for each limit (maintainer ruling, 2026-11-08:
# "charge across the nesting"). Each test below builds a nest of 3 levels in which
# every level alone fits the limit, and all 3 together do not.


class HoldingBoxesReader(BoxesReader):
    """BOXES, but the walk keeps a 400-byte name, charged with ``hold()``, until it
    ends, as a reader keeps a manifest it never yields."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        kept = ArchiveMember(name="m" * 400, type=MemberType.FILE)
        self._context.hold(kept, reason="manifests")
        yield from super().walk(stream)


class HoldingBoxesHandler(BoxesHandler):
    format = ArchiveFormat(ContainerFormat("holding-boxes"), StreamFormat.UNCOMPRESSED)
    magic = ()

    def open_sequential(self, context: ReaderContext) -> BoxesReader:
        return HoldingBoxesReader(context)


@pytest.mark.parametrize(("limit", "refused"), [(1000, True), (1500, False)])
def test_what_inner_levels_keep_counts_against_one_metadata_budget(
    monkeypatch: pytest.MonkeyPatch, limit: int, refused: bool
) -> None:
    """3 levels keep 400 bytes each: 1200 in all, over a 1000-byte limit each level
    alone fits."""
    monkeypatch.setitem(_KINDS, b"H", HoldingBoxesHandler.format)
    data = _boxes((b"H", _boxes((b"H", _boxes((b"T", _tar([("a", b"a")])))))))
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=limit))
    with registration_scope():
        register_format(HoldingBoxesHandler)
        if refused:
            with pytest.raises(
                ResourceLimitError, match="max_metadata_bytes=1000.*inner archive"
            ):
                _names(data, HoldingBoxesHandler.format, config)
            return
        with open_archive(
            io.BytesIO(data), format=HoldingBoxesHandler.format, config=config
        ) as reader:
            assert [m.name for m in reader.members()] == ["0/0/0/a"]
            # The inner levels' charges came off when they closed.
            tracker = reader._listing_tracker  # type: ignore[attr-defined]
            assert tracker._nested_bytes == 0


def test_a_member_the_nest_refuses_to_hold_is_not_drawn_from_the_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 3rd level's held member crosses the nest's 1000 bytes. Only the outermost
    reader draws members from the nest's account (an inner level's members reach the
    outermost listing as its own): it keeps the 1 member the outermost level held."""
    monkeypatch.setitem(_KINDS, b"H", HoldingBoxesHandler.format)
    data = _boxes((b"H", _boxes((b"H", _boxes((b"T", _tar([("a", b"a")])))))))
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=1000))
    accounts: list[NestAccount] = []
    real_init = NestAccount.__init__

    def recording_init(self: NestAccount, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        accounts.append(self)

    monkeypatch.setattr(NestAccount, "__init__", recording_init)
    with registration_scope():
        register_format(HoldingBoxesHandler)
        with pytest.raises(
            ResourceLimitError, match="max_metadata_bytes=1000.*inner archive"
        ):
            _names(data, HoldingBoxesHandler.format, config)
    # One nest, one account, whatever the depth.
    assert len(accounts) == 1
    assert accounts[0].members == 1


def test_a_hold_the_budget_refuses_takes_its_nest_charge_back() -> None:
    """The nest's charge goes first; when the account then refuses the member, the
    outermost tracker keeps nothing of it."""
    limits = ListingLimits(max_members=1, max_metadata_bytes=10_000)
    config = ArchiveyConfig(listing_limits=limits)
    budget = NestDraws(
        NestAccount(lambda: None), root=config, own=config, judges_ratio=True
    )
    outer = ListingLimitTracker(limits, budget=budget)
    inner = ListingLimitTracker(limits, budget=budget, outer=outer)
    inner.hold_member(ArchiveMember(name="a", type=MemberType.FILE), "held")
    charged = outer._nested_bytes
    assert charged > 0
    with pytest.raises(ResourceLimitError, match="max_members"):
        inner.hold_member(ArchiveMember(name="b", type=MemberType.FILE), "held")
    assert budget.account.members == 1
    assert outer._nested_bytes == inner._charged_outward == charged
    inner.leave_nest()
    assert outer._nested_bytes == 0


class ChargingBoxesReader(BoxesReader):
    """BOXES, but the walk keeps a 400-byte name table, charged with
    ``charge_metadata()``, until it ends."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        self._context.charge_metadata(400, what="a name table")
        yield from super().walk(stream)


class ChargingBoxesHandler(BoxesHandler):
    format = ArchiveFormat(ContainerFormat("charging-boxes"), StreamFormat.UNCOMPRESSED)
    magic = ()

    def open_sequential(self, context: ReaderContext) -> BoxesReader:
        return ChargingBoxesReader(context)


@pytest.mark.parametrize(("limit", "refused"), [(1000, True), (1500, False)])
def test_walk_charges_of_inner_levels_count_against_one_metadata_budget(
    monkeypatch: pytest.MonkeyPatch, limit: int, refused: bool
) -> None:
    """3 levels each charge a 400-byte table with ``charge_metadata``: 1200 in all,
    over a 1000-byte limit each level alone fits."""
    monkeypatch.setitem(_KINDS, b"C", ChargingBoxesHandler.format)
    data = _boxes((b"C", _boxes((b"C", _boxes((b"T", _tar([("a", b"a")])))))))
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=limit))
    with registration_scope():
        register_format(ChargingBoxesHandler)
        if refused:
            with pytest.raises(
                ResourceLimitError,
                match="max_metadata_bytes=1000.*inner archive for a name table",
            ):
                _names(data, ChargingBoxesHandler.format, config)
            return
        with open_archive(
            io.BytesIO(data), format=ChargingBoxesHandler.format, config=config
        ) as reader:
            assert [m.name for m in reader.members()] == ["0/0/0/a"]
            # The inner levels' walk charges came off when their walks ended.
            tracker = reader._listing_tracker  # type: ignore[attr-defined]
            assert tracker._nested_bytes == 0


def _names(data: bytes, fmt: ArchiveFormat, config: ArchiveyConfig) -> list[str]:
    with open_archive(io.BytesIO(data), format=fmt, config=config) as reader:
        return [m.name for m in reader.members()]


# lc=3, lp=0, pb=2: the LZMA properties byte xz and 7-Zip write by default.
_LZMA_LCLPPB = (2 * 5 + 0) * 9 + 3


def _lzma_box(kind: bytes, inner: bytes, dict_size: int) -> bytes:
    """One LZMA_BOXES box: ``inner`` as raw LZMA1 with a ``dict_size`` dictionary."""
    packed = lzma.compress(
        inner,
        format=lzma.FORMAT_RAW,
        filters=[{"id": lzma.FILTER_LZMA1, "dict_size": dict_size}],
    )
    properties = bytes([_LZMA_LCLPPB]) + dict_size.to_bytes(4, "little")
    return b"%08d%08d" % (len(packed), len(inner)) + kind + properties + packed


class LzmaBoxesReader(BoxesReader):
    """BOXES, but each box is raw LZMA1 that the walk decodes with
    ``ReaderContext.decompress``, which checks the dictionary the box declares."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        if stream.read_exact(5) != b"BOXES":
            raise CorruptionError("not BOXES")
        box = 0
        while True:
            packed = int(stream.read_exact(8))
            if not packed:
                return
            size = int(stream.read_exact(8))
            kind = _KINDS[stream.read_exact(1)]
            properties = stream.read_exact(5)
            decoded = self._context.decompress(
                stream.take(packed),
                CompressionAlgorithm.LZMA,
                size=size,
                properties=properties,
            )
            for span in self._context.open_nested(decoded, kind):
                span.member.name = f"{box}/{span.member.name}"
                yield span
            box += 1


class LzmaBoxesHandler(BoxesHandler):
    format = ArchiveFormat(ContainerFormat("lzma-boxes"), StreamFormat.UNCOMPRESSED)
    magic = ()

    def open_sequential(self, context: ReaderContext) -> BoxesReader:
        return LzmaBoxesReader(context)


@pytest.mark.parametrize(
    ("limit", "refused"), [(5 * 2**20 // 2, True), (7 * 2**20 // 2, False)]
)
def test_decoders_of_every_level_count_against_one_decoder_memory_budget(
    monkeypatch: pytest.MonkeyPatch, limit: int, refused: bool
) -> None:
    """Each level declares a 1 MiB dictionary, and its decoder runs while the levels
    inside it decode: 3 MiB in all, over a 2.5 MiB limit each level alone fits."""
    monkeypatch.setitem(_KINDS, b"L", LzmaBoxesHandler.format)
    mib = 2**20
    level3 = b"BOXES" + _lzma_box(b"T", _tar([("a", b"a")]), mib) + b"00000000"
    level2 = b"BOXES" + _lzma_box(b"L", level3, mib) + b"00000000"
    data = b"BOXES" + _lzma_box(b"L", level2, mib) + b"00000000"
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=limit))
    with registration_scope():
        register_format(LzmaBoxesHandler)
        if refused:
            with pytest.raises(ResourceLimitError, match="max_decoder_memory="):
                _names(data, LzmaBoxesHandler.format, config)
        else:
            assert _names(data, LzmaBoxesHandler.format, config) == ["0/0/0/a"]


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize(
    ("limit", "refused"), [(5 * 2**20 // 2, True), (7 * 2**20 // 2, False)]
)
def test_xz_levels_count_against_one_decoder_memory_budget(
    monkeypatch: pytest.MonkeyPatch, limit: int, refused: bool
) -> None:
    """The same with xz, whose dictionary liblzma reads and checks itself: a BOXES.xz
    holds a BOXES.xz, which holds a tar.xz, each with a 1 MiB dictionary."""
    monkeypatch.setitem(
        _KINDS, b"W", ArchiveFormat(ContainerFormat("boxes"), StreamFormat.XZ)
    )
    filters = [{"id": lzma.FILTER_LZMA2, "dict_size": 2**20}]

    def xz(data: bytes) -> bytes:
        # The check is named: PyPy's lzma passes the default -1 on to liblzma with a
        # filter chain, which refuses it ("Internal error").
        return lzma.compress(data, check=lzma.CHECK_CRC64, filters=filters)

    level4 = xz(_tar([("a", b"a")]))
    level3 = xz(_boxes((b"X", level4)))
    data = _boxes((b"W", xz(_boxes((b"W", level3)))))
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=limit))
    if refused:
        with pytest.raises(ResourceLimitError, match="max_decoder_memory="):
            _names(data, BoxesHandler.format, config)
    else:
        assert _names(data, BoxesHandler.format, config) == ["0/0/0/a"]


_CODECS = {b"x": StreamFormat.XZ, b"a": StreamFormat.LZMA_ALONE}


class CodecBoxesReader(BoxesReader):
    """BOXES, but each box is compressed on its own (``x`` xz, ``a`` LZMA Alone) and
    decoded with ``ReaderContext.decompress``, whose decoder reads the dictionary
    from the data only when the inner archive is first read."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        if stream.read_exact(5) != b"BOXES":
            raise CorruptionError("not BOXES")
        box = 0
        while True:
            packed = int(stream.read_exact(8))
            if not packed:
                return
            kind = _KINDS[stream.read_exact(1)]
            codec = _CODECS[stream.read_exact(1)]
            decoded = self._context.decompress(stream.take(packed), codec)
            for span in self._context.open_nested(decoded, kind):
                span.member.name = f"{box}/{span.member.name}"
                yield span
            box += 1


class CodecBoxesHandler(BoxesHandler):
    format = ArchiveFormat(ContainerFormat("codec-boxes"), StreamFormat.UNCOMPRESSED)
    magic = ()

    def open_sequential(self, context: ReaderContext) -> BoxesReader:
        return CodecBoxesReader(context)


@pytest.mark.parametrize("codec", [b"x", b"a"], ids=["xz", "alone"])
@pytest.mark.parametrize(
    ("limit", "refused"), [(5 * 2**20 // 2, True), (7 * 2**20 // 2, False)]
)
def test_member_decoders_liblzma_checks_count_against_one_budget(
    monkeypatch: pytest.MonkeyPatch, codec: bytes, limit: int, refused: bool
) -> None:
    """Each level decodes one member with a 1 MiB xz or LZMA Alone dictionary through
    ``ReaderContext.decompress`` and reads an archive from it. The decoder declares
    its dictionary only once it reads its data, after ``open_nested`` is called."""
    monkeypatch.setitem(_KINDS, b"C", CodecBoxesHandler.format)

    def pack(inner: bytes) -> bytes:
        if codec == b"x":
            # The check is named: PyPy's lzma passes the default -1 on to liblzma with a
            # filter chain, which refuses it ("Internal error").
            filters = [{"id": lzma.FILTER_LZMA2, "dict_size": 2**20}]
            return lzma.compress(inner, check=lzma.CHECK_CRC64, filters=filters)
        lzma1 = {"id": lzma.FILTER_LZMA1, "dict_size": 2**20}
        return lzma_alone_with_filter(inner, lzma1)

    def box(kind: bytes, inner: bytes) -> bytes:
        packed = pack(inner)
        return b"BOXES%08d" % len(packed) + kind + codec + packed + b"00000000"

    data = box(b"C", box(b"C", box(b"T", _tar([("a", b"a")]))))
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=limit))
    with registration_scope():
        register_format(CodecBoxesHandler)
        if refused:
            with pytest.raises(ResourceLimitError, match="max_decoder_memory="):
                _names(data, CodecBoxesHandler.format, config)
        else:
            assert _names(data, CodecBoxesHandler.format, config) == ["0/0/0/a"]


def test_a_primed_stream_gives_its_head_then_the_rest() -> None:
    primed = _Primed(b"ab", io.BytesIO(b"cdef"))
    assert primed.read(1) == b"a"
    assert primed.read(3) == b"b"
    assert primed.read() == b"cdef"
    assert primed.read() == b""


def test_a_primed_stream_releases_its_views_of_the_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``RawIOBase.read`` resizes the buffer after ``readinto`` returns. PyPy frees a
    dropped view only at a collection, so a view still alive makes the resize raise
    ``BufferError``. ``hold_views`` keeps every view alive, the cast one included,
    which shows that on CPython too."""
    held = hold_views(monkeypatch, format_adapter)
    primed = _Primed(b"ab", io.BytesIO(b"cdef"))
    for want in (b"ab", b"cdef", b""):
        buffer = bytearray(8)
        n = primed.readinto(buffer)
        del buffer[n:]  # BufferError while a view of it is alive
        assert buffer == want
    assert len(held) == 6  # the view and its cast, for each of the three calls


class PaddedBoxesReader(BoxesReader):
    """BOXES whose kind ``P`` box is padding the walk skips."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        if stream.read_exact(5) != b"BOXES":
            raise CorruptionError("not BOXES")
        box = 0
        while True:
            size = int(stream.read_exact(8))
            if not size:
                return
            letter = stream.read_exact(1)
            if letter == b"P":
                stream.skip(size)
                continue
            for span in self._context.open_nested(stream.take(size), _KINDS[letter]):
                span.member.name = f"{box}/{span.member.name}"
                yield span
            box += 1


class PaddedBoxesHandler(BoxesHandler):
    format = ArchiveFormat(ContainerFormat("padded-boxes"), StreamFormat.UNCOMPRESSED)
    magic = ()

    def open_sequential(self, context: ReaderContext) -> BoxesReader:
        return PaddedBoxesReader(context)


@pytest.mark.parametrize(("max_ratio", "refused"), [(2000.0, True), (None, False)])
def test_every_level_is_held_to_the_ratio_of_the_outermost_archive(
    monkeypatch: pytest.MonkeyPatch, max_ratio: float | None, refused: bool
) -> None:
    """An xz level holds a gzip level, which holds 8 MiB of padding its walk skips.
    Each level decodes less than 2000 times its own input, and the gzip level more
    than 2000 times the bytes the caller handed over."""
    monkeypatch.setitem(
        _KINDS,
        b"G",
        ArchiveFormat(ContainerFormat("padded-boxes"), StreamFormat.GZIP),
    )
    padding = 8 * 2**20
    level3 = gzip.compress(
        b"BOXES"
        + b"%08dP" % padding
        + bytes(padding)
        + b"%08dT" % len(_TAR_A)
        + _TAR_A
        + b"00000000",
        mtime=0,
    )
    level2 = lzma.compress(_boxes((b"G", level3)))
    data = _boxes((b"X", level2))
    assert padding < 2000 * len(level3)
    assert len(level3) < 2000 * len(level2)
    assert padding > 2000 * len(data)
    monkeypatch.setitem(
        _KINDS, b"X", ArchiveFormat(ContainerFormat("padded-boxes"), StreamFormat.XZ)
    )
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(
            max_ratio=max_ratio,
            ratio_activation_threshold=2**20,
            live_ratio_activation_threshold=2**20,
        )
    )
    with registration_scope():
        register_format(PaddedBoxesHandler)
        if refused:
            with pytest.raises(ResourceLimitError, match="max_ratio"):
                _names(data, PaddedBoxesHandler.format, config)
        else:
            names = _names(data, PaddedBoxesHandler.format, config)
            assert names == ["0/0/0/a", "0/0/0/b"]


# An indexed format over the same bytes: the boxes are found by seeking, and an inner
# member's locator says which box holds it.


class IndexedBoxesReader(IndexedReader[tuple[int, int, ArchiveFormat]]):
    def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
        self._source = source
        self._context = context
        self._boxes: list[tuple[int, int, ArchiveFormat]] = []
        offset = 5
        while True:
            size = int(source.read_exact(offset, 8))
            if not size:
                break
            kind = _KINDS[source.read_exact(offset + 8, 1)]
            self._boxes.append((offset + 9, size, kind))
            offset += 9 + size

    def iter_members(self) -> Iterator[MemberRecord[tuple[int, int, ArchiveFormat]]]:
        for box, (start, size, kind) in enumerate(self._boxes):
            data = self._source.view(start, size)
            for span in self._context.open_nested(data, kind):
                member = span.member
                member.name = f"{box}/{member.name}"
                if member.type is MemberType.HARDLINK and member.link_target:
                    member.link_target = f"{box}/{member.link_target}"
                yield MemberRecord(member, (start, size, kind))

    def open_member(
        self, member: ArchiveMember, locator: tuple[int, int, ArchiveFormat]
    ) -> MemberData:
        start, size, kind = locator
        span = next(
            iter(self._context.open_nested(self._source.view(start, size), kind))
        )
        assert span.data is not None
        return MemberData(span.data)


class IndexedBoxesHandler(IndexedFormatHandler):
    format = ArchiveFormat(ContainerFormat("iboxes"), StreamFormat.UNCOMPRESSED)

    def open(self, source: ReaderSource, context: ReaderContext) -> IndexedBoxesReader:
        return IndexedBoxesReader(source, context)


@pytest.fixture
def indexed_boxes() -> Iterator[None]:
    with registration_scope():
        register_format(IndexedBoxesHandler)
        yield


@pytest.mark.usefixtures("indexed_boxes")
def test_an_indexed_reader_lists_and_opens_inner_members() -> None:
    with open_archive(io.BytesIO(_TWO), format=IndexedBoxesHandler.format) as reader:
        members = reader.members()
        assert [m.name for m in members] == list(_LISTED)
        assert [m._member_id for m in members] == [0, 1, 2, 3]
        assert reader.read("1/usr/share/y") == b"y"
        assert reader.read("0/etc/conf") == b"conf"
        assert reader.read("1/usr/bin/x") == b"x" * 5000
        assert reader.read("1/usr/bin/x") == b"x" * 5000
        assert members[1].link_target == "0/etc/conf"
        assert reader.read(members[1]) == b"conf"


@pytest.mark.usefixtures("indexed_boxes")
def test_an_indexed_reader_reports_an_inner_finding_once() -> None:
    inner = bytearray(_tar([("odd", b"data")]))
    inner[156:157] = b"Q"
    checksum = sum(inner[:148]) + 8 * 32 + sum(inner[156:512])
    inner[148:156] = b"%06o\0 " % checksum
    data = _boxes((b"T", _tar([("a", b"a"), ("b", b"b")])), (b"T", bytes(inner)))
    with open_archive(io.BytesIO(data), format=IndexedBoxesHandler.format) as reader:
        members = reader.members()
        for name in ("0/b", "1/odd", "0/a", "1/odd"):
            reader.read(name)
        retained = reader.diagnostics.retained
    unknown = [d for d in retained if d.code is DiagnosticCode.MEMBER_TYPE_UNKNOWN]
    assert len(unknown) == 1
    assert unknown[0].context.member_id == 2  # type: ignore[attr-defined]
    assert unknown[0] in members[2].diagnostics


def test_open_member_of_a_member_from_no_inner_archive_is_refused() -> None:
    class Stray(IndexedBoxesReader):
        def iter_members(
            self,
        ) -> Iterator[MemberRecord[tuple[int, int, ArchiveFormat]]]:
            start, size, kind = self._boxes[0]
            yield MemberRecord(
                ArchiveMember(type=MemberType.FILE, name="plain", size=0),
                (start, size, kind),
            )

    class StrayHandler(IndexedBoxesHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> Stray:
            return Stray(source, context)

    with registration_scope():
        register_format(StrayHandler)
        with (
            open_archive(io.BytesIO(_TWO), format=StrayHandler.format) as reader,
            pytest.raises(PluginError, match="open_nested"),
        ):
            reader.read("plain")


class ReadingBoxesReader(BoxesReader):
    """BOXES, but the walk reads each inner file whole, as a ``.deb`` reads its
    ``control``, and yields it again from those bytes. ``plain`` yields them in a
    ``BytesIO`` instead of through ``ReaderContext.read_nested``."""

    plain = False

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        for span in super().walk(stream):
            if span.data is None:
                yield span
            elif self.plain:
                yield span._replace(data=io.BytesIO(span.data.read()))
            else:
                data, span = self._context.read_nested(span)
                assert data == b"x" * 50_000
                yield span


class ReadingBoxesHandler(BoxesHandler):
    format = ArchiveFormat(ContainerFormat("reading-boxes"), StreamFormat.UNCOMPRESSED)
    magic = ()

    def open_sequential(self, context: ReaderContext) -> BoxesReader:
        return ReadingBoxesReader(context)


@pytest.mark.parametrize("plain", [False, True], ids=["read_nested", "BytesIO"])
def test_inner_data_read_whole_counts_toward_the_listing_once(
    monkeypatch: pytest.MonkeyPatch, plain: bool
) -> None:
    """The inner tar.xz decodes 50 kB of file data. Reading it whole in the walk and
    yielding it again does not count it a second time against ``max_decoded_bytes``;
    the same bytes in a ``BytesIO`` do, as any decoded data the walk yields."""
    monkeypatch.setattr(ReadingBoxesReader, "plain", plain)
    data = _boxes((b"X", _tar([("big", b"x" * 50_000)], xz=True)))
    config = ArchiveyConfig(listing_limits=ListingLimits(max_decoded_bytes=80_000))
    with registration_scope():
        register_format(ReadingBoxesHandler)
        with open_archive(
            io.BytesIO(data), format=ReadingBoxesHandler.format, config=config
        ) as reader:
            if plain:
                with pytest.raises(ResourceLimitError, match="max_decoded_bytes"):
                    reader.members()
                return
            assert [m.name for m in reader.members()] == ["0/big"]
            assert reader.read("0/big") == b"x" * 50_000


@pytest.mark.usefixtures("boxes")
def test_read_nested_refuses_a_span_open_nested_did_not_yield() -> None:
    seen: list[BaseException] = []

    def walk(self: BoxesReader, stream: ForwardStream) -> Iterator[MemberSpan]:
        span = MemberSpan(
            ArchiveMember(name="a", type=MemberType.FILE, size=1),
            data=io.BytesIO(b"a"),
        )
        with pytest.raises(PluginError, match="open_nested") as raised:
            self._context.read_nested(span)
        seen.append(raised.value)
        stream.read_exact(5)
        return
        yield

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(BoxesReader, "walk", walk)
        with open_archive(io.BytesIO(_boxes()), format=BoxesHandler.format) as reader:
            assert reader.members() == []
    assert len(seen) == 1


class BorderBoxesReader(BoxesReader):
    """BOXES whose walk passes ``under`` and ``keep_out`` to ``open_nested`` and
    leaves the names as archivey gives them."""

    under: str | None = None
    keep_out: tuple[str, ...] = ()

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        if stream.read_exact(5) != b"BOXES":
            raise CorruptionError("not BOXES")
        while True:
            size = int(stream.read_exact(8))
            if not size:
                return
            kind = _KINDS[stream.read_exact(1)]
            yield from self._context.open_nested(
                stream.take(size), kind, under=self.under, keep_out=self.keep_out
            )


class BorderBoxesHandler(BoxesHandler):
    format = ArchiveFormat(ContainerFormat("border-boxes"), StreamFormat.UNCOMPRESSED)
    magic = ()

    def open_sequential(self, context: ReaderContext) -> BoxesReader:
        return BorderBoxesReader(context)


def _links_tar(members: list[tuple[str, str, str]]) -> bytes:
    """A tar of ``(name, kind, text)``: kind ``f`` a file holding ``text``, ``d`` a
    directory, ``s`` a symlink to ``text``, ``h`` a hard link to ``text``."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name, kind, text in members:
            info = tarfile.TarInfo(name)
            if kind == "f":
                info.size = len(text)
                tar.addfile(info, io.BytesIO(text.encode()))
                continue
            info.type = {
                "d": tarfile.DIRTYPE,
                "s": tarfile.SYMTYPE,
                "h": tarfile.LNKTYPE,
            }[kind]
            info.linkname = text
            tar.addfile(info)
    return out.getvalue()


@pytest.fixture
def border_boxes(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    with registration_scope():
        register_format(BorderBoxesHandler)
        yield monkeypatch


def _border_listing(
    patch: pytest.MonkeyPatch,
    members: list[tuple[str, str, str]],
    *,
    under: str | None = None,
    keep_out: tuple[str, ...] = (),
) -> list[tuple[str, str | None]]:
    patch.setattr(BorderBoxesReader, "under", under)
    patch.setattr(BorderBoxesReader, "keep_out", keep_out)
    data = _boxes((b"T", _links_tar(members)))
    with open_archive(io.BytesIO(data), format=BorderBoxesHandler.format) as reader:
        return [(m.name, m.link_target) for m in reader.members()]


def test_under_lists_the_inner_members_in_the_folder(
    border_boxes: pytest.MonkeyPatch,
) -> None:
    listed = _border_listing(
        border_boxes,
        [(".", "d", ""), ("a", "f", "a"), ("h", "h", "a"), ("l", "s", "a")],
        under="Payload/",
    )
    assert listed == [
        ("Payload/", None),
        ("Payload/a", None),
        ("Payload/h", "Payload/a"),
        ("Payload/l", "a"),
    ]


@pytest.mark.parametrize(
    ("members", "what"),
    [
        ([("../Bom", "f", "x")], "a member outside Payload/"),
        ([("a\\..\\..\\Bom", "f", "x")], "a member outside Payload/"),
        ([("a", "f", "x"), ("h", "h", "../Bom")], "a hard link to a path outside"),
        # Spelled otherwise, the folder is another one on a case-sensitive system.
        ([("../payload/x", "f", "x")], "a member outside Payload/"),
        # The gap a check of names alone leaves: through the payload's own symlink.
        ([("l", "s", ".."), ("l/Bom", "f", "x")], "under a symlink it made"),
        ([("d", "d", ""), ("d", "s", "..")], "symlink at the path of a directory"),
    ],
    ids=["dotdot", "backslashes", "hard-link", "case", "through-symlink", "shared"],
)
def test_under_refuses_a_member_that_leaves_the_folder(
    border_boxes: pytest.MonkeyPatch, members: list[tuple[str, str, str]], what: str
) -> None:
    with pytest.raises(CorruptionError, match=what):
        _border_listing(border_boxes, members, under="Payload/")


@pytest.mark.parametrize(
    "members",
    [
        [("DEBIAN/control", "f", "x")],
        [("debian/control", "f", "x")],
        [("usr\\..\\DEBIAN/x", "f", "x")],
        [("d", "s", "."), ("d/DEBIAN/control", "f", "x")],
        [("l", "s", "DEBIAN")],
        [("usr/l", "s", "../DEBIAN/control")],
        [("x", "s", "y/DEBIAN/control"), ("y", "s", ".")],
        [("a/b/x", "s", "../DEBIAN"), ("q/h", "h", "a/b/x")],
        [("h", "h", "DEBIAN/control")],
    ],
    ids=[
        "name",
        "case",
        "backslashes",
        "through-symlink",
        "symlink",
        "symlink-dotdot",
        "later-symlink",
        "hard-link-to-symlink",
        "hard-link",
    ],
)
def test_keep_out_refuses_every_way_into_the_folder(
    border_boxes: pytest.MonkeyPatch, members: list[tuple[str, str, str]]
) -> None:
    with pytest.raises(CorruptionError, match="DEBIAN/"):
        _border_listing(border_boxes, members, keep_out=("DEBIAN/",))


def test_keep_out_lists_what_stays_out_as_it_is(
    border_boxes: pytest.MonkeyPatch,
) -> None:
    members = [
        ("usr/lib/libfoo.so.1", "f", "x"),
        ("usr/lib/libfoo.so", "s", "libfoo.so.1"),
        ("usr/share/DEBIAN", "f", "x"),
    ]
    assert _border_listing(border_boxes, members, keep_out=("DEBIAN",)) == [
        ("usr/lib/libfoo.so.1", None),
        ("usr/lib/libfoo.so", "libfoo.so.1"),
        ("usr/share/DEBIAN", None),
    ]


@pytest.mark.parametrize(
    ("under", "keep_out", "match"),
    [
        ("/Payload", (), "relative"),
        ("a/../b", (), "relative"),
        ("", (), "relative"),
        (None, ("../x",), "relative"),
        (None, "DEBIAN/", "not one str"),
    ],
    ids=["rooted", "dotdot", "empty", "keep-out-dotdot", "keep-out-str"],
)
def test_a_folder_that_names_no_folder_of_the_listing_is_a_plugin_bug(
    border_boxes: pytest.MonkeyPatch,
    under: str | None,
    keep_out: Any,
    match: str,
) -> None:
    with pytest.raises(PluginError, match=match):
        _border_listing(border_boxes, [("a", "f", "a")], under=under, keep_out=keep_out)


def test_under_alone_resolves_no_symlink_target(
    border_boxes: pytest.MonkeyPatch,
) -> None:
    """With no folder kept out, no resolution can refuse anything, so none is made
    and none is charged to ``max_members``: 20 chained symlinks inside the folder
    list under a limit of 100 path steps."""
    members = [("x", "f", "x"), ("l0", "s", "x")] + [
        (f"l{i}", "s", f"l{i - 1}/../l{i - 1}") for i in range(1, 20)
    ]
    border_boxes.setattr(BorderBoxesReader, "under", "Payload/")
    data = _boxes((b"T", _links_tar(members)))
    config = ArchiveyConfig(listing_limits=ListingLimits(max_members=100))
    with open_archive(
        io.BytesIO(data), format=BorderBoxesHandler.format, config=config
    ) as reader:
        assert len(reader.members()) == 21


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize("order", ["in-order", "reordered"])
def test_many_same_name_directories_in_a_nested_zip_list_in_linear_steps(
    monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """S79-C16 (proof P10): a nested ZIP of many directory entries with one name
    lists in steps linear in their number whatever the order of its directory. The
    steps counted are the candidates the listing's name lookups visit."""
    count = 2_000
    names = ["d/"] * count
    zip_data = (
        _zip_reversed_with_names(*names)
        if order == "reordered"
        else _zip_reversed_with_names(*names, order=list(range(count)))
    )
    data = _boxes((b"T", _tar([("f", b"f")])), (b"Z", zip_data))
    visited = 0

    def counting_reversed(items: Any) -> Iterator[Any]:
        nonlocal visited
        for item in builtins.reversed(items):
            visited += 1
            yield item

    monkeypatch.setattr(base_reader, "reversed", counting_reversed, raising=False)
    with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
        assert len(reader.members()) == count + 1
    assert visited < 20 * count, visited
