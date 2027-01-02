"""Members with a plain TAR header are listed on a shorter path. It must not show.

``plain_member`` builds such a member from its 512 bytes, ``TarWalker.plain_run`` takes
them in runs, and in a file on disk it reads their headers by position. These tests list
each archive with that path and without it (``_without``) and compare every field of
every member, the diagnostics and the errors, for a file, a stream, a pipe-like source
and a compressed tar.
"""

from __future__ import annotations

import dataclasses
import gzip
import io
import os
import random
import struct
import tarfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from archivey import (
    ArchiveMember,
    ArchiveyConfig,
    ArchiveyUsageError,
    DiagnosticPolicy,
    ResourceLimitError,
    open_archive,
)
from archivey.config import ListingLimits
from archivey.exceptions import ReadError
from archivey.internal.backends.tar import reader as tar_reader
from archivey.internal.backends.tar.parser import with_fixed_checksum
from archivey.internal.backends.tar.plain import plain_member
from archivey.internal.base_reader import BaseArchiveReader


def _without(m: pytest.MonkeyPatch) -> None:
    m.setattr(tar_reader, "plain_member", lambda block, offset: None)


def _fields(member: ArchiveMember) -> dict[str, object]:
    """Every field, private ones too, but the reader's own id and the reports, which
    ``_listing`` compares by code."""
    skip = {"_archive_id", "_diagnostics", "link_target_member"}
    out = {
        f.name: getattr(member, f.name)
        for f in dataclasses.fields(member)
        if f.name not in skip
    }
    out["codes"] = [d.code for d in member.diagnostics]
    return out


def _listing(
    source: Any, config: ArchiveyConfig | None, *, streaming: bool = False
) -> list[object]:
    """What a listing of ``source`` gives, or a pass with each member's data."""
    seen: list[object] = []
    try:
        with open_archive(source, streaming=streaming, config=config) as ar:
            if streaming:
                # Seen as they come: an error keeps the members before it.
                try:
                    for member, stream in ar.stream_members():
                        seen.append(_fields(member))
                        seen.append(None if stream is None else stream.read())
                except Exception as exc:  # noqa: BLE001 - compared below
                    seen.append((type(exc).__name__, str(exc)))
            else:
                report = ar.members_report()
                seen += [_fields(member) for member in report.members]
                seen.append((type(report.error).__name__, str(report.error)))
            counts = ar.diagnostics.counts
            seen.append(sorted((c.value, n) for c, n in counts.items()))
    except Exception as exc:  # noqa: BLE001 - the error is what is compared
        seen.append((type(exc).__name__, str(exc)))
    return seen


def _outcome(
    data: bytes, path: Path, config: ArchiveyConfig | None = None
) -> list[list[object]]:
    path.write_bytes(data)
    return [
        _listing(path, config),
        _listing(io.BytesIO(data), config),
        _listing(io.BytesIO(data), config, streaming=True),
        # The gzip header holds the time, and a listing of data that is no TAR shows it.
        _listing(io.BytesIO(gzip.compress(data, 1, mtime=0)), config),
    ]


def _same_without(
    data: bytes,
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: ArchiveyConfig | None = None,
) -> list[list[object]]:
    fast = _outcome(data, path, config)
    with monkeypatch.context() as m:
        _without(m)
        assert fast == _outcome(data, path, config)
    return fast


def _header(
    name: bytes = b"a/b.txt",
    *,
    size: int = 5,
    kind: bytes = b"0",
    fields: dict[int, bytes] | None = None,
    gnu: bool = False,
    checksum: bytes | None = None,
) -> bytes:
    """One header block, with ``fields`` written over it at their offsets."""
    block = bytearray(512)

    def put(at: int, value: bytes) -> None:
        block[at : at + len(value)] = value

    put(0, name)
    put(100, b"0000644\0" + b"0001750\0" + b"0000144\0")
    put(124, b"%011o\0" % size)
    put(136, b"%011o\0" % 1_700_000_000)
    put(156, kind)
    put(257, b"ustar  \0" if gnu else b"ustar\x0000")
    put(265, b"davi")
    put(297, b"users")
    if not gnu:
        put(329, b"0000000\0" + b"0000000\0")
    for at, value in (fields or {}).items():
        put(at, value)
    if checksum is None:
        return with_fixed_checksum(bytes(block))
    put(148, checksum)
    return bytes(block)


def _entry(header: bytes, data: bytes = b"hello") -> bytes:
    return header + data + bytes(-len(data) % 512)


def _plain(i: int) -> bytes:
    data = b"x" * (i % 3 * 300)
    return _entry(_header(b"p%d" % i, size=len(data)), data)


_END = bytes(1024)

#: Headers that differ from a plain one in one thing each, with whether the short path
#: takes them.
_ODD: dict[str, tuple[bytes, bool]] = {
    "plain": (_header(), True),
    "gnu": (_header(gnu=True), True),
    "blanks around the size": (_header(fields={124: b"         5 \0"}), True),
    "no nul after the size": (_header(fields={124: b"000000000005"}), True),
    "checksum with two blanks": (
        _header(checksum=b"%6o\0 " % sum(_header(checksum=b" " * 8))),
        True,
    ),
    "no owner names": (_header(fields={265: bytes(4), 297: bytes(5)}), True),
    "bytes after the owner's nul": (_header(fields={265: b"davi\0x"}), True),
    "device numbers on a file": (_header(fields={329: b"junk"}), True),
    "wide mode": (_header(fields={100: b"0100644\0"}), True),
    "base-256 uid": (_header(fields={108: b"\x80" + struct.pack(">xxxI", 9)}), True),
    "negative time": (_header(fields={136: b"\xff" * 12}), True),
    "full name field": (_header(b"n" * 100), True),
    "parent": (_header(b"../a"), True),
    "control": (_header(b"a\x1bb\n"), True),
    "folder": (_header(b"d/", size=0, kind=b"5"), True),
    "folder, no slash": (_header(b"d", size=0, kind=b"5"), False),
    "folder, two slashes": (_header(b"d//", size=0, kind=b"5"), False),
    "folder with a size": (_header(b"d/", size=5, kind=b"5"), False),
    "file named as a folder": (_header(b"d/"), False),
    "old type": (_header(kind=b"\0"), False),
    "contiguous": (_header(kind=b"7"), False),
    "unknown type": (_header(kind=b"Q"), False),
    "symlink": (_header(size=0, kind=b"2", fields={157: b"target"}), False),
    "hard link": (_header(size=0, kind=b"1", fields={157: b"p0"}), False),
    "fifo": (_header(size=0, kind=b"6"), False),
    "device": (_header(size=0, kind=b"3"), False),
    "volume label": (_header(size=0, kind=b"V", gnu=True), False),
    "link name on a file": (_header(fields={157: b"x"}), False),
    "tail after the link name's nul": (_header(fields={158: b"x"}), False),
    "prefix": (_header(fields={345: b"dir"}), False),
    "tail after the prefix's nul": (_header(fields={346: b"x"}), False),
    "gnu prefix bytes": (_header(gnu=True, fields={345: b"14\0"}), False),
    "padding": (_header(fields={500: b"x"}), False),
    "v7": (_header(fields={257: bytes(8)}), False),
    "other version": (_header(fields={263: b"  "}), False),
    "nul version": (_header(fields={263: b"\0\0"}), False),
    "empty name": (_header(b""), False),
    "name tail": (_header(b"a\0b"), False),
    "size tail": (_header(fields={124: b"5\0junk"}), False),
    "base-256 size": (_header(fields={124: b"\x80" + bytes(10) + b"\5"}), False),
    "size not octal": (_header(fields={124: b"00000000008\0"}), False),
    "size of two numbers": (_header(fields={124: b"0000005 0005"}), False),
    "no size": (_header(fields={124: bytes(12)}), False),
    "no time": (_header(fields={136: bytes(12)}), False),
    "blank time": (_header(fields={136: b" " * 12}), False),
    "tab time": (_header(fields={136: b"\t" * 12}), False),
    "blank time, then a letter": (_header(fields={136: b" \0t" + bytes(9)}), False),
    "blank time, then a tab": (_header(fields={136: b" \0\t" + bytes(9)}), False),
    "blank time, then a number": (_header(fields={136: b"\0 \0" + b"7" * 9}), False),
    "base-256 time zero": (_header(fields={136: b"\x80" + bytes(11)}), True),
    "blank, digit, letter in the time": (
        _header(fields={136: b" 5x" + bytes(9)}),
        False,
    ),
    "time zero, then a letter": (_header(fields={136: b"0\0t" + bytes(9)}), True),
    "size after a tab": (_header(fields={124: b"\t" + b"0" * 9 + b"5\0"}), False),
    "size tail of one letter": (_header(fields={124: b"5\0t" + bytes(9)}), False),
    "time zero": (_header(fields={136: b"0" * 11}), True),
    "time out of range": (_header(fields={136: b"\x80\x7f" + b"\xff" * 10}), False),
    "mode not a number": (_header(fields={100: b"abc"}), False),
    "no mode": (_header(fields={100: bytes(8)}), True),
    "utf-8 name": (_header("é".encode()), False),
    "latin-1 name": (_header(b"\xe9"), False),
    "utf-8 owner": (_header(fields={265: "é\0\0".encode()}), False),
    "latin-1 group": (_header(fields={297: b"\xe9"}), False),
    "leading slash": (_header(b"/a"), False),
    "double slash": (_header(b"a//b"), False),
    "dot": (_header(b"./a"), False),
    "inner dot": (_header(b"a/./b"), False),
    "last dot": (_header(b"a/."), False),
    "only dot": (_header(b"."), False),
    "root folder": (_header(b"./", size=0, kind=b"5"), False),
    "backslash": (_header(b"a\\b"), False),
    "wrong checksum": (_header(checksum=b"000001\0 "), False),
    "checksum not a number": (_header(checksum=b"zzzzzz\0 "), False),
}


@pytest.mark.parametrize("what", _ODD)
def test_a_header_lists_the_same(
    what: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alone, and among plain ones."""
    header, is_plain = _ODD[what]
    assert (plain_member(header, 0) is not None) == is_plain
    odd = header + (b"hello" + bytes(507) if b"5" in header[124:136] else b"")
    around = [_plain(i) for i in range(6)]
    for data in (odd + _END, b"".join([*around[:3], odd, *around[3:], _END])):
        for config in (None, ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)):
            _same_without(data, tmp_path / "x.tar", monkeypatch, config)


def test_the_signed_checksum_is_not_plain() -> None:
    header = bytearray(_header(fields={265: b"davi\0\xe9"}))
    unsigned = int(bytes(header[148:154]), 8)
    assert plain_member(bytes(header), 0) is not None
    header[148:156] = b"%06o\0 " % (unsigned - 256)
    assert plain_member(bytes(header), 0) is None


def test_the_largest_byte_sum_a_plain_header_can_have() -> None:
    """The checksum test takes the sum modulo 65521, so it must stay below that."""
    free = {
        100: b"\xff" * 24,
        136: b"\xff" * 12,
        265: b"~\0" + b"\xff" * 30,
        297: b"~\0" + b"\xff" * 30,
        329: b"\xff" * 16,
    }
    header = _header(b"~" * 100, fields=free)
    assert sum(header) < 65521
    # Every byte at its largest, the ones the other tests hold down included.
    assert 100 * 0x7F + 12 * 0x39 + (24 + 12 + 8 + 64 + 16) * 0xFF + 2000 < 65521


def test_a_byte_of_the_link_name_is_never_plain() -> None:
    """The bound above does not count them. The general path reads past the first NUL
    only for the checksum, and lists such a member the same."""
    assert plain_member(_header(b"f"), 0) is not None
    for at in range(157, 257):
        assert plain_member(_header(b"f", fields={at: b"\xff"}), 0) is None, at


def test_a_checksum_wrong_by_the_modulus_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Free bytes, and the link name's after its first NUL, bring the sum past 65521."""
    forged = bytearray(
        _header(
            b"\x7f" * 100,
            fields={
                100: (b"\x80" + b"\xff" * 7) * 3,
                136: b"\xff" * 12,
                158: b"\xff" * 99,
                265: b"\0" + b"\xff" * 31,
                297: b"\0" + b"\xff" * 31,
                329: b"\xff" * 16,
            },
        )
    )
    total = sum(forged) - sum(forged[148:156]) + 8 * 0x20
    assert total >= 65521
    forged[148:156] = b"%06o\0 " % (total - 65521)
    assert plain_member(bytes(forged), 0) is None
    listed = _same_without(
        _plain(0) + bytes(forged) + _plain(1) + _END, tmp_path / "x.tar", monkeypatch
    )
    assert "CorruptionError" in str(listed[0])


@pytest.mark.parametrize(
    "fmt", [tarfile.USTAR_FORMAT, tarfile.GNU_FORMAT, tarfile.PAX_FORMAT]
)
def test_extended_headers_among_plain_ones(
    fmt: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Long names, PAX records and, in PAX, global records, which apply to every
    member after them."""
    buf = io.BytesIO()
    with tarfile.open(
        fileobj=buf, mode="w", format=fmt, pax_headers={"comment": "all"}
    ) as tf:
        for i in range(20):
            name = f"f{i}" if i % 5 else "d/" * 60 + f"f{i}"
            info = tarfile.TarInfo(name)
            info.size = i * 100
            info.mtime = i if i % 7 or fmt != tarfile.PAX_FORMAT else i + 0.5  # type: ignore[assignment]
            tf.addfile(info, io.BytesIO(b"y" * info.size))
    _same_without(buf.getvalue(), tmp_path / "x.tar", monkeypatch)


def test_a_global_header_after_plain_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = b"17 uname=somebody\n"
    record = b"%d%s" % (len(record), record[2:])
    glob = _entry(_header(b"g", size=len(record), kind=b"g"), record)
    data = _plain(0) + _plain(1) + glob + _plain(2) + _plain(3) + _END
    listed = _same_without(data, tmp_path / "x.tar", monkeypatch)[0]
    names = [m["uname"] for m in listed if isinstance(m, dict)]
    assert names == ["davi", "davi", "somebody", "somebody"]


def test_a_cut_archive_lists_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"".join(_plain(i) for i in range(6)) + _END
    for end in range(0, len(data), 171):
        _same_without(data[:end], tmp_path / "x.tar", monkeypatch)


@pytest.mark.parametrize("at", range(0, 512, 64))
def test_flipped_bits_in_a_header_list_the_same(
    at: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the checksum left wrong, and with it made right again."""
    data = b"".join(_plain(i) for i in range(4)) + _END
    start = 2 * 512 + 512  # the third member's header
    assert data[start : start + 2] == b"p2"
    rng = random.Random(at)
    for byte in range(at, at + 64):
        damaged = bytearray(data)
        damaged[start + byte] ^= 1 << rng.randrange(8)
        fixed = bytearray(damaged)
        fixed[start : start + 512] = with_fixed_checksum(
            bytes(fixed[start : start + 512])
        )
        for each in (damaged, fixed):
            _same_without(bytes(each), tmp_path / "x.tar", monkeypatch)


@pytest.mark.parametrize("cap", ["members", "metadata"])
@pytest.mark.parametrize("limit", [1, 10, 255, 256, 257, 300])
def test_a_listing_limit_stops_at_the_same_member(
    cap: str, limit: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"".join(_entry(_header(b"f%03d" % i)) for i in range(300)) + _END
    # Name twice, owner names and the type.
    limits = (
        ListingLimits(max_members=limit)
        if cap == "members"
        else ListingLimits(max_metadata_bytes=limit * 18)
    )
    fast = _same_without(
        data, tmp_path / "x.tar", monkeypatch, ArchiveyConfig(listing_limits=limits)
    )
    for listing in fast:
        assert (ResourceLimitError.__name__ in str(listing)) == (limit < 300)


def _runs(m: pytest.MonkeyPatch) -> list[tuple[int, bool]]:
    """The length of each run the walk yields, and whether it was listed at once."""
    runs: list[tuple[int, bool]] = []
    real = BaseArchiveReader._register_run

    def spy(self: BaseArchiveReader, position: int, run: list[ArchiveMember]) -> bool:
        whole = real(self, position, run)
        runs.append((len(run), whole))
        return whole

    m.setattr(BaseArchiveReader, "_register_run", spy)
    return runs


def test_a_long_listing_comes_in_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "x.tar"
    path.write_bytes(b"".join(_plain(i) for i in range(600)) + _END)
    runs = _runs(monkeypatch)
    with open_archive(path) as ar:
        members = ar.members()
        assert [m.name for m in members] == [f"p{i}" for i in range(600)]
        assert ar.get("p599") is members[599]
        assert ar.read(members[500]) == b"x" * 600
    # The first member, read at open, is a step of its own.
    assert runs == [(256, True), (256, True), (87, True)]


@pytest.mark.skipif(not hasattr(os, "pread"), reason="no os.pread on this platform")
def test_headers_in_a_file_are_read_by_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From wherever the archive starts in the caller's file, and without a report
    lost: with ``on_source_read`` the source reads them itself."""
    path = tmp_path / "x.tar"
    path.write_bytes(b"before" + b"".join(_plain(i) for i in range(50)) + _END)
    reads: list[tuple[int, int]] = []
    real = os.pread

    def pread(fd: int, n: int, at: int) -> bytes:
        reads.append((n, at))
        return real(fd, n, at)

    monkeypatch.setattr(os, "pread", pread)
    with path.open("rb") as f:
        f.seek(6)
        with open_archive(f) as ar:
            members = ar.members()
        assert [m.name for m in members] == [f"p{i}" for i in range(50)]
        assert len(reads) == 50  # not the first header, but the end marker
        assert {n for n, _ in reads} == {512}

        reads.clear()
        seen: list[int] = []
        f.seek(6)
        with open_archive(f, on_source_read=lambda event: seen.append(1)) as ar:
            assert len(ar.members()) == 50
        assert reads == []
        assert seen


@pytest.mark.skipif(not hasattr(os, "pread"), reason="no os.pread on this platform")
def test_a_failing_positioned_read_goes_through_the_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "x.tar"
    path.write_bytes(b"".join(_plain(i) for i in range(50)) + _END)
    real = os.pread
    calls = iter(range(10**6))

    def pread(fd: int, n: int, at: int) -> bytes:
        if next(calls) % 7 == 3:
            raise OSError(5, "Input/output error")
        return real(fd, n, at)

    monkeypatch.setattr(os, "pread", pread)
    with open_archive(path) as ar:
        assert [m.name for m in ar.members()] == [f"p{i}" for i in range(50)]


@pytest.mark.skipif(not hasattr(os, "pread"), reason="no os.pread on this platform")
def test_a_file_closed_during_a_run_is_not_read_as_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The descriptor's number can name another file by then: nothing read from it is
    listed."""
    path = tmp_path / "x.tar"
    path.write_bytes(b"".join(_plain(i) for i in range(50)) + _END)
    f = path.open("rb")
    real = os.pread
    calls = iter(range(10**6))

    def pread(fd: int, n: int, at: int) -> bytes:
        data = real(fd, n, at)
        if next(calls) == 5:
            f.close()
            monkeypatch.setattr(os, "pread", lambda fd, n, at: _header(b"other"))
        return data

    with open_archive(f) as ar:
        monkeypatch.setattr(os, "pread", pread)
        with pytest.raises(ArchiveyUsageError):
            ar.members()


def _interrupted(real: Callable[..., Any], at: int) -> Callable[..., Any]:
    calls = iter(range(10**6))

    def stopping(*args: Any) -> Any:
        if next(calls) == at:
            raise KeyboardInterrupt
        return real(*args)

    return stopping


@pytest.mark.parametrize("at", [0, 100, 255, 256, 400])
@pytest.mark.parametrize("where", ["build", "register"])
def test_an_interrupt_loses_nothing(
    at: int, where: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "x.tar"
    path.write_bytes(b"".join(_plain(i) for i in range(600)) + _END)
    with open_archive(path) as ar:
        with monkeypatch.context() as m:
            if where == "build":
                m.setattr(tar_reader, "plain_member", _interrupted(plain_member, at))
            else:
                real = BaseArchiveReader._register_run
                m.setattr(
                    BaseArchiveReader, "_register_run", _interrupted(real, at // 200)
                )
            with pytest.raises(KeyboardInterrupt):
                ar.members()
        members = ar.members()
        assert [m.name for m in members] == [f"p{i}" for i in range(600)]
        assert [m._member_id for m in members] == list(range(600))
        assert ar.read("p599") == b"x" * 600
        assert not ar.diagnostics.counts


def test_a_source_that_fails_once_lists_on_the_next_call() -> None:
    data = b"".join(_plain(i) for i in range(600)) + _END

    class Flaky(io.BytesIO):
        fail = False

        def read(self, n: int | None = -1, /) -> bytes:
            if self.fail and self.tell() > len(data) // 2:
                self.fail = False
                raise OSError("once")
            return super().read(n)

    source = Flaky(data)
    with open_archive(source) as ar:
        source.fail = True
        with pytest.raises((OSError, ReadError)):
            ar.members()
        assert [m.name for m in ar.members()] == [f"p{i}" for i in range(600)]


def _passes(ar: Any) -> Iterator[tuple[str, bytes]]:
    for member, stream in ar.stream_members():
        yield member.name, b"" if stream is None else stream.read()


@pytest.mark.parametrize("compressed", [False, True])
def test_a_pass_left_part_way_then_a_listing(compressed: bool, tmp_path: Path) -> None:
    """Reads move the walk's stream between the two kinds of step, and an extended
    header after a run is read from its own place."""
    long_name = _entry(_header(b"L", size=121, kind=b"L", gnu=True), b"n" * 120 + b"\0")
    pieces = [_plain(i) for i in range(20)]
    pieces[12:12] = [long_name]
    data = b"".join(pieces) + _END
    want = [
        (f"p{i}" if i != 12 else "n" * 120, b"x" * (i % 3 * 300)) for i in range(20)
    ]
    path = tmp_path / "x.tar"
    path.write_bytes(gzip.compress(data) if compressed else data)
    for left_at in (0, 5, 11, 12, 13):
        with open_archive(path) as ar:
            for i, got in enumerate(_passes(ar)):
                assert got == want[i]
                if i == left_at:
                    break
            assert [m.name for m in ar.members()] == [name for name, _ in want]
            assert list(_passes(ar)) == want
            assert [(m.name, ar.read(m)) for m in reversed(ar.members())] == want[::-1]


@pytest.mark.parametrize("cut", ["between members", "inside a header", "inside data"])
def test_a_file_that_grows_after_the_open_lists_the_same(
    cut: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A TAR that is still being written. The walk ends at the size the open saw, so
    the short path reads no header past it either."""
    data = b"".join(_plain(i) for i in range(400)) + _END
    # p0 has no data; p1 has 300 bytes and p2 600.
    at = {
        "between members": 5 * 512 + 1024,
        "inside a header": 700,
        "inside data": 1100,
    }
    path = tmp_path / "x.tar"

    def listing() -> tuple[object, ...]:
        path.write_bytes(data[: at[cut]])
        with open_archive(path) as ar:
            with path.open("ab") as more:
                more.write(data[at[cut] :])
            report = ar.members_report()
            return (
                [_fields(m) for m in report.members],
                (type(report.error).__name__, str(report.error)),
                ar.diagnostics.counts,
            )

    fast = listing()
    with monkeypatch.context() as m:
        _without(m)
        assert fast == listing()
    assert len(fast[0]) < 10  # type: ignore[arg-type]
