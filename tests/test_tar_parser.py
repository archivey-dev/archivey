"""Unit tests for the native TAR header parser and walker (``tar/parser.py``).

The archives here are written by stdlib ``tarfile`` (the fixture writer for TAR) or
built block by block where only a crafted archive has the shape. The differential
tests against ``tarfile`` and GNU tar listings are in
``test_tar_parser_differential.py``.
"""

from __future__ import annotations

import io
import tarfile
from collections.abc import Callable

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    DiagnosticCode,
    DiagnosticPolicy,
    open_archive,
)
from archivey.exceptions import (
    CorruptionError,
    DiagnosticRaisedError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.backends.tar.fields import (
    BLOCKSIZE,
    checksum_matches,
    parse_number,
)
from archivey.internal.backends.tar.parser import (
    PAX_KEYWORD_BYTES,
    Ambiguity,
    HeaderBlock,
    HeaderFormat,
    LinkData,
    NameSource,
    RejectedBlock,
    SparseFormat,
    SparseMap,
    TarEnd,
    TarEndKind,
    TarEntry,
    TarWalker,
    ZeroBlock,
    parse_header_block,
    parse_pax_records,
    read_sparse_map_1_0,
    shown_value,
    sparse_map_0_0,
    sparse_map_0_1,
    validate_sparse_map,
)
from archivey.internal.diagnostic_contexts import HeaderAmbiguityContext
from archivey.types import ExtractionStatus
from tests.tar_build import (
    END as _END,
    block as _block,
    data as _data,
    field as _field,
    octal as _octal,
    pax as _pax,
    pax_body as _pax_body,
    pax_record as _rec,
)


def _walk(
    data: bytes, *, seekable: bool = True, budget=None
) -> tuple[list[TarEntry], TarEnd]:
    walker = TarWalker(io.BytesIO(data), seekable=seekable)
    entries = []
    while isinstance(entry := walker.next_entry(budget), TarEntry):
        entries.append(entry)
    assert walker.end is not None
    return entries, walker.end


def _tarfile_bytes(build: Callable[[tarfile.TarFile], None], **kwargs) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", **kwargs) as t:
        build(t)
    return buf.getvalue()


def _add(t: tarfile.TarFile, name: str, data: bytes = b"", **attrs) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    for key, value in attrs.items():
        setattr(info, key, value)
    t.addfile(info, io.BytesIO(data) if data else None)


# ---------------------------------------------------------------------- numbers


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        (b"0000644\x00", 0o644),
        (b"   644 \x00", 0o644),
        (b"00000000017\x00", 15),
        (b"\x00" * 8, 0),
        (b" " * 8, 0),
        (b"", 0),
        # GNU base-256: 0x80 positive, 0xFF negative, two's complement.
        (b"\x80" + (2**40).to_bytes(11, "big"), 2**40),
        (b"\xff" * 12, -1),
        (b"\xff" + b"\xff" * 10 + b"\xfe", -2),
        # As GNU tar 1.35 reads octal (``from_header``): the digits end at the first
        # NUL or blank, and the bytes after it are not read.
        (b"644\x00XYZ\x00", 0o644),
        (b"12 34\x00\x00\x00", 0o12),
        (b"12\t34\x00\x00\x00", 0o12),
        (b"\t12\x00\x00\x00\x00\x00", 0o12),
        (b"\x00\x00junk\x00\x00", 0),
        (b" \x00junk\x00\x00", 0),
        (b"12345670", 0o12345670),
        # One leading NUL is skipped: an old writer put it there when the previous
        # field overflowed.
        (b"\x0014000000000", 0o14000000000),
        (b"\x000000012", 0o12),
    ],
)
def test_parse_number(field: bytes, expected: int) -> None:
    assert parse_number(field) == expected


@pytest.mark.parametrize(
    "field",
    [
        b"12a\x00",
        b"0x12\x00",
        b"1_0\x00",
        b"+12\x00",
        b"9\x00",
        b"12X\x00\x00\x00",
        b"0000089\x00",
        # The leading NUL is skipped, never taken as the end of an empty number.
        b"\x00junk\x00\x00\x00",
        b"\xa012\x00\x00\x00\x00\x00",
        # Nor is a leading blank, given back when what follows it does not match.
        b" 5x\x00\x00\x00\x00\x00",
        b"  x\x00\x00\x00\x00\x00",
        b"\x00 9\x00\x00\x00\x00\x00",
    ],
)
def test_parse_number_refuses_what_is_not_octal(field: bytes) -> None:
    with pytest.raises(ValueError):
        parse_number(field)


@pytest.mark.parametrize(
    ("start", "end", "field", "value"),
    [
        (100, 108, "mode", 0o644),
        (108, 116, "uid", 0o1750),
        (124, 136, "size", 0),
        (136, 148, "mtime", 0o1234567),
    ],
)
def test_header_number_with_bytes_after_its_terminator_is_read(
    start: int, end: int, field: str, value: int
) -> None:
    """GNU tar and tarfile read a numeric field up to its NUL; the bytes after it are
    not part of the number, and a header holding them is no damage."""
    digits = f"{value:o}".encode()
    patch = _field(start, end, digits + b"\x00XYZ")
    parsed = parse_header_block(_block(patch=patch), 0)
    assert isinstance(parsed, HeaderBlock)
    assert getattr(parsed, field) == value


def test_checksum_field_with_bytes_after_its_terminator_is_read() -> None:
    """GNU tar reads the checksum field with the same rule as every other field."""

    def checksum(h: bytearray) -> None:
        h[148:156] = b" " * 8
        h[148:156] = f"{sum(h):06o}".encode() + b"\x00X"

    parsed = parse_header_block(_block(patch=checksum, checksum=False), 0)
    assert isinstance(parsed, HeaderBlock)


def test_v7_header_has_no_owner_names_or_device_numbers() -> None:
    """A v7 header ends at byte 257. GNU tar reads no uname, gname or device number
    from it, so bytes there are neither listed nor damage."""
    patch = _field(
        265,
        345,
        b"someuser\x00" + b"x" * 23 + b"grp\x00" + b"z" * 28 + b"junkjunkjunkjunk",
    )
    for typeflag in (b"0", b"3"):
        parsed = parse_header_block(
            _block(magic=b"", typeflag=typeflag, patch=patch), 0
        )
        assert isinstance(parsed, HeaderBlock)
        assert parsed.format is HeaderFormat.V7
        assert (parsed.uname, parsed.gname) == (b"", b"")
        assert (parsed.devmajor, parsed.devminor) == (None, None)


@pytest.mark.parametrize("typeflag", [b"0", b"5", b"6"])
def test_device_numbers_are_read_only_for_devices(typeflag: bytes) -> None:
    """GNU tar parses devmajor and devminor for a character or block device only; in
    any other ustar header the two fields are not read."""
    patch = _field(329, 345, b"junkjunkjunkjunk")
    parsed = parse_header_block(_block(typeflag=typeflag, patch=patch), 0)
    assert isinstance(parsed, HeaderBlock)
    assert (parsed.devmajor, parsed.devminor) == (None, None)


@pytest.mark.parametrize("typeflag", [b"3", b"4"])
def test_device_numbers_of_a_device(typeflag: bytes) -> None:
    good = _field(329, 345, _octal(5, 8) + _octal(7, 8))
    parsed = parse_header_block(_block(typeflag=typeflag, patch=good), 0)
    assert isinstance(parsed, HeaderBlock)
    assert (parsed.devmajor, parsed.devminor) == (5, 7)
    # A device number that is not a number does not reject the header: GNU tar
    # reports it and lists the device. The header names the fault and keeps neither.
    for bad, field in (
        (_octal(5, 8) + b"junkjunk", "devminor"),
        (b"junkjunk" + _octal(7, 8), "devmajor"),
    ):
        parsed = parse_header_block(
            _block(typeflag=typeflag, patch=_field(329, 345, bad)), 0
        )
        assert isinstance(parsed, HeaderBlock)
        assert (parsed.devmajor, parsed.devminor) == (None, None)
        assert parsed.device_number_fault is not None
        assert field in parsed.device_number_fault


# ------------------------------------------------------------------ header blocks


def test_zero_block() -> None:
    assert parse_header_block(bytes(BLOCKSIZE), 1024) == ZeroBlock(1024)


@pytest.mark.parametrize(
    ("block", "reason"),
    [
        (_block(checksum=False), "bad header checksum"),
        (
            _block(
                patch=lambda h: h.__setitem__(slice(148, 156), b"0001234\x00"),
                checksum=False,
            ),
            "bad header checksum",
        ),
        (
            _block(
                patch=lambda h: h.__setitem__(slice(124, 136), b"12z4\x00" + bytes(7))
            ),
            "the size field is not a number",
        ),
        (
            _block(patch=lambda h: h.__setitem__(slice(124, 136), b"\xff" * 12)),
            "negative size -1",
        ),
        (b"\xff" * BLOCKSIZE, "bad header checksum"),
    ],
)
def test_rejected_blocks(block: bytes, reason: str) -> None:
    parsed = parse_header_block(block, 0)
    assert parsed == RejectedBlock(0, reason)


def _sign_checksum(h: bytearray) -> None:
    """Write the checksum of ``h`` as the signed sum of its bytes, as old Sun tar did."""
    h[148:156] = b" " * 8
    total = sum(b - 256 if b >= 0x80 else b for b in h)
    h[148:156] = f"{total:06o}".encode() + b"\x00 "


def test_signed_checksum_is_accepted() -> None:
    """Old Sun tar summed the block as signed bytes; GNU tar accepts either sum."""
    name = b"\xe9t\xe9"  # bytes >= 0x80 make the two sums differ

    def signed(h: bytearray) -> None:
        h[0:3] = name
        _sign_checksum(h)

    parsed = parse_header_block(_block(patch=signed, checksum=False), 0)
    assert isinstance(parsed, HeaderBlock)
    assert parsed.name == name
    assert parsed.signed_checksum
    unsigned = parse_header_block(_block(name), 0)
    assert isinstance(unsigned, HeaderBlock)
    assert not unsigned.signed_checksum


@pytest.mark.parametrize("fill", [0x00, 0x01, 0x7F, 0x80, 0xFF])
def test_checksum_sum_is_exact_for_any_byte_values(fill: int) -> None:
    """The block sum behind the checksum check is exact even when every byte is at
    its largest, where a half block sums closest to the Adler-32 modulus it is
    computed with. Summing whole 512-byte blocks (``_SUM_PIECE = 512``) fails the
    0xFF case: 128 776 is past the modulus."""
    block = bytearray([fill]) * BLOCKSIZE
    block[148:156] = b" " * 8
    unsigned = sum(block)
    signed = sum(b - 256 if b >= 0x80 else b for b in block)
    assert checksum_matches(bytes(block), unsigned) == "unsigned"
    assert checksum_matches(bytes(block), unsigned + 1) is None
    assert checksum_matches(bytes(block), unsigned - 1) is None
    # Only a block with bytes over 0x7F has a signed sum of its own.
    if signed != unsigned:
        assert checksum_matches(bytes(block), signed) == "signed"
        assert checksum_matches(bytes(block), signed - 1) is None


def test_header_layouts() -> None:
    ustar = parse_header_block(_block(b"name", prefix=b"some/dir"), 0)
    assert isinstance(ustar, HeaderBlock)
    assert (ustar.format, ustar.name) == (HeaderFormat.USTAR, b"some/dir/name")
    # Old GNU has no prefix: its bytes 345.. hold atime, ctime and sparse slots.
    gnu = parse_header_block(
        _block(b"name", magic=b"ustar  \x00", prefix=b"00000000001"), 0
    )
    assert isinstance(gnu, HeaderBlock)
    assert (gnu.format, gnu.name) == (HeaderFormat.GNU, b"name")
    v7 = parse_header_block(_block(b"name", magic=b"", prefix=b"junk"), 0)
    assert isinstance(v7, HeaderBlock)
    assert (v7.format, v7.name) == (HeaderFormat.V7, b"name")


# ---------------------------------------------------------------------- PAX records


def test_pax_records_with_padding() -> None:
    data = _rec(b"path", b"abc") + _rec(b"a", b"\xff\xfe") + b"\x00" * 20
    records = parse_pax_records(data, binary_default=False)
    assert [(k, v.value, v.binary) for k, v in records.values.items()] == [
        (b"path", b"abc", False),
        (b"a", b"\xff\xfe", False),
    ]


def test_pax_repeated_key_keeps_its_last_value() -> None:
    data = _rec(b"a", b"1") + _rec(b"a", b"2") + _rec(b"b", b"3")
    records = parse_pax_records(data, binary_default=False).values
    assert {k: v.value for k, v in records.items()} == {b"a": b"2", b"b": b"3"}


def test_pax_keyword_is_charged_once_however_often_it_repeats() -> None:
    """A repeated keyword is not charged again: a PAX sparse 0.0 map repeats two
    keywords once per fragment, and its entries are weighed by the sparse-map rule."""
    fragments = b"".join(
        _rec(b"GNU.sparse.offset", b"%d" % (i * 1024))
        + _rec(b"GNU.sparse.numbytes", b"512")
        for i in range(500)
    )
    data = (
        _rec(b"path", b"abc")
        + fragments
        + b"".join(_rec(b"a", b"%d" % i) for i in range(500))
        + _rec(b"b", b"1")
    )
    charges: list[tuple[int, str]] = []
    parse_pax_records(
        data, binary_default=False, charge=lambda n, what: charges.append((n, what))
    )
    distinct = ["path", "GNU.sparse.offset", "GNU.sparse.numbytes", "a", "b"]
    assert charges == [(PAX_KEYWORD_BYTES, "a PAX keyword")] * len(distinct)


def test_pax_hdrcharset_binary_marks_the_block() -> None:
    data = _rec(b"hdrcharset", b"BINARY") + _rec(b"path", b"abc")
    records = parse_pax_records(data, binary_default=False).values
    assert all(v.binary for v in records.values())
    records = parse_pax_records(b"12 path=abc\n", binary_default=True).values
    assert records[b"path"].binary


@pytest.mark.parametrize(
    "data",
    [
        b"13 path=abc\n",  # length one past the record
        b"11 path=abc\n",  # length one short
        b"4 x=\n",  # shorter than any record
        b"x path=abc\n",
        b"12 pathabc\nX",  # no "="
        b"6 =ab\n",  # no key
        b"99 path=abc\n",  # runs past the data
    ],
)
def test_pax_records_refuse_bad_framing(data: bytes) -> None:
    with pytest.raises(CorruptionError):
        parse_pax_records(data, binary_default=False)


# ---------------------------------------------------------------------- sparse maps


def _never(nbytes: int, what: str) -> None:
    raise AssertionError("charged")


def _budget(limit: int) -> Callable[[int, str], None]:
    left = [limit]

    def charge(nbytes: int, what: str) -> None:
        if nbytes > left[0]:
            raise ResourceLimitError(f"{what} {nbytes} > {left[0]}")
        left[0] -= nbytes

    return charge


def test_sparse_0_1() -> None:
    sparse = sparse_map_0_1(b"0,5,100,3", "f", _budget(48))
    assert (list(sparse.offsets), list(sparse.lengths)) == ([0, 100], [5, 3])
    with pytest.raises(ResourceLimitError):
        sparse_map_0_1(b"0,5,100,3", "f", _budget(47))
    with pytest.raises(CorruptionError):
        sparse_map_0_1(b"0,5,100", "f", _budget(100))
    with pytest.raises(CorruptionError):
        sparse_map_0_1(b"0,5,-1,3", "f", _budget(100))


_PAST_ANY_FILE = str(2**63).encode()


def test_sparse_numbers_past_any_file_are_damage() -> None:
    largest = str(2**63 - 1).encode()
    assert list(sparse_map_0_1(b"0," + largest, "f", _budget(10**6)).lengths) == [
        2**63 - 1
    ]
    for value in (_PAST_ANY_FILE, b"9" * 20):
        with pytest.raises(CorruptionError, match=r"has \d+, past any file"):
            sparse_map_0_1(b"0," + value, "f", _budget(10**6))
        records = parse_pax_records(
            _rec(b"GNU.sparse.offset", value) + _rec(b"GNU.sparse.numbytes", b"0"),
            binary_default=False,
        )
        with pytest.raises(CorruptionError, match=r"has \d+, past any file"):
            sparse_map_0_0(
                records.sparse_offsets, records.sparse_numbytes, "f", _budget(10**6)
            )
        map_text = _data(b"1\n0\n" + value + b"\n")
        with pytest.raises(CorruptionError, match=r"has \d+, past any file"):
            read_sparse_map_1_0(_reader(map_text), BLOCKSIZE, "f", _budget(10**6))


def test_sparse_0_1_is_charged_before_it_is_parsed() -> None:
    """A map of 100 000 entries is refused from its comma count alone."""
    value = b",".join([b"1"] * 200_000)
    with pytest.raises(ResourceLimitError):
        sparse_map_0_1(value, "f", _budget(1024))


def test_sparse_0_0() -> None:
    records = parse_pax_records(
        _rec(b"GNU.sparse.offset", b"0")
        + _rec(b"GNU.sparse.numbytes", b"5")
        + _rec(b"GNU.sparse.offset", b"100")
        + _rec(b"GNU.sparse.numbytes", b"3"),
        binary_default=False,
    )
    offsets, lengths = records.sparse_offsets, records.sparse_numbytes
    sparse = sparse_map_0_0(offsets, lengths, "f", _budget(48))
    assert (list(sparse.offsets), list(sparse.lengths)) == ([0, 100], [5, 3])
    with pytest.raises(CorruptionError):
        sparse_map_0_0(offsets, lengths[:1], "f", _budget(48))


def test_sparse_0_0_holds_one_number_per_record() -> None:
    records = parse_pax_records(
        _rec(b"GNU.sparse.offset", b"1,2") + _rec(b"GNU.sparse.numbytes", b"3"),
        binary_default=False,
    )
    with pytest.raises(CorruptionError):
        sparse_map_0_0(
            records.sparse_offsets, records.sparse_numbytes, "f", _budget(10**6)
        )


def test_sparse_map_refuses_an_entry_too_large_to_store() -> None:
    with pytest.raises(CorruptionError):
        SparseMap.from_pairs([0, 2**63])


def _reader(data: bytes) -> Callable[[int], bytes]:
    return io.BytesIO(data).read


def test_sparse_1_0() -> None:
    map_text = _data(b"2\n0\n5\n100\n3\n")
    sparse, used = read_sparse_map_1_0(
        _reader(map_text + b"abcdexyz"), len(map_text) + 8, "f", _budget(48)
    )
    assert (list(sparse.offsets), list(sparse.lengths), used) == (
        [0, 100],
        [5, 3],
        BLOCKSIZE,
    )


def test_sparse_1_0_map_over_several_blocks() -> None:
    entries = 200
    text = (
        f"{entries}\n" + "".join(f"{i * 1000}\n7\n" for i in range(entries))
    ).encode()
    map_text = _data(text)
    assert len(map_text) > BLOCKSIZE
    sparse, used = read_sparse_map_1_0(
        _reader(map_text), len(map_text), "f", _budget(10**6)
    )
    assert len(sparse) == entries and used == len(map_text)


@pytest.mark.parametrize(
    ("data", "stored", "error"),
    [
        (_data(b"1\n" + b"9" * 21 + b"\n5\n"), BLOCKSIZE, CorruptionError),  # 21 digits
        (_data(b"1" * 600), 2 * BLOCKSIZE, CorruptionError),  # a number with no end
        (_data(b"2\n0\n5\n"), BLOCKSIZE, CorruptionError),  # map runs past the data
        (b"2\n0\n5\n", BLOCKSIZE, TruncatedError),  # archive ends inside the map
        (_data(b"1\nx\n5\n"), BLOCKSIZE, CorruptionError),
    ],
)
def test_sparse_1_0_refusals(data: bytes, stored: int, error: type[Exception]) -> None:
    with pytest.raises(error):
        read_sparse_map_1_0(_reader(data), stored, "f", _budget(10**6))


def test_sparse_1_0_is_charged_from_its_count() -> None:
    with pytest.raises(ResourceLimitError):
        read_sparse_map_1_0(_reader(_data(b"1000000\n")), BLOCKSIZE, "f", _budget(1024))


def _map(*pairs: int) -> SparseMap:
    return SparseMap.from_pairs(list(pairs))


@pytest.mark.parametrize(
    ("sparse", "size", "stored", "error"),
    [
        (_map(0, 5, 100, 3, 200, 0), 200, 8, None),
        (_map(), 0, 0, None),
        (
            _map(0, 5, 0, 0, 100, 3),
            200,
            8,
            None,
        ),  # an empty entry is never out of order
        (_map(0, -5), 200, 0, CorruptionError),
        (_map(190, 20), 200, 20, CorruptionError),  # past the logical size
        (_map(0, 5), 200, 6, CorruptionError),  # a stored byte nothing names
        (_map(0, 5), 200, 4, CorruptionError),  # claims more than is stored
        (_map(100, 3, 0, 5), 200, 8, UnsupportedFeatureError),  # out of order
        (_map(0, 5, 3, 5), 200, 10, UnsupportedFeatureError),  # overlapping
        (_map(100, 3, 0, 5), 200, 9, CorruptionError),  # damage outranks order
        (_map(0, 1), 2**63, 1, CorruptionError),
    ],
)
def test_validate_sparse_map(
    sparse: SparseMap, size: int, stored: int, error: type[Exception] | None
) -> None:
    result = validate_sparse_map(sparse, size, stored, "f")
    if error is None:
        assert result is None
    else:
        assert type(result) is error


# --------------------------------------------------------------------------- walker


def test_walk_plain_members_and_their_data() -> None:
    data = _tarfile_bytes(
        lambda t: (_add(t, "a", b"hello"), _add(t, "b", b"x" * 600)),
        format=tarfile.USTAR_FORMAT,
    )
    entries, end = _walk(data)
    assert [(e.name, e.size, e.stored_size) for e in entries] == [
        (b"a", 5, 5),
        (b"b", 600, 600),
    ]
    assert entries[0].data_offset == BLOCKSIZE
    assert data[entries[1].data_offset : entries[1].data_offset + 600] == b"x" * 600
    assert end.kind is TarEndKind.ZERO_BLOCK


@pytest.mark.parametrize("seekable", [True, False])
def test_walk_ends(seekable: bool) -> None:
    one = _block(b"a", size=3) + _data(b"abc")
    assert _walk(one + _END, seekable=seekable)[1] == TarEnd(
        TarEndKind.ZERO_BLOCK, 1024
    )
    assert _walk(one, seekable=seekable)[1] == TarEnd(TarEndKind.ABSENT, 1024)
    assert _walk(one + b"\x00" * 100, seekable=seekable)[1] == TarEnd(
        TarEndKind.SHORT, 1024, observed_bytes=100
    )
    end = _walk(one + b"\xff" * BLOCKSIZE, seekable=seekable)[1]
    assert (end.kind, end.offset) == (TarEndKind.REJECTED, 1024)


@pytest.mark.parametrize("seekable", [True, False])
def test_walk_truncated_inside_member_data(seekable: bool) -> None:
    data = _block(b"a", size=2000) + b"x" * 1500
    walker = TarWalker(io.BytesIO(data), seekable=seekable)
    assert isinstance(walker.next_entry(), TarEntry)
    with pytest.raises(TruncatedError):
        walker.next_entry()


def _long_name(name: bytes) -> bytes:
    return _block(b"././@LongLink", size=len(name) + 1, typeflag=b"L") + _data(
        name + b"\x00"
    )


_DANGLING = {
    "x": _pax({"path": "b"}),
    "L": _long_name(b"b"),
    "g": _pax({"comment": "c"}, typeflag=b"g"),
}


@pytest.mark.parametrize("seekable", [True, False])
@pytest.mark.parametrize("typeflag", list(_DANGLING))
def test_extended_header_before_the_end_marker_ends_the_walk(
    seekable: bool, typeflag: str
) -> None:
    """GNU tar 1.35 lists these archives cleanly. A chain with no member names the
    header it left unused, so the reader can report it; a global header starts no
    chain."""
    one = _block(b"a", size=3) + _data(b"abc")
    extended = _DANGLING[typeflag]
    entries, end = _walk(one + extended + _END, seekable=seekable)
    assert [e.name for e in entries] == [b"a"]
    assert (end.kind, end.offset) == (TarEndKind.ZERO_BLOCK, 1024 + len(extended))
    if typeflag == "g":
        assert end.reason == ""
    else:
        assert "extended header at offset 1024" in end.reason


@pytest.mark.parametrize("seekable", [True, False])
@pytest.mark.parametrize("typeflag", ["x", "L"])
def test_extended_header_followed_by_a_block_that_is_no_header_is_rejected(
    seekable: bool, typeflag: str
) -> None:
    one = _block(b"a", size=3) + _data(b"abc")
    extended = _DANGLING[typeflag]
    entries, end = _walk(one + extended + b"\xff" * BLOCKSIZE, seekable=seekable)
    assert [e.name for e in entries] == [b"a"]
    assert (end.kind, end.offset) == (TarEndKind.REJECTED, 1024 + len(extended))
    assert "extended header at offset 1024" in end.reason


@pytest.mark.parametrize("seekable", [True, False])
def test_extended_header_at_the_end_of_the_stream_is_truncation(
    seekable: bool,
) -> None:
    with pytest.raises(TruncatedError):
        _walk(_block(b"a") + _pax({"path": "b"}), seekable=seekable)


@pytest.mark.parametrize("typeflag", [b"x", b"g"])
def test_pax_records_that_do_not_parse_reject_the_header(typeflag: bytes) -> None:
    one = _block(b"a")
    bad = _block(b"PaxHeader", size=10, typeflag=typeflag) + _data(b"99 path=x\n")
    entries, end = _walk(one + bad + _block(b"b") + _END)
    assert [e.name for e in entries] == [b"a"]
    assert (end.kind, end.offset) == (TarEndKind.REJECTED, BLOCKSIZE)


@pytest.mark.parametrize("seekable", [True, False])
@pytest.mark.parametrize("member_first", [True, False])
def test_walk_truncated_inside_a_global_headers_padding(
    seekable: bool, member_first: bool
) -> None:
    """The records are whole and the padding after them is cut: a truncated archive
    in both modes, as a cut in a member's padding is. The whole area with nothing
    after it is an archive with no end marker."""
    raw = _block(b"a") if member_first else b""
    raw += _pax({"comment": "c"}, typeflag=b"g")
    for cut in (1, 100, BLOCKSIZE - 13):
        with pytest.raises(TruncatedError):
            _walk(raw[:-cut], seekable=seekable)
    _, end = _walk(raw, seekable=seekable)
    assert (end.kind, end.offset) == (TarEndKind.ABSENT, len(raw))


def test_walk_truncated_inside_an_extended_header() -> None:
    data = _block(b"PaxHeader", size=1000, typeflag=b"x") + b"20 path=x\n"
    with pytest.raises(TruncatedError):
        _walk(data)


def test_walk_refuses_an_offset_past_any_file() -> None:
    def huge(h: bytearray) -> None:
        h[124:136] = b"\x80" + (2**63 - 600).to_bytes(11, "big")

    data = _block(b"a", patch=huge) + _END
    walker = TarWalker(io.BytesIO(data), seekable=True)
    assert isinstance(walker.next_entry(), TarEntry)
    with pytest.raises(CorruptionError):
        walker.next_entry()


def test_pax_overrides_and_gnu_long_names() -> None:
    long = "d/" + "n" * 150
    data = _tarfile_bytes(lambda t: _add(t, long, b"x"), format=tarfile.GNU_FORMAT)
    (entry,), _ = _walk(data)
    assert (entry.name, entry.name_source) == (long.encode(), NameSource.GNU_LONG)
    data = _tarfile_bytes(
        lambda t: _add(t, long, b"x", uid=5, uname="me", pax_headers={"uid": "7"}),
        format=tarfile.PAX_FORMAT,
    )
    (entry,), _ = _walk(data)
    assert (entry.name, entry.name_source, entry.uid, entry.uname) == (
        long.encode(),
        NameSource.PAX,
        7,
        b"me",
    )


@pytest.mark.parametrize("pax_first", [True, False])
def test_pax_path_wins_over_a_gnu_long_name_in_either_order(pax_first: bool) -> None:
    """GNU tar applies the PAX records last, whichever header came first."""
    long_name = _block(b"././@LongLink", size=6, typeflag=b"L") + _data(b"gnu-n\x00")
    pax = _pax({"path": "pax-n"})
    chain = pax + long_name if pax_first else long_name + pax
    (entry,), _ = _walk(chain + _block(b"short") + _END)
    assert entry.name == b"pax-n"


def test_empty_pax_uname_clears_a_global() -> None:
    """GNU tar 1.35 stores an empty ``uname`` as it is: the member has no user name,
    neither the global one nor the header's."""
    data = (
        _pax({"uname": "global"}, typeflag=b"g")
        + _block(b"a")
        + _pax({"uname": ""})
        + _block(b"b")
        + _END
    )
    a, b = _walk(data)[0]
    assert a.uname_pax is not None and a.uname_pax.value == b"global"
    assert b.uname_pax is not None and b.uname_pax.value == b""


def test_global_records_are_shared_until_a_global_header_changes_them() -> None:
    data = (
        _pax({"comment": "one"}, typeflag=b"g")
        + _block(b"a")
        + _block(b"b")
        + _pax({"comment": "x"})
        + _block(b"c")
        + _pax({"comment": "two"}, typeflag=b"g")
        + _block(b"d")
        + _END
    )
    a, b, c, d = _walk(data)[0]
    assert a.pax is b.pax
    assert c.pax[b"comment"].value == b"x" and c.has_own_pax
    assert d.pax[b"comment"].value == b"two"
    assert a.pax[b"comment"].value == b"one"  # the old snapshot is unchanged


def test_a_later_global_header_with_an_empty_value_still_replaces() -> None:
    """The second header replaces the first: ``comment`` is its empty record, which
    is stored as GNU tar stores any string, not the first header's value."""
    data = (
        _pax({"comment": "one"}, typeflag=b"g")
        + _pax_body(_rec(b"comment", b"") + _rec(b"other", b"x"), typeflag=b"g")
        + _block(b"a")
        + _END
    )
    (entry,), _ = _walk(data)
    assert entry.pax[b"comment"].value == b""
    assert entry.pax[b"other"].value == b"x"


# How PAX records combine follows GNU tar 1.35, measured 2026-10-30 against crafted
# archives; tarfile and POSIX read several of these shapes differently, and each
# difference frames or names a member differently from GNU tar.


def _member(name: bytes, payload: bytes, **kwargs) -> bytes:
    return _block(name, size=len(payload), **kwargs) + _data(payload)


def test_a_global_header_replaces_the_earlier_global_records() -> None:
    """``[g size=1024][g mtime=5][hdr size 0][hidden][after]``: GNU tar lists
    ``hdr`` empty, then ``hidden``; merging the global headers (POSIX, tarfile) would
    read ``hidden`` as 1024 bytes of ``hdr``."""
    data = (
        _pax({"size": "1024"}, typeflag=b"g")
        + _pax({"mtime": "5"}, typeflag=b"g")
        + _block(b"hdr")
        + _member(b"hidden", b"S")
        + _member(b"after", b"Z")
        + _END
    )
    entries, end = _walk(data)
    assert [(e.name, e.stored_size) for e in entries] == [
        (b"hdr", 0),
        (b"hidden", 1),
        (b"after", 1),
    ]
    assert end.kind is TarEndKind.ZERO_BLOCK
    assert b"size" not in entries[0].pax


def test_each_chain_holds_the_global_records_in_force_where_it_starts() -> None:
    """``[a][g k=v][b][c][d]``: ``chain_records`` names the records in force where
    each member's chain starts. ``b``'s chain starts at the ``g`` header, so it holds
    the records from before it; ``c`` and ``d`` share one record object (kept while
    the walker's dictionaries are the same); a restored record is held again."""
    data = (
        _member(b"a", b"A")
        + _pax({"comment": "v"}, typeflag=b"g")
        + _member(b"b", b"B")
        + _member(b"c", b"C")
        + _member(b"d", b"D")
        + _member(b"e", b"E")
        + _END
    )
    walker = TarWalker(io.BytesIO(data), seekable=True)
    held = {}
    for name in (b"a", b"b", b"c", b"d"):
        entry = walker.next_entry()
        assert isinstance(entry, TarEntry) and entry.name == name
        held[name] = walker.chain_records
    assert held[b"a"].records == {} and held[b"b"].records == {}
    assert set(held[b"c"].records) == {b"comment"}
    assert held[b"d"] is held[b"c"]
    walker.globals = held[b"a"]
    entry = walker.next_entry()
    assert isinstance(entry, TarEntry) and entry.name == b"e"
    assert walker.chain_records.records is held[b"a"].records


def test_a_global_hdrcharset_outlives_a_later_global_header() -> None:
    data = (
        _pax({"hdrcharset": "BINARY"}, typeflag=b"g")
        + _pax({"comment": "c"}, typeflag=b"g")
        + _pax({"path": "p"})
        + _block(b"a")
        + _END
    )
    (entry,), _ = _walk(data)
    assert entry.name_binary


@pytest.mark.parametrize(
    ("typeflag", "expected"), [(b"x", b"second"), (b"g", b"first")]
)
def test_a_repeated_key_keeps_the_value_gnu_tar_applies(
    typeflag: bytes, expected: bytes
) -> None:
    """GNU tar applies a member's records in order and a global header's in reverse
    (it prepends them to a list), so the last wins in ``x`` and the first in ``g``."""
    data = (
        _pax([("path", "first"), ("path", "second")], typeflag=typeflag)
        + _block(b"hdr")
        + _END
    )
    (entry,), _ = _walk(data)
    assert entry.name == expected


def test_a_global_header_frames_by_its_first_size() -> None:
    data = (
        _pax([("size", "512"), ("size", "0")], typeflag=b"g")
        + _block(b"hdr")
        + _member(b"inner", b"I")[:BLOCKSIZE]
        + _END
    )
    (entry,), end = _walk(data)
    assert (entry.name, entry.stored_size) == (b"hdr", 512)
    assert end.kind is TarEndKind.ZERO_BLOCK


@pytest.mark.parametrize("typeflag", [b"x", b"g"])
def test_an_empty_size_record_is_damage(typeflag: bytes) -> None:
    """GNU tar reports ``size=`` as malformed ("invalid size=") and frames the member
    by the size in force before it; POSIX would delete the header's size too. The
    size frames the next header, so archivey refuses it, as it refuses ``size=abc``."""
    data = (
        _pax({"size": "1024"}, typeflag=b"g")
        + _pax({"size": ""}, typeflag=typeflag)
        + _block(b"hdr")
        + _END
    )
    entries, end = _walk(data)
    assert entries == []
    assert (end.kind, end.offset) == (TarEndKind.REJECTED, 2 * BLOCKSIZE)
    assert "empty size record" in end.reason


@pytest.mark.parametrize("key", ["path", "mtime", "uid", "gid"])
def test_an_empty_member_value_keeps_the_global_one(key: str) -> None:
    """GNU tar skips an empty ``path`` and reports an empty number as invalid: the
    global record stays in force. POSIX would fall back to the header field."""
    data = _pax({key: "7"}, typeflag=b"g") + _pax({key: ""}) + _block(b"hdr") + _END
    (entry,), _ = _walk(data)
    assert entry.pax[key.encode()].value == b"7"
    if key == "path":
        assert entry.name == b"7"


def test_an_empty_member_path_keeps_the_header_name() -> None:
    (entry,), _ = _walk(_pax({"path": ""}) + _block(b"hdr") + _END)
    assert (entry.name, entry.name_source) == (b"hdr", NameSource.HEADER)


def test_an_empty_path_does_not_undo_an_earlier_one_in_the_same_header() -> None:
    data = _pax([("path", "a"), ("path", "")]) + _block(b"hdr") + _END
    (entry,), _ = _walk(data)
    assert entry.name == b"a"


def test_an_empty_linkpath_clears_the_target() -> None:
    """GNU tar 1.35 lists ``lnk ->`` and creates nothing, over the global record,
    the GNU long link and the header's link name alike."""
    long_link = _block(b"././@LongLink", size=4, typeflag=b"K") + _data(b"tgt\x00")
    data = (
        _pax({"linkpath": "global"}, typeflag=b"g")
        + long_link
        + _pax({"linkpath": ""})
        + _block(b"lnk", typeflag=b"2", linkname=b"header")
        + _END
    )
    (entry,), _ = _walk(data)
    assert (entry.linkname, entry.linkname_source) == (b"", NameSource.PAX)


@pytest.mark.parametrize("typeflag", [b"1", b"2"])
@pytest.mark.parametrize("streaming", [False, True])
def test_an_empty_link_target_is_unavailable_not_fatal(
    typeflag: bytes, streaming: bool, tmp_path
) -> None:
    """An empty PAX linkpath (or header link name) leaves a symlink or hard link with
    no target: SYMLINK_TARGET_UNAVAILABLE at listing and LINK_TARGET_UNAVAILABLE at
    extraction, which goes on to the members after it. GNU tar 1.35 substitutes "."
    for an empty hard link target and fails that link alone."""
    for spelling in (
        _pax({"linkpath": ""}) + _block(b"lnk", typeflag=typeflag, linkname=b"t"),
        _block(b"lnk", typeflag=typeflag, linkname=b""),
    ):
        data = _member(b"t", b"T") + spelling + _member(b"after", b"A") + _END
        with open_archive(
            io.BytesIO(data), format=ArchiveFormat.TAR, streaming=streaming
        ) as ar:
            members = {m.name: m for m, _ in ar.stream_members()}
            counts = ar.diagnostics.counts
            assert counts[DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE] == 1
        assert members["lnk"].link_target is None
        assert members["lnk"].link_target_unrecorded
        dest = tmp_path / f"{typeflag.decode()}-{len(spelling)}-{streaming}"
        with open_archive(io.BytesIO(data), format=ArchiveFormat.TAR) as ar:
            statuses = {r.member.name: r.status for r in ar.extract_all(dest)}
        assert statuses == {
            "t": ExtractionStatus.EXTRACTED,
            "lnk": ExtractionStatus.LINK_TARGET_UNAVAILABLE,
            "after": ExtractionStatus.EXTRACTED,
        }


def test_only_the_last_x_header_of_a_member_applies() -> None:
    """GNU tar 1.35 keeps the last x header and drops the earlier ones: merging them
    would let a dropped size frame ``hidden`` as the member's data."""
    data = (
        _pax({"size": "1024"})
        + _pax({"mtime": "5"})
        + _block(b"hdr")
        + _member(b"hidden", b"H")
        + _member(b"after", b"A")
        + _END
    )
    entries, _ = _walk(data)
    assert [(e.name, e.size) for e in entries] == [
        (b"hdr", 0),
        (b"hidden", 1),
        (b"after", 1),
    ]
    data = _pax({"path": "p1"}) + _pax({"uname": "u"}) + _block(b"hdr") + _END
    (entry,), _ = _walk(data)
    assert entry.name == b"hdr"
    assert entry.uname_pax is not None and entry.uname_pax.value == b"u"


def test_a_global_header_between_does_not_drop_the_member_x_header() -> None:
    data = (
        _pax({"path": "p1"})
        + _pax({"comment": "c"}, typeflag=b"g")
        + _block(b"hdr")
        + _END
    )
    (entry,), _ = _walk(data)
    assert entry.name == b"p1"


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        # The global path stays when the member's own one is empty after the cut.
        (_rec(b"path", b"\x00abc"), b"glob"),
        # In one header, a later path empty after the cut leaves the earlier one.
        (_rec(b"path", b"p1") + _rec(b"path", b"\x00evil"), b"p1"),
    ],
)
def test_a_path_empty_after_the_nul_cut_leaves_the_value_in_force(
    records: bytes, expected: bytes
) -> None:
    data = (
        _pax({"path": "glob"}, typeflag=b"g")
        + _pax_body(records)
        + _block(b"hdr")
        + _END
    )
    (entry,), _ = _walk(data)
    assert entry.name == expected


@pytest.mark.parametrize(
    ("typeflag", "records", "binary"),
    [
        # x: the last hdrcharset decides, as the last value of any key does.
        (b"x", [b"ISO-IR 10646 2000 UTF-8", b"BINARY"], True),
        # g: the first, as the first value of any key does.
        (b"g", [b"BINARY", b"ISO-IR 10646 2000 UTF-8"], True),
        (b"g", [b"ISO-IR 10646 2000 UTF-8", b"BINARY"], False),
    ],
)
def test_hdrcharset_follows_its_header_s_rule(
    typeflag: bytes, records: list[bytes], binary: bool
) -> None:
    body = b"".join(_rec(b"hdrcharset", r) for r in records) + _rec(b"path", b"n")
    parsed = parse_pax_records(body, binary_default=False, first_wins=typeflag == b"g")
    assert parsed.values[b"path"].binary is binary
    assert (parsed.values[b"hdrcharset"].value == b"BINARY") is binary


@pytest.mark.parametrize(
    ("value", "expected"),
    [(b"a\x00b", b"a"), (b"\x00abc", b"hdr")],
)
def test_a_pax_path_ends_at_its_first_nul(value: bytes, expected: bytes) -> None:
    """GNU tar reads the value as a C string, as it reads an ``L`` payload; a value
    that is empty after the cut is skipped like an empty one."""
    data = _pax_body(_rec(b"path", value)) + _block(b"hdr") + _END
    (entry,), _ = _walk(data)
    assert entry.name == expected


def test_pax_link_and_owner_names_end_at_their_first_nul() -> None:
    records = (
        _rec(b"linkpath", b"t\x00evil")
        + _rec(b"uname", b"u\x00x")
        + _rec(b"gname", b"g\x00x")
    )
    data = _pax_body(records) + _block(b"lnk", typeflag=b"2", linkname=b"h") + _END
    (entry,), _ = _walk(data)
    assert entry.linkname == b"t"
    assert entry.uname_pax is not None and entry.uname_pax.value == b"u"
    assert entry.gname_pax is not None and entry.gname_pax.value == b"g"


# Shapes from the parser-differential classes Astral's tar-codec write-up names
# (2026-10), where the walker already reads as GNU tar 1.35 does.


@pytest.mark.parametrize(("typeflag", "field"), [(b"L", "name"), (b"K", "linkname")])
def test_a_repeated_gnu_long_header_keeps_the_last(typeflag: bytes, field: str) -> None:
    """GNU tar lists the second; tarfile lists the first."""

    def long(text: bytes) -> bytes:
        return _block(b"././@LongLink", size=len(text) + 1, typeflag=typeflag) + _data(
            text + b"\x00"
        )

    data = (
        long(b"first")
        + long(b"second")
        + _block(b"hdr", typeflag=b"2", linkname=b"tgt")
        + _END
    )
    (entry,), _ = _walk(data)
    assert getattr(entry, field) == b"second"


def test_a_pax_value_may_hold_a_newline() -> None:
    """The length prefix frames a record, not the newline: splitting on newlines
    would read ``b`` as a record and fail, or worse."""
    (entry,), _ = _walk(_pax({"path": "a\nb"}) + _block(b"hdr") + _END)
    assert entry.name == b"a\nb"


@pytest.mark.parametrize("value", [" 3", "3 ", "+3", "1_0", "\u0663", "0x3", "-3"])
def test_a_pax_size_python_would_parse_is_not_a_number(value: str) -> None:
    """Python's ``int()`` accepts blanks, a sign, underscores and non-ASCII digits;
    GNU tar reports each of these as an invalid size, and archivey refuses them."""
    data = _pax({"size": value}) + _block(b"hdr") + _data(b"abc") + _END
    with pytest.raises(CorruptionError, match="not a number"):
        _walk(data)


def test_a_32_byte_owner_name_with_no_nul_is_read_whole() -> None:
    def owners(h: bytearray) -> None:
        h[265:297] = b"u" * 32
        h[297:329] = b"g" * 32

    (entry,), _ = _walk(_block(b"hdr", patch=owners) + _END)
    assert (entry.uname, entry.gname) == (b"u" * 32, b"g" * 32)


@pytest.mark.parametrize("typeflag", [b"5", b"2", b"6"])
@pytest.mark.parametrize("header_type", [b"x", b"g"])
def test_a_pax_size_frames_a_type_with_no_data_area(
    typeflag: bytes, header_type: bytes
) -> None:
    """GNU tar 1.35 skips a PAX size's bytes after a directory, a link or a FIFO,
    from a member's own record or a global one, though it skips nothing for the
    same header's own size field."""
    hidden = _block(b"hidden", size=1) + _data(b"S")
    data = (
        _pax({"size": str(len(hidden))}, typeflag=header_type)
        + _block(b"m", typeflag=typeflag, linkname=b"t")
        + hidden
        + _END
    )
    (entry,), end = _walk(data)
    # The end-of-archive marker, right after the bytes the PAX size spans.
    assert (end.kind, end.offset) == (
        TarEndKind.ZERO_BLOCK,
        3 * BLOCKSIZE + len(hidden),
    )
    if typeflag == b"2":
        assert (entry.link_data, entry.stored_size) == (LinkData.FRAMED, 0)
    else:
        assert entry.stored_size == len(hidden)


def test_global_hdrcharset_binary_applies_to_later_members() -> None:
    data = (
        _pax({"hdrcharset": "BINARY"}, typeflag=b"g")
        + _pax({"path": "p"})
        + _block(b"a")
        + _END
    )
    (entry,), _ = _walk(data)
    assert (entry.name, entry.name_binary) == (b"p", True)


def test_a_link_name_is_kept_only_on_a_link() -> None:
    long_link = _block(b"././@LongLink", size=4, typeflag=b"K") + _data(b"tgt\x00")
    data = (
        long_link
        + _block(b"file", linkname=b"stale")
        + long_link
        + _block(b"sym", typeflag=b"2")
        + _END
    )
    file, sym = _walk(data)[0]
    assert file.linkname is None
    assert (sym.linkname, sym.linkname_source) == (b"tgt", NameSource.GNU_LONG)


def test_old_style_directory_data_is_skipped() -> None:
    """An AREGTYPE (NUL) entry named "d/" is a directory; GNU tar skips its declared
    data, so a header inside that data is not listed."""
    smuggled = _block(b"smuggled", size=0)
    data = (
        _block(b"d/", size=BLOCKSIZE, typeflag=b"\x00")
        + smuggled
        + _block(b"after")
        + _END
    )
    entries, end = _walk(data)
    assert [(e.name, e.old_style_directory) for e in entries] == [
        (b"d/", True),
        (b"after", False),
    ]
    assert end.kind is TarEndKind.ZERO_BLOCK


def test_old_style_directory_uses_the_final_name() -> None:
    long_name = _block(b"././@LongLink", size=9, typeflag=b"L") + _data(b"longdir/\x00")
    data = (
        long_name
        + _block(b"x", size=BLOCKSIZE, typeflag=b"\x00")
        + _block(b"smuggled")
        + _block(b"after")
        + _END
    )
    entries, _ = _walk(data)
    assert [e.name for e in entries] == [b"longdir/", b"after"]


@pytest.mark.parametrize("typeflag", [b"1", b"2", b"3", b"4", b"5", b"6"])
def test_types_without_a_data_area(typeflag: bytes) -> None:
    """A link, device, FIFO or directory announces no data with its size field:
    ``tarfile`` and GNU tar read the next block as a header."""
    data = _block(b"n", size=5, typeflag=typeflag) + _block(b"next") + _END
    entries, _ = _walk(data)
    assert [e.name for e in entries] == [b"n", b"next"]
    assert entries[0].stored_size == 0


def test_unknown_types_have_their_data_skipped() -> None:
    data = (
        _block(b"vol", size=5, typeflag=b"V") + _data(b"xxxxx") + _block(b"next") + _END
    )
    assert [e.name for e in _walk(data)[0]] == [b"vol", b"next"]


def test_extended_header_chain_shares_one_budget() -> None:
    """Four 300 KB PAX headers ahead of one member exceed a 1 MiB cap together."""
    chunk = "a" * 300_000
    data = b"".join(_pax({f"k{i}": chunk}) for i in range(4)) + _block(b"m") + _END
    with pytest.raises(ResourceLimitError, match="max_metadata_bytes=1048576"):
        _walk(data, budget=(1 << 20, 1 << 20))
    entries, _ = _walk(data, budget=(1 << 22, 1 << 22))
    assert len(entries) == 1


def test_extended_header_is_charged_before_it_is_read() -> None:
    """A header declaring 8 GiB over a few bytes of archive is refused, not read."""
    data = _block(b"PaxHeader", size=8 << 30, typeflag=b"x") + b"20 path=x\n"
    with pytest.raises(ResourceLimitError):
        _walk(data, budget=(1 << 20, 1 << 20))


def test_old_gnu_sparse_with_extension_blocks() -> None:
    chunks = [(i * 1024, 512) for i in range(30)]
    realsize = 30 * 1024

    def header(h: bytearray) -> None:
        for i, (offset, length) in enumerate(chunks[:4]):
            h[386 + 24 * i : 398 + 24 * i] = _octal(offset, 12)
            h[398 + 24 * i : 410 + 24 * i] = _octal(length, 12)
        h[482] = 1
        h[483:495] = _octal(realsize, 12)

    extension = bytearray(BLOCKSIZE)
    for i, (offset, length) in enumerate(chunks[4:25]):
        extension[24 * i : 24 * i + 12] = _octal(offset, 12)
        extension[24 * i + 12 : 24 * i + 24] = _octal(length, 12)
    extension[504] = 1
    last = bytearray(BLOCKSIZE)
    for i, (offset, length) in enumerate(chunks[25:]):
        last[24 * i : 24 * i + 12] = _octal(offset, 12)
        last[24 * i + 12 : 24 * i + 24] = _octal(length, 12)
    stored = 30 * 512
    data = (
        _block(b"sp", size=stored, typeflag=b"S", magic=b"ustar  \x00", patch=header)
        + bytes(extension)
        + bytes(last)
        + b"d" * stored
        + _block(b"after")
        + _END
    )
    (entry, after), _ = _walk(data)
    assert entry.sparse_format is SparseFormat.OLD_GNU
    assert entry.sparse is not None
    assert list(zip(entry.sparse.offsets, entry.sparse.lengths, strict=True)) == chunks
    assert (entry.size, entry.stored_size, entry.data_offset) == (
        realsize,
        stored,
        3 * BLOCKSIZE,
    )
    assert (
        validate_sparse_map(entry.sparse, entry.size, entry.stored_size, "sp") is None
    )
    assert after.name == b"after"
    with pytest.raises(ResourceLimitError):
        _walk(data, budget=(10 * 24, 10 * 24))


@pytest.mark.parametrize("in_extension", [False, True])
@pytest.mark.parametrize("seekable", [True, False])
def test_old_gnu_sparse_map_that_ended_reads_no_extension_block(
    in_extension: bool, seekable: bool
) -> None:
    """An empty slot ends the map, in the header or in an extension block. GNU tar
    1.35 then reads no extension block, whatever the ``isextended`` byte says, so
    the member's data starts there and the next member's header follows it."""

    def slots(target: bytearray, start: int, chunks: list[tuple[int, int]]) -> None:
        for i, (offset, length) in enumerate(chunks):
            at = start + 24 * i
            target[at : at + 12] = _octal(offset, 12)
            target[at + 12 : at + 24] = _octal(length, 12)

    chunks = [(i * 1024, 512) for i in range(6 if in_extension else 2)]

    def header(h: bytearray) -> None:
        slots(h, 386, chunks[:4])
        h[482] = 1
        h[483:495] = _octal(6 * 1024, 12)

    extension = bytearray(BLOCKSIZE)
    slots(extension, 0, chunks[4:])
    extension[504] = 1
    stored = len(chunks) * 512
    data = (
        _block(b"s", size=stored, typeflag=b"S", magic=b"ustar  \x00", patch=header)
        + (bytes(extension) if in_extension else b"")
        + b"d" * stored
        + _block(b"next", magic=b"ustar  \x00")
        + _END
    )
    entries, end = _walk(data, seekable=seekable)
    assert [entry.name for entry in entries] == [b"s", b"next"]
    sparse = entries[0].sparse
    assert sparse is not None
    assert list(zip(sparse.offsets, sparse.lengths, strict=True)) == chunks
    assert entries[0].data_offset == BLOCKSIZE * (2 if in_extension else 1)
    assert end.kind is TarEndKind.ZERO_BLOCK


def test_old_gnu_extension_block_with_a_bad_number_rejects_the_header() -> None:
    """tarfile rejects the whole header on a bad extension-block number; so does the
    walk, so the reader classifies it like any rejected block."""

    def header(h: bytearray) -> None:
        # All four slots: only a full map goes on in an extension block.
        for at in range(386, 482, 24):
            h[at : at + 12] = _octal(0, 12)
            h[at + 12 : at + 24] = _octal(5, 12)
        h[482] = 1
        h[483:495] = _octal(10, 12)

    extension = bytearray(BLOCKSIZE)
    extension[0:12] = b"zz" + bytes(10)  # an offset that is not a number
    extension[12:24] = _octal(5, 12)
    data = (
        _block(b"a")
        + _block(b"sp", size=5, typeflag=b"S", magic=b"ustar  \x00", patch=header)
        + bytes(extension)
        + _data(b"ddddd")
        + _END
    )
    entries, end = _walk(data)
    assert [e.name for e in entries] == [b"a"]
    assert (end.kind, end.offset) == (TarEndKind.REJECTED, BLOCKSIZE)
    assert "extension block" in end.reason


def _base_256(value: int) -> bytes:
    return b"\x80" + value.to_bytes(11, "big")


def test_old_gnu_header_slot_past_any_file_rejects_the_block() -> None:
    def header(h: bytearray) -> None:
        h[386:398] = _base_256(2**70)
        h[398:410] = _octal(5, 12)
        h[483:495] = _octal(10, 12)

    block = _block(b"sp", size=5, typeflag=b"S", magic=b"ustar  \x00", patch=header)
    parsed = parse_header_block(block, 0)
    assert isinstance(parsed, RejectedBlock)


def test_old_gnu_header_slot_below_any_offset_rejects_the_block() -> None:
    def header(h: bytearray) -> None:
        h[386:398] = b"\xff" + (-(2**70) % 2**88).to_bytes(11, "big")
        h[398:410] = _octal(5, 12)
        h[483:495] = _octal(10, 12)

    block = _block(b"sp", size=5, typeflag=b"S", magic=b"ustar  \x00", patch=header)
    parsed = parse_header_block(block, 0)
    assert isinstance(parsed, RejectedBlock)


@pytest.mark.parametrize(
    "realsize",
    [b"\xff" * 12, _base_256(2**63), _base_256(2**80)],
    ids=["-1", "2**63", "2**80"],
)
def test_old_gnu_realsize_out_of_range_rejects_the_block(realsize: bytes) -> None:
    """The realsize is the member's listed size. GNU tar 1.35 refuses one outside
    off_t ("Archive value -1 is out of off_t range"); a negative one with an empty
    map would otherwise read as an empty file with no error."""

    def header(h: bytearray) -> None:
        h[483:495] = realsize

    block = _block(b"sp", typeflag=b"S", magic=b"ustar  \x00", patch=header)
    parsed = parse_header_block(block, 0)
    assert isinstance(parsed, RejectedBlock)
    assert "real size" in parsed.reason


def test_negative_sparse_size_is_damage() -> None:
    error = validate_sparse_map(SparseMap.from_pairs([]), -1, 0, "'sp'")
    assert isinstance(error, CorruptionError)


def test_old_gnu_negative_slot_that_fits_reaches_validation() -> None:
    def header(h: bytearray) -> None:
        h[386:398] = b"\xff" * 12  # -1 in base-256
        h[398:410] = _octal(5, 12)
        h[483:495] = _octal(10, 12)

    data = _block(b"sp", size=5, typeflag=b"S", magic=b"ustar  \x00", patch=header)
    (entry,), _ = _walk(data + _data(b"abcde") + _END)
    assert entry.sparse is not None
    error = validate_sparse_map(entry.sparse, entry.size, entry.stored_size, "'sp'")
    assert isinstance(error, CorruptionError)
    assert "negative entry" in str(error)


def test_old_gnu_extension_slot_past_any_file_rejects_the_header() -> None:
    def header(h: bytearray) -> None:
        # All four slots: only a full map goes on in an extension block.
        for at in range(386, 482, 24):
            h[at : at + 12] = _octal(0, 12)
            h[at + 12 : at + 24] = _octal(5, 12)
        h[482] = 1
        h[483:495] = _octal(10, 12)

    extension = bytearray(BLOCKSIZE)
    extension[0:12] = _base_256(2**70)
    extension[12:24] = _octal(5, 12)
    data = (
        _block(b"sp", size=5, typeflag=b"S", magic=b"ustar  \x00", patch=header)
        + bytes(extension)
        + _data(b"ddddd")
        + _END
    )
    entries, end = _walk(data)
    assert entries == []
    assert end.kind is TarEndKind.REJECTED


def test_pax_sparse_1_0_member() -> None:
    map_text = _data(b"1\n10\n3\n")
    records = {
        "GNU.sparse.major": "1",
        "GNU.sparse.minor": "0",
        "GNU.sparse.name": "real",
        "GNU.sparse.realsize": "20",
    }
    data = (
        _pax(records)
        + _block(b"GNUSparseFile.1/real", size=len(map_text) + 3)
        + map_text
        + _data(b"abc")
        + _END
    )
    (entry,), _ = _walk(data)
    assert (entry.name, entry.sparse_format, entry.size) == (
        b"real",
        SparseFormat.PAX_1_0,
        20,
    )
    # The map is read during the walk; the stored bytes are the chunks after it.
    assert entry.sparse is not None
    assert list(zip(entry.sparse.offsets, entry.sparse.lengths, strict=True)) == [
        (10, 3)
    ]
    assert (entry.data_offset, entry.stored_size) == (4 * BLOCKSIZE, 3)
    assert entry.data_end == 5 * BLOCKSIZE


def test_pax_sparse_1_0_bad_map_fails_the_walk() -> None:
    """A 1.0 map that does not parse fails the listing, as tarfile's does."""
    records = {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}
    bad = _data(b"x\n")
    data = _pax(records) + _block(b"s", size=len(bad)) + bad + _END
    for seekable in (True, False):
        with pytest.raises(CorruptionError):
            _walk(data, seekable=seekable)


def test_pax_sparse_1_0_map_is_charged_during_the_walk() -> None:
    records = {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}
    big = _data(b"1000000\n")
    data = _pax(records) + _block(b"s", size=len(big)) + big + _END
    with pytest.raises(ResourceLimitError):
        _walk(data, budget=(4096, 4096))


def _pax_1_0_member(
    major: str, minor: str, extra: dict[str, str] | None = None
) -> bytes:
    map_text = _data(b"1\n10\n3\n")
    records = {
        "GNU.sparse.major": major,
        "GNU.sparse.minor": minor,
        "GNU.sparse.name": "real",
        "GNU.sparse.realsize": "20",
        **(extra or {}),
    }
    return (
        _pax(records)
        + _block(b"GNUSparseFile.1/real", size=len(map_text) + 3)
        + map_text
        + _data(b"abc")
        + _END
    )


@pytest.mark.parametrize(("major", "minor"), [("1", "1"), ("2", "0"), ("9", "9")])
def test_pax_sparse_later_versions_read_as_1_0(major: str, minor: str) -> None:
    """GNU tar 1.35 reads any major version of 1 or more with its 1.0 reader."""
    (entry,), _ = _walk(_pax_1_0_member(major, minor))
    assert (entry.sparse_format, entry.size, entry.stored_size) == (
        SparseFormat.PAX_1_0,
        20,
        3,
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"GNU.sparse.size": "20"},
        {"GNU.sparse.map": "10,3"},
        {"GNU.sparse.offset": "10", "GNU.sparse.numbytes": "3"},
    ],
    ids=["0.0-size", "0.1-map", "0.0-map"],
)
def test_pax_sparse_major_chooses_1_0_over_0_x_records(extra: dict[str, str]) -> None:
    """The major version chooses the encoding, not which records are present: GNU
    tar 1.35 reads a member with major 1 as 1.0 whatever 0.x records it carries."""
    (entry,), _ = _walk(_pax_1_0_member("1", "0", extra))
    assert (entry.sparse_format, entry.size, entry.stored_size) == (
        SparseFormat.PAX_1_0,
        20,
        3,
    )
    assert entry.sparse is not None
    assert list(zip(entry.sparse.offsets, entry.sparse.lengths, strict=True)) == [
        (10, 3)
    ]


def test_pax_sparse_major_of_many_digits_reads_as_1_0() -> None:
    """A major past Python's int() digit limit is still a version of 1 or more."""
    (entry,), _ = _walk(_pax_1_0_member("0" * 5000 + "1", "0"))
    assert entry.sparse_format is SparseFormat.PAX_1_0


@pytest.mark.parametrize("major", ["0", "x", ""])
def test_pax_sparse_version_with_no_map_is_damage(major: str) -> None:
    """GNU tar refuses these, the empty value included. Serving the member as a
    plain file would hand the map blocks out as its content."""
    with pytest.raises(CorruptionError):
        _walk(_pax_1_0_member(major, "0"))


def _pax_1_0_member_with_records(records: dict[str, str], offset: int = 10) -> bytes:
    map_text = _data(b"1\n%d\n3\n" % offset)
    return (
        _pax({"GNU.sparse.name": "real", **records})
        + _block(b"GNUSparseFile.1/real", size=len(map_text) + 3)
        + map_text
        + _data(b"abc")
        + _END
    )


def test_pax_sparse_realsize_without_a_major_is_damage() -> None:
    """A realsize declares a 1.0 member's logical size; with no major the map
    cannot be read, and GNU tar fails on the member."""
    with pytest.raises(CorruptionError):
        _walk(_pax_1_0_member_with_records({"GNU.sparse.realsize": "20"}))


def test_pax_sparse_1_0_without_a_realsize_ends_at_its_greatest_chunk_end() -> None:
    """GNU tar 1.35 extracts such a member up to its greatest chunk end (13 bytes
    here); it lists the stored size, map blocks included."""
    data = _pax_1_0_member_with_records(
        {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}
    )
    (entry,), _ = _walk(data)
    assert (entry.sparse_format, entry.size, entry.stored_size) == (
        SparseFormat.PAX_1_0,
        13,
        3,
    )
    with open_archive(io.BytesIO(data)) as reader:
        (member,) = reader.members()
        assert reader.read(member) == bytes(10) + b"abc"


def test_pax_sparse_1_0_with_a_realsize_of_zero_is_damage() -> None:
    """An explicit realsize of 0 is kept: the chunk ends past it, and GNU tar 1.35
    fails the member too."""
    data = _pax_1_0_member("1", "0", {"GNU.sparse.realsize": "0"})
    (entry,), _ = _walk(data)
    assert entry.size == 0
    with (
        pytest.raises(CorruptionError, match="past the member's size of 0"),
        open_archive(io.BytesIO(data)) as reader,
    ):
        (member,) = reader.members()
        reader.read(member)


def test_pax_sparse_1_0_with_an_empty_realsize_is_damage() -> None:
    """GNU tar 1.35 ("invalid GNU.sparse.realsize=") and tarfile both refuse it."""
    data = _pax_1_0_member_with_records(
        {"GNU.sparse.major": "1", "GNU.sparse.minor": "0", "GNU.sparse.realsize": ""}
    )
    with pytest.raises(CorruptionError, match="realsize"):
        _walk(data)


def test_pax_sparse_1_0_without_a_realsize_may_end_at_its_stored_size() -> None:
    """A chunk may end exactly at the stored size (515: one map block and 3 bytes)."""
    data = _pax_1_0_member_with_records(
        {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}, offset=512
    )
    (entry,), _ = _walk(data)
    assert entry.size == 515


@pytest.mark.parametrize("offset", [513, 1_000_000])
def test_pax_sparse_1_0_without_a_realsize_past_its_stored_size_is_damage(
    offset: int,
) -> None:
    """GNU tar 1.35 calls the member malformed once a chunk ends past the stored
    size, for listing and extraction alike."""
    data = _pax_1_0_member_with_records(
        {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}, offset=offset
    )
    with pytest.raises(CorruptionError, match="stored size"):
        _walk(data)


def _sparse_typeflag_member(magic: bytes, slots: bytes | None = None) -> bytes:
    def header(h: bytearray) -> None:
        h[345:348] = b"pre"  # the ustar prefix; old GNU puts atime here
        h[386:398] = _octal(0, 12)
        h[398:410] = _octal(3, 12)
        h[483:495] = _octal(10, 12)
        if slots is not None:
            h[386:495] = slots

    return (
        _block(b"name", size=3, typeflag=b"S", magic=magic, patch=header)
        + _data(b"abc")
        + _END
    )


@pytest.mark.parametrize(
    ("magic", "name"),
    [(b"ustar\x0000", b"pre/name"), (b"\x00" * 8, b"name")],
    ids=["ustar", "v7"],
)
def test_sparse_typeflag_outside_old_gnu_is_a_plain_file(
    magic: bytes, name: bytes
) -> None:
    """Old GNU sparse slots exist only in an old GNU header. GNU tar 1.35 reads an
    "S" under ustar or v7 magic as a regular file of its stored size, joining a
    ustar prefix."""
    (entry,), _ = _walk(_sparse_typeflag_member(magic))
    assert (entry.name, entry.size, entry.sparse_format) == (name, 3, None)


@pytest.mark.parametrize(
    "slots",
    [b"\xff" * 109, bytes(96) + b"\x01" + bytes(12)],
    ids=["unreadable-slots", "isextended"],
)
def test_sparse_typeflag_under_ustar_ignores_bad_slots(slots: bytes) -> None:
    """Under ustar magic bytes 386..494 are not slots, so neither pattern touches the
    member, as GNU tar 1.35 reads it. In an old GNU header the 0xff slots stop the
    walk, and the isextended byte makes a different member (size 0, sparse)."""
    (entry,), _ = _walk(_sparse_typeflag_member(b"ustar\x0000", slots))
    assert (entry.name, entry.size, entry.sparse_format) == (b"pre/name", 3, None)


def test_sparse_typeflag_in_old_gnu_reads_the_slots() -> None:
    (entry,), _ = _walk(_sparse_typeflag_member(b"ustar  \x00"))
    assert (entry.name, entry.size, entry.sparse_format) == (
        b"name",
        10,
        SparseFormat.OLD_GNU,
    )


_LONG_NUMBER = "1" * 5000  # past CPython's 4300-digit int() limit


@pytest.mark.parametrize("key", ["size", "GNU.sparse.size", "GNU.sparse.major"])
def test_pax_number_past_any_file_is_damage(key: str) -> None:
    """A PAX number of thousands of digits is CorruptionError, not the builtin
    ValueError that ``int()`` raises past ``sys.int_max_str_digits``. GNU tar
    reports it out of range."""
    records = {key: _LONG_NUMBER}
    if key == "GNU.sparse.size":
        records["GNU.sparse.map"] = "0,0"
    data = _pax(records) + _block(b"a") + _END
    with pytest.raises(CorruptionError):
        _walk(data)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (b"\xff\xfe12abcd", r"'\xff\xfe12abcd'"),
        (b"junk\x00\x00", r"'junk\x00\x00'"),
        (b"\x81junkju\x00", r"'\x81junkju\x00'"),
        (b"1" * 41, "'" + "1" * 40 + "...'"),
        (b"\xff" * 41, "'" + r"\xff" * 40 + "...'"),
        ("abc", "'abc'"),
        ("9" * 41, "'" + "9" * 40 + "...'"),
    ],
)
def test_shown_value_escapes_each_byte_once(value: bytes | str, expected: str) -> None:
    """One escape per byte, whatever the byte is, and the cut marked inside the
    quotes: a reader can tell the archive's bytes from the escape and a cut value
    from a whole one."""
    assert shown_value(value) == expected


def test_long_sparse_major_is_cut_in_the_message() -> None:
    data = _pax({"GNU.sparse.major": "0" * 5000}) + _block(b"a") + _END
    with pytest.raises(CorruptionError, match=r"major version '0{40}\.\.\.' and no"):
        _walk(data)


def test_pax_size_past_max_offset_is_damage() -> None:
    """A 20-digit PAX size is a number ``_pax_decimal`` reads; past 2**63 - 1 it is
    no file's size, and the message quotes the value with the cut inside the
    quotes."""
    with pytest.raises(CorruptionError, match=f"PAX size '{2**63}' .* past any file"):
        _walk(_pax({"size": str(2**63)}) + _block(b"a") + _END)
    with pytest.raises(CorruptionError, match=r"'1{40}\.\.\.'"):
        _walk(_pax({"size": _LONG_NUMBER}) + _block(b"a") + _END)


@pytest.mark.parametrize("key", ["uid", "gid"])
@pytest.mark.parametrize(
    "value", [_LONG_NUMBER, "9" * 21, "9" * 20, str(2**32)], ids=lambda v: v[:12]
)
def test_pax_id_out_of_range_keeps_the_header_value(key: str, value: str) -> None:
    """Past 2**32 - 1, uid_t's range, GNU tar 1.35 reports the id ("out of range
    0..4294967295") and keeps the header's, as for an id that is not a number."""
    (entry,), _ = _walk(_pax({key: value}) + _block(b"a") + _END)
    assert (entry.uid, entry.gid) == (1000, 1000)


@pytest.mark.parametrize("key", ["uid", "gid"])
def test_largest_pax_id_is_read(key: str) -> None:
    (entry,), _ = _walk(_pax({key: str(2**32 - 1)}) + _block(b"a") + _END)
    assert getattr(entry, key) == 2**32 - 1


def test_pax_numbers_may_have_leading_zeros() -> None:
    """GNU tar reads PAX numbers with strtoumax: leading zeros do not count."""
    zeros = "0" * 30
    data = (
        _pax({"size": zeros + "3", "uid": zeros + "7"}) + _block(b"a") + _data(b"abc")
    )
    (entry,), _ = _walk(data + _END)
    assert (entry.stored_size, entry.uid) == (3, 7)


def test_pax_sparse_minor_alone_reads_as_a_plain_member() -> None:
    """GNU tar lists a member with only a minor record as a plain file, exit 0."""
    (entry,), _ = _walk(_pax_1_0_member_with_records({"GNU.sparse.minor": "0"}))
    assert (entry.sparse_format, entry.sparse) == (None, None)


@pytest.mark.parametrize(
    "records",
    [
        {"GNU.sparse.realsize": "20"},
        {"GNU.sparse.size": "20"},
        {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"},
        {"GNU.sparse.map": "0,3"},
    ],
)
def test_global_sparse_records_make_no_member_sparse(records: dict[str, str]) -> None:
    """A map describes one member's data area, so a global sparse record leaves the
    plain members after it plain, and the walk goes on. GNU tar 1.35 lists both."""
    data = (
        _pax(records, typeflag=b"g")
        + _block(b"a", size=3)
        + _data(b"abc")
        + _block(b"b", size=3)
        + _data(b"xyz")
        + _END
    )
    entries, _ = _walk(data)
    assert [(e.name, e.sparse_format, e.stored_size) for e in entries] == [
        (b"a", None, 3),
        (b"b", None, 3),
    ]


def _pax_0_x_member(records: dict[str, str]) -> bytes:
    """A PAX 0.0 or 0.1 member whose 20-byte file holds ``abc`` at offset 10."""
    return (
        _pax({"GNU.sparse.name": "real", **records})
        + _block(b"GNUSparseFile.1/real", size=3)
        + _data(b"abc")
        + _END
    )


_PAX_0_0 = {
    "GNU.sparse.size": "20",
    "GNU.sparse.numblocks": "1",
    "GNU.sparse.offset": "10",
    "GNU.sparse.numbytes": "3",
}
_PAX_0_1 = {
    "GNU.sparse.size": "20",
    "GNU.sparse.numblocks": "1",
    "GNU.sparse.map": "10,3",
}


@pytest.mark.parametrize(
    ("records", "sparse_format"),
    [(_PAX_0_0, SparseFormat.PAX_0_0), (_PAX_0_1, SparseFormat.PAX_0_1)],
    ids=["0.0", "0.1"],
)
def test_pax_sparse_0_x_is_detected(
    records: dict[str, str], sparse_format: SparseFormat
) -> None:
    (entry,), _ = _walk(_pax_0_x_member(records))
    assert (entry.name, entry.sparse_format, entry.size, entry.stored_size) == (
        b"real",
        sparse_format,
        20,
        3,
    )
    assert entry.sparse is not None
    assert (list(entry.sparse.offsets), list(entry.sparse.lengths)) == ([10], [3])


def test_pax_sparse_0_1_empty_map_is_damage() -> None:
    """An empty map record is damage, as GNU tar reports it; read as a plain file,
    the member would serve its compacted data as the content."""
    with pytest.raises(CorruptionError):
        _walk(_pax_0_x_member({**_PAX_0_1, "GNU.sparse.map": ""}))


@pytest.mark.parametrize(
    "records",
    [
        {**_PAX_0_0, "GNU.sparse.size": ""},
        {k: v for k, v in _PAX_0_0.items() if k != "GNU.sparse.size"},
    ],
    ids=["size-empty", "size-absent"],
)
def test_pax_sparse_0_0_without_a_size_is_refused(records: dict[str, str]) -> None:
    """The offset records make the member sparse, so it is never read as a plain
    file; the map then ends past the logical size of 0, which is damage."""
    (entry,), _ = _walk(_pax_0_x_member(records))
    assert (entry.sparse_format, entry.size) == (SparseFormat.PAX_0_0, 0)
    assert entry.sparse is not None
    error = validate_sparse_map(entry.sparse, entry.size, entry.stored_size, "'real'")
    assert isinstance(error, CorruptionError)


def test_sparse_records_on_a_type_without_data_make_no_sparse_member() -> None:
    records = {
        "GNU.sparse.major": "1",
        "GNU.sparse.minor": "0",
        "GNU.sparse.name": "real",
        "GNU.sparse.realsize": "20",
    }
    (entry,), _ = _walk(_pax(records) + _block(b"d", typeflag=b"5") + _END)
    assert (entry.name, entry.sparse_format, entry.sparse) == (b"real", None, None)


@pytest.mark.parametrize("seekable", [True, False])
def test_the_walk_stays_failed_after_an_error(seekable: bool) -> None:
    records = {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}
    bad = _data(b"x\n")
    data = _block(b"a") + _pax(records) + _block(b"s", size=len(bad)) + bad + _END
    walker = TarWalker(io.BytesIO(data), seekable=seekable)
    assert isinstance(walker.next_entry(), TarEntry)
    for _ in range(2):
        with pytest.raises(CorruptionError):
            walker.next_entry()


def test_bad_pax_size_is_damage() -> None:
    with pytest.raises(CorruptionError):
        _walk(_pax({"size": "12x"}) + _block(b"a") + _END)


def test_forward_only_data_stream() -> None:
    data = _tarfile_bytes(lambda t: (_add(t, "a", b"hello"), _add(t, "b", b"world")))
    walker = TarWalker(io.BytesIO(data), seekable=False)
    a = walker.next_entry()
    assert isinstance(a, TarEntry)
    stream = walker.open_data(a.span())
    assert stream.read(2) == b"he"
    b = walker.next_entry()  # reads through the rest of "a"
    assert isinstance(b, TarEntry)
    with pytest.raises(ValueError):
        stream.read()
    assert walker.open_data(b.span()).read() == b"world"


def test_numeric_field_split_matches_the_field_table() -> None:
    # parse_header_block cuts the numeric fields with one struct unpack; it must cut
    # the same bytes as the NUMBER_FIELDS table the error message reads.
    from archivey.internal.backends.tar import fields as tar_fields

    block = bytes(i % 251 for i in range(BLOCKSIZE))
    assert tar_fields.split_numbers(block) == tuple(
        block[start:end] for _, start, end in tar_fields.NUMBER_FIELDS
    )


@pytest.mark.parametrize(
    ("field", "start", "end"),
    [
        ("mode", 100, 108),
        ("uid", 108, 116),
        ("gid", 116, 124),
        ("size", 124, 136),
        ("mtime", 136, 148),
    ],
)
def test_each_bad_numeric_field_is_named(field: str, start: int, end: int) -> None:
    def spoil(h: bytearray) -> None:
        h[start:end] = b"9" + bytes(end - start - 1)  # 9 is not an octal digit

    parsed = parse_header_block(_block(patch=spoil), 0)
    assert isinstance(parsed, RejectedBlock)
    assert parsed.reason == f"the {field} field is not a number"


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        (bytes(12), None),
        (b" " * 12, None),
        (b"\x00" + b" " * 10 + b"\x00", None),
        (b"00000000000\x00", 0),
        (b"          0\x00", 0),
        (b"\t" * 12, None),
        # The number ends at the NUL or blank: what follows is not read.
        (b" \x00t" + bytes(9), None),
        (b" \x00\t" + bytes(9), None),
        (b"\x00 \x00" + b"7" * 9, None),
        (b"0\x00t" + bytes(9), 0),
        (b"\x00\t0" + bytes(9), 0),
        (b"\x80" + bytes(11), 0),
    ],
)
def test_a_mtime_field_with_no_digit_is_none(
    field: bytes, expected: int | None
) -> None:
    """A field no digit is read from means "no time"; an octal zero is the epoch."""
    parsed = parse_header_block(_block(patch=_field(136, 148, field)), 0)
    assert isinstance(parsed, HeaderBlock)
    assert parsed.mtime == expected


def test_number_cache_is_bounded_and_agrees_with_the_parse() -> None:
    from archivey.internal.backends.tar import fields as tar_fields

    cache = tar_fields.cached_number
    cache.cache_clear()
    maxsize = cache.cache_info().maxsize
    assert maxsize is not None
    for i in range(maxsize * 2):
        mtime = 1_600_000_000 + i
        block = _block(
            patch=lambda h, t=mtime: h.__setitem__(slice(136, 148), _octal(t, 12))
        )
        parsed = parse_header_block(block, 0)
        assert isinstance(parsed, HeaderBlock)
        assert parsed.mtime == mtime
    assert cache.cache_info().currsize <= maxsize


# ---------------------------------------------------------------------------
# Header shapes no known writer produces: read as GNU tar does, and reported
# ---------------------------------------------------------------------------


def _long(typeflag: bytes, text: bytes) -> bytes:
    return _block(b"././@LongLink", size=len(text) + 1, typeflag=typeflag) + _data(
        text + b"\x00"
    )


def _file(name: bytes = b"f", **kwargs) -> bytes:
    return _block(name, size=1, **kwargs) + _data(b"x")


def _signed_sum(h: bytearray) -> None:
    """A block patch: a uname byte over 0x7F, and the checksum as the signed sum."""
    h[265:268] = b"\xe9" * 3
    _sign_checksum(h)


def _symlink(name: bytes = b"s") -> bytes:
    return _block(name, typeflag=b"2", linkname=b"hdr")


_AMBIGUOUS = {
    "L and x path": (
        _long(b"L", b"gnu") + _pax({"path": "pax"}) + _file(),
        "pax",
        ("both_families", "path"),
    ),
    "K and x linkpath": (
        _long(b"K", b"gnu") + _pax({"linkpath": "pax"}) + _symlink(),
        "s",
        ("both_families", "linkpath"),
    ),
    "two L": (
        _long(b"L", b"first") + _long(b"L", b"second") + _file(),
        "second",
        ("repeated", "path"),
    ),
    "two K": (
        _long(b"K", b"first") + _long(b"K", b"second") + _symlink(),
        "s",
        ("repeated", "linkpath"),
    ),
    "path twice in one x": (
        _pax_body(_rec(b"path", b"first") + _rec(b"path", b"second")) + _file(),
        "second",
        ("repeated", "path"),
    ),
    "two x": (
        _pax({"path": "first"}) + _pax({"uname": "u"}) + _file(),
        "f",
        ("repeated", "x"),
    ),
    "uname twice in one g": (
        _pax_body(_rec(b"uname", b"a") + _rec(b"uname", b"b"), typeflag=b"g") + _file(),
        "f",
        ("repeated", "uname"),
    ),
    "path in g": (
        _pax({"path": "global"}, typeflag=b"g") + _file(),
        "global",
        ("global_member_field", "path"),
    ),
    "size in g": (
        _pax({"size": "1"}, typeflag=b"g") + _file(),
        "f",
        ("global_member_field", "size"),
    ),
    "NUL in x path": (
        _pax_body(_rec(b"path", b"cut\x00rest")) + _file(),
        "cut",
        ("nul_in_value", "path"),
    ),
    "L and GNU.sparse.name": (
        _long(b"L", b"gnu") + _pax({"GNU.sparse.name": "real"}) + _file(),
        "real",
        ("both_families", "path"),
    ),
    "g replaced by g": (
        _pax({"mtime": "100"}, typeflag=b"g")
        + _pax({"uname": "bob"}, typeflag=b"g")
        + _file(),
        "f",
        ("global_replaced", "mtime"),
    ),
    "NUL in x uname": (
        _pax_body(_rec(b"uname", b"u\x00v")) + _file(),
        "f",
        ("nul_in_value", "uname"),
    ),
    # tar-minefield N23: the x header carries no name, so nothing overrides the L.
    "L then x": (
        _long(b"L", b"gnu") + _pax({"mtime": "5"}) + _file(b"hdr"),
        "gnu",
        ("mixed_chain", "x"),
    ),
    # tar-minefield F10: the x size frames the member, not the L header, as GNU tar
    # reads it; the block after is the member's data.
    "x size then L": (
        _pax({"size": "1"}) + _long(b"L", b"gnu") + _block(b"hdr") + _data(b"x"),
        "gnu",
        ("mixed_chain", "x"),
    ),
    "K then x": (
        _long(b"K", b"gnu") + _pax({"uname": "u"}) + _symlink(),
        "s",
        ("mixed_chain", "x"),
    ),
    # tar-minefield F19.
    "g between x and member": (
        _pax({"path": "pax"}) + _pax({"comment": "c"}, typeflag=b"g") + _file(),
        "pax",
        ("global_in_chain", "g"),
    ),
    "g between L and member": (
        _long(b"L", b"gnu") + _pax({"comment": "c"}, typeflag=b"g") + _file(),
        "gnu",
        ("global_in_chain", "g"),
    ),
    # tar-minefield N22: GNU tar keeps the header name.
    "empty x path": (
        _pax_body(_rec(b"path", b"")) + _file(b"hdr"),
        "hdr",
        ("empty_value", "path"),
    ),
    # Empty only after the NUL cut: the record is not empty, so no empty_value.
    "x path empty after the NUL cut": (
        _pax_body(_rec(b"path", b"\x00rest")) + _file(b"hdr"),
        "hdr",
        ("nul_in_value", "path"),
    ),
    "empty x mtime": (
        _pax_body(_rec(b"mtime", b"")) + _file(),
        "f",
        ("empty_value", "mtime"),
    ),
    # tar-minefield F26: 0777 is 777 bytes, as GNU tar reads it.
    "x size with a leading zero": (
        # 010 is 10 bytes, where octal would read 8.
        _pax({"size": "010"}) + _block(b"f") + _data(b"0123456789"),
        "f",
        ("leading_zero", "size"),
    ),
    "sparse realsize with a leading zero": (
        _pax_1_0_member("1", "0", {"GNU.sparse.realsize": "020"})[: -len(_END)],
        "real",
        ("leading_zero", "GNU.sparse.realsize"),
    ),
    # tar-minefield F12: 0 to GNU tar, 512 to a reader that skips the blank.
    "digits after the blank that ends the size": (
        _block(patch=_field(124, 136, b"0000000 1000")),
        "f",
        ("field_tail", "size"),
    ),
    # A letter that also spells a C escape ("t", "n", "v", "f", "r") is a tail too.
    "a letter after the NUL that ends the size": (
        _block(patch=_field(124, 136, b"0000000\x00t\x00\x00\x00")),
        "f",
        ("field_tail", "size"),
    ),
    # tar-minefield N14.
    "bytes after the NUL that ends the name": (
        _block(patch=_field(0, 100, b"a\x00b")),
        "a",
        ("field_tail", "name"),
    ),
    "bytes after the NUL that ends the link name": (
        _block(b"s", typeflag=b"2", patch=_field(157, 257, b"t\x00u")),
        "s",
        ("field_tail", "linkname"),
    ),
    # tar-minefield F06.
    "a checksum that matches only signed": (
        _block(size=1, patch=_signed_sum, checksum=False) + _data(b"x"),
        "f",
        ("signed_checksum", "chksum"),
    ),
    # tar-minefield F11.
    "a ustar version other than 00": (
        _file(magic=b"ustar\x0001"),
        "f",
        ("magic_version", "version"),
    ),
    # tar-minefield F13: a reader that splits on lines reads path=evil.
    "a newline in a PAX path": (
        _pax_body(_rec(b"path", b"good\n1 path=evil")) + _file(),
        "good\n1 path=evil",
        ("newline_in_value", "path"),
    ),
    # tar-minefield F28: a reader that splits on lines reads size=512.
    "a newline in a PAX comment": (
        _pax_body(_rec(b"comment", b"x\n12 size=512")) + _file(),
        "f",
        ("newline_in_value", "comment"),
    ),
    # The same record one byte earlier, in the keyword: still size=512 to a reader
    # that splits on lines.
    "a newline in a PAX keyword": (
        _pax_body(b"17 k\n12 size=512\n") + _file(),
        "f",
        ("newline_in_value", "k\n12 size"),
    ),
    # A reader that cuts the keyword at its NUL reads path=evil.
    "a NUL in a PAX keyword": (
        _pax_body(_rec(b"path\x00junk", b"evil")) + _file(),
        "f",
        ("nul_in_value", "path\x00junk"),
    ),
    # A blank is a byte of a name, so it is a tail after the NUL.
    "a blank after the NUL that ends the name": (
        _block(patch=_field(0, 100, b"a\x00 ")),
        "a",
        ("field_tail", "name"),
    ),
    # rattler leaves the end of "././@LongLink" behind a short name. Anything else is
    # a tail: another text, that text one byte off, more bytes after it, the POSIX
    # magic, which rattler does not write.
    "another text where rattler leaves its placeholder": (
        _block(patch=_field(0, 100, b"bin/yt\x00ngLinK"), magic=b"ustar  \x00"),
        "bin/yt",
        ("field_tail", "name"),
    ),
    "rattler's placeholder one byte off": (
        _block(patch=_field(0, 100, b"bin/yt\x00gLink"), magic=b"ustar  \x00"),
        "bin/yt",
        ("field_tail", "name"),
    ),
    "bytes after rattler's placeholder": (
        _block(patch=_field(0, 100, b"bin/yt\x00ngLink\x00x"), magic=b"ustar  \x00"),
        "bin/yt",
        ("field_tail", "name"),
    ),
    "rattler's placeholder under the POSIX magic": (
        _block(patch=_field(0, 100, b"bin/yt\x00ngLink")),
        "bin/yt",
        ("field_tail", "name"),
    ),
    # It writes no empty name either. An empty name lists as ".".
    "rattler's placeholder behind an empty name": (
        _block(patch=_field(0, 100, b"\x00/./@LongLink"), magic=b"ustar  \x00"),
        ".",
        ("field_tail", "name"),
    ),
    # A reader that takes the whole field lists "dir\x00junk/a".
    "bytes after the NUL that ends the prefix": (
        _block(b"a", prefix=b"dir\x00junk"),
        "dir/a",
        ("field_tail", "prefix"),
    ),
    # star's two times are digits: anything else in their place is a tail.
    "bytes that are not times at the end of the prefix": (
        _block(b"a", prefix=b"dir", patch=_field(476, 500, b"14501125510\x00junk")),
        "dir/a",
        ("field_tail", "prefix"),
    ),
    "times at the end of the prefix, and a tail before them": (
        _block(
            b"a", prefix=b"dir\x00junk", patch=_field(476, 500, b"14501125510\x00" * 2)
        ),
        "dir/a",
        ("field_tail", "prefix"),
    ),
    # A reader that skips the blank reads 512 bytes, the member header among them,
    # as the long name.
    "digits after the blank that ends an L header's size": (
        _block(b"././@LongLink", typeflag=b"L", patch=_field(124, 136, b"0000005 1000"))
        + _data(b"long\x00")
        + _file(),
        "long",
        ("field_tail", "L size"),
    ),
    "digits after the blank that ends an x header's size": (
        _block(
            b"PaxHeader",
            typeflag=b"x",
            patch=_field(124, 136, b"%07o 1000" % len(_rec(b"path", b"pax"))),
        )
        + _data(_rec(b"path", b"pax"))
        + _file(),
        "pax",
        ("field_tail", "x size"),
    ),
}


# A fragment of each shape's message, so a test pins the branch each one takes.
_AMBIGUITY_WORDS = {
    "both_families": "a PAX record overrides",
    "repeated": "set more than once",
    "global_member_field": "a global PAX header setting",
    "nul_in_value": "NUL byte",
    "mixed_chain": "both a GNU long name",
    "global_in_chain": "between an extended header and the member",
    "empty_value": "an empty PAX",
    "leading_zero": "with a leading zero",
    "field_tail": "bytes after the NUL or blank",
    "size_on_no_data": "a size on a directory or link header",
    "signed_checksum": "the signed sum",
    "magic_version": "a version other than 00 or NULs",
    "newline_in_value": "a newline",
    "global_replaced": "that drops the",
}


def test_every_ambiguity_has_its_words() -> None:
    assert set(_AMBIGUITY_WORDS) == {a.value for a in Ambiguity}


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("prefix", [b"", b"dir", b"d" * 130])
@pytest.mark.parametrize(
    "times",
    [
        b"14501125510\x00" * 2,  # node-tar, as npm packed babel-types 7.0.12
        b"14501125510 " * 2,  # star
        b"\x00" * 12 + b"14501125510\x00",  # the change time alone
        b"14501125510\x00" + b"\x00" * 12,  # the access time alone
    ],
    ids=["npm", "star", "ctime", "atime"],
)
def test_times_at_the_end_of_the_prefix_are_not_ambiguous(
    times: bytes, prefix: bytes, streaming: bool
) -> None:
    """star and npm store the access and change times in the last 24 bytes of the
    prefix field. Every reader ends the prefix at its NUL, so nothing is reported."""
    data = _block(b"a", prefix=prefix, patch=_field(476, 500, times)) + _END
    with open_archive(
        io.BytesIO(data), format=ArchiveFormat.TAR, streaming=streaming
    ) as ar:
        names = [m.name for m, _ in ar.stream_members()]
        assert not ar.diagnostics.counts
    assert names == [(prefix + b"/a" if prefix else b"a").decode()]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("name", [b"a", b"bin/yt", b"bin/memray", b"elevenbytes"])
def test_the_placeholder_rattler_leaves_after_a_short_name_is_not_ambiguous(
    name: bytes, streaming: bool
) -> None:
    """rattler, which builds conda packages, puts "././@LongLink" in the name field and
    then writes the real name and a NUL over its start. Every reader ends the name at
    that NUL, so nothing is reported."""
    field = name + b"\x00" + b"././@LongLink"[len(name) + 1 :]
    data = _block(patch=_field(0, 100, field), magic=b"ustar  \x00") + _END
    with open_archive(
        io.BytesIO(data), format=ArchiveFormat.TAR, streaming=streaming
    ) as ar:
        names = [m.name for m, _ in ar.stream_members()]
        assert not ar.diagnostics.counts
    assert names == [name.decode()]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("data", "name", "expected"), list(_AMBIGUOUS.values()), ids=list(_AMBIGUOUS)
)
def test_a_header_shape_no_writer_produces_is_reported(
    data: bytes, name: str, expected: tuple[str, str], streaming: bool
) -> None:
    """Each shape lists as GNU tar 1.35 lists it, and MEMBER_HEADER_AMBIGUOUS says
    which shape and field, once, on the member."""
    data += _END
    with open_archive(
        io.BytesIO(data), format=ArchiveFormat.TAR, streaming=streaming
    ) as ar:
        members = [m for m, _ in ar.stream_members()]
        assert ar.diagnostics.counts[DiagnosticCode.MEMBER_HEADER_AMBIGUOUS] == 1
    (member,) = members
    assert member.name == name
    (found,) = [
        d
        for d in member.diagnostics
        if d.code is DiagnosticCode.MEMBER_HEADER_AMBIGUOUS
    ]
    assert isinstance(found.context, HeaderAmbiguityContext)
    assert (found.context.ambiguity, found.context.field) == expected
    assert found.context.member_name == name
    assert _AMBIGUITY_WORDS[expected[0]] in found.message


def test_a_long_name_a_global_path_overrides_is_reported() -> None:
    """The global path names ``m2`` too, over its L header; tarfile lists the L."""
    data = (
        _pax({"path": "glob"}, typeflag=b"g")
        + _file(b"m1")
        + _long(b"L", b"long-m2")
        + _file(b"m2")
        + _END
    )
    with open_archive(io.BytesIO(data), format=ArchiveFormat.TAR) as ar:
        found = [
            [
                (d.context.ambiguity, d.context.field)
                for d in m.diagnostics
                if isinstance(d.context, HeaderAmbiguityContext)
            ]
            for m in ar.members()
        ]
    assert found == [
        [("global_member_field", "path")],
        [("both_families", "path")],
    ]


@pytest.mark.parametrize(
    "data",
    [
        # The PAX path is empty after the NUL cut: the L name stands, as in tarfile.
        _long(b"L", b"gnu") + _pax_body(_rec(b"path", b"\x00x")) + _file(),
        # A linkpath on a regular file overrides nothing.
        _long(b"K", b"gnu") + _pax({"linkpath": "pax"}) + _file(),
    ],
    ids=["path cut to empty", "linkpath on a file"],
)
def test_a_pax_value_that_overrides_nothing_is_not_both_families(data: bytes) -> None:
    with open_archive(io.BytesIO(data + _END), format=ArchiveFormat.TAR) as ar:
        (member,) = ar.members()
        shapes = [
            d.context.ambiguity
            for d in member.diagnostics
            if isinstance(d.context, HeaderAmbiguityContext)
        ]
    assert "both_families" not in shapes


def test_a_global_header_keeps_the_first_repeated_sparse_key() -> None:
    """The sparse map keys are not reported as repeated, but a global header still
    keeps their first value, as it does every key's."""
    body = _rec(b"GNU.sparse.offset", b"111") + _rec(b"GNU.sparse.offset", b"222")
    records = parse_pax_records(body, binary_default=False, first_wins=True)
    assert records.values[b"GNU.sparse.offset"].value == b"111"
    assert not records.repeated


def test_a_global_shape_is_reported_on_the_next_member_only() -> None:
    data = (
        _pax_body(_rec(b"uname", b"a") + _rec(b"uname", b"b"), typeflag=b"g")
        + _file(b"first")
        + _file(b"second")
        + _END
    )
    with open_archive(io.BytesIO(data), format=ArchiveFormat.TAR) as ar:
        reported = {m.name: [d.code for d in m.diagnostics] for m in ar.members()}
    assert reported == {
        "first": [DiagnosticCode.MEMBER_HEADER_AMBIGUOUS],
        "second": [],
    }


def _shapes(data: bytes) -> dict[str, list[tuple[str, str]]]:
    with open_archive(io.BytesIO(data + _END), format=ArchiveFormat.TAR) as ar:
        return {
            m.name: [
                (d.context.ambiguity, d.context.field)
                for d in m.diagnostics
                if isinstance(d.context, HeaderAmbiguityContext)
            ]
            for m in ar.members()
        }


@pytest.mark.parametrize(
    ("data", "names"),
    [
        # tar-minefield F33: GNU tar lists d/ and d/smuggled.
        (
            _block(b"d/", typeflag=b"5", size=512) + _file(b"d/smuggled"),
            ["d/", "d/smuggled"],
        ),
        # tar-minefield F34.
        (
            _file(b"a")
            + _block(b"h", typeflag=b"1", size=512, linkname=b"a")
            + _file(b"smuggled"),
            ["a", "h", "smuggled"],
        ),
        (
            _block(b"s", typeflag=b"2", size=512, linkname=b"t") + _file(b"smuggled"),
            ["s", "smuggled"],
        ),
    ],
    ids=["directory", "hard link", "symlink"],
)
def test_a_size_that_names_no_data_is_reported(data: bytes, names: list[str]) -> None:
    """GNU tar reads the header after it next, as the walk does; a reader that skips
    the size would read that header as data."""
    shapes = _shapes(data)
    assert list(shapes) == names
    assert shapes[names[-2]] == [("size_on_no_data", "size")]
    assert shapes[names[-1]] == []


@pytest.mark.parametrize(
    "data",
    [
        # A PAX size gives the directory a data area: MEMBER_DATA_IGNORED.
        _pax({"size": "1"}) + _block(b"d/", typeflag=b"5") + _data(b"x"),
        # The link's blocks are data, skipped: MEMBER_DATA_IGNORED.
        _block(b"s", typeflag=b"2", size=1, linkname=b"t") + _data(b"x"),
        # The name a GNU long name overrode is not used, so its tail is not either.
        _long(b"L", b"long") + _block(patch=_field(0, 100, b"a\x00b")),
        # The PAX size frames the member, not the header's size field.
        _pax({"size": "3"})
        + _block(patch=_field(124, 136, b"0000000 1000"))
        + _data(b"abc"),
        # The GNU magic joins no prefix: those bytes hold other fields.
        _block(b"a", magic=b"ustar  \x00", prefix=b"dir\x00junk"),
    ],
    ids=[
        "PAX size on a directory",
        "link data skipped",
        "overridden name",
        "overridden size",
        "GNU magic",
    ],
)
def test_a_field_the_member_does_not_use_is_not_reported(data: bytes) -> None:
    (shapes,) = _shapes(data).values()
    assert not {s for s, _ in shapes} & {"size_on_no_data", "field_tail"}


def test_strict_refuses_an_ambiguous_header() -> None:
    data = _long(b"L", b"gnu") + _pax({"path": "pax"}) + _file() + _END
    with (
        open_archive(
            io.BytesIO(data),
            format=ArchiveFormat.TAR,
            config=ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT),
        ) as ar,
        pytest.raises(DiagnosticRaisedError),
    ):
        ar.members()


def _ordinary_archives() -> dict[str, bytes]:
    long = "d/" + "n" * 150
    archives = {}
    for label, fmt in (("gnu", tarfile.GNU_FORMAT), ("pax", tarfile.PAX_FORMAT)):

        def build(t: tarfile.TarFile) -> None:
            _add(t, long, b"data")
            info = tarfile.TarInfo("link")
            info.type = tarfile.SYMTYPE
            info.linkname = long
            info.uname = "ü" * 40
            t.addfile(info)

        archives[label] = _tarfile_bytes(build, format=fmt)
    # A PAX sparse 0.0 map repeats its offset and numbytes keys by design.
    archives["sparse 0.0"] = (
        _pax_body(
            _rec(b"GNU.sparse.size", b"8")
            + _rec(b"GNU.sparse.numblocks", b"2")
            + _rec(b"GNU.sparse.offset", b"0")
            + _rec(b"GNU.sparse.numbytes", b"1")
            + _rec(b"GNU.sparse.offset", b"4")
            + _rec(b"GNU.sparse.numbytes", b"1")
        )
        + _block(b"sp", size=2)
        + _data(b"ab")
        + _END
    )
    archives["global comment, then mtime in x"] = (
        _pax({"comment": "c"}, typeflag=b"g") + _pax({"mtime": "1.5"}) + _file() + _END
    )
    archives["global header with an empty value"] = (
        _pax({"uname": "u"}, typeflag=b"g")
        + _file(b"m1")
        + _pax_body(_rec(b"uname", b"u") + _rec(b"comment", b""), typeflag=b"g")
        + _file(b"m2")
        + _END
    )
    archives["x size 0"] = _pax({"size": "0"}) + _block(b"empty") + _END
    # Extended attributes and ACLs hold lines and arbitrary bytes.
    archives["newline in an xattr"] = (
        _pax_body(
            _rec(b"SCHILY.xattr.user.k", b"a\nb")
            + _rec(b"SCHILY.acl.access", b"user::rw-\ngroup::r--")
        )
        + _file()
        + _END
    )
    archives["ustar version NULs"] = _file(magic=b"ustar\x00\x00\x00") + _END
    # GNU tar 1.35 --xattrs writes this for an empty extended attribute.
    archives["empty xattr"] = (
        _pax_body(_rec(b"SCHILY.xattr.user.empty", b"")) + _file() + _END
    )
    return archives


def test_an_empty_record_archivey_does_not_read_is_kept() -> None:
    """GNU tar restores an empty xattr from it, so it stays in the PAX records."""
    data = (
        _pax_body(_rec(b"SCHILY.xattr.user.empty", b"") + _rec(b"comment", b""))
        + _file()
        + _END
    )
    with open_archive(io.BytesIO(data), format=ArchiveFormat.TAR) as ar:
        (member,) = ar.members()
    pax = member.extra["tar.pax_headers"]
    assert pax["SCHILY.xattr.user.empty"] == ""
    assert pax["comment"] == ""


@pytest.mark.parametrize("label", list(_ordinary_archives()))
def test_ordinary_archives_report_no_ambiguity(label: str) -> None:
    data = _ordinary_archives()[label]
    with open_archive(io.BytesIO(data), format=ArchiveFormat.TAR) as ar:
        ar.members()
        assert DiagnosticCode.MEMBER_HEADER_AMBIGUOUS not in ar.diagnostics.counts


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (_rec(b"path", b"") + _rec(b"path", b"foo"), [("repeated", "path")]),
        (
            _rec(b"path", b"foo") + _rec(b"path", b""),
            [("repeated", "path"), ("empty_value", "path")],
        ),
        (_rec(b"mtime", b"") + _rec(b"mtime", b"2"), [("repeated", "mtime")]),
    ],
    ids=["set after the empty record", "set before it", "number set after it"],
)
def test_an_empty_record_and_another_of_its_key_are_reported(
    body: bytes, expected: list[tuple[str, str]]
) -> None:
    """One key set twice in one header is repeated, an empty record too; the empty
    one is empty_value only when it is the last, as the earlier value then stays."""
    data = _pax_body(body) + _file(b"foo") + _END
    with open_archive(io.BytesIO(data), format=ArchiveFormat.TAR) as ar:
        (member,) = ar.members()
        shapes = [
            (d.context.ambiguity, d.context.field)
            for d in member.diagnostics
            if isinstance(d.context, HeaderAmbiguityContext)
        ]
    assert shapes == expected


def test_pax_records_list_repeated_keys_once() -> None:
    records = parse_pax_records(
        _rec(b"a", b"1") * 3 + _rec(b"GNU.sparse.offset", b"0") * 2,
        binary_default=False,
    )
    assert list(records.repeated) == [b"a"]


def test_a_shape_held_by_many_keys_is_reported_once() -> None:
    """A PAX header of many keys, each value with a record after a newline, makes one
    report on the member, not one per key: the count does not grow with the archive's input."""
    body = b"".join(_rec(b"k%d" % i, b"a\n5 b=c") for i in range(50))
    data = _pax_body(body) + _file(b"foo") + _END
    with open_archive(io.BytesIO(data), format=ArchiveFormat.TAR) as ar:
        (member,) = ar.members()
        assert ar.diagnostics.counts[DiagnosticCode.MEMBER_HEADER_AMBIGUOUS] == 1
    (found,) = [
        d
        for d in member.diagnostics
        if d.code is DiagnosticCode.MEMBER_HEADER_AMBIGUOUS
    ]
    assert isinstance(found.context, HeaderAmbiguityContext)
    assert found.context.ambiguity == "newline_in_value"
    assert (found.context.field, found.context.more_fields) == ("k0", 49)
    assert "Also on 49 more fields: 'k1', 'k2', 'k3', and 46 more." in (found.message)


def test_a_shape_in_a_value_and_a_keyword_claims_only_the_shape() -> None:
    """A NUL cuts a value but not a keyword: the report on both describes the first
    and lists the other as having the shape, not as read the same way."""
    body = _rec(b"path", b"a\x00b") + _rec(b"k\x00w", b"v")
    shapes = _shapes(_pax_body(body) + _file(b"foo"))
    assert shapes == {"a": [("nul_in_value", "path")]}
    data = _pax_body(body) + _file(b"foo") + _END
    with open_archive(io.BytesIO(data), format=ArchiveFormat.TAR) as ar:
        (member,) = ar.members()
    (found,) = [
        d
        for d in member.diagnostics
        if d.code is DiagnosticCode.MEMBER_HEADER_AMBIGUOUS
    ]
    assert "the value ends there" in found.message
    assert "Also on 1 more field: 'k\\x00w'." in found.message
    assert "same" not in found.message


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (b"path", "caf\u00e9\nline".encode()),  # GNU tar --format=pax, tarfile
        (b"path", b"a\n12\n"),
        (b"path", b"a\n12 b\nc=d"),
        (b"comment", b"first line\nkey = value\n"),
    ],
)
def test_a_newline_that_starts_no_record_is_not_reported(
    key: bytes, value: bytes
) -> None:
    """Writers store a file name or a comment with a newline as it is. No reader takes
    the line after it for another record, so the archive reads under STRICT too."""
    data = _pax_body(_rec(key, value)) + _file(b"foo") + _END
    config = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with open_archive(
        io.BytesIO(data), format=ArchiveFormat.TAR, config=config
    ) as archive:
        (member,) = archive.members()
    assert member.name == (value.decode() if key == b"path" else "foo")


@pytest.mark.parametrize("before", [b" \t", b"\r", b"\v\f", b"+", b" +"])
def test_what_a_length_parser_skips_after_a_newline_is_reported(before: bytes) -> None:
    """``int()`` and ``strtol`` skip whitespace and take a sign before the length."""
    body = _rec(b"comment", b"x\n" + before + b"12 size=512")
    assert _shapes(_pax_body(body) + _file(b"foo")) == {
        "foo": [("newline_in_value", "comment")]
    }


def _ambiguous_message(data: bytes) -> str:
    with open_archive(io.BytesIO(data + _END), format=ArchiveFormat.TAR) as ar:
        (member,) = ar.members()
    (found,) = [
        d.message
        for d in member.diagnostics
        if d.code is DiagnosticCode.MEMBER_HEADER_AMBIGUOUS
    ]
    return found


def test_a_newline_in_a_keyword_and_in_a_value_are_one_report() -> None:
    body = _rec(b"a\nb", b"v") + _rec(b"c", b"x\n5 y=z")
    message = _ambiguous_message(_pax_body(body) + _file(b"foo"))
    assert "keyword a\\nb holds a newline" in message
    assert "Also on 1 more field: 'c'." in message
    assert "same" not in message


def test_a_long_name_and_a_long_link_both_overridden_are_one_report() -> None:
    data = (
        _long(b"L", b"gnu")
        + _long(b"K", b"gnulink")
        + _pax({"path": "pax", "linkpath": "target"})
        + _symlink()
    )
    message = _ambiguous_message(data)
    assert "GNU long name header that a PAX record overrides" in message
    assert "Also on 1 more field: 'linkpath'." in message


@pytest.mark.parametrize(
    ("count", "listed"),
    [
        (2, "Also on 2 more fields: 'k1' and 'k2'."),
        (3, "Also on 3 more fields: 'k1', 'k2', and 'k3'."),
        (4, "Also on 4 more fields: 'k1', 'k2', 'k3', and 1 more."),
    ],
)
def test_the_other_fields_are_listed_with_and(count: int, listed: str) -> None:
    body = b"".join(_rec(b"k%d" % i, b"a\n5 b=c") for i in range(count + 1))
    assert listed in _ambiguous_message(_pax_body(body) + _file(b"foo"))


def test_shapes_of_one_member_are_each_reported_once() -> None:
    body = (
        _rec(b"a", b"1")
        + _rec(b"a", b"2")
        + _rec(b"b", b"1")
        + _rec(b"b", b"2")
        + _rec(b"c", b"x\n5 y=z")
    )
    shapes = _shapes(_pax_body(body) + _file(b"foo"))
    assert shapes == {"foo": [("repeated", "a"), ("newline_in_value", "c")]}


class _FailsOnceAt(io.BytesIO):
    """A forward-only stream whose first read that would pass ``at`` raises and
    consumes nothing; later reads work."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data)
        self._at = at
        self.failed = False

    def seekable(self) -> bool:
        return False

    def read(self, size: int | None = -1, /) -> bytes:
        end = len(self.getbuffer()) if size is None or size < 0 else self.tell() + size
        if not self.failed and self.tell() <= self._at < end:
            self.failed = True
            raise OSError("transient")
        return super().read(size)


@pytest.mark.parametrize("whole", [True, False], ids=["read_all", "sized"])
def test_a_forward_only_member_read_that_failed_loses_no_bytes(whole: bool) -> None:
    """A read of a large member's data steps through the stream. When a later step
    fails, the steps before it have left the stream; the retry returns them first,
    so it gets every byte of the member."""
    content = bytes(range(256)) * (12 << 10)  # 3 MiB: several read steps
    data = _tarfile_bytes(lambda t: (_add(t, "big", content), _add(t, "b", b"world")))
    start = data.index(content[:4096])
    source = _FailsOnceAt(data, at=start + 2 * len(content) // 3)
    walker = TarWalker(source, seekable=False)
    entry = walker.next_entry()
    assert isinstance(entry, TarEntry)
    stream = walker.open_data(entry.span())
    size = -1 if whole else len(content)
    with pytest.raises(OSError, match="transient"):
        stream.read(size)
    assert source.failed
    got = stream.read(size)
    assert stream.tell() == len(got)
    if not whole:
        got += stream.read()
    assert got == content
    assert stream.tell() == len(content)
    after = walker.next_entry()
    assert isinstance(after, TarEntry)
    assert walker.open_data(after.span()).read() == b"world"


class _FailsTwiceAt(_FailsOnceAt):
    """:class:`_FailsOnceAt` whose first two reads that would pass ``at`` raise."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data, at)
        self.failures = 0

    def read(self, size: int | None = -1, /) -> bytes:
        end = len(self.getbuffer()) if size is None or size < 0 else self.tell() + size
        if self.failures < 2 and self.tell() <= self._at < end:
            self.failures += 1
            raise OSError("transient")
        return io.BytesIO.read(self, size)


def test_a_forward_only_member_read_after_kept_bytes_were_returned_raises_the_held_error() -> (
    None
):
    """A sized read that returned kept bytes in place of an error holds the error
    for the next read; that read does not read on past it."""
    content = bytes(range(256)) * (12 << 10)
    data = _tarfile_bytes(lambda t: _add(t, "big", content))
    start = data.index(content[:4096])
    walker = TarWalker(
        _FailsTwiceAt(data, at=start + 2 * len(content) // 3), seekable=False
    )
    entry = walker.next_entry()
    assert isinstance(entry, TarEntry)
    stream = walker.open_data(entry.span())
    with pytest.raises(OSError, match="transient"):
        stream.read()
    first = stream.read(len(content))
    assert 0 < len(first) < len(content)
    assert stream.tell() == len(first)
    with pytest.raises(OSError, match="transient"):
        stream.read(len(content))
    assert first + stream.read() == content


class _ShortThenRaises(io.BytesIO):
    """A stream that holds an error behind the bytes before it, as a decoder's buffer
    does: the read that meets ``at`` returns short and the one after it raises, once."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data)
        self._at = at
        self.failed = False

    def read(self, size: int | None = -1, /) -> bytes:
        if self.failed or size is None:
            return super().read(size)
        if self.tell() == self._at:
            self.failed = True
            raise OSError("transient")
        return super().read(min(size, self._at - self.tell()))


def test_a_whole_member_read_keeps_the_bytes_before_a_held_error() -> None:
    """A read with no size asks again after a short read and gets the error there; the
    retry still starts with the bytes of the short one."""
    data = _tarfile_bytes(lambda t: _add(t, "a", bytes(range(250)) * 20))
    source = _ShortThenRaises(data, at=512 + 3000)
    walker = TarWalker(source, seekable=False)
    entry = walker.next_entry()
    assert isinstance(entry, TarEntry)
    stream = walker.open_data(entry.span())
    with pytest.raises(OSError, match="transient"):
        stream.read()
    assert stream.tell() == 0
    assert stream.read() == bytes(range(250)) * 20
