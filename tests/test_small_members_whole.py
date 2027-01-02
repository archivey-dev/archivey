"""Small members read in one step: ``read()`` and a pass's ``SmallMemberStream``.

The step (``BaseArchiveReader._whole_small_member``) is a shortcut, so most tests make
the same calls with it and without it (``_without``) and compare what a caller sees:
bytes, errors, levels and diagnostics. ``test_zip_small_member_fast_path.py`` compares
many more damaged ZIPs, through this step and the one inside the ordinary open.
"""

from __future__ import annotations

import gc
import gzip
import io
import lzma
import random
import re
import shutil
import struct
import sys
import tarfile
import threading
import zipfile
import zlib
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveMember,
    ArchiveReader,
    ArchiveyConfig,
    ArchiveyUsageError,
    DiagnosticCode,
    DiagnosticPolicy,
    ResourceLimitError,
    open_archive,
)
from archivey.config import (
    AcceleratorMode,
    DecoderLimits,
    PartialDataRecovery,
    SpoolLimits,
)
from archivey.exceptions import SourceChangedError
from archivey.internal.backends.sevenzip.pipeline import KeptBlock
from archivey.internal.backends.sevenzip.reader import SevenZipReader
from archivey.internal.backends.tar import kept_start
from archivey.internal.backends.tar.reader import TarReader
from archivey.internal.backends.zip.reader import ZipReader
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.reader_state import LifecycleState
from archivey.internal.solid_opens import SolidRun
from archivey.internal.streams.archive_stream import ArchiveStreamImpl
from archivey.internal.streams.small_member_stream import (
    _ORDINARY_STATE,
    SmallMemberStream,
    _Loaded,
)
from archivey.types import SourceProgress, Verification
from tests.sevenzip_salvage_util import write_7z
from tests.test_backend_contract import _reader_classes

_FILES = {
    "a.txt": b"hello " * 50,
    "empty": b"",
    "d/one": b"x",
    "d/b.bin": random.Random(7).randbytes(700),
    "large": random.Random(8).randbytes(1_050_000),
    "last": b"the last file",
}
_FILE_BY_FILE = ["zip", "tar", "7z"]
_READ_LATE = [*_FILE_BY_FILE, "7z solid", "7z stored"]
#: Compressed TARs keep what the listing decoded: a read then asks the source nothing.
_KINDS = [*_READ_LATE, "tar.gz", "tar.xz"]


def _archive(kind: str, files: dict[str, bytes] = _FILES) -> bytes:
    if kind == "7z":
        return write_7z(files, stored=("d/one", "last"))
    if kind.startswith("7z"):
        # "large" is over the limit for one file, which would rule its folder out.
        alone = [name for name in ("large", "last") if name in files]
        stored = tuple(files) if kind == "7z stored" else ()
        return write_7z(files, solid=True, alone=alone, stored=stored)
    if kind == "tar.gz":
        return gzip.compress(_archive("tar", files), mtime=0)
    if kind == "tar.xz":
        return lzma.compress(_archive("tar", files))
    buf = io.BytesIO()
    if kind == "zip":
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in files.items():
                zf.writestr(name, data)
    else:
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _without(m: pytest.MonkeyPatch) -> None:
    """Leave every member to the ordinary open."""
    m.setattr(BaseArchiveReader, "_SMALL_MEMBER_SIZE", -1)
    # 7z's own pass picks its stream by the folder, whatever the size limit.
    m.setattr(SevenZipReader, "_is_one_step_folder", lambda self, index: False)


def _served(m: pytest.MonkeyPatch) -> list[str]:
    """The names of the members the step returns, filled as it does."""
    names: list[str] = []
    real = BaseArchiveReader._whole_small_member

    def spy(self: BaseArchiveReader, member: ArchiveMember, **how: Any) -> bytes | None:
        data = real(self, member, **how)
        if data is not None:
            names.append(member.name)
        return data

    m.setattr(BaseArchiveReader, "_whole_small_member", spy)
    return names


def _attempt(fn: Callable[[], object]) -> object:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - the error is what is compared
        return type(exc).__name__, str(exc)


def _outcome(data: bytes, config: ArchiveyConfig | None = None) -> list[object]:
    """What a caller sees of ``data``: by a pass over it, a pass after a listing, a pass
    with sized reads, and by name."""
    config = config or ArchiveyConfig()
    seen: list[object] = []

    def run(use: Callable[[ArchiveReader], None]) -> None:
        def attempt() -> None:
            with open_archive(io.BytesIO(data), config=config) as ar:
                use(ar)
                counts = dict(ar.diagnostics.counts)
                if ar.format is ArchiveFormat.SEVEN_Z:
                    # ``by_name`` goes back in a folder, which is no second decode for
                    # one kept in memory. ``test_a_second_decode_is_reported``
                    # compares the reports where it is one.
                    counts.pop(DiagnosticCode.SOLID_OPEN_REDECOMPRESSES, None)
                seen.append(sorted((c.value, n) for c, n in counts.items()))

        seen.append(_attempt(attempt))

    def a_pass(ar: ArchiveReader, reads: Callable[[int], list[int]]) -> None:
        for member, stream in ar.stream_members():
            if stream is not None:
                for n in reads(member.size or 0):
                    seen.append(_attempt(lambda s=stream, n=n: s.read(n)))
                    seen.append(_attempt(stream.tell))
                seen.append(_attempt(lambda s=stream: s.verified))
            seen.append((member.name, member.verified, member.verifiable))

    def by_name(ar: ArchiveReader) -> None:
        for member in ar.members():
            if member.is_file:
                seen.append(_attempt(lambda m=member: ar.read(m)))
                seen.append((member.name, member.verified, member.verifiable))
                seen.append(_attempt(lambda m=member: ar.read(m.name)))

    run(lambda ar: a_pass(ar, lambda size: [-1, -1]))
    run(lambda ar: (ar.members(), a_pass(ar, lambda size: [-1, -1]))[1])
    run(lambda ar: a_pass(ar, lambda size: [size, 5, -1]))
    run(lambda ar: a_pass(ar, lambda size: [size + 1, 0, 5]))
    run(lambda ar: a_pass(ar, lambda size: [0, 5, -1, 5]))
    run(by_name)
    return seen


@pytest.mark.parametrize("kind", _KINDS)
def test_the_step_reads_small_files_only(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = [name for name in _FILES if name != "large"]
    served = _served(monkeypatch)
    with open_archive(io.BytesIO(_archive(kind))) as ar:
        got = {m.name: s.read() for m, s in ar.stream_members() if s is not None}
        assert got == _FILES
        # The last file of a TAR is not judged until the listing ends (below).
        assert set(served) >= set(small[:-1])
        assert "large" not in served
        served.clear()
        ar.members()
        assert {name: ar.read(name) for name in _FILES} == _FILES
        assert served == small


@pytest.mark.parametrize("content", ["random", "text"])
@pytest.mark.parametrize("kind", _FILE_BY_FILE)
def test_files_of_the_limit_itself_are_read_in_one_step(
    kind: str, content: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A size that is a power of two is a common one. Random data does not compress, so
    its DEFLATE stream is a little longer than the file."""
    limit = BaseArchiveReader._SMALL_MEMBER_SIZE
    draw = random.Random(9)
    files = {
        f"{size}": draw.randbytes(size)
        if content == "random"
        else (b"some text, " * (size // 11 + 1))[:size]
        for size in (65_536, limit - 1, limit, limit + 1)
    }
    served = _served(monkeypatch)
    with open_archive(io.BytesIO(_archive(kind, files))) as ar:
        for member in ar.members():
            assert ar.read(member) == files[member.name]
        assert served == list(files)[:-1]
        served.clear()
        for member, stream in ar.stream_members():
            assert stream is not None
            assert stream.read() == files[member.name]
        assert served == list(files)[:-1]


def test_open_reads_a_zip_file_of_its_limit_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draw = random.Random(9)
    files = {f"{size}": draw.randbytes(size) for size in (65_535, 65_536, 65_537)}
    opened: list[str] = []
    real = ZipReader._open_codec_member

    def spy(self: ZipReader, loc: Any, member: ArchiveMember, ahead: Any) -> Any:
        opened.append(member.name)
        return real(self, loc, member, ahead)

    monkeypatch.setattr(ZipReader, "_open_codec_member", spy)
    with open_archive(io.BytesIO(_archive("zip", files))) as ar:
        for member in ar.members():
            with ar.open(member) as stream:
                assert stream.read(10) == files[member.name][:10]
                assert stream.read() == files[member.name][10:]
    assert opened == ["65537"]


def test_open_reads_a_zip_file_with_zip64_sizes_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The local header that ``ZipFile.open(..., force_zip64=True)`` writes."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf, zf.open("a", "w", force_zip64=True) as out:
        out.write(b"some data")

    def refuse(*args: object) -> None:
        raise AssertionError("opened through the codec layer")

    monkeypatch.setattr(ZipReader, "_open_codec_member", refuse)
    buf.seek(0)
    with open_archive(buf) as ar, ar.open("a") as stream:
        assert stream.read() == b"some data"


@pytest.mark.parametrize("kind", _KINDS)
def test_an_intact_archive_reads_the_same(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _archive(kind)
    fast = _outcome(data)
    with monkeypatch.context() as m:
        _without(m)
        assert fast == _outcome(data)


@pytest.mark.parametrize("kind", _KINDS)
def test_a_damaged_archive_reads_the_same(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {name: data for name, data in _FILES.items() if name != "large"}
    data = _archive(kind, files)
    rng = random.Random(11)
    copies = [data[: rng.randrange(1, len(data))] for _ in range(40)]
    for _ in range(80):
        damaged = bytearray(data)
        damaged[rng.randrange(len(data))] ^= 1 << rng.randrange(8)
        copies.append(bytes(damaged))
    for copy in copies:
        fast = _outcome(copy)
        with monkeypatch.context() as m:
            _without(m)
            assert fast == _outcome(copy)


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize(
    "config",
    [
        ArchiveyConfig(use_rapidgzip=AcceleratorMode.OFF),
        ArchiveyConfig(recover_partial_data=PartialDataRecovery.ALL),
        ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT),
        ArchiveyConfig(decoder_limits=DecoderLimits(max_nest_decoded_bytes=900)),
    ],
    ids=["no rapidgzip", "partial data", "strict", "decoded cap"],
)
def test_a_configured_reader_reads_the_same(
    kind: str, config: ArchiveyConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _archive(kind)
    fast = _outcome(data, config)
    with monkeypatch.context() as m:
        _without(m)
        assert fast == _outcome(data, config)


@pytest.mark.parametrize("kind", _KINDS)
def test_reads_near_the_ratio_limit_are_the_same(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Members under the activation threshold add up to a total over it."""
    data = _archive(kind, {f"f{i}": b"\0" * 1000 for i in range(30)})
    refused = 0
    for ratio in (0.1, 0.5, 2.0, 50.0):
        limits = DecoderLimits(max_ratio=ratio, ratio_activation_threshold=5000)
        config = ArchiveyConfig(decoder_limits=limits)
        fast = _outcome(data, config)
        refused += any(ResourceLimitError.__name__ in str(seen) for seen in fast)
        with monkeypatch.context() as m:
            _without(m)
            assert fast == _outcome(data, config)
    # A TAR's own bytes are never more than the archive.
    assert (refused == 0) is (kind == "tar")


@pytest.mark.parametrize("kind", _KINDS)
def test_a_read_with_a_cap_is_the_same(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def outcome() -> list[object]:
        seen: list[object] = []
        with open_archive(io.BytesIO(_archive(kind))) as ar:
            for m in ar.members():
                size = m.size or 0
                for cap in (size - 1, size, size + 1):
                    seen.append(_attempt(lambda m=m, c=cap: ar.read(m, max_bytes=c)))
                    seen.append(m.verified)
        return seen

    served = _served(monkeypatch)
    fast = outcome()
    assert served.count("a.txt") == 2
    assert ResourceLimitError.__name__ in str(fast)
    _without(monkeypatch)
    assert fast == outcome()


class _FailsOnce(io.BytesIO):
    """Raises ``error``, once it is set, for the first read that takes the byte
    ``at``."""

    error: Exception | None = None
    at = 0

    def read(self, size: int | None = -1, /) -> bytes:
        size = -1 if size is None else size
        if self.error is not None and (size < 0 or self.tell() + size > self.at):
            error, self.error = self.error, None
            raise error
        return super().read(size)


@pytest.mark.parametrize("kind", _READ_LATE)
@pytest.mark.parametrize("how", ["read", "pass", "pass, by size"])
@pytest.mark.parametrize("where", ["header", "name", "data"])
# An ordinary ZIP open reads the data too, up to 64 KiB.
@pytest.mark.parametrize("size", [300, 70_000])
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(lambda: ValueError("boom"), id="value"),
        pytest.param(lambda: OSError(5, "boom"), id="os"),
        pytest.param(lambda: EOFError("short"), id="eof"),
        pytest.param(lambda: SourceChangedError("changed"), id="changed"),
    ],
)
def test_a_source_that_fails_once_is_not_read_again_unasked(
    kind: str,
    size: int,
    how: str,
    where: str,
    error: Callable[[], Exception],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The error reaches the caller, as the ordinary read words it. The step does not
    take it for a doubt, read again and hide it. A later read of the stream raises it
    again or goes on as the ordinary stream does."""
    # Stored in the ZIP too, so that the place of the data is known.
    content = random.Random(3).randbytes(size)
    data = _archive(kind, {"a.txt": content, "b": b"more"})
    # The first local header is the first thing in the ZIP.
    at = {"header": 0, "name": 32, "data": data.index(content[:50]) + 10}[where]

    def outcome() -> object:
        source = _FailsOnce(data)
        source.at = at
        with open_archive(source) as ar:
            ar.members()
            if how == "read":
                source.error = error()
                failed = _attempt(lambda: ar.read("a.txt"))
                assert ar.read("a.txt") == content
                return failed
            n = -1 if how == "pass" else len(content)
            for member, stream in ar.stream_members():
                assert stream is not None
                source.error = error()
                seen = [_attempt(lambda s=stream: s.read(n)) for _ in range(3)]
                return *seen, _attempt(stream.tell), member.verified, stream.verified
        return None

    fast = outcome()
    assert isinstance(fast, tuple)
    _without(monkeypatch)
    assert fast == outcome()


@pytest.mark.parametrize("how", ["read", "pass"])
@pytest.mark.parametrize("state", ["closed", "callback-raised"])
@pytest.mark.parametrize("one_step", [True, False])
@pytest.mark.parametrize("kind", ["tar", "7z"])
def test_an_empty_file_does_not_touch_the_source(
    kind: str, one_step: bool, state: str, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not one_step:
        _without(monkeypatch)
    armed = False

    def on_read(progress: SourceProgress) -> None:
        if armed:
            raise ZeroDivisionError

    source = io.BytesIO(_archive(kind, {"a": b"x" * 10, "empty": b"", "b": b"y"}))
    with open_archive(source, on_source_read=on_read, source_read_step=0) as reader:
        reader.members()
        if state == "closed":
            source.close()
        else:
            armed = True
            with pytest.raises(ZeroDivisionError):
                reader.read("a")
        if how == "read":
            assert reader.read("empty") == b""
        else:
            for member, stream in reader.stream_members(["empty"]):
                assert stream is not None
                assert (member.name, stream.read()) == ("empty", b"")


def _with_listed_name(data: bytes, name: bytes) -> bytes:
    """``data`` with the first directory entry's name, one byte long, replaced."""
    entry, end = data.index(b"PK\x01\x02"), data.index(b"PK\x05\x06")
    more = len(name) - 1
    out = bytearray(data)
    size = int.from_bytes(out[end + 12 : end + 16], "little") + more
    out[end + 12 : end + 16] = size.to_bytes(4, "little")
    out[entry + 28 : entry + 30] = len(name).to_bytes(2, "little")
    out[entry + 46 : entry + 47] = name
    return bytes(out)


@pytest.mark.parametrize("listed", [b"a", b"a-long"])
@pytest.mark.parametrize("extra", [b"", b"\xfe\xca\x04\x00abcd"])
def test_bytes_after_a_zip_member_need_not_be_readable(
    extra: bytes, listed: bytes
) -> None:
    """The step reads up to the data's last byte and no further: here a data descriptor
    follows it, and the source fails there. Also when the directory's name is longer
    than the local header's."""

    class _Pipe(io.BytesIO):
        def seekable(self) -> bool:
            return False

        def seek(self, offset: int, whence: int = 0, /) -> int:
            raise io.UnsupportedOperation("seek")

        def tell(self) -> int:
            raise io.UnsupportedOperation("tell")

    class _BadAfter(io.BytesIO):
        end: int | None = None

        def read(self, size: int | None = -1, /) -> bytes:
            size = -1 if size is None else size
            if self.end is not None and (size < 0 or self.tell() + size > self.end):
                raise OSError(5, "unreadable")
            return super().read(size)

    buf = _Pipe()
    with zipfile.ZipFile(buf, "w") as zf:
        info = zipfile.ZipInfo("a")
        info.extra = extra
        zf.writestr(info, b"hello")
        zf.writestr("b", b"world")
    data = buf.getvalue()
    if listed != b"a":
        data = _with_listed_name(data, listed)
    source = _BadAfter(data)
    with open_archive(source) as ar:
        ar.members()
        source.end = data.index(b"hello") + 5
        assert ar.read(listed.decode()) == b"hello"
        for _, stream in ar.stream_members():
            assert stream is not None
            assert stream.read() == b"hello"
            break


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("n", [sys.maxsize + 1, -sys.maxsize - 2])
def test_a_size_no_stream_takes_reads_nothing(kind: str, n: int) -> None:
    with open_archive(io.BytesIO(_archive(kind, {"a": b"hello"}))) as ar:
        for _, stream in ar.stream_members():
            assert stream is not None
            with pytest.raises(OverflowError):
                stream.read(n)
            assert stream.read(sys.maxsize) == b"hello"


def test_members_a_pass_skips_count_toward_the_ratio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TAR member counts at its size, read or not, so a link read later is judged
    against the same total."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for i in range(10):
            info = tarfile.TarInfo(f"f{i}")
            info.size = 1000
            tf.addfile(info, io.BytesIO(bytes(1000)))
        link = tarfile.TarInfo("link")
        link.type, link.linkname = tarfile.LNKTYPE, "f0"
        tf.addfile(link)
    limits = DecoderLimits(max_ratio=0.5, ratio_activation_threshold=100)

    def outcome() -> object:
        config = ArchiveyConfig(decoder_limits=limits)
        with open_archive(io.BytesIO(buf.getvalue()), config=config) as ar:
            for _ in ar.stream_members():
                pass
            return _attempt(lambda: ar.read("link"))

    fast = outcome()
    assert "11000 bytes" in str(fast)
    _without(monkeypatch)
    assert fast == outcome()


def test_racing_reads_do_not_share_the_room_under_the_ratio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _archive("zip", {"m0": bytes(900), "m1": bytes(900)})
    limits = DecoderLimits(max_ratio=1.5, ratio_activation_threshold=1000)
    both_decoded = threading.Barrier(2, timeout=30)
    results: dict[str, object] = {}
    with open_archive(
        io.BytesIO(data),
        config=ArchiveyConfig(decoder_limits=limits),
        concurrent_operations=True,
    ) as ar:
        ar.members()
        real = type(ar)._small_member_data

        def together(self: BaseArchiveReader, member: ArchiveMember) -> bytes | None:
            got = real(self, member)
            both_decoded.wait()
            return got

        monkeypatch.setattr(type(ar), "_small_member_data", together)

        def read(name: str) -> None:
            results[name] = _attempt(lambda: ar.read(name))

        threads = [threading.Thread(target=read, args=(n,)) for n in ("m0", "m1")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    refused = [r for r in results.values() if r != bytes(900)]
    assert len(refused) == 1
    assert ResourceLimitError.__name__ in str(refused[0])


def test_a_member_past_the_directory_is_refused_by_every_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two entries point into the archive comment, where whole members are: the upper
    one does not give the lower one room."""
    whole = _archive("zip", {"x": b"real", "evil": b"in the comment", "pad": b"pad"})
    with zipfile.ZipFile(io.BytesIO(whole)) as zf:
        infos, cd_start = zf.infolist(), zf.start_dir
    split = infos[1].header_offset
    hidden = whole[split:cd_start]
    directory, end = bytearray(whole[cd_start:-22]), bytearray(whole[-22:])
    moved_by = len(directory) + 22
    at = 0
    for info in infos:
        if info.header_offset >= split:
            offset = info.header_offset + moved_by
            directory[at + 42 : at + 46] = offset.to_bytes(4, "little")
        at += 46 + len(info.filename)
    end[16:20] = split.to_bytes(4, "little")
    end[20:22] = len(hidden).to_bytes(2, "little")
    data = whole[:split] + directory + end + hidden
    assert zipfile.ZipFile(io.BytesIO(data)).read("evil") == b"in the comment"

    fast = _outcome(data)
    assert b"in the comment" not in fast
    assert "Absurd local-header offset" in str(fast)
    _without(monkeypatch)
    assert fast == _outcome(data)


def _count_decoders(m: pytest.MonkeyPatch) -> list[KeptBlock]:
    """The small solid folders read into memory, filled as they are."""
    made: list[KeptBlock] = []
    real = KeptBlock.of.__func__  # type: ignore[attr-defined]

    def of(cls: type[KeptBlock], *args: Any, **kwargs: Any) -> KeptBlock | None:
        block = real(cls, *args, **kwargs)
        if block is not None:
            made.append(block)
        return block

    m.setattr(KeptBlock, "of", classmethod(of))
    return made


def test_a_small_solid_folder_is_decoded_once(monkeypatch: pytest.MonkeyPatch) -> None:
    files = {f"f{i}": random.Random(i).randbytes(10_000) for i in range(50)}
    made = _count_decoders(monkeypatch)
    with open_archive(io.BytesIO(write_7z(files, solid=True))) as ar:
        members = ar.members()
        assert ar.read("f0") == files["f0"]
        # Not far past what the read needed.
        assert len(made[0]._data) <= 2 * KeptBlock._STEP
        random.Random(1).shuffle(members)
        for member in members:
            assert ar.read(member) == files[member.name]
        for member, stream in ar.stream_members():
            assert stream is not None
            assert stream.read(3) == files[member.name][:3]
        with ar.open("f3") as stream:
            assert stream.read() == files["f3"]
        assert len(made) == 1
        # Nothing was decoded again, so nothing says so.
        assert ar.diagnostics.total_count == 0
        assert made[0]._decoder is None and made[0]._packed == b""


@pytest.mark.parametrize(
    "files",
    [
        {"a": b"small", "b": bytes(BaseArchiveReader._SMALL_MEMBER_SIZE + 1)},
        {f"{i}": random.Random(i).randbytes(1024 * 1024) for i in range(9)},
    ],
    ids=["a large file", "a large folder"],
)
def test_a_solid_folder_over_a_limit_is_left_to_the_ordinary_stream(
    files: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its files share one decoder: a read of each from the start would decode the ones
    before it again."""
    served = _served(monkeypatch)
    with open_archive(io.BytesIO(write_7z(files, solid=True))) as ar:
        assert [s.read() for _, s in ar.stream_members() if s] == list(files.values())
        assert [ar.read(name) for name in files] == list(files.values())
    assert served == []


def test_a_solid_folder_damaged_midway_is_decoded_once_from_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The files before the damage are served, and the rest left to the ordinary stream
    without a new try for each."""
    files = {f"f{i:02}": random.Random(i).randbytes(20_000) for i in range(20)}
    # Random bytes are stored in LZMA2 chunks, so a bit of data harms one file only. A
    # chunk header of 0x70 is refused.
    data = bytearray(write_7z(files, solid=True, block_size=50_000))
    at = data.index(files["f10"][:50], 32)
    chunk = data.rindex(b"\x01", 32, at)
    data[chunk] = 0x70
    made = _count_decoders(monkeypatch)
    served = _served(monkeypatch)
    fast = _outcome(bytes(data))
    assert "f00" in served and "f19" not in served
    assert len(made) <= 6  # One for each reader of ``_outcome``.
    _without(monkeypatch)
    assert fast == _outcome(bytes(data))


def _open_and_read(ar: ArchiveReader, name: str) -> bytes:
    with ar.open(name) as stream:
        return stream.read()


_TWO_FOLDERS = {f"{f}{i}": bytes([i]) * 10_000 for f in "ab" for i in range(4)}


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("call", ["read", "open"])
@pytest.mark.parametrize(
    ("order", "again"),
    [
        ("a1 b1 a2 b2 a3 b3", True),
        ("a1 b1 a1", True),
        ("a0 b0 a0 b0", False),
        ("a0 a1 a2 a3 b0 b1 b2 b3 a0 a1 a2 a3", False),
        ("a0 a1 b0 a2 a3", True),
        ("pass a2 b2", False),
        ("a2 pass b2", False),
        ("a1 pass a2", True),
        # Kept a second time, and read on where the first time a file was skipped.
        ("a0 a2 b0 a0 a1", True),
        ("a0 a2 b0 a0 a2", True),
        ("a0 a1 b0 a0 a1 a2", False),
        ("a1 b0 a0", True),
    ],
)
def test_a_second_decode_is_reported(
    order: str, again: bool, call: str, raises: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only one folder is kept, so a read of the one before it decodes that again. It is
    reported, and refused, as for the ordinary stream."""
    data = write_7z(_TWO_FOLDERS, folder_of=lambda name: name[0])
    code = DiagnosticCode.SOLID_OPEN_REDECOMPRESSES
    policy = DiagnosticPolicy(raise_on={code} if raises else set())

    def outcome() -> list[object]:
        seen: list[object] = []
        with open_archive(
            io.BytesIO(data), config=ArchiveyConfig(diagnostic_policy=policy)
        ) as ar:
            ar.members()
            for name in order.split():
                if name == "pass":
                    seen.append([s.read() for _, s in ar.stream_members() if s])
                elif call == "read":
                    seen.append(_attempt(lambda n=name: ar.read(n)))
                else:
                    seen.append(_attempt(lambda n=name: _open_and_read(ar, n)))
            seen.append(ar.diagnostics.counts.get(code, 0))
        return seen

    served = _served(monkeypatch)
    fast = outcome()
    assert served
    assert (fast[-1] == 1) is again
    _without(monkeypatch)
    # How much is decoded again can differ: the ordinary open that takes over from the
    # block has no decoder to go on from.
    amount = re.compile(r"\d+ bytes")
    assert amount.sub("N bytes", repr(fast)) == amount.sub("N bytes", repr(outcome()))


def test_a_second_decode_is_reported_after_a_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another thread's read drops the block just after it served this one's."""
    data = write_7z(_TWO_FOLDERS, folder_of=lambda name: name[0])
    real = KeptBlock.read
    with open_archive(io.BytesIO(data), concurrent_operations=True) as ar:
        ar.members()

        def read(self: KeptBlock, start: int, size: int) -> bytes | None:
            monkeypatch.setattr(KeptBlock, "read", real)
            got = real(self, start, size)
            other = threading.Thread(target=ar.read, args=("b0",))
            other.start()
            other.join(30)
            return got

        monkeypatch.setattr(KeptBlock, "read", read)
        assert ar.read("a1") == _TWO_FOLDERS["a1"]
        assert ar.diagnostics.total_count == 0
        assert ar.read("a0") == _TWO_FOLDERS["a0"]
        assert ar.diagnostics.counts == {DiagnosticCode.SOLID_OPEN_REDECOMPRESSES: 1}


def test_a_second_decode_is_reported_when_the_block_goes_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another thread's read drops the block as this one's read starts."""
    data = write_7z(_TWO_FOLDERS, folder_of=lambda name: name[0])
    with open_archive(io.BytesIO(data), concurrent_operations=True) as ar:
        assert isinstance(ar, SevenZipReader)
        ar.members()
        ar.read("a0")
        real = ar._solid_opens.decodes_again
        judged: list[bool] = []

        def judge(run: SolidRun) -> bool:
            judged.append(True)
            if len(judged) == 1:
                other = threading.Thread(target=ar.read, args=("b0",))
                other.start()
                other.join(30)
            return real(run)

        monkeypatch.setattr(ar._solid_opens, "decodes_again", judge)
        assert ar.read("a1") == _TWO_FOLDERS["a1"]
        reported = ar.diagnostics.counts
        # Its block still served it, so nothing was decoded again. The next one's is
        # new.
        assert not reported
        assert ar.read("a2") == _TWO_FOLDERS["a2"]
        assert ar.diagnostics.counts == {DiagnosticCode.SOLID_OPEN_REDECOMPRESSES: 1}


@pytest.mark.parametrize("held", [False, True])
def test_one_decoder_is_kept(held: bool) -> None:
    """A block that is not decoded to its end goes when another folder is decoded, and
    when the stream of another folder leaves its decoder."""
    small = {f"a{i}": random.Random(i).randbytes(100_000) for i in range(8)}
    files = {**small, "c0": bytes(2 << 20), "c1": b"c"}
    data = write_7z(files, folder_of=lambda name: name[0])
    with open_archive(io.BytesIO(data), concurrent_operations=held) as ar:
        assert isinstance(ar, SevenZipReader)
        ar.members()
        if not held:
            ar.read("a0")
            assert ar._kept_block is not None and ar._kept_block.block.has_decoder
        with ar.open("c0") as stream:
            assert ar._kept_block is None
            stream.read(10)
            if held:
                ar.read("a0")
                assert ar._kept_block is not None
        assert ar._kept_block is None
        assert ar._kept_folder is not None
        ar.read("a7")
        assert ar._kept_folder is None
        assert ar.diagnostics.total_count == 1  # a0 was decoded again.


def test_a_closed_reader_keeps_no_solid_folder() -> None:
    with open_archive(io.BytesIO(_archive("7z solid"))) as ar:
        assert isinstance(ar, SevenZipReader)
        ar.members()
        ar.read("a.txt")
        assert ar._kept_block is not None
    assert ar._kept_block is None


@pytest.mark.parametrize("kind", _KINDS)
def test_a_source_the_caller_closed_is_refused_from_memory_too(kind: str) -> None:
    source = io.BytesIO(_archive(kind))
    with open_archive(source) as ar:
        ar.members()
        assert ar.read("a.txt") == _FILES["a.txt"]
        source.close()
        with pytest.raises(ArchiveyUsageError, match="has been closed"):
            ar.read("d/one")
        with (
            pytest.raises(ArchiveyUsageError, match="has been closed"),
            ar.open("d/one") as opened,
        ):
            opened.read()
        # The pass is the last use: the error ends it.
        for _, stream in ar.stream_members():
            assert stream is not None
            with pytest.raises(ArchiveyUsageError, match="has been closed"):
                stream.read()
            break


def test_a_7z_file_alone_ends_the_decode_another_folder_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read of a file in a folder of its own closes the decoder kept for a solid one,
    however it is read: the next file of the solid folder starts it over, and says so."""
    files = {name: random.Random(name).randbytes(20_000) for name in ("a1", "a2")}
    # One file over the limit leaves the solid folder to its decoder.
    files["a3"] = bytes(BaseArchiveReader._SMALL_MEMBER_SIZE + 1)
    data = write_7z({**files, "y": b"alone"}, solid=True, alone=("y",))

    def outcome() -> tuple[list[bytes], dict[str, int]]:
        with open_archive(io.BytesIO(data)) as ar:
            read = [ar.read(name) for name in ("a1", "y", "a2")]
            return read, {c.value: n for c, n in ar.diagnostics.counts.items()}

    served = _served(monkeypatch)
    fast = outcome()
    assert served == ["y"]
    assert fast[1] == {"solid_open_redecompresses": 1}
    _without(monkeypatch)
    assert fast == outcome()


@pytest.mark.parametrize("stored", [(), ("a",)], ids=["lzma2", "stored"])
def test_a_7z_coder_with_two_outputs_is_refused_by_every_read(
    stored: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = write_7z(
        {"a": b"hello"}, encode_header=False, stored=stored, odd_wiring=True
    )
    fast = _outcome(data)
    assert "multi-output coders are not supported" in str(fast)
    assert b"hello" not in fast
    _without(monkeypatch)
    assert fast == _outcome(data)


def test_a_7z_dictionary_over_the_limit_is_refused_by_every_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=1 << 16))
    # An encoded header has a dictionary of its own, which the open would refuse.
    data = write_7z({"a": b"hello", "b": b"stored"}, encode_header=False, stored=("b",))
    fast = _outcome(data, config)
    assert "max_decoder_memory=65536" in str(fast)
    assert b"stored" in fast
    _without(monkeypatch)
    assert fast == _outcome(data, config)


def test_a_folder_stream_whose_open_failed_stays_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "f.txt"

    def outcome() -> list[object]:
        path.write_bytes(b"hello world")
        seen: list[object] = []
        with open_archive(tmp_path) as ar:
            ar.members()
            for _, stream in ar.stream_members():
                assert stream is not None
                path.write_bytes(b"longer than it was")
                seen.append(_attempt(stream.read))
                path.write_bytes(b"hello world")
                seen.append(_attempt(stream.read))
        return seen

    fast = outcome()
    assert [error[0] for error in fast if isinstance(error, tuple)] == ["OSError"] * 2
    _without(monkeypatch)
    assert fast == outcome()


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda path: None, id="nothing"),
        pytest.param(lambda path: path.write_bytes(b"new"), id="shorter"),
        pytest.param(lambda path: path.write_bytes(bytes(400)), id="longer"),
        pytest.param(lambda path: path.write_bytes(bytes(300)), id="same size"),
        pytest.param(lambda path: path.unlink(), id="gone"),
        pytest.param(lambda path: (path.unlink(), path.mkdir()), id="now a folder"),
    ],
)
def test_a_folder_reads_the_same_when_a_file_changes_after_the_listing(
    tmp_path: Path, change: Callable[[Path], object], monkeypatch: pytest.MonkeyPatch
) -> None:
    # One path for both runs, because the errors name it.
    root = tmp_path / "folder"

    def outcome() -> list[object]:
        if root.exists():
            shutil.rmtree(root)
        for name, data in _FILES.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(data)
        seen: list[object] = []
        with open_archive(root) as ar:
            members = [m for m in ar.members() if m.is_file]
            change(root / "a.txt")
            for member in members:
                seen.append(_attempt(lambda m=member: ar.read(m)))
                seen.append((member.name, member.verified, member.verifiable))
            for member, stream in ar.stream_members():
                if stream is not None:
                    seen.append(_attempt(lambda s=stream: s.read(5)))
                    seen.append(_attempt(stream.read))
                    seen.append((member.name, member.verified, member.verifiable))
            for _, stream in ar.stream_members():
                if stream is not None:
                    seen.append(_attempt(stream.read))
        return seen

    served = _served(monkeypatch)
    fast = outcome()
    assert "last" in served and "large" not in served
    _without(monkeypatch)
    assert fast == outcome()


def test_a_large_compressed_tar_is_left_to_the_ordinary_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = _served(monkeypatch)
    monkeypatch.setattr(kept_start, "KEPT_START_SIZE", 100_000)
    # The first archive's file is small and its decoded bytes pass the limit. The second
    # one's file is over it already, so its reader never starts to keep.
    zeros, noise = bytes(1 << 20), random.Random(8).randbytes(200_000)
    for large, starts in ((zeros, True), (noise, False)):
        files = {**_FILES, "large": large}
        with open_archive(io.BytesIO(_archive("tar.gz", files))) as ar:
            ar.members()
            assert ar.read("a.txt") == files["a.txt"]
            assert [s.read() for _, s in ar.stream_members() if s] == [*files.values()]
            assert isinstance(ar, TarReader)
            assert (ar._kept_start is not None) is starts
            assert ar._kept_start is None or ar._kept_start.dropped
            assert ar._nest._account._seek_kept == 0
    assert served == []


@pytest.mark.parametrize("room", [0, 5_000, None])
def test_what_a_compressed_tar_keeps_is_charged(
    room: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = ArchiveyConfig(spool_limits=SpoolLimits(max_seek_bytes=room))
    served = _served(monkeypatch)
    ar = open_archive(io.BytesIO(_archive("tar.gz")), config=config)
    with ar:
        ar.members()
        assert ar.read("a.txt") == _FILES["a.txt"]
        kept = ar._nest._account._seek_kept
        if room is None:
            assert served == ["a.txt"]
            assert kept > sum(map(len, _FILES.values()))
        else:
            assert served == []
            assert kept == 0
    assert ar._nest._account._seek_kept == 0


def test_a_small_compressed_tar_is_decoded_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _Counting(_archive("tar.gz"))
    served = _served(monkeypatch)
    with open_archive(source) as ar:
        members = ar.members()
        source.reads = 0
        random.Random(1).shuffle(members)
        for member in members:
            if member.name != "large":  # Over the limit for one file.
                assert ar.read(member) == _FILES[member.name]
                with ar.open(member) as stream:
                    assert stream.read(3) == _FILES[member.name][:3]
        assert source.reads == 0
        assert len(served) == 2 * (len(_FILES) - 1)


class _Counting(io.BytesIO):
    reads = 0

    def read(self, size: int | None = -1, /) -> bytes:
        self.reads += 1
        return super().read(size)


def _with_unicode_path_fields(size: int, count: int) -> bytes:
    """A stored ZIP whose local headers each send the member to the ordinary open: the
    field Info-ZIP writes beside a name that is not ASCII."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(count):
            name = f"{i}.bin"
            field = struct.pack("<BI", 1, zlib.crc32(name.encode())) + name.encode()
            info = zipfile.ZipInfo(name)
            info.extra = struct.pack("<HH", 0x7075, len(field)) + field
            zf.writestr(info, random.Random(i).randbytes(size))
    return buf.getvalue()


@pytest.mark.parametrize("call", ["read", "open", "pass"])
def test_a_compressed_source_is_not_decoded_again_for_a_member_in_doubt(
    call: str,
) -> None:
    back: list[int] = []

    class Source(gzip.GzipFile):
        def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
            if whence == io.SEEK_SET and offset < self.tell():
                back.append(offset)
            return super().seek(offset, whence)

    data = gzip.compress(_with_unicode_path_fields(5_000, 40), 1)
    with open_archive(Source(fileobj=io.BytesIO(data))) as ar:
        members = ar.members()
        back.clear()
        if call == "pass":
            for _, stream in ar.stream_members():
                assert stream is not None
                assert len(stream.read()) == 5_000
        else:
            for member in members:
                if call == "read":
                    assert len(ar.read(member)) == 5_000
                else:
                    with ar.open(member) as opened:
                        assert len(opened.read()) == 5_000
    # To the first member, after the directory at the end was read.
    assert len(back) <= 2


def test_a_small_member_of_a_compressed_source_skips_the_codec_layer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[str] = []
    real = ZipReader._open_codec_member

    def spy(self: ZipReader, loc: Any, member: ArchiveMember, ahead: Any) -> Any:
        opened.append(member.name)
        return real(self, loc, member, ahead)

    monkeypatch.setattr(ZipReader, "_open_codec_member", spy)
    data = gzip.compress(_archive("zip"))
    with open_archive(gzip.GzipFile(fileobj=io.BytesIO(data))) as ar:
        for member in ar.members():
            assert ar.read(member) == _FILES[member.name]
            with ar.open(member) as stream:
                assert stream.read() == _FILES[member.name]
        for member, passed in ar.stream_members():
            assert passed is not None
            assert passed.read() == _FILES[member.name]
    assert opened == ["large"] * 3


def test_a_remote_member_in_doubt_is_requested_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("fsspec")
    from fsspec.core import OpenFile

    from benchmarks.remote import CountingFileSystem

    path = tmp_path / "a.zip"
    path.write_bytes(_with_unicode_path_fields(60_000, 60))

    def requested() -> list[tuple[str, int, int]]:
        fs = CountingFileSystem()
        with open_archive(OpenFile(fs, str(path))) as ar:
            for member in ar.members():
                with ar.open(member) as stream:
                    assert len(stream.read()) == 60_000
        return fs.log.ranges

    with_step = requested()
    with monkeypatch.context() as m:
        _without(m)
        assert with_step == requested()


@pytest.mark.parametrize("kind", _FILE_BY_FILE)
def test_open_serves_a_small_file_from_memory(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    served = _served(monkeypatch)
    limit = BaseArchiveReader._SMALL_MEMBER_KEEP
    draw = random.Random(9)
    files = {"a": b"some text", "at": draw.randbytes(limit)}
    files["over"] = draw.randbytes(limit + 1)
    with open_archive(io.BytesIO(_archive(kind, files))) as ar:
        for member in ar.members():
            with ar.open(member) as stream:
                kept = member.name != "over"
                assert (type(stream) is SmallMemberStream) is kept
                assert (member.name in served) is kept
                assert stream.read(3) == files[member.name][:3]
                assert stream.read() == files[member.name][3:]
                assert stream.verified is member.verified is member.verifiable
        assert served == ["a", "at"]


@pytest.mark.parametrize("kind", _KINDS)
def test_an_open_stream_holds_the_readers_one_place(kind: str) -> None:
    with open_archive(io.BytesIO(_archive(kind))) as ar:
        ar.members()
        stream = ar.open("a.txt")
        assert type(stream) is SmallMemberStream
        with pytest.raises(ArchiveyUsageError, match="already open"):
            ar.open("d/one")
        stream.close()
        assert stream.closed
        with pytest.raises(ValueError, match="closed"):
            stream.read()
        ar.open("d/one")  # Dropped at once, so it gives the place back too.
        gc.collect()
        assert ar.read("last") == _FILES["last"]
        left = ar.open("d/b.bin")
    with pytest.raises((ValueError, ArchiveyUsageError)):
        left.read()


@pytest.mark.parametrize("kind", _KINDS)
def test_a_close_during_the_step_of_an_open_is_reported(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = BaseArchiveReader._whole_small_member
    with open_archive(io.BytesIO(_archive(kind)), concurrent_operations=True) as ar:
        ar.members()

        def closing(
            self: BaseArchiveReader, member: ArchiveMember, **how: Any
        ) -> bytes | None:
            data = real(self, member, **how)
            _in_thread(ar.close)
            return data

        monkeypatch.setattr(BaseArchiveReader, "_whole_small_member", closing)
        with pytest.raises(ArchiveyUsageError, match="closed"):
            ar.open("a.txt")


def _calls(rng: random.Random, size: int) -> list[tuple[str, tuple[Any, ...]]]:
    """Some calls on a member stream, most of them reads of a part."""

    def n() -> int:
        return rng.choice([0, 1, 7, size // 2, size - 1, size, size + 1, -1])

    made: list[Callable[[], tuple[str, tuple[Any, ...]]]] = [
        lambda: ("read", (n(),)),
        lambda: ("read", (n(),)),
        lambda: ("read", (None,)),
        lambda: ("read", (1.5,)),
        lambda: ("read", (-2,)),
        lambda: ("readline", ()),
        lambda: ("readline", (n(),)),
        lambda: ("readlines", (5,)),
        lambda: ("readinto", (rng.choice([0, 1, 30, size + 5]),)),
        lambda: ("__next__", ()),
        lambda: ("tell", ()),
        lambda: ("seekable", ()),
        lambda: ("seek", (rng.randint(-5, size + 5), rng.choice([0, 0, 1, 2, 3]))),
        lambda: ("seek", (1 << 40,)),
        lambda: ("seek", ("x",)),
        lambda: ("write", (b"x",)),
        lambda: ("name", ()),
        lambda: ("size", ()),
        lambda: ("diagnostics", ()),
        lambda: ("verifiable", ()),
        lambda: ("closed", ()),
        # What only the ordinary stream has: the loaded one hands its bytes over.
        lambda: ("_level", ()),
    ]
    return [rng.choice(made)() for _ in range(rng.randint(1, 8))]


def _made(stream: ArchiveStreamImpl, name: str, args: tuple[Any, ...]) -> object:
    if name == "readinto":
        buffer = bytearray(args[0])
        return stream.readinto(buffer), bytes(buffer)
    if name == "_level":
        return stream._level is not None
    got = getattr(stream, name)
    return got(*args) if callable(got) else got


@pytest.mark.parametrize("seekable", [False, True])
@pytest.mark.parametrize("kind", _KINDS)
def test_any_calls_get_what_the_ordinary_stream_gives(
    kind: str, seekable: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "lines": b"".join(b"line %d\n" % i for i in range(40)),
        "empty": b"",
        "one": b"x",
        "bytes": random.Random(3).randbytes(3000),
    }
    data = _archive(kind, files)

    def outcome() -> tuple[list[object], list[Verification]]:
        rng = random.Random(5)
        seen: list[object] = []
        levels: list[Verification] = []

        def use(stream: ArchiveStreamImpl, member: ArchiveMember) -> None:
            for name, args in _calls(rng, member.size or 0):
                seen.append((name, args))
                seen.append(_attempt(partial(_made, stream, name, args)))
            at = stream.tell()
            rest = stream.read()
            if at <= (member.size or 0):
                assert rest == files[member.name][at:]
            seen.append((at, rest, stream.tell()))
            levels.append(member.verified)

        with open_archive(io.BytesIO(data), seekable_members=seekable) as ar:
            for _ in range(60):
                for member in ar.members():
                    with ar.open(member) as stream:
                        use(stream, member)
                for member, passed in ar.stream_members():
                    assert isinstance(passed, ArchiveStreamImpl)
                    use(passed, member)
            # Left out of ``seen``: a 7z seek back is a decode from the start, which is
            # reported, and memory has none.
            reported.append(ar.diagnostics.total_count)
        return seen, levels

    reported: list[int] = []
    served = _served(monkeypatch)
    fast, fast_levels = outcome()
    assert reported == [0]
    assert len(served) > 400
    _without(monkeypatch)
    general, levels = outcome()
    # The step checks the whole file, whatever the caller then skips by a seek.
    assert all(a >= b for a, b in zip(fast_levels, levels, strict=True))
    for i, (a, b) in enumerate(zip(fast, general, strict=True)):
        assert a == b, fast[max(0, i - 8) : i + 1]


@pytest.mark.parametrize("kind", _KINDS)
def test_read_is_refused_beside_an_open_stream(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with open_archive(io.BytesIO(_archive(kind))) as ar:
        ar.members()
        with ar.open("d/b.bin") as stream:
            stream.read(3)
            with pytest.raises(ArchiveyUsageError):
                ar.read("a.txt")
        assert ar.read("a.txt") == _FILES["a.txt"]


@pytest.mark.parametrize("kind", _KINDS)
def test_read_refuses_a_copy_of_a_member_as_before(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy, or another reader's member, is not the listed object."""

    def outcome() -> list[object]:
        data = _archive(kind)
        with (
            open_archive(io.BytesIO(data)) as ar,
            open_archive(io.BytesIO(data)) as other,
        ):
            copy = ar.members()[0].replace()
            foreign = other.members()[0]
            return [_attempt(lambda m=m: ar.read(m)) for m in (copy, foreign, 3)]  # type: ignore[arg-type]

    fast = outcome()
    with monkeypatch.context() as m:
        _without(m)
        general = outcome()
    # The message names the archive ids, which differ in every reader.
    assert [type(o) for o in fast] == [type(o) for o in general]
    assert [o[0] for o in fast] == [o[0] for o in general]  # type: ignore[index]


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("read_first", [False, True])
def test_a_stream_of_a_closed_reader_or_a_past_member_refuses(
    kind: str, read_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    def outcome() -> list[object]:
        seen: list[object] = []
        with open_archive(io.BytesIO(_archive(kind))) as ar:
            streams = []
            for member, stream in ar.stream_members():
                assert stream is not None
                if read_first:
                    stream.read()
                streams.append(stream)
                if member.name == "d/one":
                    break
        for stream in streams:
            seen.append(_attempt(stream.read))
            seen.append(stream.closed)
            stream.close()
            seen.append(_attempt(stream.read))
            seen.append(_attempt(stream.tell))
        return seen

    fast = outcome()
    with monkeypatch.context() as m:
        _without(m)
        assert fast == outcome()


@pytest.mark.parametrize("kind", _KINDS)
def test_the_stream_does_what_the_ordinary_one_does_after_a_whole_read(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reading a stream by lines is slow, so "large" is small, and over a lower limit.
    data = _archive(kind, {**_FILES, "large": random.Random(8).randbytes(5_000)})
    monkeypatch.setattr(BaseArchiveReader, "_SMALL_MEMBER_SIZE", 4096)

    def outcome() -> list[object]:
        seen: list[object] = []
        calls: list[Callable[[ArchiveStreamImpl], object]] = [
            lambda s: s.tell(),
            lambda s: s.readline(),
            lambda s: s.readinto(bytearray(4)),
            lambda s: s.readall(),
            lambda s: list(s),
            lambda s: s.seekable(),
            lambda s: s.seek(0),
            lambda s: s.readable(),
            lambda s: s.verified,
            lambda s: s.name,
            lambda s: s.nothing_like_this,  # type: ignore[attr-defined]
        ]
        for before in (False, True):
            for call in calls:
                with open_archive(io.BytesIO(data)) as ar:
                    for _, stream in ar.stream_members():
                        assert isinstance(stream, ArchiveStreamImpl)
                        if before:
                            seen.append(stream.read())
                        got = _attempt(lambda s=stream, call=call: call(s))
                        seen.append(str(got).replace("SmallMember", "Archive"))
                        seen.append(_attempt(stream.read))
        return seen

    served = _served(monkeypatch)
    fast = [str(seen).replace("StreamImpl", "Stream") for seen in outcome()]
    assert served and "large" not in served
    with monkeypatch.context() as m:
        _without(m)
        general = [str(seen).replace("StreamImpl", "Stream") for seen in outcome()]
    assert fast == general


@pytest.mark.parametrize("kind", _KINDS)
def test_threads_read_small_members_of_one_reader(kind: str) -> None:
    files = {f"f{i}": bytes([i]) * (100 + i) for i in range(60)}
    wrong: list[str] = []
    with open_archive(
        io.BytesIO(_archive(kind, files)), concurrent_operations=True
    ) as ar:
        ar.members()

        def work() -> None:
            for name, data in files.items():
                if ar.read(name) != data:
                    wrong.append(name)

        threads = [threading.Thread(target=work) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert wrong == []


def _in_thread(fn: Callable[[], object]) -> object:
    """What ``fn`` gives, or the error it raises, on a thread of its own."""
    got: list[object] = []
    thread = threading.Thread(target=lambda: got.append(_attempt(fn)))
    thread.start()
    thread.join(30)
    assert got, "the call did not return"
    return got[0]


def _refused(outcome: object) -> bool:
    return isinstance(outcome, tuple) and outcome[0] == "ArchiveyUsageError"


def _source(kind: str, tmp_path: Path) -> Any:
    if kind != "folder":
        return io.BytesIO(_archive(kind))
    for name, data in _FILES.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(data)
    return tmp_path


@pytest.mark.concurrent_reader
@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize("kind", [*_KINDS, "folder"])
def test_a_call_that_overlaps_a_one_step_read_is_refused_without_the_flag(
    kind: str, concurrent: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step opens no member stream, and still counts as one while it runs: without
    the flag, a second read could move the position the first one reads from."""
    source = _source(kind, tmp_path)
    during: dict[str, object] = {}
    with open_archive(source, concurrent_operations=concurrent) as ar:
        ar.members()
        assert isinstance(ar, BaseArchiveReader)
        real = ar._small_member_data

        def open_and_read() -> bytes:
            with ar.open("a.txt") as stream:
                return stream.read()

        def paused(member: ArchiveMember) -> bytes | None:
            monkeypatch.setattr(ar, "_small_member_data", real)
            during["read"] = _in_thread(lambda: ar.read("last"))
            during["open"] = _in_thread(open_and_read)
            during["pass"] = _in_thread(lambda: list(ar.stream_members()))
            return real(member)

        monkeypatch.setattr(ar, "_small_member_data", paused)
        assert ar.read("d/b.bin") == _FILES["d/b.bin"]
        assert set(during) == {"read", "open", "pass"}, "the step did not run"
        assert _refused(during["pass"])
        if concurrent:
            assert during["read"] == _FILES["last"]
            assert during["open"] == _FILES["a.txt"]
        else:
            assert _refused(during["read"]) and _refused(during["open"]), during
            # The refused thread has no stream to close, so the error names the read.
            for refusal in (during["read"], during["open"]):
                assert "Another thread's read() or open() is in" in str(refusal)
                assert "Close it" not in str(refusal)
        # The step gave its place back.
        assert _in_thread(lambda: ar.read("last")) == _FILES["last"]
        assert _in_thread(open_and_read) == _FILES["a.txt"]


@pytest.mark.concurrent_reader
@pytest.mark.parametrize("kind", [*_KINDS, "folder"])
def test_a_one_step_read_is_refused_beside_another_threads_stream(
    kind: str, tmp_path: Path
) -> None:
    with open_archive(_source(kind, tmp_path)) as ar:
        ar.members()
        with ar.open("d/b.bin") as stream:
            head = stream.read(10)
            assert _refused(_in_thread(lambda: ar.read("last")))
            assert head + stream.read() == _FILES["d/b.bin"]
        assert _in_thread(lambda: ar.read("last")) == _FILES["last"]


@pytest.mark.concurrent_reader
def test_a_failed_one_step_read_gives_its_place_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with open_archive(io.BytesIO(_archive("tar"))) as ar:
        ar.members()

        def fails(member: ArchiveMember) -> bytes | None:
            raise OSError("no")

        with monkeypatch.context() as m:
            m.setattr(ar, "_small_member_data", fails)
            assert isinstance(_attempt(lambda: ar.read("last")), tuple)
        assert ar.read("last") == _FILES["last"]
        with ar.open("a.txt") as stream:
            assert stream.read() == _FILES["a.txt"]


class _Pausing(io.BytesIO):
    """The thread ``first`` stops after its next seek, for the whole of what another
    thread does (``meanwhile``)."""

    first: int | None = None
    meanwhile: Callable[[], object] | None = None

    def _pause(self) -> None:
        if threading.get_ident() == self.first and self.meanwhile is not None:
            meanwhile, self.meanwhile = self.meanwhile, None
            _in_thread(meanwhile)

    def seek(self, offset: int, whence: int = 0, /) -> int:
        at = super().seek(offset, whence)
        self._pause()
        return at


def _hook_readers() -> set[str]:
    """The readers in the source that read small members in one step."""
    return {
        cls.name
        for cls in _reader_classes()
        if any(getattr(node, "name", None) == "_small_member_data" for node in cls.body)
    }


#: An archive for each reader that has the step, or ``None`` when its members share no
#: handle. Every new one gets the tests that use this.
_ARCHIVE_OF = {
    "ZipReader": "zip",
    "TarReader": "tar",
    "SevenZipReader": "7z",
    "DirectoryReader": None,
}
_SHARED_HANDLE = sorted(kind for kind in _ARCHIVE_OF.values() if kind is not None)


def test_every_reader_with_the_step_is_tested_with_threads() -> None:
    assert _hook_readers() == set(_ARCHIVE_OF)


@pytest.mark.concurrent_reader
@pytest.mark.parametrize("kind", _SHARED_HANDLE)
def test_two_threads_never_get_wrong_bytes(kind: str) -> None:
    """The first read stops between its seek and its read, for the whole of the second
    thread's call."""
    source = _Pausing(_archive(kind))
    second: list[object] = []
    with open_archive(source) as ar:
        ar.members()
        source.first = threading.get_ident()
        source.meanwhile = lambda: second.append(_attempt(lambda: ar.read("last")))
        assert ar.read("d/b.bin") == _FILES["d/b.bin"]
    assert _refused(second[0])


@pytest.mark.concurrent_reader
def test_a_tar_read_that_skips_the_gate_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A default TAR reader has no lock on its handle. A shortcut that forgets to claim
    the reader raises there, and moves nothing under the read it overlaps."""
    source = _Pausing(_archive("tar"))
    second: list[object] = []
    with open_archive(source) as ar:
        assert isinstance(ar, BaseArchiveReader)
        last = ar.members()[-1]
        source.first = threading.get_ident()
        source.meanwhile = lambda: second.append(
            _attempt(lambda: ar._small_member_data(last))
        )
        assert ar.read("d/b.bin") == _FILES["d/b.bin"]
        assert _refused(second[0]), second
        assert "concurrent_operations=True" in str(second[0])
        assert ar.read("last") == _FILES["last"]


@pytest.mark.parametrize("kind", _KINDS)
def test_a_second_reader_of_a_path_reads_what_the_file_holds(
    kind: str, tmp_path: Path
) -> None:
    path = tmp_path / f"a.{kind}"
    path.write_bytes(_archive(kind))
    with open_archive(path) as ar:
        ar.members()
        assert [ar.read(name) for name in _FILES] == list(_FILES.values())


@pytest.mark.parametrize(
    "how", ["name", "ordinary", "tell", "read", "close", "nothing"]
)
@pytest.mark.parametrize("source", ["callback", "caller's stream"])
@pytest.mark.parametrize("kind", _READ_LATE)
def test_a_call_from_a_callback_inside_the_read_changes_nothing(
    kind: str, how: str, source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asking the stream for what only the ordinary one has turns it ordinary in the
    middle of its read, which then must not hand the bytes out a second time."""
    files = {f"f{i}": bytes([i]) * 40_000 for i in range(3)}
    calls: dict[str, Callable[[ArchiveStreamImpl], object]] = {
        "name": lambda s: s.name,
        "ordinary": lambda s: s._level.member is not None,
        "tell": lambda s: s.tell(),
        "read": lambda s: s.read(1),
        "close": lambda s: s.close(),
        "nothing": lambda s: None,
    }

    def outcome() -> list[object]:
        seen: list[object] = []
        reading: list[ArchiveStreamImpl] = []

        def during_read(*_: object) -> None:
            for stream in reading:
                answer = _attempt(lambda s=stream: calls[how](s))
                if answer not in seen[-1:]:
                    seen.append(answer)

        class Calls(io.BytesIO):
            def read(self, size: int | None = -1, /) -> bytes:
                during_read()
                return super().read(size)

        data = _archive(kind, files)
        if source == "callback":
            opened = open_archive(
                io.BytesIO(data), on_source_read=during_read, source_read_step=0
            )
        else:
            opened = open_archive(Calls(data))
        with opened as ar:
            ar.members()
            for member, stream in ar.stream_members():
                assert isinstance(stream, ArchiveStreamImpl)
                reading.append(stream)
                got = _attempt(stream.read)
                reading.clear()
                seen.append(got)
                assert got == files[member.name]
                seen.append((_attempt(stream.read), _attempt(stream.tell)))
                seen.append((stream.verified, member.verified))
        return seen

    fast = outcome()
    with monkeypatch.context() as m:
        _without(m)
        assert fast == outcome()
    assert (b"", 40_000) in fast


@pytest.mark.parametrize("kind", _FILE_BY_FILE)
def test_progress_after_each_file_is_the_same(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step makes fewer calls of the source, but reads the same bytes of it."""
    # The step reads the end marker of an empty LZMA2 stream, and the ordinary read of
    # no bytes does not. 7-Zip gives an empty file no stream at all.
    files = {name: data for name, data in _FILES.items() if data or kind != "7z"}

    def outcome() -> list[tuple[str, int, int]]:
        reports: list[SourceProgress] = []
        seen: list[tuple[str, int, int]] = []
        data = io.BytesIO(_archive(kind, files))
        with open_archive(
            data, on_source_read=reports.append, source_read_step=0
        ) as ar:
            for member in ar.members():
                ar.read(member)
                seen.append((member.name, reports[-1].bytes_read, reports[-1].position))
            for member, stream in ar.stream_members():
                assert stream is not None
                stream.read()
                seen.append((member.name, reports[-1].bytes_read, reports[-1].position))
        return seen

    served = _served(monkeypatch)
    fast = outcome()
    assert served
    with monkeypatch.context() as m:
        _without(m)
        assert fast == outcome()


@pytest.mark.parametrize("kind", _READ_LATE)
def test_what_the_progress_callback_raises_stops_the_read(kind: str) -> None:
    class Stop(Exception):
        pass

    armed: list[bool] = []

    def callback(_: SourceProgress) -> None:
        if armed:
            raise Stop

    data = io.BytesIO(_archive(kind))
    with open_archive(data, on_source_read=callback, source_read_step=0) as ar:
        ar.members()
        armed.append(True)
        with pytest.raises(Stop):
            ar.read("d/b.bin")


def test_a_stream_another_thread_turned_ordinary_is_read_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = BaseArchiveReader._whole_small_member
    streams: list[ArchiveStreamImpl] = []

    def meanwhile(
        self: BaseArchiveReader, member: ArchiveMember, **how: Any
    ) -> bytes | None:
        data = real(self, member, **how)
        other = threading.Thread(target=lambda: streams[-1]._level)
        other.start()
        other.join()
        assert type(streams[-1]) is ArchiveStreamImpl
        return data

    monkeypatch.setattr(BaseArchiveReader, "_whole_small_member", meanwhile)
    with open_archive(io.BytesIO(_archive("zip"))) as ar:
        for member, stream in ar.stream_members():
            assert isinstance(stream, ArchiveStreamImpl)
            if member.name == "large":
                continue
            streams.append(stream)
            assert [stream.read(), stream.read()] == [_FILES[member.name], b""]
            assert stream.tell() == member.size
            assert stream.verified is member.verified


class _FailsAfterAHook(io.BytesIO):
    """Its next ``read`` calls ``hook`` first, once, then raises ``error``."""

    hook: Callable[[], object] | None = None
    error = OSError(5, "disk gone")

    def read(self, n: int | None = -1, /) -> bytes:
        hook, self.hook = self.hook, None
        if hook is not None:
            hook()
            raise self.error
        return super().read(n)


@pytest.mark.parametrize("kind", _READ_LATE)
def test_a_failed_read_of_a_stream_turned_ordinary_raises_the_sources_error(
    kind: str,
) -> None:
    """A callback of the read, or another thread, can turn the stream ordinary before
    the source fails."""
    source = _FailsAfterAHook(_archive(kind))
    with open_archive(source) as ar:
        ar.members()
        for _, stream in ar.stream_members():
            assert type(stream) is SmallMemberStream
            source.hook = lambda stream=stream: stream._level
            with pytest.raises(OSError) as caught:
                stream.read()
            assert caught.value is source.error
            assert type(stream) is ArchiveStreamImpl
            break


def test_an_attribute_asked_for_as_the_stream_turns_ordinary_has_its_value() -> None:
    with open_archive(io.BytesIO(_archive("tar"))) as ar:
        for _, stream in ar.stream_members():
            assert type(stream) is SmallMemberStream
            # Python looks the attribute up on the class, then calls what it found.
            found = SmallMemberStream.__dict__["_level"]
            stream._become_ordinary()  # Another thread's call, in between.
            assert type(stream) is ArchiveStreamImpl
            assert found.__get__(stream, SmallMemberStream) is stream._level
            break


@pytest.mark.parametrize("fmt", ["tar", "tar.gz"])
def test_a_pass_builds_the_light_stream_only_where_the_step_can_run(
    fmt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large compressed TAR reads no member in one step: a light stream there would be
    built only to be replaced by the ordinary one, for every file."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz" if fmt == "tar.gz" else "w") as tar:
        info = tarfile.TarInfo("small.txt")
        info.size = 5
        tar.addfile(info, io.BytesIO(b"hello"))
    raw.seek(0)
    light = fmt == "tar"
    monkeypatch.setattr(kept_start, "KEPT_START_SIZE", 0)
    with open_archive(raw) as ar:
        for _, stream in ar.stream_members():
            assert stream is not None
            assert type(stream) is (SmallMemberStream if light else ArchiveStreamImpl)
            assert stream.read() == b"hello"


@pytest.mark.parametrize("level", list(PartialDataRecovery))
def test_a_pass_builds_no_ordinary_stream_for_a_member_its_selector_rejects(
    monkeypatch: pytest.MonkeyPatch, level: PartialDataRecovery
) -> None:
    monkeypatch.setattr(kept_start, "KEPT_START_SIZE", 0)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for i in range(20):
            info = tarfile.TarInfo(f"f{i}")
            info.size = 5
            tar.addfile(info, io.BytesIO(b"hello"))
    raw.seek(0)
    built: list[str] = []
    real = BaseArchiveReader._lazy_member_stream

    def counting(
        self: BaseArchiveReader, member: ArchiveMember, *args: Any, **kwargs: Any
    ) -> ArchiveStreamImpl:
        built.append(member.name)
        return real(self, member, *args, **kwargs)

    monkeypatch.setattr(BaseArchiveReader, "_lazy_member_stream", counting)
    config = ArchiveyConfig(recover_partial_data=level)
    with open_archive(raw, config=config) as ar:
        for _, stream in ar.stream_members(lambda m: m.name == "f7"):
            assert stream is not None
            assert stream.read() == b"hello"
    assert built == ["f7"]


def test_every_attribute_of_the_ordinary_stream_makes_it_ordinary() -> None:
    """What ``ArchiveStreamImpl`` sets on a new stream is either set on the small one
    or listed in ``_ORDINARY_STATE``: a class default it reads instead would be wrong."""
    with open_archive(io.BytesIO(_archive("zip"))) as ar:
        for _, stream in ar.stream_members():
            assert type(stream) is SmallMemberStream
            ordinary = stream._ordinary()
            missing = set(vars(ordinary)) - set(vars(stream)) - set(_ORDINARY_STATE)
            # Set by the pass's forward-only rule, which holds for the small one too.
            assert missing == {"_seekable_hint", "_on_close"}
            assert SmallMemberStream._seekable_hint is False
            assert ordinary._on_close is None
            assert type(stream) is SmallMemberStream
            break


@pytest.mark.parametrize("ordinary", [False, True])
def test_seekable_after_the_close_answers(ordinary: bool) -> None:
    with open_archive(io.BytesIO(_archive("zip")), seekable_members=True) as ar:
        ar.members()
        stream = ar.open("a.txt")
        if ordinary:
            stream.verify()
            assert type(stream) is ArchiveStreamImpl
        stream.close()
        assert stream.seekable()


@pytest.mark.parametrize("ordinary", [False, True])
@pytest.mark.parametrize("how", ["open", "pass"])
@pytest.mark.parametrize(
    ("kind", "volumes"),
    [(kind, 1) for kind in _KINDS] + [("zip", 2), ("7z", 2), ("7z solid", 2)],
)
def test_a_kept_file_is_refused_once_the_caller_closed_the_source(
    kind: str, how: str, ordinary: bool, volumes: int
) -> None:
    """INV-16, as for a file that is too large to keep. The end of the file, which
    needs no byte, is still the end."""
    data = _archive(kind)
    cut = len(data) // volumes
    parts = [io.BytesIO(data[:cut]), io.BytesIO(data[cut:])][:volumes]
    with open_archive(parts if volumes > 1 else parts[0]) as ar:
        ar.members()
        if how == "open":
            stream = ar.open("a.txt")
        else:
            members = ar.stream_members()  # Held: dropped, it closes its streams.
            stream = next(s for m, s in members if m.name == "a.txt")
            assert stream is not None
        assert type(stream) is SmallMemberStream
        expected = _FILES["a.txt"]
        assert stream.read(3) == expected[:3]
        if ordinary:
            stream._become_ordinary()
            assert type(stream) is ArchiveStreamImpl
            assert stream.read(1) == expected[3:4]
        at = stream.tell()
        parts[-1].close()
        assert stream.read(0) == b""
        for read in (lambda: stream.read(2), stream.read, stream.readline):
            with pytest.raises(ArchiveyUsageError, match="'a.txt'.*has been closed"):
                read()
            assert stream.tell() == at
        stream.close()


@pytest.mark.parametrize("ordinary", [False, True])
def test_the_end_of_a_kept_file_needs_no_source(ordinary: bool) -> None:
    source = io.BytesIO(_archive("tar"))
    with open_archive(source) as ar:
        ar.members()
        stream = ar.open("a.txt")
        assert type(stream) is SmallMemberStream
        if ordinary:
            stream._become_ordinary()
        assert stream.read() == _FILES["a.txt"]
        source.close()
        assert stream.read() == b""


@pytest.mark.parametrize("kind", ["zip", "tar"])
def test_a_callback_inside_a_read_cannot_read_a_kept_file(kind: str) -> None:
    """The rule of every member stream (``ReaderState.refuse_callback_read``), though
    these bytes need no read of the archive."""
    big = random.Random(3).randbytes(3 << 20)
    data = _archive(kind, {"a": b"some text", "big": big})
    kept: list[SmallMemberStream] = []
    seen: list[object] = []

    def during(progress: object) -> None:
        for stream in kept:
            for call in (
                lambda s=stream: s.read(2),
                stream.readline,
                lambda s=stream: s.seek(0),
            ):
                seen.append(_attempt(call))

    with open_archive(
        io.BytesIO(data),
        on_source_read=during,
        concurrent_operations=True,
        seekable_members=True,
    ) as ar:
        ar.members()
        small = ar.open("a")
        assert type(small) is SmallMemberStream
        with ar.open("big") as other:
            kept.append(small)
            assert other.read() == big
            kept.clear()
        assert seen
        assert {error[0] for error in seen if isinstance(error, tuple)} == {
            "ArchiveyUsageError"
        }
        assert all(isinstance(error, tuple) for error in seen)
        assert small.tell() == 0
        assert small.read() == b"some text"


class _FailsPast(io.BytesIO):
    """A source whose bytes from ``bad`` on cannot be read, once it is set."""

    bad: int | None = None

    def read(self, n: int | None = -1, /) -> bytes:
        size = len(self.getbuffer())
        end = size if n is None or n < 0 else min(self.tell() + n, size)
        if self.bad is not None and end > self.bad:
            raise OSError(5, "unreadable")
        return super().read(n)


@pytest.mark.parametrize(
    ("how", "listed", "seekable"),
    [
        ("open", True, False),
        ("open", True, True),
        ("pass", True, False),
        ("pass", False, False),
    ],
)
@pytest.mark.parametrize("call", ["read", "readline", "readinto"])
@pytest.mark.parametrize("kind", ["tar", "zip-stored", "zip", "7z", "7z solid"])
def test_an_unreadable_end_does_not_cost_the_caller_the_start(
    kind: str,
    call: str,
    how: str,
    listed: bool,
    seekable: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call that asks for the start of a small file gets what the ordinary stream
    gives, when only bytes past those cannot be read."""
    content = b"a\n" + random.Random(1).randbytes(20_000)
    if kind == "zip-stored":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("f", content)
        data = buf.getvalue()
    else:
        data = _archive(kind, {"f": content, "g": b"next"})
    calls: dict[str, Callable[[Any], object]] = {
        "read": lambda stream: stream.read(2),
        "readline": lambda stream: stream.readline(),
        "readinto": lambda stream: stream.readinto(bytearray(2)),
    }

    def outcome() -> list[object]:
        source = _FailsPast(data)
        with open_archive(source, seekable_members=seekable) as ar:
            if listed:
                ar.members()
            seen: list[object] = []

            def use(stream: Any) -> None:
                seen.append(_attempt(partial(calls[call], stream)))
                seen.append(stream.tell())
                seen.append(_attempt(stream.read))
                source.bad = None
                seen.append(_attempt(stream.read))

            def fail() -> None:
                # Half of the file's stored bytes can be read.
                source.bad = len(data) // 2 if kind != "tar" else 512 + 10_000

            if how == "open":
                fail()
                stream = _attempt(partial(ar.open, "f"))
                if isinstance(stream, tuple):
                    return [stream]
                with stream:  # type: ignore[attr-defined]
                    use(stream)
            else:
                for _, stream in ar.stream_members():
                    fail()
                    use(stream)
            return seen

    fast = outcome()
    if (
        kind == "tar" or (kind == "zip-stored" and seekable)
    ) and call != "readline":  # which reads ahead
        assert fast[:2] == [2 if call == "readinto" else b"a\n", 2]
    _without(monkeypatch)
    assert fast == outcome()


@pytest.mark.parametrize("how", ["read", "open", "pass"])
def test_an_unreadable_end_of_a_solid_block_costs_only_the_files_in_it(
    how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A small solid block is read at once, for all its files. One whose end cannot be
    read still gives the files before that, as the ordinary stream does."""
    files = {"a": b"abc", "b": random.Random(1).randbytes(900_000), "c": b"end"}
    data = _archive("7z solid", files)

    def outcome() -> dict[str, object]:
        source = _FailsPast(data)
        seen: dict[str, object] = {}
        with open_archive(source) as ar:
            ar.members()
            source.bad = 500_000
            if how == "pass":
                for member, stream in ar.stream_members():
                    assert stream is not None
                    seen[member.name] = _attempt(stream.read)
                    if member.name == "b":
                        break
                return seen

            def opened(name: str) -> bytes:
                with ar.open(name) as stream:
                    return stream.read()

            for name in files:
                get = ar.read if how == "read" else opened
                seen[name] = _attempt(partial(get, name))
            source.bad = None
            seen["a again"] = ar.read("a")
        return seen

    fast = outcome()
    assert fast["a"] == b"abc"
    assert isinstance(fast["b"], tuple)
    _without(monkeypatch)
    assert fast == outcome()


def test_an_interrupt_as_open_records_its_stream_leaves_no_lease(
    tmp_path: Path,
) -> None:
    """A lease with no stream recorded for it would keep the archive's file open after
    the reader's ``close()``."""

    class Interrupted(dict[int, Any]):
        def __setitem__(self, key: int, value: Any) -> None:
            raise KeyboardInterrupt

    path = tmp_path / "a.tar"
    path.write_bytes(_archive("tar"))
    reader = open_archive(path)
    reader.members()
    state: Any = reader._state  # type: ignore[attr-defined]
    recorded = state._live_streams
    state._live_streams = Interrupted()
    with pytest.raises(KeyboardInterrupt):
        reader.open("a.txt")
    state._live_streams = recorded
    with reader.open("a.txt") as stream:
        assert type(stream) is SmallMemberStream
        assert stream.read() == _FILES["a.txt"]
    reader.close()
    assert state.lifecycle is LifecycleState.TEARDOWN_COMPLETE


@pytest.mark.parametrize("kind", _KINDS)
def test_a_seek_past_what_a_buffer_takes_survives_the_change_of_stream(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    far = 1 << 70

    def outcome() -> list[object]:
        with open_archive(io.BytesIO(_archive(kind)), seekable_members=True) as ar:
            ar.members()
            with ar.open("a.txt") as stream:
                seen: list[object] = [
                    _attempt(step)
                    for step in (
                        partial(stream.seek, far),
                        stream.tell,
                        partial(stream.seek, 3, io.SEEK_CUR),
                        stream.verify,
                        stream.tell,
                        partial(stream.read, 1),
                        partial(stream.seek, 3, io.SEEK_CUR),
                        partial(stream.seek, far),
                        stream.tell,
                        partial(stream.seek, -far, io.SEEK_CUR),
                        partial(stream.read, 5),
                        partial(stream.seek, -4, io.SEEK_END),
                        stream.read,
                    )
                ]
            return seen

    fast = outcome()
    assert fast[1] == far
    assert fast[4] == far + 3
    _without(monkeypatch)
    assert fast == outcome()


def test_a_method_kept_from_before_the_stream_turned_ordinary_still_works() -> None:
    data = _archive("zip")
    names = ("read", "readline", "readinto", "readlines", "seek", "tell", "seekable")
    with open_archive(io.BytesIO(data), seekable_members=True) as ar:
        ar.members()
        with ar.open("a.txt") as stream:
            assert type(stream) is SmallMemberStream
            kept = {name: getattr(stream, name) for name in names}
            stream._become_ordinary()
            assert type(stream) is ArchiveStreamImpl
            assert kept["seekable"]()
            assert kept["read"](5) == b"hello"
            assert kept["seek"](-5, io.SEEK_CUR) == kept["tell"]() == 0
            assert kept["readinto"](bytearray(3)) == 3
            assert kept["readline"]() == _FILES["a.txt"][3:]
            kept["seek"](0)
            assert kept["readlines"]() == [_FILES["a.txt"]]


def test_an_interrupted_seek_in_kept_bytes_leaves_the_position_it_had(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also in the stream that turned ordinary, whose ``seek()`` asks the kept bytes
    where they stand."""
    far = 1 << 70
    data = _archive("tar")

    class Interrupted:
        """Raises as ``_past`` is set for the ``at``-th time, before or after it is."""

        def __init__(self, at: int, after: bool) -> None:
            self.left, self.after, self.values = at, after, dict[int, int]()

        def __get__(self, obj: object, owner: type) -> int:
            return self.values.get(id(obj), 0)

        def __set__(self, obj: object, value: int) -> None:
            self.left -= 1
            if self.left or self.after:
                self.values[id(obj)] = value
            if not self.left:
                raise KeyboardInterrupt

    raised = 0
    for ordinary in (False, True):
        for start, to in ((far, 0), (0, far), (far, far + 9), (2, 5)):
            for after in (False, True):
                for at in (1, 2):
                    with (
                        open_archive(io.BytesIO(data), seekable_members=True) as ar,
                        monkeypatch.context() as m,
                    ):
                        ar.members()
                        stream = ar.open("a.txt")
                        past = Interrupted(0, after)
                        m.setattr(_Loaded, "_past", past)
                        stream.seek(start)
                        if ordinary:
                            stream.verify()
                            assert type(stream) is ArchiveStreamImpl
                        past.left = at
                        try:
                            stream.seek(to)
                        except KeyboardInterrupt:
                            raised += 1
                        here = stream.tell()
                        assert here in (start, to)
                        assert stream.read(4) == _FILES["a.txt"][here : here + 4]
    assert raised > 20
