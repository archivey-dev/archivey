"""Reproducible performance benchmark suite for archive-inventory vs stdlib baselines."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
import time
import tracemalloc
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path

import archivey

from archive_inventory.scanner import ScanOptions, scan_archive


@dataclass
class BenchResult:
    workload: str
    method: str
    entries: int
    total_bytes: int
    open_ms: float
    scan_ms: float
    hash_ms: float
    json_ms: float
    peak_mem_mib: float
    throughput_mib_s: float


class _NonSeekable(io.RawIOBase):
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def readinto(self, b: bytearray | memoryview) -> int:  # type: ignore[override]
        data = self._buf.read(len(b))
        n = len(data)
        b[:n] = data
        return n


def _bench_archive_inventory(
    workload: str,
    method: str,
    source: Path | bytes,
    *,
    options: ScanOptions | None = None,
) -> BenchResult:
    tracemalloc.start()
    t0 = time.perf_counter()
    src = _NonSeekable(source) if isinstance(source, bytes) else source
    inv = scan_archive(src, options=options)
    t_scan = (time.perf_counter() - t0) * 1000.0

    t_j0 = time.perf_counter()
    _ = inv.to_json()
    t_json = (time.perf_counter() - t_j0) * 1000.0

    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    total_bytes = inv.summary.total_observed_bytes
    mb_s = (total_bytes / (1024 * 1024)) / max(t_scan / 1000.0, 1e-6)
    return BenchResult(
        workload=workload,
        method=method,
        entries=inv.summary.total_entries,
        total_bytes=total_bytes,
        open_ms=0.0,
        scan_ms=round(t_scan, 2),
        hash_ms=0.0,
        json_ms=round(t_json, 2),
        peak_mem_mib=round(peak / (1024 * 1024), 2),
        throughput_mib_s=round(mb_s, 2),
    )


def _bench_archivey_raw_stream(
    workload: str,
    method: str,
    path: Path,
    *,
    use_random_open: bool = False,
) -> BenchResult:
    """Measure raw Archivey traversal + hashing separated from archive-inventory schema."""
    tracemalloc.start()
    t0 = time.perf_counter()
    with archivey.open_archive(path) as reader:
        t_open = (time.perf_counter() - t0) * 1000.0
        entries = 0
        total_bytes = 0
        hash_time = 0.0
        if use_random_open:
            for m in reader.members():
                entries += 1
                if not m.is_file:
                    continue
                h = hashlib.sha256()
                with reader.open(m) as s:
                    while True:
                        chunk = s.read(65536)
                        if not chunk:
                            break
                        th0 = time.perf_counter()
                        h.update(chunk)
                        hash_time += time.perf_counter() - th0
                        total_bytes += len(chunk)
                _ = h.hexdigest()
        else:
            with reader.stream_members() as mp:
                for m, s in mp:
                    entries += 1
                    if not m.is_file or s is None:
                        continue
                    h = hashlib.sha256()
                    while True:
                        chunk = s.read(65536)
                        if not chunk:
                            break
                        th0 = time.perf_counter()
                        h.update(chunk)
                        hash_time += time.perf_counter() - th0
                        total_bytes += len(chunk)
                    _ = h.hexdigest()
    t_total = (time.perf_counter() - t0) * 1000.0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    mb_s = (total_bytes / (1024 * 1024)) / max(t_total / 1000.0, 1e-6)
    return BenchResult(
        workload=workload,
        method=method,
        entries=entries,
        total_bytes=total_bytes,
        open_ms=round(t_open, 2),
        scan_ms=round(t_total, 2),
        hash_ms=round(hash_time * 1000.0, 2),
        json_ms=0.0,
        peak_mem_mib=round(peak / (1024 * 1024), 2),
        throughput_mib_s=round(mb_s, 2),
    )


def _bench_stdlib_zip(workload: str, path: Path) -> BenchResult:
    tracemalloc.start()
    t0 = time.perf_counter()
    with zipfile.ZipFile(path, "r") as zf:
        t_open = (time.perf_counter() - t0) * 1000.0
        entries = 0
        total_bytes = 0
        hash_time = 0.0
        for info in zf.infolist():
            entries += 1
            if info.is_dir():
                continue
            h = hashlib.sha256()
            with zf.open(info, "r") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    th0 = time.perf_counter()
                    h.update(chunk)
                    hash_time += time.perf_counter() - th0
                    total_bytes += len(chunk)
            _ = h.hexdigest()
    t_total = (time.perf_counter() - t0) * 1000.0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    mb_s = (total_bytes / (1024 * 1024)) / max(t_total / 1000.0, 1e-6)
    return BenchResult(
        workload=workload,
        method="stdlib zipfile",
        entries=entries,
        total_bytes=total_bytes,
        open_ms=round(t_open, 2),
        scan_ms=round(t_total, 2),
        hash_ms=round(hash_time * 1000.0, 2),
        json_ms=0.0,
        peak_mem_mib=round(peak / (1024 * 1024), 2),
        throughput_mib_s=round(mb_s, 2),
    )


def _bench_stdlib_tar(workload: str, path: Path) -> BenchResult:
    tracemalloc.start()
    t0 = time.perf_counter()
    with tarfile.open(path, "r:gz") as tf:
        t_open = (time.perf_counter() - t0) * 1000.0
        entries = 0
        total_bytes = 0
        hash_time = 0.0
        for member in tf:
            entries += 1
            if not member.isfile():
                continue
            f = tf.extractfile(member)
            if f is None:
                continue
            h = hashlib.sha256()
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                th0 = time.perf_counter()
                h.update(chunk)
                hash_time += time.perf_counter() - th0
                total_bytes += len(chunk)
            _ = h.hexdigest()
    t_total = (time.perf_counter() - t0) * 1000.0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    mb_s = (total_bytes / (1024 * 1024)) / max(t_total / 1000.0, 1e-6)
    return BenchResult(
        workload=workload,
        method="stdlib tarfile",
        entries=entries,
        total_bytes=total_bytes,
        open_ms=round(t_open, 2),
        scan_ms=round(t_total, 2),
        hash_ms=round(hash_time * 1000.0, 2),
        json_ms=0.0,
        peak_mem_mib=round(peak / (1024 * 1024), 2),
        throughput_mib_s=round(mb_s, 2),
    )


def run_benchmarks() -> list[BenchResult]:
    results: list[BenchResult] = []
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        # 1. 100 files (ordinary archive)
        z100 = root / "100.zip"
        t100 = root / "100.tar.gz"
        with zipfile.ZipFile(z100, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for i in range(100):
                zf.writestr(f"pkg/file_{i:03d}.txt", f"ordinary file {i}\n".encode() * 64)
        with tarfile.open(t100, "w:gz") as tf:
            for i in range(100):
                data = f"ordinary file {i}\n".encode() * 64
                ti = tarfile.TarInfo(f"pkg/file_{i:03d}.txt")
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))

        results.append(_bench_stdlib_zip("100_files_zip", z100))
        results.append(_bench_archivey_raw_stream("100_files_zip", "archivey stream_members", z100))
        results.append(_bench_archive_inventory("100_files_zip", "archive-inventory", z100))

        results.append(_bench_stdlib_tar("100_files_tar_gz", t100))
        results.append(_bench_archivey_raw_stream("100_files_tar_gz", "archivey stream_members", t100))
        results.append(_bench_archive_inventory("100_files_tar_gz", "archive-inventory", t100))

        # 2. 10,000 small files (source tree / package collection)
        z10k = root / "10k.zip"
        t10k = root / "10k.tar.gz"
        small_payload = b"x = 42\n" * 64  # 448 bytes each (~4.3 MiB total)
        with zipfile.ZipFile(z10k, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for i in range(10_000):
                zf.writestr(f"src/d{i // 100:03d}/f{i:05d}.py", small_payload)
        with tarfile.open(t10k, "w:gz") as tf:
            for i in range(10_000):
                ti = tarfile.TarInfo(f"src/d{i // 100:03d}/f{i:05d}.py")
                ti.size = len(small_payload)
                tf.addfile(ti, io.BytesIO(small_payload))

        results.append(_bench_stdlib_zip("10k_small_zip", z10k))
        results.append(_bench_archivey_raw_stream("10k_small_zip", "archivey stream_members", z10k))
        results.append(_bench_archivey_raw_stream("10k_small_zip", "archivey open() loop", z10k, use_random_open=True))
        results.append(_bench_archive_inventory("10k_small_zip", "archive-inventory", z10k))

        results.append(_bench_stdlib_tar("10k_small_tar_gz", t10k))
        results.append(_bench_archivey_raw_stream("10k_small_tar_gz", "archivey stream_members", t10k))
        results.append(_bench_archive_inventory("10k_small_tar_gz", "archive-inventory", t10k))

        # 3. Several large files (4 x 16 MiB = 64 MiB)
        z_large = root / "large.zip"
        t_large = root / "large.tar.gz"
        chunk_1m = (b"0123456789abcdef" * 65536)  # 1 MiB
        large_blob = chunk_1m * 16  # 16 MiB
        with zipfile.ZipFile(z_large, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for i in range(4):
                zf.writestr(f"blob_{i}.bin", large_blob)
        with tarfile.open(t_large, "w:gz") as tf:
            for i in range(4):
                ti = tarfile.TarInfo(f"blob_{i}.bin")
                ti.size = len(large_blob)
                tf.addfile(ti, io.BytesIO(large_blob))

        # Direct hashing baseline for 64 MiB
        t0 = time.perf_counter()
        for _ in range(4):
            h = hashlib.sha256()
            mv = memoryview(large_blob)
            for off in range(0, len(large_blob), 65536):
                h.update(mv[off : off + 65536])
            _ = h.hexdigest()
        t_dir = (time.perf_counter() - t0) * 1000.0
        results.append(
            BenchResult(
                workload="64MiB_large_baseline",
                method="direct sha256 (in-memory)",
                entries=4,
                total_bytes=len(large_blob) * 4,
                open_ms=0.0,
                scan_ms=round(t_dir, 2),
                hash_ms=round(t_dir, 2),
                json_ms=0.0,
                peak_mem_mib=0.0,
                throughput_mib_s=round(64.0 / max(t_dir / 1000.0, 1e-6), 2),
            )
        )

        results.append(_bench_stdlib_zip("64MiB_large_zip", z_large))
        results.append(_bench_archivey_raw_stream("64MiB_large_zip", "archivey stream_members", z_large))
        results.append(_bench_archive_inventory("64MiB_large_zip", "archive-inventory", z_large))

        results.append(_bench_stdlib_tar("64MiB_large_tar_gz", t_large))
        results.append(_bench_archivey_raw_stream("64MiB_large_tar_gz", "archivey stream_members", t_large))
        results.append(_bench_archive_inventory("64MiB_large_tar_gz", "archive-inventory", t_large))

        # 4. Solid 7z (500 files) — compare stream_members() vs naive open() loop!
        s7_dir = root / "s7_src"
        s7_dir.mkdir()
        for i in range(500):
            (s7_dir / f"f{i:04d}.txt").write_bytes(f"solid content {i}\n".encode() * 128)
        s7_path = root / "solid500.7z"
        subprocess.run(["7z", "a", "-ms=on", str(s7_path), "."], cwd=s7_dir, check=True, capture_output=True)

        results.append(_bench_archivey_raw_stream("solid_7z_500", "archivey stream_members", s7_path))
        results.append(_bench_archivey_raw_stream("solid_7z_500", "archivey open() loop", s7_path, use_random_open=True))
        results.append(_bench_archive_inventory("solid_7z_500", "archive-inventory", s7_path))

        # 5. ZIP delivered through a pipe (1,000 files)
        z_pipe = root / "pipe1k.zip"
        with zipfile.ZipFile(z_pipe, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for i in range(1000):
                zf.writestr(f"p/f{i:04d}.txt", small_payload)
        z_pipe_bytes = z_pipe.read_bytes()
        results.append(_bench_archive_inventory("1k_zip_seekable_vs_pipe", "archive-inventory (seekable)", z_pipe))
        results.append(_bench_archive_inventory("1k_zip_seekable_vs_pipe", "archive-inventory (pipe)", z_pipe_bytes))

        # 6. Nested archive collection (outer ZIP with 10 inner TAR.GZ archives of 50 files each)
        outer_nested = root / "nested10x50.zip"
        with zipfile.ZipFile(outer_nested, "w", compression=zipfile.ZIP_STORED) as zf:
            for k in range(10):
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                    for j in range(50):
                        ti = tarfile.TarInfo(f"pkg_{k}/f{j:03d}.txt")
                        ti.size = len(small_payload)
                        tf.addfile(ti, io.BytesIO(small_payload))
                zf.writestr(f"archives/batch_{k}.tar.gz", buf.getvalue())
        results.append(_bench_archive_inventory("nested_10x50", "archive-inventory (non-recursive)", outer_nested))
        results.append(
            _bench_archive_inventory(
                "nested_10x50",
                "archive-inventory (recursive)",
                outer_nested,
                options=ScanOptions(recursive=True, max_depth=2),
            )
        )

    return results


if __name__ == "__main__":
    res = run_benchmarks()
    print(f"{'Workload':<25} {'Method':<32} {'Scan ms':>9} {'Hash ms':>8} {'JSON ms':>8} {'Peak MiB':>9} {'MiB/s':>8}")
    print("-" * 105)
    for r in res:
        print(
            f"{r.workload:<25} {r.method:<32} {r.scan_ms:>9.1f} {r.hash_ms:>8.1f} "
            f"{r.json_ms:>8.1f} {r.peak_mem_mib:>9.2f} {r.throughput_mib_s:>8.1f}"
        )
    print("\nJSON_RESULTS_START")
    print(json.dumps([asdict(r) for r in res], indent=2))
