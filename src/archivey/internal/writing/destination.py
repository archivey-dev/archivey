"""Where a writer's bytes go, and what is left there when the write fails.

A path is written under a temporary name beside it and moved into place only when the
write succeeded, so a failure leaves whatever was at the path untouched. A stream, a
device or a named pipe takes the bytes as they come: nothing can be taken back, so the
format's own writer leaves output that readers refuse (``WriteBackend.poison``).
"""

from __future__ import annotations

import contextlib
import io
import os
import secrets
import stat
import unicodedata
from typing import TYPE_CHECKING, Protocol, cast

from archivey.exceptions import (
    StreamNotSeekableError,
    _UsageTypeError,
    _UsageValueError,
)
from archivey.internal.arg_checks import check_path_not_empty, describe_value
from archivey.internal.enum_args import coerce_enum
from archivey.internal.overrides import override
from archivey.internal.writing.exclusive_rename import rename_exclusive
from archivey.terminal import quoted
from archivey.types import OverwritePolicy

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

if TYPE_CHECKING:
    from pathlib import Path
    from typing import BinaryIO


class Sink(Protocol):
    """Takes bytes in order. The destination itself, or a compressor in front of it."""

    def write(self, data: bytes, /) -> None: ...


class Destination:
    """The base of the two kinds.

    Making one puts nothing on the disk; ``open`` does. Whoever made it calls
    ``discard`` when anything raises from ``open`` on, ``commit`` included, until it has
    handed the destination to an object that does so. ``discard`` can be called again,
    and after ``commit``, where it changes nothing."""

    name: str | None = None
    #: ``(st_dev, st_ino)`` of the file the output is in, when it is one. Under no name
    #: may it be packed into itself.
    identity: tuple[int, int] | None = None
    #: Whether a failed write disappears, so that nothing has to be made unreadable.
    vanishes = False

    def is_own(self, identity: tuple[int, int] | None, path: str) -> bool:
        """Whether the file on disk at ``path`` is the output."""
        return identity is not None and identity == self.identity

    def replaces(self, file: Path | tuple[int, int]) -> bool:
        """Whether finishing the output removes ``file``, a path or the ``(st_dev,
        st_ino)`` of an open file."""
        return False

    def open(self) -> None:
        """Called once, before the first ``write``."""

    def write(self, data: bytes, /) -> None:
        raise NotImplementedError

    def allow_patch(self, what: str) -> None:
        """Called before the first ``write`` for a format that calls ``patch``. Raises
        when the output, a ``what``, cannot be sought."""

    def patch(self, data: bytes) -> None:
        """Replace the first bytes of the output, which were written before. The next
        ``write`` goes on at its end."""
        raise NotImplementedError

    def commit(self) -> None:
        raise NotImplementedError

    def discard(self) -> None:
        raise NotImplementedError


def _write_all(stream: BinaryIO, data: bytes) -> None:
    """Write every byte, through a raw stream that takes only part at a time too."""
    view = memoryview(data)
    raw = isinstance(stream, io.RawIOBase)
    while view:
        written = stream.write(view)
        if written is None:
            if raw:
                raise BlockingIOError(
                    "The destination is in non-blocking mode and took no bytes"
                )
            return  # A minimal stream object that returns nothing took it all.
        if not 0 < written <= len(view):
            raise OSError(f"The destination's write() returned {written}")
        view = view[written:]


def _appends(stream: BinaryIO) -> bool:
    """Whether every write goes to the end of a file, wherever the stream was sought.
    Not every stream shows it, so ``patch`` looks at where its write went too."""
    if "a" in str(getattr(stream, "mode", "")):
        return True
    if fcntl is None:
        return False
    try:  # A shell's ``>>`` shows only here.
        return bool(fcntl.fcntl(stream.fileno(), fcntl.F_GETFL) & os.O_APPEND)
    except (AttributeError, OSError, ValueError, TypeError):
        return False


class StreamDestination(Destination):
    """A stream of the caller's. It is flushed and never closed or read, and sought
    only by ``patch``."""

    _start = 0

    def __init__(self, stream: BinaryIO, *, owned: bool = False) -> None:
        self._stream = stream
        self._owned = owned
        name = getattr(stream, "name", None)
        self.name = name if isinstance(name, str) else None
        try:
            self.identity = _identity(stream.fileno())
        except (AttributeError, OSError, ValueError, TypeError):
            pass  # Not a file of this machine.

    @override
    def write(self, data: bytes, /) -> None:
        _write_all(self._stream, data)

    def _flush(self) -> None:
        flush = getattr(self._stream, "flush", None)
        if flush is not None:
            flush()

    @override
    def allow_patch(self, what: str) -> None:
        reason = "cannot seek"
        try:
            if self._stream.seekable():
                if not _appends(self._stream):
                    # It need not be empty: the output starts where the stream is.
                    self._start = self._stream.tell()
                    return
                reason = "appends whatever is written to the end of its file"
        except (AttributeError, OSError, ValueError):
            pass
        raise StreamNotSeekableError(
            f"Writing a {what} ends at its first bytes, which say where the index is, "
            f"and this stream {reason}. Write it to a path, or choose ZIP or TAR."
        )

    @override
    def patch(self, data: bytes) -> None:
        end = self._stream.tell()
        # A buffered stream writes what it holds before it seeks. A full disk has to
        # come out as that, and not as a stream that cannot seek.
        self._flush()
        try:
            self._stream.seek(self._start)
        except OSError as error:
            raise StreamNotSeekableError(
                "This stream says that it can seek, but it refused to go back to the "
                "start of the archive. Write it to a path, or choose ZIP or TAR."
            ) from error
        _write_all(self._stream, data)
        self._flush()  # Only then does a buffered stream say where the write went.
        if self._stream.tell() != self._start + len(data):
            raise StreamNotSeekableError(
                "This stream appends whatever is written to the end of its file, so "
                "the start of the archive cannot be filled in. Write it to a path, or "
                "choose ZIP or TAR."
            )
        self._stream.seek(end)

    @override
    def commit(self) -> None:
        self._flush()
        if self._owned:
            self._stream.close()

    @override
    def discard(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            self.commit()


class PathDestination(Destination):
    """A file, written beside its final path and renamed onto it at the end."""

    vanishes = True
    _file: BinaryIO | None = None
    #: The hidden file, from just before it is made.
    _tmp = ""

    def __init__(self, path: str, *, replace: bool) -> None:
        self.name = path
        self._replace = replace
        # Through a symlink, as ``open(path, "wb")`` writes: the link stays a link.
        self._path = os.path.realpath(path)
        self._old = _identity(self._path)

    @override
    def open(self) -> None:
        folder, base = os.path.split(self._path)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        mode = 0o666
        if self._replace:
            # The file being replaced can be private, so the new one is from the start.
            with contextlib.suppress(OSError):
                mode &= os.stat(self._path).st_mode
        while True:
            # The base is cut so that a name near the file system's limit still fits.
            self._tmp = os.path.join(
                folder, f".{base[:40]}.{secrets.token_hex(6)}.archivey-tmp"
            )
            try:
                # Less the umask, as ``open()`` does for a new file.
                fd = os.open(self._tmp, flags, mode)
                break
            except FileExistsError:
                self._tmp = ""  # Another program's file.
        self._file = os.fdopen(fd, "wb")
        self.identity = _identity(fd)

    @override
    def is_own(self, identity: tuple[int, int] | None, path: str) -> bool:
        if super().is_own(identity, path):
            return True
        # The file that the output replaces. Another hard link to it keeps the old
        # contents, so that one is a file like any other.
        return (
            identity is not None
            and identity == self._old
            and _same_entry(path, self._path)
        )

    @override
    def replaces(self, file: Path | tuple[int, int]) -> bool:
        if self._old is None:
            return False
        if isinstance(file, tuple):
            # An open file does not say which of its names it was opened by.
            return file == self._old
        path = os.path.realpath(file)
        return _identity(path) == self._old and _same_entry(path, self._path)

    @override
    def write(self, data: bytes, /) -> None:
        assert self._file is not None
        self._file.write(data)

    @override
    def patch(self, data: bytes) -> None:
        assert self._file is not None
        end = self._file.tell()
        self._file.seek(0)
        self._file.write(data)
        self._file.seek(end)

    @override
    def commit(self) -> None:
        assert self._file is not None
        if self._replace:
            # Else a power cut just after could leave neither the old file nor all of
            # the new one: a rename can reach the disk before the data does.
            self._file.flush()
            os.fsync(self._file.fileno())
        self._file.close()
        self._move()

    def _move(self) -> None:
        if self._replace:
            with contextlib.suppress(OSError):
                # The replaced file's permissions stay, as writing into it keeps them.
                os.chmod(self._tmp, stat.S_IMODE(os.stat(self._path).st_mode))
            os.replace(self._tmp, self._path)
            return
        # A file that appeared meanwhile must survive. A hard link refuses a taken name
        # in one step; so does a rename on Windows.
        if os.name == "nt":
            os.rename(self._tmp, self._path)
            return
        try:
            os.link(self._tmp, self._path)
        except FileExistsError:
            raise _exists_error(self._path) from None
        except OSError:  # A file system without hard links, such as FAT.
            self._move_without_links()
        else:
            os.unlink(self._tmp)

    def _move_without_links(self) -> None:
        try:
            rename_exclusive(self._tmp, self._path)
        except FileExistsError:
            raise _exists_error(self._path) from None
        except OSError:  # No such call here, or not on this file system.
            self._claim_and_move()

    def _claim_and_move(self) -> None:
        """Take the final name with an empty file, then rename onto that file.

        Creating the name refuses a taken one in one step. What is left open is a
        program that replaces the empty file between the check below and the rename:
        its file is lost."""
        try:
            fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise _exists_error(self._path) from None
        try:
            if not self._is_at_path(fd):
                raise _exists_error(self._path)
            os.replace(self._tmp, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                if self._is_at_path(fd):
                    os.unlink(self._path)
            raise
        finally:
            # Open until here: FAT numbers a file anew once nobody has it open.
            os.close(fd)

    def _is_at_path(self, fd: int) -> bool:
        """Whether the final name is still the file that ``fd`` has open."""
        try:
            return os.path.samestat(os.fstat(fd), os.lstat(self._path))
        except FileNotFoundError:
            return False

    @override
    def discard(self) -> None:
        if self._file is not None:
            with contextlib.suppress(OSError):
                self._file.close()
        if self._tmp:
            with contextlib.suppress(OSError):
                os.unlink(self._tmp)


def _identity(file: int | str) -> tuple[int, int] | None:
    with contextlib.suppress(FileNotFoundError):
        st = os.stat(file)
        if st.st_ino:
            return st.st_dev, st.st_ino
    return None


def _same_entry(listed: str, typed: str) -> bool:
    """Whether ``typed`` reaches the entry of a folder that was ``listed``, given that
    both are the same file. They can still be two hard links to it."""
    folder, name = os.path.split(listed)
    typed_folder, typed_name = os.path.split(typed)
    try:
        if not os.path.samefile(folder or ".", typed_folder or "."):
            return False
        if name == typed_name:
            return True
        # A file system that ignores case lists the one spelling it has.
        return _folded(name) == _folded(typed_name) and typed_name not in os.listdir(
            folder or "."
        )
    except OSError:  # The folder is gone.
        return False


def _folded(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _exists_error(path: str) -> FileExistsError:
    return FileExistsError(
        f'{quoted(path)} already exists. Pass overwrite="replace" to replace it.'
    )


def coerce_overwrite(value: object, *, call: str) -> bool:
    """Whether ``overwrite=`` replaces an existing file."""
    policy = coerce_enum(value, OverwritePolicy, call=call, param="overwrite=")
    if policy not in (OverwritePolicy.ERROR, OverwritePolicy.REPLACE):
        raise _UsageValueError(
            f'{call} takes overwrite="error" or "replace", but got {policy.value!r}.'
        )
    return policy is OverwritePolicy.REPLACE


def destination_path(value: object, *, call: str) -> str | None:
    """``value`` as a path, or ``None`` for a stream. Anything else is refused."""
    if isinstance(value, (str, os.PathLike)):
        check_path_not_empty(value, call=call)
        path = os.fspath(value)
        if isinstance(path, str):
            return path
    elif isinstance(value, io.TextIOBase):
        raise _UsageTypeError(
            f"{call} needs a binary stream, but got a text one. Open the file with "
            f'"wb", or pass sys.stdout.buffer instead of sys.stdout.'
        )
    elif not isinstance(value, type) and callable(getattr(value, "write", None)):
        return None
    raise _UsageTypeError(
        f"{call} writes to a path or a writable binary stream, but got "
        f"{describe_value(value)}."
    )


def make_destination(dest: object, *, replace: bool, call: str) -> Destination:
    """The destination for ``dest``, which :func:`destination_path` accepted, not yet
    opened."""
    path = destination_path(dest, call=call)
    if path is None:
        return StreamDestination(cast("BinaryIO", dest))
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        if not replace and os.path.lexists(path):
            raise _exists_error(path) from None  # A dangling symlink.
    else:
        if stat.S_ISDIR(mode):
            raise IsADirectoryError(f"{quoted(path)} is a folder")
        if not stat.S_ISREG(mode):
            # /dev/stdout, /dev/null or a named pipe: renaming a file onto it would
            # replace the device.
            stream = open(path, "wb")  # noqa: SIM115 - closed by the destination
            destination = StreamDestination(stream, owned=True)
            destination.name = path
            return destination
        if not replace:
            raise _exists_error(path)
    return PathDestination(path, replace=replace)
