"""Members of an archive read inside another (``ReaderContext.open_nested``) opened out
of order: a jump back into the inner archive a walk is inside starts no new walk, for a
``.deb``'s tars and a makeself archive's payloads. ``tests/test_nested_random_access.py``
has the same rules for a format of the tests' own, and runs without this package."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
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
from archivey import CorruptionError, TruncatedError, open_archive
from archivey.exceptions import ArchiveyUsageError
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


_DECRYPT = {
    "base64": b"base64 --decode",
    "openssl": b"openssl enc -aes-256-cbc -d -salt -pbkdf2 -md sha256",
}


def _encrypted(plain: bytes) -> bytes:
    """``plain`` as ``openssl enc -aes-256-cbc -salt -pbkdf2`` writes it, for the
    password ``secret``."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    salt = b"12345678"
    material = hashlib.pbkdf2_hmac("sha256", b"secret", salt, 10_000, 48)
    pad = 16 - len(plain) % 16
    encryptor = Cipher(
        algorithms.AES(material[:32]), modes.CBC(material[32:])
    ).encryptor()
    return b"Salted__" + salt + encryptor.update(plain + bytes([pad]) * pad)


def _layered(outer: str, stored: bytes, kind: str = "gz") -> bytes:
    """A makeself archive over ``stored``, a TAR compressed as ``kind`` and then
    encoded or encrypted as ``outer`` names."""
    name = {"gz": "gzip", "xz": "xz", "bz2": "bzip2", "": "nocomp"}[kind]
    data, count = re.subn(
        rb'^decrypt_cmd="[^"]*"$',
        b'decrypt_cmd="%s"' % _DECRYPT[outer],
        _with_payload(f"{name}-2.7.1.run", stored),
        flags=re.MULTILINE,
    )
    assert count == 1
    return data


def _base64_of(kind: str) -> bytes:
    return _layered("base64", base64.encodebytes(_tar(_members(FILES), kind)), kind)


def _openssl_of(kind: str) -> bytes:
    return _layered("openssl", _encrypted(_tar(_members(FILES), kind)), kind)


_BUILD: dict[str, Callable[[str], bytes]] = {
    "deb": _deb_of,
    "makeself": _makeself_of,
    "base64": _base64_of,
    "openssl": _openssl_of,
}
_needs_crypto = pytest.mark.skipif(
    importlib.util.find_spec("cryptography") is None, reason="needs cryptography"
)
_OUTERS = [
    "deb",
    "makeself",
    "base64",
    pytest.param("openssl", marks=_needs_crypto),
]


@pytest.fixture
def tar_keeps_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read a small TAR's files through its restart points, as a large one's."""
    from archivey.internal.backends.tar import kept_start

    monkeypatch.setattr(kept_start, "KEPT_START_SIZE", 0)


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
@pytest.mark.parametrize("outer", _OUTERS)
def test_members_read_out_of_order_share_one_walk(
    outer: str, kind: str, walks: list[str]
) -> None:
    with open_archive(io.BytesIO(_BUILD[outer](kind)), password="secret") as reader:
        reader.members()
        for name in _shuffled(list(FILES), 1) + _shuffled(list(FILES), 2):
            assert reader.read(name) == FILES[name], name
    # The listing's, and the one the reads share.
    assert len(walks) == 2


@pytest.mark.parametrize("outer", ["deb", "makeself"])
@pytest.mark.usefixtures("tar_keeps_nothing")
def test_a_jump_back_reads_no_more_than_in_the_tar_alone(outer: str) -> None:
    """From the compression's restart points, not from the start of the archive."""
    assert _jump_reads(_BUILD[outer]("gz")) == _jump_reads(_tar(_members(FILES), "gz"))


@pytest.mark.parametrize(
    "outer", ["base64", pytest.param("openssl", marks=_needs_crypto)]
)
@pytest.mark.usefixtures("tar_keeps_nothing")
def test_a_jump_back_through_a_layer_reads_little_more(outer: str) -> None:
    """Than in the TAR alone: base64 text from the place noted last before the target,
    and a third more of it."""
    alone = _jump_reads(_tar(_members(FILES), "gz"))
    inside = _jump_reads(_BUILD[outer]("gz"), password="secret")
    spare = makeself._NOTE_SPACING + 2 * makeself._READ_SIZE
    for there, here in zip(alone, inside, strict=True):
        assert here <= (there + spare) * 4 / 3


@pytest.mark.parametrize("seekable", [False, True], ids=["plain", "seekable"])
@pytest.mark.parametrize("outer", _OUTERS)
def test_partial_reads_and_seeks_give_the_right_bytes(
    outer: str, seekable: bool, walks: list[str]
) -> None:
    rng = random.Random(3)
    with open_archive(
        io.BytesIO(_BUILD[outer]("gz")),
        seekable_members=seekable,
        password="secret",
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


# The base64 and openssl layers themselves ---------------------------------------------


def _layer(kind: str, plain: bytes) -> Any:
    """``plain`` read through the layers ``kind`` names, over a file of its own."""
    if kind == "base64":
        text = base64.encodebytes(plain)
        # Text that goes on after a padded group, and bytes that are no base64.
        middle = base64.encodebytes(plain[:100_000]) + b" -\r\n"
        if len(plain) > 100_000:
            text = middle + base64.b64encode(plain[100_000:])
        return makeself._Base64Reader(io.BytesIO(text), 0)
    stored = _encrypted(plain)
    raw: Any = io.BytesIO(stored)
    if kind == "openssl over base64":
        text = io.BytesIO(base64.encodebytes(stored))
        raw = io.BufferedReader(makeself._Base64Reader(text, 0), 65_536)
    material = hashlib.pbkdf2_hmac("sha256", b"secret", raw.read(16)[8:], 10_000, 48)
    key = makeself._Key(material[:32], material[32:])
    return makeself._OpenSSLReader(raw, key, 16, raw.read(16), 0)


@pytest.mark.parametrize("size", [0, 5, 16, 65_520, 600_000])
@pytest.mark.parametrize(
    "kind",
    [
        "base64",
        pytest.param("openssl", marks=_needs_crypto),
        pytest.param("openssl over base64", marks=_needs_crypto),
    ],
)
def test_a_layer_seeks_as_the_plain_bytes_do(kind: str, size: int) -> None:
    plain = _RANDOM.randbytes(size)
    rng = random.Random(size)
    want = io.BytesIO(plain)
    layer = _layer(kind, plain)
    for _ in range(300):
        assert layer.tell() == want.tell()
        step = rng.randrange(5)
        if step == 0:
            at = rng.randrange(size + 40)
            assert layer.seek(at) == want.seek(at)
        elif step == 1:
            by = rng.randrange(-min(500, want.tell()), 500)
            assert layer.seek(by, io.SEEK_CUR) == want.seek(by, io.SEEK_CUR)
        elif step == 2:
            by = -rng.randrange(min(size, 100_000) + 1)
            assert layer.seek(by, io.SEEK_END) == want.seek(by, io.SEEK_END)
        else:
            n = rng.choice([1, 15, 16, 17, 5000, 100_000])
            got = b""
            while len(got) < n and (part := layer.read(n - len(got))):
                got += part
            assert got == want.read(n)
    layer.check_to_end()
    with pytest.raises(ValueError, match="negative"):
        layer.seek(-1)


@pytest.mark.parametrize("kind", ["gz", "xz", "bz2", ""])
@pytest.mark.parametrize("cut", [False, True], ids=["damaged", "cut"])
def test_the_files_before_damage_in_the_base64_are_read(cut: bool, kind: str) -> None:
    """As many with random access as in a forward pass, and the error is the base64's,
    from a member's data and from the walk, though the TAR reader sees its bytes end.

    Fails for gz and xz when the layer raises at the damage (``_ends_at_damage`` left
    ``False`` in ``under_tar``)."""
    text = base64.encodebytes(_tar(_members(FILES), kind))
    at = len(text) // 2
    if cut:
        chars = text[:at].replace(b"\n", b"")
        text = chars[: len(chars) // 4 * 4 - 2]
        match = "part-way through a group"
    else:
        text = text[:at] + b"=====" + text[at:]
        match = "not valid base64"
    data = _layered("base64", text, kind)
    found: list[tuple[dict[str, bytes], list[str]]] = []
    for streaming in (True, False):
        got: dict[str, bytes] = {}
        with (
            open_archive(io.BytesIO(data), streaming=streaming) as reader,
            pytest.raises(CorruptionError, match=match),
        ):
            for member, stream in reader.stream_members():
                if stream is not None:
                    got[member.name] = stream.read()
        assert got == {name: FILES[name] for name in got}
        listed: list[str] = []
        with (
            open_archive(io.BytesIO(data), streaming=streaming) as reader,
            pytest.raises(CorruptionError, match=match),
        ):
            for member in reader:
                listed.append(member.name)
        found.append((got, listed))
    (forward, forward_listed), (random_access, listed) = found
    assert len(forward) >= 20
    assert list(random_access) == list(forward)
    assert listed == forward_listed


@pytest.mark.parametrize(
    "kind",
    [
        "base64",
        pytest.param("openssl", marks=_needs_crypto),
        pytest.param("openssl over base64", marks=_needs_crypto),
    ],
)
def test_an_interrupted_read_loses_no_bytes(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Ctrl-C while a layer decodes, and again while it goes back for that: the next
    read gives the bytes at ``tell()``."""
    plain = _RANDOM.randbytes(500_000)
    layer = _layer(kind, plain)
    cls = makeself._Base64Reader if "base64" in kind else makeself._OpenSSLReader
    decode = cls._decode_next
    calls = [0]

    def interrupted(self: Any, chunk: bytes) -> bytes:
        out = decode(self, chunk)
        calls[0] += 1
        if calls[0] in (3, 4, 6):
            raise KeyboardInterrupt
        return out

    monkeypatch.setattr(cls, "_decode_next", interrupted)
    got = b""
    stops = 0
    while True:
        assert layer.tell() == len(got)
        try:
            part = layer.read(50_000)
        except KeyboardInterrupt:
            stops += 1
            continue
        if not part:
            break
        got += part
    assert stops == 3
    assert got == plain


def test_an_interrupted_read_without_seeks_is_not_read_past(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layer = makeself._Base64Reader(
        NonSeekableBytesIO(base64.b64encode(bytes(200_000))), 0
    )
    layer.read(10)

    def interrupt(text: bytes) -> bytes:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(makeself, "_decode_base64", interrupt)
        with pytest.raises(KeyboardInterrupt):
            while layer.read(50_000):
                pass
    with pytest.raises(ArchiveyUsageError, match="cannot continue"):
        layer.read(10)


@pytest.mark.parametrize("before", [0, 5000, 10**7])
@pytest.mark.parametrize("kind", ["base64", "openssl", "openssl over base64"])
@_needs_crypto
def test_the_end_of_damaged_data_is_where_reads_end(kind: str, before: int) -> None:
    """Under the TAR reader, wherever the layer stood."""

    def damaged() -> Any:
        layer = _layer(kind, plain)
        raw = layer._raw
        if kind == "openssl over base64":
            raw = raw.raw._raw
        text = raw.getvalue()
        at = len(text) * 3 // 4
        cut = text[:-5] if kind == "openssl" else text[:at] + b"=====" + text[at:]
        raw.seek(0)
        raw.truncate()
        raw.write(cut)
        layer._ends_at_damage = True  # as ``under_tar`` sets it
        return layer

    plain = _RANDOM.randbytes(300_000)
    layer = damaged()
    read = b"".join(iter(lambda: layer.read(10_000), b""))
    assert plain.startswith(read)
    assert len(read) > 100_000
    layer = damaged()
    layer.seek(before)
    assert layer.seek(0, io.SEEK_END) == len(read)
    layer.seek(before)
    assert layer.read(100) == plain[before : before + 100]
    with pytest.raises(CorruptionError):
        layer.check_to_end()


def test_a_seek_that_raised_moved_nothing() -> None:
    """So a ``BufferedReader`` over the layer goes on where it was."""
    plain = _RANDOM.randbytes(300_000)
    text = base64.b64encode(plain)
    raw = makeself._Base64Reader(io.BytesIO(text + b"====="), 0)
    layer = io.BufferedReader(raw, 65_536)
    assert layer.read(1000) == plain[:1000]
    with pytest.raises(CorruptionError):
        layer.seek(0, io.SEEK_END)
    assert layer.read(150_000) == plain[1000:151_000]


def test_a_failed_seek_past_the_end_moves_nothing() -> None:
    plain = _RANDOM.randbytes(300_000)
    layer = makeself._Base64Reader(io.BytesIO(base64.b64encode(plain)), 0)
    assert layer.seek(400_000) == 400_000
    with pytest.raises(ValueError, match="negative"):
        layer.seek(-1)
    assert layer.tell() == 400_000
    assert layer.read(10) == b""
    assert layer.tell() == 400_000
    assert layer.seek(1000) == 1000
    assert layer.read(10) == plain[1000:1010]


def test_a_jump_past_skipped_text_does_not_read_it_again() -> None:
    """Text of characters to skip gives no output, and still gets places to start."""
    plain = _RANDOM.randbytes(300_000)
    text = base64.b64encode(plain)
    gap = 8 * makeself._NOTE_SPACING
    source = CountingBytesIO(text[:200_000] + b"\n" * gap + text[200_000:])
    layer = makeself._Base64Reader(source, 0)
    layer.seek(0, io.SEEK_END)
    before = source.total
    layer.seek(200_000)
    assert layer.read(10) == plain[200_000:200_010]
    assert source.total - before <= 5 * makeself._NOTE_SPACING


@_needs_crypto
@pytest.mark.parametrize("kind", ["gz", ""])
def test_a_damaged_openssl_end_is_found_by_the_listing(kind: str) -> None:
    stored = _encrypted(_tar(_members(FILES), kind))
    # In CBC, a byte of the block before the last one also changes the same byte of the
    # last one: here its last byte, the padding's length, which is then over 16.
    damaged = bytearray(stored)
    damaged[-17] ^= 0xFF
    data = _layered("openssl", bytes(damaged), kind)
    with (
        open_archive(io.BytesIO(data), password="secret") as reader,
        pytest.raises(CorruptionError, match="padding is damaged"),
    ):
        reader.members()


@pytest.mark.parametrize(
    "outer", ["base64", pytest.param("openssl", marks=_needs_crypto)]
)
@pytest.mark.parametrize("size", [512, 513, 514, 515, 528])
def test_a_member_that_ends_at_the_cut_is_read_through_a_layer(
    outer: str, size: int
) -> None:
    """As in the plain TAR cut there. Fails without ``_before_damage``."""
    first = _RANDOM.randbytes(size)
    tar = _tar([("first", first), ("second", b"2" * 512)])
    end = tar.index(first) + size
    if outer == "openssl":
        stored = _encrypted(tar)
        end += 16 + -end % 16  # the salt, and whole AES blocks
    else:
        stored = base64.b64encode(tar)
        end = (end * 8 + 5) // 6  # the characters that hold the file
    data = _layered(outer, stored, "")
    source = data[: len(data) - len(stored) + end]
    with open_archive(io.BytesIO(source), password="secret") as reader:
        report = reader.members_report()
        assert isinstance(report.error, TruncatedError)
        assert [member.name for member in report.members] == ["first"]
        assert reader.read(report.members[0]) == first


@_needs_crypto
@pytest.mark.parametrize("kind", ["base64", "openssl", "openssl over base64"])
def test_a_cut_layer_gives_every_byte_that_is_there_whole(kind: str) -> None:
    """Then it raises, on that read and on every later one."""
    plain = _RANDOM.randbytes(100)
    layer = _layer(kind, plain)
    file = layer._raw.raw._raw if kind == "openssl over base64" else layer._raw
    text = file.getvalue()
    # From after the salt and the first block, which ``_layer`` reads itself.
    for cut in range(44, len(text)):
        layer = _layer(kind, plain)
        if kind == "openssl over base64":
            file = layer._raw.raw._raw
            file.truncate(cut)
            # Another, since ``_layer`` decoded all the text to read its start.
            under = makeself._Base64Reader(file, 0)
            under.raw_size = len(text)
            layer._raw = io.BufferedReader(under, 64)
        else:
            layer._raw.truncate(cut)
            layer.raw_size = len(text)
        whole = cut
        if "base64" in kind:
            whole = len(text[:cut].translate(None, b"\n=")) * 6 // 8
        if "openssl" in kind:
            whole = whole // 16 * 16 - 16
        got = b""
        with pytest.raises(TruncatedError):
            while part := layer.read(30):
                got += part
        want = plain[:whole]
        # Longer than ``plain`` when only base64 text after the last block is cut: that
        # block's padding goes out too.
        assert got[: len(want)] == want
        assert len(got) == whole, cut
        with pytest.raises(TruncatedError):
            layer.read(1)
