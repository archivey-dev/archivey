"""TAR in POSIX pax form: ustar headers, with an extended header for a value they
cannot hold.

Only pax has a place for fractions of a second, long names, sizes past 8 GiB and names
in every script. A record is written only when the plain header falls short, so an
ordinary member is an ordinary ustar header that any tool reads.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from archivey.internal.overrides import override
from archivey.internal.writing.backend import (
    INCOMPLETE_NAME,
    WriteBackend,
    loses_attributes,
    member_comment,
)
from archivey.internal.writing.names import encode_name
from archivey.types import EXTRA_SPECIAL_FILE_TYPE, MemberType, TarExtra

if TYPE_CHECKING:
    from collections.abc import Mapping

    from archivey.internal.writing.destination import Sink
    from archivey.types import ArchiveMember, CompressionAlgorithm

_BLOCK = 512
_RECORD = 20 * _BLOCK  # GNU tar and bsdtar pad a file to this.

_TYPES: Final[Mapping[MemberType, bytes]] = {
    MemberType.FILE: b"0",
    MemberType.HARDLINK: b"1",
    MemberType.SYMLINK: b"2",
    MemberType.DIRECTORY: b"5",
}
_SPECIAL_TYPES: Final[Mapping[str, bytes]] = {
    "char_device": b"3",
    "block_device": b"4",
    "fifo": b"6",
}
#: A TAR source's own records that ``ArchiveMember`` has no field for. They are copied.
_COPIED_RECORDS = ("SCHILY.xattr.", "LIBARCHIVE.xattr.", "SCHILY.acl.", "SCHILY.fflags")

#: What one file has once, whatever number of names it has.
_FILE_FIELDS = (
    *("mode", "uid", "gid", "uname", "gname"),
    *("modified", "accessed", "ctime", "created"),
)


def _name_key(name: str) -> bytes:
    return encode_name(name.rstrip("/"), what="name")


def _octal(value: int, width: int) -> bytes | None:
    """``value`` in a NUL-ended octal field, or ``None`` when it does not fit."""
    if value < 0 or value >= 8 ** (width - 1):
        return None
    return b"%0*o\0" % (width - 1, value)


def _record(key: str, value: bytes) -> bytes:
    """One pax record: its own length in decimal, a blank, ``key=value``, a newline."""
    body = b" " + key.encode("utf-8") + b"=" + value + b"\n"
    size = len(body)
    while len(str(size)) + len(body) != size:
        size = len(str(size)) + len(body)
    return str(size).encode() + body


def _decimal_time(micros: int) -> bytes:
    """Microseconds as decimal seconds, with no trailing zeros."""
    sign = "-" if micros < 0 else ""
    seconds, fraction = divmod(abs(micros), 1_000_000)
    text = f"{sign}{seconds}"
    if fraction:
        text += f".{fraction:06d}".rstrip("0")
    return text.encode()


def _split(name: bytes) -> tuple[bytes, bytes] | None:
    """``name`` as ustar's prefix and name fields, or ``None`` when it does not fit."""
    if len(name) <= 100:
        return b"", name
    # The final slash of a folder's name is no place to split: the name part would be
    # empty.
    at = name.rfind(b"/", 0, min(156, len(name) - 1))
    if at <= 0 or len(name) - at - 1 > 100:
        return None
    return name[:at], name[at + 1 :]


def _block(fields: Mapping[tuple[int, int], bytes]) -> bytes:
    """A header block from ``{(offset, width): value}``, with its checksum."""
    block = bytearray(_BLOCK)
    block[136:148] = b"%011o\0" % 0  # The time: p7zip 16.02 refuses a blank one.
    for (offset, width), value in fields.items():
        assert len(value) <= width
        block[offset : offset + len(value)] = value
    block[257:265] = b"ustar\x0000"
    block[148:156] = b" " * 8
    block[148:156] = b"%06o\0 " % sum(block)
    return bytes(block)


class TarWriteBackend(WriteBackend):
    """Writes in order and never looks back, so a pipe is as good as a file."""

    hard_links = True
    _position = 0
    #: How much of the member's data comes before its last block, and what of that block
    #: is here already (:meth:`data`).
    _before_last = 0
    _last = b""
    #: How many bytes a reader still takes for the data of the last header. There is
    #: more than one answer while a write runs: an interrupt can end it before any byte
    #: went out or after all did, and nothing tells which. :meth:`poison` is right for
    #: every one of them. A member's data may be cut anywhere, since its last block is
    #: still owed then. A header must go out whole or not at all, which a pipe promises
    #: up to 4 KiB: a longer one (a name or link target of thousands of bytes) that is
    #: cut inside can still read as the end of a complete archive.
    _owed: tuple[int, ...] = (0,)

    def __init__(self, out: Sink, *, naive_as_utc: bool = False) -> None:
        super().__init__(out, naive_as_utc=naive_as_utc)
        #: The ``_FILE_FIELDS`` of each file, by the bytes of each of its names.
        self._files: dict[bytes, tuple[Any, ...]] = {}

    def _put(self, data: bytes) -> None:
        self._out.write(data)
        self._position += len(data)

    def _put_member(self, data: bytes, *, owed: int) -> None:
        """``_put``, after which a reader waits for ``owed`` more bytes."""
        self._owed = (*self._owed, owed)
        self._put(data)
        self._owed = (owed,)

    @override
    def refusal(self, member: ArchiveMember) -> str | None:
        if member.type in _TYPES:
            return None
        if member.type is not MemberType.OTHER:
            return f"TAR has no {member.type.value} entries"
        kind = member.extra.get(EXTRA_SPECIAL_FILE_TYPE, "unknown")
        if kind not in _SPECIAL_TYPES:
            return f"TAR has no entry for a special file of type {kind}"
        if kind != "fifo" and self._device(member) is None:
            return "its device numbers are not known"
        return None

    @staticmethod
    def _device(member: ArchiveMember) -> tuple[bytes, bytes] | None:
        major = member.extra.get(TarExtra.DEVMAJOR)
        minor = member.extra.get(TarExtra.DEVMINOR)
        if not isinstance(major, int) or not isinstance(minor, int):
            return None
        fields = _octal(major, 8), _octal(minor, 8)
        return (
            None if fields[0] is None or fields[1] is None else (fields[0], fields[1])
        )

    @override
    def dropped(self, member: ArchiveMember) -> tuple[str, ...]:
        fields = []
        if member.type is MemberType.HARDLINK:
            # Reading a file to pack it can change its ``accessed`` between two names.
            fields = [
                field
                for field, kept in zip(_FILE_FIELDS, self._file_of(member), strict=True)
                if field != "accessed"
                and (own := getattr(member, field)) is not None
                and self._stored(field, own) != self._stored(field, kept)
            ]
        if loses_attributes(member, kept=0):
            fields.append("windows_attrs")
        return tuple(fields)

    def _stored(self, field: str, value: Any) -> Any:
        """What the header of a file says for ``value`` of a ``_FILE_FIELDS`` field.

        TAR has no "unknown owner"; 0 is what bsdtar writes for one. An unknown time
        is 0 too, because p7zip 16.02 takes a header with a blank time for damage."""
        if field == "mode":
            return (0o644 if value is None else value) & 0o7777
        if field in ("uid", "gid"):
            return value or 0
        if field in ("uname", "gname"):
            return value or ""
        micros = self.microseconds(value)
        return 0 if micros is None and field == "modified" else micros

    def _file_of(self, link: ArchiveMember) -> tuple[Any, ...]:
        """The ``_FILE_FIELDS`` of the file that the hard link ``link`` names."""
        return self._files[_name_key(link.link_target or "")]

    @override
    def begin(
        self,
        member: ArchiveMember,
        size: int | None,
        *,
        compression: CompressionAlgorithm | None,
        level: object,
    ) -> None:
        assert size is not None
        if member.type is MemberType.HARDLINK:
            # A tool that unpacks the link sets what its header says on the file itself.
            fields = self._file_of(member)
            member = member.replace(**dict(zip(_FILE_FIELDS, fields, strict=True)))
        header = self._header(member, size)
        self._before_last = max(0, size - 1) // _BLOCK * _BLOCK
        self._last = b""
        self._put_member(header, owed=size + -size % _BLOCK)
        if member.type in (MemberType.FILE, MemberType.HARDLINK):
            self._files[_name_key(member.name)] = tuple(
                getattr(member, field) for field in _FILE_FIELDS
            )

    @override
    def data(self, chunk: bytes) -> None:
        """Write ``chunk`` but for what belongs to the member's last block.

        ``end`` writes that block, padding included, in one piece. So the member can
        become whole only in a write that a pipe takes whole or not at all."""
        now = chunk[: self._before_last]
        self._last += chunk[len(now) :]
        if now:
            self._before_last -= len(now)
            self._put_member(now, owed=self._owed[-1] - len(now))

    @override
    def end(self) -> None:
        if self._last:
            self._put_member(self._last.ljust(_BLOCK, b"\0"), owed=0)

    @override
    def finish(self) -> None:
        # One write, so that an interrupt can't leave the end marker without its
        # padding.
        end = 2 * _BLOCK
        self._put(b"\0" * (end + -(self._position + end) % _RECORD))

    @override
    def poison(self) -> None:
        # GNU tar and Python's tarfile read a TAR with no end marker as complete. They
        # refuse one whose last header promises data that is not there. An invalid
        # header won't do: ``tarfile`` ends the listing there without an error.
        block = _block(
            {
                (0, 100): INCOMPLETE_NAME.encode(),
                (100, 8): b"0000644\0",
                (108, 8): b"0000000\0",
                (116, 8): b"0000000\0",
                (124, 12): b"%011o\0" % (1 << 20),
                (136, 12): b"00000000000\0",
                (156, 1): b"0",
            }
        )
        # A reader that still waits for data takes blocks for it, and is content once
        # it has them all. So the number of blocks must be none of those it can be
        # waiting for: with fewer the member is short, and with more the next one is
        # read as a header. No block is needed when it surely waits for some.
        blocks = 0
        while blocks * _BLOCK in self._owed:
            blocks += 1
        self._put(block * blocks)

    def _header(self, member: ArchiveMember, size: int) -> bytes:
        records: dict[str, bytes] = {}
        fields: dict[tuple[int, int], bytes] = {}
        name = encode_name(member.name, what="name")
        prefix_and_name = _split(name)
        if prefix_and_name is None or not name.isascii():
            records["path"] = name
        prefix, short = prefix_and_name or (b"", name[:100])
        fields[0, 100], fields[345, 155] = short, prefix

        if member.type is MemberType.OTHER:
            kind = member.extra[EXTRA_SPECIAL_FILE_TYPE]
            typeflag = _SPECIAL_TYPES[kind]
            device = self._device(member)
            if kind != "fifo" and device is not None:
                fields[329, 8], fields[337, 8] = device
        else:
            typeflag = _TYPES[member.type]
        fields[156, 1] = typeflag

        if member.is_link:
            target = encode_name(member.link_target or "", what="link target")
            if len(target) > 100 or not target.isascii():
                records["linkpath"] = target
            fields[157, 100] = target[:100]

        mode = member.mode
        if mode is None:
            mode = {
                MemberType.DIRECTORY: 0o755,
                MemberType.SYMLINK: 0o777,
            }.get(member.type)
        fields[100, 8] = b"%07o\0" % self._stored("mode", mode)

        def number(key: str, offset: int, width: int, value: int) -> None:
            field = _octal(value, width)
            if field is None:
                records[key] = b"%d" % value
                field = b"%0*o\0" % (width - 1, 0)
            fields[offset, width] = field

        number("uid", 108, 8, self._stored("uid", member.uid))
        number("gid", 116, 8, self._stored("gid", member.gid))
        number("size", 124, 12, size)

        for key, offset, owner in (
            ("uname", 265, member.uname),
            ("gname", 297, member.gname),
        ):
            value = encode_name(self._stored(key, owner), what=key)
            if len(value) > 31 or not value.isascii():
                records[key] = value
                value = b""
            fields[offset, 32] = value

        self._times(member, records, fields)
        if comment := member_comment(member):
            records["comment"] = encode_name(comment, what="comment")
        for key, text in member.extra.get(TarExtra.PAX_HEADERS, {}).items():
            if key.startswith(_COPIED_RECORDS):
                records[key] = encode_name(text, what=key)
        return self._extended(name, records) + _block(fields)

    def _times(
        self,
        member: ArchiveMember,
        records: dict[str, bytes],
        fields: dict[tuple[int, int], bytes],
    ) -> None:
        modified = self._stored("modified", member.modified)
        seconds, fraction = divmod(modified, 1_000_000)
        field = _octal(seconds, 12)
        if fraction or field is None:
            records["mtime"] = _decimal_time(modified)
        if field is not None:
            fields[136, 12] = field
        for key, moment in (
            ("atime", member.accessed),
            ("ctime", member.ctime),
            ("LIBARCHIVE.creationtime", member.created),
        ):
            micros = self.microseconds(moment)
            if micros is not None:
                records[key] = _decimal_time(micros)

    @staticmethod
    def _extended(name: bytes, records: dict[str, bytes]) -> bytes:
        """The pax header before a member, or nothing when it needs none."""
        if not records:
            return b""
        body = b""
        try:
            for value in records.values():
                value.decode("utf-8")
        except UnicodeDecodeError:
            # Names in another encoding are kept byte for byte, and marked so.
            body = _record("hdrcharset", b"BINARY")
        body += b"".join(_record(k, v) for k, v in sorted(records.items()))
        size = _octal(len(body), 12)
        assert size is not None
        base = name.rstrip(b"/").rpartition(b"/")[2]
        header = _block(
            {
                # GNU tar puts its process id in this name; a fixed one keeps the
                # output the same from run to run.
                (0, 100): (b"PaxHeaders/" + base)[:100],
                (100, 8): b"0000644\0",
                (108, 8): b"0000000\0",
                (116, 8): b"0000000\0",
                (124, 12): size,
                (136, 12): b"00000000000\0",
                (156, 1): b"x",
            }
        )
        return header + body + b"\0" * (-len(body) % _BLOCK)
