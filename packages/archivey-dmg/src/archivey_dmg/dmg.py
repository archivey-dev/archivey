"""Apple disk images (``.dmg``): UDIF images holding HFS+, HFSX or APFS volumes,
encrypted or not, written against ``archivey.formats``.

The layers, one module each (design ``openspec/changes/archive/2026-11-27-dmg-reader``):

1. :mod:`.udif`: the ``koly`` block, the property list and the run tables, and the
   virtual disk they describe, decoded run by run on demand.
2. :mod:`.disk_partitions`: where the filesystems are on that disk (GPT, Apple
   partition map, the run tables' ranges, or the whole disk), and which filesystem a
   range holds, by its signature.
3. :mod:`.hfsplus`: an HFS+ volume's catalog, attributes, hard links and transparent
   compression.
4. :mod:`.apfs`: an APFS container's checkpoints, volumes and filesystem trees.
5. :mod:`.listing`: the members each volume holds.

:mod:`.encrypted_image` comes before them all: it gives an encrypted image's decrypted
bytes, once a password is confirmed, as the source :mod:`.udif` reads.

This module ties them together. :class:`DmgReader` opens the image, each HFS+ volume
and each APFS container (a fixed amount of work, design §7), and reads the catalogs and
filesystem trees at the first listing: one volume's files at the archive root, or, when
the image holds several, each volume's files under a top-level directory named after the
volume (D1).
"""

from __future__ import annotations

import io
import struct
import typing
import zlib
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, NamedTuple

import archivey_dmg.disk_partitions as partitions
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    ResourceLimitError,
    ResourceUnavailableError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.formats import (
    IndexedFormatHandler,
    IndexedReader,
    Magic,
    MemberData,
    MemberRecord,
    NeedsPassword,
    PasswordConfirmVerdict,
    ReaderArchiveInfo,
    ReaderContext,
    ReaderSource,
    UnlistedDataContext,
    block_stream,
    is_callback_error,
    str_retained_bytes,
)
from archivey.terminal import quoted
from archivey.types import (
    ArchiveInfoExtra,
    ArchiveMember,
    MemberType,
)
from archivey_dmg import DMG, DmgExtra, apfs, encrypted_image, hfsplus
from archivey_dmg.listing import (
    ApfsData,
    ApfsWalk,
    FileData,
    HfsWalk,
    Locator,
)
from archivey_dmg.udif import (
    KOLY_SIGNATURE,
    UdifImage,
    UdifSource,
    crc32_value,
    detail_of,
    starts_a_disk,
)

if TYPE_CHECKING:
    from typing_extensions import override

    from archivey.formats import SpanningCheck
else:
    # ``typing.override`` (Python 3.12) where there is one. A format written outside
    # archivey carries the same lines, so the module imports no internal name for it.
    override = getattr(typing, "override", lambda method: method)

# An encrypted image (``hdiutil create -encryption``) starts with the ``encrcdsa`` (v2)
# header (``encrypted_image``); a pre-10.5 one ends with ``cdsaencr`` (v1), which is
# refused by name (design §6B.1).
ENCRYPTED_V2 = encrypted_image.SIGNATURE
ENCRYPTED_V1 = b"cdsaencr"

# The names macOS gives a volume it mounts with no usable name (``/Volumes/Untitled``).
_UNTITLED = "Untitled"
# What a member the listing holds to sort costs beyond its name, roughly: the member,
# its record and its locator (``DmgReader._ordered``).
_HELD_MEMBER_BYTES = 512


def volume_names(labels: list[str]) -> list[str]:
    """The top-level directory names for several volumes (D1): the label, ``Untitled``
    when it is empty, ``.``, ``..`` or holds a NUL, and a name already taken (exactly, or but for
    case) gets `` 1``, `` 2``, ... as macOS names its mount points.

    Linear in the number of labels: ``taken`` holds the names casefolded, and
    ``tried`` the last suffix used for each casefolded base. Every suffix up to it is
    taken (names are only added), so the next probe starts after it."""
    taken: set[str] = set()
    tried: dict[str, int] = {}
    names = []
    for label in labels:
        base = label.replace("/", ":")
        if base in ("", ".", "..") or "\0" in base:
            # None of these can be one component of a member's path.
            base = _UNTITLED
        name = base
        if name.casefold() in taken:
            key = base.casefold()
            n = tried.get(key, 0)
            while True:
                n += 1
                name = f"{base} {n}"
                if name.casefold() not in taken:
                    break
            tried[key] = n
        taken.add(name.casefold())
        names.append(name)
    return names


class _NotRun(NamedTuple):
    """A table the checksum pass could not check, and why (a limit, a refused
    codec): not damage, but nothing proves the files it covers."""

    cause: ArchiveyError


class _Volume(NamedTuple):
    volume: hfsplus.HfsVolume
    candidate: partitions.Candidate


class _Container(NamedTuple):
    container: apfs.ApfsContainer
    candidate: partitions.Candidate


class _Unit(NamedTuple):
    """One volume the listing walks: an HFS+ volume, or one volume of an APFS
    container."""

    hfs: hfsplus.HfsVolume | None
    apfs: apfs.ApfsVolume | None
    candidate: partitions.Candidate
    part: int  # its index in ``DmgReader._parts``


_READABLE = (partitions.HFS, partitions.HFSX, partitions.APFS)


class DmgReader(IndexedReader[FileData | ApfsData | None]):
    """One open disk image: UDIF, or a raw disk or volume."""

    def __init__(
        self,
        source: ReaderSource,
        context: ReaderContext,
        *,
        encryption: str | None = None,
    ) -> None:
        """``source`` is the UDIF image: the file, or for an encrypted image its
        decrypted view, with ``encryption`` naming the cipher (``"AES-128"``)."""
        self._context = context
        self._encryption = encryption
        self._encrypted = encryption is not None
        self._image = image = UdifImage(source, context)
        layout = partitions.layout(image, image.report_structure)
        self._scheme = layout.scheme
        candidates = layout.candidates or [partitions.whole_disk(image)]
        found: list[tuple[partitions.Candidate, str | None]] = []
        # A partition whose first bytes cannot be read, or an APFS container or HFS+
        # volume that is damaged or refused, does not stop the open when other volumes
        # can be listed: a refused one is reported, and the first damage is raised after
        # the others are listed (DR-2).
        self._open_failure: ArchiveyError | None = None
        first_error: ArchiveyError | None = None
        for candidate in candidates:
            try:
                filesystem = partitions.probe(image, candidate)
            except (CorruptionError, UnsupportedFeatureError) as exc:
                first_error = first_error or exc
                self._set_aside(candidate, "a partition", exc)
                continue
            found.append((candidate, filesystem))
            self._check_name(candidate, filesystem)
        readable = [(c, fs) for c, fs in found if fs in _READABLE]
        if not readable:
            if first_error is not None:
                raise first_error
            _refuse_unreadable(found)
        if layout.source == "map":
            for candidate, filesystem in readable:
                self._check_start(
                    candidate,
                    partitions.APFS
                    if filesystem == partitions.APFS
                    else partitions.HFS,
                )
        for candidate, filesystem in found:
            if filesystem in _READABLE:
                continue
            if filesystem is None and candidate.no_content:
                continue
            what = (
                "an HFS volume, which archivey does not read"
                if filesystem == partitions.HFS_WRAPPER
                else "no filesystem archivey reads"
            )
            self._report_unlisted(candidate, candidate.label, what)
        self._parts: list[_Volume | _Container] = []
        for candidate, filesystem in readable:
            try:
                self._parts.append(self._open_part(candidate, filesystem))
            except (CorruptionError, UnsupportedFeatureError) as exc:
                if len(readable) == 1:
                    raise
                first_error = first_error or exc
                what = (
                    "an APFS container"
                    if filesystem == partitions.APFS
                    else "an HFS+ volume"
                )
                self._set_aside(candidate, what, exc)
        if not self._parts:
            assert first_error is not None
            raise first_error
        image.end_open()
        self._units: list[_Unit] | None = None
        self._load_failure: ArchiveyError | None = None
        self._fatal: ArchiveyError | None = None
        self._trees: dict[int, apfs.FsTree] = {}
        self._names: list[str] | None = None
        # The volumes whose whole partition the run tables' CRC-32s cover (design
        # §7.2): their files are CHECKSUM, which ``verify_all()``'s pass proves.
        self._checked = [
            image.crc_covers(p.candidate.start, p.candidate.length) for p in self._parts
        ]
        # Each checked volume's check, made again at each listing.
        self._checks: dict[int, SpanningCheck] = {}
        # What the pass found, kept for every later ``verify_all()``: for each table
        # (by index in ``image.tables``) the error, or ``None`` when it matched; and
        # the image-wide one (data fork, master checksum).
        self._table_results: dict[int, CorruptionError | _NotRun | None] | None = None
        self._image_result: CorruptionError | None = None
        # Whether ``verify_all()`` will run the partition checks: only then are
        # checks made at listing (a context built by hand runs none).
        self._spanning = any(self._checked) and context.register_spanning_pass(
            self._check_partitions
        )

    # ── Open ─────────────────────────────────────────────────────────────────────────

    def _open_part(
        self, candidate: partitions.Candidate, filesystem: str | None
    ) -> _Volume | _Container:
        view = UdifSource(self._image, candidate.start, candidate.length)
        if filesystem == partitions.APFS:
            report = self._apfs_report(candidate)
            container = apfs.ApfsContainer(view, self._context, report)
            return _Container(container, candidate)
        return _Volume(hfsplus.HfsVolume(view, self._context), candidate)

    def _set_aside(
        self, candidate: partitions.Candidate, what: str, exc: ArchiveyError
    ) -> None:
        """Leave out a partition the open cannot read: a refused one is reported, a
        damaged one is the error the listing ends with."""
        if isinstance(exc, UnsupportedFeatureError):
            self._report_unlisted(
                candidate,
                candidate.label,
                f"{what} archivey does not read ({detail_of(exc)})",
            )
        else:
            self._open_failure = self._open_failure or exc

    def _report_unlisted(
        self, candidate: partitions.Candidate, name: str, what: str
    ) -> None:
        self._context.report(
            DiagnosticCode.ARCHIVE_UNLISTED_DATA,
            (
                f"The DMG partition {quoted(candidate.label)} ({candidate.length} bytes "
                f"at disk offset {candidate.start}) holds {what}. It is not listed."
            ),
            UnlistedDataContext(
                format="dmg",
                member_name=name,
                offset=candidate.start,
                compressed_size=candidate.length,
            ),
        )

    def _apfs_report(
        self, candidate: partitions.Candidate
    ) -> Callable[[str, str, int], None]:
        def report(structure: str, message: str, offset: int) -> None:
            self._image.report_structure(structure, message, candidate.start + offset)

        return report

    def _check_name(
        self, candidate: partitions.Candidate, filesystem: str | None
    ) -> None:
        """Report a map type or run table name that says another filesystem than the
        partition holds. The signature decides; the name only describes."""
        hint = candidate.hint
        if not hint:
            return
        holds = (
            partitions.APFS
            if filesystem == partitions.APFS
            else (
                partitions.HFS
                if filesystem
                in (partitions.HFS, partitions.HFSX, partitions.HFS_WRAPPER)
                else None
            )
        )
        if holds == hint:
            return
        self._image.report_structure(
            "partition_name",
            (
                f"The DMG partition {quoted(candidate.label)} at disk offset "
                f"{candidate.start} is named as {hint}, and holds "
                f"{filesystem or 'no filesystem archivey reads'}; its contents decide."
            ),
            candidate.start,
        )

    def _check_start(self, candidate: partitions.Candidate, hint: str) -> None:
        """Report a partition the map places elsewhere than the run table named for
        the same filesystem that overlaps it. The map's range is read."""
        end = candidate.start + candidate.length
        for table in self._image.tables:
            start = table.first_sector * partitions.SECTOR
            table_end = start + table.sector_count * partitions.SECTOR
            if (
                start == candidate.start
                or partitions.hint_from_name(table.name) != hint
            ):
                continue
            if start < end and candidate.start < table_end:
                self._image.report_structure(
                    "partition_start",
                    (
                        f"The DMG partition map places {quoted(candidate.label)} at disk "
                        f"offset {candidate.start}, and the run table {quoted(table.name)} "
                        f"at {start}; the map's range is read."
                    ),
                    candidate.start,
                )
                return

    # ── The volumes ──────────────────────────────────────────────────────────────────

    def _keep(self, nbytes: int, what: str) -> None:
        """Count what the APFS reading keeps for the life of the archive (object maps
        and filesystem trees, which member reads need) against
        ``max_metadata_bytes``, with what the listing holds and, for an archive read
        inside another, what the outer levels hold: ``charge_metadata`` lasts only
        for a listing."""
        self._context.charge_retained_metadata(nbytes, what=what)

    def _load(self) -> list[_Unit]:
        """The volumes to list, in partition order: each HFS+ volume, and each volume
        of each APFS container, whose checkpoint and volume superblocks are read here,
        at the first need. A container or volume that cannot be read is reported or
        remembered as the listing's error."""
        if self._units is not None:
            return self._units
        if self._fatal is not None:
            raise self._fatal
        units: list[_Unit] = []
        refused: list[str] = []
        failure: ArchiveyError | None = self._open_failure
        image = self._image
        for at, part in enumerate(self._parts):
            if isinstance(part, _Volume):
                units.append(_Unit(part.volume, None, part.candidate, at))
                continue
            try:
                volumes, refusals, lost = part.container.load(
                    lambda: image.budget(
                        apfs.SCAN_BUDGET, "scanning the APFS checkpoint area"
                    ),
                    self._keep,
                )
            except ArchiveyError as exc:
                failure = failure or exc
                continue
            units.extend(_Unit(None, v, part.candidate, at) for v in volumes)
            for each in refusals:
                refused.append(each.reason)
                self._report_unlisted(
                    part.candidate,
                    each.name,
                    f"{each.reason} named {quoted(each.name)}",
                )
            if lost and failure is None:
                failure = CorruptionError(
                    f"{len(lost)} volumes of the APFS container cannot be read: {lost[0]}"
                )
        if not units:
            if refused and failure is None:
                more = f" and {len(refused) - 1} more" if len(refused) > 1 else ""
                failure = UnsupportedFeatureError(
                    f"The DMG disk image holds no volume archivey reads: it holds "
                    f"{refused[0]}{more}"
                )
            if failure is None:
                failure = UnsupportedFeatureError(
                    "The DMG disk image holds no volume archivey reads: its APFS "
                    "container holds no volume"
                )
            # Kept, so a later call raises it again without a second scan and
            # without reporting each refused volume again.
            self._fatal = failure
            raise failure
        self._units = units
        self._load_failure = failure
        return units

    def _tree(self, index: int) -> apfs.FsTree:
        tree = self._trees.get(index)
        if tree is None:
            volume = self._load()[index].apfs
            assert volume is not None
            tree = self._trees[index] = volume.walk()
        return tree

    # ── Listing ──────────────────────────────────────────────────────────────────────

    def _volume_names(self) -> list[str]:
        """Each volume's top-level directory, or ``""`` for the one volume of an image
        that holds one. Read at the first listing (the names are in the catalogs)."""
        if self._names is None:
            units = self._load()
            if len(units) == 1:
                self._names = [""]
            else:
                self._names = volume_names(
                    [self._label(u, listing=True) for u in units]
                )
        return self._names

    def _label(self, unit: _Unit, *, listing: bool = False) -> str:
        """The volume's name, or ``""`` for one that cannot be read. A ``listing`` that
        has crossed its limit raises instead; ``archive_info()`` runs outside one, where
        ``listing_refused`` is what an earlier listing left."""
        if unit.apfs is not None:
            return unit.apfs.name
        assert unit.hfs is not None
        try:
            return unit.hfs.volume_name()
        except ArchiveyError:
            if listing and self._image.listing_refused:
                raise
            return ""  # the listing reaches the same damage and raises it

    @override
    def iter_members(self) -> Iterator[MemberRecord[Locator]]:
        """Every member of every volume, in partition order, each HFS+ volume in
        catalog order (parent folder id, then name), each APFS volume a directory at a
        time from the root. Damage in one volume stops or thins that volume's listing;
        the other volumes are listed, then the first error is raised.

        Where reading a volume's files in that order would decode a compressed run
        twice, that volume's members come in data order instead
        (:meth:`_in_data_order`), as CAB sorts its file table: each run is then
        decoded once. Each locator carries its member's place in the order, which
        tells ``UdifImage.member_reads`` which reads make a pass in listing order."""
        self._image.listing_refused = False
        units = self._load()
        names = self._volume_names()
        failure = self._load_failure
        check = None
        position = 0
        for index, unit in enumerate(units):
            walk: HfsWalk | ApfsWalk
            if unit.hfs is not None:
                walk = HfsWalk(
                    self._context, self._image, unit.hfs, index, names[index]
                )
            else:
                assert unit.apfs is not None
                walk = ApfsWalk(
                    self._context,
                    self._image,
                    unit.apfs,
                    self._tree(index),
                    index,
                    names[index],
                )
            # One check per partition, made at its first volume: the volumes of an
            # APFS container share it.
            if index == 0 or units[index - 1].part != unit.part:
                check = None
                if self._spanning and self._checked[unit.part]:
                    check = self._checks[unit.part] = self._context.spanning_check(
                        ("dmg partition", unit.part)
                    )
            for record in self._ordered(unit, walk.members()):
                locator = record.locator
                if locator is not None:
                    locator = locator._replace(position=position)
                    record = record._replace(locator=locator)
                position += 1
                # A file whose read is refused proves nothing, whatever the CRC says.
                if check is not None and (
                    locator is not None and locator.refusal is None
                ):
                    check.cover(record.member)
                if self._encrypted:
                    record.member.is_encrypted = True
                yield record
            if failure is None:
                failure = walk.failure
        if failure is not None:
            raise failure

    def _ordered(
        self, unit: _Unit, walk: Iterator[MemberRecord[Locator]]
    ) -> Iterator[MemberRecord[Locator]]:
        """A volume's walk, whole, in the order :meth:`_in_data_order` picks; then
        the error that stopped it, if any. The walk is held only while it fits the
        listing limits (``max_members``, and ``max_metadata_bytes`` at a rough
        weight per member): past either, the members come in listing order as they
        are walked, and archivey refuses the listing at its limit."""
        limits = self._context.config.listing_limits
        records: list[MemberRecord[Locator]] = []
        weight = 0
        too_many = False
        try:
            for record in walk:
                records.append(record)
                weight += str_retained_bytes(record.member.name) + _HELD_MEMBER_BYTES
                if (
                    limits.max_members is not None and len(records) > limits.max_members
                ) or (
                    limits.max_metadata_bytes is not None
                    and weight > limits.max_metadata_bytes
                ):
                    too_many = True
                    break
        except ArchiveyError:
            yield from self._in_data_order(unit, records)
            raise
        if too_many:
            yield from records
            yield from walk
            return
        yield from self._in_data_order(unit, records)

    def _in_data_order(
        self, unit: _Unit, records: list[MemberRecord[Locator]]
    ) -> list[MemberRecord[Locator]]:
        """A volume's members in listing order, or, where reading the files in that
        order would decode a compressed run twice, in data order.

        The run cache holds a few runs (``udif.CACHE_RUNS``). Writers lay files out
        as they copy them, so reading in listing order decodes each run once. In
        another layout each file would decode a whole run again; the check replays
        the cache over each file's disk ranges, with nothing read
        (``UdifImage.decodes_twice``). Then the order is: directories and the other
        members with no data ranges, in listing order (a directory still comes before
        its contents); the files, by the disk offset of their first byte; the hard
        links, in listing order (each after the member it names). As for SquashFS
        fragments and CAB folders, the order changes for ``members()`` too."""
        ranges = [self._ranges(unit, record) for record in records]
        if not self._image.decodes_twice(r for r in ranges if r):
            return records
        first: list[MemberRecord[Locator]] = []
        files: list[tuple[int, int, MemberRecord[Locator]]] = []
        links: list[MemberRecord[Locator]] = []
        for index, (record, spans) in enumerate(zip(records, ranges, strict=True)):
            if record.member.type is MemberType.HARDLINK:
                links.append(record)
            elif spans:
                files.append((spans[0][0], index, record))
            else:
                first.append(record)
        files.sort(key=lambda item: item[:2])
        return [*first, *(record for _, _, record in files), *links]

    def _ranges(
        self, unit: _Unit, record: MemberRecord[Locator]
    ) -> list[tuple[int, int]]:
        """The disk ranges a read of the member's data reads, in order, as far as
        the listing knows them without reading more: an HFS+ fork's eight extents in
        its record (the overflow ones are left out), an APFS stream's extents. Empty
        for a member with no data, a refused one, and decmpfs data kept in its
        attribute."""
        locator = record.locator
        if locator is None or locator.refusal is not None or not record.member.is_file:
            return []
        if isinstance(locator, FileData):
            volume = unit.hfs
            assert volume is not None
            if locator.decmpfs is None:
                fork = hfsplus.data_fork(locator.record)
            else:
                fork = hfsplus.resource_fork(locator.record)
            base = getattr(volume.source, "start", 0)
            size = volume.header.block_size
            left = fork.size
            spans: list[tuple[int, int]] = []
            for start, count in fork.extents:
                if left <= 0:
                    break
                length = min(count * size, left)
                spans.append((base + start * size, base + start * size + length))
                left -= length
            return spans
        volume = unit.apfs
        assert volume is not None
        tree = self._tree(locator.volume)
        inode = tree.inodes.get(locator.oid)
        if inode is None:
            return []
        stream = inode.stream
        if locator.compressed:
            rsrc = tree.xattrs.get(locator.oid, {}).get(apfs.RESOURCE_FORK_XATTR)
            if rsrc is None or rsrc.value is not None:
                return []
            stream = rsrc.stream
        flat = tree.extents.get(stream)
        if flat is None:
            return []
        blocks = volume.container._blocks
        base = getattr(volume.container.source, "start", 0)
        return [
            (
                base + flat[i + 2] * blocks.size,
                base + (flat[i + 2]) * blocks.size + flat[i + 1],
            )
            for i in range(0, len(flat), 3)
            if flat[i + 2]
        ]

    @override
    def open_member(
        self, member: ArchiveMember, locator: FileData | ApfsData | None
    ) -> MemberData:
        # archivey opens only a FILE: a hard link reaches the member it names.
        assert locator is not None, member.name
        if locator.refusal is not None:
            error, message = locator.refusal
            raise error(message)
        if isinstance(locator, ApfsData):
            return self._open_apfs(locator)
        volume = self._load()[locator.volume].hfs
        assert volume is not None
        cnid, record = locator.cnid, locator.record
        if locator.decmpfs is not None:
            value = hfsplus.attribute_value(volume, cnid, locator.decmpfs)
            rsrc = hfsplus.resource_fork(record)
            return self._decmpfs_data(
                value,
                cnid,
                rsrc.size,
                lambda: volume.fork_reader(cnid, hfsplus.RESOURCE_FORK, rsrc),
                locator.position,
            )
        fork = hfsplus.data_fork(record)
        read = volume.fork_reader(cnid, hfsplus.DATA_FORK, fork)
        piece = hfsplus.READ_PIECE

        def read_piece(i: int) -> bytes:
            return read(i * piece, min(piece, fork.size - i * piece))

        read_block = self._image.member_reads(read_piece, locator.position)
        return MemberData(block_stream(fork.size, piece, read_block), bounded=True)

    def _open_apfs(self, locator: ApfsData) -> MemberData:
        volume = self._load()[locator.volume].apfs
        assert volume is not None
        tree = self._tree(locator.volume)
        inode = tree.inodes[locator.oid]
        what = f"APFS file {locator.oid}"
        if not locator.compressed:
            read, _ = apfs.stream_reader(volume, tree, inode.stream, inode.size, what)
            stream = block_stream(
                inode.size,
                apfs.READ_PIECE,
                self._image.member_reads(
                    apfs.read_pieces(inode.size, read), locator.position
                ),
            )
            return MemberData(stream, bounded=True)
        xattrs = tree.xattrs.get(locator.oid, {})
        value = apfs.xattr_value(
            volume,
            tree,
            xattrs[apfs.DECMPFS_XATTR],
            hfsplus.DECMPFS_KEEP,
            f"the com.apple.decmpfs attribute of {what}",
        )
        rsrc = xattrs.get(apfs.RESOURCE_FORK_XATTR)

        def open_fork() -> Callable[[int, int], bytes]:
            assert rsrc is not None
            if rsrc.value is not None:
                return _bytes_reader(rsrc.value, what)
            read, _ = apfs.stream_reader(
                volume, tree, rsrc.stream, rsrc.size, f"the resource fork of {what}"
            )
            return read

        return self._decmpfs_data(
            value,
            locator.oid,
            rsrc.size if rsrc is not None else 0,
            open_fork,
            locator.position,
        )

    def _decmpfs_data(
        self,
        attribute: bytes,
        file_id: int,
        fork_size: int,
        open_fork: Callable[[], Callable[[int, int], bytes]],
        position: int,
    ) -> MemberData:
        """A compressed file's data, from its ``com.apple.decmpfs`` ``attribute`` and,
        when that says so, the resource fork ``open_fork`` opens."""
        header = hfsplus.parse_decmpfs(attribute)
        read_chunk = hfsplus.decmpfs_reader(
            self._context, file_id, header, fork_size, open_fork
        )
        stream = block_stream(
            header.size,
            hfsplus.DECMPFS_CHUNK,
            self._image.member_reads(read_chunk, position),
        )
        return MemberData(stream, bounded=True)

    # ── The checksum pass (design §7.2) ──────────────────────────────────────────────

    def _check_partitions(self, check_open: Callable[[], None]) -> None:
        """``verify_all()``'s pass: check each CRC-32 table that overlaps a checked
        volume's partition, whole, once; then pass or fail each volume's check. One
        table that overlaps two partitions fails both.

        The runs the pass decodes or reads (compressed and raw: several runs may
        point at the same stored bytes) are held to the archive-wide ratio
        (``DecoderLimits.max_ratio`` against the file's size), on their own total:
        member reads have their own. Past it, the pass stops, and the checks it did
        not finish did not run (``SpanningCheck.did_not_run``), as for a codec the
        policy refuses: no damage was found, but nothing proves those files either.
        """
        image = self._image
        over = {
            index: image.tables_over(v.candidate.start, v.candidate.length)
            for index, v in enumerate(self._parts)
            if self._checked[index]
        }
        results = self._table_results
        if results is None:
            results = dict[int, CorruptionError | _NotRun | None]()
            draw = self._pass_draw()
            stopped: ArchiveyError | None = None
            for table_indexes in over.values():
                for t in table_indexes:
                    if t in results:
                        continue
                    if stopped is not None:
                        results[t] = _NotRun(stopped)
                        continue
                    results[t] = result = self._check_table(t, draw, check_open)
                    if isinstance(result, _NotRun) and isinstance(
                        result.cause, ResourceLimitError
                    ):
                        stopped = result.cause
            self._image_result = self._check_image(check_open)
            self._table_results = results
        for index, table_indexes in over.items():
            check = self._checks.get(index)
            if check is None:
                continue  # not listed yet: nothing covered
            found = [results[t] for t in table_indexes if results[t] is not None]
            if self._image_result is not None:
                found.append(self._image_result)
            failure = next((r for r in found if isinstance(r, CorruptionError)), None)
            if failure is not None:
                error = check.failed(failure.raw_message)
                error.__cause__ = failure.__cause__
            elif found:
                not_run = found[0]
                assert isinstance(not_run, _NotRun)
                check.did_not_run(not_run.cause)
            else:
                check.passed()

    def _pass_draw(self) -> Callable[[int], None]:
        context = self._context
        size = self._image.file_size
        total = 0

        def draw(n: int) -> None:
            nonlocal total
            total += n
            context.check_archive_ratio(
                total, archive_size=size, what="runs the DMG checksum pass read"
            )

        return draw

    def _check_table(
        self, t: int, draw: Callable[[int], None], check_open: Callable[[], None]
    ) -> CorruptionError | _NotRun | None:
        """Table ``t``'s CRC-32: ``None`` when it matches, the damage when it does not
        or a run does not decode, or why it could not be checked."""
        table = self._image.tables[t]
        try:
            crc = self._image.table_crc(table, draw, check_open)
        except CorruptionError as exc:
            if is_callback_error(exc):
                raise
            error = CorruptionError(
                f"the DMG run table {quoted(table.name)} could not be checked: "
                f"{exc.raw_message}"
            )
            error.__cause__ = exc
            return error
        except (UnsupportedFeatureError, ResourceLimitError) as exc:
            if isinstance(exc, ResourceUnavailableError) or is_callback_error(exc):
                raise
            return _NotRun(exc)
        if crc != table.checksum:
            return CorruptionError(
                f"the DMG run table {quoted(table.name)} (disk sectors "
                f"{table.first_sector} to {table.first_sector + table.sector_count}) "
                f"decodes to CRC-32 0x{crc:08x}, not the 0x{table.checksum:08x} it "
                "stores"
            )
        return None

    def _check_image(self, check_open: Callable[[], None]) -> CorruptionError | None:
        """The ``koly`` block's checksums, when they are CRC-32s: the data fork's (its
        stored bytes, read once more) and the master checksum (a CRC-32 of the tables'
        CRC-32s in property-list order, checked only when every table has one)."""
        image = self._image
        koly = image.koly
        assert koly is not None  # a raw disk has no checksum, so no pass
        master = crc32_value(koly.master_checksum)
        checksums = image.plist_checksums
        if master is not None and all(c is not None for c in checksums):
            got = zlib.crc32(b"".join(struct.pack(">I", c) for c in checksums))
            if got != master:
                return CorruptionError(
                    f"the UDIF master checksum is 0x{master:08x}, and the run tables' "
                    f"CRC-32s give 0x{got:08x}"
                )
        stored = crc32_value(koly.data_checksum)
        if stored is not None:
            got = image.data_fork_crc(check_open)
            if got != stored:
                return CorruptionError(
                    f"the UDIF data fork ({koly.data_fork_length} bytes at offset "
                    f"{koly.data_fork_offset}) has CRC-32 0x{got:08x}, not the "
                    f"0x{stored:08x} the koly block stores"
                )
        return None

    @override
    def archive_info(self) -> ReaderArchiveInfo:
        try:
            units = self._load()
        except ArchiveyError:
            units = []
        labels = [self._label(u) for u in units]
        apfs_names = [u.apfs.name for u in units if u.apfs is not None]
        if units:
            first = units[0]
            filesystem = (
                "APFS"
                if first.apfs is not None
                else "HFSX"
                if first.hfs is not None and first.hfs.hfsx
                else "HFS+"
            )
        else:
            filesystem = "APFS" if isinstance(self._parts[0], _Container) else "HFS+"
        extra = ArchiveInfoExtra(
            {
                DmgExtra.FILESYSTEM: filesystem,
                DmgExtra.PARTITION_SCHEME: self._scheme,
                DmgExtra.RUN_CODECS: sorted(self._image.run_codecs),
                DmgExtra.VOLUMES: labels,
                DmgExtra.CODE_SIGNATURE: self._image.code_signature,
            }
        )
        if apfs_names:
            extra[DmgExtra.APFS_VOLUMES] = apfs_names
        if self._encryption is not None:
            extra[DmgExtra.ENCRYPTION] = self._encryption
        if len(labels) == 1:
            extra[DmgExtra.VOLUME_NAME] = labels[0]
        return ReaderArchiveInfo(
            # The koly signature holds version 4. A raw disk has none.
            format_version=None if self._image.koly is None else "UDIF 4",
            is_encrypted=self._encrypted,
            extra=extra,
        )


def _bytes_reader(data: bytes, what: str) -> Callable[[int, int], bytes]:
    def read(offset: int, n: int) -> bytes:
        if offset + n > len(data):
            raise TruncatedError(
                f"the resource fork of {what} ends at byte {len(data)}, before byte "
                f"{offset + n}"
            )
        return data[offset : offset + n]

    return read


def _refuse_version_1(source: ReaderSource) -> None:
    size = source.size
    if size is None:
        with source.view(0) as view:
            size = view.seek(0, io.SEEK_END)
    if size < len(ENCRYPTED_V1):
        return
    if source.read_at(size - len(ENCRYPTED_V1), len(ENCRYPTED_V1)) == ENCRYPTED_V1:
        raise UnsupportedFeatureError(
            "The file is an encrypted DMG disk image in the version 1 (cdsaencr) "
            "layout, which archivey does not read."
        )


def _open_encrypted(
    source: ReaderSource, context: ReaderContext
) -> NeedsPassword[encrypted_image.ImageKeys, IndexedReader[Any]]:
    """The password request for an ``encrcdsa`` image; its ``then`` opens the
    decrypted image (design §6B)."""
    header = encrypted_image.read_header(source)
    unlocker = encrypted_image.Unlocker(source, header, context)

    def then(
        keys: encrypted_image.ImageKeys, verdict: PasswordConfirmVerdict
    ) -> DmgReader:
        image = encrypted_image.EncryptedDmgSource(
            source, header, keys, unlocker.ciphers
        )
        # A read-write (UDRW) image is the raw disk, encrypted.
        if not keys.has_koly and not starts_a_disk(image):
            raise UnsupportedFeatureError(
                "The encrypted DMG disk image has no koly block at the end of its "
                "decrypted data, and that data does not start as a disk with a "
                "partition map or an HFS+ or APFS volume does: it holds something "
                "archivey does not read, or it is damaged."
            )
        return DmgReader(image, context, encryption=f"AES-{header.key_size * 8}")

    return NeedsPassword("the disk image", unlocker.check, then=then)


def _refuse_unreadable(found: list[tuple[partitions.Candidate, str | None]]) -> None:
    """No volume archivey reads: refuse, naming what the image holds instead."""
    kinds = {fs for _, fs in found}
    if partitions.HFS_WRAPPER in kinds:
        raise UnsupportedFeatureError(
            "HFS (standard) volumes, and HFS+ volumes inside an HFS wrapper, are not "
            "supported"
        )
    labels = ", ".join(repr(c.label) for c, _ in found) or "none"
    raise UnsupportedFeatureError(
        f"The DMG disk image holds no HFS+ or APFS filesystem. Its partitions: {labels}."
    )


class DmgHandler(IndexedFormatHandler):
    """UDIF disk images (``.dmg``) holding HFS+, HFSX or APFS volumes, and raw disks or
    volumes, which archivey itself recognises (``internal/hint_checks.py``)."""

    format = DMG
    extra_keys = (
        DmgExtra.XATTRS,
        DmgExtra.RESOURCE_FORK_SIZE,
        DmgExtra.FILESYSTEM,
        DmgExtra.VOLUME_NAME,
        DmgExtra.VOLUMES,
        DmgExtra.APFS_VOLUMES,
        DmgExtra.PARTITION_SCHEME,
        DmgExtra.RUN_CODECS,
        DmgExtra.CODE_SIGNATURE,
        DmgExtra.ENCRYPTION,
    )
    # No ``.dmg`` extension: many files named so are raw disks or renamed zips. The
    # ``koly`` block is the claim, not the name.
    extensions = ()
    non_seekable_reason = (
        "its run tables are at the end of the image and the filesystem metadata can "
        "be anywhere in it"
    )
    # A ``koly`` block or an encrypted (v2) header at the start. The usual ``koly``
    # block ends the image and the v1 encrypted image ends with ``cdsaencr``: those
    # trailers are past what a handler's ``magic`` can say, so core's format table
    # (``internal/format_table.py``) declares them.
    magic = (Magic(0, KOLY_SIGNATURE), Magic(0, ENCRYPTED_V2))
    uses_encoding = False
    supports_password = True

    @override
    def open(
        self, source: ReaderSource, context: ReaderContext
    ) -> DmgReader | NeedsPassword[encrypted_image.ImageKeys, IndexedReader[Any]]:
        if encrypted_image.is_encrypted(source):
            return _open_encrypted(source, context)
        _refuse_version_1(source)
        return DmgReader(source, context)
