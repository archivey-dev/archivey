"""ZIP members are listed in the order their data is in the file, and the directory's
order decides which copy of a repeated name is current (``dev-docs/formats/zip.md``)."""

from __future__ import annotations

import contextlib
import io
import stat
import struct
import warnings
import zipfile
import zlib

import pytest

import archivey
from archivey.config import ListingLimits
from archivey.diagnostics import DiagnosticCode, DiagnosticPolicy
from archivey.exceptions import (
    CorruptionError,
    DiagnosticRaisedError,
    ResourceLimitError,
)
from archivey.internal.diagnostic_contexts import NameDuplicateContext


def _zip(entries: list[tuple[str, bytes]], *, method: int = zipfile.ZIP_DEFLATED,
         comment: bytes = b"") -> bytes:  # fmt: skip
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as zf:
        zf.comment = comment
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


class _Hand:
    """A ZIP written by hand: local entries in file order, then a directory listing
    whichever of them a test names, in the order it names them."""

    def __init__(self) -> None:
        self.data = bytearray()
        # name -> (offset, flags, crc, compressed size, size), per local entry.
        self.locals: list[tuple[bytes, int, int, int, int, int]] = []

    def local(
        self,
        name: bytes,
        data: bytes,
        *,
        bit3: bool = False,
        crc: int | None = None,
        sizes: tuple[int, int] | None = None,
    ) -> None:
        """A stored local entry. ``crc`` and ``sizes`` replace what its header says
        (and, for a bit-3 entry, what the directory will say); a bit-3 entry gets a
        signed descriptor with its true CRC and size after its data."""
        true_crc = zlib.crc32(data)
        crc = true_crc if crc is None else crc
        csize, size = (len(data), len(data)) if sizes is None else sizes
        flags = 0x08 if bit3 else 0
        offset = len(self.data)
        in_header = (0, 0, 0) if bit3 else (crc, csize, size)
        self.data += struct.pack(
            "<IHHHHHIIIHH", 0x04034B50, 20, flags, 0, 0, 0x21, *in_header, len(name), 0
        )
        self.data += name + data
        if bit3:
            self.data += struct.pack(
                "<IIII", 0x08074B50, true_crc, len(data), len(data)
            )
        self.locals.append((name, offset, flags, crc, csize, size))

    def raw(self, data: bytes) -> None:
        self.data += data

    def directory(self, *order: int) -> bytes:
        """The archive, its directory listing the local entries at ``order``."""
        cd_offset = len(self.data)
        cd = bytearray()
        for i in order:
            name, offset, flags, crc, csize, size = self.locals[i]
            cd += struct.pack(
                "<IHHHHHHIIIHHHHHII",
                0x02014B50, 20, 20, flags, 0, 0, 0x21, crc, csize, size,
                len(name), 0, 0, 0, 0, 0, offset,
            )  # fmt: skip
            cd += name
        count = len(order)
        end = struct.pack(
            "<IHHHHIIH", 0x06054B50, 0, 0, count, count, len(cd), cd_offset, 0
        )
        return bytes(self.data + cd + end)


def _insert(data: bytes, at: int, gap: bytes) -> bytes:
    """``data`` with ``gap`` inserted at offset ``at``, between two members, and the
    directory's offsets moved to match, as a writer that left the bytes there
    records them."""
    out = bytearray(data[:at] + gap + data[at:])
    eocd = out.rindex(b"PK\x05\x06")
    count, _, cd_offset = struct.unpack_from("<HII", out, eocd + 10)
    cd = cd_offset + len(gap)
    struct.pack_into("<I", out, eocd + 16, cd)
    for _ in range(count):
        (offset,) = struct.unpack_from("<I", out, cd + 42)
        if offset >= at:
            struct.pack_into("<I", out, cd + 42, offset + len(gap))
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", out, cd + 28)
        cd += 46 + name_len + extra_len + comment_len
    return bytes(out)


@pytest.mark.parametrize(
    "gap",
    [
        pytest.param(b"\x00" * 16, id="zeros"),
        pytest.param(b"junkjunk", id="junk"),
        # A descriptor a writer appended to a member whose sizes are in its header.
        pytest.param(b"PK\x07\x08" + b"\x00" * 12, id="stray-descriptor"),
        pytest.param(b"PK\x01\x02junk", id="directory-signature"),
        pytest.param(b"PK\x05\x06" + b"\x00" * 18, id="end-record-signature"),
    ],
)
@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_bytes_between_two_members_change_nothing(gap: bytes, method: int) -> None:
    """The directory says where each member is, so bytes between two of them that are
    no local header change nothing."""
    data = _zip(
        [("a.txt", b"one"), ("b.txt", b"two"), ("c.txt", b"three")], method=method
    )
    second = data.index(b"PK\x03\x04", 1)
    data = _insert(data, second, gap)
    with archivey.open_archive(io.BytesIO(data)) as reader:
        assert [(m.name, reader.read(m)) for m in reader.members()] == [
            ("a.txt", b"one"),
            ("b.txt", b"two"),
            ("c.txt", b"three"),
        ]


_STREAMING = [
    pytest.param(False, id="file"),
    pytest.param(True, id="file-streaming"),
]


@pytest.mark.parametrize("streaming", _STREAMING)
def test_a_duplicate_name_is_paired_in_listing_order_whatever_the_directory_order(
    streaming: bool,
) -> None:
    """S79-C16 (one rule for duplicate names): a duplicate name names as its earlier
    member the copy listed before it, in data order, however the directory orders
    the copies; the directory decides only which copy is current."""
    hand = _Hand()
    hand.local(b"dup.txt", b"first")
    hand.local(b"x.txt", b"x")
    hand.local(b"dup.txt", b"second")
    hand.local(b"dup.txt", b"third")
    data = hand.directory(3, 1, 2, 0)
    with archivey.open_archive(io.BytesIO(data), streaming=streaming) as reader:
        for _member, stream in reader.stream_members():
            if stream is not None:
                stream.read()
        pairs = []
        for item in reader.diagnostics.retained:
            if item.code is DiagnosticCode.MEMBER_NAME_DUPLICATE:
                context = item.context
                assert isinstance(context, NameDuplicateContext)
                pairs.append((context.earlier_member_id, context.member_id))
    assert sorted(pairs) == [(0, 2), (2, 3)]


@pytest.mark.parametrize("streaming", _STREAMING)
def test_members_list_in_data_order_whatever_the_directory_order(
    streaming: bool,
) -> None:
    """A directory that lists its entries out of file order: every read lists the
    members in the order their data is in the file, with ids in that order."""
    hand = _Hand()
    hand.local(b"a.txt", b"one")
    hand.local(b"b.txt", b"two")
    hand.local(b"c.txt", b"three")
    data = hand.directory(2, 0, 1)
    with archivey.open_archive(io.BytesIO(data), streaming=streaming) as reader:
        streamed = [
            (member.name, member._member_id, None if s is None else s.read())
            for member, s in reader.stream_members()
        ]
        report = reader.members_report()
    assert streamed == [
        ("a.txt", 0, b"one"),
        ("b.txt", 1, b"two"),
        ("c.txt", 2, b"three"),
    ]
    assert report.error is None
    assert [(m.name, m._member_id) for m in report.members] == [
        ("a.txt", 0),
        ("b.txt", 1),
        ("c.txt", 2),
    ]


@pytest.mark.parametrize("streaming", _STREAMING)
def test_an_id_seen_at_the_yield_names_the_same_member_in_the_report(
    streaming: bool,
) -> None:
    """A local entry the directory does not list, between two copies of one name, is
    not listed. Within one reader, the id each member had when
    it was yielded still names that member, with the same data, in the report; no
    particular numbers are promised."""
    hand = _Hand()
    hand.local(b"dup", b"first")
    hand.local(b"omitted", b"skip")
    hand.local(b"dup", b"second")
    data = hand.directory(2, 0)
    with archivey.open_archive(io.BytesIO(data), streaming=streaming) as reader:
        seen = {
            member.member_id: None if stream is None else stream.read()
            for member, stream in reader.stream_members()
        }
        report = reader.members_report()
    assert report.error is None
    listed = {m.member_id: m for m in report.members}
    assert sorted(seen[i] for i in listed) == [b"first", b"second"]
    # The two copies differ in size, so the size the report gives each id shows
    # whether the id still names the bytes it was yielded with.
    assert {i: len(seen[i]) for i in listed} == {i: m.size for i, m in listed.items()}


@pytest.mark.parametrize("streaming", [False, True], ids=["file", "file-streaming"])
def test_a_member_found_past_a_damaged_directory_takes_its_place_in_data_order(
    streaming: bool,
) -> None:
    """The directory lists ``c`` and ``a``, then its third entry is damaged. The
    local headers give ``b``, which no undamaged entry lists: it is listed between
    ``a`` and ``c``, where its data is, before the damage is raised."""
    hand = _Hand()
    hand.local(b"a.txt", b"one")
    hand.local(b"b.txt", b"two")
    hand.local(b"c.txt", b"three")
    data = bytearray(hand.directory(2, 0, 1))
    third = data.rindex(b"PK\x01\x02")
    data[third : third + 2] = b"XX"
    with archivey.open_archive(io.BytesIO(bytes(data)), streaming=streaming) as reader:
        report = reader.members_report()
    assert isinstance(report.error, CorruptionError)
    assert [(m.name, m._member_id) for m in report.members] == [
        ("a.txt", 0),
        ("b.txt", 1),
        ("c.txt", 2),
    ]


@pytest.mark.parametrize("streaming", _STREAMING)
@pytest.mark.parametrize("field", ["name", "method"])
def test_a_local_header_report_names_the_member_by_its_id(
    streaming: bool, field: str
) -> None:
    """A directory out of file order, and a local header that differs from its entry:
    the report names the member by its id in the listing, never by the entry's
    position in the directory."""
    hand = _Hand()
    hand.local(b"a.txt", b"one")
    hand.local(b"b.txt", b"two")
    hand.local(b"c.txt", b"three")
    data = bytearray(hand.directory(2, 0, 1))
    offset = hand.locals[2][1]
    if field == "name":
        # The local header's own name, not the directory's.
        data[offset + 30 : offset + 35] = b"Z.txt"
    else:
        # A stored member said to be deflated by its local header alone: the read
        # decodes by the local method and fails, after the report.
        struct.pack_into("<H", data, offset + 8, 8)
    with archivey.open_archive(io.BytesIO(bytes(data)), streaming=streaming) as reader:
        for _member, stream in reader.stream_members():
            if stream is not None:
                with contextlib.suppress(CorruptionError):
                    stream.read()
        reports = [
            (member.name, member._member_id, d.context.member_id)  # type: ignore[union-attr]
            for member in reader.members_report().members
            for d in member._diagnostics  # type: ignore[attr-defined]
            if d.code is DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS
        ]
    assert reports == [("c.txt", 2, 2)]


@pytest.mark.parametrize("directory", [(0, 1, 2), (2, 0, 1)], ids=["in", "out"])
def test_a_walk_started_over_keeps_each_members_reports(
    directory: tuple[int, ...],
) -> None:
    """An interrupt from a callback ends the first listing part way; the second
    listing starts the walk over and replays it (a caller's stop would hold). Each
    member still carries the reports made while it was typed, whatever the
    directory's order."""
    hand = _Hand()
    hand.local(b"a.txt", b"one")
    hand.local("b\u202e.txt".encode(), b"two")
    hand.local(b"\x80c.txt", b"three")
    data = hand.directory(*directory)
    raised = []

    def once(diagnostic: archivey.diagnostics.Diagnostic) -> None:
        if diagnostic.code is DiagnosticCode.MEMBER_NAME_BIDI_CONTROL and not raised:
            raised.append(diagnostic)
            raise KeyboardInterrupt

    with archivey.open_archive(io.BytesIO(data), on_diagnostic=once) as reader:
        with pytest.raises(KeyboardInterrupt):
            reader.members()
        members = reader.members()
    codes = {
        m.name: [d.code for d in m._diagnostics]  # type: ignore[attr-defined]
        for m in members
    }
    assert DiagnosticCode.MEMBER_NAME_FALLBACK_ENCODING in codes["\xc7c.txt"]


@pytest.mark.parametrize("directory", [(1, 0, 2), (0, 1, 2)], ids=["out", "in"])
def test_a_build_that_fails_keeps_the_kept_copy_current(
    directory: tuple[int, ...],
) -> None:
    """A callback raises while the second member is typed, so a streaming pass keeps
    only the first ``dup``. The directory's current copy, the second ``dup``, was not
    kept, so the first stays current, whatever the directory's order."""
    hand = _Hand()
    hand.local(b"dup", b"one")
    hand.local(b"\x80c.txt", b"two")
    hand.local(b"dup", b"three")

    def fail(diagnostic: archivey.diagnostics.Diagnostic) -> None:
        if diagnostic.code is DiagnosticCode.MEMBER_NAME_FALLBACK_ENCODING:
            raise RuntimeError("callback")

    yielded = []
    with (
        archivey.open_archive(
            io.BytesIO(hand.directory(*directory)), streaming=True, on_diagnostic=fail
        ) as reader,
        pytest.raises(RuntimeError, match="callback"),
    ):
        for member, _stream in reader.stream_members():
            yielded.append(member)
    assert [(m.name, m.is_current) for m in yielded] == [("dup", True)]


def test_a_walk_started_over_keeps_the_duplicate_reports_of_earlier_copies() -> None:
    """The directory lists ``x\u202e`` first and the copies of ``dup`` out of data
    order. The first listing stops at ``x\u202e``, after the first two copies were
    listed; the second listing replays the second copy, whose duplicate report its
    registration made, so it must still carry MEMBER_NAME_DUPLICATE."""
    hand = _Hand()
    hand.local(b"dup", b"one")
    hand.local(b"dup", b"two")
    hand.local("x\u202e".encode(), b"three")
    hand.local(b"dup", b"four")
    data = hand.directory(2, 1, 0, 3)
    raised = []

    def once(diagnostic: archivey.diagnostics.Diagnostic) -> None:
        if diagnostic.code is DiagnosticCode.MEMBER_NAME_BIDI_CONTROL and not raised:
            raised.append(diagnostic)
            raise KeyboardInterrupt

    with archivey.open_archive(io.BytesIO(data), on_diagnostic=once) as reader:
        with pytest.raises(KeyboardInterrupt):
            reader.members()
        members = reader.members()
    second = members[1]
    assert (second.name, second.is_current) == ("dup", False)
    codes = [d.code for d in second._diagnostics]  # type: ignore[attr-defined]
    assert DiagnosticCode.MEMBER_NAME_DUPLICATE in codes


@pytest.mark.parametrize("directory", [(0, 1, 2), (1, 0, 2)], ids=["in", "out"])
def test_a_refused_member_ends_the_listing_after_the_members_before_it(
    directory: tuple[int, ...],
) -> None:
    """A strict policy refuses the third member while it is typed (UTF-8 flag over
    bytes that are not UTF-8): the members before it are listed first, whatever the
    directory's order."""
    hand = _Hand()
    hand.local(b"a.txt", b"one")
    hand.local(b"b.txt", b"two")
    hand.local(b"c\xff.txt", b"three")
    data = bytearray(hand.directory(*directory))
    record = data.rindex(b"c\xff.txt") - 46
    struct.pack_into("<H", data, record + 8, 0x800)
    config = archivey.ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    names = []
    with (
        archivey.open_archive(
            io.BytesIO(bytes(data)), streaming=True, config=config
        ) as reader,
        pytest.raises(DiagnosticRaisedError),
    ):
        for member, _stream in reader.stream_members():
            names.append(member.name)
    assert names == ["a.txt", "b.txt"]


@pytest.mark.parametrize("directory", [(0, 2, 1), (0, 1, 2)], ids=["out", "in"])
def test_a_copy_past_the_listing_limit_supersedes_no_kept_copy(
    directory: tuple[int, ...],
) -> None:
    """The directory makes the second copy of ``same`` current, but the listing limit
    stops the pass before it is kept: the first copy, the only one kept, stays
    current, as when the directory is in data order."""
    hand = _Hand()
    hand.local(b"same", b"first")
    hand.local(b"same", b"second")
    hand.local(b"b", b"x")
    config = archivey.ArchiveyConfig(
        listing_limits=ListingLimits(max_metadata_bytes=12)
    )
    yielded = []
    with (
        archivey.open_archive(
            io.BytesIO(hand.directory(*directory)), streaming=True, config=config
        ) as reader,
        pytest.raises(ResourceLimitError, match="max_metadata_bytes"),
    ):
        for member, _stream in reader.stream_members():
            yielded.append(member)
    assert [(m.name, m.size, m.is_current) for m in yielded] == [("same", 5, True)]


@pytest.mark.parametrize("info_first", [True, False], ids=["info-first", "list-first"])
def test_the_held_text_stop_is_the_same_for_the_count_and_the_listing(
    info_first: bool,
) -> None:
    """Three entries whose held text passes ``max_metadata_bytes`` at the third: the
    count is unknown whether ``info`` is read before the listing or after it, and
    the members listed before the stop read."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in "xyz":
            info = zipfile.ZipInfo(name)
            info.extra = b"UT" + struct.pack("<HBI", 5, 1, 1577836800)
            zf.writestr(info, name.encode())
    config = archivey.ArchiveyConfig(
        listing_limits=ListingLimits(max_metadata_bytes=25)
    )
    read = {}
    with archivey.open_archive(
        io.BytesIO(buf.getvalue()), streaming=True, config=config
    ) as reader:
        counts = [reader.info.member_count] if info_first else []
        with pytest.raises(ResourceLimitError, match="max_metadata_bytes"):
            for member, stream in reader.stream_members():
                assert stream is not None
                read[member.name] = stream.read()
        counts.append(reader.info.member_count)
    assert set(counts) == {None}
    assert read == {"x": b"x", "y": b"y"}


def _with_directory_reversed(data: bytes) -> bytes:
    """``data``, a ZIP with no comment, its central directory records in reverse."""
    eocd = data.rindex(b"PK\x05\x06")
    cd_size, cd_offset = struct.unpack_from("<II", data, eocd + 12)
    records = []
    at = cd_offset
    while at < cd_offset + cd_size:
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", data, at + 28)
        end = at + 46 + name_len + extra_len + comment_len
        records.append(data[at:end])
        at = end
    return data[:cd_offset] + b"".join(reversed(records)) + data[eocd:]


def test_a_symlink_to_a_repeated_name_reads_the_current_copy() -> None:
    """``dup``, a symlink to it, then ``dup`` again, the directory in reverse: the
    directory makes the first copy current, and a lookup by name and the symlink
    both read it, though it is listed first."""
    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # zipfile: duplicate name
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("dup", b"first")
            link = zipfile.ZipInfo("link")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(link, b"dup")
            zf.writestr("dup", b"last")
    with archivey.open_archive(
        io.BytesIO(_with_directory_reversed(buf.getvalue()))
    ) as reader:
        listed = [(m.name, m.is_current) for m in reader.members()]
        assert listed == [("dup", True), ("link", True), ("dup", False)]
        assert reader.read("dup") == b"first"
        assert reader.read("link") == b"first"


@pytest.mark.parametrize("streaming", _STREAMING)
def test_the_directory_decides_which_copy_is_current_in_data_order(
    streaming: bool,
) -> None:
    """Two copies of one name that the directory lists in reverse file order: the
    members come in file order and the copy the directory lists last is current, the
    first one, in every read. The duplicate is reported once, in listing order: on
    the copy listed later, naming the first."""
    hand = _Hand()
    hand.local(b"dup.txt", b"first")
    hand.local(b"other.txt", b"x")
    hand.local(b"dup.txt", b"second")
    data = hand.directory(2, 1, 0)
    with archivey.open_archive(io.BytesIO(data), streaming=streaming) as reader:
        for _member, stream in reader.stream_members():
            if stream is not None:
                stream.read()
        report = reader.members_report()
    assert report.error is None
    assert [(m.name, m.size, m.is_current) for m in report.members] == [
        ("dup.txt", 5, True),
        ("other.txt", 1, True),
        ("dup.txt", 6, False),
    ]
    duplicates = [
        (d.context.member_id, d.context.earlier_member_id)  # type: ignore[union-attr]
        for d in report.diagnostics.retained
        if d.code is DiagnosticCode.MEMBER_NAME_DUPLICATE
    ]
    assert duplicates == [(2, 0)]


@pytest.mark.parametrize("directory", [(2, 1, 0), (0, 1, 2)], ids=["out", "in"])
def test_a_file_read_yields_each_copy_already_marked(
    directory: tuple[int, ...],
) -> None:
    """A streaming read of a file has the whole directory before its first member,
    so each copy of a name comes out of ``stream_members()`` already marked current
    or not, whatever the directory's order: a caller acting on a member as it comes
    never takes a superseded copy for the current one."""
    hand = _Hand()
    hand.local(b"dup.txt", b"first")
    hand.local(b"other.txt", b"x")
    hand.local(b"dup.txt", b"second")
    with archivey.open_archive(
        io.BytesIO(hand.directory(*directory)), streaming=True
    ) as reader:
        # Read at the yield, before the walk goes on.
        seen = [(m.name, m.is_current) for m, _ in reader.stream_members()]
    first_current = directory == (2, 1, 0)
    assert seen == [
        ("dup.txt", first_current),
        ("other.txt", True),
        ("dup.txt", not first_current),
    ]


@pytest.mark.parametrize("streaming", _STREAMING)
def test_every_read_weighs_the_held_directory_text(streaming: bool) -> None:
    """Every read holds the whole directory before it lists a member (to list the
    members in data order), and weighs the text it holds against
    ``max_metadata_bytes`` as it arrives. Short names with an extended-timestamp
    field: 5 090 bytes of names and extra fields, of which the listing keeps 2 980,
    over a 4 000-byte cap."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(400):
            info = zipfile.ZipInfo(f"f{i}")
            info.extra = b"UT" + struct.pack("<HBI", 5, 1, 1577836800)
            zf.writestr(info, b"x")
    config = archivey.ArchiveyConfig(
        listing_limits=ListingLimits(max_metadata_bytes=4000)
    )
    data = buf.getvalue()
    with (
        archivey.open_archive(
            io.BytesIO(data), streaming=streaming, config=config
        ) as reader,
        pytest.raises(ResourceLimitError, match="max_metadata_bytes"),
    ):
        reader.members_report()
