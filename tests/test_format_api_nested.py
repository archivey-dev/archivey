"""The plugin API's nested archives: ``ForwardStream.take`` and
``ReaderContext.open_nested``.

The test format, BOXES, holds archives one after another: an 8-digit length and a
one-letter kind (``T`` a tar, ``X`` a tar.xz, ``Z`` a ZIP, ``R`` a RAR, ``7`` a 7z),
then that many bytes of the inner archive. A length of 0 ends it. The walk lists inner
archive ``n``'s members under ``n/``. Each test registers it on a registry restored
afterwards (``boxes`` fixture).
"""

from __future__ import annotations

import gzip
import hashlib
import inspect
import io
import itertools
import lzma
import random
import tarfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveMember,
    ArchiveyConfig,
    ContainerFormat,
    CorruptionError,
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
from archivey.exceptions import PluginError
from archivey.formats import (
    ForwardStream,
    IndexedFormatHandler,
    IndexedReader,
    Magic,
    MemberData,
    MemberDigest,
    MemberRecord,
    MemberSpan,
    ReaderContext,
    ReaderSource,
    SequentialFormatHandler,
    SequentialReader,
    register_format,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.format_adapter import (
    MAX_NESTED_DEPTH,
    _NestedData,
    _outer_copy,
)
from archivey.internal.listing_limits import ListingLimitTracker
from archivey.internal.nesting import NestAccount, NestDraws
from archivey.internal.plugin_registration import registration_scope
from archivey.types import CompressionAlgorithm, SourceProgress
from tests.streams_util import (
    NonSeekableBytesIO,
    lzma_alone_with_filter,
    open_archive_or_pipe,
    open_mode,
)

_KINDS = {
    b"T": ArchiveFormat.TAR,
    b"X": ArchiveFormat(ContainerFormat.TAR, StreamFormat.XZ),
    b"Z": ArchiveFormat.ZIP,
    b"R": ArchiveFormat.RAR,
    b"7": ArchiveFormat.SEVEN_Z,
}


class BoxesReader(SequentialReader):
    # Set by ``test_nested_random_access.py``. ``rename(box, place, name)``: the name a
    # box's member at ``place`` lists under.
    rename: Callable[[int, int, str], str] | None = None
    # Take each box's first two members, then close the iterator.
    first_two_only = False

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
            spans = iter(self._context.open_nested(stream.take(size), kind))
            if self.first_two_only:
                spans = _first_two(spans)
            for place, span in enumerate(spans):
                member = span.member
                rename = type(self).rename
                if rename is not None:
                    member.name = rename(box, place, member.name)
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
        yield from itertools.islice(spans, 2)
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
    with open_archive_or_pipe(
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
@pytest.mark.parametrize(
    ("kind", "magic"),
    [
        (b"7", b"7z\xbc\xaf\x27\x1c"),
        (b"Z", b"PK\x05\x06"),
        (b"R", b"Rar!\x1a\x07\x01\x00"),
    ],
    ids=["7z", "zip", "rar"],
)
def test_a_format_that_needs_seeking_is_refused(kind: bytes, magic: bytes) -> None:
    data = _boxes((kind, magic + bytes(32)))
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
        with open_archive_or_pipe(source, pipe=pipe) as archive:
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
        with open_archive_or_pipe(source, pipe=pipe) as archive:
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
            open_archive_or_pipe(source, pipe=pipe) as archive,
        ):
            for _member, stream in archive.stream_members():
                if stream is not None:
                    stream.read()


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


_NOT_ITS_SUM = MemberDigest("md4-of-ours", bytes(16), hashlib.md5)


class _SumsReader(SequentialReader):
    """``SUMS!``, then one member of 11 bytes that fails its checksum, one that only
    this reader knows (a CRC-32 is listed, and an outer reader checks it too)."""

    def __init__(self, context: ReaderContext) -> None:
        pass

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        stream.read_exact(5)
        # A stream and its size: the read that returns the last byte runs the check.
        member = ArchiveMember(type=MemberType.FILE, name="sums", size=11)
        yield MemberSpan(
            member, data=io.BytesIO(stream.read_exact(11)), digests=(_NOT_ITS_SUM,)
        )


class _SumsHandler(SequentialFormatHandler):
    format = ArchiveFormat(ContainerFormat("sums"), StreamFormat.UNCOMPRESSED)
    magic = (Magic(0, b"SUMS!"),)

    def open_sequential(self, context: ReaderContext) -> _SumsReader:
        return _SumsReader(context)


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize("nested", [False, True], ids=["alone", "nested"])
@pytest.mark.parametrize("streaming", [False, True])
def test_keep_partial_keeps_the_bytes_of_an_inner_failed_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool, streaming: bool
) -> None:
    register_format(_SumsHandler)
    monkeypatch.setitem(_KINDS, b"S", _SumsHandler.format)
    data = b"SUMS!hello world"
    data, name = (_boxes((b"S", data)), "0/sums") if nested else (data, "sums")
    with open_archive(io.BytesIO(data), streaming=streaming) as reader:
        report = reader.extract_all(tmp_path, on_problem="keep_partial")
    (result,) = report.results
    assert isinstance(result.error, CorruptionError)
    assert result.path is not None
    assert result.path.read_bytes() == b"hello world"
    assert result.path.parent == (tmp_path / name).parent
