"""Executable lightweight adapters evaluating hypothetical improved Archivey APIs.

Built on top of Archivey 0.6.0's public API without modifying Archivey itself.
Demonstrates three proposals evaluated against archive-inventory's real failure modes:

1. open_pipe() + ProvisionalMember (prevents misclassifying piped ZIP symlinks / duplicates).
2. IntegrityAssessment (replaces hand-picked DiagnosticCode subsets with CLEAN/SUSPECT/DAMAGED).
3. open_nested(member) context manager (eliminates ~40 lines of stream/parent/seekable boilerplate).
"""

from __future__ import annotations

import hashlib
import io
import stat
import tarfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import BinaryIO, Self

import archivey
from archivey import ArchiveMember, ArchiveReader, ForwardArchiveReader
from archivey.diagnostics import MemberListReport
from archivey.exceptions import FormatDetectionError
from archivey.reader import ArchiveStream

# ---------------------------------------------------------------------------
# Prototype 1: open_pipe() + ProvisionalMember
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProvisionalMember:
    """Deliberately omits is_file, is_link, is_current, and mode until reconciliation.

    Static type checkers (mypy/Pyrefly/ty) AND runtime attribute access immediately
    reject `entry.is_file` or `entry.is_current` inside a pipe pass, pointing the
    caller to reconcile via `reader.members_report()` keyed by `member_id`.
    """

    member_id: int
    observed_name: str
    observed_size: int | None

    def __getattr__(self, name: str) -> object:
        if name in ("is_file", "is_link", "is_dir", "is_current", "type", "mode"):
            raise AttributeError(
                f"ProvisionalMember does not expose {name!r} during a pipe pass because "
                "it may change once the central directory or later duplicates are read. "
                "Record payload facts keyed by entry.member_id and reconcile against "
                "reader.members_report() after the pass."
            )
        raise AttributeError(name)


class PipeReaderAdapter:
    """Thin adapter around open_archive(..., pipe=True) exposing provisional members."""

    def __init__(self, reader: ForwardArchiveReader) -> None:
        self._reader = reader

    def __enter__(self) -> Self:
        self._reader.__enter__()
        return self

    def __exit__(self, *args: object) -> None:
        self._reader.__exit__(*args)

    @contextmanager
    def stream_provisional_members(
        self,
    ) -> Iterator[Iterator[tuple[ProvisionalMember, ArchiveStream | None]]]:
        with self._reader.stream_members() as mp:

            def _gen() -> Iterator[tuple[ProvisionalMember, ArchiveStream | None]]:
                for member, stream in mp:
                    yield (
                        ProvisionalMember(
                            member_id=member.member_id,
                            observed_name=member.name,
                            observed_size=member.size,
                        ),
                        stream,
                    )

            yield _gen()

    def members_report(self) -> MemberListReport:
        return self._reader.members_report()


def open_pipe(source: BinaryIO) -> PipeReaderAdapter:
    return PipeReaderAdapter(archivey.open_archive(source, pipe=True))


def index_current_with_pipe_adapter(source: BinaryIO) -> list[tuple[str, str]]:
    """Consumer code using open_pipe() + ProvisionalMember."""
    digests: dict[int, str] = {}
    with open_pipe(source) as reader:
        with reader.stream_provisional_members() as entries:
            for entry, stream in entries:
                if stream is None:
                    continue
                h = hashlib.sha256()
                while chunk := stream.read(65536):
                    h.update(chunk)
                digests[entry.member_id] = h.hexdigest()

        report = reader.members_report()
        if report.error is not None:
            raise report.error
        rows: list[tuple[str, str]] = []
        for member in report.members:
            if not member.is_current or not member.is_file:
                continue
            rows.append((member.name, digests[member.member_id]))
        return rows


# ---------------------------------------------------------------------------
# Prototype 2: IntegrityAssessment
# ---------------------------------------------------------------------------


class IntegrityVerdict(Enum):
    CLEAN = "clean"
    SUSPECT = "suspect"
    DAMAGED = "damaged"


@dataclass(frozen=True)
class IntegrityAssessment:
    verdict: IntegrityVerdict
    reasons: tuple[str, ...]


_SUSPECT_CODES = frozenset(
    {
        "archive_eof_marker_missing",
        "archive_structure_inconsistent",
        "archive_unlisted_data",
        "member_header_damaged",
        "member_header_record_skipped",
        "scan_entry_vanished",
    }
)


def assess_integrity(reader: ForwardArchiveReader, report: MemberListReport) -> IntegrityAssessment:
    """Single-call integrity verdict separating physical suspicion from naming advisories."""
    if report.error is not None:
        return IntegrityAssessment(IntegrityVerdict.DAMAGED, (type(report.error).__name__,))
    suspect_hits = tuple(
        sorted(
            code.value
            for code, count in reader.diagnostics.counts.items()
            if count > 0 and code.value in _SUSPECT_CODES
        )
    )
    if suspect_hits:
        return IntegrityAssessment(IntegrityVerdict.SUSPECT, suspect_hits)
    return IntegrityAssessment(IntegrityVerdict.CLEAN, ())


# ---------------------------------------------------------------------------
# Prototype 3: open_nested(member) context manager
# ---------------------------------------------------------------------------


@contextmanager
def open_nested(
    parent: ArchiveReader,
    member: ArchiveMember,
    *,
    seekable_members: bool = False,
) -> Iterator[ArchiveReader | None]:
    """Open a member as a nested archive, returning None only if it is not an archive.

    Owns the backing member stream, rewinds after format detection, links parent=,
    and lets real errors (corruption, missing decoder, StreamNotSeekableError) propagate
    rather than collapsing them into FormatDetectionError.
    """
    stream = parent.open(member)
    try:
        try:
            archivey.detect_format(stream)
        except FormatDetectionError:
            yield None
            return
        if stream.seekable():
            stream.seek(0)
        child = archivey.open_archive(
            stream,
            parent=parent,
            seekable_members=seekable_members,
        )
        with child:
            yield child
    finally:
        stream.close()


def _run_demo() -> None:
    # Demo 1: Piped ZIP containing a real file + a symlink (target bytes must NOT be published!)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.txt", b"hello world")
        zi = zipfile.ZipInfo("alias")
        zi.create_system = 3
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, b"hello.txt")
    buf.seek(0)
    rows = index_current_with_pipe_adapter(buf)
    assert rows == [("hello.txt", hashlib.sha256(b"hello world").hexdigest())]
    print("Prototype 1 (open_pipe + ProvisionalMember) OK:", rows)

    # Demo 2: Cut TAR missing EOF zero blocks -> SUSPECT (not CLEAN)
    tbuf = io.BytesIO()
    with tarfile.open(fileobj=tbuf, mode="w") as tf:
        for name in ("a.txt", "b.txt"):
            ti = tarfile.TarInfo(name)
            ti.size = 1
            tf.addfile(ti, io.BytesIO(b"x"))
    cut = io.BytesIO(tbuf.getvalue()[:1024])
    with archivey.open_archive(cut) as reader:
        rep = reader.members_report()
        verdict = assess_integrity(reader, rep)
        assert verdict.verdict == IntegrityVerdict.SUSPECT
        print("Prototype 2 (IntegrityAssessment) OK:", verdict)

    # Demo 3: open_nested() on outer ZIP -> inner ZIP + ordinary text file
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("deep.txt", b"nested ok")
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("note.txt", b"plain text")
        zf.writestr("inner.zip", inner.getvalue())
    outer.seek(0)
    with archivey.open_archive(outer, seekable_members=True) as reader:
        found: dict[str, list[str] | None] = {}
        for m in reader.members():
            with open_nested(reader, m) as child:
                found[m.name] = [c.name for c in child.members()] if child is not None else None
        assert found == {"note.txt": None, "inner.zip": ["deep.txt"]}
        print("Prototype 3 (open_nested) OK:", found)


if __name__ == "__main__":
    _run_demo()
