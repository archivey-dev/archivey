"""Hashes of a whole archive's contents, whatever the archive's format is.

**Experimental.** Every name in this module is outside the stability policy: any release
may change or remove it, a patch release included, with no deprecation warning first.

:func:`git_tree_hash` computes the id that git gives a folder holding the archive's
files, so a release archive can be compared with the tag it was made from.
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, BinaryIO, cast

from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    LinkTargetNotFoundError,
    LinkTargetNotFoundReason,
    ReadError,
    UnsupportedFeatureError,
    _UsageTypeError,
)
from archivey.internal.arg_checks import check_count, check_instance
from archivey.internal.base_reader import (
    UNREADABLE_LINK_TARGET_ERRORS,
    BaseArchiveReader,
)
from archivey.internal.link_target_data import (
    MAX_LINK_TARGET_BYTES,
    apply_reparse_data,
    read_bounded_link_data,
)
from archivey.internal.spool import SpoolBudget
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.windows_reparse import shorten_reparse_data
from archivey.reader import ForwardArchiveReader, MemberSelector
from archivey.terminal import quoted
from archivey.types import ArchiveMember, MemberType

__all__ = ["git_tree_hash"]

_CHUNK = 1024 * 1024

# The modes git records, as a tree object spells them.
_FOLDER = b"40000"
_FILE = b"100644"
_EXECUTABLE = b"100755"
_SYMLINK = b"120000"

# The paths git refuses because they reach its own files, by its default rules. Those
# include what Windows would open as the same file, on every system
# (``core.protectNTFS``): any case, dots and spaces at the end, a ``:stream``, a short
# name, and each of these after a backslash. Git does not look behind a backslash that
# starts a name.
_NAME_START = rb"(?:\A|/|(?<=[^/])\\)"
_GIT_FOLDER = re.compile(
    _NAME_START + rb"(?:\.git|git~1)[ .]*(?:\Z|[:/\\])", re.IGNORECASE
)
# Refused for a symlink only. Windows makes up the short names after ``gitmod~4`` from a
# hash of the long one: 8 characters, with more digits taking the place of letters.
_GITMODULES = re.compile(
    _NAME_START
    + rb"(?:\.gitmodules|gitmod~[1-4]|"
    + b"|".join(b"gi7eba"[:n] + b"~[1-9][0-9]{%d}" % (6 - n) for n in range(7))
    + rb")[ .]*(?:\Z|:)|(?:\A|/)\.gitmodules/",
    re.IGNORECASE,
)


def git_tree_hash(
    reader: ForwardArchiveReader,
    *,
    members: MemberSelector = None,
    strip_components: int = 0,
) -> str:
    """Return the git tree hash of the archive's files, as 40 hex digits.

    It is the id that ``git rev-parse 'v1.0^{tree}'`` prints for a commit with the same
    files, so it answers whether an archive holds what a tag holds. The archive's
    format, compression, dates, owners and order of members make no difference::

        with archivey.open_archive("project-1.0.tar.gz") as reader:
            tree = git_tree_hash(reader, strip_components=1)

    The whole archive is read once, and nothing is written to disk except a file whose
    size the archive does not say, which is copied to a temporary file first (git hashes
    the size before the data) within :attr:`SpoolLimits.max_bytes
    <archivey.config.SpoolLimits.max_bytes>`.

    The hash covers what git records and nothing else:

    - each file's path and contents, and whether its owner may execute it. A file with
      no Unix mode, as in a ZIP or 7z made on Windows, counts as not executable;
    - each symlink's path and target;
    - no folder without a file in it, because git records none. Git submodules are such
      folders in an archive that ``git archive`` or GitHub makes, so the hash of a
      repository with submodules never matches.

    A hard link counts as a second copy of the file it names. When the archive has
    several copies of a path, the current one counts (:attr:`ArchiveMember.is_current
    <archivey.ArchiveMember.is_current>`), as in extraction.

    ``git archive`` applies the repository's ``export-ignore`` and ``export-subst``
    attributes, so its archive can differ from the commit it was made from.

    The hash uses SHA-1, as most git repositories do. SHA-1 collisions can be made on
    purpose, and git detects the known kinds where this function does not: do not take
    an equal hash as proof about an archive from someone you do not trust.

    Args:
        reader: The open archive. A streaming reader's one pass is used up.
        members: Which members to include, as in
            :meth:`~archivey.ForwardArchiveReader.stream_members`; ``None`` for all.
        strip_components: How many leading folders to leave out of every path, as in
            ``tar``. Archives of a release usually need ``1``, because they hold one
            folder with everything in it. Unlike in ``tar``, every file has to be in the
            same folder: otherwise the hash would hide a file that was added beside it.

    Raises:
        UnsupportedFeatureError: A git tree cannot hold the files: a device or another
            special entry, a path that is absolute or has a ``..`` or ``.git`` in it, a
            symlink named ``.gitmodules``, a hard link to a folder, one path that is both
            a file and a folder, or two files with one path. Also when
            ``strip_components`` does not fit the archive, or ``members`` leaves out the
            file that a selected hard link needs.
        ReadError: A member's data, or the archive, is damaged or cannot be read. No
            hash is returned for a part of an archive.
        ResourceLimitError: The archive exceeds a limit of the reader's config.
        ArchiveyUsageError: An argument has a type or value the call cannot use, or the
            reader cannot start a pass (see
            :meth:`~archivey.ForwardArchiveReader.stream_members`).
    """
    check_instance(
        reader, ForwardArchiveReader, call="git_tree_hash()", allow_none=False
    )
    check_count(strip_components, call="git_tree_hash(strip_components=…)")
    if not isinstance(reader, BaseArchiveReader):
        raise _UsageTypeError("git_tree_hash() needs a reader that archivey opened")
    data: dict[int, _Data | ArchiveyError] = {}
    listed: list[ArchiveMember] = []
    with reader.stream_members(members) as pairs:
        for member, stream in pairs:
            listed.append(member)
            if stream is not None:
                with stream:
                    data[member.member_id] = _read_data(reader, member, stream)
            elif not _type_comes_later(member) and member.type is MemberType.SYMLINK:
                _read_target(reader, member, data)
    paths: dict[bytes, _Entry] = {}
    for member, entry in _current_entries(reader, listed, data):
        path = _git_path(member, entry)
        if path in paths:
            # Two names can be the same bytes: a 7z name can hold the surrogates that
            # stand for the bytes of another name.
            raise UnsupportedFeatureError(
                "Another file of the archive has the same path in a git tree",
                member_name=member.name,
            )
        paths[path] = entry
    return _tree(_without_top_folders(paths, strip_components)).hex()


@dataclass(frozen=True)
class _Entry:
    """One file or symlink of a tree."""

    mode: bytes
    blob: bytes


@dataclass(frozen=True)
class _Data:
    """What a pass keeps of a member's data."""

    blob: bytes
    size: int
    # What parsing needs of a Windows reparse buffer, or a stand-in for data that is no
    # such buffer. Only for a member that can still turn out to be a link.
    reparse_data: bytes = b""


def _object_id(kind: bytes, data: bytes | bytearray) -> bytes:
    digest = _new_object(kind, len(data))
    digest.update(data)
    return digest.digest()


def _new_object(kind: bytes, size: int) -> hashlib._Hash:
    # A FIPS build refuses SHA-1 without the flag.
    return hashlib.sha1(b"%s %d\0" % (kind, size), usedforsecurity=False)


def _type_comes_later(member: ArchiveMember) -> bool:
    """Whether the pass has not learned what ``member`` is: a ZIP from a pipe says it at
    its end."""
    try:
        _ = member.type
    except ArchiveyUsageError:
        return True
    return False


def _read_target(
    reader: BaseArchiveReader,
    member: ArchiveMember,
    data: dict[int, _Data | ArchiveyError],
) -> None:
    """Read the target of a symlink that keeps it as data, if no listing has: with
    ``read_link_targets=False``, or when the listing's read failed."""
    try:
        reader._read_link_target_on_request(member)
    except UNREADABLE_LINK_TARGET_ERRORS as error:
        if from_source_callback(error):
            raise
        # Raised only if the link counts.
        data[member.member_id] = error
        return
    if member.type is not MemberType.FILE:
        return
    # The data of a member that Windows flagged as a link was a file's content, and the
    # pass gave no stream for it.
    if reader._streaming:
        data[member.member_id] = ReadError(
            "The member is flagged as a link but its data is a file's content, which a "
            "streaming pass cannot go back for",
            member_name=member.name,
        )
        return
    stream = reader._lazy_member_stream(member)
    try:
        data[member.member_id] = _read_data(reader, member, stream)
    finally:
        # Not close(), which refuses inside a callback that made this call.
        stream._close_owned()


def _read_data(
    reader: BaseArchiveReader, member: ArchiveMember, stream: BinaryIO
) -> _Data:
    """``stream`` read to its end, which also runs its checks."""
    size = member.size
    if size is not None:
        return _read_sized_data(reader, member, stream, size)
    budget = SpoolBudget(
        reader._config.spool_limits,
        what="git_tree_hash() copies a file whose size the archive does not say to a "
        "temporary file",
        archive_name=None,
        source_format=reader.format,
        remedy="Raise the limit (None removes it).",
    )
    with tempfile.SpooledTemporaryFile(max_size=_CHUNK) as spooled:
        copy = cast("BinaryIO", spooled)
        budget.copy(stream, copy)
        size = copy.tell()
        copy.seek(0)
        return _read_sized_data(reader, member, copy, size)


def _read_sized_data(
    reader: BaseArchiveReader, member: ArchiveMember, stream: BinaryIO, size: int
) -> _Data:
    digest = _new_object(b"blob", size)
    done = 0
    reparse_data = b""
    if _type_comes_later(member):
        start = read_bounded_link_data(stream, is_reparse_point=True)
        reparse_data = shorten_reparse_data(start, MAX_LINK_TARGET_BYTES)
        # Up to 8 KB for a member, from data that compresses to much less.
        reader._listing_tracker.keep(len(reparse_data), "link targets read ahead")
        digest.update(start)
        done = len(start)
    while chunk := stream.read(_CHUNK):
        digest.update(chunk)
        done += len(chunk)
    if done != size:
        # A file of an opened folder can change, for one. The size is hashed already.
        raise ReadError(
            f"The file has {done} bytes, but was listed with {size}",
            member_name=member.name,
        )
    return _Data(digest.digest(), size, reparse_data)


def _current_entries(
    reader: BaseArchiveReader,
    listed: Iterable[ArchiveMember],
    data: Mapping[int, _Data | ArchiveyError],
) -> Iterable[tuple[ArchiveMember, _Entry]]:
    """The files and symlinks that extracting the archive leaves, in archive order."""
    # What each member is, by its id: a hard link is what its target is, which can be a
    # symlink or a copy replaced later. An error counts only if a current member is it.
    entries: dict[int, _Entry | ArchiveyError] = {}
    for member in listed:
        found = data.get(member.member_id)
        entry: _Entry | ArchiveyError | None = None
        if member.type is MemberType.SYMLINK:
            entry = _symlink_entry(reader, member, found)
        # Not an elif: reading the target can show that the member is a file.
        if member.type in (MemberType.DIRECTORY, MemberType.ANTI):
            continue
        if member.type is MemberType.OTHER:
            entry = UnsupportedFeatureError(
                "A git tree cannot hold a device or another special entry",
                member_name=member.name,
            )
        elif member.type is MemberType.HARDLINK:
            entry = _hardlink_entry(reader, member, entries)
        elif entry is None:
            assert found is not None
            executable = member.mode is not None and member.mode & 0o100
            entry = (
                found
                if isinstance(found, ArchiveyError)
                else _Entry(_EXECUTABLE if executable else _FILE, found.blob)
            )
        entries[member.member_id] = entry
        if member.is_current:
            if isinstance(entry, ArchiveyError):
                raise entry
            yield member, entry


def _symlink_entry(
    reader: BaseArchiveReader, member: ArchiveMember, data: _Data | ArchiveyError | None
) -> _Entry | ArchiveyError | None:
    """The entry of a symlink, or ``None`` if its data shows that it is a file."""
    if isinstance(data, ArchiveyError):
        return data
    if data is not None and not member._link_target_resolved:
        # The pass read the target as data, before the archive said that the member is a
        # link: only a ZIP does that. What follows is what a listing does with such data.
        if member.is_reparse_point:
            apply_reparse_data(
                reader._reports,
                member,
                data.reparse_data,
                fallback_type=cast("Any", member._raw).reparse_fallback,
            )
            if member.type is MemberType.FILE:
                return None
        elif not data.size:
            reader._emit_empty_link_target(member)
        elif data.size > MAX_LINK_TARGET_BYTES:
            reader._reports.link_target_too_long(member)
        else:
            return _Entry(_SYMLINK, data.blob)
    if member.link_target is None:
        return _unknown_target(member)
    return _Entry(_SYMLINK, _object_id(b"blob", _encoded(member.link_target)))


def _hardlink_entry(
    reader: BaseArchiveReader,
    member: ArchiveMember,
    entries: Mapping[int, _Entry | ArchiveyError],
) -> _Entry | ArchiveyError:
    # Not link_target_member, which is the end of a chain of links.
    target = reader._hardlink_direct_target(member)
    if target is None or target.type is MemberType.ANTI:
        return LinkTargetNotFoundError(
            "Link target not found in archive",
            reason=LinkTargetNotFoundReason.UNRESOLVED,
            member_name=member.name,
            link_target=member.link_target,
        )
    if target.type is MemberType.DIRECTORY:
        return UnsupportedFeatureError(
            "A git tree cannot hold a hard link to a folder",
            member_name=member.name,
            link_target=member.link_target,
        )
    return entries.get(target.member_id) or UnsupportedFeatureError(
        "members= leaves out the file that this hard link needs",
        member_name=member.name,
        link_target=member.link_target,
    )


def _unknown_target(symlink: ArchiveMember) -> LinkTargetNotFoundError:
    return LinkTargetNotFoundError(
        "Link target is unknown",
        reason=LinkTargetNotFoundReason.NOT_RECORDED
        if symlink.link_target_unrecorded
        else LinkTargetNotFoundReason.UNREADABLE,
        member_name=symlink.name,
    )


def _encoded(text: str) -> bytes:
    """``text`` as the bytes extraction writes on Linux: UTF-8, where a byte that was not
    UTF-8 in the archive is that byte again. Another lone surrogate, which a 7z or RAR
    name can hold, has no such byte and is written as WTF-8 does."""
    try:
        return text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return text.encode("utf-8", "surrogatepass")


def _git_path(member: ArchiveMember, entry: _Entry) -> bytes:
    """The member's path, or an error for one that git refuses to track.

    A tree with such a path would be the id of no checkout, and a NUL ends a name inside
    a tree object, so two different archives could have one hash.
    """
    path = _encoded(member.name)
    if (
        b"\0" in path
        or any(part in (b"", b".", b"..") for part in path.split(b"/"))
        or _GIT_FOLDER.search(path)
        # Not the member's type: a hard link to a symlink is a symlink here.
        or (entry.mode == _SYMLINK and _GITMODULES.search(path))
    ):
        raise UnsupportedFeatureError(
            "Git cannot track a file at this path", member_name=member.name
        )
    return path


def _without_top_folders(paths: dict[bytes, _Entry], count: int) -> dict[bytes, _Entry]:
    """``paths`` without their first ``count`` folders, which have to be the same ones."""
    if not count:
        return paths
    top: list[bytes] | None = None
    stripped: dict[bytes, _Entry] = {}
    for name, entry in paths.items():
        if name.count(b"/") < count:
            raise UnsupportedFeatureError(
                f"strip_components={count} leaves nothing of the path {_shown(name)}"
            )
        parts = name.split(b"/", count)
        folders = parts[:count]
        if top is None:
            top = folders
        elif folders != top:
            raise UnsupportedFeatureError(
                f"strip_components={count} needs every file in one folder, but the "
                f"archive has {_shown(b'/'.join(top))} and "
                f"{_shown(b'/'.join(folders))}"
            )
        stripped[parts[count]] = entry
    return stripped


def _shown(name: bytes) -> str:
    return quoted(name.decode("utf-8", "surrogateescape"))


@dataclass
class _Folder:
    """A folder whose tree object is being built."""

    name: bytes
    body: bytearray = field(default_factory=bytearray)
    files: set[bytes] = field(default_factory=set)

    def add(self, mode: bytes, name: bytes, object_id: bytes) -> None:
        self.body += b"%s %s\0%s" % (mode, name, object_id)


def _tree(paths: Mapping[bytes, _Entry]) -> bytes:
    """The id of the tree that holds ``paths``.

    Whole paths in byte order are the order git gives the entries of every folder: it
    compares a folder's name with a ``/`` after it. So one walk builds each folder in
    turn, and only the folders around the current file are open. They are a list, not a
    recursion, because a path can have more folders than Python allows calls.
    """
    open_folders = [_Folder(b"")]

    def close_down_to(depth: int) -> None:
        while len(open_folders) > depth:
            done = open_folders.pop()
            open_folders[-1].add(_FOLDER, done.name, _object_id(b"tree", done.body))

    for path in sorted(paths):
        *folders, name = path.split(b"/")
        shared = 0
        for folder, opened in zip(folders, open_folders[1:], strict=False):
            if folder != opened.name:
                break
            shared += 1
        close_down_to(shared + 1)
        for depth, folder in enumerate(folders[shared:], start=shared + 1):
            if folder in open_folders[-1].files:
                raise UnsupportedFeatureError(
                    f"The archive has {_shown(b'/'.join(folders[:depth]))} as a file and "
                    "as a folder"
                )
            open_folders.append(_Folder(folder))
        entry = paths[path]
        open_folders[-1].files.add(name)
        open_folders[-1].add(entry.mode, name, entry.blob)
    close_down_to(1)
    return _object_id(b"tree", open_folders[0].body)
