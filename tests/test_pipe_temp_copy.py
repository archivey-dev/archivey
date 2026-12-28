"""``open_pipe(allow_temp_copy=True)``: a format that needs to seek is read from a copy."""

from __future__ import annotations

import bz2
import gc
import gzip
import io
import random
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

import archivey
from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    ArchiveyUsageError,
    DiagnosticCode,
    DiagnosticPolicy,
    FormatDetectionError,
    ResourceLimitError,
    StreamFormat,
    UnsupportedFeatureError,
)
from archivey.config import SpoolLimits
from archivey.exceptions import (
    EncryptionError,
    PackageNotInstalledError,
    StreamNotSeekableError,
)
from archivey.format_policy import FormatPolicy
from archivey.internal.backends.zip.backend import ZipReadBackend
from archivey.types import SourceProgress
from tests.conftest import requires, requires_for, requires_unrar_cli
from tests.iso_minimal import minimal_iso
from tests.streams_util import NonSeekableBytesIO, SourceStop, TransientSourceError

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def copies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The directory the copies go to, empty again after every test."""
    directory = tmp_path / "copies"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


def _zip(**members: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        archive.writestr(link, next(iter(members)))
    return out.getvalue()


def _tar() -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as archive:
        info = tarfile.TarInfo("a.txt")
        info.size = 5
        archive.addfile(info, io.BytesIO(b"hello"))
    return out.getvalue()


def _read(archive: archivey.ForwardArchiveReader) -> list[tuple[Any, ...]]:
    return [
        (m.name, m.type, m.size, m.mode, m.link_target, stream and stream.read())
        for m, stream in archive.stream_members()
    ]


@requires_for("archivey_disk_images", "iso")
@pytest.mark.parametrize("named", [False, True], ids=["detected", "format"])
@pytest.mark.parametrize(
    "make",
    [
        pytest.param(lambda: _zip(a=b"one" * 100, b=b"two"), id="zip"),
        pytest.param(lambda: b"MZ" + bytes(5000) + _zip(a=b"one"), id="sfx-zip"),
        pytest.param(
            (FIXTURES / "damaged_member" / "7z_copy_nonsolid.7z").read_bytes, id="7z"
        ),
        pytest.param(minimal_iso, id="iso"),
        pytest.param(
            (FIXTURES / "rar" / "basic_solid__.rar").read_bytes,
            id="rar",
            marks=requires_unrar_cli(),
        ),
    ],
)
def test_a_copy_reads_as_the_file_does(make, named: bool, copies: Path) -> None:
    data = make()
    archive_format = archivey.detect_format(io.BytesIO(data)).format
    lenient = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy())
    with archivey.open_archive(
        io.BytesIO(data), streaming=True, config=lenient
    ) as archive:
        try:
            expected: object = _read(archive)
        except archivey.CorruptionError as exc:  # the 7z fixture is damaged
            expected = type(exc)
    with archivey.open_pipe(
        NonSeekableBytesIO(data),
        format=archive_format if named else None,
        allow_temp_copy=True,
        config=lenient,
    ) as archive:
        assert len(list(copies.iterdir())) == 1
        assert archive.format == archive_format
        if isinstance(expected, list):
            assert _read(archive) == expected
        else:
            with pytest.raises(archivey.CorruptionError):
                _read(archive)
    assert list(copies.iterdir()) == []


def test_a_zip_extracts_from_a_copy(tmp_path: Path) -> None:
    source = NonSeekableBytesIO(_zip(a=b"one"))
    with archivey.open_pipe(source, allow_temp_copy=True) as archive:
        archive.extract_all(tmp_path / "out")
    assert (tmp_path / "out" / "a").read_bytes() == b"one"
    assert (tmp_path / "out" / "link").is_symlink() or (
        tmp_path / "out" / "link"
    ).exists()


def test_a_format_that_reads_from_a_pipe_is_not_copied(copies: Path) -> None:
    source = NonSeekableBytesIO(_tar())
    with archivey.open_pipe(source, allow_temp_copy=True) as archive:
        assert list(copies.iterdir()) == []
        assert [row[-1] for row in _read(archive)] == [b"hello"]


def test_nothing_is_copied_unless_asked(copies: Path) -> None:
    with pytest.raises(StreamNotSeekableError, match="allow_temp_copy=True"):
        archivey.open_pipe(NonSeekableBytesIO(minimal_iso()))
    # A ZIP reads as it arrives, without its members' types.
    with archivey.open_pipe(NonSeekableBytesIO(_zip(a=b"one"))) as archive:
        for member, stream in archive.stream_members():
            assert stream is not None and stream.read() == b"one"
            with pytest.raises(ArchiveyUsageError):
                member.type  # noqa: B018
            break
        assert list(copies.iterdir()) == []


def test_a_source_that_could_seek_is_copied_too(tmp_path: Path, copies: Path) -> None:
    # A file stands in for a pipe in a test of the caller's code.
    path = tmp_path / "x.zip"
    path.write_bytes(_zip(a=b"one"))
    with archivey.open_pipe(path, allow_temp_copy=True) as archive:
        assert len(list(copies.iterdir())) == 1
        assert [m.name for m in archive] == ["a", "link"]
    assert path.exists()


def test_bytes_no_format_claims_are_refused_after_the_copy(copies: Path) -> None:
    with pytest.raises(FormatDetectionError):
        archivey.open_pipe(NonSeekableBytesIO(b"\0" * 100), allow_temp_copy=True)
    assert list(copies.iterdir()) == []


def test_the_copy_is_bounded_by_the_spool_limit(copies: Path) -> None:
    data = _zip(a=b"one")
    exact = ArchiveyConfig(spool_limits=SpoolLimits(max_bytes=len(data)))
    with archivey.open_pipe(
        NonSeekableBytesIO(data), allow_temp_copy=True, config=exact
    ) as archive:
        assert len(list(archive)) == 2
    short = ArchiveyConfig(spool_limits=SpoolLimits(max_bytes=len(data) - 1))
    with pytest.raises(ResourceLimitError, match=r"SpoolLimits\.max_bytes"):
        archivey.open_pipe(NonSeekableBytesIO(data), allow_temp_copy=True, config=short)
    assert list(copies.iterdir()) == []


def test_a_bzip2_file_over_the_limit_names_the_way_to_stream_it(copies: Path) -> None:
    # Copied since a disk image can start like it, with or without a reader for DMG.
    data = bz2.compress(random.Random(1).randbytes(20_000))
    config = ArchiveyConfig(spool_limits=SpoolLimits(max_bytes=1000))
    with pytest.raises(
        ResourceLimitError, match=r"format=ArchiveFormat\.BZ2"
    ) as raised:
        archivey.open_pipe(
            NonSeekableBytesIO(data), allow_temp_copy=True, config=config
        )
    assert raised.value.source_format == ArchiveFormat.BZ2
    assert list(copies.iterdir()) == []
    with archivey.open_pipe(
        NonSeekableBytesIO(data),
        allow_temp_copy=True,
        config=config,
        format=ArchiveFormat.BZ2,
    ) as archive:
        assert len(list(archive)) == 1


class _Fails(NonSeekableBytesIO):
    """A pipe that breaks once ``good`` bytes were read."""

    def __init__(self, data: bytes, good: int) -> None:
        super().__init__(data)
        self._good = good

    def read(self, n: int = -1, /) -> bytes:
        if self._good <= 0:
            raise TransientSourceError("the pipe broke")
        data = super().read(self._good if n < 0 else min(n, self._good))
        self._good -= len(data)
        return data


def test_a_pipe_that_breaks_leaves_no_copy(copies: Path) -> None:
    data = _zip(a=bytes(range(256)) * 20_000)
    source = _Fails(data, good=len(data) - 10)
    with pytest.raises(TransientSourceError):
        archivey.open_pipe(source, format="zip", allow_temp_copy=True)
    assert list(copies.iterdir()) == []


def test_a_damaged_copy_leaves_nothing(copies: Path) -> None:
    source = NonSeekableBytesIO(_zip(a=b"one")[:-30])
    with (
        pytest.raises(archivey.CorruptionError),
        archivey.open_pipe(source, allow_temp_copy=True) as archive,
    ):
        list(archive)
    assert list(copies.iterdir()) == []


def test_a_reader_nobody_closes_removes_its_copy(copies: Path) -> None:
    archive = archivey.open_pipe(
        NonSeekableBytesIO(_zip(a=b"one")), allow_temp_copy=True
    )
    assert len(list(copies.iterdir())) == 1
    del archive
    gc.collect()
    assert list(copies.iterdir()) == []


def test_what_cannot_be_opened_is_refused_before_the_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_copy(*args: object, **kwargs: object) -> None:
        raise AssertionError("copied")

    monkeypatch.setattr("archivey.core.copy_to_temporary_file", no_copy)
    config = ArchiveyConfig(formats=FormatPolicy(only={archivey.ContainerFormat.TAR}))
    with pytest.raises(UnsupportedFeatureError):
        archivey.open_pipe(
            NonSeekableBytesIO(_zip(a=b"one")), allow_temp_copy=True, config=config
        )
    # As if ZIP needed a package that is not installed.
    monkeypatch.setattr(ZipReadBackend, "OPTIONAL_DEPENDENCY", "no_such_package_xyz")
    with pytest.raises(PackageNotInstalledError):
        archivey.open_pipe(NonSeekableBytesIO(_zip(a=b"one")), allow_temp_copy=True)


def test_the_pipe_reports_its_reads_once() -> None:
    data = _zip(a=bytes(range(256)) * 4000)
    seen: list[SourceProgress] = []
    with archivey.open_pipe(
        NonSeekableBytesIO(data),
        allow_temp_copy=True,
        on_source_read=seen.append,
        source_read_step=0,
    ) as archive:
        _read(archive)
    assert seen[-1].bytes_read == len(data)


def test_a_stop_from_the_callback_ends_the_copy(copies: Path) -> None:
    def stop(progress: SourceProgress) -> None:
        raise SourceStop

    with pytest.raises(SourceStop):
        archivey.open_pipe(
            NonSeekableBytesIO(_zip(a=b"one")),
            allow_temp_copy=True,
            on_source_read=stop,
            source_read_step=0,
        )
    assert list(copies.iterdir()) == []


def test_a_diagnostic_is_reported_once() -> None:
    seen: list[DiagnosticCode] = []
    source = NonSeekableBytesIO(_zip(a=b"one"))
    source.name = "x.7z"  # type: ignore[attr-defined]  # a name of another format
    with archivey.open_pipe(
        source, allow_temp_copy=True, on_diagnostic=lambda d: seen.append(d.code)
    ) as archive:
        list(archive)
        assert archive.info.format == archivey.ArchiveFormat.ZIP
    assert seen
    assert len(seen) == len(set(seen))


def test_an_error_names_the_source_and_not_the_copy(copies: Path) -> None:
    source = NonSeekableBytesIO(_zip(a=b"one")[:-30])
    source.name = "upload.zip"  # type: ignore[attr-defined]  # as a real pipe has
    with (
        pytest.raises(archivey.CorruptionError) as info,
        archivey.open_pipe(source, allow_temp_copy=True) as archive,
    ):
        list(archive)
    assert info.value.archive_name == "upload.zip"
    assert str(copies) not in str(info.value)


@requires_unrar_cli()
@requires("cryptography")
def test_a_password_opens_a_copy() -> None:
    data = (FIXTURES / "rar" / "encrypted_header__.rar").read_bytes()
    with pytest.raises(EncryptionError):
        archivey.open_pipe(NonSeekableBytesIO(data), allow_temp_copy=True)
    with archivey.open_pipe(
        NonSeekableBytesIO(data), password="header_password", allow_temp_copy=True
    ) as archive:
        assert list(archive)


def test_a_copy_joins_its_parent_s_nest() -> None:
    with (
        archivey.open_archive(io.BytesIO(_tar())) as parent,
        archivey.open_pipe(
            NonSeekableBytesIO(_zip(a=b"one")), parent=parent, allow_temp_copy=True
        ) as archive,
    ):
        assert len(list(archive)) == 2


def test_the_option_must_be_a_bool() -> None:
    with pytest.raises(ArchiveyUsageError, match="allow_temp_copy"):
        archivey.open_pipe(io.BytesIO(_tar()), allow_temp_copy=1)  # type: ignore[arg-type]  # wrong on purpose


def test_a_single_compressed_file_is_not_copied(copies: Path) -> None:
    with archivey.open_pipe(
        NonSeekableBytesIO(gzip.compress(b"x")), allow_temp_copy=True
    ) as archive:
        assert list(copies.iterdir()) == []
        assert archive.format.stream is StreamFormat.GZIP
