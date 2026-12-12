import json
import os
import subprocess
import sysconfig
from pathlib import Path
from shutil import which

from test_edge import Pipe, tar_bytes, zip_bytes

from archive_inventory.cli import main
from archive_inventory.scan import scan


def test_live_saved_and_pipe_comparisons(tmp_path: Path) -> None:
    archive = tmp_path / "demo.zip"
    archive.write_bytes(zip_bytes([("file", b"value")]))
    first = tmp_path / "first.json"
    assert main(["scan", str(archive), "--output", str(first)]) == 0
    entry_point = which("archive-inventory", path=sysconfig.get_path("scripts"))
    assert entry_point is not None
    result = subprocess.run(
        [entry_point, "scan", "-", "--json"],
        input=archive.read_bytes(),
        capture_output=True,
        check=True,
    )
    assert not result.stderr
    assert json.loads(result.stdout) == json.loads(first.read_text())
    assert main(["compare", str(first), str(first)]) == 0
    assert main(["compare", str(first), str(archive)]) == 0
    assert main(["scan", str(archive), "--output", str(archive)]) == 3
    assert archive.read_bytes() == zip_bytes([("file", b"value")])


def test_partial_and_malformed_outputs(tmp_path: Path, capsys) -> None:
    partial = tmp_path / "partial.tar"
    partial.write_bytes(tar_bytes([("file", b"prefix")])[:1024])
    inventory = tmp_path / "partial.json"
    assert main(["scan", str(partial), "--output", str(inventory)]) == 2
    assert main(["compare", str(inventory), str(inventory), "--json"]) == 2
    streams = capsys.readouterr()
    assert json.loads(streams.out)["status"] == "incomplete"
    assert not streams.err
    inventory.write_text('{"kind":"archive-inventory","schema_version":1}')
    assert main(["compare", str(inventory), str(inventory), "--json"]) == 3
    assert not capsys.readouterr().out


def test_password_missing_and_recovery(tmp_path: Path) -> None:
    import pytest

    if which("zip") is None:
        pytest.skip("fixture requires Info-ZIP")
    (tmp_path / "encrypted").write_bytes(b"secret")
    (tmp_path / "public").write_bytes(b"good")
    for inputs in (["-P", "demo", "encrypted"], ["public"]):
        subprocess.run(["zip", "-q", "example.zip", *inputs], cwd=tmp_path, check=True)
    result = scan(tmp_path / "example.zip")
    assert result["status"] == "incomplete"
    assert result["members"][0]["issues"] == [
        {"stage": "read", "code": "EncryptionError"}
    ]
    assert result["members"][1]["content"]["sha256"] is not None


def test_interrupt_and_repeat(tmp_path: Path) -> None:
    class InterruptingPipe(Pipe):
        def read(self, size: int = -1) -> bytes:
            if super(Pipe, self).tell() >= 256 << 10:
                raise KeyboardInterrupt
            return super().read(size)

    archive = tar_bytes([("ok", b"yes"), ("cut", os.urandom(4 << 20))])
    interrupted = scan(InterruptingPipe(archive))
    assert interrupted["status"] == "interrupted"
    assert interrupted["members"][0]["content"]["sha256"] is not None
    path = tmp_path / "sample.tar"
    path.write_bytes(archive)
    assert scan(path) == scan(path)
