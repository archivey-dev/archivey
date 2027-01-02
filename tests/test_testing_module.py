"""``archivey.testing``: the checks pass on readers that work, and each one finds the
fault it is there for."""

from __future__ import annotations

import dataclasses
import io
import itertools
import os
import tarfile
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from archivey import testing
from archivey.detection import DetectionConfidence
from archivey.exceptions import ArchiveyUsageError, ResourceLimitError
from archivey.formats import (
    FormatHandler,
    ForwardStream,
    Magic,
    MemberData,
    MemberRecord,
    MemberSpan,
    ReaderContext,
    ReaderSource,
    register_format,
)
from archivey.internal.plugin_registration import registration_scope
from archivey.testing import (
    SAMPLE_CHECKS,
    FormatSample,
    check_extraction_stays_inside,
    check_not_detected,
    check_sample,
)
from archivey.types import ArchiveFormat, ArchiveMember, ContainerFormat, MemberType
from tests.test_format_api import TOYA, ToyHandler, ToyReader, build_toya
from tests.test_format_api_sequential import ToysHandler, ToysReader, build_toys

FILES = {"a.txt": b"hello", "docs/b.bin": bytes(range(256)) * 4}


def _zip(files: dict[str, bytes] = FILES) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return out.getvalue()


def _tar() -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as archive:
        for name, content in FILES.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return out.getvalue()


def _toya(files: dict[str, bytes] = FILES) -> bytes:
    return build_toya([(n, MemberType.FILE, c) for n, c in files.items()])


@pytest.fixture(autouse=True)
def registry() -> Iterator[None]:
    with registration_scope():
        yield


# -- readers that work -----------------------------------------------------------------


@pytest.mark.parametrize("check", SAMPLE_CHECKS.values(), ids=list(SAMPLE_CHECKS))
@pytest.mark.parametrize("build", [_zip, _tar, _toya])
def test_a_reader_that_works_passes(
    build: Callable[[], bytes], check: Callable[[FormatSample], None]
) -> None:
    register_format(ToyHandler)
    check(FormatSample(build(), build.__name__.strip("_"), FILES))


@pytest.mark.parametrize("name", ["zip", "tar", "toya", "br", "zz", "lzma"])
def test_formats_that_are_not_found_in_other_files(name: str) -> None:
    register_format(ToyHandler)
    check_not_detected(name)


def test_an_empty_archive_passes() -> None:
    check_sample(FormatSample(_zip({}), "zip", {}))


class _Probed(ToyHandler):
    """TOYA with a probe in place of its signature."""

    magic = ()

    @staticmethod
    def probe(prefix: bytes) -> DetectionConfidence:
        if prefix.startswith(b"TOYARC1\n"):
            return DetectionConfidence.PROBABLE
        return DetectionConfidence.REJECTED


def test_a_format_only_a_probe_knows_passes() -> None:
    register_format(_Probed)
    check_sample(FormatSample(_toya(), "toya", FILES))
    check_not_detected("toya")


def test_extraction_that_stays_inside() -> None:
    register_format(ToyHandler)
    check_extraction_stays_inside(lambda name: _zip({name: b"x"}), "zip")
    check_extraction_stays_inside(lambda name: _toya({name: b"x"}), TOYA)


# -- each fault, and the check that finds it -------------------------------------------


def _fails(
    check: str,
    match: str,
    reader: type[ToyReader] = ToyReader,
    *,
    handler: type[FormatHandler] | None = None,
    sample: FormatSample | None = None,
) -> None:
    class Handler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return reader(source, context)

    register_format(handler or Handler)
    sample = sample or FormatSample(_toya(), "toya", FILES)
    with pytest.raises(AssertionError, match=match):
        SAMPLE_CHECKS[check](sample)
    with pytest.raises(AssertionError):
        check_sample(sample)


def test_a_wrong_name_or_content_is_found() -> None:
    _fails(
        "reads",
        "the files are",
        sample=FormatSample(_toya(), "toya", {"a.txt": b"hello"}),
    )


def test_wrong_bytes_are_found() -> None:
    wrong = {**FILES, "a.txt": b"hullo"}
    _fails("reads", "'a.txt'", sample=FormatSample(_toya(), "toya", wrong))


def test_a_signature_that_does_not_match_is_found() -> None:
    class Handler(ToyHandler):
        magic = (Magic(0, b"OTHER"),)

    _fails("detection", "not detected as", handler=Handler)
    SAMPLE_CHECKS["detection"](FormatSample(_toya(), "toya", FILES, detected=False))


def test_a_probe_that_refuses_its_own_format_is_found() -> None:
    class Handler(_Probed):
        @staticmethod
        def probe(prefix: bytes) -> DetectionConfidence:
            return DetectionConfidence.REJECTED

    _fails("detection", "not detected as", handler=Handler)


def test_a_sample_that_is_detected_after_all_is_found() -> None:
    sample = FormatSample(_toya(), "toya", FILES, detected=False)
    _fails("detection", "says detected=False", sample=sample)


def test_a_format_that_is_another_one_s_bytes_passes() -> None:
    """As a comic book is a ZIP: only the extension says so."""

    class ByExtension(ToyHandler):
        format = ArchiveFormat(ContainerFormat("toyb"))
        magic = ()
        extensions = (".toyb",)

    register_format(ToyHandler)
    register_format(ByExtension)
    check_sample(FormatSample(_toya(), "toyb", FILES, detected=False))
    with pytest.raises(AssertionError, match="is detected as TOYA, not TOYB"):
        SAMPLE_CHECKS["detection"](FormatSample(_toya(), "toyb", FILES))


class _NamesLate(ToysReader):
    """Names a member only once the caller is done with it, so the name is right in a
    listing and wrong in the pass that a pipe or a first read gives."""

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        for span in super().walk(stream):
            name, span.member.name = span.member.name, "unnamed"
            yield span
            span.member.name = name


@pytest.mark.parametrize(
    ("check", "how"),
    [("short_reads", "at most 1 bytes a read"), ("pipe", "from a pipe")],
)
def test_a_member_named_too_late_is_found(check: str, how: str) -> None:
    class Handler(ToysHandler):
        def open_sequential(self, context: ReaderContext) -> ToysReader:
            return _NamesLate(context)

    entries = [(name, MemberType.FILE, content) for name, content in FILES.items()]
    sample = FormatSample(build_toys(entries), "toys", FILES)
    _fails(check, how, handler=Handler, sample=sample)
    SAMPLE_CHECKS["reads"](sample)


def test_the_sources_are_as_poor_as_they_say() -> None:
    source = testing._source(b"abc" * 9, most=7, seekable=False)
    assert source.read(20) == b"abcabca"
    assert not source.seekable()
    with pytest.raises(io.UnsupportedOperation):
        source.seek(0)


def test_a_limit_of_the_reader_s_own_is_found() -> None:
    class Reader(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            limit = self._context.config.listing_limits.max_members
            if limit is not None and limit <= len(FILES):
                raise ResourceLimitError("too many members")
            return super().iter_members()

    _fails("limits", "2 members are not listed", Reader)


def test_a_limit_the_reader_hides_is_found() -> None:
    class Reader(ToyReader):
        def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
            super().__init__(source, context)
            limit = context.config.listing_limits.max_members
            self._count = min(self._count, limit or self._count)

    _fails("limits", "2 members are listed", Reader)


@pytest.mark.parametrize("check", ["reads", "short_reads", "pipe"])
def test_a_file_listed_twice_is_found(check: str) -> None:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as archive:
        for _ in range(2):
            info = tarfile.TarInfo("note.txt")
            info.size = 5
            archive.addfile(info, io.BytesIO(b"hello"))
    sample = FormatSample(out.getvalue(), "tar", {"note.txt": b"hello"})
    with pytest.raises(AssertionError, match=r"\['note.txt', 'note.txt'\]"):
        SAMPLE_CHECKS[check](sample)


@pytest.mark.parametrize(
    ("failing", "message"),
    [
        (1, "with a file open raised RuntimeError"),
        (2, "during a pass raised RuntimeError"),
    ],
)
def test_a_reader_that_fails_to_close_with_a_stream_open_is_found(
    failing: int, message: str
) -> None:
    """The check closes two archives, each with a stream open, and names the one whose
    reader failed."""
    closes = itertools.count(1)

    class Reader(ToyReader):
        def close(self) -> None:
            if next(closes) == failing:
                raise RuntimeError("a stream is open")

    class Handler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return Reader(source, context)

    register_format(Handler)
    with pytest.raises(AssertionError, match=message):
        SAMPLE_CHECKS["early_close"](FormatSample(_toya(), "toya", FILES))


def test_a_reader_that_cannot_be_closed_early_is_found() -> None:
    class Reader(ToyReader):
        opened = 0

        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            self.opened += 1
            return super().open_member(member, locator)

        def close(self) -> None:
            if self.opened == 1:
                raise RuntimeError("one file read, and more to go")

    _fails("early_close", "closing the archive with a file open raised", Reader)


def test_an_error_that_is_not_archivey_s_is_found() -> None:
    class Reader(ToyReader):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            offset, size = locator
            if len(self._source.read_at(offset, size)) < size:
                raise RuntimeError("past the end")
            return super().open_member(member, locator)

    _fails("damaged", "RuntimeError", Reader)


def test_bytes_made_up_for_a_cut_archive_are_found() -> None:
    class Reader(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                record.member.hashes.clear()
                yield record

        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            offset, size = locator
            data = self._source.read_at(offset, size).ljust(size, b"\0")
            return MemberData(io.BytesIO(data))

    _fails("cut_short", "wrong bytes", Reader)


@pytest.mark.parametrize("fill", [b"", b"\0"], ids=["short", "made-up"])
def test_a_format_that_cannot_notice_a_cut(fill: bytes) -> None:
    """``cut_noticed=False`` lets a cut copy give the start of a file, and still no
    other bytes."""

    class Reader(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                record.member.hashes.clear()
                record.member.size = None
                yield record

        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            offset, size = locator
            return MemberData(io.BytesIO(self._source.read_at(offset, size) + fill))

    class Handler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return Reader(source, context)

    register_format(Handler)
    check = SAMPLE_CHECKS["cut_short"]
    sample = FormatSample(_toya(), "toya", FILES)
    with pytest.raises(AssertionError, match="wrong bytes"):
        check(sample)
    unnoticed = dataclasses.replace(sample, cut_noticed=False)
    if fill:
        with pytest.raises(AssertionError, match="wrong bytes"):
            check(unnoticed)
    else:
        check(unnoticed)


def test_a_probe_that_says_yes_too_easily_is_found() -> None:
    class Handler(ToyHandler):
        magic = ()

        @staticmethod
        def probe(prefix: bytes) -> DetectionConfidence:
            if prefix[:1] == b"{" or prefix[1:2] == b"{":
                return DetectionConfidence.PROBABLE
            return DetectionConfidence.REJECTED

    register_format(Handler)
    with pytest.raises(AssertionError, match="JSON is detected as"):
        check_not_detected("toya")


def test_a_format_nothing_reads_is_a_usage_error() -> None:
    register_format(ToyHandler)
    with pytest.raises(ArchiveyUsageError, match="toyaa"):
        check_not_detected("toyaa")


@pytest.mark.parametrize("relative", [False, True])
def test_a_reader_that_writes_files_itself_is_found(relative: bool) -> None:
    class Reader(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                stored = Path(os.fsdecode(record.member.raw_name or b""))
                # The builder's own absolute name, not ``C:\\outside`` on Windows.
                if (
                    stored.as_posix() == "../outside"
                    if relative
                    else Path(tempfile.gettempdir()) in stored.parents
                ):
                    stored.write_bytes(b"x")
                yield record

    class Handler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return Reader(source, context)

    register_format(Handler)
    before = Path.cwd()
    with pytest.raises(AssertionError, match="was written to"):
        check_extraction_stays_inside(lambda name: _toya({name: b"x"}), "toya")
    assert Path.cwd() == before


def test_a_builder_that_builds_nothing_is_an_error() -> None:
    with pytest.raises(AssertionError, match="no archive"):
        check_extraction_stays_inside(lambda name: None, "zip")
