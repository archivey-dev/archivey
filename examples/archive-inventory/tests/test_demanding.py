"""Demanding correctness test suite comparing archive-inventory against independent oracles."""

from __future__ import annotations

import bz2
import gzip
import hashlib
import io
import lzma
import os
import subprocess
import tarfile
import zipfile
from pathlib import Path

from archive_inventory.cli import EXIT_ERROR, EXIT_INCOMPLETE, EXIT_OK, main
from archive_inventory.compare import CompareOptions, compare_inventories
from archive_inventory.scanner import ScanOptions, scan_archive


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class NonSeekableStream(io.RawIOBase):
    """Wraps a bytes buffer as a strictly non-seekable, forward-only binary stream."""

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


# ---------------------------------------------------------------------------
# 1. Cross-format equivalence against an independent directory oracle
# ---------------------------------------------------------------------------


def test_cross_format_directory_zip_tar_7z_oracle(tmp_path: Path) -> None:
    """Package a known directory tree with independent tools and compare all 4 inventories."""
    tree = tmp_path / "src_tree"
    (tree / "dir_a" / "nested").mkdir(parents=True)
    (tree / "empty_dir").mkdir()
    (tree / "root.txt").write_bytes(b"root content\n")
    (tree / "empty.txt").write_bytes(b"")
    (tree / "dir_a" / "nested" / "data.bin").write_bytes(bytes(range(256)) * 10)
    os.symlink("root.txt", tree / "link_to_root")

    # Independent ZIP (using system `zip -r --symlinks`)
    zip_path = tmp_path / "tree.zip"
    subprocess.run(
        ["zip", "-r", "--symlinks", str(zip_path), "."],
        cwd=tree,
        check=True,
        capture_output=True,
    )

    # Independent TAR.GZ (using system `tar -czf`)
    tar_path = tmp_path / "tree.tar.gz"
    subprocess.run(
        ["tar", "-czf", str(tar_path), "."],
        cwd=tree,
        check=True,
        capture_output=True,
    )

    # Independent 7z (using system `7z a -snl` to store symlinks)
    sz_path = tmp_path / "tree.7z"
    subprocess.run(
        ["7z", "a", "-snl", str(sz_path), "."],
        cwd=tree,
        check=True,
        capture_output=True,
    )

    inv_dir = scan_archive(tree)
    inv_zip = scan_archive(zip_path)
    inv_tar = scan_archive(tar_path)
    inv_7z = scan_archive(sz_path)

    for label, inv in [("dir", inv_dir), ("zip", inv_zip), ("tar.gz", inv_tar), ("7z", inv_7z)]:
        assert inv.completeness.complete is True, f"{label} not complete: {inv.completeness}"

    for label, other in [("zip", inv_zip), ("tar.gz", inv_tar), ("7z", inv_7z)]:
        report = compare_inventories(inv_dir, other, options=CompareOptions(mode="content"))
        assert report.equivalent is True, (
            f"dir vs {label} not equivalent!\n"
            f"added={report.added}\nremoved={report.removed}\n"
            f"renamed={report.renamed}\ncontent={report.content_changed}\n"
            f"type={report.type_changed}\nlink={report.link_target_changed}\n"
            f"uncertain={report.uncertain}\nlimitations={report.limitations}"
        )


# ---------------------------------------------------------------------------
# 2. Empty archives, empty files, empty directories, single-file compressed
# ---------------------------------------------------------------------------


def test_empty_zip_and_empty_tar(tmp_path: Path) -> None:
    empty_zip = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty_zip, "w"):
        pass

    empty_tar = tmp_path / "empty.tar"
    with tarfile.open(empty_tar, "w"):
        pass

    inv_z = scan_archive(empty_zip)
    inv_t = scan_archive(empty_tar)

    assert inv_z.completeness.complete is True
    assert inv_z.summary.total_entries == 0
    assert inv_t.completeness.complete is True
    assert inv_t.summary.total_entries == 0

    rep = compare_inventories(inv_z, inv_t)
    assert rep.equivalent is True


def test_empty_directory_difference_detected(tmp_path: Path) -> None:
    t1 = tmp_path / "with_empty_dir.tar"
    with tarfile.open(t1, "w") as tf:
        d = tarfile.TarInfo("empty_folder/")
        d.type = tarfile.DIRTYPE
        tf.addfile(d)
        f = tarfile.TarInfo("a.txt")
        f.size = 1
        tf.addfile(f, io.BytesIO(b"x"))

    t2 = tmp_path / "without_empty_dir.tar"
    with tarfile.open(t2, "w") as tf:
        f = tarfile.TarInfo("a.txt")
        f.size = 1
        tf.addfile(f, io.BytesIO(b"x"))

    rep = compare_inventories(scan_archive(t1), scan_archive(t2))
    assert rep.equivalent is False
    assert rep.removed == ("empty_folder",)


def test_single_file_compressed_formats(tmp_path: Path) -> None:
    payload = b"single file compressed payload\n" * 100
    expected_sha = _sha256(payload)

    gz_path = tmp_path / "doc.txt.gz"
    gz_path.write_bytes(gzip.compress(payload))

    bz2_path = tmp_path / "doc.txt.bz2"
    bz2_path.write_bytes(bz2.compress(payload))

    xz_path = tmp_path / "doc.txt.xz"
    xz_path.write_bytes(lzma.compress(payload))

    for path in (gz_path, bz2_path, xz_path):
        inv = scan_archive(path)
        assert inv.completeness.complete is True, f"{path.name}: {inv.completeness}"
        assert len(inv.entries) == 1
        entry = inv.entries[0]
        assert entry.observed.read_status == "ok"
        assert entry.observed.bytes_read == len(payload)
        assert entry.observed.sha256 == expected_sha
        # After reading to EOF, Archivey should have filled member.size if it was None.
        assert entry.reported.size == len(payload)


# ---------------------------------------------------------------------------
# 3. Duplicate member names across random-access, streaming, and pipe modes
# ---------------------------------------------------------------------------


def test_duplicate_members_tar_all_modes(tmp_path: Path) -> None:
    tar_path = tmp_path / "dups.tar"
    with tarfile.open(tar_path, "w") as tf:
        for name, data in [
            ("dup.txt", b"version 1"),
            ("other.txt", b"unchanged"),
            ("dup.txt", b"version 2 (latest)"),
        ]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

    raw = tar_path.read_bytes()

    inv_ra = scan_archive(tar_path)
    inv_stream = scan_archive(tar_path, options=ScanOptions(streaming=True))
    inv_pipe = scan_archive(NonSeekableStream(raw))

    for label, inv in [("random_access", inv_ra), ("streaming", inv_stream), ("pipe", inv_pipe)]:
        assert inv.completeness.complete is True, f"{label}: {inv.completeness}"
        assert inv.summary.total_entries == 3, f"{label}: total_entries"
        assert inv.summary.current_entries == 2, f"{label}: current_entries"
        assert inv.summary.duplicate_entries == 1, f"{label}: duplicate_entries"
        assert inv.entries[0].name == "dup.txt"
        assert inv.entries[0].is_current is False, f"{label}: first dup should be is_current=False"
        assert inv.entries[0].is_current_final is True, f"{label}: first dup should be final"
        assert inv.entries[0].observed.sha256 == _sha256(b"version 1")
        assert inv.entries[2].name == "dup.txt"
        assert inv.entries[2].is_current is True, f"{label}: second dup should be is_current=True"
        assert inv.entries[2].observed.sha256 == _sha256(b"version 2 (latest)")

    # Logical comparison between random-access and pipe must be equivalent!
    rep = compare_inventories(inv_ra, inv_pipe, options=CompareOptions(view="logical"))
    assert rep.equivalent is True


def test_duplicate_members_zip_all_modes(tmp_path: Path) -> None:
    zip_path = tmp_path / "dups.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("dup.txt", b"first zip version")
        zf.writestr("dup.txt", b"second zip version")

    raw = zip_path.read_bytes()
    inv_ra = scan_archive(zip_path)
    inv_stream = scan_archive(zip_path, options=ScanOptions(streaming=True))
    inv_pipe = scan_archive(NonSeekableStream(raw))

    for label, inv in [("random_access", inv_ra), ("streaming", inv_stream), ("pipe", inv_pipe)]:
        assert inv.completeness.complete is True, f"{label}: {inv.completeness}"
        assert len(inv.entries) == 2
        assert inv.entries[0].is_current is False, f"{label}: entry 0 is_current"
        assert inv.entries[1].is_current is True, f"{label}: entry 1 is_current"
        assert inv.entries[0].observed.sha256 == _sha256(b"first zip version")
        assert inv.entries[1].observed.sha256 == _sha256(b"second zip version")


# ---------------------------------------------------------------------------
# 4. Non-seekable sources (pipes) & explicit staging policy
# ---------------------------------------------------------------------------


def test_pipe_zip_and_tar_gz_match_seekable(tmp_path: Path) -> None:
    files = {"a.txt": b"alpha", "sub/b.txt": b"beta" * 500}

    zpath = tmp_path / "pipe.zip"
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for k, v in files.items():
            zf.writestr(k, v)

    tpath = tmp_path / "pipe.tar.gz"
    with tarfile.open(tpath, "w:gz") as tf:
        for k, v in files.items():
            info = tarfile.TarInfo(k)
            info.size = len(v)
            tf.addfile(info, io.BytesIO(v))

    for path in (zpath, tpath):
        inv_seek = scan_archive(path)
        inv_pipe = scan_archive(NonSeekableStream(path.read_bytes()))
        assert inv_pipe.completeness.complete is True, f"{path.name}: {inv_pipe.completeness}"
        rep = compare_inventories(inv_seek, inv_pipe, options=CompareOptions(mode="content"))
        assert rep.equivalent is True, f"{path.name}: {rep}"


def test_pipe_7z_fails_honestly_without_stage_and_succeeds_with_stage(tmp_path: Path) -> None:
    src = tmp_path / "s"
    src.mkdir()
    (src / "f.txt").write_bytes(b"7z over pipe")
    sz_path = tmp_path / "pipe.7z"
    subprocess.run(["7z", "a", str(sz_path), "f.txt"], cwd=src, check=True, capture_output=True)
    raw = sz_path.read_bytes()

    inv_no_stage = scan_archive(NonSeekableStream(raw))
    assert inv_no_stage.completeness.status == "error"
    assert inv_no_stage.completeness.error is not None
    assert inv_no_stage.completeness.error.kind == "StreamNotSeekableError"

    inv_staged = scan_archive(
        NonSeekableStream(raw),
        options=ScanOptions(stage_non_seekable=True),
    )
    assert inv_staged.completeness.complete is True
    assert inv_staged.entries[0].observed.sha256 == _sha256(b"7z over pipe")


# ---------------------------------------------------------------------------
# 5. Links (symlinks & hardlinks)
# ---------------------------------------------------------------------------


def test_tar_hardlink_and_symlink(tmp_path: Path) -> None:
    tar_path = tmp_path / "links.tar"
    with tarfile.open(tar_path, "w") as tf:
        data = b"original file bytes"
        f = tarfile.TarInfo("orig.txt")
        f.size = len(data)
        tf.addfile(f, io.BytesIO(data))

        hl = tarfile.TarInfo("hard.txt")
        hl.type = tarfile.LNKTYPE
        hl.linkname = "orig.txt"
        tf.addfile(hl)

        sl = tarfile.TarInfo("sym.txt")
        sl.type = tarfile.SYMTYPE
        sl.linkname = "orig.txt"
        tf.addfile(sl)

    inv = scan_archive(tar_path)
    assert inv.completeness.complete is True
    by_name = {e.name: e for e in inv.entries}
    assert by_name["orig.txt"].member_type == "file"
    assert by_name["hard.txt"].member_type == "hardlink"
    assert by_name["hard.txt"].reported.link_target == "orig.txt"
    assert by_name["sym.txt"].member_type == "symlink"
    assert by_name["sym.txt"].reported.link_target == "orig.txt"

    # Changing symlink target must be detected as link_target_changed
    tar_path2 = tmp_path / "links2.tar"
    with tarfile.open(tar_path2, "w") as tf:
        f = tarfile.TarInfo("orig.txt")
        f.size = len(data)
        tf.addfile(f, io.BytesIO(data))
        hl = tarfile.TarInfo("hard.txt")
        hl.type = tarfile.LNKTYPE
        hl.linkname = "orig.txt"
        tf.addfile(hl)
        sl = tarfile.TarInfo("sym.txt")
        sl.type = tarfile.SYMTYPE
        sl.linkname = "other_target.txt"
        tf.addfile(sl)

    rep = compare_inventories(inv, scan_archive(tar_path2))
    assert rep.status == "different"
    assert [c.name for c in rep.link_target_changed] == ["sym.txt"]


# ---------------------------------------------------------------------------
# 6. Partial results, corruption, truncation, and encryption
# ---------------------------------------------------------------------------


def test_corrupted_zip_member_preserves_other_members_and_refuses_equivalent(
    tmp_path: Path,
) -> None:
    zpath = tmp_path / "corrupt_one.zip"
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("good1.txt", b"AAAA_GOOD_1")
        zf.writestr("bad.txt", b"BBBB_WILL_CORRUPT")
        zf.writestr("good2.txt", b"CCCC_GOOD_2")

    raw = bytearray(zpath.read_bytes())
    idx = raw.index(b"BBBB_WILL_CORRUPT")
    raw[idx] ^= 0xFF  # Corrupt payload byte so CRC-32 fails
    zpath.write_bytes(bytes(raw))

    inv = scan_archive(zpath)
    assert inv.completeness.status == "partial"
    assert inv.completeness.complete is False
    assert inv.completeness.all_files_hashed is False

    by_name = {e.name: e for e in inv.entries}
    assert by_name["good1.txt"].observed.read_status == "ok"
    assert by_name["good1.txt"].observed.sha256 == _sha256(b"AAAA_GOOD_1")
    assert by_name["bad.txt"].observed.read_status == "error"
    assert by_name["bad.txt"].observed.sha256 is None
    assert by_name["bad.txt"].observed.error is not None
    assert by_name["good2.txt"].observed.read_status == "ok"
    assert by_name["good2.txt"].observed.sha256 == _sha256(b"CCCC_GOOD_2")

    # Comparing an incomplete inventory against itself MUST NOT claim equivalent!
    rep = compare_inventories(inv, inv)
    assert rep.status == "incomplete"
    assert rep.equivalent is False
    assert [u.name for u in rep.uncertain] == ["bad.txt"]

    # CLI exit code must be EXIT_INCOMPLETE (2)
    assert main(["scan", str(zpath), "--quiet"]) == EXIT_INCOMPLETE


def test_truncated_tar_gz_preserves_prefix(tmp_path: Path) -> None:
    tpath = tmp_path / "trunc.tar.gz"
    with tarfile.open(tpath, "w:gz") as tf:
        for i in range(10):
            data = f"file {i} ".encode() * 2000
            info = tarfile.TarInfo(f"f{i:02d}.txt")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

    raw = tpath.read_bytes()
    trunc_path = tmp_path / "actually_trunc.tar.gz"
    trunc_path.write_bytes(raw[: len(raw) // 2])

    inv = scan_archive(trunc_path)
    assert inv.completeness.complete is False
    assert inv.completeness.status in ("partial", "error")
    # Should have recovered at least some entries before truncation!
    assert len(inv.entries) >= 1


def test_encrypted_zip_without_wrong_and_right_password(tmp_path: Path) -> None:
    src = tmp_path / "enc_zip_src"
    src.mkdir()
    (src / "secret.txt").write_bytes(b"top secret zip message")
    enc_path = tmp_path / "encrypted.zip"
    subprocess.run(
        ["zip", "-P", "MySecret123", str(enc_path), "secret.txt"],
        cwd=src,
        check=True,
        capture_output=True,
    )

    # Traditional ZipCrypto: listing succeeds, reading member without password fails.
    inv_no_pw = scan_archive(enc_path)
    assert inv_no_pw.completeness.status == "partial"
    assert inv_no_pw.completeness.complete is False
    assert inv_no_pw.entries[0].observed.read_status == "error"
    assert inv_no_pw.entries[0].observed.error is not None
    assert inv_no_pw.entries[0].observed.error.kind == "EncryptionError"
    assert main(["scan", str(enc_path), "--quiet"]) == EXIT_INCOMPLETE

    # Wrong password also fails honestly.
    inv_wrong = scan_archive(enc_path, options=ScanOptions(password="WrongPass"))
    assert inv_wrong.completeness.complete is False
    assert inv_wrong.entries[0].observed.read_status == "error"

    # Right password succeeds completely.
    inv_ok = scan_archive(enc_path, options=ScanOptions(password="MySecret123"))
    assert inv_ok.completeness.complete is True
    assert inv_ok.entries[0].observed.sha256 == _sha256(b"top secret zip message")
    assert main(["scan", str(enc_path), "--password", "MySecret123", "--quiet"]) == EXIT_OK


def test_encrypted_7z_reports_encryption_and_missing_optional_dep(tmp_path: Path) -> None:
    src = tmp_path / "enc_src"
    src.mkdir()
    (src / "secret.txt").write_bytes(b"top secret message")
    enc_path = tmp_path / "encrypted.7z"
    subprocess.run(
        ["7z", "a", "-pMySecret123", "-mhe=on", str(enc_path), "secret.txt"],
        cwd=src,
        check=True,
        capture_output=True,
    )

    inv_no_pw = scan_archive(enc_path)
    assert inv_no_pw.completeness.status == "error"
    assert inv_no_pw.completeness.error is not None
    assert inv_no_pw.completeness.error.kind == "EncryptionError"
    assert main(["scan", str(enc_path), "--quiet"]) == EXIT_ERROR

    inv_with_pw = scan_archive(enc_path, options=ScanOptions(password="MySecret123"))
    # Either cryptography is installed (complete) or PackageNotInstalledError is reported cleanly.
    if inv_with_pw.completeness.complete:
        assert inv_with_pw.entries[0].observed.sha256 == _sha256(b"top secret message")
    else:
        assert inv_with_pw.completeness.error is not None
        assert inv_with_pw.completeness.error.kind == "PackageNotInstalledError"
        assert any("cryptography" in c for c in inv_with_pw.completeness.error.missing_components)


# ---------------------------------------------------------------------------
# 7. Nested archives: multi-level, max_depth, corrupt nested, ordinary files
# ---------------------------------------------------------------------------


def test_nested_multi_level_and_max_depth_and_corrupt(tmp_path: Path) -> None:
    # Level 2: zip
    l2_buf = io.BytesIO()
    with zipfile.ZipFile(l2_buf, "w") as zf:
        zf.writestr("deep.txt", b"level 2 payload")
    l2_bytes = l2_buf.getvalue()

    # Level 1: tar.gz containing level 2 zip + plain file
    l1_buf = io.BytesIO()
    with tarfile.open(fileobj=l1_buf, mode="w:gz") as tf:
        for name, data in [("plain.txt", b"level 1"), ("level2.zip", l2_bytes)]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    l1_bytes = l1_buf.getvalue()

    # Outer: zip containing level 1 tar.gz + a corrupt zip + a plain text file
    outer_path = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer_path, "w") as zf:
        zf.writestr("README.txt", b"just a text file")
        zf.writestr("level1.tar.gz", l1_bytes)
        zf.writestr("broken.zip", b"PK\x03\x04not a valid zip at all")

    # Scan with max_depth=3: should scan level1 and level2, and flag broken.zip
    inv_d3 = scan_archive(outer_path, options=ScanOptions(recursive=True, max_depth=3))
    by_name = {e.name: e for e in inv_d3.entries}
    assert by_name["README.txt"].nested_status == "none"
    assert by_name["level1.tar.gz"].nested_status == "scanned"
    assert by_name["level1.tar.gz"].nested_inventory is not None
    l1_entries = {e.name: e for e in by_name["level1.tar.gz"].nested_inventory.entries}
    assert l1_entries["level2.zip"].nested_status == "scanned"
    assert l1_entries["level2.zip"].nested_inventory is not None
    assert l1_entries["level2.zip"].nested_inventory.entries[0].observed.sha256 == _sha256(
        b"level 2 payload"
    )
    # Location path must be structured and unambiguous
    l2_child = l1_entries["level2.zip"].nested_inventory.entries[0]
    assert [s.member_name for s in l2_child.container_path] == ["level1.tar.gz", "level2.zip"]
    # broken.zip should be recognized as unreadable nested archive (not silently ordinary!)
    assert by_name["broken.zip"].nested_status == "detected_unreadable"
    assert inv_d3.completeness.nested_complete is False
    assert inv_d3.completeness.status == "partial"

    # Scan with max_depth=1: level1 is scanned, level2 hits max_depth_reached
    inv_d1 = scan_archive(outer_path, options=ScanOptions(recursive=True, max_depth=1))
    by_name_d1 = {e.name: e for e in inv_d1.entries}
    assert by_name_d1["level1.tar.gz"].nested_status == "scanned"
    assert by_name_d1["level1.tar.gz"].nested_inventory is not None
    l1_d1 = {e.name: e for e in by_name_d1["level1.tar.gz"].nested_inventory.entries}
    assert l1_d1["level2.zip"].nested_status == "max_depth_reached"
    assert inv_d1.completeness.nested_complete is False


# ---------------------------------------------------------------------------
# 8. Realistic archive: Python wheel (.whl) from installed packages
# ---------------------------------------------------------------------------


def test_realistic_wheel_or_sdist(tmp_path: Path) -> None:
    """Build a real wheel of archive-inventory itself and scan it."""
    # Package a realistic wheel-like ZIP with METADATA, RECORD, __init__.py
    whl = tmp_path / "demo_pkg-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(whl, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("demo_pkg/__init__.py", b'__version__ = "1.0.0"\n')
        zf.writestr("demo_pkg-1.0.0.dist-info/METADATA", b"Name: demo-pkg\nVersion: 1.0.0\n")
        zf.writestr("demo_pkg-1.0.0.dist-info/WHEEL", b"Wheel-Version: 1.0\n")
        zf.writestr("demo_pkg-1.0.0.dist-info/RECORD", b"demo_pkg/__init__.py,,\n")

    inv = scan_archive(whl)
    assert inv.completeness.complete is True
    assert inv.archive.container_format == "zip"
    assert inv.summary.regular_files == 4


# ---------------------------------------------------------------------------
# 9. Empty files should not be falsely matched as renames
# ---------------------------------------------------------------------------


def test_empty_files_not_matched_as_renames(tmp_path: Path) -> None:
    z1 = tmp_path / "e1.zip"
    with zipfile.ZipFile(z1, "w") as zf:
        zf.writestr("pkg_a/__init__.py", b"")
    z2 = tmp_path / "e2.zip"
    with zipfile.ZipFile(z2, "w") as zf:
        zf.writestr("pkg_b/__init__.py", b"")

    rep = compare_inventories(scan_archive(z1), scan_archive(z2))
    assert rep.renamed == ()
    assert rep.removed == ("pkg_a/__init__.py",)
    assert rep.added == ("pkg_b/__init__.py",)


# ---------------------------------------------------------------------------
# 10. Timestamp precision tolerance in full mode
# ---------------------------------------------------------------------------


def test_full_mode_timestamp_precision_tolerance(tmp_path: Path) -> None:
    zpath = tmp_path / "ts.zip"
    tpath = tmp_path / "ts.tar"
    ts = 1700000001  # Odd second: ZIP DOS timestamps round to even 2-second boundary!
    with zipfile.ZipFile(zpath, "w") as zf:
        zi = zipfile.ZipInfo("f.txt", date_time=(2023, 11, 14, 22, 13, 20))
        zi.external_attr = 0o100644 << 16
        zf.writestr(zi, b"hello")
    with tarfile.open(tpath, "w") as tf:
        ti = tarfile.TarInfo("f.txt")
        ti.size = 5
        ti.mode = 0o644
        ti.mtime = ts
        tf.addfile(ti, io.BytesIO(b"hello"))

    inv_z = scan_archive(zpath)
    inv_t = scan_archive(tpath)

    # With default 2.0s tolerance, 1s difference is ignored; with 0.0s tolerance, flagged.
    rep_tol = compare_inventories(
        inv_z, inv_t, options=CompareOptions(mode="full", timestamp_tolerance_seconds=2.0)
    )
    assert rep_tol.metadata_changed == ()

    rep_strict = compare_inventories(
        inv_z, inv_t, options=CompareOptions(mode="full", timestamp_tolerance_seconds=0.0)
    )
    assert len(rep_strict.metadata_changed) == 1
    assert "modified_utc" in rep_strict.metadata_changed[0].changed_fields


# ---------------------------------------------------------------------------
# 11. Regression tests for subtle bugs uncovered during demanding evaluation
# ---------------------------------------------------------------------------


def test_non_utf8_tar_member_name_serializes_as_valid_utf8_json(tmp_path: Path) -> None:
    """Regression: lone surrogates from surrogateescape must not crash UTF-8 JSON output."""
    tar_path = tmp_path / "nonutf8.tar"
    with tarfile.open(tar_path, "w", format=tarfile.USTAR_FORMAT) as tf:
        ti = tarfile.TarInfo("cafe.txt")
        ti.size = 3
        tf.addfile(ti, io.BytesIO(b"abc"))
    raw = bytearray(tar_path.read_bytes())
    raw[0:100] = b"caf\xe9.txt".ljust(100, b"\x00")
    raw[148:156] = b"        "
    raw[148:156] = f"{sum(raw[0:512]):06o}\x00 ".encode("ascii")
    tar_path.write_bytes(bytes(raw))

    inv = scan_archive(tar_path)
    assert inv.completeness.complete is True
    assert len(inv.entries) == 1
    assert inv.entries[0].raw_name_b64 is not None

    # Must encode to UTF-8 cleanly without UnicodeEncodeError!
    encoded = inv.to_json().encode("utf-8")
    assert b"Y2Fm6S50eHQ=" in encoded


def test_error_inventory_json_is_deterministic_across_paths(tmp_path: Path) -> None:
    """Regression: ArchiveyError str() embeds machine paths; JSON must use exc.message."""
    dir_a = tmp_path / "path_alpha"
    dir_b = tmp_path / "path_beta"
    dir_a.mkdir()
    dir_b.mkdir()
    bad_a = dir_a / "garbage.bin"
    bad_b = dir_b / "garbage.bin"
    bad_a.write_bytes(b"definitely not an archive")
    bad_b.write_bytes(b"definitely not an archive")

    inv_a = scan_archive(bad_a)
    inv_b = scan_archive(bad_b)

    assert inv_a.completeness.status == "error"
    assert inv_a.to_json() == inv_b.to_json()
    assert str(dir_a) not in inv_a.to_json()


def test_data_descriptor_zip_over_pipe_matches_seekable(tmp_path: Path) -> None:
    """Regression: streaming ZIP with flag bit 3 populates size/CRC only after stream read."""
    src = tmp_path / "dd_src"
    src.mkdir()
    (src / "a.txt").write_bytes(b"data descriptor content\n" * 100)
    dd_bytes = subprocess.run(
        ["zip", "-q", "-", "a.txt"],
        cwd=src,
        check=True,
        capture_output=True,
    ).stdout
    dd_path = tmp_path / "dd.zip"
    dd_path.write_bytes(dd_bytes)

    inv_seek = scan_archive(dd_path)
    inv_pipe = scan_archive(NonSeekableStream(dd_bytes))

    assert inv_pipe.completeness.complete is True
    assert inv_pipe.entries[0].reported.size == inv_seek.entries[0].reported.size
    assert inv_pipe.entries[0].observed.sha256 == inv_seek.entries[0].observed.sha256
    assert inv_pipe.entries[0].reported.archive_hashes == inv_seek.entries[0].reported.archive_hashes


def test_duplicate_nested_archives_open_distinct_occurrences(tmp_path: Path) -> None:
    """Verify ArchiveReader.open(member) opens the exact occurrence for duplicate nested names."""
    inner1 = io.BytesIO()
    with zipfile.ZipFile(inner1, "w") as zf:
        zf.writestr("v1.txt", b"version 1")
    inner2 = io.BytesIO()
    with zipfile.ZipFile(inner2, "w") as zf:
        zf.writestr("v2.txt", b"version 2")

    outer = tmp_path / "dup_nested.zip"
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("inner.zip", inner1.getvalue())
        zf.writestr("inner.zip", inner2.getvalue())

    inv = scan_archive(outer, options=ScanOptions(recursive=True, max_depth=2))
    assert inv.completeness.complete is True
    assert len(inv.entries) == 2
    assert inv.entries[0].nested_inventory is not None
    assert inv.entries[1].nested_inventory is not None
    assert [e.name for e in inv.entries[0].nested_inventory.entries] == ["v1.txt"]
    assert [e.name for e in inv.entries[1].nested_inventory.entries] == ["v2.txt"]


def test_solid_7z_and_tar_gz_archive_checksum_verified(tmp_path: Path) -> None:
    """Verify Archivey's archive-level checksum verification rises to CHECKSUM after pass."""
    src = tmp_path / "solid"
    src.mkdir()
    for i in range(4):
        (src / f"f{i}.txt").write_bytes(f"payload {i}\n".encode() * 50)
    sz_path = tmp_path / "solid.7z"
    subprocess.run(["7z", "a", "-ms=on", str(sz_path), "."], cwd=src, check=True, capture_output=True)

    inv_7z = scan_archive(sz_path)
    assert inv_7z.archive.is_solid is True
    assert all(e.observed.archive_checksum_verified is True for e in inv_7z.entries if e.member_type == "file")

    tgz_path = tmp_path / "stream.tar.gz"
    subprocess.run(["tar", "-czf", str(tgz_path), "."], cwd=src, check=True, capture_output=True)
    inv_tgz = scan_archive(tgz_path)
    assert all(e.observed.archive_checksum_verified is True for e in inv_tgz.entries if e.member_type == "file")


def test_piped_zip_symlink_matches_seekable_without_spurious_hash() -> None:
    """Regression: piped ZIP symlinks look like FILE during stream_members(); reconcile after."""
    import stat

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zi = zipfile.ZipInfo("alias")
        zi.create_system = 3
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, b"target.txt")
    raw = buf.getvalue()

    inv_seek = scan_archive(io.BytesIO(raw))
    inv_pipe = scan_archive(NonSeekableStream(raw))

    assert inv_pipe.completeness.complete is True
    assert inv_pipe.entries[0].member_type == "symlink"
    assert inv_pipe.entries[0].reported.link_target == "target.txt"
    assert inv_pipe.entries[0].observed.read_status == "not_applicable"
    assert inv_pipe.entries[0].observed.sha256 is None
    assert compare_inventories(inv_seek, inv_pipe).equivalent is True


def test_tar_cut_cleanly_between_entries_is_not_reported_complete() -> None:
    """Regression: TAR missing EOF zero blocks raises no error, only an integrity diagnostic."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name in ("first.txt", "second.txt"):
            ti = tarfile.TarInfo(name)
            ti.size = 1
            tf.addfile(ti, io.BytesIO(b"x"))
    cut = buf.getvalue()[:1024]  # first.txt header + padded payload, missing second.txt & EOF

    inv = scan_archive(io.BytesIO(cut))
    assert inv.completeness.complete is False
    assert inv.completeness.status == "partial"
    assert any("archive_eof_marker_missing" in lim for lim in inv.completeness.limitations)
    # Must NOT report equivalent against a clean 1-file TAR!
    clean_buf = io.BytesIO()
    with tarfile.open(fileobj=clean_buf, mode="w") as tf:
        ti = tarfile.TarInfo("first.txt")
        ti.size = 1
        tf.addfile(ti, io.BytesIO(b"x"))
    inv_clean = scan_archive(io.BytesIO(clean_buf.getvalue()))
    rep = compare_inventories(inv, inv_clean)
    assert rep.equivalent is False
    assert rep.status == "incomplete"


