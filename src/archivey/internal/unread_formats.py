"""Formats archivey does not read, by signature, so a refusal can name the file's format.

``docs/formats.md`` lists these as not read, with the tool that reads each. Without this
table their error is the general "could not detect" text, which sends a user looking for
a damaged file or a missing package. It is consulted only once detection has failed, so
it never decides what an archive is, and a plugin that reads one of them is found first.
"""

from __future__ import annotations

from typing import NamedTuple


class _Signature(NamedTuple):
    offset: int
    magic: bytes
    what: str
    """The format, with its article, as it follows "this looks like"."""
    reader: str
    """What reads it, as a sentence's subject and verb."""


_SEVEN_ZIP = "7-Zip reads it"
_UNAR = "The Unarchiver's unar reads it"

# A dynamic VHD starts with a copy of its footer; a fixed one is the disk and then the
# footer, so only its last block names it.
VHD_FOOTER_SIZE = 512
_VHD = _Signature(0, b"conectix", "a VHD disk image", _SEVEN_ZIP)

# Checked against files made by wimlib, zpaq, lrzip and qemu-img, except ACE and
# StuffIt, whose signatures are the ones in ``unar``'s parsers. ARC is missing: its
# signature is one byte.
_SIGNATURES = (
    _Signature(0, b"MSWIM\0\0\0", "a WIM or ESD image", _SEVEN_ZIP),
    _Signature(0, b"WLPWM\0\0\0", "a pipable WIM image", "wimlib reads it"),
    _Signature(0, b"vhdxfile", "a VHDX disk image", _SEVEN_ZIP),
    _VHD,
    _Signature(0, b"KDMV", "a VMDK disk image", _SEVEN_ZIP),
    _Signature(0, b"QFI\xfb", "a QCOW2 disk image", _SEVEN_ZIP),
    _Signature(7, b"**ACE**", "an ACE archive", _UNAR),
    _Signature(0, b"StuffIt (c)1997-", "a StuffIt archive", _UNAR),
    _Signature(10, b"rLau", "a StuffIt archive", _UNAR),
    _Signature(
        0,
        bytes.fromhex("376b5374a03183d38cb228b0d3"),
        "a ZPAQ archive",
        "the zpaq tool reads it",
    ),
    _Signature(0, b"LRZI", "an lrzip file", "the lrzip tool reads it"),
)

_EXT_SUPERBLOCK = 1024


def unread_format(head: bytes) -> str | None:
    """The clause that names the format of a file starting with ``head``, or ``None``."""
    for offset, magic, what, reader in _SIGNATURES:
        if head.startswith(magic, offset):
            return _clause(what, reader)
    if _is_ext(head):
        return _clause("an ext2, ext3 or ext4 disk image", _SEVEN_ZIP)
    return None


def unread_format_by_tail(tail: bytes) -> str | None:
    """:func:`unread_format` for a source whose last ``VHD_FOOTER_SIZE`` bytes are
    ``tail``."""
    return _clause(_VHD.what, _VHD.reader) if tail.startswith(_VHD.magic) else None


def _clause(what: str, reader: str) -> str:
    return f"this looks like {what}, which archivey does not read; {reader}"


def _is_ext(head: bytes) -> bool:
    """Whether ``head`` holds an ext superblock: its two-byte magic, and a block size,
    state and revision an ext file system can have, since two bytes alone are weak."""
    block = head[_EXT_SUPERBLOCK : _EXT_SUPERBLOCK + 0x50]
    if len(block) < 0x50 or block[0x38:0x3A] != b"\x53\xef":
        return False
    block_size_log = int.from_bytes(block[0x18:0x1C], "little")
    state = int.from_bytes(block[0x3A:0x3C], "little")
    revision = int.from_bytes(block[0x4C:0x50], "little")
    return block_size_log <= 6 and state <= 7 and revision <= 1
