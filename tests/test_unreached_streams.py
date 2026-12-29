"""``UnreachedStreams`` on its own: which unreached streams a lookup by name reads
through, along a chain of links, and what it keeps between lookups. The TAR tests
cover real archives; these hold the record's rules."""

from __future__ import annotations

import io
import threading
from typing import BinaryIO

from archivey.internal.unreached_streams import UnreachedStreams
from archivey.types import ArchiveMember, MemberType, StreamFormat


def _file(name: str, member_id: int) -> ArchiveMember:
    member = ArchiveMember(type=MemberType.FILE, name=name)
    member._member_id = member_id
    return member


def _link(name: str, member_id: int, target: str | None) -> ArchiveMember:
    member = ArchiveMember(type=MemberType.SYMLINK, name=name, link_target=target)
    member._member_id = member_id
    return member


class _Archive:
    """Members by name, and which stream position each sits in."""

    def __init__(self, *members: ArchiveMember, sits_in: dict[str, int]) -> None:
        self.by_name = {member.name: member for member in members}
        self.sits_in = sits_in
        self.followed: list[str] = []
        self.lock = threading.RLock()
        # Two streams, each told from the other by its codec stream.
        self.codecs: list[BinaryIO] = [io.BytesIO(), io.BytesIO()]
        self.unreached = UnreachedStreams(
            (
                (StreamFormat.GZIP, self.codecs[0]),
                (StreamFormat.BZIP2, self.codecs[1]),
            )
        )

    def holds(self, codec: BinaryIO | None, member: ArchiveMember) -> bool:
        assert codec is not None
        return self.sits_in.get(member.name) == self.codecs.index(codec)

    def find_target(self, member: ArchiveMember) -> ArchiveMember | None:
        self.followed.append(member.name)
        assert member.link_target is not None
        return self.by_name.get(member.link_target)

    def ask(self, name: str) -> frozenset[int]:
        return self.unreached.a_name_reads_through(
            self.by_name[name],
            holds=self.holds,
            find_target=self.find_target,
            lock=self.lock,
        )


def test_no_stream_means_everything_is_reported() -> None:
    assert UnreachedStreams(()).all_reported()
    # Also with positions carried over from an earlier record.
    assert UnreachedStreams((), reported={0}).all_reported()


def test_all_reported_once_every_position_is_in() -> None:
    unreached = UnreachedStreams(((StreamFormat.GZIP, None), (StreamFormat.XZ, None)))
    assert not unreached.all_reported()
    unreached.reported.add(0)
    assert not unreached.all_reported()
    unreached.reported.add(1)
    assert unreached.all_reported()


def test_a_new_record_can_take_over_the_reported_set() -> None:
    first = UnreachedStreams(((StreamFormat.GZIP, None),))
    first.reported.add(0)
    second = UnreachedStreams(((StreamFormat.GZIP, None),), reported=first.reported)
    assert second.all_reported()


def test_holding_asks_the_hook_with_each_codec_stream() -> None:
    codec = io.BytesIO()
    unreached = UnreachedStreams(((StreamFormat.GZIP, None), (StreamFormat.XZ, codec)))
    member = _file("a", 1)
    assert unreached.holding(member, lambda c, m: c is codec and m is member) == {1}


def test_a_file_reads_through_its_own_stream() -> None:
    archive = _Archive(_file("a", 1), _file("b", 2), sits_in={"a": 0})
    assert archive.ask("a") == {0}
    assert archive.ask("b") == frozenset()


def test_a_link_adds_its_own_stream_to_its_target_s() -> None:
    archive = _Archive(
        _link("l", 1, "m"),
        _link("m", 2, "f"),
        _file("f", 3),
        sits_in={"l": 0, "f": 1},
    )
    assert archive.ask("l") == {0, 1}
    assert archive.ask("m") == {1}


def test_each_link_is_followed_once_however_many_lookups() -> None:
    archive = _Archive(
        _link("l", 1, "m"), _link("m", 2, "f"), _file("f", 3), sits_in={"f": 1}
    )
    assert archive.ask("l") == {1}
    assert archive.followed == ["l", "m"]
    assert archive.ask("l") == {1}
    assert archive.ask("m") == {1}
    assert archive.followed == ["l", "m"]


def test_a_cycle_gives_every_member_of_it_the_same_streams() -> None:
    archive = _Archive(
        _link("in", 1, "a"),
        _link("a", 2, "b"),
        _link("b", 3, "a"),
        sits_in={"in": 0, "b": 1},
    )
    assert archive.ask("in") == {0, 1}
    assert archive.ask("a") == {1}
    assert archive.ask("b") == {1}


def test_a_dead_end_stops_the_chain_where_it_is() -> None:
    archive = _Archive(_link("l", 1, "gone"), sits_in={"l": 1})
    assert archive.ask("l") == {1}
    assert archive.ask("l") == {1}
    assert archive.followed == ["l"]


def test_a_link_with_no_target_is_followed_once_the_target_arrives() -> None:
    waiting = _link("w", 2, None)
    archive = _Archive(
        _link("l", 1, "w"), waiting, _file("f", 3), sits_in={"l": 0, "f": 1}
    )
    assert archive.ask("l") == {0}
    assert archive.ask("l") == {0}
    assert archive.followed == ["l"]
    # The target, read from member data, arrives: the answer kept without it goes.
    waiting.link_target = "f"
    assert archive.ask("l") == {0, 1}
    assert archive.followed == ["l", "w"]
    assert archive.ask("w") == {1}
    assert archive.followed == ["l", "w"]


def test_the_recorded_end_of_the_chain_counts_too() -> None:
    end = _file("f", 2)
    link = _link("l", 1, "elsewhere")
    link.link_target_member = end
    archive = _Archive(link, end, sits_in={"f": 1})
    assert archive.ask("l") == {1}
