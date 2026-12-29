"""The rule for the data fields of a member that is not a plain file, as one check.

``size``, ``compressed_size``, ``compression`` and ``hashes`` describe the data the
member's own entry stores. A member with none (a directory, a hard link, a device, an
anti-item) lists ``size == 0``, no compression and no digest. A symlink's ``size`` is
the length in bytes of the ``link_target`` it lists, in UTF-8; where the target is the
member's data (ZIP, 7z, RAR 1.5-4, CPIO) it is the length the archive records for that
data, which is the same number unless the target is not UTF-8 or is a Windows reparse
buffer. ``None`` keeps its one meaning: not known yet. See
dev-docs/topics/member-model.md §Data fields.
"""

from __future__ import annotations

from archivey import ArchiveMember, MemberType
from archivey.internal.link_target_data import link_target_length
from archivey.types import EXTRA_IS_REPARSE_POINT

_NO_DATA_TYPES = (MemberType.HARDLINK, MemberType.OTHER, MemberType.ANTI)


def assert_data_fields(member: ArchiveMember) -> None:
    """Assert ``member`` follows the rule. A plain file is not checked."""
    where = f"{member.type.name} {member.name!r}"
    if member.type is MemberType.SYMLINK:
        if member.link_target is None:
            return
        assert member.size is not None, f"{where}: a symlink lists a size"
        if member.extra.get(EXTRA_IS_REPARSE_POINT) and member.compression:
            # The target is the member's data, a Windows reparse buffer: the archive
            # records that buffer's length, which is longer than the text.
            return
        assert member.size == link_target_length(member.link_target), (
            f"{where}: size {member.size} is not the listed target's length"
        )
        return
    if member.type is MemberType.DIRECTORY:
        assert member.size is not None, f"{where}: a directory lists a size"
        if member.size:
            # A directory entry that declares data (DR-25) keeps what describes it.
            return
    elif member.type in _NO_DATA_TYPES:
        assert member.size == 0, f"{where}: size {member.size!r}, not 0"
    else:
        return
    assert member.compression == (), f"{where}: compression {member.compression!r}"
    assert not member.hashes, f"{where}: hashes {dict(member.hashes)!r}"
    # ``compressed_size`` is what the archive records, so it is not checked: the empty
    # deflate stream of a ZIP directory is 2 bytes.
