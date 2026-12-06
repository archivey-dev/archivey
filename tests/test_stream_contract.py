"""One contract, every stream class.

Six of the ten S79 batch 2 findings were sibling stream classes that drifted apart:
one forgot the closed check, one forgot ``seekable()`` before a seek, one let a
non-blocking ``None`` through. This file builds every ``ReadOnlyIOStream`` subclass it
can over a plain inner stream and holds each to the same rules:

- once closed, ``read``, ``readinto``, ``seek`` and ``tell`` raise ``ValueError``;
- ``close()`` leaves the stream closed and can be called again, also when the inner's
  own ``close()`` raises;
- a stream whose ``seekable()`` is ``False`` refuses ``seek``.

A non-blocking ``None`` is not on the list: ``ArchiveSource`` refuses it where a
caller's stream enters archivey, so no inner layer ever sees one.

``test_every_stream_class_is_in_the_matrix_or_says_why_not`` keeps the table honest:
a new subclass must get a factory here or a line in ``_NOT_BUILT`` naming what it
needs that a plain inner stream cannot give. A class in ``_NOT_BUILT`` is held to the
closed rule by reading its source instead
(``test_a_stream_not_built_here_checks_closed_first``).
"""

from __future__ import annotations

import ast
import inspect
import io
import textwrap
import threading
from collections.abc import Callable, Mapping, Set as AbstractSet
from typing import BinaryIO, cast

import pytest
from _pytest.mark import ParameterSet

from archivey.internal.backends.rar.copy_sources import _TeeBlock
from archivey.internal.backends.rar.forward import ForwardSource
from archivey.internal.backends.rar.forward_reader import _ForwardMemberStream
from archivey.internal.backends.sevenzip.pipeline import _DecodedPastSizeCheck
from archivey.internal.backends.sevenzip.reader import _FolderEndCheck, _ReadAheadStream
from archivey.internal.backends.tar_reader import _DecodeThroughSkips
from archivey.internal.backends.zip.forward_reader import _Replay, _SpoolView
from archivey.internal.backends.zip.local_walk import _HeldBytes
from archivey.internal.backends.zip.reader import (
    _ClosesPayload,
    _UnconfirmedZipCryptoStream,
)
from archivey.internal.backends.zip.zipcrypto import ZipCryptoDecryptStream, new_keys
from archivey.internal.format_adapter import _ForwardInput
from archivey.internal.measurement import ByteCounter, SeekCounter
from archivey.internal.password_confirm import UnverifiedPasswordReadWatch
from archivey.internal.source import PipeView
from archivey.internal.streams.archive_stream import ArchiveStreamImpl
from archivey.internal.streams.blocks import BlockStream
from archivey.internal.streams.codecs.rapidgzip_select import _StdlibSeekContract
from archivey.internal.streams.codecs.segmented import SegmentedStream
from archivey.internal.streams.counting import (
    CountingReader,
    OutputCountingStream,
    SeekCountingStream,
)
from archivey.internal.streams.decompressor_stream import DecompressorStream
from archivey.internal.streams.readahead import ReadAheadStream
from archivey.internal.streams.respawn import RespawnStream
from archivey.internal.streams.streamtools.fullcount import FullCountStream
from archivey.internal.streams.streamtools.locked import LockedStream
from archivey.internal.streams.streamtools.slice import SharedView, SlicingStream
from archivey.internal.streams.streamtools.sparse import SparseStream
from archivey.internal.streams.verify import VerifyingStream
from archivey.internal.walk_handoff import MemberDataView
from tests.streams_util import NonSeekableBytesIO
from tests.test_decompressor_stream_read import _ScalingDecoder
from tests.test_stream_bases import (
    _import_all_archivey_modules,
    _readonly_stream_subclasses,
)

DATA = bytes(range(256)) * 4

# A factory builds the stream over ``inner``; the classes that ignore it are in
# ``_NO_INNER``.
Factory = Callable[[BinaryIO], io.IOBase]


def _blocks(_inner: BinaryIO) -> io.IOBase:
    return BlockStream(len(DATA), 64, lambda i: DATA[i * 64 : (i + 1) * 64])


def _member_data_view(inner: BinaryIO) -> io.IOBase:
    view = SharedView(inner, 0, len(DATA), lock=threading.Lock())
    return MemberDataView(view, 0, 100, what="member")


_FACTORIES: dict[type, Factory] = {
    ArchiveStreamImpl: lambda inner: ArchiveStreamImpl(
        lambda: inner, translate=lambda _e: None
    ),
    BlockStream: _blocks,
    CountingReader: CountingReader,
    DecompressorStream: lambda inner: DecompressorStream(
        inner,
        make_decoder=lambda _point, _inner: _ScalingDecoder(1, honour_max_length=True),
    ),
    ForwardSource: ForwardSource,
    FullCountStream: FullCountStream,
    LockedStream: lambda inner: LockedStream(inner, threading.Lock()),
    MemberDataView: _member_data_view,
    OutputCountingStream: lambda inner: OutputCountingStream(inner, ByteCounter()),
    PipeView: lambda inner: PipeView(inner, owns=True, name=None),
    ReadAheadStream: lambda inner: ReadAheadStream(inner, 16),
    RespawnStream: lambda inner: RespawnStream(
        lambda: io.BytesIO(DATA), inner, size=None, what="member"
    ),
    SeekCountingStream: lambda inner: SeekCountingStream(inner, SeekCounter()),
    SegmentedStream: SegmentedStream,
    SharedView: lambda inner: SharedView(inner, 2, 100, lock=threading.Lock()),
    SlicingStream: lambda inner: SlicingStream(inner, 2, 100, owns_inner=True),
    SparseStream: lambda inner: SparseStream(inner, [0], [100], 200),
    UnverifiedPasswordReadWatch: lambda inner: UnverifiedPasswordReadWatch(
        inner, size=None, on_unverified=lambda _s: None
    ),
    VerifyingStream: lambda inner: VerifyingStream(inner, {}),
    ZipCryptoDecryptStream: lambda inner: ZipCryptoDecryptStream(
        inner, new_keys(b"pw"), length=len(DATA)
    ),
    _ClosesPayload: lambda inner: _ClosesPayload(inner, io.BytesIO()),
    _DecodeThroughSkips: _DecodeThroughSkips,
    _DecodedPastSizeCheck: lambda inner: _DecodedPastSizeCheck(
        inner, size=len(DATA), label="folder"
    ),
    _FolderEndCheck: _FolderEndCheck,
    _ForwardInput: _ForwardInput,
    _ForwardMemberStream: lambda inner: _ForwardMemberStream(inner, lambda: None),
    _HeldBytes: lambda _inner: _HeldBytes(memoryview(DATA)),
    _ReadAheadStream: lambda inner: _ReadAheadStream(b"ab", inner),
    _Replay: lambda inner: _Replay(b"ab", inner),
    _SpoolView: lambda _inner: _SpoolView(DATA),
    _StdlibSeekContract: _StdlibSeekContract,
    _TeeBlock: lambda inner: _TeeBlock(inner, lambda _o, _b: None),
    _UnconfirmedZipCryptoStream: lambda inner: _UnconfirmedZipCryptoStream(
        inner, payload_complete=lambda: True, confirmed_after=None
    ),
}

# Classes that hold their bytes themselves: no inner stream to close or starve.
_NO_INNER = {BlockStream, _HeldBytes, _SpoolView}

# Seekable() says False, yet a short seek is served on purpose.
_SEEKS_ANYWAY: dict[type, str] = {
    ForwardSource: (
        "the RAR header walk over a pipe seeks back into the bytes it still holds "
        "(signature check, trailing scan); anything else raises"
    ),
}

# Each class not built here, and what it needs that a plain inner stream cannot give.
# The behaviour of each is covered by its own module's tests.
_NOT_BUILT: dict[str, str] = {
    "_ForwardUnrarStream": "a running unrar process and its volume feeder",
    "_RollingUnrarStream": "a running unrar process and its volume feeder",
    "_UnrarOwnedStream": "a running unrar process",
    "_CheckedRun": "a RAR non-solid batch",
    "_ClosesSyntheticFile": "a RAR synthetic-read handle",
    "_SolidPassPipe": "a RAR solid pass run supplier",
    "_FolderChecks": "a 7z folder with CRC anchors and callbacks",
    "_ForwardSlice": "a TAR walker",
    "_HeldSlice": "a TAR walker",
    "WinZipAesCodecEnd": "a WinZip AES decrypt stage",
    "WinZipAesDecryptStream": "WinZip AES keys and a cipher backend",
    "WinZipAesForwardStream": "WinZip AES keys and a cipher backend",
    "_CutShortWatch": "a ZIP pass's member data",
    "_KeptData": "kept ZIP ciphertext",
    "_PassStream": "a ZIP pass",
    "MemberData": "a ZIP local-header walk",
    "_CodecData": "a ZIP local-header walk",
    "_ScannedData": "a ZIP local-header walk",
    "_SizedData": "a ZIP local-header walk",
    "DecodeRatioGuard": "decoder limits and a ratio tally",
    "_BoundedPeekReader": "a detection candidate view",
    "ProcessOutputStream": "abstract: a running external process",
    "UnarOutputStream": "a running unar process",
    "_DataWalkStream": "a format adapter's data walk",
    "_DecodedWindow": "a format adapter's decoded state",
    "_SpanWindow": "a format adapter's forward stream and span",
    "ArchiveSource": "the source resolver; its contract is tested in test_source*",
    "_ArrivedView": "an ArchiveSource",
    "Bcj2DecoderStream": "four BCJ2 input streams",
    "_Bzip2EmptyStreamCheck": "codec source views",
    "_GzipTruncationCheckStream": "codec source views",
    "RapidgzipChildStream": "the rapidgzip extra",
    "_StdlibOnAcceleratorError": "codec source views",
    "_DeflateEndCheckStream": "codec source views",
    "_ZlibAdlerCheckStream": "codec source views",
    "BudgetDrawStream": "a nest or stage draw budget",
    "AesDecryptStream": "AES parameters and a cipher backend",
    "_MemberSlice": "a solid block reader",
    "ArchiveStream": "abstract public type",
}


class _CloseRaises(io.BytesIO):
    """An inner whose ``close()`` fails once, the way a dying pipe's can."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.failed = False

    def close(self) -> None:
        if not self.failed:
            self.failed = True
            raise OSError("close failed")
        super().close()


def _params(
    *,
    skip: AbstractSet[type] = frozenset(),
    xfail: Mapping[type, str] = {},
) -> list[ParameterSet]:
    return [
        pytest.param(
            cls,
            factory,
            id=cls.__qualname__,
            marks=[pytest.mark.xfail(strict=True, reason=xfail[cls])]
            if cls in xfail
            else [],
        )
        for cls, factory in sorted(
            _FACTORIES.items(), key=lambda kv: kv[0].__qualname__
        )
        if cls not in skip
    ]


def test_every_stream_class_is_in_the_matrix_or_says_why_not() -> None:
    _import_all_archivey_modules()
    names = {cls.__qualname__ for cls in _readonly_stream_subclasses()}
    built = {cls.__qualname__ for cls in _FACTORIES}
    missing = sorted(names - built - set(_NOT_BUILT))
    assert not missing, (
        f"add each to _FACTORIES, or to _NOT_BUILT with what it needs: {missing}"
    )
    both = sorted(built & set(_NOT_BUILT))
    assert not both, f"in both tables: {both}"
    stale = sorted(set(_NOT_BUILT) - names)
    assert not stale, f"_NOT_BUILT names no class: {stale}"


@pytest.mark.parametrize(("cls", "factory"), _params())
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda s: s.read(1), id="read1"),
        pytest.param(lambda s: s.read(0), id="read0"),
        pytest.param(lambda s: s.read(), id="read-all"),
        pytest.param(lambda s: s.readinto(bytearray(4)), id="readinto"),
        pytest.param(lambda s: s.seek(0), id="seek"),
        pytest.param(lambda s: s.tell(), id="tell"),
    ],
)
@pytest.mark.parametrize("inner_kind", ["plain", "close-raises"])
def test_a_closed_stream_refuses_io(
    cls: type, factory: Factory, call: Callable[[io.IOBase], object], inner_kind: str
) -> None:
    # Over an inner whose close fails, the inner stays open: the refusal must come
    # from the stream's own closed check, not from the inner's.
    if inner_kind == "close-raises" and cls in _NO_INNER:
        pytest.skip("no inner")
    inner = io.BytesIO(DATA) if inner_kind == "plain" else _CloseRaises(DATA)
    stream = factory(inner)
    try:
        stream.close()
    except OSError:
        pass
    with pytest.raises(ValueError):
        call(stream)


@pytest.mark.parametrize(("cls", "factory"), _params(skip=_NO_INNER))
def test_close_finishes_even_when_the_inner_close_raises(
    cls: type, factory: Factory
) -> None:
    stream = factory(_CloseRaises(DATA))
    try:
        stream.close()
    except OSError:
        pass
    assert stream.closed
    stream.close()


# Breaks the seek rule today; each entry is fixed in its own change.
_SEEK_RULE_XFAIL: dict[type, str] = {
    ReadAheadStream: (
        "seeks inside its buffer over an inner that cannot seek; the maintainer "
        "ruled it must refuse, fixed in its own change"
    ),
}


@pytest.mark.parametrize(
    ("cls", "factory"), _params(skip=_NO_INNER, xfail=_SEEK_RULE_XFAIL)
)
def test_a_stream_that_says_it_cannot_seek_refuses_seek(
    cls: type, factory: Factory
) -> None:
    if cls in _SEEKS_ANYWAY:
        pytest.skip(_SEEKS_ANYWAY[cls])
    try:
        stream = factory(cast("BinaryIO", NonSeekableBytesIO(DATA)))
    except ValueError:
        pytest.skip("refuses a non-seekable inner when built")
    try:
        if stream.seekable():
            pytest.skip("seekable over a non-seekable inner (buffers or respawns)")
        stream.read(3)
        with pytest.raises(io.UnsupportedOperation):
            stream.seek(0)
    finally:
        stream.close()


_IO_METHODS = frozenset({"read", "readinto", "readall", "seek", "tell"})


def _checks_closed_first(method: ast.FunctionDef) -> bool:
    """Whether ``method`` refuses a closed stream before it does anything else: in its
    first two statements, a ``_checkClosed()`` / ``_raise_if_closed()`` call, an
    ``if`` on ``closed``, or a call to the same method on ``super()`` (whose own
    check then runs). An abstract body (only a docstring, or a ``raise
    NotImplementedError``) passes."""
    body = method.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
    ):
        body = body[1:]
    if not body or (
        isinstance(body[0], ast.Raise) and "NotImplementedError" in ast.unparse(body[0])
    ):
        return True
    for statement in body[:2]:
        first_line = ast.unparse(statement).split("\n")[0]
        if "_checkClosed()" in first_line or "_raise_if_closed()" in first_line:
            return True
        if isinstance(statement, ast.If) and "closed" in ast.unparse(statement.test):
            return True
        if f"super().{method.name}(" in first_line:
            return True
    return False


def test_a_stream_not_built_here_checks_closed_first() -> None:
    """The closed rule for the classes the matrix cannot build, read from source: each
    ``read``, ``readinto``, ``readall``, ``seek`` and ``tell`` such a class defines
    refuses a closed stream before anything else, as the built ones are shown to."""
    _import_all_archivey_modules()
    missing = []
    for cls in _readonly_stream_subclasses():
        if cls.__qualname__ not in _NOT_BUILT:
            continue
        tree = ast.parse(textwrap.dedent(inspect.getsource(cls))).body[0]
        assert isinstance(tree, ast.ClassDef)
        missing.extend(
            f"{cls.__qualname__}.{node.name}"
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name in _IO_METHODS
            and not _checks_closed_first(node)
        )
    assert not missing, f"start each with self._checkClosed(): {sorted(missing)}"
