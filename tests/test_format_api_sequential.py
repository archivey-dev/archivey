"""The plugin API's sequential shape: a format read in one forward pass.

The test format, TOYS, is defined here with ``archivey.formats`` and the root API only:
each member is a header (magic, type, name, data length, CRC-32), then its data, padded
to four bytes; a header of type ``E`` ends the archive. Symlinks store their target as
their data, as CPIO's do. Each test registers it on a registry restored afterwards
(``toys`` fixture).
"""

from __future__ import annotations

import binascii
import bz2
import dataclasses
import gzip
import io
import lzma
import os
import random
import struct
import tempfile
import threading
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO, ClassVar, cast

import pytest

import archivey
from archivey import (
    ArchiveFormat,
    ArchiveMember,
    ArchiveReader,
    ArchiveyConfig,
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    DiagnosticPolicy,
    MemberType,
    ResourceLimitError,
    StreamFormat,
    TruncatedError,
    detect_format,
    format_availability,
    open_archive,
    open_pipe,
)
from archivey.config import DecoderLimits, SpoolLimits
from archivey.cost import AccessCost, ListingCost, StreamCapability
from archivey.detection import DetectionConfidence
from archivey.diagnostics import Diagnostic, DiagnosticCode
from archivey.exceptions import EncryptionError, PluginError, StreamChecksumError
from archivey.formats import (
    ForwardStream,
    Magic,
    MemberDigest,
    MemberSpan,
    PasswordConfirmVerdict,
    ReaderArchiveInfo,
    ReaderContext,
    SequentialFormatHandler,
    SequentialReader,
    register_format,
)
from archivey.internal.diagnostic_contexts import (
    DigestContext,
    MemberTimestampContext,
    SymlinkTargetContext,
)
from archivey.internal.listing_limits import member_metadata_bytes
from archivey.internal.measurement import enable_measurement
from archivey.internal.plugin_registration import registration_scope
from archivey.internal.streams.readahead import ReadAheadStream
from archivey.types import ContainerFormat, ExtractionStatus
from tests.streams_util import (
    CountingBytesIO,
    NonSeekableBytesIO,
    ShortReadBytesIO,
    open_archive_or_pipe,
    open_mode,
)

_MAGIC = b"TS"
_HEADER = struct.Struct("<2scHII")  # magic, type, name length, data length, CRC-32
_TYPES = {b"F": MemberType.FILE, b"D": MemberType.DIRECTORY, b"L": MemberType.SYMLINK}
_CODES = {kind: code for code, kind in _TYPES.items()}


TOYS = ArchiveFormat(ContainerFormat("toys"), StreamFormat.UNCOMPRESSED)


def _pad(n: int) -> int:
    return -n % 4


def build_toys(
    entries: list[tuple[str, MemberType, bytes]],
    *,
    crcs: dict[int, int] | None = None,
    end: bool = True,
) -> bytes:
    """A TOYS archive; ``crcs`` overrides what a header stores, and ``end=False``
    leaves the end header out."""
    out = bytearray()
    for i, (name, kind, payload) in enumerate(entries):
        raw = name.encode()
        crc = (crcs or {}).get(i, zlib.crc32(payload))
        out += _HEADER.pack(_MAGIC, _CODES[kind], len(raw), len(payload), crc) + raw
        out += payload + bytes(_pad(len(payload)))
    if end:
        out += _HEADER.pack(_MAGIC, b"E", 0, 0, 0)
    return bytes(out)


class ToysReader(SequentialReader):
    link_target_in_data = True
    unlocked: PasswordConfirmVerdict | None = None

    def __init__(self, context: ReaderContext) -> None:
        self._context = context

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        while True:
            at = stream.offset
            magic, code, name_len, length, crc = stream.read_struct(_HEADER)
            if magic != _MAGIC:
                raise CorruptionError(f"no TOYS header at offset {at}")
            if code == b"E":
                return
            kind = _TYPES.get(code)
            if kind is None:
                raise CorruptionError(f"unknown TOYS member type {code!r} at {at}")
            raw = stream.read_exact(name_len)
            member = ArchiveMember(
                type=kind, name=self._context.decode_name(raw), raw_name=raw
            )
            digests = (
                (MemberDigest("crc32", crc.to_bytes(4, "big")),)
                if kind is not MemberType.DIRECTORY
                else ()
            )
            yield MemberSpan(member, length, digests, unlocked=self.unlocked)
            stream.skip(_pad(length))


class ToysHandler(SequentialFormatHandler):
    format = TOYS
    extensions = (".toys",)
    magic = (Magic(0, _MAGIC),)
    uses_encoding = True

    def open_sequential(self, context: ReaderContext) -> ToysReader:
        return ToysReader(context)


@pytest.fixture
def toys() -> Iterator[ArchiveFormat]:
    with registration_scope():
        register_format(ToysHandler)
        yield TOYS


_ENTRIES: list[tuple[str, MemberType, bytes]] = [
    ("docs", MemberType.DIRECTORY, b""),
    ("docs/a.txt", MemberType.FILE, b"alpha\n"),
    ("link", MemberType.SYMLINK, b"docs/a.txt"),
    ("b.bin", MemberType.FILE, bytes(range(256)) * 400),
    ("empty", MemberType.FILE, b""),
]
_DATA = {name: data for name, kind, data in _ENTRIES if kind is MemberType.FILE}


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("n", [0, 16, 1 << 30])
def test_read_tail_gives_the_end_and_does_not_move_the_walk(
    n: int, streaming: bool
) -> None:
    data = build_toys(_ENTRIES)
    tails: list[bytes | None] = []

    class TailReader(ToysReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            for span in super().walk(stream):
                tails.append(self._context.read_tail(n))
                yield span

    class TailHandler(ToysHandler):
        def open_sequential(self, context: ReaderContext) -> ToysReader:
            tails.append(context.read_tail(n))
            return TailReader(context)

    with registration_scope():
        register_format(TailHandler)
        for source, tail in (
            (io.BytesIO(b"before" + data), data[-n:] if n else b""),
            (io.BytesIO(gzip.compress(data)), None),
            (NonSeekableBytesIO(data), None),
        ):
            tails.clear()
            pipe = isinstance(source, NonSeekableBytesIO)
            if not pipe and tail is not None:
                source.seek(6)
            if pipe and not streaming:
                continue
            with open_archive_or_pipe(source, streaming=streaming, pipe=pipe) as reader:
                names = [m.name.rstrip("/") for m, _ in reader.stream_members()]
            assert names == [name for name, _, _ in _ENTRIES]
            assert len(tails) > len(_ENTRIES)
            assert set(tails) == {tail}


def test_read1_gives_what_has_arrived() -> None:
    data = build_toys(_ENTRIES)
    got: list[bytes] = []

    class Read1Reader(ToysReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            yield from super().walk(stream)
            assert stream.read1(0) == b""
            with pytest.raises(ValueError, match="0 or more"):
                stream.read1(-1)
            start = stream.offset
            while part := stream.read1(1 << 20):
                got.append(part)
            assert stream.offset == start + len(b"".join(got))

    class Read1Handler(ToysHandler):
        def open_sequential(self, context: ReaderContext) -> ToysReader:
            return Read1Reader(context)

    rest = bytes(range(256)) * 1000
    with registration_scope():
        register_format(Read1Handler)
        for source, pipe in (
            (io.BytesIO(data + rest), False),
            (io.BytesIO(gzip.compress(data + rest)), False),
            (NonSeekableBytesIO(data + rest), True),
        ):
            got.clear()
            with open_archive_or_pipe(source, streaming=True, pipe=pipe) as reader:
                for _ in reader.stream_members():
                    pass
            assert b"".join(got) == rest


def test_read1_on_a_hand_built_stream() -> None:
    source = io.BytesIO(b"abcdef")
    stream = ForwardStream(source.read, lambda offset, n: None)
    assert (stream.read1(4), stream.read1(4), stream.read1(4)) == (b"abcd", b"ef", b"")
    assert stream.offset == 6

    stream = ForwardStream(io.BytesIO(b"abcdef").read, lambda offset, n: None)
    taken = cast(io.BufferedIOBase, stream.take(5))
    assert (taken.read1(2), taken.read1(9), taken.read1(9)) == (b"ab", b"cde", b"")
    assert stream.read1(9) == b"f"
    cut = cast(io.BufferedIOBase, stream.take(5))
    with pytest.raises(TruncatedError, match="ends at offset 6"):
        cut.read1(5)


def test_read_tail_on_a_hand_built_context() -> None:
    def unused(*args: object) -> object:
        raise AssertionError("not used by this call")

    context = ReaderContext(
        encoding=None,
        archive_name="t",
        config=ArchiveyConfig(),
        decompress=unused,
        report=unused,
        link_target_unavailable=unused,
        hold=unused,
        charge_metadata=unused,
    )
    assert context.read_tail(16) is None
    for n in (-1, True, 1.5):
        with pytest.raises(PluginError, match=r"read_tail\(\) takes an int"):
            context.read_tail(n)  # type: ignore[arg-type]


def _write(tmp_path: Path, data: bytes, name: str = "t.toys") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def test_random_access_from_a_file(toys: ArchiveFormat, tmp_path: Path) -> None:
    path = _write(tmp_path, build_toys(_ENTRIES))
    with open_archive(path) as reader:
        assert reader.format == toys
        assert [m.name for m in reader.members()] == [
            "docs/",
            "docs/a.txt",
            "link",
            "b.bin",
            "empty",
        ]
        link = reader.get("link")
        assert link is not None
        assert link.link_target == "docs/a.txt"
        # Out of archive order: each member is read where the walk found it.
        assert reader.read("b.bin") == _DATA["b.bin"]
        with reader.open("docs/a.txt") as stream:
            assert stream.read() == b"alpha\n"
            assert stream.verified is archivey.types.Verification.CHECKSUM
        assert reader.read("link") == b"alpha\n"
        member = reader.get("docs/a.txt")
        assert member is not None
        assert member.hashes == {
            archivey.types.HashAlgorithm.CRC32: zlib.crc32(b"alpha\n").to_bytes(
                4, "big"
            )
        }
        cost = reader.info.cost
        assert cost.listing_cost is ListingCost.REQUIRES_SCANNING
        assert cost.access_cost is AccessCost.DIRECT
        assert cost.stream_capability is StreamCapability.SEEKABLE


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_stream_members(toys: ArchiveFormat, tmp_path: Path, pipe: bool) -> None:
    data = build_toys(_ENTRIES)
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    with open_archive_or_pipe(source, **open_mode(source, streaming=True)) as reader:
        seen = {
            m.name: (s.read() if s is not None else m.link_target)
            for m, s in reader.stream_members()
        }
        assert reader.info.cost.stream_capability is (
            StreamCapability.FORWARD_ONLY if pipe else StreamCapability.SEEKABLE
        )
    assert seen == {
        "docs/": None,
        "docs/a.txt": b"alpha\n",
        "link": "docs/a.txt",
        "b.bin": _DATA["b.bin"],
        "empty": b"",
    }


def test_a_member_left_part_read_is_skipped(toys: ArchiveFormat) -> None:
    source = NonSeekableBytesIO(build_toys(_ENTRIES))
    with open_pipe(source) as reader:
        got = {}
        for member, stream in reader.stream_members():
            if stream is not None:
                got[member.name] = stream.read(3)
    assert got == {"docs/a.txt": b"alp", "b.bin": b"\x00\x01\x02", "empty": b""}


def test_a_stream_kept_past_its_member_is_refused(toys: ArchiveFormat) -> None:
    source = NonSeekableBytesIO(build_toys(_ENTRIES))
    with open_pipe(source) as reader:
        it = reader.stream_members()
        kept = None
        for member, stream in it:
            if member.name == "b.bin":
                kept = stream
                break
        assert kept is not None
        next(it)
        with pytest.raises((ArchiveyUsageError, ValueError)):
            kept.read(1)


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_extract_all(toys: ArchiveFormat, tmp_path: Path, pipe: bool) -> None:
    data = build_toys(_ENTRIES)
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    dest = tmp_path / "out"
    with open_archive_or_pipe(source, pipe=pipe) as reader:
        reader.extract_all(dest)
    assert (dest / "docs" / "a.txt").read_bytes() == b"alpha\n"
    assert (dest / "b.bin").read_bytes() == _DATA["b.bin"]
    # Extraction writes the target with the platform separator.
    assert os.readlink(dest / "link") == os.path.join("docs", "a.txt")


def test_detection_and_availability(toys: ArchiveFormat, tmp_path: Path) -> None:
    info = detect_format(io.BytesIO(build_toys(_ENTRIES)))
    assert info.format == toys
    assert info.provider is None
    availability = format_availability("toys")
    assert availability.required_source is StreamCapability.FORWARD_ONLY


def test_random_access_needs_a_seekable_source(toys: ArchiveFormat) -> None:
    with pytest.raises(archivey.exceptions.StreamNotSeekableError):
        open_archive(NonSeekableBytesIO(build_toys(_ENTRIES)), format="toys")


def test_a_wrong_crc_raises(toys: ArchiveFormat, tmp_path: Path) -> None:
    path = _write(tmp_path, build_toys(_ENTRIES, crcs={1: 0}))
    with open_archive(path) as reader, pytest.raises(CorruptionError):
        reader.read("docs/a.txt")
    with (
        open_pipe(NonSeekableBytesIO(path.read_bytes())) as reader,
        pytest.raises(CorruptionError),
    ):
        for _, stream in reader.stream_members():
            if stream is not None:
                stream.read()


def test_not_an_archive_fails_at_open(toys: ArchiveFormat, tmp_path: Path) -> None:
    with pytest.raises(CorruptionError, match="no TOYS header"):
        open_archive(_write(tmp_path, b"XX" + bytes(30)), format="toys")
    with pytest.raises(TruncatedError):
        open_archive(_write(tmp_path, b"TS"), format="toys")


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_cut_member_keeps_the_members_before_it(
    toys: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    data = build_toys(_ENTRIES)
    cut = data[: data.index(b"b.bin") + 5 + 1000]
    source = NonSeekableBytesIO(cut) if pipe else _write(tmp_path, cut)
    with open_archive_or_pipe(source, pipe=pipe) as reader:
        names = []
        with pytest.raises(TruncatedError):
            for member, stream in reader.stream_members():
                names.append(member.name)
                if stream is not None:
                    stream.read()
    assert names == ["docs/", "docs/a.txt", "link", "b.bin"]


class _NoDigestReader(ToysReader):
    """TOYS with no digests: a member's data is read with no verifier above it."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        for span in super().walk(stream):
            yield MemberSpan(span.member, span.data_length)


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_cut_member_with_no_digest_raises_at_the_cut(
    toys: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    """With no digest there is no verifier to compare the bytes read with the size:
    the member's data window (``_SpanWindow``) raises at the cut itself. A sized read
    returns the bytes before the cut and the next read raises (ADR 0014); a read with no
    size raises.

    Fails when the window returns a short read as a clean end."""
    fmt = _variant(_NoDigestReader, ContainerFormat("toys-no-digest"))
    data = build_toys(_ENTRIES)
    cut = data[: data.index(b"b.bin") + 5 + 1000]

    def first_bin(reader: ArchiveReader) -> tuple[Iterator[object], BinaryIO]:
        it = iter(reader.stream_members())
        for member, stream in it:
            if member.name == "b.bin":
                assert stream is not None
                return it, stream
        raise AssertionError("b.bin not reached")

    def source() -> BinaryIO | Path:
        return NonSeekableBytesIO(cut) if pipe else _write(tmp_path, cut)

    with open_archive_or_pipe(source(), format=fmt, pipe=pipe) as reader:
        _it, stream = first_bin(reader)
        assert stream.read(4096) == _DATA["b.bin"][:1000]
        with pytest.raises(TruncatedError, match="truncated inside a member's data"):
            stream.read(4096)
    with open_archive_or_pipe(source(), format=fmt, pipe=pipe) as reader:
        _it, stream = first_bin(reader)
        with pytest.raises(TruncatedError, match="truncated inside a member's data"):
            stream.read()


def test_a_cut_member_read_after_the_walk_left_it_raises_at_the_cut(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    """The view a pass's open falls back to once the walk has moved past the member
    (``_open_member_in_walk``, ``_span_view``) raises at a cut itself, as the window
    does: with no digest there is no verifier above it.

    Fails when the fallback is a plain view, which returns a short read as a clean
    end."""
    fmt = _variant(_NoDigestReader, ContainerFormat("toys-no-digest"))
    data = build_toys(_ENTRIES)
    path = _write(tmp_path, data[: data.index(b"b.bin") + 5 + 1000])

    def walked_past_bin(reader: ArchiveReader) -> BinaryIO:
        report = reader.members_report()
        assert isinstance(report.error, TruncatedError)
        member = next(m for m in report.members if m.name == "b.bin")
        return reader._span_view(member._raw)  # type: ignore[attr-defined]

    with open_archive(path, format=fmt) as reader:
        stream = walked_past_bin(reader)
        assert stream.read(4096) == _DATA["b.bin"][:1000]
        with pytest.raises(TruncatedError, match="truncated inside a member's data"):
            stream.read(4096)
    with open_archive(path, format=fmt) as reader:
        stream = walked_past_bin(reader)
        with pytest.raises(TruncatedError, match="truncated inside a member's data"):
            stream.read()


def test_a_missing_end_header_is_truncation(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    path = _write(tmp_path, build_toys(_ENTRIES, end=False))
    with open_archive(path) as reader, pytest.raises(TruncatedError):
        reader.members()


def test_a_long_link_target_is_reported(toys: ArchiveFormat, tmp_path: Path) -> None:
    entries = [("long", MemberType.SYMLINK, b"x" * 5000), *_ENTRIES[1:2]]
    path = _write(tmp_path, build_toys(entries))
    with open_archive(path) as reader:
        long = reader.get("long")
        assert long is not None
        assert long.link_target is None
        assert reader.read("docs/a.txt") == b"alpha\n"
        counts = reader.diagnostics.counts
    assert counts[DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE] == 1


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_link_target_that_fails_its_digest_is_reported(
    toys: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    data = build_toys(_ENTRIES, crcs={2: 1})
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    with open_archive_or_pipe(source, pipe=pipe) as reader:
        listed = {
            m.name: s.read() if s is not None else m.link_target
            for m, s in reader.stream_members()
        }
        [event] = reader.diagnostics.retained
    # Only the link is wrong: the members after it still read.
    assert listed == {"docs/": None, "link": None, **_DATA}
    assert event.code is DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE
    assert isinstance(event.context, SymlinkTargetContext)
    assert event.context.reason == "target_data_damaged"
    assert event.context.member_id == 2


def test_extracting_a_link_target_that_fails_its_digest_fails_the_link(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    path = _write(tmp_path, build_toys(_ENTRIES, crcs={2: 1}))
    with open_archive(path) as reader:
        report = reader.extract_all(tmp_path / "out", on_problem="continue")
    statuses = {r.member.name: r.status for r in report.results}
    assert statuses["link"] is ExtractionStatus.FAILED
    assert statuses["b.bin"] is ExtractionStatus.EXTRACTED


def test_a_link_target_that_fails_its_digest_under_an_unconfirmed_password() -> None:
    class Unconfirmed(ToysReader):
        unlocked = PasswordConfirmVerdict.INCONCLUSIVE

    with registration_scope():
        fmt = _variant(Unconfirmed, ContainerFormat("toys-sum16"))
        data = build_toys(_ENTRIES, crcs={2: 1})
        with open_archive(io.BytesIO(data), format=fmt) as reader:
            link = reader.get("link")
            assert link is not None
            assert link.link_target is None
            [event] = reader.diagnostics.retained
    assert isinstance(event.context, SymlinkTargetContext)
    assert event.context.reason == "password_or_damage"


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_an_empty_link_target_in_the_data_is_reported_once(
    toys: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    entries = [("empty", MemberType.SYMLINK, b""), *_ENTRIES[1:2]]
    data = build_toys(entries)
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    with open_archive_or_pipe(source, pipe=pipe) as reader:
        listed = {m.name: m.link_target for m, _ in reader.stream_members()}
        counts = reader.diagnostics.counts
    assert listed == {"empty": None, "docs/a.txt": None}
    assert counts[DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE] == 1


def test_concurrent_reads(toys: ArchiveFormat, tmp_path: Path) -> None:
    path = _write(tmp_path, build_toys(_ENTRIES))
    results: dict[str, bytes] = {}
    with open_archive(path, concurrent_operations=True) as reader:

        def read(name: str) -> None:
            results[name] = reader.read(name)

        threads = [
            threading.Thread(target=read, args=(name,))
            for name in ("b.bin", "docs/a.txt") * 4
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert results == {"b.bin": _DATA["b.bin"], "docs/a.txt": b"alpha\n"}


def _variant(
    reader: Callable[[ReaderContext], SequentialReader], container: ContainerFormat
) -> ArchiveFormat:
    """Register a TOYS reader that changes what it yields, as its own format."""
    fmt = ArchiveFormat(container, StreamFormat.UNCOMPRESSED)

    class Variant(SequentialFormatHandler):
        format = fmt

        def open_sequential(self, context: ReaderContext) -> SequentialReader:
            return reader(context)

    register_format(Variant)
    return fmt


class _BadSizeReader(ToysReader):
    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        for span in super().walk(stream):
            if span.member.type is MemberType.FILE:
                span.member.size = span.data_length + 1
            yield span


def test_a_size_other_than_the_data_length_is_a_plugin_bug(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    fmt = _variant(_BadSizeReader, ContainerFormat("toys-bad-size"))
    path = _write(tmp_path, build_toys(_ENTRIES))
    with (
        open_archive(path, format=fmt) as reader,
        pytest.raises(PluginError, match="data_length"),
    ):
        reader.members()


@pytest.mark.parametrize("before", [0, 2])
@pytest.mark.parametrize("access", ["members", "stream_members"])
def test_a_none_yielded_by_the_walk_is_a_plugin_bug(
    toys: ArchiveFormat, tmp_path: Path, before: int, access: str
) -> None:
    """A ``None`` the walk yields is not its end: the listing does not stop there
    with no error."""

    class YieldsNone(ToysReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            spans = super().walk(stream)
            for _ in range(before):
                yield next(spans)
            yield None  # type: ignore[misc]
            yield from spans

    fmt = _variant(YieldsNone, ContainerFormat("toys-yields-none"))
    path = _write(tmp_path, build_toys(_ENTRIES))
    # The first step of the walk is taken at open (before=0 fails there).
    with (
        pytest.raises(PluginError, match="yielded NoneType, not a MemberSpan"),
        open_archive(path, format=fmt, streaming=access != "members") as reader,
    ):
        if access == "members":
            reader.members()
        else:
            for _member, stream in reader.stream_members():
                if stream is not None:
                    stream.read()


def test_a_size_given_to_an_empty_file_is_a_plugin_bug(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    """The size check covers a data length of 0 too: a FILE sized past its data would
    otherwise blame a sound archive as cut short."""
    fmt = _variant(_BadSizeReader, ContainerFormat("toys-bad-size"))
    path = _write(tmp_path, build_toys([("empty", MemberType.FILE, b"")]))
    with (
        open_archive(path, format=fmt) as reader,
        pytest.raises(PluginError, match="data_length 0"),
    ):
        reader.members()


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_directory_with_data_is_reported(
    toys: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    data = build_toys(
        [("d", MemberType.DIRECTORY, b"junk"), ("f", MemberType.FILE, b"ok")]
    )
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    with open_archive_or_pipe(source, pipe=pipe) as reader:
        seen = [
            (m.name, m.type, m.size, s.read() if s is not None else None)
            for m, s in reader.stream_members()
        ]
        counts = reader.diagnostics.counts
    assert seen == [
        ("d/", MemberType.DIRECTORY, 4, b"junk"),
        ("f", MemberType.FILE, 2, b"ok"),
    ]
    assert counts[archivey.DiagnosticCode.MEMBER_DATA_IGNORED] == 1


class _SizedEmptyDirectoryReader(ToysReader):
    """Lists every directory with a size of 5 and no stored data."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        for span in super().walk(stream):
            if span.member.type is MemberType.DIRECTORY:
                span.member.size = 5
            yield span


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_directory_listing_a_size_it_does_not_store_raises_on_read(
    toys: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    # The data window ends at the stored length (0); the listed size is what the
    # read is checked against, in a pass as in open().
    fmt = _variant(
        _SizedEmptyDirectoryReader, ContainerFormat("toys-sized-empty-directory")
    )
    data = build_toys([("d", MemberType.DIRECTORY, b"")])
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    with open_archive_or_pipe(source, format=fmt, pipe=pipe) as reader:
        for member, stream in reader.stream_members():
            assert member.size == 5
            assert stream is not None
            with pytest.raises(TruncatedError):
                stream.read()
    if not pipe:
        with (
            open_archive(source, format=fmt) as reader,
            pytest.raises(TruncatedError),
        ):
            reader.read("d/")


class _ClosingReader(ToysReader):
    """Records its close() and when the walk's cleanup ran, against it. It keeps
    each walk it returns alive, so a walk is closed only when archivey closes it,
    on CPython as on PyPy, whose collector need not free it at once."""

    events: ClassVar[list[str]] = []
    walks: ClassVar[list[Iterator[MemberSpan]]] = []

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        steps = self._steps(stream)
        self.walks.append(steps)
        return steps

    def _steps(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        try:
            yield from super().walk(stream)
        finally:
            self.events.append("walk done")

    def close(self) -> None:
        self.events.append("close")


def test_a_failed_open_closes_the_reader(toys: ArchiveFormat, tmp_path: Path) -> None:
    fmt = _variant(_ClosingReader, ContainerFormat("toys-closing"))
    _ClosingReader.events = []
    with pytest.raises(CorruptionError, match="no TOYS header"):
        open_archive(_write(tmp_path, b"XX" + bytes(30)), format=fmt)
    assert _ClosingReader.events == ["walk done", "close"]


def test_an_unlisted_walk_ends_before_close(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    """A walk taken at open and never listed runs its cleanup before close()."""
    fmt = _variant(_ClosingReader, ContainerFormat("toys-closing"))
    _ClosingReader.events = []
    with open_archive(_write(tmp_path, build_toys(_ENTRIES)), format=fmt):
        pass
    assert _ClosingReader.events == ["walk done", "close"]


@pytest.mark.parametrize(
    ("streaming", "data_pass"),
    [(True, False), (True, True), (False, True)],
    ids=["streaming-iter", "streaming-stream-members", "random-stream-members"],
)
def test_a_walk_stopped_part_way_ends_before_close(
    toys: ArchiveFormat, tmp_path: Path, streaming: bool, data_pass: bool
) -> None:
    """Closing the reader closes a walk the caller stopped part-way, before the
    reader's close(): its cleanup does not wait for the collector, which on PyPy
    need not get to it on one gc.collect(). A random-access ``stream_members()`` of
    a sequential format reads through the walk, so it can stop it part-way too."""
    fmt = _variant(_ClosingReader, ContainerFormat("toys-closing"))
    _ClosingReader.events = []
    _ClosingReader.walks = []
    path = _write(tmp_path, build_toys(_ENTRIES))
    with open_archive(path, format=fmt, streaming=streaming) as reader:
        members = reader.stream_members() if data_pass else iter(reader)
        with members:
            next(members)
        assert _ClosingReader.events == []
    assert _ClosingReader.events == ["walk done", "close"]


def test_a_listing_stopped_by_a_limit_walks_again(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    """A second listing starts a new walk from the start, and stops the same way."""
    config = archivey.ArchiveyConfig(
        listing_limits=archivey.config.ListingLimits(max_members=3)
    )
    path = _write(tmp_path, build_toys(_ENTRIES))
    messages = []
    with open_archive(path, config=config) as reader:
        for _ in range(2):
            with pytest.raises(archivey.ResourceLimitError) as raised:
                reader.members()
            messages.append(str(raised.value))
    assert messages[0] == messages[1]


class _HoldingReader(ToysReader):
    """Holds back every member with no data until the end header, as a reader that
    must see later headers to finish a member does."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        held: list[MemberSpan] = []
        for span in super().walk(stream):
            if span.data_length:
                yield span
                continue
            self._context.hold(span.member, reason="toys held back")
            held.append(span)
        yield from held


_HOLDING_ENTRIES: list[tuple[str, MemberType, bytes]] = [
    ("a//b", MemberType.FILE, b""),
    ("c.txt", MemberType.FILE, b"see\n"),
    ("d", MemberType.DIRECTORY, b""),
    ("e.txt", MemberType.FILE, b"e\n"),
]


def _holding_listing(
    fmt: ArchiveFormat, path: Path, **limits: int
) -> list[ArchiveMember]:
    config = archivey.ArchiveyConfig(
        listing_limits=archivey.config.ListingLimits(**limits)
    )
    with open_archive(path, format=fmt, config=config) as reader:
        return reader.members()


def test_a_held_member_is_counted_once(toys: ArchiveFormat, tmp_path: Path) -> None:
    """A member held and then yielded is counted as one member: limits equal to the
    peak the listing reaches are not crossed. Held, ``a//b`` and ``d`` weigh their
    names as the reader holds them (4 and 1 bytes), listed ``a/b`` and ``d/`` (3 and
    2): the same total, so the peak is the listed weight. Were a held member still
    charged once listed, it would be higher."""
    fmt = _variant(_HoldingReader, ContainerFormat("toys-holding"))
    path = _write(tmp_path, build_toys(_HOLDING_ENTRIES))
    members = _holding_listing(fmt, path)
    assert [m.name for m in members] == ["c.txt", "e.txt", "a/b", "d/"]
    peak = sum(member_metadata_bytes(m) for m in members)
    assert len(_holding_listing(fmt, path, max_members=4, max_metadata_bytes=peak))
    with pytest.raises(ResourceLimitError, match="max_metadata_bytes"):
        _holding_listing(fmt, path, max_metadata_bytes=peak - 1)
    with pytest.raises(ResourceLimitError, match=r"max_members=3 \(registered 4"):
        _holding_listing(fmt, path, max_members=3)


def test_held_members_count_with_listed_ones(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    """One listed member and two held are three, over max_members=2, though neither
    alone is. The archive has no end header, so only a check made while the members
    are held raises ResourceLimitError rather than TruncatedError."""
    fmt = _variant(_HoldingReader, ContainerFormat("toys-holding"))
    path = _write(tmp_path, build_toys(_HOLDING_ENTRIES[:3], end=False))
    with pytest.raises(
        ResourceLimitError,
        match=r"max_members=2 \(counted 3 members, 2 of them toys held back\)",
    ):
        _holding_listing(fmt, path, max_members=2)
    with pytest.raises(TruncatedError):
        _holding_listing(fmt, path, max_members=3)


def test_a_held_member_weighs_its_name_as_held(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    """While held, a member weighs the name the reader holds it under, before
    archivey normalizes it: ``a//b`` (4) and its raw bytes (4)."""
    fmt = _variant(_HoldingReader, ContainerFormat("toys-holding"))
    path = _write(tmp_path, build_toys(_HOLDING_ENTRIES[:1], end=False))
    with pytest.raises(
        ResourceLimitError,
        match=r"max_metadata_bytes=7 \(retained 8 bytes, 8 of them for 1 toys",
    ):
        _holding_listing(fmt, path, max_metadata_bytes=7)
    with pytest.raises(TruncatedError):
        _holding_listing(fmt, path, max_metadata_bytes=8)


class _HoldingTwiceReader(ToysReader):
    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        for span in super().walk(stream):
            self._context.hold(span.member)
            self._context.hold(span.member)
            yield span


def test_holding_a_member_twice_is_a_plugin_bug(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    fmt = _variant(_HoldingTwiceReader, ContainerFormat("toys-holding"))
    path = _write(tmp_path, build_toys(_ENTRIES))
    with (
        pytest.raises(PluginError, match="held already"),
        open_archive(path, format=fmt) as reader,
    ):
        reader.members()


class _ChargingReader(ToysReader):
    """Keeps a 100-byte table for the whole walk, charged before its first member,
    as an ar long-name table is."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        self._context.charge_metadata(100, what="the toy table")
        yield from super().walk(stream)


def test_a_walk_charge_counts_with_the_members(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    """``charge_metadata`` adds to the total the members are counted in, so a limit
    the members alone fit under refuses them with the table, and the refusal names
    what was charged. Reads after the listing, which walk nothing again here, are
    not refused by it."""
    fmt = _variant(_ChargingReader, ContainerFormat("toys-charging"))
    path = _write(tmp_path, build_toys(_ENTRIES))
    with open_archive(path, format=TOYS) as plain:
        weight = sum(member_metadata_bytes(m) for m in plain.members())
    assert _holding_listing(fmt, path, max_metadata_bytes=weight + 100)
    with pytest.raises(ResourceLimitError, match="max_metadata_bytes=99 .*toy table"):
        _holding_listing(fmt, path, max_metadata_bytes=99)
    with pytest.raises(ResourceLimitError, match="max_metadata_bytes"):
        _holding_listing(fmt, path, max_metadata_bytes=weight + 99)
    config = archivey.ArchiveyConfig(
        listing_limits=archivey.config.ListingLimits(max_metadata_bytes=weight + 100)
    )
    with open_archive(path, format=fmt, config=config) as reader:
        reader.members()
        assert reader.read("b.bin") == _DATA["b.bin"]
        assert reader.read("docs/a.txt") == _DATA["docs/a.txt"]


class _ChargingAtOpen(ToysReader):
    def __init__(self, context: ReaderContext) -> None:
        super().__init__(context)
        context.charge_metadata(1, what="nothing")


class _ChargingBadSize(ToysReader):
    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        self._context.charge_metadata(-1, what="a negative size")
        yield from super().walk(stream)


def test_a_charge_outside_a_walk_or_of_a_bad_size_is_a_plugin_bug(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    path = _write(tmp_path, build_toys(_ENTRIES))
    fmt = _variant(_ChargingAtOpen, ContainerFormat("toys-charging-at-open"))
    with pytest.raises(PluginError, match="only while walk"):
        open_archive(path, format=fmt).close()
    fmt = _variant(_ChargingBadSize, ContainerFormat("toys-charging-bad-size"))
    with pytest.raises(PluginError, match="size of 0 or more"):
        open_archive(path, format=fmt).close()


class _TranslatesTypeError(ToysReader):
    """A translator that maps every TypeError to corruption."""

    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, TypeError):
            return CorruptionError(f"translated: {exc}")
        return None


class _HoldingWrongType(_TranslatesTypeError):
    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        self._context.hold("not a member")  # type: ignore[arg-type]
        yield from super().walk(stream)


class _NestingWrongType(_TranslatesTypeError):
    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        yield from self._context.open_nested(stream.take(0), "tar")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("reader", "container", "match"),
    [
        (
            _HoldingWrongType,
            ContainerFormat("toys-holding-wrong-type"),
            "takes an ArchiveMember",
        ),
        (
            _NestingWrongType,
            ContainerFormat("toys-nesting-wrong-type"),
            "takes an ArchiveFormat",
        ),
    ],
    ids=["hold", "open_nested"],
)
def test_a_wrong_argument_type_is_not_offered_to_the_plugin_translator(
    toys: ArchiveFormat,
    tmp_path: Path,
    reader: Callable[[ReaderContext], SequentialReader],
    container: ContainerFormat,
    match: str,
) -> None:
    """``hold()`` given something other than a member and ``open_nested()`` given
    something other than an ``ArchiveFormat`` are plugin bugs: the TypeError reaches
    the caller, not the plugin's translator, which would call it corruption."""
    path = _write(tmp_path, build_toys(_ENTRIES))
    fmt = _variant(reader, container)
    with (
        pytest.raises(PluginError, match=match),
        open_archive(path, format=fmt) as opened,
    ):
        opened.members()


class _Sum16:
    def __init__(self) -> None:
        self._total = 0

    def update(self, data: bytes, /) -> None:
        self._total = (self._total + sum(data)) & 0xFFFF

    def digest(self) -> bytes:
        return self._total.to_bytes(2, "big")


class _SumReader(ToysReader):
    """Stores a 16-bit byte sum of zero for every member."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        for span in super().walk(stream):
            yield span._replace(digests=(MemberDigest("sum16", b"\x00\x00", _Sum16),))


def test_a_plugin_digest_is_checked(toys: ArchiveFormat, tmp_path: Path) -> None:
    fmt = _variant(_SumReader, ContainerFormat("toys-sum16"))
    path = _write(tmp_path, build_toys(_ENTRIES))
    with open_archive(path, format=fmt) as reader:
        assert reader.read("empty") == b""
        with pytest.raises(CorruptionError, match="sum16"):
            reader.read("docs/a.txt")


def test_an_os_pipe(toys: ArchiveFormat, tmp_path: Path) -> None:
    data = build_toys(_ENTRIES)
    read_fd, write_fd = os.pipe()

    def write() -> None:
        with open(write_fd, "wb") as out:
            out.write(data)

    writer = threading.Thread(target=write)
    writer.start()
    dest = tmp_path / "out"
    try:
        with (
            open(read_fd, "rb", buffering=0) as pipe,
            open_pipe(pipe) as reader,
        ):
            assert reader.format == toys
            reader.extract_all(dest)
    finally:
        writer.join()
    assert (dest / "b.bin").read_bytes() == _DATA["b.bin"]


# --- Outer compression: a sequential format inside a single-file compression stream ---

_TOYS_GZ = ArchiveFormat(ContainerFormat("toys"), StreamFormat.GZIP)


def _gz(data: bytes) -> bytes:
    return gzip.compress(data, mtime=0)


@pytest.mark.parametrize(
    ("stream", "compress"),
    [
        (StreamFormat.GZIP, _gz),
        (StreamFormat.BZIP2, bz2.compress),
        (StreamFormat.XZ, lzma.compress),
    ],
    ids=["gz", "bz2", "xz"],
)
def test_detected_inside_a_compression_stream(
    toys: ArchiveFormat, stream: StreamFormat, compress: Callable[[bytes], bytes]
) -> None:
    data = compress(build_toys(_ENTRIES))
    info = detect_format(io.BytesIO(data))
    assert info.format == ArchiveFormat(ContainerFormat("toys"), stream)
    assert info.detected_by == "content_probe"
    assert info.provider is None
    with open_archive(io.BytesIO(data)) as reader:
        assert reader.read("b.bin") == _DATA["b.bin"]


def test_compressed_extensions_and_spellings(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    # Nothing in these bytes is a signal: the extension names the pair.
    path = _write(tmp_path, b"no signal here", "t.toys.gz")
    info = detect_format(path)
    assert (info.format, info.detected_by) == (_TOYS_GZ, "extension")
    assert format_availability("toys.gz").format == _TOYS_GZ
    assert format_availability("TOYS_GZIP").format == _TOYS_GZ
    assert format_availability(_TOYS_GZ).required_source is (
        StreamCapability.FORWARD_ONLY
    )
    data = _gz(build_toys(_ENTRIES))
    with open_archive(io.BytesIO(data), format="toys.gz") as reader:
        assert reader.format == _TOYS_GZ
    # open_stream peels the compression layer, as for a compressed tar.
    with archivey.open_stream(io.BytesIO(data), format=_TOYS_GZ) as stream:
        assert stream.read() == build_toys(_ENTRIES)


def test_a_probe_only_format_is_found_inside_a_compression_stream(
    tmp_path: Path,
) -> None:
    """A format with no magic is found by its probe on the decoded prefix, where the
    name or the config lets the probe run, as on an uncompressed source."""
    fmt = ArchiveFormat(ContainerFormat("toys-probed"), StreamFormat.UNCOMPRESSED)

    class Probed(SequentialFormatHandler):
        format = fmt
        extensions = (".ptoys",)
        probe = staticmethod(
            lambda prefix: (
                DetectionConfidence.PROBABLE
                if prefix.startswith(_MAGIC)
                else DetectionConfidence.REJECTED
            )
        )

        def open_sequential(self, context: ReaderContext) -> ToysReader:
            return ToysReader(context)

    pair = ArchiveFormat(ContainerFormat("toys-probed"), StreamFormat.GZIP)
    data = _gz(build_toys(_ENTRIES))
    with registration_scope():
        register_format(Probed)
        assert detect_format(_write(tmp_path, data, "t.ptoys.gz")).format == pair
        assert detect_format(_write(tmp_path, data, "t.gz")).format == ArchiveFormat.GZ
        assert detect_format(io.BytesIO(data)).format == ArchiveFormat.GZ
        probing = archivey.ArchiveyConfig(always_probe_content=True)
        assert detect_format(io.BytesIO(data), config=probing).format == pair


def test_a_weak_probe_match_inside_a_compression_stream_is_raised_by_the_name(
    tmp_path: Path,
) -> None:
    """Inside a compressor, the extension naming the format raises a weak match to
    ``PROBABLE``, as on an uncompressed source."""
    fmt = ArchiveFormat(ContainerFormat("toys-probed"), StreamFormat.UNCOMPRESSED)

    class Probed(SequentialFormatHandler):
        format = fmt
        extensions = (".ptoys",)
        probe = staticmethod(
            lambda prefix: (
                DetectionConfidence.GUESS
                if prefix.startswith(_MAGIC)
                else DetectionConfidence.REJECTED
            )
        )

        def open_sequential(self, context: ReaderContext) -> ToysReader:
            return ToysReader(context)

    pair = ArchiveFormat(ContainerFormat("toys-probed"), StreamFormat.GZIP)
    data = _gz(build_toys(_ENTRIES))
    with registration_scope():
        register_format(Probed)
        named = detect_format(_write(tmp_path, data, "t.ptoys.gz"))
        assert (named.format, named.confidence) == (
            pair,
            DetectionConfidence.PROBABLE,
        )
        assert named.corroborated


_SCRIPT = b'#!/bin/sh\necho "installing"\ntail -n +4 "$0" | tar xz\nexit 0\n'


def _uu(data: bytes) -> bytes:
    lines = [binascii.b2a_uu(data[i : i + 45]) for i in range(0, len(data), 45)]
    return b"begin 640 stored.bin\n" + b"".join(lines) + b"`\nend\n"


@pytest.mark.parametrize(
    "wrap",
    [_gz, lambda d: _SCRIPT + _gz(d), _uu],
    ids=["gzip", "script-then-gzip", "uuencode"],
)
def test_a_weak_inner_match_keeps_the_wrapper_format(
    wrap: Callable[[bytes], bytes],
) -> None:
    """Behind any wrapper, a weak inner match does not switch formats: the source is
    reported as it is without the plugin, so it opens as the wrapper it surely is."""
    fmt = ArchiveFormat(ContainerFormat("toys-probed"), StreamFormat.UNCOMPRESSED)

    class Probed(SequentialFormatHandler):
        format = fmt
        extensions = (".ptoys",)
        probe = staticmethod(
            lambda prefix: (
                DetectionConfidence.GUESS
                if prefix.startswith(_MAGIC)
                else DetectionConfidence.REJECTED
            )
        )

        def open_sequential(self, context: ReaderContext) -> ToysReader:
            return ToysReader(context)

    data = wrap(build_toys(_ENTRIES))
    probing = archivey.ArchiveyConfig(always_probe_content=True)
    without = detect_format(io.BytesIO(data), config=probing)
    with registration_scope():
        register_format(Probed)
        info = detect_format(io.BytesIO(data), config=probing)
    assert info.format.container != ContainerFormat("toys-probed")
    assert (info.format, info.confidence, info.corroborated) == (
        without.format,
        without.confidence,
        without.corroborated,
    )


def test_compressed_bytes_that_are_not_the_format_stay_a_compressed_file(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    path = _write(tmp_path, _gz(b"plain text\n" * 100), "t.toys.gz")
    info = detect_format(path)
    assert info.format == ArchiveFormat.GZ
    # A deferred inner determination, as for a .tar.gz, not a conflict.
    assert DiagnosticCode.FORMAT_EXTENSION_CONFLICT not in info.diagnostics.counts


def test_random_access_inside_a_compression_stream(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    path = _write(tmp_path, _gz(build_toys(_ENTRIES)), "t.toys.gz")
    with open_archive(path) as reader:
        assert reader.format == _TOYS_GZ
        assert [m.name for m in reader.members()] == [
            "docs/",
            "docs/a.txt",
            "link",
            "b.bin",
            "empty",
        ]
        assert reader.get("link").link_target == "docs/a.txt"  # type: ignore[union-attr]
        # Out of archive order: going back decodes again from the start.
        assert reader.read("b.bin") == _DATA["b.bin"]
        with reader.open("docs/a.txt") as stream:
            assert stream.read() == b"alpha\n"
            assert stream.verified is archivey.types.Verification.CHECKSUM
        info = reader.info
        assert info.is_solid
        assert info.cost.listing_cost is ListingCost.REQUIRES_DECOMPRESSION
        assert info.cost.access_cost is AccessCost.SOLID
        assert info.cost.solid_block_count == 1


# Members that do not compress, so decoding the archive twice reads its bytes twice.
_INCOMPRESSIBLE = [
    ("docs", MemberType.DIRECTORY, b""),
    ("one.bin", MemberType.FILE, random.Random(1).randbytes(300_000)),
    ("two.bin", MemberType.FILE, random.Random(2).randbytes(300_000)),
    ("three.bin", MemberType.FILE, random.Random(3).randbytes(300_000)),
]


def _one_pass_archive(shape: str) -> bytes:
    if shape == "gzip":
        return _gz(build_toys(_INCOMPRESSIBLE))
    # Part-way: the first member stored, the rest in a gzip stream the walk opens.
    name = StreamFormat.GZIP.value.encode()
    return (
        build_toys(_INCOMPRESSIBLE[:2], end=False)
        + _HEADER.pack(_MAGIC, b"Z", len(name), 0, 0)
        + name
        + _gz(build_toys(_INCOMPRESSIBLE[2:]))
    )


@pytest.mark.parametrize("shape", ["gzip", "part-way"])
@pytest.mark.parametrize("call", ["extract_all", "stream_members"])
def test_random_access_pass_decodes_once(
    toys: ArchiveFormat, rpmish: ArchiveFormat, tmp_path: Path, shape: str, call: str
) -> None:
    """A random-access pass over a compressed archive reads the member data through
    the walk, so the archive is read once, not once for the headers and again for
    the data."""
    data = _one_pass_archive(shape)
    source = CountingBytesIO(data)
    fmt = _TOYS_GZ if shape == "gzip" else rpmish
    with open_archive(source, format=fmt) as reader:  # type: ignore[arg-type]
        if call == "extract_all":
            reader.extract_all(tmp_path / "out")
            got = {
                name: (tmp_path / "out" / name).read_bytes()
                for name, kind, _ in _INCOMPRESSIBLE
                if kind is MemberType.FILE
            }
        else:
            got = {m.name: s.read() for m, s in reader.stream_members() if s}
        # The pass listed the archive as it went.
        assert [m.name for m in reader.members()] == [
            "docs/",
            "one.bin",
            "two.bin",
            "three.bin",
        ]
    assert got == {n: d for n, k, d in _INCOMPRESSIBLE if k is MemberType.FILE}
    assert source.bytes_read < len(data) * 1.2, (source.bytes_read, len(data))


@pytest.mark.parametrize("mode", ["plain", "gzip", "pipe"])
def test_extract_past_a_listing_limit_writes_the_members_before_it(
    toys: ArchiveFormat, tmp_path: Path, mode: str
) -> None:
    """The pass registers each member with the limits enforced: the members before the
    one that crosses a limit are written, then ``ResourceLimitError`` is raised, in
    either access mode (DR-5; ``dev-docs/topics/extraction.md``)."""
    data = build_toys(_INCOMPRESSIBLE)
    if mode == "gzip":
        data = _gz(data)
    config = archivey.ArchiveyConfig(
        listing_limits=archivey.config.ListingLimits(max_members=3)
    )
    source = (
        NonSeekableBytesIO(data)
        if mode == "pipe"
        else _write(tmp_path, data, "t.toys.gz" if mode == "gzip" else "t.toys")
    )
    dest = tmp_path / "out"
    with (
        open_archive_or_pipe(source, config=config, pipe=mode == "pipe") as reader,
        pytest.raises(archivey.ResourceLimitError),
    ):
        reader.extract_all(dest)
    assert (dest / "one.bin").read_bytes() == _INCOMPRESSIBLE[1][2]
    assert (dest / "two.bin").read_bytes() == _INCOMPRESSIBLE[2][2]
    assert not (dest / "three.bin").exists()


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_stream_members_inside_a_compression_stream(
    toys: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    data = _gz(build_toys(_ENTRIES))
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data, "t.toys.gz")
    with open_archive_or_pipe(source, **open_mode(source, streaming=True)) as reader:
        assert reader.format == _TOYS_GZ
        seen = {
            m.name: (s.read() if s is not None else m.link_target)
            for m, s in reader.stream_members()
        }
    assert seen["b.bin"] == _DATA["b.bin"]
    assert seen["link"] == "docs/a.txt"


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_extract_all_inside_a_compression_stream(
    toys: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    data = _gz(build_toys(_ENTRIES))
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data, "t.toys.gz")
    dest = tmp_path / "out"
    with open_archive_or_pipe(source, pipe=pipe) as reader:
        reader.extract_all(dest)
    assert (dest / "b.bin").read_bytes() == _DATA["b.bin"]
    assert os.readlink(dest / "link") == os.path.join("docs", "a.txt")


def test_an_os_pipe_inside_a_compression_stream(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    data = _gz(build_toys(_ENTRIES))
    read_fd, write_fd = os.pipe()

    def write() -> None:
        with open(write_fd, "wb") as out:
            out.write(data)

    writer = threading.Thread(target=write)
    writer.start()
    dest = tmp_path / "out"
    try:
        with (
            open(read_fd, "rb", buffering=0) as pipe,
            open_pipe(pipe) as reader,
        ):
            assert reader.format == _TOYS_GZ
            reader.extract_all(dest)
    finally:
        writer.join()
    assert (dest / "b.bin").read_bytes() == _DATA["b.bin"]


def test_concurrent_reads_inside_a_compression_stream(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    path = _write(tmp_path, _gz(build_toys(_ENTRIES)), "t.toys.gz")
    results: dict[str, bytes] = {}
    with open_archive(path, concurrent_operations=True) as reader:

        def read(name: str) -> None:
            results[name] = reader.read(name)

        threads = [
            threading.Thread(target=read, args=(name,))
            for name in ("b.bin", "docs/a.txt") * 4
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert results == {"b.bin": _DATA["b.bin"], "docs/a.txt": b"alpha\n"}


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_cut_compression_stream_keeps_the_members_before_it(
    toys: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    data = _gz(build_toys(_ENTRIES))
    cut = data[: len(data) // 2]
    source = NonSeekableBytesIO(cut) if pipe else _write(tmp_path, cut, "t.toys.gz")
    names = []
    with (
        open_archive_or_pipe(source, pipe=pipe) as reader,
        pytest.raises(TruncatedError),
    ):
        for member, stream in reader.stream_members():
            names.append(member.name)
            if stream is not None:
                stream.read()
    assert names[:3] == ["docs/", "docs/a.txt", "link"]


def test_bytes_after_the_compression_stream_are_reported(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    path = _write(tmp_path, _gz(build_toys(_ENTRIES)) + b"junk", "t.toys.gz")
    with open_archive(path, streaming=True) as reader:
        for _, stream in reader.stream_members():
            if stream is not None:
                stream.read()
        counts = reader.diagnostics.counts
    assert counts[DiagnosticCode.ARCHIVE_TRAILING_DATA] == 1


def test_a_sequential_magic_must_end_within_512_bytes() -> None:
    class Late(ToysHandler):
        format = ArchiveFormat(
            ContainerFormat("toys-closing"), StreamFormat.UNCOMPRESSED
        )
        extensions = (".late",)
        magic = (Magic(510, b"LATE"),)

    with (
        registration_scope(),
        pytest.raises(ArchiveyUsageError, match="within the first 512 bytes"),
    ):
        register_format(Late)


def test_a_compressed_extension_another_format_claims_is_refused() -> None:
    class Gzipped(ToysHandler):
        format = ArchiveFormat(
            ContainerFormat("toys-closing"), StreamFormat.UNCOMPRESSED
        )
        extensions = (".toys.gz",)

    with registration_scope():
        register_format(Gzipped)
        # TOYS would add ".toys.gz" for its gzip pair.
        with pytest.raises(ArchiveyUsageError, match=r"'\.toys\.gz' is already"):
            register_format(ToysHandler)


# --- ForwardStream.decompress: compression that starts part-way (an RPM payload) ---


class _RpmishReader(ToysReader):
    """TOYS with one more header type: ``Z``, whose name is a ``StreamFormat`` value.
    Everything after it is that compression stream, holding more TOYS headers."""

    # Where the ``Z`` header's name is looked up.
    stream_formats: Callable[[str], StreamFormat] = StreamFormat

    def archive_info(self) -> ReaderArchiveInfo:
        # The walk decompresses part-way, so the archive says it is solid up front.
        return ReaderArchiveInfo(is_solid=True)

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        while True:
            at = stream.offset
            magic, code, name_len, length, crc = stream.read_struct(_HEADER)
            if magic != _MAGIC:
                raise CorruptionError(f"no TOYS header at offset {at}")
            if code == b"E":
                return
            raw = stream.read_exact(name_len)
            if code == b"Z":
                stream = stream.decompress(type(self).stream_formats(raw.decode()))
                continue
            member = ArchiveMember(
                type=_TYPES[code], name=self._context.decode_name(raw), raw_name=raw
            )
            yield MemberSpan(
                member,
                length,
                (MemberDigest("crc32", crc.to_bytes(4, "big")),)
                if code == b"F"
                else (),
            )
            stream.skip(_pad(length))


def build_rpmish(
    stream: StreamFormat = StreamFormat.GZIP,
    compress: Callable[[bytes], bytes] = lambda data: gzip.compress(data, mtime=0),
    *,
    after: bytes = b"",
) -> bytes:
    """Two members stored as they are, then a ``Z`` header and the rest compressed."""
    head = build_toys(_ENTRIES[:2], end=False)
    name = stream.value.encode()
    switch = _HEADER.pack(_MAGIC, b"Z", len(name), 0, 0) + name
    return head + switch + compress(build_toys(_ENTRIES[2:])) + after


@pytest.fixture
def rpmish() -> Iterator[ArchiveFormat]:
    with registration_scope():
        yield _variant(_RpmishReader, ContainerFormat("toys-rpmish"))


_RPM_NAMES = ["docs/", "docs/a.txt", "link", "b.bin", "empty"]


@pytest.mark.parametrize(
    ("stream", "compress"),
    [
        (StreamFormat.GZIP, lambda data: gzip.compress(data, mtime=0)),
        (StreamFormat.XZ, lzma.compress),
        (StreamFormat.BZIP2, bz2.compress),
    ],
    ids=["gz", "xz", "bz2"],
)
def test_decompress_part_way_random_access(
    rpmish: ArchiveFormat,
    tmp_path: Path,
    stream: StreamFormat,
    compress: Callable[[bytes], bytes],
) -> None:
    path = _write(tmp_path, build_rpmish(stream, compress))
    with open_archive(path, format=rpmish) as reader:
        assert [m.name for m in reader.members()] == _RPM_NAMES
        assert reader.get("link").link_target == "docs/a.txt"  # type: ignore[union-attr]
        # Out of order, across the switch, and back.
        assert reader.read("b.bin") == _DATA["b.bin"]
        assert reader.read("docs/a.txt") == b"alpha\n"
        assert reader.read("empty") == b""
        with reader.open("b.bin") as member_stream:
            assert member_stream.read() == _DATA["b.bin"]
            assert member_stream.verified is archivey.types.Verification.CHECKSUM
        assert reader.info.is_solid
        assert reader.info.cost.access_cost is AccessCost.SOLID


def _rpmish_of(payload: bytes) -> bytes:
    """One stored member, then a ``Z`` header and ``payload`` as the gzip stream."""
    name = StreamFormat.GZIP.value.encode()
    switch = _HEADER.pack(_MAGIC, b"Z", len(name), 0, 0) + name
    return build_toys(_ENTRIES[1:2], end=False) + switch + payload


_LAYER_FILES = [
    (name, MemberType.FILE, random.Random(i).randbytes(60_000))
    for i, name in enumerate(("x.bin", "y.bin", "z.bin"))
]


def test_by_name_access_after_damage_in_a_decompress_layer_reports_its_check(
    rpmish: ArchiveFormat,
) -> None:
    """A stream the walk starts part-way with ``decompress()`` holds members too: when
    the listing ends on damage before that stream's end, a member found by name is
    returned and ``DIGEST_UNVERIFIABLE`` (``listing_ended_early``) names the stream,
    as for a compressed TAR."""
    raw = _rpmish_of(gzip.compress(build_toys(_LAYER_FILES), mtime=0)[:-40_000])
    seen: list[Diagnostic] = []
    with open_archive(
        io.BytesIO(raw), format=rpmish, on_diagnostic=seen.append
    ) as reader:
        assert isinstance(reader.members_report().error, TruncatedError)
        assert reader.read("x.bin") == _LAYER_FILES[0][2]
        assert reader.read("docs/a.txt") == _DATA["docs/a.txt"]
    [unverified] = [d for d in seen if d.code is DiagnosticCode.DIGEST_UNVERIFIABLE]
    assert isinstance(unverified.context, DigestContext)
    assert unverified.context.reason == "listing_ended_early"
    assert unverified.context.algorithm == "gz stream checksum"


def test_a_damaged_decompress_layer_reports_only_for_the_members_it_holds(
    rpmish: ArchiveFormat,
) -> None:
    """A member stored before the ``decompress()`` switch is not in the layer's stream:
    its bytes never passed through it, so the layer's unreached check says nothing
    about it. It reads with no report, under ``STRICT`` too, before and after a lookup
    of a member inside the layer, which is refused."""
    raw = _rpmish_of(gzip.compress(build_toys(_LAYER_FILES), mtime=0)[:-40_000])
    seen: list[Diagnostic] = []
    with open_archive(io.BytesIO(raw), format=rpmish, on_diagnostic=seen.append) as r:
        assert isinstance(r.members_report().error, TruncatedError)
        assert r.read("docs/a.txt") == _DATA["docs/a.txt"]
        assert r.get("docs/a.txt") is not None
        assert DiagnosticCode.DIGEST_UNVERIFIABLE not in {d.code for d in seen}
        assert r.read("x.bin") == _LAYER_FILES[0][2]
        assert [d.code for d in seen].count(DiagnosticCode.DIGEST_UNVERIFIABLE) == 1
    strict = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with open_archive(io.BytesIO(raw), format=rpmish, config=strict) as r:
        assert r.read("docs/a.txt") == _DATA["docs/a.txt"]
        for _ in range(2):
            with pytest.raises(archivey.exceptions.DiagnosticRaisedError):
                r.read("x.bin")
        assert r.read("docs/a.txt") == _DATA["docs/a.txt"]


def test_a_link_through_a_damaged_decompress_layer_reports_its_check(
    rpmish: ArchiveFormat,
) -> None:
    """A stored link whose chain passes through a link inside the layer reads the file
    that link names: unchecked bytes chose it, so the layer's unreached check is
    reported though the first link and the file it ends at are both stored outside
    the layer. The stored file read by its own name depends on nothing in the layer."""
    name = StreamFormat.GZIP.value.encode()
    head = build_toys(
        [
            ("first", MemberType.FILE, b"one"),
            ("second", MemberType.FILE, b"two"),
            ("alias", MemberType.SYMLINK, b"inner"),
        ],
        end=False,
    )
    layer = build_toys([("inner", MemberType.SYMLINK, b"second"), *_LAYER_FILES])
    switch = _HEADER.pack(_MAGIC, b"Z", len(name), 0, 0) + name
    raw = head + switch + gzip.compress(layer, mtime=0)[:-40_000]
    seen: list[Diagnostic] = []
    with open_archive(io.BytesIO(raw), format=rpmish, on_diagnostic=seen.append) as r:
        assert isinstance(r.members_report().error, TruncatedError)
        assert r.read("second") == b"two"
        assert DiagnosticCode.DIGEST_UNVERIFIABLE not in {d.code for d in seen}
        assert r.read("alias") == b"two"
        assert [d.code for d in seen].count(DiagnosticCode.DIGEST_UNVERIFIABLE) == 1
    strict = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with open_archive(io.BytesIO(raw), format=rpmish, config=strict) as r:
        assert r.read("second") == b"two"
        for _ in range(2):
            with pytest.raises(archivey.exceptions.DiagnosticRaisedError):
                r.read("alias")
        assert r.read("second") == b"two"


def test_a_link_chain_outside_a_damaged_decompress_layer_is_walked_once(
    rpmish: ArchiveFormat, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chain of stored links that never enters the layer reports nothing, so no
    report ends the question: the answer is kept for the chain, and many lookups do
    not walk it again. A chain that ends inside the layer is kept the same way and
    still reports once."""
    from archivey.internal.base_reader import BaseArchiveReader

    links = 200
    name = StreamFormat.GZIP.value.encode()
    head = build_toys(
        [
            ("first", MemberType.FILE, b"one"),
            *(
                (f"l{at}", MemberType.SYMLINK, f"l{at + 1}".encode())
                for at in range(links - 1)
            ),
            (f"l{links - 1}", MemberType.SYMLINK, b"first"),
            *(
                (f"in{at}", MemberType.SYMLINK, f"in{at + 1}".encode())
                for at in range(links - 1)
            ),
            (f"in{links - 1}", MemberType.SYMLINK, b"x.bin"),
        ],
        end=False,
    )
    switch = _HEADER.pack(_MAGIC, b"Z", len(name), 0, 0) + name
    raw = head + switch + gzip.compress(build_toys(_LAYER_FILES), mtime=0)[:-40_000]
    followed = 0
    find = BaseArchiveReader._find_link_target

    def counting(self, member, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal followed
        followed += 1
        return find(self, member, **kwargs)

    seen: list[Diagnostic] = []
    with open_archive(io.BytesIO(raw), format=rpmish, on_diagnostic=seen.append) as r:
        assert isinstance(r.members_report().error, TruncatedError)
        monkeypatch.setattr(BaseArchiveReader, "_find_link_target", counting)
        for _ in range(40):
            assert r.get("l0") is not None
            assert r.get(f"l{links // 2}") is not None
        assert followed <= 2 * links
        assert DiagnosticCode.DIGEST_UNVERIFIABLE not in {d.code for d in seen}
        for _ in range(40):
            assert r.get(f"in{links // 2}") is not None
            assert r.get("in0") is not None
        assert followed <= 4 * links
        assert [d.code for d in seen].count(DiagnosticCode.DIGEST_UNVERIFIABLE) == 1
    strict = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with open_archive(io.BytesIO(raw), format=rpmish, config=strict) as r:
        for _ in range(3):
            assert r.get("l0") is not None
            with pytest.raises(archivey.exceptions.DiagnosticRaisedError):
                r.get("in0")


def test_a_chain_that_ends_at_a_link_with_no_target_is_walked_once(
    rpmish: ArchiveFormat, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chain outside the layer whose last link has no target is kept too: nothing
    reports it, so nothing else ends the question. The kept answer names the link it
    waits on, and a target that link gets later is followed from there: a chain it
    leads into the damaged layer reports then."""
    from archivey.internal.base_reader import BaseArchiveReader

    links = 200
    name = StreamFormat.GZIP.value.encode()
    head = build_toys(
        [
            ("first", MemberType.FILE, b"one"),
            *(
                (f"l{at}", MemberType.SYMLINK, f"l{at + 1}".encode())
                for at in range(links - 1)
            ),
            (f"l{links - 1}", MemberType.SYMLINK, b""),
        ],
        end=False,
    )
    switch = _HEADER.pack(_MAGIC, b"Z", len(name), 0, 0) + name
    raw = head + switch + gzip.compress(build_toys(_LAYER_FILES), mtime=0)[:-40_000]
    followed = 0
    find = BaseArchiveReader._find_link_target

    def counting(self, member, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal followed
        followed += 1
        return find(self, member, **kwargs)

    seen: list[Diagnostic] = []
    with open_archive(io.BytesIO(raw), format=rpmish, on_diagnostic=seen.append) as r:
        assert isinstance(r.members_report().error, TruncatedError)
        monkeypatch.setattr(BaseArchiveReader, "_find_link_target", counting)
        for _ in range(40):
            assert r.get("l0") is not None
            assert r.get(f"l{links // 2}") is not None
        assert followed <= 2 * links
        assert DiagnosticCode.DIGEST_UNVERIFIABLE not in {d.code for d in seen}
        # The target arrives (as one stored in member data does on a later read).
        last = r.get(f"l{links - 1}")
        assert last is not None and not last.link_target
        last.link_target = "x.bin"
        followed = 0
        for _ in range(40):
            assert r.get(f"l{links // 2}") is not None
            assert r.get("l0") is not None
        assert followed <= 4
        assert [d.code for d in seen].count(DiagnosticCode.DIGEST_UNVERIFIABLE) == 1


def test_by_name_access_in_a_whole_decompress_layer_reports_nothing(
    rpmish: ArchiveFormat,
) -> None:
    """The layer's stream is whole and what it holds is cut: the walk reached the
    stream's end, where its check passed, so nothing is unverified."""
    raw = _rpmish_of(gzip.compress(build_toys(_LAYER_FILES)[:-40_000], mtime=0))
    seen: list[Diagnostic] = []
    with open_archive(io.BytesIO(raw), format=rpmish, on_diagnostic=seen.append) as r:
        assert isinstance(r.members_report().error, TruncatedError)
        assert r.read("x.bin") == _LAYER_FILES[0][2]
    assert DiagnosticCode.DIGEST_UNVERIFIABLE not in {d.code for d in seen}
    strict = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with open_archive(io.BytesIO(raw), format=rpmish, config=strict) as r:
        assert r.read("x.bin") == _LAYER_FILES[0][2]


def test_decompress_part_way_cost_is_known_at_open(
    rpmish: ArchiveFormat, tmp_path: Path
) -> None:
    """The plugin declares the archive solid, so the receipt does not change when
    the walk reaches decompress()."""
    path = _write(tmp_path, build_rpmish())
    with open_archive(path, format=rpmish) as reader:
        before = reader.info
        reader.members()
        after = reader.info
    assert before.is_solid and after.is_solid
    assert before.cost == after.cost
    assert before.cost.access_cost is AccessCost.SOLID
    assert before.cost.listing_cost is ListingCost.REQUIRES_DECOMPRESSION


def test_decompress_part_way_on_a_pipe_held_open(
    rpmish: ArchiveFormat, tmp_path: Path
) -> None:
    """The whole archive is in the pipe and its writer keeps it open: the pass ends
    without waiting for the writer, as for a TAR (the codec is fed what has
    arrived)."""
    read_fd, write_fd = os.pipe()
    os.write(write_fd, build_rpmish())
    got: dict[str, bytes] = {}

    def read() -> None:
        with (
            open(read_fd, "rb", buffering=0) as pipe,
            open_pipe(pipe, format=rpmish) as reader,
        ):
            for member, stream in reader.stream_members():
                if stream is not None:
                    got[member.name] = stream.read()

    reader_thread = threading.Thread(target=read, daemon=True)
    reader_thread.start()
    reader_thread.join(30)
    finished = not reader_thread.is_alive()
    os.close(write_fd)
    reader_thread.join(30)
    assert finished, "the pass waited for the writer to close the pipe"
    assert got["b.bin"] == _DATA["b.bin"]


def _build_nested() -> bytes:
    """Two stored members, then gzip holding two more and an xz switch inside it."""

    def switch(stream: StreamFormat) -> bytes:
        name = stream.value.encode()
        return _HEADER.pack(_MAGIC, b"Z", len(name), 0, 0) + name

    inner = (
        build_toys(_ENTRIES[2:4], end=False)
        + switch(StreamFormat.XZ)
        + lzma.compress(build_toys(_ENTRIES[4:]))
    )
    return (
        build_toys(_ENTRIES[:2], end=False)
        + switch(StreamFormat.GZIP)
        + gzip.compress(inner, mtime=0)
    )


@pytest.mark.parametrize("mode", ["file", "stream-file", "stream-pipe", "held-pipe"])
def test_decompress_part_way_nested(
    rpmish: ArchiveFormat, tmp_path: Path, mode: str
) -> None:
    """A walk can call decompress() again on the stream decompress() returned: the
    layers stack, on a file, a pipe, and a pipe whose writer keeps it open."""
    data = _build_nested()
    got: dict[str, bytes | str | None] = {}

    def read(source: object) -> None:
        with open_archive_or_pipe(
            source, **open_mode(source, streaming=mode != "file"), format=rpmish
        ) as reader:
            if mode == "file":
                # Random access, out of order, into both layers.
                got["empty"] = reader.read("empty")
                got["b.bin"] = reader.read("b.bin")
                got["docs/a.txt"] = reader.read("docs/a.txt")
                return
            for member, stream in reader.stream_members():
                got[member.name] = (
                    stream.read() if stream is not None else member.link_target
                )

    if mode == "held-pipe":
        read_fd, write_fd = os.pipe()
        os.write(write_fd, data)

        def run() -> None:
            with open(read_fd, "rb", buffering=0) as pipe:
                read(pipe)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(30)
        finished = not thread.is_alive()
        os.close(write_fd)
        thread.join(30)
        assert finished, "the pass waited for the writer to close the pipe"
    else:
        read(
            NonSeekableBytesIO(data)
            if mode == "stream-pipe"
            else _write(tmp_path, data)
        )
    if mode != "file":
        assert list(got) == _RPM_NAMES
        assert got["link"] == "docs/a.txt"
    assert got["docs/a.txt"] == b"alpha\n"
    assert got["b.bin"] == _DATA["b.bin"]
    assert got["empty"] == b""


def test_decompress_part_way_layer_close_errors_are_all_reported(
    rpmish: ArchiveFormat, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every layer is closed when one close raises; the first error propagates and
    the later ones are notes on it, not dropped."""
    path = _write(tmp_path, _build_nested())
    close = ReadAheadStream.close

    def failing_close(self: ReadAheadStream) -> None:
        was_closed = self.closed
        close(self)
        if not was_closed:
            raise OSError("close failed")

    monkeypatch.setattr(ReadAheadStream, "close", failing_close)
    with (
        pytest.raises(OSError, match="close failed") as raised,
        open_archive(path, streaming=True, format=rpmish) as reader,
    ):
        for _ in reader.stream_members():
            pass
    assert any("closing another layer failed" in n for n in raised.value.__notes__)


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_decompress_part_way_ratio_guard(
    rpmish: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    """The decoded payload is under the caller's decompression-ratio guard."""
    entries = [*_ENTRIES[:2], ("bomb.bin", MemberType.FILE, bytes(8 << 20))]
    name = StreamFormat.GZIP.value.encode()
    data = (
        build_toys(entries[:2], end=False)
        + _HEADER.pack(_MAGIC, b"Z", len(name), 0, 0)
        + name
        + gzip.compress(build_toys(entries[2:]), mtime=0)
    )
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(
            max_ratio=100.0,
            ratio_activation_threshold=1 << 20,
            # A pipe has no size: the live guard, on compressed bytes counted.
            live_ratio_activation_threshold=1 << 20,
        )
    )
    with (
        open_archive_or_pipe(source, pipe=pipe, format=rpmish, config=config) as reader,
        pytest.raises(ResourceLimitError, match="ratio"),
    ):
        reader.extract_all(tmp_path / "out")


# Small floors, so a few MiB of zeros break the default ratio of 800:1 on a file
# (static) and on a pipe (live) alike.
_RATIO_CONFIG = ArchiveyConfig(
    decoder_limits=DecoderLimits(
        ratio_activation_threshold=1 << 20, live_ratio_activation_threshold=1 << 20
    )
)
_BOMB_SIZE = 16 << 20


def _ratio_source(data: bytes, tmp_path: Path, mode: str) -> Path | BinaryIO:
    if mode == "pipe":
        return NonSeekableBytesIO(data)
    if mode == "unknown-size":
        # Seekable, of a type whose size archivey does not know: the live ratio.
        return ShortReadBytesIO(data, max_chunk=1 << 20)
    if mode == "spooled":
        # Also of unknown size while it holds a BytesIO.
        spooled = tempfile.SpooledTemporaryFile(max_size=len(data) + 1)  # noqa: SIM115
        spooled.write(data)
        spooled.seek(0)
        return cast(BinaryIO, spooled)
    return _write(tmp_path, data)


# The modes that open the archive for random access, not as a pass.
_RANDOM_ACCESS = ("file", "unknown-size", "spooled")


def _list_all(reader: ArchiveReader, mode: str) -> None:
    """Walk every member and read no member data, as listing does."""
    if mode in _RANDOM_ACCESS:
        reader.members()
    else:
        for _member, _stream in reader.stream_members():
            pass


@pytest.mark.parametrize("mode", ["file", "unknown-size", "stream-file", "pipe"])
def test_decompress_part_way_listing_is_held_to_the_ratio(
    rpmish: ArchiveFormat, tmp_path: Path, mode: str
) -> None:
    """Listing decodes the payload a walk opens part-way, so the payload is held to
    the decompression ratio while listing, as a whole-file compression stream is."""
    name = StreamFormat.BZIP2.value.encode()
    data = (
        build_toys(_ENTRIES[:2], end=False)
        + _HEADER.pack(_MAGIC, b"Z", len(name), 0, 0)
        + name
        + bz2.compress(build_toys([("bomb", MemberType.FILE, bytes(_BOMB_SIZE))]))
    )
    with (
        open_archive_or_pipe(
            _ratio_source(data, tmp_path, mode),
            streaming=mode not in _RANDOM_ACCESS,
            pipe=mode == "pipe",
            format=rpmish,
            config=_RATIO_CONFIG,
        ) as reader,
        pytest.raises(ResourceLimitError, match="ratio"),
    ):
        _list_all(reader, mode)


def test_decompress_part_way_layers_share_one_ratio_count(
    rpmish: ArchiveFormat, tmp_path: Path
) -> None:
    """The layers of one walk count toward one total: a payload nested in another
    adds its output to its parent's, so nesting does not multiply the bound."""
    xz = StreamFormat.XZ.value.encode()
    gz = StreamFormat.GZIP.value.encode()
    half = 3 << 20
    inner = build_toys([("b", MemberType.FILE, bytes(half))])
    middle = (
        build_toys([("a", MemberType.FILE, bytes(half))], end=False)
        + _HEADER.pack(_MAGIC, b"Z", len(xz), 0, 0)
        + xz
        + lzma.compress(inner)
    )
    data = (
        _HEADER.pack(_MAGIC, b"Z", len(gz), 0, 0)
        + gz
        + gzip.compress(middle, mtime=0, compresslevel=9)
    )
    # Each layer alone stays under the limit; the two together do not.
    max_ratio = (len(middle) + 1000) / len(data)
    assert len(middle) + len(inner) > max_ratio * len(data)
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(max_ratio=max_ratio, ratio_activation_threshold=0)
    )
    with (
        open_archive(_write(tmp_path, data), format=rpmish, config=config) as reader,
        pytest.raises(ResourceLimitError, match="ratio"),
    ):
        reader.members()


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_decompress_part_way_streaming(
    rpmish: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    data = build_rpmish()
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    with open_archive_or_pipe(
        source, **open_mode(source, streaming=True), format=rpmish
    ) as reader:
        seen = {
            m.name: (s.read() if s is not None else m.link_target)
            for m, s in reader.stream_members()
        }
    assert list(seen) == _RPM_NAMES
    assert seen["b.bin"] == _DATA["b.bin"]
    assert seen["link"] == "docs/a.txt"


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_decompress_part_way_extract_all(
    rpmish: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    data = build_rpmish()
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    dest = tmp_path / "out"
    with open_archive_or_pipe(source, pipe=pipe, format=rpmish) as reader:
        reader.extract_all(dest)
    assert (dest / "docs" / "a.txt").read_bytes() == b"alpha\n"
    assert (dest / "b.bin").read_bytes() == _DATA["b.bin"]


def test_decompress_part_way_concurrent_reads(
    rpmish: ArchiveFormat, tmp_path: Path
) -> None:
    path = _write(tmp_path, build_rpmish())
    results: dict[str, bytes] = {}
    with open_archive(path, format=rpmish, concurrent_operations=True) as reader:

        def read(name: str) -> None:
            results[name] = reader.read(name)

        threads = [
            threading.Thread(target=read, args=(name,))
            for name in ("b.bin", "docs/a.txt") * 4
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert results == {"b.bin": _DATA["b.bin"], "docs/a.txt": b"alpha\n"}


def test_decompress_part_way_walks_again(rpmish: ArchiveFormat, tmp_path: Path) -> None:
    """A second pass walks from the start again and reads through the layer the
    first one opened."""
    path = _write(tmp_path, build_rpmish())
    with open_archive(path, format=rpmish) as reader:
        for _ in range(2):
            got = {
                m.name: s.read() for m, s in reader.stream_members() if s is not None
            }
            assert got["b.bin"] == _DATA["b.bin"]


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_decompress_part_way_cut_short(
    rpmish: ArchiveFormat, tmp_path: Path, pipe: bool
) -> None:
    data = build_rpmish()
    cut = data[: len(data) - 200]
    source = NonSeekableBytesIO(cut) if pipe else _write(tmp_path, cut)
    names = []
    with (
        open_archive_or_pipe(source, pipe=pipe, format=rpmish) as reader,
        pytest.raises(TruncatedError),
    ):
        for member, stream in reader.stream_members():
            names.append(member.name)
            if stream is not None:
                stream.read()
    assert names[:2] == ["docs/", "docs/a.txt"]


def test_decompress_part_way_trailing_bytes_are_reported(
    rpmish: ArchiveFormat, tmp_path: Path
) -> None:
    path = _write(tmp_path, build_rpmish(after=b"junk"))
    with open_archive(path, streaming=True, format=rpmish) as reader:
        for _, stream in reader.stream_members():
            if stream is not None:
                stream.read()
        counts = reader.diagnostics.counts
    assert counts[DiagnosticCode.ARCHIVE_TRAILING_DATA] == 1


def test_decompress_part_way_misuse(rpmish: ArchiveFormat, tmp_path: Path) -> None:
    seen: list[ForwardStream] = []

    class Keeps(_RpmishReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            seen.append(stream)
            yield from super().walk(stream)

    class Plain(_RpmishReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            stream.decompress(StreamFormat.UNCOMPRESSED)
            yield from ()

    path = _write(tmp_path, build_rpmish())
    keeps = _variant(Keeps, ContainerFormat("toys-sum16"))
    with open_archive(path, format=keeps) as reader:
        reader.members()
    with pytest.raises(PluginError, match="handed to decompress"):
        seen[0].read(1)
    plain = _variant(Plain, ContainerFormat("toys-bad-size"))
    with pytest.raises(PluginError, match="compression stream format"):
        open_archive(path, format=plain)


def test_decompress_misuse_is_not_offered_to_the_plugin_translator(
    rpmish: ArchiveFormat, tmp_path: Path
) -> None:
    """A plugin whose translator maps every ValueError to corruption still gets its
    own misuse back as a plugin bug, not as a damaged archive."""

    class Plain(_RpmishReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            stream.decompress(StreamFormat.UNCOMPRESSED)
            yield from ()

        def translate_exception(self, exc: Exception) -> ArchiveyError | None:
            if isinstance(exc, ValueError):
                return CorruptionError(f"translated: {exc}")
            return None

    class Reuses(Plain):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            stream.read_exact(_HEADER.size)
            stream.decompress(StreamFormat.GZIP)
            stream.read(1)
            yield from ()

    path = _write(tmp_path, build_rpmish())
    with pytest.raises(PluginError, match="compression stream format"):
        open_archive(path, format=_variant(Plain, ContainerFormat("toys-bad-size")))
    with pytest.raises(PluginError, match="handed to decompress"):
        open_archive(path, format=_variant(Reuses, ContainerFormat("toys-sum16")))


# A format whose library decodes each member itself (as ACE's or a libarchive
# wrapper's does): the reader hands each member's data over as MemberSpan.data, a
# stream that reads the walk's own stream, good until the walk moves on.
_ZHEADER = struct.Struct(
    "<2scHIqI"
)  # magic, type, name length, stored length, size, CRC


def build_decoded(
    entries: list[tuple[str, MemberType, bytes]],
    *,
    sizes: dict[int, int] | None = None,
    crcs: dict[int, int] | None = None,
) -> bytes:
    """Each member's data zlib-compressed; ``sizes`` overrides the listed size (-1 for
    none), ``crcs`` the stored CRC-32."""
    out = bytearray()
    for i, (name, kind, payload) in enumerate(entries):
        raw = name.encode()
        stored = zlib.compress(payload)
        size = (sizes or {}).get(i, len(payload))
        crc = (crcs or {}).get(i, zlib.crc32(payload))
        out += _ZHEADER.pack(b"TZ", _CODES[kind], len(raw), len(stored), size, crc)
        out += raw + stored
    out += _ZHEADER.pack(b"TZ", b"E", 0, 0, 0, 0)
    return bytes(out)


class _ZlibMemberStream(io.RawIOBase):
    """The library's decoder: reads the walk's stream as asked, and returns short
    reads, as a raw stream may."""

    def __init__(self, forward: ForwardStream, stored: int) -> None:
        self._forward = forward
        self._left = stored
        self._decoder = zlib.decompressobj()
        self._pending = b""

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
        while not self._pending:
            if self._left == 0:
                self._pending = self._decoder.flush()
                if not self._pending:
                    return 0
                break
            chunk = self._forward.read(min(self._left, 1000))
            if not chunk:
                raise TruncatedError("cut short")
            self._left -= len(chunk)
            self._pending = self._decoder.decompress(chunk)
        n = min(len(buffer), len(self._pending), 777)
        buffer[:n] = self._pending[:n]
        self._pending = self._pending[n:]
        return n

    @property
    def stored_left(self) -> int:
        return self._left


class _DecodedReader(SequentialReader):
    link_target_in_data = True
    walks = 0
    checked = False
    with_digests = True

    def __init__(self, context: ReaderContext) -> None:
        self._context = context

    def archive_info(self) -> ReaderArchiveInfo:
        return ReaderArchiveInfo(is_solid=True)

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        type(self).walks += 1
        while True:
            magic, code, name_len, stored, size, crc = stream.read_struct(_ZHEADER)
            if magic != b"TZ":
                raise CorruptionError("no header")
            if code == b"E":
                return
            raw = stream.read_exact(name_len)
            kind = _TYPES[code]
            member = ArchiveMember(
                type=kind,
                name=self._context.decode_name(raw),
                raw_name=raw,
                size=None if size < 0 else size,
            )
            data = _ZlibMemberStream(stream, stored)
            digests = (
                (MemberDigest("crc32", crc.to_bytes(4, "big")),)
                if kind is not MemberType.DIRECTORY and self.with_digests
                else ()
            )
            yield MemberSpan(member, 0, digests, data=data, checked=self.checked)
            # Archivey read the data to its end before asking for the next member.
            stream.skip(data.stored_left)


@pytest.fixture
def decoded() -> Iterator[tuple[ArchiveFormat, type[_DecodedReader]]]:
    class Reader(_DecodedReader):
        walks = 0

    with registration_scope():
        yield _variant(Reader, ContainerFormat("toys-decoded")), Reader


_DecodedFixture = tuple[ArchiveFormat, type[_DecodedReader]]
_DECODED_ENTRIES: list[tuple[str, MemberType, bytes]] = [
    ("docs", MemberType.DIRECTORY, b""),
    ("docs/a.txt", MemberType.FILE, b"alpha\n"),
    ("link", MemberType.SYMLINK, b"docs/a.txt"),
    ("b.bin", MemberType.FILE, bytes(range(256)) * 400),
    ("c.bin", MemberType.FILE, random.Random(4).randbytes(50_000)),
    ("empty", MemberType.FILE, b""),
]
_DECODED_DATA = {n: d for n, k, d in _DECODED_ENTRIES if k is MemberType.FILE}


class _OverReading(io.RawIOBase):
    """A plugin stream that breaks the read contract: one byte more than asked."""

    def __init__(self, inner: io.RawIOBase) -> None:
        self._inner = inner

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1, /) -> bytes:
        data = self._inner.read(n) or b""
        return data if n < 0 else data.ljust(n + 1, b"!")


@pytest.mark.parametrize(
    "wrong", [{"crcs": {2: 1}}, {"sizes": {2: 99}}], ids=["digest", "size"]
)
def test_a_decoded_link_target_that_fails_its_check_is_reported(
    decoded: _DecodedFixture, wrong: dict
) -> None:
    fmt, _reader = decoded
    data = build_decoded(_DECODED_ENTRIES, **wrong)
    with open_archive(io.BytesIO(data), format=fmt) as reader:
        link = reader.get("link")
        assert link is not None
        assert link.link_target is None
        assert reader.read("c.bin") == _DECODED_DATA["c.bin"]
        [event] = reader.diagnostics.retained
    assert isinstance(event.context, SymlinkTargetContext)
    assert event.context.reason == "target_data_damaged"


@pytest.mark.parametrize("name", ["link", "b.bin"], ids=["symlink", "file"])
def test_a_plugin_stream_that_reads_too_much_is_a_plugin_bug(
    tmp_path: Path, name: str
) -> None:
    """A member stream that returns more than ``read(n)`` asked for is the plugin's
    bug: it is not offered to the plugin's translator, which would report it as
    damage in the archive."""

    class OverReading(_DecodedReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            for span in super().walk(stream):
                if span.member.name == name and span.data is not None:
                    span = span._replace(data=_OverReading(span.data))
                yield span

        def translate_exception(self, exc: Exception) -> ArchiveyError | None:
            if isinstance(exc, ValueError):
                return CorruptionError(f"translated: {exc}")
            return None

    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    with registration_scope():
        fmt = _variant(OverReading, ContainerFormat("toys-decoded"))
        with (
            pytest.raises(ValueError, match="bytes for read") as caught,
            open_archive(path, format=fmt) as reader,
        ):
            reader.read(name)
    assert not isinstance(caught.value, ArchiveyError)


def test_decoded_random_access(decoded: _DecodedFixture, tmp_path: Path) -> None:
    fmt, reader_type = decoded
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    with open_archive(path, format=fmt) as reader:
        assert [m.name for m in reader.members()] == [
            "docs/",
            "docs/a.txt",
            "link",
            "b.bin",
            "c.bin",
            "empty",
        ]
        link = reader.get("link")
        assert link is not None
        assert link.link_target == "docs/a.txt"
        assert reader_type.walks == 1
        # Out of order: each read walks again from the start.
        assert reader.read("c.bin") == _DECODED_DATA["c.bin"]
        assert reader.read("docs/a.txt") == b"alpha\n"
        assert reader_type.walks == 3
        with reader.open("b.bin") as stream:
            assert stream.read() == _DECODED_DATA["b.bin"]
            assert stream.verified is archivey.types.Verification.CHECKSUM
        # In order from there, the walk carries on.
        assert reader.read("c.bin") == _DECODED_DATA["c.bin"]
        assert reader.read("empty") == b""
        assert reader_type.walks == 3
        assert reader.read("link") == b"alpha\n"
        # The target is behind the walk: one more from the start.
        assert reader_type.walks == 4
        cost = reader.info.cost
        assert cost.access_cost is AccessCost.SOLID
        assert cost.listing_cost is ListingCost.REQUIRES_DECOMPRESSION


def test_a_decoded_member_keeps_its_ratio_guard(
    decoded: _DecodedFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member the plugin decodes itself (``MemberSpan.data``) can expand past its
    stored bytes, so it is held to the ratio, unlike a ``data_length`` member. Fails
    if the adapter answers ``_member_data_is_stream_bytes`` for every span."""
    from archivey.internal.bomb_tracker import MemberRatioCheck

    built: list[str] = []
    init = MemberRatioCheck.__init__

    def counting(self: MemberRatioCheck, *args: object, **kwargs: object) -> None:
        built.append(kwargs["member"].name)  # type: ignore[union-attr]
        init(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(MemberRatioCheck, "__init__", counting)
    fmt, _ = decoded
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    with open_archive(path, format=fmt) as reader:
        for name in ("docs/a.txt", "b.bin", "c.bin"):
            assert reader.read(name) == _DECODED_DATA[name]
    assert set(built) >= {"docs/a.txt", "b.bin", "c.bin"}


def test_decoded_in_order_opens_walk_once(
    decoded: _DecodedFixture, tmp_path: Path
) -> None:
    fmt, reader_type = decoded
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    with open_archive(path, format=fmt) as reader:
        reader.members()
        for name in ("docs/a.txt", "b.bin", "c.bin", "empty"):
            with reader.open(name) as stream:
                # Read part-way: the walk drains the rest when it moves on.
                assert stream.read(3) == _DECODED_DATA[name][:3]
        assert reader_type.walks == 2


class _HoldingDecodedReader(_DecodedReader):
    """Holds each directory back until the member after it is yielded."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        held: ArchiveMember | None = None
        for span in super().walk(stream):
            if span.member.type is MemberType.DIRECTORY:
                held = span.member
                self._context.hold(held)
                continue
            yield span
            if held is not None:
                yield MemberSpan(held, 0)
                held = None


def test_a_walk_started_over_for_data_does_not_count_held_members(
    tmp_path: Path,
) -> None:
    """The walk a read starts over holds members again; they were counted when
    listed, so a limit the listing met exactly is not crossed by the read."""
    with registration_scope():
        fmt = _variant(_HoldingDecodedReader, ContainerFormat("toys-holding-decoded"))
        path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
        limits = archivey.config.ListingLimits(max_members=len(_DECODED_ENTRIES))
        config = archivey.ArchiveyConfig(listing_limits=limits)
        with open_archive(path, format=fmt, config=config) as reader:
            assert reader.members()[:2] == [
                reader.get("docs/a.txt"),
                reader.get("docs/"),
            ]
            assert reader.read("c.bin") == _DECODED_DATA["c.bin"]
            assert reader.read("docs/a.txt") == b"alpha\n"


class _ChargingDecodedReader(_DecodedReader):
    """Charges a 100-byte table at the start of every walk, as ar does."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        self._context.charge_metadata(100, what="the toy table")
        yield from super().walk(stream)


def _charging_decoded(tmp_path: Path) -> tuple[ArchiveFormat, Path, int]:
    """The format, the archive, and the members' listed weight."""
    fmt = _variant(_ChargingDecodedReader, ContainerFormat("toys-charging-decoded"))
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    with open_archive(path, format=fmt) as reader:
        weight = sum(member_metadata_bytes(m) for m in reader.members())
    return fmt, path, weight


def test_a_walk_started_over_for_data_charges_nothing(tmp_path: Path) -> None:
    """Reads that start the walk over do not charge the table again: a limit the
    listing met exactly (members and table) is not crossed by them. Fails with the
    ``_REWALK`` early return dropped from ``_charge_metadata``."""
    with registration_scope():
        fmt, path, weight = _charging_decoded(tmp_path)
        _ChargingDecodedReader.walks = 0
        limits = archivey.config.ListingLimits(max_metadata_bytes=weight + 100)
        config = archivey.ArchiveyConfig(listing_limits=limits)
        with open_archive(path, format=fmt, config=config) as reader:
            reader.members()
            for name in ("c.bin", "docs/a.txt", "c.bin", "b.bin"):
                assert reader.read(name) == _DECODED_DATA[name]
        assert _ChargingDecodedReader.walks > 2  # some reads walked again


def test_a_walk_charge_comes_off_when_the_walk_ends(tmp_path: Path) -> None:
    """Once the listing walk ends, its table no longer counts: what the listing
    retains (the resource usage reports it) is the members' weight alone. Fails with
    the walk bytes not taken off in ``ListingLimitTracker.release_held``."""
    with registration_scope():
        fmt, path, weight = _charging_decoded(tmp_path)
        with open_archive(path, format=fmt) as reader:
            reader.members()
            assert reader._resource_usage().listing_metadata_bytes == weight


class _RewalkReader(_DecodedReader):
    """Walks as ``_DecodedReader`` the first time; on a later walk, ``broken``
    yields ``None`` in place of the second member, or ends the walk there."""

    broken = "none"

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        spans = super().walk(stream)
        yield next(spans)  # Counts this walk.
        if type(self).walks == 1:
            yield from spans
        elif self.broken == "none":
            yield None  # type: ignore[misc]
            yield from spans


@pytest.mark.parametrize(
    ("broken", "error", "message"),
    [
        ("none", PluginError, "yielded NoneType, not a MemberSpan"),
        ("ended", CorruptionError, "walking the archive again ended before"),
    ],
)
def test_a_walk_run_again_that_breaks_before_its_member(
    tmp_path: Path, broken: str, error: type[Exception], message: str
) -> None:
    """A ``None`` the walk yields on a later walk is a plugin bug, not the walk's
    end; a later walk that ends before the member it was run for is corruption."""

    class Reader(_RewalkReader):
        walks = 0

    Reader.broken = broken
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    with registration_scope():
        fmt = _variant(Reader, ContainerFormat("toys-decoded"))
        with open_archive(path, format=fmt) as reader:
            reader.members()
            with pytest.raises(error, match=message):
                reader.read("c.bin")
    assert Reader.walks == 2


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("partial", [False, True], ids=["whole", "part-read"])
def test_decoded_stream_members(
    decoded: _DecodedFixture, tmp_path: Path, pipe: bool, partial: bool
) -> None:
    fmt, reader_type = decoded
    data = build_decoded(_DECODED_ENTRIES)
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    with open_archive_or_pipe(source, format=fmt, pipe=pipe) as reader:
        seen = {
            m.name: (s.read(3) if partial else s.read())
            for m, s in reader.stream_members()
            if s is not None
        }
    expected = {n: d[:3] if partial else d for n, d in _DECODED_DATA.items()}
    assert seen == expected
    assert reader_type.walks == 1


def test_decoded_stream_kept_past_its_member_is_refused(
    decoded: _DecodedFixture,
) -> None:
    fmt, _ = decoded
    source = NonSeekableBytesIO(build_decoded(_DECODED_ENTRIES))
    with open_pipe(source, format=fmt) as reader:
        it = reader.stream_members()
        kept = None
        for member, stream in it:
            if member.name == "b.bin":
                kept = stream
                break
        assert kept is not None
        next(it)
        with pytest.raises((ArchiveyUsageError, ValueError)):
            kept.read(1)


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_decoded_extract_all(
    decoded: _DecodedFixture, tmp_path: Path, pipe: bool
) -> None:
    fmt, reader_type = decoded
    data = build_decoded(_DECODED_ENTRIES)
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    dest = tmp_path / "out"
    with open_archive_or_pipe(source, format=fmt, pipe=pipe) as reader:
        reader.extract_all(dest)
    for name, content in _DECODED_DATA.items():
        assert (dest / name).read_bytes() == content
    assert os.readlink(dest / "link") == os.path.join("docs", "a.txt")
    # One pass: the data is read through the listing walk.
    assert reader_type.walks == 1


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_decoded_data_longer_than_its_size(
    decoded: _DecodedFixture, tmp_path: Path, pipe: bool
) -> None:
    fmt, _ = decoded
    data = build_decoded(_DECODED_ENTRIES, sizes={3: 1000})
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    with (
        open_archive_or_pipe(source, format=fmt, pipe=pipe) as reader,
        pytest.raises(CorruptionError),
    ):
        for member, stream in reader.stream_members():
            if member.name == "b.bin":
                assert stream is not None
                stream.read()


def test_decoded_data_longer_than_its_size_unread(
    decoded: _DecodedFixture, tmp_path: Path
) -> None:
    """Data left unread is drained to one byte past its listed size: a longer one
    raises when the walk moves on."""
    fmt, _ = decoded
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES, sizes={3: 1000}))
    with (
        open_archive(path, format=fmt) as reader,
        pytest.raises(CorruptionError, match="longer than its declared size"),
    ):
        reader.members()


def _entry_with_data_handler(
    fields: dict[str, Any], data: bytes, *, same_objects: bool = False
) -> type[ToysHandler]:
    """A handler whose archives hold ``a.txt``, an ``entry`` with ``fields`` that comes
    with ``data`` decoded, and ``after.txt``. With ``same_objects`` every walk yields
    the same ``ArchiveMember`` objects."""

    class Reader(SequentialReader):
        def __init__(self) -> None:
            self._built: list[ArchiveMember] = []

        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            if not (same_objects and self._built):
                self._built = [
                    ArchiveMember(type=MemberType.FILE, name="a.txt", size=5),
                    ArchiveMember(**{"name": "entry", **fields}),
                    ArchiveMember(type=MemberType.FILE, name="after.txt", size=4),
                ]
            for member, payload in zip(self._built, (b"hello", data, b"more")):
                yield MemberSpan(member, data=io.BytesIO(payload))

    class Handler(ToysHandler):
        def open_sequential(self, context: ReaderContext) -> Reader:
            return Reader()

    return Handler


@pytest.mark.parametrize(
    ("streaming", "same_objects"),
    [(False, False), (False, True), (True, False)],
    ids=["random", "random-same-objects", "streaming"],
)
@pytest.mark.parametrize(
    ("fields", "data", "listed_size"),
    [
        (
            {"type": MemberType.HARDLINK, "link_target": "a.txt", "size": 5},
            b"hello",
            0,
        ),
        ({"type": MemberType.HARDLINK, "link_target": "a.txt"}, b"hello", 0),
        ({"type": MemberType.DIRECTORY}, b"hello", 0),
        ({"type": MemberType.OTHER}, b"hello", 0),
        # The target stored with its ending NUL.
        ({"type": MemberType.SYMLINK, "link_target": "a.txt"}, b"a.txt\0", 5),
    ],
    ids=["hardlink", "hardlink-no-size", "directory", "other", "symlink"],
)
def test_decoded_data_the_listed_size_does_not_describe_is_read_past(
    fields: dict[str, Any],
    data: bytes,
    listed_size: int,
    streaming: bool,
    same_objects: bool,
) -> None:
    """Archivey lists some members with a size of its own (0 for a hard link). The
    decoded data a reader hands over with one is held to the size the reader gave, so
    every walk moves past it to the members after it."""
    handler = _entry_with_data_handler(fields, data, same_objects=same_objects)
    with registration_scope():
        register_format(handler)
        source = io.BytesIO(build_toys([]))
        with open_archive(source, format=TOYS, streaming=streaming) as reader:
            listed = [
                (m.name.rstrip("/"), m.size, s.read() if s is not None else None)
                for m, s in reader.stream_members()
            ]
            if not streaming:
                # A read after the listing walks again, past the same data.
                assert reader.read("after.txt") == b"more"
    assert listed == [
        ("a.txt", 5, b"hello"),
        ("entry", listed_size, None),
        ("after.txt", 4, b"more"),
    ]


def test_a_listing_walked_again_reads_past_decoded_data_with_the_same_objects() -> None:
    """A listing that a limit stopped starts a new walk, which gets the members the
    first one listed with a size of archivey's own."""
    handler = _entry_with_data_handler(
        {"type": MemberType.HARDLINK, "link_target": "a.txt", "size": 5},
        b"hello",
        same_objects=True,
    )
    config = ArchiveyConfig(listing_limits=archivey.config.ListingLimits(max_members=2))
    with registration_scope():
        register_format(handler)
        source = io.BytesIO(build_toys([]))
        with open_archive(source, format=TOYS, config=config) as reader:
            for _ in range(2):
                with pytest.raises(ResourceLimitError):
                    reader.members()


@pytest.mark.parametrize("decoded_data", [False, True], ids=["stored", "decoded"])
def test_a_member_yielded_twice_keeps_the_record_of_its_first_place(
    decoded_data: bool,
) -> None:
    """The second place is refused as a plugin bug. The member that the caller already
    holds still points at its own data, not at the refused entry's."""
    shared = ArchiveMember(type=MemberType.FILE, name="a.txt", size=3)

    class Reader(SequentialReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            for payload in (b"one", b"two"):
                if decoded_data:
                    yield MemberSpan(shared, data=io.BytesIO(payload))
                else:
                    yield MemberSpan(shared, 3)

    class Handler(ToysHandler):
        def open_sequential(self, context: ReaderContext) -> Reader:
            return Reader()

    with registration_scope():
        register_format(Handler)
        with open_archive(io.BytesIO(b"onetwo"), format=TOYS) as reader:
            members = reader.stream_members()
            held, _ = next(members)
            record = held._raw
            assert record is not None
            with pytest.raises(PluginError, match="object twice"):
                next(members)
            assert held._raw is record


def test_a_member_yielded_twice_keeps_its_size() -> None:
    """The refused second place, with stored bytes, does not give its length to the
    member that the caller already holds."""
    shared = ArchiveMember(type=MemberType.FILE, name="a.txt")

    class Reader(SequentialReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            yield MemberSpan(shared, data=io.BytesIO(b"one"))
            yield MemberSpan(shared, 6)

    class Handler(ToysHandler):
        def open_sequential(self, context: ReaderContext) -> Reader:
            return Reader()

    with registration_scope():
        register_format(Handler)
        with open_archive(io.BytesIO(b"onetwo"), format=TOYS) as reader:
            members = reader.stream_members()
            held, _ = next(members)
            with pytest.raises(PluginError, match="object twice"):
                next(members)
            assert held.size is None


def test_a_listing_interrupted_at_a_member_with_data_walks_again() -> None:
    """The caller's callback is interrupted while the member is being listed, after it
    got its listed size. The next listing gets the same object and reads past its data."""
    handler = _entry_with_data_handler(
        {
            "name": "x//entry",
            "type": MemberType.HARDLINK,
            "link_target": "a.txt",
            "size": 5,
        },
        b"hello",
        same_objects=True,
    )
    interrupts = [KeyboardInterrupt()]

    def on_diagnostic(diagnostic: Diagnostic) -> None:
        if diagnostic.code is DiagnosticCode.MEMBER_NAME_NORMALIZED and interrupts:
            raise interrupts.pop()

    with registration_scope():
        register_format(handler)
        source = io.BytesIO(build_toys([]))
        with open_archive(source, format=TOYS, on_diagnostic=on_diagnostic) as reader:
            with pytest.raises(KeyboardInterrupt):
                reader.members()
            listed = [(m.name, m.size) for m in reader.members()]
            assert reader.read("after.txt") == b"more"
    assert listed == [("a.txt", 5), ("x/entry", 0), ("after.txt", 4)]


@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
@pytest.mark.parametrize("kind", [MemberType.HARDLINK, MemberType.OTHER])
def test_decoded_data_longer_than_the_size_given_for_a_link_or_device(
    kind: MemberType, streaming: bool
) -> None:
    """A size the reader gave is enforced for a member that is not a file too."""
    handler = _entry_with_data_handler(
        {"type": kind, "link_target": "a.txt", "size": 5}, b"hello!"
    )
    with registration_scope():
        register_format(handler)
        source = io.BytesIO(build_toys([]))
        with (
            open_archive(source, format=TOYS, streaming=streaming) as reader,
            pytest.raises(CorruptionError, match="declared size of 5 bytes"),
        ):
            for _ in reader.stream_members():
                pass


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_decoded_data_shorter_than_its_size(
    decoded: _DecodedFixture, tmp_path: Path, pipe: bool
) -> None:
    fmt, _ = decoded
    data = build_decoded(_DECODED_ENTRIES, sizes={3: 200_000})
    source = NonSeekableBytesIO(data) if pipe else _write(tmp_path, data)
    with (
        open_archive_or_pipe(source, format=fmt, pipe=pipe) as reader,
        pytest.raises(TruncatedError),
    ):
        for member, stream in reader.stream_members():
            if member.name == "b.bin":
                assert stream is not None
                stream.read()


def test_decoded_data_with_no_size(decoded: _DecodedFixture, tmp_path: Path) -> None:
    fmt, _ = decoded
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES, sizes={3: -1, 4: -1}))
    with open_archive(path, format=fmt) as reader:
        member = reader.get("b.bin")
        assert member is not None
        assert member.size is None
        assert reader.read("b.bin") == _DECODED_DATA["b.bin"]
        assert reader.read("c.bin") == _DECODED_DATA["c.bin"]
    source = NonSeekableBytesIO(build_decoded(_DECODED_ENTRIES, sizes={3: -1}))
    with open_pipe(source, format=fmt) as reader:
        got = {m.name: s.read() for m, s in reader.stream_members() if s is not None}
    assert got == _DECODED_DATA


def test_decoded_checked_data_counts_as_checksum(
    decoded: _DecodedFixture, tmp_path: Path
) -> None:
    fmt, reader_type = decoded
    reader_type.with_digests = False
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    with open_archive(path, format=fmt) as reader, reader.open("b.bin") as stream:
        stream.read()
        assert stream.verified is archivey.types.Verification.LENGTH
    reader_type.checked = True
    with open_archive(path, format=fmt) as reader, reader.open("b.bin") as stream:
        stream.read()
        assert stream.verified is archivey.types.Verification.CHECKSUM


class _FailingData(io.BytesIO):
    """Decoded data whose library's own check fails: every byte, then ``error`` from
    each read at the end."""

    error: type[Exception] = StreamChecksumError

    def read(self, size: int | None = -1, /) -> bytes:
        data = super().read(size)
        if data and size is not None and size >= 0:
            return data
        if self.error is EncryptionError:
            raise EncryptionError("wrong password?") from StreamChecksumError("bad MAC")
        raise self.error("the library's own check failed")


class _FailingCheckReader(SequentialReader):
    """Three members of decoded data; the second fails its library's own check."""

    checked = True
    failing: type[io.BytesIO] = _FailingData
    data: ClassVar = {"first": b"A" * 5000, "damaged": b"B" * 5000, "last": b"C" * 9}

    def __init__(self, context: ReaderContext) -> None:
        pass

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        for name, data in self.data.items():
            member = ArchiveMember(type=MemberType.FILE, name=name, size=len(data))
            kind = self.failing if name == "damaged" else io.BytesIO
            yield MemberSpan(member, data=kind(data), checked=self.checked)


@pytest.mark.parametrize("error", [StreamChecksumError, EncryptionError])
@pytest.mark.parametrize("read", [None, 100, -1], ids=["unread", "part", "whole"])
@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_member_that_fails_its_own_check_does_not_end_a_pass(
    pipe: bool, read: int | None, error: type[Exception]
) -> None:
    """The library is past the member's data when it raises, as it is where archivey
    compares a digest, so the members after it are still read."""

    class Data(_FailingData):
        pass

    class Reader(_FailingCheckReader):
        failing = Data

    Data.error = error
    data = build_decoded([])
    with registration_scope():
        fmt = _variant(Reader, ContainerFormat("toys-decoded"))
        source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
        opened = (
            open_pipe(source, format=fmt) if pipe else open_archive(source, format=fmt)
        )
        with opened as reader:
            seen = []
            for member, stream in reader.stream_members():
                assert stream is not None
                seen.append(member.name)
                if member.name == "damaged" and read != -1:
                    if read is not None:
                        assert stream.read(read) == b"B" * read
                    assert member.verified is not archivey.types.Verification.CHECKSUM
                elif member.name == "damaged":
                    with pytest.raises(error):
                        stream.read()
                else:
                    assert stream.read() == Reader.data[member.name]
    assert seen == list(Reader.data)


@pytest.mark.parametrize("withheld", [False, True])
def test_a_member_that_fails_its_own_check_leaves_the_others_readable(
    withheld: bool,
) -> None:
    """Also when the library raises in place of the last bytes (``withheld``)."""

    class Data(_FailingData):
        def read(self, size: int | None = -1, /) -> bytes:
            data = super().read(size)
            if withheld and self.tell() == 5000:
                raise StreamChecksumError("the library's own check failed")
            return data

    class Reader(_FailingCheckReader):
        failing = Data

    data = build_decoded([])
    with registration_scope():
        fmt = _variant(Reader, ContainerFormat("toys-decoded"))
        with open_archive(io.BytesIO(data), format=fmt) as reader:
            assert [m.name for m in reader.members()] == ["first", "damaged", "last"]
            for name in ("last", "first"):
                assert reader.read(name) == _FailingCheckReader.data[name]
            with pytest.raises(StreamChecksumError):
                reader.read("damaged")
        with open_archive(io.BytesIO(data), format=fmt) as reader:
            report = reader.verify_all()
        assert [member.name for member, _ in report.failures] == ["damaged"]
        assert report.structure_error is None


class _LibraryCheckError(Exception):
    """What a wrapped library raises, for the plugin to translate."""


def test_a_failed_check_that_the_plugin_translates_leaves_the_others_readable() -> None:
    class Data(_FailingData):
        error = _LibraryCheckError

    class Reader(_FailingCheckReader):
        failing = Data

        def translate_exception(self, exc: Exception) -> archivey.ArchiveyError | None:
            if isinstance(exc, _LibraryCheckError):
                return StreamChecksumError(str(exc))
            return None

    data = build_decoded([])
    with registration_scope():
        fmt = _variant(Reader, ContainerFormat("toys-decoded"))
        with open_archive(io.BytesIO(data), format=fmt) as reader:
            assert [m.name for m in reader.members()] == ["first", "damaged", "last"]
            for name in ("last", "first"):
                assert reader.read(name) == Reader.data[name]
            with pytest.raises(StreamChecksumError):
                reader.read("damaged")
        with open_archive(io.BytesIO(data), format=fmt) as reader:
            seen = [member.name for member, _ in reader.stream_members()]
        assert seen == ["first", "damaged", "last"]


class _RefusingData(_FailingData):
    """Raises its check's failure once, and refuses every later read, as a library that
    ends its decoder on an error does. ``withheld`` raises it in place of the data."""

    error = _LibraryCheckError
    withheld = False
    failed = False

    def read(self, size: int | None = -1, /) -> bytes:
        if self.failed:
            raise ValueError("the decoder has ended")
        try:
            data = super().read(size)
            if self.withheld:
                raise self.error("the library's own check failed")
        except Exception:
            self.failed = True
            raise
        return data


@pytest.mark.parametrize("translated", [StreamChecksumError, EncryptionError])
@pytest.mark.parametrize("withheld", [False, True])
@pytest.mark.parametrize("read", ["pass", "listing", "link"])
def test_data_is_not_read_again_after_its_check_failed(
    read: str, withheld: bool, translated: type[archivey.ArchiveyError]
) -> None:
    """Whoever read it: the caller, the walk, or the walk for a link's target. An
    ``EncryptionError`` the plugin gave the failed check as its cause keeps it."""

    class Data(_RefusingData):
        pass

    Data.withheld = withheld

    class Reader(_FailingCheckReader):
        link_target_in_data = read == "link"
        failing = Data
        data: ClassVar = {"first": b"A" * 9, "damaged": b"first", "last": b"C" * 9}

        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            for span in super().walk(stream):
                if read == "link" and span.member.name == "damaged":
                    span.member.type = MemberType.SYMLINK
                yield span

        def translate_exception(self, exc: Exception) -> archivey.ArchiveyError | None:
            if isinstance(exc, _LibraryCheckError):
                error = translated("the check failed")
                if translated is EncryptionError:
                    error.__cause__ = StreamChecksumError("bad MAC")
                return error
            return CorruptionError(str(exc)) if isinstance(exc, ValueError) else None

    with registration_scope():
        fmt = _variant(Reader, ContainerFormat("toys-decoded"))
        with open_archive(io.BytesIO(build_decoded([])), format=fmt) as reader:
            seen = []
            for member, stream in reader.stream_members() if read != "listing" else ():
                seen.append(member.name)
                if member.name == "damaged" and read == "pass":
                    assert stream is not None
                    with pytest.raises(translated) as failed:
                        stream.read()
                    if translated is EncryptionError:
                        assert isinstance(failed.value.__cause__, StreamChecksumError)
                    with pytest.raises(translated):
                        stream.read()
            assert seen in ([], list(Reader.data))
            assert [m.name for m in reader.members()] == list(Reader.data)
            assert reader.read("last") == b"C" * 9


@pytest.mark.parametrize("read", ["caller", "drain", "link"])
@pytest.mark.parametrize("streaming", [False, True])
def test_the_translator_runs_once_and_without_the_readers_lock(
    streaming: bool, read: str
) -> None:
    """For a failed check, as for any error (docs/adding-a-format.md, Threads)."""
    locked: list[bool] = []
    opened: list[Any] = []

    class Reader(_FailingCheckReader):
        link_target_in_data = read == "link"
        failing = _RefusingData
        data: ClassVar = {"first": b"A" * 9, "damaged": b"first", "last": b"C" * 9}

        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            for span in super().walk(stream):
                if read == "link" and span.member.name == "damaged":
                    span.member.type = MemberType.SYMLINK
                yield span

        def translate_exception(self, exc: Exception) -> archivey.ArchiveyError | None:
            lock = opened[0]._handle_lock
            locked.append(lock is not None and lock.held_by_current_thread())
            return StreamChecksumError(str(exc))

    with registration_scope():
        fmt = _variant(Reader, ContainerFormat("toys-decoded"))
        with open_archive(
            io.BytesIO(build_decoded([])),
            format=fmt,
            streaming=streaming,
            concurrent_operations=not streaming,
        ) as reader:
            opened.append(reader)
            seen = []
            for member, stream in reader.stream_members():
                seen.append(member.name)
                if read == "caller" and member.name == "damaged":
                    assert stream is not None
                    with pytest.raises(StreamChecksumError) as failed:
                        stream.read()
                    cause = failed.value.__cause__
                    assert isinstance(cause, _LibraryCheckError)
                    assert not vars(cause)
    assert seen == list(Reader.data)
    assert locked == [False]


@pytest.mark.parametrize("translated", [CorruptionError, StreamChecksumError])
def test_another_translated_error_is_raised_from_the_librarys(
    translated: type[archivey.ArchiveyError],
) -> None:
    """Whatever cause the plugin gave it."""

    class Data(_FailingData):
        error = _LibraryCheckError

    class Reader(_FailingCheckReader):
        failing = Data

        def translate_exception(self, exc: Exception) -> archivey.ArchiveyError | None:
            if isinstance(exc, _LibraryCheckError):
                error = translated("damaged")
                error.__cause__ = OSError("the plugin's own cause")
                return error
            return None

    with registration_scope():
        fmt = _variant(Reader, ContainerFormat("toys-decoded"))
        with (
            open_archive(io.BytesIO(build_decoded([])), format=fmt) as reader,
            pytest.raises(translated) as failed,
        ):
            reader.read("damaged")
    assert isinstance(failed.value.__cause__, _LibraryCheckError)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (StreamChecksumError, "target_data_damaged"),
        (EncryptionError, "password_or_damage"),
    ],
)
def test_a_link_target_that_fails_its_own_check_is_reported(
    error: type[Exception], reason: str
) -> None:
    """As one that fails a digest is, and the walk goes on."""

    class Data(_FailingData):
        pass

    class Reader(_FailingCheckReader):
        link_target_in_data = True

        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            for span in super().walk(stream):
                if span.member.name == "damaged":
                    span.member.type = MemberType.SYMLINK
                yield span

        failing = Data
        data: ClassVar = {"first": b"A" * 9, "damaged": b"first", "last": b"C" * 9}

    Data.error = error
    with registration_scope():
        fmt = _variant(Reader, ContainerFormat("toys-decoded"))
        with open_archive(io.BytesIO(build_decoded([])), format=fmt) as reader:
            members = reader.members()
            assert [m.name for m in members] == ["first", "damaged", "last"]
            assert members[1].link_target is None
            (report,) = reader.diagnostics.retained
            assert report.code is DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE
            assert report.context.reason == reason  # ty: ignore[unresolved-attribute]
            assert reader.read("last") == b"C" * 9


@pytest.mark.parametrize("why", ["other-error", "not-declared", "too-long"])
def test_data_that_fails_another_way_still_ends_the_walk(why: str) -> None:
    """Only a declared check's failure says that the library is past the data."""

    class Data(_FailingData):
        error = CorruptionError if why == "other-error" else StreamChecksumError

        def read(self, size: int | None = -1, /) -> bytes:
            if why == "too-long" and self.tell() == 0:
                super().read(1)
                return b"B" * 5001
            return super().read(size)

    class Reader(_FailingCheckReader):
        checked = why != "not-declared"
        failing = Data

    with registration_scope():
        fmt = _variant(Reader, ContainerFormat("toys-decoded"))
        with (
            open_archive(io.BytesIO(build_decoded([])), format=fmt) as reader,
            pytest.raises(CorruptionError),
        ):
            reader.members()


@pytest.mark.parametrize("streaming", [False, True])
def test_decoded_checked_data_lists_at_the_checksum_it_can_reach(
    decoded: _DecodedFixture, tmp_path: Path, streaming: bool
) -> None:
    # A stream that checks itself brings a read to CHECKSUM, so the listing says
    # CHECKSUM before any read: ``verified`` never passes ``verifiable``.
    fmt, reader_type = decoded
    reader_type.with_digests = False
    reader_type.checked = True
    level = archivey.types.Verification
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    seen = []
    with open_archive(path, format=fmt, streaming=streaming) as reader:
        for member, stream in reader.stream_members():
            if stream is not None and member.is_file:
                before = member.verifiable
                stream.read()
                seen.append((before, member.verified))
    assert seen
    assert set(seen) == {(level.CHECKSUM, level.CHECKSUM)}


def test_decoded_data_and_data_length_is_a_plugin_bug(
    decoded: _DecodedFixture, tmp_path: Path
) -> None:
    fmt, reader_type = decoded
    closed: list[bool] = []

    class Both(io.BytesIO):
        def close(self) -> None:
            closed.append(True)
            super().close()

    def walk(self: _DecodedReader, stream: ForwardStream) -> Iterator[MemberSpan]:
        member = ArchiveMember(type=MemberType.FILE, name="x", size=1)
        yield MemberSpan(member, 1, data=Both(b"x"))

    reader_type.walk = walk  # type: ignore[method-assign]
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    with pytest.raises(PluginError, match="both data and data_length"):
        open_archive(path, format=fmt).members()
    assert closed


def test_decoded_concurrent_reads(decoded: _DecodedFixture, tmp_path: Path) -> None:
    fmt, _ = decoded
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    results: dict[str, bytes] = {}
    with open_archive(path, format=fmt, concurrent_operations=True) as reader:

        def read(name: str) -> None:
            results[name] = reader.read(name)

        threads = [
            threading.Thread(target=read, args=(name,))
            for name in ("c.bin", "docs/a.txt", "b.bin") * 3
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert results == {n: _DECODED_DATA[n] for n in ("c.bin", "docs/a.txt", "b.bin")}


@pytest.mark.parametrize(
    ("max_seek_bytes", "walks"),
    [
        # The listing, the open, and one walk from the start for the first seek back
        # (seek(5) after reading to 1010); the forward seek reads on. From that seek
        # the stream keeps what it decodes (SpoolLimits.max_seek_bytes), so seek(0)
        # reads [0, 15) from the kept bytes and the decoder goes on from 15.
        (None, 3),
        # Nothing kept: seek(0) walks again from the start too.
        (0, 4),
    ],
)
def test_decoded_seekable_members(
    decoded: _DecodedFixture, tmp_path: Path, max_seek_bytes: int | None, walks: int
) -> None:
    """With seekable_members=True, decoded data seeks: back by walking again, until
    the kept bytes serve it."""
    fmt, reader_type = decoded
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    config = (
        None
        if max_seek_bytes is None
        else ArchiveyConfig(spool_limits=SpoolLimits(max_seek_bytes=max_seek_bytes))
    )
    with (
        open_archive(path, format=fmt, seekable_members=True, config=config) as reader,
        reader.open("c.bin") as stream,
    ):
        assert stream.seekable()
        expected = _DECODED_DATA["c.bin"]
        stream.seek(1000)
        assert stream.read(10) == expected[1000:1010]
        stream.seek(5)
        assert stream.read(10) == expected[5:15]
        stream.seek(0)
        assert stream.read() == expected
    assert reader_type.walks == walks


def test_decoded_rewalk_must_repeat_itself(
    decoded: _DecodedFixture, tmp_path: Path
) -> None:
    fmt, reader_type = decoded
    original = reader_type.walk

    def walk(self: _DecodedReader, stream: ForwardStream) -> Iterator[MemberSpan]:
        again = type(self).walks > 0
        for span in original(self, stream):
            # A second walk names the fourth member differently, as a library that
            # orders its entries another way would.
            if again and span.member.name == "b.bin":
                span.member.name = "c.bin"
            yield span

    reader_type.walk = walk  # type: ignore[method-assign]
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    with open_archive(path, format=fmt) as reader:
        reader.members()
        with pytest.raises(PluginError, match="same members in the same order"):
            reader.read("b.bin")


def test_decoded_reads_take_the_handle_lock(
    decoded: _DecodedFixture, tmp_path: Path
) -> None:
    """Under concurrent_operations, the plugin's decoded streams are read one call
    at a time, as every other call into the plugin is."""
    fmt, _ = decoded
    inside = 0
    overlaps = 0
    guard = threading.Lock()
    original = _ZlibMemberStream.readinto

    def readinto(self: _ZlibMemberStream, buffer: memoryview) -> int:
        nonlocal inside, overlaps
        with guard:
            inside += 1
            if inside > 1:
                overlaps += 1
        try:
            return original(self, buffer)
        finally:
            with guard:
                inside -= 1

    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    results: dict[str, bytes] = {}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_ZlibMemberStream, "readinto", readinto)
        with open_archive(path, format=fmt, concurrent_operations=True) as reader:

            def read(name: str) -> None:
                results[name] = reader.read(name)

            threads = [
                threading.Thread(target=read, args=(name,))
                for name in ("c.bin", "b.bin", "docs/a.txt") * 3
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
    assert results == {n: _DECODED_DATA[n] for n in ("c.bin", "b.bin", "docs/a.txt")}
    assert overlaps == 0


def test_decoded_checked_without_data_is_a_plugin_bug(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    class Checked(ToysReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            for span in super().walk(stream):
                yield span._replace(checked=True)

    fmt = _variant(Checked, ContainerFormat("toys-bad-size"))
    path = _write(tmp_path, build_toys(_ENTRIES))
    with (
        open_archive(path, format=fmt) as reader,
        pytest.raises(PluginError, match="checked=True and no data"),
    ):
        reader.members()


class _FailsItsCheck(io.RawIOBase):
    """Gives ``inner``'s bytes, and says at the end that their checksum failed."""

    def __init__(self, inner: BinaryIO) -> None:
        self._inner = inner

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
        data = self._inner.read(len(buffer))
        if not data:
            raise StreamChecksumError("the member fails its checksum")
        buffer[: len(data)] = data
        return len(data)


@pytest.mark.parametrize("streaming", [False, True])
def test_bytes_that_failed_the_readers_check_come_on_request_only(
    decoded: _DecodedFixture, tmp_path: Path, streaming: bool
) -> None:
    class Reader(_DecodedReader):
        checked = True
        with_digests = False

        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            for span in super().walk(stream):
                if span.member.name == "b.bin":
                    # With no size, only the stream says where its data ends.
                    span.member.size = None
                    data = cast(BinaryIO, span.data)
                    span = span._replace(data=_FailsItsCheck(data))
                yield span

    fmt = _variant(Reader, ContainerFormat("toys-bad-size"))
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))

    def read(level: str, opened: bool) -> bytes:
        """What sized reads give before the error, from a pass or from ``open()``."""
        config = ArchiveyConfig(recover_partial_data=level)  # type: ignore[arg-type]
        got = b""
        with open_archive(
            path, format=fmt, streaming=streaming, config=config
        ) as reader:
            members = reader.stream_members(["b.bin"])
            member, stream = next(members)
            assert stream is not None
            if opened:
                # A walk of its own. By name, the listing would meet the damage first.
                members.close()
                stream = reader.open(member)
            with pytest.raises(StreamChecksumError):
                while chunk := stream.read(1 << 20):
                    got += chunk
        return got

    for opened in (False,) if streaming else (False, True):
        assert read("before_damage", opened) == b""
        assert read("all", opened) == _DECODED_DATA["b.bin"]


def test_decoded_bytes_are_counted_once(
    decoded: _DecodedFixture, tmp_path: Path
) -> None:
    """Decoded bytes count as decompressed output whether the caller or the drain
    reads them, and only once."""
    fmt, _ = decoded
    path = _write(tmp_path, build_decoded(_DECODED_ENTRIES))
    total = sum(len(d) for d in _DECODED_DATA.values()) + len(b"docs/a.txt")
    with enable_measurement(), open_archive(path, format=fmt) as reader:
        reader.members()
        stats = reader.io_stats()
        assert stats is not None
        assert stats.bytes_decompressed == total
        assert reader.read("docs/a.txt") == b"alpha\n"
        stats = reader.io_stats()
        assert stats is not None
        assert stats.bytes_decompressed == total + len(b"alpha\n")


def test_decoded_seek_back_reports_the_walk_it_costs(
    decoded: _DecodedFixture, tmp_path: Path
) -> None:
    """A seek back on decoded data walks again through every member before it, so
    the rewind diagnostic counts their bytes, not only the member's own."""
    fmt, _ = decoded
    entries = [
        ("big.bin", MemberType.FILE, random.Random(5).randbytes(2 << 20)),
        ("small.bin", MemberType.FILE, b"s" * 1000),
    ]
    path = _write(tmp_path, build_decoded(entries))
    with (
        open_archive(path, format=fmt, seekable_members=True) as reader,
        reader.open("small.bin") as stream,
    ):
        assert stream.read(100) == b"s" * 100
        stream.seek(0)
        assert stream.read() == b"s" * 1000
        counts = reader.diagnostics.counts
    assert counts[DiagnosticCode.STREAM_REWIND_REDECOMPRESSES] == 1


@pytest.mark.parametrize(
    "mode", ["file", "unknown-size", "spooled", "stream-file", "pipe"]
)
@pytest.mark.parametrize("sized", [True, False], ids=["sized", "unsized"])
def test_decoded_data_drained_by_listing_is_held_to_the_ratio(
    decoded: _DecodedFixture, tmp_path: Path, mode: str, sized: bool
) -> None:
    """Listing drains each member's decoded data, so the drain is held to the
    decompression ratio, as a read of the same member is."""
    fmt, _ = decoded
    entries = [
        ("bomb", MemberType.FILE, bytes(_BOMB_SIZE)),
        ("x", MemberType.FILE, b"x"),
    ]
    data = build_decoded(entries, sizes=None if sized else {0: -1})
    with (
        open_archive_or_pipe(
            _ratio_source(data, tmp_path, mode),
            streaming=mode not in _RANDOM_ACCESS,
            pipe=mode == "pipe",
            format=fmt,
            config=_RATIO_CONFIG,
        ) as reader,
        pytest.raises(ResourceLimitError, match="ratio"),
    ):
        _list_all(reader, mode)


@pytest.mark.parametrize("mode", ["file", "unknown-size", "spooled"])
def test_decoded_data_read_is_held_to_the_ratio(
    decoded: _DecodedFixture, tmp_path: Path, mode: str
) -> None:
    """A read of a member's decoded data is held to the ratio from a source of any
    size: a seekable stream of unknown size has the live denominator."""
    fmt, _ = decoded
    data = build_decoded([("bomb", MemberType.FILE, bytes(_BOMB_SIZE))])
    with (
        open_archive(
            _ratio_source(data, tmp_path, mode), format=fmt, config=_RATIO_CONFIG
        ) as reader,
        pytest.raises(ResourceLimitError, match="ratio"),
    ):
        reader.read("bomb")


def _just_above(size: int, data: bytes) -> ArchiveyConfig:
    """Limits that let ``size`` decoded bytes of ``data`` pass, and not much more."""
    return ArchiveyConfig(
        decoder_limits=DecoderLimits(
            max_ratio=(size + (256 << 10)) / len(data), ratio_activation_threshold=0
        )
    )


def test_decoded_data_of_all_members_shares_one_total(
    decoded: _DecodedFixture, tmp_path: Path
) -> None:
    """Each member's drain is under the limit (one such member lists:
    ``test_decoded_data_listed_again_counts_once``); the two together are not."""
    fmt, _ = decoded
    size = 3 << 20
    entries = [(f"m{i}", MemberType.FILE, bytes(size)) for i in range(2)]
    data = build_decoded(entries)
    with (
        open_archive(
            _write(tmp_path, data), format=fmt, config=_just_above(size, data)
        ) as reader,
        pytest.raises(ResourceLimitError, match="ratio") as raised,
    ):
        reader.members()
    # Refused in the second member's drain, counting the first member's bytes.
    decoded_bytes = int(str(raised.value).split("(")[1].split(" bytes")[0])
    assert size < decoded_bytes < 2 * size


def test_decoded_data_listed_again_counts_once(
    decoded: _DecodedFixture, tmp_path: Path
) -> None:
    fmt, _ = decoded
    size = 2 << 20
    data = build_decoded([("m", MemberType.FILE, bytes(size))])
    with open_archive(
        _write(tmp_path, data), format=fmt, config=_just_above(size, data)
    ) as reader:
        for _ in range(3):
            assert [m.name for m in reader.members()] == ["m"]
        assert reader.read("m") == bytes(size)


def _bad_date(context: ReaderContext, member: ArchiveMember) -> None:
    context.report(
        DiagnosticCode.MEMBER_TIMESTAMP_INVALID,
        f"bad date for {member.name}",
        MemberTimestampContext(
            member_name=member.name, field="modified", source="toys", value_repr="0"
        ),
        member=member,
    )


class _ReportsOnLate(ToysReader):
    """Reports on a member it holds and yields only after every other one."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        late = ArchiveMember(type=MemberType.DIRECTORY, name="late")
        _bad_date(self._context, late)
        self._context.hold(late)
        yield from super().walk(stream)
        yield MemberSpan(late, 0)


_RAISE_ON_DATES = archivey.ArchiveyConfig(
    diagnostic_policy=archivey.DiagnosticPolicy(
        raise_on={DiagnosticCode.MEMBER_TIMESTAMP_INVALID}
    )
)


def test_a_held_report_raises_from_a_listing_that_reaches_its_member(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    fmt = _variant(_ReportsOnLate, ContainerFormat("toys-reports-late"))
    path = _write(tmp_path, build_toys(_ENTRIES))
    with (
        open_archive(path, format=fmt, config=_RAISE_ON_DATES) as reader,
        pytest.raises(
            archivey.exceptions.DiagnosticRaisedError, match="bad date for late"
        ),
    ):
        reader.members()


def test_a_listing_stopped_early_records_a_held_report_without_raising(
    toys: ArchiveFormat, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller stops before the held member: its report is recorded under the
    reader's name with no member id, and the policy's raise is dropped rather than
    lost as an "Exception ignored" in the walk's close. Fails with the report sent
    outside ``deferring_raises``."""
    import sys

    unraisable: list[object] = []
    monkeypatch.setattr(sys, "unraisablehook", unraisable.append)
    seen: list[archivey.Diagnostic] = []
    config = dataclasses.replace(
        _RAISE_ON_DATES,
    )
    fmt = _variant(_ReportsOnLate, ContainerFormat("toys-reports-late"))
    path = _write(tmp_path, build_toys(_ENTRIES))
    with open_archive(
        path, format=fmt, config=config, on_diagnostic=seen.append, streaming=True
    ) as reader:
        for _member in reader:
            break
        # Nothing closes a walk stopped part-way but the collector, which on PyPy
        # need not get to it on one gc.collect(): close it here, as the collector
        # would.
        walk = reader._walk  # type: ignore[attr-defined]  # the backend's walk
        assert walk is not None
        walk.close()
    (late,) = [d for d in seen if d.code is DiagnosticCode.MEMBER_TIMESTAMP_INVALID]
    assert late.context.member_name == "late"  # type: ignore[union-attr]
    assert late.context.member_id is None  # type: ignore[union-attr]
    assert unraisable == []


def test_damage_ending_the_walk_is_not_replaced_by_a_held_report(
    toys: ArchiveFormat, tmp_path: Path
) -> None:
    fmt = _variant(_ReportsOnLate, ContainerFormat("toys-reports-late"))
    path = _write(tmp_path, build_toys(_ENTRIES, end=False))
    with (
        open_archive(path, format=fmt, config=_RAISE_ON_DATES) as reader,
        pytest.raises(archivey.TruncatedError),
    ):
        reader.members()


@pytest.mark.parametrize("streaming", [False, True])
def test_a_callers_stop_on_a_held_report_is_not_dropped_on_damage(
    toys: ArchiveFormat, tmp_path: Path, streaming: bool
) -> None:
    """Proof pass P12: a caller's stop raised on a held report of a walk that
    damage ended is the call's answer, with the damage as a note. Only a policy raise
    gives way to the damage (the test above)."""

    class Stop(archivey.CorruptionError):
        pass

    stop = Stop("caller stop")

    def on_diagnostic(diagnostic: archivey.Diagnostic) -> None:
        if diagnostic.code is DiagnosticCode.MEMBER_TIMESTAMP_INVALID:
            raise stop

    fmt = _variant(_ReportsOnLate, ContainerFormat("toys-reports-late"))
    path = _write(tmp_path, build_toys(_ENTRIES, end=False))
    with (
        open_archive(
            path, format=fmt, on_diagnostic=on_diagnostic, streaming=streaming
        ) as reader,
        pytest.raises(Stop) as caught,
    ):
        reader.members_report()
    assert caught.value is stop
    assert any("damage" in note for note in getattr(stop, "__notes__", []))


class _ReportingDecodedReader(_DecodedReader):
    """Reports on every member as it walks to it, under the name as stored."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        for span in super().walk(stream):
            _bad_date(self._context, span.member)
            yield span


def test_a_report_in_a_walk_started_over_names_the_listed_member(
    tmp_path: Path,
) -> None:
    """A walk started over for data yields fresh members under their stored names;
    a report on one names the member as listed, with its id."""
    with registration_scope():
        fmt = _variant(
            _ReportingDecodedReader, ContainerFormat("toys-reporting-decoded")
        )
        entries = [
            ("./x//a", MemberType.FILE, b"alpha"),
            ("./y//b", MemberType.FILE, b"beta"),
        ]
        path = _write(tmp_path, build_decoded(entries))
        with open_archive(path, format=fmt) as reader:
            listed = {m.name: m.member_id for m in reader.members()}
            assert reader.read("y/b") == b"beta"
            assert reader.read("x/a") == b"alpha"
            pairs = [
                (d.context.member_name, d.context.member_id)  # type: ignore[union-attr]
                for d in reader.diagnostics.retained
                if d.code is DiagnosticCode.MEMBER_TIMESTAMP_INVALID
            ]
    assert len(pairs) > 2  # the reads walked again
    assert set(pairs) == set(listed.items())


def test_a_walk_digest_on_a_member_with_no_data_is_not_listed() -> None:
    """A reader that gives a digest with the span of a directory (a CRC-32 of zero
    from its header) lists none: the data fields describe data the member has
    (member-model.md §Data fields). A file's digest stays."""

    class DigestsEverything(ToysReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            for span in super().walk(stream):
                digests = span.digests or (MemberDigest("crc32", bytes(4)),)
                yield MemberSpan(span.member, span.data_length, digests)

    class Handler(ToysHandler):
        def open_sequential(self, context: ReaderContext) -> ToysReader:
            return DigestsEverything(context)

    with registration_scope():
        register_format(Handler)
        with open_archive(io.BytesIO(build_toys(_ENTRIES))) as reader:
            members = {m.name.rstrip("/"): m for m in reader.members()}
    assert (members["docs"].size, dict(members["docs"].hashes)) == (0, {})
    assert archivey.types.HashAlgorithm.CRC32 in members["docs/a.txt"].hashes
