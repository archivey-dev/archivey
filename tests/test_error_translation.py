"""Tests for the exception-translation spine wired through ``ArchiveStream``.

A raw decode error raised while reading a member stream must surface as an
``ArchiveyError`` subclass (via the backend's ``_translate_exception``) stamped with
format/archive/member context (via ``_stamp_error_context``). See ``topics/errors.md``
and Phase-2 task 0.1.
"""

from __future__ import annotations

import gzip
import io
import re
import subprocess
import sys
import tarfile
import zipfile
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import BinaryIO

import pytest

from archivey import detect_format, open_archive, open_stream
from archivey.cost import (
    AccessCost,
    CostReceipt,
    ListingCost,
    StreamCapability,
)
from archivey.exceptions import ArchiveyError, ArchiveyUsageError, CorruptionError
from archivey.formats import NativeError
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.streams.archive_stream import MemberStreamParts
from archivey.types import (
    ArchiveFormat,
    ArchiveInfo,
    ArchiveMember,
    MemberType,
)
from tests.conftest import assert_raised_again, requires, requires_binary, requires_for
from tests.corruption_util import raises_corruption_not_truncation
from tests.open_requests import bare_request
from tests.streams_util import open_archive_or_pipe


class _RawDecodeError(Exception):
    """Stands in for a third-party codec library's own exception type."""


class _RaisingStream(io.RawIOBase):
    """A member stream whose read raises a raw (un-translated) library exception."""

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1, /) -> bytes:
        raise _RawDecodeError("boom")


class _TranslatingReader(BaseArchiveReader):
    """A reader that maps ``_RawDecodeError`` to ``CorruptionError`` and wraps its streams."""

    def _iter_members(self) -> Iterator[ArchiveMember]:
        yield ArchiveMember(type=MemberType.FILE, name="member.bin", size=1)

    def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
        return self._member_parts(_RaisingStream(), member.name)

    def _translate_exception(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, _RawDecodeError):
            return CorruptionError(f"decode failed: {exc}")
        return None

    def _get_archive_info(self) -> ArchiveInfo:
        return ArchiveInfo(
            format=ArchiveFormat.ZIP,
            format_version=None,
            is_solid=False,
            member_count=None,
            comment=None,
            is_encrypted=False,
            is_multivolume=False,
            cost=CostReceipt(
                listing_cost=ListingCost.INDEXED,
                access_cost=AccessCost.DIRECT,
                stream_capability=StreamCapability.SEEKABLE,
            ),
        )

    def _close_archive(self) -> None:
        pass


def test_raw_decode_error_surfaces_as_stamped_archiveyerror() -> None:
    reader = _TranslatingReader(
        bare_request(ArchiveFormat.ZIP, streaming=False, archive_name="archive.zip")
    )
    with raises_corruption_not_truncation() as excinfo:
        reader.read("member.bin")

    err = excinfo.value
    assert isinstance(err.__cause__, _RawDecodeError)  # original attached as cause
    assert err.source_format is ArchiveFormat.ZIP  # format stamped
    assert err.archive_name == "archive.zip"  # archive stamped
    assert err.member_name == "member.bin"  # member stamped


def test_untranslated_exception_propagates_unchanged() -> None:
    """A backend that doesn't recognize an exception lets it propagate (no catch-all)."""

    class _Unmapped(_TranslatingReader):
        def _translate_exception(self, exc: Exception) -> ArchiveyError | None:
            return None  # recognizes nothing

    reader = _Unmapped(
        bare_request(ArchiveFormat.ZIP, streaming=False, archive_name="archive.zip")
    )
    with pytest.raises(_RawDecodeError):
        reader.read("member.bin")


# ---------------------------------------------------------------------------
# ArchiveStream close(): failure still marks the wrapper closed
# ---------------------------------------------------------------------------


def test_archive_stream_close_failure_still_closes_wrapper() -> None:
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl

    class _FailingClose(io.BytesIO):
        failed = False

        def close(self) -> None:
            # Once: the finalizer closes it again, whenever it is collected.
            if self.failed:
                return super().close()
            self.failed = True
            raise RuntimeError("simulated close failure")

    def _translate(exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, RuntimeError):
            return CorruptionError(f"translated: {exc}")
        return None

    stream = ArchiveStreamImpl(lambda: _FailingClose(b"data"), translate=_translate)
    with raises_corruption_not_truncation():
        stream.close()
    # The wrapper is closed despite the inner failure: reads are refused and a retried
    # close() is a no-op instead of failing again.
    assert stream.closed
    with pytest.raises(ValueError):
        stream.read()
    stream.close()  # idempotent


# ---------------------------------------------------------------------------
# ArchiveStream: a lazy open that failed raises the same error on a retry
# ---------------------------------------------------------------------------


def test_a_failed_lazy_open_raises_that_error_again() -> None:
    """A retry after a failed lazy open does not call the opener again (a half-open
    backend must not be re-entered). It raises the error the first open raised. It
    used to raise a usage error that blamed a concurrent caller."""
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl

    calls = 0

    def _open() -> BinaryIO:
        nonlocal calls
        calls += 1
        raise RuntimeError("no such codec")

    def _translate(exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, RuntimeError):
            return CorruptionError(f"translated: {exc}")
        return None

    stream = ArchiveStreamImpl(_open, translate=_translate, lazy=True)
    with pytest.raises(CorruptionError) as first:
        stream.read()
    with pytest.raises(CorruptionError) as second:
        stream.read(1)
    assert_raised_again(second.value, first.value)
    assert calls == 1
    stream.close()
    with pytest.raises(ValueError, match="closed file"):
        stream.read()


def test_a_member_whose_lazy_open_failed_raises_that_error_again() -> None:
    """The same through ``stream_members()``: an unsupported ZIP method raises
    ``UnsupportedFeatureError`` on every read, not a usage error on the second."""
    from archivey.exceptions import UnsupportedFeatureError

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", b"hello")
    raw = bytearray(buf.getvalue())
    # Method 18 (IBM TERSE), in the local header and in the central directory.
    raw[8:10] = (18).to_bytes(2, "little")
    central = raw.index(b"PK\x01\x02")
    raw[central + 10 : central + 12] = (18).to_bytes(2, "little")
    seen = 0
    with open_archive(io.BytesIO(bytes(raw))) as archive:
        for _member, stream in archive.stream_members():
            seen += 1
            assert stream is not None
            with pytest.raises(UnsupportedFeatureError) as first:
                stream.read()
            with pytest.raises(UnsupportedFeatureError) as second:
                stream.read()
            assert_raised_again(second.value, first.value)
    assert seen == 1


def test_an_interrupted_lazy_open_is_not_blamed_on_another_caller() -> None:
    """A ``KeyboardInterrupt`` during the open is not stored or raised again: it is not
    the stream's error. A retry says the open was interrupted, not that another
    caller holds it, and still does not call the opener again."""
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl

    calls = 0

    def _open() -> BinaryIO:
        nonlocal calls
        calls += 1
        raise KeyboardInterrupt("ctrl-c during open")

    stream = ArchiveStreamImpl(_open, translate=lambda exc: None, lazy=True)
    with pytest.raises(KeyboardInterrupt):
        stream.read()
    with pytest.raises(ArchiveyUsageError) as excinfo:
        stream.read()
    assert str(excinfo.value) == (
        "Cannot open this member stream: an earlier attempt to open it was "
        "interrupted (KeyboardInterrupt)."
    )
    assert calls == 1
    stream.close()


# ---------------------------------------------------------------------------
# ArchiveStream: a closed underlying source surfaces as a typed error
# ---------------------------------------------------------------------------


def test_archive_stream_translates_closed_source_before_backend_translator() -> None:
    # The inner stream hitting a closed handle ("I/O operation on closed file.") is a
    # library-agnostic condition (reader or caller source closed under a live member
    # stream — see `dev-docs/topics/reading-members.md`, "Opening"). It must map
    # to ArchiveyUsageError *before* the per-library translator runs, so a
    # backend's generic ValueError mapping (e.g. ZIP's corrupt-offset rule) cannot
    # claim it as corruption.
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl

    class _ClosedUnderneath(io.BytesIO):
        def read(self, n: int = -1, /) -> bytes:
            raise ValueError("I/O operation on closed file.")

    def _greedy_value_error_translate(exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, ValueError):
            return CorruptionError(f"mislabeled: {exc}")
        return None

    stream = ArchiveStreamImpl(
        lambda: _ClosedUnderneath(b"data"),
        translate=_greedy_value_error_translate,
    )
    with pytest.raises(ArchiveyUsageError):
        stream.read()


def test_reader_boundary_translates_closed_source_before_backend_translator() -> None:
    """The reader-side boundary checks for a closed source before the translator too.

    The member open fails outside any member stream, and the translator maps every
    ``ValueError`` to corruption. The closed source must still be a usage error that
    names the member.
    """

    class _ClosedOnOpen(_TranslatingReader):
        def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
            with self._translated_errors(member.name):
                raise ValueError("I/O operation on closed file.")

        def _translate_exception(self, exc: Exception) -> ArchiveyError | None:
            if isinstance(exc, ValueError):
                return CorruptionError(f"mislabeled: {exc}")
            return None

    reader = _ClosedOnOpen(
        bare_request(ArchiveFormat.ZIP, streaming=False, archive_name="archive.zip")
    )
    with pytest.raises(
        ArchiveyUsageError,
        match=r"^Cannot read member 'member\.bin': the archive source has been closed\.$",
    ):
        reader.read("member.bin")


# ---------------------------------------------------------------------------
# Every format: a caller-closed source is a usage error, also when a member opens
# ---------------------------------------------------------------------------

_RAR_FIXTURES = Path(__file__).parent / "fixtures" / "rar"
_PAYLOAD = b"hello world " * 200


def _zip(compression: int) -> Callable[[Path], bytes]:
    def build(_tmp_path: Path) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression) as zf:
            zf.writestr("f.txt", _PAYLOAD)
        return buf.getvalue()

    return build


def _tar(mode: str) -> Callable[[Path], bytes]:
    def build(_tmp_path: Path) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode=mode) as tf:
            info = tarfile.TarInfo("f.txt")
            info.size = len(_PAYLOAD)
            tf.addfile(info, io.BytesIO(_PAYLOAD))
        return buf.getvalue()

    return build


def _gzip(_tmp_path: Path) -> bytes:
    return gzip.compress(_PAYLOAD)


def _sevenzip(tmp_path: Path) -> bytes:
    (tmp_path / "f.txt").write_bytes(_PAYLOAD)
    out = tmp_path / "a.7z"
    subprocess.run(
        ["7z", "a", "-bd", "-bso0", str(out), "f.txt"], cwd=tmp_path, check=True
    )
    return out.read_bytes()


def _iso(_tmp_path: Path) -> bytes:
    import pycdlib

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3)
    iso.add_fp(io.BytesIO(_PAYLOAD), len(_PAYLOAD), "/F.TXT;1")
    buf = io.BytesIO()
    iso.write_fp(buf)
    iso.close()
    return buf.getvalue()


def _solid_rar(_tmp_path: Path) -> bytes:
    return (_RAR_FIXTURES / "basic_solid__.rar").read_bytes()


def _nonsolid_rar(_tmp_path: Path) -> bytes:
    return (_RAR_FIXTURES / "basic_nonsolid__.rar").read_bytes()


_CLOSED_SOURCE_BUILDERS = [
    pytest.param(_zip(zipfile.ZIP_STORED), id="zip-stored"),
    pytest.param(_zip(zipfile.ZIP_DEFLATED), id="zip-deflated"),
    pytest.param(_tar("w"), id="tar"),
    pytest.param(_tar("w:gz"), id="tar-gz"),
    pytest.param(_gzip, id="gz"),
    pytest.param(_sevenzip, id="7z", marks=requires_binary("7z")),
    pytest.param(_iso, id="iso", marks=requires("pycdlib")),
    pytest.param(_solid_rar, id="rar-solid", marks=requires_binary("unrar")),
    pytest.param(_nonsolid_rar, id="rar-nonsolid", marks=requires_binary("unrar")),
]


@requires_for("archivey_disk_images", "iso")
@pytest.mark.parametrize("build", _CLOSED_SOURCE_BUILDERS)
@pytest.mark.parametrize("access", ["open", "stream_members"])
def test_source_closed_before_a_member_opens_is_a_usage_error(
    tmp_path: Path, build: Callable[[Path], bytes], access: str
) -> None:
    """The caller closes the ``BinaryIO`` they passed in, then opens a member.

    That is a usage error on every format (``dev-docs/topics/reading-members.md``: a
    caller-supplied source closed early). ZIP and ISO reported it as corruption, because
    the error came while the member opened, outside the member stream that already
    mapped it; a solid RAR let the raw ``ValueError`` out.
    """
    source = io.BytesIO(build(tmp_path))
    with open_archive(source) as reader:
        member = next(m for m in reader.members() if m.is_file)
        source.close()
        expected = (
            rf"^Cannot read member '{re.escape(member.name)}': "
            r"the archive source has been closed\.$"
        )
        with pytest.raises(ArchiveyUsageError, match=expected):
            if access == "open":
                reader.read(member)
            else:
                for _member, stream in reader.stream_members():
                    if stream is not None:
                        stream.read()


@requires_for("archivey_disk_images", "iso")
@pytest.mark.parametrize("build", _CLOSED_SOURCE_BUILDERS)
@pytest.mark.parametrize(
    ("mode", "access"),
    [
        ("default", "members"),
        ("default", "iter"),
        ("default", "stream_members"),
        # A streaming reader has no ``members()``.
        ("streaming", "iter"),
        ("streaming", "stream_members"),
    ],
)
def test_source_closed_before_the_first_listing_is_a_usage_error(
    tmp_path: Path, build: Callable[[Path], bytes], mode: str, access: str
) -> None:
    """The caller closes the ``BinaryIO`` they passed in before the reader has listed.

    A format that read its whole listing at the open still lists. One that reads it
    now (ZIP's directory, TAR's headers) raises the usage error that names no member,
    from the walk every format shares: ZIP let io's ``ValueError`` out."""
    source = io.BytesIO(build(tmp_path))
    reader = open_archive(source, streaming=mode == "streaming")
    source.close()
    try:
        if access == "members":
            listed = len(reader.members())
        elif access == "iter":
            listed = len(list(reader))
        else:
            listed = len([member for member, _stream in reader.stream_members()])
    except ArchiveyUsageError as exc:
        assert exc.raw_message == "Cannot read this stream: its source has been closed."
    else:
        assert listed
    finally:
        reader.close()


def _list_tar_after_close(tmp_path: Path) -> None:
    source = io.BytesIO(_tar("w")(tmp_path))
    with open_archive(source) as reader:
        source.close()
        list(reader.members())


def _read_open_stream_after_close(_tmp_path: Path) -> None:
    source = io.BytesIO(gzip.compress(_PAYLOAD))
    with open_stream(source) as stream:
        source.close()
        stream.read()


@pytest.mark.parametrize(
    "act",
    [
        pytest.param(_list_tar_after_close, id="tar-listing"),
        pytest.param(_read_open_stream_after_close, id="open_stream-gz"),
    ],
)
def test_source_closed_with_no_member_is_a_usage_error_naming_no_member(
    tmp_path: Path, act: Callable[[Path], None]
) -> None:
    """The caller closes the source where no member is involved.

    TAR lists lazily, so listing reads the closed source; it runs through the same
    reader boundary as a member open, with no member name. ``open_stream`` hands back
    a bare codec stream with no archive at all. Neither message may name or imply a
    member or an archive.
    """
    with pytest.raises(
        ArchiveyUsageError,
        match=r"^Cannot read this stream: its source has been closed\.$",
    ):
        act(tmp_path)


# --- codec translators show the library's text, not its repr -------------------------


def _library_error(module: str, attr: str, text: str) -> Exception:
    """``module.attr(text)``, or a skip when the optional library is not installed.

    Loaded through ``deps`` as a codec open would: a translator only knows a lazily
    imported library's types once it has been loaded."""
    from archivey.internal.streams.codecs import deps

    lib = getattr(deps, module).load()
    if lib is None:
        pytest.skip(f"requires {module}")
    return getattr(lib, attr)(text)


def _zstd_error(text: str) -> Exception:
    from archivey.internal.streams.codecs import deps

    zstd = deps.zstd.load()
    if zstd is None:
        pytest.skip("requires a zstd library")
    return zstd.ZstdError(text)


_LIBRARY_ERRORS: list[tuple[str, str, Callable[[], Exception]]] = [
    ("gzip", "Error reading gzip stream: ", lambda: zlib.error("invalid stored block")),
    ("zlib", "Error reading zlib stream: ", lambda: zlib.error("invalid distance")),
    ("deflate", "Error reading deflate stream: ", lambda: zlib.error("invalid code")),
    (
        "bzip2",
        "bzip2 stream is corrupt: ",
        lambda: OSError("Invalid data stream"),
    ),
    (
        "deflate64",
        "Error reading deflate64 stream: ",
        lambda: ValueError("Invalid block type"),
    ),
    (
        "lz4",
        "Error reading lz4 stream: ",
        # A moved codec gets its library's errors as ``NativeError``
        # (``CodecHandler.native_errors``), in this process and from a child alike.
        lambda: NativeError(
            "RuntimeError", "LZ4F_decompress failed with code: ERROR_GENERIC"
        ),
    ),
    (
        "brotli",
        "Error reading brotli stream: ",
        lambda: NativeError("error", "brotli: decoder failed"),
    ),
    (
        "zstd",
        "Error reading zstd stream: ",
        lambda: _zstd_error("Unknown frame descriptor"),
    ),
    (
        "ppmd",
        "Error reading PPMd stream: ",
        lambda: _library_error("pyppmd", "PpmdError", "Corrupted input data"),
    ),
]

# No text at all: the type name stands in, so the message does not end at a colon. A
# type outside builtins is named with its module, since its bare name is "error".
_TEXTLESS_ERRORS: list[tuple[str, Callable[[], Exception], str]] = [
    ("ppmd", lambda: ValueError(), "Error reading PPMd stream: ValueError"),
    ("gzip", lambda: zlib.error(), "Error reading gzip stream: zlib.error"),
    # The EOF arm resolve_codec adds after every codec's translator
    # (StreamCodec.eof_truncation).
    ("zstd", lambda: EOFError(), "zstd stream is truncated: EOFError"),
]


@requires_for("archivey_compressors", "lz4", "brotli")
@pytest.mark.parametrize(
    ("codec_name", "prefix", "make_error"),
    _LIBRARY_ERRORS,
    ids=[f"{name}-{i}" for i, (name, _, _) in enumerate(_LIBRARY_ERRORS)],
)
def test_a_codec_shows_the_librarys_text_not_its_repr(
    codec_name: str, prefix: str, make_error: Callable[[], Exception]
) -> None:
    from archivey.internal.streams.codecs import Codec, resolve_codec

    exc = make_error()
    translated = resolve_codec(Codec(codec_name)).translate(exc)
    assert isinstance(translated, ArchiveyError)
    message = exc.message if isinstance(exc, NativeError) else str(exc)
    expected = message or type(exc).__name__
    assert translated.raw_message == prefix + expected
    assert f"{type(exc).__name__}(" not in str(translated)


@pytest.mark.parametrize(
    ("codec_name", "make_error", "expected"),
    _TEXTLESS_ERRORS,
    ids=[name for name, _, _ in _TEXTLESS_ERRORS],
)
def test_a_codec_names_an_error_with_no_text_by_its_type(
    codec_name: str, make_error: Callable[[], Exception], expected: str
) -> None:
    from archivey.internal.streams.codecs import Codec, resolve_codec

    translated = resolve_codec(Codec(codec_name)).translate(make_error())
    assert isinstance(translated, ArchiveyError)
    assert translated.raw_message == expected


def test_a_key_error_shows_its_key_escaped_once() -> None:
    """``str(KeyError(k))`` is ``repr(k)``, which the message would escape again."""
    from archivey.exceptions import exception_detail

    exc = KeyError("na\x1bme")
    assert exception_detail(exc) == "na\x1bme"
    message = str(CorruptionError(f"({exception_detail(exc, with_type=True)})"))
    assert message.startswith("(KeyError: na\\x1bme)")


@pytest.mark.parametrize("opener", ["archive", "streaming", "pipe", "stream"])
def test_a_source_closed_before_the_open_is_a_usage_error(opener: str) -> None:
    """A closed file object handed to ``open_archive`` or ``open_stream`` is a mistake
    in the calling code, so it raises the closed-source ``ArchiveyUsageError``, not
    io's ``ValueError``."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a", b"x")
    source = io.BytesIO(
        gzip.compress(b"x") if opener == "stream" else buffer.getvalue()
    )
    source.close()
    with pytest.raises(ArchiveyUsageError, match="source has been closed"):
        if opener == "stream":
            open_stream(source)
        else:
            open_archive_or_pipe(
                source, streaming=opener == "streaming", pipe=opener == "pipe"
            )


def _closed(stream: BinaryIO) -> BinaryIO:
    stream.close()
    return stream


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(
            lambda data: open_archive([_closed(io.BytesIO(data)), io.BytesIO(data)]),
            id="first-volume",
        ),
        pytest.param(
            lambda data: open_archive([io.BytesIO(data), _closed(io.BytesIO(data))]),
            id="second-volume",
        ),
        pytest.param(
            lambda data: detect_format(_closed(io.BytesIO(data))), id="detect_format"
        ),
        # ``GzipFile.close()`` drops its file object, so a probe of it raises an
        # ``AttributeError``, not io's "closed file" ``ValueError``.
        pytest.param(
            lambda data: open_stream(
                _closed(gzip.GzipFile(fileobj=io.BytesIO(gzip.compress(data))))
            ),
            id="open_stream-GzipFile",
        ),
        pytest.param(
            lambda data: open_archive(
                _closed(gzip.GzipFile(fileobj=io.BytesIO(gzip.compress(data))))
            ),
            id="open_archive-GzipFile",
        ),
        pytest.param(
            lambda data: detect_format(
                _closed(gzip.GzipFile(fileobj=io.BytesIO(gzip.compress(data))))
            ),
            id="detect_format-GzipFile",
        ),
    ],
)
def test_every_way_in_refuses_a_source_closed_before_the_call(
    call: Callable[[bytes], object],
) -> None:
    """The same usage error wherever a caller's closed file object comes in: as one
    volume of a list, to ``detect_format``, or as an object whose probes do not raise
    io's own ``ValueError`` once it is closed."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a", b"x")
    with pytest.raises(ArchiveyUsageError, match="source has been closed"):
        call(buffer.getvalue())


@requires_for("archivey_compressors", "lz4")
@pytest.mark.parametrize(
    ("codec_name", "make_error"),
    [
        ("gzip", lambda: zlib.error("Error -4 while decompressing data")),
        ("zlib", lambda: zlib.error("Error -4 while decompressing data")),
        ("zstd", lambda: _zstd_error("Allocation error : not enough memory")),
        (
            "lz4",
            lambda: NativeError(
                "RuntimeError",
                "LZ4F_decompress failed with code: ERROR_allocation_failed",
            ),
        ),
    ],
)
def test_a_library_out_of_memory_is_a_memory_error(
    codec_name: str, make_error: Callable[[], Exception]
) -> None:
    """Not damage: the file may be sound."""
    from archivey.internal.streams.codecs import Codec, resolve_codec

    codec = resolve_codec(Codec(codec_name))
    exc = make_error()
    with pytest.raises(MemoryError):
        codec.translate(exc)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="RLIMIT_AS is enforced on Linux"
)
def test_a_zstd_window_that_does_not_fit_in_memory_is_a_memory_error() -> None:
    from archivey.internal.streams.codecs import deps

    if not deps.zstd.available():
        pytest.skip("requires a zstd library")
    code = """
import io, resource
from archivey import open_stream
from tests.streams_util import open_archive_or_pipe
# Loads the library before the limit, under which its import could fail.
open_stream(io.BytesIO(bytes.fromhex("28b52ffd200109000058")), format="zst").read()
# One raw block, in a frame that declares a 2 GiB window.
frame = bytes.fromhex("28b52ffd00a809000058")
with open("/proc/self/statm") as statm:
    used = int(statm.read().split()[0]) * resource.getpagesize()
limit = used + (1 << 30)
resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
try:
    open_stream(io.BytesIO(frame), format="zst").read()
except MemoryError:
    print("MemoryError")
"""
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert done.stdout == "MemoryError\n", done.stderr
