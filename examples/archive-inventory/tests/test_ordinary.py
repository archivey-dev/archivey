"""Ordinary baseline tests for the first working implementation of archive-inventory."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
import zipfile
from pathlib import Path

from archive_inventory.cli import EXIT_DIFF, EXIT_OK, main
from archive_inventory.compare import CompareOptions, compare_inventories
from archive_inventory.scanner import ScanOptions, scan_archive
from archive_inventory.schema import SCHEMA_VERSION, Inventory


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_sample_zip(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


def _make_sample_tar_gz(path: Path, files: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return path


def test_scan_ordinary_zip(tmp_path: Path) -> None:
    payloads = {
        "README.md": b"Hello archive-inventory\n",
        "src/app.py": b"print('hi')\n",
    }
    zpath = _make_sample_zip(tmp_path / "sample.zip", payloads)
    inv = scan_archive(zpath)

    assert inv.schema_version == SCHEMA_VERSION
    assert inv.completeness.status == "complete"
    assert inv.completeness.complete is True
    assert inv.archive.container_format == "zip"
    assert inv.summary.regular_files == 2
    assert inv.summary.hashed_files == 2

    by_name = {e.name: e for e in inv.entries}
    for name, data in payloads.items():
        entry = by_name[name]
        assert entry.observed.read_status == "ok"
        assert entry.observed.bytes_read == len(data)
        assert entry.observed.sha256 == _sha256(data)
        assert entry.observed.archive_checksum_verified is True


def test_json_deterministic_and_roundtrip(tmp_path: Path) -> None:
    zpath = _make_sample_zip(tmp_path / "det.zip", {"a.txt": b"alpha", "b.txt": b"beta"})
    inv1 = scan_archive(zpath)
    inv2 = scan_archive(zpath)

    json1 = inv1.to_json()
    json2 = inv2.to_json()
    assert json1 == json2

    loaded = Inventory.from_json(json1)
    assert loaded.to_json() == json1


def test_compare_zip_and_tar_gz_equivalent(tmp_path: Path) -> None:
    payloads = {
        "docs/guide.txt": b"Guide content\n",
        "data.bin": b"\x00\x01\x02\x03" * 256,
    }
    zpath = _make_sample_zip(tmp_path / "a.zip", payloads)
    tpath = _make_sample_tar_gz(tmp_path / "b.tar.gz", payloads)

    inv_zip = scan_archive(zpath)
    inv_tar = scan_archive(tpath)

    report = compare_inventories(inv_zip, inv_tar, options=CompareOptions(mode="content"))
    assert report.status == "equivalent"
    assert report.equivalent is True
    assert report.complete is True
    assert report.unchanged_count == 2


def test_compare_detects_added_removed_changed_and_renamed(tmp_path: Path) -> None:
    z1 = _make_sample_zip(
        tmp_path / "v1.zip",
        {
            "keep.txt": b"same",
            "edit.txt": b"old content",
            "remove.txt": b"gone",
            "old_name.txt": b"unique moved payload 12345",
        },
    )
    z2 = _make_sample_zip(
        tmp_path / "v2.zip",
        {
            "keep.txt": b"same",
            "edit.txt": b"new content",
            "add.txt": b"brand new",
            "new_name.txt": b"unique moved payload 12345",
        },
    )
    report = compare_inventories(scan_archive(z1), scan_archive(z2))
    assert report.status == "different"
    assert report.equivalent is False
    assert report.added == ("add.txt",)
    assert report.removed == ("remove.txt",)
    assert len(report.renamed) == 1
    assert report.renamed[0].old_name == "old_name.txt"
    assert report.renamed[0].new_name == "new_name.txt"
    assert [c.name for c in report.content_changed] == ["edit.txt"]
    assert report.unchanged_count == 1


def test_scan_7z_created_with_7z_cli(tmp_path: Path) -> None:
    src = tmp_path / "tree"
    src.mkdir()
    (src / "hello.txt").write_bytes(b"from 7z\n")
    archive_path = tmp_path / "sample.7z"
    subprocess.run(
        ["7z", "a", str(archive_path), "hello.txt"],
        cwd=src,
        check=True,
        capture_output=True,
    )

    inv = scan_archive(archive_path)
    assert inv.completeness.complete is True
    assert inv.archive.container_format == "7z"
    assert len(inv.entries) == 1
    assert inv.entries[0].observed.sha256 == _sha256(b"from 7z\n")


def test_cli_scan_and_compare(tmp_path: Path, capsys: object) -> None:
    z1 = _make_sample_zip(tmp_path / "c1.zip", {"a.txt": b"hello"})
    z2 = _make_sample_zip(tmp_path / "c2.zip", {"a.txt": b"world"})
    inv_file = tmp_path / "c1.json"

    rc = main(["scan", str(z1), "--output", str(inv_file), "--quiet"])
    assert rc == EXIT_OK
    parsed = json.loads(inv_file.read_text(encoding="utf-8"))
    assert parsed["schema_version"] == SCHEMA_VERSION

    # Compare saved JSON inventory against live archive
    rc_diff = main(["compare", str(inv_file), str(z2), "--json", "--quiet"])
    assert rc_diff == EXIT_DIFF

    # Compare saved JSON inventory against identical live archive
    rc_eq = main(["compare", str(inv_file), str(z1), "--quiet"])
    assert rc_eq == EXIT_OK


def test_scan_nested_zip_in_zip(tmp_path: Path) -> None:
    inner = _make_sample_zip(tmp_path / "inner.zip", {"inside.txt": b"nested payload"})
    outer = _make_sample_zip(
        tmp_path / "outer.zip",
        {
            "top.txt": b"top level",
            "inner.zip": inner.read_bytes(),
        },
    )
    inv = scan_archive(outer, options=ScanOptions(recursive=True, max_depth=3))
    assert inv.completeness.complete is True
    assert inv.summary.nested_archives_scanned == 1
    by_name = {e.name: e for e in inv.entries}
    inner_entry = by_name["inner.zip"]
    assert inner_entry.nested_status == "scanned"
    assert inner_entry.nested_inventory is not None
    assert inner_entry.nested_inventory.entries[0].name == "inside.txt"
    assert inner_entry.nested_inventory.entries[0].observed.sha256 == _sha256(b"nested payload")
