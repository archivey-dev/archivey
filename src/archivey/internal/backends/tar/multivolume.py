"""GNU tar multi-volume sets (``tar -M``): find the headers to drop between volumes.

``tar -c -M -L SIZE -f v1.tar -f v2.tar …`` cuts one archive into volumes of ``SIZE``
KiB. Every volume after the first opens with headers that are not part of the
archive: an optional ``V`` volume label (``-V``), then an ``M`` continuation header.
The ``M`` header names the member whose data runs on in this volume, how many of its
bytes the earlier volumes hold (``offset``, at byte 369) and how many are left
(``size``). Its data follows at once. When a volume starts on a member boundary, the
``M`` header still comes, with offset 0, and the member's own header follows it.

Dropping those headers leaves the archive GNU tar wrote, which the TAR reader reads
as one file. Each continuation is checked against the bytes kept before it: the
member it names must have its header where its offset puts it, with a matching name
and size. A volume missing from the middle, or volumes in the wrong order, fail
that check, except where a missing volume started on a member boundary: its ``M``
header has offset 0 and the bytes before the next volume say nothing, so neither
archivey nor GNU tar can see the gap. In a set written with ``-V``, each label numbers
its volume ("LABEL Volume N"), and a number out of place is refused. The last volume
must end with the end-of-archive marker: its tail is checked here, and the TAR reader
raises when its walk of the joined set ends without one (``drops_volume_headers``).
Without it, the volumes after it are missing, as GNU tar would ask for the next volume
there.

GNU tar's POSIX format writes continuations as ``g`` headers with ``GNU.volume.*``
records instead; such a set is refused by name. The layout was taken from sets GNU
tar 1.35 wrote (``tests/fixtures/external/tar_multivolume_gnu/``).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

from archivey.exceptions import CorruptionError, TruncatedError, UnsupportedFeatureError
from archivey.internal.backends.tar.parser import (
    BLOCKSIZE,
    HeaderBlock,
    ZeroBlock,
    _BadNumber as BadNumber,
    parse_header_block,
    parse_number,
)
from archivey.terminal import quoted
from archivey.types import ArchiveFormat

# The continuation header's ``offset`` field (old GNU layout): bytes of the member that
# earlier volumes hold.
_OFFSET_FIELD = slice(369, 381)
_NAME_FIELD = slice(0, 100)
_CONTINUATION = b"M"
_VOLUME_LABEL = b"V"
_GLOBAL_PAX = b"g"
# How much of a ``g`` header's records is read to look for ``GNU.volume.*``: GNU
# tar's continuation records are well under a block.
_PAX_PROBE = 4 * BLOCKSIZE

# GNU tar names each volume's ``V`` header "LABEL Volume N" when it writes ``-M -V``.
_LABEL_NUMBER = re.compile(rb" Volume ([0-9]{1,9})\Z")

ReadAt = Callable[[int, int], bytes]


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


def _ends_in_one_zero_block(read_at: ReadAt, start: int, size: int) -> bool:
    """Whether a volume ends with exactly one zero block: the first half of an
    end-of-archive marker whose second block GNU tar wrote on the next volume."""
    if size < 2 * BLOCKSIZE:
        return False
    tail = read_at(start + size - 2 * BLOCKSIZE, 2 * BLOCKSIZE)
    return tail[BLOCKSIZE:] == bytes(BLOCKSIZE) and tail[:BLOCKSIZE] != bytes(BLOCKSIZE)


def _is_posix_continuation(read_at: ReadAt, start: int, header: HeaderBlock) -> bool:
    if header.typeflag != _GLOBAL_PAX:
        return False
    records = read_at(start + BLOCKSIZE, min(header.size, _PAX_PROBE))
    return b" GNU.volume." in records


def _shown(name: bytes) -> str:
    return name.decode("utf-8", "backslashreplace")


def stitch_skips(
    read_at: ReadAt, ranges: Sequence[tuple[int, int]], names: Sequence[str]
) -> list[int] | None:
    """How many bytes to drop from the start of each volume, or ``None`` when the
    volumes are not a GNU tar multi-volume set.

    ``read_at(offset, n)`` reads the volumes joined back to back; ``ranges`` holds each
    volume's ``(start, size)`` there and ``names`` its name for messages. The set is
    one when its first volume starts with a TAR header and its second with a ``V`` or
    ``M`` header; anything else is left to the caller. A set that is one but does not
    hold together raises: :class:`TruncatedError` when a volume is missing,
    :class:`CorruptionError` when a later volume does not continue the archive, and
    :class:`UnsupportedFeatureError` for a POSIX-format set.
    """
    if len(ranges) < 2:
        return None
    first_start, first_size = ranges[0]
    _skip, first_number, first_block, first = _after_label(read_at, first_start)
    if not isinstance(first, HeaderBlock):
        return None
    second_start = ranges[1][0]
    _block, second = _header(read_at, second_start)
    if isinstance(second, ZeroBlock):
        # A last volume that holds only the end of the archive: GNU tar writes one when
        # the end-of-archive marker does not fit in the volume before, which then ends
        # in one zero block. A whole archive ends in two, so two whole archives are not
        # taken for this.
        if len(ranges) != 2 or not _ends_in_one_zero_block(
            read_at, first_start, first_size
        ):
            return None
    elif not isinstance(second, HeaderBlock):
        return None
    elif _is_posix_continuation(read_at, second_start, second):
        raise UnsupportedFeatureError(
            "GNU tar multi-volume sets in the POSIX format are not supported "
            "(the parts continue with GNU.volume records)",
            source_format=ArchiveFormat.TAR,
            archive_name=names[0],
        )
    elif second.typeflag not in (_CONTINUATION, _VOLUME_LABEL):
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
    _check_label_number(first_number, 0, names)

    skips = [0]
    # Where each volume's kept bytes start in the stitched archive, and their length.
    kept: list[tuple[int, int, int]] = [(0, first_start, first_size)]

    def read_kept(at: int) -> bytes:
        """The block at ``at`` in the archive the volumes so far stitch into."""
        out = b""
        for logical, physical, length in kept:
            if logical <= at < logical + length:
                take = min(BLOCKSIZE - len(out), logical + length - at)
                out += read_at(physical + at - logical, take)
                at += take
                if len(out) == BLOCKSIZE:
                    break
        return out

    end = first_size
    last = len(ranges) - 1
    for index in range(1, len(ranges)):
        start, size = ranges[index]
        skip, number, block, header = _after_label(read_at, start)
        _check_label_number(number, index, names)
        if isinstance(header, ZeroBlock) and index == last:
            # The end-of-archive marker, cut across the last two volumes: nothing is
            # continued.
            skips.append(skip)
            kept.append((end, start + skip, size - skip))
            end += size - skip
            continue
        if not isinstance(header, HeaderBlock) or header.typeflag != _CONTINUATION:
            raise CorruptionError(
                f"{names[index]} does not continue the GNU tar multi-volume set "
                f"{names[0]}: it does not start with a continuation header",
                source_format=ArchiveFormat.TAR,
                archive_name=names[index],
            )
        name = _raw_name(block)
        offset = _continuation_offset(block, names[index])
        member_size = offset + header.size
        skip += BLOCKSIZE
        # At offset 0 the volume may start on a member boundary: the member's own
        # header follows the ``M``. The bytes before it then say nothing, so a missing
        # volume that also started on a boundary is not seen here; GNU tar does not see
        # it either. In a labelled set the label numbers catch it.
        if not _continues(read_kept, end, offset, name, member_size) and not (
            offset == 0
            and _member_header_at(read_at(start + skip, BLOCKSIZE), name, header.size)
        ):
            raise TruncatedError(
                f"Incomplete GNU tar multi-volume set {names[0]}: {names[index]} "
                f"continues {quoted(_shown(name))} at byte {offset}, but "
                f"{names[index - 1]} does not end there; a volume is missing or the "
                "volumes are out of order",
                source_format=ArchiveFormat.TAR,
                archive_name=names[index],
            )
        if skip > size:
            raise TruncatedError(
                f"{names[index]} ends inside its continuation header",
                source_format=ArchiveFormat.TAR,
                archive_name=names[index],
            )
        skips.append(skip)
        kept.append((end, start + skip, size - skip))
        end += size - skip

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
    return skips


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


def _member_header_at(block: bytes, name: bytes, size: int | None = None) -> bool:
    if len(block) < BLOCKSIZE:
        return False
    parsed = parse_header_block(block, 0)
    return (
        isinstance(parsed, HeaderBlock)
        and parsed.typeflag != _CONTINUATION
        and _raw_name(block) == name
        and (size is None or parsed.size == size)
    )


def _continues(
    read_kept: Callable[[int], bytes],
    end: int,
    offset: int,
    name: bytes,
    member_size: int,
) -> bool:
    """Whether the member ``name`` of ``member_size`` bytes has its header just before
    the byte ``offset`` places its data at: ``offset`` bytes before ``end``."""
    at = end - offset - BLOCKSIZE
    if at < 0:
        return False
    return _member_header_at(read_kept(at), name, member_size)
