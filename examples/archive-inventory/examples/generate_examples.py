"""Reproducible fixture and example output generator for archive-inventory."""

from __future__ import annotations

import io
import tarfile
import tempfile
import zipfile
from pathlib import Path

from archive_inventory.compare import CompareOptions, compare_inventories
from archive_inventory.scanner import ScanOptions, scan_archive


def generate_examples(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # Build v1.zip (with a nested archive) and v2.tar.gz (with an edit, rename, add, remove)
        inner_buf = io.BytesIO()
        with zipfile.ZipFile(inner_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manual.txt", b"Release manual v1\n")

        v1_zip = tmp / "release-v1.zip"
        with zipfile.ZipFile(v1_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("README.md", b"# Demo Release v1\n")
            zf.writestr("config/settings.json", b'{"debug": false}\n')
            zf.writestr("legacy.txt", b"deprecated file\n")
            zf.writestr("docs.zip", inner_buf.getvalue())

        v2_tgz = tmp / "release-v2.tar.gz"
        with tarfile.open(v2_tgz, "w:gz") as tf:
            for name, data in [
                ("README.md", b"# Demo Release v2\n"),
                ("etc/settings.json", b'{"debug": false}\n'),
                ("CHANGELOG.md", b"## v2\n- Moved settings\n"),
                ("docs.zip", inner_buf.getvalue()),
            ]:
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                ti.mtime = 1700000000
                ti.mode = 0o644
                tf.addfile(ti, io.BytesIO(data))

        inv_v1 = scan_archive(v1_zip, options=ScanOptions(recursive=True, max_depth=2))
        inv_v2 = scan_archive(v2_tgz, options=ScanOptions(recursive=True, max_depth=2))
        cmp_report = compare_inventories(inv_v1, inv_v2, options=CompareOptions(mode="content"))

        (out_dir / "sample_inventory_v1.json").write_text(inv_v1.to_json() + "\n", encoding="utf-8")
        (out_dir / "sample_inventory_v2.json").write_text(inv_v2.to_json() + "\n", encoding="utf-8")
        (out_dir / "sample_comparison.json").write_text(cmp_report.to_json() + "\n", encoding="utf-8")


if __name__ == "__main__":
    generate_examples(Path(__file__).parent)
    print("Generated sample inventories and comparison JSON.")
