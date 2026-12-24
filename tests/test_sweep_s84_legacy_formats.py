"""Failing regression tests from sweep S84, area 4 (legacy formats: LHA, ARJ, .Z,
and the DOS-era ZIP methods in ``packages/archivey-legacy-formats``).

Each test asserts the promised behaviour from the format handbook pages or public API
docs and stays ``@pytest.mark.xfail(strict=True)`` until its bug is fixed. Base commit:
``15c222acd896d5896420850eb486ebec784b6250`` (branch
``claude/project-thread-pl8y2y-compressors``).
"""

from __future__ import annotations

import io
import struct
import zlib

import pytest

import archivey
from archivey.config import ArchiveyConfig, DecoderLimits
from archivey.exceptions import CorruptionError, ResourceLimitError, TruncatedError
from tests.arj_util import header as arj_header
from tests.conftest import requires
from tests.lha_util import (
    Member as LhaMember,
    archive as lha_archive,
    compress as lzh_compress,
    crc16,
)

pytestmark = requires("archivey_legacy_formats")

_MAC_EPOCH = 2082844800  # 1904-01-01 to 1970-01-01, in seconds
_MTIME = 1_700_000_000


def _macbinary_wrapper(
    name: bytes,
    data_fork: bytes,
    resource_fork: bytes = b"",
    *,
    mtime: int = _MTIME,
) -> bytes:
    """A minimal MacBinary header plus forks, padded to a 128-byte multiple."""
    head = bytearray(128)
    head[1] = len(name)
    head[2 : 2 + len(name)] = name
    head[0x41:0x45] = b"TEXT"
    head[0x45:0x49] = b"ttxt"
    struct.pack_into(
        ">IIII",
        head,
        0x53,
        len(data_fork),
        len(resource_fork),
        mtime + _MAC_EPOCH,
        mtime + _MAC_EPOCH,
    )
    body = bytes(head) + data_fork + resource_fork
    pad = (-len(body)) % 128
    return body + bytes(pad)


def _lha_level2_mac(
    name: bytes,
    payload: bytes,
    *,
    stored_data: bytes | None = None,
    method: bytes = b"-lh0-",
    crc: int | None = None,
    mtime: int = _MTIME,
) -> bytes:
    """A level-2 MacLHA (OS id ``m``) single-member archive."""
    if stored_data is None:
        stored_data = payload
    if crc is None:
        crc = crc16(payload)
    ext_name = struct.pack("<B", 0x01) + name + struct.pack("<H", 0)
    total_len = 26 + len(ext_name)
    if total_len & 0xFF == 0:
        ext_name += b"\x00"
        total_len += 1
    hdr = struct.pack(
        "<H5sIIIBBHBH",
        total_len,
        method,
        len(stored_data),
        len(payload),
        mtime,
        0,
        2,
        crc,
        ord("m"),
        len(ext_name),
    )
    return hdr + ext_name + stored_data + b"\x00"


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="S84-LEG-1: empty MacBinary member skips CRC-16 check because bounded=True",
)
def test_s84_LEG_1_empty_macbinary_skips_crc16() -> None:
    """🔴 blocking — CONFIRMED.

    What goes wrong: An LHA MacBinary member whose data fork and resource fork are both
    empty (unwrapped ``member.size == 0``) passes ``reader.read(member)`` and
    ``verify_all()`` with ``Verification.CHECKSUM`` even when its stored CRC-16 is
    wrong. ``LhaReader.open_member`` returns ``MemberData(unwrapped, checked=True,
    bounded=True, ...)``; with ``bounded=True`` and ``size == 0``, ``VerifyingStream``
    never calls ``_MacBinaryStream.readinto``, so the 128-byte MacBinary header is
    never decoded and ``_MacBinaryStream._finish()`` never checks the CRC-16.

    Rule broken: ``dev-docs/formats/lha.md`` §Guarantees ("MacLHA members": "For such a
    member, the CRC-16 is still checked over every decoded byte, the dropped ones too";
    "Checksums and damage": "A member read to its end has its data checked against the
    stored CRC-16. A mismatch raises CorruptionError").

    Where: ``LhaReader.open_member`` in
    ``packages/archivey-legacy-formats/src/archivey_legacy_formats/lha.py:945``.

    Suggested fix: Pass ``bounded=False`` (or ``bounded=bool(locator.fork)``) for
    ``_MacBinaryStream`` so the verifier reads to EOF and runs ``_finish()``.
    """
    wrapper = _macbinary_wrapper(b"empty.txt", b"")
    raw = _lha_level2_mac(b"empty.txt", wrapper, crc=crc16(wrapper) ^ 0xFFFF)
    with archivey.open_archive(io.BytesIO(raw), format="lha") as reader:
        member = reader.members()[0]
        assert member.size == 0
        with pytest.raises(CorruptionError):
            reader.read(member)


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="S84-LEG-2: _MacBinaryStream._drop bypasses max_nest_decoded_bytes",
)
def test_s84_LEG_2_macbinary_drop_bypasses_max_nest_decoded_bytes() -> None:
    """🔴 blocking — CONFIRMED.

    What goes wrong: Reading an LHA MacBinary member whose data fork is small (10 bytes)
    and whose dropped resource fork is large (10 KiB, compressed with ``-lh5-``)
    decodes all 10 240 bytes of the wrapper without raising ``ResourceLimitError``
    under ``DecoderLimits(max_nest_decoded_bytes=1024)``. ``_MacBinaryStream._drop``
    reads and discards the 128-byte header and ``self._rest`` directly from
    ``self._inner`` without drawing those bytes through
    ``ReaderContext.skip_decoded``.

    Rule broken: ``src/archivey/config.py`` ``DecoderLimits.max_nest_decoded_bytes``
    ("every byte any reader of the nest decodes counts ... The read that crosses it
    raises ResourceLimitError").

    Where: ``_MacBinaryStream._drop`` in
    ``packages/archivey-legacy-formats/src/archivey_legacy_formats/lha.py:1129-1136``.

    Suggested fix: Pass ``self._context`` to ``_MacBinaryStream`` and draw dropped
    header and fork bytes via ``self._context.skip_decoded(...)``.
    """
    wrapper = _macbinary_wrapper(b"mac.txt", b"0123456789", b"A" * 10_000)
    compressed = lzh_compress(wrapper, "-lh5-")
    raw = _lha_level2_mac(b"mac.txt", wrapper, stored_data=compressed, method=b"-lh5-")
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(max_nest_decoded_bytes=1024, max_ratio=None)
    )
    with archivey.open_archive(io.BytesIO(raw), format="lha", config=config) as reader:
        member = reader.members()[0]
        assert member.size == 10
        with pytest.raises(ResourceLimitError):
            reader.read(member)


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="S84-LEG-3: 1- or 2-byte ARJ 'U' extended header is silently ignored",
)
@pytest.mark.parametrize("ext_bytes", [b"U", b"U\x00"])
def test_s84_LEG_3_arj_short_unix_special_header_not_refused(
    ext_bytes: bytes,
) -> None:
    """🟢 minor — CONFIRMED.

    What goes wrong: An ARJ member with a ``U`` (Unix special) extended header cut
    short at 1 or 2 bytes (``b"U"`` or ``b"U\\x00"``) is silently listed as
    ``MemberType.OTHER`` instead of raising ``CorruptionError``. Because
    ``_Headers._apply_extended`` checks ``if len(data) < 3 or data[0] != _UX_TAG:
    return``, a truncated ``U`` header shorter than 3 bytes returns instead of
    raising.

    Rule broken: ``dev-docs/formats/arj.md`` §Guarantees ("Checksums and damage":
    "CorruptionError is also raised for ... a Unix special header cut short").

    Where: ``_Headers._apply_extended`` in
    ``packages/archivey-legacy-formats/src/archivey_legacy_formats/arj.py:445``.

    Suggested fix: Check ``if not data or data[0] != _UX_TAG: return`` first, then
    raise ``CorruptionError("an ARJ Unix special header is cut short")`` when
    ``len(data) < 3``.
    """
    raw = (
        arj_header(b"test.arj", file_type=2)
        + arj_header(b"sym", file_type=6, host=2, extended=(ext_bytes,))
        + b"\x60\xea\x00\x00"
    )
    with (
        pytest.raises(CorruptionError),
        archivey.open_archive(io.BytesIO(raw), format="arj") as reader,
    ):
        reader.members()


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S84-LEG-4: _Split.goes_on_in skips part_start check when cut_before is True",
)
def test_s84_LEG_4_arj_split_merges_disconnected_runs_when_vol1_missing() -> None:
    """🟢 minor — CONFIRMED.

    What goes wrong: When volume 1 of an ARJ volume set is missing (``cut_before`` is
    True) and a middle volume is also missing (volume 2 holds bytes 100..150 and
    volume 4 holds bytes 500..550 of ``big.bin``), ``_Split.goes_on_in`` bypasses the
    ``part_start`` contiguity check because ``self.cut_before`` is True and merges the
    two disconnected runs into one listed member instead of listing ``big.bin`` twice.

    Rule broken: ``dev-docs/formats/arj.md`` §Volume rules, rules 4 and 5 ("A part
    continues a member only as the first member of the next volume, with the same name
    and, when its header says where in the member it starts, only where the parts so
    far end"; "A member with a part missing is listed with no size, and once for each
    run of parts that is there").

    Where: ``_Split.goes_on_in`` in
    ``packages/archivey-legacy-formats/src/archivey_legacy_formats/arj.py:223``.

    Suggested fix: Check ``header.part_start == (self.first.part_start or 0) +
    self.size`` whenever both ``self.first.part_start`` and ``header.part_start`` are
    not ``None``.
    """
    part2 = b"A" * 50
    part4 = b"B" * 50
    vol2 = (
        arj_header(b"set.a01", file_type=2, flags=0x04)
        + arj_header(
            b"big.bin",
            file_type=0,
            flags=0x0C,
            stored=len(part2),
            size=len(part2),
            crc=zlib.crc32(part2),
            part_start=100,
        )
        + part2
        + b"\x60\xea\x00\x00"
    )
    vol4 = (
        arj_header(b"set.a03", file_type=2, flags=0x00)
        + arj_header(
            b"big.bin",
            file_type=0,
            flags=0x08,
            stored=len(part4),
            size=len(part4),
            crc=zlib.crc32(part4),
            part_start=500,
        )
        + part4
        + b"\x60\xea\x00\x00"
    )
    listed: list[str] = []
    with (
        archivey.open_archive(
            [io.BytesIO(vol2), io.BytesIO(vol4)], format="arj"
        ) as reader,
        pytest.raises(TruncatedError),
    ):
        for member in reader:
            listed.append(member.name)
    assert listed == ["big.bin", "big.bin"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S84-LEG-5: trailing NUL in level-1 LHA name wipes 0x3F comment record",
)
def test_s84_LEG_5_lha_level1_nul_in_name_clobbers_comment_record() -> None:
    """🟢 minor — CONFIRMED.

    What goes wrong: A level-1 LHA member that has a ``0x3F`` comment extended header
    (``b"ext comment"``) and a trailing NUL in its name (``b"foo.txt\\x00"``) loses
    its comment (``member.comment`` becomes ``None``). ``LhaReader._member`` runs
    ``raw, comment = raw.split(b"\\0", 1)``, unconditionally overwriting ``comment``
    from the ``0x3F`` record with the empty bytes after the NUL.

    Rule broken: ``dev-docs/formats/lha.md`` §Guarantees ("Names and metadata": "A
    comment record (0x3F), or an Amiga file note after a NUL in a level 0 or 1 name,
    is member.comment. The name ends at the NUL").

    Where: ``LhaReader._member`` in
    ``packages/archivey-legacy-formats/src/archivey_legacy_formats/lha.py:751-753``.

    Suggested fix: Only assign ``comment = note`` when ``note`` is non-empty (or when
    ``comment is None``).
    """
    raw = lha_archive(
        [
            LhaMember(
                name=b"foo.txt\x00",
                data=b"hello",
                level=1,
                method="-lh0-",
                comment=b"ext comment",
            )
        ]
    )
    with archivey.open_archive(io.BytesIO(raw), format="lha") as reader:
        member = reader.members()[0]
        assert member.name == "foo.txt"
        assert member.comment == "ext comment"
