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
import zipfile
import zlib
from collections.abc import Callable, Mapping, Set as AbstractSet
from typing import TYPE_CHECKING, Any, BinaryIO, cast

import pytest
from _pytest.mark import ParameterSet

from archivey import open_archive
from archivey.config import DecoderLimits
from archivey.exceptions import CorruptionError, StreamChecksumError
from archivey.formats import WrapperStream
from archivey.internal.backends.rar.copy_sources import _TeeBlock
from archivey.internal.backends.sevenzip.pipeline import _DecodedPastSizeCheck
from archivey.internal.backends.sevenzip.reader import (
    _FolderChecks,
    _FolderEndCheck,
)
from archivey.internal.backends.tar.reader import _DecodeThroughSkips
from archivey.internal.backends.zip.passwords import _UnconfirmedZipCryptoStream
from archivey.internal.backends.zip.zipcrypto import ZipCryptoDecryptStream, new_keys
from archivey.internal.bomb_tracker import (
    DecodeRatioGuard,
    MemberRatioCheck,
    ReadRatioTally,
)
from archivey.internal.format_adapter import _ForwardInput, _full_count
from archivey.internal.measurement import ByteCounter, SeekCounter
from archivey.internal.password_confirm import UnverifiedPasswordReadWatch
from archivey.internal.source import ArchiveSource, PipeView
from archivey.internal.streams.archive_stream import ArchiveStreamImpl, CheckedBytes
from archivey.internal.streams.blocks import BlockStream
from archivey.internal.streams.callers_source import mark_source_callback
from archivey.internal.streams.codecs.rapidgzip_select import _StdlibSeekContract
from archivey.internal.streams.codecs.segmented import SegmentedStream
from archivey.internal.streams.codecs.zlib_codec import _ZlibAdlerCheckStream
from archivey.internal.streams.counting import (
    CountingReader,
    OutputCountingStream,
    SeekCountingStream,
)
from archivey.internal.streams.crypto import AesDecryptStream, AesParams
from archivey.internal.streams.decode_ahead import (
    AheadStream,
    DecodeAhead,
)
from archivey.internal.streams.decompressor_stream import DecompressorStream
from archivey.internal.streams.helper_streams import (
    DecoderStream,
    PrefixedStream,
    ReadAtStream,
)
from archivey.internal.streams.kept_ranges import KeptRangesStream
from archivey.internal.streams.readahead import ReadAheadStream
from archivey.internal.streams.respawn import RespawnStream
from archivey.internal.streams.streamtools.binaryio import OverReadError
from archivey.internal.streams.streamtools.close_also import CloseAlsoStream
from archivey.internal.streams.streamtools.fullcount import FullCountStream
from archivey.internal.streams.streamtools.kept import KeptBytes, read_exact_keeping
from archivey.internal.streams.streamtools.locked import LockedStream
from archivey.internal.streams.streamtools.slice import SharedView, SlicingStream
from archivey.internal.streams.streamtools.sparse import SparseStream
from archivey.internal.streams.verify import VerifyingStream
from archivey.internal.walk_handoff import MemberDataView
from archivey.types import ArchiveMember, MemberType
from tests.conftest import requires
from tests.streams_util import (
    FailsOnceAtCall,
    NonSeekableBytesIO,
    check_every_failure_can_be_retried,
)
from tests.test_decompressor_stream_read import _ScalingDecoder
from tests.test_stream_bases import (
    _import_all_archivey_modules,
    _readonly_stream_subclasses,
)

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

    from archivey.internal.nesting import NestDraws

DATA = bytes(range(256)) * 4

# A factory builds the stream over ``inner``; the classes that ignore it are in
# ``_NO_INNER``.
Factory = Callable[[BinaryIO], io.IOBase]


class _Stored:
    """A decompressor of data stored as it is, which never ends by itself."""

    eof = False
    needs_input = True
    unused_data = b""

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        return data

    def end_input(self) -> None:
        self.eof = True


def _blocks(_inner: BinaryIO) -> io.IOBase:
    return BlockStream(len(DATA), 64, lambda i: DATA[i * 64 : (i + 1) * 64])


def _ahead(inner: BinaryIO) -> io.IOBase:
    # Nothing is ahead, so the stream reads ``inner``.
    return AheadStream(DecodeAhead([], 1), ["unit"], inner)


def _member_data_view(inner: BinaryIO) -> io.IOBase:
    view = SharedView(inner, 0, len(DATA), lock=threading.Lock())
    return MemberDataView(view, 0, 100, what="member")


_FACTORIES: dict[type, Factory] = {
    AheadStream: _ahead,
    ArchiveStreamImpl: lambda inner: ArchiveStreamImpl(
        lambda: inner, translate=lambda _e: None
    ),
    BlockStream: _blocks,
    CloseAlsoStream: lambda inner: CloseAlsoStream(inner, lambda: None),
    CountingReader: CountingReader,
    DecodeRatioGuard: lambda inner: DecodeRatioGuard(
        inner, limits=DecoderLimits(), static_size=None, consumed=None
    ),
    DecoderStream: lambda inner: DecoderStream(inner, _Stored()),
    DecompressorStream: lambda inner: DecompressorStream(
        inner,
        make_decoder=lambda _point, _inner: _ScalingDecoder(1, honour_max_length=True),
    ),
    KeptRangesStream: lambda inner: KeptRangesStream(
        inner, reserve=lambda n: n, release=lambda _n: None, keep_from_start=True
    ),
    FullCountStream: FullCountStream,
    LockedStream: lambda inner: LockedStream(inner, threading.Lock()),
    MemberDataView: _member_data_view,
    OutputCountingStream: lambda inner: OutputCountingStream(inner, ByteCounter()),
    PipeView: lambda inner: PipeView(inner, owns=True, name=None),
    PrefixedStream: lambda inner: PrefixedStream(b"ab", inner, close=inner.close),
    ReadAtStream: lambda _inner: ReadAtStream(lambda at, n: DATA[at : at + n], 100),
    ReadAheadStream: lambda inner: ReadAheadStream(inner, 16),
    RespawnStream: lambda inner: RespawnStream(
        lambda: io.BytesIO(DATA), inner, size=None, what="member"
    ),
    SeekCountingStream: lambda inner: SeekCountingStream(inner, SeekCounter()),
    SegmentedStream: SegmentedStream,
    SharedView: lambda inner: SharedView(inner, 2, 100, lock=threading.Lock()),
    SlicingStream: lambda inner: SlicingStream(inner, 2, 100, owns_inner=True),
    SparseStream: lambda inner: SparseStream(inner, [0, 300], [100, 100], 500),
    UnverifiedPasswordReadWatch: lambda inner: UnverifiedPasswordReadWatch(
        inner, size=None, on_unverified=lambda _s: None
    ),
    VerifyingStream: lambda inner: VerifyingStream(inner, {}),
    WrapperStream: WrapperStream,
    ZipCryptoDecryptStream: lambda inner: ZipCryptoDecryptStream(
        inner, new_keys(b"pw"), length=len(DATA)
    ),
    _DecodeThroughSkips: _DecodeThroughSkips,
    _DecodedPastSizeCheck: lambda inner: _DecodedPastSizeCheck(
        inner, size=len(DATA), label="folder"
    ),
    _FolderEndCheck: _FolderEndCheck,
    _ForwardInput: _ForwardInput,
    _StdlibSeekContract: _StdlibSeekContract,
    _TeeBlock: lambda inner: _TeeBlock(inner, lambda _o, _b: None),
    _UnconfirmedZipCryptoStream: lambda inner: _UnconfirmedZipCryptoStream(
        inner, payload_complete=lambda: True, confirmed_after=None
    ),
}

# Classes that hold their bytes themselves: no inner stream to close or starve.
_NO_INNER = {BlockStream, ReadAtStream}

# Each class not built here, and what it needs that a plain inner stream cannot give.
# The behaviour of each is covered by its own module's tests.
_NOT_BUILT: dict[str, str] = {
    "_RollingUnrarStream": "a running unrar process and its volume feeder",
    "_UnrarOwnedStream": "a running unrar process",
    "_CheckedRun": "a RAR non-solid batch",
    "_SolidPassPipe": "a RAR solid pass run supplier",
    "_FolderChecks": "a 7z folder with CRC anchors and callbacks",
    "_ForwardSlice": "a TAR walker",
    "WinZipAesCodecEnd": "a WinZip AES decrypt stage",
    "WinZipAesDecryptStream": "WinZip AES keys and a cipher backend",
    "_BoundedPeekReader": "a detection candidate view",
    "ProcessOutputStream": "abstract: a running external process",
    "UnarOutputStream": "a running unar process",
    "_DataWalkStream": "a format adapter's data walk",
    "_DecodedWindow": "a format adapter's decoded state",
    "_SpanWindow": "a format adapter's forward stream and span",
    "ArchiveSource": "the source resolver; its contract is tested in test_source*",
    "_ArrivedView": "an ArchiveSource",
    "_EntryStream": "a ZIP pipe reader's walk and entry",
    "_LateCheck": "a ZIP pipe reader's walk and entry",
    "_Inflating": "a deflated ZIP member's stored bytes",
    "_Scanned": "a ZIP pipe reader's link scan",
    "_Lent": "a ZIP pipe reader's walk and entry",
    "Bcj2DecoderStream": "four BCJ2 input streams",
    "_Bzip2EmptyStreamCheck": "codec source views",
    "RapidgzipChildStream": "the rapidgzip extra",
    "_StdlibOnAcceleratorError": "codec source views",
    "_DeflateEndCheckStream": "codec source views",
    "_ZlibAdlerCheckStream": "codec source views",
    "_EndCheckStream": "abstract: a rapidgzip end check",
    "BudgetDrawStream": "a nest or stage draw budget",
    "AesDecryptStream": "AES parameters and a cipher backend",
    "_MemberSlice": "a solid block reader",
    "ArchiveStream": "abstract public type",
    "ReadStream": "abstract public type: a plugin's own read()",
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


def _unread_small(_inner: BinaryIO) -> io.IOBase:
    """A small member's stream from a pass, before its first read."""
    reader = open_archive(io.BytesIO(_small_zip()))
    members = reader.stream_members()
    _, stream = next(iter(members))
    assert type(stream) is ArchiveStreamImpl
    assert stream._unread is not None
    # The pass closes its stream when it goes.
    stream._keep = (reader, members)  # type: ignore[attr-defined]
    return stream


def _served_small(inner: BinaryIO) -> io.IOBase:
    """The same stream once it serves the member's bytes from memory."""
    stream = _unread_small(inner)
    assert stream.read(1) == DATA[:1]  # type: ignore[attr-defined]
    assert type(stream._inner) is CheckedBytes  # type: ignore[attr-defined]
    return stream


def _opened_small(_inner: BinaryIO) -> io.IOBase:
    """A small member's stream from ``open()``, which can seek."""
    reader = open_archive(io.BytesIO(_small_zip()), seekable_members=True)
    reader.members()  # ``open()`` takes the one step for a listed member.
    stream = reader.open("data")
    assert type(stream) is ArchiveStreamImpl
    assert type(stream._inner) is CheckedBytes
    stream._keep = reader  # type: ignore[attr-defined]
    return stream


def _small_zip() -> bytes:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("data", DATA)
    return archive.getvalue()


# ``ArchiveStreamImpl`` in the states that a small member's stream has. The table above
# is by class, so it builds only the ordinary one. None of them has an inner stream that
# a test can give it.
_SMALL_STATES: dict[str, Factory] = {
    "small-unread": _unread_small,
    "small-served": _served_small,
    "small-opened": _opened_small,
}


def _params_and_small_states() -> list[ParameterSet]:
    return _params() + [
        pytest.param(ArchiveStreamImpl, factory, id=name)
        for name, factory in _SMALL_STATES.items()
    ]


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


@pytest.mark.parametrize(("cls", "factory"), _params_and_small_states())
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
    if inner_kind == "close-raises" and (
        cls in _NO_INNER or factory in _SMALL_STATES.values()
    ):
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
_SEEK_RULE_XFAIL: dict[type, str] = {}


@pytest.mark.parametrize(
    ("cls", "factory"), _params(skip=_NO_INNER, xfail=_SEEK_RULE_XFAIL)
)
def test_a_stream_that_says_it_cannot_seek_refuses_seek(
    cls: type, factory: Factory
) -> None:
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


@pytest.mark.parametrize(("cls", "factory"), _params_and_small_states())
def test_a_seekable_stream_moves_where_bytesio_moves(
    cls: type, factory: Factory
) -> None:
    """A relative seek to before the start lands on 0, and a negative ``SEEK_SET`` or
    an unknown ``whence`` is a ``ValueError`` that moves nothing, in every stream
    class: a caller sees one rule whichever layer resolves the seek."""
    stream = factory(io.BytesIO(DATA))
    try:
        if not stream.seekable():
            pytest.skip("not seekable")
        # Some layers answer from the size of their own window, so take it from them.
        reference = io.BytesIO(bytes(stream.seek(0, io.SEEK_END)))
        stream.seek(3)
        reference.seek(3)
        for offset, whence in (
            (-10_000, io.SEEK_CUR),
            (5, io.SEEK_SET),
            (-2, io.SEEK_CUR),
            (-10_000, io.SEEK_END),
            (-4, io.SEEK_END),
        ):
            assert stream.seek(offset, whence) == reference.seek(offset, whence)
            assert stream.tell() == reference.tell()
        for offset, whence in ((-1, io.SEEK_SET), (0, 9)):
            with pytest.raises(ValueError):
                stream.seek(offset, whence)
            assert stream.tell() == reference.tell()
    finally:
        stream.close()


_IO_METHODS = frozenset({"read", "readinto", "readall", "seek", "tell"})


def _is_self_call(node: ast.expr, names: frozenset[str]) -> bool:
    """Whether ``node`` is ``self.<one of names>()``."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in names
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "self"
    )


def _is_super_call(node: ast.expr | None, name: str) -> bool:
    """Whether ``node`` is ``super().<name>(...)``."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == name
        and isinstance(node.func.value, ast.Call)
        and isinstance(node.func.value.func, ast.Name)
        and node.func.value.func.id == "super"
    )


_CLOSED_CHECKS = frozenset({"_checkClosed", "_raise_if_closed"})


def _checks_closed_first(method: ast.FunctionDef) -> bool:
    """Whether ``method`` refuses a closed stream before it does anything else. Its
    first statement (after a docstring) is one of: ``self._checkClosed()`` or
    ``self._raise_if_closed()``; ``if self.closed:`` whose body only raises; or a
    call of the same method on ``super()`` (whose own check then runs), alone or
    returned or assigned. An abstract body (only a docstring, or a ``raise
    NotImplementedError``) passes."""
    body = method.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
    ):
        body = body[1:]
    if not body:
        return True
    first = body[0]
    if isinstance(first, ast.Raise):
        return "NotImplementedError" in ast.unparse(first)
    if isinstance(first, ast.Expr):
        return _is_self_call(first.value, _CLOSED_CHECKS) or _is_super_call(
            first.value, method.name
        )
    if isinstance(first, ast.If):
        test = first.test
        return (
            isinstance(test, ast.Attribute)
            and test.attr == "closed"
            and isinstance(test.value, ast.Name)
            and test.value.id == "self"
            and len(first.body) == 1
            and isinstance(first.body[0], ast.Raise)
            and not first.orelse
        )
    if isinstance(first, (ast.Return, ast.Assign)):
        return _is_super_call(first.value, method.name)
    return False


@pytest.mark.parametrize(
    ("source", "passes"),
    [
        ("def read(self, n=-1):\n    self._checkClosed()\n    return b''", True),
        ("def read(self, n=-1):\n    self._raise_if_closed()\n    return b''", True),
        (
            "def read(self, n=-1):\n    if self.closed:\n        raise ValueError()",
            True,
        ),
        ("def read(self, n=-1):\n    return super().read(n)", True),
        ('def tell(self):\n    """Doc."""\n    raise NotImplementedError', True),
        # Each of these lets a closed stream through.
        ("def read(self, n=-1):\n    if not self.closed:\n        pass\n", False),
        ("def read(self, n=-1):\n    if self.closed:\n        return b''\n", False),
        ("def read(self, n=-1):\n    self._inner._checkClosed()\n", False),
        ("def read(self, n=-1):\n    x = 1\n    self._checkClosed()\n", False),
        ("def read(self, n=-1):\n    return super().seek(n)", False),
    ],
)
def test_the_closed_first_guard_reads_the_first_statement_exactly(
    source: str, *, passes: bool
) -> None:
    method = ast.parse(source).body[0]
    assert isinstance(method, ast.FunctionDef)
    assert _checks_closed_first(method) is passes


def _method_ast(function: object) -> ast.FunctionDef:
    tree = ast.parse(textwrap.dedent(inspect.getsource(function))).body[0]  # type: ignore[arg-type]
    assert isinstance(tree, ast.FunctionDef)
    return tree


def _passes_to_super(method: ast.FunctionDef) -> bool:
    """Whether ``method`` passes its closed check on to ``super()``: its first
    statement (after a docstring) calls the same method there."""
    body = method.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
    ):
        body = body[1:]
    if not body:
        return False
    first = body[0]
    value = (
        first.value if isinstance(first, (ast.Expr, ast.Return, ast.Assign)) else None
    )
    return _is_super_call(value, method.name)


def _unchecked_io_methods(
    cls: type, *, left_to_matrix: Callable[[type], bool]
) -> set[str]:
    """The I/O methods of ``cls`` that can serve a closed stream: each name in
    ``_IO_METHODS`` is followed along ``cls.__mro__``, through every ``super()`` pass,
    until a method that checks ``closed`` itself or a class ``left_to_matrix``."""
    missing = set()
    for name in _IO_METHODS:
        for base in cls.__mro__:
            if name not in vars(base):
                continue
            if left_to_matrix(base):
                break
            method = _method_ast(vars(base)[name])
            if not _checks_closed_first(method):
                missing.add(f"{base.__qualname__}.{name}")
                break
            if not _passes_to_super(method):
                break
    return missing


class _MixinWithoutCheck:
    def read(self, n: int = -1, /) -> bytes:
        return b""


def test_the_closed_first_walk_follows_super_into_a_mixin() -> None:
    from archivey.internal.streams.streamtools.base import (
        DelegatingStream,
        ReadOnlyIOStream,
    )

    class _PassesOn(_MixinWithoutCheck, DelegatingStream):
        def read(self, n: int = -1, /) -> bytes:
            return super().read(n)

    class _Checks(_MixinWithoutCheck, DelegatingStream):
        def read(self, n: int = -1, /) -> bytes:
            self._checkClosed()
            return super().read(n)

    def left_to_matrix(base: type) -> bool:
        return base in {ReadOnlyIOStream, DelegatingStream} or base.__module__ in {
            "io",
            "_io",
        }

    assert _unchecked_io_methods(_PassesOn, left_to_matrix=left_to_matrix) == {
        "_MixinWithoutCheck.read"
    }
    assert _unchecked_io_methods(_Checks, left_to_matrix=left_to_matrix) == set()


def test_a_stream_not_built_here_checks_closed_first() -> None:
    """The closed rule for the classes the matrix cannot build, read from source: each
    ``read``, ``readinto``, ``readall``, ``seek`` and ``tell`` such a class has, its own
    or inherited (from a mixin too, and through ``super()``), refuses a closed stream
    before anything else, as the built ones are shown to. The shared bases' own
    methods are left to the matrix, which builds them."""
    _import_all_archivey_modules()
    from archivey.internal.streams.streamtools.base import (
        DelegatingStream,
        ReadOnlyIOStream,
    )

    shared_bases = {ReadOnlyIOStream, DelegatingStream}

    def left_to_matrix(base: type) -> bool:
        return base in shared_bases or not base.__module__.startswith("archivey")

    missing = set()
    for cls in _readonly_stream_subclasses():
        if cls.__qualname__ in _NOT_BUILT:
            missing |= _unchecked_io_methods(cls, left_to_matrix=left_to_matrix)
    assert not missing, f"start each with self._checkClosed(): {sorted(missing)}"


def _super_close_on_every_path(method: ast.FunctionDef) -> bool:
    """Whether ``method`` (a ``close()``) reaches ``super().close()`` whatever its own
    steps raise. After a docstring, an ``if self.closed: return`` and plain
    assignments that call nothing, its first statement is one of:
    ``super().close()`` itself; a ``try`` whose ``finally`` reaches it by this same
    rule; a ``try`` whose body starts with it (the rest of the cleanup then sits in
    the ``finally``); or an ``if not self.closed:`` with nothing after it, whose body
    is one of these."""

    def reaches(body: list[ast.stmt]) -> bool:
        while (
            body
            and isinstance(body[0], (ast.Assign, ast.AnnAssign))
            and not any(isinstance(sub, ast.Call) for sub in ast.walk(body[0]))
        ):
            body = body[1:]
        if not body:
            return False
        first = body[0]
        if isinstance(first, ast.Expr):
            return _is_super_call(first.value, "close")
        if isinstance(first, ast.If):
            return (
                ast.unparse(first.test) == "not self.closed"
                and not first.orelse
                and len(body) == 1
                and reaches(first.body)
            )
        if isinstance(first, ast.Try):
            if reaches(first.finalbody):
                return True
            return (
                bool(first.body)
                and isinstance(first.body[0], ast.Expr)
                and _is_super_call(first.body[0].value, "close")
                and bool(first.finalbody)
            )
        return False

    body = method.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
    ):
        body = body[1:]
    # Only at the top: in a ``finally`` the ``return`` would drop the exception.
    if (
        body
        and isinstance(body[0], ast.If)
        and ast.unparse(body[0].test) == "self.closed"
        and [ast.unparse(s) for s in body[0].body] == ["return"]
        and not body[0].orelse
    ):
        body = body[1:]
    return reaches(body)


@pytest.mark.parametrize(
    ("source", "passes"),
    [
        ("def close(self):\n    super().close()", True),
        (
            (
                "def close(self):\n    if self.closed:\n        return\n"
                "    try:\n        self._inner.close()\n    finally:\n        super().close()"
            ),
            True,
        ),
        (
            (
                "def close(self):\n    try:\n        super().close()\n"
                "    finally:\n        self._stage.close()"
            ),
            True,
        ),
        (
            (
                "def close(self):\n    error = None\n    try:\n        self._inner.close()\n"
                "    finally:\n        super().close()"
            ),
            True,
        ),
        # Each of these skips super().close() when a step before it raises.
        ("def close(self):\n    self._inner.close()\n    super().close()", False),
        (
            (
                "def close(self):\n    for cb in self._cbs:\n        cb()\n"
                "    try:\n        pass\n    finally:\n        super().close()"
            ),
            False,
        ),
        (
            (
                "def close(self):\n    x = self._take()\n    try:\n        pass\n"
                "    finally:\n        super().close()"
            ),
            False,
        ),
        (
            (
                "def close(self):\n    try:\n        self._inner.close()\n"
                "    except OSError:\n        pass\n    super().close()"
            ),
            False,
        ),
        (
            (
                "def close(self):\n    if not self.closed:\n        try:\n"
                "            self._inner.close()\n        finally:\n"
                "            super().close()"
            ),
            True,
        ),
        (
            (
                "def close(self):\n    if not self.closed:\n        self._inner.close()\n"
                "        super().close()"
            ),
            False,
        ),
        # A step in the finally ahead of super().close(), a conditional call, and a
        # call inside a nested def that never runs (review K2).
        (
            (
                "def close(self):\n    try:\n        pass\n    finally:\n"
                "        self._x.close()\n        super().close()"
            ),
            False,
        ),
        (
            (
                "def close(self):\n    try:\n        pass\n    finally:\n"
                "        if self._ok:\n            super().close()"
            ),
            False,
        ),
        (
            (
                "def close(self):\n    try:\n        self._x.close()\n    finally:\n"
                "        def f():\n            super().close()"
            ),
            False,
        ),
        (
            (
                "def close(self):\n    try:\n        pass\n    finally:\n"
                "        self._x = None\n        try:\n            super().close()\n"
                "        finally:\n            self._y.clear()"
            ),
            True,
        ),
        # The closed guard belongs at the top only (review K4).
        (
            (
                "def close(self):\n    try:\n        self._x.close()\n    finally:\n"
                "        if self.closed:\n            return\n        super().close()"
            ),
            False,
        ),
    ],
)
def test_the_close_guard_reads_the_shape_exactly(source: str, *, passes: bool) -> None:
    method = ast.parse(source).body[0]
    assert isinstance(method, ast.FunctionDef)
    assert _super_close_on_every_path(method) is passes


def test_a_stream_not_built_here_closes_even_when_its_own_steps_raise() -> None:
    """The matrix's second rule for the classes it cannot build, read from source:
    ``close()`` leaves the stream closed even when one of its own steps (an inner's
    close, a callback, a pool hand-back) raises, as the built ones are shown to. The
    closed checks above all depend on that flag."""
    _import_all_archivey_modules()
    missing = sorted(
        cls.__qualname__
        for cls in _readonly_stream_subclasses()
        if cls.__qualname__ in _NOT_BUILT
        and "close" in vars(cls)
        and not _super_close_on_every_path(_method_ast(vars(cls)["close"]))
    )
    assert not missing, f"call super().close() in a finally: {missing}"


def test_a_source_whose_close_callback_raises_is_still_closed() -> None:

    source = ArchiveSource.for_stream(io.BytesIO(b"abcdef"))
    source.read(1)

    def fails() -> None:
        raise OSError("callback failed")

    source.on_close(fails)
    with pytest.raises(OSError, match="callback failed"):
        source.close()
    assert source.closed
    with pytest.raises(ValueError):
        source.read(1)


def test_a_data_walk_stream_whose_hand_back_raises_is_still_closed() -> None:
    from archivey.internal import format_adapter
    from archivey.internal.streams.streamtools.base import ReadOnlyIOStream

    class _Window:
        closed = False

        def close(self) -> None:
            self.closed = True

    class _Adapter:
        def _return_data_walk(self, walk: object) -> None:
            raise OSError("hand-back failed")

    stream = format_adapter._DataWalkStream.__new__(format_adapter._DataWalkStream)
    window = _Window()
    stream._adapter = cast("format_adapter.SequentialReaderAdapter", _Adapter())
    stream._walk = cast("format_adapter._DataWalk", None)
    stream._window = cast("format_adapter._DecodedWindow", window)
    ReadOnlyIOStream.__init__(stream)
    with pytest.raises(OSError, match="hand-back failed"):
        stream.close()
    assert stream.closed
    assert window.closed
    with pytest.raises(ValueError):
        stream.read(1)


def test_a_program_stream_whose_terminate_raises_is_closed_and_the_program_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review K1: a Ctrl-C while close() waits for the program to exit must not leave
    a closed stream over a running program, as no later close() would stop it."""
    import subprocess
    import sys

    from archivey.internal.external import cli

    class _Stream(cli.ProcessOutputStream):
        def _raise_for_returncode(self, rc: int) -> None:
            return None

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        stream = _Stream(cast("BinaryIO", proc.stdout), proc)

        def interrupted(p: subprocess.Popen[bytes] | None) -> bool:
            raise KeyboardInterrupt

        monkeypatch.setattr(cli, "terminate_process", interrupted)
        with pytest.raises(KeyboardInterrupt):
            stream.close()
        assert stream.closed
        # Raises TimeoutExpired if close() left the program running (it sleeps 60 s).
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


class _FailsOnceMidway(io.BytesIO):
    """A full-count inner whose first read from ``at`` on, before the end, fails
    once and takes no bytes: a transient error, gone on the next call, the way an
    interrupted read is. Not while ``armed`` is off."""

    # ``None`` for a stall: the call returns ``None`` instead.
    error: OSError | None = OSError("transient")

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data)
        self.failed = False
        self.armed = True
        self._at = at

    def _stalls(self) -> bool:
        """Whether this call stalls. One that fails raises here."""
        if self.armed and not self.failed and self._at <= self.tell() < len(DATA):
            self.failed = True
            if self.error is None:
                return True
            raise self.error
        return False

    def read(self, n: int | None = -1, /) -> Any:
        if n != 0 and self._stalls():
            return None
        return super().read(n)

    def readinto(self, b: WriteableBuffer, /) -> Any:
        return None if self._stalls() else super().readinto(b)


class _ShortFailsOnceMidway(_FailsOnceMidway):
    """:class:`_FailsOnceMidway` whose bounded reads return at most 64 bytes, as a
    pipe's do: a wrapper that gathers several inner reads into one of its own reads
    then holds bytes when the failure comes."""

    def read(self, n: int | None = -1, /) -> bytes:
        if n is not None and n > 64:
            n = 64
        return super().read(n)

    def readinto(self, b: WriteableBuffer, /) -> int:
        with memoryview(b) as view, view.cast("B") as flat, flat[:64] as head:
            return super().readinto(head)


# (prefix, at): the bytes read before ``readall()``, and where the inner fails. A
# prefix leaves a buffering stream holding bytes and puts the inner at the failure.
_RETRY_CASES = [(0, 1), (0, 100), (0, len(DATA) // 2), (0, 900), (5, 0), (100, 0)]


class _Unseekable(io.RawIOBase):
    """``inner`` that says it cannot seek, so a source over it replays a peek."""

    def __init__(self, inner: BinaryIO) -> None:
        super().__init__()
        self._inner = inner

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1, /) -> bytes:
        return self._inner.read(n)

    def readinto(self, b: WriteableBuffer, /) -> int:
        return self._inner.readinto(b)

    def seekable(self) -> bool:
        return False


def _blocks_over(inner: BinaryIO) -> io.IOBase:
    def read_block(index: int) -> bytes:
        inner.seek(index * 64)
        block = b""
        while len(block) < 64 and (part := inner.read(64 - len(block))):
            block += part
        return block

    return BlockStream(len(DATA), 64, read_block)


def _replaying_source(inner: BinaryIO) -> io.IOBase:

    source = ArchiveSource.for_stream(cast("BinaryIO", _Unseekable(inner)))
    # Detection's peek, which the next reads replay. Not a read of the test's.
    armed = getattr(inner, "armed", False)
    if armed:
        cast("_FailsOnceMidway", inner).armed = False
    source.peek(10)
    if armed:
        cast("_FailsOnceMidway", inner).armed = True
    return source


def _draining_source(inner: BinaryIO) -> io.IOBase:

    return ArchiveSource.for_stream(cast("BinaryIO", _Unseekable(inner)))


class _Unsized(_Unseekable):
    """``inner``, seekable, with no length a source can take as a fact."""

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        return self._inner.seek(offset, whence)

    def tell(self) -> int:
        return self._inner.tell()


def _draining_seekable_source(inner: BinaryIO) -> io.IOBase:

    return ArchiveSource.for_stream(cast("BinaryIO", _Unsized(inner)))


class _RoomyBudget:
    """A nest budget with room left, so a read to the end goes in drawn steps."""

    def _check_bytes_left(self) -> None:
        pass

    def _bytes_room(self) -> int:
        return 1 << 20

    def _draw_bytes(self, n: int) -> None:
        pass

    def _read_cap(self, n: int) -> int:
        return n

    def _step(self) -> int:
        return 1 << 16


def _budget_draws(inner: BinaryIO) -> io.IOBase:
    from archivey.internal.streams.counting import BudgetDrawStream

    return BudgetDrawStream(inner, cast("NestDraws", _RoomyBudget()))


class _SteppedBudget(_RoomyBudget):
    """One whose reads go in short steps."""

    def _step(self) -> int:
        return 64


def _budget_draws_unsized(inner: BinaryIO) -> io.IOBase:
    """Over a stream whose end is not known, so a forward seek reads the gap."""
    from archivey.internal.streams.counting import BudgetDrawStream

    unsized = cast("BinaryIO", _Unsized(inner))
    return BudgetDrawStream(unsized, cast("NestDraws", _SteppedBudget()))


def _decoded_window(inner: BinaryIO) -> io.IOBase:
    from archivey.internal.format_adapter import _Decoded, _DecodedWindow

    return _DecodedWindow(_Decoded(inner, False, 0, None, "member"))


def _span_window(inner: BinaryIO) -> io.IOBase:
    from types import SimpleNamespace

    from archivey.formats import ForwardStream
    from archivey.internal.format_adapter import _Span, _SpanWindow

    forward = ForwardStream(inner.read, lambda _at, _n: None)
    span = cast("_Span", SimpleNamespace(offset=0, length=len(DATA)))
    return _SpanWindow(forward, span, "archive")


def _walk_buffer(inner: BinaryIO) -> io.IOBase:
    """The buffer of a walk over an uncompressed file."""
    return ReadAheadStream(
        SharedView(
            cast("BinaryIO", _draining_seekable_source(inner)), lock=threading.Lock()
        ),
        16,
        rewind_oversize=True,
        holds_errors=False,
    )


def _pipe_walk_buffer(inner: BinaryIO) -> io.IOBase:
    """The buffer of a walk over an uncompressed archive on a pipe."""

    source = ArchiveSource.for_stream(cast("BinaryIO", _Unseekable(inner)))
    return ReadAheadStream(
        cast("BinaryIO", source.arrived_view()),
        16,
        fill_arrived=True,
        holds_errors=False,
    )


# The builds that read a pipe themselves, through an ``ArchiveSource``.
_OVER_A_PIPE: tuple[Factory, ...] = (
    _replaying_source,
    _draining_source,
    _pipe_walk_buffer,
)

# Builds the readall rows add to the matrix's: each reaches a read-to-the-end loop
# that the matrix's own build of the class does not.
_RETRY_ONLY: dict[str, Factory] = {
    "BlockStream-over-inner": _blocks_over,
    "ArchiveSource-replay": _replaying_source,
    "ArchiveSource-drain": _draining_source,
    "ArchiveSource-seekable-drain": _draining_seekable_source,
    "BudgetDrawStream": _budget_draws,
    "BudgetDrawStream-unsized": _budget_draws_unsized,
    "ReadAheadStream-walk": _walk_buffer,
    "ReadAheadStream-pipe-walk": _pipe_walk_buffer,
    "_DecodedWindow": _decoded_window,
    "_SpanWindow": _span_window,
    "_UnconfirmedZipCryptoStream-confirm": lambda inner: _UnconfirmedZipCryptoStream(
        inner, payload_complete=lambda: True, confirmed_after=100
    ),
}


def _retry_params() -> list[ParameterSet]:
    return _params(skip=_NO_INNER) + [
        pytest.param(None, factory, id=name)
        for name, factory in sorted(_RETRY_ONLY.items())
    ]


@pytest.mark.parametrize(("prefix", "at"), _RETRY_CASES)
@pytest.mark.parametrize(("cls", "factory"), _retry_params())
def test_a_readall_that_raised_loses_no_bytes(
    cls: type, factory: Factory, prefix: int, at: int
) -> None:
    """A ``readall()`` that raises returns nothing, so the bytes its earlier reads
    took must still be there: the next ``readall()`` raises, or returns every byte a
    clean read to the end returns. The failing inner read takes no bytes itself, so
    only a stream that drops what it already took fails this."""
    _check_readall_retry(factory, _FailsOnceMidway(DATA, at), prefix)


@pytest.mark.parametrize(("prefix", "at"), _RETRY_CASES)
@pytest.mark.parametrize(("cls", "factory"), _retry_params())
def test_a_readall_over_short_reads_that_raised_loses_no_bytes(
    cls: type, factory: Factory, prefix: int, at: int
) -> None:
    """The same over an inner whose bounded reads come back short, so a stream that
    gathers inner reads holds some when the failure comes."""
    _check_readall_retry(factory, _ShortFailsOnceMidway(DATA, at), prefix)


def _aes(inner: BinaryIO) -> io.IOBase:
    # Any bytes decrypt: CBC checks nothing.
    return AesDecryptStream(inner, AesParams(key=bytes(16), iv=bytes(16)))


def _member_ratio_check(inner: BinaryIO) -> io.IOBase:
    check = MemberRatioCheck(
        limits=DecoderLimits(),
        member=ArchiveMember(name="m", type=MemberType.FILE, size=len(DATA)),
        tally_key=0,
        member_name="m",
        tally=ReadRatioTally(),
        static_size=None,
        consumed=None,
    )
    check.attach(inner)
    # Not a stream itself; the member stream over it makes the same calls.
    return cast("io.IOBase", check)


def _zlib_adler_check(inner: BinaryIO) -> io.IOBase:
    # The trailer matches, so only bytes summed at the wrong offsets ask for the views,
    # and there are none.
    return _ZlibAdlerCheckStream(
        cast("Any", inner), views=cast("Any", None), trailer=zlib.adler32(DATA)
    )


# An inner of this kind that the class never meets.
_RETRY_INNER_NOT_MET: dict[tuple[type, str], str] = {
    (ZipCryptoDecryptStream, "seek-moves"): (
        "it reads a view of the archive, whose seek moves nothing before the next read"
    ),
    (_ZlibAdlerCheckStream, "forward-only"): "rapidgzip's stream seeks",
}


def _every_failure_params() -> list[ParameterSet]:
    return [
        *_retry_params(),
        pytest.param(None, _aes, id="AesDecryptStream", marks=requires("cryptography")),
        pytest.param(None, _member_ratio_check, id="MemberRatioCheck"),
        pytest.param(
            _ZlibAdlerCheckStream, _zlib_adler_check, id="_ZlibAdlerCheckStream"
        ),
    ]


@pytest.mark.parametrize("mode", ["seekable", "seek-moves", "forward-only"])
@pytest.mark.parametrize(("cls", "factory"), _every_failure_params())
def test_every_failed_read_or_seek_can_be_retried(
    cls: type, factory: Factory, mode: str
) -> None:
    """The inner fails once at each of its reads and seeks in turn: the call after the
    failure returns the bytes from ``tell()``, or raises, and never other bytes."""
    if (cls, mode) in _RETRY_INNER_NOT_MET:
        pytest.skip(_RETRY_INNER_NOT_MET[cls, mode])
    seekable = mode != "forward-only"

    def inner(wrap: Callable[[bytes], BinaryIO]) -> BinaryIO:
        return cast("BinaryIO", factory(wrap(DATA)))

    probe = FailsOnceAtCall(DATA, 0, seekable=seekable, seek_moves=False)
    try:
        stream = factory(probe)
        stream.read(1)
    except (ValueError, io.UnsupportedOperation):
        pytest.skip("cannot read this inner")
    can_seek = not isinstance(stream, io.IOBase) or stream.seekable()
    stream.close()
    if seekable and not can_seek:
        pytest.skip("cannot seek over any inner")
    assert check_every_failure_can_be_retried(
        inner,
        seekable=seekable,
        seek_moves=mode == "seek-moves",
        # Every other stream reads a source that turns a stall into a raise.
        stalls=not seekable and factory in _OVER_A_PIPE,
    )


def test_a_failed_seek_that_moved_does_not_fail_the_folder_checksum() -> None:
    """The folder hash is told nothing of where a failed seek left the decoder. Bytes
    hashed on from the old offset would end at the folder's size with a wrong CRC."""
    data = bytes(range(256)) * 40
    inner = FailsOnceAtCall(data, 0, seekable=True, seek_moves=True)
    wrong: list[int] = []

    def mismatch(crc: int, _tail: bool | None) -> None:
        wrong.append(crc)

    stream = _FolderChecks(
        inner,
        size=len(data),
        folder_crc=zlib.crc32(data),
        anchors=(),
        on_folder_match=lambda: None,
        on_folder_mismatch=mismatch,
        on_key_proved=lambda: None,
    )
    assert stream.read(1000) == data[:1000]
    inner.fail_at_call(1)
    with pytest.raises(OSError, match="failed once"):
        stream.seek(0)
    at = stream.tell()
    assert at == 500  # the inner moved half way
    # Up to where the old offset would reach the folder's size.
    assert stream.read(len(data) - 1000) == data[at : at + len(data) - 1000]
    assert not wrong


def _check_readall_retry(
    factory: Factory, inner: _FailsOnceMidway, prefix: int
) -> None:
    """Read ``prefix`` bytes, then ``readall()``; on a raise, ``readall()`` again.
    The prefix moves the inner up to the failure and leaves a buffering stream
    holding bytes, so the read to the end meets the failure."""
    if factory in _OVER_A_PIPE:
        inner.error = None  # a pipe that raised is not read on, one that stalled is
    clean = factory(io.BytesIO(DATA))
    try:
        expected = b"".join(iter(lambda: clean.read(64), b""))
    finally:
        clean.close()
    stream = factory(cast("BinaryIO", inner))
    try:
        inner.armed = False
        head = b""
        while len(head) < prefix:
            part = stream.read(min(64, prefix - len(head)))
            if not part:
                break
            head += part
        assert head == expected[: len(head)]
        inner.armed = True
        try:
            first = stream.readall()
        except Exception:  # noqa: BLE001 - any error: the bytes must not be lost
            first = None
        if first is not None:
            assert head + first == expected
            return
        try:
            again = stream.readall()
        except Exception:  # noqa: BLE001 - raising again keeps the rule
            return
        assert head + again == expected
    finally:
        stream.close()
    if len(expected) > prefix:
        assert inner.failed, "the read to the end never met the failure"


class _FailsOnceAtEnd(io.BytesIO):
    """An inner whose first read at its end fails once, taking nothing."""

    failed = False

    def read(self, n: int | None = -1, /) -> bytes:
        if n != 0 and not self.failed and self.tell() == len(self.getbuffer()):
            self.failed = True
            raise OSError("transient")
        return super().read(n)


@pytest.mark.parametrize("size", [64, -1], ids=["sized", "read_all"])
@pytest.mark.parametrize(("cls", "factory"), _params(skip=_NO_INNER))
def test_a_read_that_met_a_failing_end_loses_no_bytes(
    cls: type, factory: Factory, size: int
) -> None:
    """A stream that reads on at its inner's end (an end probe, a check that more
    data follows) and meets an error there keeps the bytes the call took: the retry
    raises again, or returns them."""
    clean = factory(io.BytesIO(DATA))
    try:
        expected = b"".join(iter(lambda: clean.read(64), b""))
    finally:
        clean.close()
    inner = _FailsOnceAtEnd(DATA)
    stream = factory(cast("BinaryIO", inner))
    got = b""
    try:
        for _ in range(len(DATA) + 4):
            try:
                part = stream.read(size)
            except OSError:
                try:
                    part = stream.read(size)
                except OSError:
                    return
            if not part:
                break
            got += part
    finally:
        stream.close()
    assert got == expected


def test_a_sized_respawn_readall_whose_end_probe_raised_loses_no_bytes() -> None:
    """The one-byte probe past a known size is part of the read to the end, so its
    failure keeps the bytes before it for the retry."""
    stream = RespawnStream(
        lambda: io.BytesIO(DATA), _FailsOnceAtEnd(DATA), size=len(DATA), what="member"
    )
    with pytest.raises(OSError, match="transient"):
        stream.readall()
    assert stream.tell() == 0
    assert stream.readall() == DATA


class _ShortFailsOnceAtEnd(_FailsOnceAtEnd):
    """:class:`_FailsOnceAtEnd` whose reads return at most 100 bytes."""

    def read(self, n: int | None = -1, /) -> bytes:
        if n is not None and n > 100:
            n = 100
        return super().read(n)


def test_a_sized_respawn_readall_over_short_reads_whose_end_probe_raised_loses_no_bytes() -> (
    None
):
    """Codex C1: a producer that returns short chunks reads the member in several
    reads before the end probe; the probe's failure keeps every one of them."""
    stream = RespawnStream(
        lambda: io.BytesIO(DATA),
        _ShortFailsOnceAtEnd(DATA),
        size=len(DATA),
        what="member",
    )
    with pytest.raises(OSError, match="transient"):
        stream.readall()
    assert stream.tell() == 0
    assert stream.readall() == DATA


def test_a_program_stream_raises_its_exit_status_again_on_a_retry() -> None:
    """A read at the end that raised the program's exit status raises it again: a
    retry must not take the end for a clean one after the bytes were dropped."""
    import subprocess
    import sys

    from archivey.internal.external import cli

    class _Stream(cli.ProcessOutputStream):
        def _raise_for_returncode(self, rc: int) -> None:
            if rc:
                raise OSError(f"exit {rc}")

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(bytes(range(256)) * 4); sys.exit(3)",
        ],
        stdout=subprocess.PIPE,
    )
    assert proc.stdout is not None
    stream = _Stream(cast("BinaryIO", proc.stdout), proc)
    try:
        with pytest.raises(OSError, match="exit 3"):
            stream.readall()
        with pytest.raises(OSError, match="exit 3") as again:
            stream.readall()
        with pytest.raises(OSError, match="exit 3") as third:
            stream.readall()
        # A fresh copy each time: raising the kept instance again would add each
        # retry's frames to its traceback and keep them alive.
        assert third.value is not again.value
    finally:
        try:
            stream.close()
        except OSError:
            pass


class _FailsOnceFrom(io.BytesIO):
    """An inner whose first read from offset ``at`` on raises ``error`` once, taking
    nothing, or returns ``None`` (a stall) when that is ``None``."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data)
        self.failed = False
        self.error: OSError | None = OSError("transient")
        self._at = at

    def read(self, n: int | None = -1, /) -> Any:
        if n != 0 and not self.failed and self.tell() >= self._at:
            self.failed = True
            if self.error is None:
                return None
            raise self.error
        return super().read(n)

    def readinto(self, b: WriteableBuffer, /) -> Any:
        if not self.failed and self.tell() >= self._at:
            self.failed = True
            if self.error is None:
                return None
            raise self.error
        return super().readinto(b)


@pytest.mark.parametrize("wrap", [_Unseekable, _Unsized], ids=["pipe", "seekable"])
def test_a_source_drain_that_raised_gives_its_chunks_back(
    wrap: Callable[[BinaryIO], io.RawIOBase],
) -> None:
    """A source of unknown length reads to its end in steps; when a later step
    raises, the earlier ones are given back, so the retry returns every byte. A pipe
    is read on only after a stall."""

    data = bytes(range(256)) * 1024
    inner = _FailsOnceFrom(data, at=len(data) - 1000)
    if wrap is _Unseekable:
        inner.error = None
    source = ArchiveSource.for_stream(cast("BinaryIO", wrap(cast("BinaryIO", inner))))
    with pytest.raises(OSError, match="transient|returned no data"):
        source.read()
    assert inner.failed
    assert source.read() == data


class _MovesThenFails(io.BytesIO):
    """A seekable inner whose first read past ``at`` moves half way, then raises
    ``KeyboardInterrupt``; it counts its seeks."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data)
        self._at = at
        self.failed = False
        self.seeks = 0

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self.seeks += 1
        return super().seek(offset, whence)

    def read(self, n: int | None = -1, /) -> bytes:
        if not self.failed and n and n > 0 and self.tell() + n > self._at:
            self.failed = True
            super().read(n // 2)
            raise KeyboardInterrupt
        return super().read(n)


def test_an_interrupted_seekable_source_read_seeks_back_only_on_the_next_read() -> None:
    """An interrupt reaches the caller with no I/O on the way: the source is sent
    back to the read's start only when the next read relies on it."""

    data = bytes(range(256)) * 64
    inner = _MovesThenFails(data, at=5000)
    source = ArchiveSource.for_stream(cast("BinaryIO", inner))
    assert source.read(4096) == data[:4096]
    seeks = inner.seeks
    with pytest.raises(KeyboardInterrupt):
        source.read(4096)
    assert inner.failed
    assert inner.seeks == seeks
    assert source.read(4096) == data[4096:8192]


class _ShortPipe(io.RawIOBase):
    """A non-blocking pipe whose reads return at most ``chunk`` bytes, and whose
    first two reads from ``at`` on find nothing ready (``None``): a stall, after
    which the caller reads again. Two, so a buffer over it that asks once more after
    a ``None`` meets one too."""

    def __init__(self, data: bytes, *, chunk: int, at: int) -> None:
        super().__init__()
        self._inner = io.BytesIO(data)
        self._chunk = chunk
        self._at = at
        self._stalls = 2
        self.failed = False

    def readable(self) -> bool:
        return True

    def readinto(self, b: WriteableBuffer, /) -> int | None:  # type: ignore[override]
        if self._stalls and self._inner.tell() >= self._at:
            self._stalls -= 1
            self.failed = True
            return None
        # Every view released here: PyPy frees an unreleased one late, and the
        # bytearray ``RawIOBase.read`` passes is resized after this returns.
        with memoryview(b) as view, view.cast("B") as flat:
            data = self._inner.read(min(len(flat), self._chunk))
            flat[: len(data)] = data
        return len(data)


@pytest.mark.parametrize(
    ("size", "buffered"),
    [(1 << 20, False), (-1, False), (1 << 20, True)],
    ids=["sized", "drain", "buffered-readinto"],
)
def test_a_pipe_source_read_retried_after_a_stall_has_no_hole(
    size: int, buffered: bool
) -> None:
    """Review K1, K4: a full-count read over short pipe reads that stalls after
    taking some chunks gives them back, so reads retried after it return every byte.
    A buffered pipe is read by ``readinto``, which re-asks in its own loop."""

    data = bytes(range(256)) * (12 << 10)  # 3 MiB
    pipe = _ShortPipe(data, chunk=5_000, at=(5 << 19) + 7)  # 2.5 MiB + 7
    inner: io.IOBase = io.BufferedReader(pipe, 1 << 16) if buffered else pipe
    source = ArchiveSource.for_stream(cast("BinaryIO", inner))
    got = b""
    while True:
        try:
            if buffered:
                buf = bytearray(size)
                part = bytes(buf[: source.readinto(buf)])
            else:
                part = source.read(size)
        except BlockingIOError:
            continue
        if not part:
            break
        got += part
    assert pipe.failed
    assert got == data


def test_bytes_a_failed_pipe_read_gives_back_are_reported() -> None:
    """Review K2: bytes a failed read took from a pipe and put back for the retry
    count toward ``on_source_read`` once, as a peek's do."""

    data = bytes(range(256)) * 4096  # 1 MiB
    pipe = _ShortPipe(data, chunk=1 << 16, at=len(data) - 1000)
    source = ArchiveSource.for_stream(cast("BinaryIO", pipe))
    seen: list[int] = []
    source.report_reads(lambda p: seen.append(p.bytes_read))
    with pytest.raises(BlockingIOError):
        source.read()
    with pytest.raises(BlockingIOError):  # the second stalled read
        source.read()
    assert source.read() == data
    assert seen
    assert seen[-1] == len(data)


def test_a_7z_read_ahead_keeps_its_head_when_the_rest_raises() -> None:
    """A 7z pass puts a member's first bytes back in front of the rest with these two
    streams. A bounded read past the head takes the head only once the read of the rest
    returns, so a retry still starts with the head."""

    class _FailsFirst(io.BytesIO):
        failed = False

        def read(self, n: int | None = -1, /) -> bytes:
            if not self.failed:
                self.failed = True
                raise OSError("transient")
            return super().read(n)

        read1 = read

    stream = FullCountStream(PrefixedStream(b"HEAD", _FailsFirst(DATA)))
    with pytest.raises(OSError, match="transient"):
        stream.read(10)
    assert stream.read(10) == b"HEAD" + DATA[:6]


class _ChunkyFailsOnceFrom(_FailsOnceFrom):
    """:class:`_FailsOnceFrom` returning at most 100 bytes a read."""

    def read(self, n: int | None = -1, /) -> bytes:
        if n is None or n < 0 or n > 100:
            n = 100
        return super().read(n)


@pytest.mark.parametrize("window", ["span", "decoded"])
def test_a_window_serves_no_kept_bytes_once_its_walk_moved_on(window: str) -> None:
    """A failed read to the end keeps its bytes for the retry, but only while the
    walk is at the member: once it moves on, a read raises, kept bytes or not."""
    from types import SimpleNamespace

    from archivey.exceptions import ArchiveyUsageError
    from archivey.formats import ForwardStream
    from archivey.internal.format_adapter import (
        _Decoded,
        _DecodedWindow,
        _Span,
        _SpanWindow,
    )

    inner = _ChunkyFailsOnceFrom(DATA + b"next", at=300)
    stream: io.IOBase
    if window == "span":
        forward = ForwardStream(inner.read, lambda _at, _n: None)
        span = cast("_Span", SimpleNamespace(offset=0, length=len(DATA)))
        stream = _SpanWindow(forward, span, "archive")
    else:
        decoded = _Decoded(cast("BinaryIO", inner), False, 0, None, "member")
        stream = _DecodedWindow(decoded)
    with pytest.raises(OSError, match="transient"):
        stream.read()
    assert inner.failed
    if window == "span":
        forward.read(len(DATA) - 300 + 4)
    else:
        decoded.finish()
    with pytest.raises(ArchiveyUsageError, match="moved on"):
        stream.read(10)


def _zipcrypto_kept() -> _UnconfirmedZipCryptoStream:
    """A ZipCrypto confirm stream holding the 100 bytes before the confirm point: a
    read that crossed it raised further on."""
    inner = _FailsOnceFrom(DATA, at=100)
    stream = _UnconfirmedZipCryptoStream(
        cast("BinaryIO", inner), payload_complete=lambda: True, confirmed_after=100
    )
    with pytest.raises(OSError, match="transient"):
        stream.read(300)
    assert inner.failed
    return stream


def test_a_zipcrypto_stream_counts_its_kept_bytes_from_the_caller_s_position() -> None:
    """``tell``, a relative ``seek`` and ``readinto`` after a failed read count from
    the caller's position, not past the kept bytes."""
    stream = _zipcrypto_kept()
    assert stream.tell() == 0
    assert stream.seek(10, io.SEEK_CUR) == 10
    buf = bytearray(50)
    assert stream.readinto(buf) == 50
    assert bytes(buf) == DATA[10:60]
    assert stream.tell() == 60
    assert stream.read(300) == DATA[60:360]


def test_a_zipcrypto_stream_reads_none_after_a_failed_read() -> None:
    """``read(None)`` with kept bytes reads to the end, as ``read(-1)`` does."""
    stream = _zipcrypto_kept()
    assert stream.read(None) == DATA


class _ChunkyFailsFrom(io.BytesIO):
    """Returns at most 100 bytes a read; every read from ``at`` on raises
    ``OSError("bad block")``, after a first one that raises ``OSError("transient")``."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data)
        self._at = at
        self.failed = False

    def read(self, n: int | None = -1, /) -> bytes:
        if self.tell() >= self._at:
            if not self.failed:
                self.failed = True
                raise OSError("transient")
            raise OSError("bad block")
        if n is None or n < 0 or n > 100:
            n = 100
        return super().read(min(n, self._at - self.tell()))


@pytest.mark.parametrize("window", ["span", "decoded"])
def test_a_sized_read_after_a_failed_read_to_the_end_returns_the_kept_bytes(
    window: str,
) -> None:
    """After a read to the end raised, a sized read longer than the kept bytes
    returns them, as a sized read before an error does, and the next read raises:
    a copy loop gets every byte before the damage either way."""
    from types import SimpleNamespace

    from archivey.formats import ForwardStream
    from archivey.internal.format_adapter import (
        _Decoded,
        _DecodedWindow,
        _Span,
        _SpanWindow,
    )

    inner = _ChunkyFailsFrom(DATA, at=300)
    stream: io.IOBase
    if window == "span":
        forward = ForwardStream(inner.read, lambda _at, _n: None)
        span = cast("_Span", SimpleNamespace(offset=0, length=len(DATA)))
        stream = _SpanWindow(forward, span, "archive")
    else:
        stream = _DecodedWindow(
            _Decoded(cast("BinaryIO", inner), False, 0, None, "member")
        )
    with pytest.raises(OSError, match="transient"):
        stream.read()
    assert stream.read(512) == DATA[:300]
    assert stream.tell() == 300
    with pytest.raises(OSError, match="bad block"):
        stream.read(512)


class _ChunkyFailsTwiceFrom(io.BytesIO):
    """Returns at most 100 bytes a read; the first two reads from ``at`` on raise
    ``OSError("transient")``, and later ones read on."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data)
        self._at = at
        self.failures = 0

    def read(self, n: int | None = -1, /) -> bytes:
        if self.tell() >= self._at and self.failures < 2:
            self.failures += 1
            raise OSError("transient")
        if n is None or n < 0 or n > 100:
            n = 100
        return super().read(n)


@pytest.mark.parametrize("window", ["span", "decoded"])
def test_the_read_after_kept_bytes_were_returned_raises_the_held_error(
    window: str,
) -> None:
    """A sized read that returned kept bytes in place of an error holds the error
    for the next read, sized too; that read does not read on past it."""
    from types import SimpleNamespace

    from archivey.formats import ForwardStream
    from archivey.internal.format_adapter import (
        _Decoded,
        _DecodedWindow,
        _Span,
        _SpanWindow,
    )

    inner = _ChunkyFailsTwiceFrom(DATA, at=300)
    stream: io.IOBase
    if window == "span":
        forward = ForwardStream(inner.read, lambda _at, _n: None)
        span = cast("_Span", SimpleNamespace(offset=0, length=len(DATA)))
        stream = _SpanWindow(forward, span, "archive")
    else:
        stream = _DecodedWindow(
            _Decoded(cast("BinaryIO", inner), False, 0, None, "member")
        )
    with pytest.raises(OSError, match="transient"):
        stream.read()
    assert stream.read(512) == DATA[:300]
    with pytest.raises(OSError, match="transient"):
        stream.read(10)
    assert stream.read() == DATA[300:]


@pytest.mark.parametrize(
    ("offset", "whence", "target"),
    [
        (-100, io.SEEK_END, 64 * 256 - 100),
        (10, io.SEEK_CUR, 4106),
        (50, io.SEEK_SET, 50),
    ],
    ids=["end", "cur", "set"],
)
def test_a_seek_after_an_interrupted_read_seeks_once(
    offset: int, whence: int, target: int
) -> None:
    """A seek after a read that raised makes one seek of the reader: a relative one
    counts from the caller's position, with no seek back first."""

    data = bytes(range(256)) * 64
    inner = _MovesThenFails(data, at=5000)
    source = ArchiveSource.for_stream(cast("BinaryIO", inner))
    assert source.read(4096) == data[:4096]
    with pytest.raises(KeyboardInterrupt):
        source.read(4096)
    seeks = inner.seeks
    assert source.seek(offset, whence) == target
    assert inner.seeks == seeks + 1
    assert source.read(10) == data[target : target + 10]


def test_a_pipe_walk_buffer_gives_back_the_short_reads_before_a_failure() -> None:
    """A sized read of the walk's buffer may take several arrived pieces from a pipe.
    When a later one raises, the read raises at once and the retry returns them all."""
    inner = _ShortFailsOnceMidway(DATA, at=300)
    inner.error = None
    stream = _pipe_walk_buffer(inner)
    assert stream.read(10) == DATA[:10]
    with pytest.raises(OSError, match="returned no data"):
        stream.read(500)
    assert stream.read(500) == DATA[10:510]
    assert stream.read() == DATA[510:]


def test_a_held_error_keeps_no_returned_bytes_alive() -> None:
    """The error a sized read holds in place of raising pins nothing it returned:
    once the caller drops the bytes they are freed, with no cyclic GC, while the
    error waits and after it was raised."""
    import gc
    import tracemalloc

    from archivey.internal.streams.streamtools.kept import read_keeping

    def fails(_n: int) -> bytes:
        raise OSError("below")

    size = 8 << 20
    kept = KeptBytes()
    # Before the collector is touched: where tracemalloc is missing (PyPy), the
    # conftest stand-in skips the test here, with the collector still enabled.
    tracemalloc.is_tracing()
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        tracemalloc.start()
        try:
            kept.data = bytes(size)
            got = read_keeping(kept, 2 * size, fails, 4096)
            assert len(got) == size
            del got
            assert tracemalloc.get_traced_memory()[0] < size // 2
            with pytest.raises(OSError, match="below"):
                read_keeping(kept, 10, fails, 4096)
            assert tracemalloc.get_traced_memory()[0] < size // 2
        finally:
            tracemalloc.stop()
    finally:
        if was_enabled:
            gc.enable()


def test_a_relative_seek_keeps_the_caller_stream_s_own_rules() -> None:
    """A relative seek goes to the caller's stream as it is: ``BytesIO`` clamps a
    seek before the start to 0, and so does the source over it, after a failed read
    too."""

    source = ArchiveSource.for_stream(io.BytesIO(b"abc"))
    assert source.seek(-1, io.SEEK_CUR) == 0
    assert source.read(1) == b"a"

    data = bytes(range(256)) * 64
    inner = _MovesThenFails(data, at=5000)
    source = ArchiveSource.for_stream(cast("BinaryIO", inner))
    assert source.read(4096) == data[:4096]
    with pytest.raises(KeyboardInterrupt):
        source.read(4096)
    assert source.seek(-5000, io.SEEK_CUR) == 0
    assert source.read(10) == data[:10]


@pytest.mark.parametrize("n", [10, -1], ids=["sized", "to-end"])
def test_an_exact_read_that_raised_keeps_the_chunks_it_took(n: int) -> None:
    """``read_exact_keeping`` over short reads: the retry returns the whole count, never
    the kept chunks alone, and a short result is the end."""

    class _Chunks:
        def __init__(self, *steps: bytes | OSError) -> None:
            self._steps = list(steps)

        def read(self, n: int = -1, /) -> bytes:
            step = self._steps.pop(0) if self._steps else b""
            if isinstance(step, OSError):
                raise step
            return step

    kept = KeptBytes()
    source = _Chunks(b"abcd", b"ef", OSError("one"), OSError("two"), b"ghij", b"kl")
    if n < 0:
        # A read to the end is one read below, so only the retry gathers.
        assert read_exact_keeping(kept, source, 6) == b"abcdef"
        kept.data = b"abcdef"
    for message in ("one", "two"):
        with pytest.raises(OSError, match=message):
            read_exact_keeping(kept, source, n)
        assert kept.data == b"abcdef"
    if n > 0:
        assert read_exact_keeping(kept, source, n) == b"abcdefghij"
        assert read_exact_keeping(kept, source, n) == b"kl"
    else:
        assert read_exact_keeping(kept, source, n) == b"abcdefghijkl"
    assert read_exact_keeping(kept, source, n) == b""


class _Steps(io.RawIOBase):
    """A raw stream that gives ``steps`` one a read, raising those that are errors."""

    def __init__(self, *steps: bytes | BaseException) -> None:
        self._steps = list(steps)
        self._pos = 0

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def readinto(self, buffer: Any) -> int:
        step = self._steps.pop(0) if self._steps else b""
        if isinstance(step, BaseException):
            raise step
        assert len(step) <= len(buffer)
        buffer[: len(step)] = step
        self._pos += len(step)
        return len(step)


@pytest.mark.parametrize("n", [10, -1], ids=["sized", "to-end"])
@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
def test_a_full_count_read_that_raised_loses_nothing_it_took(
    n: int, error: type[BaseException]
) -> None:
    """The bytes of the short reads before the error are the next read's first, and
    ``tell()`` is not past them. Fails when the loop drops what it gathered."""
    inner = _Steps(b"abc", b"de", error("one"), error("two"), b"fgh", b"ij")
    stream = FullCountStream(cast("BinaryIO", inner))
    for message in ("one", "two"):
        with pytest.raises(error, match=message):
            stream.read(n)
        assert stream.tell() == 0
    assert stream.read(1) == b"a"
    assert stream.tell() == 1
    assert stream.read(n) == b"bcdefghij"
    assert stream.read(n) == b""


def test_a_full_count_read_drops_the_bytes_that_failed_a_check() -> None:
    for n in (10, -1):
        failed = StreamChecksumError("check")
        stream = FullCountStream(
            cast("BinaryIO", _Steps(b"abc", failed, failed)),
            drops=lambda exc: isinstance(exc, StreamChecksumError),
        )
        for size in (n, 1):
            with pytest.raises(StreamChecksumError):
                stream.read(size)
            # The caller received nothing.
            assert stream.tell() == 0


def test_a_full_count_read_returns_failed_bytes_when_told() -> None:
    """``drops`` decides over ``holds``, until ``return_failed_chunks()``."""

    def stream() -> FullCountStream:
        failed = StreamChecksumError("check")
        return FullCountStream(
            cast("BinaryIO", _Steps(b"abc", failed, failed)),
            holds=lambda exc: True,
            drops=lambda exc: isinstance(exc, StreamChecksumError),
        )

    with pytest.raises(StreamChecksumError):
        stream().read(10)
    told = stream()
    told.return_failed_chunks()
    assert told.read(10) == b"abc"
    assert told.tell() == 3
    with pytest.raises(StreamChecksumError):
        told.read(10)


def test_a_full_count_read_returns_the_bytes_before_an_error_that_waits() -> None:
    """An error ``holds`` picks comes on the next read, once. A read to the end raises
    it at once, and one it does not pick never waits."""

    def stream(*steps: bytes | BaseException) -> FullCountStream:
        return FullCountStream(
            cast("BinaryIO", _Steps(*steps)),
            holds=lambda exc: isinstance(exc, CorruptionError),
        )

    damage = CorruptionError("damage")
    sized = stream(b"abc", b"de", damage, b"x")
    assert sized.read(10) == b"abcde"
    assert sized.tell() == 5
    with pytest.raises(CorruptionError):
        sized.read(10)
    assert sized.read(10) == b"x"

    first = stream(damage, b"x")
    with pytest.raises(CorruptionError):
        first.read(10)
    assert first.read(10) == b"x"

    whole = stream(b"abc", damage)
    with pytest.raises(CorruptionError):
        whole.read()
    assert whole.read(10) == b"abc"

    other = stream(b"abc", OSError("source"), b"de")
    with pytest.raises(OSError, match="source"):
        other.read(10)
    assert other.read(10) == b"abcde"


def test_an_empty_read_leaves_the_error_that_waits_for_the_next_read() -> None:
    damage = CorruptionError("damage")
    stream = FullCountStream(
        cast("BinaryIO", _Steps(b"abc", damage, b"x")), holds=lambda exc: True
    )
    assert stream.read(10) == b"abc"
    assert stream.read(0) == b""
    assert stream.readinto(bytearray()) == 0
    with pytest.raises(CorruptionError):
        stream.read(10)


def _stall() -> Exception:
    return BlockingIOError("nothing ready")


def _callback_stop() -> Exception:
    error = RuntimeError("stop")
    mark_source_callback(error)
    return error


@pytest.mark.parametrize("make", [_stall, _callback_stop])
def test_a_stall_or_the_callers_stop_does_not_wait_behind_a_plugins_bytes(
    make: Callable[[], Exception],
) -> None:
    """The caller is told on the read where it happened, and the next read has every
    byte. ``_stall`` fails when ``_may_wait`` drops ``BlockingIOError``, and
    ``_callback_stop`` when it drops ``from_callers_source``."""
    error = make()
    stream = _full_count(_Steps(b"abc", error, b"de"))
    with pytest.raises(type(error)) as raised:
        stream.read(10)
    assert raised.value is error
    assert stream.read(10) == b"abcde"


class _TwoAtATime(io.BytesIO):
    """At most two bytes a read; raises ``fails``'s errors at offset 4."""

    def __init__(self, data: bytes, *fails: Exception) -> None:
        super().__init__(data)
        self._fails = list(fails)
        self.seek_moves_then_raises = False

    def read(self, n: int | None = -1, /) -> bytes:
        if self._fails and self.tell() == 4:
            raise self._fails.pop(0)
        return super().read(2 if n is None or n < 0 else min(n, 2))

    def seek(self, offset: int, whence: int = 0, /) -> int:
        position = super().seek(offset, whence)
        if self.seek_moves_then_raises:
            self.seek_moves_then_raises = False
            raise OSError("seek")
        return position


def test_a_seek_of_a_full_count_stream_counts_from_the_callers_position() -> None:
    def failed(**kwargs: Any) -> tuple[_TwoAtATime, FullCountStream]:
        inner = _TwoAtATime(b"abcdefgh", CorruptionError("damage"))
        return inner, FullCountStream(inner, **kwargs)

    # Bytes kept: a relative seek starts at tell(), and the kept bytes are dropped.
    for offset, whence in ((3, io.SEEK_CUR), (3, io.SEEK_SET), (-5, io.SEEK_END)):
        _, stream = failed()
        with pytest.raises(CorruptionError):
            stream.read(6)
        assert stream.tell() == 0
        assert stream.seek(offset, whence) == 3
        assert stream.read(3) == b"def"

    # An error held: the seek drops it.
    _, stream = failed(holds=lambda exc: True)
    assert stream.read(6) == b"abcd"
    assert stream.seek(-1, io.SEEK_CUR) == 3
    assert stream.read(3) == b"def"

    # A seek that raises keeps the bytes only when it did not move the inner stream.
    inner, stream = failed()
    with pytest.raises(CorruptionError):
        stream.read(6)
    with pytest.raises(ValueError, match="egative"):
        stream.seek(-1)
    assert stream.read(3) == b"abc"
    assert stream.tell() == 3
    inner.seek_moves_then_raises = True
    with pytest.raises(OSError, match="seek"):
        stream.seek(6)
    assert stream.tell() == 6
    assert stream.read(2) == b"gh"

    # The same for an error held: a seek that raised without moving keeps it, and one
    # that moved drops it.
    inner, stream = failed(holds=lambda exc: True)
    assert stream.read(6) == b"abcd"
    with pytest.raises(ValueError, match="egative"):
        stream.seek(-1)
    with pytest.raises(CorruptionError):
        stream.read(1)
    inner, stream = failed(holds=lambda exc: True)
    assert stream.read(6) == b"abcd"
    inner.seek_moves_then_raises = True
    with pytest.raises(OSError, match="seek"):
        stream.seek(6)
    assert stream.read(2) == b"gh"


def test_an_exact_read_keeping_refuses_an_over_long_read() -> None:
    source = io.BytesIO(b"abcdef")
    source.read = lambda n=-1, /: b"abcdef"  # type: ignore[method-assign]
    with pytest.raises(OverReadError):
        read_exact_keeping(KeptBytes(), source, 4)


@pytest.mark.parametrize("chunks", [[b"ab", b"cd"], [b"a", b"b"], [b"a", b"a"]])
def test_an_interrupt_on_the_append_keeps_a_chunk_equal_to_the_last(
    chunks: list[bytes],
) -> None:
    """A chunk a whole read took is kept when Ctrl-C lands before it is appended,
    also when it equals the chunk before it: CPython shares one object between equal
    one-byte ``bytes``, so identity cannot tell whether the chunk is in the list."""
    import inspect
    import sys

    from archivey.internal.streams.streamtools.kept import read_keeping

    if sys.implementation.name != "cpython":
        pytest.skip("the line trace needs CPython")
    source, first = inspect.getsourcelines(read_keeping)
    # The append of the read-to-the-end loop: the one after its ``break``.
    after_break = next(i for i, text in enumerate(source) if text.strip() == "break")
    assert "parts.append(part)" in source[after_break + 1]
    line = first + after_break + 1
    pending = list(chunks)
    reads = 0

    def read(_n: int) -> bytes:
        nonlocal reads
        reads += 1
        return pending.pop(0) if pending else b""

    def trace(frame, event, _arg):
        if frame.f_code is not read_keeping.__code__:
            return None
        if event == "line" and frame.f_lineno == line and reads == len(chunks):
            raise KeyboardInterrupt
        return trace

    kept = KeptBytes()
    sys.settrace(trace)
    try:
        with pytest.raises(KeyboardInterrupt):
            read_keeping(kept, -1, read, 8)
    finally:
        sys.settrace(None)
    assert kept.data == b"".join(chunks)


@pytest.mark.parametrize("exact", [False, True], ids=["keeping", "exact"])
@pytest.mark.parametrize("n", [3, 4, 9, -1])
@pytest.mark.parametrize("held", [b"", b"abc"], ids=["none-kept", "kept"])
def test_an_interrupt_on_any_line_of_a_keeping_read_loses_nothing(
    exact: bool, n: int, held: bytes
) -> None:
    """Ctrl-C on each line in turn: the reads after it return every byte, once. Fails
    when a line that has taken bytes, or cleared the kept ones, is before the ``try``."""
    import sys

    from archivey.internal.streams.streamtools.kept import read_keeping

    if sys.implementation.name != "cpython":
        pytest.skip("the line trace needs CPython")
    data = b"abcdefghijkl"
    file = read_keeping.__code__.co_filename

    def interrupted_at(line: int) -> bool:
        """Whether the read has a ``line``-th line, which is then interrupted."""
        source = _TwoAtATime(data[len(held) :])
        kept = KeptBytes()
        kept.data = held

        def read(size: int) -> bytes:
            if exact:
                return read_exact_keeping(kept, source, size)
            # Its bounded read below is full-count, so a short one is the end.
            return read_keeping(kept, size, lambda k: io.BytesIO.read(source, k), 5)

        ran = 0

        def trace(frame: Any, event: str, _arg: object) -> Any:
            nonlocal ran
            if frame.f_code.co_filename != file:
                return None
            if event == "line":
                ran += 1
                if ran == line:
                    raise KeyboardInterrupt
            return trace

        got = b""
        before = sys.gettrace()
        sys.settrace(trace)
        try:
            got = read(n)
        except KeyboardInterrupt:
            pass
        finally:
            sys.settrace(before)
        assert source.tell() + len(held) - len(kept.data) == len(got), line
        while part := read(n):
            got += part
        assert got == data, line
        return ran >= line

    line = 1
    while interrupted_at(line):
        line += 1
    assert line > 3


@pytest.mark.parametrize("exact", [False, True], ids=["keeping", "exact"])
@pytest.mark.parametrize("held", [b"", b"ab"], ids=["none-kept", "kept"])
def test_an_interrupt_while_an_error_is_held_back_loses_no_bytes_before_it(
    exact: bool, held: bytes
) -> None:
    """Ctrl-C on each line of a sized read that meets damage: the reads after it return
    the bytes before the damage, then its error. (``read_keeping`` holds an error only
    behind bytes already kept, so all four are.) Fails when the handler queues the
    error before the bytes are safe, or a queued error comes before kept bytes."""
    import sys

    from archivey.internal.streams.streamtools.kept import read_keeping

    if sys.implementation.name != "cpython":
        pytest.skip("the line trace needs CPython")
    file = read_keeping.__code__.co_filename

    class _Damaged(_TwoAtATime):
        """Raises at offset 4, every time."""

        def read(self, n: int | None = -1, /) -> bytes:
            if self.tell() == 4:
                raise CorruptionError("damage")
            return super().read(n)

    def interrupted_at(line: int) -> bool:
        source = _Damaged(b"abcdefgh")
        source.seek(len(held) if exact else 4)
        kept = KeptBytes()
        kept.data = held if exact else b"abcd"

        def read(size: int) -> bytes:
            if exact:
                return read_exact_keeping(kept, source, size, holds=lambda exc: True)
            return read_keeping(kept, size, source.read, 5)

        ran = 0

        def trace(frame: Any, event: str, _arg: object) -> Any:
            nonlocal ran
            if frame.f_code.co_filename != file:
                return None
            if event == "line":
                ran += 1
                if ran == line:
                    raise KeyboardInterrupt
            return trace

        got = b""
        before = sys.gettrace()
        sys.settrace(trace)
        try:
            got = read(6)
        except KeyboardInterrupt:
            pass
        finally:
            sys.settrace(before)
        assert source.tell() - len(kept.data) == len(got), line
        with pytest.raises(CorruptionError):
            while True:
                part = read(6)
                assert part, line
                got += part
        assert got == b"abcd", line
        return ran >= line

    line = 1
    while interrupted_at(line):
        line += 1
    assert line > 10


@pytest.mark.parametrize("fails", [False, True], ids=["whole", "fails-once"])
@pytest.mark.parametrize("wraps", [False, True], ids=["read-stream", "wrapper"])
def test_an_interrupt_on_any_line_of_a_plugin_readall_loses_nothing(
    fails: bool, wraps: bool
) -> None:
    """Ctrl-C on each line of a forward-only ``ReadStream.readall()``, on the lines under
    it too, with and without a read below that raises once: the next reads return every
    byte once. Fails when ``readall()`` has to put state back after its steps."""
    import sys

    from archivey import formats
    from archivey.internal.streams.streamtools import kept as kept_module

    if sys.implementation.name != "cpython":
        pytest.skip("the line trace needs CPython")
    files = {formats.__file__, kept_module.__file__}

    def interrupted_at(line: int) -> bool:
        error = [OSError("once")] if fails else []
        inner = _Steps(b"ab", *error, b"cd")

        class _Plain(formats.ReadStream):
            def read(self, n: int = -1, /) -> bytes:
                assert type(n) is int
                return inner.read(n) or b""

        class _Wrapper(formats.WrapperStream):
            def read(self, n: int = -1, /) -> bytes:
                assert type(n) is int
                return super().read(n)

        stream = _Wrapper(inner) if wraps else _Plain()
        ran = 0

        def trace(frame: Any, event: str, _arg: object) -> Any:
            nonlocal ran
            if frame.f_code.co_filename not in files:
                return None
            if event == "line":
                ran += 1
                if ran == line:
                    raise KeyboardInterrupt
            return trace

        got = b""
        before = sys.gettrace()
        sys.settrace(trace)
        try:
            got = stream.readall()
        except (KeyboardInterrupt, OSError):
            pass
        finally:
            sys.settrace(before)
        for _ in range(2):
            try:
                got += stream.read()
            except OSError:
                assert fails, line
        assert got == b"abcd", line
        return ran >= line

    line = 1
    while interrupted_at(line):
        line += 1
    assert line > 10


def test_a_read_to_the_end_raises_an_error_queued_behind_kept_bytes() -> None:
    kept = KeptBytes()
    kept.data = b"ab"
    kept.error = CorruptionError("damage")
    with pytest.raises(CorruptionError):
        read_exact_keeping(kept, io.BytesIO(b"cd"), -1)
    assert read_exact_keeping(kept, io.BytesIO(b"cd"), -1) == b"abcd"


def test_an_interrupt_in_a_tar_read_the_kept_bytes_fill_loses_nothing() -> None:
    """The same for the TAR member stream's own copy of that path. Fails when it takes
    the bytes out of the kept ones with no ``try`` around the return."""
    import sys
    from types import SimpleNamespace

    from archivey.internal.backends.tar.parser import _ForwardSlice
    from archivey.internal.streams.streamtools import kept as kept_module

    if sys.implementation.name != "cpython":
        pytest.skip("the line trace needs CPython")
    code = _ForwardSlice.read.__code__

    def interrupted_at(line: int) -> bool:
        walker = SimpleNamespace(_stream_pos=6, _raise_lost_position=lambda: None)
        stream = _ForwardSlice(cast("Any", walker), 0, 6)
        stream._done = 6
        stream._kept.data = b"abcdef"
        ran = 0

        def trace(frame: Any, event: str, _arg: object) -> Any:
            nonlocal ran
            if frame.f_code is not code and (
                frame.f_code.co_filename != kept_module.__file__
            ):
                return None
            if event == "line":
                ran += 1
                if ran == line:
                    raise KeyboardInterrupt
            return trace

        got = b""
        before = sys.gettrace()
        sys.settrace(trace)
        try:
            got = stream.read(4)
        except KeyboardInterrupt:
            pass
        finally:
            sys.settrace(before)
        assert stream.tell() == len(got), line
        assert got + stream.read(6 - len(got)) == b"abcdef", line
        return ran >= line

    line = 1
    while interrupted_at(line):
        line += 1
    assert line > 3


def test_an_interrupted_leave_takes_one_entry_of_a_scope_entered_twice() -> None:
    """Ctrl-C after ``leave_scope`` removed its entry does not make the retry remove
    a second one: a scope a callback entered again has an outer call's entry too."""
    import inspect
    import sys

    from archivey.internal import diagnostics_collector as module

    if sys.implementation.name != "cpython":
        pytest.skip("the line trace needs CPython")
    source, first = inspect.getsourcelines(module._leave_scope)
    popped = next(i for i, text in enumerate(source) if text.strip() == "stack.pop()")
    assert source[popped + 1].strip() == "return"
    line = first + popped + 1
    scope = object()
    other = object()
    stack = [other, scope, scope]

    def trace(frame, event, _arg):
        if frame.f_code is not module._leave_scope.__code__:
            return None
        if event == "line" and frame.f_lineno == line:
            raise KeyboardInterrupt
        return trace

    sys.settrace(trace)
    try:
        with pytest.raises(KeyboardInterrupt):
            module.leave_scope(stack, scope, 2)  # type: ignore[arg-type]
    finally:
        sys.settrace(None)
    assert stack == [other, scope]
