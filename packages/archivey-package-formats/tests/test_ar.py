"""The ar reader against archives written by GNU ar, bsdtar and llvm-ar
(``fixtures/ar/make-archives.sh``), read from a file and from a pipe."""

from __future__ import annotations

import gzip
import io
import lzma
import random
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from random import Random

import pytest
from archivey_package_formats import AR, DEB, ar as ar_module
from archivey_package_formats.ar import ArReader

import archivey
from archivey import (
    ArchiveyConfig,
    CorruptionError,
    DiagnosticCode,
    MemberType,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
    detect_format,
    open_archive,
    open_pipe,
)
from archivey.formats import SequentialReader
from tests.ar_samples import ar as _ar
from tests.memory_util import traced_peak
from tests.streams_util import (
    FAILED_ONCE,
    FailsOnce,
    NonSeekableBytesIO,
    ShortReadBytesIO,
    open_archive_or_pipe,
    open_mode,
)

DATA = Path(__file__).parents[3] / "tests" / "fixtures" / "ar"

LONG = "a-file-name-longer-than-sixteen.txt"
CONTENT = {
    "a.txt": b"hello\n",
    "odd.bin": random.Random(1).randbytes(1001),
    LONG: b"long\n",
}
NAMES = ["a.txt", "odd.bin", LONG, "sym.o"]
# archive: (dialect, whether it has a symbol table, the member mode)
# macOS ar pads each member with newlines so the next header starts on 8 bytes, and
# counts the padding in the member's size: llvm-ar and bsdtar extract it too.
ARCHIVES = {
    "gnu": ("gnu", True, 0o644),
    "bsd": ("bsd", False, 0o644),
    "darwin": ("bsd", True, 0o644),
}


class _Pipe(io.RawIOBase):
    """A source that cannot seek, as a pipe."""

    def __init__(self, data: bytes) -> None:
        self._inner = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:  # type: ignore[override]
        return self._inner.readinto(b)


def _archive(tmp_path: Path, data: bytes, name: str = "t.a") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


@pytest.mark.parametrize("name", ARCHIVES)
def test_list_and_read(name: str) -> None:
    dialect, symbols, mode = ARCHIVES[name]
    with open_archive(DATA / f"{name}.a") as reader:
        assert reader.format == AR
        assert reader.info.format_version is None
        assert reader.info.extra["ar.dialect"] == dialect
        assert reader.info.extra["ar.symbol_table"] is symbols
        members = reader.members()
        assert [m.name for m in members] == NAMES
        for member in members:
            assert member.type is MemberType.FILE
            assert member.mode == mode
            assert member.uid == member.gid == 0
            assert member.modified is not None
            assert member.modified.timestamp() == 0
        for member_name in CONTENT:
            _check_content(name, reader.read(member_name), member_name)


def _expected(archive: str, name: str, data: bytes) -> bytes:
    """A member's content as archivey reads it from ``archive``: in darwin.a, padded
    with newlines so the next header starts on 8 bytes. llvm-ar stores each name in
    the data area padded with NULs, 36 bytes for the long one and 12 for the rest."""
    if archive != "darwin":
        return data
    stored_name = 36 if name == LONG else 12
    return data + b"\n" * (-(60 + stored_name + len(data)) % 8)


def _check_content(archive: str, got: bytes, name: str) -> None:
    assert got == _expected(archive, name, CONTENT[name]), (archive, name)


def test_the_dialects_hold_the_same_object() -> None:
    with open_archive(DATA / "gnu.a") as reader:
        obj = reader.read("sym.o")
    for name in ARCHIVES:
        with open_archive(DATA / f"{name}.a") as reader:
            assert reader.read("sym.o") == _expected(name, "sym.o", obj), name
    assert obj.startswith(b"\x7fELF")


@pytest.mark.parametrize("name", ARCHIVES)
def test_stream_from_a_pipe(name: str) -> None:
    data = (DATA / f"{name}.a").read_bytes()
    seen: dict[str, bytes] = {}
    with open_pipe(_Pipe(data)) as reader:
        assert reader.format == AR
        for member, stream in reader.stream_members():
            assert stream is not None
            seen[member.name] = stream.read()
    assert list(seen) == NAMES
    for member_name in CONTENT:
        _check_content(name, seen[member_name], member_name)


@pytest.mark.parametrize("name", ARCHIVES)
def test_streams_left_unread(name: str) -> None:
    """The walk resumes after a member whose stream was not read, or read in part."""
    data = (DATA / f"{name}.a").read_bytes()
    with open_pipe(_Pipe(data)) as reader:
        names = []
        for member, stream in reader.stream_members():
            names.append(member.name)
            if member.name == LONG:
                assert stream is not None
                assert stream.read(2) == b"lo"
    assert names == NAMES


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("name", ARCHIVES)
def test_extract(tmp_path: Path, pipe: bool, name: str) -> None:
    """darwin.a's members extract with their padding, as llvm-ar and bsdtar write
    them."""
    path = DATA / f"{name}.a"
    source = _Pipe(path.read_bytes()) if pipe else path
    dest = tmp_path / "out"
    with open_archive_or_pipe(source, pipe=pipe) as reader:
        reader.extract_all(dest)
    for member_name in CONTENT:
        _check_content(name, (dest / member_name).read_bytes(), member_name)
    assert sorted(p.name for p in dest.iterdir()) == sorted(NAMES)


def test_detection() -> None:
    for name in ARCHIVES:
        info = detect_format(io.BytesIO((DATA / f"{name}.a").read_bytes()))
        assert info.format == AR, name
        assert info.detected_by == "magic"
        assert info.provider == "archivey-package-formats"


@pytest.mark.parametrize(
    ("stream", "compress", "suffix"),
    [
        (archivey.StreamFormat.GZIP, lambda data: gzip.compress(data, mtime=0), ".gz"),
        (archivey.StreamFormat.XZ, lzma.compress, ".xz"),
    ],
    ids=["gz", "xz"],
)
@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_inside_a_compression_stream(
    tmp_path: Path,
    stream: archivey.StreamFormat,
    compress: Callable[[bytes], bytes],
    suffix: str,
    pipe: bool,
) -> None:
    """``.a.gz`` and ``.a.xz``: archivey decodes the stream, the reader sees ar."""
    data = compress((DATA / "gnu.a").read_bytes())
    path = tmp_path / f"t.a{suffix}"
    path.write_bytes(data)
    fmt = archivey.ArchiveFormat(AR.container, stream)
    assert detect_format(io.BytesIO(data)).format == fmt
    with open_archive_or_pipe(_Pipe(data) if pipe else path, pipe=pipe) as reader:
        assert reader.format == fmt
        seen = {m.name: s.read() for m, s in reader.stream_members() if s is not None}
    assert list(seen) == NAMES
    for member_name in CONTENT:
        _check_content("gnu", seen[member_name], member_name)


@pytest.mark.parametrize(
    ("spelling", "stream", "compress"),
    [
        (
            "ar.gz",
            archivey.StreamFormat.GZIP,
            lambda data: gzip.compress(data, mtime=0),
        ),
        ("ar.xz", archivey.StreamFormat.XZ, lzma.compress),
    ],
    ids=["gz", "xz"],
)
def test_a_compressed_pair_is_spelled_like_a_plugins(
    tmp_path: Path,
    spelling: str,
    stream: archivey.StreamFormat,
    compress: Callable[[bytes], bytes],
) -> None:
    """``format="ar.gz"`` names the pair, which has no named constant; ``format="ar"``
    on the same bytes reads them as plain ar and refuses them."""
    path = tmp_path / "t.bin"
    path.write_bytes(compress((DATA / "gnu.a").read_bytes()))
    with open_archive(path, format=spelling) as reader:
        assert reader.format == archivey.ArchiveFormat(AR.container, stream)
        assert [m.name for m in reader.members()] == NAMES
    with pytest.raises(CorruptionError, match="No ar magic"):
        open_archive(path, format="ar").close()
    # open_stream takes the same spelling and peels the compression layer only.
    with archivey.open_stream(path, format=spelling) as peeled:
        plain = peeled.read()
    assert plain == (DATA / "gnu.a").read_bytes()
    with open_archive(io.BytesIO(plain)) as reader:
        assert [m.name for m in reader.members()] == NAMES


@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gz"])
def test_the_cost_follows_the_compression_layer(compressed: bool) -> None:
    """Plain ar is scanned and direct; inside a compressor, as a compressed TAR is."""
    data = (DATA / "gnu.a").read_bytes()
    with open_archive(io.BytesIO(gzip.compress(data) if compressed else data)) as r:
        cost = r.info.cost
    assert (cost.listing_cost, cost.access_cost) == (
        (
            archivey.cost.ListingCost.REQUIRES_DECOMPRESSION,
            archivey.cost.AccessCost.SOLID,
        )
        if compressed
        else (
            archivey.cost.ListingCost.REQUIRES_SCANNING,
            archivey.cost.AccessCost.DIRECT,
        )
    )


@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gz"])
def test_seeks_inside_a_member(tmp_path: Path, compressed: bool) -> None:
    """With ``seekable_members=True`` a member stream seeks, plain and inside a
    compression stream (the shared seek matrix has no ar row)."""
    data = (DATA / "gnu.a").read_bytes()
    path = _archive(tmp_path, gzip.compress(data, mtime=0) if compressed else data)
    content = CONTENT["odd.bin"]
    with (
        open_archive(path, seekable_members=True) as reader,
        reader.open("odd.bin") as stream,
    ):
        assert stream.seekable()
        stream.seek(500)
        assert stream.read(100) == content[500:600]
        stream.seek(10)
        assert stream.read() == content[10:]


def test_a_thin_archive_is_refused() -> None:
    with pytest.raises(UnsupportedFeatureError, match="thin"):
        open_archive(DATA / "thin.a")


def test_windows_long_names_end_with_a_nul(tmp_path: Path) -> None:
    table = b"first-long-member-name.obj\0second-long-member-name.obj\0"
    data = _ar(
        (b"/", b"\0\0\0\0"),
        (b"/", b"\0\0\0\0\0\0"),
        (b"//", table),
        (b"/0", b"one"),
        (b"/27", b"two"),
        (b"short.obj/", b"three"),
    )
    with open_archive(_archive(tmp_path, data, "t.lib")) as reader:
        assert [m.name for m in reader.members()] == [
            "first-long-member-name.obj",
            "second-long-member-name.obj",
            "short.obj",
        ]
        assert reader.read("second-long-member-name.obj") == b"two"
        assert reader.info.extra["ar.symbol_table"] is True


def test_long_name_entry_ends_at_its_first_terminator(tmp_path: Path) -> None:
    # Each terminator the table may use, alone and together, the "/" GNU ar writes
    # before the newline, and an entry the table's end closes.
    entries = [b"gnu.o/\n", b"win.obj\0", b"both/\0x\n", b"nl\nz\0", b"last"]
    table = b"".join(entries)
    offsets = [sum(map(len, entries[:i])) for i in range(len(entries))]
    data = _ar((b"//", table), *((b"/%d" % at, b"d") for at in offsets))
    with open_archive(_archive(tmp_path, data)) as reader:
        assert [m.name for m in reader.members()] == [
            "gnu.o",
            "win.obj",
            "both",
            "nl",
            "last",
        ]


def test_long_name_lookup_does_not_copy_the_rest_of_the_table(tmp_path: Path) -> None:
    # Each lookup sliced the table from the entry to its end before searching for
    # the terminator, so a 16 MiB table read by 50 000 members took 60 s to list.
    # Each copy is freed before the next, so the peak showed one: about twice the
    # table, against about one table without the copy.
    table_size = 4 << 20
    # At offset 1: a slice from 0 is the table itself, not a copy.
    table = b"\nm.o/\n" + b"x" * (table_size - 6)
    members = [(b"//", table)] + [(b"/1", b"") for _ in range(4)]
    path = _archive(tmp_path, _ar(*members))

    def walk() -> None:
        with open_archive(path) as reader:
            assert [m.name for m in reader.members()] == ["m.o"] * 4

    walk()
    peak = traced_peak(walk)
    assert peak < table_size * 1.5, peak


class _ScanSpy(bytes):
    """A long-name table that records how far each search may run."""

    scans: list[int]

    def _note(self, start: int | None, stop: int | None) -> None:
        start = 0 if start is None else start
        stop = len(self) if stop is None else stop
        self.scans.append(stop - start)

    def find(self, sub, start=None, stop=None):  # type: ignore[no-untyped-def,override]
        self._note(start, stop)
        return super().find(sub, start, stop)

    def index(self, sub, start=None, stop=None):  # type: ignore[no-untyped-def,override]
        self._note(start, stop)
        return super().index(sub, start, stop)


class _MatchSpy:
    """Stands in for the terminator pattern and records how far each match ran."""

    def __init__(self, pattern: re.Pattern[bytes], table: _ScanSpy) -> None:
        self._pattern = pattern
        self._table = table

    def search(self, names: bytes, pos: int = 0) -> re.Match[bytes] | None:
        found = self._pattern.search(names, pos)
        self._table.scans.append((len(names) if found is None else found.end()) - pos)
        return found


def test_long_name_lookup_scans_only_its_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A NUL-terminated entry (the Windows .lib spelling) before a long tail with no
    # newline: a search for the newline alone runs to the table's end for every
    # member, 70 s to list a 63 MiB archive of 50 000 members. Every search the
    # lookup makes, by bytes method or by the module's pattern, is recorded.
    table = _ScanSpy(b"\0a.o\0" + b"x" * (1 << 20))
    table.scans = []
    monkeypatch.setattr(ar_module, "_NAME_END", _MatchSpy(ar_module._NAME_END, table))
    assert ArReader._short_name(b"/1", table, 0) == (b"a.o", "gnu", True)
    assert table.scans, "the lookup made no search the test can see"
    assert all(scan <= 16 for scan in table.scans), table.scans


def test_blank_fields(tmp_path: Path) -> None:
    raw = bytearray(_ar((b"x.txt/", b"data")))
    raw[8 + 16 : 8 + 48] = b" " * 32  # mtime, uid, gid, mode
    with open_archive(_archive(tmp_path, bytes(raw))) as reader:
        (member,) = reader.members()
        assert (member.modified, member.uid, member.gid, member.mode) == (None,) * 4
        assert reader.read("x.txt") == b"data"


def test_an_empty_archive(tmp_path: Path) -> None:
    with open_archive(_archive(tmp_path, b"!<arch>\n")) as reader:
        assert reader.members() == []
        assert "ar.dialect" not in reader.info.extra


# Every symbol-table spelling, as a name field and, for the BSD ones, as a #1/ name in
# the data area (the only way the two longest fit).
_SYMBOL_TABLES = [
    ((b"/", b"\0" * 4), "gnu"),
    ((b"/SYM64/", b"\0" * 8), "gnu"),
    # Windows libraries: the ARM64EC symbols, and a hash map in the Windows 11 SDK's.
    ((b"/<ECSYMBOLS>/", b"\0" * 4), "gnu"),
    ((b"/<XFGHASHMAP>/", b"\0" * 4), "gnu"),
    ((b"__.SYMDEF", b"\0" * 4), "bsd"),
    ((b"__.SYMDEF SORTED", b"\0" * 4), "bsd"),
    ((b"__.SYMDEF_64", b"\0" * 4), "bsd"),
] + [
    ((b"#1/%d" % len(name), name + b"\0" * 4), "bsd")
    for name in (
        b"__.SYMDEF",
        b"__.SYMDEF SORTED",
        b"__.SYMDEF_64",
        b"__.SYMDEF_64 SORTED",
    )
]


@pytest.mark.parametrize(
    ("table", "dialect"), _SYMBOL_TABLES, ids=[t[0].decode() for t, _ in _SYMBOL_TABLES]
)
def test_a_symbol_table_is_skipped_and_names_the_dialect(
    tmp_path: Path, table: tuple[bytes, bytes], dialect: str
) -> None:
    data = _ar(table, (b"x.txt" + (b"/" if dialect == "gnu" else b""), b"data"))
    with open_archive(_archive(tmp_path, data)) as reader:
        assert [m.name for m in reader.members()] == ["x.txt"]
        assert reader.info.extra["ar.symbol_table"] is True
        assert reader.info.extra["ar.dialect"] == dialect


def test_a_name_that_is_not_utf8_follows_encoding(tmp_path: Path) -> None:
    """ar declares no name encoding, so ``encoding=`` replaces the escape fallback."""
    path = _archive(tmp_path, _ar((b"caf\xe9.txt/", b"data")))
    with open_archive(path) as reader:
        assert [m.name for m in reader.members()] == ["caf\udce9.txt"]
    with open_archive(
        path, config=ArchiveyConfig(fallback_encoding="latin-1")
    ) as reader:
        assert [m.name for m in reader.members()] == ["café.txt"]


def test_fields_padded_on_the_left(tmp_path: Path) -> None:
    """GNU ar reads numbers with strtol, which skips leading blanks."""
    header = b"x.txt/".ljust(16) + b"7".rjust(12) + b"0".rjust(6) + b"0".rjust(6)
    header += b"644".rjust(8) + b"4".rjust(10) + b"`\n"
    with open_archive(_archive(tmp_path, b"!<arch>\n" + header + b"data")) as reader:
        (member,) = reader.members()
        assert (member.size, member.mode) == (4, 0o644)
        assert member.modified is not None
        assert member.modified.timestamp() == 7
        assert reader.read("x.txt") == b"data"


def test_a_missing_last_pad_byte_is_harmless(tmp_path: Path) -> None:
    data = _ar((b"odd/", b"abc"))
    with open_archive(_archive(tmp_path, data[:-1])) as reader:
        assert reader.read("odd") == b"abc"


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_cut_archive_keeps_the_members_before_the_cut(
    tmp_path: Path, pipe: bool
) -> None:
    data = (DATA / "gnu.a").read_bytes()
    cut = data[: data.index(CONTENT["odd.bin"][:64]) + 500]
    source = _Pipe(cut) if pipe else _archive(tmp_path, cut)
    names = []
    with (
        open_archive_or_pipe(source, pipe=pipe) as reader,
        pytest.raises(TruncatedError),
    ):
        for member, stream in reader.stream_members():
            names.append(member.name)
            assert stream is not None
            stream.read()
    assert names == ["a.txt", "odd.bin"]


@pytest.mark.parametrize("sized", [True, False], ids=["sized", "unsized"])
def test_a_cut_inside_a_long_member_raises_while_listing(sized: bool) -> None:
    """A long skip that seeks checks that its end exists, also on a seekable source
    whose size is not known: the cut is found while listing, not at the next header,
    where the end of the source would read as the end of the archive."""
    data = _ar((b"small/", b"abc"), (b"big/", bytes(200_000)))[:-100_000]
    # ShortReadBytesIO is a stream type whose size archivey does not know.
    source = io.BytesIO(data) if sized else ShortReadBytesIO(data, max_chunk=1 << 20)
    with (
        open_archive(source) as reader,
        pytest.raises(TruncatedError, match="ends at offset 100132"),
    ):
        reader.members()


def test_damaged_headers(tmp_path: Path) -> None:
    good = _ar((b"x.txt/", b"data"))

    def opened(data: bytes) -> None:
        with open_archive(_archive(tmp_path, data), format=AR) as reader:
            reader.members()

    with pytest.raises(TruncatedError, match="empty"):
        opened(b"")
    with pytest.raises(TruncatedError, match="magic"):
        opened(b"!<ar")
    with pytest.raises(CorruptionError, match="No ar magic"):
        opened(b"!<arch>X" + good[8:])
    with pytest.raises(TruncatedError, match="header"):
        opened(good[:30])
    with pytest.raises(CorruptionError, match="No ar member header"):
        opened(good[:66] + b"xx" + good[68:])
    with pytest.raises(CorruptionError, match="size field"):
        opened(good[:56] + b"x" + good[57:])
    with pytest.raises(CorruptionError, match="long-name table"):
        opened(_ar((b"/0", b"data")))
    with pytest.raises(CorruptionError, match="past the"):
        opened(_ar((b"//", b"name/\n"), (b"/40", b"data")))
    with pytest.raises(CorruptionError, match="second long-name table"):
        opened(_ar((b"//", b"a/\n"), (b"//", b"b/\n")))
    with pytest.raises(CorruptionError, match="a name of 99 bytes"):
        opened(_ar((b"#1/99", b"short")))
    with pytest.raises(CorruptionError, match="a name of 65537 bytes"):
        opened(_ar((b"#1/65537", b"x" * 70_000)))
    with pytest.raises(CorruptionError, match="the name length is blank"):
        opened(_ar((b"#1/", b"short")))
    with pytest.raises(CorruptionError, match="mode field"):
        opened(_ar((b"x/", b"data")).replace(b"644 ", b"648 ", 1))
    with pytest.raises(CorruptionError, match="size field"):
        opened(_ar((b"x/", b"data")).replace(b"4         `", b"-4        `", 1))
    with pytest.raises(CorruptionError, match="no name"):
        opened(_ar((b"", b"data")))


def test_the_name_table_is_charged_to_max_metadata_bytes(tmp_path: Path) -> None:
    data = _ar((b"//", b"a-long-member-name.txt/\n"), (b"/0", b"data"))
    path = _archive(tmp_path, data)

    def config(limit: int | None) -> archivey.ArchiveyConfig:
        limits = archivey.config.ListingLimits(max_metadata_bytes=limit)
        return archivey.ArchiveyConfig(listing_limits=limits)

    with pytest.raises(ResourceLimitError, match="max_metadata_bytes=10"):
        open_archive(path, config=config(10))
    # The table and the member each fit the limit alone but not together: the
    # table is charged to the same total as the listed member, so the walk that
    # lists the member is refused. A separate budget for the table would list it.
    table = len(b"a-long-member-name.txt/\n")
    with open_archive(path) as reader:
        reader.members()
        member = reader._resource_usage().listing_metadata_bytes
    limit = table + member - 1
    assert max(table, member) <= limit
    reader = open_archive(path, config=config(limit))
    with reader, pytest.raises(ResourceLimitError, match=f"max_metadata_bytes={limit}"):
        reader.members()
    for limit in (None, 1024):
        with open_archive(path, config=config(limit)) as reader:
            assert reader.read("a-long-member-name.txt") == b"data"


def test_a_time_past_the_datetime_range(tmp_path: Path) -> None:
    raw = bytearray(_ar((b"x/", b"data")))
    raw[8 + 16 : 8 + 28] = b"999999999999"
    with open_archive(_archive(tmp_path, bytes(raw))) as reader:
        (member,) = reader.members()
        assert member.modified is None
        codes = [d.code for d in member.diagnostics]
        assert codes == [DiagnosticCode.MEMBER_TIMESTAMP_INVALID]


def test_the_reader_is_a_sequential_reader() -> None:
    assert issubclass(ArReader, SequentialReader)


def _ar_header(name: bytes, size: int) -> bytes:
    return (
        name.ljust(16)
        + b"0".ljust(12)
        + b"0".ljust(6)
        + b"0".ljust(6)
        + b"644".ljust(8)
        + str(size).encode().ljust(10)
        + b"`\n"
    )


@pytest.mark.parametrize(
    ("member", "fmt"),
    [(b"//", AR), (b"debian-binary", DEB)],
    ids=["long-name-table", "debian-binary"],
)
@pytest.mark.parametrize("pipe", [False, True], ids=["bytesio", "pipe"])
def test_streaming_header_size_does_not_drive_the_allocation(
    member: bytes, fmt: archivey.ArchiveFormat, pipe: bool
) -> None:
    """A streaming walk reads a header member the archive sizes (the ``//`` table,
    ``debian-binary``) in steps, so a 1 KB archive that declares 60 MiB is not
    given 60 MiB of memory before it is found cut. Before the fix the walk asked
    its stream for the declared size in one read, which peaked at 60 MiB from a
    ``BytesIO`` and 120 MiB from a pipe."""
    declared = 60 * 2**20
    data = b"!<arch>\n" + _ar_header(member, declared) + b"x" * 1000
    source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)

    def walk() -> None:
        with (
            pytest.raises(TruncatedError),
            open_archive_or_pipe(
                source, format=fmt, **open_mode(source, streaming=True)
            ) as reader,
        ):
            for _member, _stream in reader.stream_members():
                pass

    peak = traced_peak(walk)
    assert peak < 8 * 2**20, f"peak {peak} bytes for a {len(data)}-byte archive"


def _header(
    name: bytes,
    data: bytes,
    *,
    mtime: bytes = b"0",
    uid: bytes = b"0",
    gid: bytes = b"0",
    mode: bytes = b"644",
) -> bytes:
    """One member, each numeric field written as given."""
    return (
        name.ljust(16)
        + mtime.ljust(12)
        + uid.ljust(6)
        + gid.ljust(6)
        + mode.ljust(8)
        + str(len(data)).encode().ljust(10)
        + b"`\n"
        + data
        + b"\n" * (len(data) & 1)
    )


def test_the_numeric_fields_are_decimal_and_the_mode_octal(tmp_path: Path) -> None:
    data = b"!<arch>\n" + _header(
        b"x.txt/",
        b"data",
        mtime=b"1000000000",
        uid=b"1000",
        gid=b"100",
        mode=b"12345670",
    )
    with open_archive(_archive(tmp_path, data)) as reader:
        (member,) = reader.members()
        assert (member.uid, member.gid) == (1000, 100)
        # Every octal digit is valid; the mode keeps its permission bits only.
        assert member.mode == 0o12345670 & 0o7777
        assert member.modified == datetime.fromtimestamp(1_000_000_000, UTC)
        assert member.modified.tzinfo is UTC
        assert (member.size, member.raw_name) == (4, b"x.txt")


@pytest.mark.parametrize("what", ["mtime", "uid", "gid", "mode"])
def test_a_bad_numeric_field_names_the_field_and_the_header(
    tmp_path: Path, what: str
) -> None:
    data = (
        b"!<arch>\n" + _header(b"a/", b"ab") + _header(b"x/", b"data", **{what: b"1x"})
    )
    with (
        open_archive(_archive(tmp_path, data)) as reader,
        pytest.raises(
            CorruptionError, match=rf"^ar header at offset 70: the {what} field '1x "
        ),
    ):
        reader.members()


def test_a_long_name_keeps_its_raw_name_without_the_slash(tmp_path: Path) -> None:
    data = _ar((b"//", b"a-long-member-name.txt/\n"), (b"/0", b"data"))
    with open_archive(_archive(tmp_path, data)) as reader:
        (member,) = reader.members()
        assert member.raw_name == b"a-long-member-name.txt"
        assert reader.info.extra["ar.dialect"] == "gnu"


def test_a_bsd_name_ending_in_digits_is_not_a_long_name(tmp_path: Path) -> None:
    with open_archive(_archive(tmp_path, _ar((b"x123", b"data")))) as reader:
        assert [m.name for m in reader.members()] == ["x123"]
        assert reader.info.extra["ar.dialect"] == "bsd"


def test_long_name_offsets_at_the_edges_of_the_table(tmp_path: Path) -> None:
    def opened(data: bytes) -> list[str]:
        with open_archive(_archive(tmp_path, data), format=AR) as reader:
            return [m.name for m in reader.members()]

    table = b"ab/\n"
    with pytest.raises(CorruptionError, match="long-name offset 4 is past the 4-byte"):
        opened(_ar((b"//", table), (b"/4", b"data")))
    # An offset that lands on an entry's newline names nothing.
    with pytest.raises(CorruptionError, match="has no name"):
        opened(_ar((b"//", table), (b"/3", b"data")))
    assert opened(_ar((b"//", table), (b"/0", b"data"))) == ["ab"]
    with pytest.raises(CorruptionError, match="names entry 12 of a long-name"):
        opened(_ar((b"/12", b"data")))


# Guarantees from dev-docs/formats/ar.md §Guarantees that the tests above did not check
# on their own, or only for some sources.


def test_a_bsd_name_over_the_cap_is_refused_before_it_is_read(tmp_path: Path) -> None:
    """The cap is checked before the name is read: the archive is cut right after the
    header, so a read would raise ``TruncatedError``. The error names the header's
    offset."""
    data = _ar((b"#1/65537", b"x" * 70_000))[: 8 + 60]
    with (
        pytest.raises(CorruptionError, match="ar header at offset 8: a name of 65537"),
        open_archive(_archive(tmp_path, data), format=AR) as reader,
    ):
        reader.members()


def test_the_extra_keys_say_what_a_streaming_walk_has_seen_so_far() -> None:
    """A symbol table after a file: ``ar.symbol_table`` is False while the walk is on
    the file, and True once the walk has passed the table."""
    data = _ar((b"a.txt/", b"data"), (b"/", b"\0" * 4), (b"b.txt/", b"more"))
    seen = []
    with open_pipe(_Pipe(data)) as reader:
        for member, _stream in reader.stream_members():
            seen.append((member.name, reader.info.extra["ar.symbol_table"]))
            assert reader.info.extra["ar.dialect"] == "gnu"
        assert reader.info.extra["ar.symbol_table"] is True
    assert seen == [("a.txt", False), ("b.txt", True)]


def test_the_name_table_charge_is_released_when_the_walk_ends(tmp_path: Path) -> None:
    """After the walk, a GNU archive whose name comes from the ``//`` table holds the
    same listing metadata as a BSD archive with the same name in the data area: the
    table's charge is gone."""
    name = b"a-long-member-name.txt"
    gnu = _ar((b"//", name + b"/\n"), (b"/0", b"data"))
    bsd = _ar((b"#1/%d" % len(name), name + b"data"))
    usage = []
    for data in (gnu, bsd):
        with open_archive(_archive(tmp_path, data)) as reader:
            assert [m.name for m in reader.members()] == [name.decode()]
            usage.append(reader._resource_usage().listing_metadata_bytes)
    assert usage[0] == usage[1]


def test_a_bsd_name_of_exactly_the_cap_is_read(tmp_path: Path) -> None:
    """The cap refuses a name *over* 64 KiB: one of exactly 64 KiB is read."""
    name = b"n" * (64 * 1024)
    data = _ar((b"#1/%d" % len(name), name + b"data"))
    with open_archive(_archive(tmp_path, data), format=AR) as reader:
        assert [m.name for m in reader.members()] == [name.decode()]
        assert reader.read(name.decode()) == b"data"


def test_the_name_table_is_charged_before_it_is_read(tmp_path: Path) -> None:
    """A ``//`` table over ``max_metadata_bytes`` in an archive cut right after its
    header: a read first would raise ``TruncatedError``, the charge first raises
    ``ResourceLimitError``."""
    data = _ar((b"//", b"a-long-member-name.txt/\n" * 100))[: 8 + 60]
    limits = archivey.config.ListingLimits(max_metadata_bytes=100)
    config = archivey.ArchiveyConfig(listing_limits=limits)
    with (
        pytest.raises(ResourceLimitError, match="max_metadata_bytes=100"),
        open_archive(_archive(tmp_path, data), format=AR, config=config) as reader,
    ):
        reader.members()


@pytest.mark.parametrize("pipe", [False, True], ids=["seekable", "pipe"])
@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gz"])
def test_a_magic_only_archive_is_valid(pipe: bool, compressed: bool) -> None:
    data = b"!<arch>\n"
    data = gzip.compress(data) if compressed else data
    with open_archive_or_pipe(
        _Pipe(data) if pipe else io.BytesIO(data), pipe=pipe
    ) as reader:
        report = reader.members_report()
        assert report.error is None
        assert list(report) == []
        assert "ar.dialect" not in reader.info.extra


@pytest.mark.parametrize(
    ("table", "dialect"),
    [((b"/", b"\0" * 4), "gnu"), ((b"#1/9", b"__.SYMDEF" + b"\0" * 4), "bsd")],
    ids=["gnu", "bsd"],
)
def test_a_symbol_table_alone_lists_nothing_but_names_the_dialect(
    tmp_path: Path, table: tuple[bytes, bytes], dialect: str
) -> None:
    """Zero listed members is not the same as no dialect evidence."""
    with open_archive(_archive(tmp_path, _ar(table))) as reader:
        assert reader.members() == []
        assert reader.info.extra["ar.dialect"] == dialect


def test_archive_text_in_a_refusal_is_escaped_once() -> None:
    with pytest.raises(archivey.ArchiveyError) as info:
        ar_module._field(b"\x1b[2K", 10, "size", 8)
    message = info.value.message
    assert "\x1b" not in message
    assert "\\x1b" in message and "\\\\x1b" not in message, message


def test_a_quote_in_a_header_field_does_not_hide_where_it_ends() -> None:
    """``quoted()`` picks the delimiter, so a ``'`` in the field is not read as its
    end, and a non-ASCII byte shows as its octet rather than as a letter."""
    with pytest.raises(archivey.ArchiveyError) as info:
        ar_module._field(b"1'x\xe9", 10, "size", 8)
    assert '"1\'x\\xe9"' in info.value.message, info.value.message


@pytest.mark.parametrize("mode", ["random", "streaming", "pipe"])
def test_a_pass_read_that_raised_keeps_the_bytes_buffered_before_it(mode: str) -> None:
    """The walk's buffer holds a member's first bytes when the source raises on the
    rest: the read raises, and the retry starts with them."""
    data = Random(7).randbytes(300_000)
    source = FailsOnce(_ar((b"a", data), (b"b", b"next")), seekable=mode != "pipe")
    source.arm(at=200_000)
    with open_archive_or_pipe(
        source, streaming=mode == "streaming", pipe=mode == "pipe"
    ) as reader:
        members = reader.stream_members()
        _, stream = next(members)
        assert stream is not None
        got = stream.read(150_000)
        with pytest.raises(OSError, match=FAILED_ONCE):
            stream.read(100_000)
        assert stream.tell() == len(got) == 150_000
        assert got + stream.read() == data
        _, stream = next(members)
        assert stream is not None
        assert stream.read() == b"next"


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("mode", ["random", "streaming", "pipe"])
def test_a_pass_read_of_many_steps_that_raised_keeps_every_step(
    mode: str, compressed: bool
) -> None:
    """The walk serves a read over 64 KiB in steps of it. When a later step raises, the
    steps before it are read again, by a sized retry and by one to the end."""
    data = Random(7).randbytes(600_000)
    raw = _ar((b"a", data), (b"b", b"next"))
    source_bytes = gzip.compress(raw, 1) if compressed else raw
    for size in (300_000, -1):
        for at in range(150_000, 600_000, 50_000):
            source = FailsOnce(source_bytes, seekable=mode != "pipe")
            with open_archive_or_pipe(
                source, streaming=mode == "streaming", pipe=mode == "pipe"
            ) as reader:
                members = reader.stream_members()
                _, stream = next(members)
                assert stream is not None
                got = stream.read(100_000)
                source.arm(at=at)
                while len(got) < len(data):
                    here = stream.tell()
                    assert here == len(got)
                    try:
                        got += stream.read(size)
                    except OSError as error:
                        assert re.search(FAILED_ONCE, str(error))
                        assert stream.tell() == here
                assert got == data
                _, stream = next(members)
                assert stream is not None
                assert stream.read() == b"next"


@pytest.mark.parametrize("streaming", [False, True])
def test_a_source_error_inside_a_header_is_not_a_truncation(streaming: bool) -> None:
    """The walk's buffer ends inside the second header, and the source raises on the
    rest: the listing raises that error, not a cut found in the header's first part."""
    # From Python 3.15 the buffer that detection reads through is the larger one.
    buffer = max(64 * 1024, io.DEFAULT_BUFFER_SIZE)
    first = buffer - 8 - 60 - 20  # the magic, this header, 20 bytes of the next one
    source = FailsOnce(_ar((b"a", bytes(first)), (b"b", b"next")))
    with open_archive(source, streaming=streaming) as reader:
        source.arm(at=buffer)
        with pytest.raises(OSError, match=FAILED_ONCE):
            for _member, stream in reader.stream_members():
                assert stream is not None
                stream.read(1000)
