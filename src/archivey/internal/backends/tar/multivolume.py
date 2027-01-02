"""GNU tar multi-volume sets (``tar -M``): find the headers to drop between volumes,
and check the volumes join.

``tar -c -M -L SIZE -f v1.tar -f v2.tar …`` cuts one archive into volumes of ``SIZE``
KiB. Every volume after the first opens with headers that are not part of the
archive: an optional ``V`` volume label (``-V``), then an ``M`` continuation header.
The ``M`` header names the member whose data runs on in this volume, how many of its
bytes the earlier volumes hold (``offset``, at byte 369) and how many are left
(``size``). Its data follows at once. When a volume starts on the boundary before a
member with data, the ``M`` header still comes, with offset 0, and the member's own
header follows it. A volume that opens at the header of a member with data, or inside
its data, always has an ``M`` header. One that opens among the headers of a member with
no data, or among the long-name records before the header of one with data, may have
none (GNU tar writes one only once it has started a member with data, which depends on
where the record it writes ends), and neither has one that holds only the end of the
archive.

Dropping those headers leaves the archive GNU tar wrote, which the TAR reader reads
as one file. Each later volume is kept as a join (:class:`VolumeJoin`): where its
bytes start in the joined archive, and the ``M`` header's offset and size. The TAR
reader checks each member it walks against the joins inside it
(:meth:`StitchedTar.check_member`). Strictly inside a member with data, the ``M``
header names it (cut to 100 bytes, as GNU tar checks), and in its data offset plus
size is the member's size and size is the bytes left from the join; among its
headers the offset is 0. A volume missing from the middle, or volumes in the wrong
order, fail that check, except a missing volume that both started and ended between
members or among the headers before a member's data (an ``M`` header there names a later
member, if any, and nothing can be compared), which neither archivey nor GNU tar can
see. One that ended inside a member's data is not seen either when the next volume, with
no ``M`` header, opens on bytes that read as the long-name record of a member with data,
such as a TAR stored inside the TAR. A volume with no ``M`` header that opens at the
header of a member with data, or inside its data, is a gap: GNU tar writes one there. In
a set written with ``-V``, each label numbers its volume ("LABEL Volume N"), and a
number out of place is refused. The last volume must end with the end-of-archive marker:
its tail is checked here, and the TAR reader raises when its walk of the joined set ends
without one. Without it, the volumes after it are missing, as GNU tar would ask for the
next volume there.

At a member boundary an ``M`` header names the next member with data, after a
directory or a link, so with offset 0 it is not checked there; GNU tar does not check
it either, and with ``-V`` sometimes writes one there with a non-zero offset. Without
an ``M`` header, a volume starts inside the header chain of a member with no data, or
among the long-name records of one with data. For a sparse member the offset counts
logical bytes and the size stored bytes, so offset plus size is still the member's size.
So an ``M`` header written before any of a sparse member's data has a non-zero offset,
its logical size less its stored size. When the volume opens at a directory or a link
before that member, or among its headers, the walk compares the ``M`` header with the
members that follow (:class:`PendingJoins`).

GNU tar's POSIX format writes continuations as ``g`` headers with ``GNU.volume.*``
records instead; such a set is refused by name. The layout was taken from sets GNU
tar 1.35 wrote (``tests/fixtures/external/tar_multivolume_gnu/``).
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from archivey.exceptions import CorruptionError, TruncatedError, UnsupportedFeatureError
from archivey.internal.backends.tar.fields import BLOCKSIZE, BadNumber, parse_number
from archivey.internal.backends.tar.parser import (
    HeaderBlock,
    TarEndKind,
    ZeroBlock,
    carries_data,
    parse_header_block,
)
from archivey.terminal import quoted
from archivey.types import ArchiveFormat

# The continuation header's ``offset`` field (old GNU layout): bytes of the member that
# earlier volumes hold.
_OFFSET_FIELD = slice(369, 381)
_NAME_LENGTH = 100
_NAME_FIELD = slice(0, _NAME_LENGTH)
_CONTINUATION = b"M"
_VOLUME_LABEL = b"V"
_GLOBAL_PAX = b"g"
# How much of a ``g`` header's records is read to look for ``GNU.volume.*``: GNU
# tar's continuation records are well under a block.
_PAX_PROBE = 4 * BLOCKSIZE

# GNU tar names each volume's ``V`` header "LABEL Volume N" when it writes ``-M -V``.
_LABEL_NUMBER = re.compile(rb" Volume ([0-9]{1,9})\Z")

if TYPE_CHECKING:
    from archivey.internal.backends.tar.parser import TarEnd, TarEntry

ReadAt = Callable[[int, int], bytes]


class VolumeJoin(NamedTuple):
    """Where a later volume of a GNU tar multi-volume set joins the archive."""

    at: int  # where the volume's kept bytes start in the joined archive
    # The ``M`` header's offset (member bytes earlier volumes hold) and size (member
    # bytes stored from here on). A volume with no ``M`` header, as GNU tar may write
    # one that opens among headers before any member's data, has offset 0 and size
    # ``None``; one that holds only the end of the archive continues nothing, and
    # has both ``None``.
    offset: int | None
    size: int | None
    # The ``M`` header's name field (cut to 100 bytes); ``None`` without one.
    name: bytes | None
    volume: str  # the volume's name, for messages
    labelled: bool = False  # the volume has a ``V`` label, checked against its place


class PendingJoins:
    """The joins a walk has passed at members with no data whose ``M`` header has a
    non-zero offset: it names a sparse member further on, which must be the next one
    with data. ``at`` is where the walk stood after the last of those members: a step
    that starts anywhere else (a walk started over, or one that a salvage search moved)
    did not come from them, so there is nothing to compare.

    ``announced`` holds every ``M`` join passed since the last member's data began,
    whatever its offset. GNU tar names a member once: a later volume that opens among
    that member's own headers has no ``M`` header, or one for the member after it."""

    __slots__ = ("announced", "at", "joins")

    def __init__(self) -> None:
        self.at = -1
        self.joins: list[VolumeJoin] = []
        self.announced: list[VolumeJoin] = []

    def step(self, start: int, stop: int) -> None:
        """The walk read one member or the end, from ``start``, and stands at
        ``stop``."""
        if start != self.at:
            self.joins.clear()
            self.announced.clear()
        self.at = stop


@dataclass(frozen=True, slots=True)
class StitchedTar:
    """A GNU tar multi-volume set, as :func:`stitch_volumes` found it."""

    skips: tuple[int, ...]  # bytes dropped from the start of each volume
    joins: tuple[VolumeJoin, ...]  # one per later volume, sorted by ``at``
    names: tuple[str, ...]  # each volume's name, for messages
    # Whether any volume has an ``M`` header or a ``V`` label. A set with neither may
    # be no GNU set at all, such as a plain TAR cut by ``split`` under other names.
    marked: bool = True
    # Where the first volume ends, when it ends in two zero blocks and the second
    # has no ``M`` header: those blocks may be its end-of-archive marker (two whole
    # archives) or a member's data (a set). ``None`` when the probe could tell.
    unsure_end: int | None = None

    def pending_joins(self) -> PendingJoins:
        """The state one reader's walks keep between their checks."""
        return PendingJoins()

    def check_end(self, end: TarEnd, pending: PendingJoins) -> None:
        """Raise :class:`UnsupportedFeatureError` when the walk ends at a marker
        inside the first volume, with two whole blocks of it there: the first
        volume is a whole archive, and the list is not one archive's volumes. A
        marker that starts in the volume's last block is cut across the volumes,
        as GNU tar writes it. Refuse a zero block that ends the walk before a
        later volume holding more than the rest of the marker (``_refuse``): that
        volume belongs to no archive the walk read. Refuse one that comes before the
        member a ``pending`` join names."""
        if end.kind is not TarEndKind.ZERO_BLOCK:
            return
        if pending.joins:
            self._refuse(
                pending.joins[0], "but the archive ends before the member it names"
            )
        if (
            self.unsure_end is not None
            and end.offset + 2 * BLOCKSIZE <= self.unsure_end
        ):
            raise _not_volumes(self.names)
        # Every volume after the end must hold only the rest of the marker: an
        # end-only volume inside its second block is the marker cut across volumes.
        index = bisect_left(self.joins, end.offset + 1, key=lambda join: join.at)
        for join in self.joins[index:]:
            if join.offset is not None or join.at >= end.offset + 2 * BLOCKSIZE:
                self._refuse(
                    join, "but the archive ends before it, in an earlier volume"
                )

    def check_rejected(self, start: int, stop: int) -> None:
        """Raise :class:`TruncatedError` when headers from ``start`` to ``stop`` do
        not parse and a volume joins among them: the volume that held the rest is
        missing, or the volumes are out of order."""
        index = bisect_left(self.joins, start, key=lambda join: join.at)
        if index < len(self.joins) and self.joins[index].at <= stop:
            self._refuse(
                self.joins[index],
                "but the volumes before it end elsewhere, among headers that do not "
                "parse",
            )

    def check_member(self, entry: TarEntry, pending: PendingJoins) -> None:
        """Raise :class:`TruncatedError` when a join inside ``entry`` does not
        continue it (a volume before the join is missing, or the volumes are out of
        order), as when a volume with no ``M`` header opens at its header or inside
        its data while it has data. In a list with no ``M`` header and no
        label, raise :class:`UnsupportedFeatureError` instead.

        An ``M`` header with a non-zero offset inside a member with no data goes to
        ``pending``, and is refused at the next member with data unless it names that
        one, or one with no data before it (a sparse file that is all hole).

        A member with data that an ``M`` header named before, or named among the
        member's own headers, is like one with no data up to its data: a later volume
        that opens among its headers may have no ``M`` header, or one that names a member
        after it."""
        if pending.joins:
            left = [join for join in pending.joins if not _names(join, entry)]
            pending.joins = left if entry.stored_size == 0 else []
            if left and entry.stored_size:
                self._refuse(
                    left[0],
                    f"but the next member with data is {quoted(_shown(entry.name))}",
                )
        named = False
        if entry.stored_size:
            named = any(_names(join, entry) for join in pending.announced)
            pending.announced.clear()
        start = entry.header_offset
        end = entry.data_offset + entry.stored_size
        index = bisect_left(self.joins, start, key=lambda join: join.at)
        while index < len(self.joins) and self.joins[index].at < end:
            join = self.joins[index]
            index += 1
            in_headers = join.at < entry.data_offset
            if in_headers and join.size is not None:
                pending.announced.append(join)
                named = named or _names(join, entry)
            if _continues(join, entry):
                continue
            if named and in_headers and join.offset == 0:
                continue
            if join.offset and (entry.stored_size == 0 or (named and in_headers)):
                if not _names(join, entry):
                    pending.joins.append(join)
                continue
            name = quoted(_shown(entry.name))
            if join.size is not None or join.offset is None:
                self._refuse(
                    join, f"but the volumes before it end elsewhere, inside {name}"
                )
            # Refused with no ``M`` header only at the header or in the data.
            where = "inside" if join.at >= entry.data_offset else "at the header of"
            self._refuse(
                join,
                f"{where} {name}, which has data, where GNU tar writes one; the volumes "
                "before it end elsewhere",
            )

    def _refuse(self, join: VolumeJoin, why: str) -> None:
        if not self.marked:
            raise _not_volumes(self.names)
        what = (
            "holds only the end of the archive"
            if join.offset is None
            else "starts with no continuation header"
            if join.size is None
            else f"continues a member at byte {join.offset}"
        )
        raise TruncatedError(
            f"Incomplete GNU tar multi-volume set {self.names[0]}: {join.volume} "
            f"{what}, {why}; a volume is missing or the volumes are out of order",
            source_format=ArchiveFormat.TAR,
            archive_name=join.volume,
        )


def _not_volumes(names: Sequence[str]) -> UnsupportedFeatureError:
    """The refusal of a set with no ``M`` header and no label that does not join:
    nothing says these are GNU volumes, so it is refused as any other list of sources
    that are not one archive's volumes."""
    return UnsupportedFeatureError(
        f"Format {ArchiveFormat.TAR!r} does not support multi-volume archives.",
        source_format=ArchiveFormat.TAR,
        archive_name=names[0],
    )


def _raw_name(block: bytes) -> bytes:
    field = block[_NAME_FIELD]
    end = field.find(b"\x00")
    return field if end < 0 else field[:end]


def _header(read_at: ReadAt, at: int) -> tuple[bytes, HeaderBlock | ZeroBlock | None]:
    block = read_at(at, BLOCKSIZE)
    if len(block) < BLOCKSIZE:
        return block, None
    parsed = parse_header_block(block, at)
    return block, parsed if isinstance(parsed, (HeaderBlock, ZeroBlock)) else None


def _after_label(
    read_at: ReadAt, start: int
) -> tuple[int, int | None, bytes, HeaderBlock | ZeroBlock | None]:
    """The block a volume holds at ``start`` and the header in it, past a leading
    ``V`` label and its data. The first value is the label's length (0 without one),
    the second the volume number the label gives (``None`` without one)."""
    block, header = _header(read_at, start)
    if isinstance(header, HeaderBlock) and header.typeflag == _VOLUME_LABEL:
        skip = BLOCKSIZE + -(-header.size // BLOCKSIZE) * BLOCKSIZE
        number = _LABEL_NUMBER.search(_raw_name(block))
        block, header = _header(read_at, start + skip)
        return skip, int(number.group(1)) if number else None, block, header
    return 0, None, block, header


def _continuation_offset(block: bytes, name: str) -> int:
    """The ``offset`` field of an ``M`` header: bytes of its member that earlier
    volumes hold. The header parser checks the other numbers, not this one."""
    try:
        offset = parse_number(block[_OFFSET_FIELD])
    except BadNumber:
        offset = -1
    if offset < 0:
        raise CorruptionError(
            f"{name} starts with a GNU tar continuation header whose offset field is "
            "not a number",
            source_format=ArchiveFormat.TAR,
            archive_name=name,
        )
    return offset


def _ends_without_end_marker(read_at: ReadAt, start: int, size: int) -> bool:
    """Whether a volume does not end in two zero blocks, as a whole archive does: GNU
    tar put some or all of its end-of-archive marker on the next volume."""
    if size < 2 * BLOCKSIZE:
        return False
    return read_at(start + size - 2 * BLOCKSIZE, 2 * BLOCKSIZE) != bytes(2 * BLOCKSIZE)


# How many headers of the first volume :func:`_first_volume_is_whole` reads at
# open; past them the TAR reader's walk decides, when the files are listed.
_OPEN_HEADER_LIMIT = 16


def _first_volume_is_whole(read_at: ReadAt, start: int, size: int) -> bool | None:
    """Whether a first volume ending in zero blocks is a whole archive (its walk
    meets a whole end-of-archive marker) or ends in a member's data (``False``),
    from at most :data:`_OPEN_HEADER_LIMIT` headers; ``None`` past them. A block
    that is neither a header nor zero counts as a whole archive: no set."""
    at = start
    stop = start + size
    for _ in range(_OPEN_HEADER_LIMIT):
        if at >= stop:
            return False
        _block, header = _header(read_at, at)
        if isinstance(header, ZeroBlock):
            return stop - at >= 2 * BLOCKSIZE
        if not isinstance(header, HeaderBlock) or header.sparse_extended:
            # Old GNU sparse extension blocks are left to the reader's walk.
            return None if isinstance(header, HeaderBlock) else True
        at += BLOCKSIZE
        if carries_data(header.typeflag):
            at += -(-header.size // BLOCKSIZE) * BLOCKSIZE
    return None


def _is_posix_continuation(read_at: ReadAt, start: int, header: HeaderBlock) -> bool:
    if header.typeflag != _GLOBAL_PAX:
        return False
    records = read_at(start + BLOCKSIZE, min(header.size, _PAX_PROBE))
    return b" GNU.volume." in records


def _names(join: VolumeJoin, entry: TarEntry) -> bool:
    """Whether ``join``'s ``M`` header is the one GNU tar writes before any of
    ``entry``'s stored bytes: its name (cut to 100 bytes), its stored size, and an
    offset that is its logical size less that."""
    return (
        join.name == entry.name[:_NAME_LENGTH]
        and join.size == entry.stored_size
        and join.offset == entry.size - entry.stored_size
    )


def _continues(join: VolumeJoin, entry: TarEntry) -> bool:
    """Whether ``join``, inside ``entry``, continues it."""
    offset, size = join.offset, join.size
    if offset is None:
        # The end of the archive: no member runs on into it.
        return False
    if size is None:
        # No ``M`` header: GNU tar writes none when a volume opens among the headers
        # of a member with no data, or among the long-name records before the header
        # of one with data; it writes one from the header nearest the data on.
        if entry.stored_size == 0:
            return join.at < entry.data_offset
        return join.at < entry.data_offset - BLOCKSIZE
    if join.at == entry.header_offset:
        # A volume that starts on a member boundary. Its ``M`` header, if any, names
        # the next member with data, which need not be this one, so only its offset
        # says no member's bytes came before: a missing volume that ended inside a
        # member whose data holds a TAR header at the cut (a TAR inside the TAR) is
        # refused here. GNU tar 1.35 with ``-V`` sometimes writes a non-zero offset
        # at a boundary, and reads the set back; a labelled volume's place is already
        # checked against its number, so its offset is not. Before a sparse member,
        # GNU tar writes its logical size less its stored size, as it does among its
        # headers.
        return (
            not offset
            or join.labelled
            or (size == entry.stored_size and offset + size == entry.size)
        )
    if entry.stored_size == 0 and join.at < entry.data_offset:
        # Inside the header chain of a member with no data: an ``M`` header names the
        # next member with data, if there is one, so there is nothing to compare.
        return offset == 0
    if join.name != entry.name[:_NAME_LENGTH]:
        # Inside a member with data, an ``M`` header names it, cut to 100 bytes, as
        # GNU tar checks ("is not continued on this volume").
        return False
    if join.at < entry.data_offset:
        # Among its headers: offset 0, or, for a sparse member whose offset counts
        # logical bytes, offset plus size.
        return offset == 0 or (
            size == entry.stored_size and offset + size == entry.size
        )
    # In its data: the bytes left from here, and the bytes before (logical bytes for
    # a sparse member), add up to the member's size.
    return (
        size == entry.data_offset + entry.stored_size - join.at
        and offset + size == entry.size
    )


def _shown(name: bytes) -> str:
    return name.decode("utf-8", "backslashreplace")


def stitch_volumes(
    read_at: ReadAt,
    ranges: Sequence[tuple[int, int]],
    names: Sequence[str],
    *,
    needs_continuation: bool = False,
) -> StitchedTar | None:
    """How to join the volumes into one archive, or ``None`` when they are not a GNU
    tar multi-volume set.

    ``read_at(offset, n)`` reads the volumes joined back to back; ``ranges`` holds each
    volume's ``(start, size)`` there and ``names`` its name for messages. The set is
    one when its first volume starts with a TAR header and its second with an ``M``
    header, after a ``V`` label if it has one, or with anything else when the first
    ends without the end-of-archive marker (GNU tar may write no ``M`` header where a
    volume opens among a member's headers). When the first ends in zero blocks, which
    may be its marker or a member's data, the TAR reader's walk tells which
    (``unsure_end``). With ``needs_continuation`` (volumes named as the parts of one cut
    file), a set with no ``M`` header and no label is left to the caller, which reads
    the same bytes as one file. Anything else is left to the caller. A set that is one
    but does not hold together raises: :class:`TruncatedError` when a volume is missing,
    :class:`CorruptionError` when an ``M`` header's offset field is not a number, and
    :class:`UnsupportedFeatureError` for a POSIX-format set. A set with no ``M``
    header and no label anywhere that does not hold together raises
    :class:`UnsupportedFeatureError` instead, as for any list that is not one
    archive's volumes, here or when the TAR reader's walk checks the joins.
    """
    if len(ranges) < 2:
        return None
    first_start, first_size = ranges[0]
    _skip, first_number, first_block, first = _after_label(read_at, first_start)
    if not isinstance(first, HeaderBlock):
        return None
    if first.typeflag == _CONTINUATION:
        raise TruncatedError(
            f"Incomplete GNU tar multi-volume set: {names[0]} continues "
            f"{quoted(_shown(_raw_name(first_block)))} at byte "
            f"{_continuation_offset(first_block, names[0])}; the volumes before it are "
            "missing",
            source_format=ArchiveFormat.TAR,
            archive_name=names[0],
        )
    second_start = ranges[1][0]
    second_skip, _number, _block, second = _after_label(read_at, second_start)
    if isinstance(second, HeaderBlock) and _is_posix_continuation(
        read_at, second_start + second_skip, second
    ):
        raise UnsupportedFeatureError(
            "GNU tar multi-volume sets in the POSIX format are not supported "
            "(the parts continue with GNU.volume records)",
            source_format=ArchiveFormat.TAR,
            archive_name=names[0],
        )
    unsure_end: int | None = None
    if (
        not isinstance(second, HeaderBlock) or second.typeflag != _CONTINUATION
    ) and not _ends_without_end_marker(read_at, first_start, first_size):
        # GNU tar starts a later volume without an ``M`` header when nothing of a
        # member's data runs on into it: with the end of the archive, or within the
        # members with no data, such as links, that end the archive (at one's header,
        # or inside the long-name record before it). The volume before then ends
        # without the end-of-archive marker. A whole archive ends with it, so a whole
        # archive after another, labelled or not, and an empty one, are not taken for
        # a set. But zero blocks at the end of a volume are the marker only where a
        # header could start, and they may be a member's data instead: only a walk of
        # the volume's headers tells. Past a few headers that walk is the TAR
        # reader's own, when the files are listed (:meth:`StitchedTar.check_end`),
        # so the work at open stays bounded.
        # The first few headers are read here, so that a short list of small
        # whole archives is refused at open; past them the walk decides.
        whole = _first_volume_is_whole(read_at, first_start, first_size)
        if whole or first_size < 2 * BLOCKSIZE:
            return None
        if whole is None:
            unsure_end = first_size
    _check_label_number(first_number, 0, names)

    skips = [0]
    joins: list[VolumeJoin] = []
    marked = first_number is not None
    deferred: TruncatedError | None = None
    end = first_size
    last = len(ranges) - 1
    for index in range(1, len(ranges)):
        start, size = ranges[index]
        skip, number, block, header = _after_label(read_at, start)
        if skip and skip + BLOCKSIZE > size:
            # The label claims more bytes than the volume holds: what was read past
            # it came from the next volume.
            raise TruncatedError(
                f"{names[index]} ends inside its volume label",
                source_format=ArchiveFormat.TAR,
                archive_name=names[index],
            )
        _check_label_number(number, index, names)
        marked = marked or number is not None or skip > 0
        if isinstance(header, ZeroBlock):
            # The end-of-archive marker, cut across the last two volumes: nothing is
            # continued, and the walk checks no member runs on into it.
            if index != last and deferred is None:
                # Raised only once the set is known to be GNU volumes: in parts of
                # one cut file, zero member data can start a part.
                deferred = TruncatedError(
                    f"Incomplete GNU tar multi-volume set {names[0]}: {names[index]} "
                    "holds only the end of the archive, but it is not the last "
                    "volume; the volumes are out of order",
                    source_format=ArchiveFormat.TAR,
                    archive_name=names[index],
                )
            skips.append(skip)
            joins.append(
                VolumeJoin(end, None, None, None, names[index], number is not None)
            )
            end += size - skip
            continue
        if not isinstance(header, HeaderBlock) or header.typeflag != _CONTINUATION:
            # No ``M`` header: a member's own header, or the rest of a header chain
            # of a member with no data. The walk checks the volume before ends there.
            skips.append(skip)
            joins.append(
                VolumeJoin(end, 0, None, None, names[index], number is not None)
            )
            end += size - skip
            continue
        offset = _continuation_offset(block, names[index])
        skip += BLOCKSIZE
        if skip > size:
            raise TruncatedError(
                f"{names[index]} ends inside its continuation header",
                source_format=ArchiveFormat.TAR,
                archive_name=names[index],
            )
        skips.append(skip)
        joins.append(
            VolumeJoin(
                end,
                offset,
                header.size,
                _raw_name(block),
                names[index],
                number is not None,
            )
        )
        marked = True
        end += size - skip
    if needs_continuation and not marked:
        return None
    odd = next(
        (index for index, (_start, size) in enumerate(ranges) if size % BLOCKSIZE),
        None,
    )
    if odd is not None:
        # GNU tar writes whole records, so every volume is whole 512-byte blocks; a
        # volume that is not was cut or is not one, and a join inside a member's
        # padding could not be checked.
        if not marked:
            raise _not_volumes(names)
        raise TruncatedError(
            f"Incomplete GNU tar multi-volume set {names[0]}: {names[odd]} is not a "
            "whole number of 512-byte blocks, as every volume GNU tar writes is",
            source_format=ArchiveFormat.TAR,
            archive_name=names[odd],
        )
    if deferred is not None:
        raise deferred if marked else _not_volumes(names)

    last_start, last_size = ranges[last]
    tail = read_at(
        last_start + max(last_size - 2 * BLOCKSIZE, skips[-1]), 2 * BLOCKSIZE
    )
    if not tail or tail.count(0) != len(tail):
        raise TruncatedError(
            f"Incomplete GNU tar multi-volume set {names[0]}: {names[last]} does not "
            "end the archive; the volumes after it are missing",
            source_format=ArchiveFormat.TAR,
            archive_name=names[last],
        )
    return StitchedTar(tuple(skips), tuple(joins), tuple(names), marked, unsure_end)


def _check_label_number(number: int | None, index: int, names: Sequence[str]) -> None:
    """Refuse a labelled volume whose label gives another position than its own."""
    if number is None or number == index + 1:
        return
    raise TruncatedError(
        f"Incomplete GNU tar multi-volume set {names[0]}: {names[index]} is labelled "
        f"volume {number}, but it is volume {index + 1} of the set given; a volume is "
        "missing or the volumes are out of order",
        source_format=ArchiveFormat.TAR,
        archive_name=names[index],
    )
