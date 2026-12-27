"""``help(archivey)`` and the one-line ``repr`` of the reports."""

from __future__ import annotations

import gzip
import io
import tarfile
import textwrap
import zipfile
from pathlib import Path
from typing import Any

import pytest

import archivey
from archivey import ArchiveyUsageError
from archivey.diagnostics import DiagnosticCode, DiagnosticSummary
from archivey.types import ExtractionResult, ExtractionStatus


def _tar(files: list[tuple[str, bytes]]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        for name, data in files:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return out.getvalue()


def test_the_calls_in_the_package_help_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = archivey.__doc__
    assert doc is not None
    guide = doc.split("**The main calls:**")[1].split("**Easy to get wrong:**")[0]
    files = {"notes.txt": b"hello", "video.mp4": b"v" * 2000}
    monkeypatch.chdir(tmp_path)
    for name in ("photos.zip", "download.zip"):
        with zipfile.ZipFile(name, "w") as zf:
            for member, data in files.items():
                zf.writestr(member, data)
    with tarfile.open("backup.tar.gz", "w:gz") as tf:
        folder = tarfile.TarInfo("d")
        folder.type = tarfile.DIRTYPE
        tf.addfile(folder)
        info = tarfile.TarInfo("d/a.txt")
        info.size = 3
        tf.addfile(info, io.BytesIO(b"abc"))
    Path("notes.txt.gz").write_bytes(gzip.compress(b"note"))

    names: dict[str, object] = {}
    exec(textwrap.dedent(guide), names)  # noqa: S102 - the package's own text

    assert names["data"] == b"note"
    assert names["start"] == b"v" * 1024
    assert names["size"] == 3
    assert getattr(names["report"], "ok") is True  # noqa: B009
    assert capsys.readouterr().out == "notes.txt 5 True\nvideo.mp4 2000 True\n"
    assert (tmp_path / "out" / "notes.txt").read_bytes() == b"hello"


def test_an_extraction_report_prints_as_one_short_line(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as zf:
        for index in range(50):
            zf.writestr(f"d/{index}.txt", b"x")
        zf.writestr("../evil\x1b.txt", b"x")
    with archivey.open_archive(path) as reader:
        report = reader.extract_all(tmp_path / "out", on_problem="continue")
    shown = repr(report)
    assert shown.startswith(
        "<ExtractionReport ok=False, 51 results, 50 extracted, 1 blocked, "
        "first problem: <ExtractionResult '../evil\\x1b.txt': blocked, "
        "error=FilterRejectionError("
    )
    assert shown.isprintable()
    assert len(shown) < 400
    assert str(report) == shown


def test_an_extraction_result_prints_only_what_it_says(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("a.txt", b"x")
    dest = tmp_path / "out"
    with archivey.open_archive(path) as reader:
        (first,) = reader.extract_all(dest)
        (second,) = reader.extract_all(dest, overwrite="rename")
        (third,) = reader.extract_all(dest, overwrite="skip")
    target = str(dest / "a.txt")
    assert repr(first) == f"<ExtractionResult 'a.txt': extracted, path={target!r}>"
    assert repr(second) == (
        f"<ExtractionResult 'a.txt': extracted, path={str(dest / 'a (1).txt')!r}, "
        f"requested_path={target!r}>"
    )
    assert repr(third) == (
        f"<ExtractionResult 'a.txt': not_overwritten, requested_path={target!r}>"
    )


def test_a_kept_mode_prints_in_octal() -> None:
    member = archivey.ArchiveMember(type=archivey.MemberType.DIRECTORY, name="d/")
    result = ExtractionResult(
        member, Path("d"), ExtractionStatus.EXTRACTED, kept_mode=0o755
    )
    assert (
        repr(result) == "<ExtractionResult 'd/': extracted, path='d', kept_mode=0o755>"
    )


def test_listing_and_verify_reports_print_their_findings(tmp_path: Path) -> None:
    good = _tar([("a.txt", b"x" * 600), ("b.txt", b"y" * 600)])
    path = tmp_path / "a.tar"
    path.write_bytes(good)
    with archivey.open_archive(path) as reader:
        assert repr(reader.members_report()) == "<MemberListReport ok=True, 2 members>"
        assert repr(reader.verify_all()) == "<VerifyReport ok=True>"
    path.write_bytes(good[:3072])  # cut between the last member and the end marker
    with archivey.open_archive(path) as reader:
        assert repr(reader.verify_all()) == (
            "<VerifyReport ok=False, damage=['archive_eof_marker_missing'], "
            "diagnostics=<DiagnosticSummary archive_eof_marker_missing>>"
        )
    path.write_bytes(good[:2200])  # cut inside the second member
    with archivey.open_archive(path) as reader:
        assert "structure_error=TruncatedError(" in repr(reader.verify_all())
        assert "error=TruncatedError(" in repr(reader.members_report())


def test_a_verify_report_prints_the_first_failure(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("a.txt", b"first")
        zf.writestr("b.txt", b"other")
    data = path.read_bytes().replace(b"txtfirst", b"txtFirst")
    path.write_bytes(data.replace(b"txtother", b"txtOther"))
    with archivey.open_archive(path) as reader:
        shown = repr(reader.verify_all())
    assert shown.startswith(
        "<VerifyReport ok=False, 2 failures, first failure: 'a.txt': CorruptionError("
    )


@pytest.mark.parametrize("call", ["read", "open", "stream_members"])
def test_a_call_inside_a_streaming_loop_says_what_to_do(
    tmp_path: Path, call: str
) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("a.txt", b"x")
    with archivey.open_archive(path) as reader, reader.stream_members() as members:
        for member, _stream in members:
            with pytest.raises(ArchiveyUsageError, match="read the stream that"):
                if call == "stream_members":
                    next(iter(reader.stream_members()))
                else:
                    getattr(reader, call)(member)


def test_a_summary_with_odd_counts_prints_what_it_holds() -> None:
    """The constructor checks only the total, so a caller can pass such counts."""
    first, second = list(DiagnosticCode)[:2]
    summary = DiagnosticSummary(total_count=0, counts={first: 2, second: -2})
    assert repr(summary) == f"<DiagnosticSummary {first} x2, {second} x-2>"
    odd: Any = {"bogus": 1}
    summary = DiagnosticSummary(total_count=1, counts=odd)
    assert repr(summary) == "<DiagnosticSummary bogus>"
