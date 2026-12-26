"""An object replaced on S3 or Google Cloud Storage while archivey reads it, told by the
store's ETag or generation (``dev-docs/topics/remote-archives.md``).

``s3fs`` and ``gcsfs`` are not dev dependencies (``s3fs`` pins one ``fsspec`` release),
so most tests here run on stand-ins with the few members archivey calls. The
``_real_`` tests drive the installed libraries against a server on this machine:
``uv run --with s3fs --with gcsfs pytest tests/test_store_changed_object.py``.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import threading
import types
import urllib.parse
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

fsspec = pytest.importorskip("fsspec")

from fsspec.asyn import AsyncFileSystem, sync_wrapper  # noqa: E402
from fsspec.core import OpenFile  # noqa: E402

from archivey import ArchiveFormat, open_archive  # noqa: E402
from archivey.diagnostics import DiagnosticCode  # noqa: E402
from archivey.exceptions import SourceChangedError  # noqa: E402
from archivey.internal.remote import RangeSource, WindowPool  # noqa: E402

SIZE = 400_000
OLD, NEW = os.urandom(SIZE), os.urandom(SIZE)
PATH = "bucket/a dir/x.zip"


class _Object:
    """One object of a store: its bytes, and the generation each write raises."""

    def __init__(self, data: bytes) -> None:
        self.data: bytes | None = data
        self.generation = 1700000000000001
        self.requests: list[str] = []

    def replace(self, data: bytes | None) -> None:
        self.data = data
        self.generation += 1

    @property
    def etag(self) -> str:
        assert self.data is not None
        return f'"{hashlib.md5(self.data, usedforsecurity=False).hexdigest()}"'


class _Body:
    def __init__(self, data: bytes) -> None:
        self.data, self.closed = data, False

    async def read(self) -> bytes:
        return self.data

    def close(self) -> None:
        self.closed = True


class _FakeS3(AsyncFileSystem):
    """The members of ``s3fs.S3FileSystem`` archivey calls."""

    protocol = ("s3", "s3a")
    cachable = False
    retries = 5
    etags = True

    def __init__(self, stored: _Object, **_: Any) -> None:
        super().__init__()  # fsspec's own config may add keywords
        self.stored = stored
        self.req_kw: dict[str, Any] = {"RequestPayer": "requester"}
        self.bodies: list[_Body] = []
        self.listed: dict[str, Any] | None = None

    def split_path(self, path: str) -> tuple[str, str, str | None]:
        bucket, _, key = path.partition("/")
        return bucket, key, None

    async def _info(self, path: str, refresh: bool = False, **_: Any) -> dict[str, Any]:
        if self.listed is not None and not refresh:
            return self.listed
        self.stored.requests.append("head")
        data = self.stored.data
        if data is None:
            raise FileNotFoundError(path)
        etag = self.stored.etag if self.etags else ""
        return {"name": path, "size": len(data), "type": "file", "ETag": etag}

    async def _call_s3(self, method: str, *akw: Any, **kw: Any) -> dict[str, Any]:
        assert method == "get_object"
        sent = {k: v for d in (*akw, kw) for k, v in d.items()}
        assert sent["RequestPayer"] == "requester"
        assert (sent["Bucket"], sent["Key"]) == ("bucket", "a dir/x.zip")
        self.stored.requests.append("get")
        data = self.stored.data
        if data is None:
            raise FileNotFoundError(sent["Key"])
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", sent["Range"])
        assert match is not None
        if int(match[1]) >= len(data):
            raise OSError(22, "The requested range is not satisfiable")
        self.bodies.append(_Body(data[int(match[1]) : int(match[2]) + 1]))
        return {"ETag": self.stored.etag, "Body": self.bodies[-1]}

    async def _cat_file(
        self, path: str, start: int | None = None, end: int | None = None, **_: Any
    ) -> bytes:
        self.stored.requests.append("cat")
        assert self.stored.data is not None
        return self.stored.data[start:end]


async def _error_wrapper(func: Any, *, retries: int) -> Any:
    return await func()


class _FakeGCS(AsyncFileSystem):
    """The members of ``gcsfs.GCSFileSystem`` archivey calls."""

    protocol = ("gs", "gcs")
    cachable = False
    metadata_allowed = True

    def __init__(self, stored: _Object, **_: Any) -> None:
        super().__init__()  # fsspec's own config may add keywords
        self.stored = stored
        self.listed: dict[str, Any] | None = None

    def split_path(self, path: str) -> tuple[str, str, str | None]:
        bucket, _, key = path.partition("/")
        return bucket, key, None

    def url(self, path: str, generation: str | None = None) -> str:
        return path

    def _described(self) -> dict[str, Any]:
        self.stored.requests.append("head")
        if self.stored.data is None:
            raise FileNotFoundError("b/bucket/o/a%20dir%2Fx.zip")
        return {
            "size": str(len(self.stored.data)),
            "generation": str(self.stored.generation),
        }

    async def _call(self, method: str, path: str, *args: str, **kw: Any) -> Any:
        assert (method, path, args) == ("GET", "b/{}/o/{}", ("bucket", "a dir/x.zip"))
        assert kw == {"json_out": True, "generation": None}
        if not self.metadata_allowed:
            raise OSError("Forbidden: b/bucket/o/x")
        return self._described()

    call = sync_wrapper(_call)

    async def _info(self, path: str, **_: Any) -> dict[str, Any]:
        if self.listed is not None:
            return self.listed
        found = self._described()
        return found | {"size": int(found["size"]), "name": path}

    async def _cat_file(
        self,
        path: str,
        start: int | None = None,
        end: int | None = None,
        generation: str | None = None,
        **_: Any,
    ) -> bytes:
        self.stored.requests.append("cat")
        current = str(self.stored.generation)
        if self.stored.data is None or generation not in (None, current):
            raise FileNotFoundError(path)
        return self.stored.data[start:end]


class _OldGCS(_FakeGCS):
    """gcsfs before it could read one generation: ``cat_file`` ignores the name."""

    def url(self, path: str) -> str:  # type: ignore[override]  # ty: ignore[invalid-method-override]
        return path

    async def _cat_file(self, path: str, start=None, end=None, **_: Any) -> bytes:
        return await super()._cat_file(path, start, end)


@pytest.fixture(autouse=True)
def _stand_ins(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if "_real_" in request.node.name:
        return
    s3: Any = types.ModuleType("s3fs.core")
    s3.S3FileSystem, s3._error_wrapper = _FakeS3, _error_wrapper
    gcs: Any = types.ModuleType("gcsfs.core")
    gcs.GCSFileSystem = _FakeGCS
    monkeypatch.setitem(sys.modules, "s3fs.core", s3)
    monkeypatch.setitem(sys.modules, "gcsfs.core", gcs)


def _source(fs: Any) -> RangeSource:
    return RangeSource.from_open_file(
        OpenFile(fs, PATH), pool=WindowPool(), max_read_through=0
    )


STORES = pytest.mark.parametrize("make", [_FakeS3, _FakeGCS], ids=["s3", "gcs"])


@STORES
@pytest.mark.parametrize(
    "new",
    [NEW, NEW + b"longer", NEW[:1000], None],
    ids=["same-length", "longer", "shorter", "deleted"],
)
def test_a_replaced_object_raises(make: Any, new: bytes | None) -> None:
    stored = _Object(OLD)
    with _source(make(stored)) as src:
        assert src.names_versions
        assert src.read(10) == OLD[:10]
        stored.replace(new)
        src.seek(300_000)
        with pytest.raises(SourceChangedError):
            src.read(10)
        # Kept: every later read raises it, bytes read before it included.
        src.seek(0)
        with pytest.raises(SourceChangedError):
            src.read(10)


@pytest.mark.parametrize("reachable", [True, False], ids=["up", "down"])
def test_an_s3_error_on_an_unchanged_object_is_not_a_change(
    monkeypatch: pytest.MonkeyPatch, reachable: bool
) -> None:
    fs = _FakeS3(_Object(OLD))
    with _source(fs) as src:

        async def refuse(*_: Any, **__: Any) -> Any:
            raise PermissionError("Access Denied")

        monkeypatch.setattr(fs, "_call_s3", refuse)
        if not reachable:
            monkeypatch.setattr(fs, "_info", refuse)
        with pytest.raises(PermissionError, match="Access Denied"):
            src.read(10)
        assert src.change is None


@STORES
def test_an_unchanged_object_costs_no_more_requests(make: Any) -> None:
    stored = _Object(OLD)
    with _source(make(stored)) as src:
        src.seek(100)
        assert src.read(1000) == OLD[100:1100]
    assert len(stored.requests) == 2


@STORES
def test_the_version_is_the_current_one_not_the_listed_one(make: Any) -> None:
    """fsspec keeps folder listings: an object replaced since the listing, and not
    since the open, reads as it is now."""
    stored = _Object(OLD)
    fs = make(stored)
    fs.listed = fs.info(PATH)
    stored.replace(NEW + b"longer")
    with _source(fs) as src:
        assert src.readall() == NEW + b"longer"


def test_a_replaced_s3_object_is_not_downloaded() -> None:
    stored = _Object(OLD)
    fs = _FakeS3(stored)
    with _source(fs) as src:
        stored.replace(NEW)
        fs.bodies.clear()
        with pytest.raises(SourceChangedError, match="another version"):
            src.read(10)
        assert fs.bodies[0].closed
        assert src.bytes_fetched == 0


def test_gcs_object_metadata_may_be_forbidden() -> None:
    """The caller may be allowed to list and read, not to get one object's metadata:
    gcsfs's own ``info`` knows the way round."""
    fs = _FakeGCS(_Object(OLD))
    fs.metadata_allowed = False
    with _source(fs) as src:
        # The answer may be an old listing's, so its version is not relied on.
        assert not src.names_versions
        assert src.readall() == OLD


def _without_etags() -> Any:
    fs = _FakeS3(_Object(OLD))
    fs.etags = False
    return fs


@pytest.mark.parametrize(
    "make", [_without_etags, lambda: _OldGCS(_Object(OLD))], ids=["s3", "gcs"]
)
def test_a_store_that_names_no_version_reads_as_before(make: Any) -> None:
    fs = make()
    with _source(fs) as src:
        assert not src.names_versions
        assert src.read(10) == OLD[:10]
        fs.stored.replace(NEW)
        src.seek(300_000)
        assert src.read(10) == NEW[300_000:300_010]


@STORES
def test_the_open_records_nothing_when_a_change_would_be_seen(make: Any) -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("a.txt", b"hello")
    fs = make(_Object(out.getvalue()))
    with open_archive(OpenFile(fs, PATH)) as reader:
        assert reader.read("a.txt") == b"hello"
        assert (
            DiagnosticCode.SOURCE_CHANGE_UNDETECTABLE not in reader.diagnostics.counts
        )
        assert reader.format is ArchiveFormat.ZIP


# --- the libraries themselves, against a server on this machine --------------------------


class _Server(ThreadingHTTPServer):
    stored: _Object


class _Handler(BaseHTTPRequestHandler):
    """The few answers of S3 (path-style) and of the GCS JSON API a read needs."""

    server: _Server
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_HEAD(self) -> None:
        self._answer()

    def do_GET(self) -> None:
        self._answer()

    def _send(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)

    def _answer(self) -> None:
        stored = self.server.stored
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        wanted = query.get("generation", [str(stored.generation)])[0]
        if (
            stored.data is None
            or wanted != str(stored.generation)
            or not urllib.parse.unquote(url.path).endswith("x.zip")
        ):
            self._send(404, b"", {})
            return
        if "/b/" in url.path and "alt" not in query:
            described = {
                "name": "a dir/x.zip",
                "bucket": "bucket",
                "size": str(len(stored.data)),
                "generation": str(stored.generation),
            }
            self._send(200, json.dumps(described).encode(), {})
            return
        headers = {
            "ETag": stored.etag,
            "Last-Modified": "Mon, 07 Dec 2026 00:00:00 GMT",
        }
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
        if match is None:
            self._send(200, stored.data, headers)
            return
        start, end = int(match[1]), min(int(match[2]) + 1, len(stored.data))
        if start >= len(stored.data):
            error = b"<Error><Code>InvalidRange</Code><Message>The requested range is not satisfiable</Message></Error>"  # noqa: E501
            self._send(416, error, {"Content-Range": f"bytes */{len(stored.data)}"})
            return
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{len(stored.data)}"
        self._send(206, stored.data[start:end], headers)


@pytest.fixture
def server() -> Iterator[_Server]:
    made = _Server(("127.0.0.1", 0), _Handler)
    made.stored = _Object(OLD)
    threading.Thread(target=made.serve_forever, args=(0.02,), daemon=True).start()
    try:
        yield made
    finally:
        made.shutdown()
        made.server_close()


@pytest.mark.parametrize("store", ["s3fs", "gcsfs"])
@pytest.mark.parametrize(
    "new", [NEW, NEW[:1000], None], ids=["same-length", "shorter", "deleted"]
)
def test_real_library_sees_a_replacement(
    server: _Server, store: str, new: bytes | None
) -> None:
    # Older gcsfs releases cannot read one generation.
    library = pytest.importorskip(store, "2026.7" if store == "gcsfs" else None)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    if store == "s3fs":
        fs = library.S3FileSystem(
            key="k", secret="s", endpoint_url=url, skip_instance_cache=True
        )
    else:
        fs = library.GCSFileSystem(
            token="anon", endpoint_url=url, skip_instance_cache=True
        )
    with _source(fs) as src:
        assert src.names_versions
        assert src.read(10) == OLD[:10]
        src.seek(200_000)
        assert src.read(100_000) == OLD[200_000:300_000]
        server.stored.replace(new)
        src.seek(300_000)
        with pytest.raises(SourceChangedError):
            src.read(10)
