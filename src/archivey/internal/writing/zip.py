"""ZIP, written front to back: local headers, data, and the central directory last.

A member of up to :data:`_BUFFER` is held until its end, so its sizes and checksum go in
the header before the data. A larger one is streamed, and a data descriptor after it
carries them. The output is never sought, so a pipe gets the same bytes as a file.
"""

from __future__ import annotations

import struct
import zlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from archivey.exceptions import _UsageValueError
from archivey.internal.overrides import override
from archivey.internal.writing.backend import (
    INCOMPLETE_NAME,
    WriteBackend,
    loses_attributes,
    member_comment,
)
from archivey.internal.writing.encoders import (
    Bzip2Encoder,
    DeflateEncoder,
    StoredEncoder,
    ZipLzmaEncoder,
    ZstdEncoder,
    resolve_level,
)
from archivey.internal.writing.names import encode_name
from archivey.terminal import quoted
from archivey.types import CompressionAlgorithm, MemberType, TarExtra

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from archivey.internal.writing.destination import Sink
    from archivey.internal.writing.encoders import Encoder
    from archivey.types import ArchiveMember

_BUFFER = 1 << 20
_U16 = 0xFFFF
#: The Windows attributes that DOS had, which every tool takes from the low byte.
_DOS_ATTRIBUTES = 0xFF
_U32 = 0xFFFFFFFF
#: From this size on, a streamed member's descriptor has 64-bit sizes. The margin is for
#: data that grows when compressed.
_ZIP64_FROM = _U32 - (_U32 >> 6)

_STORED = CompressionAlgorithm.STORED
#: Method: its number, the version needed to read it, and its encoder.
METHODS: Final[
    Mapping[CompressionAlgorithm, tuple[int, int, Callable[[int], Encoder]]]
] = {
    _STORED: (0, 20, lambda _: StoredEncoder()),
    CompressionAlgorithm.DEFLATE: (8, 20, DeflateEncoder),
    CompressionAlgorithm.BZIP2: (12, 46, Bzip2Encoder),
    CompressionAlgorithm.LZMA: (14, 63, ZipLzmaEncoder),
    CompressionAlgorithm.ZSTD: (93, 63, ZstdEncoder),
}

_FILE_TYPES: Final[Mapping[MemberType, int]] = {
    MemberType.FILE: 0o100000,
    MemberType.DIRECTORY: 0o040000,
    MemberType.SYMLINK: 0o120000,
}
_DOS_MIN = datetime(1980, 1, 1)
_DOS_MAX = datetime(2107, 12, 31, 23, 59, 58)
_FILETIME_EPOCH_MICROS = 11_644_473_600 * 1_000_000

_FLAG_DESCRIPTOR = 0x0008
_FLAG_LZMA_END_MARKER = 0x0002
_FLAG_UTF8 = 0x0800


def _extra(tag: int, data: bytes) -> bytes:
    return struct.pack("<HH", tag, len(data)) + data


class _Entry:
    """The member being written, as the two headers need it."""

    def __init__(self, offset: int) -> None:
        self.offset = offset
        self.name = b""
        self.comment = b""
        self.flags = 0
        self.method = 0
        self.version = 20
        self.dos = (0, 0)
        self.extra = b""
        self.attributes = 0
        self.size: int | None = None
        self.raw = 0
        self.packed = 0
        self.crc = 0
        self.wide = False


class ZipWriteBackend(WriteBackend):
    unknown_size = True
    # The TAR reader lists the root as ``.``, without the final "/" that makes a ZIP
    # entry a folder: ``zipfile`` fails to extract it, and Info-ZIP writes a file ``_``.
    root_entry = False

    def __init__(
        self,
        out: Sink,
        *,
        method: CompressionAlgorithm,
        level: object,
        to_pipe: bool,
        naive_as_utc: bool = False,
    ) -> None:
        super().__init__(out, naive_as_utc=naive_as_utc)
        self._method = self.member_method = method
        self._level = level
        self._to_pipe = to_pipe
        self._position = 0
        self._directory: list[bytes] = []
        self._entry = _Entry(0)
        self._encoder: Encoder = StoredEncoder()
        self._held: list[bytes] | None = None

    def _put(self, data: bytes) -> None:
        if data:
            self._out.write(data)
            self._position += len(data)

    @override
    def refusal(self, member: ArchiveMember) -> str | None:
        if member.type is MemberType.HARDLINK:
            return "ZIP has no hard links"
        if member.type not in _FILE_TYPES:
            return "ZIP has no entries for special files"
        try:
            name = member.name.encode("utf-8")
        except UnicodeEncodeError:
            return "its name is not text, and ZIP names are"
        if len(name) > _U16:
            return "its name is longer than ZIP allows"
        return None

    @override
    def dropped(self, member: ArchiveMember) -> tuple[str, ...]:
        fields = []
        # Two losses are not reported, because every member of a TAR or a folder would
        # have them and hide the rest: the owner's names when the numbers are stored,
        # and ``ctime``, which no tool can set on a file.
        if not self._owner_fits(member):
            owner = ("uid", "gid", "uname", "gname")
            fields = [f for f in owner if getattr(member, f) is not None]
        # Before 1601, where the widest field starts.
        for field in ("modified", "accessed", "created"):
            micros = self.microseconds(getattr(member, field))
            if micros is not None and micros <= -_FILETIME_EPOCH_MICROS:
                fields.append(field)
        if len((member_comment(member) or "").encode("utf-8", "replace")) > _U16:
            fields.append("comment")
        if loses_attributes(member, kept=_DOS_ATTRIBUTES):
            fields.append("windows_attrs")
        if any(
            key.startswith(("SCHILY.", "LIBARCHIVE.xattr."))
            for key in member.extra.get(TarExtra.PAX_HEADERS, {})
        ):
            fields.append("extra")
        return tuple(fields)

    @staticmethod
    def _owner_fits(member: ArchiveMember) -> bool:
        """Whether both ids are known and of the 32 bits that readers take."""
        return all(i is not None and 0 <= i <= _U32 for i in (member.uid, member.gid))

    def _dos_time(self, moment: datetime | None) -> tuple[tuple[int, int], bool]:
        """The DOS date and time, and whether they say all that ``moment`` does: it has
        no zone, is in their range and is a whole number of 2 seconds."""
        if moment is None:
            return ((1 << 5) | 1, 0), True
        local = moment
        if moment.tzinfo is not None:
            # DOS times are local, which is what a tool that knows no better shows. In
            # reproducible output the packing machine's zone must not matter.
            try:
                zone = UTC if self._naive_as_utc else None
                local = moment.astimezone(zone).replace(tzinfo=None)
            except (OSError, OverflowError, ValueError):
                local = moment.astimezone(UTC).replace(tzinfo=None)
        clamped = min(max(local, _DOS_MIN), _DOS_MAX)
        date = (clamped.year - 1980) << 9 | clamped.month << 5 | clamped.day
        time = clamped.hour << 11 | clamped.minute << 5 | clamped.second // 2
        exact = clamped == local and not (local.second % 2 or local.microsecond)
        return (date, time), moment.tzinfo is None and exact

    def _time_extras(self, member: ArchiveMember) -> bytes:
        """The exact times. A ``modified`` that the DOS field holds in full, with no
        other time, stays there alone, without a zone, as most ZIPs have it. The other
        fields need one, and a time that has none is this machine's local time."""
        times = [
            self.microseconds(t)
            for t in (member.modified, member.accessed, member.created)
        ]
        if times[1:] == [None, None] and self._dos_time(member.modified)[1]:
            return b""
        modified = times[0]
        extra = b""
        if modified is not None and -(2**31) <= modified // 1_000_000 < 2**31:
            extra += _extra(0x5455, struct.pack("<Bi", 1, modified // 1_000_000))
            if modified % 1_000_000 == 0 and times[1:] == [None, None]:
                return extra
        if times == [None, None, None]:
            return extra
        # Fractions, other times and years past 2038 need NTFS's 100 ns ticks. 0 is
        # "not known" there.
        ticks = [
            0 if t is None else max(0, (t + _FILETIME_EPOCH_MICROS) * 10) for t in times
        ]
        return extra + _extra(0x000A, struct.pack("<IHHQQQ", 0, 1, 24, *ticks))

    @override
    def begin(
        self,
        member: ArchiveMember,
        size: int | None,
        *,
        compression: CompressionAlgorithm | None,
        level: object,
    ) -> None:
        method = compression or self._method
        if level is None:
            level = self._level if method == self._method else "default"
        if member.type is not MemberType.FILE or size == 0:
            method, level = _STORED, "default"
        if method == _STORED and size is None and self._to_pipe:
            raise _UsageValueError(
                f"{quoted(member.name)} needs size=: a stored ZIP member of unknown size "
                f"written to a stream has no end a streaming reader can find."
            )
        number, version, make = METHODS[method]
        entry = _Entry(self._position)
        entry.method, entry.version = number, version
        entry.name = encode_name(member.name, what="name")
        comment = encode_name(member_comment(member) or "", what="comment")
        entry.comment = comment if len(comment) <= _U16 else b""
        if not entry.name.isascii() or not entry.comment.isascii():
            entry.flags |= _FLAG_UTF8
        if method == CompressionAlgorithm.LZMA:
            entry.flags |= _FLAG_LZMA_END_MARKER
        entry.dos = self._dos_time(member.modified)[0]
        entry.extra = self._time_extras(member)
        if self._owner_fits(member):
            ids = struct.pack("<BBIBI", 1, 4, member.uid, 4, member.gid)
            entry.extra += _extra(0x7875, ids)
        entry.attributes = self._attributes(member)
        entry.size = size
        self._encoder = make(resolve_level(method, level, call="ZIP"))
        self._entry = entry
        self._held = []
        if member.type is MemberType.SYMLINK:
            self.data(encode_name(member.link_target or "", what="link target"))

    @staticmethod
    def _attributes(member: ArchiveMember) -> int:
        mode = member.mode
        is_dir = member.type is MemberType.DIRECTORY
        if mode is None:
            mode = {
                MemberType.DIRECTORY: 0o755,
                MemberType.SYMLINK: 0o777,
            }.get(member.type, 0o644)
        dos = (member.windows_attrs or 0) & _DOS_ATTRIBUTES
        # Bit 0x10 is what a tool that ignores Unix modes knows a folder by.
        dos = dos | 0x10 if is_dir else dos & ~0x10
        return (_FILE_TYPES[member.type] | mode & 0o7777) << 16 | dos

    @override
    def data(self, chunk: bytes) -> None:
        entry = self._entry
        entry.crc = zlib.crc32(chunk, entry.crc)
        entry.raw += len(chunk)
        self._pack(self._encoder.compress(chunk))
        if self._held is not None and entry.raw > _BUFFER:
            self._stream_held()

    def _pack(self, packed: bytes) -> None:
        self._entry.packed += len(packed)
        if self._held is None:
            self._put(packed)
        elif packed:
            self._held.append(packed)

    def _stream_held(self) -> None:
        """Stop holding the member: write its header without what is not known yet."""
        entry = self._entry
        entry.flags |= _FLAG_DESCRIPTOR
        entry.wide = entry.size is None or entry.size >= _ZIP64_FROM
        if entry.method == 0 and entry.size is not None:
            # A reader in one pass finds the end of a stored member by its size.
            sizes = entry.size, entry.size
        else:
            sizes = 0, 0
        self._local_header(0, *sizes)
        self._release()

    def _release(self) -> None:
        held, self._held = self._held or [], None
        for piece in held:
            self._put(piece)

    def _local_header(self, crc: int, packed: int, raw: int) -> None:
        entry = self._entry
        extra = entry.extra
        if entry.wide:
            extra = _extra(1, struct.pack("<QQ", raw, packed)) + extra
            packed = raw = _U32
            entry.version = max(entry.version, 45)
        self._put(
            struct.pack(
                "<4s5H3I2H",
                b"PK\x03\x04",
                entry.version,
                entry.flags,
                entry.method,
                entry.dos[1],
                entry.dos[0],
                crc,
                packed,
                raw,
                len(entry.name),
                len(extra),
            )
            + entry.name
            + extra
        )

    @override
    def end(self) -> None:
        entry = self._entry
        packed = self._encoder.finish()
        # Let go before the next member's is made: LZMA's can take 674 MB.
        self._encoder = StoredEncoder()
        self._pack(packed)
        if self._held is not None:
            self._local_header(entry.crc, entry.packed, entry.raw)
            self._release()
        else:
            if not entry.wide and max(entry.raw, entry.packed) > _U32:
                raise OSError("The compressed member grew past what its header allows")
            self._put(
                struct.pack(
                    "<4sIQQ" if entry.wide else "<4sIII",
                    b"PK\x07\x08",
                    entry.crc,
                    entry.packed,
                    entry.raw,
                )
            )
        self._directory.append(self._central_header())

    def _central_header(self) -> bytes:
        entry = self._entry
        wide = b""
        fields = []
        for value in (entry.raw, entry.packed, entry.offset):
            if value >= _U32:
                wide += struct.pack("<Q", value)
                value = _U32
            fields.append(value)
        raw, packed, offset = fields
        extra = entry.extra
        if wide:
            extra = _extra(1, wide) + extra
            entry.version = max(entry.version, 45)
        return (
            struct.pack(
                "<4s6H3I5H2I",
                b"PK\x01\x02",
                3 << 8 | max(entry.version, 30),  # Made on Unix, for the mode.
                entry.version,
                entry.flags,
                entry.method,
                entry.dos[1],
                entry.dos[0],
                entry.crc,
                packed,
                raw,
                len(entry.name),
                len(extra),
                len(entry.comment),
                0,
                0,
                entry.attributes,
                offset,
            )
            + entry.name
            + extra
            + entry.comment
        )

    @override
    def finish(self) -> None:
        start = self._position
        for header in self._directory:
            self._put(header)
        size = self._position - start
        count = len(self._directory)
        if count >= _U16 or size >= _U32 or start >= _U32:
            end = self._position
            self._put(
                struct.pack(
                    "<4sQHHIIQQQQ",
                    b"PK\x06\x06",
                    44,
                    3 << 8 | 45,
                    45,
                    0,
                    0,
                    count,
                    count,
                    size,
                    start,
                )
                + struct.pack("<4sIQI", b"PK\x06\x07", 0, end, 1)
            )
        self._put(
            struct.pack(
                "<4s4HIIH",
                b"PK\x05\x06",
                0,
                0,
                min(count, _U16),
                min(count, _U16),
                min(size, _U32),
                min(start, _U32),
                0,
            )
        )

    @override
    def poison(self) -> None:
        # Most readers look for the directory first. One that walks the members instead
        # can take the end of its input for the end of the archive, so the last header
        # promises a byte that is not there. Inside a member these bytes are data that
        # its checksum refuses, so nothing has to say where the output stopped.
        name = INCOMPLETE_NAME.encode()
        self._put(
            struct.pack(
                "<4s5H3I2H",
                b"PK\x03\x04",
                *(20, 0, 0, 0, 1 << 5 | 1),
                *(0, 1, 1),
                *(len(name), 0),
            )
            + name
        )
