"""The content checks archivey keeps for a format a package of its own reads
(``internal/hint_checks.py``): a file they find is the same format with the package,
without it, and where a policy bars it (plugin-platform ruling R13)."""

from __future__ import annotations

import gzip
import os
import subprocess
import sys
from pathlib import Path

import pytest

from archivey import ArchiveFormat, StreamFormat
from archivey.detection import DetectionConfidence
from archivey.internal.hint_checks import binary_cpio
from tests.conftest import requires

BINARY = Path(__file__).parent / "fixtures" / "cpio" / "gnu-bin.cpio"
CPIO = ArchiveFormat("cpio")
CPIO_GZ = ArchiveFormat("cpio", StreamFormat.GZIP)


def test_the_binary_cpio_check_answers_with_a_verdict() -> None:
    """It knows yes from no, so it answers a match or no."""
    data = BINARY.read_bytes()
    assert binary_cpio(data) is DetectionConfidence.PROBABLE
    swapped = bytearray(data[: 26 + 64])
    swapped[:26:2], swapped[1:26:2] = data[1:26:2], data[:26:2]
    assert binary_cpio(bytes(swapped)) is DetectionConfidence.PROBABLE
    assert binary_cpio(data[:25]) is DetectionConfidence.REJECTED
    assert binary_cpio(b"\xc7\x71" + b"\0" * 30) is DetectionConfidence.REJECTED
    assert binary_cpio(b"not a cpio archive at all") is DetectionConfidence.REJECTED


_SCRIPT = """
import sys
import archivey
from archivey import ArchiveyConfig, FormatPolicy

path, named, barred = sys.argv[1], sys.argv[2] == "named", sys.argv[3] == "barred"
config = ArchiveyConfig(
    always_probe_content=not named,
    formats=FormatPolicy(providers={"archivey"} if barred else None),
)
info = archivey.detect_format(path, config=config)
print(info.format.container.value, info.format.stream.value, info.detected_by)
try:
    with archivey.open_archive(path, config=config) as reader:
        print(len(reader.members()))
except archivey.ArchiveyError as exc:
    print(type(exc).__name__, exc)
"""


@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gzip"])
@pytest.mark.parametrize("name", ["named", "unnamed"])
@pytest.mark.parametrize(
    "install",
    [
        pytest.param("package", marks=requires("archivey_package_formats")),
        pytest.param("barred", marks=requires("archivey_package_formats")),
        "not-loaded",
    ],
)
def test_a_binary_cpio_is_one_format_on_every_install(
    tmp_path: Path, compressed: bool, name: str, install: str
) -> None:
    data = BINARY.read_bytes()
    if compressed:
        data = gzip.compress(data, mtime=0)
    suffix = (".cpio.gz" if compressed else ".cpio") if name == "named" else ""
    path = tmp_path / f"initrd{suffix}"
    path.write_bytes(data)
    printed = subprocess.run(
        [sys.executable, "-c", _SCRIPT, str(path), name, install],
        env={
            **os.environ,
            "ARCHIVEY_PLUGIN_AUTOLOAD": "0" if install == "not-loaded" else "1",
        },
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    fmt = CPIO_GZ if compressed else CPIO
    assert printed[0] == f"{fmt.container.value} {fmt.stream.value} content_probe"
    if install == "package":
        assert printed[1:] == ["13"]
    else:
        error = (
            "UnsupportedFeatureError"
            if install == "barred"
            else "PackageNotInstalledError"
        )
        assert printed[1].startswith(error)
        assert "archivey-package-formats" in printed[1]
