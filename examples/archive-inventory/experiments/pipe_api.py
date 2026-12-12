"""Run a provisional-member API over the released public pipe reader."""

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import BinaryIO

import archivey

from archive_inventory.scan import CHUNK


@dataclass(frozen=True, slots=True)
class Observation:
    member_id: int
    observed_name: str


@dataclass(frozen=True, slots=True)
class DigestRow:
    member_id: int
    observed_name: str
    state: str
    name: str | None
    sha256: str | None


class PipeArchive:
    def __init__(self, reader: archivey.ForwardArchiveReader) -> None:
        self._reader = reader

    @contextmanager
    def stream_provisional_members(
        self,
    ) -> Iterator[Iterator[tuple[Observation, archivey.ArchiveStream | None]]]:
        with self._reader.stream_members() as entries:
            yield (
                (Observation(member.member_id, member.name), stream)
                for member, stream in entries
            )

    def reconcile(
        self, observed: dict[int, tuple[Observation, str | None]]
    ) -> tuple[list[DigestRow], bool]:
        report = self._reader.members_report_if_available()
        final = {m.member_id: m for m in report.members} if report is not None else {}
        if report is None or not report.ok:
            return [
                DigestRow(k, o.observed_name, "unconfirmed", None, None)
                for k, (o, _) in observed.items()
            ], False

        rows = []
        for key, (obs, digest) in observed.items():
            member = final.get(key)
            if member is None:
                rows.append(DigestRow(key, obs.observed_name, "unindexed", None, None))
            elif member.member_state_final:
                rows.append(
                    DigestRow(
                        key,
                        obs.observed_name,
                        "current" if member.is_current else "superseded",
                        member.name,
                        digest if member.is_file else None,
                    )
                )
            else:
                rows.append(
                    DigestRow(key, obs.observed_name, "unconfirmed", None, None)
                )
        return rows, True


@contextmanager
def open_pipe(source: BinaryIO) -> Iterator[PipeArchive]:
    with archivey.open_archive(source, pipe=True) as reader:
        yield PipeArchive(reader)


def current_digests(source: BinaryIO) -> tuple[list[DigestRow], bool]:
    observed: dict[int, tuple[Observation, str | None]] = {}
    with open_pipe(source) as pipe:
        try:
            with pipe.stream_provisional_members() as entries:
                for item, stream in entries:
                    digest = None
                    if stream is not None:
                        h = hashlib.sha256()
                        try:
                            while chunk := stream.read(CHUNK):
                                h.update(chunk)
                            digest = h.hexdigest()
                        except archivey.ArchiveyError:
                            pass
                    observed[item.member_id] = item, digest
        except archivey.CorruptionError:
            pass
        return pipe.reconcile(observed)
