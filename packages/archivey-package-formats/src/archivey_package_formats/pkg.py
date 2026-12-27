"""The macOS installer package reader: a ``.pkg`` or ``.xip`` read as the files its
payloads hold.

A ``.pkg`` is a XAR archive (:mod:`.xar`). A component package holds ``Bom``,
``PackageInfo``, ``Payload`` and often ``Scripts`` at its top; a product archive holds
a ``Distribution`` and one folder per component package (``app.pkg/``) with those files
inside. ``Payload`` and ``Scripts`` are CPIO archives, compressed with gzip or pbzx
(Apple's chunked xz, :mod:`.pbzx`). A ``.xip`` holds ``Metadata`` and
``Content``, a pbzx CPIO.

The listing is what ``pkgutil --expand-full`` unpacks: each ``Payload``, ``Scripts``
and ``Content`` member is listed as the files its CPIO holds, under a folder of the
member's name (``app.pkg/Payload/Applications/App.app/...``), and every other member
as it is (``Distribution``, ``PackageInfo``, ``Bom``). Opening the file with
``format="xar"`` gives the XAR members instead. A payload that is not one
of those CPIO forms is listed as it is: one stored with a XAR encoding archivey does not
read or the configuration turns off, one whose first bytes are no gzip, pbzx or CPIO
magic, or one whose first CPIO header cannot be read.

The payloads are read through :meth:`ReaderContext.open_nested`, so listing decodes
each one, and the XAR checksum of a payload is checked as the listing reads it. A
payload file that extracts outside its folder (``../Bom``), a hard link whose target
does, and a file under a symlink of the payload (``l -> ..``, then ``l/Bom``) are
refused (``ReaderContext.open_nested(under=)``): the first two would replace another
member of the package, and the last would for a caller that writes files from the
listing itself. So is any other XAR member that can land in a payload's folder,
another payload among them: two payloads at one folder, or one inside another's.

Handbook page: ``dev-docs/formats/xar.md``.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import itertools
import re
import typing
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, BinaryIO, cast

from archivey.cost import ListingCost
from archivey.exceptions import CorruptionError, UnsupportedFeatureError
from archivey.formats import (
    IndexedFormatHandler,
    MemberData,
    MemberRecord,
    ReaderArchiveInfo,
    ReaderContext,
    ReaderSource,
    collision_key,
    extracted_segments,
)
from archivey.terminal import quoted
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
    ContainerFormat,
    ExtractionPolicy,
    MemberType,
    StreamFormat,
)
from archivey_package_formats.xar import (
    _HEADER,
    MAGIC,
    XarReader,
    _Inner,
    _Location,
)

# ``typing.override`` (Python 3.12) where there is one. A format written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

# The members that hold a CPIO: ``Payload`` and ``Scripts`` of a package, at the top
# of a component package or in a product archive's component folder, and the top
# ``Content`` of a ``.xip``.
_PACKAGE_PAYLOADS = frozenset({"Payload", "Scripts"})
_XIP_PAYLOAD = "Content"

# What a payload starts with, and the format of the CPIO it holds.
_GZIP_MAGIC = b"\x1f\x8b"
_PBZX_MAGIC = b"pbzx"
_CPIO_MAGIC = b"0707"
_SNIFF = 4

# Both separators split a name, and a drive letter roots it, as for
# ``open_nested(under=)``'s folder.
_SEPARATORS = re.compile(r"[\\/]")
_DRIVE = re.compile(r"[A-Za-z]:")

# Names only an installer package's table of contents holds, for detection.
_PACKAGE_NAMES = re.compile(rb"<name>(?:Distribution|PackageInfo)</name>")
_PACKAGE_EXTENSIONS = (".pkg", ".mpkg", ".xip")
# The most of the stored (compressed) table of contents detection reads. A signed
# package or ``.xip`` puts its certificate chain (``<signature>``, ``<x-signature>``)
# before the first ``<file>``, and base64 certificates hardly compress, so the names
# can sit well past the 4 KiB near window.
_TOC_READ = 1 << 16
# The most of the table of contents detection decodes from what it read.
_TOC_PEEK = 1 << 18

_CPIO = ContainerFormat("cpio")


def is_package(
    peek: Callable[[int], bytes],
    name: str | None,
    *,
    inflate: Callable[..., tuple[bytes, bool]],
) -> bool:
    """Whether a XAR is an installer package (``refines`` in the manifest): by its
    name when it has a package's extension or ``.xar``, else by the names at the start
    of its table of contents. ``peek(end)`` returns the source's first ``end`` bytes,
    or on a forward-only source what detection already holds; this asks once for at
    most the header and ``_TOC_READ`` bytes of the stored table of contents.
    ``inflate`` is what archivey gives a check to decode deflate with
    (``ReaderContext.inflate``)."""
    if name is not None:
        lowered = name.lower()
        if lowered.endswith(_PACKAGE_EXTENSIONS):
            return True
        if lowered.endswith(".xar"):
            return False
    head = peek(_HEADER.size)
    if len(head) < _HEADER.size or not head.startswith(MAGIC):
        return False
    _magic, header_size, _version, toc_stored, _toc_size, _algo = _HEADER.unpack_from(
        head
    )
    stored = peek(header_size + min(toc_stored, _TOC_READ))[header_size:]
    try:
        xml, _ = inflate(stored, _TOC_PEEK)
    except CorruptionError:
        return False
    if _PACKAGE_NAMES.search(xml) is not None:
        return True
    return b"<name>Content</name>" in xml and b"<name>Metadata</name>" in xml


def _payload_folder(member: ArchiveMember) -> bool:
    """Whether ``member`` is a payload this reader lists as its files."""
    if member.type is not MemberType.FILE:
        return False
    name = member.name
    parts = name.split("/")
    if _DRIVE.match(name) or any(
        part in ("", ".", "..") for part in _SEPARATORS.split(name)
    ):
        # Not a folder of the package (``../Payload``, ``x\\..\\y/Payload``,
        # ``C:/Payload``): the file it is, which the listing's name checks refuse or
        # rewrite. ``open_nested(under=)`` takes only a folder that is one.
        return False
    if len(parts) == 1:
        return parts[0] in _PACKAGE_PAYLOADS or parts[0] == _XIP_PAYLOAD
    return len(parts) == 2 and parts[1] in _PACKAGE_PAYLOADS


def _inner_format(head: bytes) -> ArchiveFormat | None:
    if head.startswith(_GZIP_MAGIC):
        return ArchiveFormat(_CPIO, StreamFormat.GZIP)
    if head.startswith(_PBZX_MAGIC):
        return ArchiveFormat(_CPIO, StreamFormat("pbzx"))
    if head.startswith(_CPIO_MAGIC):
        return ArchiveFormat(_CPIO)
    return None


def _key(segments: list[str]) -> list[str]:
    return [collision_key(s, ExtractionPolicy.STANDARD) for s in segments]


class _Payload(io.RawIOBase):
    """A payload's bytes as the inner reader reads them: first the bytes read to tell
    its format, then the rest. Closing it leaves the payload open, so the reader can
    read what the inner archive left and check the payload's XAR checksum."""

    def __init__(self, head: bytes, stream: BinaryIO, digest: Any) -> None:
        self._head = head
        self._stream = stream
        self._digest = digest
        if digest is not None:
            digest.update(head)

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, buffer: Any) -> int:
        if self._head:
            n = min(len(buffer), len(self._head))
            buffer[:n] = self._head[:n]
            self._head = self._head[n:]
            return n
        data = self._stream.read(len(buffer)) or b""
        if self._digest is not None:
            self._digest.update(data)
        buffer[: len(data)] = data
        return len(data)

    def drain(self) -> None:
        """Read what the inner archive left of the payload."""
        self._head = b""
        while True:
            data = self._stream.read(1 << 16)
            if not data:
                return
            if self._digest is not None:
                self._digest.update(data)


class PkgReader(XarReader):
    """One open installer package: a XAR whose payloads are listed as their files."""

    # The most a package can cost: one with uncompressed payloads, or none, costs less.
    listing_cost = ListingCost.REQUIRES_DECOMPRESSION

    @override
    def iter_members(self) -> Iterator[MemberRecord[_Location]]:
        # The table of contents is parsed already: every payload folder is known
        # before anything is listed, so no other XAR member may land in one, before
        # the payload or after it.
        records = list(super().iter_members())
        folders = self._payload_folders(records)
        for record in records:
            if record.locator.data is None or not _payload_folder(record.member):
                self._check_outside_payloads(record.member, folders)
                yield record
                continue
            yield from self._expand(record)

    @staticmethod
    def _payload_folders(
        records: list[MemberRecord[_Location]],
    ) -> set[tuple[str, ...]]:
        """The folders of the payloads in ``records``, folded. Each payload's own
        symlinks are checked against its own files only, so refuse a payload whose
        folder is another one's or lies inside it."""
        folders: dict[tuple[str, ...], str] = {}
        for record in records:
            member = record.member
            if record.locator.data is None or not _payload_folder(member):
                continue
            key = tuple(_key(extracted_segments(member.name)))
            if key in folders:
                raise CorruptionError(
                    f"macOS package has two payloads at {quoted(member.name)}: "
                    "one is in the folder of another payload",
                    member_name=member.name,
                )
            folders[key] = member.name
        for key, name in folders.items():
            if any(key[:i] in folders for i in range(1, len(key))):
                raise CorruptionError(
                    f"macOS package has the payload {quoted(name)} in the folder "
                    "of another payload",
                    member_name=name,
                )
        return set(folders)

    @staticmethod
    def _check_outside_payloads(
        member: ArchiveMember, folders: set[tuple[str, ...]]
    ) -> None:
        """Refuse a XAR member that can land in a payload's folder: only the payload's
        own files, which ``open_nested(under=)`` checks against its symlinks, may."""
        if not folders:
            return
        key = tuple(_key(extracted_segments(member.name)))
        if any(key[:i] in folders for i in range(1, len(key) + 1)):
            raise CorruptionError(
                f"macOS package has a member in {quoted(member.name)}, inside "
                "the folder of a payload's files",
                member_name=member.name,
            )

    def _expand(
        self, record: MemberRecord[_Location]
    ) -> Iterator[MemberRecord[_Location]]:
        """The files of the payload ``record``, or ``record`` itself when it does not
        hold a CPIO."""
        payload, location = record.member, record.locator
        try:
            stream = cast(BinaryIO, super().open_member(payload, location).stream)
        except UnsupportedFeatureError:
            # A XAR encoding archivey does not read, or one the configuration turns
            # off (``FormatPolicy``): the file it is, which reading refuses with the
            # same error.
            yield record
            return
        with contextlib.closing(stream):
            try:
                head = stream.read(_SNIFF) or b""
            except UnsupportedFeatureError:
                # The same, found only once the decoder reads: an xz encoding whose
                # block runs a filter the configuration turns off (BCJ).
                yield record
                return
            fmt = _inner_format(head)
            if fmt is None:
                yield record
                return
            digest = None
            expected = None
            if payload.hashes:
                ((algorithm, expected),) = list(payload.hashes.items())[:1]
                digest = hashlib.new(algorithm.value, usedforsecurity=False)
            data = _Payload(head, stream, digest)
            folder = payload.name
            inner_location = _Inner(payload, location, fmt)
            # archivey lists the payload's files under its folder and refuses one
            # that leaves it, by name, hard link or the payload's own symlinks.
            spans = iter(self._context.open_nested(data, fmt, under=f"{folder}/"))
            try:
                first = next(spans, None)
            except CorruptionError as error:
                if error.member_name is not None:
                    # Its first file leaves the folder.
                    raise
                # It starts like a CPIO but none follows: the file it is. A payload
                # that fails after its first member has listed files, and raises.
                yield record
                return
            for span in itertools.chain(() if first is None else (first,), spans):
                yield MemberRecord(span.member, _Location(None, inner_location))
            data.drain()
            if digest is not None and digest.digest() != expected:
                raise CorruptionError(
                    f"XAR file {quoted(folder)} fails its {digest.name} checksum"
                )

    @override
    def open_member(self, member: ArchiveMember, locator: _Location) -> MemberData:
        inner = locator.inner
        if inner is None:
            return super().open_member(member, locator)
        stream = super().open_member(inner.payload, inner.location).stream
        # From open_member, open_nested yields one span: this member's, reached again
        # (ReaderContext.open_nested).
        span = next(iter(self._context.open_nested(stream, inner.format)))
        data = span.data
        return MemberData(data if data is not None else io.BytesIO(b""))

    @override
    def archive_info(self) -> ReaderArchiveInfo:
        # The files of one payload share its decode.
        return ReaderArchiveInfo(is_solid=True, format_version="1")


class PkgHandler(IndexedFormatHandler):
    """macOS installer packages (``.pkg``) and Xcode archives (``.xip``)."""

    format = ArchiveFormat("pkg")
    extensions = _PACKAGE_EXTENSIONS
    uses_encoding = True
    non_seekable_reason = "its files' data sit anywhere in the heap after the index"

    @override
    def open(self, source: ReaderSource, context: ReaderContext) -> PkgReader:
        return PkgReader(source, context)
