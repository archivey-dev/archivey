"""Plain ZIP entries are listed on a shorter path, in runs. It must not show.

``_plain_member`` builds a plain entry's member directly and
``BaseArchiveReader._register_run`` lists a run of them at once. These tests list each
archive with that path and without it (``_without``) and compare every field of every
member, the diagnostics and the errors.
"""

from __future__ import annotations

import dataclasses
import io
import random
import struct
import zipfile
from collections.abc import Callable
from typing import Any

import pytest

from archivey import (
    ArchiveMember,
    ArchiveyConfig,
    DiagnosticPolicy,
    ResourceLimitError,
    open_archive,
)
from archivey.config import ListingLimits
from archivey.internal.backends.zip import reader as zip_reader
from archivey.internal.backends.zip.parser import CentralEntry
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.listing_limits import member_metadata_bytes
from archivey.internal.nesting import NestDraws


def _without(m: pytest.MonkeyPatch) -> None:
    m.setattr(zip_reader, "_plain_member", lambda *args: None)


def _fields(member: ArchiveMember) -> dict[str, object]:
    """Every field, private ones too, but the reader's own id and the reports, which
    ``_outcome`` compares by code."""
    skip = {"_archive_id", "_diagnostics", "link_target_member"}
    out = {
        f.name: getattr(member, f.name)
        for f in dataclasses.fields(member)
        if f.name not in skip
    }
    out["hashes"] = dict(member.hashes)
    out["codes"] = [d.code for d in member.diagnostics]
    return out


def _outcome(data: bytes, config: ArchiveyConfig | None = None) -> list[object]:
    seen: list[object] = []
    for streaming in (False, True):
        try:
            with open_archive(
                io.BytesIO(data), streaming=streaming, config=config
            ) as ar:
                if streaming:
                    # Seen as they come: an error keeps the members before it.
                    members, error = [], None
                    for member, _ in ar.stream_members():
                        seen.append(_fields(member))
                else:
                    report = ar.members_report()
                    members, error = list(report.members), report.error
                seen += [_fields(member) for member in members]
                seen.append((type(error).__name__, str(error)))
                counts = ar.diagnostics.counts
                seen.append(sorted((c.value, n) for c, n in counts.items()))
        except Exception as exc:  # noqa: BLE001 - the error is what is compared
            seen.append((type(exc).__name__, str(exc)))
    return seen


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


_ZIP_COMMAND = (
    b"UT\x05\0\x03" + struct.pack("<I", 1_700_000_000) + b"ux\x0b\0\x01\x04"
    b"\xe8\x03\0\0\x04\x64\0\0\0"
)

Change = Callable[[zipfile.ZipInfo], None]


def _set(**values: object) -> Change:
    def change(info: zipfile.ZipInfo) -> None:
        for name, value in values.items():
            setattr(info, name, value)

    return change


#: Entries that differ from a plain one in one thing each, by what it is.
_ODD: dict[str, tuple[str, Change]] = {
    "plain": ("a/b.txt", _set()),
    "zip command": ("a/b.txt", _set(extra=_ZIP_COMMAND)),
    "time before 1970": (
        "a",
        _set(extra=_ZIP_COMMAND[:8] + b"\xf0" + _ZIP_COMMAND[9:]),
    ),
    "time flags": ("a", _set(extra=_ZIP_COMMAND[:4] + b"\x07" + _ZIP_COMMAND[5:])),
    "no mtime flag": ("a", _set(extra=_ZIP_COMMAND[:4] + b"\x02" + _ZIP_COMMAND[5:])),
    "unknown time flag": (
        "a",
        _set(extra=_ZIP_COMMAND[:4] + b"\x09" + _ZIP_COMMAND[5:]),
    ),
    "owner version": ("a", _set(extra=_ZIP_COMMAND[:13] + b"\x02" + _ZIP_COMMAND[14:])),
    "owner like a zip64 field": (
        "a",
        _set(extra=_ZIP_COMMAND[:15] + b"\x01\0\x04\0" + _ZIP_COMMAND[19:]),
    ),
    "other extra": ("a", _set(extra=b"\x34\x12\x04\0abcd")),
    "short extra": ("a", _set(extra=b"UT\x05")),
    "folder": ("dir/", _set(compress_type=zipfile.ZIP_STORED)),
    "folder, deflated": ("dir/", _set()),
    "folder, zip command": (
        "dir/",
        _set(compress_type=zipfile.ZIP_STORED, extra=_ZIP_COMMAND),
    ),
    "comment": ("a", _set(comment=b"hello")),
    "leading slash": ("/a", _set()),
    "double slash": ("a//b", _set()),
    "dot": ("./a", _set()),
    "inner dot": ("a/./b", _set()),
    "last dot": ("a/.", _set()),
    "only dot": (".", _set()),
    "parent": ("../a", _set()),
    "dotted names": ("a./.b/..c", _set()),
    "backslash": ("a\\b", _set()),
    "backslash, dos": ("a\\b", _set(create_system=0)),
    "control": ("a\x1bb\n", _set()),
    "utf-8": ("é", _set()),
    "bidi": ("a\u202eb", _set()),
    "symlink": ("a", _set(external_attr=0o120777 << 16)),
    "device": ("a", _set(external_attr=0o020666 << 16)),
    "no mode": ("a", _set(external_attr=0)),
    "dos": ("a", _set(create_system=0, external_attr=0x20)),
    "dos folder, no slash": ("a", _set(create_system=0, external_attr=0x10)),
    "unix folder, no slash": ("a", _set(external_attr=0o040755 << 16)),
    "reparse point": ("a", _set(create_system=0, external_attr=0x400)),
    "system": ("a", _set(create_system=19)),
    "bzip2": ("a", _set(compress_type=zipfile.ZIP_BZIP2)),
    "stored": ("a", _set(compress_type=zipfile.ZIP_STORED)),
    "no time": ("a", _set(date_time=(1980, 0, 0, 0, 0, 0))),
    "wrong time": ("a", _set(date_time=(2020, 13, 1, 0, 0, 0))),
    "after 2038": ("a", _set(date_time=(2040, 1, 1, 0, 0, 0), extra=_ZIP_COMMAND)),
}


def _archive(*entries: tuple[str, Change], data: bytes = b"some data") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, change in entries:
            info = zipfile.ZipInfo("x", (2024, 5, 6, 7, 8, 10))
            info.filename = name
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            change(info)
            zf.writestr(info, b"" if name.endswith("/") else data)
    return buf.getvalue()


@pytest.mark.filterwarnings("ignore:Duplicate name")
@pytest.mark.parametrize("what", _ODD)
def test_an_entry_lists_the_same(what: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Alone, and among plain entries."""
    plain = [(f"p{i}", _set()) for i in range(6)]
    for data in (
        _archive(_ODD[what]),
        _archive(_ODD[what], data=b""),
        _archive(*plain[:3], _ODD[what], *plain[3:]),
    ):
        for config in (None, ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)):
            fast = _outcome(data, config)
            with monkeypatch.context() as m:
                _without(m)
                assert fast == _outcome(data, config)


@pytest.mark.parametrize(
    ("what", "expected"),
    [
        ("plain", [True]),
        ("folder", [True]),
        ("zip command", [True]),
        ("bzip2", [False]),
        # The walk does not ask about an entry with a comment.
        ("comment", []),
    ],
)
def test_which_entries_take_the_short_path(
    what: str, expected: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[bool] = []
    real = zip_reader._plain_member

    def spy(*args: Any) -> ArchiveMember | None:
        member = real(*args)
        built.append(member is not None)
        return member

    monkeypatch.setattr(zip_reader, "_plain_member", spy)
    with open_archive(io.BytesIO(_archive(_ODD[what]))) as ar:
        ar.members()
    assert built == expected


def test_flipped_bits_in_the_directory_list_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = [(f"d{i % 3}/f{i}", _set(extra=_ZIP_COMMAND * (i % 2))) for i in range(8)]
    data = _archive(*entries)
    start = data.index(b"PK\x01\x02")
    rng = random.Random(5)
    for at in range(start, len(data)):
        damaged = bytearray(data)
        damaged[at] ^= 1 << rng.randrange(8)
        fast = _outcome(bytes(damaged))
        with monkeypatch.context() as m:
            _without(m)
            assert fast == _outcome(bytes(damaged)), at


@pytest.mark.filterwarnings("ignore:Duplicate name")
@pytest.mark.parametrize(
    "names",
    [["a", "b", "a"], ["a", "a/"], ["a/", "b", "a"], ["a/", "a/"]],
    ids=["file twice", "file, folder", "folder, file", "folder twice"],
)
@pytest.mark.parametrize("apart", [0, 300], ids=["one run", "two runs"])
def test_repeated_names_list_the_same(
    names: list[str], apart: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = [(name, _set()) for name in names]
    entries[-1:-1] = [(f"p{i}", _set()) for i in range(apart)]
    data = _archive(*entries)
    fast = _outcome(data)
    with monkeypatch.context() as m:
        _without(m)
        assert fast == _outcome(data)


def test_a_long_listing_comes_in_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _archive(*[(f"f{i}", _set()) for i in range(600)])
    runs = _runs(monkeypatch)
    with open_archive(io.BytesIO(data)) as ar:
        members = ar.members()
        assert [m.name for m in members] == [f"f{i}" for i in range(600)]
        assert ar.get("f599") is members[599]
    assert runs == [(256, True), (256, True), (88, True)]


@pytest.mark.parametrize("cap", ["members", "metadata", "nest"])
@pytest.mark.parametrize("limit", [10, 255, 256, 300])
def test_a_listing_limit_stops_at_the_same_member(
    cap: str, limit: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _archive(*[(f"f{i:03}", _set()) for i in range(300)])
    if cap == "metadata":
        limits = ListingLimits(max_metadata_bytes=limit * 8)
    else:
        limits = ListingLimits(max_members=limit if cap == "members" else 1000)
    config = ArchiveyConfig(listing_limits=limits)
    refused: list[int] = []
    if cap == "nest":
        # The reader's own limit passes; the pool its nest shares refuses.
        real_init, real_draw = NestDraws.__init__, NestDraws._draw_members

        def tight(self: NestDraws, *args: Any, **kwargs: Any) -> None:
            real_init(self, *args, **kwargs)
            self._max_members = limit

        def draw(self: NestDraws, n: int) -> None:
            try:
                real_draw(self, n)
            except ResourceLimitError:
                refused.append(n)
                raise

        monkeypatch.setattr(NestDraws, "__init__", tight)
        monkeypatch.setattr(NestDraws, "_draw_members", draw)
    fast = _outcome(data, config)
    assert (ResourceLimitError.__name__ in str(fast)) == (limit < 300)
    if cap == "nest" and limit < 300:
        # A run that does not fit, then the member that does not.
        assert max(refused) > 1
        assert 1 in refused
        names = [m["name"] for m in fast if isinstance(m, dict)]
        assert names[-limit:] == [f"f{i:03}" for i in range(limit)]
    with monkeypatch.context() as m:
        _without(m)
        assert fast == _outcome(data, config)


@pytest.mark.parametrize("counted", [False, True], ids=["list", "count, then list"])
def test_a_listing_started_over_gives_the_same_objects(
    counted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupt while the directory is read, and between two runs."""
    data = _archive(*[(f"f{i}", _set()) for i in range(600)])
    real_build = zip_reader._plain_member
    real_register = BaseArchiveReader._register_run
    for stop_at in (0, 100, 599):

        def building(*args: Any, stop_at: int = stop_at) -> object:
            if args[3] == stop_at:
                raise KeyboardInterrupt
            return real_build(*args)

        with open_archive(io.BytesIO(data)) as ar:
            with monkeypatch.context() as m:
                m.setattr(zip_reader, "_plain_member", building)
                with pytest.raises(KeyboardInterrupt):
                    _ = ar.info.member_count if counted else ar.members()
            assert ar.info.member_count == 600
            assert [m._member_id for m in ar.members()] == list(range(600))
    for runs_before in (0, 1, 2):
        listed: list[ArchiveMember] = []

        def registering(
            self: BaseArchiveReader,
            position: int,
            run: list[ArchiveMember],
            stop_at: int = runs_before * 256,
            listed: list[ArchiveMember] = listed,
        ) -> bool:
            if position == stop_at:
                raise KeyboardInterrupt
            listed += run
            return real_register(self, position, run)

        with open_archive(io.BytesIO(data)) as ar:
            if counted:
                assert ar.info.member_count == 600
            with monkeypatch.context() as m:
                m.setattr(BaseArchiveReader, "_register_run", registering)
                with pytest.raises(KeyboardInterrupt):
                    ar.members()
            members = ar.members()
            assert [m._member_id for m in members] == list(range(600))
            assert len(listed) == runs_before * 256
            assert all(a is b for a, b in zip(members, listed, strict=False))
            assert ar.members() == members
            assert not ar.diagnostics.counts


def _walks(m: pytest.MonkeyPatch) -> list[object]:
    """One item per walk over a directory."""
    walks: list[object] = []
    real = zip_reader.ZipReader._directory_walk

    def spy(self: zip_reader.ZipReader, **kwargs: Any) -> object:
        walks.append(self)
        return real(self, **kwargs)

    m.setattr(zip_reader.ZipReader, "_directory_walk", spy)
    return walks


@pytest.mark.filterwarnings("ignore:Duplicate name")
@pytest.mark.parametrize("what", _ODD)
def test_a_listing_after_the_count_is_the_same(what: str) -> None:
    data = _archive(("p", _set()), _ODD[what], ("q", _set()))
    for config in (None, ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)):
        seen: list[object] = []
        for counted in (False, True):
            with open_archive(io.BytesIO(data), config=config) as ar:
                if counted:
                    assert ar.info.member_count == 3
                try:
                    report = ar.members_report()
                except Exception as exc:  # noqa: BLE001 - compared
                    seen.append((type(exc).__name__, str(exc)))
                    continue
                seen.append(
                    (
                        [_fields(m) for m in report.members],
                        str(report.error),
                        ar.diagnostics.counts,
                    )
                )
        assert seen[0] == seen[1]


@pytest.mark.parametrize("cap", ["_MAX_KEPT_RECORDS", "_MAX_KEPT_TEXT"])
@pytest.mark.parametrize("kept", [True, False])
def test_the_directory_is_read_once_unless_it_is_large(
    cap: str, kept: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _archive(*[(f"f{i}", _set()) for i in range(20)])
    size = 20 if cap == "_MAX_KEPT_RECORDS" else 10 * 2 + 10 * 3
    monkeypatch.setattr(zip_reader, cap, size if kept else size - 1)
    walks = _walks(monkeypatch)
    with open_archive(io.BytesIO(data)) as ar:
        assert ar.info.member_count == 20
        assert len(walks) == 1
        assert [m.name for m in ar.members()] == [f"f{i}" for i in range(20)]
        assert len(walks) == (1 if kept else 2)
        assert ar.read("f19") == b"some data"


@pytest.mark.parametrize("counted", [False, True], ids=["list", "count"])
@pytest.mark.parametrize("extra", [b"", _ZIP_COMMAND], ids=["bare", "zip command"])
def test_the_walk_holds_no_more_than_the_metadata_limit(
    extra: bytes, counted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain member holds its name twice. When the stored names fit in the limit and
    both do not, the walk builds only what fits beside the entries it holds for the
    rest, and the listing stops where it does without built members."""
    count = 100
    data = _archive(*[(f"{i:060}", _set(extra=extra)) for i in range(count)])
    text = count * (60 + len(extra))
    directory = text + count * 46
    for limit, built in (
        (text, 0),
        (directory - 1, 0),
        # Each member built takes 60 bytes and frees the 46 of its fixed header.
        (directory + 50 * 14, 51),
        (text + count * 60, count),
    ):
        config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=limit))
        held: list[list[ArchiveMember | CentralEntry]] = []
        real = zip_reader.ZipReader._read_directory

        def reading(
            self: zip_reader.ZipReader,
            read: Any,
            held: list[list[ArchiveMember | CentralEntry]] = held,
            real: Callable[..., Any] = real,
            **kwargs: Any,
        ) -> Any:
            result = real(self, read, **kwargs)
            held.append(list(read.records))
            return result

        with monkeypatch.context() as m:
            m.setattr(zip_reader.ZipReader, "_read_directory", reading)
            with open_archive(io.BytesIO(data), config=config) as ar:
                if counted:
                    assert ar.info.member_count == count
                fast = _listed(ar)
        (records,) = held
        assert len(records) == count
        assert sum(isinstance(r, ArchiveMember) for r in records) == built
        assert sum(map(_weight, records)) <= limit + 60
        with monkeypatch.context() as m:
            _without(m)
            with open_archive(io.BytesIO(data), config=config) as ar:
                assert fast == _listed(ar)


def _weight(record: ArchiveMember | CentralEntry) -> int:
    if isinstance(record, ArchiveMember):
        return member_metadata_bytes(record)
    return len(record.name) + len(record.extra) + len(record.comment)


def _listed(ar: Any) -> list[object]:
    """The members as they come, and the error that stops them."""
    seen: list[object] = []
    try:
        for member in ar:
            seen.append(_fields(member))
    except ResourceLimitError as exc:
        seen.append(str(exc))
    return seen


@pytest.mark.parametrize("limit", ["members", "metadata"])
def test_a_limit_is_raised_after_the_count(limit: str) -> None:
    data = bytearray(_archive(*[(f"f{i:03}", _set()) for i in range(20)]))
    # A declared count over the limit is refused at open.
    struct.pack_into("<2H", data, data.index(b"PK\x05\x06") + 8, 5, 5)
    limits = (
        ListingLimits(max_members=10)
        if limit == "members"
        else ListingLimits(max_metadata_bytes=60)
    )
    seen = []
    for counted in (False, True):
        with open_archive(
            io.BytesIO(data), config=ArchiveyConfig(listing_limits=limits)
        ) as ar:
            if counted:
                assert ar.info.member_count is None
            with pytest.raises(ResourceLimitError) as caught:
                ar.members()
            seen.append(str(caught.value))
    assert seen[0] == seen[1]


def test_a_directory_out_of_order_lists_plain_members_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _archive(*[(f"f{i}", _set()) for i in range(5)])
    start, end = data.index(b"PK\x01\x02"), data.index(b"PK\x05\x06")
    size = (end - start) // 5
    records = [data[start + i * size : start + (i + 1) * size] for i in range(5)]
    for order in ([4, 3, 2, 1, 0], [0, 2, 1, 4, 3]):
        moved = data[:start] + b"".join(records[i] for i in order) + data[end:]
        fast = _outcome(moved)
        names = [m["name"] for m in fast if isinstance(m, dict)]
        assert names == [f"f{i}" for i in range(5)] * 2
        with monkeypatch.context() as m:
            _without(m)
            assert fast == _outcome(moved)


def test_an_interrupt_while_a_run_is_registered_loses_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _archive(*[(f"f{i}", _set()) for i in range(300)])
    real = BaseArchiveReader._register_run
    with open_archive(io.BytesIO(data)) as ar:
        with monkeypatch.context() as m:

            def stopping(self: BaseArchiveReader, position: int, run: object) -> bool:
                assert real(self, position, run)  # type: ignore[arg-type]
                raise KeyboardInterrupt

            m.setattr(BaseArchiveReader, "_register_run", stopping)
            with pytest.raises(KeyboardInterrupt):
                ar.members()
        assert [m.name for m in ar.members()] == [f"f{i}" for i in range(300)]
        assert not ar.diagnostics.counts
