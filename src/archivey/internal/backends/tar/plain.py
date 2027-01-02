"""The member of a plain TAR header, built in one step from its 512 bytes.

Most headers of most archives need nothing the general path is for: a file or a
folder with a short clean name, described by one header. For those,
:func:`plain_member` builds the member ``TarWalker.next_entry`` and
``TarReader._to_member`` build, at a fraction of the work. Any doubt sends the header to
the general path, which also makes every report and raises every error: a plain member
has nothing to report.
"""

from __future__ import annotations

import zlib

from archivey.internal.backends.tar.fields import (
    BLOCKSIZE,
    GNU_MAGIC,
    MAX_OFFSET,
    POSIX_MAGIC,
    BadNumber,
    cached_number,
    records_no_time,
    split_numbers,
)
from archivey.internal.backends.tar.parser import TarSpan
from archivey.internal.naming import may_need_normalizing
from archivey.internal.timestamps import unix_to_datetime
from archivey.types import (
    ArchiveMember,
    CompressionAlgorithm,
    CompressionMethod,
    MemberExtra,
    MemberType,
    TarExtra,
)

# Shared by every member that holds data: one CompressionMethod per member would cost
# as much as its name.
STORED_COMPRESSION: tuple[CompressionMethod, ...] = (
    CompressionMethod(algo=CompressionAlgorithm.STORED),
)

# From the link name, all of it empty, to the magic and version.
_LINK_TO_MAGIC = slice(157, 265)
_NO_LINK_USTAR = bytes(100) + POSIX_MAGIC + b"00"
_NO_LINK_GNU = bytes(100) + GNU_MAGIC
# From the prefix (or the old GNU fields in its place) to the block's end.
_AFTER_DEVICE = slice(345, BLOCKSIZE)
_NOTHING = bytes(BLOCKSIZE - 345)
_BLANK_CHECKSUM = 8 * 0x20


def plain_member(block: bytes, offset: int) -> ArchiveMember | None:
    """The member of the header ``block`` at ``offset``, or ``None`` when it is not
    plain. The next header starts after ``size`` bytes of data, rounded up to a block.

    Plain is a file (``0``) or a folder (``5``) under the ustar or GNU magic, with a
    matching unsigned checksum, a clean ASCII name with no prefix, a size in octal (0
    for a folder), a time, ASCII owner names, an all-zero link name and nothing after
    the device numbers. The caller makes sure no extended header, global records
    included, applies. ``test_tar_plain_headers.py`` compares it with the general path
    over every field.
    """
    if len(block) != BLOCKSIZE or block[_AFTER_DEVICE] != _NOTHING:
        return None
    typeflag = block[156:157]
    if typeflag == b"0":
        is_file = True
    elif typeflag == b"5":
        is_file = False
    else:
        return None
    link_and_magic = block[_LINK_TO_MAGIC]
    if link_and_magic != _NO_LINK_USTAR and link_and_magic != _NO_LINK_GNU:
        return None
    name = block[:100].rstrip(b"\0")
    if (
        not name
        or not name.isascii()
        or (name[-1] == 0x2F) is is_file
        # A NUL inside the name included.
        or may_need_normalizing(name)
    ):
        return None
    digits = block[124:136].strip(b"\0 ")
    if not digits.isdigit():
        return None
    stored = block[148:156]
    try:
        if (
            # One Adler-32 is the exact byte sum: a block that passed the tests above
            # sums to less than 65521. What is left free is the mode and owner ids, the
            # time, the checksum itself, the owner names and the device numbers: 24 +
            # 12 + 8 + 64 + 16 bytes.
            (zlib.adler32(block) & 0xFFFF) - 1 - sum(stored) + _BLANK_CHECKSUM
            != cached_number(stored)
        ):
            return None
        mode, uid, gid, size, mtime = map(cached_number, split_numbers(block))
    except BadNumber:
        return None
    if size > MAX_OFFSET or (size and not is_file):
        return None
    if not mtime and records_no_time(block):
        return None
    modified = unix_to_datetime(mtime)
    if modified is None:
        return None
    uname = block[265:297].partition(b"\0")[0]
    gname = block[297:329].partition(b"\0")[0]
    if not uname.isascii() or not gname.isascii():
        return None
    # Positional up to ``gid``, in field order: test_hot_path_constructors pins it.
    member = ArchiveMember(
        MemberType.FILE if is_file else MemberType.DIRECTORY,  # type
        name.decode("ascii"),  # name
        name,  # raw_name
        size,  # size
        None,  # compressed_size
        modified,  # modified
        None,  # accessed
        None,  # created
        None,  # ctime
        mode & 0o7777,  # mode
        uid,  # uid
        gid,  # gid
        compression=STORED_COMPRESSION if is_file else (),
        extra=MemberExtra({TarExtra.TYPE: typeflag}),
        # typeflag, data_offset, stored_size, size, sparse
        _raw=TarSpan(typeflag, offset + BLOCKSIZE, size, size, None),
    )
    if uname:
        member.uname = uname.decode("ascii")
    if gname:
        member.gname = gname.decode("ascii")
    return member
