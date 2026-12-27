"""The walk over ZIP local headers (``zip.local_walk``), checked against stdlib.

The reader walks the local headers when it finds no end record, or when the directory is
damaged part way. Archives come from stdlib ``zipfile`` written to a seekable buffer
(sizes in every local header) and to a stream it cannot seek (bit 3 and a data
descriptor on every member, STORED ones included).
"""

from __future__ import annotations

import io
import random
import struct
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass

import pytest

import archivey
from archivey.exceptions import CorruptionError, TruncatedError
from archivey.internal.backends.zip import local_walk as zip_local_walk
from archivey.internal.backends.zip.local_walk import (
    DATA_DESCRIPTOR_SIGNATURE,
    DataDescriptor,
    LocalHeaderWalk,
    match_damaged_descriptor,
    match_descriptor,
)
from archivey.internal.backends.zip.parser import read_local_header
from archivey.internal.sfx import SFX_MAX
from tests.zip_descriptors import NonSeekableSink, without_descriptor_signatures

_RANDOM = random.Random(770)
_DATA = {
    "stored.txt": (b"stored " * 50, zipfile.ZIP_STORED),
    "deflated.txt": (b"deflate me " * 500, zipfile.ZIP_DEFLATED),
    "empty.txt": (b"", zipfile.ZIP_DEFLATED),
    "big-stored.bin": (_RANDOM.randbytes(300_000), zipfile.ZIP_STORED),
    "big-deflated.bin": (
        _RANDOM.randbytes(200_000) + b"z" * 100_000,
        zipfile.ZIP_DEFLATED,
    ),
    "dir/": (b"", zipfile.ZIP_STORED),
}


def _write(*, bit3: bool, force_zip64: bool = False) -> bytes:
    out: io.BytesIO | NonSeekableSink = NonSeekableSink() if bit3 else io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name, (data, method) in _DATA.items():
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 2, 3, 4, 6))
            info.compress_type = method
            with zf.open(info, "w", force_zip64=force_zip64) as member:
                member.write(data)
    return bytes(out.getvalue())


@dataclass
class _Walked:
    name: bytes
    offset: int
    descriptor: DataDescriptor | None


def _walk(raw: bytes) -> tuple[list[_Walked], LocalHeaderWalk]:
    """Every member of ``raw``, and the walk where it stopped after them."""
    walk = LocalHeaderWalk(io.BytesIO(raw))
    walked: list[_Walked] = []
    while (entry := walk.next_entry()) is not None:
        walked.append(_Walked(entry.header.name, entry.offset, walk.skip_member(entry)))
    return walked, walk


def _names(walked: list[_Walked]) -> list[str]:
    return [w.name.decode() for w in walked]


def _stored_bit3(*members: tuple[str, bytes]) -> bytes:
    """STORED members whose sizes are in data descriptors."""
    out = NonSeekableSink()
    with zipfile.ZipFile(out, "w") as zf:
        for name, data in members:
            with zf.open(name, "w") as member:
                member.write(data)
    return bytes(out.getvalue())


@pytest.mark.parametrize("bit3", [False, True], ids=["sizes", "bit3"])
@pytest.mark.parametrize("force_zip64", [False, True], ids=["classic", "zip64"])
def test_walk_finds_what_zipfile_wrote(bit3: bool, force_zip64: bool) -> None:
    raw = _write(bit3=bit3, force_zip64=force_zip64)
    walked, walk = _walk(raw)
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        assert _names(walked) == zf.namelist()
        for w in walked:
            info = zf.getinfo(w.name.decode())
            assert w.offset == info.header_offset
            if bit3:
                assert w.descriptor is not None
                assert w.descriptor.crc == info.CRC
                assert w.descriptor.compressed_size == info.compress_size
                assert w.descriptor.file_size == info.file_size
            else:
                assert w.descriptor is None
    assert walk.source.offset == raw.index(b"PK\x01\x02")


def test_stored_members_written_without_seeking_defer_their_sizes() -> None:
    """The case the STORED scan exists for: zipfile, writing to a stream it cannot
    seek, sets bit 3 on STORED members too (measured)."""
    entry = LocalHeaderWalk(io.BytesIO(_write(bit3=True))).next_entry()
    assert entry is not None
    assert entry.header.name == b"stored.txt"
    assert entry.deferred
    assert entry.header.compressed_size == 0


def test_the_stored_scan_ignores_a_descriptor_signature_inside_the_data() -> None:
    payload = b"a" * 100 + DATA_DESCRIPTOR_SIGNATURE + b"\x00" * 40 + b"tail"
    walked, _ = _walk(_stored_bit3(("x", payload), ("y", b"after")))
    sizes = [w.descriptor.file_size for w in walked if w.descriptor is not None]
    assert _names(walked) == ["x", "y"]
    assert sizes == [len(payload), len(b"after")]


def test_the_stored_scan_stops_at_a_planted_descriptor_for_a_prefix() -> None:
    """The member carries, in its own data, a valid descriptor for a prefix of itself
    followed by a header signature, so the walk ends it early."""
    prefix = b"prefix bytes"
    planted = (
        DATA_DESCRIPTOR_SIGNATURE
        + struct.pack("<LLL", zlib.crc32(prefix), len(prefix), len(prefix))
        + b"PK\x01\x02"
    )
    walked, _ = _walk(_stored_bit3(("x", prefix + planted + b"rest")))
    (x,) = walked
    assert x.descriptor is not None
    assert x.descriptor.compressed_size == len(prefix)


def test_an_empty_archive_starts_with_the_end_record() -> None:
    buf = io.BytesIO()
    zipfile.ZipFile(buf, "w").close()
    walked, walk = _walk(buf.getvalue())
    assert walked == []
    assert walk.source.offset == 0


def test_a_stub_before_the_archive_is_found() -> None:
    raw = _write(bit3=False)
    stub = b"MZ" + b"\x90" * 5000 + b"PK\x03\x04 decoy" + b"\x00" * 100
    walked, _ = _walk(stub + raw)
    assert walked[0].offset == len(stub)
    assert _names(walked) == list(_DATA)


def test_rejected_stub_candidates_are_not_capped() -> None:
    # Detection caps no ZIP decoys; neither does the walk.
    raw = _write(bit3=False)
    stub = b"MZ" + (b"PK\x03\x04" + b"\x00" * 26) * 300
    walked, _ = _walk(stub + raw)
    assert walked[0].offset == len(stub)
    assert _names(walked) == list(_DATA)


@pytest.mark.parametrize("signature", [b"PK\x01\x02", b"PK\x06\x08"])
def test_a_stream_that_starts_at_the_directory_has_no_member(signature: bytes) -> None:
    raw = _write(bit3=False)
    walk = LocalHeaderWalk(io.BytesIO(signature + raw[raw.index(b"PK\x01\x02") + 4 :]))
    assert walk.next_entry() is None
    assert walk.source.offset == 0


@pytest.mark.parametrize("before_limit", [4, 20, 100])
def test_a_long_header_across_the_scan_window_end_is_found(before_limit: int) -> None:
    # The candidate starts inside the window; its 65 535-byte name runs past it.
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("n" * 0xFFFF, b"data")
    stub = b"\x00" * (SFX_MAX - before_limit)
    walked, _ = _walk(stub + out.getvalue())
    assert [w.offset for w in walked] == [len(stub)]


def test_no_local_header_in_the_scan_window_is_corruption() -> None:
    walk = LocalHeaderWalk(io.BytesIO(b"\x00" * 1000))
    with pytest.raises(CorruptionError, match="no ZIP local header"):
        walk.next_entry()


def test_a_stub_before_an_archive_with_no_local_header_has_no_member() -> None:
    """No local header in the window, but an end record: an empty archive behind a
    stub, not damage."""
    buf = io.BytesIO()
    zipfile.ZipFile(buf, "w").close()
    walk = LocalHeaderWalk(io.BytesIO(b"MZ" + b"\x00" * 5000 + buf.getvalue()))
    assert walk.next_entry() is None


def test_an_end_record_signature_in_a_stub_past_the_window_is_no_archive() -> None:
    """Only an end record where an archive ending the stream would put it counts: a
    signature inside a stub that runs past the scan window leaves the error."""
    buf = io.BytesIO()
    zipfile.ZipFile(buf, "w").close()
    stub = b"MZ" + b"\x00" * 100 + b"PK\x05\x06" + b"\x00" * SFX_MAX
    walk = LocalHeaderWalk(io.BytesIO(stub + buf.getvalue()))
    with pytest.raises(CorruptionError, match="no ZIP local header"):
        walk.next_entry()


def test_a_gap_after_a_deferred_last_member_is_not_read_past() -> None:
    # A descriptor must be followed by a ZIP signature: that is what stops a planted
    # descriptor inside STORED data. So bytes after the last member's descriptor make
    # the scan take the real descriptor for data. Gaps are read past only after a
    # member whose header states its size.
    raw = _write(bit3=True)
    at = raw.index(b"PK\x01\x02")
    with pytest.raises(CorruptionError, match="none matches its data"):
        _walk(raw[:at] + b"APK " * 10 + raw[at:])


def test_the_walk_stops_at_bytes_that_are_no_zip_record() -> None:
    raw = _write(bit3=False)
    at = raw.index(b"PK\x01\x02")
    walked, walk = _walk(raw[:at] + b"APK Sig Block 42 " * 10 + raw[at:])
    assert _names(walked) == list(_DATA)
    assert walk.source.offset == at


@pytest.mark.parametrize("bit3", [False, True], ids=["sizes", "bit3"])
def test_a_stream_cut_before_the_directory_is_truncation(bit3: bool) -> None:
    raw = _write(bit3=bit3)
    walk = LocalHeaderWalk(io.BytesIO(raw[: raw.index(b"PK\x01\x02")]))
    names = []
    with pytest.raises(TruncatedError, match="before the central directory"):
        while (entry := walk.next_entry()) is not None:
            walk.skip_member(entry)
            names.append(entry.header.name)
    assert len(names) == len(_DATA)


@pytest.mark.parametrize(
    ("bit3", "message"),
    [
        pytest.param(False, "inside member #0's data", id="sizes"),
        pytest.param(True, "before its data descriptor", id="bit3"),
    ],
)
def test_a_stream_cut_inside_a_members_data_is_truncation(
    bit3: bool, message: str
) -> None:
    raw = _write(bit3=bit3)
    walk = LocalHeaderWalk(io.BytesIO(raw[: raw.index(b"stored ") + 10]))
    entry = walk.next_entry()
    assert entry is not None
    with pytest.raises(TruncatedError, match=message):
        walk.skip_member(entry)


def test_descriptors_without_their_signature_are_found_by_what_follows() -> None:
    """Early PKZIP wrote descriptors without ``PK\\x07\\x08`` (APPNOTE 4.3.9.3): the
    scan finds one by the ZIP signature after it and the size and CRC it states."""
    signed = _write(bit3=True)
    raw = without_descriptor_signatures(signed)
    assert DATA_DESCRIPTOR_SIGNATURE not in raw
    walked, _ = _walk(raw)
    with zipfile.ZipFile(io.BytesIO(signed)) as zf:
        assert _names(walked) == zf.namelist()
        for w in walked:
            if w.descriptor is not None:
                info = zf.getinfo(w.name.decode())
                assert w.descriptor.compressed_size == info.compress_size
                assert w.descriptor.length == 12


def test_an_unsigned_descriptor_with_one_damaged_field_is_found() -> None:
    """Its CRC and uncompressed size still place it: the member ends there, and the
    damaged compressed size is returned as stored, for the directory to contradict."""
    raw = bytearray(without_descriptor_signatures(_write(bit3=True)))
    stored = _DATA["stored.txt"][0]
    raw[raw.index(stored) + len(stored) + 4] ^= 0xFF  # the compressed size's low byte
    walked, _ = _walk(bytes(raw))
    assert _names(walked) == list(_DATA)
    descriptor = walked[0].descriptor
    assert descriptor is not None
    assert descriptor.file_size == descriptor.measured == len(stored)
    assert descriptor.compressed_size == len(stored) ^ 0xFF


def test_an_unsigned_descriptor_that_matches_nothing_is_corruption() -> None:
    """A descriptor with two fields that do not match the data cannot be told from
    data: the scan reads to the end record and gives up."""
    raw = bytearray(without_descriptor_signatures(_write(bit3=True)))
    stored = _DATA["stored.txt"][0]
    first = raw.index(stored) + len(stored)
    raw[first + 4] ^= 0xFF  # the compressed size's low byte
    raw[first + 8] ^= 0xFF  # the uncompressed size's low byte
    with pytest.raises(CorruptionError, match="none matches its data"):
        _walk(bytes(raw))


@pytest.mark.parametrize(
    ("descriptor", "zip64"),
    [
        (DATA_DESCRIPTOR_SIGNATURE + struct.pack("<LLL", 7, 10, 20), False),
        (struct.pack("<LLL", 7, 10, 20), False),
        (DATA_DESCRIPTOR_SIGNATURE + struct.pack("<LQQ", 7, 10, 20), True),
        # Java's ZipOutputStream: 8-byte sizes for a big member, no ZIP64 extra.
        (DATA_DESCRIPTOR_SIGNATURE + struct.pack("<LQQ", 7, 10, 20), False),
    ],
    ids=["signed", "unsigned", "zip64", "zip64-without-extra"],
)
def test_match_descriptor_shapes(descriptor: bytes, zip64: bool) -> None:
    buffer = descriptor + b"PK\x03\x04"
    found = match_descriptor(
        buffer, 0, compressed_size=10, crc=7, file_size=20, zip64=zip64, at_end=False
    )
    assert found is not None
    assert (found.crc, found.compressed_size, found.file_size) == (7, 10, 20)
    assert found.length == len(descriptor)


def test_a_4_byte_descriptor_past_4_gib_gives_back_both_full_sizes() -> None:
    # A member past 4 GiB whose descriptor has 4-byte sizes matches modulo 2**32;
    # neither size may come back truncated.
    csize, usize = 2**32 + 10, 2**32 + 20
    buffer = (
        DATA_DESCRIPTOR_SIGNATURE
        + struct.pack("<LLL", 7, csize & 0xFFFFFFFF, usize & 0xFFFFFFFF)
        + b"PK\x03\x04"
    )
    found = match_descriptor(
        buffer,
        0,
        compressed_size=csize,
        crc=7,
        file_size=usize,
        zip64=False,
        at_end=False,
    )
    assert found is not None
    assert (found.compressed_size, found.file_size) == (csize, usize)


def test_match_descriptor_needs_a_signature_after_it() -> None:
    buffer = DATA_DESCRIPTOR_SIGNATURE + struct.pack("<LLL", 7, 10, 20) + b"junk"
    assert (
        match_descriptor(
            buffer,
            0,
            compressed_size=10,
            crc=7,
            file_size=20,
            zip64=False,
            at_end=False,
        )
        is None
    )
    at_end = buffer[:-4]
    assert (
        match_descriptor(
            at_end, 0, compressed_size=10, crc=7, file_size=20, zip64=False, at_end=True
        )
        is not None
    )


_SIG = DATA_DESCRIPTOR_SIGNATURE


@pytest.mark.parametrize(
    ("descriptor", "taken"),
    [
        # Without a signature: two of the CRC (7) and sizes (10, 20) must agree.
        (struct.pack("<LLL", 8, 10, 20), True),
        (struct.pack("<LLL", 7, 11, 20), True),
        (struct.pack("<LLL", 7, 10, 21), True),
        (struct.pack("<LLL", 8, 11, 20), False),
        (struct.pack("<LLL", 8, 10, 21), False),
        # With one: the compressed size alone, or two fields.
        (_SIG + struct.pack("<LLL", 8, 10, 21), True),
        (_SIG + struct.pack("<LLL", 7, 11, 20), True),
        (_SIG + struct.pack("<LLL", 8, 11, 20), False),
        # With a damaged one: all three fields.
        (b"PK\x07\x09" + struct.pack("<LLL", 7, 10, 20), True),
        (b"PK\x07\x09" + struct.pack("<LLL", 8, 10, 20), False),
    ],
)
def test_match_damaged_descriptor_takes_one_damaged_field(
    descriptor: bytes, taken: bool
) -> None:
    buffer = descriptor + b"PK\x03\x04"
    found = match_damaged_descriptor(
        buffer, 0, compressed_size=10, crc=7, file_size=20, zip64=False, at_end=False
    )
    assert (found is not None) == taken
    if found is not None:
        # The fields as stored, so the caller and the directory can judge them.
        stored = struct.unpack("<LLL", descriptor[-12:])
        assert (found.crc, found.compressed_size, found.file_size) == stored
        assert found.length == len(descriptor)


@pytest.mark.parametrize("signed", [True, False], ids=["signed", "unsigned"])
def test_match_damaged_descriptor_reads_8_byte_sizes(signed: bool) -> None:
    """A ZIP64 shape: 8-byte sizes, the uncompressed one damaged."""
    csize, usize = 2**32 + 10, 2**32 + 20
    descriptor = (_SIG if signed else b"") + struct.pack("<LQQ", 7, csize, usize + 1)
    found = match_damaged_descriptor(
        descriptor + b"PK\x03\x04",
        0,
        compressed_size=csize,
        crc=7,
        file_size=usize,
        zip64=True,
        at_end=False,
    )
    assert found is not None
    assert (found.crc, found.compressed_size, found.file_size) == (7, csize, usize + 1)
    assert found.length == len(descriptor)


def test_match_damaged_descriptor_gives_back_full_sizes_past_4_gib() -> None:
    """A 4-byte shape past 4 GiB: the size that agrees modulo 2**32 comes back whole,
    the damaged one as stored."""
    csize, usize = 2**32 + 10, 2**32 + 20
    descriptor = struct.pack("<LLL", 8, csize & 0xFFFFFFFF, usize & 0xFFFFFFFF)
    found = match_damaged_descriptor(
        descriptor + b"PK\x03\x04",
        0,
        compressed_size=csize,
        crc=7,
        file_size=usize,
        zip64=False,
        at_end=False,
    )
    assert found is not None
    assert (found.crc, found.compressed_size, found.file_size) == (8, csize, usize)
    damaged = struct.pack("<LLL", 7, csize & 0xFFFFFFFF, (usize + 1) & 0xFFFFFFFF)
    found = match_damaged_descriptor(
        damaged + b"PK\x03\x04",
        0,
        compressed_size=csize,
        crc=7,
        file_size=usize,
        zip64=False,
        at_end=False,
    )
    assert found is not None
    assert (found.compressed_size, found.file_size) == (csize, (usize + 1) & 0xFFFFFFFF)


def test_match_damaged_descriptor_needs_a_signature_after_it() -> None:
    buffer = struct.pack("<LLL", 8, 10, 20) + b"junk"
    assert (
        match_damaged_descriptor(
            buffer,
            0,
            compressed_size=10,
            crc=7,
            file_size=20,
            zip64=False,
            at_end=False,
        )
        is None
    )


def test_an_encrypted_stored_scan_matches_size_and_signature_only() -> None:
    """Under encryption the descriptor's CRC covers the plaintext, which the scan never
    sees: the size and the signature after the descriptor are what it matches."""
    raw = bytearray(_write(bit3=True))
    first = raw.index(DATA_DESCRIPTOR_SIGNATURE)
    struct.pack_into("<L", raw, first + 4, 0xDEADBEEF)  # a CRC the bytes do not have
    raw[6] |= 0x01  # the first member's encryption flag
    walked, _ = _walk(bytes(raw))
    assert _names(walked) == list(_DATA)
    descriptor = walked[0].descriptor
    assert descriptor is not None
    assert descriptor.crc == 0xDEADBEEF
    assert descriptor.compressed_size == len(_DATA["stored.txt"][0])


def _planted_signed(size: int) -> bytes:
    """12-byte blocks: a descriptor signature, a wrong CRC, the block's own offset
    as its compressed size. No ZIP header follows any, so none is a candidate: what
    the scan planted before it looked for the header after a descriptor."""
    return b"".join(
        DATA_DESCRIPTOR_SIGNATURE + b"\x00" * 4 + struct.pack("<L", offset)
        for offset in range(0, size, 12)
    )


def _planted_followed(size: int) -> bytes:
    """16-byte blocks: an unsigned descriptor (a wrong CRC, the block's own offset as
    its compressed size) and a local header signature after it, so every block is a
    candidate whose size fits and reaches the CRC. The prefix keeps block 0 from
    being a valid descriptor for empty data."""
    prefix = b"pfx!"
    return prefix + b"".join(
        struct.pack("<LLL", 0, offset, 0) + b"PK\x03\x04"
        for offset in range(len(prefix), size, 16)
    )


@pytest.mark.parametrize(
    "plant", [_planted_signed, _planted_followed], ids=["signed", "followed"]
)
def test_planted_descriptor_signatures_cost_one_pass(
    monkeypatch: pytest.MonkeyPatch, plant: Callable[[int], bytes]
) -> None:
    """A STORED member full of planted descriptors is scanned in linear time.

    With ``_planted_followed`` every candidate passes the size test and reaches the
    CRC. Fails if the CRC is recomputed from the start of the buffer for each
    candidate (quadratic bytes into ``zlib.crc32``).
    """
    payload = plant(1_200_000)
    raw = _stored_bit3(("x", payload))
    fed = 0

    class _CountingZlib:
        @staticmethod
        def crc32(data: bytes, value: int = 0) -> int:
            nonlocal fed
            fed += len(data)
            return zlib.crc32(data, value)

    monkeypatch.setattr(zip_local_walk, "zlib", _CountingZlib)
    walked, _ = _walk(raw)
    assert walked[0].descriptor is not None
    assert walked[0].descriptor.file_size == len(payload)
    # Once over the bytes passed, and while scanning once over each candidate's
    # bytes past the earliest start a shape can have: up to the 12 bytes from there
    # to its own start, per candidate.
    assert fed <= 3 * len(payload)


def _zip64_local_header(
    extra_sizes: bytes,
    *,
    compressed_size: int = 0xFFFF_FFFF,
    file_size: int = 0xFFFF_FFFF,
) -> bytes:
    """A STORED local header with the given 32-bit sizes (all ones by default) and a
    ZIP64 extra field holding ``extra_sizes``; no data follows."""
    name = b"big.bin"
    extra = (
        struct.pack("<HH", 0x0001, len(extra_sizes)) + extra_sizes
        if extra_sizes
        else b""
    )
    fixed = struct.pack(
        "<4sHHHHHIIIHH",
        b"PK\x03\x04",
        45,
        0,
        0,
        0,
        0,
        0,
        compressed_size,
        file_size,
        len(name),
        len(extra),
    )
    return fixed + name + extra


@pytest.mark.parametrize("size", [0xFFFF_FFFE, 0xFFFF_FFFF, 0x1_0000_0000])
def test_a_zip64_extra_size_of_all_ones_is_a_real_size(size: int) -> None:
    # zipfile writes exactly this header for a STORED member of 4294967295 bytes: the
    # extra field holds all ones as the size, which is not a deferral.
    raw = _zip64_local_header(struct.pack("<QQ", size, size))
    entry = LocalHeaderWalk(io.BytesIO(raw)).next_entry()
    assert entry is not None
    assert entry.header.compressed_size == size
    assert entry.header.file_size == size


@pytest.mark.parametrize(
    ("extra_sizes", "sizes", "which"),
    [
        (b"", {}, "compressed"),
        (struct.pack("<Q", 5), {}, "compressed"),
        (b"", {"compressed_size": 5}, "uncompressed"),
        (b"", {"file_size": 5}, "compressed"),
    ],
    ids=["no-extra", "file-size-only", "uncompressed-alone", "compressed-alone"],
)
def test_a_size_no_zip64_extra_holds_is_corruption(
    extra_sizes: bytes, sizes: dict[str, int], which: str
) -> None:
    raw = _zip64_local_header(extra_sizes, **sizes)
    with pytest.raises(
        CorruptionError, match=f"defers its {which} size .* does not hold"
    ):
        LocalHeaderWalk(io.BytesIO(raw)).next_entry()


def test_an_unheld_local_size_reads_by_the_directory() -> None:
    """The sizes come from the directory, so a local header whose size defers to a
    ZIP64 field it lacks does not stop the read (``formats/zip.md`` §2.2.2)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.txt", b"hello " * 10)
    raw = bytearray(buf.getvalue())
    struct.pack_into("<I", raw, 22, 0xFFFF_FFFF)  # the local uncompressed size
    with archivey.open_archive(io.BytesIO(bytes(raw))) as reader:
        assert reader.read("a.txt") == b"hello " * 10


def test_a_descriptor_compressed_size_past_2_63_is_an_archivey_error() -> None:
    # Found by fuzzing. A stored bit-3 member with no data, then an 8-byte descriptor
    # with no signature: CRC 0, compressed size 0xCD2B000000000000, uncompressed 0.
    # The walk past a missing directory kept the compressed size in a signed array,
    # and the open raised OverflowError instead of an archivey error.
    header = struct.pack(
        "<4sHHHHHIIIHH", b"PK\x03\x04", 0x2102, 0x184C, 0, 0, 0, 0xFF00, 0, 43, 0, 0
    )
    descriptor = struct.pack("<IQQ", 0, 0xCD2B << 48, 0)
    with (
        pytest.raises(archivey.ArchiveyError),
        archivey.open_archive(io.BytesIO(header + descriptor)) as reader,
    ):
        reader.members()


@pytest.mark.parametrize("cut", [12, 31])
def test_truncated_local_header_message_agrees(cut: int) -> None:
    """The read of one member and the walk word a cut inside a local header alike, in
    the fixed header (12) and in the name (31)."""
    with io.BytesIO() as out:
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr("hello.txt", b"data")
        raw = out.getvalue()[:cut]
    with pytest.raises(TruncatedError) as read_error:
        read_local_header(lambda offset, size: raw[offset : offset + size], 0)
    with pytest.raises(TruncatedError) as walk_error:
        LocalHeaderWalk(io.BytesIO(raw)).next_entry()
    assert str(walk_error.value) == str(read_error.value)
