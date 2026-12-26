"""The CPIO reader: the four header variants, read in one forward pass.

On-disk layout, one member after another, then a member named ``TRAILER!!!``::

    [ header ][ name, NUL-terminated ][ pad ][ data ][ pad ]

The variants differ only in the header and the padding:

- **Binary** (``cpio -H bin``): 26 bytes of 16-bit words, in the writer's byte order,
  told apart by the magic ``0o070707``. Name and data are padded to 2 bytes.
- **odc** (``-H odc``, POSIX.1 "portable"): 76 bytes of octal ASCII fields after
  ``070707``. No padding. afio writes odc too, but switches a member to its *large*
  header (``070727``, 116 bytes of mostly hexadecimal fields, as libarchive reads it)
  as afio(1) says, for a file over 2 GB, a uid or gid over 65535, or an archive of
  more than 64K hard-linked files. That header has odc's rules otherwise, so the
  archive is still ``odc``.
- **newc** (``-H newc``, SVR4) and **crc** (``-H crc``): 110 bytes of hexadecimal ASCII
  fields after ``070701`` or ``070702``. Name and data are padded to 4 bytes. In crc,
  the header's ``check`` field is the 32-bit sum of the data bytes.

A symlink's target is its data. Device nodes, FIFOs and sockets are ``OTHER`` members,
as in every format archivey reads.

Hard links are files that share a device and inode number. binary and odc store the
data with every link; this reader lists the first as a ``FILE`` and the later ones as
``HARDLINK`` members to it, whose copy of the data is skipped. Those variants keep few
bits of the inode number, so two unrelated files can share one: a later file whose data
has another size than the first's is a ``FILE`` of its own. newc and crc store the
data with the **last** link only, the earlier ones empty. archivey's hard links name an
earlier member only, so the reader holds the empty links back until the link with the
data arrives, yields that one as the ``FILE``, then the held ones as ``HARDLINK``
members to it. The member order is then not quite the archive's. A group whose data
never arrives (all its links empty, as for an empty file) is yielded at the trailer:
the first as an empty ``FILE``, the rest as links to it.

Archives written one after another read as one, as the Linux kernel reads an initramfs:
after a trailer and any zero padding, another ASCII header starts the next archive,
whose inode numbers are its own, and the magic of a compressor the kernel knows starts a
compressed one, read to the end of the file through :meth:`ReaderContext.open_nested`
(``_next_archive``). Anything else is reported as trailing data.

The reader is written against ``archivey.formats`` and archivey's public names, apart
from the salvage search's (``archivey.internal.salvage``), which has no public name yet
(``tests/test_plugin_modules_use_public_api.py`` lists what it may use). The binary
variant's check for detection is archivey's own (``internal/hint_checks.py``), so that a
binary CPIO is recognised without this package too. With
``ArchiveyConfig(salvage=...)`` the walk searches past damage for the next header
(``_search``). Handbook page:
``dev-docs/formats/cpio.md``.
"""

from __future__ import annotations

import io
import re
import struct
import typing
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, BinaryIO, cast

from archivey.diagnostics import (
    ArchiveEofContext,
    DiagnosticCode,
    SpecialFileDataContext,
    UnknownMemberTypeContext,
)
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.formats import (
    DEFAULT_TRAILING_SCAN,
    ForwardStream,
    Magic,
    MemberDigest,
    MemberSpan,
    ReaderArchiveInfo,
    ReaderContext,
    SequentialFormatHandler,
    SequentialReader,
    unix_member_type,
)
from archivey.internal.salvage import HeaderSearch, WalkSalvage, walk_salvage
from archivey.terminal import quoted
from archivey.types import (
    EXTRA_SPECIAL_FILE_TYPE,
    ArchiveFormat,
    ArchiveInfoExtra,
    ArchiveMember,
    MemberType,
    StreamFormat,
)
from archivey_package_formats import CPIO, CpioExtra

# ``typing.override`` (Python 3.12) where there is one. A format written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

TRAILER = b"TRAILER!!!"
# A stored name longer than this is damage: no file system takes a path this long, and
# newc's 32-bit name size would otherwise let a header ask for 4 GiB.
MAX_NAME_BYTES = 64 * 1024

_BINARY_LE = b"\xc7\x71"  # 0o070707 as a little-endian 16-bit word
_BINARY_BE = b"\x71\xc7"
_ODC = b"070707"
_NEWC = b"070701"
_CRC = b"070702"
_AFIO_LARGE = b"070727"


# The ASCII magics, afio's large header among them: it is an odc member's header.
_ASCII_MAGICS = frozenset({_ODC, _AFIO_LARGE, _NEWC, _CRC})
# The smallest ASCII header: what one read may take of a later archive.
_ODC_SIZE = 76
_NEWC_SIZE = 110
_AFIO_HEADER_SIZE = 116
# Each field of a header the salvage search checks: digits only, and afio's four
# separators where they go. afio's 4-byte flag is not read, so it is not checked;
# its xsize must be 0, since the walk refuses a header with extra bytes.
_NEWC_DIGITS = re.compile(rb"[0-9A-Fa-f]{104}\Z")
_ODC_DIGITS = re.compile(rb"[0-7]{70}\Z")
_AFIO_DIGITS = re.compile(
    rb"[0-9A-Fa-f]{24}m[0-7]{6}[0-9A-Fa-f]{48}n[0-9A-Fa-f]{4}.{4}0000s[0-9A-Fa-f]{16}:\Z",
    re.DOTALL,
)


def _fixed_size(magic: bytes) -> int:
    """The size of the ASCII header with ``magic``, before its name."""
    if magic == _ODC:
        return _ODC_SIZE
    if magic == _AFIO_LARGE:
        return _AFIO_HEADER_SIZE
    return _NEWC_SIZE


def _name_size(window: bytes, at: int, magics: frozenset[bytes]) -> int | None:
    """The name size of the ASCII header at ``at`` of ``window`` when its magic is
    one of ``magics``, every field holds digits only and the size is in range;
    ``None`` otherwise, or when the header does not fit in ``window``."""
    magic = window[at : at + 6]
    if magic not in magics:
        return None
    if magic == _ODC:
        fields = window[at + 6 : at + _ODC_SIZE]
        if not _ODC_DIGITS.match(fields):
            return None
        name_size = int(fields[53:59], 8)
    elif magic == _AFIO_LARGE:
        fields = window[at + 6 : at + _AFIO_HEADER_SIZE]
        if not _AFIO_DIGITS.match(fields):
            return None
        name_size = int(fields[80:84], 16)
    else:
        fields = window[at + 6 : at + _NEWC_SIZE]
        if not _NEWC_DIGITS.match(fields):
            return None
        name_size = int(fields[88:96], 16)
    return name_size if 1 <= name_size <= MAX_NAME_BYTES else None


def _passes(window: bytes, at: int, magics: frozenset[bytes]) -> bool:
    """Whether a header the salvage search accepts starts at ``at`` of ``window``:
    its magic is one of ``magics``, every field parses, the name size is in range
    and the name ends with its NUL there."""
    name_size = _name_size(window, at, magics)
    if name_size is None:
        return False
    end = at + _fixed_size(window[at : at + 6]) + name_size
    return end <= len(window) and window[end - 1] == 0


def _header_search(magics: frozenset[bytes], step: int) -> HeaderSearch:
    """The salvage search for the headers of ``magics``, at every ``step`` bytes."""

    def find_header(window: bytes, start: int, stop: int) -> int | None:
        at = start
        while True:
            # The ASCII magics share their first four bytes. The end bound lets a
            # match start only before ``stop``.
            i = window.find(b"0707", at, stop + 3)
            if i < 0:
                return None
            if i % step == 0 and _passes(window, i, magics):
                return i
            at = i + 1

    def next_header(header: bytes) -> int | None:
        name_size = _name_size(header, 0, magics)
        if name_size is None:
            return None
        fixed = _fixed_size(header[:6])
        if header[:6] == _ODC:
            return fixed + name_size + int(header[65:76], 8)
        if header[:6] == _AFIO_LARGE:
            # Its size fields are read only by the walk (``_read_header``).
            return None
        size = int(header[54:62], 16)
        data = fixed + name_size + _pad(fixed + name_size, 4)
        return data + size + _pad(size, 4)

    return HeaderSearch(
        find_header,
        step,
        _AFIO_HEADER_SIZE + MAX_NAME_BYTES,
        next_header=next_header,
        unaligned=_header_search(magics, 1) if step > 1 else None,
    )


class Variant(Enum):
    """A CPIO header variant, by the name GNU cpio's ``-H`` option gives it, and
    ``bin-be`` for a binary archive in the other byte order: GNU cpio writes ``bin`` in
    the host's order, and ``-H`` has no name for the other."""

    BINARY_LE = "bin"
    BINARY_BE = "bin-be"
    ODC = "odc"
    NEWC = "newc"
    CRC = "crc"


_BINARY_FIELDS = {
    Variant.BINARY_LE: struct.Struct("<12H"),
    Variant.BINARY_BE: struct.Struct(">12H"),
}
_ODC_WIDTHS = (6, 6, 6, 6, 6, 6, 6, 11, 6, 11)  # after the magic: 70 bytes
_NEWC_FIELDS = 13  # 8 hexadecimal digits each, after the magic: 104 bytes
# afio's large header after the magic, as (offset, width, base, name), and its four
# separator bytes: 110 bytes. The 4-byte flag at offset 84 is not read, as libarchive
# does not read it: afio's -Z compresses each file and stores the compressed bytes
# and size, which a reader hands back as they are. xsize is refused when non-zero,
# since nothing says where those bytes go and the next header could not be found.
_AFIO_LARGE_SIZE = 110
_AFIO_LARGE_FIELDS = (
    (0, 8, 16, "dev"),
    (8, 16, 16, "ino"),
    (25, 6, 8, "mode"),
    (31, 8, 16, "uid"),
    (39, 8, 16, "gid"),
    (47, 8, 16, "nlink"),
    (55, 8, 16, "rdev"),
    (63, 16, 16, "mtime"),
    (80, 4, 16, "namesize"),
    (88, 4, 16, "xsize"),
    (93, 16, 16, "filesize"),
)
_AFIO_LARGE_SEPARATORS = ((24, b"m"), (79, b"n"), (92, b"s"), (109, b":"))

_S_IFMT = 0o170000

# The magic each variant's salvage search looks for; binary has no search.
_VARIANT_MAGICS = {
    Variant.ODC: frozenset({_ODC, _AFIO_LARGE}),
    Variant.NEWC: frozenset({_NEWC}),
    Variant.CRC: frozenset({_CRC}),
}

# The variant each ASCII magic starts.
_VARIANT_OF_MAGIC = {
    magic: variant for variant, magics in _VARIANT_MAGICS.items() for magic in magics
}

# The compressors the Linux kernel reads an initramfs with, by the bytes it knows them
# by (``lib/decompress.c``; LZ4 is its legacy format).
_COMPRESSORS = (
    (b"\x1f\x8b", StreamFormat.GZIP),
    (b"BZh", StreamFormat.BZIP2),
    (b"\x5d\x00", StreamFormat.LZMA_ALONE),
    (b"\xfd7zXZ\x00", StreamFormat.XZ),
    (b"\x89LZO", StreamFormat("lzo")),
    (b"\x02\x21\x4c\x18", StreamFormat("lz4")),
    (b"\x28\xb5\x2f\xfd", StreamFormat.ZSTD),
)
_READ_SIZE = 64 * 1024

# How much of the file's end is read at the open to find the last trailer: room for the
# zero padding of any usual block size (GNU cpio's is 512 bytes, and 5120 with ``-B``).
_TAIL = 64 * 1024
# What stands before the trailer's name: each header's size and magics.
_TRAILER_HEADERS = (
    (_NEWC_SIZE, (_NEWC, _CRC)),
    (_ODC_SIZE, (_ODC,)),
    (_AFIO_HEADER_SIZE, (_AFIO_LARGE,)),
    (26, (_BINARY_LE, _BINARY_BE)),
)


@dataclass
class Header:
    """One member header, its fields as numbers."""

    variant: Variant
    offset: int
    dev: tuple[int, int]
    ino: int
    mode: int
    uid: int
    gid: int
    nlink: int
    mtime: int
    name_size: int
    file_size: int
    check: int = 0


class Sum32:
    """The crc variant's checksum: the sum of the data bytes, modulo 2**32. A
    ``Hasher`` for ``MemberDigest``."""

    def __init__(self) -> None:
        self._total = 0

    def update(self, data: bytes, /) -> None:
        self._total = (self._total + sum(data)) & 0xFFFFFFFF

    def digest(self) -> bytes:
        return self._total.to_bytes(4, "big")


@dataclass
class _LinkGroup:
    """The links of one file seen so far: the latest member that was yielded as the
    file (a later empty link names it); in binary and odc, the first one of each size;
    and in newc and crc, the empty links held back until the data arrives."""

    name: str | None = None
    by_size: dict[int, str] = field(default_factory=dict)
    held: list[_Held] = field(default_factory=list)


@dataclass(frozen=True)
class _Scan:
    """How salvage reached a member past the damage, for its
    ``MEMBER_FOUND_BY_SCAN`` record, made when the member is listed. ``held``: a
    newc or crc link the walk read and held for its data before the damage, which
    the default lists only if a link before the damage carries that data."""

    offset: int
    confirmed: bool
    searched: bool
    held: bool = False

    def report(self, salvage: WalkSalvage | None, member: ArchiveMember) -> None:
        assert salvage is not None
        salvage.found(
            member,
            offset=self.offset,
            confirmed=self.confirmed,
            searched=self.searched,
            held=self.held,
        )


@dataclass(frozen=True)
class _Held:
    """A newc or crc link that waits for its data, with the checksum its header has,
    which counts when the data never comes and the link is listed as an empty file."""

    link: ArchiveMember
    scan: _Scan | None
    digests: tuple[MemberDigest, ...]

    @property
    def may_be_file(self) -> bool:
        """Not for a header that the salvage search found and nothing confirms."""
        return self.scan is None or self.scan.confirmed or self.scan.held

    def as_file(self, salvage: WalkSalvage | None, past_damage: bool) -> MemberSpan:
        self.link.size = 0
        self._report(salvage, past_damage)
        return MemberSpan(self.link, 0, self.digests)

    def as_link(
        self, target: str, salvage: WalkSalvage | None, past_damage: bool
    ) -> MemberSpan:
        self.link.type = MemberType.HARDLINK
        self.link.link_target = target
        self.link.size = None
        self._report(salvage, past_damage)
        return MemberSpan(self.link, 0)

    def _report(self, salvage: WalkSalvage | None, past_damage: bool) -> None:
        """Record the link as found when salvage lists it and the default does not,
        which is when it is released past the damage."""
        if self.scan is not None and (past_damage or not self.scan.held):
            self.scan.report(salvage, self.link)


# What the held links are, in a limit error (ReaderContext.hold).
_HELD = "CPIO hard links waiting for their data"


def _pad(n: int, align: int) -> int:
    return -n % align


_BASE_DIGITS = {8: re.compile("[0-7]+"), 16: re.compile("[0-9A-Fa-f]+")}


def _number(raw: bytes, base: int, what: str, offset: int) -> int:
    try:
        text = raw.decode("ascii")
        # int() would also take spaces, a sign, underscores and a base prefix (0x, 0o).
        if not _BASE_DIGITS[base].fullmatch(text):
            raise ValueError(text)
        return int(text, base)
    except ValueError:
        raise CorruptionError(
            f"CPIO header at offset {offset}: the {what} field "
            f"{quoted(raw.decode('ascii', 'surrogateescape'))} is not a number"
        ) from None


class CpioReader(SequentialReader):
    """Walks a CPIO archive of any of the four variants."""

    # A symlink's target is its data: archivey reads it from the span while walking.
    link_target_in_data = True

    def __init__(self, context: ReaderContext) -> None:
        self._context = context
        self._variant: Variant | None = None
        # Whether a compressed archive follows the first: known at the open from the end
        # of the file, or, where the end cannot be read cheaply (a pipe), once the walk
        # is there.
        self._is_solid = self._may_end_compressed()

    @override
    def archive_info(self) -> ReaderArchiveInfo:
        variant = self._variant
        extra = ArchiveInfoExtra({})
        if variant is not None:
            extra[CpioExtra.VARIANT] = variant.value
        # A header variant is not a version: like TAR's, it is not in format_version.
        return ReaderArchiveInfo(is_solid=self._is_solid, extra=extra)

    def _may_end_compressed(self) -> bool:
        """Whether the file does not end as a plain archive does, in a trailer and zero
        padding: a compressed archive may then follow the first one. It is said at the
        open, since a caller may list a file only when that is cheap. A plain file that
        is cut, or has other data after it, is taken for one too, which errs on the
        costly side."""
        tail = self._context.read_tail(_TAIL)
        return tail is not None and not _ends_in_trailer(tail)

    # The walk ---------------------------------------------------------------------

    @override
    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        groups: dict[tuple[object, ...], _LinkGroup] = {}
        # Salvage (``ArchiveyConfig(salvage=...)``): the layer's search, the first
        # damage the walk met, where the next search starts, and the origin of the
        # candidate positions (0, or a header found after a lost start).
        salvage = walk_salvage(self._context, stream)
        damage: CorruptionError | None = None
        search_from: int | None = None
        # What the walk carries from one header to the next: the variant and the
        # origin of the candidate positions (0, or the header that set the variant
        # after a lost start). This walk's own, so a walk started over (after a
        # limit, or to reach member data) decides them again from the archive, and
        # set in one place below, from a header the walk counts.
        variant: Variant | None = None
        base = 0
        # The first bytes of the next header, read to find a later archive's start.
        head = b""
        # The link held last before any damage, while the header after it is unread.
        last_held: tuple[_LinkGroup, int] | None = None
        while True:
            # Whether the search found this header, or the walk walked on to it.
            searched = search_from is not None
            if search_from is not None:
                assert salvage is not None and damage is not None
                hit = self._search(salvage, stream, search_from, base, variant)
                search_from = None
                if hit is None:
                    # The pass ends in the damage error, with no trailer: the links
                    # still held for data are listed as at a trailer (recall first).
                    yield from self._flush(groups, salvage, past_damage=True)
                    raise salvage.ending(damage)
                header, raw = hit
            else:
                offset = stream.offset - len(head)
                start, head = head, b""
                try:
                    header, raw = self._read_entry(stream, variant, start)
                    last_held = None
                except CorruptionError as err:
                    if (
                        salvage is None
                        or not salvage.is_damage(err)
                        or self._search_magics(salvage, variant) is None
                    ):
                        raise
                    # Damage: the walk searches on from the damaged header, and the
                    # pass ends in this error.
                    if damage is None and last_held is not None:
                        # The header after the last link held before the damage
                        # is the damage: nothing confirms that link.
                        group, at = last_held
                        held = group.held[at]
                        assert held.scan is not None
                        group.held[at] = replace(
                            held, scan=replace(held.scan, confirmed=False)
                        )
                    damage = damage or err
                    search_from = offset
                    continue
            if raw == TRAILER:
                if variant is None:
                    self._variant = header.variant
                yield from self._flush(groups, salvage, past_damage=damage is not None)
                head = self._next_archive(stream)
                at = stream.offset - len(head)
                if head[:6] in _VARIANT_OF_MAGIC:
                    # The inode numbers of the archive before mean nothing in it.
                    groups.clear()
                    last_held = None
                    variant = _VARIANT_OF_MAGIC[head[:6]]
                    aligned = at if salvage is None else salvage.alignment_of(at)
                    base = base if aligned is None else aligned
                    continue
                if head:
                    try:
                        for span in self._compressed_archive(stream, head, at):
                            if damage is not None:
                                _Scan(at, True, False).report(salvage, span.member)
                            yield span
                    except CorruptionError as err:
                        # The pass ends in the first damage, here too.
                        if damage is None or salvage is None:
                            raise
                        if not salvage.is_damage(err):
                            raise
                        raise salvage.ending(damage) from err
                if salvage is not None:
                    if damage is not None:
                        raise salvage.ending(damage)
                    salvage.state.finish()
                return
            scan: _Scan | None = None
            if damage is not None:
                # Past the damage every member is one the default does not list: the
                # one the search found, and those walked on from it.
                assert salvage is not None
                if not searched and not salvage.holds(stream.offset + header.file_size):
                    # Data that runs past the layer's end, as ``_search`` refuses for
                    # a found header: not listed, since reading it would end the pass
                    # in TruncatedError. The search goes on past this header.
                    search_from = salvage.after(header.offset)
                    continue
                confirmed = self._confirmed(salvage, header, stream.offset)
                # Recorded when the member is listed: a link held for its data
                # may never be.
                scan = _Scan(header.offset, confirmed, searched)
                if not confirmed:
                    # No claim on its data: the search goes on inside it, past this
                    # header, which it must not find again.
                    search_from = salvage.after(header.offset)
            # The one place a header's effects on the rest of the walk are decided.
            # A header nothing confirms (``unconfirmed``) is listed, and changes
            # nothing else: not the variant or the alignment of later searches, and
            # not a hard-link group (it never becomes the group's file, whose name
            # and data the group's links take, and releases no held link).
            unconfirmed = scan is not None and not scan.confirmed
            if variant is None and not unconfirmed:
                variant = self._variant = header.variant
                # In the decoded stream's offsets (``WalkSalvage.alignment_of``).
                aligned = (
                    header.offset
                    if salvage is None
                    else salvage.alignment_of(header.offset)
                )
                if aligned is not None:
                    base = aligned
            member = self._member(header, raw)
            size = header.file_size
            # A file that shares its inode with another.
            key: tuple[object, ...] = (header.dev, header.ino)
            if not self._defers_link_data(header):
                # binary and odc cut the inode number to 16 or 18 bits, so unrelated
                # files can share it. The names of one file also share what its inode
                # holds, and every header repeats it.
                key += (header.mode, header.uid, header.gid, header.nlink, header.mtime)
            linked = member.type is MemberType.FILE and header.nlink > 1
            if linked:
                group = groups.setdefault(key, _LinkGroup())
                # A conforming newc or crc writer stores the data with one link only.
                # A later name that carries data of its own anyway is read as a file
                # of its own, as GNU cpio's copy-in and 7-Zip extract it. binary and
                # odc repeat the data with every link, so data of a size the group
                # does not have yet is another file, alike in all that the key holds.
                # In odc, a later name with no data is a link and no file of its own:
                # afio stores later links with no data.
                if self._defers_link_data(header):
                    own_data = size > 0
                else:
                    own_data = size not in group.by_size and (
                        size > 0 or header.variant is not Variant.ODC
                    )
                if group.name is not None and not own_data:
                    # A later link of a file already yielded. binary and odc repeat
                    # the data here, which is skipped as the span's unread bytes; afio
                    # (odc only) leaves it out.
                    member.type = MemberType.HARDLINK
                    member.link_target = group.by_size.get(size, group.name)
                    member.size = None
                elif size == 0 and self._defers_link_data(header):
                    # newc keeps the data with the last link: hold this one back,
                    # counted toward the listing's limits while it waits.
                    self._context.hold(member, reason=_HELD)
                    if salvage is not None and scan is None:
                        # Before the damage: listed by salvage alone if the pass
                        # gets past the damage before its data comes.
                        scan = _Scan(header.offset, True, False, held=True)
                        last_held = (group, len(group.held))
                    group.held.append(
                        _Held(member, scan, self._digests(header, member))
                    )
                    stream.skip(size + self._data_pad(header))
                    continue
                elif unconfirmed:
                    linked = False
                else:
                    # The link that is yielded as the FILE: the first one in binary
                    # and odc, the one carrying the data in newc and crc.
                    group.name = member.name
                    if not self._defers_link_data(header):
                        group.by_size[size] = member.name
            if scan is not None:
                scan.report(salvage, member)
            yield MemberSpan(member, size, self._digests(header, member))
            if search_from is None:
                # Not after a member the walk cannot confirm: it moves back into
                # the data to search on, and the pad is not where it reads next.
                stream.skip(self._data_pad(header))
            if linked and member.type is MemberType.FILE:
                group = groups[key]
                for held in group.held:
                    yield held.as_link(member.name, salvage, damage is not None)
                group.held.clear()

    def _read_entry(
        self, stream: ForwardStream, variant: Variant | None, head: bytes = b""
    ) -> tuple[Header, bytes]:
        """The next header and its name, and the name's padding. The NULs that end the
        name are taken off: a writer may count several to align the data
        (``dracut-cpio``, ``gen_init_cpio -a``).
        A header of another variant than ``variant``, the walk's, is damage. ``head``
        is what the walk has read of the header already: its magic at least, or nothing."""
        header = self._read_header(stream, variant, head)
        raw = stream.read_exact(header.name_size)
        if raw[-1:] != b"\0":
            raise CorruptionError(
                f"CPIO header at offset {header.offset}: the name is not NUL-terminated"
            )
        stream.skip(self._name_pad(header))
        return header, raw.rstrip(b"\0")

    # Salvage ------------------------------------------------------------------------

    @staticmethod
    def _search_magics(
        salvage: WalkSalvage, variant: Variant | None
    ) -> frozenset[bytes] | None:
        """The magics the salvage search looks for: ``variant``, the one the archive
        showed, any of the three ASCII ones after a lost start, or ``None`` for a
        binary archive, which has no search."""
        if variant is None:
            if salvage.lost_start:
                return _ASCII_MAGICS
            # The first header failed: its magic still names the variant.
            magic = salvage.read_at(0, len(_ODC))
            if magic == _AFIO_LARGE:
                return _VARIANT_MAGICS[Variant.ODC]
            return frozenset({magic}) if magic in _ASCII_MAGICS else None
        return _VARIANT_MAGICS.get(variant)

    def _search(
        self,
        salvage: WalkSalvage,
        stream: ForwardStream,
        start: int,
        base: int,
        variant: Variant | None,
    ) -> tuple[Header, bytes] | None:
        """The next header of ``variant`` (any ASCII one while it is ``None`` after
        a lost start, at every byte) the salvage search finds from ``start`` that
        the walk reads and whose data the layer holds; the stream is moved to after
        its name. ``None`` when none is found."""
        magics = self._search_magics(salvage, variant)
        assert magics is not None
        step = 1 if _ODC in magics else 4
        while True:
            result = salvage.search(
                _header_search(magics, step), start=start, base=base % step
            )
            if result.found is None:
                return None
            at = result.found
            salvage.seek(at)
            try:
                header, raw = self._read_entry(stream, variant)
            except CorruptionError as exc:
                if not salvage.is_damage(exc):
                    raise
                start = salvage.rejected(at)
                continue
            if not salvage.holds(stream.offset + header.file_size):
                start = salvage.rejected(at)
                continue
            return header, raw

    def _confirmed(self, salvage: WalkSalvage, header: Header, data_at: int) -> bool:
        """Whether the header after a found member's data, which starts at
        ``data_at``, passes the search's check (the trailer included)."""
        after = data_at + header.file_size + self._data_pad(header)
        magics = _VARIANT_MAGICS[header.variant]
        head = salvage.read_at(after, _AFIO_HEADER_SIZE)
        name_size = _name_size(head, 0, magics)
        if name_size is None:
            return False
        fixed = _fixed_size(head[:6])
        whole = head[:fixed] + salvage.read_at(after + fixed, name_size)
        return _passes(whole, 0, magics)

    @staticmethod
    def _flush(
        groups: dict[tuple[object, ...], _LinkGroup],
        salvage: WalkSalvage | None,
        *,
        past_damage: bool,
    ) -> Iterator[MemberSpan]:
        """At the end of the walk (a trailer, or the damage error past the damage):
        the links whose data never arrived, the first as an empty file and the rest
        as links to it. A link that may not be the group's file is an empty file of its
        own when the group has no other."""
        for group in groups.values():
            file = next((held for held in group.held if held.may_be_file), None)
            if file is not None:
                yield file.as_file(salvage, past_damage)
            for held in group.held:
                if file is None:
                    yield held.as_file(salvage, past_damage)
                elif held is not file:
                    yield held.as_link(file.link.name, salvage, past_damage)

    @staticmethod
    def _defers_link_data(header: Header) -> bool:
        """True for a newc or crc header, whose variant stores a hard-linked file's
        data with one link only, normally the last. Decided by the header itself,
        as ``_data_pad`` is: after a lost start the walk's variant can be unset
        while an unconfirmed header is handled."""
        return header.variant in (Variant.NEWC, Variant.CRC)

    def _read_header(
        self, stream: ForwardStream, walks: Variant | None, head: bytes
    ) -> Header:
        """The next header, whose first bytes are ``head``; one of another variant
        than ``walks``, the walk's variant once a header settled it, is damage."""
        offset = stream.offset - len(head)
        # What is read already of the fields after an ASCII magic.
        magic, fields = head[:6] or stream.read(2), head[6:]
        if len(magic) < 2:
            if offset == 0 and not magic:
                raise TruncatedError("CPIO archive is empty")
            raise TruncatedError(
                f"CPIO archive ends at offset {offset + len(magic)} without its trailer"
            )
        if magic in (_BINARY_LE, _BINARY_BE):
            variant = Variant.BINARY_LE if magic == _BINARY_LE else Variant.BINARY_BE
            header = self._binary_header(stream, variant, offset)
        else:
            magic += stream.read_exact(6 - len(magic))
            if magic == _ODC:
                header = self._odc_header(stream, offset, fields)
            elif magic == _AFIO_LARGE:
                header = self._afio_large_header(stream, offset, fields)
            elif magic in (_NEWC, _CRC):
                variant = Variant.NEWC if magic == _NEWC else Variant.CRC
                header = self._newc_header(stream, variant, offset, fields)
            else:
                raise CorruptionError(f"No CPIO header at offset {offset}")
        if walks is not None and header.variant is not walks:
            raise CorruptionError(
                f"CPIO header at offset {offset} is {header.variant.value}, in a "
                f"{walks.value} archive"
            )
        if header.name_size == 0 or header.name_size > MAX_NAME_BYTES:
            raise CorruptionError(
                f"CPIO header at offset {offset}: a name of {header.name_size} bytes"
            )
        return header

    def _binary_header(
        self, stream: ForwardStream, variant: Variant, offset: int
    ) -> Header:
        fields = stream.read_struct(_BINARY_FIELDS[variant])
        dev, ino, mode, uid, gid, nlink, _rdev, mtime_hi, mtime_lo = fields[:9]
        name_size, size_hi, size_lo = fields[9:]
        return Header(
            variant,
            offset,
            (dev, 0),
            ino,
            mode,
            uid,
            gid,
            nlink,
            mtime_hi << 16 | mtime_lo,
            name_size,
            size_hi << 16 | size_lo,
        )

    def _odc_header(self, stream: ForwardStream, offset: int, raw: bytes) -> Header:
        raw += stream.read_exact(sum(_ODC_WIDTHS) - len(raw))
        names = ("dev", "ino", "mode", "uid", "gid", "nlink", "rdev", "mtime")
        names += ("namesize", "filesize")
        values = []
        at = 0
        for width, name in zip(_ODC_WIDTHS, names, strict=True):
            values.append(_number(raw[at : at + width], 8, name, offset))
            at += width
        dev, ino, mode, uid, gid, nlink, _rdev, mtime, name_size, size = values
        return Header(
            Variant.ODC,
            offset,
            (dev, 0),
            ino,
            mode,
            uid,
            gid,
            nlink,
            mtime,
            name_size,
            size,
        )

    def _afio_large_header(
        self, stream: ForwardStream, offset: int, raw: bytes
    ) -> Header:
        """afio's large header: an odc member whose fields need more digits."""
        raw += stream.read_exact(_AFIO_LARGE_SIZE - len(raw))
        for at, separator in _AFIO_LARGE_SEPARATORS:
            if raw[at : at + 1] != separator:
                raise CorruptionError(
                    f"CPIO header at offset {offset}: no {separator.decode()!r} "
                    f"separator in an afio large header"
                )
        values = {
            name: _number(raw[at : at + width], base, name, offset)
            for at, width, base, name in _AFIO_LARGE_FIELDS
        }
        if values["xsize"]:
            # Bytes afio may add to the header; neither libarchive nor this reader
            # knows where they go, so their member cannot be found.
            raise UnsupportedFeatureError(
                f"CPIO header at offset {offset}: an afio large header with "
                f"{values['xsize']} bytes of extra data"
            )
        return Header(
            Variant.ODC,
            offset,
            (values["dev"], 0),
            values["ino"],
            values["mode"],
            values["uid"],
            values["gid"],
            values["nlink"],
            values["mtime"],
            values["namesize"],
            values["filesize"],
        )

    def _newc_header(
        self, stream: ForwardStream, variant: Variant, offset: int, raw: bytes
    ) -> Header:
        raw += stream.read_exact(8 * _NEWC_FIELDS - len(raw))
        names = ("ino", "mode", "uid", "gid", "nlink", "mtime", "filesize")
        names += ("devmajor", "devminor", "rdevmajor", "rdevminor", "namesize", "check")
        values = [
            _number(raw[i * 8 : i * 8 + 8], 16, name, offset)
            for i, name in enumerate(names)
        ]
        ino, mode, uid, gid, nlink, mtime, size, major, minor = values[:9]
        name_size, check = values[11:]
        return Header(
            variant,
            offset,
            (major, minor),
            ino,
            mode,
            uid,
            gid,
            nlink,
            mtime,
            name_size,
            size,
            check,
        )

    def _name_pad(self, header: Header) -> int:
        if header.variant is Variant.ODC:
            return 0
        if header.variant in (Variant.NEWC, Variant.CRC):
            return _pad(110 + header.name_size, 4)
        return _pad(26 + header.name_size, 2)

    def _data_pad(self, header: Header) -> int:
        if header.variant is Variant.ODC:
            return 0
        if header.variant in (Variant.NEWC, Variant.CRC):
            return _pad(header.file_size, 4)
        return _pad(header.file_size, 2)

    # Members ------------------------------------------------------------------------

    def _member(self, header: Header, raw: bytes) -> ArchiveMember:
        """The member a header describes, named as the archive stores it."""
        context = self._context
        size = header.file_size
        # A device, FIFO or socket is OTHER, as in every format archivey reads; with
        # data it is a FILE whose bytes are the content (DR-25).
        member_type, special = unix_member_type(header.mode, has_data=size > 0)
        name, name_encoding = context.decode_name_and_encoding(raw)
        member = ArchiveMember(
            type=member_type,
            name=name,
            raw_name=raw,
            name_encoding=name_encoding,
            size=size if member_type is MemberType.FILE else None,
            mode=header.mode & 0o7777,
            uid=header.uid,
            gid=header.gid,
        )
        context.set_unix_time(member, "modified", header.mtime, source="cpio")
        if special is not None:
            member.extra[EXTRA_SPECIAL_FILE_TYPE] = special
        if special == "unknown":
            kind = header.mode & _S_IFMT
            context.report(
                DiagnosticCode.MEMBER_TYPE_UNKNOWN,
                f"CPIO member {member.name!r} has the unknown file type {kind:#o}",
                UnknownMemberTypeContext(
                    member_name=member.name,
                    stored_type=f"{kind:#o}",
                    size=member.size,
                ),
                member=member,
            )
        elif special is not None and size:
            context.report(
                DiagnosticCode.MEMBER_SPECIAL_FILE_HAS_DATA,
                f"CPIO member {member.name!r} is a {special} with {size} bytes "
                "of data; listed as a file",
                SpecialFileDataContext(
                    member_name=member.name, special_file_type=special, size=size
                ),
                member=member,
            )
        return member

    def _digests(
        self, header: Header, member: ArchiveMember
    ) -> tuple[MemberDigest, ...]:
        # Only a FILE's sum is declared: GNU cpio stores none for a symlink (0 in the
        # field), so checking one would refuse good archives.
        if header.variant is not Variant.CRC or member.type is not MemberType.FILE:
            return ()
        return (MemberDigest("cpio-crc", header.check.to_bytes(4, "big"), Sum32),)

    def _next_archive(self, stream: ForwardStream) -> bytes:
        """After a trailer: the first bytes of the archive that follows its zero
        padding, from an ASCII CPIO magic or a compressor's (``_COMPRESSORS``) on.
        Empty when there is none; other bytes within the first MiB are reported.

        A binary header is not looked for: two bytes are too weak a magic to tell it
        from other data, and no kernel reads one."""
        end = stream.offset
        head = b""
        limit = end + DEFAULT_TRAILING_SCAN
        while not head:
            # Nothing read can be given back, so a read takes no more than the smallest
            # header there may be: what it took goes on to the header's parse. It takes
            # what has arrived: a compressed archive's first bytes may be fewer.
            group = stream.read1(min(_ODC_SIZE, limit - stream.offset))
            if not group:
                return b""
            head = group.lstrip(b"\0")
        while len(head) < 6 and _compressor(head) is None:
            more = stream.read1(6 - len(head))
            if not more:
                break
            head += more
        if head[:6] in _VARIANT_OF_MAGIC or _compressor(head) is not None:
            return head
        at = stream.offset - len(head) - end
        self._context.report(
            DiagnosticCode.ARCHIVE_TRAILING_DATA,
            f"CPIO archive has data {at} bytes after its trailer",
            ArchiveEofContext(
                format="cpio",
                expected_marker="zeros_to_eof",
                observed_bytes=at,
                observed_kind="nonzero",
            ),
        )
        return b""

    def _compressed_archive(
        self, stream: ForwardStream, head: bytes, at: int
    ) -> Iterator[MemberSpan]:
        """The members of the compressed archive that starts with ``head``, ``at`` bytes
        into this CPIO data, and runs to the end of ``stream``."""
        compressor = _compressor(head)
        assert compressor is not None
        # Known only now where the end was not read, or when a plain archive ends the
        # file after this one.
        self._is_solid = True
        rest = cast(BinaryIO, io.BufferedReader(_Rest(head, stream), _READ_SIZE))
        try:
            yield from self._context.open_nested(
                rest, ArchiveFormat(CPIO.container, compressor)
            )
        except ArchiveyError as exc:
            # Its offsets count in the decoded archive, not in the file. This archive
            # can itself be the decoded data of another, which adds a note of its own.
            exc.add_note(
                f"in a compressed archive that starts at offset {at} of the CPIO data "
                f"around it; an offset in an earlier line counts from the start of its "
                f"decoded data"
            )
            raise


class _Rest(io.RawIOBase):
    """``head``, then what is left of ``stream``."""

    def __init__(self, head: bytes, stream: ForwardStream) -> None:
        self._head = head
        self._stream = stream

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, buffer: Any) -> int:
        data = self._head[: len(buffer)]
        self._head = self._head[len(data) :]
        data = data or self._stream.read1(len(buffer))
        buffer[: len(data)] = data
        return len(data)


def _ends_in_trailer(tail: bytes) -> bool:
    """Whether ``tail``, the end of a file, is a plain archive's trailer and padding.

    The trailer's header must be there whole: a compressor may leave the name as it is
    (LZ4 does at the end of its data), but not the runs of zeros in the header.
    """
    tail = tail.rstrip(b"\0")
    if not tail.endswith(TRAILER):
        return False
    name = len(tail) - len(TRAILER)
    return any(
        name >= size and tail.startswith(magics, name - size)
        for size, magics in _TRAILER_HEADERS
    )


def _compressor(head: bytes) -> StreamFormat | None:
    """The compressor whose stream starts with ``head``."""
    for magic, compressor in _COMPRESSORS:
        if head.startswith(magic):
            return compressor
    return None


class CpioHandler(SequentialFormatHandler):
    """CPIO archives in the binary, odc, newc and crc variants: ``.cpio``."""

    format = CPIO
    extra_keys = (CpioExtra.VARIANT,)
    extensions = (".cpio",)
    magic = (
        Magic(0, _ODC),
        Magic(0, _NEWC),
        Magic(0, _CRC),
        # afio's large header, on an archive whose first member needs it.
        Magic(0, _AFIO_LARGE),
    )
    uses_encoding = True

    @override
    def open_sequential(self, context: ReaderContext) -> CpioReader:
        return CpioReader(context)
