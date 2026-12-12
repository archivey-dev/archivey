"""Run one inventory per fresh process. See performance.md for comparable modes."""

import argparse
import hashlib
import json
import logging
import resource
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter
from typing import BinaryIO
from unittest.mock import patch

import archivey
from archivey.types import SourceProgress

from archive_inventory.cli import emit
from archive_inventory.scan import CHUNK, ScanOptions, scan

Projection = list[tuple[str, int, str]]


def hash_stream(stream: BinaryIO) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(CHUNK):
        size += len(chunk)
        digest.update(chunk)
    return size, digest.hexdigest()


def native_projection(path: Path, mode: str, marks: dict[str, float]) -> Projection:
    rows: Projection = []
    if mode == "zipfile":
        with zipfile.ZipFile(path) as archive:
            marks["opened"] = perf_counter()
            for member in archive.infolist():
                if not member.is_dir():
                    with archive.open(member) as stream:
                        rows.append((member.filename, *hash_stream(stream)))
                    marks.setdefault("first_hashed", perf_counter())
    elif mode == "tarfile":
        with tarfile.open(path, "r|*") as archive:
            marks["opened"] = perf_counter()
            for member in archive:
                if member.isfile():
                    stream = archive.extractfile(member)
                    assert stream is not None
                    with stream:
                        rows.append((member.name, *hash_stream(stream)))
                    marks.setdefault("first_hashed", perf_counter())
    else:
        marks["opened"] = perf_counter()
        for member_path in sorted(path.rglob("*")):
            if member_path.is_file():
                with member_path.open("rb") as stream:
                    rows.append(
                        (member_path.relative_to(path).as_posix(), *hash_stream(stream))
                    )
                marks.setdefault("first_hashed", perf_counter())
    return rows


def archivey_projection(
    path: Path, preload: bool, marks: dict[str, float]
) -> Projection:
    with archivey.open_archive(path, streaming=not preload) as archive:
        marks["opened"] = perf_counter()
        if preload:
            archive.members_report().raise_for_failure()
            marks["prelisted"] = perf_counter()
        hashes = {}
        with archive.stream_members() as entries:
            for member, stream in entries:
                if stream is not None:
                    hashes[member.member_id] = hash_stream(stream)
                    marks.setdefault("first_hashed", perf_counter())
        report = archive.members_report_if_available()
        assert report is not None
        report.raise_for_failure()
        return [
            (m.name, *hashes[m.member_id])
            for m in report.members
            if m.is_file and m.is_current
        ]


@contextmanager
def source(path: Path, mode: str, storage: list[int]) -> Iterator[Path | BinaryIO]:
    if mode not in {"pipe", "pipe-staged"}:
        yield path
        return
    with subprocess.Popen(["cat", str(path)], stdout=subprocess.PIPE) as producer:
        assert producer.stdout is not None
        if mode == "pipe":
            yield producer.stdout
        else:
            with tempfile.TemporaryFile() as disk:
                shutil.copyfileobj(producer.stdout, disk, CHUNK)
                storage[0] = disk.tell()
                disk.seek(0)
                yield disk
        if producer.wait() != 0:
            raise RuntimeError("pipe producer failed")


def measure(
    path: Path, mode: str, time_hash: bool = False
) -> dict[str, str | int | float]:
    result: dict[str, str | int | float] = {"mode": mode, "workload": path.name}
    marks: dict[str, float] = {}
    storage = [0]
    source_bytes: dict[int, int] = {}
    from archive_inventory.scan import consume

    nested_spool = 0
    opened = archivey.open_archive
    sha256 = hashlib.sha256
    hash_seconds = 0.0

    class TimedDigest:
        def __init__(self):
            self.digest = sha256()

        def update(self, payload: bytes) -> None:
            nonlocal hash_seconds
            before = perf_counter()
            self.digest.update(payload)
            hash_seconds += perf_counter() - before

        def hexdigest(self) -> str:
            return self.digest.hexdigest()

    def on_read(progress: SourceProgress) -> None:
        if progress.nest_level == 0:
            source_bytes[0] = progress.bytes_read

    def measure_open(*args, **kwargs):
        if kwargs.get("parent") is None:
            kwargs |= {"on_source_read": on_read, "source_read_step": 65536}
        reader = opened(*args, **kwargs)
        marks.setdefault("opened", perf_counter())
        return reader

    def measure_read(stream, state, capture, limit):
        nonlocal nested_spool
        if time_hash:
            with patch("archive_inventory.scan.hashlib.sha256", TimedDigest):
                consume(stream, state, capture, limit)
        else:
            consume(stream, state, capture, limit)
        if capture is not None and state.count > CHUNK:
            nested_spool = max(nested_spool, min(state.count, limit))
        marks.setdefault("first_hashed", perf_counter())

    t0 = perf_counter()
    if mode in {"archivey", "pipe", "pipe-staged", "nested"}:
        with (
            patch("archive_inventory.scan.ay.open_archive", measure_open),
            patch("archive_inventory.scan.consume", measure_read),
            source(path, mode, storage) as inp,
        ):
            data = scan(inp, ScanOptions(max_depth=2 if mode == "nested" else None))
        if data["status"] != "complete":
            raise RuntimeError(
                f"inventory {data['status']}: {data['issues']} {data['diagnostics']}"
            )
        marks["assembled"] = perf_counter()
        with Path("/dev/null").open("w") as output:
            emit(output, data, None)
        serialized = perf_counter()
        rows = [
            (m["name"], m["content"]["bytes_read"] or 0, m["content"]["sha256"] or "")
            for m in data["members"]
            if m["type"] == "file" and m["current"]
        ]
    else:
        if mode in {"projection", "prelist"}:
            with patch("archivey.open_archive", measure_open):
                rows = archivey_projection(path, mode == "prelist", marks)
        else:
            rows = native_projection(path, mode, marks)
        marks["assembled"] = perf_counter()
        with Path("/dev/null").open("w") as output:
            json.dump(rows, output, ensure_ascii=True, indent=2, sort_keys=True)
        serialized = perf_counter()
    end = serialized
    result.update(
        {name + "_ms": round((t - t0) * 1000, 3) for name, t in marks.items()}
    )
    result.update(
        {
            "total_ms": round((end - t0) * 1000, 3),
            "serialization_ms": round((end - marks["assembled"]) * 1000, 3),
            "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "root_staging_bytes": storage[0],
            "largest_disk_spool_bytes": nested_spool,
            "members": len(rows),
            "payload_bytes": sum(row[1] for row in rows),
            "projection_sha256": hashlib.sha256(
                json.dumps(sorted(rows)).encode()
            ).hexdigest(),
        }
    )
    if time_hash:
        result["sha256_update_ms"] = round(hash_seconds * 1000, 3)
    if 0 in source_bytes:
        result["archivey_root_bytes_read"] = source_bytes[0]
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument(
        "mode",
        choices=[
            "archivey",
            "projection",
            "prelist",
            "zipfile",
            "tarfile",
            "raw",
            "pipe",
            "pipe-staged",
            "nested",
        ],
    )
    parser.add_argument(
        "--hash-timing",
        action="store_true",
        help="instrument SHA-256 updates in full scans",
    )
    args = parser.parse_args()
    logging.getLogger("archivey").addHandler(logging.NullHandler())
    try:
        print(
            json.dumps(
                measure(args.path, args.mode, time_hash=args.hash_timing),
                sort_keys=True,
            )
        )
    except RuntimeError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
