"""The shared read-only stream bases (`ReadOnlyIOStream`, `DelegatingStream`)."""

from __future__ import annotations

import ast
import inspect
import io
import textwrap
from pathlib import Path
from typing import Never, get_type_hints

import pytest

from archivey import ArchiveStream
from archivey.internal.streams.streamtools import (
    DelegatingStream,
    OneReadEachStream,
    OverReadError,
    ReadOnlyIOStream,
    ensure_bufferedio,
)
from tests.streams_util import NonSeekableBytesIO


class _FixedReader(ReadOnlyIOStream):
    """Minimal subclass: only implements read(), to exercise the base's derived methods."""

    def __init__(self, data: bytes) -> None:
        super().__init__()
        self._buf = io.BytesIO(data)

    def read(self, n: int = -1, /) -> bytes:
        return self._buf.read(n)


def test_readonly_base_derives_readinto_readall_and_flags() -> None:
    s = _FixedReader(b"hello world")
    # readinto is derived from read()
    buf = bytearray(5)
    assert s.readinto(buf) == 5
    assert bytes(buf) == b"hello"
    # readall reads the rest via the read-loop
    assert s.readall() == b" world"
    assert s.readable() is True
    assert s.writable() is False
    with pytest.raises(io.UnsupportedOperation):
        s.write(b"x")


def test_readonly_readinto_raises_on_overlong_read() -> None:
    """A misbehaving read() that ignores n is a contract violation, not silent truncation."""

    class _OverRead(ReadOnlyIOStream):
        def read(self, n: int = -1, /) -> bytes:
            return b"abcdef"

    buf = bytearray(4)
    with pytest.raises(OverReadError, match=r"read\(4\) returned 6 bytes"):
        _OverRead().readinto(buf)


def test_readonly_base_read_is_the_runtime_guard() -> None:
    # read() is @abstractmethod. On Python 3.12+ ABCMeta rejects construction of a
    # subclass that omits it (TypeError). On 3.11, io.RawIOBase's C __new__ still lets
    # the instance form, so the NotImplementedError body in read() is the runtime guard.
    class _ForgotRead(ReadOnlyIOStream):
        pass

    with pytest.raises((TypeError, NotImplementedError)):
        _ForgotRead().read()


def test_archive_stream_base_read_is_the_runtime_guard() -> None:
    # The public base redeclares read(), so it needs the same raising body: on 3.11 a
    # subclass that omits read() can still be built. Calling the body directly pins it
    # on every Python version.
    with pytest.raises(NotImplementedError):
        ArchiveStream.read(object(), 1)  # type: ignore[arg-type]


def test_readonly_base_name_is_absent() -> None:
    """Nameless streams must not expose ``name`` (pycdlib Windows + reopen-by-name)."""
    s = _FixedReader(b"x")
    assert not hasattr(s, "name")


def test_readonly_base_name_annotation_does_not_claim_str() -> None:
    """The getter always raises; annotating ``str`` lets a checker accept ``.name.upper()``."""
    getter = ReadOnlyIOStream.name.fget
    assert getter is not None
    assert get_type_hints(getter).get("return") is Never


def test_delegating_base_name_absent_without_inner_path() -> None:
    s = DelegatingStream(io.BytesIO(b"x"))
    assert not hasattr(s, "name")


def test_delegating_base_forwards_name_from_inner_file(tmp_path) -> None:
    path = tmp_path / "x.bin"
    path.write_bytes(b"x")
    with open(path, "rb") as inner:
        s = DelegatingStream(inner)
        assert s.name == str(path)


def test_delegating_base_forwards_to_inner() -> None:
    inner = io.BytesIO(b"abcdefgh")
    s = DelegatingStream(inner)
    assert s.read(3) == b"abc"
    assert s.tell() == 3
    assert s.seekable() is True
    assert s.seek(0) == 0
    assert s.read(2) == b"ab"
    # zero-copy readinto passthrough to the inner
    buf = bytearray(4)
    assert s.readinto(buf) == 4
    assert bytes(buf) == b"cdef"
    assert s.readable() is True and s.writable() is False


def test_delegating_seekable_is_fixed_at_construction() -> None:
    class _Flip(io.BytesIO):
        def __init__(self) -> None:
            super().__init__(b"x")
            self.flag = True

        def seekable(self) -> bool:
            return self.flag

    inner = _Flip()
    s = DelegatingStream(inner)
    assert s.seekable() is True
    inner.flag = False
    assert s.seekable() is True


def test_replace_inner_recaches_seekable() -> None:
    s = DelegatingStream(io.BytesIO(b"x"))
    assert s.seekable() is True
    s._replace_inner(NonSeekableBytesIO(b"y"))
    assert s.seekable() is False


def test_replace_inner_closes_the_old_inner() -> None:
    old = io.BytesIO(b"x")
    s = DelegatingStream(old)
    s._replace_inner(io.BytesIO(b"y"))
    assert old.closed
    assert s.read() == b"y"


def test_replace_inner_survives_an_old_inner_that_fails_to_close() -> None:
    class _FailingClose(io.BytesIO):
        def close(self) -> None:
            raise OSError("close failed")

    s = DelegatingStream(_FailingClose(b"x"))
    new = io.BytesIO(b"y")
    s._replace_inner(new)
    assert s._inner is new
    assert s.read() == b"y"


def test_replace_inner_leaves_the_old_inner_to_a_subclass_that_closes_it() -> None:
    old = io.BytesIO(b"x")
    s = DelegatingStream(old, subclass_closes_inner=True)
    s._replace_inner(io.BytesIO(b"y"))
    assert not old.closed
    s.close()


def test_delegating_base_close_closes_inner() -> None:
    inner = io.BytesIO(b"data")
    s = DelegatingStream(inner)
    s.close()
    assert inner.closed
    assert s.closed
    s.close()  # idempotent


def test_delegating_close_marks_closed_when_inner_close_fails() -> None:
    class _FailingClose(io.BytesIO):
        def close(self) -> None:
            raise OSError("boom")

    s = DelegatingStream(_FailingClose(b"x"))
    with pytest.raises(OSError, match="boom"):
        s.close()
    assert s.closed
    s.close()  # idempotent after the failed inner close


def test_delegating_subclass_closes_inner_skips_inner() -> None:
    inner = io.BytesIO(b"data")
    s = DelegatingStream(inner, subclass_closes_inner=True)
    s.close()
    assert s.closed
    assert not inner.closed
    inner.close()


def test_delegating_base_readinto_falls_back_without_inner_readinto() -> None:
    class _NoReadinto:
        def __init__(self, data: bytes) -> None:
            self._b = io.BytesIO(data)

        def read(self, n: int = -1, /) -> bytes:
            return self._b.read(n)

        # Without this, the wrapper's finalizer raises an unraisable AttributeError
        # when it closes the inner stream, in whichever test runs the collection.
        def close(self) -> None:
            self._b.close()

    s = DelegatingStream(_NoReadinto(b"xyz"))  # type: ignore[arg-type]
    buf = bytearray(2)
    assert s.readinto(buf) == 2
    assert bytes(buf) == b"xy"
    s.close()


class _RawIOWithoutReadinto(io.RawIOBase):
    """``io.RawIOBase`` advertises ``readinto`` but the default raises ``NotImplementedError``."""

    def __init__(self, data: bytes) -> None:
        super().__init__()
        self._b = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1, /) -> bytes:
        return self._b.read(n)


def test_delegating_readinto_falls_back_when_inner_readinto_unimplemented() -> None:
    s = DelegatingStream(_RawIOWithoutReadinto(b"xyz"))
    buf = bytearray(2)
    assert s.readinto(buf) == 2
    assert bytes(buf) == b"xy"


def test_delegating_readinto_none_raises_blocking() -> None:
    class _NonBlockingReadinto(io.BytesIO):
        def readinto(self, b):  # type: ignore[no-untyped-def]
            return None

    with pytest.raises(BlockingIOError):
        DelegatingStream(_NonBlockingReadinto(b"x")).readinto(bytearray(4))


def test_delegating_readinto_passthrough_false_routes_through_read() -> None:
    """With readinto_passthrough=False, readinto goes through the subclass's read() (so a
    side-effecting read override is not bypassed) — even when the inner has its own readinto."""
    reads: list[int] = []

    class _Tracking(DelegatingStream):
        def __init__(self, inner: io.BytesIO) -> None:
            super().__init__(inner, readinto_passthrough=False)

        def read(self, n: int = -1, /) -> bytes:
            data = self._inner.read(n)
            reads.append(len(data))  # side effect that must run on readinto too
            return data

    s = _Tracking(io.BytesIO(b"abcdef"))
    assert s.readinto_passthrough is False
    buf = bytearray(4)
    assert s.readinto(buf) == 4
    assert bytes(buf) == b"abcd"
    assert reads == [4]  # read() ran (passthrough would have left this empty)


def test_delegating_readinto_passthrough_class_flag_routes_through_read() -> None:
    """The production path: class flag False, constructor kwarg omitted."""
    reads: list[int] = []

    class _Tracking(DelegatingStream):
        readinto_passthrough = False

        def read(self, n: int = -1, /) -> bytes:
            data = self._inner.read(n)
            reads.append(len(data))
            return data

    s = _Tracking(io.BytesIO(b"abcdef"))
    assert s.readinto_passthrough is False
    buf = bytearray(4)
    assert s.readinto(buf) == 4
    assert bytes(buf) == b"abcd"
    assert reads == [4]


def test_delegating_peel_for_source_size_constructor_override() -> None:
    """Ad-hoc construction can opt a plain DelegatingStream into peeling."""
    from archivey.internal.streams.streamtools import source_byte_size

    opaque = DelegatingStream(io.BytesIO(b"0123456789"))
    assert source_byte_size(opaque) is None
    peeled = DelegatingStream(io.BytesIO(b"0123456789"), peel_for_source_size=True)
    assert source_byte_size(peeled) == 10


def test_delegating_stream_forwards_resume_offset_only_when_its_class_says_so() -> None:
    class _Inner(io.BytesIO):
        def nearest_resume_offset(self, target: int) -> int:
            return 0

    class _SameOffsets(DelegatingStream):
        forwards_resume_offset = True

    assert DelegatingStream(_Inner(b"x")).nearest_resume_offset(1) is None
    assert _SameOffsets(_Inner(b"x")).nearest_resume_offset(1) == 0
    assert _SameOffsets(io.BytesIO(b"x")).nearest_resume_offset(1) is None


def test_the_close_also_stream_forwards_its_inners_probes() -> None:
    """It sits between a member stream and the codec stream, so the probes the member
    stream asks of its inner (a native ``decode_to``, a cheap ``try_get_size``, a
    resume offset) still reach the codec stream."""
    from archivey.internal.streams.streamtools import CloseAlsoStream, source_byte_size
    from archivey.internal.streams.streamtools.binaryio import (
        ask_resume_offset,
        decode_to,
    )

    asked: list[str] = []

    class _Codec(io.BytesIO):
        def decode_to(self, target: int) -> int:
            asked.append("decode_to")
            return min(target, 10)

        def try_get_size(self) -> int | None:
            asked.append("try_get_size")
            return 10

        def nearest_resume_offset(self, target: int) -> int:
            asked.append("nearest_resume_offset")
            return 3

    closer = CloseAlsoStream(_Codec(bytes(10)), lambda: None)
    assert decode_to(closer, 4) == 4
    assert source_byte_size(closer) == 10
    assert ask_resume_offset(closer, 5) == 3
    assert asked == ["decode_to", "try_get_size", "nearest_resume_offset"]


def test_the_close_also_stream_ends_the_rest_once_after_its_inner() -> None:
    from archivey.internal.streams.streamtools import CloseAlsoStream

    events: list[str] = []

    class _Inner(io.BytesIO):
        def close(self) -> None:
            if not self.closed:
                events.append("inner")
                super().close()
                raise OSError("close")

    stream = CloseAlsoStream(_Inner(b"x"), lambda: events.append("also"))
    with pytest.raises(OSError, match="close"):
        stream.close()
    assert stream.closed
    stream.close()
    assert events == ["inner", "also"]


def test_ask_resume_offset_helper() -> None:
    from archivey.internal.streams.resume import ask_resume_offset
    from archivey.internal.streams.streamtools.binaryio import (
        ask_resume_offset as from_binaryio,
    )

    class _Inner:
        def nearest_resume_offset(self, target: int) -> int:
            return target // 2

    assert ask_resume_offset is from_binaryio
    assert ask_resume_offset(_Inner(), 10) == 5
    assert ask_resume_offset(io.BytesIO(b"x"), 10) is None
    assert ask_resume_offset(None, 10) is None


def test_verifying_stream_forwards_resume_offset() -> None:
    from archivey.internal.streams.verify import VerifyingStream

    class _Inner(io.BytesIO):
        def nearest_resume_offset(self, target: int) -> int:
            return 7

    s = VerifyingStream(_Inner(b"x"), {})
    assert s.nearest_resume_offset(1) == 7


# A module that exists to plug archivey into another package, and the package it needs.
_PLUGS_INTO = {"archivey.fsspec": "fsspec"}


def _import_all_archivey_modules() -> None:
    """Import every archivey module so ``__subclasses__()`` is not collection-order-blind.

    ``archivey.__main__`` calls ``main()`` at import, so it is skipped, and
    ``archivey.fsspec`` is skipped when fsspec is not installed (``_PLUGS_INTO``).

    This walk also proves every ``archivey.*`` module imports with no extras
    (the ``[core-only]`` lazy-optional-import boundary). A top-level extra
    import fails here, not as an unrelated ``ImportError`` later in the suite.
    """
    import importlib
    import pkgutil

    import archivey

    for module in pkgutil.walk_packages(archivey.__path__, prefix="archivey."):
        if module.name.endswith("__main__"):
            continue
        try:
            importlib.import_module(module.name)
        except ModuleNotFoundError as exc:
            # The one module that exists to plug into another package: it imports
            # that package, and no archivey extra installs it.
            if _PLUGS_INTO.get(module.name) != exc.name:
                raise ImportError(
                    f"{module.name} failed to import while walking archivey modules "
                    "for the ReadOnlyIOStream resume-offset inventory. This walk also "
                    "proves every archivey module imports with no extras "
                    "([core-only]); a top-level extra import fails here."
                ) from exc
        except Exception as exc:  # any import-time failure is this check
            raise ImportError(
                f"{module.name} failed to import while walking archivey modules "
                "for the ReadOnlyIOStream resume-offset inventory. This walk also "
                "proves every archivey module imports with no extras ([core-only]); "
                "a top-level extra import fails here."
            ) from exc


def _is_archivey_class(cls: type) -> bool:
    # ``archivey`` itself counts: public classes defined under ``internal`` report the
    # package root as their module (``archivey/__init__.py`` pins it for pickling).
    module = getattr(cls, "__module__", "")
    return module == "archivey" or module.startswith("archivey.")


def _readonly_stream_subclasses() -> set[type]:
    found: set[type] = set()
    stack = [ReadOnlyIOStream]
    while stack:
        cls = stack.pop()
        for sub in cls.__subclasses__():
            if sub not in found:
                found.add(sub)
                stack.append(sub)
    found = {cls for cls in found if _is_archivey_class(cls)}
    # Seed is ReadOnlyIOStream; subclasses include DelegatingStream. Discard both
    # bases so the inventory is the wrappers that need a resume-offset decision.
    found.discard(ReadOnlyIOStream)
    found.discard(DelegatingStream)
    return found


def test_readonly_stream_resume_offset_inventory() -> None:
    """Every ReadOnlyIOStream subclass is classified: forwards/owns, inherits a
    contiguous-window translation, or remaps / is not on the decompressed chain.

    Forwarding is opt-in. A new wrapper that sits between ArchiveStream and a
    seek-point table and forgets nearest_resume_offset becomes a silent
    diagnostic hole (None → resume 0). Walking only ``DelegatingStream`` misses
    ``VerifyingStream``-shaped holes; importing five modules by hand misses
    subclasses in modules this test never imported.

    Importing the package first also proves every ``archivey.*`` module imports
    with no extras (see ``_import_all_archivey_modules``).
    """
    _import_all_archivey_modules()

    import archivey.internal.source as source_mod
    import archivey.internal.streams.codecs.bcj2_filter as bcj2
    import archivey.internal.streams.streamtools.slice as slice_mod
    from archivey import formats
    from archivey.internal import (
        bomb_tracker,
        detection,
        format_adapter,
        password_confirm,
        walk_handoff,
    )
    from archivey.internal.backends.rar import (
        copy_sources as rar_copy_sources,
        reader as rar_reader,
    )
    from archivey.internal.backends.sevenzip import (
        pipeline as sevenzip_pipeline,
        reader as sevenzip_reader,
    )
    from archivey.internal.backends.tar import (
        parser as tar_parser,
        reader as tar_reader,
    )
    from archivey.internal.backends.zip import (
        aes as zip_aes,
        passwords as zip_passwords,
        pipe_reader as zip_pipe_reader,
        zipcrypto,
    )
    from archivey.internal.external import cli, unar
    from archivey.internal.streams import (
        archive_stream,
        blocks,
        codecs,
        counting,
        crypto,
        decode_ahead,
        decompressor_stream,
        helper_streams,
        kept_ranges,
        readahead,
        respawn,
        small_member_stream,
        verify,
    )
    from archivey.internal.streams.codecs import rapidgzip_child
    from archivey.internal.streams.streamtools import (
        close_also,
        fullcount,
        locked,
        solid,
        sparse,
    )

    forwards_or_owns = {
        # The public base declares it; its one implementation is the next entry.
        ArchiveStream,
        archive_stream.ArchiveStreamImpl,
        blocks.BlockStream,  # owns its resume points: every block start
        bcj2.Bcj2DecoderStream,  # owns its one resume point: the folder start
        rapidgzip_child.RapidgzipChildStream,  # asks the child's rapidgzip index
        codecs.zlib_codec._DeflateEndCheckStream,
        codecs.zlib_codec._ZlibAdlerCheckStream,
        codecs.bzip2_codec._Bzip2EmptyStreamCheck,
        codecs.stdlib_takeover._EndCheckStream,  # abstract base of the three above
        codecs.stdlib_takeover._StdlibOnAcceleratorError,
        codecs.rapidgzip_select._StdlibSeekContract,
        counting.OutputCountingStream,
        counting.BudgetDrawStream,  # the decoded stream's offsets
        counting.CountingReader,
        counting.SeekCountingStream,
        close_also.CloseAlsoStream,
        # The member stream's offsets, for the verifier above it.
        password_confirm.UnverifiedPasswordReadWatch,
        zip_passwords._UnconfirmedZipCryptoStream,
        walk_handoff.MemberDataView,  # the view's offsets
        bomb_tracker.DecodeRatioGuard,  # the codec's offsets
        readahead.ReadAheadStream,  # the inner's offsets
        # The decoder's resume points, forwarded; kept bytes do not count.
        kept_ranges.KeptRangesStream,
        decompressor_stream.DecompressorStream,
        crypto.AesDecryptStream,  # dense CBC restart; compose with inner
        sevenzip_pipeline._DecodedPastSizeCheck,  # same offsets as the codec it wraps
        sevenzip_reader._FolderChecks,  # the folder decode's offsets
        sevenzip_reader._FolderEndCheck,  # the member slice's offsets
        tar_reader._DecodeThroughSkips,  # the codec stream's offsets
        # Each segment's own points, moved to the segment's origin.
        codecs.segmented.SegmentedStream,
        zip_aes.WinZipAesCodecEnd,  # the codec stream's offsets
        slice_mod.SlicingStream,  # translates remapped offset space; clamp at 0
        verify.VerifyingStream,
    }
    # SharedView's window is the same contiguous shift as SlicingStream, so
    # inheriting that translation is correct. A future SlicingStream subclass
    # whose window is not a contiguous shift must decline or override — it
    # must not park here, and leftover will fail until it is classified.
    inherits_contiguous_translation = {
        slice_mod.SharedView,
    }
    remaps_or_not_on_chain = {
        locked.LockedStream,
        # Over a format plugin's own member stream, which has no table below it.
        fullcount.FullCountStream,
        rar_reader._UnrarOwnedStream,
        rar_reader._RollingUnrarStream,  # the unrar pipe fed rolling volumes
        respawn.RespawnStream,
        # Subprocess stdout, like the unrar pipe: nothing below it has a table.
        unar.UnarOutputStream,
        cli.ProcessOutputStream,  # the base of the two subprocess stdout streams
        solid._MemberSlice,
        # A 7z folder's decode read forward only: it never seeks.
        sevenzip_reader._LentFolder,
        # A table below it (gzip under a .tar.gz) is in stored offsets, and the map
        # from logical to stored offsets is not a contiguous shift, so a slice's
        # translation does not carry over. Declining costs this: ArchiveStream takes
        # None as a resume at 0, so where a rewind warning applies (a .tar.gz), a
        # backward seek reports its whole read position as re-decoded work, more
        # than it costs when the member is mostly holes.
        sparse.SparseStream,
        # The source boundary: it wraps the archive source, and every seek-point
        # table is above it.
        source_mod.ArchiveSource,
        # A raw view of the source for a plain tar's streaming buffer: below every
        # seek-point table, like the source it reads.
        source_mod._ArrivedView,
        # pipe=True's forward-only view of the caller's object, below the archive
        # source and so below every seek-point table.
        source_mod.PipeView,
        # Decrypt stages below the codec: compressed-side offsets, no table.
        zip_aes.WinZipAesDecryptStream,
        zipcrypto.ZipCryptoDecryptStream,
        # A ZIP member read from a pipe: its stored bytes, and the check of its decoded
        # data against sizes that come after it. Both only read forward.
        zip_pipe_reader._EntryStream,
        zip_pipe_reader._LateCheck,
        zip_pipe_reader._Lent,
        detection._BoundedPeekReader,
        # Under a solid RAR pass's SolidBlockReader, which only reads forward.
        rar_copy_sources._TeeBlock,
        # The same pass's output from several unrar runs back to back: subprocess
        # stdout, with nothing below it that has a table.
        rar_reader._SolidPassPipe,
        # One batch's unrar stdout held to its planned bytes, for a nonsolid pass:
        # subprocess output, with nothing below it that has a table.
        rar_reader._CheckedRun,
        # A member's stored bytes, read forward from the walk's stream (for .tar.gz,
        # the decompressed stream) in one pass. TAR stores member data as is, so no
        # codec above it has a table, and a pass's member streams are forward-only.
        tar_parser._ForwardSlice,
        # A salvage-found, unconfirmed member's data on a forward-only walk: the
        # bytes the walk's window holds, read forward once; stored bytes, no codec
        # above it.
        tar_parser._HeldSlice,
        # A sequential plugin's member data in a streaming pass: stored bytes read
        # forward from the walk's stream, like TAR's slice; no codec above it.
        format_adapter._SpanWindow,
        # A sequential plugin's decoded member data (``MemberSpan.data``), read
        # forward through the walk that yielded it or through a walk of its own; the
        # plugin decodes, so no archivey codec above it keeps a table.
        format_adapter._DecodedWindow,
        format_adapter._DataWalkStream,
        # The compressed input of a stream a streaming walk decompresses part-way
        # (``ForwardStream.decompress``): the walk's buffer read forward, below the
        # codec, which keeps no table over it.
        format_adapter._ForwardInput,
        # A 7z pass's member stream, forward-only like the folder decode under it:
        # nothing seeks it, so nothing asks it for a resume offset.
        sevenzip_reader._HeadThenRestStream,
        # A pass's data decoded on other threads, forward-only.
        decode_ahead.AheadStream,
        # The plugin API's streams: the bases a plugin's own stream is made from,
        # and the helpers' streams, over the plugin's data. A plugin decodes there,
        # so no archivey codec below them keeps a table.
        formats.ReadStream,
        formats.WrapperStream,
        helper_streams.DecoderStream,
        helper_streams.PrefixedStream,
        helper_streams.ReadAtStream,
        # A pass's stream for a small member: forward-only, and once it needs a
        # decoder it holds the ordinary stream's state.
        small_member_stream.SmallMemberStream,
        # The decoded bytes of a small file: no seek-point table under them.
        small_member_stream._KeptBytes,
    }

    found = _readonly_stream_subclasses()
    leftover = (
        found
        - forwards_or_owns
        - remaps_or_not_on_chain
        - inherits_contiguous_translation
    )
    assert leftover == set(), (
        "new ReadOnlyIOStream subclass needs a nearest_resume_offset decision "
        f"(forwards/owns a table, inherits a contiguous-window translation, "
        f"or remaps / not on the decompressed chain): {leftover}"
    )
    extra_classified = (
        forwards_or_owns | remaps_or_not_on_chain | inherits_contiguous_translation
    ) - found
    assert extra_classified == set(), (
        "classified a class the walk did not find (typo or it is no longer "
        f"a ReadOnlyIOStream): {extra_classified}"
    )
    missing_method = [
        cls.__name__
        for cls in forwards_or_owns
        if "nearest_resume_offset" not in cls.__dict__
        and not getattr(cls, "forwards_resume_offset", False)
    ]
    assert missing_method == [], (
        "classified as forwards/owns but neither defines nearest_resume_offset nor "
        "sets forwards_resume_offset: "
        f"{missing_method}"
    )
    wrong_inherit = [
        cls.__name__
        for cls in inherits_contiguous_translation
        if cls.__dict__.get("nearest_resume_offset") is not None
        or getattr(cls, "nearest_resume_offset", None)
        is not slice_mod.SlicingStream.nearest_resume_offset
    ]
    assert wrong_inherit == [], (
        "classified as inheriting SlicingStream's contiguous-window translation "
        f"but overrides it or does not inherit that method: {wrong_inherit}"
    )
    flagged_remap = [
        cls.__name__
        for cls in remaps_or_not_on_chain
        if getattr(cls, "forwards_resume_offset", False)
    ]
    assert flagged_remap == [], (
        "classified as remaps / not on the chain but sets forwards_resume_offset "
        f"(move it to forwards_or_owns, or drop the flag): {flagged_remap}"
    )
    wrong_remap = [
        cls.__name__
        for cls in remaps_or_not_on_chain
        if getattr(cls, "nearest_resume_offset", None)
        is slice_mod.SlicingStream.nearest_resume_offset
    ]
    assert wrong_remap == [], (
        "classified as remaps / not on the chain but inherits "
        "SlicingStream.nearest_resume_offset (a contiguous-window translation; that "
        f"class belongs in inherits_contiguous_translation): {wrong_remap}"
    )


def _delegating_stream_subclasses() -> set[type]:
    found: set[type] = set()
    stack = [DelegatingStream]
    while stack:
        cls = stack.pop()
        for sub in cls.__subclasses__():
            if sub not in found:
                found.add(sub)
                stack.append(sub)
    return {cls for cls in found if _is_archivey_class(cls)}


_INIT_KWARG_MISSING = object()


def _init_keyword(cls: type, name: str) -> object:
    """Literal value of ``name=`` in *this class's* ``__init__`` source, or missing.

    Walks AST of the constructor, not a substring: a comment can mention the
    keyword; ``test_init_keyword_ignores_comments`` pins that. Only
    ``cls.__dict__`` counts — a subclass that inherits ``__init__`` is not
    charged with the parent's kwarg. Inventories use this only for the
    "no production kwarg" assert; the flag value itself is read off the
    class, so inheritance is not this helper's problem.
    """
    if "__init__" not in cls.__dict__:
        return _INIT_KWARG_MISSING
    tree = ast.parse(textwrap.dedent(inspect.getsource(cls.__init__)))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "__init__"):
            continue
        for kw in node.keywords:
            if kw.arg != name:
                continue
            if isinstance(kw.value, ast.Constant):
                return kw.value.value
            return ast.dump(kw.value)
    return _INIT_KWARG_MISSING


def test_delegating_stream_close_inventory() -> None:
    """Every DelegatingStream subclass has a recorded close contract.

    DelegatingStream owns its inner. A subclass that closes inner itself
    (reap a subprocess, a finalize guard) sets ``_SUBCLASS_CLOSES_INNER = True``
    on the class and omits the constructor kwarg; every other subclass rides
    the owning default. The walk asserts the class flag. A production
    ``__init__`` that still passes ``subclass_closes_inner=True`` while leaving
    the flag False used to evade that check (the kwarg overrides the flag at
    runtime). The constructor kwarg stays for ad-hoc construction in tests;
    that path is not inventory-checked. The "no production kwarg" check uses
    ``_init_keyword`` (AST, not a substring) so a comment mentioning the
    flag cannot trip it. Same grain as
    ``test_readonly_stream_resume_offset_inventory``.
    """
    _import_all_archivey_modules()

    from archivey.internal import bomb_tracker, password_confirm, walk_handoff
    from archivey.internal.backends.rar import (
        copy_sources as rar_copy_sources,
        reader as rar_reader,
    )
    from archivey.internal.backends.sevenzip import (
        pipeline as sevenzip_pipeline,
        reader as sevenzip_reader,
    )
    from archivey.internal.backends.zip import (
        aes as zip_aes,
        passwords as zip_passwords,
    )
    from archivey.internal.external import cli, unar
    from archivey.internal.streams import (
        codecs,
        counting,
        kept_ranges,
        readahead,
    )
    from archivey.internal.streams.streamtools import (
        close_also,
        fullcount,
        locked,
        sparse,
    )

    owns_via_base = {
        locked.LockedStream,
        fullcount.FullCountStream,
        counting.CountingReader,
        counting.OutputCountingStream,
        counting.BudgetDrawStream,
        counting.SeekCountingStream,
        bomb_tracker.DecodeRatioGuard,
        codecs.zlib_codec._DeflateEndCheckStream,
        codecs.zlib_codec._ZlibAdlerCheckStream,
        codecs.bzip2_codec._Bzip2EmptyStreamCheck,
        codecs.stdlib_takeover._EndCheckStream,  # abstract base of the three above
        codecs.stdlib_takeover._StdlibOnAcceleratorError,
        codecs.rapidgzip_select._StdlibSeekContract,
        sevenzip_pipeline._DecodedPastSizeCheck,
        sevenzip_reader._FolderChecks,
        sevenzip_reader._FolderEndCheck,
        zip_passwords._UnconfirmedZipCryptoStream,
        password_confirm.UnverifiedPasswordReadWatch,
        rar_copy_sources._TeeBlock,
        zip_aes.WinZipAesCodecEnd,
        close_also.CloseAlsoStream,
        sparse.SparseStream,
        readahead.ReadAheadStream,
        walk_handoff.MemberDataView,
        # Closes its decoder through the base, then drops its store.
        kept_ranges.KeptRangesStream,
    }
    subclass_closes_inner = {
        cli.ProcessOutputStream,
        rar_reader._UnrarOwnedStream,
        rar_reader._RollingUnrarStream,
        unar.UnarOutputStream,
        # Hands its decoder back to the reader, or closes a spent one.
        sevenzip_reader._LentFolder,
    }
    found = _delegating_stream_subclasses()
    leftover = found - owns_via_base - subclass_closes_inner
    assert leftover == set(), (
        "new DelegatingStream subclass needs a close-ownership decision "
        "(rides the owning default, or _SUBCLASS_CLOSES_INNER = True): "
        f"{leftover}"
    )
    extra_classified = (owns_via_base | subclass_closes_inner) - found
    assert extra_classified == set(), (
        "classified a class the walk did not find (typo or it is no longer "
        f"a DelegatingStream): {extra_classified}"
    )
    wrong_flag = {
        cls
        for cls in found
        if cls._SUBCLASS_CLOSES_INNER is not (cls in subclass_closes_inner)
    }
    assert wrong_flag == set(), (
        "DelegatingStream subclass _SUBCLASS_CLOSES_INNER does not match "
        f"its inventory group: {wrong_flag}"
    )
    passed_kwarg = {
        cls
        for cls in found
        if _init_keyword(cls, "subclass_closes_inner") is not _INIT_KWARG_MISSING
    }
    assert passed_kwarg == set(), (
        "production DelegatingStream subclass __init__ must set "
        "_SUBCLASS_CLOSES_INNER on the class and omit the constructor kwarg "
        f"(kwarg is for ad-hoc tests): {passed_kwarg}"
    )


def test_delegating_stream_readinto_passthrough_inventory() -> None:
    """A read override without a readinto override must disable passthrough.

    ``DelegatingStream.readinto`` zero-copies to ``inner.readinto`` by default,
    which bypasses this class's ``read``. The production cases that override
    ``read`` only (``_Bzip2EmptyStreamCheck``,
    and ``ProcessOutputStream`` with its two subclasses) set
    ``readinto_passthrough = False`` on the class and omit the constructor
    kwarg so the side effect still runs. Deleting those class flags leaves the
    rest of the suite green; this test is the gate that does not.

    The dangerous set is computed from each class's MRO below
    ``DelegatingStream``, not a hand-maintained list: overrides ``read``
    (itself or through a base), does not override ``readinto``. Runtime
    auto-detection of an overridden ``read`` is still rejected (base
    docstring) — a plain forward of ``read`` should keep the zero-copy path,
    and silent auto-detection would hide that choice. No such forward exists
    today (the five classes that override ``read`` also override
    ``readinto``). A later one needs a declared exemption here, not a silent
    ``True``.

    Mandatory-explicit ``True`` on the other eight would record a decision
    that was never made: three never override ``read``, five already
    implement ``readinto``. Those must leave the class flag at the default.

    The walk asserts the class flag. A production ``__init__`` that still
    passes ``readinto_passthrough=False`` while leaving the flag True used
    to be the only way to set it, and would now evade a flag-only check
    (the kwarg overrides the flag at runtime). The constructor kwarg stays
    for ad-hoc construction in tests; that path is not inventory-checked.
    Same grain as ``test_delegating_stream_close_inventory``.

    Mutants this test must catch:

    - ``readinto_passthrough=False`` restored on ``ProcessOutputStream.__init__``'s
      ``super()`` while the class flag stays False → ``passed_kwarg``

    Reuses ``_delegating_stream_subclasses`` (archivey modules only); test-file
    subclasses do not trip it.
    """
    _import_all_archivey_modules()
    found = _delegating_stream_subclasses()

    def defines(cls: type, name: str) -> bool:
        # Inherited overrides count: ProcessOutputStream's read serves both subclasses.
        mro = cls.__mro__
        return any(name in c.__dict__ for c in mro[: mro.index(DelegatingStream)])

    needs_via_read = {
        cls for cls in found if defines(cls, "read") and not defines(cls, "readinto")
    }
    missing = {cls for cls in needs_via_read if cls.readinto_passthrough is not False}
    assert missing == set(), (
        "DelegatingStream subclass overrides read but not readinto; "
        "must set readinto_passthrough = False on the class so readinto "
        f"does not skip the read side effect: {missing}"
    )
    unexpected = {
        cls
        for cls in found
        if cls not in needs_via_read and cls.readinto_passthrough is not True
    }
    assert unexpected == set(), (
        "readinto_passthrough is irrelevant when the class does not override "
        "read, or already implements readinto. Leave the class flag at the "
        f"default: {unexpected}"
    )
    passed_kwarg = {
        cls
        for cls in found
        if _init_keyword(cls, "readinto_passthrough") is not _INIT_KWARG_MISSING
    }
    assert passed_kwarg == set(), (
        "production DelegatingStream subclass __init__ must set "
        "readinto_passthrough on the class and omit the constructor kwarg "
        f"(kwarg is for ad-hoc tests): {passed_kwarg}"
    )


def test_delegating_stream_peel_inventory() -> None:
    """Production peel is a class flag; the constructor kwarg is tests-only.

    ``source_byte_size`` peels on the resolved instance value, so
    ``super().__init__(inner, peel_for_source_size=True)`` peels even when
    the class flag stays False. Close and readinto already reject that
    production kwarg. Mutants this test must catch:

    - ``peel_for_source_size=True`` on ``SeekCountingStream.__init__``'s
      ``super()`` → ``passed_kwarg``
    - ``OutputCountingStream.peel_for_source_size = True`` → True-set

    ``ArchiveSource`` is a ``ReadOnlyIOStream`` and is not in this walk; it answers
    ``source_byte_size`` from its own ``size`` rather than by being peeled.
    """
    _import_all_archivey_modules()
    from archivey.internal import bomb_tracker
    from archivey.internal.streams import counting

    found = _delegating_stream_subclasses()
    peels = {cls for cls in found if cls.peel_for_source_size is True}
    assert peels == {
        counting.SeekCountingStream,
        bomb_tracker.DecodeRatioGuard,
    }, (
        "DelegatingStream subclass peel_for_source_size does not match "
        "the inventory (only a pass-through wrapper whose size is the "
        f"inner's may peel): {peels}"
    )
    passed_kwarg = {
        cls
        for cls in found
        if _init_keyword(cls, "peel_for_source_size") is not _INIT_KWARG_MISSING
    }
    assert passed_kwarg == set(), (
        "production DelegatingStream subclass __init__ must set "
        "peel_for_source_size on the class and omit the constructor kwarg "
        f"(kwarg is for ad-hoc tests): {passed_kwarg}"
    )


def test_init_keyword_ignores_comments() -> None:
    """AST lookup must not treat a comment mentioning the flag as passing it."""

    class _Commented(DelegatingStream):
        def __init__(self, inner: io.BytesIO) -> None:
            # readinto_passthrough=False and subclass_closes_inner=True in a
            # comment must not count
            super().__init__(inner)

    assert _init_keyword(_Commented, "readinto_passthrough") is _INIT_KWARG_MISSING
    assert _init_keyword(_Commented, "subclass_closes_inner") is _INIT_KWARG_MISSING


def test_init_keyword_does_not_attribute_parent_kwarg() -> None:
    """A subclass that writes no __init__ is not charged with the parent's kwarg."""

    class _Parent(DelegatingStream):
        def __init__(self, inner: io.BytesIO) -> None:
            super().__init__(inner, readinto_passthrough=False)

        def read(self, n: int = -1, /) -> bytes:
            return self._inner.read(n)

    class _Child(_Parent):
        pass

    assert _init_keyword(_Parent, "readinto_passthrough") is False
    assert _init_keyword(_Child, "readinto_passthrough") is _INIT_KWARG_MISSING


def test_delegating_read_none_raises_blocking() -> None:
    """A non-blocking inner's ``None`` is refused, not passed on as if it were bytes."""

    class _NonBlockingRead(io.BytesIO):
        def read(self, n: int | None = -1, /) -> bytes:
            return None  # type: ignore[return-value]

    with pytest.raises(BlockingIOError):
        DelegatingStream(_NonBlockingRead(b"x")).read(4)


def test_one_read_each_stream_passes_short_reads_and_answers_mode_and_name(
    tmp_path: Path,
) -> None:
    """``OneReadEachStream`` is buffered, so ``ensure_bufferedio`` keeps it and its
    source's short reads reach the reader; ``mode`` and ``name`` are not ``None``."""

    class Steps(io.RawIOBase):
        def readable(self) -> bool:
            return True

        def read(self, n: int = -1, /) -> bytes:  # type: ignore[override]
            return b"ab"[: max(n, 0)] if n else b""

    stream = OneReadEachStream(Steps())
    assert ensure_bufferedio(stream) is stream
    assert stream.read(100) == b"ab"
    assert stream.mode == "rb"
    assert not hasattr(OneReadEachStream(io.BytesIO(b"abc")), "name")
    path = tmp_path / "named.bin"
    path.write_bytes(b"abc")
    with path.open("rb") as named:
        assert OneReadEachStream(named).name == str(path)
