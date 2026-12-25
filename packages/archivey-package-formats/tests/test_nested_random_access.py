"""Members of an archive read inside another (``ReaderContext.open_nested``) opened out
of order: a jump back into the inner archive a walk is inside starts no new walk, for a
``.deb``'s tars and a makeself archive's payloads. ``tests/test_nested_random_access.py``
has the same rules for a format of the tests' own, and runs without this package."""

from __future__ import annotations

import hashlib
import io
import random
import re
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from archivey_package_formats import MAKESELF, makeself
from archivey_package_formats.deb import DebReader
from archivey_package_formats.makeself import MakeselfReader

import archivey
from archivey import CorruptionError, open_archive
from archivey.formats import ForwardStream, MemberSpan
from tests.deb_samples import ar as _ar, deb as _deb, tar_of as _tar
from tests.makeself_samples import (
    with_payload as _with_payload,
    with_payloads as _with_payloads,
)
from tests.nested_samples import (
    FILES,
    CountingBytesIO,
    jump_reads as _jump_reads,
    members as _members,
    shuffled as _shuffled,
)
from tests.streams_util import NonSeekableBytesIO

_RANDOM = random.Random(20261223)


def _deb_of(kind: str) -> bytes:
    return _deb(
        control=[("./", None), ("./control", b"Package: a\nVersion: 1\n")],
        data=_members(FILES),
        data_kind=kind,
    )


def _makeself_of(kind: str) -> bytes:
    name = {"gz": "gzip", "xz": "xz", "bz2": "bzip2", "": "nocomp"}[kind]
    return _with_payload(f"{name}-2.7.1.run", _tar(_members(FILES), kind))


_BUILD: dict[str, Callable[[str], bytes]] = {"deb": _deb_of, "makeself": _makeself_of}
_READER: dict[str, type[Any]] = {"deb": DebReader, "makeself": MakeselfReader}


@pytest.fixture
def walks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """One entry per walk a ``.deb`` or makeself reader starts."""
    started: list[str] = []
    for cls in (DebReader, MakeselfReader):

        def walk(
            self: Any, stream: ForwardStream, _walk: Any = cls.walk
        ) -> Iterator[MemberSpan]:
            started.append(type(self).__name__)
            return _walk(self, stream)

        monkeypatch.setattr(cls, "walk", walk)
    return started


@pytest.mark.parametrize("kind", ["gz", "xz", "bz2", ""])
@pytest.mark.parametrize("outer", ["deb", "makeself"])
def test_members_read_out_of_order_share_one_walk(
    outer: str, kind: str, walks: list[str]
) -> None:
    with open_archive(io.BytesIO(_BUILD[outer](kind))) as reader:
        reader.members()
        for name in _shuffled(list(FILES), 1) + _shuffled(list(FILES), 2):
            assert reader.read(name) == FILES[name], name
    # The listing's, and the one the reads share.
    assert len(walks) == 2


@pytest.mark.parametrize("outer", ["deb", "makeself"])
def test_a_jump_back_reads_no_more_than_in_the_tar_alone(outer: str) -> None:
    """From the compression's restart points, not from the start of the archive."""
    assert _jump_reads(_BUILD[outer]("gz")) == _jump_reads(_tar(_members(FILES), "gz"))


@pytest.mark.parametrize("seekable", [False, True], ids=["plain", "seekable"])
@pytest.mark.parametrize("outer", ["deb", "makeself"])
def test_partial_reads_and_seeks_give_the_right_bytes(
    outer: str, seekable: bool, walks: list[str]
) -> None:
    rng = random.Random(3)
    with open_archive(
        io.BytesIO(_BUILD[outer]("gz")), seekable_members=seekable
    ) as reader:
        for name in rng.choices(list(FILES), k=60):
            want = io.BytesIO(FILES[name])
            with reader.open(name) as stream:
                for _ in range(rng.randrange(4)):
                    n = rng.randrange(30_000)
                    assert stream.read(n) == want.read(n)
                    if seekable:
                        at = rng.randrange(len(FILES[name]))
                        assert stream.seek(at) == want.seek(at)
    assert len(walks) == 2


def test_going_between_the_tars_of_a_deb_keeps_the_walk_in_each(
    walks: list[str],
) -> None:
    """The control tar's walk and the data tar's are both kept, so neither drops the
    other: a program that reads ``DEBIAN/`` files between the installed ones."""
    data = _deb(
        control=[
            ("./", None),
            ("./control", b"Package: a\nVersion: 1\n"),
            ("./postinst", b"#!/bin/sh\n"),
            ("./prerm", b"#!/bin/true\n"),
        ],
        data=_members(FILES),
        data_kind="gz",
    )
    with open_archive(io.BytesIO(data)) as reader:
        assert reader.read("d/f40") == FILES["d/f40"]
        for name in _shuffled(list(FILES), 4)[:12]:
            assert reader.read("DEBIAN/prerm") == b"#!/bin/true\n"
            assert reader.read(name) == FILES[name]
            assert reader.read("DEBIAN/postinst") == b"#!/bin/sh\n"
    assert len(walks) == 3


def test_payloads_of_one_makeself_archive_read_in_any_order(walks: list[str]) -> None:
    """makeself 2.4.0 ``--append``: a TAR per payload, each with its own digests."""
    first = dict(list(FILES.items())[:30])
    second = dict(list(FILES.items())[30:])
    payloads = [_tar(_members(part), "gz") for part in (first, second)]
    digests = b" ".join(hashlib.md5(p).hexdigest().encode() for p in payloads)
    data = re.sub(
        rb'^MD5="[0 ]+"$',
        b'MD5="%s"' % digests,
        _with_payloads(payloads),
        count=1,
        flags=re.MULTILINE,
    )
    with open_archive(io.BytesIO(data)) as reader:
        for name in _shuffled(list(FILES), 5):
            assert reader.read(name) == FILES[name], name
        assert reader.verify_all().failures == ()
        assert all(
            member.verified is archivey.types.Verification.CHECKSUM
            for member in reader.members()
            if member.is_file
        )
    # One per payload once both are open, after the one that crossed them.
    assert len(walks) <= 4


def test_streams_open_at_once_each_have_a_walk() -> None:
    with open_archive(
        io.BytesIO(_makeself_of("gz")), concurrent_operations=True
    ) as reader:
        reader.members()
        wrong: list[str] = []

        def read(seed: int) -> None:
            for name in _shuffled(list(FILES), seed)[:25]:
                with reader.open(name) as stream:
                    got = stream.read(1000) + stream.read()
                if got != FILES[name]:
                    wrong.append(name)

        threads = [threading.Thread(target=read, args=(seed,)) for seed in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert wrong == []
        with reader.open("d/f50") as late, reader.open("d/f10") as early:
            assert (early.read(), late.read()) == (FILES["d/f10"], FILES["d/f50"])


# makeself's digests over bytes the TAR reader reads with random access ----------------


def test_a_makeself_listing_reads_its_payload_once() -> None:
    data = _makeself_of("gz")
    source = CountingBytesIO(data)
    with open_archive(source, format=MAKESELF) as reader:
        reader.members()
        assert reader.members()[-1].verified is archivey.types.Verification.CHECKSUM
    assert source.total < len(data) * 1.2


def test_a_stored_makeself_listing_reads_its_payload_at_most_twice() -> None:
    """The TAR listing skips file data, so the digests read what follows the first skip
    again. Many small files are the worst case: almost every byte is near a header."""
    files = {f"f{i}": _RANDOM.randbytes(1000) for i in range(1000)}
    data = _with_payload("nocomp-2.7.1.run", _tar(_members(files)))
    source = CountingBytesIO(data)
    with open_archive(source, format=MAKESELF) as reader:
        assert reader.members()[-1].verified is archivey.types.Verification.CHECKSUM
    assert source.total < len(data) * 2.1


def test_bytes_after_the_tar_in_a_payload_count_in_its_digests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The TAR reader stops before the payload's end: the digests still cover it all."""
    seen: list[bytes] = []
    update = makeself._Digests.update

    def spy(self: Any, data: bytes) -> None:
        seen.append(data)
        update(self, data)

    monkeypatch.setattr(makeself._Digests, "update", spy)
    payload = _tar(_members(FILES)) + b"\0" * 300_000
    data = _with_payload("nocomp-2.7.1.run", payload)
    with open_archive(io.BytesIO(data)) as reader:
        reader.members()
        assert reader.verify_all().failures == ()
    assert b"".join(seen)[: len(payload)] == payload
    damaged = data[:-1] + b"\1"
    with (
        open_archive(io.BytesIO(damaged)) as reader,
        pytest.raises(CorruptionError, match="do not match the header's"),
    ):
        reader.members()


@pytest.mark.parametrize("order", [(3, 0), (2, 2), (3, 2, 1, 0, 1, 2, 3)])
@pytest.mark.parametrize("outer", ["deb", "makeself"])
def test_a_jump_back_reports_nothing_about_the_archive_again(
    outer: str, order: tuple[int, ...]
) -> None:
    # Small members, so a decoder opened for any of them also meets the end of the gzip
    # stream and the junk after it, which the listing reported.
    files = {f"f{i}": _RANDOM.randbytes(3000) for i in range(4)}
    junk = b"JUNK"
    if outer == "deb":
        control = _tar([("./", None), ("./control", b"Package: a\nVersion: 1\n")])
        data = _ar(
            (b"debian-binary", b"2.0\n"),
            (b"control.tar", control),
            (b"data.tar.gz", _tar(_members(files), "gz") + junk),
        )
    else:
        payload = _tar(_members(files), "gz") + junk
        data = _with_payload("gzip-2.7.1.run", payload)
    reports: list[str] = []
    with open_archive(
        io.BytesIO(data), on_diagnostic=lambda d: reports.append(d.code)
    ) as reader:
        reader.members()
        assert reports.count("archive_trailing_data") == 1
        listed = list(reports)
        for i in order:
            assert reader.read(f"f{i}") == files[f"f{i}"]
        assert reports == listed
        assert reader.diagnostics.total_count == len(listed)


def test_a_piped_makeself_archive_reads_as_before() -> None:
    data = _makeself_of("gz")
    with open_archive(NonSeekableBytesIO(data), pipe=True) as reader:
        got = {m.name: s.read() for m, s in reader.stream_members() if s is not None}
    assert got == FILES
