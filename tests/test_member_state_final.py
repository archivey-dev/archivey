"""``ArchiveMember.member_state_final``: whether archivey has finished resolving the
member's metadata.

It is false while a resolution the member waits on has not completed: the listing that
holds it (a later member with the same name can still make it ``is_current=False``, a
ZIP read from a pipe still has its directory to read), a symlink target stored as member
data, or a size only a full read can count. It turns true only when that resolution
completes. Closing the reader, leaving a pass early, a pass that fails, and a read that
fails all stop the resolution without completing it, so they leave the member false.
"""

from __future__ import annotations

import gzip
import io
import stat
import tarfile
import zipfile
from pathlib import Path

import pytest

from archivey import open_archive
from archivey.config import ArchiveyConfig, ListingLimits
from archivey.exceptions import ArchiveyError, CorruptionError, ResourceLimitError
from archivey.types import ArchiveMember, MemberType
from tests.conftest import requires_binary
from tests.salvage_util import with_salvage
from tests.streams_util import NonSeekableBytesIO, open_mode
from tests.zipcrypto import build_zipcrypto_zip


def _tar(
    entries: list[tuple[str, bytes]], *, symlink: tuple[str, str] | None = None
) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tf:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        if symlink is not None:
            info = tarfile.TarInfo(symlink[0])
            info.type = tarfile.SYMTYPE
            info.linkname = symlink[1]
            tf.addfile(info)
    return out.getvalue()


def _zip(
    path: Path,
    entries: list[tuple[str, bytes]],
    *,
    symlink: tuple[str, str] | None = None,
) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries:
            zf.writestr(name, data)
        if symlink is not None:
            info = zipfile.ZipInfo(symlink[0])
            info.create_system = 3  # Unix
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, symlink[1])


_DUPLICATES = [("a.txt", b"first"), ("b.txt", b"other"), ("a.txt", b"second")]
_UNIQUE = [("a.txt", b"first"), ("b.txt", b"other"), ("c.txt", b"third")]


@pytest.mark.parametrize("seekable", [True, False], ids=["file", "pipe"])
def test_a_tar_forward_pass_settles_its_members_when_it_ends(
    tmp_path: Path, seekable: bool
) -> None:
    """Every member the pass yields reads false until the pass ends, then true.

    The first ``a.txt`` shows why: it reads ``is_current`` true while it is yielded,
    and only the end of the pass, which has seen the second copy, makes it false.
    """
    data = _tar(_DUPLICATES)
    path = tmp_path / "dup.tar"
    path.write_bytes(data)
    source = path if seekable else NonSeekableBytesIO(data)
    seen: list[tuple[ArchiveMember, bool, bool]] = []
    with open_archive(source, **open_mode(source, streaming=True)) as reader:
        for member, _stream in reader.stream_members():
            seen.append((member, member.member_state_final, member.is_current))
    assert [(final, current) for _, final, current in seen] == [
        (False, True),
        (False, True),
        (False, True),
    ]
    members = [member for member, _, _ in seen]
    assert [m.member_state_final for m in members] == [True, True, True]
    assert [m.is_current for m in members] == [False, True, True]


def test_a_tar_listing_is_final_when_returned(tmp_path: Path) -> None:
    """A random-access listing is complete before the caller sees any member."""
    path = tmp_path / "dup.tar"
    path.write_bytes(_tar(_DUPLICATES))
    with open_archive(path) as reader:
        assert [m.member_state_final for m in reader.members()] == [True, True, True]
        assert [m.member_state_final for m, _ in reader.stream_members()] == [
            True,
            True,
            True,
        ]


@pytest.mark.filterwarnings("ignore:Duplicate name:UserWarning")
def test_a_streaming_zip_pass_settles_its_members_when_it_ends(tmp_path: Path) -> None:
    """A seekable ZIP read with ``streaming=True`` is a forward pass too. It reads the
    whole directory before the first member, so ``is_current`` is final at yield;
    ``member_state_final`` still reads false until the pass ends."""
    path = tmp_path / "dup.zip"
    _zip(path, _DUPLICATES)
    with open_archive(path, streaming=True) as reader:
        seen = [
            (m, m.member_state_final, m.is_current) for m, _ in reader.stream_members()
        ]
    assert [final for _, final, _ in seen] == [False, False, False]
    assert [current for _, _, current in seen] == [False, True, True]
    assert [m.member_state_final for m, _, _ in seen] == [True, True, True]
    assert [m.is_current for m, _, _ in seen] == [False, True, True]


def test_a_pass_refused_by_the_listing_limits_leaves_what_it_yielded_provisional(
    tmp_path: Path,
) -> None:
    """A streaming pass that raises at a cap cannot go on, so the listing never
    completes: the second ``a.txt`` it never reached would have made the first one
    ``is_current=False``. (Was: true from then on, since nothing could change them.)"""
    data = _tar(_DUPLICATES)
    config = ArchiveyConfig(listing_limits=ListingLimits(max_members=1))
    with open_archive(NonSeekableBytesIO(data), pipe=True, config=config) as reader:
        seen = []
        with pytest.raises(ResourceLimitError, match="max_members"):
            for member, _ in reader.stream_members():
                seen.append((member, member.member_state_final))
        assert [m.member_state_final for m, _ in seen] == [False]
    assert [final for _, final in seen] == [False]
    assert [(m.member_state_final, m.is_current) for m, _ in seen] == [(False, True)]


@pytest.mark.parametrize("read_link_targets", [True, False])
def test_a_tar_symlink_carries_its_target_in_the_header(
    tmp_path: Path, read_link_targets: bool
) -> None:
    """Nothing is left to read for a target the header carries."""
    path = tmp_path / "link.tar"
    path.write_bytes(_tar([("a.txt", b"x")], symlink=("link", "a.txt")))
    config = ArchiveyConfig(read_link_targets=read_link_targets)
    with open_archive(path, config=config) as reader:
        link = reader.get("link")
        assert link.link_target == "a.txt"
        assert link.member_state_final


def test_a_zip_symlink_is_final_once_its_target_is_read(tmp_path: Path) -> None:
    """A ZIP symlink's target is its data. Unread, the member can still change."""
    path = tmp_path / "link.zip"
    _zip(path, [("a.txt", b"x")], symlink=("link", "a.txt"))
    with open_archive(path, config=ArchiveyConfig(read_link_targets=False)) as reader:
        link = reader.get("link")
        assert link.link_target is None
        assert not link.member_state_final
        assert reader.get("a.txt").member_state_final
        reader.extract_all(tmp_path / "out")
        assert link.link_target == "a.txt"
        assert link.member_state_final


def test_a_zip_symlink_read_at_listing_is_final(tmp_path: Path) -> None:
    path = tmp_path / "link.zip"
    _zip(path, [("a.txt", b"x")], symlink=("link", "a.txt"))
    with open_archive(path) as reader:
        link = reader.get("link")
        assert link.link_target == "a.txt"
        assert link.member_state_final


_FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    "fixture",
    [
        pytest.param("sevenzip/links_mid_folder_solid.7z", id="7z"),
        pytest.param(
            "rar/symlinks_solid__rar4.rar",
            id="rar4",
            # The links' targets read natively; the files they point at are RAR data.
            marks=requires_binary("unrar"),
        ),
    ],
)
def test_a_data_stored_link_target_is_final_once_extraction_reads_it(
    tmp_path: Path, fixture: str
) -> None:
    """7z and RAR 4 store a symlink's target as its data too."""
    with open_archive(
        _FIXTURES / fixture, config=ArchiveyConfig(read_link_targets=False)
    ) as reader:
        links = [m for m in reader.members() if m.is_link]
        assert links
        assert [m.member_state_final for m in links] == [False] * len(links)
        reader.extract_all(tmp_path / "out")
        assert [m.member_state_final for m in links] == [True] * len(links)
        assert all(m.link_target for m in links)


def test_a_rar5_link_target_is_in_the_header() -> None:
    with open_archive(
        _FIXTURES / "rar/symlinks_solid__.rar",
        config=ArchiveyConfig(read_link_targets=False),
    ) as reader:
        links = [m for m in reader.members() if m.is_link]
        assert links
        assert all(m.member_state_final and m.link_target for m in links)


def test_a_peek_leaves_members_unsettled_until_the_pass_resolves_links() -> None:
    """A peek can end the walk; links are resolved to members only when the pass ends.

    RAR 5 carries its targets in the headers, so nothing else holds the flag down.
    """
    path = _FIXTURES / "rar/symlinks_solid__.rar"
    with open_archive(path, streaming=True) as reader:
        report = reader.members_report_if_available()
        assert report is not None
        link = next(m for m in report.members if m.name == "symlink_to_file1.txt")
        assert link.link_target_member is None
        assert not link.member_state_final
        for _member, _stream in reader.stream_members():
            pass
        assert link.link_target_member is not None
        assert link.member_state_final


@pytest.mark.parametrize("entries", [_DUPLICATES, _UNIQUE], ids=["dup", "unique"])
def test_a_pass_left_early_stays_provisional_after_the_reader_closes(
    tmp_path: Path, entries: list[tuple[str, bytes]]
) -> None:
    """Closing the reader stops the listing; it does not complete it. (Was: true, since
    a closed reader updates nothing.) The answer does not depend on whether an unseen
    duplicate happens to exist: archivey has not established that one does not."""
    path = tmp_path / "a.tar"
    path.write_bytes(_tar(entries))
    with open_archive(path, streaming=True) as reader:
        with reader.stream_members() as pairs:
            member, _stream = next(pairs)
            assert not member.member_state_final
        # The pass is closed; the reader is still open.
        assert not member.member_state_final
    assert not member.member_state_final
    assert member.is_current


@pytest.mark.parametrize("seekable", [True, False], ids=["file", "pipe"])
def test_a_loop_body_that_raises_leaves_the_members_provisional(
    tmp_path: Path, seekable: bool
) -> None:
    data = _tar(_DUPLICATES)
    path = tmp_path / "dup.tar"
    path.write_bytes(data)
    source = path if seekable else NonSeekableBytesIO(data)
    seen: list[ArchiveMember] = []
    with (
        pytest.raises(RuntimeError, match="caller"),
        open_archive(source, **open_mode(source, streaming=True)) as reader,
    ):
        for member, _stream in reader.stream_members():
            seen.append(member)
            raise RuntimeError("caller")
    assert [m.member_state_final for m in seen] == [False]


def test_a_reader_closed_while_a_pass_is_suspended_leaves_its_members_provisional(
    tmp_path: Path,
) -> None:
    path = tmp_path / "dup.tar"
    path.write_bytes(_tar(_DUPLICATES))
    reader = open_archive(path, streaming=True)
    pairs = reader.stream_members()
    member, _stream = next(pairs)
    reader.close()
    assert not member.member_state_final
    pairs.close()
    assert not member.member_state_final


def test_a_listing_completed_after_a_pass_left_early_settles_the_same_member(
    tmp_path: Path,
) -> None:
    """Another operation that completes the resolution settles the member object the
    abandoned pass handed out, with the ``is_current`` the full listing decides."""
    path = tmp_path / "dup.tar"
    path.write_bytes(_tar(_DUPLICATES))
    with open_archive(path) as reader:
        with reader.stream_members() as pairs:
            first, _stream = next(pairs)
        assert (first.member_state_final, first.is_current) == (False, True)
        report = reader.members_report()
        assert report.members[0] is first
        assert (first.member_state_final, first.is_current) == (True, False)
    # Already final: closing the reader leaves it so.
    assert (first.member_state_final, first.is_current) == (True, False)


def test_a_truncated_tar_listing_leaves_its_members_provisional(
    tmp_path: Path,
) -> None:
    """The listing ends on damage: the lost part could hold a later ``a.txt``."""
    data = _tar([("a.txt", b"first"), ("b.txt", b"x" * 2000), ("a.txt", b"second")])
    # Cut inside ``b.txt``'s data, before the second ``a.txt``.
    cut = data[: 3 * 512]
    path = tmp_path / "cut.tar"
    path.write_bytes(cut)
    with open_archive(path) as reader:
        report = reader.members_report()
        assert report.error is not None
        assert [m.name for m in report.members] == ["a.txt", "b.txt"]
        assert [m.member_state_final for m in report.members] == [False, False]
    assert [m.member_state_final for m in report.members] == [False, False]
    seen: list[ArchiveMember] = []
    with (
        open_archive(NonSeekableBytesIO(cut), pipe=True) as reader,
        pytest.raises(ArchiveyError),
    ):
        for member, _stream in reader.stream_members():
            seen.append(member)
    assert [m.member_state_final for m in seen] == [False, False]


def test_a_copy_keeps_what_its_member_was_waiting_on(tmp_path: Path) -> None:
    """A ``replace()`` copy is a snapshot: copying does not certify provisional
    metadata. ``open()`` reads an unread target into the member it is given, a copy
    included, so that copy reads true with the target after; one never read stays
    false. (Was: a copy of a provisional member read true, unless its target was
    unread.)"""
    path = tmp_path / "link.zip"
    _zip(path, [("a.txt", b"x")], symlink=("link", "a.txt"))
    with open_archive(path, config=ArchiveyConfig(read_link_targets=False)) as reader:
        copy = reader.get("link").replace(name="other")
        assert copy.link_target is None
        assert not copy.member_state_final
        with reader.open(copy) as stream:
            assert stream.read() == b"x"
        assert copy.link_target == "a.txt"
        assert copy.member_state_final
        unread = reader.get("link").replace(name="unread")
        settled = reader.get("a.txt").replace(name="b.txt")
        assert settled.member_state_final
    assert not unread.member_state_final
    assert unread.link_target is None
    assert settled.member_state_final
    path = tmp_path / "dup.tar"
    path.write_bytes(_tar(_DUPLICATES))
    copies: list[ArchiveMember] = []
    with open_archive(path, streaming=True) as reader:
        for member, _stream in reader.stream_members():
            copy = member.replace(name="x")
            assert not copy.member_state_final
            copies.append(copy)
    # The originals settled when the pass ended; the snapshots did not, and the first
    # one still reads the ``is_current`` it was taken with.
    assert [c.member_state_final for c in copies] == [False, False, False]
    assert [c.is_current for c in copies] == [True, True, True]
    # A copy of a settled member is settled, whatever field it replaces.
    assert member.member_state_final
    assert member.replace(is_current=False).member_state_final


def test_an_unread_zip_link_target_stays_provisional_after_the_reader_closes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "link.zip"
    _zip(path, [("a.txt", b"x")], symlink=("link", "a.txt"))
    with open_archive(path, config=ArchiveyConfig(read_link_targets=False)) as reader:
        link = reader.get("link")
        plain = reader.get("a.txt")
        assert not link.member_state_final
    assert not link.member_state_final
    assert link.link_target is None
    assert plain.member_state_final


def test_a_random_access_peek_settles_when_links_are_resolved(tmp_path: Path) -> None:
    path = tmp_path / "link.zip"
    _zip(path, [("a.txt", b"x")], symlink=("link", "a.txt"))
    with open_archive(path) as reader:
        report = reader.members_report_if_available()
        assert report is not None
        assert [m.member_state_final for m in report.members] == [False, False]
        assert [m.member_state_final for m in reader.members()] == [True, True]


def test_a_random_access_7z_pass_settles_its_members_when_it_ends() -> None:
    """The 7z pass walks the index as it goes and resolves links when it ends."""
    path = _FIXTURES / "sevenzip/links_mid_folder_solid.7z"
    with open_archive(path) as reader:
        seen = [(m, m.member_state_final) for m, _ in reader.stream_members()]
    assert seen
    assert not any(final for _, final in seen)
    assert all(m.member_state_final for m, _ in seen)


def test_a_random_access_zip_pass_yields_settled_members(tmp_path: Path) -> None:
    """ZIP resolves its listing from the central directory before the pass yields."""
    path = tmp_path / "link.zip"
    _zip(path, [("a.txt", b"x")], symlink=("link", "a.txt"))
    with open_archive(path) as reader:
        assert [m.member_state_final for m, _ in reader.stream_members()] == [
            True,
            True,
        ]


def test_a_tar_pass_after_a_listing_yields_settled_members(tmp_path: Path) -> None:
    path = tmp_path / "dup.tar"
    path.write_bytes(_tar(_DUPLICATES))
    with open_archive(path) as reader:
        assert [m.member_state_final for m, _ in reader.stream_members()] == [
            False,
            False,
            False,
        ]
    with open_archive(path) as reader:
        reader.members()
        assert [m.member_state_final for m, _ in reader.stream_members()] == [
            True,
            True,
            True,
        ]


def _pipe_zip(tmp_path: Path) -> bytes:
    path = tmp_path / "pipe.zip"
    _zip(path, [("a.txt", b"x" * 100)], symlink=("link", "a.txt"))
    return path.read_bytes()


def test_a_pipe_zip_member_read_in_full_waits_for_the_directory(
    tmp_path: Path,
) -> None:
    """Reading a member's data to the end does not settle what the directory, read
    last, decides: the link is still typed from its local header."""
    data = _pipe_zip(tmp_path)
    seen: list[ArchiveMember] = []
    with open_archive(NonSeekableBytesIO(data), pipe=True) as reader:
        for member, stream in reader.stream_members():
            assert stream is not None
            stream.read()
            assert not member.member_state_final
            seen.append(member)
    assert [m.member_state_final for m in seen] == [True, True]
    assert seen[1].type is MemberType.SYMLINK


@pytest.mark.parametrize("how", ["pass_closed", "reader_closed"])
def test_a_pipe_zip_pass_left_before_the_directory_stays_provisional(
    tmp_path: Path, how: str
) -> None:
    data = _pipe_zip(tmp_path)
    with open_archive(NonSeekableBytesIO(data), pipe=True) as reader:
        pairs = reader.stream_members()
        _first, _ = next(pairs)
        link, stream = next(pairs)
        assert stream is not None
        assert stream.read() == b"a.txt"
        assert link.type is MemberType.FILE
        if how == "pass_closed":
            pairs.close()
            assert not link.member_state_final
    pairs.close()
    # The directory would have made it a symlink; nothing read it.
    assert link.type is MemberType.FILE
    assert not link.member_state_final


def _gz(tmp_path: Path) -> Path:
    path = tmp_path / "data.txt.gz"
    path.write_bytes(gzip.compress(b"payload" * 100))
    return path


def test_an_unknown_size_never_read_stays_provisional_after_the_reader_closes(
    tmp_path: Path,
) -> None:
    with open_archive(_gz(tmp_path)) as reader:
        member = reader.members()[0]
        with reader.open(member) as stream:
            stream.read(10)
        assert not member.member_state_final
    assert member.size is None
    assert not member.member_state_final


@pytest.mark.parametrize("read", [False, True], ids=["unread", "read"])
def test_a_streaming_pass_settles_an_unknown_size_only_by_reading_it(
    tmp_path: Path, read: bool
) -> None:
    """The end of a ``streaming=True`` pass means no read can reach the member again;
    it does not count its bytes. (Was: true after the pass either way.)"""
    with open_archive(_gz(tmp_path), streaming=True) as reader:
        for member, stream in reader.stream_members():
            assert stream is not None
            if read:
                stream.read()
        assert member.member_state_final is read
    assert member.member_state_final is read
    assert (member.size is not None) is read


def test_a_link_target_whose_read_fails_stays_provisional(tmp_path: Path) -> None:
    """A read that raises established neither a target nor that there is none.
    (Was: true, since a later read would fail the same way.)"""
    path = tmp_path / "link.zip"
    _zip(path, [("a.txt", b"x")], symlink=("link", "a.txt"))
    data = bytearray(path.read_bytes())
    # Flip the stored target's first byte: the CRC-32 no longer matches.
    at = data.index(b"a.txt", data.index(b"link") + 4)
    data[at] ^= 0xFF
    path.write_bytes(bytes(data))
    with open_archive(path, config=ArchiveyConfig(read_link_targets=False)) as reader:
        link = reader.get("link")
        assert not link.member_state_final
        with pytest.raises(CorruptionError):
            reader.open(link)
        assert link.link_target is None
        assert not link.member_state_final
    assert not link.member_state_final


@pytest.mark.parametrize(
    "extra_flags", [0, 0x40], ids=["zipcrypto-no-password", "strong-encryption"]
)
def test_a_link_target_the_reader_cannot_decrypt_stays_provisional(
    extra_flags: int,
) -> None:
    """A read that reports the target unreachable and returns, rather than raising,
    still established neither a target nor that there is none: the archive carries
    one. Same outcome as the damaged target above. (Was: true.)"""
    data = build_zipcrypto_zip(
        b"PW",
        b"link",
        b"a.txt",
        compression=zipfile.ZIP_STORED,
        unix_mode=0o120777,
        extra_flags=extra_flags,
    )
    with open_archive(io.BytesIO(data)) as reader:
        report = reader.members_report()
        assert report.error is None
        (link,) = report.members
        assert link.type is MemberType.SYMLINK
        assert link.link_target is None
        assert not link.member_state_final
    assert not link.member_state_final


def test_a_salvage_listing_past_damage_leaves_its_members_provisional() -> None:
    """Salvage mode lists past a damaged region, and keeps the damage on the report:
    the region it skipped could have held a later member of a listed name."""
    entries = [(f"m{i}.txt", bytes(3000)) for i in range(10)]
    data = _tar(entries)
    # Damage the fourth member's header (each member: one header block, six of data).
    start = 3 * 7 * 512 + 100
    damaged = data[:start] + bytes(4096) + data[start + 4096 :]
    with open_archive(io.BytesIO(damaged), config=with_salvage(None)) as reader:
        report = reader.members_report()
        assert isinstance(report.error, CorruptionError)
        names = [m.name for m in report.members]
        assert names[:3] == ["m0.txt", "m1.txt", "m2.txt"]
        assert len(names) > 3
        assert not any(m.member_state_final for m in report.members)
