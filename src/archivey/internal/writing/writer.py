"""The writer behind :class:`archivey.writing.ArchiveWriter`: order, sizes and failure.

One rule runs through it: the archive is finished only when every member that was begun
was also completed. A member that fails before its first byte is written leaves the
writer usable. One that fails later ends it for good, whatever the caller catches.
"""

from __future__ import annotations

import itertools
import os
import threading
import warnings
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from archivey.exceptions import (
    ArchiveyUsageError,
    UnsupportedFeatureError,
    _UsageTypeError,
    _UsageValueError,
)
from archivey.internal.arg_checks import describe_value
from archivey.internal.writing.names import encode_name, unsafe_on_windows
from archivey.terminal import quoted
from archivey.types import MemberType

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from types import TracebackType
    from typing import BinaryIO

    from typing_extensions import Buffer

    from archivey.internal.writing.backend import WriteBackend
    from archivey.internal.writing.encoders import EncodedOutput
    from archivey.types import ArchiveMember, CompressionAlgorithm

CHUNK = 1 << 20


def bytes_chunks(data: object, *, call: str) -> tuple[int, Iterator[bytes]]:
    """The size of a bytes-like object and its pieces, of at most :data:`CHUNK`."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        try:
            data = memoryview(cast("Buffer", data))
        except TypeError:
            raise _UsageTypeError(
                f"{call} takes bytes, but got {describe_value(data)}."
            ) from None
    view = memoryview(data)
    if not view.c_contiguous:
        view = memoryview(view.tobytes())
    view = view.cast("B") if view.nbytes else memoryview(b"")
    return len(view), (
        bytes(view[at : at + CHUNK]) for at in range(0, len(view), CHUNK)
    )


def stream_chunks(stream: BinaryIO, *, call: str) -> Iterator[bytes]:
    """The pieces a caller's stream gives until its end."""
    while True:
        data = stream.read(CHUNK)
        if data is None:
            raise BlockingIOError("The member's stream is non-blocking and had no data")
        if isinstance(data, str):
            raise _UsageTypeError(
                f'{call} needs a binary stream, but got a text one. Open it with "rb".'
            )
        if not data:
            return
        yield bytes(data)


def _read_ahead(chunks: Iterator[bytes], most: int) -> tuple[list[bytes], bool]:
    """The first pieces, until they are more than ``most`` bytes, and whether they are
    all there is."""
    pieces: list[bytes] = []
    got = 0
    while got <= most:
        piece = next(chunks, b"")
        if not piece:
            return pieces, True
        pieces.append(piece)
        got += len(piece)
    return pieces, False


def reproducible_time() -> datetime:
    """``SOURCE_DATE_EPOCH``, or the first moment every format can store."""
    value = os.environ.get("SOURCE_DATE_EPOCH")
    if value is None:
        return datetime(1980, 1, 1, tzinfo=UTC)
    try:
        return datetime.fromtimestamp(int(value), UTC)
    except (ValueError, OverflowError, OSError):
        raise _UsageValueError(
            f"SOURCE_DATE_EPOCH must be a number of seconds since 1970, but it is "
            f"{quoted(value)}."
        ) from None


class MemberWriter:
    """Runs members through a :class:`WriteBackend`, one at a time."""

    def __init__(
        self,
        backend: WriteBackend,
        output: EncodedOutput,
        *,
        reproducible: bool,
        report_dropped: Callable[[ArchiveMember, tuple[str, ...]], None],
        report_name: Callable[[ArchiveMember, str | None, MemberType | None], None],
    ) -> None:
        self.backend = backend
        self.output = output
        self._time = reproducible_time() if reproducible else None
        self._report_dropped = report_dropped
        #: Gets why a name that is kept anyway is unsafe, and the type of an earlier
        #: member it repeats.
        self._report_name = report_name
        #: By the bytes a name is stored as: two strings can give the same.
        self._types: dict[bytes, MemberType] = {}
        self._lock = threading.Lock()
        #: ``output.taken`` after the last whole member.
        self._boundary = 0
        self._failure: BaseException | None = None
        self._state = "open"

    # -- the state every call checks ---------------------------------------------------

    def __enter__(self) -> None:
        # Not a wait: a second call can come from the member's own stream or from a
        # diagnostic callback, where waiting would never end.
        if not self._lock.acquire(blocking=False):
            raise ArchiveyUsageError(
                "This ArchiveWriter is busy with another call. Add members one at a "
                "time, and not from inside a stream or callback the writer is using."
            )

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._lock.release()

    def check_open(self) -> None:
        if self._failure is not None:
            raise ArchiveyUsageError(
                "This ArchiveWriter failed while writing, so its archive cannot be "
                "completed. Start a new one."
            ) from self._failure
        if self._state != "open":
            raise ArchiveyUsageError("This ArchiveWriter is closed.")

    def _fail(self, exc: BaseException) -> None:
        self._failure = exc
        self._state = "failed"
        self._abandon()

    def _abandon(self) -> None:
        try:
            between = self.output.taken == self._boundary
            if between and not self.output.destination.vanishes:
                self.backend.poison()
        except (OSError, ValueError):
            pass  # The destination is what failed: nothing more can be written to it.
        finally:
            self.output.abandon()

    # -- members -----------------------------------------------------------------------

    def add(
        self,
        member: ArchiveMember,
        chunks: Iterator[bytes],
        size: int | None,
        *,
        compression: CompressionAlgorithm | None,
        level: object,
        call: str,
        names_from_archive: bool = False,
        read_ahead: int = 0,
        size_error: Callable[[str], Exception] = _UsageValueError,
    ) -> None:
        """Write one member. ``size`` is ``None`` when it is not known. A member of up
        to ``read_ahead`` bytes is read whole before any of it is written."""
        with self:
            self.check_open()
            key = _key(member.name)
            if not names_from_archive and key in self._types:
                raise _UsageValueError(
                    f"{call} got the name {quoted(member.name)} a second time."
                )
            refusal = _nul_refusal(member) or self.backend.refusal(member)
            if refusal is not None:
                raise UnsupportedFeatureError(
                    f"Cannot write {quoted(member.name)}: {refusal}.",
                    member_name=member.name,
                )
            if (
                member.type is MemberType.HARDLINK
                and self._types.get(_key(member.link_target or "", what="link target"))
                # An earlier hard link is one more name of a file.
                not in (MemberType.FILE, MemberType.HARDLINK)
            ):
                text = (
                    f"The hard link {quoted(member.name)} must point at a file added "
                    f"before it, and {quoted(member.link_target or '')} is not one."
                )
                if names_from_archive:  # A defect of the source, not of the call.
                    raise UnsupportedFeatureError(text, member_name=member.name)
                raise _UsageValueError(text)
            if self._time is not None:
                member = _reproducible(member, self._time)
            # At least one piece is read before the header is written, so that a source
            # that cannot be read at all costs only its own member.
            first, ended = _read_ahead(chunks, read_ahead)
            if size is not None:
                got = sum(map(len, first))
                _check_size(member.name, got, size, size_error)
                if ended and got < size:
                    raise _short(member.name, got, size, size_error)
            chunks = itertools.chain(first, chunks)
            if names_from_archive:
                unsafe = unsafe_on_windows(member.name)
                earlier = self._types.get(key)
                if earlier is MemberType.DIRECTORY and member.type is earlier:
                    earlier = None  # Every reader makes one folder of the two.
                if unsafe is not None or earlier is not None:
                    self._report_name(member, unsafe, earlier)
            dropped = self.backend.dropped(member)
            if dropped:
                self._report_dropped(member, dropped)
            begun = False
            try:
                self.backend.begin(member, size, compression=compression, level=level)
                begun = True
                self._write_data(member, chunks, size, size_error)
            except BaseException as exc:
                if begun or self.output.taken != self._boundary:
                    self._fail(exc)
                raise
            self._boundary = self.output.taken
            self._types[key] = member.type

    def _write_data(
        self,
        member: ArchiveMember,
        chunks: Iterator[bytes],
        size: int | None,
        size_error: Callable[[str], Exception],
    ) -> None:
        done = 0
        held = b""
        # One piece is always held back. A source that checks itself does so at its end,
        # and a member whose check failed must not be complete in the output.
        for chunk in chunks:
            done += len(held)
            # Checked before the held piece goes out: a member that gives too much must
            # not be left complete either.
            if size is not None:
                _check_size(member.name, done + len(chunk), size, size_error)
            if held:
                self.backend.data(held)
            held = chunk
        if size is not None and done + len(held) != size:
            raise _short(member.name, done + len(held), size, size_error)
        if held:
            self.backend.data(held)
        self.backend.end()

    # -- the end -----------------------------------------------------------------------

    def close(self) -> None:
        with self:
            if self._state == "closed":
                return
            self.check_open()
            try:
                self.backend.finish()
            except BaseException as exc:
                self._fail(exc)
                raise
            try:
                self.output.finish()
            except BaseException as exc:
                self._failure = exc
                self._state = "failed"
                raise
            self._state = "closed"

    def abort(self) -> None:
        with self:
            if self._state == "open":
                self._state = "closed"
                self._abandon()

    @property
    def is_open(self) -> bool:
        return self._state == "open"

    def warn_unclosed(self, owner: object) -> None:
        """For ``__del__``: an unclosed writer is abandoned, never finished."""
        if self.is_open:
            warnings.warn(f"unclosed {owner!r}", ResourceWarning, source=owner)
            self.abort()


def _key(name: str, *, what: str = "name") -> bytes:
    return encode_name(name.rstrip("/"), what=what)


def _nul_refusal(member: ArchiveMember) -> str | None:
    """Readers end a name at its first NUL, so one that holds it would be read as
    another name. Only a crafted archive has one to pass on."""
    if "\0" in member.name:
        return "its name holds a NUL character"
    if member.is_link and "\0" in (member.link_target or ""):
        return "its link target holds a NUL character"
    return None


def _check_size(
    name: str, got: int, size: int, error: Callable[[str], Exception]
) -> None:
    if got > size:
        raise error(f"{quoted(name)} has more than the {size} bytes announced for it.")


def _short(
    name: str, got: int, size: int, error: Callable[[str], Exception]
) -> Exception:
    return error(f"{quoted(name)} ended after {got} of the {size} bytes announced.")


def _reproducible(member: ArchiveMember, moment: datetime) -> ArchiveMember:
    """``member`` without what differs between two machines packing the same files."""
    is_dir = member.type is MemberType.DIRECTORY
    executable = member.mode is not None and member.mode & 0o100
    # The backend gives a hard link with no mode of its own that of its file.
    unset = member.type is MemberType.HARDLINK and member.mode is None
    return member.replace(
        modified=moment,
        accessed=None,
        created=None,
        ctime=None,
        uid=0,
        gid=0,
        uname=None,
        gname=None,
        windows_attrs=None,
        # A symlink's own mode means nothing on Linux, where it always reads as 0777.
        mode=None
        if unset
        else 0o777
        if member.type is MemberType.SYMLINK
        else 0o755
        if is_dir or executable
        else 0o644,
    )
