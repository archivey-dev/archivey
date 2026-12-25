"""``extract_all(on_problem=…)``: one setting for what a failed or refused member does.

A problem is a member that failed (damaged data, a write error, an existing entry
under ``overwrite="error"``) or that a safety check refused. The maintainer chose on
2026-11-27 that ``on_problem`` replaces ``on_error``, ``on_blocked`` and ``abort_on``,
with ``"finish"`` as the default: every member is tried, then the call raises the first
problem's error, carrying the whole report.
"""

from __future__ import annotations

import copy
import io
import os
import pickle
import tarfile
import threading
import zipfile
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

import archivey
from archivey import (
    ArchiveyUsageError,
    CorruptionError,
    open_archive,
)
from archivey.exceptions import ExtractionError, FilterRejectionError
from archivey.types import ArchiveMember, ExtractionStatus, MemberType, OnProblem
from tests.conftest import requires_for

_PAYLOAD = bytes(range(256)) * 40


def _zip(path: Path, *, damaged: bool = False, unsafe: bool = False) -> Path:
    """``first.txt``, then ``bad.bin`` (one flipped data byte, so its CRC check
    fails) or ``../evil.txt`` (refused by every policy), then ``last.txt``."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("first.txt", b"first")
        if damaged:
            zf.writestr("bad.bin", _PAYLOAD)
        if unsafe:
            zf.writestr("../evil.txt", b"evil")
        zf.writestr("last.txt", b"last")
    data = bytearray(buf.getvalue())
    if damaged:
        data[data.find(_PAYLOAD[:512]) + 100] ^= 0xFF
    path.write_bytes(bytes(data))
    return path


def _statuses(report: archivey.ExtractionReport) -> dict[str, ExtractionStatus]:
    return {r.member.name: r.status for r in report.results}


@pytest.fixture(params=[False, True], ids=["random-access", "streaming"])
def streaming(request: pytest.FixtureRequest) -> bool:
    """Every value is checked on both reader kinds."""
    return request.param


def test_on_problem_is_a_root_name() -> None:
    assert "OnProblem" in archivey.__all__
    assert archivey.OnProblem is OnProblem
    assert [v.value for v in OnProblem] == [
        "stop",
        "finish",
        "continue",
        "keep_partial",
    ]


def test_the_default_finishes_then_raises_the_failure_with_the_report(
    tmp_path: Path, streaming: bool
) -> None:
    src = _zip(tmp_path / "a.zip", damaged=True)
    dest = tmp_path / "out"
    with (
        open_archive(src, streaming=streaming) as reader,
        pytest.raises(CorruptionError) as caught,
    ):
        reader.extract_all(dest)
    report = caught.value.report
    assert report is not None
    assert _statuses(report) == {
        "first.txt": ExtractionStatus.EXTRACTED,
        "bad.bin": ExtractionStatus.FAILED,
        "last.txt": ExtractionStatus.EXTRACTED,
    }
    # The error raised is the failed member's own.
    assert caught.value is next(r.error for r in report.results if r.error)
    assert (dest / "last.txt").read_bytes() == b"last"
    assert not (dest / "bad.bin").exists()


def test_the_default_finishes_then_raises_a_refusal_with_the_report(
    tmp_path: Path, streaming: bool
) -> None:
    src = _zip(tmp_path / "a.zip", unsafe=True)
    dest = tmp_path / "out"
    with (
        open_archive(src, streaming=streaming) as reader,
        pytest.raises(FilterRejectionError) as caught,
    ):
        reader.extract_all(dest, on_problem="finish")
    report = caught.value.report
    assert report is not None
    assert _statuses(report)["../evil.txt"] is ExtractionStatus.BLOCKED
    assert (dest / "last.txt").read_bytes() == b"last"


@pytest.mark.parametrize("kind", ["damaged", "unsafe"])
def test_stop_raises_at_the_first_problem(
    tmp_path: Path, kind: str, streaming: bool
) -> None:
    src = _zip(tmp_path / "a.zip", **{kind: True})
    dest = tmp_path / "out"
    expected = CorruptionError if kind == "damaged" else FilterRejectionError
    with open_archive(src, streaming=streaming) as reader, pytest.raises(expected):
        reader.extract_all(dest, on_problem=OnProblem.STOP)
    assert (dest / "first.txt").exists()
    assert not (dest / "last.txt").exists()


@pytest.mark.parametrize("kind", ["damaged", "unsafe"])
def test_continue_returns_the_report(
    tmp_path: Path, kind: str, streaming: bool
) -> None:
    src = _zip(tmp_path / "a.zip", **{kind: True})
    dest = tmp_path / "out"
    with open_archive(src, streaming=streaming) as reader:
        report = reader.extract_all(dest, on_problem="continue")
    assert not report.ok
    problem = "bad.bin" if kind == "damaged" else "../evil.txt"
    expected = (
        ExtractionStatus.FAILED if kind == "damaged" else ExtractionStatus.BLOCKED
    )
    assert _statuses(report)[problem] is expected
    assert (dest / "last.txt").exists()
    assert not (dest / "bad.bin").exists()


def test_keep_partial_keeps_the_damaged_file_and_returns(
    tmp_path: Path, streaming: bool
) -> None:
    src = _zip(tmp_path / "a.zip", damaged=True)
    dest = tmp_path / "out"
    with open_archive(src, streaming=streaming) as reader:
        report = reader.extract_all(dest, on_problem="keep_partial")
    assert _statuses(report)["bad.bin"] is ExtractionStatus.FAILED
    assert (dest / "bad.bin").stat().st_size == len(_PAYLOAD)


def test_a_clean_archive_returns_the_report_in_every_mode(
    tmp_path: Path, streaming: bool
) -> None:
    src = _zip(tmp_path / "a.zip")
    for value in OnProblem:
        with open_archive(src, streaming=streaming) as reader:
            report = reader.extract_all(tmp_path / value.value, on_problem=value)
        assert report.ok


def test_a_bad_value_is_a_usage_error(tmp_path: Path) -> None:
    src = _zip(tmp_path / "a.zip")
    with (
        open_archive(src) as reader,
        pytest.raises(ArchiveyUsageError, match="on_problem"),
    ):
        reader.extract_all(tmp_path / "out", on_problem="halt")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("old", "value"),
    [
        ("on_error", "continue"),
        ("on_blocked", "skip"),
        ("abort_on", ["blocked_member"]),
    ],
)
def test_an_old_keyword_warns_and_keeps_its_behaviour(
    tmp_path: Path, old: str, value: object, streaming: bool
) -> None:
    src = _zip(tmp_path / "a.zip", damaged=True)
    # The old default on_error="stop" raises at the damaged member.
    stopped = pytest.raises(CorruptionError) if old != "on_error" else nullcontext()
    with (
        open_archive(src, streaming=streaming) as reader,
        stopped,
        pytest.warns(DeprecationWarning, match="on_problem") as caught,
    ):
        reader.extract_all(tmp_path / "out", **{old: value})
    assert caught[0].filename == __file__
    if old != "on_error":
        # Under the old rules the failure stopped the run: last.txt is not written.
        assert not (tmp_path / "out" / "last.txt").exists()


def _failure_then_refusal() -> bytes:
    """``bad.bin`` (a failed CRC), then ``../evil.txt`` (refused), then ``last.txt``."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("bad.bin", _PAYLOAD)
        zf.writestr("../evil.txt", b"evil")
        zf.writestr("last.txt", b"last")
    data = bytearray(buf.getvalue())
    data[data.find(_PAYLOAD[:512]) + 100] ^= 0xFF
    return bytes(data)


@pytest.mark.parametrize("source", ["random-access", "streaming", "pipe"])
def test_finish_raises_a_failure_that_comes_before_a_refusal(
    tmp_path: Path, source: str
) -> None:
    # FINISH raises the first problem in member order: here the failure, with the
    # refusal after it in the same report, and the member after both written.
    from tests.streams_util import NonSeekableBytesIO

    data = _failure_then_refusal()
    path = tmp_path / "a.zip"
    path.write_bytes(data)
    dest = tmp_path / "out"
    opened = (
        open_archive(NonSeekableBytesIO(data), pipe=True)  # type: ignore[arg-type]
        if source == "pipe"
        else open_archive(path, streaming=source == "streaming")
    )
    with opened as reader, pytest.raises(CorruptionError) as caught:
        reader.extract_all(dest, on_problem="finish")
    report = caught.value.report
    assert report is not None
    assert _statuses(report) == {
        "bad.bin": ExtractionStatus.FAILED,
        "../evil.txt": ExtractionStatus.BLOCKED,
        "last.txt": ExtractionStatus.EXTRACTED,
    }
    assert (dest / "last.txt").read_bytes() == b"last"


def test_the_old_abort_on_blocked_member_stops_at_a_refusal(
    tmp_path: Path, streaming: bool
) -> None:
    # The old on_blocked default skips a refusal; abort_on=["blocked_member"] stops
    # there instead, so the member after it is not written.
    src = _zip(tmp_path / "a.zip", unsafe=True)
    with (
        open_archive(src, streaming=streaming) as reader,
        pytest.raises(FilterRejectionError),
        pytest.warns(DeprecationWarning, match="on_problem"),
    ):
        reader.extract_all(tmp_path / "out", abort_on=["blocked_member"])
    assert (tmp_path / "out" / "first.txt").exists()
    assert not (tmp_path / "out" / "last.txt").exists()


@pytest.mark.parametrize(
    "duplicate",
    [lambda e: pickle.loads(pickle.dumps(e)), copy.deepcopy],
    ids=["pickle", "deepcopy"],
)
def test_the_error_raised_with_its_report_survives_pickle_and_copy(
    tmp_path: Path, duplicate: object
) -> None:
    # The report holds the error that carries it, a cycle the copy must keep.
    src = _zip(tmp_path / "a.zip", damaged=True)
    with open_archive(src) as reader, pytest.raises(CorruptionError) as caught:
        reader.extract_all(tmp_path / "out")
    dup = duplicate(caught.value)  # type: ignore[operator]
    assert str(dup) == str(caught.value)
    assert dup.report is not None
    assert _statuses(dup.report) == _statuses(caught.value.report)
    assert next(r.error for r in dup.report.results if r.error) is dup


def _ar(data: bytes) -> bytes:
    header = f"{'a.txt/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n"
    return b"!<arch>\n" + header.encode() + data + b"\n" * (len(data) % 2)


def _tar_gz(data: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo("a.txt")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class _NamedMember(ArchiveMember):
    """A plugin's member: an attribute of its own in the instance's ``__dict__``."""


class _SlottedMember(ArchiveMember):
    __slots__ = ("display_name",)


def _stored_zip(data: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("a.txt", data)
    return buf.getvalue()


@pytest.mark.parametrize(
    "duplicate",
    [lambda e: pickle.loads(pickle.dumps(e)), copy.deepcopy, copy.copy],
    ids=["pickle", "deepcopy", "copy"],
)
@pytest.mark.parametrize("base", [ArchiveMember, _SlottedMember, _NamedMember])
def test_a_copied_member_keeps_the_attributes_of_its_subclass(
    base: type[ArchiveMember], duplicate: Callable[[Any], Any]
) -> None:
    member = base(type=MemberType.FILE, name="a.txt", _raw=threading.Lock())
    if base is not ArchiveMember:
        member.display_name = "A"  # type: ignore[attr-defined]
    again = duplicate(member)
    assert type(again) is base
    assert again == member
    assert again._raw is None and member._raw is not None
    assert getattr(again, "display_name", None) == getattr(member, "display_name", None)


@pytest.mark.parametrize(
    "duplicate",
    [lambda e: pickle.loads(pickle.dumps(e)), copy.deepcopy, copy.copy],
    ids=["pickle", "deepcopy", "copy"],
)
@requires_for("archivey_package_formats", "ar")
@pytest.mark.parametrize("build", [_ar, _tar_gz, _stored_zip], ids=["ar", "tgz", "zip"])
def test_a_report_and_its_members_survive_pickle_and_copy(
    tmp_path: Path, build: Callable[[bytes], bytes], duplicate: Callable[[Any], Any]
) -> None:
    """The members in a report leave the open reader's own handle behind, which may hold
    locks, and the reader still opens a copied member."""
    (tmp_path / "a.txt").write_bytes(b"already here")
    with open_archive(io.BytesIO(build(b"hello"))) as reader:
        with pytest.raises(ExtractionError) as caught:
            reader.extract_all(tmp_path)
        dup = duplicate(caught.value)
        assert type(dup) is type(caught.value)
        assert str(dup) == str(caught.value)
        assert dup.report is not None and caught.value.report is not None
        assert _statuses(dup.report) == _statuses(caught.value.report)

        (member,) = reader.members()
        again = duplicate(member)
        assert again == member
        assert reader.read(again) == b"hello"
        assert reader.read(member) == b"hello"


def test_an_old_keyword_beside_on_problem_is_a_usage_error(tmp_path: Path) -> None:
    src = _zip(tmp_path / "a.zip")
    with (
        open_archive(src) as reader,
        pytest.raises(ArchiveyUsageError, match="on_problem") as caught,
    ):
        reader.extract_all(tmp_path / "out", on_problem="continue", on_blocked="skip")
    # A refused combination of usable values is a ValueError (DR-15).
    assert isinstance(caught.value, ValueError)


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory modes")
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes anywhere"
)
def test_the_default_attaches_the_report_to_a_raw_write_error(
    tmp_path: Path, streaming: bool
) -> None:
    """A write error is an ``OSError``, not an ``ArchiveyError``; ``"finish"`` still
    raises it at the end with the report on it."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ro/f", b"locked")
        zf.writestr("last.txt", b"last")
    src = tmp_path / "a.zip"
    src.write_bytes(buf.getvalue())
    dest = tmp_path / "out"
    (dest / "ro").mkdir(parents=True)
    (dest / "ro").chmod(0o555)
    try:
        with (
            open_archive(src, streaming=streaming) as reader,
            pytest.raises(OSError) as caught,
        ):
            reader.extract_all(dest)
    finally:
        (dest / "ro").chmod(0o755)
    assert not isinstance(caught.value, archivey.ArchiveyError)
    report = getattr(caught.value, "report", None)
    assert report is not None
    assert _statuses(report)["ro/f"] is ExtractionStatus.FAILED
    assert (dest / "last.txt").read_bytes() == b"last"


@pytest.mark.parametrize("on_problem", ["finish", "continue", "keep_partial"])
def test_an_error_on_progress_raises_stops_the_run_at_once(
    tmp_path: Path, streaming: bool, on_problem: str
) -> None:
    # The caller's own exception says nothing about a member: the run stops on it and
    # raises it as itself, under every on_problem, and writes nothing after it.
    # A first member large enough that ``on_progress`` is called inside its copy.
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("first.bin", _PAYLOAD * 200)
        zf.writestr("last.txt", b"last")
    calls = 0
    raised = OSError("the caller's own")

    def boom(value: object) -> object:
        nonlocal calls
        calls += 1
        raise raised

    dest = tmp_path / "out"
    with (
        open_archive(archive, streaming=streaming) as reader,
        pytest.raises(OSError) as caught,
    ):
        reader.extract_all(dest, on_problem=on_problem, on_progress=boom)
    assert caught.value is raised
    assert calls == 1
    assert not (dest / "last.txt").exists()


@pytest.mark.parametrize("on_problem", ["stop", "finish", "continue", "keep_partial"])
def test_an_error_on_progress_starts_no_second_pass(
    tmp_path: Path, on_problem: str
) -> None:
    # A hard link whose source the filter dropped is filled by a second pass over the
    # archive. The caller's own exception stops the run before that pass: nothing is
    # read or written for the link, and its placeholder is removed.
    archive = tmp_path / "a.tar"
    with tarfile.open(archive, "w") as tf:
        source = tarfile.TarInfo("source.txt")
        source.size = 4
        tf.addfile(source, io.BytesIO(b"data"))
        link = tarfile.TarInfo("link.txt")
        link.type = tarfile.LNKTYPE
        link.linkname = "source.txt"
        tf.addfile(link)
        later = tarfile.TarInfo("later.bin")
        later.size = len(_PAYLOAD) * 200
        tf.addfile(later, io.BytesIO(_PAYLOAD * 200))
    raised = OSError("the caller's own")

    def boom(progress: archivey.types.ExtractionProgress) -> None:
        if progress.member.name == "later.bin":
            raise raised

    def drop_source(member: archivey.ArchiveMember) -> archivey.ArchiveMember | None:
        return None if member.name == "source.txt" else member

    dest = tmp_path / "out"
    with open_archive(archive) as reader, pytest.raises(OSError) as caught:
        reader.extract_all(
            dest, on_problem=on_problem, on_progress=boom, filter=drop_source
        )
    assert caught.value is raised
    assert not (dest / "link.txt").exists()


class _ReportPropertyError(OSError):
    """An ``OSError`` with a read-only ``report`` of its own."""

    @property
    def report(self) -> str:
        return "the caller's own report"


def test_an_error_that_refuses_the_report_is_raised_as_itself(tmp_path: Path) -> None:
    # FINISH attaches the report to the first failure; an exception that refuses the
    # attribute is raised as it is, not replaced by an AttributeError.
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.txt", b"a")
    raised = _ReportPropertyError("refused by the caller's filter")

    def refuse(member: archivey.ArchiveMember) -> archivey.ArchiveMember:
        raise raised

    with open_archive(archive) as reader, pytest.raises(OSError) as caught:
        reader.extract_all(tmp_path / "out", filter=refuse)
    assert caught.value is raised
