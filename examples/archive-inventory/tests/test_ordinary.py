import hashlib
import io
import tarfile
import zipfile
from pathlib import Path

from archive_inventory.compare import compare
from archive_inventory.scan import scan


def test_equivalent_archives(tmp_path: Path) -> None:
    data = {"README": b"hello\n", "src/module.py": b"x = 1\n"}
    zip_path = tmp_path / "sample.zip"
    tar_path = tmp_path / "sample.tar.gz"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as output:
        for name, body in data.items():
            output.writestr(name, body)
    with tarfile.open(tar_path, "w:gz") as output:
        for name, body in reversed(list(data.items())):
            item = tarfile.TarInfo(name)
            item.size = len(body)
            output.addfile(item, io.BytesIO(body))
    a, b = scan(zip_path), scan(tar_path)
    for inventory in (a, b):
        assert inventory["status"] == "complete"
        assert {m["name"]: m["content"]["sha256"] for m in inventory["members"]} == {
            name: hashlib.sha256(body).hexdigest() for name, body in data.items()
        }
    assert compare(a, b, content_only=True)["status"] == "identical"
