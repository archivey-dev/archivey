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
from typing import BinaryIO, cast

from archivey.config import SpoolLimits
from archivey.exceptions import (
    ArchiveyError,
    LinkTargetNotFoundError,
    LinkTargetNotFoundReason,
    ReadError,
    UnsupportedFeatureError,
)
from archivey.internal.arg_checks import check_count, check_instance
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.spool import SpoolBudget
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
    # The blob of each member that has data. What a member is can still be unknown while
    # the pass runs (a ZIP from a pipe says it at the end), so nothing else is asked
    # yet.
    blobs: dict[int, bytes] = {}
    listed: list[ArchiveMember] = []
    with reader.stream_members(members) as pairs:
        for member, stream in pairs:
            listed.append(member)
            if stream is not None:
                with stream:
                    blobs[member.member_id] = _blob_of_stream(reader, member, stream)
    paths: dict[bytes, _Entry] = {}
    for member, entry in _current_entries(listed, blobs):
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


def _object_id(kind: bytes, data: bytes | bytearray) -> bytes:
    digest = _new_object(kind, len(data))
    digest.update(data)
    return digest.digest()


def _new_object(kind: bytes, size: int) -> hashlib._Hash:
    # A FIPS build refuses SHA-1 without the flag.
    return hashlib.sha1(b"%s %d\0" % (kind, size), usedforsecurity=False)


def _blob_of_stream(
    reader: ForwardArchiveReader, member: ArchiveMember, stream: BinaryIO
) -> bytes:
    """The blob id of ``stream``, read to its end, which also runs its checks."""
    size = member.size
    if size is not None:
        return _blob_of_size(member, stream, size)
    limits = (
        reader._config.spool_limits
        if isinstance(reader, BaseArchiveReader)
        else SpoolLimits()
    )
    budget = SpoolBudget(
        limits,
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
        return _blob_of_size(member, copy, size)


def _blob_of_size(member: ArchiveMember, stream: BinaryIO, size: int) -> bytes:
    digest = _new_object(b"blob", size)
    done = 0
    while chunk := stream.read(_CHUNK):
        digest.update(chunk)
        done += len(chunk)
    if done != size:
        # A file of an opened folder can change, for one. The size is hashed already.
        raise ReadError(
            f"The file has {done} bytes, but was listed with {size}",
            member_name=member.name,
        )
    return digest.digest()


def _current_entries(
    listed: Iterable[ArchiveMember], blobs: Mapping[int, bytes]
) -> Iterable[tuple[ArchiveMember, _Entry]]:
    """The files and symlinks that extracting the archive leaves, in archive order."""
    # What each name is at this point of the archive. A hard link takes what its
    # target's name was when the link was made, which can be a symlink or a copy
    # replaced later. An error counts only if a current member needs that name.
    latest: dict[str, _Entry | ArchiveyError] = {}
    listed = list(listed)
    listed_ids = {member.member_id for member in listed}
    for member in listed:
        if member.type in (MemberType.DIRECTORY, MemberType.ANTI):
            continue
        entry: _Entry | ArchiveyError
        if member.type is MemberType.OTHER:
            entry = UnsupportedFeatureError(
                "A git tree cannot hold a device or another special entry",
                member_name=member.name,
            )
        elif member.type is MemberType.SYMLINK:
            entry = _symlink_entry(member, blobs.get(member.member_id))
        elif member.type is MemberType.HARDLINK:
            entry = latest.get(member.link_target or "") or _missing_target(
                member, listed_ids
            )
        else:
            executable = member.mode is not None and member.mode & 0o100
            entry = _Entry(
                _EXECUTABLE if executable else _FILE, blobs[member.member_id]
            )
        latest[member.name] = entry
        if member.is_current:
            if isinstance(entry, ArchiveyError):
                raise entry
            yield member, entry


def _symlink_entry(
    member: ArchiveMember, data_blob: bytes | None
) -> _Entry | ArchiveyError:
    if member.link_target is not None:
        return _Entry(_SYMLINK, _object_id(b"blob", _encoded(member.link_target)))
    if data_blob is None or member.is_reparse_point:
        return _unknown_target(member)
    # The pass read the target as data: a ZIP from a pipe says only at its end that the
    # member was a symlink. A reparse point's data is a Windows structure around the
    # target.
    return _Entry(_SYMLINK, data_blob)


def _unknown_target(symlink: ArchiveMember) -> LinkTargetNotFoundError:
    return LinkTargetNotFoundError(
        "Link target is unknown",
        reason=LinkTargetNotFoundReason.NOT_RECORDED
        if symlink.link_target_unrecorded
        else LinkTargetNotFoundReason.UNREADABLE,
        member_name=symlink.name,
    )


def _missing_target(hardlink: ArchiveMember, listed_ids: set[int]) -> ArchiveyError:
    target = hardlink.link_target_member
    if target is not None and target.type is MemberType.DIRECTORY:
        return UnsupportedFeatureError(
            "A git tree cannot hold a hard link to a folder",
            member_name=hardlink.name,
            link_target=hardlink.link_target,
        )
    if target is not None and target.member_id not in listed_ids:
        return UnsupportedFeatureError(
            "members= leaves out the file that this hard link needs",
            member_name=hardlink.name,
            link_target=hardlink.link_target,
        )
    return LinkTargetNotFoundError(
        "Link target not found in archive",
        reason=LinkTargetNotFoundReason.UNRESOLVED,
        member_name=hardlink.name,
        link_target=hardlink.link_target,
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
        parts = name.split(b"/", count)
        if len(parts) <= count:
            raise UnsupportedFeatureError(
                f"strip_components={count} leaves nothing of the path {_shown(name)}"
            )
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
