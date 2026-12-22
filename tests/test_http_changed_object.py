"""A file replaced on an HTTP server while archivey reads it, told by the answers' ``ETag``
and ``Last-Modified`` (``fsspec-integration`` spec, "A changed remote object")."""

from __future__ import annotations

import io
import os
import re
import threading
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

pytest.importorskip("aiohttp")
fsspec = pytest.importorskip("fsspec")

from archivey import ArchiveFormat, open_archive  # noqa: E402
from archivey.diagnostics import DiagnosticCode  # noqa: E402
from archivey.exceptions import SourceChangedError  # noqa: E402
from archivey.internal._http_range import Validator  # noqa: E402
from archivey.internal.remote import MAX_ADDRESSES, RangeSource, WindowPool  # noqa: E402

SIZE = 400_000
OLD, NEW = os.urandom(SIZE), os.urandom(SIZE)
MON, TUE = "Mon, 07 Dec 2026 00:00:00 GMT", "Tue, 08 Dec 2026 00:00:00 GMT"


class _Server(ThreadingHTTPServer):
    """Serves one file by range, with the headers it is told to send. ``redirects``
    sends each request on to the next address in turn."""

    data = OLD
    headers: dict[str, str]
    # Sent with the answer to a ``HEAD`` alone.
    size_headers: dict[str, str]
    redirects: list[str]
    count = 0


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_HEAD(self) -> None:
        self._answer(body=False)

    def do_GET(self) -> None:
        self._answer(body=True)

    def _answer(self, *, body: bool) -> None:
        server = self.server
        if server.redirects:
            to = server.redirects[server.count % len(server.redirects)]
            server.count += 1
            to = to.format(n=server.count)
            self.send_response(302)
            self.send_header("Location", f"{to}/x?sig={server.count}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = server.data
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
        if match:
            start, end = int(match[1]), min(int(match[2]) + 1, len(data))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end - 1}/{len(data)}")
            data = data[start:end]
        else:
            self.send_response(200)
            self.send_header("Accept-Ranges", "bytes")
        named = server.headers if body else server.headers | server.size_headers
        for name, value in named.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if body:
            self.wfile.write(data)


@pytest.fixture
def servers() -> Iterator[list[_Server]]:
    made = []
    for _ in range(3):
        server = _Server(("127.0.0.1", 0), _Handler)
        server.headers, server.redirects = {}, []
        server.size_headers = {}
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        made.append(server)
    try:
        yield made
    finally:
        for server in made:
            server.shutdown()
            server.server_close()


def _base(server: _Server) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def _source(server: _Server) -> RangeSource:
    return RangeSource.from_open_file(
        fsspec.open(f"{_base(server)}/x"), pool=WindowPool(), max_read_through=0
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"ETag": '"a"'}, {"ETag": '"b"'}),
        ({"Last-Modified": MON}, {"Last-Modified": TUE}),
        ({"ETag": '"a"', "Last-Modified": MON}, {"ETag": '"b"', "Last-Modified": TUE}),
        ({"ETag": '"a"', "Last-Modified": MON}, {"ETag": 'W/"b"'}),
    ],
    ids=["etag", "modified", "both", "one-left"],
)
def test_a_replacement_of_the_same_length_raises(
    servers: list[_Server], before: dict[str, str], after: dict[str, str]
) -> None:
    server = servers[0]
    server.headers = before
    with _source(server) as src:
        assert src.read(10) == OLD[:10]
        server.data, server.headers = NEW, after
        src.seek(300_000)
        with pytest.raises(SourceChangedError, match="another version"):
            src.read(10)
        # Kept: every later read raises it, bytes read before it included.
        src.seek(0)
        with pytest.raises(SourceChangedError):
            src.read(10)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # Servers behind one address that build the ETag from the inode number.
        (
            {"ETag": '"1-a"', "Last-Modified": MON},
            {"ETag": '"2-a"', "Last-Modified": MON},
        ),
        # Apache's tag for a file changed within the last second, then after it.
        ({"ETag": 'W/"a"'}, {"ETag": '"a"'}),
        ({"ETag": '"a"', "Last-Modified": MON}, {}),
        ({"ETag": '"a"'}, {"Last-Modified": MON}),
    ],
    ids=["inode-etag", "weak-then-strong", "none", "nothing-in-common"],
)
def test_an_unchanged_file_reads_through(
    servers: list[_Server], before: dict[str, str], after: dict[str, str]
) -> None:
    server = servers[0]
    server.headers = before
    with _source(server) as src:
        assert src.read(10) == OLD[:10]
        server.headers = after
        src.seek(300_000)
        assert src.read(10) == OLD[300_000:300_010]


def test_mirrors_are_compared_each_with_itself(servers: list[_Server]) -> None:
    """A download address can send each request to another mirror, and each names the
    file's version its own way."""
    front, one, two = servers
    front.redirects = [_base(one), _base(two)]
    one.headers = {"ETag": '"one"', "Last-Modified": MON}
    two.headers = {"ETag": '"two"', "Last-Modified": TUE}
    with _source(front) as src:
        for at in (0, 100_000, 200_000, 300_000):
            src.seek(at)
            assert src.read(10) == OLD[at : at + 10]
        assert len(src._validators) == 2
        two.data, two.headers = NEW, {"ETag": '"new"'}
        with pytest.raises(SourceChangedError):
            for at in (50_000, 150_000):
                src.seek(at)
                src.read(10)


def test_the_addresses_kept_are_bounded(servers: list[_Server]) -> None:
    with _source(servers[0]) as src:
        for i in range(MAX_ADDRESSES + 5):
            src._check_validator(Validator(f"http://h/{i}", '"a"', None))
        assert len(src._validators) == MAX_ADDRESSES


@pytest.mark.parametrize(
    ("headers", "recorded"), [({"ETag": '"a"'}, 0), ({}, 1)], ids=["etag", "none"]
)
def test_only_a_server_that_names_no_version_is_reported(
    servers: list[_Server], headers: dict[str, str], recorded: int
) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", b"hello")
    server = servers[0]
    server.data, server.headers = buf.getvalue(), headers
    with open_archive(fsspec.open(f"{_base(server)}/x.zip")) as reader:
        assert reader.read("a.txt") == b"hello"
        found = [
            d
            for d in reader.diagnostics.retained
            if d.code is DiagnosticCode.SOURCE_CHANGE_UNDETECTABLE
        ]
    assert len(found) == recorded
    if found:
        assert "ETag" in found[0].context.reason


@pytest.mark.parametrize(
    "path", ["", "/t{n}"], ids=["one-target", "new-path-each-time"]
)
def test_a_server_that_redirects_is_reported(servers: list[_Server], path: str) -> None:
    """The next request may land on an address archivey has no version for, where a
    replaced file reads as the first answer from there."""
    front, store = servers[:2]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", b"hello")
    front.redirects = [_base(store) + path]
    store.data, store.headers = buf.getvalue(), {"ETag": '"a"', "Last-Modified": MON}
    with open_archive(fsspec.open(f"{_base(front)}/x.zip")) as reader:
        assert reader.read("a.txt") == b"hello"
        codes = [d.code for d in reader.diagnostics.retained]
    assert codes == [DiagnosticCode.SOURCE_CHANGE_UNDETECTABLE]


def test_a_version_only_in_the_size_answer_is_not_reported(
    servers: list[_Server],
) -> None:
    """A known gap: the advisory is decided from the size answer, before any data
    arrives, and the range answers here name nothing to compare."""
    server = servers[0]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", b"hello")
    server.data, server.size_headers = buf.getvalue(), {"ETag": '"a"'}
    with open_archive(fsspec.open(f"{_base(server)}/x.zip")) as reader:
        assert reader.read("a.txt") == b"hello"
        assert not reader.diagnostics.retained


@pytest.mark.parametrize(
    "name", ["/x.zip", "/a%7Eb.zip", "/a%20b.zip", "/x.zip?k=a%2Fb"]
)
@pytest.mark.parametrize("encoded", [False, True])
def test_an_escape_in_the_url_is_no_redirect(
    servers: list[_Server], name: str, encoded: bool
) -> None:
    """The address is compared as the request sends it, which ``encoded=True`` leaves
    as given."""
    server = servers[0]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", b"hello")
    server.data = buf.getvalue()
    server.headers = {"ETag": '"a"', "Last-Modified": MON}
    file = fsspec.open(_base(server) + name, encoded=encoded)
    with open_archive(file, format=ArchiveFormat.ZIP) as reader:
        assert reader.read("a.txt") == b"hello"
        assert not reader.diagnostics.retained
