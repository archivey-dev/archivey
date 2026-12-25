"""An ``open_archive()`` that raises leaves nothing open.

The caller gets no reader, so nobody else can close what the open had taken by then:
file handles, temporary files, child processes. One sample of each format listed below
is opened with its file failing at one read or seek after another (the first and last
eight), and with the file cut short at several places. The exception is kept while the
test looks, because its traceback keeps the frames alive: a handle that only garbage
collection would close counts as left open.
"""

from __future__ import annotations

import builtins
import io
import os
import subprocess
import tarfile
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from archivey import ArchiveyError, open_archive
from archivey.internal.streams.codecs import decoder_child

pytestmark = pytest.mark.skipif(
    not Path("/proc/self/fd").is_dir(), reason="counts open files through /proc"
)

_FIXTURES = Path(__file__).parent / "fixtures"
# The smallest whole sample of each format in the repository.
_SAMPLES = {
    "ar": "ar/gnu.a",
    "arj": "external/arj_310/garbled_m1.arj",
    "cab": "external/cab_libarchive/test_read_format_cab_filename_cp932.cab",
    "cpio": "cpio/bsd-odc.cpio",
    "deb": "deb/hello-xz.deb",
    "dmg": "external/dmg_hdiutil/hfs-UDCO.dmg",
    "lha": "external/lha_lhasa/lha_amiga_122_subdir.lzh",
    "lzo": "external/lzop/two-files.lzo",
    "makeself": "makeself/gzip-2.2.0.run",
    "rar": "corpus/rar/hardlinks.rar",
    "7z": "damaged_member/7z_lzma_2folders.7z",
    "rpm": "rpm/source.rpm",
    "squashfs": "squashfs/xz.sqfs",
    "tar.bz3": "external/bzip3/files.tar.bz3",
    "xar": "external/xar_bsdtar/xz.xar",
}
_BUILT = ("zip", "tar", "tar.gz", "tar.xz")
_CUTS = (0.05, 0.3, 0.6, 0.8, 0.95)
# Failing every call of a long open says nothing new: the first ones are detection's,
# and the last ones the reader's own.
_FAULTS_EACH_SIDE = 8


def _sample(name: str, folder: Path) -> Path:
    if name in _SAMPLES:
        return _FIXTURES / _SAMPLES[name]
    path = folder / f"sample.{name}"
    files = {f"f{i}.txt": os.urandom(3000) for i in range(3)}
    if name == "zip":
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for member, data in files.items():
                archive.writestr(member, data)
        return path
    mode: Any = {"tar": "w", "tar.gz": "w:gz", "tar.xz": "w:xz"}[name]
    with tarfile.open(path, mode) as tar:
        for member, data in files.items():
            info = tarfile.TarInfo(member)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


class _Held:
    """What the process holds: open files, entries of the temporary folder, children."""

    def __init__(self, temp: Path, children: list[subprocess.Popen[bytes]]) -> None:
        # Idle decoder processes are kept on purpose, for the next stream.
        decoder_child.POOL.close_idle()
        self.files: dict[str, str] = {}
        for entry in os.listdir("/proc/self/fd"):
            try:
                target = os.readlink(f"/proc/self/fd/{entry}")
            except OSError:
                continue  # the listing's own handle
            self.files[entry] = target
        self.temp = sorted(os.listdir(temp))
        self.children = [child.pid for child in children if child.poll() is None]

    def beyond(self, before: _Held) -> list[object]:
        files = [
            target
            for entry, target in self.files.items()
            if before.files.get(entry) != target and not target.startswith("/proc/")
        ]
        temp = [name for name in self.temp if name not in before.temp]
        return [*files, *temp, *(set(self.children) - set(before.children))]


@pytest.fixture
def held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[], _Held]]:
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    children: list[subprocess.Popen[bytes]] = []
    start = subprocess.Popen.__init__

    def noting(self: subprocess.Popen[bytes], *args: Any, **kwargs: Any) -> None:
        start(self, *args, **kwargs)
        children.append(self)

    monkeypatch.setattr(subprocess.Popen, "__init__", noting)
    yield lambda: _Held(temp, children)
    decoder_child.POOL.close_idle()


class _FileCalls:
    """Counts the reads and seeks of every file opened for reading, and fails one."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.count = 0
        self.fail_at: int | None = None
        calls = self

        class File(io.FileIO):
            def readinto(self, buffer: Any, /) -> int:
                calls.called()
                return cast("int", super().readinto(buffer))

            def readall(self) -> bytes:
                calls.called()
                return cast("bytes", super().readall())

            def seek(self, offset: int, whence: int = 0, /) -> int:
                calls.called()
                return super().seek(offset, whence)

        real_open = builtins.open

        def counting_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if mode != "rb":
                return real_open(file, mode, *args, **kwargs)
            raw = File(file)
            if args or kwargs.get("buffering", -1) == 0:
                return raw
            return io.BufferedReader(raw)

        monkeypatch.setattr(builtins, "open", counting_open)

    def called(self) -> None:
        self.count += 1
        if self.count == self.fail_at:
            raise OSError(5, "injected")


def _open_and_look(
    path: Path, held: Callable[[], _Held], streaming: bool
) -> tuple[bool, list[object]]:
    """Whether ``open_archive`` refused ``path``, and what it then left open."""
    before = held()
    try:
        reader = open_archive(path, streaming=streaming)
    except (ArchiveyError, OSError) as refusal:
        left = held().beyond(before)
        del refusal
        return True, left
    reader.close()
    return False, held().beyond(before)


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("name", [*_BUILT, *_SAMPLES])
def test_a_refused_open_leaves_nothing_open(
    name: str,
    streaming: bool,
    tmp_path: Path,
    held: Callable[[], _Held],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _sample(name, tmp_path)
    calls = _FileCalls(monkeypatch)
    try:
        open_archive(path, streaming=streaming).close()
    except ArchiveyError as exc:
        pytest.skip(f"this environment does not open {name}: {exc}")
    total = calls.count
    refused = 0
    for fail_at in range(1, total + 1):
        if _FAULTS_EACH_SIDE < fail_at <= total - _FAULTS_EACH_SIDE:
            continue
        calls.count, calls.fail_at = 0, fail_at
        was_refused, left = _open_and_look(path, held, streaming)
        refused += was_refused
        assert not left, f"read or seek {fail_at} of {total} failed"
    calls.fail_at = None
    # Some opens recover from one failed call, but not from every one.
    assert refused, "no failed read refused the open"

    data = path.read_bytes()
    cut = tmp_path / f"cut-{path.name}"
    for part in _CUTS:
        cut.write_bytes(data[: int(len(data) * part)])
        _, left = _open_and_look(cut, held, streaming)
        assert not left, f"cut to {part:.0%}"
