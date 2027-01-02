"""Statements in docs/adding-a-format.md that a plugin's author builds on, each run
through a small plugin: what archivey checks on the author's own decoder, and which of
several members with one name is current."""

from __future__ import annotations

import hashlib
import io
import re
import typing
import zlib
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveMember,
    ArchiveyConfig,
    CorruptionError,
    MemberType,
    ResourceLimitError,
    TruncatedError,
    formats,
    open_archive,
)
from archivey.config import DecoderLimits
from archivey.diagnostics import (
    _CODE_CONTEXT_KINDS,
    DiagnosticCode,
    DiagnosticContext,
)
from archivey.formats import (
    CodecHandler,
    IndexedFormatHandler,
    IndexedReader,
    Magic,
    MemberData,
    MemberDigest,
    MemberRecord,
    ReaderContext,
    ReaderSource,
    SequentialReader,
    block_stream,
    register_codec,
    register_format,
)
from archivey.internal.diagnostic_contexts import ArchiveEofContext
from archivey.internal.plugin_registration import registration_scope
from archivey.speedups import SpeedupName
from archivey.testing import SAMPLE_CHECKS, FormatSample
from archivey.types import HashAlgorithm, StreamFormat, Verification

_GUIDE = (Path(__file__).parents[1] / "docs" / "adding-a-format.md").read_text(
    encoding="utf-8"
)
_SIZE = 100_000


class _Sum16:
    def __init__(self) -> None:
        self._total = 0

    def update(self, data: bytes, /) -> None:
        self._total = (self._total + sum(data)) & 0xFFFF

    def digest(self) -> bytes:
        return self._total.to_bytes(2, "big")


class _Ones(io.RawIOBase):
    """The author's own decoder: ``_SIZE`` bytes of 1, whose end marker is checked by
    the read after the last byte."""

    def __init__(self, *, bad_end: bool) -> None:
        self._left = _SIZE
        self._bad_end = bad_end

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: typing.Any, /) -> int:
        if not self._left and self._bad_end:
            raise CorruptionError("no end marker")
        count = min(len(buffer), self._left)
        buffer[:count] = b"\x01" * count
        self._left -= count
        return count


def _plugin(
    *,
    compressed_size: int | None = 10,
    mark: bool = False,
    bad_end: bool = False,
    bounded: bool = False,
) -> type[IndexedFormatHandler]:
    class Reader(IndexedReader[None]):
        def __init__(self, context: ReaderContext) -> None:
            self._context = context

        def iter_members(self) -> Iterator[MemberRecord[None]]:
            member = ArchiveMember(
                type=MemberType.FILE,
                name="ones",
                size=_SIZE,
                compressed_size=compressed_size,
            )
            if mark:
                self._context.mark_checked(member)
            yield MemberRecord(member, None)

        def open_member(self, member: ArchiveMember, locator: None) -> MemberData:
            stored = (_SIZE & 0xFFFF).to_bytes(2, "big")
            return MemberData(
                _Ones(bad_end=bad_end),
                digests=(MemberDigest("sum16", stored, _Sum16),),
                bounded=bounded,
            )

    class Handler(IndexedFormatHandler):
        format = ArchiveFormat("ones")
        magic = (Magic(0, b"ONES"),)

        def open(self, source: ReaderSource, context: ReaderContext) -> Reader:
            return Reader(context)

    return Handler


@pytest.fixture(autouse=True)
def _own_registrations() -> Iterator[None]:
    with registration_scope():
        yield


@pytest.mark.parametrize("compressed_size", [10, None])
def test_an_authors_own_decoder_is_held_to_max_ratio(
    compressed_size: int | None,
) -> None:
    register_format(_plugin(compressed_size=compressed_size))
    limits = DecoderLimits(max_ratio=2, ratio_activation_threshold=100)
    config = ArchiveyConfig(decoder_limits=limits)
    with (
        open_archive(io.BytesIO(b"ONES"), config=config) as archive,
        pytest.raises(ResourceLimitError, match="max_ratio=2"),
    ):
        archive.read("ones")


@pytest.mark.parametrize("mark", [False, True])
def test_mark_checked_raises_verifiable_before_a_digest_is_seen(mark: bool) -> None:
    register_format(_plugin(mark=mark))
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_ratio=None))
    with open_archive(io.BytesIO(b"ONES"), config=config) as archive:
        member = archive.get("ones")
        listed = Verification.CHECKSUM if mark else Verification.LENGTH
        assert member.verifiable is listed
        archive.read(member)
        assert member.verifiable is member.verified is Verification.CHECKSUM


@pytest.mark.parametrize("bounded", [False, True])
def test_bounded_skips_a_decoders_check_after_the_last_byte(bounded: bool) -> None:
    register_format(_plugin(bad_end=True, bounded=bounded))
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_ratio=None))
    with (
        open_archive(io.BytesIO(b"ONES"), config=config) as archive,
        archive.open("ones") as stream,
    ):
        if bounded:
            assert stream.read(_SIZE) == b"\x01" * _SIZE
        else:
            with pytest.raises(CorruptionError, match="no end marker"):
                stream.read(_SIZE)


@pytest.mark.parametrize(
    ("entries", "extracted"),
    [
        pytest.param([("a", b"old", True), ("a", b"new", True)], b"new", id="later"),
        pytest.param([("a", b"live", True), ("a", b"x", False)], b"live", id="marked"),
        pytest.param([("a", b"deleted", False)], None, id="marked-alone"),
        pytest.param([("a", b"deleted", True)], b"deleted", id="unmarked-alone"),
    ],
)
def test_extraction_writes_the_members_that_are_current(
    tmp_path: Path, entries: list[tuple[str, bytes, bool]], extracted: bytes | None
) -> None:
    class Reader(IndexedReader[bytes]):
        def iter_members(self) -> Iterator[MemberRecord[bytes]]:
            for name, data, current in entries:
                member = ArchiveMember(type=MemberType.FILE, name=name, size=len(data))
                if not current:
                    member.is_current = False
                yield MemberRecord(member, data)

        def open_member(self, member: ArchiveMember, locator: bytes) -> MemberData:
            return MemberData(io.BytesIO(locator))

    class Handler(IndexedFormatHandler):
        format = ArchiveFormat("copies")
        magic = (Magic(0, b"COPIES"),)

        def open(self, source: ReaderSource, context: ReaderContext) -> Reader:
            return Reader()

    register_format(Handler)
    with open_archive(io.BytesIO(b"COPIES")) as archive:
        members = archive.members()
        assert [archive.read(member) for member in members] == [e[1] for e in entries]
        archive.extract_all(tmp_path)
    written = tmp_path / "a"
    assert (written.read_bytes() if written.exists() else None) == extracted


def test_the_guides_trailing_data_report_works_as_written() -> None:
    blocks = re.findall(r"^```python\n(.*?)^```$", _GUIDE, re.MULTILINE | re.DOTALL)
    (snippet,) = [block for block in blocks if "first_nonzero(" in block]

    class Reader(IndexedReader[None]):
        def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
            self._source = source
            self._context = context

        def iter_members(self) -> Iterator[MemberRecord[None]]:
            exec(snippet, {"self": self, "end": 4})  # noqa: S102
            yield from ()

        def open_member(self, member: ArchiveMember, locator: None) -> MemberData:
            raise AssertionError("no members")

    class Handler(IndexedFormatHandler):
        format = ArchiveFormat("tail")
        magic = (Magic(0, b"TAIL"),)

        def open(self, source: ReaderSource, context: ReaderContext) -> Reader:
            return Reader(source, context)

    register_format(Handler)
    with open_archive(io.BytesIO(b"TAIL\0\0\0x")) as archive:
        archive.members()
        (found,) = [
            diagnostic
            for diagnostic in archive.diagnostics.retained
            if diagnostic.code is DiagnosticCode.ARCHIVE_TRAILING_DATA
        ]
    assert isinstance(found.context, ArchiveEofContext)
    assert found.context.observed_bytes == 3


def test_the_guide_lists_every_speedup() -> None:
    section = _GUIDE.partition("## Fast decoders from archivey-speedups")[2]
    table = section.partition("| Name | What it decodes |")[2].partition("\n\n")[0]
    names = [
        name
        for row in table.splitlines()
        for name in re.findall(r'`"(\w+)"`', row.split("|")[1] if "|" in row else "")
    ]
    assert sorted(names) == sorted(typing.get_args(SpeedupName))


_BLOCKS = {0: b"onetwo", 1: b"three"}
_IN_BLOCK = {"one": (0, 0, 3), "two": (0, 3, 3), "three": (1, 0, 5)}


@pytest.mark.parametrize("damaged", [None, 0, 1])
def test_a_block_checksum_fails_only_the_members_in_the_block(
    damaged: int | None,
) -> None:
    sums = {index: zlib.crc32(block) for index, block in _BLOCKS.items()}
    if damaged is not None:
        sums[damaged] ^= 1

    class Reader(IndexedReader[str]):
        def __init__(self, context: ReaderContext) -> None:
            self._context = context

        def iter_members(self) -> Iterator[MemberRecord[str]]:
            for name, (_, _, size) in _IN_BLOCK.items():
                member = ArchiveMember(type=MemberType.FILE, name=name, size=size)
                self._context.mark_checked(member)
                yield MemberRecord(member, name)

        def open_member(self, member: ArchiveMember, locator: str) -> MemberData:
            index, start, size = _IN_BLOCK[locator]

            def read_block(_: int) -> bytes:
                if zlib.crc32(_BLOCKS[index]) != sums[index]:
                    raise CorruptionError(f"block {index} does not match its checksum")
                return _BLOCKS[index][start : start + size]

            return MemberData(block_stream(size, size, read_block), checked=True)

    class Handler(IndexedFormatHandler):
        format = ArchiveFormat("blocks")
        magic = (Magic(0, b"BLOCKS"),)

        def open(self, source: ReaderSource, context: ReaderContext) -> Reader:
            return Reader(context)

    register_format(Handler)
    with open_archive(io.BytesIO(b"BLOCKS")) as archive:
        for member in archive.members():
            assert member.verifiable is Verification.CHECKSUM
            index, start, size = _IN_BLOCK[member.name]
            if index == damaged:
                with pytest.raises(CorruptionError, match=f"block {index}"):
                    archive.read(member)
            else:
                assert archive.read(member) == _BLOCKS[index][start : start + size]
                assert member.verified is Verification.CHECKSUM


@pytest.mark.parametrize("seekable_members", [False, True])
def test_a_seekable_plugin_stream_seeks_only_when_the_caller_asks(
    seekable_members: bool,
) -> None:
    class Reader(IndexedReader[None]):
        def iter_members(self) -> Iterator[MemberRecord[None]]:
            yield MemberRecord(
                ArchiveMember(type=MemberType.FILE, name="a", size=5), None
            )

        def open_member(self, member: ArchiveMember, locator: None) -> MemberData:
            return MemberData(io.BytesIO(b"hello"))

    class Handler(IndexedFormatHandler):
        format = ArchiveFormat("seeks")
        magic = (Magic(0, b"SEEKS"),)

        def open(self, source: ReaderSource, context: ReaderContext) -> Reader:
            return Reader()

    register_format(Handler)
    with (
        open_archive(
            io.BytesIO(b"SEEKS"), seekable_members=seekable_members
        ) as archive,
        archive.open("a") as stream,
    ):
        assert stream.seekable() is seekable_members
        if seekable_members:
            stream.seek(2)
            assert stream.read() == b"llo"
        else:
            with pytest.raises(io.UnsupportedOperation):
                stream.seek(2)


def test_the_guide_lists_every_name_once() -> None:
    """The two tables under "The names you need, and the rest" cover the module: a new
    name in ``archivey.formats`` gets a place in one of them."""
    section = _GUIDE.split("### The names you need, and the rest", 1)[1]
    tables = section.split("The other names on this page come from", 1)[0]
    basic, rest = tables.split("The other names are for one kind of format", 1)
    listed = re.findall(r"`(\w+)`", "\n".join(re.findall(r"(?m)^\|.*\|$", rest)))
    # The last row names the diagnostic classes by how they end.
    listed = [name for name in listed if name not in ("Context", "ReaderContext")]
    listed.remove("ProbeContext")
    listed += re.findall(r"(?m)^\| `(\w+)` \|", basic)
    details = {
        name
        for name in formats.__all__
        if name.endswith("Context") and name not in ("ReaderContext", "ProbeContext")
    }
    assert sorted(listed) == sorted(set(formats.__all__) - details)
    assert all(
        issubclass(getattr(formats, name), DiagnosticContext) for name in details
    )


def test_a_plugin_that_imports_the_old_reader_base_still_loads() -> None:
    """Interface 1 had ``FormatReader``, and a package that asks for "1.0" is accepted
    until the major goes up."""
    assert formats.API_VERSION[0] == 1
    assert "FormatReader" not in formats.__all__
    with pytest.warns(DeprecationWarning, match="IndexedReader") as caught:
        from archivey.formats import FormatReader
    assert caught[0].filename == __file__
    assert issubclass(IndexedReader, FormatReader)
    assert issubclass(SequentialReader, FormatReader)
    with pytest.raises(AttributeError, match="no attribute 'NoSuchReader'"):
        getattr(formats, "NoSuchReader")  # noqa: B009


def _snippet(has: str) -> str:
    blocks = re.findall(r"^```python\n(.*?)^```$", _GUIDE, re.MULTILINE | re.DOTALL)
    (found,) = [block for block in blocks if has in block]
    return found


@pytest.mark.parametrize("check", SAMPLE_CHECKS)
def test_the_guides_whole_codec_works_as_written(check: str) -> None:
    exec(_snippet("class XorDecoder"), {"__name__": "guide"})  # noqa: S102
    data = bytes(range(256)) * 300
    file = b"XOR1" + bytes(byte ^ 0xAA for byte in data)
    sample = FormatSample(file, "xor1", {"data": data}, cut_noticed=False)
    SAMPLE_CHECKS[check](sample)


class _PassThrough:
    eof = False
    needs_input = True
    unused_data = b""

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        self.eof = not self.needs_input
        return data

    def end_input(self) -> None:
        self.needs_input = False


def test_the_guides_member_name_works_as_written(tmp_path: Path) -> None:
    exec(_snippet("class XorDecoder"), {"__name__": "guide"})  # noqa: S102
    space: dict[str, type] = {"CodecHandler": CodecHandler}
    exec(_snippet("class DosHandler"), space)  # noqa: S102
    attributes = {
        "stream_format": StreamFormat("dosx"),
        "decompressor": lambda self, call: _PassThrough(),
    }
    register_codec(type("Dos", (space["DosHandler"],), attributes))
    path = tmp_path / "SETUP.EX_"
    for head, name in (
        (b"SZDD\0\0\0\0AE", "SETUP.EXE"),
        (b"", "SETUP.EX_.uncompressed"),
    ):
        path.write_bytes(head)
        with open_archive(path, format="dosx") as archive:
            assert [member.name for member in archive] == [name]


@pytest.mark.parametrize("end", range(4))
def test_the_guides_whole_codec_notices_a_cut_signature(end: int) -> None:
    exec(_snippet("class XorDecoder"), {"__name__": "guide"})  # noqa: S102
    with pytest.raises(TruncatedError):
        open_archive(io.BytesIO(b"XOR1"[:end]), format="xor1").close()


def _one_member(
    member: ArchiveMember, digests: tuple[MemberDigest, ...] = (), filetime: int = 0
) -> type[IndexedFormatHandler]:
    class Reader(IndexedReader[None]):
        def __init__(self, context: ReaderContext) -> None:
            self._context = context

        def iter_members(self) -> Iterator[MemberRecord[None]]:
            if filetime:
                self._context.set_filetime(member, "modified", filetime, source="one")
            yield MemberRecord(member, None)

        def open_member(self, member: ArchiveMember, locator: None) -> MemberData:
            return MemberData(io.BytesIO(b"hello"), digests=digests)

    class Handler(IndexedFormatHandler):
        format = ArchiveFormat("one")
        magic = (Magic(0, b"ONE!"),)

        def open(self, source: ReaderSource, context: ReaderContext) -> Reader:
            return Reader(context)

    return Handler


@pytest.mark.parametrize("good", [True, False])
@pytest.mark.parametrize("where", ["index", "header"])
@pytest.mark.parametrize(
    "name", ["md5", "sha1", "sha224", "sha256", "sha384", "sha512"]
)
def test_archivey_computes_a_hash_algorithm_itself(
    name: str, where: str, good: bool
) -> None:
    stored = hashlib.new(name, b"hello" if good else b"other").digest()
    member = ArchiveMember(type=MemberType.FILE, name="a", size=5)
    if where == "index":
        member.hashes = {HashAlgorithm(name): stored}
    digests = (MemberDigest(name, stored),) if where == "header" else ()
    register_format(_one_member(member, digests))
    with open_archive(io.BytesIO(b"ONE!")) as archive:
        listed = archive.get("a")
        if where == "index":
            assert listed.verifiable is Verification.CHECKSUM
        if not good:
            with pytest.raises(CorruptionError):
                archive.read(listed)
            return
        assert archive.read(listed) == b"hello"
        assert listed.hashes == {HashAlgorithm(name): stored}


@pytest.mark.parametrize(
    "when",
    [datetime(2024, 5, 6, 7, 8, 9, 123456, UTC), datetime(1965, 1, 2, tzinfo=UTC)],
)
def test_a_reader_sets_a_filetime(when: datetime) -> None:
    since = when - datetime(1601, 1, 1, tzinfo=UTC)
    ticks = (since.days * 86400 + since.seconds) * 10**7 + since.microseconds * 10
    member = ArchiveMember(type=MemberType.FILE, name="a", size=5)
    register_format(_one_member(member, filetime=ticks))
    with open_archive(io.BytesIO(b"ONE!")) as archive:
        assert archive.get("a").modified == when


def test_the_guides_context_types_fit_their_codes() -> None:
    table = _GUIDE.partition("| Code (`DiagnosticCode.`) |")[2].partition("\n\n")[0]
    rows = [row.split("|")[1:3] for row in table.splitlines()[2:]]
    assert len(rows) > 5
    for codes, context in rows:
        (name,) = re.findall(r"`(\w+)`", context)
        kind = getattr(formats, name).kind
        for code in re.findall(r"`(\w+)`", codes):
            assert _CODE_CONTEXT_KINDS[DiagnosticCode[code]] == kind
