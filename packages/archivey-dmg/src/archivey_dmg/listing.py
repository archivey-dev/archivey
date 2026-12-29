"""The listing of a DMG image's volumes: the members made from an HFS+ volume's
catalog and attributes (:class:`HfsWalk`) and from an APFS volume's filesystem tree
(:class:`ApfsWalk`), each with where its bytes are (:class:`FileData`,
:class:`ApfsData`).

A walk yields what it can of a damaged volume and keeps the error in ``failure``, which
:class:`~.dmg.DmgReader` raises once every volume is listed.
"""

from __future__ import annotations

import stat
from collections.abc import Container, Iterator, Mapping
from typing import NamedTuple

from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    ResourceLimitError,
    UnsupportedFeatureError,
)
from archivey.formats import (
    ArchiveStructureContext,
    MemberHeaderRecordContext,
    MemberRecord,
    ReaderContext,
    TimeField,
    str_retained_bytes,
)
from archivey.terminal import quoted
from archivey.types import (
    EXTRA_SPECIAL_FILE_TYPE,
    ArchiveMember,
    MemberType,
)
from archivey_dmg import DmgExtra, apfs, hfsplus
from archivey_dmg.udif import UdifImage, detail_of


class FileData(NamedTuple):
    """Where a file's bytes are: its record in a volume, or why it cannot be read."""

    volume: int
    cnid: int  # the file whose forks hold the data (a hard link's inode)
    record: bytes  # its catalog file record
    decmpfs: hfsplus.Attribute | None  # its com.apple.decmpfs, when compressed
    refusal: tuple[type[ArchiveyError], str] | None = None
    position: int = -1  # its place in the listing (``iter_members``)


class ApfsData(NamedTuple):
    """Where an APFS file's bytes are: its inode in a volume, or why it cannot be
    read."""

    volume: int
    oid: int
    compressed: bool
    refusal: tuple[type[ArchiveyError], str] | None = None
    position: int = -1  # its place in the listing (``iter_members``)


Locator = FileData | ApfsData | None


def _bad_name(name: str) -> bool:
    """Whether a stored directory-entry name cannot be one component of a member
    path: empty, ``.``, ``..``, or holding ``/`` or a NUL. Only damage or a crafted
    image stores one. Both walks use it; an HFS+ name never holds ``/`` here, since
    ``hfsplus`` shows a stored ``/`` as ``:``."""
    return name in ("", ".", "..") or "/" in name or "\0" in name


def _counted(count: int, noun: str) -> str:
    """``1 record``, ``2 records``."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _add_small_xattrs(
    member: ArchiveMember, found: Mapping[str, bytes | None], hidden: Container[str]
) -> None:
    """D2: the extended attributes ``found`` in ``member.extra``, by name, without the
    ``hidden`` ones. A value over ``XATTR_VALUE_MAX`` bytes, or one ``found`` gives as
    ``None`` because it is stored in a fork or stream, is shown as ``None``."""
    xattrs = {
        name: None
        if value is not None and len(value) > hfsplus.XATTR_VALUE_MAX
        else value
        for name, value in found.items()
        if name not in hidden
    }
    if xattrs:
        member.extra[DmgExtra.XATTRS] = xattrs


def _target_too_long(
    context: ReaderContext, member: ArchiveMember, filesystem: str, size: int
) -> None:
    context.link_target_unavailable(
        member,
        reason="too_long",
        message=(
            f"The {filesystem} symlink {quoted(member.name)} stores a {size}-byte "
            f"target, more than the {hfsplus.SYMLINK_MAX} bytes macOS allows."
        ),
        target_in_archive=True,
    )


def _target_unreadable(
    context: ReaderContext, member: ArchiveMember, filesystem: str, exc: ArchiveyError
) -> None:
    context.link_target_unavailable(
        member,
        reason="damaged",
        message=(
            f"The target of the {filesystem} symlink {quoted(member.name)} cannot be "
            f"read: {detail_of(exc)}"
        ),
        target_in_archive=True,
    )


class _Orphan:
    """A catalog record whose folder the catalog does not hold."""


_ORPHAN = _Orphan()


class HfsWalk:
    """The listing of one HFS+ volume: two passes over its catalog (``hfsplus``), the
    attributes, and the members made from them."""

    def __init__(
        self,
        context: ReaderContext,
        image: UdifImage,
        volume: hfsplus.HfsVolume,
        index: int,
        top: str,
    ) -> None:
        self._context = context
        self._image = image
        self._volume = volume
        self._index = index
        self._top = top
        self.failure: ArchiveyError | None = None
        # A hard link's inode: the path of the first member that names it.
        self._linked: dict[int, str] = {}

    def _charge(self, nbytes: int, what: str) -> None:
        self._context.charge_metadata(nbytes, what=what)

    def members(self) -> Iterator[MemberRecord[Locator]]:
        volume = self._volume
        catalog, failure = hfsplus.read_catalog(volume, self._charge)
        if catalog.bad_threads:
            first = catalog.bad_threads[0]
            count = len(catalog.bad_threads)
            has = "has" if count == 1 else "have"
            self._context.report(
                DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT,
                f"{_counted(count, 'HFS+ folder')} {has} a thread record that is "
                "missing, unreadable, or names another parent or name (the first is "
                f"folder {first}); the folder records decide the paths.",
                ArchiveStructureContext(
                    format="dmg", structure="folder_thread", offset=first
                ),
            )
        attrs, bad, attr_failure = hfsplus.read_attributes(volume, self._charge)
        self._attrs = attrs
        self._bad = bad
        self._catalog = catalog
        self._paths: dict[int, str | None] = {hfsplus.ROOT_FOLDER: ""}
        self._hidden: dict[int, bool] = {hfsplus.ROOT_FOLDER: False}
        self._looped: set[int] = set()
        # (parent path, name) of each record whose name cannot be a path component,
        # and the records left out because a folder above them has such a name.
        self._bad_names: list[tuple[str, str]] = []
        self._inside_bad = 0
        self._bad_above: dict[int, bool] = {hfsplus.ROOT_FOLDER: False}
        # The repeated folder ids whose first record has been listed, and the later
        # records, left out.
        self._listed_repeats: set[int] = set()
        self._repeats: list[hfsplus.Entry] = []
        orphans = 0
        try:
            for entry in hfsplus.catalog_entries(volume):
                made = self._member(entry)
                if made is None:
                    continue
                if isinstance(made, _Orphan):
                    orphans += 1
                    continue
                yield made
        except ArchiveyError as exc:
            failure = exc
        if failure is None and self._looped:
            first = min(self._looped)
            failure = CorruptionError(
                f"the HFS+ folder {first}'s parent chain loops, so {orphans} "
                "records of the catalog are not listed"
            )
        elif failure is None and self._bad_names:
            where, bad = self._bad_names[0]
            count = len(self._bad_names)
            has, are = ("has", "is") if count == 1 else ("have", "are")
            first = "the first is " if count > 1 else ""
            below = ""
            if self._inside_bad:
                inside = self._inside_bad
                verb = "is" if inside == 1 else "are"
                below = f", nor {verb} {_counted(inside, 'record')} inside such folders"
            if orphans:
                verb = "is" if orphans == 1 else "are"
                below += (
                    f"; also, {_counted(orphans, 'record')} {verb} in folders the "
                    "catalog does not hold"
                )
            failure = CorruptionError(
                f"{_counted(count, 'record')} of the HFS+ catalog {has} a name that "
                f"cannot be a path component ({first}{quoted(bad)} in the folder "
                f"{quoted(where or '/')}) and {are} not listed{below}"
            )
        elif failure is None and self._repeats:
            first = self._repeats[0]
            count = len(self._repeats)
            has, are = ("has", "is") if count == 1 else ("have", "are")
            failure = CorruptionError(
                f"{_counted(count, 'folder record')} of the HFS+ catalog {has} the id "
                f"of a folder before {'it' if count == 1 else 'them'} and {are} not "
                f"listed: the folder {first.cnid} is reached twice, the second time as "
                f"{quoted(first.name)}"
            )
        elif failure is None and orphans:
            failure = CorruptionError(
                f"{orphans} records of the HFS+ catalog are in folders the catalog "
                "does not hold"
            )
        self.failure = failure or attr_failure

    def _is_hidden(self, cnid: int) -> bool:
        """Whether folder ``cnid`` is a hidden folder or inside one. Its parent chain
        reaches the root: ``folder_path`` checked it."""
        chain = []
        at = cnid
        while at not in self._hidden:
            if at in self._catalog.hidden:
                self._hidden[at] = True
                break
            chain.append(at)
            at = self._catalog.folders[at][0]
        hidden = self._hidden[at]
        for each in chain:
            self._hidden[each] = hidden
        return hidden

    def _in_bad_folder(self, cnid: int) -> bool:
        """Whether folder ``cnid``, or a folder above it, has a name that cannot be a
        path component. Its parent chain reaches the root: ``folder_path`` checked
        it."""
        folders = self._catalog.folders
        chain = []
        at = cnid
        while at not in self._bad_above:
            if _bad_name(folders[at][1]):
                self._bad_above[at] = True
                break
            chain.append(at)
            at = folders[at][0]
        bad = self._bad_above[at]
        for each in chain:
            self._bad_above[each] = bad
        return bad

    def _member(self, entry: hfsplus.Entry) -> MemberRecord[Locator] | None | _Orphan:
        folder = hfsplus.is_folder(entry)
        if folder and entry.cnid in self._catalog.repeated:
            if entry.cnid in self._listed_repeats:
                self._repeats.append(entry)
                return None
            self._listed_repeats.add(entry.cnid)
        if folder and entry.cnid == hfsplus.ROOT_FOLDER:
            if not self._top:
                return None
            return self._folder_member(entry, self._top)
        if folder and entry.cnid in self._catalog.hidden:
            return None
        parent = hfsplus.folder_path(
            self._catalog.folders, self._paths, entry.parent, self._looped, self._charge
        )
        if parent is None:
            return _ORPHAN
        if self._is_hidden(entry.parent):
            return None
        if (
            not folder
            and entry.parent == hfsplus.ROOT_FOLDER
            and self._is_journal(entry)
        ):
            return None
        # After the hidden-folder checks: the name of the private-data folder
        # (``hfsplus.PRIVATE_DATA``) holds NULs, so it would count as a bad name.
        if self._in_bad_folder(entry.parent):
            self._inside_bad += 1
            return None
        if _bad_name(entry.name):
            self._bad_names.append((parent, entry.name))
            return None
        within = f"{parent}/{entry.name}" if parent else entry.name
        path = f"{self._top}/{within}" if self._top else within
        if folder:
            return self._folder_member(entry, path)
        return self._file_member(entry, path)

    def _is_journal(self, entry: hfsplus.Entry) -> bool:
        blocks = self._volume.journal_blocks
        if blocks is None or entry.name not in hfsplus.JOURNAL_FILES:
            return False
        fork = hfsplus.data_fork(entry.record)
        first = fork.extents[0][0] if fork.extents else None
        want = blocks[0] if entry.name == ".journal" else blocks[1]
        return first == want

    def _base(self, path: str, info: hfsplus.FileInfo) -> ArchiveMember:
        member = ArchiveMember(
            type=MemberType.FILE,
            name=path,
            mode=info.mode & 0o7777 if info.mode else None,
            uid=info.uid,
            gid=info.gid,
        )
        if info.modified is not None:
            self._context.set_unix_time(
                member, "modified", info.modified, source="hfs+"
            )
        if info.created is not None:
            self._context.set_unix_time(member, "created", info.created, source="hfs+")
        return member

    def _folder_member(self, entry: hfsplus.Entry, path: str) -> MemberRecord[Locator]:
        member = self._base(path, hfsplus.file_info(entry.record))
        member.type = MemberType.DIRECTORY
        self._add_xattrs(member, entry.cnid, compressed=False)
        return MemberRecord(member, None)

    def _file_member(self, entry: hfsplus.Entry, path: str) -> MemberRecord[Locator]:
        info = hfsplus.file_info(entry.record)
        kind, _special = hfsplus.file_kind(info)
        if kind == hfsplus.FILE_LINK:
            return self._link_member(entry, path, info)
        member = self._base(path, info)
        if kind == hfsplus.DIRECTORY_LINK:
            self._add_xattrs(member, entry.cnid, compressed=False)
            member.size = 0
            return MemberRecord(
                member,
                self._refused(
                    entry,
                    UnsupportedFeatureError,
                    f"{quoted(path)} is an HFS+ directory hard link, which archivey does not "
                    "read",
                ),
            )
        return self._typed_member(member, entry, info)

    def _typed_member(
        self, member: ArchiveMember, entry: hfsplus.Entry, info: hfsplus.FileInfo
    ) -> MemberRecord[Locator]:
        """``member`` as what ``entry`` (the file, or a hard link's inode) is: a
        symlink, a special file, or a file with data."""
        path = member.name
        kind, special = hfsplus.file_kind(info)
        if hfsplus.finder_symlink_disagrees(info):
            self._context.report(
                DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT,
                (
                    f"The HFS+ file {quoted(path)} has a mode that says "
                    f"{'symlink' if kind == hfsplus.SYMLINK else 'not a symlink'} and "
                    "Finder information that says otherwise; the mode decides."
                ),
                ArchiveStructureContext(
                    format="dmg", structure="member_type", offset=entry.cnid
                ),
                member=member,
            )
        if kind == hfsplus.SYMLINK:
            member.type = MemberType.SYMLINK
            self._add_xattrs(member, entry.cnid, compressed=False)
            self._read_target(member, entry)
            return MemberRecord(member, None)
        if kind == hfsplus.SPECIAL:
            member.type = MemberType.OTHER
            member.extra[EXTRA_SPECIAL_FILE_TYPE] = special
            self._add_xattrs(member, entry.cnid, compressed=False)
            return MemberRecord(member, None)
        return MemberRecord(member, self._file_data(member, entry))

    def _link_member(
        self, entry: hfsplus.Entry, path: str, link_info: hfsplus.FileInfo
    ) -> MemberRecord[Locator]:
        """A file hard link: the first path to its inode is the file (or the symlink
        or special file that the inode is), each later one a ``HARDLINK`` to that path
        (links point backward only)."""
        link_id = link_info.special
        inode = self._catalog.inodes.get(link_id)
        if inode is None:
            member = self._base(path, link_info)
            member.size = 0
            self._add_xattrs(member, entry.cnid, compressed=False)
            return MemberRecord(
                member,
                self._refused(
                    entry,
                    CorruptionError,
                    f"the HFS+ hard link {quoted(path)} names inode {link_id}, which the "
                    "volume's private folder does not hold",
                ),
            )
        info = hfsplus.file_info(inode.record)
        member = self._base(path, info)
        first = self._linked.get(link_id)
        if first is not None:
            member.type = MemberType.HARDLINK
            member.link_target = first
            # The attributes are the inode's, which every path to it shares, and
            # so is what is hidden.
            compressed = bool(info.owner_flags & hfsplus.UF_COMPRESSED)
            self._add_xattrs(member, inode.cnid, compressed=compressed)
            return MemberRecord(member, None)
        self._linked[link_id] = path
        self._charge(str_retained_bytes(path) + 32, "the HFS+ hard links")
        return self._typed_member(member, inode, info)

    def _refused(
        self, entry: hfsplus.Entry, error: type[ArchiveyError], message: str
    ) -> FileData:
        return FileData(self._index, entry.cnid, entry.record, None, (error, message))

    def _file_data(self, member: ArchiveMember, entry: hfsplus.Entry) -> FileData:
        """Where ``member``'s bytes are: the data fork of ``entry`` (the file, or a
        hard link's inode), or its decmpfs data. Sets the size."""
        info = hfsplus.file_info(entry.record)
        compressed = bool(info.owner_flags & hfsplus.UF_COMPRESSED)
        self._add_xattrs(member, entry.cnid, compressed=compressed)
        if not compressed:
            member.size = hfsplus.data_fork(entry.record).size
            rsrc = hfsplus.resource_fork(entry.record).size
            if rsrc:
                member.extra[DmgExtra.RESOURCE_FORK_SIZE] = rsrc
            return FileData(self._index, entry.cnid, entry.record, None)
        attribute = self._attrs.get(entry.cnid, {}).get(hfsplus.DECMPFS)
        problem = None
        size = 0
        if attribute is None:
            problem = (
                "has the compressed flag and no com.apple.decmpfs attribute"
                if entry.cnid not in self._bad
                else "has a com.apple.decmpfs attribute that cannot be read"
            )
        else:
            head = attribute.value
            if attribute.fork is not None:
                try:
                    head = hfsplus.attribute_value(self._volume, entry.cnid, attribute)
                except ArchiveyError as exc:
                    if self._image.listing_refused:
                        raise
                    problem = (
                        "has a com.apple.decmpfs attribute that cannot be read "
                        f"({detail_of(exc)})"
                    )
            if head is not None and problem is None:
                try:
                    size = hfsplus.parse_decmpfs(head).size
                except ArchiveyError as exc:
                    problem = (
                        f"has a damaged com.apple.decmpfs attribute ({detail_of(exc)})"
                    )
        if problem is not None:
            member.size = 0
            return self._refused(
                entry, CorruptionError, f"the HFS+ file {quoted(member.name)} {problem}"
            )
        member.size = size
        return FileData(self._index, entry.cnid, entry.record, attribute)

    def _read_target(self, member: ArchiveMember, entry: hfsplus.Entry) -> None:
        """A symlink's target: its data fork, at most ``SYMLINK_MAX`` bytes."""
        fork = hfsplus.data_fork(entry.record)
        if fork.size > hfsplus.SYMLINK_MAX:
            _target_too_long(self._context, member, "HFS+", fork.size)
            return
        try:
            read = self._volume.fork_reader(entry.cnid, hfsplus.DATA_FORK, fork)
            raw = read(0, fork.size)
        except ArchiveyError as exc:
            if self._image.listing_refused:
                raise
            _target_unreadable(self._context, member, "HFS+", exc)
            return
        member.link_target, _ = self._context.decode_name_and_encoding(raw)
        # The target as stored, whatever codec presents it.
        member.size = len(raw)

    def _add_xattrs(
        self, member: ArchiveMember, cnid: int, *, compressed: bool
    ) -> None:
        """D2: the extended attributes' names and small values, and the resource
        fork's size, in ``extra``. A compressed file's decmpfs attribute and resource
        fork hold its data, so they are not listed."""
        if cnid in self._bad:
            self._context.report(
                DiagnosticCode.MEMBER_HEADER_RECORD_SKIPPED,
                (
                    f"An extended attribute record of the HFS+ file {quoted(member.name)} "
                    "cannot be read; the member is listed without it."
                ),
                MemberHeaderRecordContext(record="xattr", reason="damaged record"),
                member=member,
            )
        _add_small_xattrs(
            member,
            {
                name: attr.value if attr.fork is None else None
                for name, attr in self._attrs.get(cnid, {}).items()
            },
            {hfsplus.DECMPFS} if compressed else (),
        )


class ApfsWalk:
    """The listing of one APFS volume: its filesystem tree, walked a directory at a
    time from the root, each directory's entries in name order (design §6A.6)."""

    def __init__(
        self,
        context: ReaderContext,
        image: UdifImage,
        volume: apfs.ApfsVolume,
        tree: apfs.FsTree,
        index: int,
        top: str,
    ) -> None:
        self._context = context
        self._image = image
        self._volume = volume
        self._tree = tree
        self._index = index
        self._top = top
        self.failure: ArchiveyError | None = None

    def _top_as_stored(self) -> tuple[bytes, str | None]:
        """The volume's folder as bytes, and the fallback codec that decoded its name
        (``None`` for UTF-8, and for a folder not named from the label).

        A volume name is UTF-8 too, and one that is not was decoded as a member name
        is. So the folder's text may hold surrogate escapes: its bytes are the stored
        name where the folder is that name unchanged, and never a strict encoding of
        the text."""
        if not self._top:
            return b"", None
        raw = self._volume.raw_name
        text, codec = self._context.decode_name_and_encoding(raw)
        if self._top == text:
            return raw, codec
        named_from_label = codec is not None and self._top.startswith(
            text.replace("/", ":")
        )
        return (
            self._top.encode("utf-8", "surrogateescape"),
            codec if named_from_label else None,
        )

    def members(self) -> Iterator[MemberRecord[Locator]]:
        tree = self._tree
        name = self._volume.name
        lost = 0
        problems: list[str] = []
        root = tree.inodes.get(apfs.ROOT_DIRECTORY)
        raw_top, top_codec = self._top_as_stored()
        if self._top:
            member = (
                self._base(self._top, root)
                if root is not None
                else ArchiveMember(type=MemberType.FILE, name=self._top)
            )
            member.type = MemberType.DIRECTORY
            member.raw_name, member.name_encoding = raw_top, top_codec
            yield MemberRecord(member, None)
        if root is None and not tree.damage:
            problems.append("its root directory has no inode")
        # The first path of each file reached, for the hard links after it.
        first: dict[int, str] = {}
        directories = {apfs.ROOT_DIRECTORY}
        # A directory to walk: its inode, its path with the "/" after it (as text and
        # as stored), and the fallback codec that decoded a name on that path.
        stack: list[tuple[int, str, bytes, str | None]] = [
            (apfs.ROOT_DIRECTORY, "", raw_top + b"/" if self._top else b"", top_codec)
        ]
        while stack:
            parent, prefix, raw_prefix, above = stack.pop()
            below: list[tuple[int, str, bytes, str | None]] = []
            for child in sorted(tree.children.get(parent, ()), key=lambda c: c.name):
                # An APFS name is UTF-8. One that is not (damage, or a crafted image)
                # is decoded as any member name is, and the member says with which
                # codec.
                entry, codec = self._context.decode_name_and_encoding(child.name)
                if _bad_name(entry):
                    problems.append(f"a directory record names {quoted(entry)}")
                    continue
                within = prefix + entry
                path = f"{self._top}/{within}" if self._top else within
                raw_path = raw_prefix + child.name
                codec = codec or above
                inode = tree.inodes.get(child.file_id)
                if inode is None:
                    if tree.damaged(child.file_id, apfs.INODE) is not None:
                        lost += 1
                    else:
                        problems.append(
                            f"the entry {quoted(path)} names inode {child.file_id}, "
                            "which the volume does not hold"
                        )
                    continue
                kind = stat.S_IFMT(inode.mode)
                if kind >> 12 != child.kind:
                    self._report_type(path, child.file_id, inode.mode, child.kind)
                    if not kind:
                        kind = child.kind << 12
                if kind == stat.S_IFDIR:
                    if child.file_id in directories:
                        problems.append(
                            f"the directory {quoted(path)} is reached a second time"
                        )
                        continue
                    directories.add(child.file_id)
                    member = self._base(path, inode)
                    member.type = MemberType.DIRECTORY
                    member.raw_name, member.name_encoding = raw_path, codec
                    self._add_xattrs(member, child.file_id, compressed=False)
                    yield MemberRecord(member, None)
                    below.append((child.file_id, within + "/", raw_path + b"/", codec))
                    continue
                made = self._entry(path, child.file_id, inode, kind, first)
                if made is None:
                    lost += 1
                    continue
                made.member.raw_name, made.member.name_encoding = raw_path, codec
                yield made
            stack.extend(reversed(below))
        self._check_link_counts(first)
        orphans = sum(
            len(entries)
            for parent, entries in tree.children.items()
            if parent not in directories and parent not in apfs.UNREACHED_DIRECTORIES
        )
        if orphans:
            problems.append(
                f"{orphans} directory records are in directories the volume does not "
                "reach from its root"
            )
        if tree.damage:
            first_bad = tree.damage[0]
            unlisted = f"; {lost} members are not listed" if lost else ""
            also = f"; also, {problems[0]}" if problems else ""
            self.failure = CorruptionError(
                f"{len(tree.damage)} nodes of the filesystem tree of the APFS volume "
                f"{quoted(name)} cannot be used ({first_bad.place}: "
                f"{first_bad.reason}){unlisted}{also}"
            )
        elif problems:
            self.failure = CorruptionError(
                f"the APFS volume {quoted(name)} is damaged: {problems[0]}"
                + (f" ({len(problems) - 1} more problems)" if len(problems) > 1 else "")
            )

    def _check_link_counts(self, first: dict[int, str]) -> None:
        """Report a listed file whose sibling-link records (one per hard-link name)
        disagree with its inode's link count (design §6A.5): reported, not refused,
        since the directory records decide what is listed. A file with one name has
        no sibling links; a count in a damaged range is not checked."""
        tree = self._tree
        for oid, path in first.items():
            inode = tree.inodes[oid]
            names = tree.siblings.get(oid, 0)
            if (names or inode.nlink > 1) and names != inode.nlink:
                if tree.damaged(oid, apfs.SIBLING_LINK) is not None:
                    continue
                self._context.report(
                    DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT,
                    (
                        f"The APFS file {quoted(path)} has {names} hard-link records "
                        f"and its inode says {inode.nlink} links; the directory "
                        "records decide what is listed."
                    ),
                    ArchiveStructureContext(
                        format="dmg", structure="link_count", offset=oid
                    ),
                )

    def _report_type(self, path: str, oid: int, mode: int, kind: int) -> None:
        self._context.report(
            DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT,
            (
                f"The APFS directory entry {quoted(path)} says type {kind}, and its "
                f"inode's mode 0o{mode:o} says otherwise; the mode decides."
            ),
            ArchiveStructureContext(format="dmg", structure="member_type", offset=oid),
        )

    def _base(self, path: str, inode: apfs.Inode) -> ArchiveMember:
        member = ArchiveMember(
            type=MemberType.FILE,
            name=path,
            mode=inode.mode & 0o7777,
            uid=inode.uid,
            gid=inode.gid,
        )
        times: tuple[tuple[TimeField, int], ...] = (
            ("modified", inode.modified),
            ("created", inode.created),
        )
        for field, value in times:
            if value:
                self._context.set_unix_time(
                    member,
                    field,
                    value // 1_000_000_000,
                    nanoseconds=value % 1_000_000_000,
                    source="apfs",
                )
        return member

    def _entry(
        self,
        path: str,
        oid: int,
        inode: apfs.Inode,
        kind: int,
        first: dict[int, str],
    ) -> MemberRecord[Locator] | None:
        """The member for a non-directory, or ``None`` when a record that decides
        what it is may be in a damaged node."""
        tree = self._tree
        xattrs = tree.xattrs.get(oid, {})
        member = self._base(path, inode)
        earlier = first.get(oid)
        compressed = bool(inode.bsd_flags & apfs.UF_COMPRESSED)
        if earlier is not None:
            member.type = MemberType.HARDLINK
            member.link_target = earlier
            # The same inode as its first name, so the same attributes are hidden.
            self._add_xattrs(member, oid, compressed=compressed)
            return MemberRecord(member, None)
        if kind == stat.S_IFLNK:
            target = xattrs.get(apfs.SYMLINK_XATTR)
            if target is None and tree.damaged(oid, apfs.XATTR) is not None:
                return None
            first[oid] = path
            member.type = MemberType.SYMLINK
            self._add_xattrs(member, oid, compressed=False)
            self._read_target(member, target)
            return MemberRecord(member, None)
        if kind != stat.S_IFREG:
            first[oid] = path
            member.type = MemberType.OTHER
            member.extra[EXTRA_SPECIAL_FILE_TYPE] = hfsplus.SPECIAL_FILES.get(
                kind, f"0o{kind:o}"
            )
            self._add_xattrs(member, oid, compressed=False)
            return MemberRecord(member, None)
        if (
            compressed
            and apfs.DECMPFS_XATTR not in xattrs
            and tree.damaged(oid, apfs.XATTR) is not None
        ):
            return None
        first[oid] = path
        self._add_xattrs(member, oid, compressed=compressed)
        return MemberRecord(member, self._file_data(member, oid, inode, compressed))

    def _file_data(
        self, member: ArchiveMember, oid: int, inode: apfs.Inode, compressed: bool
    ) -> ApfsData:
        """Where ``member``'s bytes are; sets its size and whether it is sparse."""
        tree = self._tree
        what = f"the APFS file {quoted(member.name)}"
        if not compressed:
            member.size = inode.size
            rsrc = tree.xattrs.get(oid, {}).get(apfs.RESOURCE_FORK_XATTR)
            if rsrc is not None and rsrc.size:
                member.extra[DmgExtra.RESOURCE_FORK_SIZE] = rsrc.size
            try:
                _, sparse = apfs.stream_reader(
                    self._volume, tree, inode.stream, inode.size, what
                )
            except ResourceLimitError:
                # Only the charge of a kept stream check raises it here (no byte is
                # read): the archive is over max_metadata_bytes, not this member
                # damaged.
                raise
            except ArchiveyError as exc:
                return ApfsData(self._index, oid, False, (type(exc), exc.raw_message))
            member.is_sparse = sparse
            return ApfsData(self._index, oid, False)
        attr = tree.xattrs.get(oid, {}).get(apfs.DECMPFS_XATTR)
        if attr is None:
            member.size = 0
            return ApfsData(
                self._index,
                oid,
                True,
                (
                    CorruptionError,
                    f"{what} has the compressed flag and no com.apple.decmpfs attribute",
                ),
            )
        # The stream check's charge is the archive's, so it is outside the ``try``;
        # what reading the bytes raises is this member's damage.
        if attr.value is None:
            apfs.stream_view(self._volume, tree, attr.stream)
        try:
            value = apfs.xattr_value(
                self._volume,
                tree,
                attr,
                hfsplus.DECMPFS_KEEP,
                f"the com.apple.decmpfs attribute of {what}",
            )
            member.size = hfsplus.parse_decmpfs(value).size
        except ArchiveyError as exc:
            if self._image.listing_refused:
                raise
            member.size = 0
            return ApfsData(
                self._index,
                oid,
                True,
                (
                    CorruptionError,
                    (
                        f"{what} has a damaged com.apple.decmpfs attribute "
                        f"({detail_of(exc)})"
                    ),
                ),
            )
        return ApfsData(self._index, oid, True)

    def _read_target(self, member: ArchiveMember, target: apfs.Xattr | None) -> None:
        """A symlink's target: its ``com.apple.fs.symlink`` attribute, NUL-terminated,
        at most ``SYMLINK_MAX`` bytes."""
        if target is None:
            self._context.link_target_unavailable(
                member,
                reason="damaged",
                message=(
                    f"The APFS symlink {quoted(member.name)} has no "
                    "com.apple.fs.symlink attribute."
                ),
                target_in_archive=False,
            )
            return
        if target.size > hfsplus.SYMLINK_MAX + 1:
            _target_too_long(self._context, member, "APFS", target.size)
            return
        # As for the decmpfs attribute: the stream check's charge is the archive's.
        if target.value is None:
            apfs.stream_view(self._volume, self._tree, target.stream)
        try:
            raw = apfs.xattr_value(
                self._volume,
                self._tree,
                target,
                hfsplus.SYMLINK_MAX + 1,
                f"the target of {quoted(member.name)}",
            )
        except ArchiveyError as exc:
            if self._image.listing_refused:
                raise
            _target_unreadable(self._context, member, "APFS", exc)
            return
        stored = raw.split(b"\0", 1)[0]
        member.link_target, _ = self._context.decode_name_and_encoding(stored)
        # The target as stored, whatever codec presents it.
        member.size = len(stored)

    def _add_xattrs(self, member: ArchiveMember, oid: int, *, compressed: bool) -> None:
        """D2, as for HFS+: names and small values in ``extra``. The symlink target,
        the resource fork, and a compressed file's decmpfs attribute are not listed."""
        tree = self._tree
        if tree.damaged(oid, apfs.XATTR) is not None:
            self._context.report(
                DiagnosticCode.MEMBER_HEADER_RECORD_SKIPPED,
                (
                    f"Extended attribute records of the APFS file {quoted(member.name)} "
                    "may be in a damaged node; the member is listed without them."
                ),
                MemberHeaderRecordContext(record="xattr", reason="damaged record"),
                member=member,
            )
        found = tree.xattrs.get(oid)
        if not found:
            return
        hidden = {apfs.SYMLINK_XATTR, apfs.RESOURCE_FORK_XATTR}
        if compressed:
            hidden.add(apfs.DECMPFS_XATTR)
        _add_small_xattrs(
            member, {name: attr.value for name, attr in found.items()}, hidden
        )
