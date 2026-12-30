"""The stream a pass hands out, which reads a small member in one step when it can.

A member stream carries a lot of state: locks, limits, a verifier, error records. For a
file of a few hundred bytes, building it costs several times the decode. This stream
starts with none of it. A first read that asks for the whole member decodes and checks
it in one step (``BaseArchiveReader._whole_small_member``) and returns the bytes. For
anything else (a smaller read, another call, a larger member, one that step does not
vouch for) it becomes the ordinary stream first
(:meth:`SmallMemberStream._become_ordinary`), class included, so ``ArchiveStreamImpl``
gives every other result and every error.
"""

from __future__ import annotations

import io
import sys
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NoReturn, cast

from archivey.internal.overrides import override
from archivey.internal.reader_state import LifecycleState, ReaderState
from archivey.internal.streams.archive_stream import ArchiveStreamImpl
from archivey.types import Verification

if TYPE_CHECKING:
    from archivey.internal.base_reader import BaseArchiveReader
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
        stream._become_ordinary()
        return getattr(stream, self._name)


class SmallMemberOpenError(Exception):
    """Carries ``error``, raised by a read of the source that the ordinary stream makes
    in its open, to ``BaseArchiveReader._whole_small_member``."""

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.error = error


class SmallMemberStream(ArchiveStreamImpl):
    """See the module docstring. Built by ``BaseArchiveReader._pass_member_stream``.

    ``ordinary`` builds the stream it becomes, unopened. The constructor does not call
    ``super().__init__``: what that one sets is an ``_OrdinaryState`` here.
    """

    def __init__(
        self,
        reader: BaseArchiveReader,
        member: ArchiveMember,
        ordinary: Callable[[], ArchiveStreamImpl],
    ) -> None:
        self._call_lock = threading.Lock()
        self._calls: ReaderState | None = reader._state
        self._reader = reader
        self._small_member = member
        self._ordinary = ordinary
        #: Whether the reads count toward the reader's decode ratio. Set by the pass.
        self._hold_to_ratio = False
        #: Whether the whole member was returned from memory: at its end, all checked.
        self._served = False
        #: The member's bytes, once a read asked for part of them.
        self._kept: io.BytesIO | None = None

    def _become_ordinary(self) -> None:
        """Turn into the ordinary stream of this member: its state, then its class."""
        with _BECOMING:
            if type(self) is not SmallMemberStream:
                return
            stream = self._ordinary()
            reader, member = self._reader, self._small_member
            stream._make_forward_only()
            stream._bind_reader(reader._state)
            level = stream._level
            level.member = member
            level.refresh = reader._level_refresh_fn
            if self._kept is not None:
                _stand_in(stream, reader, member, self._kept)
            elif self._served:
                _stand_at_end(stream, reader, member)
            elif self._hold_to_ratio:
                from archivey.internal.base_reader import _data_owner

                reader._hold_to_ratio(stream, _data_owner(member), counted_as=member)
            for name, value in stream.__dict__.items():
                # What this stream already has stands: its claim, its close.
                self.__dict__.setdefault(name, value)
            # Its finalizer has nothing to close: the state is this stream's now.
            stream._close_pending = True
            cast("Any", self).__class__ = ArchiveStreamImpl

    @override
    def readline(self, size: int | None = -1, /) -> bytes:
        line = SmallMemberStream._read_part(self, io.BytesIO.readline, size)
        if line is not None:
            return line
        SmallMemberStream._become_ordinary(self)
        return ArchiveStreamImpl.readline(self, size)

    def _read_part(
        self, read: Callable[[io.BytesIO, int], bytes], n: int | None
    ) -> bytes | None:
        """``read(kept bytes, n)``, the member decoded whole first; ``None`` for the
        ordinary stream to do it."""
        if n is None:
            n = -1
        member = self._small_member
        size = member.size
        if (
            type(n) is not int
            or not -sys.maxsize - 1 <= n <= sys.maxsize
            or size is None
            or not 0 < size <= self._reader._SMALL_MEMBER_KEEP
            or self._served
        ):
            return None
        calls = self._calls
        assert calls is not None
        if not self._call_lock.acquire(False):
            return None
        out: bytes | None = None
        try:
            if (
                type(self) is SmallMemberStream
                and not self._close_pending
                and calls.lifecycle is _OPEN
            ):
                kept = self._kept
                if kept is None and n != 0:
                    kept = SmallMemberStream._keep_whole(self)
                if kept is not None and type(self) is SmallMemberStream:
                    before = self._delivered
                    out = read(kept, n)
                    self._delivered = after = before + len(out)
                    if after == size and out:
                        self._reader._small_member_checked(member)
                if calls.lifecycle is not _OPEN:
                    self._stop_if_closed(calls, "read()")
        except BaseException as e:
            self._release(e)
            raise
        self._release()
        return out

    def _keep_whole(self) -> io.BytesIO | None:
        data = self._reader._whole_small_member(
            self._small_member,
            hold_to_ratio=self._hold_to_ratio,
            stream=self,
            whole=False,
        )
        if data is None:
            return None
        kept = io.BytesIO(data)
        with _BECOMING:
            self._kept = kept
            if type(self) is not SmallMemberStream:
                _stand_in(self, self._reader, self._small_member, kept)
        return kept

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        if self._kept is not None or not SmallMemberStream._asks_for_all(self, n):
            data = SmallMemberStream._read_part(self, io.BytesIO.read, n)
            if data is not None:
                return data
        else:
            calls = self._calls
            assert calls is not None
            if self._call_lock.acquire(False):
                data: bytes | None = None
                try:
                    if (
                        type(self) is SmallMemberStream
                        and not self._close_pending
                        and calls.lifecycle is _OPEN
                    ):
                        data = SmallMemberStream._read_whole(self)
                        if calls.lifecycle is not _OPEN:
                            self._stop_if_closed(calls, "read()")
                except BaseException as e:
                    self._release(e)
                    raise
                self._release()
                if data is not None:
                    return data
        # A smaller read, a member that step does not vouch for, a closed stream, or
        # one in another call: the ordinary stream reads it from the start, or refuses
        # with its own error. The methods here are called through the class, because the
        # stream may turn ordinary during this call (``_read_whole``).
        SmallMemberStream._become_ordinary(self)
        return ArchiveStreamImpl.read(self, n)

    def _asks_for_all(self, n: object) -> bool:
        """Whether ``read(n)`` returns all that is left, so one step can serve it."""
        if n is None:
            return True
        if type(n) is not int:
            return False
        size = self._small_member.size
        # A size past ``Py_ssize_t`` is refused by the ordinary read
        # (``check_read_size``).
        return -sys.maxsize - 1 <= n < 0 or (
            size is not None and sys.maxsize >= n >= size > 0
        )

    def _read_whole(self) -> bytes | None:
        """The member's bytes on the first read, then the end of the data; ``None``
        for the ordinary stream to read them. Holds the call claim.

        The stream can become ordinary meanwhile: a callback of the read, or another
        thread, asks for its ``name``. Then the ordinary state learns here that the
        bytes are out, before anything else can read."""
        if self._served:
            return b""
        data = self._reader._whole_small_member(
            self._small_member, hold_to_ratio=self._hold_to_ratio, stream=self
        )
        if data is not None:
            with _BECOMING:
                self._served = True
                self._delivered = len(data)
                if type(self) is not SmallMemberStream:
                    _stand_at_end(self, self._reader, self._small_member)
        return data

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
    def _close_scoped(self) -> None:
        # Nothing is open under it, and no read is owed a check.
        self._closing = True
        self._kept = None
        io.RawIOBase.close(self)


def _stand_in(
    stream: ArchiveStreamImpl,
    reader: BaseArchiveReader,
    member: ArchiveMember,
    kept: io.BytesIO,
) -> None:
    """Give ``stream``, unopened, the checked bytes ``kept`` to read on from."""
    stream._open_fn = None
    stream._inner = kept
    stream._ratio = None
    level = stream._level
    level.checks_content = reader._SMALL_MEMBER_LEVEL is Verification.CHECKSUM
    level.ended_from_start = kept.tell() == member.size


def _stand_at_end(
    stream: ArchiveStreamImpl, reader: BaseArchiveReader, member: ArchiveMember
) -> None:
    """Put ``stream``, unopened, at the end of ``member``, whose bytes the caller has.

    Nothing is left to open, and nothing can read the bytes again (a pass's stream does
    not seek), so zeros of their length stand in for them."""
    assert member.size is not None and stream._inner is None
    stream._open_fn = None
    stream._inner = io.BytesIO(bytes(member.size))
    stream._inner.seek(0, io.SEEK_END)
    # The step counted the bytes toward the decode ratio itself.
    stream._ratio = None
    level = stream._level
    level.checks_content = reader._SMALL_MEMBER_LEVEL is Verification.CHECKSUM
    level.ended_from_start = True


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
