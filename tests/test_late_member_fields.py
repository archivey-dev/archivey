"""The fields of an ``ArchiveMember`` that archivey fills in or corrects after it hands
the member out: ``is_current`` and ``link_target_member``, which wait for the end of the
archive, and a ``link_target`` or ``size`` that only a read of the member's data finds.

The object the caller holds is updated in place. Only finishing the work updates it:
a pass left early, a pass or a read that fails and a closed reader leave it as it was.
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
_FIXTURES = Path(__file__).parent / "fixtures"
_LINKS_UNREAD = ArchiveyConfig(read_link_targets=False)


# --- is_current and link_target_member: the end of the archive -----------------------


@pytest.mark.parametrize("seekable", [True, False], ids=["file", "pipe"])
def test_a_tar_pass_corrects_is_current_when_it_ends(
    tmp_path: Path, seekable: bool
) -> None:
    """The first ``a.txt`` reads ``is_current`` true while it is yielded; only the end
    of the pass, which has seen the second copy, makes it false."""
    data = _tar(_DUPLICATES)
    path = tmp_path / "dup.tar"
    path.write_bytes(data)
    source = path if seekable else NonSeekableBytesIO(data)
    with open_archive(source, **open_mode(source, streaming=True)) as reader:
        seen = [(m, m.is_current) for m, _ in reader.stream_members()]
    assert [current for _, current in seen] == [True, True, True]
    assert [m.is_current for m, _ in seen] == [False, True, True]


def test_a_tar_pass_after_a_listing_yields_corrected_members(tmp_path: Path) -> None:
    path = tmp_path / "dup.tar"
    path.write_bytes(_tar(_DUPLICATES))
    with open_archive(path) as reader:
        assert [m.is_current for m in reader.members()] == [False, True, True]
        seen = [m.is_current for m, _ in reader.stream_members()]
    assert seen == [False, True, True]


@pytest.mark.filterwarnings("ignore:Duplicate name:UserWarning")
def test_a_streaming_zip_pass_knows_is_current_from_the_start(tmp_path: Path) -> None:
    """It reads the whole directory before the first member."""
    path = tmp_path / "dup.zip"
    _zip(path, _DUPLICATES)
    with open_archive(path, streaming=True) as reader:
        seen = [(m, m.is_current) for m, _ in reader.stream_members()]
    assert [current for _, current in seen] == [False, True, True]
    assert [m.is_current for m, _ in seen] == [False, True, True]


def test_a_pass_refused_by_the_listing_limits_corrects_nothing() -> None:
    """It never reached the second ``a.txt``."""
    config = ArchiveyConfig(listing_limits=ListingLimits(max_members=1))
    seen: list[ArchiveMember] = []
    with (
        open_archive(
            NonSeekableBytesIO(_tar(_DUPLICATES)), pipe=True, config=config
        ) as reader,
        pytest.raises(ResourceLimitError, match="max_members"),
    ):
        for member, _ in reader.stream_members():
            seen.append(member)
    assert [(m.name, m.is_current) for m in seen] == [("a.txt", True)]


def test_a_listing_after_a_pass_left_early_corrects_the_same_member(
    tmp_path: Path,
) -> None:
    path = tmp_path / "dup.tar"
    path.write_bytes(_tar(_DUPLICATES))
    with open_archive(path) as reader:
        with reader.stream_members() as pairs:
            first, _stream = next(pairs)
        assert first.is_current
        report = reader.members_report()
        assert report.members[0] is first
        assert not first.is_current


@pytest.mark.parametrize("close_first", [False, True], ids=["pass", "reader"])
def test_a_pass_left_early_corrects_nothing(tmp_path: Path, close_first: bool) -> None:
    path = tmp_path / "dup.tar"
    path.write_bytes(_tar(_DUPLICATES))
    reader = open_archive(path, streaming=True)
    pairs = reader.stream_members()
    member, _stream = next(pairs)
    for closing in (reader, pairs) if close_first else (pairs, reader):
        closing.close()
        assert member.is_current


def test_a_loop_body_that_raises_corrects_nothing(tmp_path: Path) -> None:
    path = tmp_path / "dup.tar"
    path.write_bytes(_tar(_DUPLICATES))
    seen: list[ArchiveMember] = []
    with (
        pytest.raises(RuntimeError, match="caller"),
        open_archive(path, streaming=True) as reader,
    ):
        for member, _stream in reader.stream_members():
            seen.append(member)
            raise RuntimeError("caller")
    assert [m.is_current for m in seen] == [True]


def test_a_truncated_tar_says_that_a_later_copy_may_be_lost(tmp_path: Path) -> None:
    """The lost part held a later ``a.txt``: the listed one reads ``is_current`` true,
    and the damage is on the report, or raised by the pass."""
    data = _tar([("a.txt", b"first"), ("b.txt", b"x" * 2000), ("a.txt", b"second")])
    # Cut inside ``b.txt``'s data, before the second ``a.txt``.
    cut = data[: 3 * 512]
    path = tmp_path / "cut.tar"
    path.write_bytes(cut)
    with open_archive(path) as reader:
        report = reader.members_report()
    assert report.error is not None
    assert [(m.name, m.is_current) for m in report.members] == [
        ("a.txt", True),
        ("b.txt", True),
    ]
    with (
        open_archive(NonSeekableBytesIO(cut), pipe=True) as reader,
        pytest.raises(ArchiveyError),
    ):
        for _member, _stream in reader.stream_members():
            pass


def test_a_salvage_listing_past_damage_keeps_the_error_on_its_report() -> None:
    """The region it skipped could have held a later member of a listed name."""
    data = _tar([(f"m{i}.txt", bytes(3000)) for i in range(10)])
    # Damage the fourth member's header (each member: one header block, six of data).
    start = 3 * 7 * 512 + 100
    damaged = data[:start] + bytes(4096) + data[start + 4096 :]
    with open_archive(io.BytesIO(damaged), config=with_salvage(None)) as reader:
        report = reader.members_report()
    assert isinstance(report.error, CorruptionError)
    names = [m.name for m in report.members]
    assert names[:3] == ["m0.txt", "m1.txt", "m2.txt"]
    assert len(names) > 3


def test_a_peeked_link_gets_its_member_when_the_pass_ends() -> None:
    """A peek can end the walk; links are resolved to members only when the pass
    ends."""
    path = _FIXTURES / "rar/symlinks_solid__.rar"
    with open_archive(path, streaming=True) as reader:
        report = reader.members_report_if_available()
        assert report is not None
        link = next(m for m in report.members if m.name == "symlink_to_file1.txt")
        assert link.link_target_member is None
        for _member, _stream in reader.stream_members():
            pass
        assert link.link_target_member is not None


# --- link_target: a read of the link's data -------------------------------------------


def test_a_header_link_target_needs_no_read(tmp_path: Path) -> None:
    path = tmp_path / "link.tar"
    path.write_bytes(_tar([("a.txt", b"x")], symlink=("link", "a.txt")))
    with open_archive(path, config=_LINKS_UNREAD) as reader:
        assert reader.get("link").link_target == "a.txt"
    with open_archive(
        _FIXTURES / "rar/symlinks_solid__.rar", config=_LINKS_UNREAD
    ) as reader:
        links = [m for m in reader.members() if m.is_link]
        assert links
        assert all(m.link_target for m in links)


def test_a_zip_link_target_is_filled_in_when_it_is_read(tmp_path: Path) -> None:
    path = tmp_path / "link.zip"
    _zip(path, [("a.txt", b"x")], symlink=("link", "a.txt"))
    with open_archive(path) as reader:
        assert reader.get("link").link_target == "a.txt"
    with open_archive(path, config=_LINKS_UNREAD) as reader:
        link = reader.get("link")
        assert link.link_target is None
        reader.extract_all(tmp_path / "out")
        assert link.link_target == "a.txt"
    with open_archive(path, config=_LINKS_UNREAD) as reader:
        link = reader.get("link")
    assert link.link_target is None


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
def test_extraction_fills_in_a_target_stored_as_data(
    tmp_path: Path, fixture: str
) -> None:
    with open_archive(_FIXTURES / fixture, config=_LINKS_UNREAD) as reader:
        links = [m for m in reader.members() if m.is_link]
        assert links
        assert [m.link_target for m in links] == [None] * len(links)
        reader.extract_all(tmp_path / "out")
        assert all(m.link_target for m in links)


def test_a_link_target_whose_read_fails_stays_unknown(tmp_path: Path) -> None:
    """The archive has a target, so it does not count as unrecorded."""
    path = tmp_path / "link.zip"
    _zip(path, [("a.txt", b"x")], symlink=("link", "a.txt"))
    data = bytearray(path.read_bytes())
    # Flip the stored target's first byte: the CRC-32 no longer matches.
    at = data.index(b"a.txt", data.index(b"link") + 4)
    data[at] ^= 0xFF
    path.write_bytes(bytes(data))
    with open_archive(path, config=_LINKS_UNREAD) as reader:
        link = reader.get("link")
        with pytest.raises(CorruptionError):
            reader.open(link)
    assert link.link_target is None
    assert not link.link_target_unrecorded


@pytest.mark.parametrize(
    "extra_flags", [0, 0x40], ids=["zipcrypto-no-password", "strong-encryption"]
)
def test_a_link_target_the_reader_cannot_decrypt_stays_unknown(
    extra_flags: int,
) -> None:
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
    assert not link.link_target_unrecorded


# --- size: a full read ----------------------------------------------------------------


def _gz(tmp_path: Path) -> Path:
    path = tmp_path / "data.txt.gz"
    path.write_bytes(gzip.compress(b"payload" * 100))
    return path


def test_a_read_that_stops_early_leaves_an_unknown_size(tmp_path: Path) -> None:
    with open_archive(_gz(tmp_path)) as reader:
        member = reader.members()[0]
        with reader.open(member) as stream:
            stream.read(10)
    assert member.size is None


@pytest.mark.parametrize("read", [False, True], ids=["unread", "read"])
def test_a_streaming_pass_fills_in_a_size_only_by_reading_it(
    tmp_path: Path, read: bool
) -> None:
    with open_archive(_gz(tmp_path), streaming=True) as reader:
        for member, stream in reader.stream_members():
            assert stream is not None
            if read:
                stream.read()
    assert member.size == (700 if read else None)


# --- copies ---------------------------------------------------------------------------


def test_a_copy_is_not_updated_except_by_reading_its_link(tmp_path: Path) -> None:
    path = tmp_path / "link.zip"
    _zip(path, [("a.txt", b"x")], symlink=("link", "a.txt"))
    with open_archive(path, config=_LINKS_UNREAD) as reader:
        copy = reader.get("link").replace(name="other")
        unread = reader.get("link").replace(name="unread")
        assert copy.link_target is None
        with reader.open(copy) as stream:
            assert stream.read() == b"x"
        assert copy.link_target == "a.txt"
    assert unread.link_target is None
    path = tmp_path / "dup.tar"
    path.write_bytes(_tar(_DUPLICATES))
    with open_archive(path, streaming=True) as reader:
        pairs = [(m, m.replace(name="x")) for m, _ in reader.stream_members()]
    assert [m.is_current for m, _ in pairs] == [False, True, True]
    assert [c.is_current for _, c in pairs] == [True, True, True]
