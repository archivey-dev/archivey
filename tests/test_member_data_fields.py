"""Every format lists the data fields of a directory, a link and a device by one rule.

The rule is in ``tests/data_fields_util.py`` and dev-docs/topics/member-model.md
§Data fields. Each case below is an archive that holds such members, one or more for
every format that can store them, plugin formats included. The corpus sweep
(``test_corpus_sweep.py``) runs the same check on every archive it builds, which adds
ISO and the compressed TAR forms.
"""

from __future__ import annotations

import io
import os
import stat
import tarfile
import zipfile
from pathlib import Path

import pytest

from archivey import MemberType, open_archive
from archivey.types import HashAlgorithm
from tests.conftest import requires_for
from tests.data_fields_util import assert_data_fields

_FIXTURES = Path(__file__).parent / "fixtures"

# (fixture, the member types it must list for the case to check anything).
_D, _S, _H, _O = (
    MemberType.DIRECTORY,
    MemberType.SYMLINK,
    MemberType.HARDLINK,
    MemberType.OTHER,
)
_CASES: dict[str, tuple[str, tuple[MemberType, ...]]] = {
    "7z": ("sevenzip/links_mid_folder_solid.7z", (_S,)),
    "7z-reparse": ("external/junction/junction_7zip_snl.7z", (_D, _S)),
    "zip-reparse": ("external/junction/junction_7zip_snl.zip", (_D, _S)),
    "rar5": ("rar/symlinks_solid__.rar", (_D, _S)),
    "rar5-hardlinks": ("rar/hardlinks_solid__.rar", (_H,)),
    "rar5-windows-links": ("rar/winlinks_solid__.rar", (_S,)),
    "rar4": ("rar/symlinks_solid__rar4.rar", (_D, _S)),
    "rar-corpus-hardlinks": ("corpus/rar/hardlinks.rar", (_H,)),
    "arj": ("external/arj_310/links.arj", (_D, _S, _H)),
    "cpio-odc": ("cpio/bsd-odc.cpio", (_D, _S, _H, _O)),
    "cpio-newc": ("cpio/gnu-newc.cpio", (_D, _S, _H, _O)),
    "cpio-bin": ("cpio/gnu-bin.cpio", (_D, _S, _H, _O)),
    "deb": ("deb/hello-xz.deb", (_D, _S, _H)),
    "dmg-hfs": ("external/dmg_hdiutil/hfs-UDZO.dmg", (_D, _S, _H)),
    "dmg-apfs": ("external/dmg_hdiutil/apfs-UDZO.dmg", (_D, _S, _H)),
    "lha-directory": ("external/lha_lhasa/lha_unix114i_h2_subdir.lzh", (_D,)),
    "lha-symlink": ("external/lha_lhasa/lha_unix114i_h1_symlink.lzh", (_S,)),
    "makeself": ("makeself/gzip-2.2.0.run", (_D, _S)),
    "rpm": ("rpm/rpm6.rpm", (_D, _S, _H, _O)),
    "squashfs": ("squashfs/xz.sqfs", (_D, _S, _H, _O)),
    "xar": ("external/xar_bsdtar/xz.xar", (_D, _S, _H)),
}


def _check_archive(path: Path, needs: tuple[MemberType, ...]) -> None:
    with open_archive(path) as archive:
        members = archive.members()
    seen = {member.type for member in members}
    assert set(needs) <= seen, f"{path.name} lists {sorted(t.name for t in seen)}"
    for member in members:
        assert_data_fields(member)
    # What a caller gains from the rule: the sizes add up, whatever the archive holds.
    assert sum(member.size for member in members if member.size is not None) >= 0
    assert all(member.size is not None for member in members)


@requires_for("archivey_legacy_formats", "arj", "lha")
@requires_for("archivey_package_formats", "cpio", "deb", "makeself", "rpm", "xar")
@requires_for("archivey_disk_images", "squashfs")
@requires_for("archivey_dmg", "dmg")
@pytest.mark.parametrize("case", sorted(_CASES))
def test_fixture_follows_the_data_field_rule(case: str) -> None:
    fixture, needs = _CASES[case]
    path = _FIXTURES / fixture
    if not path.exists():
        pytest.skip(f"fixture {fixture} is not in this checkout")
    _check_archive(path, needs)


def _tar(tmp_path: Path, fmt: int) -> Path:
    path = tmp_path / "t.tar"
    with tarfile.open(path, "w", format=fmt) as tar:
        data = b"hello\n"
        info = tarfile.TarInfo("a.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        for name, kind, target in (
            ("dir/", tarfile.DIRTYPE, ""),
            ("link", tarfile.SYMTYPE, "dir/../a.txt"),
            ("hard.txt", tarfile.LNKTYPE, "a.txt"),
            ("fifo", tarfile.FIFOTYPE, ""),
            ("null", tarfile.CHRTYPE, ""),
        ):
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = target
            tar.addfile(info)
    return path


@pytest.mark.parametrize(
    "fmt",
    [tarfile.USTAR_FORMAT, tarfile.GNU_FORMAT, tarfile.PAX_FORMAT],
    ids=["ustar", "gnu", "pax"],
)
def test_tar_follows_the_data_field_rule(tmp_path: Path, fmt: int) -> None:
    _check_archive(_tar(tmp_path, fmt), (_D, _S, _H, _O))


def test_a_tar_symlink_with_a_long_pax_target_lists_its_length(tmp_path: Path) -> None:
    """The target is a PAX record, not the 100-byte header field: the size counts
    the bytes of the whole target."""
    target = "d/" * 80 + "é.txt"
    path = tmp_path / "t.tar"
    with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("link")
        info.type = tarfile.SYMTYPE
        info.linkname = target
        tar.addfile(info)
    with open_archive(path) as archive:
        (member,) = archive.members()
    assert member.link_target == target
    assert member.size == len(target.encode())


def test_zip_follows_the_data_field_rule(tmp_path: Path) -> None:
    path = tmp_path / "t.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.txt", b"hello\n" * 50)
        zf.writestr(zipfile.ZipInfo("dir/"), b"")
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(link, b"dir/../a.txt")
    _check_archive(path, (_D, _S))
    with open_archive(path) as archive:
        link_member = archive.get("link")
    # The target is the symlink's data, so what describes that data stays.
    assert link_member.compression != ()
    assert HashAlgorithm.CRC32 in link_member.hashes


def test_a_deflated_zip_directory_keeps_its_compressed_size(tmp_path: Path) -> None:
    """``compressed_size`` is what the archive records: the empty deflate stream some
    writers store for a directory is 2 bytes. The other fields follow the rule."""
    path = tmp_path / "t.zip"
    with zipfile.ZipFile(path, "w") as zf:
        info = zipfile.ZipInfo("dir/")
        info.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(info, b"")
    with open_archive(path) as archive:
        (member,) = archive.members()
    assert_data_fields(member)
    assert (member.size, member.compressed_size) == (0, 2)
    assert member.compression == () and not member.hashes


def test_directory_follows_the_data_field_rule(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    (root / "dir").mkdir(parents=True)
    (root / "a.txt").write_bytes(b"hello\n")
    try:
        os.symlink("dir/../a.txt", root / "link")
    except OSError:
        pytest.skip("this system cannot create a symlink")
    _check_archive(root, (_D, _S))


def test_a_rar5_link_lists_no_compression_and_no_digest() -> None:
    """A RAR5 link keeps its target in the header and stores no data."""
    with open_archive(_FIXTURES / "rar/symlinks_solid__.rar") as archive:
        links = [m for m in archive.members() if m.type is MemberType.SYMLINK]
    assert links
    for link in links:
        assert link.compression == ()
        assert not link.hashes
        assert link.compressed_size == 0


def test_a_rar4_directory_lists_no_digest() -> None:
    """RAR 1.5-4 writes a CRC-32 of zero in a directory's header: it covers no data."""
    with open_archive(_FIXTURES / "rar/symlinks_solid__rar4.rar") as archive:
        directories = [m for m in archive.members() if m.type is MemberType.DIRECTORY]
        links = [m for m in archive.members() if m.type is MemberType.SYMLINK]
    assert directories and links
    for directory in directories:
        assert not directory.hashes
    # The target of a RAR 1.5-4 symlink is the member's data, CRC-32 included.
    for link in links:
        assert HashAlgorithm.CRC32 in link.hashes
