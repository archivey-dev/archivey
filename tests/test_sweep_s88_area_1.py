"""Bug-finding sweep S88, area 1: refactors and fast paths that should not change
behaviour (code new since ``v0.7.0``).

Each test asserts the promised behaviour and fails today; the findings were verified
against base commit ``b489c3f4d401df062dcc9687fd8c40c9b099effa``. Both tests show one
cause: the plugin adapter's full-count layer now holds any error of a reader's stream
behind the bytes the same read already took, so a stream that checks its own data
(a split ARJ member's parts, an LHA MacBinary fork) hands out bytes that failed the
check. ``v0.7.0`` raised in that read and returned none of them.
"""

from __future__ import annotations

import io
import struct
import zlib

import pytest

import archivey
from archivey.exceptions import CorruptionError
from tests import arj_util, lha_util
from tests.conftest import requires

# Both formats are in the legacy-formats package; the core-only leg has none of it.
pytestmark = requires("archivey_legacy_formats")

_NOT_RAISED = pytest.fail.Exception
_END = b"\x60\xea\0\0"
_MAC_EPOCH = 2082844800


def _arj_volume(
    number: int, name: bytes, data: bytes, *, start: int, crc: int, last: bool
) -> bytes:
    """One ARJ volume that holds one stored part of ``name``."""
    extension = "arj" if number == 0 else f"a{number:02d}"
    return (
        arj_util.header(
            f"x.{extension}".encode(), file_type=2, flags=0 if last else 0x04
        )
        + arj_util.header(
            name,
            file_type=0,
            # 0x04: the member goes on in the next volume; 0x08: it began in an
            # earlier one.
            flags=0x08 if last else 0x04,
            stored=len(data),
            size=len(data),
            crc=crc,
            part_start=start,
        )
        + data
        + _END
    )


def _macbinary(data: bytes, *, name: bytes = b"hello.txt") -> bytes:
    """``data`` as the data fork of a MacBinary file."""
    head = bytearray(128)
    head[1] = len(name)
    head[2 : 2 + len(name)] = name
    head[0x41:0x49] = b"TEXTttxt"
    when = 1_600_000_000 + _MAC_EPOCH
    struct.pack_into(">IIII", head, 0x53, len(data), 0, when, when)
    body = bytes(head) + data
    return body + bytes(-len(body) % 128)


@pytest.mark.xfail(
    strict=True,
    raises=_NOT_RAISED,
    reason="S88-1-1: the read returns the 3000 bytes of the part that failed its "
    "CRC-32; only the next read raises",
)
def test_s88_1_split_arj_sized_read_returns_a_part_that_failed_its_crc() -> None:
    """Severity: minor (needs a damaged volume; the error still comes, one read late,
    and ``read()`` to the end and ``reader.read()`` raise without bytes).

    Promise: ``dev-docs/topics/member-streams.md`` §Reads and errors, "When a check
    fails, that read raises ``CorruptionError`` and returns none of its bytes", and
    "(A failed check is the row above: it withholds the last chunk, whatever its
    size.)"; ``dev-docs/formats/arj.md`` §Guarantees, "A split member has a CRC-32
    for each part, and all of them are checked". ``v0.7.0`` kept it for
    ``read(member.size)``.

    Where: ``src/archivey/internal/format_adapter.py:2574`` wraps the reader's
    stream in ``FullCountStream(stream, holds=_may_wait)``, which returns the bytes a
    read took before an error and raises on the next read
    (``src/archivey/internal/streams/streamtools/kept.py``, ``read_exact_keeping``).
    ``_SplitStream.read`` (``packages/archivey-legacy-formats/src/
    archivey_legacy_formats/arj.py:1099``) returns a part's last bytes and checks
    the part's CRC-32 in its next call, so those bytes are already taken when the
    check fails."""
    first, second = b"a" * 3000, b"b" * 2000
    volumes = [
        io.BytesIO(
            _arj_volume(
                0, b"cut", first, start=0, crc=zlib.crc32(first) ^ 1, last=False
            )
        ),
        io.BytesIO(
            _arj_volume(
                1, b"cut", second, start=3000, crc=zlib.crc32(second), last=True
            )
        ),
    ]
    with archivey.open_archive(volumes, format="arj") as reader:
        (member,) = reader.members()
        assert member.size == 5000
        with reader.open(member) as stream, pytest.raises(CorruptionError):
            stream.read(member.size)


@pytest.mark.xfail(
    strict=True,
    raises=_NOT_RAISED,
    reason="S88-1-2: the read returns the bytes decoded before the last piece, "
    "though the member failed its CRC-16; only the next read raises",
)
def test_s88_1_macbinary_lha_sized_read_returns_bytes_that_failed_their_crc() -> None:
    """Severity: minor (needs a damaged member in a Mac LHA archive; the error still
    comes, one read late, and ``read()`` to the end and ``reader.read()`` raise
    without bytes).

    Promise: ``dev-docs/topics/member-streams.md`` §Reads and errors, "When a check
    fails, that read raises ``CorruptionError`` and returns none of its bytes" and
    "The read that delivers the last declared byte counts, so ``read(member.size)``
    is checked"; ``dev-docs/formats/lha.md`` §Guarantees, "A mismatch raises
    ``CorruptionError``, at the point the shared rules for a failed check give".
    ``v0.7.0`` kept it.

    Where: the same layer as the ARJ test,
    ``src/archivey/internal/format_adapter.py:2574``. ``_MacBinaryStream.read``
    (``packages/archivey-legacy-formats/src/archivey_legacy_formats/lha.py:1107``)
    checks the CRC-16 in the call that takes the fork's last piece; the LZH decoder
    gives the fork in pieces, so the pieces before the last are already taken when
    that call raises."""
    data = (bytes(range(256)) * 400)[:100_000]
    wrapped = _macbinary(data)
    raw = lha_util.archive(
        [
            lha_util.Member(
                b"hello.txt",
                wrapped,
                method="-lh5-",
                os_id=b"m",
                crc=lha_util.crc16(wrapped) ^ 1,
            )
        ]
    )
    with archivey.open_archive(io.BytesIO(raw)) as reader:
        (member,) = reader.members()
        assert member.size == len(data)
        with reader.open(member) as stream, pytest.raises(CorruptionError):
            stream.read(member.size)
