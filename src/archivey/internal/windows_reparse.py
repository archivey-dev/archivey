"""Parsing for the Windows ``REPARSE_DATA_BUFFER`` that archivers store as member data.

A Windows symlink and an NTFS junction are both *reparse points*, and the file
attribute that marks them (``FILE_ATTRIBUTE_REPARSE_POINT``) is the same for both.
What separates them is the **reparse tag**, and the tag does not live in any archive
header: it is the first field of the reparse data buffer, which archivers store as
the member's *content*. So a junction is recognised the same way a symlink target is
read — from the member's data — which is why both backends do this from
``_ensure_link_target`` rather than while listing.

Measured against archives built on a Windows runner (see
``tests/fixtures/external/README.md``): 7-Zip stores this buffer for a **file**
reparse point, and stores **nothing** for a directory one. A junction is always a
directory reparse point, so 7-Zip's output never carries a junction's tag or its
target — the parser below is correct and simply never sees one from that writer.
"""

from __future__ import annotations

import errno
import os
import re
import stat
import struct
import sys
from dataclasses import dataclass

from archivey.internal.long_paths import long_path

__all__ = [
    "FILE_ATTRIBUTE_REPARSE_POINT",
    "IO_REPARSE_TAG_MOUNT_POINT",
    "IO_REPARSE_TAG_SYMLINK",
    "REPARSE_HEADER_BYTES",
    "ReparsePoint",
    "create_junction",
    "entry_is_junction",
    "is_junction",
    "is_link",
    "junction_reparse_data",
    "normalize_windows_link_target",
    "parse_reparse_data",
    "reparse_payload_length",
    "shorten_reparse_data",
]

# winnt.h: the attribute bit shared by every reparse point, symlink and junction alike.
FILE_ATTRIBUTE_REPARSE_POINT = 0x400

# winnt.h reparse tags. Only these two name a link a filesystem user would recognise;
# every other tag (deduplication, cloud placeholders, WSL sockets, …) describes a file
# whose content is not a link target at all, so the parser declines them.
IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003  # junction
IO_REPARSE_TAG_SYMLINK = 0xA000000C


def is_junction(st: os.stat_result) -> bool:
    """True if ``st``, an ``lstat`` result, is of a Windows NTFS junction: its reparse
    tag says so (``st_reparse_tag``, set on Windows only, on every supported Python).
    ``os.lstat`` reports a junction as a directory, and ``os.path.isjunction`` only
    exists on Python 3.12+. On every other platform, where junctions don't exist, this
    returns False."""
    return getattr(st, "st_reparse_tag", 0) == IO_REPARSE_TAG_MOUNT_POINT


def entry_is_junction(entry: os.DirEntry[str], st: os.stat_result) -> bool:
    """True if a scandir entry is a Windows NTFS junction.

    ``st`` is the entry's ``stat(follow_symlinks=False)``. ``os.DirEntry.is_junction()``
    only exists on Python 3.12+; before it, ``is_junction(st)`` answers.
    """
    entry_says = getattr(entry, "is_junction", None)
    if entry_says is not None:
        return bool(entry_says())
    return is_junction(st)


# How ``os.readlink`` spells the target of a mounted volume: the volume's root. A path
# below the root is the target of a junction.
_VOLUME_ROOT = re.compile(r"\\\\\?\\Volume\{[^}]*\}\\?")


def is_link(path: str | os.PathLike[str], st: os.stat_result) -> bool:
    """Whether the entry at ``path`` (``st`` its ``lstat``) is a symlink, or a Windows
    junction, which extraction treats as a symlink to a directory.

    A volume mounted in a folder has a junction's tag too. It is a directory here, as
    a mount point is on POSIX: removing that entry would unmount the volume. So is an
    entry whose target cannot be read, as it may be a mounted volume."""
    if stat.S_ISLNK(st.st_mode):
        return True
    if not is_junction(st):
        return False
    try:
        target = os.readlink(long_path(path))
    except OSError:
        return False
    return _VOLUME_ROOT.fullmatch(target) is None


# REPARSE_DATA_BUFFER: ULONG ReparseTag, USHORT ReparseDataLength, USHORT Reserved.
_HEADER = struct.Struct("<IHH")
# A caller reads this much first, then the payload length it declares
# (`reparse_payload_length`), which the 16-bit field keeps to 0xFFFF.
REPARSE_HEADER_BYTES = _HEADER.size
# Both tags' payloads open with the same four offsets, in bytes, into PathBuffer.
_NAMES = struct.Struct("<HHHH")
# winnt.h MAXIMUM_REPARSE_DATA_BUFFER_SIZE: the largest buffer Windows stores.
_MAX_REPARSE_BYTES = 16 * 1024
# A SYMLINK payload has an extra ULONG Flags before PathBuffer; MOUNT_POINT has none.
_SYMLINK_FLAGS_SIZE = 4

# The NT object-manager prefix on a substitute name ("\??\C:\dir"), and the Win32
# long-path one ("\\?\C:\dir"), after ``\`` has become ``/``. Each is how Windows
# names the target and is meaningless as a path, so it is stripped from a drive path.
# RAR 5.1 and later store a Windows link's target with ``/`` separators, so ``/??/`` is
# also how the prefix arrives from a RAR5 redirect record (unrar ``ExtractUnixLink50``).
_NT_PREFIXES = ("/??/", "//?/")
# What follows that prefix for a network target: "\??\UNC\server\share" names
# "\\server\share". Stripping the prefix alone would leave "UNC/server/share", a
# relative path to a directory called UNC.
_NT_UNC_PREFIX = "UNC/"
_DRIVE = re.compile("[A-Za-z]:")
# The prefix kept on what is neither, in its Win32 spelling: the name after it is in
# the device namespace ("Volume{guid}"), and reads as a relative path without it.
_WIN32_DEVICE_PREFIX = "//?/"


@dataclass(frozen=True)
class ReparsePoint:
    """A parsed reparse data buffer."""

    tag: int
    """The raw ``IO_REPARSE_TAG_*`` value."""

    target: str
    """Where the link points, with ``\\`` converted to ``/``.

    A reparse path buffer is always a Windows path, so a backslash in it is always a
    separator — unlike a stored member name, where it can be a literal character (see
    :func:`~archivey.internal.naming.resolve_link_target_name`). May be ``""`` when the
    writer stored a buffer with both names empty.
    """

    is_junction: bool
    """True for ``IO_REPARSE_TAG_MOUNT_POINT``."""


def normalize_windows_link_target(target: str) -> str:
    """A Windows link target as a ``/``-separated path, without the NT prefix.

    For the target of a Windows symlink or junction: a reparse buffer's name (ZIP, 7z)
    or a RAR5 redirect of type 2 or 3. Every ``\\`` becomes ``/``, as unrar's
    ``DosSlashToUnix`` does, because a Windows path never holds a literal backslash.
    Then a leading ``\\??\\`` or ``\\\\?\\`` is removed, and ``UNC\\`` after it
    becomes ``//``: ``\\??\\C:\\Windows`` gives ``C:/Windows`` and
    ``\\??\\UNC\\srv\\share`` gives ``//srv/share``. Any other name after the prefix
    is a device's, with no spelling without one: a junction to a mounted volume,
    ``\\??\\Volume{guid}\\``, gives ``//?/Volume{guid}/``, the Win32 form, and not the
    relative path ``Volume{guid}/``. An absolute result is kept as it is; extraction
    refuses it (``filters.check_universal``).

    A POSIX symlink target must not come here: there ``\\`` is an ordinary character.
    """
    target = target.replace("\\", "/")
    for prefix in _NT_PREFIXES:
        if target.startswith(prefix):
            rest = target[len(prefix) :]
            if rest[: len(_NT_UNC_PREFIX)].upper() == _NT_UNC_PREFIX:
                return "//" + rest[len(_NT_UNC_PREFIX) :]
            if _DRIVE.match(rest):
                return rest
            return _WIN32_DEVICE_PREFIX + rest
    return target


def junction_reparse_data(target: str) -> bytes:
    """The ``REPARSE_DATA_BUFFER`` of a junction to ``target``, an absolute path on a
    drive (``C:\\dir``). Raises ``OSError`` for any other target, which a junction
    cannot have or which this does not spell: a network path, a volume by its GUID, a
    path with a ``.`` or ``..`` component, which the substitute name does not resolve."""
    if re.fullmatch(r"[A-Za-z]:\\[^/]*", target) is None or not {".", ".."}.isdisjoint(
        target.split("\\")
    ):
        raise OSError(errno.EINVAL, "Not a target a junction can have", target)
    substitute = f"\\??\\{target}".encode("utf-16-le", errors="surrogatepass")
    printed = target.encode("utf-16-le", errors="surrogatepass")
    paths = substitute + b"\0\0" + printed + b"\0\0"
    # Before the names' lengths are packed, which must fit in 16 bits.
    if _HEADER.size + _NAMES.size + len(paths) > _MAX_REPARSE_BYTES:
        raise OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG), target)
    # The lengths leave out the NUL that ends each name; Windows requires both NULs.
    names = _NAMES.pack(0, len(substitute), len(substitute) + 2, len(printed))
    payload = names + paths
    return _HEADER.pack(IO_REPARSE_TAG_MOUNT_POINT, len(payload), 0) + payload


def create_junction(path: str | os.PathLike[str], target: str) -> None:
    """Create at ``path`` a Windows junction to ``target``, which need not exist. Needs
    no privilege, unlike a symlink. Raises ``OSError``, with nothing left at ``path``,
    when ``target`` is not one ``junction_reparse_data`` takes or the filesystem holds
    no junctions, and on every other platform.

    Python has no public call for this (``_winapi.CreateJunction`` is private, and
    refuses a target that does not exist), so it goes through :mod:`ctypes`."""
    if sys.platform != "win32":
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP), os.fspath(path))
    import ctypes
    from ctypes import wintypes

    data = junction_reparse_data(target)
    # pyrefly: ignore[missing-attribute]  # Windows-only; pyrefly ignores the guard
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    device_io_control = kernel32.DeviceIoControl
    device_io_control.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPDWORD,
        wintypes.LPVOID,
    )
    device_io_control.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    generic_write = 0x40000000
    open_existing = 3
    # A directory opens only with backup semantics; the reparse point is opened itself.
    flags = 0x02000000 | 0x00200000
    fsctl_set_reparse_point = 0x000900A4

    def failed() -> OSError:
        # pyrefly: ignore[missing-attribute]  # Windows-only, as above
        code = ctypes.get_last_error()
        # pyrefly: ignore[missing-attribute]  # Windows-only, as above
        return OSError(None, ctypes.FormatError(code), os.fspath(path), code)

    on_disk = os.fspath(long_path(path))
    # A junction is an empty directory given a reparse point.
    os.mkdir(on_disk)
    try:
        handle = create_file(
            on_disk, generic_write, 0, None, open_existing, flags, None
        )
        if handle in (None, wintypes.HANDLE(-1).value):
            raise failed()
        try:
            if not device_io_control(
                handle,
                fsctl_set_reparse_point,
                data,
                len(data),
                None,
                0,
                ctypes.byref(wintypes.DWORD()),
                None,
            ):
                raise failed()
        finally:
            close_handle(handle)
    except BaseException:
        os.rmdir(on_disk)
        raise


def _decode_path(buffer: bytes, offset: int, length: int) -> str:
    if length <= 0 or offset < 0 or offset + length > len(buffer):
        return ""
    # A name length is a byte count over UTF-16 code units, so an odd one is malformed,
    # not merely truncated — and `errors=` does not cover it: a trailing half code unit
    # raises whatever the handler is, `surrogatepass` included. Declining it keeps a
    # crafted archive from raising `UnicodeDecodeError` out of `members()`, and matches
    # what the out-of-bounds guard above already does with a length that does not
    # describe the bytes present. Decoding the even prefix instead would report a
    # truncated path as if the archive had named it.
    if length % 2:
        return ""
    # surrogatepass, not surrogateescape: the source is UTF-16 code units, and Windows
    # permits unpaired surrogates in a path. Replacing them would silently rewrite a
    # target; passing them through keeps the round trip honest.
    return buffer[offset : offset + length].decode("utf-16-le", errors="surrogatepass")


def reparse_payload_length(header: bytes) -> int:
    """Payload bytes a buffer opening with ``header`` declares; 0 if it is not a link one.

    ``header`` is the first :data:`REPARSE_HEADER_BYTES` of the member's data. Reading
    this many more gives :func:`parse_reparse_data` everything it looks at — a real
    symlink buffer is around a hundred bytes — so a reader never decodes more of a
    member than the buffer itself claims to be. A header that is short, or whose tag is
    not a symlink or a junction, declares nothing the parser would use.
    """
    if len(header) < _HEADER.size:
        return 0
    tag, data_length, _reserved = _HEADER.unpack_from(header, 0)
    if tag not in (IO_REPARSE_TAG_MOUNT_POINT, IO_REPARSE_TAG_SYMLINK):
        return 0
    return data_length


def parse_reparse_data(data: bytes) -> ReparsePoint | None:
    """Parse a ``REPARSE_DATA_BUFFER``, or return ``None`` when ``data`` is not one.

    ``None`` means "this is not a link buffer I understand": too short to hold the
    header and the name offsets, a declared payload length shorter than those offsets,
    data that runs on past the declared payload, or a tag that is not a symlink or a
    junction. What a reader does with ``None`` is
    decided in :meth:`~archivey.internal.base_reader.BaseArchiveReader._apply_reparse_data`.

    A truncated buffer, whose declared payload length runs past the end of ``data``,
    parses the bytes that are there: a name that falls outside them decodes as ``""``,
    so the result is a link with no target rather than ``None``.
    """
    names = _parse_names(data)
    if names is None:
        return None
    tag, target = names
    return ReparsePoint(
        tag=tag,
        target=normalize_windows_link_target(target),
        is_junction=tag == IO_REPARSE_TAG_MOUNT_POINT,
    )


def shorten_reparse_data(data: bytes, max_target_chars: int) -> bytes:
    """``data`` cut to what :func:`parse_reparse_data` uses of it, for a caller that
    keeps many: the parse of the result is the parse of ``data``.

    A buffer can hold 64 KiB around a name of a few bytes, or be no link buffer at all;
    one that is not a link buffer comes back as its first byte. A name of more than
    ``max_target_chars`` characters is cut, and stays longer than that when it is
    normalized: what is past the caller's cap says no more than that it is past it.
    """
    names = _parse_names(data)
    if names is None:
        return data[:1]
    tag, target = names
    # Normalizing takes at most 6 characters off a name.
    path = target[: max_target_chars + 8].encode("utf-16-le", errors="surrogatepass")
    flags = bytes(_SYMLINK_FLAGS_SIZE if tag == IO_REPARSE_TAG_SYMLINK else 0)
    payload = _NAMES.pack(0, 0, 0, len(path)) + flags + path
    return _HEADER.pack(tag, len(payload), 0) + payload


def _parse_names(data: bytes) -> tuple[int, str] | None:
    """The tag of a link buffer and the name it gives, as stored, or ``None``: the
    parse behind :func:`parse_reparse_data`."""
    if len(data) < _HEADER.size:
        return None
    tag, data_length, _reserved = _HEADER.unpack_from(data, 0)
    if tag not in (IO_REPARSE_TAG_MOUNT_POINT, IO_REPARSE_TAG_SYMLINK):
        return None

    payload = data[_HEADER.size :]
    if len(payload) > data_length:
        # Data that runs on past the buffer the header declares is not that buffer:
        # Windows returns exactly the header and ReparseDataLength bytes. Reading it as
        # a link would leave the bytes after the buffer, and the member's checksum,
        # unread, so a damaged target would list as if it were whole.
        return None
    # The payload is now at most the length declared, and shorter only when the buffer
    # is truncated, which parses what is there rather than raising.
    if len(payload) < _NAMES.size:
        return None

    subst_offset, subst_length, print_offset, print_length = _NAMES.unpack_from(
        payload, 0
    )
    paths_at = _NAMES.size + (
        _SYMLINK_FLAGS_SIZE if tag == IO_REPARSE_TAG_SYMLINK else 0
    )
    paths = payload[paths_at:]

    # PrintName is the form Windows shows the user and is already free of the NT
    # prefix; SubstituteName is the authoritative one and is what a junction always
    # fills in, so it is the fallback rather than the other way round.
    target = _decode_path(paths, print_offset, print_length)
    if not target:
        target = _decode_path(paths, subst_offset, subst_length)
    return tag, target
