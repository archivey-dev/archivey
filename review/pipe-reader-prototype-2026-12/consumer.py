"""The task: a SHA-256 for each current regular file, and none for a link."""

from __future__ import annotations

import hashlib
from typing import Any

from pipe_reader import open_pipe

import archivey


def _digest(stream: Any) -> str:
    digest = hashlib.sha256()
    while chunk := stream.read(65536):
        digest.update(chunk)
    return digest.hexdigest()


def _rows(report: Any, digests: dict[int, str]) -> list[tuple[str, str]]:
    report.raise_for_failure()
    rows = []
    for member in report.members:
        if not member.member_state_final:
            raise ValueError(f"The archive never settled {member.name!r}")
        if member.is_current and member.is_file:
            rows.append((member.name, digests[member.member_id]))
    return rows


def index_before(source: Any) -> list[tuple[str, str]]:
    """Right today, for a caller who knows to wait."""
    digests: dict[int, str] = {}
    with archivey.open_archive(source, pipe=True) as reader:
        for member, stream in reader.stream_members():
            if stream is not None:
                digests[member.member_id] = _digest(stream)
        return _rows(reader.members_report(), digests)


def index_after(source: Any) -> list[tuple[str, str]]:
    """The same with the prototype."""
    digests: dict[int, str] = {}
    with open_pipe(source) as reader:
        with reader.stream_provisional_members() as entries:
            for entry, stream in entries:
                if stream is not None:
                    digests[entry.member_id] = _digest(stream)
        return _rows(reader.members_report(), digests)


def index_file(source: Any) -> list[tuple[str, str]]:
    """The same rows from a source that can seek."""
    with archivey.open_archive(source) as reader:
        digests = {m.member_id: _digest(s) for m, s in reader.stream_members() if s}
        return _rows(reader.members_report(), digests)
