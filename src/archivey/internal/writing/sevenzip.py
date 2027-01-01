"""7z: a placeholder for the start header, the packed blocks, and the index last.

The start header says where the index is, so finishing goes back to the first 32 bytes.
Nothing else is ever rewritten. Files are packed in solid blocks (the format calls them
folders): one LZMA2 stream over the data of several files, in the order they were added.
A stored file is a block of its own, so that it can be read in place.
"""

from __future__ import annotations

import lzma
import struct
import zlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from archivey.internal.overrides import override
from archivey.internal.writing.backend import (
    FILETIME_EPOCH_MICROS,
    WriteBackend,
    has_tar_attributes,
    loses_attributes,
    member_comment,
    times_before_1601,
)
from archivey.internal.writing.encoders import StoredEncoder, resolve_level
from archivey.internal.writing.names import encode_name
from archivey.types import CompressionAlgorithm, MemberType

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from datetime import datetime

    from archivey.internal.writing.destination import Sink
    from archivey.internal.writing.encoders import Encoder
    from archivey.types import ArchiveMember

_MAGIC = b"7z\xbc\xaf\x27\x1c\x00\x04"
#: The start header until the archive is finished. Its checksum is wrong, so readers
#: refuse it. Zeros would not do: 7-Zip and archivey take them for an interrupted write
#: and look for an index at the end, where the last stored file can hold another 7z.
_UNFINISHED = _MAGIC + b"\xff" * 24

_LZMA2 = CompressionAlgorithm.LZMA2
_STORED = CompressionAlgorithm.STORED
#: The methods of a member, and each one's id in the index.
METHODS: Final = {_LZMA2: b"\x21", _STORED: b"\x00"}
#: The dictionary of each level, as a power of 2: liblzma's own for its presets.
_DICTIONARY = (18, 20, 21, 22, 22, 23, 23, 24, 25, 26)
#: The least size of a block when ``block_size=`` does not say it.
_LEAST_BLOCK = 16 << 20

_DIRECTORY = 0x10
_REPARSE_POINT = 0x400
#: Says that the high 16 bits are a Unix mode, as 7-Zip and p7zip write it.
_UNIX_EXTENSION = 0x8000
#: The bits of Windows attributes that no reader takes for a Unix mode. archivey looks
#: for a file type in the top four, and 7-Zip goes by ``_UNIX_EXTENSION``.
_NO_MODE = 0xFFFFFFFF & ~(0xF0000000 | _UNIX_EXTENSION)
_FILE_TYPES: Final = {
    MemberType.FILE: 0o100000,
    MemberType.DIRECTORY: 0o040000,
    MemberType.SYMLINK: 0o120000,
}
_DEFAULT_MODES: Final = {
    MemberType.FILE: 0o644,
    MemberType.DIRECTORY: 0o755,
    MemberType.SYMLINK: 0o777,
}
_OWNER = ("uid", "gid", "uname", "gname")

# The ids of the index's properties that are written here.
_END = b"\x00"
_HEADER = b"\x01"
_MAIN_STREAMS = b"\x04"
_FILES = b"\x05"
_PACK_INFO = b"\x06"
_UNPACK_INFO = b"\x07"
_SUBSTREAMS = b"\x08"
_SIZE = b"\x09"
_CRC = b"\x0a"
_FOLDER = b"\x0b"
_UNPACK_SIZE = b"\x0c"
_NUM_STREAMS = b"\x0d"
_EMPTY_STREAM = 0x0E
_EMPTY_FILE = 0x0F
_NAMES = 0x11
_CREATED = 0x12
_ACCESSED = 0x13
_MODIFIED = 0x14
_ATTRIBUTES = 0x15
_ENCODED_HEADER = b"\x17"


def _dictionary(least: int) -> tuple[bytes, int]:
    """The smallest dictionary size that LZMA2 can name and holds ``least`` bytes, as
    its property byte and as a number."""
    for prop in range(40):
        size = (2 | prop & 1) << (prop // 2 + 11)
        if size >= least:
            break
    else:
        raise AssertionError(least)
    return bytes([prop]), size


class Lzma2Encoder:
    """A raw LZMA2 stream that starts its dictionary anew every ``restart`` bytes, where
    a reader can start too. Only one compressor exists at a time."""

    def __init__(self, level: int, restart: int) -> None:
        # More would only cost whoever reads it memory.
        self.prop, size = _dictionary(min(1 << _DICTIONARY[level], restart))
        self._filters = [
            {"id": lzma.FILTER_LZMA2, "preset": level, "dict_size": size},
        ]
        self._restart = restart
        self._taken = 0
        self._lzma = self._new()

    def _new(self) -> lzma.LZMACompressor:
        return lzma.LZMACompressor(lzma.FORMAT_RAW, filters=self._filters)

    def compress(self, data: bytes, /) -> bytes:
        out = []
        at = 0
        while at < len(data):
            if self._taken == self._restart:
                # Without the zero that ends a stream, the next one continues it.
                out.append(self._lzma.flush()[:-1])
                del self._lzma  # Before the next one, which can take 674 MB.
                self._lzma = self._new()
                self._taken = 0
            piece = data[at : at + self._restart - self._taken]
            at += len(piece)
            self._taken += len(piece)
            out.append(self._lzma.compress(piece))
        return b"".join(out)

    def finish(self) -> bytes:
        return self._lzma.flush()

    def abandon(self) -> bytes:
        return b""


@dataclass(slots=True)
class _Entry:
    """One member, as the index needs it."""

    name: bytes
    is_dir: bool
    attributes: int
    #: Created, accessed and modified, as Windows file times.
    times: tuple[int | None, int | None, int | None]
    size: int = 0
    crc: int = 0


@dataclass(slots=True)
class _Block:
    method: CompressionAlgorithm
    level: int
    coder: bytes
    packed: int = 0
    size: int = 0
    entries: list[_Entry] = field(default_factory=list)


class SevenZipWriteBackend(WriteBackend):
    unknown_size = True
    member_method = _LZMA2
    member_methods = tuple(METHODS)
    root_entry = False

    def __init__(
        self,
        out: Sink,
        *,
        patch: Callable[[bytes], None],
        method: CompressionAlgorithm,
        level: object,
        block_size: int | None,
        reproducible: bool = False,
    ) -> None:
        """``patch`` replaces the first bytes of the output."""
        super().__init__(out, naive_as_utc=reproducible)
        self._reproducible = reproducible
        self._patch = patch
        self._method = self.member_method = method
        self._level = level
        self._block_size = block_size
        self._entries: list[_Entry] = []
        self._blocks: list[_Block] = []
        #: The block that still takes members, which is the last one.
        self._open: _Block | None = None
        self._encoder: Encoder = StoredEncoder()
        #: The member being written, and the block it asks for.
        self._entry = _Entry(b"", False, 0, (None, None, None))
        self._wanted = (method, 0)
        self._announced: int | None = 0
        self._target = b""
        self._owner_reported = False
        out.write(_UNFINISHED)
        # Now and not at the end: some streams, a GzipFile among them, say that they can
        # seek and then refuse to go back, and others append all the same. That shows
        # only once there is output.
        patch(_UNFINISHED)

    @override
    def refusal(self, member: ArchiveMember) -> str | None:
        if member.type is MemberType.HARDLINK:
            return "7z has no hard links"
        if member.type not in _FILE_TYPES:
            return "archivey writes no special files into a 7z"
        try:
            member.name.encode("utf-16-le")
        except UnicodeEncodeError:
            return "its name is not text, and 7z names are"
        if "\\" in member.name:
            return "its name holds a backslash, which separates folders in a 7z"
        if member.type is MemberType.SYMLINK and member.link_target == "":
            return "its link target is empty"
        return None

    @override
    def dropped(self, member: ArchiveMember) -> tuple[str, ...]:
        fields = []
        # Every member of a TAR or a folder has an owner. One report says it.
        if not self._owner_reported and self._has_owner(member):
            fields = [f for f in _OWNER if getattr(member, f) is not None]
        fields += times_before_1601(self, member)
        # Not reported beside a creation time: a source that has both has them on every
        # file, and no tool can set a ctime.
        if (
            member.ctime is not None
            and member.created is None
            and self._filetime(self._created(member)) is None
        ):
            fields.append("ctime")
        if member_comment(member):
            fields.append("comment")
        kept = 0xFFFF if self._has_mode(member) else _NO_MODE
        if loses_attributes(member, kept=kept & ~_REPARSE_POINT):
            fields.append("windows_attrs")
        if has_tar_attributes(member):
            fields.append("extra")
        return tuple(fields)

    def _has_owner(self, member: ArchiveMember) -> bool:
        # reproducible=True gives every member owner 0, which is no loss.
        return not self._reproducible and any(
            getattr(member, f) is not None for f in _OWNER
        )

    def _created(self, member: ArchiveMember) -> datetime | None:
        """The time that goes in the "Created" field. Beside a mode 7-Zip has Unix's
        ctime there. But a real creation time is what the field is for, and what 7-Zip
        calls it."""
        if member.created is None and self._has_mode(member):
            return member.ctime
        return member.created

    @staticmethod
    def _has_mode(member: ArchiveMember) -> bool:
        """Whether a Unix mode is stored: always, but for a member that has Windows
        attributes and no mode. Those are stored alone, as 7-Zip on Windows does."""
        return (
            member.mode is not None
            or member.windows_attrs is None
            or member.type is MemberType.SYMLINK
        )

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
        # Nothing is written before the first data, so a refusal costs only the member.
        self._wanted = method, resolve_level(method, level, call="7z")
        self._target = encode_name(member.link_target or "", what="link target")
        self._entry = _Entry(
            name=member.name.rstrip("/").encode("utf-16-le"),
            is_dir=member.type is MemberType.DIRECTORY,
            attributes=self._attributes(member),
            times=(
                self._filetime(self._created(member)),
                self._filetime(member.accessed),
                self._filetime(member.modified),
            ),
        )
        if member.type is MemberType.SYMLINK:
            size = len(self._target)
        else:
            self._target = b""
        self._announced = size
        # The report got past the caller's policy, or this would not be called.
        self._owner_reported = self._owner_reported or self._has_owner(member)

    def _filetime(self, moment: datetime | None) -> int | None:
        micros = self.microseconds(moment)
        if micros is None or micros <= -FILETIME_EPOCH_MICROS:
            return None
        return (micros + FILETIME_EPOCH_MICROS) * 10

    def _attributes(self, member: ArchiveMember) -> int:
        attributes = (member.windows_attrs or 0) & 0xFFFFFFFF
        # Readers would look for a link in the data. A symlink is known by its mode.
        attributes &= ~(_DIRECTORY | _REPARSE_POINT)
        if member.type is MemberType.DIRECTORY:
            attributes |= _DIRECTORY
        if not self._has_mode(member):
            return attributes & _NO_MODE
        mode = member.mode
        if mode is None:
            mode = _DEFAULT_MODES[member.type]
        mode = _FILE_TYPES[member.type] | mode & 0o7777
        return mode << 16 | _UNIX_EXTENSION | attributes & 0xFFFF

    @override
    def data(self, chunk: bytes) -> None:
        entry = self._entry
        if not entry.size:
            self._join_block(entry)
        block = self._open
        assert block is not None
        entry.crc = zlib.crc32(chunk, entry.crc)
        entry.size += len(chunk)
        block.size += len(chunk)
        self._pack(block, self._encoder.compress(chunk))

    def _join_block(self, entry: _Entry) -> None:
        """Put the member, whose first data has come, in the open block or a new one."""
        block = self._open
        method, level = self._wanted
        most = self._most(level)
        if (
            block is None
            or method == _STORED
            or (block.method, block.level) != (method, level)
            # A size that is not known may not fit.
            or self._announced is None
            or block.size + self._announced > most
        ):
            self._end_block()
            coder = METHODS[method]
            if method == _STORED:
                self._encoder = StoredEncoder()
                described = bytes([len(coder)]) + coder
            else:
                encoder = self._encoder = Lzma2Encoder(level, most)
                described = bytes([0x20 | len(coder)]) + coder + b"\x01" + encoder.prop
            block = self._open = _Block(method, level, described)
            self._blocks.append(block)
        block.entries.append(entry)

    def _most(self, level: int) -> int:
        """The most data of a block that holds more than one file, and how far apart a
        larger file's restarts are."""
        if self._block_size is not None:
            return self._block_size
        return max(_LEAST_BLOCK, 4 << _DICTIONARY[level])

    def _pack(self, block: _Block, packed: bytes) -> None:
        if packed:
            self._out.write(packed)
            block.packed += len(packed)

    def _end_block(self) -> None:
        block, self._open = self._open, None
        # Let go before the next one is made: LZMA2's can take 674 MB.
        encoder, self._encoder = self._encoder, StoredEncoder()
        if block is not None:
            self._pack(block, encoder.finish())

    @override
    def end(self) -> None:
        if self._target:
            self.data(self._target)
        self._entries.append(self._entry)

    @override
    def finish(self) -> None:
        self._end_block()
        offset = sum(block.packed for block in self._blocks)
        tail = b""
        if self._entries:
            index = self._index()
            encoder = Lzma2Encoder(6, len(index))
            packed = encoder.compress(index) + encoder.finish()
            self._out.write(packed)
            block = _Block(
                _LZMA2,
                6,
                b"\x21" + METHODS[_LZMA2] + b"\x01" + encoder.prop,
                packed=len(packed),
                size=len(index),
            )
            tail = (
                _ENCODED_HEADER
                + _streams(offset, [block])
                + _CRC
                + b"\x01"
                + struct.pack("<I", zlib.crc32(index))
                + _END
                + _END
            )
            offset += len(packed)
            self._out.write(tail)
        start = struct.pack("<QQI", offset, len(tail), zlib.crc32(tail))
        # Last of all: until now no reader takes the output for an archive.
        self._patch(_MAGIC + struct.pack("<I", zlib.crc32(start)) + start)

    def _index(self) -> bytes:
        entries = self._entries
        out = [_HEADER]
        if self._blocks:
            out += [_MAIN_STREAMS, _streams(0, self._blocks), _END]
            out += [_substreams(self._blocks), _END]
        out += [_FILES, _number(len(entries))]
        empty = [e for e in entries if not e.size]
        if empty:
            out.append(_property(_EMPTY_STREAM, _bits(not e.size for e in entries)))
            if not all(e.is_dir for e in empty):
                out.append(_property(_EMPTY_FILE, _bits(not e.is_dir for e in empty)))
        names = b"".join(e.name + b"\0\0" for e in entries)
        out.append(_property(_NAMES, b"\0" + names))
        for tag, which in ((_CREATED, 0), (_ACCESSED, 1), (_MODIFIED, 2)):
            times = [e.times[which] for e in entries]
            known = [t for t in times if t is not None]
            if known:
                given = b"\x01"
                if len(known) != len(times):
                    given = b"\0" + _bits(t is not None for t in times)
                values = struct.pack(f"<{len(known)}Q", *known)
                out.append(_property(tag, given + b"\0" + values))
        attributes = struct.pack(f"<{len(entries)}I", *(e.attributes for e in entries))
        out.append(_property(_ATTRIBUTES, b"\x01\0" + attributes))
        return b"".join([*out, _END, _END])

    @override
    def poison(self) -> None:
        """Nothing to add: the start header is still :data:`_UNFINISHED`, or the whole
        archive went out before it was replaced."""


def _number(value: int) -> bytes:
    """7z's variable-length number: the first byte's high bits count the bytes that
    follow, and its low bits are the value's highest."""
    for more in range(8):
        if value < 1 << 7 * (more + 1):
            first = 0xFF00 >> more & 0xFF | value >> 8 * more
            low = value & (1 << 8 * more) - 1
            return bytes([first]) + low.to_bytes(more, "little")
    return b"\xff" + value.to_bytes(8, "little")


def _bits(values: Iterable[bool]) -> bytes:
    """One bit for each value, the first one in the highest bit of the first byte."""
    text = "".join("1" if value else "0" for value in values)
    size = -(-len(text) // 8)
    return int(text.ljust(8 * size, "0"), 2).to_bytes(size, "big")


def _property(tag: int, data: bytes) -> bytes:
    return bytes([tag]) + _number(len(data)) + data


def _streams(offset: int, blocks: Sequence[_Block]) -> bytes:
    """Where the packed blocks are and how each is unpacked, up to where the blocks'
    checksums can follow."""
    return b"".join(
        [
            *(_PACK_INFO, _number(offset), _number(len(blocks))),
            *(_SIZE, *(_number(b.packed) for b in blocks), _END),
            # 0: the description is here and not in another stream. Each has 1 coder.
            *(_UNPACK_INFO, _FOLDER, _number(len(blocks)), b"\0"),
            *(b"\x01" + b.coder for b in blocks),
            *(_UNPACK_SIZE, *(_number(b.size) for b in blocks)),
        ]
    )


def _substreams(blocks: Sequence[_Block]) -> bytes:
    """Which files the blocks hold."""
    out = [_SUBSTREAMS]
    if any(len(b.entries) != 1 for b in blocks):
        out += [_NUM_STREAMS, *(_number(len(b.entries)) for b in blocks)]
        # The last one of a block is what the others leave of it.
        out += [_SIZE, *(_number(e.size) for b in blocks for e in b.entries[:-1])]
    crcs = [e.crc for b in blocks for e in b.entries]
    out += [_CRC, b"\x01", struct.pack(f"<{len(crcs)}I", *crcs), _END]
    return b"".join(out)
