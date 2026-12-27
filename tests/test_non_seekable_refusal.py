"""What ``open_archive`` tells a caller who hands it a pipe.

The refusal is one typed error (``StreamNotSeekableError``) for every format, but the
*next step* it names depends on the backend rather than on the mode that was asked for.
TAR and the single-file compressors read forward-only, so ``open_pipe()`` really is the
fix; ZIP, RAR, ISO, 7z and CAB cannot be read as a pipe, so for those the only fix is a
seekable source. Suggesting ``open_pipe()`` there would send callers into a second
refusal that explained the retry could never have worked, which is what these tests pin
shut.

Every case names ``format=`` explicitly, so the refusal is reached before a byte is
read and no fixture archive is needed.
"""

from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    DiagnosticCode,
    DiagnosticPolicy,
    PackageNotInstalledError,
    format_availability,
    open_archive,
    open_pipe,
)
from archivey.exceptions import DiagnosticRaisedError, StreamNotSeekableError
from archivey.types import FormatSupport
from tests import moved_formats
from tests.streams_util import NonSeekableBytesIO

_FIXTURES = Path(__file__).parent / "fixtures"

# Trailing index or offset-addressed: no forward-only pass exists for these.
_NEEDS_SEEK = (
    # Its directory, at the end, can change what the headers before it said.
    ArchiveFormat.ZIP,
    # All its headers are read first, then the data they stand between.
    ArchiveFormat.RAR,
    ArchiveFormat("iso"),
    ArchiveFormat.SEVEN_Z,
    # Its file table points at folders anywhere in the file.
    ArchiveFormat("cab"),
)

# Read front to back, so a pipe is fine once the caller asks for pipe mode. The
# single-file compressors share one backend and one SUPPORTS_STREAMING_NON_SEEKABLE, so
# sampling only GZ would miss a per-codec regression; the ones whose package is absent
# skip through _skip_unless_registered rather than being left out of the list.
_READS_FORWARD = (
    ArchiveFormat.TAR,
    ArchiveFormat.TAR_GZ,
    ArchiveFormat.GZ,
    ArchiveFormat.BZ2,
    ArchiveFormat.XZ,
    ArchiveFormat.ZST,
    moved_formats.LZ4,
    ArchiveFormat.LZIP,
    ArchiveFormat.ZLIB,
    moved_formats.BROTLI,
)


def _skip_unless_registered(fmt: ArchiveFormat) -> None:
    # Only the forward-reading formats need this. Their refusal without pipe=True comes
    # after the availability check, so `.lz4` or `.zst` without its package fails as
    # PackageNotInstalledError first. The seek-only formats are refused before that
    # check, so their tests run in a core-only install too.
    availability = format_availability(fmt)
    if availability.support is FormatSupport.NONE:
        pytest.skip(f"{fmt.display_name} has no usable backend here")


@pytest.mark.parametrize("fmt", _NEEDS_SEEK, ids=lambda f: f.display_name)
@pytest.mark.parametrize(
    "mode",
    [{}, {"streaming": True}, {"pipe": True}],
    ids=["random", "streaming", "pipe"],
)
def test_seek_only_format_never_proposes_pipe(
    fmt: ArchiveFormat, mode: dict[str, bool]
) -> None:
    with pytest.raises(StreamNotSeekableError) as excinfo:
        open_archive(NonSeekableBytesIO(b""), format=fmt, **mode)

    message = str(excinfo.value)
    assert "streaming=True" not in message
    assert _proposes_only_the_copy(message), (
        f"{fmt.display_name} refuses a plain open_pipe() as well, so proposing it is "
        f"a dead end: {message}"
    )
    assert "BytesIO" in message  # the step that does work
    assert excinfo.value.source_format is fmt


@pytest.mark.parametrize("fmt", _NEEDS_SEEK, ids=lambda f: f.display_name)
def test_seek_only_format_refuses_both_modes_alike(fmt: ArchiveFormat) -> None:
    """Same source, any mode, same answer — the mode was never the problem."""
    messages = set()
    for mode in ({}, {"streaming": True}, {"pipe": True}):
        with pytest.raises(StreamNotSeekableError) as excinfo:
            open_archive(NonSeekableBytesIO(b""), format=fmt, **mode)  # type: ignore[call-overload]  # modes vary
        messages.add(str(excinfo.value))
    assert len(messages) == 1, messages


def _proposes_only_the_copy(message: str) -> bool:
    """``open_pipe()`` is named once, with the argument that makes the copy."""
    return message.count("open_pipe") == 1 and (
        "archivey.open_pipe(allow_temp_copy=True)" in message
    )


def _zip_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("a.txt", b"hello")
    return buffer.getvalue()


_ZIP_AND_RAR = pytest.mark.parametrize(
    ("fmt", "data"),
    [
        pytest.param(ArchiveFormat.ZIP, _zip_bytes(), id="zip"),
        pytest.param(
            ArchiveFormat.RAR,
            (_FIXTURES / "damaged_member" / "rar5_stored.rar").read_bytes(),
            id="rar",
        ),
    ],
)


@_ZIP_AND_RAR
@pytest.mark.parametrize("explicit", [False, True], ids=["detected", "format="])
def test_open_pipe_refuses_zip_and_rar_and_says_to_copy(
    fmt: ArchiveFormat, data: bytes, explicit: bool
) -> None:
    """The error of a real archive on a pipe names the way out: copy it, open that."""
    with pytest.raises(StreamNotSeekableError) as excinfo:
        open_pipe(NonSeekableBytesIO(data), format=fmt if explicit else None)
    message = str(excinfo.value)
    assert "to a file or a BytesIO" in message
    assert _proposes_only_the_copy(message)
    assert excinfo.value.source_format is fmt


@_ZIP_AND_RAR
def test_open_pipe_refuses_a_zip_or_rar_that_could_seek(
    fmt: ArchiveFormat, data: bytes, tmp_path: Path
) -> None:
    """A file can seek, so nothing has to be copied: ``open_archive()`` reads it."""
    path = tmp_path / "archive"
    path.write_bytes(data)
    with pytest.raises(StreamNotSeekableError, match=r"open_archive\(\)") as excinfo:
        open_pipe(path)
    assert excinfo.value.source_format is fmt
    with open_archive(path) as reader:
        assert reader.members()


@pytest.mark.parametrize("fmt", _READS_FORWARD, ids=lambda f: f.display_name)
@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
def test_forward_only_format_proposes_pipe(fmt: ArchiveFormat, streaming: bool) -> None:
    _skip_unless_registered(fmt)
    with pytest.raises(StreamNotSeekableError) as excinfo:
        open_archive(NonSeekableBytesIO(b""), format=fmt, streaming=streaming)

    message = str(excinfo.value)
    assert "archivey.open_pipe()" in message
    # format= skips detection, so the source is unread and may be retried as it is.
    assert "Nothing has been read from this source yet" in message
    assert "Detection" not in message
    assert "streaming=True" not in message
    assert excinfo.value.source_format is fmt


@pytest.mark.parametrize("explicit", [False, True], ids=["detected", "format="])
def test_the_retry_advice_follows_whether_detection_read(explicit: bool) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tf:
        tf.addfile(tarfile.TarInfo("a.txt"))
    source = NonSeekableBytesIO(buffer.getvalue())
    with pytest.raises(StreamNotSeekableError) as excinfo:
        open_archive(source, format=ArchiveFormat.TAR if explicit else None)
    message = str(excinfo.value)
    if explicit:
        assert source.tell() == 0
        assert "Nothing has been read from this source yet" in message
        assert "Detection" not in message
    else:
        assert source.tell() > 0
        assert (
            "Detection has already read from this source, so open a new one" in message
        )


@pytest.mark.parametrize("explicit", [False, True], ids=["detected", "format="])
def test_the_seek_only_advice_follows_whether_detection_read(explicit: bool) -> None:
    data = (_FIXTURES / "damaged_member" / "7z_copy_nonsolid.7z").read_bytes()
    source = NonSeekableBytesIO(data)
    with pytest.raises(StreamNotSeekableError) as excinfo:
        open_archive(source, format=ArchiveFormat.SEVEN_Z if explicit else None)
    message = str(excinfo.value)
    if explicit:
        assert source.tell() == 0
        assert "Detection" not in message
        assert "Copy the archive to a file or a BytesIO" in message
    else:
        assert "Detection has already read from this source" in message


_PEDANTIC = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.PEDANTIC)


def test_seek_only_refusal_reports_an_unused_password_first() -> None:
    """Both refusal halves emit the argument diagnostics before they refuse.

    ISO carries no encryption, so ``password=`` is ``PASSWORD_ARGUMENT_UNUSED``, which
    the pedantic preset raises. The capability refusal runs before the availability
    check, and the diagnostic comes first.
    """
    with pytest.raises(DiagnosticRaisedError) as excinfo:
        open_archive(
            NonSeekableBytesIO(b""),
            format=ArchiveFormat("iso"),
            password="x",
            config=_PEDANTIC,
        )
    assert excinfo.value.diagnostic.code is DiagnosticCode.PASSWORD_ARGUMENT_UNUSED


def test_mode_refusal_reports_an_unused_password_first() -> None:
    """The mode half keeps the same order: the diagnostic, then the refusal."""
    with pytest.raises(DiagnosticRaisedError) as excinfo:
        open_archive(
            NonSeekableBytesIO(b""),
            format=ArchiveFormat.TAR,
            streaming=False,
            password="x",
            config=_PEDANTIC,
        )
    assert excinfo.value.diagnostic.code is DiagnosticCode.PASSWORD_ARGUMENT_UNUSED


def test_availability_refusal_emits_no_argument_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The availability refusal comes before the argument diagnostics, so none is emitted.

    ``.tar.lz4`` without ``lz4`` is refused as ``PackageNotInstalledError`` while the
    reader is being chosen, before ``password=`` is checked. Under the pedantic preset
    an emitted ``PASSWORD_ARGUMENT_UNUSED`` would raise ``DiagnosticRaisedError``
    instead, so the error type is the proof. ``lz4`` is hidden the way the codec tests
    hide it (an absent ``codecs.deps.lz4``), so the case runs with or without it.
    """
    from archivey.internal.streams import codecs as codecs_module

    monkeypatch.setattr(
        codecs_module.deps, "lz4", codecs_module.deps.LazyOptional("lz4", present=False)
    )
    assert format_availability(moved_formats.TAR_LZ4).support is FormatSupport.NONE

    with pytest.raises(PackageNotInstalledError):
        open_archive(
            NonSeekableBytesIO(b""),
            format=moved_formats.TAR_LZ4,
            streaming=False,
            password="x",
            config=_PEDANTIC,
        )
