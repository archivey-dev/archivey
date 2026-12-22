"""``archivey.testing``: the checks pass on readers that work, and each one finds the
fault it is there for."""

from __future__ import annotations

import io
import os
import tarfile
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from archivey.detection import DetectionConfidence
from archivey.formats import (
    IndexedFormatHandler,
    Magic,
    MemberData,
    MemberRecord,
    ReaderContext,
    ReaderSource,
    register_format,
)
from archivey.internal.format_adapter import registration_scope
from archivey.testing import (
    SAMPLE_CHECKS,
    FormatSample,
    check_extraction_stays_inside,
    check_not_detected,
    check_sample,
)
from archivey.types import ArchiveMember, MemberType
from tests.test_format_api import TOYA, ToyHandler, ToyReader, build_toya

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
    handler: type[IndexedFormatHandler] | None = None,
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


def test_a_reader_that_writes_files_itself_is_found() -> None:
    class Reader(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                stored = Path(os.fsdecode(record.member.raw_name or b""))
                if stored.is_absolute():
                    stored.write_bytes(b"x")
                yield record

    class Handler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return Reader(source, context)

    register_format(Handler)
    with pytest.raises(AssertionError, match="was written to"):
        check_extraction_stays_inside(lambda name: _toya({name: b"x"}), "toya")


def test_a_builder_that_builds_nothing_is_an_error() -> None:
    with pytest.raises(AssertionError, match="no archive"):
        check_extraction_stays_inside(lambda name: None, "zip")
