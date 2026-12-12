import gzip
import hashlib
import io
import os
import stat
import struct
import tarfile
import warnings
import zipfile
from pathlib import Path

import pytest

from archive_inventory.compare import compare
from archive_inventory.scan import ScanOptions, scan


class Pipe(io.BytesIO):
    def seekable(self) -> bool:
        return False

    def seek(self, *args: int) -> int:
        raise io.UnsupportedOperation("pipe")

    def tell(self) -> int:
        raise io.UnsupportedOperation("pipe")


def zip_bytes(items: list[tuple[str | zipfile.ZipInfo, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in items:
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", message="Duplicate name:")
                archive.writestr(name, payload)
    return buffer.getvalue()


def tar_bytes(items: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, payload in items:
            item = tarfile.TarInfo(name)
            item.size = len(payload)
            tar.addfile(item, io.BytesIO(payload))
    return buffer.getvalue()


def reverse_zip_directory(raw: bytes) -> bytes:
    end = len(raw) - 22
    offset = struct.unpack_from("<I", raw, end + 16)[0]
    entries = []
    pos = offset
    while pos < end:
        length = 46 + sum(struct.unpack_from("<HHH", raw, pos + 28))
        entries.append(raw[pos : pos + length])
        pos += length
    assert pos == end
    return raw[:offset] + b"".join(reversed(entries)) + raw[end:]


@pytest.mark.parametrize("source", [io.BytesIO, Pipe])
def test_zip_duplicate_directory_order(source: type[io.BytesIO]) -> None:
    raw = zip_bytes([("a", b"physical first"), ("b", b""), ("a", b"physical last")])
    inv = scan(source(reverse_zip_directory(raw)))
    assert inv["status"] == "complete"
    assert [m["name"] for m in inv["members"]] == ["a", "b", "a"]
    assert [m["current"] for m in inv["members"]] == [True, True, False]
    assert [m["content"]["sha256"] for m in inv["members"]] == [
        hashlib.sha256(data).hexdigest()
        for data in (b"physical first", b"", b"physical last")
    ]


def test_pipe_late_link_and_directory() -> None:
    sym = zipfile.ZipInfo("shortcut")
    sym.create_system = 3
    sym.external_attr = (stat.S_IFLNK | 0o777) << 16
    directory = zipfile.ZipInfo("unslashed")
    directory.create_system = 3
    directory.external_attr = (stat.S_IFDIR | 0o750) << 16
    raw = zip_bytes([(sym, b"file"), (directory, b""), ("file", b"hello")])
    a, b = scan(io.BytesIO(raw)), scan(Pipe(raw))
    for inv in (a, b):
        assert inv["status"] == "complete"
        link, folder, file = inv["members"]
        assert (
            link["type"],
            link["metadata"]["link_target"],
            link["content"]["sha256"],
        ) == ("symlink", "file", None)
        assert (folder["name"], folder["type"]) == ("unslashed/", "directory")
        assert folder["metadata"]["mode"] == 0o750
        assert file["content"]["sha256"] == hashlib.sha256(b"hello").hexdigest()
    assert compare(a, b)["status"] == "identical"


def test_tar_missing_eof_never_identical() -> None:
    raw = tar_bytes([("ok", b"yes")])
    inventory = scan(Pipe(raw[:1024]))
    assert (
        inventory["members"][0]["content"]["sha256"]
        == hashlib.sha256(b"yes").hexdigest()
    )
    assert inventory["status"] == "incomplete"
    assert compare(inventory, inventory, content_only=True)["status"] == "incomplete"


def test_tar_truncated_member() -> None:
    raw = tar_bytes([("ok", b"yes"), ("cut", b"x" * 30_000)])
    inv = scan(Pipe(raw[:2100]))
    assert inv["status"] == "incomplete"
    assert inv["members"][0]["content"]["sha256"] == hashlib.sha256(b"yes").hexdigest()
    assert inv["members"][1]["content"]["sha256"] is None


def test_gzip_crc_late_failure() -> None:
    raw = bytearray(
        gzip.compress(tar_bytes([("ok", b"yes"), ("other", os.urandom(100_000))]))
    )
    raw[-8] ^= 1
    inv = scan(Pipe(bytes(raw)))
    assert inv["status"] == "incomplete"
    assert inv["members"][0]["content"]["sha256"] == hashlib.sha256(b"yes").hexdigest()


def test_nonempty_implicit_directory() -> None:
    explicit = scan(io.BytesIO(zip_bytes([("pkg/", b""), ("pkg/a", b"x")])))
    implicit = scan(io.BytesIO(tar_bytes([("pkg/a", b"x")])))
    assert compare(explicit, implicit, content_only=True)["status"] == "identical"
    empty = scan(io.BytesIO(zip_bytes([("empty/", b"")])))
    absent = scan(io.BytesIO(zip_bytes([])))
    assert compare(empty, absent, content_only=True)["status"] == "different"


def test_zip_failed_read_preserves_next_file(tmp_path: Path) -> None:
    path = tmp_path / "damage.zip"
    original = io.BytesIO()
    with zipfile.ZipFile(original, "w") as z:
        z.writestr("bad", b"not checked")
        z.writestr("ok", b"good")
    raw = bytearray(original.getvalue())
    raw[33] ^= 1
    path.write_bytes(raw)
    inv = scan(path)
    assert inv["status"] == "incomplete"
    assert [m["content"]["sha256"] for m in inv["members"]] == [
        None,
        hashlib.sha256(b"good").hexdigest(),
    ]


def test_orphan_zip_occurrence() -> None:
    raw = zip_bytes([("live", b"hi"), ("orphan", b"bye")])
    end = len(raw) - 22
    offset = struct.unpack_from("<I", raw, end + 16)[0]
    length = 46 + sum(struct.unpack_from("<HHH", raw, offset + 28))
    eocd = bytearray(raw[end:])
    struct.pack_into("<HHI", eocd, 8, 1, 1, length)
    body = raw[: offset + length] + eocd
    path, pipe = scan(io.BytesIO(body)), scan(Pipe(body))
    assert [m["name"] for m in path["members"]] == ["live"]
    assert [m["listing_state"] for m in pipe["members"]] == ["listed", "unindexed"]
    assert pipe["members"][1]["content"]["sha256"] == hashlib.sha256(b"bye").hexdigest()
    assert "archive_unlisted_data" in pipe["diagnostics"]
    assert compare(path, pipe, content_only=True)["status"] == "identical"


def test_tar_links_and_timestamp() -> None:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.PAX_FORMAT) as archive:
        item = tarfile.TarInfo("target")
        item.mtime = 1700000000.123456
        item.mode = 0o751
        archive.addfile(item, io.BytesIO(b""))
        for name, kind in (("soft", tarfile.SYMTYPE), ("hard", tarfile.LNKTYPE)):
            item = tarfile.TarInfo(name)
            item.type, item.linkname = kind, "./target"
            archive.addfile(item)
    result = scan(Pipe(data.getvalue()))
    target, soft, hard = result["members"]
    assert target["metadata"]["modified"] == "2023-11-14T22:13:20.123456+00:00"
    assert target["metadata"]["mode"] == 0o751
    assert soft["type"] == "symlink"
    assert soft["metadata"]["link_target"] == "./target"
    assert hard["type"] == "hardlink"
    assert hard["metadata"]["link_target"] == "target"
    assert all(m["content"]["sha256"] is None for m in (soft, hard))


@pytest.mark.parametrize("source", [io.BytesIO, Pipe])
def test_empty_archives(source: type[io.BytesIO]) -> None:
    for fmt, raw in (
        ("zip", zip_bytes([])),
        ("tar", tar_bytes([])),
        ("tar.gz", gzip.compress(tar_bytes([]))),
    ):
        result = scan(source(raw), ScanOptions(format_hint=fmt))
        assert result["status"] == "complete", result
        assert result["members"] == []
    assert scan(source(tar_bytes([])))["status"] == "failed"
    detected = scan(source(gzip.compress(tar_bytes([]))))
    assert detected["format"] == {"container": "raw_stream", "stream": "gzip"}


def test_size_discovered_on_read() -> None:
    import bz2

    payload = b"some text" * 100
    result = scan(Pipe(bz2.compress(payload)))
    member = result["members"][0]
    assert member["metadata"]["size"] == len(payload)
    assert member["metadata"]["size_source"] == "read_inferred"
    assert member["content"]["bytes_read"] == len(payload)


def test_zip_pipe_without_central_index_retains_provisional_rows() -> None:
    raw = zip_bytes([("file", b"hello")])
    offset = struct.unpack_from("<I", raw, len(raw) - 6)[0]
    result = scan(Pipe(raw[:offset]))
    assert result["status"] == "incomplete"
    assert result["members"][0]["current"] is None
    assert result["members"][0]["content"]["bytes_read"] == 5
    assert result["members"][0]["content"]["sha256"] is None
    assert compare(result, result, content_only=True)["entries"][0]["uncertain"] == [
        "membership"
    ]


def test_metadata_and_rename() -> None:
    original = scan(
        io.BytesIO(tar_bytes([("old", b"moved"), ("edit", b"old"), ("stable", b"x")]))
    )
    revised = scan(
        io.BytesIO(tar_bytes([("new", b"moved"), ("edit", b"new"), ("stable", b"x")]))
    )
    revised["members"][2]["metadata"]["modified"] = "1970-01-01T00:00:00.000001+00:00"
    revised["members"][2]["metadata"]["mode"] = 0o755
    result = compare(original, revised)
    assert result["status"] == "different"
    assert result["possible_renames"] == [{"old": "old", "new": "new"}]
    assert {e["name"]: e["changes"] for e in result["entries"]} == {
        "edit": ["content"],
        "new": ["added"],
        "old": ["removed"],
        "stable": ["metadata"],
    }
    assert compare(original, revised, content_only=True)["entries"][-1]["changes"] == [
        "unchanged"
    ]


@pytest.mark.parametrize("source", [io.BytesIO, Pipe])
def test_recursion(source: type[io.BytesIO]) -> None:
    inner = gzip.compress(tar_bytes([("leaf", b"leaf body")]))
    raw = zip_bytes(
        [
            ("ordinary", b"hello"),
            ("deeper.zip", zip_bytes([("a.tar.gz", inner)])),
            ("broken.zip", b"PK\x03\x04x"),
        ]
    )
    result = scan(source(raw), ScanOptions(max_depth=2))
    assert result["status"] == "incomplete"
    ordinary, nested, broken = result["members"]
    assert ordinary["nested"]["status"] == "ordinary"
    assert broken["nested"]["status"] in {"failed", "scanned"}
    assert broken["nested"]["inventory"]["status"] != "complete"
    first_child = nested["nested"]["inventory"]
    deep = first_child["members"][0]["nested"]["inventory"]
    assert (
        deep["members"][0]["content"]["sha256"]
        == hashlib.sha256(b"leaf body").hexdigest()
    )
    cutoff = scan(source(raw), ScanOptions(max_depth=1))
    first_child = cutoff["members"][1]["nested"]["inventory"]
    assert first_child["members"][0]["nested"]["status"] == "depth_limit"
    capped = scan(source(raw), ScanOptions(max_depth=2, nested_bytes=32))
    assert capped["members"][1]["nested"]["status"] == "size_limit"
    assert capped["members"][1]["content"]["sha256"] is not None


def test_seven_zip_and_nonseekable(tmp_path: Path) -> None:
    py7zr = pytest.importorskip("py7zr")
    path = tmp_path / "backup.7z"
    expected = {"one": b"1" * 2100, "two": b"2" * 1300, "empty": b""}
    with py7zr.SevenZipFile(path, mode="w") as archive:
        for name, body in expected.items():
            archive.writestr(body, name)
    result = scan(path)
    assert result["status"] == "complete"
    assert {m["name"]: m["content"]["sha256"] for m in result["members"]} == {
        name: hashlib.sha256(body).hexdigest() for name, body in expected.items()
    }
    assert scan(Pipe(path.read_bytes()))["status"] == "failed"
    nested = scan(
        io.BytesIO(zip_bytes([("backup.7z", path.read_bytes())])),
        ScanOptions(max_depth=1),
    )
    assert nested["status"] == "complete"
    child = nested["members"][0]["nested"]["inventory"]
    assert compare(child, result)["status"] == "identical"


def test_large_and_many() -> None:
    large = bytes(range(256)) * 24577
    expected = [(f"small/{i:04}", b"x") for i in range(2000)] + [("large", large)]
    inventory = scan(Pipe(tar_bytes(expected)))
    assert inventory["status"] == "complete"
    assert len(inventory["members"]) == len(expected)
    assert (
        inventory["members"][-1]["content"]["sha256"]
        == hashlib.sha256(large).hexdigest()
    )


def test_type_and_link_changes() -> None:
    def links(suffix: str, link_type: bytes) -> io.BytesIO:
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as writer:
            target = tarfile.TarInfo("target")
            writer.addfile(target, io.BytesIO())
            item = tarfile.TarInfo("same-name")
            item.type, item.linkname = link_type, suffix
            writer.addfile(item)
        data.seek(0)
        return data

    first = scan(links("target", tarfile.SYMTYPE))
    changed = scan(links("./target", tarfile.SYMTYPE))
    replacement = scan(links("target", tarfile.LNKTYPE))
    assert compare(first, changed, content_only=True)["entries"][0]["changes"] == [
        "link_target"
    ]
    assert compare(first, replacement, content_only=True)["entries"][0]["changes"] == [
        "type"
    ]


def test_unsupported_zip_method_is_a_member_issue() -> None:
    source = bytearray(zip_bytes([("unknown", b"contents")]))
    central = struct.unpack_from("<I", source, len(source) - 6)[0]
    struct.pack_into("<H", source, 8, 240)
    struct.pack_into("<H", source, central + 10, 240)
    result = scan(io.BytesIO(source))
    assert result["status"] == "incomplete"
    assert result["members"][0]["content"]["sha256"] is None
    assert result["members"][0]["issues"][0]["code"] == "UnsupportedFeatureError"


def test_ar_library(tmp_path: Path) -> None:
    import subprocess
    from shutil import which

    if which("ar") is None:
        pytest.skip("fixture requires ar")
    (tmp_path / "file.o").write_bytes(b"library member")
    subprocess.run(["ar", "rcs", "sample.a", "file.o"], cwd=tmp_path, check=True)
    result = scan(tmp_path / "sample.a")
    assert result["status"] == "complete"
    assert (
        result["members"][0]["content"]["sha256"]
        == hashlib.sha256(b"library member").hexdigest()
    )
