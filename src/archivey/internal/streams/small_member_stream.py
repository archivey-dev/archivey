"""The member stream that serves a small file from memory.

A member stream carries a lot of state: locks, limits, a verifier, error records. For a
file of a few hundred bytes, building it costs several times the decode. This stream
starts with none of it. It is in one of three states:

- **Unloaded.** A pass hands it out like this: it holds the reader and the member, and
  closing it costs nothing.
- **Loaded.** The first call that needs data decodes and checks the whole file in one
  step (``BaseArchiveReader._whole_small_member``), and every later call is served from
  the bytes. No check of the data can fail there: every one ran before the bytes were
  kept. A closed stream, an overlapping call, a call from a callback inside another
  call on the reader, a bad argument and a source that the caller has closed are
  refused as ever. ``open()`` hands a stream out in this state.
- **Ordinary.** For a larger file, one the step does not vouch for, or a source that
  failed, the stream becomes the ordinary one before any byte is out
  (:meth:`SmallMemberStream._become_ordinary`), class included, so
  ``ArchiveStreamImpl`` gives every other result and every error. Code that reads an
  attribute only the ordinary stream has makes it ordinary too. A loaded one then keeps
  its bytes, so what a missing override costs is time.
"""

from __future__ import annotations

import io
import sys
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, BinaryIO, NoReturn, cast

from archivey.diagnostics import DiagnosticSummary
from archivey.internal.callback_scope import running
from archivey.internal.caller_stop import lost_bytes_on_interrupt
from archivey.internal.overrides import override
from archivey.internal.reader_state import LifecycleState, ReaderState
from archivey.internal.streams.archive_stream import (
    ArchiveStreamImpl,
    closed_source_error,
)
from archivey.internal.streams.streamtools.base import ReadOnlyIOStream
from archivey.internal.streams.streamtools.binaryio import check_read_size, resolve_seek
from archivey.types import Verification

if TYPE_CHECKING:
    from archivey.internal.base_reader import BaseArchiveReader
    from archivey.internal.source import ArchiveSource
    from archivey.types import ArchiveMember

_OPEN = LifecycleState.OPEN
#: Held while a stream becomes ordinary, so a call on another thread waits for a whole
#: state. Reentrant: a collector may close another stream meanwhile.
_BECOMING = threading.RLock()


class _OrdinaryState:
    """An attribute only the ordinary stream has: reading it here makes the stream
    ordinary, then gives that stream's value. Once set on the instance, and once the
    class has changed, Python no longer asks this."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __get__(self, stream: SmallMemberStream | None, owner: type) -> Any:
        if stream is None:
            return self
        # Through the class: another thread's call can turn the stream ordinary after
        # Python found this attribute.
        SmallMemberStream._become_ordinary(stream)
        return getattr(stream, self._name)


class SmallMemberOpenError(Exception):
    """Carries ``error``, raised by a read of the source that the ordinary stream makes
    in its open, to ``BaseArchiveReader._whole_small_member``."""

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.error = error


class _Loaded(io.BytesIO):
    """A member's bytes. It takes a seek past ``sys.maxsize``, which ``io.BytesIO``
    refuses, and says where that is, as a stream that has nothing there does."""

    #: The position, while it is past what ``io.BytesIO`` takes.
    _past = 0

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        to = resolve_seek(
            offset, whence, pos=self.tell(), end=lambda: self.getbuffer().nbytes
        )
        past, at = self._past, super().tell()
        try:
            # In this order an interrupt between any two never leaves ``tell()`` past
            # the end while the bytes before it can be read.
            self._past = 0
            super().seek(min(to, sys.maxsize))
            if to > sys.maxsize:
                self._past = to
        except BaseException:
            super().seek(at)
            self._past = past
            raise
        return to

    @override
    def tell(self) -> int:
        return self._past or super().tell()


class SmallMemberStream(ArchiveStreamImpl):
    """See the module docstring. ``BaseArchiveReader`` builds it, for a pass
    (``_pass_member_stream``) and for ``open()`` (``_publish_small_member``).

    ``ordinary`` builds the stream it becomes, unopened. ``data`` is the member's, for a
    stream that starts loaded; only such a one may be ``seekable``. The constructor does
    not call ``super().__init__``: what that one sets is an ``_OrdinaryState`` here.

    The caller's position is ``_delivered``. The position of ``_loaded`` follows it, and
    is the one an ordinary stream reads on from: both use the one :class:`_Loaded`, so
    it does not matter when another thread's call, or a callback, turns this one
    ordinary.
    """

    def __init__(
        self,
        reader: BaseArchiveReader,
        member: ArchiveMember,
        ordinary: Callable[[], ArchiveStreamImpl],
        *,
        data: bytes | None = None,
        seekable: bool = False,
    ) -> None:
        self._call_lock = threading.Lock()
        self._calls: ReaderState | None = reader._state
        self._reader = reader
        self._small_member = member
        self._ordinary = ordinary
        #: Whether the reads count toward the reader's decode ratio. Set by the pass.
        self._hold_to_ratio = False
        #: The member's bytes, all checked, once a call needed them.
        self._loaded = None if data is None else _Loaded(data)
        if seekable:
            self._seekable_hint = True

    def _become_ordinary(self) -> None:
        """Turn into the ordinary stream of this member: its state, then its class."""
        with _BECOMING:
            if type(self) is not SmallMemberStream:
                return
            stream = self._ordinary()
            reader, member = self._reader, self._small_member
            if not self._seekable_hint:
                stream._make_forward_only()
            stream._bind_reader(reader._state)
            level = stream._level
            level.member = member
            level.refresh = reader._level_refresh_fn
            if self._loaded is not None:
                _stand_in(stream, reader, self._loaded)
            elif self._hold_to_ratio:
                from archivey.internal.base_reader import _data_owner

                reader._hold_to_ratio(stream, _data_owner(member), counted_as=member)
            self._take_state(stream)

    def _take_state(self, stream: ArchiveStreamImpl) -> None:
        """The last step of :meth:`_become_ordinary`: all of it, or none of it."""
        state = self.__dict__
        taken: list[str] = []
        try:
            for name, value in stream.__dict__.items():
                # What this stream already has stands: its claim, its close.
                if name not in state:
                    taken.append(name)
                    state[name] = value
            # Its finalizer has nothing to close: the state is this stream's now.
            stream._close_pending = True
            cast("Any", self).__class__ = ArchiveStreamImpl
        except BaseException:
            # An interrupt before the class changed: a whole read may still come, and
            # the state of a stream at its start must not outlive it.
            if type(self) is SmallMemberStream:
                for name in taken:
                    state.pop(name, None)
            raise

    # The methods below are called through the class where the stream may turn ordinary
    # during the call: ``self`` would then find the ordinary one's.

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        before = self._delivered
        try:
            data = SmallMemberStream._serve(self, "read()", io.BytesIO.read, n)
            if data is not None:
                return data
        except BaseException as e:
            self._note_interrupt(e, before)
            raise
        SmallMemberStream._become_ordinary(self)
        return ArchiveStreamImpl.read(self, n)

    @override
    def readline(self, size: int | None = -1, /) -> bytes:
        before = self._delivered
        try:
            take = io.BytesIO.readline
            line = SmallMemberStream._serve(self, "readline()", take, size)
            if line is not None:
                return line
        except BaseException as e:
            self._note_interrupt(e, before)
            raise
        SmallMemberStream._become_ordinary(self)
        return ArchiveStreamImpl.readline(self, size)

    def _serve(
        self, op: str, take: Callable[[io.BytesIO, int], bytes], n: int | None
    ) -> bytes | None:
        """``take(the member's bytes, n)`` as one call of the stream, the member loaded
        first; ``None`` for the ordinary stream to do it. ``_counted``, written out."""
        calls = self._calls
        assert calls is not None
        loaded: _Loaded | None = None
        data: bytes | None = None
        if not self._call_lock.acquire(False):
            self._refuse_busy(op)
        try:
            if self._close_pending or calls.lifecycle is not _OPEN:
                self._refuse_call()
            if type(self) is SmallMemberStream:
                if running.depth:
                    calls.refuse_callback_read(running.depth)
                n = check_read_size(n)
                loaded = self._loaded
                if loaded is None:
                    if n == 0:
                        # As on the ordinary stream, it opens nothing.
                        data = b""
                    else:
                        size = self._small_member.size
                        everything = take is io.BytesIO.read and (
                            n < 0 or (size is not None and n >= size)
                        )
                        loaded = SmallMemberStream._load(self, everything)
                if loaded is not None:
                    data = take(loaded, n)
                    source = self._reader._source
                    if data and source is not None and source.caller_closed:
                        # The ordinary stream would have to read it now.
                        raise closed_source_error(self._small_member.name)
                if calls.lifecycle is not _OPEN:
                    self._stop_if_closed(calls, op)
                if data:
                    self._delivered += len(data)
        except BaseException as e:
            if loaded is not None:
                # The caller does not get the bytes taken. ``_note_interrupt`` does
                # this for an interrupt past this ``try``.
                loaded.seek(self._delivered)
            self._release(e)
            raise
        self._release()
        return data

    def _load(self, everything: bool) -> _Loaded | None:
        """Decode and check the whole member and keep its bytes; ``None`` when the
        ordinary stream must read it. ``everything``: the call returns all of them.
        Holds the call claim.

        The stream can become ordinary meanwhile: a callback of the read, or another
        thread, asks for an attribute of that one. Then the ordinary state gets the
        bytes here, before anything else can read."""
        reader, member = self._reader, self._small_member
        if not everything and (
            member.size is None or member.size > reader._small_member_keep(member)
        ):
            return None
        data = reader._whole_small_member(
            member,
            hold_to_ratio=self._hold_to_ratio,
            everything=everything,
            stream=self,
        )
        if data is None:
            return None
        loaded = _Loaded(data)
        with _BECOMING:
            self._loaded = loaded
            if type(self) is not SmallMemberStream:
                _stand_in(self, reader, loaded)
        return loaded

    @property
    @override
    def name(self) -> str:
        return self._small_member.name

    @property
    @override
    def size(self) -> int | None:
        return self._small_member.size

    @property
    @override
    def diagnostics(self) -> DiagnosticSummary:
        # The step reports nothing (``BaseArchiveReader._small_member_data``).
        if type(self) is not SmallMemberStream:
            return ArchiveStreamImpl.diagnostics.__get__(self)
        return DiagnosticSummary.empty()

    @override
    def _tell(self) -> int:
        if type(self) is not SmallMemberStream:
            return ArchiveStreamImpl._tell(self)
        return self._delivered

    @override
    def _seekable(self) -> bool:
        if type(self) is not SmallMemberStream:
            return ArchiveStreamImpl._seekable(self)
        return bool(self._seekable_hint)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        # Through the class: a caller that kept this bound method calls it after the
        # stream turned ordinary, too.
        move = SmallMemberStream._seek_loaded
        return self._counted("seek()", move, self, offset, whence)

    def _seek_loaded(self, offset: int, whence: int) -> int:
        if type(self) is not SmallMemberStream:
            return self._in_scope(self._seek, offset, whence)
        if running.depth:
            self._reader._state.refuse_callback_read(running.depth)
        loaded = self._loaded
        if not self._seekable_hint or loaded is None:
            raise io.UnsupportedOperation("seek")
        size = self._small_member.size
        assert size is not None
        to = resolve_seek(offset, whence, pos=self._delivered, end=lambda: size)
        try:
            loaded.seek(to)
            self._delivered = to
        except BaseException:
            # An interrupt in between: the two positions stay one.
            loaded.seek(self._delivered)
            raise
        return to

    @override
    def _verified(self) -> Verification:
        if type(self) is not SmallMemberStream:
            return ArchiveStreamImpl._verified(self)
        refresh = self._reader._level_refresh_fn
        if refresh is not None:
            refresh()
        return self._small_member.verified

    @override
    def _verifiable(self) -> Verification:
        if type(self) is not SmallMemberStream:
            return ArchiveStreamImpl._verifiable(self)
        refresh = self._reader._level_refresh_fn
        if refresh is not None:
            refresh()
        return self._small_member.verifiable

    @override
    def _stored_level(self, fn: Callable[[], Any], *, verifiable: bool) -> Any:
        member = self._small_member
        return member.verifiable if verifiable else member.verified

    @override
    def __repr__(self) -> str:
        return f"<{type(self).__name__} name={self.name!r}>"

    @override
    def _note_interrupt(self, e: BaseException, before: int) -> None:
        """The bytes of the call did not reach the caller, so the next read serves them
        again, also as the ordinary stream (``ArchiveStreamImpl._settle``).

        Like ``ArchiveStreamImpl._note_interrupt``, it runs after the call claim was let
        go, so another thread's call in these few lines can leave the count and the
        position of ``_loaded`` apart. Accepted for the same reason."""
        with _BECOMING:
            if type(self) is not SmallMemberStream:
                ArchiveStreamImpl._note_interrupt(self, e, before)
            elif lost_bytes_on_interrupt(e):
                self._delivered = before
                if self._loaded is not None:
                    self._loaded.seek(before)

    def _fail_as_ordinary(self, error: Exception, *, in_open: bool) -> NoReturn:
        """Raise ``error``, which a read of the source raised, as the ordinary stream
        does in its open (``in_open``) or in a read. It keeps what that one keeps, so a
        later read raises again or goes on as that one's does.

        An interrupt does not come here: it leaves the stream as it was, and a later
        read starts again. The ordinary ZIP stream refuses that read, because its open
        was cut short; here nothing is left open."""
        SmallMemberStream._become_ordinary(self)
        if in_open:
            self._open_fn = None
            ArchiveStreamImpl._fail_open(self, error)
        ArchiveStreamImpl._fail_unless_closed(self, error)

    @override
    def return_failed_chunks(self) -> None:
        if type(self) is SmallMemberStream and (
            not self._reader._reads_small_members_whole
        ):
            # Only the ordinary stream can read here, and it takes the flag with it
            # (``_become_ordinary``), so a member the pass skips never builds one.
            self._returns_failed_chunks = True
            return
        # The one step has no way to return the bytes of a failed read.
        ArchiveStreamImpl.return_failed_chunks(self)

    @override
    def _close_scoped(self) -> None:
        # Nothing is open under it, and no read is owed a check.
        self._closing = True
        self._loaded = None
        io.RawIOBase.close(self)


class _KeptBytes(ReadOnlyIOStream):
    """The bytes ``loaded``, for an ordinary stream to read on from: refused once the
    caller closed ``source``, as :meth:`SmallMemberStream._serve` refuses them."""

    def __init__(self, loaded: _Loaded, source: ArchiveSource) -> None:
        self._loaded = loaded
        self._source = source

    @override
    def read(self, n: int = -1, /) -> bytes:
        at = self._loaded.tell()
        data = self._loaded.read(n)
        if data and self._source.caller_closed:
            self._loaded.seek(at)
            raise closed_source_error()
        return data

    @override
    def tell(self) -> int:
        return self._loaded.tell()

    @override
    def seekable(self) -> bool:
        return True

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        return self._loaded.seek(offset, whence)

    @override
    def close(self) -> None:
        self._loaded.close()
        super().close()


def _stand_in(
    stream: ArchiveStreamImpl, reader: BaseArchiveReader, loaded: _Loaded
) -> None:
    """Give ``stream``, unopened, the checked bytes ``loaded`` to read on from. The bytes
    first: after an interrupt on any line here, the stream has them or can still open."""
    source = reader._source
    stream._inner = cast(
        "BinaryIO", loaded if source is None else _KeptBytes(loaded, source)
    )
    # The step counted the bytes toward the decode ratio itself.
    stream._ratio = None
    level = stream._level
    level.checks_content = reader._SMALL_MEMBER_LEVEL is Verification.CHECKSUM
    level.ended_from_start = True
    stream._open_fn = None


#: What ``ArchiveStreamImpl.__init__`` sets on every stream, and the class defaults
#: that stand for "nothing opened, nothing checked".
_ORDINARY_STATE = (
    "_diagnostics_collector",
    "_diagnostics_scope",
    "_inner",
    "_level",
    "_member_name",
    "_open_fn",
    "_ratio",
    "_repeat_verdict",
    "_rewind_warning",
    "_size",
    "_stamp",
    "_translate",
    "_verifier",
)
for _name in _ORDINARY_STATE:
    setattr(SmallMemberStream, _name, _OrdinaryState(_name))
del _name

__all__ = ["SmallMemberOpenError", "SmallMemberStream"]
