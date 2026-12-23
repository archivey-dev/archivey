"""The remote benchmark's planner cases over real HTTP range requests.

Run::

    uv run --extra all python -m benchmarks.remote_http

``benchmarks/remote.py`` counts what archivey's fetch planner asks an in-process file
system for. Over HTTP the planner does not go through ``cat_file``: archivey sends its
own range requests on fsspec's ``HTTPFileSystem`` session. This runs the same cases that
way, against an HTTP server on this machine, and compares the ranges the server was
asked for with the ranges the planner asks ``cat_file`` for. They must be the same: a
split, repeated or widened range, or a GET of the whole file, would show up only here.

Only the planner mode is compared. In the other two archivey reads through a file the
caller opened, so the requests are fsspec's choice.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import threading
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import fsspec

from benchmarks.remote import (
    MULTI_STREAM_FORMATS,
    MULTI_STREAM_OPERATIONS,
    OPERATIONS,
    PLANNER_MODE,
    REMOTE_SCALES,
    UNGATED_OPERATIONS,
    CountingFileSystem,
    fixture_paths,
    run_operation,
)

Requests = list[tuple[int, int]]


class RangeServer(ThreadingHTTPServer):
    """Serves the files of one directory by byte range, and records each GET."""

    daemon_threads = True

    def __init__(self, root: Path) -> None:
        super().__init__(("127.0.0.1", 0), _RangeHandler)
        self.files = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
        self.gets: Requests = []
        self.whole_file_gets = 0
        self.lock = threading.Lock()

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.server_port}/{name}"

    def take_requests(self) -> tuple[Requests, int]:
        """The ranges asked for and the number of GETs with no range, since the last
        call."""
        with self.lock:
            taken = self.gets, self.whole_file_gets
            self.gets, self.whole_file_gets = [], 0
            return taken


class _RangeHandler(BaseHTTPRequestHandler):
    server: RangeServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_HEAD(self) -> None:
        self._answer(send_body=False)

    def do_GET(self) -> None:
        self._answer(send_body=True)

    def _answer(self, *, send_body: bool) -> None:
        data = self.server.files.get(self.path.lstrip("/"))
        if data is None:
            self.send_error(404)
            return
        header = self.headers.get("Range")
        start, end = 0, len(data)
        if header is not None:
            first, _, last = header.removeprefix("bytes=").partition("-")
            start = int(first)
            end = min(int(last) + 1, end) if last else end
        if send_body:
            with self.server.lock:
                if header is None:
                    self.server.whole_file_gets += 1
                else:
                    self.server.gets.append((start, end))
        self.send_response(200 if header is None else 206)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start))
        if header is not None:
            self.send_header("Content-Range", f"bytes {start}-{end - 1}/{len(data)}")
        self.end_headers()
        if send_body:
            self.wfile.write(data[start:end])


@contextmanager
def range_server(root: Path) -> Iterator[RangeServer]:
    server = RangeServer(root)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def compare_cases(
    scale: str = "ci", *, formats: Collection[str] | None = None
) -> tuple[int, list[str]]:
    """How many cases ran, and a line for each whose HTTP requests differ from the
    planner's. ``formats`` keeps to those; ``None`` runs all.

    The order is compared too, so ``threads``, whose order changes from run to run, is
    left out.
    """
    ran = 0
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="archivey-remote-http-") as work_dir:
        work = Path(work_dir)
        fixtures = work / "fixtures"
        fixtures.mkdir()
        paths = fixture_paths(fixtures, scale)
        with range_server(fixtures) as server:
            for fmt, path in paths.items():
                if formats is not None and fmt not in formats:
                    continue
                for operation in OPERATIONS:
                    if operation in UNGATED_OPERATIONS or (
                        operation in MULTI_STREAM_OPERATIONS
                        and fmt not in MULTI_STREAM_FORMATS
                    ):
                        continue
                    ran += 1
                    counting = CountingFileSystem()
                    run_operation(counting, str(path), operation, PLANNER_MODE, work)
                    planned = [(start, end) for _, start, end in counting.log.ranges]
                    http = fsspec.filesystem("http", skip_instance_cache=True)
                    server.take_requests()
                    run_operation(
                        http, server.url(path.name), operation, PLANNER_MODE, work
                    )
                    asked, whole = server.take_requests()
                    if whole:
                        failures.append(f"{fmt}_{operation}: {whole} whole-file GETs")
                    if asked != planned:
                        failures.append(
                            f"{fmt}_{operation}: the server was asked for "
                            f"{len(asked)} ranges {asked[:5]}, the planner asked for "
                            f"{len(planned)} {planned[:5]}"
                        )
    return ran, failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scale", default="ci", choices=sorted(REMOTE_SCALES))
    args = parser.parse_args(argv)
    ran, failures = compare_cases(scale=args.scale)
    for failure in failures:
        print(f"FAIL {failure}", file=sys.stderr)
    print(f"{ran} cases, {len(failures)} differences from the planner's requests")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
