"""A member's data error stays with that member; the pass reads on past it.

``dev-docs/topics/reading-members.md`` "Reading data": a damaged
member raises from its own stream read, ``stream_members()`` then yields the members
after it whenever the walk can reach them, and the pass ends without raising. Members
after the damage in the same solid block raise their own error; a later solid block reads
cleanly. Random access (``members()`` plus ``open()``) gives each member the same outcome.

Only ``b.txt``'s data is damaged in every case; the headers and the listing are intact.
The 7z and RAR archives are committed (``tests/fixtures/damaged_member/``, built by
``scripts/fixtures/gen_damaged_member_fixtures.py``, which checks the damage against ``7z t`` and
``unrar t``). The ZIP, TAR and ISO cases are built here.
"""

from __future__ import annotations

import io
import random
import tarfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal

import pytest

from archivey import ArchiveMember, ArchiveReader, open_archive
from archivey.exceptions import CorruptionError
from tests.conftest import requires, requires_binary, requires_for
from tests.streams_util import NonSeekableBytesIO

_FIXTURES = Path(__file__).parent / "fixtures" / "damaged_member"
_MEMBER_SIZE = 6000
_ABC = ("a.txt", "b.txt", "c.txt")

Outcome = Literal["ok", "raises", "wrong"]
"""``ok``: the right bytes. ``raises``: ``CorruptionError`` from the read. ``wrong``: the
format stores no member checksum, so the damaged bytes come back with no error."""


def _member_text(name: str) -> bytes:
    """Member content; ``scripts/fixtures/gen_damaged_member_fixtures.py`` imports this function."""
    vocab_rng = random.Random("damaged-member-vocab")
    vocab = [
        "".join(
            vocab_rng.choice("abcdefghijklmnopqrstuvwxyz")
            for _ in range(vocab_rng.randint(2, 9))
        )
        for _ in range(500)
    ]
    rng = random.Random(name)
    out = name[0].upper().encode() * 8
    while len(out) < _MEMBER_SIZE:
        out += b" " + rng.choice(vocab).encode()
    return out[:_MEMBER_SIZE]


def _flip_inside_b(data: bytes) -> bytes:
    """Damage one byte in the middle of ``b.txt``'s stored bytes."""
    pos = data.index(b"B" * 8) + _MEMBER_SIZE // 2
    damaged = bytearray(data)
    damaged[pos] ^= 0x5A
    return bytes(damaged)


class _UnseekableSink(io.BytesIO):
    """An output ``zipfile`` cannot seek in, so it writes data descriptors."""

    def seekable(self) -> bool:
        return False

    def seek(self, *_args: object) -> int:
        raise io.UnsupportedOperation("seek")


def _zip(method: int, *, pipe: bool = False) -> bytes:
    sink = _UnseekableSink() if pipe else io.BytesIO()
    with zipfile.ZipFile(sink, "w", compression=method) as zf:
        for name in _ABC:
            zf.writestr(name, _member_text(name))
    return sink.getvalue()


def _zip_stored() -> bytes:
    return _flip_inside_b(_zip(zipfile.ZIP_STORED))


def _zip_deflated(*, pipe: bool = False) -> bytes:
    data = _zip(zipfile.ZIP_DEFLATED, pipe=pipe)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        info = zf.getinfo("b.txt")
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    damaged = bytearray(data)
    mid = start + info.compress_size // 2
    for i in range(16):
        damaged[mid + i] ^= 0x5A
    return bytes(damaged)


def _tar() -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        for name in _ABC:
            info = tarfile.TarInfo(name)
            info.size = _MEMBER_SIZE
            tf.addfile(info, io.BytesIO(_member_text(name)))
    return _flip_inside_b(out.getvalue())


def _iso() -> bytes:
    import pycdlib

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09")
    for name in _ABC:
        data = _member_text(name)
        iso.add_fp(io.BytesIO(data), len(data), f"/{name.upper()};1", rr_name=name)
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    return _flip_inside_b(out.getvalue())


@dataclass(frozen=True)
class _Case:
    id: str
    source: Callable[[], bytes]
    outcomes: dict[str, Outcome]
    pipe: bool = False
    marks: tuple[pytest.MarkDecorator, ...] = ()


def _committed(name: str) -> Callable[[], bytes]:
    return lambda: (_FIXTURES / name).read_bytes()


_NON_SOLID: dict[str, Outcome] = {"a.txt": "ok", "b.txt": "raises", "c.txt": "ok"}
_SOLID: dict[str, Outcome] = {"a.txt": "ok", "b.txt": "raises", "c.txt": "raises"}
_UNCHECKED: dict[str, Outcome] = {"a.txt": "ok", "b.txt": "wrong", "c.txt": "ok"}
# Compressed RAR data needs the ``unrar`` binary; stored RAR data reads without it.
_UNRAR = (requires_binary("unrar"),)

_CASES = (
    _Case("zip-stored-crc", _zip_stored, _NON_SOLID),
    _Case("zip-deflate-stream", _zip_deflated, _NON_SOLID),
    _Case("zip-deflate-pipe", lambda: _zip_deflated(pipe=True), _NON_SOLID, pipe=True),
    _Case("7z-copy-nonsolid-crc", _committed("7z_copy_nonsolid.7z"), _NON_SOLID),
    _Case("7z-lzma-nonsolid-stream", _committed("7z_lzma_nonsolid.7z"), _NON_SOLID),
    _Case("7z-lzma-solid-one-folder", _committed("7z_lzma_solid.7z"), _SOLID),
    _Case(
        "7z-lzma-solid-two-folders",
        _committed("7z_lzma_2folders.7z"),
        {**_NON_SOLID, "d.txt": "ok"},
    ),
    _Case("rar5-stored-crc", _committed("rar5_stored.rar"), _NON_SOLID),
    _Case(
        "rar5-nonsolid-stream",
        _committed("rar5_nonsolid.rar"),
        _NON_SOLID,
        marks=_UNRAR,
    ),
    _Case("rar5-solid-stream", _committed("rar5_solid.rar"), _SOLID, marks=_UNRAR),
    _Case("tar-plain", _tar, _UNCHECKED),
    _Case("iso", _iso, _UNCHECKED, marks=(requires("pycdlib"),)),
)


def _outcome(name: str, read: Callable[[], bytes]) -> Outcome:
    try:
        data = read()
    except CorruptionError:
        # ``TruncatedError`` counts too: a flip inside an LZMA or RAR stream can
        # legitimately decode short, so either error means the member raised.
        return "raises"
    return "ok" if data == _member_text(name) else "wrong"


def _open_and_read(reader: ArchiveReader, member: ArchiveMember) -> bytes:
    # On a solid block ``open()`` decodes from the block start up to the member, so a
    # member after the damage can raise from ``open()`` rather than from ``read()``.
    with reader.open(member) as stream:
        return stream.read()


def _pass_params() -> list[object]:
    # A pipe opens only with ``streaming=True``.
    return [
        pytest.param(
            c,
            streaming,
            id=f"{c.id}-{'streaming' if streaming else 'random-access'}",
            marks=c.marks,
        )
        for c in _CASES
        for streaming in (False, True)
        if streaming or not c.pipe
    ]


@requires_for("archivey_disk_images", "iso")
@pytest.mark.parametrize("read_b", [True, False], ids=["read-b", "skip-b"])
@pytest.mark.parametrize(("case", "streaming"), _pass_params())
def test_stream_members_reads_past_a_damaged_member(
    case: _Case, streaming: bool, read_b: bool
) -> None:
    data = case.source()
    source = NonSeekableBytesIO(data) if case.pipe else io.BytesIO(data)
    seen: dict[str, Outcome | None] = {}
    with open_archive(source, streaming=streaming, pipe=case.pipe) as reader:
        # A plain ``for``: the pass must end with StopIteration, not raise.
        for member, stream in reader.stream_members():
            assert stream is not None
            if member.name == "b.txt" and not read_b:
                seen[member.name] = None
                continue
            seen[member.name] = _outcome(member.name, stream.read)
    expected: dict[str, Outcome | None] = dict(case.outcomes)
    if not read_b:
        expected["b.txt"] = None
    assert seen == expected


@requires_for("archivey_disk_images", "iso")
@pytest.mark.parametrize(
    "case", [pytest.param(c, id=c.id, marks=c.marks) for c in _CASES if not c.pipe]
)
def test_random_access_gives_each_member_the_same_outcome(case: _Case) -> None:
    with open_archive(io.BytesIO(case.source())) as reader:
        seen: dict[str, Outcome] = {}
        for member in reader.members():
            seen[member.name] = _outcome(
                member.name, partial(_open_and_read, reader, member)
            )
    assert seen == case.outcomes


_SOLID_GROUPS = Path(__file__).parent / "fixtures" / "rar" / "solid_groups__.rar"


def _count_unrar_runs(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Every ``unrar p`` a RAR reader starts from here on, by the member it names."""
    from archivey.internal.backends.rar import reader as rar_reader

    runs: list[object] = []
    original = rar_reader.open_unrar_p

    def spy(path: Path, **kwargs: object):
        runs.append(kwargs.get("member"))
        return original(path, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rar_reader, "open_unrar_p", spy)
    return runs


def _read_pass(
    source: Path | io.BytesIO, skip: tuple[str, ...] = ()
) -> dict[str, bytes | None]:
    """What a pass reads for each member not in ``skip``; ``None`` for one that
    fails in ``CorruptionError``."""
    got: dict[str, bytes | None] = {}
    with open_archive(source) as reader:
        for member, stream in reader.stream_members():
            if member.name in skip or stream is None:
                continue
            try:
                got[member.name] = stream.read()
            except CorruptionError:
                got[member.name] = None
    return got


@requires_binary("unrar")
@pytest.mark.parametrize("source", ["path", "stream"])
def test_a_rar_pass_reads_the_solid_stream_after_one_that_decodes_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """``unrar`` writes fewer bytes than the headers say for a damaged solid stream
    (here 22 of 1680), so the place of every later member in its output moves. The
    members of the damaged stream fail, and the pass reads the next stream from one
    new output, not from one run for each member. ``solid_groups__.rar`` is
    ``rar -s2``: ``a.txt`` and ``b.txt`` in one stream, ``c.txt`` and ``d.txt`` in
    the next; ``unrar t`` passes the last two."""
    with open_archive(_SOLID_GROUPS) as reader:
        want = {m.name: reader.read(m) for m in reader.members()}
    data = bytearray(_SOLID_GROUPS.read_bytes())
    data[69] ^= 0x10
    damaged = tmp_path / "damaged.rar"
    damaged.write_bytes(data)

    runs = _count_unrar_runs(monkeypatch)
    got = _read_pass(damaged if source == "path" else io.BytesIO(data))
    assert got == {
        "a.txt": None,
        "b.txt": None,
        "c.txt": want["c.txt"],
        "d.txt": want["d.txt"],
    }
    # The archive's output, then one over the second stream.
    assert len(runs) == 2


@requires_binary("unrar")
def test_a_rar_pass_that_skips_the_damaged_members_fails_the_next_stream(
    tmp_path: Path,
) -> None:
    """The limit of the above: the pass learns that its output moved from a member
    that fails its check. One that reads neither ``a.txt`` nor ``b.txt`` reads the
    whole next stream from the wrong place, and each member of it fails. It
    returns no wrong bytes."""
    data = bytearray(_SOLID_GROUPS.read_bytes())
    data[69] ^= 0x10
    damaged = tmp_path / "damaged.rar"
    damaged.write_bytes(data)
    assert _read_pass(damaged, skip=("a.txt", "b.txt")) == {
        "c.txt": None,
        "d.txt": None,
    }


@requires_binary("rar")
@requires_binary("unrar")
@pytest.mark.parametrize("source", ["path", "stream"])
def test_a_rar_pass_decodes_each_stream_after_damage_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """Four solid streams of two members, the first and the second damaged. However
    far each damaged stream decodes, the pass starts one output at each stream
    after the first failure, and reads each of the two sound streams whole from
    its own: the first output after a failure holds one stream."""
    import subprocess

    rng = random.Random(86)
    names = [f"{letter}.txt" for letter in "abcdefgh"]
    for name in names:
        text = "".join(rng.choice("abcdefghij \n") for _ in range(3000))
        (tmp_path / name).write_text(text)
    archive = tmp_path / "groups.rar"
    subprocess.run(
        ["rar", "a", "-s2", "-m3", "-ma5", "-inul", archive.name, *names],
        cwd=tmp_path,
        check=True,
    )
    with open_archive(archive) as reader:
        members = reader.members()
        want = {m.name: reader.read(m) for m in members}
        offsets = {m.name: m._raw.data_offset for m in members}  # type: ignore[union-attr]
    data = bytearray(archive.read_bytes())
    for name in ("a.txt", "c.txt"):
        data[offsets[name] + 6] ^= 0x10
    archive.write_bytes(data)

    runs = _count_unrar_runs(monkeypatch)
    got = _read_pass(archive if source == "path" else io.BytesIO(data))
    assert got["a.txt"] is None
    assert got["c.txt"] is None
    assert {name: got[name] for name in names[4:]} == {
        name: want[name] for name in names[4:]
    }
    # The archive's output, then one for each later stream; one run for each
    # later member would take 7.
    assert len(runs) <= 4


def _many_stream_archive(
    tmp_path: Path, count: int, *, per_stream: int = 1
) -> tuple[Path, list[str]]:
    """``rar -s<per_stream>``: ``count`` members of 3000 bytes, ``per_stream`` to a
    solid stream, in name order."""
    import subprocess

    rng = random.Random(86)
    names = [f"m{index:03}.txt" for index in range(count)]
    for name in names:
        text = "".join(rng.choice("abcdefghij \n") for _ in range(3000))
        (tmp_path / name).write_text(text)
    archive = tmp_path / "streams.rar"
    subprocess.run(
        ["rar", "a", f"-s{per_stream}", "-ds", "-m3", "-ma5", "-inul"]
        + [archive.name, *names],
        cwd=tmp_path,
        check=True,
    )
    return archive, names


def _count_copied_bytes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The bytes each ``SyntheticArchive.append`` writes from here on."""
    from archivey.internal.backends.rar.synthetic import SyntheticArchive

    copied: list[int] = []
    original = SyntheticArchive.append

    def spy(self: SyntheticArchive, members: object) -> None:
        before = self.size
        try:
            original(self, members)  # type: ignore[arg-type]
        finally:
            copied.append(self.path.stat().st_size - before)

    monkeypatch.setattr(SyntheticArchive, "append", spy)
    return copied


def _damage_streams(
    tmp_path: Path,
    count: int,
    damaged: Callable[[list[str]], set[str]],
    *,
    per_stream: int = 1,
    unread: Callable[[list[str]], set[str]] = lambda names: set(),
) -> tuple[Path, dict[str, bytes | None]]:
    """A :func:`_many_stream_archive` with the members ``damaged`` picks failing
    their check, and what a pass must read for each member: ``None`` for a
    damaged member and for those after it in its solid stream.

    The members ``unread`` picks get a redirect record of type 6, which no RAR
    writes. They keep their packed data, and ``unrar`` writes nothing for them, so
    a pass yields no stream for them and they are not in the answer."""
    from tests.test_audit_rar_iso_dir import (
        _rar5_build,
        _rar5_file_blocks,
        _rar5_parse,
        _vint,
    )

    archive, names = _many_stream_archive(tmp_path, count, per_stream=per_stream)
    with open_archive(archive) as reader:
        want = {m.name: reader.read(m) for m in reader.members()}
    skipped = unread(names)
    blocks = _rar5_parse(archive.read_bytes())
    for block in _rar5_file_blocks(blocks):
        if block["name"].decode() in skipped:
            # REDIR extra record: size, type 5 (REDIR), redirect type, flags,
            # name length, name.
            record = b"\x05\x06\x00\x05m.txt"
            block["extra"] += _vint(len(record)) + record
    data = bytearray(_rar5_build(blocks))
    archive.write_bytes(data)
    with open_archive(archive) as reader:
        offsets = {m.name: m._raw.data_offset for m in reader.members()}  # type: ignore[union-attr]
    bad = damaged(names)
    for name in bad:
        data[offsets[name] + 6] ^= 0x10
    archive.write_bytes(data)
    lost = {
        name
        for index, name in enumerate(names)
        if bad & set(names[index - index % per_stream : index + 1])
    }
    return archive, {
        name: None if name in lost else want[name]
        for name in names
        if name not in skipped
    }


def _random_names(seed: int) -> Callable[[list[str]], set[str]]:
    return lambda names: set(random.Random(seed).sample(names, len(names) // 3))


@requires_binary("rar")
@requires_binary("unrar")
@pytest.mark.parametrize(
    "damaged",
    [
        pytest.param(lambda names: set(names), id="all"),
        pytest.param(lambda names: set(names[::2]), id="every-2nd"),
        pytest.param(lambda names: set(names[::5]), id="every-5th"),
        # The last stream of a run that has grown to several streams, and the
        # first of the next.
        pytest.param(lambda names: {names[7], names[8], names[20]}, id="in-runs"),
        *(pytest.param(_random_names(seed), id=f"random-{seed}") for seed in range(4)),
    ],
)
@pytest.mark.parametrize("source", ["path", "stream"])
def test_a_rar_pass_over_many_damaged_streams_copies_each_stream_twice_at_most(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damaged: Callable[[list[str]], set[str]],
    source: str,
) -> None:
    """Some of 40 one-member solid streams fail their check. Each failure moves
    the pass to a new output, and the packed bytes all those outputs copy stay
    within twice the archive's size: a new output must not hold the streams a
    later one copies again. The sound members are all read. A stream source's
    pass copies the archive once more, for the output it starts in."""
    archive, want = _damage_streams(tmp_path, 40, damaged)
    data = archive.read_bytes()

    copied = _count_copied_bytes(monkeypatch)
    got = _read_pass(archive if source == "path" else io.BytesIO(data))
    assert got == want
    assert sum(copied) <= (2 if source == "path" else 3) * len(data)


@requires_binary("rar")
@requires_binary("unrar")
def test_a_rar_pass_reads_the_sound_streams_after_damage_in_growing_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the first of 40 one-member solid streams fails. The first output
    after it holds one stream, and each output read without a failure lets the
    next hold as many packed bytes as all those before it, so the 39 sound streams
    do not take one ``unrar`` start each."""
    archive, want = _damage_streams(tmp_path, 40, lambda names: {names[0]})
    runs = _count_unrar_runs(monkeypatch)
    assert _read_pass(archive) == want
    # About 1 + log2(39): the sizes differ by a few bytes, so a run can end one
    # stream short of double.
    assert 4 <= len(runs) <= 14


@requires_binary("rar")
@requires_binary("unrar")
@pytest.mark.parametrize(
    ("damaged", "unread"),
    [
        # The stream after the first sound one holds only a member the pass does
        # not read: the member after it is past the output started for it.
        pytest.param(lambda n: {n[0]}, lambda n: {n[2]}, id="one-stream"),
        pytest.param(lambda n: {n[0]}, lambda n: set(n[2:6]), id="four-streams"),
        pytest.param(lambda n: {n[0]}, lambda n: set(n[2:]), id="every-later-stream"),
        # The last stream of an output of several fails, before such a stream.
        pytest.param(lambda n: {n[0], n[7]}, lambda n: {n[8]}, id="after-a-failure"),
        pytest.param(lambda n: set(n[::3]), lambda n: set(n[1::3]), id="every-3rd"),
        *(
            pytest.param(
                _random_names(seed), _random_names(seed + 100), id=f"random-{seed}"
            )
            for seed in range(4)
        ),
    ],
)
@pytest.mark.parametrize("source", ["path", "stream"])
def test_a_rar_pass_after_damage_steps_over_streams_it_reads_no_member_of(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damaged: Callable[[list[str]], set[str]],
    unread: Callable[[list[str]], set[str]],
    source: str,
) -> None:
    """After a failed check a pass reads each member from the output that holds
    the member's own solid stream. Here some of 24 one-member streams hold a
    member with packed data that the pass does not read, so the next member it
    reads can lie more than one output further on. It raised ``KeyError``."""
    archive, want = _damage_streams(
        tmp_path, 24, lambda n: damaged(n) - unread(n), unread=unread
    )
    data = archive.read_bytes()

    copied = _count_copied_bytes(monkeypatch)
    got = _read_pass(archive if source == "path" else io.BytesIO(data))
    assert got == want
    assert sum(copied) <= (2 if source == "path" else 3) * len(data)


@requires_binary("rar")
@requires_binary("unrar")
@pytest.mark.parametrize("source", ["path", "stream"])
def test_a_rar_pass_after_damage_reads_what_unrar_reads_past_an_unread_stream_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """Twelve streams of two members. The first member of the fourth and of the
    sixth is one the pass does not read, and ``unrar`` then fails the second: it
    decodes nothing for the first, so the second's dictionary is not there (``unrar
    t``: "checksum error"). The streams around them read, damaged ones excepted."""
    archive, want = _damage_streams(
        tmp_path,
        24,
        lambda n: {n[0], n[5], n[12]},
        per_stream=2,
        unread=lambda n: {n[6], n[10]},
    )
    names = sorted(want)
    want = dict.fromkeys(names) | {
        name: data
        for name, data in want.items()
        if name not in ("m007.txt", "m011.txt")
    }
    data = archive.read_bytes()

    copied = _count_copied_bytes(monkeypatch)
    got = _read_pass(archive if source == "path" else io.BytesIO(data))
    assert got == want
    assert sum(copied) <= (2 if source == "path" else 3) * len(data)
