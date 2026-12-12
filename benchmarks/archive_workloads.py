"""Measure the same archive on two revisions, using public calls.

    PYTHONPATH=src python benchmarks/archive_workloads.py dataset.zip --member data.csv

Use a local archive you know and a file name unique within it. Alternate
revisions on the same machine with the same input. Each sample opens a new
reader, including detection, and closes it. The OS can cache the file. The
peak covers Python allocations in a separate listing, not total RAM. The
hash pass reads every file in archive order and prints a fingerprint of the
sequence of file digests so two runs can be compared without sharing names.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import statistics
import time
import tracemalloc
from collections.abc import Callable
from pathlib import Path

from archivey import open_archive


def _listing(path: Path) -> int:
    with open_archive(path) as reader:
        return len(reader.members())


def _hash_files(path: Path) -> str:
    inventory = hashlib.sha256()
    with open_archive(path) as reader:
        for member, stream in reader.stream_members():
            if not member.is_file:
                continue
            if stream is None:
                raise ValueError("Expected a file with a readable stream")
            digest = hashlib.sha256()
            while chunk := stream.read(65536):
                digest.update(chunk)
            inventory.update(digest.digest())
    return inventory.hexdigest()


def _read_one(path: Path, name: str) -> str:
    with open_archive(path) as reader:
        return hashlib.sha256(reader.read(name)).hexdigest()


def _measure(label: str, run: Callable[[], int | str], repeat: int) -> None:
    expected = run()
    times = []
    for _ in range(repeat):
        gc.collect()
        start = time.perf_counter()
        result = run()
        times.append(time.perf_counter() - start)
        if result != expected:
            raise ValueError(f"{label} returned different results across runs")
    print(f"{label:10} {statistics.median(times) * 1000:9.2f} ms  {expected}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--member", help="also read this file into memory by name")
    parser.add_argument("--repeat", type=int, default=5)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    path = args.archive
    _measure("list", lambda: _listing(path), args.repeat)
    if args.member is not None:
        _measure("read one", lambda: _read_one(path, args.member), args.repeat)
    _measure("hash files", lambda: _hash_files(path), args.repeat)
    gc.collect()
    tracemalloc.start()
    try:
        _listing(path)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    print(f"list peak  {peak / (1024 * 1024):9.2f} MiB")


if __name__ == "__main__":
    main()
