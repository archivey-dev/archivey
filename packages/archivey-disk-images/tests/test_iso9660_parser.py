"""The native ISO 9660 / Joliet / Rock Ridge parser (``archivey_disk_images/iso9660.py``).

Two kinds of test. The differential ones parse images that ``pycdlib``, ``xorriso`` and
``genisoimage`` write, and require the same trees ``pycdlib`` parses: every record's
identifier, kind and extent, and its Rock Ridge name, mode and owner and link target.
pycdlib is the parser this one replaces, so on an image both open the two must agree.
The others pin how the parser handles damage, which is where it departs from pycdlib on
purpose: a cut image, a malformed System Use entry, padding, loops, and records that
share an identifier.
"""

from __future__ import annotations

import io
import random
import struct
import subprocess
from pathlib import Path
from typing import Any

import pytest
from archivey_disk_images import iso9660
from archivey_disk_images.iso9660 import (
    JOLIET_TREE,
    PRIMARY_TREE,
    IsoEntry,
    IsoVolume,
    RawDate,
    date_is_invalid,
    date_value,
    iter_tree,
)

from archivey import open_archive
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
)
from tests.conftest import requires, requires_binary
from tests.iso_util import build_rr_iso

pytestmark = requires("pycdlib")

_Tree = dict[str, list[tuple[Any, ...]]]


def _volume(data: bytes, **kwargs: Any) -> IsoVolume:
    return IsoVolume(
        lambda offset, n: data[offset : offset + n],
        len(data),
        archive_name=None,
        budget=kwargs.pop("budget", None),
        **kwargs,
    )


# --- the two parsers' trees, in one shape ----------------------------------------


def _pycdlib_tree(root: Any, rock_ridge: bool) -> _Tree:
    """Every record under ``root`` as pycdlib parsed it, per directory path, sorted."""
    out: _Tree = {}
    seen = {root.extent_location()}
    stack: list[tuple[str, Any]] = [("", root)]
    while stack:
        path, directory = stack.pop()
        records: list[tuple[Any, ...]] = []
        for child in directory.children:
            if child is None or child.is_dot() or child.is_dotdot():
                continue
            item: tuple[Any, ...] = (
                bytes(child.file_ident),
                child.is_dir(),
                child.orig_extent_loc,
            )
            rr = child.rock_ridge if rock_ridge else None
            if rr is not None:
                groups = [rr.dr_entries] + ([rr.ce_entries] if rr.ce_entries else [])
                px = next(
                    (
                        (
                            g.px_record.posix_file_mode,
                            g.px_record.posix_user_id,
                            g.px_record.posix_group_id,
                        )
                        for g in groups
                        if g.px_record is not None
                    ),
                    None,
                )
                has_nm = any(g.nm_records for g in groups)
                target = bytes(rr.symlink_path()) if rr.is_symlink() else None
                item += (bytes(rr.name()) if has_nm else None, px, target)
            records.append(item)
            cl = rr is not None and rr.child_link_record_exists()
            if child.is_dir() and not cl and child.extent_location() not in seen:
                seen.add(child.extent_location())
                stack.append((f"{path}/{bytes(child.file_ident)!r}", child))
        out[path] = sorted(records, key=repr)
    return out


def _native_tree(root: IsoEntry, rock_ridge: bool) -> _Tree:
    """The same records as the native parser joined them into entries."""
    out: _Tree = {}
    stack: list[tuple[str, IsoEntry]] = [("", root)]
    while stack:
        path, directory = stack.pop()
        records: list[tuple[Any, ...]] = []
        for child in directory.children or ():
            for block, _ in child.extents:
                item: tuple[Any, ...] = (child.ident, child.is_dir, block)
                rr = child.rr if rock_ridge else None
                if rr is not None:
                    px = None if rr.mode is None else (rr.mode, rr.uid, rr.gid)
                    target = rr.symlink if rr.is_symlink else None
                    item += (rr.name, px, target)
                records.append(item)
            if child.is_dir and child.children is not None:
                stack.append((f"{path}/{child.ident!r}", child))
        out[path] = sorted(records, key=repr)
    return out


def _assert_same_trees(data: bytes) -> IsoVolume:
    import pycdlib

    iso = pycdlib.PyCdlib()
    iso.open_fp(io.BytesIO(data))
    try:
        volume = _volume(data)
        rock_ridge = bool(iso.has_rock_ridge())
        assert volume.rock_ridge == rock_ridge
        assert (volume.joliet is not None) == bool(iso.has_joliet())
        assert _native_tree(volume.primary.root, rock_ridge) == _pycdlib_tree(
            iso.get_record(iso_path="/"), rock_ridge
        )
        if volume.joliet is not None:
            assert _native_tree(volume.joliet.root, False) == _pycdlib_tree(
                iso.get_record(joliet_path="/"), False
            )
        assert volume.block_size == iso.logical_block_size
        assert volume.volume_identifier == iso.pvd.volume_identifier
    finally:
        iso.close()
    return volume


# --- images ----------------------------------------------------------------------


def _pycdlib_image(
    *, rock_ridge: bool, joliet: bool, deep: int = 0, rr_version: str = "1.09"
) -> bytes:
    import pycdlib

    iso = pycdlib.PyCdlib()
    kwargs: dict[str, Any] = {}
    if rock_ridge:
        kwargs["rock_ridge"] = rr_version
    if joliet:
        kwargs["joliet"] = 3
    iso.new(interchange_level=3, **kwargs)

    def names(rr: str, jo: str) -> dict[str, str]:
        out = {}
        if rock_ridge:
            out["rr_name"] = rr
        if joliet:
            out["joliet_path"] = jo
        return out

    iso.add_fp(io.BytesIO(b"hello"), 5, "/FILE.TXT;1", **names("file.txt", "/file.txt"))
    iso.add_fp(io.BytesIO(b""), 0, "/EMPTY.TXT;1", **names("empty.txt", "/empty.txt"))
    iso.add_directory("/DIR", **names("subdir", "/subdir"))
    iso.add_fp(
        io.BytesIO(b"n" * 5000), 5000, "/DIR/N.TXT;1", **names("n.txt", "/subdir/n.txt")
    )
    if rock_ridge:
        iso.add_symlink("/SYM.TXT;1", "sym", "subdir/n.txt")
        path = ""
        for depth in range(deep):
            path += f"/D{depth}"
            iso.add_directory(path, rr_name=f"dir{depth}")
        if deep:
            iso.add_fp(io.BytesIO(b"deep"), 4, path + "/F.;1", rr_name="f.txt")
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    return out.getvalue()


def _populate(root: Path, *, long_link: bool) -> None:
    """A source tree with the shapes writers handle: long and non-ASCII names,
    symlinks, nesting deeper than ISO 9660's eight levels, and an empty file. With
    ``long_link``, a symlink whose target is long enough that genisoimage 1.1.11 wraps
    its ``SL`` length (xorriso 1.5.6 aborts on it)."""
    (root / "a long file name that plain ISO 9660 cannot hold.txt").write_text("x" * 99)
    (root / "café.txt").write_text("café")
    (root / "empty").write_bytes(b"")
    deep = root
    for depth in range(10):
        deep = deep / f"level{depth}"
    deep.mkdir(parents=True)
    (deep / "bottom.txt").write_text("bottom")
    (root / "link").symlink_to("café.txt")
    (root / "dangling").symlink_to("../../outside/" + "x" * (400 if long_link else 100))


def _tool_image(tmp_path: Path, command: list[str], *, long_link: bool) -> bytes:
    src = tmp_path / "src"
    src.mkdir()
    _populate(src, long_link=long_link)
    out = tmp_path / "out.iso"
    subprocess.run(
        [*command, "-o", str(out), str(src)], check=True, capture_output=True
    )
    return out.read_bytes()


@pytest.mark.parametrize(
    ("rock_ridge", "joliet"),
    [(False, False), (False, True), (True, False), (True, True)],
)
def test_pycdlib_images_parse_as_pycdlib_parses_them(
    rock_ridge: bool, joliet: bool
) -> None:
    _assert_same_trees(_pycdlib_image(rock_ridge=rock_ridge, joliet=joliet))


def test_relocated_deep_directories_parse_as_pycdlib_parses_them() -> None:
    volume = _assert_same_trees(_pycdlib_image(rock_ridge=True, joliet=True, deep=12))
    root = volume.primary.root
    assert root.children is not None
    moved = next(c for c in root.children if c.ident == b"RR_MOVED")
    assert moved.children
    # Each directory under rr_moved has a "..", that points back with a PL entry.
    assert all(child.parent_linked for child in moved.children)
    placeholders = [
        entry
        for _, entry in iter_tree(root)
        if entry.rr is not None and entry.rr.child_link is not None
    ]
    assert placeholders
    assert all(entry.children is None for entry in placeholders)


@requires_binary("xorriso")
def test_xorriso_images_parse_as_pycdlib_parses_them(tmp_path: Path) -> None:
    _assert_same_trees(
        _tool_image(
            tmp_path,
            ["xorriso", "-as", "mkisofs", "-R", "-J", "-joliet-long"],
            long_link=False,
        )
    )


@requires_binary("genisoimage")
def test_genisoimage_images_parse_as_pycdlib_parses_them(tmp_path: Path) -> None:
    _assert_same_trees(
        _tool_image(
            tmp_path,
            ["genisoimage", "-quiet", "-R", "-J", "-input-charset", "utf-8"],
            long_link=False,
        )
    )


@requires_binary("genisoimage")
def test_a_wrapped_symlink_entry_ends_only_its_records_area(tmp_path: Path) -> None:
    """genisoimage 1.1.11 writes a long symlink target with an ``SL`` length that
    wraps past 255; the entries after it are not read, the record says why, and the
    rest of the tree parses. (pycdlib refuses the whole image.)"""
    volume = _volume(
        _tool_image(
            tmp_path,
            ["genisoimage", "-quiet", "-R", "-J", "-input-charset", "utf-8"],
            long_link=True,
        )
    )
    entries = {e.rr.name: e for _, e in iter_tree(volume.primary.root) if e.rr}
    dangling = entries[b"dangling"].rr
    assert dangling is not None and dangling.is_symlink
    assert dangling.dropped is not None
    link = entries[b"link"].rr
    assert link is not None and link.symlink == "café.txt".encode()
    assert link.dropped is None


@requires_binary("genisoimage", "mkzftree")
def test_zisofs_entries_are_read(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "big.txt").write_bytes(b"compressible " * 20000)
    packed = tmp_path / "packed"
    subprocess.run(["mkzftree", str(src), str(packed)], check=True)
    out = tmp_path / "z.iso"
    subprocess.run(
        ["genisoimage", "-quiet", "-R", "-z", "-o", str(out), str(packed)], check=True
    )
    volume = _volume(out.read_bytes())
    big = next(
        e for _, e in iter_tree(volume.primary.root) if e.ident.startswith(b"BIG")
    )
    assert big.rr is not None and big.rr.zisofs is not None
    assert big.rr.zisofs.tag == b"ZF"
    assert big.rr.zisofs.algorithm == b"pz"
    assert big.rr.zisofs.uncompressed_size == 13 * 20000


def test_bit_flips_never_crash_and_never_refuse_what_pycdlib_opens() -> None:
    """Flipped bits in the descriptors and directories: the parser raises only
    archivey's own errors, and it opens every image pycdlib opens. The one refusal
    pycdlib lacks is an identifier longer than its record, which Linux refuses too.
    This campaign checks what opens, not the trees: the writer-image tests above
    compare those, and a mutant's tree may differ on purpose (the System Use skip
    count, which pycdlib ignores, and the other departures in the design)."""
    import pycdlib

    base = _pycdlib_image(rock_ridge=True, joliet=True, deep=10)
    rng = random.Random(20261120)
    for _ in range(300):
        buf = bytearray(base)
        for _ in range(rng.randint(1, 3)):
            buf[rng.randrange(16 * 2048, 40 * 2048)] ^= 1 << rng.randrange(8)
        data = bytes(buf)
        try:
            iso = pycdlib.PyCdlib()
            iso.open_fp(io.BytesIO(data))
        except Exception:  # noqa: BLE001 - pycdlib refuses in many ways
            try:
                _volume(data)
            except ArchiveyError:
                pass
            continue
        iso.close()
        try:
            _volume(data)
        except CorruptionError as exc:
            # pycdlib cuts such an identifier short; Linux and this parser refuse it.
            assert "its identifier declares" in str(exc)


# --- damage ----------------------------------------------------------------------


def test_an_image_cut_inside_a_directory_is_truncated() -> None:
    data = _pycdlib_image(rock_ridge=True, joliet=True)
    root = struct.unpack_from("<I", data, 16 * 2048 + 156 + 2)[0] * 2048
    with pytest.raises(TruncatedError, match="directory is cut short"):
        _volume(data[: root + 100])


def test_an_image_cut_inside_its_descriptors_is_truncated() -> None:
    data = _pycdlib_image(rock_ridge=False, joliet=False)
    with pytest.raises(TruncatedError, match="volume descriptor"):
        _volume(data[: 17 * 2048 + 10])


def test_a_root_past_a_full_length_image_is_corruption() -> None:
    data = bytearray(_pycdlib_image(rock_ridge=False, joliet=False))
    at = 16 * 2048 + 156 + 2
    struct.pack_into("<I", data, at, 10**6)
    struct.pack_into(">I", data, at + 4, 10**6)
    with pytest.raises(CorruptionError, match="lies past|holds 0"):
        _volume(bytes(data))


def _root_records(data: bytes) -> tuple[int, int]:
    """The root directory's image offset and its length."""
    vd = 16 * 2048
    return (
        struct.unpack_from("<I", data, vd + 156 + 2)[0] * 2048,
        struct.unpack_from("<I", data, vd + 156 + 10)[0],
    )


def _record_offset(data: bytes, directory: int, ident: bytes) -> int:
    offset = directory
    while data[offset] and data[offset + 33 : offset + 33 + data[offset + 32]] != ident:
        offset += data[offset]
    assert data[offset], f"{ident!r} not found"
    return offset


def test_non_zero_padding_is_noted_and_skipped() -> None:
    data = bytearray(_pycdlib_image(rock_ridge=False, joliet=False))
    root, length = _root_records(data)
    data[root + length - 1] = 0x55
    volume = _volume(bytes(data))
    assert volume.padding == [root + length - 1]
    names = {e.ident for _, e in iter_tree(volume.primary.root)}
    assert b"FILE.TXT;1" in names


def test_a_malformed_system_use_entry_ends_that_records_area_only() -> None:
    data = bytearray(_pycdlib_image(rock_ridge=True, joliet=False))
    root, _ = _root_records(data)
    record = _record_offset(data, root, b"FILE.TXT;1")
    area = record + 33 + data[record + 32] + 1
    tf = data.index(b"TF", area)
    data[tf + 3] = 99  # version
    volume = _volume(bytes(data))
    entries = {e.ident: e for _, e in iter_tree(volume.primary.root)}
    damaged = entries[b"FILE.TXT;1"].rr
    assert damaged is not None
    assert damaged.dropped is not None and "version 99" in damaged.dropped
    assert damaged.mode is not None  # PX came before TF
    others = [e.rr for ident, e in entries.items() if ident != b"FILE.TXT;1"]
    assert all(rr is None or rr.dropped is None for rr in others)


@pytest.mark.parametrize("serial_be", [1, 2], ids=["matching", "mismatched"])
def test_rock_ridge_112_checks_both_copies_of_the_px_serial(serial_be: int) -> None:
    data = bytearray(_pycdlib_image(rock_ridge=True, joliet=False, rr_version="1.12"))
    root, _ = _root_records(data)
    record = _record_offset(data, root, b"FILE.TXT;1")
    px = data.index(b"PX", record, record + data[record])
    assert data[px + 2] == 44
    mode, uid, gid = 0o100640, 123, 456
    for offset, value in ((4, mode), (20, uid), (28, gid)):
        struct.pack_into("<I", data, px + offset, value)
        struct.pack_into(">I", data, px + offset + 4, value)
    struct.pack_into("<I", data, px + 36, 1)
    struct.pack_into(">I", data, px + 40, serial_be)

    volume = _volume(bytes(data))
    assert volume.rock_ridge
    entry = next(
        e for _, e in iter_tree(volume.primary.root) if e.ident == b"FILE.TXT;1"
    )
    assert entry.rr is not None
    if serial_be == 1:
        assert entry.rr.dropped is None
        assert (entry.rr.mode, entry.rr.uid, entry.rr.gid) == (mode, uid, gid)
    else:
        assert entry.rr.dropped is not None
        assert "two byte orders disagree" in entry.rr.dropped
        assert entry.rr.mode is None


def test_a_continuation_area_past_its_block_is_dropped_not_refused() -> None:
    data = bytearray(_pycdlib_image(rock_ridge=True, joliet=False))
    root, _ = _root_records(data)
    # The root's "." record carries the ER entry in a continuation area (pycdlib
    # writes one); push that area's length past its block.
    ce = data.index(b"CE\x1c\x01", root)
    struct.pack_into("<I", data, ce + 20, 8 * 1024 * 1024)
    struct.pack_into(">I", data, ce + 24, 8 * 1024 * 1024)
    volume = _volume(bytes(data))
    # The ER entry was in the area that was not read: Rock Ridge is not recognized.
    assert not volume.rock_ridge


def test_a_directory_loop_is_refused() -> None:
    data = bytearray(_pycdlib_image(rock_ridge=False, joliet=False))
    root, _ = _root_records(data)
    record = _record_offset(data, root, b"DIR")
    root_block = root // 2048
    struct.pack_into("<I", data, record + 2, root_block)
    struct.pack_into(">I", data, record + 6, root_block)
    with pytest.raises(CorruptionError, match="forms a loop"):
        _volume(bytes(data))


def test_a_directory_and_a_file_with_one_identifier_are_two_entries() -> None:
    data = bytearray(_pycdlib_image(rock_ridge=False, joliet=False))
    root, _ = _root_records(data)
    record = _record_offset(data, root, b"FILE.TXT;1")
    length = data[record + 32]
    ident = b"DIR" + b"\0" * (length - 3)
    # Rename FILE.TXT;1 to DIR (padded with NULs to keep the record's length), then
    # shorten its identifier length so the identifier reads "DIR".
    data[record + 33 : record + 33 + length] = ident
    data[record + 32] = 3
    volume = _volume(bytes(data))
    root_entry = volume.primary.root
    assert root_entry.children is not None
    dirs = [c for c in root_entry.children if c.ident == b"DIR"]
    assert sorted(c.is_dir for c in dirs) == [False, True]


def test_multi_extent_records_join_into_one_entry() -> None:
    data = bytearray(_pycdlib_image(rock_ridge=False, joliet=False))
    root, _ = _root_records(data)
    record = _record_offset(data, root, b"FILE.TXT;1")
    size = data[record]
    original = bytes(data[record : record + size])
    first = bytearray(original)
    first[25] |= 0x80
    second = bytearray(original)
    struct.pack_into("<I", second, 2, 999)
    struct.pack_into(">I", second, 6, 999)
    third = bytearray(original)  # no flag on the second: a separate file
    rest = bytes(data[record + size : root + 2048])
    data[record : root + 2048] = (bytes(first) + bytes(second) + bytes(third) + rest)[
        : root + 2048 - record
    ]
    volume = _volume(bytes(data))
    assert volume.primary.root.children is not None
    files = [c for c in volume.primary.root.children if c.ident == b"FILE.TXT;1"]
    assert [c.extents for c in files] == [
        ((struct.unpack_from("<I", original, 2)[0], 5), (999, 5)),
        ((struct.unpack_from("<I", original, 2)[0], 5),),
    ]
    assert files[0].data_length == 10


def test_a_dot_record_ends_a_multi_extent_chain() -> None:
    """The multi-extent flag joins a file to the *next* record only: a ``..`` record
    between two records of one identifier leaves them two files."""
    data = bytearray(_pycdlib_image(rock_ridge=False, joliet=False))
    root, _ = _root_records(data)
    dotdot = root + data[root]
    dotdot_record = bytes(data[dotdot : dotdot + data[dotdot]])
    record = _record_offset(data, root, b"FILE.TXT;1")
    size = data[record]
    original = bytes(data[record : record + size])
    first = bytearray(original)
    first[25] |= 0x80
    second = bytearray(original)
    struct.pack_into("<I", second, 2, 999)
    struct.pack_into(">I", second, 6, 999)
    rest = bytes(data[record + size : root + 2048])
    data[record : root + 2048] = (bytes(first) + dotdot_record + bytes(second) + rest)[
        : root + 2048 - record
    ]
    volume = _volume(bytes(data))
    assert volume.primary.root.children is not None
    files = [c for c in volume.primary.root.children if c.ident == b"FILE.TXT;1"]
    assert [c.extents for c in files] == [
        ((struct.unpack_from("<I", original, 2)[0], 5),),
        ((999, 5),),
    ]


def test_an_image_cut_after_its_primary_descriptor_names_the_volume_space() -> None:
    """A cut inside a later descriptor is measured against the volume space the
    primary descriptor declares, not against the descriptor that is cut."""
    data = _pycdlib_image(rock_ridge=False, joliet=True)
    space = struct.unpack_from("<I", data, 16 * 2048 + 80)[0] * 2048
    with pytest.raises(TruncatedError, match=f"it declares {space} bytes"):
        _volume(data[: 17 * 2048 + 10])


def test_an_identifier_longer_than_its_record_is_refused() -> None:
    data = bytearray(_pycdlib_image(rock_ridge=False, joliet=False))
    root, _ = _root_records(data)
    record = _record_offset(data, root, b"FILE.TXT;1")
    data[record + 32] = 200
    with pytest.raises(CorruptionError, match="its identifier declares 200"):
        _volume(bytes(data))


def test_a_symlink_component_longer_than_its_entry_ends_the_area() -> None:
    data = bytearray(_pycdlib_image(rock_ridge=True, joliet=False))
    root, _ = _root_records(data)
    record = _record_offset(data, root, b"SYM.TXT;1")
    sl = data.index(b"SL", record + 33)
    # The first component's length byte: past the end of the entry.
    data[sl + 6] = 0xF0
    volume = _volume(bytes(data))
    entries = {e.ident: e for _, e in iter_tree(volume.primary.root)}
    rr = entries[b"SYM.TXT;1"].rr
    assert rr is not None and rr.dropped is not None
    assert "has a component cut short" in rr.dropped
    assert rr.symlink is None


def test_the_root_skip_count_applies_before_the_rock_ridge_test() -> None:
    """With a non-zero ``SP`` skip count, every other System Use area starts with
    that many bytes before its first entry."""
    volume = _volume(_pycdlib_image(rock_ridge=True, joliet=False))
    volume._sp_skip = 4
    rr = volume._system_use(b"\xff" * 4 + b"NM\x08\x01\x00abc", 1, root_dot=False)
    assert rr is not None and rr.dropped is None
    assert rr.name == b"abc"


def test_a_name_cut_before_its_last_part_names_nothing() -> None:
    """An ``NM`` that says it continues, in an area that then ends at a malformed
    entry, is a name cut short: ``None``, so the reader falls back to the ISO 9660
    identifier rather than list a prefix."""
    volume = _volume(_pycdlib_image(rock_ridge=True, joliet=False))
    rr = volume._system_use(b"NM\x08\x01\x01abcTF\x05\x63\x00", 1, root_dot=False)
    assert rr is not None and rr.dropped is not None
    assert rr.name is None


class _Budget:
    def __init__(self) -> None:
        self.bytes = 0
        self.members = {PRIMARY_TREE: 0, JOLIET_TREE: 0}

    def add_iso_bytes(self, nbytes: int) -> None:
        self.bytes += nbytes

    def add_iso_member(self, tree: int) -> None:
        self.members[tree] += 1


def test_every_record_is_weighed_per_tree() -> None:
    budget = _Budget()
    _volume(_pycdlib_image(rock_ridge=True, joliet=True), budget=budget)
    # file.txt, empty.txt, subdir, sym.txt and subdir/n.txt; sym has no Joliet record.
    assert budget.members == {PRIMARY_TREE: 5, JOLIET_TREE: 4}
    assert budget.bytes > 0


class _Capped:
    """A budget that refuses past ``limit`` bytes, as ``ListingLimits`` does."""

    def __init__(self, limit: int) -> None:
        self.bytes = 0
        self.limit = limit

    def add_iso_bytes(self, nbytes: int) -> None:
        self.bytes += nbytes
        if self.bytes > self.limit:
            raise ResourceLimitError("over budget")

    def add_iso_member(self, tree: int) -> None:
        pass


def _directories_image(count: int, *, joliet: bool = False) -> bytes:
    """An image whose root holds ``count`` empty directories ``D0``, ``D1``..."""
    import pycdlib

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, **({"joliet": 3} if joliet else {}))
    for index in range(count):
        iso.add_directory(
            f"/D{index}", **({"joliet_path": f"/d{index}"} if joliet else {})
        )
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    return out.getvalue()


def test_directories_that_claim_more_than_the_image_are_refused_unread() -> None:
    """Directories that each claim the rest of the image are refused before they
    are read: K of them would read K times the image, while their records weigh next
    to nothing."""
    data = bytearray(_directories_image(8))
    data += bytes(4 * 2**20 - len(data))
    root, _ = _root_records(data)
    for index in range(8):
        record = _record_offset(data, root, f"D{index}".encode())
        (extent,) = struct.unpack_from("<I", data, record + 2)
        length = len(data) - extent * 2048
        struct.pack_into("<I", data, record + 10, length)
        struct.pack_into(">I", data, record + 14, length)
    image = bytes(data)
    reads: list[int] = []

    def read_at(offset: int, n: int) -> bytes:
        reads.append(n)
        return image[offset : offset + n]

    with pytest.raises(CorruptionError, match="more than the 4194304-byte image"):
        IsoVolume(read_at, len(image), archive_name=None, budget=None)
    assert sum(reads) < 2 * len(image)


def test_a_large_directory_is_read_a_chunk_at_a_time() -> None:
    """Each record is weighed before more of its directory is read, so a budget
    refuses a large directory without reading it whole."""
    data = bytearray(_directories_image(2000))
    _, length = _root_records(data)
    assert length > 64 * 1024
    image = bytes(data)
    reads: list[int] = []

    def read_at(offset: int, n: int) -> bytes:
        reads.append(n)
        return image[offset : offset + n]

    with pytest.raises(ResourceLimitError):
        IsoVolume(read_at, len(image), archive_name=None, budget=_Capped(2**14))
    assert max(reads) <= 64 * 1024
    assert sum(reads) < length


@pytest.mark.parametrize("chunk", [None, 37])
def test_a_directory_longer_than_a_chunk_is_read_to_its_end(
    chunk: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A root of 2,000 directories, over 64 KiB of records, lists every one. With
    37-byte chunks, records cross chunk boundaries and are carried over."""
    if chunk is not None:
        monkeypatch.setattr(iso9660, "_DIRECTORY_CHUNK", chunk)
    data = _directories_image(2000, joliet=True)
    _, length = _root_records(data)
    assert length > 64 * 1024
    volume = _volume(data)
    expected = {f"D{index}".encode() for index in range(2000)}
    assert {e.ident for e in volume.primary.root.children or ()} == expected
    assert volume.joliet is not None
    joliet = {e.ident for e in volume.joliet.root.children or ()}
    assert joliet == {f"d{index}".encode("utf-16-be") for index in range(2000)}


def test_directories_weigh_what_their_records_hold() -> None:
    """Small directories weigh their records, not the whole blocks they take."""
    count = 500
    budget = _Capped(2**30)
    data = _directories_image(count, joliet=True)
    _volume(data, budget=budget)
    # Each directory: its record in the root and its own ``.`` and ``..``, about
    # 150 bytes, twice (the ISO 9660 and Joliet trees). A block is 2048.
    assert budget.bytes < count * 400


# --- dates -----------------------------------------------------------------------


def _subdirectory_with_child_link(
    *, rrip: bool, late_er: bool = False, nested: bool = False
) -> bytes:
    """A Rock Ridge image whose directory ``SUB`` holds ``F.TXT;1`` and carries a
    ``CL`` entry in place of its ``PX``; without ``rrip``, the root's ``ER`` names no
    RRIP. With ``late_er``, an RRIP ``ER`` takes the place of the ``PX`` in ``SUB``'s
    own ``.`` record, met only once ``SUB`` is entered. With ``nested``, ``SUB`` also
    holds a directory ``NEST`` with ``G.TXT;1``, whose ``PX`` is a ``CL`` too."""
    import pycdlib

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09")
    iso.add_directory("/SUB", rr_name="sub")
    iso.add_fp(io.BytesIO(b"x"), 1, "/SUB/F.TXT;1", rr_name="f.txt")
    if nested:
        iso.add_directory("/SUB/NEST", rr_name="nest")
        iso.add_fp(io.BytesIO(b"y"), 1, "/SUB/NEST/G.TXT;1", rr_name="g.txt")
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    data = bytearray(out.getvalue())
    root, _ = _root_records(data)
    record = _record_offset(data, root, b"SUB")

    def plant_cl(record: int) -> None:
        px = data.index(b"PX", record, record + data[record])
        length = data[px + 2]
        cl = b"CL\x0c\x01" + struct.pack("<I", 1000) + struct.pack(">I", 1000)
        pad = b"PD" + bytes([length - 12, 1]) + bytes(length - 16)
        data[px : px + length] = cl + pad

    plant_cl(record)
    if nested:
        (sub_extent,) = struct.unpack_from("<I", data, record + 2)
        plant_cl(_record_offset(data, sub_extent * 2048, b"NEST"))
    if not rrip:
        at = data.index(b"RRIP_1991A")
        data[at : at + 4] = b"XXXX"
    if late_er:
        (extent,) = struct.unpack_from("<I", data, record + 2)
        dot = extent * 2048
        px = data.index(b"PX", dot, dot + data[dot])
        length = data[px + 2]
        er = b"ER" + bytes([18, 1, 10, 0, 0, 1]) + b"RRIP_1991A"
        data[px : px + length] = (
            er + b"PD" + bytes([length - 18, 1]) + bytes(length - 22)
        )
    return bytes(data)


@pytest.mark.parametrize(
    ("rrip", "late_er", "nested"),
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (False, True, True),
    ],
)
def test_a_child_link_moves_a_directory_only_under_rock_ridge(
    rrip: bool, late_er: bool, nested: bool
) -> None:
    """``CL`` marks a placeholder only once the ``ER`` says Rock Ridge. Without it,
    the bytes are no extension, and the directory's children are listed. An ``ER``
    met only inside that directory does not turn the tree into Rock Ridge after it
    was walked as plain ISO 9660: the flag and the walk agree."""
    volume = _volume(
        _subdirectory_with_child_link(rrip=rrip, late_er=late_er, nested=nested)
    )
    assert volume.rock_ridge is rrip
    assert volume.primary.root.children is not None
    sub = next(c for c in volume.primary.root.children if c.ident == b"SUB")
    assert sub.rr is not None and sub.rr.child_link == 1000
    if rrip:
        assert sub.children is None
    else:
        assert sub.children is not None
        if not nested:
            assert [c.ident for c in sub.children] == [b"F.TXT;1"]
        else:
            # A ``CL`` directory met after the ruling is entered too.
            nest = next(c for c in sub.children if c.ident == b"NEST")
            assert nest.children is not None
            assert [c.ident for c in nest.children] == [b"G.TXT;1"]


@pytest.mark.parametrize("names", ["even", "odd"])
def test_a_path_table_entry_cut_short_gives_no_hints(names: str) -> None:
    """The path table hints only when every entry fits in it, its padding byte
    included: a table whose last entry is cut gives no hints, rather than the blocks
    of the entries before. With odd names, the cut takes only the last padding byte."""
    if names == "even":
        data, cut_by = _directories_image(8), 3
    else:
        import pycdlib

        iso = pycdlib.PyCdlib()
        iso.new(interchange_level=3)
        for index in range(8):
            iso.add_directory(f"/D0{index}")
        out = io.BytesIO()
        iso.write_fp(out)
        iso.close()
        data, cut_by = out.getvalue(), 1
    whole: list[tuple[int, int]] = []
    volume = _volume(data)
    iso9660.directory_hints(
        volume, volume.primary, lambda at, n: whole.append((at, n)), 2**20, 8
    )
    assert whole
    cut: list[tuple[int, int]] = []
    volume.primary.path_table_size -= cut_by
    iso9660.directory_hints(
        volume, volume.primary, lambda at, n: cut.append((at, n)), 2**20, 8
    )
    assert cut == []


def test_short_and_long_dates() -> None:
    short = RawDate(bytes((120, 11, 20, 15, 59, 10, 4)), long=False)
    value = date_value(short)
    assert value is not None
    assert (value.year, value.month, value.hour, value.utcoffset()) == (
        2020,
        11,
        15,
        value.utcoffset(),
    )
    assert value.utcoffset() is not None and value.utcoffset().total_seconds() == 3600
    long = RawDate(b"2026112015591042" + bytes((252,)), long=True)
    value = date_value(long)
    assert value is not None
    assert value.microsecond == 420_000
    assert value.utcoffset() is not None and value.utcoffset().total_seconds() == -3600
    assert date_value(RawDate(bytes(7), long=False)) is None
    assert not date_is_invalid(RawDate(bytes(7), long=False))
    bad = RawDate(bytes((120, 13, 1, 0, 0, 0, 0)), long=False)
    assert date_value(bad) is None and date_is_invalid(bad)
    # A long form whose digits are not a date reads as not specified.
    assert not date_is_invalid(RawDate(b"20261320000000000", long=True))


def test_rock_ridge_times_are_read_in_rrip_order() -> None:
    """TF flag bit 1 is the modification time and bit 2 the access time."""
    data = bytearray(_pycdlib_image(rock_ridge=True, joliet=False))
    root, _ = _root_records(data)
    record = _record_offset(data, root, b"FILE.TXT;1")
    tf = data.index(b"TF", record)
    flags = data[tf + 4]
    volume = _volume(bytes(data))
    entry = next(
        e for _, e in iter_tree(volume.primary.root) if e.ident == b"FILE.TXT;1"
    )
    assert entry.rr is not None
    expected = {"modified"} if flags & 2 else set()
    expected |= {"accessed"} if flags & 4 else set()
    expected |= {"attribute"} if flags & 8 else set()
    expected |= {"created"} if flags & 1 else set()
    assert set(entry.rr.times) == expected


@pytest.mark.parametrize("skip", [0, 14], ids=["no-skip", "skip-xa"])
def test_an_xa_record_is_skipped_once_when_the_sp_skip_covers_it(skip: int) -> None:
    """``genisoimage -R -xa`` sets the root ``SP`` skip count to 14, the size of the XA
    record that starts every other area; other writers leave it 0."""

    def populate(iso: Any) -> None:
        iso.add_fp(io.BytesIO(b"hello"), 5, "/LONG.TXT;1", rr_name="long_name.txt")

    raw = bytearray(build_rr_iso(populate))
    raw[16 * 2048 + 1024 : 16 * 2048 + 1032] = b"CD-XA001"
    raw[raw.index(b"SP\x07\x01\xbe\xef\x00") + 6] = skip
    ident = b"LONG.TXT;1"
    start = raw.index(ident) - 33
    length = raw[start]
    area = start + 33 + len(ident) + (1 - len(ident) % 2)
    xa = bytes(6) + b"XA" + bytes(6)
    assert raw[start + length : start + length + len(xa)] == bytes(len(xa))
    raw[area : start + length + len(xa)] = xa + raw[area : start + length]
    raw[start] = length + len(xa)
    with open_archive(io.BytesIO(bytes(raw))) as archive:
        (member,) = archive.members()
        assert member.name == "long_name.txt"
        assert member.mode is not None
        assert archive.read(member) == b"hello"
        assert not archive.diagnostics.retained
